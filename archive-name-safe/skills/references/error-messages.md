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
| `target-exists` | 1 | `extract` 目标位置已存在同名项 | 换一个空的 `--dest`，或先处理该文件 |
| `encode-invalid` | 1 | 编码名非法（只接受 `utf-8` / `gbk`）；`pack --pax on` 有名字无法按 `--from-encoding` 解码（不生成归档） | 检查编码名 / 源编码；或改用 `--pax off` |
| `from-encoding-required` | 1 | `pack --pax on` 未给 `--from-encoding` | 指明源名字节编码 |
| `link-target-missing` | 1 | 硬链接目标不在归档中 | 归档可能不完整 |
| `dir-not-found` | 1 | `pack` / `rename` 的目录参数不存在 | 检查路径 |
| `dest-unwritable` | 1 | 无法创建 `--dest` | 检查路径与权限 |
| `io-error` | 1 | 列目录 / 读写文件失败 | 检查权限 |
| `interrupted` | 130 | Ctrl+C | 未完成的写盘内容请人工检查（`status=partial`） |

## 3. 非错误的「需关注项」（exit 2）

| 情形 | 输出位置 |
|---|---|
| DUAL / UNKNOWN 组件原样落盘 | `inspect` 的 `issues`；`extract` 的 `fallback[]` |
| 目标编码失败的组件回退为原始字节 | `fallback[]`（`cls: encode-failed`） |
| `extract` 跳过特殊文件（FIFO 等） | `skipped[]`（`special-file`） |
| 目录 / 文件属性设置失败 | `warnings[]` |
| `rename` 的冲突 / 环 / 无法消解 / 已到位 | `skipped[]`（`skip-conflict` / `skip-cycle` / `skip-unresolved` / `skip-encode`） |

## 4. JSON 契约

```json
{"ok": false, "error": "归档不存在: x.tgz", "exitCode": 1,
 "hint": "检查路径是否正确，或使用绝对路径", "status": "none", "code": "archive-not-found"}
```

- 决策文档 §7.1 规定的键 `ok/error/exitCode/hint` 始终保持；`status`、`code` 为向后兼容的扩展键。
- 成功时 `ok: true`，各子命令输出各自的清单字段（key 为英文 camelCase，例如 `distribution`、`issues`、`unsafe`、`suggestedCommand`、`fallback`、`skipped`、`failed`、`renamed`）。
- 原始字节一律用**小写十六进制、无分隔**字符串（`rawHex`）。
- `--json` 时 stdout 只有一份 JSON；人眼信息与进度走 stderr。

## 5. 示例（文本模式）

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
