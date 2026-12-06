# EdgeEval-Bench：离线结果导入与对比 MVP

状态：2026-11-29 已授权的离线 MVP 实施基线；实现与实际验收证据分别记录，不代表真机或模型验证。

## 假设与边界

- 使用者能将既有结果整理为固定 JSON；MVP 不适配任意日志、CSV、厂商输出。
- 一次对比两个 run，各包含一套完整且相同的用例；暂不支持部分交集对比或多次重复实验。
- 纳入结构化精确匹配；每个用例提供原始 `expected`，成功结果提供原始 `actual`。
- 所有性能数值均为输入文件自报；即使写有“实测”，工具也不将其升级为已验证证据。
- 本轮继续跳过真机、模型执行、MCP、ADB、自动切网、性能采集、SDK/模型下载。
- 不做语义/LLM 评分、预汇总准确率导入、统计显著性、排行榜、公平性认证、自动回归门限或市场性能承诺。

## 三种最小方案

| 方案 | 优点 | 代价 | 结论 |
|---|---|---|---|
| A. 固定 JSON v1 + 标准库 CLI | 输入含义明确，可失败测试，可离线复现；没有服务依赖 | 使用者需手动整理数据 | 推荐，完整覆盖本轮需求 |
| B. 仅导入每批已汇总指标 | 实现最少 | 无法核对 case、分母、配对样本和 expected；容易掩盖缺失值 | 不满足可审计比较 |
| C. 通用日志转换器 + 浏览器应用 | 导入方式更多 | 新增格式适配、部署和依赖，验证面明显扩大 | 后续有真实需求再讨论 |

## 输入 JSON v1

`acceptance.json` 的 `input_schema` 给出逐字段 JSON Schema；以下是合法的合成示例。schema 不能表达的规则另列为 `invariants`，两者共同构成合同。

```json
{
  "schema_version": 1,
  "run_id": "demo-baseline",
  "suite": {"suite_id": "structured-demo", "suite_revision": "1", "protocol_id": "demo-protocol-1"},
  "device": {"label": "synthetic-device", "os": "synthetic-os"},
  "model": {"label": "synthetic-model", "revision": "v1"},
  "runtime": {"label": "synthetic-runtime", "version": "1"},
  "source": {"kind": "synthetic", "description": "Illustrative values only", "claims": []},
  "cases": [
    {"case_id": "case-001", "status": "ok", "expected": {"answer": 42}, "actual": {"answer": 42},
     "metrics": {"ttft_ms": 120, "decode_tokens_per_s": 25.5, "peak_rss_mib": null}},
    {"case_id": "case-002", "status": "oom", "expected": {"answer": 7}, "metrics": {}}
  ]
}
```

- 顶层、suite、元数据、source、case、metrics 只接受 schema 指定字段；`expected` / `actual` 内部允许任意合法 JSON。
- UTF-8 无 BOM；必须严格 JSON。任意深度重复对象键、NaN、Infinity、-Infinity 均拒绝。
- 固定输入 profile：单文件最多 16 MiB（16,777,216 原始字节，包含空白）；cases 最多 10,000；JSON 容器嵌套最多 32 层（根对象为第 1 层，数组/对象均计层）。读取最多上限+1 字节后判断大小；在 JSON 解析前以识别字符串/转义的容器扫描检查深度，不递归扫描任意深输入。超限退出 2、`E_LIMIT`，不创建输出。
- 数字 token 最长 64 个 ASCII 字符（包括符号、小数点、指数）；按 token 精确解析出的 Decimal 系数最多 37 位、tuple exponent 在 [-18,18]，绝对值 ≤10^18。所有限制都检查，不做截断/舍入/指数展开；例如 `1e18`、`1e-18` 合法，`1e19`、`1e-19`、`1e400` 和 `1.0000000000000000000` 超域。该范围也约束 expected/actual 中的数字；表达同一数值的超长写法须由使用者整理，不自动规范化接收。超域同为 `E_LIMIT`。
- 标识符使用 ASCII 字母/数字及 `._-`，1–128 字符，首位为字母或数字。其余必填文本必须含非空白字符。
- `run_id` 表示一次保存结果的身份，不证明它在何时或如何采集；device/model/runtime 都是来源自报元数据。
- `source.kind` 仅为 `synthetic` 或 `imported`。`claims` 是原样显示的声明文本列表；没有 `verified`、`airgap` 或 `npu` 权威字段。
- `cases` 至少一个，`case_id` 在本 run 内唯一，数组顺序不影响对齐。
- `status` 仅为 `ok`、`error`、`oom`，表示来源报告的结果状态，不是工具检测出的 OOM。
- `expected` 必填，任何 JSON 值（含 null）均合法。`status=ok` 时 `actual` 必填，null 是实际 JSON null；`error/oom` 时禁止 `actual`。
- `metrics` 必填；其中三个数值字段可省略或为 null，两者都表示不可用，报告均为 null，绝不补零或插值。
- `ttft_ms` 为有限数值且 ≥0；`decode_tokens_per_s` 为有限数值且 >0；`peak_rss_mib` 为有限数值且 ≥0。bool、数值字符串、负值均拒绝。
- 单位固定在字段名：毫秒、生成 tokens/秒、MiB（2^20 bytes）。例如 `ttft_s`、`rss_mb`、`units` 等额外字段直接拒绝。工具无法检测被错误贴上合法字段名的单位。
- `protocol_id` 标识来源使用的测量约定（请求起点、token 计数、decode 区间、RSS 进程范围等），不是工具核验过的测量方法；MVP 不生成或解析协议文档。

## 校验与兼容性

`validate` 对一份输入检查 schema 和不变量。`compare` 先完整校验两份输入，再要求：

1. `schema_version`、整个 `suite` 三字段完全相同。
2. 两个 `run_id` 不同，且 `case_id` 集合完全相同；不静默丢弃新增或缺失用例。
3. 每个对齐用例的 `expected` 按下述 JSON 精确规则相同；发现变更即拒绝整次比较。

device/model/runtime 允许不同，这是比较版本或设备的用途。报告逐项列出这些元数据差异，并声明这些差异可能影响结果，工具没有验证实验可比性。

精确匹配规则：对象键顺序不重要；数组顺序重要；字符串区分大小写且不 trim、不做 Unicode 归一化；null 仅与 null 相等；bool 不与 number 相等；number 按精确十进制值比较（`1` 与 `1.0` 相同，`1.0000000000000001` 与 `1` 不同），避免 Python 的 bool/int 相等或浮点舍入替代 JSON 语义。标准库十进制解析足够，不引入容差。

标准库实现路径明确为：`json.loads` 的 parse_int/parse_float 回调先检查 token 长度，再解析 bounded int/Decimal、检查系数/exponent/绝对值；parse_constant 拒绝非 JSON 常量，object_pairs_hook 拒绝重复键。schema_version 仅接受 parse_int 得到的整数 1，不接受 bool 或小数 token `1.0`。数值比较用精确 int/Decimal；汇总把这些有界数转换为 `fractions.Fraction`，用整数求和/除法保持精确，不依赖 Decimal 上下文精度。

## 比较计算与报告合同

- 用例 `exact_match`：`status=ok` 且 expected/actual 精确相等时为 true；其余为 false。
- 每个 run 的准确率 = 匹配用例数 / 全部用例数。报告给出 `matched`、`total`、`rate`，HTML 显示百分比并保留分子/分母；error/oom 不从分母消失。
- 精确匹配率差 = candidate.rate − baseline.rate；HTML 以百分点显示。不是语义准确率，也不是输入自带的汇总准确率。
- 每个 run 独立给出 `ok/error/oom` 计数。用例表按 case_id 排序，显示两边状态、匹配情况和三个原始指标（缺失显示“不可用”）。
- 对每个性能指标，只使用双方 status 均为 ok 且双方该值均非 null 的同一组 case。单侧数值、error/oom 的部分数值仍在用例表保留，但不参加性能汇总。
- 输出 `paired_count`、`excluded_case_ids`、`baseline_mean`、`candidate_mean`、`delta`；均值基于该指标配对集合，delta = candidate_mean − baseline_mean。没有配对样本时三数为 null，计数为 0。
- 指标均值/差值用精确有理数计算，再四舍五入保留 6 位小数，输出 JSON number（不强制补零）；先算精确均值和差，再各自舍入。rate 同样保留 6 位；准确率 delta 从未舍入分数计算。舍入使用整数分子×10^6 与分母的 `divmod`，余数×2≥分母时进位；负数对绝对值进位后恢复符号（half-up，远离零），不经过 float。无百分比性能差、分位数、置信区间、显著性或总体“通过/退化”判定。
- JSON 报告版本为 `report_schema_version: 1`；字段分组固定为 `inputs`、`compatibility`、`accuracy`、`status_counts`、`metrics`、`cases`、`provenance`，具体最小字段见 acceptance.json。
- 用例报告仅保存状态、精确匹配布尔值和指标；不重复保存任意 expected/actual JSON，复查时依赖原始输入及其哈希。报告写出使用小型固定结构序列化助手：字符串/键统一交给 `json.dumps`，bool/null/int 使用合法字面量，指标和舍入结果仅由已校验系数/整数小数位生成无指数 JSON number token；递归仅限工具自己构造的固定字典/列表。不使用 float、私有 JSON encoder、用户文本拼接或 marker 字符串替换，也不开发通用 JSON 转换库。
- `inputs.baseline/candidate` 包含解析后的绝对输入路径、原始字节 SHA-256、run_id 和完整 source/device/model/runtime/suite 元数据。
- `provenance.verification` 始终为 `unverified`；保留两个 source.kind。任意 synthetic 输入均醒目标示“含合成输入”。所有报告均醒目标示“离线导入，来源声明未经核验；未验证设备、模型、断网、NPU 或真实性能”。
- 哈希证明被处理的输入字节身份，不能证明结果真实、设备执行或外部文件未被他人更改。

## CLI 与文件安全

后续开发补充（2026-11-30）：本文件记录最初 MVP。新增的可选 `gate` 命令、用户明确指定阈值、精确判定与退出码 3/4 以 [README 的门禁约定](../../README.md#opt-in-regression-gate--自选回归门禁) 为准；以下原 MVP 中“不加可配置阈值”的范围描述不包含该后续功能。原 `validate` / `compare` 行为保持不变。

```text
python -m edgeeval validate saved-run.json
python -m edgeeval compare baseline.json candidate.json --out reports/comparison-001
```

- `validate` 成功向 stdout 输出 JSON：`valid:true`、schema_version、run_id、case_count、输入绝对路径、sha256、source.kind、verification=unverified；不创建文件。
- `compare` 成功在新目录内恰好生成 `report.json` 与 `report.html`；stdout 输出 JSON 状态和两份产物绝对路径。
- 输入仅以只读方式读取；每个文件一次读成字节，在同一字节快照上计算 SHA-256 并解析，避免哈希与解析来自两次读取。
- `--out` 必填，父目录必须存在，目标目录必须不存在；已存在的空目录也拒绝。所有输入和兼容性检查通过、两份报告在内存生成后才创建目标目录。
- 用排他创建写入文件，不覆盖、不合并、不清空任何目录，也不删除失败时已产生的部分输出。若发生 I/O 失败，非零退出并报告可能存在的部分产物；重试须选择新目录。
- 退出码：0=操作完成（包括数据对比有差异）；2=CLI/JSON/schema/profile超限/兼容性/目标目录已存在错误；1=读取/写入等 I/O 错误。失败 stderr 输出含稳定 error.code、message、相关 JSON path 或输入路径的 JSON；stdout 不输出成功结果。缺失输出父目录是 I/O 错误。
- JSON 采用 UTF-8，拒绝非有限输出数字；用例/排除列表排序。除输入的绝对路径外，输出不包含生成时间、随机值等易变字段，相同输入同一位置复现相同报告内容。
- HTML 为单文件、内联 CSS、静态表格；无 JavaScript、外部字体/CDN、图片、iframe、form、链接或网络资源。全部输入文本（含 JSON 展示、路径和声明）通过 `html.escape(..., quote=True)` 进入文本内容，禁止拼接为标签、属性或原始 HTML。
- HTML 的 CSP 为 `default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'`。打开报告无需 Web 服务，报告也不主动联网。

## 拟建仓库结构与实施顺序

```text
EdgeEval-Bench/
  README.md
  edgeeval/__init__.py
  edgeeval/__main__.py     # 参数/退出码/文件与哈希；入口不含业务计算
  edgeeval/core.py         # 严格校验、JSON 精确比较与配对汇总
  edgeeval/report.py       # JSON 结果组织与静态 HTML 转义
  tests/test_edgeeval.py   # unittest；临时目录；子进程 CLI 验收
  examples/baseline.json   # synthetic
  examples/candidate.json  # synthetic
```

不加服务框架、JS 构建、数据库、插件系统、可配置阈值或可变单位。schema 和本设计的必要说明可收进 README，避免维护两套配置和运行时规则。

| 顺序 | 交付 | 验证 |
|---|---|---|
| 1，用户确认后 | 建独立仓库；严格输入校验与 CLI validate | 先写非法输入/重复键/数值错误的失败测试，再通过 |
| 2，依赖 1 | 精确匹配、兼容性和配对汇总 | 手算小样本、改 expected 拒绝、缺失不补零、case 重排一致 |
| 3，依赖 2 | JSON + HTML 与 synthetic 示例 | 注入载荷仅为文本；无外部资源；新目录输出；输入哈希前后一致 |
| 4，依赖 3 | 独立目录端到端验收与 README | Python 3.11+ unittest 全通过；实际命令输出可复查；不声称设备验证 |

完成标准：acceptance.json 全部测试有实际执行记录；两个示例命令可运行；HTML 人工打开可读；原输入字节/哈希保持一致；不覆盖旧产物；README 明确来源与范围限制。设计文件可解析或 schema 看似完整不等于实现完成。

设计自检：已明确输入大小/深度/数字域、空样本分母、null 与实际 JSON null、bool 数值、十进制相等、兼容性、来源标签、配对集合、精确运算/舍入/写出、输出失败与不可覆盖语义；无待定字段。

## Sustained device-probe addendum (v0.3 candidate)

This extends the existing probe/sampler, not Snapshot v1. `--duration-seconds` is optional, finite and in `(0, 3600]`; booleans/non-finite API values are rejected. Sustained runs require explicit model/quantization labels and repeat the unchanged validated suite with concurrency 1. No duration retains one pass and the original three output files. Duration adds `device-reality-card.json/.html`, using the same exclusive output-directory creation and CSP/escaping rules.

- Session IDs are ASCII identifiers, generated or inherited from `DROID_CHAOS_SESSION_ID`; an explicit mismatch is rejected. The ID appears in the probe metadata, case failures, samples and card. Snapshot v1 receives no new fields; sustained snapshots use deterministic `turn-00001` IDs, so equal case/expected sets can use the existing comparison/gate with distinct run IDs. The card is an observation artifact, not a new acceptance threshold system.
- The session starts after sampler preflight. HTTP uses the host monotonic clock regardless of telemetry clock; fixture inference uses its simulated clock. Stop starting requests at the target, or at 10,000 requests/non-advancing simulated time. A started request is bounded by its own total timeout (including slow-drip streaming) and may finish after target; bounded sampling can also extend elapsed time. Record requested duration, elapsed duration, overrun and completion/stop status. Do not describe an overrun as exactly 300 seconds.
- Set window width to `min(30000ms, target/2)`. Requests are selected by completion time: first `[0,width]`, last `(target-width,target]`. Samples use their host/session collection timestamp with inclusive window endpoints; source timestamps/clocks remain separate. Over-target requests/samples remain in the detailed report but do not enter windows.
- Each window reports request/success/sample counts and per-metric value, count and status. TTFT/TPS and JSON-object grammar error rate are means; RSS/PSS/temperature are peaks. Missing tool calls are unavailable grammar observations, not zero errors. Semantic/schema checks stay in the existing tool-call report. Empty/incomplete first windows are `baseline_partial`; missing required metric types, errors or reached sample storage limits make measurement status partial. The existing sampler stores at most 2,000 samples.
- Card RSS uses `TOTAL RSS` only; legacy Snapshot/probe RSS retains its original PSS/heap fallback for compatibility. Non-streaming completion time and chunk-count throughput are estimates, explicitly marked. Missing metrics remain null. Card measurement completion never implies quality acceptance: `quality_verdict=not_evaluated`.
- Snapshot v1 remains limited to 16 MiB. Count case UTF-8 JSON bytes and array separators incrementally before appending; stop with `E_LIMIT` if that budget is exceeded. Before any output write, check exact final bytes including metadata/newline and validate those serialized bytes through `parse_snapshot`. Over-budget direct runs exit 2 with no new output directory/card/success; an enclosing lease can retain child error/session/cleanup evidence. Do not truncate expected/actual fields or raise the global limit.
- Provenance separately identifies inference kind/clock, telemetry kind/clock, metric sources, synthetic mode and endpoint placement. Endpoint placement and model execution remain unverified; attaching ADB does not prove on-phone inference. PID disappearance/restart is an observation; the legacy `lmk_detected` flag does not establish OOM/LMK, and PID loss alone must not produce status `oom`.

Software acceptance uses deterministic 300-second simulated replay plus short controlled local HTTP streaming and failure cases. It does not establish physical thermal behavior. A future physical run requires explicit manual start and sufficient droid-chaos lease budget. A bounded mmap pressure app is deferred; trim/force-stop are not pressure or OOM proof.
