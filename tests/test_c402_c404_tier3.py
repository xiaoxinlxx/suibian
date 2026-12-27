"""C-402 / C-403 / C-404 第三梯队回归测试：
1. C-402：`GrindBot` 接入 `AttackStallGuard`（久打不动先换向 reorient，再临时抑制 suppress 并从 `_fresh_monsters` 过滤）；
2. C-403：Web 拓扑 `build_topology()` 透出 `mob_spawns` 与平台 `mob_spawn_count`，且前端 `app.js` 保持 E9/E10 门禁不破；
3. C-404：`ClimbSession._tick_verify()` 几何到顶兜底（修复 C-381 `TOP_HOLD` 提前 VERIFY 已站上目标高度却因 `pid=None` 判 `ok=False`）。
"""
import unittest
from types import SimpleNamespace

from src.engine.climb_fsm import ClimbSession, ClimbState
from src.engine.grind_bot import ControlWorker, Snapshot
from src.vision.yolo_detector import Detection
from web.runtime_engine import build_topology


class AttackStallGuardWiringTest(unittest.TestCase):
    def _make_worker(self) -> ControlWorker:
        cw = ControlWorker.__new__(ControlWorker)
        cw.cfg = {
            "screen_center_x": 683.0,
            "attack_stall_guard_enabled": True,
            "attack_stall_reorient_sec": 3.0,
            "attack_stall_suppress_sec": 6.0,
            "attack_stall_suppression_sec": 3.0,
        }
        cw.dbg = {}
        cw.facing = "right"
        cw.log = lambda *a: None
        cw.vision = SimpleNamespace(
            snapshot=lambda: Snapshot(player_anchor=(600.0, 420.0))
        )
        cw._release_attack = lambda: None
        cw._release_moves = lambda: None
        cw._tap_nb = lambda k: None
        cw._turn_guard_span = lambda: 0.05
        return cw

    def test_reorient_then_suppress_and_filter_from_fresh_monsters(self):
        cw = self._make_worker()
        mob = Detection(name="zombie", conf=0.9, bbox=(650, 380, 40, 50), obs_ts=10.0)
        # 8 次攻击跨过 3.0s → 触发 reorient
        act = None
        for i in range(8):
            act = cw._check_attack_stall(mob, 10.0 + i * 0.45)
        self.assertEqual(act, "reorient")
        # 继续 8 次跨过 6.0s → 触发 suppress
        for i in range(8):
            act = cw._check_attack_stall(mob, 13.6 + i * 0.45)
        self.assertEqual(act, "suppress")
        # 抑制期内 `_fresh_monsters` 自动过滤该目标
        snap = Snapshot(monsters=[mob], player_anchor=(600.0, 420.0), yolo_ts=17.0)
        self.assertEqual(cw._fresh_monsters(snap, now=17.1), [])
        # 过抑制期（3.0s）后恢复可选
        mob2 = Detection(name="zombie", conf=0.9, bbox=(650, 380, 40, 50), obs_ts=20.4)
        snap2 = Snapshot(monsters=[mob2], player_anchor=(600.0, 420.0), yolo_ts=20.4)
        self.assertEqual(len(cw._fresh_monsters(snap2, now=20.5)), 1)


class TopologyMobSpawnsTest(unittest.TestCase):
    def test_build_topology_exposes_mob_spawns_and_platform_counts(self):
        entry = {
            "id": 101030112,
            "name": "第3军营",
            "streetName": "魔法密林",
            "footholds": [
                {"id": 1, "x1": -200, "y1": 200, "x2": 200, "y2": 200, "prev": 0, "next": 0}
            ],
            "ladderRopes": [],
            "portals": [],
            "mobs": [
                {"id": "1110100", "x": -50, "y": 195, "cy": 200, "fh": 1},
                {"id": "1110100", "x": 80, "y": 195, "cy": 200, "fh": 1},
            ],
            "miniMap": {},
        }
        topo = build_topology(entry)
        self.assertEqual(len(topo["mob_spawns"]), 2)
        self.assertEqual(topo["mob_spawns"][0], {"id": "1110100", "x": -50, "y": 200})
        self.assertEqual(topo["platforms"][0]["mob_spawn_count"], 2)


class ClimbVerifyTopFallbackTest(unittest.TestCase):
    def test_verify_accepts_geometric_top_when_pid_none_and_rope_gone(self):
        sess = ClimbSession.__new__(ClimbSession)
        sess.st = ClimbState(
            phase="VERIFY",
            start_platform=1,
            dst_pid=6,
            dst_y=-120.0,
            y0_world=100.0,
            best_y_world=-158.0,
            rope_world_x=787.0,
        )
        sess.rc = SimpleNamespace(
            feet_offset_world=38.0,
            platform_of=lambda wp: None,
            graph=SimpleNamespace(nodes={}),
        )
        sess.done = False
        sess.ok = False
        sess.result = None
        sess.log = lambda *a: None
        sess._sense = lambda now: (None, None, (787.0, -158.0))  # feet_wy = -120.0 == dst_y
        sess._rope_above = lambda now, a: False
        sess._step_off_dir = lambda wp: "right"
        sess._goto = lambda ph, now: setattr(sess.st, "phase", ph)

        sess._tick_verify(10.0)
        self.assertTrue(sess.ok)
        self.assertEqual(sess.st.phase, "STEP_OFF")

    def test_verify_rejects_when_still_on_start_platform(self):
        sess = ClimbSession.__new__(ClimbSession)
        sess.st = ClimbState(
            phase="VERIFY",
            start_platform=1,
            dst_pid=6,
            dst_y=-120.0,
            y0_world=100.0,
            best_y_world=-158.0,
        )
        sess.rc = SimpleNamespace(
            feet_offset_world=38.0,
            platform_of=lambda wp: 1,
            graph=SimpleNamespace(nodes={}),
        )
        sess.done = False
        sess.ok = False
        sess.result = None
        sess.log = lambda *a: None
        sess._sense = lambda now: (None, None, (787.0, -158.0))
        sess._rope_above = lambda now, a: False

        sess._tick_verify(10.0)
        self.assertFalse(sess.ok)
        self.assertEqual(sess.st.phase, "FAIL")


if __name__ == "__main__":
    unittest.main()
