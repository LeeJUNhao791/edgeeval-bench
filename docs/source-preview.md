# Local source preview / 本地源码预览包

This is a source ZIP for local review, not a published release or a Python package to install. Runtime needs Python 3.11+ only: no pip, network, devices or model downloads. Building the ZIP additionally needs Git; the test suite uses Git for isolated packaging fixtures.

这是供本地审阅的源码 ZIP，不是已发布版本。解压运行仅需 Python 3.11+，无需安装 Python 包、联网或连接设备。构建源码包及运行打包测试另需 Git。

## Use an unpacked ZIP / 解压后运行

Unpack `edgeeval-bench-source.zip` and enter `edgeeval-bench`. Windows PowerShell (`python` may be replaced by `py -3.11`):

```powershell
python -m edgeeval validate examples/baseline.json
python -m edgeeval compare examples/baseline.json examples/candidate.json --out demo-comparison
python -m unittest discover -s tests -v
```

Linux, from the same unpacked root:

```sh
python3 -m edgeeval validate examples/baseline.json
python3 -m edgeeval compare examples/baseline.json examples/candidate.json --out demo-comparison
python3 -m unittest discover -s tests -v
```

Open `demo-comparison/report.html` locally. The four synthetic cases show baseline 1/4 vs candidate 3/4 exact matches and one TTFT pair, 100 → 80 ms. These are illustrative, unverified numbers; no device or model was run. Existing output, including an empty directory, is refused. Use a new name for every comparison.

本地打开 `demo-comparison/report.html`。四个合成用例仅用于演示：精确匹配从 1/4 变为 3/4，TTFT 仅一对可比较数据，从 100 变为 80 ms。这些数字均未验证，不代表真机性能。输出目录必须不存在，重跑请换新名字。

## Build and check / 构建与检查

Run from a Git checkout. Replace the SHA below with the exact reviewed **40-character lowercase commit SHA**. A branch, tag, short SHA or dirty working-tree snapshot is not accepted as a source selection.

```sh
python scripts/build_source.py --ref 0123456789abcdef0123456789abcdef01234567 --output-dir ../source-preview
python scripts/check_source_bundle.py --bundle-dir ../source-preview --output-dir ../source-unpacked
```

在 Git 工作区根目录运行，先将示例 SHA 换成实际审查过的完整提交 SHA。两个输出目标都必须是新目录，父目录须已存在。构建目录必须位于源码工作区之外；检查器的输出不能与包目录重叠。失败后可能留下部分新产物，不会删除或覆盖旧文件，重试须换新目录。

The builder reads an explicit 17-file public allowlist from immutable Git blobs. Extra tracked files, untracked files, working-tree edits, `.git`, local reports and history are excluded. Missing allowlisted paths, symlinks and submodules are rejected. Git LF source bytes are intentional even on Windows with CRLF checkout conversion. ZIP entries have the root `edgeeval-bench/`, sorted names, a fixed 1980 timestamp, regular-file mode 0644 and no compression. Executable Git files are also shipped as 0644; invoke scripts with Python.

构建器只读取指定提交中明确列出的 17 个公开文件，不读取工作区文件内容；不会自动收录新增文件、私有历史数据或报告。缺失文件、软链接和子模块会被拒绝。Windows 上也保留 Git blob 中的 LF 原始字节，以保证跨平台一致。

The new bundle directory contains exactly:

- `edgeeval-bench-source.zip`: tracked public source, tests, license, design and synthetic examples.
- `manifest.json`: commit/tree IDs, relative source paths, Git blob IDs, byte lengths, per-file SHA-256 and ZIP SHA-256.
- `SHA256SUMS`: SHA-256 of the ZIP and manifest.

The checker independently verifies both checksums, the fixed public file list, ZIP metadata and per-file content before creating its extraction directory. CI then runs validation, comparison, overwrite refusal and all tests **from the extracted source** on Windows and Linux. Checksums identify bytes; they do not authenticate a publisher, verify measurements or establish a security guarantee for third-party downloads.

检查器先验证摘要、固定文件清单及内容，再解压；CI 随后在解压目录运行真实命令与测试。摘要只能核对字节，不证明发布者身份或设备测量结果。包清单不包含本机绝对路径；运行比较生成的报告仍按现有约定记录输入绝对路径，因此本地报告应另行审阅后再分享。

## Prepare private input / 私有数据导入

Start with copies of the public synthetic JSON examples **outside this source checkout**. Use anonymous synthetic cases first. Keep `schema_version: 1`; supply compatible suite ID/revision/protocol, case IDs and expected values as described in [the v1 contract](design/acceptance.json). Use distinct run IDs. For privately prepared data set `source.kind` to `imported` and accurately describe its source; all claims remain unverified. The tool accepts only the existing fixed JSON schema, not arbitrary historical logs or CSV.

先在源码目录外复制公开合成示例，用匿名合成用例核对格式；保持 v1 结构、相同用例集合及预期值，再分别准备不同 run_id 的基线与候选文件。私有数据使用 `source.kind: imported` 并如实说明来源。历史试验原文、原始文件及派生用例都应保留在私人目录，不加入公开示例、Git、源码包或公开报告。请勿在待分享字段中填写姓名、客户信息或本机私有路径。

Validation and comparison read the supplied files; they do not collect metrics, execute a model, parse another format, verify NPU use or prove real performance. Keep private input and generated reports local unless independently cleared for sharing.
