"""Minimal LKVM v1 Shared Memory Producer Demo & Self-Test.

Creates a lock-free double-buffered Windows shared memory section compatible with
UnifiedMonitor (`shm_capture.py` / Web UI SHM source) and publishes raw BGR frames.

Usage:
  1) Self-test against `minigame_unified_web_release/shm_capture.py`:
       python shm_minimal_demo.py --self-test
  2) Stream synthetic test frames for live Web UI / UnifiedMonitor pickup:
       python shm_minimal_demo.py --name LocalKVM_Frame_v1 --width 1280 --height 720 --fps 30
  3) Stream a local video file in a loop:
       python shm_minimal_demo.py --video path/to/video.mp4
"""
from __future__ import annotations

import argparse
from multiprocessing.shared_memory import SharedMemory
import os
from pathlib import Path
import struct
import sys
import time
from typing import Optional

import numpy as np


class LkvmShmWriter:
    """Minimal lock-free double-buffered LKVM v1 shared memory writer."""

    SHM_MAGIC = b"LKVM"
    SHM_VERSION = 1
    HEADER_SIZE = 64
    HEADER_STRUCT = struct.Struct("<4sIIIIIIIQQI12x")

    FMT_YUY2 = 0
    FMT_BGR = 1
    FMT_NV12 = 2
    FMT_BGRA = 3
    FMT_RGB = 4
    FMT_RGBA = 5
    FMT_UYVY = 6
    FMT_I420 = 7
    FMT_NV21 = 8
    FMT_YV12 = 9
    FMT_YVYU = 10

    MIN_SLOT_SIZE = 6144
    MAX_SLOT_SIZE = 64 * 1024 * 1024

    def __init__(
        self,
        name: str = "LocalKVM_Frame_v1",
        max_width: int = 1920,
        max_height: int = 1080,
        max_bpp: int = 4,
    ) -> None:
        self.name = str(name).strip()
        raw_slot = int(max_width) * int(max_height) * int(max_bpp)
        aligned_slot = ((raw_slot + 4095) // 4096) * 4096
        self.slot_size = max(self.MIN_SLOT_SIZE, aligned_slot)
        if self.slot_size > self.MAX_SLOT_SIZE:
            raise ValueError(f"slot_size={self.slot_size} exceeds 64 MiB limit")
        self.total_size = self.HEADER_SIZE + 2 * self.slot_size
        self.pid = os.getpid()
        self.seq = 0
        self.active_slot = 1  # first write lands in slot 0

        self._shm: Optional[SharedMemory] = SharedMemory(name=self.name, create=True, size=self.total_size)
        self._write_header(slot=0, w=0, h=0, fmt_code=self.FMT_BGR, data_len=0, seq=0, ts_ns=0, pid=self.pid)

    def _write_header(
        self,
        slot: int,
        w: int,
        h: int,
        fmt_code: int,
        data_len: int,
        seq: int,
        ts_ns: int,
        pid: int,
    ) -> None:
        assert self._shm is not None
        self._shm.buf[: self.HEADER_SIZE] = self.HEADER_STRUCT.pack(
            self.SHM_MAGIC,
            self.SHM_VERSION,
            self.slot_size,
            slot,
            w,
            h,
            fmt_code,
            data_len,
            seq,
            ts_ns,
            pid,
        )

    def publish_raw(self, payload: bytes | memoryview, width: int, height: int, fmt_code: int) -> int:
        if self._shm is None:
            raise RuntimeError("Writer is closed")
        data_len = len(payload)
        if data_len <= 0 or data_len > self.slot_size:
            raise ValueError(f"Invalid payload length {data_len} for slot_size={self.slot_size}")

        # 1. Write payload into the inactive back-buffer first.
        next_slot = 0 if self.seq == 0 else (1 - self.active_slot)
        offset = self.HEADER_SIZE + next_slot * self.slot_size
        self._shm.buf[offset : offset + data_len] = payload

        # 2. Atomically publish by updating header with new active_slot & seq.
        self.seq += 1
        self.active_slot = next_slot
        self._write_header(
            slot=next_slot,
            w=int(width),
            h=int(height),
            fmt_code=int(fmt_code),
            data_len=data_len,
            seq=self.seq,
            ts_ns=time.perf_counter_ns(),
            pid=self.pid,
        )
        return self.seq

    def publish_bgr(self, frame_bgr: np.ndarray) -> int:
        if frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3:
            raise ValueError(f"Expected (H, W, 3) BGR array, got {frame_bgr.shape}")
        if not frame_bgr.flags["C_CONTIGUOUS"] or frame_bgr.dtype != np.uint8:
            frame_bgr = np.ascontiguousarray(frame_bgr, dtype=np.uint8)
        h, w = frame_bgr.shape[:2]
        return self.publish_raw(frame_bgr.data.cast("B"), w, h, self.FMT_BGR)

    def close(self) -> None:
        if self._shm is not None:
            try:
                # Signal graceful writer shutdown immediately (pid=0).
                self._write_header(
                    slot=self.active_slot,
                    w=0,
                    h=0,
                    fmt_code=self.FMT_BGR,
                    data_len=0,
                    seq=self.seq,
                    ts_ns=time.perf_counter_ns(),
                    pid=0,
                )
            except Exception:
                pass
            try:
                self._shm.close()
            finally:
                self._shm = None

    def __enter__(self) -> "LkvmShmWriter":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def _make_synthetic_bgr(w: int, h: int, step: int) -> np.ndarray:
    frame = np.full((h, w, 3), 36, dtype=np.uint8)
    cx = int(w * (0.25 + 0.5 * ((step % 60) / 59.0)))
    cy = int(h * (0.30 + 0.4 * (((step * 2) % 60) / 59.0)))
    frame[max(0, cy - 28) : min(h, cy + 28), max(0, cx - 28) : min(w, cx + 28)] = (40, 210, 250)
    frame[12:24, 12 : min(w - 12, 12 + (step % 40) * 10)] = (80, 220, 120)
    return frame


def run_self_test() -> None:
    release_dir = Path(__file__).resolve().parents[1] / "minigame_unified_web_release"
    if str(release_dir) not in sys.path:
        sys.path.insert(0, str(release_dir))

    from shm_capture import LocalKVMShmClient, discover_shm_streams, probe_shm_status

    test_name = f"LocalKVM_MinimalDemo_{os.getpid()}"
    w, h = 640, 480
    expected_frame = _make_synthetic_bgr(w, h, 7)

    with LkvmShmWriter(name=test_name, max_width=w, max_height=h, max_bpp=3) as writer:
        for i in range(1, 7):
            frame = expected_frame if i == 6 else _make_synthetic_bgr(w, h, i)
            seq = writer.publish_bgr(frame)
            assert seq == i

        # 1. Verify probe_shm_status
        st = probe_shm_status(test_name, verify_active=True, max_wait_sec=0.2)
        assert st["ok"] and st["open"] and st["active"], f"probe_shm_status failed: {st}"
        assert st["info"]["width"] == w and st["info"]["height"] == h and st["info"]["fmt"] == "BGR"

        # 2. Verify Windows session auto-discovery finds this stream
        discovered = discover_shm_streams(verify_active=False)
        names = [item["shm_name"] for item in discovered["streams"]]
        assert test_name in names, f"Auto-discovery missed {test_name}: {names}"

        # 3. Verify tear-free BGR read & bit-exact pixel parity
        with LocalKVMShmClient(test_name) as client:
            res = client.read_bgr(wait_new=True, timeout=0.5)
            assert res is not None, "read_bgr returned None"
            r_seq, _ts, r_fmt, bgr = res
            assert r_seq == 6 and r_fmt == LocalKVMShmClient.FMT_BGR
            assert np.array_equal(bgr, expected_frame), "Decoded BGR pixels mismatch!"

            # Publish one more frame and verify wait_new advances
            writer.publish_bgr(_make_synthetic_bgr(w, h, 99))
            res2 = client.read_bgr(wait_new=True, timeout=0.5)
            assert res2 is not None and res2[0] == 7

            # Keep `client` open while writer closes so Section remains open and pid==0 is directly observed
            writer.close()
            info_closed = client.get_info()
            assert info_closed is not None and info_closed["writer_pid"] == 0 and not info_closed["alive"], (
                f"Expected writer_pid=0 & alive=False after close, got: {info_closed}"
            )

    # Section now unlinked after last handle closed
    st_after = probe_shm_status(test_name, verify_active=False, max_wait_sec=0.05)
    assert not st_after["ok"], f"Expected closed stream after writer exit, got: {st_after}"
    print(f"SELF_TEST_OK name={test_name} discovered={discovered['count']} verified_seq=1..7")


def main() -> None:
    ap = argparse.ArgumentParser(description="Minimal LKVM v1 shared memory writer demo.")
    ap.add_argument("--name", default="LocalKVM_Frame_v1", help="Shared memory section name (no Global\\ prefix)")
    ap.add_argument("--fps", type=float, default=30.0, help="Target publish FPS")
    ap.add_argument("--width", type=int, default=1280, help="Synthetic frame width when --video is not set")
    ap.add_argument("--height", type=int, default=720, help="Synthetic frame height when --video is not set")
    ap.add_argument("--video", type=str, default="", help="Optional video file path to loop")
    ap.add_argument("--self-test", action="store_true", help="Run protocol & auto-discovery self-test and exit")
    args = ap.parse_args()

    if args.self_test:
        run_self_test()
        return

    cap = None
    w, h = args.width, args.height
    if args.video:
        import cv2

        cap = cv2.VideoCapture(args.video)
        if not cap.isOpened():
            raise SystemExit(f"Failed to open video: {args.video}")
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or w
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or h

    interval = 1.0 / max(1.0, float(args.fps))
    step = 0
    try:
        with LkvmShmWriter(name=args.name, max_width=max(w, 1920), max_height=max(h, 1080), max_bpp=3) as writer:
            print(f"LKVM v1 streaming -> name={writer.name!r}, pid={writer.pid}, {w}x{h} BGR @ {args.fps:.1f} FPS")
            print("Press Ctrl+C to stop cleanly.")
            while True:
                t0 = time.perf_counter()
                if cap is not None:
                    ok, frame = cap.read()
                    if not ok:
                        cap.set(1, 0)  # cv2.CAP_PROP_POS_FRAMES = 1
                        continue
                else:
                    frame = _make_synthetic_bgr(w, h, step)
                seq = writer.publish_bgr(frame)
                step += 1
                if seq % max(1, int(args.fps)) == 0:
                    print(f"published seq={seq} shape={frame.shape}")
                remain = interval - (time.perf_counter() - t0)
                if remain > 0:
                    time.sleep(remain)
    except KeyboardInterrupt:
        print("\nStopped cleanly.")
    finally:
        if cap is not None:
            cap.release()


if __name__ == "__main__":
    main()
