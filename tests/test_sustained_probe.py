"""Sustained sessions retain real clock, source and incomplete measurement evidence."""

import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from edgeeval.core import EdgeEvalError, MAX_BYTES
from edgeeval.probe import _invoke_endpoint, run_device_probe, validate_endpoint_url

ROOT = Path(__file__).resolve().parents[1]


class _StreamHandler(http.server.BaseHTTPRequestHandler):
    requests = []
    slow = False
    usage = True
    streaming = True

    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append(request)
        if not self.streaming:
            time.sleep(0.02)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"ok"}}],"usage":{"completion_tokens":2}}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json" if self.slow == "json_partial" else "text/event-stream")
        self.end_headers()
        try:
            if self.slow:
                # Each byte arrives inside the socket timeout, but the request must stop.
                prefix = b'data: {"choices": [' if self.slow == "sse_partial" else (b'{"choices": [' if self.slow == "json_partial" else b"")
                self.wfile.write(prefix)
                self.wfile.flush()
                for _ in range(100):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.01)
            else:
                for content in ("o", "k"):
                    time.sleep(0.012)
                    self.wfile.write(("data: " + json.dumps({"choices": [{"delta": {"content": content}}]}) + "\n\n").encode())
                    self.wfile.flush()
                if self.usage:
                    self.wfile.write(b'data: {"choices":[],"usage":{"completion_tokens":2}}\n\n')
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class SustainedProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.suite = self.path / "suite.json"
        self.fixture = self.path / "fixture.json"
        self.suite_doc = {
            "schema_version": 1,
            "suite": {"suite_id": "soak", "suite_revision": "1", "protocol_id": "single-stream"},
            "cases": [{"case_id": "tool", "prompt": "Return the fixed tool call.",
                       "expected_tool_call": {"name": "ready", "arguments": {"ok": True}}}],
        }
        self.fixture_doc = {
            "schema_version": 1, "fixture_kind": "synthetic_mock_device", "serial": "mock-soak",
            "default_response": {"returncode": 0, "stdout": "", "stderr": "", "latency_ms": 0},
            "command_rules": [
                {"match_prefix": ["shell", "pidof"], "responses": [{"returncode": 0, "stdout": "42", "stderr": "", "latency_ms": 0}]},
                {"match_prefix": ["shell", "dumpsys"], "responses": [{"returncode": 0, "stdout": "TOTAL PSS: 102400 TOTAL RSS: 204800", "stderr": "", "latency_ms": 0}]},
                {"match_prefix": ["shell", "cat"], "responses": [{"returncode": 0, "stdout": "42000", "stderr": "", "latency_ms": 0}]},
            ],
            "inference_responses": [{"case_id": "tool", "duration_ms": 10000, "ttft_ms": 100,
                                     "decode_tokens_per_s": 20, "completion_tokens": 20,
                                     "tool_calls": [{"function": {"name": "ready", "arguments": '{"ok":true}'}}]}],
        }
        self.write_inputs()

    def write_inputs(self):
        self.suite.write_text(json.dumps(self.suite_doc), encoding="utf-8")
        self.fixture.write_text(json.dumps(self.fixture_doc), encoding="utf-8")

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, "-B", "-m", "edgeeval", *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True, env=env)

    def probe(self, **kwargs):
        return run_device_probe(suite_path=self.suite, mock_fixture_path=self.fixture,
                                package="com.example.soak", model_id="fixed-model", quant_label="int4",
                                session_id="session-soak", duration_seconds=300, **kwargs)

    def server(self, slow=False, usage=True, streaming=True):
        _StreamHandler.requests = []
        _StreamHandler.slow = slow
        _StreamHandler.usage = usage
        _StreamHandler.streaming = streaming
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StreamHandler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"

    def test_cli_300_second_replay_is_deterministic_and_snapshot_v1_pairs(self):
        out = self.path / "out"
        start = time.monotonic()
        args = ["device-probe", "--suite", self.suite, "--mock-fixture", self.fixture,
                "--package", "com.example.soak", "--model", "fixed-model", "--quant", "int4",
                "--session-id", "session-soak", "--duration-seconds", "300"]
        first = self.cli(*args, "--out", out)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertLess(time.monotonic() - start, 5)
        card = json.loads((out / "device-reality-card.json").read_text())
        report = json.loads((out / "probe-report.json").read_text())
        self.assertEqual(card["session_id"], "session-soak")
        self.assertEqual(card["session"]["requested_duration_ms"], 300000)
        self.assertEqual(card["session"]["elapsed_ms"], 300000)
        self.assertEqual(card["session"]["timing_source"], "simulated_clock")
        self.assertEqual(card["measurement_status"], "complete")
        self.assertEqual(card["quality_verdict"], "not_evaluated")
        self.assertTrue(card["provenance"]["synthetic_mode"])
        self.assertEqual(card["provenance"]["inference_endpoint"]["placement"], "unverified")
        self.assertEqual(card["windows"]["first"]["metrics"]["ttft_ms"]["count"], 3)
        self.assertEqual(card["windows"]["last"]["metrics"]["ttft_ms"]["count"], 3)
        self.assertEqual(len(report["cases"]), 30)
        self.assertTrue(all(s["session_id"] == "session-soak" for s in report["adb_samples"]))
        self.assertTrue(all(c["session_id"] == "session-soak" for c in report["cases"]))
        second = self.cli(*args, "--run-id", "replay-b", "--out", self.path / "again")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((out / "device-reality-card.json").read_bytes(),
                         (self.path / "again" / "device-reality-card.json").read_bytes())
        valid = self.cli("validate", out / "snapshot.json")
        self.assertEqual(valid.returncode, 0, valid.stderr)
        gate = self.cli("gate", out / "snapshot.json", self.path / "again" / "snapshot.json",
                        "--max-ttft-increase-ms", "0", "--min-paired-cases", "30", "--out", self.path / "gate")
        self.assertEqual(gate.returncode, 0, gate.stderr)
        self.assertEqual(json.loads(gate.stdout)["gate_status"], "pass")
        exists = self.cli(*args, "--out", out)
        self.assertEqual(exists.returncode, 2)
        self.assertEqual(json.loads(exists.stderr)["error"]["code"], "E_OUTPUT_EXISTS")

    def test_missing_metrics_and_invalid_tool_grammar_are_visible(self):
        self.fixture_doc["command_rules"] = []
        self.fixture_doc["inference_responses"][0]["tool_calls"][0]["function"]["arguments"] = "{broken"
        self.write_inputs()
        card = self.probe()["device_reality_card"]
        self.assertEqual(card["measurement_status"], "partial")
        metrics = card["windows"]["first"]["metrics"]
        self.assertEqual(metrics["max_temp_c"], {"value": None, "count": 0, "status": "unavailable"})
        self.assertEqual(metrics["rss_mib"]["status"], "unavailable")
        self.assertEqual(metrics["tool_grammar_error_rate"]["value"], 1)
        self.assertIn("tool_grammar_error", card["classifications"])
        self.assertIn("missing_thermal", card["classifications"])

    def test_first_window_partial_and_overrun_are_not_a_pass(self):
        self.fixture_doc["inference_responses"][0]["duration_ms"] = 35000
        self.write_inputs()
        result = run_device_probe(suite_path=self.suite, mock_fixture_path=self.fixture,
                                  model_id="m", quant_label="q", duration_seconds=60, session_id="partial", timeout_seconds=60)
        card = result["device_reality_card"]
        self.assertEqual(card["windows"]["first"]["request_count"], 0)
        self.assertEqual(card["windows"]["first"]["metrics"]["ttft_ms"]["value"], None)
        self.assertIn("baseline_partial", card["classifications"])
        self.assertGreater(card["session"]["overrun_ms"], 0)
        self.assertEqual(card["session"]["completion_status"], "duration_reached_with_overrun")

    def test_process_missing_is_observed_without_claiming_oom(self):
        self.fixture_doc["command_rules"][0]["responses"].append({"returncode": 1, "stdout": "", "stderr": ""})
        self.write_inputs()
        result = self.probe()
        card = result["device_reality_card"]
        self.assertIn("process_gone", card["classifications"])
        self.assertEqual(card["oom"]["status"], "unverified")
        self.assertIsNone(card["oom"]["detected"])
        self.assertEqual(result["probe_report"]["summary"]["oom_count"], 0)
        self.assertNotIn("OOM PROCESS KILL DETECTED", result["probe_html_text"])

    def test_short_wall_http_stream_has_fixed_requests_and_no_device_claim(self):
        endpoint = self.server()
        start = time.monotonic()
        result = run_device_probe(suite_path=self.suite, endpoint=endpoint, duration_seconds=0.16,
                                  session_id="wall-session", model_id="<script>x</script>", quant_label="q")
        elapsed = time.monotonic() - start
        card = result["device_reality_card"]
        self.assertGreaterEqual(elapsed, 0.16)
        self.assertLess(elapsed, 1)
        self.assertEqual(card["session"]["timing_source"], "wall_clock")
        self.assertFalse(card["provenance"]["synthetic_mode"])
        self.assertEqual(card["provenance"]["telemetry"]["kind"], "unavailable")
        self.assertEqual(card["provenance"]["inference_endpoint"]["placement"], "unverified")
        self.assertGreater(len(_StreamHandler.requests), 1)
        self.assertTrue(all(r == _StreamHandler.requests[0] for r in _StreamHandler.requests))
        self.assertNotIn("<script>", result["device_reality_html_text"])
        self.assertIn("&lt;script&gt;", result["device_reality_html_text"])
        self.assertIn("default-src 'none'", result["device_reality_html_text"])

    def test_total_request_timeout_stops_slow_drip_stream(self):
        for mode in (True, "sse_partial", "json_partial"):
            with self.subTest(mode=mode):
                endpoint = self.server(slow=mode)
                start = time.monotonic()
                outcome = _invoke_endpoint(validate_endpoint_url(endpoint), self.suite_doc["cases"][0],
                                           model_id="m", timeout_seconds=0.06)
                self.assertLess(time.monotonic() - start, 0.4)
                self.assertEqual(outcome["status"], "error")
                self.assertEqual(outcome["error_kind"], "timeout")

    def test_shutdown_partial_eof_is_timeout_before_response_parsing(self):
        # POSIX can return partial data on shutdown instead of raising a socket error.
        for content_type, status, body in (("text/event-stream", 200, b'data: {"choices": ['),
                                          ("application/json", 200, b'{"choices": ['),
                                          ("application/json", 503, b"partial error body")):
            with self.subTest(content_type=content_type, status=status):
                stopped = threading.Event()
                connection = Mock()
                connection.sock.shutdown.side_effect = lambda *args: stopped.set()
                response = Mock(status=status)
                response.getheader.return_value = content_type

                def partial_read(*args):
                    self.assertTrue(stopped.wait(1), "Request deadline did not shut down the socket")
                    return body

                response.read.side_effect = response.readline.side_effect = partial_read
                connection.getresponse.return_value = response
                with patch("edgeeval.probe.http.client.HTTPConnection", return_value=connection):
                    try:
                        outcome = _invoke_endpoint(validate_endpoint_url("http://127.0.0.1:1"), self.suite_doc["cases"][0],
                                                   model_id="m", timeout_seconds=0.01)
                    except EdgeEvalError as exc:
                        self.fail(f"Deadline EOF must remain a request timeout, got {exc.code}")
                self.assertEqual(outcome["status"], "error")
                self.assertEqual(outcome["error_kind"], "timeout")

    def test_throughput_without_token_usage_is_explicitly_estimated(self):
        endpoint = self.server(usage=False)
        result = run_device_probe(suite_path=self.suite, endpoint=endpoint, duration_seconds=0.16,
                                  session_id="estimated", model_id="m", quant_label="q")
        card = result["device_reality_card"]
        self.assertEqual(card["windows"]["first"]["metrics"]["decode_tokens_per_s"]["status"], "estimated")
        self.assertEqual(result["probe_report"]["cases"][0]["decode_token_count_source"], "emitted_chunks")
        self.assertEqual(card["measurement_status"], "partial")

    def test_nonstreaming_ttft_and_pss_fallback_do_not_claim_measurements(self):
        endpoint = self.server(streaming=False)
        result = run_device_probe(suite_path=self.suite, endpoint=endpoint, duration_seconds=0.16,
                                  session_id="json-only", model_id="m", quant_label="q")
        self.assertEqual(result["device_reality_card"]["windows"]["first"]["metrics"]["ttft_ms"]["status"], "estimated")
        self.fixture_doc["command_rules"][1]["responses"][0]["stdout"] = "TOTAL PSS: 102400"
        self.write_inputs()
        metrics = self.probe()["device_reality_card"]["windows"]["first"]["metrics"]
        self.assertIsNone(metrics["rss_mib"]["value"])
        self.assertEqual(metrics["pss_mib"]["value"], 100)

    def test_duration_numeric_guards_and_lease_session_propagation(self):
        for bad in (True, float("nan"), float("inf"), -1, 0):
            with self.subTest(bad=bad), self.assertRaises(EdgeEvalError):
                run_device_probe(suite_path=self.suite, mock_fixture_path=self.fixture, duration_seconds=bad)
        for bad_id in ("", False, "bad id"):
            with self.subTest(session_id=bad_id), self.assertRaises(EdgeEvalError):
                run_device_probe(suite_path=self.suite, mock_fixture_path=self.fixture, session_id=bad_id)
        env = dict(os.environ, DROID_CHAOS_SESSION_ID="lease-session")
        out = self.path / "env"
        result = self.cli("device-probe", "--suite", self.suite, "--mock-fixture", self.fixture,
                          "--duration-seconds", "1", "--model", "m", "--quant", "q", "--out", out, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((out / "device-reality-card.json").read_text())["session_id"], "lease-session")
        with patch.dict(os.environ, {"DROID_CHAOS_SESSION_ID": "lease-session"}):
            with self.assertRaises(EdgeEvalError):
                self.probe()

    def test_simulated_timeout_and_zero_clock_stop_are_classified(self):
        self.fixture_doc["inference_responses"][0]["duration_ms"] = 100000
        self.write_inputs()
        card = self.probe()["device_reality_card"]
        self.assertIn("request_timeout", card["classifications"])
        self.assertEqual(card["session"]["elapsed_ms"], 300000)
        self.assertEqual(card["measurement_status"], "partial")
        self.assertTrue(all(f["session_id"] == "session-soak" for f in card["failures"]))
        self.fixture_doc["inference_responses"][0]["duration_ms"] = 0
        self.write_inputs()
        card = self.probe()["device_reality_card"]
        self.assertEqual(card["session"]["completion_status"], "incomplete")
        self.assertIn("no_clock_progress", card["classifications"])

    def test_repeated_snapshot_budget_fails_before_output_but_one_pass_is_valid(self):
        self.suite_doc["cases"][0]["expected"] = "x" * 9000
        self.fixture_doc["inference_responses"][0]["duration_ms"] = 100
        self.write_inputs()
        args = ["device-probe", "--suite", self.suite, "--mock-fixture", self.fixture,
                "--package", "com.example.soak", "--model", "fixed-model", "--quant", "int4",
                "--session-id", "snapshot-budget"]
        single_out = self.path / "single-pass"
        single = self.cli(*args, "--out", single_out)
        self.assertEqual(single.returncode, 0, single.stderr)
        self.assertLess((single_out / "snapshot.json").stat().st_size, MAX_BYTES)
        validated = self.cli("validate", single_out / "snapshot.json")
        self.assertEqual(validated.returncode, 0, validated.stderr)

        sustained_out = self.path / "too-large"
        result = self.cli(*args, "--duration-seconds", "300", "--out", sustained_out)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        error = json.loads(result.stderr)
        self.assertEqual(error["error"]["code"], "E_LIMIT")
        self.assertEqual(error["error"]["location"], "snapshot")
        self.assertEqual(error["session_id"], "snapshot-budget")
        self.assertFalse(sustained_out.exists())

    def test_snapshot_budget_also_counts_final_metadata_and_newline(self):
        with patch("edgeeval.probe.MAX_BYTES", 512), self.assertRaises(EdgeEvalError) as ctx:
            run_device_probe(suite_path=self.suite, mock_fixture_path=self.fixture,
                             model_id="m", quant_label="q", session_id="metadata-budget")
        self.assertEqual(ctx.exception.code, "E_LIMIT")
        self.assertEqual(ctx.exception.location, "snapshot")


if __name__ == "__main__":
    unittest.main()
