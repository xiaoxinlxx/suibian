"""Unit tests for C-394 Auto-Buff (BuffManager) and Auto-Pet-Feeder (PetFeeder)."""

from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.engine.buff_manager import BuffManager, normalize_buffs_config
from src.engine.pet_feeder import PetFeedTimer, PetFeeder, normalize_pet_feed_config


class TestBuffManager(unittest.TestCase):
    def test_sequential_cast_with_lock_and_gap(self):
        mgr = BuffManager(
            {
                "enabled": True,
                "global_gap_sec": 0.3,
                "jitter_ratio": 0.0,
                "slots": [
                    {"name": "魔法盾", "key": "f1", "interval_sec": 180, "cast_lock_sec": 0.7, "cast_on_start": True, "enabled": True},
                    {"name": "精神力", "key": "f2", "interval_sec": 200, "cast_lock_sec": 0.6, "cast_on_start": True, "enabled": True},
                    {"name": "空槽", "key": "", "interval_sec": 60, "cast_lock_sec": 0.5, "cast_on_start": True, "enabled": True},
                ],
            },
            rng=lambda: 0.5,
        )
        # 首帧初始化，0.4s 后到期
        r0 = mgr.tick(now=100.0, safe=True)
        self.assertIsNone(r0["cast_key"])
        self.assertFalse(r0["holding"])

        # t=100.5 -> 触发第一个 Buff (f1)
        r1 = mgr.tick(now=100.5, safe=True)
        self.assertEqual(r1["cast_key"], "f1")
        self.assertEqual(r1["slot_name"], "魔法盾")
        self.assertTrue(r1["holding"])

        # 施法锁期间（100.5 + 0.7 = 101.2）：holding=True，不触发第二个 Buff
        r_lock = mgr.tick(now=100.9, safe=True)
        self.assertIsNone(r_lock["cast_key"])
        self.assertTrue(r_lock["holding"])

        # 锁结束后但仍在 global_gap_sec（101.2 + 0.3 = 101.5）内：不触发
        r_gap = mgr.tick(now=101.3, safe=True)
        self.assertIsNone(r_gap["cast_key"])
        self.assertFalse(r_gap["holding"])

        # t=101.6 -> 触发第二个 Buff (f2)
        r2 = mgr.tick(now=101.6, safe=True)
        self.assertEqual(r2["cast_key"], "f2")
        self.assertEqual(r2["slot_name"], "精神力")
        self.assertTrue(r2["holding"])

        # 检查状态输出（空槽被跳过）
        st = mgr.status(now=102.5)
        self.assertTrue(st["enabled"])
        self.assertEqual(st["casts"], 2)
        self.assertEqual(len(st["slots"]), 2)
        self.assertAlmostEqual(st["slots"][0]["left_sec"], 178.0, delta=0.5)

    def test_safe_state_gating_blocks_unsafe_casts(self):
        mgr = BuffManager(
            {
                "enabled": True,
                "jitter_ratio": 0.0,
                "slots": [
                    {"name": "魔法盾", "key": "f1", "interval_sec": 60, "cast_lock_sec": 0.5, "cast_on_start": True, "enabled": True},
                ],
            }
        )
        mgr.tick(now=10.0, safe=True)
        # 爬绳 / 寻路 / 休息 / 死亡 / 接管 / 不安全地面 均拦截
        for kw in (
            {"climbing": True},
            {"path_active": True},
            {"resting": True},
            {"dead": True},
            {"override": True},
            {"safe": False},
        ):
            r = mgr.tick(now=12.0, **kw)
            self.assertIsNone(r["cast_key"], f"should block on {kw}")
            self.assertFalse(r["holding"])

        # 回到安全平地后立刻补放
        r_ok = mgr.tick(now=12.5, safe=True)
        self.assertEqual(r_ok["cast_key"], "f1")

    def test_normalize_pads_four_slots_and_clamps(self):
        norm = normalize_buffs_config({"enabled": True, "global_gap_sec": 99, "slots": [{"key": "F1", "interval_sec": 1}]})
        self.assertEqual(norm["global_gap_sec"], 5.0)
        self.assertEqual(len(norm["slots"]), 4)
        self.assertEqual(norm["slots"][0]["key"], "f1")
        self.assertEqual(norm["slots"][0]["interval_sec"], 5.0)


class TestPetFeeder(unittest.TestCase):
    def test_legacy_timer_compat(self):
        t = PetFeedTimer()
        self.assertFalse(t.due(session_id=1, started_at=0.0, interval_sec=60.0, now=59.0))
        self.assertTrue(t.due(session_id=1, started_at=0.0, interval_sec=60.0, now=60.0))

    def test_interval_and_burst_and_safety(self):
        pf = PetFeeder(
            {
                "enabled": True,
                "key": "F9",
                "interval_sec": 300.0,
                "burst_count": 2,
                "burst_gap_sec": 0.5,
                "jitter_ratio": 0.0,
                "feed_on_start": False,
            }
        )
        # 默认不立即喂，需等待完整间隔
        self.assertIsNone(pf.tick(now=100.0))
        self.assertIsNone(pf.tick(now=399.0))
        # 爬绳或接管期延迟
        self.assertIsNone(pf.tick(now=400.0, climbing=True))
        self.assertIsNone(pf.tick(now=400.1, override=True))
        # 恢复正常后连按 2 次（间隔 0.5s）
        self.assertEqual(pf.tick(now=400.5), "f9")
        self.assertIsNone(pf.tick(now=400.8))
        self.assertEqual(pf.tick(now=401.1), "f9")
        self.assertIsNone(pf.tick(now=402.0))
        self.assertEqual(pf.feeds, 2)
        st = pf.status(now=402.0)
        self.assertTrue(st["enabled"])
        self.assertEqual(st["feeds"], 2)
        self.assertAlmostEqual(st["left_sec"], 298.5, delta=0.5)

    def test_normalize_pet_feed_config(self):
        norm = normalize_pet_feed_config({"enabled": True, "key": " DELETE ", "interval_sec": 5, "burst_count": 9})
        self.assertEqual(norm["key"], "delete")
        self.assertEqual(norm["interval_sec"], 30.0)
        self.assertEqual(norm["burst_count"], 3)


if __name__ == "__main__":
    unittest.main()
