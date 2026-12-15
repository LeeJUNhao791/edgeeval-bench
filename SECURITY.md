# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.3.x` (source previews) | Yes |
| `< 0.3.0` | No |

## Scope Boundaries

`edgeeval-bench` validates, compares, and gates fixed Snapshot v1 JSON benchmark artifacts offline using Python 3.11+ standard library modules, with an opt-in single-stream `device-probe` subcommand for loopback OpenAI-compatible HTTP endpoints and optional ADB `dumpsys`/thermal/`pidof` telemetry sampling.

- **Network & subprocess boundaries**: Core commands (`validate`, `compare`, `gate`) run 100% offline with zero network calls. `device-probe` restricts `--endpoint` to loopback hosts (`localhost`, `127.0.0.0/8`, `::1`) without embedded credentials, validates `--adb` serials against `SERIAL_RE` (rejecting whitespace, NUL, and leading `-` flags), invokes `adb -s <serial>` with `shell=False` and explicit timeouts, validates Android package names, enforces the 16 MiB snapshot cap, and refuses to overwrite existing `--out` paths (`E_OUTPUT_EXISTS`).
- **Report safety**: Generated `probe-report.html` and `device-reality-card.html` files are zero-script, CSP-hardened offline HTML artifacts that omit host absolute paths.

## Reporting a Vulnerability

If you discover a security issue (for example, loopback host/SSRF bypass in `--endpoint`, ADB argument or package injection in `adb_sampler.py`, path traversal or overwrite bypass in `--out`, unbounded memory/JSON parsing denial of service, host-path/credential leakage in generated JSON/HTML reports, or HTML/script injection in offline report rendering), please report it privately via GitHub Security Advisories on `LeeJUNhao791/edgeeval-bench` rather than opening a public issue.

**Do not attach** private model weights, real user prompts/PII, API keys, or unredacted local host paths.

Please include:
- A minimal synthetic reproduction case (for example, a malformed Snapshot JSON or mock probe fixture).
- The Python version, OS, and exact command-line flags used.
- Observed behavior vs. expected behavior.
