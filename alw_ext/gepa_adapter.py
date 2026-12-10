"""GEPA adapter and Gateway-metered reflection LM for AnalogLayoutWorld (Claude v0).

Connects unmodified upstream ``gepa.optimize`` to ``harness_builder`` commit ``23123b4``:
- Optimizes single component ``{"CLAUDE.md": ...}`` layered onto an exact copy of Claude ``v0``
  (keeping ``start``, ``MANIFEST.md``, ``settings.json``, and ``bin/`` byte-identical).
- Delegates every evaluation (including ``capture_traces=True`` parent minibatch evaluations)
  through ``ALWEvalHarness``'s persistent ``(candidate_hash, task_id)`` disk cache so ``v0``
  and accepted Pareto candidates hit cache in 0 seconds with zero duplicate Docker runs.
- Routes reflection LM calls through the same ``harness_builder.gateway.Gateway`` using the
  Anthropic Messages wire format (``POST /v1/messages``, ``thinking={"type": "enabled"}``,
  ``output_config={"effort": "max"}``).
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import logging
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_VENDORED_GEPA_SRC = _REPO_ROOT / "third_party" / "gepa" / "src"


def ensure_vendored_gepa_on_path() -> Path | None:
    """Prepend ``<repo_root>/third_party/gepa/src`` to ``sys.path`` if ``gepa`` is not yet importable."""
    if "gepa" in sys.modules:
        return None
    try:
        spec = importlib.util.find_spec("gepa")
    except (ModuleNotFoundError, ValueError):
        spec = None
    if spec is not None:
        return None
    if _VENDORED_GEPA_SRC.is_dir():
        src_str = str(_VENDORED_GEPA_SRC)
        if src_str not in sys.path:
            sys.path.insert(0, src_str)
        return _VENDORED_GEPA_SRC
    return None


ensure_vendored_gepa_on_path()

from gepa.core.adapter import EvaluationBatch, GEPAAdapter  # noqa: E402
from gepa.lm import LMOutput  # noqa: E402

from . import DEFAULT_EXPECTED_RESPONSE_MODEL
from .lint_harness import lint_candidate_dir

logger = logging.getLogger(__name__)

DEFAULT_SOLVER_MODEL = "ExternalAPI-Physical-Design-deepseek-v4-1-flash-volcengine-public"
DEFAULT_REFLECTION_OWNER = "optimizer/gepa_reflection"
DEFAULT_REFLECTION_POOL = "dev"
DEFAULT_REFLECTION_EFFORT = "max"
DEFAULT_REFLECTION_MAX_TOKENS = 128000
DEFAULT_MAX_CONSECUTIVE_REFLECTION_FAILURES = 5
REFLECTION_PROBE_PROMPT = "Solve startup reflection connectivity check: reply with OK."
TASK_GOAL_MAX_CHARS = 3000


class ReflectionProbeError(RuntimeError):
    """Raised when the fail-fast startup reflection probe fails."""


def _resolve_gateway_host_url(gateway: Any, base_url: str | None = None) -> str:
    """Resolve a host-reachable HTTP(S) base URL for a running ``Gateway``.

    In ``23123b4``, ``scenarios/alw/scenario.json`` sets ``url_host="host.docker.internal"``
    for container access while listening on ``0.0.0.0``. From the host Python process,
    ``127.0.0.1:<port>`` avoids missing ``host.docker.internal`` in ``/etc/hosts``.
    """
    if base_url:
        return base_url.rstrip("/")
    server = getattr(gateway, "_server", None)
    listen_host = getattr(gateway, "listen_host", "")
    if server is not None and listen_host in ("", "0.0.0.0", "127.0.0.1", "localhost"):
        return f"http://127.0.0.1:{server.server_address[1]}"
    raw_url = str(gateway.url).rstrip("/")
    parsed = urllib.parse.urlsplit(raw_url)
    if parsed.hostname == "host.docker.internal":
        try:
            socket.gethostbyname("host.docker.internal")
        except OSError:
            port_part = f":{parsed.port}" if parsed.port else ""
            return f"{parsed.scheme}://127.0.0.1{port_part}"
    return raw_url


def _normalize_messages(
    prompt: str | list[dict[str, Any]],
) -> tuple[str | None, list[dict[str, Any]]]:
    if isinstance(prompt, str):
        return None, [{"role": "user", "content": prompt}]
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []
    for item in prompt:
        role = str(item.get("role", "user"))
        content = item.get("content", "")
        if role == "system":
            system_parts.append(content if isinstance(content, str) else json.dumps(content))
        else:
            messages.append({"role": role, "content": content})
    system_text = "\n\n".join(p for p in system_parts if p) or None
    if not messages:
        messages = [{"role": "user", "content": system_text or ""}]
        system_text = None
    return system_text, messages


def _parse_anthropic_json(data: bytes) -> tuple[str, str | None]:
    obj = json.loads(data.decode("utf-8", errors="replace"))
    if not isinstance(obj, dict):
        raise ValueError("reflection response is not a JSON object")
    if isinstance(obj.get("content"), list):
        texts = [
            str(block.get("text", ""))
            for block in obj["content"]
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "".join(texts), obj.get("stop_reason")
    if isinstance(obj.get("choices"), list) and obj["choices"]:
        choice = obj["choices"][0] or {}
        msg = choice.get("message") or {}
        return str(msg.get("content") or ""), choice.get("finish_reason")
    raise ValueError(f"unrecognized reflection response schema: keys={sorted(obj.keys())}")


def _parse_anthropic_sse(data: bytes) -> tuple[str, str | None]:
    texts: list[str] = []
    block_types: dict[int, str] = {}
    stop_reason: str | None = None
    for raw_line in data.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            ev = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "message_start" and isinstance(ev.get("message"), dict):
            for block in ev["message"].get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                    texts.append(str(block["text"]))
        elif etype == "content_block_start":
            idx = int(ev.get("index", 0))
            cb = ev.get("content_block") if isinstance(ev.get("content_block"), dict) else {}
            btype = str(cb.get("type", "text"))
            block_types[idx] = btype
            if btype == "text" and cb.get("text"):
                texts.append(str(cb["text"]))
        elif etype == "content_block_delta":
            idx = int(ev.get("index", 0))
            delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else {}
            dtype = delta.get("type")
            if dtype == "text_delta" or (
                dtype is None and "text" in delta and block_types.get(idx, "text") == "text"
            ):
                texts.append(str(delta.get("text", "")))
        elif etype == "message_delta":
            delta = ev.get("delta") if isinstance(ev.get("delta"), dict) else {}
            if isinstance(delta.get("stop_reason"), str):
                stop_reason = delta["stop_reason"]
        elif isinstance(ev.get("choices"), list) and ev["choices"]:
            c0 = ev["choices"][0] or {}
            d0 = c0.get("delta") or {}
            if d0.get("content"):
                texts.append(str(d0["content"]))
            if isinstance(c0.get("finish_reason"), str):
                stop_reason = c0["finish_reason"]
    return "".join(texts), stop_reason


class GatewayReflectionLM:
    """Reflection LM callable routing every prompt through ``harness_builder.gateway.Gateway``.

    Conforms to GEPA's ``LanguageModel`` protocol ``(str | list[dict]) -> str`` and exposes
    ``total_cost``, ``total_tokens_in``, and ``total_tokens_out`` from real Gateway accounting.
    """

    def __init__(
        self,
        gateway: Any,
        *,
        model: str = DEFAULT_SOLVER_MODEL,
        pool: str = DEFAULT_REFLECTION_POOL,
        owner: str = DEFAULT_REFLECTION_OWNER,
        effort: str | None = DEFAULT_REFLECTION_EFFORT,
        thinking_enabled: bool = True,
        max_tokens: int = DEFAULT_REFLECTION_MAX_TOKENS,
        stream: bool = True,
        anthropic_version: str = "2023-06-01",
        path: str = "/v1/messages",
        timeout: float = 600.0,
        max_retries: int = 10,
        retry_backoff_seconds: float = 2.0,
        max_retry_backoff_seconds: float = 120.0,
        max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_REFLECTION_FAILURES,
        expected_response_model: str | None = DEFAULT_EXPECTED_RESPONSE_MODEL,
        base_url: str | None = None,
        on_drift: Callable[[Any], None] | None = None,
        on_broken: Callable[[Exception], None] | None = None,
    ) -> None:
        self.gateway = gateway
        self.model = model
        self.pool = pool
        self.owner = owner
        self.effort = effort
        self.thinking_enabled = thinking_enabled
        self.max_tokens = int(max_tokens)
        self.stream = bool(stream)
        self.anthropic_version = anthropic_version
        self.path = path if path.startswith("/") else "/" + path
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_seconds = float(retry_backoff_seconds)
        self.max_retry_backoff_seconds = float(max_retry_backoff_seconds)
        self.max_consecutive_failures = max(0, int(max_consecutive_failures))
        self.expected_response_model = expected_response_model
        self._base_url_override = base_url
        self._on_drift = on_drift
        self._on_broken = on_broken
        self.drift_error: Any | None = None
        self.consecutive_failures: int = 0
        self.reflection_broken: bool = False
        self.last_error: Exception | None = None

        self._lock = threading.Lock()
        self._total_tokens_in = 0
        self._total_tokens_out = 0
        self._total_requests = 0
        self._usage_history: list[dict[str, Any]] = []

    @property
    def total_cost(self) -> float:
        return 0.0

    @property
    def total_tokens_in(self) -> int:
        return self._total_tokens_in

    @property
    def total_tokens_out(self) -> int:
        return self._total_tokens_out

    @property
    def total_requests(self) -> int:
        return self._total_requests

    @property
    def usage_history(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._usage_history)

    def _check_response_models(self, usage: Mapping[str, Any]) -> None:
        if not self.expected_response_model or not usage.get("requests"):
            return
        models = list(usage.get("response_models") or [])
        if not models:
            logger.warning(
                "Gateway recorded no response_models for reflection HTTP 200 (owner=%s)",
                self.owner,
            )
            return
        unexpected = [m for m in models if m != self.expected_response_model]
        if unexpected:
            from .common_eval import ModelDriftError

            err = ModelDriftError(
                f"Model drift detected in GEPA reflection response: expected "
                f"{self.expected_response_model!r}, observed {models!r}",
                details=[{"owner": self.owner, "response_models": models, "expected": self.expected_response_model}],
            )
            self.drift_error = err
            if self._on_drift is not None:
                self._on_drift(err)
            raise err

    def _record_usage(self, usage: dict[str, Any]) -> None:
        tok_in = (
            int(usage.get("input_tokens", 0))
            + int(usage.get("cache_read_tokens", 0))
            + int(usage.get("cache_write_tokens", 0))
        )
        tok_out = int(usage.get("output_tokens", 0))
        reqs = int(usage.get("requests", 0))
        with self._lock:
            self._total_tokens_in += tok_in
            self._total_tokens_out += tok_out
            self._total_requests += reqs
            self._usage_history.append(dict(usage))

    def _single_request(self, body_bytes: bytes) -> LMOutput:
        host_url = _resolve_gateway_host_url(self.gateway, self._base_url_override)
        parsed = urllib.parse.urlsplit(host_url)
        conn_cls = (
            http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        )
        target_path = parsed.path.rstrip("/") + self.path
        # No artificial request/token caps on credential — Gateway purely meters usage.
        key = self.gateway.issue(self.owner, self.pool, self.model, None)
        usage: dict[str, Any] = {}
        try:
            headers = {
                "content-type": "application/json",
                "x-api-key": key,
                "anthropic-version": self.anthropic_version,
            }
            conn = conn_cls(parsed.hostname, parsed.port, timeout=self.timeout)
            try:
                conn.request("POST", target_path, body=body_bytes, headers=headers)
                resp = conn.getresponse()
                status = resp.status
                ctype = (resp.getheader("content-type") or "").lower()
                raw = resp.read()
            finally:
                conn.close()
        finally:
            usage = self.gateway.close(key)
            self._record_usage(usage)

        if status != 200:
            snippet = raw.decode("utf-8", errors="replace")[:600]
            err = RuntimeError(f"Gateway reflection HTTP {status}: {snippet}")
            setattr(err, "http_status", status)
            raise err

        self._check_response_models(usage)

        if "text/event-stream" in ctype:
            text, stop_reason = _parse_anthropic_sse(raw)
        else:
            text, stop_reason = _parse_anthropic_json(raw)
        return LMOutput(text, finish_reason=stop_reason)

    def __call__(self, prompt: str | list[dict[str, Any]]) -> str:
        with self._lock:
            if self.drift_error is not None:
                raise self.drift_error
            if self.reflection_broken:
                raise self.last_error or RuntimeError("reflection circuit breaker is open")

        system_text, messages = _normalize_messages(prompt)
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": messages,
            "stream": self.stream,
        }
        if system_text:
            payload["system"] = system_text
        if self.thinking_enabled:
            payload["thinking"] = {"type": "enabled"}
        if self.effort:
            payload["output_config"] = {"effort": self.effort}
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        last_exc: Exception | None = None
        try:
            for attempt in range(self.max_retries + 1):
                try:
                    out = self._single_request(body_bytes)
                    with self._lock:
                        self.consecutive_failures = 0
                    return out
                except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
                    last_exc = exc
                except RuntimeError as exc:
                    status = getattr(exc, "http_status", None)
                    if not (
                        status in (408, 429)
                        or (isinstance(status, int) and status >= 500)
                    ):
                        raise
                    last_exc = exc
                if attempt < self.max_retries:
                    delay = min(
                        self.max_retry_backoff_seconds,
                        self.retry_backoff_seconds * (2**attempt),
                    )
                    time.sleep(delay)
            assert last_exc is not None
            raise last_exc
        except Exception as exc:
            tripped = False
            with self._lock:
                self.consecutive_failures += 1
                self.last_error = exc
                if (
                    self.max_consecutive_failures > 0
                    and self.consecutive_failures >= self.max_consecutive_failures
                    and self.drift_error is None
                ):
                    self.reflection_broken = True
                    tripped = True
            if tripped and self._on_broken is not None:
                self._on_broken(exc)
            raise

    def probe(self) -> str:
        """Send one tiny reflection call with production wire settings to fail fast on bad config."""
        try:
            text = self(REFLECTION_PROBE_PROMPT)
        except Exception as exc:
            if self.drift_error is not None:
                raise
            raise ReflectionProbeError(
                f"GEPA reflection startup probe failed (model={self.model!r}): {exc}"
            ) from exc
        if not str(text).strip():
            raise ReflectionProbeError(
                f"GEPA reflection startup probe returned empty response (model={self.model!r})"
            )
        return str(text)


def _remove_readonly_tree(path: Path) -> None:
    for dirpath, _, filenames in os.walk(path):
        try:
            os.chmod(dirpath, 0o700)
        except OSError:
            pass
        for fname in filenames:
            fp = os.path.join(dirpath, fname)
            try:
                if not os.path.islink(fp):
                    os.chmod(fp, 0o600)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def _materialize_v0_with_claude_md(v0_dir: Path, claude_md_text: str, dst_dir: Path) -> Path:
    """Copy ``v0_dir`` to ``dst_dir`` keeping every file/mode identical except ``CLAUDE.md``."""
    shutil.copytree(
        v0_dir,
        dst_dir,
        symlinks=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for dirpath, _, _ in os.walk(dst_dir):
        try:
            st = os.lstat(dirpath).st_mode
            if not stat.S_ISLNK(st):
                os.chmod(dirpath, stat.S_IMODE(st) | 0o200)
        except OSError:
            pass
    cm = dst_dir / "CLAUDE.md"
    if cm.is_symlink():
        cm.unlink()
    elif cm.exists():
        os.chmod(cm, (stat.S_IMODE(cm.lstat().st_mode) & ~0o111) | 0o200)
    cm.write_bytes(claude_md_text.encode("utf-8"))
    os.chmod(cm, 0o644)
    return dst_dir


def _load_public_task_goal(
    task_id: str,
    *,
    scenario: Any | None = None,
    task_dirs: Mapping[str, str | Path] | None = None,
    max_chars: int = TASK_GOAL_MAX_CHARS,
) -> str:
    """Read ONLY ``<public_task_dir>/instruction.md`` (never touching ``tests/``)."""
    task_dir: Path | None = None
    if task_dirs and task_id in task_dirs:
        task_dir = Path(task_dirs[task_id])
    elif scenario is not None:
        tasks_map = getattr(scenario, "tasks", None)
        if isinstance(tasks_map, Mapping) and task_id in tasks_map:
            files = getattr(tasks_map[task_id], "files", None)
            if files is not None:
                task_dir = Path(files)
        if task_dir is None and getattr(scenario, "root", None) is not None:
            cand = Path(scenario.root) / "tasks" / task_id
            if cand.is_dir():
                task_dir = cand

    if task_dir is None or not task_dir.is_dir():
        return "(public instruction.md unavailable)"
    inst = task_dir / "instruction.md"
    if "tests" in inst.relative_to(task_dir).parts or inst.is_symlink() or not inst.is_file():
        return "(public instruction.md unavailable)"
    try:
        text = inst.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "(public instruction.md unavailable)"
    if not text:
        return "(empty instruction.md)"
    if len(text) > max_chars:
        return text[: max_chars - 15].rstrip() + "\n...[truncated]"
    return text


class ALWGEPAAdapter(GEPAAdapter[Any, dict[str, Any], dict[str, Any]]):
    """GEPA adapter evaluating ``{"CLAUDE.md": ...}`` overlays on Claude ``v0``."""

    propose_new_texts = None

    def __init__(
        self,
        eval_harness: Any,
        v0_dir: str | Path,
        *,
        scenario: Any | None = None,
        run_dir: str | Path | None = None,
        component_name: str = "CLAUDE.md",
        task_goal_max_chars: int = TASK_GOAL_MAX_CHARS,
        task_dirs: Mapping[str, str | Path] | None = None,
    ) -> None:
        self.eval_harness = eval_harness
        self.v0_dir = Path(v0_dir).resolve()
        if not self.v0_dir.is_dir():
            raise FileNotFoundError(f"v0_dir not found: {self.v0_dir}")
        self.scenario = scenario if scenario is not None else getattr(eval_harness, "scenario", None)
        self.run_dir = Path(run_dir) if run_dir is not None else None
        self.component_name = component_name
        self.task_goal_max_chars = int(task_goal_max_chars)
        self.task_dirs = dict(task_dirs) if task_dirs is not None else None

        self.deadline_reached = False
        self.deadline_message = ""
        self.lint_rejections = 0
        self.cache_hit_evals = 0
        self.uncached_evals = 0
        self._goal_cache: dict[str, str] = {}

    @staticmethod
    def _extract_task_id(item: Any) -> str:
        if isinstance(item, str):
            return item
        if isinstance(item, Mapping):
            tid = item.get("task_id") or item.get("id")
            if tid:
                return str(tid)
        return str(getattr(item, "id", item))

    def _task_goal(self, task_id: str) -> str:
        if task_id not in self._goal_cache:
            self._goal_cache[task_id] = _load_public_task_goal(
                task_id,
                scenario=self.scenario,
                task_dirs=self.task_dirs,
                max_chars=self.task_goal_max_chars,
            )
        return self._goal_cache[task_id]

    def _touch_stop_file(self) -> None:
        if self.run_dir is None:
            return
        self.run_dir.mkdir(parents=True, exist_ok=True)
        stop_file = self.run_dir / "gepa.stop"
        stop_file.write_text(
            f"deadline_reached: {self.deadline_message}\n",
            encoding="utf-8",
        )

    def evaluate(
        self,
        batch: list[Any],
        candidate: dict[str, str],
        capture_traces: bool = False,
    ) -> EvaluationBatch[dict[str, Any], dict[str, Any]]:
        from .asi import format_asi_markdown
        from .common_eval import DeadlineReached

        task_ids = [self._extract_task_id(item) for item in batch]
        if not task_ids:
            return EvaluationBatch(
                outputs=[],
                scores=[],
                trajectories=[] if capture_traces else None,
                num_metric_calls=0,
            )

        if self.component_name not in candidate or not isinstance(candidate[self.component_name], str):
            msg = f"Candidate missing valid string component {self.component_name!r}."
            outputs = [{"task_id": t, "score": 0.0, "outcome": "lint_failed", "errors": [msg]} for t in task_ids]
            trajs = (
                [{"task_id": t, "score": 0.0, "outcome": "lint_failed", "asi_markdown": msg, "asi_dict": {}} for t in task_ids]
                if capture_traces
                else None
            )
            return EvaluationBatch(outputs=outputs, scores=[0.0] * len(task_ids), trajectories=trajs, num_metric_calls=0)

        claude_md_text = candidate[self.component_name]
        tmp_root = Path(tempfile.mkdtemp(prefix="alw-gepa-cand-"))
        try:
            cand_dir = _materialize_v0_with_claude_md(self.v0_dir, claude_md_text, tmp_root / "harness")
            lint = lint_candidate_dir(cand_dir, mode="claude_md_only")
            if not lint.ok:
                self.lint_rejections += 1
                err_md = f"## Static Lint Failure (`mode=claude_md_only`)\n{lint.summary()}"
                self.eval_harness.log(f"[gepa] candidate rejected by static lint ({len(claude_md_text.encode('utf-8'))} B): {lint.errors}")
                outputs = [
                    {"task_id": t, "score": 0.0, "outcome": "lint_failed", "errors": list(lint.errors)}
                    for t in task_ids
                ]
                trajs = (
                    [
                        {
                            "task_id": t,
                            "score": 0.0,
                            "outcome": "lint_failed",
                            "asi_markdown": err_md,
                            "asi_dict": {"outcome": "lint_failed", "errors": list(lint.errors)},
                        }
                        for t in task_ids
                    ]
                    if capture_traces
                    else None
                )
                return EvaluationBatch(
                    outputs=outputs,
                    scores=[0.0] * len(task_ids),
                    trajectories=trajs,
                    num_metric_calls=0,
                )

            try:
                records = self.eval_harness.evaluate_batch(cand_dir, task_ids, note="gepa candidate")
            except DeadlineReached as exc:
                self.deadline_reached = True
                self.deadline_message = str(exc)
                self._touch_stop_file()
                self.eval_harness.log(
                    f"[gepa] 48h deadline reached ({exc}); touched gepa.stop, returning safe 0.0 placeholders."
                )
                cached_n = sum(1 for r in exc.partial.values() if getattr(r, "from_cache", False))
                uncached_n = sum(1 for r in exc.partial.values() if not getattr(r, "from_cache", False))
                self.cache_hit_evals += cached_n
                self.uncached_evals += uncached_n
                outputs = [
                    {"task_id": t, "score": 0.0, "outcome": "deadline_cutoff", "note": str(exc)}
                    for t in task_ids
                ]
                trajs = (
                    [
                        {
                            "task_id": t,
                            "score": 0.0,
                            "outcome": "deadline_cutoff",
                            "asi_markdown": f"Wall-clock deadline reached before completing batch: {exc}",
                            "asi_dict": {"outcome": "deadline_cutoff"},
                        }
                        for t in task_ids
                    ]
                    if capture_traces
                    else None
                )
                return EvaluationBatch(
                    outputs=outputs,
                    scores=[0.0] * len(task_ids),
                    trajectories=trajs,
                    num_metric_calls=uncached_n,
                )
        finally:
            _remove_readonly_tree(tmp_root)

        outputs = []
        scores: list[float] = []
        trajectories: list[dict[str, Any]] = []
        actual_calls = 0
        for tid in task_ids:
            rec = records[tid]
            if rec.from_cache:
                self.cache_hit_evals += 1
            else:
                self.uncached_evals += 1
                actual_calls += 1
            score = rec.effective_score
            outputs.append(
                {
                    "task_id": tid,
                    "score": score,
                    "outcome": rec.outcome,
                    "version": rec.version,
                    "candidate_hash": rec.candidate_hash,
                    "from_cache": rec.from_cache,
                    "run_dir": rec.run_dir,
                }
            )
            scores.append(score)
            if capture_traces:
                fb = rec.asi_markdown or format_asi_markdown(
                    tid, rec.asi_dict or {"score": rec.score, "outcome": rec.outcome, "note": rec.note}
                )
                trajectories.append(
                    {
                        "task_id": tid,
                        "score": score,
                        "outcome": rec.outcome,
                        "version": rec.version,
                        "candidate_hash": rec.candidate_hash,
                        "asi_markdown": fb,
                        "asi_dict": rec.asi_dict,
                    }
                )
        return EvaluationBatch(
            outputs=outputs,
            scores=scores,
            trajectories=trajectories if capture_traces else None,
            num_metric_calls=actual_calls,
        )

    def make_reflective_dataset(
        self,
        candidate: dict[str, str],
        eval_batch: EvaluationBatch[dict[str, Any], dict[str, Any]],
        components_to_update: list[str],
    ) -> Mapping[str, Sequence[Mapping[str, Any]]]:
        del candidate
        records: list[dict[str, Any]] = []
        for idx, traj in enumerate(eval_batch.trajectories or []):
            tid = str(traj.get("task_id", f"task_{idx}"))
            score = float(
                traj.get("score", eval_batch.scores[idx] if idx < len(eval_batch.scores) else 0.0)
            )
            records.append(
                {
                    "Task ID": tid,
                    "Task Goal": self._task_goal(tid),
                    "Score": round(score, 6),
                    "Outcome": str(traj.get("outcome", "unknown")),
                    "Feedback": str(traj.get("asi_markdown") or ""),
                }
            )
        return {comp: list(records) for comp in components_to_update if comp == self.component_name}


def read_v0_claude_md(v0_dir: str | Path) -> str:
    cm = Path(v0_dir) / "CLAUDE.md"
    if cm.is_file() and not cm.is_symlink():
        return cm.read_text(encoding="utf-8")
    return ""


def optimize_with_gepa(
    adapter: ALWGEPAAdapter,
    practice_tasks: Sequence[str],
    reflection_lm: Callable[[str | list[dict[str, Any]]], str],
    *,
    gepa_run_dir: str | Path,
    hours: float = 48.0,
    seed: int = 0,
    seed_claude_md: str | None = None,
    reflection_minibatch_size: int = 3,
    extra_stop_callbacks: Sequence[Any] | None = None,
    callbacks: list[Any] | None = None,
    reflection_prompt_template: str | dict[str, str] | None = None,
    write_agent_state: bool = False,
) -> Any:
    """Run unmodified upstream ``gepa.optimize`` on all 12 ALW practice tasks."""
    import gepa
    from gepa.utils.stop_condition import TimeoutStopCondition

    run_dir_path = Path(gepa_run_dir)
    run_dir_path.mkdir(parents=True, exist_ok=True)
    adapter.run_dir = run_dir_path

    seed_text = read_v0_claude_md(adapter.v0_dir) if seed_claude_md is None else seed_claude_md
    deadline = getattr(adapter.eval_harness, "deadline", None)
    stop_file = run_dir_path / "gepa.stop"
    if deadline is not None and deadline.expired():
        adapter.deadline_reached = True
        adapter.deadline_message = "deadline already expired prior to gepa.optimize"
        adapter._touch_stop_file()
        timeout_seconds = 0.0
    else:
        if stop_file.exists():
            stop_file.unlink()
        timeout_seconds = (
            float(deadline.remaining()) if deadline is not None else float(hours) * 3600.0
        )

    stoppers: list[Any] = [TimeoutStopCondition(timeout_seconds)]
    if extra_stop_callbacks:
        stoppers.extend(extra_stop_callbacks)

    return gepa.optimize(
        seed_candidate={adapter.component_name: seed_text},
        trainset=list(practice_tasks),
        valset=None,
        adapter=adapter,
        reflection_lm=reflection_lm,
        candidate_selection_strategy="pareto",
        frontier_type="instance",
        reflection_minibatch_size=reflection_minibatch_size,
        reflection_prompt_template=reflection_prompt_template,
        use_merge=False,
        cache_evaluation=True,
        run_dir=str(run_dir_path),
        stop_callbacks=stoppers,
        callbacks=callbacks,
        write_agent_state=write_agent_state,
        seed=seed,
    )
