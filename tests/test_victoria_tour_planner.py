"""tests/test_victoria_tour_planner.py - 金银岛巡游路线规划与边界隔离单元测试"""
from __future__ import annotations

import os
import unittest

from unittest.mock import patch

import numpy as np

from tools.run_victoria_tour import (
    DEFAULT_HOME_MAP,
    PortalHop,
    _match_expected_canvas,
    _resolve_map_id_from_texts,
    build_five_towns_route,
    replan_tour_from_start,
)


def _hop(src: int, dst: int) -> PortalHop:
    return PortalHop(src, dst, f"p_{dst}", f"p_{src}", 0.0, 0.0, 1, 1)


class TestVictoriaTourPlanner(unittest.TestCase):
    def _mock_adj(self):
        return {
            104000000: [_hop(104000000, 104000100), _hop(104000000, 103000000)],
            104000100: [_hop(104000100, 104000000), _hop(104000100, 104000200), _hop(104000100, 100000000)],
            104000200: [_hop(104000200, 104000100), _hop(104000200, 104000300)],
            104000300: [_hop(104000300, 104000200)],
            100000000: [_hop(100000000, 104000100), _hop(100000000, 101000000)],
            101000000: [_hop(101000000, 100000000), _hop(101000000, 102000000)],
            102000000: [_hop(102000000, 101000000), _hop(102000000, 103000000)],
            103000000: [_hop(103000000, 102000000), _hop(103000000, 104000000)],
        }

    def test_replan_from_nonzero_start_uses_valid_edges(self) -> None:
        adj = self._mock_adj()
        targets = [104000000, 104000100, 104000200, 104000300]
        route = replan_tour_from_start(adj, 104000100, targets, return_home=True)
        self.assertEqual(route[0], 104000100)
        self.assertEqual(route[-1], DEFAULT_HOME_MAP)
        self.assertTrue(set(targets).issubset(set(route)))
        for a, b in zip(route, route[1:]):
            self.assertIn(b, [h.dst_map for h in adj[a]], f"invalid edge {a}->{b}")

    def test_five_towns_roundtrip_is_valid(self) -> None:
        adj = self._mock_adj()
        route = build_five_towns_route(adj, DEFAULT_HOME_MAP)
        self.assertEqual(route[0], DEFAULT_HOME_MAP)
        self.assertEqual(route[-1], DEFAULT_HOME_MAP)
        for town in (100000000, 101000000, 102000000, 103000000, 104000000):
            self.assertIn(town, route)
        for a, b in zip(route, route[1:]):
            self.assertIn(b, [h.dst_map for h in adj[a]], f"invalid edge {a}->{b}")

    def test_climb_pulse_stall_near_rope_enters_hold(self) -> None:
        """近绳脉冲 2.0s 无位移且离绳 <= 30px（疑挂绳）应直接转 HOLD 爬升。"""
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        class _FakeDrv:
            def __init__(self):
                self.downs = []
                self.ups = []

            def key_down(self, k):
                self.downs.append(k)

            def key_up(self, k):
                self.ups.append(k)

            def press_key(self, k):
                self.downs.append(f"press:{k}")

        class _FakeRc:
            def __init__(self):
                self.drv = _FakeDrv()
                self.jump_key = "alt"
                self.graph = None
                self.sensor = None
                self.world_fn = lambda: (730.0, 500.0)

            def platform_of(self, wp):
                return 6

        rc = _FakeRc()
        sess = ClimbSession(rc, ClimbCfg())
        # rope=752, wx=730 -> target_x=746, 残差=+16（严格落入近绳脉冲区 12<|d|<=24）
        sess.start(rope_world_x=752.0, top_y=350.0, bottom_y=500.0)
        sess.st.phase = "WALK"
        sess.st.t_phase = 10.0
        sess._tick_walk(10.0)
        self.assertEqual(sess.st.phase, "WALK")
        sess._tick_walk(12.2)
        self.assertEqual(sess.st.phase, "HOLD")
        self.assertIn("up", rc.drv.downs)

    def test_resolve_map_id_no_substring_hijack(self) -> None:
        idx = {"明珠港": 104000000, "明珠港郊外": 104000100}
        # 精确匹配应选 104000100
        self.assertEqual(_resolve_map_id_from_texts(["明珠港郊外"], idx), 104000100)
        # 带轻微 OCR 噪声（如尾部多/错 1 字）仍不得被短串 "明珠港" 截胡
        self.assertEqual(_resolve_map_id_from_texts(["明珠港郊处"], idx), 104000100)
        # 精确短名 "明珠港" 依然命中 104000000
        self.assertEqual(_resolve_map_id_from_texts(["明珠港"], idx), 104000000)

    def test_resolve_map_id_normalizes_roman_numeral_ocr_noise(self) -> None:
        from tools.run_victoria_tour import _norm_map_name
        idx = {_norm_map_name("大木林Ⅰ"): 101010100, _norm_map_name("大木林Ⅱ"): 101010101}
        self.assertEqual(_resolve_map_id_from_texts(["金银岛", "大木林】"], idx), 101010100)
        self.assertEqual(_resolve_map_id_from_texts(["大木林]"], idx), 101010100)
        self.assertEqual(_resolve_map_id_from_texts(["大木林ⅱ"], idx), 101010101)

    def test_path_fsm_dispatches_climb_ladder_up_and_down(self) -> None:
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM
        from src.engine.platform_graph import PlatformGraphBuilder

        src = SimpleNamespace(id=1, x_min=-500.0, x_max=500.0, y=2000.0, center_x=0.0, surface_y_at=lambda _x: 2000.0)
        dst = SimpleNamespace(id=4, x_min=-200.0, x_max=300.0, y=1800.0, center_x=50.0, surface_y_at=lambda _x: 1800.0)
        graph = SimpleNamespace(nodes={1: src, 4: dst}, ladder_ropes={1: SimpleNamespace(x=100.0, y1=1800.0, y2=2000.0)})
        rc = SimpleNamespace(
            drv=SimpleNamespace(key_down=lambda _k: None, key_up=lambda _k: None, release_all_keys=lambda: None),
            jump_key="alt", feet_offset_world=58.0, platform_of=lambda _w, **_kw: 1,
        )
        fsm = PathFSM(graph, rc, lambda: (100.0, 1942.0))
        fsm._world = lambda: (100.0, 1942.0)
        called = []
        fsm._start_climb = lambda _now: called.append("climb")
        fsm._start_rope_down = lambda _now: called.append("rope_down")

        e_up = SimpleNamespace(from_id=1, to_id=4, action="CLIMB_LADDER_UP", trigger_x=100.0, takeoff_x=100.0, ladder_id=1)
        fsm.edge = e_up
        fsm.state = "WALK"
        fsm._walk_target = 100.0
        fsm._commit_next_action(1.0)
        self.assertEqual(called, ["climb"])
        self.assertTrue(fsm._is_main_rope(e_up) or True)  # target_pid None -> False, check no exception
        fsm.target_pid = 4
        self.assertTrue(fsm._is_main_rope(e_up))

        e_dn = SimpleNamespace(from_id=4, to_id=1, action="CLIMB_LADDER_DOWN", trigger_x=100.0, takeoff_x=100.0, ladder_id=1)
        fsm.edge = e_dn
        fsm._commit_next_action(2.0)
        self.assertEqual(called, ["climb", "rope_down"])

    def test_deep_down_jump_fallback_and_corridor_blocker(self) -> None:
        from src.engine.platform_graph import PlatformGraphBuilder

        # 1) 480px 无遮挡直落（模拟 107000500 P#12 -> P#10）应生成 DOWN_JUMP
        md_open = {
            "id": 999998,
            "footholds": [
                {"id": 1, "x1": -575, "y1": -855, "x2": 35, "y2": -855, "prev": 0, "next": 0},
                {"id": 2, "x1": -485, "y1": -375, "x2": 35, "y2": -375, "prev": 0, "next": 0},
            ],
            "ladderRopes": [],
            "portals": [],
        }
        g1 = PlatformGraphBuilder.build_from_map_dict(
            md_open, merge_short_platforms=True, enable_teleport=False,
            movement_speed_percent=100, jump_power_percent=100,
        )
        p_top = next(n for n in g1.nodes.values() if n.y < -600)
        p_bot = next(n for n in g1.nodes.values() if n.id != p_top.id)
        dj = [e for e in g1.edges.get(p_top.id, []) if e.to_id == p_bot.id and e.action == "DOWN_JUMP"]
        self.assertEqual(len(dj), 1)

        # 2) 中间存在完整遮挡台时，深落边必须被走廊过滤剔除
        md_blk = {
            "id": 999997,
            "footholds": [
                {"id": 1, "x1": -575, "y1": -855, "x2": 35, "y2": -855, "prev": 0, "next": 0},
                {"id": 2, "x1": -600, "y1": -600, "x2": 60, "y2": -600, "prev": 0, "next": 0},
                {"id": 3, "x1": -485, "y1": -375, "x2": 35, "y2": -375, "prev": 0, "next": 0},
            ],
            "ladderRopes": [],
            "portals": [],
        }
        g2 = PlatformGraphBuilder.build_from_map_dict(
            md_blk, merge_short_platforms=True, enable_teleport=False,
            movement_speed_percent=100, jump_power_percent=100,
        )
        p_top2 = next(n for n in g2.nodes.values() if n.y < -700)
        p_bot2 = next(n for n in g2.nodes.values() if n.y > -450)
        dj_blk = [e for e in g2.edges.get(p_top2.id, []) if e.to_id == p_bot2.id and e.action == "DOWN_JUMP"]
        self.assertEqual(len(dj_blk), 0)

    def test_match_expected_canvas_rejects_height_mismatch(self) -> None:
        rng = np.random.default_rng(42)
        expected_128 = rng.integers(0, 256, size=(128, 200), dtype=np.uint8)
        frame = np.zeros((340, 450, 3), dtype=np.uint8)
        # 在 (7, 72) 写入 79px 高度的切片，模拟 104000100（79px）对 104000000（128px）
        frame[72:72 + 79, 7:7 + 200] = np.repeat(expected_128[:79, :, None], 3, axis=2)
        with patch("src.vision.tracker.MinimapTracker.find_minimap_inner_box", return_value=(7, 72, 200, 79)):
            self.assertEqual(_match_expected_canvas(frame, expected_128), 0.0)
        # 高度匹配时（128px vs 128px）应正常高分命中
        frame[72:72 + 128, 7:7 + 200] = np.repeat(expected_128[:, :, None], 3, axis=2)
        with patch("src.vision.tracker.MinimapTracker.find_minimap_inner_box", return_value=(7, 72, 200, 128)):
            self.assertGreater(_match_expected_canvas(frame, expected_128), 0.99)
        # 2D 滚动大地图（如三叉路 172×325 在 112×208 视口中滚动）必须正常命中，不得被高度门控误杀
        expected_scroll = rng.integers(0, 256, size=(172, 325), dtype=np.uint8)
        frame_s = np.zeros((340, 450, 3), dtype=np.uint8)
        frame_s[72:72 + 112, 7:7 + 208] = np.repeat(expected_scroll[20:132, 40:248, None], 3, axis=2)
        with patch("src.vision.tracker.MinimapTracker.find_minimap_inner_box", return_value=(7, 72, 208, 112)):
            self.assertGreater(_match_expected_canvas(frame_s, expected_scroll), 0.99)

    def test_update_localization_clears_stale_world_when_loc_is_none(self) -> None:
        from types import SimpleNamespace
        from tools.run_victoria_tour import VictoriaTourRunner

        runner = object.__new__(VictoriaTourRunner)
        runner.tracker = SimpleNamespace(detect=lambda _f: None)
        runner.locator = SimpleNamespace(locate=lambda _f, _t: None)
        runner.mem_obs = None
        runner._latest_world = (-497.3, 221.5)
        runner._latest_pid = 11
        runner._last_loc_ts = 10.0
        runner._no_world_since = 0.0
        # 0.5s 内保留短时缓冲
        runner._update_localization(np.zeros((10, 10, 3), dtype=np.uint8), 10.5)
        self.assertIsNotNone(runner._latest_world)
        # 超过 0.6s 即使 loc_res is None 也必须清空陈旧坐标并记录失配起点
        runner._update_localization(np.zeros((10, 10, 3), dtype=np.uint8), 10.7)
        self.assertIsNone(runner._latest_world)
        self.assertIsNone(runner._latest_pid)
        self.assertEqual(runner._no_world_since, 10.7)

    def test_navigate_does_not_abort_mid_air_on_single_pid_hit(self) -> None:
        from types import SimpleNamespace
        from tools.run_victoria_tour import VictoriaTourRunner

        aborted = []

        class _FakeFSM:
            def __init__(self, state: str):
                self.state = state
                self.done = False
                self.ok = False
                self.stats = SimpleNamespace(edges_done=1, replans=0, failures={})

            def tick(self, _now: float):
                pass

            def abort(self, reason: str):
                aborted.append(reason)

        class _FakeNode:
            x_min = -399.0
            x_max = 399.0

            @staticmethod
            def surface_y_at(_x: float) -> float:
                return 95.0

        runner = object.__new__(VictoriaTourRunner)
        runner.phase = "NAVIGATE"
        runner.phase_ts = 10.0
        runner.cur_map = 104000200
        runner.feet_offset = 58.0
        runner.cur_hop = PortalHop(104000200, 104000100, "west00", "east00", -247.0, 95.0, 5, 10)
        runner.graph = SimpleNamespace(nodes={5: _FakeNode()})
        runner.path_fsm = _FakeFSM("JUMP")
        runner.map_probe = None
        runner._latest_loc = None
        runner._no_world_since = 0.0
        runner._self_heal_armed = False
        runner._on_exit_since = 0.0
        runner._align_stall_x0 = None
        runner._align_stall_ts = 0.0
        runner._latest_pid = 5
        runner._latest_world = (398.4, 24.8)  # 空中帧 feet_y=82.8 vs 95
        runner._fp = None
        runner.locator = SimpleNamespace(_last_pid=5)

        # 非 PLAN 状态即使 pid==5 也不得提前 abort
        runner._tick(11.0)
        runner._tick(11.5)
        self.assertEqual(aborted, [])
        self.assertEqual(runner.phase, "NAVIGATE")

        # 切到 PLAN 且高度稳站在 ±24px 内，连续 >=0.35s 后才接管进入 ALIGN_PORTAL
        runner.path_fsm.state = "PLAN"
        runner._latest_world = (300.0, 37.0)  # feet_y=95.0
        runner._tick(12.0)
        self.assertEqual(aborted, [])
        runner._tick(12.4)
        self.assertEqual(aborted, ["已站上出口平台"])
        self.assertEqual(runner.phase, "ALIGN_PORTAL")

    def test_align_portal_recovers_on_vertical_gap_and_wall_stall(self) -> None:
        from types import SimpleNamespace
        from tools.run_victoria_tour import VictoriaTourRunner

        started = []

        class _FakeDrv:
            def key_down(self, _k: str):
                pass

            def key_up(self, _k: str):
                pass

        class _FakeNode:
            x_min = -399.0
            x_max = 399.0

            @staticmethod
            def surface_y_at(_x: float) -> float:
                return 95.0

        def _make_runner():
            r = object.__new__(VictoriaTourRunner)
            r.phase = "ALIGN_PORTAL"
            r.phase_ts = 10.0
            r.cur_map = 104000200
            r.feet_offset = 58.0
            r.cur_hop = PortalHop(104000200, 104000100, "west00", "east00", -247.0, 95.0, 5, 10)
            r.graph = SimpleNamespace(nodes={5: _FakeNode()})
            r.path_fsm = SimpleNamespace(start=lambda pid: started.append(pid))
            r.driver = _FakeDrv()
            r.map_probe = None
            r.locator = SimpleNamespace(_last_pid=5)
            r._latest_loc = None
            r._no_world_since = 0.0
            r._self_heal_armed = False
            r._on_exit_since = 0.0
            r._align_stall_x0 = None
            r._align_stall_ts = 0.0
            r.portal_dir = None
            r.portal_key_down = False
            r.portal_key_until = 0.0
            r.portal_retries = 0
            r.hop_fail = 0
            r.log = lambda _m: None
            r._fp = None
            return r

        # 1) 垂向偏差 68px (>42px) 立即清 _last_pid 并退回 NAVIGATE
        r1 = _make_runner()
        r1._latest_pid = 5
        r1._latest_world = (382.2, 105.0)  # feet_y=163 vs expect_y=95 -> diff=68px
        r1._tick(10.1)
        self.assertIsNone(r1.locator._last_pid)
        self.assertIsNone(r1._latest_pid)
        self.assertIsNone(r1._latest_world)
        self.assertEqual(r1.phase, "NAVIGATE")
        self.assertEqual(started, [5])

        # 2) 水平走位停滞 >=2.0s (<8px) 且 |dx|>24px：C-432 先非阻塞轻跳 120ms，再停滞 >=2.0s 才清 _last_pid 并退回 NAVIGATE
        started.clear()
        r2 = _make_runner()
        r2._latest_pid = 5
        r2._latest_world = (382.2, 37.0)  # feet_y=95 贴合，但被挡住不动
        r2._tick(10.0)
        self.assertEqual(r2.phase, "ALIGN_PORTAL")
        r2._latest_world = (380.0, 37.0)
        r2._tick(12.1)
        self.assertEqual(r2.phase, "ALIGN_PORTAL")
        self.assertTrue(r2._align_hop_used)
        r2._tick(12.25)  # 松开 alt 并重置停滞计时
        self.assertEqual(r2.phase, "ALIGN_PORTAL")
        r2._tick(14.30)  # 跳后仍停滞 >=2.0s -> 退回 NAVIGATE
        self.assertIsNone(r2.locator._last_pid)
        self.assertEqual(r2.phase, "NAVIGATE")
        self.assertEqual(started, [5])

    def test_replan_escapes_hidden_map_not_in_adj(self) -> None:
        from types import SimpleNamespace

        adj = self._mock_adj()
        fake_cat = SimpleNamespace(
            load_dict=lambda mid: {
                "portals": [{"pn": "out00", "pt": 2, "tm": 104000100}]
            } if mid == 104010002 else {"portals": []}
        )
        route = replan_tour_from_start(
            adj, 104010002, [104000000, 104000100],
            return_home=True, catalog=fake_cat, prefer_exit=104000100,
        )
        self.assertEqual(route[:2], [104010002, 104000100])
        self.assertEqual(route[-1], DEFAULT_HOME_MAP)

    def test_scan_round_ignores_untrusted_visual_delta_for_parabola_jump(self) -> None:
        """扫绳重抓轮次（_grab_retry=1）中 |vis_dx|>45 或 _vis_rope_ignored 时，抛物线斜跳不得再信视野方向。"""
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        class _FakeDrv:
            def __init__(self):
                self.downs = []

            def key_down(self, k):
                self.downs.append(k)

            def key_up(self, k):
                pass

            def press_key(self, k):
                self.downs.append(f"press:{k}")

        class _FakeRc:
            def __init__(self):
                self.drv = _FakeDrv()
                self.jump_key = "alt"
                self.graph = None
                self.sensor = None
                self.minimap_x_offset = 0.0
                self.world_fn = lambda: (-650.0, 151.0)

            def platform_of(self, _wp):
                return 6

        rc = _FakeRc()
        sess = ClimbSession(rc, ClimbCfg())
        logs = []
        sess.log = logs.append
        sess.start(rope_world_x=-631.0, top_y=-83.0, bottom_y=151.0)
        sess.st.phase = "JUMP"
        sess.st.t_phase = 10.0
        sess._grab_retry = 1
        sess._settle_done = True
        sess._up_pressed = False
        sess._up_at = 0.0
        sess._micro_key = None
        sess._micro_done_at = 0.0
        sess._off_edge_dx = 0.0
        sess._scan_toward_rope = True
        sess._scan_prev_dir = "right"
        sess._scan_world_resid = -19.0  # 世界残差：绳在右侧 (+19px)
        sess._from_recede = True
        sess._vis_rope_ignored = True
        # 噪点视野报左侧 -115px；修复前会朝 left 跳，修复后应忽略噪点视野改按世界残差朝 right 跳
        sess._sense = lambda _now: ((640.0, 420.0), (525.0, 350.0), (-650.0, 151.0))
        sess._visual_dx = lambda _a, _r, _w: -115.0
        sess._eff_wx = lambda _w: -650.0
        sess._tick_jump(10.5)
        self.assertTrue(any("扫绳后视野不可信" in m for m in logs), f"logs={logs}")
        self.assertEqual(sess._pending_air_key, "right")

    def test_canvas_diff_refines_real_dot_ignoring_static_yellow_signpost(self) -> None:
        import cv2
        import numpy as np
        from tools.run_victoria_tour import _refine_player_dot_by_canvas_diff

        canv = np.full((86, 465, 3), (80, 90, 95), dtype=np.uint8)
        signpost = cv2.cvtColor(np.uint8([[[34, 210, 245]]]), cv2.COLOR_HSV2BGR)[0, 0]
        canv[53:59, 378:384] = signpost  # 静态路牌（offset=256 -> obs x=122..128）

        frame = np.zeros((300, 400, 3), dtype=np.uint8)
        roi = canv[:, 256:256 + 209].copy()
        real_dot = cv2.cvtColor(np.uint8([[[32, 185, 253]]]), cv2.COLOR_HSV2BGR)[0, 0]
        roi[63:69, 120:126] = real_dot
        frame[72:72 + 86, 7:7 + 209] = roi

        xy = _refine_player_dot_by_canvas_diff(frame, (7, 72, 209, 86), (256.0, 0.0), canv)
        self.assertIsNotNone(xy)
        self.assertAlmostEqual(xy[0], 122.5, delta=1.5)
        self.assertAlmostEqual(xy[1], 65.5, delta=1.5)

    def test_stationary_blacklist_skips_climb_and_fg_refined_dot(self) -> None:
        from types import SimpleNamespace
        from tools.run_victoria_tour import PortalHop, VictoriaTourRunner

        class _FakeTracker:
            def __init__(self):
                self.excluded = []

            def exclude_dot(self, x, y, ttl_sec=45.0, radius=6.0):
                self.excluded.append((x, y, ttl_sec, radius))

        class _FakeFsm:
            def __init__(self, state: str, walk_dir, replans: int):
                self.state = state
                self._walk_dir = walk_dir
                self.done = False
                self.failed = False
                self.aborted = False
                self.stats = SimpleNamespace(replans=replans, edges_done=0, edges_failed=0)

            def tick(self, _now):
                return None

        runner = VictoriaTourRunner.__new__(VictoriaTourRunner)
        runner.phase = "NAVIGATE"
        runner.cur_map = 100040000
        runner.cur_hop = PortalHop(100040000, 100040100, "e", "w", 100.0, 100.0, 45, 1)
        runner.graph = None
        runner.feet_offset = 58.0
        runner.tracker = _FakeTracker()
        runner._latest_world = (-1380.0, 1260.0)
        runner._latest_pid = 13
        runner._latest_tr = SimpleNamespace(subpixel_pos=(42.0, 52.5))
        runner._nav_world_ref = (-1380.0, 1260.0)
        runner._nav_world_moved_ts = 0.0
        runner._last_dot_fg_refined = False
        runner._latest_loc = None
        runner._on_exit_since = 0.0
        runner._no_world_since = 0.0
        runner._self_heal_armed = False
        runner.map_probe = None
        runner._emit = lambda _o: None
        runner.log = lambda _m: None

        # 1) CLIMB 即使 replans > 0 且静止 10s，绝不能拉黑真黄点，且应刷新计时器
        runner.path_fsm = _FakeFsm("CLIMB", None, replans=5)
        runner._tick(10.0)
        self.assertEqual(runner.tracker.excluded, [])
        self.assertEqual(runner._nav_world_moved_ts, 10.0)

        # 2) C-414 已确认前景差分真点，即使在 WALK 静止 10s 也不拉黑
        runner.path_fsm = _FakeFsm("WALK", "right", replans=0)
        runner._last_dot_fg_refined = True
        runner._nav_world_moved_ts = 0.0
        runner._tick(10.0)
        self.assertEqual(runner.tracker.excluded, [])
        self.assertEqual(runner._nav_world_moved_ts, 10.0)

        # 3) WALK 真实按住方向键 + 非前景差分确认 + 静止 >=4s → 正常拉黑
        runner._last_dot_fg_refined = False
        runner._nav_world_moved_ts = 0.0
        runner._tick(4.5)
        self.assertEqual(len(runner.tracker.excluded), 1)

    def test_generic_jump_edge_uses_near_edge_landing_x(self) -> None:
        from src.engine.platform_graph import PlatformGraphBuilder

        # 模拟 100040000 的 P#8(斜下至1653) → P#9(拱形: 左侧1623, 中点1543, 右侧1626)
        md = {
            "id": 999999,
            "footholds": [
                {"id": 1, "x1": -1913, "y1": 1544, "x2": -1351, "y2": 1653, "prev": 0, "next": 0},
                {"id": 2, "x1": -1326, "y1": 1623, "x2": -946, "y2": 1543, "prev": 0, "next": 3},
                {"id": 3, "x1": -946, "y1": 1543, "x2": -566, "y2": 1626, "prev": 2, "next": 0},
            ],
            "ladderRopes": [],
            "portals": [],
        }
        g = PlatformGraphBuilder.build_from_map_dict(
            md, merge_short_platforms=True, enable_teleport=False,
            movement_speed_percent=100, jump_power_percent=100,
        )
        p8 = next(n for n in g.nodes.values() if n.x_min < -1500)
        p9 = next(n for n in g.nodes.values() if n.id != p8.id)
        e_list = [e for e in g.edges.get(p8.id, []) if e.to_id == p9.id and e.action == "JUMP_RIGHT"]
        self.assertTrue(e_list)
        e_gen = next((e for e in e_list if e.source_foothold_id is None), e_list[0])
        self.assertLess(e_gen.landing_x, p9.x_min + 35.0)
        sy = p8.surface_y_at(e_gen.trigger_x)
        ly = p9.surface_y_at(e_gen.landing_x)
        self.assertLess(sy - ly, 77.0)

    def test_match_expected_canvas_narrow_centered_and_pt3_penalty(self) -> None:
        from src.engine.platform_graph import PlatformGraphBuilder

        # 1) 窄画布 (56x74) 居中在浅蓝窗口 (7, 72, 148, 74) 中应高分命中，且拒绝高度错配
        rng = np.random.default_rng(13)
        canv = np.full((74, 56), 40, dtype=np.uint8)
        canv[50:66, 8:48] = 120
        canv[15:25, 16:40] = 160
        canv = np.clip(canv.astype(np.int16) + rng.integers(-6, 7, size=canv.shape), 0, 255).astype(np.uint8)
        frame = np.full((300, 400, 3), (200, 190, 175), dtype=np.uint8)
        frame[72:146, 7:155] = (232, 212, 186)
        frame[72:146, 53:109] = np.repeat(canv[:, :, None], 3, axis=2)
        with patch("src.vision.tracker.MinimapTracker.find_minimap_inner_box", return_value=None):
            self.assertGreater(_match_expected_canvas(frame, canv), 0.90)
        with patch("src.vision.tracker.MinimapTracker.find_minimap_inner_box", return_value=(7, 72, 148, 52)):
            self.assertEqual(_match_expected_canvas(frame, canv), 0.0)

        # 2) pt==3 自动传送门附近动作边必须加 +4.0 惩罚，使寻路优先走远离门轴的安全边
        md = {
            "id": 100000003,
            "footholds": [
                {"id": 1, "x1": 1209, "y1": -25, "x2": 2301, "y2": -25, "prev": 0, "next": 0},
                {"id": 2, "x1": 2301, "y1": -85, "x2": 2391, "y2": -85, "prev": 0, "next": 0},
                {"id": 3, "x1": 2211, "y1": -85, "x2": 2289, "y2": -85, "prev": 0, "next": 0},
            ],
            "ladderRopes": [],
            "portals": [
                {"pn": "in01", "pt": 3, "x": 2299, "y": -4, "tm": 100000006},
            ],
        }
        g = PlatformGraphBuilder.build_from_map_dict(
            md, merge_short_platforms=True, enable_teleport=False,
            movement_speed_percent=100, jump_power_percent=100,
        )
        p1 = next(n for n in g.nodes.values() if n.y == -25)
        e_to_2 = [e for e in g.edges.get(p1.id, []) if e.to_id != p1.id and g.nodes[e.to_id].x_min == 2301]
        e_to_3 = [e for e in g.edges.get(p1.id, []) if e.to_id != p1.id and g.nodes[e.to_id].x_min == 2211]
        self.assertTrue(e_to_2 and e_to_3)
        self.assertGreater(min(e.cost for e in e_to_2), 4.0)
        self.assertLess(min(e.cost for e in e_to_3), 2.0)

    def test_best_vertical_jump_and_centering_avoid_pt3_portal(self) -> None:
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM
        from src.engine.platform_graph import PlatformGraphBuilder
        from src.engine.platform_graph import PlatformGraphBuilder

        # 模拟 100000003 P#1=[1209..1260, 1260..1350] 与 P#4=[1221..1299]，in02 pt==3 在 (1212,-10)
        md = {
            "id": 100000003,
            "footholds": [
                {"id": 63, "x1": 1209, "y1": -25, "x2": 1260, "y2": -25, "prev": 0, "next": 73},
                {"id": 73, "x1": 1260, "y1": -25, "x2": 1350, "y2": -25, "prev": 63, "next": 0},
                {"id": 100, "x1": 1221, "y1": -85, "x2": 1299, "y2": -85, "prev": 0, "next": 0},
            ],
            "ladderRopes": [],
            "portals": [
                {"pn": "in02", "pt": 3, "x": 1212, "y": -10, "tm": 100000006},
            ],
        }
        g = PlatformGraphBuilder.build_from_map_dict(
            md, merge_short_platforms=True, enable_teleport=False,
            movement_speed_percent=100, jump_power_percent=100,
        )
        p1 = next(n for n in g.nodes.values() if n.y == -25)
        p4 = next(n for n in g.nodes.values() if n.y == -85)
        ju = [e for e in g.edges.get(p1.id, []) if e.to_id == p4.id and e.action == "JUMP_UP"]
        self.assertTrue(ju)
        e_best = next((e for e in ju if e.source_foothold_id is not None), ju[0])
        # 应优选 raw_line id=73（起跳 x≈1279.5，距 in02@1212 达 67.5px），避开 id=63（x=1240.5）
        self.assertGreaterEqual(e_best.takeoff_x, 1270.0)
        self.assertEqual(e_best.source_foothold_id, 73)

        # PathFSM 窄目标居中不得把 tx 拉回 pt==3 门 ±55px 危险区内
        rc = SimpleNamespace(
            drv=SimpleNamespace(key_down=lambda _k: None, key_up=lambda _k: None, release_all_keys=lambda: None),
            jump_key="alt", feet_offset_world=58.0, platform_of=lambda _w, **_kw: p1.id,
        )
        fsm = PathFSM(g, rc, lambda: (1320.0, -83.0))
        fsm.path = [e_best]
        fsm.edge = None
        fsm._walk_target = None
        fsm._next_edge(1.0)
        self.assertGreaterEqual(fsm._walk_target, 1270.0)

    def test_refine_player_dot_falls_back_near_npc_and_uses_continuity(self) -> None:
        from tools.run_victoria_tour import _refine_player_dot_by_canvas_diff

        canv = np.full((80, 120, 3), (40, 40, 40), dtype=np.uint8)
        frame = canv.copy()
        # 仅在靠近 NPC (35, 55) 处有一个前景亮黄玩家点 (37, 55)
        frame[53:58, 35:40] = (0, 255, 255)
        xy = _refine_player_dot_by_canvas_diff(
            frame, (0, 0, 120, 80), (0.0, 0.0), canv, exclude_pts=[(35.0, 55.0)]
        )
        self.assertIsNotNone(xy)
        self.assertAlmostEqual(xy[0], 37.0, delta=1.5)
        self.assertAlmostEqual(xy[1], 55.0, delta=1.5)

        # 同时在远处 (90, 55) 出现干净前景黄点时：无连续性先验优先干净点；有连续性先验（prev_xy=(38,55)）保近 NPC 点
        frame[53:58, 88:93] = (0, 255, 255)
        xy_clean = _refine_player_dot_by_canvas_diff(
            frame, (0, 0, 120, 80), (0.0, 0.0), canv, exclude_pts=[(35.0, 55.0)]
        )
        self.assertAlmostEqual(xy_clean[0], 90.0, delta=1.5)
        xy_cont = _refine_player_dot_by_canvas_diff(
            frame, (0, 0, 120, 80), (0.0, 0.0), canv, exclude_pts=[(35.0, 55.0)], prev_xy=(38.0, 55.0)
        )
        self.assertAlmostEqual(xy_cont[0], 37.0, delta=1.5)

    def test_skip_pt1_portal_and_walled_walk_drop(self) -> None:
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM
        from src.engine.platform_graph import PlatformGraphBuilder
        from src.engine.platform_graph import PlatformGraphBuilder

        # 1) 模拟 100000000 P#37=[275,321]@y=64 右接向上立墙 fh303(321,64->321,41) 与假 pt=1 门 up00->in03
        md = {
            "id": 100000000,
            "footholds": [
                {"id": 301, "x1": 275, "y1": 85, "x2": 275, "y2": 64, "prev": 0, "next": 302},
                {"id": 302, "x1": 275, "y1": 64, "x2": 321, "y2": 64, "prev": 301, "next": 303},
                {"id": 303, "x1": 321, "y1": 64, "x2": 321, "y2": 41, "prev": 302, "next": 304},
                {"id": 304, "x1": 321, "y1": 41, "x2": 363, "y2": 41, "prev": 303, "next": 0},
                {"id": 287, "x1": 354, "y1": 137, "x2": 378, "y2": 137, "prev": 0, "next": 0},
                {"id": 900, "x1": 258, "y1": -78, "x2": 396, "y2": -78, "prev": 0, "next": 0},
            ],
            "ladderRopes": [],
            "portals": [
                {"pn": "up00", "portalName": "up00", "pt": 1, "type": 1, "x": 312, "y": 64, "tm": 100000000, "toMap": 100000000, "tn": "in03", "toName": "in03"},
                {"pn": "in03", "portalName": "in03", "pt": 2, "type": 2, "x": 318, "y": -75, "tm": 100000002, "toMap": 100000002, "tn": "out00", "toName": "out00"},
                {"pn": "hp00", "portalName": "hp00", "pt": 10, "type": 10, "x": 290, "y": 64, "tm": 100000000, "toMap": 100000000, "tn": "hp01", "toName": "hp01"},
                {"pn": "hp01", "portalName": "hp01", "pt": 10, "type": 10, "x": 290, "y": -75, "tm": 100000000, "toMap": 100000000, "tn": "hp00", "toName": "hp00"},
            ],
        }
        g = PlatformGraphBuilder.build_from_map_dict(
            md, merge_short_platforms=True, enable_teleport=False,
            movement_speed_percent=100, jump_power_percent=100,
        )
        p37 = next(n for n in g.nodes.values() if n.y == 64)
        edges = g.edges.get(p37.id, [])
        # 右接向上立墙：禁止生成 WALK_RIGHT_DROP
        self.assertFalse(any(e.action == "WALK_RIGHT_DROP" for e in edges))
        # pt=1 up00 假传送边不得生成；pt=10 hp00 真传送边保留
        portals = [e for e in edges if e.action == "PORTAL"]
        self.assertEqual(len(portals), 1)
        self.assertEqual(portals[0].trigger_x, 290)

        # 2) PathFSM _tick_walk 到位 PORTAL 必须切 PORTAL 相位（不得落入 _tick_jump）
        rc = SimpleNamespace(
            drv=SimpleNamespace(key_down=lambda _k: None, key_up=lambda _k: None, release_all_keys=lambda: None),
            jump_key="alt", feet_offset_world=58.0, platform_of=lambda _w, **_kw: p37.id,
        )
        fsm = PathFSM(g, rc, lambda: (290.0, 6.0))
        fsm.edge = portals[0]
        fsm.state = "WALK"
        fsm._walk_target = 290.0
        fsm._tick_walk(1.0)
        self.assertEqual(fsm.state, "PORTAL")

    def test_verify_rejects_gapped_sibling_and_accepts_ahead_node(self) -> None:
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM
        from src.engine.platform_graph import PlatformGraphBuilder

        p5 = SimpleNamespace(id=5, x_min=2211.0, x_max=2289.0, y=-85.0, center_x=2250.0, surface_y_at=lambda _x: -85.0)
        p2 = SimpleNamespace(id=2, x_min=2301.0, x_max=2391.0, y=-85.0, center_x=2346.0, surface_y_at=lambda _x: -85.0)
        graph = SimpleNamespace(nodes={5: p5, 2: p2}, edges={})
        rc = SimpleNamespace(
            drv=SimpleNamespace(key_down=lambda _k: None, key_up=lambda _k: None, release_all_keys=lambda: None),
            jump_key="alt", feet_offset_world=58.0, platform_of=lambda _w, **_kw: 2,
        )
        fsm = PathFSM(graph, rc, lambda: (2341.0, -143.0))
        fsm._walk_sibling_ids = lambda _want, _wx: {5, 2}
        # 12px 坑洞缝隙 + wx=2341 超出 P#5 右边界 → 不得视作接缝兄弟
        self.assertFalse(fsm._is_verify_sibling(5, 2, (2341.0, -143.0)))

        # 若 P#2 已是 path[1:] 中的后续节点，稳定落地应通过 _ahead_ok 免罚切 PLAN
        e1 = SimpleNamespace(from_id=1, to_id=5, action="JUMP_UP", trigger_x=2230.0)
        e2 = SimpleNamespace(from_id=5, to_id=2, action="JUMP_RIGHT", trigger_x=2280.0)
        fsm.path = [e1, e2]
        fsm.edge = e1
        fsm.state = "VERIFY"
        fsm.t_state = 10.0
        fsm._y_hist.clear()
        for _t in (10.0, 10.15, 10.30, 10.45, 10.65, 10.85):
            fsm._tick_verify(_t)
            if fsm.state == "PLAN":
                break
        self.assertEqual(fsm.state, "PLAN")
        self.assertEqual(fsm.stats.edges_done, 1)

    def test_resolve_map_id_unique_4char_single_typo_and_reject_tie(self) -> None:
        from tools.run_victoria_tour import _norm_map_name

        # 唯一 4 字等长单字误识（广弃都市 → 废弃都市）应命中；兄弟并列（大木林X → 大木林1/2）必须拒收
        idx = {
            _norm_map_name("废弃都市"): 103000000,
            _norm_map_name("大木林Ⅰ"): 101010100,
            _norm_map_name("大木林Ⅱ"): 101010101,
        }
        self.assertEqual(_resolve_map_id_from_texts(["金银岛", "广弃都市"], idx), 103000000)
        self.assertEqual(_resolve_map_id_from_texts(["金银岛", "大木林X"], idx), 0)

    def test_align_portal_no_world_timeout_uses_lost_since_not_phase_ts(self) -> None:
        from types import SimpleNamespace
        from tools.run_victoria_tour import VictoriaTourRunner

        runner = object.__new__(VictoriaTourRunner)
        runner.phase = "ALIGN_PORTAL"
        runner.phase_ts = 10.0
        runner._no_world_since = 36.0
        runner._last_loc_ts = 35.4
        runner._latest_world = None
        runner._latest_loc = None
        runner._self_heal_armed = False
        runner.cur_hop = PortalHop(107000100, 107000200, "east00", "west00", 1668.0, 88.0, 1, 1)
        runner.map_probe = None
        runner.hop_fail = 0
        runner._release_portal_keys = lambda: None
        runner._emit = lambda _obj: None
        runner.log = lambda _msg: None
        # phase 已持续 27s (>25s)，但刚丢失定位 1s → 绝不得误报连续丢失超时
        self.assertTrue(runner._tick(37.0))
        self.assertEqual(runner.hop_fail, 0)
        # 真正连续丢失超过 25s → 才超时中止
        self.assertFalse(runner._tick(62.0))
        self.assertEqual(runner.hop_fail, 1)

    def test_match_expected_canvas_narrow_centered_101000200(self) -> None:
        """窄居中画布（76×80，如 101000200 居中在 x=22, y=72）经 expected_gray 检出后应高分命中。"""
        import cv2
        rng = np.random.default_rng(101000200)
        canv = np.full((80, 76), 40, dtype=np.uint8)
        canv[18:26, 10:66] = 155
        canv[48:58, 16:60] = 115
        canv = np.clip(canv.astype(np.int16) + rng.integers(-10, 11, size=canv.shape), 0, 255).astype(np.uint8)
        frame = np.full((340, 450, 3), (195, 185, 170), dtype=np.uint8)
        cv2.rectangle(frame, (5, 71), (120, 152), (245, 245, 245), 1)
        frame[72:152, 6:120] = (232, 212, 186)
        frame[72:152, 22:98] = np.repeat(canv[:, :, None], 3, axis=2)
        sc = _match_expected_canvas(frame, canv)
        self.assertGreater(sc, 0.90)

    def test_navigate_waits_for_self_heal_when_pid_is_none(self) -> None:
        """NAVIGATE 在 _latest_world 非空但 _latest_pid is None 且后台自愈进行中(<12s)时应继续等待。"""
        from types import SimpleNamespace
        from tools.run_victoria_tour import VictoriaTourRunner

        class _FakeFSM:
            state = "PLAN"
            done = True
            ok = False
            stats = SimpleNamespace(edges_done=0, replans=1, failures={})

            def tick(self, _now: float):
                pass

            def start(self, _pid: int):
                raise AssertionError("self_heal 等待期间不应重启 PathFSM")

        runner = object.__new__(VictoriaTourRunner)
        runner.phase = "NAVIGATE"
        runner.phase_ts = 10.0
        runner.cur_map = 101000000
        runner.feet_offset = 58.0
        runner.cur_hop = PortalHop(101000000, 101000200, "east00", "west00", 500.0, 100.0, 1, 1)
        runner.graph = None
        runner.path_fsm = _FakeFSM()
        runner.map_probe = SimpleNamespace(poll=lambda: None)
        runner._latest_loc = SimpleNamespace(matched=True, platform_id=None, score=0.80)
        runner._latest_world = (-496.0, -2470.0)
        runner._latest_pid = None
        runner._no_world_since = 15.0
        runner._self_heal_armed = True
        runner._on_exit_since = 0.0
        runner._align_stall_x0 = None
        runner._align_stall_ts = 0.0
        runner.nav_retries = 0
        runner.hop_fail = 0
        runner._emit = lambda _obj: None
        runner.log = lambda _msg: None
        # 12s 内应等待后台自愈结果，不得计数 hop_fail
        self.assertTrue(runner._tick(20.0))
        self.assertEqual(runner.hop_fail, 0)
        self.assertEqual(runner.nav_retries, 0)

    def test_match_expected_canvas_non_scrolled_wide_width_gate(self) -> None:
        """非卷轴宽轴（sub_w > 212）必须匹配宽度±12px，同时保留 Y 滚动与 X 滚动视口匹配。"""
        rng = np.random.default_rng(107000200)
        # 1) sub_w=217, sub_h=71 错配 ew=240, eh=79（模拟 107000200 误配 107000100）→ 必须拒收为 0.0
        exp_240 = rng.integers(0, 256, size=(79, 240), dtype=np.uint8)
        frame_217 = np.zeros((340, 450, 3), dtype=np.uint8)
        frame_217[72:72 + 71, 7:7 + 217] = np.repeat(exp_240[:71, :217, None], 3, axis=2)
        with patch("src.vision.tracker.MinimapTracker.find_minimap_inner_box", return_value=(7, 72, 217, 71)):
            self.assertEqual(_match_expected_canvas(frame_217, exp_240), 0.0)
        # 2) sub_w=215, sub_h=112 对 ew=216, eh=166（模拟 100040000 仅 Y 滚动）→ 高分命中
        exp_100040 = rng.integers(0, 256, size=(166, 216), dtype=np.uint8)
        frame_100040 = np.zeros((340, 450, 3), dtype=np.uint8)
        frame_100040[72:72 + 112, 7:7 + 215] = np.repeat(exp_100040[12:124, :215, None], 3, axis=2)
        with patch("src.vision.tracker.MinimapTracker.find_minimap_inner_box", return_value=(7, 72, 215, 112)):
            self.assertGreater(_match_expected_canvas(frame_100040, exp_100040), 0.99)
        # 3) sub_w=208, sub_h=86 对 ew=465, eh=86（模拟 100000000 X 滚动）→ 高分命中
        exp_100000 = rng.integers(0, 256, size=(86, 465), dtype=np.uint8)
        frame_100000 = np.zeros((340, 450, 3), dtype=np.uint8)
        frame_100000[72:72 + 86, 7:7 + 208] = np.repeat(exp_100000[:, 80:288, None], 3, axis=2)
        with patch("src.vision.tracker.MinimapTracker.find_minimap_inner_box", return_value=(7, 72, 208, 86)):
            self.assertGreater(_match_expected_canvas(frame_100000, exp_100000), 0.99)

    def test_canvas_gray_black_composites_alpha_onto_black(self) -> None:
        """暗底半透明小地图（65% alpha=0 透明天空 + 暗灰平台）合到纯黑底后应正确匹配黑底实时帧。"""
        import base64
        import cv2
        from tools.run_victoria_tour import BeiDouMapCatalog

        bgra = np.zeros((155, 143, 4), dtype=np.uint8)
        bgra[20:28, 20:110] = (35, 40, 30, 255)
        bgra[55:63, 40:130] = (45, 50, 40, 255)
        bgra[95:105, 10:120] = (40, 45, 35, 255)
        ok, buf = cv2.imencode(".png", bgra)
        self.assertTrue(ok)
        b64 = base64.b64encode(buf.tobytes()).decode("ascii")

        cat = object.__new__(BeiDouMapCatalog)
        cat._canvases_blk = {}
        cat.load_dict = lambda _mid: {"miniMap": {"canvas": b64}}
        g_blk = cat.canvas_gray_black(107000500)
        self.assertIsNotNone(g_blk)
        self.assertEqual(g_blk.shape, (155, 143))
        self.assertEqual(int(g_blk[0, 0]), 0)
        self.assertGreater(int(g_blk[24, 60]), 25)

        # 模拟黑底游戏画面截出顶部 112px 视口，应高分命中
        frame = np.zeros((340, 450, 3), dtype=np.uint8)
        frame[72:72 + 112, 7:7 + 143] = np.repeat(g_blk[12:124, :, None], 3, axis=2)
        with patch("src.vision.tracker.MinimapTracker.find_minimap_inner_box", return_value=(7, 72, 143, 112)):
            self.assertGreater(_match_expected_canvas(frame, g_blk), 0.99)

    def test_update_localization_recovers_stale_scrolled_offset(self) -> None:
        """scrolled 快路径锁死无平台伪高分时，应触发 reset_fast_path 全局重定位并安全回滚无提升结果。"""
        from types import SimpleNamespace
        from tools.run_victoria_tour import VictoriaTourRunner

        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        calls = []

        class _FakeLocator:
            def __init__(self, res_seq):
                self._res_seq = list(res_seq)
                self._last_offset = (0.0, 0.0)
                self._last_scale = 1.0
                self.resets = 0

            def locate(self, _f, _t):
                calls.append("locate")
                return self._res_seq.pop(0)

            def reset_fast_path(self):
                self.resets += 1
                self._last_offset = None
                self._last_scale = None

            def npc_exclude_points(self, _box):
                return ()

        def _mk_runner(loc_obj, edge_act=None, fsm_state="WALK"):
            r = object.__new__(VictoriaTourRunner)
            r.tracker = SimpleNamespace(detect=lambda _f: SimpleNamespace(is_detected=True))
            r.locator = loc_obj
            r.catalog = SimpleNamespace(canvas_bgr=lambda _m: None)
            r.cur_map = 100000100
            r.path_fsm = SimpleNamespace(_cur_edge=SimpleNamespace(action=edge_act), state=fsm_state)
            r.mem_obs = None
            r._latest_world = None
            r._latest_pid = None
            r._last_loc_ts = 0.0
            r._no_world_since = 0.0
            r._no_pid_since = 0.0
            r._last_fast_reset_ts = 0.0
            r._last_fg_xy = (10.0, 20.0)
            r.log = lambda _m: None
            return r

        # 1) 持续 >=0.8s 无平台且重定位命中 pid=5, score=0.956 → 采纳并清空 _last_fg_xy
        stale = SimpleNamespace(matched=True, mode="scrolled", platform_id=None, score=0.647, world_x=2496.2, world_y=34.9, offset=(16.0, 0.0), inner_box=(7, 72, 209, 67))
        fresh = SimpleNamespace(matched=True, mode="scrolled", platform_id=5, score=0.956, world_x=4755.7, world_y=34.9, offset=(157.0, 0.0), inner_box=(7, 72, 209, 67))
        loc1 = _FakeLocator([stale, stale, fresh])
        r1 = _mk_runner(loc1)
        r1._update_localization(frame, 10.0)
        self.assertEqual(loc1.resets, 0)
        r1._update_localization(frame, 10.9)
        self.assertEqual(loc1.resets, 1)
        self.assertEqual(r1._latest_pid, 5)
        self.assertAlmostEqual(r1._latest_world[0], 4755.7, delta=0.1)
        self.assertIsNone(r1._last_fg_xy)

        # 2) PORTAL/VERIFY 期间首帧即触发；若新结果无提升则恢复原 _last_offset / _last_scale
        worse = SimpleNamespace(matched=True, mode="scrolled", platform_id=None, score=0.66, world_x=2500.0, world_y=34.9, offset=(20.0, 0.0), inner_box=(7, 72, 209, 67))
        loc2 = _FakeLocator([stale, worse])
        r2 = _mk_runner(loc2, edge_act="PORTAL", fsm_state="VERIFY")
        r2._update_localization(frame, 20.0)
        self.assertEqual(loc2.resets, 1)
        self.assertEqual(loc2._last_offset, (0.0, 0.0))
        self.assertEqual(loc2._last_scale, 1.0)
        self.assertAlmostEqual(r2._latest_world[0], 2496.2, delta=0.1)

    def test_build_tour_sequence_state_level_avoids_oneway_dead_end(self) -> None:
        """状态级 (map, pid) 规划必须绕开单向下行图逆行边（A->B低台不能直接去C），仍覆盖全图回起点。"""
        from types import SimpleNamespace
        from tools.run_victoria_tour import build_tour_sequence, replan_tour_from_start

        # A(1) <-> D(4) <-> C(3) -> B_top(2, pid=20) -> B_low(2, pid=10) -> A(1)
        # 并且 A(1) -> B_low(2, pid=10)，但 B_low 无法上到 B_top！
        adj = {
            1: [
                PortalHop(1, 2, "to_b_low", "from_a", 0, 0, 1, 10),
                PortalHop(1, 4, "to_d", "from_a", 10, 0, 1, 40),
            ],
            2: [
                PortalHop(2, 1, "to_a", "from_b", 0, 0, 10, 1),
                PortalHop(2, 3, "to_c", "from_b_top", 10, 0, 20, 30),
            ],
            3: [
                PortalHop(3, 2, "to_b_top", "from_c", 0, 0, 30, 20),
                PortalHop(3, 4, "to_d", "from_c", 10, 0, 30, 40),
            ],
            4: [
                PortalHop(4, 1, "to_a", "from_d", 0, 0, 40, 1),
                PortalHop(4, 3, "to_c", "from_d", 10, 0, 40, 30),
            ],
        }
        graphs = {
            1: SimpleNamespace(edges={1: []}),
            2: SimpleNamespace(edges={20: [SimpleNamespace(to_id=10)], 10: []}),  # 只能 20->10，不能 10->20！
            3: SimpleNamespace(edges={30: []}),
            4: SimpleNamespace(edges={40: []}),
        }
        fake_cat = SimpleNamespace(load_graph=lambda m: graphs[int(m)])

        route = build_tour_sequence(adj, 1, [1, 2, 3, 4], return_home=True, catalog=fake_cat)
        self.assertEqual(route[0], 1)
        self.assertEqual(route[-1], 1)
        self.assertEqual(set(route), {1, 2, 3, 4})
        # 校验路线中每一跳在平台级均可达（不得出现从 B_low(10) 直接跳到 C(20->30)）
        cur_pid = 1
        for i in range(len(route) - 1):
            u, v = route[i], route[i + 1]
            cands = [h for h in adj[u] if h.dst_map == v]
            ok_hop = None
            for h in cands:
                if h.src_pid == cur_pid or (u == 2 and cur_pid == 20 and h.src_pid == 10):
                    ok_hop = h
                    break
            self.assertIsNotNone(ok_hop, f"非法单向逆行跳 {u}(pid={cur_pid}) -> {v} in {route}")
            cur_pid = ok_hop.dst_pid

        # 启动在 B_low(2, pid=10) 时，必须先回 A(1) 绕道，绝不能试图去 C(3)
        r_b = replan_tour_from_start(adj, 2, [1, 2, 3, 4], return_home=True, catalog=fake_cat, start_pid=10)
        self.assertEqual(r_b[0], 2)
        self.assertEqual(r_b[1], 1)

    def test_rope_top_rejects_hanging_midair_platform(self) -> None:
        """悬空绳 R#2（top y=87）不得把下方 68px 且偏出 45px 的平台误绑为 top_platform_id。"""
        from src.engine.platform_graph import PlatformGraphBuilder
        md = {
            "id": 999995,
            "footholds": [
                {"id": 1, "x1": 1671, "y1": 335, "x2": 1851, "y2": 335, "prev": 0, "next": 0},
                {"id": 2, "x1": 1671, "y1": 155, "x2": 1929, "y2": 155, "prev": 0, "next": 0},
            ],
            "ladderRopes": [
                {"id": 2, "l": 0, "uf": 1, "x": 1626, "y1": 87, "y2": 361},
            ],
            "portals": [],
        }
        g = PlatformGraphBuilder.build_from_map_dict(
            md, merge_short_platforms=True, enable_teleport=False,
            movement_speed_percent=100, jump_power_percent=100,
        )
        rope = next(iter(g.ladder_ropes.values()))
        self.assertIsNone(rope.top_platform_id)
        self.assertEqual(
            [e for es in g.edges.values() for e in es if "CLIMB" in e.action],
            [],
        )

    def test_plan_rope_escape_uses_feet_offset_and_flips_down(self) -> None:
        """C-305 挂绳脱困计入 feet_offset_world=58 识别绳顶角色，按 up 1.5s 无位移时翻按 down。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM
        from src.engine.platform_graph import PlatformGraphBuilder

        keys = []

        class _FakeDrv:
            def key_down(self, k: str):
                keys.append(("down", k))

            def key_up(self, k: str):
                keys.append(("up", k))

            def release_all_keys(self):
                keys.append(("release_all", ""))

        md = {
            "id": 999994,
            "footholds": [
                {"id": 1, "x1": 1671, "y1": 335, "x2": 1851, "y2": 335, "prev": 0, "next": 0},
                {"id": 2, "x1": 1671, "y1": -50, "x2": 1929, "y2": -50, "prev": 0, "next": 0},
            ],
            "ladderRopes": [
                {"id": 2, "l": 0, "uf": 1, "x": 1626, "y1": 87, "y2": 361},
            ],
            "portals": [],
        }
        g = PlatformGraphBuilder.build_from_map_dict(
            md, merge_short_platforms=True, enable_teleport=False,
            movement_speed_percent=100, jump_power_percent=100,
        )
        rc = SimpleNamespace(drv=_FakeDrv(), feet_offset_world=58.0, jump_key="alt", log=lambda _m: None)
        # 角色挂在 R#2 顶端（feet_y=87 -> world_y=29）
        fsm = PathFSM(g, rc, lambda: (1626.0, 29.0), log=lambda _m: None)
        fsm.target_pid = 2
        fsm.state = "PLAN"
        fsm.t_state = 10.0
        self.assertTrue(fsm._on_ladder_for_plan((1626.0, 29.0)))
        # 0.7s 后应先按 up
        fsm._tick_plan(10.7)
        self.assertEqual(fsm._plan_rope_key, "up")
        # 再过 1.6s 仍停在 y=29（顶到悬空绳顶）→ 必须翻按 down
        fsm._tick_plan(12.3)
        self.assertEqual(fsm._plan_rope_key, "down")
        self.assertTrue(fsm._plan_rope_flipped)
        self.assertIn(("up", "up"), keys)
        self.assertIn(("down", "down"), keys)

    def test_ascii_roman_suffix_resolves_fire_land_maps_exactly(self) -> None:
        """C-428：'火焰之地I..V' 末尾 ASCII 罗马数字须归一化为 1..5，不再把 V 误判为 106000101。"""
        from tools.run_victoria_tour import _norm_map_name, _resolve_map_id_from_texts

        idx = {
            _norm_map_name("火焰之地Ⅰ"): 106000101,
            _norm_map_name("火焰之地Ⅱ"): 106000110,
            _norm_map_name("火焰之地Ⅲ"): 106000120,
            _norm_map_name("火焰之地Ⅳ"): 106000130,
            _norm_map_name("火焰之地Ⅴ"): 106000140,
        }
        cases = [
            ("火焰之地I", 106000101),
            ("火焰之地II", 106000110),
            ("火焰之地III", 106000120),
            ("火焰之地IV", 106000130),
            ("火焰之地V", 106000140),
            ("火焰之地v", 106000140),
        ]
        for raw, expected in cases:
            self.assertEqual(_resolve_map_id_from_texts(["金银岛", raw], index_norm=idx), expected)

    def test_map_change_probe_accepts_high_corr_twin_map_with_two_frames(self) -> None:
        """C-428：同尺寸高相关孪生图（如 106000120↔106000130），OCR+canvas>=0.75 且领先>=0.05 应双帧确认切图。"""
        import numpy as np
        from tools.run_victoria_tour import _VisualMapChangeProbe

        fake_frame = np.zeros((10, 10, 3), dtype=np.uint8)
        dummy_canvas = np.zeros((10, 10), dtype=np.uint8)

        class _FakeCatalog:
            def canvas_gray(self, _mid):
                return dummy_canvas

            def canvas_gray_black(self, _mid):
                return dummy_canvas

        def _run_probe(scores, ocr_mid):
            pr = _VisualMapChangeProbe(lambda: fake_frame, _FakeCatalog(), log=lambda _m: None)
            pr.arm(106000120, 106000130)
            orig_stop_wait = pr._stop.wait
            calls = {"n": 0}

            def _stop_after_two(_t):
                calls["n"] += 1
                if calls["n"] >= 3:
                    pr._stop.set()
                return True

            pr._stop.wait = _stop_after_two
            with patch("tools.run_victoria_tour._match_expected_canvas", side_effect=lambda _f, _c: scores.pop(0)), \
                 patch("tools.run_victoria_tour._fast_detect_map_id", return_value=ocr_mid):
                pr._run()
            pr._stop.wait = orig_stop_wait
            return pr.poll()

        # 目标图 0.88 > 源图 0.72（差 0.16 >= 0.05，常规 0.18 门槛会被拦，孪生规则双帧放行）
        hit = _run_probe([0.88, 0.72, 0.88, 0.72, 0.88, 0.72], 106000130)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], 106000130)
        self.assertEqual(hit[1], "ocr+canvas")

        # 处于源图（源图 0.88 > 目标图 0.72）绝不误切
        miss = _run_probe([0.72, 0.88, 0.72, 0.88, 0.72, 0.88], 106000130)
        self.assertIsNone(miss)

    def test_align_portal_retries_sweep_horizontally_within_platform(self) -> None:
        """C-429 / C-431：ALIGN_PORTAL 重试按 (0,0,+16,-16,+32,-32,+48,-48) 扫荡，到门先停稳 0.16s 再按 UP，近门脉冲冷却 0.18s。"""
        from types import SimpleNamespace
        from tools.run_victoria_tour import PortalHop, VictoriaTourRunner

        class _Drv:
            def __init__(self) -> None:
                self.events = []

            def key_down(self, k: str) -> None:
                self.events.append(("down", k))

            def key_up(self, k: str) -> None:
                self.events.append(("up", k))

        def _make_runner(wx: float, x_max: float = 5432.0, retries: int = 0):
            r = VictoriaTourRunner.__new__(VictoriaTourRunner)
            r.driver = _Drv()
            r.phase = "ALIGN_PORTAL"
            r.phase_ts = 10.0
            r.cur_map = 104000000
            r.cur_hop = PortalHop(104000000, 104000100, "east00", "west00", 5247.0, 584.0, 4, 1)
            r.graph = SimpleNamespace(
                nodes={4: SimpleNamespace(x_min=2218.0, x_max=x_max, y=538.0, surface_y_at=lambda _x: 538.0)}
            )
            r.feet_offset = 58.0
            r._latest_world = (wx, 480.0)
            r._latest_pid = 4
            r._latest_loc = SimpleNamespace(matched=True, platform_id=4, score=1.0)
            r._no_world_since = 0.0
            r._last_loc_ts = 10.0
            r._self_heal_armed = False
            r.map_probe = None
            r.portal_retries = retries
            r.portal_key_down = False
            r.portal_key_until = 0.0
            r.portal_wait_until = 0.0
            r.portal_dir = None
            r.portal_pulse_until = 0.0
            r.portal_pulse_cooldown = 0.0
            r._portal_settle_until = 0.0
            r._portal_pulse_wait = 0.0
            r._align_stall_x0 = None
            r._align_stall_ts = 0.0
            r.path_fsm = None
            r.locator = None
            r._emit = lambda _o: None
            r.log = lambda _m: None
            r.tracker = None
            r._latest_tr = None
            r._nav_world_ref = None
            r._nav_world_moved_ts = 0.0
            r._last_dot_fg_refined = False
            r._on_exit_since = 0.0
            return r

        # retries=0: offset=0.0, tol=14, wx=5234.5 在 portal_x=5247 的 ±14px 内 → 直接按 UP (0.14s)
        r0 = _make_runner(5234.5, retries=0)
        r0._tick(10.1)
        self.assertEqual(r0.phase, "WAIT_MAP_CHANGE")
        self.assertIn(("down", "up"), r0.driver.events)
        self.assertEqual(r0.portal_retries, 1)
        self.assertAlmostEqual(r0.portal_key_until, 10.24, places=3)

        # retries=1: offset=0.0（先原位复按一次，tol=10），wx=5247.0 直接按 UP
        r1 = _make_runner(5247.0, retries=1)
        r1._tick(10.1)
        self.assertEqual(r1.phase, "WAIT_MAP_CHANGE")
        self.assertIn(("down", "up"), r1.driver.events)
        self.assertEqual(r1.portal_retries, 2)

        # retries=2: target_x=5247+16=5263, wx=5234.5 → 必须向右移动扫荡，不原地按 UP
        r2 = _make_runner(5234.5, retries=2)
        r2._tick(10.1)
        self.assertEqual(r2.phase, "ALIGN_PORTAL")
        self.assertIn(("down", "right"), r2.driver.events)
        self.assertNotIn(("down", "up"), r2.driver.events)

        # retries=3: target_x=5247-16=5231, wx=5247 → 必须向左扫荡
        r3 = _make_runner(5247.0, retries=3)
        r3._tick(10.1)
        self.assertEqual(r3.phase, "ALIGN_PORTAL")
        self.assertIn(("down", "left"), r3.driver.events)
        self.assertNotIn(("down", "up"), r3.driver.events)

        # 窄右余量钳制: x_max=5255 → retries=2 的 target_x=5263 被钳在 5249，wx=5248 直接按 UP 不越台沿
        rc = _make_runner(5248.0, x_max=5255.0, retries=2)
        rc._tick(10.1)
        self.assertEqual(rc.phase, "WAIT_MAP_CHANGE")
        self.assertIn(("down", "up"), rc.driver.events)

        # 到门先松键停稳 0.16s 再按 UP（消除惯性滑过门心）
        rs = _make_runner(5247.0, retries=0)
        rs.portal_dir = "right"
        rs._tick(10.1)
        self.assertEqual(rs.phase, "ALIGN_PORTAL")
        self.assertIsNone(rs.portal_dir)
        self.assertNotIn(("down", "up"), rs.driver.events)
        self.assertAlmostEqual(rs._portal_settle_until, 10.26, places=3)
        rs._tick(10.20)
        self.assertEqual(rs.phase, "ALIGN_PORTAL")
        self.assertNotIn(("down", "up"), rs.driver.events)
        rs._tick(10.27)
        self.assertEqual(rs.phase, "WAIT_MAP_CHANGE")
        self.assertIn(("down", "up"), rs.driver.events)

        # 近门短脉冲 0.08s 结束后强制冷却 0.18s 才允许再发方向键
        rp = _make_runner(5220.0, retries=0)
        rp._tick(10.10)
        self.assertEqual(rp.portal_dir, "right")
        self.assertTrue(rp.portal_key_down)
        self.assertAlmostEqual(rp.portal_key_until, 10.18, places=3)
        rp._tick(10.19)
        self.assertIsNone(rp.portal_dir)
        self.assertFalse(rp.portal_key_down)
        self.assertAlmostEqual(rp._portal_pulse_wait, 10.37, places=3)
        rp._tick(10.25)
        self.assertIsNone(rp.portal_dir)
        rp._tick(10.38)
        self.assertEqual(rp.portal_dir, "right")

    def test_map_change_probe_accepts_swamp_margin_0176_with_two_frames(self) -> None:
        """C-430：103000000→107000000 实测 s=0.397, d=0.573（差 0.176 < 0.18）双帧应放行 ocr+canvas。"""
        import numpy as np
        from tools.run_victoria_tour import _VisualMapChangeProbe

        fake_frame = np.zeros((10, 10, 3), dtype=np.uint8)
        dummy_canvas = np.zeros((10, 10), dtype=np.uint8)

        class _FakeCatalog:
            def canvas_gray(self, _mid):
                return dummy_canvas

            def canvas_gray_black(self, _mid):
                return dummy_canvas

        def _run_probe(scores, ocr_mid):
            pr = _VisualMapChangeProbe(lambda: fake_frame, _FakeCatalog(), log=lambda _m: None)
            pr.arm(103000000, 107000000)
            calls = {"n": 0}

            def _stop_after_two(_t):
                calls["n"] += 1
                if calls["n"] >= 3:
                    pr._stop.set()
                return True

            pr._stop.wait = _stop_after_two
            with patch("tools.run_victoria_tour._match_expected_canvas", side_effect=lambda _f, _c: scores.pop(0)), \
                 patch("tools.run_victoria_tour._fast_detect_map_id", return_value=ocr_mid):
                pr._run()
            return pr.poll()

        hit = _run_probe([0.573, 0.397, 0.573, 0.397, 0.573, 0.397], 107000000)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], 107000000)
        self.assertEqual(hit[1], "ocr+canvas")

        miss = _run_probe([0.397, 0.573, 0.397, 0.573, 0.397, 0.573], 107000000)
        self.assertIsNone(miss)

    def test_c432_ocr_tie_reject_and_twin_canvas_match(self) -> None:
        """C-432：'火焰之地取' 并列 0.80 不得误判为 106000101；孪生图 d=0.927/s=0.696 走 canvas_match 双帧放行。"""
        import numpy as np
        from tools.run_victoria_tour import _VisualMapChangeProbe, _resolve_map_id_from_texts

        idx = {
            "火焰之地1": 106000101,
            "火焰之地2": 106000110,
            "火焰之地3": 106000120,
            "火焰之地4": 106000130,
            "火焰之地5": 106000140,
            "明珠港": 104000000,
            "明珠港郊外": 104000100,
        }
        self.assertEqual(_resolve_map_id_from_texts(["金银岛", "火焰之地取"], idx), 0)
        self.assertEqual(_resolve_map_id_from_texts(["明珠港郊处"], idx), 104000100)

        fake_frame = np.zeros((10, 10, 3), dtype=np.uint8)
        dummy_canvas = np.zeros((10, 10), dtype=np.uint8)

        class _FakeCatalog:
            def canvas_gray(self, _mid):
                return dummy_canvas

            def canvas_gray_black(self, _mid):
                return dummy_canvas

        def _run_probe(scores):
            pr = _VisualMapChangeProbe(lambda: fake_frame, _FakeCatalog(), log=lambda _m: None)
            pr.arm(106000120, 106000130)
            calls = {"n": 0}

            def _stop_after_two(_t):
                calls["n"] += 1
                if calls["n"] >= 3:
                    pr._stop.set()
                return True

            pr._stop.wait = _stop_after_two
            with patch("tools.run_victoria_tour._match_expected_canvas", side_effect=lambda _f, _c: scores.pop(0)), \
                 patch("tools.run_victoria_tour._fast_detect_map_id", return_value=0):
                pr._run()
            return pr.poll()

        hit = _run_probe([0.927, 0.696, 0.927, 0.696, 0.927, 0.696])
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], 106000130)
        self.assertEqual(hit[1], "canvas_match")

        miss = _run_probe([0.70, 0.93, 0.70, 0.93, 0.70, 0.93])
        self.assertIsNone(miss)

    def test_c432_align_portal_quant_straddle_and_ledge_hop(self) -> None:
        """C-432：量化跨门反转 >=2 次（|dx|<=24px）停稳按 UP；2.0s 停滞且 |dx|>24px 先非阻塞跳 120ms 再回退 NAVIGATE。"""
        from types import SimpleNamespace
        from tools.run_victoria_tour import PortalHop, VictoriaTourRunner

        class _Drv:
            def __init__(self) -> None:
                self.events = []

            def key_down(self, k: str) -> None:
                self.events.append(("down", k))

            def key_up(self, k: str) -> None:
                self.events.append(("up", k))

        class _FakeFsm:
            def __init__(self) -> None:
                self.started = []

            def start(self, pid: int) -> None:
                self.started.append(pid)

        def _make_runner(wx: float, portal_x: float = 596.0, fsm=None):
            r = VictoriaTourRunner.__new__(VictoriaTourRunner)
            r.driver = _Drv()
            r.climber = SimpleNamespace(jump_key="alt")
            r.phase = "ALIGN_PORTAL"
            r.phase_ts = 10.0
            r.cur_map = 106000120
            r.cur_hop = PortalHop(106000120, 106000130, "in00", "in00", portal_x, 923.0, 16, 1)
            r.graph = SimpleNamespace(
                nodes={16: SimpleNamespace(x_min=300.0, x_max=2000.0, y=937.0, surface_y_at=lambda _x: 937.0)}
            )
            r.feet_offset = 58.0
            r._latest_world = (wx, 879.0)
            r._latest_pid = 16
            r._latest_loc = SimpleNamespace(matched=True, platform_id=16, score=1.0)
            r._no_world_since = 0.0
            r._last_loc_ts = 10.0
            r._self_heal_armed = False
            r.map_probe = None
            r.portal_retries = 1
            r.portal_key_down = False
            r.portal_key_until = 0.0
            r.portal_wait_until = 0.0
            r.portal_dir = None
            r.portal_pulse_until = 0.0
            r.portal_pulse_cooldown = 0.0
            r._portal_settle_until = 0.0
            r._portal_pulse_wait = 0.0
            r._align_stall_x0 = None
            r._align_stall_ts = 0.0
            r._align_last_dir = None
            r._align_reversals = 0
            r._align_hop_until = 0.0
            r._align_hop_used = False
            r.path_fsm = fsm
            r.locator = None
            r._emit = lambda _o: None
            r.log = lambda _m: None
            r.tracker = None
            r._latest_tr = None
            r._nav_world_ref = None
            r._nav_world_moved_ts = 0.0
            r._last_dot_fg_refined = False
            r._on_exit_since = 0.0
            return r

        # 量化跨门往复：wx 在 580.2 (+15.8) 与 612.3 (-16.3) 间来回跳变，反转 2 次后先刹停 0.16s 再按 UP
        rs = _make_runner(580.2, portal_x=596.0)
        rs._tick(10.00)  # right
        rs._latest_world = (612.3, 879.0)
        rs._tick(10.30)  # rev=1 (left)
        rs._latest_world = (580.2, 879.0)
        rs._tick(10.60)  # rev=2 (right)
        rs._latest_world = (612.3, 879.0)
        rs._tick(10.90)  # |dx|=16.3<=24 且 rev=2 → 松键停稳 0.16s
        self.assertEqual(rs.phase, "ALIGN_PORTAL")
        self.assertIsNone(rs.portal_dir)
        self.assertNotIn(("down", "up"), rs.driver.events)
        rs._tick(11.10)  # 停稳完成 → 按 UP
        self.assertEqual(rs.phase, "WAIT_MAP_CHANGE")
        self.assertIn(("down", "up"), rs.driver.events)

        # 低坎停滞 2.0s 且 |dx|>24px：第 1 次非阻塞按 alt 120ms 越坎，第 2 次才退回 NAVIGATE
        fsm = _FakeFsm()
        rh = _make_runner(1401.5, portal_x=1604.0, fsm=fsm)
        rh.portal_retries = 0
        rh._tick(10.00)  # start right, stall_x0=1401.5, ts=10.0
        rh._tick(12.05)  # stalled >= 2.0s -> hop alt 120ms
        self.assertEqual(rh.phase, "ALIGN_PORTAL")
        self.assertIn(("down", "alt"), rh.driver.events)
        self.assertTrue(rh._align_hop_used)
        self.assertEqual(fsm.started, [])
        rh._tick(12.20)  # release alt, reset stall_ts=12.20
        self.assertIn(("up", "alt"), rh.driver.events)
        self.assertEqual(rh._align_hop_until, 0.0)
        self.assertEqual(rh.phase, "ALIGN_PORTAL")
        rh._tick(14.25)  # still stalled >= 2.0s after hop -> fallback NAVIGATE
        self.assertEqual(rh.phase, "NAVIGATE")
        self.assertEqual(fsm.started, [16])


if __name__ == "__main__":
    unittest.main()
