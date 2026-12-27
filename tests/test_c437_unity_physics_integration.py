"""C-437 单元测试：Unity 实际端 Physics.wzjson 常量对齐与 PathFSM / ClimbSession 全链路接入。"""
from __future__ import annotations

import json
import os
import unittest

from src.engine.climb_fsm import ClimbCfg, ClimbSession
from src.engine.jump_model import (
    PHYS,
    air_step,
    brake_hold_time,
    physics_for,
    rope_runup_for_offset,
    simulate_jump,
    stop_distance,
    walk_distance,
    walk_time_for_distance,
)


class _DummyGraph:
    def __init__(self, speed_pct: float = 1.0, jump_pct: float = 1.0):
        self.character_speed_pct = speed_pct
        self.character_jump_pct = jump_pct
        self.cross_map_portals = ()
        self.nodes = {}


class _DummyRc:
    def __init__(self, speed_pct: float = 1.0, jump_pct: float = 1.0):
        self.graph = _DummyGraph(speed_pct=speed_pct, jump_pct=jump_pct)
        self.drv = None


class TestUnityPhysicsIntegration(unittest.TestCase):
    def test_phys_matches_extracted_unity_physics_json(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "assets", "unity_physics.json")
        if not os.path.isfile(path):
            self.skipTest("assets/unity_physics.json 不存在")
        with open(path, "r", encoding="utf-8") as f:
            vals = (json.load(f) or {}).get("values") or {}
        self.assertAlmostEqual(PHYS.walk_force, float(vals["walkForce"]))
        self.assertAlmostEqual(PHYS.walk_speed, float(vals["walkSpeed"]))
        self.assertAlmostEqual(PHYS.walk_drag, float(vals["walkDrag"]))
        self.assertAlmostEqual(PHYS.float_drag1, float(vals["floatDrag1"]))
        self.assertAlmostEqual(PHYS.float_drag, float(vals["floatDrag2"]))
        self.assertAlmostEqual(PHYS.float_coefficient, float(vals["floatCoefficient"]))
        self.assertAlmostEqual(PHYS.gravity, float(vals["gravityAcc"]))
        self.assertAlmostEqual(PHYS.terminal_fall, float(vals["fallSpeed"]))
        self.assertAlmostEqual(abs(PHYS.jump_vy0), float(vals["jumpSpeed"]))
        self.assertAlmostEqual(PHYS.slip_force, float(vals["slipForce"]))
        self.assertAlmostEqual(PHYS.slip_speed, float(vals["slipSpeed"]))
        self.assertAlmostEqual(PHYS.min_friction, float(vals["minFriction"]))
        self.assertAlmostEqual(PHYS.max_friction, float(vals["maxFriction"]))

    def test_walk_time_is_inverse_of_walk_distance(self):
        for sp in (100.0, 120.0, 140.0):
            p = physics_for(speed_pct=sp)
            for t in (0.04, 0.08, 0.15, 0.30, 0.60):
                d = walk_distance(t, p)
                t_back = walk_time_for_distance(d, p)
                self.assertAlmostEqual(t_back, t, places=4)

    def test_brake_hold_time_and_stop_distance(self):
        # 125 px/s @ fs=1.0: walk_accel=1400, walk_decel=800 -> brake=125/2200 ≈ 0.0568s
        self.assertAlmostEqual(brake_hold_time(125.0, PHYS), 125.0 / 2200.0, places=5)
        self.assertAlmostEqual(stop_distance(125.0, PHYS), (125.0 ** 2) / 1600.0, places=4)

    def test_air_step_uses_float_drag1_above_walk_speed(self):
        _, _, vx_hi, _ = air_step(0.0, 0.0, 200.0, -555.0, 0, 0.1, PHYS)
        _, _, vx_lo, _ = air_step(0.0, 0.0, 100.0, -555.0, 0, 0.1, PHYS)
        # 超速段 (floatDrag1=100000 -> ad=10 px/s^2) 减速明显快于常规段 (floatDrag2=10000 -> ad=1 px/s^2)
        self.assertGreater(200.0 - vx_hi, (100.0 - vx_lo) * 5.0)
        traj = simulate_jump(0.0, 0.0, 125.0, p=PHYS, dt=0.016, max_t=0.6)
        self.assertTrue(len(traj) > 30)
        self.assertLess(min(pt[2] for pt in traj), -70.0)

    def test_climb_tiered_approach_scales_with_speed_and_preserves_100pct_baseline(self):
        sess_100 = ClimbSession(_DummyRc(speed_pct=1.0, jump_pct=1.0), ClimbCfg())
        p100 = sess_100.plan_tiered_approach(420.0, 500.0, 200.0, 800.0)
        self.assertEqual(p100["tier"], "wide")
        self.assertAlmostEqual(p100["runup_sec"], 0.25, places=3)

        sess_140 = ClimbSession(_DummyRc(speed_pct=1.4, jump_pct=1.0), ClimbCfg())
        p140 = sess_140.plan_tiered_approach(420.0, 500.0, 200.0, 800.0)
        self.assertEqual(p140["tier"], "wide")
        # 140% 移速下物理反算的助跑时长应明显短于 100% 移速
        self.assertLess(p140["runup_sec"], p100["runup_sec"])
        self.assertGreaterEqual(p140["runup_sec"], 0.08)

        # 高移速下台外绳截断时长也应按 walk_time_for_distance 收紧，防止越崖
        _, r100 = sess_100._clamp_off_platform_runup(820.0, 0.35, "left", 734.0, 787.0, 923.0, 807.0, 903.0)
        _, r140 = sess_140._clamp_off_platform_runup(820.0, 0.35, "left", 734.0, 787.0, 923.0, 807.0, 903.0)
        self.assertLess(r140, r100)


if __name__ == "__main__":
    unittest.main()
