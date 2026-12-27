"""C-442 / C-443 单元测试：
1. MotionCursorLocator 纯视觉帧差光标定位 + RelativeMouseFSM 闭环点击；
2. PartyGuard 扩展按钮文本匹配（接受(Y)/确定(Enter)/OK）与 mouse_or_enter 回车降级；
3. tools/run_navigate.py 地图名解析、UnifiedMapCatalog 本地 JSON 加载与跨图 BFS 最短路径。
"""
from __future__ import annotations

import os
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from src.social.mouse_servo import MotionCursorLocator, RelativeMouseConfig, RelativeMouseFSM
from src.social.party_guard import OcrBox, PartyGuard, PartyGuardConfig, detect_party_dialog
from tools.run_navigate import UnifiedMapCatalog, build_cross_map_route, resolve_map_id_arg


def _draw_cursor_frame(w: int, h: int, cx: int, cy: int) -> np.ndarray:
    img = np.full((h, w, 3), 30, dtype=np.uint8)
    # 绘制 12x16 白色箭头光标块
    x0, y0 = max(0, cx - 6), max(0, cy - 8)
    x1, y1 = min(w, cx + 6), min(h, cy + 8)
    img[y0:y1, x0:x1] = 245
    return img


class _FakeSink:
    def __init__(self, x: int = 120, y: int = 120):
        self.x = x
        self.y = y
        self.moves = []
        self.buttons = []
        self.keys = []

    def mouse_move(self, dx: int, dy: int) -> None:
        self.moves.append((dx, dy))
        self.x += dx
        self.y += dy

    def mouse_button(self, button: str, down: bool) -> None:
        self.buttons.append((button, down))

    def press_key(self, key: str, duration_ms=None) -> None:
        self.keys.append(key)


class TestC442SocialAndNavigate(unittest.TestCase):
    def test_motion_cursor_locator_locks_and_converges_with_fsm(self) -> None:
        now = [10.0]
        sink = _FakeSink(120, 140)
        loc = MotionCursorLocator()
        fsm = RelativeMouseFSM(
            RelativeMouseConfig(jitter_px=0, converge_radius_px=8.0, max_step_px=45),
            rng=random.Random(3),
            clock=lambda: now[0],
        )
        loc.reset(_draw_cursor_frame(640, 480, sink.x, sink.y))
        fsm.start(300.0, 220.0)
        for _ in range(35):
            frame = _draw_cursor_frame(640, 480, sink.x, sink.y)
            pos = loc(frame, fsm.last_move)
            st = fsm.tick(sink, pos)
            now[0] += 0.025
            if st in (RelativeMouseFSM.DONE, RelativeMouseFSM.ABORTED):
                break
        self.assertEqual(fsm.state, RelativeMouseFSM.DONE)
        self.assertLessEqual(abs(sink.x - 300), 8)
        self.assertLessEqual(abs(sink.y - 220), 8)
        self.assertEqual(sink.buttons, [("left", True), ("left", False)])

    def test_party_guard_accepts_hotkey_labeled_buttons(self) -> None:
        cfg = PartyGuardConfig(enabled=True, mode="accept")
        boxes = [
            OcrBox("队友甲邀请你加入组队", 420, 240, 680, 270),
            OcrBox("接受(Y)", 460, 310, 520, 336),
            OcrBox("拒绝(N)", 560, 310, 620, 336),
        ]
        act = detect_party_dialog(boxes, 768, cfg, now=20.0)
        self.assertIsNotNone(act)
        self.assertEqual(act.mode, "accept")
        self.assertAlmostEqual(act.target_x, 490.0)

    def test_resolve_map_id_arg_numeric_and_chinese_name(self) -> None:
        self.assertEqual(resolve_map_id_arg("101000000"), 101000000)
        self.assertEqual(resolve_map_id_arg("魔法密林"), 101000000)

    def test_build_cross_map_route_on_local_assets(self) -> None:
        cat = UnifiedMapCatalog()
        # 射手村(100000000) -> 魔法密林(101000000) 应在本地 assets/maps 中找到最短跨图路径
        route, adj = build_cross_map_route(cat, 100000000, 101000000)
        self.assertGreaterEqual(len(route), 2)
        self.assertEqual(route[0], 100000000)
        self.assertEqual(route[-1], 101000000)
        self.assertIn(100000000, adj)

    def test_scan_player_dirs_discovers_yolo_only_admin_dir(self) -> None:
        import os
        import tempfile
        from src.core.player_profiles import scan_player_dirs

        with tempfile.TemporaryDirectory() as tmp:
            admin_dir = os.path.join(tmp, "admin")
            os.makedirs(admin_dir, exist_ok=True)
            with open(os.path.join(admin_dir, "best.onnx"), "wb") as f:
                f.write(b"fake-onnx")
            # 只有 hat 图、无 nametag 且无 best.onnx 的目录仍应跳过
            junk_dir = os.path.join(tmp, "junk")
            os.makedirs(junk_dir, exist_ok=True)
            with open(os.path.join(junk_dir, "hat_left.png"), "wb") as f:
                f.write(b"x")

            found = scan_player_dirs(tmp)
            self.assertIn("admin", found)
            self.assertNotIn("junk", found)
            self.assertTrue(found["admin"]["model"].endswith("best.onnx"))

    def test_dual_detector_never_runs_both_models_in_single_tick(self) -> None:
        from src.vision.yolo_detector import DualDetector

        class _StubDet:
            def __init__(self, name: str):
                self.names = {0: name}
                self.player_ids = frozenset({0}) if name == "player" else frozenset()
                self.player_conf = 0.6
                self.provider = "stub"
                self.last_infer_ms = 5.0
                self.calls = 0

            def detect_split(self, frame, run_ts=None):
                self.calls += 1
                return ([], [])

        m_det = _StubDet("mob")
        p_det = _StubDet("player")
        dual = DualDetector(m_det, p_det, player_every=2, on_demand=True)
        # 模拟两个模型都超期
        dual._monsters_run_ts = 1.0
        dual._players_run_ts = 1.0
        frame = np.zeros((32, 32, 3), dtype=np.uint8)
        dual.detect_split(frame)
        self.assertEqual(m_det.calls + p_det.calls, 1)
        self.assertEqual(m_det.calls, 1)

    def test_chat_guard_roi_diff_gate_skips_static_frames(self) -> None:
        from src.social.chat_guard import ChatGuard, ChatGuardConfig

        cg = ChatGuard(config=ChatGuardConfig(enabled=True, roi_diff_threshold=1.5, roi_heartbeat_sec=6.0))
        roi_a = np.zeros((40, 120, 3), dtype=np.uint8)
        roi_b = np.zeros((40, 120, 3), dtype=np.uint8)
        roi_b[10:20, 10:60] = 255

        self.assertTrue(cg._roi_changed(roi_a, 10.0))
        self.assertFalse(cg._roi_changed(roi_a, 11.0))
        self.assertTrue(cg._roi_changed(roi_b, 11.5))
        self.assertFalse(cg._roi_changed(roi_b, 12.0))
        # 心跳超时后应重新触发一次
        self.assertTrue(cg._roi_changed(roi_b, 18.5))

    def test_party_guard_bottom_roi_and_diff_gate(self) -> None:
        from src.social.party_guard import PartyGuard, PartyGuardConfig

        cfg = PartyGuardConfig(enabled=True)
        # 默认只扫底部带（y >= 68%），避开中间打怪区
        self.assertGreaterEqual(cfg.dialog_roi_ratios[1], 0.65)
        pg = PartyGuard(config=cfg)
        roi_a = np.zeros((80, 300, 3), dtype=np.uint8)
        roi_b = np.zeros((80, 300, 3), dtype=np.uint8)
        roi_b[20:50, 40:200] = 240

        self.assertTrue(pg._roi_changed(roi_a, 10.0))
        self.assertFalse(pg._roi_changed(roi_a, 12.0))
        self.assertTrue(pg._roi_changed(roi_b, 13.0))
        self.assertFalse(pg._roi_changed(roi_b, 15.0))
        self.assertTrue(pg._roi_changed(roi_b, 22.0))


if __name__ == "__main__":
    unittest.main()
