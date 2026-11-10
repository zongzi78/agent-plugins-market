#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""arc - archive-name-safe: safe inspection / extraction / packing / renaming of
archive members whose file-name bytes may be UTF-8, GBK or mixed.

Single file, standard library only, Python 3.9+ (no 3.10-only syntax).
All user-facing text is Chinese; JSON keys are English camelCase.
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

ARC_VERSION = "1.0.0"
NAME_ENCODINGS = ("utf-8", "gbk")
_CHUNK = 1024 * 1024

ASCII, UTF8, GBK, DUAL, UNKNOWN = "ascii", "utf8", "gbk", "dual", "unknown"
_CLS_LABEL = {ASCII: "ASCII", UTF8: "UTF-8", GBK: "GBK", DUAL: "DUAL", UNKNOWN: "UNKNOWN"}


class ArcError(Exception):
    """A user-facing error: what / where / why / what-to-do / whether written."""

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


# --------------------------------------------------------------------------
# 输出层
# --------------------------------------------------------------------------
def reconfig_io():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass


def hexs(raw):
    return raw.hex()


def disp(text):
    """Human-readable form of a possibly-surrogate string (never raises)."""
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "surrogateescape")
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def finalize(result, code, written):
    """JSON + exit-code contract (decision doc §4.4).

    exit 0: ok=true, no extra keys.
    exit 2: ok=true (the command succeeded) + exitCode + status + error/hint.
    exit 1: ok=false + exitCode + status (partial when something was written).
    """
    result["ok"] = code != 1
    if code:
        result["exitCode"] = code
        if written:
            result["status"] = "partial"  # something may already be on disk
        elif code == 1:
            result["status"] = "not-written"
        else:
            result["status"] = "not-written"  # exit 2 and nothing written
    return result


class Out(object):
    def __init__(self, json_mode=False, verbose=False):
        self.json_mode = json_mode
        self.verbose = verbose
        self.verbose_rows = []

    def info(self, line=""):
        sys.stderr.write(line + "\n")
        sys.stderr.flush()

    def detail(self, line):
        if self.json_mode:
            if self.verbose:
                self.verbose_rows.append(line)
        elif self.verbose:
            self.info(line)

    def emit_json(self, obj):
        if self.verbose and self.verbose_rows and "verbose" not in obj:
            obj = dict(obj)
            obj["verbose"] = self.verbose_rows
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


class Progress(object):
    """Single-line in-place progress on stderr; only TTY and more than 1000 items."""

    def __init__(self, total, out, enabled=True):
        self.total = total
        self.enabled = (
            enabled and total > 1000 and not out.json_mode and not out.verbose and _isatty(sys.stderr)
        )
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


def _isatty(stream):
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


# --------------------------------------------------------------------------
# 字节工具
# --------------------------------------------------------------------------
def try_decode(raw, enc):
    try:
        return raw.decode(enc)
    except (UnicodeDecodeError, LookupError):
        return None


def classify(raw):
    """Return (cls, text) for a raw name component (decision doc §4.1)."""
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
    """Recover raw bytes from a surrogateescape-decoded string."""
    return text.encode("utf-8", "surrogateescape")


def text_of(raw):
    """Decode raw bytes for writing paths / display (surrogateescape keeps bytes)."""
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


# --------------------------------------------------------------------------
# 名称模型
# --------------------------------------------------------------------------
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
    """Return the PAX value for component `index` as a str, or None."""
    if not pax_path:
        return None
    comps = split_components(raw_of(pax_path))
    if len(comps) != n_components:
        return None
    return text_of(comps[index])


def resolve_component(raw, pax_comp=None, from_encoding=None):
    """Resolve one path component (decision doc §5.2 + plan D-03)."""
    cls, text = classify(raw)
    if cls == UNKNOWN and pax_comp is not None:
        cand = raw_of(pax_comp) if has_surrogates(pax_comp) else pax_comp.encode("utf-8")
        c2, t2 = classify(cand)
        if c2 != UNKNOWN:
            return NameInfo(raw, c2, t2, "pax")
    if cls == DUAL and from_encoding is not None:
        return NameInfo(raw, cls, raw.decode(from_encoding), "raw")
    return NameInfo(raw, cls, text, "raw")


def resolve_name(name_raw, pax_path=None, from_encoding=None, with_pax=True):
    comps = split_components(name_raw)
    infos = []
    for i, comp in enumerate(comps):
        pc = pax_component(pax_path, i, len(comps)) if with_pax else None
        infos.append(resolve_component(comp, pc, from_encoding))
    return infos


def encode_component(info, name_encoding):
    """Return (bytes, fell_back). ASCII keeps its bytes; others are re-encoded."""
    if info.cls == ASCII:
        return info.raw, False
    if info.unicode is None:
        return info.raw, False
    try:
        return encode_target(info.unicode, name_encoding), False
    except UnicodeEncodeError:
        return info.raw, True


# --------------------------------------------------------------------------
# 路径安全
# --------------------------------------------------------------------------
def normalize_rel(name_bytes):
    """Collapse '.' / '..'; return (components, escaped_out_of_root)."""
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
    """True only for entries that name the extraction root itself: "." or "./"."""
    return name_bytes in (b".", b"./")


def name_bytes_unreadable(raw):
    """True when name[] bytes carry no trustworthy information.

    Either they are not valid UTF-8/GBK at all (UNKNOWN) or they contain a '?'
    placeholder: Python's tarfile replaces non-UTF-8 names with '?' when
    writing a PAX header (the real name then lives only in the PAX `path`).
    Any '?' counts: it cannot be told apart from a real one, and a real '?'
    name is present in the PAX value as well, so preferring PAX is lossless.
    """
    if not raw:
        return True
    if b"?" in raw:
        return True
    return classify(raw)[0] == UNKNOWN


def safe_relpath(name_bytes):
    """Return (ok, reason). '..' that escapes after normalisation is unsafe;
    'a/../b' and '..txt' are fine (decision doc §5.2)."""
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


# --------------------------------------------------------------------------
# 平台层
# --------------------------------------------------------------------------
def can_write_raw_bytes():
    return os.name == "posix"


def require_posix(subcmd):
    if not can_write_raw_bytes():
        raise PlatformUnsupported(subcmd)


# --------------------------------------------------------------------------
# 归档读写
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
    """Raw 512-byte-header scan result (tarfile hides PAX members' name[] bytes)."""

    def __init__(self):
        self.names = []
        self.links = []
        self.types = []
        self.pax = []
        self.format = "unknown"


def _invalid(path, detail, hint="确认文件完整；本工具只支持 tar / tar.gz / tar.bz2 / tar.xz"):
    return ArcError("archive-invalid", "归档无效（%s）: %s" % (detail, path), hint)


def scan_raw(path):
    """Recover name[] bytes, linknames and the original format from raw headers."""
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
                    saw_ustar = True  # POSIX ustar (b"ustar\x00" + b"00")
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
        if info.isdir():
            self.kind = "dir"
        elif info.issym():
            self.kind = "symlink"
        elif info.islnk():
            self.kind = "hardlink"
        elif info.isfile():
            self.kind = "file"
        else:
            self.kind = "special"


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
        # PAX names are the declared, UTF-8 values (the name[] field may hold a
        # truncated/ASCII copy). Only UNKNOWN components fall back to PAX
        # (decision doc §4.2), which resolve_component() handles.
        name_raw = scan.names[i] if use_raw else raw_of(info.name)
        if pax.get("path") is not None and name_bytes_unreadable(name_raw):
            # decision doc §4.2: name[] stays the main path; PAX path only
            # rescues members whose name[] bytes are unreadable (D-14).
            name_raw = pax["path"]
        link_raw = scan.links[i] if use_raw else (raw_of(info.linkname) if info.linkname else b"")
        if pax.get("linkpath") is not None and name_bytes_unreadable(link_raw):
            link_raw = pax["linkpath"]
        out.append(Member(info, name_raw, link_raw, pax, tf))
    return out


class TarWriter(object):
    """Writes names to the archive.

    pax=False (GNU): names are given as raw bytes through a surrogateescape
    string, so name[] keeps the original bytes (zero decode / zero loss).
    pax=True: names must be real Unicode (the caller decoded them from
    --from-encoding), so tarfile writes a UTF-8 `path` PAX record as the PAX
    specification requires.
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


# --------------------------------------------------------------------------
# 通用工具
# --------------------------------------------------------------------------
def fmt_bytes(n):
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (val, unit))
        val /= 1024.0
    return "%d B" % n


def lstat_or_none(path):
    try:
        return os.lstat(path)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        raise


def ensure_parent(target):
    parent = os.path.dirname(target)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)


def walk_path_is_plain(root_b, rel_b):
    """True when every intermediate directory under root is a real directory
    (never a symlink), so a later open()/mkdir() cannot escape the root."""
    parts = rel_b.split(b"/")[:-1]
    cur = root_b
    for part in parts:
        if not part:
            continue
        cur = os.path.join(cur, part)
        st = lstat_or_none(cur)
        if st is None:
            return True  # missing parents will be created as real dirs
        if not stat.S_ISDIR(st.st_mode):
            return False
    return True


def failure(target_rel, exc):
    return {"path": disp(text_of(target_rel)) if isinstance(target_rel, bytes) else disp(target_rel), "reason": "%s: %s" % (type(exc).__name__, exc)}


# --------------------------------------------------------------------------
# inspect
# --------------------------------------------------------------------------
def cmd_inspect(args, out):
    path = args.archive
    if not os.path.isfile(path):
        raise ArcError("archive-not-found", "归档不存在: %s" % path, "检查路径是否正确，或使用绝对路径", status="none")
    scan = scan_raw(path)
    tf = open_archive(path)
    try:
        members = iter_members(tf, scan)
    finally:
        tf.close()
    dist = {ASCII: 0, UTF8: 0, GBK: 0, DUAL: 0, UNKNOWN: 0}
    if not members:
        result = {
            "ok": True,
            "archive": path,
            "format": scan.format,
            "compression": detect_compression(path),
            "memberCount": 0,
            "uncompressedSize": 0,
            "links": {"symlink": 0, "hardlink": 0},
            "specialFiles": 0,
            "distribution": dist,
            "issues": [],
            "unsafe": [],
            "suggestedCommand": "",
        }
        if out.json_mode:
            out.emit_json(result)
        else:
            out.info("归档：%s" % path)
            out.info("  成员数    0")
            out.info("")
            out.info("空归档（没有任何成员）：无需处理")
        return 0
    issues = []
    unsafe = []
    links = {"symlink": 0, "hardlink": 0}
    special = 0
    total_size = 0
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
        if not ok:
            unsafe.append({"path": disp(text_of(m.name_raw)), "reason": reason, "rawHex": hexs(m.name_raw)})
        infos = [] if is_root_member(m.name_raw) else resolve_name(m.name_raw, m.pax_path, None)
        for comp, info in zip(split_components(m.name_raw), infos):
            if comp == b".":
                continue  # "./" prefix, not a real name component
            dist[info.cls] += 1
            if info.cls in (DUAL, UNKNOWN):
                item = {
                    "path": disp(text_of(m.name_raw)),
                    "component": disp(text_of(info.raw)),
                    "cls": info.cls,
                    "rawHex": hexs(info.raw),
                    "source": info.source,
                }
                if info.cls == DUAL:
                    item["asUtf8"] = disp(info.raw.decode("utf-8"))
                    item["asGbk"] = disp(info.raw.decode("gbk"))
                else:
                    item["hint"] = "既非合法 UTF-8，也非合法 GBK"
                    if info.source == "pax":
                        item["paxValue"] = disp(info.unicode)
                issues.append(item)
        rendered = []
        for info in infos:
            shown = info.raw if isinstance(info.raw, bytes) else os.fsencode(info.raw)
            if info.cls == ASCII:
                rendered.append(disp(shown))
            elif info.cls == UTF8:
                rendered.append(disp(info.unicode))
            elif info.cls == GBK:
                rendered.append("%s（GBK: %s）" % (disp(shown), disp(info.unicode)))
            elif info.cls == DUAL:
                rendered.append("%s（DUAL: UTF-8=%s | GBK=%s）" % (disp(shown), disp(shown.decode("utf-8")), disp(shown.decode("gbk"))))
            elif info.source == "pax":
                rendered.append("%s（PAX 兜底: %s）" % (disp(shown), disp(info.unicode)))
            else:
                rendered.append("%s（UNKNOWN）" % disp(shown))
        out.detail("[%s] %s" % (m.kind, "/".join(rendered)))
    prog.done()
    compression = detect_compression(path)
    result = {
        "ok": True,
        "archive": path,
        "format": scan.format,
        "compression": compression,
        "memberCount": len(members),
        "uncompressedSize": total_size,
        "links": links,
        "specialFiles": special,
        "distribution": dist,
        "issues": issues,
        "unsafe": unsafe,
        "suggestedCommand": suggest_command(path, dist),
    }
    code = 1 if unsafe else (2 if (dist[DUAL] or dist[UNKNOWN]) else 0)
    # §4.4: exit 1 = error, exit 2 = succeeded with items to review.
    result["status"] = "none"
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
        render_inspect_human(out, result)
    if unsafe:
        return 1
    if dist[DUAL] or dist[UNKNOWN]:
        return 2
    return 0


def suggest_command(path, dist):
    order = [(ASCII, "ascii"), (UTF8, "utf-8"), (GBK, "gbk"), (DUAL, "dual"), (UNKNOWN, "unknown")]
    top = max(order, key=lambda kv: (dist[kv[0]], ASCII == kv[0], UTF8 == kv[0]))[1]
    if top in ("ascii", "utf-8"):
        return "arc extract %s --dest ./out --name-encoding utf-8" % path
    if top == "gbk":
        return "arc extract %s --dest ./out --name-encoding gbk" % path
    return "arc extract %s --dest ./out --name-encoding gbk  # 按你的目标系统选择" % path


def render_inspect_human(out, result):
    out.info("归档：%s" % result["archive"])
    out.info("  压缩      %s" % result["compression"])
    out.info("  成员数    %d" % result["memberCount"])
    out.info("  解压后    %s" % fmt_bytes(result["uncompressedSize"]))
    fmt_label = {"gnu": "GNU（无 PAX）", "pax": "PAX", "ustar": "ustar", "unknown": "未知"}
    out.info("  格式      %s" % fmt_label.get(result["format"], result["format"]))
    out.info("  链接      符号链接 %d，硬链接 %d" % (result["links"]["symlink"], result["links"]["hardlink"]))
    out.info("  特殊文件  %d" % result["specialFiles"])
    out.info("")
    out.info("名字分布（按路径组件）")
    total = sum(result["distribution"].values()) or 1
    for key in (ASCII, UTF8, GBK, DUAL, UNKNOWN):
        n = result["distribution"][key]
        out.info("  %-8s %6d  (%5.1f%%)" % (_CLS_LABEL[key], n, 100.0 * n / total))
    for key, title in (
        (UNKNOWN, "UNKNOWN 成员（extract 时将原样落盘）"),
        (DUAL, "DUAL 成员（extract 时默认原样落盘，可用 --from-encoding 指定）"),
    ):
        items = [it for it in result["issues"] if it["cls"] == key]
        if not items:
            continue
        out.info("")
        out.info(title)
        for item in items:
            out.info("  %s" % item["path"])
            out.info("    组件      %s" % item["component"])
            out.info("    原始字节  %s" % item["rawHex"])
            if key == DUAL:
                out.info('    as UTF-8: "%s"' % item["asUtf8"])
                out.info('    as GBK  : "%s"' % item["asGbk"])
            else:
                out.info("    提示      %s" % item.get("hint", ""))
                if item.get("paxValue"):
                    out.info("    PAX 兜底  %s" % item["paxValue"])
    if result["unsafe"]:
        out.info("")
        out.info("不安全路径")
        for item in result["unsafe"]:
            out.info("  %s   (%s)" % (item["path"], item["reason"]))
    out.info("")
    out.info("建议")
    out.info("  %s" % result["suggestedCommand"])


# --------------------------------------------------------------------------
# extract
# --------------------------------------------------------------------------
def build_final_rel(m, name_encoding, from_encoding):
    """Return (final_rel_bytes, fell_back, infos) for one member."""
    comps = split_components(m.name_raw)
    infos = []
    outs = []
    fell = False
    for i, comp in enumerate(comps):
        pc = pax_component(m.pax_path, i, len(comps)) if m.pax_path else None
        info = resolve_component(comp, pc, from_encoding)
        data, fb = encode_component(info, name_encoding)
        outs.append(data)
        fell = fell or fb
        infos.append(info)
    return b"/".join(outs), fell, infos


def reload_members(args):
    if not os.path.isfile(args.archive):
        raise ArcError("archive-not-found", "归档不存在: %s" % args.archive, "检查路径是否正确，或使用绝对路径", status="none")
    scan = scan_raw(args.archive)
    tf = open_archive(args.archive)
    try:
        members = iter_members(tf, scan)
    except Exception:
        tf.close()
        raise
    if not members:
        tf.close()
        raise ArcError("archive-invalid", "归档没有任何成员（空归档或已截断）: %s" % args.archive, "先用 `arc inspect` 确认；截断的归档请重新获取", status="none")
    return tf, members


def cmd_extract(args, out):
    name_encoding = check_encoding(args.name_encoding)
    from_encoding = check_encoding(args.from_encoding)
    require_posix("extract")
    tf, members = reload_members(args)
    try:
        plan = []
        unsafe = []
        fallback = []
        dist = {ASCII: 0, UTF8: 0, GBK: 0, DUAL: 0, UNKNOWN: 0}
        link_map = {}
        for m in members:
            if is_root_member(m.name_raw):
                continue  # "./" entries only describe the root dir
            ok, reason = safe_relpath(m.name_raw)
            if not ok:
                unsafe.append({"path": disp(text_of(m.name_raw)), "reason": reason, "rawHex": hexs(m.name_raw)})
                continue
            final_rel, fell, infos = build_final_rel(m, name_encoding, from_encoding)
            comps, escaped = normalize_rel(final_rel)
            if escaped or not comps:
                unsafe.append({"path": disp(text_of(m.name_raw)), "reason": "parent-directory", "rawHex": hexs(m.name_raw)})
                continue
            if not comps:
                continue  # encoded name collapses to the root (e.g. "./")
            final_rel = b"/".join(comps)
            for info in infos:
                dist[info.cls] += 1
            if fell:
                fallback.append({"path": disp(text_of(m.name_raw)), "cls": "encode-failed", "rawHex": hexs(m.name_raw)})
            for info in infos:
                if info.cls == DUAL and from_encoding is not None:
                    continue  # resolved explicitly, not a fallback
                if info.cls in (DUAL, UNKNOWN):
                    fallback.append(
                        {
                            "path": disp(text_of(m.name_raw)),
                            "component": disp(text_of(info.raw)),
                            "cls": info.cls,
                            "rawHex": hexs(info.raw),
                        }
                    )
            link_map[m.name_raw] = final_rel
            plan.append((m, final_rel, infos))
        if unsafe:
            for item in unsafe:
                out.info("[UNSAFE] %s  (%s)  原始字节 %s" % (item["path"], item["reason"], item["rawHex"]))
            raise ArcError(
                "unsafe-path",
                "归档包含 %d 个不安全路径（父目录引用 / 绝对路径 / 规范化后越出目标目录），已拒绝解压，未写入任何文件" % len(unsafe),
                "该归档可能来自不可信来源；先用 `arc inspect` 查看详情",
                status="not-written",
            )
        counts = {
            "members": len(plan),
            "files": sum(1 for p in plan if p[0].kind in ("file", "hardlink")),
            "dirs": sum(1 for p in plan if p[0].kind == "dir"),
            "links": sum(1 for p in plan if p[0].kind == "symlink"),
            "fallback": len(fallback),
        }
        result = {
            "ok": True,
            "applied": bool(args.apply),
            "dest": args.dest,
            "nameEncoding": name_encoding,
            "fromEncoding": from_encoding,
            "counts": counts,
            "distribution": dist,
            "fallback": fallback,
            "skipped": [],
            "failed": [],
            "warnings": [],
            "written": 0,
        }
        if not args.apply:
            out.info("解压计划（dry-run；加 --apply 才写盘）")
            out.info("  目标目录  %s" % args.dest)
            enc_note = "（--from-encoding %s）" % from_encoding if from_encoding else "（未指定 --from-encoding：DUAL/UNKNOWN 原样落盘）"
            out.info("  目标编码  %s %s" % (name_encoding, enc_note))
            out.info("  成员      %d（文件 %d，目录 %d，符号链接 %d）" % (counts["members"], counts["files"], counts["dirs"], counts["links"]))
            out.info("  回退项    %d" % counts["fallback"])
            for item in fallback:
                out.info("    [%s] %s  %s" % (item["cls"], item.get("component", ""), item["path"]))
            code = 2 if fallback else 0
            finalize(result, code, written=False)
            if code:
                result["error"] = "存在回退项（DUAL/UNKNOWN 将原样落盘）"
                result["hint"] = "加 --from-encoding 消解 DUAL，或加 --apply 查看实际结果"
            if out.json_mode:
                out.emit_json(result)
            return code
        execute_extract(plan, link_map, args.dest, out, result)
        code = 1 if result["failed"] else (2 if (fallback or result["skipped"] or result["warnings"]) else 0)
        finalize(result, code, written=result["written"])
        if code:
            result["error"] = "解压未完全成功（%d 个成员失败）" % len(result["failed"]) if code == 1 else "存在回退/跳过项"
            result["hint"] = "查看 failed / fallback / skipped 清单"
        if out.json_mode:
            out.emit_json(result)
        out.info("")
        out.info("解压完成")
        out.info("  已写入    %d" % result["written"])
        out.info("  失败      %d" % len(result["failed"]))
        out.info("  跳过      %d" % len(result["skipped"]))
        out.info("  回退项    %d" % counts["fallback"])
        for item in result["failed"]:
            out.info("    [FAIL] %s: %s" % (item["path"], item["reason"]))
        if result["failed"]:
            return 1
        if fallback or result["skipped"] or result["warnings"]:
            return 2
        return 0
    finally:
        tf.close()


def _write_member(m, target, link_map, dest_b, result):
    """Write one member; raise OSError / ArcError on failure. Returns kind."""
    ensure_parent(target)
    if m.kind == "dir":
        existing = lstat_or_none(target)
        if existing is None:
            os.mkdir(target)
        elif stat.S_ISLNK(existing.st_mode) or not stat.S_ISDIR(existing.st_mode):
            raise OSError(errno.EEXIST, "目标已存在且不是目录")
        return "dir"
    if lstat_or_none(target) is not None:
        raise _target_exists(m.name_raw)
    if m.kind == "file":
        src = m.tf.extractfile(m.info)
        if src is None:
            raise ArcError("archive-invalid", "无法读取成员内容: %s" % disp(text_of(m.name_raw)), "该归档可能不完整")
        with open(target, "xb") as fout:
            shutil.copyfileobj(src, fout, _CHUNK)
        src.close()
        try:
            os.chmod(target, m.mode & 0o7777)
            os.utime(target, (m.mtime, m.mtime))
        except OSError:
            result["warnings"].append({"path": disp(text_of(m.name_raw)), "reason": "file-attrs"})
        return "file"
    if m.kind == "symlink":
        tgt = m.link_raw
        if tgt and not tgt.startswith(b"/"):
            # Relative targets are converted per component (decision §4.3);
            # "" / "." / ".." components are kept as-is.
            parts = []
            for part in tgt.split(b"/"):
                if part in (b"", b".", b".."):
                    parts.append(part)
                    continue
                link_info = resolve_component(part, m.pax_linkpath, result["fromEncoding"])
                enc, _fb = encode_component(link_info, result["nameEncoding"])
                parts.append(enc)
            tgt = b"/".join(parts)
        os.symlink(tgt, target)
        return "symlink"
    if m.kind == "hardlink":
        src_rel = link_map.get(m.link_raw)
        if src_rel is None:
            raise ArcError(
                "link-target-missing",
                "硬链接目标不在归档中: %s" % disp(text_of(m.link_raw)),
                "该归档可能不完整；先解出目标成员再单独处理该链接",
            )
        if lstat_or_none(os.path.join(dest_b, src_rel)) is None:
            raise OSError(errno.ENOENT, "硬链接目标尚未解出")
        os.link(os.path.join(dest_b, src_rel), target)
        return "hardlink"
    return "special"


def execute_extract(plan, link_map, dest, out, result):
    dest_b = os.fsencode(dest)
    created_dest = False
    written = 0
    dirs = []
    failed = []
    if not os.path.isdir(dest_b):
        try:
            os.makedirs(dest_b, exist_ok=True)
            created_dest = True
        except OSError as exc:
            raise ArcError("dest-unwritable", "无法创建目标目录 %s: %s" % (dest, exc), "检查路径与权限", status="not-written")
    # Pass order: directories, files, symlinks, then hardlinks (decision doc
    # §1.4: hard links last, their targets may not be extracted yet).
    aborted = False
    progress = Progress(len(plan), out)
    done = 0
    try:
        for kind in ("dir", "file", "symlink", "hardlink", "special"):
            if aborted:
                break
            for m, final_rel, infos in plan:
                if m.kind != kind:
                    continue
                target = os.path.join(dest_b, final_rel)
                try:
                    if not walk_path_is_plain(dest_b, final_rel):
                        raise ArcError(
                            "unsafe-path",
                            "目标路径中的上级目录是符号链接，拒绝写入以免逃出目标目录: %s" % disp(text_of(final_rel)),
                            "目标目录中已存在同名符号链接；请换一个空的 --dest",
                        )
                    got = _write_member(m, target, link_map, dest_b, result)
                except ArcError as exc:
                    failed.append({"path": disp(text_of(final_rel)), "reason": exc.message})
                    out.info("[FAIL] %s: %s" % (disp(text_of(final_rel)), exc.message))
                    aborted = True
                    break
                except OSError as exc:
                    if m.kind == "file" and lstat_or_none(target) is not None:
                        try:
                            os.remove(target)
                        except OSError:
                            pass
                    failed.append(failure(final_rel, exc))
                    out.info("[FAIL] %s: %s" % (disp(text_of(final_rel)), exc))
                    aborted = True
                    break
                if got == "dir":
                    dirs.append((target, m))
                elif got == "special":
                    result["skipped"].append({"path": disp(text_of(final_rel)), "reason": "special-file"})
                    out.info("[SKIP] 特殊文件 %s（typeflag=%r）" % (disp(text_of(final_rel)), m.type))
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
                result["warnings"].append({"path": disp(text_of(os.fsdecode(target[len(dest_b):]))), "reason": "dir-attrs"})
    except Exception:
        if created_dest and written == 0:
            shutil.rmtree(dest_b, ignore_errors=True)
        raise
    if created_dest and failed and written == 0:
        # D-01 ①: nothing was written; do not leave an empty dest behind.
        try:
            os.rmdir(dest_b)
        except OSError:
            pass
    result["written"] = written
    result["failed"] = failed


def _target_exists(name_raw):
    return ArcError(
        "target-exists",
        "目标已存在，拒绝覆盖: %s" % disp(text_of(name_raw)),
        "该成员在目标目录中已有同名项；请换一个空的 --dest，或先处理该文件",
    )


# --------------------------------------------------------------------------
# pack
# --------------------------------------------------------------------------
VCS_PATTERNS = (".git", ".svn", ".hg", ".bzr")


def _excluded(rel_display, patterns):
    for pat in patterns:
        if fnmatch.fnmatchcase(rel_display, pat):
            return True
    return False


def walk_tree(root_b, excludes):
    """Yield (rel_bytes, abs_bytes, st, kind); excluded dirs are pruned."""
    stack = [(b"", root_b)]
    while stack:
        rel, cur = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError as exc:
            raise ArcError("io-error", "无法列出目录 %s: %s" % (disp(text_of(cur)), exc), "检查目录权限")
        entries.sort(key=lambda e: e.name)
        for entry in entries:
            name = entry.name if isinstance(entry.name, bytes) else os.fsencode(entry.name)
            crel = name if not rel else rel + b"/" + name
            if _excluded(disp(text_of(crel)), excludes):
                continue
            st = entry.stat(follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                yield crel, entry.path, st, "symlink"
            elif stat.S_ISDIR(st.st_mode):
                yield crel, entry.path, st, "dir"
                stack.append((crel, entry.path))
            elif stat.S_ISREG(st.st_mode):
                yield crel, entry.path, st, "file"
            else:
                yield crel, entry.path, st, "special"


def _count_excluded(root_b, patterns):
    """Count top-level entries pruned by --exclude (display only)."""
    if not patterns:
        return 0
    try:
        entries = list(os.scandir(root_b))
    except OSError:
        return 0
    return sum(1 for e in entries if _excluded(disp(text_of(os.fsencode(e.name))), patterns))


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
    items = list(walk_tree(os.fsencode(args.dir), excludes))
    excluded_count = _count_excluded(os.fsencode(args.dir), excludes)
    result = {
        "ok": True,
        "archive": args.archive,
        "pax": "on" if pax else "off",
        "fromEncoding": from_encoding if pax else None,
        "entries": len(items) + (0 if pax else 1),  # pax 模式不写根 "/." 条目
        "excluded": excluded_count,
        "compression": "gzip",
        "applied": bool(args.apply),
    }
    for rel, abs_b, st, kind in items:
        out.detail("[%s] ./%s" % (kind, disp(text_of(rel))))
    errors = []
    if pax:
        for rel, abs_b, st, kind in items:
            if try_decode(rel, from_encoding) is None:
                errors.append("./" + disp(text_of(rel)))
            if kind == "symlink":
                tgt_b = os.readlink(abs_b)
                if try_decode(tgt_b, from_encoding) is None:
                    errors.append("./%s -> %s" % (disp(text_of(rel)), disp(text_of(tgt_b))))
        if errors:
            for e in errors:
                out.info("[ERROR] 无法按 %s 解码: %s" % (from_encoding, e))
            raise ArcError(
                "encode-invalid",
                "%d 个名字无法按 %s 解码，未生成归档" % (len(errors), from_encoding),
                "确认源编码（utf-8 或 gbk），或改用 --pax off 原样打包",
                status="not-written",
            )
    if not args.apply:
        if out.json_mode:
            out.emit_json(result)
        out.info("打包计划（dry-run；加 --apply 才写文件）：%s" % args.archive)
        out.info("  条目      %d（PAX %s）" % (result["entries"], result["pax"]))
        return 0
    tmp = args.archive + ".arc-tmp"
    try:
        with TarWriter(tmp, pax=pax, compress="gz") as w:
            if not pax:
                w.add_dir(b"./")
            for rel, abs_b, st, kind in items:
                if pax:
                    arc_name = "./" + rel.decode(from_encoding)
                else:
                    arc_name = b"./" + rel
                if kind == "dir":
                    w.add_dir(arc_name, st)
                elif kind == "file":
                    try:
                        w.add_file(arc_name, abs_b, st)
                    except (ValueError, tarfile.TarError) as exc:
                        raise ArcError(
                            "name-too-long",
                            "成员名无法写入归档（%s）: %s" % (exc, disp(text_of(rel))),
                            "缩短该路径，或先把目录移到更浅的位置",
                            status="not-written",
                        )
                elif kind == "symlink":
                    tgt = os.readlink(abs_b)
                    if pax:
                        tgt = tgt.decode(from_encoding)
                    w.add_symlink(arc_name, tgt, st)
                else:
                    out.info("[SKIP] 特殊文件不打包: %s" % disp(text_of(rel)))
        os.replace(tmp, args.archive)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    if out.json_mode:
        out.emit_json(result)
    out.info("已生成归档 %s（%d 个条目）" % (args.archive, result["entries"]))
    return 0


# --------------------------------------------------------------------------
# rename
# --------------------------------------------------------------------------
def plan_renames(items, name_encoding):
    """Pure conflict / cycle planner.

    items: list of dicts {dir_key: bytes, old: bytes, info: NameInfo, kind}
    Decisions (op): rename / none / skip-unresolved / skip-encode /
    skip-cycle / skip-conflict. Conflict and cycle are judged on the
    pre-rename directory state; a conflict skips the whole subtree.

    There is no --force and no temp-name relay: anything ambiguous is skipped
    and reported, never overwritten (decision doc §5.4).
    """
    by_dir = {}
    for it in items:
        by_dir.setdefault(it["dir_key"], []).append(it)
    decisions = []
    for dir_key, group in by_dir.items():
        old_names = set(it["old"] for it in group)
        new_of = {}
        for it in group:
            info = it["info"]
            if info.cls in (DUAL, UNKNOWN) and info.unicode is None:
                new_of[it["old"]] = None
                continue
            new, fell = encode_component(info, name_encoding)
            new_of[it["old"]] = None if fell else new
        # Two distinct sources mapping to one new name: os.rename would
        # silently overwrite the first one, so every involved item conflicts.
        targets = {}
        for it in group:
            new = new_of[it["old"]]
            if new is None or new == it["old"]:
                continue
            targets.setdefault(new, []).append(it["old"])
        for it in group:
            info = it["info"]
            new = new_of[it["old"]]
            if new is None:
                op = "skip-unresolved" if info.unicode is None else "skip-encode"
                decisions.append({"dir_key": dir_key, "old": it["old"], "new": None, "op": op})
            elif new == it["old"]:
                decisions.append({"dir_key": dir_key, "old": it["old"], "new": None, "op": "none"})
            elif new in old_names:
                op = "skip-cycle" if new_of.get(new) == it["old"] else "skip-conflict"
                decisions.append({"dir_key": dir_key, "old": it["old"], "new": new, "op": op})
            elif len(targets.get(new, ())) > 1:
                decisions.append({"dir_key": dir_key, "old": it["old"], "new": new, "op": "skip-conflict"})
            else:
                decisions.append({"dir_key": dir_key, "old": it["old"], "new": new, "op": "rename"})
    return decisions


def scan_dir_tree(root_b, from_encoding):
    items = []
    stack = [(b"", root_b)]
    while stack:
        rel, cur = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError as exc:
            raise ArcError("io-error", "无法列出目录 %s: %s" % (disp(text_of(cur)), exc), "检查目录权限")
        entries.sort(key=lambda e: e.name)
        for entry in entries:
            name = entry.name
            info = resolve_component(name, None, from_encoding)
            if entry.is_symlink():
                kind = "link"
            elif entry.is_dir(follow_symlinks=False):
                kind = "dir"
            else:
                kind = "file"
            items.append({"dir_key": rel, "old": name, "info": info, "kind": kind})
            if kind == "dir":
                stack.append((name if not rel else rel + b"/" + name, entry.path))
    return items


def _collapse(map_, rel):
    for old in sorted(map_.keys(), key=len, reverse=True):
        if rel == old:
            return map_[old]
        if rel.startswith(old + b"/"):
            return map_[old] + rel[len(old):]
    return rel


def cmd_rename(args, out):
    to_encoding = check_encoding(args.to_encoding)
    from_encoding = check_encoding(args.from_encoding)
    require_posix("rename")
    if not os.path.isdir(args.dir):
        raise ArcError("dir-not-found", "目录不存在: %s" % args.dir, "检查路径是否正确", status="none")
    root_b = os.fsencode(args.dir)
    items = scan_dir_tree(root_b, from_encoding)
    decisions = plan_renames(items, to_encoding)
    kinds = dict(((it["dir_key"], it["old"]), it["kind"]) for it in items)
    for d in decisions:
        if d["op"] != "rename":
            continue
        src = os.path.join(root_b, d["dir_key"], d["old"]) if d["dir_key"] else os.path.join(root_b, d["old"])
        dst = os.path.join(root_b, d["dir_key"], d["new"])
        s = lstat_or_none(src)
        t = lstat_or_none(dst)
        if t is not None and s is not None and (s.st_ino, s.st_dev) == (t.st_ino, t.st_dev):
            d["op"] = "none"
    result = {
        "ok": True,
        "applied": bool(args.apply),
        "dir": args.dir,
        "toEncoding": to_encoding,
        "fromEncoding": from_encoding,
        "renamed": [],
        "planned": [],
        "skipped": [],
        "failed": [],
    }
    renames = [d for d in decisions if d["op"] == "rename"]
    result["planned"] = [
        {
            "from": disp(text_of(d["dir_key"] + b"/" + d["old"]) if d["dir_key"] else text_of(d["old"])),
            "to": disp(text_of(d["dir_key"] + b"/" + d["new"]) if d["dir_key"] else text_of(d["new"])),
        }
        for d in renames
    ]
    for d in decisions:
        if d["op"] not in ("rename", "none"):
            result["skipped"].append({"path": disp(text_of(d["dir_key"] + b"/" + d["old"]) if d["dir_key"] else text_of(d["old"])), "reason": d["op"]})
        out.detail(
            "[%s] %s%s"
            % (
                d["op"],
                disp(text_of(d["dir_key"] + b"/" + d["old"]) if d["dir_key"] else text_of(d["old"])),
                ("  ->  " + disp(text_of(d["new"]))) if d["new"] else "",
            )
        )
    if not args.apply:
        for d in renames:
            out.info(
            "  改名  %s  ->  %s（原始字节 %s）"
            % (
                disp(text_of(d["dir_key"] + b"/" + d["old"]) if d["dir_key"] else text_of(d["old"])),
                disp(text_of(d["dir_key"] + b"/" + d["new"]) if d["dir_key"] else text_of(d["new"])),
                hexs(d["new"]),
            )
        )
        for item in result["skipped"]:
            out.info("  跳过  %s  (%s)" % (item["path"], item["reason"]))
        code = 2 if result["skipped"] else 0
        finalize(result, code, written=False)
        if code:
            result["error"] = "存在无法安全改名的条目（冲突/环/无法消解）"
            result["hint"] = "查看 skipped 清单；确认后用 --from-encoding 消解 DUAL"
        if out.json_mode:
            out.emit_json(result)
        return code
    depth = lambda d: d["dir_key"].count(b"/") + 1  # noqa: E731
    renames.sort(key=lambda d: (-depth(d), d["old"]))
    leaf = [d for d in renames if kinds.get((d["dir_key"], d["old"])) != "dir"]
    dirs = [d for d in renames if kinds.get((d["dir_key"], d["old"])) == "dir"]
    for d in leaf:
        src = os.path.join(root_b, d["dir_key"], d["old"]) if d["dir_key"] else os.path.join(root_b, d["old"])
        dst = os.path.join(root_b, d["dir_key"], d["new"])
        try:
            if lstat_or_none(dst) is not None:
                raise OSError(errno.EEXIST, "目标已存在")
            os.rename(src, dst)
            result["renamed"].append({"from": disp(text_of(d["dir_key"] + b"/" + d["old"]) if d["dir_key"] else text_of(d["old"])), "to": disp(text_of(d["dir_key"] + b"/" + d["new"]) if d["dir_key"] else text_of(d["new"]))})
        except OSError as exc:
            result["failed"].append(failure(d["dir_key"] + b"/" + d["old"], exc))
            out.info("[FAIL] %s: %s" % (disp(text_of(d["dir_key"] + b"/" + d["old"])), exc))
    collapsed = {}
    for d in dirs:
        src_rel = _collapse(collapsed, d["dir_key"] + b"/" + d["old"] if d["dir_key"] else d["old"])
        dst_rel = _collapse(collapsed, d["dir_key"] + b"/" + d["new"] if d["dir_key"] else d["new"])
        src = os.path.join(root_b, src_rel)
        dst = os.path.join(root_b, dst_rel)
        try:
            existing = lstat_or_none(dst)
            if existing is not None:
                if stat.S_ISDIR(existing.st_mode) and not os.listdir(dst):
                    os.rmdir(dst)
                else:
                    raise OSError(errno.EEXIST, "目标已存在")
            os.rename(src, dst)
            collapsed[src_rel] = dst_rel
            result["renamed"].append({"from": disp(text_of(src_rel)), "to": disp(text_of(dst_rel))})
        except OSError as exc:
            result["failed"].append(failure(src_rel, exc))
            out.info("[FAIL] %s: %s" % (disp(text_of(src_rel)), exc))
    code = 1 if result["failed"] else (2 if result["skipped"] else 0)
    finalize(result, code, written=len(result["renamed"]))
    if code:
        result["error"] = "改名未完全成功（%d 个失败）" % len(result["failed"]) if code == 1 else "存在跳过项"
        result["hint"] = "查看 failed / skipped 清单"
    if out.json_mode:
        out.emit_json(result)
    out.info("改名 %d，失败 %d，跳过 %d" % (len(result["renamed"]), len(result["failed"]), len(result["skipped"])))
    if result["failed"]:
        return 1
    return 2 if result["skipped"] else 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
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
    common.add_argument("--json", action="store_true", help="以 JSON 输出（key 为英文）")
    common.add_argument("-v", "--verbose", action="store_true", help="逐条列出全部成员")

    pi = sub.add_parser("inspect", parents=[common], formatter_class=_HexFmt, help="只读体检：格式、名字分布、安全风险、建议命令")
    pi.add_argument("archive", help="归档路径（tar / tar.gz / tar.bz2 / tar.xz）")

    pe = sub.add_parser("extract", parents=[common], formatter_class=_HexFmt, help="按目标编码解压（默认 dry-run；仅 POSIX）")
    pe.add_argument("archive", help="归档路径")
    pe.add_argument("--dest", required=True, help="解压目标目录")
    pe.add_argument("--name-encoding", required=True, help="目标编码：utf-8 或 gbk")
    pe.add_argument("--from-encoding", default=None, help="DUAL 成员的源编码：utf-8 或 gbk（可选）")
    pe.add_argument("--apply", action="store_true", help="真正写盘")

    pp = sub.add_parser("pack", parents=[common], formatter_class=_HexFmt, help="打包目录（默认 dry-run；仅 POSIX）")
    pp.add_argument("dir", help="源目录")
    pp.add_argument("archive", help="输出归档路径（gzip）")
    pp.add_argument("--pax", choices=("on", "off"), default="off", help="是否写 PAX（默认 off）")
    pp.add_argument("--from-encoding", default=None, help="--pax on 时必填：源名字节的编码")
    pp.add_argument("--exclude", action="append", default=[], metavar="<模式>", help="排除模式（fnmatch，可多次）")
    pp.add_argument("--exclude-vcs", action="store_true", help="排除 .git .svn .hg .bzr")
    pp.add_argument("--apply", action="store_true", help="真正写盘")

    pr = sub.add_parser("rename", parents=[common], formatter_class=_HexFmt, help="批量把目录内名字转码（默认 dry-run；仅 POSIX）")
    pr.add_argument("dir", help="目标目录")
    pr.add_argument("--to-encoding", required=True, help="目标编码：utf-8 或 gbk")
    pr.add_argument("--from-encoding", default=None, help="DUAL 名字的源编码：utf-8 或 gbk（可选）")
    pr.add_argument("--apply", action="store_true", help="真正改名")
    return p


HANDLERS = {"inspect": cmd_inspect, "extract": cmd_extract, "pack": cmd_pack, "rename": cmd_rename}


class _HexFmt(argparse.HelpFormatter):
    """HelpFormatter that keeps standard message ids but renders them in Chinese."""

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
        sys.stderr.write(message + '\n')
        sys.stderr.write('使用 `arc --help` 或 `arc <子命令> --help` 查看用法' + '\n')
        self.exit(1)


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
    out = Out(json_mode=args.json, verbose=args.verbose)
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
