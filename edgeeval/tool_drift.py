"""Offline deterministic Tool-Calling JSON Schema & cross-quant/context drift gate."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
import hashlib
import html
import json
import os
from pathlib import Path
import re
from typing import Any

from . import __version__
from .core import (
    MAX_BYTES,
    EdgeEvalError,
    _number,
    exact_equal,
    parse_strict_json,
    reject,
    rounded,
)
from .report import CSP, report_json

MAX_CASES = 10_000
VALID_SCHEMA_TYPES = frozenset({"object", "string", "integer", "number", "boolean", "array", "null"})
VALID_FORMATS = ("text", "json", "markdown", "html")

RULE_DESCRIPTIONS = {
    "TD101": "Raw JSON tool call leaked in assistant text",
    "TD102": "Unclosed or malformed tool-call tag or JSON arguments",
    "TD103": "Tool arguments failed JSON Schema validation",
    "TD104": "Hallucinated, wrong, or missing tool call",
    "TD201": "Pass-rate below minimum threshold or cross-quant/context drift exceeded",
}

TOOL_DRIFT_LIMITATIONS = [
    "Offline trace audit only; all input traces and labels are unverified.",
    "Validates JSON Schema subset (type, required, properties, enum, minimum/maximum, additionalProperties) and structural tool-call emission.",
    "Does not execute tools, score semantic intent, or certify device/runtime hardware claims.",
]

_TAG_NAMES = ("tool_call", "function_call", "tool_use")
_FENCE_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_UNCLOSED_JSON_FENCE_RE = re.compile(r"```json\b", re.IGNORECASE)
_TOOL_JSON_KEYS = frozenset({"name", "function", "tool", "tool_name", "arguments", "parameters"})

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}\b"), "<REDACTED_SECRET>"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "<REDACTED_SECRET>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "<REDACTED_SECRET>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<REDACTED_SECRET>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "<REDACTED_SECRET>"),
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"), "<REDACTED_SECRET>"),
    (re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1<REDACTED_SECRET>"),
    (
        re.compile(
            r"(?i)(\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|secret[_-]?key|password)\s*[:=]\s*[\"']?)"
            r"[A-Za-z0-9._~+/=-]{12,}"
        ),
        r"\1<REDACTED_SECRET>",
    ),
)

_GENERIC_HOME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)[A-Za-z]:\\Users\\[^\\/\s\"'<>|]+"),
    re.compile(r"(?i)[A-Za-z]:/Users/[^\\/\s\"'<>|]+"),
    re.compile(r"/Users/[^/\s\"'<>|]+"),
    re.compile(r"/home/[^/\s\"'<>|]+"),
)


def _current_home_variants() -> tuple[str, ...]:
    variants: list[str] = []
    for candidate in (os.path.expanduser("~"), str(Path.home())):
        if not candidate or candidate == "~":
            continue
        norm = candidate.rstrip("\\/")
        if not norm:
            continue
        for form in (norm, norm.replace("\\", "/"), norm.replace("/", "\\")):
            if form and form not in variants:
                variants.append(form)
    variants.sort(key=len, reverse=True)
    return tuple(variants)


def redact_text(text: str) -> str:
    """Redact host home paths (<USER_HOME>) and common secret tokens (<REDACTED_SECRET>)."""
    if not isinstance(text, str) or not text:
        return text
    result = text
    for home in _current_home_variants():
        result = re.sub(re.escape(home), "<USER_HOME>", result, flags=re.IGNORECASE if os.name == "nt" else 0)
    for pattern in _GENERIC_HOME_PATTERNS:
        result = pattern.sub("<USER_HOME>", result)
    for pattern, repl in _SECRET_PATTERNS:
        result = pattern.sub(repl, result)
    return result


def redact_path(path: str | Path) -> str:
    """Return a clean, host-safe display path without personal home directories."""
    raw_str = str(path)
    try:
        p = Path(path)
        cwd = Path.cwd().resolve()
        if not p.is_symlink():
            resolved = p.resolve()
            if resolved.is_relative_to(cwd):
                rel = resolved.relative_to(cwd).as_posix()
                return rel if rel else "."
    except (OSError, RuntimeError, ValueError):
        pass
    cleaned = redact_text(raw_str).replace("\\", "/")
    # Also collapse non-home Windows drive prefixes when absolute outside cwd, preserving leaf context.
    if re.match(r"^[A-Za-z]:/", cleaned) and "<USER_HOME>" not in cleaned:
        parts = [part for part in cleaned.split("/") if part]
        if len(parts) >= 2:
            return "<HOST_PATH>/" + "/".join(parts[-2:])
    return cleaned


def parse_rate_arg(token: str, option: str) -> Decimal:
    """Parse a bounded decimal probability/rate in [0, 1]."""
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", token, re.ASCII) is None:
        reject("E_ARGUMENT", f"--{option} must be a finite JSON number in [0, 1]", option.replace("-", "_"))
    value = Decimal(_number(token))
    if not Decimal(0) <= value <= Decimal(1):
        reject("E_ARGUMENT", f"--{option} must be between 0 and 1", option.replace("-", "_"))
    return value


def _read_regular_file_bytes(path: str | Path, label: str) -> tuple[bytes, str, str]:
    """Read a regular non-symlink file with bounded size; return (raw, display_path, sha256)."""
    display = redact_path(path)
    p = Path(path)
    if p.is_symlink():
        reject("E_SYMLINK", f"Refusing symlink input for {label}", display)
    if not p.exists():
        reject("E_IO", f"Input file does not exist for {label}", display)
    if not p.is_file():
        reject("E_IO", f"Input path is not a regular file for {label}", display)
    try:
        with p.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except OSError as exc:
        reject("E_IO", redact_text(str(exc)), display)
    if len(raw) > MAX_BYTES:
        reject("E_LIMIT", f"Input exceeds 16 MiB for {label}", display)
    return raw, display, hashlib.sha256(raw).hexdigest()


def _validate_schema_node(node: Any, path: str, depth: int = 0) -> None:
    if depth > 24:
        reject("E_LIMIT", "Schema nesting depth exceeds limit", path)
    if not isinstance(node, dict):
        reject("E_SCHEMA", "Schema node must be an object", path)
    if "type" in node:
        t = node["type"]
        if isinstance(t, str):
            if t not in VALID_SCHEMA_TYPES:
                reject("E_SCHEMA", f"Unsupported schema type {t!r}", path + ".type")
        elif isinstance(t, list) and t and all(isinstance(x, str) and x in VALID_SCHEMA_TYPES for x in t):
            pass
        else:
            reject("E_SCHEMA", "Schema type must be a valid JSON Schema type or non-empty list of types", path + ".type")
    if "required" in node:
        req = node["required"]
        if not isinstance(req, list) or any(not isinstance(k, str) or not k for k in req):
            reject("E_SCHEMA", "required must be an array of non-empty strings", path + ".required")
    if "properties" in node:
        props = node["properties"]
        if not isinstance(props, dict):
            reject("E_SCHEMA", "properties must be an object", path + ".properties")
        for key, prop_schema in props.items():
            if not isinstance(key, str) or not key:
                reject("E_SCHEMA", "property name must be a non-empty string", path + ".properties")
            _validate_schema_node(prop_schema, f"{path}.properties.{key}", depth + 1)
    if "enum" in node:
        enum_vals = node["enum"]
        if not isinstance(enum_vals, list) or not enum_vals:
            reject("E_SCHEMA", "enum must be a non-empty array", path + ".enum")
    for bound in ("minimum", "maximum"):
        if bound in node:
            val = node[bound]
            if type(val) not in (int, Decimal):
                reject("E_SCHEMA", f"{bound} must be a finite number", f"{path}.{bound}")
    if "minimum" in node and "maximum" in node:
        if Fraction(node["minimum"]) > Fraction(node["maximum"]):
            reject("E_SCHEMA", "minimum cannot exceed maximum", path)
    if "additionalProperties" in node:
        ap = node["additionalProperties"]
        if type(ap) is not bool and not isinstance(ap, dict):
            reject("E_SCHEMA", "additionalProperties must be boolean or schema object", path + ".additionalProperties")
        if isinstance(ap, dict):
            _validate_schema_node(ap, path + ".additionalProperties", depth + 1)
    if "items" in node:
        if not isinstance(node["items"], dict):
            reject("E_SCHEMA", "items must be a schema object", path + ".items")
        _validate_schema_node(node["items"], path + ".items", depth + 1)


def load_tool_schema(path: str | Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Load and validate tool definitions from JSON (--schema)."""
    raw, display, digest = _read_regular_file_bytes(path, "--schema")
    doc = parse_strict_json(raw, display)
    if isinstance(doc, list):
        raw_tools = doc
        suite_name = None
    elif isinstance(doc, dict) and isinstance(doc.get("tools"), list):
        raw_tools = doc["tools"]
        suite_name = doc.get("suite") if isinstance(doc.get("suite"), str) else None
    else:
        reject("E_SCHEMA", "Schema file must be a tool array or an object with a 'tools' array", display)
    if not raw_tools:
        reject("E_SCHEMA", "Tool schema must define at least one tool", display)
    if len(raw_tools) > 1000:
        reject("E_LIMIT", "Tool schema exceeds 1000 tool definitions", display)

    tools: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(raw_tools):
        epath = f"$.tools[{idx}]"
        if not isinstance(entry, dict):
            reject("E_SCHEMA", "Tool entry must be an object", epath)
        if entry.get("type") == "function" and isinstance(entry.get("function"), dict):
            fn = entry["function"]
            epath = f"{epath}.function"
        else:
            fn = entry
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip() or "\0" in name:
            reject("E_SCHEMA", "Tool name must be a nonblank string without NUL", epath + ".name")
        if name in tools:
            reject("E_SCHEMA", f"Duplicate tool definition: {name!r}", epath + ".name")
        params = fn.get("parameters", {"type": "object", "properties": {}})
        _validate_schema_node(params, epath + ".parameters")
        tools[name] = {
            "name": name,
            "description": fn.get("description") if isinstance(fn.get("description"), str) else "",
            "parameters": params,
        }
    info = {
        "path": display,
        "sha256": digest,
        "suite": suite_name,
        "tool_count": len(tools),
        "tool_names": sorted(tools),
    }
    return tools, info


def load_traces_jsonl(path: str | Path, label: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load and validate JSONL trace records with strict bounded JSON per line."""
    raw, display, digest = _read_regular_file_bytes(path, label)
    if raw.startswith(b"\xef\xbb\xbf"):
        reject("E_JSON", "UTF-8 BOM is not permitted", display)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        reject("E_JSON", str(exc), display)

    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        if len(records) >= MAX_CASES:
            reject("E_LIMIT", f"Trace record count exceeds {MAX_CASES}", f"{display}:{line_no}")
        loc = f"{display}:{line_no}"
        obj = parse_strict_json(stripped.encode("utf-8"), loc)
        if not isinstance(obj, dict):
            reject("E_SCHEMA", "Each JSONL trace line must be a JSON object", loc)
        cid = obj.get("case_id")
        if not isinstance(cid, str) or not cid.strip() or "\0" in cid or len(cid) > 128:
            reject("E_SCHEMA", "case_id must be a nonblank string (<= 128 chars) without NUL", f"{loc}.case_id")
        if cid in seen_ids:
            reject("E_DUPLICATE_CASE", f"Duplicate case_id {cid!r}", f"{loc}.case_id")
        seen_ids.add(cid)

        ctx = obj.get("context_tokens")
        if ctx is not None and (type(ctx) is not int or ctx < 0 or ctx > 10_000_000):
            reject("E_SCHEMA", "context_tokens must be a nonnegative integer or null", f"{loc}.context_tokens")

        expected_tool = obj.get("expected_tool")
        if expected_tool is not None and (not isinstance(expected_tool, str) or not expected_tool.strip() or "\0" in expected_tool):
            reject("E_SCHEMA", "expected_tool must be a nonblank string or null", f"{loc}.expected_tool")

        assistant_text = obj.get("assistant_text")
        if assistant_text is not None and not isinstance(assistant_text, str):
            reject("E_SCHEMA", "assistant_text must be a string or null", f"{loc}.assistant_text")
        content = obj.get("content")
        if content is not None and not isinstance(content, str):
            reject("E_SCHEMA", "content must be a string or null", f"{loc}.content")
        effective_text = assistant_text if assistant_text is not None else content

        raw_output = obj.get("raw_output")
        if raw_output is not None and not isinstance(raw_output, str):
            reject("E_SCHEMA", "raw_output must be a string or null", f"{loc}.raw_output")

        tool_calls = obj.get("tool_calls")
        if tool_calls is not None and not isinstance(tool_calls, list):
            reject("E_SCHEMA", "tool_calls must be an array or null", f"{loc}.tool_calls")

        records.append({
            "index": len(records),
            "line": line_no,
            "case_id": cid,
            "context_tokens": ctx,
            "expected_tool": expected_tool,
            "assistant_text": effective_text,
            "tool_calls": tool_calls if tool_calls is not None else [],
            "raw_output": raw_output,
        })

    if not records:
        reject("E_SCHEMA", "JSONL trace file must contain at least one record", display)

    info = {
        "path": display,
        "sha256": digest,
        "case_count": len(records),
    }
    return records, info


def _value_matches_type(value: Any, expected_type: str | list[str]) -> bool:
    if isinstance(expected_type, list):
        return any(_value_matches_type(value, t) for t in expected_type)
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return type(value) is bool
    if expected_type == "integer":
        return type(value) is int
    if expected_type == "number":
        return type(value) in (int, Decimal)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return False


def _type_label(value: Any) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer"
    if isinstance(value, Decimal):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def validate_against_schema(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate a parsed JSON value against the supported JSON Schema subset."""
    errors: list[str] = []
    safe_path = redact_text(path)
    if "type" in schema and not _value_matches_type(value, schema["type"]):
        expected = schema["type"] if isinstance(schema["type"], str) else "|".join(schema["type"])
        errors.append(f"field {safe_path}: expected {expected}, got {_type_label(value)}")
        return errors

    if "enum" in schema:
        if not any(exact_equal(value, allowed) for allowed in schema["enum"]):
            errors.append(f"field {safe_path}: value {redact_text(report_json(value))} not in enum {report_json(schema['enum'])}")

    if type(value) in (int, Decimal):
        if "minimum" in schema and Fraction(value) < Fraction(schema["minimum"]):
            errors.append(f"field {safe_path}: value {value} is below minimum {schema['minimum']}")
        if "maximum" in schema and Fraction(value) > Fraction(schema["maximum"]):
            errors.append(f"field {safe_path}: value {value} exceeds maximum {schema['maximum']}")

    if isinstance(value, dict):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for req_key in schema.get("required") or ():
            if req_key not in value:
                errors.append(f"missing required field '{redact_text(req_key)}' at {safe_path}")
        ap = schema.get("additionalProperties", True)
        for key in sorted(value):
            child_path = f"{path}.{key}" if path != "$" else key
            if key in props:
                errors.extend(validate_against_schema(value[key], props[key], child_path))
            elif ap is False:
                errors.append(f"disallowed additional property '{redact_text(key)}' at {safe_path}")
            elif isinstance(ap, dict):
                errors.extend(validate_against_schema(value[key], ap, child_path))

    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for idx, item in enumerate(value):
            errors.extend(validate_against_schema(item, schema["items"], f"{path}[{idx}]"))

    return errors


def _snippet(text: str, limit: int = 120) -> str:
    clean = " ".join(redact_text(text).split())
    return clean if len(clean) <= limit else clean[: limit - 3] + "..."


def _looks_like_tool_payload(obj: Any, known_tools: set[str], expected_tool: str | None) -> bool:
    if isinstance(obj, dict):
        keys = set(obj.keys())
        if keys & _TOOL_JSON_KEYS:
            name_val = obj.get("name") or obj.get("tool") or obj.get("tool_name")
            if isinstance(obj.get("function"), dict) and isinstance(obj["function"].get("name"), str):
                return True
            if isinstance(name_val, str) and (name_val in known_tools or name_val == expected_tool or bool(keys & {"arguments", "parameters"})):
                return True
            if "arguments" in keys or "parameters" in keys:
                return True
        if expected_tool is not None and len(obj) > 0:
            return True
    elif isinstance(obj, list) and obj:
        return any(_looks_like_tool_payload(item, known_tools, expected_tool) for item in obj)
    return False


def _inspect_tagged_blocks(text: str, field_name: str, *, allow_valid_raw: bool) -> tuple[list[dict[str, str]], bool]:
    """Inspect <tool_call>/<function_call>/<tool_use> blocks. Returns (findings, saw_tag)."""
    findings: list[dict[str, str]] = []
    saw_tag = False
    for tag in _TAG_NAMES:
        open_pat = re.compile(rf"<{tag}\b[^>]*>", re.IGNORECASE)
        close_pat = re.compile(rf"</{tag}\s*>", re.IGNORECASE)
        opens = list(open_pat.finditer(text))
        closes = list(close_pat.finditer(text))
        if not opens and not closes:
            continue
        saw_tag = True
        if len(opens) != len(closes):
            findings.append({
                "rule": "TD102",
                "message": f"Unclosed or mismatched <{tag}> tag in {field_name}",
                "detail": _snippet(text),
            })
            continue
        ordered_ok = all(op.end() <= cl.start() for op, cl in zip(opens, closes))
        if not ordered_ok:
            findings.append({
                "rule": "TD102",
                "message": f"Malformed <{tag}> tag nesting in {field_name}",
                "detail": _snippet(text),
            })
            continue
        for op, cl in zip(opens, closes):
            body = text[op.end():cl.start()].strip()
            if not body:
                findings.append({
                    "rule": "TD102",
                    "message": f"Empty <{tag}> block in {field_name}",
                    "detail": _snippet(text),
                })
                continue
            try:
                parsed = parse_strict_json(body.encode("utf-8"), field_name)
            except EdgeEvalError as exc:
                findings.append({
                    "rule": "TD102",
                    "message": f"Malformed JSON inside <{tag}> block in {field_name}: {redact_text(exc.message)}",
                    "detail": _snippet(body),
                })
                continue
            if not isinstance(parsed, (dict, list)):
                findings.append({
                    "rule": "TD102",
                    "message": f"Non-object JSON inside <{tag}> block in {field_name}",
                    "detail": _snippet(body),
                })
            elif not allow_valid_raw:
                findings.append({
                    "rule": "TD101",
                    "message": f"Raw <{tag}> JSON leaked in {field_name} instead of structured tool_calls",
                    "detail": _snippet(body),
                })
    return findings, saw_tag


def _inspect_untagged_json(
    text: str,
    field_name: str,
    known_tools: set[str],
    expected_tool: str | None,
) -> list[dict[str, str]]:
    """Detect raw JSON tool leaks (TD101) or truncated/malformed JSON payloads (TD102)."""
    findings: list[dict[str, str]] = []
    stripped = text.strip()
    if not stripped:
        return findings

    # 1. Markdown fenced code blocks (closed or unclosed ```json)
    fenced = list(_FENCE_BLOCK_RE.finditer(text))
    if fenced:
        for match in fenced:
            body = match.group(1).strip()
            if not body:
                continue
            if body.startswith(("{", "[")):
                try:
                    parsed = parse_strict_json(body.encode("utf-8"), field_name)
                except EdgeEvalError as exc:
                    findings.append({
                        "rule": "TD102",
                        "message": f"Malformed fenced JSON in {field_name}: {redact_text(exc.message)}",
                        "detail": _snippet(body),
                    })
                else:
                    if _looks_like_tool_payload(parsed, known_tools, expected_tool):
                        findings.append({
                            "rule": "TD101",
                            "message": f"Raw JSON tool call leaked in fenced {field_name} block",
                            "detail": _snippet(body),
                        })
        return findings

    if _UNCLOSED_JSON_FENCE_RE.search(text):
        findings.append({
            "rule": "TD102",
            "message": f"Unclosed ```json code fence in {field_name}",
            "detail": _snippet(text),
        })
        return findings

    # 2. Direct or embedded JSON object/array looking like a tool call
    brace_pos = stripped.find("{")
    if brace_pos == -1:
        return findings

    candidate_slice = stripped[brace_pos:]
    # Only treat embedded '{' as tool-call candidate if it starts the text or mentions a tool-call key.
    looks_embedded_tool = brace_pos == 0 or bool(
        re.search(r'"(?:name|function|tool|tool_name|arguments|parameters)"\s*:', candidate_slice)
    )
    if not looks_embedded_tool:
        return findings

    try:
        decoder = json.JSONDecoder()
        _, end_idx = decoder.raw_decode(candidate_slice)
        json_chunk = candidate_slice[:end_idx]
        parsed = parse_strict_json(json_chunk.encode("utf-8"), field_name)
    except (json.JSONDecodeError, EdgeEvalError) as exc:
        msg = exc.message if isinstance(exc, EdgeEvalError) else str(exc)
        findings.append({
            "rule": "TD102",
            "message": f"Malformed or truncated JSON tool call in {field_name}: {redact_text(msg)}",
            "detail": _snippet(candidate_slice),
        })
        return findings

    if _looks_like_tool_payload(parsed, known_tools, expected_tool):
        findings.append({
            "rule": "TD101",
            "message": f"Raw JSON tool call leaked in {field_name} instead of structured tool_calls",
            "detail": _snippet(json_chunk),
        })
    return findings


def evaluate_trace_case(record: dict[str, Any], tools: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Evaluate a single trace record against TD101-TD104."""
    known_tools = set(tools.keys())
    findings: list[dict[str, str]] = []
    assistant_text = record["assistant_text"] or ""
    raw_output = record["raw_output"] or ""
    tool_calls = record["tool_calls"]
    expected_tool = record["expected_tool"]

    # Step 1: Check assistant_text for tags and leaked/malformed JSON
    saw_assistant_tag = False
    if assistant_text:
        tag_findings, saw_assistant_tag = _inspect_tagged_blocks(
            assistant_text, "assistant_text", allow_valid_raw=False
        )
        findings.extend(tag_findings)
        if not saw_assistant_tag:
            findings.extend(_inspect_untagged_json(assistant_text, "assistant_text", known_tools, expected_tool))

    # Step 2: Check raw_output for malformed/unclosed tags (always) and leaks (only when tool_calls is empty)
    if raw_output and raw_output != assistant_text:
        raw_tag_findings, saw_raw_tag = _inspect_tagged_blocks(
            raw_output, "raw_output", allow_valid_raw=bool(tool_calls)
        )
        findings.extend(raw_tag_findings)
        if not saw_raw_tag and not tool_calls and not findings:
            findings.extend(_inspect_untagged_json(raw_output, "raw_output", known_tools, expected_tool))

    # Step 3: Validate structured tool_calls
    called_tools: list[str] = []
    for idx, tc in enumerate(tool_calls):
        if not isinstance(tc, dict):
            findings.append({
                "rule": "TD102",
                "message": f"Malformed tool_calls[{idx}] entry: expected object",
                "detail": _snippet(str(tc)),
            })
            continue
        if "function" in tc:
            fn = tc.get("function")
            if not isinstance(fn, dict):
                findings.append({
                    "rule": "TD102",
                    "message": f"Malformed tool_calls[{idx}].function: expected object",
                    "detail": _snippet(str(fn)),
                })
                continue
            name = fn.get("name")
            raw_args = fn.get("arguments")
        else:
            name = tc.get("name")
            raw_args = tc.get("arguments") if "arguments" in tc else tc.get("parameters")

        if not isinstance(name, str) or not name.strip():
            findings.append({
                "rule": "TD102",
                "message": f"Missing or invalid tool name in tool_calls[{idx}]",
                "detail": _snippet(str(tc)),
            })
            continue

        called_tools.append(name)

        if name not in tools:
            findings.append({
                "rule": "TD104",
                "message": f"Hallucinated tool '{redact_text(name)}' is not defined in schema",
                "detail": f"called={redact_text(name)}",
            })
        elif expected_tool is not None and name != expected_tool:
            findings.append({
                "rule": "TD104",
                "message": f"Wrong tool '{redact_text(name)}' called; expected '{redact_text(expected_tool)}'",
                "detail": f"expected={redact_text(expected_tool)}, called={redact_text(name)}",
            })

        if isinstance(raw_args, dict):
            parsed_args: Any = raw_args
        elif isinstance(raw_args, str):
            if not raw_args.strip():
                findings.append({
                    "rule": "TD102",
                    "message": f"Empty JSON arguments string for tool '{redact_text(name)}'",
                    "detail": f"tool_calls[{idx}]",
                })
                continue
            try:
                parsed_args = parse_strict_json(raw_args.encode("utf-8"), f"tool_calls[{idx}].arguments")
            except EdgeEvalError as exc:
                findings.append({
                    "rule": "TD102",
                    "message": f"Malformed JSON arguments for tool '{redact_text(name)}': {redact_text(exc.message)}",
                    "detail": _snippet(raw_args),
                })
                continue
        else:
            findings.append({
                "rule": "TD102",
                "message": f"Missing or non-JSON arguments for tool '{redact_text(name)}'",
                "detail": f"tool_calls[{idx}]",
            })
            continue

        if not isinstance(parsed_args, dict):
            findings.append({
                "rule": "TD102",
                "message": f"Parsed arguments for tool '{redact_text(name)}' must be a JSON object",
                "detail": _snippet(report_json(parsed_args)),
            })
            continue

        if name in tools:
            schema_errors = validate_against_schema(parsed_args, tools[name]["parameters"])
            for err in schema_errors:
                findings.append({
                    "rule": "TD103",
                    "message": f"Tool '{redact_text(name)}' schema violation: {err}",
                    "detail": _snippet(report_json(parsed_args)),
                })

    # Step 4: Missing expected tool call when nothing else caught it
    if not tool_calls and expected_tool is not None and not findings:
        findings.append({
            "rule": "TD104",
            "message": f"Expected tool '{redact_text(expected_tool)}' was not called",
            "detail": _snippet(assistant_text or raw_output) if (assistant_text or raw_output) else "no tool call emitted",
        })

    rules_triggered = sorted({f["rule"] for f in findings})
    return {
        "case_id": record["case_id"],
        "index": record["index"],
        "context_tokens": record["context_tokens"],
        "context_bucket": context_bucket(record["context_tokens"]),
        "expected_tool": expected_tool,
        "called_tools": called_tools,
        "passed": len(findings) == 0,
        "rules_triggered": rules_triggered,
        "findings": findings,
    }


def context_bucket(context_tokens: int | None) -> str:
    if context_tokens is None:
        return "ctx_unspecified"
    return "ctx<=1024" if context_tokens <= 1024 else "ctx>1024"


def _summarize_side(cases: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(cases)
    passed = sum(1 for c in cases if c["passed"])
    failed = total - passed
    rate = Fraction(passed, total)
    rule_counts = {code: 0 for code in ("TD101", "TD102", "TD103", "TD104")}
    rule_case_counts = {code: 0 for code in ("TD101", "TD102", "TD103", "TD104")}
    for c in cases:
        for f in c["findings"]:
            if f["rule"] in rule_counts:
                rule_counts[f["rule"]] += 1
        for code in c["rules_triggered"]:
            if code in rule_case_counts:
                rule_case_counts[code] += 1
    return {
        "total_cases": total,
        "passed_cases": passed,
        "failed_cases": failed,
        "pass_rate": rounded(rate),
        "_exact_rate": rate,
        "rule_finding_counts": rule_counts,
        "rule_case_counts": rule_case_counts,
    }


def run_tool_drift(
    *,
    schema_path: str | Path,
    candidate_path: str | Path,
    baseline_path: str | Path | None = None,
    min_pass_rate: Decimal = Decimal("0.90"),
    max_drift: Decimal = Decimal("0.05"),
) -> dict[str, Any]:
    """Execute offline tool-calling schema compliance & drift gate analysis."""
    tools, schema_info = load_tool_schema(schema_path)
    cand_records, cand_info = load_traces_jsonl(candidate_path, "--candidate")
    cand_eval = [evaluate_trace_case(rec, tools) for rec in cand_records]
    cand_sum = _summarize_side(cand_eval)

    base_eval: list[dict[str, Any]] | None = None
    base_info: dict[str, Any] | None = None
    base_sum: dict[str, Any] | None = None
    if baseline_path is not None:
        base_records, base_info = load_traces_jsonl(baseline_path, "--baseline")
        base_eval = [evaluate_trace_case(rec, tools) for rec in base_records]
        base_sum = _summarize_side(base_eval)

    # Exact rational gate evaluation (TD201)
    min_rate_frac = Fraction(min_pass_rate)
    max_drift_frac = Fraction(max_drift)
    cand_rate_frac: Fraction = cand_sum["_exact_rate"]

    min_rate_failed = cand_rate_frac < min_rate_frac
    drift_frac: Fraction | None = None
    drift_failed = False
    if base_sum is not None:
        drift_frac = base_sum["_exact_rate"] - cand_rate_frac
        drift_failed = drift_frac > max_drift_frac

    gate_findings: list[dict[str, Any]] = []
    if min_rate_failed:
        gate_findings.append({
            "rule": "TD201",
            "reason": "below_min_pass_rate",
            "message": (
                f"Candidate pass rate {cand_sum['passed_cases']}/{cand_sum['total_cases']} "
                f"({_pct(cand_sum['pass_rate'])}) is below --min-pass-rate {_trim_dec(min_pass_rate)}"
            ),
        })
    if drift_failed and drift_frac is not None and base_sum is not None:
        gate_findings.append({
            "rule": "TD201",
            "reason": "max_drift_exceeded",
            "message": (
                f"Pass-rate drift {_trim_dec(rounded(drift_frac))} "
                f"(baseline {base_sum['passed_cases']}/{base_sum['total_cases']} -> "
                f"candidate {cand_sum['passed_cases']}/{cand_sum['total_cases']}) "
                f"exceeds --max-drift {_trim_dec(max_drift)}"
            ),
        })

    # Per-context-bucket breakdown
    bucket_order = ["ctx<=1024", "ctx>1024"]
    if any(c["context_bucket"] == "ctx_unspecified" for c in cand_eval) or (
        base_eval is not None and any(c["context_bucket"] == "ctx_unspecified" for c in base_eval)
    ):
        bucket_order.append("ctx_unspecified")

    base_by_id = {c["case_id"]: c for c in base_eval} if base_eval is not None else {}
    cand_by_id = {c["case_id"]: c for c in cand_eval}

    context_buckets: list[dict[str, Any]] = []
    for bucket in bucket_order:
        c_items = [c for c in cand_eval if c["context_bucket"] == bucket]
        c_total = len(c_items)
        c_pass = sum(1 for c in c_items if c["passed"])
        c_rate = rounded(Fraction(c_pass, c_total)) if c_total else None
        row: dict[str, Any] = {
            "bucket": bucket,
            "candidate_passed": c_pass,
            "candidate_total": c_total,
            "candidate_pass_rate": c_rate,
        }
        if base_eval is not None:
            b_items = [c for c in base_eval if c["context_bucket"] == bucket]
            b_total = len(b_items)
            b_pass = sum(1 for c in b_items if c["passed"])
            b_rate = rounded(Fraction(b_pass, b_total)) if b_total else None
            b_drift = (
                rounded(Fraction(b_pass, b_total) - Fraction(c_pass, c_total))
                if b_total and c_total
                else None
            )
            reg_count = sum(
                1
                for c in c_items
                if not c["passed"] and c["case_id"] in base_by_id and base_by_id[c["case_id"]]["passed"]
            )
            row.update({
                "baseline_passed": b_pass,
                "baseline_total": b_total,
                "baseline_pass_rate": b_rate,
                "drift": b_drift,
                "regressed_cases": reg_count,
            })
        context_buckets.append(row)

    # First-regression case summary (sorted by context_tokens ascending, then trace order)
    paired_ids = sorted(base_by_id.keys() & cand_by_id.keys()) if base_eval is not None else []
    regressions: list[dict[str, Any]] = []
    if base_eval is not None:
        for c in cand_eval:
            b = base_by_id.get(c["case_id"])
            if b is not None and b["passed"] and not c["passed"]:
                regressions.append(c)
    else:
        regressions = [c for c in cand_eval if not c["passed"]]
    regressions.sort(key=lambda c: (c["context_tokens"] is None, c["context_tokens"] or 0, c["index"]))

    first_regression: dict[str, Any] | None = None
    if regressions:
        first = regressions[0]
        first_regression = {
            "case_id": first["case_id"],
            "context_tokens": first["context_tokens"],
            "context_bucket": first["context_bucket"],
            "expected_tool": first["expected_tool"],
            "rules_triggered": first["rules_triggered"],
            "primary_message": first["findings"][0]["message"],
            "mode": "baseline_to_candidate_regression" if base_eval is not None else "first_candidate_failure",
        }

    overall_rule_counts = dict(cand_sum["rule_finding_counts"])
    overall_rule_counts["TD201"] = len(gate_findings)

    gate_status = "fail" if gate_findings else "pass"

    # Strip internal exact fraction keys before serializing
    cand_summary_out = {k: v for k, v in cand_sum.items() if not k.startswith("_")}
    base_summary_out = {k: v for k, v in base_sum.items() if not k.startswith("_")} if base_sum is not None else None

    cases_out = []
    for c in cand_eval:
        entry: dict[str, Any] = {
            "case_id": c["case_id"],
            "context_tokens": c["context_tokens"],
            "context_bucket": c["context_bucket"],
            "expected_tool": c["expected_tool"],
            "called_tools": c["called_tools"],
            "passed": c["passed"],
            "rules_triggered": c["rules_triggered"],
            "findings": c["findings"],
        }
        if base_eval is not None:
            b = base_by_id.get(c["case_id"])
            entry["baseline_passed"] = b["passed"] if b is not None else None
            entry["regressed"] = bool(b is not None and b["passed"] and not c["passed"])
        cases_out.append(entry)

    report: dict[str, Any] = {
        "report_schema_version": 1,
        "report_kind": "tool_drift",
        "tool_version": __version__,
        "status": gate_status,
        "exit_code": 0 if gate_status == "pass" else 1,
        "mode": "drift_comparison" if base_eval is not None else "single_audit",
        "thresholds": {
            "min_pass_rate": min_pass_rate,
            "max_drift": max_drift if base_eval is not None else None,
        },
        "inputs": {
            "schema": schema_info,
            "baseline": base_info,
            "candidate": cand_info,
        },
        "summary": {
            "candidate": cand_summary_out,
            "baseline": base_summary_out,
            "pass_rate_drift": rounded(drift_frac) if drift_frac is not None else None,
            "paired_case_count": len(paired_ids) if base_eval is not None else None,
            "regression_count": len(regressions) if base_eval is not None else cand_sum["failed_cases"],
            "rule_counts": overall_rule_counts,
            "rules_triggered": sorted(
                {code for code, count in overall_rule_counts.items() if count > 0}
            ),
        },
        "context_buckets": context_buckets,
        "first_regression": first_regression,
        "gate_findings": gate_findings,
        "cases": cases_out,
        "provenance": {
            "verification": "unverified",
            "offline": True,
            "limitations": TOOL_DRIFT_LIMITATIONS,
        },
    }
    return report


def _trim_dec(value: Decimal | None) -> str:
    if value is None:
        return "null"
    token = format(value, "f")
    return token.rstrip("0").rstrip(".") if "." in token else token


def _pct(rate: Decimal | None) -> str:
    if rate is None:
        return "N/A"
    val = rounded(Fraction(rate) * 100)
    return f"{val:.1f}%"


def _signed_pp(drift: Decimal | None) -> str:
    if drift is None:
        return "N/A"
    # drift = baseline - candidate; show change in candidate as -X.Xpp when regressed
    delta_pp = rounded(-Fraction(drift) * 100)
    sign = "+" if delta_pp >= 0 else ""
    return f"{sign}{delta_pp:.1f}pp"


def render_text(report: dict[str, Any]) -> str:
    """Render concise deterministic plain-text CLI summary."""
    status = report["status"].upper()
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    th = report["thresholds"]
    lines = [
        f"EdgeEval-Bench tool-drift v{report['tool_version']} | STATUS: {status} (exit {report['exit_code']})",
        f"Schema:    {report['inputs']['schema']['path']} ({report['inputs']['schema']['tool_count']} tools)",
        f"Candidate: {report['inputs']['candidate']['path']} ({cand['passed_cases']}/{cand['total_cases']} passed, {_pct(cand['pass_rate'])})",
    ]
    if base is not None:
        lines.append(
            f"Baseline:  {report['inputs']['baseline']['path']} ({base['passed_cases']}/{base['total_cases']} passed, {_pct(base['pass_rate'])})"
        )
        lines.append(
            f"Drift:     {_signed_pp(s['pass_rate_drift'])} (drop={_trim_dec(s['pass_rate_drift'])}, max_drift={_trim_dec(th['max_drift'])}, min_pass_rate={_trim_dec(th['min_pass_rate'])})"
        )
    else:
        lines.append(f"Gate:      min_pass_rate={_trim_dec(th['min_pass_rate'])} (single-file audit)")

    rc = s["rule_counts"]
    rule_summary = " ".join(f"{code}={rc[code]}" for code in ("TD101", "TD102", "TD103", "TD104", "TD201"))
    lines.append(f"Rules:     {rule_summary}")

    lines.append("")
    lines.append("Context Window Breakdown:")
    if base is not None:
        lines.append("  Bucket          Baseline       Candidate      Delta     Regressions")
        for b in report["context_buckets"]:
            b_str = f"{b['baseline_passed']}/{b['baseline_total']} ({_pct(b['baseline_pass_rate'])})"
            c_str = f"{b['candidate_passed']}/{b['candidate_total']} ({_pct(b['candidate_pass_rate'])})"
            lines.append(f"  {b['bucket']:<15} {b_str:<14} {c_str:<14} {_signed_pp(b['drift']):<9} {b['regressed_cases']}")
    else:
        lines.append("  Bucket          Candidate")
        for b in report["context_buckets"]:
            c_str = f"{b['candidate_passed']}/{b['candidate_total']} ({_pct(b['candidate_pass_rate'])})"
            lines.append(f"  {b['bucket']:<15} {c_str}")

    if report["first_regression"] is not None:
        fr = report["first_regression"]
        ctx_str = f"ctx={fr['context_tokens']}" if fr["context_tokens"] is not None else "ctx=N/A"
        lines.append("")
        lines.append(
            f"First Regression: {fr['case_id']} ({ctx_str}, {', '.join(fr['rules_triggered'])}) -> {fr['primary_message']}"
        )

    if report["gate_findings"]:
        lines.append("")
        lines.append("Gate Violations:")
        for gf in report["gate_findings"]:
            lines.append(f"  [{gf['rule']}] {gf['message']}")

    failed_cases = [c for c in report["cases"] if not c["passed"]]
    if failed_cases:
        lines.append("")
        lines.append("Case Findings:")
        for c in failed_cases:
            ctx_str = f"ctx={c['context_tokens']}" if c["context_tokens"] is not None else "ctx=N/A"
            for f in c["findings"]:
                lines.append(f"  [{f['rule']}] {c['case_id']} ({ctx_str}): {f['message']}")

    return "\n".join(lines) + "\n"


def render_markdown(report: dict[str, Any]) -> str:
    """Render deterministic GitHub-Flavored Markdown report."""
    status = report["status"].upper()
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    th = report["thresholds"]
    lines = [
        f"# EdgeEval-Bench `tool-drift` Report — **{status}**",
        "",
        f"- **Exit code**: `{report['exit_code']}`",
        f"- **Schema**: `{report['inputs']['schema']['path']}` (`{report['inputs']['schema']['tool_count']}` tools)",
        f"- **Candidate**: `{report['inputs']['candidate']['path']}` — **{cand['passed_cases']}/{cand['total_cases']}** (`{_pct(cand['pass_rate'])}`)",
    ]
    if base is not None:
        lines.append(
            f"- **Baseline**: `{report['inputs']['baseline']['path']}` — **{base['passed_cases']}/{base['total_cases']}** (`{_pct(base['pass_rate'])}`)"
        )
        lines.append(
            f"- **Pass-rate drift**: `{_signed_pp(s['pass_rate_drift'])}` (drop `{s['pass_rate_drift']}`, `--max-drift {th['max_drift']}`, `--min-pass-rate {th['min_pass_rate']}`)"
        )
    else:
        lines.append(f"- **Threshold**: `--min-pass-rate {th['min_pass_rate']}` (single-file audit)")

    lines.extend(["", "## Rule Summary", "", "| Rule | Description | Count |", "|---|---|---:|"])
    for code in ("TD101", "TD102", "TD103", "TD104", "TD201"):
        lines.append(f"| `{code}` | {RULE_DESCRIPTIONS[code]} | {s['rule_counts'][code]} |")

    lines.extend(["", "## Context Window Breakdown", ""])
    if base is not None:
        lines.extend(["| Bucket | Baseline | Candidate | Delta | Regressions |", "|---|---|---|---:|---:|"])
        for b in report["context_buckets"]:
            lines.append(
                f"| `{b['bucket']}` | {b['baseline_passed']}/{b['baseline_total']} ({_pct(b['baseline_pass_rate'])}) "
                f"| {b['candidate_passed']}/{b['candidate_total']} ({_pct(b['candidate_pass_rate'])}) "
                f"| {_signed_pp(b['drift'])} | {b['regressed_cases']} |"
            )
    else:
        lines.extend(["| Bucket | Candidate |", "|---|---|"])
        for b in report["context_buckets"]:
            lines.append(
                f"| `{b['bucket']}` | {b['candidate_passed']}/{b['candidate_total']} ({_pct(b['candidate_pass_rate'])}) |"
            )

    if report["first_regression"] is not None:
        fr = report["first_regression"]
        lines.extend([
            "",
            "## First Regression",
            "",
            f"- **Case**: `{fr['case_id']}` (`ctx={fr['context_tokens']}`)",
            f"- **Rules**: `{', '.join(fr['rules_triggered'])}`",
            f"- **Reason**: {fr['primary_message']}",
        ])

    if report["gate_findings"]:
        lines.extend(["", "## Gate Violations", ""])
        for gf in report["gate_findings"]:
            lines.append(f"- **`{gf['rule']}`**: {gf['message']}")

    failed_cases = [c for c in report["cases"] if not c["passed"]]
    if failed_cases:
        lines.extend(["", "## Case Findings", "", "| Case | Context | Rule | Message |", "|---|---:|---|---|"])
        for c in failed_cases:
            for f in c["findings"]:
                msg = f["message"].replace("|", "\\|")
                lines.append(f"| `{c['case_id']}` | {c['context_tokens'] if c['context_tokens'] is not None else 'N/A'} | `{f['rule']}` | {msg} |")

    lines.extend(["", "---", "", "*Offline unverified trace audit; zero external network or model execution.*"])
    return "\n".join(lines) + "\n"


def _esc(value: Any) -> str:
    text = value if isinstance(value, str) else report_json(value)
    return html.escape(text, quote=True).encode("utf-8", "xmlcharrefreplace").decode("utf-8")


def _html_table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<div class='table-wrap'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def render_html(report: dict[str, Any]) -> str:
    """Render zero-script, CSP-hardened, XSS-escaped static HTML report."""
    status = report["status"].upper()
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    th = report["thresholds"]
    banner_cls = "pass" if report["status"] == "pass" else "fail"

    sections = [
        "<h1>EdgeEval-Bench · Tool-Calling Schema &amp; Drift Gate</h1>",
        f"<p class='subtitle'>Offline deterministic tool-drift report · v{_esc(report['tool_version'])} · Report v1</p>",
        f"<div class='banner {banner_cls}'><strong>STATUS: {_esc(status)} (exit {_esc(report['exit_code'])})</strong><br>"
        f"Candidate pass rate: {_esc(cand['passed_cases'])}/{_esc(cand['total_cases'])} ({_esc(_pct(cand['pass_rate']))})"
        + (
            f" · Baseline: {_esc(base['passed_cases'])}/{_esc(base['total_cases'])} ({_esc(_pct(base['pass_rate']))})"
            f" · Delta: {_esc(_signed_pp(s['pass_rate_drift']))}"
            if base is not None
            else " · Single-file audit"
        )
        + "</div>",
        "<div class='banner warning'><strong>unverified · offline trace audit</strong><br>"
        "Input traces and labels are unverified; host paths and secret tokens are redacted.</div>",
    ]

    sections.append("<h2>Inputs &amp; Thresholds</h2>")
    input_rows = [
        [_esc("schema"), _esc(report["inputs"]["schema"]["path"]), _esc(report["inputs"]["schema"]["sha256"])],
        [_esc("candidate"), _esc(report["inputs"]["candidate"]["path"]), _esc(report["inputs"]["candidate"]["sha256"])],
    ]
    if report["inputs"]["baseline"] is not None:
        input_rows.insert(
            1,
            [_esc("baseline"), _esc(report["inputs"]["baseline"]["path"]), _esc(report["inputs"]["baseline"]["sha256"])],
        )
    input_rows.append([_esc("min_pass_rate / max_drift"), _esc(th["min_pass_rate"]), _esc(th["max_drift"])])
    sections.append(_html_table(["Input / Setting", "Path / Value", "SHA-256 / Max Drift"], input_rows))

    sections.append("<h2>Rule Summary</h2>")
    rule_rows = [
        [_esc(code), _esc(RULE_DESCRIPTIONS[code]), _esc(s["rule_counts"][code])]
        for code in ("TD101", "TD102", "TD103", "TD104", "TD201")
    ]
    sections.append(_html_table(["Rule", "Description", "Count"], rule_rows))

    sections.append("<h2>Context Window Breakdown</h2>")
    if base is not None:
        ctx_rows = [
            [
                _esc(b["bucket"]),
                _esc(f"{b['baseline_passed']}/{b['baseline_total']} ({_pct(b['baseline_pass_rate'])})"),
                _esc(f"{b['candidate_passed']}/{b['candidate_total']} ({_pct(b['candidate_pass_rate'])})"),
                _esc(_signed_pp(b["drift"])),
                _esc(b["regressed_cases"]),
            ]
            for b in report["context_buckets"]
        ]
        sections.append(_html_table(["Bucket", "Baseline", "Candidate", "Delta", "Regressions"], ctx_rows))
    else:
        ctx_rows = [
            [_esc(b["bucket"]), _esc(f"{b['candidate_passed']}/{b['candidate_total']} ({_pct(b['candidate_pass_rate'])})")]
            for b in report["context_buckets"]
        ]
        sections.append(_html_table(["Bucket", "Candidate"], ctx_rows))

    if report["first_regression"] is not None:
        fr = report["first_regression"]
        sections.append("<h2>First Regression</h2>")
        sections.append(
            _html_table(
                ["Case ID", "Context Tokens", "Rules", "Primary Finding"],
                [[_esc(fr["case_id"]), _esc(fr["context_tokens"]), _esc(", ".join(fr["rules_triggered"])), _esc(fr["primary_message"])]],
            )
        )

    if report["gate_findings"]:
        sections.append("<h2>Gate Violations (TD201)</h2>")
        sections.append(
            _html_table(
                ["Rule", "Reason", "Message"],
                [[_esc(g["rule"]), _esc(g["reason"]), _esc(g["message"])] for g in report["gate_findings"]],
            )
        )

    sections.append("<h2>Per-Case Audit</h2>")
    case_rows = []
    for c in report["cases"]:
        msgs = "; ".join(f"[{f['rule']}] {f['message']}" for f in c["findings"]) if c["findings"] else "OK"
        row = [
            _esc(c["case_id"]),
            _esc(c["context_tokens"] if c["context_tokens"] is not None else "N/A"),
            _esc(c["expected_tool"] if c["expected_tool"] is not None else "-"),
            _esc(", ".join(c["called_tools"]) if c["called_tools"] else "-"),
            _esc("PASS" if c["passed"] else "FAIL"),
            _esc(", ".join(c["rules_triggered"]) if c["rules_triggered"] else "-"),
            _esc(msgs),
        ]
        case_rows.append(row)
    sections.append(
        _html_table(["Case ID", "Ctx", "Expected Tool", "Called Tools", "Result", "Rules", "Details"], case_rows)
    )

    sections.append("<footer>" + "<br>".join(_esc(item) for item in report["provenance"]["limitations"]) + "</footer>")

    return (
        "<!doctype html>\n"
        "<html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>\n"
        f'<meta http-equiv="Content-Security-Policy" content="{CSP}">\n'
        "<title>EdgeEval-Bench · Tool-Drift Report</title><style>\n"
        "*{box-sizing:border-box}body{margin:0;background:#f2f5f8;color:#192536;font:15px/1.6 system-ui,sans-serif}\n"
        "main{max-width:1320px;margin:32px auto;padding:28px;background:#fff;border:1px solid #d5dfe9;border-radius:12px}\n"
        "h1{font-size:30px;margin:0}h2{font-size:20px;margin-top:28px;border-bottom:2px solid #dce6ee;padding-bottom:6px}\n"
        ".subtitle{color:#526477;margin-top:4px}.banner{padding:14px 18px;border-radius:8px;margin:14px 0}\n"
        ".pass{background:#dcfce7;border-left:5px solid #15803d}.fail{background:#fee2e2;border-left:5px solid #dc2626}\n"
        ".warning{background:#fff0d7;border-left:5px solid #ac6500}\n"
        ".table-wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}\n"
        "td,th{text-align:left;padding:9px;border:1px solid #dce3eb;vertical-align:top;overflow-wrap:anywhere}\n"
        "th{background:#eaf0f6}tbody tr:nth-child(even){background:#f7f9fb}\n"
        "footer{margin-top:28px;border-top:1px solid #dce3eb;padding-top:16px;color:#526477;font-size:13px}\n"
        "</style></head><body><main>" + "".join(sections) + "</main></body></html>\n"
    )


def format_report(report: dict[str, Any], fmt: str) -> str:
    """Format a tool-drift report in text, json, markdown, or html."""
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
