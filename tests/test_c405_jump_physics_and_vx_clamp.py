"""C-405 回归测试（源自 101030111 军营2 实机跳台日志 grind_20261222_204720.log）：
1. `_jump_physics()` 透传 `graph.character_jump_pct / character_speed_pct`，
   使 `_feasible_geom()` 与 `_jump_reach_ok()` 不再硬编码 100% 跳跃力（忽略 112%）；
2. `_note_wx()` 对瞬时速度做 ±220px/s 物理限幅，杜绝 scrolled 小地图 16px 量化
   在 dt=0.03s 时产生 -576/+484px/s 假速度误触发反向刹车与延后起跳；
3. `_scaled_air_sec()` 对跨平台 `JUMP_LEFT/RIGHT` 保持足够空中推进时长（避免仅按 75ms 落空）。
"""
import unittest
from types import SimpleNamespace

from src.engine.path_fsm import PathFSM


class PathJumpPhysicsAndVxClampTest(unittest.TestCase):
    def _make_fsm(self, *, jp: float = 1.12, sp: float = 1.05) -> PathFSM:
        fsm = PathFSM.__new__(PathFSM)
        fsm.graph = SimpleNamespace(
            character_jump_pct=jp,
            character_speed_pct=sp,
            nodes={
                10: SimpleNamespace(id=10, x_min=200, x_max=400, y=-474, surface_y_at=lambda x: -474.0),
                11: SimpleNamespace(id=11, x_min=146, x_max=218, y=-560, surface_y_at=lambda x: -560.0),
            },
        )
        fsm.rc = SimpleNamespace()
        fsm.edge = SimpleNamespace(
            from_id=10, to_id=11, action="JUMP_UP",
            takeoff_x=210.0, trigger_x=210.0, landing_x=200.0,
        )
        fsm._wx_vx = None
        fsm._wx_vx_at = None
        fsm._wx_last = None
        return fsm

    def test_jump_reach_ok_uses_graph_jump_power_pct(self):
        # 高差 86px：100% 跳跃顶点 77px 不可达，112% 跳跃顶点 96.6px 可达
        fsm_112 = self._make_fsm(jp=1.12, sp=1.05)
        ok_112, _ = fsm_112._jump_reach_ok((210.0, -512.0))
        self.assertTrue(ok_112)

        fsm_100 = self._make_fsm(jp=1.0, sp=1.0)
        ok_100, why = fsm_100._jump_reach_ok((210.0, -512.0))
        self.assertFalse(ok_100)
        self.assertIn("77px", why)

    def test_note_wx_clamps_quantization_velocity_spikes(self):
        fsm = self._make_fsm()
        fsm._note_wx(10.00, 240.0)
        # scrolled 小地图 1 格 16px / 0.035s = 457px/s，应被限幅到 220px/s（避免 float64 10.03-10.00 < 0.03）
        fsm._note_wx(10.035, 256.0)
        self.assertIsNotNone(fsm._wx_vx)
        self.assertLessEqual(abs(fsm._wx_vx), 220.0)
        fsm._note_wx(10.07, 224.0)  # -914px/s 跳变
        self.assertLessEqual(abs(fsm._wx_vx), 220.0)

    def test_scaled_air_sec_keeps_cross_platform_gap_momentum(self):
        fsm = self._make_fsm(jp=1.12, sp=1.05)
        fsm.graph.nodes[11] = SimpleNamespace(id=11, x_min=146, x_max=218, y=-529, surface_y_at=lambda x: -529.0)
        fsm.graph.nodes[12] = SimpleNamespace(id=12, x_min=86, x_max=147, y=-587, surface_y_at=lambda x: -587.0)
        fsm.edge = SimpleNamespace(
            from_id=11, to_id=12, action="JUMP_LEFT",
            takeoff_x=156.0, trigger_x=156.0, landing_x=93.0,
        )
        fsm._jump_takeoff_wx = 156.0
        air = fsm._scaled_air_sec()
        # C-405b：landing_x=93 距左沿 86 仅 7px(<18px)，回退至 #12 中心 116.5 → dx=39.5px
        # walk_speed=131.25px/s → t_need=0.301s - JUMP_HOLD(0.085s) ≈ 0.216s（防飞过窄台左沿掉回 #7）
        self.assertGreaterEqual(air, 0.18)
        self.assertLessEqual(air, 0.26)

    def test_scaled_air_sec_preserves_safe_landing_x_for_12_to_13(self):
        fsm = self._make_fsm(jp=1.12, sp=1.05)
        fsm.graph.nodes[12] = SimpleNamespace(id=12, x_min=86, x_max=147, y=-587, surface_y_at=lambda x: -587.0)
        fsm.graph.nodes[13] = SimpleNamespace(id=13, x_min=16, x_max=74, y=-642, surface_y_at=lambda x: -642.0)
        fsm.edge = SimpleNamespace(
            from_id=12, to_id=13, action="JUMP_LEFT",
            takeoff_x=108.0, trigger_x=108.0, landing_x=45.0,
        )
        fsm._jump_takeoff_wx = 108.0
        air = fsm._scaled_air_sec()
        # landing_x=45 恰为 #13 中心且距两端 >=29px，保持 dx=63px → ≈0.395s
        self.assertGreaterEqual(air, 0.35)
        self.assertLessEqual(air, 0.42)

    def test_clamp_takeoff_does_not_push_jump_up_outside_target_platform(self):
        # C-406：军营2 10→11：#10=[171,419], #11=[146,218], takeoff_x=194
        # 旧逻辑 lo=171+50=221 > #11.x_max=218，导致连续 17 次在 #11 右侧空地原地跳空。
        fsm = self._make_fsm()
        fsm.graph.nodes[10] = SimpleNamespace(id=10, x_min=171, x_max=419, y=-474, surface_y_at=lambda x: -474.0)
        fsm.graph.nodes[11] = SimpleNamespace(id=11, x_min=146, x_max=218, y=-529, surface_y_at=lambda x: -529.0)
        fsm.edge = SimpleNamespace(
            from_id=10, to_id=11, action="JUMP_UP",
            takeoff_x=194.0, trigger_x=194.0, landing_x=194.0,
        )
        tx = fsm._clamp_takeoff(194.0, 10)
        self.assertAlmostEqual(tx, 194.0, places=1)
        self.assertLess(tx, 218.0)


if __name__ == "__main__":
    unittest.main()
