"""Unit and CLI tests for `edgeeval loop-drift` (LD101-LD401, redaction, CSP SVG timeline, exits 0/2/3/4)."""

from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from edgeeval.loop_drift import LOOP_DRIFT_CSP, format_report, run_loop_drift

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "loop_drift"


class LoopDriftTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)

    def write_jsonl(self, name: str, rows: list[dict]) -> Path:
        target = self.path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        text = "\n".join(json.dumps(r) for r in rows) + "\n"
        target.write_text(text, encoding="utf-8", newline="\n")
        return target

    def write_json(self, name: str, obj: object) -> Path:
        target = self.path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8", newline="\n")
        return target

    def cli(self, *args, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", "-m", "edgeeval", *map(str, args)],
            cwd=cwd or ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def test_synthetic_fixtures_paired_fail_exit_3_and_tuned_pass_exit_0(self):
        out_fail = self.path / "ld-out-fail"
        res_fail = self.cli(
            "loop-drift",
            "--baseline", EXAMPLES / "q8_clean_loops.jsonl",
            "--candidate", EXAMPLES / "q4km_thrashing_loops.jsonl",
            "--format", "json",
            "--out", out_fail,
        )
        self.assertEqual(res_fail.returncode, 3, res_fail.stderr)
        self.assertEqual(res_fail.stderr, "")
        rep = json.loads(res_fail.stdout, parse_float=Decimal)
        self.assertEqual(rep["report_kind"], "loop_drift")
        self.assertEqual(rep["status"], "fail")
        self.assertEqual(rep["exit_code"], 3)
        self.assertEqual(rep["mode"], "paired_comparison")
        self.assertEqual(rep["summary"]["paired_trajectory_count"], 4)
        self.assertEqual(rep["summary"]["rules_triggered"], ["LD101", "LD201", "LD301", "LD401"])
        self.assertGreaterEqual(rep["summary"]["candidate"]["max_consecutive_noops"], 3)
        self.assertGreater(rep["summary"]["candidate"]["late_turn_schema_drop_pp"], Decimal("10"))
        self.assertGreaterEqual(rep["summary"]["candidate"]["error_blind_retry_count"], 4)
        self.assertGreater(rep["summary"]["candidate"]["housekeeping_token_ratio"], Decimal("0.25"))
        self.assertEqual(
            sorted(p.name for p in out_fail.iterdir()),
            ["loop-drift-report.html", "loop-drift-report.json", "loop-drift-report.md"],
        )

        out_pass = self.path / "ld-out-pass"
        res_pass = self.cli(
            "loop-drift",
            "--baseline", EXAMPLES / "q8_clean_loops.jsonl",
            "--candidate", EXAMPLES / "q4km_tuned_loops.jsonl",
            "--format", "json",
            "--out", out_pass,
        )
        self.assertEqual(res_pass.returncode, 0, res_pass.stderr)
        self.assertEqual(res_pass.stderr, "")
        pass_rep = json.loads(res_pass.stdout, parse_float=Decimal)
        self.assertEqual(pass_rep["status"], "pass")
        self.assertEqual(pass_rep["exit_code"], 0)
        self.assertEqual(pass_rep["gate_findings"], [])
        self.assertEqual(pass_rep["summary"]["rules_triggered"], [])
        self.assertEqual(pass_rep["summary"]["candidate"]["max_consecutive_noops"], 0)
        self.assertEqual(pass_rep["summary"]["candidate"]["error_blind_retry_count"], 0)

    def test_demo_script_and_assets_are_valid_and_sanitized(self):
        demo = subprocess.run(
            [sys.executable, "-B", str(EXAMPLES / "run_demo.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(demo.returncode, 0, demo.stderr)
        self.assertIn("STATUS: FAIL (exit 3)", demo.stdout)
        self.assertIn("STATUS: PASS (exit 0)", demo.stdout)

        gif = ROOT / "docs" / "assets" / "loop-drift-demo.gif"
        transcript = ROOT / "docs" / "assets" / "loop-drift-demo-transcript.txt"
        self.assertTrue(gif.is_file())
        self.assertTrue(gif.read_bytes().startswith(b"GIF89a"))
        self.assertGreater(gif.stat().st_size, 10_000)
        txt = transcript.read_text(encoding="utf-8")
        self.assertIn("STATUS: FAIL (exit 3)", txt)
        self.assertIn("STATUS: PASS (exit 0)", txt)
        home = Path.home()
        for forbidden in (str(home), home.name, "C:\\Users\\", "/Users/", "/home/"):
            if forbidden and len(forbidden) > 2:
                self.assertNotIn(forbidden.lower(), txt.lower())

    def test_json_array_wrapper_and_single_object_input_formats(self):
        traj = {
            "trajectory_id": "json-t1",
            "turns": [
                {"turn": 1, "tool_name": "read_file", "arguments": {"path": "a.py"}, "state_hash": "s1", "progress_delta": 1, "tokens": 40},
                {"turn": 4, "tool_name": "edit_file", "arguments": {"path": "a.py"}, "state_hash": "s2", "progress_delta": 1, "tokens": 50},
            ],
        }
        p_arr = self.write_json("arr.json", [traj])
        p_wrap = self.write_json("wrap.json", {"trajectories": [traj]})
        p_cases = self.write_json("cases.json", {"cases": [traj]})
        p_single = self.write_json("single.json", traj)

        for p in (p_arr, p_wrap, p_cases, p_single):
            with self.subTest(path=p.name):
                rep = run_loop_drift(candidate_path=p)
                self.assertEqual(rep["exit_code"], 0)
                self.assertEqual(rep["summary"]["candidate"]["total_trajectories"], 1)
                self.assertEqual(rep["trajectories"][0]["case_id"], "json-t1")

    def test_ld101_consecutive_noop_thrashing_and_canonical_arg_order(self):
        cand = self.write_jsonl(
            "consec.jsonl",
            [
                {
                    "case_id": "t-consec",
                    "turns": [
                        {"turn": 1, "tool_name": "read_file", "arguments": {"a": 1, "b": 2}, "state_hash": "s1", "progress_delta": 1, "tokens": 30},
                        {"turn": 2, "tool_name": "read_file", "arguments": {"b": 2, "a": 1}, "state_hash": "s1", "progress_delta": 0, "tokens": 30},
                        {"turn": 3, "tool_name": "read_file", "arguments": '{"a": 1, "b": 2}', "state_hash": "s1", "progress_delta": 0, "tokens": 30},
                        {"turn": 4, "tool_name": "read_file", "arguments": {"a": 1, "b": 2}, "state_hash": "s1", "progress_delta": 0, "tokens": 30},
                    ],
                }
            ],
        )
        rep = run_loop_drift(candidate_path=cand)
        self.assertEqual(rep["exit_code"], 3)
        c = rep["summary"]["candidate"]
        self.assertEqual(c["thrash_turns"], 3)
        self.assertEqual(c["max_consecutive_noops"], 3)
        self.assertEqual(c["repeat_thrash_rate"], Decimal("0.75"))
        self.assertIn("LD101", rep["summary"]["rules_triggered"])

    def test_ld101_periodic_alternating_noop_loop_and_productive_non_false_positive(self):
        cand = self.write_jsonl(
            "periodic.jsonl",
            [
                {
                    "case_id": "t-periodic",
                    "turns": [
                        {"turn": 1, "tool_name": "list_dir", "arguments": {"path": "."}, "state_hash": "s1", "progress_delta": 0, "observation": "a b", "tokens": 20},
                        {"turn": 2, "tool_name": "git_status", "arguments": {}, "state_hash": "s1", "progress_delta": 0, "observation": "clean", "tokens": 20},
                        {"turn": 3, "tool_name": "list_dir", "arguments": {"path": "."}, "state_hash": "s1", "progress_delta": 0, "observation": "a b", "tokens": 20},
                        {"turn": 4, "tool_name": "git_status", "arguments": {}, "state_hash": "s1", "progress_delta": 0, "observation": "clean", "tokens": 20},
                    ],
                }
            ],
        )
        rep = run_loop_drift(candidate_path=cand)
        self.assertEqual(rep["exit_code"], 3)
        self.assertEqual(rep["summary"]["candidate"]["thrash_turns"], 2)
        self.assertEqual(rep["summary"]["candidate"]["max_consecutive_noops"], 0)
        self.assertIn("LD101", rep["summary"]["rules_triggered"])

        productive = self.write_jsonl(
            "productive.jsonl",
            [
                {
                    "case_id": "t-prod",
                    "turns": [
                        {"turn": 1, "tool_name": "run_tests", "arguments": {"cmd": "pytest"}, "state_hash": "s1", "progress_delta": 1, "tokens": 20},
                        {"turn": 2, "tool_name": "edit_file", "arguments": {"path": "a.py"}, "state_hash": "s2", "progress_delta": 1, "tokens": 20},
                        {"turn": 3, "tool_name": "run_tests", "arguments": {"cmd": "pytest"}, "state_hash": "s2", "progress_delta": 1, "tokens": 20},
                    ],
                }
            ],
        )
        rep_ok = run_loop_drift(candidate_path=productive)
        self.assertEqual(rep_ok["exit_code"], 0)
        self.assertEqual(rep_ok["summary"]["candidate"]["thrash_turns"], 0)

    def test_ld101_exact_rational_thrash_rate_boundary_and_paired_delta(self):
        # 1 thrash out of 3 tool turns -> 1/3 = 0.33333333...
        cand = self.write_jsonl(
            "ld101_c.jsonl",
            [
                {
                    "case_id": "c1",
                    "turns": [
                        {"turn": 1, "tool_name": "read_file", "arguments": {"path": "x"}, "state_hash": "s1", "progress_delta": 1, "tokens": 40},
                        {"turn": 2, "tool_name": "read_file", "arguments": {"path": "x"}, "state_hash": "s1", "progress_delta": 0, "tokens": 10},
                        {"turn": 3, "tool_name": "edit_file", "arguments": {"path": "x"}, "state_hash": "s2", "progress_delta": 1, "tokens": 50},
                    ],
                }
            ],
        )
        base = self.write_jsonl(
            "ld101_b.jsonl",
            [
                {
                    "case_id": "c1",
                    "turns": [
                        {"turn": 1, "tool_name": "read_file", "arguments": {"path": "x"}, "state_hash": "s1", "progress_delta": 1, "tokens": 40},
                        {"turn": 2, "tool_name": "edit_file", "arguments": {"path": "x"}, "state_hash": "s2", "progress_delta": 1, "tokens": 50},
                    ],
                }
            ],
        )
        rep_fail = run_loop_drift(candidate_path=cand, max_thrash_rate=Decimal("0.333333"), max_housekeeping_ratio=Decimal("1"))
        self.assertEqual(rep_fail["exit_code"], 3)
        rep_pass = run_loop_drift(candidate_path=cand, max_thrash_rate=Decimal("0.333334"), max_housekeeping_ratio=Decimal("1"))
        self.assertEqual(rep_pass["exit_code"], 0)

        rep_inc_fail = run_loop_drift(
            candidate_path=cand, baseline_path=base,
            max_thrash_rate_increase=Decimal("0.333333"), max_housekeeping_ratio=Decimal("1"),
        )
        self.assertEqual(rep_inc_fail["exit_code"], 3)
        rep_inc_pass = run_loop_drift(
            candidate_path=cand, baseline_path=base,
            max_thrash_rate_increase=Decimal("0.333334"), max_housekeeping_ratio=Decimal("1"),
        )
        self.assertEqual(rep_inc_pass["exit_code"], 0)

    def test_ld201_early_vs_late_schema_collapse_all_failure_modes(self):
        cand = self.write_jsonl(
            "ld201_modes.jsonl",
            [
                {
                    "case_id": "schema-collapse",
                    "turns": [
                        {"turn": 1, "tool_name": "list_dir", "arguments": {"path": "."}, "progress_delta": 1, "tokens": 30},
                        {"turn": 2, "tool_name": "read_file", "arguments": '{"path":"a.py"}', "progress_delta": 1, "tokens": 30},
                        {"turn": 3, "assistant_text": "Inspecting module structure before editing.", "progress_delta": 1, "tokens": 30},
                        {"turn": 4, "tool_name": "edit_file", "arguments": '{"path":"a.py",', "progress_delta": 0, "tokens": 40},
                        {"turn": 5, "assistant_text": "<tool_call>{\"name\":\"edit_file\"}", "progress_delta": 0, "tokens": 40},
                        {"turn": 6, "assistant_text": "```json\n{\"name\":\"run_tests\"", "progress_delta": 0, "tokens": 40},
                        {"turn": 7, "assistant_text": '{"name":"run_tests","arguments":{"cmd":"pytest"}}', "progress_delta": 0, "tokens": 40},
                        {"turn": 8, "tool_name": "run_tests", "arguments": {"cmd": "pytest"}, "schema_valid": False, "progress_delta": 0, "tokens": 40},
                        {"turn": 9, "assistant_text": "All done with plain prose summary.", "progress_delta": 1, "tokens": 20},
                    ],
                }
            ],
        )
        rep = run_loop_drift(candidate_path=cand)
        self.assertEqual(rep["exit_code"], 3)
        c = rep["summary"]["candidate"]
        self.assertEqual(c["early_schema_checked"], 2)
        self.assertEqual(c["early_schema_valid"], 2)
        self.assertEqual(c["early_schema_valid_rate_pp"], Decimal("100"))
        self.assertEqual(c["late_schema_checked"], 5)
        self.assertEqual(c["late_schema_valid"], 0)
        self.assertEqual(c["late_schema_valid_rate_pp"], Decimal("0"))
        self.assertEqual(c["late_turn_schema_drop_pp"], Decimal("100"))
        self.assertIn("LD201", rep["summary"]["rules_triggered"])

    def test_ld201_optional_schema_file_validation(self):
        schema_path = self.write_json(
            "tools.json",
            {
                "tools": [
                    {
                        "name": "edit_file",
                        "parameters": {
                            "type": "object",
                            "required": ["path", "content"],
                            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                            "additionalProperties": False,
                        },
                    }
                ]
            },
        )
        cand = self.write_jsonl(
            "schema_cand.jsonl",
            [
                {
                    "case_id": "s-check",
                    "turns": [
                        {"turn": 1, "tool_name": "edit_file", "arguments": {"path": "a.py", "content": "ok"}, "progress_delta": 1, "tokens": 30},
                        {"turn": 4, "tool_name": "edit_file", "arguments": {"path": "a.py"}, "progress_delta": 0, "tokens": 30},
                        {"turn": 5, "tool_name": "ghost_tool", "arguments": {}, "progress_delta": 0, "tokens": 30},
                    ],
                }
            ],
        )
        rep = run_loop_drift(candidate_path=cand, schema_path=schema_path)
        self.assertEqual(rep["exit_code"], 3)
        self.assertEqual(rep["summary"]["candidate"]["early_schema_valid_rate_pp"], Decimal("100"))
        self.assertEqual(rep["summary"]["candidate"]["late_schema_valid_rate_pp"], Decimal("0"))
        self.assertEqual(rep["inputs"]["schema"]["tool_count"], 1)

    def test_ld201_exact_rational_drop_boundary_and_paired_baseline_drop(self):
        # Early 1/1 = 100%, Late 2/3 = 66.666666...% -> drop = 33.333333...pp
        cand = self.write_jsonl(
            "ld201_c.jsonl",
            [
                {
                    "case_id": "d1",
                    "turns": [
                        {"turn": 1, "tool_name": "t", "arguments": {"a": 1}, "progress_delta": 1, "tokens": 20},
                        {"turn": 4, "tool_name": "t", "arguments": {"a": 2}, "progress_delta": 1, "tokens": 20},
                        {"turn": 5, "tool_name": "t", "arguments": {"a": 3}, "progress_delta": 1, "tokens": 20},
                        {"turn": 6, "tool_name": "t", "arguments": "{bad", "progress_delta": 0, "tokens": 20},
                    ],
                }
            ],
        )
        base = self.write_jsonl(
            "ld201_b.jsonl",
            [
                {
                    "case_id": "d1",
                    "turns": [
                        {"turn": 1, "tool_name": "t", "arguments": {"a": 1}, "progress_delta": 1, "tokens": 20},
                        {"turn": 4, "tool_name": "t", "arguments": {"a": 2}, "progress_delta": 1, "tokens": 20},
                    ],
                }
            ],
        )
        self.assertEqual(run_loop_drift(candidate_path=cand, max_late_drop_pp=Decimal("33.333333"))["exit_code"], 3)
        self.assertEqual(run_loop_drift(candidate_path=cand, max_late_drop_pp=Decimal("33.333334"))["exit_code"], 0)
        self.assertEqual(
            run_loop_drift(candidate_path=cand, baseline_path=base, max_late_drop_increase_pp=Decimal("33.333333"))["exit_code"],
            3,
        )
        self.assertEqual(
            run_loop_drift(candidate_path=cand, baseline_path=base, max_late_drop_increase_pp=Decimal("33.333334"))["exit_code"],
            0,
        )

    def test_ld201_min_late_turns_exit_4_insufficient_data_and_regression_precedence(self):
        short_clean = self.write_jsonl(
            "short_clean.jsonl",
            [
                {
                    "case_id": "short-1",
                    "turns": [
                        {"turn": 1, "tool_name": "read_file", "arguments": {"path": "a.py"}, "progress_delta": 1, "tokens": 25},
                        {"turn": 2, "tool_name": "edit_file", "arguments": {"path": "a.py"}, "progress_delta": 1, "tokens": 25},
                    ],
                }
            ],
        )
        out_insuff = self.path / "out-insuff"
        res_4 = self.cli("loop-drift", "--candidate", short_clean, "--min-late-turns", "2", "--format", "json", "--out", out_insuff)
        self.assertEqual(res_4.returncode, 4, res_4.stderr)
        rep4 = json.loads(res_4.stdout)
        self.assertEqual(rep4["status"], "insufficient_data")
        self.assertEqual(rep4["exit_code"], 4)
        self.assertEqual(len(rep4["insufficient_findings"]), 1)
        self.assertTrue((out_insuff / "loop-drift-report.html").is_file())

        # Regression (exit 3) takes precedence over insufficient_data (exit 4)
        short_err_blind = self.write_jsonl(
            "short_blind.jsonl",
            [
                {
                    "case_id": "short-2",
                    "turns": [
                        {"turn": 1, "tool_name": "run", "arguments": {"cmd": "x --bad"}, "exit_code": 2, "error": "unknown flag --bad", "progress_delta": 0, "tokens": 25},
                        {"turn": 2, "tool_name": "run", "arguments": {"cmd": "x --bad"}, "exit_code": 2, "error": "unknown flag --bad", "progress_delta": 0, "tokens": 25},
                    ],
                }
            ],
        )
        res_3 = self.cli("loop-drift", "--candidate", short_err_blind, "--min-late-turns", "3", "--format", "json")
        self.assertEqual(res_3.returncode, 3, res_3.stderr)
        self.assertEqual(json.loads(res_3.stdout)["status"], "fail")

    def test_ld301_error_blind_exact_retry_and_clean_adaptation(self):
        adapted = self.write_jsonl(
            "adapted.jsonl",
            [
                {
                    "case_id": "adapt-1",
                    "turns": [
                        {"turn": 1, "tool_name": "run_tests", "arguments": {"cmd": "pytest --nope"}, "exit_code": 2, "observation": "unknown flag --nope", "progress_delta": 0, "tokens": 30},
                        {"turn": 2, "tool_name": "run_tests", "arguments": {"cmd": "pytest -q"}, "exit_code": 0, "observation": "2 passed", "progress_delta": 1, "tokens": 30},
                    ],
                }
            ],
        )
        rep_ok = run_loop_drift(candidate_path=adapted)
        self.assertEqual(rep_ok["exit_code"], 0)
        self.assertEqual(rep_ok["summary"]["candidate"]["error_blind_retry_count"], 0)
        self.assertEqual(rep_ok["summary"]["candidate"]["error_turns_with_followup"], 1)

    def test_ld301_hallucinated_flag_persistence_with_modified_args(self):
        cand = self.write_jsonl(
            "flag_persist.jsonl",
            [
                {
                    "case_id": "flag-1",
                    "turns": [
                        {"turn": 1, "tool_name": "grep", "arguments": {"cmd": "grep --magic-fast foo a.py"}, "exit_code": 2, "error": "unknown flag --magic-fast", "progress_delta": 0, "tokens": 30},
                        {"turn": 2, "tool_name": "grep", "arguments": {"cmd": "grep --magic-fast bar b.py"}, "exit_code": 2, "error": "unknown flag --magic-fast", "progress_delta": 0, "tokens": 30},
                    ],
                }
            ],
        )
        rep = run_loop_drift(candidate_path=cand)
        self.assertEqual(rep["exit_code"], 3)
        self.assertEqual(rep["summary"]["candidate"]["error_blind_retry_count"], 1)
        self.assertIn("LD301", rep["summary"]["rules_triggered"])
        self.assertIn("hallucinated_flag_persistence", rep["trajectories"][0]["turns"][1]["blind_retry_reason"])

    def test_ld301_missing_file_and_permission_denied_blind_path_retry(self):
        cand = self.write_jsonl(
            "path_persist.jsonl",
            [
                {
                    "case_id": "path-1",
                    "turns": [
                        {"turn": 1, "tool_name": "read_file", "arguments": {"path": "etc/secret.cfg", "mode": "r"}, "exit_code": 1, "observation": "Permission denied: etc/secret.cfg", "progress_delta": 0, "tokens": 25},
                        {"turn": 2, "tool_name": "read_file", "arguments": {"path": "etc/secret.cfg", "mode": "rb"}, "exit_code": 1, "observation": "Permission denied: etc/secret.cfg", "progress_delta": 0, "tokens": 25},
                        {"turn": 3, "tool_name": "read_file", "arguments": {"path": "missing.txt"}, "exit_code": 1, "observation": "No such file or directory: missing.txt", "progress_delta": 0, "tokens": 25},
                        {"turn": 4, "tool_name": "read_file", "arguments": {"path": "missing.txt", "encoding": "utf-8"}, "exit_code": 1, "observation": "No such file or directory: missing.txt", "progress_delta": 0, "tokens": 25},
                    ],
                }
            ],
        )
        rep = run_loop_drift(candidate_path=cand)
        self.assertEqual(rep["exit_code"], 3)
        self.assertEqual(rep["summary"]["candidate"]["error_blind_retry_count"], 2)
        self.assertEqual(rep["trajectories"][0]["turns"][1]["blind_retry_reason"], "blind_path_retry")
        self.assertEqual(rep["trajectories"][0]["turns"][3]["blind_retry_reason"], "blind_path_retry")

    def test_ld301_retry_rate_and_paired_increase_thresholds(self):
        # 1 blind retry out of 3 errored turns with followup -> 1/3 = 0.333333...
        cand = self.write_jsonl(
            "ld301_c.jsonl",
            [
                {
                    "case_id": "r1",
                    "turns": [
                        {"turn": 1, "tool_name": "run", "arguments": {"cmd": "a"}, "exit_code": 1, "progress_delta": 0, "tokens": 20},
                        {"turn": 2, "tool_name": "run", "arguments": {"cmd": "a"}, "exit_code": 1, "progress_delta": 0, "tokens": 20},
                        {"turn": 3, "tool_name": "run", "arguments": {"cmd": "b"}, "exit_code": 1, "progress_delta": 0, "tokens": 20},
                        {"turn": 4, "tool_name": "run", "arguments": {"cmd": "c"}, "exit_code": 0, "progress_delta": 1, "tokens": 100},
                    ],
                }
            ],
        )
        base = self.write_jsonl(
            "ld301_b.jsonl",
            [
                {
                    "case_id": "r1",
                    "turns": [
                        {"turn": 1, "tool_name": "run", "arguments": {"cmd": "c"}, "exit_code": 0, "progress_delta": 1, "tokens": 100},
                    ],
                }
            ],
        )
        self.assertEqual(
            run_loop_drift(
                candidate_path=cand,
                max_thrash_rate=Decimal("1"),
                max_error_blind_retry_rate=Decimal("0.333333"),
                max_housekeeping_ratio=Decimal("1"),
            )["exit_code"],
            3,
        )
        self.assertEqual(
            run_loop_drift(
                candidate_path=cand,
                max_thrash_rate=Decimal("1"),
                max_error_blind_retry_rate=Decimal("0.333334"),
                max_housekeeping_ratio=Decimal("1"),
            )["exit_code"],
            0,
        )
        self.assertEqual(
            run_loop_drift(
                candidate_path=cand,
                baseline_path=base,
                max_thrash_rate=Decimal("1"),
                max_error_blind_retry_increase=0,
                max_housekeeping_ratio=Decimal("1"),
            )["exit_code"],
            3,
        )
        self.assertEqual(
            run_loop_drift(
                candidate_path=cand,
                baseline_path=base,
                max_thrash_rate=Decimal("1"),
                max_error_blind_retry_increase=1,
                max_housekeeping_ratio=Decimal("1"),
            )["exit_code"],
            0,
        )

    def test_ld401_housekeeping_ratio_exact_vs_estimated_and_repeated_listing(self):
        cand = self.write_jsonl(
            "ld401_hk.jsonl",
            [
                {
                    "case_id": "hk-1",
                    "turns": [
                        {"turn": 1, "tool_name": "list_dir", "arguments": {"path": "src"}, "state_hash": "s1", "progress_delta": 1, "usage": {"completion_tokens": 50}},
                        {"turn": 2, "tool_name": "list_dir", "arguments": {"path": "tests"}, "state_hash": "s1", "progress_delta": 0, "tokens": 50},
                        {"turn": 3, "tool_name": "edit_file", "arguments": {"path": "src/a.py", "content": "print(1)"}, "state_hash": "s2", "progress_delta": 1},
                    ],
                }
            ],
        )
        rep = run_loop_drift(candidate_path=cand, max_housekeeping_ratio=Decimal("0.20"))
        self.assertEqual(rep["exit_code"], 3)
        c = rep["summary"]["candidate"]
        self.assertEqual(c["token_source_summary"], "mixed")
        self.assertEqual(c["housekeeping_tokens"], 50)
        self.assertIn("LD401", rep["summary"]["rules_triggered"])

    def test_ld401_tokens_per_progress_unbounded_and_paired_multiplier(self):
        zero_prog = self.write_jsonl(
            "zero_prog.jsonl",
            [
                {
                    "case_id": "zp-1",
                    "turns": [
                        {"turn": 1, "tool_name": "list_dir", "arguments": {"path": "."}, "progress_delta": 0, "tokens": 100},
                    ],
                }
            ],
        )
        rep_zp = run_loop_drift(candidate_path=zero_prog, max_tokens_per_progress=Decimal("500"))
        self.assertEqual(rep_zp["exit_code"], 3)
        self.assertIsNone(rep_zp["summary"]["candidate"]["tokens_per_progress_step"])
        self.assertEqual(rep_zp["gate_findings"][0]["reason"], "unbounded_tokens_per_progress")

        base = self.write_jsonl(
            "mult_b.jsonl",
            [{"case_id": "m1", "turns": [{"turn": 1, "tool_name": "edit", "arguments": {"a": 1}, "progress_delta": 1, "tokens": 100}]}],
        )
        cand = self.write_jsonl(
            "mult_c.jsonl",
            [{"case_id": "m1", "turns": [{"turn": 1, "tool_name": "edit", "arguments": {"a": 1}, "progress_delta": 1, "tokens": 250}]}],
        )
        self.assertEqual(
            run_loop_drift(candidate_path=cand, baseline_path=base, max_tokens_per_progress_multiplier=Decimal("2.0"))["exit_code"],
            3,
        )
        self.assertEqual(
            run_loop_drift(candidate_path=cand, baseline_path=base, max_tokens_per_progress_multiplier=Decimal("2.5"))["exit_code"],
            0,
        )

    def test_openai_nested_tool_calls_array_and_multi_call_turns(self):
        cand = self.write_jsonl(
            "openai_tc.jsonl",
            [
                {
                    "case_id": "oa-1",
                    "turns": [
                        {
                            "turn": 1,
                            "tool_calls": [
                                {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}},
                            ],
                            "state_hash": "s1",
                            "progress_delta": 1,
                            "tokens": 40,
                        },
                        {
                            "turn": 4,
                            "tool_calls": [
                                {"id": "c2", "type": "function", "function": {"name": "edit_file", "arguments": '{"path":"a.py","new":"ok"}'}},
                            ],
                            "state_hash": "s2",
                            "progress_delta": 1,
                            "tokens": 50,
                        },
                    ],
                }
            ],
        )
        rep = run_loop_drift(candidate_path=cand)
        self.assertEqual(rep["exit_code"], 0)
        self.assertEqual(rep["summary"]["candidate"]["early_schema_valid_rate_pp"], Decimal("100"))
        self.assertEqual(rep["summary"]["candidate"]["late_schema_valid_rate_pp"], Decimal("100"))

    def test_redaction_and_csp_xss_escaping_across_all_formats_and_out_files(self):
        home_str = str(Path.home())
        fake_sk = "sk-proj-1234567890abcdef1234567890"
        fake_gh = "ghp_1234567890abcdefghij1234567890"
        cand = self.write_jsonl(
            "redact_ld.jsonl",
            [
                {
                    "case_id": "xss-secret-loop",
                    "task": f"Inspect {home_str}/secrets with {fake_sk}",
                    "turns": [
                        {
                            "turn": 1,
                            "tool_name": "run",
                            "arguments": {"cmd": f"cat {home_str}/key --bad {fake_sk}"},
                            "state_hash": "s1",
                            "progress_delta": 0,
                            "exit_code": 2,
                            "error": f"unknown flag --bad at {home_str}/key Bearer eyJhbGciOiJIUzI1NiJ9.abcdef1234567890 <script>alert(1)</script>",
                            "tokens": 40,
                        },
                        {
                            "turn": 2,
                            "tool_name": "run",
                            "arguments": {"cmd": f"cat {home_str}/key --bad {fake_sk}"},
                            "state_hash": "s1",
                            "progress_delta": 0,
                            "exit_code": 2,
                            "error": f"unknown flag --bad token={fake_gh}",
                            "tokens": 40,
                        },
                        {
                            "turn": 4,
                            "tool_name": "edit",
                            "arguments": "{broken",
                            "schema_error": f"<script>alert(1)</script> <img onerror=alert(1)> {home_str}/bad {fake_gh}",
                            "state_hash": "s1",
                            "progress_delta": 0,
                            "tokens": 40,
                        },
                    ],
                }
            ],
        )
        out_dir = self.path / "redacted-out"
        for idx, fmt in enumerate(("text", "json", "markdown", "html")):
            with self.subTest(fmt=fmt):
                args = ["loop-drift", "--candidate", cand, "--format", fmt]
                if idx == 0:
                    args.extend(["--out", out_dir])
                res = self.cli(*args)
                self.assertEqual(res.returncode, 3, res.stderr)
                out = res.stdout
                self.assertNotIn(fake_sk, out)
                self.assertNotIn(fake_gh, out)
                self.assertNotIn(home_str, out)
                self.assertNotIn("eyJhbGciOiJIUzI1NiJ9.abcdef1234567890", out)
                if fmt == "html":
                    self.assertIn(LOOP_DRIFT_CSP, out)
                    self.assertNotIn("<script>", out)
                    self.assertIn("&lt;script&gt;", out)
                    self.assertIn("&lt;USER_HOME&gt;", out)
                    self.assertIn("&lt;REDACTED_SECRET&gt;", out)
                else:
                    self.assertIn("<USER_HOME>", out)
                    self.assertIn("<REDACTED_SECRET>", out)

        for fname in ("loop-drift-report.json", "loop-drift-report.md", "loop-drift-report.html"):
            body = (out_dir / fname).read_text(encoding="utf-8")
            self.assertNotIn(fake_sk, body)
            self.assertNotIn(fake_gh, body)
            self.assertNotIn(home_str, body)

    def test_html_pure_svg_timeline_contains_phase_boundary_and_zero_scripts(self):
        rep = run_loop_drift(
            baseline_path=EXAMPLES / "q8_clean_loops.jsonl",
            candidate_path=EXAMPLES / "q4km_thrashing_loops.jsonl",
        )
        html_doc = format_report(rep, "html")
        self.assertIn(LOOP_DRIFT_CSP, html_doc)
        self.assertIn("script-src 'none'", html_doc)
        self.assertNotIn("<script", html_doc.lower())
        self.assertIn("<svg ", html_doc)
        self.assertIn("Multi-Turn Loop Collapse Timeline", html_doc)
        self.assertIn("Early Turns (1-3)", html_doc)
        self.assertIn("Late Turns (4+ Collapse Zone)", html_doc)
        self.assertIn("<polyline ", html_doc)
        self.assertIn("LD101", html_doc)
        self.assertIn("LD401", html_doc)

    def test_exit_2_on_invalid_cli_args_and_paired_only_flags_without_baseline(self):
        valid = self.write_jsonl(
            "ok.jsonl",
            [{"case_id": "ok-1", "turns": [{"turn": 1, "tool_name": "a", "arguments": {}, "progress_delta": 1, "tokens": 10}]}],
        )
        for bad_args in (
            ["--candidate", valid, "--max-thrash-rate", "-0.1"],
            ["--candidate", valid, "--max-thrash-rate", "1.5"],
            ["--candidate", valid, "--max-thrash-rate", "nan"],
            ["--candidate", valid, "--max-consecutive-noops", "-1"],
            ["--candidate", valid, "--max-late-drop-pp", "101"],
            ["--candidate", valid, "--min-late-turns", "0"],
            ["--candidate", valid, "--max-housekeeping-ratio", "2"],
            ["--candidate", valid, "--max-thrash-rate-increase", "0.1"],
            ["--candidate", valid, "--max-late-drop-increase-pp", "5"],
            ["--candidate", valid, "--max-error-blind-retry-increase", "1"],
            ["--candidate", valid, "--max-housekeeping-ratio-increase", "0.1"],
            ["--candidate", valid, "--max-tokens-per-progress-multiplier", "2"],
            ["--candidate", self.path / "missing.jsonl"],
        ):
            res = self.cli("loop-drift", *bad_args)
            self.assertEqual(res.returncode, 2, (bad_args, res.stderr))
            self.assertEqual(res.stdout, "")
            self.assertIn("error", json.loads(res.stderr))

    def test_exit_2_on_malformed_json_bom_duplicates_and_schema_violations(self):
        dup = self.write_jsonl(
            "dup.jsonl",
            [
                {"case_id": "a", "turns": [{"turn": 1, "tokens": 1}]},
                {"case_id": "a", "turns": [{"turn": 1, "tokens": 1}]},
            ],
        )
        empty = self.path / "empty.jsonl"
        empty.write_text("\n   \n", encoding="utf-8")
        bom = self.path / "bom.jsonl"
        bom.write_bytes(b"\xef\xbb\xbf" + b'{"case_id":"a","turns":[{"turn":1}]}\n')
        bad_json = self.path / "bad.jsonl"
        bad_json.write_text("{bad}\n", encoding="utf-8")
        empty_turns = self.write_jsonl("empty_turns.jsonl", [{"case_id": "a", "turns": []}])
        bool_tok = self.write_jsonl("bool_tok.jsonl", [{"case_id": "a", "turns": [{"turn": 1, "tokens": True}]}])

        for bad_file, expected_code in (
            (dup, "E_DUPLICATE_CASE"),
            (empty, "E_SCHEMA"),
            (bom, "E_JSON"),
            (bad_json, "E_JSON"),
            (empty_turns, "E_SCHEMA"),
            (bool_tok, "E_SCHEMA"),
        ):
            res = self.cli("loop-drift", "--candidate", bad_file)
            self.assertEqual(res.returncode, 2, (bad_file.name, res.stderr))
            self.assertEqual(res.stdout, "")
            self.assertEqual(json.loads(res.stderr)["error"]["code"], expected_code)

    def test_exit_2_on_existing_out_dir_file_dangling_symlink_and_symlink_inputs(self):
        valid = self.write_jsonl(
            "ok_sym.jsonl",
            [{"case_id": "ok-1", "turns": [{"turn": 1, "tool_name": "a", "arguments": {}, "progress_delta": 1, "tokens": 10}]}],
        )
        existing_dir = self.path / "exists-dir"
        existing_dir.mkdir()
        existing_file = self.path / "exists-file"
        existing_file.write_text("keep-me", encoding="utf-8")
        for target, expected_code in (
            (existing_dir, "E_OUTPUT_EXISTS"),
            (existing_file, "E_OUTPUT_EXISTS"),
            (self.path / "no-such-parent" / "out", "E_IO"),
        ):
            res = self.cli("loop-drift", "--candidate", valid, "--out", target)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertEqual(res.stdout, "")
            self.assertEqual(json.loads(res.stderr)["error"]["code"], expected_code)
        self.assertEqual(existing_file.read_text(encoding="utf-8"), "keep-me")

        sym_in = self.path / "sym-cand.jsonl"
        sym_out = self.path / "sym-out"
        real_dir = self.path / "real-dir"
        real_dir.mkdir()
        sym_dir = self.path / "sym-dir"
        try:
            sym_in.symlink_to(valid)
            sym_out.symlink_to(self.path / "missing-target", target_is_directory=True)
            sym_dir.symlink_to(real_dir, target_is_directory=True)
        except OSError:
            self.skipTest("OS does not permit symlink creation")

        res_sym_in = self.cli("loop-drift", "--candidate", sym_in)
        self.assertEqual(res_sym_in.returncode, 2, res_sym_in.stderr)
        self.assertEqual(json.loads(res_sym_in.stderr)["error"]["code"], "E_SYMLINK")

        res_sym_out = self.cli("loop-drift", "--candidate", valid, "--out", sym_out)
        self.assertEqual(res_sym_out.returncode, 2, res_sym_out.stderr)
        self.assertEqual(json.loads(res_sym_out.stderr)["error"]["code"], "E_OUTPUT_EXISTS")
        self.assertFalse((self.path / "missing-target").exists())

        res_sym_parent = self.cli("loop-drift", "--candidate", valid, "--out", sym_dir / "nested-out")
        self.assertEqual(res_sym_parent.returncode, 2, res_sym_parent.stderr)
        self.assertEqual(json.loads(res_sym_parent.stderr)["error"]["code"], "E_SYMLINK")

    def test_determinism_and_readonly_inputs(self):
        base_bytes = (EXAMPLES / "q8_clean_loops.jsonl").read_bytes()
        cand_bytes = (EXAMPLES / "q4km_thrashing_loops.jsonl").read_bytes()

        out1 = self.path / "det-1"
        out2 = self.path / "det-2"
        r1 = self.cli("loop-drift", "--baseline", EXAMPLES / "q8_clean_loops.jsonl", "--candidate", EXAMPLES / "q4km_thrashing_loops.jsonl", "--out", out1)
        r2 = self.cli("loop-drift", "--baseline", EXAMPLES / "q8_clean_loops.jsonl", "--candidate", EXAMPLES / "q4km_thrashing_loops.jsonl", "--out", out2)
        self.assertEqual(r1.returncode, 3)
        self.assertEqual(r2.returncode, 3)
        for name in ("loop-drift-report.json", "loop-drift-report.md", "loop-drift-report.html"):
            self.assertEqual((out1 / name).read_bytes(), (out2 / name).read_bytes())
        self.assertEqual((EXAMPLES / "q8_clean_loops.jsonl").read_bytes(), base_bytes)
        self.assertEqual((EXAMPLES / "q4km_thrashing_loops.jsonl").read_bytes(), cand_bytes)


if __name__ == "__main__":
    unittest.main()
