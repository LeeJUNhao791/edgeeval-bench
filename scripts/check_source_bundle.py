"""Independently check source-preview hashes and unpack into a new directory."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sys
import zipfile

PUBLIC_FILES = {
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
}


def check_source_bundle(bundle, output):
    bundle, output = Path(bundle).resolve(), Path(output).absolute()
    if os.path.lexists(output):
        raise ValueError("output already exists; choose a new directory")
    if not output.parent.is_dir():
        raise ValueError("output parent must already exist")
    if bundle.is_relative_to(output.resolve()) or output.resolve().is_relative_to(bundle):
        raise ValueError("output and bundle directories must not overlap")
    sums = (bundle / "SHA256SUMS").read_text(encoding="ascii").splitlines()
    if len(sums) != 2:
        raise ValueError("expected two SHA256SUMS entries")
    for line, name in zip(sums, ("edgeeval-bench-source.zip", "manifest.json")):
        digest, listed = line.split("  ", 1)
        if listed != name or hashlib.sha256((bundle / name).read_bytes()).hexdigest() != digest:
            raise ValueError("SHA256SUMS mismatch: " + name)
    manifest = json.loads((bundle / "manifest.json").read_bytes())
    if (manifest["schema_version"] != 1 or manifest["root"] != "edgeeval-bench"
            or manifest["archive"] != "edgeeval-bench-source.zip"):
        raise ValueError("unexpected source-preview format")
    archive_path = bundle / manifest["archive"]
    if hashlib.sha256(archive_path.read_bytes()).hexdigest() != manifest["archive_sha256"]:
        raise ValueError("manifest archive hash mismatch")
    names = ["edgeeval-bench/" + item["path"] for item in manifest["files"]]
    if names != sorted("edgeeval-bench/" + path for path in PUBLIC_FILES):
        raise ValueError("source paths differ from public allowlist")
    with zipfile.ZipFile(archive_path) as archive:
        if archive.namelist() != names:
            raise ValueError("ZIP entries differ from manifest")
        for entry, item in zip(archive.infolist(), manifest["files"]):
            path = PurePosixPath(entry.filename)
            if (path.is_absolute() or ".." in path.parts or "\\" in entry.filename
                    or ":" in entry.filename or entry.filename != path.as_posix()
                    or entry.external_attr >> 16 != 0o100644
                    or entry.date_time != (1980, 1, 1, 0, 0, 0)
                    or entry.compress_type != zipfile.ZIP_STORED or entry.extra):
                raise ValueError("unsafe or unexpected ZIP metadata")
            data = archive.read(entry)
            if len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
                raise ValueError("source content mismatch: " + item["path"])
        output.mkdir()
        archive.extractall(output)
    return dict(commit=manifest["commit"], root="edgeeval-bench", files=len(names))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(check_source_bundle(args.bundle_dir, args.output_dir), sort_keys=True))
        return 0
    except (ValueError, KeyError, OSError, zipfile.BadZipFile) as exc:
        print("Source check failed: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
