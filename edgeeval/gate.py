"""Explicit regression limits, evaluated on exact unrounded case data."""
from decimal import Decimal
from fractions import Fraction
import re

from .core import _number, reject, rounded


def parse_limit(token, maximum):
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", token, re.ASCII) is None:
        reject("E_ARGUMENT", "Limit must be a finite JSON number", "arguments")
    value = Decimal(_number(token))
    if not 0 <= value <= maximum:
        reject("E_ARGUMENT", f"Limit must be between 0 and {maximum}", "arguments")
    return value


def parse_min_pairs(token):
    if len(token) > 5 or re.fullmatch(r"[0-9]+", token, re.ASCII) is None or not 1 <= int(token) <= 10000:
        reject("E_ARGUMENT", "min-paired-cases must be an integer from 1 to 10000", "arguments")
    return int(token)


def evaluate_gate(comparison, accuracy_limit=None, ttft_limit=None, rss_limit=None, min_paired_cases=1):
    rules = {}
    if accuracy_limit is not None:
        accuracy = comparison["accuracy"]
        drop = (Fraction(accuracy["baseline"]["matched"], accuracy["baseline"]["total"]) -
                Fraction(accuracy["candidate"]["matched"], accuracy["candidate"]["total"])) * 100
        rules["accuracy_drop_pp"] = dict(limit=accuracy_limit, observed=rounded(drop),
                                         status="regression" if drop > Fraction(accuracy_limit) else "pass")
    for name, metric, limit in (("ttft_increase_ms", "ttft_ms", ttft_limit),
                                ("rss_increase_mib", "peak_rss_mib", rss_limit)):
        if limit is None:
            continue
        paired = [case for case in comparison["cases"]
                  if all(case[side]["status"] == "ok" and case[side]["metrics"][metric] is not None
                         for side in ("baseline", "candidate"))]
        delta = (sum((Fraction(case["candidate"]["metrics"][metric]) -
                      Fraction(case["baseline"]["metrics"][metric]) for case in paired), Fraction()) / len(paired)
                 if paired else None)
        status = ("insufficient_data" if len(paired) < min_paired_cases else
                  "regression" if delta > Fraction(limit) else "pass")
        rules[name] = dict(limit=limit, observed=rounded(delta) if delta is not None else None,
                           paired_count=len(paired), min_paired_cases=min_paired_cases, status=status)
    statuses = {rule["status"] for rule in rules.values()}
    return dict(status=next(status for status in ("regression", "insufficient_data", "pass") if status in statuses),
                rules=rules)
