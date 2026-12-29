# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.6.x` | Yes |
| `< 0.6.0` | No |

## Scope Boundaries

`edgeeval-bench` validates, compares, gates fixed Snapshot v1 JSON benchmark artifacts, and audits tool-calling JSON Schema drift (`tool-drift`), reasoning-token budget/truncation/loop regressions (`think-budget`), and multi-turn agent loop thrashing/collapse/efficiency regressions (`loop-drift`) offline using Python 3.11+ standard library modules, with an opt-in single-stream `device-probe` subcommand for loopback OpenAI-compatible HTTP endpoints and optional ADB `dumpsys`/thermal/`pidof` telemetry sampling.

- **Network & subprocess boundaries**: Core commands (`validate`, `compare`, `gate`, `tool-drift`, `think-budget`, `loop-drift`) run 100% offline with zero network calls. `tool-drift`, `think-budget`, and `loop-drift` reject symlink input files (`E_SYMLINK`, exit `2`; `think-budget` and `loop-drift` also block relative symlink traversal and symlink `--out` parents), enforce create-only `--out` directories (`E_OUTPUT_EXISTS`, exit `2`), and bound input size/records/depth (16 MiB, 10,000 cases/trajectories, depth 32). `device-probe` restricts `--endpoint` to loopback hosts (`localhost`, `127.0.0.0/8`, `::1`) without embedded credentials, validates `--adb` serials against `SERIAL_RE` (rejecting whitespace, NUL, and leading `-` flags), invokes `adb -s <serial>` with `shell=False` and explicit timeouts, validates Android package names, enforces the 16 MiB snapshot cap, and refuses to overwrite existing `--out` paths (`E_OUTPUT_EXISTS`).
- **Report safety**: Generated `probe-report.html`, `device-reality-card.html`, `tool-drift-report.html`, `think-budget-report.html`, and `loop-drift-report.html` files are zero-script, CSP-hardened offline HTML artifacts (`think-budget-report.html` and `loop-drift-report.html` enforce `script-src 'none'` alongside inline pure-SVG charts/timelines); `tool-drift`, `think-budget`, and `loop-drift` reports and errors redact host home paths (`<USER_HOME>`) and secret tokens (`<REDACTED_SECRET>`).

## Reporting a Vulnerability

If you discover a security issue (for example, loopback host/SSRF bypass in `--endpoint`, ADB argument or package injection in `adb_sampler.py`, path traversal or overwrite bypass in `--out`, unbounded memory/JSON parsing denial of service, host-path/credential leakage in generated JSON/HTML reports, or HTML/script injection in offline report rendering), please report it privately via GitHub Security Advisories on `LeeJUNhao791/edgeeval-bench` rather than opening a public issue.

**Do not attach** private model weights, real user prompts/PII, API keys, or unredacted local host paths.

Please include:
- A minimal synthetic reproduction case (for example, a malformed Snapshot JSON or mock probe fixture).
- The Python version, OS, and exact command-line flags used.
- Observed behavior vs. expected behavior.
