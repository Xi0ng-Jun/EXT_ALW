"""Shared, cached, deadline-guarded evaluation of candidate harnesses on ALW practice tasks.

Built on harness_builder 23123b4 (``feat/hb-alw``): every solver run goes through
``Runner.run`` (same run/score/invalid commands, limits and solver settings as the
side exam), with an optional ``Gateway`` that only routes and records model use. There is
NO token or request cap here; the only budget is wall clock (``DeadlineGuard``, 48 h).

Outcomes of one (candidate, task) evaluation:

- ``scored``       official score from ``score/verify/verifier/evaluation/metrics.json``
- ``no_score``     scoring failed / no number: counts as ``exam.failure_score`` (0)
- ``start_crash``  the run was judged ``invalid`` only because the candidate's own ``start``
                   crashed / exited before any model request (requests == 0): a valid 0.0,
                   never rerun (23123b4 ``invalid.py`` would otherwise mark it invalid)
- ``lint_failed``  static lint refused the candidate before any run: 0.0, no run
- ``invalid``      infrastructure-invalid after ``exam.invalid_reruns`` reruns: no score,
                   not cached as a hit (a later evaluation tries again)
- ``error``        the runner raised (e.g. RunRefused): no score, not cached as a hit
- ``model_drift``  unexpected upstream ``response_models``: not cached; raises after drain

Only the first four are "counted" (complete) and served from the persistent cache keyed
by ``(candidate_hash, task_id)``.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import DEFAULT_EXPECTED_RESPONSE_MODEL, V0_HASH_PREFIX
from .asi import METRICS_REL, asi_extractor_sha256, extract_asi, format_asi_markdown
from .lint_harness import lint_candidate_dir

DEFAULT_HOURS = 48.0
DEFAULT_PARALLEL = 4

SCORED, NO_SCORE, START_CRASH, LINT_FAILED = "scored", "no_score", "start_crash", "lint_failed"
INVALID, ERROR, MODEL_DRIFT = "invalid", "error", "model_drift"
COUNTED_OUTCOMES = frozenset({SCORED, NO_SCORE, START_CRASH, LINT_FAILED})

# Markers in the agent's stream that mean the model service was unreachable (infrastructure),
# even though the gateway saw no request.
INFRA_MARKERS = ("ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "ETIMEDOUT", "ECONNRESET",
                 "Connection error", "Unable to connect to API", "socket hang up",
                 "fetch failed", "getaddrinfo")


class DeadlineReached(Exception):
    """The wall-clock deadline passed before (some) runs could start.

    ``partial`` holds the records available (cached hits + runs that had started and were
    allowed to finish); ``pending`` the tasks that were never started.
    """

    def __init__(self, message: str, partial: dict | None = None,
                 pending: Sequence[str] = ()):
        super().__init__(message)
        self.partial = dict(partial or {})
        self.pending = list(pending)


class ModelDriftError(RuntimeError):
    """Upstream answered with a model other than ``expected_response_model``."""

    def __init__(self, message: str, details: list | None = None, partial: dict | None = None):
        super().__init__(message)
        self.details = list(details or [])
        self.partial = dict(partial or {})


class NoCompleteCandidate(ValueError):
    pass


def _now() -> float:
    return round(time.time(), 3)


def _read_json(p: Path):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return None


def _atomic_write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


class DeadlineGuard:
    """Wall-clock budget. ``state_file`` (optional) persists the start time so a resumed
    process keeps the original deadline instead of restarting the clock."""

    def __init__(self, hours: float = DEFAULT_HOURS, *, start_unix: float | None = None,
                 state_file: str | Path | None = None, clock: Callable[[], float] = time.time):
        if not (isinstance(hours, (int, float)) and math.isfinite(hours) and hours > 0):
            raise ValueError("hours must be a positive number")
        self.clock = clock
        self.deadline_seconds = float(hours) * 3600.0
        self.state_file = Path(state_file) if state_file else None
        saved = _read_json(self.state_file) if self.state_file else None
        if isinstance(saved, dict) and isinstance(saved.get("start_unix"), (int, float)):
            self.start_unix = float(saved["start_unix"])
        else:
            self.start_unix = float(start_unix if start_unix is not None else clock())
            if self.state_file:
                _atomic_write(self.state_file, json.dumps(
                    {"start_unix": self.start_unix, "hours": hours}, indent=1))

    @property
    def deadline_unix(self) -> float:
        return self.start_unix + self.deadline_seconds

    def elapsed(self) -> float:
        return self.clock() - self.start_unix

    def remaining(self) -> float:
        return max(0.0, self.deadline_seconds - self.elapsed())

    def expired(self) -> bool:
        return self.elapsed() >= self.deadline_seconds

    def check(self, partial: dict | None = None, pending: Sequence[str] = ()) -> None:
        """Raise DeadlineReached if the deadline has passed."""
        if self.expired():
            raise DeadlineReached(
                f"deadline of {self.deadline_seconds / 3600:.2f} h reached "
                f"(elapsed {self.elapsed() / 3600:.2f} h); no new runs are started",
                partial, pending)


# ----------------------------------------------------------------------------- records
@dataclass
class EvalRecord:
    task_id: str
    candidate_hash: str
    version: str
    score: float | None
    outcome: str
    asi_dict: dict = field(default_factory=dict)
    asi_markdown: str = ""
    run_dir: str | None = None
    metrics: dict = field(default_factory=dict)
    usage: dict = field(default_factory=dict)
    from_cache: bool = False
    source: str = "run"                  # run | v0_baseline | lint
    note: str = ""                       # e.g. the start-crash / invalid reason
    attempts: list = field(default_factory=list)
    created_unix: float = field(default_factory=_now)

    @property
    def counted(self) -> bool:
        return self.outcome in COUNTED_OUTCOMES and self.score is not None

    @property
    def effective_score(self) -> float:
        """Score for an optimizer: the score when counted, else 0.0."""
        return float(self.score) if self.counted else 0.0

    @property
    def scoring_inputs(self) -> dict:
        si = (self.metrics or {}).get("scoring_inputs")
        return si if isinstance(si, dict) else {}

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict) -> "EvalRecord":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


def lvs_pass(record: EvalRecord) -> bool:
    return record.scoring_inputs.get("lvs_pass") is True


def drc_pass(record: EvalRecord) -> bool:
    return record.scoring_inputs.get("drc_pass") is True


def shape_ok(record: EvalRecord) -> bool:
    return record.scoring_inputs.get("shape_ok") is True


def response_model_drift(usage: dict | None, expected: str | None) -> list[str]:
    """Unexpected upstream response models of one run ([] when fine or not checkable)."""
    if not expected or not usage or not usage.get("requests"):
        return []
    return sorted(m for m in (usage.get("response_models") or []) if m != expected)


def zero_request_candidate_crash(run_dir: str | Path, record: dict | None = None
                                 ) -> tuple[bool, str]:
    """Was a requests==0 run the candidate's own fault (its ``start`` crashed / exited /
    hung without any model request), rather than infrastructure? Returns (fault, reason)."""
    run_dir = Path(run_dir)
    usage = (record or {}).get("usage") or _read_json(run_dir / "usage.json") or {}
    meta = _read_json(run_dir / "out" / "meta.json") or {}
    if usage.get("requests"):
        return False, f"made {usage['requests']} model requests"
    if not meta.get("agent_started"):
        return False, "the agent never started (Harbor / task environment failure)"
    if meta.get("stopped_by_signal"):
        return False, f"run command stopped by signal {meta['stopped_by_signal']}"
    if usage.get("in_flight_at_close"):
        return False, "model requests still in flight at close (gateway/upstream hang)"
    agent = meta.get("agent") or {}
    from .asi import _agent_dir, _read_tail
    a = _agent_dir(run_dir / "out" / "harbor")
    tail = (_read_tail(a / "claude-code.txt", 256 * 1024) if a else None) or ""
    hits = [m for m in INFRA_MARKERS if m in tail]
    if hits:
        return False, f"model service unreachable from the container ({', '.join(hits)})"
    if agent.get("error"):
        return True, f"candidate start could not be executed: {agent['error']}"
    if agent.get("timed_out"):
        return True, "candidate start ran until the time limit without any model request"
    rc = agent.get("returncode")
    if rc not in (0, None):
        return True, f"candidate start exited with code {rc} before any model request"
    return True, "candidate start ended without making any model request"


# ----------------------------------------------------------------------------- cache
class EvalCache:
    """Persistent disk cache: ``<dir>/records/<hash>/<task>.json`` (counted records only),
    ``<dir>/attempts.jsonl`` (every record, including invalid/error/drift) and
    ``<dir>/registry.jsonl`` (candidates in registration order)."""

    def __init__(self, cache_dir: str | Path):
        self.dir = Path(cache_dir)
        (self.dir / "records").mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _path(self, candidate_hash: str, task_id: str) -> Path:
        return self.dir / "records" / candidate_hash / f"{task_id}.json"

    def get(self, candidate_hash: str, task_id: str) -> EvalRecord | None:
        d = _read_json(self._path(candidate_hash, task_id))
        if not isinstance(d, dict):
            return None
        rec = EvalRecord.from_json(d)
        if not rec.counted:
            return None
        rec.from_cache = True
        return rec

    def put(self, rec: EvalRecord) -> None:
        with self._lock:
            row = rec.to_json()
            row.pop("asi_markdown", None)
            row.pop("asi_dict", None)
            with open(self.dir / "attempts.jsonl", "a") as f:
                f.write(json.dumps(row) + "\n")
            if rec.counted:
                d = rec.to_json()
                d["from_cache"] = False
                _atomic_write(self._path(rec.candidate_hash, rec.task_id), json.dumps(d, indent=1))

    def records_for(self, candidate_hash: str) -> dict[str, EvalRecord]:
        out = {}
        folder = self.dir / "records" / candidate_hash
        if folder.is_dir():
            for p in sorted(folder.glob("*.json")):
                rec = self.get(candidate_hash, p.stem)
                if rec is not None:
                    out[rec.task_id] = rec
        return out

    def register(self, candidate_hash: str, version: str, harness_path: str | Path,
                 name: str | None = None, note: str = "") -> dict:
        """Record a candidate once; the first registration fixes its order."""
        with self._lock:
            for row in self.registry():
                if row["hash"] == candidate_hash:
                    return row
            reg = self.registry()
            row = {"seq": len(reg), "hash": candidate_hash, "version": version,
                   "name": name or version, "harness_path": str(harness_path), "note": note,
                   "registered_unix": _now()}
            with open(self.dir / "registry.jsonl", "a") as f:
                f.write(json.dumps(row) + "\n")
            return row

    def registry(self) -> list[dict]:
        p = self.dir / "registry.jsonl"
        if not p.is_file():
            return []
        rows = []
        for line in p.read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        return rows


# ----------------------------------------------------------------------------- v0 baseline
def discover_v0_baseline(baseline_root: str | Path, tasks: Iterable[str]) -> dict[str, dict]:
    """Locate one finished v0 baseline per task. Supported layouts (23123b4):

    1. per-task states: ``<root>/<task>/try/runs/r0001`` (also ``<root>/hb-alw-base/...``),
       the ``--base`` input of ``init_development.py`` / ``practice_materials.py``;
    2. a practice-materials pack (``manifest.json`` + ``<task>/metrics.json``), given as the
       pack itself, a materials folder holding ``NNNN-practice-baseline/`` (the developer's
       ``/materials``), or a state directory (``<state>/materials/NNNN-.../``).

    Returns ``{task: {"layout": "run"|"materials", "path": Path, "manifest": dict|None}}``.
    """
    root = Path(baseline_root)
    tasks = list(tasks)
    if (root / "hb-alw-base").is_dir() and not (root / tasks[0]).is_dir():
        root = root / "hb-alw-base"
    if all((root / t / "try" / "runs" / "r0001").is_dir() for t in tasks):
        return {t: {"layout": "run", "path": root / t / "try" / "runs" / "r0001", "manifest": None}
                for t in tasks}
    packs = [root] + sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name) \
        if root.is_dir() else []
    if (root / "materials").is_dir():
        packs += sorted((p for p in (root / "materials").iterdir() if p.is_dir()),
                        key=lambda p: p.name)
    for pack in packs:
        manifest = _read_json(pack / "manifest.json")
        if isinstance(manifest, dict) and all(
                t in manifest and (pack / t / "metrics.json").is_file() for t in tasks):
            return {t: {"layout": "materials", "path": pack / t, "manifest": manifest[t]}
                    for t in tasks}
    missing = [t for t in tasks if not (root / t / "try" / "runs" / "r0001").is_dir()]
    raise FileNotFoundError(
        f"no v0 baseline under {baseline_root}: neither <task>/try/runs/r0001 for all tasks "
        f"(missing {missing[:3]}...) nor a practice-materials pack with manifest.json")


# ----------------------------------------------------------------------------- harness
class ALWEvalHarness:
    """Cached, deadline-guarded evaluation of harness folders on ALW tasks.

    The caller owns the ``Gateway`` (``with Gateway.from_scenario(...) as gw``) and passes it
    in; the same object may issue proposer credentials. No pool caps are ever set.
    """

    def __init__(self, state, cache_dir: str | Path, *, gateway=None, area: str = "ext",
                 pool: str | None = None, tasks: Sequence[str] | None = None,
                 parallel: int = DEFAULT_PARALLEL, deadline: DeadlineGuard | None = None,
                 expected_response_model: str | None = DEFAULT_EXPECTED_RESPONSE_MODEL,
                 invalid_reruns: int | None = None, failure_score: float | None = None,
                 run_seconds: float | None = None, lint_mode: str | None = "full",
                 drift_action: str = "raise", log: Callable[[str], None] | None = None):
        from harness_builder.runs import Runner
        if parallel < 1:
            raise ValueError("parallel must be at least 1")
        if drift_action not in ("raise", "warn"):
            raise ValueError("drift_action must be 'raise' or 'warn'")
        self.state = state
        self.scenario = state.scenario
        self.tasks = tuple(tasks if tasks is not None else self.scenario.practice)
        self.cache = EvalCache(cache_dir)
        self.gateway = gateway
        self.parallel = int(parallel)
        self.deadline = deadline
        self.expected_response_model = expected_response_model
        exam = self.scenario.exam_settings
        self.invalid_reruns = exam["invalid_reruns"] if invalid_reruns is None else invalid_reruns
        self.failure_score = float(exam["failure_score"] if failure_score is None else failure_score)
        self.run_seconds = run_seconds
        self.lint_mode = lint_mode
        self.drift_action = drift_action
        self.runner = Runner(state, area, self.tasks, gateway=gateway, pool=pool or area)
        self.v0_hash: str | None = None
        self._log_path = Path(cache_dir) / "eval.log"
        self._print = log or (lambda s: print(s, flush=True))
        self._log_lock = threading.Lock()

    def log(self, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}"
        with self._log_lock:
            with open(self._log_path, "a") as f:
                f.write(line + "\n")
        self._print(line)

    def register_candidate(self, harness_dir: str | Path, note: str = "",
                           name: str | None = None) -> dict:
        """Store ``harness_dir`` in the state's repo (identical content -> same version) and
        register it in the cache; returns ``{"version", "hash", "name", "harness_path", ...}``."""
        meta = self.state.repo.save(harness_dir, note=note)
        path = self.state.repo.path(meta["version"])
        row = self.cache.register(meta["hash"], meta["version"], path, name=name, note=note)
        return {**meta, "name": row["name"], "harness_path": str(path), "seq": row["seq"]}

    def preload_v0_baseline(self, v0_dir: str | Path, baseline_root: str | Path,
                            tasks: Sequence[str] | None = None,
                            expected_hash_prefix: str | None = V0_HASH_PREFIX,
                            name: str = "v0") -> dict[str, EvalRecord]:
        """Fill the cache with the existing v0 practice runs (0 model cost)."""
        meta = self.register_candidate(v0_dir, note="v0 baseline (Claude Code as it is)", name=name)
        h = meta["hash"]
        if expected_hash_prefix and not h.startswith(expected_hash_prefix):
            raise ValueError(f"{v0_dir} has hash {h[:12]}, expected v0 {expected_hash_prefix}")
        self.v0_hash = h
        tasks = list(tasks if tasks is not None else self.tasks)
        out: dict[str, EvalRecord] = {}
        todo = [t for t in tasks if self.cache.get(h, t) is None]
        for t in tasks:
            if t not in todo:
                out[t] = self.cache.get(h, t)
        if not todo:
            return out
        for t, src in discover_v0_baseline(baseline_root, todo).items():
            path = Path(src["path"])
            rec_json = _read_json(path / "record.json") or {}
            recorded = rec_json.get("harness_hash") or (src["manifest"] or {}).get("harness_hash")
            if recorded != h:
                raise ValueError(f"{t}: baseline {path} ran harness {str(recorded)[:12]}, "
                                 f"not v0 {h[:12]}")
            if rec_json.get("task") not in (None, t):
                raise ValueError(f"{t}: baseline {path} is for task {rec_json.get('task')}")
            mpath = path / (METRICS_REL if src["layout"] == "run" else "metrics.json")
            metrics = _read_json(mpath) or {}
            score = metrics.get("score")
            if (isinstance(score, bool) or not isinstance(score, (int, float))
                    or not math.isfinite(score)):
                raise ValueError(f"{t}: baseline {mpath} has no official score")
            verdict = (rec_json.get("invalid") or {}).get("verdict")
            note = "" if verdict in (None, "valid", "no_condition") else \
                f"baseline invalid verdict {verdict!r} (kept as recorded score)"
            asi = extract_asi(path)
            asi.update(outcome=SCORED, note=note or "v0 baseline run")
            rec = EvalRecord(task_id=t, candidate_hash=h, version=meta["version"],
                             score=float(score), outcome=SCORED, asi_dict=asi,
                             asi_markdown=format_asi_markdown(t, asi), run_dir=str(path),
                             metrics=metrics, usage=_read_json(path / "usage.json") or {},
                             source="v0_baseline", note=note,
                             attempts=[{"run_dir": str(path), "outcome": SCORED}])
            self.cache.put(rec)
            out[t] = rec
            self.log(f"[preload] v0 {t} {path} score={score}" + (f" ({note})" if note else ""))
        return out

    # ------------------------------------------------------------------ evaluation
    def _classify(self, record: dict, run_dir: Path) -> tuple[str, float | None, str]:
        inv = record.get("invalid") or {}
        if inv.get("verdict") == "invalid":
            fault, why = zero_request_candidate_crash(run_dir, record)
            if fault:
                return START_CRASH, 0.0, why
            return INVALID, None, str(inv.get("reason") or why)
        sr = record.get("score_result") or {}
        if sr.get("exit_code") == 0 and not sr.get("timed_out"):
            score = self.scenario.score_value(run_dir / "score")
            if score is not None:
                return SCORED, score, ""
            return NO_SCORE, self.failure_score, "score command left no number"
        return NO_SCORE, self.failure_score, f"score command failed: {sr}"

    def _make_record(self, task: str, meta: dict, run_dir: Path | None, outcome: str,
                     score: float | None, note: str, usage: dict, attempts: list,
                     source: str = "run") -> EvalRecord:
        asi = extract_asi(run_dir) if run_dir is not None else {}
        asi.update(outcome=outcome, note=note)
        if score is not None:
            asi["score"] = score
        metrics = (_read_json(run_dir / METRICS_REL) if run_dir is not None else None) or {}
        return EvalRecord(task_id=task, candidate_hash=meta["hash"], version=meta["version"],
                          score=score, outcome=outcome, asi_dict=asi,
                          asi_markdown=format_asi_markdown(task, asi),
                          run_dir=str(run_dir) if run_dir is not None else None,
                          metrics=metrics, usage=usage or {}, source=source, note=note,
                          attempts=attempts)

    def _run_task(self, task: str, meta: dict, may_start: Callable[[bool], bool],
                  drift: list) -> EvalRecord | None:
        """Run one task (with infra-invalid reruns). None if it was never started."""
        attempts: list = []
        rec: EvalRecord | None = None
        while True:
            if not may_start(bool(attempts)):
                if not attempts:
                    return None
                break  # deadline passed before a rerun: keep the invalid record
            try:
                r = self.runner.run(task, meta["version"], seconds=self.run_seconds)
            except Exception as e:  # noqa: BLE001 - one broken task must not stop the others
                self.log(f"[eval] {meta['version']} {task} runner error: {e!r}")
                rec = self._make_record(task, meta, None, ERROR, None, repr(e), {},
                                        attempts + [{"error": repr(e)}])
                break
            run_dir = self.runner.run_dir(r["run"])
            usage = r.get("usage") or {}
            unexpected = response_model_drift(usage, self.expected_response_model)
            if unexpected:
                detail = {"task": task, "version": meta["version"], "run_dir": str(run_dir),
                          "response_models": usage.get("response_models"),
                          "expected": self.expected_response_model}
                drift.append(detail)
                self.log(f"[ALERT] model drift {detail}")
                attempts.append({"run_dir": str(run_dir), "outcome": MODEL_DRIFT})
                rec = self._make_record(task, meta, run_dir, MODEL_DRIFT, None,
                                        f"unexpected response models {unexpected}", usage, attempts)
                break
            if usage.get("requests") and not usage.get("response_models") \
                    and self.expected_response_model:
                self.log(f"[warn] {task} {run_dir}: gateway recorded no response model")
            outcome, score, note = self._classify(r, run_dir)
            attempts.append({"run_dir": str(run_dir), "run": r["run"], "outcome": outcome,
                             "verdict": (r.get("invalid") or {}).get("verdict"), "note": note})
            self.log(f"[eval] {meta['version']} {task} {run_dir} -> {outcome} "
                     f"score={score} {note}".rstrip())
            rec = self._make_record(task, meta, run_dir, outcome, score, note, usage, attempts)
            if outcome != INVALID or len(attempts) > self.invalid_reruns:
                break
        return rec

    def evaluate_batch(self, harness_dir: str | Path, tasks: Sequence[str] | None = None,
                       note: str = "", *, name: str | None = None,
                       abort_if: Callable[[dict], bool] | None = None) -> dict[str, EvalRecord]:
        """Evaluate a harness folder on ``tasks`` (default: all practice tasks).

        Cached (hash, task) hits return at once. Uncached tasks run ``parallel`` at a time;
        before each run starts, the deadline (and ``abort_if(records_so_far)``) is checked:
        nothing new starts after it, runs under way finish and are scored. Raises
        ``DeadlineReached`` (with ``.partial``/``.pending``) if any task could not start
        for the deadline, ``ModelDriftError`` after the drain if a drift was seen (with
        ``drift_action='raise'``). With ``abort_if`` firing, returns the partial dict.
        """
        meta = self.register_candidate(harness_dir, note=note, name=name)
        tasks = list(tasks if tasks is not None else self.tasks)
        unknown = [t for t in tasks if t not in self.tasks]
        if unknown:
            raise ValueError(f"tasks not in this harness's task set: {unknown}")
        results: dict[str, EvalRecord] = {}
        for t in tasks:
            hit = self.cache.get(meta["hash"], t)
            if hit is not None:
                results[t] = hit
        todo = [t for t in tasks if t not in results]
        self.log(f"[batch] {meta['name']} {meta['version']} {meta['hash'][:12]} "
                 f"{meta['harness_path']}: {len(results)} cached, {len(todo)} to run")
        if not todo:
            return results
        if self.lint_mode:
            lint = lint_candidate_dir(Path(meta["harness_path"]), self.lint_mode)
            if not lint.ok:
                why = lint.summary()
                self.log(f"[lint] {meta['version']} refused: {why}")
                for t in todo:
                    rec = self._make_record(t, meta, None, LINT_FAILED, 0.0, why, {}, [],
                                            source="lint")
                    self.cache.put(rec)
                    results[t] = rec
                return results
        if self.deadline is not None:
            self.deadline.check(results, todo)
        return self._launch(meta, todo, results, abort_if)

    def _launch(self, meta: dict, todo: list[str], results: dict[str, EvalRecord],
                abort_if: Callable[[dict], bool] | None) -> dict[str, EvalRecord]:
        lock = threading.Lock()
        flags = {"deadline": False, "abort": False}
        drift: list = []
        skipped: list[str] = []

        def may_start(rerun: bool) -> bool:
            with lock:
                if drift and self.drift_action == "raise":
                    return False
                if flags["abort"] and not rerun:
                    return False
                if self.deadline is not None and self.deadline.expired():
                    flags["deadline"] = True
                    return False
                return True

        def one(task: str) -> None:
            rec = self._run_task(task, meta, may_start, drift)
            with lock:
                if rec is None:
                    skipped.append(task)
                    return
                self.cache.put(rec)  # counted -> cache hit; all -> attempts.jsonl
                results[task] = rec
                if abort_if is not None and not flags["abort"]:
                    try:
                        flags["abort"] = bool(abort_if(dict(results)))
                    except Exception as e:  # noqa: BLE001
                        self.log(f"[batch] abort_if raised {e!r}; ignored")

        with ThreadPoolExecutor(max_workers=self.parallel) as pool:
            futures = [pool.submit(one, t) for t in todo]
            for f in futures:
                f.result()
        if drift and self.drift_action == "raise":
            alert = self.cache.dir / "ALERT_model_drift.json"
            _atomic_write(alert, json.dumps({"time_unix": _now(), "details": drift}, indent=1))
            raise ModelDriftError(f"unexpected upstream response models; see {alert}",
                                  drift, results)
        if skipped:
            skipped = [t for t in todo if t in skipped]
            if flags["deadline"]:
                raise DeadlineReached(
                    f"deadline reached during {meta['version']}: {len(skipped)} tasks not "
                    f"started ({', '.join(skipped)})", results, skipped)
            self.log(f"[batch] {meta['version']} aborted by abort_if; not started: {skipped}")
        return results

    # ------------------------------------------------------------------ queries
    def records_for(self, harness_or_hash: str | Path) -> dict[str, EvalRecord]:
        h = str(harness_or_hash)
        if len(h) != 64 or os.sep in h:
            from harness_builder.harness_repo import tree_hash
            h = tree_hash(Path(harness_or_hash))
        return self.cache.records_for(h)

    def is_complete(self, candidate_hash: str, tasks: Sequence[str] | None = None) -> bool:
        recs = self.cache.records_for(candidate_hash)
        return all(t in recs for t in (tasks if tasks is not None else self.tasks))

    def select_frozen_winner(self, output_dir: str | Path, **kw) -> dict:
        kw.setdefault("v0_hash", self.v0_hash)
        return select_frozen_winner(self.cache, self.tasks, output_dir, **kw)


# ----------------------------------------------------------------------------- gateway
def open_gateway(state, log_path: str | Path | None = None):
    """``Gateway.from_scenario`` with the request log in the state directory (use as
    ``with open_gateway(state) as gw:``). No pool caps are set anywhere in alw_ext."""
    from harness_builder.gateway import Gateway
    return Gateway.from_scenario(state.scenario,
                                 log_path=log_path or Path(state.root) / "model-requests.jsonl")


def gateway_log_totals(log_path: str | Path, owner_prefix: str | None = None) -> dict:
    """Sum a 23123b4 gateway request log (``model-requests.jsonl``), overall and per pool."""
    keys = ("requests", "input_tokens", "output_tokens", "cache_read_tokens",
            "cache_write_tokens", "upstream_errors")
    total = {k: 0 for k in keys}
    pools: dict[str, dict] = {}
    p = Path(log_path)
    if p.is_file():
        for line in p.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if owner_prefix and not str(e.get("owner") or "").startswith(owner_prefix):
                continue
            pool = pools.setdefault(str(e.get("pool")), {k: 0 for k in keys})
            for k in keys:
                v = e.get(k) or 0
                total[k] += v
                pool[k] += v
    for d in [total, *pools.values()]:
        d["total_tokens"] = sum(d[k] for k in keys[1:5])
    return {**total, "pools": pools}


# ----------------------------------------------------------------------------- freeze
def _make_writable(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root):
        os.chmod(dirpath, 0o755)
        for n in filenames:
            p = os.path.join(dirpath, n)
            if not os.path.islink(p):
                os.chmod(p, os.lstat(p).st_mode | 0o600)


def select_frozen_winner(cache: EvalCache, tasks: Sequence[str], output_dir: str | Path, *,
                         candidates: Sequence | None = None, v0_hash: str | None = None,
                         gateway_totals: dict | None = None,
                         gateway_log: str | Path | None = None,
                         wall_clock_seconds: float | None = None,
                         extra: dict | None = None) -> dict:
    """Freeze the best candidate with counted records on ALL ``tasks`` (12/12).

    Order: highest mean score, then more LVS passes, more DRC passes, more shape_ok, then
    earlier registration. ``candidates`` (optional) is an ordered list of ``(name, folder)``
    pairs or registry-style dicts (``hash``, ``harness_path``, ``name``); default: the cache
    registry in registration order (v0 included). Copies the winner to
    ``<output_dir>/frozen_harness/`` and writes ``<output_dir>/frozen_winner.json``.
    """
    from harness_builder.harness_repo import remove_tree, tree_hash
    tasks = list(tasks)
    rows = []
    if candidates is None:
        rows = [dict(r) for r in cache.registry()]
    else:
        reg = {r["hash"]: r for r in cache.registry()}
        for c in candidates:
            if isinstance(c, dict):
                r = dict(c)
                if "hash" not in r:
                    r["hash"] = tree_hash(Path(r["harness_path"]))
            else:
                name, folder = c
                r = {"name": name, "harness_path": str(folder), "hash": tree_hash(Path(folder))}
            r.setdefault("version", reg.get(r["hash"], {}).get("version"))
            r.setdefault("harness_path", reg.get(r["hash"], {}).get("harness_path"))
            rows.append(r)
    ranked, incomplete, seen = [], [], set()
    for order, r in enumerate(rows):
        if r["hash"] in seen:
            continue
        seen.add(r["hash"])
        recs = cache.records_for(r["hash"])
        missing = [t for t in tasks if t not in recs]
        if missing:
            incomplete.append({"name": r.get("name"), "hash": r["hash"],
                               "version": r.get("version"), "have": len(tasks) - len(missing)})
            continue
        sel = [recs[t] for t in tasks]
        entry = {"order": order, "name": r.get("name"), "hash": r["hash"],
                 "version": r.get("version") or sel[0].version,
                 "harness_path": r.get("harness_path"),
                 "mean": statistics.fmean(float(x.score) for x in sel),
                 "lvs_pass_count": sum(lvs_pass(x) for x in sel),
                 "drc_pass_count": sum(drc_pass(x) for x in sel),
                 "shape_ok_count": sum(shape_ok(x) for x in sel), "records": sel}
        ranked.append(entry)
    if not ranked:
        raise NoCompleteCandidate(f"no candidate has counted results on all {len(tasks)} tasks")
    ranked.sort(key=lambda e: (-e["mean"], -e["lvs_pass_count"], -e["drc_pass_count"],
                               -e["shape_ok_count"], e["order"]))
    win = ranked[0]
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    frozen = out / "frozen_harness"
    if frozen.exists():
        remove_tree(frozen)
    src = Path(win["harness_path"])
    shutil.copytree(src, frozen, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    _make_writable(frozen)
    if tree_hash(frozen) != win["hash"]:
        raise RuntimeError(f"frozen copy of {src} does not match hash {win['hash']}")
    if gateway_totals is None and gateway_log is not None:
        gateway_totals = gateway_log_totals(gateway_log)
    per_task = {x.task_id: {"score": x.score, "outcome": x.outcome, "lvs_pass": lvs_pass(x),
                            "drc_pass": drc_pass(x), "shape_ok": shape_ok(x),
                            "run_dir": x.run_dir, "source": x.source} for x in win["records"]}
    summary = {k: v for k, v in win.items() if k not in ("records", "order")}
    result = {**summary, "registration_order": win["order"],
              "is_v0": bool(v0_hash) and win["hash"] == v0_hash, "n_tasks": len(tasks),
              "tasks": tasks, "per_task": per_task, "frozen_harness": str(frozen),
              "gateway_totals": gateway_totals,
              "gateway_total_tokens": (gateway_totals or {}).get("total_tokens"),
              "gateway_total_requests": (gateway_totals or {}).get("requests"),
              "wall_clock_seconds": wall_clock_seconds,
              "asi_extractor_sha256": asi_extractor_sha256(), "selected_unix": _now(),
              "ranking": [{k: e[k] for k in ("name", "version", "hash", "mean",
                                              "lvs_pass_count", "drc_pass_count",
                                              "shape_ok_count", "order")} for e in ranked],
              "incomplete_candidates": incomplete, **(extra or {})}
    _atomic_write(out / "frozen_winner.json", json.dumps(result, indent=1))
    return result
