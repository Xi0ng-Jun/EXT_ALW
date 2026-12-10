"""Meta-Harness proposer for ALW: one isolated, stateless Claude Code session per iteration.

Mirrors ``reference_examples/terminal_bench_2/meta_harness.py::propose_claude`` +
``claude_wrapper.run`` (skill injected with ``--append-system-prompt``, ``claude -p`` with
``--dangerously-skip-permissions --output-format stream-json --verbose --effort max``, the
stream parsed and logged to disk), inside the air-gapped developer container of
harness_builder 23123b4 (``sandbox.ContainerSandbox``: ``--network none``, run as the
calling user, the model reached only through the Gateway's Unix socket via a 127.0.0.1
forwarder, the image's ``/opt/analog-layout`` EDA/Python environment untouched).

Deliberate differences from a harness_builder development session: there is NO ``hb``
command and NO ``OpsServer`` (no runs, scorings or enters from inside); the proposer
reads ``/history`` (raw past candidates and runs), ``/tasks`` (public practice task
files, never ``tests/``) and ``/materials`` (filtered: no ``hb`` command docs), and writes
only its fresh per-iteration ``/workspace``. Claude Code is launched through the
scenario's ``container/claude`` wrapper (``claude_guard.py`` + a read-only
``/opt/hb/fixed.json``) so the fixed effort / max-output-token settings apply.

The Gateway credential of each session (``optimizer/mh_proposer_iterNNN``) carries no
request/token cap; the only limit is the session's wall-clock timeout.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from . import mh_history

DEFAULT_IMAGE = "ssap-alw-agent:2.1.302"
DEFAULT_PROPOSER_MODEL = "ExternalAPI-Physical-Design-deepseek-v4-1-flash-volcengine-public"
DEFAULT_PROPOSE_TIMEOUT = 5400
DEFAULT_POOL = "optimizer"
PROPOSER_ALLOWED_TOOLS = ("Read", "Glob", "Grep", "Agent", "Write", "Edit", "Bash")
SKILL_NAME = "meta-harness-alw"
SKILL_PATH = Path(__file__).with_name("mh_skill.md")
FORWARD_PORT = 8790  # inside the container's own network namespace (sandbox.FORWARD_PORT)
# scenarios/alw/prepare.py (23123b4): model slots and tool PATH of a development session.
MODEL_SLOTS = ("ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
               "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
               "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_AUTO_MODE_MODEL",
               "CLAUDE_CODE_BG_CLASSIFIER_MODEL")
TOOLS_PATH = ("/opt/analog-layout/python/bin:/opt/analog-layout/tools/bin:"
              "/opt/analog-layout/agent/bin")
PDK_PYTHONPATH = "/opt/analog-layout/pdks/sky130/python"
# In-container paths.
MNT_BIN, MNT_CLAUDE, MNT_FIXED = "/mh/bin", "/opt/mh-claude", "/opt/hb"
MNT_SOCK, MNT_HISTORY, MNT_TASKS = "/mh-sock", "/history", "/tasks"
MNT_MATERIALS, MNT_WORKSPACE = "/materials", "/workspace"
READY_NAME, PENDING_NAME, CANDIDATE_NAME = "READY", "pending_eval.json", "candidate_harness"

ProposerFn = Callable[[int, Path, Path], bool]

MH_START = """#!/bin/sh
# Meta-Harness proposer session start: model forwarder (socket -> 127.0.0.1), the
# development-session environment of scenarios/alw/prepare.py, then the command. No hb.
P=/opt/analog-layout/python/bin/python3.12; [ -x "$P" ] || P=$(command -v python3)
if [ -n "$MH_MODEL_SOCKET" ]; then
  "$P" "$(dirname "$0")/mh_forward.py" "$MH_MODEL_SOCKET" "$MH_FORWARD_PORT" &
  i=0
  while [ $i -lt 100 ]; do
    "$P" -c "import socket,sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), 1)" "$MH_FORWARD_PORT" 2>/dev/null && break
    i=$((i+1)); sleep 0.1
  done
fi
mkdir -p "$HOME" "$CLAUDE_CONFIG_DIR" "$HB_LOG_DIR" || exit 1
PATH="$PATH:%(tools)s"; export PATH
PYTHONPATH="%(pdk)s"; export PYTHONPATH
cd /workspace || exit 1
exec "$@"
"""


def skill_text() -> str:
    return SKILL_PATH.read_text()


def build_system_prompt(skill: str | None = None) -> str:
    """claude_wrapper.run: skill content injected as an appended system prompt."""
    content = skill if skill is not None else skill_text()
    return f"Follow these skill instructions:\n\n## Skill: {SKILL_NAME}\n{content}\n\n"


def render_task_prompt(iteration: int, tasks: Sequence[str], *, timeout_s: float | None = None,
                       history: str = MNT_HISTORY, workspace: str = MNT_WORKSPACE) -> str:
    """The per-iteration prompt (meta_harness.py::render_task_prompt, ALW paths)."""
    limit = f"{int(timeout_s // 60)} minutes" if timeout_s else "a fixed wall-clock limit"
    return (
        f"Run iteration {iteration} of the ALW harness evolution loop (Meta-Harness). "
        f"Start from the frontier best candidate (or any other past candidate) as the parent.\n\n"
        f"## Eval split: {len(tasks)} ALW practice tasks x 1 trial (all of them, every candidate)\n\n"
        f"Practice tasks: {', '.join(tasks)}.\n"
        f"Final scores come from unseen SKY130 analog layout tasks: improve the harness in "
        f"ways that generalize.\n\n"
        f"## Run directories\n"
        f"- `{history}/evolution_summary.jsonl` — past results\n"
        f"- `{history}/frontier_val.json` — frontier\n"
        f"- `{history}/candidates/` — every past candidate: harness/, scores.json, runs/<task>/\n"
        f"- `/tasks/<task>/` — public practice task files; `/materials/` — background\n"
        f"- Write the complete new harness folder to: `{workspace}/{CANDIDATE_NAME}/`\n"
        f"- Write pending_eval.json to: `{workspace}/{PENDING_NAME}` (\"iteration\": {iteration})\n"
        f"- Then, and only when everything is final: `touch {workspace}/{READY_NAME}`\n\n"
        f"This session ends after {limit}; deliver before that."
    )


def workspace_claude_md(iteration: int) -> str:
    return (f"# Meta-Harness proposer workspace (iteration {iteration})\n\n"
            f"Follow the skill in your system prompt (copy: `{MNT_WORKSPACE}/mh_skill.md`).\n"
            f"Deliver: `{MNT_WORKSPACE}/{CANDIDATE_NAME}/` (complete harness folder), "
            f"`{MNT_WORKSPACE}/{PENDING_NAME}`, then `touch {MNT_WORKSPACE}/{READY_NAME}`.\n"
            f"Before READY: `python3 {MNT_BIN}/mh_lint.py {MNT_WORKSPACE}/{CANDIDATE_NAME}` "
            f"must print `lint ok` (the outer loop's exact static check).\n"
            f"There is no `hb` command here; the outer loop evaluates your candidate.\n")


# --------------------------------------------------------------------------- read-only views
TASK_VISIBLE = ("instruction.md", "instruction.zh-CN.md", "task.toml", "environment")
_HB_REF = re.compile(r"`hb\s|\bhb (run|score|enter|status|deliver|ask|wait)\b|\bhb-host\b")
_HEADING = re.compile(r"^(#{1,6})\s")


def build_tasks_view(scenario: Any, tasks: Sequence[str], dst: str | Path) -> Path:
    """``/tasks``: each practice task's public files (cf. DevSession.prepare); never tests/."""
    dst = Path(dst)
    if dst.exists():
        mh_history._rmtree(dst)
    dst.mkdir(parents=True)
    for t in tasks:
        d = dst / t
        d.mkdir()
        src = scenario.tasks[t].files if scenario is not None else None
        if src is None:
            continue
        src = Path(src)
        for name in TASK_VISIBLE:
            p = src / name
            if p.is_dir() and not p.is_symlink():
                shutil.copytree(p, d / name, symlinks=True,
                                ignore=shutil.ignore_patterns("tests", "__pycache__"))
            elif p.is_file():
                shutil.copy2(p, d / name)
    return dst


def filter_markdown(text: str) -> str:
    """Drop sections whose heading names an ``hb`` command, and paragraphs/bullets using one."""
    out: list[str] = []
    skip_level = 0
    block: list[str] = []

    def flush() -> None:
        if block and not any(_HB_REF.search(line) for line in block):
            out.extend(block)
        block.clear()

    for line in text.splitlines():
        m = _HEADING.match(line)
        if m:
            flush()
            level = len(m.group(1))
            if skip_level and level > skip_level:
                continue
            skip_level = level if _HB_REF.search(line) else 0
            if not skip_level:
                out.append(line)
            continue
        if skip_level:
            continue
        if not line.strip():
            flush()
            out.append(line)
        elif re.match(r"^\s*([-*]|\d+\.)\s", line) and not line.startswith("  "):
            flush()
            block.append(line)
        else:
            block.append(line)
    flush()
    return "\n".join(out) + "\n"


def build_materials_view(src: str | Path | None, dst: str | Path) -> Path:
    """``/materials``: a copy of the researcher's materials without ``hb`` command docs."""
    dst = Path(dst)
    if dst.exists():
        mh_history._rmtree(dst)
    dst.mkdir(parents=True)
    (dst / "MH_NOTE.md").write_text(
        "Filtered for the Meta-Harness proposer: there are no hb commands in this sandbox; "
        "documentation of them was removed. Run records of the starting harness are also "
        "under /history/candidates/cand_000_v0/runs/.\n")
    if src is None or not Path(src).is_dir():
        return dst
    shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("tests", "__pycache__"))
    for p in sorted(dst.rglob("*.md")):
        if p.name == "MH_NOTE.md" or not p.is_file():
            continue
        os.chmod(p, 0o644)
        os.chmod(p.parent, 0o755)
        p.write_text(filter_markdown(p.read_text(errors="replace")))
    for dirpath, _, filenames in os.walk(dst):
        os.chmod(dirpath, 0o755)
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                os.chmod(fp, os.lstat(fp).st_mode | 0o444)
    return dst


# --------------------------------------------------------------------------- stream logging
def _tool_arg(inp: dict) -> str:
    arg = inp.get("file_path") or inp.get("pattern") or ""
    for k in ("command", "description", "prompt"):
        if not arg and k in inp:
            arg = str(inp[k])[:120]
    return str(arg).replace("\n", " ").strip()


def parse_stream(stdout_text: str) -> dict:
    """claude_wrapper.parse_stream_events: text, tool calls, token usage, session id."""
    events, texts, calls, by_id = [], [], [], {}
    usage = {"input_tokens": 0, "output_tokens": 0}
    session_id, cost = "", 0.0
    for line in stdout_text.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        events.append(ev)
        et = ev.get("type")
        if et == "assistant":
            msg = ev.get("message") or {}
            u = msg.get("usage") or {}
            for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                      "cache_read_input_tokens"):
                if isinstance(u.get(k), int):
                    usage[k] = usage.get(k, 0) + u[k]
            for b in msg.get("content") or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    texts.append(b.get("text", ""))
                elif b.get("type") == "tool_use":
                    tc = {"name": b.get("name"), "id": b.get("id", ""),
                          "input": b.get("input") or {}, "output": "", "is_error": False}
                    calls.append(tc)
                    by_id[tc["id"]] = tc
        elif et == "user":
            for b in (ev.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    tc = by_id.get(b.get("tool_use_id", ""))
                    if tc is not None:
                        tc["output"] = str(b.get("content", ""))
                        tc["is_error"] = bool(b.get("is_error", False))
        elif et == "result":
            session_id = ev.get("session_id", "") or session_id
            cost = ev.get("total_cost_usd", 0.0) or 0.0
            ru = ev.get("usage") or {}
            for k in ("input_tokens", "output_tokens"):
                if isinstance(ru.get(k), int):
                    usage[k] = ru[k]
    return {"events": events, "text": "".join(texts), "tool_calls": calls,
            "token_usage": usage, "session_id": session_id, "cost_usd": cost}


def log_session(parsed: dict, log_dir: Path, *, prompt: str, command: list[str], model: str,
                exit_code: int | None, seconds: float, stderr: str = "",
                extra: dict | None = None) -> Path:
    """claude_wrapper.log_session: meta.json, response.md, events.jsonl, tools/NNN_Name.txt."""
    log_dir.mkdir(parents=True, exist_ok=True)
    calls = parsed["tool_calls"]
    meta = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "prompt": prompt, "model": model, "session_id": parsed["session_id"],
            "exit_code": exit_code, "duration_seconds": round(seconds, 2),
            "cost_usd": parsed["cost_usd"], "token_usage": parsed["token_usage"],
            "command": command, "n_tool_calls": len(calls),
            "tool_summary": [f"{c['name']}({'ERR ' if c['is_error'] else ''}"
                             f"{_tool_arg(c['input'])})" for c in calls]}
    if stderr:
        meta["stderr"] = stderr[-20000:]
    meta.update(extra or {})
    (log_dir / "meta.json").write_text(json.dumps(meta, indent=2, default=str))
    if parsed["text"]:
        (log_dir / "response.md").write_text(parsed["text"])
    if parsed["events"]:
        (log_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(e, default=str) for e in parsed["events"]) + "\n")
    if calls:
        tools = log_dir / "tools"
        tools.mkdir(exist_ok=True)
        for i, c in enumerate(calls, 1):
            parts = [f"{c['name']}: {c['input'].get('file_path', '')}"
                     + (" [ERROR]" if c["is_error"] else ""), ""]
            for k, v in c["input"].items():
                if k != "file_path":
                    val = str(v)
                    parts += ([f"{k}:", val, ""] if "\n" in val or len(val) > 80
                              else [f"{k}: {val}"])
            if c["output"]:
                parts += ["", "--- output ---", c["output"]]
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(c["name"]))[:40]
            (tools / f"{i:03d}_{name}.txt").write_text("\n".join(parts))
    return log_dir


# --------------------------------------------------------------------------- the session
@dataclass
class ProposerConfig:
    image: str = DEFAULT_IMAGE
    model: str = DEFAULT_PROPOSER_MODEL
    timeout_s: float = DEFAULT_PROPOSE_TIMEOUT
    effort: str = "max"
    max_output_tokens: int = 128000
    pool: str = DEFAULT_POOL
    memory: str | None = "16g"
    cpus: float | None = 4
    pids_limit: int | None = None
    docker: str = "docker"
    allowed_tools: tuple = PROPOSER_ALLOWED_TOOLS


@dataclass
class ProposalResult:
    iteration: int
    workspace: Path
    ready: bool = False
    pending: dict | None = None
    candidate_dir: Path | None = None
    exit_code: int | None = None
    timed_out: bool = False
    seconds: float = 0.0
    usage: dict | None = None
    log_dir: Path | None = None
    error: str | None = None
    problems: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """READY present, pending_eval.json valid and a candidate folder delivered."""
        return self.ready and self.pending is not None and self.candidate_dir is not None

    def to_dict(self) -> dict:
        return {"iteration": self.iteration, "workspace": str(self.workspace),
                "ready": self.ready, "pending": self.pending, "ok": self.ok,
                "candidate_dir": str(self.candidate_dir) if self.candidate_dir else None,
                "exit_code": self.exit_code, "timed_out": self.timed_out,
                "seconds": round(self.seconds, 1), "usage": self.usage,
                "log_dir": str(self.log_dir) if self.log_dir else None,
                "error": self.error, "problems": list(self.problems)}


def read_delivery(workspace: Path, iteration: int) -> tuple[bool, dict | None, Path | None, list]:
    """Check READY, pending_eval.json (flat or upstream ``candidates`` list) and the folder."""
    problems: list[str] = []
    ready = (workspace / READY_NAME).exists()
    if not ready:
        problems.append(f"{READY_NAME} missing")
    pending = None
    pp = workspace / PENDING_NAME
    if pp.is_file():
        try:
            obj = json.loads(pp.read_text())
        except ValueError as e:
            obj = None
            problems.append(f"{PENDING_NAME} is not JSON: {e}")
        if isinstance(obj, dict) and isinstance(obj.get("candidates"), list) and obj["candidates"]:
            first = obj["candidates"][0]
            obj = {**first, "iteration": obj.get("iteration", first.get("iteration"))}
        if isinstance(obj, dict) and str(obj.get("name") or "").strip():
            pending = {k: obj.get(k) for k in ("iteration", "name", "parent", "hypothesis",
                                               "changes", "expected_efficiency")}
            pending["name"] = mh_history.slugify(obj["name"])
            pending["iteration_reported"] = obj.get("iteration")
            pending["iteration"] = iteration
        elif obj is not None:
            problems.append(f"{PENDING_NAME} has no candidate name")
    else:
        problems.append(f"{PENDING_NAME} missing")
    cand = workspace / CANDIDATE_NAME
    if not cand.is_dir() or cand.is_symlink():
        problems.append(f"{CANDIDATE_NAME}/ missing")
        cand = None
    return ready, pending, cand, problems


# --------------------------------------------------------------------------- claude command
CORE_FLAGS = ("--dangerously-skip-permissions", "-p", "--output-format", "--verbose", "--model",
              "--append-system-prompt", "--effort")
OPTIONAL_FLAGS = ("--setting-sources", "--tools", "--allowedTools", "--disable-slash-commands",
                  "--strict-mcp-config")


def build_claude_args(prompt: str, system_prompt: str, cfg: ProposerConfig,
                      supported: set[str] | None = None) -> list[str]:
    """claude_wrapper.build_command (minus --plugin-dir: the session HOME is fresh/empty).

    ``supported``: flags found in ``claude --help`` of the image; optional flags missing
    there are left out instead of crashing the session. None keeps all.
    """
    def ok(flag: str) -> bool:
        return supported is None or flag in supported

    tools = list(cfg.allowed_tools)
    args = ["--dangerously-skip-permissions", "-p", prompt, "--output-format", "stream-json",
            "--verbose", "--model", cfg.model]
    if ok("--setting-sources"):
        args += ["--setting-sources", ""]
    if tools and ok("--tools"):
        args += ["--tools", ",".join(tools)]
    if tools and ok("--allowedTools"):
        args += ["--allowedTools", *tools]
    if ok("--disable-slash-commands"):
        args.append("--disable-slash-commands")
    if ok("--strict-mcp-config"):
        args.append("--strict-mcp-config")
    args += ["--append-system-prompt", system_prompt, "--effort", cfg.effort]
    return args


def probe_claude_flags(cfg: ProposerConfig, timeout: float = 180) -> set[str] | None:
    """Flags listed by ``claude --help`` in the image (no network); None if unknown."""
    try:
        p = subprocess.run([cfg.docker, "run", "--rm", "--network", "none", "--entrypoint",
                            "/opt/claude-code/bin/claude", cfg.image, "--help"],
                           capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = p.stdout + p.stderr
    if p.returncode != 0 or "--" not in text:
        return None
    found = set(re.findall(r"(?<![\w-])(--[A-Za-z][\w-]*|-p)\b", text))
    return found | set(CORE_FLAGS)


def install_session_bin(dst: Path) -> Path:
    """mh-start, harness_builder's standalone socket forwarder and the outer loop's exact
    static lint (``mh_lint.py`` = ``alw_ext/lint_harness.py``, standard library only, the
    analog of upstream's import check); deliberately no ``hb``."""
    from harness_builder import forward  # 23123b4: standard-library-only script

    dst.mkdir(parents=True, exist_ok=True)
    (dst / "mh-start").write_text(MH_START % {"tools": TOOLS_PATH, "pdk": PDK_PYTHONPATH})
    (dst / "mh-start").chmod(0o755)
    shutil.copy(forward.__file__, dst / "mh_forward.py")
    shutil.copy(Path(__file__).with_name("lint_harness.py"), dst / "mh_lint.py")
    return dst


def scenario_claude_wrapper(scenario: Any) -> Path | None:
    """``scenarios/alw/container`` (``claude`` + ``claude_guard.py``) of the loaded scenario."""
    if scenario is None:
        return None
    d = Path(scenario.root) / "container"
    return d if (d / "claude").is_file() and (d / "claude_guard.py").is_file() else None


class MHProposer:
    """Runs one stateless proposer session per iteration and checks its delivery."""

    def __init__(self, *, root: str | Path, history_dir: str | Path, tasks: Sequence[str],
                 tasks_view: str | Path | None = None, materials_view: str | Path | None = None,
                 claude_wrapper_dir: str | Path | None = None, gateway: Any = None,
                 config: ProposerConfig | None = None, proposer_fn: ProposerFn | None = None,
                 hidden_env: Sequence[str] = ("SSAP_UPSTREAM_KEY",)):
        self.root = Path(root)
        self.history_dir = Path(history_dir)
        self.tasks = tuple(tasks)
        self.tasks_view = Path(tasks_view) if tasks_view else None
        self.materials_view = Path(materials_view) if materials_view else None
        self.claude_wrapper_dir = Path(claude_wrapper_dir) if claude_wrapper_dir else None
        self.gateway = gateway
        self.config = config or ProposerConfig()
        self.proposer_fn = proposer_fn
        self.hidden_env = tuple(hidden_env)
        self._flags: set[str] | None = None
        self._probed = False
        self.root.mkdir(parents=True, exist_ok=True)

    # -- per-iteration directories -------------------------------------------------
    def workspace(self, iteration: int) -> Path:
        return self.root / "workspaces" / f"iter{iteration:03d}"

    def session_dir(self, iteration: int) -> Path:
        return self.root / "sessions" / f"iter{iteration:03d}"

    def prepare_workspace(self, iteration: int) -> Path:
        ws = self.workspace(iteration)
        if ws.exists():
            mh_history._rmtree(ws)
        ws.mkdir(parents=True)
        (ws / "CLAUDE.md").write_text(workspace_claude_md(iteration))
        shutil.copy(SKILL_PATH, ws / "mh_skill.md")
        (ws / ".home").mkdir()
        return ws

    # -- one iteration -------------------------------------------------------------
    def propose(self, iteration: int, timeout_s: float | None = None) -> ProposalResult:
        timeout = float(timeout_s if timeout_s is not None else self.config.timeout_s)
        ws = self.prepare_workspace(iteration)
        res = ProposalResult(iteration=iteration, workspace=ws)
        sess = self.session_dir(iteration)
        if sess.exists():
            mh_history._rmtree(sess)
        sess.mkdir(parents=True)
        res.log_dir = sess
        t0 = time.monotonic()
        try:
            if self.proposer_fn is not None:
                ok = self.proposer_fn(iteration, self.history_dir, ws)
                res.exit_code = 0 if ok else 1
            else:
                self._run_container(iteration, ws, sess, timeout, res)
        except Exception as e:  # a failed session is a failed iteration, not a crash
            res.error = repr(e)
        res.seconds = time.monotonic() - t0
        res.ready, res.pending, res.candidate_dir, res.problems = read_delivery(ws, iteration)
        (sess / "result.json").write_text(json.dumps(res.to_dict(), indent=2, default=str))
        return res

    def _supported_flags(self) -> set[str] | None:
        if not self._probed:
            self._flags, self._probed = probe_claude_flags(self.config), True
        return self._flags

    def _run_container(self, iteration: int, ws: Path, sess: Path, timeout: float,
                       res: ProposalResult) -> None:
        from harness_builder.scenario import call  # process-group run with timeout (23123b4)

        cfg, gw = self.config, self.gateway
        if gw is None:
            raise RuntimeError("a Gateway is needed for a container proposer session")
        if self.claude_wrapper_dir is None:
            raise RuntimeError("scenarios/alw/container (claude wrapper) not found")
        bin_dir = install_session_bin(self.root / "bin")
        fixed = sess / "fixed"
        fixed.mkdir()
        (fixed / "fixed.json").write_text(json.dumps(
            {"agent_seconds": timeout, "real_claude": "/opt/claude-code/bin/claude",
             "settings": {"reasoning_effort": cfg.effort,
                          "max_output_tokens": str(cfg.max_output_tokens)}}, indent=1))
        prompt, system = render_task_prompt(iteration, self.tasks, timeout_s=timeout), \
            build_system_prompt()
        args = build_claude_args(prompt, system, cfg, self._supported_flags())
        sock_dir = Path(tempfile.mkdtemp(prefix="mh-sock-"))
        name = f"mh-proposer-{iteration:03d}-{uuid.uuid4().hex[:8]}"
        key = None
        t0 = time.monotonic()
        gw.start_unix(sock_dir / "model.sock")
        try:
            key = gw.issue(f"optimizer/mh_proposer_iter{iteration:03d}", cfg.pool, cfg.model)
            inside = self._inside_env(key)
            argv = self._docker_argv(name, bin_dir, fixed, sock_dir, ws, sorted(inside), args)
            client_env = {k: v for k, v in os.environ.items()
                          if not k.startswith("HB_") and k not in self.hidden_env}
            client_env.update(inside)
            (sess / "docker_argv.json").write_text(json.dumps(
                [f"<{len(a)} chars>" if a in (prompt, system) else a for a in argv], indent=1))
            (sess / "prompt.md").write_text(prompt)
            (sess / "system_prompt.md").write_text(system)
            r = call(argv, cwd=ws, env=client_env, logs=sess, name="proposer", timeout=timeout)
            res.exit_code, res.timed_out = r.exit_code, r.timed_out
        finally:
            subprocess.run([cfg.docker, "rm", "-f", name], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            if key is not None:
                res.usage = gw.close(key)
            gw.stop_unix()
            mh_history._rmtree(sock_dir)
            out = sess / "proposer.stdout"
            err = sess / "proposer.stderr"
            parsed = parse_stream(out.read_text(errors="replace") if out.is_file() else "")
            log_session(parsed, sess / "claude_session", prompt=prompt,
                        command=["claude", *[a if len(a) < 400 else a[:200] + "..." for a in args]],
                        model=cfg.model, exit_code=res.exit_code,
                        seconds=time.monotonic() - t0,
                        stderr=err.read_text(errors="replace") if err.is_file() else "",
                        extra={"gateway_usage": res.usage, "timed_out": res.timed_out,
                               "iteration": iteration, "container": name})

    def _inside_env(self, key: str) -> dict:
        """The development-session environment of scenarios/alw/prepare.py (DEVELOPER)."""
        cfg = self.config
        no_proxy = "127.0.0.1,localhost"
        env = {slot: cfg.model for slot in MODEL_SLOTS}
        env.update({
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{FORWARD_PORT}",
            "ANTHROPIC_API_KEY": key,
            "DISABLE_NON_ESSENTIAL_MODEL_CALLS": "1", "CLAUDE_CODE_TWO_STAGE_CLASSIFIER": "false",
            "API_TIMEOUT_MS": "3000000", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(cfg.max_output_tokens),
            "NO_PROXY": no_proxy, "no_proxy": no_proxy,
            "HOME": f"{MNT_WORKSPACE}/.home",
            "CLAUDE_CONFIG_DIR": f"{MNT_WORKSPACE}/.home/.claude",
            "HB_LOG_DIR": f"{MNT_WORKSPACE}/.mh_logs",  # claude_guard.py launch log
            "MH_MODEL_SOCKET": f"{MNT_SOCK}/model.sock", "MH_FORWARD_PORT": str(FORWARD_PORT),
            "IS_SANDBOX": "1",  # bypass-permissions is allowed in this air-gapped sandbox
        })
        return env

    def _docker_argv(self, name: str, bin_dir: Path, fixed: Path, sock_dir: Path, ws: Path,
                     env_names: list[str], claude_args: list[str]) -> list[str]:
        """sandbox.ContainerSandbox.docker_argv with the Meta-Harness mounts (no hb, no ops)."""
        cfg = self.config
        argv = [cfg.docker, "run", "--rm", "--init", "--name", name, "--network", "none",
                "--user", f"{os.getuid()}:{os.getgid()}", "--label", f"mh.proposer={name}"]
        if cfg.memory:
            argv += ["--memory", str(cfg.memory)]
        if cfg.cpus:
            argv += ["--cpus", str(cfg.cpus)]
        if cfg.pids_limit:
            argv += ["--pids-limit", str(cfg.pids_limit)]
        mounts = [(bin_dir, MNT_BIN, "ro"), (self.claude_wrapper_dir, MNT_CLAUDE, "ro"),
                  (fixed, MNT_FIXED, "ro"), (sock_dir, MNT_SOCK, "rw"),
                  (self.history_dir, MNT_HISTORY, "ro"), (ws, MNT_WORKSPACE, "rw")]
        if self.tasks_view is not None:
            mounts.append((self.tasks_view, MNT_TASKS, "ro"))
        if self.materials_view is not None:
            mounts.append((self.materials_view, MNT_MATERIALS, "ro"))
        for host, inside, mode in mounts:
            argv += ["-v", f"{Path(host).resolve()}:{inside}:{mode}"]
        argv += ["-w", MNT_WORKSPACE]
        for k in env_names:  # values travel in the docker client's environment, not in argv
            argv += ["-e", k]
        argv += ["--entrypoint", "sh", cfg.image, f"{MNT_BIN}/mh-start",
                 f"{MNT_CLAUDE}/claude", *claude_args]
        return argv
