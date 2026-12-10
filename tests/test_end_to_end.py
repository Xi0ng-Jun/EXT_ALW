"""End-to-end offline test suite for ALW external optimization baselines.

Exercises real ``harness_builder@23123b4`` and real upstream ``gepa-ai/gepa``
against the fast deterministic stub ALW scenario in ``tests/stub_alw_fixture.py``.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from harness_builder import scenario as sc
from harness_builder.gateway import Gateway
from harness_builder.state import open_state

from alw_ext.asi import asi_extractor_sha256, extract_asi, format_asi_markdown
from alw_ext.common_eval import (
    ALWEvalHarness,
    DeadlineGuard,
    DeadlineReached,
    INVALID,
    ModelDriftError,
    SCORED,
    START_CRASH,
)
from alw_ext.lint_harness import lint_candidate_dir
from scripts import run_40task_eval
from tests.stub_alw_fixture import (
    HELDOUT14_TASKS,
    MockUpstreamServer,
    PRACTICE12_TASKS,
    REMAINING14_TASKS,
    V0_PRACTICE_SCORES,
    copy_v0_harness,
    create_stub_scenario,
    populate_v0_baseline_runs,
)


class TestV0PreloadAndCache(unittest.TestCase):
    def test_preload_both_layouts_and_zero_cost_cache_hits(self) -> None:
        for layout in ("hb_alw_base", "materials"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                sroot = create_stub_scenario(td_p / "scenario")
                scen = sc.load(sroot)
                state = open_state(td_p / "state", scen)
                v0_dir = sroot / "harness"
                base_root = populate_v0_baseline_runs(td_p / "baseline", layout=layout)

                eval_h = ALWEvalHarness(
                    state,
                    td_p / "cache",
                    parallel=4,
                    expected_response_model=None,
                )
                preloaded = eval_h.preload_v0_baseline(v0_dir, base_root)
                self.assertEqual(len(preloaded), 12)
                self.assertTrue(eval_h.v0_hash.startswith("1ed4a20019e7"))
                for t in PRACTICE12_TASKS:
                    self.assertAlmostEqual(preloaded[t].score, V0_PRACTICE_SCORES[t], places=6)
                    self.assertEqual(preloaded[t].outcome, SCORED)

                # Subsequent evaluate_batch on v0 must be 100% cache hits (0 Runner runs!)
                res = eval_h.evaluate_batch(v0_dir, PRACTICE12_TASKS)
                self.assertEqual(len(res), 12)
                self.assertTrue(all(r.from_cache for r in res.values()))
                runs_dir = state.root / "ext" / "runs"
                self.assertFalse(runs_dir.exists())


class TestASIExtraction(unittest.TestCase):
    def test_asi_extraction_and_size_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            sroot = create_stub_scenario(td_p / "scenario")
            scen = sc.load(sroot)
            state = open_state(td_p / "state", scen)

            cand = copy_v0_harness(td_p / "cand_huge")
            (cand / "CLAUDE.md").write_text("STUB_HUGE_LOG FIX_DRC\n", encoding="utf-8")

            eval_h = ALWEvalHarness(
                state, td_p / "cache", parallel=1, expected_response_model=None
            )
            recs = eval_h.evaluate_batch(cand, [PRACTICE12_TASKS[0]])
            rec = recs[PRACTICE12_TASKS[0]]
            self.assertEqual(rec.outcome, SCORED)
            self.assertIsNotNone(rec.run_dir)
            asi = extract_asi(Path(rec.run_dir))
            self.assertIn("scoring_inputs", asi)
            self.assertIn("drc_pass", asi["scoring_inputs"])
            md = format_asi_markdown(PRACTICE12_TASKS[0], asi, max_chars=20_000)
            self.assertLessEqual(len(md), 20_000)
            self.assertEqual(len(asi_extractor_sha256()), 64)


class TestLintHarness(unittest.TestCase):
    def _fresh_v0(self, root: Path) -> Path:
        return copy_v0_harness(root / "h")

    def test_valid_v0_and_subpkg_py_module_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            h = self._fresh_v0(Path(td))
            self.assertTrue(lint_candidate_dir(h, "claude_md_only").ok)
            self.assertTrue(lint_candidate_dir(h, "full").ok)
            # Non-executable Python library inside bin/subpkg/ must be allowed
            sub = h / "bin" / "alwlib"
            sub.mkdir(parents=True)
            mod = sub / "helper.py"
            mod.write_text("def area(w, h):\n    return w * h\n", encoding="utf-8")
            os.chmod(mod, 0o644)
            tool = h / "bin" / "run_check"
            tool.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            os.chmod(tool, 0o755)
            res = lint_candidate_dir(h, "full")
            self.assertTrue(res.ok, res.summary())

    def test_claude_md_size_limits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            h = self._fresh_v0(Path(td))
            (h / "CLAUDE.md").write_text("A" * (33 * 1024), encoding="utf-8")
            r_gepa = lint_candidate_dir(h, "claude_md_only")
            self.assertFalse(r_gepa.ok)
            self.assertTrue(lint_candidate_dir(h, "full").ok)

            (h / "CLAUDE.md").write_text("A" * (101 * 1024), encoding="utf-8")
            r_full = lint_candidate_dir(h, "full")
            self.assertFalse(r_full.ok)

    def test_start_permissions_hb_claude_and_forbidden_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Missing +x on start
            h1 = copy_v0_harness(base / "h1")
            os.chmod(h1 / "start", 0o644)
            self.assertFalse(lint_candidate_dir(h1, "full").ok)

            # Missing $HB_CLAUDE
            h2 = copy_v0_harness(base / "h2")
            (h2 / "start").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            os.chmod(h2 / "start", 0o755)
            self.assertFalse(lint_candidate_dir(h2, "full").ok)

            # /opt/claude-code bypass
            h3 = copy_v0_harness(base / "h3")
            (h3 / "start").write_text(
                "#!/bin/sh\n# $HB_CLAUDE\nexec /opt/claude-code/bin/claude \"$@\"\n",
                encoding="utf-8",
            )
            os.chmod(h3 / "start", 0o755)
            self.assertFalse(lint_candidate_dir(h3, "full").ok)

            # Hardcoded /history path in CLAUDE.md fails
            h4 = copy_v0_harness(base / "h4")
            (h4 / "CLAUDE.md").write_text("Inspect /history/cand_000 for hints.\n", encoding="utf-8")
            self.assertFalse(lint_candidate_dir(h4, "full").ok)

            # Hardcoded /workspace/candidates path in CLAUDE.md fails
            h4b = copy_v0_harness(base / "h4b")
            (h4b / "CLAUDE.md").write_text(
                "Read /workspace/candidates/cand_001 for context.\n", encoding="utf-8"
            )
            self.assertFalse(lint_candidate_dir(h4b, "full").ok)

            # Executable bin/x referencing /history fails
            h4c = copy_v0_harness(base / "h4c")
            bad_hist_bin = h4c / "bin" / "x"
            bad_hist_bin.write_text("#!/bin/sh\ncat /history/x\n", encoding="utf-8")
            os.chmod(bad_hist_bin, 0o755)
            self.assertFalse(lint_candidate_dir(h4c, "full").ok)

            # Documentation MANIFEST.md citing /history or /opt/claude-code must pass
            h4d = copy_v0_harness(base / "h4d")
            (h4d / "MANIFEST.md").write_text(
                "Notes: saw LVS failures in /history/candidates/cand_000_v0/runs/t/claude-code.txt; "
                "start never calls /opt/claude-code directly.\n",
                encoding="utf-8",
            )
            res_manifest = lint_candidate_dir(h4d, "full")
            self.assertTrue(res_manifest.ok, res_manifest.summary())

            # Non-executable top-level bin/ script with #!
            h5 = copy_v0_harness(base / "h5")
            bad_bin = h5 / "bin" / "mytool"
            bad_bin.write_text("#!/bin/sh\necho bad\n", encoding="utf-8")
            os.chmod(bad_bin, 0o644)
            self.assertFalse(lint_candidate_dir(h5, "full").ok)


class TestCrashVsInfraAndDrift(unittest.TestCase):
    def test_zero_req_crash_maps_to_zero_without_rerun_and_infra_retries_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            os.environ["STUB_COUNTER_DIR"] = str(td_p / "counters")
            sroot = create_stub_scenario(td_p / "scenario")
            scen = sc.load(sroot)
            state = open_state(td_p / "state", scen)

            eval_h = ALWEvalHarness(
                state,
                td_p / "cache",
                parallel=2,
                expected_response_model="deepseek-v4-1-flash-261017",
                lint_mode=None,
            )

            # 1. Candidate 0-request crash -> START_CRASH, score 0.0, NO rerun (1 attempt only!)
            c_crash = copy_v0_harness(td_p / "c_crash")
            (c_crash / "CLAUDE.md").write_text("CRASH_ZERO_REQ\n", encoding="utf-8")
            res_crash = eval_h.evaluate_batch(c_crash, [PRACTICE12_TASKS[0]])
            r_crash = res_crash[PRACTICE12_TASKS[0]]
            self.assertEqual(r_crash.outcome, START_CRASH)
            self.assertEqual(r_crash.score, 0.0)
            self.assertEqual(len(r_crash.attempts), 1)

            # 2. Infra transient invalid -> retried once, succeeds on attempt 2!
            c_flaky = copy_v0_harness(td_p / "c_flaky")
            (c_flaky / "CLAUDE.md").write_text("INFRA_FLAKY_ONCE FIX_DRC\n", encoding="utf-8")
            res_flaky = eval_h.evaluate_batch(c_flaky, [PRACTICE12_TASKS[1]])
            r_flaky = res_flaky[PRACTICE12_TASKS[1]]
            self.assertEqual(r_flaky.outcome, SCORED)
            self.assertEqual(len(r_flaky.attempts), 2)
            self.assertEqual(r_flaky.attempts[0]["outcome"], INVALID)
            self.assertEqual(r_flaky.attempts[1]["outcome"], SCORED)

            # 3. Persistent infra invalid -> 2 attempts (1 + 1 rerun), outcome INVALID, NOT cached
            c_always = copy_v0_harness(td_p / "c_always")
            (c_always / "CLAUDE.md").write_text("INFRA_ALWAYS_INVALID\n", encoding="utf-8")
            res_always = eval_h.evaluate_batch(c_always, [PRACTICE12_TASKS[2]])
            r_always = res_always[PRACTICE12_TASKS[2]]
            self.assertEqual(r_always.outcome, INVALID)
            self.assertIsNone(r_always.score)
            self.assertEqual(len(r_always.attempts), 2)
            self.assertIsNone(eval_h.cache.get(r_always.candidate_hash, PRACTICE12_TASKS[2]))

            # 4. Unexpected response model triggers ModelDriftError (via real Gateway)
            os.environ["STUB_UPSTREAM_KEY"] = "stub-key"
            with MockUpstreamServer(response_model="unexpected-model-999") as srv:
                sroot_gw = create_stub_scenario(td_p / "sc_gw", upstream_url=srv.url)
                scen_gw = sc.load(sroot_gw)
                state_gw = open_state(td_p / "state_gw", scen_gw)
                with Gateway.from_scenario(
                    scen_gw, log_path=state_gw.root / "model-requests.jsonl"
                ) as gw:
                    eval_gw = ALWEvalHarness(
                        state_gw,
                        td_p / "cache_gw",
                        gateway=gw,
                        parallel=1,
                        expected_response_model="deepseek-v4-1-flash-261017",
                    )
                    with self.assertRaises(ModelDriftError):
                        eval_gw.evaluate_batch(sroot_gw / "harness", [PRACTICE12_TASKS[0]])


class TestRun40TaskEval(unittest.TestCase):
    def test_40task_eval_run_skip_v0_and_report_with_zero_req_imputation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            os.environ["STUB_COUNTER_DIR"] = str(td_p / "counters")
            sc_main = create_stub_scenario(
                td_p / "sc_main",
                practice_tasks=PRACTICE12_TASKS,
                exam_tasks=HELDOUT14_TASKS,
            )
            sc_rem = create_stub_scenario(
                td_p / "sc_rem",
                practice_tasks=PRACTICE12_TASKS,
                exam_tasks=REMAINING14_TASKS,
            )

            # Arm 1: GEPA* (improved prompt)
            gepa_out = td_p / "gepa_out"
            gepa_h = copy_v0_harness(gepa_out / "frozen_harness")
            (gepa_h / "CLAUDE.md").write_text("FIX_DRC FIX_LVS BETTER_PROMPT\n", encoding="utf-8")
            (gepa_out / "frozen_winner.json").write_text(
                json.dumps({
                    "hash": "a" * 64,
                    "per_task": {t: {"score": 0.42, "outcome": "scored", "lvs_pass": True, "drc_pass": True}
                                 for t in PRACTICE12_TASKS},
                    "gateway_totals": {"requests": 500, "total_tokens": 120_000_000},
                    "wall_clock_seconds": 36000.0,
                }),
                encoding="utf-8",
            )

            # Arm 2: MH* (broken candidate causing 0-request crash on heldout14 to test imputation!)
            mh_out = td_p / "mh_out"
            mh_h = copy_v0_harness(mh_out / "frozen_harness")
            (mh_h / "CLAUDE.md").write_text("CRASH_ZERO_REQ\n", encoding="utf-8")
            (mh_out / "frozen_winner.json").write_text(
                json.dumps({
                    "hash": "b" * 64,
                    "per_task": {t: {"score": 0.50, "outcome": "scored", "lvs_pass": True, "drc_pass": True}
                                 for t in PRACTICE12_TASKS},
                    "gateway_totals": {"requests": 800, "total_tokens": 250_000_000},
                    "wall_clock_seconds": 43200.0,
                }),
                encoding="utf-8",
            )

            # Arms 3 & 4: two arms identical to v0 on heldout14 (no existing v0 exam scores!).
            # V0First MUST run (never leave 14 blanks), while V0Second deduplicates and reuses V0First!
            v0_clone = copy_v0_harness(td_p / "v0_clone")

            eval_states = td_p / "eval_states"
            rc = run_40task_eval.main([
                "run",
                "--scenario", str(sc_main),
                "--split", "heldout14",
                "--state-root", str(eval_states),
                "--arm", f"GEPA*={gepa_out}",
                "--arm", f"MH*={mh_out}",
                "--arm", f"V0First={v0_clone}",
                "--arm", f"V0Second={v0_clone}",
                "--parallel", "4",
                "--no-gateway",
                "--expected-response-model", "",
            ])
            self.assertEqual(rc, 0)

            # V0First ran all 14 heldout tasks; V0Second deduplicated and points reused_from -> V0First
            v0_first_res = json.loads((eval_states / "v0first-heldout14" / "side" / "results.json").read_text())
            self.assertEqual(v0_first_res["versions"][0]["counted"], 14)
            v0_second_res = json.loads((eval_states / "v0second-heldout14" / "side" / "results.json").read_text())
            self.assertTrue(v0_second_res["skipped_equal_v0"])
            self.assertEqual(Path(v0_second_res["reused_from"]).resolve(), (eval_states / "v0first-heldout14").resolve())

            # Verify GEPA* wrote side_imported + 14 side_run entries
            gepa_res = json.loads((eval_states / "gepa-heldout14" / "side" / "results.json").read_text())
            self.assertEqual(gepa_res["versions"][0]["counted"], 14)

            # Run remaining14 and independent practice12 for GEPA*; on practice12 pass --v0-existing CSV
            # so V0First skips practice12 cleanly (reusing existing Claude v0 practice12 scores).
            rc_rem = run_40task_eval.main([
                "run",
                "--scenario", str(sc_rem),
                "--split", "remaining14",
                "--state-root", str(eval_states),
                "--arm", f"GEPA*={gepa_out}",
                "--parallel", "4",
                "--no-gateway",
                "--expected-response-model", "",
            ])
            self.assertEqual(rc_rem, 0)

            csv_path = Path(
                "/home/wabiwabi/silicon-notebook/benchmark-deepeval/.worktrees/harness-builder"
                "/docs/alw-first-pass-1208/claude-v5-v0-40-tasks-updated.csv"
            )
            p12_args = [
                "run",
                "--scenario", str(sc_main),
                "--split", "practice12",
                "--state-root", str(eval_states),
                "--arm", f"GEPA*={gepa_out}",
                "--parallel", "4",
                "--no-gateway",
                "--expected-response-model", "",
            ]
            if csv_path.is_file():
                p12_args.extend(["--arm", f"V0First={v0_clone}", "--v0-existing", str(csv_path)])
            rc_p12 = run_40task_eval.main(p12_args)
            self.assertEqual(rc_p12, 0)
            if csv_path.is_file():
                v0_p12_res = json.loads((eval_states / "v0first-practice12" / "side" / "results.json").read_text())
                self.assertTrue(v0_p12_res["skipped_equal_v0"])

            # Generate full 40-task report against real Claude v5 / v0 baseline CSV + metrics_root
            rep_args = [
                "report",
                "--arm-dev", f"GEPA*={gepa_out}",
                "--arm-dev", f"MH*={mh_out}",
                "--arm-split", f"GEPA*:practice12={eval_states / 'gepa-practice12'}",
                "--arm-split", f"GEPA*:heldout14={eval_states / 'gepa-heldout14'}",
                "--arm-split", f"GEPA*:remaining14={eval_states / 'gepa-remaining14'}",
                "--arm-split", f"MH*:heldout14={eval_states / 'mh-heldout14'}",
                "--arm-split", f"V0Second:heldout14={eval_states / 'v0second-heldout14'}",
                "--out-dir", str(td_p / "report_out"),
            ]
            if csv_path.is_file():
                rep_args.extend(["--baseline-csv", str(csv_path)])
                rep_args.extend(["--arm-split", f"V0First:practice12={eval_states / 'v0first-practice12'}"])
            rc_rep = run_40task_eval.main(rep_args)
            self.assertEqual(rc_rep, 0)

            rep = json.loads((td_p / "report_out" / "report.json").read_text())
            # GEPA* must have all 40/40 tasks counted (12 + 14 + 14) with independent practice12
            g_sum = rep["summary"]["GEPA*"]
            self.assertEqual(g_sum["practice12_source"], "independent")
            self.assertEqual(g_sum["splits"]["all40"]["primary_counted"], 40)
            self.assertEqual(g_sum["splits"]["all40"]["raw_counted"], 40)
            self.assertEqual(g_sum["dev_cost"]["total_tokens"], 120_000_000)

            # V0Second reused V0First's heldout14 runs cleanly (14/14 counted!)
            self.assertEqual(rep["summary"]["V0Second"]["splits"]["heldout14"]["primary_counted"], 14)

            # MH* heldout14 had 14 candidate-caused 0-request crashes -> primary imputes 14x 0.0, raw has 0/14!
            mh_h14 = rep["summary"]["MH*"]["splits"]["heldout14"]
            self.assertEqual(mh_h14["imputed_zero_count"], 14)
            self.assertEqual(mh_h14["primary_counted"], 14)
            self.assertEqual(mh_h14["primary_mean"], 0.0)
            self.assertEqual(mh_h14["raw_counted"], 0)
            self.assertIsNone(mh_h14["raw_mean"])

            if csv_path.is_file():
                v5_all = rep["summary"]["Claude v5"]["splits"]["all40"]
                self.assertEqual(v5_all["primary_counted"], 40)
                self.assertAlmostEqual(v5_all["primary_mean"], 0.548351, places=5)
                self.assertEqual(v5_all["gates_known"], 40)
                # Real metrics.json has drc_pass=True on score=0.1 tasks too (never guessed from score!)
                v0_p12 = rep["summary"]["Claude v0"]["splits"]["practice12"]
                self.assertEqual(v0_p12["gates_known"], 12)
                self.assertGreaterEqual(v0_p12["drc_pass"], 4)
                self.assertEqual(g_sum["splits"]["all40"]["vs_v5"]["paired_n"], 40)

            self.assertTrue((td_p / "report_out" / "report.md").is_file())
            self.assertTrue((td_p / "report_out" / "paired_scores.csv").is_file())

    def test_split_mismatch_empty_v0_reuse_and_econnrefused_not_imputed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            sc_main = create_stub_scenario(
                td_p / "sc_main",
                practice_tasks=PRACTICE12_TASKS,
                exam_tasks=HELDOUT14_TASKS,
            )
            scen = sc.load(sc_main)

            # 1. Requesting remaining14 against a heldout14-only scenario MUST raise SystemExit!
            with self.assertRaises(SystemExit) as ctx:
                run_40task_eval.resolve_split_tasks(scen, "remaining14", None)
            self.assertIn("missing 14/14", str(ctx.exception))

            # 2. Report MUST fail loudly if a skipped_equal_v0 split has no v0 records to reuse!
            orphan_v0 = td_p / "orphan_v0_state"
            (orphan_v0 / "side").mkdir(parents=True)
            (orphan_v0 / "side" / "results.json").write_text(
                json.dumps({"skipped_equal_v0": True, "hash": "1ed4a20019e7" + "0" * 52}),
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as ctx_v0:
                run_40task_eval.main([
                    "report",
                    "--arm-split", f"GEPA*:heldout14={orphan_v0}",
                    "--out-dir", str(td_p / "rep_fail"),
                ])
            self.assertIn("no Claude v0 records were found", str(ctx_v0.exception))

            # 3. 0-request run with ECONNREFUSED in claude-code.txt is infra_invalid, NOT imputed 0.0!
            st_infra = td_p / "st_infra"
            rdir = st_infra / "side" / "runs" / "r0001"
            agent_dir = rdir / "out" / "harbor" / "job1" / "trial1" / "agent"
            agent_dir.mkdir(parents=True)
            (rdir / "out" / "meta.json").write_text(
                json.dumps({"agent_started": True, "agent": {"returncode": 1}}),
                encoding="utf-8",
            )
            (rdir / "usage.json").write_text(json.dumps({"requests": 0}), encoding="utf-8")
            (agent_dir / "claude-code.txt").write_text(
                "Error: connect ECONNREFUSED 127.0.0.1:43210\n", encoding="utf-8"
            )
            (st_infra / "side" / "results.json").write_text(
                json.dumps({
                    "versions": [{
                        "version": "v1",
                        "hash": "c" * 64,
                        "rows": [{
                            "task": HELDOUT14_TASKS[0],
                            "outcome": "invalid",
                            "score": None,
                            "run": "r0001",
                            "attempts": 2,
                        }],
                    }]
                }),
                encoding="utf-8",
            )
            loaded = run_40task_eval.load_side_state_split(st_infra, list(HELDOUT14_TASKS))
            rec0 = loaded["records"][HELDOUT14_TASKS[0]]
            self.assertTrue(rec0["infra_invalid"])
            self.assertFalse(rec0["imputed_zero"])
            self.assertIsNone(rec0["primary_score"])

            # 4. CSV-only baseline without metrics_root must report gates as unknown (never guess)
            bare_csv = td_p / "bare.csv"
            bare_csv.write_text(
                f"task,Claude v5 score,Claude v0 score\n{PRACTICE12_TASKS[0]},0.1,0.1\n",
                encoding="utf-8",
            )
            bare = run_40task_eval.load_baseline_csv(bare_csv)
            self.assertIsNone(bare["Claude v0"][PRACTICE12_TASKS[0]]["drc_pass"])
            self.assertIsNone(bare["Claude v0"][PRACTICE12_TASKS[0]]["gds_pass"])
            self.assertIsNone(bare["Claude v0"][PRACTICE12_TASKS[0]]["lvs_pass"])


class TestRunGEPAEndToEnd(unittest.TestCase):
    def test_gepa_full_run_with_gateway_cache_hits_and_deadline_stop(self) -> None:
        import run_gepa as run_gepa_mod

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            os.environ["STUB_UPSTREAM_KEY"] = "stub-key"
            os.environ["STUB_COUNTER_DIR"] = str(td_p / "counters")

            # Virtual clock: starts at t=0, advances past 48h after the 2nd reflection call
            # so GEPA completes 1 full accepted iteration (3 minibatch + 9 full = 12 runs)
            # and then stops gracefully via DeadlineGuard!
            clock_state = {"now": 1000.0, "reflections": 0}

            def fake_clock() -> float:
                return clock_state["now"]

            def reply_fn(body: dict, idx: int) -> str:
                # Solver stub calls send {"messages": [{"role": "user", "content": "Solve ..."}]}
                msgs = body.get("messages") or []
                first_txt = str(msgs[0].get("content", "")) if msgs else ""
                if first_txt.startswith("Solve "):
                    return "Solver stub reply"
                if "Reply with OK" in first_txt or len(first_txt) < 80:
                    return "OK"
                clock_state["reflections"] += 1
                n = clock_state["reflections"]
                if n == 1:
                    return (
                        "Proposed improved CLAUDE.md:\n"
                        "```\n"
                        "# ALW Layout Playbook v1\n"
                        "FIX_DRC FIX_LVS BETTER_PROMPT ITER_GAIN_1\n"
                        "```\n"
                    )
                # On the 2nd reflection, push clock past 48h deadline so the next eval wave
                # triggers DeadlineGuard gracefully without freezing an incomplete candidate!
                clock_state["now"] += 49.0 * 3600.0
                return (
                    "Proposed improved CLAUDE.md v2:\n"
                    "```\n"
                    "# ALW Layout Playbook v2 (cut off by 48h deadline)\n"
                    "FIX_DRC FIX_LVS BETTER_PROMPT ITER_GAIN_2\n"
                    "```\n"
                )

            with MockUpstreamServer(reply_fn=reply_fn) as srv:
                sroot = create_stub_scenario(td_p / "scenario", upstream_url=srv.url)
                base_root = populate_v0_baseline_runs(td_p / "baseline", layout="hb_alw_base")
                state_dir = td_p / "state"
                out_dir = td_p / "gepa_out"

                summary = run_gepa_mod.run_gepa(
                    scenario=sroot,
                    state=state_dir,
                    baseline_root=base_root,
                    output_dir=out_dir,
                    v0_dir=sroot / "harness",
                    hours=48.0,
                    parallel=4,
                    seed=0,
                    expected_response_model="deepseek-v4-1-flash-261017",
                    clock=fake_clock,
                )

            # Verify parent minibatch & v0 Gen-0 hit persistent cache (0 duplicate runs!)
            # Gen-0 (12 tasks) + iter1 parent minibatch (3 tasks) + iter2 parent minibatch (3 tasks)
            # are all served from cache; iter1 accepted child runs 3 minibatch + 9 remaining = 12 uncached!
            self.assertGreaterEqual(summary["cache_hit_evals"], 15)
            self.assertEqual(summary["uncached_evals"], 12)
            self.assertTrue(summary["deadline_reached"])

            # Verify exact 12 solver run dirs on disk (ZERO duplicates for v0 or parents!)
            run_dirs = sorted((state_dir / "gepa" / "runs").glob("r*"))
            self.assertEqual(len(run_dirs), 12)

            # Verify frozen winner is the complete 12/12 improved child (not v0, not incomplete iter2)
            winner_json = json.loads((out_dir / "frozen_winner.json").read_text(encoding="utf-8"))
            self.assertFalse(winner_json["is_v0"])
            self.assertEqual(winner_json["n_tasks"], 12)
            self.assertGreater(winner_json["mean"], 0.50)
            self.assertTrue((out_dir / "frozen_harness" / "CLAUDE.md").is_file())
            frozen_prompt = (out_dir / "frozen_harness" / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("ITER_GAIN_1", frozen_prompt)

            # Verify Gateway metered both reflection LM and solver runs in model-requests.jsonl
            gw_log = state_dir / "model-requests.jsonl"
            self.assertTrue(gw_log.is_file())
            owners = {
                json.loads(line).get("owner", "")
                for line in gw_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            }
            self.assertTrue(any(o.startswith("optimizer/gepa_reflection") for o in owners))
            self.assertTrue(any(o.startswith("gepa/runs/") for o in owners))

    def test_gateway_reflection_lm_recovers_from_429_and_502(self) -> None:
        from alw_ext.gepa_adapter import GatewayReflectionLM

        for fail_status in (429, 502):
            with self.subTest(fail_status=fail_status), tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                os.environ["STUB_UPSTREAM_KEY"] = "stub-key"

                def status_fn(_body: dict, idx: int, code: int = fail_status) -> int:
                    return code if idx == 0 else 200

                with MockUpstreamServer(
                    status_fn=status_fn,
                    reply_fn=lambda _b, _i: "RECOVERED_OK",
                ) as srv:
                    sroot = create_stub_scenario(td_p / "sc", upstream_url=srv.url)
                    scen = sc.load(sroot)
                    with Gateway.from_scenario(
                        scen, log_path=td_p / "model-requests.jsonl"
                    ) as gw:
                        lm = GatewayReflectionLM(
                            gw,
                            model=scen.models["developer"],
                            stream=False,
                            max_retries=3,
                            retry_backoff_seconds=0.01,
                            expected_response_model="deepseek-v4-1-flash-261017",
                        )
                        out = lm("Reflect on this trace.")
                        self.assertEqual(str(out), "RECOVERED_OK")
                        self.assertEqual(len(srv.calls), 2)
                        self.assertEqual(lm.total_requests, 2)

    def test_gepa_startup_probe_and_400_forever_breaker(self) -> None:
        import run_gepa as run_gepa_mod
        from alw_ext.gepa_adapter import ReflectionProbeError

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            os.environ["STUB_UPSTREAM_KEY"] = "stub-key"
            base_root = populate_v0_baseline_runs(td_p / "baseline", layout="hb_alw_base")

            # (a) --dry-run --probe-reflection fails fast on 400 and startup probe aborts before optimize
            with MockUpstreamServer(
                status_fn=lambda _b, _i: 400,
                reply_fn=lambda _b, _i: "bad thinking",
            ) as srv_400:
                sc_400 = create_stub_scenario(td_p / "sc_400", upstream_url=srv_400.url)
                rc_dry = run_gepa_mod.main([
                    "--scenario", str(sc_400),
                    "--state", str(td_p / "st_dry_400"),
                    "--baseline-root", str(base_root),
                    "--output-dir", str(td_p / "out_dry_400"),
                    "--dry-run",
                    "--probe-reflection",
                ])
                self.assertEqual(rc_dry, 1)

                with self.assertRaises(ReflectionProbeError):
                    run_gepa_mod.run_gepa(
                        scenario=sc_400,
                        state=td_p / "st_probe_fail",
                        baseline_root=base_root,
                        output_dir=td_p / "out_probe_fail",
                    )

                # (b) Consecutive-failure breaker: 400 forever -> trips at 5 failures, rc=3, freezes v0
                before_calls = len(srv_400.calls)
                out_b1 = td_p / "out_breaker"
                rc_b1 = run_gepa_mod.main([
                    "--scenario", str(sc_400),
                    "--state", str(td_p / "st_breaker"),
                    "--baseline-root", str(base_root),
                    "--output-dir", str(out_b1),
                    "--skip-startup-probe",
                ])
                self.assertEqual(rc_b1, 3)
                self.assertEqual(len(srv_400.calls) - before_calls, 5)
                self.assertTrue((out_b1 / "gepa_run" / "gepa.stop").is_file())
                summ = json.loads((out_b1 / "gepa_run_summary.json").read_text(encoding="utf-8"))
                self.assertEqual(summ["stop_reason"], "reflection_broken")
                self.assertEqual(summ["uncached_evals"], 0)
                self.assertTrue(summ["winner"]["is_v0"])




class TestRunMetaHarnessEndToEnd(unittest.TestCase):
    def test_meta_harness_lint_fail_improve_and_deadline_partial_excluded(self) -> None:
        import run_meta_harness as run_mh_mod

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            os.environ["STUB_UPSTREAM_KEY"] = "stub-key"
            os.environ["STUB_COUNTER_DIR"] = str(td_p / "counters")

            clock_state = {"now": 2000.0, "iter": 0, "iter3_solver_calls": 0}

            def fake_clock() -> float:
                return clock_state["now"]

            def reply_fn(body: dict, idx: int) -> str:
                if clock_state["iter"] == 3:
                    clock_state["iter3_solver_calls"] += 1
                    if clock_state["iter3_solver_calls"] >= 2:
                        # Trigger 48h wall-clock deadline mid-candidate during iter 3!
                        clock_state["now"] += 49.0 * 3600.0
                return "Solver stub ok"

            with MockUpstreamServer(reply_fn=reply_fn) as srv:
                sroot = create_stub_scenario(td_p / "scenario", upstream_url=srv.url)
                v0_dir = sroot / "harness"
                base_root = populate_v0_baseline_runs(td_p / "baseline", layout="hb_alw_base")
                state_dir = td_p / "state"
                out_dir = td_p / "mh_out"

                def mock_proposer(iteration: int, history_dir: Path, workspace_dir: Path) -> bool:
                    clock_state["iter"] = iteration
                    # Verify proposer sees Gen-0 v0 history before proposing
                    self.assertTrue((history_dir / "candidates" / "cand_000_v0").is_dir())
                    cand_dir = workspace_dir / "candidate_harness"
                    copy_v0_harness(cand_dir)

                    if iteration == 1:
                        # Lint-failing candidate: bypasses $HB_CLAUDE via /opt/claude-code
                        (cand_dir / "start").write_text(
                            "#!/bin/sh\nexec /opt/claude-code/bin/claude \"$@\"\n",
                            encoding="utf-8",
                        )
                        os.chmod(cand_dir / "start", 0o755)
                        pending = {
                            "iteration": 1,
                            "name": "bad_bypass",
                            "hypothesis": "Broken start bypassing $HB_CLAUDE",
                            "changes": "replaced start",
                        }
                    elif iteration == 2:
                        # Valid improving candidate with executable tool + subpkg .py module
                        (cand_dir / "CLAUDE.md").write_text(
                            "# MH Iter 2\nFIX_DRC FIX_LVS BETTER_PROMPT\n",
                            encoding="utf-8",
                        )
                        tool = cand_dir / "bin" / "alw_drc_helper"
                        tool.write_text("#!/bin/sh\necho drc_ok\n", encoding="utf-8")
                        os.chmod(tool, 0o755)
                        sub = cand_dir / "bin" / "alwlib"
                        sub.mkdir(parents=True)
                        mod = sub / "geometry.py"
                        mod.write_text("def snap(x): return round(x, 3)\n", encoding="utf-8")
                        os.chmod(mod, 0o644)
                        pending = {
                            "iteration": 2,
                            "name": "drc_lvs_tools",
                            "hypothesis": "Add DRC/LVS helper tool and guidance",
                            "changes": "Added bin/alw_drc_helper, bin/alwlib/geometry.py, CLAUDE.md",
                        }
                    else:
                        # Iter 3: higher-scoring candidate cut off mid-batch by DeadlineGuard!
                        (cand_dir / "CLAUDE.md").write_text(
                            "# MH Iter 3 (partial due to deadline)\nGEN_TIER=0.92\n",
                            encoding="utf-8",
                        )
                        pending = {
                            "iteration": 3,
                            "name": "partial_high_score",
                            "hypothesis": "Would score 0.92 but cut off at 48h",
                            "changes": "Updated CLAUDE.md",
                        }

                    (workspace_dir / "pending_eval.json").write_text(
                        json.dumps(pending, indent=1), encoding="utf-8"
                    )
                    (workspace_dir / "READY").write_text("ready\n", encoding="utf-8")
                    return True

                parser = run_mh_mod.build_parser()
                args = parser.parse_args([
                    "--scenario", str(sroot),
                    "--state", str(state_dir),
                    "--v0-dir", str(v0_dir),
                    "--baseline-root", str(base_root),
                    "--output-dir", str(out_dir),
                    "--hours", "48",
                    "--parallel", "2",
                    "--max-iterations", "5",
                    "--skip-smoke",
                    "--expected-response-model", "deepseek-v4-1-flash-261017",
                ])
                summary = run_mh_mod.run(args, proposer_fn=mock_proposer, clock=fake_clock)

            # Check /history structure, evolution_summary.jsonl, and frontier_val.json
            hist_dir = out_dir / "history"
            evo_path = hist_dir / "evolution_summary.jsonl"
            frontier_path = hist_dir / "frontier_val.json"
            self.assertTrue(evo_path.is_file())
            self.assertTrue(frontier_path.is_file())

            rows = [
                json.loads(line)
                for line in evo_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            by_iter = {r["iteration"]: r for r in rows}
            self.assertIn(0, by_iter)  # cand_000_v0
            self.assertIn(1, by_iter)
            self.assertIn(2, by_iter)
            self.assertIn(3, by_iter)

            # Iter 1 must have failed lint at 0 solver cost
            self.assertEqual(by_iter[1]["outcome"], "lint_failed")
            cand1_dir = hist_dir / "candidates" / by_iter[1]["candidate"]
            self.assertFalse((cand1_dir / "runs").exists())

            # Iter 2 must have completed all 12 tasks and exported raw run artifacts
            cand2_dir = hist_dir / "candidates" / by_iter[2]["candidate"]
            self.assertTrue((cand2_dir / "scores.json").is_file())
            self.assertEqual(len(list((cand2_dir / "runs").iterdir())), 12)

            # Iter 3 must be incomplete due to deadline (<12 tasks)
            self.assertIn("incomplete", by_iter[3]["outcome"])
            self.assertIn("deadline", by_iter[3]["outcome"])

            # Frontier _best must point to Iter 2 (only 12/12 complete candidates qualify!)
            frontier = json.loads(frontier_path.read_text(encoding="utf-8"))
            self.assertEqual(frontier["_best"]["candidate"], by_iter[2]["candidate"])

            # Frozen winner must be Iter 2, NOT v0 and NOT partial Iter 3!
            winner = json.loads((out_dir / "frozen_winner.json").read_text(encoding="utf-8"))
            self.assertFalse(winner["is_v0"])
            self.assertEqual(winner["n_tasks"], 12)
            self.assertTrue((out_dir / "frozen_harness" / "bin" / "alw_drc_helper").is_file())
            self.assertTrue((out_dir / "frozen_harness" / "bin" / "alwlib" / "geometry.py").is_file())
            inc_names = [c.get("name") for c in winner.get("incomplete_candidates", [])]
            self.assertTrue(any("partial_high_score" in str(n) for n in inc_names))
            self.assertIsNotNone(summary.get("winner"))


class TestEmptyDirAndStdlibOnly(unittest.TestCase):
    def test_prepare_server_workdir_and_stdlib_only_gepa_auto_load(self) -> None:
        import subprocess
        from harness_builder.harness_repo import tree_hash
        from scripts.prepare_server_workdir import prepare_split_scenarios

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            base_sc = create_stub_scenario(td_p / "hb_base_scenario")
            before_hash = tree_hash(base_sc)

            # 1. Fresh empty workdir -> generates 3 valid 23123b4 split scenarios without mutating base_sc
            workdir = td_p / "brand_new_empty_workdir"
            created = prepare_split_scenarios(base_sc, workdir)
            self.assertEqual(tree_hash(base_sc), before_hash)
            for sp, n_exp in (("heldout14", 14), ("remaining14", 14), ("practice12", 12)):
                loaded = sc.load(created[sp])
                tasks = run_40task_eval.resolve_split_tasks(loaded, sp, None)
                self.assertEqual(len(tasks), n_exp)

            # 2. Pure stdlib-only Python (-S, no site-packages, no manual gepa on PYTHONPATH)
            # with optional third-party packages explicitly blocked.
            base_root = populate_v0_baseline_runs(td_p / "baseline", layout="hb_alw_base")
            hb_src = str(Path(sc.__file__).resolve().parents[1])
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", str(td_p)),
                "PYTHONPATH": f"{_REPO_ROOT}{os.pathsep}{hb_src}",
                "STUB_UPSTREAM_KEY": "stub-key",
                "STUB_COUNTER_DIR": str(td_p / "counters"),
            }
            script = r"""
import sys
for pkg in ("litellm", "dspy", "datasets", "tqdm", "cloudpickle", "wandb", "mlflow", "pydantic", "numpy", "requests"):
    sys.modules[pkg] = None
import run_gepa
import run_meta_harness
from pathlib import Path
from tests.stub_alw_fixture import MockUpstreamServer, create_stub_scenario

td = Path(sys.argv[1])
base_root = Path(sys.argv[2])
base_sc = Path(sys.argv[3])

assert run_gepa.main([
    "--scenario", str(base_sc), "--state", str(td / "st_dry_g"),
    "--baseline-root", str(base_root), "--output-dir", str(td / "out_dry_g"), "--dry-run",
]) == 0
assert run_meta_harness.main([
    "--scenario", str(base_sc), "--state", str(td / "st_dry_m"),
    "--v0-dir", str(base_sc / "harness"),
    "--baseline-root", str(base_root), "--output-dir", str(td / "out_dry_m"), "--dry-run",
]) == 0

clock = {"now": 100.0}
def reply_fn(body, idx):
    msgs = body.get("messages") or []
    txt = str(msgs[0].get("content", "")) if msgs else ""
    if txt.startswith("Solve "):
        return "solver ok"
    if "Reply with OK" in txt or len(txt) < 80:
        return "OK"
    clock["now"] += 49.0 * 3600.0
    return "```\nFIX_DRC\n```"

with MockUpstreamServer(reply_fn=reply_fn) as srv:
    sc_dir = create_stub_scenario(td / "sc_run", upstream_url=srv.url)
    res = run_gepa.run_gepa(
        scenario=sc_dir,
        state=td / "st_run",
        baseline_root=base_root,
        output_dir=td / "out_run",
        hours=48.0,
        parallel=2,
        expected_response_model="deepseek-v4-1-flash-261017",
        clock=lambda: clock["now"],
    )
    assert res["deadline_reached"] is True
    assert res["winner"]["is_v0"] is True
    import json as _json
    fw = _json.loads((td / "out_run" / "frozen_winner.json").read_text(encoding="utf-8"))
    assert fw["n_tasks"] == 12
print("STDLIB_ONLY_E2E_OK")
"""
            proc = subprocess.run(
                [sys.executable, "-S", "-B", "-c", script, str(td_p / "sub"), str(base_root), str(base_sc)],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"stdlib-only subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("STDLIB_ONLY_E2E_OK", proc.stdout)

    def test_preflight_shared_host_active_containers(self) -> None:
        import getpass
        import subprocess

        pkg_script = Path(_REPO_ROOT) / "scripts" / "package_for_server.sh"
        hb_src = Path(sc.__file__).resolve().parents[1]
        hb_root = hb_src.parent
        me = getpass.getuser()

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            fake_hb = td_p / "hb"
            fake_hb.mkdir()
            os.symlink(hb_src, fake_hb / "src")
            (fake_hb / "scripts").mkdir()
            shutil.copy2(hb_root / "scripts" / "side_exam.py", fake_hb / "scripts" / "side_exam.py")
            copy_v0_harness(fake_hb / "scenarios" / "alw" / "harness")

            shim_bin = td_p / "bin"
            shim_bin.mkdir()
            # Minimal git shim reporting clean 23123b4 commit
            git_shim = shim_bin / "git"
            git_shim.write_text(
                "#!/usr/bin/env bash\n"
                "for a in \"$@\"; do\n"
                "  if [[ \"$a\" == \"rev-parse\" ]]; then echo 23123b4bc2a0b325ab56b97a296469c67d782551; exit 0; fi\n"
                "  if [[ \"$a\" == \"status\" ]]; then exit 0; fi\n"
                "done\n",
                encoding="utf-8",
            )
            os.chmod(git_shim, 0o755)

            # Docker shim controlled via FAKE_PS / FAKE_WDIR / FAKE_MOUNTS env vars
            docker_shim = shim_bin / "docker"
            docker_shim.write_text(
                "#!/usr/bin/env bash\n"
                "case \"$1\" in\n"
                "  image) exit 0 ;;\n"
                "  ps) printf '%s\\n' \"${FAKE_PS:-}\" ;;\n"
                "  inspect)\n"
                "    if [[ \"$*\" == *working_dir* ]]; then printf '%s\\n' \"${FAKE_WDIR:-}\";\n"
                "    else printf '%s\\n' \"${FAKE_MOUNTS:-}\"; fi ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            os.chmod(docker_shim, 0o755)

            workdir = td_p / "my_workdir"
            workdir.mkdir()
            base_env = {
                "PATH": f"{shim_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "HOME": str(td_p / "my_home"),
                "HB_REPO": str(fake_hb),
                "EX_DIR": _REPO_ROOT,
                "WORKDIR": str(workdir),
                "SSAP_UPSTREAM_KEY": "secret-do-not-print",
                "SSAP_GATEWAY": "http://127.0.0.1:9",
            }

            def run_pf(extra_env: dict[str, str]):
                env = {**base_env, **extra_env}
                return subprocess.run(
                    [str(pkg_script), "--preflight"],
                    env=env,
                    capture_output=True,
                    text=True,
                )

            # (a) Another user's hb.run container -> [WARN], rc 0 (also omit EX_DIR to verify standalone --preflight!)
            env_no_ex = {k: v for k, v in base_env.items() if k != "EX_DIR"}
            env_no_ex.update({
                "FAKE_PS": "abc123 colleague_container",
                "FAKE_WDIR": "/localdata/colleague/hb-run/out",
            })
            r_other = subprocess.run(
                [str(pkg_script), "--preflight"],
                env=env_no_ex,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_other.returncode, 0, r_other.stdout + r_other.stderr)
            self.assertIn("[WARN]", r_other.stderr)
            self.assertIn("another user", r_other.stderr)
            self.assertNotIn("secret-do-not-print", r_other.stdout + r_other.stderr)

            # (b) Current user's hb.run container -> [FAIL], rc 1
            r_own = run_pf({
                "FAKE_PS": "def456 my_container",
                "FAKE_WDIR": f"/localdata/{me}/hb-run/out",
            })
            self.assertEqual(r_own.returncode, 1, r_own.stdout + r_own.stderr)
            self.assertIn("[FAIL]", r_own.stderr)

            # (c) Current user's hb.run container + ALLOW_ACTIVE_CONTAINERS=1 -> [WARN], rc 0
            r_allow = run_pf({
                "FAKE_PS": "def456 my_container",
                "FAKE_WDIR": f"/localdata/{me}/hb-run/out",
                "ALLOW_ACTIVE_CONTAINERS": "1",
            })
            self.assertEqual(r_allow.returncode, 0, r_allow.stdout + r_allow.stderr)
            self.assertIn("ALLOW_ACTIVE_CONTAINERS=1", r_allow.stderr)

            # (d) Mount-source fallback matching WORKDIR -> [FAIL], rc 1
            r_mount = run_pf({
                "FAKE_PS": "ghi789 workdir_container",
                "FAKE_WDIR": "",
                "FAKE_MOUNTS": f"{workdir}/states/r0001/out",
            })
            self.assertEqual(r_mount.returncode, 1, r_mount.stdout + r_mount.stderr)
            self.assertIn("[FAIL]", r_mount.stderr)

    def test_single_arm_mh_first_then_gepa_combined_report(self) -> None:
        import subprocess
        from scripts.prepare_server_workdir import prepare_split_scenarios

        pipeline_sh = Path(_REPO_ROOT) / "scripts" / "run_server_pipeline.sh"
        hb_src = Path(sc.__file__).resolve().parents[1]

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            os.environ["STUB_COUNTER_DIR"] = str(td_p / "counters")
            base_sc = create_stub_scenario(td_p / "base_sc")
            workdir = td_p / "work"
            created = prepare_split_scenarios(base_sc, workdir)

            # Prepare MH* frozen output ONLY (no GEPA* yet!)
            mh_out = workdir / "out" / "mh"
            mh_h = copy_v0_harness(mh_out / "frozen_harness")
            (mh_h / "CLAUDE.md").write_text("FIX_DRC FIX_LVS BETTER_PROMPT\n", encoding="utf-8")
            (mh_out / "frozen_winner.json").write_text(
                json.dumps({
                    "hash": "m" * 64,
                    "is_v0": False,
                    "per_task": {t: {"score": 0.55, "outcome": "scored", "lvs_pass": True, "drc_pass": True}
                                 for t in PRACTICE12_TASKS},
                    "gateway_totals": {"requests": 600, "total_tokens": 180_000_000},
                    "wall_clock_seconds": 40000.0,
                }),
                encoding="utf-8",
            )

            # Run MH* alone across all 3 splits -> 40 tasks
            eval_states = workdir / "eval_states"
            for sp in ("heldout14", "remaining14", "practice12"):
                rc = run_40task_eval.main([
                    "run",
                    "--scenario", str(created[sp]),
                    "--split", sp,
                    "--state-root", str(eval_states),
                    "--arm", f"MH*={mh_out}",
                    "--parallel", "4",
                    "--no-gateway",
                    "--expected-response-model", "",
                ])
                self.assertEqual(rc, 0)

            # Run pipeline report with ONLY MH* present -> creates work/report/ AND work/report_mh_only/
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", str(td_p)),
                "HB_REPO": str(hb_src.parent),
                "BASE_SCENARIO": str(base_sc),
                "BASELINE_ROOT": str(td_p / "unused_base"),
                "WORKDIR": str(workdir),
            }
            p_mh_rep = subprocess.run(
                [str(pipeline_sh), "report"], env=env, capture_output=True, text=True
            )
            self.assertEqual(p_mh_rep.returncode, 0, p_mh_rep.stdout + p_mh_rep.stderr)
            self.assertTrue((workdir / "report_mh_only" / "report.json").is_file())
            rep_mh = json.loads((workdir / "report_mh_only" / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_mh["arms"], ["MH*"])
            self.assertEqual(rep_mh["summary"]["MH*"]["splits"]["all40"]["primary_counted"], 40)

            # Now add GEPA* frozen output + 40-task eval -> combined report has BOTH MH* and GEPA*
            gepa_out = workdir / "out" / "gepa"
            gepa_h = copy_v0_harness(gepa_out / "frozen_harness")
            (gepa_h / "CLAUDE.md").write_text("FIX_DRC BETTER_PROMPT\n", encoding="utf-8")
            (gepa_out / "frozen_winner.json").write_text(
                json.dumps({
                    "hash": "g" * 64,
                    "is_v0": False,
                    "per_task": {t: {"score": 0.40, "outcome": "scored", "lvs_pass": True, "drc_pass": True}
                                 for t in PRACTICE12_TASKS},
                    "gateway_totals": {"requests": 400, "total_tokens": 110_000_000},
                    "wall_clock_seconds": 38000.0,
                }),
                encoding="utf-8",
            )
            for sp in ("heldout14", "remaining14", "practice12"):
                rc = run_40task_eval.main([
                    "run",
                    "--scenario", str(created[sp]),
                    "--split", sp,
                    "--state-root", str(eval_states),
                    "--arm", f"GEPA*={gepa_out}",
                    "--parallel", "4",
                    "--no-gateway",
                    "--expected-response-model", "",
                ])
                self.assertEqual(rc, 0)

            p_comb = subprocess.run(
                [str(pipeline_sh), "report"], env=env, capture_output=True, text=True
            )
            self.assertEqual(p_comb.returncode, 0, p_comb.stdout + p_comb.stderr)
            rep_all = json.loads((workdir / "report" / "report.json").read_text(encoding="utf-8"))
            self.assertIn("MH*", rep_all["arms"])
            self.assertIn("GEPA*", rep_all["arms"])
            self.assertEqual(rep_all["summary"]["MH*"]["splits"]["all40"]["primary_counted"], 40)
            self.assertEqual(rep_all["summary"]["GEPA*"]["splits"]["all40"]["primary_counted"], 40)
            # MH-only snapshot stays preserved with only MH*!
            rep_mh_still = json.loads((workdir / "report_mh_only" / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_mh_still["arms"], ["MH*"])


if __name__ == "__main__":
    unittest.main()
