"""C-409 四层分档斜跳抓绳 + 保 ↑ 穿越窗 + 停滞重按 ↑ 单元测试。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace

from src.engine.climb_fsm import ClimbCfg, ClimbSession


class _FakeDrv:
    def __init__(self) -> None:
        self.events = []

    def key_down(self, k: str) -> None:
        self.events.append(("down", k))

    def key_up(self, k: str) -> None:
        self.events.append(("up", k))

    def press_key(self, k: str) -> None:
        self.events.append(("press", k))


class _FakeNode:
    def __init__(self, x_min: float, x_max: float, y: float = 500.0) -> None:
        self.x_min = float(x_min)
        self.x_max = float(x_max)
        self.y = float(y)

    def surface_y_at(self, _x: float) -> float:
        return self.y


class _FakeRc:
    def __init__(self, wp, node: _FakeNode) -> None:
        self.drv = _FakeDrv()
        self.jump_key = "alt"
        self.wp = wp
        self.graph = SimpleNamespace(nodes={1: node})
        self.sensor = None
        self.feet_offset_world = 38.0
        self.world_fn = lambda: self.wp

    def platform_of(self, _wp):
        return 1


class TestC409ClimbTieredDiagonal(unittest.TestCase):
    def test_four_tier_selection_rules(self) -> None:
        rc = _FakeRc((500.0, 462.0), _FakeNode(200.0, 800.0, 500.0))
        sess = ClimbSession(rc, ClimbCfg())

        # 1) 正下方直抓 (<=14px)
        p_dir = sess.plan_tiered_approach(508.0, 500.0, 200.0, 800.0)
        self.assertEqual(p_dir["tier"], "direct")

        # 2) 宽台 (>=70px -> 85px / 250ms)
        p_wide = sess.plan_tiered_approach(420.0, 500.0, 200.0, 800.0)
        self.assertEqual(p_wide["tier"], "wide")
        self.assertEqual(p_wide["side"], "left")
        self.assertAlmostEqual(p_wide["start_x"], 415.0, places=1)
        self.assertAlmostEqual(p_wide["runup_sec"], 0.25, places=3)
        self.assertEqual(p_wide["dir_to_rope"], "right")

        # 3) 窄台 (50<=avail<70 -> 150ms, 选更大空间一侧)
        # rope=500, plat=[450, 580], safe=[470, 560] -> avail_left=30, avail_right=60
        p_narrow = sess.plan_tiered_approach(480.0, 500.0, 450.0, 580.0)
        self.assertEqual(p_narrow["tier"], "narrow")
        self.assertEqual(p_narrow["side"], "right")
        self.assertAlmostEqual(p_narrow["start_x"], 560.0, places=1)
        self.assertAlmostEqual(p_narrow["runup_sec"], 0.15, places=3)
        self.assertEqual(p_narrow["dir_to_rope"], "left")

        # 4) 极窄台 (<50px -> 档0=125ms, 档1=100ms)
        # rope=500, plat=[450, 565], safe=[470, 545] -> avail_left=30, avail_right=45
        p_u0 = sess.plan_tiered_approach(480.0, 500.0, 450.0, 565.0, ultra_tier=0)
        p_u1 = sess.plan_tiered_approach(480.0, 500.0, 450.0, 565.0, ultra_tier=1)
        self.assertEqual(p_u0["tier"], "ultra_narrow")
        self.assertAlmostEqual(p_u0["runup_sec"], 0.125, places=3)
        self.assertAlmostEqual(p_u1["runup_sec"], 0.10, places=3)

    def test_ultra_narrow_crossing_releases_dir_early_keeping_up(self) -> None:
        node = _FakeNode(450.0, 565.0, 500.0)
        rc = _FakeRc((545.0, 462.0), node)
        cfg = ClimbCfg()
        sess = ClimbSession(rc, cfg)
        sess.start(rope_world_x=500.0, top_y=250.0, bottom_y=462.0)
        self.assertEqual(sess.st.phase, "TIER_WALK")
        self.assertEqual(sess._tier_plan["tier"], "ultra_narrow")
        # 到达起跑点 -> TIER_STILL
        sess.tick(10.0)
        self.assertEqual(sess.st.phase, "TIER_STILL")
        # 停稳 >= 0.20s -> TIER_RUNUP
        sess.tick(10.21)
        self.assertEqual(sess.st.phase, "TIER_RUNUP")
        # 助跑 125ms -> 按 up -> 错峰 -> 按 jump -> 松 jump 进 TIER_CROSS
        sess.tick(10.22)  # down left
        sess.tick(10.35)  # down up + stagger
        sess.tick(10.42)  # down jump
        sess.tick(10.52)  # up jump -> TIER_CROSS (0.50s)
        self.assertEqual(sess.st.phase, "TIER_CROSS")
        # 空中逼近绳轴（pred_x = 540 - 125*0.165 = 519.4 <= 500 + 24）→ 提前松 left 但保持 up
        rc.wp = (540.0, 410.0)
        rc.drv.events.clear()
        sess.tick(10.58)
        self.assertIn(("up", "left"), rc.drv.events)
        self.assertNotIn(("up", "up"), rc.drv.events)
        self.assertTrue(sess._tier_dir_released)
        self.assertEqual(sess.st.phase, "TIER_CROSS")
        # 满 0.50s 后进 HOLD
        sess.tick(11.05)
        self.assertEqual(sess.st.phase, "HOLD")

    def test_retry_switches_side_and_ultra_narrow_steps_tier(self) -> None:
        node = _FakeNode(430.0, 565.0, 500.0)  # safe=[450, 545], avail=(50? -> 45/45 ultra_narrow)
        rc = _FakeRc((455.0, 462.0), node)
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=500.0, top_y=250.0, bottom_y=462.0)
        # 430+20=450 -> avail_left=50, avail_right=45 -> 调到 ultra_narrow 双侧 >= 20
        node.x_min = 435.0  # safe_lo=455 -> avail_left=45, avail_right=45
        sess.start(rope_world_x=500.0, top_y=250.0, bottom_y=462.0)
        first_side = sess._tier_plan["side"]
        self.assertEqual(sess._tier_plan["tier"], "ultra_narrow")
        sess._tier_retry_or_abort(10.0, rc.wp)
        self.assertNotEqual(sess._tier_plan["side"], first_side)
        # 第 2、3 次耗尽 125ms 档 → 切到 100ms 档
        sess._tier_retry_or_abort(11.0, rc.wp)
        sess._tier_retry_or_abort(12.0, rc.wp)
        self.assertEqual(sess._tier_ultra_idx, 1)
        self.assertAlmostEqual(sess._tier_plan["runup_sec"], 0.10, places=3)

    def test_hold_continuous_confirm_and_first_stall_up_repress(self) -> None:
        node = _FakeNode(200.0, 800.0, 500.0)
        rc = _FakeRc((500.0, 462.0), node)
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=500.0, top_y=200.0, bottom_y=462.0)
        self.assertEqual(sess.st.phase, "TIER_DIRECT")
        sess.tick(10.0)
        sess.tick(10.06)
        sess.tick(10.16)
        self.assertEqual(sess.st.phase, "HOLD")

        # 滞后宽限期 0.30s 内不确认
        rc.wp = (500.0, 420.0)
        sess.tick(10.30)
        self.assertFalse(sess._rope_grab_confirmed)
        # 宽限期后连续 0.30s 上升才确认
        rc.wp = (500.0, 400.0)
        sess.tick(10.50)
        self.assertFalse(sess._rope_grab_confirmed)
        rc.wp = (500.0, 380.0)
        sess.tick(10.82)
        self.assertTrue(sess._rope_grab_confirmed)

        # 首次纵向停滞（wy 不变 >= HOLD_STAG_SEC=3.0）→ 松 ↑ 100ms 后重按，不直接 abort
        rc.drv.events.clear()
        sess._hold_wy_ref = 380.0
        sess._hold_wy_since = 11.0
        sess._hold_ay_since = 11.0
        rc.wp = (500.0, 380.0)
        sess.tick(14.1)
        self.assertFalse(sess.done)
        self.assertTrue(sess._up_repress_used)
        self.assertIn(("up", "up"), rc.drv.events)
        sess.tick(14.22)
        self.assertIn(("down", "up"), rc.drv.events)
        # 二次停滞 → 才 abort
        sess._hold_wy_since = 14.2
        sess._hold_ay_since = 14.2
        sess.tick(17.4)
        self.assertTrue(sess.done)
        self.assertFalse(sess.ok)

    def test_tiered_hold_ignores_fake_color_mask_and_reanchor(self) -> None:
        node = _FakeNode(200.0, 800.0, 500.0)
        rc = _FakeRc((500.0, 462.0), node)
        rc.minimap_x_offset = 0.0  # 即使未标定地图，_tier_active 也必须免疫无模板假颜色掩码
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=500.0, top_y=200.0, bottom_y=462.0)
        self.assertTrue(sess._tier_active)
        self.assertEqual(sess.st.phase, "TIER_DIRECT")
        # 注入无头顶模板的假颜色掩码（Δx=+128px）
        sess._visual_dx = lambda *_a, **_kw: 128.0
        sess._sensor_head_ok = lambda _now: False
        # 1) _reanchor_world_x 绝不篡改 _world_bias
        sess._world_bias = 0.0
        sess._reanchor_world_x(-128.0, 128.0, 0.0, why="near")
        self.assertAlmostEqual(sess._world_bias, 0.0, places=3)
        # 2) 进入 HOLD 后即使 _visual_dx=+128px 也不触发旧「假 HOLD」退回 WALK
        sess.tick(10.0)
        sess.tick(10.06)
        sess.tick(10.16)
        self.assertEqual(sess.st.phase, "HOLD")
        sess.tick(10.40)
        self.assertEqual(sess.st.phase, "HOLD")
        self.assertEqual(int(getattr(sess, "_hold_miss", 0) or 0), 0)
        # 未抓牢超时（仍停在地面 y0）→ 正常走 _tier_retry_or_abort() 进 TIER_WALK
        sess._tier_hold_start_at = 9.0
        sess._tier_hold_prev_wy = 462.0
        sess.tick(11.0)
        self.assertEqual(sess.st.phase, "TIER_WALK")
        self.assertGreaterEqual(sess._tier_retries_total, 1)

    def test_align_ignores_quantized_vx_after_stopped(self) -> None:
        node = _FakeNode(200.0, 800.0, 500.0)
        rc = _FakeRc((500.0, 462.0), node)
        sess = ClimbSession(rc, ClimbCfg(tiered_diag_enabled=False))
        sess.start(rope_world_x=500.0, top_y=200.0, bottom_y=462.0)
        sess._goto("ALIGN", 10.0)
        sess.st.held_dir = None
        sess._dir_released_at = 9.4  # 松键已 0.6s >= 0.45s
        sess._wx_velocity = lambda win=0.4: -126.0  # 16px 量化假速度
        sess._align_wx_stable = lambda _n, _x: True
        sess._visual_dx = lambda *_a, **_kw: None
        sess._tick_align(10.0)
        self.assertEqual(sess.st.phase, "JUMP")

    def test_dual_bench_counts_tiered_internal_retries(self) -> None:
        from src.engine.dual_rope_bench import BenchTarget, DualBenchConfig, DualRopeBenchFSM

        class _MockClimb:
            def __init__(self) -> None:
                self.done = False
                self.ok = False
                self.result = {}
                self._grab_retry = 0
                self._tier_tries_used = 1
                self._tier_ultra_idx = 0
                self._tier_retries_total = 1
                self.cfg = ClimbCfg()
                self._step = 0

            def tick(self, _now: float) -> str:
                self._step += 1
                if self._step == 1:
                    return "TIER_WALK"
                self.done = True
                self.ok = True
                return "HOLD"

        graph = SimpleNamespace(
            nodes={
                1: _FakeNode(200.0, 800.0, 500.0),
                2: _FakeNode(200.0, 800.0, 260.0),
            },
            edges=[],
            ladder_ropes={},
        )
        rc = _FakeRc((500.0, 222.0), graph.nodes[2])
        target = BenchTarget(
            ladder_id=1,
            bottom_pid=1,
            top_pid=2,
            rope_x=500.0,
            top_y=260.0,
            bottom_y=500.0,
            gap_px=0.0,
            low_x_min=200.0,
            low_x_max=800.0,
            top_x_min=200.0,
            top_x_max=800.0,
            return_ok=True,
            return_cost=1.0,
        )
        fsm = DualRopeBenchFSM(
            graph, rc, target,
            cfg=DualBenchConfig(rounds=1, ladder_id=1),
            world_fn=lambda: (500.0, 222.0),
            platform_fn=lambda: 2,
        )
        fsm._begin_round(10.0)
        fsm.state = "CLIMB"
        fsm._phase_at = 10.0
        fsm._climb = _MockClimb()
        fsm.tick(10.1)
        fsm.tick(10.2)
        self.assertEqual(len(fsm.records), 1)
        rec = fsm.records[0]
        self.assertTrue(rec["ok"])
        self.assertFalse(rec["one_shot"])
        self.assertGreaterEqual(rec["jumps"], 2)

    def test_tiered_approach_flips_side_away_from_cross_map_portal(self) -> None:
        # 复现 104010000 L#1@725 vs 隐藏门 in01@(642, 396)：side=left 起点 640 距门仅 2px，应自动翻到 side=right(810)
        node = _FakeNode(489.0, 951.0, 396.0)
        rc = _FakeRc((600.0, 338.0), node)
        rc.graph.cross_map_portals = [(642.0, 396.0)]
        sess = ClimbSession(rc, ClimbCfg())
        sess.st.start_platform = 1
        plan = sess.plan_tiered_approach(600.0, 725.0, 489.0, 951.0, allow_direct=False)
        self.assertEqual(plan["tier"], "wide")
        self.assertEqual(plan["side"], "right")
        self.assertAlmostEqual(plan["start_x"], 810.0, places=1)
        self.assertEqual(plan["dir_to_rope"], "left")

    def test_direct_hold_has_extra_airborne_grace_before_retry(self) -> None:
        node = _FakeNode(200.0, 800.0, 500.0)
        rc = _FakeRc((500.0, 462.0), node)
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=500.0, top_y=200.0, bottom_y=462.0)
        self.assertEqual(sess._tier_plan["tier"], "direct")
        sess.tick(10.0)
        sess.tick(10.06)
        sess.tick(10.16)
        self.assertEqual(sess.st.phase, "HOLD")
        # 0.65s 内不应提前重试（须等待 >= 0.50 + 0.30 + 0.30 = 1.10s）
        sess.tick(10.81)
        self.assertEqual(sess.st.phase, "HOLD")
        # 超过 1.10s 仍停在地面才触发重试
        sess.tick(11.30)
        self.assertEqual(sess.st.phase, "TIER_WALK")
        self.assertGreaterEqual(sess._tier_retries_total, 1)

    def test_single_side_wide_retry_adapts_runup_and_start_x(self) -> None:
        # 复现 100040000 L#4 (rx=-1383, P#13=[-1430,-598], avail=(27,765))
        node = _FakeNode(-1430.0, -598.0, 1325.0)
        rc = _FakeRc((-1300.0, 1267.0), node)
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=-1383.0, top_y=1090.0, bottom_y=1285.0)
        self.assertEqual(sess._tier_plan["tier"], "wide")
        self.assertAlmostEqual(sess._tier_plan["start_x"], -1298.0, places=1)
        self.assertAlmostEqual(sess._tier_plan["runup_sec"], 0.25, places=3)
        # 重试 #1：runup 升至 0.37s
        sess._tier_retry_or_abort(10.0, rc.wp)
        self.assertEqual(sess._tier_tries_used, 1)
        self.assertAlmostEqual(sess._tier_plan["runup_sec"], 0.37, places=3)
        # 重试 #2：start_x 收近到 rx+55=-1328，runup=0.22s
        sess._tier_retry_or_abort(11.0, rc.wp)
        self.assertEqual(sess._tier_tries_used, 2)
        self.assertAlmostEqual(sess._tier_plan["start_x"], -1328.0, places=1)
        self.assertAlmostEqual(sess._tier_plan["runup_sec"], 0.22, places=3)

    def test_tiny_island_uses_island_direct_without_runup(self) -> None:
        # 复现 100000006 P#7=[-759,-681]（宽 78px）L#1 rx=-710
        node = _FakeNode(-759.0, -681.0, -145.0)
        rc = _FakeRc((-735.0, -183.0), node)
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=-710.0, top_y=-443.0, bottom_y=-182.0)
        self.assertEqual(sess._tier_plan["tier"], "island_direct")
        self.assertAlmostEqual(sess._tier_plan["start_x"], -710.0, places=1)
        self.assertEqual(sess.st.phase, "TIER_WALK")
        # 走至绳轴正下方 -> TIER_STILL -> TIER_DIRECT（禁止切入 TIER_RUNUP 横向助跑）
        rc.wp = (-710.0, -183.0)
        sess.tick(10.0)
        self.assertEqual(sess.st.phase, "TIER_STILL")
        sess.tick(10.25)
        self.assertEqual(sess.st.phase, "TIER_DIRECT")
        rc.drv.events.clear()
        sess.tick(10.26)
        self.assertIn(("down", "up"), rc.drv.events)
        self.assertNotIn(("down", "left"), rc.drv.events)
        self.assertNotIn(("down", "right"), rc.drv.events)

    def test_tier_active_blocks_legacy_scan_and_island_direct_nudges_retry(self) -> None:
        # 1) _tier_active=True 时 _scan_allowed 恒为 False（严禁落入旧交替微扫）
        node = _FakeNode(-759.0, -681.0, -145.0)  # 宽 78px, L#1 rx=-710 -> avail=(29,9)
        rc = _FakeRc((-735.0, -183.0), node)
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=-710.0, top_y=-443.0, bottom_y=-182.0)
        self.assertTrue(sess._tier_active)
        self.assertFalse(sess._scan_allowed(0.0, 0.0, 5.0, 20.0, on_start_ground=True))

        # 2) island_direct 在 HOLD 期间若 rise_now <= 15（即使未满足 _on_start_ground）也应触发 _tier_retry_or_abort
        sess._goto("HOLD", 10.0)
        sess.st.y0_world = -183.0
        sess._tier_hold_start_at = 10.0
        sess._tier_hold_prev_wy = -175.0
        rc.wp = (-710.0, -175.0)  # rise_now = -8 <= 15
        sess._start_ground_y = lambda _wp: None
        sess.tick(11.15)  # 0.40 + 0.30 + 0.30 = 1.00s
        self.assertEqual(sess.st.phase, "TIER_WALK")
        self.assertEqual(sess._tier_tries_used, 1)
        self.assertEqual(sess._tier_plan["tier"], "island_direct")
        self.assertAlmostEqual(sess._tier_plan["runup_sec"], 0.0, places=3)
        self.assertGreaterEqual(sess._tier_plan["start_x"], -743.0)
        self.assertLessEqual(sess._tier_plan["start_x"], -697.0)
        # avail_left(29) >= avail_right(9) -> try #1 先向宽侧 -8 (-718)，try #2 再向 +6 (-704)
        self.assertAlmostEqual(sess._tier_plan["start_x"], -718.0, places=1)
        sess._tier_retry_or_abort(12.0, rc.wp)
        self.assertEqual(sess._tier_tries_used, 2)
        self.assertAlmostEqual(sess._tier_plan["start_x"], -704.0, places=1)
        self.assertAlmostEqual(sess._tier_plan["runup_sec"], 0.0, places=3)

    def test_verify_skips_step_out_on_narrow_dst_platform(self) -> None:
        # 复现 101030103 R#7：P#12=[125,152] 宽仅 27px，而上方 18px 的 P#13=[119,434] 宽 315px；
        # VERIFY 即使 pid=13 也不得按 303px 余量踏出掉下 P#12，且 STEP_OFF 应经紧邻容差直接成功。
        n11 = _FakeNode(127.0, 318.0, -311.0)
        n12 = _FakeNode(125.0, 152.0, -461.0)
        n13 = _FakeNode(119.0, 434.0, -479.0)
        rc = _FakeRc((138.0, -519.0), n13)
        rc.graph.nodes = {11: n11, 12: n12, 13: n13}
        rc.platform_of = lambda _wp: 13
        rc.feet_offset_world = 58.0
        sess = ClimbSession(rc, ClimbCfg())
        sess.st.start_platform = 11
        sess.st.dst_pid = 12
        sess.st.rope_world_x = 138.0
        sess.st.top_y = -459.0
        sess.st.bottom_y = -325.0
        sess.st.y0_world = -370.0
        sess.st.best_y_world = -519.0
        sess._step_off_dir = lambda _wp: "right"
        sess._goto("VERIFY", 10.0)
        sess.tick(10.05)
        self.assertEqual(sess.st.phase, "STEP_OFF")
        self.assertEqual(sess._so_step_sec, 0.0)
        sess.tick(10.10)
        sess.tick(10.15)
        sess.tick(10.20)
        self.assertTrue(sess.done)
        self.assertTrue(sess.ok)
        self.assertNotIn(("down", "right"), rc.drv.events)
        self.assertNotIn(("down", rc.jump_key), rc.drv.events)

    def test_hold_enters_top_hold_on_dst_platform_despite_late_start_wy(self) -> None:
        # 复现 101030103 R#7：start_wy 中段才采到导致 rise=64px < 134*0.70，
        # 量化落到上方 18px 的紧邻平台 #13，feet_wy=-473.5 ∈ [-485,-453] → 应立即进 TOP_HOLD。
        n11 = _FakeNode(127.0, 318.0, -311.0)
        n12 = _FakeNode(125.0, 152.0, -461.0)
        n13 = _FakeNode(119.0, 434.0, -479.0)
        rc = _FakeRc((130.5, -531.5), n13)
        rc.graph.nodes = {11: n11, 12: n12, 13: n13}
        rc.platform_of = lambda _wp: 13
        rc.feet_offset_world = 58.0
        sess = ClimbSession(rc, ClimbCfg())
        sess.st.start_platform = 11
        sess.st.dst_pid = 12
        sess.st.rope_world_x = 138.0
        sess.st.top_y = -459.0
        sess.st.bottom_y = -325.0
        sess.st.y0_world = -467.5
        sess.st.best_y_world = -531.5
        sess._start_wy = None
        sess._start_ground_y = lambda _wp: None
        sess._rope_above = lambda _n, _x: False
        sess._goto("HOLD", 10.0)
        sess._tick_hold(10.1)
        self.assertEqual(sess.st.phase, "TOP_HOLD")

    def test_off_platform_rope_clamps_runup_before_cliff_on_start_and_retry(self) -> None:
        # 复现 101030108 P#20=[787,923] 配台外绳 L#9@734：首跳与重试 #1 均不得越崖未起跳先坠落。
        node = _FakeNode(787.0, 923.0, -495.0)
        rc = _FakeRc((850.0, -562.0), node)
        rc.graph.nodes = {20: node}
        rc.platform_of = lambda _wp: 20
        sess = ClimbSession(rc, ClimbCfg())
        sess.start(rope_world_x=734.0, top_y=-653.0, bottom_y=-482.0)
        from src.engine.jump_model import walk_distance
        p0 = sess._tier_plan
        self.assertEqual(p0["dir_to_rope"], "left")
        self.assertGreaterEqual(p0["start_x"] - 787.0, 48.0)
        self.assertLessEqual(walk_distance(p0["runup_sec"]), (p0["start_x"] - 787.0) - 13.5)
        # 重试 #1 原会把 runup 加到 0.37s，台外绳必须再次被防越崖截断（按 C-437 Physics.wzjson 加速位移核对）
        sess._tier_retry_or_abort(10.0, rc.wp)
        p1 = sess._tier_plan
        self.assertGreaterEqual(p1["start_x"] - 787.0, 48.0)
        self.assertLessEqual(walk_distance(p1["runup_sec"]), (p1["start_x"] - 787.0) - 13.5)

    def test_short_ladder_in_top_band_enters_top_hold_instead_of_tier_retry(self) -> None:
        # 复现 101030108 L#10（96px 短梯 P#25 y=-650 → P#30 y=-754）：
        # 单跳已达 P#30 有符号到顶带（feet_wy=-760 ∈ [-778,-746]），虽 rise_now=0 也不得误触发 C-409 重试。
        n25 = _FakeNode(620.0, 811.0, -650.0)
        n30 = _FakeNode(485.0, 754.0, -754.0)
        rc = _FakeRc((715.0, -818.0), n30)
        rc.graph.nodes = {25: n25, 30: n30}
        rc.platform_of = lambda _wp: 30
        rc.feet_offset_world = 58.0
        sess = ClimbSession(rc, ClimbCfg())
        sess.st.start_platform = 25
        sess.st.dst_pid = 30
        sess.st.rope_world_x = 715.0
        sess.st.top_y = -752.0
        sess.st.bottom_y = -656.0
        sess.st.y0_world = -818.0
        sess.st.best_y_world = -818.0
        sess._tier_active = True
        sess._tier_plan = {"tier": "wide", "side": "left", "dir_to_rope": "right", "start_x": 640.0, "runup_sec": 0.25}
        sess._rope_grab_confirmed = False
        sess._tier_hold_start_at = 10.0
        sess._start_wy = None
        sess._start_ground_y = lambda _wp: None
        sess._rope_above = lambda _n, _x: False
        sess._goto("HOLD", 10.0)
        sess._tick_hold(11.0)  # > lag_grace(0.30) + confirm(0.30)
        self.assertEqual(sess.st.phase, "TOP_HOLD")

    def test_tiered_up_after_jump_key_order_non_blocking(self) -> None:
        node = _FakeNode(200.0, 800.0, 500.0)
        rc = _FakeRc((415.0, 462.0), node)
        cfg = ClimbCfg(tiered_up_after_jump=True, tiered_up_after_jump_delay=0.045, jump_hold=0.085)
        sess = ClimbSession(rc, cfg)
        sess.start(rope_world_x=500.0, top_y=250.0, bottom_y=462.0)
        self.assertEqual(sess.st.phase, "TIER_WALK")
        sess.tick(10.0)
        self.assertEqual(sess.st.phase, "TIER_STILL")
        sess.tick(10.21)
        self.assertEqual(sess.st.phase, "TIER_RUNUP")
        rc.drv.events.clear()
        sess.tick(10.22)  # sub=0: down right
        self.assertEqual(rc.drv.events, [("down", "right")])
        runup_end = sess._tier_next_at
        sess.tick(runup_end + 0.005)  # sub=1: down jump
        self.assertEqual(rc.drv.events, [("down", "right"), ("down", "alt")])
        up_at = sess._tier_next_at
        self.assertAlmostEqual(up_at - (runup_end + 0.005), 0.045, places=3)
        sess.tick(up_at - 0.01)  # 未到期不提前按 up
        self.assertEqual(rc.drv.events, [("down", "right"), ("down", "alt")])
        sess.tick(up_at + 0.002)  # sub=2: down up
        self.assertEqual(rc.drv.events, [("down", "right"), ("down", "alt"), ("down", "up")])
        jump_up_at = sess._tier_next_at
        sess.tick(jump_up_at + 0.002)  # sub=3: up jump -> TIER_CROSS
        self.assertEqual(sess.st.phase, "TIER_CROSS")
        self.assertEqual(
            rc.drv.events,
            [("down", "right"), ("down", "alt"), ("down", "up"), ("up", "alt")],
        )
        # 穿越窗到期松方向但保持 ↑
        sess.tick(jump_up_at + 0.002 + cfg.tiered_rope_cross_sec + 0.01)
        self.assertIn(("up", "right"), rc.drv.events)
        self.assertNotIn(("up", "up"), rc.drv.events)


if __name__ == "__main__":
    unittest.main()
