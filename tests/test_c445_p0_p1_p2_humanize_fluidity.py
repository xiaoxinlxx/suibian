"""test_c445_p0_p1_p2_humanize_fluidity.py - P0(C-445) / P1(C-446) / P2(C-447) 回归测试。"""
from __future__ import annotations

import math
import random
import time
import unittest

from src.core.humanize import Humanizer, RhythmDrift, bounded_offset, lognormal, trunc_gauss
from src.core.key_scheduler import KeyScheduler
from src.engine.combat_fluidity import CoastModel, choose_symmetric_aoe_facing
from src.engine.micro_break import MicroBreakCfg, MicroBreakScheduler
from src.social.idle_mouse import IdleMouse, IdleMouseCfg


class _FakeDriver:
    def __init__(self) -> None:
        self.events = []
        self.moves = []

    def key_down(self, key: str) -> None:
        self.events.append((time.perf_counter(), "down", key))

    def key_up(self, key: str) -> None:
        self.events.append((time.perf_counter(), "up", key))

    def mouse_move(self, dx: int, dy: int) -> None:
        self.moves.append((int(dx), int(dy)))


class TestP0HumanizeAndKeyScheduler(unittest.TestCase):
    def test_soft_tail_eliminates_hard_boundary_spikes(self) -> None:
        rng = random.Random(42)
        samples = [trunc_gauss(100.0, 45.0, 50.0, 150.0, rng=rng) for _ in range(2000)]
        self.assertTrue(all(50.0 <= x <= 150.0 for x in samples))
        at_bounds = sum(1 for x in samples if x == 50.0 or x == 150.0)
        self.assertLess(at_bounds, 5, f"硬截断边界尖峰残留过多: {at_bounds}")

        log_samples = [lognormal(0.5, 0.9, 0.2, 0.9, rng=rng) for _ in range(2000)]
        self.assertTrue(all(0.2 <= x <= 0.9 for x in log_samples))
        at_log_bounds = sum(1 for x in log_samples if x == 0.2 or x == 0.9)
        self.assertLess(at_log_bounds, 5)

        off_samples = [bounded_offset(0.0, 30.0, -10.0, 10.0, rng=rng) for _ in range(500)]
        self.assertTrue(all(-10.0 <= x <= 10.0 for x in off_samples))

    def test_rhythm_drift_fatigue_recovery_and_attack_cap(self) -> None:
        t = [1000.0]
        rd = RhythmDrift(rng=random.Random(7), clock=lambda: t[0])
        s0 = rd.update(t[0])
        self.assertGreaterEqual(s0, 0.95)
        self.assertLessEqual(s0, 1.32)

        # 连续挂机 40 分钟后疲劳上升，且攻速/反应漂移受 0.4× 封顶
        t[0] += 2400.0
        s_tired = rd.update(t[0])
        a_tired = rd.attack_scale
        self.assertGreater(s_tired, 1.0)
        self.assertLessEqual(abs(a_tired - 1.0), abs(s_tired - 1.0) * 0.45 + 1e-6)

        # 休息 120s 后疲劳明显回落
        rd.note_rest(120.0)
        s_after = rd.scale
        self.assertLess(s_after, s_tired)

        # Humanizer 转发 note_rest 不报错且保持输出在合法范围
        h = Humanizer(seed=11)
        h.note_rest(30.0)
        self.assertGreater(h.dwell(), 0.0)
        self.assertGreater(h.reaction(), 0.0)
        self.assertGreater(h.attack_interval(0.65), 0.0)

    def test_key_scheduler_release_soft_staggered_and_activity_ts(self) -> None:
        drv = _FakeDriver()
        sched = KeyScheduler(
            drv,
            enabled=True,
            min_pulse_ms=10.0,
            min_repress_ms=10.0,
            pulse_range_ms=(10.0, 12.0),
            repress_range_ms=(10.0, 12.0),
            rng=random.Random(3),
        )
        try:
            sched.key_down("right")
            sched.key_down("q")
            time.sleep(0.05)
            self.assertGreater(sched.last_move_at, 0.0)
            self.assertGreater(sched.last_skill_at, 0.0)
            self.assertGreater(sched.last_activity_at, 0.0)

            released_cnt = sched.release_soft(stagger_ms=(8.0, 14.0))
            self.assertEqual(released_cnt, 2)
            time.sleep(0.08)

            ups = [(ts, k) for (ts, kind, k) in drv.events if kind == "up"]
            self.assertEqual(len(ups), 2)
            self.assertEqual({k for _, k in ups}, {"right", "q"})
            # 两个键应错峰松开，而不是同一时刻硬砸
            self.assertGreaterEqual(abs(ups[1][0] - ups[0][0]), 0.004)
        finally:
            sched.close()


class TestP1CombatFluidity(unittest.TestCase):
    def test_coast_model_ema_and_flow_walk_release(self) -> None:
        cm = CoastModel(initial_px=24.0, alpha=0.30, rng=random.Random(5))
        cm.note_release(100.0, "right", 10.0)
        # 未到 settle_min 不结算
        self.assertIsNone(cm.observe(115.0, 10.10, moving_key_held=False))
        # 到点结算真实滑行 40px -> EMA = 0.7*24 + 0.3*40 = 28.8
        updated = cm.observe(140.0, 10.30, moving_key_held=False)
        self.assertIsNotNone(updated)
        self.assertAlmostEqual(updated, 28.8, places=3)
        self.assertEqual(cm.samples, 1)

        # 剩余距离 <= coast_px 时应提前松键滑行到位
        self.assertTrue(cm.should_release_flow_walk(200.0, 225.0, "right"))
        self.assertFalse(cm.should_release_flow_walk(200.0, 260.0, "right"))

    def test_symmetric_aoe_facing_cliff_and_suck_bump_protection(self) -> None:
        # 1. 贴左崖且怪在右侧：面向左会把怪往左崖方向拉 → 必须判右向且 urgent=True
        dec_cliff = choose_symmetric_aoe_facing(
            player_x=100.0,
            cur_facing="left",
            mob_dxs=[60.0, 95.0],
            left_margin_px=50.0,
            right_margin_px=400.0,
        )
        self.assertEqual(dec_cliff.facing, "right")
        self.assertTrue(dec_cliff.urgent)

        # 2. 背后有近身怪 (dx=-52)，若面向右会把它往角色方向吸到 -31 撞脸 → 转向左把怪推开
        dec_suck = choose_symmetric_aoe_facing(
            player_x=300.0,
            cur_facing="right",
            mob_dxs=[-52.0],
            left_margin_px=300.0,
            right_margin_px=300.0,
        )
        self.assertEqual(dec_suck.facing, "left")

        # 3. 怪都在右侧远端 130px，面向左可拉入攻击盒中心而非推出射程
        dec_pull = choose_symmetric_aoe_facing(
            player_x=300.0,
            cur_facing="right",
            mob_dxs=[135.0, 140.0],
            left_margin_px=300.0,
            right_margin_px=300.0,
            aoe_reach=150.0,
        )
        self.assertEqual(dec_pull.facing, "left")


class TestP2MicroBreakAndIdleMouse(unittest.TestCase):
    def test_micro_break_wave_aligned_tiered_wake_and_retry(self) -> None:
        t = [0.0]
        cfg = MicroBreakCfg(
            enabled=True,
            short_interval_range=(10.0, 12.0),
            short_duration_range=(4.0, 6.0),
            long_interval_range=(50.0, 55.0),
            long_duration_range=(12.0, 15.0),
        )
        mb = MicroBreakScheduler(cfg, clock=lambda: t[0], rng=random.Random(9))

        # 盒内还有怪时绝不触发
        t[0] = 20.0
        self.assertIsNone(mb.maybe_start(t[0], safe_to_pause=True, box_mobs=2, world_x=200.0, platform_id=6))
        # 清空波次后触发短休
        self.assertEqual(mb.maybe_start(t[0], safe_to_pause=True, box_mobs=0, world_x=200.0, platform_id=6), "short")
        # 远端 1 只怪不唤醒
        sig_far = mb.evaluate_wake(t[0] + 1.0, mob_offsets=[(140.0, 10.0)], world_x=200.0, platform_id=6)
        self.assertFalse(sig_far.should_wake)
        # 贴身怪立即唤醒
        sig_close = mb.evaluate_wake(t[0] + 1.5, mob_offsets=[(40.0, 20.0)], world_x=200.0, platform_id=6)
        self.assertTrue(sig_close.should_wake)
        self.assertEqual(sig_close.reason, "close_mob")
        elapsed = mb.finish(t[0] + 1.5, sig_close.reason)
        self.assertAlmostEqual(elapsed, 1.5, places=3)

        # 长休：忽略普通贴身怪，但换台触发安全唤醒；<3s 秒醒会安排短周期补歇
        t[0] = 80.0
        self.assertEqual(mb.maybe_start(t[0], safe_to_pause=True, box_mobs=0, world_x=200.0, platform_id=6), "long")
        sig_long_close = mb.evaluate_wake(t[0] + 1.0, mob_offsets=[(30.0, 10.0)], world_x=200.0, platform_id=6)
        self.assertFalse(sig_long_close.should_wake)
        sig_plat = mb.evaluate_wake(t[0] + 1.2, mob_offsets=[], world_x=200.0, platform_id=5)
        self.assertTrue(sig_plat.should_wake)
        self.assertEqual(sig_plat.reason, "platform_changed")
        mb.finish(t[0] + 1.2, sig_plat.reason)
        self.assertEqual(mb._retry_count, 1)
        self.assertLessEqual(mb._next_long_at - (t[0] + 1.2), 60.0)

    def test_idle_mouse_comfort_zones_and_no_third_hand_gate(self) -> None:
        t = [0.0]
        drv = _FakeDriver()
        cfg = IdleMouseCfg(enabled=True, interval_range_sec=(5.0, 6.0))
        im = IdleMouse(cfg, clock=lambda: t[0], rng=random.Random(13))
        self.assertIn(len(im.comfort_zones), (2, 3))
        for zx, zy in im.comfort_zones:
            self.assertGreaterEqual(zx, cfg.screen_w * 0.55)
            self.assertLessEqual(zy, cfg.screen_h * 0.70)

        # 到点后无按键时规划并输出相对移动
        t[0] = 10.0
        step1 = im.tick(t[0], drv, allowed=True, right_hand_active=False, left_hand_skill_active=False)
        self.assertIsNotNone(step1)
        self.assertGreater(len(drv.moves), 0)

        # 右手方向键按下立刻硬停并清空剩余轨迹
        im._plan_action("move")
        self.assertGreater(len(im._queue), 0)
        res = im.tick(t[0] + 0.025, drv, allowed=True, right_hand_active=True, left_hand_skill_active=False)
        self.assertIsNone(res)
        self.assertEqual(len(im._queue), 0)
        self.assertGreaterEqual(im.hard_aborts, 1)

        # 左手仅技能键按下时温和截断尾巴并继续收尾
        im._plan_action("move")
        before_len = len(im._queue)
        self.assertGreater(before_len, 4)
        im.tick(t[0] + 0.05, drv, allowed=True, right_hand_active=False, left_hand_skill_active=True)
        self.assertLessEqual(len(im._queue), 3)


if __name__ == "__main__":
    unittest.main()
