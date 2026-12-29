# EdgeEval-Bench

[English](README.md) · [简体中文](README.zh-CN.md)

[![CI](https://github.com/LeeJUNhao791/edgeeval-bench/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/LeeJUNhao791/edgeeval-bench/actions/workflows/test.yml)
[![Release](https://img.shields.io/github/v/release/LeeJUNhao791/edgeeval-bench)](https://github.com/LeeJUNhao791/edgeeval-bench/releases/latest)
[![MIT License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

基于 Python 3.11+ 标准库的端侧模型评测工具：支持固定 JSON v1 离线严格校验、逐用例对比、自选回归门禁、离线工具调用 Schema 与量化漂移门禁（`tool-drift`）、离线思考预算与量化退化门禁（`think-budget`）、多轮 Agent 循环退化与效率门禁（`loop-drift`），以及单并发（`concurrency=1`）本地 HTTP/ADB 实机探针（`device-probe`），输出确定性的静态 JSON 与 HTML 报告。

![EdgeEval-Bench 15 秒终端实机演示（validate、compare、gate 与 device-probe）](docs/assets/edgeeval-bench-demo.gif)

![EdgeEval-Bench 离线校验、对比与回归门禁流程示意图（合成示例）](docs/assets/edgeeval-demo.svg)

*上图为合成示例，展示 `validate`、`compare` 与自选 `gate` 门禁流程及退出码 `0` / `3` / `4`。关于本地回环 HTTP 与 ADB 硬件在环采样或 `--mock-fixture` 离线回放，见下文 [单并发设备探针（device-probe）](#单并发设备探针device-probe)。*

**所有导入与模拟回放数据及来源声明均为 `unverified`。示例是 `synthetic` 合成数据，不代表真实设备或模型性能。**

## 快速运行

需要 **Python 3.11+**；离线 `validate`/`compare`/`gate` 与 `--mock-fixture` 回放仅使用标准库，无需安装包或联网。完整测试套件因包含源码打包夹具，额外需要 Git。在仓库根目录运行：

```sh
python -m edgeeval validate examples/baseline.json
python -m edgeeval compare examples/baseline.json examples/candidate.json --out demo-comparison
python -m edgeeval gate examples/baseline.json examples/candidate.json --out demo-gate --max-accuracy-drop-pp 0 --max-ttft-increase-ms 0 --max-rss-increase-mib 50
python -m edgeeval tool-drift --schema examples/tool_drift/mobile_tools.json --baseline examples/tool_drift/q8_traces.jsonl --candidate examples/tool_drift/q4km_traces.jsonl
python -m edgeeval tool-drift --schema examples/tool_drift/mobile_tools.json --baseline examples/tool_drift/q8_traces.jsonl --candidate examples/tool_drift/q4km_gbnf_traces.jsonl --out demo-tool-drift
python -m edgeeval think-budget --baseline examples/think_budget/q8_baseline.jsonl --candidate examples/think_budget/q4_degenerated.jsonl
python -m edgeeval think-budget --baseline examples/think_budget/q8_baseline.jsonl --candidate examples/think_budget/q4_tuned.jsonl --out demo-think-budget
python -m edgeeval loop-drift --baseline examples/loop_drift/q8_clean_loops.jsonl --candidate examples/loop_drift/q4km_thrashing_loops.jsonl
python -m edgeeval loop-drift --baseline examples/loop_drift/q8_clean_loops.jsonl --candidate examples/loop_drift/q4km_tuned_loops.jsonl --out demo-loop-drift
python -m edgeeval device-probe --mock-fixture examples/mock_probe_fixture.json --suite examples/tool_call_suite.json --package com.example.edgeeval --out demo-probe
python -m edgeeval validate demo-probe/snapshot.json
python -B -m unittest discover -s tests -v
```

`validate` 直接向 stdout 输出校验 JSON，不创建文件。`compare` 会在新目录中精确写入 `report.json` 与 `report.html`。可在浏览器直接打开 `demo-comparison/report.html`，其中不含脚本或外部资源。上述示例产生基线 1/4 对比候选 3/4 精确匹配，以及一组 100 → 80 ms 的 TTFT 配对。

目标目录必须不存在（空目录也拒绝），父目录必须已存在。重跑时换一个新目录。工具只读输入，不覆盖或删除已有文件；写入失败可能保留部分新产物，错误会说明，重试也须选择新目录。

针对 [v0.6.0 稳定源码发布版](https://github.com/LeeJUNhao791/edgeeval-bench/releases/tag/v0.6.0)，请同时下载对应的 `edgeeval-bench-source.zip`、`manifest.json` 和 `SHA256SUMS`（或直接从源码克隆并检出 `v0.6.0`）。该 60 文件压缩包包含离线 `loop-drift`、`think-budget`、`tool-drift`、持续 `device-probe`、Device Reality Card、`gate` 与匹配的源码检查器，ZIP 根目录为 `edgeeval-bench/`。请按 [源码发布说明](docs/source-preview.md) 中的匹配检查器、Windows/Linux 快速启动及私有数据准备流程检查后运行，并参阅 [CHANGELOG.md](CHANGELOG.md) 了解本版本范围。运行时无需安装（仅需 Python 3.11+ 标准库）；构建源码包与打包测试另需 Git。本版本以源码 ZIP 分发，不通过 PyPI 或 Python 包形式分发。

## 输入约定（v1）

可复制 [baseline.json](examples/baseline.json) 与 [candidate.json](examples/candidate.json) 作为起点。完整字段模式、边界、不变量与验收用例见 [v1 契约](docs/design/acceptance.json)；规则说明见 [离线 MVP 设计文档](docs/design/offline-mvp.md)。

每次运行需提供 `schema_version: 1`、互异的 `run_id`、`suite`、自报的 `device`/`model`/`runtime`、`source` 与非空 `cases`。`source.kind` 仅可为 `synthetic` 或 `imported`；“NPU”、“airgap” 或 “measured” 等声明均为未校验的纯文本。`protocol_id` 用于标识来源的评测约定，工具本身不核验该约定。

- 对比要求基线与候选具有完全一致的 suite ID / revision / protocol、`case_id` 集合以及每条用例的 `expected` JSON，忽略用例顺序。允许 `device`/`model`/`runtime` 元数据变更，报告会列出变更并附带“实验可比性未认证”提示。
- 每条用例须包含唯一 `case_id`、自报 `status`（`ok`/`error`/`oom`）、`expected` 与 `metrics`。仅 `ok` 要求提供 `actual`（JSON `null` 视为有效实际值）；`error`/`oom` 必须省略 `actual`。
- 精确 JSON 匹配忽略对象键顺序，保留数组顺序与精确字符串，区分布尔值与数字，并按十进制精确比较数值（`1` = `1.0`）；不进行语义或 LLM 评分。
- 准确率分母包含 **全部用例**（包括 `error`/`oom`）。候选减基线的准确率差值在 JSON 中以比率表示，在 HTML 中以百分点（pp）表示。
- 可选指标：`ttft_ms` ≥ 0、`decode_tokens_per_s` > 0、`peak_rss_mib` ≥ 0（MiB = 2²⁰ 字节）。拒绝未知字段/单位、布尔值及数字字符串；缺失或 `null` 保持不可用，绝不当作 0。
- 每个指标仅统计 **双方状态均为 `ok` 且双方数值均存在** 的配对用例。报告展示配对数、排除原因、配对均值及候选减基线差值；无配对时均值与差值为 `null`。汇总计算先使用精确有理数运算，再按四舍五入（round half up）保留 6 位小数；原始用例指标保持精确 JSON 数值。
- **固定输入限制**：UTF-8 无 BOM、严格 JSON；拒绝任意深度重复键和 `NaN`/`Infinity`。每文件 ≤ 16 MiB，1–10,000 个用例，容器深度 ≤ 32（根为 1）。每个数字 token ≤ 64 字符、Decimal 系数 ≤ 37 位、tuple exponent 在 `[-18, 18]`、绝对值 ≤ 10¹⁸，所有条件同时满足；`1e-18`/`1e18` 可用，`1e-19`/`1e19` 不可用。超域写法不会被截断、舍入或自动接收。标识符为 1–128 位 ASCII 字母/数字/`._-`，首位字母或数字；其余必填文本不得全为空白。

报告保留输入文件绝对路径、单次精确字节快照的 SHA-256、溯源信息与元数据。哈希仅用于识别已处理的字节，不能认证结果来源或证明真机执行。用例 `expected`/`actual` 保留在原输入文件中，不复制进报告。相同输入路径与字节下报告输出完全确定。

## 自选回归门禁

`gate BASELINE CANDIDATE --out NEW_DIR` 复用与 `compare` 相同的输入兼容性检查与只创建新目录报告逻辑，并要求 **至少显式指定一项阈值**，无默认阈值：

| 参数 | 允许的最大回归量 | 可接受范围 |
|---|---|---|
| `--max-accuracy-drop-pp` | 基线减去候选的精确匹配准确率（百分点） | 0–100 |
| `--max-ttft-increase-ms` | 候选减去基线的配对平均 TTFT（毫秒） | 0–10¹⁸ |
| `--max-rss-increase-mib` | 候选减去基线的配对平均峰值 RSS（MiB） | 0–10¹⁸ |

阈值使用有限 JSON 数字语法，并受与输入相同的有界数字规范约束。等于阈值视为通过。判定基于计数与原始用例指标的精确分数，且发生在 6 位小数显示舍入 **之前**；因此显示为等于阈值的观测值仍可能判定为回归。性能改善即便在阈值为 0 时也视为通过。准确率统计全部用例（含 `error`/`oom`）。每项性能规则仅统计同一用例双方 `status == ok` 且均有值的配对；缺失/`null` 保持不可用。暂不提供 TPS 门禁规则。

`--min-paired-cases N` 要求 1–10,000 的整数（默认为 1），且仅可与性能阈值配合使用。配对数低于该值的性能规则无论差值如何均判为 `insufficient_data`。总体判定优先级：任一已配置规则回归则为 `regression`；否则任一规则数据不足则为 `insufficient_data`；否则为 `pass`。

两份报告均会新增 `gate` 区块，仅包含总体状态及本次配置的规则（键名为 `accuracy_drop_pp`、`ttft_increase_ms`、`rss_increase_mib`）。每条规则记录 `limit`、舍入后的 `observed`（无配对时为 `null`）与 `status`；性能规则另包含 `paired_count` 与 `min_paired_cases`。原有对比与溯源字段保持不变。在两份报告全部写入成功后，`gate` 的 stdout 会附带 `gate_status` 与报告路径。这仅是对未验证静态保存数据的确定性规则校验，不构成统计学或真机性能声明。使用 `gate` 请选用 `v0.1.0-preview.3` 或当前源码检出；未改动的 18 文件 `v0.1.0-preview.1` 发布包早于该功能，需使用其对应标签的检查器。

## 错误与退出码

成功时向 stdout 输出 JSON；失败时向 stderr 输出包含 `error.code`、`message` 和 `location` 的 JSON，stdout 保持为空。

| 退出码 | 含义 |
|---|---|
| `0` | `validate`/`compare` 完成，或 `gate` 通过 |
| `3` | `gate` 检测到回归（两份报告已写入） |
| `4` | `gate` 数据不足（两份报告已写入） |
| `2` | 参数、JSON、模式/数值规范、重复用例、基线候选不兼容或输出目录已存在 |
| `1` | 输入/输出读写失败（可能残留部分新产物） |

稳定错误码：`E_ARGUMENT`、`E_JSON`、`E_SCHEMA`、`E_LIMIT`、`E_DUPLICATE_CASE`、`E_INCOMPATIBLE`、`E_OUTPUT_EXISTS`、`E_IO`。

## 单并发设备探针（`device-probe`）

`device-probe` 对本地回环 OpenAI 兼容 HTTP(S) 接口（`--endpoint`）或确定性离线夹具（`--mock-fixture`）执行严格 **单并发（`concurrency=1`）** 评测，并支持可选 Android ADB 硬件在环采样（`--adb SERIAL --package PKG_NAME`）：

```sh
python -m edgeeval device-probe \
  --endpoint http://127.0.0.1:8080/v1/chat/completions \
  --suite examples/tool_call_suite.json \
  --adb emulator-5554 \
  --package com.example.edgeeval \
  --model qwen2.5-3b \
  --quant q4_k_m \
  --out probe-run-01
```

核心机制与诚实边界：
- **严格安全护栏**：`--endpoint` 仅允许回环地址（`localhost`、`127.0.0.0/8`、`::1`）且禁止内嵌凭据；`--adb` 使用 `SERIAL_RE` 校验设备序列号（防空白/NUL/`-` 参数注入）并以 `shell=False` 调用 `adb -s <serial>`；`--package` 校验合法 Android 包名；`--out` 拒绝已存在的目录或文件（`E_OUTPUT_EXISTS`，退出码 `2`）。
- **逐次指标**：记录 `ttft_ms`（首个非空内容或工具调用增量的时间）、吞吐量、总耗时、多轮 `tps_drop_pct` 和工具调用合规情况。接口不返回 `usage.completion_tokens` 时，只能统计流片段，持续会话结果卡会标为估算；吞吐变化不证明热衰减因果关系。
- **ADB 采样（`edgeeval/adb_sampler.py`）**：采集 `dumpsys meminfo <pkg>` 的内存字段、尽最大努力读取热区温度（°C），并观测包名对应的 PID。兼容字段 `lmk_detected` 只表示 PID 消失/重启，不证明 OOM/LMK；不会再仅凭 PID 消失把用例改成 `oom`。
- **诚实溯源**：`probe-report.json` 与无脚本 CSP 加固的 `probe-report.html` 显式区分 `source.kind`（`real_adb` / `mock_simulation` / `http_endpoint`）与 `timing_source`（`wall_clock` / `simulated_clock`），且报告中绝不泄露宿主机绝对路径。
- **管线无缝衔接**：输出目录中的 `snapshot.json` 严格符合 `schema_version: 1`，可直接输入 `edgeeval validate`、`edgeeval compare` 与 `edgeeval gate`。

## 持续会话与 DeviceRealityCard

增加 `--duration-seconds 300 --model MODEL --quant QUANT`，即可按单并发重复原有固定套件。不传持续时间时，保持原来的单轮、三个文件输出；持续会话另生成 `device-reality-card.json` 与安全离线 HTML。模型/量化标签、套件与提示词哈希、并发数固定。`--session-id` 在采样、逐请求失败和外层 droid-chaos 租约间共享，也可从 `DROID_CHAOS_SESSION_ID` 继承；冲突 ID 会被拒绝。

下面离线命令推进 **300 秒模拟时钟**，不连接设备、不执行模型：

```sh
python -B -m edgeeval device-probe --mock-fixture examples/mock_probe_fixture.json --suite examples/tool_call_suite.json --package com.example.edgeeval --model demo-3b --quant int4 --duration-seconds 300 --session-id mock-soak-001 --run-id mock-soak-a --out mock-soak-a
python -B -m edgeeval validate mock-soak-a/snapshot.json
```

现有夹具有意包含失败，因此应看到 **partial（测量不完整）**。退出码 `0` 只表示产物生成，`quality_verdict` 恒为 `not_evaluated`。结果卡分开列出推理 HTTP/模拟来源、推理时钟、遥测来源/时钟、是否含合成数据，以及推理端点位置（`unverified`，连接 ADB 不代表模型运行在同一手机上）。

- HTTP 使用宿主机单调时钟，回放明确标为模拟时钟。到达目标后不再发起新请求；已发起请求可超过目标，但受整个请求的 `--timeout-seconds`（默认 30 秒）约束，慢速流也受限。报告记录实际时长、超出时长及完成状态；正在进行的遥测命令也会增加耗时。
- 首尾窗口固定为 `min(30 秒, 总时长/2)`，按请求完成时间归属；目标时间之后完成的请求保留在详细报告中，不计入窗口。TTFT/TPS 与工具 JSON 语法错误率取均值，内存/温度取峰值。每项带计数和 `available`/`partial`/`estimated`/`unavailable`，缺失值保持 `null`；首窗口缺失标为 `baseline_partial`。语法率只检查 JSON 对象语法，缺失工具调用保持未测；语义与 schema 合规仍看原有工具调用报告。
- 结果卡分类缺温度/内存、工具语法错误、超时和进程消失/重启，不自动判定热稳定性通过，也不推断 OOM。最多 10,000 次请求，模拟时钟不推进会明确停止并标为不完整；遥测保留原有 2,000 条上限。

Snapshot v1 保持 16 MiB 上限。探针逐次累计序列化用例的字节，并在写出前校验包含元数据/换行的最终 UTF-8 快照。重复请求超出预算时返回 `E_LIMIT`（退出 `2`），不创建新输出目录，也不输出成功结果或结果卡；外层 droid-chaos 租约仍保留子命令错误、会话 ID 与清理报告，不会通过截断 expected/actual 字段塞进预算。

原 `gate` 仍按明确阈值比较兼容 Snapshot v1。持续会话用不含 session ID 的 turn ID；需要用例/预期集合相同、run ID 不同。先用相同固定输入与 `--run-id mock-soak-b` 生成 `mock-soak-b` 后，可运行：

```sh
python -B -m edgeeval gate mock-soak-a/snapshot.json mock-soak-b/snapshot.json --max-ttft-increase-ms 0 --min-paired-cases 2 --out soak-comparison
```

这是已有的配对 TTFT 门禁，不是自动热稳定性验收。真实时钟运行的请求数可能不同，此时会拒绝不兼容输入，不会静默丢弃请求。

真机步骤只在未来获得手动启动授权并准备好设备和端点转发后执行；[droid-chaos 租约示例](https://github.com/LeeJUNhao791/droid-chaos/blob/main/README.zh-CN.md#持续会话封装)提供共享 ID、明确源码路径和足够 TTL。仅连接采样器仍不能证明端点在手机上。实际有界 mmap 内存压力应用留待后续；`trim_memory`/杀进程不构成 OOM 压力证明。

## 工具调用 Schema 与漂移门禁（`tool-drift`）

`tool-drift` 面向 1B–4B 端侧小模型提供离线确定性门禁，检查 Tool-Calling JSON Schema 合规性与跨量化/长上下文漂移（`Q8_0` 对比 `Q4_K_M` / `IQ4_XS`，`ctx<=1024` 对比 `ctx>1024`）：

![EdgeEval-Bench 15 秒 tool-drift 离线演示（Q4_K_M 失败退出码 1 对比 Q4_K_M+GBNF 通过退出码 0）](docs/assets/tool-drift-demo.gif)

*由 [examples/tool_drift/run_demo.py](examples/tool_drift/run_demo.py) 离线实跑合成夹具录制；完整脱敏输出见 [tool-drift-demo-transcript.txt](docs/assets/tool-drift-demo-transcript.txt)。*

```sh
python -m edgeeval tool-drift \
  --schema examples/tool_drift/mobile_tools.json \
  --baseline examples/tool_drift/q8_traces.jsonl \
  --candidate examples/tool_drift/q4km_traces.jsonl \
  --min-pass-rate 0.90 --max-drift 0.05 --format text --out tool-drift-out
```

| 规则 | 检测内容 |
|---|---|
| `TD101` | 模型将原始 JSON 或 `<tool_call>` 泄露在 `assistant_text` / `content` 纯文本中，而非结构化 `tool_calls` |
| `TD102` | 未闭合/错配的 `<tool_call>` 标签、未闭合 JSON 代码块，或格式错误/非对象的 JSON 参数 |
| `TD103` | JSON Schema 违规（`type`、`required`、`properties`、`enum`、`minimum`/`maximum`、`additionalProperties` 与嵌套对象/数组） |
| `TD104` | 调用了 `--schema` 中不存在的幻觉工具、与 `expected_tool` 不匹配，或漏掉预期工具调用 |
| `TD201` | 候选通过率低于 `--min-pass-rate` 或 `基线 − 候选 > --max-drift`（精确分数判定），含 `ctx<=1024` / `ctx>1024` 分桶与首个回归用例 |

- **三态退出码契约**：`0` = 门禁通过，`1` = Schema/漂移门禁失败（`TD201`），`2` = 无法执行 / 非法参数、损坏 JSON/JSONL、重复 `case_id`、软链接输入（`E_SYMLINK`）或目标 `--out` 已存在（`E_OUTPUT_EXISTS`）。
- **单文件审计与基线漂移对比**：省略 `--baseline` 仅按 `--min-pass-rate`（默认 `0.90`）做单文件合规审计；提供 `--baseline` 时同时按 `--max-drift`（默认 `0.05`）拦截跨量化回归。
- **离线安全与脱敏**：`--format text|json|markdown|html` 控制标准输出；可选只创建新目录的 `--out` 写入 `tool-drift-report.{json,html,md,txt}`，自动脱敏 `<USER_HOME>` / `<REDACTED_SECRET>` 并输出无脚本 CSP 加固 HTML。

## 思考预算与量化退化门禁（`think-budget`）

`think-budget` 面向端侧推理模型提供离线确定性门禁，拦截低比特量化引发的思考 Token 膨胀、未闭合 `<think>` 答案饥饿以及重复死循环（支持单文件审计或基线-候选配对量化回归对比）：

![EdgeEval-Bench 15 秒 think-budget 离线演示（Q4 退化失败退出码 3 对比 Q4 调优通过退出码 0）](docs/assets/think-budget-demo.gif)

*由 [examples/think_budget/run_demo.py](examples/think_budget/run_demo.py) 离线实跑合成夹具录制；完整脱敏输出见 [think-budget-demo-transcript.txt](docs/assets/think-budget-demo-transcript.txt)。*

```sh
python -m edgeeval think-budget \
  --baseline examples/think_budget/q8_baseline.jsonl \
  --candidate examples/think_budget/q4_degenerated.jsonl \
  --max-think-ratio 4.0 --max-think-ratio-increase 2.0 --out think-budget-out
```

| 规则 | 检测内容 |
|---|---|
| `TB101` | 思考 Token 或思考/答案比率膨胀（`--max-think-ratio`、`--max-think-tokens` 及配对模式 `--max-think-ratio-increase`） |
| `TB201` | 未闭合 `<think>` / `<|thought|>` / `<thought>` 标签截断，或思考块内 `finish_reason == "length"` 导致的空答案饥饿（`--max-unclosed-cases`、`--max-unclosed-rate-pp`） |
| `TB301` | 低比特量化滑动窗口子句重复、连续循环 N-Gram 与尾部 4-Gram 多样性塌缩（`--max-loop-cases`、`--max-loop-rate-pp` 及配对循环率差值） |

- **三态退出码契约**：`0` = 门禁通过，`3` = 思考预算/截断/循环门禁违规（在退出 `3` 前写出报告），`2` = 非法参数、损坏 JSON/JSONL、重复 `case_id`、软链接输入或父目录穿越（`E_SYMLINK`）或 `--out` 已存在（`E_OUTPUT_EXISTS`）。
- **多标签解析与诚实 Token 标注**：解析 `<think>...</think>`、`<|thought|>...<|/thought|>`、`<thought>...</thought>`、预填闭合标签以及显式 `reasoning_content`/`content`/`tool_calls`/`finish_reason`/`usage`，明确区分 `exact`（源自 `usage`）与 `estimated`（确定性字符/词启发式）。
- **只创建产物与安全加固**：`--format text|json|markdown|html` 控制标准输出；只创建新目录的 `--out` 写入 `think-budget-report.{json,md,html}`，内置纯 SVG 基线-候选对比汇总图、无脚本 CSP（`script-src 'none'`）以及 `<USER_HOME>` / `<REDACTED_SECRET>` 脱敏。

## 多轮 Agent 循环退化与效率门禁（`loop-drift`）

`loop-drift` 面向端侧量化小模型与多轮 Agent 轨迹提供离线确定性门禁，拦截无进展空转循环、后期轮次 Schema 契约塌缩、无视报错盲目重试以及管家型 Token 浪费（支持单文件审计或基线-候选配对回归对比）：

![EdgeEval-Bench 15 秒 loop-drift 离线演示（Q4_K_M 空转退化失败退出码 3 对比 Q4_K_M 调优通过退出码 0）](docs/assets/loop-drift-demo.gif)

*由 [examples/loop_drift/run_demo.py](examples/loop_drift/run_demo.py) 离线实跑合成夹具录制；完整脱敏输出见 [loop-drift-demo-transcript.txt](docs/assets/loop-drift-demo-transcript.txt)。*

```sh
python -m edgeeval loop-drift \
  --baseline examples/loop_drift/q8_clean_loops.jsonl \
  --candidate examples/loop_drift/q4km_thrashing_loops.jsonl \
  --max-thrash-rate 0.15 --max-late-drop-pp 10 --max-error-blind-retries 0 --max-housekeeping-ratio 0.25 --out loop-drift-out
```

| 规则 | 检测内容 |
|---|---|
| `LD101` | 连续或周期性重复相同 `(tool_name, normalized_args)` 且零工作区/状态进展的空转循环（`repeat_thrash_rate`、`max_consecutive_noops`） |
| `LD201` | 早期轮次（`turn <= 3`）对比后期轮次（`turn >= 4`）的工具调用 JSON/Schema 合规塌缩（`late_turn_schema_drop_pp`、可选 `--schema` 与 `--min-late-turns`） |
| `LD301` | 忽略上一轮报错并盲目重试失败工具、幻觉 CLI 参数（`unknown flag`）或缺失/拒访路径（`error_blind_retry_count`、`error_blind_retry_rate`） |
| `LD401` | 管家/无效空转 Token 占比（`housekeeping_token_ratio`）与单步进展 Token 成本（`tokens_per_progress_step`）效率回归 |

- **四态退出码契约**：`0` = 门禁通过，`3` = 检测到循环退化或效率回归（在退出 `3` 前写出报告），`4` = 配置 `--min-late-turns` 且后期轮次不足（无回归时），`2` = 非法参数、损坏 JSON/JSONL、重复 `case_id`、软链接输入或父目录穿越（`E_SYMLINK`）或 `--out` 已存在（`E_OUTPUT_EXISTS`）。
- **多格式轨迹与诚实计数**：兼容 JSONL 或 JSON（数组、包装对象或单条轨迹），支持扁平 `tool_name`/`arguments` 与嵌套 OpenAI `tool_calls`，明确标注 `exact`（源自每轮 `tokens`/`usage`）与 `estimated` 启发式计数。
- **只创建产物与纯 SVG 时间轴**：`--format text|json|markdown|html` 控制标准输出；只创建新目录的 `--out` 写入 `loop-drift-report.{json,md,html}`，内置纯 SVG **多轮循环塌缩时间轴**、无脚本 CSP（`script-src 'none'`）与 `<USER_HOME>` / `<REDACTED_SECRET>` 脱敏。

## 范围与边界

`validate`、`compare`、`gate`、`tool-drift`、`think-budget` 与 `loop-drift` 仅离线处理用户准备的固定 JSON/JSONL，不执行模型，也不作统计显著性证明。自选 `device-probe` 子命令提供单并发（`concurrency=1`）本地回环 HTTP 探针及可选 ADB `dumpsys`/温度/`pidof` 采样（或 `--mock-fixture` 离线确定性回放）；它不认证 NPU/GPU 硬件加速、不核验断网隔离、不作统计显著性证明，且 mock 模拟结果绝不冒充真机实测证据。输入/输出错误优先于门禁结果；报告写入失败时不会输出成功 stdout。

CI 在 Windows 与 Linux 的 Python 3.11 环境下检查标准库行为；本地测试、mock 探针与浏览器检查证据独立于真机实测证据单独记录。

## 参与贡献与许可证

请参阅 [CONTRIBUTING.md](CONTRIBUTING.md)、[SECURITY.md](SECURITY.md) 与 [CHANGELOG.md](CHANGELOG.md)。本项目基于 [MIT License](LICENSE) 开源。
