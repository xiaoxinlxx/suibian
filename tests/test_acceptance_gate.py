"""C-432 单元测试：实机验收门禁、基线对比与 256MB FIFO 截图配额。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from src.core.acceptance_gate import (
    EventSnapshotStore,
    GateConfig,
    evaluate_grind_run,
    summarize_grind_log_text,
)


class TestAcceptanceGate(unittest.TestCase):
    def test_summarize_grind_log(self):
        text = "\n".join([
            "[12:00:01] [pathfsm] 边失败 (1, 2, 'JUMP_LEFT', None)：落点不符",
            "[12:00:02] [pathfsm] 边 (1, 2, 'JUMP_LEFT', None) 连续失败 3 次 → 拉黑",
            "[12:00:03] [climb] 中止 超时未抓绳",
            "[12:00:04] [pathfsm] 走位超时",
            "[12:00:05] 连续 6 次定位失败",
        ])
        s = summarize_grind_log_text(text)
        self.assertEqual(s["edge_fail_total"], 1)
        self.assertEqual(s["blacklisted_edges"], 1)
        self.assertEqual(s["climb_abort_total"], 1)
        self.assertEqual(s["walk_timeouts"], 1)
        self.assertEqual(s["anchor_resets"], 1)

    def test_gate_passed_and_baseline_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_p = root / "grind.log"
            log_p.write_text("[12:00:01] [pathfsm] 边完成 1→2\n", encoding="utf-8")
            tele_p = root / "tele.json"
            tele_p.write_text(
                json.dumps({"elapsed": 600.0, "dead": False, "locate_ok": True, "avg_exp_per_hour": 350000}),
                encoding="utf-8",
            )
            rope_p = root / "rope.jsonl"
            rope_p.write_text(
                "\n".join(json.dumps({"ok": i < 9, "retries": 1}) for i in range(10)),
                encoding="utf-8",
            )
            gates_dir = root / "gates"

            r1 = evaluate_grind_run(
                log_path=log_p,
                telemetry_path=tele_p,
                rope_jsonl_path=rope_p,
                gates_dir=gates_dir,
                update_baseline=True,
            )
            self.assertTrue(r1.passed)
            self.assertEqual(r1.status, "PASSED")
            self.assertTrue(r1.baseline_updated)
            self.assertTrue((gates_dir / "baseline.json").is_file())
            self.assertAlmostEqual(r1.metrics["climb_success_rate"], 0.9)

            # 第二次测试：触发拉黑与爬绳低成功率，必须 REJECTED 且不覆盖基线
            log_p.write_text(
                "[12:10:01] [pathfsm] 边 (3, 4, 'JUMP_RIGHT', None) 连续失败 3 次 → 拉黑\n",
                encoding="utf-8",
            )
            rope_p.write_text(
                "\n".join(json.dumps({"ok": i < 5, "reason": "missed"}) for i in range(10)),
                encoding="utf-8",
            )
            r2 = evaluate_grind_run(
                log_path=log_p,
                telemetry_path=tele_p,
                rope_jsonl_path=rope_p,
                gates_dir=gates_dir,
                update_baseline=True,
            )
            self.assertFalse(r2.passed)
            self.assertEqual(r2.status, "REJECTED")
            self.assertFalse(r2.baseline_updated)
            self.assertTrue(r2.report_path.endswith(".rejected.json"))
            self.assertGreaterEqual(len(r2.failed_reasons), 2)
            self.assertAlmostEqual(r2.baseline_diff["climb_success_rate"]["delta"], -0.4)

    def test_snapshot_store_fifo_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = EventSnapshotStore(Path(tmp), max_bytes=2500)
            p1 = store.save_bytes("first", b"a" * 1000)
            os.utime(p1, (1000, 1000))
            p2 = store.save_bytes("second", b"b" * 1000)
            os.utime(p2, (2000, 2000))
            p3 = store.save_bytes("third", b"c" * 1000)
            self.assertFalse(p1.exists())
            self.assertTrue(p2.exists())
            self.assertTrue(p3.exists())
            self.assertLessEqual(store.total_bytes(), 2500)


if __name__ == "__main__":
    unittest.main()
