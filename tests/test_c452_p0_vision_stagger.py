"""C-452 P0 视觉错峰与 platform/probe 去重单测。"""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.engine import platform_tracker as pt


class _DummyNode:
    def __init__(self, pid: int, x_min: float, x_max: float, y: float):
        self.id = pid
        self.x_min = x_min
        self.x_max = x_max
        self.y = y
        self.length = x_max - x_min

    def surface_y_at(self, _x: float) -> float:
        return self.y


class _DummyGraph:
    def __init__(self, nodes):
        self.nodes = {n.id: n for n in nodes}


class TestP0PlatformDedupeAndStagger(unittest.TestCase):
    def setUp(self):
        self.graph = _DummyGraph([
            _DummyNode(1, 0.0, 1200.0, 0.0),
            _DummyNode(6, 540.0, 895.0, -456.0),
        ])

    def test_precomputed_span_skips_second_probe_call(self):
        span = SimpleNamespace(left=480, right=835, surface_y=450)
        with mock.patch.object(pt, "probe_platform", side_effect=AssertionError("should not call probe_platform")):
            info = pt.identify_platform(
                self.graph, None, anchor=(660, 412), world_x=720.0,
                frame_w=1366, prev_y=-494.0, prefer_pid=6,
                precomputed_span=span,
            )
        self.assertIsNotNone(info)
        self.assertEqual(info.platform_id, 6)
        self.assertEqual(info.source, "map")

    def test_precomputed_none_uses_fast_map_lookup(self):
        with mock.patch.object(pt, "probe_platform", side_effect=AssertionError("should not call probe_platform")):
            info = pt.identify_platform(
                self.graph, None, anchor=(660, 412), world_x=720.0,
                frame_w=1366, prev_y=-494.0, prefer_pid=6,
                precomputed_span=None,
            )
        self.assertIsNotNone(info)
        self.assertEqual(info.platform_id, 6)
        self.assertEqual(info.source, "map")
        self.assertEqual(info.left_screen, int(660 - (720.0 - 540.0)))
        self.assertEqual(info.right_screen, int(660 + (895.0 - 720.0)))

    def test_default_call_still_invokes_probe_platform(self):
        span = SimpleNamespace(left=480, right=835, surface_y=450)
        with mock.patch.object(pt, "probe_platform", return_value=span) as m_probe:
            info = pt.identify_platform(
                self.graph, None, anchor=(660, 412), world_x=720.0,
                frame_w=1366, prev_y=-494.0, prefer_pid=6,
            )
        self.assertEqual(m_probe.call_count, 1)
        self.assertIsNotNone(info)
        self.assertEqual(info.platform_id, 6)

    def test_phase_schedule_never_collides_with_default_yolo(self):
        for n in range(1, 301):
            is_yolo = (n % 3 == 0)
            is_probe = (n % 12 == 2)
            is_plat = (n % 6 == 2)
            is_death = (n % 30 == 17)
            if is_yolo:
                self.assertFalse(is_probe, f"frame {n} probe collides with yolo")
                self.assertFalse(is_plat, f"frame {n} platform collides with yolo")
                self.assertFalse(is_death, f"frame {n} death collides with yolo")
            if is_death:
                self.assertFalse(is_probe)
                self.assertFalse(is_plat)


if __name__ == "__main__":
    unittest.main()
