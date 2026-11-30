"""Fixed report composition, exact numeric writing and escaped static HTML."""
import html
import json
from decimal import Decimal
from fractions import Fraction

from .core import METRICS, rounded

LIMITATIONS = ["Offline input only; all source claims unverified.",
               "No device, model, airgap, NPU, or real-performance verification.",
               "No statistical significance or experimental comparability certification."]
CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


def build_report(inputs, comparison):
    kinds = {side: item["source"]["kind"] for side, item in inputs.items()}
    return dict(report_schema_version=1, inputs=inputs, **comparison,
                provenance=dict(verification="unverified", source_kinds=kinds,
                                contains_synthetic="synthetic" in kinds.values(), limitations=LIMITATIONS))


def report_json(value):
    """Write only our fixed report tree, never arbitrary expected/actual values."""
    if value is None:
        return "null"
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, Decimal):
        token = format(value, "f")
        return token.rstrip("0").rstrip(".") if "." in token else token
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, list):
        return "[" + ",".join(report_json(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(key) + ":" + report_json(item) for key, item in value.items()) + "}"
    raise TypeError("Unsupported internal report value")


def _text(value):
    text = value if isinstance(value, str) else report_json(value)
    return html.escape(text, quote=True).encode("utf-8", "xmlcharrefreplace").decode("utf-8")


def _number(value):
    return "不可用" if value is None else _text(value)


def _table(headers, rows):
    return "<div class='table-wrap'><table><thead><tr>" + "".join("<th>" + _text(h) + "</th>" for h in headers) + \
        "</tr></thead><tbody>" + "".join("<tr>" + "".join("<td>" + cell + "</td>" for cell in row) + "</tr>" for row in rows) + "</tbody></table></div>"


def render_html(report):
    inputs = report["inputs"]
    sections = ["<h1>EdgeEval-Bench</h1><p class='subtitle'>离线结果对比 · Offline saved-run comparison · Report v1</p>",
                "<div class='warning'><strong>unverified · 来源声明未经核验</strong><br>离线导入，来源声明未经核验；未验证设备、模型、断网、NPU 或真实性能。</div>"]
    if report["provenance"]["contains_synthetic"]:
        sections.append("<div class='synthetic'><strong>含合成输入 · SYNTHETIC INPUT</strong><br>示例数据仅用于说明计算，不代表真实设备或模型表现。</div>")
    if "gate" in report:
        gate = report["gate"]
        sections.append("<h2>回归门禁 / Regression gate</h2><p>" + _text(gate["status"]) +
                        "</p><p>用户明确指定阈值；精确分数判定后才将观察值四舍五入至 6 位小数，显示相等仍可能超限。" +
                        "Accuracy drop = baseline − candidate (pp); TTFT/RSS increase = candidate − baseline. " +
                        "Insufficient pairs do not pass or establish regression.</p>")
        rows = [[_text(name), _number(rule["limit"]), _number(rule["observed"]),
                 _number(rule.get("paired_count")), _number(rule.get("min_paired_cases")), _text(rule["status"])]
                for name, rule in gate["rules"].items()]
        sections.append(_table(["Rule (pp / ms / MiB)", "Maximum", "Observed (rounded)", "Pairs", "Minimum pairs", "Status"], rows))
    sections.append("<h2>输入与来源 / Inputs &amp; provenance</h2>")
    for side in ("baseline", "candidate"):
        item = inputs[side]
        sections.append("<h3>" + _text(side) + " · " + _text(item["run_id"]) + "</h3>")
        rows = [[_text(field), _text(item[field])] for field in ("path", "sha256", "suite", "device", "model", "runtime", "source")]
        sections.append(_table(["字段 / Field", "来源自报内容 / Self-reported value"], rows))
    sections.append("<p>SHA-256 标识本次处理的原始字节，不能证明来源真实或设备执行。来源状态与性能值均为自报。</p>")
    sections.append("<h2>精确匹配 / Exact JSON match</h2><p>error / oom 计入全部用例分母；这不是语义评分。</p>")
    rows = []
    for side in ("baseline", "candidate"):
        acc = report["accuracy"][side]
        percentage = rounded(Fraction(acc["matched"], acc["total"]) * 100)
        rows.append([_text(side), _text(f'{acc["matched"]}/{acc["total"]}'), _number(percentage) + "%",
                     _text(report["status_counts"][side])])
    sections.append(_table(["Run", "匹配 / 全部", "精确匹配率", "来源状态计数"], rows))
    a = report["accuracy"]
    pp = rounded((Fraction(a["candidate"]["matched"], a["candidate"]["total"]) -
                  Fraction(a["baseline"]["matched"], a["baseline"]["total"])) * 100)
    sections.append("<p>Candidate − baseline: <strong>" + _number(pp) + " 个百分点 / percentage points</strong></p>")
    sections.append("<h2>配对指标 / Paired metrics</h2><p>每项仅使用两边均 ok 且该值均可用的同一组用例；差值 = candidate − baseline。缺失不补零。汇总四舍五入至 6 位小数。</p>")
    rows = []
    for metric in METRICS:
        item = report["metrics"][metric]
        rows.append([_text(metric), _text(item["paired_count"]), _number(item["baseline_mean"]),
                     _number(item["candidate_mean"]), _number(item["delta"]), _text(item["excluded_case_ids"])])
    sections.append(_table(["指标 (ms / tokens·s⁻¹ / MiB)", "配对数", "Baseline mean", "Candidate mean", "Δ", "排除用例"], rows))
    sections.append("<h2>元数据差异 / Metadata differences</h2><p>这些差异可能影响结果；工具未验证实验可比性，也不认证统计显著性。</p>")
    rows = [[_text(d["field"]), _text(d["baseline"]), _text(d["candidate"])] for d in report["compatibility"]["metadata_differences"]]
    sections.append(_table(["Field", "Baseline", "Candidate"], rows) if rows else "<p>无元数据差异 / No metadata differences.</p>")
    sections.append("<h2>逐用例 / Cases</h2><p>按 case_id 排序。三个原始指标依次为 TTFT (ms)、decode (tokens/s)、peak RSS (MiB)。源自报 error/oom 上的数值保留展示，但不参加配对汇总。</p>")
    rows = []
    for case in report["cases"]:
        row = [_text(case["case_id"])]
        for side in ("baseline", "candidate"):
            item = case[side]
            row.extend([_text(item["status"]), _text(item["exact_match"])] + [_number(item["metrics"][m]) for m in METRICS])
        rows.append(row)
    sections.append(_table(["Case", "B status", "B exact", "B TTFT", "B decode", "B RSS", "C status", "C exact", "C TTFT", "C decode", "C RSS"], rows))
    sections.append("<footer>" + "<br>".join(_text(item) for item in report["provenance"]["limitations"]) + "</footer>")
    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content=""" + '"' + CSP + '"' + """>
<title>EdgeEval-Bench · Offline comparison</title><style>
*{box-sizing:border-box}body{margin:0;background:#f2f5f8;color:#192536;font:15px/1.65 system-ui,sans-serif}
main{max-width:1320px;margin:36px auto;padding:32px;background:white;border:1px solid #d5dfe9;border-radius:14px}
h1{font-size:34px;letter-spacing:-1px;margin:0}h2{font-size:23px;margin-top:36px;border-bottom:2px solid #dce6ee;padding-bottom:8px}
h3{font-size:17px;margin:20px 0 8px}.subtitle{color:#526477;margin-top:3px}.warning,.synthetic{padding:16px 20px;border-radius:8px;margin:16px 0}
.warning{background:#fff0d7;border-left:5px solid #ac6500}.synthetic{background:#e8efff;border-left:5px solid #365fb0}
.table-wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}td,th{text-align:left;padding:10px;border:1px solid #dce3eb;vertical-align:top;overflow-wrap:anywhere}
th{background:#eaf0f6}tbody tr:nth-child(even){background:#f7f9fb}footer{margin-top:32px;border-top:1px solid #dce3eb;padding-top:20px;color:#526477;font-size:13px}
@media(max-width:700px){main{margin:0;padding:18px;border-radius:0}h1{font-size:28px}td,th{padding:7px}}
</style></head><body><main>""" + "".join(sections) + "</main></body></html>\n"
