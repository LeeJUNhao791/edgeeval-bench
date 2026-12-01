# EdgeEval-Bench

[English](README.md) · [简体中文](README.zh-CN.md)

[![CI](https://github.com/LeeJUNhao791/edgeeval-bench/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/LeeJUNhao791/edgeeval-bench/actions/workflows/test.yml)
[![Release](https://img.shields.io/github/v/release/LeeJUNhao791/edgeeval-bench?include_prereleases)](https://github.com/LeeJUNhao791/edgeeval-bench/releases)
[![MIT License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

离线导入固定 JSON v1 评测结果，完成严格校验、按用例对比及自选回归门禁检查，并生成确定性的静态 JSON + HTML 报告。

![EdgeEval-Bench 离线校验、对比与回归门禁流程示意图（合成示例）](docs/assets/edgeeval-demo.svg)

*上图为合成示例，展示 `validate`、`compare` 与自选 `gate` 门禁流程及退出码 `0` / `3` / `4`。*

**所有数据及来源声明均为 `unverified`。示例是 `synthetic` 合成数据，不代表真实设备或模型性能。**

## 快速运行

需要 **Python 3.11+**；运行时仅使用标准库，无需安装包或访问网络。完整测试套件因包含源码打包夹具，额外需要 Git。在仓库根目录运行：

```sh
python -m edgeeval validate examples/baseline.json
python -m edgeeval compare examples/baseline.json examples/candidate.json --out demo-comparison
python -m edgeeval gate examples/baseline.json examples/candidate.json --out demo-gate --max-accuracy-drop-pp 0 --max-ttft-increase-ms 0 --max-rss-increase-mib 50
python -B -m unittest discover -s tests -v
```

`validate` 直接向 stdout 输出校验 JSON，不创建文件。`compare` 会在新目录中精确写入 `report.json` 与 `report.html`。可在浏览器直接打开 `demo-comparison/report.html`，其中不含脚本或外部资源。上述示例产生基线 1/4 对比候选 3/4 精确匹配，以及一组 100 → 80 ms 的 TTFT 配对。

目标目录必须不存在（空目录也拒绝），父目录必须已存在。重跑时换一个新目录。工具只读输入，不覆盖或删除已有文件；写入失败可能保留部分新产物，错误会说明，重试也须选择新目录。

针对 [v0.1.0-preview.2 源码预发布版](https://github.com/LeeJUNhao791/edgeeval-bench/releases/tag/v0.1.0-preview.2)，请同时下载对应的 `edgeeval-bench-source.zip`、`manifest.json` 和 `SHA256SUMS`。该 21 文件压缩包包含 `gate` 与手动公开下载验收工作流，ZIP 根目录为 `edgeeval-bench/`。请按 [源码预览说明](docs/source-preview.md) 中的匹配检查器、Windows/Linux 快速启动及私有数据准备流程检查后运行，并参阅 [CHANGELOG.md](CHANGELOG.md) 了解本预览版范围。运行时无需安装；构建源码包与打包测试另需 Git。本预览版以源码 ZIP 分发，不通过 PyPI 或 Python 包形式分发。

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

两份报告均会新增 `gate` 区块，仅包含总体状态及本次配置的规则（键名为 `accuracy_drop_pp`、`ttft_increase_ms`、`rss_increase_mib`）。每条规则记录 `limit`、舍入后的 `observed`（无配对时为 `null`）与 `status`；性能规则另包含 `paired_count` 与 `min_paired_cases`。原有对比与溯源字段保持不变。在两份报告全部写入成功后，`gate` 的 stdout 会附带 `gate_status` 与报告路径。这仅是对未验证静态保存数据的确定性规则校验，不构成统计学或真机性能声明。使用 `gate` 请选用 `v0.1.0-preview.2` 或当前源码检出；未改动的 18 文件 `v0.1.0-preview.1` 发布包早于该功能，需使用其对应标签的检查器。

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

## 范围与边界

本工具用于校验用户准备的固定 JSON、计算离线对比结果并按自选规则检查回归阈值。它不导入任意日志或 CSV、不采集指标、不执行模型、不控制设备、不使用 ADB/MCP/LLM、不检测 NPU 使用、不核验网络隔离、不认证真实性能或实验可比性、不进行统计显著性检验、也不自动选择回归阈值。来源 `error`/`oom` 状态由输入自报，不由 EdgeEval 检测。退出码 1/2 优先于门禁结果；报告写入失败时不会输出门禁成功 stdout。

本轮没有真机、模型执行或性能采集验证。CI 在 Windows 与 Linux 的 Python 3.11 环境下检查标准库行为；本地测试与浏览器检查证据独立于真机证据单独记录。

## 参与贡献与许可证

请参阅 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [CHANGELOG.md](CHANGELOG.md)。本项目基于 [MIT License](LICENSE) 开源。
