"""C-453: 冰峰雪域(211000000) -> 天空之城(200000000) 跨图无传送门寻路回归单测。"""
from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.run_navigate import UnifiedMapCatalog, build_cross_map_route
from tools.run_victoria_tour import VictoriaTourRunner, _match_expected_canvas


class TestC453OrbisTowerNav(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = UnifiedMapCatalog(
            speed_pct=105.0, jump_pct=112.0, enable_teleport=False
        )

    def test_211000200_overpass_split_and_zero_residual(self) -> None:
        """双层立交(y=154 上层甲板 vs y=334 下层谷底)不得因单向 Y 汇合合并为同一平台。"""
        g = self.catalog.load_graph(211000200)
        upper = g.find_player_platform(1282.0, 116.0 + 38.0)
        self.assertIsNotNone(upper)
        assert upper is not None
        self.assertAlmostEqual(upper.surface_y_at(1282.0), 154.0, delta=2.0)

        lower = g.find_player_platform(1282.0, 334.0)
        self.assertIsNotNone(lower)
        assert lower is not None
        self.assertNotEqual(upper.id, lower.id)

        west = g.find_player_platform(-1584.0, 33.0)
        self.assertIsNotNone(west)
        assert west is not None
        path = g.find_path(upper.id, west.id, allow_portal=False)
        self.assertTrue(path, f"211000200 P#{upper.id}->P#{west.id} 应有非传送门路径")

    def test_narrow_overlap_directional_jumps(self) -> None:
        """2.0 < overlap < 20.0 错位台阶应生成方向斜跳边（200082100 与 200081000）。"""
        g1 = self.catalog.load_graph(200082100)
        edges_1 = [e for e in g1.edges.get(3, []) if e.to_id == 4]
        self.assertTrue(edges_1, "200082100 P#3->P#4 (ov=3px) 应生成方向跳边")

        g12 = self.catalog.load_graph(200081000)
        edges_12 = [e for e in g12.edges.get(7, []) if e.to_id == 8]
        self.assertTrue(edges_12, "200081000 P#7->P#8 (ov=11px) 应生成方向跳边")

    def test_all_23_orbis_hops_reachable_without_portals(self) -> None:
        """211000000 -> 200000000 全部 23 跳在 allow_portal=False 下均存在可行路径。"""
        route, _ = build_cross_map_route(self.catalog, 211000000, 200000000)
        self.assertEqual(len(route), 24)
        self.assertEqual(route[0], 211000000)
        self.assertEqual(route[-1], 200000000)

        for i in range(len(route) - 1):
            sm, dm = route[i], route[i + 1]
            g = self.catalog.load_graph(sm)
            md = self.catalog.load_dict(sm)
            if i == 0:
                src_pids = [1]
            else:
                prev_m = route[i - 1]
                in_portals = [
                    p for p in md.get("portals", [])
                    if int(p.get("tm", 999999999)) == prev_m
                ]
                src_pids = []
                for p in in_portals:
                    n = g.find_player_platform(float(p["x"]), float(p["y"]))
                    if n is not None and n.id not in src_pids:
                        src_pids.append(n.id)
            hops = self.catalog.portals_between(sm, dm)
            ok = any(
                sp == h.src_pid or g.find_path(sp, h.src_pid, allow_portal=False)
                for sp in src_pids
                for h in hops
            )
            self.assertTrue(
                ok, f"hop#{i+1} {sm}->{dm} src={src_pids} 无法在不坐图内传送门下到达出口"
            )

    def test_unity_scrolled_88px_canvas_match(self) -> None:
        """怀旧服 Unity 垂直滚动小地图视口约 88px 高（如通天塔 91x198 裁为 91x88）应高分命中。"""
        rng = np.random.default_rng(7)
        expected = rng.integers(0, 256, size=(198, 91), dtype=np.uint8)
        frame = np.zeros((340, 450, 3), dtype=np.uint8)
        frame[79:79 + 88, 18:18 + 91] = np.repeat(expected[110:198, :, None], 3, axis=2)
        with patch(
            "src.vision.tracker.MinimapTracker.find_minimap_inner_box",
            return_value=(18, 79, 91, 88),
        ):
            self.assertGreater(_match_expected_canvas(frame, expected), 0.99)
        # 含左右各 2px 描边（sub_w = ew + 4）时，居中裁边后仍应高分命中
        with patch(
            "src.vision.tracker.MinimapTracker.find_minimap_inner_box",
            return_value=(16, 79, 95, 88),
        ):
            self.assertGreater(_match_expected_canvas(frame, expected), 0.99)

    def test_narrow_vertical_scroll_minimap_tracker(self) -> None:
        """模拟通天塔 2 层(46x140)底部 88px 垂直卷轴居中视图，MinimapTracker 应精准定位。"""
        import cv2
        from src.vision.tracker import MinimapTracker

        rng = np.random.default_rng(19)
        canvas = rng.integers(20, 200, size=(140, 46), dtype=np.uint8)
        frame = np.full((360, 450, 3), 235, dtype=np.uint8)
        # 外框 (8, 78, 110, 90)（带 1px 深色边框，模拟游戏小地图窗口）居中放置 46x88 底部切片
        true_bx, true_by = 40, 79
        frame[78:78 + 90, 8:8 + 110] = (230, 235, 240)
        cv2.rectangle(frame, (8, 78), (8 + 109, 78 + 89), (60, 60, 60), 1)
        frame[true_by:true_by + 88, true_bx:true_bx + 46] = np.repeat(
            canvas[140 - 88:140, :, None], 3, axis=2
        )
        tr = MinimapTracker()
        tr.set_expected_canvas_image(canvas, identity=200082000)
        res = tr.detect(frame)
        self.assertIsNotNone(res.inner_box)
        assert res.inner_box is not None
        bx, by, bw, bh = res.inner_box
        self.assertLessEqual(abs(bx - true_bx), 1, f"bx={bx} vs {true_bx}")
        self.assertLessEqual(abs(by - true_by), 1, f"by={by} vs {true_by}")
        self.assertEqual(bw, 46)
        self.assertGreaterEqual(bh, 86)

    def test_runner_disables_in_map_portal_flag(self) -> None:
        """VictoriaTourRunner(allow_in_map_portal=False) 应透传至 PathFSM.allow_portal。"""
        runner = VictoriaTourRunner(
            catalog=self.catalog,
            cap=MagicMock(),
            driver=MagicMock(),
            tour_maps=[211000000, 211000200],
            preview=False,
            allow_in_map_portal=False,
            log=lambda _m: None,
        )
        self.assertFalse(runner.allow_in_map_portal)
        try:
            runner._load_map_stack(211000000)
            self.assertIsNotNone(runner.path_fsm)
            assert runner.path_fsm is not None
            self.assertFalse(runner.path_fsm.allow_portal)
        finally:
            if runner.sensor is not None:
                runner.sensor.stop()

    def test_pathfsm_climb_done_clears_vx_and_edge_brake_guard(self) -> None:
        """爬绳结束清零残余横速，且距崖边 <28px 时跳过向外刹车防推下窄台。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200082100)
        drv = MagicMock()
        rc = SimpleNamespace(drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt")
        fsm = PathFSM(g, rc, lambda: (-145.0, 2036.0), log=lambda _m: None, allow_portal=False)
        fsm.edge = [e for e in g.edges[2] if e.to_id == 3][0]
        fsm._wx_vx = -80.0
        fsm._wx_vx_at = 10.0
        fsm._wx_last = -150.0
        fsm._last_walk_dir = "left"
        fsm._record_climb_done(11.0)
        self.assertEqual(fsm._wx_vx, 0.0)
        self.assertIsNone(fsm._wx_vx_at)
        self.assertIsNone(fsm._wx_last)
        self.assertIsNone(fsm._last_walk_dir)

        # P#2 x=[-193, -133]；wx=-145 距右沿 12px < 28px，即便有向左残速 -80px/s 也不得按 right 向外刹车
        fsm._wx_vx = -80.0
        fsm._jump_stage = 0
        fsm._jump_brake_done = False
        fsm._jump_brake_at = 0.0
        fsm.world_fn = lambda: (-145.0, 2036.0)
        fsm._world_cache = None
        fsm._tick_jump(12.0)
        drv.key_down.assert_not_called()
        self.assertTrue(fsm._jump_brake_done)

    def test_pathfsm_plan_tight_edge_beats_nearby_rope(self) -> None:
        """wp=(-138, 818) 脚底紧贴 P#13=[-124,-70], y=851 时应直接命中 #13 而非被 LR#7 劫持。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200082100)
        drv = MagicMock()
        rc = SimpleNamespace(drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt")
        fsm = PathFSM(g, rc, lambda: (-138.0, 818.0), log=lambda _m: None, allow_portal=False)
        fsm.target_pid = 21
        fsm._stable_pid = 14
        fsm.state = "PLAN"
        fsm.t_state = 10.0
        fsm._tick_plan(10.6)
        self.assertEqual(fsm.state, "WALK")
        self.assertEqual(fsm._stable_pid, 13)
        drv.key_down.assert_not_called()

    def test_200082100_rope_bottom_platform_binding(self) -> None:
        """200082100 绳底承重平台应优先绑定绳轴正下方平台（LR#9->P#12, LR#11->P#19）。"""
        g = self.catalog.load_graph(200082100)
        self.assertEqual(g.ladder_ropes[9].bottom_platform_id, 12)
        self.assertEqual(g.ladder_ropes[11].bottom_platform_id, 19)

    def test_climb_off_platform_runup_and_cross_release(self) -> None:
        """台外窄台(dist_edge=34px)助跑应安全钳制在 [0.08, 0.12]，且台外绳 TIER_CROSS 不早松方向。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200082100)
        drv = MagicMock()
        rc = SimpleNamespace(drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt", log=lambda _m: None)
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = -32.0
        s.st.top_y = 441.0
        s.st.bottom_y = 866.0
        sx, runup = s._clamp_off_platform_runup(-104.0, 0.25, "right", -32.0, -124.0, -70.0, -104.0, -90.0)
        self.assertGreaterEqual(runup, 0.08)
        self.assertLessEqual(runup, 0.12, f"台外窄台助跑过长易踩空: {runup}")
        self.assertLessEqual(sx, -90.0)

        # 台外悬空绳（rope=-32 > plat_hi=-70）：TIER_CROSS 禁止早松方向键
        s._plat_lo = -124.0
        s._plat_hi = -70.0
        s._tier_plan = {
            "tier": "wide", "side": "left", "dir_to_rope": "right",
            "avail_left": 72.0, "avail_right": 0.0,
        }
        s.st.y0_world = 813.0
        s.st.held_dir = "right"
        s._tier_dir_released = False
        s._tier_cross_until = 20.0
        s._sense = lambda _now: ((None, None), None, (-20.0, 773.0))
        s._rope_above = lambda _now, _ex: None
        s._tick_tier_cross(10.0)
        self.assertFalse(s._tier_dir_released)

    def test_climb_tier_retry_aborts_on_drop_layer(self) -> None:
        """_tier_retry_or_abort 检测到已掉离源台（wy=1026 vs start_plat.y=851）应立即中止。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200082100)
        drv = MagicMock()
        rc = SimpleNamespace(drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt", log=lambda _m: None)
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = -32.0
        s.st.top_y = 441.0
        s.st.bottom_y = 866.0
        s.st.start_platform = 13
        s._tier_plan = {"tier": "wide", "side": "left"}
        s._dropped_layer = lambda: False
        s._tier_retry_or_abort(10.0, (-38.0, 1026.0))
        self.assertTrue(s.done)
        self.assertFalse(s.ok)

    def test_climb_quantized_top_hold_on_destination_platform(self) -> None:
        """16px 量化导致 feet_wy=dst_y+15px（超 +8px 但 <=+20px）且停稳 >=0.45s 时应切 TOP_HOLD。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081400)
        drv = MagicMock()
        rc = SimpleNamespace(
            drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _wp: 8, log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = -29.0
        s.st.top_y = 851.0
        s.st.bottom_y = 1020.0
        s.st.start_platform = 1
        s.st.dst_platform = 8
        s.st.phase = "HOLD"
        s.st.t_phase = 0.0
        s.st.y0_world = 906.0
        s.st.best_y_world = 826.0
        s.st.last_progress = 1.0
        s._hold_verified = True
        s._hold_wy_ref = 826.0
        s._hold_wy_since = 1.0
        s._tier_active = False
        s._sense = lambda _now: ((None, None), None, (-37.0, 826.0))
        s._rope_above = lambda _now, _ex: False
        # P#8.y = 849, feet_wy = 826+38 = 864 = dst_y + 15px, wy 停稳 0.6s >= 0.45s
        s._tick_hold(1.6)
        self.assertEqual(s.st.phase, "TOP_HOLD")

    def test_directional_jump_accounts_for_speed_pct(self) -> None:
        """_best_directional_foothold_jump 应按 character_speed_pct 缩放水平速度（105% 起跳点 <= 100%）。"""
        cat_100 = UnifiedMapCatalog(speed_pct=100.0, jump_pct=112.0, enable_teleport=False)
        cat_105 = UnifiedMapCatalog(speed_pct=105.0, jump_pct=112.0, enable_teleport=False)
        g100 = cat_100.load_graph(200081400)
        g105 = cat_105.load_graph(200081400)
        e100 = [e for e in g100.edges[10] if e.to_id == 12 and e.action == "JUMP_RIGHT"][0]
        e105 = [e for e in g105.edges[10] if e.to_id == 12 and e.action == "JUMP_RIGHT"][0]
        self.assertLessEqual(
            float(e105.takeoff_x), float(e100.takeoff_x),
            f"105% 移速起跳点不应比 100% 更靠右: {e105.takeoff_x} vs {e100.takeoff_x}",
        )

    def test_climb_dropped_layer_ignores_airborne_apex_baseline(self) -> None:
        """直跳顶点(wy=658 vs P#11.y=763, plat_wy≈725)不得采纳为掉落基准 start_wy。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081400)
        cur_w = [(-165.0, 658.0)]
        rc = SimpleNamespace(
            drv=MagicMock(), graph=g, feet_offset_world=38.0, jump_key="alt",
            world_fn=lambda: cur_w[0], log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.start_platform = 11
        s._start_wy = None
        s._start_wy_hist = []
        s._start_wy_last = None
        for _ in range(5):
            self.assertFalse(s._dropped_layer())
        self.assertIsNone(s._start_wy)
        # 回到源平台高度但微偏平台外（跳过 _is_on_start_platform）正常建立基准
        s._is_on_start_platform = lambda _wp: False
        cur_w[0] = (-220.0, 738.0)
        for _ in range(s.DROP_BASE_MIN_SAMPLES):
            s._dropped_layer()
        self.assertAlmostEqual(float(s._start_wy), 738.0, delta=1.0)

    def test_climb_narrow_off_rope_back_margin_and_walk_reversal_guard(self) -> None:
        """P#12=[-142,-88] 到 LR#7 x=-155：背崖侧放宽至 10px（start_x=-98），且量化震荡反转 2 次立即转 TIER_STILL。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081200)
        drv = MagicMock()
        cur_w = [(-117.0, -254.0)]
        rc = SimpleNamespace(
            drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
            world_fn=lambda: cur_w[0], log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = -155.0
        s._plat_lo = -142.0
        s._plat_hi = -88.0
        sx, runup = s._clamp_off_platform_runup(
            -108.0, 0.20, "left", -155.0, -142.0, -88.0, -122.0, -108.0
        )
        self.assertAlmostEqual(sx, -98.0, delta=0.5)
        self.assertGreaterEqual(sx - (-142.0), 40.0)
        self.assertLessEqual(runup, 0.12)

        # 验证 9px 容差直接收敛（wx=-101 距 -98 仅 3px，wx=-117 距 -108 仅 9px）
        s._tier_plan = {"tier": "ultra_narrow", "start_x": -108.0}
        s.st.phase = "TIER_WALK"
        s.st.t_phase = 0.0
        s._tier_walk_last_x = None
        s._tier_walk_last_dir = None
        s._tier_walk_reversals = 0
        cur_w[0] = (-117.0, -254.0)
        s._tick_tier_walk(0.1)
        self.assertEqual(s.st.phase, "TIER_STILL")

        # 验证即使量化网格跨过 9px（target=-108, -118 ↔ -98 距 10px），反转 2 次后立刻转 TIER_STILL
        s.st.phase = "TIER_WALK"
        s._tier_walk_last_dir = None
        s._tier_walk_reversals = 0
        s._tier_walk_last_x = None
        cur_w[0] = (-118.0, -254.0)
        s._tick_tier_walk(0.2)
        self.assertEqual(s.st.phase, "TIER_WALK")
        cur_w[0] = (-98.0, -254.0)
        s._tick_tier_walk(0.3)
        self.assertEqual(s.st.phase, "TIER_WALK")
        cur_w[0] = (-118.0, -254.0)
        s._tick_tier_walk(0.4)
        self.assertEqual(s.st.phase, "TIER_STILL")

    def test_tier_enter_hold_preserves_pre_cross_y0_world(self) -> None:
        """TIER_CROSS 期间已爬升 126px 时，_tier_enter_hold 不得覆盖地面基线 y0_world，确保 HOLD 正确判到顶。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081200)
        drv = MagicMock()
        rc = SimpleNamespace(
            drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _wp: 16, log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = 77.0
        s.st.top_y = -379.0
        s.st.bottom_y = -242.0
        s.st.start_platform = 13
        s.st.dst_platform = 16
        s.st.y0_world = -264.0
        s.st.best_y_world = -264.0
        s._tier_active = True
        s._tier_enter_hold(1.0, (77.0, -390.0))
        self.assertAlmostEqual(float(s.st.y0_world), -264.0, delta=0.1)
        self.assertAlmostEqual(float(s.st.best_y_world), -390.0, delta=0.1)
        self.assertEqual(s.st.phase, "HOLD")

        s._sense = lambda _now: ((None, None), None, (77.0, -422.0))
        s._rope_above = lambda _now, _ex: False
        s._tick_hold(1.2)
        self.assertEqual(s.st.phase, "TOP_HOLD")

    def test_plan_tiered_approach_blocks_direct_for_off_platform_rope(self) -> None:
        """台外绳（如 P#12=[-142,-88] 左侧 13px 的 LR#7 x=-155）严禁返回 TIER_DIRECT。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081200)
        rc = SimpleNamespace(
            drv=MagicMock(), graph=g, feet_offset_world=38.0, jump_key="alt", log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        p_off = s.plan_tiered_approach(-141.0, -155.0, -142.0, -88.0, allow_direct=True)
        self.assertNotEqual(p_off["tier"], "direct")
        self.assertEqual(p_off["dir_to_rope"], "left")

        p_on = s.plan_tiered_approach(-110.0, -115.0, -142.0, -88.0, allow_direct=True)
        self.assertEqual(p_on["tier"], "direct")

    def test_hold_top_quantized_adjacent_ledge_enters_top_hold(self) -> None:
        """16px X 量化偏 8px 导致 platform_of 落到邻台时，只要在目标高度停稳且距绳轴 <=32px，也应进入 TOP_HOLD。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081200)
        drv = MagicMock()
        rc = SimpleNamespace(
            drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _wp: 17, log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = 77.0
        s.st.top_y = -379.0
        s.st.bottom_y = -242.0
        s.st.start_platform = 13
        s.st.dst_platform = 16
        s.st.phase = "HOLD"
        s.st.t_phase = 0.0
        s.st.y0_world = -310.0
        s.st.best_y_world = -422.0
        s.st.last_progress = 1.0
        s._hold_verified = True
        s._hold_wy_ref = -422.0
        s._hold_wy_since = 1.0
        s._tier_active = False
        # P#16.y = -381, feet_wy = -422 + 38 = -384（区间 [-405, -361]），wx=51 距 rope_x=77 为 26px <= 32px
        # rise = 112 >= 137 * 0.70 (95.9)，但故意设为 < 0.85 * 137 (116.45) 以验证量化邻台分支本身生效
        s._sense = lambda _now: ((None, None), None, (51.0, -422.0))
        s._rope_above = lambda _now, _ex: False
        s._tick_hold(1.6)
        self.assertEqual(s.st.phase, "TOP_HOLD")

    def test_off_platform_narrow_ledge_runup_symmetry(self) -> None:
        """200081200 P#13=[6,60]->LR#8 x=77 (105%/112%) 不得被压到 0.08s，应与 P#12->LR#7 对称 >=0.115s。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081200)
        rc = SimpleNamespace(
            drv=MagicMock(), graph=g, feet_offset_world=38.0, jump_key="alt", log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        p_left = s.plan_tiered_approach(-117.0, -155.0, -142.0, -88.0, allow_direct=True)
        p_right = s.plan_tiered_approach(35.0, 77.0, 6.0, 60.0, allow_direct=True)
        self.assertGreaterEqual(float(p_left["runup_sec"]), 0.115)
        self.assertGreaterEqual(float(p_right["runup_sec"]), 0.115, f"P#13->LR#8 助跑被压过短: {p_right}")

    def test_island_direct_tier_walk_uses_short_pulse_and_edge_guard(self) -> None:
        """island_direct 孤岛走位必须使用 50~85ms 短脉冲 + 0.22s 停稳窗，且距崖沿 <=16px 触发止步保护。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081200)
        drv = MagicMock()
        cur_w = [(-29.0, -515.0)]
        rc = SimpleNamespace(
            drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
            world_fn=lambda: cur_w[0], log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s._plat_lo = -61.0
        s._plat_hi = -20.0
        s.st.rope_world_x = -44.0
        s._tier_plan = {"tier": "island_direct", "start_x": -44.0}
        s.st.phase = "TIER_WALK"
        s.st.t_phase = 1.0
        s._tier_walk_last_x = None
        s._tier_walk_progress_at = 1.0
        s._tier_pulse_key = None
        s._tier_pulse_up_at = 0.0
        s._tier_pulse_ready_at = 0.0

        # wx=-29 距左沿 32px > 16px，d=-15 -> 发 left 短脉冲（hold = 15/220 = 0.068s）
        s._tick_tier_walk(1.0)
        drv.key_down.assert_called_once_with("left")
        self.assertEqual(s._tier_pulse_key, "left")
        self.assertGreaterEqual(s._tier_pulse_up_at - 1.0, 0.050)
        self.assertLessEqual(s._tier_pulse_up_at - 1.0, 0.085)

        # 未到松键时刻不松键；到点后松键并进入 0.22s 停稳窗
        s._tick_tier_walk(1.03)
        drv.key_up.assert_not_called()
        s._tick_tier_walk(1.08)
        drv.key_up.assert_called_once_with("left")
        self.assertIsNone(s._tier_pulse_key)
        self.assertAlmostEqual(s._tier_pulse_ready_at, 1.30, delta=0.005)

        # 停稳窗内不重复发键
        drv.key_down.reset_mock()
        s._tick_tier_walk(1.20)
        drv.key_down.assert_not_called()

        # 停稳窗结束后若 wx=-47（距左沿 14px <= 16px）触发止步保护直接进 TIER_STILL
        s._tier_plan = {"tier": "island_direct", "start_x": -58.0}
        cur_w[0] = (-47.0, -515.0)
        s._tick_tier_walk(1.35)
        self.assertEqual(s.st.phase, "TIER_STILL")
        drv.key_down.assert_not_called()

    def test_walk_drop_requires_10px_past_platform_edge(self) -> None:
        """14->12 WALK_LEFT_DROP（P#14.x_min=-76）：wx=-77 不误判走出边缘，wx=-87 才松键转 VERIFY。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200081200)
        drv = MagicMock()
        cur_w = [(-77.0, -278.0)]
        rc = SimpleNamespace(drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt")
        fsm = PathFSM(g, rc, lambda: cur_w[0], log=lambda _m: None, allow_portal=False)
        edge = [e for e in g.edges[14] if e.to_id == 12 and e.action == "WALK_LEFT_DROP"][0]
        fsm.edge = edge
        fsm.state = "WALK"
        fsm.t_state = 10.0
        fsm._walk_target = float(edge.trigger_x) - fsm.WALK_DROP_PAST_PX
        fsm._walk_dir = "left"
        fsm._stable_pid = 14
        fsm._world_cache = None
        fsm._tick_walk(10.1)
        self.assertEqual(fsm.state, "WALK")

        cur_w[0] = (-90.0, -278.0)
        fsm._world_cache = None
        fsm._tick_walk(10.2)
        self.assertEqual(fsm.state, "VERIFY")

    def test_jump_model_high_jump_pct_not_clipped_at_half_second(self) -> None:
        """105% 移速 / 112% 跳跃力下 200081200 34->35 起跳点 >=24.5、33->34 起跳点 <=-52.0。"""
        g = self.catalog.load_graph(200081200)
        e34_35 = [e for e in g.edges[34] if e.to_id == 35 and e.takeoff_x is not None][0]
        e33_34 = [e for e in g.edges[33] if e.to_id == 34 and e.takeoff_x is not None][0]
        self.assertGreaterEqual(float(e34_35.takeoff_x), 24.5, f"34->35 takeoff_x={e34_35.takeoff_x}")
        self.assertLessEqual(float(e33_34.takeoff_x), -52.0, f"33->34 takeoff_x={e33_34.takeoff_x}")

    def test_verify_accepts_quantized_tight_edge_landing_on_target(self) -> None:
        """33->34 落地 wx=51, wy=-1398（距 P#34.x_max=45 仅 6px）稳定 0.35s 后 VERIFY 应判成功。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200081200)
        drv = MagicMock()
        rc = SimpleNamespace(drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt")
        fsm = PathFSM(g, rc, lambda: (51.0, -1398.0), log=lambda _m: None, allow_portal=False)
        edge = [e for e in g.edges[33] if e.to_id == 34 and e.takeoff_x is not None][0]
        fsm.edge = edge
        fsm.path = [edge]
        fsm.state = "VERIFY"
        fsm.t_state = 10.0
        # 模拟连续 0.35s 稳定站在 (51, -1398)
        for dt in (0.0, 0.05, 0.12, 0.20, 0.28, 0.36):
            fsm._world_cache = None
            fsm._tick_verify(10.0 + dt)
            if fsm.done:
                break
        self.assertTrue(fsm.done, f"state={fsm.state} ok={fsm.ok}")
        self.assertTrue(fsm.ok)

    def test_narrow_island_near_edge_rope_uses_island_direct(self) -> None:
        """200081100 P#8=[-69,-28], rx=-37 (dR=9) 与 200080100 P#7=[-232,-178], rx=-231 (dL=1) 应走 island_direct。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g11 = self.catalog.load_graph(200081100)
        rc = SimpleNamespace(
            drv=MagicMock(), graph=g11, feet_offset_world=38.0, jump_key="alt", log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        p11 = s.plan_tiered_approach(-60.0, -37.0, -69.0, -28.0, allow_direct=True)
        self.assertEqual(p11["tier"], "island_direct")
        self.assertAlmostEqual(float(p11["runup_sec"]), 0.0, places=3)
        self.assertAlmostEqual(float(p11["start_x"]), -40.0, places=1)

        p21 = s.plan_tiered_approach(-200.0, -231.0, -232.0, -178.0, allow_direct=True)
        self.assertEqual(p21["tier"], "island_direct")
        self.assertAlmostEqual(float(p21["runup_sec"]), 0.0, places=3)
        self.assertAlmostEqual(float(p21["start_x"]), -220.0, places=1)

        # 200080300 P#18=[-12,42], rx=36 -> start_x=30.0，wx=23 (edge_right=19<=20) 止步 TIER_STILL，attempt 0 wx=24 向右短跳抓梯
        p19 = s.plan_tiered_approach(15.0, 36.0, -12.0, 42.0, allow_direct=True)
        self.assertEqual(p19["tier"], "island_direct")
        self.assertAlmostEqual(float(p19["start_x"]), 30.0, places=1)

        drv_w = MagicMock()
        cur_w = [(23.0, -1605.0)]
        rc_w = SimpleNamespace(
            drv=drv_w, graph=g11, feet_offset_world=38.0, jump_key="alt",
            world_fn=lambda: cur_w[0], log=lambda _m: None,
        )
        sw = ClimbSession(rc_w, cfg=ClimbCfg(), log=lambda _m: None)
        sw._plat_lo = -12.0
        sw._plat_hi = 42.0
        sw.st.rope_world_x = 36.0
        sw._tier_plan = p19
        sw._tier_tries_used = 0
        sw._tier_pulse_key = None
        sw._tier_pulse_ready_at = 0.0
        sw._tier_walk_last_x = None
        sw._tier_walk_progress_at = 10.0
        sw.st.phase = "TIER_WALK"
        sw.st.t_phase = 10.0
        sw._tick_tier_walk(10.0)
        self.assertEqual(sw.st.phase, "TIER_STILL")

        cur_w[0] = (24.0, -1605.0)
        sw.st.phase = "TIER_DIRECT"
        sw._tier_sub = 0
        drv_w.reset_mock()
        sw._tick_tier_direct(11.0)
        sw._tick_tier_direct(11.1)
        drv_w.key_down.assert_any_call("up")
        drv_w.key_down.assert_any_call("right")
        drv_w.key_down.assert_any_call("alt")

        # attempt 0 在 wx=30.0 (dx=6 < 10) 应纯垂直直抓，不再向右带 hop_dir 防飞过梯
        cur_w[0] = (30.0, -1605.0)
        sw.st.phase = "TIER_DIRECT"
        sw._tier_sub = 0
        sw._tier_direct_hop_dir = None
        drv_w.reset_mock()
        sw._tick_tier_direct(12.0)
        sw._tick_tier_direct(12.1)
        pressed_keys = [c.args[0] for c in drv_w.key_down.call_args_list]
        self.assertIn("up", pressed_keys)
        self.assertIn("alt", pressed_keys)
        self.assertNotIn("right", pressed_keys)
        self.assertNotIn("left", pressed_keys)

    def test_narrow_island_climb_edge_hands_off_immediately_from_path_fsm(self) -> None:
        """200080300 18->21 (P#18=[-12,42] w=54, LR#11 x=36)：wx=16.0 应立即交接 CLIMB，不先往崖沿走。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g19 = self.catalog.load_graph(200080300)
        e18_21 = [e for e in g19.edges[18] if e.to_id == 21 and "CLIMB" in e.action][0]
        drv = MagicMock()
        rc = SimpleNamespace(
            drv=drv, graph=g19, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _w, **_kw: 18,
        )
        fsm = PathFSM(g19, rc, lambda: (16.0, -1605.0), log=lambda _m: None, allow_portal=False)
        fsm.path = [e18_21]
        fsm._next_edge(10.0)
        fsm.state = "WALK"
        fsm.t_state = 10.0
        fsm._stable_pid = 18
        fsm._world_cache = None
        fsm._tick_walk(10.05)
        self.assertEqual(fsm.state, "CLIMB")
        self.assertIsNotNone(fsm.climb)
        drv.key_down.assert_not_called()

    def test_walk_drop_crosses_horizontal_gap_to_dst_platform(self) -> None:
        """200081100 9->8 WALK_LEFT_DROP：wx=-13 悬空不松键，wx=-29 才转 VERIFY；VERIFY 在 wx=-13 不误判落地。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200081100)
        drv = MagicMock()
        cur_w = [(-13.0, -1085.0)]
        rc = SimpleNamespace(drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt")
        fsm = PathFSM(g, rc, lambda: cur_w[0], log=lambda _m: None, allow_portal=False)
        edge = [e for e in g.edges[9] if e.to_id == 8 and e.action == "WALK_LEFT_DROP"][0]
        fsm.edge = edge
        fsm.path = [edge]
        fsm.state = "WALK"
        fsm.t_state = 10.0
        fsm._walk_target = fsm._walk_drop_target_x(edge)
        self.assertAlmostEqual(float(fsm._walk_target), -28.0, places=1)
        fsm._walk_dir = "left"
        fsm._stable_pid = 9
        fsm._world_cache = None
        fsm._tick_walk(10.1)
        self.assertEqual(fsm.state, "WALK")

        cur_w[0] = (-29.0, -1085.0)
        fsm._world_cache = None
        fsm._tick_walk(10.2)
        self.assertEqual(fsm.state, "VERIFY")

        # VERIFY 阶段：wx=-13 距 P#8.x_max=-28 达 15px > 10px，不得误判落地成功
        cur_w[0] = (-13.0, -990.0)
        fsm.state = "VERIFY"
        fsm.t_state = 11.0
        fsm._y_hist.clear()
        for dt in (0.0, 0.05, 0.12, 0.20, 0.28, 0.36):
            fsm._world_cache = None
            fsm._tick_verify(11.0 + dt)
        self.assertFalse(fsm.done, f"悬空 wx=-13 不应误判落地 P#8: ok={fsm.ok}")

    def test_resolve_platform_quantized_half_cell_prefers_zero_y_error_ledge(self) -> None:
        """200081100 wx=-77, wy=-990 应命中 P#8 (dx=8, r=0) 而非 P#7 (dx=5, r=39)；悬空 (-13, -990) 返回 None。"""
        from src.engine.platform_resolve import resolve_platform

        g11 = self.catalog.load_graph(200081100)
        hit = resolve_platform(g11, -77.0, -990.0, foot_offset=38.0)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.pid, 8)
        self.assertLessEqual(hit.resid, 2.0)

        hit_pref = resolve_platform(g11, -77.0, -990.0, foot_offset=38.0, prefer_pid=7)
        self.assertIsNotNone(hit_pref)
        assert hit_pref is not None
        self.assertEqual(hit_pref.pid, 8)

        hit_gap = resolve_platform(g11, -13.0, -990.0, foot_offset=38.0)
        self.assertIsNone(hit_gap)

    def test_plan_rope_stuck_triggers_dir_jump_escape(self) -> None:
        """PLAN 双向离绳（up/down）均无位移时应触发一次方向+跳脱绳（STUCK_JUMP_WAIT），且不重复触发。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g11 = self.catalog.load_graph(200081100)
        drv = MagicMock()
        rc = SimpleNamespace(drv=drv, graph=g11, feet_offset_world=38.0, jump_key="alt")
        fsm = PathFSM(g11, rc, lambda: (-37.0, -1086.0), log=lambda _m: None, allow_portal=False)
        fsm.target_pid = 11
        fsm.state = "PLAN"
        fsm.t_state = 10.0
        fsm._plan_rope_key = "down"
        fsm._plan_rope_y = -1086.0
        fsm._plan_rope_flipped = True
        fsm._plan_rope_aborted = False
        fsm._plan_rope_jump_tried = False
        fsm._tick_plan(11.5)
        self.assertEqual(fsm.state, "STUCK_JUMP_WAIT")
        self.assertTrue(fsm._plan_rope_jump_tried)

        # 若脱绳跳后仍无位移，第二次双向离绳不再触发 STUCK_JUMP_WAIT，直接置 aborted
        fsm.state = "PLAN"
        fsm.t_state = 20.0
        fsm._plan_rope_key = "down"
        fsm._plan_rope_y = -1086.0
        fsm._plan_rope_flipped = True
        fsm._tick_plan(21.5)
        self.assertEqual(fsm.state, "PLAN")
        self.assertTrue(fsm._plan_rope_aborted)

    def test_off_platform_60px_ledge_runup_clamped_to_120ms(self) -> None:
        """200081000 P#12=[62,122] (w=60) 对台外绳 LR#5 x=158 的助跑应钳制在 <=0.12s（不再跳变到 0.23s）。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g12 = self.catalog.load_graph(200081000)
        rc = SimpleNamespace(
            drv=MagicMock(), graph=g12, feet_offset_world=38.0, jump_key="alt", log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        p = s.plan_tiered_approach(80.0, 158.0, 62.0, 122.0, allow_direct=True)
        self.assertLessEqual(float(p["runup_sec"]), 0.12, f"P#12->LR#5 助跑未钳制: {p}")
        self.assertAlmostEqual(float(p["start_x"]), 72.0, delta=0.5)

    def test_broken_bridge_flat_footholds_not_merged(self) -> None:
        """200080800 fh#178/179（16px 漏洞）与 200080200 fh#202/203（13px 漏洞）必须拆分为独立平台。"""
        g14 = self.catalog.load_graph(200080800)
        p_left = g14.find_player_platform(10.0, -1487.0)
        p_right = g14.find_player_platform(92.0, -1485.0)
        self.assertIsNotNone(p_left)
        self.assertIsNotNone(p_right)
        assert p_left is not None and p_right is not None
        self.assertNotEqual(p_left.id, p_right.id)
        self.assertEqual(g14.ladder_ropes[11].bottom_platform_id, p_right.id)
        self.assertFalse(
            any(n.x_min <= 42.0 and n.x_max >= 58.0 and abs(n.y - (-1486.0)) <= 10.0 for n in g14.nodes.values())
        )

        g20 = self.catalog.load_graph(200080200)
        q_left = g20.find_player_platform(-170.0, -437.0)
        q_right = g20.find_player_platform(-100.0, -420.0)
        self.assertIsNotNone(q_left)
        self.assertIsNotNone(q_right)
        assert q_left is not None and q_right is not None
        self.assertNotEqual(q_left.id, q_right.id)

        # 200081700 fh#176 [-203,-112] (y=1246..1247) <-> fh#174 [-92,-7] (y=1247..1246)：20px 悬空洞
        g5 = self.catalog.load_graph(200081700)
        b_left = g5.find_player_platform(-137.0, 1246.0)
        b_right = g5.find_player_platform(-40.0, 1246.0)
        self.assertIsNotNone(b_left)
        self.assertIsNotNone(b_right)
        assert b_left is not None and b_right is not None
        self.assertNotEqual(b_left.id, b_right.id)
        self.assertFalse(
            any(n.x_min <= -110.0 and n.x_max >= -94.0 and abs(n.y - 1246.0) <= 10.0 for n in g5.nodes.values())
        )
        self.assertTrue(g5.find_path(b_left.id, b_right.id, allow_portal=False))

    def test_high_suspended_rope_excludes_unreachable_up_edge_keeps_down_edge(self) -> None:
        """200080600 LR#9 (gap=104px) 禁止生成 17->26 伪上爬边，保留 26->17 下爬边，且石阶路径仍可达。"""
        g16 = self.catalog.load_graph(200080600)
        up_edges = [e for e in g16.edges.get(17, []) if e.to_id == 26 and e.ladder_id == 9]
        self.assertEqual(up_edges, [], f"不应生成不可达上爬边 17->26: {up_edges}")
        down_edges = [e for e in g16.edges.get(26, []) if e.to_id == 17 and e.ladder_id == 9]
        self.assertTrue(down_edges, "应保留 26->17 下爬边供返程下塔")
        path = g16.find_path(17, 26, allow_portal=False)
        self.assertTrue(path, "17->26 应存在石阶可达路径")
        self.assertFalse(any(e.ladder_id == 9 for e in path))

    def test_ultra_narrow_island_jump_early_release_and_pre_clamp(self) -> None:
        """200080600 18->19 与 200080400 19->20：保留 >=14px 后沿安全距，临崖不向后脉冲，air in [0.12,0.24]，pre<=0.046s。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g16 = self.catalog.load_graph(200080600)
        e18_19 = [e for e in g16.edges[18] if e.to_id == 19 and e.takeoff_x is not None][0]
        drv = MagicMock()
        cur_w = [(-94.0, -1328.0)]
        rc = SimpleNamespace(
            drv=drv, graph=g16, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _w, **_kw: 18,
        )
        fsm = PathFSM(g16, rc, lambda: cur_w[0], log=lambda _m: None, allow_portal=False)
        fsm.path = [e18_19]
        fsm._next_edge(10.0)
        # takeoff=-100.3 已经 <= P#18.x_min(-110)+14=-96，不再往左推近崖沿
        self.assertAlmostEqual(float(fsm._walk_target), -100.28, delta=0.5)

        fsm._jump_takeoff_wx = -100.0
        air = fsm._scaled_air_sec()
        self.assertGreaterEqual(air, 0.12)
        self.assertLessEqual(air, 0.24)

        fsm.state = "JUMP"
        fsm._jump_stage = 1
        fsm._jump_at = 10.0
        fsm._wx_vx = 0.0
        fsm._last_walk_dir = "right"
        fsm._tick_jump(10.0)
        self.assertEqual(fsm._jump_stage, 2)
        pre = fsm._jump_at - 10.0
        self.assertLessEqual(pre, 0.046, f"18->19 pre 过高: {pre}")

        # 200080400 19->20 (P#19=[-128,-74], tx=-114)：在 wx=-110 (room_left=18px <= 18px) 禁止向左脉冲掉台
        g18 = self.catalog.load_graph(200080400)
        e19_20 = [e for e in g18.edges[19] if e.to_id == 20 and e.takeoff_x is not None][0]
        drv2 = MagicMock()
        rc2 = SimpleNamespace(
            drv=drv2, graph=g18, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _w, **_kw: 19,
        )
        fsm2 = PathFSM(g18, rc2, lambda: (-110.0, -731.0), log=lambda _m: None, allow_portal=False)
        fsm2.path = [e19_20]
        fsm2._next_edge(10.0)
        self.assertAlmostEqual(float(fsm2._walk_target), -113.96, delta=0.5)
        fsm2.state = "WALK"
        fsm2.t_state = 10.0
        fsm2._wx_vx = 0.0
        fsm2._tick_walk(10.1)
        self.assertEqual(fsm2.state, "JUMP")
        self.assertIsNone(fsm2._pulse_key)

    def test_tight_cliff_jump_up_uses_pulse_approach(self) -> None:
        """200080600 17->18 (ov=31px, cliff=15.5px)：wx=-126 (d=+31.5px) 应走短脉冲逼近而非连续按住 right。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g16 = self.catalog.load_graph(200080600)
        e17_18 = [e for e in g16.edges[17] if e.to_id == 18 and e.action == "JUMP_UP"][0]
        drv = MagicMock()
        rc = SimpleNamespace(
            drv=drv, graph=g16, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _w, **_kw: 17,
        )
        fsm = PathFSM(g16, rc, lambda: (-126.0, -1266.0), log=lambda _m: None, allow_portal=False)
        fsm.path = [e17_18]
        fsm._next_edge(10.0)
        fsm.state = "WALK"
        fsm.t_state = 10.0
        fsm._wx_vx = 0.0
        fsm._world_cache = None
        fsm._tick_walk(10.1)
        self.assertEqual(fsm.state, "WALK")
        self.assertEqual(getattr(fsm, "_pulse_key", None), "right")
        self.assertIsNone(fsm._walk_dir)

    def test_walk_commit_releases_active_pulse_key(self) -> None:
        """脉冲尚未到点松键时若 WALK 提交 JUMP，必须立即释放 _pulse_key 防方向键粘死带进空中。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g16 = self.catalog.load_graph(200080600)
        e17_18 = [e for e in g16.edges[17] if e.to_id == 18 and e.action == "JUMP_UP"][0]
        drv = MagicMock()
        cur_w = [(-126.0, -1266.0)]
        rc = SimpleNamespace(
            drv=drv, graph=g16, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _w, **_kw: 17,
        )
        fsm = PathFSM(g16, rc, lambda: cur_w[0], log=lambda _m: None, allow_portal=False)
        fsm.path = [e17_18]
        fsm._next_edge(10.0)
        fsm.state = "WALK"
        fsm.t_state = 10.0
        fsm._wx_vx = 0.0
        fsm._world_cache = None
        fsm._tick_walk(10.0)
        self.assertEqual(fsm._pulse_key, "right")
        self.assertGreater(fsm._pulse_up_at, 10.03)

        # 脉冲未结束（10.03 < _pulse_up_at）但坐标已进入目标范围，提交 JUMP 时必须释放 right
        cur_w[0] = (-94.0, -1266.0)
        fsm._world_cache = None
        fsm._tick_walk(10.03)
        self.assertEqual(fsm.state, "JUMP")
        self.assertIsNone(fsm._pulse_key)
        drv.key_up.assert_any_call("right")

    def test_narrow_overlap_jump_up_brake_guard_and_stage1_realign(self) -> None:
        """200080600 15->16 (P#15=[-43,220], P#16=[-62,-21])：wx=-30/vx=-72 不触发向外右刹；wx=-14 退回 WALK。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g16 = self.catalog.load_graph(200080600)
        e15_16 = [e for e in g16.edges[15] if e.to_id == 16 and e.action == "JUMP_UP"][0]
        drv = MagicMock()
        cur_w = [(-30.0, -1156.0)]
        rc = SimpleNamespace(
            drv=drv, graph=g16, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _w, **_kw: 15,
        )
        fsm = PathFSM(g16, rc, lambda: cur_w[0], log=lambda _m: None, allow_portal=False)
        fsm.path = [e15_16]
        fsm._next_edge(10.0)
        fsm.state = "JUMP"
        fsm._jump_stage = 0
        fsm._wx_vx = -72.0
        fsm._world_cache = None
        fsm._tick_jump(10.0)
        # P#16.x_max - (-30) = 9px < 22px -> 应跳过主动按 right 刹车，改自然停稳进 stage 1
        self.assertEqual(fsm._jump_stage, 1)
        drv.key_down.assert_not_called()

        # stage 1 时若人已偏出 P#16 投影外 (wx=-14 > -21)，应退回 WALK 重新对位而非原地跳空
        cur_w[0] = (-14.0, -1156.0)
        fsm._wx_vx = 0.0
        fsm._world_cache = None
        fsm._tick_jump(10.2)
        self.assertEqual(fsm.state, "WALK")
        self.assertEqual(fsm._jump_up_realign_tries, 1)

    def test_jump_up_same_spot_fail_triggers_nonblocking_dither(self) -> None:
        """200080400 13->14 在 wx=-37 落回 P#13 失败后，下一轮应非阻塞微调 left 90ms 再停稳 120ms。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g18 = self.catalog.load_graph(200080400)
        e13_14 = [e for e in g18.edges[13] if e.to_id == 14 and e.takeoff_x is not None][0]
        drv = MagicMock()
        rc = SimpleNamespace(
            drv=drv, graph=g18, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _w, **_kw: 13,
        )
        fsm = PathFSM(g18, rc, lambda: (-37.0, -122.0), log=lambda _m: None, allow_portal=False)
        fsm.target_pid = 21
        fsm.edge = e13_14
        fsm._fail_edge(10.0, "落点不符")
        self.assertIsNotNone(fsm._jump_up_same_wx)
        self.assertEqual(fsm._jump_up_same_wx[2], 1)

        fsm.path = [e13_14]
        fsm._next_edge(10.2)
        # wx=-37 >= P#14 中心 -44.5 -> 奇数次连败微调方向为 left
        self.assertEqual(fsm._jump_up_dither_dir, "left")
        fsm.state = "WALK"
        fsm.t_state = 10.2
        fsm._settle_until = 0.0
        drv.reset_mock()
        fsm._tick_walk(10.2)
        drv.key_down.assert_called_once_with("left")
        self.assertAlmostEqual(fsm._jump_up_dither_until, 10.29, places=3)

        # 未到 90ms 不松键；到点松键并进入 120ms 停稳
        fsm._tick_walk(10.25)
        drv.key_up.assert_not_called()
        fsm._tick_walk(10.30)
        drv.key_up.assert_any_call("left")
        self.assertIsNone(fsm._jump_up_dither_dir)
        self.assertAlmostEqual(fsm._settle_until, 10.42, places=3)

    def test_54px_pillar_step_early_release_keeps_c405_intact(self) -> None:
        """200080400 14->16 (P#16 w=54)：_scaled_air_sec() <= 0.24 且 pre <= 0.055。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g18 = self.catalog.load_graph(200080400)
        e14_16 = [e for e in g18.edges[14] if e.to_id == 16 and e.takeoff_x is not None][0]
        rc = SimpleNamespace(drv=MagicMock(), graph=g18, feet_offset_world=38.0, jump_key="alt")
        fsm = PathFSM(g18, rc, lambda: (-42.0, -199.0), log=lambda _m: None, allow_portal=False)
        fsm.edge = e14_16
        fsm._jump_takeoff_wx = -42.0
        air = fsm._scaled_air_sec()
        self.assertGreaterEqual(air, 0.12)
        self.assertLessEqual(air, 0.24)

        fsm.state = "JUMP"
        fsm._jump_stage = 1
        fsm._jump_at = 10.0
        fsm._wx_vx = 0.0
        fsm._last_walk_dir = "right"
        fsm._tick_jump(10.0)
        self.assertLessEqual(fsm._jump_at - 10.0, 0.055 + 1e-6)

    def test_island_direct_retry_steps_opposite_missed_side(self) -> None:
        """200080400 16->17 LR#7 (x=15, P#16=[-2,52])：若在 wx=27 (>15+4) 抓空，retry #1 应踏向左侧 start_x<15。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g18 = self.catalog.load_graph(200080400)
        rc = SimpleNamespace(
            drv=MagicMock(), graph=g18, feet_offset_world=38.0, jump_key="alt",
            world_fn=lambda: (27.0, -255.0), log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = 15.0
        s.st.rope_top_y = -382.0
        s.st.rope_bottom_y = -247.0
        s._plat_lo = -2.0
        s._plat_hi = 52.0
        s._tier_plan = {
            "tier": "island_direct", "side": None, "dir_to_rope": None,
            "start_x": 15.0, "runup_sec": 0.0, "avail_left": 17.0, "avail_right": 37.0,
        }
        s._start_wy = -255.0
        s._tier_ultra_idx = 0
        s._tier_tries_used = 0
        s._tier_retry_or_abort(10.0, (27.0, -255.0))
        self.assertLess(float(s._tier_plan["start_x"]), 15.0)
        # P#16=[-2,52] (w=54), _margin_i = 54*0.22 = 11.88 -> _lo_i = -2 + 11.88 = 9.88
        self.assertAlmostEqual(float(s._tier_plan["start_x"]), 9.88, delta=0.5)

    def test_short_ladder_jump_apex_does_not_trigger_premature_top_hold(self) -> None:
        """200080200 18->19 (LR#6, span=124)：未确认在绳时单跳顶点 rise=112px 禁止误切 TOP_HOLD。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g20 = self.catalog.load_graph(200080200)
        rc = SimpleNamespace(
            drv=MagicMock(), graph=g20, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _wp: None, log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = -182.0
        s.st.top_y = -576.0
        s.st.bottom_y = -452.0
        s.st.start_platform = 18
        s.st.dst_platform = 19
        s.st.phase = "HOLD"
        s.st.t_phase = 10.0
        s.st.y0_world = -470.0
        s.st.best_y_world = -470.0
        s.st.last_progress = 10.0
        s._tier_active = True
        s._hold_verified = True
        s._rope_grab_confirmed = False
        s._tier_hold_start_at = 10.0
        s._tier_hold_prev_wy = -470.0
        s._start_ground_y = lambda _wp: None
        s._rope_above = lambda _now, _ex: False
        # 1) 未确认在绳，起跳顶点 wy=-582 (rise=rise_now=112 < 128) -> 不得进 TOP_HOLD
        s._sense = lambda _now: ((None, None), None, (-186.0, -582.0))
        s._tick_hold(10.1)
        self.assertEqual(s.st.phase, "HOLD")

        # 2) 落回源台后（历史 rise=112 但瞬时 rise_now=0）-> 即使 confirmed=True 也不得凭峰值进 TOP_HOLD
        s._rope_grab_confirmed = True
        s._sense = lambda _now: ((None, None), None, (-186.0, -470.0))
        s._tick_hold(10.2)
        self.assertEqual(s.st.phase, "HOLD")

        # 3) 已确认在绳且当前仍处于高位 wy=-582 (rise_now=112 >= 124*0.70) -> 正常进入 TOP_HOLD
        s._sense = lambda _now: ((None, None), None, (-186.0, -582.0))
        s._tick_hold(10.3)
        self.assertEqual(s.st.phase, "TOP_HOLD")

        # 4) 未确认但实际 rise_now=130 >= 128 (高于单跳顶点) -> 允许直接进入 TOP_HOLD
        s.st.phase = "HOLD"
        s._rope_grab_confirmed = False
        s._sense = lambda _now: ((None, None), None, (-186.0, -600.0))
        s._tick_hold(10.4)
        self.assertEqual(s.st.phase, "TOP_HOLD")

    def test_narrow_60px_island_retry_sweeps_both_sides_pure_vertical(self) -> None:
        """200080200 P#17=[58,118] / P#18=[-205,-145]：重试双向 ±16px 扫探且纯垂直起跳，P#18 wx=-186 可左移。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g20 = self.catalog.load_graph(200080200)
        # P#17=[58,118] (w=60), LR#7 x=89, margin=13.2 -> [71.2, 104.8]
        cur17 = [(102.0, -470.0)]
        drv17 = MagicMock()
        rc17 = SimpleNamespace(
            drv=drv17, graph=g20, feet_offset_world=38.0, jump_key="alt",
            world_fn=lambda: cur17[0], log=lambda _m: None,
        )
        s17 = ClimbSession(rc17, cfg=ClimbCfg(), log=lambda _m: None)
        s17.st.rope_world_x = 89.0
        s17.st.top_y = -624.0
        s17.st.bottom_y = -457.0
        s17._plat_lo = 58.0
        s17._plat_hi = 118.0
        s17._start_wy = -470.0
        s17._tier_ultra_idx = 0
        s17._tier_tries_used = 0
        s17._tier_plan = {
            "tier": "island_direct", "side": None, "dir_to_rope": None,
            "start_x": 89.0, "runup_sec": 0.0, "avail_left": 31.0, "avail_right": 29.0,
        }
        s17._tier_retry_or_abort(10.0, cur17[0])
        sx1 = float(s17._tier_plan["start_x"])
        self.assertAlmostEqual(sx1, 73.0, delta=0.5)  # 89 - 16 = 73 >= 71.2

        # retry #1 必须纯垂直起跳（不得按 right/left 甩下 60px 台）
        cur17[0] = (sx1, -470.0)
        s17.st.phase = "TIER_DIRECT"
        s17._tier_sub = 0
        drv17.reset_mock()
        s17._tick_tier_direct(11.0)
        s17._tick_tier_direct(11.1)
        keys1 = [c.args[0] for c in drv17.key_down.call_args_list]
        self.assertIn("up", keys1)
        self.assertIn("alt", keys1)
        self.assertNotIn("left", keys1)
        self.assertNotIn("right", keys1)

        # retry #2 必须切到 opposite side（89 + 16 = 105 -> clamp 104.8）且纯垂直起跳
        s17._tier_retry_or_abort(12.0, cur17[0])
        sx2 = float(s17._tier_plan["start_x"])
        self.assertAlmostEqual(sx2, 104.8, delta=0.5)
        cur17[0] = (sx2, -470.0)
        s17.st.phase = "TIER_DIRECT"
        s17._tier_sub = 0
        drv17.reset_mock()
        s17._tick_tier_direct(13.0)
        s17._tick_tier_direct(13.1)
        keys2 = [c.args[0] for c in drv17.key_down.call_args_list]
        self.assertNotIn("left", keys2)
        self.assertNotIn("right", keys2)

        # P#18=[-205,-145] (w=60), LR#6 x=-182：retry 时 wx=-186 (edge_left=19>12) 允许左脉冲且 hold<=0.065s
        cur18 = [(-186.0, -470.0)]
        drv18 = MagicMock()
        rc18 = SimpleNamespace(
            drv=drv18, graph=g20, feet_offset_world=38.0, jump_key="alt",
            world_fn=lambda: cur18[0], log=lambda _m: None,
        )
        s18 = ClimbSession(rc18, cfg=ClimbCfg(), log=lambda _m: None)
        s18.st.rope_world_x = -182.0
        s18._plat_lo = -205.0
        s18._plat_hi = -145.0
        s18._tier_tries_used = 1
        s18._tier_plan = {"tier": "island_direct", "start_x": -191.8}
        s18.st.phase = "TIER_WALK"
        s18.st.t_phase = 10.0
        s18._tier_walk_last_x = None
        s18._tier_walk_progress_at = 10.0
        s18._tier_pulse_key = None
        s18._tier_pulse_ready_at = 0.0
        s18._tick_tier_walk(10.0)
        self.assertEqual(s18.st.phase, "TIER_WALK")
        drv18.key_down.assert_called_once_with("left")
        self.assertLessEqual(s18._tier_pulse_up_at - 10.0, 0.065 + 1e-6)

        # wx=-194 (edge_left=11 <= 12) 触发崖边止步保护
        s18._tier_pulse_key = None
        s18._tier_pulse_ready_at = 0.0
        cur18[0] = (-194.0, -470.0)
        s18._tier_plan = {"tier": "island_direct", "start_x": -202.0}
        drv18.reset_mock()
        s18._tick_tier_walk(10.2)
        self.assertEqual(s18.st.phase, "TIER_STILL")
        drv18.key_down.assert_not_called()

    def test_200082100_p12_access_no_backshift_and_gap_walk_drop(self) -> None:
        """200082100 P#12：11->12 不后移起跳点；14->12 JUMP_RIGHT_DROP 不走短跳钳制；13->12 跨缝走落不提前松键。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g1 = self.catalog.load_graph(200082100)
        # 1) 11->12 (JUMP_LEFT, takeoff_x=34.88)：不再向 P#11.x_max=59 后移
        e11_12 = [e for e in g1.edges[11] if e.to_id == 12 and e.takeoff_x is not None][0]
        fsm1 = PathFSM(g1, SimpleNamespace(drv=MagicMock(), graph=g1, feet_offset_world=38.0, jump_key="alt"),
                       lambda: (35.0, 891.0), log=lambda _m: None, allow_portal=False)
        fsm1.path = [e11_12]
        fsm1._next_edge(10.0)
        self.assertAlmostEqual(float(fsm1._walk_target), 34.88, delta=0.5)

        # 2) 14->12 (JUMP_RIGHT_DROP)：不应触发 <48px 短跳 pre=0.045s / air<=0.24s 钳制
        e14_12 = [e for e in g1.edges[14] if e.to_id == 12 and e.action == "JUMP_RIGHT_DROP"][0]
        fsm2 = PathFSM(g1, SimpleNamespace(drv=MagicMock(), graph=g1, feet_offset_world=38.0, jump_key="alt"),
                       lambda: (-160.0, 611.0), log=lambda _m: None, allow_portal=False)
        fsm2.edge = e14_12
        fsm2._jump_takeoff_wx = -160.0
        air2 = fsm2._scaled_air_sec()
        self.assertGreater(air2, 0.24, f"JUMP_RIGHT_DROP 不应被短跳钳制: air={air2}")
        fsm2.state = "JUMP"
        fsm2._jump_stage = 1
        fsm2._jump_at = 10.0
        fsm2._wx_vx = 0.0
        fsm2._last_walk_dir = "right"
        fsm2._tick_jump(10.0)
        self.assertGreater(fsm2._jump_at - 10.0, 0.055, f"JUMP_RIGHT_DROP pre 不应压到 45ms: {fsm2._jump_at - 10.0}")

        # 3) 13->12 (WALK_RIGHT_DROP, gap=13px: P#13.x_max=-70, P#12.x_min=-57)
        e13_12 = [e for e in g1.edges[13] if e.to_id == 12 and e.action == "WALK_RIGHT_DROP"][0]
        cur3 = [(-74.0, 813.0)]
        drv3 = MagicMock()
        fsm3 = PathFSM(
            g1,
            SimpleNamespace(
                drv=drv3, graph=g1, feet_offset_world=38.0, jump_key="alt",
                platform_of=lambda _w, **_kw: 10,  # 模拟下落中途读到下层 #10（非 #12）
            ),
            lambda: cur3[0],
            log=lambda _m: None,
            allow_portal=False,
        )
        fsm3.edge = e13_12
        fsm3.path = [e13_12]
        fsm3.state = "WALK"
        fsm3.t_state = 10.0
        fsm3._walk_target = fsm3._walk_drop_target_x(e13_12)
        self.assertAlmostEqual(float(fsm3._walk_target), -57.0, places=1)
        fsm3._walk_dir = "right"
        fsm3._stable_pid = 13
        fsm3._world_cache = None
        fsm3._tick_walk(10.1)
        self.assertEqual(fsm3.state, "WALK")
        drv3.key_down.assert_any_call("right")

        cur3[0] = (-56.0, 813.0)
        fsm3._world_cache = None
        fsm3._tick_walk(10.2)
        self.assertEqual(fsm3.state, "VERIFY")

    def test_200081800_p1_jumps_reject_overshooting_legacy_edges(self) -> None:
        """200081800 P#1->P#3/P#2 应过滤落点越界 >4px 的旧 cost=1.00 边，保留物理求解边。"""
        g4 = self.catalog.load_graph(200081800)
        p2 = g4.nodes[2]
        p3 = g4.nodes[3]
        e1_2 = [e for e in g4.edges[1] if e.to_id == 2]
        e1_3 = [e for e in g4.edges[1] if e.to_id == 3]
        self.assertTrue(e1_2, "应保留 1->2 物理求解边")
        self.assertTrue(e1_3, "应保留 1->3 物理求解边")
        for e in e1_2:
            self.assertGreaterEqual(float(e.landing_x), float(p2.x_min) - 4.0)
            self.assertLessEqual(float(e.landing_x), float(p2.x_max) + 4.0)
        for e in e1_3:
            self.assertGreaterEqual(float(e.landing_x), float(p3.x_min) - 4.0)
            self.assertLessEqual(float(e.landing_x), float(p3.x_max) + 4.0)
        self.assertFalse(any(float(e.trigger_x) == 60.0 and e.takeoff_x is None for e in e1_3))
        self.assertTrue(any(e.takeoff_x is not None and abs(float(e.takeoff_x) - (-10.0)) <= 2.0 for e in e1_3))

    def test_narrow_off_platform_tier_walk_back_cliff_guard_and_no_fake_rise(self) -> None:
        """200081800 P#15=[-210,-150]：背崖 <=24px 停步 TIER_STILL；>24px 用 <=65ms 短脉冲；跌落后 y0_world 不被抬高。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g4 = self.catalog.load_graph(200081800)
        drv = MagicMock()
        cur_w = [(-186.0, 478.0)]
        rc = SimpleNamespace(
            drv=drv, graph=g4, feet_offset_world=38.0, jump_key="alt",
            world_fn=lambda: cur_w[0], log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = -107.0
        s.st.top_y = 398.0
        s.st.bottom_y = 653.0
        s._plat_lo = -210.0
        s._plat_hi = -150.0
        s._tier_plan = {"tier": "wide", "side": "left", "start_x": -200.0, "runup_sec": 0.12}
        s.st.phase = "TIER_WALK"
        s.st.t_phase = 10.0
        s._tier_walk_last_x = None
        s._tier_walk_progress_at = 10.0
        s._tier_pulse_key = None
        s._tier_pulse_ready_at = 0.0
        s._tick_tier_walk(10.0)
        self.assertEqual(s.st.phase, "TIER_STILL")
        drv.key_down.assert_not_called()

        # wx=-174 (edge_l=36 > 24) -> 发 <=65ms 短脉冲而非连续 held_dir
        s.st.phase = "TIER_WALK"
        s._tier_walk_last_x = None
        s._tier_walk_last_dir = None
        s._tier_walk_reversals = 0
        cur_w[0] = (-174.0, 478.0)
        drv.reset_mock()
        s._tick_tier_walk(10.1)
        self.assertEqual(s.st.phase, "TIER_WALK")
        self.assertEqual(s._tier_pulse_key, "left")
        self.assertIsNone(s.st.held_dir)
        self.assertLessEqual(s._tier_pulse_up_at - 10.1, 0.065 + 1e-6)
        drv.key_down.assert_called_once_with("left")

        # 跌落至 wy=798 (> 478+40) 时，_tier_enter_hold 不得抬高 y0_world 制造假正向 rise
        s.st.y0_world = 478.0
        s.st.best_y_world = 478.0
        s._tier_enter_hold(11.0, (-190.0, 798.0))
        self.assertAlmostEqual(float(s.st.y0_world), 478.0, delta=0.1)

    def test_200081400_prunes_unreachable_gap_jump_8_to_12(self) -> None:
        """200081400 8->12 (gap=66, dy=-88, max_reach=53px) 物理不可达，建图应过滤且 P#1->P#31 仍可达。"""
        g = self.catalog.load_graph(200081400)
        e8_12 = [e for e in g.get_edges_from(8) if e.to_id == 12]
        self.assertEqual(e8_12, [], f"应过滤抛物线不可达边 8->12，实际残留: {e8_12}")
        path = g.find_path(1, 31, allow_portal=False)
        self.assertTrue(path, "200081400 P#1->P#31 无传送门应仍可达")

    def test_200081400_10_to_12_forward_overshoot_steps_back(self) -> None:
        """200081400 10->12 (to_w=60, takeoff=18.72) 在 wx=27 超前 +8.3px 时应向左回退而非立即起跳。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200081400)
        e10_12 = [e for e in g.get_edges_from(10) if e.to_id == 12 and e.action == "JUMP_RIGHT"][0]
        drv = MagicMock()
        cur = [(27.0, 768.0)]
        fsm = PathFSM(
            g,
            SimpleNamespace(
                drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
                platform_of=lambda _w, **_kw: 10,
            ),
            lambda: cur[0],
            log=lambda _m: None,
            allow_portal=False,
        )
        fsm.edge = e10_12
        fsm.path = [e10_12]
        fsm.state = "WALK"
        fsm.t_state = 10.0
        fsm._walk_target = float(e10_12.takeoff_x)
        fsm._stable_pid = 10
        fsm._world_cache = None
        fsm._settle_until = 0.0
        fsm._wx_vx = 0.0
        fsm._tick_walk(10.1)
        self.assertEqual(fsm.state, "WALK", f"wx=27 超前 takeoff={e10_12.takeoff_x:.2f} 不应直接起跳")
        # 应向左回退（连续按住或短脉冲均调用 key_down("left")）
        drv.key_down.assert_any_call("left")

    def test_post_climb_narrow_landing_sets_depart_settle(self) -> None:
        """11->13 (JUMP_CLIMB_ROPE_UP) 登顶窄台 P#13(w=60) 后接 13->15 (JUMP_RIGHT) 应设置泄速静置窗。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200081400)
        e11_13 = [e for e in g.get_edges_from(11) if e.to_id == 13 and "CLIMB" in e.action][0]
        e13_15 = [e for e in g.get_edges_from(13) if e.to_id == 15 and e.action == "JUMP_RIGHT"][0]
        drv = MagicMock()
        fsm = PathFSM(
            g,
            SimpleNamespace(
                drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
                platform_of=lambda _w, **_kw: 13,
            ),
            lambda: (-160.0, 504.0),
            log=lambda _m: None,
            allow_portal=False,
        )
        fsm.state = "VERIFY"
        fsm.edge = e11_13
        fsm.path = [e13_15]
        fsm._next_edge(20.0)
        self.assertGreater(fsm._settle_until, 20.0, "窄台登顶接横向跳应设置 NARROW_DEPART_SETTLE")

    def test_200082100_18_to_19_pulls_takeoff_from_back_cliff_and_no_4px_clamp(self) -> None:
        """200082100 18->19 (P#18=[57,111] w=54 -> P#19=[0,54] w=54, gap=3)：拉回起跳点并禁用 4px 钳制。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200082100)
        e18_19 = [
            e for e in g.get_edges_from(18)
            if e.to_id == 19 and e.action == "JUMP_LEFT" and e.takeoff_x is not None
        ][0]
        drv = MagicMock()
        cur = [(76.0, 72.0)]
        fsm = PathFSM(
            g,
            SimpleNamespace(
                drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
                platform_of=lambda _w, **_kw: 18,
            ),
            lambda: cur[0],
            log=lambda _m: None,
            allow_portal=False,
        )
        fsm.state = "VERIFY"
        fsm.edge = SimpleNamespace(from_id=16, to_id=18, action="CLIMB_ROPE_UP")
        fsm.path = [e18_19]
        fsm._next_edge(10.0)
        self.assertLessEqual(float(fsm._walk_target), 85.0, f"takeoff 应远离后崖 111: {fsm._walk_target}")

        # 在 wx=76 处（d=+8 <= 窄台容差 10px，已过静置窗）应直接切入 JUMP，不再向右逼近后崖
        fsm._settle_until = 0.0
        fsm._world_cache = None
        fsm._wx_vx = 0.0
        fsm._tick_walk(10.5)
        self.assertEqual(fsm.state, "JUMP", f"wx=76 距 _walk_target={fsm._walk_target} 应直接起跳")

        # 单独验证 wx=87（相对 takeoff=95.52 超前 +8.5px，<= 窄台容差 9px）不触发 _narrow_lat_fwd_overshoot 4px 钳制
        drv2 = MagicMock()
        fsm2 = PathFSM(
            g,
            SimpleNamespace(
                drv=drv2, graph=g, feet_offset_world=38.0, jump_key="alt",
                platform_of=lambda _w, **_kw: 18,
            ),
            lambda: (87.0, 72.0),
            log=lambda _m: None,
            allow_portal=False,
        )
        fsm2.edge = e18_19
        fsm2.path = [e18_19]
        fsm2.state = "WALK"
        fsm2.t_state = 10.0
        fsm2._walk_target = float(e18_19.takeoff_x)  # 95.52, d=+8.52
        fsm2._stable_pid = 18
        fsm2._settle_until = 0.0
        fsm2._wx_vx = 0.0
        fsm2._tick_walk(10.5)
        self.assertEqual(fsm2.state, "JUMP", "w=54 不应触发 4px 窄台超前钳制而二次向右走")

    def test_200081400_climb_step_out_skipped_on_60px_top_platform(self) -> None:
        """200081400 11->13 登顶 P#13=[-192,-132] (w=60) 应跳过踏出（_so_step_sec==0.0）。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081400)
        drv = MagicMock()
        rc = SimpleNamespace(
            drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _w: 13, world_fn=lambda: (-165.0, 504.0), log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = -165.0
        s.st.top_y = 544.0
        s.st.bottom_y = 738.0
        s.st.start_platform = 11
        s.st.dst_pid = 13
        s.st.dst_platform = 13
        s.st.y0_world = 730.0
        s.st.best_y_world = 504.0
        s.st.phase = "VERIFY"
        s.st.t_phase = 10.0
        s._sense = lambda _now: ((None, None), 13, (-165.0, 504.0))
        s._rope_above = lambda _now, _ex: False
        s._step_off_dir = lambda _wp: "right"
        s._tick_verify(10.0)
        self.assertTrue(s.ok)
        self.assertEqual(s._so_step_sec, 0.0, f"w=60 窄台应跳过踏出，实际={s._so_step_sec}")

    def test_200081400_12_to_14_island_retry_margin_and_75ms_pulse(self) -> None:
        """200081400 12->14 (P#12=[55,115], LR#2 x=84)：重试 start_x 夹在 [73,97]，|d|=18 脉冲 0.075s。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081400)
        drv = MagicMock()
        cur = [(91.0, 723.0)]
        rc = SimpleNamespace(
            drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
            world_fn=lambda: cur[0], log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = 84.0
        s.st.top_y = 504.0
        s.st.bottom_y = 756.0
        s.st.start_platform = 12
        s._plat_lo = 55.0
        s._plat_hi = 115.0
        s._tier_tries_used = 0
        s._tier_ultra_idx = 0
        s._tier_plan = {
            "tier": "island_direct", "side": None, "dir_to_rope": None,
            "start_x": 84.0, "runup_sec": 0.0, "avail_left": 29.0, "avail_right": 31.0,
        }
        s._dropped_layer = lambda: False
        s._tier_retry_or_abort(10.0, (91.0, 723.0))
        # _edge_stop_i=16.0：wx=100 (edge_right=15<=16) 向右走时须立即触发止步保护进入 TIER_STILL
        cur[0] = (100.0, 723.0)
        s._tier_plan["start_x"] = 108.0
        s.st.phase = "TIER_WALK"
        s._tier_pulse_key = None
        s._tier_pulse_ready_at = 0.0
        s._tick_tier_walk(11.0)
        self.assertEqual(s.st.phase, "TIER_STILL")
        drv.key_down.assert_not_called()
        # |d|=18 >= 14px -> 允许 0.075s 脉冲
        cur[0] = (73.0, 723.0)
        s._tier_plan["start_x"] = 91.0  # d=+18
        s.st.phase = "TIER_WALK"
        s.st.t_phase = 12.0
        s._tier_walk_last_x = None
        s._tier_walk_progress_at = 12.0
        s._tier_pulse_key = None
        s._tier_pulse_ready_at = 0.0
        s._tick_tier_walk(12.0)
        self.assertAlmostEqual(s._tier_pulse_up_at - 12.0, 0.075, places=3)

    def test_200081400_7_to_9_jump_up_accepts_safe_inner_position(self) -> None:
        """200081400 7->9 (JUMP_UP, P#9=[-118,-64])：wx=-102 (d=+10 且距台沿 >=16px) 应直接起跳。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200081400)
        e7_9 = [e for e in g.get_edges_from(7) if e.to_id == 9 and e.action == "JUMP_UP"][0]
        drv = MagicMock()
        fsm = PathFSM(
            g,
            SimpleNamespace(
                drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
                platform_of=lambda _w, **_kw: 7,
            ),
            lambda: (-102.0, 849.0),
            log=lambda _m: None,
            allow_portal=False,
        )
        fsm.edge = e7_9
        fsm.path = [e7_9]
        fsm.state = "WALK"
        fsm.t_state = 10.0
        fsm._walk_target = float(e7_9.trigger_x)  # -92, d=+10
        fsm._stable_pid = 7
        fsm._settle_until = 0.0
        fsm._wx_vx = 0.0
        fsm._tick_walk(10.5)
        self.assertEqual(fsm.state, "JUMP")

    def test_200081400_23_to_24_allows_6px_forward_tolerance(self) -> None:
        """200081400 23->24 (P#24 w=41<48, takeoff=31.32)：wx=27 (d=+4.32<=6.0) 直接起跳不二次右走。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200081400)
        e23_24 = [
            e for e in g.get_edges_from(23)
            if e.to_id == 24 and e.action == "JUMP_LEFT" and e.takeoff_x is not None
        ][0]
        drv = MagicMock()
        fsm = PathFSM(
            g,
            SimpleNamespace(
                drv=drv, graph=g, feet_offset_world=38.0, jump_key="alt",
                platform_of=lambda _w, **_kw: 23,
            ),
            lambda: (27.0, -139.0),
            log=lambda _m: None,
            allow_portal=False,
        )
        fsm.edge = e23_24
        fsm.path = [e23_24]
        fsm.state = "WALK"
        fsm.t_state = 10.0
        fsm._walk_target = float(e23_24.takeoff_x)  # 31.32, d=+4.32
        fsm._stable_pid = 23
        fsm._settle_until = 0.0
        fsm._wx_vx = 0.0
        fsm._tick_walk(10.5)
        self.assertEqual(fsm.state, "JUMP")

    def test_200081200_prunes_21_to_23_and_preserves_21_to_22_takeoff(self) -> None:
        """200081200：+6px 射程余量剪除 21->23，且重叠边 21->22 (gap=-4) 不被后崖退让前拉 takeoff。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200081200)
        e21_23 = [e for e in g.get_edges_from(21) if e.to_id == 23]
        self.assertEqual(e21_23, [], f"应剪除紧贴理论极值的 21->23，实际残留: {e21_23}")
        path = g.find_path(1, 36, allow_portal=False)
        self.assertTrue(path, "200081200 P#1->P#36 无传送门应仍可达")

        e21_22 = [
            e for e in g.get_edges_from(21)
            if e.to_id == 22 and e.action == "JUMP_LEFT" and e.takeoff_x is not None
        ][0]
        fsm = PathFSM(
            g,
            SimpleNamespace(
                drv=MagicMock(), graph=g, feet_offset_world=38.0, jump_key="alt",
                platform_of=lambda _w, **_kw: 21,
            ),
            lambda: (83.0, -829.0),
            log=lambda _m: None,
            allow_portal=False,
        )
        fsm.state = "VERIFY"
        fsm.edge = SimpleNamespace(from_id=20, to_id=21, action="JUMP_CLIMB_LADDER_UP")
        fsm.path = [e21_22]
        fsm._next_edge(10.0)
        self.assertAlmostEqual(
            float(fsm._walk_target), float(e21_22.takeoff_x), delta=0.5,
            msg=f"重叠边 21->22 (gap=-4) 不应被误前拉: {fsm._walk_target} vs {e21_22.takeoff_x}",
        )

    def test_200081200_climb_step_out_honors_hint_on_60px_platform(self) -> None:
        """200081200 20->21 (P#21=[56,116] w=60, lr=85, 量化 wx=99, hint=right)：应按绳轴余量 31px 踏出 0.12s。"""
        from types import SimpleNamespace
        from src.engine.climb_fsm import ClimbCfg, ClimbSession

        g = self.catalog.load_graph(200081200)
        rc = SimpleNamespace(
            drv=MagicMock(), graph=g, feet_offset_world=38.0, jump_key="alt",
            platform_of=lambda _w: 21, world_fn=lambda: (99.0, -829.0),
            hint_dir="right", log=lambda _m: None,
        )
        s = ClimbSession(rc, cfg=ClimbCfg(), log=lambda _m: None)
        s.st.rope_world_x = 85.0
        s.st.top_y = -789.0
        s.st.bottom_y = -661.0
        s.st.start_platform = 20
        s.st.dst_pid = 21
        s.st.dst_platform = 21
        s.st.y0_world = -678.0
        s.st.best_y_world = -829.0
        s.st.phase = "VERIFY"
        s.st.t_phase = 10.0
        s._sense = lambda _now: ((None, None), 21, (99.0, -829.0))
        s._rope_above = lambda _now, _ex: False
        s._tick_verify(10.0)
        self.assertTrue(s.ok)
        self.assertAlmostEqual(s._so_step_sec, ClimbSession.STEP_OFF_SEC, places=3)

    def test_wait_map_change_holds_on_large_portal_y_jump(self) -> None:
        """WAIT_MAP_CHANGE 在按 UP 后纵坐标突变 >200px 且 <8.0s 时应继续静等 map_probe，不晃动退回。"""
        from types import SimpleNamespace

        runner = VictoriaTourRunner.__new__(VictoriaTourRunner)
        runner.phase = "WAIT_MAP_CHANGE"
        runner.phase_ts = 10.0
        runner.portal_wait_until = 11.0
        runner.portal_key_down = False
        runner.portal_key_until = 0.0
        runner.portal_retries = 1
        runner.feet_offset = 38.0
        runner.cur_hop = SimpleNamespace(src_map=200081200, dst_map=200081100, src_pid=36, portal_x=-240.0, portal_y=-1442.0)
        runner._latest_world = (-240.0, 58.0)  # feet_y=96, 突变 1538px
        runner._latest_pid = None
        runner.map_probe = MagicMock()
        runner.map_probe.poll.return_value = None
        runner.driver = MagicMock()
        runner.log = lambda _m: None
        runner._release_portal_keys = lambda: None
        runner._set_phase = lambda p, t: setattr(runner, "phase", p)
        runner._latest_loc = None
        runner._no_world_since = 0.0
        runner._self_heal_armed = False
        runner._latest_frame = lambda: None
        runner._update_localization = lambda _f, _n: None
        runner._self_heal_tick = lambda _n: None
        runner._tick_portal_safety = lambda _n: None

        ok = runner._tick(12.0)
        self.assertTrue(ok)
        self.assertEqual(runner.phase, "WAIT_MAP_CHANGE")
        self.assertGreater(runner.portal_wait_until, 12.0)

    def test_align_portal_waits_for_probe_on_large_y_jump_after_up(self) -> None:
        """ALIGN_PORTAL 在 portal_retries>=1 且纵坐标突变 >200px 时禁止启动 NAVIGATE，切回 WAIT_MAP_CHANGE。"""
        from types import SimpleNamespace

        runner = VictoriaTourRunner.__new__(VictoriaTourRunner)
        runner.phase = "ALIGN_PORTAL"
        runner.phase_ts = 10.0
        runner.portal_wait_until = 0.0
        runner.portal_key_down = False
        runner.portal_key_until = 0.0
        runner.portal_retries = 1
        runner.feet_offset = 38.0
        runner.graph = None
        runner.path_fsm = MagicMock()
        runner.cur_hop = SimpleNamespace(src_map=200081200, dst_map=200081100, src_pid=36, portal_x=-240.0, portal_y=-1442.0)
        runner._latest_world = (-240.0, 58.0)  # feet_y=96, 突变 1538px
        runner._latest_pid = None
        runner.map_probe = MagicMock()
        runner.map_probe.poll.return_value = None
        runner.map_probe._want_active = True
        runner.driver = MagicMock()
        runner.log = lambda _m: None
        runner._release_portal_keys = lambda: None
        runner._set_phase = lambda p, t: setattr(runner, "phase", p)
        runner._latest_loc = None
        runner._no_world_since = 0.0
        runner._self_heal_armed = False
        runner._latest_frame = lambda: None
        runner._update_localization = lambda _f, _n: None
        runner._self_heal_tick = lambda _n: None
        runner._tick_portal_safety = lambda _n: None

        ok = runner._tick(12.0)
        self.assertTrue(ok)
        self.assertEqual(runner.phase, "WAIT_MAP_CHANGE")
        runner.path_fsm.start.assert_not_called()

    def test_200080600_and_200080800_jump_right_does_not_pull_takeoff_forward(self) -> None:
        """200080600 19->20 与 200080800 14->15 (JUMP_RIGHT) 不应被后崖退让前拉 takeoff_x。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        for map_id, src_id, dst_id, prev_id in (
            (200080600, 19, 20, 18),
            (200080800, 14, 15, 13),
        ):
            with self.subTest(map_id=map_id, edge=f"{src_id}->{dst_id}"):
                g = self.catalog.load_graph(map_id)
                edge = [
                    e for e in g.get_edges_from(src_id)
                    if e.to_id == dst_id and e.action == "JUMP_RIGHT" and e.takeoff_x is not None
                ][0]
                src_node = g.nodes[src_id]
                fsm = PathFSM(
                    g,
                    SimpleNamespace(
                        drv=MagicMock(), graph=g, feet_offset_world=38.0, jump_key="alt",
                        platform_of=lambda _w, **_kw: src_id,
                    ),
                    lambda _sn=src_node: (0.5 * (_sn.x_min + _sn.x_max), float(_sn.surface_y_at(0.5 * (_sn.x_min + _sn.x_max)))),
                    log=lambda _m: None,
                    allow_portal=False,
                )
                fsm.state = "VERIFY"
                fsm.edge = SimpleNamespace(from_id=prev_id, to_id=src_id, action="JUMP_RIGHT")
                fsm.path = [edge]
                fsm._next_edge(10.0)
                expected_tx = fsm._clamp_takeoff(float(edge.takeoff_x), src_id)
                self.assertAlmostEqual(
                    float(fsm._walk_target), expected_tx, delta=0.5,
                    msg=f"{map_id} {src_id}->{dst_id} JUMP_RIGHT 不应前拉 takeoff: {fsm._walk_target} vs {expected_tx}",
                )

    def test_200080600_18_to_19_steps_back_when_room_back_is_16px(self) -> None:
        """200080600 18->19 (P#19 w=41<48)：wx=-94 (_room_back=16>14, d≈-6.28<-6) 应留在 WALK 回拉。"""
        from types import SimpleNamespace
        from src.engine.path_fsm import PathFSM

        g = self.catalog.load_graph(200080600)
        e18_19 = [
            e for e in g.get_edges_from(18)
            if e.to_id == 19 and e.action == "JUMP_RIGHT" and e.takeoff_x is not None
        ][0]
        src_node = g.nodes[18]
        y18 = float(src_node.surface_y_at(-94.0)) - 38.0
        fsm = PathFSM(
            g,
            SimpleNamespace(
                drv=MagicMock(), graph=g, feet_offset_world=38.0, jump_key="alt",
                platform_of=lambda _w, **_kw: 18,
            ),
            lambda: (-94.0, y18),
            log=lambda _m: None,
            allow_portal=False,
        )
        fsm.edge = e18_19
        fsm.path = [e18_19]
        fsm.state = "WALK"
        fsm.t_state = 10.0
        fsm._walk_target = float(e18_19.takeoff_x)  # ≈ -100.28, d ≈ -6.28
        fsm._stable_pid = 18
        fsm._settle_until = 0.0
        fsm._wx_vx = 0.0
        fsm._tick_walk(10.5)
        self.assertEqual(fsm.state, "WALK")


if __name__ == "__main__":
    unittest.main()
