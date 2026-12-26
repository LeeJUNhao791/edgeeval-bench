"""Offline deterministic reasoning-token budget, truncation, and degeneration-loop gate (`think-budget`)."""

from __future__ import annotations

from collections import Counter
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
    _number,
    parse_strict_json,
    reject,
    rounded,
)
from .report import report_json
from .tool_drift import (
    MAX_CASES,
    VALID_FORMATS,
    redact_path,
    redact_text,
)

THINK_BUDGET_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "script-src 'none'; base-uri 'none'; form-action 'none'"
)

DEFAULT_MAX_THINK_RATIO = Decimal("4.0")
DEFAULT_MAX_THINK_RATIO_INCREASE = Decimal("2.0")
DEFAULT_MAX_UNCLOSED_CASES = 0
DEFAULT_MAX_LOOP_CASES = 0

RULE_DESCRIPTIONS = {
    "TB101": "Reasoning token or think-to-answer ratio bloat exceeded threshold",
    "TB201": "Unclosed thinking tag truncation or max-length answer starvation",
    "TB301": "Low-bit quantization n-gram or sentence/clause repetition loop",
}

THINK_BUDGET_LIMITATIONS = [
    "Offline trace audit only; all input reasoning traces, usage fields, and labels are unverified.",
    "Token counts are labeled 'exact' only when derived directly from usage.reasoning_tokens and completion/answer tokens; otherwise a deterministic char/word heuristic ('estimated') is used.",
    "Detects structural thinking-token bloat, unclosed-tag starvation, and lexical repetition loops; does not execute models, verify tokenizer identity, or score reasoning correctness.",
]

# Supported inline thinking tag families: (canonical_label, open_regex, close_regex)
_THINK_TAG_SPECS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    ("<think>", re.compile(r"<think(?:\s+[^>]*)?>", re.IGNORECASE), re.compile(r"</think\s*>", re.IGNORECASE)),
    ("<|thought|>", re.compile(r"<\|thought\|>", re.IGNORECASE), re.compile(r"<\|/thought\|>", re.IGNORECASE)),
    ("<thought>", re.compile(r"<thought(?:\s+[^>]*)?>", re.IGNORECASE), re.compile(r"</thought\s*>", re.IGNORECASE)),
)

_ESTIMATE_TOKEN_RE = re.compile(
    r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]|[A-Za-z0-9_]+|[^\s\w]"
)
_LOOP_WORD_RE = re.compile(
    r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]|[A-Za-z0-9_]+"
)
_CLAUSE_SPLIT_RE = re.compile(r"[\n.!?;。！？；]+")

_MAX_LOOP_SCAN_TOKENS = 4000
_MAX_CYCLIC_PERIOD = 40
_CLAUSE_WINDOW_SIZE = 12


def parse_nonneg_decimal_arg(token: str, option: str, maximum: Decimal) -> Decimal:
    """Parse a bounded non-negative finite JSON decimal CLI argument."""
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", token, re.ASCII) is None:
        reject("E_ARGUMENT", f"--{option} must be a finite number in [0, {maximum}]", option.replace("-", "_"))
    value = Decimal(_number(token))
    if not Decimal(0) <= value <= maximum:
        reject("E_ARGUMENT", f"--{option} must be between 0 and {maximum}", option.replace("-", "_"))
    return value


def parse_nonneg_int_arg(token: str, option: str, maximum: int) -> int:
    """Parse a bounded non-negative integer CLI argument."""
    if len(token) > 10 or re.fullmatch(r"[0-9]+", token, re.ASCII) is None:
        reject("E_ARGUMENT", f"--{option} must be an integer from 0 to {maximum}", option.replace("-", "_"))
    value = int(token)
    if not 0 <= value <= maximum:
        reject("E_ARGUMENT", f"--{option} must be an integer from 0 to {maximum}", option.replace("-", "_"))
    return value


def _check_relative_symlink_components(path: Path, display: str, label: str) -> None:
    """Reject symlinked path components on relative paths to block symlink-escape traversal."""
    if path.is_symlink():
        reject("E_SYMLINK", f"Refusing symlink path for {label}", display)
    if not path.is_absolute():
        cur = Path()
        for part in path.parts:
            cur = cur / part
            if cur.is_symlink():
                reject("E_SYMLINK", f"Refusing symlink traversal component for {label}", display)


def preflight_think_budget_out(out: str | Path) -> Path:
    """Verify `--out` is a new non-symlink path whose parent exists and is not a symlink."""
    raw_path = Path(out)
    display = redact_path(raw_path)
    out_path = raw_path.absolute()
    if os.path.lexists(out_path):
        reject("E_OUTPUT_EXISTS", "Output target already exists; choose a new directory", display)
    if not raw_path.is_absolute():
        cur = Path()
        for part in raw_path.parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                reject("E_SYMLINK", "Refusing symlink traversal component in --out parent", display)
    if out_path.parent.is_symlink():
        reject("E_SYMLINK", "Refusing symlink parent directory for --out", display)
    if not out_path.parent.is_dir():
        reject("E_IO", f"Output parent directory does not exist: {redact_path(out_path.parent)}", display)
    return out_path


def _read_trace_file_bytes(path: str | Path, label: str) -> tuple[bytes, str, str]:
    """Read a regular non-symlink trace file with bounded size; return (raw, display_path, sha256)."""
    display = redact_path(path)
    p = Path(path)
    _check_relative_symlink_components(p, display, label)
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


def _validate_optional_int(value: Any, loc: str, maximum: int = 10_000_000) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0 or value > maximum:
        reject("E_SCHEMA", f"Expected nonnegative integer <= {maximum} or null", loc)
    return value


def _validate_optional_str(value: Any, loc: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        reject("E_SCHEMA", "Expected string or null", loc)
    return value


def _parse_usage_field(usage: Any, loc: str) -> dict[str, int | None] | None:
    if usage is None:
        return None
    if not isinstance(usage, dict):
        reject("E_SCHEMA", "usage must be an object or null", loc)
    prompt_tokens = _validate_optional_int(usage.get("prompt_tokens"), f"{loc}.prompt_tokens")
    completion_tokens = _validate_optional_int(usage.get("completion_tokens"), f"{loc}.completion_tokens")
    reasoning_tokens = _validate_optional_int(usage.get("reasoning_tokens"), f"{loc}.reasoning_tokens")
    answer_tokens = _validate_optional_int(usage.get("answer_tokens"), f"{loc}.answer_tokens")
    total_tokens = _validate_optional_int(usage.get("total_tokens"), f"{loc}.total_tokens")

    details = usage.get("completion_tokens_details")
    if details is not None:
        if not isinstance(details, dict):
            reject("E_SCHEMA", "completion_tokens_details must be an object or null", f"{loc}.completion_tokens_details")
        nested_reasoning = _validate_optional_int(
            details.get("reasoning_tokens"),
            f"{loc}.completion_tokens_details.reasoning_tokens",
        )
        if reasoning_tokens is None:
            reasoning_tokens = nested_reasoning
        elif nested_reasoning is not None and nested_reasoning != reasoning_tokens:
            reject(
                "E_SCHEMA",
                "Conflicting reasoning_tokens between usage and completion_tokens_details",
                loc,
            )

    if reasoning_tokens is not None and completion_tokens is not None and reasoning_tokens > completion_tokens:
        reject("E_SCHEMA", "usage.reasoning_tokens cannot exceed usage.completion_tokens", loc)
    if (
        reasoning_tokens is not None
        and answer_tokens is not None
        and completion_tokens is not None
        and reasoning_tokens + answer_tokens != completion_tokens
    ):
        reject("E_SCHEMA", "usage.reasoning_tokens + usage.answer_tokens must equal usage.completion_tokens", loc)

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "answer_tokens": answer_tokens,
        "total_tokens": total_tokens,
    }


def load_reasoning_traces_jsonl(path: str | Path, label: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load and validate JSONL reasoning trace records with strict bounded JSON per line."""
    raw, display, digest = _read_trace_file_bytes(path, label)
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

        ctx = _validate_optional_int(obj.get("context_tokens"), f"{loc}.context_tokens")
        _validate_optional_str(obj.get("prompt"), f"{loc}.prompt")
        reasoning_content = _validate_optional_str(obj.get("reasoning_content"), f"{loc}.reasoning_content")
        reasoning_alias = _validate_optional_str(obj.get("reasoning"), f"{loc}.reasoning")
        if reasoning_content is None:
            reasoning_content = reasoning_alias

        content = _validate_optional_str(obj.get("content"), f"{loc}.content")
        assistant_text = _validate_optional_str(obj.get("assistant_text"), f"{loc}.assistant_text")
        raw_output = _validate_optional_str(obj.get("raw_output"), f"{loc}.raw_output")
        finish_reason = _validate_optional_str(obj.get("finish_reason"), f"{loc}.finish_reason")

        tool_calls = obj.get("tool_calls")
        if tool_calls is not None and not isinstance(tool_calls, list):
            reject("E_SCHEMA", "tool_calls must be an array or null", f"{loc}.tool_calls")

        usage = _parse_usage_field(obj.get("usage"), f"{loc}.usage")

        records.append({
            "index": len(records),
            "line": line_no,
            "case_id": cid,
            "context_tokens": ctx,
            "reasoning_content": reasoning_content,
            "content": content,
            "assistant_text": assistant_text,
            "raw_output": raw_output,
            "tool_calls": tool_calls if tool_calls is not None else [],
            "finish_reason": finish_reason,
            "usage": usage,
        })

    if not records:
        reject("E_SCHEMA", "JSONL trace file must contain at least one record", display)

    info = {
        "path": display,
        "sha256": digest,
        "case_count": len(records),
    }
    return records, info


def estimate_tokens(text: str) -> int:
    """Deterministic char/word/CJK heuristic token estimator (stdlib only)."""
    if not text:
        return 0
    stripped = text.strip()
    if not stripped:
        return 0
    char_est = (len(stripped) + 3) // 4
    word_est = len(_ESTIMATE_TOKEN_RE.findall(stripped))
    return max(1, (char_est + word_est + 1) // 2)


def _extract_inline_think_blocks(text: str) -> dict[str, Any]:
    """Scan inline thinking tags (<think>, <|thought|>, <thought>) deterministically."""
    if not text:
        return {
            "think_text": "",
            "answer_text": "",
            "tag_styles": [],
            "has_unclosed_tag": False,
            "unclosed_tag_style": None,
        }

    think_parts: list[str] = []
    answer_parts: list[str] = []
    tag_styles: list[str] = []
    has_unclosed_tag = False
    unclosed_tag_style: str | None = None

    pos = 0
    n = len(text)
    saw_any_open = False

    while pos < n:
        earliest_open: tuple[int, str, re.Match[str], re.Pattern[str]] | None = None
        for label, open_re, close_re in _THINK_TAG_SPECS:
            m = open_re.search(text, pos)
            if m is not None:
                if earliest_open is None or m.start() < earliest_open[0]:
                    earliest_open = (m.start(), label, m, close_re)

        if earliest_open is None:
            # Handle prefilled-open template case (no opening tag, only a closing tag)
            if not saw_any_open and pos == 0:
                earliest_close: tuple[int, str, re.Match[str]] | None = None
                for label, _, close_re in _THINK_TAG_SPECS:
                    cm = close_re.search(text, pos)
                    if cm is not None:
                        if earliest_close is None or cm.start() < earliest_close[0]:
                            earliest_close = (cm.start(), label, cm)
                if earliest_close is not None:
                    _, close_label, cm = earliest_close
                    think_parts.append(text[:cm.start()])
                    answer_parts.append(text[cm.end():])
                    if close_label not in tag_styles:
                        tag_styles.append(close_label)
                    pos = n
                    break
            answer_parts.append(text[pos:])
            break

        saw_any_open = True
        _, label, open_match, close_re = earliest_open
        if open_match.start() > pos:
            answer_parts.append(text[pos:open_match.start()])
        if label not in tag_styles:
            tag_styles.append(label)

        close_match = close_re.search(text, open_match.end())
        if close_match is None:
            has_unclosed_tag = True
            unclosed_tag_style = label
            think_parts.append(text[open_match.end():])
            pos = n
            break

        think_parts.append(text[open_match.end():close_match.start()])
        pos = close_match.end()

    return {
        "think_text": "\n".join(part for part in think_parts if part).strip(),
        "answer_text": "\n".join(part for part in answer_parts if part).strip(),
        "tag_styles": tag_styles,
        "has_unclosed_tag": has_unclosed_tag,
        "unclosed_tag_style": unclosed_tag_style,
    }


def _snippet(text: str, limit: int = 120) -> str:
    clean = " ".join(redact_text(text).split())
    return clean if len(clean) <= limit else clean[: limit - 3] + "..."


def _detect_loop_in_section(text: str, section: str) -> dict[str, Any] | None:
    """Detect low-bit quantization repetition loops via cyclic n-grams, clause windows, and tail collapse."""
    if not text or not text.strip():
        return None

    # 1. Sliding-window sentence / clause repetition
    raw_clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c.strip()]
    norm_clauses: list[tuple[str, str]] = []
    for raw_clause in raw_clauses[:600]:
        toks = _LOOP_WORD_RE.findall(raw_clause.lower())
        if len(toks) >= 4:
            norm_clauses.append((" ".join(toks), raw_clause))

    if len(norm_clauses) >= 3:
        best_clause: tuple[int, str] | None = None
        for idx in range(len(norm_clauses)):
            window = norm_clauses[idx : idx + _CLAUSE_WINDOW_SIZE]
            counts = Counter(norm for norm, _ in window)
            top_norm, top_count = counts.most_common(1)[0]
            if top_count >= 3:
                sample_raw = next(raw for norm, raw in window if norm == top_norm)
                if best_clause is None or top_count > best_clause[0]:
                    best_clause = (top_count, sample_raw)
        if best_clause is not None:
            return {
                "section": section,
                "detector": "clause_repetition_window",
                "repeat_count": best_clause[0],
                "window_size": _CLAUSE_WINDOW_SIZE,
                "sample": _snippet(best_clause[1], 100),
            }

    # Tokenize words/numbers/CJK for n-gram loop checks
    tokens = _LOOP_WORD_RE.findall(text.lower())
    if len(tokens) > _MAX_LOOP_SCAN_TOKENS:
        half = _MAX_LOOP_SCAN_TOKENS // 2
        tokens = tokens[:half] + tokens[-half:]
    n = len(tokens)
    if n < 6:
        return None

    # 2. Exact consecutive cyclic n-gram detector (minimal period first, O(N * P))
    max_p = min(_MAX_CYCLIC_PERIOD, n // 3)
    for period in range(1, max_p + 1):
        required_copies = 6 if period <= 2 else (4 if period == 3 else 3)
        required_run = (required_copies - 1) * period
        match_run = 0
        best_run = 0
        best_end = -1
        for i in range(period, n):
            if tokens[i] == tokens[i - period]:
                match_run += 1
                if match_run > best_run:
                    best_run = match_run
                    best_end = i
            else:
                match_run = 0
        if best_run >= required_run and best_end >= 0:
            phrase_tokens = tokens[best_end - period + 1 : best_end + 1]
            repeat_count = 1 + (best_run // period)
            is_trailing = best_end >= n - period - 2
            return {
                "section": section,
                "detector": "trailing_cyclic_ngram" if is_trailing else "cyclic_ngram_loop",
                "ngram_period": period,
                "repeat_count": repeat_count,
                "trailing": is_trailing,
                "sample": _snippet(" ".join(phrase_tokens), 100),
            }

    # 3. Trailing sliding-window 4-gram diversity collapse
    tail = tokens[-120:]
    if len(tail) >= 40:
        four_grams = [tuple(tail[i : i + 4]) for i in range(len(tail) - 3)]
        total_ngrams = len(four_grams)
        counts = Counter(four_grams)
        top_gram, top_count = counts.most_common(1)[0]
        unique_ratio = Fraction(len(counts), total_ngrams)
        if top_count >= 4 and unique_ratio < Fraction(45, 100):
            return {
                "section": section,
                "detector": "trailing_ngram_collapse",
                "ngram_period": 4,
                "repeat_count": top_count,
                "unique_4gram_ratio": rounded(unique_ratio),
                "trailing": True,
                "sample": _snippet(" ".join(top_gram), 100),
            }

    return None


def _count_case_tokens(
    *,
    think_text: str,
    answer_text: str,
    tool_calls: list[Any],
    has_unclosed_tag: bool,
    usage: dict[str, int | None] | None,
) -> tuple[int, int, int, str]:
    """Return (think_tokens, answer_tokens, total_output_tokens, token_source)."""
    if usage is not None:
        r_tok = usage["reasoning_tokens"]
        c_tok = usage["completion_tokens"]
        a_tok = usage["answer_tokens"]
        if r_tok is not None and c_tok is not None:
            return r_tok, c_tok - r_tok, c_tok, "exact"
        if r_tok is not None and a_tok is not None:
            return r_tok, a_tok, r_tok + a_tok, "exact"
        if c_tok is not None and not think_text and not has_unclosed_tag and r_tok is None:
            return 0, c_tok, c_tok, "exact"

    think_est = estimate_tokens(think_text)
    answer_est = estimate_tokens(answer_text)
    if tool_calls:
        answer_est += estimate_tokens(report_json(tool_calls))
    return think_est, answer_est, think_est + answer_est, "estimated"


def evaluate_reasoning_case(
    record: dict[str, Any],
    *,
    max_think_ratio: Decimal | None,
    max_think_tokens: int | None,
) -> dict[str, Any]:
    """Parse and evaluate a single reasoning trace record against TB101/TB201/TB301."""
    explicit_reasoning = record["reasoning_content"]
    primary_text = (
        record["content"]
        if record["content"] is not None
        else (record["assistant_text"] if record["assistant_text"] is not None else (record["raw_output"] or ""))
    )
    if primary_text == "" and record["raw_output"]:
        primary_text = record["raw_output"]

    inline = _extract_inline_think_blocks(primary_text)
    inline_think = inline["think_text"]
    answer_text = inline["answer_text"]
    tag_styles: list[str] = list(inline["tag_styles"])
    has_unclosed_tag: bool = inline["has_unclosed_tag"]
    unclosed_tag_style: str | None = inline["unclosed_tag_style"]

    if explicit_reasoning is not None and explicit_reasoning.strip():
        # Check if explicit reasoning itself accidentally carries an unclosed tag
        exp_scan = _extract_inline_think_blocks(explicit_reasoning)
        if exp_scan["has_unclosed_tag"]:
            has_unclosed_tag = True
            unclosed_tag_style = unclosed_tag_style or exp_scan["unclosed_tag_style"]
            exp_body = exp_scan["think_text"] or explicit_reasoning
        else:
            exp_body = exp_scan["think_text"] if exp_scan["tag_styles"] else explicit_reasoning
        if "reasoning_content" not in tag_styles:
            tag_styles.insert(0, "reasoning_content")
        think_text = "\n".join(p for p in (exp_body.strip(), inline_think) if p)
    else:
        think_text = inline_think

    tool_calls = record["tool_calls"]
    finish_reason = record["finish_reason"]
    usage = record["usage"]

    think_tokens, answer_tokens, total_output_tokens, token_source = _count_case_tokens(
        think_text=think_text,
        answer_text=answer_text,
        tool_calls=tool_calls,
        has_unclosed_tag=has_unclosed_tag,
        usage=usage,
    )

    if answer_tokens > 0:
        ratio_frac: Fraction | None = Fraction(think_tokens, answer_tokens)
        ratio_dec: Decimal | None = rounded(ratio_frac)
    elif think_tokens == 0:
        ratio_frac = Fraction(0)
        ratio_dec = Decimal("0")
    else:
        ratio_frac = None
        ratio_dec = None

    has_final_output = bool(answer_text.strip()) or bool(tool_calls) or (token_source == "exact" and answer_tokens > 0)
    finish_len = (finish_reason or "").strip().lower() in ("length", "max_tokens")
    length_starved = finish_len and (bool(think_text) or think_tokens > 0) and not has_final_output
    is_unclosed = has_unclosed_tag or length_starved

    # Check TB301 repetition loops on thinking block first, then answer block
    loop_details = _detect_loop_in_section(think_text, "thinking")
    if loop_details is None:
        loop_details = _detect_loop_in_section(answer_text, "answer")
    loop_detected = loop_details is not None

    findings: list[dict[str, str]] = []

    # Per-case TB101 checks
    if max_think_tokens is not None and think_tokens > max_think_tokens:
        findings.append({
            "rule": "TB101",
            "message": (
                f"Thinking token count {think_tokens} ({token_source}) exceeds "
                f"--max-think-tokens {max_think_tokens}"
            ),
            "detail": f"think_tokens={think_tokens}, answer_tokens={answer_tokens}, source={token_source}",
        })
    if max_think_ratio is not None:
        if ratio_frac is not None and ratio_frac > Fraction(max_think_ratio):
            findings.append({
                "rule": "TB101",
                "message": (
                    f"Think-to-answer ratio {_trim_dec(ratio_dec)}x ({think_tokens}/{answer_tokens} {token_source} tokens) "
                    f"exceeds --max-think-ratio {_trim_dec(max_think_ratio)}x"
                ),
                "detail": f"think_tokens={think_tokens}, answer_tokens={answer_tokens}, ratio={_trim_dec(ratio_dec)}",
            })
        elif ratio_frac is None and think_tokens > 0:
            findings.append({
                "rule": "TB101",
                "message": (
                    f"Unbounded think-to-answer ratio ({think_tokens} {token_source} think tokens with 0 answer tokens)"
                ),
                "detail": f"think_tokens={think_tokens}, answer_tokens=0, source={token_source}",
            })

    # Per-case TB201 checks
    if is_unclosed:
        if has_unclosed_tag and length_starved:
            tb201_msg = (
                f"Unclosed {unclosed_tag_style} tag truncated at finish_reason={redact_text(finish_reason or 'length')} "
                f"with empty final answer/tool_calls"
            )
        elif has_unclosed_tag:
            tb201_msg = f"Unclosed {unclosed_tag_style} thinking tag without matching closing delimiter"
        else:
            tb201_msg = (
                f"Answer starvation: finish_reason={redact_text(finish_reason or 'length')} inside thinking block "
                f"with empty final answer and no tool_calls"
            )
        findings.append({
            "rule": "TB201",
            "message": tb201_msg,
            "detail": _snippet(think_text or primary_text, 100),
        })

    # Per-case TB301 checks
    if loop_detected and loop_details is not None:
        det = loop_details["detector"]
        sec = loop_details["section"]
        reps = loop_details["repeat_count"]
        sample = loop_details["sample"]
        if "ngram_period" in loop_details:
            tb301_msg = (
                f'Repetition loop ({det}) in {sec}: {loop_details["ngram_period"]}-gram repeated {reps}x ("{sample}")'
            )
        else:
            tb301_msg = f'Repetition loop ({det}) in {sec}: clause repeated {reps}x within window ("{sample}")'
        findings.append({
            "rule": "TB301",
            "message": tb301_msg,
            "detail": sample,
        })

    rules_triggered = sorted({f["rule"] for f in findings})
    tag_style = "+".join(tag_styles) if tag_styles else "none"

    return {
        "case_id": record["case_id"],
        "index": record["index"],
        "context_tokens": record["context_tokens"],
        "tag_style": tag_style,
        "finish_reason": redact_text(finish_reason) if finish_reason is not None else None,
        "token_source": token_source,
        "think_tokens": think_tokens,
        "answer_tokens": answer_tokens,
        "total_output_tokens": total_output_tokens,
        "think_to_answer_ratio": ratio_dec,
        "_exact_ratio": ratio_frac,
        "has_unclosed_think": is_unclosed,
        "answer_starved": think_tokens > 0 and answer_tokens == 0,
        "loop_detected": loop_detected,
        "loop_details": loop_details,
        "passed": len(findings) == 0,
        "rules_triggered": rules_triggered,
        "findings": findings,
    }


def _summarize_side(cases: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(cases)
    passed = sum(1 for c in cases if c["passed"])
    flagged = total - passed
    exact_cases = sum(1 for c in cases if c["token_source"] == "exact")
    estimated_cases = total - exact_cases
    if exact_cases == total:
        token_source_summary = "exact"
    elif estimated_cases == total:
        token_source_summary = "estimated"
    else:
        token_source_summary = "mixed"

    total_think = sum(c["think_tokens"] for c in cases)
    total_answer = sum(c["answer_tokens"] for c in cases)
    mean_think_frac = Fraction(total_think, total)
    mean_answer_frac = Fraction(total_answer, total)
    max_think = max(c["think_tokens"] for c in cases)

    valid_ratios: list[Fraction] = [c["_exact_ratio"] for c in cases if c["_exact_ratio"] is not None]
    zero_answer_cases = sum(1 for c in cases if c["answer_starved"])
    if valid_ratios:
        mean_ratio_frac: Fraction | None = sum(valid_ratios, Fraction()) / len(valid_ratios)
        max_ratio_frac: Fraction | None = max(valid_ratios)
    else:
        mean_ratio_frac = None
        max_ratio_frac = None

    agg_ratio_frac: Fraction | None = (
        Fraction(total_think, total_answer)
        if total_answer > 0
        else (Fraction(0) if total_think == 0 else None)
    )

    unclosed_cases = sum(1 for c in cases if c["has_unclosed_think"])
    unclosed_rate_pp_frac = Fraction(unclosed_cases * 100, total)
    loop_cases = sum(1 for c in cases if c["loop_detected"])
    loop_rate_pp_frac = Fraction(loop_cases * 100, total)

    rule_finding_counts = {code: 0 for code in ("TB101", "TB201", "TB301")}
    rule_case_counts = {code: 0 for code in ("TB101", "TB201", "TB301")}
    for c in cases:
        for f in c["findings"]:
            if f["rule"] in rule_finding_counts:
                rule_finding_counts[f["rule"]] += 1
        for code in c["rules_triggered"]:
            if code in rule_case_counts:
                rule_case_counts[code] += 1

    return {
        "total_cases": total,
        "passed_cases": passed,
        "flagged_cases": flagged,
        "token_source_summary": token_source_summary,
        "exact_token_cases": exact_cases,
        "estimated_token_cases": estimated_cases,
        "total_think_tokens": total_think,
        "total_answer_tokens": total_answer,
        "mean_think_tokens": rounded(mean_think_frac),
        "mean_answer_tokens": rounded(mean_answer_frac),
        "max_think_tokens": max_think,
        "mean_think_to_answer_ratio": rounded(mean_ratio_frac) if mean_ratio_frac is not None else None,
        "aggregate_think_to_answer_ratio": rounded(agg_ratio_frac) if agg_ratio_frac is not None else None,
        "max_think_to_answer_ratio": rounded(max_ratio_frac) if max_ratio_frac is not None else None,
        "zero_answer_cases": zero_answer_cases,
        "unclosed_cases": unclosed_cases,
        "unclosed_rate_pp": rounded(unclosed_rate_pp_frac),
        "loop_cases": loop_cases,
        "loop_rate_pp": rounded(loop_rate_pp_frac),
        "rule_finding_counts": rule_finding_counts,
        "rule_case_counts": rule_case_counts,
        "_exact_mean_think": mean_think_frac,
        "_exact_mean_answer": mean_answer_frac,
        "_exact_mean_ratio": mean_ratio_frac,
        "_exact_unclosed_rate_pp": unclosed_rate_pp_frac,
        "_exact_loop_rate_pp": loop_rate_pp_frac,
    }


def _resolve_thresholds(
    *,
    has_baseline: bool,
    max_think_ratio: Decimal | None,
    max_think_tokens: int | None,
    max_think_ratio_increase: Decimal | None,
    max_unclosed_cases: int | None,
    max_unclosed_rate_pp: Decimal | None,
    max_unclosed_rate_increase_pp: Decimal | None,
    max_loop_cases: int | None,
    max_loop_rate_pp: Decimal | None,
    max_loop_rate_increase_pp: Decimal | None,
) -> dict[str, Any]:
    if not has_baseline:
        if max_think_ratio_increase is not None:
            reject("E_ARGUMENT", "--max-think-ratio-increase requires --baseline", "max_think_ratio_increase")
        if max_unclosed_rate_increase_pp is not None:
            reject("E_ARGUMENT", "--max-unclosed-rate-increase-pp requires --baseline", "max_unclosed_rate_increase_pp")
        if max_loop_rate_increase_pp is not None:
            reject("E_ARGUMENT", "--max-loop-rate-increase-pp requires --baseline", "max_loop_rate_increase_pp")

    any_custom = any(
        val is not None
        for val in (
            max_think_ratio,
            max_think_tokens,
            max_think_ratio_increase,
            max_unclosed_cases,
            max_unclosed_rate_pp,
            max_unclosed_rate_increase_pp,
            max_loop_cases,
            max_loop_rate_pp,
            max_loop_rate_increase_pp,
        )
    )

    # Apply sane strict defaults per rule family only when no threshold in that family was specified.
    if max_think_ratio is None and max_think_tokens is None and max_think_ratio_increase is None:
        max_think_ratio = DEFAULT_MAX_THINK_RATIO
        if has_baseline:
            max_think_ratio_increase = DEFAULT_MAX_THINK_RATIO_INCREASE

    if max_unclosed_cases is None and max_unclosed_rate_pp is None and max_unclosed_rate_increase_pp is None:
        max_unclosed_cases = DEFAULT_MAX_UNCLOSED_CASES

    if max_loop_cases is None and max_loop_rate_pp is None and max_loop_rate_increase_pp is None:
        max_loop_cases = DEFAULT_MAX_LOOP_CASES

    return {
        "threshold_mode": "custom" if any_custom else "default",
        "max_think_ratio": max_think_ratio,
        "max_think_tokens": max_think_tokens,
        "max_think_ratio_increase": max_think_ratio_increase,
        "max_unclosed_cases": max_unclosed_cases,
        "max_unclosed_rate_pp": max_unclosed_rate_pp,
        "max_unclosed_rate_increase_pp": max_unclosed_rate_increase_pp,
        "max_loop_cases": max_loop_cases,
        "max_loop_rate_pp": max_loop_rate_pp,
        "max_loop_rate_increase_pp": max_loop_rate_increase_pp,
    }


def run_think_budget(
    *,
    candidate_path: str | Path,
    baseline_path: str | Path | None = None,
    max_think_ratio: Decimal | None = None,
    max_think_tokens: int | None = None,
    max_think_ratio_increase: Decimal | None = None,
    max_unclosed_cases: int | None = None,
    max_unclosed_rate_pp: Decimal | None = None,
    max_unclosed_rate_increase_pp: Decimal | None = None,
    max_loop_cases: int | None = None,
    max_loop_rate_pp: Decimal | None = None,
    max_loop_rate_increase_pp: Decimal | None = None,
) -> dict[str, Any]:
    """Execute offline reasoning-token budget, truncation, and loop regression gate."""
    has_baseline = baseline_path is not None
    thresholds = _resolve_thresholds(
        has_baseline=has_baseline,
        max_think_ratio=max_think_ratio,
        max_think_tokens=max_think_tokens,
        max_think_ratio_increase=max_think_ratio_increase,
        max_unclosed_cases=max_unclosed_cases,
        max_unclosed_rate_pp=max_unclosed_rate_pp,
        max_unclosed_rate_increase_pp=max_unclosed_rate_increase_pp,
        max_loop_cases=max_loop_cases,
        max_loop_rate_pp=max_loop_rate_pp,
        max_loop_rate_increase_pp=max_loop_rate_increase_pp,
    )

    cand_records, cand_info = load_reasoning_traces_jsonl(candidate_path, "--candidate")
    cand_eval = [
        evaluate_reasoning_case(
            rec,
            max_think_ratio=thresholds["max_think_ratio"],
            max_think_tokens=thresholds["max_think_tokens"],
        )
        for rec in cand_records
    ]
    cand_sum = _summarize_side(cand_eval)

    base_eval: list[dict[str, Any]] | None = None
    base_info: dict[str, Any] | None = None
    base_sum: dict[str, Any] | None = None
    if baseline_path is not None:
        base_records, base_info = load_reasoning_traces_jsonl(baseline_path, "--baseline")
        base_eval = [
            evaluate_reasoning_case(
                rec,
                max_think_ratio=thresholds["max_think_ratio"],
                max_think_tokens=thresholds["max_think_tokens"],
            )
            for rec in base_records
        ]
        base_sum = _summarize_side(base_eval)

    # Paired deltas (exact rationals before rounding)
    deltas_exact: dict[str, Any] | None = None
    deltas_out: dict[str, Any] | None = None
    base_by_id = {c["case_id"]: c for c in base_eval} if base_eval is not None else {}
    cand_by_id = {c["case_id"]: c for c in cand_eval}
    paired_ids = sorted(base_by_id.keys() & cand_by_id.keys()) if base_eval is not None else []

    if base_sum is not None:
        think_tok_delta = cand_sum["_exact_mean_think"] - base_sum["_exact_mean_think"]
        ans_tok_delta = cand_sum["_exact_mean_answer"] - base_sum["_exact_mean_answer"]
        if cand_sum["_exact_mean_ratio"] is not None and base_sum["_exact_mean_ratio"] is not None:
            ratio_delta_frac: Fraction | None = cand_sum["_exact_mean_ratio"] - base_sum["_exact_mean_ratio"]
        else:
            ratio_delta_frac = None
        unclosed_rate_delta = cand_sum["_exact_unclosed_rate_pp"] - base_sum["_exact_unclosed_rate_pp"]
        loop_rate_delta = cand_sum["_exact_loop_rate_pp"] - base_sum["_exact_loop_rate_pp"]
        deltas_exact = {
            "ratio_delta": ratio_delta_frac,
            "unclosed_rate_delta_pp": unclosed_rate_delta,
            "loop_rate_delta_pp": loop_rate_delta,
        }
        deltas_out = {
            "mean_think_tokens_delta": rounded(think_tok_delta),
            "mean_answer_tokens_delta": rounded(ans_tok_delta),
            "mean_think_to_answer_ratio_delta": rounded(ratio_delta_frac) if ratio_delta_frac is not None else None,
            "unclosed_cases_delta": cand_sum["unclosed_cases"] - base_sum["unclosed_cases"],
            "unclosed_rate_delta_pp": rounded(unclosed_rate_delta),
            "loop_cases_delta": cand_sum["loop_cases"] - base_sum["loop_cases"],
            "loop_rate_delta_pp": rounded(loop_rate_delta),
        }

    # Exact rational gate evaluation across TB101, TB201, TB301
    gate_findings: list[dict[str, Any]] = []

    # --- TB101 Gate Checks ---
    if thresholds["max_think_ratio"] is not None:
        lim_ratio = Fraction(thresholds["max_think_ratio"])
        obs_ratio = cand_sum["_exact_mean_ratio"]
        if obs_ratio is not None and obs_ratio > lim_ratio:
            gate_findings.append({
                "rule": "TB101",
                "reason": "max_think_ratio_exceeded",
                "observed": cand_sum["mean_think_to_answer_ratio"],
                "limit": thresholds["max_think_ratio"],
                "message": (
                    f"Candidate mean think-to-answer ratio {_trim_dec(cand_sum['mean_think_to_answer_ratio'])}x "
                    f"exceeds --max-think-ratio {_trim_dec(thresholds['max_think_ratio'])}x"
                ),
            })
        elif obs_ratio is None and cand_sum["total_think_tokens"] > 0:
            gate_findings.append({
                "rule": "TB101",
                "reason": "unbounded_think_ratio",
                "observed": None,
                "limit": thresholds["max_think_ratio"],
                "message": (
                    f"Candidate produced {cand_sum['total_think_tokens']} thinking tokens with 0 answer tokens "
                    f"across all cases (unbounded ratio > --max-think-ratio {_trim_dec(thresholds['max_think_ratio'])}x)"
                ),
            })

    if thresholds["max_think_tokens"] is not None:
        if cand_sum["max_think_tokens"] > thresholds["max_think_tokens"]:
            over_count = sum(1 for c in cand_eval if c["think_tokens"] > thresholds["max_think_tokens"])
            gate_findings.append({
                "rule": "TB101",
                "reason": "max_think_tokens_exceeded",
                "observed": cand_sum["max_think_tokens"],
                "limit": thresholds["max_think_tokens"],
                "message": (
                    f"Candidate peak think_tokens {cand_sum['max_think_tokens']} "
                    f"({over_count} case(s) over cap) exceeds --max-think-tokens {thresholds['max_think_tokens']}"
                ),
            })

    if thresholds["max_think_ratio_increase"] is not None and deltas_exact is not None and base_sum is not None:
        lim_inc = Fraction(thresholds["max_think_ratio_increase"])
        obs_inc = deltas_exact["ratio_delta"]
        if obs_inc is not None and obs_inc > lim_inc:
            gate_findings.append({
                "rule": "TB101",
                "reason": "max_think_ratio_increase_exceeded",
                "observed": deltas_out["mean_think_to_answer_ratio_delta"] if deltas_out else None,
                "limit": thresholds["max_think_ratio_increase"],
                "message": (
                    f"Mean think-to-answer ratio increase {_signed_ratio(deltas_out['mean_think_to_answer_ratio_delta'])} "
                    f"(baseline {_trim_dec(base_sum['mean_think_to_answer_ratio'])}x -> "
                    f"candidate {_trim_dec(cand_sum['mean_think_to_answer_ratio'])}x) "
                    f"exceeds --max-think-ratio-increase {_trim_dec(thresholds['max_think_ratio_increase'])}x"
                ),
            })
        elif obs_inc is None and cand_sum["total_think_tokens"] > 0 and base_sum["_exact_mean_ratio"] is not None:
            gate_findings.append({
                "rule": "TB101",
                "reason": "unbounded_think_ratio_increase",
                "observed": None,
                "limit": thresholds["max_think_ratio_increase"],
                "message": (
                    "Candidate mean think-to-answer ratio became unbounded (0 answer tokens across all cases) "
                    f"vs baseline {_trim_dec(base_sum['mean_think_to_answer_ratio'])}x"
                ),
            })

    # --- TB201 Gate Checks ---
    if thresholds["max_unclosed_cases"] is not None:
        if cand_sum["unclosed_cases"] > thresholds["max_unclosed_cases"]:
            gate_findings.append({
                "rule": "TB201",
                "reason": "max_unclosed_cases_exceeded",
                "observed": cand_sum["unclosed_cases"],
                "limit": thresholds["max_unclosed_cases"],
                "message": (
                    f"Candidate unclosed/starved cases {cand_sum['unclosed_cases']}/{cand_sum['total_cases']} "
                    f"({_pct_pp(cand_sum['unclosed_rate_pp'])}) exceeds --max-unclosed-cases {thresholds['max_unclosed_cases']}"
                ),
            })

    if thresholds["max_unclosed_rate_pp"] is not None:
        if cand_sum["_exact_unclosed_rate_pp"] > Fraction(thresholds["max_unclosed_rate_pp"]):
            gate_findings.append({
                "rule": "TB201",
                "reason": "max_unclosed_rate_pp_exceeded",
                "observed": cand_sum["unclosed_rate_pp"],
                "limit": thresholds["max_unclosed_rate_pp"],
                "message": (
                    f"Candidate unclosed/starved rate {_pct_pp(cand_sum['unclosed_rate_pp'])} "
                    f"({cand_sum['unclosed_cases']}/{cand_sum['total_cases']}) exceeds "
                    f"--max-unclosed-rate-pp {_trim_dec(thresholds['max_unclosed_rate_pp'])}pp"
                ),
            })

    if thresholds["max_unclosed_rate_increase_pp"] is not None and deltas_exact is not None and deltas_out is not None:
        if deltas_exact["unclosed_rate_delta_pp"] > Fraction(thresholds["max_unclosed_rate_increase_pp"]):
            gate_findings.append({
                "rule": "TB201",
                "reason": "max_unclosed_rate_increase_pp_exceeded",
                "observed": deltas_out["unclosed_rate_delta_pp"],
                "limit": thresholds["max_unclosed_rate_increase_pp"],
                "message": (
                    f"Unclosed/starved rate increase {_signed_pp(deltas_out['unclosed_rate_delta_pp'])} exceeds "
                    f"--max-unclosed-rate-increase-pp {_trim_dec(thresholds['max_unclosed_rate_increase_pp'])}pp"
                ),
            })

    # --- TB301 Gate Checks ---
    if thresholds["max_loop_cases"] is not None:
        if cand_sum["loop_cases"] > thresholds["max_loop_cases"]:
            gate_findings.append({
                "rule": "TB301",
                "reason": "max_loop_cases_exceeded",
                "observed": cand_sum["loop_cases"],
                "limit": thresholds["max_loop_cases"],
                "message": (
                    f"Candidate repetition-loop cases {cand_sum['loop_cases']}/{cand_sum['total_cases']} "
                    f"({_pct_pp(cand_sum['loop_rate_pp'])}) exceeds --max-loop-cases {thresholds['max_loop_cases']}"
                ),
            })

    if thresholds["max_loop_rate_pp"] is not None:
        if cand_sum["_exact_loop_rate_pp"] > Fraction(thresholds["max_loop_rate_pp"]):
            gate_findings.append({
                "rule": "TB301",
                "reason": "max_loop_rate_pp_exceeded",
                "observed": cand_sum["loop_rate_pp"],
                "limit": thresholds["max_loop_rate_pp"],
                "message": (
                    f"Candidate repetition-loop rate {_pct_pp(cand_sum['loop_rate_pp'])} "
                    f"({cand_sum['loop_cases']}/{cand_sum['total_cases']}) exceeds "
                    f"--max-loop-rate-pp {_trim_dec(thresholds['max_loop_rate_pp'])}pp"
                ),
            })

    if thresholds["max_loop_rate_increase_pp"] is not None and deltas_exact is not None and deltas_out is not None:
        if deltas_exact["loop_rate_delta_pp"] > Fraction(thresholds["max_loop_rate_increase_pp"]):
            gate_findings.append({
                "rule": "TB301",
                "reason": "max_loop_rate_increase_pp_exceeded",
                "observed": deltas_out["loop_rate_delta_pp"],
                "limit": thresholds["max_loop_rate_increase_pp"],
                "message": (
                    f"Repetition-loop rate increase {_signed_pp(deltas_out['loop_rate_delta_pp'])} exceeds "
                    f"--max-loop-rate-increase-pp {_trim_dec(thresholds['max_loop_rate_increase_pp'])}pp"
                ),
            })

    gate_violation_counts = {code: 0 for code in ("TB101", "TB201", "TB301")}
    for gf in gate_findings:
        gate_violation_counts[gf["rule"]] += 1

    overall_rule_counts = {
        code: cand_sum["rule_finding_counts"][code] + gate_violation_counts[code]
        for code in ("TB101", "TB201", "TB301")
    }
    rules_triggered = sorted({code for code, count in overall_rule_counts.items() if count > 0})
    gate_status = "fail" if gate_findings else "pass"

    # Worst-case highlights
    ratio_candidates = [c for c in cand_eval if c["_exact_ratio"] is not None]
    highest_ratio_case = (
        max(ratio_candidates, key=lambda c: (c["_exact_ratio"], c["think_tokens"], -c["index"]))
        if ratio_candidates
        else None
    )
    highest_tokens_case = max(cand_eval, key=lambda c: (c["think_tokens"], -c["index"]))
    first_unclosed_case = next((c for c in cand_eval if c["has_unclosed_think"]), None)
    first_loop_case = next((c for c in cand_eval if c["loop_detected"]), None)

    worst_cases = {
        "highest_think_ratio": (
            {
                "case_id": highest_ratio_case["case_id"],
                "think_tokens": highest_ratio_case["think_tokens"],
                "answer_tokens": highest_ratio_case["answer_tokens"],
                "think_to_answer_ratio": highest_ratio_case["think_to_answer_ratio"],
                "token_source": highest_ratio_case["token_source"],
            }
            if highest_ratio_case is not None
            else None
        ),
        "highest_think_tokens": {
            "case_id": highest_tokens_case["case_id"],
            "think_tokens": highest_tokens_case["think_tokens"],
            "answer_tokens": highest_tokens_case["answer_tokens"],
            "think_to_answer_ratio": highest_tokens_case["think_to_answer_ratio"],
            "token_source": highest_tokens_case["token_source"],
        },
        "first_unclosed": (
            {
                "case_id": first_unclosed_case["case_id"],
                "tag_style": first_unclosed_case["tag_style"],
                "finish_reason": first_unclosed_case["finish_reason"],
                "think_tokens": first_unclosed_case["think_tokens"],
            }
            if first_unclosed_case is not None
            else None
        ),
        "first_loop": (
            {
                "case_id": first_loop_case["case_id"],
                "detector": first_loop_case["loop_details"]["detector"],
                "section": first_loop_case["loop_details"]["section"],
                "repeat_count": first_loop_case["loop_details"]["repeat_count"],
                "sample": first_loop_case["loop_details"]["sample"],
            }
            if first_loop_case is not None and first_loop_case["loop_details"] is not None
            else None
        ),
    }

    cand_summary_out = {k: v for k, v in cand_sum.items() if not k.startswith("_")}
    base_summary_out = {k: v for k, v in base_sum.items() if not k.startswith("_")} if base_sum is not None else None

    cases_out: list[dict[str, Any]] = []
    for c in cand_eval:
        entry: dict[str, Any] = {
            "case_id": c["case_id"],
            "context_tokens": c["context_tokens"],
            "tag_style": c["tag_style"],
            "finish_reason": c["finish_reason"],
            "token_source": c["token_source"],
            "think_tokens": c["think_tokens"],
            "answer_tokens": c["answer_tokens"],
            "total_output_tokens": c["total_output_tokens"],
            "think_to_answer_ratio": c["think_to_answer_ratio"],
            "has_unclosed_think": c["has_unclosed_think"],
            "answer_starved": c["answer_starved"],
            "loop_detected": c["loop_detected"],
            "loop_details": c["loop_details"],
            "passed": c["passed"],
            "rules_triggered": c["rules_triggered"],
            "findings": c["findings"],
        }
        if base_eval is not None:
            b = base_by_id.get(c["case_id"])
            if b is not None:
                entry["baseline_think_tokens"] = b["think_tokens"]
                entry["baseline_answer_tokens"] = b["answer_tokens"]
                entry["baseline_think_to_answer_ratio"] = b["think_to_answer_ratio"]
                if c["_exact_ratio"] is not None and b["_exact_ratio"] is not None:
                    entry["think_ratio_delta"] = rounded(c["_exact_ratio"] - b["_exact_ratio"])
                else:
                    entry["think_ratio_delta"] = None
            else:
                entry["baseline_think_tokens"] = None
                entry["baseline_answer_tokens"] = None
                entry["baseline_think_to_answer_ratio"] = None
                entry["think_ratio_delta"] = None
        cases_out.append(entry)

    return {
        "report_schema_version": 1,
        "report_kind": "think_budget",
        "tool_version": __version__,
        "status": gate_status,
        "exit_code": 0 if gate_status == "pass" else 3,
        "mode": "paired_comparison" if base_eval is not None else "single_audit",
        "thresholds": thresholds,
        "inputs": {
            "baseline": base_info,
            "candidate": cand_info,
        },
        "summary": {
            "candidate": cand_summary_out,
            "baseline": base_summary_out,
            "paired_case_count": len(paired_ids) if base_eval is not None else None,
            "deltas": deltas_out,
            "rule_counts": overall_rule_counts,
            "gate_violation_counts": gate_violation_counts,
            "rules_triggered": rules_triggered,
        },
        "worst_cases": worst_cases,
        "gate_findings": gate_findings,
        "cases": cases_out,
        "provenance": {
            "verification": "unverified",
            "offline": True,
            "limitations": THINK_BUDGET_LIMITATIONS,
        },
    }


def _trim_dec(value: Decimal | int | None) -> str:
    if value is None:
        return "N/A"
    if type(value) is int:
        return str(value)
    token = format(value, "f")
    return token.rstrip("0").rstrip(".") if "." in token else token


def _ratio_str(value: Decimal | None) -> str:
    if value is None:
        return "unbounded"
    val = rounded(Fraction(value))
    return f"{val:.2f}x"


def _signed_ratio(delta: Decimal | None) -> str:
    if delta is None:
        return "N/A"
    sign = "+" if delta >= 0 else ""
    return f"{sign}{delta:.2f}x"


def _pct_pp(rate_pp: Decimal | None) -> str:
    if rate_pp is None:
        return "N/A"
    return f"{rate_pp:.1f}%"


def _signed_pp(delta_pp: Decimal | None) -> str:
    if delta_pp is None:
        return "N/A"
    sign = "+" if delta_pp >= 0 else ""
    return f"{sign}{delta_pp:.1f}pp"


def render_text(report: dict[str, Any]) -> str:
    """Render concise deterministic plain-text CLI summary."""
    status = report["status"].upper()
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    deltas = s["deltas"]
    th = report["thresholds"]

    lines = [
        f"EdgeEval-Bench think-budget v{report['tool_version']} | STATUS: {status} (exit {report['exit_code']})",
        f"Candidate: {report['inputs']['candidate']['path']} ({cand['total_cases']} cases, tokens={cand['token_source_summary']})",
    ]
    if base is not None and report["inputs"]["baseline"] is not None:
        lines.append(
            f"Baseline:  {report['inputs']['baseline']['path']} ({base['total_cases']} cases, tokens={base['token_source_summary']})"
        )

    active_limits: list[str] = []
    if th["max_think_ratio"] is not None:
        active_limits.append(f"max_think_ratio={_trim_dec(th['max_think_ratio'])}x")
    if th["max_think_tokens"] is not None:
        active_limits.append(f"max_think_tokens={th['max_think_tokens']}")
    if th["max_think_ratio_increase"] is not None:
        active_limits.append(f"max_ratio_inc={_trim_dec(th['max_think_ratio_increase'])}x")
    if th["max_unclosed_cases"] is not None:
        active_limits.append(f"max_unclosed_cases={th['max_unclosed_cases']}")
    if th["max_unclosed_rate_pp"] is not None:
        active_limits.append(f"max_unclosed_rate={_trim_dec(th['max_unclosed_rate_pp'])}pp")
    if th["max_unclosed_rate_increase_pp"] is not None:
        active_limits.append(f"max_unclosed_inc={_trim_dec(th['max_unclosed_rate_increase_pp'])}pp")
    if th["max_loop_cases"] is not None:
        active_limits.append(f"max_loop_cases={th['max_loop_cases']}")
    if th["max_loop_rate_pp"] is not None:
        active_limits.append(f"max_loop_rate={_trim_dec(th['max_loop_rate_pp'])}pp")
    if th["max_loop_rate_increase_pp"] is not None:
        active_limits.append(f"max_loop_inc={_trim_dec(th['max_loop_rate_increase_pp'])}pp")
    lines.append(f"Limits:    {', '.join(active_limits)} ({th['threshold_mode']})")

    gv = s["gate_violation_counts"]
    cc = cand["rule_case_counts"]
    lines.append(
        f"Rules:     TB101={cc['TB101']} cases ({gv['TB101']} gate) | "
        f"TB201={cc['TB201']} cases ({gv['TB201']} gate) | "
        f"TB301={cc['TB301']} cases ({gv['TB301']} gate)"
    )

    lines.append("")
    lines.append("Budget & Stability Metrics:")
    if base is not None and deltas is not None:
        lines.append("  Metric                  Baseline          Candidate         Delta")
        b_mt = f"{base['mean_think_tokens']:.1f}"
        c_mt = f"{cand['mean_think_tokens']:.1f}"
        b_ma = f"{base['mean_answer_tokens']:.1f}"
        c_ma = f"{cand['mean_answer_tokens']:.1f}"
        lines.append(
            f"  Mean think tokens       {b_mt:<17} {c_mt:<17} {deltas['mean_think_tokens_delta']:+.1f}"
        )
        lines.append(
            f"  Mean answer tokens      {b_ma:<17} {c_ma:<17} {deltas['mean_answer_tokens_delta']:+.1f}"
        )
        lines.append(
            f"  Mean think:answer       {_ratio_str(base['mean_think_to_answer_ratio']):<17} "
            f"{_ratio_str(cand['mean_think_to_answer_ratio']):<17} {_signed_ratio(deltas['mean_think_to_answer_ratio_delta'])}"
        )
        b_unc = f"{base['unclosed_cases']}/{base['total_cases']} ({_pct_pp(base['unclosed_rate_pp'])})"
        c_unc = f"{cand['unclosed_cases']}/{cand['total_cases']} ({_pct_pp(cand['unclosed_rate_pp'])})"
        lines.append(f"  Unclosed <think>        {b_unc:<17} {c_unc:<17} {_signed_pp(deltas['unclosed_rate_delta_pp'])}")
        b_loop = f"{base['loop_cases']}/{base['total_cases']} ({_pct_pp(base['loop_rate_pp'])})"
        c_loop = f"{cand['loop_cases']}/{cand['total_cases']} ({_pct_pp(cand['loop_rate_pp'])})"
        lines.append(f"  Repetition loops        {b_loop:<17} {c_loop:<17} {_signed_pp(deltas['loop_rate_delta_pp'])}")
    else:
        lines.append("  Metric                  Candidate")
        lines.append(f"  Mean think tokens       {cand['mean_think_tokens']:.1f} (max={cand['max_think_tokens']})")
        lines.append(f"  Mean answer tokens      {cand['mean_answer_tokens']:.1f}")
        lines.append(f"  Mean think:answer       {_ratio_str(cand['mean_think_to_answer_ratio'])}")
        lines.append(f"  Unclosed <think>        {cand['unclosed_cases']}/{cand['total_cases']} ({_pct_pp(cand['unclosed_rate_pp'])})")
        lines.append(f"  Repetition loops        {cand['loop_cases']}/{cand['total_cases']} ({_pct_pp(cand['loop_rate_pp'])})")

    if report["gate_findings"]:
        lines.append("")
        lines.append("Gate Violations:")
        for gf in report["gate_findings"]:
            lines.append(f"  [{gf['rule']}] {gf['message']}")

    flagged_cases = [c for c in report["cases"] if not c["passed"]]
    if flagged_cases:
        lines.append("")
        lines.append("Flagged Cases:")
        for c in flagged_cases:
            for f in c["findings"]:
                lines.append(
                    f"  [{f['rule']}] {c['case_id']} (think={c['think_tokens']}, ans={c['answer_tokens']}, "
                    f"src={c['token_source']}): {f['message']}"
                )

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
        f"# EdgeEval-Bench `think-budget` Report — **{status}**",
        "",
        f"- **Exit code**: `{report['exit_code']}`",
        f"- **Mode**: `{report['mode']}` (`thresholds={th['threshold_mode']}`)",
        f"- **Candidate**: `{report['inputs']['candidate']['path']}` (`{cand['total_cases']}` cases, token counts: `{cand['token_source_summary']}`)",
    ]
    if base is not None and report["inputs"]["baseline"] is not None:
        lines.append(
            f"- **Baseline**: `{report['inputs']['baseline']['path']}` (`{base['total_cases']}` cases, token counts: `{base['token_source_summary']}`)"
        )

    lines.extend(["", "## Summary Metrics", ""])
    if base is not None and deltas is not None:
        lines.extend(["| Metric | Baseline | Candidate | Delta |", "|---|---:|---:|---:|"])
        lines.append(
            f"| Mean think tokens | {base['mean_think_tokens']:.1f} | {cand['mean_think_tokens']:.1f} | {deltas['mean_think_tokens_delta']:+.1f} |"
        )
        lines.append(
            f"| Mean answer tokens | {base['mean_answer_tokens']:.1f} | {cand['mean_answer_tokens']:.1f} | {deltas['mean_answer_tokens_delta']:+.1f} |"
        )
        lines.append(
            f"| Mean think:answer ratio | {_ratio_str(base['mean_think_to_answer_ratio'])} | {_ratio_str(cand['mean_think_to_answer_ratio'])} | {_signed_ratio(deltas['mean_think_to_answer_ratio_delta'])} |"
        )
        lines.append(
            f"| Unclosed `<think>` starvation (`TB201`) | {base['unclosed_cases']}/{base['total_cases']} ({_pct_pp(base['unclosed_rate_pp'])}) | {cand['unclosed_cases']}/{cand['total_cases']} ({_pct_pp(cand['unclosed_rate_pp'])}) | {_signed_pp(deltas['unclosed_rate_delta_pp'])} |"
        )
        lines.append(
            f"| Repetition loops (`TB301`) | {base['loop_cases']}/{base['total_cases']} ({_pct_pp(base['loop_rate_pp'])}) | {cand['loop_cases']}/{cand['total_cases']} ({_pct_pp(cand['loop_rate_pp'])}) | {_signed_pp(deltas['loop_rate_delta_pp'])} |"
        )
    else:
        lines.extend(["| Metric | Candidate |", "|---|---:|"])
        lines.append(f"| Mean think tokens | {cand['mean_think_tokens']:.1f} (max `{cand['max_think_tokens']}`) |")
        lines.append(f"| Mean answer tokens | {cand['mean_answer_tokens']:.1f} |")
        lines.append(f"| Mean think:answer ratio | {_ratio_str(cand['mean_think_to_answer_ratio'])} |")
        lines.append(
            f"| Unclosed `<think>` starvation (`TB201`) | {cand['unclosed_cases']}/{cand['total_cases']} ({_pct_pp(cand['unclosed_rate_pp'])}) |"
        )
        lines.append(
            f"| Repetition loops (`TB301`) | {cand['loop_cases']}/{cand['total_cases']} ({_pct_pp(cand['loop_rate_pp'])}) |"
        )

    lines.extend(["", "## Rule Summary", "", "| Rule | Description | Flagged Cases | Gate Violations |", "|---|---|---:|---:|"])
    for code in ("TB101", "TB201", "TB301"):
        lines.append(
            f"| `{code}` | {RULE_DESCRIPTIONS[code]} | {cand['rule_case_counts'][code]} | {s['gate_violation_counts'][code]} |"
        )

    if report["gate_findings"]:
        lines.extend(["", "## Gate Violations", ""])
        for gf in report["gate_findings"]:
            lines.append(f"- **`{gf['rule']}`** (`{gf['reason']}`): {gf['message']}")

    lines.extend([
        "",
        "## Per-Case Audit",
        "",
        "| Case | Tag Style | Token Source | Think | Answer | Ratio | Unclosed | Loop | Rules |",
        "|---|---|---|---:|---:|---:|---|---|---|",
    ])
    for c in report["cases"]:
        ratio_cell = _ratio_str(c["think_to_answer_ratio"])
        rules_cell = ", ".join(c["rules_triggered"]) if c["rules_triggered"] else "OK"
        lines.append(
            f"| `{c['case_id']}` | `{c['tag_style']}` | `{c['token_source']}` | {c['think_tokens']} | "
            f"{c['answer_tokens']} | {ratio_cell} | {'YES' if c['has_unclosed_think'] else 'no'} | "
            f"{'YES' if c['loop_detected'] else 'no'} | `{rules_cell}` |"
        )

    flagged_cases = [c for c in report["cases"] if not c["passed"]]
    if flagged_cases:
        lines.extend(["", "## Flagged Case Findings", "", "| Case | Rule | Message |", "|---|---|---|"])
        for c in flagged_cases:
            for f in c["findings"]:
                msg = f["message"].replace("|", "\\|")
                lines.append(f"| `{c['case_id']}` | `{f['rule']}` | {msg} |")

    lines.extend([
        "",
        "---",
        "",
        "*Offline unverified reasoning-trace audit; zero network calls or model execution.*",
    ])
    return "\n".join(lines) + "\n"


def _esc(value: Any) -> str:
    text = value if isinstance(value, str) else report_json(value)
    return html.escape(text, quote=True).encode("utf-8", "xmlcharrefreplace").decode("utf-8")


def _html_table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<div class='table-wrap'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def _bar_height(value: float, max_value: float, chart_height: float) -> float:
    if max_value <= 0 or value <= 0:
        return 0.0
    return min(chart_height, max(2.0, (value / max_value) * chart_height))


def _render_summary_svg(report: dict[str, Any]) -> str:
    """Render a zero-script inline pure-SVG summary chart comparing baseline vs candidate."""
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    th = report["thresholds"]
    gv = s["gate_violation_counts"]

    # Panel 1 values: Think:Answer Ratio
    cand_ratio_f = float(cand["mean_think_to_answer_ratio"]) if cand["mean_think_to_answer_ratio"] is not None else 0.0
    base_ratio_f = (
        float(base["mean_think_to_answer_ratio"])
        if base is not None and base["mean_think_to_answer_ratio"] is not None
        else 0.0
    )
    limit_ratio_f = float(th["max_think_ratio"]) if th["max_think_ratio"] is not None else 0.0
    ratio_scale = max(cand_ratio_f, base_ratio_f, limit_ratio_f, 4.0) * 1.15

    # Panel 2 values: Unclosed Rate (%)
    cand_unc_f = float(cand["unclosed_rate_pp"])
    base_unc_f = float(base["unclosed_rate_pp"]) if base is not None else 0.0
    unc_scale = max(cand_unc_f, base_unc_f, 25.0) * 1.15
    unc_scale = min(100.0, max(unc_scale, 20.0))

    # Panel 3 values: Loop Rate (%)
    cand_loop_f = float(cand["loop_rate_pp"])
    base_loop_f = float(base["loop_rate_pp"]) if base is not None else 0.0
    loop_scale = max(cand_loop_f, base_loop_f, 25.0) * 1.15
    loop_scale = min(100.0, max(loop_scale, 20.0))

    chart_top = 68.0
    chart_h = 124.0
    chart_bot = chart_top + chart_h

    def panel_svg(
        x0: float,
        title: str,
        rule: str,
        base_val: float | None,
        cand_val: float,
        base_label: str,
        cand_label: str,
        scale_max: float,
        failed: bool,
        limit_val: float | None = None,
        limit_label: str | None = None,
    ) -> str:
        cand_color = "#dc2626" if failed else "#16a34a"
        base_color = "#3b82f6"
        parts = [
            f"<g transform='translate({x0:.1f} 0)'>",
            "<rect x='0' y='12' width='284' height='226' rx='10' fill='#0f172a' stroke='#1e293b' stroke-width='1.2'/>",
            f"<text x='16' y='36' font-family='system-ui,sans-serif' font-size='13.5' font-weight='700' fill='#f8fafc'>{_esc(title)}</text>",
            f"<text x='268' y='36' text-anchor='end' font-family='ui-monospace,monospace' font-size='11' font-weight='700' fill='{'#fca5a5' if failed else '#86efac'}'>{_esc(rule + (' FAIL' if failed else ' PASS'))}</text>",
            f"<line x1='24' y1='{chart_bot:.1f}' x2='260' y2='{chart_bot:.1f}' stroke='#334155' stroke-width='1.2'/>",
            f"<line x1='24' y1='{chart_top + chart_h / 2:.1f}' x2='260' y2='{chart_top + chart_h / 2:.1f}' stroke='#1e293b' stroke-dasharray='3,3'/>",
        ]
        if base_val is not None:
            bh = _bar_height(base_val, scale_max, chart_h)
            ch = _bar_height(cand_val, scale_max, chart_h)
            by = chart_bot - bh
            cy = chart_bot - ch
            parts.extend([
                f"<rect x='56' y='{by:.1f}' width='56' height='{bh:.1f}' rx='4' fill='{base_color}'/>",
                f"<text x='84' y='{max(chart_top - 6, by - 6):.1f}' text-anchor='middle' font-family='ui-monospace,monospace' font-size='11.5' font-weight='700' fill='#93c5fd'>{_esc(base_label)}</text>",
                f"<text x='84' y='{chart_bot + 18:.1f}' text-anchor='middle' font-family='system-ui,sans-serif' font-size='11.5' fill='#cbd5e1'>Baseline</text>",
                f"<rect x='168' y='{cy:.1f}' width='56' height='{ch:.1f}' rx='4' fill='{cand_color}'/>",
                f"<text x='196' y='{max(chart_top - 6, cy - 6):.1f}' text-anchor='middle' font-family='ui-monospace,monospace' font-size='11.5' font-weight='700' fill='{'#fca5a5' if failed else '#86efac'}'>{_esc(cand_label)}</text>",
                f"<text x='196' y='{chart_bot + 18:.1f}' text-anchor='middle' font-family='system-ui,sans-serif' font-size='11.5' fill='#cbd5e1'>Candidate</text>",
            ])
        else:
            ch = _bar_height(cand_val, scale_max, chart_h)
            cy = chart_bot - ch
            parts.extend([
                f"<rect x='110' y='{cy:.1f}' width='64' height='{ch:.1f}' rx='4' fill='{cand_color}'/>",
                f"<text x='142' y='{max(chart_top - 6, cy - 6):.1f}' text-anchor='middle' font-family='ui-monospace,monospace' font-size='12' font-weight='700' fill='{'#fca5a5' if failed else '#86efac'}'>{_esc(cand_label)}</text>",
                f"<text x='142' y='{chart_bot + 18:.1f}' text-anchor='middle' font-family='system-ui,sans-serif' font-size='11.5' fill='#cbd5e1'>Candidate</text>",
            ])

        if limit_val is not None and limit_val > 0 and limit_label:
            ly = chart_bot - _bar_height(limit_val, scale_max, chart_h)
            parts.extend([
                f"<line x1='24' y1='{ly:.1f}' x2='260' y2='{ly:.1f}' stroke='#facc15' stroke-width='1.4' stroke-dasharray='5,4'/>",
                f"<text x='258' y='{max(chart_top + 10, ly - 4):.1f}' text-anchor='end' font-family='ui-monospace,monospace' font-size='10' fill='#fde047'>{_esc(limit_label)}</text>",
            ])

        parts.append("</g>")
        return "".join(parts)

    p1 = panel_svg(
        14.0,
        "Mean Think:Answer Ratio",
        "TB101",
        base_ratio_f if base is not None else None,
        cand_ratio_f,
        _ratio_str(base["mean_think_to_answer_ratio"]) if base is not None else "",
        _ratio_str(cand["mean_think_to_answer_ratio"]),
        ratio_scale,
        gv["TB101"] > 0,
        limit_val=limit_ratio_f if th["max_think_ratio"] is not None else None,
        limit_label=f"cap {_trim_dec(th['max_think_ratio'])}x" if th["max_think_ratio"] is not None else None,
    )
    p2 = panel_svg(
        318.0,
        "Unclosed <think> Rate",
        "TB201",
        base_unc_f if base is not None else None,
        cand_unc_f,
        _pct_pp(base["unclosed_rate_pp"]) if base is not None else "",
        _pct_pp(cand["unclosed_rate_pp"]),
        unc_scale,
        gv["TB201"] > 0,
        limit_val=float(th["max_unclosed_rate_pp"]) if th["max_unclosed_rate_pp"] is not None else None,
        limit_label=f"cap {_trim_dec(th['max_unclosed_rate_pp'])}%" if th["max_unclosed_rate_pp"] is not None else None,
    )
    p3 = panel_svg(
        622.0,
        "Repetition Loop Rate",
        "TB301",
        base_loop_f if base is not None else None,
        cand_loop_f,
        _pct_pp(base["loop_rate_pp"]) if base is not None else "",
        _pct_pp(cand["loop_rate_pp"]),
        loop_scale,
        gv["TB301"] > 0,
        limit_val=float(th["max_loop_rate_pp"]) if th["max_loop_rate_pp"] is not None else None,
        limit_label=f"cap {_trim_dec(th['max_loop_rate_pp'])}%" if th["max_loop_rate_pp"] is not None else None,
    )

    return (
        "<div class='svg-wrap'>"
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 920 250' width='100%' role='img' aria-label='Think-budget summary chart'>"
        "<title>EdgeEval-Bench think-budget visual summary chart</title>"
        "<desc>Baseline vs candidate comparison of mean think-to-answer ratio, unclosed thinking tag rate, and repetition loop rate.</desc>"
        "<rect width='920' height='250' rx='12' fill='#020617'/>"
        + p1
        + p2
        + p3
        + "</svg></div>"
    )


def render_html(report: dict[str, Any]) -> str:
    """Render zero-script, CSP-hardened, XSS-escaped static HTML report with inline SVG chart."""
    status = report["status"].upper()
    s = report["summary"]
    cand = s["candidate"]
    base = s["baseline"]
    deltas = s["deltas"]
    banner_cls = "pass" if report["status"] == "pass" else "fail"

    cand_mean_think_str = f"{cand['mean_think_tokens']:.1f}"
    summary_line = (
        f"Candidate: mean think={_esc(cand_mean_think_str)} tok ({_esc(cand['token_source_summary'])}), "
        f"ratio={_esc(_ratio_str(cand['mean_think_to_answer_ratio']))}, "
        f"unclosed={_esc(cand['unclosed_cases'])}/{_esc(cand['total_cases'])}, "
        f"loops={_esc(cand['loop_cases'])}/{_esc(cand['total_cases'])}"
    )
    if base is not None and deltas is not None:
        summary_line += (
            f" · Delta vs baseline: ratio {_esc(_signed_ratio(deltas['mean_think_to_answer_ratio_delta']))}, "
            f"unclosed {_esc(_signed_pp(deltas['unclosed_rate_delta_pp']))}, "
            f"loops {_esc(_signed_pp(deltas['loop_rate_delta_pp']))}"
        )

    sections = [
        "<h1>EdgeEval-Bench · Reasoning Token Budget &amp; Stability Gate</h1>",
        f"<p class='subtitle'>Offline deterministic think-budget report · v{_esc(report['tool_version'])} · Report v1</p>",
        f"<div class='banner {banner_cls}'><strong>STATUS: {_esc(status)} (exit {_esc(report['exit_code'])})</strong><br>{summary_line}</div>",
        "<div class='banner warning'><strong>unverified · offline reasoning-trace audit</strong><br>"
        "Input traces and usage metrics are unverified; host paths and secret tokens are redacted.</div>",
        "<h2>Visual Summary (Baseline vs Candidate)</h2>" if base is not None else "<h2>Visual Summary (Candidate)</h2>",
        _render_summary_svg(report),
    ]

    sections.append("<h2>Inputs &amp; Token Accounting</h2>")
    input_rows = [
        [
            _esc("candidate"),
            _esc(report["inputs"]["candidate"]["path"]),
            _esc(cand["total_cases"]),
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
                _esc(base["total_cases"]),
                _esc(base["token_source_summary"]),
                _esc(report["inputs"]["baseline"]["sha256"]),
            ],
        )
    sections.append(_html_table(["Side", "Path", "Cases", "Token Source", "SHA-256"], input_rows))

    sections.append("<h2>Rule Summary (TB101–TB301)</h2>")
    rule_rows = [
        [
            _esc(code),
            _esc(RULE_DESCRIPTIONS[code]),
            _esc(cand["rule_case_counts"][code]),
            _esc(s["gate_violation_counts"][code]),
        ]
        for code in ("TB101", "TB201", "TB301")
    ]
    sections.append(_html_table(["Rule", "Description", "Flagged Cases", "Gate Violations"], rule_rows))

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

    sections.append("<h2>Per-Case Breakdown</h2>")
    case_rows: list[list[str]] = []
    for c in report["cases"]:
        msgs = "; ".join(f"[{f['rule']}] {f['message']}" for f in c["findings"]) if c["findings"] else "OK"
        case_rows.append([
            _esc(c["case_id"]),
            _esc(c["tag_style"]),
            _esc(c["token_source"]),
            _esc(c["think_tokens"]),
            _esc(c["answer_tokens"]),
            _esc(_ratio_str(c["think_to_answer_ratio"])),
            _esc("YES" if c["has_unclosed_think"] else "no"),
            _esc("YES" if c["loop_detected"] else "no"),
            _esc(", ".join(c["rules_triggered"]) if c["rules_triggered"] else "PASS"),
            _esc(msgs),
        ])
    sections.append(
        _html_table(
            ["Case ID", "Tag Style", "Tokens", "Think", "Answer", "Ratio", "Unclosed", "Loop", "Status / Rules", "Details"],
            case_rows,
        )
    )

    sections.append("<footer>" + "<br>".join(_esc(item) for item in report["provenance"]["limitations"]) + "</footer>")

    return (
        "<!doctype html>\n"
        "<html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>\n"
        f'<meta http-equiv="Content-Security-Policy" content="{THINK_BUDGET_CSP}">\n'
        "<title>EdgeEval-Bench · Think-Budget Report</title><style>\n"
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
    """Format a think-budget report in text, json, markdown, or html."""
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
