"""C-407 全面自查修复回归测试：
1. path_fsm._edge_penalty(): 唯一回位通路前 7 次失败保留豁免封顶，>=8 次解除豁免并告警，防 17 次死循环重试；
2. grind_bot.VisionWorker._locate_player(): fusion 模式下已有新鲜 YOLO 人物框时跳过二次/三次慢速 OpenCV 搜索。
"""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.engine.grind_bot import VisionWorker
from src.engine.path_fsm import PathFSM


class AuditFixesTest(unittest.TestCase):
    def test_only_route_exemption_drops_after_8_failures(self):
        fsm = PathFSM.__new__(PathFSM)
        logs = []
        fsm.log = logs.append
        fsm._pen_cache = {}
        fsm._pen_epoch = 0
        fsm._fails = {(10, 11, "JUMP_UP", None): 4}
        fsm._feasible = lambda e: True
        fsm._is_main_rope = lambda e: False
        fsm._is_only_route = lambda e: True
        fsm._orphan_cap = lambda: 120.0
        fsm._layer_switch_penalty = lambda e: 0.0
        fsm.lock_direct_route = False
        edge = SimpleNamespace(from_id=10, to_id=11, action="JUMP_UP", ladder_id=None)

        pen_4 = fsm._edge_penalty(edge)
        self.assertLessEqual(pen_4, 120.0)

        fsm._pen_cache.clear()
        fsm._fails[(10, 11, "JUMP_UP", None)] = 8
        pen_8 = fsm._edge_penalty(edge)
        self.assertGreaterEqual(pen_8, fsm.FAIL_PENALTY_MAX)
        self.assertTrue(any("解除拉黑豁免" in msg for msg in logs))

    def test_fusion_skips_slow_guided_and_global_when_yolo_box_fresh(self):
        w = VisionWorker.__new__(VisionWorker)
        loc = MagicMock()
        loc.find.return_value = SimpleNamespace(matched=False, source="none")
        w._anchor_locator = loc
        w.effective_player_mode = lambda: "fusion"
        fake_det = SimpleNamespace(bbox=(100, 200, 40, 60), score=0.9)
        w._fresh_players = lambda: [fake_det]
        w._yolo_anchor = lambda d: SimpleNamespace(matched=True, source="yolo", point=(120, 260), score=0.9)

        res = w._locate_player(frame=object(), prev=(110, 250))
        self.assertTrue(res.matched)
        self.assertEqual(res.source, "yolo")
        # 只允许跑 1 次快窗口校验（allow_global=False），不得再触发 guide_roi 或全局搜索
        self.assertEqual(loc.find.call_count, 1)
        _, kwargs = loc.find.call_args
        self.assertFalse(kwargs.get("allow_global", True))


if __name__ == "__main__":
    unittest.main()
