"""CLI regression-gate boundaries using synthetic saved runs only."""
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_edgeeval import case, run

ROOT = Path(__file__).resolve().parents[1]


class Gate(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.base = self.write("base.json", run())
        self.candidate = self.write("candidate.json", run("candidate"))
        self.serial = 0

    def write(self, name, value):
        path = self.path / name
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        return path

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "edgeeval", *map(str, args)], cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")

    def gate(self, *flags, baseline=None, candidate=None, status="pass"):
        if baseline is not None:
            self.write("base.json", baseline)
        if candidate is not None:
            self.write("candidate.json", candidate)
        self.serial += 1
        out = self.path / f"gate-{self.serial}"
        result = self.cli("gate", self.base, self.candidate, "--out", out, *flags)
        self.assertEqual(result.returncode, {"pass": 0, "regression": 3, "insufficient_data": 4}[status], result.stderr)
        paths = json.loads(result.stdout)
        self.assertTrue(paths["valid"])
        self.assertEqual(paths["gate_status"], status)
        self.assertEqual(Path(paths["report_json"]), out / "report.json")
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["report.html", "report.json"])
        report = json.loads((out / "report.json").read_text(encoding="utf-8"), parse_float=Decimal)
        self.assertEqual(report["gate"]["status"], status)
        html = (out / "report.html").read_text(encoding="utf-8")
        self.assertIn(status, html)
        self.assertIn("unverified", html)
        self.assertIn("SYNTHETIC INPUT", html)
        return report, html

    def test_explicit_accuracy_limit_equality_and_all_case_denominator(self):
        b = [case("a"), case("b"), case("c", "error"), case("d", "oom")]
        c = [case("a"), case("b", "oom"), case("c", "error"), case("d", "oom")]
        report, _ = self.gate("--max-accuracy-drop-pp", "25", baseline=run(cases=b), candidate=run("candidate", c))
        self.assertEqual(report["gate"]["rules"], {"accuracy_drop_pp": dict(limit=25, observed=25, status="pass")})
        self.gate("--max-accuracy-drop-pp", "24.999999999999999999", status="regression")

    def test_fractional_accuracy_decides_before_display_rounding(self):
        b = [case(str(i)) for i in range(3)]
        c = [case("0", "error"), case("1"), case("2")]
        report, _ = self.gate("--max-accuracy-drop-pp", "33.333333333333333333", baseline=run(cases=b),
                              candidate=run("candidate", c), status="regression")
        self.assertEqual(report["gate"]["rules"]["accuracy_drop_pp"]["observed"], Decimal("33.333333"))
        self.gate("--max-accuracy-drop-pp", "33.333334")

    def test_sub_six_decimal_metric_decisions_use_raw_pairs(self):
        for flag, metric, rule in [("--max-ttft-increase-ms", "ttft_ms", "ttft_increase_ms"),
                                   ("--max-rss-increase-mib", "peak_rss_mib", "rss_increase_mib")]:
            with self.subTest(metric=metric):
                b = [case(**{metric: 0})]
                c = [case(**{metric: "EXACT"})]
                raw = json.dumps(run("candidate", c)).replace('"EXACT"', "0.000000000000000002").encode()
                report, _ = self.gate(flag, "0.000000000000000001", baseline=run(cases=b), candidate=raw, status="regression")
                self.assertEqual(report["gate"]["rules"][rule]["observed"], 0)
                self.gate(flag, "0.000000000000000002")

    def test_paired_mean_exact_boundary(self):
        b = [case(str(i), ttft_ms=0) for i in range(3)]
        c = [case("0", ttft_ms=0), case("1", ttft_ms=0), case("2", ttft_ms=1)]
        self.gate("--max-ttft-increase-ms", "0.333333333333333333", baseline=run(cases=b),
                  candidate=run("candidate", c), status="regression")
        self.gate("--max-ttft-increase-ms", "0.333334")

    def test_zero_metrics_and_improvements_pass_zero_limits(self):
        self.gate("--max-ttft-increase-ms", "0", "--max-rss-increase-mib", "0", "--max-accuracy-drop-pp", "0",
                  baseline=run(cases=[case(ttft_ms=0, peak_rss_mib=1)]),
                  candidate=run("candidate", [case(ttft_ms=0, peak_rss_mib=0)]))
        self.gate("--max-ttft-increase-ms", "1e18", "--max-rss-increase-mib", "1e18", "--max-accuracy-drop-pp", "100")

    def test_missing_null_and_non_ok_metrics_are_not_zero(self):
        b = [case("a", ttft_ms=0), case("b", ttft_ms=0), case("c", "error", ttft_ms=0), case("d", ttft_ms=0)]
        c = [case("a"), case("b", ttft_ms=None), case("c", ttft_ms=0), case("d", "oom", ttft_ms=0)]
        report, _ = self.gate("--max-ttft-increase-ms", "0", baseline=run(cases=b), candidate=run("candidate", c), status="insufficient_data")
        self.assertEqual(report["gate"]["rules"]["ttft_increase_ms"],
                         dict(limit=0, observed=None, paired_count=0, min_paired_cases=1, status="insufficient_data"))

    def test_minimum_pair_count_and_status_precedence(self):
        b = [case("a", ttft_ms=0), case("b")]
        c = [case("a", ttft_ms=1), case("b", "error")]
        report, _ = self.gate("--max-accuracy-drop-pp", "0", "--max-ttft-increase-ms", "0", "--min-paired-cases", "2",
                              baseline=run(cases=b), candidate=run("candidate", c), status="regression")
        self.assertEqual(report["gate"]["rules"]["ttft_increase_ms"]["status"], "insufficient_data")
        self.gate("--max-accuracy-drop-pp", "100", "--max-ttft-increase-ms", "0", "--min-paired-cases", "2", status="insufficient_data")
        self.gate("--max-ttft-increase-ms", "1", "--min-paired-cases", "1")
        self.gate("--max-ttft-increase-ms", "1", "--min-paired-cases", "10000", status="insufficient_data")

    def test_performance_regression_overrides_another_missing_metric(self):
        report, _ = self.gate("--max-ttft-increase-ms", "0", "--max-rss-increase-mib", "0",
                              baseline=run(cases=[case(ttft_ms=0)]),
                              candidate=run("candidate", [case(ttft_ms=1)]), status="regression")
        self.assertEqual(report["gate"]["rules"]["rss_increase_mib"]["status"], "insufficient_data")

    def test_invalid_thresholds_and_arguments_leave_no_output(self):
        flags = ["--max-accuracy-drop-pp", "--max-ttft-increase-ms", "--max-rss-increase-mib"]
        args = [[], ["--min-paired-cases", "1"], [flags[0], "0", "--min-paired-cases", "1"], ["--max-tps-drop", "1"], [flags[0]]]
        for flag in flags:
            args += [[flag, value] for value in ("nan", "NaN", "inf", "Infinity", "true", "false", "-1", "1e19", "1e400", "1e-19", "9" * 65, "1_0", "0x10")]
        args += [[flags[0], "100.000000000000000001"]]
        args += [[flags[1], "0", "--min-paired-cases", value] for value in ("0", "10001", "1.0", "true", "-1", "9" * 5000)]
        out = self.path / "invalid"
        for options in args:
            with self.subTest(options=[s[:70] for s in options]):
                result = self.cli("gate", self.base, self.candidate, "--out", out, *options)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(json.loads(result.stderr)["error"]["code"], ("E_ARGUMENT", "E_LIMIT"))
                self.assertFalse(out.exists())

    def test_output_and_input_errors_take_precedence(self):
        out = self.path / "existing"
        out.mkdir()
        for target, expected in [(out, 2), (self.path / "absent" / "out", 1)]:
            result = self.cli("gate", self.base, self.candidate, "--out", target, "--max-ttft-increase-ms", "0")
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertEqual(result.stdout, "")
        self.write("candidate.json", run("candidate", [case()]))
        result = self.cli("gate", self.base, self.candidate, "--out", self.path / "incompatible", "--max-accuracy-drop-pp", "0")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "E_INCOMPATIBLE")
        self.assertEqual(result.stdout, "")

    def test_regression_output_collision_preserves_existing_bytes(self):
        self.write("base.json", run(cases=[case()]))
        self.write("candidate.json", run("candidate", [case(status="oom")]))
        self.gate("--max-accuracy-drop-pp", "0", status="regression")
        out = self.path / "gate-1"
        before = {p: p.read_bytes() for p in (self.base, self.candidate, *out.iterdir())}
        result = self.cli("gate", self.base, self.candidate, "--out", out, "--max-accuracy-drop-pp", "0")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "E_OUTPUT_EXISTS")
        self.assertEqual(result.stdout, "")
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_partial_report_write_has_no_gate_success_stdout(self):
        from edgeeval.__main__ import main
        original = Path.open
        def fail_second(path, *args, **kwargs):
            if path.name == "report.html":
                raise PermissionError("induced second-write failure")
            return original(path, *args, **kwargs)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(Path, "open", fail_second), redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(["gate", str(self.base), str(self.candidate), "--out", str(self.path / "partial"), "--max-ttft-increase-ms", "0"])
        self.assertEqual(status, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "E_IO")

    def test_compare_report_remains_without_gate_block(self):
        report, _ = self.gate("--max-accuracy-drop-pp", "0")
        out = self.path / "comparison"
        result = self.cli("compare", self.base, self.candidate, "--out", out)
        self.assertEqual(result.returncode, 0, result.stderr)
        comparison = json.loads((out / "report.json").read_text(), parse_float=Decimal)
        del report["gate"]
        self.assertEqual(comparison, report)
        self.assertNotIn("gate", comparison)
        self.assertNotIn("Regression gate", (out / "report.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
