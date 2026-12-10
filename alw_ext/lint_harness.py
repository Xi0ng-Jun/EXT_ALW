"""Static lint for candidate harness folders (no Docker, no model, no network).

Catches candidates that would crash or escape the fixed solver setting before a paid run:

- ``start``: present, regular, executable (os.X_OK), has a ``#!`` line, launches Claude Code
  through ``$HB_CLAUDE`` (23123b4 ``container/claude`` applies the fixed solver settings).
- ``bin/``: top-level programs executable. Library files in sub-folders (e.g. v5's
  ``bin/alwlib/*.py``, imported by a launcher) need no exec bit; ``.gitkeep``/dotfiles and
  ``__pycache__`` are ignored. A top-level non-executable data/module file (``.py``, ``.md``,
  ``.json`` ...) without a ``#!`` line is only a warning.
- ``CLAUDE.md``: UTF-8, no NUL, <= 32 KiB (``claude_md_only``) or <= 100 KiB (``full``):
  ``start`` passes it as ONE argv string, and Linux caps one argument at 128 KiB
  (MAX_ARG_STRLEN -> E2BIG).
- ``settings.json``: empty or a JSON object.
- No ``/opt/claude-code`` reference and no hand-rolled model HTTP client in ``start``,
  ``bin/**`` or ``settings.json`` (``/opt/claude-code`` also not in ``CLAUDE.md``); no
  hard-coded ``/history`` or ``/workspace/candidates`` paths in ``start``, ``bin/**``,
  ``settings.json`` or ``CLAUDE.md`` (those exist only in the Meta-Harness proposer
  container). Documentation such as ``MANIFEST.md`` may cite them.
- Total size <= 50 MB, only regular files / folders / symlinks, no symlink leaving the folder.
"""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

KIB = 1024
CLAUDE_MD_LIMITS = {"claude_md_only": 32 * KIB, "full": 100 * KIB}
MAX_TOTAL_BYTES = 50 * 1024 * 1024
IGNORED_NAMES = {"__pycache__"}  # harness_repo.IGNORED in 23123b4
SCAN_MAX_BYTES = 4 * 1024 * 1024  # text scan limit per file
DATA_SUFFIXES = {".py", ".pyc", ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".cfg",
                 ".ini", ".csv", ".tsv", ".gds", ".lef", ".spice", ".sp", ".cir", ".tcl",
                 ".lyp", ".lydrc", ".lylvs", ".pkl", ".npz", ".npy"}

FORBIDDEN_CODE = [
    (re.compile(r"/opt/claude-code"), "references /opt/claude-code (must launch via \"$HB_CLAUDE\")"),
    (re.compile(r"/v1/messages|/v1/chat/completions|/v1/completions"),
     "contains a raw model-API endpoint (custom HTTP LLM loop)"),
    (re.compile(r"\b(HB_MODEL_URL|HB_MODEL_KEY|ALW_RUN_KEY|ANTHROPIC_BASE_URL|ANTHROPIC_API_KEY|"
                r"ANTHROPIC_AUTH_TOKEN)\b"),
     "uses model credentials/endpoint directly (custom HTTP LLM loop)"),
    (re.compile(r"api\.anthropic\.com|api\.openai\.com"), "contacts a model API host directly"),
    (re.compile(r"^\s*(import|from)\s+(anthropic|openai|litellm)\b", re.M),
     "imports a model SDK (custom LLM loop)"),
]
FORBIDDEN_PATHS = [
    (re.compile(r"(?<![\w.~-])/history(?![\w.-])"), "hard-codes the /history path"),
    (re.compile(r"/workspace/candidates"), "hard-codes the /workspace/candidates path"),
]


@dataclass
class LintResult:
    ok: bool
    errors: list[str]
    warnings: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.ok

    def summary(self) -> str:
        if self.ok:
            return "lint ok" + (f" ({len(self.warnings)} warnings)" if self.warnings else "")
        return "lint failed:\n" + "\n".join(f"- {e}" for e in self.errors)


def _read_text(p: Path) -> str | None:
    try:
        raw = p.read_bytes()[:SCAN_MAX_BYTES]
    except OSError:
        return None
    if b"\0" in raw[:8192]:
        return None  # binary
    return raw.decode("utf-8", errors="replace")


def _walk(root: Path):
    """Yield (path, rel, lstat) for everything under root except IGNORED_NAMES, no link-following."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_NAMES)
        for name in sorted(dirnames + [f for f in filenames if f not in IGNORED_NAMES]):
            p = Path(dirpath) / name
            yield p, p.relative_to(root).as_posix(), p.lstat()


def lint_candidate_dir(harness_dir: Path,
                       mode: Literal["full", "claude_md_only"] = "full") -> LintResult:
    """Statically check one candidate harness folder; see the module docstring."""
    if mode not in CLAUDE_MD_LIMITS:
        raise ValueError(f"mode must be one of {sorted(CLAUDE_MD_LIMITS)}")
    root = Path(harness_dir)
    errors: list[str] = []
    warnings: list[str] = []
    if not root.is_dir() or root.is_symlink():
        return LintResult(False, [f"{root}: not a directory"])
    real_root = root.resolve()

    total = 0
    code_files: list[Path] = []
    text_files: list[Path] = []
    for p, rel, st in _walk(root):
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(p)
            if os.path.isabs(target):
                errors.append(f"{rel}: absolute symlink -> {target} (not portable into the container)")
                continue
            resolved = (p.parent / target).resolve()
            if resolved != real_root and real_root not in resolved.parents:
                errors.append(f"{rel}: symlink escapes the harness folder -> {target}")
            continue
        if stat.S_ISDIR(st.st_mode):
            continue
        if not stat.S_ISREG(st.st_mode):
            errors.append(f"{rel}: not a regular file, directory or symlink")
            continue
        total += st.st_size
        text_files.append(p)
        if rel == "start" or rel == "settings.json" or rel.startswith("bin/"):
            code_files.append(p)
    if total > MAX_TOTAL_BYTES:
        errors.append(f"total size {total} bytes exceeds {MAX_TOTAL_BYTES} bytes (50 MB)")

    # start
    start = root / "start"
    if start.is_symlink() or not start.is_file():
        errors.append("start: missing or not a regular file")
    else:
        if not os.access(start, os.X_OK):
            errors.append("start: not executable (chmod +x start)")
        text = _read_text(start) or ""
        if not text.startswith("#!"):
            errors.append("start: first line must be a #! interpreter line (exec would fail)")
        if "HB_CLAUDE" not in text:
            errors.append('start: must launch Claude Code through "$HB_CLAUDE"')

    # bin/
    bin_dir = root / "bin"
    if bin_dir.exists() and (bin_dir.is_symlink() or not bin_dir.is_dir()):
        errors.append("bin: must be a directory")
    elif bin_dir.is_dir():
        for p in sorted(bin_dir.iterdir()):
            if p.name.startswith(".") or p.name in IGNORED_NAMES or p.is_symlink() or p.is_dir():
                continue
            if not p.is_file() or os.access(p, os.X_OK):
                continue
            head = (_read_text(p) or "")[:2]
            if head == "#!" or p.suffix.lower() not in DATA_SUFFIXES:
                errors.append(f"bin/{p.name}: top-level program is not executable (chmod +x)")
            else:
                warnings.append(f"bin/{p.name}: not executable (treated as a data/module file)")

    # CLAUDE.md
    cm = root / "CLAUDE.md"
    limit = CLAUDE_MD_LIMITS[mode]
    if cm.is_symlink():
        errors.append("CLAUDE.md: must be a regular file, not a symlink")
    elif cm.exists():
        if not cm.is_file():
            errors.append("CLAUDE.md: not a regular file")
        else:
            raw = cm.read_bytes()
            if len(raw) > limit:
                errors.append(f"CLAUDE.md: {len(raw)} bytes exceeds the {limit // KIB} KiB limit "
                              f"for mode {mode!r} (one argv string; Linux caps at 128 KiB)")
            if b"\0" in raw:
                errors.append("CLAUDE.md: contains NUL bytes")
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError as e:
                errors.append(f"CLAUDE.md: not valid UTF-8 ({e})")
    elif mode == "claude_md_only":
        errors.append("CLAUDE.md: missing")

    # settings.json
    sj = root / "settings.json"
    if sj.is_file() and not sj.is_symlink() and sj.stat().st_size > 0:
        try:
            obj = json.loads(sj.read_text(encoding="utf-8"))
            if not isinstance(obj, dict):
                errors.append("settings.json: must be a JSON object")
        except (ValueError, UnicodeDecodeError) as e:
            errors.append(f"settings.json: not valid JSON ({e})")

    # forbidden references
    for p in code_files:
        text = _read_text(p)
        if text is None:
            continue
        for rx, why in FORBIDDEN_CODE:
            if rx.search(text):
                errors.append(f"{p.relative_to(root).as_posix()}: {why}")
    # Path checks only on what executes or steers the solver at run time; documentation
    # (MANIFEST.md, NOTES*.md, ...) may cite /history without breaking anything.
    for p in code_files + ([cm] if cm.is_file() and not cm.is_symlink() else []):
        text = _read_text(p)
        if text is None:
            continue
        rel = p.relative_to(root).as_posix()
        if p == cm and FORBIDDEN_CODE[0][0].search(text):
            errors.append(f"{rel}: {FORBIDDEN_CODE[0][1]}")
        for rx, why in FORBIDDEN_PATHS:
            if rx.search(text):
                errors.append(f"{rel}: {why}")
    return LintResult(not errors, errors, warnings)


if __name__ == "__main__":  # python3 -m alw_ext.lint_harness DIR [--claude-md-only]
    import sys
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    m = "claude_md_only" if "--claude-md-only" in sys.argv else "full"
    rc = 0
    for d in args:
        r = lint_candidate_dir(Path(d), m)
        print(f"{d}: {r.summary()}")
        for w in r.warnings:
            print(f"  warning: {w}")
        rc |= 0 if r.ok else 1
    sys.exit(rc)
