# 错误码与报错契约（error-messages）

## 1. 报错五要素

每条错误都必须回答：

| 要素 | 文本模式 | JSON 模式 |
|---|---|---|
| 发生了什么 | `[ERROR] ...` 第一行 | `error` |
| 在哪里（路径 / 成员 + 原始字节） | 错误正文中的路径 / `rawHex` | `error` 文本内 / 清单字段 |
| 为什么 | 错误码与正文 | `code` |
| 怎么办 | `建议：...` | `hint` |
| 是否已写盘 | `状态：...` | `status` |

`status` 取值：`not-written`（未写盘）/ `partial`（部分已写盘，需人工检查）/ `none`（不涉及写盘，如参数错误）。

## 2. 错误码

| code | exit | 触发场景 | 建议 |
|---|---|---|---|
| `archive-not-found` | 1 | 归档路径不存在 | 检查路径，或使用绝对路径 |
| `archive-invalid` | 1 | 非 tar、截断、校验和错误、压缩流损坏、成员无中间目录但读不出内容 | 确认文件完整；只支持 tar / tar.gz / tar.bz2 / tar.xz |
| `platform-unsupported` | 1 | Windows 上运行 `extract` / `pack` / `rename` | 改用 WSL；或先用 `arc inspect`；名字都正常时用系统 `tar -xf` |
| `unsafe-path` | 1 | 归档含父目录引用 / 绝对路径 / 规范化后越出目标目录（`extract` 整包拒绝，未写任何文件） | 归档可能不可信；先用 `arc inspect` 查看 |
| `duplicate-target` | 1 | **仅 `extract`**：两个归档成员转码后目标字节相同（如 GBK 版与 UTF-8 版「副本」） | 保留先出现的一个，其余跳过；需要另一个时先解到别的目录再改名 |
| `target-exists` | 1 | **`extract`** 目标位置已存在同名项；**`rename`** 目标名在磁盘上已被另一条目实占（原地点位冲突） | `extract`：换一个空的 `--dest`，或先处理该文件；`rename`：先处理占位的那一份（如改名或移走），再重跑 |
| `not-a-directory` | 1 | 成员是目录，但目标位置已被非目录占用 | 换一个空的 `--dest` |
| `link-target-skipped` | 1 | 硬链接目标成员因冲突被跳过 | 先解出目标成员，再单独处理该硬链接 |
| `encode-invalid` | 1 | 编码名非法（只接受 `utf-8` / `gbk`）；`pack --pax on` 有名字无法按 `--from-encoding` 解码（不生成归档） | 检查编码名 / 源编码；或改用 `--pax off` |
| `from-encoding-required` | 1 | `pack --pax on` 未给 `--from-encoding` | 指明源名字节编码 |
| `link-target-missing` | 1 | 硬链接目标不在归档中 | 归档可能不完整 |
| `dir-not-found` | 1 | `pack` / `rename` 的目录参数不存在 | 检查路径 |
| `path-not-found` | 1 | `inspect` 的路径既不是归档文件也不是目录 | 请确认路径是归档文件或目录 |
| `empty-target` | 1 | 成员名规范化后为空（指代归档根本身），无法写入 | 该条目在归档中无实际意义；可忽略，或用 `arc inspect` 确认 |
| `dest-unwritable` | 1 | 无法创建 `--dest` | 检查路径与权限 |
| `io-error` | 1 | 列目录 / 读写文件失败（原因文本为「异常类型 + errno + 系统消息」，v1.7.0 起不再重复路径、不再出现反斜杠转义字节） | 检查权限 |
| `interrupted` | 130 | Ctrl+C | 未完成的写盘内容请人工检查（`status=partial`） |

## 3. 回退项（exit 2）

| 情形 | 输出位置 |
|---|---|
| DUAL / UNKNOWN 名字整条原样落盘 | `inspect` 的 `issues`；`extract` 的 `fallback[]` |
| DUAL 未指定 `--from-encoding` | `fallback[]`（`code: dual-unresolved`） |
| UNKNOWN 名字 | `fallback[]`（`code: unknown`） |
| 目标编码失败的名字整条回退为原始字节 | `fallback[]`（`code: encode-failed`） |
| 符号链接目标无法转码 | `fallback[]`（`code: symlink-target`） |
| 符号链接相对目标转码失败 | `fallback[]`（`kind: symlink-target`） |

## 3b. 跳过项与失败项（exit 1，不中止）

| 情形 | 输出位置 |
|---|---|
| `extract` 撞名 / 目标已存在 / 目录位置被占 / 硬链接目标缺失或被跳过 | `skipped[]`（`duplicate-target` / `target-exists` / `not-a-directory` / `link-target-*`） |
| `extract` 跳过特殊文件（FIFO 等） | `skipped[]`（`special-file`） |
| `rename` 的冲突 / 环 | `skipped[]`（`target-exists` / `cycle`；v1.8.0 起 rename 不再产出 `duplicate-target`） |
| 目录 / 文件属性设置失败 | `warnings[]` |

跳过项与失败项的名字一律使用名字对象 `{rawHex, utf8, gbk}`（`rawHex` 为整条路径字节）；撞名项另带 `conflictsWith`（同为名字对象）。

**v1.4 事件归类（四类互斥 + 失败项，`EVENT_TEXT` 为唯一文案来源）**：

| 类别 | 块标题 | 事件码 |
|---|---|---|
| 跳过项 | `跳过项（N 个）` | `duplicate-target` / `target-exists` / `cycle` / `special-file` / `link-target-missing` / `link-target-skipped` / `not-a-directory` |
| 回退项 | `回退项（N 个）` | `dual-unresolved` / `unknown` / `encode-failed` / `symlink-target` |
| 无需处理 | 仅汇总行 `无需处理    N`（v1.5.1 起不输出明细块） | 无码（rename 中编码已是目标编码） |
| 失败项 | `失败项（N 个）` | `unsafe-path` / `collect-file-failed` / `io-error` / `empty-target` |

回退项与跳过项的区别：回退项**整条原样保留且照常写盘 / 改名**，只是名字没有转码；跳过项**不执行任何动作**。

## 3c. 中止（exit 1）

仅用于环境级故障：成员内容流损坏、IO 错误 / 权限 / 磁盘满、目标路径上级目录是符号链接。

文本模式输出 `[ABORT]` 块：中断位置、已处理数、未处理数、原因、状态；JSON 中 `failed[]` 非空且退出码 1（v1.4 不再输出 `aborted/processed/remaining` 字段，改由 `failed` / `counts` 表达）。

## 4. JSON 契约

```json
{"ok": false, "error": "归档不存在: x.tgz", "exitCode": 1,
 "hint": "检查路径是否正确，或使用绝对路径", "status": "none", "code": "archive-not-found"}
```

- 决策文档 §7.1 规定的键 `ok/error/exitCode/hint` 始终保持；`status`、`code` 为向后兼容的扩展键。
- 成功时 `ok: true`，各子命令输出各自的清单字段（key 为英文 camelCase）。v1.4 起统一为 `fallback[]`、`skipped[]`、`unchanged[]`、`failed[]`（元素结构一致：名字对象 + `code` + `reason`，冲突项另带 `conflictsWith`）；`counts` 汇总计数；`extract` 另有 `warnings[]`（目录/文件属性或清理失败，不阻塞）。`inspect` 增加 `source`（`archive` / `directory`）与 `path`。
- **名字对象**：凡出现名字的清单项一律为 `{"rawHex": "...", "utf8": "...", "gbk": "..."}`（不再使用 `path` 字段）；`utf8`/`gbk` 为整条路径按该编码解码的结果，非法字节为替换字符 `U+FFFD`。
- 原始字节一律用**小写十六进制、无分隔**字符串（`rawHex`）。
- `--json` 时 stdout 只有一份 JSON；人眼信息与进度走 stderr。
- **v1.6.0 起 `extract` 的变更**：目标编码键为 `toEncoding`（原 `nameEncoding`，工具未发布故直接更名）；`counts` 新增 `failed` / `process` / `pruned`；每个**跳过目录**事件带 `prunedCount`（整数，无被剪子项时为 0）。`rename` / `pack` / `inspect` 的 JSON 契约不变（不含 `prunedCount`）。
- `extract` 的 `counts` 恒等式：dry-run 为 `members == process + skipped + failed + pruned`；`--apply` 后为 `members == written + 本目录数 + skipped + failed + pruned`（`written` 只计文件与符号链接 / 硬链接，不含目录）。
- **v1.7.0 起**：文本完成块新增「目录」行（执行期实时计数，取自同一条路径的独立计数器，不做总数相减）与「剪枝子树」行（仅 > 0 时输出）；`跳过` 标签统一为「跳过项」。`--apply` 不再输出 dry-run 的判定汇总，只输出 header → 进度 → 完成块。
- **v1.8.0 起**：
  - 事件新增 `targetHex` / `targetUtf8` / `targetGbk`（该条目的**目标字节**，整条路径）；`target-exists` 与 `duplicate-target` 均带，`cycle` 不带。新增 `cycleMembers`（环成员名字对象数组，仅 `cycle` 事件带）。
  - 文本明细中：`target-exists` / `duplicate-target` **不显示**「目标字节」（仅保留在 `--json` 的 `target*` 键中）；「撞名对象」只在 `duplicate-target` 显示（`target-exists` 不显示）；`cycle` 显示「环成员」。
  - 清单（`skipped[]` 等）与文本明细统一**按原始字节（`rawHex`）升序**，与来源顺序无关；`inspect` 的 DUAL/UNKNOWN 与不安全路径列表同样按 `rawHex` 升序。
  - `extract` 完成块改为**互斥去向**：`已写入 + 目录 + 失败 + 跳过项 + 剪枝 == 条目数`；回退项**不单列**（已含在「已写入 / 目录」中，明细块仍按条列出）。dry-run 判定汇总仍保留「回退项」行。
  - `rename` 冲突一律判 `target-exists`（阻碍者恒来自文件系统）；执行层改为 Kahn 拓扑排序，环内条目判 `cycle` 并在文本中列出环成员。

## 5. 跳过项口径对照（两命令不可直接对照数字）

| 事件码 | 两命令均可能产出 | 比较对象 |
|---|---|---|
| `duplicate-target` | **仅 `extract`** | 转码后目标相同：比整条 target（归档内自撞，含不同编码的同名目录/文件） |
| `target-exists` | **两命令均可能** | 目标已被占用：`extract` 是 `--dest` 下已存在；`rename` 是磁盘同目录已有条目实占该名字（含「同名双编码」的 GBK/UTF-8 两份并存） |

两者数量天然不同，不可直接相加或对照。`extract` 另会把「被跳过目录的全部子项」折叠进该目录事件的 `prunedCount`，因此其「跳过项」数通常远小于成员级冲突数。

## 6. 示例（文本模式）

```
[ERROR] 归档包含 1 个不安全路径（父目录引用 / 绝对路径 / 规范化后越出目标目录），已拒绝解压，未写入任何文件
        错误码: unsafe-path
        建议: 该归档可能来自不可信来源；先用 `arc inspect` 查看详情
        状态: 未写盘
```

```
[ERROR] extract 需要 POSIX bytes 路径支持（用于原样写入非 UTF-8 文件名）
        当前平台: Windows (nt)
        错误码: platform-unsupported
        建议: 在 WSL 中运行（推荐）
        建议: 或用 `arc inspect` 先查看该归档的名字分布
        建议: 若归档全部为 ASCII/UTF-8/GBK 且无 DUAL/UNKNOWN，可改用 `tar -xf`
        状态: 未写盘
```
