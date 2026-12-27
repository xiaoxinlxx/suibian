#!/usr/bin/env python3
"""beidou_mem_agent.py - 北斗客户端（BeiDou.exe）单文件只读局域网内存真值 HTTP 代理

特性
----
1. **纯 Python 标准库零第三方依赖**：单文件拷贝到游戏机即可直接运行：
       python beidou_mem_agent.py
   （若 `BeiDou.exe` 为管理员权限启动，请用「以管理员身份运行」的终端启动本脚本。）
2. **严格只读**：仅调用 `OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION)`、
   `ReadProcessMemory`、`CloseHandle`、`CreateToolhelp32Snapshot`、`GetExitCodeProcess`。
   无任何写入内存、注入、调试附加或远程线程 API。
3. **自动重附着**：每次请求前用 `GetExitCodeProcess == STILL_ACTIVE (259)` 校验句柄，
   游戏重启或晚于本代理启动时自动关闭失效句柄并重新附着。
4. **线程安全 HTTP API**（默认 `0.0.0.0:24950`）：
   - `GET /health`                  健康检查、附着状态、PID、基址、局域网 IP
   - `GET /state`                   角色实时真值（支持 `?mobs=1&mob_limit=64`）
   - `GET /mobs`                    当前地图怪物列表（支持 `?limit=64`）

安全边界
--------
本脚本仅用于单机测试/调优阶段的真值对账，严禁被 `src/` / `web/` 生产包 import。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import socket
import struct
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlparse

# --------------------------------------------------------------------------
# 1. 北斗（BeiDou.exe）静态 RVA 与字段偏移（来源：参考/beidou_memory_offsets.md）
# --------------------------------------------------------------------------
MODULE_NAME = "BeiDou.exe"
DEFAULT_MODULE_BASE = 0x00400000

RVA_USER_LOCAL = 0x7EBF98            # TSingleton<CUserLocal>*
RVA_WVS_CONTEXT = 0x7E7918           # TSingleton<CWvsContext>*
RVA_MOB_POOL = 0x7EBFA4              # TSingleton<CMobPool>*

UL_MOVE_ACTION = 0x0570
UL_POS_X = 0x116C                    # 脚底世界 x（int32）
UL_POS_Y = 0x1170                    # 脚底世界 y（int32）

CTX_MAX_HP = 0x211C                  # ztl_i32_rotl5
CTX_MAX_MP = 0x2128                  # ztl_i32_rotl5
CTX_CHAR_DATA = 0x20B8               # CharacterData*

CD_NAME = 0x004                      # char[13] GBK
CD_LEVEL = 0x033                     # ztl_u8_xor
CD_JOB = 0x039                       # ztl_i16_xor
CD_HP = 0x061                        # ztl_i16_xor
CD_MAX_HP_BASE = 0x069               # ztl_i16_xor
CD_MP = 0x071                        # ztl_i16_xor
CD_MAX_MP_BASE = 0x079               # ztl_i16_xor
CD_EXP = 0x091                       # ztl_i32_rotl5
CD_MAP_ID = 0x0D1                    # ztl_i32_rotl5

POOL_COUNT = 0x24
POOL_HEAD_DATA = 0x28                # 减 0x10 才是节点头
POOL_HEAD_ADJUST = -0x10
NODE_NEXT = 0x04
NODE_MOB = 0x14

MOB_UID = 0x17C                      # ztl_i32_rotl5
MOB_TEMPLATE = 0x188
MOB_X = 0x510
MOB_Y = 0x514
MOB_HP_PCT = 0x520

TMPL_ID = 0x0C                       # ztl_i32_rotl5
TMPL_LEVEL = 0x70                    # ztl_i32_rotl5
TMPL_MAX_HP = 0x7C                   # ztl_i32_rotl5

POS_MIN = -100_000
POS_MAX = 100_000
MAX_MOBS = 512

# --------------------------------------------------------------------------
# 2. Win32 只读常量与结构
# --------------------------------------------------------------------------
PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010
STILL_ACTIVE = 259
MAX_PATH = 260

ERROR_ACCESS_DENIED = 5
ERROR_PARTIAL_COPY = 299


class MemError(RuntimeError):
    pass


class ProcessNotFound(MemError):
    pass


class AccessDenied(MemError):
    pass


class ReadFailed(MemError):
    pass


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * MAX_PATH),
    ]


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD),
        ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wintypes.DWORD),
        ("hModule", wintypes.HMODULE),
        ("szModule", wintypes.WCHAR * 256),
        ("szExePath", wintypes.WCHAR * MAX_PATH),
    ]


_K32 = None


def _k32():
    global _K32
    if _K32 is not None:
        return _K32
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    lib.OpenProcess.restype = wintypes.HANDLE
    lib.CloseHandle.argtypes = [wintypes.HANDLE]
    lib.CloseHandle.restype = wintypes.BOOL
    lib.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    lib.GetExitCodeProcess.restype = wintypes.BOOL
    lib.ReadProcessMemory.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
    ]
    lib.ReadProcessMemory.restype = wintypes.BOOL
    lib.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    lib.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    lib.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    lib.Process32FirstW.restype = wintypes.BOOL
    lib.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    lib.Process32NextW.restype = wintypes.BOOL
    lib.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    lib.Module32FirstW.restype = wintypes.BOOL
    lib.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    lib.Module32NextW.restype = wintypes.BOOL
    _K32 = lib
    return lib


def _err_text(code: Optional[int] = None) -> str:
    code = ctypes.get_last_error() if code is None else code
    try:
        return f"{code} {ctypes.FormatError(code)}".strip()
    except Exception:
        return str(code)


def _snapshot_handle(flags: int, pid: int = 0):
    k32 = _k32()
    handle = k32.CreateToolhelp32Snapshot(flags, pid)
    if handle in (None, ctypes.c_void_p(-1).value, 0xFFFFFFFFFFFFFFFF):
        raise MemError(f"CreateToolhelp32Snapshot 失败（err={_err_text()}）")
    return handle


def probe_access(pid: int) -> Dict[str, bool]:
    k32 = _k32()
    out: Dict[str, bool] = {}
    for label, access in (
        ("QUERY_LIMITED", PROCESS_QUERY_LIMITED_INFORMATION),
        ("QUERY_INFORMATION", PROCESS_QUERY_INFORMATION),
        ("VM_READ", PROCESS_VM_READ),
        ("VM_READ|QUERY_INFORMATION", PROCESS_VM_READ | PROCESS_QUERY_INFORMATION),
    ):
        h = k32.OpenProcess(access, False, int(pid))
        out[label] = bool(h)
        if h:
            k32.CloseHandle(h)
    return out


def list_processes() -> List[Tuple[int, str]]:
    k32 = _k32()
    h = _snapshot_handle(TH32CS_SNAPPROCESS)
    out: List[Tuple[int, str]] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(h, ctypes.byref(entry))
        while ok:
            out.append((int(entry.th32ProcessID), str(entry.szExeFile)))
            ok = k32.Process32NextW(h, ctypes.byref(entry))
    finally:
        k32.CloseHandle(h)
    return out


def find_process_id(name: str = MODULE_NAME) -> Optional[int]:
    want = name.strip().lower()
    if not want.endswith(".exe"):
        want += ".exe"
    hits = [pid for pid, exe in list_processes() if exe.lower() == want]
    return max(hits) if hits else None


def module_base(pid: int, module: str = MODULE_NAME) -> Optional[int]:
    k32 = _k32()
    want = module.strip().lower()
    try:
        h = _snapshot_handle(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
    except MemError:
        return None
    try:
        entry = MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(MODULEENTRY32W)
        ok = k32.Module32FirstW(h, ctypes.byref(entry))
        while ok:
            if str(entry.szModule).lower() == want:
                return int(entry.modBaseAddr or 0)
            ok = k32.Module32NextW(h, ctypes.byref(entry))
    finally:
        k32.CloseHandle(h)
    return None


def get_lan_ips() -> List[str]:
    ips: List[str] = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
        finally:
            sock.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


# --------------------------------------------------------------------------
# 3. Nexon ZtlSecureTear 解码（0xBAADF00D 校验）
# --------------------------------------------------------------------------
def _rotl32(v: int, n: int) -> int:
    v &= 0xFFFFFFFF
    n &= 31
    return ((v << n) | (v >> (32 - n))) & 0xFFFFFFFF if n else v


def _rotr32(v: int, n: int) -> int:
    v &= 0xFFFFFFFF
    n &= 31
    return ((v >> n) | (v << (32 - n))) & 0xFFFFFFFF if n else v


def decode_ztl_i32_rotl5(raw12: bytes, signed: bool = True) -> Optional[int]:
    """12 bytes: <key:u32, enc:u32, checksum:u32>"""
    if raw12 is None or len(raw12) < 12:
        return None
    key, enc, csum = struct.unpack_from("<III", raw12, 0)
    expected = (_rotr32(key ^ 0xBAADF00D, 5) + enc) & 0xFFFFFFFF
    if expected != csum:
        return None
    val = (_rotl32(enc, 5) ^ key) & 0xFFFFFFFF
    return int(val - 0x100000000) if (signed and val >= 0x80000000) else int(val)


def decode_ztl_i16_xor(raw8: bytes, signed: bool = True) -> Optional[int]:
    """8 bytes: <b0:u8, b1:u8, c0:u8, c1:u8, checksum:u32>"""
    if raw8 is None or len(raw8) < 8:
        return None
    b0, b1, c0, c1 = raw8[0], raw8[1], raw8[2], raw8[3]
    csum = struct.unpack_from("<I", raw8, 4)[0]
    cs = (_rotr32(b0 ^ 0xBAADF00D, 5) + c0) & 0xFFFFFFFF
    cs = (_rotr32(b1 ^ cs, 5) + c1) & 0xFFFFFFFF
    if cs != csum:
        return None
    raw16 = (b0 ^ c0) | ((b1 ^ c1) << 8)
    return int(raw16 - 0x10000) if (signed and raw16 >= 0x8000) else int(raw16)


def decode_ztl_u8_xor(raw6: bytes) -> Optional[int]:
    """6 bytes: <b0:u8, c0:u8, checksum:u32>"""
    if raw6 is None or len(raw6) < 6:
        return None
    b0, c0 = raw6[0], raw6[1]
    csum = struct.unpack_from("<I", raw6, 2)[0]
    cs = (_rotr32(b0 ^ 0xBAADF00D, 5) + c0) & 0xFFFFFFFF
    if cs != csum:
        return None
    return int((b0 ^ c0) & 0xFF)


def encode_ztl_i32_rotl5(value: int, key: int = 0x1234ABCD) -> bytes:
    """解码的逆运算（仅供离线测试构造样本）。"""
    val = value & 0xFFFFFFFF
    enc = _rotr32(val ^ (key & 0xFFFFFFFF), 5)
    csum = (_rotr32((key & 0xFFFFFFFF) ^ 0xBAADF00D, 5) + enc) & 0xFFFFFFFF
    return struct.pack("<III", key & 0xFFFFFFFF, enc, csum)


def encode_ztl_i16_xor(value: int, key: int = 0x5A) -> bytes:
    """解码的逆运算（仅供离线测试构造样本）。"""
    raw16 = value & 0xFFFF
    b0 = (raw16 & 0xFF) ^ (key & 0xFF)
    b1 = ((raw16 >> 8) & 0xFF) ^ ((key >> 8) & 0xFF)
    c0 = key & 0xFF
    c1 = (key >> 8) & 0xFF
    cs = (_rotr32(b0 ^ 0xBAADF00D, 5) + c0) & 0xFFFFFFFF
    cs = (_rotr32(b1 ^ cs, 5) + c1) & 0xFFFFFFFF
    return bytes([b0, b1, c0, c1]) + struct.pack("<I", cs)


def encode_ztl_u8_xor(value: int, key: int = 0x37) -> bytes:
    """解码的逆运算（仅供离线测试构造样本）。"""
    b0 = (value & 0xFF) ^ (key & 0xFF)
    c0 = key & 0xFF
    cs = (_rotr32(b0 ^ 0xBAADF00D, 5) + c0) & 0xFFFFFFFF
    return bytes([b0, c0]) + struct.pack("<I", cs)


# --------------------------------------------------------------------------
# 4. 数据结构
# --------------------------------------------------------------------------
@dataclass
class PlayerTruth:
    x: Optional[int] = None
    y: Optional[int] = None
    move_action: Optional[int] = None
    facing: str = ""
    climbing: bool = False
    map_id: Optional[int] = None
    level: Optional[int] = None
    job: Optional[int] = None
    hp: Optional[int] = None
    mp: Optional[int] = None
    max_hp: Optional[int] = None
    max_mp: Optional[int] = None
    exp: Optional[int] = None
    name: str = ""
    ok: bool = False
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "mem_x": self.x,
            "mem_y": self.y,
            "mem_move_action": self.move_action,
            "mem_facing": self.facing,
            "mem_climbing": self.climbing,
            "mem_map_id": self.map_id,
            "mem_level": self.level,
            "mem_job": self.job,
            "mem_hp": self.hp,
            "mem_mp": self.mp,
            "mem_max_hp": self.max_hp,
            "mem_max_mp": self.max_mp,
            "mem_exp": self.exp,
            "mem_name": self.name,
            "mem_ok": self.ok,
            "mem_error": "; ".join(self.errors),
        }


@dataclass
class MobTruth:
    uid: Optional[int]
    template_id: Optional[int]
    x: Optional[int]
    y: Optional[int]
    hp_pct: Optional[int]
    level: Optional[int] = None
    max_hp: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "uid": self.uid,
            "template_id": self.template_id,
            "x": self.x,
            "y": self.y,
            "hp_pct": self.hp_pct,
            "level": self.level,
            "max_hp": self.max_hp,
        }


# --------------------------------------------------------------------------
# 5. 线程安全只读内存代理（支持重启自动重附着）
# --------------------------------------------------------------------------
class BeiDouMemAgent:
    """线程安全只读内存读取器（所有请求共用锁，自动回收失效句柄并重附着）。"""

    def __init__(
        self,
        process_name: str = MODULE_NAME,
        pid: Optional[int] = None,
        base: Optional[int] = None,
    ):
        self.process_name = process_name
        self._fixed_pid = int(pid) if pid else None
        self._fixed_base = int(base) if base else None
        self.pid: Optional[int] = self._fixed_pid
        self.module_base: Optional[int] = self._fixed_base
        self.handle = None
        self.last_error = ""
        self.read_count = 0
        self.read_errors = 0
        self._lock = threading.RLock()

    def _is_handle_alive(self) -> bool:
        if not self.handle:
            return False
        try:
            exit_code = wintypes.DWORD(0)
            ok = _k32().GetExitCodeProcess(self.handle, ctypes.byref(exit_code))
            return bool(ok) and int(exit_code.value) == STILL_ACTIVE
        except Exception:
            return False

    def _close_unlocked(self) -> None:
        if self.handle:
            try:
                _k32().CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None
        self.pid = self._fixed_pid
        self.module_base = self._fixed_base

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def ensure_attached(self) -> bool:
        with self._lock:
            if not sys.platform.startswith("win"):
                self.last_error = f"仅支持 Windows（当前平台：{sys.platform}）"
                return False
            if self.handle and self._is_handle_alive():
                return True
            if self.handle:
                self._close_unlocked()
            pid = self._fixed_pid if self._fixed_pid is not None else find_process_id(self.process_name)
            if pid is None:
                self.last_error = (
                    f"未找到进程 {self.process_name}（请先启动北斗客户端）"
                )
                return False
            k32 = _k32()
            handle = k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, int(pid))
            if not handle:
                code = ctypes.get_last_error()
                diag = {}
                try:
                    diag = probe_access(pid)
                except Exception:
                    pass
                if not diag.get("QUERY_LIMITED", True):
                    self.last_error = f"PID={pid} 已退出或不存在（err={_err_text(code)}）"
                elif code == ERROR_ACCESS_DENIED:
                    self.last_error = (
                        f"OpenProcess 被拒（PID={pid}, err={_err_text(code)}）："
                        f"请右键『以管理员身份运行』终端后重新启动本脚本"
                    )
                else:
                    self.last_error = f"OpenProcess 失败（PID={pid}, err={_err_text(code)}, diag={diag}）"
                return False
            self.pid = int(pid)
            self.handle = handle
            if self._fixed_base is not None:
                self.module_base = int(self._fixed_base)
            else:
                self.module_base = module_base(self.pid, self.process_name) or DEFAULT_MODULE_BASE
            self.last_error = ""
            return True

    def health(self) -> Dict[str, Any]:
        with self._lock:
            attached = self.ensure_attached()
            return {
                "ok": True,
                "attached": attached,
                "pid": self.pid if attached else None,
                "base": f"0x{self.module_base:X}" if (attached and self.module_base is not None) else None,
                "process": self.process_name,
                "error": self.last_error,
                "lan_ips": get_lan_ips(),
                "ts": round(time.time(), 3),
            }

    # ---------- 低层只读 ----------
    def read_bytes(self, addr: int, size: int) -> bytes:
        if not self.handle:
            raise ReadFailed("尚未附着目标进程")
        if not (0 < addr < 0x1_0000_0000):
            raise ReadFailed(f"地址越界：0x{addr:X}")
        buf = ctypes.create_string_buffer(size)
        nread = ctypes.c_size_t(0)
        ok = _k32().ReadProcessMemory(
            self.handle, ctypes.c_void_p(addr), buf,
            ctypes.c_size_t(size), ctypes.byref(nread),
        )
        self.read_count += 1
        if not ok:
            self.read_errors += 1
            raise ReadFailed(f"ReadProcessMemory 失败 @0x{addr:X} err={_err_text()}")
        if nread.value < size:
            self.read_errors += 1
            raise ReadFailed(f"部分读取 {nread.value}/{size} @0x{addr:X} (err={ERROR_PARTIAL_COPY})")
        return buf.raw[:size]

    def read_u32(self, addr: int) -> int:
        return struct.unpack("<I", self.read_bytes(addr, 4))[0]

    def read_i32(self, addr: int) -> int:
        return struct.unpack("<i", self.read_bytes(addr, 4))[0]

    def _safe(self, fn, errors: List[str], label: str):
        try:
            return fn()
        except MemError as exc:
            errors.append(f"{label}: {exc}")
            return None

    def _read_player_unlocked(self) -> PlayerTruth:
        p = PlayerTruth()
        if not self.ensure_attached():
            p.errors.append(self.last_error or "未附着进程")
            return p
        base = self.module_base
        ul = self._safe(lambda: self.read_u32(base + RVA_USER_LOCAL), p.errors, "CUserLocal")
        if not ul:
            if not p.errors:
                p.errors.append(f"CUserLocal NULL（[{self.process_name}+0x{RVA_USER_LOCAL:X}] = 0）")
            return p
        p.x = self._safe(lambda: self.read_i32(ul + UL_POS_X), p.errors, "pos_x")
        p.y = self._safe(lambda: self.read_i32(ul + UL_POS_Y), p.errors, "pos_y")
        p.move_action = self._safe(lambda: self.read_i32(ul + UL_MOVE_ACTION), p.errors, "move_action")
        if p.x is not None and p.y is not None:
            if not (POS_MIN <= p.x <= POS_MAX and POS_MIN <= p.y <= POS_MAX):
                p.errors.append(f"坐标越界（x={p.x}, y={p.y}）")
                p.x = p.y = None
        if p.move_action is not None:
            p.facing = "left" if (p.move_action & 1) else "right"
            p.climbing = p.move_action >= 16
        p.ok = p.x is not None and p.y is not None

        ctx = self._safe(lambda: self.read_u32(base + RVA_WVS_CONTEXT), p.errors, "CWvsContext")
        if ctx:
            cd = self._safe(lambda: self.read_u32(ctx + CTX_CHAR_DATA), p.errors, "CharacterData")
            if cd:
                raw = self._safe(lambda: self.read_bytes(cd + CD_NAME, 13), p.errors, "name")
                if raw:
                    p.name = raw.split(b"\x00", 1)[0].decode("gbk", errors="replace")
                raw = self._safe(lambda: self.read_bytes(cd + CD_LEVEL, 6), p.errors, "level")
                if raw:
                    p.level = decode_ztl_u8_xor(raw)
                raw = self._safe(lambda: self.read_bytes(cd + CD_JOB, 8), p.errors, "job")
                if raw:
                    p.job = decode_ztl_i16_xor(raw)
                raw = self._safe(lambda: self.read_bytes(cd + CD_HP, 8), p.errors, "hp")
                if raw:
                    p.hp = decode_ztl_i16_xor(raw)
                raw = self._safe(lambda: self.read_bytes(cd + CD_MP, 8), p.errors, "mp")
                if raw:
                    p.mp = decode_ztl_i16_xor(raw)
                raw = self._safe(lambda: self.read_bytes(cd + CD_EXP, 12), p.errors, "exp")
                if raw:
                    p.exp = decode_ztl_i32_rotl5(raw)
                raw = self._safe(lambda: self.read_bytes(cd + CD_MAP_ID, 12), p.errors, "map_id")
                if raw:
                    p.map_id = decode_ztl_i32_rotl5(raw)
            raw = self._safe(lambda: self.read_bytes(ctx + CTX_MAX_HP, 12), p.errors, "max_hp")
            if raw:
                p.max_hp = decode_ztl_i32_rotl5(raw)
            raw = self._safe(lambda: self.read_bytes(ctx + CTX_MAX_MP, 12), p.errors, "max_mp")
            if raw:
                p.max_mp = decode_ztl_i32_rotl5(raw)
            if p.max_hp is None and cd:
                raw = self._safe(lambda: self.read_bytes(cd + CD_MAX_HP_BASE, 8), p.errors, "max_hp_base")
                if raw:
                    p.max_hp = decode_ztl_i16_xor(raw)
            if p.max_mp is None and cd:
                raw = self._safe(lambda: self.read_bytes(cd + CD_MAX_MP_BASE, 8), p.errors, "max_mp_base")
                if raw:
                    p.max_mp = decode_ztl_i16_xor(raw)
        return p

    def _read_mobs_unlocked(self, limit: int = 64) -> List[MobTruth]:
        out: List[MobTruth] = []
        if not self.ensure_attached():
            return out
        try:
            pool = self.read_u32(self.module_base + RVA_MOB_POOL)
            if not pool:
                return out
            count = max(0, min(MAX_MOBS, self.read_i32(pool + POOL_COUNT)))
            if count == 0:
                return out
            head_data = self.read_u32(pool + POOL_HEAD_DATA)
            if not head_data:
                return out
            hdr = (head_data + POOL_HEAD_ADJUST) & 0xFFFFFFFF
        except MemError:
            return out
        visited = set()
        cap = max(0, min(int(limit), MAX_MOBS))
        for _ in range(cap):
            if not hdr or hdr in visited:
                break
            visited.add(hdr)
            try:
                mob = self.read_u32(hdr + NODE_MOB)
                nxt = self.read_u32(hdr + NODE_NEXT)
            except MemError:
                break
            if mob:
                m = MobTruth(uid=None, template_id=None, x=None, y=None, hp_pct=None)
                try:
                    m.x = self.read_i32(mob + MOB_X)
                    m.y = self.read_i32(mob + MOB_Y)
                    m.hp_pct = self.read_i32(mob + MOB_HP_PCT)
                except MemError:
                    m.x = m.y = m.hp_pct = None
                try:
                    m.uid = decode_ztl_i32_rotl5(self.read_bytes(mob + MOB_UID, 12))
                except MemError:
                    pass
                try:
                    tptr = self.read_u32(mob + MOB_TEMPLATE)
                    if tptr:
                        m.template_id = decode_ztl_i32_rotl5(self.read_bytes(tptr + TMPL_ID, 12))
                        m.level = decode_ztl_i32_rotl5(self.read_bytes(tptr + TMPL_LEVEL, 12))
                        m.max_hp = decode_ztl_i32_rotl5(self.read_bytes(tptr + TMPL_MAX_HP, 12))
                except MemError:
                    pass
                if m.x is not None:
                    out.append(m)
            hdr = nxt
        return out

    def read_mobs(self, limit: int = 64) -> List[Dict[str, Any]]:
        with self._lock:
            return [m.as_dict() for m in self._read_mobs_unlocked(limit=limit)]

    def read_state(self, include_mobs: bool = False, mob_limit: int = 64) -> Dict[str, Any]:
        with self._lock:
            t0 = time.perf_counter()
            ts = time.time()
            p = self._read_player_unlocked()
            row = p.as_dict()
            row["ts"] = round(ts, 3)
            row["mem_read_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            row["mem_pid"] = self.pid
            row["mem_base"] = self.module_base
            if include_mobs:
                row["mobs"] = [m.as_dict() for m in self._read_mobs_unlocked(limit=mob_limit)]
            return row


# --------------------------------------------------------------------------
# 6. HTTP 服务
# --------------------------------------------------------------------------
def _parse_int(qs: Dict[str, List[str]], key: str, default: int, lo: int, hi: int) -> int:
    raw = (qs.get(key) or [None])[0]
    if raw is None:
        return default
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        return default


def make_server(
    host: str,
    port: int,
    agent: Any,
    verbose: bool = False,
) -> ThreadingHTTPServer:
    class _Handler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/health":
                self._send_json(200, agent.health())
                return
            if parsed.path == "/state":
                inc_mobs = ((qs.get("mobs") or ["0"])[0]).strip().lower() in ("1", "true", "yes")
                mob_limit = _parse_int(qs, "mob_limit", 64, 0, MAX_MOBS)
                self._send_json(200, agent.read_state(include_mobs=inc_mobs, mob_limit=mob_limit))
                return
            if parsed.path == "/mobs":
                limit = _parse_int(qs, "limit", 64, 0, MAX_MOBS)
                attached = bool(agent.health().get("attached"))
                mobs = agent.read_mobs(limit=limit) if attached else []
                self._send_json(200, {
                    "ok": attached,
                    "count": len(mobs),
                    "mobs": mobs,
                    "ts": round(time.time(), 3),
                })
                return
            self._send_json(404, {"ok": False, "error": "not_found"})

        def log_message(self, fmt: str, *args: Any) -> None:
            if verbose:
                super().log_message(fmt, *args)

    class _ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return _ReusableServer((host, int(port)), _Handler)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="北斗客户端（BeiDou.exe）单文件只读内存真值 HTTP 代理")
    ap.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    ap.add_argument("--port", type=int, default=24950, help="监听端口（默认 24950）")
    ap.add_argument("--process", default=MODULE_NAME, help="目标进程名（默认 BeiDou.exe）")
    ap.add_argument("--pid", type=int, default=None, help="可选：固定目标 PID")
    ap.add_argument("--verbose", action="store_true", help="打印每条 HTTP 访问日志")
    args = ap.parse_args(argv)

    agent = BeiDouMemAgent(process_name=args.process, pid=args.pid)
    lan_ips = get_lan_ips()
    print("=" * 64)
    print(f"北斗只读内存代理（零第三方依赖 | 仅 ReadProcessMemory 只读）")
    print(f"监听：{args.host}:{args.port}   目标进程：{args.process}")
    if lan_ips:
        for ip in lan_ips:
            print(f"控制机访问地址：http://{ip}:{args.port}/state   （健康检查：/health）")
    else:
        print(f"未检测到局域网 IPv4，请用 ipconfig 查看本机 IP，端口 {args.port}")
    print("=" * 64)

    h = agent.health()
    if h["attached"]:
        st = agent.read_state()
        print(
            f"[已附着] PID={h['pid']} 基址={h['base']} "
            f"x={st['mem_x']} y={st['mem_y']} map={st['mem_map_id']} "
            f"lv={st['mem_level']} name={st['mem_name'] or '-'} ok={int(bool(st['mem_ok']))}"
        )
        if st["mem_error"]:
            print(f"[警告] {st['mem_error']}")
    else:
        print(f"[待附着] {h['error']}")
        print("提示：若提示 OpenProcess 被拒，请右键『以管理员身份运行』CMD/PowerShell 后再启动本脚本。")
    print(
        f"防火墙提示：若控制机访问超时，请在管理员 CMD 执行：\n"
        f'  netsh advfirewall firewall add rule name="BeiDouMemAgent" dir=in action=allow protocol=TCP localport={args.port}'
    )
    print("按 Ctrl+C 退出。\n")

    server = make_server(args.host, args.port, agent, verbose=args.verbose)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[退出] 收到 Ctrl+C，正在关闭服务与只读句柄...")
    finally:
        server.server_close()
        agent.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
