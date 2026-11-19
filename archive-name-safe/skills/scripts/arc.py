#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""arc - archive-name-safe：文件名编码不可判定时安全地体检 / 解压 / 打包 / 改名归档。

单文件、仅标准库、Python 3.9+。面向人的文本一律中文；JSON 键为英文 camelCase。

模块地图（按分区顺序，arc 1.5.1「同一流程，不同来源，唯一转码策略」）：
  §1 常量        版本、编码取值、五分类；事件类别、事件码与唯一文案表 EVENT_TEXT
  §2 输出层      Out / Progress / TextReport（唯一报表层：section / event_block / inspect）
  §3 名字层      classify / NameInfo / resolve_path / NameView / Name
  §4 路径安全    normalize_rel / unsafe_reason / is_root_member / walk_path_is_plain
  §5 来源适配    Entry / Source（load 模板方法 + _summary 骨架）/ ArchiveSource / DirSource
                归档实现细节：detect_compression / scan_raw / open_archive / Member / TarWriter
  §6 转换        Converter.convert_strategy（唯一转码分支）/ convert / convert_rel / ConflictPlanner
  §7 事件        Event / EventBag
  §8 流程        Flow.run —— 加载 → 判定 → 报表 → 执行 → 报表（唯一流程）
  §9 操作        Operation（header / summary / footer / detail_report / error_text）
                ExtractOp / RenameOp / PackOp（只负责目标名怎么算、动作怎么执行）
  §10 inspect    InspectOp（只读；走 Flow.run(apply=False)，由 detail_report 自行渲染）
  §11 CLI        cmd_* 只做参数校验 + 组装 Source 与 Operation + Flow.run
  §12 错误       ArcError / PlatformUnsupported / MemberSkip / MemberAbort / finalize / run_error
"""
import argparse
import bz2
import errno
import gzip
import fnmatch
import json
import lzma
import os
import shutil
import stat
import sys
import tarfile
import time
import zlib

# --------------------------------------------------------------------------
# §1 常量
# --------------------------------------------------------------------------
ARC_VERSION = "1.8.0"
NAME_ENCODINGS = ("utf-8", "gbk")
_CHUNK = 1024 * 1024

ASCII, UTF8, GBK, DUAL, UNKNOWN = "ascii", "utf8", "gbk", "dual", "unknown"
# 条目归类优先级（决策 v1.2 D-5）：越靠前越优先
CLASS_ORDER = (ASCII, UTF8, GBK, DUAL, UNKNOWN)  # 展示顺序（分布表固定五行）
_CLS_LABEL = {ASCII: "ASCII", UTF8: "UTF-8", GBK: "GBK", DUAL: "DUAL", UNKNOWN: "UNKNOWN"}

KIND_ORDER = ("dir", "file", "symlink", "hardlink", "special")  # extract 写盘轮次

# 事件类别（决策 v1.4 4.6：四类互斥 + 失败项）
CAT_PROCESS = "process"      # 处理：将执行 / 已执行动作
CAT_UNCHANGED = "unchanged"  # 无需处理：动作没有实际变化
CAT_SKIP = "skip"            # 跳过项：因冲突或规则不处理
CAT_FALLBACK = "fallback"    # 回退项：整条原样保留，并记录原因
CAT_FAIL = "fail"            # 失败项：执行动作时发生错误

CATEGORIES = (CAT_PROCESS, CAT_UNCHANGED, CAT_SKIP, CAT_FALLBACK, CAT_FAIL)

# 事件码（冲突 / 规则）
E_DUPLICATE = "duplicate-target"
E_EXISTS = "target-exists"
E_CYCLE = "cycle"
E_SPECIAL = "special-file"
E_LINK_MISSING = "link-target-missing"
E_LINK_SKIPPED = "link-target-skipped"
E_NOT_DIR = "not-a-directory"
# 事件码（回退）
FB_DUAL = "dual-unresolved"
FB_UNKNOWN = "unknown"
FB_ENCODE = "encode-failed"
FB_SYMLINK = "symlink-target"
# 事件码（失败 / 不安全）
E_UNSAFE = "unsafe-path"
E_EMPTY_TARGET = "empty-target"
E_COLLECT_FAILED = "collect-file-failed"
E_IO = "io-error"

# 唯一文案表（决策 v1.4 P-1：同一事件在任何子命令中的文本逐字一致）
EVENT_TEXT = {
    (CAT_SKIP, E_DUPLICATE): "目标位置被另一条目占用（该条目保持原名），不改名",
    (CAT_SKIP, E_EXISTS): "目标位置已存在同名项，不覆盖",
    (CAT_SKIP, E_CYCLE): "改变顺序无法解开（环），不改名",
    (CAT_SKIP, E_SPECIAL): "特殊文件（FIFO/设备等），不解封",
    (CAT_SKIP, E_LINK_MISSING): "硬链接目标不在归档中",
    (CAT_SKIP, E_LINK_SKIPPED): "硬链接目标未解出（已被跳过）",
    (CAT_SKIP, E_NOT_DIR): "目标位置已被非目录占用",
    (CAT_FALLBACK, FB_DUAL): "判为 DUAL 且未指定 --from-encoding，原样保留",
    (CAT_FALLBACK, FB_UNKNOWN): "既非合法 UTF-8 也非合法 GBK，原样保留",
    (CAT_FALLBACK, FB_ENCODE): "目标编码无法表示，原样保留",
    (CAT_FALLBACK, FB_SYMLINK): "符号链接目标无法按目标编码表示，原样保留",
    (CAT_FAIL, E_UNSAFE): "路径逃出根目录（父目录引用 / 绝对路径 / 规范化后越界）",
    (CAT_FAIL, E_EMPTY_TARGET): "路径规范化后为空（指代根目录本身），无法写入",
    (CAT_FAIL, E_COLLECT_FAILED): "无法读取归档成员内容",
    (CAT_FAIL, E_IO): "执行 IO 操作失败",
}

CAT_TITLES = {
    CAT_SKIP: "跳过项",
    CAT_FALLBACK: "回退项",
    CAT_UNCHANGED: "无需处理",
    CAT_FAIL: "失败项",
}

VCS_PATTERNS = (".git", ".svn", ".hg", ".bzr")

OP_WRITE = "write"
OP_SKIP_DUPLICATE = "skip-duplicate-target"
OP_SKIP_EXISTS = "skip-exists"
OP_SKIP_CYCLE = "skip-cycle"


# --------------------------------------------------------------------------
# §12 错误（定义靠前，后续分区直接使用）
# --------------------------------------------------------------------------
class ArcError(Exception):
    """面向用户的错误：发生了什么 / 在哪里 / 为什么 / 怎么办 / 是否已写盘。"""

    def __init__(self, code, message, hint="", status="not-written", exit_code=1):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.hint = hint
        self.status = status
        self.exit_code = exit_code


class PlatformUnsupported(ArcError):
    def __init__(self, subcmd):
        platform = "Windows" if os.name == "nt" else sys.platform
        ArcError.__init__(
            self,
            "platform-unsupported",
            "%s 需要 POSIX bytes 路径支持（用于原样写入非 UTF-8 文件名）\n"
            "        当前平台: %s (%s)" % (subcmd, platform, os.name),
            "在 WSL 中运行（推荐）\n"
            "或用 `arc inspect` 先查看该归档的名字分布\n"
            "若归档全部为 ASCII/UTF-8/GBK 且无 DUAL/UNKNOWN，可改用 `tar -xf`"
            "（Windows 自带 bsdtar，按 ACP 解码）",
        )
        self.subcmd = subcmd


class MemberSkip(Exception):
    """只影响单个成员的问题：跳过该成员并继续。"""

    def __init__(self, code, message):
        Exception.__init__(self, message)
        self.code = code
        self.message = message


class MemberAbort(Exception):
    """使后续成员失去意义的问题：在此中止。"""

    def __init__(self, code, message):
        Exception.__init__(self, message)
        self.code = code
        self.message = message


def finalize(result, code, written):
    """JSON + 退出码契约（决策文档 §4.4）：0 干净 / 2 成功但需人工确认 / 1 错误。"""
    result["ok"] = code != 1
    if code:
        result["exitCode"] = code
        if written:
            result["status"] = "partial"
        else:
            result["status"] = "not-written"
    return result


def exit_code(failed=(), skipped=(), fallback=(), aborted=False):
    """退出码策略（决策 v1.4 4.10）：0 干净 / 1 错误·中止·失败·跳过 / 2 仅回退。"""
    if aborted or failed or skipped:
        return 1
    if fallback:
        return 2
    return 0


# --------------------------------------------------------------------------
# §2 输出层
# --------------------------------------------------------------------------
def reconfig_io():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass


def render_view(raw, enc):
    """整条路径按 enc 解码；非法字节用替换字符 U+FFFD 呈现（决策 v1.3 4.5）。"""
    return raw.decode(enc, "replace")


def render_bytes(raw):
    """仅 err_text 使用的错误消息兜底；名字展示一律走 render_view。"""
    return "".join(chr(b) if 0x20 <= b < 0x7F else "\\x%02x" % b for b in raw)


def err_text(value):
    """错误消息专用的容错文本转换（不用于名字展示；名字一律经 NameView）。"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return render_bytes(value)
    try:
        return str(value).encode("utf-8", "backslashreplace").decode("utf-8")
    except (UnicodeError, ValueError):
        return render_bytes(os.fsencode(str(value)))


def _os_detail(exc):
    """v1.7.0 D-21：OSError 的 detail = 类型 + errno + 系统消息（不携带路径 repr）。"""
    err = getattr(exc, "errno", None)
    msg = getattr(exc, "strerror", None)
    if err is None or not msg:
        return type(exc).__name__
    return "%s: [Errno %d] %s" % (type(exc).__name__, err, msg)


def view_text(text):
    """视图文本：整条解码结果原样输出（非法字节已由 render_view 替换为 U+FFFD）。"""
    return "" if text is None else text


def fmt_bytes(n):
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (val, unit))
        val /= 1024.0
    return "%d B" % n


class Out(object):
    """输出通道：JSON 走 stdout，人眼文本走 stderr。"""

    def __init__(self, json_mode=False):
        self.json_mode = json_mode

    def info(self, line=""):
        sys.stderr.write(line + "\n")
        sys.stderr.flush()

    def emit_json(self, obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
        sys.stdout.flush()

    def emit_error(self, err):
        if self.json_mode:
            sys.stdout.write(
                json.dumps(
                    {
                        "ok": False,
                        "error": err.message,
                        "exitCode": err.exit_code,
                        "hint": err.hint,
                        "status": err.status,
                        "code": err.code,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            )
            sys.stdout.flush()
            return
        self.info("[ERROR] %s" % err.message)
        self.info("        错误码: %s" % err.code)
        if err.hint:
            for line in err.hint.split("\n"):
                self.info("        建议: %s" % line)
        st = {"not-written": "未写盘", "partial": "部分已写盘", "none": "未涉及写盘"}.get(err.status, err.status)
        self.info("        状态: %s" % st)


def _isatty(stream):
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


class Progress(object):
    """stderr 单行原地刷新的进度；仅 TTY、非 JSON 时启用（D-1）。

    分母语义（D-2/D-3/D-4）：
      - total > 0   ：有分母，按「每 1% 边界 + 100ms 下限」节流，末帧必刷；
      - total is None：无分母（归档扫描段），仅按 100ms 节流；
      - total <= 0  ：不刷新、也不输出静态总结行。
    非 TTY（管道 / 日志）时不画进度，只在 done() 输出一行静态总结（D-6）。
    """

    def __init__(self, total, out, label="处理中", fmt=None, static_summary=None):
        self.total = total
        self.out = out
        self.label = label
        self.static_summary = static_summary
        self.fmt = fmt
        self.enabled = out is not None and not out.json_mode and _isatty(sys.stderr)
        self._min_interval = 0.1
        self._last_pct = -1
        self._last_time = 0.0
        self._dirty = False

    def _text(self, i):
        if self.fmt is not None:
            return self.fmt(i)
        return "%s %d/%d" % (self.label, i, self.total)

    def update(self, i, extra=""):
        if not self.enabled:
            return
        if self.total is not None and self.total <= 0:
            return
        now = time.monotonic()
        final = self.total is not None and i >= self.total
        pct = -1 if self.total is None else (i * 100 // self.total)
        if not final:
            if now - self._last_time < self._min_interval:
                return
            if self.total is not None and pct <= self._last_pct:
                return
        sys.stderr.write("\r" + self._text(i))
        sys.stderr.flush()
        self._last_pct = pct
        self._last_time = now
        self._dirty = True

    def switch(self, fmt):
        """阶段切换：换文案并立即刷新一次（不参与进度节流与序列，v1.7.0）。"""
        self.fmt = fmt
        if not self.enabled:
            return
        sys.stderr.write("\r" + self._text(0))
        sys.stderr.flush()
        self._dirty = True

    def done(self):
        if not self.enabled:
            if (self.out is not None and not self.out.json_mode
                    and self.static_summary and self.total != 0):
                sys.stderr.write(self.static_summary + "\n")
                sys.stderr.flush()
            return
        if self._dirty:
            sys.stderr.write("\n")
            sys.stderr.flush()
            self._dirty = False


class TextReport(object):
    """所有人眼报表的唯一基元（决策 v1.4 4.1：不按子命令分叉）。"""

    def __init__(self, out):
        self.out = out

    def line(self, text=""):
        self.out.info(text)

    def heading(self, title, blank_before=True):
        if blank_before:
            self.out.info("")
        self.out.info(title)

    def kv(self, label, value):
        """'  标签      值'：标签左对齐固定 8 列 + 值。"""
        self.out.info("  %-8s%s" % (label, value))

    def section(self, title, rows):
        """一段报表：标题 + kv 行。

        标题行恒输出（空标题即空行），与 v1.4 的 `summary()` 一致（extract/rename 的汇总段
        依赖它分隔头部与条目）。头部（只输出标题与 kv、空标题不留空行）请用 `header_block`。
        """
        self.out.info(title)
        for label, value in rows or ():
            self.kv(label, value)

    def header_block(self, title, rows):
        """头部段：空标题不输出空行。"""
        if title:
            self.out.info(title)
        for label, value in rows or ():
            self.kv(label, value)

    def name_block(self, extra=(), name=None, raw=None, utf8=None, gbk=None):
        """名字双视图块（决策 v1.3 4.5）：原始字节 + UTF-8 + GBK + extra 行。"""
        if name is not None:
            view = name.view() if isinstance(name, Name) else name
            raw, utf8, gbk = view.raw, view.utf8, view.gbk
        self.out.info("  原始字节：%s" % raw.hex())
        self.out.info("    UTF-8：  %s" % view_text(utf8))
        self.out.info("    GBK：    %s" % view_text(gbk))
        for line in extra:
            self.out.info(line)

    def list_section(self, title, items, render, empty_skip=True):
        """清单段：'<标题>（N 个）' + 逐项（全量列出，不截断）。空列表默认不输出。"""
        items = list(items)
        if empty_skip and not items:
            return
        self.out.info("")
        self.out.info("%s（%d 个）" % (title, len(items)))
        for item in items:
            render(item)

    def event_block(self, category, events):
        """统一事件块（决策 v1.4 4.1 / 4.6）：跳过项 / 回退项 / 无需处理 / 失败项。

        空段落不输出；每条 = 名字块 + 原因行（码 + 唯一文案 + 自由文本）；冲突另附撞名对象。
        """
        self.list_section(CAT_TITLES[category], events, self.render_event)

    def event_reason(self, event):
        code = event.code or ""
        text = EVENT_TEXT.get((event.category, code), "")
        reason = "    原因：    %s" % code
        if text:
            reason += " —— " + text
        if event.detail:
            reason += "（%s）" % event.detail
        return reason

    def render_event(self, event):
        view = _as_view(event.name)
        self.name_block(raw=view.raw, utf8=view.utf8, gbk=view.gbk, extra=(self.event_reason(event),))
        if event.code in (E_EXISTS, E_DUPLICATE) and event.target is not None:   # v1.8.0 D-11
            self._raw_block("目标字节：", _as_raw(event.target))
        if event.code == E_DUPLICATE and event.conflict_with is not None:        # D-11：仅 duplicate-target 显示撞名对象
            self._raw_block("撞名对象：", _as_raw(event.conflict_with))
        if event.code == E_CYCLE and event.cycle_members:                        # D-16：环成员
            for member in event.cycle_members:
                self._raw_block("环成员：", _as_raw(member))
        if event.pruned_count:   # v1.6.0：仅 > 0 时输出
            self.out.info("    子树：    %d 项随此目录一并跳过" % event.pruned_count)

    def _raw_block(self, label, raw):
        """'<标签>hex' + 两行双视图（原始字节块，用于目标字节 / 撞名对象 / 环成员）。"""
        self.out.info("    %s%s" % (label, raw.hex()))
        self.out.info("      UTF-8：  %s" % view_text(raw.decode("utf-8", "replace")))
        self.out.info("      GBK：    %s" % view_text(raw.decode("gbk", "replace")))
    def abort_block(self, processed, total, written, reason):
        """中止块（决策 v1.2 4.6）：中断的运行绝不能看起来像已完成。"""
        self.out.info("")
        self.out.info("[ABORT] 遇到无法继续的错误，已中止")
        self.out.info("  中断位置    第 %d/%d 个成员" % (processed, total))
        self.out.info("  已处理      %d 个" % processed)
        self.out.info("  未处理      %d 个（不会写入）" % max(0, total - processed))
        self.out.info("  原因        %s" % reason)
        self.out.info("  状态        %s" % ("部分已写盘（目标目录不完整）" if written else "未写盘"))

    def footer_block(self, title, rows):
        """完成块：前置空行 + section。"""
        self.line("")
        self.section(title, rows)
    # ---- inspect（两个来源共用同一套渲染）----
    def inspect(self, data):
        self.line("来源：%s" % data["path"])
        if data["memberCount"] == 0:
            self.kv("条目数", "0")
            self.line("")
            self.line("空来源（没有任何条目）：无需处理")
            return
        self.kv("压缩", data["compression"])
        self.kv("条目数", "%d" % data["memberCount"])
        self.kv("总大小", fmt_bytes(data["uncompressedSize"]))
        self.kv("格式", _FMT_LABEL.get(data["format"], data["format"]))
        self.kv("链接", "符号链接 %d，硬链接 %d" % (data["links"]["symlink"], data["links"]["hardlink"]))
        self.kv("特殊文件", "%d" % data["specialFiles"])
        self.heading("名字分布（按成员）")
        total = data["memberCount"] or 1
        for key in CLASS_ORDER:
            n = data["distribution"][key]
            self.line("  %-10s %6d 个成员  (%5.1f%%)" % (_CLS_LABEL[key], n, 100.0 * n / total))
        blocks = (
            (DUAL, "DUAL 成员", "extract/rename 时原样保留，可用 --from-encoding 消解"),
            (UNKNOWN, "UNKNOWN 成员", "extract/rename 时原样保留"),
        )
        for cls, title, tail in blocks:
            self._inspected(title, tail, [i for i in data["issues"] if i.get("cls") == cls])
        self._inspected("不安全路径", None, data["unsafe"], with_reason=True)
        if data["suggestedCommands"]:
            self.heading("建议")
            for cmd in data["suggestedCommands"]:
                self.line("  %s：%s" % (SUGGEST_LABEL[cmd["target"]], cmd["command"]))
            for note in data.get("suggestNotes", []):
                self.line("  %s" % note)

    def _inspected(self, title, tail, items, with_reason=False):
        """一段「名字块清单」：标题（含个数与说明）+ 逐项双视图。空列表不输出。

        v1.8.0 D-3：调用方传入的 items 已按 raw 排序（构造期排序，保证 JSON 一并稳定）。
        

        仅「不安全路径」块附原因行；DUAL / UNKNOWN 块只有双视图（与 v1.4 逐字一致）。
        """
        if not items:
            return
        self.heading("%s（%d 个%s）" % (title, len(items), "；%s" % tail if tail else ""))
        for item in items:
            extra = ("    原因：    %s" % item["reason"],) if with_reason else ()
            self.name_block(raw=bytes.fromhex(item["rawHex"]), utf8=item["utf8"], gbk=item["gbk"], extra=extra)


def _as_view(name):
    view = name.view() if isinstance(name, Name) else name
    return view


def _as_raw(obj):
    """名字对象 / bytes -> 原始字节（v1.8.0：Event.target / cycle_members 共用的取值口径）。"""
    if isinstance(obj, bytes):
        return obj
    return _as_view(obj).raw


# --------------------------------------------------------------------------
# §3 名字层（来源无关：归档成员名与目录项名都是原始字节）
# --------------------------------------------------------------------------
def try_decode(raw, enc):
    try:
        return raw.decode(enc)
    except (UnicodeDecodeError, LookupError):
        return None


def classify(raw):
    """返回 (cls, text)；DUAL / UNKNOWN 的 text 为 None（决策文档 §4.1）。"""
    if raw.isascii():
        return ASCII, raw.decode("ascii")
    u8 = try_decode(raw, "utf-8")
    gb = try_decode(raw, "gbk")
    if u8 is not None and gb is not None:
        if u8 == gb:
            return UTF8, u8
        return DUAL, None
    if u8 is not None:
        return UTF8, u8
    if gb is not None:
        return GBK, gb
    return UNKNOWN, None


def encode_target(text, enc):
    return text.encode(enc)


def has_surrogates(text):
    try:
        text.encode("utf-8")
        return False
    except UnicodeEncodeError:
        return True


def raw_of(text):
    """把 surrogateescape 解码出的字符串还原为原始字节。"""
    return text.encode("utf-8", "surrogateescape")


def text_of(raw):
    """解码原始字节供路径操作（surrogateescape 保留字节）。"""
    return raw.decode("utf-8", "surrogateescape")


def check_encoding(name):
    if name is None:
        return None
    low = name.lower().replace("_", "-")
    if low in NAME_ENCODINGS:
        return low
    raise ArcError(
        "encode-invalid",
        "未知编码: %s" % name,
        "可用值只有 utf-8 / gbk（不接受 ascii 等其他编码）",
        status="none",
    )


def clear_surrogates(text):
    """surrogateescape 文本 -> 原始字节。"""
    return text.encode("utf-8", "surrogateescape")


class NameInfo(object):
    """一条名字（整条路径）的解析结果。unicode 为 None 表示 DUAL/UNKNOWN。"""

    __slots__ = ("raw", "cls", "unicode", "source")

    def __init__(self, raw, cls, unicode_, source="raw"):
        self.raw = raw
        self.cls = cls
        self.unicode = unicode_
        self.source = source

    def __repr__(self):
        return "NameInfo(%r, %s, %r, %s)" % (self.raw, self.cls, self.unicode, self.source)


def resolve_path(raw, pax_path=None, from_encoding=None):
    """整条路径的编码解析（决策 v1.3 4.2~4.4）。

    - 整条 UNKNOWN 且 PAX 文本可分类时，采用 PAX 文本；
    - 整条 DUAL 且给了 from-encoding 时，按 from-encoding 解。
    """
    cls, text = classify(raw)
    if cls == UNKNOWN and pax_path is not None:
        cand = clear_surrogates(pax_path) if has_surrogates(pax_path) else pax_path.encode("utf-8")
        c2, t2 = classify(cand)
        if c2 != UNKNOWN:
            return NameInfo(raw, c2, t2, "pax")
    if cls == DUAL and from_encoding is not None:
        return NameInfo(raw, cls, raw.decode(from_encoding), "raw")
    return NameInfo(raw, cls, text, "raw")


class NameView(object):
    """一条名字（整条路径）的双视图展示模型：原始字节 + UTF-8 解读 + GBK 解读。"""

    __slots__ = ("raw", "display", "utf8", "gbk", "cls")

    def __init__(self, raw, pax_path=None):
        self.raw = raw
        display = raw
        cls, _text = classify(raw)
        if cls == UNKNOWN and pax_path is not None:
            cand = clear_surrogates(pax_path) if has_surrogates(pax_path) else pax_path.encode("utf-8")
            c2, _t2 = classify(cand)
            if c2 != UNKNOWN:
                display = cand
                cls = c2
        self.display = display
        self.cls = cls
        self.utf8 = render_view(display, "utf-8")
        self.gbk = render_view(display, "gbk")

    def to_json(self):
        return {"rawHex": self.raw.hex(), "utf8": self.utf8, "gbk": self.gbk}


class Name(object):
    """一个名字的唯一定义：原始字节 + PAX 兜底信息。视图按需缓存。"""

    __slots__ = ("raw", "pax_path", "pax_linkpath", "_view")

    def __init__(self, raw, pax_path=None, pax_linkpath=None):
        self.raw = raw
        self.pax_path = pax_path
        self.pax_linkpath = pax_linkpath
        self._view = None

    def view(self):
        if self._view is None:
            self._view = NameView(self.raw, self.pax_path)
        return self._view

    def to_json(self):
        return self.view().to_json()

    @property
    def parent(self):
        cut = self.raw.rfind(b"/")
        return self.raw[:cut] if cut >= 0 else b""

    @property
    def basename(self):
        cut = self.raw.rfind(b"/")
        return self.raw[cut + 1:]

    def __eq__(self, other):
        return isinstance(other, Name) and self.raw == other.raw and self.pax_path == other.pax_path

    def __hash__(self):
        return hash((self.raw, self.pax_path))

    def __repr__(self):
        return "Name(%r)" % (self.raw,)


_RESOLVED_INFO = {}          # id(Name) -> (Name, NameInfo)：Name 无 __weakref__，用强引用保活防 id 复用


def attach_resolved_info(entries):
    """来源加载后附上各条目的整条路径解析结果（v1.8.0：rename 判定与 extract 同源）。

    条目本身就是该来源的解析语境（目录来源看磁盘字节、归档来源看 name[]/PAX），
    因此这里一次性解析、后续 convert 直接复用，不再在 plan 内部二次 iter_entries
    （那样一旦对来源多迭代一遍就等于多读一遍归档，且与 entries 的对齐关系脆弱）。
    """
    for entry in entries:
        _RESOLVED_INFO[id(entry.name)] = (entry.name, resolve_path(entry.name.raw, entry.name.pax_path))


def resolved_info(name, from_encoding=None):
    """整条路径的解析结果（一次解析、多处复用）。

    优先用来源加载时附上的结果（attach_resolved_info）——归档来源须如此，否则会对 tar 再读
    一遍；未附上时（测试直接构造 Entry）按 name.raw / name.pax_path / from_encoding 现解。
    """
    hit = _RESOLVED_INFO.get(id(name))
    if hit is not None and hit[0] is name:
        info = hit[1]
        if from_encoding is not None and info.cls == DUAL and info.unicode is None:
            # 附着的是「未给 from-encoding」的 DUAL 结果；--from-encoding 语义要按它重解
            try:
                return NameInfo(name.raw, info.cls, name.raw.decode(from_encoding), "raw")
            except UnicodeDecodeError:
                return info
        return info
    return resolve_path(name.raw, name.pax_path, from_encoding)


def count_members(names):
    """条目口径的名字分布（决策 v1.2 D-5）：每个条目归入唯一一类。"""
    dist = dict((k, 0) for k in CLASS_ORDER)
    for name in names:
        dist[name.view().cls] += 1
    return dist


# --------------------------------------------------------------------------
# §4 路径安全
# --------------------------------------------------------------------------
def normalize_rel(name_bytes):
    """折叠 '.' / '..' / 空段；返回 (路径段列表, escaped_out_of_root)。"""
    stack = []
    for comp in name_bytes.split(b"/"):
        if comp in (b"", b"."):
            continue
        if comp == b"..":
            if not stack:
                return [], True
            stack.pop()
            continue
        stack.append(comp)
    return stack, False


def is_root_member(name_bytes):
    """仅当条目指名解压根自身（'.' 或 './'）时为真。"""
    return name_bytes in (b".", b"./")


def name_bytes_unreadable(raw):
    """name[] 字节不可信：UNKNOWN，或含 tarfile 写 PAX 时的 '?' 占位。"""
    if not raw:
        return True
    if b"?" in raw:
        return True
    return classify(raw)[0] == UNKNOWN


def unsafe_reason(name_bytes):
    """不安全路径的唯一判定（决策 v1.4 4.5）：None = 安全。

    两来源共用：归档成员（绝对路径 / 父目录引用）与目录项（正常情况下永不触发）。
    """
    if not name_bytes:
        return "empty"
    if is_root_member(name_bytes):
        return None
    if name_bytes.startswith(b"/"):
        return "absolute"
    _, escaped = normalize_rel(name_bytes)
    if escaped:
        return "parent-directory"
    return None


def lstat_or_none(path):
    try:
        return os.lstat(path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        raise


def walk_path_is_plain(root_b, rel_b):
    """root 之下每一级中间目录都是真实目录（不是符号链接）时为真。"""
    parts = rel_b.split(b"/")[:-1]
    cur = root_b
    for part in parts:
        if not part:
            continue
        cur = os.path.join(cur, part)
        st = lstat_or_none(cur)
        if st is None:
            return True  # 缺失的父目录会按真实目录创建
        if not stat.S_ISDIR(st.st_mode):
            return False
    return True


def ensure_parent(target):
    parent = os.path.dirname(target)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)


def can_write_raw_bytes():
    return os.name == "posix"


def require_posix(subcmd):
    if not can_write_raw_bytes():
        raise PlatformUnsupported(subcmd)


def join_b(base_b, rel_b):
    """bytes 路径拼接（不用 os.path.join：Windows 会按 UTF-8 解码 bytes 组件）。"""
    if not rel_b:
        return base_b
    return base_b.rstrip(b"/") + b"/" + rel_b


# --------------------------------------------------------------------------
# §5 来源适配（唯一的变化点）：归档实现细节
# --------------------------------------------------------------------------
def detect_compression(path):
    with open(path, "rb") as f:
        head = f.read(6)
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    if head[:3] == b"BZh":
        return "bzip2"
    if head[:6] == b"\xfd7zXZ\x00":
        return "xz"
    if head[:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    return "none"


def _open_raw_stream(path):
    """按魔数打开原始字节流（gzip / bzip2 / xz）；zstd 由调用方拒绝。"""
    comp = detect_compression(path)
    if comp == "gzip":
        return gzip.open(path, "rb")
    if comp == "bzip2":
        return bz2.BZ2File(path, "rb")
    if comp == "xz":
        return lzma.open(path, "rb")
    return open(path, "rb")


def _parse_pax_records(payload):
    recs = {}
    i = 0
    n = len(payload)
    while i < n:
        sp = payload.find(b" ", i)
        if sp < 0:
            break
        try:
            length = int(payload[i:sp])
        except ValueError:
            break
        if length <= 0 or i + length > n:
            break
        rec = payload[sp + 1 : i + length]
        if rec.endswith(b"\n"):
            rec = rec[:-1]
        key, _, val = rec.partition(b"=")
        recs[key.decode("ascii", "replace")] = val
        i += length
    return recs


def _nul_field(field):
    idx = field.find(b"\x00")
    return field if idx < 0 else field[:idx]


def _octal(field):
    text = _nul_field(field).strip(b" \x00")
    if not text:
        return 0
    return int(text, 8)


def _checksum_ok(header):
    try:
        stored = _octal(header[148:156])
    except ValueError:
        return False
    block = bytearray(header)
    block[148:156] = b" " * 8
    return sum(block) == stored


class RawScan(object):
    """原始 512 字节头扫描结果（tarfile 会隐藏 PAX 成员的 name[] 字节）。"""

    def __init__(self):
        self.names = []
        self.links = []
        self.types = []
        self.pax = []
        self.format = "unknown"


def _invalid(path, detail, hint="确认文件完整；本工具只支持 tar / tar.gz / tar.bz2 / tar.xz"):
    return ArcError("archive-invalid", "归档无效（%s）: %s" % (detail, path), hint)


def scan_raw(path, progress=None):
    """从原始头还原 name[] 字节、链接目标与原始格式；progress 为可选进度对象。

    v1.7.0：progress 按**已消费的原始字节**推进（无分母，D-2 ①）。
    """
    scan = RawScan()
    pending = {}
    long_name = None
    long_link = None
    saw_pax_ext = False
    saw_gnu_ext = False
    saw_gnu_magic = False
    saw_ustar = False
    comp = detect_compression(path)
    if comp == "zstd":
        raise _invalid(path, "不支持的压缩格式 zstd", "先用外部工具解成 tar 后再试")
    consumed = 0
    try:
        with _open_raw_stream(path) as f:
            while True:
                header = f.read(512)
                if len(header) < 512:
                    if progress is not None:
                        progress.update(consumed + len(header))
                    break
                consumed += len(header)
                if progress is not None:
                    progress.update(consumed)
                if header == b"\x00" * 512:
                    continue
                if not _checksum_ok(header):
                    raise _invalid(path, "成员头校验和错误（文件损坏或非 tar）")
                magic = header[257:265]
                if magic[:8] == b"ustar  " + bytes([0]):
                    saw_ustar = True
                    saw_gnu_magic = True
                elif magic[:6] == b"ustar\x00":
                    saw_ustar = True  # POSIX ustar（b"ustar\x00" + b"00"）
                try:
                    size = _octal(header[124:136])
                except ValueError:
                    raise _invalid(path, "size 字段非法")
                typeflag = header[156:157]
                name = _nul_field(header[0:100])
                link = _nul_field(header[157:257])
                body = f.tell()
                aligned = body + ((size + 511) // 512) * 512
                if typeflag in (b"x", b"g"):
                    recs = _parse_pax_records(f.read(size))
                    if typeflag == b"x":
                        pending.update(recs)
                        saw_pax_ext = True
                    f.seek(aligned)
                    consumed = aligned
                    if progress is not None:
                        progress.update(consumed)
                    continue
                if typeflag == b"L":
                    long_name = _nul_field(f.read(size))
                    saw_gnu_ext = True
                    f.seek(aligned)
                    consumed = aligned
                    if progress is not None:
                        progress.update(consumed)
                    continue
                if typeflag == b"K":
                    long_link = _nul_field(f.read(size))
                    saw_gnu_ext = True
                    f.seek(aligned)
                    consumed = aligned
                    if progress is not None:
                        progress.update(consumed)
                    continue
                scan.names.append(long_name if long_name is not None else name)
                scan.links.append(long_link if long_link is not None else link)
                scan.types.append(typeflag)
                scan.pax.append(pending)
                long_name = None
                long_link = None
                pending = {}
                f.seek(aligned)
                consumed = aligned
                if progress is not None:
                    progress.update(consumed)
    except ArcError:
        raise
    except (OSError, EOFError) as exc:
        raise _invalid(path, "字节流读取失败: %s" % exc)
    except (zlib.error, lzma.LZMAError) as exc:  # 解压流损坏（gzip / xz；bzip2 落在 OSError 分支）
        raise _invalid(path, "解压流损坏: %s" % exc)
    except (ValueError, tarfile.TarError) as exc:  # 头部字段非法 / tarfile 内部错误
        raise _invalid(path, "%s: %s" % (type(exc).__name__, exc))
    if saw_pax_ext:
        scan.format = "pax"
    elif saw_gnu_ext or saw_gnu_magic:
        scan.format = "gnu"
    elif saw_ustar:
        scan.format = "ustar"
    else:
        scan.format = "unknown"
    return scan


def open_archive(path):
    try:
        return tarfile.open(path, "r:*", encoding="utf-8", errors="surrogateescape")
    except (tarfile.ReadError, EOFError, OSError, UnicodeError) as exc:
        raise _invalid(path, "打开失败: %s" % exc, "确认路径与文件格式（tar / tar.gz / tar.bz2 / tar.xz）")


def _member_kind(info):
    if info.isdir():
        return "dir"
    if info.issym():
        return "symlink"
    if info.islnk():
        return "hardlink"
    if info.isfile():
        return "file"
    return "special"


class Member(object):
    __slots__ = ("info", "tf", "name_raw", "link_raw", "pax_path", "pax_linkpath", "type", "mode", "mtime", "uid", "gid", "size", "kind")

    def __init__(self, info, name_raw, link_raw, pax, tf=None):
        self.info = info
        self.tf = tf
        self.name_raw = name_raw
        self.link_raw = link_raw
        self.pax_path = text_of(pax["path"]) if "path" in pax else None
        self.pax_linkpath = text_of(pax["linkpath"]) if "linkpath" in pax else None
        self.type = info.type
        self.mode = info.mode
        self.mtime = info.mtime
        self.uid = info.uid
        self.gid = info.gid
        self.size = info.size
        self.kind = _member_kind(info)

    @property
    def name(self):
        return Name(self.name_raw, self.pax_path, self.pax_linkpath)


def iter_members(tf, scan=None):
    infos = tf.getmembers()
    use_raw = scan is not None and len(scan.names) == len(infos)
    out = []
    for i, info in enumerate(infos):
        pax = scan.pax[i] if use_raw and (scan.pax or info.pax_headers) else {}
        pax = dict(pax)
        for key, val in info.pax_headers.items():
            if key not in pax and isinstance(val, str):
                pax[key] = raw_of(val)
        # PAX 名字是声明的 UTF-8 值（name[] 可能只是截断/ASCII 副本）。
        # 只有整条名字为 UNKNOWN 才回退到 PAX（决策 v1.3 4.4）。
        name_raw = scan.names[i] if use_raw else raw_of(info.name)
        if pax.get("path") is not None and name_bytes_unreadable(name_raw):
            name_raw = pax["path"]
        link_raw = scan.links[i] if use_raw else (raw_of(info.linkname) if info.linkname else b"")
        if pax.get("linkpath") is not None and name_bytes_unreadable(link_raw):
            link_raw = pax["linkpath"]
        out.append(Member(info, name_raw, link_raw, pax, tf))
    return out


class TarWriter(object):
    """写归档。

    pax=False（GNU）：名字以 surrogateescape 字符串交给 tarfile，name[] 保留原始字节。
    pax=True：名字必须是真实 Unicode（调用方已按 --from-encoding 解码），tarfile 写 UTF-8 `path` 记录。
    """

    def __init__(self, out_path, pax, compress="gz"):
        self.pax = pax
        mode = {"gz": "w:gz", "bz2": "w:bz2", "xz": "w:xz", "none": "w"}[compress]
        fmt = tarfile.PAX_FORMAT if pax else tarfile.GNU_FORMAT
        self.tf = tarfile.open(out_path, mode, format=fmt)

    def _ti(self, name_bytes, link_bytes=b"", **kw):
        if self.pax:
            name = name_bytes if isinstance(name_bytes, str) else text_of(name_bytes)
            ti = tarfile.TarInfo(name=name)
            if link_bytes:
                ti.linkname = link_bytes if isinstance(link_bytes, str) else text_of(link_bytes)
        else:
            ti = tarfile.TarInfo(name=text_of(name_bytes))
            if link_bytes:
                ti.linkname = text_of(link_bytes)
        for key in ("mode", "mtime", "uid", "gid", "size", "type"):
            if key in kw:
                setattr(ti, key, kw[key])
        return ti

    def add_dir(self, name_bytes, st=None):
        if not isinstance(name_bytes, bytes):
            name_bytes = name_bytes.encode("utf-8")
        kw = {"type": tarfile.DIRTYPE, "mode": 0o755, "mtime": 0}
        if st is not None:
            kw.update(
                mode=stat.S_IMODE(st.st_mode),
                mtime=int(st.st_mtime),
                uid=getattr(st, "st_uid", 0),
                gid=getattr(st, "st_gid", 0),
            )
        self.tf.addfile(self._ti(name_bytes, b"", **kw))

    def add_file(self, name_bytes, src, st):
        ti = self._ti(
            name_bytes,
            b"",
            mode=stat.S_IMODE(st.st_mode),
            mtime=int(st.st_mtime),
            uid=getattr(st, "st_uid", 0),
            gid=getattr(st, "st_gid", 0),
            size=st.st_size,
        )
        with open(src, "rb") as f:
            self.tf.addfile(ti, f)

    def add_symlink(self, name_bytes, link_bytes, st):
        self.tf.addfile(
            self._ti(
                name_bytes,
                link_bytes,
                mode=0o777,
                mtime=int(st.st_mtime),
                uid=getattr(st, "st_uid", 0),
                gid=getattr(st, "st_gid", 0),
                type=tarfile.SYMTYPE,
            )
        )

    def close(self):
        self.tf.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Entry(object):
    """来源无关的条目模型（决策 v1.4 5.3）：归档成员与目录项共用。"""

    __slots__ = ("name", "kind", "size", "mode", "mtime", "link_raw", "handle")

    def __init__(self, name, kind, size=0, mode=0, mtime=0, link_raw=b"", handle=None):
        self.name = name
        self.kind = kind
        self.size = size
        self.mode = mode
        self.mtime = mtime
        self.link_raw = link_raw
        self.handle = handle

    @property
    def raw(self):
        return self.name.raw

    def __repr__(self):
        return "Entry(%r, %s)" % (self.name.raw, self.kind)


class Source(object):
    """条目提供者（决策 v1.4 4.2）：唯一的变化点。

    count() 与 iter_entries() 必须给出同一组条目（始终两遍，决策 3.2）。
    """

    label = "source"
    progress_done = False      # v1.7.0：子类若已自行完成加载进度，则 load_entries 不再重复

    def count(self, progress=None):
        raise NotImplementedError

    def iter_entries(self, progress=None):
        raise NotImplementedError

    def load(self, progress=None):
        """正式遍历（模板方法）：count 给出分母，load 给出与 count 同口径的条目列表。"""
        return list(self.iter_entries(progress))

    @staticmethod
    def _summary(entries):
        """两种来源共用的汇总骨架（按条目统计）。"""
        links = {"symlink": 0, "hardlink": 0}
        kinds = {"file": 0, "dir": 0, "symlink": 0, "hardlink": 0, "special": 0}
        total = 0
        for entry in entries:
            total += entry.size
            kinds[entry.kind] += 1
            if entry.kind in links:
                links[entry.kind] += 1
        return {
            "entryCount": len(entries),
            "size": total,
            "links": links,
            "special": kinds["special"],
            "kinds": kinds,
        }

    def summary(self):
        raise NotImplementedError

    def close(self):
        pass


def _close_quietly(tf):
    """关闭归档对象；`node` 可能是 None（扫描阶段即失败，归档尚未打开）。"""
    if tf is not None:
        try:
            tf.close()
        except Exception:
            pass


class ArchiveSource(Source):
    """归档来源：成员枚举、原始名字节、成员内容读取（决策 v1.4 4.2）。"""

    label = "archive"

    progress_done = True      # v1.7.0：加载进度在本类构造期完成

    def __init__(self, path, out=None):
        self.path = path
        if not os.path.isfile(path):
            raise ArcError("archive-not-found", "归档不存在: %s" % path, "检查路径是否正确，或使用绝对路径", status="none")
        self.tf = None
        self._scan_prog = None
        self._member_prog = None
        prog = None
        try:
            if out is not None:
                # 扫描段（第一遍流式读）与成员表读取共用同一个进度序列，保证单调
                self._scan_prog = Progress(None, out, label="扫描中", fmt=lambda i: "扫描中 %.1f MB" % (i / 1048576.0))
            self.scan = scan_raw(path, self._scan_prog)
            self.tf = open_archive(path)
            if out is not None:
                # 第二遍（getmembers）无法逐条推进：以「阶段切换」方式刷新同一实例（不计入进度序列）
                self._scan_prog.switch(lambda i: "扫描中 读取成员表…")
            self.members = iter_members(self.tf, self.scan)
        except (tarfile.TarError, EOFError, OSError, UnicodeError) as exc:
            _close_quietly(self.tf)
            raise ArcError(
                "archive-invalid",
                "归档成员完整性校验失败（%s）: %s" % (type(exc).__name__, path),
                "该归档可能已截断；请重新获取，或先用 `arc inspect` 检查",
                status="not-written",
            )
        except Exception:
            _close_quietly(self.tf)
            raise
        finally:
            if self._scan_prog is not None:
                self._scan_prog.done()
            if self._member_prog is not None:
                self._member_prog.done()
        # 空归档：inspect 视为「空来源（无需处理）」，extract 由 Operation 层拒绝（决策 v1.3 / v1.4）
        self.empty = not self.members
        self._entries = [
            Entry(m.name, m.kind, m.size, m.mode, m.mtime, m.link_raw, m)
            for m in self.members
            if not is_root_member(m.name_raw)
        ]
        try:
            if out is not None:
                prog = Progress(len(self._entries), out, label="加载中",
                                static_summary="加载完成 %d 个成员" % len(self._entries))
            self._precheck(prog)
        finally:
            if prog is not None:
                prog.done()

    def _precheck(self, progress=None):
        """读取预检（决策 v1.4 D-5）：成员内容读不出来时整体失败，绝不假装完成。

        v1.7.0：进度按**全部条目**推进（分母 = len(self._entries)）。
        """
        for i, entry in enumerate(self._entries):
            if progress is not None:
                progress.update(i + 1)
            if entry.kind != "file":
                continue
            try:
                src = self.tf.extractfile(entry.handle.info)
                if src is None:
                    raise EOFError("成员内容为空")
            except (tarfile.TarError, EOFError, OSError, UnicodeError) as exc:
                raise ArcError(
                    "archive-invalid",
                    "归档成员完整性校验失败（%s）: %s" % (type(exc).__name__, self.path),
                    "该归档可能已截断；请重新获取，或先用 `arc inspect` 检查",
                    status="not-written",
                )

    def count(self, progress=None):
        if progress is not None:
            for i in range(1, len(self._entries) + 1):
                progress.update(i)
        return len(self._entries)

    def iter_entries(self, progress=None):
        total = len(self._entries)
        for i, entry in enumerate(self._entries):
            if progress is not None:
                progress.update(i + 1)
            yield entry

    def read(self, entry):
        """成员内容读取（仅 file）。"""
        return self.tf.extractfile(entry.handle.info)

    def close(self):
        self.tf.close()

    def summary(self):
        out = dict(self._summary(self._entries))
        out.update(source="archive", label=self.path, format=self.scan.format, compression=detect_compression(self.path))
        return out


def _walk(root_b, excludes=None):
    """目录树遍历（栈式，兄弟按原始字节升序，父先于子）：产出 (rel, abs, st, kind, scandir_entry)。

    决策 v1.4 4.2：不跨出根目录、不跟随符号链接（follow_symlinks=False）、不跟随链接成环。
    """
    stack = [(b"", root_b)]
    while stack:
        rel, cur = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError as exc:
            raise ArcError("io-error", "无法列出目录 %s: %s" % (err_text(cur), exc), "检查目录权限")
        entries.sort(key=lambda e: e.name)
        subdirs = []
        for item in entries:
            name = item.name if isinstance(item.name, bytes) else os.fsencode(item.name)
            crel = name if not rel else rel + b"/" + name
            if excludes and _excluded(text_of(crel), excludes):
                continue
            st = item.stat(follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                kind = "symlink"
            elif stat.S_ISDIR(st.st_mode):
                kind = "dir"
            elif stat.S_ISREG(st.st_mode):
                kind = "file"
            else:
                kind = "special"
            yield crel, item.path, st, kind
            if kind == "dir":
                subdirs.append((crel, item.path))
        for item in reversed(subdirs):
            stack.append(item)


class DirSource(Source):
    """目录来源：遍历目录树、原始名字节、条目不跨出根目录（决策 v1.4 4.2）。"""

    label = "directory"

    def __init__(self, root, excludes=None):
        self.root = root
        self.root_b = os.fsencode(root)
        self.excludes = list(excludes or [])
        self._entries_cache = None
        if not os.path.isdir(self.root_b):
            raise ArcError("dir-not-found", "目录不存在: %s" % root, "检查路径是否正确", status="none")

    def count(self, progress=None):
        n = 0
        for _rel, _abs, _st, _kind in _walk(self.root_b, self.excludes):
            n += 1
            if progress is not None:
                progress.update(n)
        return n

    def iter_entries(self, progress=None):
        for i, (rel, _abs, st, kind) in enumerate(_walk(self.root_b, self.excludes)):
            if progress is not None:
                progress.update(i + 1)
            yield Entry(Name(rel), kind, st.st_size, stat.S_IMODE(st.st_mode), st.st_mtime, b"", st)

    def close(self):
        pass

    def summary(self):
        if self._entries_cache is None:
            self._entries_cache = self.load()
        out = dict(self._summary(self._entries_cache))
        out.update(source="directory", label=self.root, format="-", compression="-")
        return out



# --------------------------------------------------------------------------
# §6 名字转换（写盘判定）与冲突计划
# --------------------------------------------------------------------------
class Fallback(object):
    """一条回退：整条名字无法按目标编码表示，保持原始字节。"""

    __slots__ = ("code",)

    def __init__(self, code):
        self.code = code

    def __repr__(self):
        return "Fallback(%s)" % self.code


class Converted(object):
    """一条名字的转换结果。target 为 None 表示规范化后坍缩为根（不可写）。"""

    __slots__ = ("target", "info", "fallbacks")

    def __init__(self, target, info, fallbacks):
        self.target = target
        self.info = info
        self.fallbacks = fallbacks


class Converter(object):
    """写盘判定的单一入口：整条路径一次判定 -> 按目标编码重编码（决策 v1.3 4.3）。"""

    def __init__(self, name_encoding, from_encoding):
        self.name_encoding = name_encoding
        self.from_encoding = from_encoding

    def convert_strategy(self, name, info=None):
        """唯一转码分支策略（extract / rename 共用）：原始字节 + 至多一个回退码。

        - 整条 ASCII：原样字节；
        - 整条 DUAL / UNKNOWN：原样字节 + 对应回退码；
        - 目标编码无法表示：原样字节 + encode-failed；
        - 其余：按目标编码重编码。

        info：来源侧已解析的结果（load_entries -> attach_resolved_info）；缺省时按
        name.raw / name.pax_path / self.from_encoding 现解。
        """
        if info is None:
            info = resolve_path(name.raw, name.pax_path, self.from_encoding)
        if info.cls == ASCII or info.unicode is None:
            code = None if info.cls == ASCII else (FB_DUAL if info.cls == DUAL else FB_UNKNOWN)
            return info, name.raw, code
        try:
            return info, encode_target(info.unicode, self.name_encoding), None
        except UnicodeEncodeError:
            return info, name.raw, FB_ENCODE

    def convert(self, name):
        """整条成员路径 -> Converted(target_bytes | None, NameInfo, [Fallback])（写盘用，经规范化）。"""
        info, data, code = self.convert_strategy(name)
        fallbacks = [] if code is None else [Fallback(code)]
        parts, escaped = normalize_rel(data)
        if escaped or not parts:
            return Converted(None, info, fallbacks)
        return Converted(b"/".join(parts), info, fallbacks)

    def convert_rel(self, name, info=None):
        """整条路径的目标字节（rename 用）：与 convert 同一策略，但不做规范化。

        info：来源侧已解析的结果（见 convert_strategy）。返回 (bytes, Fallback | None)。
        """
        info, data, code = self.convert_strategy(name, info)
        return data, (None if code is None else Fallback(code))

    def convert_link(self, link_raw):
        """符号链接目标：绝对目标原样；相对目标整条判定与转换。返回 (bytes, Fallback | None)。"""
        if not link_raw or link_raw.startswith(b"/"):
            return link_raw, None
        info = resolve_path(link_raw, None, self.from_encoding)
        if info.cls == ASCII:
            return link_raw, None
        if info.unicode is None:
            return link_raw, Fallback(FB_SYMLINK)
        try:
            return info.unicode.encode(self.name_encoding), None
        except UnicodeEncodeError:
            return link_raw, Fallback(FB_SYMLINK)


def _place_key(raw):
    """名字 bytes -> 规范化比较键：折叠空段与 '.' 后的 component tuple（v1.8.0 D-5）。"""
    return tuple(p for p in raw.split(b"/") if p not in (b"", b"."))


def raw_basename(raw):
    """整条路径 bytes -> 最后一段（折叠空段与 '.'）。"""
    parts = _place_key(raw)
    return parts[-1] if parts else None


def _occupant_split(group, disk_base, new_base, i):
    """同目录组内、「当前磁盘名 == 目标名」的其它条目，按「是否也让位」分两类（v1.8.0 D-5 / D-14）。

    disk_base(j) / new_base(j)：当前磁盘名与计划目标名（均为 basename bytes；None = 无目标）。
    stayers：自身不让位（无目标 / 目标 == 自身：unchanged、回退项）→ 目标位置永不让位；
    movers ：计划会改到别的名字 → 会让位（被 plan 判 target-exists 的条目也在此，
             由 _propagate_blocked 闭合为不让位）。
    """
    tgt = new_base(i)
    if tgt is None:
        return [], []
    parts = _place_key(tgt)
    if not parts:
        return [], []
    key = parts[-1]
    stayers, movers = [], []
    for j in group:
        if j == i:
            continue
        disk = disk_base(j)
        dparts = _place_key(disk) if disk is not None else ()
        if not dparts or dparts[-1] != key:
            continue
        nb = new_base(j)
        if nb is None or nb == disk:
            stayers.append(j)
        else:
            movers.append(j)
    return stayers, movers


def _propagate_blocked(group, disk_base, new_base, fb_of=None, conflicts=None):
    """判定哪些改名条目最终无法完成（目标位被不让位者永久占用）——rename 冲突判定的唯一入口。

    与 _occupant_split 共用同一判据（D-14）：持有者中只要有 stayer（无目标 / 目标 == 自身，
    含回退项），本条即被挡；只有 mover 不是 blockage——但若该 mover 自己被挡住，它同样不会
    让位，需推到不动点。返回判 skip 的 key 集合（D-5 / D-6 / D-14）。
    """
    conflicts = conflicts or []
    keys = [c["key"] for c in conflicts if c["target"] is not None]
    closed = set()
    changed = True
    while changed:                    # 推到不动点（链式传播）
        changed = False
        for key in keys:
            if key in closed:
                continue
            stayers, movers = _occupant_split(group, disk_base, new_base, key)
            if stayers or any(m in closed for m in movers):
                closed.add(key)
                changed = True
    return closed


class ConflictDecision(object):
    """冲突判定的结果。"""

    __slots__ = ("key", "target", "op", "reason", "conflicts_with")

    def __init__(self, key, target, op, reason=None, conflicts_with=None):
        self.key = key
        self.target = target
        self.op = op
        self.reason = reason
        self.conflicts_with = conflicts_with

    def __repr__(self):
        return "ConflictDecision(%r, %s)" % (self.key, self.op)


class ConflictPlanner(object):
    """extract 与 rename 共用的冲突计划器（决策文档 §5.4）。

    entries: [{"key", "target"(None=本批不写), "exists", "cycle"(可选), "cycleWith"(可选)}]
    两个源坍缩到同一目标时保留第一个（来源顺序稳定），其余跳过。

    v1.8.0：rename=True 时改用 rename 口径——阻碍者恒来自文件系统，冲突一律 target-exists
    （D-6），discard=True 的条目判 OP_WRITE 且 target=None（plan 侧映射为 unchanged）。
    """

    def __init__(self, rename=False):
        self.rename = rename

    def plan(self, entries):
        targets = {}
        for entry in entries:
            if entry["target"] is None:
                continue
            targets.setdefault(entry["target"], []).append(entry["key"])
        decisions = []
        for entry in entries:
            key = entry["key"]
            target = entry["target"]
            if self.rename:
                if entry.get("cycle"):
                    decisions.append(ConflictDecision(key, target, OP_SKIP_CYCLE, E_CYCLE, entry.get("cycleWith")))
                elif target is None and entry.get("discard"):
                    decisions.append(ConflictDecision(key, None, OP_WRITE))
                elif entry.get("exists"):
                    decisions.append(ConflictDecision(key, target, OP_SKIP_EXISTS, E_EXISTS))
                else:
                    decisions.append(ConflictDecision(key, target, OP_WRITE))
                continue
            if target is None:
                if entry.get("exists"):
                    decisions.append(ConflictDecision(key, None, OP_SKIP_EXISTS, E_EXISTS))
                else:
                    decisions.append(ConflictDecision(key, None, OP_WRITE))
                continue
            rivals = [k for k in targets.get(target, []) if k != key]
            if rivals and rivals[0] < key:
                decisions.append(ConflictDecision(key, target, OP_SKIP_DUPLICATE, E_DUPLICATE, rivals[0]))
            elif entry.get("cycle"):
                decisions.append(ConflictDecision(key, target, OP_SKIP_CYCLE, E_CYCLE, entry.get("cycleWith")))
            elif entry.get("exists"):
                decisions.append(ConflictDecision(key, target, OP_SKIP_EXISTS, E_EXISTS))
            else:
                decisions.append(ConflictDecision(key, target, OP_WRITE))
        return decisions


def _blocked_owner(raw, skipped_dirs):
    """raw 的严格祖先中最近的剪枝源下标；无则 None（v1.6.0）。

    **必须在 raw 域匹配**：同 target 不同 raw 的两棵树（如 UTF-8 与 GBK 的同一中文名）
    在 target 域会坍缩成同一个键，导致胜出树的后代被误剪。剪枝源以 raw 祖先段登记。
    用 component tuple 精确匹配，不用字节前缀（`b"GBK"` 会误匹配 `b"GBK2"`）。
    """
    if not skipped_dirs:
        return None
    parts = [c for c in raw.split(b"/") if c not in (b"", b".")]
    for k in range(len(parts) - 1, 0, -1):
        owner = skipped_dirs.get(tuple(parts[:k]))
        if owner is not None:
            return owner
    return None


def _has_blocked_ancestor(raw, blocked):
    """raw 的严格祖先是否落在 blocked 中（v1.6.0 执行期用）。"""
    return _blocked_owner(raw, blocked) is not None


def _dedupe_same_raw_dirs(remain, plan):
    """同 target 且同 raw 的目录条目只留首个参与判定，其余按 process 处理（v1.6.0）。

    同 raw 重复目录是「同一目录被列了两次」，不是冲突。其余条目必须用 setdefault
    语义，避免把 `_judge_entry` 预置的 CAT_FALLBACK 降级为 CAT_PROCESS（E-1）。
    """
    seen = {}
    out = []
    for index, entry, conv in remain:
        if entry.kind != "dir":
            out.append((index, entry, conv))
            continue
        key = (conv.target, entry.raw)
        if key in seen:
            plan.items.setdefault(index, {"category": CAT_PROCESS})
            continue
        seen[key] = index
        out.append((index, entry, conv))
    return out


def _excluded(rel_display, patterns):
    for pat in patterns:
        if fnmatch.fnmatchcase(rel_display, pat):
            return True
    return False


def _count_excluded(root_b, patterns):
    """统计被 --exclude 剪掉的**顶层**条目数（仅用于展示）。"""
    if not patterns:
        return 0
    try:
        entries = list(os.scandir(root_b))
    except OSError:
        return 0
    return sum(1 for e in entries if _excluded(text_of(os.fsencode(e.name)), patterns))


# --------------------------------------------------------------------------
# §7 事件（类别 + 码 + 名字 + 自由文本 + 撞名对象）
# --------------------------------------------------------------------------
class Event(object):
    """一个条目级事件（决策 v1.4 4.1 / 5.3）。文案由报表层按 (category, code) 查 EVENT_TEXT。"""

    __slots__ = ("category", "code", "name", "detail", "conflict_with", "pruned_count",
                 "target", "cycle_members")

    def __init__(self, category, code, name, detail="", conflict_with=None, pruned_count=None,
                 target=None, cycle_members=None):
        self.category = category
        self.code = code
        self.name = name
        self.detail = detail
        self.conflict_with = conflict_with
        self.pruned_count = pruned_count   # v1.6.0：被剪子项数；None = 不输出该键
        self.target = target               # v1.8.0 D-10：目标字节（整条路径 bytes）；None = 不输出
        self.cycle_members = cycle_members # v1.8.0 D-16：环成员（名字对象列表）；None = 不输出

    def to_json(self):
        item = self.name.to_json() if isinstance(self.name, Name) else dict(self.name)
        item["code"] = self.code
        text = EVENT_TEXT.get((self.category, self.code), "")
        item["reason"] = text if not self.detail else (text + "（%s）" % self.detail)
        rival = self.conflict_with
        if rival is not None:
            item["conflictsWith"] = rival.to_json() if isinstance(rival, Name) else dict(rival)
        else:
            item["conflictsWith"] = None
        if self.pruned_count is not None:
            item["prunedCount"] = self.pruned_count
        if self.target is not None:                       # v1.8.0 D-10：目标字节双视图（扁平三键）
            raw = _as_raw(self.target)
            item["targetHex"] = raw.hex()
            item["targetUtf8"] = raw.decode("utf-8", "replace")
            item["targetGbk"] = raw.decode("gbk", "replace")
        if self.cycle_members is not None:                # v1.8.0 D-16
            item["cycleMembers"] = [m.to_json() if isinstance(m, Name) else dict(m) for m in self.cycle_members]
        return item

    def __repr__(self):
        return "Event(%s/%s, %r)" % (self.category, self.code, self.name)


class EventBag(object):
    """按来源顺序保序收集事件，并按类别计数。"""

    def __init__(self):
        self.events = []

    def add(self, event):
        self.events.append(event)
        return event

    def of(self, category):
        return [e for e in self.events if e.category == category]

    def has(self, category, code=None):
        for e in self.events:
            if e.category == category and (code is None or e.code == code):
                return True
        return False

    def counts(self):
        return dict((c, len(self.of(c))) for c in CATEGORIES)


# --------------------------------------------------------------------------
# §8 流程（模板方法）：加载 -> 判定 -> 报表 -> 执行 -> 报表
# --------------------------------------------------------------------------
class Outcome(object):
    """一次 Flow 运行的结果：事件、计数、退出码、JSON 数据。"""

    __slots__ = ("events", "exec_events", "counts", "code", "data", "written", "aborted", "abort_reason", "warnings", "entries", "source_summary", "total")

    def __init__(self):
        self.entries = []
        self.source_summary = {}
        self.total = 0
        self.events = EventBag()
        self.exec_events = EventBag()
        self.counts = {}
        self.code = 0
        self.data = {}
        self.written = 0
        self.aborted = False
        self.abort_reason = None
        self.warnings = []

    def all_events(self):
        return list(self.events.events) + list(self.exec_events.events)

    def tally(self):
        """按类别计数（规划期 + 执行期事件合并）；每次调用现算，不缓存。"""
        return _count_events([self.events, self.exec_events])


def load_entries(source, out):
    """加载阶段（决策 v1.4 4.4 / v1.7.0 D-2）。

    归档来源在构造期已完成逐条加载进度（progress_done），此处不再重复建实例；
    目录来源保持两遍结构：先 count 得分母，再 load 第二遍推进进度。
    """
    if getattr(source, "progress_done", None) is True:
        entries = source.load(None)
        attach_resolved_info(entries)
        return len(getattr(source, "_entries", ())), entries
    total = source.count(None)
    prog = Progress(total, out, label="加载中", static_summary="加载完成 %d 个条目" % total)
    entries = source.load(prog)
    prog.done()
    attach_resolved_info(entries)
    return total, entries


class Flow(object):
    """唯一流程（决策 v1.4 4.1）：所有子命令共用。

    加载 -> 判定 -> 报表 ->（apply 时）执行 -> 报表；每个阶段一个方法，run 只做编排。
    """

    def run(self, source, op, out, apply, defer_header=False):
        """defer_header=True：调用方（cmd_*）已输出过 header，不再重复（v1.7.0 T0）。"""
        outcome = Outcome()
        report = TextReport(out)
        try:
            if not defer_header and not out.json_mode:
                report.header_block(*op.header(apply))
            self._load(source, op, out, outcome, report, apply)
            self._plan(source, op, out, outcome, report, apply)
            outcome.counts = op.counts(outcome.events, None)
            if not apply:
                return outcome
            self._execute(source, op, out, outcome, report)
            return outcome
        finally:
            source.close()

    def _load(self, source, op, out, outcome, report, apply):
        outcome.total, outcome.entries = load_entries(source, out)
        outcome.source_summary = source.summary()

    def _plan(self, source, op, out, outcome, report, apply=False):
        outcome.events = op.plan(outcome.entries, source)
        outcome.warnings = list(op.warnings)
        outcome.code = op.result_code(outcome.events, None)
        outcome.data = op.json_data(source, outcome, applied=False)
        if apply:
            # v1.7.0 D-8：apply 不重复输出 dry-run 的判定汇总；
            # 执行前拦截（不安全路径）仍然生效（D-9）
            if not out.json_mode and op.should_guard:
                self._guard_unsafe(outcome)
            elif out.json_mode and op.should_guard:
                self._guard_unsafe(outcome)
            return
        if out.json_mode:
            # inspect 只读：不安全路径是其报告内容的一部分，不拦截
            if op.should_guard:
                self._guard_unsafe(outcome)
            return
        if op.detail_report(report, source, outcome):
            return
        report.section(*op.summary(source, outcome, False))
        self._event_blocks(report, outcome.events, None)
        # v1.4 时序：计划报表输出后、执行前拒绝整包（不安全路径）
        if op.should_guard:
            self._guard_unsafe(outcome)

    @staticmethod
    def _guard_unsafe(outcome):
        """apply 前拒绝整包：任一来源出现不安全路径即不写任何文件（inspect 不受影响）。"""
        unsafe = [e for e in outcome.events.of(CAT_FAIL) if e.code == E_UNSAFE]
        if unsafe:
            raise ArcError(
                "unsafe-path",
                "包含 %d 个不安全路径（父目录引用 / 绝对路径 / 规范化后越出根目录），已拒绝处理，未写入任何文件" % len(unsafe),
                "该来源可能不可信；先用 `arc inspect` 查看详情",
                status="not-written",
            )

    def _execute(self, source, op, out, outcome, report):
        total = op.todo_count(outcome.entries, outcome.events)
        prog = Progress(total, out, label="处理中", static_summary="处理完成 %d 个条目" % total)
        outcome.exec_events = op.execute(outcome.entries, outcome.events, prog)
        prog.done()
        outcome.written = op.written
        outcome.aborted = op.aborted
        outcome.abort_reason = op.abort_reason
        outcome.counts = op.counts(outcome.events, outcome.exec_events)
        outcome.code = op.result_code(outcome.events, outcome.exec_events)
        outcome.data = op.json_data(source, outcome, applied=True)
        if out.json_mode:
            return
        if not op.detail_report(report, source, outcome):
            report.footer_block(*op.footer(outcome))
            self._event_blocks(report, outcome.events, outcome.exec_events)
        if outcome.aborted:
            report.abort_block(op.processed, outcome.total, outcome.written, outcome.abort_reason)

    def _event_blocks(self, report, events, exec_events):
        """逐条明细只渲染需要人工关注的三类；无需处理（unchanged）是纯计数类，只在汇总行出现。

        v1.5.1：unchanged 的成员没有任何名字要改、也没有原因可解释，若也逐条渲染，
        rename 会把大量纯 ASCII 成员刷成空原因块（明细仅保留在 JSON 的 unchanged[] 中）。
        """
        if exec_events is not None:
            ordered = sorted(events.events + exec_events.events, key=_event_sort_key)   # v1.8.0 D-4
        else:
            ordered = sorted(events.events, key=_event_sort_key)
        for category in (CAT_SKIP, CAT_FALLBACK, CAT_FAIL):
            report.event_block(category, [e for e in ordered if e.category == category])


def result_code(plan_events, exec_events):
    """退出码（决策 v1.4 4.10）：失败/跳过 -> 1；仅回退 -> 2；否则 0。"""
    bags = [plan_events] + ([exec_events] if exec_events is not None else [])
    failed = any(b.has(CAT_FAIL) for b in bags)
    skipped = any(b.has(CAT_SKIP) for b in bags)
    fallback = any(b.has(CAT_FALLBACK) for b in bags)
    return exit_code(failed, skipped, fallback, False)


# --------------------------------------------------------------------------
# §9 操作（每个子命令一个策略对象：只负责目标名怎么算、动作怎么执行）
# --------------------------------------------------------------------------
class Operation(object):
    """操作策略（决策 v1.4 4.3）。流程与报表由 Flow / TextReport 提供，不得在此分叉。"""

    def __init__(self, **kw):
        self.written = 0
        self.aborted = False
        self.abort_reason = None
        self.processed = 0
        self.warnings = []
        self.last_plan = None

    # ---- 报表钩子（文本只来自 EVENT_TEXT 与这里的标题 / kv 标签）----
    def header(self, apply):
        """头部 -> (title, rows)；title 为空表示不输出。"""
        raise NotImplementedError

    def summary(self, source, outcome, apply):
        """判定后的汇总 -> (title, rows)；rows 为 None 表示只输出标题。"""
        return "", None

    def footer(self, outcome):
        """执行后的完成块 -> (title, rows)。"""
        return "", None

    def detail_report(self, report, source, outcome):
        """自行渲染完整报表（返回 True 时 Flow 不再输出通用段）。"""
        return False

    # 是否在 apply 前拒绝含不安全路径的来源（inspect 只读，关闭）
    should_guard = True

    def error_text(self, code, data):
        """失败/回退时的 (error, hint)；默认走通用文案。"""
        return "", ""

    # ---- 业务 ----
    def plan(self, entries, source):
        raise NotImplementedError

    def execute(self, entries, events, progress):
        raise NotImplementedError

    def counts(self, events, exec_events):
        """标准计数键（failed / skipped / fallback / unchanged）；子类覆盖可追加自身键。"""
        c = _count_events([events, exec_events])
        return {"failed": c[CAT_FAIL], "skipped": c[CAT_SKIP],
                "fallback": c[CAT_FALLBACK], "unchanged": c[CAT_UNCHANGED]}

    def result_code(self, events, exec_events):
        return result_code(events, exec_events)

    def todo_count(self, entries, events):
        """执行期进度分母：将被实际写入的条目数（process + 需写盘的回退项）。"""
        plan = self.last_plan
        if plan is None:
            return len(events.of(CAT_PROCESS))
        return sum(1 for item in plan.items.values() if item["category"] == CAT_PROCESS or item.get("process"))

    def json_data(self, source, outcome, applied):
        raise NotImplementedError


def _summary_rows(outcome, keep_hardlink):
    """判定汇总行（extract / rename 共用；差异只在「文件」是否含硬链接）。"""
    kinds = outcome.source_summary["kinds"]
    c = _count_events([outcome.events, outcome.exec_events])
    files = kinds["file"] + kinds["hardlink"] if keep_hardlink else kinds["file"]
    return [
        ("条目", "%d（文件 %d，目录 %d，符号链接 %d）" % (sum(kinds.values()), files, kinds["dir"], kinds["symlink"])),
        ("无需处理", "%d" % c[CAT_UNCHANGED]),
        ("跳过项", "%d" % c[CAT_SKIP]),
        ("回退项", "%d" % c[CAT_FALLBACK]),
    ]


def _footer_rows(outcome, written, verb, dup, dirs=None, pruned=None, fallback=True):
    """完成块（extract / rename 共用；rename 多一行「无需处理」）。

    v1.7.0：extract 追加「目录」行（执行期实时计数）与「剪枝子树」行（仅 > 0）；
    「跳过」统一为「跳过项」，与判定汇总一致。
    """
    c = _count_events([outcome.events, outcome.exec_events])
    rows = [(verb, "%d" % written)]
    if dirs is not None:
        rows.append(("目录", "%d" % dirs))
    if pruned:
        rows.append(("剪枝子树", "%d" % pruned))
    rows.append(("失败", "%d" % c[CAT_FAIL]))
    if dup:
        rows.append(("无需处理", "%d" % c[CAT_UNCHANGED]))
    rows.append(("跳过项", "%d" % c[CAT_SKIP]))
    if fallback:                                   # v1.8.0 D-1：extract 的回退项已含在「已写入 / 目录」中，不单列
        rows.append(("回退项", "%d" % c[CAT_FALLBACK]))
    return rows


def _event_sort_key(event):
    """事件排序键（v1.8.0 D-4）：合并 plan 与 exec 事件后按 name.raw 排序，与来源顺序无关。"""
    name = event.name
    raw = name.raw if isinstance(name, Name) else bytes.fromhex(name["rawHex"])
    return (raw, event.category or "", event.code or "")



def _sorted_json(outcome, category):
    """JSON 清单（v1.8.0 D-4）：plan + exec 合并后按 name.raw 排序，与来源顺序无关。"""
    merged = outcome.events.events + outcome.exec_events.events
    return [e.to_json() for e in sorted(merged, key=_event_sort_key) if e.category == category]


def _count_events(bags):
    counts = dict((c, 0) for c in CATEGORIES)
    for bag in bags:
        if bag is None:
            continue
        for c in CATEGORIES:
            counts[c] += len(bag.of(c))
    return counts


class _Plan(object):
    """operation 的判定结果：每条目的处理去向 + 执行所需数据。"""

    __slots__ = ("items", "meta")

    def __init__(self):
        self.items = {}   # key(index) -> dict(category, code, target, fallbacks, ...)
        self.meta = {}    # 执行层所需（如 link_to 表）



class ExtractOp(Operation):
    """解压：目标 = dest/转码后路径；动作 = 写入文件/目录/链接（决策 v1.4 4.3）。"""

    def __init__(self, dest, to_encoding, from_encoding=None):
        Operation.__init__(self)
        self.dest = dest
        self.to_encoding = to_encoding
        self.from_encoding = from_encoding
        self.converter = Converter(to_encoding, from_encoding)
        self.dest_b = os.fsencode(dest)
        self.created_dest = False
        self._dir_attrs = []
        self._blocked = None        # v1.6.0：执行期阻塞预扫缓存（prepare_execute 填充）
        self.written_dirs = 0       # v1.6.0：成功建成的目录数（不写入 JSON）

    # ---- 报表 ----
    def header(self, apply):
        note = "（--from-encoding %s）" % self.from_encoding if self.from_encoding else "（未指定 --from-encoding：DUAL/UNKNOWN 原样保留）"
        return (
            "解压（--apply）" if apply else "解压计划（dry-run；加 --apply 才写盘）",
            [("目标目录", self.dest), ("目标编码", "%s%s" % (self.to_encoding, note))],
        )

    def summary(self, source, outcome, apply):
        return "", _summary_rows(outcome, keep_hardlink=True)

    def footer(self, outcome):
        return ("解压中止" if outcome.aborted else "解压完成"), _footer_rows(
            outcome, self.written, "已写入", dup=False,
            dirs=self.written_dirs, pruned=self._count_pruned(), fallback=False)

    def counts(self, events, exec_events):
        """v1.6.0：新增 process / pruned（failed 由基类提供）。"""
        return dict(Operation.counts(self, events, exec_events), written=self.written,
                    process=self._count_process(), pruned=self._count_pruned())

    def _count_process(self):
        plan = self.last_plan
        if plan is None:
            return 0
        return sum(1 for item in plan.items.values()
                   if item["category"] == CAT_PROCESS or item.get("process"))

    def _count_pruned(self):
        plan = self.last_plan
        if plan is None:
            return 0
        return sum(item.get("pruned_count") or 0 for item in plan.items.values())

    # ---- 判定（纯：不写盘，只 lstat 预判目标是否存在）----
    def plan(self, entries, source):
        """返回 EventBag；每条目恰好归入一类（决策 v1.4 4.6）。"""
        if getattr(source, "empty", False):
            raise ArcError(
                "archive-invalid",
                "归档没有任何成员（空归档或已截断）: %s" % source.path,
                "先用 `arc inspect` 确认；截断的归档请重新获取",
                status="none",
            )
        plan = _Plan()
        plan.meta["link_to"] = {}
        plan.meta["convs"] = {}
        plan.meta["entries"] = entries
        convs = []  # [(index, entry, conv)]：进入冲突判定的条目
        for index, entry in enumerate(entries):
            item = self._judge_entry(index, entry, plan)
            if item is None:
                convs.append((index, entry, plan.meta["convs"][index]))
        self._judge_conflicts(convs, plan)
        pruned_keys = set(p[0] for p in plan.meta["pruned"])
        bag = EventBag()
        for index, entry in enumerate(entries):
            if index in pruned_keys:
                continue  # v1.6.0：被剪成员不产生事件，数量记在剪枝源事件的 pruned_count 上
            item = plan.items[index]
            if item["category"] == CAT_PROCESS:
                bag.add(Event(CAT_PROCESS, None, entry.name))
            else:
                bag.add(Event(item["category"], item["code"], entry.name, item.get("detail", ""),
                              item.get("conflict_with"), pruned_count=item.get("pruned_count"),
                              target=item.get("target")))   # v1.8.0 D-10：extract 侧目标字节
        self.last_plan = plan
        return bag

    def _judge_entry(self, index, entry, plan):
        """单条目判定（不涉及冲突）。返回 None = 需要进入冲突判定；返回 item = 已定类。"""
        reason = unsafe_reason(entry.raw)
        if reason is not None:
            plan.items[index] = {"category": CAT_FAIL, "code": E_UNSAFE, "detail": reason}
            return plan.items[index]
        conv = self.converter.convert(entry.name)
        plan.meta.setdefault("convs", {})[index] = conv
        if conv.target is None:
            plan.items[index] = {"category": CAT_FAIL, "code": E_EMPTY_TARGET, "detail": "normalized-empty"}
            return plan.items[index]
        plan.meta["link_to"][entry.raw] = conv.target
        if entry.kind == "special":
            plan.meta["link_to"][entry.raw] = None
            plan.items[index] = {"category": CAT_SKIP, "code": E_SPECIAL, "detail": "typeflag=%r" % entry.handle.type}
            return plan.items[index]
        if conv.fallbacks:
            # 回退项：整条名字原样保留，但仍然要写盘（决策 v1.4 4.6 / v1.3）
            plan.items[index] = {"category": CAT_FALLBACK, "code": conv.fallbacks[0].code, "process": True}
        return None

    def _judge_conflicts(self, convs, plan):
        """按规范化 target 深度分层推进的冲突判定（v1.6.0：父目录剪枝）。

        第 d 层全部判定完后才进入 d+1 层：被 skip 的目录成为剪枝源，其整棵子树不再参与判定、
        不产生事件，只把数量累加到剪枝源事件的 pruned_count 上。
        """
        skipped_dirs = plan.meta.setdefault("skipped_dirs", {})   # component tuple -> owner index
        pruned = plan.meta.setdefault("pruned", [])               # [(index, owner index)]
        layers = {}
        for item in convs:
            layers.setdefault(item[2].target.count(b"/"), []).append(item)

        for depth in sorted(layers):
            layer = layers[depth]
            remain = []
            for index, entry, conv in layer:
                owner = _blocked_owner(entry.raw, skipped_dirs)
                if owner is None:
                    remain.append((index, entry, conv))
                else:
                    pruned.append((index, owner))
                    raw = entry.raw
                    if raw in plan.meta["link_to"]:
                        plan.meta["link_to"][raw] = None   # E-2：被剪成员不得成为硬链接源
            if not remain:
                continue
            remain = _dedupe_same_raw_dirs(remain, plan)
            conflicts = []
            for index, entry, conv in remain:
                exists = False
                if entry.kind not in ("dir", "special"):
                    exists = _target_taken(self.dest_b, conv.target)
                conflicts.append({"key": index, "target": conv.target, "exists": exists})
            name_of = dict((c[0], c[1].name) for c in remain)
            kind_of = dict((c[0], c[1].kind) for c in remain)
            for decision in ConflictPlanner().plan(conflicts):
                current = plan.items.get(decision.key)
                if decision.op == OP_WRITE:
                    if current is None:
                        plan.items[decision.key] = {"category": CAT_PROCESS}
                    continue
                rival = name_of.get(decision.conflicts_with)
                plan.items[decision.key] = {
                    "category": CAT_SKIP, "code": decision.reason, "conflict_with": rival,
                    "pruned_count": 0,
                    "target": decision.target,   # v1.8.0 D-10：转码后的整条目标路径
                }
                plan.items[decision.key].pop("process", None)
                raw = name_of[decision.key].raw
                if raw in plan.meta["link_to"]:
                    plan.meta["link_to"][raw] = None
                if kind_of[decision.key] == "dir":
                    _parts = [c for c in name_of[decision.key].raw.split(b"/") if c not in (b"", b".")]
                    skipped_dirs[tuple(_parts)] = decision.key
            for index, _entry, _conv in remain:
                plan.items.setdefault(index, {"category": CAT_PROCESS})

        for index, owner in pruned:
            plan.items[owner]["pruned_count"] = plan.items[owner].get("pruned_count", 0) + 1

    # ---- 执行（apply）----
    def prepare_execute(self, entries):
        """v1.6.0：执行期阻塞预扫（幂等）。由 todo_count 与 execute 共用，保证只扫一次。"""
        if self._blocked is None:
            self._blocked = self._prescan_blocked(entries)
        return self._blocked

    def _prescan_blocked(self, entries):
        """dest 下已被**普通文件**占住的目录 target -> 条目下标（v1.6.0 / D-1b）。

        只认 S_ISREG：符号链接仍交给 walk_path_is_plain 的既有分支（保持 1.5.1 语义）。
        """
        plan = self.last_plan
        blocked = {}
        if plan is None:
            return blocked
        for index, entry in enumerate(entries):
            if entry.kind != "dir":
                continue
            item = plan.items.get(index)
            if item is None or not (item["category"] == CAT_PROCESS or item.get("process")):
                continue
            st = lstat_or_none(join_b(self.dest_b, plan.meta["convs"][index].target))
            if st is not None and stat.S_ISREG(st.st_mode):
                _p = [c for c in entry.raw.split(b"/") if c not in (b"", b".")]
                blocked[tuple(_p)] = index
        return blocked

    def _writable_index(self, entries):
        """参与写盘的条目下标集合（process + 需写盘的回退项），排除被剪与被阻塞后代。"""
        plan = self.last_plan
        pruned_keys = set(p[0] for p in plan.meta["pruned"])
        blocked = self._blocked or {}
        out = set()
        for index, item in plan.items.items():
            if index in pruned_keys:
                continue
            if not (item["category"] == CAT_PROCESS or item.get("process")):
                continue
            if _has_blocked_ancestor(entries[index].raw, blocked):
                continue   # 严格祖先被阻塞：不写不报；被阻塞目录自身仍参与（产出 E_NOT_DIR）
            out.add(index)
        return out

    def todo_count(self, entries, events):
        """v1.6.0：覆盖基类，分母排除被剪成员与被阻塞目录的严格后代。"""
        plan = self.last_plan
        if plan is None:
            return len(events.of(CAT_PROCESS))
        self.prepare_execute(entries)
        return len(self._writable_index(entries))

    def execute(self, entries, events, progress):
        """五轮写盘（目录 -> 文件 -> 符号链接 -> 硬链接 -> 特殊）；只写进度，不输出逐条结果。"""
        plan = self.last_plan
        link_to = plan.meta["link_to"]
        out_bag = EventBag()
        dest_b = self.dest_b
        if not os.path.isdir(dest_b):
            try:
                os.makedirs(dest_b, exist_ok=True)
                self.created_dest = True
            except OSError as exc:
                raise ArcError("dest-unwritable", "无法创建目标目录 %s: %s" % (self.dest, exc), "检查路径与权限", status="not-written")
        processed = done = 0
        self.prepare_execute(entries)
        writable = self._writable_index(entries)
        blocked = self._blocked or {}
        deferred_prune = {}   # 被阻塞目录 -> 计入的后代数（写盘结束后同步到事件）
        # v1.6.0：被阻塞目录的严格后代不写不报，数量计入该目录事件的 pruned_count
        if blocked:
            pruned_keys = set(p[0] for p in plan.meta["pruned"])
            by_raw = dict((e.name.raw, e) for e in events.events if isinstance(e.name, Name))
            exec_by_raw = dict((e.name.raw, e) for e in out_bag.events if isinstance(e.name, Name))
            for index, item in plan.items.items():
                if index not in blocked.values():
                    continue
                n = 0
                for j in range(len(entries)):
                    if j in pruned_keys or j == index:
                        continue
                    if _has_blocked_ancestor(entries[j].raw, blocked):
                        n += 1
                if not n:
                    continue
                item["pruned_count"] = (item.get("pruned_count") or 0) + n
                deferred_prune[index] = item["pruned_count"]
        # 按 KIND_ORDER 分轮：目录先建，链接后补，保证父目录存在
        todo = [(i, e) for kind in KIND_ORDER for i, e in enumerate(entries)
                if e.kind == kind and i in writable]
        try:
            for index, entry in todo:
                if self.aborted:
                    break
                processed += 1
                rel = plan.meta["convs"][index].target
                target = join_b(dest_b, rel)
                try:
                    if not walk_path_is_plain(dest_b, rel):
                        raise MemberAbort(E_UNSAFE, "目标路径中的上级目录是符号链接，拒绝写入以免逃出目标目录: %s" % entry.name.view().utf8)
                    got = self._write_one(entry, target, link_to, out_bag)
                except MemberSkip as exc:
                    out_bag.add(Event(CAT_SKIP, exc.code, entry.name, exc.message))
                    continue
                except OSError as exc:
                    if entry.kind == "file":
                        self._discard(target, entry.name)
                    out_bag.add(Event(CAT_FAIL, E_IO, entry.name, _os_detail(exc)))
                    self._abort(E_IO, exc)
                    break
                except MemberAbort as exc:
                    out_bag.add(Event(CAT_FAIL, exc.code, entry.name, exc.message))
                    self._abort(exc.code, exc.message)
                    break
                finally:
                    # v1.7.0 D-3：每条都推进（成功 / 跳过 / 失败），分母与分子同源
                    done += 1
                    progress.update(done)
                if got == "dir":
                    self._dir_attrs.append((target, entry))
                    self.written_dirs += 1
                elif got != "special":
                    self.written += 1
            for target, entry in reversed(self._dir_attrs):
                try:
                    os.chmod(target, entry.mode & 0o7777)
                    os.utime(target, (entry.mtime, entry.mtime))
                except OSError:
                    self.warnings.append(dict(Name(os.fsencode(target[len(dest_b):])).to_json(), reason="dir-attrs"))
        except Exception:
            if self.created_dest and self.written == 0:
                shutil.rmtree(dest_b, ignore_errors=True)
            raise
        if self.created_dest and out_bag.has(CAT_FAIL) and self.written == 0:
            try:
                os.rmdir(dest_b)
            except OSError:
                self.warnings.append({"rawHex": dest_b.hex(), "utf8": dest_b.decode("utf-8", "replace"), "gbk": dest_b.decode("gbk", "replace"), "reason": "rmdir-failed"})
        if deferred_prune:
            plan_ev = dict((e.name.raw, e) for e in events.events if isinstance(e.name, Name))
            exec_ev = dict((e.name.raw, e) for e in out_bag.events if isinstance(e.name, Name))
            for index, n in deferred_prune.items():
                raw = entries[index].raw
                ev = exec_ev.get(raw) or plan_ev.get(raw)   # 执行期事件优先（E_NOT_DIR 在此）
                if ev is not None:
                    ev.pruned_count = n
        self.processed = processed
        return out_bag

    def _abort(self, code, detail):
        self.aborted = True
        self.abort_reason = "%s: %s" % (code, detail)

    def _discard(self, target, name):
        """文件写入中途失败时删除半成品；失败本身只记警告。"""
        if lstat_or_none(target) is None:
            return
        try:
            os.remove(target)
        except OSError:
            self.warnings.append(dict(name.to_json(), reason="remove-failed"))

    def _write_one(self, entry, target, link_to, out_bag):
        """写一个条目。只影响本条目 -> MemberSkip；环境级问题 -> MemberAbort / OSError。"""
        m = entry.handle
        name = entry.name
        ensure_parent(target)
        if entry.kind == "dir":
            existing = lstat_or_none(target)
            if existing is None:
                os.mkdir(target)
            elif stat.S_ISLNK(existing.st_mode) or not stat.S_ISDIR(existing.st_mode):
                raise MemberSkip(E_NOT_DIR, "目标位置已被非目录占用: %s" % name.view().utf8)
            return "dir"
        if entry.kind != "special" and lstat_or_none(target) is not None:
            raise MemberSkip(E_EXISTS, "目标已存在，不覆盖: %s" % name.view().utf8)
        if entry.kind == "file":
            src = m.tf.extractfile(m.info) if m.tf is not None else None
            if src is None:
                raise MemberAbort(E_COLLECT_FAILED, "无法读取成员内容: %s" % name.view().utf8)
            with open(target, "xb") as fout:
                shutil.copyfileobj(src, fout, _CHUNK)
            src.close()
            try:
                os.chmod(target, m.mode & 0o7777)
                os.utime(target, (m.mtime, m.mtime))
            except OSError:
                self.warnings.append(dict(name.to_json(), reason="file-attrs"))
            return "file"
        if entry.kind == "symlink":
            tgt, fb = self.converter.convert_link(m.link_raw)
            if fb is not None:
                out_bag.add(Event(CAT_FALLBACK, fb.code, name))
            os.symlink(tgt, target)
            return "symlink"
        if entry.kind == "hardlink":
            if m.link_raw not in link_to:
                raise MemberSkip(E_LINK_MISSING, "硬链接目标不在归档中: %s" % name.view().utf8)
            src_rel = link_to[m.link_raw]
            if src_rel is None:
                raise MemberSkip(E_LINK_SKIPPED, "硬链接目标未解出（已被跳过）: %s" % name.view().utf8)
            os.link(join_b(self.dest_b, src_rel), target)
            return "hardlink"
        return "special"


    # ---- JSON ----
    def json_data(self, source, outcome, applied):
        c = _count_events([outcome.events, outcome.exec_events])
        dist = count_members([e.name for e in outcome.entries])
        counts = {
            "members": outcome.total,
            "fallback": c[CAT_FALLBACK],
            "skipped": c[CAT_SKIP],
            "unchanged": c[CAT_UNCHANGED],
            "written": self.written,
            "failed": c[CAT_FAIL],
            "pruned": self._count_pruned(),
        }
        if not applied:
            # v1.6.0：process 只在 dry-run 有意义；apply 后由 written / skipped / failed 取代
            counts["process"] = self._count_process()
        return {
            "applied": applied,
            "dest": self.dest,
            "toEncoding": self.to_encoding,
            "fromEncoding": self.from_encoding,
            "counts": counts,
            "distributionUnit": "member",
            "distribution": dist,
            "fallback": _sorted_json(outcome, CAT_FALLBACK),
            "skipped": _sorted_json(outcome, CAT_SKIP),
            "unchanged": _sorted_json(outcome, CAT_UNCHANGED),
            "failed": _sorted_json(outcome, CAT_FAIL),
            "warnings": outcome.warnings,
        }


def _target_taken(dest_b, rel_b):
    """dest/rel 是否已被占用：目标目录不存在时必然未占用；非 POSIX 无法按字节拼接，一律视为未占用。"""
    try:
        if not os.path.isdir(dest_b):
            return False
    except OSError:
        return False
    if os.name != "posix":
        return False
    return lstat_or_none(join_b(dest_b, rel_b)) is not None


def _split_parent(raw):
    """整条路径 bytes -> (父目录 bytes, basename bytes|None)。不依赖 Name.parent。"""
    parts = [p for p in raw.split(b"/") if p not in (b"", b".")]
    return b"/".join(parts[:-1]), (parts[-1] if parts else None)


def _event_target(raw, base):
    """rename 事件的「目标字节」：target = 原条目的父目录 + 目标 basename（根级不带前导 '/'）。"""
    if base is None:
        return None
    parent, _ = _split_parent(raw)
    return base if not parent else parent + b"/" + base


def _find_cycles(nodes, deps):
    """DFS 三色找环（v1.8.0 D-15）；nodes 为下标列表、deps 为 {node: set(node)}。

    仅对 Kahn 残余节点调用。返回 {node: [环成员，从该成员起按依赖方向]}。
    """
    WHITE, GRAY, BLACK = 0, 1, 2
    order = list(nodes)
    color = dict((n, WHITE) for n in order)
    out = {}

    def dfs(n, path):
        color[n] = GRAY
        path.append(n)
        for m in order:
            if m not in deps.get(n, ()) or color.get(m) is None:
                continue
            if color[m] == GRAY:
                ring = path[path.index(m):]
                for x in ring:
                    i = ring.index(x)
                    out.setdefault(x, ring[i:] + ring[:i])
            elif color[m] == WHITE:
                dfs(m, path)
        path.pop()
        color[n] = BLACK

    for n in order:
        if color[n] == WHITE:
            dfs(n, [])
    return out


class MoveNode(object):
    """改动树节点（v1.7.0）：orig_name / new_name 为 basename bytes；name 为原始 Name。"""

    __slots__ = ("orig_name", "new_name", "processed", "name", "children")

    def __init__(self, orig_name, new_name, processed, name, children):
        self.orig_name = orig_name
        self.new_name = new_name
        self.processed = processed
        self.name = name
        self.children = children

    def __repr__(self):
        return "MoveNode(%r -> %r%s)" % (self.orig_name, self.new_name, ", processed" if self.processed else "")


def _prune_node(node):
    """自底向上剪除「自身不动作且无 processed 后代」的节点；返回是否保留。"""
    node.children = [c for c in node.children if _prune_node(c)]
    node.children.sort(key=lambda c: c.orig_name)
    return node.processed or bool(node.children)


class RenameOp(Operation):
    """改名：目标 = 同一目录下转码后的 basename；动作 = os.rename（决策 v1.4 4.3）。"""

    def __init__(self, root, to_encoding, from_encoding=None):
        Operation.__init__(self)
        self.root = root
        self.root_b = os.fsencode(root)
        self.to_encoding = to_encoding
        self.from_encoding = from_encoding
        self.converter = Converter(to_encoding, from_encoding)
        # v1.7.0：改动树（_ensure_tree 幂等构建）
        self._tree = None
        self._processed = 0
        self._stop = False
        self.failed_ids = set()     # v1.8.0：本次执行中改名失败的节点 id（诊断用，不参与 Kahn 条件）

    # ---- 报表 ----
    def _enc_note(self):
        if self.from_encoding:
            return "（--from-encoding %s）" % self.from_encoding
        return "（未指定 --from-encoding：DUAL/UNKNOWN 原样保留）"

    def header(self, apply):
        return (
            "改名（--apply）" if apply else "改名计划（dry-run；加 --apply 才改名）",
            [("目标目录", self.root), ("目标编码", "%s%s" % (self.to_encoding, self._enc_note()))],
        )

    def summary(self, source, outcome, apply):
        return "", _summary_rows(outcome, keep_hardlink=False)

    def footer(self, outcome):
        return "改名完成", _footer_rows(outcome, self.written, "已改名", dup=True)

    def counts(self, events, exec_events):
        return dict(Operation.counts(self, events, exec_events), renamed=self.written)


    def plan(self, entries, source):
        """每条目归入一类：process / unchanged / skip / fallback（v1.8.0 D-5 / D-6 / D-10）。

        占位判定：同目录中「当前磁盘名 == 本条目标名」的条目分两类——自身不让位者（unchanged /
        回退）直接使本条 skip；计划会让位者则允许本条 process（执行层 Kahn 保证顺序），
        但若该「会让位者」本身被挡住，由 _propagate_blocked 推到不动点后同样判 skip。

        回退项（DUAL 未给 --from-encoding / UNKNOWN / encode-failed）在 rename 中的「回退」即
        「不处理」：目标就是自己的当前名，它既不让位、也不需要被让位，因此不参与占位判定——
        它永远不是被挡的一方，在 _occupant_split 里自然落入 stayers。
        """
        new_of = {}
        fb_of = {}
        for index, entry in enumerate(entries):
            # 来源侧的解析结果优先（Source.iter_entries 产出 (entry, NameInfo)，与 extract 同源）；
            # 不得在 plan 内按位置二次 iter_entries——那会与 entries 错位。
            new_of[index], fb = self.converter.convert_rel(
                entry.name, resolved_info(entry.name, self.from_encoding))
            fb_of[index] = None if fb is None else fb.code
        by_dir = {}
        for index, entry in enumerate(entries):
            by_dir.setdefault(entry.name.parent, []).append(index)
        items = {}
        for parent in sorted(by_dir):
            group = sorted(by_dir[parent], key=lambda i: entries[i].raw)
            # 目标 = 同目录下转码后的 basename
            tgt_of = {}
            for i in group:
                raw_new = new_of[i]
                if raw_new is not None:
                    cut = raw_new.rfind(b"/")
                    if cut >= 0:
                        raw_new = raw_new[cut + 1:]
                tgt_of[i] = raw_new
            disk = lambda j: raw_basename(entries[j].raw)
            new = lambda j: tgt_of[j]
            conflicts = []
            for i in group:
                if tgt_of[i] is None:
                    conflicts.append({"key": i, "target": None})        # 保留原「坍缩为空」语义
                    continue
                if raw_basename(tgt_of[i]) == disk(i):
                    # 目标 == 当前名：不动作（unchanged / 回退项）。
                    continue
                stayers, _movers = _occupant_split(group, disk, new, i)
                conflicts.append({"key": i, "target": tgt_of[i], "exists": bool(stayers),
                                  "cycle": False, "discard": False})
            closed = _propagate_blocked(group, disk, new, fb_of, conflicts)
            for c in conflicts:
                if c["key"] in closed:
                    c["exists"] = True
            for i in group:                       # 原名即目标 → unchanged / 回退项（不进 conflicts）
                if tgt_of[i] is not None and raw_basename(tgt_of[i]) == disk(i):
                    if fb_of[i] is not None:      # 回退项 = 不处理（目标即原名，无写盘动作）
                        items[i] = {"category": CAT_FALLBACK, "code": fb_of[i],
                                    "new_name": tgt_of[i], "target": tgt_of[i],
                                    "process": False}
                    else:
                        items[i] = {"category": CAT_UNCHANGED, "target": tgt_of[i]}
            for decision in ConflictPlanner(rename=True).plan(conflicts):
                i = decision.key
                if fb_of[i] is not None:
                    # 目标 != 当前名却仍回退（如整条路径被判 DUAL）：名字原样保留 = 不处理
                    items[i] = {"category": CAT_FALLBACK, "code": fb_of[i], "new_name": tgt_of[i],
                                "target": tgt_of[i], "process": False}
                elif decision.op == OP_SKIP_EXISTS:
                    # D-9 / D-11：阻碍者来自文件系统，无「同源撞名对象」，只展示目标字节
                    items[i] = {"category": CAT_SKIP, "code": E_EXISTS, "target": tgt_of[i]}
                else:
                    # 环只由执行层产出（Kahn 残余）；plan 侧的 O_WRITE 一律 process
                    items[i] = {"category": CAT_PROCESS, "new_name": tgt_of[i], "target": tgt_of[i]}
        plan = _Plan()
        plan.items = items
        plan.meta["entries"] = entries
        bag = EventBag()
        for index, entry in enumerate(entries):
            item = items[index]
            bag.add(Event(item["category"], item.get("code"), entry.name, item.get("detail", ""),
                          target=_event_target(entry.raw, item.get("target"))))
        self.last_plan = plan
        return bag
    def _ensure_tree(self, entries):
        """构建只收录「需要修改的条目及其承载祖先」的树；幂等，返回 processed 节点数。

        - processed=True ：该条目自身需要改名；
        - processed=False：透传节点（无需处理 / 跳过 / 回退），自身不动，仅承载子项
          （回退项照常写盘、但名字不转码，因此在树中同样是透传节点）；
        - 自身不动作且无 processed 后代的节点被剪除。
        """
        if self._tree is not None:
            return self._processed
        root = MoveNode(b"", b"", False, None, [])
        by_path = {b"": root}
        count = 0
        for index, entry in enumerate(entries):
            parts = [p for p in entry.raw.split(b"/") if p not in (b"", b".")]
            if not parts:
                continue
            parent, acc = root, b""
            for part in parts[:-1]:
                acc = part if not acc else acc + b"/" + part
                node = by_path.get(acc)
                if node is None:
                    node = MoveNode(part, part, False, None, [])
                    by_path[acc] = node
                    parent.children.append(node)
                parent = node
            item = self.last_plan.items.get(index) or {"category": CAT_UNCHANGED}
            leaf = MoveNode(parts[-1], parts[-1], False, entry.name, [])
            if item["category"] == CAT_PROCESS:
                leaf.new_name = item["new_name"]
                leaf.processed = True
                count += 1
            parent.children.append(leaf)
            # 目录条目登记自身路径，其子项挂到同一节点（避免目录被改名两次）
            by_path.setdefault(b"/".join(parts), leaf)
        root.children = [c for c in root.children if _prune_node(c)]
        self._tree = root
        self._processed = count
        return count

    def todo_count(self, entries, events):
        """v1.7.0：分母 = 树上 processed 节点数（与执行动作同源）。"""
        if self.last_plan is None:
            return 0
        return self._ensure_tree(entries)

    def _rename_one(self, node, parent_parts, out_bag):
        src = b"/".join(parent_parts + [node.orig_name])
        dst = b"/".join(parent_parts + [node.new_name])
        try:
            target = join_b(self.root_b, dst)
            existing = lstat_or_none(target)
            if existing is not None:
                # v1.1 容错：目标是一个空目录（同名但不同字节的目录项）时先删除再改名
                if stat.S_ISDIR(existing.st_mode) and not os.listdir(target):
                    os.rmdir(target)
                else:
                    raise OSError(errno.EEXIST, "目标已存在")
            os.rename(join_b(self.root_b, src), target)
            self.written += 1
            return True
        except OSError as exc:
            out_bag.add(Event(CAT_FAIL, E_IO, node.name, _os_detail(exc)))
            return False

    def _try_rename(self, node, parent_parts, out_bag, done, progress):
        """改一个节点并推进进度：成功 / 失败都计一次尝试（v1.8.0 D-18）。返回是否成功。

        失败不置 _stop / aborted（与 v1.7.0「失败继续」一致）；等待它的兄弟已在 visited 中
        出队，其目标位仍被失败节点占着，会由 _rename_one 的 lstat 兜底再报一条 io-error。
        """
        ok = self._rename_one(node, parent_parts, out_bag)
        if not ok:
            self.failed_ids.add(id(node))
        done[0] += 1
        progress.update(done[0])
        return ok

    def _salvage(self, node, node_parts, out_bag, done, progress):
        """环残余子树的「尽力修补」：先子树后自身（v1.8.0 D-15 防御分支）。"""
        child_parts = node_parts + [node.orig_name]
        for child in node.children:
            self._salvage(child, child_parts, out_bag, done, progress)
        if node.processed and not self._stop:
            self._try_rename(node, node_parts, out_bag, done, progress)

    def execute(self, entries, events, progress):
        """v1.7.0：递归改动树——先处理整棵子树，再改本节点（「子全改完再改父」）。"""
        self._ensure_tree(entries)
        self._stop = False
        out_bag = EventBag()
        done = [0]

        def visit(node, parent_parts):
            run_children(node, parent_parts + [node.orig_name])   # 子树先于本节点（D-17 前提）
            if node.processed and not self._stop:
                self._try_rename(node, parent_parts, out_bag, done, progress)

        def run_children(parent, child_parts):
            """Kahn 拓扑（v1.8.0 D-12）：队列含全部子节点（含透传），按 orig_name 升序出队。

            依赖 = 「我的目标名 == 某个会改名的 processed 兄弟的当前名」（D-13：现算，不存字段）。
            """
            kids = parent.children                  # _prune_node 已按 orig_name 升序
            n = len(kids)
            by_orig = {}
            for j, k in enumerate(kids):
                if k.processed and k.new_name != k.orig_name:
                    by_orig.setdefault(k.orig_name, []).append(j)
            deps = {}
            for j, k in enumerate(kids):
                deps[j] = set(by_orig.get(k.new_name, ())) - {j} if k.processed else set()
            visited = set()
            while not self._stop:
                ready = [j for j in range(n) if j not in visited and deps[j] <= visited]
                if not ready:
                    break
                for j in ready:
                    if self._stop:
                        return
                    visit(kids[j], child_parts)
                    visited.add(j)
            if self._stop:
                return
            left = [j for j in range(n) if j not in visited]
            if left:
                # v1.8.0 D-15 / D-16：Kahn 无解（ready 为空）即存在依赖环。环内成员用 DFS 三色找出并
                # 逐条报告（cycle_members 只含本环成员）；仅被环卡住者标 blocked-by-cycle；
                # 两类节点自身不动，其子树按原始路径顺序尽力修补（_salvage）；环不可达，属防御分支。
                residual = set(j for j in left if kids[j].processed)
                sub_deps = dict((j, deps[j] & residual) for j in residual)
                ring_of = _find_cycles(sorted(residual), sub_deps)
                for j in sorted(residual):
                    node = kids[j]
                    if not node.processed or self._stop:
                        continue
                    members = ring_of.get(j)
                    if members:
                        out_bag.add(Event(CAT_SKIP, E_CYCLE, node.name,
                                          cycle_members=[kids[m].name for m in members]))
                    else:
                        out_bag.add(Event(CAT_SKIP, E_CYCLE, node.name, detail="blocked-by-cycle"))
                    done[0] += 1
                    progress.update(done[0])
                    for child in node.children:
                        self._salvage(child, child_parts + [node.orig_name], out_bag, done, progress)
                return

        self.failed_ids = set()
        try:
            run_children(self._tree, [])
        except KeyboardInterrupt:
            self._stop = True
            self.aborted = True
            self.abort_reason = "interrupted"
            self.processed = done[0]
            raise
        self.processed = done[0]
        return out_bag


    # ---- JSON ----
    def json_data(self, source, outcome, applied):
        c = _count_events([outcome.events, outcome.exec_events])
        return {
            "applied": applied,
            "dir": self.root,
            "toEncoding": self.to_encoding,
            "fromEncoding": self.from_encoding,
            "counts": {
                "renamed": self.written,
                "failed": c[CAT_FAIL],
                "unchanged": c[CAT_UNCHANGED],
                "skipped": c[CAT_SKIP],
                "fallback": c[CAT_FALLBACK],
            },
            "renamed": [],
            "unchanged": _sorted_json(outcome, CAT_UNCHANGED),
            "skipped": _sorted_json(outcome, CAT_SKIP),
            "fallback": _sorted_json(outcome, CAT_FALLBACK),
            "failed": _sorted_json(outcome, CAT_FAIL),
        }





class PackOp(Operation):
    """打包：目标 = 新归档条目；动作 = 写 tar（决策 v1.4 4.3 / 4.9，行为不变）。"""

    def __init__(self, archive, pax, from_encoding=None, excludes=None):
        Operation.__init__(self)
        self.archive = archive
        self.pax = pax
        self.from_encoding = from_encoding
        self.excludes = list(excludes or [])
        self.encoded = []
        self.source_root = None

    def header(self, apply):
        rows = [("归档", self.archive)]
        if apply:
            rows.append(("PAX", "on" if self.pax else "off"))
        return ("打包完成" if apply else "打包计划（dry-run；加 --apply 才写文件）"), rows

    def summary(self, source, outcome, apply):
        counts = _count_events([outcome.events, outcome.exec_events])
        return self.header(apply)[0], [
            ("条目", "%d（PAX %s）" % (outcome.source_summary["entryCount"] + (0 if self.pax else 1), "on" if self.pax else "off")),
            ("排除", "%d" % _count_excluded(source.root_b, self.excludes)),
            ("跳过项", "%d" % counts[CAT_SKIP]),
        ]

    def footer(self, outcome):
        c = _count_events([outcome.events, outcome.exec_events])
        return "打包完成", [("已写入", "%d" % self.written), ("失败", "%d" % c[CAT_FAIL]), ("跳过项", "%d" % c[CAT_SKIP])]

    def counts(self, events, exec_events):
        return dict(Operation.counts(self, events, exec_events), entries=self.written)

    def todo_count(self, entries, events):
        """v1.7.0（D-3）：pax off 时 execute 会先写合成根 `./`，分母须同步 +1。"""
        base = Operation.todo_count(self, entries, events)
        return base if self.pax else base + 1

    # ---- 判定 ----
    def plan(self, entries, source):
        self.source_root = source.root
        bag = EventBag()
        plan = _Plan()
        if self.pax:
            for entry in entries:
                if try_decode(entry.raw, self.from_encoding) is None:
                    self.encoded.append((entry.name, None))
                if entry.kind == "symlink":
                    tgt_b = os.readlink(os.path.join(source.root_b, entry.raw))
                    if try_decode(tgt_b, self.from_encoding) is None:
                        self.encoded.append((entry.name, NameView(tgt_b)))
        for index, entry in enumerate(entries):
            if entry.kind == "special":
                plan.items[index] = {"category": CAT_SKIP, "code": E_SPECIAL, "detail": "特殊文件不打包"}
                bag.add(Event(CAT_SKIP, E_SPECIAL, entry.name, "特殊文件不打包"))
            else:
                plan.items[index] = {"category": CAT_PROCESS}
                bag.add(Event(CAT_PROCESS, None, entry.name))
        self.last_plan = plan
        return bag

    # ---- 执行 ----
    def execute(self, entries, events, progress):
        tmp = self.archive + ".arc-tmp"
        out_bag = EventBag()
        written = 0
        try:
            with TarWriter(tmp, pax=self.pax, compress="gz") as w:
                if not self.pax:
                    w.add_dir(b"./")
                    written += 1
                for index, entry in enumerate(entries):
                    if self.last_plan.items[index]["category"] != CAT_PROCESS:
                        continue
                    arc_name = _pack_arc_name(entry.raw, self.pax, self.from_encoding)
                    abs_b = os.path.join(os.fsencode(self.source_root), entry.raw)
                    if entry.kind == "dir":
                        w.add_dir(arc_name + "/" if isinstance(arc_name, str) else arc_name + b"/", entry.handle)
                    elif entry.kind == "file":
                        try:
                            w.add_file(arc_name, abs_b, entry.handle)
                        except (ValueError, tarfile.TarError) as exc:
                            raise ArcError(
                                "name-too-long",
                                "成员名无法写入归档（%s）: %s" % (exc, NameView(entry.raw).utf8),
                                "缩短该路径，或先把目录移到更浅的位置",
                                status="not-written",
                            )
                    else:
                        tgt = os.readlink(abs_b)
                        if self.pax:
                            tgt = tgt.decode(self.from_encoding)
                        w.add_symlink(arc_name, tgt, entry.handle)
                    written += 1
                    progress.update(written)
            os.replace(tmp, self.archive)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        self.written = written
        self.processed = written
        return out_bag

    # ---- JSON ----
    def json_data(self, source, outcome, applied):
        c = _count_events([outcome.events, outcome.exec_events])
        return {
            "ok": True,
            "archive": self.archive,
            "pax": "on" if self.pax else "off",
            "fromEncoding": self.from_encoding if self.pax else None,
            "entries": self.written,
            "excluded": _count_excluded(source.root_b, self.excludes),
            "compression": "gzip",
            "applied": applied,
            "skipped": [e.to_json() for e in outcome.events.of(CAT_SKIP)],
        }


def _pack_arc_name(rel, pax, from_encoding):
    if pax:
        return "./" + rel.decode(from_encoding)
    return b"./" + rel


# --------------------------------------------------------------------------
# §10 inspect（只读；来源自动识别；复用 Flow）
# --------------------------------------------------------------------------
_FMT_LABEL = {"gnu": "GNU（无 PAX）", "pax": "PAX", "ustar": "ustar", "unknown": "未知"}
SUGGEST_LABEL = {"gbk": "目标机器为 GBK", "utf-8": "目标机器为 UTF-8"}


def _encode_cmd(path, verb, target, src=None):
    if verb == "extract":
        cmd = "arc extract %s --dest ./out --to-encoding %s" % (path, target)
    else:
        cmd = "arc rename %s --to-encoding %s" % (path, target)
    if src is not None:
        cmd += " --from-encoding %s" % src
    return cmd


def suggest_commands(path, dist, verb="extract"):
    """按 4.2.6 与 J-2 产出建议命令 (commands, notes)。规则优先级：1 > 2 > 3 > 4。"""
    notes = []
    if dist[DUAL] == 0:  # 规则 1：无 DUAL，不需要源编码
        return [
            {"target": "gbk", "command": _encode_cmd(path, verb, "gbk")},
            {"target": "utf-8", "command": _encode_cmd(path, verb, "utf-8")},
        ], notes
    u8 = dist[UTF8]
    gb = dist[GBK]
    if u8 != gb:  # 规则 2：数量不等，取多者
        src = "utf-8" if u8 > gb else "gbk"
        return [
            {"target": "gbk", "command": _encode_cmd(path, verb, "gbk", src)},
            {"target": "utf-8", "command": _encode_cmd(path, verb, "utf-8", src)},
        ], notes
    if u8 > 0:  # 规则 3：相等且都 > 0，两种源都列出
        cmds = []
        for src in ("utf-8", "gbk"):
            for target in ("gbk", "utf-8"):
                cmds.append({"target": target, "command": _encode_cmd(path, verb, target, src) + "  # 按包内实际源编码选择"})
        notes.append("DUAL 数量 > 0 且 UTF-8 与 GBK 数量相等，无法确定源编码，两种都列出")
        return cmds, notes
    # 规则 4：相等且都为 0
    notes.append("若包内源编码为 GBK，请把 --from-encoding 改为 gbk")
    return [
        {"target": "gbk", "command": _encode_cmd(path, verb, "gbk", "utf-8")},
        {"target": "utf-8", "command": _encode_cmd(path, verb, "utf-8", "utf-8")},
    ], notes


class InspectOp(Operation):
    """只读体检：名字分布、DUAL/UNKNOWN、不安全路径、建议命令（决策 v1.4 4.5）。"""

    def __init__(self, path, source_kind):
        Operation.__init__(self)
        self.path = path
        self.source_kind = source_kind
        self.dist = dict((k, 0) for k in CLASS_ORDER)
        self.unsafe_items = []
        self.issues = []            # v1.8.0 D-3：DUAL/UNKNOWN 事件，构造期即按 raw 排序
        self.commands = []
        self.notes = []

    # ---- 报表：inspect 自行渲染完整报表（Flow 不再输出通用段）----
    should_guard = False

    def header(self, apply):
        return "", []

    def detail_report(self, report, source, outcome):
        report.inspect(outcome.data)
        return True

    def error_text(self, code, data):
        """inspect 的 error/hint（v1.4 文案；code 1 含 unsafe，code 2 为 DUAL/UNKNOWN）。"""
        if data.get("unsafe"):
            return "%d 个条目含不安全路径" % len(data["unsafe"]), "该来源可能不可信；不要直接处理"
        if code:
            return "存在 DUAL/UNKNOWN 名字，需人工确认", "extract/rename 时这些路径将原样保留；可用 --from-encoding 消解 DUAL"
        return "", ""

    def counts(self, events, exec_events):
        return _count_events([events, exec_events])

    def result_code(self, events, exec_events):
        unsafe = [e for e in events.of(CAT_FAIL) if e.code == E_UNSAFE]
        return 1 if unsafe else (2 if (self.dist[DUAL] or self.dist[UNKNOWN]) else 0)

    def plan(self, entries, source):
        bag = EventBag()
        for entry in entries:
            view = entry.name.view()
            self.dist[view.cls] += 1
            if view.cls in (DUAL, UNKNOWN):
                code = FB_DUAL if view.cls == DUAL else FB_UNKNOWN
                event = Event(CAT_FALLBACK, code, entry.name)
                bag.add(event)
            reason = unsafe_reason(entry.raw)
            if reason is not None:
                self.unsafe_items.append((entry.name, reason))
                bag.add(Event(CAT_FAIL, E_UNSAFE, entry.name, reason))
        self.issues = sorted(events_of(bag, CAT_FALLBACK), key=lambda e: e.name.raw)   # D-3
        self.unsafe_items = sorted(self.unsafe_items, key=lambda item: item[0].raw)
        verb = "rename" if self.source_kind == "directory" else "extract"
        self.commands, self.notes = suggest_commands(self.path, self.dist, verb)
        self.last_plan = _Plan()
        return bag

    def json_data(self, source, outcome, applied):
        summary = outcome.source_summary
        events = outcome.events
        return {
            "source": summary.get("source"),
            "path": self.path,
            "format": summary.get("format", "-"),
            "compression": summary.get("compression", "-"),
            "memberCount": summary.get("entryCount", 0),
            "uncompressedSize": summary.get("size", 0),
            "links": summary.get("links", {"symlink": 0, "hardlink": 0}),
            "specialFiles": summary.get("special", 0),
            "distributionUnit": "member",
            "distribution": self.dist,
            "issues": [dict(e.to_json(), cls=_cls_of(e)) for e in self.issues],
            "unsafe": [dict(name.to_json(), reason=reason) for name, reason in self.unsafe_items],
            "suggestedCommands": self.commands,
            "suggestNotes": self.notes,
        }


def events_of(bag, category):
    """按类别取事件（保序）。"""
    return [e for e in bag.events if e.category == category]


def _cls_of(event):
    return DUAL if event.code == FB_DUAL else UNKNOWN


# --------------------------------------------------------------------------
# §11 CLI（子命令只做参数校验 + 组装 Source 与 Operation + Flow.run）
# --------------------------------------------------------------------------
class _HexFmt(argparse.HelpFormatter):
    """保留标准消息 id，但以中文渲染的帮助格式化器。"""

    def _format_usage(self, usage, actions, groups, prefix):
        if prefix is None:
            prefix = "用法: "
        return argparse.HelpFormatter._format_usage(self, usage, actions, groups, prefix)

    def add_argument(self, action):
        super().add_argument(action)
        if action.help == "show this help message and exit":
            action.help = "显示本帮助并退出"

    def start_section(self, heading):
        super().start_section({"positional arguments": "位置参数", "options": "选项", "optional arguments": "选项"}.get(heading, heading))

    def _get_help_string(self, action):
        return action.help


class _ArcParser(argparse.ArgumentParser):
    def error(self, message):
        zh = {
            "the following arguments are required: ": "缺少必填参数" + ": ",
            "unrecognized arguments: ": "无法识别的参数" + ": ",
            "invalid choice: ": "取值无效" + ": ",
            "(choose from ": "（可选" + ": ",
            ")": chr(0xFF09),
            "argument ": "参数 ",
            ": expected one argument": ": " + chr(0x9700) + chr(0x8981) + chr(0x4E00) + chr(0x4E2A) + chr(0x53D6) + chr(0x503C),
        }
        for src, dst in zh.items():
            message = message.replace(src, dst)
        sys.stderr.write(message + "\n")
        sys.stderr.write("使用 `arc --help` 或 `arc <子命令> --help` 查看用法" + "\n")
        self.exit(1)


def _add_common(p):
    p.add_argument("--json", action="store_true", help="以 JSON 输出（key 为英文）")
    p.add_argument("-v", "--verbose", action="store_true", help="已废弃，默认即全部列出（接受但忽略）")


def _add_write_common(p):
    p.add_argument("--apply", action="store_true", help="真正写盘")


def build_parser():
    p = _ArcParser(
        prog="arc",
        formatter_class=_HexFmt,
        description="arc - 归档文件名编码安全工具：在名字编码不可判定、混合编码的归档上安全地体检、解压、打包与改名。",
        epilog="子命令：inspect 体检 / extract 解压 / pack 打包 / rename 批量改名。"
        "默认只读（dry-run），加 --apply 才写盘。",
    )
    p.add_argument("--version", action="version", version="arc %s" % ARC_VERSION, help="显示版本")
    sub = p.add_subparsers(dest="cmd", metavar="<子命令>", parser_class=_ArcParser)

    common = argparse.ArgumentParser(add_help=False)
    _add_common(common)
    write = argparse.ArgumentParser(add_help=False)
    _add_common(write)
    _add_write_common(write)

    pi = sub.add_parser("inspect", parents=[common], formatter_class=_HexFmt, help="只读体检：格式、名字分布、安全风险、建议命令")
    pi.add_argument("path", help="归档文件或目录")

    pe = sub.add_parser("extract", parents=[write], formatter_class=_HexFmt, help="按目标编码解压（默认 dry-run；仅 POSIX）")
    pe.add_argument("archive", help="归档路径")
    pe.add_argument("--dest", required=True, help="解压目标目录")
    pe.add_argument("--to-encoding", required=True, help="目标编码：utf-8 或 gbk")
    pe.add_argument("--from-encoding", default=None, help="整条 DUAL 路径的源编码：utf-8 或 gbk（可选）")

    pp = sub.add_parser("pack", parents=[write], formatter_class=_HexFmt, help="打包目录（默认 dry-run；仅 POSIX）")
    pp.add_argument("dir", help="源目录")
    pp.add_argument("archive", help="输出归档路径（gzip）")
    pp.add_argument("--pax", choices=("on", "off"), default="off", help="是否写 PAX（默认 off）")
    pp.add_argument("--from-encoding", default=None, help="--pax on 时必填：源名字节的编码")
    pp.add_argument("--exclude", action="append", default=[], metavar="<模式>", help="排除模式（fnmatch，可多次）")
    pp.add_argument("--exclude-vcs", action="store_true", help="排除 .git .svn .hg .bzr")

    pr = sub.add_parser("rename", parents=[write], formatter_class=_HexFmt, help="批量把目录内名字转码（默认 dry-run；仅 POSIX）")
    pr.add_argument("dir", help="目标目录")
    pr.add_argument("--to-encoding", required=True, help="目标编码：utf-8 或 gbk")
    pr.add_argument("--from-encoding", default=None, help="整条 DUAL 路径的源编码：utf-8 或 gbk（可选）")
    return p


def run_error(op, outcome, write_state=None):
    """Flow 结果 -> JSON 错误字段 + 退出码（所有子命令共用一份）。"""
    code = outcome.code
    data = outcome.data
    finalize(data, code, written=outcome.written)
    if code:
        error, hint = op.error_text(code, data)
        if not error:
            if code == 1 and outcome.aborted:
                error = "运行已中止（%s）" % (outcome.abort_reason or "未提供原因")
                hint = "查看 failed / skipped / fallback 清单"
            elif code == 1:
                error = "未能完全成功（失败 %d，跳过 %d）" % (outcome.counts.get("failed", 0), outcome.counts.get("skipped", 0))
                hint = "查看 failed / skipped / fallback 清单"
            else:
                error = "存在回退项（原样字节）"
                hint = "加 --from-encoding 消解 DUAL；encode 失败项只能保持原字节"
        data["error"] = error
        data["hint"] = hint
    return code


def _finish(op, outcome, out):
    """写盘类子命令收尾：计数 -> JSON 错误字段 -> stdout。"""
    code = run_error(op, outcome)
    if out.json_mode:
        out.emit_json(outcome.data)
    return code


def emit_header(op, out, apply):
    """v1.7.0 T0：在构造（可耗时的）来源之前输出 header，避免「先空白后突然出报表」。

    报表渲染仍集中在 §2 输出层；cmd_* 只调用本入口（U-901 的约束不变）。
    """
    if out.json_mode:
        return
    TextReport(out).header_block(*op.header(apply))


def cmd_inspect(args, out):
    path = args.path
    if os.path.isdir(path):
        source, kind = DirSource(path), "directory"
    elif os.path.isfile(path):
        source, kind = ArchiveSource(path, out), "archive"
    else:
        raise ArcError("path-not-found", "路径不存在: %s" % path, "请确认路径是归档文件或目录", status="none")
    op = InspectOp(path, kind)
    outcome = Flow().run(source, op, out, apply=False)
    code = run_error(op, outcome)
    if code:
        outcome.data["status"] = "none"
    if out.json_mode:
        out.emit_json(outcome.data)
    return code


def _prepare_write(args, subcmd, *names):
    """写盘类子命令共用的前置校验：编码名 -> 平台（顺序与 v1.4 一致）。"""
    values = [check_encoding(getattr(args, n)) for n in names]
    require_posix(subcmd)
    return values


def cmd_extract(args, out):
    to_encoding, from_encoding = _prepare_write(args, "extract", "to_encoding", "from_encoding")
    op = ExtractOp(args.dest, to_encoding, from_encoding)
    emit_header(op, out, args.apply)          # v1.7.0 T0：header 先于构造（构造即扫描）
    source = ArchiveSource(args.archive, out)
    outcome = Flow().run(source, op, out, apply=args.apply, defer_header=True)
    return _finish(op, outcome, out)


def cmd_pack(args, out):
    pax = args.pax == "on"
    from_encoding = check_encoding(args.from_encoding)
    if pax and from_encoding is None:
        raise ArcError(
            "from-encoding-required",
            "--pax on 必须指定 --from-encoding",
            "源文件名字节是 utf-8 还是 gbk？例如 --from-encoding gbk",
            status="not-written",
        )
    require_posix("pack")
    excludes = list(args.exclude or [])
    if args.exclude_vcs:
        excludes.extend(VCS_PATTERNS)
    op = PackOp(args.archive, pax, from_encoding, excludes)
    outcome, encoded = _run_pack(args.dir, excludes, op, out, apply=False)
    if encoded:
        for name, target in encoded:
            line = "[ERROR] 无法按 %s 解码: %s" % (from_encoding, name.view().utf8)
            if target is not None:
                line += " -> %s" % target.utf8
            out.info(line)
        raise ArcError(
            "encode-invalid",
            "%d 个名字无法按 %s 解码，未生成归档" % (len(encoded), from_encoding),
            "确认源编码（utf-8 或 gbk），或改用 --pax off 原样打包",
            status="not-written",
        )
    if not args.apply:
        if not out.json_mode:
            pass
        return _finish(op, outcome, out)
    # 预检已通过：真正写盘（重建 Source，保证两遍语义）
    outcome2, _ = _run_pack(args.dir, excludes, op, out, apply=True)
    return _finish(op, outcome2, out)


def _run_pack(root, excludes, op, out, apply):
    source = DirSource(root, excludes)
    op.encoded = []
    outcome = Flow().run(source, op, out, apply=apply)
    return outcome, list(op.encoded)


def cmd_rename(args, out):
    to_encoding, from_encoding = _prepare_write(args, "rename", "to_encoding", "from_encoding")
    source = DirSource(args.dir)
    op = RenameOp(args.dir, to_encoding, from_encoding)
    outcome = Flow().run(source, op, out, apply=args.apply)
    return _finish(op, outcome, out)


HANDLERS = {"inspect": cmd_inspect, "extract": cmd_extract, "pack": cmd_pack, "rename": cmd_rename}


def main(argv=None):
    reconfig_io()
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else int(exc.code or 1)
    if not getattr(args, "cmd", None):
        parser.print_help(sys.stderr)
        return 1
    out = Out(json_mode=args.json)
    try:
        return HANDLERS[args.cmd](args, out)
    except ArcError as exc:
        out.emit_error(exc)
        return exc.exit_code
    except KeyboardInterrupt:
        out.emit_error(ArcError("interrupted", "操作已中断", "未完成的写盘内容请人工检查", status="partial"))
        return 130
    except OSError as exc:
        out.emit_error(ArcError("io-error", "IO 错误: %s" % exc, "检查路径与权限", status="partial"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
