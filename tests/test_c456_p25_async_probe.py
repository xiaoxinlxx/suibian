"""C-456 (P2.5) 离线单元测试：AsyncProbeWorker 覆盖式单槽、低频节流与主循环零阻塞。"""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace

import numpy as np

from src.engine.grind_bot import AsyncProbeWorker


class TestP25AsyncProbe(unittest.TestCase):
    def test_overwrite_latest_slot_and_throttle(self):
        seen = []

        def _slow_probe(frame, anchor):
            seen.append(int(anchor[0]))
            time.sleep(0.03)
            return SimpleNamespace(left=100, right=500, surface_y=int(anchor[1]))

        worker = AsyncProbeWorker(max_hz=10.0, probe_fn=_slow_probe)
        worker.start()
        try:
            dummy = np.zeros((16, 16, 3), dtype=np.uint8)
            for x in range(1, 9):
                worker.submit(dummy, (x, 300))
                time.sleep(0.004)
            deadline = time.perf_counter() + 0.5
            seq = 0
            latest = None
            while time.perf_counter() < deadline:
                res = worker.poll(seq)
                if res is not None:
                    seq = res[0]
                    latest = res
                    if seen and seen[-1] == 8:
                        break
                time.sleep(0.005)
            self.assertIsNotNone(latest)
            self.assertGreater(worker.dropped_frames, 0, "旧帧必须被覆盖丢弃，不能堆积")
            self.assertEqual(seen[-1], 8, "最后探测的必须是最新锚点 #8")
            self.assertEqual(latest[1].left, 100)
        finally:
            worker.stop()
            worker.join(timeout=1.0)


if __name__ == "__main__":
    unittest.main()
