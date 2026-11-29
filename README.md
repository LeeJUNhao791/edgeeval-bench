# EdgeEval-Bench

An offline importer and comparison tool for saved evaluation results. The first MVP is in development on a separate branch; no device or model collection has been implemented.

The planned scope is fixed JSON validation, paired case comparison, and a static JSON/HTML report using Python 3.11+ and the standard library. Synthetic examples and all imported hardware/network claims remain explicitly unverified.

No ADB, model execution, NPU detection, offline-state verification, or performance certification is included.

See [the MVP design](docs/design/offline-mvp.md) and [the acceptance contract](docs/design/acceptance.json). The repository is MIT licensed.
