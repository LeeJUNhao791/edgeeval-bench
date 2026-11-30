# EdgeEval-Bench

离线导入固定 JSON 评测结果，校验并按用例对比，生成静态 JSON + HTML 报告。
An offline validator and case-by-case comparison tool for saved evaluation results.

**所有数据及来源声明均为 unverified。示例是 synthetic 合成数据，不代表真实设备或模型性能。**
**All imported data and source claims remain unverified. Examples are synthetic.**

## Quick start / 快速运行

Requires Python 3.11+; runtime uses only the standard library, with no installation or network access. The full test suite additionally requires Git for source-packaging fixtures. Run from the repository root:

```sh
python -m edgeeval validate examples/baseline.json
python -m edgeeval compare examples/baseline.json examples/candidate.json --out demo-comparison
python -m edgeeval gate examples/baseline.json examples/candidate.json --out demo-gate --max-accuracy-drop-pp 0 --max-ttft-increase-ms 0 --max-rss-increase-mib 50
python -m unittest discover -s tests -v
```

`validate` prints JSON without creating files. `compare` creates exactly `report.json` and `report.html` in the new directory. Open `demo-comparison/report.html` directly in your browser; it contains no scripts or external resources. The example produces baseline 1/4 vs candidate 3/4 exact matches, and one TTFT pair of 100 → 80 ms.

目标目录必须不存在（空目录也拒绝），父目录必须已存在。重跑时换一个新目录。工具只读输入，不覆盖或删除已有文件；写入失败可能保留部分新产物，错误会说明，重试也须选择新目录。

The output target must not already exist, and its parent must exist. Choose a new target for each run. Inputs are read-only; previous files are never overwritten or removed. A failed write may leave partial new output, reported in the error; use a fresh directory to retry.

For the [v0.1.0-preview.2 source prerelease](https://github.com/LeeJUNhao791/edgeeval-bench/releases/tag/v0.1.0-preview.2), download `edgeeval-bench-source.zip`, `manifest.json` and `SHA256SUMS` together. This 21-file bundle includes `gate` and the manual public-download acceptance workflow; the ZIP root is `edgeeval-bench/`. See [source preview / 源码预览](docs/source-preview.md) for the matching checker, Windows/Linux quick starts and private-input preparation, and [CHANGELOG.md](CHANGELOG.md) for this preview's scope. Runtime needs no installation; source-bundle building and packaging tests additionally use Git. This is a source preview, not a Python package distribution.

源码预发布包为 `edgeeval-bench-source.zip`，请同时下载对应的 `manifest.json` 和 `SHA256SUMS`，按[源码预览说明](docs/source-preview.md)检查后运行；不通过 PyPI 分发。

## Input v1 / 输入约定

Copy [baseline.json](examples/baseline.json) and [candidate.json](examples/candidate.json) as a starting point. The complete field schema, bounds, invariants and acceptance cases are in [the contract](docs/design/acceptance.json); [the design](docs/design/offline-mvp.md) explains the rules.

Each run supplies `schema_version: 1`, a distinct `run_id`, `suite`, self-reported `device`/`model`/`runtime`, `source`, and nonempty `cases`. `source.kind` is `synthetic` or `imported`; claims such as “NPU”, “airgap” or “measured” are plain unverified text. `protocol_id` identifies the source's measurement convention; the tool does not verify that convention.

- Comparison requires identical suite ID/revision/protocol, case ID sets and per-case `expected` JSON. Case order is ignored. Changed device/model/runtime metadata is allowed and listed, with an experimental-comparability caveat.
- Every case has unique `case_id`, self-reported `status` (`ok`/`error`/`oom`), `expected`, and `metrics`. Only `ok` requires `actual`; JSON `null` is an actual value. Error/oom must omit `actual`.
- Exact JSON matching ignores object key order, preserves array order and exact strings, distinguishes booleans from numbers, and compares decimal numbers exactly (`1` = `1.0`). It performs no semantic or LLM scoring.
- Accuracy includes **all cases**, including error/oom, in the denominator. Candidate-minus-baseline accuracy is a rate in JSON and percentage points in HTML.
- Optional metrics: `ttft_ms` ≥ 0, `decode_tokens_per_s` > 0, `peak_rss_mib` ≥ 0 (MiB = 2²⁰ bytes). Unknown fields/units, booleans and numeric strings are rejected. Missing/null stays unavailable, never zero.
- Each metric uses only cases where **both statuses are ok and both values exist**. The report shows pair count, exclusions, paired means and candidate-minus-baseline difference. No pairs means null means/delta. Summaries use exact rational arithmetic, then round half up to six decimals; original case metrics remain exact JSON numbers.

固定输入限制：UTF-8 无 BOM、严格 JSON；拒绝任意深度重复键和 NaN/Infinity。每文件 ≤ 16 MiB，1–10,000 个用例，容器深度 ≤ 32（根为 1）。每个数字 token ≤ 64 字符、Decimal 系数 ≤ 37 位、tuple exponent 在 [-18,18]、绝对值 ≤ 10¹⁸，所有条件同时满足；`1e-18`/`1e18` 可用，`1e-19`/`1e19` 不可用。超域写法不会被截断、舍入或自动接收。标识符为 1–128 位 ASCII 字母/数字/`._-`，首位字母或数字；其余必填文本不得全为空白。

Reports retain input absolute paths, SHA-256 of the exact byte snapshots parsed, provenance and metadata. Hashes identify processed bytes; they do not authenticate results or prove device execution. Case `expected`/`actual` remain in the original inputs, rather than being copied into reports. Reports are deterministic for identical input paths and bytes.

## Opt-in regression gate / 自选回归门禁

`gate BASELINE CANDIDATE --out NEW_DIR` uses the same compatible inputs and create-only reports as `compare`, with **at least one explicit limit**. There are no default limits:

| Flag | Maximum allowed regression | Accepted range |
|---|---|---|
| `--max-accuracy-drop-pp` | Baseline minus candidate exact-match accuracy, in percentage points | 0–100 |
| `--max-ttft-increase-ms` | Candidate minus baseline paired mean TTFT, in ms | 0–10¹⁸ |
| `--max-rss-increase-mib` | Candidate minus baseline paired mean peak RSS, in MiB | 0–10¹⁸ |

Limits use finite JSON-number syntax and the same bounded numeric profile as inputs. Equality passes. Decisions use exact fractions from counts and original case metrics **before** six-decimal display rounding; a displayed observation equal to its limit may therefore still be a regression. Improvements pass even with a zero limit. Accuracy uses every case, including error/oom. Each performance rule uses only same-case pairs with both statuses `ok` and both metric values available; missing/null values remain unavailable. No TPS rule is provided.

`--min-paired-cases N` requires an integer from 1–10,000 (default 1) and is allowed only with a performance limit. Each performance rule below that count is `insufficient_data`, regardless of its observed delta. Any configured rule with a regression makes the overall result `regression`; otherwise any insufficient rule makes it `insufficient_data`; otherwise it is `pass`.

Both reports gain a `gate` block/section containing overall status and configured rules only. Rule keys are `accuracy_drop_pp`, `ttft_increase_ms`, and `rss_increase_mib`. Each has `limit`, a rounded `observed` value (null if no metric pairs), and `status`; performance rules also include `paired_count` and `min_paired_cases`. The existing comparison/provenance fields remain. Gate stdout adds `gate_status` alongside report paths, after both writes succeed. This is a deterministic rule check on unverified saved data, without statistical or device-performance claims. Use `v0.1.0-preview.2` or a current checkout for `gate`; the unchanged 18-file `v0.1.0-preview.1` bundle predates it and needs its tagged checker.

## Errors / 错误

Success prints JSON to stdout. Failure prints JSON `error.code`, `message`, and `location` to stderr, without success stdout.

| Exit | Meaning |
|---|---|
| 0 | Validate/compare completed, or gate passed |
| 3 | Gate regression; both reports written |
| 4 | Gate insufficient data; both reports written |
| 2 | Arguments, JSON, schema/profile, duplicate case, incompatible runs, or existing output |
| 1 | Input/output failure; partial new output may remain |

Stable codes: `E_ARGUMENT`, `E_JSON`, `E_SCHEMA`, `E_LIMIT`, `E_DUPLICATE_CASE`, `E_INCOMPATIBLE`, `E_OUTPUT_EXISTS`, `E_IO`.

## Scope / 范围

This tool validates user-prepared fixed JSON, computes an offline comparison, and optionally checks user-supplied regression limits. It does not import arbitrary logs/CSV, collect metrics, execute models, control devices, use ADB/MCP/LLMs, detect NPU use, verify network isolation, certify real performance or experimental comparability, run statistical significance tests, or choose regression thresholds. Source error/oom states are reported by the input, not detected by EdgeEval. Errors 1/2 take precedence over gate results; a report-write failure produces no gate-success stdout.

本轮没有真机、模型执行或性能采集验证。CI checks standard-library behavior on Windows and Linux with Python 3.11; local test and browser evidence are recorded separately from device evidence.

MIT licensed; see [LICENSE](LICENSE).
