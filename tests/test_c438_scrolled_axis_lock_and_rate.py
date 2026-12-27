"""C-438：scrolled 非滚动轴锁死 + 快路径 20Hz 定位节拍回归测试。"""
import unittest
from types import SimpleNamespace

import cv2
import numpy as np

from src.engine.grind_bot import VisionWorker
from src.vision.minimap_locator import MODE_FULL_THUMB, MODE_SCROLLED, MinimapLocator


def _make_vertical_scrolled_locator(canvas_w: int = 174, canvas_h: int = 310) -> MinimapLocator:
    """构造一个类似 101000000（横向不滚动、纵向滚动）的合成 scrolled 定位器。"""
    loc = object.__new__(MinimapLocator)
    loc.pad_px = 12
    loc.min_score = 0.50
    loc.minimap_mode = MODE_SCROLLED
    loc._scale_cache = {}
    loc._sobel_cache = {}
    loc._last_offset = None
    loc._last_scale = None
    loc._last_scale_used = 1.0
    loc._fast_chain = 0
    loc._fast_warm = False
    loc._vy_pending_seq = None
    loc._axis_locked = ""

    # 构造竖向周期条纹 + 少量横向细节的纹理（模拟魔法密林树干，未锁 X 时容易横向滑动）
    rng = np.random.default_rng(438)
    canvas = np.zeros((canvas_h, canvas_w), dtype=np.uint8)
    for y in range(0, canvas_h, 16):
        canvas[y:y + 3, 10:canvas_w - 10] = 180
    # 两侧纵向树干
    canvas[:, 20:28] = 140
    canvas[:, canvas_w - 28:canvas_w - 20] = 140
    # 纵向唯一特征块（确保 Y 轴可精确匹配）
    for y in range(20, canvas_h - 20, 30):
        x0 = 40 + (y * 7) % (canvas_w - 90)
        canvas[y:y + 10, x0:x0 + 18] = int(100 + (y % 120))
    noise = rng.integers(0, 18, size=(canvas_h, canvas_w), dtype=np.uint8)
    loc._canvas_gray = np.clip(canvas.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    return loc


class TestC438ScrolledAxisLockAndRate(unittest.TestCase):
    def test_axis_search_bounds_locks_non_scrolling_x(self):
        loc = _make_vertical_scrolled_locator(canvas_w=174, canvas_h=310)
        padded_w = 174 + 2 * loc.pad_px  # 198
        padded_h = 310 + 2 * loc.pad_px  # 334
        view_w, view_h = 178, 112

        # X 轴：scaled_w=174 <= view_w+2=180 → 锁死在居中 (-2) ±1px
        x1, x2, lock_x = loc._axis_search_bounds(padded_w, view_w, prev_p=4, window=20, lock_non_scroll=True)
        self.assertTrue(lock_x)
        self.assertEqual((x1, x2), (9, 189))
        # Y 轴：scaled_h=310 > view_h+2=114 → 正常 ±20px 搜索
        y1, y2, lock_y = loc._axis_search_bounds(padded_h, view_h, prev_p=80, window=20, lock_non_scroll=True)
        self.assertFalse(lock_y)
        self.assertEqual((y1, y2), (60, 212))

    def test_vertical_scrolled_slow_and_fast_lock_x_offset(self):
        loc = _make_vertical_scrolled_locator(canvas_w=174, canvas_h=310)
        view_w, view_h = 178, 112
        true_oy = 95

        # 构造视口：canvas(174) 居中放入 178 宽视口（左右各 2px 黑边），并故意在左侧加亮条干扰
        frame = np.zeros((200, 240, 3), dtype=np.uint8)
        view_gray = np.zeros((view_h, view_w), dtype=np.uint8)
        view_gray[:, 2:2 + 174] = loc._canvas_gray[true_oy:true_oy + view_h, :]
        frame[10:10 + view_h, 10:10 + view_w] = cv2.cvtColor(view_gray, cv2.COLOR_GRAY2BGR)

        # 1) 慢路径：应锁死 X 到 [-3, -1]，Y 精确命中 95
        off_slow, score_slow, err_slow = loc._match_offset(frame, 10, 10, view_w, view_h)
        self.assertEqual(err_slow, "")
        self.assertIsNotNone(off_slow)
        self.assertGreater(score_slow, 0.85)
        self.assertEqual(loc._axis_locked, "x")
        self.assertGreaterEqual(off_slow[0], -3.0)
        self.assertLessEqual(off_slow[0], -1.0)
        self.assertAlmostEqual(off_slow[1], float(true_oy), delta=1.0)

        # 2) 快路径：即便人为污染 _last_offset 的 X 到 -8.0，仍必须被拉回 [-3, -1]
        loc._last_offset = (-8.0, float(true_oy - 2))
        loc._last_scale = 1.0
        off_fast, score_fast, err_fast = loc._match_offset(frame, 10, 10, view_w, view_h)
        self.assertEqual(err_fast, "")
        self.assertIsNotNone(off_fast)
        self.assertGreater(score_fast, 0.85)
        self.assertEqual(loc._axis_locked, "x")
        self.assertGreaterEqual(off_fast[0], -3.0)
        self.assertLessEqual(off_fast[0], -1.0)
        self.assertAlmostEqual(off_fast[1], float(true_oy), delta=1.0)

    def test_horizontal_scrolled_locks_y_offset(self):
        loc = _make_vertical_scrolled_locator(canvas_w=320, canvas_h=110)
        padded_w = 320 + 2 * loc.pad_px
        padded_h = 110 + 2 * loc.pad_px
        _, _, lock_x = loc._axis_search_bounds(padded_w, 178, None, None, lock_non_scroll=True)
        y1, y2, lock_y = loc._axis_search_bounds(padded_h, 112, None, None, lock_non_scroll=True)
        self.assertFalse(lock_x)
        self.assertTrue(lock_y)
        # centered py = 12 + round(0.5*(110-112)) = 11 → [10, 12+112]
        self.assertEqual((y1, y2), (10, 124))

    def test_full_thumb_does_not_lock_axes(self):
        loc = _make_vertical_scrolled_locator(canvas_w=174, canvas_h=310)
        padded_w = 174 + 2 * loc.pad_px
        x1, x2, lock_x = loc._axis_search_bounds(padded_w, 178, None, None, lock_non_scroll=False)
        self.assertFalse(lock_x)
        self.assertEqual((x1, x2), (0, padded_w))

    def test_vision_worker_locate_interval_by_mode_and_warmth(self):
        bot = object.__new__(VisionWorker)

        bot.locator = SimpleNamespace(minimap_mode=MODE_FULL_THUMB, _fast_warm=False, _last_offset=None)
        self.assertAlmostEqual(bot._resolve_locate_interval(), 0.04)

        bot.locator = SimpleNamespace(minimap_mode=MODE_SCROLLED, _fast_warm=False, _last_offset=None)
        self.assertAlmostEqual(bot._resolve_locate_interval(), 0.20)

        bot.locator = SimpleNamespace(minimap_mode=MODE_SCROLLED, _fast_warm=True, _last_offset=None)
        self.assertAlmostEqual(bot._resolve_locate_interval(), 0.05)

        bot.locator = SimpleNamespace(minimap_mode=MODE_SCROLLED, _fast_warm=False, _last_offset=(-2.0, 95.0))
        self.assertAlmostEqual(bot._resolve_locate_interval(), 0.05)


if __name__ == "__main__":
    unittest.main()
