"""Unit and end-to-end tests for `edgeeval device-probe` and `edgeeval.adb_sampler`."""

from decimal import Decimal
import http.server
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from edgeeval.adb_sampler import (
    AdbSampler,
    MockAdbTransport,
    SubprocessAdbTransport,
    parse_meminfo,
    parse_thermal_temps,
    validate_package,
    validate_serial,
)
from edgeeval.core import EdgeEvalError
from edgeeval.probe import _compute_tps_drop, evaluate_tool_call, run_device_probe, validate_endpoint_url

ROOT = Path(__file__).resolve().parents[1]


class _MockSSEHandler(http.server.BaseHTTPRequestHandler):
    """Local OpenAI-compatible SSE streaming server for deterministic single-stream tests."""

    routes: dict[str, list[dict]] = {}
    concurrency_seen: int = 0
    max_concurrency_seen: int = 0
    lock = threading.Lock()

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_POST(self):  # noqa: N802
        with self.lock:
            _MockSSEHandler.concurrency_seen += 1
            if _MockSSEHandler.concurrency_seen > _MockSSEHandler.max_concurrency_seen:
                _MockSSEHandler.max_concurrency_seen = _MockSSEHandler.concurrency_seen
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            req = json.loads(raw.decode("utf-8"))
            prompt_text = req["messages"][-1]["content"]

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            if "Tokyo" in prompt_text:
                chunks = [
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": ""}}]}}]},
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\"city\":\"Tokyo\","}}]}}]},
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"unit\":\"celsius\"}"}}]}}], "usage": {"completion_tokens": 12}},
                ]
            elif "12" in prompt_text:
                chunks = [
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c2", "type": "function", "function": {"name": "calculate", "arguments": "{\"expression\":\"12 * 8\"}"}}]}}]},
                    {"choices": [{"delta": {}}], "usage": {"completion_tokens": 8}},
                ]
            elif "adb meminfo" in prompt_text:
                chunks = [
                    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c3", "type": "function", "function": {"name": "search_docs", "arguments": "{\"query\":\"adb meminfo\",\"limit\":3}"}}]}}]},
                    {"choices": [{"delta": {}}], "usage": {"completion_tokens": 10}},
                ]
            else:
                chunks = [
                    {"choices": [{"delta": {"content": "{\"status\":"}}]},
                    {"choices": [{"delta": {"content": "\"ready\","}}]},
                    {"choices": [{"delta": {"content": "\"count\":2}"}}], "usage": {"completion_tokens": 9}},
                ]

            for chunk in chunks:
                time.sleep(0.01)
                line = f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                self.wfile.write(line)
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        finally:
            with self.lock:
                _MockSSEHandler.concurrency_seen -= 1


class DeviceProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.suite_path = ROOT / "examples" / "tool_call_suite.json"
        self.fixture_path = ROOT / "examples" / "mock_probe_fixture.json"

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-m", "edgeeval", *map(str, args)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def test_local_sse_http_server_with_mock_adb_end_to_end_validate_and_gate(self):
        _MockSSEHandler.concurrency_seen = 0
        _MockSSEHandler.max_concurrency_seen = 0
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockSSEHandler)
        server.daemon_threads = True
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        # Fixture with all 4 cases alive (no LMK) so all cases complete cleanly via SSE.
        fixture_a = {
            "schema_version": 1,
            "fixture_kind": "synthetic_mock_device",
            "serial": "mock-sse-01",
            "device_state": "device",
            "command_rules": [
                {
                    "match_prefix": ["shell", "pidof"],
                    "repeat_last": True,
                    "responses": [{"returncode": 0, "stdout": "9001", "stderr": "", "latency_ms": 2}],
                },
                {
                    "match_prefix": ["shell", "dumpsys", "meminfo"],
                    "repeat_last": True,
                    "responses": [
                        {"returncode": 0, "stdout": "TOTAL PSS: 102400  TOTAL RSS: 204800", "stderr": "", "latency_ms": 5},
                    ],
                },
                {
                    "match_prefix": ["shell", "cat", "/sys/class/thermal/thermal_zone*/temp"],
                    "repeat_last": True,
                    "responses": [{"returncode": 0, "stdout": "40500\n39000", "stderr": "", "latency_ms": 2}],
                },
            ],
        }
        transport_a = MockAdbTransport(fixture_a, fixture_name="inline-a.json", fixture_sha256="a" * 64)
        out_a = self.path / "probe-baseline"
        res_a = run_device_probe(
            suite_path=self.suite_path,
            endpoint=f"http://127.0.0.1:{port}/v1/chat/completions",
            package="com.example.edgeeval",
            model_id="qwen2.5-3b",
            quant_label="q4_k_m",
            adb_transport=transport_a,
        )
        out_a.mkdir()
        (out_a / "snapshot.json").write_text(res_a["snapshot_text"], encoding="utf-8", newline="\n")
        (out_a / "probe-report.json").write_text(res_a["probe_report_text"], encoding="utf-8", newline="\n")
        (out_a / "probe-report.html").write_text(res_a["probe_html_text"], encoding="utf-8", newline="\n")

        self.assertEqual(_MockSSEHandler.max_concurrency_seen, 1)
        val_a = self.cli("validate", out_a / "snapshot.json")
        self.assertEqual(val_a.returncode, 0, val_a.stderr)
        val_json = json.loads(val_a.stdout)
        self.assertTrue(val_json["valid"])
        self.assertEqual(val_json["case_count"], 4)

        report_a = json.loads((out_a / "probe-report.json").read_text(encoding="utf-8"), parse_float=Decimal)
        self.assertEqual(report_a["provenance"]["source"]["kind"], "mock_simulation")
        self.assertEqual(report_a["provenance"]["source"]["timing_source"], "simulated_clock")
        self.assertEqual(report_a["run_metadata"]["concurrency"], 1)
        self.assertEqual(report_a["summary"]["memory"]["peak_rss_mib"], 200)
        self.assertEqual(report_a["summary"]["memory"]["peak_pss_mib"], 100)
        self.assertEqual(report_a["summary"]["thermal"]["max_temp_c"], Decimal("40.5"))
        self.assertEqual(report_a["summary"]["tool_calling"]["accuracy_rate"], 1)
        self.assertFalse(report_a["summary"]["lmk_detected"])

        # Ensure no host absolute paths leak into snapshot or reports.
        temp_str = str(self.path)
        root_str = str(ROOT)
        for artifact in ("snapshot.json", "probe-report.json", "probe-report.html"):
            content = (out_a / artifact).read_text(encoding="utf-8")
            self.assertNotIn(temp_str, content)
            self.assertNotIn(root_str, content)

        # Second probe run (candidate) with higher RSS to feed `compare` and `gate`!
        fixture_b = json.loads(json.dumps(fixture_a))
        fixture_b["command_rules"][1]["responses"] = [
            {"returncode": 0, "stdout": "TOTAL PSS: 122880  TOTAL RSS: 256000", "stderr": "", "latency_ms": 5},
        ]
        transport_b = MockAdbTransport(fixture_b, fixture_name="inline-b.json", fixture_sha256="b" * 64)
        res_b = run_device_probe(
            suite_path=self.suite_path,
            endpoint=f"http://127.0.0.1:{port}/v1/chat/completions",
            package="com.example.edgeeval",
            model_id="qwen2.5-3b",
            quant_label="q8_0",
            adb_transport=transport_b,
        )
        out_b = self.path / "probe-candidate"
        out_b.mkdir()
        (out_b / "snapshot.json").write_text(res_b["snapshot_text"], encoding="utf-8", newline="\n")

        cmp_out = self.path / "cmp"
        cmp_res = self.cli("compare", out_a / "snapshot.json", out_b / "snapshot.json", "--out", cmp_out)
        self.assertEqual(cmp_res.returncode, 0, cmp_res.stderr)

        gate_pass = self.cli(
            "gate", out_a / "snapshot.json", out_b / "snapshot.json",
            "--out", self.path / "gate-pass",
            "--max-accuracy-drop-pp", "0",
            "--max-rss-increase-mib", "60",
        )
        self.assertEqual(gate_pass.returncode, 0, gate_pass.stderr)
        self.assertEqual(json.loads(gate_pass.stdout)["gate_status"], "pass")

        gate_fail = self.cli(
            "gate", out_a / "snapshot.json", out_b / "snapshot.json",
            "--out", self.path / "gate-fail",
            "--max-rss-increase-mib", "40",
        )
        self.assertEqual(gate_fail.returncode, 3, gate_fail.stderr)
        self.assertEqual(json.loads(gate_fail.stdout)["gate_status"], "regression")

    def test_cli_mock_fixture_replay_thermal_drop_hallucination_and_lmk(self):
        out = self.path / "cli-mock-out"
        result = self.cli(
            "device-probe",
            "--mock-fixture", self.fixture_path,
            "--suite", self.suite_path,
            "--package", "com.example.edgeeval",
            "--model", "demo-3b",
            "--quant", "int4",
            "--out", out,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        stdout_data = json.loads(result.stdout)
        self.assertTrue(stdout_data["valid"])
        self.assertEqual(stdout_data["source_kind"], "mock_simulation")
        self.assertEqual(stdout_data["timing_source"], "simulated_clock")
        self.assertTrue(stdout_data["lmk_detected"])

        self.assertEqual(sorted(p.name for p in out.iterdir()), ["probe-report.html", "probe-report.json", "snapshot.json"])

        val = self.cli("validate", out / "snapshot.json")
        self.assertEqual(val.returncode, 0, val.stderr)

        report = json.loads((out / "probe-report.json").read_text(encoding="utf-8"), parse_float=Decimal)
        summary = report["summary"]
        self.assertEqual(summary["ok_count"], 3)
        self.assertEqual(summary["oom_count"], 0)
        self.assertEqual(summary["error_count"], 1)
        self.assertEqual(summary["decode_tokens_per_s"]["tps_drop_pct"], 25)
        self.assertEqual(summary["memory"]["peak_rss_mib"], 380)
        self.assertEqual(summary["memory"]["peak_pss_mib"], 340)
        self.assertEqual(summary["thermal"]["max_temp_c"], Decimal("47.1"))
        self.assertEqual(summary["tool_calling"]["evaluated_cases"], 3)
        self.assertEqual(summary["tool_calling"]["passed_cases"], 2)
        self.assertEqual(summary["tool_calling"]["hallucination_count"], 1)
        self.assertTrue(summary["lmk_detected"])

        html = (out / "probe-report.html").read_text(encoding="utf-8")
        self.assertIn("MOCK SIMULATION", html)
        self.assertIn("PROCESS DISAPPEARED OR RESTARTED", html)
        self.assertIn("OOM/LMK cause is unverified", html)
        self.assertIn("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'", html)

    def test_tool_calling_accuracy_and_hallucination_variants(self):
        base_case = {
            "case_id": "t1",
            "prompt": "test",
            "tools": [{
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}, "days": {"type": "integer"}},
                        "required": ["city"],
                        "additionalProperties": False,
                    },
                },
            }],
            "expected_tool_call": {"name": "get_weather", "required_args": ["city"]},
        }
        # Pass
        ok = evaluate_tool_call(base_case, [{"function": {"name": "get_weather", "arguments": '{"city":"Seoul","days":3}'}}])
        self.assertTrue(ok["pass"])
        self.assertFalse(ok["hallucinated"])

        # Wrong tool name
        wrong = evaluate_tool_call(base_case, [{"function": {"name": "delete_db", "arguments": '{"city":"Seoul"}'}}])
        self.assertFalse(wrong["pass"])
        self.assertTrue(wrong["hallucinated"])
        self.assertIn("wrong_tool_name", wrong["error"])

        # Hallucinated argument
        extra = evaluate_tool_call(base_case, [{"function": {"name": "get_weather", "arguments": '{"city":"Seoul","secret":1}'}}])
        self.assertFalse(extra["pass"])
        self.assertTrue(extra["hallucinated"])
        self.assertIn("hallucinated_args", extra["error"])

        # Missing required arg
        missing = evaluate_tool_call(base_case, [{"function": {"name": "get_weather", "arguments": '{"days":2}'}}])
        self.assertFalse(missing["pass"])
        self.assertIn("missing_required_args", missing["error"])

        # Wrong argument type
        bad_type = evaluate_tool_call(base_case, [{"function": {"name": "get_weather", "arguments": '{"city":"Seoul","days":"three"}'}}])
        self.assertFalse(bad_type["pass"])
        self.assertIn("invalid_arg_type", bad_type["error"])

        # Malformed JSON arguments
        bad_json = evaluate_tool_call(base_case, [{"function": {"name": "get_weather", "arguments": '{bad json'}}])
        self.assertFalse(bad_json["pass"])
        self.assertTrue(bad_json["hallucinated"])
        self.assertEqual(bad_json["error"], "malformed_tool_arguments_json")

    def test_thermal_tps_drop_and_meminfo_parsers(self):
        self.assertIsNone(_compute_tps_drop([Decimal("20")])["tps_drop_pct"])
        drop2 = _compute_tps_drop([Decimal("40"), Decimal("30")])
        self.assertEqual(drop2["tps_drop_pct"], 25)
        drop4 = _compute_tps_drop([Decimal("40"), Decimal("40"), Decimal("20"), Decimal("20")])
        self.assertEqual(drop4["window_size"], 2)
        self.assertEqual(drop4["tps_drop_pct"], 50)

        temps = parse_thermal_temps("42500\nPermission denied\n39.2\n999999\n")
        self.assertEqual(temps, [Decimal("42.5"), Decimal("39.2")])

        mem = parse_meminfo("  Native Heap   102400\n  Dalvik Heap    20480\n        TOTAL   153600\n")
        self.assertEqual(mem["pss_mib"], 150)
        self.assertEqual(mem["rss_mib"], 150)
        self.assertEqual(mem["native_heap_mib"], 100)
        self.assertEqual(mem["dalvik_heap_mib"], 20)

    def test_subprocess_adb_transport_shell_false_and_error_handling(self):
        transport = SubprocessAdbTransport("emulator-5554", adb_bin="adb")
        self.assertEqual(transport.execution_mode, "real_adb")
        self.assertEqual(transport.timing_source, "wall_clock")

        completed = subprocess.CompletedProcess(["adb", "-s", "emulator-5554", "get-state"], 0, "device\n", "")
        with patch("subprocess.run", return_value=completed) as mock_run:
            res = transport.check_device()
        self.assertEqual(res.stdout, "device")
        mock_run.assert_called_once()
        self.assertFalse(mock_run.call_args.kwargs["shell"])
        self.assertEqual(mock_run.call_args.args[0], ("adb", "-s", "emulator-5554", "get-state"))

        with patch("subprocess.run", side_effect=FileNotFoundError("no adb")):
            with self.assertRaises(EdgeEvalError) as ctx:
                transport.check_device()
            self.assertEqual(ctx.exception.code, "E_ADB_MISSING")

        offline = subprocess.CompletedProcess(["adb", "-s", "emulator-5554", "get-state"], 1, "", "device offline")
        with patch("subprocess.run", return_value=offline):
            with self.assertRaises(EdgeEvalError) as ctx:
                transport.check_device()
            self.assertEqual(ctx.exception.code, "E_ADB_UNAVAILABLE")

    def test_lmk_pid_restart_detection(self):
        fixture = {
            "schema_version": 1,
            "fixture_kind": "synthetic_mock_device",
            "serial": "mock-lmk-01",
            "device_state": "device",
            "command_rules": [
                {
                    "match_prefix": ["shell", "pidof"],
                    "responses": [
                        {"returncode": 0, "stdout": "1001", "stderr": ""},
                        {"returncode": 0, "stdout": "2002", "stderr": ""},
                    ],
                },
                {
                    "match_prefix": ["shell", "dumpsys", "meminfo"],
                    "responses": [{"returncode": 0, "stdout": "TOTAL PSS: 102400", "stderr": ""}],
                },
            ],
        }
        sampler = AdbSampler(MockAdbTransport(fixture), package="com.example.edgeeval")
        sampler.preflight()
        self.assertFalse(sampler.lmk_detected)
        sample = sampler.sample_once(case_id="c1")
        self.assertTrue(sample["lmk_detected"])
        self.assertTrue(sampler.lmk_detected)

    def test_security_guards_serial_package_endpoint_and_out_refusal(self):
        for bad_serial in ("-H", "--help", "has space", "bad\0nul", "", "a" * 129, "bad/serial"):
            with self.assertRaises(EdgeEvalError) as ctx:
                validate_serial(bad_serial)
            self.assertEqual(ctx.exception.code, "E_ARGUMENT")

        for bad_pkg in ("com", "-bad.pkg", "com.bad..pkg", "com.bad pkg", "com.a\0b", "1bad.pkg"):
            with self.assertRaises(EdgeEvalError) as ctx:
                validate_package(bad_pkg)
            self.assertEqual(ctx.exception.code, "E_ARGUMENT")

        for bad_url in (
            "http://example.com/v1/chat/completions",
            "http://192.168.1.10:8080/v1/chat/completions",
            "http://0.0.0.0:8080/v1/chat/completions",
            "file:///etc/passwd",
            "ftp://127.0.0.1/model",
            "http://user:pass@127.0.0.1:8080/v1/chat/completions",
            "not-a-url",
        ):
            with self.assertRaises(EdgeEvalError) as ctx:
                validate_endpoint_url(bad_url)
            self.assertEqual(ctx.exception.code, "E_ARGUMENT")

        # Valid loopback URLs
        self.assertEqual(validate_endpoint_url("http://127.0.0.1:8080")["path"], "/v1/chat/completions")
        self.assertEqual(validate_endpoint_url("http://localhost:11434/v1/chat/completions")["host"], "localhost")
        self.assertEqual(validate_endpoint_url("http://[::1]:8080/v1/chat/completions")["port"], 8080)

        # CLI invalid --adb / --package / --endpoint / --timeout-seconds
        for extra_args in (
            ["--mock-fixture", self.fixture_path, "--adb", "-bad"],
            ["--mock-fixture", self.fixture_path, "--package", "badpkg"],
            ["--endpoint", "http://example.com/v1/chat/completions"],
            ["--mock-fixture", self.fixture_path, "--timeout-seconds", "NaN"],
            ["--mock-fixture", self.fixture_path, "--sample-interval-ms", "1"],
        ):
            res = self.cli("device-probe", "--suite", self.suite_path, "--out", self.path / "never-created", *extra_args)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertEqual(res.stdout, "")
            self.assertEqual(json.loads(res.stderr)["error"]["code"], "E_ARGUMENT")
            self.assertFalse((self.path / "never-created").exists())

        # Existing --out refusal (empty dir + existing file)
        empty_dir = self.path / "existing-empty"
        empty_dir.mkdir()
        existing_file = self.path / "existing-file"
        existing_file.write_text("KEEP", encoding="utf-8")
        for out in (empty_dir, existing_file):
            res = self.cli("device-probe", "--mock-fixture", self.fixture_path, "--suite", self.suite_path, "--out", out)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertEqual(json.loads(res.stderr)["error"]["code"], "E_OUTPUT_EXISTS")
        self.assertEqual(existing_file.read_text(encoding="utf-8"), "KEEP")

        # Missing parent directory -> exit 1 E_IO
        res_io = self.cli(
            "device-probe", "--mock-fixture", self.fixture_path,
            "--suite", self.suite_path, "--out", self.path / "missing-parent" / "out",
        )
        self.assertEqual(res_io.returncode, 1)
        self.assertEqual(json.loads(res_io.stderr)["error"]["code"], "E_IO")

    def test_html_xss_escaping_and_strict_json_rejection(self):
        xss = '</style><script>alert("xss")</script><img src=x onerror=alert(1)>'
        out = self.path / "xss-out"
        res = self.cli(
            "device-probe",
            "--mock-fixture", self.fixture_path,
            "--suite", self.suite_path,
            "--model", xss,
            "--quant", xss,
            "--device", xss,
            "--out", out,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        html = (out / "probe-report.html").read_text(encoding="utf-8")
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img ", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'", html)

        # Duplicate JSON keys rejected in suite & fixture
        dup_suite = self.path / "dup-suite.json"
        dup_suite.write_bytes(b'{"schema_version":1,"schema_version":1,"suite":{"suite_id":"s","suite_revision":"1","protocol_id":"p"},"cases":[{"case_id":"c1","prompt":"hi"}]}')
        res_dup_s = self.cli("device-probe", "--mock-fixture", self.fixture_path, "--suite", dup_suite, "--out", self.path / "dup-s-out")
        self.assertEqual(res_dup_s.returncode, 2)
        self.assertEqual(json.loads(res_dup_s.stderr)["error"]["code"], "E_JSON")

        dup_fix = self.path / "dup-fix.json"
        dup_fix.write_bytes(b'{"schema_version":1,"fixture_kind":"synthetic_mock_device","serial":"m1","serial":"m1","command_rules":[]}')
        res_dup_f = self.cli("device-probe", "--mock-fixture", dup_fix, "--suite", self.suite_path, "--out", self.path / "dup-f-out")
        self.assertEqual(res_dup_f.returncode, 2)
        self.assertEqual(json.loads(res_dup_f.stderr)["error"]["code"], "E_JSON")

        nan_suite = self.path / "nan-suite.json"
        nan_suite.write_bytes(b'{"schema_version":1,"suite":{"suite_id":"s","suite_revision":"1","protocol_id":"p"},"cases":[{"case_id":"c1","prompt":"hi","expected":NaN}]}')
        res_nan = self.cli("device-probe", "--mock-fixture", self.fixture_path, "--suite", nan_suite, "--out", self.path / "nan-out")
        self.assertEqual(res_nan.returncode, 2)
        self.assertEqual(json.loads(res_nan.stderr)["error"]["code"], "E_JSON")

    def test_http_endpoint_only_mode_without_adb_provenance(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockSSEHandler)
        server.daemon_threads = True
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        out = self.path / "http-only-out"
        res = self.cli(
            "device-probe",
            "--endpoint", f"http://127.0.0.1:{port}/v1/chat/completions",
            "--suite", self.suite_path,
            "--model", "qwen2.5-3b",
            "--out", out,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        stdout_data = json.loads(res.stdout)
        self.assertEqual(stdout_data["source_kind"], "http_endpoint")
        self.assertEqual(stdout_data["timing_source"], "wall_clock")
        self.assertFalse(stdout_data["lmk_detected"])

        report = json.loads((out / "probe-report.json").read_text(encoding="utf-8"), parse_float=Decimal)
        self.assertEqual(report["provenance"]["source"]["kind"], "http_endpoint")
        self.assertFalse(report["provenance"]["source"]["adb_attached"])
        self.assertIsNone(report["summary"]["memory"]["peak_rss_mib"])
        self.assertEqual(self.cli("validate", out / "snapshot.json").returncode, 0)


if __name__ == "__main__":
    unittest.main()
