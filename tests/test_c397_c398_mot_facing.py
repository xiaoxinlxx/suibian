"""C-397 / C-398 回归测试：
1. 轻量怪物 MOT (`MobTracker`) + 攻击新鲜度硬闸 (`obs_age <= 0.50s` / `misses <= 20`) + `track_id` Hold Latch；
2. `HeroLocator` 双阈值迟滞朝向仲裁 + `lock_facing_during_attack` + `GrindBot._adopt_visual_facing` 联动。
"""
import unittest
from dataclasses import dataclass
from typing import Tuple

from src.engine.mob_tracker import (
    ATTACK_MAX_FULL_SCAN_MISSES,
    ATTACK_MAX_OBS_AGE_SEC,
    MobTracker,
    filter_fresh_for_attack,
    is_fresh_for_attack,
)
from src.vision.hero_locator import (
    FACING_IMMEDIATE_MARGIN,
    FACING_IMMEDIATE_SCORE,
    FACING_MIN_MARGIN,
    FACING_MIN_SCORE,
    HeroLocator,
)


@dataclass
class _MockDet:
    name: str
    bbox: Tuple[int, int, int, int]
    center: Tuple[float, float]
    score: float = 0.9


class MobTrackerAndFreshnessTest(unittest.TestCase):
    def test_track_id_persists_across_motion_and_fill_keeps_obs_ts(self):
        trk = MobTracker()
        d1 = [_MockDet("wolf", (100, 200, 60, 60), (130.0, 230.0))]
        out1 = trk.update(d1, now=10.0)
        self.assertEqual(out1[0].track_id, 1)
        self.assertEqual(out1[0].obs_ts, 10.0)
        self.assertEqual(out1[0].consecutive_full_scan_misses, 0)

        # 补帧移动了位置，但绝不能刷新 obs_ts
        filled = [_MockDet("wolf", (112, 200, 60, 60), (142.0, 230.0))]
        out_fill = trk.propagate_to_filled(out1, filled)
        self.assertEqual(out_fill[0].track_id, 1)
        self.assertEqual(out_fill[0].obs_ts, 10.0)

        # 0.2s 后新一帧 YOLO 命中同一只怪，保持 track_id=1 并更新速度估计
        d2 = [_MockDet("wolf", (125, 200, 60, 60), (155.0, 230.0))]
        out2 = trk.update(d2, now=10.2)
        self.assertEqual(out2[0].track_id, 1)
        self.assertEqual(out2[0].obs_ts, 10.2)
        self.assertGreater(trk.tracks[0].vx, 0.0)

    def test_attack_freshness_hard_gate(self):
        det = _MockDet("wolf", (100, 200, 60, 60), (130.0, 230.0))
        # 无时间戳合成测试桩默认放行
        self.assertTrue(is_fresh_for_attack(det, now=100.0))

        # 0.49s 内允许攻击，0.51s 超时拦截
        det.obs_ts = 10.0
        det.consecutive_full_scan_misses = 0
        self.assertTrue(is_fresh_for_attack(det, now=10.0 + ATTACK_MAX_OBS_AGE_SEC - 0.01))
        self.assertFalse(is_fresh_for_attack(det, now=10.0 + ATTACK_MAX_OBS_AGE_SEC + 0.02))

        # 连续全图漏检 > 20 拦截
        det.consecutive_full_scan_misses = ATTACK_MAX_FULL_SCAN_MISSES
        self.assertTrue(is_fresh_for_attack(det, now=10.1))
        det.consecutive_full_scan_misses = ATTACK_MAX_FULL_SCAN_MISSES + 1
        self.assertFalse(is_fresh_for_attack(det, now=10.1))

    def test_filter_fresh_falls_back_to_yolo_ts(self):
        det = _MockDet("wolf", (100, 200, 60, 60), (130.0, 230.0))
        self.assertEqual(len(filter_fresh_for_attack([det], now=10.4, yolo_ts=10.0)), 1)
        self.assertEqual(len(filter_fresh_for_attack([det], now=10.6, yolo_ts=10.0)), 0)

    def test_pick_target_prefers_track_id_hold_latch(self):
        from src.engine.grind_bot import GrindBot

        bot = GrindBot.__new__(GrindBot)
        bot._target_lock = None
        bot._target_hold = 1.0
        bot._target_switch_margin = 40.0

        m1 = _MockDet("wolf", (480, 300, 50, 50), (505.0, 325.0))
        m1.track_id = 7
        m2 = _MockDet("wolf", (520, 300, 50, 50), (545.0, 325.0))
        m2.track_id = 8
        first = bot._pick_target([m1, m2], anchor_x=500.0)
        self.assertEqual(first.track_id, 7)

        # 即使 track_id=7 移动了 75px（超出旧 60px 空间窗口），仍通过 track_id 锁定不横跳
        m1_moved = _MockDet("wolf", (405, 300, 50, 50), (430.0, 325.0))
        m1_moved.track_id = 7
        m2_closer = _MockDet("wolf", (450, 300, 50, 50), (475.0, 325.0))
        m2_closer.track_id = 8
        second = bot._pick_target([m1_moved, m2_closer], anchor_x=500.0)
        self.assertEqual(second.track_id, 7)


class HeroLocatorFacingHysteresisTest(unittest.TestCase):
    def _make_locator(self) -> HeroLocator:
        loc = HeroLocator.__new__(HeroLocator)
        loc.current_facing = "right"
        loc.facing_lock_until = 0.0
        loc._facing_pending_dir = None
        loc._facing_pending_count = 0
        return loc

    def test_noise_below_threshold_does_not_flip(self):
        loc = self._make_locator()
        f, margin, locked = loc._arbitrate_facing(0.35, 0.20, now=1.0)
        self.assertEqual(f, "right")
        self.assertFalse(locked)
        self.assertAlmostEqual(margin, 0.15, places=4)

        # 分数够但差值不足不翻转
        f2, _m2, _l2 = loc._arbitrate_facing(FACING_MIN_SCORE + 0.05, FACING_MIN_SCORE + 0.04, now=1.1)
        self.assertEqual(f2, "right")

    def test_normal_threshold_requires_two_consecutive_frames(self):
        loc = self._make_locator()
        # 第 1 帧达到普通阈值：先挂起不翻
        f1, _, _ = loc._arbitrate_facing(FACING_MIN_SCORE + 0.05, FACING_MIN_SCORE + 0.05 - FACING_MIN_MARGIN - 0.01, now=2.0)
        self.assertEqual(f1, "right")
        # 第 2 帧一致确认：翻转
        f2, _, _ = loc._arbitrate_facing(FACING_MIN_SCORE + 0.05, FACING_MIN_SCORE + 0.05 - FACING_MIN_MARGIN - 0.01, now=2.1)
        self.assertEqual(f2, "left")

    def test_immediate_high_confidence_flips_in_one_frame(self):
        loc = self._make_locator()
        f, _, locked = loc._arbitrate_facing(
            FACING_IMMEDIATE_SCORE + 0.05,
            FACING_IMMEDIATE_SCORE + 0.05 - FACING_IMMEDIATE_MARGIN - 0.02,
            now=3.0,
        )
        self.assertEqual(f, "left")
        self.assertFalse(locked)

    def test_attack_lock_freezes_facing(self):
        loc = self._make_locator()
        loc.lock_facing_during_attack("right", duration_sec=0.45, now=5.0)
        # 锁期内哪怕高置信反向也不翻
        f1, _, locked1 = loc._arbitrate_facing(0.95, 0.10, now=5.20)
        self.assertEqual(f1, "right")
        self.assertTrue(locked1)
        # 解锁后恢复高置信瞬切
        f2, _, locked2 = loc._arbitrate_facing(0.95, 0.10, now=5.50)
        self.assertEqual(f2, "left")
        self.assertFalse(locked2)

    def test_grind_bot_adopt_visual_facing_respects_attack_lock_and_immediate_flip(self):
        from src.engine.grind_bot import GrindBot, Snapshot

        bot = GrindBot.__new__(GrindBot)
        bot.cfg = {"visual_facing_confirm": 3}
        bot.facing = "right"
        bot.dbg = {}
        bot.log = lambda *a, **k: None
        bot._vf_streak = 0
        bot._facing_lock_until = 0.0
        bot._chase = None

        # 攻击锁期内不翻转
        bot._lock_visual_facing("right", duration_sec=0.45, now=10.0)
        snap = Snapshot(ts=10.1, visual_facing="left", visual_facing_conf=0.88, visual_facing_margin=0.25)
        bot._adopt_visual_facing(snap, now=10.1)
        self.assertEqual(bot.facing, "right")

        # 锁期结束后高置信大差值单次直接翻转
        bot._adopt_visual_facing(snap, now=10.5)
        self.assertEqual(bot.facing, "left")


if __name__ == "__main__":
    unittest.main()
