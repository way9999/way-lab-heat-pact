"""Heat Pact: kW inputs -> kWh/slot MILP, shared jobs and scenario recourse.

Planning only. Scenario recourse has perfect within-scenario foresight; neither
scenario weights nor the synthetic demo establish real-world guarantees.
"""
from __future__ import annotations

import argparse
import json
import math
from functools import cache
from fractions import Fraction
from pathlib import Path
import socket
import sys
import threading
import time
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
STRATEGIES = ("joint", "compute-first", "no-heat", "no-storage")
SOLVE_SECONDS = 5.0  # Entire strategy, including both compute-first solves.
MAX_BODY = 1024 * 1024
SOLVER_LOCK = threading.Lock()
LIMITATIONS = [
    "User-supplied scenario and equipment parameters; no field calibration or hardware control.",
    "Shared job decisions; scenario recourse has perfect within-scenario foresight, not causal control.",
    "Weights affect displayed expectations only; no probability or out-of-scenario guarantee.",
]


def loads(text):
    def bad_constant(value):
        raise ValueError(f"Nonfinite JSON number: {value}")

    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result

    try:
        return json.loads(text, parse_constant=bad_constant, object_pairs_hook=object_pairs)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise ValueError(f"Invalid JSON: {exc}") from exc


def validate(data):
    def obj(value, keys, name):
        if not isinstance(value, dict) or set(value) != set(keys.split()):
            raise ValueError(f"{name}: expected fields {keys}")

    def number(value, name, low=None, high=None, strict=False):
        if type(value) not in (int, float):
            raise ValueError(f"{name}: expected finite number, not boolean")
        try:
            finite = math.isfinite(value)
        except OverflowError:
            finite = False
        if not finite or (low is not None and (value <= low if strict else value < low)) or (high is not None and value > high):
            raise ValueError(f"{name}: invalid range or nonfinite number")

    def integer(value, name, low):
        if type(value) is not int or value < low:
            raise ValueError(f"{name}: expected integer >= {low}")

    def array(value, name, low=None):
        if not isinstance(value, list) or len(value) != horizon:
            raise ValueError(f"{name}: expected {horizon} values")
        for item in value:
            number(item, name, low)

    obj(data, "slot_hours prices carbon_kg_per_kwh carbon_price_per_kg grid_limit_kw base_load_kw recovery_fraction heat_pump backup storage jobs scenarios", "input")
    number(data["slot_hours"], "slot_hours", 0, strict=True)
    if not isinstance(data["prices"], list) or not data["prices"]:
        raise ValueError("prices: expected nonempty array")
    horizon = len(data["prices"])
    array(data["prices"], "prices")  # Negative electricity prices are valid.
    for key in ("carbon_kg_per_kwh", "grid_limit_kw", "base_load_kw"):
        array(data[key], key, 0)
    number(data["carbon_price_per_kg"], "carbon_price_per_kg", 0)
    number(data["recovery_fraction"], "recovery_fraction", 0, 1)
    for key in ("heat_pump", "backup"):
        obj(data[key], "cop max_output_kw", key)
        number(data[key]["cop"], f"{key}.cop", 1 if key == "heat_pump" else 0, strict=True)
        number(data[key]["max_output_kw"], f"{key}.max_output_kw", 0)
    store = data["storage"]
    obj(store, "capacity_kwh initial_kwh terminal_min_kwh loss_per_slot charge_efficiency discharge_efficiency max_charge_kw max_discharge_kw", "storage")
    for key in ("capacity_kwh", "initial_kwh", "terminal_min_kwh", "max_charge_kw", "max_discharge_kw"):
        number(store[key], f"storage.{key}", 0)
    for key in ("initial_kwh", "terminal_min_kwh"):
        if store[key] > store["capacity_kwh"]:
            raise ValueError(f"storage.{key}: exceeds capacity")
    number(store["loss_per_slot"], "storage.loss_per_slot", 0, 1)
    for key in ("charge_efficiency", "discharge_efficiency"):
        number(store[key], f"storage.{key}", 0, 1, strict=True)
    for group in ("jobs", "scenarios"):
        if not isinstance(data[group], list) or (group == "scenarios" and not data[group]):
            raise ValueError(f"{group}: expected {'nonempty ' if group == 'scenarios' else ''}array")
        seen = set()
        for item in data[group]:
            keys = "id release deadline duration power_kw revenue required" if group == "jobs" else "id weight heat_demand_kwh"
            obj(item, keys, group)
            ident = item["id"]
            if not isinstance(ident, str) or not ident.strip() or ident in seen:
                raise ValueError(f"{group}: empty or duplicate ID")
            if any(0xD800 <= ord(char) <= 0xDFFF for char in ident):
                raise ValueError(f"{group}: ID must contain valid Unicode scalar values")
            seen.add(ident)
            if group == "jobs":
                for key in ("release", "deadline", "duration"):
                    integer(item[key], f"job.{key}", 1 if key == "duration" else 0)
                if not (item["release"] + item["duration"] <= item["deadline"] <= horizon):
                    raise ValueError("job: invalid release/duration/deadline window")
                number(item["power_kw"], "job.power_kw", 0)
                number(item["revenue"], "job.revenue", 0)
                if type(item["required"]) is not bool:
                    raise ValueError("job.required: expected boolean")
            else:
                number(item["weight"], "scenario.weight", 0)
                array(item["heat_demand_kwh"], "heat_demand_kwh", 0)
    if not any(s["weight"] > 0 for s in data["scenarios"]):
        raise ValueError("scenario weights: at least one must be positive")
    return data


@cache
def solver_runtime():
    # Initialize once, after validation but outside the strategy solve budget.
    import numpy as np
    from scipy.optimize import Bounds, LinearConstraint, milp
    from scipy.sparse import csc_matrix

    return np, Bounds, LinearConstraint, milp, csc_matrix


class Model:
    """Small sparse MILP builder; every energy variable is kWh per slot."""

    def __init__(self):
        self.cost, self.lo, self.hi, self.integer = [], [], [], []
        self.rows, self.cols, self.values, self.rlo, self.rhi = [], [], [], [], []

    def var(self, lo=0, hi=math.inf, integer=False, cost=0):
        index = len(self.cost)
        self.cost.append(cost)
        self.lo.append(lo)
        self.hi.append(hi)
        self.integer.append(int(integer))
        return index

    def row(self, terms, lo=-math.inf, hi=math.inf):
        index = len(self.rlo)
        for col, value in terms:
            if value:
                self.rows.append(index)
                self.cols.append(col)
                self.values.append(value)
        self.rlo.append(lo)
        self.rhi.append(hi)

    def solve(self, seconds):
        began = time.monotonic()
        np, Bounds, LinearConstraint, milp, csc_matrix = solver_runtime()

        matrix = csc_matrix((self.values, (self.rows, self.cols)), shape=(len(self.rlo), len(self.cost)))
        with warnings.catch_warnings():
            # threads is intentionally forwarded to HiGHS, not an unknown
            # user option. Keep this known SciPy warning out of CLI JSON errors.
            warnings.filterwarnings("ignore", category=RuntimeWarning,
                                    message=r"Unrecognized options detected: \{'threads'\}")
            result = milp(np.asarray(self.cost), integrality=np.asarray(self.integer),
                          bounds=Bounds(self.lo, self.hi),
                          constraints=LinearConstraint(matrix, self.rlo, self.rhi),
                          # HiGHS' default native pool can crash across HTTP worker
                          # threads on Windows. SciPy forwards this HiGHS option.
                          options={"time_limit": max(0.001, seconds - (time.monotonic() - began)),
                                   "mip_rel_gap": 0.0, "threads": 1})
        # Frozen SciPy maps both HiGHS kModelError (2) and kInfeasible (8)
        # to status 2. Its public result retains the native code in message.
        if result.status not in (0, 1, 2) or (result.status == 2 and "(HiGHS Status 2:" in result.message):
            raise ValueError(f"Numerical model/solver error; check input scales: {result.message}")
        return result


def build(data, compute_only=False, fixed=None):
    m = Model()
    hours = data["slot_hours"]
    horizon = len(data["prices"])
    rate = [p + c * data["carbon_price_per_kg"] for p, c in zip(data["prices"], data["carbon_kg_per_kwh"])]
    # Change currency units, not the physical model. Presolve can substitute
    # the epigraph and drop tiny objective coefficients even if its row was
    # balanced. A common positive scale also preserves compute-first ties.
    currency_unit = math.sqrt(min([1.0] + [abs(r) for r in rate if r]
                                 + [j["revenue"] for j in data["jobs"] if j["revenue"]]))
    rate = [r / currency_unit for r in rate]
    starts, revenue = [], []
    for j, job in enumerate(data["jobs"]):
        options = {}
        for start in range(job["release"], job["deadline"] - job["duration"] + 1):
            lower, upper = 0, 1
            if fixed is not None:
                lower = upper = int(fixed[j] == start)
            var = m.var(lower, upper, integer=True, cost=-job["revenue"] / currency_unit if compute_only else 0)
            options[start] = var
            revenue.append((var, job["revenue"] / currency_unit))
        m.row([(v, 1) for v in options.values()], lo=1 if job["required"] else 0, hi=1)
        starts.append(options)
    # IT is determined by the binary schedule. Substitute it into cost/grid
    # rows so a tiny kWh equality cannot erase a material monetary cost.
    it_terms = [[] for _ in range(horizon)]
    for job, options in zip(data["jobs"], starts):
        energy = hours * job["power_kw"]
        for start, var in options.items():
            for t in range(start, start + job["duration"]):
                it_terms[t].append((var, energy))
                if compute_only:
                    m.cost[var] += energy * rate[t]

    def grid_row(t, electrical=()):
        # Preserve small binary IT contributions against HiGHS' coefficient
        # cutoff and absolute feasibility tolerance, without changing units
        # in the reported energy ledger or the feasible set.
        scale = math.sqrt(min(1.0, min((e for _, e in it_terms[t] if e), default=1.0)))
        m.row([(v, e / scale) for v, e in it_terms[t] + list(electrical)],
              hi=(data["grid_limit_kw"][t] - data["base_load_kw"][t]) * hours / scale)

    if compute_only:
        for t in range(horizon):
            grid_row(t)
        return m, starts, []

    z = m.var(lo=-math.inf, cost=1)
    store = data["storage"]
    hp_cop = data["heat_pump"]["cop"]
    backup_cop = data["backup"]["cop"]
    # Bind source directly to the schedule: tiny IT coefficients may be dropped
    # from its accounting equality. Each binary contribution can be capped at
    # hp_max because total output already has that bound (integer equivalence).
    source_fraction = (hp_cop - 1) / hp_cop
    hp_max = data["heat_pump"]["max_output_kw"] * hours
    charge_max = store["max_charge_kw"] * hours
    discharge_max = store["max_discharge_kw"] * hours
    source_outputs = [min(hp_max, hours * job["power_kw"] * data["recovery_fraction"] / source_fraction)
                      for job in data["jobs"]]
    recourse = []
    for scenario in data["scenarios"]:
        state = [m.var(hi=store["capacity_kwh"]) for _ in range(horizon + 1)]
        m.lo[state[0]] = m.hi[state[0]] = store["initial_kwh"]
        m.lo[state[-1]] = store["terminal_min_kwh"]
        dispatch = []
        worst = [(z, -1)] + [(v, -r) for v, r in revenue]
        for t, demand in enumerate(scenario["heat_demand_kwh"]):
            hd = m.var(hi=hp_max)
            hc = m.var(hi=min(hp_max, charge_max))
            sd = m.var(hi=discharge_max)
            b = m.var(hi=data["backup"]["max_output_kw"] * hours)
            hp_e = m.var(hi=hp_max / hp_cop)
            backup_e = m.var(hi=data["backup"]["max_output_kw"] * hours / backup_cop)
            # Keep electricity explicit in grid/cost rows. A tiny 1/COP
            # coefficient on large useful heat can otherwise disappear in HiGHS.
            hp_scale, backup_scale = math.sqrt(hp_cop), math.sqrt(backup_cop)
            m.row([(hd, 1 / hp_scale), (hc, 1 / hp_scale), (hp_e, -hp_scale)], 0, 0)
            m.row([(b, 1 / backup_scale), (backup_e, -backup_scale)], 0, 0)
            mode = m.var(hi=1, integer=True)
            m.row([(hd, 1), (hc, 1)], hi=hp_max)
            source_terms = [(hd, 1), (hc, 1)]
            for output, job, options in zip(source_outputs, data["jobs"], starts):
                source_terms.extend((v, -output) for s, v in options.items() if s <= t < s + job["duration"])
            m.row(source_terms, hi=0)
            m.row([(hd, 1), (sd, 1), (b, 1)], demand, demand)
            # Keep inventory-side flows explicit: balancing a row containing
            # both eta_charge and 1/eta_discharge can still erase one of them.
            charged = m.var()
            withdrawn = m.var()
            charge_scale = math.sqrt(store["charge_efficiency"])
            discharge_scale = math.sqrt(store["discharge_efficiency"])
            m.row([(charged, 1 / charge_scale), (hc, -charge_scale)], 0, 0)
            m.row([(withdrawn, discharge_scale), (sd, -1 / discharge_scale)], 0, 0)
            retained = 1 - store["loss_per_slot"]
            balance = [(state[t + 1], 1), (charged, -1), (withdrawn, 1)]
            initial_heat = retained * store["initial_kwh"] if t == 0 else 0
            if t:
                balance.append((state[t], -retained))
            scale = math.sqrt(retained) if t and retained else 1
            m.row([(v, coefficient / scale) for v, coefficient in balance],
                  initial_heat / scale, initial_heat / scale)
            m.row([(hc, 1), (mode, -charge_max)], hi=0)
            m.row([(sd, 1), (mode, discharge_max)], hi=discharge_max)
            grid_row(t, [(hp_e, 1), (backup_e, 1)])
            worst.extend((v, energy * rate[t]) for v, energy in it_terms[t])
            worst.extend([(hp_e, rate[t]), (backup_e, rate[t])])
            dispatch.append((hd, hc, sd, b, state[t], state[t + 1]))
        base_cost = sum(rate[t] * data["base_load_kw"][t] * hours for t in range(horizon))
        m.row(worst, hi=-base_cost)
        recourse.append(dispatch)
    return m, starts, recourse


def solver_info(result, seconds):
    gap = getattr(result, "mip_gap", None)
    return {"name": "scipy-highs", "status": int(result.status), "message": str(result.message),
            "mip_gap": float(gap) if gap is not None and math.isfinite(gap) else None,
            "seconds": seconds}


def empty_result(strategy, info):
    return {"schema_version": "1.0", "status": "infeasible" if info["status"] == 2 else "solver_limit",
            "strategy": strategy, "objective_net_cost": None, "schedule": [], "scenarios": [],
            "summary": {key: None for key in ("accepted_jobs", "rejected_jobs", "worst_net_cost", "expected_net_cost", "expected_carbon_kg", "expected_backup_heat_kwh", "expected_reused_source_kwh")},
            "solver": info, "limitations": list(LIMITATIONS)}


def chosen_starts(starts, x):
    return [next((s for s, v in options.items() if x[v] > 0.5), None) for options in starts]


def render(data, strategy, info, solution, starts, recourse):
    out = empty_result(strategy, info)
    out["status"] = "optimal" if info["status"] == 0 else "solver_limit"
    selected = chosen_starts(starts, solution)
    out["schedule"] = [{"id": j["id"], "accepted": s is not None, "start": s,
                        "finish": None if s is None else s + j["duration"]} for j, s in zip(data["jobs"], selected)]
    revenue = sum(j["revenue"] for j, s in zip(data["jobs"], selected) if s is not None)
    # The schedule, not a near-zero continuous equality, defines IT energy.
    it_energy = [data["slot_hours"] * sum(j["power_kw"] for j, s in zip(data["jobs"], selected)
                                        if s is not None and s <= t < s + j["duration"])
                 for t in range(len(data["prices"]))]
    # Preserve thermal solver values (including roundoff); never clip a violation.
    val = lambda v: float(solution[v])
    for scenario, dispatch in zip(data["scenarios"], recourse):
        rows = []
        for t, (hd, hc, sd, b, begin, end) in enumerate(dispatch):
            q = val(hd) + val(hc)
            hp_e = q / data["heat_pump"]["cop"]
            backup_e = val(b) / data["backup"]["cop"]
            base = data["base_load_kw"][t] * data["slot_hours"]
            rows.append({"slot": t, "it_kwh": it_energy[t], "base_kwh": base,
                         "source_available_kwh": data["recovery_fraction"] * it_energy[t],
                         "source_used_kwh": q - hp_e, "hp_output_kwh": q, "hp_electricity_kwh": hp_e,
                         "hp_direct_kwh": val(hd), "storage_charge_kwh": val(hc),
                         "storage_discharge_kwh": val(sd), "storage_start_kwh": val(begin),
                         "storage_end_kwh": val(end), "backup_heat_kwh": val(b), "backup_electricity_kwh": backup_e,
                         "heat_demand_kwh": scenario["heat_demand_kwh"][t], "grid_kwh": base + it_energy[t] + hp_e + backup_e})
        electricity = sum(r["grid_kwh"] * p for r, p in zip(rows, data["prices"]))
        carbon = sum(r["grid_kwh"] * c for r, c in zip(rows, data["carbon_kg_per_kwh"]))
        carbon_cost = carbon * data["carbon_price_per_kg"]
        net = electricity + carbon_cost - revenue
        if not all(math.isfinite(v) for v in (electricity, carbon, carbon_cost, revenue, net)):
            raise ValueError("Numerical result error: nonfinite scenario totals; check input scales")
        out["scenarios"].append({"id": scenario["id"], "electricity_cost": electricity, "carbon_kg": carbon,
                                 "carbon_cost": carbon_cost, "revenue": revenue,
                                 "net_cost": net, "slots": rows})
    # Scale first to avoid overflow when summing finite, very large weights.
    scale = max(s["weight"] for s in data["scenarios"])
    total = sum(s["weight"] / scale for s in data["scenarios"])
    weights = [s["weight"] / scale / total for s in data["scenarios"]]
    scenarios = out["scenarios"]
    accepted = sum(s is not None for s in selected)
    worst = max(s["net_cost"] for s in scenarios)
    out["objective_net_cost"] = worst
    out["summary"] = {"accepted_jobs": accepted, "rejected_jobs": len(selected) - accepted,
                      "worst_net_cost": worst,
                      "expected_net_cost": sum(w * s["net_cost"] for w, s in zip(weights, scenarios)),
                      "expected_carbon_kg": sum(w * s["carbon_kg"] for w, s in zip(weights, scenarios)),
                      "expected_backup_heat_kwh": sum(w * sum(r["backup_heat_kwh"] for r in s["slots"]) for w, s in zip(weights, scenarios)),
                      "expected_reused_source_kwh": sum(w * sum(r["source_used_kwh"] for r in s["slots"]) for w, s in zip(weights, scenarios))}
    if not all(math.isfinite(v) for v in out["summary"].values()):
        raise ValueError("Numerical result error: nonfinite summary; check input scales")
    return out


def thermal_bound_failure(data, selected):
    """Necessary fixed-schedule bounds, not a replacement thermal optimizer.

    Independent HP/backup/charge maxima deliberately relax shared electricity
    and charge-mode constraints. Even that optimistic inventory must stay
    nonnegative. Exact arithmetic preserves a tiny IT load beside ordinary heat.
    """
    f = Fraction
    hours = f(data["slot_hours"])
    store, hp, backup = data["storage"], data["heat_pump"], data["backup"]
    hp_cop, backup_cop = f(hp["cop"]), f(backup["cop"])
    retained = 1 - f(store["loss_per_slot"])
    charge_eff, discharge_eff = f(store["charge_efficiency"]), f(store["discharge_efficiency"])
    it = [hours * sum((f(j["power_kw"]) for j, s in zip(data["jobs"], selected)
                       if s is not None and s <= t < s + j["duration"]), f(0))
          for t in range(len(data["prices"]))]
    for scenario in data["scenarios"]:
        upper = f(store["initial_kwh"])
        for t, demand in enumerate(scenario["heat_demand_kwh"]):
            grid = (f(data["grid_limit_kw"][t]) - f(data["base_load_kw"][t])) * hours - it[t]
            if grid < 0:
                return "Fixed schedule exceeds grid capacity"
            output = min(f(hp["max_output_kw"]) * hours,
                         it[t] * f(data["recovery_fraction"]) * hp_cop / (hp_cop - 1), grid * hp_cop)
            backup_heat = min(f(backup["max_output_kw"]) * hours, grid * backup_cop)
            discharge = max(f(0), f(demand) - output - backup_heat)
            if discharge > f(store["max_discharge_kw"]) * hours:
                return "Fixed schedule exceeds useful discharge capacity"
            charge = min(output, f(store["max_charge_kw"]) * hours)
            upper = min(f(store["capacity_kwh"]), retained * upper + charge_eff * charge - discharge / discharge_eff)
            if upper < 0:
                return "Fixed schedule exhausts optimistic thermal inventory"
        if upper < f(store["terminal_min_kwh"]):
            return "Fixed schedule cannot reach terminal inventory even with optimistic charging"
    return None


def plan(data, strategy="joint"):
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown strategy: {strategy}")
    validate(data)
    solver_runtime()  # Cold imports are startup, not optimization work.
    if strategy == "no-heat":
        data = dict(data, recovery_fraction=0)
    if strategy == "no-storage":
        storage = dict(data["storage"])
        storage.update({key: 0 for key in ("capacity_kwh", "initial_kwh", "terminal_min_kwh", "max_charge_kw", "max_discharge_kw")})
        data = dict(data, storage=storage)  # Never mutate the user's input.
    with SOLVER_LOCK:
        begin = time.monotonic()
        fixed = None
        stages = []
        if strategy == "compute-first" and data["jobs"]:
            model, starts, _ = build(data, compute_only=True)
            result = model.solve(SOLVE_SECONDS - (time.monotonic() - begin))
            stage = solver_info(result, time.monotonic() - begin)
            stages.append(stage)
            if result.status != 0 or result.x is None:
                return empty_result(strategy, stage)
            fixed = chosen_starts(starts, result.x)
            failure = thermal_bound_failure(data, fixed)
            elapsed = time.monotonic() - begin
            if failure and elapsed < SOLVE_SECONDS:
                info = {"name": "exact-thermal-bound", "status": 2, "message": failure,
                        "mip_gap": None, "seconds": elapsed, "stages": stages}
                return empty_result(strategy, info)
        model, starts, recourse = build(data, fixed=fixed)
        remaining = SOLVE_SECONDS - (time.monotonic() - begin)
        if remaining <= 0:
            info = {"name": "scipy-highs", "status": 1, "message": "Strategy time budget exhausted before recourse", "mip_gap": None, "seconds": time.monotonic() - begin, "stages": stages}
            return empty_result(strategy, info)
        result = model.solve(remaining)
        info = solver_info(result, time.monotonic() - begin)
        if stages:
            info["stages"] = stages
        if result.x is None or result.status not in (0, 1):
            return empty_result(strategy, info)
        return render(data, strategy, info, result.x, starts, recourse)


class Handler(BaseHTTPRequestHandler):
    server_version = "HeatPact/0.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def send(self, status, payload, kind="application/json; charset=utf-8"):
        body = json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("utf-8") if not isinstance(payload, bytes) else payload
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/health":
            self.send(200, {"status": "ok"})
        elif path == "/api/demo":
            self.send(200, loads((ROOT / "demo.json").read_text(encoding="utf-8")))
        else:
            assets = {"/": ("index.html", "text/html"), "/index.html": ("index.html", "text/html"),
                      "/style.css": ("style.css", "text/css"), "/app.js": ("app.js", "text/javascript")}
            asset = assets.get(path)
            if asset is None:
                self.send(404, {"error": "Not found"})
                return
            frontend = ROOT / "frontend"
            file = frontend / asset[0]
            if file.resolve().parent != frontend.resolve() or not file.is_file():
                self.send(404, {"error": "Not found"})
                return
            self.send(200, file.read_bytes(), asset[1] + "; charset=utf-8")

    def do_POST(self):
        self.close_connection = True  # Never reuse a connection with an unread/invalid body.
        if urlsplit(self.path).path != "/api/plan":
            self.send(404, {"error": "Not found"})
            return
        try:
            if self.headers.get("Transfer-Encoding") is not None:
                raise ValueError("Transfer-Encoding is not supported; use Content-Length")
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
                raise ValueError("One nonnegative Content-Length is required")
            size = int(lengths[0])
            if size > MAX_BODY:
                self.send(413, {"error": "JSON body exceeds 1 MB"})
                # Deliver the rejection before closing an unread upload; Windows
                # otherwise resets the connection and hides the 413 from clients.
                self.connection.shutdown(socket.SHUT_WR)
                remaining = MAX_BODY + 1
                try:
                    while remaining:
                        chunk = self.rfile.read1(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                except (TimeoutError, ConnectionError):
                    pass  # Response is complete; rejected upload cleanup is bounded.
                return
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("Incomplete JSON body")
            request = loads(raw.decode("utf-8"))
            if not isinstance(request, dict) or set(request) != {"input", "strategy"}:
                raise ValueError("Expected {input: object, strategy: string}")
            output = plan(request["input"], request["strategy"])
        except (ValueError, UnicodeError, RecursionError, OverflowError) as exc:
            self.send(400, {"error": str(exc)})
            return
        except TimeoutError:
            self.send(408, {"error": "Request body timed out"})
            return
        self.send(200, output)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("plan", "compare"):
        p = sub.add_parser(command)
        p.add_argument("input", type=Path)
        if command == "plan":
            p.add_argument("--strategy", choices=STRATEGIES, default="joint")
    p = sub.add_parser("serve")
    p.add_argument("--port", type=int, default=8787)
    args = parser.parse_args(argv)
    if args.command == "serve":
        with Server(("127.0.0.1", args.port), Handler) as server:
            print(f"Heat Pact: http://127.0.0.1:{server.server_port} (planning only)", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
        return 0
    try:
        data = loads(args.input.read_text(encoding="utf-8"))
        validate(data)
        output = plan(data, args.strategy) if args.command == "plan" else {s: plan(data, s) for s in STRATEGIES}
        print(json.dumps(output, ensure_ascii=True, allow_nan=False, indent=2))
        return 0
    except (ValueError, OSError, OverflowError, RecursionError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
