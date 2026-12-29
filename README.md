# EdgeEval-Bench

[English](README.md) · [简体中文](README.zh-CN.md)

[![CI](https://github.com/LeeJUNhao791/edgeeval-bench/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/LeeJUNhao791/edgeeval-bench/actions/workflows/test.yml)
[![Release](https://img.shields.io/github/v/release/LeeJUNhao791/edgeeval-bench)](https://github.com/LeeJUNhao791/edgeeval-bench/releases/latest)
[![MIT License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

An offline validator, case-by-case comparator, opt-in regression gate, tool-calling schema & quantization drift gate (`tool-drift`), reasoning-token budget & stability gate (`think-budget`), multi-turn agent loop thrashing & collapse gate (`loop-drift`), and single-stream (`concurrency=1`) HTTP/ADB device probe for Edge AI evaluation, generating deterministic static JSON + HTML reports.

![EdgeEval-Bench 15-second terminal demo showing validate, compare, gate, and device-probe](docs/assets/edgeeval-bench-demo.gif)

![EdgeEval-Bench offline validate, compare, and gate pipeline (synthetic illustration)](docs/assets/edgeeval-demo.svg)

*Illustrative synthetic example showing `validate`, `compare`, and opt-in `gate` with deterministic exit codes `0`, `3`, and `4`. See [Single-stream device-probe](#single-stream-device-probe) for live loopback HTTP + ADB hardware-in-the-loop sampling and deterministic `--mock-fixture` replay.*

**All imported and mock-simulation data and source claims remain `unverified`. Examples are `synthetic` data and do not represent real device or model performance.**

## Quick start

Requires **Python 3.11+**; runtime uses only the standard library, with no installation or network access required for offline `validate`/`compare`/`gate` or `--mock-fixture` replay. The full test suite additionally requires Git for source-packaging fixtures. Run from the repository root:

```sh
python -m edgeeval validate examples/baseline.json
python -m edgeeval compare examples/baseline.json examples/candidate.json --out demo-comparison
python -m edgeeval gate examples/baseline.json examples/candidate.json --out demo-gate --max-accuracy-drop-pp 0 --max-ttft-increase-ms 0 --max-rss-increase-mib 50
python -m edgeeval tool-drift --schema examples/tool_drift/mobile_tools.json --baseline examples/tool_drift/q8_traces.jsonl --candidate examples/tool_drift/q4km_traces.jsonl
python -m edgeeval tool-drift --schema examples/tool_drift/mobile_tools.json --baseline examples/tool_drift/q8_traces.jsonl --candidate examples/tool_drift/q4km_gbnf_traces.jsonl --out demo-tool-drift
python -m edgeeval think-budget --baseline examples/think_budget/q8_baseline.jsonl --candidate examples/think_budget/q4_degenerated.jsonl
python -m edgeeval think-budget --baseline examples/think_budget/q8_baseline.jsonl --candidate examples/think_budget/q4_tuned.jsonl --out demo-think-budget
python -m edgeeval loop-drift --baseline examples/loop_drift/q8_clean_loops.jsonl --candidate examples/loop_drift/q4km_thrashing_loops.jsonl
python -m edgeeval loop-drift --baseline examples/loop_drift/q8_clean_loops.jsonl --candidate examples/loop_drift/q4km_tuned_loops.jsonl --out demo-loop-drift
python -m edgeeval device-probe --mock-fixture examples/mock_probe_fixture.json --suite examples/tool_call_suite.json --package com.example.edgeeval --out demo-probe
python -m edgeeval validate demo-probe/snapshot.json
python -B -m unittest discover -s tests -v
```

`validate` prints JSON without creating files. `compare` creates exactly `report.json` and `report.html` in the new directory. Open `demo-comparison/report.html` directly in your browser; it contains no scripts or external resources. The example produces baseline 1/4 vs candidate 3/4 exact matches, and one TTFT pair of 100 → 80 ms.

The output target must not already exist (even an empty directory is refused), and its parent must exist. Choose a new target for each run. Inputs are read-only; previous files are never overwritten or removed. A failed write may leave partial new output, reported in the error; use a fresh directory to retry.

For the [v0.6.0 stable source release](https://github.com/LeeJUNhao791/edgeeval-bench/releases/tag/v0.6.0), download `edgeeval-bench-source.zip`, `manifest.json` and `SHA256SUMS` together (or clone/checkout `v0.6.0` directly from source). This 60-file bundle includes offline `loop-drift`, `think-budget`, `tool-drift`, sustained `device-probe`, Device Reality Cards, `gate`, and the matching source checker; the ZIP root is `edgeeval-bench/`. See [source release instructions](docs/source-preview.md) for the matching checker, Windows/Linux quick starts and private-input preparation, and [CHANGELOG.md](CHANGELOG.md) for this release's scope. Runtime needs no installation (Python 3.11+ stdlib only); source-bundle building and packaging tests additionally use Git. This is a source release, not a Python package or PyPI distribution.

## Input v1

Copy [baseline.json](examples/baseline.json) and [candidate.json](examples/candidate.json) as a starting point. The complete field schema, bounds, invariants and acceptance cases are in [the contract](docs/design/acceptance.json); [the design](docs/design/offline-mvp.md) explains the rules.

Each run supplies `schema_version: 1`, a distinct `run_id`, `suite`, self-reported `device`/`model`/`runtime`, `source`, and nonempty `cases`. `source.kind` is `synthetic` or `imported`; claims such as “NPU”, “airgap” or “measured” are plain unverified text. `protocol_id` identifies the source's measurement convention; the tool does not verify that convention.

- Comparison requires identical suite ID/revision/protocol, case ID sets and per-case `expected` JSON. Case order is ignored. Changed device/model/runtime metadata is allowed and listed, with an experimental-comparability caveat.
- Every case has unique `case_id`, self-reported `status` (`ok`/`error`/`oom`), `expected`, and `metrics`. Only `ok` requires `actual`; JSON `null` is an actual value. `error`/`oom` must omit `actual`.
- Exact JSON matching ignores object key order, preserves array order and exact strings, distinguishes booleans from numbers, and compares decimal numbers exactly (`1` = `1.0`). It performs no semantic or LLM scoring.
- Accuracy includes **all cases**, including `error`/`oom`, in the denominator. Candidate-minus-baseline accuracy is a rate in JSON and percentage points in HTML.
- Optional metrics: `ttft_ms` ≥ 0, `decode_tokens_per_s` > 0, `peak_rss_mib` ≥ 0 (MiB = 2²⁰ bytes). Unknown fields/units, booleans and numeric strings are rejected. Missing/null stays unavailable, never zero.
- Each metric uses only cases where **both statuses are `ok` and both values exist**. The report shows pair count, exclusions, paired means and candidate-minus-baseline difference. No pairs means `null` means/delta. Summaries use exact rational arithmetic, then round half up to six decimals; original case metrics remain exact JSON numbers.
- **Fixed input profile limits**: UTF-8 without BOM, strict JSON; duplicate keys at any depth and `NaN`/`Infinity` are rejected. Each file is ≤ 16 MiB, with 1–10,000 cases and container depth ≤ 32 (root = 1). Every number token is ≤ 64 characters, Decimal coefficient ≤ 37 digits, tuple exponent in `[-18, 18]`, and absolute value ≤ 10¹⁸, all simultaneously satisfied (`1e-18`/`1e18` accepted, `1e-19`/`1e19` rejected); out-of-range representations are never truncated, rounded, or silently accepted. Identifiers are 1–128 ASCII letters/digits/`._-` starting with a letter or digit; other required text must not be all-whitespace.

Reports retain input absolute paths, SHA-256 of the exact byte snapshots parsed, provenance and metadata. Hashes identify processed bytes; they do not authenticate results or prove device execution. Case `expected`/`actual` remain in the original inputs, rather than being copied into reports. Reports are deterministic for identical input paths and bytes.

## Opt-in regression gate

`gate BASELINE CANDIDATE --out NEW_DIR` uses the same compatible inputs and create-only reports as `compare`, with **at least one explicit limit**. There are no default limits:

| Flag | Maximum allowed regression | Accepted range |
|---|---|---|
| `--max-accuracy-drop-pp` | Baseline minus candidate exact-match accuracy, in percentage points | 0–100 |
| `--max-ttft-increase-ms` | Candidate minus baseline paired mean TTFT, in ms | 0–10¹⁸ |
| `--max-rss-increase-mib` | Candidate minus baseline paired mean peak RSS, in MiB | 0–10¹⁸ |

Limits use finite JSON-number syntax and the same bounded numeric profile as inputs. Equality passes. Decisions use exact fractions from counts and original case metrics **before** six-decimal display rounding; a displayed observation equal to its limit may therefore still be a regression. Improvements pass even with a zero limit. Accuracy uses every case, including `error`/`oom`. Each performance rule uses only same-case pairs with both statuses `ok` and both metric values available; missing/null values remain unavailable. No TPS rule is provided.

`--min-paired-cases N` requires an integer from 1–10,000 (default 1) and is allowed only with a performance limit. Each performance rule below that count is `insufficient_data`, regardless of its observed delta. Any configured rule with a regression makes the overall result `regression`; otherwise any insufficient rule makes it `insufficient_data`; otherwise it is `pass`.

Both reports gain a `gate` block/section containing overall status and configured rules only. Rule keys are `accuracy_drop_pp`, `ttft_increase_ms`, and `rss_increase_mib`. Each has `limit`, a rounded `observed` value (`null` if no metric pairs), and `status`; performance rules also include `paired_count` and `min_paired_cases`. The existing comparison/provenance fields remain. Gate stdout adds `gate_status` alongside report paths, after both writes succeed. This is a deterministic rule check on unverified saved data, without statistical or device-performance claims. Use `v0.1.0-preview.3` or a current checkout for `gate`; the unchanged 18-file `v0.1.0-preview.1` bundle predates it and needs its tagged checker.

## Errors

Success prints JSON to stdout. Failure prints JSON `error.code`, `message`, and `location` to stderr, without success stdout.

| Exit | Meaning |
|---|---|
| `0` | Validate/compare completed, or gate passed |
| `3` | Gate regression; both reports written |
| `4` | Gate insufficient data; both reports written |
| `2` | Arguments, JSON, schema/profile, duplicate case, incompatible runs, or existing output |
| `1` | Input/output failure; partial new output may remain |

Stable codes: `E_ARGUMENT`, `E_JSON`, `E_SCHEMA`, `E_LIMIT`, `E_DUPLICATE_CASE`, `E_INCOMPATIBLE`, `E_OUTPUT_EXISTS`, `E_IO`.

## Single-stream `device-probe`

`device-probe` runs sequential **single-stream (`concurrency=1`)** evaluation against a loopback OpenAI-compatible HTTP(S) endpoint (`--endpoint`) or a deterministic offline fixture (`--mock-fixture`), with optional Android ADB hardware-in-the-loop sampling (`--adb SERIAL --package PKG_NAME`):

```sh
python -m edgeeval device-probe \
  --endpoint http://127.0.0.1:8080/v1/chat/completions \
  --suite examples/tool_call_suite.json \
  --adb emulator-5554 \
  --package com.example.edgeeval \
  --model qwen2.5-3b \
  --quant q4_k_m \
  --out probe-run-01
```

Key guarantees and honest boundaries:
- **Strict safety guards**: `--endpoint` is restricted to loopback hosts (`localhost`, `127.0.0.0/8`, `::1`) without embedded credentials; `--adb` validates `SERIAL_RE` (no whitespace/NUL/`-` option flags) and invokes `adb -s <serial>` with `shell=False`; `--package` validates strict Android package syntax; `--out` refuses existing directories/files (`E_OUTPUT_EXISTS`, exit `2`).
- **Measured metrics**: per-case `ttft_ms` (time to first non-empty content or tool-call delta), throughput, total duration, multi-turn `tps_drop_pct`, and tool-calling compliance. Without endpoint `usage.completion_tokens`, throughput counts emitted chunks; the sustained card marks that estimate. Throughput changes do not establish thermal causation.
- **ADB sampling (`edgeeval/adb_sampler.py`)**: samples `dumpsys meminfo <pkg>` (`TOTAL PSS` / `TOTAL RSS` / Native & Dalvik heaps), best-effort thermal zone temperatures (°C), and package PID liveness. The compatibility field `lmk_detected` means only a PID disappeared/restarted; it does not prove OOM/LMK. PID loss no longer changes a case to `oom`.
- **Honest provenance**: `probe-report.json` and zero-script CSP-hardened `probe-report.html` explicitly distinguish `source.kind` (`real_adb` vs `mock_simulation` vs `http_endpoint`) and `timing_source` (`wall_clock` vs `simulated_clock`), and omit host absolute paths.
- **Pipeline integration**: `--out/snapshot.json` conforms strictly to `schema_version: 1` and passes `edgeeval validate`, `edgeeval compare`, and `edgeeval gate`.

## Sustained session and DeviceRealityCard

Add `--duration-seconds 300 --model MODEL --quant QUANT` to repeat the unchanged suite sequentially. Omit duration for the original one-pass, three-file output. A sustained run adds `device-reality-card.json` and safe offline `device-reality-card.html`; labels, suite/prompt hashes and concurrency stay fixed. `--session-id` is shared with samples, per-request failures and the enclosing droid-chaos lease through `DROID_CHAOS_SESSION_ID`. Conflicting IDs are rejected.

This offline example advances **300 simulated seconds**, without a device or model:

```sh
python -B -m edgeeval device-probe --mock-fixture examples/mock_probe_fixture.json --suite examples/tool_call_suite.json --package com.example.edgeeval --model demo-3b --quant int4 --duration-seconds 300 --session-id mock-soak-001 --run-id mock-soak-a --out mock-soak-a
python -B -m edgeeval validate mock-soak-a/snapshot.json
```

The supplied fixture deliberately contains failures; expect a **partial** card. Exit `0` means artifacts were produced, not that performance passed. `quality_verdict` is always `not_evaluated`. Card provenance separately reports HTTP/mock inference, its clock, telemetry source/clock, synthetic mode, and inference placement (`unverified`; ADB attachment does not prove the endpoint runs on that phone).

- The duration uses a monotonic host clock for HTTP, or a labeled simulated clock for replay. No new request starts after the target. A started request has a total `--timeout-seconds` budget (default 30s), including slow streams, and can finish after the session target. Actual elapsed time, overrun and incomplete/complete duration status are recorded. Telemetry command completion can add time.
- Fixed first/last time windows have width `min(30s, duration/2)`. Requests belong by completion time; those completing after target remain in the detailed report and are excluded from windows. TTFT/TPS and tool JSON grammar error rate use means; memory/temperature use peaks. Each metric shows count and `available`/`partial`/`estimated`/`unavailable`; missing values stay `null`. Empty/incomplete first windows are `baseline_partial`. Grammar rate checks JSON object syntax; missing tools remain unavailable and semantic/schema compliance stays in the existing tool-call report.
- The card classifies missing thermal/memory, tool grammar errors, timeouts and process disappearance/restart. It never automatically accepts thermal stability or infers OOM. A 10,000-request cap and a non-advancing simulated clock stop with explicit incomplete status. Telemetry retains the existing bounded 2,000-sample limit.

Snapshot v1 keeps its 16 MiB limit. The probe counts serialized case bytes incrementally and validates the final UTF-8 snapshot including metadata/newline before writing. If repeated turns exceed that budget, it fails with `E_LIMIT` (exit `2`), with no new output directory or success/card result. An enclosing droid-chaos lease still retains the child error/session ID and its cleanup report; expected/actual fields are never truncated to fit.

Existing `gate` still checks compatible Snapshot v1 data with explicit limits. Sustained snapshots use session-independent turn IDs; require identical case/expected sets and different run IDs. For example, after producing `mock-soak-b` with the same fixed inputs and `--run-id mock-soak-b`:

```sh
python -B -m edgeeval gate mock-soak-a/snapshot.json mock-soak-b/snapshot.json --max-ttft-increase-ms 0 --min-paired-cases 2 --out soak-comparison
```

This is the existing paired TTFT rule, not an automatic sustained thermal acceptance rule. Wall-clock runs can produce different turn counts and are rejected as incompatible rather than silently dropping requests.

For a future physical run, start only after manual device authorization and endpoint/forwarding preparation. The [droid-chaos lease recipe](https://github.com/LeeJUNhao791/droid-chaos#sustained-session-wrapper) uses a shared session ID, explicit source paths and sufficient TTL; connecting a sampler alone still leaves endpoint placement unverified. Actual bounded mmap pressure is deferred; `trim_memory`/process kill are not OOM pressure proof.

## Tool-calling schema & drift gate (`tool-drift`)

`tool-drift` is an offline deterministic gate for 1B–4B on-device LLM Tool-Calling JSON Schema compliance and cross-quantization / context-window drift (`Q8_0` vs `Q4_K_M` / `IQ4_XS`, `ctx<=1024` vs `ctx>1024`):

![EdgeEval-Bench 15-second tool-drift offline demo showing Q4_K_M FAIL (exit 1) vs Q4_K_M+GBNF PASS (exit 0)](docs/assets/tool-drift-demo.gif)

*Captured offline from the synthetic fixtures in [examples/tool_drift/](examples/tool_drift/run_demo.py); see the full sanitized output in [tool-drift-demo-transcript.txt](docs/assets/tool-drift-demo-transcript.txt).*

```sh
python -m edgeeval tool-drift \
  --schema examples/tool_drift/mobile_tools.json \
  --baseline examples/tool_drift/q8_traces.jsonl \
  --candidate examples/tool_drift/q4km_traces.jsonl \
  --min-pass-rate 0.90 --max-drift 0.05 --format text --out tool-drift-out
```

| Rule | Detection scope |
|---|---|
| `TD101` | Raw JSON or `<tool_call>` payload leaked in `assistant_text` / `content` instead of structured `tool_calls` |
| `TD102` | Unclosed or mismatched `<tool_call>` tag, unclosed JSON fence, or malformed/non-object JSON arguments |
| `TD103` | JSON Schema violation (`type`, `required`, `properties`, `enum`, `minimum`/`maximum`, `additionalProperties`, nested objects/arrays) |
| `TD104` | Hallucinated tool not in `--schema`, wrong tool vs `expected_tool`, or missed expected tool call |
| `TD201` | Candidate pass rate `< --min-pass-rate` or `baseline - candidate > --max-drift` (exact fractions), with `ctx<=1024` vs `ctx>1024` buckets and first-regression summary |

- **Three-state exit contract**: `0` = gate passed, `1` = schema/drift gate failed (`TD201`), `2` = unable / invalid arguments, malformed JSON/JSONL, duplicate `case_id`, symlink input (`E_SYMLINK`), or existing `--out` (`E_OUTPUT_EXISTS`).
- **Single-file or paired drift mode**: omit `--baseline` for a single-file schema audit against `--min-pass-rate` (default `0.90`), or provide `--baseline` to gate cross-quantization drift against `--max-drift` (default `0.05`).
- **Offline safety & redaction**: `--format text|json|markdown|html` renders stdout; optional create-only `--out` writes `tool-drift-report.{json,html,md,txt}` with `<USER_HOME>` / `<REDACTED_SECRET>` redaction and script-free CSP-hardened HTML.

## Reasoning-token budget & stability gate (`think-budget`)

`think-budget` is an offline deterministic gate for on-device reasoning models that catches quantization-induced thinking-token bloat, unclosed `<think>` answer starvation, and low-bit repetition loops (single-trace audit or paired baseline-vs-candidate comparison):

![EdgeEval-Bench 15-second think-budget offline demo showing Q4 degenerated FAIL (exit 3) vs Q4 tuned PASS (exit 0)](docs/assets/think-budget-demo.gif)

*Captured offline from the synthetic fixtures in [examples/think_budget/](examples/think_budget/run_demo.py); see the full sanitized output in [think-budget-demo-transcript.txt](docs/assets/think-budget-demo-transcript.txt).*

```sh
python -m edgeeval think-budget \
  --baseline examples/think_budget/q8_baseline.jsonl \
  --candidate examples/think_budget/q4_degenerated.jsonl \
  --max-think-ratio 4.0 --max-think-ratio-increase 2.0 --out think-budget-out
```

| Rule | Detection scope |
|---|---|
| `TB101` | Reasoning token or think-to-answer ratio bloat (`--max-think-ratio`, `--max-think-tokens`, paired `--max-think-ratio-increase`) |
| `TB201` | Unclosed `<think>` / `<|thought|>` / `<thought>` tag truncation or `finish_reason == "length"` answer starvation (`--max-unclosed-cases`, `--max-unclosed-rate-pp`) |
| `TB301` | Low-bit quantization sliding-window clause repetition, cyclic n-gram loops, and trailing 4-gram collapse (`--max-loop-cases`, `--max-loop-rate-pp`, paired loop-rate delta) |

- **Three-state exit contract**: `0` = gate passed, `3` = budget/truncation/loop gate violation (reports written before exit `3`), `2` = invalid arguments, malformed JSON/JSONL, duplicate `case_id`, symlink input or parent traversal (`E_SYMLINK`), or existing `--out` (`E_OUTPUT_EXISTS`).
- **Multi-format parsing & honest token accounting**: parses `<think>...</think>`, `<|thought|>...<|/thought|>`, `<thought>...</thought>`, prefilled closing tags, and explicit `reasoning_content`/`content`/`tool_calls`/`finish_reason`/`usage`, clearly labeling counts as `exact` (from `usage`) vs `estimated` (deterministic char/word heuristic).
- **Create-only artifacts & security**: `--format text|json|markdown|html` renders stdout; create-only `--out` writes `think-budget-report.{json,md,html}` with an inline pure-SVG baseline-vs-candidate visual summary chart, zero-script CSP (`script-src 'none'`), and `<USER_HOME>` / `<REDACTED_SECRET>` redaction.

## Multi-turn agent loop drift gate (`loop-drift`)

`loop-drift` is an offline deterministic gate for multi-turn agent trajectories that detects quantized/small-LLM no-op tool thrashing, early-vs-late turn schema collapse, error-blind retries, and housekeeping token waste (single-trace audit or paired baseline-vs-candidate regression comparison):

![EdgeEval-Bench 15-second loop-drift offline demo showing Q4_K_M thrashing FAIL (exit 3) vs Q4_K_M tuned PASS (exit 0)](docs/assets/loop-drift-demo.gif)

*Captured offline from the synthetic fixtures in [examples/loop_drift/](examples/loop_drift/run_demo.py); see the full sanitized output in [loop-drift-demo-transcript.txt](docs/assets/loop-drift-demo-transcript.txt).*

```sh
python -m edgeeval loop-drift \
  --baseline examples/loop_drift/q8_clean_loops.jsonl \
  --candidate examples/loop_drift/q4km_thrashing_loops.jsonl \
  --max-thrash-rate 0.15 --max-late-drop-pp 10 --max-error-blind-retries 0 --max-housekeeping-ratio 0.25 --out loop-drift-out
```

| Rule | Detection scope |
|---|---|
| `LD101` | Consecutive or periodic identical `(tool_name, normalized_args)` calls with zero state/workspace progress (`repeat_thrash_rate`, `max_consecutive_noops`) |
| `LD201` | Early (`turn <= 3`) vs late (`turn >= 4`) tool-call JSON/schema validity degradation (`late_turn_schema_drop_pp`, optional `--schema`, `--min-late-turns`) |
| `LD301` | Error-blind retries repeating failing tools, hallucinated CLI flags (`unknown flag`), or missing/denied paths (`error_blind_retry_count`, `error_blind_retry_rate`) |
| `LD401` | Housekeeping/waste token share (`housekeeping_token_ratio`) and `tokens_per_progress_step` efficiency regression vs baseline |

- **Four-state exit contract**: `0` = gate passed, `3` = loop-drift regression/violation (reports written before exit `3`), `4` = insufficient late turns when `--min-late-turns` is unmet and no regression fired, `2` = invalid arguments, malformed JSON/JSONL, duplicate `case_id`, symlink input or parent traversal (`E_SYMLINK`), or existing `--out` (`E_OUTPUT_EXISTS`).
- **Flexible traces & honest accounting**: parses JSONL or JSON (array, wrapper object, or single trajectory), supports flat `tool_name`/`arguments` and nested OpenAI `tool_calls`, and labels token accounting as `exact` (from per-turn `tokens`/`usage`) vs `estimated`.
- **Create-only artifacts & pure-SVG timeline**: `--format text|json|markdown|html` renders stdout; create-only `--out` writes `loop-drift-report.{json,md,html}` with an inline pure-SVG **Multi-Turn Loop Collapse Timeline**, zero-script CSP (`script-src 'none'`), and `<USER_HOME>` / `<REDACTED_SECRET>` redaction.

## Scope

`validate`, `compare`, `gate`, `tool-drift`, `think-budget`, and `loop-drift` read user-prepared fixed JSON/JSONL offline without executing models or certifying statistical significance. Opt-in `device-probe` adds single-stream (`concurrency=1`) loopback HTTP probing and optional ADB `dumpsys`/thermal/`pidof` sampling (or offline `--mock-fixture` replay); it does not certify NPU/GPU delegate execution, airgap isolation, or statistical significance, and mock simulations never constitute real-device evidence. Errors take precedence over gate results; a report-write failure produces no success stdout.

CI checks standard-library behavior on Windows and Linux with Python 3.11; local test, mock probe, and browser evidence are recorded separately from physical-device evidence.

## Contributing & License

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), and [CHANGELOG.md](CHANGELOG.md). MIT licensed; see [LICENSE](LICENSE).
