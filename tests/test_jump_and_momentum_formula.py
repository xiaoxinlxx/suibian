import unittest
from types import SimpleNamespace

from src.engine.climb_fsm import ClimbCfg, ClimbSession
from src.engine.jump_model import PHYS, landing_time_for_dy, max_span_for_dy, peak_time
from src.engine.platform_graph import PlatformEdge, PlatformGraph, PlatformNode


class _RecDrv:
    def __init__(self):
        self.events = []

    def key_down(self, key):
        self.events.append(("down", key))

    def key_up(self, key):
        self.events.append(("up", key))

    def press(self, key, dur=0.05):
        self.events.append(("press", key, dur))


def _make_dyn_session(wx: float, rope_x: float, vx: float, micro_active: bool = False):
    drv = _RecDrv()
    ns = SimpleNamespace(
        world_x=wx, world_y=-190.0, vx=vx, confidence=0.95, regime="follow", micro_active=micro_active
    )
    rc = SimpleNamespace(
        drv=drv,
        jump_key="space",
        world_fn=lambda: (wx, -190.0),
        graph=None,
        platform_of=lambda _w: 1,
        sensor=None,
        hint_dir=None,
        rope_world_x=rope_x,
        minimap_x_offset=-15.3,
    )
    cfg = ClimbCfg(
        speed_pct=105.0,
        jump_pct=100.0,
        momentum_edge_enabled=True,
        momentum_dynamic=True,
    )
    sess = ClimbSession(rc, cfg, log=lambda _m: None, nav_state_fn=lambda: ns)
    sess.start(rope_x, gap_px=45.0, top_y=-455.0, bottom_y=-202.0)
    sess._plat_lo = -800.0
    sess._plat_hi = 2340.0
    sess.st.held_dir = "right" if rope_x > wx else "left"
    sess._head_verified_dx = lambda _now: None
    return sess, drv


class TestJumpAndMomentumFormulas(unittest.TestCase):
    def test_landing_time_for_upward_jump_uses_descending_branch(self):
        """上跳 dy=-50px 必须返回下降支落台时间（> t_peak），而非上升支穿台时间。"""
        t_up = landing_time_for_dy(-50.0, PHYS, jump_pct=100.0)
        self.assertIsNotNone(t_up)
        self.assertGreater(t_up, peak_time(PHYS, jump_pct=100.0))
        self.assertAlmostEqual(t_up, 0.4418, places=3)
        span = max_span_for_dy(-50.0, speed_pct=100.0, p=PHYS, jump_pct=100.0)
        self.assertGreater(span, 50.0)

    def test_cur_vx_uses_kalman_nav_state_even_without_micro_active(self):
        """纯小地图模式（micro_active=False）下 _cur_vx 也应优先读取 XKalman 的 nav_state.vx。"""
        sess, _ = _make_dyn_session(wx=730.0, rope_x=787.0, vx=128.0, micro_active=False)
        self.assertAlmostEqual(sess._cur_vx(100.0), 128.0, places=3)

    def test_dynamic_momentum_blocks_low_speed_early_takeoff(self):
        """131341 回归：left 来向刚起步 vx=-75px/s (< 0.70*131.25) 时禁止在 -74px 提前起跳。"""
        sess, _ = _make_dyn_session(wx=861.0, rope_x=787.0, vx=-75.0, micro_active=True)
        res = sess._can_momentum_takeoff(100.0, (861.0, -190.0), 861.0, 852.0, True)
        self.assertIsNone(res)

    def test_dynamic_momentum_no_double_latency_and_aims_peak(self):
        """有视觉时直用 vis_dx；无视觉时自动补齐 0.22s 小地图滞后（world=-99px → 等效 -70px 触发，world=-70px 视为已偏晚拒绝）。"""
        # 1) vis 命中：world=-105, vis=-70 → 直用 vis=-70 触发，触发点落在 66~75px 甜点
        sess_vis, _ = _make_dyn_session(wx=892.0, rope_x=787.0, vx=-131.0, micro_active=True)
        sess_vis._head_verified_dx = lambda _now: -70.0
        res_vis = sess_vis._can_momentum_takeoff(100.0, (892.0, -190.0), 892.0, 877.0, True)
        self.assertIsNotNone(res_vis)
        _mdir, _mdx, _mvis, _mvx, _mpw, _mroom, _trig_dx, _t_target = res_vis
        self.assertEqual(_mdir, "left")
        self.assertAlmostEqual(_mdx, -70.0, places=1)
        self.assertGreaterEqual(_t_target, 0.255)
        self.assertGreaterEqual(_trig_dx, 66.0)
        self.assertLessEqual(_trig_dx, 75.0)

        # 2) vis=None：world=-99px，补 0.22s*131=28.82px 滞后 → 等效 -70.18px 触发
        sess_w, _ = _make_dyn_session(wx=886.0, rope_x=787.0, vx=-131.0, micro_active=True)
        res_w = sess_w._can_momentum_takeoff(100.0, (886.0, -190.0), 886.0, 871.0, True)
        self.assertIsNotNone(res_w)
        self.assertAlmostEqual(res_w[1], -70.18, places=1)

        # 3) vis=None 且 world 已逼近到 -70px（真实已剩 -41px）→ 拒绝晚跳
        sess_late, _ = _make_dyn_session(wx=857.0, rope_x=787.0, vx=-131.0, micro_active=True)
        self.assertIsNone(sess_late._can_momentum_takeoff(100.0, (857.0, -190.0), 857.0, 842.0, True))

    def test_jump_step1_keeps_align_vis_rejection_even_with_world_bias(self):
        """153057 R19 回归：存在 _world_bias 偏移时，JUMP step 1 仍须按 _jump_world_resid 延续 ALIGN 假视野拒收。"""
        logs = []
        sess, drv = _make_dyn_session(wx=798.0, rope_x=787.0, vx=0.0, micro_active=False)
        sess.log = logs.append
        sess._sense = lambda _now: ((700.0, 480.0), (638.0, 300.0, 460.0), (798.0, -190.0))
        sess._visual_dx = lambda _a, _r, _w: -62.0
        now = 500.0
        sess._goto("JUMP", now)
        sess._grab_retry = 1
        sess._from_walk_align_retry = True
        sess._scan_prev_vertical = False
        sess._jump_screen_diff = None
        sess._jump_world_resid = -11.0
        sess._world_bias = 18.0  # 会把 _eff_wx 推偏，使 rope - _eff_wx = -29（|-62 - (-29)| = 33 <= 45）
        sess._align_vis_rejected = True
        sess._settle_done = True
        sess._up_at = now

        sess._tick_jump(now + 0.01)
        self.assertFalse(
            any("扫绳/微修正后抛物线斜跳 left（视野差 -62px" in m for m in logs),
            f"step 1 不得再消费被拒收的 -62px 假视野：{logs}",
        )
        self.assertTrue(any("JUMP 延续 ALIGN 视觉误检拒收" in m for m in logs), logs)

    def test_find_path_from_position_does_not_double_count_edge_horizontal_span(self):
        """跳跃边 edge.cost 已含动作耗时，find_path_from_position 不得再把 arrival_x-departure_x 重复计费。"""
        g = PlatformGraph(map_id=999999)
        g.add_node(PlatformNode(id=1, x_min=0, x_max=200, y=0, length=200))
        g.add_node(PlatformNode(id=2, x_min=300, x_max=500, y=0, length=200))
        g.add_edge(PlatformEdge(
            from_id=1, to_id=2, action="JUMP_RIGHT", cost=0.60,
            trigger_x=180, takeoff_x=180.0, landing_x=320.0,
        ))
        path, metric = g.find_path_from_position(
            from_id=1, from_x=180.0, to_id=2, to_x=320.0, return_metric=True, speed_pct=1.0
        )
        self.assertEqual(len(path), 1)
        # 起点已在 takeoff_x=180，落点已在 to_x=320，步行时间为 0，总代价应精确等于 edge.cost=0.60s (60)
        self.assertEqual(metric[0], 60)


if __name__ == "__main__":
    unittest.main()
