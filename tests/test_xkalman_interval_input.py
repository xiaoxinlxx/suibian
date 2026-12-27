"""XKalman 输入感知推力/阻力 + 量化区间观测单测（01 文档 §7 接入验证）。"""
from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.vision.x_kalman import XKalman  # noqa: E402


class TestXKalmanIntervalInput(unittest.TestCase):
    def test_set_speed_percent(self):
        kf = XKalman()
        v = kf.set_speed_percent(105.0)
        self.assertAlmostEqual(v, 131.25, places=2)
        self.assertAlmostEqual(kf.speed, 131.25, places=2)

    def test_push_accel_advances_inside_cell_without_snapping_back(self):
        """按住右键且小地图仍停在同一 16px 格内时，X 应连续推进且不被吸回格心。"""
        kf = XKalman()
        kf.set_speed_percent(105.0)  # v_max = 131.25 px/s
        t = 10.0
        x0 = kf.step(t, 500.0, dir_cmd=0, quant_step=16.0)
        self.assertAlmostEqual(x0, 500.0)

        # 按住右键 40ms（25Hz），小地图读数仍在 500.0（区间 [492, 508]）
        t += 0.04
        x1 = kf.step(t, 500.0, dir_cmd=1, quant_step=16.0)
        self.assertGreater(x1, 501.0, "推力预测在量化格内不应被吸回 500.0")
        self.assertLessEqual(x1, 508.0)
        self.assertGreater(kf.v, 40.0)

        # 再过 40ms，继续推进到格内更靠右的位置
        t += 0.04
        x2 = kf.step(t, 500.0, dir_cmd=1, quant_step=16.0)
        self.assertGreater(x2, x1)
        self.assertLessEqual(x2, 508.0)

    def test_interval_boundary_clamp_and_large_jump_reanchor(self):
        """越过区间边界时被投影回最近边界；大跳变（≥60px）直接重锚并清零速度。"""
        kf = XKalman()
        kf.set_speed_percent(105.0)
        t = 20.0
        kf.step(t, 500.0, dir_cmd=1, quant_step=16.0)
        # 连续推进到超出 500+8=508 时，仍被约束在 [492, 508]
        for _ in range(5):
            t += 0.04
            x = kf.step(t, 500.0, dir_cmd=1, quant_step=16.0)
            self.assertGreaterEqual(x, 492.0)
            self.assertLessEqual(x, 508.0)

        # 突然传送/掉层跳变 +120px（区间创新 > 60px）→ 直接重锚
        t += 0.04
        x_snap = kf.step(t, 620.0, dir_cmd=0, quant_step=16.0)
        self.assertAlmostEqual(x_snap, 620.0)
        self.assertEqual(kf.v, 0.0)
        self.assertEqual(kf.last_state, "snap")

    def test_release_key_zeros_velocity_after_150ms_preserving_subcell_x(self):
        """松键后经阻力减速并在稳定 ≥150ms 后施加 v=0 约束，但保留格内 X 不拉回格心。"""
        kf = XKalman()
        kf.set_speed_percent(105.0)
        t = 30.0
        kf.step(t, 500.0, dir_cmd=0, quant_step=16.0)
        t += 0.04
        kf.step(t, 500.0, dir_cmd=1, quant_step=16.0)
        t += 0.04
        x_moving = kf.step(t, 500.0, dir_cmd=1, quant_step=16.0)
        self.assertGreater(x_moving, 503.0)

        # 松键并在同一量化格内稳定 200ms（5 次 40ms）
        x_last = x_moving
        for _ in range(5):
            t += 0.04
            x_last = kf.step(t, 500.0, dir_cmd=0, quant_step=16.0)
        self.assertEqual(kf.v, 0.0, "松键且量化观测稳定 ≥150ms 后速度应归零")
        self.assertGreater(x_last, 503.0, "格内停止应保留连续 X，不能拉回格心 500.0")
        self.assertLessEqual(x_last, 508.0)


if __name__ == "__main__":
    unittest.main()
