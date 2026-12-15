# 场景用例（examples.md）

> 深度参考：可照抄的完整示例。**只含两类**：默认路径示例（全程不出现 `detect` / `--dry-run` / `verify`）与例外示例（标题已标注触发条件）。实际行为以 SKILL.md 与 `enc <sub> -h` 为准。

## 目录

**默认路径**（read → ops → replace；无额外步骤）

- [1. 场景 A：修改 GBK 的 C/C++ 源文件（最常见事故）](#1-场景-a修改-gbk-的-cc-源文件最常见事故)
- [2. 场景 B：UTF-8 带 BOM 文件](#2-场景-butf-8-带-bom-文件)
- [9. 场景 I：定位文本 + 按行读取（find + read 行范围）](#9-场景-i定位文本--按行读取find--read-行范围)
- [10. 场景 J：在某行前/后插入一整行（enc insert）](#10-场景-j在某行前后插入一整行enc-insert)
- [11. 场景 K：新建文件并一次性写入全文（enc create + 跨行 replace）](#11-场景-k新建文件并一次性写入全文enc-create--跨行-replace)
- [12. 场景 L：新建文件并增量构建（哨兵当游标 + 收尾）](#12-场景-l新建文件并增量构建哨兵当游标--收尾)

**例外路径**（标题即触发条件）

- [3. 场景 C：把 GBK 转成 UTF-8](#3-场景-c把-gbk-转成-utf-8) —— 触发：需要转码
- [4. 场景 D：Big5 繁体文件（显式编码）](#4-场景-dbig5-繁体文件显式编码) —— 触发：遗留编码不在自动判定集
- [5. 场景 E：日文 Shift_JIS（显式编码）](#5-场景-e日文-shift_jis显式编码) —— 同上
- [6. 场景 F：事后验证与备份恢复](#6-场景-f事后验证与备份恢复) —— 触发：需要出证据 / 审计排查
- [7. 场景 G：dry-run 与批量替换](#7-场景-gdry-run-与批量替换) —— 触发：多 op / 首次改该文件 / 大文件 / 不可逆改动
- [8. 场景 H：看似 UTF-8 的普通文件被中文 Windows 默认 ANSI 写坏](#8-场景-h看似-utf-8-的普通文件被中文-windows-默认-ansi-写坏) —— 触发：编码漂移疑点 / 事故复盘

## 1. 场景 A：修改 GBK 的 C/C++ 源文件（最常见事故）

```bash
ENC="<SKILL_DIR>/scripts/enc"

# 1) 读一次，取到要替换的精确原文（read 内置编码检测；同文件同批次只读一次）
$ENC read src/monitthread.cpp

# 2) 把要改的"search/replace"写成 UTF-8 无 BOM 的 ops.json（同批修改合并为多个 op）
#    ops.json: [{"search":"旧注释","replace":"新注释","label":"note1"}]

# 3) 一次 replace 落盘：内置 检测 → 解码 → 匹配 → 备份(.orig) → 原子写 → verify → 自动清理
$ENC replace src/monitthread.cpp --from-file ops.json
```

要点：**三步收工**——不要额外跑 `detect`（纯读无需先探编码）、不要例行 `--dry-run`、不要写后回读自检；只在命中例外清单时才加（见场景 F / G）。

## 2. 场景 B：UTF-8 带 BOM 文件

```powershell
$enc = Join-Path "<SKILL_DIR>" "scripts\enc.ps1"

& $enc read header.h
# BOM / 行尾由写路径自动保留；无需单独 detect / verify
& $enc replace header.h --from-file ops.json
```

## 3. 场景 C：把 GBK 转成 UTF-8

```bash
ENC="<SKILL_DIR>/scripts/enc"
# 触发：需要转码（默认路径不转码）
$ENC convert legacy.ini --to utf-8 --bom remove --line-ending keep
```

需要带 BOM 则 `--bom add`；目标编码无法表示的字符会 fail-closed（退出码 1、不写盘）。

## 4. 场景 D：Big5 繁体文件（显式编码）

```bash
ENC="<SKILL_DIR>/scripts/enc"
$ENC detect big5file.txt
# 注意：可能报 gb18030/high（Big5 双字节可被 GB18030 接受）；不要按此直接搜简体
$ENC read big5file.txt --encoding big5
# ops.json: [{"search":"中文","replace":"測試"}]
$ENC replace big5file.txt --from-file ops.json --encoding big5
$ENC convert big5file.txt --to utf-8 --from big5
```

## 5. 场景 E：日文 Shift_JIS（显式编码）

```bash
ENC="<SKILL_DIR>/scripts/enc"
$ENC read sjis.txt --encoding shift_jis
# ops.json: [{"search":"日本語","replace":"テスト"}]
$ENC replace sjis.txt --from-file ops.json --encoding shift_jis
$ENC convert sjis.txt --to utf-8 --from shift_jis
```

## 6. 场景 F：事后验证与备份恢复（触发：需要出证据 / 审计排查，或用 `--keep-backup` 留档）

```bash
ENC="<SKILL_DIR>/scripts/enc"
$ENC verify file.txt
# damaged: false -> 安全；默认写后已自动清理 .orig，无需 cleanup
# 仅当使用过 --keep-backup、仍留有 .orig 时，才需要：
#   $ENC cleanup file.txt
# damaged: true  -> 从备份恢复并重新编辑
cp file.txt.orig file.txt
```

verify 会扫描 U+FFFD、`?` 密度、经典乱码模式（`锟斤拷` 等）。

注意：`.orig` 只保留**最近一次写前**的状态（覆盖式单步快照）；若之后又对该文件执行过写操作，恢复的是上一写前版本。默认写后验证通过会自动删除 `.orig`；仅当使用 `--keep-backup` 或 `damaged:true` 时 `verify` 才会提示你清理/恢复。

## 7. 场景 G：dry-run 与批量替换（触发：多 op / 首次改该文件 / 大文件 / 不可逆改动）

```bash
ENC="<SKILL_DIR>/scripts/enc"
# 多个 op 批量替换；任一个未匹配都会 fail-closed（退出码 2，不写盘）
cat > ops.json <<'EOF'
[
  {"search":"旧A","replace":"新A","label":"a"},
  {"search":"旧B","replace":"新B","label":"b"},
  {"search":"旧C","replace":"新C","label":"c"}
]
EOF
$ENC replace file.txt --from-file ops.json --dry-run
# 确认全部命中后再执行
$ENC replace file.txt --from-file ops.json
```

## 8. 场景 H：看似 UTF-8 的普通文件被中文 Windows 默认 ANSI 写坏

在中文 Windows（代码页 936）上，PowerShell `Get-Content` / `Set-Content` 默认按 ANSI(GBK) 处理文本：
即使文件本身是 UTF-8 无 BOM，也可能被整体转成 GBK、出现落单字节变 `?`，或带 BOM 文件"读对写错"。

```powershell
$enc = Join-Path "<SKILL_DIR>" "scripts\enc.ps1"

# 不要用 Set-Content / 原生 Write 的默认行为；用 enc replace 走字节路径
#    ops.json: [{"search":"旧文本","replace":"新文本","label":"note"}]
& $enc read notes.md
& $enc replace notes.md --from-file ops.json
```

要点：即便文件看着是 UTF-8，写入也一律走 `enc replace`（无豁免）；任何原生工具的默认行为都可能破坏编码。

## 9. 场景 I：定位文本 + 按行读取（find + read 行范围）

```bash
ENC="<SKILL_DIR>/scripts/enc"
# find：在文件内按“字面量”定位（非正则），只读不改写
$ENC find src/config.py "api_key ="
# 输出 JSON：matchCount（真实总命中数，全量统计）、matches（前 --max-count 条）
# 每条含 line / col / text / snippet；col 为 1-based 码点位置（含 emoji 时是码点而非字节）
# 大小写不敏感、只取前 N 条
$ENC find src/config.py "API_KEY" --ignore-case --max-count 5

# 中文/特殊字符 pattern 走 --pattern-file（避免命令行破坏）；pattern 文件会剥离末尾一个换行序列
printf '旧接口' > pat.txt
$ENC find src/code.py --pattern-file pat.txt

# read 按行读取：只看某行或某区间（含端点），保留原行尾
$ENC read src/config.py --line 42            # 只看第 42 行
$ENC read src/config.py --from-line 10 --to-line 20   # 第 10..20 行
# --out 写 UTF-8 无 BOM，stdout 输出 JSON 元数据（含 fromLine/toLine/totalLines）
$ENC read src/config.py --from-line 10 --to-line 20 --out /tmp/range.txt

# 无命中：ok:true, matchCount:0（退出码 0）；行越界/空文件/组合非法 → 退出码 1
```

要点：`find` 与 `read 行范围` 都是**只读**，不生成 `.orig`；定位后如需上下文用 `read --from-line/--to-line`，无需退回原生 `grep`/`Select-String`（它们会绕过 enc 的编码安全机制）。

要点：`find` 默认**字面**匹配，不要写 grep 风格转义（`find f '12\.0'` 会按字面搜 `12\.0`，必然 0 命中）；要正则请加 `--regex`。0 命中时 JSON 的 `hint` 会说明这一点。

## 10. 场景 J：在某行前/后插入一整行（`enc insert`）

```bash
ENC="<SKILL_DIR>/scripts/enc"

# 场景：在 `### 2.3 xxx` 标题前插入一行说明
#   优先用 enc insert（工具负责换行），避免用 replace 手写 \n 造成行合并
cat > insert.json <<'EOF'
[
  {"anchor":"### 2.3 xxx","where":"before","text":"something add here。","label":"note"}
]
EOF
$ENC insert src/notes.md --from-file insert.json
# 仅在命中例外清单（多 op / 首次改该文件 / 大文件 / 不可逆改动）时，才先加 --dry-run 预览

# 多行 text + 多命中 occurrence：
#   {"anchor":"## 2.2 前面内容","where":"after","text":"补充段落\n第二行","occurrence":2,"trim":true}
# 锚点是“整行内容”；若锚点是行中文本，改用 enc replace 做行内替换。
```

要点：`enc insert` 与 `enc replace` 同走写路径（备份/verify/自动清理 `.orig`）；`enc replace` 是字面替换、**不自动补换行**，插入整行请优先用 `enc insert`。

## 11. 场景 K：新建文件并一次性写入全文（enc create + 跨行 replace）

```bash
ENC="<SKILL_DIR>/scripts/enc"

# 1) 新建文件：只写入哨兵（锚点 + “未完成”自曝标记），不接受内容
$ENC create config.ini --line-ending crlf

# 2) 用一条跨行 replace 把「哨兵 + 行尾」替换成全文（跨行 op 走整文本模式）
#    首次写入非 ASCII 内容时必须显式 --encoding
cat > ops.json <<'EOF'
[
  {"search":"__ENC_PLACEHOLDER__\r\n","replace":"[server]\r\nhost = 127.0.0.1\r\n","label":"full"}
]
EOF
$ENC replace config.ini --from-file ops.json --encoding gbk --dry-run
$ENC replace config.ini --from-file ops.json --encoding gbk
$ENC verify config.ini
```

要点：`create` 不接收内容、也不接收 `--encoding`；纯 ASCII 文件 `detect` 只能给 `ascii/low`，**首次写入非 ASCII 内容必须显式 `--encoding`**（漏给会 fail-closed，不会静默写坏）。

## 12. 场景 L：新建文件并增量构建（哨兵当游标 + 收尾）

```bash
ENC="<SKILL_DIR>/scripts/enc"

# 1) 新建：哨兵独占一行
$ENC create notes.md

# 2) 反复「在哨兵之前插入一行」＝ 追加；哨兵始终留在末行充当游标
cat > ins.json <<'EOF'
[{"anchor":"__ENC_PLACEHOLDER__","where":"before","text":"第一行","label":"a"}]
EOF
$ENC insert notes.md --from-file ins.json --encoding utf-8

# 3) 收尾：把「哨兵 + 行尾」替换为空串，避免留下多余空行
cat > fin.json <<'EOF'
[{"search":"__ENC_PLACEHOLDER__\n","replace":"","label":"finish"}]
EOF
$ENC replace notes.md --from-file fin.json --encoding utf-8
$ENC find notes.md __ENC_PLACEHOLDER__   # 期望 matchCount: 0
```

要点：哨兵只是**锚点**与“未完成”标记；`verify` **不**检测哨兵（避免与本 skill 自身文档冲突），交付前用 `enc find <file> __ENC_PLACEHOLDER__` 自查即可。
