"""CLI and read-only snapshots; no services or device operations."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

from .core import EdgeEvalError, MAX_BYTES, compare, parse_snapshot
from .gate import evaluate_gate, parse_limit, parse_min_pairs
from .report import build_report, render_html, report_json


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise EdgeEvalError("E_ARGUMENT", message, "arguments")


def read_run(path):
    original_path = path
    try:
        path = Path(path).resolve()
    except (OSError, RuntimeError) as exc:
        raise EdgeEvalError("E_IO", str(exc), original_path) from exc
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except OSError as exc:
        raise EdgeEvalError("E_IO", str(exc), path) from exc
    value = parse_snapshot(raw, path)
    info = dict(path=str(path), sha256=hashlib.sha256(raw).hexdigest(), run_id=value["run_id"])
    info.update({key: value[key] for key in ("suite", "device", "model", "runtime", "source")})
    return value, info


def write_reports(out, json_text, html_text):
    # Preserve the target entry so even a dangling symlink fails exclusive mkdir.
    out = Path(out).absolute()
    try:
        out.mkdir()
    except FileExistsError as exc:
        raise EdgeEvalError("E_OUTPUT_EXISTS", "Output target already exists; choose a new directory", out) from exc
    except OSError as exc:
        raise EdgeEvalError("E_IO", str(exc), out) from exc
    try:
        for name, text in (("report.json", json_text), ("report.html", html_text)):
            with (out / name).open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
    except OSError as exc:
        raise EdgeEvalError("E_IO", f"{exc}; partial new output may exist in {out}; nothing removed; retry in a new directory", out) from exc
    return dict(valid=True, report_json=str(out / "report.json"), report_html=str(out / "report.html"))


def main(argv=None):
    parser = Parser(description="Validate and compare unverified saved evaluation runs offline.")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    check = commands.add_parser("validate", help="Validate a fixed JSON v1 saved run")
    check.add_argument("input")
    comparison = commands.add_parser("compare", help="Compare compatible saved runs into a new directory")
    comparison.add_argument("baseline")
    comparison.add_argument("candidate")
    comparison.add_argument("--out", required=True)
    gate = commands.add_parser("gate", help="Compare saved runs against explicit regression limits")
    gate.add_argument("baseline")
    gate.add_argument("candidate")
    gate.add_argument("--out", required=True)
    gate.add_argument("--max-accuracy-drop-pp", type=lambda token: parse_limit(token, 100))
    gate.add_argument("--max-ttft-increase-ms", type=lambda token: parse_limit(token, 10**18))
    gate.add_argument("--max-rss-increase-mib", type=lambda token: parse_limit(token, 10**18))
    gate.add_argument("--min-paired-cases", type=parse_min_pairs)
    try:
        args = parser.parse_args(argv)
        if args.command == "gate":
            if all(limit is None for limit in (args.max_accuracy_drop_pp, args.max_ttft_increase_ms, args.max_rss_increase_mib)):
                parser.error("gate requires at least one explicit regression limit")
            if args.min_paired_cases is not None and args.max_ttft_increase_ms is None and args.max_rss_increase_mib is None:
                parser.error("--min-paired-cases requires a performance limit")
        if args.command == "validate":
            value, info = read_run(args.input)
            result = dict(valid=True, schema_version=1, run_id=value["run_id"], case_count=len(value["cases"]),
                          path=info["path"], sha256=info["sha256"], source_kind=value["source"]["kind"], verification="unverified")
        else:
            baseline, binfo = read_run(args.baseline)
            candidate, cinfo = read_run(args.candidate)
            report = build_report(dict(baseline=binfo, candidate=cinfo), compare(baseline, candidate))
            if args.command == "gate":
                report["gate"] = evaluate_gate(report, args.max_accuracy_drop_pp, args.max_ttft_increase_ms,
                                               args.max_rss_increase_mib, args.min_paired_cases or 1)
            json_text, html_text = report_json(report) + "\n", render_html(report)
            result = write_reports(args.out, json_text, html_text)
            if args.command == "gate":
                result["gate_status"] = report["gate"]["status"]
        print(json.dumps(result, ensure_ascii=True))
        return {"pass": 0, "regression": 3, "insufficient_data": 4}[result["gate_status"]] if args.command == "gate" else 0
    except EdgeEvalError as exc:
        print(json.dumps(dict(error=dict(code=exc.code, message=exc.message, location=exc.location)), ensure_ascii=True), file=sys.stderr)
        return 1 if exc.code == "E_IO" else 2
    except OSError as exc:
        print(json.dumps(dict(error=dict(code="E_IO", message=str(exc), location="filesystem"))), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
