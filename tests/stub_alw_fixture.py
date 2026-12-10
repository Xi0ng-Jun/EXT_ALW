"""Offline stub ALW scenario, mock upstream API server, and baseline builders.

Runs against real ``harness_builder@23123b4`` (``Scenario``, ``State``, ``Runner``,
``Gateway``, ``HarnessRepo``) with zero Docker and zero external network calls.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.run_40task_eval import (
    ALL40_TASKS,
    DEFAULT_EXPECTED_MODEL,
    HELDOUT14_TASKS,
    PRACTICE12_TASKS,
    REMAINING14_TASKS,
)

HB_23123B4_V0_HARNESS = Path("/tmp/hb-23123b4/scenarios/alw/harness")

V0_PRACTICE_SCORES: dict[str, float] = {
    "sky130-adb-buf-ppsf-bs-gain1-sfdr90-layout": 0.1,
    "sky130-adb-complementary-folded-cascode-ab-opamp-pvt-layout": 0.1,
    "sky130-adb-fd-sampling-feedback-ota-gain1-settling40ns-noise300uv-pvt-mc-layout": 0.1,
    "sky130-adb-fd-sampling-feedback-ota-gain8-settling10ns-noise1mv-pvt-mc-layout": 0.1,
    "sky130-adb-fd-two-stage-miller-opamp-gain60-pm60-noise50uv-pvt-layout": 0.0,
    "sky130-adb-gmr-degen-amp-constant-gm-pvt-layout": 0.0,
    "sky130-adb-gmr-degenerated-diff-amp-gain2-bw70m-power1p2mw-sdr60-layout": 0.1,
    "sky130-adb-low-power-line-driver-pvt-layout": 0.1,
    "sky130-adb-low-power-oscillator-2mhz-pvt-layout": 0.1,
    "sky130-adb-ota-5t-gain40-pm60-noise50uv-pvt-layout": 0.3,
    "sky130-adb-tia-zt8k-bw750m-noise5p-sfdr70-power5m-pt-layout": 0.0,
    "sky130-local-comparator-layout": 0.1,
}

V0_START_CONTENT = """#!/bin/sh
# Starting point: Claude Code as it is. The three places below are empty.
#   CLAUDE.md      text added to the system prompt, when not empty
#   settings.json  Claude Code settings (hooks and so on), when not empty
#   bin/           programs on the agent's PATH
# The arguments and stdin (the task instruction) come from the run command; $HB_CLAUDE
# launches Claude Code; $HB_AGENT_SECONDS is the time this script has.
D=$(cd "$(dirname "$0")" && pwd)
PATH="$D/bin:$PATH"; export PATH
[ -s "$D/CLAUDE.md" ] && set -- "$@" --append-system-prompt "$(cat "$D/CLAUDE.md")"
[ -s "$D/settings.json" ] && set -- "$@" --settings "$D/settings.json"
exec "$HB_CLAUDE" "$@"
"""


V0_MANIFEST_CONTENT = (
    "# What is in this folder\n"
    "\n"
    "Nothing is added yet: this is the general agent (Claude Code) as it is.\n"
    "\n"
    "- `start`: launches Claude Code with the arguments and the task instruction it is given.\n"
    "  It also wires three places into the launch; all three are empty, so they change nothing.\n"
    "  - `CLAUDE.md`: appended to the system prompt when not empty.\n"
    "  - `settings.json`: passed as Claude Code settings when not empty.\n"
    "  - `bin/`: put on the agent's PATH.\n"
)


def _locate_v0_harness_source() -> Path | None:
    candidates: list[Path] = []
    try:
        import harness_builder

        hb_root = Path(harness_builder.__file__).resolve().parents[2]
        candidates.append(hb_root / "scenarios" / "alw" / "harness")
    except Exception:
        pass
    if os.environ.get("HB_REPO"):
        candidates.append(Path(os.environ["HB_REPO"]).resolve() / "scenarios" / "alw" / "harness")
    candidates.append(HB_23123B4_V0_HARNESS)
    for c in candidates:
        if c.is_dir() and (c / "start").is_file() and (c / "MANIFEST.md").is_file():
            return c
    return None


def copy_v0_harness(dst: Path) -> Path:
    """Copy the exact ``23123b4`` Claude ``v0`` harness (hash prefix ``1ed4a20019e7``)."""
    if dst.exists():
        shutil.rmtree(dst)
    src = _locate_v0_harness_source()
    if src is not None:
        shutil.copytree(src, dst, symlinks=True)
    else:
        dst.mkdir(parents=True)
        (dst / "bin").mkdir()
        (dst / "bin" / ".gitkeep").write_text("", encoding="utf-8")
        (dst / "CLAUDE.md").write_text("", encoding="utf-8")
        (dst / "MANIFEST.md").write_text(V0_MANIFEST_CONTENT, encoding="utf-8")
        (dst / "settings.json").write_text("", encoding="utf-8")
        start = dst / "start"
        start.write_text(V0_START_CONTENT, encoding="utf-8")
        os.chmod(start, 0o755)
    try:
        from harness_builder.harness_repo import tree_hash

        h = tree_hash(dst)
        if not h.startswith("1ed4a20019e7"):
            raise AssertionError(
                f"v0 harness at {dst} has tree_hash {h[:12]}, expected prefix 1ed4a20019e7"
            )
    except ImportError:
        pass
    return dst


def make_metrics_payload(task: str, score: float) -> dict[str, Any]:
    gds_ok = score >= 0.10 - 1e-9
    drc_ok = score >= 0.20 - 1e-9
    lvs_ok = score >= 0.30 - 1e-9
    postsim = max(0.0, min(1.0, (score - 0.35) / 0.45)) if lvs_ok and score > 0.35 else 0.0
    return {
        "task": task,
        "score": round(score, 6),
        "status": "ok" if gds_ok else "no_submission",
        "design_passed": lvs_ok and postsim >= 0.8,
        "score_valid": True,
        "evaluation_error": False,
        "score_is_lower_bound": False,
        "scoring_inputs": {
            "submission_present": gds_ok,
            "geometry_valid": gds_ok,
            "shape_ok": drc_ok,
            "shape_ratio": 1.15 if drc_ok else 4.2,
            "raw_area_ratio": 1.4 if drc_ok else 5.0,
            "low_fill": not drc_ok,
            "drc_pass": drc_ok,
            "lvs_pass": lvs_ok,
            "pex_success": lvs_ok and score >= 0.40,
            "postsim_case_fraction": round(postsim, 4),
            "postsim_all_passed": postsim >= 0.999,
            "meaningless": not gds_ok,
            "morphology_policy_exempt": False,
        },
        "score_components": {
            "gds": 0.10 if gds_ok else 0.0,
            "drc": 0.10 if drc_ok else 0.0,
            "lvs": 0.10 if lvs_ok else 0.0,
            "area": 0.15 if drc_ok and score >= 0.45 else 0.0,
            "postsim": round(0.40 * postsim, 4),
        },
        "stages": {
            "gds": {"status": "passed" if gds_ok else "failed"},
            "drc": {"status": "passed" if drc_ok else "failed"},
            "lvs": {"status": "passed" if lvs_ok else "failed"},
        },
    }


def make_stream_transcript(task: str, score: float, extra_lines: int = 3) -> str:
    events = [
        {"type": "system", "subtype": "init", "model": DEFAULT_EXPECTED_MODEL},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": f"Analyzing SKY130 schematic for {task}."},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "python3 build_layout.py"}},
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "is_error": score < 0.30,
                        "content": (
                            f"LVS mismatch on {task}: missing pin VDD"
                            if score < 0.30
                            else f"DRC/LVS clean for {task}, wrote submission/layout.gds"
                        ),
                    }
                ]
            },
        },
    ]
    for i in range(extra_lines):
        events.append({
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": f"Step {i + 1}: verifying layout for {task}."}]},
        })
    events.append({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 4 + extra_lines,
        "duration_ms": 1200,
        "result": f"Completed {task} with estimated score {score:.3f}.",
    })
    return "\n".join(json.dumps(ev) for ev in events) + "\n"


class MockUpstreamServer:
    """In-process Anthropic/OpenAI-compatible mock server for offline ``Gateway`` tests."""

    def __init__(
        self,
        response_model: str = DEFAULT_EXPECTED_MODEL,
        reply_fn: Callable[[dict[str, Any], int], str] | None = None,
        status_fn: Callable[[dict[str, Any], int], int] | None = None,
    ):
        self.response_model = response_model
        self.reply_fn = reply_fn
        self.status_fn = status_fn
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def start(self) -> "MockUpstreamServer":
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = {}
                with parent._lock:
                    idx = len(parent.calls)
                    parent.calls.append({"path": self.path, "body": body})
                status = parent.status_fn(body, idx) if parent.status_fn is not None else 200
                if status != 200:
                    err = json.dumps({
                        "type": "error",
                        "error": {"type": "rate_limit_error" if status == 429 else "api_error",
                                  "message": f"stub transient HTTP {status}"},
                    }).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                text = (
                    parent.reply_fn(body, idx)
                    if parent.reply_fn is not None
                    else f"Mock reply #{idx + 1}"
                )
                if "chat/completions" in self.path:
                    resp = {
                        "id": f"chatcmpl-stub-{idx}",
                        "object": "chat.completion",
                        "model": parent.response_model,
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
                    }
                else:
                    resp = {
                        "id": f"msg-stub-{idx}",
                        "type": "message",
                        "role": "assistant",
                        "model": parent.response_model,
                        "content": [{"type": "text", "text": text}],
                        "stop_reason": "end_turn",
                        "usage": {
                            "input_tokens": 120,
                            "output_tokens": 45,
                            "cache_read_input_tokens": 80,
                            "cache_creation_input_tokens": 10,
                        },
                    }
                data = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> "MockUpstreamServer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()


STUB_RUN_PY = r'''#!/usr/bin/env python3
"""Deterministic offline stub ALW run command compatible with harness_builder@23123b4."""
import hashlib
import json
import os
import re
import time
import urllib.request
from pathlib import Path

V0_SCORES = {
    "sky130-adb-buf-ppsf-bs-gain1-sfdr90-layout": 0.1,
    "sky130-adb-complementary-folded-cascode-ab-opamp-pvt-layout": 0.1,
    "sky130-adb-fd-sampling-feedback-ota-gain1-settling40ns-noise300uv-pvt-mc-layout": 0.1,
    "sky130-adb-fd-sampling-feedback-ota-gain8-settling10ns-noise1mv-pvt-mc-layout": 0.1,
    "sky130-adb-fd-two-stage-miller-opamp-gain60-pm60-noise50uv-pvt-layout": 0.0,
    "sky130-adb-gmr-degen-amp-constant-gm-pvt-layout": 0.0,
    "sky130-adb-gmr-degenerated-diff-amp-gain2-bw70m-power1p2mw-sdr60-layout": 0.1,
    "sky130-adb-low-power-line-driver-pvt-layout": 0.1,
    "sky130-adb-low-power-oscillator-2mhz-pvt-layout": 0.1,
    "sky130-adb-ota-5t-gain40-pm60-noise50uv-pvt-layout": 0.3,
    "sky130-adb-tia-zt8k-bw750m-noise5p-sfdr70-power5m-pt-layout": 0.0,
    "sky130-local-comparator-layout": 0.1,
}
if os.environ.get("STUB_V0_SCORES_JSON"):
    V0_SCORES.update(json.loads(os.environ["STUB_V0_SCORES_JSON"]))
EXPECTED_MODEL = "deepseek-v4-1-flash-261017"


def _compute_score(task: str, harness: Path) -> float:
    cm = harness / "CLAUDE.md"
    cm_text = cm.read_text(encoding="utf-8", errors="replace") if cm.is_file() else ""
    bin_dir = harness / "bin"
    bin_files = [
        p.name for p in bin_dir.iterdir()
        if p.is_file() and not p.name.startswith(".")
    ] if bin_dir.is_dir() else []

    base = float(V0_SCORES.get(task, 0.1))
    m_tier = re.search(r"GEN_TIER=([0-9]*\.?[0-9]+)", cm_text)
    if m_tier:
        bonus = float(m_tier.group(1))
        jitter = (int(hashlib.sha256(task.encode()).hexdigest()[:4], 16) % 100) / 1000.0
        return min(0.95, round(max(base, bonus + jitter), 6))

    bonus = 0.0
    if cm_text.strip():
        bonus += 0.15
    for kw, delta in (
        ("FIX_DRC", 0.15),
        ("FIX_LVS", 0.20),
        ("ITER_GAIN_1", 0.22),
        ("ITER_GAIN_2", 0.35),
        ("BETTER_PROMPT", 0.25),
        ("POSTSIM", 0.18),
    ):
        if kw in cm_text:
            bonus += delta
    if bin_files:
        bonus += 0.30
    if bonus <= 0.0:
        return base
    jitter = (int(hashlib.sha256(task.encode()).hexdigest()[:4], 16) % 80) / 1000.0
    return min(0.95, round(base + bonus + jitter, 6))


def _write_usage_if_no_gw(run_dir: Path, requests: int, model: str) -> None:
    usage_path = run_dir / "usage.json"
    if usage_path.exists():
        return
    usage = {
        "requests": requests,
        "input_tokens": requests * 1200,
        "output_tokens": requests * 300,
        "cache_read_tokens": requests * 800,
        "cache_write_tokens": requests * 100,
        "total_tokens": requests * 2400,
        "upstream_errors": 0,
        "refused": {},
        "response_models": [model] if requests > 0 else [],
        "wait_seconds": 0.01,
        "seconds": 0.1,
    }
    usage_path.write_text(json.dumps(usage, indent=1), encoding="utf-8")


def main() -> int:
    task = os.environ["HB_TASK"]
    harness = Path(os.environ["HB_HARNESS"]).resolve()
    out = Path(os.environ["HB_OUT"]).resolve()
    run_dir = out.parent
    scenario_root = Path(os.environ["HB_SCENARIO"]).resolve()
    model_url = os.environ.get("HB_MODEL_URL", "")
    model_key = os.environ.get("HB_MODEL_KEY", "")
    model = os.environ.get("HB_MODEL", EXPECTED_MODEL)

    cm = harness / "CLAUDE.md"
    cm_text = cm.read_text(encoding="utf-8", errors="replace") if cm.is_file() else ""
    start = harness / "start"
    start_text = start.read_text(encoding="utf-8", errors="replace") if start.is_file() else ""

    m_sleep = re.search(r"STUB_SLEEP=([0-9]*\.?[0-9]+)", cm_text)
    if m_sleep:
        time.sleep(float(m_sleep.group(1)))

    # Counter for flaky infra invalid tests (stored in /tmp so scenario tree_hash stays stable).
    counter_dir = Path(os.environ.get("STUB_COUNTER_DIR", "/tmp/alw-stub-counters"))
    counter_dir.mkdir(parents=True, exist_ok=True)
    key_hash = hashlib.sha256(f"{scenario_root}|{harness}|{task}".encode()).hexdigest()[:16]
    cnt_file = counter_dir / f"{key_hash}.cnt"
    attempt_num = int(cnt_file.read_text()) + 1 if cnt_file.is_file() else 1
    cnt_file.write_text(str(attempt_num))

    # Case 1: Infra failure (agent never started -> invalid, retried once)
    if "INFRA_ALWAYS_INVALID" in cm_text or ("INFRA_FLAKY_ONCE" in cm_text and attempt_num == 1):
        meta = {
            "task": task, "model": model, "agent_started": False,
            "harbor_exit_code": 1, "submission_present": False, "agent": None,
        }
        (out / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
        if not model_url:
            _write_usage_if_no_gw(run_dir, 0, EXPECTED_MODEL)
        return 1

    agent_dir = out / "harbor" / "job-stub" / f"{task}-trial" / "agent"
    hb_dir = agent_dir / "hb"
    ws_dir = hb_dir / "workspace"
    ws_dir.mkdir(parents=True, exist_ok=True)

    # Case 2: Candidate 0-request crash (agent_started=True, requests=0, non-zero exit)
    is_zero_crash = (
        "STUB_CRASH_ZERO_REQ" in start_text
        or "CRASH_ZERO_REQ" in cm_text
        or not start.is_file()
        or not os.access(start, os.X_OK)
    )
    if is_zero_crash:
        run_json = {"returncode": 126, "seconds": 0.12, "timed_out": False,
                    "error": "harness/start exited 126 before calling $HB_CLAUDE"}
        (hb_dir / "run.json").write_text(json.dumps(run_json, indent=1), encoding="utf-8")
        (agent_dir / "claude-code.txt").write_text(
            "sh: /opt/hb-harness/start: syntax error or crash before model call\n",
            encoding="utf-8",
        )
        meta = {
            "task": task, "model": model, "agent_started": True,
            "harbor_exit_code": 1, "submission_present": False, "agent": run_json,
        }
        (out / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
        if not model_url:
            _write_usage_if_no_gw(run_dir, 0, EXPECTED_MODEL)
        return 1

    # Case 3: Normal run (call Gateway if configured, else write local usage.json)
    if model_url:
        req_body = json.dumps({
            "model": model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": f"Solve {task}"}],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{model_url.rstrip('/')}/v1/messages",
            data=req_body,
            headers={"Content-Type": "application/json", "x-api-key": model_key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    else:
        resp_model = "wrong-model-9999" if "STUB_WRONG_MODEL" in cm_text else EXPECTED_MODEL
        _write_usage_if_no_gw(run_dir, 5, resp_model)

    score = _compute_score(task, harness)
    sub_dir = out / "submission"
    if score >= 0.10 - 1e-9:
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "layout.gds").write_bytes(b"STUB_GDS_DATA_" + task.encode())
        (ws_dir / "build_layout.py").write_text("# stub layout script\n", encoding="utf-8")

    # Write stream-json transcript (optionally huge if STUB_HUGE_LOG is requested)
    events = [
        {"type": "system", "subtype": "init", "model": EXPECTED_MODEL},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": f"Working on {task}."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "python3 build_layout.py"}},
        ]}},
        {"type": "user", "message": {"content": [{
            "type": "tool_result", "is_error": score < 0.30,
            "content": "DRC/LVS error: net mismatch on VDD" if score < 0.30 else "DRC/LVS clean",
        }]}},
    ]
    if "STUB_HUGE_LOG" in cm_text:
        for i in range(60):
            events.append({"type": "assistant", "message": {"content": [
                {"type": "text", "text": f"Verbose log block {i}: " + ("X" * 800)}
            ]}})
    events.append({"type": "result", "subtype": "success", "is_error": False,
                   "num_turns": len(events), "duration_ms": 500, "result": f"score={score}"})
    (agent_dir / "claude-code.txt").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    run_json = {"returncode": 0, "seconds": 1.25, "timed_out": False}
    (hb_dir / "run.json").write_text(json.dumps(run_json, indent=1), encoding="utf-8")
    meta = {
        "task": task, "model": model, "agent_started": True,
        "harbor_exit_code": 0, "submission_present": (sub_dir / "layout.gds").is_file(),
        "agent": run_json, "stub_score": score,
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

STUB_SCORE_PY = r'''#!/usr/bin/env python3
"""Deterministic offline stub ALW score command compatible with harness_builder@23123b4."""
import json
import os
from pathlib import Path


def main() -> int:
    task = os.environ["HB_TASK"]
    product = Path(os.environ["HB_PRODUCT"]).resolve()
    out = Path(os.environ["HB_OUT"]).resolve()
    meta_p = product / "meta.json"
    meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.is_file() else {}
    score = float(meta.get("stub_score", 0.0)) if meta.get("submission_present") else 0.0
    gds_ok = score >= 0.10 - 1e-9
    drc_ok = score >= 0.20 - 1e-9
    lvs_ok = score >= 0.30 - 1e-9
    postsim = max(0.0, min(1.0, (score - 0.35) / 0.45)) if lvs_ok and score > 0.35 else 0.0

    eval_dir = out / "verify" / "verifier" / "evaluation"
    for sub in ("drc", "lvs", "area"):
        (eval_dir / sub).mkdir(parents=True, exist_ok=True)
    metrics = {
        "task": task,
        "score": round(score, 6),
        "status": "ok" if gds_ok else "no_submission",
        "design_passed": lvs_ok and postsim >= 0.8,
        "score_valid": True,
        "evaluation_error": False,
        "score_is_lower_bound": False,
        "scoring_inputs": {
            "submission_present": gds_ok,
            "geometry_valid": gds_ok,
            "shape_ok": drc_ok,
            "shape_ratio": 1.15 if drc_ok else 4.2,
            "raw_area_ratio": 1.4 if drc_ok else 5.0,
            "low_fill": not drc_ok,
            "drc_pass": drc_ok,
            "lvs_pass": lvs_ok,
            "pex_success": lvs_ok and score >= 0.40,
            "postsim_case_fraction": round(postsim, 4),
            "postsim_all_passed": postsim >= 0.999,
            "meaningless": not gds_ok,
            "morphology_policy_exempt": False,
        },
        "score_components": {
            "gds": 0.10 if gds_ok else 0.0,
            "drc": 0.10 if drc_ok else 0.0,
            "lvs": 0.10 if lvs_ok else 0.0,
        },
    }
    (eval_dir / "metrics.json").write_text(json.dumps(metrics, indent=1), encoding="utf-8")
    (out / "verify" / "summary.json").write_text(
        json.dumps({"task": task, "score": metrics["score"]}), encoding="utf-8"
    )
    (eval_dir / "drc" / "result.json").write_text(json.dumps({"passed": drc_ok}), encoding="utf-8")
    (eval_dir / "lvs" / "result.json").write_text(json.dumps({"passed": lvs_ok}), encoding="utf-8")
    (eval_dir / "area" / "result.json").write_text(json.dumps({"shape_ok": drc_ok}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

STUB_INVALID_PY = r'''#!/usr/bin/env python3
"""Matches 23123b4:scenarios/alw/invalid.py exit 10 semantics."""
import json
import sys
from pathlib import Path
import os

run = Path(os.environ["HB_RUN"])


def read(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def invalid(reason: str):
    print(reason)
    sys.exit(10)


meta = read(run / "out" / "meta.json") or {}
usage = read(run / "usage.json") or {}
if meta.get("refused"):
    sys.exit(0)
if not meta.get("agent_started"):
    invalid("the agent never started")
if not usage.get("requests"):
    invalid("the agent made no model request")
m = read(run / "score" / "verify" / "verifier" / "evaluation" / "metrics.json")
if not isinstance(m, dict):
    invalid("the verifier left no readable metrics.json")
if m.get("evaluation_error") is True:
    invalid("verifier: evaluation_error")
if m.get("status") in ("tool_error", "interrupted"):
    invalid(f"verifier: status {m.get('status')}")
sys.exit(0)
'''

STUB_ENTER_PY = r'''#!/usr/bin/env python3
import sys
sys.exit(0)
'''


def create_stub_scenario(
    root: Path,
    *,
    practice_tasks: tuple[str, ...] = PRACTICE12_TASKS,
    exam_tasks: tuple[str, ...] = HELDOUT14_TASKS,
    upstream_url: str = "http://127.0.0.1:9",
    solver_model: str = "ExternalAPI-Physical-Design-deepseek-v4-1-flash-volcengine-public",
    parallel_runs: int = 4,
    invalid_reruns: int = 1,
) -> Path:
    """Create a complete ``23123b4``-valid stub ALW scenario directory at ``root``."""
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    copy_v0_harness(root / "harness")

    for fname, body in (
        ("run.py", STUB_RUN_PY),
        ("score.py", STUB_SCORE_PY),
        ("invalid.py", STUB_INVALID_PY),
        ("enter.py", STUB_ENTER_PY),
    ):
        p = root / fname
        p.write_text(body, encoding="utf-8")
        os.chmod(p, 0o755)

    tasks_cfg = []
    for t in practice_tasks:
        tdir = root / "tasks" / t
        (tdir / "environment").mkdir(parents=True, exist_ok=True)
        (tdir / "instruction.md").write_text(
            f"# {t}\nDesign and verify SKY130 analog layout for {t}.\n", encoding="utf-8"
        )
        (tdir / "environment" / "schematic.spice").write_text(
            f"* stub schematic for {t}\n.subckt top vdd vss in out\n.ends\n", encoding="utf-8"
        )
        tasks_cfg.append({"id": t, "group": f"grp_p_{t}", "files": f"tasks/{t}"})
    for t in exam_tasks:
        tasks_cfg.append({"id": t, "group": f"grp_e_{t}"})

    scenario_cfg = {
        "tasks": tasks_cfg,
        "split": {"practice": list(practice_tasks), "exam": list(exam_tasks)},
        "commands": {
            k: ["python3", "-B", f"{k}.py"] for k in ("run", "score", "enter", "invalid")
        },
        "score": {"file": "verify/verifier/evaluation/metrics.json", "key": "score"},
        "initial_harness": "harness",
        "limits": {
            "run_seconds": 11700,
            "score_seconds": 3900,
            "enter_seconds": 1800,
            "run_budget": None,
            "dev_budget": None,
            "dev_seconds": None,
            "parallel_runs": parallel_runs,
        },
        "models": {
            "solver": solver_model,
            "developer": solver_model,
            "upstream_url": upstream_url,
            "upstream_key_env": "STUB_UPSTREAM_KEY",
            "listen_host": "127.0.0.1",
            "url_host": "127.0.0.1",
        },
        "developer": {"command": ["sh", "-c", "true"]},
        "solver_settings": {"reasoning_effort": "max"},
        "exam": {
            "compare": {"general": "harness"},
            "repeats": 1,
            "aggregate": "mean",
            "failure_score": 0,
            "invalid_reruns": invalid_reruns,
            "uses": 1,
        },
    }
    (root / "scenario.json").write_text(
        json.dumps(scenario_cfg, indent=1) + "\n", encoding="utf-8"
    )
    return root


def populate_v0_baseline_runs(
    baseline_root: Path,
    *,
    layout: str = "hb_alw_base",
    tasks: tuple[str, ...] = PRACTICE12_TASKS,
    v0_hash: str = "1ed4a20019e735aa6367245c4de93cebfbb3f1d23bd312ec6bfa4c2798900953",
) -> Path:
    """Create 12 ``v0`` baseline practice run dirs in ``hb_alw_base`` or ``materials`` layout."""
    baseline_root = Path(baseline_root).resolve()
    baseline_root.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, dict[str, Any]] = {}
    for task in tasks:
        score = float(V0_PRACTICE_SCORES.get(task, 0.1))
        metrics = make_metrics_payload(task, score)
        transcript = make_stream_transcript(task, score)
        usage = {
            "requests": 140,
            "input_tokens": 24_000_000,
            "output_tokens": 1_200_000,
            "cache_read_tokens": 3_000_000,
            "cache_write_tokens": 0,
            "total_tokens": 28_200_000,
            "upstream_errors": 0,
            "refused": {},
            "response_models": [DEFAULT_EXPECTED_MODEL],
            "wait_seconds": 12.0,
            "seconds": 3600.0,
        }
        run_json = {"returncode": 0, "seconds": 3600.0, "timed_out": False}
        meta = {
            "task": task,
            "agent_started": True,
            "harbor_exit_code": 0,
            "submission_present": score >= 0.10 - 1e-9,
            "agent": run_json,
        }
        record = {
            "area": "try",
            "run": "r0001",
            "task": task,
            "version": "v0",
            "harness_hash": v0_hash,
            "run_result": {"exit_code": 0, "timed_out": False, "seconds": 3610.0},
            "score_result": {"exit_code": 0, "timed_out": False, "seconds": 40.0},
            "invalid": {"verdict": "valid"},
            "usage": usage,
        }

        if layout == "materials":
            tdir = baseline_root / task
            eval_dir = tdir / "verify" / "verifier" / "evaluation"
            for sub in ("drc", "lvs", "area"):
                (eval_dir / sub).mkdir(parents=True, exist_ok=True)
            (tdir / "workspace").mkdir(parents=True, exist_ok=True)
            (tdir / "submission").mkdir(parents=True, exist_ok=True)
            (tdir / "metrics.json").write_text(json.dumps(metrics, indent=1), encoding="utf-8")
            (eval_dir / "metrics.json").write_text(json.dumps(metrics, indent=1), encoding="utf-8")
            (tdir / "verify" / "summary.json").write_text(
                json.dumps({"task": task, "score": score}), encoding="utf-8"
            )
            (eval_dir / "drc" / "result.json").write_text(
                json.dumps({"passed": metrics["scoring_inputs"]["drc_pass"]}), encoding="utf-8"
            )
            (eval_dir / "lvs" / "result.json").write_text(
                json.dumps({"passed": metrics["scoring_inputs"]["lvs_pass"]}), encoding="utf-8"
            )
            (eval_dir / "area" / "result.json").write_text(
                json.dumps({"shape_ok": metrics["scoring_inputs"]["shape_ok"]}), encoding="utf-8"
            )
            (tdir / "record.json").write_text(json.dumps(record, indent=1), encoding="utf-8")
            (tdir / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
            (tdir / "usage.json").write_text(json.dumps(usage, indent=1), encoding="utf-8")
            (tdir / "run.json").write_text(json.dumps(run_json, indent=1), encoding="utf-8")
            (tdir / "claude-code.txt").write_text(transcript, encoding="utf-8")
            if score >= 0.10 - 1e-9:
                (tdir / "submission" / "layout.gds").write_bytes(b"V0_GDS_" + task.encode())
            manifest[task] = {"harness_hash": v0_hash, "score": score, "run": "r0001"}
        else:
            rdir = baseline_root / task / "try" / "runs" / "r0001"
            agent_dir = rdir / "out" / "harbor" / "job-v0" / f"{task}-trial" / "agent"
            (agent_dir / "hb" / "workspace").mkdir(parents=True, exist_ok=True)
            (rdir / "out" / "submission").mkdir(parents=True, exist_ok=True)
            eval_dir = rdir / "score" / "verify" / "verifier" / "evaluation"
            for sub in ("drc", "lvs", "area"):
                (eval_dir / sub).mkdir(parents=True, exist_ok=True)
            (eval_dir / "metrics.json").write_text(json.dumps(metrics, indent=1), encoding="utf-8")
            (rdir / "score" / "verify" / "summary.json").write_text(
                json.dumps({"task": task, "score": score}), encoding="utf-8"
            )
            (eval_dir / "drc" / "result.json").write_text(
                json.dumps({"passed": metrics["scoring_inputs"]["drc_pass"]}), encoding="utf-8"
            )
            (eval_dir / "lvs" / "result.json").write_text(
                json.dumps({"passed": metrics["scoring_inputs"]["lvs_pass"]}), encoding="utf-8"
            )
            (eval_dir / "area" / "result.json").write_text(
                json.dumps({"shape_ok": metrics["scoring_inputs"]["shape_ok"]}), encoding="utf-8"
            )
            (rdir / "record.json").write_text(json.dumps(record, indent=1), encoding="utf-8")
            (rdir / "out" / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
            (rdir / "usage.json").write_text(json.dumps(usage, indent=1), encoding="utf-8")
            (agent_dir / "hb" / "run.json").write_text(json.dumps(run_json, indent=1), encoding="utf-8")
            (agent_dir / "claude-code.txt").write_text(transcript, encoding="utf-8")
            if score >= 0.10 - 1e-9:
                (rdir / "out" / "submission" / "layout.gds").write_bytes(b"V0_GDS_" + task.encode())
    if layout == "materials":
        (baseline_root / "manifest.json").write_text(
            json.dumps(manifest, indent=1) + "\n", encoding="utf-8"
        )
    return baseline_root
