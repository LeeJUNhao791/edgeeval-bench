"""ADB hardware-in-the-loop sampler with strict validation and deterministic mock transport."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import hashlib
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any, Literal, Protocol, Sequence

from .core import MAX_BYTES, EdgeEvalError, parse_strict_json, reject, rounded

SERIAL_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+", re.ASCII)

MAX_MOCK_RULES = 256
MAX_MOCK_RESPONSES = 64
MAX_MOCK_OUTPUT_CHARS = 65_536
MAX_SAMPLES = 2000

_TOTAL_PSS_RE = re.compile(r"TOTAL\s+PSS:\s*(\d+)", re.IGNORECASE)
_TOTAL_RSS_RE = re.compile(r"TOTAL\s+RSS:\s*(\d+)", re.IGNORECASE)
_TOTAL_ROW_RE = re.compile(r"^\s*TOTAL\s+(\d+)\b", re.MULTILINE)
_NATIVE_HEAP_RE = re.compile(r"^\s*Native\s+Heap\s+(\d+)\b", re.MULTILINE)
_DALVIK_HEAP_RE = re.compile(r"^\s*Dalvik\s+Heap\s+(\d+)\b", re.MULTILINE)
_TEMP_LINE_RE = re.compile(r"^-?\d+(?:\.\d+)?$", re.ASCII)


@dataclass(frozen=True)
class CommandResult:
    """Single executed ADB command result."""

    args: tuple[str, ...]
    full_command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    start_ms: float
    end_ms: float
    duration_ms: float


class AdbTransport(Protocol):
    """Transport protocol implemented by SubprocessAdbTransport and MockAdbTransport."""

    execution_mode: Literal["real_adb", "mock_simulation"]
    timing_source: Literal["wall_clock", "simulated_clock"]
    serial: str

    def now_ms(self) -> float: ...

    def advance_ms(self, delta_ms: float) -> None: ...

    def check_device(self) -> CommandResult: ...

    def run(self, args: Sequence[str], *, timeout_ms: int) -> CommandResult: ...


def validate_serial(serial: str, *, error_code: str = "E_ARGUMENT") -> str:
    """Validate ADB device serial to prevent whitespace, NUL, or option-flag injection."""
    if not isinstance(serial, str) or not serial.strip() or "\0" in serial:
        reject(error_code, f"Invalid ADB serial {serial!r}", "serial")
    if serial.startswith("-") or SERIAL_RE.fullmatch(serial) is None:
        reject(error_code, f"Invalid ADB serial {serial!r}", "serial")
    return serial


def validate_package(package: str, *, error_code: str = "E_ARGUMENT") -> str:
    """Validate Android application package name."""
    if not isinstance(package, str) or not package.strip() or "\0" in package or len(package) > 255:
        reject(error_code, f"Invalid Android package {package!r}", "package")
    if PACKAGE_RE.fullmatch(package) is None:
        reject(error_code, f"Invalid Android package {package!r}", "package")
    return package


def _validate_args(args: Sequence[str]) -> tuple[str, ...]:
    if not args:
        reject("E_ARGUMENT", "ADB command arguments must not be empty", "adb")
    cleaned: list[str] = []
    for index, item in enumerate(args):
        if not isinstance(item, str) or "\0" in item:
            reject("E_ARGUMENT", f"Invalid ADB argument at index {index}", "adb")
        cleaned.append(item)
    return tuple(cleaned)


class SubprocessAdbTransport:
    """Physical/emulator ADB transport invoking `adb -s <serial>` with shell=False."""

    execution_mode: Literal["real_adb", "mock_simulation"] = "real_adb"
    timing_source: Literal["wall_clock", "simulated_clock"] = "wall_clock"

    def __init__(self, serial: str, *, adb_bin: str = "adb") -> None:
        self.serial = validate_serial(serial)
        if not isinstance(adb_bin, str) or not adb_bin.strip() or "\0" in adb_bin:
            reject("E_ARGUMENT", "Invalid ADB executable path", "adb_bin")
        self.adb_bin = adb_bin
        self._origin_ns = time.monotonic_ns()
        self.command_log: list[CommandResult] = []

    def now_ms(self) -> float:
        return round((time.monotonic_ns() - self._origin_ns) / 1_000_000.0, 3)

    def advance_ms(self, delta_ms: float) -> None:
        if delta_ms > 0:
            time.sleep(delta_ms / 1000.0)

    def run(self, args: Sequence[str], *, timeout_ms: int = 5000) -> CommandResult:
        cmd_args = _validate_args(args)
        argv = (self.adb_bin, "-s", self.serial, *cmd_args)
        start_ms = self.now_ms()
        try:
            completed = subprocess.run(
                argv,
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(timeout_ms, 1) / 1000.0,
                check=False,
            )
            end_ms = self.now_ms()
            result = CommandResult(
                args=cmd_args,
                full_command=argv,
                returncode=completed.returncode,
                stdout=completed.stdout.strip(),
                stderr=completed.stderr.strip(),
                timed_out=False,
                start_ms=start_ms,
                end_ms=end_ms,
                duration_ms=round(max(end_ms - start_ms, 0.0), 3),
            )
        except subprocess.TimeoutExpired as exc:
            end_ms = self.now_ms()
            stdout = exc.stdout if isinstance(exc.stdout, str) else (
                exc.stdout.decode("utf-8", errors="replace") if exc.stdout else ""
            )
            stderr = exc.stderr if isinstance(exc.stderr, str) else (
                exc.stderr.decode("utf-8", errors="replace") if exc.stderr else ""
            )
            result = CommandResult(
                args=cmd_args,
                full_command=argv,
                returncode=-1,
                stdout=stdout.strip(),
                stderr=stderr.strip(),
                timed_out=True,
                start_ms=start_ms,
                end_ms=end_ms,
                duration_ms=round(max(end_ms - start_ms, 0.0), 3),
            )
        except OSError as exc:
            raise EdgeEvalError(
                "E_ADB_MISSING",
                f"Failed to launch ADB executable {self.adb_bin!r}: {exc}",
                "adb",
            ) from exc
        self.command_log.append(result)
        return result

    def check_device(self) -> CommandResult:
        result = self.run(("get-state",), timeout_ms=10_000)
        if result.timed_out or result.returncode != 0 or result.stdout.strip() != "device":
            detail = result.stdout.strip() or result.stderr.strip() or "unknown state"
            raise EdgeEvalError(
                "E_ADB_UNAVAILABLE",
                f"ADB target {self.serial!r} is unavailable (state={detail!r})",
                "adb",
            )
        return result


def _require_fields(obj: Any, required: tuple[str, ...], optional: tuple[str, ...], path: str) -> None:
    if not isinstance(obj, dict):
        reject("E_SCHEMA", "Expected object", path)
    missing = set(required) - obj.keys()
    extra = obj.keys() - set(required) - set(optional)
    if missing or extra:
        reject("E_SCHEMA", f"Missing fields: {sorted(missing)}; unknown fields: {sorted(extra)}", path)


def _require_bool(val: Any, path: str) -> bool:
    if type(val) is not bool:
        reject("E_SCHEMA", "Expected boolean", path)
    return val


def _require_int(val: Any, path: str, *, minimum: int, maximum: int) -> int:
    if type(val) is not int or not minimum <= val <= maximum:
        reject("E_SCHEMA", f"Expected integer between {minimum} and {maximum}", path)
    return val


def _require_nonneg_num(val: Any, path: str, *, positive: bool = False) -> Decimal | int:
    if type(val) not in (int, Decimal) or val < 0 or (positive and val == 0):
        reject("E_SCHEMA", "Expected positive number" if positive else "Expected nonnegative number", path)
    return val


def _require_text(val: Any, path: str, *, max_len: int = 512) -> str:
    if not isinstance(val, str) or not val.strip() or "\0" in val or len(val) > max_len:
        reject("E_SCHEMA", f"Expected nonblank string up to {max_len} chars without NUL", path)
    return val


def _validate_mock_response(raw: Any, path: str) -> dict[str, Any]:
    _require_fields(raw, ("returncode", "stdout", "stderr"), ("latency_ms", "timed_out"), path)
    returncode = _require_int(raw["returncode"], path + ".returncode", minimum=-255, maximum=255)
    stdout = raw["stdout"]
    stderr = raw["stderr"]
    for field_name, text in (("stdout", stdout), ("stderr", stderr)):
        if not isinstance(text, str) or "\0" in text:
            reject("E_SCHEMA", f"{field_name} must be a string without NUL bytes", f"{path}.{field_name}")
        if len(text) > MAX_MOCK_OUTPUT_CHARS:
            reject("E_LIMIT", f"{field_name} exceeds {MAX_MOCK_OUTPUT_CHARS} chars", f"{path}.{field_name}")
    latency_ms = _require_int(raw["latency_ms"], path + ".latency_ms", minimum=0, maximum=600_000) if "latency_ms" in raw else 10
    timed_out = _require_bool(raw["timed_out"], path + ".timed_out") if "timed_out" in raw else False
    return {
        "returncode": returncode,
        "stdout": stdout,
        "stderr": stderr,
        "latency_ms": latency_ms,
        "timed_out": timed_out,
    }


def _validate_arg_list(value: Any, path: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        reject("E_SCHEMA", "Expected non-empty argument string array", path)
    if len(value) > 64:
        reject("E_LIMIT", "Argument list exceeds 64 items", path)
    items: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item or "\0" in item:
            reject("E_SCHEMA", "Argument token must be a non-empty string without NUL", f"{path}[{idx}]")
        items.append(item)
    return tuple(items)


def _validate_inference_responses(raw: Any, path: str) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        reject("E_SCHEMA", "inference_responses must be an array", path)
    if len(raw) > 10_000:
        reject("E_LIMIT", "inference_responses exceeds 10000", path)
    items: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        epath = f"{path}[{idx}]"
        _require_fields(
            entry,
            (),
            ("case_id", "status", "ttft_ms", "decode_tokens_per_s", "duration_ms",
             "completion_tokens", "content", "tool_calls", "error"),
            epath,
        )
        status = entry.get("status", "ok")
        if status not in ("ok", "error", "oom"):
            reject("E_SCHEMA", "status must be ok, error, or oom", epath + ".status")
        norm: dict[str, Any] = {"status": status}
        if "case_id" in entry:
            norm["case_id"] = _require_text(entry["case_id"], epath + ".case_id", max_len=128)
        if "ttft_ms" in entry and entry["ttft_ms"] is not None:
            norm["ttft_ms"] = _require_nonneg_num(entry["ttft_ms"], epath + ".ttft_ms")
        if "decode_tokens_per_s" in entry and entry["decode_tokens_per_s"] is not None:
            norm["decode_tokens_per_s"] = _require_nonneg_num(entry["decode_tokens_per_s"], epath + ".decode_tokens_per_s", positive=True)
        if "duration_ms" in entry and entry["duration_ms"] is not None:
            norm["duration_ms"] = _require_nonneg_num(entry["duration_ms"], epath + ".duration_ms")
        if "completion_tokens" in entry and entry["completion_tokens"] is not None:
            norm["completion_tokens"] = _require_int(entry["completion_tokens"], epath + ".completion_tokens", minimum=0, maximum=1_000_000)
        if "content" in entry:
            if entry["content"] is not None and not isinstance(entry["content"], str):
                reject("E_SCHEMA", "content must be string or null", epath + ".content")
            norm["content"] = entry["content"]
        if "tool_calls" in entry:
            if entry["tool_calls"] is not None and not isinstance(entry["tool_calls"], list):
                reject("E_SCHEMA", "tool_calls must be array or null", epath + ".tool_calls")
            norm["tool_calls"] = entry["tool_calls"]
        if "error" in entry and entry["error"] is not None:
            norm["error"] = _require_text(entry["error"], epath + ".error", max_len=512)
        items.append(norm)
    return items


def validate_mock_fixture(raw: Any) -> dict[str, Any]:
    """Validate a deterministic synthetic mock-device fixture JSON v1."""
    _require_fields(
        raw,
        ("schema_version", "fixture_kind", "serial", "command_rules"),
        ("description", "device_state", "default_response", "inference_responses"),
        "$",
    )
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
        reject("E_SCHEMA", "schema_version must be integer 1", "$.schema_version")
    fixture_kind = _require_text(raw["fixture_kind"], "$.fixture_kind", max_len=64)
    if fixture_kind != "synthetic_mock_device":
        reject("E_SCHEMA", "fixture_kind must be 'synthetic_mock_device'", "$.fixture_kind")
    serial = validate_serial(raw["serial"], error_code="E_SCHEMA")
    device_state = _require_text(raw["device_state"], "$.device_state", max_len=64) if "device_state" in raw else "device"
    rules_raw = raw["command_rules"]
    if not isinstance(rules_raw, list):
        reject("E_SCHEMA", "command_rules must be an array", "$.command_rules")
    if len(rules_raw) > MAX_MOCK_RULES:
        reject("E_LIMIT", f"command_rules exceeds {MAX_MOCK_RULES}", "$.command_rules")
    default_response = (
        _validate_mock_response(raw["default_response"], "$.default_response")
        if "default_response" in raw
        else {"returncode": 0, "stdout": "", "stderr": "", "latency_ms": 10, "timed_out": False}
    )

    rules: list[dict[str, Any]] = []
    for index, rule in enumerate(rules_raw):
        rpath = f"$.command_rules[{index}]"
        _require_fields(rule, ("responses",), ("match_args", "match_prefix", "repeat_last"), rpath)
        has_exact = "match_args" in rule
        has_prefix = "match_prefix" in rule
        if has_exact == has_prefix:
            reject("E_SCHEMA", "Rule requires exactly one of match_args or match_prefix", rpath)
        responses_raw = rule["responses"]
        if not isinstance(responses_raw, list) or not responses_raw:
            reject("E_SCHEMA", "responses must be a non-empty array", rpath + ".responses")
        if len(responses_raw) > MAX_MOCK_RESPONSES:
            reject("E_LIMIT", f"responses exceeds {MAX_MOCK_RESPONSES}", rpath + ".responses")
        rules.append({
            "match_args": _validate_arg_list(rule["match_args"], rpath + ".match_args") if has_exact else None,
            "match_prefix": _validate_arg_list(rule["match_prefix"], rpath + ".match_prefix") if has_prefix else None,
            "responses": [_validate_mock_response(resp, f"{rpath}.responses[{i}]") for i, resp in enumerate(responses_raw)],
            "repeat_last": _require_bool(rule["repeat_last"], rpath + ".repeat_last") if "repeat_last" in rule else True,
        })

    normalized: dict[str, Any] = {
        "schema_version": 1,
        "fixture_kind": fixture_kind,
        "serial": serial,
        "device_state": device_state,
        "default_response": default_response,
        "command_rules": rules,
    }
    if "description" in raw:
        normalized["description"] = _require_text(raw["description"], "$.description", max_len=512)
    if "inference_responses" in raw:
        normalized["inference_responses"] = _validate_inference_responses(raw["inference_responses"], "$.inference_responses")
    return normalized


class MockAdbTransport:
    """Deterministic offline mock ADB transport for simulation and unit tests."""

    execution_mode: Literal["real_adb", "mock_simulation"] = "mock_simulation"
    timing_source: Literal["wall_clock", "simulated_clock"] = "simulated_clock"

    def __init__(self, fixture: dict[str, Any], *, fixture_name: str | None = None, fixture_sha256: str | None = None) -> None:
        self.fixture = validate_mock_fixture(fixture)
        self.fixture_name = fixture_name
        self.fixture_sha256 = fixture_sha256
        self.serial = self.fixture["serial"]
        self._clock_ms: float = 0.0
        self._rule_counts: dict[int, int] = {}
        self.command_log: list[CommandResult] = []

    @classmethod
    def from_file(cls, path: str | Path) -> MockAdbTransport:
        original = path
        try:
            resolved = Path(path).resolve()
            with resolved.open("rb") as handle:
                raw = handle.read(MAX_BYTES + 1)
        except OSError as exc:
            raise EdgeEvalError("E_IO", str(exc), original) from exc
        digest = hashlib.sha256(raw).hexdigest()
        parsed = parse_strict_json(raw, resolved)
        return cls(parsed, fixture_name=resolved.name, fixture_sha256=digest)

    @classmethod
    def from_bytes(cls, raw: bytes, location: str = "$") -> MockAdbTransport:
        digest = hashlib.sha256(raw).hexdigest()
        return cls(parse_strict_json(raw, location), fixture_sha256=digest)

    def now_ms(self) -> float:
        return round(self._clock_ms, 3)

    def advance_ms(self, delta_ms: float) -> None:
        if delta_ms > 0:
            self._clock_ms = round(self._clock_ms + delta_ms, 3)

    def _select_response(self, args: tuple[str, ...]) -> dict[str, Any]:
        best_idx: int | None = None
        best_score: tuple[int, int] = (-1, -1)
        for idx, rule in enumerate(self.fixture["command_rules"]):
            if rule["match_args"] is not None and rule["match_args"] == args:
                score = (2, len(args))
                if score > best_score:
                    best_score = score
                    best_idx = idx
            elif rule["match_prefix"] is not None:
                prefix = rule["match_prefix"]
                if len(args) >= len(prefix) and args[: len(prefix)] == prefix:
                    score = (1, len(prefix))
                    if score > best_score:
                        best_score = score
                        best_idx = idx
        if best_idx is None:
            return self.fixture["default_response"]
        rule = self.fixture["command_rules"][best_idx]
        count = self._rule_counts.get(best_idx, 0)
        self._rule_counts[best_idx] = count + 1
        responses = rule["responses"]
        if count < len(responses):
            return responses[count]
        if rule["repeat_last"]:
            return responses[-1]
        return self.fixture["default_response"]

    def run(self, args: Sequence[str], *, timeout_ms: int = 5000) -> CommandResult:
        cmd_args = _validate_args(args)
        argv = ("mock-adb", "-s", self.serial, *cmd_args)
        resp = self._select_response(cmd_args)
        start_ms = self.now_ms()
        timed_out = bool(resp["timed_out"]) or resp["latency_ms"] > timeout_ms
        if timed_out:
            duration = float(timeout_ms)
            returncode = -1
        else:
            duration = float(resp["latency_ms"])
            returncode = int(resp["returncode"])
        self.advance_ms(duration)
        end_ms = self.now_ms()
        result = CommandResult(
            args=cmd_args,
            full_command=argv,
            returncode=returncode,
            stdout=resp["stdout"].strip(),
            stderr=resp["stderr"].strip(),
            timed_out=timed_out,
            start_ms=start_ms,
            end_ms=end_ms,
            duration_ms=round(duration, 3),
        )
        self.command_log.append(result)
        return result

    def check_device(self) -> CommandResult:
        state = self.fixture["device_state"]
        start_ms = self.now_ms()
        self.advance_ms(1.0)
        end_ms = self.now_ms()
        result = CommandResult(
            args=("get-state",),
            full_command=("mock-adb", "-s", self.serial, "get-state"),
            returncode=0 if state == "device" else 1,
            stdout=state,
            stderr="" if state == "device" else f"error: device {state}",
            timed_out=False,
            start_ms=start_ms,
            end_ms=end_ms,
            duration_ms=1.0,
        )
        self.command_log.append(result)
        if state != "device":
            raise EdgeEvalError(
                "E_ADB_UNAVAILABLE",
                f"Mock ADB target {self.serial!r} is unavailable (state={state!r})",
                "adb",
            )
        return result


def _kib_to_mib(kib: int) -> Decimal:
    return rounded(Fraction(kib, 1024))


def parse_meminfo(stdout: str) -> dict[str, Any]:
    """Parse Android `dumpsys meminfo <pkg>` output into MiB telemetry."""
    no_process = "no process found" in stdout.lower()
    pss_match = _TOTAL_PSS_RE.search(stdout)
    rss_match = _TOTAL_RSS_RE.search(stdout)
    total_row_match = _TOTAL_ROW_RE.search(stdout)
    native_match = _NATIVE_HEAP_RE.search(stdout)
    dalvik_match = _DALVIK_HEAP_RE.search(stdout)

    pss_kib = int(pss_match.group(1)) if pss_match else (int(total_row_match.group(1)) if total_row_match else None)
    rss_kib = int(rss_match.group(1)) if rss_match else None
    native_kib = int(native_match.group(1)) if native_match else None
    dalvik_kib = int(dalvik_match.group(1)) if dalvik_match else None

    pss_mib = _kib_to_mib(pss_kib) if pss_kib is not None else None
    if rss_kib is not None:
        rss_mib = _kib_to_mib(rss_kib)
    elif pss_mib is not None:
        rss_mib = pss_mib
    elif native_kib is not None or dalvik_kib is not None:
        rss_mib = _kib_to_mib((native_kib or 0) + (dalvik_kib or 0))
    else:
        rss_mib = None

    return {
        "no_process_found": no_process,
        "rss_mib": rss_mib,
        "observed_rss_mib": _kib_to_mib(rss_kib) if rss_kib is not None else None,
        "pss_mib": pss_mib,
        "native_heap_mib": _kib_to_mib(native_kib) if native_kib is not None else None,
        "dalvik_heap_mib": _kib_to_mib(dalvik_kib) if dalvik_kib is not None else None,
    }


def parse_thermal_temps(stdout: str) -> list[Decimal]:
    """Parse Android `/sys/class/thermal/thermal_zone*/temp` output into Celsius."""
    temps: list[Decimal] = []
    for raw_line in stdout.splitlines():
        token = raw_line.strip()
        if not token or _TEMP_LINE_RE.fullmatch(token) is None:
            continue
        value = Fraction(Decimal(token))
        if abs(value) >= 1000:
            value = value / 1000
        if Fraction(-40) <= value <= Fraction(150):
            temps.append(rounded(value))
    return temps


def parse_pidof(stdout: str, returncode: int) -> tuple[str, ...]:
    """Parse `pidof <pkg>` output into PID tokens."""
    if returncode != 0 or not stdout.strip():
        return ()
    return tuple(tok for tok in stdout.split() if tok.isdigit())


class AdbSampler:
    """Samples memory, thermal zones, and process liveness over an AdbTransport."""

    def __init__(self, transport: AdbTransport, *, package: str | None = None, timeout_ms: int = 5000,
                 session_id: str | None = None) -> None:
        self.transport = transport
        self.package = validate_package(package) if package is not None else None
        self.timeout_ms = timeout_ms
        self.session_id = session_id
        self._lock = threading.Lock()
        self.initial_pid: str | None = None
        self.last_pid: str | None = None
        self.saw_live_process: bool = False
        self.lmk_detected: bool = False
        self.samples: list[dict[str, Any]] = []

    def preflight(self) -> None:
        """Verify ADB connectivity and inspect initial package PID if provided."""
        with self._lock:
            self.transport.check_device()
            if self.package is not None:
                pid_res = self.transport.run(("shell", "pidof", self.package), timeout_ms=self.timeout_ms)
                pids = parse_pidof(pid_res.stdout, pid_res.returncode)
                if pids:
                    self.initial_pid = pids[0]
                    self.last_pid = pids[0]
                    self.saw_live_process = True

    def sample_once(self, *, case_id: str | None = None) -> dict[str, Any]:
        """Collect one synchronized meminfo + thermal + pidof snapshot."""
        with self._lock:
            mem = {
                "no_process_found": False,
                "rss_mib": None,
                "observed_rss_mib": None,
                "pss_mib": None,
                "native_heap_mib": None,
                "dalvik_heap_mib": None,
            }
            pids: tuple[str, ...] = ()
            sample_lmk = False
            process_state = "unavailable"

            if self.package is not None:
                mem_res = self.transport.run(("shell", "dumpsys", "meminfo", self.package), timeout_ms=self.timeout_ms)
                if not mem_res.timed_out and mem_res.returncode == 0:
                    mem = parse_meminfo(mem_res.stdout)

                pid_res = self.transport.run(("shell", "pidof", self.package), timeout_ms=self.timeout_ms)
                if not pid_res.timed_out:
                    pids = parse_pidof(pid_res.stdout, pid_res.returncode)
                    if pids:
                        process_state = "running"
                        if self.last_pid is not None and pids[0] != self.last_pid:
                            process_state = "restarted"
                            sample_lmk = True
                            self.lmk_detected = True
                        self.last_pid = pids[0]
                        self.saw_live_process = True
                    elif pid_res.returncode in (0, 1):
                        if self.saw_live_process or mem["no_process_found"]:
                            process_state = "missing"
                            sample_lmk = True
                            self.lmk_detected = True
                            self.last_pid = None
                elif mem["no_process_found"]:
                    process_state = "missing"
                    sample_lmk = True
                    self.lmk_detected = True
                    self.last_pid = None

            therm_res = self.transport.run(
                ("shell", "cat", "/sys/class/thermal/thermal_zone*/temp"),
                timeout_ms=self.timeout_ms,
            )
            temps = parse_thermal_temps(therm_res.stdout) if (not therm_res.timed_out and therm_res.returncode == 0) else []
            max_temp = max(temps) if temps else None

            sample = {
                "timestamp_ms": rounded(Decimal(str(self.transport.now_ms()))),
                "session_id": self.session_id,
                "case_id": case_id,
                "rss_mib": mem["rss_mib"],
                "observed_rss_mib": mem["observed_rss_mib"],
                "pss_mib": mem["pss_mib"],
                "native_heap_mib": mem["native_heap_mib"],
                "dalvik_heap_mib": mem["dalvik_heap_mib"],
                "max_temp_c": max_temp,
                "pid": pids[0] if pids else None,
                "process_state": process_state,
                "process_changed": sample_lmk,
                # Compatibility field: PID change is not proof of an LMK/OOM cause.
                "lmk_detected": sample_lmk,
            }
            if len(self.samples) < MAX_SAMPLES:
                self.samples.append(sample)
            return sample
