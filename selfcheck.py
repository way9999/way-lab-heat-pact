"""Tiny deterministic consumer-visible checks; no other product or live equipment.

Enumeration independently builds fixed-job, fixed-storage-mode continuous LPs.
It shares neither the MILP builder nor its objective/constraint implementation.
Run: .venv/Scripts/python.exe -B selfcheck.py
"""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import itertools
import json
import math
from pathlib import Path
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import unittest

# Keep test and CLI subprocess numerical imports single-threaded. HiGHS is
# already single-threaded; native BLAS pools add cold-start work, not coverage.
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["OMP_NUM_THREADS"] = "1"

import numpy as np
import scipy
from scipy.optimize import linprog

import project as p

TOL = 2e-6
DEMO = p.loads((p.ROOT / "demo.json").read_text(encoding="utf-8"))


def near(a, b):
    assert math.isclose(a, b, abs_tol=TOL, rel_tol=TOL), (a, b)


def tiny(horizon=1):
    return {"slot_hours": 1, "prices": [1] * horizon,
            "carbon_kg_per_kwh": [0.2] * horizon, "carbon_price_per_kg": 0,
            "grid_limit_kw": [10] * horizon, "base_load_kw": [0] * horizon,
            "recovery_fraction": 0.75, "heat_pump": {"cop": 4, "max_output_kw": 4},
            "backup": {"cop": 1, "max_output_kw": 4},
            "storage": {"capacity_kwh": 0, "initial_kwh": 0, "terminal_min_kwh": 0,
                        "loss_per_slot": 0, "charge_efficiency": 1, "discharge_efficiency": 1,
                        "max_charge_kw": 0, "max_discharge_kw": 0},
            "jobs": [{"id": "job", "release": 0, "deadline": horizon, "duration": 1,
                      "power_kw": 2, "revenue": 0, "required": True}],
            "scenarios": [{"id": "heat", "weight": 1, "heat_demand_kwh": [2] * horizon}]}


def effective(data, strategy):
    d = copy.deepcopy(data)
    if strategy == "no-heat":
        d["recovery_fraction"] = 0
    if strategy == "no-storage":
        for key in ("capacity_kwh", "initial_kwh", "terminal_min_kwh", "max_charge_kw", "max_discharge_kw"):
            d["storage"][key] = 0
    return d


def conservation(data, out):
    assert out["status"] == "optimal", out
    assert out["solver"]["status"] == 0
    assert out["solver"]["mip_gap"] is None or out["solver"]["mip_gap"] <= TOL
    d = effective(data, out["strategy"])
    h, st = d["slot_hours"], d["storage"]
    assert len(out["schedule"]) == len(d["jobs"])
    energy = [0.0] * len(d["prices"])
    revenue, count = 0.0, 0
    for job, row in zip(d["jobs"], out["schedule"]):
        assert row["id"] == job["id"]
        assert type(row["accepted"]) is bool
        if not row["accepted"]:
            assert not job["required"] and row["start"] is None and row["finish"] is None
            continue
        start, finish = row["start"], row["finish"]
        assert type(start) is int and finish == start + job["duration"]
        assert job["release"] <= start and finish <= job["deadline"]
        count += 1
        revenue += job["revenue"]
        for t in range(start, finish):
            energy[t] += job["power_kw"] * h
    costs, carbons, backups, reused = [], [], [], []
    for scenario, result in zip(d["scenarios"], out["scenarios"]):
        assert scenario["id"] == result["id"]
        assert len(result["slots"]) == len(energy)
        state = st["initial_kwh"]
        electricity = carbon = backup = source = 0
        for t, row in enumerate(result["slots"]):
            assert row["slot"] == t
            for key, value in row.items():
                assert math.isfinite(value) and value >= -TOL, (key, value)
            q, hp_e = row["hp_output_kwh"], row["hp_electricity_kwh"]
            charge, discharge = row["storage_charge_kwh"], row["storage_discharge_kwh"]
            b, be = row["backup_heat_kwh"], row["backup_electricity_kwh"]
            near(row["it_kwh"], energy[t])
            near(row["base_kwh"], d["base_load_kw"][t] * h)
            near(row["source_available_kwh"], energy[t] * d["recovery_fraction"])
            near(row["source_used_kwh"] + hp_e, q)
            near(hp_e * d["heat_pump"]["cop"], q)
            near(be * d["backup"]["cop"], b)
            assert row["source_used_kwh"] <= row["source_available_kwh"] + TOL
            near(q, row["hp_direct_kwh"] + charge)
            near(row["hp_direct_kwh"] + discharge + b, scenario["heat_demand_kwh"][t])
            near(row["heat_demand_kwh"], scenario["heat_demand_kwh"][t])
            near(row["storage_start_kwh"], state)
            state = (1 - st["loss_per_slot"]) * state + st["charge_efficiency"] * charge - discharge / st["discharge_efficiency"]
            near(row["storage_end_kwh"], state)
            assert -TOL <= state <= st["capacity_kwh"] + TOL
            assert min(charge, discharge) <= TOL
            assert charge <= st["max_charge_kw"] * h + TOL
            assert discharge <= st["max_discharge_kw"] * h + TOL
            assert q <= d["heat_pump"]["max_output_kw"] * h + TOL
            assert b <= d["backup"]["max_output_kw"] * h + TOL
            near(row["grid_kwh"], energy[t] + row["base_kwh"] + hp_e + be)
            assert row["grid_kwh"] <= d["grid_limit_kw"][t] * h + TOL
            electricity += row["grid_kwh"] * d["prices"][t]
            carbon += row["grid_kwh"] * d["carbon_kg_per_kwh"][t]
            backup += b
            source += row["source_used_kwh"]
        assert state >= st["terminal_min_kwh"] - TOL
        near(result["electricity_cost"], electricity)
        near(result["carbon_kg"], carbon)
        near(result["carbon_cost"], carbon * d["carbon_price_per_kg"])
        near(result["revenue"], revenue)
        near(result["net_cost"], electricity + carbon * d["carbon_price_per_kg"] - revenue)
        costs.append(result["net_cost"])
        carbons.append(carbon)
        backups.append(backup)
        reused.append(source)
    assert len(out["scenarios"]) == len(d["scenarios"])
    weights = [s["weight"] for s in d["scenarios"]]
    mean = lambda vals: sum(w * v for w, v in zip(weights, vals)) / sum(weights)
    near(out["objective_net_cost"], max(costs))
    summary = out["summary"]
    near(summary["worst_net_cost"], max(costs))
    near(summary["expected_net_cost"], mean(costs))
    near(summary["expected_carbon_kg"], mean(carbons))
    near(summary["expected_backup_heat_kwh"], mean(backups))
    near(summary["expected_reused_source_kwh"], mean(reused))
    assert summary["accepted_jobs"] == count
    assert summary["rejected_jobs"] == len(d["jobs"]) - count


def enumerate_optimum(d):
    """Independent oracle: enumerate all schedules and charge/discharge modes.

    Five LP variables/slot: direct HP, charge HP, useful discharge, backup,
    end-state. Source, demand, storage, and grid are assembled independently.
    """
    horizon, h = len(d["prices"]), d["slot_hours"]
    st, hp, back = d["storage"], d["heat_pump"], d["backup"]
    choices = [list(range(j["release"], j["deadline"] - j["duration"] + 1)) + ([] if j["required"] else [None]) for j in d["jobs"]]
    best = math.inf
    for schedule in itertools.product(*choices):
        it = [sum(j["power_kw"] * h for j, start in zip(d["jobs"], schedule) if start is not None and start <= t < start + j["duration"]) for t in range(horizon)]
        rev = sum(j["revenue"] for j, start in zip(d["jobs"], schedule) if start is not None)
        scenario_costs = []
        for scenario in d["scenarios"]:
            scenario_best = math.inf
            # Choose one representative when a mode cannot change dispatch:
            # no source/output/charge capacity => charge is always zero;
            # zero demand => useful discharge is always zero.
            modes = itertools.product(*[
                (0,) if not (st["capacity_kwh"] and st["max_charge_kw"] and hp["max_output_kw"]
                              and d["recovery_fraction"] and it[t])
                else (1,) if demand == 0 else (0, 1)
                for t, demand in enumerate(scenario["heat_demand_kwh"])])
            for mode in modes:
                n = 5 * horizon
                eq, rhs, ub, upper, bounds = [], [], [], [], []
                cost = np.zeros(n)
                constant = -rev

                def row(items):
                    r = np.zeros(n)
                    for col, value in items:
                        r[col] += value
                    return r

                for t in range(horizon):
                    a, c, s, b, end = range(5 * t, 5 * t + 5)
                    rate = d["prices"][t] + d["carbon_price_per_kg"] * d["carbon_kg_per_kwh"][t]
                    cost[a] = cost[c] = rate / hp["cop"]
                    cost[b] = rate / back["cop"]
                    base = d["base_load_kw"][t] * h + it[t]
                    constant += rate * base
                    bounds.extend([(0, hp["max_output_kw"] * h),
                                   (0, st["max_charge_kw"] * h if mode[t] else 0),
                                   (0, 0 if mode[t] else st["max_discharge_kw"] * h),
                                   (0, back["max_output_kw"] * h),
                                   (st["terminal_min_kwh"] if t == horizon - 1 else 0, st["capacity_kwh"])])
                    eq.append(row([(a, 1), (s, 1), (b, 1)]))
                    rhs.append(scenario["heat_demand_kwh"][t])
                    terms = [(end, 1), (c, -st["charge_efficiency"]), (s, 1 / st["discharge_efficiency"])]
                    if t:
                        terms.append((end - 5, -(1 - st["loss_per_slot"])))
                    eq.append(row(terms))
                    rhs.append((1 - st["loss_per_slot"]) * st["initial_kwh"] if t == 0 else 0)
                    ub.extend([row([(a, 1), (c, 1)]), row([(a, 1 - 1 / hp["cop"]), (c, 1 - 1 / hp["cop"])]),
                               row([(a, 1 / hp["cop"]), (c, 1 / hp["cop"]), (b, 1 / back["cop"])])])
                    upper.extend([hp["max_output_kw"] * h, d["recovery_fraction"] * it[t], d["grid_limit_kw"][t] * h - base])
                result = linprog(cost, A_ub=ub, b_ub=upper, A_eq=eq, b_eq=rhs, bounds=bounds,
                                 method="highs", options={"threads": 1})
                if result.success:
                    scenario_best = min(scenario_best, constant + result.fun)
            scenario_costs.append(scenario_best)
        best = min(best, max(scenario_costs))
    return best


class Checks(unittest.TestCase):
    def solved(self, d, strategy="joint"):
        out = p.plan(d, strategy)
        conservation(d, out)
        return out

    def test_hand_source_grid_carbon_and_no_heat(self):
        d = tiny()
        d["carbon_price_per_kg"] = 0.5
        out = self.solved(d)
        near(out["objective_net_cost"], 2.75)  # IT 2 + HP .5; carbon .5 kg.
        near(out["scenarios"][0]["slots"][0]["source_used_kwh"], 1.5)
        near(self.solved(d, "no-heat")["objective_net_cost"], 4.4)
        d["scenarios"][0]["heat_demand_kwh"] = [3]
        near(self.solved(d)["objective_net_cost"], 3.85)  # HP 2 + backup 1, grid 3.5.
        d["grid_limit_kw"] = [3.49]
        self.assertEqual(p.plan(d)["status"], "infeasible")

    def test_storage_hand_loss_units_and_terminal(self):
        d = tiny(2)
        d["slot_hours"] = 0.5
        d["jobs"][0].update(deadline=1, power_kw=4)
        d["storage"].update(capacity_kwh=2, max_charge_kw=4, max_discharge_kw=4,
                             charge_efficiency=0.8, discharge_efficiency=0.5, loss_per_slot=0.1)
        d["backup"]["max_output_kw"] = 0
        d["scenarios"][0]["heat_demand_kwh"] = [0, 0.72]
        out = self.solved(d)
        near(out["objective_net_cost"], 2.5)  # 2 HP -> 1.6 stored -> 1.44 -> .72 useful.
        near(out["scenarios"][0]["slots"][0]["storage_end_kwh"], 1.6)
        self.assertEqual(p.plan(d, "no-storage")["status"], "infeasible")
        near(enumerate_optimum(d), 2.5)
        d["storage"]["terminal_min_kwh"] = 0.1
        self.assertEqual(p.plan(d)["status"], "infeasible")
        # Initial inventory is legitimate heat, but also loses energy in slot 0.
        d = tiny()
        d["jobs"] = []
        d["backup"]["max_output_kw"] = 0
        d["storage"].update(capacity_kwh=2, initial_kwh=2, max_discharge_kw=2,
                             loss_per_slot=0.1, discharge_efficiency=0.5)
        d["scenarios"][0]["heat_demand_kwh"] = [0.9]
        near(self.solved(d)["objective_net_cost"], 0)

    def test_near_total_loss_preserves_initial_inventory(self):
        d = tiny()
        d["jobs"] = []
        d["backup"]["max_output_kw"] = 0
        d["storage"].update(capacity_kwh=1e10, initial_kwh=1e10,
                             loss_per_slot=0.9999999999, discharge_efficiency=1,
                             max_discharge_kw=10)
        d["scenarios"][0]["heat_demand_kwh"] = [1]
        retained = (1 - d["storage"]["loss_per_slot"]) * d["storage"]["initial_kwh"]
        for strategy in ("joint", "compute-first", "no-heat"):
            out = self.solved(d, strategy)
            near(out["objective_net_cost"], 0)
            row = out["scenarios"][0]["slots"][0]
            near(row["storage_discharge_kwh"], 1)
            near(row["storage_end_kwh"], retained - 1)
        self.assertEqual(p.plan(d, "no-storage")["status"], "infeasible")
        d["storage"]["terminal_min_kwh"] = 0.125
        self.assertEqual(p.plan(d)["status"], "infeasible")
        d["storage"].update(terminal_min_kwh=0, loss_per_slot=1)
        self.assertEqual(p.plan(d)["status"], "infeasible")

    def test_near_total_loss_preserves_charged_inventory(self):
        d = tiny(2)
        d["prices"] = [0, 0]
        d["grid_limit_kw"] = [2e10, 10]
        d["jobs"][0].update(deadline=1, power_kw=1e10)
        d["heat_pump"]["max_output_kw"] = 1e10
        d["backup"]["max_output_kw"] = 0
        d["storage"].update(capacity_kwh=1e10, loss_per_slot=0.9999999999,
                             max_charge_kw=1e10, max_discharge_kw=10)
        d["scenarios"][0]["heat_demand_kwh"] = [0, 0.5]
        for strategy in ("joint", "compute-first"):
            out = self.solved(d, strategy)
            near(out["objective_net_cost"], 0)
            rows = out["scenarios"][0]["slots"]
            near(rows[1]["storage_discharge_kwh"], 0.5)
            self.assertGreaterEqual(rows[0]["storage_charge_kwh"],
                                    0.5 / (1 - d["storage"]["loss_per_slot"]) - 2e-6)
        for strategy in ("no-heat", "no-storage"):
            self.assertEqual(p.plan(d, strategy)["status"], "infeasible")
        d["storage"]["terminal_min_kwh"] = 0.75
        self.assertEqual(p.plan(d)["status"], "infeasible")
        d["storage"].update(terminal_min_kwh=0, loss_per_slot=1)
        self.assertEqual(p.plan(d)["status"], "infeasible")

    def test_tiny_charge_efficiency_preserves_stored_heat(self):
        for efficiency in (1e-10, 1e-12):
            for horizon in (1, 3):
                d = tiny(horizon)
                d["slot_hours"] = 0.5
                d["prices"] = [0] * horizon
                d["grid_limit_kw"] = [4e10] * horizon
                d["recovery_fraction"] = 1
                d["jobs"][0].update(duration=horizon, power_kw=2e10)
                d["heat_pump"].update(cop=2, max_output_kw=2e10)
                d["backup"]["max_output_kw"] = 0
                d["storage"].update(capacity_kwh=2, terminal_min_kwh=0.5,
                                     charge_efficiency=efficiency, max_charge_kw=2e10,
                                     loss_per_slot=0.25)
                for strategy in p.STRATEGIES:
                    with self.subTest(efficiency=efficiency, horizon=horizon, strategy=strategy):
                        if strategy == "no-storage" or (efficiency == 1e-10 and strategy != "no-heat"):
                            out = self.solved(d, strategy)
                            near(out["objective_net_cost"], 0)
                            if strategy != "no-storage":
                                self.assertGreaterEqual(out["scenarios"][0]["slots"][-1]["storage_end_kwh"],
                                                        0.5 - TOL)
                        else:
                            self.assertEqual(p.plan(d, strategy)["status"], "infeasible")
                d["storage"]["terminal_min_kwh"] = 1.5
                expected = "optimal" if efficiency == 1e-10 and horizon == 3 else "infeasible"
                for strategy in ("joint", "compute-first"):
                    out = p.plan(d, strategy)
                    self.assertEqual(out["status"], expected)
                    if expected == "optimal":
                        conservation(d, out)

    def test_opposed_storage_efficiencies_negative_price(self):
        d = tiny()
        d.update(slot_hours=1.5, prices=[-1])
        d["jobs"][0].update(required=False, revenue=1)
        d["backup"]["max_output_kw"] = 2
        d["storage"].update(capacity_kwh=2e6, initial_kwh=1e6, loss_per_slot=1,
                             charge_efficiency=1e-10, discharge_efficiency=1e-6,
                             max_charge_kw=4, max_discharge_kw=4)
        d["scenarios"][0]["heat_demand_kwh"] = [1]
        for strategy in ("joint", "compute-first"):
            out = self.solved(d, strategy)
            near(out["objective_net_cost"], -5.75)
            row = out["scenarios"][0]["slots"][0]
            near(row["storage_charge_kwh"], 3)
            near(row["backup_heat_kwh"], 1)
        near(self.solved(d, "no-heat")["objective_net_cost"], -5)
        near(self.solved(d, "no-storage")["objective_net_cost"], -5)

    def test_small_price_large_charge_cost(self):
        d = tiny(2)
        d.update(slot_hours=0.5, prices=[-1e-10, -1e-10],
                 carbon_kg_per_kwh=[0, 0], grid_limit_kw=[32e10, 32e10], recovery_fraction=1)
        d["jobs"][0].update(deadline=1, power_kw=16e10, required=False)
        d["heat_pump"].update(cop=2, max_output_kw=16e10)
        d["backup"]["max_output_kw"] = 0
        d["storage"].update(capacity_kwh=4, terminal_min_kwh=0.25, loss_per_slot=0,
                             charge_efficiency=1e-10, max_charge_kw=16e10, max_discharge_kw=8)
        d["scenarios"] = [{"id": "heat", "weight": 1, "heat_demand_kwh": [0.25, 0.5]},
                          {"id": "zero-weight", "weight": 0, "heat_demand_kwh": [0.25, 0]}]
        for strategy in ("joint", "compute-first"):
            near(self.solved(d, strategy)["objective_net_cost"], -10.0000000000125)
        for strategy in ("no-heat", "no-storage"):
            self.assertEqual(p.plan(d, strategy)["status"], "infeasible")

    def test_no_free_heat_required_infeasible_optional_rejected(self):
        d = tiny()
        d["jobs"] = []
        d["base_load_kw"] = [5]
        d["backup"]["max_output_kw"] = 0
        self.assertEqual(p.plan(d)["status"], "infeasible")  # Base electricity is not source.
        d = tiny()
        d["grid_limit_kw"] = [1]
        d["scenarios"][0]["heat_demand_kwh"] = [0]
        self.assertEqual(p.plan(d)["status"], "infeasible")
        d["jobs"][0]["required"] = False
        out = self.solved(d)
        self.assertFalse(out["schedule"][0]["accepted"])
        near(out["objective_net_cost"], 0)
        d["jobs"][0]["revenue"] = 100
        self.assertFalse(self.solved(d)["schedule"][0]["accepted"])

    def test_near_unit_cop_still_requires_source(self):
        for cop in (1.00000001, 1.0000000001, 1.000000000001):
            for recovery in (0, 0.75):
                d = tiny()
                d["jobs"] = []
                d["heat_pump"]["cop"] = cop
                d["recovery_fraction"] = recovery
                d["backup"]["max_output_kw"] = 0
                for strategy in p.STRATEGIES:
                    with self.subTest(cop=cop, recovery=recovery, strategy=strategy):
                        self.assertEqual(p.plan(d, strategy)["status"], "infeasible")
            d = tiny()
            d["heat_pump"]["cop"] = cop
            d["backup"]["max_output_kw"] = 0
            for strategy in ("joint", "compute-first", "no-storage"):
                near(self.solved(d, strategy)["objective_net_cost"], 2 + 2 / cop)
            self.assertEqual(p.plan(d, "no-heat")["status"], "infeasible")

    def test_tiny_scheduled_source_near_unit_cop(self):
        for cop in (1.0000000001, math.nextafter(1., 2.)):
            for enough in (False, True):
                d = tiny()
                d["slot_hours"] = 0.5
                d["heat_pump"].update(cop=cop, max_output_kw=4)
                d["backup"]["max_output_kw"] = 0
                d["recovery_fraction"] = 1
                d["scenarios"][0]["heat_demand_kwh"] = [1]
                d["jobs"][0]["power_kw"] = (4 if enough else 0.5) * ((cop - 1) / cop)
                for required in (False, True):
                    d["jobs"][0]["required"] = required
                    for strategy in p.STRATEGIES:
                        out = p.plan(d, strategy)
                        # Compute-first may reject a tiny-cost optional job;
                        # it does not optimize thermal feasibility in its tie.
                        if enough and strategy != "no-heat" and (required or strategy != "compute-first"):
                            conservation(d, out)
                            self.assertTrue(out["schedule"][0]["accepted"])
                            near(out["scenarios"][0]["slots"][0]["hp_output_kwh"], 1)
                        elif not enough or strategy == "no-heat":
                            self.assertEqual(out["status"], "infeasible")
                        elif out["status"] == "optimal":
                            conservation(d, out)
                        else:
                            self.assertEqual(out["status"], "infeasible")
                            self.assertEqual(out["solver"]["stages"][0]["status"], 0)
            d["jobs"] = []
            for strategy in p.STRATEGIES:
                self.assertEqual(p.plan(d, strategy)["status"], "infeasible")

    def test_tiny_it_material_cost_optional_admission(self):
        d = tiny()
        d["slot_hours"] = 0.5
        d["recovery_fraction"] = 0
        d["backup"]["max_output_kw"] = 0
        d["scenarios"][0]["heat_demand_kwh"] = [0]
        d["jobs"][0].update(power_kw=2e-10, revenue=0.1, required=False)
        for price, expected, accepted in ((1e10, 0, False), (-1e10, -1.1, True)):
            d["prices"] = [price]
            for strategy in p.STRATEGIES:
                with self.subTest(price=price, strategy=strategy):
                    out = self.solved(d, strategy)
                    near(out["objective_net_cost"], expected)
                    self.assertEqual(out["schedule"][0]["accepted"], accepted)

    def test_tiny_it_grid_admission_and_contiguous_window(self):
        d = tiny(3)
        d.update(slot_hours=0.5, prices=[1e10, 2e10, -1e10],
                 carbon_kg_per_kwh=[0, 0, 0], recovery_fraction=0)
        d["backup"]["max_output_kw"] = 0
        d["scenarios"][0]["heat_demand_kwh"] = [0, 0, 0]
        d["jobs"][0].update(power_kw=2e-10, duration=2, revenue=10)
        for limit in (0, 1e-10, 2e-10):
            d["grid_limit_kw"] = [limit] * 3
            for required in (False, True):
                d["jobs"][0]["required"] = required
                for strategy in p.STRATEGIES:
                    with self.subTest(limit=limit, required=required, strategy=strategy):
                        out = p.plan(d, strategy)
                        if limit < 2e-10 and required:
                            self.assertEqual(out["status"], "infeasible")
                        else:
                            conservation(d, out)
                            accepted = limit == 2e-10
                            self.assertEqual(out["schedule"][0]["accepted"], accepted)
                            near(out["objective_net_cost"], -9 if accepted else 0)
                            self.assertEqual(out["schedule"][0]["start"], 1 if accepted else None)
                            if accepted:
                                for row in out["scenarios"][0]["slots"]:
                                    self.assertLessEqual(row["grid_kwh"], 0.5 * limit + 1e-20)


    def test_fixed_schedule_tiny_grid_thermal_inventory_bound(self):
        d = tiny(3)
        d.update(slot_hours=0.5, prices=[-1, 2, -1], recovery_fraction=0,
                 base_load_kw=[0] * 3)
        d["storage"].update(capacity_kwh=1, initial_kwh=1, loss_per_slot=0.5,
                             charge_efficiency=0.8, discharge_efficiency=0.5,
                             max_charge_kw=8, max_discharge_kw=8)
        d["backup"].update(cop=1, max_output_kw=4)
        d["scenarios"][0]["heat_demand_kwh"] = [0.625, 0.53125, 0.515625]
        d["jobs"][0].update(duration=2, revenue=9)
        for power in (2e-10, 2e-8):
            d["jobs"][0]["power_kw"] = power
            for room in (0, power):
                d["grid_limit_kw"] = [1 + room] * 3
                for required in (False, True):
                    d["jobs"][0]["required"] = required
                    original = copy.deepcopy(d)
                    out = p.plan(d, "compute-first")
                    self.assertEqual(d, original)
                    if room == 0:
                        self.assertEqual(out["status"], "infeasible")
                        self.assertIsNone(out["objective_net_cost"])
                        self.assertEqual(out["scenarios"], [])
                        self.assertEqual(out["solver"]["stages"][0]["status"], 0)
                    else:
                        conservation(d, out)
                        self.assertTrue(out["schedule"][0]["accepted"])
                        for row in out["scenarios"][0]["slots"]:
                            self.assertLessEqual(row["grid_kwh"], 0.5 * (1 + room) + 1e-14)


    def test_backup_cannot_charge_and_negative_price_modes(self):
        d = tiny(2)
        d["jobs"] = []
        d["scenarios"][0]["heat_demand_kwh"] = [0, 0]
        d["storage"].update(capacity_kwh=2, terminal_min_kwh=1,
                             max_charge_kw=2, max_discharge_kw=2)
        self.assertEqual(p.plan(d)["status"], "infeasible")
        d["jobs"] = tiny(2)["jobs"]
        d["prices"] = [-1, -1]
        d["storage"].update(initial_kwh=1, terminal_min_kwh=0,
                             charge_efficiency=0.8, discharge_efficiency=0.7)
        d["scenarios"][0]["heat_demand_kwh"] = [0.5, 0.5]
        out = self.solved(d)
        near(out["objective_net_cost"], enumerate_optimum(d))
        # Backup competes with direct HP and stored heat; negative prices can
        # legitimately favor backup demand supply plus HP storage charging.
        d = tiny()
        d["slot_hours"] = 0.5
        d["storage"].update(capacity_kwh=2, initial_kwh=1, loss_per_slot=0.1,
                             charge_efficiency=0.8, discharge_efficiency=0.5,
                             max_charge_kw=4, max_discharge_kw=4)
        near(self.solved(d)["objective_net_cost"], 1.8)
        d["prices"] = [-1]
        near(self.solved(d)["objective_net_cost"], -3.25)

    def test_large_cop_preserves_grid_electricity(self):
        for device in ("heat_pump", "backup"):
            d = tiny()
            d["slot_hours"] = 0.5
            d["scenarios"][0]["heat_demand_kwh"] = [1e10]
            d[device].update(cop=1e10, max_output_kw=2e10)
            d["heat_pump" if device == "backup" else "backup"]["max_output_kw"] = 0
            if device == "backup":
                d["jobs"] = []
                it = 0
            else:
                d["recovery_fraction"] = 1
                d["jobs"][0]["power_kw"] = 2e10
                it = 1e10
            strategies = p.STRATEGIES if device == "backup" else ("joint", "compute-first", "no-storage")
            for strategy in strategies:
                with self.subTest(device=device, strategy=strategy):
                    d["grid_limit_kw"] = [2 * it]
                    self.assertEqual(p.plan(d, strategy)["status"], "infeasible")
                    d["grid_limit_kw"] = [2 * (it + 2)]
                    for price in (-1, 1):
                        d["prices"] = [price]
                        out = self.solved(d, strategy)
                        near(out["scenarios"][0]["slots"][0]["grid_kwh"], it + 1)
                        near(out["objective_net_cost"], price * (it + 1))

    def test_shared_robust_decision_and_baseline_infeasible(self):
        d = tiny(2)
        d["backup"]["max_output_kw"] = 0
        d["prices"] = [0.1, 1]
        d["scenarios"] = [{"id": "late", "weight": 1, "heat_demand_kwh": [0, 2]}]
        out = self.solved(d)
        self.assertEqual(out["schedule"][0]["start"], 1)
        baseline = p.plan(d, "compute-first")
        self.assertEqual(baseline["status"], "infeasible")
        self.assertEqual(baseline["solver"]["status"], 2)
        self.assertEqual(baseline["solver"]["stages"][0]["status"], 0)
        d["scenarios"].append({"id": "early", "weight": 0, "heat_demand_kwh": [2, 0]})
        self.assertEqual(p.plan(d)["status"], "infeasible")  # Zero weight still constrains.
        for scenario in d["scenarios"]:
            single = copy.deepcopy(d)
            single["scenarios"] = [dict(scenario, weight=1)]
            self.solved(single)
        d["backup"]["max_output_kw"] = 4
        robust = self.solved(d)
        near(robust["objective_net_cost"], enumerate_optimum(d))

    def test_demo_against_independent_enumeration_and_ablations(self):
        before = copy.deepcopy(DEMO)
        results = {s: self.solved(DEMO, s) for s in p.STRATEGIES}
        self.assertEqual(DEMO, before)
        for strategy in ("joint", "no-heat", "no-storage"):
            near(results[strategy]["objective_net_cost"], enumerate_optimum(effective(DEMO, strategy)))
        joint = results["joint"]["objective_net_cost"]
        self.assertLess(joint, results["compute-first"]["objective_net_cost"] - 0.05)
        self.assertLess(joint, results["no-heat"]["objective_net_cost"] - 0.05)
        print("DEMO worst net costs: " + json.dumps({s: r["objective_net_cost"] for s, r in results.items()}), flush=True)
        print("DEMO HiGHS: " + json.dumps({s: {k: r["solver"][k] for k in ("status", "mip_gap", "message")} for s, r in results.items()}), flush=True)

    def test_invariance_weights_ids_order_and_negative_prices(self):
        d = tiny(2)
        d["prices"] = [-0.2, 0.5]
        d["scenarios"] = [{"id": "small", "weight": 1, "heat_demand_kwh": [1, 0]},
                          {"id": "large", "weight": 2, "heat_demand_kwh": [2, 1]}]
        out = self.solved(d)
        near(out["objective_net_cost"], enumerate_optimum(d))
        permuted = copy.deepcopy(d)
        permuted["jobs"][0]["id"] = "<untrusted id>"
        permuted["scenarios"].reverse()
        permuted["scenarios"][0]["weight"] = 100
        permuted["scenarios"][1]["weight"] = 0
        near(self.solved(permuted)["objective_net_cost"], out["objective_net_cost"])
        near(self.solved(d, "no-storage")["objective_net_cost"], out["objective_net_cost"])
        d["recovery_fraction"] = 0
        near(self.solved(d)["objective_net_cost"], self.solved(d, "no-heat")["objective_net_cost"])

    def test_invalid_inputs_and_json(self):
        variants = [
            ("heat_pump", "cop", 1), ("heat_pump", "cop", 0), ("backup", "cop", 0),
            ("storage", "charge_efficiency", 0), ("storage", "discharge_efficiency", 1.1),
            ("storage", "capacity_kwh", -1), ("storage", "initial_kwh", 1),
            ("storage", "loss_per_slot", 1.1), (None, "slot_hours", True),
            (None, "slot_hours", float("nan")), (None, "recovery_fraction", float("inf")),
            (None, "base_load_kw", [False]), (None, "prices", []), (None, "grid_limit_kw", [1, 2]),
        ]
        for group, key, value in variants:
            d = tiny()
            (d if group is None else d[group])[key] = value
            with self.subTest(group=group, key=key, value=value), self.assertRaises(ValueError):
                p.plan(d)
        for group in ("jobs", "scenarios"):
            d = tiny()
            d[group].append(copy.deepcopy(d[group][0]))
            with self.assertRaises(ValueError):
                p.plan(d)
        for key, value in (("duration", True), ("release", -1), ("deadline", 0), ("required", 1)):
            d = tiny()
            d["jobs"][0][key] = value
            with self.assertRaises(ValueError):
                p.plan(d)
        for group in ("jobs", "scenarios"):
            for surrogate in ("\ud800", "\udfff"):
                d = tiny()
                d[group][0]["id"] = "bad" + surrogate + "id"
                with self.subTest(group=group, surrogate=repr(surrogate)), self.assertRaisesRegex(ValueError, "Unicode"):
                    p.plan(d)
        d = tiny()
        d["scenarios"][0]["weight"] = 0
        with self.assertRaises(ValueError):
            p.plan(d)
        for raw in ('{"x": NaN}', '{"x": Infinity}', '{"x":1,"x":2}', '{', '[1e999]'):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    value = p.loads(raw)
                    p.validate(value)
        with self.assertRaises(ValueError):
            p.plan(tiny(), "unknown")

    def test_numerical_model_error_is_not_physical_infeasibility(self):
        d = tiny()
        d["prices"] = [1e16]
        d["jobs"] = []
        d["scenarios"][0]["heat_demand_kwh"] = [0]
        # The all-zero plan is feasible. HiGHS rejects the coefficient scale,
        # which must not become a claimed proof of physical infeasibility.
        for strategy in p.STRATEGIES:
            with self.subTest(strategy=strategy), self.assertRaisesRegex(ValueError, "Numerical model/solver error"):
                p.plan(d, strategy)

    def test_nonfinite_accounting_is_a_numerical_error(self):
        d = tiny()
        d["carbon_kg_per_kwh"] = [1e308]
        # Zero carbon price keeps the MILP coefficients ordinary, but reporting
        # 2.5e308 kg overflows. Reject instead of returning optimal with NaN/inf.
        for strategy in p.STRATEGIES:
            with self.subTest(strategy=strategy), self.assertRaisesRegex(ValueError, "Numerical result error"):
                p.plan(d, strategy)
        d["carbon_kg_per_kwh"] = [1e307]
        out = self.solved(d)
        near(out["scenarios"][0]["carbon_kg"], 2.5e307)
        near(out["objective_net_cost"], 2.5)

    def test_limit_is_not_optimal(self):
        budget = p.SOLVE_SECONDS
        try:
            p.SOLVE_SECONDS = 0
            out = p.plan(tiny())
        finally:
            p.SOLVE_SECONDS = budget
        self.assertEqual(out["status"], "solver_limit")
        self.assertEqual(out["solver"]["status"], 1)
        self.assertIsNone(out["objective_net_cost"])
        self.assertEqual(out["scenarios"], [])

    def test_cold_cli_import_does_not_spend_solve_budget(self):
        # Actual cold process: delayed import exceeds its solve budget, while
        # the empty plan is trivial. Do not fake the optimizer or its result.
        script = """
import builtins, sys, time
import project
original = builtins.__import__
delayed = False
def cold(name, *args, **kwargs):
    global delayed
    if name == 'numpy' and not delayed:
        delayed = True
        time.sleep(.3)
    return original(name, *args, **kwargs)
builtins.__import__ = cold
project.SOLVE_SECONDS = .25
raise SystemExit(project.main(sys.argv[1:]))
"""
        d = tiny()
        d["jobs"] = []
        d["scenarios"][0]["heat_demand_kwh"] = [0]
        with tempfile.TemporaryDirectory(prefix="heat-pact-cold-") as directory:
            source = Path(directory) / "input.json"
            source.write_text(json.dumps(d), encoding="utf-8")
            # File capture avoids Windows pipe EOF/reader-thread waits, as in
            # the other real CLI checks; retain the actual cold process.
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
                proc = subprocess.run([sys.executable, "-B", "-c", script, "plan", str(source),
                                       "--strategy", "compute-first"], cwd=p.ROOT,
                                      stdout=stdout, stderr=stderr, timeout=10)
                stdout.seek(0)
                stderr.seek(0)
                proc.stdout = stdout.read().decode("utf-8")
                proc.stderr = stderr.read().decode("utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = p.loads(proc.stdout)
        conservation(d, out)
        near(out["objective_net_cost"], 0)

    def test_actual_cli(self):
        command = [sys.executable, "-B", str(p.ROOT / "project.py")]
        source = p.ROOT / "demo.json"
        before = source.read_bytes()

        def run(args):
            # File capture keeps Windows timeout handling independent of pipe EOF
            # and reader threads; still execute the real CLI and inspect both streams.
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
                proc = subprocess.run(command + args, stdout=stdout, stderr=stderr, timeout=8,
                                      env=dict(os.environ, PYTHONIOENCODING="ascii"))
                stdout.seek(0)
                stderr.seek(0)
                proc.stdout = stdout.read().decode("utf-8")
                proc.stderr = stderr.read().decode("utf-8")
                return proc

        # Every case has its own immutable input. Four workers overlap cold
        # imports and invalid-input startup; each child keeps native threads at 1.
        unicode_demo = copy.deepcopy(DEMO)
        unicode_demo["jobs"][0]["id"] = "作业-\U0001f525"
        unicode_demo["scenarios"][0]["id"] = "供热-\U0001f321"
        with tempfile.TemporaryDirectory(prefix="heat-pact-cli-") as directory:
            cases = []
            inputs = {}

            def add_case(label, raw, action="plan", data=None, error=None, status=None):
                path = Path(directory) / f"{len(cases)}.json"
                path.write_text(raw, encoding="utf-8")
                inputs[path] = path.read_bytes()
                cases.append((label, [action, str(path)], action, data, error, status))

            for action in ("plan", "compare"):
                add_case("Unicode " + action, json.dumps(unicode_demo), action, data=unicode_demo)
            add_case("invalid JSON", (p.ROOT / "pyproject.toml").read_text(), error="")
            for group in ("jobs", "scenarios"):
                for surrogate in ("\ud800", "\udfff"):
                    d = tiny()
                    d[group][0]["id"] = "bad" + surrogate + "id"
                    add_case(group + repr(surrogate), json.dumps(d), error="Unicode")
            for key in ("bad\ud800key", "bad\udfffkey", "重复键-\U0001f525"):
                raw = "{" + json.dumps(key) + ":1," + json.dumps(key) + ":2}"
                for action in ("plan", "compare"):
                    add_case(action + repr(key), raw, action, error="Duplicate JSON key: " + key)
            d = tiny()
            d["carbon_kg_per_kwh"] = [1e308]
            for action in ("plan", "compare"):
                add_case("overflow " + action, json.dumps(d), action, error="Numerical result error")
            d = tiny()
            d["jobs"] = []
            d["heat_pump"]["cop"] = 1.0000000001
            d["backup"]["max_output_kw"] = 0
            add_case("no source", json.dumps(d), status="infeasible")
            d["heat_pump"]["cop"] = math.nextafter(1., 2.)
            d["jobs"] = tiny()["jobs"]
            d["jobs"][0]["power_kw"] = 4 * ((d["heat_pump"]["cop"] - 1) / d["heat_pump"]["cop"])
            d["recovery_fraction"] = 1
            add_case("tiny source", json.dumps(d), data=d)
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(run, (case[1] for case in cases)))
            for (label, _, action, data, error, status), proc in zip(cases, results):
                with self.subTest(case=label):
                    self.assertEqual(proc.returncode, 2 if error is not None else 0, proc.stderr)
                    if error is not None:
                        self.assertEqual(proc.stdout, "")
                        message = p.loads(proc.stderr)["error"]
                        if error.startswith("Duplicate JSON key:"):
                            self.assertEqual(message, error)
                        else:
                            self.assertIn(error, message)
                    elif status is not None:
                        self.assertEqual(p.loads(proc.stdout)["status"], status)
                    elif action == "compare":
                        outputs = p.loads(proc.stdout)
                        self.assertEqual(set(outputs), set(p.STRATEGIES))
                        for output in outputs.values():
                            conservation(data, output)
                    else:
                        conservation(data, p.loads(proc.stdout))
            for path, contents in inputs.items():
                self.assertEqual(path.read_bytes(), contents)
        self.assertEqual(source.read_bytes(), before)

    def test_actual_threaded_http(self):
        server = p.Server(("127.0.0.1", 0), p.Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def request(method, path, body=None, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=8)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                response = conn.getresponse()
                return response.status, response.read(), response.getheader("Content-Type")
            finally:
                conn.close()

        try:
            status, body, _ = request("GET", "/api/health")
            self.assertEqual(status, 200)
            self.assertEqual(p.loads(body), {"status": "ok"})
            self.assertEqual(p.loads(request("GET", "/api/demo")[1]), DEMO)
            for strategy in p.STRATEGIES:
                status, body, _ = request("POST", "/api/plan", json.dumps({"input": DEMO, "strategy": strategy}))
                self.assertEqual(status, 200, body)
                conservation(DEMO, p.loads(body))
            invalid = tiny()
            invalid["heat_pump"]["cop"] = 1
            for body in (b"{", b'{"input":NaN,"strategy":"joint"}', json.dumps({"input": invalid, "strategy": "joint"}), b"{}"):
                status, result, _ = request("POST", "/api/plan", body)
                self.assertEqual(status, 400, result)
                self.assertIn("error", p.loads(result))
            overflow = tiny()
            overflow["carbon_kg_per_kwh"] = [1e308]
            for strategy in p.STRATEGIES:
                status, body, kind = request("POST", "/api/plan", json.dumps({"input": overflow, "strategy": strategy}))
                self.assertEqual(status, 400)
                self.assertIn("Numerical result error", p.loads(body)["error"])
                self.assertIn("application/json", kind)
            no_source = tiny()
            no_source["jobs"] = []
            no_source["heat_pump"]["cop"] = 1.0000000001
            no_source["backup"]["max_output_kw"] = 0
            status, body, _ = request("POST", "/api/plan", json.dumps({"input": no_source, "strategy": "joint"}))
            self.assertEqual(status, 200)
            self.assertEqual(p.loads(body)["status"], "infeasible")
            no_source["heat_pump"]["cop"] = math.nextafter(1., 2.)
            no_source["jobs"] = tiny()["jobs"]
            no_source["jobs"][0]["power_kw"] = 4 * ((no_source["heat_pump"]["cop"] - 1) / no_source["heat_pump"]["cop"])
            no_source["recovery_fraction"] = 1
            status, body, _ = request("POST", "/api/plan", json.dumps({"input": no_source, "strategy": "joint"}))
            self.assertEqual(status, 200)
            conservation(no_source, p.loads(body))
            for key in ("bad\ud800key", "bad\udfffkey", "重复键-\U0001f525"):
                cases = [
                    (json.dumps({"input": DEMO, "strategy": key}), "Unknown strategy: " + key),
                    ("{" + json.dumps(key) + ":1," + json.dumps(key) + ":2}", "Duplicate JSON key: " + key),
                ]
                for raw, expected in cases:
                    with self.subTest(error=repr(expected)):
                        status, body, kind = request("POST", "/api/plan", raw)
                        self.assertEqual(status, 400)
                        self.assertEqual(p.loads(body), {"error": expected})
                        self.assertIn("application/json", kind)
            for group in ("jobs", "scenarios"):
                for surrogate in ("\ud800", "\udfff"):
                    d = tiny()
                    d[group][0]["id"] = "bad" + surrogate + "id"
                    status, body, _ = request("POST", "/api/plan", json.dumps({"input": d, "strategy": "joint"}))
                    self.assertEqual(status, 400)
                    self.assertIn("Unicode", p.loads(body)["error"])
            # Proper supplementary characters remain usable; only lone surrogates fail.
            d = tiny()
            d["jobs"][0]["id"] = "job-\U0001f525"
            d["scenarios"][0]["id"] = "heat-\U0001f321"
            status, body, _ = request("POST", "/api/plan", json.dumps({"input": d, "strategy": "joint"}))
            self.assertEqual(status, 200)
            conservation(d, p.loads(body))
            self.assertEqual(request("POST", "/api/plan", b"x" * (p.MAX_BODY + 1))[0], 413)
            d = tiny()
            d["grid_limit_kw"] = [0]
            status, body, _ = request("POST", "/api/plan", json.dumps({"input": d, "strategy": "joint"}))
            self.assertEqual(status, 200)
            self.assertEqual(p.loads(body)["status"], "infeasible")
            for path in ("/contract.json", "/project.py", "/../demo.json", "/frontend/../project.py", "/%2e%2e/demo.json"):
                self.assertEqual(request("GET", path)[0], 404)
            for path, filename in (("/", "index.html"), ("/index.html", "index.html"), ("/style.css", "style.css"), ("/app.js", "app.js")):
                status, body, kind = request("GET", path)
                asset = p.ROOT / "frontend" / filename
                if asset.is_file():
                    self.assertEqual(status, 200)
                    self.assertEqual(body, asset.read_bytes())
                    self.assertNotIn("application/json", kind)
                else:
                    self.assertEqual(status, 404)
            self.assertEqual(request("POST", "/unknown", b"{}")[0], 404)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)


if __name__ == "__main__":
    print(f"Python {platform.python_version()}; scipy {scipy.__version__}; numpy {np.__version__}")
    print(f"Command: {sys.executable} -B selfcheck.py; solve limit {p.SOLVE_SECONDS}s/strategy")
    print("Evidence: synthetic model checks, independent LP formulation (same HiGHS backend); no field calibration.")
    for name in ("project.py", "selfcheck.py", "contract.json", "demo.json", "pyproject.toml", "uv.lock"):
        digest = hashlib.sha256((p.ROOT / name).read_bytes()).hexdigest()
        print(f"sha256 {name} {digest}")
    started = time.monotonic()
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Checks))
    print(f"Exit code: {0 if result.wasSuccessful() else 1}; elapsed {time.monotonic() - started:.3f}s")
    raise SystemExit(0 if result.wasSuccessful() else 1)
