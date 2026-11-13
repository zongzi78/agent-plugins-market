# 文件名编码模型（encoding-model）

本文说明 `arc` 判定文件名编码的规则与依据。设计决策的完整推导见 `archive-name-safe-skill/doc/设计文档/` 下的决策文档与实施步骤文档。

## 1. 候选集只有 `utf-8` 与 `gbk`

分类器对每一段名字字节只尝试这两个严格解码器，**不可扩展**：

- `gb18030` 几乎接受任何字节串（`'中文'.encode('utf-8').decode('gb18030')` 成功但错误），放进候选集会让判别力归零、UNKNOWN 永远为空。
- 目标是中文 Windows / 中文 Linux 场景，UTF-8 / GBK 已覆盖全部实际情形。

`--name-encoding`（目标编码）同样只接受 `utf-8` / `gbk`；`ascii` 无意义（ASCII 字节不可能被判为 DUAL）。

## 2. 分类器 `classify(raw)`

```
1. raw.isascii()                       -> ASCII   （短路，不进入 DUAL 判定）
2. u8 = try_decode(raw,'utf-8'); gb = try_decode(raw,'gbk')
   两者都成功且 u8 == gb              -> UTF8    （解出相同结果，无歧义）
   两者都成功且 u8 != gb              -> DUAL    （有歧义，不给结果）
   仅 u8 成功                          -> UTF8
   仅 gb 成功                          -> GBK
   都失败                              -> UNKNOWN
```

- ASCII 必须短路：否则成千上万的普通文件名会全部落入 DUAL，报告刷屏。
- 「两编码解出相同结果」在真实字节中极难构造（测试用 mock 覆盖该分支），但仍保留为 UTF8 而非 DUAL。

## 3. DUAL 的实测比例

| 场景 | DUAL 比例 |
|---|---|
| UTF-8 中文名（3 字以上） | **> 50%** |
| GBK 中文名 | **~1.4%** |

所以任何「DUAL 即报错」或「DUAL 默认按某种编码处理」的设计都不可用：

- 默认按 UTF-8：会静默固化 GBK 来源的错误（GBK 的「说/目/系/统」等字节恰是合法 UTF-8）。
- 默认按 GBK：会静默固化 UTF-8 来源的错误。
- 中止：超过一半中文名会触发。

`arc` 的做法是 **原样落盘 + 报告 + 退出码 2**，由用户用 `--from-encoding` 显式消解。

## 4. 整路径分类

归档条目的**整条名字字节**作为一个整体分类：

- 一个 DUAL 的上级目录名不会让其下所有文件都被判为 DUAL；
- `rename` 本来就只操作每个目录项的名字（basename）；
- **写盘判定、统计与展示都以整条成员路径为单位**：每个成员归入唯一一类（优先级 UNKNOWN > DUAL > GBK > UTF-8 > ASCII），五类之和等于成员数（`distributionUnit: "member"`）。`. / ./` 根成员按整条路径分类（ASCII）并计入成员数；
- 名字规范化（`a/../b` 折叠）后逃逸目标目录的路径视为越界（拒绝），避免转码把成员名字推到目标目录之外。

`inspect` 的 DUAL/UNKNOWN 明细按**成员**输出（一成员一块，含整条路径的 `rawHex` 与双视图）。

## 5. 名字来源与 PAX

| 来源 | 说明 | 何时采用 |
|---|---|---|
| name[] 原始字节 | tar 头部 100 字节 name 字段（GNU `L` 头时为长名） | 普通成员的主路径，一律先走分类器 |
| PAX `path` | 成员级扩展头的 `path` 记录（规范要求 UTF-8） | **仅当 name[] 不可辨识时**采用（D-14）：name[] 为 UNKNOWN，或含**任意** `?` 替换符——后者是 Python `tarfile` 写 PAX 时对非 UTF-8 名字的占位；真实含 `?` 的文件名在 PAX 值里同样存在，优先使用 PAX 不损失信息。其余情况 PAX 只是声明，不被无条件信任（决策 §4.2） |

理由：

1. PAX 不记录原始编码，只把打包端看到的名字转成 UTF-8 存下；Linux 打包端若「名字字节编码 ≠ locale」，PAX 里会固化错误。
2. Python `tarfile` 在 PAX 成员上会把 `m.name` 替换成 PAX 值，name[] 原始字节只能靠 `arc` 自己的 512 字节头扫描还原（`inspect` 的 `rawHex` 即来自这里）。
3. `hdrcharset=BINARY` 时 PAX 值本身就是原始字节；`arc` 会把 surrogate 字符（`\udc80`-`\udcff`）还原为字节后重新分类。

## 6. `--from-encoding` 的语义（仅 DUAL 兜底）

- **只影响整条判为 DUAL 的名字**：UTF-8/GBK 唯一解是确定性信息，不会被用户的假设覆盖；UNKNOWN 也不受影响。
- 对 UNKNOWN 无效（值域只有 utf-8/gbk，而 UNKNOWN 就是这两个都解不出）。
- 无该参数时 DUAL 名字整条原样落盘。

## 7. bytes 路径：写盘能力的基石

| | Linux / POSIX | Windows |
|---|---|---|
| 文件名存储 | 字节 | UTF-16 码元 |
| `os.*` 接受 bytes 路径 | 是 | 否 |
| 创建非 UTF-8 字节名 | 能 | 不能 |

POSIX 上 `os.open` / `os.rename` / `os.scandir` / `os.symlink` 用 bytes 路径会**完全绕过** `sys.getfilesystemencoding()`（通常是 UTF-8），这正是 `arc extract/rename/pack` 能写出任意字节名的基础。Windows 上无此能力，因此写盘类子命令在 Windows 上一律拒绝。

注意：WSL 中访问 Windows 盘（`/mnt/c`、`/mnt/d`，DrvFs）时，非 UTF-8 字节名**不能**被保留（读取得到替换字节），权限也会被改写。请在 Linux 原生文件系统上工作。

## 8. 目标编码失败时的回退

整条名字能分类（UTF-8/GBK，或 DUAL 已由 `--from-encoding` 消解）但无法编码到目标编码时（例如 emoji 转 GBK），**整条回退为原始字节**并计入回退项（exit 2）。这保证「解压永远能完成」，且不损伤信息。

### 8.1 encode-failed 不是 UNKNOWN

| | UNKNOWN | encode-failed |
|---|---|---|
| 触发点 | 分类器：`utf-8` 与 `gbk` 都解不出 | 转码：解码成功，但 `text.encode(目标编码)` 抛 `UnicodeEncodeError` |
| `inspect` 能看到吗 | 能（`issues[]`） | **不能**（inspect 不指定目标编码，不转码） |
| 依赖 `--name-encoding` | 否 | 是（换成 utf-8 就可能成功） |
| 能否被 `--from-encoding` 救 | 不能 | 不能（只作用于 DUAL） |
| 处理 | 原样字节 | 原样字节 |

典型成因：名字经历过多次错误转码，字节是合法 UTF-8，解出的字符（`▒`、`Ê`、`ў` 等）不在 GBK 字符集里。

### 8.2 转码后撞名（不属回退）

两个不同成员转成同一编码后得到相同字节（GBK 版「副本」与 UTF-8 版「副本」）。这不是回退，而是**冲突**：保留先出现的一个，后续跳过并报告（exit 1），不覆盖、不中止。

## 9. 展示渲染策略

名字的展示文本一律来自分类器的解码结果，而不是“按 UTF-8 解码再转义”：

- 整条路径分别按 UTF-8 / GBK 各解码一次（`errors='replace'`），非法字节显示为替换字符（U+FFFD）；
- 不出现逐字节转义（`\xNN`）、分段标签或「解不出」提示语；整条 UNKNOWN 且 PAX 兜底成功时，两种视图都采用 PAX 文本；
- PAX 兜底成功时，两种视图都采用 PAX 解出的文本（name[] 只是不可读的占位）；
- 输出统一 UTF-8（`reconfig_io`），与系统 locale 解耦。

## 10. 来源无关的判定（v1.4）

`extract`（来源=归档）、`rename` / `pack`（来源=目录）、`inspect`（两种来源）共用同一个转换器 `Converter` 与同一套分类：分类、转码、回退、展示都只依赖**名字的原始字节**，与名字来自 tar 成员还是目录项无关。

- `ArchiveSource`：成员名 = `name[]` 原始字节（整条 UNKNOWN 时才用 PAX `path` 兜底）；`DirSource`：目录项名 = `os.scandir` 返回的原始字节。
- 目录来源于数据上永远不含 `/`，因此「不安全路径」只有归档来源可能出现。
- `inspect` 的 DUAL/UNKNOWN 判定与 `extract`/`rename` 同源（同样的 `resolve_path` 调用、同样的 `--from-encoding` 语义），所以「inspect 报 N 个 DUAL/UNKNOWN」等价于「不给 `--from-encoding` 时的回退项数」。
