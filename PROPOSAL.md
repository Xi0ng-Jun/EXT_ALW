# ALW 外部自动优化方法对照方案（候选比较与实验协议）

**状态：仅方案设计（零线上调用、不触碰任何在途实验）。**  
**撰写日期：** 2026-12-09  
**前置依据：** [ALW-external-optimizer-handoff-2026-12-09.md](file:///home/wabiwabi/silicon-notebook/benchmark-deepeval/.worktrees/harness-builder/.agents/worktrees/hb-dsh-alw/ALW-external-optimizer-handoff-2026-12-09.md)、[method-design.md](file:///home/wabiwabi/silicon-notebook/benchmark-deepeval/.worktrees/harness-builder/docs/method-design.md)、[scenario-interface.md](file:///home/wabiwabi/silicon-notebook/benchmark-deepeval/.worktrees/harness-builder/docs/scenario-interface.md)

---

## 0. 运行器仓库、实验提交与被测 `v0` 溯源对齐（依据交接 §6.1）

所有外部优化对照**严禁**以本机工作树当前 `HEAD`（DSH 工作树 `c36e379` 或父工作树 `feat/hb-onboarding` 的 `b312377`）替代历史实验提交，必须严格绑定下列三元组（运行器源码提交 + 入口文件 SHA-256 + 被测 `v0` 快照哈希）：

| 对齐维度 | 轨道 A：Claude Code 实验线（高动态范围 / 低单题 Token） | 轨道 B：DSH 实验线（预登记硬预算 / 全参数审计已完成） |
|---|---|---|
| **主机运行器仓库 · 分支** | `Xi0ng-Jun/harness-builder` · `feat/hb-alw` | `Xi0ng-Jun/SN_benchmark` · `hb-dsh-alw` |
| **实验主机 Git 提交** | `23123b4bc2a0b325ab56b97a296469c67d782551` | `974f8e6c09788a14a9704770f2b25615ff0d1047` |
| **`side_exam.py` 原版 SHA-256** | `741528c576fefc6348d8af5747f12b9daead714d6a60df8d52dc8bdc2466a2ec` | `9aa19dc8876ad84baefb80f2010998bb5fb6cef77aec899b7b8e51730559b6` |
| **服务器被测 `v0` 快照位置** | `$R/hb-alw-dev-01/harness/versions/v0` | `$R/hb-alw-dsh-formal-01/state/harness/versions/v0` |
| **被测 `v0` 快照哈希** | 前缀 `1ed4a20019e7`（开跑前以 `v0.json` 全长哈希校验） | `dabd6037dc1fcbe106124f95e0f4ef0f066f9fd0bae94a398f5566ba887bab8b` |
| **做题镜像与产品固定版本** | `ssap-alw-agent:2.1.302`（Claude Code `2.1.302`），Harbor `0.24.0` | `ssap-alw-agent:2.1.302` + `@deepseek-ai/dsh@0.2.2-rc.3`（Node `24.20.0`），Harbor `0.24.0` |
| **固定底层模型与设置** | 请求部署名 `ExternalAPI-Physical-Design-deepseek-v4-1-flash-volcengine-public`（核验响应 `deepseek-v4-1-flash-261017`），thinking 开，`effort=max`，单题主机上限 `11700s`（含 `900s` 预留），并发 `4` | 同左（`reasoningEffort=max`，`run_seconds=11700`，并发 `4`，由 `launch.py` 与网关 `request_params` 双重核验） |
| **内部方法（`harness_builder`）对标终点** | 最终提名版 **`v9`**（待做 `deliver` 与留出测；开发实耗 `6,819` 请求 / `~6.89 亿` tokens / `~43.3h`，无预设上限；`v5` 仅作中间快照附报） | 最终冻结版 **`v22`**（哈希前缀 `100d0dcf14ef`，已过 `deliver` 与 `x0001` 正式考；预登记双上限 `48h` + `12,000` 共享请求，实耗 `23h20m` / `12,000` 请求） |

> **关键红线：** 两条轨道的预算口径、单题 Token 消耗（Claude `v0` 约 `3,050 万`/题 vs. DSH `v0` 约 `1.84 亿`/题）及线上参数审计深度不同，**绝不跨轨道混算预算或把 Claude 无预设上限开发与 DSH `12k` 硬上限称作同预算**。外部优化器选定哪条轨道，就完全锁死在该轨道的提交、`v0` 哈希与预算制度内。

---

## 1. 一页候选外部优化方法比较

ALW 的核心特征是**评估极贵**（单题满跑近 3 小时、几千万至两亿 tokens）且**奖励强门控**（`analoglayoutworld-paper-v1` 中 DRC/LVS/形状面积未过门时标量分长期停在 `0.0` 或 `0.10`）。因此需排除依赖数百次黑盒采样的传统离散搜索（如 OPRO、MIPROv2），聚焦**高样本效率、能消费执行轨迹文本反馈**的三类公开方法：

| 维度 | 候选 1（仅提示/指令搜索）<br>**GEPA-Prompt** | 候选 2（外环全历史 Harness 优化 · **推荐主对照**）<br>**Meta-Harness** | 候选 3（开放种群归档 + 代码自修改）<br>**Darwin Gödel Machine (DGM)** |
|---|---|---|---|
| **公开论文与开源实现** | Agrawal et al., *GEPA: Reflective Prompt Evolution Can Outperform RL* ([arXiv:2507.19457](https://arxiv.org/abs/2507.19457))；[`gepa-ai/gepa`](https://github.com/gepa-ai/gepa) / `dspy.GEPA` | Lee et al. (Stanford IRIS), *Meta-Harness: End-to-End Optimization of Model Harnesses* ([arXiv:2603.28052](https://arxiv.org/abs/2603.28052))；[`stanford-iris-lab/meta-harness`](https://github.com/stanford-iris-lab/meta-harness) | Zhang et al. (Sakana AI), *Darwin Gödel Machine: Open-Ended Evolution of Self-Improving Agents* ([arXiv:2505.22954](https://arxiv.org/abs/2505.22954))；[`jennyzzt/dgm`](https://github.com/jennyzzt/dgm) |
| **优化对象（可编辑范围）** | **仅系统提示/指令文本**：Claude 线仅改 `harness/CLAUDE.md`；DSH 线仅改固定槽位注入的 `playbook/AGENTS.md`（不改工具、脚本或产品代码） | **完整 `harness/` 目录**（与 `harness_builder` 完全同范围：`start`、提示、`bin/` 或 `tools/` 脚本、hooks 及允许改动的 `product/` 源码） | **完整 `harness/` 目录**（同左：提示、自定义工具脚本、控制流包装与允许的产品源码） |
| **消费什么反馈** | 官方标量分 + **结构化诊断文本（ASI）**：从公开判分 `metrics.json`（`lvs_pass`、`shape_ok`、`low_fill`、`raw_area_ratio`）、DRC/LVS 摘要及做题轨迹尾部提取的自然语言诊断；维护 **12 题逐题 Pareto 前沿** | **全量历史文件系统**：只读挂载历代候选的完整源码、官方判分公开输出及完整原始做题轨迹（供提议 agent 用 `grep`/`cat` 自主归因），**但无环境交互探针** | 父代候选源码 + 父代在练习子集上的失败日志/官方判分输出 + 种群归档树上的历史得分与新颖度（子代数）权重 |
| **能否从同一 `v0` 起步** | **能**。Claude `v0`（`1ed4a20019e7`）本身支持非空 `CLAUDE.md` 自动追加，空文件即精确 `v0`；DSH 需固定只读模板槽（需注明微小接入差异） | **100% 精确同一 `v0` 起步**（Claude `1ed4a20019e7` 或 DSH `dabd6037dc1f` 原样作为第 0 代） | **100% 精确同一 `v0` 起步**（`v0` 作为归档树根节点 `gen_0`） |
| **如何接入现有运行器** | 宿主机运行上游 `gepa` 库：反思 LLM 调用指向 `Gateway`；`evaluator` 把候选写成新版本目录，直接调 `harness_builder` 的 `Runner.run()`（复用原版 `run.py`/`score.py`/`invalid.py`） | 宿主机按 `meta-harness` 外环协议交替执行：① `propose`（在断网开发容器内启动同款 coding agent，只读挂 `/tasks`、`/materials`、`/history`，**不提供 `hb enter/score/run`**，写出新 `harness/`）；② `evaluate`（宿主机调 `Runner.run()` 批量跑练习题并写回 `/history`） | 宿主机运行 DGM 外环归档器：每轮按得分+探索权重采样父代，启动断网开发容器做单次代码变异（无 `hb enter/score`），再经 `Runner.run()` 做 `2 → 6 → 12` 题分级筛选入库 |
| **额外模型或训练数据** | **无**。反思模型与 solver 同为固定 `deepseek-v4-1-flash-261017`，只读同一份 12 题材料 | **无**。提议 agent 与 solver 同为固定 `deepseek-v4-1-flash-261017`，只读同一份 12 题材料 | **无**。变异 agent 与 solver 同为固定 `deepseek-v4-1-flash-261017`，只读同一份 12 题材料 |
| **核心优缺点与适用性** | **优点**：上游算法纯净、零容器耦合、极省开发请求（每次变异仅 1 次反思调用），直接测出“纯提示词进化”上限。<br>**局限**：不能造工具/改控制流，单独作主对照会有编辑范围不对称 | **优点**：与本方法**能力边界完全对齐**且原生面向 Harbor 基准；精确隔离出核心机制差异——**“外环静态读日志 + 黑盒整跑评估” vs. 本方法“内环 `enter` 试工具 + `score` 零模型判卷 + 变长 `run` 的多保真度主动工程”** | **优点**：分级筛选省评估预算。<br>**局限**：种群树分支需要较多代数（通常数十代）才能体现开放进化优势；在 ALW 仅能支撑约 5–8 次候选评估的预算下，种群退化为高方差随机分支 |

### 1.1 主对照推荐与对照组合建议

1. **推荐主对照（同范围核心算法对照）：`Meta-Harness`（`stanford-iris-lab/meta-harness`）**
   - **科学说服力最强：** 它与 `harness_builder` 共享**完全相同的可编辑范围（全 `harness/`）**、**同一 `v0`**、**同一底层模型与 coding agent 外壳**以及**全量原始轨迹可读权限**，不存在“本方法能写 Python 工具而对照只能改提示词”的降维不公平。
   - **精准命中本方法的核心架构贡献：** `Meta-Harness`（包括 `OpenEvolve`、`DGM` 等几乎所有外环方法）本质都是 **`Propose(读历史日志) → Outer-Loop Batch Rollout(黑盒整跑做题)`**。在单题 3 小时且涉及 `gdsfactory`/`KLayout`/`Magic`/`ngspice` 复杂 PDK 接口的 ALW 上，没有 `hb enter`（零模型成本进练习容器试跑 EDA 脚本）和 `hb score`（零模型成本调官方判卷器测半成品 GDS），外环提议器写出的辅助工具极易在实跑中撞上接口/DRC/LVS 低级错误，每一次试错都要烧掉数千万至上亿 solver tokens。
2. **推荐增设的低成本范围对照（Prompt-Only Scope Control）：`GEPA-Prompt`（`gepa-ai/gepa`）**
   - 直接调用未修改的上游 `gepa` Pareto 反思进化引擎，仅搜索提示词（注：`gepa.optimize_anything` 亦可切到多文件字典模式，但单次无 Shell 调用写 SKY130 脚本成活率远低于 agentic 提议器，故 `GEPA` 最适合作为**纯提示/指令进化天花板**对照）。
   - 同时回应历史交接中的悬留问题（“只加提示不给工具能到多少分”）：若 `GEPA-Prompt` 卡在 `0.15–0.25`、`Meta-Harness` 受限于外环整跑次数卡在中段、而 `harness_builder` 显著领先，则同时证成了**“必须优化可执行 Harness 而非仅提示词”**与**“贵任务必须靠多保真度主动环境探测（`enter`+`score`）而非纯外环 Rollout”**两条核心论点。

---

## 2. 可复现主对照实验协议（Reproducible Protocol）

### 2.1 做题框架锚点选择（二选一锁定，优先推荐轨道 A，附轨道 B 无缝参数）

- **默认主推锚点——轨道 A（Claude Code，`23123b4`，`v0 = 1ed4a20019e7`）：**
  - **理由：** 信号动态范围大（练习 `v0` `0.0917` → `v5` 40 题 `0.5484`），单题推理仅约 `3,050 万–3,710 万` tokens（比 DSH 省约 5–6 倍 token），同等开销下外环方法能完成足够代数（5–7 轮迭代）。
  - **公平性前置补齐（必做）：** ① 完成已在队列中的 `Claude v0` 留出 `14+14` 测量；② 对 `hb-alw-dev-01` **最终提名版 `v9`** 执行正式 `deliver` 检查与 `14+14` 测量（主表以 `v9` 对标外部方法，不拿中途抽检的 `v5` 充当最终交付；另强烈建议对 `v9` 与外部方法交付物同跑 `side_exam.py --no-model` 以剥离“纯预生成引擎分”与“模型增益分”）；③ 外部方法开发预算设为**严格不劣于 `hb-alw-dev-01` 全程实耗（`6,819` 请求 / `6.89 亿` tokens / `43.3h`）的硬上限**，并在论文中如实声明为“事后实耗对齐（ex-post realized-budget parity）”，同时披露早期 Claude 请求缺网关级 `request_params` 落盘、仅由 `run.py`/`container/claude` 锁定 `reasoning_effort=max`。
- **备选严格预登记锚点——轨道 B（DSH，`974f8e6`，`v0 = dabd6037dc1f`）：**
  - **理由：** 若要求**零事后预算争议且无需补测内部 `v9`**，DSH `hb-alw-dsh-formal-01` 已具预登记硬上限（`48h` + `12,000` 共享请求）、完整网关 `request_params` 审计及已完成的 `v0` vs `v22` `x0001` 正式考。
  - **代价与风险：** DSH 单题耗约 `1.84 亿` tokens，`v22` 在原留出 14 题仅比 `v0` 高 `+0.0268`（`0.1411` vs `0.1143`）、前 26 题合并低 `-0.0177`；两臂均贴近 `0.10` 几何地板，可能出现地板效应（区分度不足），或纯提示基线因不破坏 `TIA`/`comparator` 原生表现而在 26 题上反超 `v22`。

### 2.2 两臂严格共享的不变条件

1. **起始快照与隔离状态：** 从与内部实验**逐字节一致的 `v0` 目录哈希**复制起步；外部方法使用全新独立目录 `$R/hb-alw-ext-<method>-<track>-01`，**绝不挂载、写入或覆盖现有状态目录、老账本或冻结场景**。
2. **模型、网关与求解上限：** 所有调用（外部优化器的提议/反思请求 + 候选评估的做题请求）**100% 经由同一 `harness_builder.gateway.Gateway`** 转发并记入新状态目录的 `model-requests.jsonl`，锁定同一部署名 `ExternalAPI-Physical-Design-deepseek-v4-1-flash-volcengine-public`（核验响应 `deepseek-v4-1-flash-261017`）、`effort=max`、单题上限 `run_seconds = 11700`（含 `900s` 预留）、评分上限 `3900s`、并发 `parallel_runs = 4`。
3. **材料与信息边界（防泄漏）：**
   - 仅开放与内部实验完全相同的 **12 道练习题**公开目录（`/tasks`）及锁定的 **12 道练习题 `v0` 基线允许材料**（`/materials`：轨迹、工作区、交卷、用量与公开 `metrics.json`/DRC/LVS 摘要，去除了仅适用于 `hb` 内环 CLI 的操作说明，换为外环候选目录契约说明：`start` 可执行 + `MANIFEST.md` 非空）。
   - **严禁泄漏：** 原留出 `14` 题与额外 `14` 题此前已对研究者可见；**任何题名、网表、得分、报错归纳或针对 `14+14` 电路拓扑的人工启发式均不得写进外部优化器的提示词、超参或筛选子集**。报告中必须写明 `14+14` 为“对优化器严格盲隔离、但研究者此前已观测过内部结果的固定留出集”，不得宣称为研究者从未见过的全新密封集。
4. **外环候选评估与分级筛选机制（适配高成本物理基准）：**
   - 第 0 代直接复用 `/materials` 中已有的 12 道练习题 `v0` 基线记录（不重复扣开发预算，与 `harness_builder` 开局拥有的基线信息完全对称）。
   - 为避免在 12 题全跑上仅能迭代 1–2 轮，遵循 `Meta-Harness` / `DGM` / `GEPA` 标准小批量协议：预先按 `facts.json` 电路簇固定 **4 道分层代表练习题**作为快速筛查集 $B_4$（覆盖单级 OTA `ota-5t`、多级/反馈运放 `fd-two-stage-miller`、振荡器 `low-power-oscillator-2mhz`、比较器/跨阻 `local-comparator`；仅依据 `facts.json` 簇结构静态选定，不看留出集）；在 `GEPA-Prompt` 中按其原生协议每步采样 $b=3$ 题。
   - **晋级规则：** 候选 $v_k$ 先在筛查集 $B_4$ 上经 `Runner.run()` 实跑并由官方 `score.py` 判卷；仅当 $B_4$ 均分高于当前最优（或均分持平但 LVS/DRC 通过数更高）时，才补跑其余 $8$ 道练习题以更新 12 题全集最优记录。
   - **无效运行重试：** 开发评估与最终考试统一执行原场景 `invalid.py`（仅网关等待超阈值 `gateway_wait_share_max = 0.35`、agent 未启动或判卷器基础设施故障判 `invalid`，最多重试 `invalid_reruns = 1` 次；`scored: 0` 或 `no_score` 有效失败均计 `0` 分，**严禁因低分重跑**）。
5. **预算硬停止、冻结与考试规则：**
   - `Gateway` 实时累计 `proposer/reflection + dev solver runs` 总量；一旦触达开发预算上限（请求数、总 Token 或墙钟时间任一到顶），在途请求结束后立即封账，不再发起新迭代。
   - **冻结选择（无人工挑拣）：** 按固定确定性规则自动选定交付版本 $v^*$——优先取已完成 12 道练习题评估中**练习 12 题官方均分最高**的版本（平局依次比 LVS 通过数、DRC 通过数、更早版本号；若无任何新版本晋级满 12 题，则取 $B_4$ 筛查均分最高且高于 `v0` 同 4 题均分的版本，否则退回 `v0`）。
   - **独立交付检查与留出考试：** 对冻结的 $v^*$ 执行主机 `deliver`（全新临时目录跑 1 道练习题验证退出码与收卷通路，不计入开发预算）→ 通过后用与 §0 完全一致的 `side_exam.py`（或 `exam`）在 `heldout14` 与 `remaining14` 上各跑 `repeats = 1` 次（并发 4），若在轨道 A 同步加跑 `--no-model` 归因。
6. **统计与报告口径：**
   - **主指标：** 同题配对差 $\Delta_i = s_i(\text{Ours}) - s_i(\text{Ext})$ 及配对与 `v0` 的差值（分别报 `heldout14`、`remaining14` 及合并 `28` 题留出集；`practice12` 单列为开发内表现，不混入留出盲测结论），并报配对 bootstrap 置信区间 / Wilcoxon 符号秩参考、GDS 提交数、DRC 通过数、LVS 通过数。
   - **完整性披露：** 必须逐项并报有效计入分母（如 `14/14`）、总尝试数、`invalid` 重跑次数与原因、开发阶段总请求/总 Token/墙钟时间、考试阶段单题平均推理 Token 与墙钟时间。

---

## 3. 预计请求量、Token 与墙钟时间成本测算

单题推理经验值取自本地归档实测（[claude-v5-v0-40-tasks-updated.csv](file:///home/wabiwabi/silicon-notebook/benchmark-deepeval/.worktrees/harness-builder/docs/alw-first-pass-1208/claude-v5-v0-40-tasks-updated.csv)、[handoff-2026-12-03.md](file:///home/wabiwabi/silicon-notebook/benchmark-deepeval/.worktrees/harness-builder/docs/logs/handoff-2026-12-03.md)、[ANALYSIS.md](file:///home/wabiwabi/silicon-notebook/benchmark-deepeval/.worktrees/harness-builder/docs/hb-alw-dsh-formal-01-logs/development/ANALYSIS.md)）：
- **Claude Code 单题满跑：** 约 `120–250` 请求、`3,050 万–3,710 万` tokens、墙钟 `76–181` 分钟（4 并发每批 4 题约 `2.5–3.0h`）。
- **DSH 单题满跑：** 约 `350–400` 请求（16 次开发实跑共 `5,967` 请求，均 `373` 请求/题）、`1.84 亿` tokens、墙钟约 `2.2–3.0h`（4 并发每批 4 题约 `2.5–3.0h`）。

### 3.1 外部方法单臂全流程成本（按所选轨道分别测算）

| 阶段 | 轨道 A：Claude Code 锚点（推荐）<br>对标 `hb-alw-dev-01` 实耗（`6,819` 请求 / `6.89 亿` tok / `43.3h`） | 轨道 B：DSH 锚点（备选严格预登记）<br>对标 `hb-alw-dsh-formal-01` 上限（`12,000` 请求 / `48h`） |
|---|---|---|
| **1. 离线接口与沙盒探针** | `0` 请求 / `0` token / `~15 min`（纯本地/容器断网与假路由检查） | `0` 请求 / `0` token / `~20 min`（复用 `offline-route` + 外环沙盒探针） |
| **2. 单题通路准入（用户确认后）** | `~50–150` 请求 / `~1,500 万` tok / `~0.5h`（`--seconds 1800` 跑 1 题） | `~100–200` 请求 / `~4,000 万` tok / `~0.5h`（`--seconds 1800` 跑 1 题） |
| **3. 开发预算硬上限（含提议 + 练习评估 solver 调用）** | 设 **`7,500` 共享请求 + `10.0 亿` 总 tokens + `45h` 墙钟**（三项指标均严格 $\ge$ 内部 `v0→v9` 实耗，消除无预设上限争议）：<br>• `Meta-Harness`：约 `5–6` 轮提议（提议器共 `~1,200` 请求 / `~1.5 亿` tok）+ 约 `22–24` 次练习题实跑（如 5 轮 $B_4$ 筛查 + 1–2 次补齐其余 8 题，约 `3,500–4,800` 请求 / `~7.5–8.5 亿` tok），墙钟约 **`18–24h`**（4 并发）。<br>• `GEPA-Prompt`（若加跑）：反思仅 `~15` 请求，可跑约 `26–28` 次练习题实跑（`~8–9` 步进化），约 `4,000–5,500` 请求 / `~8.5–9.5 亿` tok，墙钟 **`18–22h`**。 | 设 **`12,000` 共享请求 + `48h` 墙钟**（与内部 DSH 完全同上限）：<br>• `Meta-Harness`：约 `4–5` 轮提议（提议器共 `~2,000–2,500` 请求）+ 约 `24–26` 次练习题实跑（约 `9,000–9,600` 请求 / `~44–48 亿` tok），触达 `12,000` 请求硬顶，墙钟约 **`18–24h`**（4 并发）。<br>• `GEPA-Prompt`（若加跑）：反思仅 `~15` 请求，约 `30` 次练习题实跑（`~11,200` 请求 / `~55 亿` tok），墙钟 **`22–26h`**。 |
| **4. 交付检查（`deliver` 1 题）** | `~150–250` 请求 / `~3,500 万` tok / `~2.5–3h` | `~370` 请求 / `~1.8 亿` tok / `~2.5–3h` |
| **5. 留出考试（`heldout14` + `remaining14` = 28 题，并发 4）** | 外部冻结版 $v^*$ 跑 28 题：约 `4,000–6,500` 请求 / **`~9.5–10.5 亿` tok** / **`~18–22h`**（若仅先考 `heldout14` 则减半为 **`~5 亿` tok / `~9–11h`**）。<br>*注：轨道 A 另需补跑内部最终版 `Claude v9` 留出考（同量级 `~18–22h`）；`--no-model` 仅引擎归因 0 token、28 题约 `1–2h`。* | 外部冻结版 $v^*$ 跑 28 题：约 `10,000–11,500` 请求 / **`~50–54 亿` tok** / **`~18–22h`**（若仅先考 `heldout14` 则减半为 **`~26 亿` tok / `~9–11h`**）。<br>*注：内部 `DSH v0` 与 `v22` 的 `heldout14` 及 `v22` 的 `remaining14` 已跑完，无需重跑内部方法。* |

> **并发叠加提醒：** 服务器同一网关若与在途补测（如 `Claude v0` 或 `DSH v0` 恢复）并发叠加，网关排队可能触发 `gateway_wait_share_max > 0.35` 导致 `invalid`。**必须等当前在途补测空闲后再启动外部方法的线上阶段。**

---

## 4. 待用户决定的事项（确认前不写运行状态、不发任何模型请求）

1. **先做服务器只读核账（交接 §5.3 & §6.1）：** 是否先由你在服务器跑交接文档 §5.3（第 57–64 行）与 §6.1（第 90–92 行）的两段只读命令，回传当前 `DSH v0/v22` 额外 14 题、`Claude v0` `14+14` 的实时完成状态以及 `side_exam.py` SHA-256 校验结果？
2. **锁定主对照框架轨道（轨道 A `Claude Code 23123b4` vs. 轨道 B `DSH 974f8e6`）：**
   - 选 **轨道 A（Claude Code）**：动态范围大（`0.09 → 0.55`）、省 5 倍 Token，但需顺带给内部最终提名版 `Claude v9` 补做交付与留出考试，并采用“不劣于 `hb-alw-dev-01` 实耗”的事后对齐预算（`7,500` 请求 / `10 亿` tok / `45h`）。
   - 选 **轨道 B（DSH）**：`12,000` 请求 + `48h` 预登记预算和参数审计 100% 现成、无需补跑内部臂，但单题 Token 高且内部 `v22`（`0.141`）与 `v0`（`0.114`）本身分差很小。
3. **锁定外部优化方法组合：**
   - **方案 I（单主对照，最省算力）：** 仅跑 **`Meta-Harness`**（同可编辑范围外环全历史对照，直击“外环批量 Rollout vs. 内环 `enter/score` 主动工程探针”）。
   - **方案 II（主对照 + 提示词范围对照，论文最完整，推荐）：** 跑 **`Meta-Harness`**（同范围主对照）+ **`GEPA-Prompt`**（纯提示词 Pareto 反思进化对照），一次性同时回答“外部同范围 Harness 优化器行不行”和“纯自动提示词优化天花板在哪”。
4. **留出集评测范围：** 外部方法冻结后，先只考原正式 **`heldout14`（14 题，约 10h）** 看配对结果再决定是否扩跑 `remaining14`，还是直接按论文 40 题口径跑满 **`heldout14 + remaining14`（28 题，约 20h）**？

**下一步动作（零成本）：** 一旦你确认第 2、3 项，我将先在 `/home/wabiwabi/ex_exp_alw` 下编写完全离线的外部优化器适配层与单元测试/断网沙盒探针（验证 `v0` 哈希锁定、无 `hb enter/score` 隔离、`Gateway` 统一计账、分级筛选与确定性冻结逻辑），待离线检查全绿并经你确认后，再生成单题通路测试的服务器短命令。
