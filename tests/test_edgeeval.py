"""Behavioral acceptance checks for the bounded offline v1 contract."""
import copy
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
METRICS = ("ttft_ms", "decode_tokens_per_s", "peak_rss_mib")


def case(cid="a", status="ok", expected=None, actual=None, **metrics):
    value = dict(case_id=cid, status=status, expected=expected, metrics=metrics)
    if status == "ok":
        value["actual"] = actual
    return value


def run(rid="baseline", cases=None):
    return dict(schema_version=1, run_id=rid,
                suite=dict(suite_id="demo", suite_revision="1", protocol_id="p1"),
                device=dict(label="synthetic", os="example"),
                model=dict(label="example", revision="1"),
                runtime=dict(label="example", version="1"),
                source=dict(kind="synthetic", description="Illustrative only", claims=[]),
                cases=cases if cases is not None else [case(), case("b", "oom")])


class Acceptance(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.base = self.write("base.json", run())
        self.candidate = self.write("candidate.json", run("candidate"))
        self.serial = 0

    def write(self, name, value):
        p = self.path / name
        p.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        return p

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "edgeeval", *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")

    def invalid(self, value, code="E_SCHEMA", exit_code=2):
        p = self.write("invalid.json", value)
        result = self.cli("compare", p, self.candidate, "--out", self.path / "invalid-out")
        self.assertEqual(result.returncode, exit_code, result.stderr)
        self.assertEqual(result.stdout, "")
        error = json.loads(result.stderr)["error"]
        self.assertEqual(error["code"], code)
        self.assertTrue(error["location"])
        self.assertFalse((self.path / "invalid-out").exists())

    def compare(self, baseline=None, candidate=None):
        if baseline is not None:
            self.write("base.json", baseline)
        if candidate is not None:
            self.write("candidate.json", candidate)
        self.serial += 1
        out = self.path / f"report-{self.serial}"
        result = self.cli("compare", self.base, self.candidate, "--out", out)
        self.assertEqual(result.returncode, 0, result.stderr)
        paths = json.loads(result.stdout)
        self.assertTrue(paths["valid"])
        self.assertEqual(Path(paths["report_json"]), out / "report.json")
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["report.html", "report.json"])
        return json.loads((out / "report.json").read_text(encoding="utf-8"),
                          parse_float=Decimal), (out / "report.html").read_text(encoding="utf-8"), out

    def test_T01_validate_snapshot(self):
        before = set(self.path.iterdir())
        result = self.cli("validate", self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = json.loads(result.stdout)
        self.assertEqual(result, dict(valid=True, schema_version=1, run_id="baseline", case_count=2,
                         path=str(self.base.resolve()), sha256=hashlib.sha256(self.base.read_bytes()).hexdigest(),
                         source_kind="synthetic", verification="unverified"))
        self.assertEqual(before, set(self.path.iterdir()))

    def test_T02_strict_json(self):
        good = self.base.read_bytes()
        for value in [b"{", b"\xef\xbb\xbf" + good, b"\xff", good[:-1] + b',"schema_version":1}',
                      good.replace(b'"expected": null', b'"expected":{"x":1,"x":2}', 1)]:
            with self.subTest(value=value[:40]):
                self.invalid(value, "E_JSON")

    def test_T03_schema(self):
        for key, val in [("schema_version", 2), ("schema_version", True), ("schema_version", 1.0),
                         ("extra", 1), ("model", {"label": " ", "revision": "1"})]:
            value = run(); value[key] = val
            self.invalid(value)
        value = run(); del value["device"]; self.invalid(value)
        for parent in ["suite", "device", "model", "runtime", "source"]:
            value = run(); value[parent]["extra"] = 1; self.invalid(value)
        value = run(); value["cases"][0]["extra"] = 1; self.invalid(value)

    def test_T04_case_identity(self):
        self.invalid(run(cases=[]))
        self.invalid(run(cases=[case(), case()]), "E_DUPLICATE_CASE")
        for invalid_id in ["a\n", "-a", "中", "a" * 129, ""]:
            value = run(); value["run_id"] = invalid_id; self.invalid(value)
            self.invalid(run(cases=[case(invalid_id)]))

    def test_T05_numbers(self):
        for metric in METRICS:
            for value in [True, False, "1", -1]:
                self.invalid(run(cases=[case(**{metric: value})]))
            for token, code in [("NaN", "E_JSON"), ("Infinity", "E_JSON"), ("-Infinity", "E_JSON"), ("1e400", "E_LIMIT")]:
                raw = json.dumps(run(cases=[case(**{metric: "TOKEN"})])).replace('"TOKEN"', token).encode()
                self.invalid(raw, code)

    def test_T06_units(self):
        for key in ["ttft_s", "rss_mb", "units", "accuracy"]:
            self.invalid(run(cases=[case(**{key: 1})]))
        value = run(); value["accuracy"] = 1; self.invalid(value)

    def test_T07_metric_boundaries(self):
        self.compare(run(cases=[case(ttft_ms=0, peak_rss_mib=0, decode_tokens_per_s=0.1)]),
                     run("candidate", [case()]))
        self.invalid(run(cases=[case(decode_tokens_per_s=0)]))

    def test_T08_actual_presence(self):
        report, _, _ = self.compare()
        self.assertTrue(report["cases"][0]["baseline"]["exact_match"])
        value = run(); del value["cases"][0]["actual"]; self.invalid(value)
        for status in ["error", "oom"]:
            value = run(cases=[case(status=status)]); value["cases"][0]["actual"] = None; self.invalid(value)
        self.invalid(run(cases=[case(status="unknown")]))

    def incompatible(self, candidate):
        self.write("candidate.json", candidate)
        result = self.cli("compare", self.base, self.candidate, "--out", self.path / "bad")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "E_INCOMPATIBLE")
        self.assertFalse((self.path / "bad").exists())

    def test_T09_suite(self):
        for field in run()["suite"]:
            value = run("candidate"); value["suite"][field] = "changed"; self.incompatible(value)
        self.incompatible(run())

    def test_T10_case_sets(self):
        value = run("candidate"); value["cases"].reverse()
        report, _, _ = self.compare(candidate=value)
        self.assertEqual([c["case_id"] for c in report["cases"]], ["a", "b"])
        self.incompatible(run("candidate", [case()]))
        self.incompatible(run("candidate", [case(), case("b", "oom"), case("c")]))

    def test_T11_expected(self):
        self.incompatible(run("candidate", [case(expected=1), case("b", "oom")]))
        self.compare(run(cases=[case(expected={"x": 1, "y": None})]),
                     run("candidate", [case(expected={"y": None, "x": 1})]))

    def test_T12_T13_exact_json(self):
        pairs = [({"a": [1, None], "b": True}, {"b": True, "a": [1.0, None]}, True),
                 ([1, 2], [2, 1], False), ("A", "a", False), ("x", " x", False),
                 ("é", "e\u0301", False), (True, 1, False), (None, None, True),
                 (1, 1.0, True), (9007199254740993, 9007199254740992, False)]
        values = [case(str(i), expected=e, actual=a) for i, (e, a, _) in enumerate(pairs)]
        report, _, _ = self.compare(run(cases=values), run("candidate", copy.deepcopy(values)))
        self.assertEqual([c["baseline"]["exact_match"] for c in report["cases"]], [p[2] for p in pairs])
        raw = json.dumps(run(cases=[case(expected="EXACT", actual=1)])).replace('"EXACT"', '1.0000000000000001').encode()
        report, _, _ = self.compare(raw, raw.replace(b'"baseline"', b'"candidate"'))
        self.assertFalse(report["cases"][0]["baseline"]["exact_match"])

    def test_T14_denominator(self):
        b = [case("a"), case("b", expected=1, actual=2), case("c", "error"), case("d", "oom")]
        c = [case("a"), case("b", expected=1, actual=1), case("c"), case("d", "oom")]
        report, html, _ = self.compare(run(cases=b), run("candidate", c))
        self.assertEqual(report["accuracy"], dict(baseline=dict(matched=1, total=4, rate=Decimal("0.25")),
                          candidate=dict(matched=3, total=4, rate=Decimal("0.75")), delta_rate=Decimal("0.5")))
        self.assertEqual(report["status_counts"]["baseline"], dict(ok=2, error=1, oom=1))
        self.assertIn("1/4", html)

    def test_T15_paired_metrics(self):
        b = [case(ttft_ms=100), case("b", ttft_ms=1000), case("c", "oom", ttft_ms=10)]
        c = [case(ttft_ms=80), case("b", ttft_ms=None), case("c", ttft_ms=30)]
        report, _, _ = self.compare(run(cases=b), run("candidate", c))
        self.assertEqual(report["metrics"]["ttft_ms"], dict(paired_count=1, excluded_case_ids=["b", "c"],
                         baseline_mean=100, candidate_mean=80, delta=-20))
        self.assertEqual(report["cases"][2]["baseline"]["metrics"]["ttft_ms"], 10)

    def test_T16_missing_metrics(self):
        report, html, _ = self.compare(run(cases=[case(ttft_ms=1)]), run("candidate", [case()]))
        for metric in METRICS:
            self.assertEqual(report["metrics"][metric], dict(paired_count=0, excluded_case_ids=["a"],
                             baseline_mean=None, candidate_mean=None, delta=None))
            self.assertIsNone(report["cases"][0]["candidate"]["metrics"][metric])
        self.assertIn("不可用", html)

    def test_T17_directions(self):
        report, _, _ = self.compare(run(cases=[case(ttft_ms=100, decode_tokens_per_s=20, peak_rss_mib=200)]),
                     run("candidate", [case(ttft_ms=80, decode_tokens_per_s=25, peak_rss_mib=250)]))
        self.assertEqual([report["metrics"][m]["delta"] for m in METRICS], [-20, 5, 50])

    def test_T18_rounding(self):
        for b, c, expected in [(0, 0.0000005, "0.000001"), (0.0000005, 0, "-0.000001")]:
            report, _, _ = self.compare(run(cases=[case(ttft_ms=b)]), run("candidate", [case(ttft_ms=c)]))
            self.assertEqual(report["metrics"]["ttft_ms"]["delta"], Decimal(expected))
        b = [case("a", ttft_ms=10**18), case("b", ttft_ms=10**18), case("c", "error")]
        c = [case("a", ttft_ms=10**18-1), case("b", ttft_ms=10**18), case("c", "error")]
        report, _, _ = self.compare(run(cases=b), run("candidate", c))
        self.assertEqual(report["accuracy"]["baseline"]["rate"], Decimal("0.666667"))
        self.assertEqual(report["metrics"]["ttft_ms"]["candidate_mean"], Decimal("999999999999999999.5"))
        self.assertEqual(report["metrics"]["ttft_ms"]["delta"], Decimal("-0.5"))
        b = [case("a", ttft_ms=0), case("b", ttft_ms=0), case("c", ttft_ms=1)]
        c = [case("a", ttft_ms=0), case("b", ttft_ms=0), case("c", ttft_ms=2)]
        report, _, _ = self.compare(run(cases=b), run("candidate", c))
        summary = report["metrics"]["ttft_ms"]
        self.assertEqual(summary["baseline_mean"], Decimal("0.333333"))
        self.assertEqual(summary["candidate_mean"], Decimal("0.666667"))
        self.assertEqual(summary["delta"], Decimal("0.333333"))

    def test_T19_T20_T21_provenance_metadata_injection(self):
        payload = '</style><script>alert("x")</script><img src=x onerror="x"> javascript: &'
        c = run("candidate"); c["source"] = dict(kind="imported", description=payload, claims=["airgap NPU measured", payload])
        for group in ["device", "model", "runtime"]:
            for key in c[group]: c[group][key] = payload
        report, html, _ = self.compare(candidate=c)
        self.assertEqual(report["provenance"]["verification"], "unverified")
        self.assertTrue(report["provenance"]["contains_synthetic"])
        self.assertEqual(report["provenance"]["source_kinds"], dict(baseline="synthetic", candidate="imported"))
        self.assertEqual(len(report["compatibility"]["metadata_differences"]), 6)
        self.assertIn("含合成输入", html)
        self.assertIn("unverified", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&quot;", html)
        self.assertIn("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'", html)

    def test_T23_no_overwrite(self):
        empty = self.path / "empty"; empty.mkdir()
        existing = self.write("existing", b"KEEP")
        for out in [empty, existing, self.base]:
            result = self.cli("compare", self.base, self.candidate, "--out", out)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(json.loads(result.stderr)["error"]["code"], "E_OUTPUT_EXISTS")
        _, _, out = self.compare()
        before = {p: p.read_bytes() for p in [self.base, existing, *out.iterdir()]}
        result = self.cli("compare", self.base, self.candidate, "--out", out)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(before, {p: p.read_bytes() for p in before})

    def test_existing_dangling_output_symlink_is_not_followed(self):
        out, target = self.path / "existing-link", self.path / "absent-target"
        try:
            out.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Symlink creation unavailable: {exc}")
        result = self.cli("compare", self.base, self.candidate, "--out", out)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "E_OUTPUT_EXISTS")
        self.assertTrue(out.is_symlink())
        self.assertFalse(target.exists())

    def test_T24_T26_readonly_and_determinism(self):
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in [self.base, self.candidate]}
        report, _, out1 = self.compare(); _, _, out2 = self.compare()
        for side, p in [("baseline", self.base), ("candidate", self.candidate)]:
            self.assertEqual(before[p], report["inputs"][side]["sha256"])
            self.assertEqual(before[p], hashlib.sha256(p.read_bytes()).hexdigest())
        for name in ["report.json", "report.html"]:
            self.assertEqual((out1 / name).read_bytes(), (out2 / name).read_bytes())

    def test_T25_io(self):
        result = self.cli("validate", self.path / "missing")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stderr)["error"]["code"], "E_IO")
        result = self.cli("validate", self.path)
        self.assertEqual(result.returncode, 1)
        result = self.cli("compare", self.base, self.candidate, "--out", self.path / "missing" / "out")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        from edgeeval.__main__ import main
        out = self.path / "partial"
        original = Path.open
        def fail_second(p, *args, **kwargs):
            if p.name == "report.html": raise PermissionError("induced second-write failure")
            return original(p, *args, **kwargs)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(Path, "open", fail_second), redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(["compare", str(self.base), str(self.candidate), "--out", str(out)])
        self.assertEqual(status, 1)
        self.assertEqual(stdout.getvalue(), "")
        error = json.loads(stderr.getvalue())["error"]
        self.assertEqual(error["code"], "E_IO")
        self.assertIn("partial", error["message"].lower())
        partial = (out / "report.json").read_bytes()
        self.assertEqual(json.loads(partial)["report_schema_version"], 1)
        result = self.cli("compare", self.base, self.candidate, "--out", out)
        self.assertEqual(result.returncode, 2)
        self.assertEqual((out / "report.json").read_bytes(), partial)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(Path, "open", side_effect=PermissionError("induced unreadable input")), redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(["validate", str(self.base)])
        self.assertEqual(status, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "E_IO")

    def test_looping_input_symlink_returns_structured_io_error(self):
        source = self.path / "input-loop.json"
        try:
            source.symlink_to(source)
        except OSError as exc:
            self.skipTest(f"Symlink creation unavailable: {exc}")
        result = self.cli("validate", source)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)
        error = json.loads(result.stderr)["error"]
        self.assertEqual(error["code"], "E_IO")
        self.assertEqual(error["location"], str(source))

    def test_T27_cli_errors(self):
        for args in [[], ["wat"], ["validate"], ["compare", self.base, self.candidate], ["validate", self.base, "--wat"]]:
            result = self.cli(*args)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertEqual(json.loads(result.stderr)["error"]["code"], "E_ARGUMENT")

    def test_T28_example_scope(self):
        for name in ("baseline", "candidate"):
            value = json.loads((ROOT / "examples" / f"{name}.json").read_text())
            self.assertEqual(value["source"]["kind"], "synthetic")
            self.assertEqual(self.cli("validate", ROOT / "examples" / f"{name}.json").returncode, 0)
        self.assertIn("unverified", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_T29_size_count(self):
        raw = self.base.read_bytes()
        at_limit = raw + b" " * (16777216 - len(raw))
        self.write("large.json", at_limit)
        self.assertEqual(self.cli("validate", self.path / "large.json").returncode, 0)
        self.invalid(at_limit + b" ", "E_LIMIT")
        many = run(cases=[case(str(i)) for i in range(10000)])
        self.write("many.json", many)
        self.assertEqual(self.cli("validate", self.path / "many.json").returncode, 0)
        many["cases"].append(case("overflow")); self.invalid(many, "E_LIMIT")

    def test_T30_depth(self):
        for depth in [32, 33, 5000]:
            token = "[" * (depth-3) + "null" + "]" * (depth-3)
            raw = json.dumps(run(cases=[case(expected="DEPTH")])).replace('"DEPTH"', token).encode()
            if depth == 32:
                self.write("depth.json", raw)
                self.assertEqual(self.cli("validate", self.path / "depth.json").returncode, 0)
            else: self.invalid(raw, "E_LIMIT")
        self.compare(run(cases=[case(expected='[ { \\" ] ')]), run("candidate", [case(expected='[ { \\" ] ')]))

    def test_T31_number_profile(self):
        allowed = ["1e18", "-1e18", "1e-18", "0e18", "0." + "0"*17 + "1", "1000000000000000000.000000000000000000",
                   "1e+" + "0"*60 + "0"]
        forbidden = ["1e19", "1e-19", "0e19", "1.0000000000000000000", "1000000000000000000.000000000000000001",
                     "0." + "0"*18 + "1", "1e+" + "0"*61 + "0", "0." + "1"*38]
        for token in allowed + forbidden:
            raw = json.dumps(run(cases=[case(expected="NUM")])).replace('"NUM"', token).encode()
            with self.subTest(token=token):
                if token in allowed:
                    self.write("number.json", raw)
                    self.assertEqual(self.cli("validate", self.path / "number.json").returncode, 0, token)
                else: self.invalid(raw, "E_LIMIT")

    def test_unrepresentable_decimal_exponents_return_structured_limit_errors(self):
        for token in ("1e9999999999999999999", "1e-9999999999999999999"):
            for field in ("expected", "actual", "ttft_ms"):
                value = case(**{"ttft_ms": "NUM"}) if field == "ttft_ms" else case()
                if field != "ttft_ms":
                    value[field] = "NUM"
                raw = json.dumps(run(cases=[value])).replace('"NUM"', token).encode()
                with self.subTest(token=token, field=field):
                    self.invalid(raw, "E_LIMIT")
        raw = json.dumps(run(cases=[case(ttft_ms="NUM")])).replace('"NUM"', '0.1e19').encode()
        self.write("tuple-boundary.json", raw)
        result = self.cli("validate", self.path / "tuple-boundary.json")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_T32_decimal_serialization(self):
        raw = json.dumps(run(cases=[case(ttft_ms="MIN", peak_rss_mib="MAX")])).replace('"MIN"', "1e-18").replace('"MAX"', "1e18").encode()
        c = raw.replace(b'"baseline"', b'"candidate"').replace(b'"example"', b'"__NUMBER_1.23__ \\\" 1e18"')
        report, _, out = self.compare(raw, c)
        self.assertEqual(report["cases"][0]["baseline"]["metrics"]["ttft_ms"], Decimal("1e-18"))
        self.assertEqual(report["cases"][0]["baseline"]["metrics"]["peak_rss_mib"], 10**18)
        self.assertEqual(report["inputs"]["candidate"]["device"]["os"], '__NUMBER_1.23__ " 1e18')
        self.assertNotIn("1e-18", (out / "report.json").read_text())
        token = "999999999999999999.123456789012345678"
        raw = raw.replace(b"1e-18", token.encode())
        report, _, _ = self.compare(raw, raw.replace(b'"baseline"', b'"candidate"'))
        self.assertEqual(report["cases"][0]["baseline"]["metrics"]["ttft_ms"], Decimal(token))

    def test_round_deltas_before_rounding_means(self):
        report, _, _ = self.compare(run(cases=[case(ttft_ms=0.0000001)]),
                                    run("candidate", [case(ttft_ms=0.0000005)]))
        summary = report["metrics"]["ttft_ms"]
        self.assertEqual(summary["baseline_mean"], 0)
        self.assertEqual(summary["candidate_mean"], Decimal("0.000001"))
        self.assertEqual(summary["delta"], 0)

    def test_single_bounded_read_snapshot(self):
        from edgeeval.__main__ import read_run
        from edgeeval.core import MAX_BYTES
        original = Path.open
        reads = []
        class Reader:
            def __init__(self, path, *args, **kwargs):
                self.handle = original(path, *args, **kwargs)
            def __enter__(self): return self
            def __exit__(self, *args): self.handle.close()
            def read(self, size):
                reads.append(size)
                return self.handle.read(size)
        with patch.object(Path, "open", lambda path, *args, **kwargs: Reader(path, *args, **kwargs)):
            _, info = read_run(self.base)
        self.assertEqual(reads, [MAX_BYTES + 1])
        self.assertEqual(info["sha256"], hashlib.sha256(self.base.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
