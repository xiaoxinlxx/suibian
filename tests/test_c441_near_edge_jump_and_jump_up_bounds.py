"""C-441 回归测试（源自 101000000 魔法密林 #76→#79 实机日志 grind_20261224_210000.log）：
1. 重叠/斜坡台朝紧远崖横跳（#76→#79 JUMP_RIGHT）：
   - `_scaled_air_sec()` 放开 0.22s 硬下限并按远沿余量封顶水平推距，避免空中飞过 `#79` 右沿 `-206`；
   - `_tick_walk()` 从远崖侧逼近起跳点且远沿余量 <68px 时禁用 `_coast_pad` 提前放行并收紧容差到 8px，
     防止在 wx=-252 提早 27px 起跳而物理上必飞出 `-206`；
   - 真正的跨缝跳（如军营2 11→12，x0 在目标台投影外）仍保留 C-406 的 0.22s 保底。
2. `JUMP_UP` 目标台横向投影守卫：
   - `_next_edge()` 将贴边 `takeoff_x` 内缩进目标台安全投影区（#76→#79 保证 `<= -218`）；
   - `_tick_walk()` 与 `_walk_reversal_commit()` 禁止在目标台横向投影外（如 wx=-196/-179 > -206）提前提交 `JUMP_UP`。
"""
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


class TestC441NearEdgeJumpAndJumpUpBounds(unittest.TestCase):
    def _make_76_to_79_fsm(self, pos: list[float], action: str = "JUMP_RIGHT",
                           takeoff_x: float = -279.2, landing_x: float = -230.1) -> PathFSM:
        # 101000000 实机几何：#76=[-324, 68] y=-2939；#79=[-631, -206] y=-3003
        n76 = _FakeNode(76, -324.0, 68.0, -2939.0)
        n79 = _FakeNode(79, -631.0, -206.0, -3003.0)
        graph = SimpleNamespace(
            character_jump_pct=1.0,
            character_speed_pct=1.0,
            nodes={76: n76, 79: n79},
            ladder_ropes={},
            auto_warp_portals=(),
        )
        rc = SimpleNamespace(
            drv=_FakeDrv(),
            jump_key="alt",
            feet_offset_world=58.0,
            platform_of=lambda _w, **_kw: 76,
        )
        fsm = PathFSM(graph, rc, lambda: tuple(pos))
        fsm._world = lambda: tuple(pos)
        edge = SimpleNamespace(
            from_id=76,
            to_id=79,
            action=action,
            takeoff_x=takeoff_x,
            trigger_x=takeoff_x,
            landing_x=landing_x,
            ladder_id=None,
        )
        fsm.path = [edge]
        fsm._next_edge(10.0)
        return fsm

    def test_scaled_air_sec_caps_tight_far_cliff_jump_right(self) -> None:
        pos = [-258.0, -2997.0]
        fsm = self._make_76_to_79_fsm(pos, action="JUMP_RIGHT", takeoff_x=-279.2, landing_x=-230.1)
        fsm._jump_takeoff_wx = -258.0  # 距 #79 右沿 -206 仅 52px，已在 #79 横向投影内
        air = fsm._scaled_air_sec()
        # 旧逻辑被 0.22s 硬下限拉高，新逻辑按 dx=27.9 / 125 - 0.085 ≈ 0.138s 放行
        self.assertLess(air, 0.18)
        self.assertGreaterEqual(air, 0.06)

    def test_scaled_air_sec_preserves_open_gap_022_floor(self) -> None:
        # 军营2 11→12：#11=[146,218], #12=[86,147]，x0=156 在 #12 横向投影外（真正跨缝）
        n11 = _FakeNode(11, 146.0, 218.0, -529.0)
        n12 = _FakeNode(12, 86.0, 147.0, -587.0)
        graph = SimpleNamespace(
            character_jump_pct=1.12,
            character_speed_pct=1.05,
            nodes={11: n11, 12: n12},
            ladder_ropes={},
        )
        rc = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", feet_offset_world=38.0)
        fsm = PathFSM(graph, rc, lambda: (156.0, -567.0))
        fsm.edge = SimpleNamespace(
            from_id=11, to_id=12, action="JUMP_LEFT",
            takeoff_x=156.0, trigger_x=156.0, landing_x=93.0, ladder_id=None,
        )
        fsm._jump_takeoff_wx = 156.0
        air = fsm._scaled_air_sec()
        self.assertGreaterEqual(air, 0.22)
        self.assertLessEqual(air, 0.26)

    def test_walk_does_not_commit_jump_right_early_on_far_cliff_side(self) -> None:
        # 复现实机：向左走向 -279.2，速度 -135px/s，在 wx=-258（距目标 21px、距右沿仅 52px）
        # 不得因 tol(16)+coast_pad(11.4)=27.4px 提前提交 JUMP_RIGHT，必须继续走到 <= -271.2
        pos = [-258.0, -2997.0]
        fsm = self._make_76_to_79_fsm(pos, action="JUMP_RIGHT", takeoff_x=-279.2, landing_x=-230.1)
        fsm._wx_vx = -135.0
        fsm._tick_walk(10.1)
        self.assertEqual(fsm.state, "WALK")

        # 走到 -273.0（|d|=6.2 <= 8.0）后才允许提交 JUMP
        pos[0] = -273.0
        fsm._wx_vx = 0.0
        fsm._tick_walk(10.3)
        self.assertEqual(fsm.state, "JUMP")

    def test_jump_up_clamps_target_inside_dst_and_blocks_outside_commit(self) -> None:
        # 复现实机 Attempt 5：#76→#79 JUMP_UP，若边 takeoff_x 贴近 #79 右沿 -208，
        # _walk_target 应内缩到 <= -218；且角色在 wx=-196/-179（#79 右沿 -206 外）绝不能提交 JUMP_UP。
        pos = [-196.0, -2997.0]
        fsm = self._make_76_to_79_fsm(pos, action="JUMP_UP", takeoff_x=-208.0, landing_x=-208.0)
        self.assertLessEqual(fsm._walk_target, -218.0)

        # 即使把 _walk_target 强设成 -208，在 wx=-196（d=-12 在 16px 容差内，但在 #79 投影外）也必须继续左走
        fsm._walk_target = -208.0
        fsm._tick_walk(10.1)
        self.assertEqual(fsm.state, "WALK")

        # 反转阻尼同样禁止在台外提交
        fsm._walk_reversals = 2
        committed = fsm._walk_reversal_commit(10.2, -12.0, (-196.0, -2997.0), 76, 76, False)
        self.assertFalse(committed)
        self.assertEqual(fsm.state, "WALK")

        # 真正走进 #79 投影安全区（wx=-216 <= -212）后，允许提交 JUMP_UP
        pos[0] = -216.0
        fsm._tick_walk(10.4)
        self.assertEqual(fsm.state, "JUMP")


if __name__ == "__main__":
    unittest.main()
