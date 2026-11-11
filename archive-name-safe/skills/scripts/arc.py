#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""arc - archive-name-safe：文件名编码不可判定时安全地体检 / 解压 / 打包 / 改名归档。

单文件、仅标准库、Python 3.9+。面向人的文本一律中文；JSON 键为英文 camelCase。

模块地图（按分区顺序）：
  §1 常量        版本、编码取值、五分类与归类优先级
  §2 输出层      reconfig_io / Out / Progress / TextReport（报表基元）/ render_bytes
  §3 名字层      classify / NameInfo / resolve_component / NameView / Name / count_members
  §4 路径安全    normalize_rel / safe_relpath / is_root_member / walk_path_is_plain
  §5 归档读取    detect_compression / scan_raw / open_archive / Member / iter_members / TarWriter
  §6 名字转换    Converter / Converted / Fallback；ConflictPlanner / ConflictDecision
  §7 遍历        TreeWalker / WalkEntry
  §8 建议命令    suggest_commands
  §9 inspect     collect_inspect / report_inspect / cmd_inspect
  §10 extract    ExtractPlan / RunResult / build_plan / execute_extract / report_plan / report_run / cmd_extract
  §11 pack       PackPlan / plan_pack / execute_pack / report_pack / cmd_pack
  §12 rename     DirItem / RenameDecision / plan_renames / execute_renames / cmd_rename
  §13 CLI        build_parser / HANDLERS / main
  §14 错误       ArcError / PlatformUnsupported / MemberSkip / MemberAbort / finalize
"""
import argparse
import errno
import fnmatch
import json
import os
import shutil
import stat
import sys
import tarfile

# --------------------------------------------------------------------------
# §1 常量
# --------------------------------------------------------------------------
ARC_VERSION = "1.2.0"
NAME_ENCODINGS = ("utf-8", "gbk")
_CHUNK = 1024 * 1024

ASCII, UTF8, GBK, DUAL, UNKNOWN = "ascii", "utf8", "gbk", "dual", "unknown"
# 成员归类优先级（决策 v1.2 D-5）：越靠前越优先
CLASS_RANK = (UNKNOWN, DUAL, GBK, UTF8, ASCII)
CLASS_ORDER = (ASCII, UTF8, GBK, DUAL, UNKNOWN)  # 展示顺序（分布表固定五行）
_CLS_LABEL = {ASCII: "ASCII", UTF8: "UTF-8", GBK: "GBK", DUAL: "DUAL", UNKNOWN: "UNKNOWN"}

VERDICT_OK = "ok"
VERDICT_KEEP_RAW = "keep-raw"

# 回退项代码（extract）
FB_DUAL = "dual-unresolved"
FB_UNKNOWN = "unknown"
FB_ENCODE = "encode-failed"
FB_SYMLINK = "symlink-target"

OP_WRITE = "write"
OP_SKIP_DUPLICATE = "skip-duplicate-target"
OP_SKIP_EXISTS = "skip-exists"
OP_SKIP_CYCLE = "skip-cycle"

GENERIC_KINDS = ("dir", "file", "symlink", "hardlink", "special")  # extract 五轮写盘顺序


# --------------------------------------------------------------------------
# §14 错误（定义靠前，后续分区直接使用）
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


# --------------------------------------------------------------------------
# §2 输出层
# --------------------------------------------------------------------------
def reconfig_io():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass


def render_bytes(raw):
    """可打印 ASCII（0x20-0x7E，含反斜杠）原样；其余字节输出小写 \\xNN。"""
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


def hexs(raw):
    return raw.hex()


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
    """stderr 单行原地刷新的进度；仅 TTY、非 JSON、成员数 > 1000 时启用。"""

    def __init__(self, total, out, enabled=True):
        self.total = total
        self.enabled = enabled and total > 1000 and not out.json_mode and _isatty(sys.stderr)
        self._last = 0
        self._dirty = False

    def update(self, i, extra=""):
        if not self.enabled:
            return
        step = max(1, self.total // 100)
        if i == self.total or i - self._last >= step:
            sys.stderr.write("\r处理中 %d/%d %s" % (i, self.total, extra))
            sys.stderr.flush()
            self._last = i
            self._dirty = True

    def done(self):
        if self.enabled and self._dirty:
            sys.stderr.write("\n")
            sys.stderr.flush()


class TextReport(object):
    """所有人眼报表的统一基元：标题 / 键值 / 汇总 / 名字块 / 列表段 / 中止块。

    D-12：dry-run 与 apply、四个子命令共用同一套格式函数。
    """

    def __init__(self, out):
        self.out = out

    def line(self, text=""):
        self.out.info(text)

    def heading(self, title, blank_before=True):
        if blank_before:
            self.out.info("")
        self.out.info(title)

    def kv(self, label, value):
        """'  标签      值'：标签左对齐到当前块内最长标签宽度 + 2 空格。"""
        self.out.info("  %-8s%s" % (label, value))

    def summary(self, title, rows):
        """汇总块：标题行 + 若干 kv 行。"""
        self.out.info(title)
        for label, value in rows:
            self.kv(label, value)

    def name_block(self, extra=(), name=None, raw=None, utf8=None, gbk=None, label=None):
        """名字双视图块（决策 v1.2 4.2.3 / 4.5）：

              原始字节：<hex>
                UTF-8：  <utf8 或 （解不出）>
                GBK：    <gbk 或 （解不出）>
            <extra 行，按原样输出>
        """
        if name is not None:
            view = name.view() if isinstance(name, Name) else name
            raw, utf8, gbk = view.raw, view.utf8, view.gbk
        head = "  原始字节：%s" % raw.hex() if label is None else "  %s: %s" % (label, raw.hex())
        self.out.info(head)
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

    def abort_block(self, processed, total, written, reason):
        """中止块（决策 v1.2 4.6）：中断的运行绝不能看起来像已完成。"""
        self.out.info("")
        self.out.info("[ABORT] 遇到无法继续的错误，已中止")
        self.out.info("  中断位置    第 %d/%d 个成员" % (processed, total))
        self.out.info("  已处理      %d 个" % processed)
        self.out.info("  未处理      %d 个（不会写入）" % max(0, total - processed))
        self.out.info("  原因        %s" % reason)
        self.out.info("  状态        %s" % ("部分已写盘（目标目录不完整）" if written else "未写盘"))


def cls_label(cls):
    """名字块首行的分类标签（ASCII / UTF-8 / GBK / DUAL / UNKNOWN）。"""
    return _CLS_LABEL.get(cls, cls)


def view_text(text):
    """视图文本：None（空名字）→ '（解不出）'；其余原样。"""
    return "（解不出）" if text is None else text


# --------------------------------------------------------------------------
# §3 名字层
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


def split_components(raw):
    return [c for c in raw.split(b"/") if c]


class NameInfo(object):
    __slots__ = ("raw", "cls", "unicode", "source")

    def __init__(self, raw, cls, unicode_, source="raw"):
        self.raw = raw
        self.cls = cls
        self.unicode = unicode_
        self.source = source

    def __repr__(self):
        return "NameInfo(%r, %s, %r, %s)" % (self.raw, self.cls, self.unicode, self.source)


def pax_component(pax_path, index, n_components):
    """PAX path 中第 index 个组件的文本，结构不匹配时返回 None。"""
    if not pax_path:
        return None
    comps = split_components(raw_of(pax_path))
    if len(comps) != n_components:
        return None
    return text_of(comps[index])


def resolve_component(raw, pax_comp=None, from_encoding=None):
    """解析单个路径组件（决策文档 §5.2 + D-03）。"""
    cls, text = classify(raw)
    if cls == UNKNOWN and pax_comp is not None:
        cand = raw_of(pax_comp) if has_surrogates(pax_comp) else pax_comp.encode("utf-8")
        c2, t2 = classify(cand)
        if c2 != UNKNOWN:
            return NameInfo(raw, c2, t2, "pax")
    if cls == DUAL and from_encoding is not None:
        return NameInfo(raw, cls, raw.decode(from_encoding), "raw")
    return NameInfo(raw, cls, text, "raw")


def encode_component(info, name_encoding):
    """返回 (bytes, fell_back)：ASCII 保留原字节，其余按分类结果重编码。"""
    if info.cls == ASCII:
        return info.raw, False
    if info.unicode is None:
        # DUAL / UNKNOWN 未被 --from-encoding 消解：按设计保留原始字节（R-07）
        return info.raw, True
    try:
        return encode_target(info.unicode, name_encoding), False
    except UnicodeEncodeError:
        return info.raw, True


class Part(object):
    """名字中的一个片段：key=None 表示结构片段（'' / '.' / '..'），原样保留。"""

    __slots__ = ("key", "cls", "utf8", "gbk", "source")

    def __init__(self, key, cls, utf8, gbk, source="raw"):
        self.key = key
        self.cls = cls
        self.utf8 = utf8
        self.gbk = gbk
        self.source = source

    def __repr__(self):
        return "Part(%r, %s)" % (self.key, self.cls)


class NameView(object):
    """一条名字（成员路径 / 组件 / 链接目标）的双视图展示模型；不可变、纯计算。

    - utf8 / gbk：整条路径分别按 UTF-8 / GBK 解释一次，解不出的片段用 render_bytes；
    - cls：成员归类，取全部组件的最高优先级（UNKNOWN > DUAL > GBK > UTF8 > ASCII）；
    - 空名字（b""）没有可渲染视图：utf8 = gbk = None。
    """

    __slots__ = ("raw", "utf8", "gbk", "cls", "parts")

    def __init__(self, raw, parts):
        self.raw = raw
        self.parts = tuple(parts)
        if raw == b"":
            self.utf8 = None
            self.gbk = None
        else:
            self.utf8 = b"/".join(p.utf8.encode("utf-8") for p in parts).decode("utf-8")
            self.gbk = b"/".join(p.gbk.encode("utf-8") for p in parts).decode("utf-8")
        cls = ASCII
        for part in self.parts:
            if part.key is not None and CLASS_RANK.index(part.cls) < CLASS_RANK.index(cls):
                cls = part.cls
        self.cls = cls

    @classmethod
    def of(cls, raw, pax_path=None):
        comps = split_components(raw)
        parts = []
        idx = 0
        for seg in raw.split(b"/"):
            if not seg:
                parts.append(Part(None, ASCII, "", ""))
                continue
            comp = comps[idx]
            pax_comp = pax_component(pax_path, idx, len(comps)) if pax_path else None
            idx += 1
            info = resolve_component(comp, pax_comp, None)
            if info.source == "pax" and info.unicode is not None:
                # PAX 兜底成功时，两种视图都以 PAX 解出的文本为准（name[] 是不可读的 '?' 占位）
                u8 = info.unicode
                gb = info.unicode
            else:
                u8 = try_decode(comp, "utf-8")
                gb = try_decode(comp, "gbk")
            parts.append(
                Part(
                    comp,
                    info.cls,
                    u8 if u8 is not None else render_bytes(comp),
                    gb if gb is not None else render_bytes(comp),
                    info.source,
                )
            )
        return cls(raw, parts)

    def to_json(self):
        return {"rawHex": self.raw.hex(), "utf8": self.utf8, "gbk": self.gbk}

    def text_for(self, encoding):
        return self.gbk if encoding == "gbk" else self.utf8

    @property
    def sources(self):
        return [p.source for p in self.parts if p.key is not None]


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
            self._view = NameView.of(self.raw, self.pax_path)
        return self._view

    def to_json(self):
        return self.view().to_json()

    def __eq__(self, other):
        return isinstance(other, Name) and self.raw == other.raw and self.pax_path == other.pax_path

    def __hash__(self):
        return hash((self.raw, self.pax_path))


def count_members(names):
    """成员口径的名字分布（决策 v1.2 D-5）：每个成员归入唯一一类。"""
    dist = dict((k, 0) for k in CLASS_ORDER)
    for name in names:
        dist[name.view().cls] += 1
    return dist


# --------------------------------------------------------------------------
# §4 路径安全
# --------------------------------------------------------------------------
def normalize_rel(name_bytes):
    """折叠 '.' / '..' / 空组件；返回 (components, escaped_out_of_root)。"""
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


def safe_relpath(name_bytes):
    """返回 (ok, reason)：规范化后逃逸的 '..' 不安全；'a/../b'、'..txt' 安全。"""
    if not name_bytes:
        return False, "empty"
    if is_root_member(name_bytes):
        return True, None
    if name_bytes.startswith(b"/"):
        return False, "absolute"
    _, escaped = normalize_rel(name_bytes)
    if escaped:
        return False, "parent-directory"
    return True, None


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


# --------------------------------------------------------------------------
# §5 归档读取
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
    comp = detect_compression(path)
    if comp == "gzip":
        import gzip

        return gzip.open(path, "rb")
    if comp == "bzip2":
        import bz2

        return bz2.BZ2File(path, "rb")
    if comp == "xz":
        import lzma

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


def scan_raw(path):
    """从原始头还原 name[] 字节、链接目标与原始格式。"""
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
    try:
        with _open_raw_stream(path) as f:
            while True:
                header = f.read(512)
                if len(header) < 512:
                    break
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
                    continue
                if typeflag == b"L":
                    long_name = _nul_field(f.read(size))
                    saw_gnu_ext = True
                    f.seek(aligned)
                    continue
                if typeflag == b"K":
                    long_link = _nul_field(f.read(size))
                    saw_gnu_ext = True
                    f.seek(aligned)
                    continue
                scan.names.append(long_name if long_name is not None else name)
                scan.links.append(long_link if long_link is not None else link)
                scan.types.append(typeflag)
                scan.pax.append(pending)
                long_name = None
                long_link = None
                pending = {}
                f.seek(aligned)
    except ArcError:
        raise
    except (OSError, EOFError) as exc:
        raise _invalid(path, "字节流读取失败: %s" % exc)
    except Exception as exc:  # gzip/bz2/lzma 解压错误等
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
        # 只有 UNKNOWN 组件才回退到 PAX（决策文档 §4.2）。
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


def fmt_bytes(n):
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (val, unit))
        val /= 1024.0
    return "%d B" % n


# --------------------------------------------------------------------------
# §6 名字转换（写盘判定）
# --------------------------------------------------------------------------
class Fallback(object):
    """一条回退：某组件无法按目标编码表示，保持原始字节。"""

    __slots__ = ("code", "component")

    def __init__(self, code, component=None):
        self.code = code
        self.component = component

    def __repr__(self):
        return "Fallback(%s, %r)" % (self.code, self.component)


FB_TEXT = {
    FB_DUAL: "DUAL 未指定 --from-encoding，原样落盘",
    FB_UNKNOWN: "UNKNOWN，原样落盘",
    FB_ENCODE: "目标编码无法表示，原样落盘",
    FB_SYMLINK: "符号链接目标无法转码，原样落盘",
}


class Converted(object):
    """一条名字的转换结果。target 为 None 表示规范化后坍缩为根（不可写）。"""

    __slots__ = ("target", "infos", "fallbacks")

    def __init__(self, target, infos, fallbacks):
        self.target = target
        self.infos = infos
        self.fallbacks = fallbacks

    @property
    def keep_raw(self):
        return bool(self.fallbacks)


class Converter(object):
    """写盘判定的单一入口：逐组件解码 → 按目标编码重编码 → 透传原始字节。"""

    def __init__(self, name_encoding, from_encoding):
        self.name_encoding = name_encoding
        self.from_encoding = from_encoding

    def _convert_component(self, comp, pax_comp):
        info = resolve_component(comp, pax_comp, self.from_encoding)
        data, fell = encode_component(info, self.name_encoding)
        fb = None
        if fell:
            if info.cls == UNKNOWN or (info.source == "raw" and classify(info.raw)[0] == UNKNOWN):
                fb = FB_UNKNOWN
            elif info.cls == DUAL and info.unicode is None:
                fb = FB_DUAL
            else:
                fb = FB_ENCODE
        return info, data, fb

    def convert(self, name):
        raw = name.raw
        comps = split_components(raw)
        n = len(comps)
        outs = []
        infos = []
        fallbacks = []
        for i, comp in enumerate(comps):
            pax_comp = pax_component(name.pax_path, i, n) if name.pax_path else None
            info, data, fb = self._convert_component(comp, pax_comp)
            outs.append(data)
            infos.append(info)
            if fb is not None:
                fallbacks.append(Fallback(fb, comp))
        target, escaped = normalize_rel(b"/".join(outs))
        return Converted(None if (escaped or not target) else b"/".join(target), infos, fallbacks)

    def convert_link(self, link_raw):
        """符号链接的非绝对目标：逐组件转换（'' / '.' / '..' 保持原样）。返回 (bytes, [Fallback])。"""
        if not link_raw or link_raw.startswith(b"/"):
            return link_raw, []
        parts = []
        fallbacks = []
        for part in link_raw.split(b"/"):
            if part in (b"", b".", b".."):
                parts.append(part)
                continue
            _info, data, fb = self._convert_component(part, None)
            parts.append(data)
            if fb is not None:
                fallbacks.append(Fallback(FB_SYMLINK, part))
        return b"/".join(parts), fallbacks


class ConflictDecision(object):
    """冲突判定的结果；to_json 负责产出 4.7.1 名字对象 + 冲突字段。"""

    __slots__ = ("key", "target", "op", "reason", "conflicts_with")

    def __init__(self, key, target, op, reason=None, conflicts_with=None):
        self.key = key
        self.target = target
        self.op = op
        self.reason = reason
        self.conflicts_with = conflicts_with

    def __repr__(self):
        return "ConflictDecision(%r, %s)" % (self.key, self.op)


_CONFLICT_TEXT = {
    "duplicate-target": "与本包内另一成员转码后同名",
    "target-exists": "目标目录中已有同名项",
    "cycle": "与另一条目互为目标（环）",
}


class ConflictPlanner(object):
    """extract 与 rename 共用的冲突计划器（决策文档 §5.4）。

    entries: [{"key", "target"(None=本批不写), "exists", "cycle"(可选), "cycleWith"(可选)}]
    两个源坍缩到同一目标时保留第一个（归档/目录顺序稳定），其余跳过。
    """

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
            if target is None:
                decisions.append(ConflictDecision(key, None, OP_WRITE))
                continue
            rivals = [k for k in targets.get(target, []) if k != key]
            if rivals and rivals[0] < key:
                decisions.append(ConflictDecision(key, target, OP_SKIP_DUPLICATE, "duplicate-target", rivals[0]))
            elif entry.get("cycle"):
                decisions.append(ConflictDecision(key, target, OP_SKIP_CYCLE, "cycle", entry.get("cycleWith")))
            elif entry.get("exists"):
                decisions.append(ConflictDecision(key, target, OP_SKIP_EXISTS, "target-exists"))
            else:
                decisions.append(ConflictDecision(key, target, OP_WRITE))
        return decisions


def conflict_json(decision, name, rival):
    """一个跳过/冲突条目的 JSON（4.7.1 名字对象 + targetHex + code/reason/conflictsWith）。"""
    item = name.to_json()
    item["targetHex"] = decision.target.hex() if decision.target is not None else None
    item["code"] = decision.reason or "skipped"
    item["reason"] = _CONFLICT_TEXT.get(decision.reason, decision.reason or "")
    item["conflictsWith"] = rival.to_json() if rival is not None else None
    return item


# --------------------------------------------------------------------------
# §7 目录遍历（pack 与 rename 共用）
# --------------------------------------------------------------------------
VCS_PATTERNS = (".git", ".svn", ".hg", ".bzr")


def _excluded(rel_display, patterns):
    for pat in patterns:
        if fnmatch.fnmatchcase(rel_display, pat):
            return True
    return False


class WalkEntry(object):
    __slots__ = ("rel", "abs", "st", "kind", "name", "parent")

    def __init__(self, rel, abs_path, st, kind, parent):
        self.rel = rel
        self.abs = abs_path
        self.st = st
        self.kind = kind
        self.name = Name(rel)
        self.parent = parent

    def __repr__(self):
        return "WalkEntry(%r, %s)" % (self.rel, self.kind)


class TreeWalker(object):
    """一次遍历产出 pack 与 rename 所需的数据（栈式遍历，兄弟按字节名排序）。"""

    def __init__(self, root_b, excludes=None, from_encoding=None):
        self.root_b = root_b
        self.excludes = list(excludes or [])
        self.from_encoding = from_encoding

    def entries(self):
        stack = [(b"", self.root_b)]
        while stack:
            rel, cur = stack.pop()
            try:
                entries = list(os.scandir(cur))
            except OSError as exc:
                raise ArcError("io-error", "无法列出目录 %s: %s" % (err_text(cur), exc), "检查目录权限")
            entries.sort(key=lambda e: e.name)
            for entry in entries:
                name = entry.name if isinstance(entry.name, bytes) else os.fsencode(entry.name)
                crel = name if not rel else rel + b"/" + name
                parent = rel
                if self.excludes and _excluded(render_bytes(crel), self.excludes):
                    continue
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    kind = "symlink"
                elif stat.S_ISDIR(st.st_mode):
                    kind = "dir"
                elif stat.S_ISREG(st.st_mode):
                    kind = "file"
                else:
                    kind = "special"
                yield WalkEntry(crel, entry.path, st, kind, parent)
                if kind == "dir":
                    stack.append((crel, entry.path))

    def rename_kind(self, entry):
        """rename 侧的 kind 词汇：link / dir / file。"""
        return "link" if entry.kind == "symlink" else entry.kind


def _count_excluded(root_b, patterns):
    """统计被 --exclude 剪掉的**顶层**条目数（仅用于展示）。"""
    if not patterns:
        return 0
    try:
        entries = list(os.scandir(root_b))
    except OSError:
        return 0
    return sum(1 for e in entries if _excluded(render_bytes(os.fsencode(e.name)), patterns))


def walk_tree(root_b, excludes):
    """兼容包装：[(rel, abs, st, kind)]。"""
    return [(e.rel, e.abs, e.st, e.kind) for e in TreeWalker(root_b, excludes).entries()]


# --------------------------------------------------------------------------
# §8 建议命令
# --------------------------------------------------------------------------
def _extract_cmd(archive, target, src=None):
    cmd = "arc extract %s --dest ./out --name-encoding %s" % (archive, target)
    if src is not None:
        cmd += " --from-encoding %s" % src
    return cmd


def suggest_commands(archive, dist):
    """按 4.2.6 与 J-2 产出建议命令 (commands, notes)。规则优先级：1 > 2 > 3 > 4。"""
    notes = []
    if dist[DUAL] == 0:  # 规则 1：无 DUAL，不需要源编码
        return [
            {"target": "gbk", "command": _extract_cmd(archive, "gbk")},
            {"target": "utf-8", "command": _extract_cmd(archive, "utf-8")},
        ], notes
    u8 = dist[UTF8]
    gb = dist[GBK]
    if u8 != gb:  # 规则 2：数量不等，取多者
        src = "utf-8" if u8 > gb else "gbk"
        return [
            {"target": "gbk", "command": _extract_cmd(archive, "gbk", src)},
            {"target": "utf-8", "command": _extract_cmd(archive, "utf-8", src)},
        ], notes
    if u8 > 0:  # 规则 3：相等且都 > 0，两种源都列出
        cmds = []
        for src in ("utf-8", "gbk"):
            for target in ("gbk", "utf-8"):
                cmds.append({"target": target, "command": _extract_cmd(archive, target, src) + "  # 按包内实际源编码选择"})
        notes.append("DUAL 数量 > 0 且 UTF-8 与 GBK 数量相等，无法确定源编码，两种都列出")
        return cmds, notes
    # 规则 4：相等且都为 0
    notes.append("若包内源编码为 GBK，请把 --from-encoding 改为 gbk")
    return [
        {"target": "gbk", "command": _extract_cmd(archive, "gbk", "utf-8")},
        {"target": "utf-8", "command": _extract_cmd(archive, "utf-8", "utf-8")},
    ], notes


SUGGEST_LABEL = {"gbk": "目标机器为 GBK", "utf-8": "目标机器为 UTF-8"}


# --------------------------------------------------------------------------
# §9 inspect
# --------------------------------------------------------------------------
def _issue_item(member, view):
    """成员级 issue（4.7.1 名字对象 + cls/source）。"""
    item = view.to_json()
    item["cls"] = view.cls
    first = None
    for part in view.parts:
        if part.key is not None and part.cls == view.cls:
            first = part.source
            break
    item["source"] = first or "raw"
    return item


def collect_inspect(path, out):
    """inspect 的纯数据收集（扫描时显示进度）。"""
    if not os.path.isfile(path):
        raise ArcError("archive-not-found", "归档不存在: %s" % path, "检查路径是否正确，或使用绝对路径", status="none")
    scan = scan_raw(path)
    tf = open_archive(path)
    try:
        members = iter_members(tf, scan)
    finally:
        tf.close()
    compression = detect_compression(path)
    if not members:
        return {
            "archive": path,
            "format": scan.format,
            "compression": compression,
            "memberCount": 0,
            "uncompressedSize": 0,
            "links": {"symlink": 0, "hardlink": 0},
            "specialFiles": 0,
            "distributionUnit": "member",
            "distribution": dict((k, 0) for k in CLASS_ORDER),
            "issues": [],
            "unsafe": [],
            "suggestedCommands": [],
            "suggestNotes": [],
        }
    links = {"symlink": 0, "hardlink": 0}
    special = 0
    total_size = 0
    dist = dict((k, 0) for k in CLASS_ORDER)
    issues = []
    unsafe = []
    prog = Progress(len(members), out)
    for i, m in enumerate(members):
        prog.update(i + 1)
        total_size += m.size
        if m.kind == "symlink":
            links["symlink"] += 1
        elif m.kind == "hardlink":
            links["hardlink"] += 1
        elif m.kind == "special":
            special += 1
        ok, reason = safe_relpath(m.name_raw)
        view = m.name.view()
        if not ok:
            item = view.to_json()
            item["reason"] = reason
            unsafe.append(item)
        dist[view.cls] += 1
        if view.cls in (DUAL, UNKNOWN):
            issues.append(_issue_item(m, view))
    prog.done()
    commands, notes = suggest_commands(path, dist)
    return {
        "archive": path,
        "format": scan.format,
        "compression": compression,
        "memberCount": len(members),
        "uncompressedSize": total_size,
        "links": links,
        "specialFiles": special,
        "distributionUnit": "member",
        "distribution": dist,
        "issues": issues,
        "unsafe": unsafe,
        "suggestedCommands": commands,
        "suggestNotes": notes,
    }


_FMT_LABEL = {"gnu": "GNU（无 PAX）", "pax": "PAX", "ustar": "ustar", "unknown": "未知"}


def report_inspect(out, data):
    r = TextReport(out)
    r.line("归档：%s" % data["archive"])
    r.kv("压缩", data["compression"])
    r.kv("成员数", "%d" % data["memberCount"])
    r.kv("解压后", fmt_bytes(data["uncompressedSize"]))
    r.kv("格式", _FMT_LABEL.get(data["format"], data["format"]))
    r.kv("链接", "符号链接 %d，硬链接 %d" % (data["links"]["symlink"], data["links"]["hardlink"]))
    r.kv("特殊文件", "%d" % data["specialFiles"])
    r.heading("名字分布（按成员）")

    total = data["memberCount"] or 1
    for key in CLASS_ORDER:
        n = data["distribution"][key]
        r.line("  %-10s %6d 个成员  (%5.1f%%)" % (_CLS_LABEL[key], n, 100.0 * n / total))

    def _by(cls):
        return [it for it in data["issues"] if it["cls"] == cls]

    def render_issue(item):
        r.name_block(label=cls_label(item["cls"]), raw=bytes.fromhex(item["rawHex"]), utf8=item["utf8"], gbk=item["gbk"])

    def render_unsafe(item):
        r.name_block(raw=bytes.fromhex(item["rawHex"]), utf8=item["utf8"], gbk=item["gbk"], extra=("    原因：   %s" % item["reason"],))

    for cls, title in ((UNKNOWN, "UNKNOWN 成员（%d 个；extract 时原样落盘）"), (DUAL, "DUAL 成员（%d 个；extract 时原样落盘，可用 --from-encoding 消解）")):
        items = _by(cls)
        if not items:
            continue
        r.heading(title % len(items))
        for item in items:
            render_issue(item)
    unsafe = data["unsafe"]
    if unsafe:
        r.heading("不安全路径（%d 个）" % len(unsafe))
        for item in unsafe:
            render_unsafe(item)
    if data["suggestedCommands"]:
        r.heading("建议")
        for cmd in data["suggestedCommands"]:
            r.line("  %s：%s" % (SUGGEST_LABEL[cmd["target"]], cmd["command"]))
        for note in data["suggestNotes"]:
            r.line("  %s" % note)


def cmd_inspect(args, out):
    data = collect_inspect(args.archive, out)
    dist = data["distribution"]
    unsafe = data["unsafe"]
    code = 1 if unsafe else (2 if (dist[DUAL] or dist[UNKNOWN]) else 0)
    result = dict((k, v) for k, v in data.items() if k != "suggestNotes")
    finalize(result, code, written=False)
    if code:
        result["status"] = "none"
        if unsafe:
            result["error"] = "%d 个成员含不安全路径" % len(unsafe)
            result["hint"] = "该归档可能来自不可信来源；不要直接解压"
        else:
            result["error"] = "存在 DUAL/UNKNOWN 名字组件，需人工确认"
            result["hint"] = "extract 时这些组件将原样落盘；可用 --from-encoding 消解 DUAL"
    if out.json_mode:
        out.emit_json(result)
    else:
        if not data["memberCount"]:
            out.info("归档：%s" % args.archive)
            out.info("  成员数    0")
            out.info("")
            out.info("空归档（没有任何成员）：无需处理")
        else:
            report_inspect(out, data)
    return code


# --------------------------------------------------------------------------
# §10 extract
# --------------------------------------------------------------------------
class PlannedEntry(object):
    __slots__ = ("member", "name", "conv")

    def __init__(self, member, name, conv):
        self.member = member
        self.name = name
        self.conv = conv


class ExtractPlan(object):
    """extract 的计划层：纯数据 + 冲突预判，dry-run 与 apply 共用。"""

    def __init__(self):
        self.entries = []
        self.unsafe = []
        self.skips = {}
        self.fallbacks = []
        self.counts = {"members": 0, "files": 0, "dirs": 0, "links": 0}
        self.distribution = dict((k, 0) for k in CLASS_ORDER)
        self.link_to = {}

    def exit_code(self, result):
        failed = result.failed if result is not None else []
        skipped = list(self.skips.values()) + (result.skipped if result is not None else [])
        fallback = list(self.fallbacks) + (result.fallbacks if result is not None else [])
        return exit_code(failed, skipped, fallback, result.aborted if result is not None else False)


class RunResult(object):
    __slots__ = ("written", "failed", "skipped", "fallbacks", "aborted", "processed", "remaining", "abort_reason", "warnings")

    def __init__(self):
        self.written = 0
        self.failed = []
        self.skipped = []
        self.fallbacks = []
        self.aborted = False
        self.processed = 0
        self.remaining = 0
        self.abort_reason = None
        self.warnings = []


def exit_code(failed, skipped, fallback, aborted=False):
    """退出码策略（R-06）：0 干净 / 1 错误/中止/失败/跳过 / 2 仅回退。"""
    if aborted or failed or skipped:
        return 1
    if fallback:
        return 2
    return 0


def _fallback_item(name, conv, fb):
    item = name.to_json()
    item["code"] = fb.code
    item["reason"] = FB_TEXT.get(fb.code, fb.code)
    return item


def reload_members(args):
    if not os.path.isfile(args.archive):
        raise ArcError("archive-not-found", "归档不存在: %s" % args.archive, "检查路径是否正确，或使用绝对路径", status="none")
    scan = scan_raw(args.archive)
    tf = open_archive(args.archive)
    try:
        members = iter_members(tf, scan)
    except (tarfile.TarError, EOFError, OSError, UnicodeError) as exc:
        tf.close()
        raise ArcError(
            "archive-invalid",
            "归档成员完整性校验失败（%s）: %s" % (type(exc).__name__, args.archive),
            "该归档可能已截断；请重新获取，或先用 `arc inspect` 检查",
            status="not-written",
        )
    except Exception:
        tf.close()
        raise
    if not members:
        tf.close()
        raise ArcError("archive-invalid", "归档没有任何成员（空归档或已截断）: %s" % args.archive, "先用 `arc inspect` 确认；截断的归档请重新获取", status="none")
    return tf, members


def build_plan(members, dest_b, converter, progress=None):
    """计划层：把成员列表变成可执行的计划（不写盘；仅 lstat 预判目标是否已存在）。"""
    plan = ExtractPlan()
    entries = []
    for m in members:
        if progress is not None:
            progress.update(len(entries) + 1)
        if is_root_member(m.name_raw):
            continue  # "./" 只是解压根的描述
        ok, reason = safe_relpath(m.name_raw)
        if not ok:
            item = m.name.to_json()
            item["reason"] = reason
            plan.unsafe.append(item)
            continue
        conv = converter.convert(m.name)
        if conv.target is None:
            item = m.name.to_json()
            item["reason"] = "parent-directory"
            plan.unsafe.append(item)
            continue
        plan.distribution[m.name.view().cls] += 1
        for fb in conv.fallbacks:
            plan.fallbacks.append(_fallback_item(m.name, conv, fb))
        entries.append(PlannedEntry(m, m.name, conv))
        plan.link_to[m.name_raw] = conv.target
    if plan.unsafe:
        return plan
    conflicts = []
    for index, entry in enumerate(entries):
        exists = entry.member.kind not in ("dir", "special") and lstat_or_none(os.path.join(dest_b, entry.conv.target)) is not None
        conflicts.append({"key": index, "target": entry.conv.target, "exists": exists})
    planner = ConflictPlanner()
    for decision in planner.plan(conflicts):
        if decision.op != OP_WRITE:
            plan.skips[decision.key] = decision
            # 预判跳过：保留键但置 None（硬链接据此区分 link-target-skipped）
            member_raw = entries[decision.key].name.raw
            plan.link_to[member_raw] = None
    plan.entries = entries
    plan.counts = {
        "members": len(entries),
        "files": sum(1 for e in entries if e.member.kind in ("file", "hardlink")),
        "dirs": sum(1 for e in entries if e.member.kind == "dir"),
        "links": sum(1 for e in entries if e.member.kind == "symlink"),
    }
    if progress is not None:
        progress.done()
    return plan


def _write_one(entry, target, dest_b, link_to, converter, result):
    """写一个成员。只影响本成员的问题抛 MemberSkip；环境级问题抛 MemberAbort / OSError。"""
    m = entry.member
    name = entry.name
    ensure_parent(target)
    if m.kind == "dir":
        existing = lstat_or_none(target)
        if existing is None:
            os.mkdir(target)
        elif stat.S_ISLNK(existing.st_mode) or not stat.S_ISDIR(existing.st_mode):
            raise MemberSkip("not-a-directory", "目标位置已被非目录占用: %s" % name.view().utf8)
        return "dir"
    if m.kind != "special" and lstat_or_none(target) is not None:
        raise MemberSkip("target-exists", "目标已存在，不覆盖: %s" % name.view().utf8)
    if m.kind == "file":
        src = m.tf.extractfile(m.info)
        if src is None:
            raise MemberAbort("archive-invalid", "无法读取成员内容: %s" % name.view().utf8)
        with open(target, "xb") as fout:
            shutil.copyfileobj(src, fout, _CHUNK)
        src.close()
        try:
            os.chmod(target, m.mode & 0o7777)
            os.utime(target, (m.mtime, m.mtime))
        except OSError:
            result.warnings.append(dict(name.to_json(), reason="file-attrs"))
        return "file"
    if m.kind == "symlink":
        tgt, fallbacks = converter.convert_link(m.link_raw)
        for fb in fallbacks:
            result.fallbacks.append(dict(name.to_json(), code=fb.code, reason=FB_TEXT[fb.code], kind=fb.code))
        os.symlink(tgt, target)
        return "symlink"
    if m.kind == "hardlink":
        if m.link_raw not in link_to:
            raise MemberSkip("link-target-missing", "硬链接目标不在归档中: %s" % m.name.view().utf8)
        src_rel = link_to[m.link_raw]
        if src_rel is None:
            raise MemberSkip("link-target-skipped", "硬链接目标未解出（可能已被跳过）: %s" % m.name.view().utf8)
        os.link(os.path.join(dest_b, src_rel), target)
        return "hardlink"
    return "special"



def execute_extract(plan, dest, out, result, converter):
    """执行层：创建目标目录 → 五轮写盘 → 目录属性回填；只写进度，不输出逐条结果。"""
    dest_b = os.fsencode(dest)
    created_dest = False
    dirs = []
    written = 0
    if not os.path.isdir(dest_b):
        try:
            os.makedirs(dest_b, exist_ok=True)
            created_dest = True
        except OSError as exc:
            raise ArcError("dest-unwritable", "无法创建目标目录 %s: %s" % (dest, exc), "检查路径与权限", status="not-written")
    progress = Progress(len(plan.entries), out)
    done = 0
    try:
        for kind in GENERIC_KINDS:
            if result.aborted:
                break
            for index, entry in enumerate(plan.entries):
                if result.aborted:
                    break
                if entry.member.kind != kind:
                    continue
                result.processed = index + 1
                if index in plan.skips:
                    continue  # 预判冲突：跳过并继续
                target = os.path.join(dest_b, entry.conv.target)
                try:
                    if not walk_path_is_plain(dest_b, entry.conv.target):
                        raise MemberAbort("unsafe-path", "目标路径中的上级目录是符号链接，拒绝写入以免逃出目标目录: %s" % entry.name.view().utf8)
                    got = _write_one(entry, target, dest_b, plan.link_to, converter, result)
                except MemberSkip as exc:
                    result.skipped.append(dict(entry.name.to_json(), targetHex=entry.conv.target.hex(), code=exc.code, reason=exc.message))
                    continue
                except MemberAbort as exc:
                    result.failed.append(dict(entry.name.to_json(), targetHex=entry.conv.target.hex(), code=exc.code, reason=exc.message))
                    result.aborted = True
                    result.abort_reason = "%s: %s" % (exc.code, exc.message)
                    break
                except OSError as exc:
                    if entry.member.kind == "file" and lstat_or_none(target) is not None:
                        try:
                            os.remove(target)
                        except OSError:
                            pass
                    result.failed.append(dict(entry.name.to_json(), reason="%s: %s" % (type(exc).__name__, exc)))
                    result.aborted = True
                    result.abort_reason = "io-error: %s" % exc
                    break
                if got == "dir":
                    dirs.append((target, entry.member))
                if got in ("dir", "special"):
                    result.processed = index + 1
                if got == "special":
                    result.skipped.append(dict(entry.name.to_json(), targetHex=entry.conv.target.hex(), code="special-file", reason="特殊文件（typeflag=%r）不解封" % entry.member.type))
                    continue
                written += 1
                done += 1
                progress.update(done)
        progress.done()
        for target, m in reversed(dirs):
            try:
                os.chmod(target, m.mode & 0o7777)
                os.utime(target, (m.mtime, m.mtime))
            except OSError:
                result.warnings.append({"rawHex": os.fsencode(target[len(dest_b):]).hex(), "utf8": render_bytes(os.fsencode(target[len(dest_b):])), "gbk": render_bytes(os.fsencode(target[len(dest_b):])), "reason": "dir-attrs"})
    except Exception:
        if created_dest and written == 0:
            shutil.rmtree(dest_b, ignore_errors=True)
        raise
    if created_dest and result.failed and written == 0:
        try:
            os.rmdir(dest_b)
        except OSError:
            pass
    result.written = written
    result.remaining = len(plan.entries) - result.processed if result.aborted else 0


def _entry_extra(item):
    extra = []
    if item.get("targetHex"):
        extra.append("    目标名：  %s" % render_bytes(bytes.fromhex(item["targetHex"])))
    code = item.get("code") or ""
    text = FB_TEXT.get(code)
    if text is None:
        text = item.get("reason") or ""
    extra.append("    原因：    %s%s" % (code, (" —— " + text) if text else ""))
    return extra


def _render_entry(r, item):
    r.name_block(raw=bytes.fromhex(item["rawHex"]), utf8=item["utf8"], gbk=item["gbk"], extra=_entry_extra(item))
    rival = item.get("conflictsWith")
    if rival:
        r.line("    撞名对象：%s" % rival["rawHex"])
        r.line("      UTF-8：  %s" % view_text(rival["utf8"]))
        r.line("      GBK：    %s" % view_text(rival["gbk"]))


def _enc_note(from_encoding):
    return "（--from-encoding %s）" % from_encoding if from_encoding else "（未指定 --from-encoding：DUAL/UNKNOWN 原样落盘）"


def report_plan(r, plan, skipped_json):
    """dry-run 报表：头部已由调用方在扫描前输出，这里只输出清单摘要与明细。"""
    r.kv("成员", "%d（文件 %d，目录 %d，符号链接 %d）" % (plan.counts["members"], plan.counts["files"], plan.counts["dirs"], plan.counts["links"]))
    r.kv("跳过项", "%d" % len(plan.skips))
    r.kv("回退项", "%d" % len(plan.fallbacks))
    r.list_section("跳过项", skipped_json, lambda item: _render_entry(r, item))
    r.list_section("回退项", plan.fallbacks, lambda item: _render_entry(r, item))


def report_run(r, plan, result, skipped_json):
    """apply 报表：汇总 + 全部明细（跳过项 = 预判跳过 + 执行期跳过）。"""
    fallbacks = list(plan.fallbacks) + list(result.fallbacks)
    all_skipped = list(skipped_json) + list(result.skipped)
    r.line("")
    r.line("解压中止" if result.aborted else "解压完成")
    r.kv("已写入", "%d" % result.written)
    r.kv("失败", "%d" % len(result.failed))
    r.kv("跳过", "%d" % len(all_skipped))
    r.kv("回退项", "%d" % len(fallbacks))
    r.list_section("跳过项", all_skipped, lambda item: _render_entry(r, item))
    r.list_section("失败项", result.failed, lambda item: _render_entry(r, item))
    r.list_section("回退项", fallbacks, lambda item: _render_entry(r, item))
    if result.aborted:
        r.abort_block(result.processed, len(plan.entries), result.written, result.abort_reason)
    else:
        r.line("")
        r.line("状态：%s" % ("部分已写盘" if result.written else "未写盘"))


def _result_json(plan, result, skipped_json, args, applied):
    out = {
        "applied": applied,
        "dest": args.dest,
        "nameEncoding": args.name_encoding,
        "fromEncoding": args.from_encoding,
        "counts": dict(plan.counts, fallback=len(plan.fallbacks), skipped=len(skipped_json)),
        "distributionUnit": "member",
        "distribution": plan.distribution,
        "fallback": list(plan.fallbacks) + list(result.fallbacks if applied else []),
        "skipped": list(skipped_json) + (list(result.skipped) if applied else []),
        "failed": list(result.failed),
        "warnings": list(result.warnings),
        "written": result.written,
        "aborted": result.aborted,
        "processed": result.processed,
        "remaining": result.remaining,
        "abortReason": result.abort_reason,
        "memberCount": len(plan.entries),
    }
    return out


def cmd_extract(args, out):
    name_encoding = check_encoding(args.name_encoding)
    from_encoding = check_encoding(args.from_encoding)
    require_posix("extract")
    tf, members = reload_members(args)
    try:
        converter = Converter(name_encoding, from_encoding)
        r = TextReport(out)
        # 头部在扫描开始前输出（决策 4.3.1）；扫描期间只显示进度
        if args.apply:
            r.line("解压（--apply）")
        else:
            r.line("解压计划（dry-run；加 --apply 才写盘）")
        r.kv("目标目录", args.dest)
        r.kv("目标编码", "%s%s" % (name_encoding, _enc_note(from_encoding)))
        plan = build_plan(members, os.fsencode(args.dest), converter, progress=Progress(len(members), out))
        if plan.unsafe:
            r.list_section("不安全路径", plan.unsafe, lambda item: _render_entry(r, item))
            raise ArcError(
                "unsafe-path",
                "归档包含 %d 个不安全路径（父目录引用 / 绝对路径 / 规范化后越出目标目录），已拒绝解压，未写入任何文件" % len(plan.unsafe),
                "该归档可能来自不可信来源；先用 `arc inspect` 查看详情",
                status="not-written",
            )
        skipped_json = []
        for index in sorted(plan.skips):
            entry = plan.entries[index]
            rival = None
            key = plan.skips[index].conflicts_with
            if isinstance(key, int) and 0 <= key < len(plan.entries):
                rival = plan.entries[key].name
            skipped_json.append(conflict_json(plan.skips[index], entry.name, rival))
        result = RunResult()
        if not args.apply:
            report_plan(r, plan, skipped_json)
            code = plan.exit_code(result)
            data = _result_json(plan, result, skipped_json, args, applied=False)
            finalize(data, code, written=False)
            if code:
                if skipped_json:
                    data["error"] = "有 %d 个成员会因目标已存在被跳过" % len(skipped_json)
                    data["hint"] = "换一个空的 --dest，或用 --json 查看跳过清单"
                else:
                    data["error"] = "存在回退项（DUAL/UNKNOWN 将原样落盘）"
                    data["hint"] = "加 --from-encoding 消解 DUAL，或加 --apply 查看实际结果"
            if out.json_mode:
                out.emit_json(data)
            return code
        execute_extract(plan, args.dest, out, result, converter)
        code = plan.exit_code(result)
        data = _result_json(plan, result, skipped_json, args, applied=True)
        finalize(data, code, written=result.written)
        if code == 1:
            if result.aborted:
                data["error"] = "解压已中止（%s）" % (result.abort_reason or "未提供原因")
            else:
                data["error"] = "解压未完全成功（失败 %d，跳过 %d）" % (len(result.failed), len(skipped_json))
            data["hint"] = "查看 failed / skipped / fallback 清单"
        elif code == 2:
            data["error"] = "存在回退项（原样字节）"
            data["hint"] = "加 --from-encoding 消解 DUAL；encode 失败项只能保持原字节"
        if out.json_mode:
            out.emit_json(data)
        report_run(r, plan, result, skipped_json)
        return code
    finally:
        tf.close()


# --------------------------------------------------------------------------
# §11 pack
# --------------------------------------------------------------------------
class PackPlan(object):
    __slots__ = ("entries", "excluded", "errors", "skipped")

    def __init__(self):
        self.entries = []
        self.excluded = 0
        self.errors = []
        self.skipped = []


def _pack_arc_name(rel, pax, from_encoding):
    if pax:
        return "./" + rel.decode(from_encoding)
    return b"./" + rel


def _entry_json(rel):
    view = NameView.of(b"./" + rel)
    return view.to_json()


def plan_pack(root_b, excludes, pax, from_encoding):
    """遍历 + PAX 编码校验（不写盘）。"""
    plan = PackPlan()
    entries = walk_tree(root_b, excludes)
    plan.excluded = _count_excluded(root_b, excludes)
    for rel, abs_b, st, kind in entries:
        if kind == "special":
            item = _entry_json(rel)
            item["code"] = "special-file"
            item["reason"] = "特殊文件不打包"
            plan.skipped.append(item)
            continue
        plan.entries.append((rel, abs_b, st, kind))
    if pax:
        for rel, abs_b, st, kind in plan.entries:
            if try_decode(rel, from_encoding) is None:
                plan.errors.append((NameView.of(b"./" + rel), None))
            if kind == "symlink":
                tgt_b = os.readlink(abs_b)
                if try_decode(tgt_b, from_encoding) is None:
                    plan.errors.append((NameView.of(b"./" + rel), NameView.of(tgt_b)))
    return plan


def report_pack(r, archive, plan, pax, applied):
    if applied:
        r.line("打包完成")
    else:
        r.line("打包计划（dry-run；加 --apply 才写文件）")
    r.kv("归档", archive)
    r.kv("条目", "%d（PAX %s）" % (len(plan.entries) + (0 if pax else 1), "on" if pax else "off"))
    r.kv("排除", "%d" % plan.excluded)

    def render(item):
        extra = ("    原因：    %s —— %s" % (item["code"], item["reason"]),)
        r.name_block(raw=bytes.fromhex(item["rawHex"]), utf8=item["utf8"], gbk=item["gbk"], extra=extra)

    r.list_section("条目", plan.entries, lambda e: r.name_block(name=NameView.of(b"./" + e[0])))
    r.list_section("跳过项", plan.skipped, render)


def execute_pack(archive, plan, pax, from_encoding):
    """写归档（先写临时文件，成功后原子替换）；返回写入的条目数。"""
    tmp = archive + ".arc-tmp"
    try:
        with TarWriter(tmp, pax=pax, compress="gz") as w:
            if not pax:
                w.add_dir(b"./")
            for rel, abs_b, st, kind in plan.entries:
                arc_name = _pack_arc_name(rel, pax, from_encoding)
                if kind == "dir":
                    # 目录成员名以 "/" 结尾（与 v1.1 行为一致：空目录也要能被识别为目录）
                    w.add_dir(arc_name + "/" if isinstance(arc_name, str) else arc_name + b"/", st)
                elif kind == "file":
                    try:
                        w.add_file(arc_name, abs_b, st)
                    except (ValueError, tarfile.TarError) as exc:
                        raise ArcError(
                            "name-too-long",
                            "成员名无法写入归档（%s）: %s" % (exc, NameView.of(rel).utf8),
                            "缩短该路径，或先把目录移到更浅的位置",
                            status="not-written",
                        )
                else:
                    tgt = os.readlink(abs_b)
                    if pax:
                        tgt = tgt.decode(from_encoding)
                    w.add_symlink(arc_name, tgt, st)
        os.replace(tmp, archive)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return len(plan.entries) + (0 if pax else 1)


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
    if not os.path.isdir(args.dir):
        raise ArcError("dir-not-found", "目录不存在: %s" % args.dir, "检查路径是否正确", status="none")
    excludes = list(args.exclude or [])
    if args.exclude_vcs:
        excludes.extend(VCS_PATTERNS)
    plan = plan_pack(os.fsencode(args.dir), excludes, pax, from_encoding)
    r = TextReport(out)
    if plan.errors:
        for name, target in plan.errors:
            line = "[ERROR] 无法按 %s 解码: %s" % (from_encoding, name.utf8)
            if target is not None:
                line += " -> %s" % target.utf8
            out.info(line)
        raise ArcError(
            "encode-invalid",
            "%d 个名字无法按 %s 解码，未生成归档" % (len(plan.errors), from_encoding),
            "确认源编码（utf-8 或 gbk），或改用 --pax off 原样打包",
            status="not-written",
        )
    result = {
        "ok": True,
        "archive": args.archive,
        "pax": "on" if pax else "off",
        "fromEncoding": from_encoding if pax else None,
        "entries": len(plan.entries) + (0 if pax else 1),
        "excluded": plan.excluded,
        "compression": "gzip",
        "applied": bool(args.apply),
        "skipped": list(plan.skipped),
    }
    if not args.apply:
        report_pack(r, args.archive, plan, pax, applied=False)
        if out.json_mode:
            out.emit_json(result)
        return 0
    execute_pack(args.archive, plan, pax, from_encoding)
    report_pack(r, args.archive, plan, pax, applied=True)
    if out.json_mode:
        out.emit_json(result)
    return 0


# --------------------------------------------------------------------------
# §12 rename
# --------------------------------------------------------------------------
class DirItem(object):
    """一个目录项；rel 为遍历得到的原始完整相对路径（改名顺序与折叠的依据）。"""

    __slots__ = ("parent", "name", "kind", "rel")

    def __init__(self, parent, name, kind, rel=None):
        self.parent = parent
        self.name = name
        self.kind = kind
        self.rel = rel if rel is not None else (parent + b"/" + name.raw if parent else name.raw)


class RenameDecision(object):
    """一条改名决策：rel 为原始完整路径，new_name 为新的 basename（None = 不改名）。"""

    __slots__ = ("op", "parent", "kind", "rel", "new_name", "reason")

    def __init__(self, op, parent, kind, rel, new_name=None, reason=None):
        self.op = op
        self.parent = parent
        self.kind = kind
        self.rel = rel
        self.new_name = new_name
        self.reason = reason

    def target(self):
        """本条目自身的最终路径（父目录若也改名，由执行层另行折叠）。"""
        if self.new_name is None:
            return self.rel
        cut = self.rel.rfind(b"/")
        prefix = self.rel[: cut + 1] if cut >= 0 else b""
        return prefix + self.new_name


RENAME_SKIP_TEXT = {
    "skip-unresolved": "DUAL/UNKNOWN 无法消解",
    "skip-encode": "目标编码无法表示",
    "skip-cycle": "循环改名",
    "skip-conflict": "目标名已被占用或撞名",
}


def plan_renames(items, to_encoding, from_encoding=None):
    """rename 的纯冲突/环计划器（决策文档 §5.4：无 --force、无临时名中转）。

    按目录分组判定同名冲突与环；DUAL 由 --from-encoding 消解，未消解的 DUAL/UNKNOWN
    与目标编码无法表示的项一律跳过并报告。
    """
    by_dir = {}
    order = []
    for it in items:
        if it.parent not in by_dir:
            by_dir[it.parent] = []
            order.append(it.parent)
        by_dir[it.parent].append(it)
    decisions = []
    for parent in order:
        group = by_dir[parent]
        old_names = set(it.name.raw for it in group)
        new_of = {}
        info_of = {}
        for it in group:
            info = resolve_component(it.name.raw, None, from_encoding)
            info_of[it.name.raw] = info
            raw_new = _rename_target(info, to_encoding)
            if raw_new is not None:
                cut = raw_new.rfind(b"/")
                if cut >= 0:
                    raw_new = raw_new[cut + 1:]
            new_of[it.name.raw] = raw_new
        entries = []
        for it in group:
            new = new_of[it.name.raw]
            if new is None or new == it.name.raw:
                entries.append({"key": it.name.raw, "target": None})
                continue
            # 环：本项的目标是另一项的**当前**名字，而那一项自身也要改名。
            partner = new_of.get(new) if new in old_names else None
            is_cycle = partner is not None and partner != new
            occupied = new in old_names and not is_cycle
            entries.append({"key": it.name.raw, "target": new, "exists": occupied, "cycle": is_cycle, "cycleWith": new if is_cycle else None})
        planned = dict((d.key, d) for d in ConflictPlanner().plan(entries))
        for it in group:
            info = info_of[it.name.raw]
            new = new_of[it.name.raw]
            decision = planned[it.name.raw]
            if new is None:
                op = "skip-unresolved" if info.unicode is None else "skip-encode"
            elif new == it.name.raw:
                op = "none"
            elif decision.op in (OP_SKIP_DUPLICATE, OP_SKIP_EXISTS):
                op = "skip-conflict"
            elif decision.op == OP_SKIP_CYCLE:
                op = "skip-cycle"
            else:
                op = "rename"
            decisions.append(RenameDecision(op, parent, it.kind, it.rel, new if op == "rename" else None))
    return decisions


def _rename_target(info, to_encoding):
    """目录项新名字的字节；None = 本项不改名（DUAL/UNKNOWN 未消解或目标编码表示不了）。"""
    if info.cls == ASCII:
        return info.raw
    if info.unicode is None:
        return None
    try:
        return info.unicode.encode(to_encoding)
    except UnicodeEncodeError:
        return None


def scan_dir_tree(root_b, from_encoding):
    """兼容包装（rename 用）：[DirItem]。"""
    walker = TreeWalker(root_b, from_encoding=from_encoding)
    return [DirItem(e.parent, e.name, walker.rename_kind(e), e.rel) for e in walker.entries()]


def _fold(path, dir_map):
    """把路径按 dir_map（原路径 → 改名后路径）中最长的前缀替换。"""
    for old in sorted(dir_map, key=len, reverse=True):
        if path == old or path.startswith(old + b"/"):
            return dir_map[old] + path[len(old):]
    return path


def rename_moves(decisions):
    """把决策展开为实际文件系统移动（顺序即执行顺序），返回 [(src_rel, dst_rel, decision)]。

    与 v1.1 一致：**目录按深度降序**先改名（子目录先改，父目录后改；父目录改名后
    其下内容随之移动），随后文件/链接按已完成的目录改名折叠后的路径移动。
    父目录被跳过的条目保持原地。
    """
    ordered = sorted(decisions, key=lambda d: (d.rel.count(b"/"), d.rel), reverse=True)
    dir_map = {}
    for d in ordered:
        if d.op != "rename" or d.kind != "dir":
            continue
        cut = d.rel.rfind(b"/")
        parent = d.rel[:cut] if cut >= 0 else b""
        moved_parent = _fold(parent, dir_map)
        if moved_parent:
            dir_map[d.rel] = moved_parent + b"/" + d.new_name
        else:
            dir_map[d.rel] = d.new_name
    skipped = []
    for d in decisions:
        if d.op not in ("rename", "none") and d.kind == "dir":
            skipped.append(d.rel)
    moves = []
    for d in ordered:
        if d.op != "rename" or d.kind != "dir":
            continue
        cut = d.rel.rfind(b"/")
        if cut >= 0:
            one_new = d.rel[: cut + 1] + d.new_name
        else:
            one_new = d.new_name
        # 祖先前缀若已改名，源路径改用改名后的前缀？——目录按深度降序，祖先尚未改名
        moves.append((d.rel, one_new, d))
    for d in ordered:
        if d.op != "rename" or d.kind == "dir":
            continue
        skip = False
        for s_ in skipped:
            if d.rel.startswith(s_ + b"/"):
                skip = True
                break
        if skip:
            continue
        cut = d.rel.rfind(b"/")
        if cut >= 0:
            parent = d.rel[:cut]
            src_rel = _fold(d.rel, dir_map)
            moved_parent = _fold(parent, dir_map)
            dst_rel = moved_parent + b"/" + d.new_name
        else:
            src_rel = d.rel
            dst_rel = d.new_name
        if src_rel != dst_rel:
            moves.append((src_rel, dst_rel, d))
    return moves


def execute_renames(root_b, decisions):
    """执行改名（规则见 rename_moves）；返回 (renamed, failed)，失败项为 (decision, exc)。"""
    renamed = []
    failed = []
    moves = rename_moves(decisions)
    for src_rel, dst_rel, d in moves:
        try:
            if lstat_or_none(os.path.join(root_b, dst_rel)) is not None:
                raise OSError(errno.EEXIST, "目标已存在")
            os.rename(os.path.join(root_b, src_rel), os.path.join(root_b, dst_rel))
            renamed.append((src_rel, dst_rel))
        except OSError as exc:
            failed.append((d, exc))
    return renamed, failed


def cmd_rename(args, out):
    to_encoding = check_encoding(args.to_encoding)
    from_encoding = check_encoding(args.from_encoding)
    require_posix("rename")
    if not os.path.isdir(args.dir):
        raise ArcError("dir-not-found", "目录不存在: %s" % args.dir, "检查路径是否正确", status="none")
    root_b = os.fsencode(args.dir)
    walker = TreeWalker(root_b, from_encoding=from_encoding)
    items = [DirItem(e.parent, e.name, walker.rename_kind(e), e.rel) for e in walker.entries()]
    decisions = plan_renames(items, to_encoding, from_encoding)
    for d in decisions:
        if d.op != "rename":
            continue
        src = os.path.join(root_b, d.rel)
        dst = os.path.join(root_b, d.target())
        s = lstat_or_none(src)
        t = lstat_or_none(dst)
        if t is not None and s is not None and (s.st_ino, s.st_dev) == (t.st_ino, t.st_dev):
            d.op = "none"
            d.new_name = None
    planned = [(m[0], m[1]) for m in rename_moves(decisions)]
    renamed = []
    failed = []
    if args.apply:
        renamed, failed = execute_renames(root_b, decisions)
    renamed_json = [{"from": Name(a).to_json(), "to": Name(b).to_json()} for a, b in renamed]
    failed_json = [dict(Name(d.rel).to_json(), code="io-error", reason="%s: %s" % (type(exc).__name__, exc)) for d, exc in failed]
    skipped_json = [dict(Name(d.rel).to_json(), code=d.op, reason=RENAME_SKIP_TEXT.get(d.op, d.op)) for d in decisions if d.op not in ("rename", "none")]
    result = {
        "applied": bool(args.apply),
        "dir": args.dir,
        "toEncoding": to_encoding,
        "fromEncoding": from_encoding,
        "renamed": renamed_json,
        "planned": [{"from": Name(a).to_json(), "to": Name(b).to_json()} for a, b in planned],
        "skipped": skipped_json,
        "failed": failed_json,
    }
    r = TextReport(out)
    if not args.apply:
        r.line("改名（%d 项）" % len(planned))
        for a, b in planned:
            r.line("  %s  ->  %s" % (a.hex(), Name(b).view().text_for(to_encoding)))
        for item in skipped_json:
            r.line("  %s  跳过（%s）" % (item["rawHex"], RENAME_SKIP_TEXT.get(item["code"], item["code"])))
        code = exit_code([], skipped_json, [])
        finalize(result, code, written=False)
        if code:
            result["error"] = "存在无法安全改名的条目（冲突/环/无法消解）"
            result["hint"] = "查看 skipped 清单；确认后用 --from-encoding 消解 DUAL"
        if out.json_mode:
            out.emit_json(result)
        return code
    code = exit_code(failed_json, skipped_json, [])
    finalize(result, code, written=len(renamed_json))
    if code:
        result["error"] = "改名未完全成功（%d 个失败）" % len(failed_json) if code == 1 else "存在跳过项"
        result["hint"] = "查看 failed / skipped 清单"
    if out.json_mode:
        out.emit_json(result)
    r.line("改名 %d，失败 %d，跳过 %d" % (len(renamed_json), len(failed_json), len(skipped_json)))
    return code


# --------------------------------------------------------------------------
# §13 CLI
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
    pi.add_argument("archive", help="归档路径（tar / tar.gz / tar.bz2 / tar.xz）")

    pe = sub.add_parser("extract", parents=[write], formatter_class=_HexFmt, help="按目标编码解压（默认 dry-run；仅 POSIX）")
    pe.add_argument("archive", help="归档路径")
    pe.add_argument("--dest", required=True, help="解压目标目录")
    pe.add_argument("--name-encoding", required=True, help="目标编码：utf-8 或 gbk")
    pe.add_argument("--from-encoding", default=None, help="DUAL 成员的源编码：utf-8 或 gbk（可选）")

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
    pr.add_argument("--from-encoding", default=None, help="DUAL 名字的源编码：utf-8 或 gbk（可选）")
    return p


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
