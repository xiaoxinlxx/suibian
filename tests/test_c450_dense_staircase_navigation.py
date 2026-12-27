"""C-450: 勇士部落等密集楼梯、cliff-edge 绳索、island_direct 重试与云层弹窗防误触单测。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import unittest

import numpy as np

from src.engine.climb_fsm import ClimbCfg, ClimbSession
from src.engine.grind_bot import VisionWorker
from src.engine.path_fsm import PathFSM
from src.engine.platform_graph import PlatformEdge, PlatformGraph, PlatformGraphBuilder, PlatformNode
from src.engine.platform_resolve import resolve_platform


ROOT = Path(__file__).resolve().parents[1]
MAP_102000000 = ROOT / "assets" / "maps" / "102000000.json"


class _FakeDrv:
    def __init__(self) -> None:
        self.events = []
        self.down = set()

    def key_down(self, key: str) -> None:
        self.events.append(("down", key))
        self.down.add(key)

    def key_up(self, key: str) -> None:
        self.events.append(("up", key))
        self.down.discard(key)

    def release_all(self) -> None:
        for k in list(self.down):
            self.events.append(("up", k))
        self.down.clear()

    def release_all_keys(self) -> None:
        self.release_all()


class _FakeClimbRc:
    def __init__(self, wp, node: PlatformNode, graph: PlatformGraph | None = None) -> None:
        self.wp = wp
        self.node = node
        self.drv = _FakeDrv()
        self.jump_key = "alt"
        self.graph = graph or PlatformGraph(map_id=102000000)
        self.graph.nodes[node.id] = node
        self.feet_offset_world = 47.0
        self.sensor = None
        self.world_fn = lambda: self.wp

    def world(self):
        return self.wp

    def player_anchor(self):
        return None

    def rope_above(self, *_a, **_kw):
        return None

    def platform_of(self, _wp):
        return self.node.id


class TestC450DenseStaircaseNavigation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        data = json.loads(MAP_102000000.read_text(encoding="utf-8"))
        cls.graph = PlatformGraphBuilder.build_from_map_dict(
            data, merge_short_platforms=True, enable_teleport=False,
            movement_speed_percent=100.0, jump_power_percent=100.0,
        )

    def test_merged_span_jump_up_centers_split_stair_treads(self) -> None:
        """被原始 foothold 拆分的窄台阶应生成居中的宽安全区 JUMP_UP（cost≈0.50）。"""
        for u, v, min_safe_w in (
            (14, 18, 25.0),
            (82, 84, 25.0),
            (101, 104, 25.0),
            (49, 51, 30.0),
            (57, 59, 25.0),
        ):
            ups = [e for e in self.graph.edges.get(u, []) if e.to_id == v and e.action == "JUMP_UP"]
            self.assertTrue(ups, f"缺少 JUMP_UP {u}->{v}")
            edge = ups[0]
            lo, hi = edge.takeoff_x_range
            self.assertGreaterEqual(hi - lo, min_safe_w, f"{u}->{v} 安全区过窄: {edge.takeoff_x_range}")
            self.assertLessEqual(edge.cost, 0.55, f"{u}->{v} 代价过高: {edge.cost}")

    def test_merged_span_rejects_sloped_ramp_with_invalid_endpoint_rise(self) -> None:
        """连续合并段必须在 safe_lo / mid / safe_hi 三点都满足可跳高度差。"""
        g = PlatformGraph(map_id=999999)
        src = PlatformNode(
            id=1, x_min=0, x_max=60, y=200, length=60,
            raw_lines=[
                {"id": 1, "x1": 0, "x2": 30, "y1": 200, "y2": 200},
                {"id": 2, "x1": 30, "x2": 60, "y1": 200, "y2": 200},
            ],
        )
        # 左侧高度差 2px (<16px，safe_lo=12 处仅 13.2px <16px)，右侧高度差 45px
        dst = PlatformNode(
            id=2, x_min=0, x_max=60, y=170, length=60,
            raw_lines=[
                {"id": 3, "x1": 0, "x2": 30, "y1": 198, "y2": 170},
                {"id": 4, "x1": 30, "x2": 60, "y1": 170, "y2": 155},
            ],
        )
        g.nodes = {1: src, 2: dst}
        edge = PlatformGraphBuilder._best_vertical_foothold_jump(g, src, dst)
        # 连续合并段因 safe_lo 高度差 <16px 被拒（不得生成“连续合并段”边）
        if edge is not None:
            self.assertNotIn("连续合并段", edge.description)

    def test_cliff_edge_narrow_directional_jump_risk_penalty(self) -> None:
        """贴崖窄窗 2 步 JUMP_RIGHT 代价应显著高于安全 1 步 JUMP_UP。"""
        for u, v in ((11, 18), (81, 84), (99, 104)):
            dirs = [e for e in self.graph.edges.get(u, []) if e.to_id == v and e.action == "JUMP_RIGHT"]
            self.assertTrue(dirs, f"缺少 JUMP_RIGHT {u}->{v}")
            self.assertGreater(dirs[0].cost, 1.20, f"{u}->{v} 贴崖窄窗 JUMP_RIGHT 惩罚不足: {dirs[0].cost}")

    def test_platform_resolve_dense_staircase_caps_hysteresis(self) -> None:
        """高差 20~40px 且横向重叠 >16px 的密集楼梯不应施加 45px 斜坡粘性。"""
        n_low = PlatformNode(
            id=1, x_min=100, x_max=200, y=1892, length=100,
            raw_lines=[{"id": 1, "x1": 100, "x2": 200, "y1": 1892, "y2": 1892}],
        )
        n_high = PlatformNode(
            id=2, x_min=110, x_max=210, y=1856, length=100,
            raw_lines=[{"id": 2, "x1": 110, "x2": 210, "y1": 1856, "y2": 1856}],
        )
        nodes = {1: n_low, 2: n_high}
        g_res = SimpleNamespace(nodes=nodes)
        # feet_y = 1856（正踩高台 #2，距 #1 36px）；若误用 45px 斜坡粘性会死粘在 #1
        hit = resolve_platform(
            g_res, wx=150.0, wy=1856.0, foot_offset=0.0,
            prefer_pid=1, accept_px=26.0, hysteresis_px=18.0,
            ramp_px=45.0, ramp_hysteresis_px=45.0,
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit.pid, 2)

    def test_path_fsm_narrow_window_margin_degenerate_and_scaled_air(self) -> None:
        """验证退化窄窗跳过、margin=44px、以及 far_room<=105px 空中推进封顶。"""
        g = PlatformGraph(map_id=102000000)
        g.nodes = {
            1: PlatformNode(id=1, x_min=100, x_max=260, y=500, length=160,
                            raw_lines=[{"id": 1, "x1": 100, "x2": 260, "y1": 500, "y2": 500}]),
            2: PlatformNode(id=2, x_min=200, x_max=340, y=450, length=140,
                            raw_lines=[{"id": 2, "x1": 200, "x2": 340, "y1": 450, "y2": 450}]),
        }
        climber = SimpleNamespace(drv=_FakeDrv(), jump_key="alt", graph=g)
        fsm = PathFSM(g, climber, lambda: (250.0, 453.0), log=lambda _m: None)
        # 退化窗口 <2px 应被跳过
        e_deg = PlatformEdge(from_id=1, to_id=2, action="JUMP_RIGHT", cost=1.0,
                             takeoff_x_range=(220.0, 220.0))
        self.assertIsNone(fsm._narrow_takeoff_window(e_deg))
        # margin=44px：left edge 时 start_x 应 >= x_min + 44
        e_ok = PlatformEdge(from_id=1, to_id=2, action="JUMP_RIGHT", cost=1.0,
                            takeoff_x_range=(210.0, 220.0))
        plan = fsm._narrow_takeoff_window(e_ok)
        self.assertIsNotNone(plan)
        self.assertGreaterEqual(plan[0], 100.0 + 44.0)
        # far_room=90px <= 105px 且起点在目标台投影内 → 提前收短空中保持时长
        fsm.edge = PlatformEdge(from_id=1, to_id=2, action="JUMP_RIGHT", cost=1.0,
                                takeoff_x=250.0, landing_x=310.0)
        fsm._jump_takeoff_wx = 250.0
        air_sec = fsm._scaled_air_sec()
        self.assertGreaterEqual(air_sec, 0.06)
        self.assertLessEqual(air_sec, 0.42)

    def test_cliff_edge_wide_rope_early_release_keeps_up(self) -> None:
        """崖边宽台绳（另一侧无余量 avail_other<20）越过 rope_x+8px 提前松方向保 ↑。"""
        node = PlatformNode(id=76, x_min=1708, x_max=2000, y=625, length=292,
                            raw_lines=[{"id": 1, "x1": 1708, "x2": 2000, "y1": 625, "y2": 625}])
        rc = _FakeClimbRc((1820.0, 578.0), node)
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=1713.0, top_y=58.0, bottom_y=617.0)
        self.assertEqual(sess._tier_plan["tier"], "wide")
        self.assertLess(sess._tier_plan["avail_left"], 20.0)
        sess._tier_dir_released = False
        sess._tier_cross_until = 100.0
        sess._up_pressed = True
        rc.drv.key_down("up")
        rc.drv.key_down("left")
        sess._goto("TIER_CROSS", 10.0)
        # pred_x 向左已越过 rope_x - 8px (1705)
        rc.wp = (1704.0, 578.0)
        sess._tick_tier_cross(10.05)
        self.assertTrue(sess._tier_dir_released)
        self.assertNotIn("left", rc.drv.down)
        self.assertIn("up", rc.drv.down)

    def test_island_direct_retry_tight_tol_and_micro_hop(self) -> None:
        """island_direct 重试应使用 2.5px 紧容差并在跳起时朝绳轴轻推方向键。"""
        node = PlatformNode(id=108, x_min=2292, x_max=2365, y=-174, length=73,
                            raw_lines=[{"id": 71, "x1": 2292, "x2": 2365, "y1": -174, "y2": -175}])
        rc = _FakeClimbRc((2300.0, -220.9), node)
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=2330.0, top_y=-403.0, bottom_y=-207.0)
        self.assertEqual(sess._tier_plan["tier"], "island_direct")
        # 触发 retry #1 -> start_x = 2322
        sess._tier_tries_used = 1
        sess._tier_plan = dict(sess._tier_plan, start_x=2322.0, runup_sec=0.0)
        sess._goto("TIER_WALK", 20.0)
        rc.wp = (2328.0, -220.9)  # |2322-2328|=6 > 2.5 -> 仍应开始向左微移，不能在 6px 容差冻死
        sess._tick_tier_walk(20.02)
        self.assertEqual(sess.st.phase, "TIER_WALK")
        self.assertIn("left", rc.drv.down)
        # 超过 0.30s 防走飞上限后应停稳进 TIER_STILL
        sess._tick_tier_walk(20.35)
        self.assertEqual(sess.st.phase, "TIER_STILL")
        # 验证 TIER_DIRECT retry #1 跳起时朝 right 轻推，松跳键时一并松开
        sess._tier_sub = 0
        sess._goto("TIER_DIRECT", 21.0)
        sess._tick_tier_direct(21.0)
        self.assertIn("up", rc.drv.down)
        sess._tick_tier_direct(sess._tier_next_at + 0.001)
        self.assertIn("right", rc.drv.down)
        self.assertIn("alt", rc.drv.down)
        sess._tick_tier_direct(sess._tier_next_at + 0.001)
        self.assertNotIn("right", rc.drv.down)
        self.assertNotIn("alt", rc.drv.down)

    def test_vision_dialog_guard_ignores_clouds_catches_white_dialog(self) -> None:
        """DIALOG_THR=240 应忽略灰度 232 的白云背景，同时仍能识别灰度 255 的白底弹窗。"""
        self.assertEqual(VisionWorker.DIALOG_THR, 240)
        vw = object.__new__(VisionWorker)
        vw._dialog_hits = 0
        vw._dialog_next_esc = 0.0
        vw._dialog_need_esc = False
        vw.log = lambda _m: None
        cloud_frame = np.full((768, 1366, 3), 232, dtype=np.uint8)
        self.assertFalse(vw._dialog_guard_once(cloud_frame, 1.0))
        self.assertFalse(vw._dialog_guard_once(cloud_frame, 1.1))
        self.assertFalse(vw._dialog_need_esc)
        dialog_frame = np.full((768, 1366, 3), 255, dtype=np.uint8)
        self.assertTrue(vw._dialog_guard_once(dialog_frame, 2.0))
        self.assertTrue(vw._dialog_guard_once(dialog_frame, 2.1))
        self.assertTrue(vw._dialog_need_esc)


if __name__ == "__main__":
    unittest.main()
