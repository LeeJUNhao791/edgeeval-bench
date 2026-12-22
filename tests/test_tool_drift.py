"""Unit and CLI tests for `edgeeval tool-drift` (TD101-TD104, TD201, redaction, exits 0/1/2)."""

from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from edgeeval.report import CSP
from edgeeval.tool_drift import redact_text, run_tool_drift

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "tool_drift"


class ToolDriftTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)

    def write_json(self, name: str, obj) -> Path:
        target = self.path / name
        target.write_text(json.dumps(obj), encoding="utf-8", newline="\n")
        return target

    def write_jsonl(self, name: str, rows: list[dict]) -> Path:
        target = self.path / name
        text = "\n".join(json.dumps(r) for r in rows) + "\n"
        target.write_text(text, encoding="utf-8", newline="\n")
        return target

    def cli(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", "-m", "edgeeval", *map(str, args)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def _base_schema(self) -> Path:
        return self.write_json(
            "tools.json",
            {
                "schema_version": 1,
                "tools": [
                    {
                        "name": "set_alarm",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "hour": {"type": "integer", "minimum": 0, "maximum": 23},
                                "minute": {"type": "integer", "minimum": 0, "maximum": 59},
                                "repeat": {"type": "string", "enum": ["once", "daily"]},
                                "meta": {
                                    "type": "object",
                                    "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
                                    "additionalProperties": False,
                                },
                            },
                            "required": ["hour", "minute"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "get_weather",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "city": {"type": "string"},
                                "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]},
                                "temp_limit": {"type": "number", "minimum": -50, "maximum": 60},
                            },
                            "required": ["city"],
                            "additionalProperties": False,
                        },
                    },
                ],
            },
        )

    def test_synthetic_fixtures_fail_on_q4km_and_pass_on_gbnf(self):
        out_fail = self.path / "out-fail"
        res_fail = self.cli(
            "tool-drift",
            "--schema", EXAMPLES / "mobile_tools.json",
            "--baseline", EXAMPLES / "q8_traces.jsonl",
            "--candidate", EXAMPLES / "q4km_traces.jsonl",
            "--format", "json",
            "--out", out_fail,
        )
        self.assertEqual(res_fail.returncode, 1, res_fail.stderr)
        self.assertEqual(res_fail.stderr, "")
        report = json.loads(res_fail.stdout, parse_float=Decimal)
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["summary"]["baseline"]["passed_cases"], 10)
        self.assertEqual(report["summary"]["candidate"]["passed_cases"], 6)
        self.assertEqual(report["summary"]["pass_rate_drift"], Decimal("0.4"))
        self.assertEqual(
            report["summary"]["rules_triggered"],
            ["TD101", "TD102", "TD103", "TD104", "TD201"],
        )
        self.assertEqual(report["first_regression"]["case_id"], "ctx2048-06")
        self.assertEqual(report["first_regression"]["context_tokens"], 2048)
        buckets = {b["bucket"]: b for b in report["context_buckets"]}
        self.assertEqual(buckets["ctx<=1024"]["candidate_passed"], 5)
        self.assertEqual(buckets["ctx<=1024"]["regressed_cases"], 0)
        self.assertEqual(buckets["ctx>1024"]["candidate_passed"], 1)
        self.assertEqual(buckets["ctx>1024"]["regressed_cases"], 4)
        self.assertEqual(
            sorted(p.name for p in out_fail.iterdir()),
            ["tool-drift-report.html", "tool-drift-report.json", "tool-drift-report.md", "tool-drift-report.txt"],
        )

        res_pass = self.cli(
            "tool-drift",
            "--schema", EXAMPLES / "mobile_tools.json",
            "--baseline", EXAMPLES / "q8_traces.jsonl",
            "--candidate", EXAMPLES / "q4km_gbnf_traces.jsonl",
            "--format", "json",
        )
        self.assertEqual(res_pass.returncode, 0, res_pass.stderr)
        pass_rep = json.loads(res_pass.stdout, parse_float=Decimal)
        self.assertEqual(pass_rep["status"], "pass")
        self.assertEqual(pass_rep["summary"]["pass_rate_drift"], 0)
        self.assertEqual(pass_rep["summary"]["rules_triggered"], [])
        self.assertIsNone(pass_rep["first_regression"])

    def test_demo_script_and_assets_are_valid_and_sanitized(self):
        demo = subprocess.run(
            [sys.executable, "-B", str(EXAMPLES / "run_demo.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(demo.returncode, 0, demo.stderr)
        self.assertIn("STATUS: FAIL (exit 1)", demo.stdout)
        self.assertIn("STATUS: PASS (exit 0)", demo.stdout)

        gif = ROOT / "docs" / "assets" / "tool-drift-demo.gif"
        transcript = ROOT / "docs" / "assets" / "tool-drift-demo-transcript.txt"
        self.assertTrue(gif.is_file())
        self.assertTrue(gif.read_bytes().startswith(b"GIF89a"))
        txt = transcript.read_text(encoding="utf-8")
        self.assertIn("STATUS: FAIL (exit 1)", txt)
        self.assertIn("STATUS: PASS (exit 0)", txt)
        home = Path.home()
        for forbidden in (str(home), home.name, "C:\\Users\\", "/Users/", "/home/"):
            if forbidden and len(forbidden) > 2:
                self.assertNotIn(forbidden.lower(), txt.lower())

    def test_td101_raw_json_leaks_and_clean_prose_non_false_positive(self):
        schema = self._base_schema()
        cand = self.write_jsonl(
            "td101.jsonl",
            [
                {
                    "case_id": "bare-json",
                    "context_tokens": 512,
                    "expected_tool": "set_alarm",
                    "assistant_text": '{"name":"set_alarm","arguments":{"hour":7,"minute":0}}',
                    "tool_calls": [],
                },
                {
                    "case_id": "fenced-json",
                    "context_tokens": 512,
                    "expected_tool": "get_weather",
                    "content": 'Sure:\n```json\n{"name":"get_weather","arguments":{"city":"Osaka"}}\n```',
                    "tool_calls": [],
                },
                {
                    "case_id": "tagged-leak",
                    "context_tokens": 2048,
                    "expected_tool": "set_alarm",
                    "assistant_text": '<tool_call>{"name":"set_alarm","arguments":{"hour":8,"minute":0}}</tool_call>',
                    "tool_calls": [],
                },
                {
                    "case_id": "clean-prose-with-call",
                    "context_tokens": 512,
                    "expected_tool": "get_weather",
                    "assistant_text": "Checking weather for you now.",
                    "raw_output": '<tool_call>{"name":"get_weather","arguments":{"city":"Tokyo"}}</tool_call>',
                    "tool_calls": [{"name": "get_weather", "arguments": {"city": "Tokyo"}}],
                },
                {
                    "case_id": "clean-non-tool-turn",
                    "context_tokens": 512,
                    "expected_tool": None,
                    "assistant_text": "Hello! How can I assist you today?",
                    "tool_calls": [],
                },
            ],
        )
        rep = run_tool_drift(schema_path=schema, candidate_path=cand)
        by_id = {c["case_id"]: c for c in rep["cases"]}
        self.assertEqual(by_id["bare-json"]["rules_triggered"], ["TD101"])
        self.assertEqual(by_id["fenced-json"]["rules_triggered"], ["TD101"])
        self.assertEqual(by_id["tagged-leak"]["rules_triggered"], ["TD101"])
        self.assertTrue(by_id["clean-prose-with-call"]["passed"])
        self.assertTrue(by_id["clean-non-tool-turn"]["passed"])

    def test_td102_unclosed_tags_and_malformed_json_arguments(self):
        schema = self._base_schema()
        cand = self.write_jsonl(
            "td102.jsonl",
            [
                {
                    "case_id": "unclosed-tag",
                    "context_tokens": 2048,
                    "assistant_text": '<tool_call>{"name":"set_alarm","arguments":{"hour":7',
                    "tool_calls": [],
                },
                {
                    "case_id": "bad-tag-json",
                    "context_tokens": 2048,
                    "raw_output": '<tool_call>{"name": "set_alarm", bad}</tool_call>',
                    "tool_calls": [],
                },
                {
                    "case_id": "broken-args-str",
                    "context_tokens": 4096,
                    "tool_calls": [{"type": "function", "function": {"name": "set_alarm", "arguments": '{"hour":7,"minute":'}}],
                },
                {
                    "case_id": "dup-key-args",
                    "context_tokens": 4096,
                    "tool_calls": [{"type": "function", "function": {"name": "set_alarm", "arguments": '{"hour":7,"hour":8,"minute":0}'}}],
                },
                {
                    "case_id": "non-object-args",
                    "context_tokens": 4096,
                    "tool_calls": [{"type": "function", "function": {"name": "set_alarm", "arguments": "[1,2]"}}],
                },
                {
                    "case_id": "unclosed-fence",
                    "context_tokens": 4096,
                    "assistant_text": '```json\n{"name":"set_alarm","arguments":{"hour":7}',
                    "tool_calls": [],
                },
            ],
        )
        rep = run_tool_drift(schema_path=schema, candidate_path=cand)
        for case in rep["cases"]:
            with self.subTest(case_id=case["case_id"]):
                self.assertFalse(case["passed"])
                self.assertIn("TD102", case["rules_triggered"])

    def test_td103_schema_required_types_bool_vs_int_enum_minmax_additional_nested(self):
        schema = self._base_schema()
        cand = self.write_jsonl(
            "td103.jsonl",
            [
                {
                    "case_id": "missing-req",
                    "tool_calls": [{"name": "set_alarm", "arguments": {"hour": 7}}],
                },
                {
                    "case_id": "bool-as-int",
                    "tool_calls": [{"name": "set_alarm", "arguments": {"hour": True, "minute": 0}}],
                },
                {
                    "case_id": "bad-enum",
                    "tool_calls": [{"name": "set_alarm", "arguments": {"hour": 7, "minute": 0, "repeat": "yearly"}}],
                },
                {
                    "case_id": "out-of-range",
                    "tool_calls": [{"name": "set_alarm", "arguments": {"hour": 24, "minute": -1}}],
                },
                {
                    "case_id": "extra-prop",
                    "tool_calls": [{"name": "set_alarm", "arguments": {"hour": 7, "minute": 0, "snooze": True}}],
                },
                {
                    "case_id": "bad-nested-item",
                    "tool_calls": [{"name": "set_alarm", "arguments": {"hour": 7, "minute": 0, "meta": {"tags": [123]}}}],
                },
                {
                    "case_id": "valid-nested",
                    "tool_calls": [{"name": "set_alarm", "arguments": {"hour": 7, "minute": 0, "repeat": "daily", "meta": {"tags": ["work"]}}}],
                },
            ],
        )
        rep = run_tool_drift(schema_path=schema, candidate_path=cand)
        by_id = {c["case_id"]: c for c in rep["cases"]}
        for cid in ("missing-req", "bool-as-int", "bad-enum", "out-of-range", "extra-prop", "bad-nested-item"):
            self.assertEqual(by_id[cid]["rules_triggered"], ["TD103"], cid)
        self.assertTrue(by_id["valid-nested"]["passed"])

    def test_td104_hallucinated_wrong_and_missing_expected_tool(self):
        schema = self._base_schema()
        cand = self.write_jsonl(
            "td104.jsonl",
            [
                {
                    "case_id": "hallucinated",
                    "expected_tool": "set_alarm",
                    "tool_calls": [{"name": "create_timer", "arguments": {"seconds": 60}}],
                },
                {
                    "case_id": "wrong-tool",
                    "expected_tool": "set_alarm",
                    "tool_calls": [{"name": "get_weather", "arguments": {"city": "Tokyo"}}],
                },
                {
                    "case_id": "missed-tool",
                    "expected_tool": "set_alarm",
                    "assistant_text": "Okay, I reminded myself!",
                    "tool_calls": [],
                },
            ],
        )
        rep = run_tool_drift(schema_path=schema, candidate_path=cand)
        for c in rep["cases"]:
            self.assertEqual(c["rules_triggered"], ["TD104"], c["case_id"])

    def test_td201_exact_rational_boundaries_and_single_audit_mode(self):
        schema = self.write_json(
            "openai_array_schema.json",
            [
                {
                    "type": "function",
                    "function": {
                        "name": "ping",
                        "parameters": {
                            "type": "object",
                            "properties": {"host": {"type": "string"}},
                            "required": ["host"],
                            "additionalProperties": False,
                        },
                    },
                }
            ],
        )
        base = self.write_jsonl(
            "base3.jsonl",
            [{"case_id": f"c{i}", "tool_calls": [{"name": "ping", "arguments": {"host": "a"}}]} for i in range(3)],
        )
        cand = self.write_jsonl(
            "cand3.jsonl",
            [
                {"case_id": "c0", "tool_calls": [{"name": "ping", "arguments": {"host": "a"}}]},
                {"case_id": "c1", "tool_calls": [{"name": "ping", "arguments": {"host": "a"}}]},
                {"case_id": "c2", "tool_calls": [{"name": "ping", "arguments": {}}]},
            ],
        )
        # Candidate rate is 2/3 = 0.66666666..., drift is 1/3 = 0.33333333...
        # Exact decision: max_drift=0.333333 must FAIL (1/3 > 0.333333)
        res_fail = self.cli(
            "tool-drift", "--schema", schema, "--baseline", base, "--candidate", cand,
            "--min-pass-rate", "0.66", "--max-drift", "0.333333", "--format", "json",
        )
        self.assertEqual(res_fail.returncode, 1, res_fail.stderr)
        rep_fail = json.loads(res_fail.stdout)
        self.assertEqual(rep_fail["gate_findings"][0]["reason"], "max_drift_exceeded")

        # max_drift=0.333334 and min_pass_rate=0.666666 must PASS
        res_pass = self.cli(
            "tool-drift", "--schema", schema, "--baseline", base, "--candidate", cand,
            "--min-pass-rate", "0.666666", "--max-drift", "0.333334", "--format", "json",
        )
        self.assertEqual(res_pass.returncode, 0, res_pass.stderr)

        # Single-file audit (no --baseline): min_pass_rate=0.666667 must FAIL (2/3 < 0.666667)
        res_single = self.cli(
            "tool-drift", "--schema", schema, "--candidate", cand,
            "--min-pass-rate", "0.666667", "--format", "json",
        )
        self.assertEqual(res_single.returncode, 1, res_single.stderr)
        rep_single = json.loads(res_single.stdout)
        self.assertEqual(rep_single["mode"], "single_audit")
        self.assertIsNone(rep_single["inputs"]["baseline"])

    def test_redaction_and_csp_xss_escaping_across_all_formats(self):
        schema = self._base_schema()
        home_str = str(Path.home())
        fake_key = "sk-proj-1234567890abcdef1234567890"
        fake_gh = "ghp_1234567890abcdefghij1234567890"
        cand = self.write_jsonl(
            "redact.jsonl",
            [
                {
                    "case_id": "xss-secret-tag",
                    "context_tokens": 2048,
                    "expected_tool": "get_weather",
                    "assistant_text": f'<tool_call>{{"path":"{home_str}/notes","token":"{fake_key}","gh":"{fake_gh}"',
                    "tool_calls": [],
                },
                {
                    "case_id": "xss-secret-enum",
                    "context_tokens": 2048,
                    "expected_tool": "get_weather",
                    "tool_calls": [
                        {
                            "name": "get_weather",
                            "arguments": {
                                "city": "Tokyo",
                                "unit": f"{home_str}/u {fake_key} <script>alert(1)</script>",
                            },
                        }
                    ],
                },
            ],
        )
        for fmt in ("text", "json", "markdown", "html"):
            with self.subTest(fmt=fmt):
                res = self.cli("tool-drift", "--schema", schema, "--candidate", cand, "--format", fmt)
                self.assertEqual(res.returncode, 1, res.stderr)
                out = res.stdout
                self.assertNotIn(fake_key, out)
                self.assertNotIn(fake_gh, out)
                self.assertNotIn(home_str, out)
                if fmt == "html":
                    self.assertIn(CSP, out)
                    self.assertNotIn("<script>", out)
                    self.assertIn("&lt;script&gt;", out)
                    self.assertIn("&lt;USER_HOME&gt;", out)
                    self.assertIn("&lt;REDACTED_SECRET&gt;", out)
                else:
                    self.assertIn("<USER_HOME>", out)
                    self.assertIn("<REDACTED_SECRET>", out)

        self.assertEqual(redact_text("C:\\Users\\alice\\repo"), "<USER_HOME>\\repo")
        self.assertEqual(redact_text("/Users/bob/app"), "<USER_HOME>/app")
        self.assertEqual(redact_text("/home/carol/app"), "<USER_HOME>/app")
        self.assertIn("<REDACTED_SECRET>", redact_text("Bearer eyJhbGciOiJIUzI1NiJ9.abcdef1234567890"))

    def test_exit_2_on_invalid_inputs_existing_out_and_symlinks(self):
        schema = self._base_schema()
        valid_cand = self.write_jsonl(
            "ok.jsonl",
            [{"case_id": "c1", "tool_calls": [{"name": "get_weather", "arguments": {"city": "Tokyo"}}]}],
        )

        # Invalid numeric args & missing file
        for bad_args in (
            ["--schema", schema, "--candidate", valid_cand, "--min-pass-rate", "1.5"],
            ["--schema", schema, "--candidate", valid_cand, "--max-drift", "-0.1"],
            ["--schema", schema, "--candidate", valid_cand, "--max-drift", "nan"],
            ["--schema", self.path / "missing.json", "--candidate", valid_cand],
            ["--schema", schema, "--candidate", self.path / "missing.jsonl"],
        ):
            res = self.cli("tool-drift", *bad_args)
            self.assertEqual(res.returncode, 2, (bad_args, res.stderr))
            self.assertEqual(res.stdout, "")
            err = json.loads(res.stderr)
            self.assertIn("error", err)

        # Duplicate case_id, empty JSONL, BOM, invalid JSONL
        dup = self.write_jsonl("dup.jsonl", [{"case_id": "a"}, {"case_id": "a"}])
        empty = self.path / "empty.jsonl"
        empty.write_text("\n  \n", encoding="utf-8")
        bom = self.path / "bom.jsonl"
        bom.write_bytes(b"\xef\xbb\xbf" + b'{"case_id":"a"}\n')
        bad_json = self.path / "bad.jsonl"
        bad_json.write_text("{not-json}\n", encoding="utf-8")
        for bad_file, expected_code in (
            (dup, "E_DUPLICATE_CASE"),
            (empty, "E_SCHEMA"),
            (bom, "E_JSON"),
            (bad_json, "E_JSON"),
        ):
            res = self.cli("tool-drift", "--schema", schema, "--candidate", bad_file)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertEqual(json.loads(res.stderr)["error"]["code"], expected_code)

        # Existing --out directory, file, missing parent
        existing_dir = self.path / "exists-dir"
        existing_dir.mkdir()
        existing_file = self.path / "exists-file"
        existing_file.write_text("keep", encoding="utf-8")
        for target, code in (
            (existing_dir, "E_OUTPUT_EXISTS"),
            (existing_file, "E_OUTPUT_EXISTS"),
            (self.path / "no-such-parent" / "out", "E_IO"),
        ):
            res = self.cli("tool-drift", "--schema", schema, "--candidate", valid_cand, "--out", target)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertEqual(res.stdout, "")
            self.assertEqual(json.loads(res.stderr)["error"]["code"], code)
        self.assertEqual(existing_file.read_text(encoding="utf-8"), "keep")

        # Symlink input & dangling symlink --out
        sym_in = self.path / "sym-cand.jsonl"
        sym_out = self.path / "sym-out"
        try:
            sym_in.symlink_to(valid_cand)
            sym_out.symlink_to(self.path / "missing-target", target_is_directory=True)
        except OSError:
            self.skipTest("OS does not permit symlink creation")
        res_sym_in = self.cli("tool-drift", "--schema", schema, "--candidate", sym_in)
        self.assertEqual(res_sym_in.returncode, 2, res_sym_in.stderr)
        self.assertEqual(json.loads(res_sym_in.stderr)["error"]["code"], "E_SYMLINK")

        res_sym_out = self.cli("tool-drift", "--schema", schema, "--candidate", valid_cand, "--out", sym_out)
        self.assertEqual(res_sym_out.returncode, 2, res_sym_out.stderr)
        self.assertEqual(json.loads(res_sym_out.stderr)["error"]["code"], "E_OUTPUT_EXISTS")
        self.assertFalse((self.path / "missing-target").exists())


if __name__ == "__main__":
    unittest.main()
