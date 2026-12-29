"""Build a local, reproducible source preview from an exact Git commit."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile

SOURCE_PATHS = (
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
ARCHIVE = "edgeeval-bench-source.zip"


def git(*args):
    return subprocess.run(["git", "--no-replace-objects", *args], check=True, capture_output=True).stdout


def build_source(ref, output):
    if not re.fullmatch(r"[0-9a-f]{40}", ref):
        raise ValueError("ref must be a full 40-character lowercase commit SHA")
    if git("cat-file", "-t", ref).strip() != b"commit":
        raise ValueError("ref must identify a commit")
    repo = Path(os.fsdecode(git("rev-parse", "--show-toplevel").strip())).resolve()
    output = Path(output).absolute()
    if os.path.lexists(output):
        raise ValueError("output already exists; choose a new directory")
    if not output.parent.is_dir():
        raise ValueError("output parent must already exist")
    if output.resolve().is_relative_to(repo):
        raise ValueError("output must be outside the source checkout")
    entries = {}
    for entry in git("ls-tree", "-rz", "--full-tree", ref).split(b"\0"):
        if entry:
            metadata, path = entry.split(b"\t", 1)
            entries[path] = metadata.decode("ascii").split()
    sources = []
    for path in sorted(SOURCE_PATHS):
        if path.encode("utf-8") not in entries:
            raise ValueError("missing source: " + path)
        mode, kind, blob = entries[path.encode("utf-8")]
        if mode not in ("100644", "100755") or kind != "blob":
            raise ValueError("nonregular source: " + path)
        data = git("cat-file", "blob", blob)
        sources.append((path, blob, data))
    tree = git("rev-parse", ref + "^{tree}").decode("ascii").strip()
    output.mkdir()
    with zipfile.ZipFile(output / ARCHIVE, "x", compression=zipfile.ZIP_STORED) as archive:
        for path, _, data in sources:
            entry = zipfile.ZipInfo("edgeeval-bench/" + path, (1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data)
    archive_hash = hashlib.sha256((output / ARCHIVE).read_bytes()).hexdigest()
    manifest = dict(schema_version=1, root="edgeeval-bench", commit=ref, tree=tree,
                    archive=ARCHIVE, archive_sha256=archive_hash,
                    files=[dict(path=path, git_blob=blob, size=len(data),
                                sha256=hashlib.sha256(data).hexdigest())
                           for path, blob, data in sources])
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with (output / "manifest.json").open("xb") as handle:
        handle.write(manifest_bytes)
    checksums = (f"{archive_hash}  {ARCHIVE}\n"
                 f"{hashlib.sha256(manifest_bytes).hexdigest()}  manifest.json\n")
    with (output / "SHA256SUMS").open("xb") as handle:
        handle.write(checksums.encode("ascii"))
    return dict(commit=ref, archive=ARCHIVE, sha256=archive_hash)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", required=True, help="exact 40-character commit SHA")
    parser.add_argument("--output-dir", required=True, help="new directory outside checkout")
    args = parser.parse_args()
    try:
        print(json.dumps(build_source(args.ref, args.output_dir), sort_keys=True))
        return 0
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print("Source build failed: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
