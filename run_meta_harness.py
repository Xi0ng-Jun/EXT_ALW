#!/usr/bin/env python3
"""Meta-Harness on AnalogLayoutWorld: the outer loop (faithful port of
``stanford-iris-lab/meta-harness`` ``reference_examples/terminal_bench_2/meta_harness.py``).

Per iteration ``t`` (until the 48 h wall-clock deadline; no token or request cap):

1. a fresh, stateless proposer session (``alw_ext.mh_proposer``: air-gapped developer
   container, no ``hb``, reads ``/history``) writes ONE candidate harness, then
   ``pending_eval.json`` and ``READY``;
2. no ``READY`` / bad delivery / failed static lint -> the iteration is logged in
   ``/history`` (``evolution_summary.jsonl``) at zero solver cost and the loop continues;
3. otherwise the candidate is evaluated on ALL practice tasks (12) through
   ``alw_ext.common_eval.ALWEvalHarness`` (parallel 4, persistent (hash, task) cache);
   if the deadline passes mid-candidate, runs under way finish, nothing new starts, the
   incomplete candidate is logged (it can never be frozen) and the loop ends;
4. ``/history`` (raw run artifacts) and ``frontier_val.json`` are updated.

Gen-0 is the existing v0 baseline: its 12 practice runs are preloaded at zero cost and
seeded as ``candidates/cand_000_v0``. At exit the best 12/12-complete candidate is frozen
(``frozen_harness/``, ``frozen_winner.json``).

    python3 run_meta_harness.py --scenario <hb>/scenarios/alw --state <state> \\
        --v0-dir <state>/harness/versions/v0 --baseline-root <hb-alw-base> \\
        --output-dir <out> --hours 48 --parallel 4
"""
from __future__ import annotations

import argparse
import json
import shutil
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from alw_ext import DEFAULT_EXPECTED_RESPONSE_MODEL, V0_HASH_PREFIX  # noqa: E402
from alw_ext import mh_history, mh_proposer  # noqa: E402
from alw_ext.lint_harness import lint_candidate_dir  # noqa: E402

AREA = "mh"
PROPOSER_OWNER_PREFIX = "optimizer/mh_proposer"
_interrupted = False


def _handle_signal(signum, frame):  # meta_harness.py: finish the current step, then stop
    global _interrupted
    if _interrupted:
        raise KeyboardInterrupt
    _interrupted = True
    print("\nInterrupted, finishing current step...", flush=True)


def _ts() -> str:
    return datetime.now().strftime("[%H:%M:%S]")


def _elapsed(seconds: float) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else (f"{m}m{s:02d}s" if m else f"{s}s")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Meta-Harness outer loop on ALW (48 h wall clock)")
    p.add_argument("--scenario", required=True, help="prepared scenarios/alw directory")
    p.add_argument("--state", required=True, help="this arm's own hb state directory")
    p.add_argument("--v0-dir", required=True, help="the v0 harness folder (Claude Code as is)")
    p.add_argument("--baseline-root", required=True,
                   help="v0 practice baselines (<task>/try/runs/r0001 or a materials pack)")
    p.add_argument("--output-dir", required=True)
    p.add_argument("--hours", type=float, default=48.0, help="wall-clock budget (only cap)")
    p.add_argument("--parallel", type=int, default=4, help="concurrent solver runs")
    p.add_argument("--propose-timeout", type=int, default=mh_proposer.DEFAULT_PROPOSE_TIMEOUT,
                   help="wall-clock limit of one proposer session (s)")
    p.add_argument("--max-iterations", type=int, default=100)
    p.add_argument("--smoke-task", default=None,
                   help="optional practice task for a 1-run crash check before the full eval")
    p.add_argument("--smoke-seconds", type=float, default=1800,
                   help="time limit of the smoke run (0: full solver settings; such a smoke "
                        "run is cached and reused by the 12-task evaluation)")
    p.add_argument("--skip-smoke", action="store_true",
                   help="no smoke run (default unless --smoke-task is given)")
    p.add_argument("--early-abort-crashes", type=int, default=4,
                   help="stop a candidate's evaluation when its first N new runs are all "
                        "0-request start crashes (0 disables); such a candidate stays "
                        "incomplete and is never frozen")
    p.add_argument("--max-consecutive-proposer-failures", type=int, default=5,
                   help="abort when this many proposer sessions in a row made 0 model "
                        "requests (a broken proposer setup, not a bad proposal)")
    p.add_argument("--expected-response-model", default=DEFAULT_EXPECTED_RESPONSE_MODEL,
                   help="'none' disables the model-drift guard")
    p.add_argument("--expected-hash-prefix", default=V0_HASH_PREFIX,
                   help="'none' disables the v0 hash check")
    p.add_argument("--proposer-model", default=None,
                   help="default: the scenario's developer model")
    p.add_argument("--image", default=None, help="default: the scenario's developer image")
    p.add_argument("--no-gateway", action="store_true",
                   help="offline tests only: solver runs without a gateway")
    p.add_argument("--dry-run", action="store_true",
                   help="check inputs and print the plan; start nothing, write nothing")
    return p


def _none(v: str | None) -> str | None:
    return None if v is None or str(v).lower() in ("", "none", "null") else v


# --------------------------------------------------------------------------- dry run
def dry_run(args: argparse.Namespace) -> int:
    """Check every input without opening the state, starting Docker or a gateway."""
    from harness_builder import scenario as sc
    from harness_builder.harness_repo import tree_hash
    from alw_ext.common_eval import discover_v0_baseline

    problems: list[str] = []
    scenario = sc.load(args.scenario)
    tasks = list(scenario.practice)
    if len(tasks) != 12:
        problems.append(f"expected 12 practice tasks, scenario has {len(tasks)}")
    v0 = Path(args.v0_dir)
    h = tree_hash(v0) if v0.is_dir() else None
    prefix = _none(args.expected_hash_prefix)
    if h is None:
        problems.append(f"{v0}: not a directory")
    elif prefix and not h.startswith(prefix):
        problems.append(f"v0 hash {h[:12]} does not start with {prefix}")
    lint = lint_candidate_dir(v0, "full") if v0.is_dir() else None
    if lint is not None and not lint.ok:
        problems.append("v0 fails lint: " + "; ".join(lint.errors))
    try:
        found = discover_v0_baseline(args.baseline_root, tasks)
        baseline = {t: str(v["path"]) for t, v in found.items()}
    except (OSError, ValueError) as e:
        baseline = {}
        problems.append(f"baseline: {e}")
    if args.smoke_task and args.smoke_task not in tasks:
        problems.append(f"--smoke-task {args.smoke_task} is not a practice task")
    wrapper = mh_proposer.scenario_claude_wrapper(scenario)
    warnings: list[str] = []
    if wrapper is None:
        warnings.append("scenario has no container/claude + claude_guard.py: the Docker "
                        "proposer cannot run (only an injected proposer_fn can)")
    plan = {
        "method": "meta-harness", "scenario": str(scenario.root), "state": args.state,
        "output_dir": args.output_dir, "hours": args.hours, "token_cap": None,
        "request_cap": None, "parallel": args.parallel, "tasks": tasks,
        "propose_timeout_s": args.propose_timeout, "max_iterations": args.max_iterations,
        "smoke": None if (args.skip_smoke or not args.smoke_task)
        else {"task": args.smoke_task, "seconds": args.smoke_seconds},
        "early_abort_crashes": args.early_abort_crashes,
        "expected_response_model": _none(args.expected_response_model),
        "proposer_model": args.proposer_model or scenario.models.get("developer"),
        "image": args.image or scenario.developer.get("image") or mh_proposer.DEFAULT_IMAGE,
        "claude_wrapper": str(wrapper) if wrapper else None,
        "v0_hash": h, "v0_baseline_runs": baseline, "warnings": warnings,
        "problems": problems}
    print(json.dumps(plan, indent=1))
    return 1 if problems else 0


# --------------------------------------------------------------------------- helpers
def make_early_abort(n: int) -> Callable[[dict], bool] | None:
    """abort_if for evaluate_batch: the first ``n`` new runs were all 0-request crashes."""
    if n <= 0:
        return None
    from alw_ext.common_eval import START_CRASH

    def abort(records: dict) -> bool:
        new = [r for r in records.values() if not r.from_cache]
        return len(new) >= n and all(
            r.outcome == START_CRASH and not (r.usage or {}).get("requests") for r in new)
    return abort


def snapshot_candidate(src: Path, dst: Path) -> Path:
    """Freeze what the proposer delivered (later writes to its workspace do not count)."""
    if dst.exists():
        mh_history._rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    return dst


def lint_dict(lint: Any) -> dict:
    return {"ok": bool(lint.ok), "errors": list(lint.errors),
            "warnings": list(getattr(lint, "warnings", []) or []), "mode": "full"}


def proposer_config(args: argparse.Namespace, scenario: Any) -> mh_proposer.ProposerConfig:
    dev = getattr(scenario, "developer", None) or {}
    model = args.proposer_model or (scenario.models.get("developer") if scenario else None) \
        or mh_proposer.DEFAULT_PROPOSER_MODEL
    return mh_proposer.ProposerConfig(
        image=args.image or dev.get("image") or mh_proposer.DEFAULT_IMAGE, model=model,
        timeout_s=float(args.propose_timeout),
        effort=str(dev.get("effort") or "max"),
        max_output_tokens=int(dev.get("max_output_tokens") or 128000),
        memory=dev.get("memory", "16g"), cpus=dev.get("cpus", 4),
        pids_limit=dev.get("pids_limit"))


# --------------------------------------------------------------------------- smoke
def smoke_test(smoke_harness: Any, snapshot: Path, task: str, name: str) -> tuple[bool, dict]:
    """meta_harness.py::smoke_test: one run on one task; fails on a 0-request start crash.

    Infrastructure trouble (invalid / runner error) does not fail the candidate.
    """
    from alw_ext.common_eval import LINT_FAILED, START_CRASH, DeadlineReached

    try:
        recs = smoke_harness.evaluate_batch(snapshot, [task], note=f"mh smoke {name}",
                                            name=name)
    except DeadlineReached as e:
        return False, {"task": task, "error": "deadline", "partial": list(e.partial)}
    rec = recs.get(task)
    if rec is None:
        return False, {"task": task, "error": "no record"}
    info = {"task": task, "outcome": rec.outcome, "score": rec.score, "note": rec.note,
            "requests": (rec.usage or {}).get("requests"), "run_dir": rec.run_dir,
            "from_cache": rec.from_cache}
    return rec.outcome not in (START_CRASH, LINT_FAILED), info


# --------------------------------------------------------------------------- the loop
def run_loop(args: argparse.Namespace, *, harness: Any, history: mh_history.HistoryStore,
             proposer: mh_proposer.MHProposer, deadline: Any, out: Path,
             smoke_harness: Any = None) -> dict:
    """Iterate until the deadline / max iterations; returns why and how far it got."""
    from alw_ext.common_eval import DeadlineReached, ModelDriftError

    tasks = list(harness.tasks)
    abort_if = make_early_abort(args.early_abort_crashes)
    use_smoke = bool(args.smoke_task) and not args.skip_smoke
    start_iteration = history.next_iteration()
    stop_reason, consecutive_dead, done = "max_iterations", 0, 0
    for iteration in range(start_iteration, args.max_iterations + 1):
        if _interrupted:
            stop_reason = "interrupted"
            break
        if deadline.expired():
            stop_reason = "deadline"
            break
        iter_start = time.time()
        best_name, best_avg = history.best()
        print(f"\n{_ts()} Iteration {iteration}  frontier={best_name} @ {best_avg:.4f}  "
              f"remaining={_elapsed(deadline.remaining())}\n{'─' * 60}", flush=True)
        # Propose (fresh stateless session; never longer than the time left)
        timeout = max(1.0, min(float(args.propose_timeout), deadline.remaining()))
        res = proposer.propose(iteration, timeout_s=timeout)
        propose_time = time.time() - iter_start
        timing = {"propose": round(propose_time, 1), "bench": None}
        pending = dict(res.pending or {})
        name = pending.get("name") or "no_candidate"
        proposal = {**pending, "proposer": res.to_dict()}
        print(f"  {_ts()} proposer: ready={res.ready} name={name} exit={res.exit_code} "
              f"timed_out={res.timed_out} ({_elapsed(propose_time)}) "
              f"requests={(res.usage or {}).get('requests')}", flush=True)
        extra = {"proposer_usage": res.usage}
        done += 1
        if not res.ok:
            outcome = ("proposer_error" if res.error else
                       "no_ready" if not res.ready else "bad_delivery")
            history.record_candidate(iteration, name, harness_dir=res.candidate_dir,
                                     proposal=proposal, outcome=outcome, timing_s=timing,
                                     extra={**extra, "problems": res.problems})
            print(f"  {_ts()} FAIL {outcome}: {'; '.join(res.problems) or res.error}")
            if proposer.proposer_fn is None and not (res.usage or {}).get("requests"):
                consecutive_dead += 1
                if consecutive_dead >= args.max_consecutive_proposer_failures > 0:
                    stop_reason = "proposer_broken"
                    break
            else:
                consecutive_dead = 0
            continue
        consecutive_dead = 0
        cand_name = mh_history.candidate_dirname(iteration, name)
        snap = snapshot_candidate(res.candidate_dir, out / "proposals" / cand_name / "harness")
        lint = lint_candidate_dir(snap, "full")
        if not lint.ok:
            history.record_candidate(iteration, name, harness_dir=snap, proposal=proposal,
                                     lint=lint_dict(lint), outcome="lint_failed",
                                     timing_s=timing, extra=extra)
            print(f"  {_ts()} lint FAIL: {'; '.join(lint.errors)[:500]}")
            continue
        if use_smoke:
            ok, info = smoke_test(smoke_harness, snap, args.smoke_task, cand_name)
            extra["smoke"] = info
            if not ok:
                history.record_candidate(iteration, name, harness_dir=snap, proposal=proposal,
                                         lint=lint_dict(lint), outcome="smoke_failed",
                                         timing_s=timing, extra=extra)
                print(f"  {_ts()} smoke FAIL: {info}")
                if deadline.expired():
                    stop_reason = "deadline"
                    break
                continue
        # Benchmark: all practice tasks
        meta = harness.register_candidate(snap, note=f"mh iter {iteration} {name}",
                                          name=cand_name)
        print(f"  {_ts()} benchmarking {cand_name} ({meta['version']} {meta['hash'][:12]}) "
              f"on {len(tasks)} tasks", flush=True)
        bench_start = time.time()
        stop_after, outcome = None, None
        try:
            records = harness.evaluate_batch(snap, tasks, note=f"mh iter {iteration} {name}",
                                             name=cand_name, abort_if=abort_if)
        except DeadlineReached as e:
            records, stop_after = e.partial, "deadline"
            extra["not_started"] = e.pending
            outcome = f"incomplete {sum(1 for t in tasks if t in records)}/{len(tasks)} (deadline)"
        except ModelDriftError as e:
            records, stop_after = e.partial, "model_drift"
            extra["model_drift"] = e.details
            outcome = "model_drift"
        timing["bench"] = round(time.time() - bench_start, 1)
        counted = sum(1 for t in tasks if mh_history.record_score(records.get(t)) is not None)
        if outcome is None and counted < len(tasks):
            not_started = [t for t in tasks if t not in records]
            if not_started:
                outcome = (f"incomplete {counted}/{len(tasks)} "
                           f"(early abort: 0-request start crashes)")
                extra.update(aborted_early=True, not_started=not_started)
            else:
                outcome = f"incomplete {counted}/{len(tasks)} (invalid/error runs)"
                extra["uncounted"] = {t: records[t].outcome for t in tasks
                                      if mh_history.record_score(records[t]) is None}
        row = history.record_candidate(iteration, name, harness_dir=snap, proposal=proposal,
                                       lint=lint_dict(lint), records=records, outcome=outcome,
                                       timing_s=timing, hash_=meta["hash"],
                                       version=meta["version"], extra=extra)
        nb_name, nb_avg = history.best()
        status = "NEW BEST" if nb_avg > best_avg else "no improvement"
        print(f"  {_ts()} {row['outcome']}  {status}  frontier={nb_name} @ {nb_avg:.4f}  "
              f"timing: propose={_elapsed(propose_time)} bench={_elapsed(timing['bench'])} "
              f"total={_elapsed(time.time() - iter_start)}", flush=True)
        if stop_after:
            stop_reason = stop_after
            break
    else:
        stop_reason = "max_iterations"
    return {"stop_reason": stop_reason, "iterations_run": done,
            "first_iteration": start_iteration, "next_iteration": history.next_iteration()}


# --------------------------------------------------------------------------- setup + freeze
def run(args: argparse.Namespace, *, proposer_fn: mh_proposer.ProposerFn | None = None,
        gateway: Any = None, clock: Callable[[], float] | None = None) -> dict:
    """The whole arm: preload v0, seed /history, loop, freeze. Returns the run summary.

    ``proposer_fn(iteration, history_dir, workspace_dir) -> bool`` replaces the Docker
    proposer session (offline tests). ``gateway`` overrides ``open_gateway(state)``.
    """
    import contextlib

    from harness_builder import scenario as sc
    from harness_builder.state import exclusive, open_state
    from alw_ext.common_eval import (ALWEvalHarness, DeadlineGuard, NoCompleteCandidate,
                                     gateway_log_totals, open_gateway)

    t_start = time.time()
    out = Path(args.output_dir).absolute()
    out.mkdir(parents=True, exist_ok=True)
    scenario = sc.load(args.scenario)
    if proposer_fn is None and mh_proposer.scenario_claude_wrapper(scenario) is None:
        raise SystemExit(f"{scenario.root}/container has no claude + claude_guard.py; "
                         "the proposer container cannot launch Claude Code")
    state = open_state(args.state, scenario)
    if state.ledger.last("exam_started") is not None:
        raise SystemExit("an exam has been started in this state directory; refusing")
    tasks = list(scenario.practice)
    expected_model = _none(args.expected_response_model)
    deadline = DeadlineGuard(args.hours, state_file=out / "deadline.json",
                             **({"clock": clock} if clock else {}))
    log_path = state.root / "model-requests.jsonl"
    with contextlib.ExitStack() as stack:
        stack.enter_context(exclusive(state.root, "meta-harness development"))
        if gateway is None and not args.no_gateway:
            gateway = stack.enter_context(open_gateway(state, log_path=log_path))
        harness = ALWEvalHarness(state, out / "eval_cache", gateway=gateway, area=AREA,
                                 tasks=tasks, parallel=args.parallel, deadline=deadline,
                                 expected_response_model=expected_model, lint_mode="full")
        v0_records = harness.preload_v0_baseline(
            args.v0_dir, args.baseline_root, tasks,
            expected_hash_prefix=_none(args.expected_hash_prefix),
            name=mh_history.candidate_dirname(0, mh_history.V0_NAME))
        v0_meta = harness.register_candidate(args.v0_dir)
        history = mh_history.HistoryStore(out / "history", tasks)
        history.seed_v0(v0_meta["harness_path"], v0_records, hash_=v0_meta["hash"],
                        version=v0_meta["version"])
        smoke_harness = None
        if args.smoke_task and not args.skip_smoke:
            if args.smoke_task not in tasks:
                raise SystemExit(f"--smoke-task {args.smoke_task} is not a practice task")
            smoke_harness = harness if not args.smoke_seconds else ALWEvalHarness(
                state, out / "smoke_cache", gateway=gateway, area=f"{AREA}_smoke",
                tasks=tasks, parallel=1, deadline=deadline,
                expected_response_model=expected_model, run_seconds=args.smoke_seconds,
                lint_mode=None)
        views = out / "proposer"
        tasks_view = mh_proposer.build_tasks_view(scenario, tasks, views / "tasks")
        materials_view = mh_proposer.build_materials_view(state.root / "materials",
                                                          views / "materials")
        proposer = mh_proposer.MHProposer(
            root=views, history_dir=history.root, tasks=tasks, tasks_view=tasks_view,
            materials_view=materials_view,
            claude_wrapper_dir=mh_proposer.scenario_claude_wrapper(scenario),
            gateway=gateway, config=proposer_config(args, scenario), proposer_fn=proposer_fn,
            hidden_env=(scenario.models.get("upstream_key_env", "SSAP_UPSTREAM_KEY"),))
        print(f"{_ts()} Meta-Harness (ALW)  out={out}  tasks={len(tasks)}  "
              f"parallel={args.parallel}  hours={args.hours}  "
              f"v0={v0_meta['hash'][:12]}  remaining={_elapsed(deadline.remaining())}",
              flush=True)
        loop = run_loop(args, harness=harness, history=history, proposer=proposer,
                        deadline=deadline, out=out, smoke_harness=smoke_harness)
        if gateway is not None and hasattr(gateway, "wait_idle"):
            gateway.wait_idle(timeout=60)
    # Freeze: the best candidate with counted results on ALL practice tasks (12/12).
    totals = gateway_log_totals(log_path)
    extra = {"method": "meta-harness", "stop_reason": loop["stop_reason"],
             "iterations_run": loop["iterations_run"], "history": str(history.root),
             "frontier": history.frontier().get("_best"),
             "proposer_gateway_totals": gateway_log_totals(log_path, PROPOSER_OWNER_PREFIX),
             "solver_gateway_totals": gateway_log_totals(log_path, f"{AREA}/"),
             "deadline_hours": args.hours, "deadline_start_unix": deadline.start_unix}
    try:
        winner = harness.select_frozen_winner(out, gateway_totals=totals,
                                              wall_clock_seconds=round(deadline.elapsed(), 1),
                                              extra=extra)
    except NoCompleteCandidate as e:
        winner = {"error": str(e)}
    summary = {**extra, "winner": {k: winner.get(k) for k in (
        "name", "version", "hash", "mean", "lvs_pass_count", "drc_pass_count", "is_v0",
        "error")}, "gateway_totals": totals, "loop": loop,
        "process_seconds": round(time.time() - t_start, 1)}
    (out / "mh_run_summary.json").write_text(json.dumps(summary, indent=1, default=str))
    print(f"\n{_ts()} Meta-Harness done: {loop['stop_reason']}; frozen "
          f"{summary['winner'].get('name')} mean={summary['winner'].get('mean')}", flush=True)
    return summary


def main(argv: Sequence[str] | None = None,
         proposer_fn: mh_proposer.ProposerFn | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.parallel < 1 or args.hours <= 0:
        print("--parallel must be >= 1 and --hours > 0", file=sys.stderr)
        return 2
    if args.dry_run:
        return dry_run(args)
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    summary = run(args, proposer_fn=proposer_fn)
    if summary["stop_reason"] in ("model_drift", "proposer_broken"):
        return 3
    return 0 if "error" not in summary["winner"] or not summary["winner"]["error"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
