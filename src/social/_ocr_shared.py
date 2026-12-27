"""C-444: 社交守护（PartyGuard / ChatGuard）共享独立低优先级子进程 RapidOCR 封装。

核心设计：
- 将 RapidOCR 隔离到独立的 BELOW_NORMAL_PRIORITY_CLASS 子进程（`src.social._ocr_worker`），
  彻底消除与主进程 VisionWorker / ControlWorker 之间的 Python GIL 争抢与抢核；
- 进程内仅维持 1 个共享子进程 + 串行锁，PartyGuard 与 ChatGuard 复用同一引擎；
- 进程退出时通过 atexit 自动回收子进程，避免残留。
"""

from __future__ import annotations

import atexit
import json
import os
import struct
import subprocess
import sys
import threading
from typing import Any, Optional, Tuple

_OCR_LOCK = threading.Lock()
_PROC: Optional[subprocess.Popen] = None
_OCR_INIT_ERROR: Optional[Exception] = None


def _read_exact(stream: Any, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return b""
        buf.extend(chunk)
    return bytes(buf)


def shutdown_social_ocr() -> None:
    """优雅关闭独立 OCR 子进程。"""
    global _PROC
    proc = _PROC
    _PROC = None
    if proc is None:
        return
    try:
        if proc.stdin is not None:
            proc.stdin.close()
    except Exception:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=1.5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


atexit.register(shutdown_social_ocr)


def _ensure_worker() -> subprocess.Popen:
    global _PROC
    if _PROC is not None and _PROC.poll() is None:
        return _PROC
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    _PROC = subprocess.Popen(
        [sys.executable, "-m", "src.social._ocr_worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=repo_root,
        creationflags=creationflags,
    )
    return _PROC


def run_social_ocr(img: Any) -> Tuple[Any, Any]:
    """线程安全地通过低优先级独立子进程运行 RapidOCR。"""
    global _OCR_INIT_ERROR
    if img is None or not hasattr(img, "shape") or getattr(img, "size", 0) == 0:
        return None, None
    import numpy as np  # type: ignore

    arr = np.ascontiguousarray(img, dtype=np.uint8)
    if arr.ndim == 2:
        h, w = int(arr.shape[0]), int(arr.shape[1])
        c = 1
    elif arr.ndim == 3:
        h, w, c = int(arr.shape[0]), int(arr.shape[1]), int(arr.shape[2])
    else:
        return None, None

    with _OCR_LOCK:
        if _OCR_INIT_ERROR is not None:
            raise _OCR_INIT_ERROR
        proc = _ensure_worker()
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(struct.pack("<III", h, w, c))
            proc.stdin.write(arr.tobytes())
            proc.stdin.flush()
            len_bytes = _read_exact(proc.stdout, 4)
            if len(len_bytes) != 4:
                shutdown_social_ocr()
                return None, None
            (payload_len,) = struct.unpack("<I", len_bytes)
            if payload_len <= 0:
                return None, None
            payload = _read_exact(proc.stdout, payload_len)
            if len(payload) != payload_len:
                shutdown_social_ocr()
                return None, None
            data = json.loads(payload.decode("utf-8"))
        except Exception:
            shutdown_social_ocr()
            return None, None

        if data.get("error"):
            err_msg = str(data["error"])
            if "ModuleNotFoundError" in err_msg or "ImportError" in err_msg:
                _OCR_INIT_ERROR = RuntimeError(err_msg)
                raise _OCR_INIT_ERROR
            return None, None
        return data.get("result") or None, None
