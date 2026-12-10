# ALW 外部自动优化对照（GEPA + Meta-Harness）一周落地实验计划（最终定稿）

**状态：** 用户已批准最终协议并进入实现与离线验证阶段（所有新代码位于 `/home/wabiwabi/ex_exp_alw`，严格不修改 `23123b4` 源码或任何历史仓库）  
**锚定提交与基线：** `Xi0ng-Jun/harness-builder` · `feat/hb-alw` · `23123b4bc2a0b325ab56b97a296469c67d782551`；初始基线 **`Claude v0`**（目录树哈希前缀 `1ed4a20019e7`，全长 `1ed4a20019e735aa6367245c4de93cebfbb3f1d23bd312ec6bfa4c2798900953`）；官方评估脚本 `scripts/side_exam.py@23123b4`（SHA-256 `741528c576fefc6348d8af5747f12b9daead714d6a60df8d52dc8bdc2466a2ec`）。

---

## 0. 最终锁定的实验协议总览

1. **做题底座（仅跑 Claude Code 线，不跑 DSH 线）：**
   - 固定镜像 `ssap-alw-agent:2.1.302`（Claude Code `2.1.302`），Harbor `0.24.0`，底层模型部署名 `ExternalAPI-Physical-Design-deepseek-v4-1-flash-volcengine-public`（核验响应模型 `deepseek-v4-1-flash-261017`），`reasoning_effort=max`，单题上限 `run_seconds=11700`（含 `900s` 预留），判分上限 `3900s`，并发上限 `parallel_runs=4`。
   - **本周主表内部对标对象（Ours）：已测完 40/40 题的 `Claude v5`**（开发约 `~15h`，全 40 题均分 **`0.548351`**，其中独立复测 `practice12 = 0.464532`、`heldout14 = 0.556033`、`remaining14 = 0.612515`）。`Claude v9`（`hb-alw-dev-01` 最终版，实耗 `43.3h` / `6.89 亿` tokens）列为外部两臂完成后的可选跟进补测（约 `+26–29h`），不挤占本周 168h 窗口。
2. **四点对照定位：**
   - **`Claude v0`**：出厂裸跑基线（`1ed4a20019e7`，`practice12` 基线均分 `0.091667`）。
   - **`GEPA`（仅改 `CLAUDE.md`，上游 `gepa-ai/gepa` 原码不改）**：衡量纯提示词反思进化在 ALW 上的真实增益。
   - **`Meta-Harness`（全 `harness/` 可编辑，忠实复现外环 + `/history` 原始文件系统）**：同可编辑范围、同模型、同镜像的方法级对照（外环无状态提议 + 固定 12 题整跑 vs. 本方法长会话主动穿插 `hb enter`/`hb score`/`hb run`）。
   - **`Ours`（`Claude v5`，后续可附 `v9`）**：内环多保真度主动工程方法。
3. **统一预算口径——仅设 48 小时墙钟开发上限（无 Token / 请求上限）：**
   - **外部两臂（`GEPA`、`Meta-Harness`）各独享 4 个并发 solver 槽位，开发墙钟上限固定为 `48h`（不设任何 Token 上限或请求数上限）。**
   - **为何必须使用外部墙钟上限而非“自主早停”？（已验证上游源码）：**
     - `stanford-iris-lab/meta-harness` 的 `SKILL.md:14-15` 明确硬性禁止提议者自行停止：*"You MUST produce 1 new agent variant every iteration. Do NOT write 'the frontier is optimal' or 'stop iterating', or abort early."*
     - `gepa-ai/gepa` 的 `src/gepa/api.py:314` 同样没有任何主观早停逻辑，强制调用方传入外部停止器（`stop_callbacks`、`max_metric_calls` 或 `max_reflection_cost`），否则直接抛出 `ValueError`。
   - **透明成本计量与披露：** 所有模型请求（反思/提议器与全部 solver runs）100% 经 `23123b4` 的 `Gateway` 转发并记录到 `model-requests.jsonl`。预计每臂 48h 满载消耗约 **`20–28 亿` tokens**（约 55–75 次完整 solver 实跑），远高于内部 `hb-alw-dev-01` 自主早停时的 **`6.89 亿` tokens / `43.3h`**（`v5` 阶段仅约 `~15h`）。论文主表与报告脚本将把实际开发 Token、请求数与墙钟耗时与分数**并列透明披露**——若外部方法在 ~3–4× Token 下仍落后，结论更具说服力。

---

## 1. 全量 12 题练习集开发与 48h 自动冻结规则（无 `P8/B4` 切分）

1. **开发集与零成本 Gen-0 预热：**
   - **取消 `P8/B4` 子集切分**，两臂均在官方全部 **12 道练习题（`practice12`）** 上开发与选型，避免 4 题子集高方差选型噪音。
   - **第 0 代（Gen-0）预热：** 两臂开局先校验 `v0` 目录树哈希前缀为 `1ed4a20019e7`，从现有 12 道 `Claude v0` 练习基线目录（支持 `$R/hb-alw-base/<task>/try/runs/r0001` 与 `/materials` 两种目录布局）导入全部 12 题成绩、官方公开 `metrics.json` 与轨迹，写入持久化 `(candidate_hash, task_id)` 磁盘缓存（0 成本，与内部方法起跑信息完全对称）。
2. **48h 墙钟截止（`DeadlineGuard`）与排空：**
   - 当 `elapsed >= 48h` 时，`DeadlineGuard` 触发 `DeadlineReached`：**停止发起任何新评估波次与新迭代，但不强杀已在途的 solver 容器**，允许当前在途波次正常跑完并完成判分与落盘（排空耗时 `≤ 3h`）。
3. **确定性自动冻结规则（`select_frozen_winner`，全程零人工挑拣）：**
   - 仅在**已完成全部 12/12 道 `practice12` 评估**的候选（含 `v0`）中评选；因 48h 截止而被截断、不足 12 题的半成品候选一律记录日志但**不得参与冻结**。
   - 冻结 **12/12 练习官方均分最高**的候选作为 $v^*$；平局依次按：(1) 12 题 LVS 通过数，(2) 12 题 DRC/`shape_ok` 通过数，(3) 更早的候选注册顺序打破。
   - 冻结结果导出至 `<output_dir>/frozen_harness/` 与 `<output_dir>/frozen_winner.json`。**若最终选出 $v^* = v_0$：仅在已提供该题集完整 `Claude v0` 实测记录（如已完成的 `practice12` 或已补齐的 `v0` 留出状态目录）时通过 `--v0-existing` 自动跳过并复用；若该留出题集尚无 `v0` 实测记录，则仍执行 `v0` 考试（若两臂同时冻结为 `v0`，自动去重仅跑 1 份并共享），绝不留空。**

---

## 2. 两臂实现架构（零修改 `23123b4` 源码）

所有扩展代码位于 `/home/wabiwabi/ex_exp_alw`，只读导入 `23123b4` 的 `harness_builder`（`State`、`Runner`、`Gateway`、`ContainerSandbox`、`HarnessRepo`），写入各自独立状态目录 `$R/hb-alw-ext-{gepa,mh}-claude-01`：

### 2.1 共用评估引擎（`alw_ext/{common_eval.py, asi.py, lint_harness.py}`）
- **`ALWEvalHarness` & 持久化 `EvalCache`：** 以 `(candidate_hash, task_id)` 为键持久化缓存 `EvalRecord`（分数、outcome、ASI、run 目录、metrics 与 usage）。批评估时命中缓存直接返回，未命中任务先经 `DeadlineGuard` 校验再由 `ThreadPoolExecutor(max_workers=4)` 调用 `Runner.run()`。
- **固定 ASI 抽取器（`asi.py`）：** 仅读取公开允许字段（`metrics.json` 含 `scoring_inputs`、耗时/交卷/请求元信息、轨迹尾部与末次报错），单题严格截断在 `≤ 20,000` 字符。
- **静态检查器（`lint_harness.py`）：** 在发起任何 solver 容器前拦截坏候选（`gepa` 模式限制 `CLAUDE.md ≤ 32 KiB`；`full` 模式限制 `CLAUDE.md ≤ 100 KiB`、校验 `start` 与 `bin/*` 顶层可执行位、`"$HB_CLAUDE"` 调用、目录总量 `≤ 50 MB`，允许 `bin/<subpkg>/*.py` 非可执行库模块；并在运行时/提示文件 `start`、`bin/**`、`settings.json`、`CLAUDE.md` 中禁止 `/opt/claude-code` 绕过与 `/history`、`/workspace/candidates` 绝对路径硬编码，同时豁免纯文档 `MANIFEST.md`）。

### 2.2 臂 1：`GEPA`（`alw_ext/{gepa_adapter.py, run_gepa.py}`）
- **上游零修改调用：** 直接调用 `gepa-ai/gepa`（锁定提交 `ce5b0d6e3d6af6c6dbec6de2c54536bbb961d309`）的 `gepa.optimize`：
  - `seed_candidate = {"CLAUDE.md": ""}`（对应 `v0` `1ed4a20019e7`）；
  - `trainset = practice12`（全部 12 题），`valset = None`（`gepa` 自动以全部 12 题作 Pareto 评估集），`reflection_minibatch_size = 3`，`use_merge = False`；
  - `stop_callbacks = [TimeoutStopCondition(deadline.remaining()), FileStopper(gepa.stop), SignalStopper]`（仅墙钟与优雅中断控制，无 `max_metric_calls` / `max_reflection_cost` 限制）。
- **零重复父代评估：** `GEPA` 反思前对父代在 3 题 minibatch 上调用 `evaluate(..., capture_traces=True)` 时，直接命中 `EvalCache` 中已保存的 `(candidate_hash, task_id)` 轨迹与 ASI（0 次重复实跑）；若新候选在 3 题 minibatch 上严格胜出，再对剩余 9 题补跑以完成 12/12 评估。
- **反思模型与 48h 瞬态容错：** 通过 `GatewayReflectionLM` 经同一 `Gateway` 调用固定 `ExternalAPI-Physical-Design-deepseek-v4-1-flash-volcengine-public`，所有请求计入本臂 `model-requests.jsonl`；对 `408`/`429`/`5xx`（含 `502`/`503`/`504`/`529`）及网络抖动默认采用 `max_retries=10`、上限 `120s` 的指数退避（>10 分钟容错窗口），且仅在 HTTP `200` 且返回非空意外 `response_models` 时触发 `ModelDriftError` 并经 `gepa.stop` 立即安全停机。

### 2.3 臂 2：`Meta-Harness`（`alw_ext/{mh_history.py, mh_skill.md, mh_proposer.py, run_meta_harness.py}`）
- **外环固定流程与坏候选早停：** 每轮生成 `k=1` 个新候选并在全部 12 道 `practice12` 上经 `ALWEvalHarness` 实跑；完整未摘要的历史源码、提案说明、`lint.json`、`scores.json` 与全部 `runs/<task>/` 原始轨迹落盘于 `/history`，同时维护 `frontier_val.json` 与 `evolution_summary.jsonl`。默认开启 `--early-abort-crashes 4`（若新候选前 4 次新跑全部为 0 请求 `start` 崩溃，立即停止该候选后续波次以省算力，该候选保持不完整且绝不参与冻结）。
- **断网无状态提议容器：** 复用 `ssap-alw-agent:2.1.302`（保留镜像内 `/opt/analog-layout/...` 的 `gdsfactory`/`klayout`/`magic`/`ngspice` 与 SKY130 PDK 供本地语法/单测校验），**彻底移除 `hb` CLI 与 `OpsServer`**（不存在 `hb enter`/`hb score`/`hb run`），`--network none`，仅经 Unix socket 连 `Gateway`（无请求/Token 上限，单轮提议墙钟超时默认 `5400s` = 90 分钟）。
- **只读隔离、`READY` 原子交付与容器内自检：** 只读挂载 `/tasks`（12 题公开目录，无 `tests/`）、`/materials`（去除 `hb` 命令说明）、`/history` 及宿主机同源只读检查脚本 `/mh/bin/mh_lint.py`；可写挂载全新 `/workspace`。提议者写完 `/workspace/candidate_harness/`（自检 `mh_lint.py` 通过）与 `/workspace/pending_eval.json` 后创建 `/workspace/READY`；宿主机静态 `lint` 不通过则以 0 成本记入 `/history` 并继续下一轮。

---

## 3. 全 40 题评估协议（`12 + 14 + 14 = 40`）与 1 周排期（MH 优先，合计 `~154h < 168h`）

全 40 题由 `practice12`（12 题）+ `heldout14`（14 题）+ `remaining14`（14 题）组成。采用 **Meta-Harness 优先完成全 40 题**的串行排期：先在约 **`~77h`（~3.2 天）** 内拿齐核心同范围主对照 `MH*` 的全部 40 题成绩与报告（自动保留快照至 `work/report_mh_only/`），再完成 `GEPA` 开发与全 40 题评估并生成合并总表（`work/report/`）。各阶段均通过 `scripts/run_server_pipeline.sh` 独享全局 4 槽，写入独立 `(arm, split)` 状态目录的 `side_imported` + `side_run` 账本（格式与 `side_exam.py@23123b4` 完全兼容）：

| 阶段 | 时间窗口（自 `T0` 起） | 服务器动作（全局固定 4 槽） | 预计耗时 | 累计墙钟 |
|---|---|---|---:|---:|
| **Stage 1：Meta-Harness 开发** | `T0 – T51h` | `run_server_pipeline.sh mh`（`run_meta_harness.py --hours 48 --parallel 4`；Gen-0 复用 `v0` 12 题缓存；48h 截止 + `≤ 3h` 排空并自动冻结 `MH*`） | `48h + ≤3h` | `~51h` |
| **Stage 2：`MH*` 全 40 题评估 + 阶段报告** | `T51h – T77h` | `run_server_pipeline.sh eval40_mh && run_server_pipeline.sh report`：依次跑完 `MH*` 的 `heldout14`（`~9h`）→ `remaining14`（`~9h`）→ `practice12` 独立复测（`~8h`，消除选型胜者诅咒、与 `Claude v5` 1:1 对齐）；**至此约 3.2 天即产出完整 `MH*` 40 题报告（保存于 `work/report_mh_only/` 与 `work/report/`）！** | `~26h` | **`~77h`** |
| **Stage 3：GEPA 开发** | `T77h – T128h` | `run_server_pipeline.sh gepa`（`run_gepa.py --hours 48 --parallel 4`；Gen-0 复用 `v0` 12 题缓存；48h 截止 + `≤ 3h` 排空并自动冻结 `GEPA*`） | `48h + ≤3h` | `~128h` |
| **Stage 4：`GEPA*` 全 40 题评估 + 合并总表** | `T128h – T154h` | `run_server_pipeline.sh eval40_gepa && run_server_pipeline.sh report`：依次跑完 `GEPA*` 的 `heldout14`（`~9h`）→ `remaining14`（`~9h`）→ `practice12` 独立复测（`~8h`；若 `MH*` 已冻结为 `v0` 且 `GEPA*` 亦为 `v0`，自动通过 `--v0-existing` 复用 `MH*` 的 `v0` 考试记录不重复跑），输出含 `Claude v0` / `MH*` / `GEPA*` / `Claude v5` 的全 40 题总表！ | `~26h` | **`~154h`** |
| **可选跟进：`Claude v9` 补测** | 外部两臂结束后（或若两臂同冻结为 `v0`/已有 `v0` 留出考省出槽位） | `Claude v9` 干净交付试跑 + `heldout14` + `remaining14`（主表本周以已测完 40/40 的 `Claude v5` 作主对标，`v9` 作为后续补充） | `~26–29h` | 可选 |

- **1 周红线余量：** 完整 Stage 1–4 预计 **`~154h`**（`< 168h`），留有约 `14h` 缓冲（也可直接运行 `./scripts/run_server_pipeline.sh mh_full` 先拿到 `MH*` 40 题结果，再运行 `gepa_full`，或一键 `./scripts/run_server_pipeline.sh all` 自动按 MH 优先顺序跑完且开局先执行 `probe` 快速验证上游接口）。注：现有归档中 `Claude v0` 仅含 `practice12`（12/12），故若某外部臂冻结为 `v0`，其 `practice12` 复测可通过 `--v0-existing` 直接跳过（省 `~8h`），而 `heldout14`/`remaining14` 仅在已有完整 `v0` 留出实测时才跳过复用（否则跑 1 份 `v0` 留出考，若另一臂亦冻结为 `v0` 自动复用该份运行）。
- **双口径 40 题报告（`scripts/run_40task_eval.py report`）：** 自动汇总 `Claude v0`、`GEPA*`、`MH*`、`Claude v5`（以及可选 `Claude v9`）在 `practice12`（并列展示开发期选型分与独立复测分）、`heldout14`、`remaining14` 与 `all40` 上的 Markdown + CSV + JSON 配对表，同时报告：① 主分析（候选自身 0 请求崩溃导致的空格按 `0.0` 计入）、② 未补零原始计数与分母、③ GDS / DRC / LVS 通过数、④ `Gateway` 实录的开发阶段 Token、请求数与墙钟耗时。

---

## 4. 源码级防翻车清单（7 项硬防护）

1. **`mcr_entrypoint.py` + `invalid.py` 0 请求空格漏洞（最关键）：**
   - *机理*：候选改崩 `start`（语法错误、缺可执行位、参数过长）时，`mcr_entrypoint.py` 仍会写出 `run.json`（`agent_started=True`），随后 `invalid.py` 因 `requests == 0` 判为 `invalid`；重跑 1 次仍崩后，`side_exam.py` 会把该题留空剔除分母，变相抬高坏候选均分。
   - *硬防护*：① 开发期 `common_eval.py` 检测到“`outcome == 'invalid'` 且 `requests == 0` 且候选 `start` 非基础设施失败”时，直接映射为有效 `0.0` 分并附错误诊断，绝不浪费重跑；真正的基建 `invalid` 最多重跑 1 次；② 考试报告主分析中，凡因候选自身 `start` 崩溃导致的 0 请求空格一律补记为 **`0.0`**（同时并报未补零原始计数与分母），不修改 `invalid.py`。
2. **Linux 单参数 `128 KiB` 上限（`MAX_ARG_STRLEN` → `E2BIG`）：**
   - *机理*：`harness/start` 使用 `--append-system-prompt "$(cat CLAUDE.md)"` 传参，超过 `128 KiB` 触发 `exec` `E2BIG` 崩溃。
   - *硬防护*：`lint_harness.py` 在 `gepa` 模式硬限 `CLAUDE.md ≤ 32 KiB`，在 `full`（Meta-Harness）模式硬限 `CLAUDE.md ≤ 100 KiB`。
3. **绕过固定做题设置（`$HB_CLAUDE` 强制校验）：**
   - *机理*：`23123b4` 网关不落盘 `request_params`，固定 `reasoning_effort=max` 靠 `container/claude`（`$HB_CLAUDE`）注入；若候选直接调 `/opt/claude-code/bin/claude` 会逃逸固定设置。
   - *硬防护*：`lint_harness.py` 强制 `start` 必须调用 `"$HB_CLAUDE"`，严禁出现 `/opt/claude-code` 绕过路径或自建模型请求循环。
4. **只读挂载与容器路径权限（`:ro` 挂载）：**
   - *硬防护*：`run.py` 以 `:ro` 挂载 `/opt/hb-harness`；`lint_harness.py` 强制校验 `start` 与 `bin/*` 顶层脚本具备 `+x` 可执行位（同时允许 `bin/<subpkg>/*.py` 非可执行 Python 库模块）、总目录体积 `≤ 50 MB`，并在运行时/提示文件（`start`、`bin/**`、`settings.json`、`CLAUDE.md`）中严禁包含 `/history` 或 `/workspace/candidates` 绝对路径硬编码及 `/opt/claude-code` 绕过（纯文档 `MANIFEST.md` 豁免）。
5. **网关排队超 `0.35` 触发误判 `invalid`（全局 4 槽锁死）：**
   - *硬防护*：打包与预检脚本 `scripts/package_for_server.sh` 提供服务器启动前只读预检命令，确认宿主机零在途 `hb.run=` 容器争抢网关；每阶段严格限制 `parallel = 4`。
6. **上游模型暗中漂移守卫：**
   - *硬防护*：每次 `requests > 0` 的运行结束后自动检查 `usage.json` 的 `response_models`，若出现非 `deepseek-v4-1-flash-261017` 的模型名立即告警停机（离线桩测允许置 `expected_response_model=None`）。
7. **考试路径与 `side_exam.py@23123b4` 严格同源：**
   - *硬防护*：预检核对 `23123b4bc2a0b325ab56b97a296469c67d782551`、`side_exam.py` SHA-256 `741528c576fefc6348d8af5747f12b9daead714d6a60df8d52dc8bdc2466a2ec`、`v0` 哈希 `1ed4a20019e7` 与镜像 `ssap-alw-agent:2.1.302`；`run_40task_eval.py` 为每个 `(arm, split)` 使用独立 `State` 目录，写入逐字段兼容 `side_exam.py` 的 `side_imported` / `side_run` 账本与 `side/results.json`。

---

## 5. 离线自测与服务器交付清单

1. **端到端离线验证（`tests/stub_alw_fixture.py` + `tests/test_end_to_end.py`）：**
   - 在真实 `harness_builder@23123b4` 与真实上游 `gepa-ai/gepa` 上，使用无 Docker / 无网络的本地 40 题桩场景（`12 practice + 14 heldout + 14 remaining`）端到端验证：`v0` 12 题基线预热与 0 成本缓存命中、ASI 抽取与 20k 字符上限、`lint_harness` 各项拦截、0 请求崩溃映射 `0.0` vs 基建 `invalid` 重试 1 次、完整 `run_gepa`、完整 `run_meta_harness`、`DeadlineGuard` 截止与 12/12 自动冻结、`run_40task_eval.py` 40 题评估与双口径报告。
2. **服务器确定性打包与预检（`scripts/package_for_server.sh`）：**
   - 生成确定性 tarball 与 SHA-256 清单（自动排除 `__pycache__` 等缓存目录），并输出只读服务器预检命令（绝不打印 `SSAP_UPSTREAM_KEY` 等密钥）。
