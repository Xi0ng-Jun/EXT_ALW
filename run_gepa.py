#!/usr/bin/env python3
"""GEPA external baseline runner on AnalogLayoutWorld (Claude v0, 48 h wall-clock budget).

Runs unmodified upstream ``gepa.optimize`` optimizing ``{"CLAUDE.md": ...}`` layered onto an
exact copy of Claude ``v0`` (``1ed4a20019e7``) across all 12 ALW practice tasks:
- ``trainset = state.scenario.practice`` (all 12 practice tasks), ``valset = None``
- ``reflection_minibatch_size = 3``, ``candidate_selection_strategy = "pareto"``,
  ``frontier_type = "instance"``, ``use_merge = False``, ``cache_evaluation = True``
- Pre-warms ``v0`` 12-task baseline + ASI into persistent ``(candidate_hash, task_id)`` cache
  at 0 model cost; parent minibatch evaluations (``capture_traces=True``) always hit disk cache.
- Enforces ONLY the 48-hour wall-clock budget (no token/request caps); ``Gateway`` meters both
  reflection LM calls (``owner="optimizer/gepa_reflection"``) and solver ``Runner.run`` calls.
- At exit, freezes the best candidate with 12/12 completed practice evaluations via
  ``select_frozen_winner`` into ``<output-dir>/frozen_harness/`` and ``frozen_winner.json``.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
_VENDORED_GEPA_SRC = HERE / "third_party" / "gepa" / "src"
if (
    "gepa" not in sys.modules
    and _VENDORED_GEPA_SRC.is_dir()
    and str(_VENDORED_GEPA_SRC) not in sys.path
):
    try:
        _gepa_spec = importlib.util.find_spec("gepa")
    except (ModuleNotFoundError, ValueError):
        _gepa_spec = None
    if _gepa_spec is None:
        sys.path.insert(0, str(_VENDORED_GEPA_SRC))

from alw_ext import DEFAULT_EXPECTED_RESPONSE_MODEL, V0_HASH_PREFIX  # noqa: E402
from alw_ext.gepa_adapter import (  # noqa: E402
    ALWGEPAAdapter,
    DEFAULT_MAX_CONSECUTIVE_REFLECTION_FAILURES,
    DEFAULT_REFLECTION_MAX_TOKENS,
    DEFAULT_REFLECTION_OWNER,
    DEFAULT_REFLECTION_POOL,
    DEFAULT_SOLVER_MODEL,
    GatewayReflectionLM,
    ReflectionProbeError,
    optimize_with_gepa,
    read_v0_claude_md,
)
from alw_ext.lint_harness import lint_candidate_dir  # noqa: E402

AREA = "gepa"


def _ts() -> str:
    return datetime.now().strftime("[%H:%M:%S]")


def _none(val: str | None) -> str | None:
    if val is None or str(val).strip().lower() in ("", "none", "null"):
        return None
    return val


def _resolve_reflection_max_tokens(explicit: int | None, scenario: Any) -> int:
    if explicit is not None:
        return int(explicit)
    dev = getattr(scenario, "developer", None) or {}
    if dev.get("max_output_tokens"):
        return int(dev["max_output_tokens"])
    cmd = " ".join(str(x) for x in (dev.get("command") or ()))
    m = re.search(r"CLAUDE_CODE_MAX_OUTPUT_TOKENS=(\d+)", cmd)
    if m:
        return int(m.group(1))
    return DEFAULT_REFLECTION_MAX_TOKENS


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="GEPA prompt evolution on ALW practice12 (48 h wall-clock budget)"
    )
    p.add_argument("--scenario", required=True, help="prepared scenarios/alw directory")
    p.add_argument("--state", required=True, help="isolated harness_builder state directory")
    p.add_argument(
        "--v0-dir",
        default=None,
        help="Claude v0 harness directory (defaults to scenario.initial_harness)",
    )
    p.add_argument(
        "--baseline-root",
        required=True,
        help="existing 12-task v0 baseline root (<task>/try/runs/r0001 or materials pack)",
    )
    p.add_argument("--output-dir", required=True, help="output directory for GEPA state & freeze")
    p.add_argument("--hours", type=float, default=48.0, help="wall-clock limit in hours (only cap)")
    p.add_argument("--parallel", type=int, default=4, help="max concurrent solver runs")
    p.add_argument("--seed", type=int, default=0, help="GEPA random seed")
    p.add_argument(
        "--model",
        default=None,
        help="reflection model deployment name (defaults to scenario developer/solver model)",
    )
    p.add_argument(
        "--expected-response-model",
        default=DEFAULT_EXPECTED_RESPONSE_MODEL,
        help="expected upstream response model ('none' or '' disables drift check)",
    )
    p.add_argument(
        "--expected-hash-prefix",
        default=V0_HASH_PREFIX,
        help="expected v0 snapshot hash prefix ('none' disables check)",
    )
    p.add_argument(
        "--reflection-max-tokens",
        type=int,
        default=None,
        help="max_tokens for reflection LM requests (default: scenario.developer.max_output_tokens or 128000)",
    )
    p.add_argument(
        "--max-consecutive-reflection-failures",
        type=int,
        default=DEFAULT_MAX_CONSECUTIVE_REFLECTION_FAILURES,
        help="abort with stop_reason='reflection_broken' (rc 3) after N consecutive failed reflection calls (0 disables)",
    )
    p.add_argument(
        "--skip-startup-probe",
        action="store_true",
        help="skip the fail-fast reflection LM startup probe before gepa.optimize",
    )
    p.add_argument(
        "--probe-reflection",
        action="store_true",
        help="with --dry-run: send 1 real reflection probe through Gateway when upstream key is set",
    )
    p.add_argument(
        "--no-gateway",
        action="store_true",
        help="offline tests only: run without starting Gateway",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="validate scenario, v0 hash, lint, and 12-task baseline discovery without running",
    )
    return p


def dry_run(args: argparse.Namespace) -> int:
    """Validate inputs and print JSON execution plan without modifying state or calling models."""
    import gepa
    from harness_builder import scenario as sc
    from harness_builder.harness_repo import tree_hash

    from alw_ext.common_eval import discover_v0_baseline

    problems: list[str] = []
    scenario = sc.load(args.scenario)
    tasks = list(scenario.practice)
    if len(tasks) != 12:
        problems.append(f"expected 12 practice tasks, scenario has {len(tasks)}")

    v0 = Path(args.v0_dir).resolve() if args.v0_dir else Path(scenario.initial_harness).resolve()
    v0_hash = tree_hash(v0) if v0.is_dir() else None
    prefix = _none(args.expected_hash_prefix)
    if v0_hash is None:
        problems.append(f"{v0}: not a directory")
    elif prefix and not v0_hash.startswith(prefix):
        problems.append(f"v0 hash {v0_hash[:12]} does not start with {prefix}")

    lint = lint_candidate_dir(v0, mode="claude_md_only") if v0.is_dir() else None
    if lint is not None and not lint.ok:
        problems.append("v0 fails claude_md_only lint: " + "; ".join(lint.errors))

    try:
        found = discover_v0_baseline(args.baseline_root, tasks)
        baseline = {t: str(info["path"]) for t, info in found.items()}
    except (OSError, ValueError) as exc:
        baseline = {}
        problems.append(f"baseline: {exc}")

    resolved_model = (
        args.model
        or scenario.models.get("developer")
        or scenario.models.get("solver")
        or DEFAULT_SOLVER_MODEL
    )
    resolved_max_tokens = _resolve_reflection_max_tokens(
        getattr(args, "reflection_max_tokens", None), scenario
    )
    probe_info: dict[str, Any] | None = None
    if getattr(args, "probe_reflection", False):
        key_env = scenario.models.get("upstream_key_env", "SSAP_UPSTREAM_KEY")
        if not os.environ.get(key_env):
            probe_info = {
                "ok": None,
                "skipped": True,
                "reason": f"environment variable {key_env} is not set",
            }
        else:
            from harness_builder.gateway import Gateway

            try:
                with Gateway.from_scenario(scenario, log_path=None) as gw:
                    probe_lm = GatewayReflectionLM(
                        gw,
                        model=resolved_model,
                        pool=DEFAULT_REFLECTION_POOL,
                        owner=f"{DEFAULT_REFLECTION_OWNER}_probe",
                        max_tokens=resolved_max_tokens,
                        max_retries=2,
                        expected_response_model=_none(args.expected_response_model),
                    )
                    reply = probe_lm.probe()
                    probe_info = {
                        "ok": True,
                        "skipped": False,
                        "reply_chars": len(reply),
                        "usage": gw.pool_usage(DEFAULT_REFLECTION_POOL),
                    }
            except Exception as exc:
                probe_info = {"ok": False, "skipped": False, "error": str(exc)}
                problems.append(f"reflection_probe: {exc}")

    plan = {
        "method": "gepa",
        "gepa_module": getattr(gepa, "__file__", None),
        "scenario": str(scenario.root),
        "state": str(args.state),
        "v0_dir": str(v0),
        "v0_hash": v0_hash,
        "output_dir": str(args.output_dir),
        "hours": float(args.hours),
        "token_cap": None,
        "request_cap": None,
        "parallel": int(args.parallel),
        "seed": int(args.seed),
        "trainset_size": len(tasks),
        "tasks": tasks,
        "valset": None,
        "reflection_minibatch_size": 3,
        "candidate_selection_strategy": "pareto",
        "frontier_type": "instance",
        "use_merge": False,
        "cache_evaluation": True,
        "reflection_model": resolved_model,
        "reflection_max_tokens": resolved_max_tokens,
        "max_consecutive_reflection_failures": int(
            getattr(args, "max_consecutive_reflection_failures", DEFAULT_MAX_CONSECUTIVE_REFLECTION_FAILURES)
        ),
        "expected_response_model": _none(args.expected_response_model),
        "reflection_probe": probe_info,
        "v0_baseline_runs": baseline,
        "problems": problems,
    }
    print(json.dumps(plan, indent=1))
    return 1 if problems else 0


def run(
    args: argparse.Namespace,
    *,
    reflection_lm: Callable[[str | list[dict[str, Any]]], str] | None = None,
    gateway: Any = None,
    clock: Callable[[], float] | None = None,
    extra_stop_callbacks: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Preload v0 12-task baseline, run ``gepa.optimize``, and export frozen winner."""
    from gepa.utils.stop_condition import SignalStopper
    from harness_builder import scenario as sc
    from harness_builder.state import exclusive, open_state

    from alw_ext.common_eval import (
        ALWEvalHarness,
        DeadlineGuard,
        ModelDriftError,
        NoCompleteCandidate,
        gateway_log_totals,
        open_gateway,
    )

    t_start = time.time()
    out = Path(args.output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    gepa_run_dir = out / "gepa_run"

    scenario = sc.load(args.scenario)
    state = open_state(args.state, scenario)
    if state.ledger.last("exam_started") is not None:
        raise SystemExit("an exam has been started in this state directory; refusing")

    tasks = list(scenario.practice)
    v0_dir = Path(args.v0_dir).resolve() if args.v0_dir else Path(scenario.initial_harness).resolve()
    expected_model = _none(args.expected_response_model)
    expected_prefix = _none(args.expected_hash_prefix)
    resolved_model = (
        args.model
        or scenario.models.get("developer")
        or scenario.models.get("solver")
        or DEFAULT_SOLVER_MODEL
    )
    resolved_max_tokens = _resolve_reflection_max_tokens(
        getattr(args, "reflection_max_tokens", None), scenario
    )

    deadline = DeadlineGuard(
        args.hours,
        state_file=out / "deadline.json",
        **({"clock": clock} if clock else {}),
    )
    log_path = state.root / "model-requests.jsonl"
    key_env = scenario.models.get("upstream_key_env", "SSAP_UPSTREAM_KEY")
    need_gateway = not args.no_gateway and (reflection_lm is None or bool(os.environ.get(key_env)))

    stop_reason = "completed"
    gepa_result = None
    drift_details: list[Any] = []
    reflection_error_msg: str | None = None
    max_consec = int(
        getattr(
            args,
            "max_consecutive_reflection_failures",
            DEFAULT_MAX_CONSECUTIVE_REFLECTION_FAILURES,
        )
    )
    skip_probe = bool(getattr(args, "skip_startup_probe", False))

    def _write_stop_file(tag: str) -> None:
        gepa_run_dir.mkdir(parents=True, exist_ok=True)
        (gepa_run_dir / "gepa.stop").write_text(f"{tag}\n", encoding="utf-8")

    sig_stopper = SignalStopper()
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(exclusive(state.root, "gepa development"))
            if gateway is None and need_gateway:
                gateway = stack.enter_context(open_gateway(state, log_path=log_path))

            custom_breaker_state = {"consecutive": 0, "broken": False, "last_error": None}
            active_lm: Callable[[str | list[dict[str, Any]]], str]
            if reflection_lm is not None:
                if isinstance(reflection_lm, GatewayReflectionLM):
                    active_lm = reflection_lm
                else:
                    def _wrapped_lm(prompt: str | list[dict[str, Any]]) -> str:
                        if custom_breaker_state["broken"]:
                            raise custom_breaker_state["last_error"] or RuntimeError(
                                "reflection circuit breaker is open"
                            )
                        try:
                            res = reflection_lm(prompt)
                            custom_breaker_state["consecutive"] = 0
                            return res
                        except Exception as exc:
                            custom_breaker_state["consecutive"] += 1
                            custom_breaker_state["last_error"] = exc
                            if max_consec > 0 and custom_breaker_state["consecutive"] >= max_consec:
                                custom_breaker_state["broken"] = True
                                _write_stop_file("reflection_broken")
                            raise

                    active_lm = _wrapped_lm
            else:
                if gateway is None:
                    raise ValueError("Gateway is required when reflection_lm is not injected")
                active_lm = GatewayReflectionLM(
                    gateway,
                    model=resolved_model,
                    pool=DEFAULT_REFLECTION_POOL,
                    owner=DEFAULT_REFLECTION_OWNER,
                    max_tokens=resolved_max_tokens,
                    max_consecutive_failures=max_consec,
                    expected_response_model=expected_model,
                    on_drift=lambda _err: _write_stop_file("model_drift"),
                    on_broken=lambda _err: _write_stop_file("reflection_broken"),
                )

            harness = ALWEvalHarness(
                state,
                out / "eval_cache",
                gateway=gateway,
                area=AREA,
                pool=DEFAULT_REFLECTION_POOL,
                tasks=tasks,
                parallel=args.parallel,
                deadline=deadline,
                expected_response_model=expected_model,
                lint_mode="claude_md_only",
            )
            harness.preload_v0_baseline(
                v0_dir,
                args.baseline_root,
                tasks,
                expected_hash_prefix=expected_prefix,
                name="v0",
            )
            v0_meta = harness.register_candidate(v0_dir, note="v0 seed", name="v0")

            if isinstance(active_lm, GatewayReflectionLM) and not skip_probe:
                try:
                    probe_out = active_lm.probe()
                    harness.log(f"[gepa] startup reflection probe OK ({len(probe_out)} chars)")
                except Exception as exc:
                    harness.log(f"[gepa] FAIL startup reflection probe: {exc}")
                    raise

            adapter = ALWGEPAAdapter(
                harness,
                v0_dir,
                scenario=scenario,
                run_dir=gepa_run_dir,
            )

            print(
                f"{_ts()} GEPA (ALW)  out={out}  tasks={len(tasks)}  "
                f"parallel={args.parallel}  hours={args.hours}  seed={args.seed}  "
                f"v0={v0_meta['hash'][:12]}",
                flush=True,
            )

            stoppers: list[Any] = [sig_stopper]
            if extra_stop_callbacks:
                stoppers.extend(extra_stop_callbacks)

            try:
                gepa_result = optimize_with_gepa(
                    adapter,
                    tasks,
                    active_lm,
                    gepa_run_dir=gepa_run_dir,
                    hours=args.hours,
                    seed=args.seed,
                    seed_claude_md=read_v0_claude_md(v0_dir),
                    reflection_minibatch_size=3,
                    extra_stop_callbacks=stoppers,
                )
                lm_drift = getattr(active_lm, "drift_error", None)
                lm_broken = bool(
                    getattr(active_lm, "reflection_broken", False) or custom_breaker_state["broken"]
                )
                if lm_drift is not None:
                    stop_reason = "model_drift"
                    drift_details = list(getattr(lm_drift, "details", []) or [])
                elif lm_broken:
                    stop_reason = "reflection_broken"
                    last_err = getattr(active_lm, "last_error", None) or custom_breaker_state["last_error"]
                    reflection_error_msg = str(last_err) if last_err is not None else "reflection_broken"
                    harness.log(
                        f"[gepa] stopped after {max_consec} consecutive reflection failures: "
                        f"{reflection_error_msg}"
                    )
                elif adapter.deadline_reached or deadline.expired():
                    stop_reason = "deadline"
                elif sig_stopper(None):  # type: ignore[arg-type]
                    stop_reason = "signal"
            except ModelDriftError as exc:
                stop_reason = "model_drift"
                drift_details = list(exc.details)
                harness.log(f"[gepa] stopped due to ModelDriftError: {exc}")

            if gateway is not None and hasattr(gateway, "wait_idle"):
                gateway.wait_idle(timeout=60)
    finally:
        sig_stopper.cleanup()

    totals = gateway_log_totals(log_path)
    extra: dict[str, Any] = {
        "method": "gepa",
        "stop_reason": stop_reason,
        "seed": int(args.seed),
        "reflection_max_tokens": resolved_max_tokens,
        "deadline_hours": float(args.hours),
        "deadline_start_unix": deadline.start_unix,
        "deadline_reached": adapter.deadline_reached,
        "cache_hit_evals": adapter.cache_hit_evals,
        "uncached_evals": adapter.uncached_evals,
        "lint_rejections": adapter.lint_rejections,
        "gepa_run_dir": str(gepa_run_dir),
        "gepa_num_candidates": getattr(gepa_result, "num_candidates", None),
        "gepa_best_idx": getattr(gepa_result, "best_idx", None),
        "gepa_best_val_score": getattr(gepa_result, "best_score", None),
        "gepa_total_metric_calls": getattr(gepa_result, "total_metric_calls", None),
        "reflection_gateway_totals": gateway_log_totals(log_path, DEFAULT_REFLECTION_OWNER),
        "solver_gateway_totals": gateway_log_totals(log_path, f"{AREA}/"),
    }
    if drift_details:
        extra["model_drift"] = drift_details
    if reflection_error_msg:
        extra["reflection_error"] = reflection_error_msg

    try:
        winner = harness.select_frozen_winner(
            out,
            gateway_totals=totals,
            wall_clock_seconds=round(deadline.elapsed(), 1),
            extra=extra,
        )
    except NoCompleteCandidate as exc:
        winner = {"error": str(exc)}

    summary = {
        **extra,
        "winner": {
            k: winner.get(k)
            for k in (
                "name",
                "version",
                "hash",
                "mean",
                "lvs_pass_count",
                "drc_pass_count",
                "shape_ok_count",
                "is_v0",
                "frozen_harness",
                "error",
            )
        },
        "gateway_totals": totals,
        "process_seconds": round(time.time() - t_start, 1),
    }
    (out / "gepa_run_summary.json").write_text(
        json.dumps(summary, indent=1, default=str), encoding="utf-8"
    )
    print(
        f"\n{_ts()} GEPA done: {stop_reason}; frozen "
        f"{summary['winner'].get('version')} ({str(summary['winner'].get('hash') or '')[:12]}) "
        f"mean={summary['winner'].get('mean')}",
        flush=True,
    )
    return summary


def run_gepa(
    *,
    scenario: str | Path,
    state: str | Path,
    baseline_root: str | Path,
    output_dir: str | Path,
    v0_dir: str | Path | None = None,
    hours: float = 48.0,
    parallel: int = 4,
    seed: int = 0,
    model: str | None = None,
    expected_response_model: str | None = DEFAULT_EXPECTED_RESPONSE_MODEL,
    expected_hash_prefix: str | None = V0_HASH_PREFIX,
    reflection_max_tokens: int | None = None,
    max_consecutive_reflection_failures: int = DEFAULT_MAX_CONSECUTIVE_REFLECTION_FAILURES,
    skip_startup_probe: bool = False,
    no_gateway: bool = False,
    reflection_lm: Callable[[str | list[dict[str, Any]]], str] | None = None,
    gateway: Any = None,
    clock: Callable[[], float] | None = None,
    extra_stop_callbacks: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Programmatic entry point equivalent to the ``run_gepa.py`` CLI."""
    ns = argparse.Namespace(
        scenario=str(scenario),
        state=str(state),
        v0_dir=str(v0_dir) if v0_dir is not None else None,
        baseline_root=str(baseline_root),
        output_dir=str(output_dir),
        hours=float(hours),
        parallel=int(parallel),
        seed=int(seed),
        model=model,
        expected_response_model=expected_response_model or "",
        expected_hash_prefix=expected_hash_prefix or "",
        reflection_max_tokens=(
            int(reflection_max_tokens) if reflection_max_tokens is not None else None
        ),
        max_consecutive_reflection_failures=int(max_consecutive_reflection_failures),
        skip_startup_probe=bool(skip_startup_probe),
        probe_reflection=False,
        no_gateway=bool(no_gateway),
        dry_run=False,
    )
    return run(
        ns,
        reflection_lm=reflection_lm,
        gateway=gateway,
        clock=clock,
        extra_stop_callbacks=extra_stop_callbacks,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    reflection_lm: Callable[[str | list[dict[str, Any]]], str] | None = None,
) -> int:
    from alw_ext.common_eval import ModelDriftError

    args = build_parser().parse_args(argv)
    if args.parallel < 1 or args.hours <= 0:
        print("--parallel must be >= 1 and --hours > 0", file=sys.stderr)
        return 2
    if args.dry_run:
        return dry_run(args)
    try:
        summary = run(args, reflection_lm=reflection_lm)
    except (ReflectionProbeError, ModelDriftError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 3
    if summary["stop_reason"] in ("model_drift", "reflection_broken"):
        return 3
    return 0 if not summary["winner"].get("error") else 1


if __name__ == "__main__":
    raise SystemExit(main())
