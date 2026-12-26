"""Unit and CLI tests for `edgeeval think-budget` (TB101/TB201/TB301, redaction, CSP SVG HTML, exits 0/3/2)."""

from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from edgeeval.think_budget import THINK_BUDGET_CSP, run_think_budget

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "think_budget"


class ThinkBudgetTests(unittest.TestCase):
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
        out_fail = self.path / "tb-out-fail"
        res_fail = self.cli(
            "think-budget",
            "--baseline", EXAMPLES / "q8_baseline.jsonl",
            "--candidate", EXAMPLES / "q4_degenerated.jsonl",
            "--format", "json",
            "--out", out_fail,
        )
        self.assertEqual(res_fail.returncode, 3, res_fail.stderr)
        self.assertEqual(res_fail.stderr, "")
        rep = json.loads(res_fail.stdout, parse_float=Decimal)
        self.assertEqual(rep["report_kind"], "think_budget")
        self.assertEqual(rep["status"], "fail")
        self.assertEqual(rep["exit_code"], 3)
        self.assertEqual(rep["mode"], "paired_comparison")
        self.assertEqual(rep["summary"]["paired_case_count"], 10)
        self.assertEqual(rep["summary"]["rules_triggered"], ["TB101", "TB201", "TB301"])
        self.assertEqual(rep["summary"]["candidate"]["unclosed_cases"], 2)
        self.assertEqual(rep["summary"]["candidate"]["unclosed_rate_pp"], Decimal("20"))
        self.assertEqual(rep["summary"]["candidate"]["loop_cases"], 2)
        self.assertEqual(rep["summary"]["candidate"]["loop_rate_pp"], Decimal("20"))
        self.assertEqual(rep["summary"]["deltas"]["unclosed_rate_delta_pp"], Decimal("20"))
        self.assertEqual(rep["summary"]["deltas"]["loop_rate_delta_pp"], Decimal("20"))
        self.assertGreater(rep["summary"]["deltas"]["mean_think_to_answer_ratio_delta"], Decimal("2"))
        self.assertEqual(
            sorted(p.name for p in out_fail.iterdir()),
            ["think-budget-report.html", "think-budget-report.json", "think-budget-report.md"],
        )

        html_text = (out_fail / "think-budget-report.html").read_text(encoding="utf-8")
        self.assertIn(THINK_BUDGET_CSP, html_text)
        self.assertIn("default-src 'none'; style-src 'unsafe-inline'; img-src data:; script-src 'none'", html_text)
        self.assertIn("<svg ", html_text)
        self.assertIn("Mean Think:Answer Ratio", html_text)
        self.assertIn("Unclosed &lt;think&gt; Rate", html_text)
        self.assertIn("Repetition Loop Rate", html_text)
        self.assertNotIn("<script", html_text.lower())

        out_pass = self.path / "tb-out-pass"
        res_pass = self.cli(
            "think-budget",
            "--baseline", EXAMPLES / "q8_baseline.jsonl",
            "--candidate", EXAMPLES / "q4_tuned.jsonl",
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
        self.assertEqual(pass_rep["summary"]["candidate"]["unclosed_cases"], 0)
        self.assertEqual(pass_rep["summary"]["candidate"]["loop_cases"], 0)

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

        gif = ROOT / "docs" / "assets" / "think-budget-demo.gif"
        transcript = ROOT / "docs" / "assets" / "think-budget-demo-transcript.txt"
        self.assertTrue(gif.is_file())
        self.assertTrue(gif.read_bytes().startswith(b"GIF89a"))
        txt = transcript.read_text(encoding="utf-8")
        self.assertIn("STATUS: FAIL (exit 3)", txt)
        self.assertIn("STATUS: PASS (exit 0)", txt)
        home = Path.home()
        for forbidden in (str(home), home.name, "C:\\Users\\", "/Users/", "/home/"):
            if forbidden and len(forbidden) > 2:
                self.assertNotIn(forbidden.lower(), txt.lower())

    def test_all_thinking_tag_styles_reasoning_content_and_exact_vs_estimated_tokens(self):
        cand = self.write_jsonl(
            "tags_and_tokens.jsonl",
            [
                {
                    "case_id": "tag-think-exact",
                    "content": "<think>Need weather for Paris.</think>Sunny, 22C.",
                    "finish_reason": "stop",
                    "usage": {"reasoning_tokens": 20, "completion_tokens": 30},
                },
                {
                    "case_id": "tag-pipe-thought-nested-exact",
                    "content": "<|thought|>Convert 10 km to miles.<|/thought|>About 6.2 miles.",
                    "finish_reason": "stop",
                    "usage": {
                        "completion_tokens": 25,
                        "completion_tokens_details": {"reasoning_tokens": 15},
                    },
                },
                {
                    "case_id": "tag-thought-estimated",
                    "content": "<thought>Check simple addition two plus two equals four.</thought>The answer is 4.",
                    "finish_reason": "stop",
                },
                {
                    "case_id": "prefilled-close-think",
                    "content": "Prefilled open tag reasoning finished cleanly.</think>Done.",
                    "finish_reason": "stop",
                    "usage": {"reasoning_tokens": 12, "answer_tokens": 6},
                },
                {
                    "case_id": "reasoning-content-with-tool-call-est",
                    "reasoning_content": "User asked to set an alarm for 08:00.",
                    "content": "",
                    "tool_calls": [{"name": "set_alarm", "arguments": {"hour": 8, "minute": 0}}],
                    "finish_reason": "tool_calls",
                },
                {
                    "case_id": "no-think-exact",
                    "content": "Direct answer without thinking block.",
                    "finish_reason": "stop",
                    "usage": {"completion_tokens": 10},
                },
            ],
        )
        rep = run_think_budget(candidate_path=cand)
        self.assertEqual(rep["status"], "pass")
        self.assertEqual(rep["summary"]["candidate"]["token_source_summary"], "mixed")
        self.assertEqual(rep["summary"]["candidate"]["exact_token_cases"], 4)
        self.assertEqual(rep["summary"]["candidate"]["estimated_token_cases"], 2)

        by_id = {c["case_id"]: c for c in rep["cases"]}
        self.assertEqual(by_id["tag-think-exact"]["tag_style"], "<think>")
        self.assertEqual(by_id["tag-think-exact"]["token_source"], "exact")
        self.assertEqual(by_id["tag-think-exact"]["think_tokens"], 20)
        self.assertEqual(by_id["tag-think-exact"]["answer_tokens"], 10)
        self.assertEqual(by_id["tag-think-exact"]["think_to_answer_ratio"], Decimal("2"))

        self.assertEqual(by_id["tag-pipe-thought-nested-exact"]["tag_style"], "<|thought|>")
        self.assertEqual(by_id["tag-pipe-thought-nested-exact"]["token_source"], "exact")
        self.assertEqual(by_id["tag-pipe-thought-nested-exact"]["think_tokens"], 15)
        self.assertEqual(by_id["tag-pipe-thought-nested-exact"]["answer_tokens"], 10)

        self.assertEqual(by_id["tag-thought-estimated"]["tag_style"], "<thought>")
        self.assertEqual(by_id["tag-thought-estimated"]["token_source"], "estimated")
        self.assertGreater(by_id["tag-thought-estimated"]["think_tokens"], 0)
        self.assertGreater(by_id["tag-thought-estimated"]["answer_tokens"], 0)

        self.assertEqual(by_id["prefilled-close-think"]["tag_style"], "<think>")
        self.assertFalse(by_id["prefilled-close-think"]["has_unclosed_think"])
        self.assertEqual(by_id["prefilled-close-think"]["token_source"], "exact")

        self.assertEqual(by_id["reasoning-content-with-tool-call-est"]["tag_style"], "reasoning_content")
        self.assertEqual(by_id["reasoning-content-with-tool-call-est"]["token_source"], "estimated")
        self.assertGreater(by_id["reasoning-content-with-tool-call-est"]["answer_tokens"], 0)

        self.assertEqual(by_id["no-think-exact"]["tag_style"], "none")
        self.assertEqual(by_id["no-think-exact"]["token_source"], "exact")
        self.assertEqual(by_id["no-think-exact"]["think_tokens"], 0)
        self.assertEqual(by_id["no-think-exact"]["answer_tokens"], 10)

    def test_tb101_ratio_tokens_and_paired_increase_exact_rational_boundaries(self):
        # 3 cases with ratios 3, 3, 4 -> mean ratio = 10/3 = 3.33333333...
        cand = self.write_jsonl(
            "tb101_cand.jsonl",
            [
                {"case_id": "c1", "content": "<think>a</think>b", "usage": {"reasoning_tokens": 30, "completion_tokens": 40}},
                {"case_id": "c2", "content": "<think>a</think>b", "usage": {"reasoning_tokens": 30, "completion_tokens": 40}},
                {"case_id": "c3", "content": "<think>a</think>b", "usage": {"reasoning_tokens": 40, "completion_tokens": 50}},
            ],
        )
        base = self.write_jsonl(
            "tb101_base.jsonl",
            [
                {"case_id": "c1", "content": "<think>a</think>b", "usage": {"reasoning_tokens": 20, "completion_tokens": 30}},
                {"case_id": "c2", "content": "<think>a</think>b", "usage": {"reasoning_tokens": 20, "completion_tokens": 30}},
                {"case_id": "c3", "content": "<think>a</think>b", "usage": {"reasoning_tokens": 20, "completion_tokens": 30}},
            ],
        )

        # Mean ratio = 10/3 > 3.333333 -> FAIL (exit 3)
        res_fail = self.cli("think-budget", "--candidate", cand, "--max-think-ratio", "3.333333", "--format", "json")
        self.assertEqual(res_fail.returncode, 3, res_fail.stderr)
        self.assertEqual(json.loads(res_fail.stdout)["gate_findings"][0]["rule"], "TB101")

        # Mean ratio = 10/3 < 3.333334 -> PASS (exit 0)
        res_pass = self.cli("think-budget", "--candidate", cand, "--max-think-ratio", "3.333334", "--format", "json")
        self.assertEqual(res_pass.returncode, 0, res_pass.stderr)

        # --max-think-tokens exact boundary (peak = 40)
        res_tok_fail = self.cli("think-budget", "--candidate", cand, "--max-think-tokens", "39", "--format", "json")
        self.assertEqual(res_tok_fail.returncode, 3, res_tok_fail.stderr)
        res_tok_pass = self.cli("think-budget", "--candidate", cand, "--max-think-tokens", "40", "--format", "json")
        self.assertEqual(res_tok_pass.returncode, 0, res_tok_pass.stderr)

        # Paired ratio increase: 10/3 - 2 = 4/3 = 1.33333333...
        res_inc_fail = self.cli(
            "think-budget", "--baseline", base, "--candidate", cand,
            "--max-think-ratio-increase", "1.333333", "--format", "json",
        )
        self.assertEqual(res_inc_fail.returncode, 3, res_inc_fail.stderr)
        res_inc_pass = self.cli(
            "think-budget", "--baseline", base, "--candidate", cand,
            "--max-think-ratio-increase", "1.333334", "--format", "json",
        )
        self.assertEqual(res_inc_pass.returncode, 0, res_inc_pass.stderr)

        # All-starved zero-answer candidate fails unbounded TB101 cleanly
        starved = self.write_jsonl(
            "all_starved.jsonl",
            [{"case_id": "s1", "content": "<think>still reasoning...", "finish_reason": "length", "usage": {"reasoning_tokens": 120, "completion_tokens": 120}}],
        )
        rep_starved = run_think_budget(candidate_path=starved, max_think_ratio=Decimal("4.0"))
        self.assertEqual(rep_starved["exit_code"], 3)
        self.assertIsNone(rep_starved["summary"]["candidate"]["mean_think_to_answer_ratio"])
        self.assertIn("TB101", rep_starved["summary"]["rules_triggered"])
        self.assertIn("TB201", rep_starved["summary"]["rules_triggered"])

    def test_tb201_unclosed_tags_and_finish_reason_length_starvation(self):
        cand = self.write_jsonl(
            "tb201.jsonl",
            [
                {"case_id": "unclosed-think", "content": "<think>never finishes reasoning", "finish_reason": "length"},
                {"case_id": "unclosed-pipe", "content": "<|thought|>missing closing pipe tag", "finish_reason": "stop"},
                {"case_id": "unclosed-thought", "content": "<thought>missing closing thought tag", "finish_reason": "length"},
                {
                    "case_id": "length-starved-rc",
                    "reasoning_content": "Thinking hit token budget before emitting any output.",
                    "content": "",
                    "tool_calls": [],
                    "finish_reason": "length",
                },
                {
                    "case_id": "closed-with-answer-len",
                    "content": "<think>Closed reasoning block.</think>Partial final answer cut off at length.",
                    "finish_reason": "length",
                },
                {
                    "case_id": "closed-with-tool-len",
                    "reasoning_content": "Ready to emit tool call.",
                    "content": "",
                    "tool_calls": [{"name": "ping", "arguments": {"host": "ok"}}],
                    "finish_reason": "length",
                },
            ],
        )
        rep = run_think_budget(candidate_path=cand, max_think_ratio=Decimal("100"))
        by_id = {c["case_id"]: c for c in rep["cases"]}
        for bad_id in ("unclosed-think", "unclosed-pipe", "unclosed-thought", "length-starved-rc"):
            self.assertTrue(by_id[bad_id]["has_unclosed_think"], bad_id)
            self.assertIn("TB201", by_id[bad_id]["rules_triggered"], bad_id)
        for ok_id in ("closed-with-answer-len", "closed-with-tool-len"):
            self.assertFalse(by_id[ok_id]["has_unclosed_think"], ok_id)
            self.assertNotIn("TB201", by_id[ok_id]["rules_triggered"], ok_id)

        # 4/6 = 66.666666...% exact rational boundary for --max-unclosed-rate-pp
        res_fail = self.cli(
            "think-budget", "--candidate", cand,
            "--max-think-ratio", "100", "--max-unclosed-rate-pp", "66.666666", "--format", "json",
        )
        self.assertEqual(res_fail.returncode, 3, res_fail.stderr)
        res_pass = self.cli(
            "think-budget", "--candidate", cand,
            "--max-think-ratio", "100", "--max-unclosed-rate-pp", "66.666667", "--format", "json",
        )
        self.assertEqual(res_pass.returncode, 0, res_pass.stderr)

    def test_tb301_repetition_loops_non_false_positives_and_paired_delta(self):
        base = self.write_jsonl(
            "tb301_base.jsonl",
            [
                {
                    "case_id": "l1",
                    "content": "<think>Step 1: parse date. Step 2: check timezone. Step 3: return ISO date.</think>2026-12-26.",
                },
                {
                    "case_id": "l2",
                    "content": "<think>Check weather API parameters for city and unit.</think>Clear skies, 18C.",
                },
                {
                    "case_id": "l3",
                    "content": "<think>Compare Q8 and Q4 memory footprint per parameter.</think>Q4 halves memory.",
                },
            ],
        )
        cand = self.write_jsonl(
            "tb301_cand.jsonl",
            [
                {
                    "case_id": "l1",
                    "content": (
                        "<think>Let me double check the alarm timezone offset. "
                        "Let me double check the alarm timezone offset. "
                        "Let me double check the alarm timezone offset.</think>2026-12-26."
                    ),
                },
                {
                    "case_id": "l2",
                    "content": (
                        "<think>Checking forecast now.</think>"
                        "The forecast is cloudy and rainy and check tomorrow and check tomorrow "
                        "and check tomorrow and check tomorrow"
                    ),
                },
                {
                    "case_id": "l3",
                    "content": "<think>我需要再确认一下参数。我需要再确认一下参数。我需要再确认一下参数。</think>Q4 省内存。",
                },
            ],
        )
        rep_base = run_think_budget(candidate_path=base, max_think_ratio=Decimal("20"))
        self.assertEqual(rep_base["exit_code"], 0)
        self.assertEqual(rep_base["summary"]["candidate"]["loop_cases"], 0)

        rep_cand = run_think_budget(candidate_path=cand, baseline_path=base, max_think_ratio=Decimal("20"))
        self.assertEqual(rep_cand["exit_code"], 3)
        self.assertEqual(rep_cand["summary"]["candidate"]["loop_cases"], 3)
        self.assertEqual(rep_cand["summary"]["candidate"]["loop_rate_pp"], Decimal("100"))
        self.assertEqual(rep_cand["summary"]["deltas"]["loop_rate_delta_pp"], Decimal("100"))
        by_id = {c["case_id"]: c for c in rep_cand["cases"]}
        self.assertEqual(by_id["l1"]["loop_details"]["section"], "thinking")
        self.assertEqual(by_id["l2"]["loop_details"]["section"], "answer")
        self.assertTrue(by_id["l3"]["loop_detected"])

        # Custom --max-loop-cases and --max-loop-rate-pp / --max-loop-rate-increase-pp
        res_pass = self.cli(
            "think-budget", "--baseline", base, "--candidate", cand,
            "--max-think-ratio", "20", "--max-loop-cases", "3", "--format", "json",
        )
        self.assertEqual(res_pass.returncode, 0, res_pass.stderr)

        res_delta_fail = self.cli(
            "think-budget", "--baseline", base, "--candidate", cand,
            "--max-think-ratio", "20", "--max-loop-rate-increase-pp", "50", "--format", "json",
        )
        self.assertEqual(res_delta_fail.returncode, 3, res_delta_fail.stderr)
        self.assertEqual(json.loads(res_delta_fail.stdout)["gate_findings"][0]["reason"], "max_loop_rate_increase_pp_exceeded")

    def test_single_audit_redaction_and_csp_xss_escaping_across_all_formats(self):
        home_str = str(Path.home())
        fake_key = "sk-proj-1234567890abcdef1234567890"
        fake_gh = "ghp_1234567890abcdefghij1234567890"
        cand = self.write_jsonl(
            "redact_tb.jsonl",
            [
                {
                    "case_id": "xss-secret-loop",
                    "content": (
                        f"<think>Check {home_str}/secret {fake_key} <script>alert(1)</script>. "
                        f"Check {home_str}/secret {fake_key} <script>alert(1)</script>. "
                        f"Check {home_str}/secret {fake_key} <script>alert(1)</script>.</think>"
                        f"Token {fake_gh}"
                    ),
                    "finish_reason": f"length <script>{fake_key}</script>",
                },
                {
                    "case_id": "xss-unclosed",
                    "content": f"<think>Path {home_str}/private Bearer eyJhbGciOiJIUzI1NiJ9.abcdef1234567890 <img onerror=alert(1)>",
                    "finish_reason": "length",
                },
            ],
        )
        for fmt in ("text", "json", "markdown", "html"):
            with self.subTest(fmt=fmt):
                res = self.cli("think-budget", "--candidate", cand, "--format", fmt)
                self.assertEqual(res.returncode, 3, res.stderr)
                out = res.stdout
                self.assertNotIn(fake_key, out)
                self.assertNotIn(fake_gh, out)
                self.assertNotIn(home_str, out)
                self.assertNotIn("eyJhbGciOiJIUzI1NiJ9.abcdef1234567890", out)
                if fmt == "html":
                    self.assertIn(THINK_BUDGET_CSP, out)
                    self.assertIn("<svg ", out)
                    self.assertNotIn("<script>", out)
                    self.assertIn("&lt;script&gt;", out)
                    self.assertIn("&lt;USER_HOME&gt;", out)
                    self.assertIn("&lt;REDACTED_SECRET&gt;", out)
                else:
                    self.assertIn("<USER_HOME>", out)
                    self.assertIn("<REDACTED_SECRET>", out)

    def test_exit_2_on_invalid_inputs_existing_out_symlinks_and_usage_errors(self):
        valid = self.write_jsonl(
            "ok_tb.jsonl",
            [{"case_id": "ok-1", "content": "<think>Quick check.</think>All set.", "finish_reason": "stop"}],
        )

        # Invalid numeric args, paired-only flags without --baseline, missing file
        for bad_args in (
            ["--candidate", valid, "--max-think-ratio", "-1"],
            ["--candidate", valid, "--max-think-ratio", "nan"],
            ["--candidate", valid, "--max-think-tokens", "1.5"],
            ["--candidate", valid, "--max-unclosed-rate-pp", "101"],
            ["--candidate", valid, "--max-loop-rate-pp", "-0.5"],
            ["--candidate", valid, "--max-think-ratio-increase", "1.0"],
            ["--candidate", valid, "--max-unclosed-rate-increase-pp", "5"],
            ["--candidate", valid, "--max-loop-rate-increase-pp", "5"],
            ["--candidate", self.path / "missing.jsonl"],
        ):
            res = self.cli("think-budget", *bad_args)
            self.assertEqual(res.returncode, 2, (bad_args, res.stderr))
            self.assertEqual(res.stdout, "")
            self.assertIn("error", json.loads(res.stderr))

        # Malformed JSONL, BOM, duplicate case_id, empty file, invalid usage accounting
        dup = self.write_jsonl("dup.jsonl", [{"case_id": "a"}, {"case_id": "a"}])
        empty = self.path / "empty.jsonl"
        empty.write_text("\n   \n", encoding="utf-8")
        bom = self.path / "bom.jsonl"
        bom.write_bytes(b"\xef\xbb\xbf" + b'{"case_id":"a"}\n')
        bad_json = self.path / "bad.jsonl"
        bad_json.write_text("{bad}\n", encoding="utf-8")
        bad_usage_gt = self.write_jsonl(
            "bad_usage_gt.jsonl",
            [{"case_id": "u1", "usage": {"reasoning_tokens": 50, "completion_tokens": 30}}],
        )
        bad_usage_bool = self.write_jsonl(
            "bad_usage_bool.jsonl",
            [{"case_id": "u2", "usage": {"reasoning_tokens": True, "completion_tokens": 30}}],
        )
        for bad_file, expected_code in (
            (dup, "E_DUPLICATE_CASE"),
            (empty, "E_SCHEMA"),
            (bom, "E_JSON"),
            (bad_json, "E_JSON"),
            (bad_usage_gt, "E_SCHEMA"),
            (bad_usage_bool, "E_SCHEMA"),
        ):
            res = self.cli("think-budget", "--candidate", bad_file)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertEqual(json.loads(res.stderr)["error"]["code"], expected_code)

        # Existing --out dir, file, missing parent
        existing_dir = self.path / "exists-dir"
        existing_dir.mkdir()
        existing_file = self.path / "exists-file"
        existing_file.write_text("keep-me", encoding="utf-8")
        for target, expected_code in (
            (existing_dir, "E_OUTPUT_EXISTS"),
            (existing_file, "E_OUTPUT_EXISTS"),
            (self.path / "no-such-parent" / "out", "E_IO"),
        ):
            res = self.cli("think-budget", "--candidate", valid, "--out", target)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertEqual(res.stdout, "")
            self.assertEqual(json.loads(res.stderr)["error"]["code"], expected_code)
        self.assertEqual(existing_file.read_text(encoding="utf-8"), "keep-me")

        # Symlink input, symlink parent dir escape, dangling symlink --out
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

        res_sym_in = self.cli("think-budget", "--candidate", sym_in)
        self.assertEqual(res_sym_in.returncode, 2, res_sym_in.stderr)
        self.assertEqual(json.loads(res_sym_in.stderr)["error"]["code"], "E_SYMLINK")

        res_sym_out = self.cli("think-budget", "--candidate", valid, "--out", sym_out)
        self.assertEqual(res_sym_out.returncode, 2, res_sym_out.stderr)
        self.assertEqual(json.loads(res_sym_out.stderr)["error"]["code"], "E_OUTPUT_EXISTS")
        self.assertFalse((self.path / "missing-target").exists())

        res_sym_parent = self.cli("think-budget", "--candidate", valid, "--out", sym_dir / "nested-out")
        self.assertEqual(res_sym_parent.returncode, 2, res_sym_parent.stderr)
        self.assertEqual(json.loads(res_sym_parent.stderr)["error"]["code"], "E_SYMLINK")


if __name__ == "__main__":
    unittest.main()
