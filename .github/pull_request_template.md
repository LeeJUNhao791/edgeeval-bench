## Change

<!-- Describe the problem, design choice, and resulting behavior. Link an issue if relevant. -->

## Verification

- Command: `python -B -m unittest discover -s tests -v`
- Result:

## Scope & Checklist

- [ ] Runtime and checker use Python 3.11+ standard library only (zero third-party runtime packages).
- [ ] Claims remain strictly within offline fixed-JSON v1 validation, comparison, and rule checking (no device/model/NPU execution claims).
- [ ] Updated `README.md` and `README.zh-CN.md` consistently if CLI flags, exit codes, schemas, or limits changed.
- [ ] Output directories remain create-only (existing targets refused with exit 2); synthetic examples remain `synthetic` and `unverified`.
