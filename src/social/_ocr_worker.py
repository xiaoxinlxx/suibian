"""C-444: 独立低优先级子进程 RapidOCR 工作器。

通过 stdin/stdout 接收原始 BGR 裁剪图字节流，在独立 Python 进程中运行单线程 RapidOCR，
彻底消除与主进程 VisionWorker / ControlWorker 之间的 Python GIL 争抢。
"""

from __future__ import annotations

import json
import struct
import sys
from typing import Any


def _read_exact(stream: Any, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return b""
        buf.extend(chunk)
    return bytes(buf)


def _create_engine() -> Any:
    from rapidocr_onnxruntime import RapidOCR  # type: ignore

    for kwargs in (
        {"intra_op_num_threads": 1, "inter_op_num_threads": 1, "use_angle_cls": False},
        {"intra_op_num_threads": 1, "inter_op_num_threads": 1},
        {},
    ):
        try:
            return RapidOCR(**kwargs)
        except TypeError:
            continue
    return RapidOCR()


def main() -> int:
    import numpy as np  # type: ignore

    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    engine = None
    init_err = ""

    while True:
        hdr = _read_exact(stdin, 12)
        if not hdr:
            break
        h, w, c = struct.unpack("<III", hdr)
        if h == 0 or w == 0 or c == 0:
            break
        nbytes = h * w * c
        raw = _read_exact(stdin, nbytes)
        if len(raw) != nbytes:
            break

        if engine is None and not init_err:
            try:
                engine = _create_engine()
            except Exception as exc:
                init_err = f"{type(exc).__name__}: {exc}"

        if init_err:
            payload = json.dumps({"error": init_err}, ensure_ascii=False).encode("utf-8")
        else:
            try:
                shape = (h, w) if c == 1 else (h, w, c)
                img = np.frombuffer(raw, dtype=np.uint8).reshape(shape)
                result, _ = engine(img)
                items = []
                if result:
                    for poly, txt, score in result:
                        items.append([
                            [[float(pt[0]), float(pt[1])] for pt in poly],
                            str(txt),
                            float(score),
                        ])
                payload = json.dumps({"result": items}, ensure_ascii=False).encode("utf-8")
            except Exception as exc:
                payload = json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False).encode("utf-8")

        stdout.write(struct.pack("<I", len(payload)))
        stdout.write(payload)
        stdout.flush()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
