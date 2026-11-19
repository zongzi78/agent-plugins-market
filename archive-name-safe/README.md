# Archive Name Safe Plugin

归档文件名编码安全工具（`arc`）。

`tar` 把文件名当**原始字节**存储，不附带任何编码元数据；同一个包内可能同时混有 UTF-8、GBK 和无法判定的字节。`arc` 在不解压的前提下先体检名字分布，再按你指定的目标编码解压 / 打包 / 改名——**默认 dry-run，所有有歧义的名字一律原样落盘、绝不猜测**。

## 适用场景

- 在 GBK 机器（`locale=zh_CN`）上解压别人打的 tgz，中文名乱码，且需要磁盘上的文件名**变成 GBK 字节**；
- 收到来源不明的归档，解压前想知道名字编码分布、有没有 `../` 等不安全路径；
- 想把一个目录里的文件名批量从 UTF-8 转成 GBK（或反向）；
- 打包时既要不改字节（零损失），又要能在跨代码页的机器上正确解出。

**不适用**：归档内名字全部是正常 UTF-8 且在 UTF-8 系统上解压 —— 直接 `tar -xf` 即可。

## 系统要求（重要）

- 运行时：Python 3.8+。启动器按 `uv` → `python3` → `python` 探测；`--runtime auto|uv|python3|python` 可显式指定，默认 `auto`。
- **平台限制**：

| 子命令 | Linux / macOS / WSL | Windows 原生 |
|---|---|---|
| `inspect` | ✅ | ✅ |
| `extract` / `pack` / `rename` | ✅ | ❌ 直接报错退出（NTFS 存不了非 UTF-8 字节名） |

Windows 上请用 WSL 运行写盘类子命令。在 WSL 中，**目标目录与临时目录必须位于 Linux 原生文件系统**（如 `~`、`/tmp`）；`/mnt/d/...` 这类 DrvFs 路径会破坏非 UTF-8 文件名字节与权限。

## 快速使用

```bash
# Linux / macOS / WSL
arc="<SKILL_DIR>/scripts/arc"

"$arc" inspect 包.tgz                       # 只读体检：格式、名字分布、不安全路径、建议命令
"$arc" extract 包.tgz --dest ./out --to-encoding gbk              # dry-run：只看计划
"$arc" extract 包.tgz --dest ./out --to-encoding gbk --apply      # 确认后写盘
```

```powershell
# Windows（仅 inspect 可用）
& "<SKILL_DIR>\scripts\arc.ps1" inspect D:\pkg\包.tgz
& "<SKILL_DIR>\scripts\arc.ps1" selfcheck     # 诊断可用运行时
```

## 子命令速查

| 命令 | 作用 | 写盘 |
|---|---|---|
| `arc inspect <路径> [--json]` | 只读体检：自动识别归档 / 目录，报告格式、压缩、名字分布（按成员：ASCII / UTF-8 / GBK / DUAL / UNKNOWN）、DUAL / UNKNOWN 明细、不安全路径与建议命令 | 否 |
| `arc extract <archive> --dest <dir> --to-encoding <utf-8\|gbk> [--from-encoding <utf-8\|gbk>] [--apply]` | 按目标编码解压 | 仅 `--apply` |
| `arc pack <dir> <archive> [--pax on\|off] [--from-encoding <enc>] [--exclude <pat>]... [--exclude-vcs] [--apply]` | 打包成 gzip tar | 仅 `--apply` |
| `arc rename <dir> --to-encoding <utf-8\|gbk> [--from-encoding <enc>] [--apply]` | 目录内名字批量转码 | 仅 `--apply` |

- 编码取值只有 `utf-8` / `gbk`（不接受 `ascii`、`gb18030`）。
- `--json`：stdout 只输出一份 JSON（英文 camelCase key），人眼信息走 stderr；错误 JSON 为 `{ok:false, error, exitCode, hint, status, code}`。
- 名字一律以「双视图」展示：`原始字节`（整条路径 hex）+ `UTF-8：` / `GBK：` 两种整条路径解读，非法字节显示为 `U+FFFD`。

## 推荐工作流

1. `arc inspect 包.tgz` —— 看名字分布与建议命令（有无 DUAL / UNKNOWN / 不安全路径）。
2. `arc extract 包.tgz --dest ./out --to-encoding gbk` —— dry-run，只看计划与回退项。
3. 确认后加 `--apply`。
4. 若报告「DUAL 原样落盘」且你确定源就是 UTF-8：加 `--from-encoding utf-8` 再跑一次到**空目录**。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 全部干净（或已按计划执行完，无回退 / 跳过项） |
| 1 | 错误或未完全成功：参数错、归档损坏、**不安全路径**、写盘失败、**中止**、**存在跳过项或失败项**、Windows 上的写盘类子命令 |
| 2 | 执行成功，但存在**回退项**（DUAL / UNKNOWN 原样落盘、encode 失败回退） |

## 平台与参考

- `skills/archive-name-safe/SKILL.md`：完整使用说明与判定规则。
- `skills/archive-name-safe/references/encoding-model.md`：编码判定模型（整路径判定、DUAL / UNKNOWN）。
- `skills/archive-name-safe/references/error-messages.md`：事件码文案与 `--json` 契约。

## 许可证

MIT License
