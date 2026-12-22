"""CLI and read-only snapshots; with opt-in single-stream device-probe."""
import argparse
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import uuid

from .core import EdgeEvalError, MAX_BYTES, compare, parse_snapshot
from .gate import evaluate_gate, parse_limit, parse_min_pairs
from .probe import run_device_probe
from .report import build_report, render_html, report_json
from .tool_drift import (
    VALID_FORMATS,
    format_report as format_tool_drift,
    parse_rate_arg,
    redact_path,
    redact_text,
    run_tool_drift,
)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise EdgeEvalError("E_ARGUMENT", message, "arguments")


def _parse_timeout_seconds(token, option="timeout-seconds"):
    if re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", token, re.ASCII) is None:
        raise EdgeEvalError("E_ARGUMENT", f"--{option} must be a finite positive number", option.replace("-", "_"))
    value = float(token)
    if not math.isfinite(value) or not 0 < value <= 3600:
        raise EdgeEvalError("E_ARGUMENT", f"--{option} must be in (0, 3600]", option.replace("-", "_"))
    return value


def _parse_sample_interval_ms(token):
    if len(token) > 6 or re.fullmatch(r"[0-9]+", token, re.ASCII) is None:
        raise EdgeEvalError("E_ARGUMENT", "--sample-interval-ms must be an integer from 10 to 60000", "sample_interval_ms")
    value = int(token)
    if not 10 <= value <= 60_000:
        raise EdgeEvalError("E_ARGUMENT", "--sample-interval-ms must be an integer from 10 to 60000", "sample_interval_ms")
    return value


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


def _write_output_files(out, files):
    # Preserve the target entry so even a dangling symlink fails exclusive mkdir.
    out = Path(out).absolute()
    try:
        out.mkdir()
    except FileExistsError as exc:
        raise EdgeEvalError("E_OUTPUT_EXISTS", "Output target already exists; choose a new directory", out) from exc
    except OSError as exc:
        raise EdgeEvalError("E_IO", str(exc), out) from exc
    try:
        for name, text in files:
            with (out / name).open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
    except OSError as exc:
        raise EdgeEvalError("E_IO", f"{exc}; partial new output may exist in {out}; nothing removed; retry in a new directory", out) from exc
    return out


def write_reports(out, json_text, html_text):
    out = _write_output_files(out, (("report.json", json_text), ("report.html", html_text)))
    return dict(valid=True, report_json=str(out / "report.json"), report_html=str(out / "report.html"))


def _preflight_new_dir(out):
    out_path = Path(out).absolute()
    if os.path.lexists(out_path):
        raise EdgeEvalError("E_OUTPUT_EXISTS", "Output target already exists; choose a new directory", out_path)
    if not out_path.parent.is_dir():
        raise EdgeEvalError("E_IO", f"Output parent directory does not exist: {out_path.parent}", out_path)
    return out_path


def main(argv=None):
    parser = Parser(description="Validate, compare, probe, and audit tool-calling drift.")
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
    probe = commands.add_parser("device-probe", help="Run single-stream (concurrency=1) HTTP/ADB probe into a new directory")
    probe_src = probe.add_mutually_exclusive_group(required=True)
    probe_src.add_argument("--endpoint", help="Loopback OpenAI-compatible HTTP(S) endpoint URL")
    probe_src.add_argument("--mock-fixture", help="Deterministic synthetic mock-device JSON fixture")
    probe.add_argument("--suite", required=True, help="Probe suite JSON file")
    probe.add_argument("--out", required=True, help="New output directory")
    probe.add_argument("--adb", help="ADB device serial (optional)")
    probe.add_argument("--package", help="Android package name for meminfo/LMK sampling")
    probe.add_argument("--model", help="Model identifier label")
    probe.add_argument("--quant", help="Quantization label")
    probe.add_argument("--device", help="Device label")
    probe.add_argument("--run-id", help="Optional explicit ASCII run_id")
    probe.add_argument("--session-id", help="Shared ASCII session ID (defaults to DROID_CHAOS_SESSION_ID or a generated ID)")
    probe.add_argument("--duration-seconds", type=lambda value: _parse_timeout_seconds(value, "duration-seconds"), help="Repeat the fixed suite for this monotonic duration; first/last windows are min(30s, duration/2)")
    probe.add_argument("--timeout-seconds", type=_parse_timeout_seconds, default=30.0)
    probe.add_argument("--sample-interval-ms", type=_parse_sample_interval_ms, default=250)
    td = commands.add_parser(
        "tool-drift",
        help="Offline deterministic gate for tool-calling JSON Schema compliance and cross-quant/context drift",
    )
    td.add_argument("--schema", required=True, help="Tool definitions JSON file")
    td.add_argument("--baseline", help="Optional baseline JSONL trace file (e.g. Q8_0) for drift comparison")
    td.add_argument("--candidate", required=True, help="Candidate JSONL trace file (e.g. Q4_K_M)")
    td.add_argument(
        "--min-pass-rate",
        type=lambda token: parse_rate_arg(token, "min-pass-rate"),
        default=Decimal("0.90"),
        help="Minimum candidate schema pass rate in [0, 1] (default: 0.90)",
    )
    td.add_argument(
        "--max-drift",
        type=lambda token: parse_rate_arg(token, "max-drift"),
        default=Decimal("0.05"),
        help="Maximum allowed baseline-minus-candidate pass-rate drop in [0, 1] (default: 0.05)",
    )
    td.add_argument(
        "--format",
        choices=VALID_FORMATS,
        default="text",
        help="Stdout report format: text, json, markdown, or html (default: text)",
    )
    td.add_argument("--out", help="Optional new output directory for static JSON/HTML/Markdown/Text reports")

    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    is_tool_drift = bool(raw_argv and raw_argv[0] == "tool-drift")
    failure_session = os.environ.get("DROID_CHAOS_SESSION_ID")
    try:
        args = parser.parse_args(argv)
        is_tool_drift = args.command == "tool-drift"
        if args.command == "device-probe":
            if args.session_id is None:
                args.session_id = failure_session if failure_session is not None else f"session-{uuid.uuid4().hex}"
            failure_session = failure_session if failure_session is not None else args.session_id
        if args.command == "gate":
            if all(limit is None for limit in (args.max_accuracy_drop_pp, args.max_ttft_increase_ms, args.max_rss_increase_mib)):
                parser.error("gate requires at least one explicit regression limit")
            if args.min_paired_cases is not None and args.max_ttft_increase_ms is None and args.max_rss_increase_mib is None:
                parser.error("--min-paired-cases requires a performance limit")
        if args.command == "tool-drift":
            if args.out is not None:
                _preflight_new_dir(args.out)
            td_report = run_tool_drift(
                schema_path=args.schema,
                candidate_path=args.candidate,
                baseline_path=args.baseline,
                min_pass_rate=args.min_pass_rate,
                max_drift=args.max_drift,
            )
            if args.out is not None:
                out_dir = _write_output_files(
                    args.out,
                    (
                        ("tool-drift-report.json", format_tool_drift(td_report, "json")),
                        ("tool-drift-report.html", format_tool_drift(td_report, "html")),
                        ("tool-drift-report.md", format_tool_drift(td_report, "markdown")),
                        ("tool-drift-report.txt", format_tool_drift(td_report, "text")),
                    ),
                )
            else:
                out_dir = None
            rendered = format_tool_drift(td_report, args.format)
            if out_dir is not None and args.format == "text":
                rendered += f"Artifacts: {redact_path(out_dir)}/tool-drift-report.{{json,html,md,txt}}\n"
            sys.stdout.write(rendered)
            return td_report["exit_code"]
        if args.command == "validate":
            value, info = read_run(args.input)
            result = dict(valid=True, schema_version=1, run_id=value["run_id"], case_count=len(value["cases"]),
                          path=info["path"], sha256=info["sha256"], source_kind=value["source"]["kind"], verification="unverified")
        elif args.command == "device-probe":
            _preflight_new_dir(args.out)
            probe_out = run_device_probe(
                suite_path=args.suite,
                endpoint=args.endpoint,
                mock_fixture_path=args.mock_fixture,
                adb_serial=args.adb,
                package=args.package,
                model_id=args.model,
                quant_label=args.quant,
                device_label=args.device,
                run_id=args.run_id,
                timeout_seconds=args.timeout_seconds,
                sample_interval_ms=args.sample_interval_ms,
                duration_seconds=args.duration_seconds,
                session_id=args.session_id,
            )
            files = [
                ("snapshot.json", probe_out["snapshot_text"]),
                ("probe-report.json", probe_out["probe_report_text"]),
                ("probe-report.html", probe_out["probe_html_text"]),
            ]
            if args.duration_seconds is not None:
                files.extend((("device-reality-card.json", probe_out["device_reality_card_text"]),
                              ("device-reality-card.html", probe_out["device_reality_html_text"])))
            out_dir = _write_output_files(
                args.out,
                files,
            )
            prov_src = probe_out["probe_report"]["provenance"]["source"]
            result = dict(
                valid=True,
                run_id=probe_out["snapshot"]["run_id"],
                snapshot_json=str(out_dir / "snapshot.json"),
                probe_report_json=str(out_dir / "probe-report.json"),
                probe_report_html=str(out_dir / "probe-report.html"),
                source_kind=prov_src["kind"],
                timing_source=prov_src["timing_source"],
                lmk_detected=probe_out["probe_report"]["summary"]["lmk_detected"],
                session_id=probe_out["probe_report"]["run_metadata"]["session_id"],
            )
            if args.duration_seconds is not None:
                result.update(device_reality_card_json=str(out_dir / "device-reality-card.json"),
                              device_reality_card_html=str(out_dir / "device-reality-card.html"),
                              measurement_status=probe_out["device_reality_card"]["measurement_status"])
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
        msg = redact_text(exc.message) if is_tool_drift else exc.message
        loc = redact_path(exc.location) if is_tool_drift else exc.location
        error = dict(error=dict(code=exc.code, message=msg, location=loc))
        if failure_session is not None and not is_tool_drift:
            error["session_id"] = failure_session
        print(json.dumps(error, ensure_ascii=True), file=sys.stderr)
        if is_tool_drift:
            return 2
        return 1 if exc.code == "E_IO" else 2
    except OSError as exc:
        msg = redact_text(str(exc)) if is_tool_drift else str(exc)
        print(json.dumps(dict(error=dict(code="E_IO", message=msg, location="filesystem"))), file=sys.stderr)
        return 2 if is_tool_drift else 1


if __name__ == "__main__":
    sys.exit(main())
