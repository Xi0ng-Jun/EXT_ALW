#!/usr/bin/env python3
"""Prepare isolated split scenario directories inside a fresh server workdir.

Reads an existing prepared ``23123b4`` ALW scenario directory (e.g.
``<HB_REPO>/scenarios/alw``) read-only and creates three split scenario folders
inside ``<WORKDIR>/scenarios/{heldout14,remaining14,practice12}`` without ever
modifying ``HB_REPO`` or any pre-existing data directory.

Each split scenario copies the tiny ``harness/`` folder (required inside the
scenario root by ``harness_builder.scenario._exam``), symlinks the scenario
commands, ``common.py``, ``site.json``, ``container/``, and ``tasks/`` read-only
to the base scenario, and writes a ``23123b4``-valid ``scenario.json`` whose
``exam`` list matches the target split.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.run_40task_eval import (
    HELDOUT14_TASKS,
    PRACTICE12_TASKS,
    REMAINING14_TASKS,
    resolve_split_tasks,
)

SKIP_LINK_NAMES = frozenset({"scenario.json", "harness", "__pycache__", ".git"})


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _build_split_config(
    base_cfg: dict[str, Any],
    base_scenario: Path,
    split_name: str,
) -> dict[str, Any]:
    existing_groups: dict[str, str] = {}
    existing_files: dict[str, str] = {}
    for entry in base_cfg.get("tasks", []):
        if isinstance(entry, dict) and entry.get("id"):
            tid = entry["id"]
            if entry.get("group"):
                existing_groups[tid] = str(entry["group"])
            if entry.get("files"):
                existing_files[tid] = str(entry["files"])

    facts_path = base_scenario / "facts.json"
    if facts_path.is_file():
        facts = _read_json(facts_path)
        for tid, grp in (facts.get("groups") or {}).items():
            existing_groups.setdefault(tid, str(grp))

    if split_name == "heldout14":
        practice = list(PRACTICE12_TASKS)
        exam = list(HELDOUT14_TASKS)
        keep_practice_files = True
    elif split_name == "remaining14":
        practice = list(PRACTICE12_TASKS)
        exam = list(REMAINING14_TASKS)
        keep_practice_files = True
    elif split_name == "practice12":
        # Independent practice12 re-eval: put practice12 on the exam side so
        # side_exam / run_40task_eval evaluates all 12 tasks cleanly.
        practice = list(HELDOUT14_TASKS)
        exam = list(PRACTICE12_TASKS)
        keep_practice_files = False
    else:
        raise ValueError(f"unknown split: {split_name!r}")

    practice_groups: set[str] = set()
    tasks_list: list[dict[str, Any]] = []
    for idx, tid in enumerate(practice):
        grp = existing_groups.get(tid, f"grp_{split_name}_p_{idx:02d}")
        practice_groups.add(grp)
        item: dict[str, Any] = {"id": tid, "group": grp}
        if keep_practice_files and tid in existing_files:
            rel_f = existing_files[tid]
            if (base_scenario / rel_f).is_dir():
                item["files"] = rel_f
        tasks_list.append(item)

    for idx, tid in enumerate(exam):
        grp = existing_groups.get(tid, f"grp_{split_name}_e_{idx:02d}")
        if grp in practice_groups:
            grp = f"grp_{split_name}_e_{idx:02d}"
        tasks_list.append({"id": tid, "group": grp})

    cfg = dict(base_cfg)
    cfg["tasks"] = tasks_list
    cfg["split"] = {"practice": practice, "exam": exam}
    return cfg


def prepare_split_scenarios(
    base_scenario: Path,
    workdir: Path,
    *,
    splits: tuple[str, ...] = ("heldout14", "remaining14", "practice12"),
    verify_alw_repo: bool = True,
) -> dict[str, Path]:
    """Create ``<workdir>/scenarios/<split>/`` from read-only ``base_scenario``."""
    base_scenario = Path(base_scenario).resolve()
    workdir = Path(workdir).resolve()
    sc_json = base_scenario / "scenario.json"
    if not sc_json.is_file():
        raise SystemExit(
            f"base scenario missing scenario.json: {sc_json} "
            "(run scenarios/alw/prepare.py on the server first)"
        )
    base_cfg = _read_json(sc_json)
    harness_rel = base_cfg.get("initial_harness", "harness")
    src_harness = (base_scenario / harness_rel).resolve()
    if not src_harness.is_dir():
        raise SystemExit(f"base scenario missing initial_harness dir: {src_harness}")

    # Optional sanity check against site.json's alw_repo for all 40 task.toml files.
    site_path = base_scenario / "site.json"
    if verify_alw_repo and site_path.is_file():
        site = _read_json(site_path)
        alw_repo = site.get("alw_repo")
        if alw_repo:
            repo_p = Path(alw_repo)
            all_needed = list(PRACTICE12_TASKS) + list(HELDOUT14_TASKS) + list(REMAINING14_TASKS)
            missing = [t for t in all_needed if not (repo_p / "tasks" / t / "task.toml").is_file()]
            if missing:
                raise SystemExit(
                    f"alw_repo {repo_p} is missing {len(missing)}/40 task.toml files "
                    f"(first missing: {missing[:3]})"
                )

    out_root = workdir / "scenarios"
    out_root.mkdir(parents=True, exist_ok=True)
    created: dict[str, Path] = {}

    for split_name in splits:
        sdir = out_root / split_name
        if sdir.exists():
            shutil.rmtree(sdir)
        sdir.mkdir(parents=True, exist_ok=True)

        # Copy initial harness inside the split scenario root (required by scenario.py).
        dst_harness = sdir / harness_rel
        shutil.copytree(
            src_harness,
            dst_harness,
            symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )

        # Symlink all remaining read-only files/dirs from base_scenario.
        for child in sorted(base_scenario.iterdir(), key=lambda p: p.name):
            if child.name in SKIP_LINK_NAMES or child.name == Path(harness_rel).name:
                continue
            dst_link = sdir / child.name
            os.symlink(child, dst_link)

        cfg = _build_split_config(base_cfg, base_scenario, split_name)
        (sdir / "scenario.json").write_text(
            json.dumps(cfg, indent=1) + "\n", encoding="utf-8"
        )

        # Validate immediately with real harness_builder.scenario.load when available.
        try:
            from harness_builder import scenario as sc
        except ImportError:
            sc = None
        if sc is not None:
            loaded = sc.load(sdir)
            resolved = resolve_split_tasks(loaded, split_name, None)
            if len(resolved) != len(cfg["split"]["exam"]):
                raise SystemExit(
                    f"internal error: split {split_name} resolved {len(resolved)} != "
                    f"{len(cfg['split']['exam'])}"
                )
        created[split_name] = sdir

    return created


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--base-scenario",
        required=True,
        help="Path to prepared 23123b4 scenarios/alw directory (read-only).",
    )
    ap.add_argument(
        "--workdir",
        required=True,
        help="Fresh writable working directory on the server.",
    )
    ap.add_argument(
        "--skip-alw-repo-check",
        action="store_true",
        help="Skip verifying all 40 tasks exist in site.json's alw_repo.",
    )
    args = ap.parse_args(argv)
    created = prepare_split_scenarios(
        Path(args.base_scenario),
        Path(args.workdir),
        verify_alw_repo=not args.skip_alw_repo_check,
    )
    print(json.dumps({k: str(v) for k, v in created.items()}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
