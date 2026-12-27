"""C-433 单元测试：纯相对鼠标闭环伺服与防误点组队守护。"""
from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from src.social.mouse_servo import RelativeMouseConfig, RelativeMouseFSM
from src.social.party_guard import (
    OcrBox,
    PartyGuard,
    PartyGuardConfig,
    detect_party_dialog,
)


class _FakeSink:
    def __init__(self, start_x: float = 100.0, start_y: float = 100.0):
        self.x = start_x
        self.y = start_y
        self.moves = []
        self.buttons = []

    def mouse_move(self, dx: int, dy: int) -> None:
        self.moves.append((dx, dy))
        self.x += dx
        self.y += dy

    def mouse_button(self, button: str, down: bool) -> None:
        self.buttons.append((button, down))


class TestRelativeMouseAndPartyGuard(unittest.TestCase):
    def test_relative_mouse_converges_and_clicks(self):
        now = [100.0]
        sink = _FakeSink(100.0, 100.0)
        fsm = RelativeMouseFSM(
            RelativeMouseConfig(jitter_px=0, converge_radius_px=6.0),
            rng=random.Random(7),
            clock=lambda: now[0],
        )
        fsm.start(260.0, 210.0)
        for _ in range(30):
            state = fsm.tick(sink, (sink.x, sink.y))
            now[0] += 0.025
            if state in (RelativeMouseFSM.DONE, RelativeMouseFSM.ABORTED):
                break
        self.assertEqual(fsm.state, RelativeMouseFSM.DONE)
        self.assertLessEqual(abs(sink.x - 260.0), 6.0)
        self.assertLessEqual(abs(sink.y - 210.0), 6.0)
        self.assertEqual(sink.buttons, [("left", True), ("left", False)])
        self.assertTrue(all(abs(dx) <= 45 and abs(dy) <= 45 for dx, dy in sink.moves))

    def test_relative_mouse_emergency_abort_releases_button(self):
        now = [10.0]
        sink = _FakeSink(200.0, 200.0)
        fsm = RelativeMouseFSM(RelativeMouseConfig(jitter_px=0), clock=lambda: now[0])
        fsm.start(202.0, 202.0)
        self.assertEqual(fsm.tick(sink, (200.0, 200.0)), RelativeMouseFSM.CLICK_DOWN)
        self.assertEqual(fsm.tick(sink, (200.0, 200.0), emergency_abort=True), RelativeMouseFSM.ABORTED)
        self.assertEqual(fsm.abort_reason, "emergency_abort")
        self.assertEqual(sink.buttons[-1], ("left", False))

    def test_party_guard_negative_keywords_and_chat_phishing_filter(self):
        cfg = PartyGuardConfig(enabled=True, mode="accept")
        guild_boxes = [
            OcrBox("玩家A邀请你加入公会组队", 300, 200, 520, 230),
            OcrBox("确定", 340, 260, 400, 285),
            OcrBox("取消", 430, 260, 490, 285),
        ]
        self.assertIsNone(detect_party_dialog(guild_boxes, 768, cfg, now=1.0))

        phishing_boxes = [
            OcrBox("骗子: 组队邀请 确定", 40, 690, 280, 715),
            OcrBox("确定", 220, 690, 270, 715),
        ]
        self.assertIsNone(detect_party_dialog(phishing_boxes, 768, cfg, now=1.0))

        valid_boxes = [
            OcrBox("玩家B邀请你加入组队", 300, 260, 520, 290),
            OcrBox("确定", 340, 320, 400, 345),
            OcrBox("取消", 430, 320, 490, 345),
        ]
        act = detect_party_dialog(valid_boxes, 768, cfg, now=10.0)
        self.assertIsNotNone(act)
        self.assertEqual(act.mode, "accept")
        self.assertAlmostEqual(act.target_x, 370.0)
        self.assertAlmostEqual(act.expires, 13.5)

    def test_party_guard_notify_only_and_ttl_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [50.0]
            notified = []
            cfg = PartyGuardConfig(
                enabled=True,
                mode="accept",
                log_path=str(Path(tmp) / "party.log"),
            )
            valid_boxes = [
                OcrBox("小明邀请你加入组队", 300, 260, 520, 290),
                OcrBox("确定", 340, 320, 400, 345),
                OcrBox("取消", 430, 320, 490, 345),
            ]
            guard = PartyGuard(
                config=cfg,
                ocr_fn=lambda _f: valid_boxes,
                notify_fn=lambda msg, _f: notified.append(msg),
                clock=lambda: now[0],
            )
            act = guard.inspect_frame(object())
            self.assertIsNotNone(act)
            now[0] += 4.0
            self.assertIsNone(guard.poll_action())


if __name__ == "__main__":
    unittest.main()
