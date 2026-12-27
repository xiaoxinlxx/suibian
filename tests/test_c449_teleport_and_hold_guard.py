"""test_c449_teleport_and_hold_guard.py - C-449 瞬移护盾（提前量/二次复核/吞键退避/卡键自愈）与长按保护回归测试。"""
from __future__ import annotations

import random
import unittest
from types import SimpleNamespace

from src.engine.combat_fluidity import TeleportGuard


class TestC449TeleportGuard(unittest.TestCase):
    def test_same_vs_reverse_timing_and_already_held(self) -> None:
        tg = TeleportGuard(rng=random.Random(7))
        t_held = tg.sample_timing(direction="right", cur_facing="right", already_held=True)
        t_same = tg.sample_timing(direction="right", cur_facing="right", already_held=False)
        t_rev = tg.sample_timing(direction="left", cur_facing="right", already_held=False)

        self.assertEqual(t_held.lead_s, 0.0)
        self.assertFalse(t_held.is_reverse)
        self.assertGreater(t_same.lead_s, 0.0)
        self.assertFalse(t_same.is_reverse)
        self.assertTrue(t_rev.is_reverse)
        self.assertGreater(t_rev.lead_s, t_same.lead_s)
        self.assertGreater(t_rev.hold_after_s, t_same.hold_after_s)

    def test_miss_backoff_hit_reset_and_phantom_opposite_key(self) -> None:
        tg = TeleportGuard(miss_backoff_streak=2, min_backoff_sec=1.5, phantom_reverse_px=15.0)
        # 第一次未跳变：不触发退避
        b1, ph1 = tg.note_miss(base_cd=0.55, exp_dir="right", signed_dx=5.0)
        self.assertEqual(b1, 0.0)
        self.assertIsNone(ph1)
        self.assertEqual(tg.miss_streak, 1)

        # 第二次未跳变且反向漂移 -22px：触发退避 >=1.5s 并识别反方向卡键 "left"
        b2, ph2 = tg.note_miss(base_cd=0.55, exp_dir="right", signed_dx=-22.0)
        self.assertGreaterEqual(b2, 1.5)
        self.assertEqual(ph2, "left")
        self.assertEqual(tg.miss_streak, 2)
        self.assertEqual(tg.phantom_resyncs, 1)

        # 成功跳变后清零连续计数
        tg.note_hit()
        self.assertEqual(tg.miss_streak, 0)


if __name__ == "__main__":
    unittest.main()
