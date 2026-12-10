# EXT_ALW — External Optimization Baselines for AnalogLayoutWorld (`GEPA` + `Meta-Harness`)

Reproducible external optimization baselines (**GEPA** and **Meta-Harness**) on **AnalogLayoutWorld (ALW)** starting from **Claude Code `v0`** (`1ed4a20019e7`) against `Xi0ng-Jun/harness-builder` commit **`23123b4bc2a0b325ab56b97a296469c67d782551`** (`feat/hb-alw`).

- **Zero external Python dependencies:** Runs on pure Python 3 standard library alongside `harness_builder@23123b4` (`gepa-ai/gepa@ce5b0d6e3d6af6c6dbec6de2c54536bbb961d309` is vendored in [`third_party/gepa/`](third_party/gepa/) and auto-loaded on import — no `pip install`, no `litellm`, no `pydantic` required).
- **Non-invasive:** Strictly read-only with respect to `HB_REPO` (`harness-builder@23123b4`) and existing baseline/data directories. All generated split scenarios, state directories, logs, frozen harnesses, and 40-task reports are written inside your fresh `WORKDIR`.
- **Protocol & Safeguards:** See [`EXPERIMENT_PLAN.md`](EXPERIMENT_PLAN.md) for the complete finalized protocol (48h wall-clock-only cap per arm, full `practice12` development with Gen-0 `v0` prewarm, deterministic 12/12 freeze, full 40-task evaluation = `12 practice + 14 heldout + 14 remaining`, and all 7 source-level guards).

---

## Quick Start From a Brand-New Empty Directory on the Server

```bash
# 1. Start in a brand-new empty directory and clone EXT_ALW
mkdir -p ~/ext-alw-run && cd ~/ext-alw-run
git clone https://github.com/Xi0ng-Jun/EXT_ALW.git
cd EXT_ALW

# 2. Point to your existing read-only server paths (nothing in HB_REPO or BASELINE_ROOT is modified)
export HB_REPO=~/autoalw/harness-builder                 # exact commit 23123b4bc2a0b325ab56b97a296469c67d782551
export BASELINE_ROOT=/localdata/hb-alw-base              # 12-task Claude v0 baselines (<task>/try/runs/r0001 or materials pack)
export V0_DIR="${HB_REPO}/scenarios/alw/harness"         # or $R/hb-alw-dev-01/harness/versions/v0 (hash prefix 1ed4a20019e7)
export WORKDIR="${PWD}/work"                             # fresh writable directory for states, split scenarios, outputs, report
# Optional: supply baseline CSV (and sibling first-pass.tsv / claude-v0-practice12/) for paired reporting vs Claude v5 & v0
# export BASELINE_CSV=/path/to/docs/alw-first-pass-1208/claude-v5-v0-40-tasks-updated.csv

# Ensure your upstream gateway credentials are already exported in your shell:
#   SSAP_GATEWAY, SSAP_UPSTREAM_KEY (never printed by any script)

# 3. Read-only preflight + generate split scenarios (heldout14, remaining14, practice12) + dry-run (0 cost)
#    On a shared server, other users' active hb.run= containers warn without blocking;
#    set ALLOW_ACTIVE_CONTAINERS=1 only if you intentionally want to proceed alongside your own active containers.
./scripts/run_server_pipeline.sh preflight

# 4. 1-request upstream wire probe for GEPA reflection (verifies thinking + effort=max before 48h launch)
./scripts/run_server_pipeline.sh probe

# 5. Run the full 1-week pipeline inside tmux/screen (or run individual stages one by one)
./scripts/run_server_pipeline.sh gepa     # Stage 1: GEPA dev (48h cap + <=3h drain -> work/out/gepa/frozen_harness)
./scripts/run_server_pipeline.sh mh       # Stage 2: Meta-Harness dev (48h cap + <=3h drain -> work/out/mh/frozen_harness)
./scripts/run_server_pipeline.sh eval40   # Stages 3-5: heldout14 -> remaining14 -> independent practice12 (4 global slots)
./scripts/run_server_pipeline.sh report   # 40-task paired Markdown + CSV + JSON report in work/report/
```

Or run every stage sequentially with `./scripts/run_server_pipeline.sh all`. Every stage is safely resumable.

---

## Repository Layout

| Path | Role |
|---|---|
| `EXPERIMENT_PLAN.md` | Finalized experimental protocol, 1-week ~154h schedule, and 7 source-level safeguards |
| `run_gepa.py`, `alw_ext/gepa_adapter.py` | Unmodified `gepa.optimize` driver (`trainset=practice12, valset=None, minibatch=3, use_merge=False`) + `GatewayReflectionLM` (48h retry/probe/breaker) |
| `run_meta_harness.py`, `alw_ext/mh_{history,proposer,skill.md}` | Faithful Meta-Harness outer loop + raw `/history` filesystem + air-gapped Docker proposer (no `hb` CLI, no `OpsServer`) |
| `alw_ext/{common_eval,asi,lint_harness}.py` | Shared `(candidate_hash, task_id)` disk cache, `v0` preloader, `DeadlineGuard`, 0-req crash guard, drift guard, ASI extractor, static linter |
| `scripts/prepare_server_workdir.py` | Creates `<WORKDIR>/scenarios/{heldout14,remaining14,practice12}` read-only linked to `HB_REPO/scenarios/alw` |
| `scripts/run_40task_eval.py` | Interleaved randomized 40-task evaluator (`side_exam.py@23123b4`-compatible ledger) & paired report generator |
| `scripts/run_server_pipeline.sh` | Single-entry server driver (`preflight`, `probe`, `gepa`, `mh`, `eval40`, `report`, `all`) |
| `scripts/package_for_server.sh` | Deterministic tarball + `SHA256SUMS.txt` + read-only server preflight checker |
| `third_party/gepa/` | Vendored pinned `gepa-ai/gepa@ce5b0d6e3d6af6c6dbec6de2c54536bbb961d309` (`MIT` license, stdlib-only core) |
| `tests/{stub_alw_fixture,test_end_to_end}.py` | Fast offline end-to-end test suite against real `harness_builder@23123b4` and vendored `gepa` |

---

## Running Offline Tests Locally

```bash
PYTHONPATH="${PWD}:${HB_REPO}/src" python3 -B -m unittest discover -s tests -v
```

Notice `third_party/gepa/src` does **not** need to be added manually to `PYTHONPATH` — `run_gepa.py` and `alw_ext/gepa_adapter.py` load it automatically.
