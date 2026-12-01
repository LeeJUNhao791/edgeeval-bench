# Contributing to EdgeEval-Bench

Contributions are welcome in English or Simplified Chinese. `edgeeval-bench` is an offline validator, case-by-case comparator, and opt-in regression gate for user-prepared fixed JSON v1 evaluation results. Keep all code, tests, and documentation strictly within that offline scope — never claim real-device execution, NPU/network verification, statistical significance, or model-run measurements from saved JSON alone.

## Core Constraints

- **Python 3.11+ standard library only**: Core runtime (`edgeeval/`), `scripts/check_source_bundle.py`, and `scripts/build_source.py` must use only Python standard library modules (source building and packaging tests additionally use Git).
- **Deterministic, create-only outputs**: Never overwrite or delete existing output directories or files (including empty directories). Never modify input JSON files.
- **Bounded profile & exact rational math**: Preserve the strict JSON/numeric bounds in [docs/design/acceptance.json](docs/design/acceptance.json) and exact rational gate decisions prior to six-decimal display rounding.
- **Versioned source-preview contract**: The current builder, checker and packaging tests share a 26-file allowlist, including bilingual/community docs and the demo SVG. Keep these three lists synchronized. Published preview.2 remains a 21-file bundle with its tagged checker; `.github/workflows/release-download.yml` is frozen to that release and must not be repurposed for a future bundle.
- **Never commit private data**: Keep real user logs, proprietary model outputs, device identifiers, and generated local reports outside the repository. Public examples must remain clearly labeled `synthetic` and `unverified`.

## Verify Changes

Run the full test suite and CLI checks from the repository root:

```sh
python -B -m unittest discover -s tests -v
python -m edgeeval validate examples/baseline.json
python -m edgeeval compare examples/baseline.json examples/candidate.json --out demo-comparison
python -m edgeeval gate examples/baseline.json examples/candidate.json --out demo-gate --max-accuracy-drop-pp 0 --max-ttft-increase-ms 0 --max-rss-increase-mib 50
```

Keep [README.md](README.md) and [README.zh-CN.md](README.zh-CN.md) synchronized when changing CLI flags, exit codes, schemas, or documented limits.

## Reporting Bugs

Use the [bug report template](.github/ISSUE_TEMPLATE/bug_report.md). Include your OS, Python version, exact command, exit code, stdout JSON, stderr JSON, and a minimal **synthetic** JSON input pair (never real private evaluation data).
