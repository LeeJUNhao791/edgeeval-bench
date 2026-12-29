# Source preview / 源码预览包

This preview distributes source as a ZIP, not a Python package to install. Runtime needs Python 3.11+ only: no pip, network, devices or model downloads. Building the ZIP additionally needs Git; the test suite uses Git for isolated packaging fixtures.

本预发布版本以源码 ZIP 分发，不是需要安装的 Python 包。解压运行仅需 Python 3.11+，无需安装 Python 包、联网或连接设备。构建源码包及运行打包测试另需 Git。

## Download and verify / 下载与检查

Open the [v0.6.0 release page](https://github.com/LeeJUNhao791/edgeeval-bench/releases/tag/v0.6.0) and save these three matching assets together in a new directory, such as `../downloaded-release`, outside the source checkout:

- `edgeeval-bench-source.zip`
- `manifest.json`
- `SHA256SUMS`

v0.6.0 has **60 public files**, including offline `loop-drift`, `think-budget`, `tool-drift`, sustained `device-probe`, Device Reality Cards and `gate`. Use its reviewed `v0.6.0` checker for these assets. From a Git checkout, select that tag in a separate directory; this does not change the current source:

```sh
git fetch origin tag v0.6.0
git worktree add --detach ../edgeeval-release-checker v0.6.0
```

On Windows PowerShell (`python` may be replaced by `py -3.11`):

```powershell
python ../edgeeval-release-checker/scripts/check_source_bundle.py --bundle-dir ../downloaded-release --output-dir ../source-unpacked
```

On Linux, use:

```sh
python3 ../edgeeval-release-checker/scripts/check_source_bundle.py --bundle-dir ../downloaded-release --output-dir ../source-unpacked
```

The output directory must not exist and its parent must already exist. The checker needs Python only, not Git. It checks both asset hashes, the manifest, the fixed public file list and ZIP contents, then creates `../source-unpacked/edgeeval-bench/`. The release's automatically generated GitHub source archives are not this three-asset bundle. See [CHANGELOG.md](../CHANGELOG.md) for the release scope.

在发布页同时下载上述三个对应产物，放在源码工作区外的同一个新目录中；使用 v0.6.0 标签中的 60 文件检查器核对后再解压运行。检查器只需 Python，选择标签、构建和完整打包测试才另需 Git。校验摘要只能识别字节，不能认证发布者身份或测量真实性。

The unchanged [v0.1.0-preview.1 release](https://github.com/LeeJUNhao791/edgeeval-bench/releases/tag/v0.1.0-preview.1) has **18 files** and no `gate`. For that older download, fetch its tag and use `git worktree add --detach ../edgeeval-preview1-checker v0.1.0-preview.1`, then run `../edgeeval-preview1-checker/scripts/check_source_bundle.py` with fresh bundle/output directories as above. The current checker deliberately rejects that old bundle; the old checker rejects the current 60-file bundle. Do not mix assets or checkers between releases.

旧 preview.1 的 18 文件发布包保持不变，须使用其自己标签中的检查器；不能与当前 60 文件包或检查器混用。

The unchanged preview.2 release has **21 files** and supports `gate`. Fetch `v0.1.0-preview.2` and select its tagged checker in a separate worktree in the same way. Never mix its checker or assets with preview.3. The preview.3 26-file allowlist substitutes `.github/workflows/release-download-preview3.yml` for the preview.2 workflow path; the old workflow remains unchanged in the repository and old tagged bundle.

preview.2 的 21 文件包与旧工作流保持不变，仍须使用其标签中的检查器；preview.3 的 26 文件清单改为包含自己的下载验收工作流。

## Use an unpacked ZIP / 解压后运行

Enter the verified `../source-unpacked/edgeeval-bench` root. Windows PowerShell:

```powershell
cd ../source-unpacked/edgeeval-bench
```

Then run:

```powershell
python -m edgeeval validate examples/baseline.json
python -m edgeeval compare examples/baseline.json examples/candidate.json --out demo-comparison
python -m edgeeval gate examples/baseline.json examples/candidate.json --out demo-gate --max-accuracy-drop-pp 0 --max-ttft-increase-ms 0 --max-rss-increase-mib 50
python -m unittest discover -s tests -v
```

Linux, from the same unpacked root:

```sh
python3 -m edgeeval validate examples/baseline.json
python3 -m edgeeval compare examples/baseline.json examples/candidate.json --out demo-comparison
python3 -m edgeeval gate examples/baseline.json examples/candidate.json --out demo-gate --max-accuracy-drop-pp 0 --max-ttft-increase-ms 0 --max-rss-increase-mib 50
python3 -m unittest discover -s tests -v
```

Open `demo-comparison/report.html` locally. The four synthetic cases show baseline 1/4 vs candidate 3/4 exact matches and one TTFT pair, 100 → 80 ms. These are illustrative, unverified numbers; no device or model was run. Existing output, including an empty directory, is refused. Use a new name for every comparison.

本地打开 `demo-comparison/report.html`。四个合成用例仅用于演示：精确匹配从 1/4 变为 3/4，TTFT 仅一对可比较数据，从 100 变为 80 ms。这些数字均未验证，不代表真机性能。输出目录必须不存在，重跑请换新名字。

## Build and check an exact commit / 按精确提交构建与检查

The current checkout builds a **60-file v0.6.0 source bundle**, including offline `loop-drift`, `think-budget`, `tool-drift`, the sustained probe/card and all regressions. Use the builder and checker from the same reviewed commit. This checker intentionally rejects older 52/44/33/32/26/21/18-file bundles; use each release's tagged checker. No published asset or tagged contract is changed.

当前源码构建的是 **v0.6.0 的 60 文件源码包**，包含离线 `loop-drift`、`think-budget`、`tool-drift`、持续探针/结果卡及其回归测试。构建器与检查器须来自同一个已审查提交；旧 52/44/33/32/26/21/18 文件包保持原样，仍须使用各自发布标签中的检查器。

Run from a Git checkout. Replace the SHA below with the exact reviewed **40-character lowercase commit SHA**. A branch, tag, short SHA or dirty working-tree snapshot is not accepted as a source selection.

```sh
python scripts/build_source.py --ref 0123456789abcdef0123456789abcdef01234567 --output-dir ../source-preview
python scripts/check_source_bundle.py --bundle-dir ../source-preview --output-dir ../source-unpacked
```

在 Git 工作区根目录运行，先将示例 SHA 换成实际审查过的完整提交 SHA。两个输出目标都必须是新目录，父目录须已存在。构建目录必须位于源码工作区之外；检查器的输出不能与包目录重叠。失败后可能留下部分新产物，不会删除或覆盖旧文件，重试须换新目录。

The current builder reads an explicit **60-file** public allowlist from immutable Git blobs. Its matching checker expects that same list. This does not rebuild, modify or replace earlier releases. Extra tracked files, untracked files, working-tree edits, `.git`, local reports and history are excluded. Missing allowlisted paths, symlinks and submodules are rejected. Git LF source bytes are intentional even on Windows with CRLF checkout conversion. ZIP entries have the root `edgeeval-bench/`, sorted names, a fixed 1980 timestamp, regular-file mode 0644 and no compression. Executable Git files are also shipped as 0644; invoke scripts with Python.

当前构建器只读取指定提交中明确列出的 60 个公开文件，不读取工作区文件内容；不会自动收录新增文件、私有历史数据或报告。此前发布的 52、44、33、21 和 18 文件包均不变。缺失文件、软链接和子模块会被拒绝。Windows 上也保留 Git blob 中的 LF 原始字节，以保证跨平台一致。

The new bundle directory contains exactly:

- `edgeeval-bench-source.zip`: tracked public source, tests, license, changelog, design and synthetic examples.
- `manifest.json`: commit/tree IDs, relative source paths, Git blob IDs, byte lengths, per-file SHA-256 and ZIP SHA-256.
- `SHA256SUMS`: SHA-256 of the ZIP and manifest.

The checker independently verifies both checksums, the fixed public file list, ZIP metadata and per-file content before creating its extraction directory. Current CI runs validation, comparison, a direct gate command, overwrite refusal and all tests **from the checkout and extracted source** on Windows and Linux. Gate tests assert pass/regression/insufficient-data outcomes and error precedence; expected exits 3/4 are checked, not ignored. Checksums identify bytes; they do not authenticate a publisher, verify measurements or establish a security guarantee for third-party downloads.

From the verified extracted root, this synthetic example passes with RSS exactly at the supplied 50 MiB limit:

```sh
python -m edgeeval gate examples/baseline.json examples/candidate.json --out demo-gate --max-accuracy-drop-pp 0 --max-ttft-increase-ms 0 --max-rss-increase-mib 50
```

Use `python3` on Linux if needed. This command is absent from preview.1. For threshold units, minimum pairs and exits 0/3/4, see [the gate contract](../README.md#opt-in-regression-gate).

检查器先验证摘要、固定文件清单及内容，再解压；CI 随后在解压目录运行真实命令与测试。摘要只能核对字节，不证明发布者身份或设备测量结果。包清单不包含本机绝对路径；运行比较生成的报告仍按现有约定记录输入绝对路径，因此本地报告应另行审阅后再分享。

## Historical preview.3 download acceptance / 历史 preview.3 下载验收

For the unchanged preview.3 release, use its tagged commit and run the manual **Preview.3 public download acceptance** (`release-download-preview3.yml`) workflow from `main`. Supply `reviewed_ref` as the exact reviewed 40-character commit SHA and `archive_sha256` from its independently checked local ZIP build, rather than copying a hash from the downloaded manifest. The workflow checks out that exact commit for its checker, downloads only the three fixed preview.3 public HTTPS URLs without an authentication header, checks the trusted ZIP hash and manifest commit/tree, and runs the matching 26-file checker before extraction.

On both Windows and Linux it then runs all **54 tests from the downloaded source**, validates and compares the synthetic examples, checks gate exits **0 / 3 / 4** and exact rule details (limits 0 pp / 0 ms / 50 MiB; RSS 49 MiB regression; TTFT minimum two pairs insufficient), and asserts overwrite refusals exit **2** with unchanged reports and inputs. JSON/HTML must retain synthetic/unverified provenance. Each workflow run is acceptance evidence for the bytes actually downloaded in that run; checkout CI or a local bundle check alone does not establish public-download success.

发布后再手动运行此工作流；输入独立复核过的完整提交 SHA 和本地 ZIP 摘要。两平台验收实际下载内容；工作流尚未执行时，不能把配置本身称为已完成下载验证。它仍只验证合成示例和离线规则，不代表真机或模型性能。

## Prepare private input / 私有数据导入

Start with copies of the public synthetic JSON examples **outside this source checkout**. Use anonymous synthetic cases first. Keep `schema_version: 1`; supply compatible suite ID/revision/protocol, case IDs and expected values as described in [the v1 contract](design/acceptance.json). Use distinct run IDs. For privately prepared data set `source.kind` to `imported` and accurately describe its source; all claims remain unverified. The tool accepts only the existing fixed JSON schema, not arbitrary historical logs or CSV.

先在源码目录外复制公开合成示例，用匿名合成用例核对格式；保持 v1 结构、相同用例集合及预期值，再分别准备不同 run_id 的基线与候选文件。私有数据使用 `source.kind: imported` 并如实说明来源。历史试验原文、原始文件及派生用例都应保留在私人目录，不加入公开示例、Git、源码包或公开报告。请勿在待分享字段中填写姓名、客户信息或本机私有路径。

Validation and comparison read the supplied files; they do not collect metrics, execute a model, parse another format, verify NPU use or prove real performance. Keep private input and generated reports local unless independently cleared for sharing.
