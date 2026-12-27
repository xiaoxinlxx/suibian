"""C-457：fusion 模式铭牌快路径 fast_only=True 离线回归单测。

覆盖：
1. PlayerLocator.find(..., fast_only=True) 在 nametag_fast 失配时绝不调用 _vote()、
   _find_hat()、_edge_search() 或 _global_search()，直接返回 matched=False；
2. PlayerLocator.find(..., guide_roi=..., fast_only=True) 命中时返回 nametag_fast，
   失配时也不落入 _find_hat() / _global_search()；
3. VisionWorker._locate_player() 在 fusion 模式下：
   - 有新鲜 YOLO 框且铭牌失配时快速回退 source="yolo"；
   - 有新鲜 YOLO 框且铭牌快路径命中时优先返回 source="nametag_fast"；
   - prev=None 或 prev 距 YOLO 框较远时，能通过 YOLO 框底边极小 ROI 快速找回 nametag_fast。
"""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

import cv2
import numpy as np

cv2.setNumThreads(1)

from src.engine.grind_bot import VisionWorker
from src.vision.player_locator import AnchorResult, PlayerLocator


def _make_synthetic_nametag() -> np.ndarray:
    """构造一张高对比度 72x16 合成铭牌灰度图（白字黑描边特征）。"""
    tpl = np.full((16, 72), 20, dtype=np.uint8)
    cv2.putText(tpl, "TLZHERO", (4, 13), cv2.FONT_HERSHEY_SIMPLEX, 0.45, 245, 1, cv2.LINE_AA)
    return tpl


def _build_bare_locator(tpl: np.ndarray) -> PlayerLocator:
    loc = PlayerLocator.__new__(PlayerLocator)
    loc.template_dir = ""
    loc.min_score = 0.55
    loc.prev_radius = 420
    loc.min_votes = 2
    loc.hat_to_feet = 38.0
    loc._raw_regions = ()
    loc.regions_base_size = None
    loc._regions_key = None
    loc.exclusion_regions = ()
    loc.coarse_scale = 0.5
    h, w = tpl.shape[:2]
    loc.nametag_size = (w, h)
    loc.feet_offset_y = 0
    loc.parts = [("full", tpl, 0.0, 0.0)]
    loc.hat = None
    loc.hats = []
    loc.nametag_masked = False
    loc.nametag_masked_thr = 0.60
    loc._nt = None
    loc._nt_low_streak = 0
    loc.nt_disabled_reason = ""
    return loc


class TestC457FusionFastOnly(unittest.TestCase):
    def test_fast_only_miss_never_calls_vote_or_global(self):
        tpl = _make_synthetic_nametag()
        loc = _build_bare_locator(tpl)
        loc._vote = MagicMock(side_effect=AssertionError("_vote 不应被调用"))
        loc._global_search = MagicMock(side_effect=AssertionError("_global_search 不应被调用"))
        loc._edge_search = MagicMock(side_effect=AssertionError("_edge_search 不应被调用"))
        loc._find_hat = MagicMock(side_effect=AssertionError("_find_hat 不应被调用"))

        # 纯噪声背景（无铭牌）
        rng = np.random.default_rng(42)
        frame = rng.integers(30, 120, size=(768, 1366, 3), dtype=np.uint8)

        res = loc.find(frame, prev=(680, 400), allow_global=True, fast_only=True)
        self.assertFalse(res.matched)
        self.assertEqual(res.source, "none")
        loc._vote.assert_not_called()
        loc._global_search.assert_not_called()
        loc._edge_search.assert_not_called()
        loc._find_hat.assert_not_called()

        # 即使在右边缘也不触发 _edge_search / _vote
        res_edge = loc.find(frame, prev=(1330, 400), allow_global=True, fast_only=True)
        self.assertFalse(res_edge.matched)
        loc._edge_search.assert_not_called()
        loc._vote.assert_not_called()

    def test_fast_only_guide_roi_hit_and_miss(self):
        tpl = _make_synthetic_nametag()
        loc = _build_bare_locator(tpl)
        loc._vote = MagicMock(side_effect=AssertionError("_vote 不应被调用"))
        loc._global_search = MagicMock(side_effect=AssertionError("_global_search 不应被调用"))
        loc._find_hat = MagicMock(side_effect=AssertionError("_find_hat 不应被调用"))

        frame = np.full((768, 1366, 3), 60, dtype=np.uint8)
        # 在 (600, 420) 贴入合成铭牌
        th, tw = tpl.shape[:2]
        frame[420:420 + th, 600:600 + tw] = cv2.cvtColor(tpl, cv2.COLOR_GRAY2BGR)

        res_hit = loc.find(
            frame,
            prev=None,
            guide_roi=(560, 395, 160, 72),
            allow_global=False,
            fast_only=True,
        )
        self.assertTrue(res_hit.matched)
        self.assertEqual(res_hit.source, "nametag_fast")
        self.assertIsNotNone(res_hit.anchor)
        self.assertAlmostEqual(res_hit.anchor[0], 600 + tw // 2, delta=2)
        self.assertAlmostEqual(res_hit.anchor[1], 420, delta=2)

        # 偏移到空白 ROI → 快速未命中，不触发帽子/全局搜索
        res_miss = loc.find(
            frame,
            prev=None,
            guide_roi=(900, 395, 160, 72),
            allow_global=True,
            fast_only=True,
        )
        self.assertFalse(res_miss.matched)
        loc._find_hat.assert_not_called()
        loc._global_search.assert_not_called()

    def test_fusion_prefers_nametag_fast_and_falls_back_to_yolo_on_miss(self):
        tpl = _make_synthetic_nametag()
        loc = _build_bare_locator(tpl)
        loc._vote = MagicMock(side_effect=AssertionError("_vote 不应被调用"))
        loc._global_search = MagicMock(side_effect=AssertionError("_global_search 不应被调用"))

        w = VisionWorker.__new__(VisionWorker)
        w._anchor_locator = loc
        w.effective_player_mode = lambda: "fusion"
        fake_det = SimpleNamespace(bbox=(616, 360, 40, 60), score=0.92)  # 底边中心 (636, 420)
        w._fresh_players = lambda: [fake_det]

        # 场景 1：画面中有清晰铭牌 → fusion 优先返回 nametag_fast
        frame_ok = np.full((768, 1366, 3), 60, dtype=np.uint8)
        th, tw = tpl.shape[:2]
        frame_ok[420:420 + th, 600:600 + tw] = cv2.cvtColor(tpl, cv2.COLOR_GRAY2BGR)

        res_hit = w._locate_player(frame_ok, prev=(640, 422))
        self.assertTrue(res_hit.matched)
        self.assertEqual(res_hit.source, "nametag_fast")

        # 场景 2：prev=None（或远离 YOLO 框）时，通过 YOLO 底边小 ROI 快速找回 nametag_fast
        res_relock = w._locate_player(frame_ok, prev=None)
        self.assertTrue(res_relock.matched)
        self.assertEqual(res_relock.source, "nametag_fast")

        res_far_prev = w._locate_player(frame_ok, prev=(300, 420))
        self.assertTrue(res_far_prev.matched)
        self.assertEqual(res_far_prev.source, "nametag_fast")

        # 场景 3：铭牌被遮挡失配 → 快速回退 yolo，且不触发 _vote / _global_search
        frame_blank = np.full((768, 1366, 3), 60, dtype=np.uint8)
        res_fb = w._locate_player(frame_blank, prev=(636, 420))
        self.assertTrue(res_fb.matched)
        self.assertEqual(res_fb.source, "yolo")
        self.assertEqual(res_fb.anchor, (636, 420))
        loc._vote.assert_not_called()
        loc._global_search.assert_not_called()


if __name__ == "__main__":
    unittest.main()
