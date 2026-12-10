"""Frozen ASI (Actionable Side Information) extractor for ALW runs.

Reads ONLY public run outputs, from either layout:

- a run directory ``<area>/runs/rNNNN`` of harness_builder 23123b4 (``record.json``,
  ``usage.json``, ``out/meta.json``, ``out/submission/``, ``out/harbor/<job>/<trial>/agent/``
  with ``claude-code.txt`` and ``hb/{run.json,workspace/}``, and the projected official
  outcome files under ``score/verify/``), or
- a task folder of the practice-materials pack written by ``scenarios/alw/practice_materials.py``
  (``metrics.json``, ``record.json``, ``meta.json``, ``usage.json``, ``run.json``,
  ``claude-code.txt``, ``verify/...``, ``submission/``, ``workspace/``).

Every path read is named explicitly below; nothing is globbed recursively, and no ``tests/``
folder (or the private verifier work directory) is ever opened. The SHA-256 of this file
(``asi_extractor_sha256()``) is recorded so the extractor can be shown frozen.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

METRICS_REL = "score/verify/verifier/evaluation/metrics.json"
OUTCOME_RELS = {"summary": "summary.json", "drc": "verifier/evaluation/drc/result.json",
                "lvs": "verifier/evaluation/lvs/result.json",
                "area": "verifier/evaluation/area/result.json"}
SCORING_KEYS = ("submission_present", "geometry_valid", "shape_ok", "shape_ratio", "raw_area_ratio",
                "low_fill", "lvs_pass", "drc_pass", "pex_success", "postsim_case_fraction",
                "postsim_all_passed", "meaningless", "morphology_policy_exempt")
TAIL_READ_BYTES = 6 * 1024 * 1024     # how much of claude-code.txt is parsed (from its end)
TRANSCRIPT_TAIL_CHARS = 24_000        # ~8k tokens of rendered transcript before the final cap
FIRST_BUILD_TAIL_CHARS = 3_000
MAX_TOOL_ERRORS = 8
TOOL_ERROR_CHARS = 1_200


def asi_extractor_sha256() -> str:
    """SHA-256 of this extractor's source (proves the ASI extractor stayed frozen)."""
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def _read_json(p: Path):
    try:
        if p.is_file() and not p.is_symlink():
            return json.loads(p.read_text(errors="replace"))
    except (OSError, ValueError):
        pass
    return None


def _read_tail(p: Path, nbytes: int) -> str | None:
    try:
        if not p.is_file() or p.is_symlink():
            return None
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > nbytes:
                f.seek(size - nbytes)
            raw = f.read()
    except OSError:
        return None
    text = raw.decode("utf-8", errors="replace")
    if size > nbytes:  # drop the partial first line
        text = text.split("\n", 1)[1] if "\n" in text else text
    return text


def _short(v, n: int = 300):
    if isinstance(v, str) and len(v) > n:
        return v[:n] + f"...[+{len(v) - n} chars]"
    return v


def _scalars(obj, prefix: str = "", depth: int = 2, limit: int = 40) -> dict:
    """Flatten scalar leaves of a JSON object (bounded depth / count) for a compact digest."""
    out: dict = {}

    def walk(o, pre, d):
        if len(out) >= limit:
            return
        if isinstance(o, dict):
            if d == 0:
                return
            for k, v in o.items():
                walk(v, f"{pre}.{k}" if pre else str(k), d - 1)
        elif isinstance(o, (str, int, float, bool)) or o is None:
            out[pre] = _short(o)
    walk(obj, prefix, depth)
    return out


def _agent_dir(harbor: Path) -> Path | None:
    """The single Harbor trial's agent folder, at fixed depth (as practice_materials does)."""
    try:
        for job in sorted(harbor.iterdir()):
            if job.is_dir() and not job.is_symlink():
                for trial in sorted(job.iterdir()):
                    a = trial / "agent"
                    if trial.is_dir() and not trial.is_symlink() and a.is_dir():
                        return a
    except OSError:
        pass
    return None


def _paths(run_dir: Path) -> dict:
    run_dir = Path(run_dir)
    if (run_dir / "metrics.json").is_file() and not (run_dir / "out").is_dir():
        return {"layout": "materials", "metrics": run_dir / "metrics.json",
                "verify": run_dir / "verify", "record": run_dir / "record.json",
                "usage": run_dir / "usage.json", "meta": run_dir / "meta.json",
                "run_json": run_dir / "run.json", "claude_log": run_dir / "claude-code.txt",
                "workspace": run_dir / "workspace", "submission": run_dir / "submission"}
    agent = _agent_dir(run_dir / "out" / "harbor")
    return {"layout": "run", "metrics": run_dir / METRICS_REL, "verify": run_dir / "score" / "verify",
            "record": run_dir / "record.json", "usage": run_dir / "usage.json",
            "meta": run_dir / "out" / "meta.json",
            "run_json": agent / "hb" / "run.json" if agent else None,
            "claude_log": agent / "claude-code.txt" if agent else None,
            "workspace": agent / "hb" / "workspace" if agent else None,
            "submission": run_dir / "out" / "submission"}


def _content_text(c) -> str:
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for item in c:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
                elif item.get("type") == "image":
                    parts.append("[image]")
                else:
                    parts.append(json.dumps(item)[:500])
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return "" if c is None else json.dumps(c)[:2000]


def _render_stream(text: str) -> tuple[str, list[str], dict | None]:
    """Render Claude Code stream-json lines (optionally timestamp-prefixed) as a readable
    transcript; also return the last tool errors and the final ``result`` event."""
    lines, errors, result = [], [], None
    for raw in text.splitlines():
        i = raw.find("{")
        ev = None
        if i >= 0:
            try:
                ev = json.loads(raw[i:])
            except ValueError:
                ev = None
        if not isinstance(ev, dict):
            if raw.strip():
                lines.append("RAW: " + _short(raw.strip(), 500))
            continue
        kind = ev.get("type")
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        if kind == "assistant":
            for item in msg.get("content") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text" and str(item.get("text", "")).strip():
                    lines.append("ASSISTANT: " + _short(str(item["text"]), 3000))
                elif item.get("type") == "tool_use":
                    inp = json.dumps(item.get("input"), ensure_ascii=False)
                    lines.append(f"TOOL_USE {item.get('name')}: " + _short(inp, 1500))
        elif kind == "user":
            content = msg.get("content")
            for item in content if isinstance(content, list) else []:
                if isinstance(item, dict) and item.get("type") == "tool_result":
                    body = _content_text(item.get("content"))
                    if item.get("is_error"):
                        lines.append("TOOL_ERROR: " + _short(body, 2000))
                        errors.append(_short(body, TOOL_ERROR_CHARS))
                    else:
                        lines.append("TOOL_RESULT: " + _short(body, 1500))
        elif kind == "result":
            result = {k: _short(ev.get(k), 2000) for k in
                      ("subtype", "is_error", "num_turns", "duration_ms", "duration_api_ms",
                       "result") if k in ev}
            lines.append("RESULT: " + json.dumps(result, ensure_ascii=False))
        elif kind == "system":
            sub = ev.get("subtype")
            lines.append(f"SYSTEM: {sub}" + (f" model={ev.get('model')}" if ev.get("model") else ""))
    return "\n".join(lines), errors[-MAX_TOOL_ERRORS:], result


def extract_asi(run_dir: Path) -> dict:
    """Collect the public side information of one finished run (or materials task folder)."""
    p = _paths(Path(run_dir))
    asi: dict = {"layout": p["layout"], "missing": []}

    m = _read_json(p["metrics"])
    if not isinstance(m, dict):
        asi["missing"].append("metrics.json")
        m = {}
    si = m.get("scoring_inputs") if isinstance(m.get("scoring_inputs"), dict) else {}
    asi["score"] = m.get("score") if isinstance(m.get("score"), (int, float)) else None
    for k in ("status", "design_passed", "score_valid", "evaluation_error", "score_is_lower_bound"):
        if k in m:
            asi[k] = _short(m.get(k))
    asi["scoring_inputs"] = {k: si.get(k) for k in SCORING_KEYS if k in si}
    extra = {k: _short(v) for k, v in si.items()
             if k not in SCORING_KEYS and isinstance(v, (str, int, float, bool))}
    if extra:
        asi["scoring_inputs_other"] = dict(list(extra.items())[:20])
    if isinstance(m.get("score_components"), dict):
        asi["score_components"] = _scalars(m["score_components"], depth=1)
    if isinstance(m.get("stages"), dict):
        asi["stages"] = {k: (v.get("status") if isinstance(v, dict) else _short(v, 80))
                         for k, v in list(m["stages"].items())[:20]}

    outcomes = {}
    for name, rel in OUTCOME_RELS.items():
        o = _read_json(p["verify"] / rel)
        if isinstance(o, dict):
            outcomes[name] = _scalars(o, depth=2, limit=25)
    asi["verify_outcomes"] = outcomes

    sub = p["submission"]
    gds = sub / "layout.gds"
    try:
        files = sorted(x.name for x in sub.iterdir())[:20] if sub.is_dir() else []
    except OSError:
        files = []
    asi["submission"] = {"present": gds.is_file(),
                         "layout_gds_bytes": gds.stat().st_size if gds.is_file() else None,
                         "files": files}

    rec = _read_json(p["record"]) or {}
    meta = _read_json(p["meta"]) or {}
    usage = _read_json(p["usage"]) or {}
    runj = (_read_json(p["run_json"]) if p["run_json"] else None) or meta.get("agent") or {}
    rr, inv = rec.get("run_result") or {}, rec.get("invalid") or {}
    runtime = {"run_seconds": rr.get("seconds"), "run_timed_out": rr.get("timed_out"),
               "run_exit_code": rr.get("exit_code"), "run_limit_seconds": rec.get("run_seconds"),
               "agent_seconds_limit": meta.get("agent_seconds"),
               "agent_seconds": runj.get("seconds"), "agent_returncode": runj.get("returncode"),
               "agent_timed_out": runj.get("timed_out"), "agent_error": _short(runj.get("error")),
               "agent_started": meta.get("agent_started"),
               "harbor_exit_code": meta.get("harbor_exit_code"),
               "stopped_by_signal": meta.get("stopped_by_signal"),
               "invalid_verdict": inv.get("verdict"), "invalid_reason": _short(inv.get("reason")),
               "workspace_copy_errors": len(runj.get("workspace_copy_errors") or [])}
    asi["runtime"] = {k: v for k, v in runtime.items() if v is not None}
    asi["usage"] = {k: usage.get(k) for k in
                    ("requests", "total_tokens", "input_tokens", "output_tokens",
                     "cache_read_tokens", "cache_write_tokens", "response_models",
                     "wait_seconds", "upstream_errors", "refused", "in_flight_at_close")
                    if k in usage}
    for name, key in (("record.json", "record"), ("usage.json", "usage"), ("meta.json", "meta")):
        if not (p[key] and p[key].is_file()):
            asi["missing"].append(name)

    ws = p["workspace"]
    fb = _read_tail(ws / ".alw_first_build.log", 64 * 1024) if ws else None
    asi["first_build_log_tail"] = fb[-FIRST_BUILD_TAIL_CHARS:] if fb else None

    log = _read_tail(p["claude_log"], TAIL_READ_BYTES) if p["claude_log"] else None
    if log is None:
        asi["missing"].append("claude-code.txt")
        asi["transcript_tail"], asi["tool_errors"], asi["agent_result"] = "", [], None
    else:
        rendered, errors, result = _render_stream(log)
        asi["transcript_tail"] = rendered[-TRANSCRIPT_TAIL_CHARS:]
        asi["tool_errors"], asi["agent_result"] = errors, result
    asi["extractor_sha256"] = asi_extractor_sha256()
    return asi


def _kv_lines(d: dict) -> list[str]:
    return [f"- {k}: {json.dumps(v, ensure_ascii=False)}" for k, v in d.items()]


def format_asi_markdown(task_id: str, asi: dict, max_chars: int = 20000) -> str:
    """Render the ASI of one task run as markdown feedback, at most ``max_chars`` characters.

    Fixed sections come first; the tail of the rendered agent transcript fills what is left.
    """
    head: list[str] = [f"## Task `{task_id}`"]
    score = asi.get("score")
    head.append(f"- score: {score if score is not None else 'n/a'}"
                + (f" (outcome: {asi['outcome']})" if asi.get("outcome") else ""))
    for k in ("status", "design_passed", "score_valid", "evaluation_error", "score_is_lower_bound"):
        if k in asi:
            head.append(f"- {k}: {json.dumps(asi[k], ensure_ascii=False)}")
    if asi.get("note"):
        head.append(f"- note: {asi['note']}")
    if asi.get("scoring_inputs"):
        head += ["", "### Scoring inputs (official verifier)"] + _kv_lines(asi["scoring_inputs"])
    if asi.get("scoring_inputs_other"):
        head += _kv_lines(asi["scoring_inputs_other"])
    if asi.get("score_components"):
        head += ["", "### Score components"] + _kv_lines(asi["score_components"])
    if asi.get("stages"):
        head += ["", "### Verifier stages"] + _kv_lines(asi["stages"])
    for name, digest in (asi.get("verify_outcomes") or {}).items():
        head += ["", f"### {name} outcome"] + _kv_lines(digest)
    sub = asi.get("submission") or {}
    head += ["", "### Submission",
             f"- submission/layout.gds present: {sub.get('present')}"
             f" (bytes: {sub.get('layout_gds_bytes')})",
             f"- submission files: {', '.join(sub.get('files') or []) or '(none)'}"]
    if asi.get("runtime"):
        head += ["", "### Runtime"] + _kv_lines(asi["runtime"])
    if asi.get("usage"):
        head += ["", "### Model usage"] + _kv_lines(asi["usage"])
    if asi.get("missing"):
        head.append(f"- missing public outputs: {', '.join(asi['missing'])}")
    if asi.get("agent_result"):
        head += ["", "### Agent final result", "```",
                 json.dumps(asi["agent_result"], ensure_ascii=False, indent=1)[:3000], "```"]
    if asi.get("first_build_log_tail"):
        head += ["", "### .alw_first_build.log (tail)", "```", asi["first_build_log_tail"], "```"]
    if asi.get("tool_errors"):
        head += ["", f"### Last {len(asi['tool_errors'])} tool errors"]
        for i, e in enumerate(asi["tool_errors"], 1):
            head += [f"{i}. ```", str(e), "```"]
    text = "\n".join(head)
    tail = asi.get("transcript_tail") or ""
    if tail:
        title = "\n\n### Agent transcript (tail)\n```\n"
        room = max_chars - len(text) - len(title) - 4
        if room > 200:
            piece = tail[-room:]
            if len(piece) < len(tail):
                piece = "..." + piece[3:]
            text += title + piece + "\n```"
    if len(text) > max_chars:
        text = text[: max_chars - 15] + "\n...[truncated]"
    return text
