"""C-411 阶梯惩罚 + 120s TTL + 击退免罚 + 防吞松键 _resync_key 单元测试。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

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


class TestC411PenaltyTTLAndResync(unittest.TestCase):
    def _make_fsm(self, pos=None):
        src = _FakeNode(1, 0.0, 500.0, 200.0)
        dst = _FakeNode(2, 0.0, 500.0, 120.0)
        graph = SimpleNamespace(nodes={1: src, 2: dst}, ladder_ropes={})
        rc = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", feet_offset_world=38.0)
        p = [100.0, 162.0] if pos is None else pos
        fsm = PathFSM(graph, rc, lambda: tuple(p))
        fsm._feasible = lambda _e: True
        fsm._is_only_route = lambda _e: False
        fsm._is_main_rope = lambda _e: False
        fsm._layer_switch_penalty = lambda _e: 0.0
        return fsm, rc, p

    def test_stepped_penalty_and_ttl_expiry(self) -> None:
        fsm, _rc, _pos = self._make_fsm()
        edge = SimpleNamespace(from_id=1, to_id=2, action="JUMP_UP", ladder_id=None)
        fsm.edge = edge
        key = fsm._edge_key(edge)

        fsm._fail_edge(10.0, "fail1")
        self.assertAlmostEqual(fsm.edge_penalty(edge, now=11.0), 5.0, places=2)
        fsm._fail_edge(12.0, "fail2")
        self.assertAlmostEqual(fsm.edge_penalty(edge, now=13.0), 15.0, places=2)
        fsm._fail_edge(14.0, "fail3")
        self.assertAlmostEqual(fsm.edge_penalty(edge, now=15.0), 30.0, places=2)
        fsm._fail_edge(16.0, "fail4")
        self.assertIn(key, fsm._blocked)
        self.assertGreaterEqual(fsm.edge_penalty(edge, now=20.0), fsm.FAIL_PENALTY_MAX)

        # 超过 120s TTL 后自动过期清零并解除拉黑
        self.assertAlmostEqual(fsm.edge_penalty(edge, now=140.0), 0.0, places=2)
        self.assertNotIn(key, fsm._blocked)
        self.assertEqual(fsm._fails.get(key, 0), 0)

    def test_knockback_exempts_penalty(self) -> None:
        fsm, _rc, _pos = self._make_fsm()
        edge = SimpleNamespace(from_id=1, to_id=2, action="JUMP_UP", ladder_id=None)
        fsm.edge = edge
        key = fsm._edge_key(edge)
        fsm._edge_reached_target = True
        fsm._fail_edge(10.0, "跌落", knocked_back=True)
        self.assertEqual(fsm._fails.get(key, 0), 0)
        self.assertNotIn(key, fsm._blocked)
        self.assertEqual(fsm.stats.failures.get("knocked_back"), 1)
        self.assertAlmostEqual(fsm.edge_penalty(edge, now=11.0), 0.0, places=2)

    def test_resync_key_triggers_after_1_2s_stall(self) -> None:
        fsm, rc, pos = self._make_fsm([100.0, 162.0])
        edge = SimpleNamespace(from_id=1, to_id=2, action="JUMP_UP", takeoff_x=400.0, trigger_x=400.0, ladder_id=None)
        fsm.path = [edge]
        fsm._next_edge(10.0)
        fsm._walk_grace_until = 10.0
        # 模拟一次 wall_pull 已执行过或持续卡死场景 → >1.2s 触发 _resync_key 反方向轻点 50ms
        fsm._wall_pull_done_dir = "right"
        # 按住 right 且位置几乎不变持续 > 1.2s
        fsm._tick_walk(10.0)
        self.assertEqual(fsm._walk_dir, "right")
        pos[0] = 102.0  # Δx=2 < 6px
        fsm._tick_walk(10.6)
        self.assertEqual(fsm._walk_mode, "drive")
        rc.drv.events.clear()
        fsm._tick_walk(11.35)
        self.assertEqual(fsm._walk_mode, "resync")
        self.assertIn(("down", "left"), rc.drv.events)
        # 50ms 后松开反向键并回到 drive
        fsm._tick_walk(11.42)
        self.assertIn(("up", "left"), rc.drv.events)
        self.assertEqual(fsm._walk_mode, "drive")

    def test_knockback_exempt_capped_and_apex_graze_not_target(self) -> None:
        fsm, _rc, pos = self._make_fsm([100.0, 162.0])
        edge = SimpleNamespace(from_id=1, to_id=2, action="JUMP_UP", ladder_id=None)
        fsm.edge = edge
        key = fsm._edge_key(edge)

        # 1) 连续免罚最多 MAX_KB_EXEMPT_STREAK(2) 次，第 3 次必须正常计罚 5.0s
        fsm._fail_edge(10.0, "kb1", knocked_back=True)
        self.assertEqual(fsm._fails.get(key, 0), 0)
        fsm._fail_edge(11.0, "kb2", knocked_back=True)
        self.assertEqual(fsm._fails.get(key, 0), 0)
        fsm._fail_edge(12.0, "kb3", knocked_back=True)
        self.assertEqual(fsm._fails.get(key, 0), 1)
        self.assertAlmostEqual(fsm.edge_penalty(edge, now=13.0), 5.0, places=2)

        # 2) stage 4 空中擦过目标平台判定带，不得误置 _edge_reached_target = True
        fsm._edge_reached_target = False
        fsm.state = "JUMP"
        fsm._jump_stage = 4
        fsm._jump_pressed_at = 20.0
        fsm._jump_y0 = 162.0
        fsm._jump_y_lo = 90.0
        fsm._jump_y_hi = 162.0
        fsm._jump_at = 25.0
        fsm.rc.platform_of = lambda _w, **_kw: 2
        fsm._world = lambda: (100.0, 110.0)
        fsm._tick_jump(20.15)
        self.assertFalse(fsm._edge_reached_target)


if __name__ == "__main__":
    unittest.main()
