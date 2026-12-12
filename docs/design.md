# Heat Pact：计算准入与热需求承诺

## 产品任务

一个已有热回收设备的站点运营者，输入待接收的计算任务及硬期限、计算功率、电价、电网容量、热泵/储热参数和多个热需求场景，输出接收决定、排程及逐场景热调度。首个使用者自己掌握输入与决定，无需云厂商、供热市场或整个行业采用新协议。

[决策] 本轮完成算热规划产品。跨领域研究建议下一候选为“跨订单保留高品质再生料的全期配料”，原因是现场部署依赖更少；该建议不被解释为已验证需求，也不覆盖本产品的可执行交付目标。

## Genesis 的机制迁移

供体是多输出生产、库存控制和任务准入：同一电力输入同时推进计算并产生低品位源热；热库存把供热机会迁移到后续时段；有限功率下的准入决定先于执行。接收域的控制是作业开始与接受/拒绝、热泵出力、储热充放和备用供热。

必须保持的区别：计算功率不是有用热功率；基础负载不算可回收源热；热泵输出等于所用源热加电耗。模型采用 `Q*(1-1/COP) <= recovery_fraction*IT_energy`，同时在电表计入 `Q/COP`。COP 和回收率需要使用者按温度及设备确定，本模型不从额定功率推断。

改变的产品对象是“任意计算排程完成后尝试利用余热”到“在给定热需求约束下决定接受哪些任务”。这是一种可检验的产品工作流，经典两阶段鲁棒 MILP 和 admission control 可能覆盖全部数学机制。

## 共同决定与场景补救

任务接受和开始时间在需求场景揭晓前固定。各场景分别优化热泵、充放热和备用供热。电网容量约束逐场景成立；主目标是最小化最坏场景电费加碳成本减任务收入。场景权重仅用于展示期望值，不改变最坏场景目标。

这允许完整场景内预知。未实现同一历史下控制相同的场景树、滚动预测控制或预测误差置信覆盖。计划不是因果实时控制策略。

储热先按每槽损耗衰减，再充入 `charge_efficiency*heat`，放出有用热时扣除 `heat/discharge_efficiency`。二进制模式禁止同时充放；储热、热泵、备用和电网均有限额。备用供热不为储热充能。未回收的源热可以排弃，不给收益抵扣。

## 可区分干预与强基线

- `compute-first` 固定只看计算账的准入/排程，再按完全相同热模型调度。它可能更贵或不可行；其失败不能被解释为所有现有优化器失败。
- `no-heat` 和 `no-storage` 分别关闭回收和储热，其他输入保持一致并重新求解。对输入中不需要热或没有跨时段机会的情况，预期不存在相应收益。
- 直接全期 MILP 是强算法基线，PyPSA 加相同作业/准入约束也可表达相关任务。没有与完整 PyPSA/商业调度器的实测比较，因此不作算法优越性主张。
- 外部小问题枚举与逐行能量复算检查消费者可见正确性。合成构造用于暴露机制与边界，不能作为用户需求、真实减排或现场可靠性证据。

## 一手资料

采集日期：2026-12-13。原文引用短摘录，权利归原作者。

| 来源 | 决定性原文 | 对模型的约束 |
| --- | --- | --- |
| [PyPSA：热泵与储热](https://docs.pypsa.org/latest/examples/power-to-heat-water-tank/) | “The hot water tank has a standing loss of 1% of its state of charge per hour.” | 损耗是已有基线；1% 只是官方例子，本产品参数由输入给定。 |
| [PyPSA：多输出 CHP](https://docs.pypsa.org/latest/examples/chp-fixed-heat-power-ratio/) | “In this example, the CHP is modelled as a `Link` component with two output buses: one for electricity and one for heat.” | 共享输入、多输出不能重复记账；服务器不同于 CHP，不能照抄热电系数。 |
| [PyPSA：单节点部门耦合](https://docs.pypsa.org/latest/examples/sector-coupling-single-node/) | “To model heat pumps, first we have to calculate the coefficient of performance (COP) profile based on the temperature profile of the heat source.” | COP 与温度有关，本产品固定 COP 是输入近似，未模拟热分层。 |
| [Qarnot](https://qarnot.com/en/) | “Up to −80% CO₂ emissions thanks to our proprietary heat reuse technology.” | 已有商业算热类别；不将厂商自报比例转移为本产品效果。 |
| [Carbon-Aware Load Scheduling](https://github.com/anacodicAI-labs/carbon-aware-load-scheduling) | “The budget, not the flexibility, sets the ceiling.” | 逐时功率约束和硬期限不可漏；该仓结果是作者报告，未在本项目重现。 |
| [CompOpt](https://github.com/HewlettPackard/compopt) | “It provides Gymnasium-compatible environments for workload scheduling, compute budgeting, and energy / water / cost-efficient liquid cooling” | 已有联合计算与冷却研究工具，不能将耦合优化本身声称首创。 |
| [同题论文出版登记](https://api.crossref.org/works/10.1109/cac63892.2024.10865439) | “Multi-Objective Optimal Scheduling of Energy and Computational Workload in Green Data Centers Considering Waste Heat Recovery” | 仅取得元数据，正文范围未知；不能宣称不存在同题先例。 |

PyPSA 各页面同属一个来源谱系。公开资料确认问题与既有技术存在；没有站点访谈、真实作业/温度数据或支付/复用证据。产品是否值得继续扩大，应由这些输入和真实使用决定。
