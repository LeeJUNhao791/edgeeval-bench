"""Runnable offline demo comparing Q8_0 vs Q4_K_M (FAIL) and Q4_K_M+GBNF (PASS)."""

from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]


def run_step(title: str, args: list[str]) -> int:
    print(f"=== {title} ===")
    print("$ python -m edgeeval " + " ".join(args))
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "edgeeval", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.stdout:
        print(proc.stdout.rstrip())
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)
    print(f"Exit code: {proc.returncode}\n")
    return proc.returncode


def main() -> int:
    rc_fail = run_step(
        "1) Q8_0 baseline vs Q4_K_M unguided (expected FAIL, exit 1)",
        [
            "tool-drift",
            "--schema", "examples/tool_drift/mobile_tools.json",
            "--baseline", "examples/tool_drift/q8_traces.jsonl",
            "--candidate", "examples/tool_drift/q4km_traces.jsonl",
            "--min-pass-rate", "0.90",
            "--max-drift", "0.05",
        ],
    )
    rc_pass = run_step(
        "2) Q8_0 baseline vs Q4_K_M + GBNF grammar (expected PASS, exit 0)",
        [
            "tool-drift",
            "--schema", "examples/tool_drift/mobile_tools.json",
            "--baseline", "examples/tool_drift/q8_traces.jsonl",
            "--candidate", "examples/tool_drift/q4km_gbnf_traces.jsonl",
            "--min-pass-rate", "0.90",
            "--max-drift", "0.05",
        ],
    )
    if rc_fail != 1 or rc_pass != 0:
        print(f"Unexpected demo exit codes: fail={rc_fail}, pass={rc_pass}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
