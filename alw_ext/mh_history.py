"""Meta-Harness ``/history`` filesystem for ALW (full raw history, no trace compression).

Layout (mounted read-only at ``/history`` inside the proposer container)::

    history/
      evolution_summary.jsonl     one row per iteration/candidate (meta_harness.py:396-429)
      frontier_val.json           per-task best + "_best" (meta_harness.py:373-394)
      candidates/
        cand_000_v0/              the starting harness + its 12 baseline practice runs
          harness/  scores.json  proposal.json  lint.json  runs/<task>/...
        cand_<NNN>_<slug>/        one per iteration (harness/, proposal.json, lint.json,
                                  scores.json, runs/<task>/ full public run artifacts)

Run artifacts are copied from the harness_builder run directory (``runs/rNNNN``:
``out/`` + ``score/``) or from a prepared practice-materials folder (the layout written by
``scenarios/alw/practice_materials.py``). Only public files are copied: the official
verifier tree is never walked (it may hold the hidden testbench); only the public outcome
files that ``scenarios/alw/score.py`` projects are taken. ``tests/`` never appears.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

SUMMARY_NAME = "evolution_summary.jsonl"
FRONTIER_NAME = "frontier_val.json"
CANDIDATES_NAME = "candidates"
V0_NAME = "v0"

# scenarios/alw/score.py PUBLIC (23123b4): the only verifier outputs a developer may see.
PUBLIC_VERIFY = ("summary.json", "verifier/evaluation/metrics.json",
                 "verifier/evaluation/drc/result.json", "verifier/evaluation/lvs/result.json",
                 "verifier/evaluation/area/result.json")
METRICS_REL = "score/verify/verifier/evaluation/metrics.json"
# Single files of a prepared practice-materials folder (practice_materials.build_materials).
PREPARED_FILES = ("record.json", "metrics.json", "trajectory.json", "meta.json", "usage.json",
                  "run.json", "fixed.json", "claude-code.txt")
# Never copied out of solver-side trees (cf. practice_materials._Copy.tree).
OMIT_NAMES = {"tests", "verifier", "__pycache__", "node_modules", "credentials",
              "credentials.json", "id_rsa", "id_ed25519"}
OMIT_SUFFIXES = (".key", ".pem", ".p12")
DOTFILE_OK_SUFFIXES = (".log", ".txt", ".md", ".json")
MAX_FILE_BYTES = 64 * 1024 ** 2
MAX_DEPTH = 40


# --------------------------------------------------------------------------- helpers
def slugify(name: str, max_len: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")
    return s[:max_len].strip("_") or "candidate"


def candidate_dirname(iteration: int, name: str) -> str:
    return f"cand_{int(iteration):03d}_{slugify(name)}"


def _get(rec: Any, key: str, default: Any = None) -> Any:
    if rec is None:
        return default
    if isinstance(rec, Mapping):
        return rec.get(key, default)
    return getattr(rec, key, default)


def record_score(rec: Any) -> float | None:
    """The counted score of a record (None for invalid/error/drift or a missing record)."""
    if rec is None or _get(rec, "counted", True) is False:
        return None
    v = _get(rec, "score")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def _scoring_inputs(rec: Any) -> dict:
    m = _get(rec, "metrics") or {}
    si = m.get("scoring_inputs") if isinstance(m, Mapping) else None
    return si if isinstance(si, Mapping) else {}


def lvs_pass(rec: Any) -> bool:
    """Same reading as ``common_eval.lvs_pass`` (works on EvalRecord or a plain dict)."""
    return _scoring_inputs(rec).get("lvs_pass") is True


def drc_pass(rec: Any) -> bool:
    return _scoring_inputs(rec).get("drc_pass") is True


def shape_ok(rec: Any) -> bool:
    return _scoring_inputs(rec).get("shape_ok") is True


def _usage_num(usage: Any, key: str) -> int:
    v = usage.get(key) if isinstance(usage, Mapping) else None
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def summarize_records(records: Mapping[str, Any], tasks: Sequence[str]) -> dict:
    """Per-task scores, 12-task mean, LVS/DRC counts and rollout metrics of one candidate.

    A task counts as completed when its record carries a finite score. ``avg_score`` is the
    mean over ``tasks`` when all are completed, else the mean over completed tasks
    (``complete`` is False and such a candidate never enters ``_best`` nor the freeze).
    """
    per_task: dict[str, float | None] = {}
    rollout: dict[str, Any] = {"requests": 0, "input_tokens": 0, "output_tokens": 0,
                               "cache_read_tokens": 0, "cache_write_tokens": 0,
                               "total_tokens": 0, "new_runs": 0, "cached_runs": 0,
                               "per_task": {}}
    lvs = drc = shp = 0
    for t in tasks:
        rec = records.get(t)
        s = record_score(rec)
        per_task[t] = None if s is None else round(s, 6)
        if rec is None:
            continue
        usage = _get(rec, "usage") or {}
        for k in ("requests", "input_tokens", "output_tokens", "cache_read_tokens",
                  "cache_write_tokens", "total_tokens"):
            rollout[k] += _usage_num(usage, k)
        cached = bool(_get(rec, "from_cache"))
        rollout["cached_runs" if cached else "new_runs"] += 1
        rollout["per_task"][t] = {"outcome": _get(rec, "outcome"),
                                  "requests": _usage_num(usage, "requests"),
                                  "total_tokens": _usage_num(usage, "total_tokens"),
                                  "seconds": usage.get("seconds") if isinstance(usage, Mapping)
                                  else None, "from_cache": cached}
        lvs += lvs_pass(rec)
        drc += drc_pass(rec)
        shp += shape_ok(rec)
    done = [v for v in per_task.values() if v is not None]
    complete = len(done) == len(tasks) and len(tasks) > 0
    avg = (sum(done) / len(done)) if done else 0.0
    return {"per_task": per_task, "avg_score": round(avg, 6), "complete": complete,
            "n_tasks_completed": len(done), "n_tasks": len(tasks),
            "lvs_pass_count": lvs, "drc_pass_count": drc, "shape_ok_count": shp,
            "rollout_metrics": rollout}


# --------------------------------------------------------------------------- run export
class _Exporter:
    def __init__(self) -> None:
        self.copied: list[str] = []
        self.omitted: list[str] = []

    def file(self, src: Path, dst: Path, rel: str) -> None:
        try:
            st = src.lstat()
        except OSError:
            return
        if not stat.S_ISREG(st.st_mode):
            self.omitted.append(rel)
            return
        if st.st_size > MAX_FILE_BYTES:
            self.omitted.append(f"{rel} (>{MAX_FILE_BYTES} bytes)")
            return
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src, dst)
        except OSError:
            self.omitted.append(f"{rel} (unreadable)")
            return
        os.chmod(dst, stat.S_IMODE(os.lstat(dst).st_mode) | 0o644)
        self.copied.append(rel)

    def tree(self, src: Path, dst: Path, rel: str, depth: int = 0) -> None:
        """Copy a solver-side tree; never follow links, skip hidden/sensitive entries."""
        if depth > MAX_DEPTH or not src.is_dir() or src.is_symlink():
            return
        dst.mkdir(parents=True, exist_ok=True)
        try:
            entries = sorted(os.scandir(src), key=lambda d: d.name)
        except OSError:
            self.omitted.append(f"{rel} (unreadable)")
            return
        for e in entries:
            low, r = e.name.lower(), f"{rel}/{e.name}"
            hidden = low.startswith(".")
            if (e.is_symlink() or low in OMIT_NAMES or low.endswith(OMIT_SUFFIXES)
                    or (hidden and (e.is_dir(follow_symlinks=False)
                                    or not low.endswith(DOTFILE_OK_SUFFIXES)))):
                self.omitted.append(r)
            elif e.is_dir(follow_symlinks=False):
                self.tree(Path(e.path), dst / e.name, r, depth + 1)
            else:
                self.file(Path(e.path), dst / e.name, r)


def _agent_dir(out: Path) -> Path | None:
    """The single Harbor trial's agent folder (fixed depth: harbor/<job>/<trial>/agent)."""
    found = []
    harbor = out / "harbor"
    if not harbor.is_dir():
        return None
    for job in sorted(harbor.iterdir()):
        if job.is_dir() and not job.is_symlink():
            for trial in sorted(job.iterdir()):
                a = trial / "agent"
                if trial.is_dir() and not trial.is_symlink() and a.is_dir():
                    found.append(a)
    return found[0] if found else None


def export_run_artifacts(run_dir: str | Path, dst: str | Path,
                         asi_markdown: str | None = None) -> dict:
    """Copy the public artifacts of one practice run into ``dst`` (``runs/<task>/``).

    Supports the harness_builder run layout (``out/``, ``score/``, ``record.json``) and the
    prepared practice-materials layout (``metrics.json``, ``workspace/``, ...). Returns a
    manifest (also written as ``dst/export.json``).
    """
    src, dst = Path(run_dir), Path(dst)
    dst.mkdir(parents=True, exist_ok=True)
    ex = _Exporter()
    layout = "missing"
    if (src / "out").is_dir() or (src / "score").is_dir():
        layout = "hb_run"
        for name in ("record.json", "usage.json"):
            ex.file(src / name, dst / name, name)
        ex.file(src / METRICS_REL, dst / "metrics.json", "metrics.json")
        for rel in PUBLIC_VERIFY:
            ex.file(src / "score" / "verify" / rel, dst / "verify" / rel, f"verify/{rel}")
        out = src / "out"
        ex.file(out / "meta.json", dst / "meta.json", "meta.json")
        ex.file(out / "hb" / "fixed.json", dst / "fixed.json", "fixed.json")
        agent = _agent_dir(out)
        if agent is not None:
            for name in ("claude-code.txt", "trajectory.json"):
                ex.file(agent / name, dst / name, name)
            ex.file(agent / "hb" / "run.json", dst / "run.json", "run.json")
            ex.tree(agent / "hb" / "workspace", dst / "workspace", "workspace")
        ex.tree(out / "submission", dst / "submission", "submission")
    elif src.is_dir():
        layout = "prepared"
        for name in PREPARED_FILES:
            ex.file(src / name, dst / name, name)
        for rel in PUBLIC_VERIFY:
            ex.file(src / "verify" / rel, dst / "verify" / rel, f"verify/{rel}")
        ex.tree(src / "workspace", dst / "workspace", "workspace")
        ex.tree(src / "submission", dst / "submission", "submission")
    if asi_markdown:
        (dst / "asi.md").write_text(asi_markdown)
        ex.copied.append("asi.md")
    manifest = {"source": str(src), "layout": layout, "n_copied": len(ex.copied),
                "omitted": ex.omitted[:2000],
                "has_metrics": (dst / "metrics.json").is_file(),
                "has_submission_gds": (dst / "submission" / "layout.gds").is_file()}
    (dst / "export.json").write_text(json.dumps(manifest, indent=1))
    return manifest


def copy_harness(src: str | Path, dst: str | Path) -> None:
    """Copy a harness folder byte-for-byte (symlinks kept as links, modes kept)."""
    src, dst = Path(src), Path(dst)
    if dst.exists():
        _rmtree(dst)
    shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    for dirpath, _, filenames in os.walk(dst):  # history copies stay readable by the proposer
        os.chmod(dirpath, 0o755)
        for f in filenames:
            p = os.path.join(dirpath, f)
            if not os.path.islink(p):
                os.chmod(p, stat.S_IMODE(os.lstat(p).st_mode) | 0o644)


def _rmtree(path: Path) -> None:
    for dirpath, _, _ in os.walk(path):
        try:
            os.chmod(dirpath, 0o700)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


def _write_json(path: Path, obj: Any) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str) + "\n")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- the store
class HistoryStore:
    """The ``history/`` directory: summary, frontier and one folder per candidate."""

    def __init__(self, root: str | Path, tasks: Sequence[str]):
        self.root = Path(root)
        self.tasks = tuple(tasks)
        self.summary_path = self.root / SUMMARY_NAME
        self.frontier_path = self.root / FRONTIER_NAME
        self.candidates_dir = self.root / CANDIDATES_NAME
        self.candidates_dir.mkdir(parents=True, exist_ok=True)
        self.summary_path.touch(exist_ok=True)

    # -- reading -------------------------------------------------------------------
    def rows(self) -> list[dict]:
        out = []
        for line in self.summary_path.read_text().splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
        return out

    def next_iteration(self) -> int:
        """1 + the highest iteration recorded (count_iterations() + 1, for resume)."""
        return max((int(r.get("iteration", 0)) for r in self.rows()), default=0) + 1

    def frontier(self) -> dict:
        try:
            return json.loads(self.frontier_path.read_text())
        except (OSError, ValueError):
            return {}

    def best(self) -> tuple[str | None, float]:
        b = self.frontier().get("_best") or {}
        return b.get("candidate"), float(b.get("avg_score", 0.0) or 0.0)

    def candidate_dir(self, iteration: int, name: str) -> Path:
        return self.candidates_dir / candidate_dirname(iteration, name)

    def has_v0(self) -> bool:
        return (self.candidates_dir / candidate_dirname(0, V0_NAME) / "scores.json").is_file()

    # -- writing -------------------------------------------------------------------
    def update_frontier(self, name: str, summary: Mapping[str, Any]) -> dict:
        """Per-task best (strictly better replaces) and ``_best`` over complete candidates."""
        fr = self.frontier()
        for task, s in (summary.get("per_task") or {}).items():
            if s is None:
                continue
            if s > float((fr.get(task) or {}).get("score", -1)):
                fr[task] = {"candidate": name, "score": s}
        if summary.get("complete"):
            avg = float(summary.get("avg_score", 0.0))
            if avg > float((fr.get("_best") or {}).get("avg_score", -1)):
                fr["_best"] = {"candidate": name, "avg_score": avg,
                               "lvs_pass_count": summary.get("lvs_pass_count"),
                               "drc_pass_count": summary.get("drc_pass_count")}
        _write_json(self.frontier_path, fr)
        return fr

    def append_summary(self, row: Mapping[str, Any]) -> None:
        with open(self.summary_path, "a") as f:
            f.write(json.dumps(row, default=str) + "\n")

    def _write_runs(self, cdir: Path, records: Mapping[str, Any]) -> dict:
        exports = {}
        for t in self.tasks:
            rec = records.get(t)
            rd = _get(rec, "run_dir")
            if rec is None or not rd:
                continue
            exports[t] = export_run_artifacts(rd, cdir / "runs" / t,
                                              asi_markdown=_get(rec, "asi_markdown"))
        return exports

    def _scores_json(self, name: str, records: Mapping[str, Any], summary: dict,
                     hash_: str | None, version: str | None) -> dict:
        tasks = {}
        for t in self.tasks:
            rec = records.get(t)
            tasks[t] = None if rec is None else {
                "score": record_score(rec), "outcome": _get(rec, "outcome"),
                "from_cache": bool(_get(rec, "from_cache")), "lvs_pass": lvs_pass(rec),
                "drc_pass": drc_pass(rec), "shape_ok": shape_ok(rec),
                "note": _get(rec, "note"), "version": _get(rec, "version"),
                "source_run": str(_get(rec, "run_dir") or ""),
                "artifacts": f"runs/{t}" if _get(rec, "run_dir") else None}
        return {"candidate": name, "hash": hash_, "version": version,
                "avg_score": summary["avg_score"], "complete": summary["complete"],
                "n_tasks_completed": summary["n_tasks_completed"],
                "lvs_pass_count": summary["lvs_pass_count"],
                "drc_pass_count": summary["drc_pass_count"],
                "shape_ok_count": summary["shape_ok_count"], "tasks": tasks}

    def record_candidate(self, iteration: int, name: str, *,
                         harness_dir: str | Path | None = None,
                         proposal: Mapping[str, Any] | None = None,
                         lint: Mapping[str, Any] | None = None,
                         records: Mapping[str, Any] | None = None,
                         outcome: str | None = None,
                         timing_s: Mapping[str, Any] | None = None,
                         hash_: str | None = None, version: str | None = None,
                         extra: Mapping[str, Any] | None = None) -> dict:
        """Write ``candidates/cand_<NNN>_<slug>/`` and append one evolution_summary row.

        ``records`` None means the candidate was not evaluated (no READY, lint failure,
        proposer failure): it is logged at zero solver cost with the given ``outcome``.
        """
        cdir = self.candidate_dir(iteration, name)
        if cdir.exists():  # a crashed earlier attempt at this iteration
            _rmtree(cdir)
        cdir.mkdir(parents=True)
        if harness_dir is not None and Path(harness_dir).is_dir():
            copy_harness(harness_dir, cdir / "harness")
        proposal = dict(proposal or {})
        _write_json(cdir / "proposal.json", proposal)
        if lint is not None:
            _write_json(cdir / "lint.json", dict(lint))
        evaluated = records is not None
        summary = summarize_records(records or {}, self.tasks)
        _, best_before = self.best()
        exports = self._write_runs(cdir, records) if evaluated else {}
        scores = self._scores_json(name, records or {}, summary, hash_, version)
        scores["evaluated"] = evaluated
        _write_json(cdir / "scores.json", scores)
        if evaluated:
            self.update_frontier(cdir.name, summary)
        avg = summary["avg_score"]
        if outcome is None:
            if not evaluated:
                outcome = "not_evaluated"
            elif summary["complete"]:
                outcome = (f"{avg:.4f} ({avg - best_before:+.4f})" if best_before
                           else f"{avg:.4f}")
            else:
                outcome = f"incomplete {summary['n_tasks_completed']}/{summary['n_tasks']}"
        row = {"iteration": int(iteration), "name": name, "candidate": cdir.name,
               "hash": hash_, "version": version, "parent": proposal.get("parent"),
               "avg_score": avg, "per_task": summary["per_task"],
               "complete": summary["complete"],
               "n_tasks_completed": summary["n_tasks_completed"],
               "lvs_pass_count": summary["lvs_pass_count"],
               "drc_pass_count": summary["drc_pass_count"],
               "shape_ok_count": summary["shape_ok_count"],
               "hypothesis": proposal.get("hypothesis", ""),
               "changes": proposal.get("changes", ""),
               "delta": (round(avg - best_before, 6)
                         if evaluated and summary["complete"] and best_before else None),
               "outcome": outcome,
               "lint_ok": None if lint is None else bool(lint.get("ok")),
               "timing_s": dict(timing_s or {}),
               "rollout_metrics": summary["rollout_metrics"] if evaluated else None,
               "missing_artifacts": sorted(t for t, e in exports.items()
                                           if not e.get("has_metrics")),
               "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if extra:
            row.update(dict(extra))
        self.append_summary(row)
        return row

    def seed_v0(self, v0_dir: str | Path, records: Mapping[str, Any], *,
                hash_: str | None = None, version: str = "v0") -> dict:
        """``cand_000_v0`` from the starting harness and its baseline runs (0 solver cost)."""
        if self.has_v0():
            for r in self.rows():
                if r.get("iteration") == 0:
                    return r
        return self.record_candidate(
            0, V0_NAME, harness_dir=v0_dir,
            proposal={"name": V0_NAME, "hypothesis": "baseline: the general agent as it was "
                      "(Claude Code v0), evaluated by the existing practice baseline runs",
                      "changes": "none"},
            records=records, hash_=hash_, version=version,
            timing_s={"propose": 0.0, "bench": 0.0}, extra={"seeded": True})

    def candidate_rows(self) -> list[dict]:
        """Evaluated rows in registration order (iteration order, v0 first)."""
        return sorted((r for r in self.rows() if r.get("rollout_metrics") is not None),
                      key=lambda r: int(r.get("iteration", 0)))
