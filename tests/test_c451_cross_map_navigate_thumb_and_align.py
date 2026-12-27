"""C-451: 跨图寻路 full_thumb 裁边 2^mag 换算、ALIGN_PORTAL 零步往返保护与 --to-pid top 单测。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

import cv2
import numpy as np

from src.vision.minimap_locator import MinimapLocator, configure_foot_offset
from tools.run_navigate import UnifiedMapCatalog
from tools.run_victoria_tour import PortalHop, VictoriaTourRunner


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"


class _FakeDrv:
    def __init__(self) -> None:
        self.down = set()

    def key_down(self, k: str) -> None:
        self.down.add(k)

    def key_up(self, k: str) -> None:
        self.down.discard(k)

    def release_all_keys(self) -> None:
        self.down.clear()


class _FakePathFSM:
    def __init__(self) -> None:
        self.starts = []
        self.done = False
        self.ok = False
        self.state = "PLAN"
        self.stats = SimpleNamespace(edges_done=0, replans=0, failures={})

    def start(self, target_pid: int) -> None:
        self.starts.append(int(target_pid))
        self.done = False
        self.ok = False


class TestC451CrossMapNavigate(unittest.TestCase):
    def test_full_thumb_cropped_canvas_uses_2mag_and_trim(self) -> None:
        """211010000 裁边画布 (204x86) 应走 2^mag + trim=(4,10)，消除 -50.5px 纵向误差。"""
        cat = UnifiedMapCatalog()
        g = cat.load_graph(211010000)
        configure_foot_offset({"minimap_feet_offset_world": 38.0})
        loc = MinimapLocator(g, pad_px=12, min_score=0.55, map_id=211010000)
        self.assertTrue(loc._use_mag_scale)
        self.assertEqual(loc._mag_scale, 16.0)
        # 复现 logs/live_preview.jpg: inner_box=(7,82,204,86), dot=(50,59)
        res = loc._thumb_world((7, 82, 204, 86), (50.0, 59.0))
        self.assertIsNotNone(res)
        wx, wy = res
        p1 = g.nodes[1]
        sx = max(float(p1.x_min), min(float(p1.x_max), wx))
        expected_y = float(p1.surface_y_at(sx))
        feet_y = wy + 38.0
        self.assertLessEqual(abs(feet_y - expected_y), 10.0, f"feet_y={feet_y} vs expected_y={expected_y}")

    def test_full_thumb_uncropped_panel_keeps_legacy_ratio(self) -> None:
        """当 inner_box 为未裁边面板（与 canvas 尺寸相差 >2px）或未裁边合成画布时，保留旧比例公式。"""
        cat = UnifiedMapCatalog()
        g = cat.load_graph(211040000)
        loc = MinimapLocator(g, pad_px=12, min_score=0.55, map_id=211040000)
        # run_grind.py 面板框 (213x102) 与 canvas (209x91) 差 >2px → 必须沿用 w_wz/bw
        wx, wy = loc._thumb_world((0, 0, 213, 102), (100.0, 50.0))
        mm = g.minimap_meta
        self.assertAlmostEqual(wx, 100.0 * (float(mm["width"]) / 213.0) - float(mm["centerX"]), places=3)
        self.assertAlmostEqual(wy, 50.0 * (float(mm["height"]) / 102.0) - float(mm["centerY"]), places=3)

        # 未裁边合成画布 -> _use_mag_scale=False -> 走旧比例公式
        img = np.zeros((50, 100, 3), dtype=np.uint8)
        ok, buf = cv2.imencode(".png", img)
        self.assertTrue(ok)
        b64 = base64.b64encode(buf.tobytes()).decode("ascii")
        fg = SimpleNamespace(
            nodes={}, ladder_ropes={},
            minimap_meta={
                "width": 1600, "height": 800, "centerX": 800, "centerY": 400,
                "magnification": 4, "canvasWidth": 100, "canvasHeight": 50, "canvas": b64,
            },
        )
        loc2 = MinimapLocator(fg, map_id=999998)
        self.assertFalse(loc2._use_mag_scale)
        self.assertEqual(loc2._thumb_world((0, 0, 100, 50), (50.0, 25.0)), (0.0, 0.0))

    def test_align_portal_breaks_zero_edge_ping_pong(self) -> None:
        """无更近平台且零步往返 >=2 次时保持 ALIGN_PORTAL；确实在其他平台时仍退回 NAVIGATE。"""
        cat = UnifiedMapCatalog()
        g = cat.load_graph(211010000)
        runner = VictoriaTourRunner(
            catalog=cat,
            cap=SimpleNamespace(),
            driver=_FakeDrv(),
            tour_maps=[211010000, 211020000],
            feet_offset=38.0,
            preview=False,
            log=lambda _m: None,
        )
        runner.graph = g
        runner.path_fsm = _FakePathFSM()
        runner.cur_hop = PortalHop(src_map=211010000, dst_map=211020000, src_pid=1,
                                   portal_name="east00", portal_x=1901.0, portal_y=-271.0,
                                   target_portal_name="west00", dst_pid=1)
        runner._set_phase("ALIGN_PORTAL", 10.0)
        runner._latest_pid = 1
        runner._latest_world = (-367.0, -54.5)  # feet_y=-16.5 vs expect_y=34 (差 50.5px > 42px)

        # 第一次 (bounces=0 < 2) → 允许退回 NAVIGATE
        runner._align_zero_edge_bounces = 0
        runner._tick(10.05)
        self.assertEqual(runner.phase, "NAVIGATE")
        self.assertEqual(len(runner.path_fsm.starts), 1)

        # 第二次 (bounces=2 >= 2 且无更近平台) → 保持 ALIGN_PORTAL 并朝门右行
        runner._set_phase("ALIGN_PORTAL", 11.0)
        runner._latest_pid = 1
        runner._latest_world = (-367.0, -54.5)
        runner._align_zero_edge_bounces = 2
        runner._tick(11.05)
        self.assertEqual(runner.phase, "ALIGN_PORTAL")
        self.assertIn("right", runner.driver.down)

        # 若真实站在其他平台 (pid=2 != 1) → 仍必须退回 NAVIGATE
        runner._latest_pid = 2
        runner._tick(11.10)
        self.assertEqual(runner.phase, "NAVIGATE")

    def test_profile_model_and_pick_top_platform_211040000(self) -> None:
        """config 切至龙港守法市民 (105%/112%) 且存在对应模型；211040000 top 选择最宽顶层 P#13。"""
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        self.assertEqual(cfg.get("player_profile"), "龙港守法市民")
        self.assertEqual(float(cfg.get("movement_speed_percent")), 105.0)
        self.assertEqual(float(cfg.get("jump_power_percent")), 112.0)
        model_path = ROOT / "assets" / "players" / "龙港守法市民" / "best.onnx"
        self.assertTrue(model_path.is_file())

        cat = UnifiedMapCatalog(speed_pct=105.0, jump_pct=112.0)
        g4 = cat.load_graph(211040000)
        runner = VictoriaTourRunner(
            catalog=cat, cap=SimpleNamespace(), driver=_FakeDrv(),
            tour_maps=[211040000], preview=False, log=lambda _m: None,
            player_model=str(model_path), final_target_top=True,
        )
        runner.graph = g4
        runner._latest_pid = 1
        self.assertEqual(runner.player_model, str(model_path))
        self.assertEqual(runner._pick_top_platform_pid(), 13)

    def test_tracker_accepts_alpha_trimmed_panel_taller_than_canvas(self) -> None:
        """Unity alpha 裁边导致 canvas_h < panel_h（如 211000000 102 vs 113）时不得拒框并削掉底行黄点。"""
        from src.vision.tracker import MinimapTracker

        rng = np.random.default_rng(42)
        canvas = rng.integers(30, 120, size=(102, 209), dtype=np.uint8)
        frame = np.full((768, 1366, 3), 240, dtype=np.uint8)
        # 在 (5, 72, 209, 113) 绘入比 canvas 高 11px 的小地图框（顶部 11px 为 Unity 裁掉的透明天空留白）
        panel_bgr = np.full((113, 209, 3), 30, dtype=np.uint8)
        panel_bgr[11:113, :, :] = np.stack([canvas, canvas, canvas], axis=2)
        # 在实际 canvas 底部放入明黄玩家点（panel y=95..100 -> frame y=167..172）
        panel_bgr[95:100, 40:45, :] = (20, 245, 250)
        frame[72:72 + 113, 5:5 + 209] = panel_bgr
        # 外框纯白边闭合轮廓（外围加暗灰底衬让 Canny 抓出闭合框）
        frame[68:72, 1:218] = 80
        frame[185:189, 1:218] = 80
        frame[68:189, 1:5] = 80
        frame[68:189, 214:218] = 80

        tr = MinimapTracker()
        tr.set_expected_canvas_image(canvas, identity=211000000)
        res = tr.detect(frame)
        self.assertIsNotNone(res.inner_box)
        bx, by, bw, bh = res.inner_box
        self.assertGreaterEqual(by + bh, 72 + 100, f"底行被截断: inner_box={res.inner_box}")
        self.assertTrue(res.is_detected, f"底部黄点未检出: {res}")
        bg_score = tr._cached_box_background_score(frame[0:260, 0:460], res.inner_box)
        self.assertIsNotNone(bg_score)
        self.assertGreaterEqual(float(bg_score), 0.50)

    def test_axis_search_bounds_expands_for_alpha_trimmed_non_scroll_axis(self) -> None:
        """211000000 横向 scrolled（trim_y=11.0）Y 轴应放宽 ±ceil(11) 找回真实竖偏；trim_x=3.0 仍锁 ±1。"""
        cat = UnifiedMapCatalog()
        g = cat.load_graph(211000000)
        loc = MinimapLocator(g, pad_px=12, min_score=0.55, map_id=211000000)
        self.assertTrue(loc._use_mag_scale)
        # Y 轴: canvas_h=102, view_h=102, padded_h=126, trim_y=11.0 → 放宽 ±11px => [1, 125]
        y1, y2, lock_y = loc._axis_search_bounds(126, 102, prev_p=None, window=None, lock_non_scroll=True, axis="y")
        self.assertTrue(lock_y)
        self.assertEqual((y1, y2), (1, 125))
        # 快路径锁定到 prev_p=7 (oy=-5) 后收敛至 [5, 111]
        y1f, y2f, lock_yf = loc._axis_search_bounds(126, 102, prev_p=7, window=16, lock_non_scroll=True, axis="y")
        self.assertTrue(lock_yf)
        self.assertEqual((y1f, y2f), (5, 111))
        # X 轴（若不滚动, trim_x=3.0 <= 3.5）保持 C-438 ±1px 紧锁
        x1, x2, lock_x = loc._axis_search_bounds(226, 202, prev_p=None, window=None, lock_non_scroll=True, axis="x")
        self.assertTrue(lock_x)
        self.assertEqual((x1, x2), (11, 215))

    def test_align_portal_wall_stall_near_target_presses_up(self) -> None:
        """在出口平台抵边停滞且 |dx|<=28px 时应原地按 UP 转 WAIT_MAP_CHANGE，不再死循环退回 NAVIGATE。"""
        cat = UnifiedMapCatalog()
        g = cat.load_graph(211000000)
        drv = _FakeDrv()
        runner = VictoriaTourRunner(
            catalog=cat, cap=SimpleNamespace(), driver=drv,
            tour_maps=[211000000, 211000200], feet_offset=38.0,
            preview=False, log=lambda _m: None,
        )
        runner.graph = g
        runner.path_fsm = _FakePathFSM()
        runner.cur_hop = PortalHop(src_map=211000000, dst_map=211000200, src_pid=1,
                                   portal_name="west00", portal_x=-3871.0, portal_y=89.0,
                                   target_portal_name="east00", dst_pid=1)
        runner.portal_retries = 3  # sweep_off = -16 -> target_x = -3887
        runner._set_phase("ALIGN_PORTAL", 10.0)
        runner._latest_pid = 1
        runner._latest_world = (-3872.9, 55.0)  # dx = -14.1 (<=28), feet_y=93 vs expect_y=94
        runner._align_stall_x0 = -3872.9
        runner._align_stall_ts = 10.0
        runner.portal_dir = "left"
        runner._tick(12.1)
        self.assertEqual(runner.phase, "WAIT_MAP_CHANGE")
        self.assertIn("up", drv.down)
        self.assertEqual(runner.portal_retries, 4)
        self.assertEqual(len(runner.path_fsm.starts), 0)


if __name__ == "__main__":
    unittest.main()
