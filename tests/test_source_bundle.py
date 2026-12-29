"""Source delivery boundaries, using real temporary Git commits."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    ".github/ISSUE_TEMPLATE/bug_report.md", ".github/pull_request_template.md",
    ".github/workflows/release-download-preview3.yml", ".github/workflows/test.yml", ".gitignore",
    "CHANGELOG.md", "CODE_OF_CONDUCT.md", "CONTRIBUTING.md", "LICENSE", "README.md", "README.zh-CN.md", "SECURITY.md",
    "docs/assets/edgeeval-bench-demo.gif", "docs/assets/edgeeval-demo.svg",
    "docs/assets/loop-drift-demo-transcript.txt", "docs/assets/loop-drift-demo.gif",
    "docs/assets/think-budget-demo-transcript.txt", "docs/assets/think-budget-demo.gif",
    "docs/assets/tool-drift-demo-transcript.txt", "docs/assets/tool-drift-demo.gif",
    "docs/design/acceptance.json", "docs/design/offline-mvp.md", "docs/source-preview.md",
    "edgeeval/__init__.py", "edgeeval/__main__.py", "edgeeval/adb_sampler.py", "edgeeval/core.py",
    "edgeeval/gate.py", "edgeeval/loop_drift.py", "edgeeval/probe.py", "edgeeval/report.py",
    "edgeeval/think_budget.py", "edgeeval/tool_drift.py",
    "examples/baseline.json", "examples/candidate.json", "examples/mock_probe_fixture.json", "examples/tool_call_suite.json",
    "examples/loop_drift/q4km_thrashing_loops.jsonl", "examples/loop_drift/q4km_tuned_loops.jsonl",
    "examples/loop_drift/q8_clean_loops.jsonl", "examples/loop_drift/run_demo.py",
    "examples/think_budget/q4_degenerated.jsonl", "examples/think_budget/q4_tuned.jsonl",
    "examples/think_budget/q8_baseline.jsonl", "examples/think_budget/run_demo.py",
    "examples/tool_drift/mobile_tools.json", "examples/tool_drift/q4km_gbnf_traces.jsonl",
    "examples/tool_drift/q4km_traces.jsonl", "examples/tool_drift/q8_traces.jsonl", "examples/tool_drift/run_demo.py",
    "scripts/build_source.py", "scripts/check_source_bundle.py",
    "tests/test_device_probe.py", "tests/test_edgeeval.py", "tests/test_gate.py", "tests/test_loop_drift.py",
    "tests/test_source_bundle.py", "tests/test_sustained_probe.py", "tests/test_think_budget.py", "tests/test_tool_drift.py",
)


class SourceBundle(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.repo = self.path / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        for name in FILES:
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((name + "\n").encode())
        self.git("add", "-f", ".")
        self.commit = self.save()

    def git(self, *args, input=None):
        result = subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=self.repo,
                                input=input, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout.decode().strip()

    def save(self):
        self.git("-c", "user.name=Source test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "source fixture")
        return self.git("rev-parse", "HEAD")

    def build(self, name="bundle", ref=None):
        out = self.path / name
        result = subprocess.run([sys.executable, str(ROOT / "scripts/build_source.py"),
                                 "--ref", ref or self.commit, "--output-dir", str(out)],
                                cwd=self.repo, capture_output=True, text=True)
        return result, out

    def check(self, bundle, out):
        return subprocess.run([sys.executable, str(ROOT / "scripts/check_source_bundle.py"),
                               "--bundle-dir", str(bundle), "--output-dir", str(out)],
                              capture_output=True, text=True)

    def test_exact_commit_only_and_deterministic_metadata(self):
        (self.repo / "README.md").write_text("UNCOMMITTED PRIVATE DATA")
        (self.repo / "private.json").write_text("UNTRACKED PRIVATE DATA")
        (self.repo / "historical-private.txt").write_text("EXTRA TRACKED PRIVATE DATA")
        self.git("add", "historical-private.txt")
        newer = self.save()
        first, out = self.build(ref=newer)
        self.assertEqual(first.returncode, 0, first.stderr)
        second, other = self.build("second", ref=newer)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         ["SHA256SUMS", "edgeeval-bench-source.zip", "manifest.json"])
        for path in out.iterdir():
            self.assertEqual(path.read_bytes(), (other / path.name).read_bytes())
        with zipfile.ZipFile(out / "edgeeval-bench-source.zip") as archive:
            self.assertEqual(archive.namelist(), sorted("edgeeval-bench/" + n for n in FILES))
            self.assertEqual(archive.read("edgeeval-bench/README.md"), b"README.md\n")
            for entry in archive.infolist():
                self.assertEqual(entry.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertEqual(entry.external_attr >> 16, 0o100644)
                self.assertEqual(entry.compress_type, zipfile.ZIP_STORED)
                self.assertEqual(entry.extra, b"")
        manifest = json.loads((out / "manifest.json").read_text())
        self.assertEqual(manifest["commit"], newer)
        self.assertEqual(manifest["tree"], self.git("rev-parse", newer + "^{tree}"))
        self.assertNotIn(str(self.path), (out / "manifest.json").read_text())
        self.assertEqual({f["path"] for f in manifest["files"]}, set(FILES))
        for item in manifest["files"]:
            data = self.git("show", newer + ":" + item["path"]).encode() + b"\n"
            self.assertEqual(item["sha256"], hashlib.sha256(data).hexdigest())

    def test_ref_must_be_full_commit(self):
        for ref in ("HEAD", self.commit[:12], self.git("rev-parse", "HEAD:README.md")):
            result, out = self.build(ref=ref)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("commit", result.stderr)
            self.assertFalse(out.exists())

    def test_existing_output_is_preserved(self):
        for name, directory in (("directory", True), ("file", False)):
            out = self.path / name
            out.mkdir() if directory else out.write_text("keep")
            result, _ = self.build(name)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("already exists", result.stderr)
            if directory:
                self.assertEqual(list(out.iterdir()), [])
            else:
                self.assertEqual(out.read_text(), "keep")

    def test_dangling_output_symlink_is_preserved(self):
        link = self.path / "bundle"
        try:
            link.symlink_to(self.path / "missing", target_is_directory=True)
        except OSError:
            self.skipTest("OS does not permit symlink creation")
        result, _ = self.build()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists", result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertFalse((self.path / "missing").exists())

    def test_output_requires_existing_parent_and_must_be_outside_repo(self):
        for name in ("missing/bundle", "repo/bundle", "repo/.git/bundle"):
            result, out = self.build(name)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("output", result.stderr.lower())
            self.assertFalse(out.exists())

    def test_missing_allowlisted_source_is_rejected(self):
        self.git("rm", "README.md")
        result, out = self.build(ref=self.save())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing source", result.stderr)
        self.assertFalse(out.exists())

    def test_tracked_dangling_symlink_is_rejected_without_reading_target(self):
        blob = self.git("hash-object", "-w", "--stdin", input=b"../../private-missing")
        self.git("update-index", "--cacheinfo", "120000," + blob + ",README.md")
        result, out = self.build(ref=self.save())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nonregular source", result.stderr)
        self.assertFalse(out.exists())

    def test_independent_unpack_checks_bytes_and_refuses_overwrite(self):
        result, bundle = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        out = self.path / "unpacked"
        result = self.check(bundle, out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((out / "edgeeval-bench/README.md").read_bytes(), b"README.md\n")
        result = self.check(bundle, out)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((out / "edgeeval-bench/README.md").read_bytes(), b"README.md\n")
        with (bundle / "edgeeval-bench-source.zip").open("ab") as handle:
            handle.write(b"tampered")
        result = self.check(bundle, self.path / "tampered")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.path / "tampered").exists())

    def test_checker_rejects_added_private_source_even_with_matching_checksums(self):
        result, bundle = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        archive_path = bundle / "edgeeval-bench-source.zip"
        data = b"private history must not ship"
        with zipfile.ZipFile(archive_path) as archive:
            contents = {name: archive.read(name) for name in archive.namelist()}
        contents["edgeeval-bench/private-history.txt"] = data
        with zipfile.ZipFile(archive_path, "w") as archive:
            for name in sorted(contents):
                entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                archive.writestr(entry, contents[name])
        manifest_path = bundle / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["archive_sha256"] = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        manifest["files"].append(dict(path="private-history.txt", size=len(data),
                                      sha256=hashlib.sha256(data).hexdigest(), git_blob="0" * 40))
        manifest["files"].sort(key=lambda item: item["path"])
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        (bundle / "SHA256SUMS").write_text(
            "".join(hashlib.sha256((bundle / name).read_bytes()).hexdigest() + "  " + name + "\n"
                    for name in ("edgeeval-bench-source.zip", "manifest.json")), encoding="ascii")
        out = self.path / "private-unpacked"
        result = self.check(bundle, out)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("public allowlist", result.stderr)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
