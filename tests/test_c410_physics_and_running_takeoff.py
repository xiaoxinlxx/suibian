"""C-410 客户端原版物理模型 + 窄窗行进间起跳 + 过顶点早停 + 下跳避绳顶单元测试。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from src.engine.jump_model import (
    PHYS,
    air_step,
    peak_time,
    stop_distance,
    walk_accel,
    walk_decel,
    walk_distance,
)
from src.engine.path_fsm import PathFSM


class _FakeDrv:
    def __init__(self) -> None:
        self.events = []

    def key_down(self, k: str) -> None:
        self.events.append(("down", k))

    def key_up(self, k: str) -> None:
        self.events.append(("up", k))

    def release_all_keys(self) -> None:
        self.events.append(("release_all", ""))


class _FakeNode:
    def __init__(self, nid: int, x_min: float, x_max: float, y: float) -> None:
        self.id = nid
        self.x_min = float(x_min)
        self.x_max = float(x_max)
        self.y = float(y)
        self.center_x = 0.5 * (self.x_min + self.x_max)

    def surface_y_at(self, _x: float) -> float:
        return self.y


class TestC410PhysicsAndRunningTakeoff(unittest.TestCase):
    def test_client_physics_formulas(self) -> None:
        self.assertAlmostEqual(walk_accel(PHYS), 1400.0, places=3)
        self.assertAlmostEqual(walk_decel(PHYS), 800.0, places=3)
        # t_acc = 125 / 1400 = 0.0892857s -> d_acc = 0.5 * 1400 * t_acc^2 = 5.580357
        t_acc = 125.0 / 1400.0
        self.assertAlmostEqual(walk_distance(t_acc, PHYS), 0.5 * 1400.0 * t_acc * t_acc, places=4)
        self.assertAlmostEqual(
            walk_distance(t_acc + 1.0, PHYS),
            0.5 * 1400.0 * t_acc * t_acc + 125.0,
            places=4,
        )
        # stop_distance(125) = 125^2 / 1600 = 9.765625
        self.assertAlmostEqual(stop_distance(125.0, PHYS), 125.0 ** 2 / 1600.0, places=5)
        # air_step: 松键 floatCoefficient=0.01 -> 空气阻力仅 1 px/s²，0.1s 速度几乎不变
        x1, y1, vx1, vy1 = air_step(0.0, 0.0, 125.0, -555.0, 0, 0.1, PHYS)
        self.assertAlmostEqual(vx1, 124.9, places=3)
        self.assertGreater(x1, 12.4)
        self.assertAlmostEqual(vy1, -355.0, places=3)
        self.assertLess(y1, 0.0)

    def test_down_jump_avoids_rope_top_and_shrinks_inward(self) -> None:
        src = _FakeNode(1, 100.0, 500.0, 200.0)
        dst = _FakeNode(2, 100.0, 500.0, 320.0)
        rope = SimpleNamespace(x=250.0, y1=180.0, y2=320.0)
        graph = SimpleNamespace(nodes={1: src, 2: dst}, ladder_ropes={1: rope})
        rc = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", feet_offset_world=38.0)
        fsm = PathFSM(graph, rc, lambda: (250.0, 162.0))
        edge = SimpleNamespace(
            from_id=1, to_id=2, action="DOWN_JUMP",
            takeoff_x=250.0, trigger_x=250.0, ladder_id=None,
        )
        tx = fsm._select_down_jump_x(edge, 250.0)
        self.assertGreaterEqual(abs(tx - 250.0), 30.0)
        # 内缩 min(60, 400/4=100) = 60 -> [160, 440]
        self.assertGreaterEqual(tx, 160.0)
        self.assertLessEqual(tx, 440.0)

    def test_narrow_window_running_takeoff_triggers_jump(self) -> None:
        src = _FakeNode(1, 0.0, 300.0, 200.0)
        dst = _FakeNode(2, 340.0, 460.0, 200.0)
        graph = SimpleNamespace(nodes={1: src, 2: dst}, ladder_ropes={})
        rc = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", feet_offset_world=38.0)
        pos = [210.0, 162.0]
        fsm = PathFSM(graph, rc, lambda: tuple(pos))
        fsm._world = lambda: tuple(pos)
        edge = SimpleNamespace(
            from_id=1, to_id=2, action="JUMP_RIGHT",
            takeoff_x=275.0, trigger_x=275.0,
            takeoff_x_range=(270.0, 280.0),  # 10px < 16px 窄窗口
            landing_x=380.0, ladder_id=None,
        )
        fsm.path = [edge]
        fsm._next_edge(10.0)
        self.assertTrue(fsm._runup_active)
        # 退到助跑点并停稳
        pos[0] = fsm._runup_start_x
        fsm._tick_walk(10.1)
        self.assertEqual(fsm._runup_stage, "still")
        fsm._tick_walk(10.30)
        self.assertEqual(fsm._runup_stage, "sprint")
        # 冲刺到预测值命中 [270, 280] -> 直接切 JUMP stage 2/3 并按下 jump
        pos[0] = 268.0
        rc.drv.events.clear()
        fsm._tick_walk(10.50)
        self.assertEqual(fsm.state, "JUMP")
        self.assertIn(("down", "alt"), rc.drv.events)

    def test_post_apex_fallback_early_stop(self) -> None:
        src = _FakeNode(1, 0.0, 300.0, 200.0)
        dst = _FakeNode(2, 350.0, 500.0, 200.0)
        graph = SimpleNamespace(nodes={1: src, 2: dst}, ladder_ropes={})
        rc = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", feet_offset_world=38.0,
                             platform_of=lambda _w, **_kw: 1)
        pos = [280.0, 162.0]
        fsm = PathFSM(graph, rc, lambda: tuple(pos))
        fsm._world = lambda: tuple(pos)
        edge = SimpleNamespace(from_id=1, to_id=2, action="JUMP_RIGHT", takeoff_x=280.0, trigger_x=280.0, ladder_id=None)
        fsm.edge = edge
        fsm.state = "JUMP"
        fsm._jump_stage = 4
        fsm._jump_aim = "right"
        fsm._jump_pressed_at = 10.0
        fsm._jump_y0 = 162.0
        fsm._jump_y_lo = 100.0
        fsm._jump_y_hi = 162.0
        fsm._jump_at = 12.0  # 本应继续死按方向键
        t_after = 10.0 + 0.05 + peak_time(PHYS) + 0.10
        fsm._tick_jump(t_after)
        self.assertEqual(fsm.state, "VERIFY")
        self.assertIn(("up", "right"), rc.drv.events)

    def test_narrow_window_runup_aborts_on_platform_departure(self) -> None:
        src = _FakeNode(1, 0.0, 300.0, 200.0)
        dst = _FakeNode(2, 340.0, 460.0, 200.0)
        graph = SimpleNamespace(nodes={1: src, 2: dst}, ladder_ropes={})
        cur_pid = [1]
        rc = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", feet_offset_world=38.0,
                             platform_of=lambda _w, **_kw: cur_pid[0])
        pos = [260.0, 162.0]
        fsm = PathFSM(graph, rc, lambda: tuple(pos))
        fsm._world = lambda: tuple(pos)
        edge = SimpleNamespace(
            from_id=1, to_id=2, action="JUMP_RIGHT",
            takeoff_x=275.0, trigger_x=275.0,
            takeoff_x_range=(270.0, 280.0),
            landing_x=380.0, ladder_id=None,
        )
        fsm.path = [edge]
        fsm._next_edge(10.0)
        self.assertTrue(fsm._runup_active)
        self.assertEqual(fsm._runup_stage, "retreat")
        # 偏离源平台（如从 #4 掉回 #2）→ 立刻松键并中止窄窗助跑
        cur_pid[0] = 2
        fsm._tick_walk(10.1)
        self.assertFalse(fsm._runup_active)
        self.assertEqual(fsm._runup_stage, "")
        self.assertNotEqual(fsm.state, "JUMP")

    def test_narrow_window_retreat_stops_before_back_cliff(self) -> None:
        # 模拟 100040000 4->5 窄台 P#4=[-1153,-1028]
        src = _FakeNode(4, -1153.0, -1028.0, 1987.0)
        dst = _FakeNode(5, -1039.0, -528.0, 1937.0)
        graph = SimpleNamespace(nodes={4: src, 5: dst}, ladder_ropes={})
        rc = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", feet_offset_world=58.0,
                             platform_of=lambda _w, **_kw: 4)
        pos = [-1095.0, 1929.0]
        fsm = PathFSM(graph, rc, lambda: tuple(pos))
        fsm._world = lambda: tuple(pos)
        edge = SimpleNamespace(
            from_id=4, to_id=5, action="JUMP_RIGHT",
            takeoff_x=-1043.3, trigger_x=-1043.0,
            takeoff_x_range=(-1048.1, -1037.3),
            landing_x=-991.9, ladder_id=None,
        )
        fsm.path = [edge]
        fsm._next_edge(10.0)
        self.assertTrue(fsm._runup_active)
        self.assertGreaterEqual(fsm._runup_start_x, src.x_min + 30.0)
        pos[0] = -1126.0  # 距左沿 27px < 28px
        fsm._tick_walk(10.1)
        self.assertEqual(fsm._runup_stage, "still")

    def test_narrow_window_sprint_accounts_for_obs_lag(self) -> None:
        src = _FakeNode(7, 575.0, 1110.0, 1616.0)
        dst = _FakeNode(11, -616.0, 805.0, 1582.0)
        graph = SimpleNamespace(nodes={7: src, 11: dst}, ladder_ropes={})
        rc = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", feet_offset_world=58.0,
                             platform_of=lambda _w, **_kw: 7)
        pos = [855.0, 1558.0]
        fsm = PathFSM(graph, rc, lambda: tuple(pos))
        fsm._world = lambda: tuple(pos)
        edge = SimpleNamespace(
            from_id=7, to_id=11, action="JUMP_LEFT",
            takeoff_x=839.7, trigger_x=840.0,
            takeoff_x_range=(833.3, 843.9),
            landing_x=780.0, ladder_id=None,
        )
        fsm.path = [edge]
        fsm._next_edge(10.0)
        fsm._runup_stage = "sprint"
        fsm._runup_sprint_at = 10.0
        # 16px 量化使 vis_wx 仍滞留在 855.0，但经过 0.14s 冲刺 + WALK_OBS_LAG 补偿后应在窗口内提前触发
        rc.drv.events.clear()
        fsm._tick_walk(10.14)
        self.assertEqual(fsm.state, "JUMP")
        self.assertIn(("down", "alt"), rc.drv.events)

    def test_jump_up_centers_on_narrow_target_platform(self) -> None:
        # 复现 100000006 1->2：窄目标台 P#2=[-849,-771] 宽 78px，原 tx=-830 贴左沿易踏空
        src = _FakeNode(1, -1209.0, -411.0, 215.0)
        dst = _FakeNode(2, -849.0, -771.0, 155.0)
        graph = SimpleNamespace(nodes={1: src, 2: dst}, ladder_ropes={})
        rc = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", feet_offset_world=58.0,
                             platform_of=lambda _w, **_kw: 1)
        fsm = PathFSM(graph, rc, lambda: (-850.0, 157.0))
        fsm._world = lambda: (-850.0, 157.0)
        edge = SimpleNamespace(
            from_id=1, to_id=2, action="JUMP_UP",
            takeoff_x=-829.5, trigger_x=-830.0,
            trigger_x_range=(-841.0, -818.0),
            landing_x=-829.5, ladder_id=None,
        )
        fsm.path = [edge]
        fsm._next_edge(10.0)
        self.assertAlmostEqual(fsm._walk_target, -810.0, places=1)


if __name__ == "__main__":
    unittest.main()
