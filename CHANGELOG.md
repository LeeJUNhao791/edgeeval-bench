# Changelog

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
