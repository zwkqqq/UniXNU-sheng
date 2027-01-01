#!/usr/bin/env python3
"""
unixnu-ota publisher for Xiaomi Pad 6S Pro (sheng) macOS 27.3 + HyperOS dual-boot.

Pure Python 3 stdlib + native macOS /usr/bin/ssh-keygen (Ed25519, SSHSIG format).

Subcommands:
  keygen       generate the Ed25519 OTA signing keypair
  pack         build a signed OTA release directory from a stage directory
  publish-cmd  print the exact commands to publish a packed release directory
  verify       verify a packed release directory (signature + hashes)
"""
from __future__ import annotations

import argparse
import datetime as _dt
import gzip
import hashlib
import io
import json
import os
import struct
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

import shutil as _shutil
SSH_KEYGEN = "/usr/bin/ssh-keygen" if os.path.exists("/usr/bin/ssh-keygen") else (_shutil.which("ssh-keygen") or "ssh-keygen")
NAMESPACE = "unixnu-ota"
IDENTITY = "unixnu-ota"
ARGS_MAX_BYTES = 995
SCHEMA = 1

PAYLOAD_DIR = "EFI/UniXNU/Payloads"
CORE_FILES = [
    "EFI/UniXNU/Payloads/kernel.macho",
    "EFI/UniXNU/Payloads/kernel.macho.adt",
    "EFI/UniXNU/Payloads/kernel.macho.trustcache",
    "EFI/UniXNU/Payloads/kernel.macho.vroot",
    "EFI/UniXNU/Payloads/kernel.macho.crypto-hmac.json",
]
GPUADDON = "EFI/UniXNU/Payloads/kernel.macho.gpuaddon"
TOML = "EFI/UniXNU/unixnu.toml"
LICENSES = "THIRD_PARTY_LICENSES.txt"
# Never shipped, never touched by the client.
FORBIDDEN_BASENAMES = {"scratch-data.img", "sharky-boot.cfg"}

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.abspath(os.path.join(HERE, "..", ".."))  # macos_on_mipad6spro/
DEFAULT_LICENSE_ROOTS = [PROJECT]

VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}\Z")
TARBALL_MAX_BYTES = 512 * 1024 * 1024


class PackError(Exception):
    pass


def log(msg):
    print(msg, flush=True)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd, **kw):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)


# ---------------------------------------------------------------- ssh-keygen
def ssh_sign(privkey, data: bytes) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "manifest.json")
        with open(p, "wb") as f:
            f.write(data)
        r = run([SSH_KEYGEN, "-Y", "sign", "-f", privkey, "-n", NAMESPACE, p])
        if r.returncode != 0:
            raise PackError("ssh-keygen sign failed: " + r.stderr.decode(errors="replace"))
        with open(p + ".sig", "rb") as f:
            return f.read()


def allowed_signers_line(pubkey_text: str) -> str:
    parts = pubkey_text.strip().split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise PackError("public key is not an ssh-ed25519 key")
    return '%s namespaces="%s" %s %s\n' % (IDENTITY, NAMESPACE, parts[0], parts[1])


def ssh_verify(pubkey_text: str, data: bytes, sig: bytes) -> bool:
    with tempfile.TemporaryDirectory() as td:
        a = os.path.join(td, "allowed_signers")
        s = os.path.join(td, "manifest.json.sig")
        with open(a, "w") as f:
            f.write(allowed_signers_line(pubkey_text))
        with open(s, "wb") as f:
            f.write(sig)
        r = subprocess.run(
            [SSH_KEYGEN, "-Y", "verify", "-f", a, "-I", IDENTITY, "-n", NAMESPACE, "-s", s],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return r.returncode == 0


def pubkey_of_private(privkey) -> str:
    r = run([SSH_KEYGEN, "-y", "-f", privkey])
    if r.returncode != 0:
        raise PackError("cannot read public key from %s: %s" % (privkey, r.stderr.decode(errors="replace")))
    return r.stdout.decode().strip()


# ---------------------------------------------------------------- strict TOML & boot-args & GPU addon checks
DEFAULT_LOG_RESERVE_MIB = 1024
CONFIRM_ARGS_MAX_BYTES = 1016
GPUADDON_MAGIC = b"NGPUADD2"
GPUADDON_MAX_BYTES = 64 * 1024 * 1024
ADT_MAX_BYTES = 16 * 1024 * 1024
KERNEL_MAX_BYTES = 256 * 1024 * 1024
TRUSTCACHE_MAX_BYTES = 16 * 1024 * 1024
VROOT_MAX_BYTES = 128 * 1024 * 1024
VROOT_MAGIC = b"VROOTB01"  # EFI DarwinBoot.c SIZE_64MB
VALID_ENTRY_TYPES = {"efi", "linux", "xnu", "action"}


class TomlParseError(Exception):
    pass


class _TableArray(list):
    pass


def _decode_basic_escapes(raw: str) -> str:
    out = []
    i = 0
    n = len(raw)
    # EFI Toml.c:352-385 rejects \b and \f
    simple = {"t": "\t", "n": "\n", "r": "\r", '"': '"', "\\": "\\"}
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            raise TomlParseError("字符串末尾存在未完成转义")
        esc = raw[i]
        i += 1
        if esc in simple:
            out.append(simple[esc])
        elif esc == "u":
            hx = raw[i:i + 4]
            if len(hx) != 4 or any(c not in "0123456789abcdefABCDEF" for c in hx):
                raise TomlParseError("无效的 \\u 转义: %r" % hx)
            cp = int(hx, 16)
            if 0xD800 <= cp <= 0xDFFF:
                raise TomlParseError("非法的代理码点 \\u%s" % hx)
            if cp == 0:
                raise TomlParseError("解码后的字符串或键名含有 NUL 字节")
            if cp >= 0x80:
                raise TomlParseError("EFI Toml.c 会将非 ASCII 转义 \\u%s 替换为 '?'，为防止与 EFI 语义分歧已拒绝" % hx)
            out.append(chr(cp))
            i += 4
        elif esc == "U":
            hx = raw[i:i + 8]
            if len(hx) != 8 or any(c not in "0123456789abcdefABCDEF" for c in hx):
                raise TomlParseError("无效的 \\U 转义: %r" % hx)
            cp = int(hx, 16)
            if cp > 0x10FFFF or (0xD800 <= cp <= 0xDFFF):
                raise TomlParseError("非法的 Unicode 码点 \\U%s" % hx)
            if cp == 0:
                raise TomlParseError("解码后的字符串或键名含有 NUL 字节")
            if cp >= 0x80:
                raise TomlParseError("EFI Toml.c 会将非 ASCII 转义 \\U%s 替换为 '?'，为防止与 EFI 语义分歧已拒绝" % hx)
            out.append(chr(cp))
            i += 8
        else:
            raise TomlParseError("不支持的字符串转义: \\%s" % esc)
    res = "".join(out)
    if "\x00" in res:
        raise TomlParseError("解码后的字符串或键名含有 NUL 字节")
    return res


def parse_toml_strict(text: str) -> dict:
    """Strict TOML subset parser aligned with EFI Toml.c (decoded escapes, quoted keys, multiline arrays, no duplicate keys/tables)."""
    if "\x00" in text:
        raise TomlParseError("TOML 含有 NUL 字节")
    n = len(text)
    pos = 0

    def skip_ws_inline():
        nonlocal pos
        while pos < n and text[pos] in (" ", "\t"):
            pos += 1

    def skip_ws_and_comments():
        nonlocal pos
        while pos < n:
            if text[pos] in (" ", "\t", "\r", "\n"):
                pos += 1
            elif text[pos] == "#":
                while pos < n and text[pos] != "\n":
                    pos += 1
            else:
                break

    def parse_basic_str(multiline=False):
        nonlocal pos
        if multiline:
            pos += 3
            if pos < n and text[pos] == "\r":
                pos += 1
            if pos < n and text[pos] == "\n":
                pos += 1
            buf = []
            while pos < n:
                if text.startswith('"""', pos):
                    pos += 3
                    return _decode_basic_escapes("".join(buf))
                if text[pos] == "\\" and pos + 1 < n and text[pos + 1] in (" ", "\t", "\r", "\n"):
                    pos += 1
                    while pos < n and text[pos] in (" ", "\t", "\r", "\n"):
                        pos += 1
                    continue
                if text[pos] == "\\":
                    buf.append(text[pos:pos + 2])
                    pos += 2
                    continue
                buf.append(text[pos])
                pos += 1
            raise TomlParseError("未闭合的多行基本字符串")
        pos += 1
        buf = []
        while pos < n:
            ch = text[pos]
            if ch == '"':
                pos += 1
                return _decode_basic_escapes("".join(buf))
            if ch in ("\n", "\r"):
                raise TomlParseError("单行字符串中出现未转义换行")
            if ch == "\\":
                if pos + 1 >= n:
                    raise TomlParseError("字符串转义未闭合")
                buf.append(text[pos:pos + 2])
                pos += 2
                continue
            buf.append(ch)
            pos += 1
        raise TomlParseError("未闭合的基本字符串")

    def parse_literal_str(multiline=False):
        nonlocal pos
        if multiline:
            pos += 3
            if pos < n and text[pos] == "\r":
                pos += 1
            if pos < n and text[pos] == "\n":
                pos += 1
            end = text.find("'''", pos)
            if end < 0:
                raise TomlParseError("未闭合的多行字面量字符串")
            s = text[pos:end]
            pos = end + 3
            return s
        pos += 1
        start = pos
        while pos < n:
            ch = text[pos]
            if ch == "'":
                s = text[start:pos]
                pos += 1
                return s
            if ch in ("\n", "\r"):
                raise TomlParseError("单行字面量字符串中出现换行")
            pos += 1
        raise TomlParseError("未闭合的字面量字符串")

    def parse_key_part():
        nonlocal pos
        skip_ws_inline()
        if pos >= n:
            raise TomlParseError("期望键名")
        if text.startswith('"""', pos) or text.startswith("'''", pos):
            raise TomlParseError("EFI Toml.c 不支持三引号键名")
        if text[pos] == '"':
            return parse_basic_str(False)
        if text[pos] == "'":
            return parse_literal_str(False)
        start = pos
        while pos < n and text[pos].isascii() and (text[pos].isalnum() or text[pos] in ("_", "-")):
            pos += 1
        if pos == start:
            raise TomlParseError("非法键名字符: %r" % text[pos:pos + 16])
        return text[start:pos]

    def parse_key_path():
        nonlocal pos
        parts = [parse_key_part()]
        while True:
            skip_ws_inline()
            if pos < n and text[pos] == ".":
                pos += 1
                parts.append(parse_key_part())
            else:
                break
        return parts

    def parse_value():
        nonlocal pos
        skip_ws_inline()
        if pos >= n:
            raise TomlParseError("缺少值")
        if text.startswith('"""', pos):
            raise TomlParseError("EFI Toml.c 不支持三引号多行基本字符串")
        if text[pos] == '"':
            return parse_basic_str(False)
        if text.startswith("'''", pos):
            raise TomlParseError("EFI Toml.c 不支持三引号多行字面量字符串")
        if text[pos] == "'":
            return parse_literal_str(False)
        if text[pos] == "[":
            pos += 1
            arr = []
            while True:
                skip_ws_and_comments()
                if pos >= n:
                    raise TomlParseError("未闭合的数组")
                if text[pos] == "]":
                    pos += 1
                    return arr
                arr.append(parse_value())
                skip_ws_and_comments()
                if pos < n and text[pos] == ",":
                    pos += 1
                    continue
                if pos < n and text[pos] == "]":
                    pos += 1
                    return arr
                raise TomlParseError("数组元素后缺少逗号或 ]")
        start = pos
        while pos < n and text[pos] not in (" ", "\t", "\r", "\n", "#", ",", "]"):
            pos += 1
        tok = text[start:pos]
        if tok == "true":
            return True
        if tok == "false":
            return False
        # Strict EFI Toml.c:506-542 integer parsing: '_' only allowed after >=1 digit, no floats
        num_idx = 0
        neg = False
        if tok.startswith(("+", "-")):
            neg = tok[0] == "-"
            num_idx = 1
        base = 10
        if num_idx + 1 < len(tok) and tok[num_idx] == "0" and tok[num_idx + 1] in ("x", "o", "b"):
            base = {"x": 16, "o": 8, "b": 2}[tok[num_idx + 1]]
            num_idx += 2
        val = 0
        digits = 0
        ok_int = True
        for ch in tok[num_idx:]:
            if ch == "_" and digits > 0:
                continue
            if "0" <= ch <= "9":
                d = ord(ch) - 48
            elif "a" <= ch <= "f":
                d = ord(ch) - 87
            elif "A" <= ch <= "F":
                d = ord(ch) - 55
            else:
                ok_int = False
                break
            if d >= base:
                ok_int = False
                break
            val = val * base + d
            digits += 1
        if ok_int and digits > 0:
            signed_val = -val if neg else val
            if signed_val < -(1 << 63) or signed_val > (1 << 63) - 1:
                raise TomlParseError("TOML 整数超出 64 位有符号范围: %r" % tok)
            return signed_val
        raise TomlParseError("不支持或非法的 TOML 值: %r" % tok)

    root = {}
    defined_tables = set()
    cur = root

    while True:
        skip_ws_and_comments()
        if pos >= n:
            break
        if text[pos] == "[":
            is_arr = text.startswith("[[", pos)
            pos += 2 if is_arr else 1
            parts = parse_key_path()
            skip_ws_inline()
            if is_arr:
                if not text.startswith("]]", pos):
                    raise TomlParseError("表数组头缺少 ]]")
                pos += 2
            else:
                if pos >= n or text[pos] != "]":
                    raise TomlParseError("表头缺少 ]")
                pos += 1
            skip_ws_inline()
            if pos < n and text[pos] == "#":
                while pos < n and text[pos] != "\n":
                    pos += 1
            if pos < n and text[pos] == "\r":
                pos += 1
                if pos < n and text[pos] != "\n":
                    raise TomlParseError("表头后存在孤立 \\r（必须为 \\r\\n 或文件结束）")
            elif pos < n and text[pos] != "\n":
                raise TomlParseError("表头后存在多余字符")
            if not is_arr:
                target = root
                for p in parts[:-1]:
                    nxt = target.setdefault(p, {})
                    if isinstance(nxt, list):
                        if not isinstance(nxt, _TableArray) or not nxt or not isinstance(nxt[-1], dict):
                            raise TomlParseError("表路径冲突（非表数组）: %s" % ".".join(parts))
                        nxt = nxt[-1]
                    if not isinstance(nxt, dict):
                        raise TomlParseError("表路径冲突: %s" % ".".join(parts))
                    target = nxt
                last = parts[-1]
                tbl_key = (id(target), last)
                if tbl_key in defined_tables:
                    raise TomlParseError("重复定义表 [%s]" % ".".join(parts))
                defined_tables.add(tbl_key)
                if last in target and not isinstance(target[last], dict):
                    raise TomlParseError("表名与已有键冲突: %s" % ".".join(parts))
                target.setdefault(last, {})
                cur = target[last]
            else:
                target = root
                for p in parts[:-1]:
                    nxt = target.setdefault(p, {})
                    if isinstance(nxt, list):
                        if not isinstance(nxt, _TableArray) or not nxt or not isinstance(nxt[-1], dict):
                            raise TomlParseError("表数组路径冲突（非表数组）: %s" % ".".join(parts))
                        nxt = nxt[-1]
                    if not isinstance(nxt, dict):
                        raise TomlParseError("表数组路径冲突: %s" % ".".join(parts))
                    target = nxt
                last = parts[-1]
                if last in target:
                    if not isinstance(target[last], _TableArray):
                        raise TomlParseError("表数组名与已有非表数组键冲突: %s" % ".".join(parts))
                else:
                    target[last] = _TableArray()
                arr = target[last]
                new_tbl = {}
                arr.append(new_tbl)
                cur = new_tbl
        else:
            parts = parse_key_path()
            skip_ws_inline()
            if pos >= n or text[pos] != "=":
                raise TomlParseError("键值对缺少 '='")
            pos += 1
            val = parse_value()
            skip_ws_inline()
            if pos < n and text[pos] == "#":
                while pos < n and text[pos] != "\n":
                    pos += 1
            if pos < n and text[pos] == "\r":
                pos += 1
                if pos < n and text[pos] != "\n":
                    raise TomlParseError("值后存在孤立 \\r（必须为 \\r\\n 或文件结束）")
            elif pos < n and text[pos] != "\n":
                raise TomlParseError("值后存在多余字符: %r" % text[pos:pos + 16])
            target = cur
            for p in parts[:-1]:
                nxt = target.setdefault(p, {})
                if not isinstance(nxt, dict):
                    raise TomlParseError("点分键冲突: %s" % ".".join(parts))
                target = nxt
            last = parts[-1]
            if last in target:
                raise TomlParseError("重复的 TOML 键: %s" % ".".join(parts))
            target[last] = val
    return root


def _parse_xnu_int(raw: str):
    """Parse integer matching XNU PE_parse_boot_argn/getval (0x hex, 0b bin, 0 oct, decimal)."""
    if not raw:
        return None
    s = raw
    neg = False
    if s[0] == "-":
        neg = True
        s = s[1:]
    if not s:
        return None
    if s.startswith(("0x", "0X")):
        digits = s[2:]
        if not digits or any(c not in "0123456789abcdefABCDEF" for c in digits):
            return None
        v = int(digits, 16)
    elif s.startswith(("0b", "0B")):
        digits = s[2:]
        if not digits or any(c not in "01" for c in digits):
            return None
        v = int(digits, 2)
    elif len(s) > 1 and s[0] == "0":
        if any(c not in "01234567" for c in s):
            return None
        v = int(s, 8)
    else:
        if any(c not in "0123456789" for c in s):
            return None
        v = int(s, 10)
    return -v if neg else v


def _split_boot_args(args: str):
    return [t for t in re.split(r"[ \t]+", args) if t]


def _extract_boot_arg_occurrences(args: str, key: str):
    """Return list of (raw_token, parsed_int_or_None) for all occurrences of key in XNU boot-args."""
    hits = []
    for tok in _split_boot_args(args):
        if tok == key:
            hits.append((tok, 1))
        elif tok.startswith(key + "="):
            val_s = tok[len(key) + 1:]
            hits.append((tok, _parse_xnu_int(val_s)))
    return hits


def _effective_store_params_for_args(args: str):
    """Compute effective (data_persist, log_reserve_mib) using XNU last-occurrence-wins + getval semantics."""
    persist = 0
    for _, v in _extract_boot_arg_occurrences(args, "data-persist"):
        if v is not None and 0 <= v <= 2:
            persist = v
        else:
            persist = 0
    reserve = DEFAULT_LOG_RESERVE_MIB
    for _, v in _extract_boot_arg_occurrences(args, "log-reserve"):
        if v is not None and 0 <= v <= 16384:
            reserve = v
        else:
            reserve = DEFAULT_LOG_RESERVE_MIB
    ufs_part = None
    for tok in _split_boot_args(args):
        if tok == "ufs-part":
            ufs_part = None
        elif tok.startswith("ufs-part="):
            raw_p = tok[len("ufs-part="):]
            ufs_part = raw_p[:35] if raw_p else None
    return persist, reserve, ufs_part


def _has_data_reset_token(args: str) -> bool:
    for tok in _split_boot_args(args):
        if tok == "data-reset" or tok.startswith("data-reset="):
            return True
    return False


def validate_gpuaddon_file(path: str):
    """Verify kernel.macho.gpuaddon against EFI DarwinBoot.c:1123-1128 (<=64MiB, NGPUADD2 header + uint64 LE size)."""
    if os.path.islink(path) or not os.path.isfile(path):
        return "kernel.macho.gpuaddon 缺失或不是普通文件"
    size = os.path.getsize(path)
    if size < 24:
        return "kernel.macho.gpuaddon 大小异常（%d B < 24 B）" % size
    if size > GPUADDON_MAX_BYTES:
        return "kernel.macho.gpuaddon 超过 EFI 64 MiB 读取上限（%d B > %d B）" % (size, GPUADDON_MAX_BYTES)
    with open(path, "rb") as f:
        hdr = f.read(24)
    if hdr[:8] != GPUADDON_MAGIC:
        return "kernel.macho.gpuaddon 文件头无效（需要 NGPUADD2）"
    declared = int.from_bytes(hdr[16:24], "little")
    if declared != size:
        return "kernel.macho.gpuaddon 声明长度（%d）与实际文件大小（%d）不符" % (declared, size)
    return None


def validate_vroot_file(path: str):
    """Verify kernel.macho.vroot against EFI DarwinBoot.c:1141-1148 (<=128MiB, VROOTB01 header + uint64 LE size)."""
    if os.path.islink(path) or not os.path.isfile(path):
        return "kernel.macho.vroot 缺失或不是普通文件"
    size = os.path.getsize(path)
    if size < 32:
        return "kernel.macho.vroot 大小异常（%d B < 32 B）" % size
    if size > VROOT_MAX_BYTES:
        return "kernel.macho.vroot 超过 EFI 128 MiB 读取上限（%d B > %d B）" % (size, VROOT_MAX_BYTES)
    with open(path, "rb") as f:
        hdr = f.read(32)
    if hdr[:8] != VROOT_MAGIC:
        return "kernel.macho.vroot 文件头无效（需要 VROOTB01）"
    ver = int.from_bytes(hdr[8:16], "little")
    cnt = int.from_bytes(hdr[16:24], "little")
    declared = int.from_bytes(hdr[24:32], "little")
    if ver != 1 or cnt == 0 or cnt > 16 or declared != size:
        return "kernel.macho.vroot 头部字段无效（ver=%d, cnt=%d, declared=%d, size=%d）" % (ver, cnt, declared, size)
    return None


_DARWIN_WINDOW_SIZE = 256 * 1024 * 1024
_DARWIN_SIZE_2MB = 2 * 1024 * 1024
_DARWIN_PAGE_MASK = 0xFFF
_DARWIN_MAX_SEGMENTS = 64
_DARWIN_MAX_U64 = 0xFFFFFFFFFFFFFFFF


def _parse_kernel_header(data: bytes, size: int, header: int):
    """Exact port of DarwinBoot.c ParseKernelHeader (lines 149-206)."""
    if header > size or (size - header) < 32:
        return None, "kernel.macho 头部越界"
    magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, _res = struct.unpack_from("<8I", data, header)
    if (magic != 0xFEEDFACF or cputype != 0x0100000C
            or (cpusubtype & 0x00FFFFFF) not in (0, 2)
            or (filetype != 2 and not (header == 0 and filetype == 12))):
        return None, "kernel.macho 不是有效的 ARM64 64-bit Mach-O 内核（magic=0x%x cpu=0x%x type=%d）" % (magic, cputype, filetype)
    if sizeofcmds > size - header - 32:
        return None, "kernel.macho sizeofcmds 超过文件大小"
    end = header + 32 + sizeofcmds
    off = header + 32
    has_entry = False
    entry = 0
    segments = []
    for _ in range(ncmds):
        if end - off < 8:
            return None, "kernel.macho 加载命令截断"
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmdsize < 8 or (cmdsize & 7) != 0 or cmdsize > end - off:
            return None, "kernel.macho 加载命令长度或对齐非法（cmd=0x%x size=%d）" % (cmd, cmdsize)
        if cmd == 0x19:  # LC_SEGMENT_64
            if cmdsize < 72:
                return None, "kernel.macho LC_SEGMENT_64 长度小于 72"
            nsects = struct.unpack_from("<I", data, off + 64)[0]
            if nsects > (cmdsize - 72) // 80 or len(segments) >= _DARWIN_MAX_SEGMENTS:
                return None, "kernel.macho LC_SEGMENT_64 节数量非法或段数超过上限"
            vmaddr, vmsize, fileoff, filesize = struct.unpack_from("<4Q", data, off + 24)
            initprot = struct.unpack_from("<I", data, off + 60)[0]
            if vmsize != 0:
                if (vmsize > _DARWIN_WINDOW_SIZE or vmaddr > _DARWIN_MAX_U64 - vmsize
                        or filesize > vmsize or fileoff > size or filesize > size - fileoff):
                    return None, "kernel.macho LC_SEGMENT_64 地址或文件范围非法"
                segments.append((vmaddr, vmsize, fileoff, filesize, initprot))
        elif cmd == 5:  # LC_UNIXTHREAD
            if has_entry or cmdsize != 288:
                return None, "kernel.macho LC_UNIXTHREAD 重复或长度不为 288"
            flavor, count = struct.unpack_from("<II", data, off + 8)
            if flavor != 6 or count != 68:
                return None, "kernel.macho LC_UNIXTHREAD ARM64 线程状态非法（flavor=%d count=%d）" % (flavor, count)
            entry = struct.unpack_from("<Q", data, off + 272)[0]
            has_entry = True
        off += cmdsize
    if off != end or not has_entry or len(segments) == 0:
        return None, "kernel.macho 缺少有效段、有效入口点或加载命令未精确耗尽（EFI 将拒绝启动）"
    base = _DARWIN_MAX_U64
    end_va = 0
    executable = False
    for idx, (saddr, ssize, sfoff, sfsize, sprot) in enumerate(segments):
        if saddr < base:
            base = saddr
        if saddr + ssize > end_va:
            end_va = saddr + ssize
        if entry >= saddr and (entry - saddr) < sfsize and (sprot & 4) != 0:
            executable = True
        for oidx in range(idx):
            oaddr, osize = segments[oidx][0], segments[oidx][1]
            if saddr < oaddr + osize and oaddr < saddr + ssize:
                return None, "kernel.macho 存在重叠的虚拟地址段"
    if (not executable or (entry & 3) != 0 or (base & _DARWIN_PAGE_MASK) != 0
            or base > _DARWIN_MAX_U64 - _DARWIN_WINDOW_SIZE
            or (end_va - base) > (_DARWIN_WINDOW_SIZE - _DARWIN_SIZE_2MB)):
        return None, "kernel.macho 入口点不在可执行文件映射内或虚拟地址窗口越界"
    return {"segments": segments, "base": base, "end": end_va, "entry": entry, "filetype": filetype, "cpusubtype": cpusubtype, "sizeofcmds": sizeofcmds}, None


def parse_kernel_layout(path: str):
    """Validate kernel.macho and return (kernel_info_dict, error_or_None)."""
    if os.path.islink(path) or not os.path.isfile(path):
        return None, "kernel.macho 缺失或不是普通文件"
    size = os.path.getsize(path)
    if size == 0:
        return None, "kernel.macho 为空"
    if size > KERNEL_MAX_BYTES:
        return None, "kernel.macho 大小 %d 字节超过 EFI KERNEL_LIMIT 上限（%d 字节）" % (size, KERNEL_MAX_BYTES)
    if size < 32:
        return None, "kernel.macho 小于 Mach-O 64 位头部（32 字节）"
    try:
        with open(path, "rb") as f:
            hdr_peek = f.read(32)
            if len(hdr_peek) < 32:
                return None, "kernel.macho 读取失败"
            magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, _res = struct.unpack("<8I", hdr_peek)
            if (magic != 0xFEEDFACF or cputype != 0x0100000C
                    or (cpusubtype & 0x00FFFFFF) not in (0, 2)
                    or filetype not in (2, 12)):
                return None, "kernel.macho 不是有效的 ARM64 64-bit Mach-O 内核（magic=0x%x cpu=0x%x type=%d）" % (magic, cputype, filetype)
            if sizeofcmds > size - 32:
                return None, "kernel.macho sizeofcmds 超过文件大小"
            f.seek(0)
            data = f.read(32 + sizeofcmds) if filetype == 2 else f.read()
    except OSError as e:
        return None, "kernel.macho 读取失败: %s" % e
    kernel, err = _parse_kernel_header(data, size, 0)
    if err:
        return None, err
    err2 = validate_kernel_macho(path)
    if err2:
        return None, err2
    return kernel, None


def validate_kernel_macho(path: str):
    """Validate kernel.macho against EFI DarwinBoot.c ParseKernelHeader + ParseKernel (lines 149-287)."""
    if os.path.islink(path) or not os.path.isfile(path):
        return "kernel.macho 缺失或不是普通文件"
    size = os.path.getsize(path)
    if size == 0:
        return "kernel.macho 为空"
    if size > KERNEL_MAX_BYTES:
        return "kernel.macho 大小 %d 字节超过 EFI KERNEL_LIMIT 上限（%d 字节）" % (size, KERNEL_MAX_BYTES)
    if size < 32:
        return "kernel.macho 小于 Mach-O 64 位头部（32 字节）"
    try:
        with open(path, "rb") as f:
            hdr_peek = f.read(32)
            if len(hdr_peek) < 32:
                return "kernel.macho 读取失败"
            magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, _res = struct.unpack("<8I", hdr_peek)
            if (magic != 0xFEEDFACF or cputype != 0x0100000C
                    or (cpusubtype & 0x00FFFFFF) not in (0, 2)
                    or filetype not in (2, 12)):
                return "kernel.macho 不是有效的 ARM64 64-bit Mach-O 内核（magic=0x%x cpu=0x%x type=%d）" % (magic, cputype, filetype)
            if sizeofcmds > size - 32:
                return "kernel.macho sizeofcmds 超过文件大小"
            if filetype == 2:
                f.seek(0)
                data = f.read(32 + sizeofcmds)
            else:
                f.seek(0)
                data = f.read()
    except OSError as e:
        return "kernel.macho 读取失败: %s" % e

    kernel, err = _parse_kernel_header(data, size, 0)
    if err:
        return err
    if kernel["filetype"] != 12:
        return None

    off = 32
    end = 32 + kernel["sizeofcmds"]
    found = False
    while off < end:
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmd == 0x80000035:  # LC_FILESET_ENTRY
            if cmdsize < 40:
                return "kernel.macho LC_FILESET_ENTRY 长度小于 40"
            vmaddr, fhdr = struct.unpack_from("<QQ", data, off + 8)
            name_off = struct.unpack_from("<I", data, off + 24)[0]
            if name_off < 32 or name_off >= cmdsize:
                return "kernel.macho LC_FILESET_ENTRY 名称偏移非法"
            nul_idx = data.find(b"\x00", off + name_off, off + cmdsize)
            if nul_idx < 0:
                return "kernel.macho LC_FILESET_ENTRY 名称缺少 NUL 终止符"
            entry_name = data[off + name_off:nul_idx]
            if fhdr > size or (size - fhdr) < 32 or (fhdr & 7) != 0:
                return "kernel.macho LC_FILESET_ENTRY 内嵌头偏移非法"
            covered = False
            for paddr, psize, pfoff, pfsize, pprot in kernel["segments"]:
                if fhdr >= pfoff and (fhdr - pfoff) <= pfsize and 32 <= pfsize - (fhdr - pfoff) and vmaddr == paddr + (fhdr - pfoff):
                    covered = True
                    break
            if not covered:
                return "kernel.macho LC_FILESET_ENTRY 未被父段完整映射"
            if entry_name == b"com.apple.kernel":
                if found:
                    return "kernel.macho fileset 包含重复的 com.apple.kernel"
                m_csub, m_ftype = struct.unpack_from("<II", data, fhdr + 8)
                m_flags = struct.unpack_from("<I", data, fhdr + 24)[0]
                if m_ftype != 2 or m_csub != kernel["cpusubtype"] or (m_flags & 0x80000000) == 0:
                    return "kernel.macho fileset 中 com.apple.kernel 头部标志或子类型非法"
                found = True
                member, merr = _parse_kernel_header(data, size, fhdr)
                if merr or member["entry"] != kernel["entry"]:
                    return "kernel.macho fileset 中 com.apple.kernel 校验失败: %s" % (merr or "入口地址不一致")
                for caddr, csize, cfoff, cfsize, cprot in member["segments"]:
                    ccov = False
                    for paddr, psize, pfoff, pfsize, pprot in kernel["segments"]:
                        if (caddr >= paddr and (caddr - paddr) <= psize
                                and csize <= psize - (caddr - paddr)
                                and (cprot & ~pprot) == 0
                                and (cfsize == 0 or (
                                    (caddr - paddr) <= pfsize
                                    and cfsize <= pfsize - (caddr - paddr)
                                    and cfoff == pfoff + (caddr - paddr)))):
                            ccov = True
                            break
                    if not ccov:
                        return "kernel.macho fileset 中 com.apple.kernel 段未被父段覆盖"
        off += cmdsize
    if not found:
        return "kernel.macho fileset 缺少有效的 com.apple.kernel 成员"
    return None


def validate_trustcache(path: str):
    """Exact port of EFI DarwinBoot.c:432-458 ValidTrustCaches()."""
    if os.path.islink(path) or not os.path.isfile(path):
        return "kernel.macho.trustcache 缺失或不是普通文件"
    size = os.path.getsize(path)
    if size < 8:
        return "kernel.macho.trustcache 大小不足 8 字节（%d B，EFI ValidTrustCaches 将拒绝）" % size
    if size > TRUSTCACHE_MAX_BYTES:
        return "kernel.macho.trustcache 超过 EFI 16 MiB 上限（%d B > %d B）" % (size, TRUSTCACHE_MAX_BYTES)
    with open(path, "rb") as f:
        data = f.read()
    if len(data) != size:
        return "kernel.macho.trustcache 读取长度不一致"
    count = int.from_bytes(data[0:4], "little")
    if count == 0 or count > 128 or count > (size - 4) // 4:
        return "kernel.macho.trustcache 段数非法（count=%d，EFI ValidTrustCaches 将拒绝）" % count
    for idx in range(count):
        start = int.from_bytes(data[4 + idx * 4:8 + idx * 4], "little")
        end = int.from_bytes(data[8 + idx * 4:12 + idx * 4], "little") if idx + 1 < count else size
        if start < 4 + count * 4 or (start & 3) != 0 or end > size or end < start or (end - start) < 24:
            return "kernel.macho.trustcache 第 %d 段偏移非法（start=%d, end=%d）" % (idx, start, end)
        ver = int.from_bytes(data[start:start + 4], "little")
        if ver != 2:
            return "kernel.macho.trustcache 第 %d 段版本不是 2（version=%d）" % (idx, ver)
        entries = int.from_bytes(data[start + 20:start + 24], "little")
        if entries > (end - start - 24) // 24 or (end - start) != 24 + entries * 24:
            return "kernel.macho.trustcache 第 %d 段条目数与长度不匹配（entries=%d）" % (idx, entries)
        prev_hash = None
        for e in range(entries):
            hoff = start + 24 + e * 24
            htype = data[hoff + 20]
            if htype < 1 or htype > 4:
                return "kernel.macho.trustcache 第 %d 段第 %d 条 hash_type 非法（%d）" % (idx, e, htype)
            cur_hash = data[hoff:hoff + 20]
            if prev_hash is not None and prev_hash >= cur_hash:
                return "kernel.macho.trustcache 第 %d 段哈希未严格升序（EFI ValidTrustCaches 将拒绝）" % idx
            prev_hash = cur_hash
    return None


def _normalize_efi_esp_path(raw_path: str):
    """Exact port of UniXNU Config.c MakePath + Volume.c UniXNUNormalizePath (Base = /EFI/UniXNU).
    Rejects empty, trailing separators (Volume.c:108-120), non-ASCII (Volume.c:117 maps to '_'),
    dot segments, and fv:."""
    if not isinstance(raw_path, str) or not raw_path or raw_path != raw_path.strip():
        return None
    if raw_path.startswith("fv:"):
        return None
    if raw_path.endswith("/") or raw_path.endswith("\\"):
        return None
    if any(ord(ch) >= 0x7F or ord(ch) < 0x20 for ch in raw_path):
        return None
    is_abs = raw_path[0] in ("/", "\\")
    parts = [seg for seg in raw_path.replace("\\", "/").split("/") if seg]
    if not parts or any(seg in (".", "..") for seg in parts):
        return None
    if is_abs:
        return "/".join(parts)
    return "EFI/UniXNU/" + "/".join(parts)


def _is_ota_managed_volatile_path(norm_path: str) -> bool:
    low = norm_path.lower()
    managed = CORE_FILES + [GPUADDON, TOML] + [
        "EFI/UniXNU/" + name for name in (LICENSES, "ota-version.json", "ota-state.json")
    ]
    return (".ota-tmp" in low or low.startswith(("efi/unixnu/payloads.prev", "efi/unixnu/unixnu.toml.prev"))
            or any(low == rel.lower() or low.startswith(rel.lower() + "/") for rel in managed))


def inspect_ramdisk_file(path: str, expect_packed: bool = False):
    """Exact port of DarwinBoot PackedRamdisk.h RamdiskLayout(). Returns (info_dict, err_or_None)."""
    if os.path.islink(path) or not os.path.isfile(path):
        return None, "initrd 镜像文件不存在或不是普通文件: %s" % path
    size = os.path.getsize(path)
    if size == 0 or size > KERNEL_MAX_BYTES:
        return None, "initrd 镜像大小非法（%d 字节，允许 1..256 MiB）" % size
    try:
        with open(path, "rb") as f:
            hdr = f.read(32)
            if len(hdr) < 8 or hdr[:8] != b"DBRDISK1":
                if expect_packed:
                    return None, "ADT 声明了 PackedRAMDisk，但 initrd 不是有效的 DBRDISK1 packed 镜像（EFI 将拒绝启动）"
                return {"input_size": size, "expanded_size": size, "is_packed": False}, None
            if len(hdr) < 32:
                return None, "initrd DBRDISK1 头部截断"
            ver, pagesz, logical, count = struct.unpack("<IIQQ", hdr[8:32])
            if ver != 1 or pagesz != 4096:
                return None, "initrd DBRDISK1 版本或页大小非法（ver=%d pagesz=%d）" % (ver, pagesz)
            if logical == 0 or logical > (1 << 40) or (logical & 0xFFF) != 0 or count > 65536 or count > (size - 32) // 16:
                return None, "initrd DBRDISK1 逻辑大小或区段数量非法"
            tbl_bytes = f.read(count * 16)
            if len(tbl_bytes) != count * 16:
                return None, "initrd DBRDISK1 区段表截断"
            cursor = 32 + count * 16
            end = 0
            for i in range(count):
                off_i, len_i = struct.unpack_from("<QQ", tbl_bytes, i * 16)
                if (len_i == 0 or ((off_i | len_i) & 0xFFF) != 0 or off_i < end
                        or off_i > logical or len_i > logical - off_i or len_i > size - cursor):
                    return None, "initrd DBRDISK1 区段偏移或长度非法"
                end = off_i + len_i
                cursor += len_i
            if cursor != size:
                return None, "initrd DBRDISK1 文件尾部存在多余或缺失字节"
            return {"input_size": size, "expanded_size": logical, "is_packed": True}, None
    except OSError as e:
        return None, "initrd 读取失败: %s" % e


def validate_ramdisk_file(path: str, expect_packed: bool = False):
    _, err = inspect_ramdisk_file(path, expect_packed=expect_packed)
    return err


def _align16k(val: int) -> int:
    return (val + 0x3FFF) & ~0x3FFF


def validate_darwinboot_layout(kernel_base: int, kernel_end: int, tree_size: int,
                               ramdisk_bytes: int, tc_size: int, addon_size: int,
                               policy_size: int, window_size: int, has_excluded: bool):
    """Exact port of DarwinBoot.c:658-675 PlaceImage() and DarwinBoot.c:1226 Used > WindowSize - BLOCK_SIZE."""
    block_size = 32 * 1024 * 1024
    if kernel_base > _DARWIN_MAX_U64 - window_size:
        return "DarwinBoot 内核基址与 ADT 实际窗口相加溢出"
    offset = kernel_base & (block_size - 1)
    head_prefix = offset if has_excluded else 0
    addr = block_size + offset
    args_off = _align16k(addr + (kernel_end - kernel_base))
    tree_off = args_off + 16384
    rd_off = _align16k(tree_off + tree_size)
    tc_off = _align16k(rd_off + _align16k(ramdisk_bytes))
    addon_off = _align16k(tc_off + tc_size)
    policy_off = _align16k(addon_off + addon_size)
    used = head_prefix + (_align16k(policy_off + policy_size) - addr)
    limit = window_size - block_size
    if used > limit:
        return (
            "DarwinBoot 最终内存布局超限：总占用 %.2f MiB（kernel+ADT+RAMDisk+TrustCache+GpuAddon+RootPolicies+对齐）"
            "超过窗口可用上限 %.2f MiB（window=%d MiB - 32 MiB 保留块，EFI DarwinBoot.c:1226 将返回 EFI_BAD_BUFFER_SIZE）"
            % (used / (1024 * 1024), limit / (1024 * 1024), window_size // (1024 * 1024))
        )
    return None


def validate_initrd_with_adt(adt_path: str, initrd_spec, root_dir=None):
    """Cross-check default entry initrd against ADT /chosen/memory-map/RAMDisk|PackedRAMDisk (DarwinBoot.c:1031,1093-1101)."""
    slots, err = parse_adt_slots(adt_path)
    if err:
        return err
    has_initrd = bool(initrd_spec)
    rd_mode = slots.get("RAMDisk_mode")
    has_rd = bool(slots.get("RAMDisk"))
    if has_initrd and not has_rd:
        return "默认启动项指定了 initrd，但 kernel.macho.adt 缺少 /chosen/memory-map/RAMDisk 槽位（EFI 将拒绝启动）"
    if not has_initrd and has_rd:
        return "kernel.macho.adt 声明了 /chosen/memory-map/%s 槽位，但默认启动项未指定 initrd（EFI 将返回 EFI_UNSUPPORTED）" % (rd_mode or "RAMDisk")
    if has_initrd and isinstance(initrd_spec, str) and root_dir:
        rd_path = os.path.join(root_dir, initrd_spec)
        if not os.path.isfile(rd_path):
            return "默认启动项指定的 initrd 文件不存在: %s（EFI Boot.c 将无法加载）" % initrd_spec
        rerr = validate_ramdisk_file(rd_path, expect_packed=(rd_mode == "PackedRAMDisk"))
        if rerr:
            return rerr
    return None


def parse_adt_slots(path: str):
    """Parse Apple Device Tree binary (DarwinBoot.c:305-405,1075,1091) and return (slots_dict, error_or_None)."""
    if os.path.islink(path) or not os.path.isfile(path):
        return {}, "kernel.macho.adt 缺失或不是普通文件"
    fsize = os.path.getsize(path)
    if fsize < 8:
        return {}, "kernel.macho.adt 大小异常（%d B < 8 B）" % fsize
    if fsize > ADT_MAX_BYTES:
        return {}, "kernel.macho.adt 超过 EFI 16 MiB 读取上限（%d B > %d B）" % (fsize, ADT_MAX_BYTES)
    with open(path, "rb") as f:
        data = f.read()
    size = len(data)
    if size != fsize:
        return {}, "kernel.macho.adt 读取长度不一致"
    state = {"off": 0, "ramdisk_off": None, "keep_packed": False, "addon_off": None, "trust_off": None, "policy_off": None, "win_size": 0, "win_floor": 0, "excl_off": None, "inputs_off": None}

    def walk(depth: int, parent_path: int):
        if depth > 64:
            return "ADT 嵌套深度超过 64"
        off = state["off"]
        if size - off < 8:
            return "ADT 节点头截断"
        props = int.from_bytes(data[off:off + 4], "little")
        children = int.from_bytes(data[off + 4:off + 8], "little")
        off += 8
        if props > (size - off) // 36:
            return "ADT 属性数量越界"
        node_name = None
        ramdisk_cand = None
        ramdisk_is_packed = False
        addon_cand = None
        trust_cand = None
        policy_cand = None
        mem_cand = None
        floor_cand = None
        excl_cand = None
        inputs_cand = None
        for _ in range(props):
            if size - off < 36:
                return "ADT 属性头截断"
            raw_name = data[off:off + 32]
            nul = raw_name.find(0)
            if nul < 0:
                return "ADT 属性名缺少 NUL 终止符"
            pname = raw_name[:nul]
            plen = int.from_bytes(data[off + 32:off + 36], "little")
            off += 36
            if plen > size - off:
                return "ADT 属性数据越界"
            if pname == b"name":
                if node_name is not None:
                    return "ADT 节点存在重复 name 属性"
                node_name = data[off:off + plen]
            elif pname == b"GpuAddon":
                if addon_cand is not None or plen != 16:
                    return "ADT GpuAddon 属性重复或长度不为 16 字节"
                addon_cand = off
            elif pname == b"TrustCache":
                if trust_cand is not None or plen != 16:
                    return "ADT TrustCache 属性重复或长度不为 16 字节"
                trust_cand = off
            elif pname == b"RootPolicies":
                if policy_cand is not None or plen != 16:
                    return "ADT RootPolicies 属性重复或长度不为 16 字节"
                policy_cand = off
            elif pname in (b"RAMDisk", b"PackedRAMDisk"):
                if ramdisk_cand is not None or plen != 16:
                    return "ADT RAMDisk/PackedRAMDisk 属性重复或长度不为 16 字节"
                ramdisk_cand = off
                ramdisk_is_packed = (pname == b"PackedRAMDisk")
            elif pname == b"darwinboot-memory-size":
                if mem_cand is not None or plen != 8:
                    return "ADT darwinboot-memory-size 属性重复或长度不为 8 字节"
                mem_cand = off
            elif pname == b"darwinboot-memory-floor":
                if floor_cand is not None or plen != 8:
                    return "ADT darwinboot-memory-floor 属性重复或长度不为 8 字节"
                floor_cand = off
            elif pname == b"darwinboot-memory-excluded":
                if excl_cand is not None or plen < 16 or (plen & 15) != 0 or data[off:off + plen] != b"\x00" * plen:
                    return "ADT darwinboot-memory-excluded 属性非法或非零"
                excl_cand = off
            elif pname == b"darwinboot-loader-inputs":
                if inputs_cand is not None or plen != 64 or data[off:off + plen] != b"\x00" * 64:
                    return "ADT darwinboot-loader-inputs 属性必须精确为 64 字节全零（LoaderInputs.h: 2*32）"
                inputs_cand = off
            off += plen
            aligned = (off + 3) & ~3
            if aligned > size:
                return "ADT 属性对齐越界"
            off = aligned
        state["off"] = off
        cur_path = 3
        if depth == 0:
            cur_path = 0
        elif depth == 1 and parent_path == 0 and node_name == b"chosen\x00":
            cur_path = 1
        elif depth == 2 and parent_path == 1 and node_name == b"memory-map\x00":
            cur_path = 2
        if ramdisk_cand is not None and ramdisk_is_packed and cur_path != 2:
            return "ADT PackedRAMDisk 属性出现在非 /chosen/memory-map 节点（DarwinBoot 与 NativeRamBlock 模式语义冲突）"
        if cur_path == 2 and ramdisk_cand is not None:
            if state["ramdisk_off"] is not None:
                return "ADT /chosen/memory-map 存在重复 RAMDisk 属性"
            if data[ramdisk_cand:ramdisk_cand + 16] != b"\x00" * 16:
                return "ADT /chosen/memory-map/RAMDisk 原始槽位非零（EFI 将拒绝启动）"
            state["ramdisk_off"] = ramdisk_cand
            state["keep_packed"] = ramdisk_is_packed
        if mem_cand is not None:
            if cur_path != 1 or state["win_size"] != 0:
                return "ADT darwinboot-memory-size 位置非法或重复"
            ws = int.from_bytes(data[mem_cand:mem_cand + 8], "little")
            if ws < 0x10000000 or ws > 0x400000000 or (ws & 0x1FFFFF) != 0:
                return "ADT darwinboot-memory-size 值非法（需 256 MiB..16 GiB 且 2 MiB 对齐）"
            state["win_size"] = ws
        if floor_cand is not None:
            if cur_path != 1 or state["win_floor"] != 0:
                return "ADT darwinboot-memory-floor 位置非法或重复"
            wf = int.from_bytes(data[floor_cand:floor_cand + 8], "little")
            if wf == 0 or (wf & 0x1FFFFF) != 0:
                return "ADT darwinboot-memory-floor 值非法"
            state["win_floor"] = wf
        if excl_cand is not None:
            if cur_path != 1 or state["excl_off"] is not None:
                return "ADT darwinboot-memory-excluded 位置非法或重复"
            state["excl_off"] = excl_cand
        if inputs_cand is not None:
            if cur_path != 1 or state["inputs_off"] is not None:
                return "ADT darwinboot-loader-inputs 位置非法或重复"
            state["inputs_off"] = inputs_cand
        if cur_path == 2 and addon_cand is not None:
            if state["addon_off"] is not None:
                return "ADT /chosen/memory-map 存在重复 GpuAddon 属性"
            if data[addon_cand:addon_cand + 16] != b"\x00" * 16:
                return "ADT /chosen/memory-map/GpuAddon 原始槽位非零（EFI 将拒绝启动）"
            state["addon_off"] = addon_cand
        if cur_path == 2 and trust_cand is not None:
            if state["trust_off"] is not None:
                return "ADT /chosen/memory-map 存在重复 TrustCache 属性"
            if data[trust_cand:trust_cand + 16] != b"\x00" * 16:
                return "ADT /chosen/memory-map/TrustCache 原始槽位非零（EFI 将拒绝启动）"
            state["trust_off"] = trust_cand
        if policy_cand is not None:
            if cur_path != 2 or state["policy_off"] is not None:
                return "ADT RootPolicies 位置非法或重复（EFI 将拒绝启动）"
            if data[policy_cand:policy_cand + 16] != b"\x00" * 16:
                return "ADT /chosen/memory-map/RootPolicies 原始槽位非零（EFI 将拒绝启动）"
            state["policy_off"] = policy_cand
        for _ in range(children):
            err = walk(depth + 1, cur_path)
            if err:
                return err
        return None

    err = walk(0, -1)
    if err:
        return {}, "kernel.macho.adt 解析失败: %s" % err
    if state["off"] != size:
        return {}, "kernel.macho.adt 末尾存在 %d 字节未解析尾部数据（EFI DarwinBoot.c:1091 将拒绝启动）" % (size - state["off"])
    if state["win_floor"] != 0 and state["excl_off"] is None:
        return {}, "kernel.macho.adt 声明了 darwinboot-memory-floor 但缺少 darwinboot-memory-excluded（EFI 将拒绝启动）"
    if state["keep_packed"] and state["ramdisk_off"] is None:
        return {}, "kernel.macho.adt 声明了 PackedRAMDisk 但不在 /chosen/memory-map 中（EFI 将拒绝启动）"
    rd_mode = "PackedRAMDisk" if state["keep_packed"] else ("RAMDisk" if state["ramdisk_off"] is not None else None)
    return {
        "RAMDisk": state["ramdisk_off"] is not None,
        "RAMDisk_mode": rd_mode,
        "GpuAddon": state["addon_off"] is not None,
        "TrustCache": state["trust_off"] is not None,
        "RootPolicies": state["policy_off"] is not None,
        "window_size": state["win_size"] if state["win_size"] != 0 else _DARWIN_WINDOW_SIZE,
        "has_excluded": state["excl_off"] is not None,
    }, None


def parse_adt_gpu_addon(path: str):
    """Parse Apple Device Tree binary and return (has_gpu_addon_slot, error_or_None)."""
    slots, err = parse_adt_slots(path)
    if err:
        return False, err
    return bool(slots.get("GpuAddon")), None


def validate_gpuaddon_with_adt(adt_path: str, gpu_path):
    """Cross-check ADT /chosen/memory-map/GpuAddon slot against kernel.macho.gpuaddon (DarwinBoot.c:1123-1134)."""
    has_slot, adt_err = parse_adt_gpu_addon(adt_path)
    if adt_err:
        return adt_err
    if gpu_path is not None:
        gerr = validate_gpuaddon_file(gpu_path)
        if gerr:
            return gerr
        if not has_slot:
            return "kernel.macho.gpuaddon 存在，但 kernel.macho.adt 缺少 /chosen/memory-map/GpuAddon 槽位（EFI 将拒绝启动）"
    else:
        if has_slot:
            return "kernel.macho.adt 声明了 /chosen/memory-map/GpuAddon 槽位，但缺少 kernel.macho.gpuaddon（EFI 将拒绝启动）"
    return None


def validate_unixnu_toml(data: bytes, allow_legacy_dup_persist: bool = False):
    """Return (errors, info). Strict EFI-aligned TOML validation + XNU boot-args safety rules."""
    errors = []
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ["unixnu.toml 不是有效的 UTF-8 文本"], {}
    try:
        doc = parse_toml_strict(text)
    except TomlParseError as e:
        return ["unixnu.toml 严格 TOML 解析失败: %s" % e], {}

    entries = doc.get("entry")
    if not isinstance(entries, list) or not entries or not all(isinstance(e, dict) for e in entries):
        errors.append("unixnu.toml 中没有有效的 [[entry]] 启动项")
        entries = []

    boot = doc.get("boot")
    default_id = None
    if not isinstance(boot, dict) or "default" not in boot:
        errors.append("unixnu.toml 缺少 [boot].default 默认启动项")
    else:
        raw_def = boot.get("default")
        if not isinstance(raw_def, str) or not raw_def.strip():
            errors.append("[boot].default 必须是非空字符串（禁止使用数字索引或空值）")
        else:
            default_id = raw_def

    info = {"entries": len(entries), "default": default_id, "args_bytes": {}, "data_persist": 0, "log_reserve": DEFAULT_LOG_RESERVE_MIB}

    seen_ids = set()
    entry_by_id = {}
    for idx, kv in enumerate(entries):
        eid = kv.get("id")
        if not isinstance(eid, str) or not eid.strip():
            errors.append("第 %d 个 [[entry]] 缺少有效的字符串 id" % (idx + 1))
            eid = "#%d" % (idx + 1)
        else:
            if eid in seen_ids:
                errors.append("[[entry]] 存在重复 id '%s'" % eid)
            seen_ids.add(eid)
            entry_by_id[eid] = kv

        if kv.get("enabled") is not False:
            etype = kv.get("type", "efi")
            if not isinstance(etype, str) or etype not in VALID_ENTRY_TYPES:
                errors.append("启动项 '%s' 的 type '%r' 不在 EFI 支持列表（efi/linux/xnu/action）" % (eid, etype))
            elif etype != "action":
                epath = kv.get("path")
                if not isinstance(epath, str) or not epath.strip():
                    errors.append("启动项 '%s'（type=%s）缺少非空 path 字段" % (eid, etype))

        if "kext" in kv:
            errors.append("启动项 '%s' 包含 kext 配置（DarwinBoot 不支持且非表数组会触发 KextConfigError）" % eid)
        args = kv.get("args")
        if args is not None:
            if not isinstance(args, str):
                errors.append("启动项 '%s' 的 args 必须是字符串" % eid)
            else:
                n = len(args.encode("utf-8"))
                info["args_bytes"][eid] = n
                if n > ARGS_MAX_BYTES:
                    errors.append("启动项 '%s' 的 args 长度 %d 字节，超过上限 %d 字节" % (eid, n, ARGS_MAX_BYTES))
                if _has_data_reset_token(args):
                    errors.append("启动项 '%s' 的 args 含 data-reset（会清空 macOS 数据），禁止出现在普通启动参数中" % eid)
                dp_hits = _extract_boot_arg_occurrences(args, "data-persist")
                if not allow_legacy_dup_persist and len(dp_hits) > 1:
                    errors.append("启动项 '%s' 的 args 包含重复的 data-persist 参数" % eid)
                for tok, v in dp_hits:
                    if v is None or v < 0 or v > 2:
                        errors.append("启动项 '%s' 的 data-persist 参数非法: %s" % (eid, tok))
                lr_hits = _extract_boot_arg_occurrences(args, "log-reserve")
                if len(lr_hits) > 1:
                    errors.append("启动项 '%s' 的 args 包含重复的 log-reserve 参数" % eid)
                for tok, v in lr_hits:
                    if v is None or v < 0 or v > 16384:
                        errors.append("启动项 '%s' 的 log-reserve 参数非法: %s" % (eid, tok))

        has_confirm = "confirm" in kv
        has_ct = "confirm_titles" in kv
        has_ca = "confirm_args" in kv
        if has_ct or has_ca:
            confirm_val = kv.get("confirm")
            ct_val = kv.get("confirm_titles")
            ca_val = kv.get("confirm_args")
            if not isinstance(confirm_val, str) or not confirm_val.strip():
                errors.append("启动项 '%s' 使用 confirm_titles/confirm_args 但缺少非空 confirm 确认提示" % eid)
            if (not isinstance(ct_val, list) or not isinstance(ca_val, list)
                    or len(ct_val) == 0 or len(ct_val) != len(ca_val)
                    or not all(isinstance(x, str) and x.strip() for x in ct_val)
                    or not all(isinstance(x, str) and x.strip() for x in ca_val)):
                errors.append("启动项 '%s' 的 confirm_titles 与 confirm_args 必须为等长非空字符串数组" % eid)
            else:
                base_a = args if isinstance(args, str) else ""
                for ca in ca_val:
                    joined = base_a + " " + ca
                    comb = len(joined.encode("utf-8"))
                    if comb > CONFIRM_ARGS_MAX_BYTES:
                        errors.append("启动项 '%s' 的 confirm_args 拼接后长度 %d 字节，超过上限 %d 字节" % (eid, comb, CONFIRM_ARGS_MAX_BYTES))
        elif has_confirm:
            if not isinstance(kv.get("confirm"), str) or not kv["confirm"].strip():
                errors.append("启动项 '%s' 的 confirm 必须是非空字符串" % eid)

    if default_id is not None and entries:
        if default_id not in entry_by_id:
            errors.append("[boot].default='%s' 在 [[entry]] 中不存在" % default_id)
        else:
            dkv = entry_by_id[default_id]
            if dkv.get("type") != "xnu":
                errors.append("默认启动项 '%s' 的 type 必须严格为小写 'xnu'" % default_id)
            dpath = dkv.get("path")
            if not isinstance(dpath, str) or not dpath.strip():
                errors.append("默认启动项 '%s' 缺少非空 path 字段（EFI 将报错）" % default_id)
            else:
                norm_dpath = _normalize_efi_esp_path(dpath)
                if norm_dpath is None or norm_dpath.lower() != "efi/unixnu/payloads/kernel.macho":
                    errors.append("默认启动项 '%s' 的 path='%s' 经 EFI UniXNUNormalizePath 解析后未指向 /EFI/UniXNU/Payloads/kernel.macho" % (default_id, dpath))
            if "dtb" in dkv:
                errors.append("默认启动项 '%s' 包含 dtb 字段（EFI DarwinBoot.c:1025 拒绝任何非空 DeviceTree）" % default_id)
            if "initrd" in dkv:
                dinitrd = dkv.get("initrd")
                if not isinstance(dinitrd, str) or dinitrd == "":
                    errors.append("默认启动项 '%s' 的 initrd 必须为非空字符串（EFI Volume.c 将空字符串解析为目录并拒绝启动）" % default_id)
                else:
                    norm_rd = _normalize_efi_esp_path(dinitrd)
                    if norm_rd is None or _is_ota_managed_volatile_path(norm_rd):
                        errors.append("默认启动项 '%s' 的 initrd='%s' 路径非法（不允许空路径、尾斜杠、非 ASCII、fv: 或 OTA 备份目录）" % (default_id, dinitrd))
                    else:
                        info["default_has_initrd"] = True
                        info["default_initrd"] = norm_rd
            if dkv.get("enabled") is False:
                errors.append("[boot].default='%s' 指向已禁用（enabled=false）的启动项" % default_id)
            if (default_id.lower() in ("install", "reset")
                    or "confirm" in dkv or "confirm_titles" in dkv or "confirm_args" in dkv):
                errors.append("[boot].default='%s' 指向安装/重置项，禁止设为默认启动项" % default_id)
            d_args_s = dkv.get("args") if isinstance(dkv.get("args"), str) else ""
            p, r, up = _effective_store_params_for_args(d_args_s)
            info["data_persist"] = p
            info["log_reserve"] = r
            info["ufs_part"] = up

    # Reject any non-entry table carrying args with data-reset
    for k, v in doc.items():
        if k == "entry":
            continue
        if k == "args" and isinstance(v, str) and _has_data_reset_token(v):
            errors.append("顶层 args 含 data-reset")
        elif isinstance(v, dict) and isinstance(v.get("args"), str) and _has_data_reset_token(v["args"]):
            errors.append("[%s] 的 args 含 data-reset" % k)

    # Reject dtb / empty initrd on any enabled XNU entry, and check all enabled normal XNU entries uniformly
    info["normal_initrds"] = []
    persist_initrds = set()
    non_confirm_layouts = set()
    for kv in entries:
        if not isinstance(kv, dict) or kv.get("enabled") is False or kv.get("type") != "xnu":
            continue
        eid_c = kv.get("id") if isinstance(kv.get("id"), str) else "?"
        if (_normalize_efi_esp_path(kv.get("path")) or "").lower() != "efi/unixnu/payloads/kernel.macho":
            errors.append("启动项 '%s' 的 path 必须指向受管理的 Payloads/kernel.macho" % eid_c)
        if "dtb" in kv and eid_c != default_id:
            errors.append("启动项 '%s' 包含 dtb 字段（EFI DarwinBoot.c:1025 拒绝任何非空 DeviceTree）" % eid_c)
        entry_initrd = None
        if "initrd" in kv:
            raw_rd = kv.get("initrd")
            if not isinstance(raw_rd, str) or raw_rd == "":
                if eid_c != default_id:
                    errors.append("启动项 '%s' 的 initrd 必须为非空字符串" % eid_c)
            else:
                nrd = _normalize_efi_esp_path(raw_rd)
                if nrd is None or _is_ota_managed_volatile_path(nrd):
                    if eid_c != default_id:
                        errors.append("启动项 '%s' 的 initrd='%s' 路径非法" % (eid_c, raw_rd))
                else:
                    entry_initrd = nrd
        has_full_confirm = (
            isinstance(kv.get("confirm"), str) and bool(kv["confirm"].strip())
            and isinstance(kv.get("confirm_args"), list) and len(kv["confirm_args"]) > 0
            and isinstance(kv.get("confirm_titles"), list) and len(kv["confirm_titles"]) == len(kv["confirm_args"])
        )
        if has_full_confirm:
            continue
        if entry_initrd not in info["normal_initrds"]:
            info["normal_initrds"].append(entry_initrd)
        a_c = kv.get("args") if isinstance(kv.get("args"), str) else ""
        layout_c = _effective_store_params_for_args(a_c)
        non_confirm_layouts.add(layout_c)
        if layout_c[0] > 0:
            persist_initrds.add(entry_initrd.lower() if entry_initrd else "")
    if not allow_legacy_dup_persist and len(non_confirm_layouts) > 1:
        errors.append("多个常规 XNU 启动项存在不一致的 data-persist/log-reserve/ufs-part 布局（%s），安装后将导致后续更新拒绝" % (sorted(non_confirm_layouts, key=lambda x: (x[0], x[1], x[2] or "")),))
    if len(persist_initrds) > 1:
        errors.append("多个启用持久化的常规 XNU 启动项指定了不同的 initrd seed（%s），可能导致旧 Data 不可见" % (sorted(persist_initrds),))
    info["persist_initrds"] = sorted(persist_initrds)

    return errors, info


# ---------------------------------------------------------------- stage lookup
def find_unixnu_dir(stage):
    cands = [
        os.path.join(stage, "EFI", "UniXNU"),
        os.path.join(stage, "02-macos_esp-payload", "EFI", "UniXNU"),
        stage,
    ]
    for c in cands:
        if os.path.isfile(os.path.join(c, "unixnu.toml")) and os.path.isdir(os.path.join(c, "Payloads")):
            return os.path.abspath(c)
    raise PackError("在 %s 下找不到 EFI/UniXNU/unixnu.toml + Payloads/（支持 stage 根目录、02-macos_esp-payload/ 或直接 EFI/UniXNU/）" % stage)


def gpuaddon_proprietary_markers(path):
    markers = []
    pats = [b"lib/corefp/", b"libCoreFP", b"libCoreADI", b"libCoreLSKD", b"libFPDIFor3P", b"libstoreapi"]
    found = set()
    tail = b""
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 22), b""):
            buf = tail + chunk
            for p in pats:
                if p in buf:
                    found.add(p.decode())
            tail = buf[-32:]
    return sorted(found)


def collect_licenses(roots):
    wanted = [
        ("UniXNU/LICENSE", "UniXNU (BSD-2-Clause-Patent)"),
        ("UniXNU-sheng/LICENSE", "UniXNU-sheng (BSD-2-Clause-Patent)"),
        ("UniXNU-sheng/drivers/ShengUfs/LICENSE", "ShengUfs (BSD-2-Clause)"),
    ]
    out = []
    for rel, title in wanted:
        for root in roots:
            p = os.path.join(root, rel)
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    out.append((title, rel, f.read().rstrip() + "\n"))
                break
        else:
            raise PackError("找不到许可证文件 %s（可用 --license-root 指定 macos_on_mipad6spro 目录）" % rel)
    buf = io.StringIO()
    buf.write("THIRD PARTY LICENSES / 第三方开源许可\n")
    buf.write("=" * 60 + "\n\n")
    buf.write("This OTA package contains components from the projects below.\n"
              "Their copyright notices and license terms are reproduced verbatim.\n\n")
    for title, rel, text in out:
        buf.write("-" * 60 + "\n%s\nSource file: %s\n" % (title, rel) + "-" * 60 + "\n\n")
        buf.write(text + "\n")
    buf.write("-" * 60 + "\nXNU kernel (kernel.macho) is derived from Apple XNU, licensed under the\n"
              "Apple Public Source License 2.0 (APSL-2.0). Corresponding modified source is\n"
              "available from the source URL / commit recorded in manifest.json (\"source\").\n")
    return buf.getvalue().encode("utf-8")


# ---------------------------------------------------------------- commands
def cmd_keygen(a):
    os.makedirs(a.out_dir, exist_ok=True)
    priv = os.path.join(a.out_dir, "ota_ed25519")
    pub = priv + ".pub"
    if (os.path.exists(priv) or os.path.exists(pub)) and not a.force:
        raise PackError("%s 已存在。覆盖会让所有已安装客户端无法验证新签名，确认要换密钥请加 --force" % priv)
    for p in (priv, pub):
        if os.path.exists(p):
            os.remove(p)
    r = run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "unixnu-ota-signing-key", "-f", priv])
    if r.returncode != 0:
        raise PackError("ssh-keygen 生成密钥失败: " + r.stderr.decode(errors="replace"))
    os.chmod(priv, 0o600)
    log("[OK] 私钥: %s (权限 %o)" % (priv, stat.S_IMODE(os.stat(priv).st_mode)))
    log("[OK] 公钥: %s" % pub)
    r = run([SSH_KEYGEN, "-lf", pub])
    log("     指纹: " + r.stdout.decode().strip())
    log("请离线备份私钥，不要提交到 Git 或上传到任何公开位置。")
    return 0


def build_download_urls(filename, version, channel, repo, base_url, mirrors):
    urls = []
    tag = "ota-v" + version
    if repo:
        gh = "https://github.com/%s/releases/download/%s/%s" % (repo, tag, filename)
        for m in mirrors:
            urls.append(m.rstrip("/") + "/" + gh)
        urls.append(gh)
    if base_url:
        b = base_url.rstrip("/")
        if not b.lower().startswith("https://") and not b.lower().startswith("http://127.0.0.1") and not b.lower().startswith("http://localhost"):
            raise PackError("--base-url 必须是 https:// 地址")
        urls.append(b + "/" + filename)
    # de-dup, keep order
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


_INT64_MAX = (1 << 63) - 1


def _is_forbidden_base_os_cp(cp):
    if cp < 0x20 or (0x7F <= cp <= 0x9F) or (0xD800 <= cp <= 0xDFFF):
        return True
    if cp in (0x061C, 0x200B, 0x200E, 0x200F, 0x2028, 0x2029, 0xFEFF):
        return True
    if (0x202A <= cp <= 0x202E) or (0x2066 <= cp <= 0x2069):
        return True
    return False


def _validate_base_os(raw):
    if raw is None or raw == "":
        return None
    if (not isinstance(raw, str) or raw != raw.strip()
            or len(raw) > 64 or any(_is_forbidden_base_os_cp(ord(ch)) for ch in raw)):
        raise PackError("--base-os / base_os 必须为 1..64 字符且不含控制字符、不可见格式符或首尾空白的字符串: %r" % (raw,))
    return raw


def cmd_pack(a):
    if not VERSION_RE.match(a.version) or a.version.lower() == "factory":
        raise PackError("版本号非法或使用了保留名 'factory': %r" % a.version)
    if type(a.version_epoch) is not int or a.version_epoch < 0 or a.version_epoch > _INT64_MAX:
        raise PackError("--version-epoch 必须为 0..%d 的整数: %r" % (_INT64_MAX, a.version_epoch))
    base_os = _validate_base_os(a.base_os)
    udir = find_unixnu_dir(a.stage)
    log("[i] UniXNU 目录: %s" % udir)
    esp_root = os.path.dirname(os.path.dirname(udir))

    files = {}  # archive path -> local path
    for rel in CORE_FILES + [TOML]:
        p = os.path.join(esp_root, rel)
        if os.path.islink(p) or not os.path.isfile(p):
            raise PackError("缺少必需文件或为符号链接: %s" % p)
        sz = os.path.getsize(p)
        if sz == 0:
            raise PackError("必需核心文件为空（0 字节，EFI 将拒绝启动）: %s" % rel)
        if rel.endswith("kernel.macho"):
            kerr = validate_kernel_macho(p)
            if kerr:
                raise PackError(kerr)
        if rel.endswith(".trustcache"):
            tcerr = validate_trustcache(p)
            if tcerr:
                raise PackError(tcerr)
        if rel.endswith(".adt") and sz > ADT_MAX_BYTES:
            raise PackError("kernel.macho.adt 超过 EFI 16 MiB 上限: %d B" % sz)
        if rel.endswith(".vroot"):
            verr = validate_vroot_file(p)
            if verr:
                raise PackError(verr)
        files[rel] = p
    # Verify ADT TrustCache and RootPolicies slots match required payloads
    _adt_slots, _adt_err = parse_adt_slots(files["EFI/UniXNU/Payloads/kernel.macho.adt"])
    if _adt_err:
        raise PackError(_adt_err)
    if not _adt_slots.get("TrustCache"):
        raise PackError("kernel.macho.adt 缺少 /chosen/memory-map/TrustCache 槽位（EFI 将拒绝启动）")
    if not _adt_slots.get("RootPolicies"):
        raise PackError("kernel.macho.adt 缺少 /chosen/memory-map/RootPolicies 槽位（EFI 将拒绝启动）")

    gpu_path = os.path.join(esp_root, GPUADDON)
    gpu_included = False
    if os.path.islink(gpu_path):
        raise PackError("kernel.macho.gpuaddon 不能为符号链接")
    gpu_markers = gpuaddon_proprietary_markers(gpu_path) if os.path.isfile(gpu_path) else []
    adt_rel = "EFI/UniXNU/Payloads/kernel.macho.adt"
    if a.mode == "private-full":
        if not os.path.isfile(gpu_path):
            raise PackError("private-full 模式需要 %s" % gpu_path)
        gerr = validate_gpuaddon_with_adt(files[adt_rel], gpu_path)
        if gerr:
            raise PackError(gerr)
        files[GPUADDON] = gpu_path
        gpu_included = True
        if gpu_markers:
            log("[!] private-full: kernel.macho.gpuaddon 含专有组件标记 %s —— 只能通过私有 HTTPS/鉴权通道分发，禁止上传公开 GitHub Releases！" % ", ".join(gpu_markers))
    else:
        if a.include_gpuaddon:
            if not os.path.isfile(gpu_path):
                raise PackError("--include-gpuaddon 但找不到 %s" % gpu_path)
            gerr = validate_gpuaddon_with_adt(files[adt_rel], gpu_path)
            if gerr:
                raise PackError(gerr)
            if gpu_markers and not a.allow_proprietary_public:
                raise PackError("public-oss 模式拒绝打包 kernel.macho.gpuaddon：检测到专有组件 %s。\n"
                                "    请改用 --mode private-full 走私有通道；若你确认该 gpuaddon 不含任何专有文件，可再加 --allow-proprietary-public。"
                                % ", ".join(gpu_markers))
            if gpu_markers:
                log("[!!] 警告：public-oss 包中包含带专有标记 %s 的 gpuaddon（你已显式允许）。公开分发有 DMCA 下架风险！" % ", ".join(gpu_markers))
            files[GPUADDON] = gpu_path
            gpu_included = True
        else:
            # A public stage may omit the proprietary addon. If supplied,
            # validate and budget it as the representative retained copy.
            if os.path.exists(gpu_path):
                gerr = validate_gpuaddon_with_adt(files[adt_rel], gpu_path)
                if gerr:
                    raise PackError(gerr)
            log("[i] public-oss: 不打包 kernel.macho.gpuaddon%s；客户端保留客户机上已有的 gpuaddon。"
                % ("（检测到专有组件 %s）" % ", ".join(gpu_markers) if gpu_markers else ""))

    with open(files[TOML], "rb") as f:
        toml_bytes = f.read()
    errs, tinfo = validate_unixnu_toml(toml_bytes)
    if errs:
        raise PackError("unixnu.toml 校验失败:\n  - " + "\n  - ".join(errs))
    stage_esp_root = os.path.dirname(os.path.dirname(udir))
    adt_path = files["EFI/UniXNU/Payloads/kernel.macho.adt"]
    kinfo, kerr = parse_kernel_layout(files["EFI/UniXNU/Payloads/kernel.macho"])
    if kerr:
        raise PackError(kerr)
    adt_slots, adt_serr = parse_adt_slots(adt_path)
    if adt_serr:
        raise PackError(adt_serr)
    initrd_hashes = {}
    for rd in tinfo["normal_initrds"]:
        rd_err = validate_initrd_with_adt(adt_path, rd, stage_esp_root)
        if rd_err:
            raise PackError(rd_err)
        rd_bytes = 0
        if rd:
            rd_full = os.path.join(stage_esp_root, rd)
            initrd_hashes[rd.lower()] = sha256_file(rd_full)
            rd_info, rd_ierr = inspect_ramdisk_file(rd_full, expect_packed=(adt_slots.get("RAMDisk_mode") == "PackedRAMDisk"))
            if rd_ierr:
                raise PackError(rd_ierr)
            rd_bytes = rd_info["input_size"] if adt_slots.get("RAMDisk_mode") == "PackedRAMDisk" else rd_info["expanded_size"]
        layout_err = validate_darwinboot_layout(
            kinfo["base"], kinfo["end"],
            os.path.getsize(adt_path),
            rd_bytes,
            os.path.getsize(files["EFI/UniXNU/Payloads/kernel.macho.trustcache"]),
            os.path.getsize(gpu_path) if os.path.isfile(gpu_path) else 0,
            os.path.getsize(files["EFI/UniXNU/Payloads/kernel.macho.vroot"]),
            adt_slots.get("window_size", _DARWIN_WINDOW_SIZE),
            bool(adt_slots.get("has_excluded")),
        )
        if layout_err:
            raise PackError(layout_err)
    log("[OK] unixnu.toml 校验通过: default=%s, args 字节数=%s" % (tinfo["default"], tinfo["args_bytes"]))

    if a.include_toml is False:
        pass

    lic = collect_licenses(a.license_root or DEFAULT_LICENSE_ROOTS)

    out = os.path.abspath(a.out)
    if os.path.exists(out) and os.listdir(out) and not a.force:
        raise PackError("输出目录 %s 非空，请换目录或加 --force" % out)
    os.makedirs(out, exist_ok=True)

    tar_name = "ota-%s.tar.gz" % a.version
    tar_path = os.path.join(out, tar_name)
    per_file = {}
    fixed_mtime = int(_dt.datetime.now().timestamp())
    # USTAR headers, block padding, two end blocks and the final 10 KiB record.
    sizes = [os.path.getsize(src) for src in files.values()] + [len(lic)]
    expanded = 1024 + sum(512 + ((n + 511) // 512) * 512 for n in sizes)
    if ((expanded + 10239) // 10240) * 10240 > TARBALL_MAX_BYTES:
        raise PackError("OTA 归档展开后超过 512 MiB 上限")
    with open(tar_path, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT, dereference=True) as tf:
                for rel in sorted(files):
                    base = os.path.basename(rel)
                    if base in FORBIDDEN_BASENAMES:
                        raise PackError("内部错误：禁止文件进入 OTA 包: %s" % rel)
                    ti = tf.gettarinfo(files[rel], arcname=rel)
                    ti.uid = ti.gid = 0
                    ti.uname = ti.gname = ""
                    ti.mode = 0o644
                    ti.mtime = fixed_mtime
                    with open(files[rel], "rb") as fh:
                        tf.addfile(ti, fh)
                    per_file[rel] = {"sha256": sha256_file(files[rel]), "size": os.path.getsize(files[rel])}
                info = tarfile.TarInfo(LICENSES)
                info.size = len(lic)
                info.mode = 0o644
                info.mtime = fixed_mtime
                tf.addfile(info, io.BytesIO(lic))
                per_file[LICENSES] = {"sha256": hashlib.sha256(lic).hexdigest(), "size": len(lic)}

    tar_sz = os.path.getsize(tar_path)
    if tar_sz > TARBALL_MAX_BYTES:
        raise PackError("生成的 OTA 归档大小 %d 字节超过统一上限 %d 字节（512 MiB）" % (tar_sz, TARBALL_MAX_BYTES))

    # safety: re-open and ensure no forbidden member slipped in
    with tarfile.open(tar_path, "r:gz") as tf:
        for m in tf.getmembers():
            if os.path.basename(m.name) in FORBIDDEN_BASENAMES or m.name.startswith("/") or ".." in m.name.split("/"):
                raise PackError("OTA 包中出现禁止文件: %s" % m.name)

    mirrors = [m.strip() for m in (a.mirrors or "").split(",") if m.strip()]
    urls = build_download_urls(tar_name, a.version, a.channel, a.repo, a.base_url, mirrors)
    if not urls:
        log("[!] 未指定 --repo 或 --base-url：manifest 的 download_urls 为空，客户端需在 config.json 中配置。")

    now = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)
    manifest = {
        "schema": SCHEMA,
        "product": "unixnu-sheng-macos-ota",
        "device": "sheng",
        "version": a.version,
        "channel": a.channel,
        "published_at": now.isoformat().replace("+00:00", "Z"),
        "notes": a.notes or "",
        "mode": a.mode,
        "source": {
            "url": a.source_url or "",
            "commit": a.source_commit or "",
            "unixnu_url": a.unixnu_source_url or "",
            "license": "APSL-2.0 (XNU) / BSD-2-Clause-Patent (UniXNU, UniXNU-sheng) / BSD-2-Clause (ShengUfs)",
        },
        "required_vroot_sha256": per_file["EFI/UniXNU/Payloads/kernel.macho.vroot"]["sha256"],
        "tarball": {"filename": tar_name, "size": os.path.getsize(tar_path), "sha256": sha256_file(tar_path)},
        "files": per_file,
        "initrd_sha256": initrd_hashes,
        "gpuaddon": {
            "included": gpu_included,
            "proprietary_markers_detected": gpu_markers,
            "note": ("included" if gpu_included else
                     "excluded: public-oss package; client keeps the gpuaddon already installed on the device"),
        },
        "never_touched": ["EFI/UniXNU/Payloads/scratch-data.img", "sharky-boot.cfg", "EFI/SharkyWoA/"],
        "download_urls": urls,
        "repo": a.repo or "",
        "tag": "ota-v" + a.version,
    }
    if a.version_epoch > 0:
        manifest["version_epoch"] = a.version_epoch
    if base_os:
        manifest["base_os"] = base_os
    mbytes = (json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    with open(os.path.join(out, "manifest.json"), "wb") as f:
        f.write(mbytes)
    sig = ssh_sign(a.privkey, mbytes)
    with open(os.path.join(out, "manifest.json.sig"), "wb") as f:
        f.write(sig)
    pub = pubkey_of_private(a.privkey)
    if not ssh_verify(pub, mbytes, sig):
        raise PackError("签名自检失败")
    with open(os.path.join(out, "ota_ed25519.pub"), "w") as f:
        f.write(pub + "\n")

    sums = []
    for n in sorted(os.listdir(out)):
        if n == "SHA256SUMS.txt" or not os.path.isfile(os.path.join(out, n)):
            continue
        sums.append("%s  %s\n" % (sha256_file(os.path.join(out, n)), n))
    with open(os.path.join(out, "SHA256SUMS.txt"), "w") as f:
        f.writelines(sums)

    log("[OK] 已生成发布目录: %s" % out)
    for n in sorted(os.listdir(out)):
        log("     %-28s %12d B" % (n, os.path.getsize(os.path.join(out, n))))
    ep_s = (" epoch=%d" % a.version_epoch) if a.version_epoch > 0 else ""
    os_s = (" base_os=%r" % base_os) if base_os else ""
    log("[OK] 模式=%s 版本=%s%s%s 文件数=%d gpuaddon=%s 签名=Ed25519(SSHSIG, ns=%s) 自检通过"
        % (a.mode, a.version, ep_s, os_s, len(per_file), "included" if gpu_included else "excluded", NAMESPACE))
    return 0


def cmd_publish(a):
    d = os.path.abspath(a.dir)
    with open(os.path.join(d, "manifest.json"), "r", encoding="utf-8") as f:
        m = json.load(f)
    names = ["manifest.json", "manifest.json.sig", m["tarball"]["filename"], "SHA256SUMS.txt"]
    for n in names:
        if not os.path.isfile(os.path.join(d, n)):
            raise PackError("发布目录缺少 %s" % n)
    tag = m.get("tag") or ("ota-v" + m["version"])
    repo = a.repo or m.get("repo")
    assets = " ".join(shlex.quote(os.path.join(d, n)) for n in names)
    print("# ===== 发布 %s (%s, mode=%s) =====" % (m["version"], tag, m["mode"]))
    if m["mode"] == "public-oss":
        if not repo:
            print("# 未指定仓库，请加 --repo <owner>/<repo>")
        notes_s = str(m.get("notes") or ("UniXNU macOS OTA " + m["version"]))
        print("gh release create %s %s --repo %s --title %s --notes %s"
              % (shlex.quote(tag), assets, shlex.quote(repo or "<owner>/<repo>"),
                 shlex.quote("UniXNU macOS OTA " + m["version"]), shlex.quote(notes_s)))
        if m["gpuaddon"]["included"] and m["gpuaddon"]["proprietary_markers_detected"]:
            print("# [!!] 警告：此 public-oss 包包含带专有标记的 gpuaddon，请勿上传公开 Releases！")
    else:
        print("# private-full 包含专有组件（CoreFP 等），不要上传到公开 GitHub Releases。")
        print("# 方案 A：私有 GitHub 仓库的 Releases（仓库必须是 Private）")
        notes_s = str(m.get("notes") or "")
        print("gh release create %s %s --repo %s --title %s --notes %s"
              % (shlex.quote(tag), assets, shlex.quote(repo or "<owner>/<private-repo>"),
                 shlex.quote("UniXNU macOS OTA " + m["version"] + " (private)"), shlex.quote(notes_s)))
        dest = a.dest or "<user>@<host>:<web-root>/ota/"
        print("# 方案 B：自建 HTTPS 服务器（建议加 Token 鉴权或使用不可猜测路径）")
        print("rsync -av --checksum %s %s" % (assets, shlex.quote(dest)))
        print("# 或： scp %s %s" % (assets, shlex.quote(dest)))
    return 0


def cmd_verify(a):
    d = os.path.abspath(a.dir)
    with open(os.path.join(d, "manifest.json"), "rb") as f:
        mbytes = f.read()
    with open(os.path.join(d, "manifest.json.sig"), "rb") as f:
        sig = f.read()
    pubpath = a.pubkey or os.path.join(d, "ota_ed25519.pub")
    with open(pubpath) as f:
        pub = f.read()
    ok = ssh_verify(pub, mbytes, sig)
    log("[%s] manifest.json Ed25519 签名" % ("OK" if ok else "FAIL"))
    m = json.loads(mbytes)
    if "version_epoch" in m and (type(m["version_epoch"]) is not int or m["version_epoch"] < 0 or m["version_epoch"] > _INT64_MAX):
        raise PackError("manifest.version_epoch 必须为 0..%d 的整数: %r" % (_INT64_MAX, m["version_epoch"]))
    if "base_os" in m:
        raw_os = m["base_os"]
        if not isinstance(raw_os, str) or not raw_os:
            raise PackError("manifest.base_os 必须为非空字符串: %r" % (raw_os,))
        _validate_base_os(raw_os)
    tp = os.path.join(d, m["tarball"]["filename"])
    tok = sha256_file(tp) == m["tarball"]["sha256"]
    log("[%s] %s SHA-256" % ("OK" if tok else "FAIL", m["tarball"]["filename"]))
    return 0 if ok and tok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="UniXNU sheng macOS OTA publisher")
    sub = ap.add_subparsers(dest="cmd", required=True)

    k = sub.add_parser("keygen", help="生成 Ed25519 签名密钥对")
    k.add_argument("--out-dir", required=True)
    k.add_argument("--force", action="store_true")
    k.set_defaults(func=cmd_keygen)

    p = sub.add_parser("pack", help="打包并签名一个 OTA 版本")
    p.add_argument("--stage", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--version-epoch", type=int, default=0, help="版本世代号（>=0，切换独立项目版本号时递增；旧版默认 0）")
    p.add_argument("--base-os", default="", help="底层 macOS 版本展示信息，如 'macOS 27.3 (26C5035r)'")
    p.add_argument("--out", required=True)
    p.add_argument("--privkey", required=True)
    p.add_argument("--mode", choices=["public-oss", "private-full"], default="public-oss")
    p.add_argument("--include-gpuaddon", action="store_true", help="public-oss 模式下也打包 gpuaddon（检测到专有组件时仍会拒绝）")
    p.add_argument("--allow-proprietary-public", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--repo", help="GitHub 仓库 owner/repo")
    p.add_argument("--base-url", help="自建 HTTPS 目录 URL")
    p.add_argument("--mirrors", help="GitHub 镜像前缀，逗号分隔，例如 https://gh-proxy.com/,https://ghfast.top/")
    p.add_argument("--source-url", default="https://github.com/zus12873/UniXNU-sheng")
    p.add_argument("--source-commit")
    p.add_argument("--unixnu-source-url", default="https://github.com/zus12873/UniXNU")
    p.add_argument("--notes", default="")
    p.add_argument("--channel", default="stable")
    p.add_argument("--license-root", action="append")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_pack, include_toml=True)

    c = sub.add_parser("publish-cmd", help="打印发布命令")
    c.add_argument("--dir", required=True)
    c.add_argument("--repo")
    c.add_argument("--dest", help="私有 HTTPS 目标，如 user@host:/var/www/ota/")
    c.set_defaults(func=cmd_publish)

    v = sub.add_parser("verify", help="校验发布目录")
    v.add_argument("--dir", required=True)
    v.add_argument("--pubkey")
    v.set_defaults(func=cmd_verify)

    a = ap.parse_args(argv)
    try:
        return a.func(a)
    except PackError as e:
        print("[ERROR] %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
