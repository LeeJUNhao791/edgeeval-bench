"""Single-stream (concurrency=1) OpenAI-compatible device probe and telemetry reporting."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
import hashlib
import html
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import threading
import time
from typing import Any
import urllib.parse
import uuid

from .adb_sampler import (
    MAX_SAMPLES,
    AdbSampler,
    AdbTransport,
    MockAdbTransport,
    SubprocessAdbTransport,
    validate_package,
    validate_serial,
)
from . import __version__
from .core import (
    IDENTIFIER,
    MAX_BYTES,
    EdgeEvalError,
    exact_equal,
    parse_snapshot,
    parse_strict_json,
    reject,
    rounded,
)
from .report import CSP, report_json

PROBE_LIMITATIONS = {
    "real_adb": [
        "Single-stream (concurrency=1) HTTP endpoint + ADB dumpsys/thermal sampling from target device.",
        "Does not verify NPU/GPU delegate usage, airgap isolation, or statistical significance.",
        "Thermal and memory telemetry reflect periodic ADB snapshots, not kernel-level hardware counters.",
        "ADB telemetry attachment does not verify inference endpoint placement on the sampled device.",
    ],
    "mock_simulation": [
        "Mock simulation replay only; no real Android device, ADB daemon, or model execution occurred.",
        "Timing uses simulated_clock or local test server; results are synthetic and do not prove device performance.",
    ],
    "http_endpoint": [
        "Single-stream (concurrency=1) HTTP endpoint probing without ADB hardware-in-the-loop sampling.",
        "Device memory (RSS/PSS), thermal zones, and Android LMK kills were not observed.",
    ],
}


def _sanitize_identifier(raw: str, fallback: str = "probe") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("._-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    return cleaned[:64]


def _decimal_from_ns(delta_ns: int) -> Decimal:
    return rounded(Fraction(max(delta_ns, 0), 1_000_000))


def _decimal_from_number(value: int | float | Decimal) -> Decimal:
    if isinstance(value, Decimal):
        return rounded(Fraction(value))
    return rounded(Fraction(str(value)))


def validate_endpoint_url(endpoint: str) -> dict[str, Any]:
    """Validate an OpenAI-compatible HTTP(S) loopback endpoint URL."""
    if not isinstance(endpoint, str) or not endpoint.strip() or "\0" in endpoint or any(c.isspace() for c in endpoint):
        reject("E_ARGUMENT", f"Invalid endpoint URL {endpoint!r}", "endpoint")
    parsed = urllib.parse.urlsplit(endpoint)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        reject("E_ARGUMENT", f"Endpoint scheme must be http or https, got {parsed.scheme!r}", "endpoint")
    if parsed.username is not None or parsed.password is not None:
        reject("E_ARGUMENT", "Endpoint URL must not embed credentials", "endpoint")
    host = parsed.hostname
    if not host:
        reject("E_ARGUMENT", "Endpoint URL must include a host", "endpoint")
    host_lower = host.lower()
    is_loopback = host_lower == "localhost"
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(host_lower).is_loopback
        except ValueError:
            is_loopback = False
    if not is_loopback:
        reject(
            "E_ARGUMENT",
            f"Endpoint host {host!r} must be loopback (localhost, 127.0.0.0/8, or ::1)",
            "endpoint",
        )
    try:
        port = parsed.port
    except ValueError as exc:
        reject("E_ARGUMENT", f"Invalid endpoint port: {exc}", "endpoint")
    if port is None:
        port = 443 if scheme == "https" else 80
    path = parsed.path if parsed.path not in ("", "/") else "/v1/chat/completions"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return {
        "url": endpoint,
        "scheme": scheme,
        "host": host,
        "port": port,
        "path": path,
    }


def _require_fields(obj: Any, required: tuple[str, ...], optional: tuple[str, ...], path: str) -> None:
    if not isinstance(obj, dict):
        reject("E_SCHEMA", "Expected object", path)
    missing = set(required) - obj.keys()
    extra = obj.keys() - set(required) - set(optional)
    if missing or extra:
        reject("E_SCHEMA", f"Missing fields: {sorted(missing)}; unknown fields: {sorted(extra)}", path)


def _require_nonblank(value: Any, path: str, *, identifier: bool = False) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        reject("E_SCHEMA", "Expected nonblank string without NUL", path)
    if identifier and IDENTIFIER.fullmatch(value) is None:
        reject("E_SCHEMA", "Expected ASCII identifier (1-128 letters/digits/._-)", path)
    return value


def validate_suite(raw: Any) -> dict[str, Any]:
    """Validate probe suite JSON schema and invariants."""
    _require_fields(raw, ("schema_version", "suite", "cases"), ("description",), "$")
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
        reject("E_SCHEMA", "schema_version must be integer 1", "$.schema_version")
    suite = raw["suite"]
    _require_fields(suite, ("suite_id", "suite_revision", "protocol_id"), (), "$.suite")
    for field in ("suite_id", "suite_revision", "protocol_id"):
        _require_nonblank(suite[field], f"$.suite.{field}", identifier=True)
    if "description" in raw:
        _require_nonblank(raw["description"], "$.description")

    cases_raw = raw["cases"]
    if not isinstance(cases_raw, list) or not cases_raw:
        reject("E_SCHEMA", "Expected non-empty cases array", "$.cases")
    if len(cases_raw) > 10_000:
        reject("E_LIMIT", "Suite case count exceeds 10000", "$.cases")

    seen: set[str] = set()
    for idx, case in enumerate(cases_raw):
        cpath = f"$.cases[{idx}]"
        _require_fields(
            case,
            ("case_id",),
            ("prompt", "messages", "tools", "expected", "expected_tool_call", "max_tokens", "temperature"),
            cpath,
        )
        cid = _require_nonblank(case["case_id"], cpath + ".case_id", identifier=True)
        if cid in seen:
            reject("E_DUPLICATE_CASE", "Repeated case_id in suite", cpath + ".case_id")
        seen.add(cid)

        has_prompt = "prompt" in case
        has_messages = "messages" in case
        if not has_prompt and not has_messages:
            reject("E_SCHEMA", "Case requires prompt or messages", cpath)
        if has_prompt:
            _require_nonblank(case["prompt"], cpath + ".prompt")
        if has_messages:
            msgs = case["messages"]
            if not isinstance(msgs, list) or not msgs:
                reject("E_SCHEMA", "messages must be a non-empty array", cpath + ".messages")
            for midx, msg in enumerate(msgs):
                mpath = f"{cpath}.messages[{midx}]"
                _require_fields(msg, ("role", "content"), (), mpath)
                _require_nonblank(msg["role"], mpath + ".role")
                if not isinstance(msg["content"], str):
                    reject("E_SCHEMA", "message content must be a string", mpath + ".content")

        if "tools" in case:
            if not isinstance(case["tools"], list):
                reject("E_SCHEMA", "tools must be an array", cpath + ".tools")
        if "max_tokens" in case:
            mt = case["max_tokens"]
            if type(mt) is not int or not 1 <= mt <= 32_768:
                reject("E_SCHEMA", "max_tokens must be integer 1..32768", cpath + ".max_tokens")
        if "temperature" in case:
            temp = case["temperature"]
            if type(temp) not in (int, Decimal) or not 0 <= temp <= 2:
                reject("E_SCHEMA", "temperature must be between 0 and 2", cpath + ".temperature")
        if "expected_tool_call" in case:
            etc = case["expected_tool_call"]
            epath = cpath + ".expected_tool_call"
            _require_fields(etc, ("name",), ("required_args", "allowed_args", "arg_types", "arguments", "expected_args"), epath)
            _require_nonblank(etc["name"], epath + ".name")
            for list_field in ("required_args", "allowed_args"):
                if list_field in etc:
                    if not isinstance(etc[list_field], list) or any(not isinstance(x, str) or not x for x in etc[list_field]):
                        reject("E_SCHEMA", f"{list_field} must be an array of non-empty strings", f"{epath}.{list_field}")
            if "arg_types" in etc:
                if not isinstance(etc["arg_types"], dict):
                    reject("E_SCHEMA", "arg_types must be an object", epath + ".arg_types")
            for dict_field in ("arguments", "expected_args"):
                if dict_field in etc and not isinstance(etc[dict_field], dict):
                    reject("E_SCHEMA", f"{dict_field} must be an object", f"{epath}.{dict_field}")
    return raw


def parse_suite_file(path: str | Path) -> tuple[dict[str, Any], str, str]:
    """Read and validate suite JSON using a single bounded snapshot read."""
    original = path
    try:
        resolved = Path(path).resolve()
        with resolved.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except OSError as exc:
        raise EdgeEvalError("E_IO", str(exc), original) from exc
    digest = hashlib.sha256(raw).hexdigest()
    parsed = parse_strict_json(raw, resolved)
    validate_suite(parsed)
    return parsed, resolved.name, digest


def _build_messages(case: dict[str, Any]) -> list[dict[str, str]]:
    if "messages" in case:
        return [{"role": m["role"], "content": m["content"]} for m in case["messages"]]
    return [{"role": "user", "content": case["prompt"]}]


def _json_wire_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, list):
        return [_json_wire_safe(v) for v in value]
    if isinstance(value, dict):
        return {k: _json_wire_safe(v) for k, v in value.items()}
    return value


def _invoke_endpoint(
    endpoint_info: dict[str, Any],
    case: dict[str, Any],
    *,
    model_id: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    """Execute one single-stream HTTP(S) chat completion call (SSE or JSON)."""
    payload: dict[str, Any] = {
        "model": model_id,
        "messages": _build_messages(case),
        "stream": True,
        "temperature": _json_wire_safe(case.get("temperature", 0)),
    }
    if "max_tokens" in case:
        payload["max_tokens"] = case["max_tokens"]
    if "tools" in case:
        payload["tools"] = _json_wire_safe(case["tools"])

    body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
    }

    conn_cls = http.client.HTTPSConnection if endpoint_info["scheme"] == "https" else http.client.HTTPConnection
    conn = conn_cls(endpoint_info["host"], endpoint_info["port"], timeout=timeout_seconds)

    t_start_ns = time.monotonic_ns()
    deadline_reached = threading.Event()
    deadline_timer: threading.Timer | None = None
    t_first_token_ns: int | None = None
    content_parts: list[str] = []
    tool_calls_map: dict[int, dict[str, Any]] = {}
    chunk_tokens = 0
    usage_completion_tokens: int | None = None

    try:
        conn.connect()
        request_socket = conn.sock

        def _stop_request() -> None:
            deadline_reached.set()
            if request_socket is not None:
                try:
                    request_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        remaining = timeout_seconds - (time.monotonic_ns() - t_start_ns) / 1_000_000_000
        if remaining <= 0:
            raise TimeoutError("request_timeout")
        deadline_timer = threading.Timer(remaining, _stop_request)
        deadline_timer.daemon = True
        deadline_timer.start()
        conn.request("POST", endpoint_info["path"], body=body, headers=headers)
        resp = conn.getresponse()
        if resp.status >= 400:
            raw_error = resp.read(4096)
            if deadline_reached.is_set():
                raise TimeoutError("request_timeout")
            err_body = raw_error.decode("utf-8", errors="replace").strip()
            t_end_ns = time.monotonic_ns()
            return {
                "status": "error",
                "error_kind": "http_error",
                "error": f"HTTP {resp.status}: {err_body or resp.reason}",
                "duration_ms": _decimal_from_ns(t_end_ns - t_start_ns),
                "ttft_ms": None,
                "decode_tokens_per_s": None,
                "completion_tokens": 0,
                "content": None,
                "tool_calls": [],
            }

        content_type = (resp.getheader("Content-Type") or "").lower()
        if "text/event-stream" in content_type:
            total_read = 0
            while True:
                raw_line = resp.readline(65_536)
                if deadline_reached.is_set():
                    raise TimeoutError("request_timeout")
                if not raw_line:
                    break
                total_read += len(raw_line)
                if total_read > MAX_BYTES:
                    reject("E_LIMIT", "SSE response exceeds 16 MiB", endpoint_info["url"])
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                chunk = parse_strict_json(data_str.encode("utf-8"), endpoint_info["url"])
                if not isinstance(chunk, dict):
                    continue
                usage = chunk.get("usage")
                if isinstance(usage, dict) and type(usage.get("completion_tokens")) is int:
                    usage_completion_tokens = usage["completion_tokens"]
                choices = chunk.get("choices")
                if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    continue
                delta = choices[0].get("delta")
                if not isinstance(delta, dict):
                    delta = choices[0].get("message")
                if not isinstance(delta, dict):
                    continue

                emitted_token = False
                delta_content = delta.get("content")
                if isinstance(delta_content, str) and delta_content:
                    content_parts.append(delta_content)
                    emitted_token = True

                delta_tcs = delta.get("tool_calls")
                if isinstance(delta_tcs, list):
                    for tc_delta in delta_tcs:
                        if not isinstance(tc_delta, dict):
                            continue
                        tc_idx = tc_delta.get("index", 0)
                        if type(tc_idx) is not int:
                            tc_idx = 0
                        entry = tool_calls_map.setdefault(
                            tc_idx,
                            {"id": None, "type": "function", "function": {"name": "", "arguments_parts": []}},
                        )
                        if isinstance(tc_delta.get("id"), str):
                            entry["id"] = tc_delta["id"]
                        if isinstance(tc_delta.get("type"), str):
                            entry["type"] = tc_delta["type"]
                        fn = tc_delta.get("function")
                        if isinstance(fn, dict):
                            if isinstance(fn.get("name"), str) and fn["name"]:
                                entry["function"]["name"] += fn["name"]
                                emitted_token = True
                            if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                                entry["function"]["arguments_parts"].append(fn["arguments"])
                                emitted_token = True

                if emitted_token:
                    chunk_tokens += 1
                    if t_first_token_ns is None:
                        t_first_token_ns = time.monotonic_ns()
            t_end_ns = time.monotonic_ns()
        else:
            raw_body = resp.read(MAX_BYTES + 1)
            if deadline_reached.is_set():
                raise TimeoutError("request_timeout")
            t_end_ns = time.monotonic_ns()
            parsed_body = parse_strict_json(raw_body, endpoint_info["url"])
            if not isinstance(parsed_body, dict):
                return {
                    "status": "error",
                    "error": "Endpoint JSON response must be an object",
                    "duration_ms": _decimal_from_ns(t_end_ns - t_start_ns),
                    "ttft_ms": None,
                    "decode_tokens_per_s": None,
                    "completion_tokens": 0,
                    "content": None,
                    "tool_calls": [],
                }
            usage = parsed_body.get("usage")
            if isinstance(usage, dict) and type(usage.get("completion_tokens")) is int:
                usage_completion_tokens = usage["completion_tokens"]
            choices = parsed_body.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                msg = choices[0].get("message")
                if isinstance(msg, dict):
                    if isinstance(msg.get("content"), str) and msg["content"]:
                        content_parts.append(msg["content"])
                        chunk_tokens = max(chunk_tokens, 1)
                    if isinstance(msg.get("tool_calls"), list):
                        for tc_idx, tc in enumerate(msg["tool_calls"]):
                            if isinstance(tc, dict):
                                fn = tc.get("function") or {}
                                args_val = fn.get("arguments", "")
                                if isinstance(args_val, dict):
                                    args_val = json.dumps(args_val, ensure_ascii=True)
                                tool_calls_map[tc_idx] = {
                                    "id": tc.get("id"),
                                    "type": tc.get("type", "function"),
                                    "function": {
                                        "name": fn.get("name", ""),
                                        "arguments_parts": [str(args_val)],
                                    },
                                }
                                chunk_tokens = max(chunk_tokens, 1)
            if chunk_tokens > 0:
                t_first_token_ns = t_end_ns

        if deadline_reached.is_set():
            raise TimeoutError("request_timeout")
        completion_tokens = usage_completion_tokens if usage_completion_tokens is not None else chunk_tokens
        total_ns = max(t_end_ns - t_start_ns, 0)
        ttft_ns = max((t_first_token_ns - t_start_ns) if t_first_token_ns is not None else total_ns, 0)
        ttft_ms = _decimal_from_ns(ttft_ns)

        decode_tps: Decimal | None = None
        if t_first_token_ns is not None and t_end_ns > t_first_token_ns and completion_tokens >= 2:
            decode_tps = rounded(Fraction((completion_tokens - 1) * 1_000_000_000, t_end_ns - t_first_token_ns))
        elif completion_tokens >= 1 and total_ns > 0:
            decode_tps = rounded(Fraction(completion_tokens * 1_000_000_000, total_ns))
        if decode_tps is not None and decode_tps <= 0:
            decode_tps = None

        final_tcs = []
        for idx in sorted(tool_calls_map):
            item = tool_calls_map[idx]
            final_tcs.append({
                "id": item["id"],
                "type": item["type"],
                "function": {
                    "name": item["function"]["name"],
                    "arguments": "".join(item["function"]["arguments_parts"]),
                },
            })

        return {
            "status": "ok",
            "error": None,
            "duration_ms": _decimal_from_ns(total_ns),
            "ttft_ms": ttft_ms,
            "ttft_source": "stream_delta" if "text/event-stream" in content_type else "response_completion",
            "decode_tokens_per_s": decode_tps,
            "completion_tokens": completion_tokens,
            "token_count_source": "endpoint_usage" if usage_completion_tokens is not None else "emitted_chunks",
            "content": "".join(content_parts) if content_parts else None,
            "tool_calls": final_tcs,
        }
    except (OSError, http.client.HTTPException, socket.timeout) as exc:
        t_end_ns = time.monotonic_ns()
        return {
            "status": "error",
            "error_kind": "timeout" if deadline_reached.is_set() or isinstance(exc, TimeoutError) else "transport_error",
            "error": f"Endpoint transport failure: {exc}",
            "duration_ms": _decimal_from_ns(t_end_ns - t_start_ns),
            "ttft_ms": None,
            "decode_tokens_per_s": None,
            "completion_tokens": 0,
            "content": None,
            "tool_calls": [],
        }
    finally:
        if deadline_timer is not None:
            deadline_timer.cancel()
        conn.close()


def _invoke_mock_inference(
    transport: MockAdbTransport,
    case: dict[str, Any],
    case_index: int,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Replay deterministic mock inference response for offline --mock-fixture runs."""
    responses = transport.fixture.get("inference_responses", [])
    selected: dict[str, Any] | None = None
    for item in responses:
        if item.get("case_id") == case["case_id"]:
            selected = item
            break
    if selected is None and case_index < len(responses):
        selected = responses[case_index]
    if selected is None:
        return {
            "status": "error",
            "error": f"No mock inference_response for case {case['case_id']!r}",
            "duration_ms": Decimal(0),
            "ttft_ms": None,
            "decode_tokens_per_s": None,
            "completion_tokens": 0,
            "content": None,
            "tool_calls": [],
        }
    duration_ms = selected.get("duration_ms")
    if duration_ms is None:
        ttft = selected.get("ttft_ms", Decimal(20))
        tps = selected.get("decode_tokens_per_s")
        tokens = selected.get("completion_tokens", 10)
        if tps is not None and tokens > 0:
            duration_ms = rounded(Fraction(ttft) + Fraction(tokens * 1000, Fraction(tps)))
        else:
            duration_ms = rounded(Fraction(ttft))
    else:
        duration_ms = rounded(Fraction(duration_ms))
    if timeout_seconds is not None and duration_ms > Decimal(str(timeout_seconds)) * 1000:
        timeout_ms = _decimal_from_number(timeout_seconds * 1000)
        transport.advance_ms(float(timeout_ms))
        return {"status": "error", "error_kind": "timeout", "error": "Simulated request timeout",
                "duration_ms": timeout_ms, "ttft_ms": None, "decode_tokens_per_s": None,
                "completion_tokens": 0, "content": None, "tool_calls": []}
    transport.advance_ms(float(duration_ms))
    return {
        "status": selected.get("status", "ok"),
        "error": selected.get("error"),
        "duration_ms": duration_ms,
        "ttft_ms": rounded(Fraction(selected["ttft_ms"])) if selected.get("ttft_ms") is not None else None,
        "ttft_source": "fixture_claim",
        "decode_tokens_per_s": (
            rounded(Fraction(selected["decode_tokens_per_s"]))
            if selected.get("decode_tokens_per_s") is not None
            else None
        ),
        "completion_tokens": selected.get("completion_tokens", 0),
        "token_count_source": "fixture_claim",
        "content": selected.get("content"),
        "tool_calls": selected.get("tool_calls") or [],
    }


def _type_matches(value: Any, expected_type: str) -> bool:
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return type(value) is int
    if expected_type == "number":
        return type(value) in (int, Decimal)
    if expected_type == "boolean":
        return type(value) is bool
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return True


def evaluate_tool_call(case: dict[str, Any], tool_calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate tool call name, JSON arguments, required keys, types, and hallucinations."""
    expected = case.get("expected_tool_call")
    if expected is None:
        return {
            "evaluated": False,
            "pass": None,
            "error": None,
            "hallucinated": False,
            "actual_name": None,
            "parsed_arguments": None,
        }
    expected_name = expected["name"]
    schema_props: dict[str, Any] = {}
    schema_required: list[str] = []
    additional_props: bool | None = None
    for tool in case.get("tools") or []:
        if isinstance(tool, dict) and tool.get("type") == "function":
            fn_def = tool.get("function") or {}
            if fn_def.get("name") == expected_name:
                params = fn_def.get("parameters") or {}
                if isinstance(params, dict):
                    if isinstance(params.get("properties"), dict):
                        schema_props = params["properties"]
                    if isinstance(params.get("required"), list):
                        schema_required = [str(x) for x in params["required"]]
                    if type(params.get("additionalProperties")) is bool:
                        additional_props = params["additionalProperties"]
                break

    required_args = list(expected.get("required_args", schema_required))
    if "allowed_args" in expected:
        allowed_args: set[str] | None = set(expected["allowed_args"])
    elif schema_props and additional_props is not True:
        allowed_args = set(schema_props.keys())
    else:
        allowed_args = None

    arg_types: dict[str, str] = {}
    for k, prop in schema_props.items():
        if isinstance(prop, dict) and isinstance(prop.get("type"), str):
            arg_types[k] = prop["type"]
    for k, t in (expected.get("arg_types") or {}).items():
        arg_types[k] = str(t)

    expected_arg_values = expected.get("expected_args") or expected.get("arguments")

    if not tool_calls:
        return {
            "evaluated": True,
            "pass": False,
            "error": "missing_tool_call",
            "hallucinated": False,
            "actual_name": None,
            "parsed_arguments": None,
        }

    first_tc = tool_calls[0]
    fn = first_tc.get("function") if isinstance(first_tc, dict) else None
    actual_name = fn.get("name") if isinstance(fn, dict) else None
    if actual_name != expected_name:
        return {
            "evaluated": True,
            "pass": False,
            "error": f"wrong_tool_name:{actual_name}",
            "hallucinated": True,
            "actual_name": actual_name,
            "parsed_arguments": None,
        }

    raw_args = fn.get("arguments") if isinstance(fn, dict) else None
    if isinstance(raw_args, dict):
        parsed_args = raw_args
    elif isinstance(raw_args, str):
        try:
            parsed_args = parse_strict_json(raw_args.encode("utf-8"), "tool_call.arguments")
        except EdgeEvalError:
            return {
                "evaluated": True,
                "pass": False,
                "error": "malformed_tool_arguments_json",
                "hallucinated": True,
                "actual_name": actual_name,
                "parsed_arguments": None,
            }
    else:
        return {
            "evaluated": True,
            "pass": False,
            "error": "invalid_tool_arguments",
            "hallucinated": True,
            "actual_name": actual_name,
            "parsed_arguments": None,
        }

    if not isinstance(parsed_args, dict):
        return {
            "evaluated": True,
            "pass": False,
            "error": "tool_arguments_not_object",
            "hallucinated": True,
            "actual_name": actual_name,
            "parsed_arguments": None,
        }

    missing = [k for k in required_args if k not in parsed_args]
    if missing:
        return {
            "evaluated": True,
            "pass": False,
            "error": f"missing_required_args:{','.join(missing)}",
            "hallucinated": False,
            "actual_name": actual_name,
            "parsed_arguments": parsed_args,
        }

    if allowed_args is not None:
        extra = [k for k in parsed_args if k not in allowed_args]
        if extra:
            return {
                "evaluated": True,
                "pass": False,
                "error": f"hallucinated_args:{','.join(sorted(extra))}",
                "hallucinated": True,
                "actual_name": actual_name,
                "parsed_arguments": parsed_args,
            }

    for k, expected_type in arg_types.items():
        if k in parsed_args and not _type_matches(parsed_args[k], expected_type):
            return {
                "evaluated": True,
                "pass": False,
                "error": f"invalid_arg_type:{k}",
                "hallucinated": False,
                "actual_name": actual_name,
                "parsed_arguments": parsed_args,
            }

    if expected_arg_values is not None:
        for k, exp_v in expected_arg_values.items():
            if k not in parsed_args or not exact_equal(parsed_args[k], exp_v):
                return {
                    "evaluated": True,
                    "pass": False,
                    "error": f"argument_value_mismatch:{k}",
                    "hallucinated": False,
                    "actual_name": actual_name,
                    "parsed_arguments": parsed_args,
                }

    return {
        "evaluated": True,
        "pass": True,
        "error": None,
        "hallucinated": False,
        "actual_name": actual_name,
        "parsed_arguments": parsed_args,
    }


def _percentile(sorted_vals: list[Decimal], pct: int) -> Decimal | None:
    if not sorted_vals:
        return None
    n = len(sorted_vals)
    idx = Fraction(pct, 100) * (n - 1)
    lo = int(idx)
    hi = min(lo + 1, n - 1)
    frac = idx - lo
    lo_f = Fraction(sorted_vals[lo])
    hi_f = Fraction(sorted_vals[hi])
    return rounded(lo_f + frac * (hi_f - lo_f))


def _compute_tps_drop(tps_vals: list[Decimal]) -> dict[str, Any]:
    n = len(tps_vals)
    if n < 2:
        return {
            "window_size": 0,
            "first_window_mean": None,
            "last_window_mean": None,
            "tps_drop_pct": None,
        }
    w = max(1, min(3, n // 2))
    first_mean = sum((Fraction(x) for x in tps_vals[:w]), Fraction()) / w
    last_mean = sum((Fraction(x) for x in tps_vals[-w:]), Fraction()) / w
    drop_pct = ((first_mean - last_mean) / first_mean) * 100
    return {
        "window_size": w,
        "first_window_mean": rounded(first_mean),
        "last_window_mean": rounded(last_mean),
        "tps_drop_pct": rounded(drop_pct),
    }


def _resolve_actual_for_snapshot(case: dict[str, Any], outcome: dict[str, Any], tc_eval: dict[str, Any]) -> Any:
    if "expected_tool_call" in case:
        if "expected" in case:
            if tc_eval["actual_name"] is not None:
                return {
                    "name": tc_eval["actual_name"],
                    "arguments": (
                        tc_eval["parsed_arguments"]
                        if tc_eval["parsed_arguments"] is not None
                        else outcome.get("content")
                    ),
                }
            return outcome.get("content")
        return {
            "name": tc_eval["actual_name"],
            "tool_call_pass": bool(tc_eval["pass"]),
        }
    content = outcome.get("content")
    expected = case.get("expected")
    if isinstance(content, str) and (expected is None or isinstance(expected, (dict, list, int, bool, Decimal))):
        try:
            return parse_strict_json(content.encode("utf-8"), "response.content")
        except EdgeEvalError:
            return content
    return content


def _escape_html(value: Any) -> str:
    text = value if isinstance(value, str) else report_json(value)
    return html.escape(text, quote=True).encode("utf-8", "xmlcharrefreplace").decode("utf-8")


def _html_num(value: Any) -> str:
    return "不可用 / N/A" if value is None else _escape_html(value)


def _html_table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{_escape_html(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<div class='table-wrap'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def render_probe_html(report: dict[str, Any]) -> str:
    """Render zero-script, CSP-hardened, XSS-escaped static HTML probe report."""
    prov = report["provenance"]
    src = prov["source"]
    meta = report["run_metadata"]
    summary = report["summary"]

    sections = [
        "<h1>EdgeEval-Bench · Device Probe</h1>",
        "<p class='subtitle'>Single-stream (concurrency=1) probe &amp; hardware-in-the-loop telemetry · Report v1</p>",
    ]
    if src["kind"] == "mock_simulation":
        sections.append(
            "<div class='banner mock'><strong>MOCK SIMULATION · 模拟回放</strong><br>"
            "Mock ADB / simulated clock replay only. Does NOT represent real Android device or model performance.</div>"
        )
    elif src["kind"] == "real_adb":
        sections.append(
            "<div class='banner warning'><strong>REAL ADB · HARDWARE-IN-THE-LOOP (UNVERIFIED)</strong><br>"
            "Single-stream HTTP + ADB sampled telemetry; NPU acceleration, airgap isolation, and statistical significance are not certified.</div>"
        )
    else:
        sections.append(
            "<div class='banner warning'><strong>HTTP ENDPOINT ONLY · NO ADB SAMPLING</strong><br>"
            "Single-stream HTTP telemetry without ADB memory, thermal, or Android LMK sampling.</div>"
        )

    if summary["lmk_detected"]:
        sections.append(
            "<div class='banner danger'><strong>PROCESS DISAPPEARED OR RESTARTED</strong><br>"
            "PID observation only; OOM/LMK cause is unverified without crash logs.</div>"
        )

    sections.append("<h2>Provenance &amp; Configuration</h2>")
    cfg_rows = [
        [_escape_html("source.kind"), _escape_html(src["kind"])],
        [_escape_html("timing_source"), _escape_html(src["timing_source"])],
        [_escape_html("concurrency"), _escape_html(meta["concurrency"])],
        [_escape_html("run_id"), _escape_html(meta["run_id"])],
        [_escape_html("suite"), _escape_html(meta["suite"])],
        [_escape_html("device"), _escape_html(meta["device"])],
        [_escape_html("model"), _escape_html(meta["model"])],
        [_escape_html("adb_attached / serial"), _escape_html(f"{src['adb_attached']} / {src['adb_serial']}")],
        [_escape_html("package"), _escape_html(src["package"])],
        [_escape_html("endpoint"), _escape_html(src["endpoint"])],
        [_escape_html("suite_sha256"), _escape_html(src["suite_sha256"])],
        [_escape_html("snapshot_sha256"), _escape_html(meta["snapshot_sha256"])],
    ]
    sections.append(_html_table(["Field", "Value"], cfg_rows))

    sections.append("<h2>Single-Stream Summary</h2>")
    ttft = summary["ttft_ms"]
    tps = summary["decode_tokens_per_s"]
    mem = summary["memory"]
    therm = summary["thermal"]
    tc = summary["tool_calling"]
    sum_rows = [
        [_escape_html("Cases (ok / error / oom / total)"),
         _escape_html(f"{summary['ok_count']} / {summary['error_count']} / {summary['oom_count']} / {summary['total_cases']}")],
        [_escape_html("TTFT p50 / p95 / mean (ms)"),
         _escape_html(f"{_html_num(ttft['p50'])} / {_html_num(ttft['p95'])} / {_html_num(ttft['mean'])}")],
        [_escape_html("Decode TPS mean / min / max"),
         _escape_html(f"{_html_num(tps['mean'])} / {_html_num(tps['min'])} / {_html_num(tps['max'])}")],
        [_escape_html("TPS change % (thermal causation unverified)"),
         _html_num(tps["tps_drop_pct"])],
        [_escape_html("Peak RSS / Peak PSS (MiB)"),
         _escape_html(f"{_html_num(mem['peak_rss_mib'])} / {_html_num(mem['peak_pss_mib'])}")],
        [_escape_html("Thermal max / min (°C)"),
         _escape_html(f"{_html_num(therm['max_temp_c'])} / {_html_num(therm['min_temp_c'])}")],
        [_escape_html("Process disappeared/restarted (legacy lmk_detected flag)"), _escape_html(summary["lmk_detected"])],
        [_escape_html("Tool calling (pass / eval / accuracy)"),
         _escape_html(f"{tc['passed_cases']} / {tc['evaluated_cases']} ({_html_num(tc['accuracy_rate'])})")],
        [_escape_html("Tool hallucinations (count / rate)"),
         _escape_html(f"{tc['hallucination_count']} ({_html_num(tc['hallucination_rate'])})")],
    ]
    sections.append(_html_table(["Metric", "Observed"], sum_rows))

    sections.append("<h2>Per-Case Telemetry</h2>")
    case_rows = []
    for item in report["cases"]:
        case_rows.append([
            _escape_html(item["turn_index"]),
            _escape_html(item["case_id"]),
            _escape_html(item["status"]),
            _html_num(item["duration_ms"]),
            _html_num(item["ttft_ms"]),
            _html_num(item["decode_tokens_per_s"]),
            _html_num(item["peak_rss_mib"]),
            _html_num(item["peak_pss_mib"]),
            _html_num(item["max_temp_c"]),
            _escape_html(item["lmk_detected"]),
            _html_num(item["tool_call_pass"]),
            _html_num(item["tool_call_error"]),
        ])
    sections.append(_html_table(
        ["Turn", "Case ID", "Status", "Duration (ms)", "TTFT (ms)", "Decode TPS",
         "Peak RSS (MiB)", "Peak PSS (MiB)", "Max Temp (°C)", "LMK", "Tool Pass", "Tool Error"],
        case_rows,
    ))

    sections.append("<footer>" + "<br>".join(_escape_html(line) for line in prov["limitations"]) + "</footer>")

    return (
        "<!doctype html>\n"
        "<html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>\n"
        f"<meta http-equiv=\"Content-Security-Policy\" content=\"{CSP}\">\n"
        "<title>EdgeEval-Bench · Device Probe Report</title><style>\n"
        "*{box-sizing:border-box}body{margin:0;background:#f2f5f8;color:#192536;font:15px/1.6 system-ui,sans-serif}\n"
        "main{max-width:1320px;margin:32px auto;padding:28px;background:#fff;border:1px solid #d5dfe9;border-radius:12px}\n"
        "h1{font-size:30px;margin:0}h2{font-size:20px;margin-top:28px;border-bottom:2px solid #dce6ee;padding-bottom:6px}\n"
        ".subtitle{color:#526477;margin-top:4px}.banner{padding:14px 18px;border-radius:8px;margin:14px 0}\n"
        ".warning{background:#fff0d7;border-left:5px solid #ac6500}.mock{background:#e8efff;border-left:5px solid #365fb0}\n"
        ".danger{background:#fee2e2;border-left:5px solid #dc2626}\n"
        ".table-wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}\n"
        "td,th{text-align:left;padding:9px;border:1px solid #dce3eb;vertical-align:top;overflow-wrap:anywhere}\n"
        "th{background:#eaf0f6}tbody tr:nth-child(even){background:#f7f9fb}\n"
        "footer{margin-top:28px;border-top:1px solid #dce3eb;padding-top:16px;color:#526477;font-size:13px}\n"
        "</style></head><body><main>" + "".join(sections) + "</main></body></html>\n"
    )


def build_device_reality_card(
    report: dict[str, Any], suite_doc: dict[str, Any], *, target_ms: float, elapsed_ms: Decimal,
    timing_source: str, stop_reason: str | None, timeout_seconds: float,
) -> dict[str, Any]:
    """Summarize fixed time windows without treating missing evidence as a pass."""
    target = _decimal_from_number(target_ms)
    width = min(Decimal(30_000), target / 2)
    source = report["provenance"]["source"]
    meta = report["run_metadata"]
    windows = {}
    for name, start, end in (("first", Decimal(0), width), ("last", target - width, target)):
        cases = [c for c in report["cases"] if (start < c["completed_ms"] <= end or
                                                name == "first" and c["completed_ms"] == 0)]
        samples = [s for s in report["adb_samples"] if start <= s["session_elapsed_ms"] <= end]
        metrics = {}
        for metric, rows, field, peak in (
            ("ttft_ms", cases, "ttft_ms", False),
            ("decode_tokens_per_s", cases, "decode_tokens_per_s", False),
            ("rss_mib", samples, "observed_rss_mib", True),
            ("pss_mib", samples, "pss_mib", True),
            ("max_temp_c", samples, "max_temp_c", True),
            ("tool_grammar_error_rate", [c for c in cases if c["tool_call_evaluated"]], "tool_grammar_error", False),
        ):
            values = [r[field] for r in rows if r[field] is not None and (field not in ("ttft_ms", "decode_tokens_per_s") or r["status"] == "ok")]
            metrics[metric] = {
                "value": (max(values) if peak else rounded(sum((Fraction(v) for v in values), Fraction()) / len(values))) if values else None,
                "count": len(values),
                "status": "unavailable" if not values else ("available" if len(values) == len(rows) else "partial"),
            }
            if metric == "ttft_ms" and values and any(c["ttft_source"] == "response_completion" for c in cases):
                metrics[metric]["status"] = "estimated"
            if metric == "decode_tokens_per_s" and values and any(c["decode_token_count_source"] == "emitted_chunks" or c["ttft_source"] == "response_completion" for c in cases):
                metrics[metric]["status"] = "estimated"
        windows[name] = {"start_ms": start, "end_ms": end, "request_count": len(cases),
                         "successful_request_count": sum(c["status"] == "ok" for c in cases),
                         "telemetry_sample_count": len(samples), "metrics": metrics}

    classifications = []
    for name in ("first", "last"):
        if any(m["status"] != "available" for m in windows[name]["metrics"].values()):
            classifications.append("baseline_partial" if name == "first" else "last_window_partial")
    if any(w["metrics"]["max_temp_c"]["value"] is None for w in windows.values()):
        classifications.append("missing_thermal")
    if any(w["metrics"][k]["value"] is None for w in windows.values() for k in ("rss_mib", "pss_mib")):
        classifications.append("missing_memory")
    if any(c["tool_grammar_error"] for c in report["cases"]):
        classifications.append("tool_grammar_error")
    if any(c["error_kind"] == "timeout" for c in report["cases"]):
        classifications.append("request_timeout")
    if any(c["status"] != "ok" for c in report["cases"]):
        classifications.append("inference_error")
    for state, classification in (("missing", "process_gone"), ("restarted", "process_restarted")):
        if any(s["process_state"] == state for s in report["adb_samples"]):
            classifications.append(classification)
    if report["sampling_errors"]:
        classifications.append("sampling_error")
    if len(report["adb_samples"]) >= MAX_SAMPLES:
        classifications.append("telemetry_sample_limit_reached")
    if stop_reason:
        classifications.append(stop_reason)
    reached = elapsed_ms >= target and stop_reason is None
    inference_kind = "http_endpoint" if source["endpoint"] else "mock_inference"
    telemetry_kind = source["kind"] if source["adb_attached"] else "unavailable"
    return {
        "schema_version": 1, "report_kind": "DeviceRealityCard", "session_id": meta["session_id"],
        "measurement_status": "complete" if reached and not any(c in classifications for c in
            ("baseline_partial", "last_window_partial", "sampling_error", "inference_error", "telemetry_sample_limit_reached")) else "partial",
        "quality_verdict": "not_evaluated",
        "session": {"requested_duration_ms": target, "elapsed_ms": elapsed_ms,
                    "overrun_ms": max(Decimal(0), elapsed_ms - target), "timing_source": timing_source,
                    "request_timeout_seconds": _decimal_from_number(timeout_seconds), "window_ms": width,
                    "completion_status": ("duration_reached_with_overrun" if elapsed_ms > target else "duration_reached") if reached else "incomplete",
                    "stop_reason": stop_reason, "request_count": len(report["cases"])},
        "fixed_configuration": {"model": meta["model"], "concurrency": 1, "suite": meta["suite"],
                                "suite_sha256": source["suite_sha256"],
                                "prompts_sha256": hashlib.sha256(report_json(suite_doc["cases"]).encode("utf-8")).hexdigest()},
        "provenance": {"verification": "unverified", "model_execution": "unverified",
                       "synthetic_mode": report["provenance"]["contains_mock"],
                       "inference_endpoint": {"kind": inference_kind, "url": source["endpoint"],
                                              "timing_source": timing_source, "placement": "unverified",
                                              "placement_evidence": None},
                       "telemetry": {"kind": telemetry_kind, "timing_source": source["timing_source"] if source["adb_attached"] else None,
                                     "serial": source["adb_serial"], "package": source["package"]},
                       "metric_sources": {"ttft_ms": inference_kind, "decode_tokens_per_s": inference_kind,
                                          "tool_grammar_error_rate": inference_kind, "rss_mib": telemetry_kind,
                                          "pss_mib": telemetry_kind, "max_temp_c": telemetry_kind}},
        "windows": windows, "classifications": classifications,
        "oom": {"detected": None, "status": "unverified", "reason": "PID disappearance/restart alone does not prove OOM or LMK; crash logs are not collected by this probe."},
        "failures": [{"session_id": c["session_id"], "turn_index": c["turn_index"], "case_id": c["case_id"],
                      "kind": c["error_kind"] or "inference_error", "error": c["error"]}
                     for c in report["cases"] if c["status"] != "ok"] + report["sampling_errors"],
        "limitations": ["Observation only: no automatic thermal, quality, or hardware acceptance verdict.",
                        "HTTP endpoint placement is unverified; attaching ADB does not prove on-device inference.",
                        "Windows use request completion timestamps; requests completed after target remain in the probe report but are excluded from the windows.",
                        "Memory/temperature values are window peaks; TTFT/TPS and tool grammar error rate are window means.",
                        "Without endpoint usage.completion_tokens, decode throughput counts emitted chunks and is marked estimated, not measured token TPS.",
                        "Non-streaming response completion is only an estimate of TTFT/TPS. Card RSS requires TOTAL RSS; legacy snapshot RSS may fall back to PSS/heaps.",
                        "A started request may overrun the target, bounded by its request timeout; telemetry command completion can add time.",
                        "Synthetic replay and local HTTP control tests are not physical thermal or memory-pressure evidence."],
    }


def render_device_reality_html(card: dict[str, Any]) -> str:
    """Render the same measured coverage as safe offline HTML."""
    rows = []
    for metric in card["windows"]["first"]["metrics"]:
        values = [card["windows"][name]["metrics"][metric] for name in ("first", "last")]
        rows.append([_escape_html(metric)] + [_escape_html(f"{v['value']} ({v['status']}, n={v['count']})") for v in values])
    metadata = {k: v for k, v in card.items() if k != "windows"}
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
            "<title>DeviceRealityCard</title><style>body{font:15px/1.6 system-ui;max-width:1100px;margin:24px auto;padding:16px}"
            "table{border-collapse:collapse;width:100%}td,th{border:1px solid #aaa;padding:8px;text-align:left}"
            "pre{white-space:pre-wrap;overflow-wrap:anywhere}</style></head><body><h1>DeviceRealityCard</h1>"
            "<p>Observation only · 观察结果，不代表设备或热稳定性验收通过。"
            + (" MOCK SIMULATION / SYNTHETIC TELEMETRY · 模拟数据。" if card["provenance"]["synthetic_mode"] else "")
            + " Inference endpoint placement: unverified.</p>"
            + _html_table(["Metric", "First window", "Last window"], rows)
            + "<pre>" + _escape_html(report_json(metadata)) + "</pre></body></html>\n")


def run_device_probe(
    *,
    suite_path: str | Path,
    endpoint: str | None = None,
    mock_fixture_path: str | Path | None = None,
    adb_serial: str | None = None,
    package: str | None = None,
    model_id: str | None = None,
    quant_label: str | None = None,
    device_label: str | None = None,
    run_id: str | None = None,
    timeout_seconds: float = 30.0,
    sample_interval_ms: int = 250,
    adb_transport: AdbTransport | None = None,
    duration_seconds: float | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Execute single-stream (concurrency=1) probe and return snapshot + probe reports."""
    if endpoint is None and mock_fixture_path is None:
        reject("E_ARGUMENT", "Either --endpoint or --mock-fixture is required", "arguments")
    if endpoint is not None and mock_fixture_path is not None:
        reject("E_ARGUMENT", "--endpoint and --mock-fixture are mutually exclusive", "arguments")
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or not (0 < timeout_seconds <= 3600):
        reject("E_ARGUMENT", "--timeout-seconds must be in (0, 3600]", "timeout_seconds")
    if type(sample_interval_ms) is not int or not (10 <= sample_interval_ms <= 60_000):
        reject("E_ARGUMENT", "--sample-interval-ms must be between 10 and 60000", "sample_interval_ms")
    if duration_seconds is not None:
        if type(duration_seconds) not in (int, float) or not math.isfinite(duration_seconds) or not 0 < duration_seconds <= 3600:
            reject("E_ARGUMENT", "--duration-seconds must be finite and in (0, 3600]", "duration_seconds")
        if model_id is None or quant_label is None:
            reject("E_ARGUMENT", "Sustained sessions require explicit --model and --quant labels", "arguments")
    inherited_session = os.environ.get("DROID_CHAOS_SESSION_ID")
    if inherited_session and session_id is not None and inherited_session != session_id:
        reject("E_ARGUMENT", "--session-id differs from the enclosing lease session", "session_id")
    effective_session = session_id if session_id is not None else (inherited_session if inherited_session is not None else f"session-{uuid.uuid4().hex}")
    if not isinstance(effective_session, str) or IDENTIFIER.fullmatch(effective_session) is None:
        reject("E_ARGUMENT", "--session-id must be an ASCII identifier (1-128 letters/digits/._-)", "session_id")

    if adb_serial is not None:
        validate_serial(adb_serial)
    if package is not None:
        validate_package(package)
    for opt_name, opt_val in (("model", model_id), ("quant", quant_label), ("device", device_label)):
        if opt_val is not None and (not isinstance(opt_val, str) or not opt_val.strip() or "\0" in opt_val):
            reject("E_ARGUMENT", f"--{opt_name} must be a nonblank string without NUL", opt_name)
    if run_id is not None and (not isinstance(run_id, str) or IDENTIFIER.fullmatch(run_id) is None):
        reject("E_ARGUMENT", "--run-id must be an ASCII identifier (1-128 letters/digits/._-)", "run_id")

    endpoint_info = validate_endpoint_url(endpoint) if endpoint is not None else None
    suite_doc, suite_name, suite_sha256 = parse_suite_file(suite_path)

    if adb_transport is not None:
        transport: AdbTransport | None = adb_transport
    elif mock_fixture_path is not None:
        mock_transport = MockAdbTransport.from_file(mock_fixture_path)
        if adb_serial is not None and adb_serial != mock_transport.serial:
            reject(
                "E_ARGUMENT",
                f"--adb {adb_serial!r} does not match mock fixture serial {mock_transport.serial!r}",
                "adb",
            )
        transport = mock_transport
    elif adb_serial is not None:
        transport = SubprocessAdbTransport(adb_serial)
    else:
        transport = None

    sampler: AdbSampler | None = None
    if transport is not None:
        sampler = AdbSampler(transport, package=package, timeout_ms=max(1, min(int(timeout_seconds * 1000), 10_000)),
                             session_id=effective_session)
        sampler.preflight()

    if transport is None:
        source_kind = "http_endpoint"
        timing_source = "wall_clock"
    elif transport.execution_mode == "mock_simulation":
        source_kind = "mock_simulation"
        timing_source = transport.timing_source
    else:
        source_kind = "real_adb"
        timing_source = transport.timing_source

    effective_model = model_id or "default-model"
    effective_quant = quant_label or "default"
    effective_device = device_label or (
        f"mock-{transport.serial}" if source_kind == "mock_simulation" and transport is not None
        else (f"adb-{transport.serial}" if transport is not None else "local-http-host")
    )
    device_os = (
        "Mock Android (simulated)" if source_kind == "mock_simulation"
        else ("Android (ADB)" if source_kind == "real_adb" else "Local HTTP host")
    )

    case_reports: list[dict[str, Any]] = []
    snapshot_cases: list[dict[str, Any]] = []
    snapshot_case_bytes = 2  # JSON array brackets; case bytes and commas are counted incrementally.
    # HTTP always uses the host monotonic clock, even with simulated ADB telemetry.
    session_clock = transport.now_ms if endpoint_info is None and isinstance(transport, MockAdbTransport) else lambda: time.monotonic_ns() / 1_000_000
    session_timing = "simulated_clock" if endpoint_info is None else "wall_clock"
    session_start_ms = session_clock()
    target_ms = duration_seconds * 1000 if duration_seconds is not None else None
    stop_reason = None
    sampling_errors: list[dict[str, Any]] = []
    idx = 0

    while (idx < len(suite_doc["cases"]) if target_ms is None else session_clock() - session_start_ms < target_ms):
        if idx >= 10_000:
            stop_reason = "request_limit_reached"
            break
        case = suite_doc["cases"][idx % len(suite_doc["cases"])]
        cid = case["case_id"]
        started_ms = session_clock() - session_start_ms
        case_samples: list[dict[str, Any]] = []
        stop_event = threading.Event()
        poll_thread: threading.Thread | None = None

        def _sample() -> None:
            assert sampler is not None
            try:
                sample = sampler.sample_once(case_id=cid)
                sample["session_elapsed_ms"] = _decimal_from_number(session_clock() - session_start_ms)
                case_samples.append(sample)
            except (EdgeEvalError, OSError) as exc:
                sampling_errors.append({"session_id": effective_session, "case_id": cid, "error": str(exc)})
                stop_event.set()

        if sampler is not None and transport is not None and transport.execution_mode == "real_adb" and endpoint_info is not None:
            def _poll_loop() -> None:
                while not stop_event.is_set():
                    _sample()
                    stop_event.wait(sample_interval_ms / 1000.0)
            poll_thread = threading.Thread(target=_poll_loop, daemon=True)
            poll_thread.start()

        try:
            if endpoint_info is not None:
                outcome = _invoke_endpoint(
                    endpoint_info,
                    case,
                    model_id=effective_model,
                    timeout_seconds=timeout_seconds,
                )
            else:
                assert isinstance(transport, MockAdbTransport)
                outcome = _invoke_mock_inference(transport, case, idx % len(suite_doc["cases"]), timeout_seconds=timeout_seconds)
            completed_ms = session_clock() - session_start_ms
        finally:
            if poll_thread is not None:
                stop_event.set()
                poll_thread.join()

        if sampler is not None and poll_thread is None:
            _sample()

        case_lmk = any(s["lmk_detected"] for s in case_samples)
        status = outcome["status"]
        if case_lmk and sampler is not None and sampler.last_pid is None and status == "ok":
            status = "error"
            outcome["error"] = "Target process missing; cause unverified"
            outcome["error_kind"] = "process_gone"

        rss_vals = [s["rss_mib"] for s in case_samples if s["rss_mib"] is not None]
        pss_vals = [s["pss_mib"] for s in case_samples if s["pss_mib"] is not None]
        temp_vals = [s["max_temp_c"] for s in case_samples if s["max_temp_c"] is not None]
        peak_rss = max(rss_vals) if rss_vals else None
        peak_pss = max(pss_vals) if pss_vals else None
        max_temp = max(temp_vals) if temp_vals else None

        tc_eval = (
            evaluate_tool_call(case, outcome.get("tool_calls") or [])
            if status == "ok"
            else {"evaluated": "expected_tool_call" in case, "pass": False if "expected_tool_call" in case else None,
                  "error": outcome.get("error") if "expected_tool_call" in case else None,
                  "hallucinated": False, "actual_name": None, "parsed_arguments": None}
        )

        snap_expected = (
            case["expected"]
            if "expected" in case
            else ({"name": case["expected_tool_call"]["name"], "tool_call_pass": True}
                  if "expected_tool_call" in case else None)
        )
        snap_metrics: dict[str, Any] = {}
        if outcome["ttft_ms"] is not None:
            snap_metrics["ttft_ms"] = outcome["ttft_ms"]
        if outcome["decode_tokens_per_s"] is not None:
            snap_metrics["decode_tokens_per_s"] = outcome["decode_tokens_per_s"]
        if peak_rss is not None:
            snap_metrics["peak_rss_mib"] = peak_rss

        snap_case: dict[str, Any] = {
            "case_id": cid if target_ms is None else f"turn-{idx + 1:05d}",
            "status": status,
            "expected": snap_expected,
            "metrics": snap_metrics,
        }
        if status == "ok":
            snap_case["actual"] = _resolve_actual_for_snapshot(case, outcome, tc_eval)
        snapshot_case_bytes += len(report_json(snap_case).encode("utf-8")) + bool(snapshot_cases)
        if snapshot_case_bytes > MAX_BYTES:
            reject("E_LIMIT", "Probe snapshot cases exceed the 16 MiB output budget; no artifacts were written", "snapshot")
        snapshot_cases.append(snap_case)

        case_reports.append({
            "session_id": effective_session,
            "case_id": cid,
            "turn_index": idx + 1,
            "status": status,
            "duration_ms": outcome["duration_ms"],
            "started_ms": _decimal_from_number(started_ms),
            "completed_ms": _decimal_from_number(completed_ms),
            "ttft_ms": outcome["ttft_ms"],
            "ttft_source": outcome.get("ttft_source"),
            "decode_tokens_per_s": outcome["decode_tokens_per_s"],
            "decode_token_count_source": outcome.get("token_count_source"),
            "completion_tokens": outcome["completion_tokens"],
            "peak_rss_mib": peak_rss,
            "peak_pss_mib": peak_pss,
            "max_temp_c": max_temp,
            "lmk_detected": case_lmk,
            "tool_call_evaluated": tc_eval["evaluated"],
            "tool_call_pass": tc_eval["pass"],
            "tool_call_error": tc_eval["error"],
            "tool_call_hallucinated": tc_eval["hallucinated"],
            "tool_grammar_error": (tc_eval["error"] in ("malformed_tool_arguments_json", "invalid_tool_arguments", "tool_arguments_not_object")
                                   if tc_eval["evaluated"] and outcome["status"] == "ok" and tc_eval["actual_name"] is not None
                                   and not str(tc_eval["error"]).startswith("wrong_tool_name:") else None),
            "error_kind": outcome.get("error_kind"),
            "error": outcome.get("error"),
        })
        idx += 1
        if target_ms is not None and session_clock() <= session_start_ms + started_ms:
            stop_reason = "no_clock_progress"
            break

    elapsed_ms = _decimal_from_number(session_clock() - session_start_ms)

    # Compute deterministic run_id if not provided
    results_digest = hashlib.sha256(
        report_json({"suite": suite_doc["suite"], "model": effective_model, "quant": effective_quant,
                     "device": effective_device, "source_kind": source_kind, "cases": snapshot_cases}).encode("utf-8")
    ).hexdigest()[:10]
    effective_run_id = run_id or f"probe-{_sanitize_identifier(effective_model)}-{results_digest}"

    claims = [
        f"probe_source:{source_kind}",
        f"timing_source:{timing_source}",
        "concurrency:1",
    ]
    if package is not None:
        claims.append(f"package:{package}")
    if transport is not None:
        claims.append(f"adb_serial:{transport.serial}")

    snapshot = {
        "schema_version": 1,
        "run_id": effective_run_id,
        "suite": suite_doc["suite"],
        "device": {"label": effective_device, "os": device_os},
        "model": {"label": effective_model, "revision": effective_quant},
        "runtime": {
            "label": "edgeeval-device-probe",
            "version": __version__,
        },
        "source": {
            "kind": "synthetic" if source_kind == "mock_simulation" else "imported",
            "description": (
                f"Single-stream device-probe output ({source_kind}, {timing_source})."
            ),
            "claims": claims,
        },
        "cases": snapshot_cases,
    }
    snapshot_text = report_json(snapshot) + "\n"
    snapshot_bytes = snapshot_text.encode("utf-8")
    if len(snapshot_bytes) > MAX_BYTES:
        reject("E_LIMIT", "Probe snapshot including metadata exceeds 16 MiB; no artifacts were written", "snapshot")
    parse_snapshot(snapshot_bytes, "snapshot")
    snapshot_sha256 = hashlib.sha256(snapshot_bytes).hexdigest()

    # Summaries
    ok_cases = [c for c in case_reports if c["status"] == "ok"]
    ttft_vals = sorted([c["ttft_ms"] for c in ok_cases if c["ttft_ms"] is not None])
    tps_vals = [c["decode_tokens_per_s"] for c in ok_cases if c["decode_tokens_per_s"] is not None]
    tps_stats = _compute_tps_drop(tps_vals)

    all_samples = sampler.samples if sampler is not None else []
    all_rss = [s["rss_mib"] for s in all_samples if s["rss_mib"] is not None]
    all_pss = [s["pss_mib"] for s in all_samples if s["pss_mib"] is not None]
    all_temps = [s["max_temp_c"] for s in all_samples if s["max_temp_c"] is not None]
    overall_lmk = (sampler.lmk_detected if sampler is not None else False) or any(c["lmk_detected"] for c in case_reports)

    tc_evaluated = [c for c in case_reports if c["tool_call_evaluated"]]
    tc_passed = sum(1 for c in tc_evaluated if c["tool_call_pass"] is True)
    tc_failed = len(tc_evaluated) - tc_passed
    tc_hallucinated = sum(1 for c in tc_evaluated if c["tool_call_hallucinated"])

    mock_sha = transport.fixture_sha256 if isinstance(transport, MockAdbTransport) else None
    mock_name = transport.fixture_name if isinstance(transport, MockAdbTransport) else None

    probe_report = {
        "report_schema_version": 1,
        "report_kind": "device_probe",
        "provenance": {
            "verification": "unverified",
            "contains_mock": source_kind == "mock_simulation",
            "source": {
                "kind": source_kind,
                "timing_source": timing_source,
                "adb_attached": transport is not None,
                "adb_serial": transport.serial if transport is not None else None,
                "package": package,
                "endpoint": endpoint_info["url"] if endpoint_info is not None else None,
                "suite_file": suite_name,
                "suite_sha256": suite_sha256,
                "mock_fixture_file": mock_name,
                "mock_fixture_sha256": mock_sha,
            },
            "limitations": PROBE_LIMITATIONS[source_kind],
        },
        "run_metadata": {
            "session_id": effective_session,
            "run_id": effective_run_id,
            "concurrency": 1,
            "suite": suite_doc["suite"],
            "device": snapshot["device"],
            "model": {"label": effective_model, "quant": effective_quant},
            "runtime": snapshot["runtime"],
            "snapshot_file": "snapshot.json",
            "snapshot_sha256": snapshot_sha256,
        },
        "summary": {
            "total_cases": len(case_reports),
            "ok_count": sum(1 for c in case_reports if c["status"] == "ok"),
            "error_count": sum(1 for c in case_reports if c["status"] == "error"),
            "oom_count": sum(1 for c in case_reports if c["status"] == "oom"),
            "ttft_ms": {
                "count": len(ttft_vals),
                "p50": _percentile(ttft_vals, 50),
                "p95": _percentile(ttft_vals, 95),
                "mean": rounded(sum((Fraction(x) for x in ttft_vals), Fraction()) / len(ttft_vals)) if ttft_vals else None,
            },
            "decode_tokens_per_s": {
                "count": len(tps_vals),
                "mean": rounded(sum((Fraction(x) for x in tps_vals), Fraction()) / len(tps_vals)) if tps_vals else None,
                "min": min(tps_vals) if tps_vals else None,
                "max": max(tps_vals) if tps_vals else None,
                **tps_stats,
            },
            "memory": {
                "peak_rss_mib": max(all_rss) if all_rss else None,
                "peak_pss_mib": max(all_pss) if all_pss else None,
                "sample_count": len(all_samples),
            },
            "thermal": {
                "max_temp_c": max(all_temps) if all_temps else None,
                "min_temp_c": min(all_temps) if all_temps else None,
                "sample_count": len(all_temps),
                "samples_c": all_temps,
            },
            "lmk_detected": overall_lmk,
            "tool_calling": {
                "evaluated_cases": len(tc_evaluated),
                "passed_cases": tc_passed,
                "failed_cases": tc_failed,
                "accuracy_rate": rounded(Fraction(tc_passed, len(tc_evaluated))) if tc_evaluated else None,
                "hallucination_count": tc_hallucinated,
                "hallucination_rate": rounded(Fraction(tc_hallucinated, len(tc_evaluated))) if tc_evaluated else None,
            },
        },
        "cases": case_reports,
        "adb_samples": all_samples,
        "sampling_errors": sampling_errors,
    }

    probe_report_text = report_json(probe_report) + "\n"
    probe_html_text = render_probe_html(probe_report)

    result = {
        "snapshot": snapshot,
        "snapshot_text": snapshot_text,
        "probe_report": probe_report,
        "probe_report_text": probe_report_text,
        "probe_html_text": probe_html_text,
    }
    if target_ms is not None:
        card = build_device_reality_card(probe_report, suite_doc, target_ms=target_ms, elapsed_ms=elapsed_ms,
                                        timing_source=session_timing, stop_reason=stop_reason,
                                        timeout_seconds=timeout_seconds)
        result.update(device_reality_card=card, device_reality_card_text=report_json(card) + "\n",
                      device_reality_html_text=render_device_reality_html(card))
    return result
