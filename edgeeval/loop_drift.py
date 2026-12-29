"""Offline deterministic multi-turn agent loop thrashing, late-turn collapse & efficiency gate (`loop-drift`)."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from fractions import Fraction
import hashlib
import html
import os
from pathlib import Path
import re
from typing import Any

from . import __version__
from .core import (
    MAX_BYTES,
    EdgeEvalError,
    parse_strict_json,
    reject,
    rounded,
)
from .report import report_json
from .think_budget import (
    _check_relative_symlink_components,
    _read_trace_file_bytes,
    estimate_tokens,
    parse_nonneg_decimal_arg,
    parse_nonneg_int_arg,
    preflight_think_budget_out,
)
from .tool_drift import (
    VALID_FORMATS,
    load_tool_schema,
    parse_rate_arg,
    redact_path,
    redact_text,
    validate_against_schema,
)

LOOP_DRIFT_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "script-src 'none'; base-uri 'none'; form-action 'none'"
)

EARLY_TURN_MAX = 3
MAX_TRAJECTORIES = 10_000
MAX_TURNS_PER_TRAJECTORY = 500
MAX_TOTAL_TURNS = 50_000
PERIODIC_LOOKBACK = 6

DEFAULT_MAX_THRASH_RATE = Decimal("0.15")
DEFAULT_MAX_CONSECUTIVE_NOOPS = 2
DEFAULT_MAX_THRASH_RATE_INCREASE = Decimal("0.10")
DEFAULT_MAX_LATE_DROP_PP = Decimal("10")
DEFAULT_MAX_LATE_DROP_INCREASE_PP = Decimal("10")
DEFAULT_MAX_ERROR_BLIND_RETRIES = 0
DEFAULT_MAX_HOUSEKEEPING_RATIO = Decimal("0.25")
DEFAULT_MAX_HOUSEKEEPING_RATIO_INCREASE = Decimal("0.15")

RULE_CODES = ("LD101", "LD201", "LD301", "LD401")

RULE_DESCRIPTIONS = {
    "LD101": "No-op thrashing and repeated identical tool calls without workspace progress",
    "LD201": "Late-turn (turn >= 4) tool-call JSON/schema contract collapse",
    "LD301": "Error-blind retry repeating failing tool, hallucinated flag, or missing path",
    "LD401": "Token-to-progress efficiency regression or housekeeping token bloat",
}

LOOP_DRIFT_LIMITATIONS = [
    "Offline multi-turn trajectory audit only; all input traces, hashes, progress flags, and token counts are unverified.",
    "Token counts are labeled 'exact' only when derived directly from per-turn tokens/usage fields; otherwise a deterministic char/word heuristic ('estimated') is used.",
    "Detects structural no-op loops, early-vs-late schema collapse, error-blind retries, and housekeeping token waste; does not execute tools, run models, or certify task correctness.",
]

_HOUSEKEEPING_TOOLS = frozenset({
    "ls",
    "dir",
    "list_dir",
    "list_directory",
    "list_files",
    "read_dir",
    "tree",
    "pwd",
    "stat",
    "git_status",
    "status",
    "find_files",
    "glob",
})

_FLAG_ERROR_RE = re.compile(
    r"(?:unknown|unrecognized|invalid|unexpected|unsupported)\s+(?:flag|option|argument|switch)"
    r"|no\s+such\s+(?:option|flag)"
    r"|illegal\s+option",
    re.IGNORECASE,
)
_PATH_ERROR_RE = re.compile(
    r"(?:file|path|directory)\s+not\s+found"
    r"|no\s+such\s+file\s+or\s+directory"
    r"|cannot\s+(?:stat|open|access)"
    r"|does\s+not\s+exist"
    r"|\benoent\b",
    re.IGNORECASE,
)
_PERM_ERROR_RE = re.compile(
    r"permission\s+denied|access\s+(?:is\s+)?denied|operation\s+not\s+permitted|\beacces\b|\beperm\b",
    re.IGNORECASE,
)
_CMD_ERROR_RE = re.compile(
    r"command\s+not\s+found|not\s+recognized\s+as\s+an\s+internal\s+or\s+external\s+command",
    re.IGNORECASE,
)
_GENERIC_ERROR_RE = re.compile(
    r"traceback\s+\(most\s+recent\s+call\s+last\)|(?:^|\s)error:\s",
    re.IGNORECASE,
)

_CLI_FLAG_RE = re.compile(r"(?:^|[\s\"'=])(--[A-Za-z0-9][A-Za-z0-9_-]*|-[A-Za-z])\b")
_TAG_NAMES = ("tool_call", "function_call", "tool_use")
_FENCE_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_UNCLOSED_JSON_FENCE_RE = re.compile(r"```json\b", re.IGNORECASE)
_TOOL_JSON_KEYS = frozenset({"name", "function", "tool", "tool_name", "arguments", "parameters"})
_PATH_ARG_KEYS = frozenset({"path", "file", "filepath", "file_path", "target", "target_path", "dir", "directory", "cwd"})


def preflight_loop_drift_out(out: str | Path) -> Path:
    """Verify `--out` is a new non-symlink path whose parent exists and is not a symlink."""
    return preflight_think_budget_out(out)


def parse_pos_int_arg(token: str, option: str, maximum: int = MAX_TOTAL_TURNS) -> int:
    """Parse a bounded positive integer CLI argument (>= 1)."""
    if len(token) > 10 or re.fullmatch(r"[0-9]+", token, re.ASCII) is None:
        reject("E_ARGUMENT", f"--{option} must be an integer from 1 to {maximum}", option.replace("-", "_"))
    value = int(token)
    if not 1 <= value <= maximum:
        reject("E_ARGUMENT", f"--{option} must be an integer from 1 to {maximum}", option.replace("-", "_"))
    return value


def _snippet(text: str, limit: int = 120) -> str:
    clean = " ".join(redact_text(text).split())
    return clean if len(clean) <= limit else clean[: limit - 3] + "..."


def _validate_optional_str(value: Any, loc: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        reject("E_SCHEMA", "Expected string or null", loc)
    return value


def _validate_optional_int(value: Any, loc: str, *, allow_negative: bool = False, maximum: int = 10_000_000) -> int | None:
    if value is None:
        return None
    if type(value) is not int:
        reject("E_SCHEMA", "Expected integer or null", loc)
    if not allow_negative and value < 0:
        reject("E_SCHEMA", f"Expected nonnegative integer <= {maximum} or null", loc)
    if abs(value) > maximum:
        reject("E_SCHEMA", f"Integer magnitude exceeds {maximum}", loc)
    return value


def _validate_optional_bool(value: Any, loc: str) -> bool | None:
    if value is None:
        return None
    if type(value) is not bool:
        reject("E_SCHEMA", "Expected boolean or null", loc)
    return value


def _validate_optional_number(value: Any, loc: str) -> Fraction | None:
    if value is None:
        return None
    if type(value) is bool or type(value) not in (int, Decimal):
        reject("E_SCHEMA", "Expected finite number or null", loc)
    return Fraction(value)


def _parse_turn_tokens(turn_obj: dict[str, Any], loc: str) -> tuple[int | None, str]:
    """Extract exact per-turn token count if provided; return (tokens_or_none, source_tag)."""
    direct = turn_obj.get("tokens")
    if direct is None:
        direct = turn_obj.get("turn_tokens")
    if direct is not None:
        tok = _validate_optional_int(direct, f"{loc}.tokens")
        return tok, "exact"

    usage = turn_obj.get("usage")
    if usage is None:
        return None, "estimated"
    if not isinstance(usage, dict):
        reject("E_SCHEMA", "usage must be an object or null", f"{loc}.usage")
    comp = _validate_optional_int(usage.get("completion_tokens"), f"{loc}.usage.completion_tokens")
    tot = _validate_optional_int(usage.get("total_tokens"), f"{loc}.usage.total_tokens")
    prompt = _validate_optional_int(usage.get("prompt_tokens"), f"{loc}.usage.prompt_tokens")
    if comp is not None:
        return comp, "exact"
    if tot is not None:
        return tot, "exact"
    if prompt is not None:
        return prompt, "exact"
    return None, "estimated"


def _parse_raw_records_from_text(text: str, display: str) -> list[tuple[int, dict[str, Any]]]:
    """Parse either JSON (array / wrapper object / single trajectory) or JSONL records."""
    stripped = text.strip()
    if not stripped:
        reject("E_SCHEMA", "Trace file must contain at least one trajectory record", display)

    lines = [(ln, raw_line.strip()) for ln, raw_line in enumerate(text.splitlines(), start=1) if raw_line.strip()]
    is_jsonl_candidate = len(lines) > 1 and lines[0][1].startswith("{") and lines[0][1].endswith("}")

    if not is_jsonl_candidate:
        try:
            doc = parse_strict_json(stripped.encode("utf-8"), display)
        except EdgeEvalError:
            if len(lines) == 1:
                raise
            is_jsonl_candidate = True
        else:
            if isinstance(doc, list):
                if not doc:
                    reject("E_SCHEMA", "Trajectory array must not be empty", display)
                out: list[tuple[int, dict[str, Any]]] = []
                for idx, item in enumerate(doc):
                    if not isinstance(item, dict):
                        reject("E_SCHEMA", "Each trajectory entry must be a JSON object", f"{display}[{idx}]")
                    out.append((idx + 1, item))
                return out
            if isinstance(doc, dict):
                for key in ("trajectories", "cases", "sessions"):
                    if key in doc:
                        arr = doc[key]
                        if not isinstance(arr, list) or not arr:
                            reject("E_SCHEMA", f"'{key}' must be a non-empty array of trajectory objects", f"{display}.{key}")
                        out = []
                        for idx, item in enumerate(arr):
                            if not isinstance(item, dict):
                                reject("E_SCHEMA", "Each trajectory entry must be a JSON object", f"{display}.{key}[{idx}]")
                            out.append((idx + 1, item))
                        return out
                if "turns" in doc:
                    return [(1, doc)]
                reject(
                    "E_SCHEMA",
                    "JSON trace object must contain 'turns' or a 'trajectories'/'cases'/'sessions' array",
                    display,
                )
            reject("E_SCHEMA", "Trace file must be JSONL or a JSON array/object of trajectories", display)

    records: list[tuple[int, dict[str, Any]]] = []
    for line_no, content in lines:
        if len(records) >= MAX_TRAJECTORIES:
            reject("E_LIMIT", f"Trajectory count exceeds {MAX_TRAJECTORIES}", f"{display}:{line_no}")
        loc = f"{display}:{line_no}"
        obj = parse_strict_json(content.encode("utf-8"), loc)
        if not isinstance(obj, dict):
            reject("E_SCHEMA", "Each JSONL trajectory line must be a JSON object", loc)
        records.append((line_no, obj))
    return records


def load_loop_traces(path: str | Path, label: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load and validate multi-turn agent loop traces from JSONL or JSON."""
    raw, display, digest = _read_trace_file_bytes(path, label)
    if raw.startswith(b"\xef\xbb\xbf"):
        reject("E_JSON", "UTF-8 BOM is not permitted", display)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        reject("E_JSON", str(exc), display)

    raw_records = _parse_raw_records_from_text(text, display)
    if len(raw_records) > MAX_TRAJECTORIES:
        reject("E_LIMIT", f"Trajectory count exceeds {MAX_TRAJECTORIES}", display)

    trajectories: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    total_turns = 0

    for line_no, obj in raw_records:
        loc = f"{display}:{line_no}"
        cid = obj.get("case_id")
        if cid is None:
            cid = obj.get("trajectory_id")
        if cid is None:
            cid = obj.get("session_id")
        if not isinstance(cid, str) or not cid.strip() or "\0" in cid or len(cid) > 128:
            reject(
                "E_SCHEMA",
                "case_id (or trajectory_id/session_id) must be a nonblank string (<= 128 chars) without NUL",
                f"{loc}.case_id",
            )
        if cid in seen_ids:
            reject("E_DUPLICATE_CASE", f"Duplicate case_id {cid!r}", f"{loc}.case_id")
        seen_ids.add(cid)

        task = _validate_optional_str(obj.get("task"), f"{loc}.task")
        if task is None:
            task = _validate_optional_str(obj.get("prompt"), f"{loc}.prompt")

        turns_raw = obj.get("turns")
        if not isinstance(turns_raw, list) or not turns_raw:
            reject("E_SCHEMA", "turns must be a non-empty array of turn objects", f"{loc}.turns")
        if len(turns_raw) > MAX_TURNS_PER_TRAJECTORY:
            reject("E_LIMIT", f"Trajectory turn count exceeds {MAX_TURNS_PER_TRAJECTORY}", f"{loc}.turns")
        total_turns += len(turns_raw)
        if total_turns > MAX_TOTAL_TURNS:
            reject("E_LIMIT", f"Total turn count exceeds {MAX_TOTAL_TURNS}", f"{loc}.turns")

        parsed_turns: list[dict[str, Any]] = []
        for t_idx, t_obj in enumerate(turns_raw):
            tloc = f"{loc}.turns[{t_idx}]"
            if not isinstance(t_obj, dict):
                reject("E_SCHEMA", "Each turn must be a JSON object", tloc)
            explicit_turn = _validate_optional_int(t_obj.get("turn"), f"{tloc}.turn", maximum=MAX_TURNS_PER_TRAJECTORY)
            if explicit_turn is not None and explicit_turn < 1:
                reject("E_SCHEMA", "turn must be a positive integer (>= 1)", f"{tloc}.turn")
            turn_num = explicit_turn if explicit_turn is not None else (t_idx + 1)

            tool_name = _validate_optional_str(t_obj.get("tool_name"), f"{tloc}.tool_name")
            if tool_name is None:
                tool_name = _validate_optional_str(t_obj.get("tool"), f"{tloc}.tool")

            tool_calls = t_obj.get("tool_calls")
            if tool_calls is not None and not isinstance(tool_calls, list):
                reject("E_SCHEMA", "tool_calls must be an array or null", f"{tloc}.tool_calls")

            raw_args = t_obj.get("arguments") if "arguments" in t_obj else t_obj.get("args")
            assistant_text = _validate_optional_str(t_obj.get("assistant_text"), f"{tloc}.assistant_text")
            content = _validate_optional_str(t_obj.get("content"), f"{tloc}.content")
            raw_output = _validate_optional_str(t_obj.get("raw_output"), f"{tloc}.raw_output")

            schema_valid = _validate_optional_bool(t_obj.get("schema_valid"), f"{tloc}.schema_valid")
            if schema_valid is None:
                schema_valid = _validate_optional_bool(t_obj.get("tool_schema_valid"), f"{tloc}.tool_schema_valid")
            schema_error = _validate_optional_str(t_obj.get("schema_error"), f"{tloc}.schema_error")
            parse_error = _validate_optional_str(t_obj.get("parse_error"), f"{tloc}.parse_error")

            state_hash = _validate_optional_str(t_obj.get("state_hash"), f"{tloc}.state_hash")
            if state_hash is None:
                state_hash = _validate_optional_str(t_obj.get("workspace_hash"), f"{tloc}.workspace_hash")
            obs_hash = _validate_optional_str(t_obj.get("observation_hash"), f"{tloc}.observation_hash")

            progress_delta = _validate_optional_number(t_obj.get("progress_delta"), f"{tloc}.progress_delta")
            exit_code = _validate_optional_int(t_obj.get("exit_code"), f"{tloc}.exit_code", allow_negative=True, maximum=1_000_000)

            error_val = t_obj.get("error")
            if error_val is None:
                error_val = t_obj.get("tool_error")
            if error_val is not None and type(error_val) is not bool and not isinstance(error_val, str):
                reject("E_SCHEMA", "error/tool_error must be a string, boolean, or null", f"{tloc}.error")

            obs_val = t_obj.get("observation")
            if obs_val is None:
                obs_val = t_obj.get("tool_output")
            if obs_val is None:
                obs_val = t_obj.get("result")

            housekeeping_flag = _validate_optional_bool(t_obj.get("housekeeping"), f"{tloc}.housekeeping")
            exact_tokens, tok_src = _parse_turn_tokens(t_obj, tloc)

            parsed_turns.append({
                "turn": turn_num,
                "index": t_idx,
                "tool_name": tool_name,
                "arguments": raw_args,
                "tool_calls": tool_calls,
                "assistant_text": assistant_text if assistant_text is not None else content,
                "raw_output": raw_output,
                "schema_valid": schema_valid,
                "schema_error": schema_error,
                "parse_error": parse_error,
                "state_hash": state_hash,
                "observation_hash": obs_hash,
                "progress_delta": progress_delta,
                "exit_code": exit_code,
                "error": error_val,
                "observation": obs_val,
                "housekeeping": housekeeping_flag,
                "exact_tokens": exact_tokens,
                "token_source": tok_src,
            })

        trajectories.append({
            "index": len(trajectories),
            "line": line_no,
            "case_id": cid,
            "task": task,
            "turns": parsed_turns,
        })

    info = {
        "path": display,
        "sha256": digest,
        "trajectory_count": len(trajectories),
        "turn_count": total_turns,
    }
    return trajectories, info


def _sort_keys_deep(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _sort_keys_deep(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [_sort_keys_deep(item) for item in value]
    return value


def _canonical_json_or_str(value: Any) -> str:
    if value is None:
        return "{}"
    if isinstance(value, (dict, list, int, Decimal, bool)):
        return report_json(_sort_keys_deep(value))
    if isinstance(value, str):
        return value.strip()
    return str(value)


def _normalize_single_call(raw_call: Any, loc: str) -> dict[str, Any]:
    """Extract tool name, parsed arguments dict (if valid), canonical args, and parse errors."""
    if not isinstance(raw_call, dict):
        return {
            "name": None,
            "args_obj": None,
            "raw_args": raw_call,
            "canonical_args": _canonical_json_or_str(raw_call),
            "parse_error": f"tool call entry at {loc} is not an object",
        }

    fn = raw_call.get("function") if isinstance(raw_call.get("function"), dict) else raw_call
    name = fn.get("name") or fn.get("tool_name") or fn.get("tool")
    if name is not None and (not isinstance(name, str) or not name.strip()):
        return {
            "name": None,
            "args_obj": None,
            "raw_args": fn.get("arguments") if "arguments" in fn else fn.get("args"),
            "canonical_args": "",
            "parse_error": "tool name must be a non-empty string",
        }
    clean_name = name.strip() if isinstance(name, str) else None

    if "arguments" in fn:
        raw_args = fn["arguments"]
    elif "args" in fn:
        raw_args = fn["args"]
    elif "parameters" in fn:
        raw_args = fn["parameters"]
    else:
        raw_args = {}

    if raw_args is None:
        return {
            "name": clean_name,
            "args_obj": {},
            "raw_args": None,
            "canonical_args": "{}",
            "parse_error": None if clean_name else "missing tool name",
        }
    if isinstance(raw_args, dict):
        return {
            "name": clean_name,
            "args_obj": raw_args,
            "raw_args": raw_args,
            "canonical_args": _canonical_json_or_str(raw_args),
            "parse_error": None if clean_name else "missing tool name",
        }
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if not stripped:
            return {
                "name": clean_name,
                "args_obj": {},
                "raw_args": raw_args,
                "canonical_args": "{}",
                "parse_error": None if clean_name else "missing tool name",
            }
        try:
            parsed = parse_strict_json(stripped.encode("utf-8"), f"{loc}.arguments")
        except EdgeEvalError as exc:
            return {
                "name": clean_name,
                "args_obj": None,
                "raw_args": raw_args,
                "canonical_args": stripped,
                "parse_error": f"malformed JSON arguments: {redact_text(exc.message)}",
            }
        if not isinstance(parsed, dict):
            return {
                "name": clean_name,
                "args_obj": None,
                "raw_args": raw_args,
                "canonical_args": _canonical_json_or_str(parsed),
                "parse_error": "tool arguments JSON must decode to an object",
            }
        return {
            "name": clean_name,
            "args_obj": parsed,
            "raw_args": raw_args,
            "canonical_args": _canonical_json_or_str(parsed),
            "parse_error": None if clean_name else "missing tool name",
        }
    return {
        "name": clean_name,
        "args_obj": None,
        "raw_args": raw_args,
        "canonical_args": _canonical_json_or_str(raw_args),
        "parse_error": "tool arguments must be a JSON object or JSON object string",
    }


def _extract_turn_calls(turn: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    if turn["tool_calls"] is not None:
        for idx, item in enumerate(turn["tool_calls"]):
            calls.append(_normalize_single_call(item, f"tool_calls[{idx}]"))
    elif turn["tool_name"] is not None or turn["arguments"] is not None:
        calls.append(
            _normalize_single_call(
                {"name": turn["tool_name"], "arguments": turn["arguments"]},
                "tool",
            )
        )
    return calls


def _detect_leaked_or_broken_text_call(text: str | None) -> tuple[bool, list[str]]:
    """Detect leaked raw tool JSON or unclosed <tool_call>/```json blocks in assistant text."""
    if not text or not text.strip():
        return False, []
    errors: list[str] = []
    saw_attempt = False

    for tag in _TAG_NAMES:
        opens = list(re.finditer(rf"<{tag}\b[^>]*>", text, re.IGNORECASE))
        closes = list(re.finditer(rf"</{tag}\s*>", text, re.IGNORECASE))
        if opens or closes:
            saw_attempt = True
            if len(opens) != len(closes):
                errors.append(f"unclosed or mismatched <{tag}> tag in assistant text")
            else:
                errors.append(f"raw <{tag}> markup leaked into assistant text")

    fences = list(_FENCE_BLOCK_RE.finditer(text))
    if not fences and _UNCLOSED_JSON_FENCE_RE.search(text):
        saw_attempt = True
        errors.append("unclosed ```json block in assistant text")
    else:
        for match in fences:
            body = match.group(1).strip()
            if not body:
                continue
            try:
                parsed = parse_strict_json(body.encode("utf-8"), "assistant_text")
            except EdgeEvalError:
                if any(tok in body for tok in ('"name"', '"tool"', '"arguments"', '"parameters"')):
                    saw_attempt = True
                    errors.append("malformed JSON tool call inside markdown fence")
            else:
                if isinstance(parsed, dict) and (set(parsed.keys()) & _TOOL_JSON_KEYS):
                    saw_attempt = True
                    errors.append("raw tool-call JSON leaked inside markdown fence")

    stripped = text.strip()
    if not saw_attempt and stripped.startswith("{") and any(
        tok in stripped for tok in ('"name"', '"tool"', '"tool_name"', '"arguments"', '"parameters"')
    ):
        saw_attempt = True
        try:
            parsed = parse_strict_json(stripped.encode("utf-8"), "assistant_text")
        except EdgeEvalError:
            errors.append("truncated or malformed raw tool-call JSON in assistant text")
        else:
            if isinstance(parsed, dict) and (set(parsed.keys()) & _TOOL_JSON_KEYS):
                errors.append("raw JSON tool call leaked in assistant text instead of structured tool_calls")
            else:
                saw_attempt = False

    return saw_attempt, errors


def _extract_flags_and_paths(calls: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    flags: set[str] = set()
    paths: set[str] = set()

    def walk(obj: Any, parent_key: str | None = None) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk(v, k.lower() if isinstance(k, str) else None)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, parent_key)
        elif isinstance(obj, str):
            val = obj.strip()
            if not val:
                return
            for m in _CLI_FLAG_RE.finditer(val):
                flags.add(m.group(1))
            if parent_key in _PATH_ARG_KEYS:
                paths.add(val)
            elif parent_key in ("flags", "options", "args") and val.startswith("-"):
                flags.add(val.split("=", 1)[0])

    for call in calls:
        walk(call["args_obj"] if call["args_obj"] is not None else call["raw_args"])
    return flags, paths


def _observation_to_text(obs: Any) -> str:
    if obs is None:
        return ""
    if isinstance(obs, str):
        return obs
    return _canonical_json_or_str(obs)


def _derive_observation_hash(turn: dict[str, Any], obs_text: str) -> str | None:
    if turn["observation_hash"] is not None:
        return turn["observation_hash"]
    if obs_text:
        return "obs:" + hashlib.sha256(obs_text.encode("utf-8")).hexdigest()[:16]
    return None


def _classify_turn_error(turn: dict[str, Any], obs_text: str) -> tuple[bool, str | None, str]:
    """Return (is_error, error_kind, error_detail_text)."""
    err_field = turn["error"]
    exit_code = turn["exit_code"]
    err_str = err_field if isinstance(err_field, str) else ""
    combined = "\n".join(part for part in (err_str, obs_text) if part).strip()

    explicit_error = (exit_code is not None and exit_code != 0) or (err_field is True) or bool(err_str.strip())

    if _FLAG_ERROR_RE.search(combined):
        return True, "flag_error", _snippet(combined, 110)
    if _PATH_ERROR_RE.search(combined):
        return True, "path_error", _snippet(combined, 110)
    if _PERM_ERROR_RE.search(combined):
        return True, "permission_error", _snippet(combined, 110)
    if _CMD_ERROR_RE.search(combined):
        return True, "command_error", _snippet(combined, 110)
    if explicit_error:
        detail = _snippet(combined, 110) if combined else f"exit_code={exit_code}"
        return True, "exit_error" if (exit_code is not None and exit_code != 0) else "tool_error", detail
    if _GENERIC_ERROR_RE.search(combined):
        return True, "generic_error", _snippet(combined, 110)
    return False, None, ""


def _estimate_turn_tokens(turn: dict[str, Any], calls: list[dict[str, Any]]) -> tuple[int, str]:
    if turn["exact_tokens"] is not None:
        return turn["exact_tokens"], "exact"
    pieces: list[str] = []
    if turn["assistant_text"]:
        pieces.append(turn["assistant_text"])
    elif turn["raw_output"]:
        pieces.append(turn["raw_output"])
    for call in calls:
        if call["name"]:
            pieces.append(call["name"])
        if call["canonical_args"]:
            pieces.append(call["canonical_args"])
    est = estimate_tokens(" ".join(pieces))
    return est, "estimated"


def evaluate_trajectory(
    trajectory: dict[str, Any],
    *,
    tool_schema: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate a single multi-turn trajectory across LD101, LD201, LD301, and LD401."""
    turns = trajectory["turns"]
    turn_results: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []

    prev_sig: tuple[tuple[str, str], ...] | None = None
    prev_state_hash: str | None = None
    prev_obs_hash: str | None = None
    prev_turn_error: dict[str, Any] | None = None

    recent_history: list[dict[str, Any]] = []
    seen_housekeeping_tools: set[str] = set()

    consecutive_noop_streak = 0
    max_consecutive_noops = 0
    thrash_turns = 0
    tool_turns = 0

    early_checked = 0
    early_valid = 0
    late_checked = 0
    late_valid = 0

    error_turns_with_followup = 0
    error_blind_retry_count = 0

    total_tokens = 0
    housekeeping_tokens = 0
    exact_token_turns = 0
    progress_steps = Fraction(0)

    for idx, turn in enumerate(turns):
        tnum = turn["turn"]
        phase = "early" if tnum <= EARLY_TURN_MAX else "late"
        calls = _extract_turn_calls(turn)
        has_tool_call = len(calls) > 0
        if has_tool_call:
            tool_turns += 1

        sig: tuple[tuple[str, str], ...] | None = (
            tuple(((c["name"] or "<unnamed>").lower(), c["canonical_args"]) for c in calls)
            if has_tool_call
            else None
        )
        primary_tool = calls[0]["name"] if calls and calls[0]["name"] else None
        flags, paths = _extract_flags_and_paths(calls)

        # --- LD201: Schema & contract validity ---
        leaked_attempt, text_errors = _detect_leaked_or_broken_text_call(turn["assistant_text"] or turn["raw_output"])
        schema_checked = (
            turn["schema_valid"] is not None
            or turn["schema_error"] is not None
            or turn["parse_error"] is not None
            or has_tool_call
            or leaked_attempt
        )
        schema_errors: list[str] = []
        if turn["schema_error"]:
            schema_errors.append(redact_text(turn["schema_error"]))
        if turn["parse_error"]:
            schema_errors.append(redact_text(turn["parse_error"]))
        if not has_tool_call and text_errors:
            schema_errors.extend(text_errors)
        for call in calls:
            if call["parse_error"]:
                schema_errors.append(call["parse_error"])
            elif tool_schema is not None:
                if call["name"] not in tool_schema:
                    schema_errors.append(f"hallucinated tool {redact_text(str(call['name']))!r} not in --schema")
                elif call["args_obj"] is not None:
                    schema_errors.extend(validate_against_schema(call["args_obj"], tool_schema[call["name"]]["parameters"]))

        if turn["schema_valid"] is False:
            if not schema_errors:
                schema_errors.append("turn marked schema_valid=false")
            is_schema_valid: bool | None = False
        elif schema_checked:
            is_schema_valid = len(schema_errors) == 0
        else:
            is_schema_valid = None

        if schema_checked:
            if phase == "early":
                early_checked += 1
                if is_schema_valid:
                    early_valid += 1
            else:
                late_checked += 1
                if is_schema_valid:
                    late_valid += 1
                elif not is_schema_valid:
                    findings.append({
                        "rule": "LD201",
                        "turn": tnum,
                        "message": f"Late-turn (turn {tnum}) tool-call schema/contract failure: {schema_errors[0]}",
                        "detail": "; ".join(schema_errors[:2]),
                    })

        # --- Observation, state, and error classification ---
        obs_text = _observation_to_text(turn["observation"])
        obs_hash = _derive_observation_hash(turn, obs_text)
        state_hash = turn["state_hash"]
        prog_delta = turn["progress_delta"]
        is_error, error_kind, error_detail = _classify_turn_error(turn, obs_text)

        # Determine zero progress
        if prog_delta is not None:
            zero_progress = prog_delta <= 0
        elif state_hash is not None and prev_state_hash is not None:
            zero_progress = state_hash == prev_state_hash
        elif obs_hash is not None and prev_obs_hash is not None and sig is not None and sig == prev_sig:
            zero_progress = obs_hash == prev_obs_hash
        else:
            zero_progress = False

        # --- LD101: Consecutive & periodic no-op thrashing ---
        is_thrash = False
        thrash_kind: str | None = None
        thrash_period: int | None = None

        if sig is not None:
            same_as_prev = prev_sig is not None and sig == prev_sig
            same_obs_as_prev = obs_hash is not None and prev_obs_hash is not None and obs_hash == prev_obs_hash
            same_state_as_prev = state_hash is not None and prev_state_hash is not None and state_hash == prev_state_hash

            if same_as_prev and (zero_progress or same_state_as_prev or same_obs_as_prev):
                is_thrash = True
                thrash_kind = "consecutive_noop"
                thrash_period = 1
                consecutive_noop_streak += 1
                if consecutive_noop_streak > max_consecutive_noops:
                    max_consecutive_noops = consecutive_noop_streak
            else:
                consecutive_noop_streak = 0
                # Check periodic no-op loop in recent lookback window (period 2..PERIODIC_LOOKBACK)
                for offset in range(2, min(PERIODIC_LOOKBACK, len(recent_history)) + 1):
                    prior = recent_history[-offset]
                    if prior["sig"] != sig:
                        continue
                    # Ensure no state change occurred since prior invocation
                    intervening = recent_history[-offset:]
                    intervening_progress = any(
                        (h["progress_delta"] is not None and h["progress_delta"] > 0) for h in intervening
                    )
                    states = [h["state_hash"] for h in intervening if h["state_hash"] is not None]
                    if state_hash is not None:
                        states.append(state_hash)
                    state_unchanged = len(states) >= 2 and len(set(states)) == 1
                    obs_unchanged = obs_hash is not None and prior["obs_hash"] is not None and obs_hash == prior["obs_hash"]
                    if not intervening_progress and (zero_progress or state_unchanged or obs_unchanged):
                        is_thrash = True
                        thrash_kind = "periodic_noop_loop"
                        thrash_period = offset
                        break
        else:
            consecutive_noop_streak = 0

        if is_thrash:
            thrash_turns += 1
            tname_disp = redact_text(primary_tool or "tool")
            if thrash_kind == "consecutive_noop":
                ld101_msg = (
                    f"Turn {tnum} repeated identical no-op call '{tname_disp}' "
                    f"(consecutive streak={consecutive_noop_streak}, zero workspace progress)"
                )
            else:
                ld101_msg = (
                    f"Turn {tnum} entered period-{thrash_period} no-op loop calling '{tname_disp}' "
                    f"with unchanged state/observation"
                )
            findings.append({
                "rule": "LD101",
                "turn": tnum,
                "message": ld101_msg,
                "detail": _snippet(f"{tname_disp}({calls[0]['canonical_args']})" if calls else tname_disp, 100),
            })

        # --- LD301: Error-blind retries & hallucinated flag persistence ---
        is_error_blind_retry = False
        blind_retry_reason: str | None = None
        if prev_turn_error is not None:
            error_turns_with_followup += 1
            if sig is not None:
                prev_err_sig = prev_turn_error["sig"]
                prev_err_tool = prev_turn_error["primary_tool"]
                prev_err_kind = prev_turn_error["error_kind"]
                prev_err_flags: set[str] = prev_turn_error["flags"]
                prev_err_paths: set[str] = prev_turn_error["paths"]
                prev_err_text: str = prev_turn_error["error_text"]

                if prev_err_sig is not None and sig == prev_err_sig:
                    is_error_blind_retry = True
                    blind_retry_reason = (
                        "hallucinated_flag_persistence"
                        if prev_err_kind == "flag_error"
                        else "blind_exact_retry"
                    )
                elif (
                    prev_err_tool is not None
                    and primary_tool is not None
                    and primary_tool.lower() == prev_err_tool.lower()
                ):
                    if prev_err_kind == "flag_error":
                        mentioned_flags = {m.group(1) for m in _CLI_FLAG_RE.finditer(prev_err_text)}
                        persisted = (flags & mentioned_flags) if mentioned_flags else (flags & prev_err_flags)
                        if persisted:
                            is_error_blind_retry = True
                            blind_retry_reason = f"hallucinated_flag_persistence({','.join(sorted(persisted))})"
                    elif prev_err_kind in ("path_error", "permission_error"):
                        persisted_paths = paths & prev_err_paths
                        if persisted_paths:
                            is_error_blind_retry = True
                            blind_retry_reason = "blind_path_retry"

        if is_error_blind_retry:
            error_blind_retry_count += 1
            tname_disp = redact_text(primary_tool or "tool")
            findings.append({
                "rule": "LD301",
                "turn": tnum,
                "message": (
                    f"Turn {tnum} blindly retried '{tname_disp}' after turn {prev_turn_error['turn']} "
                    f"{prev_turn_error['error_kind']} ({blind_retry_reason})"
                ),
                "detail": prev_turn_error["error_detail"],
            })

        # --- LD401: Token accounting, housekeeping classification, and progress steps ---
        turn_tokens, token_source = _estimate_turn_tokens(turn, calls)
        total_tokens += turn_tokens
        if token_source == "exact":
            exact_token_turns += 1

        lower_tool = primary_tool.lower() if primary_tool else ""
        is_repeated_listing = (
            lower_tool in _HOUSEKEEPING_TOOLS
            and zero_progress
            and lower_tool in seen_housekeeping_tools
        )
        if lower_tool in _HOUSEKEEPING_TOOLS:
            seen_housekeeping_tools.add(lower_tool)

        if turn["housekeeping"] is not None:
            is_housekeeping = bool(turn["housekeeping"]) or is_thrash or is_error_blind_retry
        else:
            is_housekeeping = is_thrash or is_error_blind_retry or is_repeated_listing

        if is_housekeeping:
            housekeeping_tokens += turn_tokens

        # Progress steps
        if prog_delta is not None:
            step_gain = prog_delta if prog_delta > 0 else Fraction(0)
        elif state_hash is not None and prev_state_hash is not None:
            step_gain = Fraction(1) if state_hash != prev_state_hash else Fraction(0)
        elif not is_error and not is_thrash and not is_error_blind_retry and not is_housekeeping and is_schema_valid is not False:
            step_gain = Fraction(1)
        else:
            step_gain = Fraction(0)
        progress_steps += step_gain

        turn_rules: list[str] = []
        if is_thrash:
            turn_rules.append("LD101")
        if phase == "late" and is_schema_valid is False:
            turn_rules.append("LD201")
        if is_error_blind_retry:
            turn_rules.append("LD301")

        turn_results.append({
            "turn": tnum,
            "phase": phase,
            "tool": redact_text(primary_tool) if primary_tool else None,
            "schema_checked": schema_checked,
            "schema_valid": is_schema_valid,
            "schema_errors": schema_errors,
            "is_thrash": is_thrash,
            "thrash_kind": thrash_kind,
            "is_error": is_error,
            "error_kind": error_kind,
            "is_error_blind_retry": is_error_blind_retry,
            "blind_retry_reason": blind_retry_reason,
            "is_housekeeping": is_housekeeping,
            "tokens": turn_tokens,
            "token_source": token_source,
            "progress_gain": rounded(step_gain),
            "rules_triggered": turn_rules,
        })

        recent_history.append({
            "turn": tnum,
            "sig": sig,
            "state_hash": state_hash,
            "obs_hash": obs_hash,
            "progress_delta": prog_delta,
        })
        if len(recent_history) > PERIODIC_LOOKBACK + 2:
            recent_history.pop(0)

        prev_sig = sig
        if state_hash is not None:
            prev_state_hash = state_hash
        prev_obs_hash = obs_hash
        if is_error:
            prev_turn_error = {
                "turn": tnum,
                "sig": sig,
                "primary_tool": primary_tool,
                "error_kind": error_kind,
                "error_detail": error_detail,
                "error_text": (turn["error"] if isinstance(turn["error"], str) else "") + " " + obs_text,
                "flags": flags,
                "paths": paths,
            }
        else:
            prev_turn_error = None

    total_turn_count = len(turns)
    thrash_rate_frac = Fraction(thrash_turns, tool_turns) if tool_turns > 0 else Fraction(0)
    early_rate_frac = Fraction(early_valid * 100, early_checked) if early_checked > 0 else None
    late_rate_frac = Fraction(late_valid * 100, late_checked) if late_checked > 0 else None
    late_drop_frac = (
        early_rate_frac - late_rate_frac
        if (early_rate_frac is not None and late_rate_frac is not None)
        else None
    )
    blind_rate_frac = (
        Fraction(error_blind_retry_count, error_turns_with_followup)
        if error_turns_with_followup > 0
        else Fraction(0)
    )
    hk_ratio_frac = Fraction(housekeeping_tokens, total_tokens) if total_tokens > 0 else Fraction(0)
    tpp_frac: Fraction | None = (
        Fraction(total_tokens) / progress_steps
        if progress_steps > 0
        else (Fraction(0) if total_tokens == 0 else None)
    )

    if exact_token_turns == total_turn_count:
        tok_summary = "exact"
    elif exact_token_turns == 0:
        tok_summary = "estimated"
    else:
        tok_summary = "mixed"

    rules_triggered = sorted({f["rule"] for f in findings})

    return {
        "case_id": trajectory["case_id"],
        "index": trajectory["index"],
        "task": redact_text(trajectory["task"]) if trajectory["task"] is not None else None,
        "total_turns": total_turn_count,
        "tool_turns": tool_turns,
        "thrash_turns": thrash_turns,
        "repeat_thrash_rate": rounded(thrash_rate_frac),
        "max_consecutive_noops": max_consecutive_noops,
        "early_schema_checked": early_checked,
        "early_schema_valid": early_valid,
        "early_schema_valid_rate_pp": rounded(early_rate_frac) if early_rate_frac is not None else None,
        "late_schema_checked": late_checked,
        "late_schema_valid": late_valid,
        "late_schema_valid_rate_pp": rounded(late_rate_frac) if late_rate_frac is not None else None,
        "late_turn_schema_drop_pp": rounded(late_drop_frac) if late_drop_frac is not None else None,
        "error_turns_with_followup": error_turns_with_followup,
        "error_blind_retry_count": error_blind_retry_count,
        "error_blind_retry_rate": rounded(blind_rate_frac),
        "total_tokens": total_tokens,
        "housekeeping_tokens": housekeeping_tokens,
        "housekeeping_token_ratio": rounded(hk_ratio_frac),
        "progress_steps": rounded(progress_steps),
        "tokens_per_progress_step": rounded(tpp_frac) if tpp_frac is not None else None,
        "token_source": tok_summary,
        "passed": len(findings) == 0,
        "rules_triggered": rules_triggered,
        "findings": findings,
        "turns": turn_results,
        "_exact_progress_steps": progress_steps,
        "_exact_token_turns": exact_token_turns,
    }


def _build_turn_timeline(evals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate per-turn schema validity, thrash spikes, error-blind retries, and waste."""
    buckets: dict[int, dict[str, int]] = defaultdict(
        lambda: {
            "turn_count": 0,
            "schema_checked": 0,
            "schema_valid": 0,
            "thrash_turns": 0,
            "error_blind_retries": 0,
            "total_tokens": 0,
            "housekeeping_tokens": 0,
        }
    )
    for traj in evals:
        for t in traj["turns"]:
            b = buckets[t["turn"]]
            b["turn_count"] += 1
            if t["schema_checked"]:
                b["schema_checked"] += 1
                if t["schema_valid"]:
                    b["schema_valid"] += 1
            if t["is_thrash"]:
                b["thrash_turns"] += 1
            if t["is_error_blind_retry"]:
                b["error_blind_retries"] += 1
            b["total_tokens"] += t["tokens"]
            if t["is_housekeeping"]:
                b["housekeeping_tokens"] += t["tokens"]

    timeline: list[dict[str, Any]] = []
    for tnum in sorted(buckets):
        b = buckets[tnum]
        sv_pp = (
            rounded(Fraction(b["schema_valid"] * 100, b["schema_checked"]))
            if b["schema_checked"] > 0
            else None
        )
        thr_pp = (
            rounded(Fraction(b["thrash_turns"] * 100, b["turn_count"]))
            if b["turn_count"] > 0
            else Decimal("0")
        )
        hk_pp = (
            rounded(Fraction(b["housekeeping_tokens"] * 100, b["total_tokens"]))
            if b["total_tokens"] > 0
            else Decimal("0")
        )
        timeline.append({
            "turn": tnum,
            "phase": "early" if tnum <= EARLY_TURN_MAX else "late",
            "turn_count": b["turn_count"],
            "schema_checked": b["schema_checked"],
            "schema_valid": b["schema_valid"],
            "schema_valid_rate_pp": sv_pp,
            "thrash_turns": b["thrash_turns"],
            "thrash_rate_pp": thr_pp,
            "error_blind_retries": b["error_blind_retries"],
            "housekeeping_token_ratio_pp": hk_pp,
        })
    return timeline


def _summarize_side(evals: list[dict[str, Any]]) -> dict[str, Any]:
    total_traj = len(evals)
    total_turns = sum(e["total_turns"] for e in evals)
    total_tool_turns = sum(e["tool_turns"] for e in evals)
    thrash_turns = sum(e["thrash_turns"] for e in evals)
    max_consec = max((e["max_consecutive_noops"] for e in evals), default=0)

    thrash_rate_frac = Fraction(thrash_turns, total_tool_turns) if total_tool_turns > 0 else Fraction(0)

    early_checked = sum(e["early_schema_checked"] for e in evals)
    early_valid = sum(e["early_schema_valid"] for e in evals)
    late_checked = sum(e["late_schema_checked"] for e in evals)
    late_valid = sum(e["late_schema_valid"] for e in evals)

    early_rate_frac = Fraction(early_valid * 100, early_checked) if early_checked > 0 else None
    late_rate_frac = Fraction(late_valid * 100, late_checked) if late_checked > 0 else None
    late_drop_frac = (
        early_rate_frac - late_rate_frac
        if (early_rate_frac is not None and late_rate_frac is not None)
        else None
    )

    err_followups = sum(e["error_turns_with_followup"] for e in evals)
    blind_retries = sum(e["error_blind_retry_count"] for e in evals)
    blind_rate_frac = Fraction(blind_retries, err_followups) if err_followups > 0 else Fraction(0)

    total_tokens = sum(e["total_tokens"] for e in evals)
    hk_tokens = sum(e["housekeeping_tokens"] for e in evals)
    hk_ratio_frac = Fraction(hk_tokens, total_tokens) if total_tokens > 0 else Fraction(0)

    total_progress = sum((e["_exact_progress_steps"] for e in evals), Fraction(0))
    tpp_frac: Fraction | None = (
        Fraction(total_tokens) / total_progress
        if total_progress > 0
        else (Fraction(0) if total_tokens == 0 else None)
    )

    exact_turns = sum(e["_exact_token_turns"] for e in evals)
    if exact_turns == total_turns:
        tok_summary = "exact"
    elif exact_turns == 0:
        tok_summary = "estimated"
    else:
        tok_summary = "mixed"

    rule_case_counts = {code: 0 for code in RULE_CODES}
    rule_finding_counts = {code: 0 for code in RULE_CODES}
    for e in evals:
        for code in e["rules_triggered"]:
            if code in rule_case_counts:
                rule_case_counts[code] += 1
        for f in e["findings"]:
            if f["rule"] in rule_finding_counts:
                rule_finding_counts[f["rule"]] += 1

    return {
        "total_trajectories": total_traj,
        "total_turns": total_turns,
        "tool_turns": total_tool_turns,
        "token_source_summary": tok_summary,
        "thrash_turns": thrash_turns,
        "repeat_thrash_rate": rounded(thrash_rate_frac),
        "max_consecutive_noops": max_consec,
        "early_schema_checked": early_checked,
        "early_schema_valid": early_valid,
        "early_schema_valid_rate_pp": rounded(early_rate_frac) if early_rate_frac is not None else None,
        "late_schema_checked": late_checked,
        "late_schema_valid": late_valid,
        "late_schema_valid_rate_pp": rounded(late_rate_frac) if late_rate_frac is not None else None,
        "late_turn_schema_drop_pp": rounded(late_drop_frac) if late_drop_frac is not None else None,
        "error_turns_with_followup": err_followups,
        "error_blind_retry_count": blind_retries,
        "error_blind_retry_rate": rounded(blind_rate_frac),
        "total_tokens": total_tokens,
        "housekeeping_tokens": hk_tokens,
        "housekeeping_token_ratio": rounded(hk_ratio_frac),
        "progress_steps": rounded(total_progress),
        "tokens_per_progress_step": rounded(tpp_frac) if tpp_frac is not None else None,
        "rule_case_counts": rule_case_counts,
        "rule_finding_counts": rule_finding_counts,
        "turn_timeline": _build_turn_timeline(evals),
        "_exact_thrash_rate": thrash_rate_frac,
        "_exact_early_rate_pp": early_rate_frac,
        "_exact_late_rate_pp": late_rate_frac,
        "_exact_late_drop_pp": late_drop_frac,
        "_exact_blind_rate": blind_rate_frac,
        "_exact_hk_ratio": hk_ratio_frac,
        "_exact_tpp": tpp_frac,
        "_exact_progress_steps": total_progress,
    }


def _resolve_thresholds(
    *,
    has_baseline: bool,
    max_thrash_rate: Decimal | None,
    max_consecutive_noops: int | None,
    max_thrash_rate_increase: Decimal | None,
    max_late_drop_pp: Decimal | None,
    max_late_drop_increase_pp: Decimal | None,
    min_late_turns: int | None,
    max_error_blind_retries: int | None,
    max_error_blind_retry_rate: Decimal | None,
    max_error_blind_retry_increase: int | None,
    max_housekeeping_ratio: Decimal | None,
    max_housekeeping_ratio_increase: Decimal | None,
    max_tokens_per_progress: Decimal | None,
    max_tokens_per_progress_multiplier: Decimal | None,
) -> dict[str, Any]:
    if not has_baseline:
        if max_thrash_rate_increase is not None:
            reject("E_ARGUMENT", "--max-thrash-rate-increase requires --baseline", "max_thrash_rate_increase")
        if max_late_drop_increase_pp is not None:
            reject("E_ARGUMENT", "--max-late-drop-increase-pp requires --baseline", "max_late_drop_increase_pp")
        if max_error_blind_retry_increase is not None:
            reject("E_ARGUMENT", "--max-error-blind-retry-increase requires --baseline", "max_error_blind_retry_increase")
        if max_housekeeping_ratio_increase is not None:
            reject("E_ARGUMENT", "--max-housekeeping-ratio-increase requires --baseline", "max_housekeeping_ratio_increase")
        if max_tokens_per_progress_multiplier is not None:
            reject(
                "E_ARGUMENT",
                "--max-tokens-per-progress-multiplier requires --baseline",
                "max_tokens_per_progress_multiplier",
            )

    any_custom = any(
        val is not None
        for val in (
            max_thrash_rate,
            max_consecutive_noops,
            max_thrash_rate_increase,
            max_late_drop_pp,
            max_late_drop_increase_pp,
            min_late_turns,
            max_error_blind_retries,
            max_error_blind_retry_rate,
            max_error_blind_retry_increase,
            max_housekeeping_ratio,
            max_housekeeping_ratio_increase,
            max_tokens_per_progress,
            max_tokens_per_progress_multiplier,
        )
    )

    if max_thrash_rate is None and max_consecutive_noops is None and max_thrash_rate_increase is None:
        max_thrash_rate = DEFAULT_MAX_THRASH_RATE
        max_consecutive_noops = DEFAULT_MAX_CONSECUTIVE_NOOPS
        if has_baseline:
            max_thrash_rate_increase = DEFAULT_MAX_THRASH_RATE_INCREASE

    if max_late_drop_pp is None and max_late_drop_increase_pp is None:
        max_late_drop_pp = DEFAULT_MAX_LATE_DROP_PP
        if has_baseline:
            max_late_drop_increase_pp = DEFAULT_MAX_LATE_DROP_INCREASE_PP

    if max_error_blind_retries is None and max_error_blind_retry_rate is None and max_error_blind_retry_increase is None:
        max_error_blind_retries = DEFAULT_MAX_ERROR_BLIND_RETRIES

    if (
        max_housekeeping_ratio is None
        and max_housekeeping_ratio_increase is None
        and max_tokens_per_progress is None
        and max_tokens_per_progress_multiplier is None
    ):
        max_housekeeping_ratio = DEFAULT_MAX_HOUSEKEEPING_RATIO
        if has_baseline:
            max_housekeeping_ratio_increase = DEFAULT_MAX_HOUSEKEEPING_RATIO_INCREASE

    return {
        "threshold_mode": "custom" if any_custom else "default",
        "max_thrash_rate": max_thrash_rate,
        "max_consecutive_noops": max_consecutive_noops,
        "max_thrash_rate_increase": max_thrash_rate_increase,
        "max_late_drop_pp": max_late_drop_pp,
        "max_late_drop_increase_pp": max_late_drop_increase_pp,
        "min_late_turns": min_late_turns,
        "max_error_blind_retries": max_error_blind_retries,
        "max_error_blind_retry_rate": max_error_blind_retry_rate,
        "max_error_blind_retry_increase": max_error_blind_retry_increase,
        "max_housekeeping_ratio": max_housekeeping_ratio,
        "max_housekeeping_ratio_increase": max_housekeeping_ratio_increase,
        "max_tokens_per_progress": max_tokens_per_progress,
        "max_tokens_per_progress_multiplier": max_tokens_per_progress_multiplier,
    }


def run_loop_drift(
    *,
    candidate_path: str | Path,
    baseline_path: str | Path | None = None,
    schema_path: str | Path | None = None,
    max_thrash_rate: Decimal | None = None,
    max_consecutive_noops: int | None = None,
    max_thrash_rate_increase: Decimal | None = None,
    max_late_drop_pp: Decimal | None = None,
    max_late_drop_increase_pp: Decimal | None = None,
    min_late_turns: int | None = None,
    max_error_blind_retries: int | None = None,
    max_error_blind_retry_rate: Decimal | None = None,
    max_error_blind_retry_increase: int | None = None,
    max_housekeeping_ratio: Decimal | None = None,
    max_housekeeping_ratio_increase: Decimal | None = None,
    max_tokens_per_progress: Decimal | None = None,
    max_tokens_per_progress_multiplier: Decimal | None = None,
) -> dict[str, Any]:
    """Execute offline multi-turn agent loop thrashing, collapse, and efficiency regression gate."""
    has_baseline = baseline_path is not None
    thresholds = _resolve_thresholds(
        has_baseline=has_baseline,
        max_thrash_rate=max_thrash_rate,
        max_consecutive_noops=max_consecutive_noops,
        max_thrash_rate_increase=max_thrash_rate_increase,
        max_late_drop_pp=max_late_drop_pp,
        max_late_drop_increase_pp=max_late_drop_increase_pp,
        min_late_turns=min_late_turns,
        max_error_blind_retries=max_error_blind_retries,
        max_error_blind_retry_rate=max_error_blind_retry_rate,
        max_error_blind_retry_increase=max_error_blind_retry_increase,
        max_housekeeping_ratio=max_housekeeping_ratio,
        max_housekeeping_ratio_increase=max_housekeeping_ratio_increase,
        max_tokens_per_progress=max_tokens_per_progress,
        max_tokens_per_progress_multiplier=max_tokens_per_progress_multiplier,
    )

    tool_schema: dict[str, dict[str, Any]] | None = None
    schema_info: dict[str, Any] | None = None
    if schema_path is not None:
        _check_relative_symlink_components(Path(schema_path), redact_path(schema_path), "--schema")
        tool_schema, schema_info = load_tool_schema(schema_path)

    cand_trajs, cand_info = load_loop_traces(candidate_path, "--candidate")
    cand_eval = [evaluate_trajectory(t, tool_schema=tool_schema) for t in cand_trajs]
    cand_sum = _summarize_side(cand_eval)

    base_eval: list[dict[str, Any]] | None = None
    base_info: dict[str, Any] | None = None
    base_sum: dict[str, Any] | None = None
    if baseline_path is not None:
        base_trajs, base_info = load_loop_traces(baseline_path, "--baseline")
        base_eval = [evaluate_trajectory(t, tool_schema=tool_schema) for t in base_trajs]
        base_sum = _summarize_side(base_eval)

    base_by_id = {c["case_id"]: c for c in base_eval} if base_eval is not None else {}
    cand_by_id = {c["case_id"]: c for c in cand_eval}
    paired_ids = sorted(base_by_id.keys() & cand_by_id.keys()) if base_eval is not None else []

    deltas_exact: dict[str, Any] | None = None
    deltas_out: dict[str, Any] | None = None
    if base_sum is not None:
        thrash_delta = cand_sum["_exact_thrash_rate"] - base_sum["_exact_thrash_rate"]
        late_drop_delta = (
            cand_sum["_exact_late_drop_pp"] - base_sum["_exact_late_drop_pp"]
            if (cand_sum["_exact_late_drop_pp"] is not None and base_sum["_exact_late_drop_pp"] is not None)
            else None
        )
        late_valid_drop_vs_base = (
            base_sum["_exact_late_rate_pp"] - cand_sum["_exact_late_rate_pp"]
            if (base_sum["_exact_late_rate_pp"] is not None and cand_sum["_exact_late_rate_pp"] is not None)
            else None
        )
        blind_count_delta = cand_sum["error_blind_retry_count"] - base_sum["error_blind_retry_count"]
        blind_rate_delta = cand_sum["_exact_blind_rate"] - base_sum["_exact_blind_rate"]
        hk_ratio_delta = cand_sum["_exact_hk_ratio"] - base_sum["_exact_hk_ratio"]
        tpp_delta = (
            cand_sum["_exact_tpp"] - base_sum["_exact_tpp"]
            if (cand_sum["_exact_tpp"] is not None and base_sum["_exact_tpp"] is not None)
            else None
        )
        tpp_mult = (
            cand_sum["_exact_tpp"] / base_sum["_exact_tpp"]
            if (
                cand_sum["_exact_tpp"] is not None
                and base_sum["_exact_tpp"] is not None
                and base_sum["_exact_tpp"] > 0
            )
            else None
        )
        deltas_exact = {
            "thrash_rate_delta": thrash_delta,
            "late_drop_delta_pp": late_drop_delta,
            "late_valid_drop_vs_base_pp": late_valid_drop_vs_base,
            "blind_count_delta": blind_count_delta,
            "blind_rate_delta": blind_rate_delta,
            "hk_ratio_delta": hk_ratio_delta,
            "tpp_delta": tpp_delta,
            "tpp_multiplier": tpp_mult,
        }
        deltas_out = {
            "repeat_thrash_rate_delta": rounded(thrash_delta),
            "max_consecutive_noops_delta": cand_sum["max_consecutive_noops"] - base_sum["max_consecutive_noops"],
            "late_turn_schema_drop_delta_pp": rounded(late_drop_delta) if late_drop_delta is not None else None,
            "late_schema_drop_vs_baseline_pp": (
                rounded(late_valid_drop_vs_base) if late_valid_drop_vs_base is not None else None
            ),
            "error_blind_retry_count_delta": blind_count_delta,
            "error_blind_retry_rate_delta": rounded(blind_rate_delta),
            "housekeeping_token_ratio_delta": rounded(hk_ratio_delta),
            "tokens_per_progress_step_delta": rounded(tpp_delta) if tpp_delta is not None else None,
            "tokens_per_progress_step_multiplier": rounded(tpp_mult) if tpp_mult is not None else None,
        }

    gate_findings: list[dict[str, Any]] = []
    insufficient_findings: list[dict[str, Any]] = []

    # --- LD101 Gate Checks ---
    if thresholds["max_thrash_rate"] is not None:
        if cand_sum["_exact_thrash_rate"] > Fraction(thresholds["max_thrash_rate"]):
            gate_findings.append({
                "rule": "LD101",
                "reason": "max_thrash_rate_exceeded",
                "observed": cand_sum["repeat_thrash_rate"],
                "limit": thresholds["max_thrash_rate"],
                "message": (
                    f"Candidate repeat_thrash_rate {_pct_rate(cand_sum['repeat_thrash_rate'])} "
                    f"({cand_sum['thrash_turns']}/{cand_sum['tool_turns']} tool turns) exceeds "
                    f"--max-thrash-rate {_pct_rate(thresholds['max_thrash_rate'])}"
                ),
            })

    if thresholds["max_consecutive_noops"] is not None:
        if cand_sum["max_consecutive_noops"] > thresholds["max_consecutive_noops"]:
            gate_findings.append({
                "rule": "LD101",
                "reason": "max_consecutive_noops_exceeded",
                "observed": cand_sum["max_consecutive_noops"],
                "limit": thresholds["max_consecutive_noops"],
                "message": (
                    f"Candidate max_consecutive_noops {cand_sum['max_consecutive_noops']} exceeds "
                    f"--max-consecutive-noops {thresholds['max_consecutive_noops']}"
                ),
            })

    if thresholds["max_thrash_rate_increase"] is not None and deltas_exact is not None and deltas_out is not None:
        if deltas_exact["thrash_rate_delta"] > Fraction(thresholds["max_thrash_rate_increase"]):
            gate_findings.append({
                "rule": "LD101",
                "reason": "max_thrash_rate_increase_exceeded",
                "observed": deltas_out["repeat_thrash_rate_delta"],
                "limit": thresholds["max_thrash_rate_increase"],
                "message": (
                    f"Repeat thrash rate increase {_signed_rate_pp(deltas_out['repeat_thrash_rate_delta'])} exceeds "
                    f"--max-thrash-rate-increase {_pct_rate(thresholds['max_thrash_rate_increase'])}"
                ),
            })

    # --- LD201 Gate Checks ---
    if thresholds["min_late_turns"] is not None and cand_sum["late_schema_checked"] < thresholds["min_late_turns"]:
        insufficient_findings.append({
            "rule": "LD201",
            "reason": "insufficient_late_turns",
            "observed": cand_sum["late_schema_checked"],
            "limit": thresholds["min_late_turns"],
            "message": (
                f"Candidate late schema-checked turns ({cand_sum['late_schema_checked']}) below "
                f"--min-late-turns {thresholds['min_late_turns']}"
            ),
        })
    else:
        if thresholds["max_late_drop_pp"] is not None and cand_sum["_exact_late_drop_pp"] is not None:
            if cand_sum["_exact_late_drop_pp"] > Fraction(thresholds["max_late_drop_pp"]):
                gate_findings.append({
                    "rule": "LD201",
                    "reason": "max_late_drop_pp_exceeded",
                    "observed": cand_sum["late_turn_schema_drop_pp"],
                    "limit": thresholds["max_late_drop_pp"],
                    "message": (
                        f"Late-turn schema validity drop {_trim_dec(cand_sum['late_turn_schema_drop_pp'])}pp "
                        f"(early {_pct_pp(cand_sum['early_schema_valid_rate_pp'])} -> "
                        f"late {_pct_pp(cand_sum['late_schema_valid_rate_pp'])}) exceeds "
                        f"--max-late-drop-pp {_trim_dec(thresholds['max_late_drop_pp'])}pp"
                    ),
                })

        if thresholds["max_late_drop_increase_pp"] is not None and deltas_exact is not None and deltas_out is not None:
            lim_inc = Fraction(thresholds["max_late_drop_increase_pp"])
            if deltas_exact["late_drop_delta_pp"] is not None and deltas_exact["late_drop_delta_pp"] > lim_inc:
                gate_findings.append({
                    "rule": "LD201",
                    "reason": "max_late_drop_increase_pp_exceeded",
                    "observed": deltas_out["late_turn_schema_drop_delta_pp"],
                    "limit": thresholds["max_late_drop_increase_pp"],
                    "message": (
                        f"Late-turn schema drop increase {_signed_pp(deltas_out['late_turn_schema_drop_delta_pp'])} "
                        f"vs baseline exceeds --max-late-drop-increase-pp {_trim_dec(thresholds['max_late_drop_increase_pp'])}pp"
                    ),
                })
            elif (
                deltas_exact["late_valid_drop_vs_base_pp"] is not None
                and deltas_exact["late_valid_drop_vs_base_pp"] > lim_inc
            ):
                gate_findings.append({
                    "rule": "LD201",
                    "reason": "max_late_schema_drop_vs_baseline_exceeded",
                    "observed": deltas_out["late_schema_drop_vs_baseline_pp"],
                    "limit": thresholds["max_late_drop_increase_pp"],
                    "message": (
                        f"Late-turn schema validity fell {_trim_dec(deltas_out['late_schema_drop_vs_baseline_pp'])}pp "
                        f"below baseline, exceeding --max-late-drop-increase-pp {_trim_dec(thresholds['max_late_drop_increase_pp'])}pp"
                    ),
                })

    # --- LD301 Gate Checks ---
    if thresholds["max_error_blind_retries"] is not None:
        if cand_sum["error_blind_retry_count"] > thresholds["max_error_blind_retries"]:
            gate_findings.append({
                "rule": "LD301",
                "reason": "max_error_blind_retries_exceeded",
                "observed": cand_sum["error_blind_retry_count"],
                "limit": thresholds["max_error_blind_retries"],
                "message": (
                    f"Candidate error_blind_retry_count {cand_sum['error_blind_retry_count']} "
                    f"({_pct_rate(cand_sum['error_blind_retry_rate'])} of {cand_sum['error_turns_with_followup']} errored turns) "
                    f"exceeds --max-error-blind-retries {thresholds['max_error_blind_retries']}"
                ),
            })

    if thresholds["max_error_blind_retry_rate"] is not None:
        if cand_sum["_exact_blind_rate"] > Fraction(thresholds["max_error_blind_retry_rate"]):
            gate_findings.append({
                "rule": "LD301",
                "reason": "max_error_blind_retry_rate_exceeded",
                "observed": cand_sum["error_blind_retry_rate"],
                "limit": thresholds["max_error_blind_retry_rate"],
                "message": (
                    f"Candidate error_blind_retry_rate {_pct_rate(cand_sum['error_blind_retry_rate'])} exceeds "
                    f"--max-error-blind-retry-rate {_pct_rate(thresholds['max_error_blind_retry_rate'])}"
                ),
            })

    if thresholds["max_error_blind_retry_increase"] is not None and deltas_out is not None:
        if deltas_out["error_blind_retry_count_delta"] > thresholds["max_error_blind_retry_increase"]:
            gate_findings.append({
                "rule": "LD301",
                "reason": "max_error_blind_retry_increase_exceeded",
                "observed": deltas_out["error_blind_retry_count_delta"],
                "limit": thresholds["max_error_blind_retry_increase"],
                "message": (
                    f"Error-blind retry count increase {deltas_out['error_blind_retry_count_delta']:+d} exceeds "
                    f"--max-error-blind-retry-increase {thresholds['max_error_blind_retry_increase']}"
                ),
            })

    # --- LD401 Gate Checks ---
    if thresholds["max_housekeeping_ratio"] is not None:
        if cand_sum["_exact_hk_ratio"] > Fraction(thresholds["max_housekeeping_ratio"]):
            gate_findings.append({
                "rule": "LD401",
                "reason": "max_housekeeping_ratio_exceeded",
                "observed": cand_sum["housekeeping_token_ratio"],
                "limit": thresholds["max_housekeeping_ratio"],
                "message": (
                    f"Candidate housekeeping_token_ratio {_pct_rate(cand_sum['housekeeping_token_ratio'])} "
                    f"({cand_sum['housekeeping_tokens']}/{cand_sum['total_tokens']} {cand_sum['token_source_summary']} tokens) "
                    f"exceeds --max-housekeeping-ratio {_pct_rate(thresholds['max_housekeeping_ratio'])}"
                ),
            })

    if thresholds["max_housekeeping_ratio_increase"] is not None and deltas_exact is not None and deltas_out is not None:
        if deltas_exact["hk_ratio_delta"] > Fraction(thresholds["max_housekeeping_ratio_increase"]):
            gate_findings.append({
                "rule": "LD401",
                "reason": "max_housekeeping_ratio_increase_exceeded",
                "observed": deltas_out["housekeeping_token_ratio_delta"],
                "limit": thresholds["max_housekeeping_ratio_increase"],
                "message": (
                    f"Housekeeping token ratio increase {_signed_rate_pp(deltas_out['housekeeping_token_ratio_delta'])} "
                    f"exceeds --max-housekeeping-ratio-increase {_pct_rate(thresholds['max_housekeeping_ratio_increase'])}"
                ),
            })

    if thresholds["max_tokens_per_progress"] is not None:
        lim_tpp = Fraction(thresholds["max_tokens_per_progress"])
        if cand_sum["_exact_tpp"] is None and cand_sum["total_tokens"] > 0:
            gate_findings.append({
                "rule": "LD401",
                "reason": "unbounded_tokens_per_progress",
                "observed": None,
                "limit": thresholds["max_tokens_per_progress"],
                "message": (
                    f"Candidate spent {cand_sum['total_tokens']} tokens with 0 progress steps "
                    f"(unbounded > --max-tokens-per-progress {_trim_dec(thresholds['max_tokens_per_progress'])})"
                ),
            })
        elif cand_sum["_exact_tpp"] is not None and cand_sum["_exact_tpp"] > lim_tpp:
            gate_findings.append({
                "rule": "LD401",
                "reason": "max_tokens_per_progress_exceeded",
                "observed": cand_sum["tokens_per_progress_step"],
                "limit": thresholds["max_tokens_per_progress"],
                "message": (
                    f"Candidate tokens_per_progress_step {_trim_dec(cand_sum['tokens_per_progress_step'])} exceeds "
                    f"--max-tokens-per-progress {_trim_dec(thresholds['max_tokens_per_progress'])}"
                ),
            })

    if (
        thresholds["max_tokens_per_progress_multiplier"] is not None
        and deltas_exact is not None
        and deltas_out is not None
        and base_sum is not None
    ):
        lim_mult = Fraction(thresholds["max_tokens_per_progress_multiplier"])
        if cand_sum["_exact_tpp"] is None and cand_sum["total_tokens"] > 0 and base_sum["_exact_tpp"] is not None:
            gate_findings.append({
                "rule": "LD401",
                "reason": "unbounded_tokens_per_progress_multiplier",
                "observed": None,
                "limit": thresholds["max_tokens_per_progress_multiplier"],
                "message": (
                    "Candidate tokens_per_progress_step became unbounded (0 progress steps) "
                    f"vs baseline {_trim_dec(base_sum['tokens_per_progress_step'])}"
                ),
            })
        elif deltas_exact["tpp_multiplier"] is not None and deltas_exact["tpp_multiplier"] > lim_mult:
            gate_findings.append({
                "rule": "LD401",
                "reason": "max_tokens_per_progress_multiplier_exceeded",
                "observed": deltas_out["tokens_per_progress_step_multiplier"],
                "limit": thresholds["max_tokens_per_progress_multiplier"],
                "message": (
                    f"Tokens-per-progress multiplier {deltas_out['tokens_per_progress_step_multiplier']:.2f}x "
                    f"exceeds --max-tokens-per-progress-multiplier {_trim_dec(thresholds['max_tokens_per_progress_multiplier'])}x"
                ),
            })

    gate_violation_counts = {code: 0 for code in RULE_CODES}
    for gf in gate_findings:
        gate_violation_counts[gf["rule"]] += 1

    overall_rule_counts = {
        code: cand_sum["rule_finding_counts"][code] + gate_violation_counts[code]
        for code in RULE_CODES
    }
    rules_triggered = sorted({code for code, count in overall_rule_counts.items() if count > 0})

    if gate_findings:
        gate_status = "fail"
        exit_code = 3
    elif insufficient_findings:
        gate_status = "insufficient_data"
        exit_code = 4
    else:
        gate_status = "pass"
        exit_code = 0

    cand_summary_out = {k: v for k, v in cand_sum.items() if not k.startswith("_")}
    base_summary_out = {k: v for k, v in base_sum.items() if not k.startswith("_")} if base_sum is not None else None

    trajs_out: list[dict[str, Any]] = []
    for e in cand_eval:
        entry = {k: v for k, v in e.items() if not k.startswith("_") and k != "index"}
        if base_eval is not None:
            b = base_by_id.get(e["case_id"])
            entry["baseline_thrash_turns"] = b["thrash_turns"] if b is not None else None
            entry["baseline_late_turn_schema_drop_pp"] = b["late_turn_schema_drop_pp"] if b is not None else None
            entry["baseline_error_blind_retry_count"] = b["error_blind_retry_count"] if b is not None else None
            entry["baseline_housekeeping_token_ratio"] = b["housekeeping_token_ratio"] if b is not None else None
        trajs_out.append(entry)

    return {
        "report_schema_version": 1,
        "report_kind": "loop_drift",
        "tool_version": __version__,
        "status": gate_status,
        "exit_code": exit_code,
        "mode": "paired_comparison" if base_eval is not None else "single_audit",
        "thresholds": thresholds,
        "inputs": {
            "baseline": base_info,
            "candidate": cand_info,
            "schema": schema_info,
        },
        "summary": {
            "candidate": cand_summary_out,
            "baseline": base_summary_out,
            "paired_trajectory_count": len(paired_ids) if base_eval is not None else None,
            "deltas": deltas_out,
            "rule_counts": overall_rule_counts,
            "gate_violation_counts": gate_violation_counts,
            "rules_triggered": rules_triggered,
        },
        "gate_findings": gate_findings,
        "insufficient_findings": insufficient_findings,
        "trajectories": trajs_out,
        "provenance": {
            "verification": "unverified",
            "offline": True,
            "limitations": LOOP_DRIFT_LIMITATIONS,
        },
    }


def _trim_dec(value: Decimal | int | None) -> str:
    if value is None:
        return "N/A"
    if type(value) is int:
        return str(value)
    token = format(value, "f")
    return token.rstrip("0").rstrip(".") if "." in token else token


def _pct_rate(rate: Decimal | None) -> str:
    if rate is None:
        return "N/A"
    return f"{rate * Decimal(100):.1f}%"


def _signed_rate_pp(delta: Decimal | None) -> str:
    if delta is None:
        return "N/A"
    val = delta * Decimal(100)
    sign = "+" if val >= 0 else ""
    return f"{sign}{val:.1f}pp"


def _pct_pp(rate_pp: Decimal | None) -> str:
    if rate_pp is None:
        return "N/A"
    return f"{rate_pp:.1f}%"


def _signed_pp(delta_pp: Decimal | None) -> str:
    if delta_pp is None:
        return "N/A"
    sign = "+" if delta_pp >= 0 else ""
    return f"{sign}{delta_pp:.1f}pp"


def _tpp_str(val: Decimal | None) -> str:
    if val is None:
        return "unbounded"
    return f"{val:.1f}"


def render_text(report: dict[str, Any]) -> str:
    """Render concise deterministic plain-text CLI summary."""
    status = report["status"].upper()
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    deltas = s["deltas"]
    th = report["thresholds"]

    lines = [
        f"EdgeEval-Bench loop-drift v{report['tool_version']} | STATUS: {status} (exit {report['exit_code']})",
        f"Candidate: {report['inputs']['candidate']['path']} "
        f"({cand['total_trajectories']} trajectories, {cand['total_turns']} turns, tokens={cand['token_source_summary']})",
    ]
    if base is not None and report["inputs"]["baseline"] is not None:
        lines.append(
            f"Baseline:  {report['inputs']['baseline']['path']} "
            f"({base['total_trajectories']} trajectories, {base['total_turns']} turns, tokens={base['token_source_summary']})"
        )

    active_limits: list[str] = []
    if th["max_thrash_rate"] is not None:
        active_limits.append(f"max_thrash={_pct_rate(th['max_thrash_rate'])}")
    if th["max_consecutive_noops"] is not None:
        active_limits.append(f"max_noops={th['max_consecutive_noops']}")
    if th["max_late_drop_pp"] is not None:
        active_limits.append(f"max_late_drop={_trim_dec(th['max_late_drop_pp'])}pp")
    if th["max_error_blind_retries"] is not None:
        active_limits.append(f"max_blind_retries={th['max_error_blind_retries']}")
    if th["max_housekeeping_ratio"] is not None:
        active_limits.append(f"max_housekeeping={_pct_rate(th['max_housekeeping_ratio'])}")
    if th["max_tokens_per_progress"] is not None:
        active_limits.append(f"max_tok_per_step={_trim_dec(th['max_tokens_per_progress'])}")
    if th["min_late_turns"] is not None:
        active_limits.append(f"min_late_turns={th['min_late_turns']}")
    lines.append(f"Limits:    {', '.join(active_limits)} ({th['threshold_mode']})")

    gv = s["gate_violation_counts"]
    cc = cand["rule_case_counts"]
    lines.append(
        "Rules:     "
        + " | ".join(f"{code}={cc[code]} traj ({gv[code]} gate)" for code in RULE_CODES)
    )

    lines.append("")
    lines.append("Multi-Turn Loop Metrics:")
    if base is not None and deltas is not None:
        lines.append("  Metric                        Baseline            Candidate           Delta")
        b_tr = f"{_pct_rate(base['repeat_thrash_rate'])} (max {base['max_consecutive_noops']})"
        c_tr = f"{_pct_rate(cand['repeat_thrash_rate'])} (max {cand['max_consecutive_noops']})"
        lines.append(
            f"  Repeat thrash (LD101)         {b_tr:<19} {c_tr:<19} {_signed_rate_pp(deltas['repeat_thrash_rate_delta'])}"
        )
        b_ld = (
            f"{_pct_pp(base['early_schema_valid_rate_pp'])}->{_pct_pp(base['late_schema_valid_rate_pp'])}"
        )
        c_ld = (
            f"{_pct_pp(cand['early_schema_valid_rate_pp'])}->{_pct_pp(cand['late_schema_valid_rate_pp'])}"
        )
        lines.append(
            f"  Early->Late schema (LD201)    {b_ld:<19} {c_ld:<19} {_signed_pp(deltas['late_turn_schema_drop_delta_pp'])}"
        )
        b_br = f"{base['error_blind_retry_count']} ({_pct_rate(base['error_blind_retry_rate'])})"
        c_br = f"{cand['error_blind_retry_count']} ({_pct_rate(cand['error_blind_retry_rate'])})"
        lines.append(
            f"  Error-blind retries (LD301)   {b_br:<19} {c_br:<19} {deltas['error_blind_retry_count_delta']:+d}"
        )
        b_hk = _pct_rate(base["housekeeping_token_ratio"])
        c_hk = _pct_rate(cand["housekeeping_token_ratio"])
        lines.append(
            f"  Housekeeping ratio (LD401)    {b_hk:<19} {c_hk:<19} {_signed_rate_pp(deltas['housekeeping_token_ratio_delta'])}"
        )
        b_tpp = _tpp_str(base["tokens_per_progress_step"])
        c_tpp = _tpp_str(cand["tokens_per_progress_step"])
        mult_s = (
            f"{deltas['tokens_per_progress_step_multiplier']:.2f}x"
            if deltas["tokens_per_progress_step_multiplier"] is not None
            else "N/A"
        )
        lines.append(f"  Tokens/progress step (LD401)  {b_tpp:<19} {c_tpp:<19} {mult_s}")
    else:
        lines.append("  Metric                        Candidate")
        lines.append(
            f"  Repeat thrash (LD101)         {_pct_rate(cand['repeat_thrash_rate'])} "
            f"(max_consecutive_noops={cand['max_consecutive_noops']})"
        )
        lines.append(
            f"  Early->Late schema (LD201)    {_pct_pp(cand['early_schema_valid_rate_pp'])} -> "
            f"{_pct_pp(cand['late_schema_valid_rate_pp'])} (drop={_trim_dec(cand['late_turn_schema_drop_pp'])}pp)"
        )
        lines.append(
            f"  Error-blind retries (LD301)   {cand['error_blind_retry_count']} "
            f"({_pct_rate(cand['error_blind_retry_rate'])})"
        )
        lines.append(
            f"  Housekeeping ratio (LD401)    {_pct_rate(cand['housekeeping_token_ratio'])} "
            f"({cand['housekeeping_tokens']}/{cand['total_tokens']} tok)"
        )
        lines.append(f"  Tokens/progress step (LD401)  {_tpp_str(cand['tokens_per_progress_step'])}")

    if report["gate_findings"]:
        lines.append("")
        lines.append("Gate Violations:")
        for gf in report["gate_findings"]:
            lines.append(f"  [{gf['rule']}] {gf['message']}")

    if report["insufficient_findings"]:
        lines.append("")
        lines.append("Insufficient Data:")
        for inf in report["insufficient_findings"]:
            lines.append(f"  [{inf['rule']}] {inf['message']}")

    flagged = [t for t in report["trajectories"] if not t["passed"]]
    if flagged:
        lines.append("")
        lines.append("Flagged Trajectories:")
        for t in flagged:
            for f in t["findings"][:4]:
                lines.append(f"  [{f['rule']}] {t['case_id']} turn {f['turn']}: {f['message']}")
            if len(t["findings"]) > 4:
                lines.append(f"  ... ({len(t['findings']) - 4} additional finding(s) in {t['case_id']})")

    return "\n".join(lines) + "\n"


def render_markdown(report: dict[str, Any]) -> str:
    """Render deterministic GitHub-Flavored Markdown report."""
    status = report["status"].upper()
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    deltas = s["deltas"]
    th = report["thresholds"]

    lines = [
        f"# EdgeEval-Bench `loop-drift` Report — **{status}**",
        "",
        f"- **Exit code**: `{report['exit_code']}`",
        f"- **Mode**: `{report['mode']}` (`thresholds={th['threshold_mode']}`)",
        f"- **Candidate**: `{report['inputs']['candidate']['path']}` (`{cand['total_trajectories']}` trajectories, `{cand['total_turns']}` turns, tokens: `{cand['token_source_summary']}`)",
    ]
    if base is not None and report["inputs"]["baseline"] is not None:
        lines.append(
            f"- **Baseline**: `{report['inputs']['baseline']['path']}` (`{base['total_trajectories']}` trajectories, `{base['total_turns']}` turns, tokens: `{base['token_source_summary']}`)"
        )

    lines.extend(["", "## Summary Metrics", ""])
    if base is not None and deltas is not None:
        lines.extend(["| Metric | Baseline | Candidate | Delta |", "|---|---:|---:|---:|"])
        lines.append(
            f"| Repeat thrash rate (`LD101`) | {_pct_rate(base['repeat_thrash_rate'])} (max {base['max_consecutive_noops']}) "
            f"| {_pct_rate(cand['repeat_thrash_rate'])} (max {cand['max_consecutive_noops']}) | {_signed_rate_pp(deltas['repeat_thrash_rate_delta'])} |"
        )
        lines.append(
            f"| Early vs Late schema valid (`LD201`) | {_pct_pp(base['early_schema_valid_rate_pp'])} -> {_pct_pp(base['late_schema_valid_rate_pp'])} "
            f"| {_pct_pp(cand['early_schema_valid_rate_pp'])} -> {_pct_pp(cand['late_schema_valid_rate_pp'])} | {_signed_pp(deltas['late_turn_schema_drop_delta_pp'])} |"
        )
        lines.append(
            f"| Error-blind retries (`LD301`) | {base['error_blind_retry_count']} ({_pct_rate(base['error_blind_retry_rate'])}) "
            f"| {cand['error_blind_retry_count']} ({_pct_rate(cand['error_blind_retry_rate'])}) | {deltas['error_blind_retry_count_delta']:+d} |"
        )
        lines.append(
            f"| Housekeeping token ratio (`LD401`) | {_pct_rate(base['housekeeping_token_ratio'])} "
            f"| {_pct_rate(cand['housekeeping_token_ratio'])} | {_signed_rate_pp(deltas['housekeeping_token_ratio_delta'])} |"
        )
        mult_s = (
            f"{deltas['tokens_per_progress_step_multiplier']:.2f}x"
            if deltas["tokens_per_progress_step_multiplier"] is not None
            else "N/A"
        )
        lines.append(
            f"| Tokens per progress step (`LD401`) | {_tpp_str(base['tokens_per_progress_step'])} "
            f"| {_tpp_str(cand['tokens_per_progress_step'])} | {mult_s} |"
        )
    else:
        lines.extend(["| Metric | Candidate |", "|---|---:|"])
        lines.append(
            f"| Repeat thrash rate (`LD101`) | {_pct_rate(cand['repeat_thrash_rate'])} (max_consecutive_noops=`{cand['max_consecutive_noops']}`) |"
        )
        lines.append(
            f"| Early vs Late schema valid (`LD201`) | {_pct_pp(cand['early_schema_valid_rate_pp'])} -> {_pct_pp(cand['late_schema_valid_rate_pp'])} (drop `{_trim_dec(cand['late_turn_schema_drop_pp'])}pp`) |"
        )
        lines.append(
            f"| Error-blind retries (`LD301`) | {cand['error_blind_retry_count']} ({_pct_rate(cand['error_blind_retry_rate'])}) |"
        )
        lines.append(f"| Housekeeping token ratio (`LD401`) | {_pct_rate(cand['housekeeping_token_ratio'])} |")
        lines.append(f"| Tokens per progress step (`LD401`) | {_tpp_str(cand['tokens_per_progress_step'])} |")

    lines.extend(["", "## Rule Summary (LD101–LD401)", "", "| Rule | Description | Flagged Trajectories | Gate Violations |", "|---|---|---:|---:|"])
    for code in RULE_CODES:
        lines.append(
            f"| `{code}` | {RULE_DESCRIPTIONS[code]} | {cand['rule_case_counts'][code]} | {s['gate_violation_counts'][code]} |"
        )

    if report["gate_findings"]:
        lines.extend(["", "## Gate Violations", ""])
        for gf in report["gate_findings"]:
            lines.append(f"- **`{gf['rule']}`** (`{gf['reason']}`): {gf['message']}")

    if report["insufficient_findings"]:
        lines.extend(["", "## Insufficient Data", ""])
        for inf in report["insufficient_findings"]:
            lines.append(f"- **`{inf['rule']}`** (`{inf['reason']}`): {inf['message']}")

    lines.extend([
        "",
        "## Per-Trajectory Breakdown",
        "",
        "| Case ID | Turns | Thrash Rate | Max No-Ops | Early->Late Schema | Blind Retries | Housekeeping | Tok/Step | Rules |",
        "|---|---:|---:|---:|---|---:|---:|---:|---|",
    ])
    for t in report["trajectories"]:
        rules_cell = ", ".join(t["rules_triggered"]) if t["rules_triggered"] else "OK"
        lines.append(
            f"| `{t['case_id']}` | {t['total_turns']} | {_pct_rate(t['repeat_thrash_rate'])} | "
            f"{t['max_consecutive_noops']} | {_pct_pp(t['early_schema_valid_rate_pp'])} -> {_pct_pp(t['late_schema_valid_rate_pp'])} | "
            f"{t['error_blind_retry_count']} | {_pct_rate(t['housekeeping_token_ratio'])} | "
            f"{_tpp_str(t['tokens_per_progress_step'])} | `{rules_cell}` |"
        )

    flagged_trajs = [t for t in report["trajectories"] if not t["passed"]]
    if flagged_trajs:
        lines.extend(["", "## Flagged Trajectory Findings", "", "| Case ID | Turn | Rule | Message |", "|---|---:|---|---|"])
        for t in flagged_trajs:
            for f in t["findings"]:
                msg = f["message"].replace("|", "\\|")
                lines.append(f"| `{t['case_id']}` | {f['turn']} | `{f['rule']}` | {msg} |")

    lines.extend([
        "",
        "---",
        "",
        "*Offline unverified multi-turn trajectory audit; zero network calls or model execution.*",
    ])
    return "\n".join(lines) + "\n"


def _esc(value: Any) -> str:
    text = value if isinstance(value, str) else report_json(value)
    return html.escape(text, quote=True).encode("utf-8", "xmlcharrefreplace").decode("utf-8")


def _html_table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<div class='table-wrap'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def _render_timeline_svg(report: dict[str, Any]) -> str:
    """Render zero-script inline pure-SVG Multi-Turn Loop Collapse Timeline."""
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    gv = s["gate_violation_counts"]

    cand_tl = cand["turn_timeline"]
    base_tl = base["turn_timeline"] if base is not None else []
    all_turns = sorted({pt["turn"] for pt in cand_tl} | {pt["turn"] for pt in base_tl})
    if not all_turns:
        all_turns = [1]
    cand_by_t = {pt["turn"]: pt for pt in cand_tl}
    base_by_t = {pt["turn"]: pt for pt in base_tl}

    w, h = 920.0, 320.0
    x_left, x_right = 68.0, 886.0
    y_top, y_bot = 68.0, 232.0
    plot_w = x_right - x_left
    plot_h = y_bot - y_top
    n_t = len(all_turns)

    def x_for_idx(idx: int) -> float:
        if n_t == 1:
            return (x_left + x_right) / 2.0
        return x_left + (plot_w * idx) / (n_t - 1)

    def y_for_pct(pct: float) -> float:
        clamped = max(0.0, min(100.0, pct))
        return y_bot - (clamped / 100.0) * plot_h

    parts: list[str] = [
        "<div class='svg-wrap'>",
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 920 320' width='100%' role='img' aria-label='Multi-Turn Loop Collapse Timeline'>",
        "<title>EdgeEval-Bench Multi-Turn Loop Collapse Timeline</title>",
        "<desc>Pure SVG timeline showing early (turns 1-3) vs late (turns 4+) schema validity degradation and thrash/error-blind spikes.</desc>",
        f"<rect width='{w:.0f}' height='{h:.0f}' rx='12' fill='#020617'/>",
        "<text x='24' y='34' font-family='system-ui,sans-serif' font-size='15' font-weight='700' fill='#f8fafc'>Multi-Turn Loop Collapse Timeline (Early Turns 1-3 vs Late Turns 4+)</text>",
    ]

    # Rule status pills on top right
    pill_x = 576.0
    for code in RULE_CODES:
        failed = gv[code] > 0
        bg = "#7f1d1d" if failed else "#14532d"
        fg = "#fecaca" if failed else "#bbf7d0"
        parts.append(f"<rect x='{pill_x:.1f}' y='18' width='76' height='22' rx='6' fill='{bg}'/>")
        parts.append(
            f"<text x='{pill_x + 38:.1f}' y='33' text-anchor='middle' font-family='ui-monospace,monospace' font-size='10.5' font-weight='700' fill='{fg}'>{_esc(code + ('!' if failed else ' OK'))}</text>"
        )
        pill_x += 82.0

    # Shaded early vs late phase regions
    split_idx = next((i for i, t in enumerate(all_turns) if t >= 4), None)
    if split_idx is not None and split_idx > 0:
        x_split = (x_for_idx(split_idx - 1) + x_for_idx(split_idx)) / 2.0
    elif split_idx == 0:
        x_split = x_left
    else:
        x_split = x_right

    if x_split > x_left:
        parts.append(f"<rect x='{x_left:.1f}' y='{y_top:.1f}' width='{x_split - x_left:.1f}' height='{plot_h:.1f}' fill='#0f172a'/>")
        parts.append(
            f"<text x='{(x_left + x_split) / 2:.1f}' y='{y_top + 16:.1f}' text-anchor='middle' font-family='system-ui,sans-serif' font-size='11' fill='#94a3b8'>Early Turns (1-3)</text>"
        )
    if x_right > x_split:
        parts.append(f"<rect x='{x_split:.1f}' y='{y_top:.1f}' width='{x_right - x_split:.1f}' height='{plot_h:.1f}' fill='#1e1b2e'/>")
        parts.append(
            f"<text x='{(x_split + x_right) / 2:.1f}' y='{y_top + 16:.1f}' text-anchor='middle' font-family='system-ui,sans-serif' font-size='11' fill='#fda4af'>Late Turns (4+ Collapse Zone)</text>"
        )
        parts.append(
            f"<line x1='{x_split:.1f}' y1='{y_top:.1f}' x2='{x_split:.1f}' y2='{y_bot:.1f}' stroke='#f59e0b' stroke-width='1.5' stroke-dasharray='5,4'/>"
        )

    # Horizontal gridlines (0%, 25%, 50%, 75%, 100%)
    for pct in (0, 25, 50, 75, 100):
        y = y_for_pct(float(pct))
        parts.append(
            f"<line x1='{x_left:.1f}' y1='{y:.1f}' x2='{x_right:.1f}' y2='{y:.1f}' stroke='#1e293b' stroke-width='1'/>"
        )
        parts.append(
            f"<text x='{x_left - 8:.1f}' y='{y + 4:.1f}' text-anchor='end' font-family='ui-monospace,monospace' font-size='10.5' fill='#94a3b8'>{pct}%</text>"
        )

    # Thrash & Error-Blind spike bars at each turn
    bar_w = max(10.0, min(28.0, (plot_w / max(n_t, 1)) * 0.34))
    for idx, tnum in enumerate(all_turns):
        cx = x_for_idx(idx)
        pt = cand_by_t.get(tnum)
        if pt is not None:
            thr_pct = float(pt["thrash_rate_pp"])
            if thr_pct > 0:
                bh = max(4.0, (thr_pct / 100.0) * plot_h)
                parts.append(
                    f"<rect x='{cx - bar_w / 2:.1f}' y='{y_bot - bh:.1f}' width='{bar_w:.1f}' height='{bh:.1f}' rx='3' fill='#f97316' fill-opacity='0.45'/>"
                )
            if pt["error_blind_retries"] > 0:
                parts.append(
                    f"<circle cx='{cx:.1f}' cy='{y_bot - 10:.1f}' r='5.5' fill='#ef4444' stroke='#fecaca' stroke-width='1.2'/>"
                )
                parts.append(
                    f"<text x='{cx:.1f}' y='{y_bot - 19:.1f}' text-anchor='middle' font-family='ui-monospace,monospace' font-size='9.5' font-weight='700' fill='#fca5a5'>E:{pt['error_blind_retries']}</text>"
                )
        parts.append(
            f"<text x='{cx:.1f}' y='{y_bot + 18:.1f}' text-anchor='middle' font-family='ui-monospace,monospace' font-size='11' fill='#cbd5e1'>T{tnum}</text>"
        )

    # Baseline schema validity curve (blue dashed)
    if base_tl:
        b_pts: list[tuple[float, float, float]] = []
        for idx, tnum in enumerate(all_turns):
            pt = base_by_t.get(tnum)
            if pt is not None and pt["schema_valid_rate_pp"] is not None:
                val = float(pt["schema_valid_rate_pp"])
                b_pts.append((x_for_idx(idx), y_for_pct(val), val))
        if len(b_pts) >= 2:
            poly = " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in b_pts)
            parts.append(
                f"<polyline fill='none' stroke='#38bdf8' stroke-width='2.4' stroke-dasharray='6,4' points='{poly}'/>"
            )
        for x, y, _ in b_pts:
            parts.append(f"<circle cx='{x:.1f}' cy='{y:.1f}' r='3.5' fill='#38bdf8'/>")

    # Candidate schema validity curve (red if LD201 failed else green)
    cand_col = "#f43f5e" if (gv["LD201"] > 0 or report["status"] == "fail") else "#22c55e"
    c_pts: list[tuple[float, float, float]] = []
    for idx, tnum in enumerate(all_turns):
        pt = cand_by_t.get(tnum)
        if pt is not None and pt["schema_valid_rate_pp"] is not None:
            val = float(pt["schema_valid_rate_pp"])
            c_pts.append((x_for_idx(idx), y_for_pct(val), val))
    if len(c_pts) >= 2:
        poly = " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in c_pts)
        parts.append(f"<polyline fill='none' stroke='{cand_col}' stroke-width='3' points='{poly}'/>")
    for x, y, val in c_pts:
        parts.append(f"<circle cx='{x:.1f}' cy='{y:.1f}' r='4.2' fill='{cand_col}' stroke='#020617' stroke-width='1.2'/>")
        parts.append(
            f"<text x='{x:.1f}' y='{max(y_top + 12, y - 9):.1f}' text-anchor='middle' font-family='ui-monospace,monospace' font-size='10' font-weight='700' fill='#f8fafc'>{val:.0f}%</text>"
        )

    # Legend bar
    ly = 278.0
    parts.extend([
        f"<line x1='28' y1='{ly:.1f}' x2='52' y2='{ly:.1f}' stroke='{cand_col}' stroke-width='3'/>",
        f"<text x='58' y='{ly + 4:.1f}' font-family='system-ui,sans-serif' font-size='11.5' fill='#e2e8f0'>Candidate Schema Valid %</text>",
        f"<line x1='224' y1='{ly:.1f}' x2='248' y2='{ly:.1f}' stroke='#38bdf8' stroke-width='2.4' stroke-dasharray='6,4'/>",
        f"<text x='254' y='{ly + 4:.1f}' font-family='system-ui,sans-serif' font-size='11.5' fill='#e2e8f0'>Baseline Schema Valid %</text>",
        f"<rect x='420' y='{ly - 6:.1f}' width='14' height='12' rx='2' fill='#f97316' fill-opacity='0.65'/>",
        f"<text x='440' y='{ly + 4:.1f}' font-family='system-ui,sans-serif' font-size='11.5' fill='#e2e8f0'>LD101 Thrash Spike %</text>",
        f"<circle cx='596' cy='{ly:.1f}' r='5' fill='#ef4444' stroke='#fecaca' stroke-width='1.1'/>",
        f"<text x='608' y='{ly + 4:.1f}' font-family='system-ui,sans-serif' font-size='11.5' fill='#e2e8f0'>LD301 Error-Blind Retries (E:n)</text>",
        f"<text x='28' y='304' font-family='ui-monospace,monospace' font-size='10.5' fill='#94a3b8'>Housekeeping waste: {_esc(_pct_rate(cand['housekeeping_token_ratio']))} · Tokens/progress: {_esc(_tpp_str(cand['tokens_per_progress_step']))} · Repeat thrash: {_esc(_pct_rate(cand['repeat_thrash_rate']))} (max no-ops: {_esc(cand['max_consecutive_noops'])})</text>",
        "</svg></div>",
    ])
    return "".join(parts)


def render_html(report: dict[str, Any]) -> str:
    """Render zero-script, CSP-hardened, XSS-escaped static HTML report with inline SVG timeline."""
    status = report["status"].upper()
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    deltas = s["deltas"]
    banner_cls = "pass" if report["status"] == "pass" else ("warning" if report["status"] == "insufficient_data" else "fail")

    summary_line = (
        f"Candidate: thrash={_esc(_pct_rate(cand['repeat_thrash_rate']))} (max no-ops={_esc(cand['max_consecutive_noops'])}), "
        f"early->late schema={_esc(_pct_pp(cand['early_schema_valid_rate_pp']))}->{_esc(_pct_pp(cand['late_schema_valid_rate_pp']))}, "
        f"error-blind retries={_esc(cand['error_blind_retry_count'])}, "
        f"housekeeping={_esc(_pct_rate(cand['housekeeping_token_ratio']))}, "
        f"tokens/step={_esc(_tpp_str(cand['tokens_per_progress_step']))}"
    )
    if base is not None and deltas is not None:
        blind_delta_str = f"{deltas['error_blind_retry_count_delta']:+d}"
        summary_line += (
            f" · Delta vs baseline: thrash {_esc(_signed_rate_pp(deltas['repeat_thrash_rate_delta']))}, "
            f"late drop {_esc(_signed_pp(deltas['late_turn_schema_drop_delta_pp']))}, "
            f"blind retries {_esc(blind_delta_str)}"
        )

    sections = [
        "<h1>EdgeEval-Bench · Multi-Turn Agent Loop Drift Gate</h1>",
        f"<p class='subtitle'>Offline deterministic loop-drift report · v{_esc(report['tool_version'])} · Report v1</p>",
        f"<div class='banner {banner_cls}'><strong>STATUS: {_esc(status)} (exit {_esc(report['exit_code'])})</strong><br>{summary_line}</div>",
        "<div class='banner warning'><strong>unverified · offline multi-turn trajectory audit</strong><br>"
        "Input traces, hashes, and token counts are unverified; host paths and secret tokens are redacted.</div>",
        "<h2>Multi-Turn Loop Collapse Timeline</h2>",
        _render_timeline_svg(report),
    ]

    sections.append("<h2>Inputs &amp; Token Accounting</h2>")
    input_rows = [
        [
            _esc("candidate"),
            _esc(report["inputs"]["candidate"]["path"]),
            _esc(cand["total_trajectories"]),
            _esc(cand["total_turns"]),
            _esc(cand["token_source_summary"]),
            _esc(report["inputs"]["candidate"]["sha256"]),
        ]
    ]
    if base is not None and report["inputs"]["baseline"] is not None:
        input_rows.insert(
            0,
            [
                _esc("baseline"),
                _esc(report["inputs"]["baseline"]["path"]),
                _esc(base["total_trajectories"]),
                _esc(base["total_turns"]),
                _esc(base["token_source_summary"]),
                _esc(report["inputs"]["baseline"]["sha256"]),
            ],
        )
    sections.append(_html_table(["Side", "Path", "Trajectories", "Turns", "Tokens", "SHA-256"], input_rows))

    sections.append("<h2>Rule Summary (LD101–LD401)</h2>")
    rule_rows = [
        [
            _esc(code),
            _esc(RULE_DESCRIPTIONS[code]),
            _esc(cand["rule_case_counts"][code]),
            _esc(s["gate_violation_counts"][code]),
        ]
        for code in RULE_CODES
    ]
    sections.append(_html_table(["Rule", "Description", "Flagged Trajectories", "Gate Violations"], rule_rows))

    if report["gate_findings"]:
        sections.append("<h2>Gate Violations</h2>")
        sections.append(
            _html_table(
                ["Rule", "Reason", "Observed", "Limit", "Message"],
                [
                    [
                        _esc(g["rule"]),
                        _esc(g["reason"]),
                        _esc(g["observed"] if g["observed"] is not None else "unbounded"),
                        _esc(g["limit"]),
                        _esc(g["message"]),
                    ]
                    for g in report["gate_findings"]
                ],
            )
        )

    if report["insufficient_findings"]:
        sections.append("<h2>Insufficient Data</h2>")
        sections.append(
            _html_table(
                ["Rule", "Reason", "Observed", "Required", "Message"],
                [
                    [_esc(i["rule"]), _esc(i["reason"]), _esc(i["observed"]), _esc(i["limit"]), _esc(i["message"])]
                    for i in report["insufficient_findings"]
                ],
            )
        )

    sections.append("<h2>Per-Trajectory Breakdown</h2>")
    traj_rows: list[list[str]] = []
    for t in report["trajectories"]:
        msgs = "; ".join(f"[{f['rule']}] T{f['turn']}: {f['message']}" for f in t["findings"]) if t["findings"] else "OK"
        traj_rows.append([
            _esc(t["case_id"]),
            _esc(t["total_turns"]),
            _esc(_pct_rate(t["repeat_thrash_rate"])),
            _esc(t["max_consecutive_noops"]),
            _esc(f"{_pct_pp(t['early_schema_valid_rate_pp'])} -> {_pct_pp(t['late_schema_valid_rate_pp'])}"),
            _esc(t["error_blind_retry_count"]),
            _esc(_pct_rate(t["housekeeping_token_ratio"])),
            _esc(_tpp_str(t["tokens_per_progress_step"])),
            _esc(", ".join(t["rules_triggered"]) if t["rules_triggered"] else "PASS"),
            _esc(msgs),
        ])
    sections.append(
        _html_table(
            [
                "Case ID",
                "Turns",
                "Thrash Rate",
                "Max No-Ops",
                "Early->Late Schema",
                "Blind Retries",
                "Housekeeping",
                "Tok/Step",
                "Status / Rules",
                "Details",
            ],
            traj_rows,
        )
    )

    sections.append("<footer>" + "<br>".join(_esc(item) for item in report["provenance"]["limitations"]) + "</footer>")

    return (
        "<!doctype html>\n"
        "<html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>\n"
        f'<meta http-equiv="Content-Security-Policy" content="{LOOP_DRIFT_CSP}">\n'
        "<title>EdgeEval-Bench · Loop-Drift Report</title><style>\n"
        "*{box-sizing:border-box}body{margin:0;background:#f2f5f8;color:#192536;font:15px/1.6 system-ui,sans-serif}\n"
        "main{max-width:1320px;margin:32px auto;padding:28px;background:#fff;border:1px solid #d5dfe9;border-radius:12px}\n"
        "h1{font-size:30px;margin:0}h2{font-size:20px;margin-top:28px;border-bottom:2px solid #dce6ee;padding-bottom:6px}\n"
        ".subtitle{color:#526477;margin-top:4px}.banner{padding:14px 18px;border-radius:8px;margin:14px 0}\n"
        ".pass{background:#dcfce7;border-left:5px solid #15803d}.fail{background:#fee2e2;border-left:5px solid #dc2626}\n"
        ".warning{background:#fff0d7;border-left:5px solid #ac6500}\n"
        ".svg-wrap{margin:14px 0;max-width:960px}\n"
        ".table-wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}\n"
        "td,th{text-align:left;padding:9px;border:1px solid #dce3eb;vertical-align:top;overflow-wrap:anywhere}\n"
        "th{background:#eaf0f6}tbody tr:nth-child(even){background:#f7f9fb}\n"
        "footer{margin-top:28px;border-top:1px solid #dce3eb;padding-top:16px;color:#526477;font-size:13px}\n"
        "</style></head><body><main>" + "".join(sections) + "</main></body></html>\n"
    )


def format_report(report: dict[str, Any], fmt: str) -> str:
    """Format a loop-drift report in text, json, markdown, or html."""
    if fmt == "text":
        return render_text(report)
    if fmt == "json":
        return report_json(report) + "\n"
    if fmt == "markdown":
        return render_markdown(report)
    if fmt == "html":
        return render_html(report)
    reject("E_ARGUMENT", f"Unsupported format {fmt!r}; expected one of {', '.join(VALID_FORMATS)}", "format")
    raise AssertionError("unreachable")
