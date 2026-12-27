import time
import unittest
from types import SimpleNamespace

from src.engine.climb_fsm import ClimbCfg, ClimbSession


class _RecDrv:
    def __init__(self):
        self.events = []

    def key_down(self, key):
        self.events.append(("down", key))

    def key_up(self, key):
        self.events.append(("up", key))

    def press(self, key, dur=0.05):
        self.events.append(("press", key, dur))


def _make_session(
    wx: float = 787.0,
    wy: float = -190.0,
    rope_world_x: float = 787.0,
    anchor_x=700.0,
    rope_screen_x=700.0,
    nav_state_fn=None,
):
    drv = _RecDrv()
    logs = []
    cur_w = [wx, wy]
    rc = SimpleNamespace(
        drv=drv,
        jump_key="alt",
        world_fn=lambda: (cur_w[0], cur_w[1]),
        graph=None,
        platform_of=lambda _w: 1,
        sensor=None,
        hint_dir=None,
        rope_world_x=rope_world_x,
        minimap_x_offset=0.0,
    )
    sess = ClimbSession(
        rc,
        ClimbCfg(),
        log=lambda m: logs.append(str(m)),
        nav_state_fn=nav_state_fn,
    )
    sess.start(rope_world_x)
    sess._world = lambda: (cur_w[0], cur_w[1])
    anchor = None if anchor_x is None else SimpleNamespace(cx=anchor_x, cy=410.0)
    rope = None if rope_screen_x is None else SimpleNamespace(cx=rope_screen_x, top=200.0, bottom=400.0)
    sess._sense = lambda _now: (anchor, rope, (cur_w[0], cur_w[1]))
    sess._visual_dx = (
        lambda _a, _r, _w: None
        if (anchor_x is None or rope_screen_x is None)
        else float(rope_screen_x - anchor_x)
    )
    return sess, drv, logs, cur_w


class TestClimbIceRetryFixes(unittest.TestCase):
    def test_1_goto_walk_resets_scan_prev_vertical_so_realigned_retry_jumps_vertical(self):
        """R19 回归：首跳纯垂直抓空回 WALK 重对齐居中后，第二跳必须纯垂直起跳而不是被旧标记强迫斜跳。"""
        sess, _drv, logs, _cur_w = _make_session(
            wx=784.0, rope_world_x=787.0, anchor_x=700.0, rope_screen_x=697.0
        )
        now = 100.0
        sess._grab_retry = 1
        sess._scan_prev_vertical = True  # 首跳（108px 外）残留

        # 退回 WALK 必须清掉 _scan_prev_vertical
        sess._goto("WALK", now)
        self.assertFalse(sess._scan_prev_vertical)

        # 重对齐完成后进入 JUMP
        sess._goto("ALIGN", now + 1.0)
        sess._align_wx_prev = 784.0
        sess._align_stable_n = 3
        sess._tick_align(now + 1.05)
        self.assertEqual(sess.st.phase, "JUMP")
        self.assertTrue(sess._from_walk_align_retry)

        sess._settle_done = True
        sess._settle_started_at = now + 0.5
        sess._up_at = now + 1.05
        sess._tick_jump(now + 1.10)
        self.assertIsNone(sess._pending_air_key, f"重对齐居中后不应被旧标记强迫斜跳：{logs}")
        self.assertTrue(sess._scan_prev_vertical)
        self.assertTrue(any("重对齐 ALIGN 已确认居中" in m for m in logs), logs)

    def test_2_retry_mid_offset_skips_pre_adjust_to_avoid_double_move_overshoot(self):
        """R3/R5 回归：重抓轮次 20<|dxs|<=45px 时跳过地面起跳前修正，交由抛物线斜跳一次消化。"""
        sess, drv, logs, _cur_w = _make_session(
            wx=755.0, rope_world_x=787.0, anchor_x=700.0, rope_screen_x=735.0
        )
        now = 200.0
        sess._goto("JUMP", now)
        sess._grab_retry = 1
        sess._jump_screen_diff = 35.0
        sess._jump_world_resid = 32.0
        sess._settle_done = False
        sess._settle_started_at = now - 0.5
        sess.st.t_phase = now - 0.5

        # step 0：|dxs|=35px <= 45px 的重抓轮次应跳过地面起跳前修正
        sess._tick_jump(now)
        self.assertEqual(int(getattr(sess, "_pre_adj", 0) or 0), 0, f"重抓不应先做地面起跳前修正：{logs}")
        self.assertIsNone(getattr(sess, "_micro_key", None))
        self.assertTrue(sess._settle_done)
        self.assertTrue(any("跳过起跳前修正" in m for m in logs), logs)

        # step 1：应直接走抛物线斜跳消化 35px 偏差
        sess._up_at = now
        sess._tick_jump(now + 0.01)
        self.assertEqual(sess._pending_air_key, "right", logs)
        self.assertFalse(any(ev == ("down", "right") for ev in drv.events))

    def test_3_align_holds_during_ice_slide_vx_above_18_and_samples_during_settle(self):
        """R3/R5/R19 回归：冰面滑行余速 25~39px/s 仍需在 ALIGN 等停稳，且停稳窗内照常采样 _wx_hist。"""
        nav_box = [
            SimpleNamespace(world_x=787.0, world_y=-190.0, vx=30.0, confidence=0.9, regime="follow", micro_active=True)
        ]
        sess, drv, _logs, cur_w = _make_session(
            wx=787.0, rope_world_x=787.0, anchor_x=None, rope_screen_x=None,
            nav_state_fn=lambda: nav_box[0],
        )
        now = 300.0
        sess._goto("ALIGN", now)
        sess._align_wx_prev = 787.0
        sess._align_stable_n = 3

        # vx=30px/s（此前 <=40 会直接放行起跳）→ 现在必须等停稳
        sess._tick_align(now + 0.05)
        self.assertEqual(sess.st.phase, "ALIGN")
        self.assertGreaterEqual(sess.feasibility_delays, 1)

        # 0.7s 后仍未刹停（此前 0.5s 就放弃等待）→ 仍继续等
        sess._tick_align(now + 0.70)
        self.assertEqual(sess.st.phase, "ALIGN")

        # 刹停至 vx=12px/s → 放行起跳
        nav_box[0] = SimpleNamespace(
            world_x=787.0, world_y=-190.0, vx=12.0, confidence=0.9, regime="follow", micro_active=True
        )
        sess._tick_align(now + 0.80)
        self.assertEqual(sess.st.phase, "JUMP")

        # 验证停稳窗内会照常调用 _sense（不发按键），以累积松键后的真实滑行速度
        sense_calls = []
        sess2, drv2, _logs2, _cur_w2 = _make_session(wx=787.0, rope_world_x=787.0)
        sess2._sense = lambda t: (sense_calls.append(t), None, None, (787.0, -190.0))[1:]
        sess2._goto("ALIGN", 400.0)
        sess2._walk_settle_until = 400.25
        sess2._tick_align(400.05)
        self.assertEqual(len(sense_calls), 1)
        self.assertEqual(drv2.events, [])
        self.assertEqual(sess2.st.phase, "ALIGN")

    def test_4_jump_inherits_align_vis_rejected_and_ignores_false_icicle_vision(self):
        """R2/R3/R16/R19 回归：ALIGN 拒收背景冰柱假视野后，JUMP 必须延续拒收，不按假视野微修或斜跳甩飞。"""
        sess, drv, logs, _cur_w = _make_session(
            wx=797.0, rope_world_x=787.0, anchor_x=700.0, rope_screen_x=641.0
        )  # world=-10, vis_dx=-59（差 49px > 45）
        now = 500.0
        sess._goto("JUMP", now)
        sess._grab_retry = 1
        sess._from_walk_align_retry = True
        sess._scan_prev_vertical = False
        sess._jump_screen_diff = None
        sess._jump_world_resid = -10.0
        sess._align_vis_rejected = True
        sess._settle_done = False
        sess._settle_started_at = now - 0.5
        sess.st.t_phase = now - 0.5

        # step 0：不得按 -59px 做起跳前修正
        sess._tick_jump(now)
        self.assertEqual(int(getattr(sess, "_pre_adj", 0) or 0), 0, logs)
        self.assertIsNone(getattr(sess, "_micro_key", None))
        self.assertTrue(sess._settle_done)

        # step 1：不得按 -59px 做抛物线斜跳，应按世界残差 -10px 纯垂直起跳
        sess._up_at = now
        sess._tick_jump(now + 0.01)
        self.assertIsNone(sess._pending_air_key, f"延续拒收假视野后应纯垂直起跳：{logs}")
        self.assertTrue(any("JUMP 延续 ALIGN 视觉误检拒收" in m for m in logs), logs)
        self.assertFalse(any(ev == ("down", "left") for ev in drv.events))

    def test_5_align_in_tol_wait_starts_when_entering_tolerance_not_t_phase(self):
        """R4/R20 回归：ALIGN 长滑行 >1.5s 后首次进入 |resid|<=tol，仍须等冰面 vx<=18px/s 再起跳。"""
        nav_box = [
            SimpleNamespace(world_x=778.0, world_y=-190.0, vx=45.0, confidence=0.9, regime="follow", micro_active=True)
        ]
        sess, _drv, _logs, cur_w = _make_session(
            wx=720.0, rope_world_x=787.0, anchor_x=None, rope_screen_x=None,
            nav_state_fn=lambda: nav_box[0],
        )
        t0 = 600.0
        sess._goto("ALIGN", t0)
        # 在 ALIGN 中走了 2.0s 才进入 |resid| <= 10（超过 1.5s）
        cur_w[0] = 778.0
        sess._align_wx_prev = 778.0
        sess._align_stable_n = 3
        sess._tick_align(t0 + 2.0)
        self.assertEqual(sess.st.phase, "ALIGN", "刚进容差带时 vx=45 必须等停稳，不能因 t_phase>1.5s 直接放行")
        self.assertGreaterEqual(sess.feasibility_delays, 1)

        # 刹停后放行
        nav_box[0] = SimpleNamespace(
            world_x=778.0, world_y=-190.0, vx=10.0, confidence=0.9, regime="follow", micro_active=True
        )
        sess._tick_align(t0 + 2.3)
        self.assertEqual(sess.st.phase, "JUMP")


if __name__ == "__main__":
    unittest.main()
