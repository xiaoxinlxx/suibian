"""C-434 单元测试：双机 LLM 聊天守护、风控分流与非阻塞打字状态机。"""
from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path

from src.social.chat_guard import (
    ChatGuard,
    ChatGuardConfig,
    ChatTypeFSM,
    parse_chat_line,
    same_name,
    sanitize_ascii_reply,
)


class _FakeKeySink:
    def __init__(self):
        self.events = []

    def release_all_keys(self):
        self.events.append(("RA", None))

    def press_key(self, key: str, duration_ms=None):
        self.events.append(("KP", key))


class TestChatGuard(unittest.TestCase):
    def test_parse_and_sanitize(self):
        self.assertEqual(parse_chat_line("玩家A : 在吗组队不"), ("玩家A", "在吗组队不"))
        self.assertIsNone(parse_chat_line("系统 : 维护公告"))
        self.assertTrue(same_name("MapleHero", "MapleHer0"))
        self.assertEqual(sanitize_ascii_reply('回复: "/kick zai 啊"\nhttps://x.com'), "kick zai")
        self.assertEqual(sanitize_ascii_reply("shua guai!"), "shua guai!")

    def test_risk_triage_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = [100.0]
            alerts = []
            cfg = ChatGuardConfig(
                enabled=True,
                own_character_name="MyHero",
                log_path=str(Path(tmp) / "chat.log"),
            )
            guard = ChatGuard(
                config=cfg,
                llm_fn=lambda sp, msg: "zai",
                notify_fn=lambda msg, _f: alerts.append(msg),
                clock=lambda: now[0],
            )
            self.assertIsNone(guard.process_line("MyHero : zai"))

            self.assertIsNone(guard.process_line("路人甲 : 你是不是开脚本挂机啊"))
            self.assertTrue(guard.pause_requested)
            self.assertEqual(len(alerts), 1)

            guard.pause_requested = False
            p = guard.process_line("路人乙 : 在吗")
            self.assertIsNotNone(p)
            self.assertEqual(p.reply_ascii, "zai")
            now[0] += 5.0
            self.assertIsNone(guard.process_line("路人乙 : 组吗"))

            now[0] += 5.0
            self.assertIsNone(guard.process_line("路人乙 : 回个话呀"))
            self.assertTrue(guard.pause_requested)
            self.assertEqual(len(alerts), 2)

    def test_chat_type_fsm_nonblocking_and_emergency_abort(self):
        now = [0.0]
        sink = _FakeKeySink()
        fsm = ChatTypeFSM(
            min_gap_sec=0.05,
            max_gap_sec=0.05,
            open_delay_sec=0.10,
            rng=random.Random(1),
            clock=lambda: now[0],
        )
        self.assertTrue(fsm.start("ok 1"))
        for _ in range(30):
            st = fsm.tick(sink)
            now[0] += 0.025
            if st == ChatTypeFSM.DONE:
                break
        self.assertEqual(fsm.state, ChatTypeFSM.DONE)
        keys = [k for kind, k in sink.events if kind == "KP"]
        self.assertEqual(keys, ["enter", "o", "k", "space", "1", "enter"])

        sink2 = _FakeKeySink()
        fsm.start("shua guai")
        fsm.tick(sink2)
        self.assertEqual(fsm.tick(sink2, emergency_abort=True), ChatTypeFSM.ABORTED)
        self.assertEqual(sink2.events[-1], ("KP", "esc"))


if __name__ == "__main__":
    unittest.main()
