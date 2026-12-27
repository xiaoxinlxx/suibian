"""C-455 (P2) 离线单元测试：AsyncYoloWorker 覆盖式单槽、节流、超龄作废与主循环解耦。"""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace

import numpy as np

from src.engine.grind_bot import AsyncYoloWorker, VisionWorker
from src.vision.yolo_detector import Detection


class _SlowDummyDetector:
    """模拟 ~25ms 的慢速 YOLO，用来验证主循环不被阻塞且异步线程只消费最新帧。"""

    def __init__(self, delay_sec: float = 0.025):
        self.delay_sec = delay_sec
        self.seen_markers = []
        self.last_infer_ms = delay_sec * 1000.0
        self.has_player_class = False

    def detect_split(self, frame):
        marker = int(frame[0, 0, 0])
        self.seen_markers.append(marker)
        time.sleep(self.delay_sec)
        mons = [Detection(0, "mob", 0.9, (100 + marker, 200, 40, 40), (120.0 + marker, 220.0))]
        return mons, []


class _NullTracker:
    def detect(self, frame):
        return SimpleNamespace(inner_box=None, is_detected=False)


class _NullLocator:
    minimap_mode = ""


class TestP2AsyncYolo(unittest.TestCase):
    def test_overwrite_latest_slot_never_queues_stale_frames(self):
        det = _SlowDummyDetector(delay_sec=0.03)
        worker = AsyncYoloWorker(det, max_hz=15.0)
        worker.start()
        try:
            # 连续高频塞入 10 帧（每帧首像素标号 1..10），验证中间旧帧被覆盖丢弃
            for idx in range(1, 11):
                frame = np.full((16, 16, 3), idx, dtype=np.uint8)
                worker.submit(frame)
                time.sleep(0.004)
            # 等异步线程跑完最新一帧
            deadline = time.perf_counter() + 0.5
            latest = None
            seq = 0
            while time.perf_counter() < deadline:
                res = worker.poll(seq)
                if res is not None:
                    seq = res[0]
                    latest = res
                    if det.seen_markers and det.seen_markers[-1] == 10:
                        break
                time.sleep(0.005)
            self.assertIsNotNone(latest)
            self.assertGreater(worker.dropped_frames, 0, "旧帧必须被覆盖丢弃，不能 FIFO 堆积")
            self.assertEqual(det.seen_markers[-1], 10, "最后推理的必须是最新帧 #10")
            self.assertLess(len(det.seen_markers), 10, "节流 + 覆盖后推理次数应显著少于提交帧数")
        finally:
            worker.stop()
            worker.join(timeout=1.0)

    def test_vision_worker_hot_path_not_blocked_by_slow_yolo(self):
        det = _SlowDummyDetector(delay_sec=0.04)  # 40ms 推理
        dummy_frame = np.zeros((32, 32, 3), dtype=np.uint8)
        vw = VisionWorker(
            window=None,
            locator=_NullLocator(),
            detector=det,
            tracker=_NullTracker(),
            capture_fps=60.0,
            frame_source=lambda: dummy_frame,
            async_yolo=True,
            yolo_max_hz=15.0,
            yolo_stale_sec=0.45,
            fill_cfg={"enabled": False},
            facing_cfg={"enabled": False},
            log=lambda *_a, **_kw: None,
        )
        vw.start()
        try:
            time.sleep(0.32)
            frames = vw.frames
            snap = vw.snapshot()
        finally:
            vw.stop()
            vw.join(timeout=1.5)
        # 0.32s 内 60Hz 主循环理论 ~19 帧；若被 40ms YOLO 同步卡住每 3 帧一次只能跑 ~10 帧
        self.assertGreaterEqual(frames, 12, f"主循环被 YOLO 阻塞：0.32s 仅跑 {frames} 帧")
        self.assertGreater(len(det.seen_markers), 0, "异步 YOLO 应已产出至少一帧关键帧")
        self.assertGreater(snap.yolo_ts, 0.0, "Snapshot 应同步记录异步 YOLO 时间戳")


if __name__ == "__main__":
    unittest.main()
