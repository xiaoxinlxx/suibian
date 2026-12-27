import unittest
from types import SimpleNamespace

import numpy as np

from src.engine.grind_bot import ControlWorker, Snapshot
from src.engine.platform_graph import PlatformEdge, PlatformGraph, PlatformNode
from src.engine.skill_select import SkillChoice
from src.vision.camera_prior import CameraWorldPrior


def _textured_scene(h=240, w=512, shift_x=0):
    """生成带棋盘与随机纹理的合成背景，便于测试稀疏光流平移估计。"""
    rng = np.random.default_rng(42)
    base = rng.integers(30, 220, size=(h, w + 120), dtype=np.uint8)
    # 叠加清晰的高反差方格块，保证 goodFeaturesToTrack 稳定命中
    for y in range(60, 190, 24):
        for x in range(20, w + 100, 32):
            base[y : y + 10, x : x + 10] = 250
            base[y + 10 : y + 18, x + 10 : x + 18] = 15
    x0 = 40 + int(shift_x)
    crop = base[:, x0 : x0 + w]
    return np.stack([crop, crop, crop], axis=-1)


def _make_map_worker(graph):
    w = ControlWorker.__new__(ControlWorker)
    w.cfg = {"mode": "map", "path_allow_portal": False}
    w.grind_mode = "map"
    w.graph = graph
    w.auto_switch_enabled = True
    w.auto_switch_platforms = [1, 2, 3]
    w.auto_switch_revisit_cd = 6.0
    w.auto_switch_fail_backoff = 20.0
    w.auto_switch_starve_cap = 30.0
    w.auto_switch_w_mob = 2.0
    w.auto_switch_w_starve = 0.25
    w.auto_switch_w_cost = 1.0
    w.auto_switch_w_pingpong = 2.5
    w.auto_switch_w_recency = 1.5
    w._sw_init_ts = 0.0
    w._sw_last_visited_ts = {}
    w._sw_cooldown_until = {}
    w._sw_fail_backoff_until = {}
    w._sw_fail_counts = {}
    w._sw_prev_pid = None
    w._sw_history = []
    w._sw_mob_mem = {}
    w._sw_mob_mem_ts = 0.0
    w._sw_forced_leave_pid = None
    w._sw_forced_leave_until = 0.0
    w._sw_target_pid = None
    w.path_fsm = None
    w.home_pid = 1
    w._home_bounds = None
    w._stay_pid = 1
    w._stay_since = 100.0
    w._last_target_at = 100.0
    w.dbg = {}
    w.logs = []
    w.log = w.logs.append
    w._release_moves = lambda: None
    w._is_dead_mob = lambda _m: False
    w._is_filtered_mob = lambda _m: False
    w._monster_in_ui = lambda _b: False
    return w


class TestMapModeAndCameraPrior(unittest.TestCase):
    def test_camera_prior_tracks_flow_during_yellow_dot_loss_and_expires(self):
        cp = CameraWorldPrior(max_coast_sec=2.5)
        f0 = _textured_scene(shift_x=0)
        f1 = _textured_scene(shift_x=16)  # 镜头向右移动 +16px

        # 1) 正常小地图定位，锚定 camera_world = (1000 - 250, -100 - 150) = (750, -250)
        r0 = cp.update(f0, 10.0, locate_ok=True, world_xy=(1000.0, -100.0), player_anchor=(250.0, 150.0), map_id=211040000)
        self.assertEqual(r0.source, "anchored")
        self.assertAlmostEqual(r0.camera_world[0], 750.0, places=1)

        # 2) 黄点丢失（locate_ok=False），镜头右移 +16px，人物锚点仍在 (250, 150) → 兜底 world_x ≈ 1016
        r1 = cp.update(f1, 10.05, locate_ok=False, world_xy=None, player_anchor=(250.0, 150.0), map_id=211040000)
        self.assertEqual(r1.source, "flow_fallback")
        self.assertTrue(r1.flow_valid)
        self.assertIsNotNone(r1.fallback_world)
        self.assertAlmostEqual(r1.fallback_world[0], 1016.0, delta=3.5)

        # 3) 超过 2.5s 后兜底过期，拒绝无限漂移
        r2 = cp.update(f1, 13.0, locate_ok=False, world_xy=None, player_anchor=(250.0, 150.0), map_id=211040000)
        self.assertEqual(r2.source, "expired")
        self.assertIsNone(r2.fallback_world)

    def test_visible_mobs_by_platform_uses_camera_world_when_anchor_blinks(self):
        g = PlatformGraph(map_id=999)
        g.add_node(PlatformNode(id=1, x_min=0, x_max=1000, y=0, length=1000))
        g.add_node(PlatformNode(id=2, x_min=0, x_max=1000, y=-200, length=1000))
        w = _make_map_worker(g)
        mob_p2 = SimpleNamespace(center=(300.0, 150.0), bbox=(280, 120, 40, 80))  # foot_y = 200
        # camera_world = (100, -400) → mob world = (400, -200) → 精确落到平台 #2
        snap = Snapshot(
            ts=100.0, locate_ok=False, player_anchor=None,
            camera_world=(100.0, -400.0), monsters=[mob_p2],
        )
        counts = w._visible_mobs_by_platform(snap, [1, 2])
        self.assertEqual(counts[2], 1)
        self.assertEqual(counts[1], 0)

    def test_switch_path_cost_uses_current_world_x_to_pick_closer_platform(self):
        g = PlatformGraph(map_id=999)
        g.add_node(PlatformNode(id=1, x_min=0, x_max=1000, y=0, length=1000))
        g.add_node(PlatformNode(id=2, x_min=0, x_max=300, y=-200, length=300))
        g.add_node(PlatformNode(id=3, x_min=700, x_max=1000, y=-200, length=300))
        # 两条绳梯边自身 cost 相同，但 #2 在左端 x=100，#3 在右端 x=900
        g.add_edge(PlatformEdge(from_id=1, to_id=2, action="CLIMB_ROPE_UP", cost=1.5, trigger_x=100, takeoff_x=100.0, landing_x=100.0))
        g.add_edge(PlatformEdge(from_id=1, to_id=3, action="CLIMB_ROPE_UP", cost=1.5, trigger_x=900, takeoff_x=900.0, landing_x=900.0))
        w = _make_map_worker(g)

        # 角色站在右端 x=880：去 #3 代价应远小于去 #2
        c2 = w._switch_path_cost(1, 2, from_x=880.0)
        c3 = w._switch_path_cost(1, 3, from_x=880.0)
        self.assertIsNotNone(c2)
        self.assertIsNotNone(c3)
        self.assertLess(c3, c2)

    def test_switch_mob_memory_boosts_recently_seen_platform(self):
        g = PlatformGraph(map_id=999)
        g.add_node(PlatformNode(id=1, x_min=0, x_max=500, y=0, length=500))
        g.add_node(PlatformNode(id=2, x_min=0, x_max=500, y=-200, length=500))
        g.add_node(PlatformNode(id=3, x_min=0, x_max=500, y=-400, length=500))
        g.add_edge(PlatformEdge(from_id=1, to_id=2, action="CLIMB_ROPE_UP", cost=1.5, trigger_x=250))
        g.add_edge(PlatformEdge(from_id=1, to_id=3, action="CLIMB_ROPE_UP", cost=1.5, trigger_x=250))
        w = _make_map_worker(g)
        now = 200.0
        # 5 秒前路过 #3 看到 4 只怪，现在视野外（snap.monsters=[]）
        w._sw_mob_mem[3] = (4.0, now - 5.0)
        snap = Snapshot(ts=now, world_x=250.0, world_y=0.0, locate_ok=True, map_platform_id=1, player_anchor=(600, 400))
        scored = w._score_switch_candidates(1, snap, now)
        self.assertEqual(scored[0][1], 3)
        self.assertGreater(scored[0][2]["mobs"], 2.0)

    def test_map_switch_priority_interrupt_only_fires_in_walk_and_respects_forced_leave(self):
        g = PlatformGraph(map_id=999)
        w = _make_map_worker(g)
        w._platform_now = lambda _s: 1
        w._choose_skill = lambda _s, _now: SkillChoice(kind="aoe", key="w", target=object())
        snap = Snapshot(ts=100.0, locate_ok=True, map_platform_id=1, player_anchor=(600, 400))

        # 1) JUMP 阶段严禁打断
        w.path_fsm = SimpleNamespace(state="JUMP")
        w._sw_target_pid = 2
        self.assertFalse(w._map_switch_priority_interrupt(snap, 100.0))
        self.assertIsNotNone(w.path_fsm)

        # 2) 刚强制离开平台 #1 的防抖期内严禁立刻打断回 #1
        w.path_fsm = SimpleNamespace(state="WALK")
        w._sw_forced_leave_pid = 1
        w._sw_forced_leave_until = 105.0
        self.assertFalse(w._map_switch_priority_interrupt(snap, 100.0))
        self.assertIsNotNone(w.path_fsm)

        # 3) 正常 WALK 途中发现攻击盒内可打目标 → 立即短路中断就地清怪
        w._sw_forced_leave_until = 90.0
        self.assertTrue(w._map_switch_priority_interrupt(snap, 100.0))
        self.assertIsNone(w.path_fsm)
        self.assertIsNone(w._sw_target_pid)

    def test_widescreen_full_platform_empty_triggers_fast_switch_and_clears_fence(self):
        """C-389：中短平台宽屏一眼看完且无怪时，0.8s 即提前换台，且换台前清除电子围栏回撤态。"""
        g = PlatformGraph(map_id=999)
        g.add_node(PlatformNode(id=1, x_min=200, x_max=800, y=0, length=600))
        g.add_node(PlatformNode(id=2, x_min=200, x_max=800, y=-200, length=600))
        g.add_edge(PlatformEdge(from_id=1, to_id=2, action="CLIMB_ROPE_UP", cost=1.5, trigger_x=500))
        w = _make_map_worker(g)
        w.auto_switch_fast_leave = 3.0
        w.auto_switch_idle = 12.0
        w.auto_switch_max_stay = 30.0
        w.climb_sess = None
        w._platform_now = lambda _s: 1
        w._anchor_mode = lambda: False
        w._resolve_world_fence_bounds = lambda nd, _pid: (float(nd.x_min), float(nd.x_max), "world")
        w._in_cast_lock = lambda _now: False
        w._wfence_active = True
        w._wfence_dir = "left"
        started = []

        def _fake_start_path(pid):
            w._wfence_active = False
            started.append(pid)
            return True

        w.start_path = _fake_start_path
        w._set_state = lambda *_a, **_kw: None

        # 宽屏 1366px，角色在 world_x=500, px=683 → 可视区 [-138, 1138]，完整覆盖 [200, 800]
        snap = Snapshot(
            ts=101.0, world_x=500.0, world_y=0.0, locate_ok=True,
            map_platform_id=1, player_anchor=(683, 400), frame_hw=(768, 1366), monsters=[],
        )
        w._last_target_at = 100.0  # 仅空场 1.0s（< 3.0s，但 >= 0.8s 宽屏全览阈值）
        self.assertTrue(w._maybe_auto_switch(snap, 101.0))
        self.assertEqual(started, [2])
        self.assertFalse(w._wfence_active)
        self.assertTrue(any("宽屏全览空场" in m for m in w.logs), w.logs)

    def test_heatmap_static_prior_cold_start_and_switch_fertility_bonus(self):
        """C-389：静态刷怪点先验支持冷启动黄金蹲点，并将平台长期热度反哺至全图换台评分。"""
        from src.engine.skill_select import MobHeatmap

        hm = MobHeatmap(min_samples=3)
        hm.seed_priors(3, [400.0, 440.0, 480.0], weight=0.6)
        camp = hm.golden_camp_x(3, None, now=10.0, anchor_x=300.0, x_min=0.0, x_max=800.0)
        self.assertIsNotNone(camp)
        self.assertGreater(hm.platform_density(3, 10.0), 0.0)

        g = PlatformGraph(map_id=999)
        g.add_node(PlatformNode(id=1, x_min=0, x_max=500, y=0, length=500))
        g.add_node(PlatformNode(id=2, x_min=0, x_max=500, y=-200, length=500))
        g.add_node(PlatformNode(id=3, x_min=0, x_max=500, y=-400, length=500))
        g.add_edge(PlatformEdge(from_id=1, to_id=2, action="CLIMB_ROPE_UP", cost=1.5, trigger_x=250))
        g.add_edge(PlatformEdge(from_id=1, to_id=3, action="CLIMB_ROPE_UP", cost=1.5, trigger_x=250))
        w = _make_map_worker(g)
        w._heatmap = hm
        snap = Snapshot(ts=200.0, world_x=250.0, world_y=0.0, locate_ok=True, map_platform_id=1, player_anchor=(600, 400))
        scored = w._score_switch_candidates(1, snap, 200.0)
        # #2 与 #3 代价/饥饿度/眼前怪数相同，#3 有热力先验 → 优先选 #3
        self.assertEqual(scored[0][1], 3)
        self.assertGreater(scored[0][2]["heat"], 0.0)

    def test_zone_fatigue_breaks_right_side_pingpong_and_overdue_starve_rescues_far_platform(self):
        """C-390（211030000 43min 日志回归）：右大区长时间驻留惩罚 + 超龄饥饿/UCB 打破 #1右↔#3 乒乓。"""
        g = PlatformGraph(map_id=211030000)
        g.add_node(PlatformNode(id=1, x_min=-680, x_max=1850, y=0, length=2530))
        g.add_node(PlatformNode(id=2, x_min=-500, x_max=-100, y=-200, length=400))
        g.add_node(PlatformNode(id=3, x_min=1365, x_max=1688, y=-200, length=323))
        g.add_edge(PlatformEdge(from_id=1, to_id=2, action="CLIMB_ROPE_UP", cost=1.5, trigger_x=-300, takeoff_x=-300.0, landing_x=-300.0))
        g.add_edge(PlatformEdge(from_id=1, to_id=3, action="CLIMB_ROPE_UP", cost=1.5, trigger_x=1500, takeoff_x=1500.0, landing_x=1500.0))
        w = _make_map_worker(g)
        w.auto_switch_platforms = [1, 2, 3]
        zs = w._ensure_zone_scheduler()
        self.assertIsNotNone(zs)
        # 2530px 地图应自动划为 >=2 个空间大区，且超长平台 #1 被拆成 >=2 个逻辑子区
        self.assertGreaterEqual(zs.num_macro_zones, 2)
        self.assertGreaterEqual(len(zs.pid_zones[1]), 2)

        # 模拟角色在右大区（#1 右段 x=1600 与 #3 x=1500 之间）连续刷怪 100 秒
        t = 100.0
        for step in range(100):
            pid_now = 1 if (step % 20 < 15) else 3
            wx_now = 1600.0 if pid_now == 1 else 1500.0
            zs.observe(pid_now, wx_now, t + step, has_mobs=True)

        now = 200.0
        right_mz = zs.macro_zone_for_x(1600.0)
        left_mz = zs.macro_zone_for_x(-300.0)
        self.assertNotEqual(right_mz, left_mz)
        self.assertGreater(zs.macro_fatigue[right_mz], 60.0)
        self.assertLess(zs.macro_fatigue.get(left_mz, 0.0), 1.0)

        # 站在 #1 右段评分：右大区 #3 被疲劳重罚，左大区（#2 或 #1 左子区）胜出
        snap = Snapshot(ts=now, world_x=1600.0, world_y=0.0, locate_ok=True, map_platform_id=1, player_anchor=(683, 400))
        scored = w._score_switch_candidates(1, snap, now)
        top_score, top_pid, top_det = scored[0]
        self.assertNotEqual(int(top_det["macro_zone"]), right_mz)
        self.assertIn(top_pid, (1, 2))
        self.assertGreater(top_det["starve"], 30.0)
        self.assertGreater(top_det["ucb"], 0.0)

    def test_forced_leave_and_grace_window_block_origin_platform_interrupt(self):
        """C-390：强制换台离开原平台前全程禁止原地打断；正常空场切出前 2s 也禁止原地抖动打断。"""
        g = PlatformGraph(map_id=999)
        w = _make_map_worker(g)
        w._platform_now = lambda _s: 1
        w._choose_skill = lambda _s, _now: SkillChoice(kind="aoe", key="w", target=object())
        snap = Snapshot(ts=120.0, locate_ok=True, map_platform_id=1, player_anchor=(600, 400))

        # 1) 强制离台即使已走 15s（远超旧 6s 窗口），只要还在原平台 #1 就禁止打断
        w.path_fsm = SimpleNamespace(state="WALK")
        w._sw_target_pid = 3
        w._sw_origin_pid = 1
        w._sw_is_forced = True
        w._sw_started_at = 100.0
        self.assertFalse(w._map_switch_priority_interrupt(snap, 115.0))
        self.assertIsNotNone(w.path_fsm)

        # 2) 非强制切出后 1.0s (<2.0s) 在原平台 #1 禁止原地打断（防 #3 连续 6 次自打断）
        w._sw_is_forced = False
        w._sw_started_at = 119.0
        self.assertFalse(w._map_switch_priority_interrupt(snap, 120.0))
        self.assertIsNotNone(w.path_fsm)

        # 3) 非强制切出 2.5s 后（>=2.0s）恢复正常中断清怪
        self.assertTrue(w._map_switch_priority_interrupt(snap, 121.5))
        self.assertIsNone(w.path_fsm)

    def test_same_platform_long_split_triggers_nonblocking_zone_transit(self):
        """C-390：超长平台右侧疲劳时，可不经 PathFSM 直接启动同台跨子区非阻塞行走并抵达收尾。"""
        g = PlatformGraph(map_id=211030000)
        g.add_node(PlatformNode(id=1, x_min=-680, x_max=1850, y=0, length=2530))
        w = _make_map_worker(g)
        w.auto_switch_platforms = [1]
        w.auto_switch_fast_leave = 3.0
        w.auto_switch_idle = 12.0
        w.auto_switch_max_stay = 30.0
        w.climb_sess = None
        w._platform_now = lambda _s: 1
        w._in_cast_lock = lambda _now: False
        w._platform_fully_visible = lambda _s: False
        w._set_state = lambda *_a, **_kw: None
        held = []
        w._hold_dir = lambda d: held.append(d)
        w.start_path = lambda _pid: (_ for _ in ()).throw(AssertionError("不应调用 start_path"))

        zs = w._ensure_zone_scheduler()
        for step in range(80):
            zs.observe(1, 1650.0, 100.0 + step, has_mobs=True)

        # 185s 时空场 5s → 触发同台跨区向左侧子区走
        w._last_target_at = 180.0
        snap = Snapshot(ts=185.0, world_x=1650.0, world_y=0.0, locate_ok=True, map_platform_id=1, player_anchor=(683, 400), monsters=[])
        self.assertTrue(w._maybe_auto_switch(snap, 185.0))
        self.assertIsNotNone(w._sw_transit_x)
        # 2530px 拆成 Z0/Z1/Z2 三段，离开 Z2(x=1650) 时优先顺路切往最近未疲劳的中区 Z1(585.0)
        self.assertNotEqual(zs.macro_zone_for_x(w._sw_transit_x), zs.macro_zone_for_x(1650.0))
        self.assertLess(w._sw_transit_x, 1000.0)

        # 途中 tick 应朝左行走
        self.assertTrue(w._tick_same_platform_zone_transit(snap, 185.5))
        self.assertEqual(held[-1], "left")

        # 抵达目标子区中心 ±140px 内自动结束跨区行走
        arrived_snap = Snapshot(ts=189.0, world_x=w._sw_transit_x + 50.0, world_y=0.0, locate_ok=True, map_platform_id=1, player_anchor=(683, 400), monsters=[])
        self.assertFalse(w._tick_same_platform_zone_transit(arrived_snap, 189.0))
        self.assertIsNone(w._sw_transit_x)

    def test_c391_long_platform_forced_stay_prefers_flat_sweep_over_low_mob_climb(self):
        """C-391：超长主底台上限放宽至 45s，且强制切出时若跨台无高密怪群则优先同台零爬绳平推。"""
        g = PlatformGraph(map_id=211030000)
        g.add_node(PlatformNode(id=1, x_min=-680, x_max=1850, y=0, length=2530))
        g.add_node(PlatformNode(id=2, x_min=-600, x_max=-277, y=-200, length=323))
        g.add_edge(PlatformEdge(from_id=1, to_id=2, action="CLIMB_ROPE_UP", cost=5.0, trigger_x=-440, takeoff_x=-440.0, landing_x=-440.0))
        w = _make_map_worker(g)
        w.auto_switch_platforms = [1, 2]
        w.auto_switch_fast_leave = 3.0
        w.auto_switch_idle = 12.0
        w.auto_switch_max_stay = 30.0
        w.climb_sess = None
        w._stay_pid = 1
        w._stay_since = 100.0
        w._platform_now = lambda _s: 1
        w._cur_platform_has_targets = lambda _s: True
        w._in_cast_lock = lambda _now: False
        w._platform_fully_visible = lambda _s: False
        w._set_state = lambda *_a, **_kw: None
        w._hold_dir = lambda _d: None
        started = []
        w.start_path = lambda pid: started.append(pid)

        zs = w._ensure_zone_scheduler()
        for step in range(36):
            zs.observe(1, 1650.0, 100.0 + step, has_mobs=True)

        # 1) 驻留 35s (<45s) 且仍有怪：超长主底台不提前强踢
        w._last_target_at = 134.5
        snap_35 = Snapshot(ts=135.0, world_x=1650.0, world_y=0.0, locate_ok=True, map_platform_id=1, player_anchor=(683, 400), monsters=[])
        self.assertFalse(w._maybe_auto_switch(snap_35, 135.0))

        # 2) 驻留 46s (>=45s) 触发强制切出：#2 无 >=3 怪且非极低耗时，优先走 #1 同台零爬绳子区平推
        w._last_target_at = 145.5
        snap_46 = Snapshot(ts=146.0, world_x=1650.0, world_y=0.0, locate_ok=True, map_platform_id=1, player_anchor=(683, 400), monsters=[])
        self.assertTrue(w._maybe_auto_switch(snap_46, 146.0))
        self.assertIsNotNone(w._sw_transit_x)
        self.assertEqual(started, [])

    def test_c391_measured_travel_ema_and_empty_streak_suppress_bad_climbs(self):
        """C-391：实测高爬绳耗时 EMA + 连续空场秒退连击压制低效空台评分。"""
        g = PlatformGraph(map_id=211030000)
        g.add_node(PlatformNode(id=1, x_min=-680, x_max=1850, y=0, length=2530))
        g.add_node(PlatformNode(id=2, x_min=-500, x_max=-177, y=-200, length=323))
        g.add_node(PlatformNode(id=4, x_min=300, x_max=623, y=-250, length=323))
        g.add_edge(PlatformEdge(from_id=1, to_id=2, action="CLIMB_ROPE_UP", cost=5.0, trigger_x=-340, takeoff_x=-340.0, landing_x=-340.0))
        g.add_edge(PlatformEdge(from_id=1, to_id=4, action="CLIMB_ROPE_UP", cost=5.0, trigger_x=460, takeoff_x=460.0, landing_x=460.0))
        w = _make_map_worker(g)
        w.auto_switch_platforms = [1, 2, 4]
        zs = w._ensure_zone_scheduler()

        # 模拟 #4 实测爬绳耗时 40s（理论 cost=5.0 → effective_cost=7.5）且连续 2 次空场秒退
        zs.record_travel_result(4, 40.0, ok=True)
        self.assertAlmostEqual(zs.effective_cost(4, 5.0), 7.5, places=3)
        zs.record_visit_outcome(4, 1.0, was_empty_leave=True)
        zs.record_visit_outcome(4, 0.8, was_empty_leave=True)
        self.assertEqual(zs.empty_visit_streak[4], 2)

        # 站在与 #2/#4 触发点等距的位置（x=60）评分：#4 应明显落后于 #2
        snap = Snapshot(ts=300.0, world_x=60.0, world_y=0.0, locate_ok=True, map_platform_id=1, player_anchor=(683, 400), monsters=[])
        scored = w._score_switch_candidates(1, snap, 300.0)
        by_pid = {pid: (sc, det) for sc, pid, det in scored if pid in (2, 4)}
        self.assertIn(2, by_pid)
        self.assertIn(4, by_pid)
        sc2, det2 = by_pid[2]
        sc4, det4 = by_pid[4]
        self.assertGreater(sc2, sc4)
        self.assertGreater(det4["cost"], det2["cost"])
        self.assertLess(det4["ucb"], det2["ucb"] * 0.3)


if __name__ == "__main__":
    unittest.main()
