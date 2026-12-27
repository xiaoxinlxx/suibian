"""C-399 / C-400 / C-401 第二梯队回归测试：
1. C-399：Web 拓扑预览过滤 `pt=0` 无目标图（`tm=999999999/0`）的隐形出生点；
2. C-400：小地图 `scrolled` 无先验模板失配时的几何卷轴兜底（边界/插值/残差门控/不污染 `_last_offset`）；
3. C-401：`tools/run_grind.py` `build_reconnect_controller()` 开关、回调绑定与清理验证。
"""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from src.vision.minimap_locator import MODE_SCROLLED, MinimapLocator
from tools.run_grind import build_reconnect_controller
from web.runtime_engine import topology


class TopologyPortalFilterTest(unittest.TestCase):
    def test_filters_pt0_spawn_points_and_keeps_real_portals(self):
        fake_map = {
            "id": 101030112,
            "name": "第3军营",
            "streetName": "魔法密林",
            "footholds": [
                {"id": 1, "x1": -300, "y1": 200, "x2": 300, "y2": 200, "prev": 0, "next": 0}
            ],
            "ladderRopes": [],
            "portals": [
                {"id": 0, "pn": "sp", "pt": 0, "x": 10, "y": 150, "tm": 999999999, "tn": ""},
                {"id": 1, "pn": "sp", "pt": 0, "x": -50, "y": 150, "tm": 0, "tn": ""},
                {"id": 2, "pn": "out00", "pt": 2, "x": -280, "y": 200, "tm": 101030111, "tn": "in00"},
                {"id": 3, "pn": "in01", "pt": 1, "x": 200, "y": 200, "tm": 101030112, "tn": "in02"},
                {"id": 4, "pn": "hd00", "pt": 4, "x": 0, "y": 200, "tm": 999999999, "tn": ""},
            ],
            "miniMap": {},
        }
        with patch("src.vision.offline_maps.load_map_dict", return_value=(fake_map, "mock")):
            out = topology(101030112)
        kept_ids = [p["id"] for p in out["portals"]]
        self.assertEqual(kept_ids, [2, 3, 4])


class ScrolledGeomFallbackTest(unittest.TestCase):
    def _make_scrolled_locator(self) -> MinimapLocator:
        loc = MinimapLocator.__new__(MinimapLocator)
        loc._canvas_size = (200.0, 300.0)
        loc.minimap_mode = MODE_SCROLLED
        loc.min_score = 0.55
        loc._last_offset = None
        loc._last_scale_used = 1.0
        loc._last_pid = None
        return loc

    def test_geom_offset_edges_and_linear_interpolation(self):
        loc = self._make_scrolled_locator()
        # 可视窗口 100x100，完整画布 200x300 → X 跨度 100，Y 跨度 200
        self.assertEqual(loc._estimate_scrolled_offset_geom(40.0, 40.0, 100, 100, 1.0), (0.0, 0.0))
        self.assertEqual(loc._estimate_scrolled_offset_geom(60.0, 60.0, 100, 100, 1.0), (100.0, 200.0))
        ox, oy = loc._estimate_scrolled_offset_geom(50.0, 50.0, 100, 100, 1.0)
        self.assertAlmostEqual(ox, 50.0, places=4)
        self.assertAlmostEqual(oy, 100.0, places=4)

    def test_locate_uses_geom_fallback_only_when_platform_snaps_and_keeps_last_offset_clean(self):
        loc = self._make_scrolled_locator()
        loc.classify = lambda inner_box: MODE_SCROLLED
        loc._match_offset = lambda frame, bx, by, bw, bh: ((0.0, 0.0), 0.20, "low")
        loc._canvas_to_world = lambda cx, cy, half_px=False: (cx * 16.0, cy * 16.0)
        loc._resolve_platform = lambda wx, wy, prefer_pid=None: (3, 12.0)

        frame = np.zeros((200, 200, 3), dtype=np.uint8)
        tr = SimpleNamespace(is_detected=True, inner_box=(10, 10, 100, 100), subpixel_pos=(60.0, 60.0))
        res = loc.locate(frame, tr)
        self.assertIsNotNone(res)
        self.assertTrue(res.matched)
        self.assertEqual(res.degraded_reason, "scrolled_geom_fallback")
        self.assertEqual(res.platform_id, 3)
        self.assertIsNone(loc._last_offset)

        # 残差超 45px 时拒绝放行
        loc._resolve_platform = lambda wx, wy, prefer_pid=None: (3, 55.0)
        res_bad = loc.locate(frame, tr)
        self.assertIsNotNone(res_bad)
        self.assertFalse(res_bad.matched)


class ReconnectWiringTest(unittest.TestCase):
    def test_disabled_by_default_returns_none(self):
        ctrl = build_reconnect_controller(
            {}, driver=SimpleNamespace(), vision=SimpleNamespace(),
            control=SimpleNamespace(), log=lambda *a: None,
        )
        self.assertIsNone(ctrl)

    def test_enabled_builds_controller_and_wires_callbacks(self):
        released = []
        resumed = []
        status_box = {}
        driver = SimpleNamespace(release_all_keys=lambda: released.append(1))
        snap = SimpleNamespace(locate_ok=True, player_anchor=(500, 400))
        vision = SimpleNamespace(latest_frame=lambda: None, snapshot=lambda: snap)
        control = SimpleNamespace(
            is_alive=lambda: True,
            _stop=SimpleNamespace(is_set=lambda: False),
            _reset_transient=lambda why: resumed.append(why),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"reconnect": {"enabled": True, "profile": "classic", "reference_dir": tmp}}
            rc = build_reconnect_controller(
                cfg, driver=driver, vision=vision, control=control,
                log=lambda *a: None, status_box=status_box,
            )
            self.assertIsNotNone(rc)
            self.assertTrue(rc.is_game_ready())
            rc.emergency_stop()
            self.assertEqual(len(released), 1)
            rc.request_resume()
            self.assertEqual(resumed, ["reconnect_done"])
            rc.status_callback("重连中", True)
            self.assertEqual(status_box, {"status": "重连中", "active": True})
            rc.shutdown()


if __name__ == "__main__":
    unittest.main()
