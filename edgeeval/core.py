"""Strict bounded JSON v1 validation and exact case comparisons."""
import json
import re
from decimal import Decimal, InvalidOperation
from fractions import Fraction

MAX_BYTES = 16 * 1024 * 1024
METRICS = ("ttft_ms", "decode_tokens_per_s", "peak_rss_mib")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)


class EdgeEvalError(Exception):
    def __init__(self, code, message, location):
        super().__init__(message)
        self.code, self.message, self.location = code, message, str(location)


def reject(code, message, location="$"):
    raise EdgeEvalError(code, message, location)


def _number(token, integer=False):
    if len(token) > 64:
        reject("E_LIMIT", "Number token exceeds 64 characters")
    try:
        value = Decimal(token)
    except InvalidOperation:
        reject("E_LIMIT", "Number cannot be represented within the Decimal profile")
    digits, exponent = value.as_tuple().digits, value.as_tuple().exponent
    if len(digits) > 37 or not -18 <= exponent <= 18 or value.copy_abs() > 10**18:
        reject("E_LIMIT", "Number exceeds coefficient, exponent or magnitude profile")
    return int(token) if integer else value


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            reject("E_JSON", f"Duplicate object key: {key!r}")
        result[key] = value
    return result


def parse_strict_json(raw, location="$"):
    if len(raw) > MAX_BYTES:
        reject("E_LIMIT", "Input exceeds 16 MiB", location)
    depth, quoted, escaped = 0, False, False
    for char in raw:
        if quoted:
            if escaped:
                escaped = False
            elif char == 92:
                escaped = True
            elif char == 34:
                quoted = False
        elif char == 34:
            quoted = True
        elif char in (91, 123):
            depth += 1
            if depth > 32:
                reject("E_LIMIT", "Container depth exceeds 32", location)
        elif char in (93, 125):
            depth -= 1
    try:
        text = raw.decode("utf-8")
        return json.loads(text, parse_int=lambda s: _number(s, True), parse_float=_number,
                          parse_constant=lambda s: reject("E_JSON", f"Non-JSON constant: {s}"),
                          object_pairs_hook=_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        reject("E_JSON", str(exc), location)


def parse_snapshot(raw, location):
    value = parse_strict_json(raw, location)
    validate(value)
    return value


def _fields(value, required, optional, path):
    if not isinstance(value, dict):
        reject("E_SCHEMA", "Expected object", path)
    missing = set(required) - value.keys()
    extra = value.keys() - set(required) - set(optional)
    if missing or extra:
        reject("E_SCHEMA", f"Missing fields: {sorted(missing)}; unknown fields: {sorted(extra)}", path)


def _text(value, path, identifier=False):
    if not isinstance(value, str) or not value.strip():
        reject("E_SCHEMA", "Expected nonblank string", path)
    if identifier and IDENTIFIER.fullmatch(value) is None:
        reject("E_SCHEMA", "Expected ASCII identifier (1-128 letters/digits/._-)", path)


def validate(value):
    _fields(value, ("schema_version", "run_id", "suite", "device", "model", "runtime", "source", "cases"), (), "$")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        reject("E_SCHEMA", "schema_version must be the integer token 1", "$.schema_version")
    _text(value["run_id"], "$.run_id", True)
    for name, fields in [("suite", ("suite_id", "suite_revision", "protocol_id")),
                         ("device", ("label", "os")), ("model", ("label", "revision")),
                         ("runtime", ("label", "version"))]:
        _fields(value[name], fields, (), f"$.{name}")
        for field in fields:
            _text(value[name][field], f"$.{name}.{field}", name == "suite")
    source = value["source"]
    _fields(source, ("kind", "description", "claims"), (), "$.source")
    if source["kind"] not in ("synthetic", "imported"):
        reject("E_SCHEMA", "source.kind must be synthetic or imported", "$.source.kind")
    _text(source["description"], "$.source.description")
    if not isinstance(source["claims"], list):
        reject("E_SCHEMA", "Expected list of source claims", "$.source.claims")
    for index, claim in enumerate(source["claims"]):
        _text(claim, f"$.source.claims[{index}]")
    cases = value["cases"]
    if not isinstance(cases, list) or not cases:
        reject("E_SCHEMA", "Expected at least one case", "$.cases")
    if len(cases) > 10000:
        reject("E_LIMIT", "Case count exceeds 10000", "$.cases")
    seen = set()
    for index, case in enumerate(cases):
        path = f"$.cases[{index}]"
        _fields(case, ("case_id", "status", "expected", "metrics"), ("actual",), path)
        _text(case["case_id"], path + ".case_id", True)
        if case["case_id"] in seen:
            reject("E_DUPLICATE_CASE", "Repeated case_id", path + ".case_id")
        seen.add(case["case_id"])
        if case["status"] not in ("ok", "error", "oom"):
            reject("E_SCHEMA", "Status must be ok, error or oom", path + ".status")
        if (case["status"] == "ok") != ("actual" in case):
            reject("E_SCHEMA", "actual is required only for ok status", path + ".actual")
        _fields(case["metrics"], (), METRICS, path + ".metrics")
        for metric, number in case["metrics"].items():
            if number is not None and (type(number) not in (int, Decimal) or number < 0
                                        or (metric == "decode_tokens_per_s" and number == 0)):
                reject("E_SCHEMA", "Expected available nonnegative number (TPS must be positive) or null",
                       path + ".metrics." + metric)


def exact_equal(left, right):
    if type(left) in (int, Decimal) and type(right) in (int, Decimal):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(exact_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(exact_equal(a, b) for a, b in zip(left, right))
    return left == right


def rounded(value):
    """Six-place half-up rounding without a float or Decimal context operation."""
    value = Fraction(value)
    quotient, remainder = divmod(abs(value.numerator) * 1000000, value.denominator)
    quotient += remainder * 2 >= value.denominator
    sign = "-" if value < 0 and quotient else ""
    return Decimal(f"{sign}{quotient // 1000000}.{quotient % 1000000:06d}")


def compare(baseline, candidate):
    for field in ("schema_version", "suite"):
        if not exact_equal(baseline[field], candidate[field]):
            reject("E_INCOMPATIBLE", f"Different {field}", f"$.{field}")
    if baseline["run_id"] == candidate["run_id"]:
        reject("E_INCOMPATIBLE", "Comparison requires distinct run_id values", "$.run_id")
    sides = [{c["case_id"]: c for c in run["cases"]} for run in (baseline, candidate)]
    if sides[0].keys() != sides[1].keys():
        reject("E_INCOMPATIBLE", "Different case_id sets", "$.cases")
    cases = []
    for cid in sorted(sides[0]):
        if not exact_equal(sides[0][cid]["expected"], sides[1][cid]["expected"]):
            reject("E_INCOMPATIBLE", f"Different expected value for case {cid}", "$.cases." + cid + ".expected")
        row = {"case_id": cid}
        for name, mapping in zip(("baseline", "candidate"), sides):
            case = mapping[cid]
            row[name] = dict(status=case["status"],
                             exact_match=case["status"] == "ok" and exact_equal(case["expected"], case["actual"]),
                             metrics={m: case["metrics"].get(m) for m in METRICS})
        cases.append(row)
    accuracy, counts, rates = {}, {}, {}
    for name in ("baseline", "candidate"):
        matched = sum(c[name]["exact_match"] for c in cases)
        rates[name] = Fraction(matched, len(cases))
        accuracy[name] = dict(matched=matched, total=len(cases), rate=rounded(rates[name]))
        counts[name] = {status: sum(c[name]["status"] == status for c in cases) for status in ("ok", "error", "oom")}
    accuracy["delta_rate"] = rounded(rates["candidate"] - rates["baseline"])
    metrics = {}
    for metric in METRICS:
        paired = [c for c in cases if all(c[s]["status"] == "ok" and c[s]["metrics"][metric] is not None
                                         for s in ("baseline", "candidate"))]
        included = {c["case_id"] for c in paired}
        summary = dict(paired_count=len(paired), excluded_case_ids=[c["case_id"] for c in cases if c["case_id"] not in included],
                       baseline_mean=None, candidate_mean=None, delta=None)
        if paired:
            means = {s: sum((Fraction(c[s]["metrics"][metric]) for c in paired), Fraction()) / len(paired)
                     for s in ("baseline", "candidate")}
            summary.update(baseline_mean=rounded(means["baseline"]), candidate_mean=rounded(means["candidate"]),
                           delta=rounded(means["candidate"] - means["baseline"]))
        metrics[metric] = summary
    differences = []
    for group in ("device", "model", "runtime"):
        for field in sorted(baseline[group]):
            if baseline[group][field] != candidate[group][field]:
                differences.append(dict(field=group + "." + field, baseline=baseline[group][field], candidate=candidate[group][field]))
    return dict(compatibility=dict(status="compatible", metadata_differences=differences),
                accuracy=accuracy, status_counts=counts, metrics=metrics, cases=cases)
