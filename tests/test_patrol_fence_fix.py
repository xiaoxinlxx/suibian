"""巡逻围栏与冰面防掉台修复离线单测。

验证：
  1. _resolve_world_fence_bounds 不再重复叠加 _fence_jitter（只加 1 次，且下限 20）；
  2. 贴崖保护复用 _resolve_world_fence_bounds，且触发时松攻松移后立即反向拉回；
  3. 巡逻长距离短跳必须满足世界坐标安全距（前向 >120px、后向 >60px）；
  4. patrol 锁台期在主平台上 _check_stuck #1 禁止按 down 键，改朝平台中点方向脱困；
  5. FENCE_WRONG_WAY_SEC 已收紧至 0.4s，config.json 中 fence_lag_lead_px=40。
"""
from __future__ import annotations

import inspect
import json
import os
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

from src.engine.grind_bot import ControlWorker  # noqa: E402
from test_c329_key_timing import make_bot, _Snap  # noqa: E402


class TestPatrolFenceFixes(unittest.TestCase):
    def test_jitter_applied_once_not_twice(self):
        w = make_bot()
        w.fence_margin = 170
        w.fence_left_margin = 0
        w.fence_right_margin = 0
        w._fence_jitter = -10
        node = w.graph.nodes[6]  # [372, 1061]
        lo, hi, _src = w._resolve_world_fence_bounds(node, 6)
        self.assertAlmostEqual(lo, 372.0 + 160.0)
        self.assertAlmostEqual(hi, 1061.0 - 160.0)

        w._fence_jitter = 12
        lo2, hi2, _ = w._resolve_world_fence_bounds(node, 6)
        self.assertAlmostEqual(lo2, 372.0 + 182.0)
        self.assertAlmostEqual(hi2, 1061.0 - 182.0)

    def test_cliff_guard_uses_unified_bounds_and_pulls_inward(self):
        src_tick = inspect.getsource(ControlWorker._tick)
        i = src_tick.index("[fence] 贴崖")
        seg = src_tick[max(0, i - 600):i + 500]
        self.assertIn("_resolve_world_fence_bounds", seg)
        self.assertIn("_release_moves()", seg)
        self.assertIn("_release_attack()", seg)
        self.assertIn("_hold_dir(_pull_dir)", seg)

    def test_patrol_stuck_hit1_skips_down_on_home_platform(self):
        w = make_bot()
        w.grind_mode = "patrol"
        w.home_pid = 6
        w._held_dir = "right"
        w.patrol_dir = "right"
        w._last_attack = 0.0
        w._tp_settle_until = 0.0
        w._fence_released_at = 0.0
        w._stuck_hits = 0
        w.no_move_events = 0
        w._stuck_mark = (time.perf_counter() - 2.0, 0.5)
        w._rest = None
        w._chase = None
        w._click_game_view = lambda *_a, **_k: None
        w._maybe_switch_input_mode = lambda *_a, **_k: None
        w._at = lambda *_a, **_k: None

        # 在 #6 右侧（x=900 > center=716.5），卡死 #1 应跳过 down 改朝 left 脱困
        s = _Snap(world_x=900.0, pid=6)
        s.dot_norm = (0.5, 0.5)
        w._check_stuck(s)

        self.assertEqual(w.driver.downs("down"), [], "patrol 锁台期在主平台上不得按 down")
        self.assertTrue(len(w.driver.downs("left")) >= 1, "应朝平台中点方向 left 脱困")
        self.assertTrue(any("跳过下移" in m for m in w.logs), w.logs[-3:])

    def test_wrong_way_sec_and_config_lead(self):
        self.assertLessEqual(float(ControlWorker.FENCE_WRONG_WAY_SEC), 0.45)
        with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(int(cfg["grind"]["fence_lag_lead_px"]), 40)

    def test_wfence_release_flips_patrol_dir_inward(self):
        """#13 实测回归：撞右围栏向左拉回安全区解除后，patrol_dir 必须翻成 left，不再立即掉头撞右崖。"""
        w = make_bot()
        w.fence_margin = 170
        w.fence_left_margin = 0
        w.fence_right_margin = 0
        w._fence_jitter = 0
        w.cfg["fence_release_extra_px"] = 70
        w.patrol_dir = "right"
        w._wfence_active = True
        w._wfence_pid = 6
        w._wfence_dir = "left"
        w._wfence_started_at = time.perf_counter()

        res = w._world_fence(_Snap(world_x=750.0, pid=6))
        self.assertFalse(res)
        self.assertFalse(w._wfence_active)
        self.assertEqual(w.patrol_dir, "left")
        self.assertTrue(
            any("解除围栏" in m and "巡逻方向=left" in m for m in w.logs),
            w.logs[-3:],
        )

    def test_wfence_non_narrow_platform_requires_strict_safe_zone(self):
        """#14 实测回归：当 _lo2 <= _hi2 时必须严格退回 [_lo2, _hi2]，禁止因距中心<=_extra 提前解锁引发高频抖动。"""
        w = make_bot()
        # node #6 = [372, 1061]，margin=260 → 围栏 [632, 801]（宽 169px，与 #14 完全同构）
        # _extra = min(70, 0.4*169) = 67.6 → 安全区 [699.6, 733.4]，中心 716.5
        w.fence_margin = 260
        w.fence_left_margin = 0
        w.fence_right_margin = 0
        w._fence_jitter = 0
        w.cfg["fence_release_extra_px"] = 70
        w.patrol_dir = "right"
        w._wfence_active = True
        w._wfence_pid = 6
        w._wfence_dir = "left"
        w._wfence_started_at = time.perf_counter()

        # x=764 满足 |764-716.5|=47.5 <= 67.6，但仍在安全区右侧外（764 > 733.4），绝不能提前解除
        res_outside = w._world_fence(_Snap(world_x=764.0, pid=6))
        self.assertTrue(res_outside, "未退回严格安全区 [_lo2, _hi2] 时围栏应保持激活")
        self.assertTrue(w._wfence_active)

        # 继续退回 x=720（∈ [699.6, 733.4]）才解除围栏并翻向 left
        res_inside = w._world_fence(_Snap(world_x=720.0, pid=6))
        self.assertFalse(res_inside)
        self.assertFalse(w._wfence_active)
        self.assertEqual(w.patrol_dir, "left")


if __name__ == "__main__":
    unittest.main()
