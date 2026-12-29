# Changelog

## [v0.6.0] - 2026-12-29

Feature release adding the offline deterministic multi-turn agent loop thrashing, late-turn schema collapse, error-blind retry, and token-to-progress efficiency gate (`loop-drift`, `edgeeval.__version__ == "0.6.0"`).

### Added
- Add offline deterministic `loop-drift` CLI subcommand (`edgeeval/loop_drift.py`) using Python 3.11+ standard library only to audit multi-turn agent trajectories from JSONL or JSON (array, wrapper object, or single trajectory) in single-trace mode (`--candidate`) or paired baseline-vs-candidate quantization regression mode (`--baseline` + `--candidate`), with optional `--schema` JSON Schema validation.
- Implement deterministic rule suites `LD101` (consecutive and periodic identical no-op tool loops with zero workspace/state progress via `--max-thrash-rate`, `--max-consecutive-noops`, paired `--max-thrash-rate-increase`), `LD201` (early turns `<= 3` vs late turns `>= 4` tool-call JSON/schema contract collapse via `--max-late-drop-pp`, paired `--max-late-drop-increase-pp`, and `--min-late-turns`), `LD301` (error-blind retries, hallucinated flag persistence, and missing/denied path retries via `--max-error-blind-retries`, `--max-error-blind-retry-rate`, paired `--max-error-blind-retry-increase`), and `LD401` (housekeeping token waste ratio and tokens-per-progress-step efficiency via `--max-housekeeping-ratio`, `--max-tokens-per-progress`, paired `--max-housekeeping-ratio-increase`, `--max-tokens-per-progress-multiplier`), evaluated on exact rational fractions before six-decimal half-up rounding.
- Enforce deterministic four-state exit contract (`0` = pass, `3` = gate violation/regression after writing reports, `4` = insufficient late turns when `--min-late-turns` is unmet and no regression occurred, `2` = invalid args/input/symlink/existing `--out`), create-only `--out` artifacts (`loop-drift-report.json`, `loop-drift-report.md`, and zero-script CSP-hardened `loop-drift-report.html` with `script-src 'none'` and an inline pure-SVG **Multi-Turn Loop Collapse Timeline**), symlink-escape guard, and `<USER_HOME>` / `<REDACTED_SECRET>` redaction.
- Add synthetic fixtures (`examples/loop_drift/q8_clean_loops.jsonl`, `q4km_thrashing_loops.jsonl`, `q4km_tuned_loops.jsonl`, `run_demo.py`), offline 15-second terminal demo GIF (`docs/assets/loop-drift-demo.gif`), sanitized transcript (`docs/assets/loop-drift-demo-transcript.txt`), and 23 unit/CLI tests (`tests/test_loop_drift.py`).

### Changed
- Update matching **60-file** public source allowlists across `scripts/build_source.py`, `scripts/check_source_bundle.py`, and `tests/test_source_bundle.py`, add `loop-drift` smoke checks to `.github/workflows/test.yml`, and update bilingual `README.md` / `README.zh-CN.md`, `docs/source-preview.md`, and `SECURITY.md` for `v0.6.0`.

## [v0.5.0] - 2026-12-26

Feature release adding the offline deterministic reasoning-token budget, truncation, and degeneration-loop gate (`think-budget`, `edgeeval.__version__ == "0.5.0"`).

### Added
- Add offline deterministic `think-budget` CLI subcommand (`edgeeval/think_budget.py`) using Python 3.11+ standard library only to audit reasoning-model traces in single-trace mode (`--candidate`) or paired baseline-vs-candidate quantization regression mode (`--baseline` + `--candidate`).
- Parse JSONL reasoning traces supporting `<think>...</think>`, `<|thought|>...<|/thought|>`, `<thought>...</thought>`, prefilled closing tags, and explicit `reasoning_content` / `content` / `assistant_text` / `raw_output` / `tool_calls` / `finish_reason` / `usage` fields (including nested `usage.completion_tokens_details.reasoning_tokens`), explicitly labeling token counts as `exact` (from `usage`) vs `estimated` (deterministic char/word heuristic when `usage` is omitted).
- Implement deterministic rules `TB101` (reasoning token & think-to-answer ratio bloat via `--max-think-ratio`, `--max-think-tokens`, paired `--max-think-ratio-increase`), `TB201` (unclosed thinking tags & `finish_reason == "length"` answer starvation via `--max-unclosed-cases`, `--max-unclosed-rate-pp`, paired `--max-unclosed-rate-increase-pp`), and `TB301` (pure-stdlib sliding-window clause repetition, consecutive cyclic n-gram loops, and trailing 4-gram diversity collapse via `--max-loop-cases`, `--max-loop-rate-pp`, paired `--max-loop-rate-increase-pp`), evaluated on exact rational fractions before six-decimal rounding.
- Enforce `think-budget` three-state exit contract (`0` = pass, `3` = gate regression/violation, `2` = invalid args/input/symlink/existing `--out`), create-only `--out` artifacts (`think-budget-report.json`, `think-budget-report.md`, and zero-script CSP-hardened `think-budget-report.html` with `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; img-src data:; script-src 'none'` and an inline pure-SVG baseline-vs-candidate summary chart), symlink-escape guard, and `<USER_HOME>` / `<REDACTED_SECRET>` redaction.
- Add synthetic fixtures (`examples/think_budget/q8_baseline.jsonl`, `q4_degenerated.jsonl`, `q4_tuned.jsonl`, `run_demo.py`), offline 15-second terminal demo GIF (`docs/assets/think-budget-demo.gif`), sanitized transcript (`docs/assets/think-budget-demo-transcript.txt`), and comprehensive unit/CLI tests (`tests/test_think_budget.py`).

### Changed
- Update matching **52-file** public source allowlists across `scripts/build_source.py`, `scripts/check_source_bundle.py`, and `tests/test_source_bundle.py`, add `think-budget` smoke checks to `.github/workflows/test.yml`, and update bilingual `README.md` / `README.zh-CN.md`, `docs/source-preview.md`, and `SECURITY.md` for `v0.5.0`.

## [v0.4.0] - 2026-12-24

First stable release consolidating `v0.1.0-preview.1`–`v0.4.0-preview.1` (`edgeeval.__version__ == "0.4.0"`).

### Changed
- Promoted `v0.4.0-preview.1` to stable `v0.4.0` across offline `validate`, `compare`, `gate`, `device-probe` (including sustained sessions and `DeviceRealityCard`), `tool-drift`, and the 44-file reproducible source bundle after full unit-test (85/85), exit-contract, redaction, and zero-script CSP HTML verification.
- Updated release badges, documentation references (`README.md`, `README.zh-CN.md`, `docs/source-preview.md`, `SECURITY.md`), and demo transcript version string to `v0.4.0`.
- Fixed LIFO `addCleanup` shutdown ordering (`server.shutdown` before `server.server_close`) in `tests/test_device_probe.py` to prevent intermittent Windows socket handle races.

## [v0.4.0-preview.1] - 2026-12-22

- Add offline deterministic `tool-drift` CLI subcommand (`edgeeval/tool_drift.py`) using Python 3.11+ standard library only to audit 1B–4B on-device LLM Tool-Calling JSON Schema compliance and cross-quantization / context-window drift (`Q8_0` vs `Q4_K_M` / `IQ4_XS`, `ctx<=1024` vs `ctx>1024`).
- Detect and report rules `TD101` (raw JSON tool call leaked in `assistant_text`/`content`), `TD102` (unclosed or malformed `<tool_call>` tag or broken JSON arguments), `TD103` (JSON Schema subset violation: `type`, `required`, `properties`, `enum`, `minimum`/`maximum`, `additionalProperties`, nested objects/arrays), `TD104` (hallucinated, wrong, or missing expected tool call), and `TD201` (candidate pass rate below `--min-pass-rate` or baseline-minus-candidate drift exceeding `--max-drift`, evaluated on exact rational fractions before rounding, with `ctx<=1024` vs `ctx>1024` bucket breakdown and first-regression summary).
- Enforce `tool-drift` three-state exit contract (`0` = pass, `1` = drift/schema gate fail, `2` = unable / invalid input / symlink input / existing `--out`), create-only `--out` artifacts (`tool-drift-report.{json,html,md,txt}`), `--format text|json|markdown|html`, `<USER_HOME>` host-path & `<REDACTED_SECRET>` token redaction, and script-free CSP-hardened HTML output.
- Preserve 100% backward compatibility with `validate`, `compare`, `gate`, and `device-probe` and their existing exit codes and tests.
- Add synthetic fixtures (`examples/tool_drift/mobile_tools.json`, `q8_traces.jsonl`, `q4km_traces.jsonl`, `q4km_gbnf_traces.jsonl`, `run_demo.py`), offline 15-second terminal demo GIF (`docs/assets/tool-drift-demo.gif`), sanitized transcript (`docs/assets/tool-drift-demo-transcript.txt`), and unit/CLI tests (`tests/test_tool_drift.py`); update matching 44-file source allowlists in `scripts/build_source.py`, `scripts/check_source_bundle.py`, and `tests/test_source_bundle.py`.

## [v0.3.0-preview.1] - 2026-12-07

- Bound repeated Snapshot v1 output incrementally to 16 MiB and self-validate final serialized bytes before writing. Over-budget probes return `E_LIMIT`/exit 2 without emitting invalid snapshots or success/card output.
- Extend the existing single-stream probe with bounded monotonic sustained sessions, fixed request metadata, shared session IDs and first/last time-window coverage. Add create-only DeviceRealityCard JSON and escaped zero-script HTML while preserving Snapshot v1 and one-pass output.
- Separate inference endpoint placement (unverified), inference clock, telemetry source and synthetic mode. Keep absent metrics null; classify partial baselines, missing thermal/memory, grammar errors, request timeouts and process loss. Mark chunk-based/non-streaming timing estimates; card RSS requires an actual TOTAL RSS field.
- Correct the former PID-loss inference: the legacy `lmk_detected` flag records process disappearance/restart, without claiming OOM or thermal causation. Requests have a total timeout, including slow-drip streams; actual target overrun remains visible.
- Include sustained regressions in the matching 33-file source allowlists. Software replay/local HTTP tests do not establish physical thermal stability, on-phone inference or bounded memory-pressure behavior.

## [v0.2.0-preview.1] - 2026-12-03

- Add opt-in `device-probe` CLI subcommand (`edgeeval/probe.py`, `edgeeval/adb_sampler.py`) using Python 3.11+ standard library only (`http.client`, `subprocess` with `shell=False`).
- Enforce single-stream (`concurrency=1`) probing against loopback OpenAI-compatible HTTP(S) SSE/JSON endpoints (`--endpoint`) or deterministic offline replay fixtures (`--mock-fixture`).
- Measure per-case `ttft_ms`, `decode_tokens_per_s`, total duration, thermal/multi-turn `tps_drop_pct` (last window vs first window), and Tool-Calling schema/hallucination checks (`tool_call_pass`, `tool_call_error`).
- Add ADB hardware-in-the-loop sampling (`--adb SERIAL --package PKG_NAME`) with `SERIAL_RE` / Android `PACKAGE_RE` guards: `dumpsys meminfo` (`peak_rss_mib` / `peak_pss_mib`), best-effort `/sys/class/thermal/thermal_zone*/temp`, and `pidof` Android LMK/OOM kill detection (`lmk_detected`).
- Emit `snapshot.json` (passing `edgeeval validate`, `compare`, and `gate`), `probe-report.json`, and zero-script CSP-hardened `probe-report.html` into a create-only `--out` directory (`E_OUTPUT_EXISTS`, exit 2), with explicit provenance (`real_adb` vs `mock_simulation` vs `http_endpoint`, `wall_clock` vs `simulated_clock`) and zero host absolute paths in reports.
- Add `examples/tool_call_suite.json`, `examples/mock_probe_fixture.json`, and `tests/test_device_probe.py`; update the 31-file public source allowlist in `scripts/build_source.py`, `scripts/check_source_bundle.py`, and `tests/test_source_bundle.py`.

## v0.1.0-preview.3 — 2026-12-01

- Add bilingual README, contribution templates and clearly synthetic demo illustration. Include their five new paths in the matching 26-file builder/checker/test allowlists.
- Keep published preview.2 (21 files), preview.1 (18 files), their tagged checkers and the preview.2 download workflow unchanged. The 26-file preview.3 bundle substitutes its new matching download workflow for the preview.2 workflow path; use the preview.3 tagged checker. No runtime behavior changes.
- Add separate manual preview.3 public-download acceptance on Windows/Linux: check the independently supplied ZIP hash, exact commit/tree and 26-file contract before extraction, then run 54 tests, validate/compare, gate exits 0/3/4 and collision exit 2. Actual run results remain separate release evidence.

## v0.1.0-preview.2 — 2026-11-30

- Add opt-in `gate` with explicit accuracy-drop (percentage points), TTFT-increase (ms) and RSS-increase (MiB) limits, exact decisions before display rounding, and minimum performance-pair counts. No default thresholds or TPS rule.
- Write JSON/HTML gate status and rule details; return 0 for pass, 3 for regression, 4 for insufficient data only after both reports are written. Existing input/output errors retain exits 1/2 and comparison/validation behavior is unchanged.
- Include the gate runtime, CLI tests and manual public-download acceptance workflow in matching 21-file source allowlists. Check checkout and unpacked-source gate behavior on Windows/Linux. The published `v0.1.0-preview.1` remains an unchanged 18-file bundle; verify that release using its tagged checker, not the preview.2 checker.
- Add manual Windows/Linux acceptance of the fixed public preview.2 asset URLs. Require a reviewed full commit SHA and independently supplied ZIP SHA-256, verify commit/tree and matching bundle checks before extraction, then run all 54 tests and assert validation/comparison, gate exits 0/3/4, collision exit 2 and synthetic/unverified provenance. This workflow records actual downloads only when run after publication; its presence is not evidence of a completed release download.

## v0.1.0-preview.1 — 2026-11-29

First source prerelease. This entry documents the existing offline MVP and its source delivery; it adds no model execution, device integration or performance measurement.

- Validate user-prepared fixed JSON v1 and compare compatible baseline/candidate runs by case ID, producing static `report.json` and `report.html`.
- Enforce the bounded input profile: strict UTF-8 JSON without BOM, no duplicate keys or non-finite numbers, at most 16 MiB per input, 10,000 cases and 32 container levels; numeric tokens, coefficients, exponents and magnitudes must meet the documented limits.
- Match JSON exactly, ignoring object key order while preserving array order and exact strings; distinguish booleans from numbers and compare decimal numbers exactly. Error/oom cases remain in the accuracy denominator.
- Keep missing/null metrics unavailable. Metric summaries use only cases with both statuses `ok` and both values present; report paired counts, exclusions and exact rational means/deltas rounded half up to six decimals.
- Keep all imported data, metadata and source claims `unverified`. Public examples are synthetic; example values do not establish real model/device performance, NPU use or network isolation.
- Distribute `edgeeval-bench-source.zip` with root `edgeeval-bench/`, plus matching `manifest.json` and `SHA256SUMS`. The builder reads an exact reviewed 40-character commit SHA and an explicit 18-file public allowlist, including this changelog, from immutable Git blobs.
- Preserve fixed ZIP metadata and source bytes for reproducible bundles. The independent checker verifies checksums, the public file list, ZIP metadata and file contents before extraction. Bundle and report outputs require new directories and refuse overwrites.
- Keep Windows/Linux acceptance in CI on Python 3.11: source tests, validation and comparison, then checked-source extraction, tests, validation, comparison and overwrite refusal. Runtime and the checker use only the Python standard library; source building and packaging tests additionally require Git.

See [README.md](README.md), [source-preview instructions](docs/source-preview.md) and the [v1 contract](docs/design/acceptance.json) for the exact behavior and limits. This source preview is not a PyPI distribution; it does not import arbitrary logs/CSV, collect measurements, run models, control devices or certify experimental comparability.
