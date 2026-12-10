#!/usr/bin/env python3
"""40-task ALW evaluation runner & paired report generator.

Compatible with ``harness_builder@23123b4`` (``scripts/side_exam.py`` SHA-256
``741528c576fefc6348d8af5747f12b9daead714d6a60df8d52dc8bdc2466a2ec``).

Subcommands:
  run     Execute frozen harnesses (e.g., GEPA* and MH*) across ``heldout14``,
          ``remaining14``, or independent ``practice12`` re-evaluation using
          randomized interleaved ``(arm, task)`` waves across a global slot cap,
          writing ``side_imported`` + ``side_run`` ledger records into each
          ``(arm, split)``'s dedicated ``State`` directory.
  report  Aggregate all 40 tasks (12 practice + 14 heldout + 14 remaining)
          across Claude v0, GEPA*, MH*, Claude v5 (and optional v9), producing
          Markdown, CSV, and JSON paired comparison tables with both primary
          analysis (candidate-caused 0-request blanks imputed as 0.0) and raw
          un-imputed counts, GDS/DRC/LVS pass counts, and Gateway dev costs.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import json
import random
import re
import signal
import statistics
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

AREA = "side"
DEFAULT_V0_HASH_PREFIX = "1ed4a20019e7"
DEFAULT_EXPECTED_MODEL = "deepseek-v4-1-flash-261017"
SIDE_EXAM_SHA256 = "741528c576fefc6348d8af5747f12b9daead714d6a60df8d52dc8bdc2466a2ec"

PRACTICE12_TASKS: tuple[str, ...] = (
    "sky130-adb-buf-ppsf-bs-gain1-sfdr90-layout",
    "sky130-adb-complementary-folded-cascode-ab-opamp-pvt-layout",
    "sky130-adb-fd-sampling-feedback-ota-gain1-settling40ns-noise300uv-pvt-mc-layout",
    "sky130-adb-fd-sampling-feedback-ota-gain8-settling10ns-noise1mv-pvt-mc-layout",
    "sky130-adb-fd-two-stage-miller-opamp-gain60-pm60-noise50uv-pvt-layout",
    "sky130-adb-gmr-degen-amp-constant-gm-pvt-layout",
    "sky130-adb-gmr-degenerated-diff-amp-gain2-bw70m-power1p2mw-sdr60-layout",
    "sky130-adb-low-power-line-driver-pvt-layout",
    "sky130-adb-low-power-oscillator-2mhz-pvt-layout",
    "sky130-adb-ota-5t-gain40-pm60-noise50uv-pvt-layout",
    "sky130-adb-tia-zt8k-bw750m-noise5p-sfdr70-power5m-pt-layout",
    "sky130-local-comparator-layout",
)

HELDOUT14_TASKS: tuple[str, ...] = (
    "sky130-adb-beta-multiplier-reference-pvt-mc-layout",
    "sky130-adb-current-starved-ring-vco-pvt-layout",
    "sky130-adb-fct-residue-amplifier-900msps-layout",
    "sky130-adb-folded-cascode-ota-gain130-pm60-noise50uv-pvt-layout",
    "sky130-adb-programmable-icc-iptat-current-mirror-pvt-layout",
    "sky130-adb-regulated-charge-pump-10mhz-pvt-layout",
    "sky130-adb-transistor-divide-by-2-layout",
    "sky130-adb-two-stage-miller-opamp-gain60-ugb200-pm60-noise50uv-pvt-layout",
    "sky130-adb-two-stage-miller-opamp-gain70-ugb20-pm60-noise50uv-pvt-layout",
    "sky130-adb-unregulated-charge-pump-10mhz-pvt-layout",
    "sky130-internet-ajc-rc-osc-layout",
    "sky130-internet-ajc-schmitt-layout",
    "sky130-local-fc-ota-layout",
    "sky130-local-two-stage-ota-layout",
)

REMAINING14_TASKS: tuple[str, ...] = (
    "sky130-adb-ahuja-compensated-two-stage-load-range-pvt-layout",
    "sky130-adb-bandgap-reference-pvt-layout",
    "sky130-adb-capless-ldo-1v0-20ma-pvt-layout",
    "sky130-adb-cml-divider-div2-range1gto10g-layout",
    "sky130-adb-constant-gm-stable-gain-amplifier-pvt-layout",
    "sky130-adb-ldo-ota5-robust-pvt-mc-layout",
    "sky130-adb-nmos-pass-ldo-0p4v-pvt-mc-layout",
    "sky130-adb-pll-charge-pump-pvt-layout",
    "sky130-adb-telescopic-cascode-ota-pvt-fix-layout",
    "sky130-adb-three-stage-nested-miller-ota-pvt-layout",
    "sky130-loadbench-simple-53-bulk-tied-layout",
    "sky130-loadbench-sym3-layout",
    "sky130-loadbench-two-stage-47-9-bulk-tied-layout",
    "sky130-local-bandgap-layout",
)

ALL40_TASKS: tuple[str, ...] = PRACTICE12_TASKS + HELDOUT14_TASKS + REMAINING14_TASKS


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("_").lower() or "arm"


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _parse_kv(spec: str, flag: str) -> tuple[str, str]:
    if "=" not in spec:
        raise SystemExit(f"{flag}: expected KEY=VALUE, got {spec!r}")
    k, v = spec.split("=", 1)
    if not k.strip() or not v.strip():
        raise SystemExit(f"{flag}: empty key or value in {spec!r}")
    return k.strip(), v.strip()


def resolve_harness_dir(path: Path) -> Path:
    """Accept either a harness dir directly or an output dir containing ``frozen_harness/``."""
    p = path.resolve()
    if (p / "frozen_harness").is_dir():
        return (p / "frozen_harness").resolve()
    if not p.is_dir():
        raise SystemExit(f"harness path is not a directory: {p}")
    return p


CANONICAL_SPLITS: dict[str, tuple[str, ...]] = {
    "practice12": PRACTICE12_TASKS,
    "heldout14": HELDOUT14_TASKS,
    "remaining14": REMAINING14_TASKS,
}


def resolve_split_tasks(scenario: Any, split: str, explicit_tasks: str | None) -> list[str]:
    if explicit_tasks:
        tasks = [t.strip() for t in explicit_tasks.split(",") if t.strip()]
        unknown = [t for t in tasks if t not in scenario.tasks]
        if unknown:
            raise SystemExit(f"unknown tasks in scenario {scenario.root}: {unknown}")
        return tasks
    if split not in CANONICAL_SPLITS:
        raise SystemExit(f"unsupported split: {split}")
    canonical = list(CANONICAL_SPLITS[split])
    missing = [t for t in canonical if t not in scenario.tasks]
    if missing:
        raise SystemExit(
            f"scenario {scenario.root} is missing {len(missing)}/{len(canonical)} "
            f"canonical {split!r} tasks (first missing: {missing[:3]}). "
            f"Pass the matching split scenario or explicit --tasks."
        )
    return canonical


def attempts_by_task(state: Any, version: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for e in state.ledger.entries("side_run"):
        if e["data"]["version"] == version:
            out.setdefault(e["data"]["task"], []).append(e["data"])
    return out


def side_summary(state: Any, tasks: list[str] | None = None) -> dict:
    """Build ``side_exam.py``-compatible summary over ``tasks`` (defaults to ``scenario.exam``)."""
    task_list = list(tasks) if tasks is not None else list(state.scenario.exam)
    exam = state.scenario.exam_settings
    failure = exam["failure_score"]
    versions: list[dict] = []
    for e in state.ledger.entries("side_imported"):
        if e["data"]["version"] not in [v["version"] for v in versions]:
            versions.append(e["data"])
    out = {
        "tasks": task_list,
        "failure_score": failure,
        "invalid_reruns": exam["invalid_reruns"],
        "versions": [],
    }
    for v in versions:
        done = attempts_by_task(state, v["version"])
        rows, counted = [], []
        for task in task_list:
            tries = done.get(task, [])
            last = tries[-1] if tries else {"outcome": None, "score": None, "run": None}
            if last["outcome"] == "scored":
                counted.append(last["score"])
            elif last["outcome"] == "no_score":
                counted.append(failure)
            rows.append({
                "task": task,
                "outcome": last["outcome"],
                "score": last["score"],
                "run": last["run"],
                "attempts": len(tries),
            })
        out["versions"].append({
            **v,
            "rows": rows,
            "counted": len(counted),
            "mean": statistics.fmean(counted) if counted else None,
        })
    return out


def import_harness(state: Any, folder: Path) -> dict:
    """Import ``folder`` into ``state`` using exact ``side_exam.py@23123b4`` semantics."""
    meta = state.repo.save(folder, note=f"side exam: copy of {folder}")
    recorded = folder.with_name(folder.name + ".json")
    source_hash = None
    if recorded.is_file():
        source_hash = json.loads(recorded.read_text(encoding="utf-8"))["hash"]
        if source_hash != meta["hash"]:
            raise SystemExit(
                f"run_40task_eval: {folder} has hash {meta['hash']}, "
                f"but {recorded} records {source_hash}"
            )
    data = {
        "version": meta["version"],
        "hash": meta["hash"],
        "source": str(folder),
        "source_recorded_hash": source_hash,
    }
    known = [e["data"] for e in state.ledger.entries("side_imported")]
    if data not in known:
        state.ledger.append("side_imported", **data)
    return data


def _check_model_drift(run_dir: Path, expected_model: str | None) -> None:
    if not expected_model:
        return
    usage = _read_json(run_dir / "usage.json")
    if not isinstance(usage, dict):
        return
    if not usage.get("requests"):
        return
    models = usage.get("response_models") or []
    unexpected = [m for m in models if m != expected_model]
    if unexpected:
        raise RuntimeError(
            f"response_models drift in {run_dir}: expected {expected_model!r}, got {models!r}"
        )


def _on_term(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def cmd_run(args: argparse.Namespace) -> int:
    from harness_builder import scenario as sc
    from harness_builder.gateway import Gateway
    from harness_builder.harness_repo import tree_hash
    from harness_builder.runs import Runner
    from harness_builder.state import exclusive, open_state

    scenario = sc.load(args.scenario)
    tasks = resolve_split_tasks(scenario, args.split, args.tasks)
    parallel = args.parallel or int(scenario.limits["parallel_runs"])
    if parallel < 1:
        raise SystemExit("--parallel must be at least 1")

    arm_specs: list[tuple[str, Path]] = []
    seen_arms: set[str] = set()
    for spec in args.arm:
        name, raw_path = _parse_kv(spec, "--arm")
        if name in seen_arms:
            raise SystemExit(f"duplicate --arm name: {name!r}")
        seen_arms.add(name)
        arm_specs.append((name, resolve_harness_dir(Path(raw_path))))

    state_root = Path(args.state_root).resolve()
    v0_prefix = "" if args.force_run_v0 else (args.v0_hash or "").strip()
    expected_model = (args.expected_response_model or "").strip() or None

    # Only skip an arm frozen at v0 if existing v0 scores covering ALL tasks in this split
    # were explicitly supplied (via --v0-existing), OR if an earlier arm in this same
    # invocation is already running the identical v0 harness (shared single run).
    v0_existing_path: Path | None = None
    v0_existing_covers_split = False
    if args.v0_existing:
        v0_existing_path = Path(args.v0_existing).resolve()
        if v0_existing_path.is_file() and v0_existing_path.suffix.lower() == ".csv":
            base_v0 = load_baseline_csv(v0_existing_path).get("Claude v0", {})
            v0_existing_covers_split = all(t in base_v0 for t in tasks)
        elif v0_existing_path.is_dir():
            loaded_v0 = load_side_state_split(v0_existing_path, tasks)
            v0_existing_covers_split = (
                not loaded_v0["skipped_equal_v0"]
                and all(
                    t in loaded_v0["records"]
                    and loaded_v0["records"][t].get("primary_score") is not None
                    for t in tasks
                )
            )
        if not v0_existing_covers_split:
            print(
                f"run_40task_eval: note --v0-existing {v0_existing_path} does not cover all "
                f"{len(tasks)} {args.split} tasks; v0 arm(s) will be executed.",
                flush=True,
            )

    first_v0_arm: dict[str, str] | None = None
    plan: list[dict[str, Any]] = []
    for name, hdir in arm_specs:
        hhash = tree_hash(hdir)
        sdir = state_root / f"{_slug(name)}-{args.split}"
        is_v0 = bool(v0_prefix and hhash.startswith(v0_prefix))
        skip_v0 = False
        reused_from: str | None = None
        if is_v0:
            if v0_existing_covers_split and v0_existing_path is not None:
                skip_v0 = True
                reused_from = str(v0_existing_path)
            elif first_v0_arm is not None and first_v0_arm["hash"] == hhash:
                skip_v0 = True
                reused_from = first_v0_arm["state_dir"]
            else:
                first_v0_arm = {"arm": name, "hash": hhash, "state_dir": str(sdir)}
        plan.append({
            "arm": name,
            "harness_dir": str(hdir),
            "hash": hhash,
            "state_dir": str(sdir),
            "skip_equal_v0": skip_v0,
            "reused_from": reused_from,
            "task_count": 0 if skip_v0 else len(tasks),
        })

    if args.dry_run:
        print(json.dumps({
            "split": args.split,
            "tasks": tasks,
            "parallel": parallel,
            "seed": args.seed,
            "arms": plan,
        }, indent=2))
        return 0

    state_root.mkdir(parents=True, exist_ok=True)
    reruns = int(scenario.exam_settings["invalid_reruns"])
    halt = threading.Event()
    drift_error: list[str] = []
    drift_lock = threading.Lock()

    with contextlib.ExitStack() as stack:
        active_arms: dict[str, dict[str, Any]] = {}
        for item in plan:
            arm_name = item["arm"]
            hdir = Path(item["harness_dir"])
            sdir = Path(item["state_dir"])
            state = open_state(sdir, scenario)
            stack.enter_context(exclusive(state.root, "side exam"))
            if item["skip_equal_v0"]:
                out_dir = state.root / AREA
                out_dir.mkdir(exist_ok=True)
                marker = {
                    "split": args.split,
                    "arm": arm_name,
                    "skipped_equal_v0": True,
                    "reused_from": item["reused_from"],
                    "hash": item["hash"],
                    "source": str(hdir),
                    "tasks": tasks,
                    "failure_score": scenario.exam_settings["failure_score"],
                    "invalid_reruns": reruns,
                    "versions": [],
                }
                (out_dir / "results.json").write_text(
                    json.dumps(marker, indent=1) + "\n", encoding="utf-8"
                )
                print(
                    f"run_40task_eval: skipping {arm_name} ({item['hash'][:12]} == v0) "
                    f"on {args.split}; reusing {item['reused_from']}",
                    flush=True,
                )
                continue

            imported = import_harness(state, hdir)
            done = attempts_by_task(state, imported["version"])
            active_arms[arm_name] = {
                "state": state,
                "imported": imported,
                "done": done,
            }
            print(
                f"run_40task_eval: arm={arm_name} split={args.split} "
                f"version={imported['version']} ({imported['hash'][:12]}) "
                f"state={state.root}",
                flush=True,
            )

        if not active_arms:
            print("run_40task_eval: all arms skipped (equal to v0).", flush=True)
            return 0

        # Build randomized interleaved (arm, task) work queue across all active arms.
        work_items: list[tuple[str, str]] = []
        for arm_name, ctx in active_arms.items():
            for task in tasks:
                tries = ctx["done"].get(task, [])
                if tries and (tries[-1]["outcome"] != "invalid" or len(tries) > reruns):
                    continue
                work_items.append((arm_name, task))
        rng = random.Random(args.seed)
        rng.shuffle(work_items)

        gw = None
        if not args.no_gateway:
            gw = stack.enter_context(
                Gateway.from_scenario(
                    scenario,
                    log_path=state_root / f"eval-{args.split}-model-requests.jsonl",
                )
            )

        runners = {
            arm_name: Runner(
                ctx["state"], AREA, tasks, gateway=gw, pool=f"{AREA}:{_slug(arm_name)}"
            )
            for arm_name, ctx in active_arms.items()
        }

        def execute_one(arm_name: str, task: str) -> None:
            ctx = active_arms[arm_name]
            state = ctx["state"]
            version = ctx["imported"]["version"]
            runner = runners[arm_name]
            attempts = list(ctx["done"].get(task, []))
            try:
                while not halt.is_set() and (
                    not attempts
                    or (attempts[-1]["outcome"] == "invalid" and len(attempts) <= reruns)
                ):
                    record = runner.run(task, version)
                    rdir = runner.run_dir(record["run"])
                    _check_model_drift(rdir, expected_model)
                    outcome, score = "no_score", None
                    if record["invalid"]["verdict"] == "invalid":
                        outcome = "invalid"
                    elif (
                        record["score_result"]["exit_code"] == 0
                        and not record["score_result"]["timed_out"]
                    ):
                        score = scenario.score_value(rdir / "score")
                        outcome = "no_score" if score is None else "scored"
                    entry = state.ledger.append(
                        "side_run",
                        version=version,
                        task=task,
                        attempt=len(attempts) + 1,
                        area=runner.area,
                        run=record["run"],
                        outcome=outcome,
                        score=score,
                    )["data"]
                    attempts.append(entry)
                    print(
                        f"run_40task_eval: [{arm_name}] {task} {record['run']} "
                        f"{outcome} {score}",
                        flush=True,
                    )
            except RuntimeError as e:
                if "response_models drift" in str(e):
                    with drift_lock:
                        drift_error.append(str(e))
                    halt.set()
                state.ledger.append("side_error", version=version, task=task, error=repr(e))
                print(f"run_40task_eval: [{arm_name}] {task} DRIFT/ERR: {e}", flush=True)
            except Exception as e:
                state.ledger.append("side_error", version=version, task=task, error=repr(e))
                print(f"run_40task_eval: [{arm_name}] {task} broke: {e!r}", flush=True)
                traceback.print_exc()

        prev_sigterm = signal.getsignal(signal.SIGTERM)
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _on_term)
        interrupted = False
        try:
            pool = ThreadPoolExecutor(max_workers=parallel)
            try:
                futures = [pool.submit(execute_one, a, t) for a, t in work_items]
                for fut in futures:
                    fut.result()
            finally:
                halt.set()
                pool.shutdown(wait=True, cancel_futures=True)
        except KeyboardInterrupt:
            interrupted = True
            print(
                "run_40task_eval: stopped; re-run the same command to resume",
                file=sys.stderr,
            )
        finally:
            if threading.current_thread() is threading.main_thread():
                signal.signal(signal.SIGTERM, prev_sigterm)
            summaries: dict[str, Any] = {}
            for arm_name, ctx in active_arms.items():
                st = ctx["state"]
                out_dir = st.root / AREA
                out_dir.mkdir(exist_ok=True)
                summ = side_summary(st, tasks)
                summ["split"] = args.split
                summ["arm"] = arm_name
                (out_dir / "results.json").write_text(
                    json.dumps(summ, indent=1) + "\n", encoding="utf-8"
                )
                summaries[arm_name] = summ

        if drift_error:
            print(f"FATAL model drift detected: {drift_error[0]}", file=sys.stderr)
            return 2
        if interrupted:
            return 1
        print(json.dumps(summaries, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Report loading & aggregation (40 tasks = practice12 + heldout14 + remaining14)
# ---------------------------------------------------------------------------

def _extract_gate_flags(
    run_dir: Path | None,
    metrics: dict | None,
    score: float | None,
) -> tuple[bool | None, bool | None, bool | None]:
    """Return ``(gds_pass, drc_pass, lvs_pass)`` booleans (or None if unknown)."""
    if metrics is None and run_dir is not None:
        metrics = _read_json(
            run_dir / "score" / "verify" / "verifier" / "evaluation" / "metrics.json"
        )
    si = (metrics.get("scoring_inputs") or {}) if isinstance(metrics, dict) else {}

    def _pick(keys: tuple[str, ...], fallback_json: Path | None = None) -> bool | None:
        if isinstance(metrics, dict):
            for k in keys:
                if k in si and si[k] is not None:
                    return bool(si[k])
                if k in metrics and metrics[k] is not None:
                    return bool(metrics[k])
        if fallback_json is not None:
            obj = _read_json(fallback_json)
            if isinstance(obj, dict):
                for k in ("passed", "pass", "clean", "ok"):
                    if k in obj and obj[k] is not None:
                        return bool(obj[k])
        return None

    eval_dir = (
        run_dir / "score" / "verify" / "verifier" / "evaluation"
        if run_dir is not None
        else None
    )
    gds = _pick(
        ("submission_present", "geometry_valid", "gds_valid", "gds_exists", "gds_pass", "gds_ok", "has_gds")
    )
    drc = _pick(
        ("drc_pass", "drc_clean", "drc_ok"),
        (eval_dir / "drc" / "result.json") if eval_dir else None,
    )
    lvs = _pick(
        ("lvs_pass", "lvs_clean", "lvs_ok"),
        (eval_dir / "lvs" / "result.json") if eval_dir else None,
    )
    if gds is None and run_dir is not None:
        meta = _read_json(run_dir / "out" / "meta.json")
        if isinstance(meta, dict) and "submission_present" in meta:
            gds = bool(meta["submission_present"])
    return gds, drc, lvs


def _is_candidate_zero_req_crash(
    outcome: str | None,
    run_dir: Path | None,
) -> bool:
    """Reuse ``alw_ext.common_eval.zero_request_candidate_crash`` for dev/exam parity."""
    if outcome != "invalid" or run_dir is None:
        return False
    from alw_ext.common_eval import zero_request_candidate_crash

    rec = _read_json(run_dir / "record.json")
    fault, _reason = zero_request_candidate_crash(run_dir, rec if isinstance(rec, dict) else None)
    return fault


def load_side_state_split(state_dir: Path, split_tasks: list[str]) -> dict[str, Any]:
    """Load per-task exam records from a ``side_exam.py`` / ``run_40task_eval`` state dir."""
    state_dir = state_dir.resolve()
    res = _read_json(state_dir / AREA / "results.json")
    if isinstance(res, dict) and res.get("skipped_equal_v0"):
        return {
            "skipped_equal_v0": True,
            "reused_from": res.get("reused_from"),
            "hash": res.get("hash"),
            "records": {},
        }

    # Prefer ledger directly so even in-progress or interrupted states are readable.
    ledger_path = state_dir / "ledger" / "ledger.jsonl"
    imported: list[dict] = []
    side_runs: list[dict] = []
    if ledger_path.is_file():
        for line in ledger_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("kind") == "side_imported":
                imported.append(entry["data"])
            elif entry.get("kind") == "side_run":
                side_runs.append(entry["data"])

    target_version = None
    target_hash = None
    if imported:
        target_version = imported[-1]["version"]
        target_hash = imported[-1].get("hash")
    elif isinstance(res, dict) and res.get("versions"):
        v = res["versions"][-1]
        target_version = v.get("version")
        target_hash = v.get("hash")

    by_task: dict[str, list[dict]] = {}
    for r in side_runs:
        if target_version is None or r.get("version") == target_version:
            by_task.setdefault(r["task"], []).append(r)

    # Fallback to results.json rows if ledger wasn't copied (e.g. archived results.json only).
    if not by_task and isinstance(res, dict) and res.get("versions"):
        for row in res["versions"][-1].get("rows", []):
            if row.get("outcome") is not None:
                by_task[row["task"]] = [row]

    records: dict[str, dict[str, Any]] = {}
    for task in split_tasks:
        tries = by_task.get(task, [])
        if not tries:
            continue
        last = tries[-1]
        outcome = last.get("outcome")
        run_id = last.get("run")
        run_dir = (state_dir / AREA / "runs" / run_id) if run_id else None
        raw_score: float | None = None
        if outcome == "scored" and last.get("score") is not None:
            raw_score = float(last["score"])
        elif outcome == "no_score":
            raw_score = 0.0

        imputed_zero = False
        infra_invalid = False
        if outcome == "invalid":
            if _is_candidate_zero_req_crash(outcome, run_dir):
                primary_score: float | None = 0.0
                imputed_zero = True
            else:
                primary_score = None
                infra_invalid = True
        else:
            primary_score = raw_score

        gds, drc, lvs = _extract_gate_flags(run_dir, None, primary_score)
        usage = _read_json(run_dir / "usage.json") if run_dir else None
        records[task] = {
            "task": task,
            "outcome": outcome,
            "raw_score": raw_score,
            "primary_score": primary_score,
            "imputed_zero": imputed_zero,
            "infra_invalid": infra_invalid,
            "attempts": len(tries),
            "run": run_id,
            "gds_pass": gds,
            "drc_pass": drc,
            "lvs_pass": lvs,
            "total_tokens": (usage or {}).get("total_tokens") if isinstance(usage, dict) else None,
            "requests": (usage or {}).get("requests") if isinstance(usage, dict) else None,
        }
    return {"skipped_equal_v0": False, "hash": target_hash, "records": records}


def _load_baseline_metrics_index(metrics_root: Path | None) -> dict[str, dict[str, dict]]:
    """Load exact ``metrics.json`` payloads for Claude v5 & Claude v0 from ``metrics_root``."""
    out: dict[str, dict[str, dict]] = {"Claude v5": {}, "Claude v0": {}}
    if metrics_root is None or not metrics_root.is_dir():
        return out
    tsv_path = metrics_root / "first-pass.tsv"
    if tsv_path.is_file():
        with tsv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                ver = (row.get("version") or "").strip()
                task = (row.get("task") or "").strip()
                src = (row.get("source") or "").strip()
                if ver in out and task and src:
                    m = _read_json(metrics_root / src / "metrics.json")
                    if isinstance(m, dict):
                        out[ver][task] = m
    v0_dir = metrics_root / "claude-v0-practice12"
    if v0_dir.is_dir():
        for tdir in v0_dir.iterdir():
            if tdir.is_dir():
                m = _read_json(tdir / "metrics.json")
                if isinstance(m, dict):
                    out["Claude v0"][tdir.name] = m
    return out


def load_baseline_csv(
    csv_path: Path,
    metrics_root: Path | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Load Claude v5 and Claude v0 scores from CSV and exact gate flags from ``metrics_root``."""
    out: dict[str, dict[str, dict[str, Any]]] = {"Claude v5": {}, "Claude v0": {}}
    if metrics_root is None:
        parent = csv_path.resolve().parent
        if (parent / "first-pass.tsv").is_file() or (parent / "claude-v0-practice12").is_dir():
            metrics_root = parent
    metrics_idx = _load_baseline_metrics_index(metrics_root)
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            task = (row.get("task") or "").strip()
            if not task:
                continue
            for arm_label in ("Claude v5", "Claude v0"):
                raw_val = (row.get(f"{arm_label} score") or "").strip()
                if not raw_val:
                    continue
                score = float(raw_val)
                tok_raw = (row.get(f"{arm_label} total_tokens") or "").strip()
                tok = int(float(tok_raw)) if tok_raw else None
                m = metrics_idx.get(arm_label, {}).get(task)
                gds, drc, lvs = _extract_gate_flags(None, m, score)
                out[arm_label][task] = {
                    "task": task,
                    "outcome": "scored",
                    "raw_score": score,
                    "primary_score": score,
                    "imputed_zero": False,
                    "infra_invalid": False,
                    "attempts": 1,
                    "run": None,
                    "gds_pass": gds,
                    "drc_pass": drc,
                    "lvs_pass": lvs,
                    "total_tokens": tok,
                    "requests": None,
                }
    return out


def parse_gateway_cost(path: Path) -> dict[str, Any] | None:
    """Aggregate requests, tokens, and wall-clock hours from Gateway JSONL or summary JSON."""
    if not path.exists():
        return None
    if path.suffix == ".json":
        obj = _read_json(path)
        if isinstance(obj, dict):
            return obj
        return None
    # JSONL (model-requests.jsonl)
    requests = 0
    in_tok = out_tok = cr_tok = cw_tok = 0
    timestamps: list[float] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if e.get("refused"):
            continue
        requests += 1
        in_tok += int(e.get("input_tokens") or 0)
        out_tok += int(e.get("output_tokens") or 0)
        cr_tok += int(e.get("cache_read_tokens") or 0)
        cw_tok += int(e.get("cache_write_tokens") or 0)
        ts = e.get("time") or e.get("timestamp")
        if isinstance(ts, str):
            try:
                timestamps.append(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
            except ValueError:
                pass
        elif isinstance(ts, (int, float)):
            timestamps.append(float(ts))
    wall_h = None
    if len(timestamps) >= 2:
        wall_h = round((max(timestamps) - min(timestamps)) / 3600.0, 3)
    return {
        "requests": requests,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cr_tok,
        "cache_write_tokens": cw_tok,
        "total_tokens": in_tok + out_tok + cr_tok + cw_tok,
        "wall_clock_hours": wall_h,
    }


def load_dev_output(dev_dir: Path) -> dict[str, Any]:
    """Read ``frozen_winner.json`` and optional Gateway cost from an arm's dev output dir."""
    dev_dir = dev_dir.resolve()
    winner = _read_json(dev_dir / "frozen_winner.json") or {}
    dev_records: dict[str, dict[str, Any]] = {}
    task_scores = winner.get("per_task") or winner.get("task_scores") or winner.get("scores") or {}
    if isinstance(task_scores, dict):
        for task, val in task_scores.items():
            if isinstance(val, dict):
                sc_val = val.get("score")
                metrics = val.get("metrics")
                outcome = val.get("outcome", "scored" if sc_val is not None else None)
                explicit_lvs = val.get("lvs_pass")
                explicit_drc = val.get("drc_pass")
            else:
                sc_val = val
                metrics = None
                outcome = "scored" if sc_val is not None else None
                explicit_lvs = explicit_drc = None
            if sc_val is None:
                continue
            s_float = float(sc_val)
            gds, drc, lvs = _extract_gate_flags(None, metrics, s_float)
            if explicit_drc is not None:
                drc = bool(explicit_drc)
            if explicit_lvs is not None:
                lvs = bool(explicit_lvs)
            dev_records[task] = {
                "task": task,
                "outcome": outcome,
                "raw_score": s_float,
                "primary_score": s_float,
                "imputed_zero": False,
                "infra_invalid": False,
                "attempts": 1,
                "run": None,
                "gds_pass": gds,
                "drc_pass": drc,
                "lvs_pass": lvs,
                "total_tokens": None,
                "requests": None,
            }

    cost = None
    if isinstance(winner.get("gateway_totals"), dict):
        cost = dict(winner["gateway_totals"])
    elif isinstance(winner.get("dev_cost"), dict):
        cost = dict(winner["dev_cost"])
    if cost is None:
        for cand in (
            dev_dir / "gateway_cost.json",
            dev_dir / "dev_cost.json",
            dev_dir / "model-requests.jsonl",
            dev_dir / "state" / "model-requests.jsonl",
        ):
            if cand.is_file():
                cost = parse_gateway_cost(cand)
                break
    if cost is not None and cost.get("wall_clock_hours") is None:
        wc_sec = winner.get("wall_clock_seconds") or winner.get("elapsed_seconds")
        if isinstance(wc_sec, (int, float)):
            cost["wall_clock_hours"] = round(wc_sec / 3600.0, 3)

    return {
        "winner": winner,
        "hash": winner.get("candidate_hash") or winner.get("hash"),
        "practice12_dev_records": dev_records,
        "dev_cost": cost,
    }


def _summarize_split(
    records: dict[str, dict[str, Any]],
    split_tasks: list[str],
    ref_records: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    prim_vals: list[float] = []
    raw_vals: list[float] = []
    imputed_zero = 0
    infra_invalid = 0
    gds_pass = drc_pass = lvs_pass = 0
    gds_known = drc_known = lvs_known = 0
    paired_deltas: list[float] = []
    wins = ties = losses = 0

    for t in split_tasks:
        r = records.get(t)
        if not r:
            continue
        ps = r.get("primary_score")
        rs = r.get("raw_score")
        if ps is not None:
            prim_vals.append(float(ps))
        if rs is not None:
            raw_vals.append(float(rs))
        if r.get("imputed_zero"):
            imputed_zero += 1
        if r.get("infra_invalid"):
            infra_invalid += 1
        if r.get("gds_pass") is not None:
            gds_known += 1
            gds_pass += int(bool(r["gds_pass"]))
        if r.get("drc_pass") is not None:
            drc_known += 1
            drc_pass += int(bool(r["drc_pass"]))
        if r.get("lvs_pass") is not None:
            lvs_known += 1
            lvs_pass += int(bool(r["lvs_pass"]))
        if ref_records is not None and ps is not None:
            rr = ref_records.get(t)
            if rr and rr.get("primary_score") is not None:
                delta = float(ps) - float(rr["primary_score"])
                paired_deltas.append(delta)
                if delta > 1e-9:
                    wins += 1
                elif delta < -1e-9:
                    losses += 1
                else:
                    ties += 1

    return {
        "n_total": len(split_tasks),
        "primary_counted": len(prim_vals),
        "primary_mean": statistics.fmean(prim_vals) if prim_vals else None,
        "raw_counted": len(raw_vals),
        "raw_mean": statistics.fmean(raw_vals) if raw_vals else None,
        "imputed_zero_count": imputed_zero,
        "infra_invalid_count": infra_invalid,
        "gds_pass": gds_pass,
        "drc_pass": drc_pass,
        "lvs_pass": lvs_pass,
        "gates_known": min(gds_known, drc_known, lvs_known),
        "paired_n": len(paired_deltas),
        "paired_delta_mean": statistics.fmean(paired_deltas) if paired_deltas else None,
        "wins": wins,
        "ties": ties,
        "losses": losses,
    }


def _fmt_score(v: float | None, n: int, total: int) -> str:
    if v is None:
        return f"— ({n}/{total})"
    return f"{v:.4f} ({n}/{total})"


def _fmt_delta(s: dict[str, Any]) -> str:
    if s["paired_delta_mean"] is None:
        return "—"
    return f"{s['paired_delta_mean']:+.4f} ({s['wins']}W/{s['ties']}T/{s['losses']}L, n={s['paired_n']})"


def cmd_report(args: argparse.Namespace) -> int:
    splits = {
        "practice12": list(PRACTICE12_TASKS),
        "heldout14": list(HELDOUT14_TASKS),
        "remaining14": list(REMAINING14_TASKS),
    }
    if args.splits_json:
        custom = json.loads(Path(args.splits_json).read_text(encoding="utf-8"))
        for k in ("practice12", "heldout14", "remaining14"):
            if k in custom:
                splits[k] = list(custom[k])
    splits["heldout28"] = splits["heldout14"] + splits["remaining14"]
    splits["all40"] = splits["practice12"] + splits["heldout14"] + splits["remaining14"]

    # arm_name -> {split_key -> {task -> record}}
    arm_splits: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    arm_meta: dict[str, dict[str, Any]] = {}

    def ensure_arm(name: str) -> None:
        arm_splits.setdefault(name, {})
        arm_meta.setdefault(name, {"hash": None, "dev_cost": None, "reused_v0_splits": []})

    metrics_root = Path(args.baseline_metrics_root).resolve() if args.baseline_metrics_root else None
    if args.baseline_csv:
        base = load_baseline_csv(Path(args.baseline_csv), metrics_root=metrics_root)
        for arm_label, recs in base.items():
            if not recs:
                continue
            ensure_arm(arm_label)
            for sp in ("practice12", "heldout14", "remaining14"):
                sp_recs = {t: recs[t] for t in splits[sp] if t in recs}
                if sp_recs:
                    arm_splits[arm_label][sp] = sp_recs

    for spec in args.arm_dev or []:
        arm_name, raw_path = _parse_kv(spec, "--arm-dev")
        ensure_arm(arm_name)
        info = load_dev_output(Path(raw_path))
        if info["hash"]:
            arm_meta[arm_name]["hash"] = info["hash"]
        if info["dev_cost"]:
            arm_meta[arm_name]["dev_cost"] = info["dev_cost"]
        if info["practice12_dev_records"]:
            arm_splits[arm_name]["practice12_dev"] = info["practice12_dev_records"]

    for spec in args.arm_dev_cost or []:
        arm_name, raw_path = _parse_kv(spec, "--arm-dev-cost")
        ensure_arm(arm_name)
        arm_meta[arm_name]["dev_cost"] = parse_gateway_cost(Path(raw_path))

    skipped_v0_requests: list[tuple[str, str, str | None]] = []
    for spec in args.arm_split or []:
        lhs, raw_path = _parse_kv(spec, "--arm-split")
        if ":" not in lhs:
            raise SystemExit(f"--arm-split: expected ARM:SPLIT=PATH, got {spec!r}")
        arm_name, split_name = lhs.rsplit(":", 1)
        arm_name, split_name = arm_name.strip(), split_name.strip()
        if split_name not in ("practice12", "heldout14", "remaining14"):
            raise SystemExit(f"--arm-split: unknown split {split_name!r}")
        ensure_arm(arm_name)
        loaded = load_side_state_split(Path(raw_path), splits[split_name])
        if loaded["hash"] and not arm_meta[arm_name]["hash"]:
            arm_meta[arm_name]["hash"] = loaded["hash"]
        if loaded["skipped_equal_v0"]:
            skipped_v0_requests.append((arm_name, split_name, loaded.get("reused_from")))
            arm_meta[arm_name]["reused_v0_splits"].append(split_name)
        else:
            arm_splits[arm_name].setdefault(split_name, {}).update(loaded["records"])

    # Fill reused v0 splits from reused_from path or Claude v0; fail loudly if empty!
    v0_splits = arm_splits.get("Claude v0", {})
    for arm_name, split_name, reused_from in skipped_v0_requests:
        reused_recs: dict[str, dict[str, Any]] = {}
        if reused_from:
            rp = Path(reused_from)
            if rp.is_dir():
                src_loaded = load_side_state_split(rp, splits[split_name])
                if not src_loaded["skipped_equal_v0"]:
                    reused_recs = src_loaded["records"]
            elif rp.is_file() and rp.suffix.lower() == ".csv":
                base_v0 = load_baseline_csv(rp, metrics_root=metrics_root).get("Claude v0", {})
                reused_recs = {t: base_v0[t] for t in splits[split_name] if t in base_v0}
        if not reused_recs and split_name in v0_splits:
            reused_recs = dict(v0_splits[split_name])
        if not reused_recs:
            raise SystemExit(
                f"report: arm {arm_name!r} marked skipped_equal_v0 on {split_name!r}, "
                f"but no Claude v0 records were found for {split_name!r} "
                f"(reused_from={reused_from!r}). Run v0 on {split_name!r} or pass "
                f"--arm-split 'Claude v0:{split_name}=<STATE_DIR>'."
            )
        arm_splits[arm_name][split_name] = reused_recs

    # Build canonical combined all40 and heldout28 maps for each arm.
    # For practice12 in all40: prefer independent practice12 re-eval; fall back to practice12_dev.
    combined_records: dict[str, dict[str, dict[str, Any]]] = {}
    practice_source: dict[str, str] = {}
    for arm_name, sp_map in arm_splits.items():
        if sp_map.get("practice12"):
            p12 = sp_map["practice12"]
            practice_source[arm_name] = "independent"
        elif sp_map.get("practice12_dev"):
            p12 = sp_map["practice12_dev"]
            practice_source[arm_name] = "dev_selected"
        else:
            p12 = {}
            practice_source[arm_name] = "none"
        merged: dict[str, dict[str, Any]] = {}
        merged.update(p12)
        merged.update(sp_map.get("heldout14", {}))
        merged.update(sp_map.get("remaining14", {}))
        combined_records[arm_name] = merged

    preferred_order = ["Claude v0", "GEPA*", "GEPA", "MH*", "MH", "Meta-Harness", "Claude v5", "Claude v9"]
    ordered_arms = [a for a in preferred_order if a in arm_splits] + [
        a for a in arm_splits if a not in preferred_order
    ]

    ref_v0 = combined_records.get("Claude v0")
    ref_v5 = combined_records.get("Claude v5")

    summary_table: dict[str, Any] = {}
    for arm_name in ordered_arms:
        sp_map = arm_splits[arm_name]
        arm_summary: dict[str, Any] = {
            "hash": arm_meta[arm_name]["hash"],
            "practice12_source": practice_source[arm_name],
            "reused_v0_splits": arm_meta[arm_name]["reused_v0_splits"],
            "dev_cost": arm_meta[arm_name]["dev_cost"],
            "splits": {},
        }
        p12_active = (
            sp_map.get("practice12")
            if sp_map.get("practice12")
            else sp_map.get("practice12_dev", {})
        )
        split_inputs = {
            "practice12_dev": (sp_map.get("practice12_dev", {}), splits["practice12"]),
            "practice12_indep": (sp_map.get("practice12", {}), splits["practice12"]),
            "practice12": (p12_active, splits["practice12"]),
            "heldout14": (sp_map.get("heldout14", {}), splits["heldout14"]),
            "remaining14": (sp_map.get("remaining14", {}), splits["remaining14"]),
            "heldout28": (combined_records[arm_name], splits["heldout28"]),
            "all40": (combined_records[arm_name], splits["all40"]),
        }
        for sp_key, (recs, tlist) in split_inputs.items():
            s_v0 = _summarize_split(recs, tlist, ref_v0)
            s_v5 = _summarize_split(recs, tlist, ref_v5)
            arm_summary["splits"][sp_key] = {
                **s_v0,
                "vs_v0": {
                    "paired_n": s_v0["paired_n"],
                    "delta_mean": s_v0["paired_delta_mean"],
                    "wins": s_v0["wins"],
                    "ties": s_v0["ties"],
                    "losses": s_v0["losses"],
                },
                "vs_v5": {
                    "paired_n": s_v5["paired_n"],
                    "delta_mean": s_v5["paired_delta_mean"],
                    "wins": s_v5["wins"],
                    "ties": s_v5["ties"],
                    "losses": s_v5["losses"],
                },
            }
        summary_table[arm_name] = arm_summary

    # Render Markdown report
    lines: list[str] = [
        "# ALW 40-Task Paired Evaluation Report",
        "",
        "## 1. Primary Analysis (Candidate-Caused 0-Request Crashes Imputed as 0.0)",
        "",
        "| Arm | Practice12 (source) | Heldout14 | Remaining14 | Heldout28 | All40 | GDS/DRC/LVS (All40) | Imputed 0-Req |",
        "|---|---|---|---|---|---|---|---:|",
    ]
    for arm in ordered_arms:
        info = summary_table[arm]
        sp = info["splits"]
        a40 = sp["all40"]
        p12_str = f"{_fmt_score(sp['practice12']['primary_mean'], sp['practice12']['primary_counted'], sp['practice12']['n_total'])} ({info['practice12_source']})"
        gates_str = (
            f"{a40['gds_pass']}/{a40['drc_pass']}/{a40['lvs_pass']}"
            + ("" if a40["gates_known"] == a40["primary_counted"] else f" (known={a40['gates_known']})")
            if a40["gates_known"] > 0
            else "—"
        )
        lines.append(
            f"| {arm} | {p12_str} "
            f"| {_fmt_score(sp['heldout14']['primary_mean'], sp['heldout14']['primary_counted'], sp['heldout14']['n_total'])} "
            f"| {_fmt_score(sp['remaining14']['primary_mean'], sp['remaining14']['primary_counted'], sp['remaining14']['n_total'])} "
            f"| {_fmt_score(sp['heldout28']['primary_mean'], sp['heldout28']['primary_counted'], sp['heldout28']['n_total'])} "
            f"| {_fmt_score(a40['primary_mean'], a40['primary_counted'], a40['n_total'])} "
            f"| {gates_str} "
            f"| {a40['imputed_zero_count']} |"
        )

    lines += [
        "",
        "## 2. Raw Un-Imputed Analysis & Paired Deltas (All40)",
        "",
        "| Arm | Raw All40 Mean (n/40) | Infra Invalid | Dev Practice12 | Indep Practice12 | Delta vs Claude v0 (All40) | Delta vs Claude v5 (All40) |",
        "|---|---|---:|---|---|---|---|",
    ]
    for arm in ordered_arms:
        sp = summary_table[arm]["splits"]
        a40 = sp["all40"]
        p_dev = sp["practice12_dev"]
        p_ind = sp["practice12_indep"]
        d_v0 = {**a40["vs_v0"], "paired_delta_mean": a40["vs_v0"]["delta_mean"]}
        d_v5 = {**a40["vs_v5"], "paired_delta_mean": a40["vs_v5"]["delta_mean"]}
        lines.append(
            f"| {arm} "
            f"| {_fmt_score(a40['raw_mean'], a40['raw_counted'], a40['n_total'])} "
            f"| {a40['infra_invalid_count']} "
            f"| {_fmt_score(p_dev['primary_mean'], p_dev['primary_counted'], p_dev['n_total'])} "
            f"| {_fmt_score(p_ind['primary_mean'], p_ind['primary_counted'], p_ind['n_total'])} "
            f"| {_fmt_delta(d_v0)} | {_fmt_delta(d_v5)} |"
        )

    lines += [
        "",
        "## 3. Development Gateway Spend",
        "",
        "| Arm | Hash | Dev Requests | Dev Total Tokens | Dev Wall-Clock (h) |",
        "|---|---|---:|---:|---:|",
    ]
    for arm in ordered_arms:
        info = summary_table[arm]
        c = info["dev_cost"] or {}
        req = c.get("requests")
        tok = c.get("total_tokens")
        wh = c.get("wall_clock_hours")
        lines.append(
            f"| {arm} | {(info['hash'] or '—')[:12]} "
            f"| {req if req is not None else '—'} "
            f"| {f'{tok:,}' if tok is not None else '—'} "
            f"| {f'{wh:.2f}' if isinstance(wh, (int, float)) else '—'} |"
        )

    md_text = "\n".join(lines) + "\n"
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.md").write_text(md_text, encoding="utf-8")

    # Per-task paired CSV
    csv_fields = ["split", "task"]
    for arm in ordered_arms:
        csv_fields.extend([
            f"{arm} primary_score",
            f"{arm} raw_score",
            f"{arm} outcome",
            f"{arm} imputed_zero",
            f"{arm} gds_pass",
            f"{arm} drc_pass",
            f"{arm} lvs_pass",
        ])
    with (out_dir / "paired_scores.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=csv_fields)
        w.writeheader()
        for sp_name in ("practice12", "heldout14", "remaining14"):
            for task in splits[sp_name]:
                row: dict[str, Any] = {"split": sp_name, "task": task}
                for arm in ordered_arms:
                    r = combined_records[arm].get(task, {})
                    row[f"{arm} primary_score"] = r.get("primary_score")
                    row[f"{arm} raw_score"] = r.get("raw_score")
                    row[f"{arm} outcome"] = r.get("outcome")
                    row[f"{arm} imputed_zero"] = r.get("imputed_zero")
                    row[f"{arm} gds_pass"] = r.get("gds_pass")
                    row[f"{arm} drc_pass"] = r.get("drc_pass")
                    row[f"{arm} lvs_pass"] = r.get("lvs_pass")
                w.writerow(row)

    report_payload = {
        "splits": {k: splits[k] for k in ("practice12", "heldout14", "remaining14")},
        "arms": ordered_arms,
        "summary": summary_table,
        "per_task": {
            arm: {t: combined_records[arm].get(t) for t in splits["all40"]}
            for arm in ordered_arms
        },
    }
    (out_dir / "report.json").write_text(
        json.dumps(report_payload, indent=2) + "\n", encoding="utf-8"
    )
    print(md_text)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="ALW 40-task evaluation runner & paired report generator."
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run frozen harnesses on a split with interleaved waves.")
    p_run.add_argument("--scenario", required=True, help="Path to 23123b4 ALW scenario directory.")
    p_run.add_argument(
        "--split",
        required=True,
        choices=("heldout14", "remaining14", "practice12"),
        help="Target split to evaluate.",
    )
    p_run.add_argument(
        "--state-root",
        required=True,
        help="Root directory where per-(arm, split) State directories are created.",
    )
    p_run.add_argument(
        "--arm",
        action="append",
        required=True,
        help="Arm specification NAME=HARNESS_OR_OUTPUT_DIR (repeatable).",
    )
    p_run.add_argument("--parallel", type=int, default=4, help="Global concurrent solver slots.")
    p_run.add_argument("--seed", type=int, default=42, help="RNG seed for interleaved wave order.")
    p_run.add_argument(
        "--v0-hash",
        default=DEFAULT_V0_HASH_PREFIX,
        help="v0 harness hash prefix used to deduplicate or reuse --v0-existing (empty disables).",
    )
    p_run.add_argument(
        "--v0-existing",
        default=None,
        help="Existing Claude v0 state dir or CSV covering this split; skips v0 arms ONLY when complete.",
    )
    p_run.add_argument(
        "--force-run-v0",
        action="store_true",
        help="Run even if an arm's harness hash matches --v0-hash.",
    )
    p_run.add_argument(
        "--expected-response-model",
        default=DEFAULT_EXPECTED_MODEL,
        help="Expected usage.json response_models entry (empty disables check).",
    )
    p_run.add_argument(
        "--no-gateway",
        action="store_true",
        help="Disable Gateway (offline stub testing only).",
    )
    p_run.add_argument("--tasks", default=None, help="Optional comma-separated task ID override.")
    p_run.add_argument("--dry-run", action="store_true", help="Print plan and exit without running.")

    p_rep = sub.add_parser("report", help="Aggregate 40-task paired scores and costs.")
    p_rep.add_argument("--baseline-csv", default=None, help="Path to claude-v5-v0-40-tasks-updated.csv.")
    p_rep.add_argument(
        "--baseline-metrics-root",
        default=None,
        help="Directory with first-pass.tsv and claude-v0-practice12/ for exact GDS/DRC/LVS flags "
             "(defaults to --baseline-csv parent directory when present).",
    )
    p_rep.add_argument(
        "--arm-split",
        action="append",
        default=[],
        help="ARM:SPLIT=STATE_DIR (repeatable; SPLIT in practice12|heldout14|remaining14).",
    )
    p_rep.add_argument(
        "--arm-dev",
        action="append",
        default=[],
        help="ARM=DEV_OUTPUT_DIR containing frozen_winner.json and Gateway logs (repeatable).",
    )
    p_rep.add_argument(
        "--arm-dev-cost",
        action="append",
        default=[],
        help="ARM=PATH to model-requests.jsonl or cost summary JSON (repeatable).",
    )
    p_rep.add_argument("--splits-json", default=None, help="Optional JSON overriding split task lists.")
    p_rep.add_argument("--out-dir", required=True, help="Directory for report.md, paired_scores.csv, report.json.")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "report":
        return cmd_report(args)
    ap.error(f"unknown subcommand: {args.cmd}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
