---
name: archive-name-safe
description: >-
  归档文件名编码安全工具（arc）：在「文件名字节编码不可判定、同一包内混合编码」的归档上安全体检、按目标编码解压、打包与批量改名。
  用于解压后中文文件名乱码、GBK 机器上打开 UTF-8 包名、需要把文件名字节转成 GBK/UTF-8、打包期间避免名字编码丢失、批量修正目录中乱码文件名等场景。
  触发词：归档、解压乱码、文件名乱码、tar、tgz、tar.gz、GBK 文件名、UTF-8 文件名、DUAL、批量改名、convmv、tarfile 编码、中文文件名。
---

# 归档文件名编码安全（archive-name-safe）

`tar` 把文件名当**原始字节**存储，不附带任何编码元数据；同一个包内可能同时混有 UTF-8、GBK 和无法判定的字节。`arc` 在不解压的前提下先体检名字分布，再按你指定的目标编码解压/改名，**默认 dry-run，所有有歧义的名字一律原样落盘、绝不猜测**。

## 何时使用

- 在 GBK 机器（`locale=zh_CN`）上解压别人打的 tgz，中文名乱码，且需要磁盘上的文件名**变成 GBK 字节**；
- 收到来源不明的归档，解压前想知道名字编码分布、有没有 `../` 等不安全路径；
- 想把一个目录里的文件名批量从 UTF-8 转成 GBK（或反向）；
- 打包时既要不改字节（零损失），又要能在跨代码页的机器上正确解出。

**不要使用**：归档内名字全部是正常 UTF-8 且在 UTF-8 系统上解压 —— 直接 `tar -xf` 即可。

## 子命令速查

| 命令 | 作用 | 写盘 |
|---|---|---|
| `arc inspect <路径> [--json]` | 只读体检：**自动识别归档 / 目录**；格式、压缩、名字分布（按成员，ASCII/UTF-8/GBK/DUAL/UNKNOWN）、DUAL/UNKNOWN 明细、不安全路径、建议命令（归档→`arc extract`，目录→`arc rename`） | 否 |
| `arc extract <archive> --dest <dir> --to-encoding <utf-8\|gbk> [--from-encoding <utf-8\|gbk>] [--apply]` | 按目标编码解压 | 仅 `--apply` |
| `arc pack <dir> <archive> [--pax on\|off] [--from-encoding <enc>] [--exclude <pat>]... [--exclude-vcs] [--apply]` | 打包成 gzip tar | 仅 `--apply` |
| `arc rename <dir> --to-encoding <utf-8\|gbk> [--from-encoding <enc>] [--apply]` | 目录内名字批量转码 | 仅 `--apply` |

- 编码取值只有 `utf-8` / `gbk`（不接受 `ascii`、`gb18030`）。
- `--json`：stdout 只输出一份 JSON（英文 camelCase key）；人眼信息走 stderr。错误 JSON 为 `{ok:false, error, exitCode, hint, status, code}`。
- `--verbose` / `-v`：**已废弃**，接受但忽略（默认即全部列出）。
- `--from-encoding`：**整条 DUAL 路径的源编码**。`extract` 与 `rename` 行为一致；整条路径判为 DUAL 时按它解码后转成目标编码（必然成功），未给出时整条原样落盘。UNKNOWN 路径不受它影响。
- 名字一律以「双视图」展示：每条名字给出 `原始字节`（整条路径 hex）与 `UTF-8：`、`GBK：` 两种**整条路径**的解读；非法字节显示为替换字符（U+FFFD），不做逐字节转义、不加提示语。

## 推荐工作流

1. `arc inspect 包.tgz` —— 看名字分布与建议命令（有无 DUAL/UNKNOWN/不安全路径）。
2. `arc extract 包.tgz --dest ./out --to-encoding gbk` —— dry-run，只看计划与回退项。
3. 确认后加 `--apply`。
4. 若报告「DUAL 原样落盘」且你确定源就是 UTF-8：加 `--from-encoding utf-8` 再跑一次到**空目录**。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 全部干净（或已按计划执行完，无回退/跳过项） |
| 1 | 错误或未完全成功：参数错、归档损坏/不存在、**不安全路径**、写盘失败、**中止**、**存在跳过项或失败项**、Windows 上的写盘类子命令 |
| 2 | 执行成功，但存在**回退项**（DUAL/UNKNOWN 原样落盘、encode 失败回退），成员全部处理完毕 |

> 修订（1.5.1）：**无需处理只计数、不列明细**——`rename` 的无需处理成员（编码已是目标编码，如纯 ASCII、所有父目录）只在汇总行呈现计数，不再逐条渲染成带空「原因」行的明细块；明细块仅限跳过项 / 回退项 / 失败项三类，无需处理的逐条列表仅在 `--json` 的 `unchanged[]` 中保留。版本号自本次起严格按「大修进二级位、小修进三级位」。
>
> 修订（1.5.0）：**同一转码策略、统一报表契约**——`Converter.convert_strategy` 成为唯一转码分支（extract / rename 共用），`normalize_rel` 折叠与「目标坍缩为空」判定只在 `convert` 一处；`Operation` 的报表钩子收敛为 `header/summary/footer` 三个 `(标题, 行)` 元组外加 `detail_report`，`inspect` 不再是独立流程而是 `Flow.run(apply=False)` 的只读运行；`Source.load` 提供两遍加载的模板方法，`source.summary()` 一次运行只算一次。`extract --json` 新增 `warnings[]`；新增错误码 `empty-target`（路径规范化后为空，不再并入 `unsafe-path`）。

> 修订（1.4.0）：**同一流程，不同来源**——`extract` / `rename` / `pack` / `inspect`（归档 / 目录两种来源）共用同一个流程（加载 → 判定 → 报表 → 执行 → 报表）、同一套报表与统计口径，来源差异只由适配器表达。统一两阶段进度：`加载中 N/T`（始终两遍：先计数得分母，再正式遍历）→ `处理中 N/M`（仅执行期），任何规模在 TTY 下都显示，`--json` 与非 TTY 不显示。四类事件互斥归类：处理 / **无需处理**（rename 中编码已是目标编码）/ **跳过项**（冲突、目标已存在、特殊文件、链接目标问题）/ **回退项**（DUAL 未给 `--from-encoding`、UNKNOWN、encode-failed、符号链接目标——整条原样保留**且照常写盘**）/ 失败项。`rename` 输出重写为与 `extract` 逐字一致的格式，删除紧凑式 `hex -> 文本` 行。

> 修订（1.3.0）：**整路径判定**——编码判定、转码、回退、展示一律以整条成员路径为单位，不再按 `/` 拆分逐段判定（“压缩包里存什么就处理什么”）。一个成员名要么整条转码、要么整条原样，最多一条回退项。展示统一为「原始字节 + UTF-8 解读 + GBK 解读」，取消逐字节转义、分段标签与「目标名」行；`inspect` / `extract` 扫描阶段显示进度，`extract --apply` 进度跨五轮累计；`rename` 的 `--from-encoding` 正式生效。

> 修订（1.2.0）：名字分布改为按成员统计；`inspect` 的 DUAL/UNKNOWN/不安全路径改为双视图块（一成员一块，全部列出）；`extract --apply` 过程只显示进度，逐条结果集中到结束后的清单；`rename` 改为紧凑式（原始字节 hex -> 新名文本）；`pack` 与其它子命令统一风格；JSON 名字字段改为 `rawHex`/`utf8`/`gbk`，建议命令改为 `suggestedCommands` 数组；`--verbose` 废弃。

> 修订（1.1.0）：**跳过项**（目标已存在、转码后撞名、冲突/环、特殊文件）归入 exit 1——「有成员没有按计划完成」不算成功。中止（归档损坏、IO 错误、路径逃逸）同样 exit 1。区分是否中止请看 JSON 的 `aborted` 字段与 `[ABORT]` 报告块。

## 关键概念

- **DUAL 极常见**：UTF-8 中文名有超过一半的字节能同时按 GBK 解出另一个结果（例如 UTF-8「测试文件」按 GBK 读成「娴嬭瘯鏂囦欢」）。`arc` 遇到 DUAL **不猜**，原样落盘并报告；要消解请显式给 `--from-encoding`。
- **UNKNOWN**：既非合法 UTF-8 也非合法 GBK（通常是多次错误转码的产物），永远原样落盘，任何参数都救不回来。
- **整路径判定（写盘与展示同源）**：一条成员名的全部字节作为一个整体判定编码——仅能被 UTF-8 解出 → 整条按 UTF-8 转码；仅能被 GBK 解出 → 整条按 GBK 转码；两种都成立且结果不同 → DUAL（无 `--from-encoding` 时整条原样）；都解不出 → UNKNOWN。
- **按成员统计（展示）**：`inspect` 的名字分布按**成员**归类，每个成员归入唯一一类（优先级 UNKNOWN > DUAL > GBK > UTF-8 > ASCII），五类之和等于成员数。
- **转码后撞名**：包里可能同时有 GBK 字节的「副本」和 UTF-8 字节的「副本」，转成同一编码后字节相同。`extract` / `rename` 统一按「保留先出现的那个，后续跳过并报告」处理，**不会覆盖、也不会因此中止**。
- **PAX**：`inspect` 会报告原始格式；`extract` 主路径只看 name[] 字节，仅当**整条名字**为 UNKNOWN 时才用 PAX 的 `path` 兜底（`hdrcharset=BINARY` 也能正确还原）。

## 平台限制（重要）

| 子命令 | Linux / WSL | Windows |
|---|---|---|
| `inspect` | ✅ | ✅ |
| `extract` / `pack` / `rename` | ✅ | ❌ 直接报错退出（NTFS 存不了非 UTF-8 字节名） |

Windows 上请用 WSL 运行写盘类子命令。在 WSL 中，**目标目录与测试临时目录必须位于 Linux 原生文件系统**（如 `~`、`/tmp`）；`/mnt/d/...` 这类 DrvFs 路径会破坏非 UTF-8 文件名字节与权限。

## pack 产物说明（务必告知接收方）

```
⚠️ arc pack 默认不写 PAX（--pax off）。
   接收方需满足以下之一才能正确解出中文名：
     - 使用同一代码页（如 GBK 系统 ↔ Windows ACP=936）
     - 使用 arc extract（内置分类器）
   若需跨代码页分发，请使用 --pax on --from-encoding <utf-8|gbk>。
```

`--pax on` 时要求 `--from-encoding` 能给源目录里**所有**名字正确解码；只要有一个解不出就整体失败、不生成归档（不制造"半对半错"的包）。`--pax off` 时 `--from-encoding` 被静默忽略（脚本里统一传参不会失败）。

## 启动器

| 平台 | 命令 | 运行时探测顺序 |
|---|---|---|
| Linux / WSL / Git Bash | `scripts/arc`（纯 ASCII） | `python3` → `python` |
| Windows PowerShell | `scripts/arc.ps1`（纯 ASCII） | `uv` → `python3` → `python` |

先运行 `arc selfcheck`（或 `arc.ps1 selfcheck`）查看可用运行时；启动器找不到 Python 时输出英文 JSON 并退出 1。

## Gotchas

- 大包（GB 级）：`extract` 用流式复制，不整读进内存；`inspect` 会遍历头部统计大小，超大包请耐心等待。所有子命令在 stderr 为 TTY 时都显示 `加载中 N/T` / `处理中 N/M` 两阶段进度（v1.4 取消「成员数 > 1000 才显示」的限制）。
- 符号链接：相对目标随同名规则转码；绝对目标原样保留（指向包外）。`extract` 不允许写入目标目录之外：成员名自带 `..`、或目标路径的上级目录是符号链接时，都会直接报错。
- 以 `tar -czf .` 打包的归档带有 `./` 根成员，`arc` 会把它当作解压根的 no-op 跳过。
- 硬链接：延迟到最后按映射表恢复，目标先于/后于链接成员都正确。
- `extract` / `rename` 遇到「目标名已被占用」、「两个名字改成同一个名字」或「互相改名」的环时一律列入**跳过项并继续**（exit 1），不做临时名中转、不覆盖。
- **父目录剪枝（v1.6.0，仅 `extract`）**：两个成员转码后父目录同名时，保留先出现的整棵树；后出现的目录**连同其全部子项**一并跳过——这些子项既不写盘、也不逐条列入报表，只在跳过目录的明细里以「子树：N 项随此目录一并跳过」汇总。`rename` **不做**递归跳过：它只修正磁盘上已有名字，目录撞名时子项仍可在原目录内各自改名。
- 路径规范化后为空的成员（如 `a/..`）判为失败项 `empty-target`（exit 1），不再并入 `unsafe-path` 的整包拒绝。
- `extract` 的**中止**只发生在环境级故障：成员内容流损坏、IO 错误/权限/磁盘满、目标路径的上级目录是符号链接。此时报告会输出 `[ABORT]` 块（中断位置 / 已处理 / 未处理 / 原因），JSON 中 `failed` 非空、退出码 1。
- `--apply` 的完成报告会逐条列出失败项、跳过项、回退项，并带**原始字节 hex**，便于定位。
- `pack --exclude` 用 `fnmatch` 语义：`*` **跨** `/`（`*.log` 能排除所有子目录里的 `.log`）；命中目录直接跳过整棵子树。`--exclude-vcs` 等于排除 `.git .svn .hg .bzr`。
- 输出编码：`arc.py` 启动时把 stdout/stderr 设为 UTF-8 + `backslashreplace`，在 GBK 终端打印特殊字符名也不会崩溃。

## 反模式（不要做）

- 直接 `tar -xzf` 后在乱码目录上「顺手猜一猜」——先 `arc inspect`。
- 对着 DUAL 项反复试两种终端编码后手工挑一套，却不记录来源——用 `--from-encoding` 明确写下来。
- 在 Windows 上用 `arc extract`「能落几个算几个」——不支持，请用 WSL。
- 在 `/mnt/...` 下做字节名相关的验证——要用 Linux 原生路径。

## 参考

- `references/encoding-model.md`：候选集、DUAL/UNKNOWN、整路径判定、PAX 策略、渲染策略、bytes 路径基石。
- `references/error-messages.md`：错误码、五要素报错模板、JSON 契约。
