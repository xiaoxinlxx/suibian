"""C-408 回归测试：验证 tools/bot_debug_mcp.py MCP 协议握手、工具清单、日志归因、拓扑查询与物理仿真。"""
import json
import os
import tempfile
import unittest

from tools import bot_debug_mcp as mcp


class BotDebugMcpTest(unittest.TestCase):
    def test_initialize_and_tools_list(self):
        init_resp = mcp.handle_rpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "maple-bot-debug-mcp")

        list_resp = mcp.handle_rpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertTrue({
            "get_live_state",
            "get_recent_logs",
            "inspect_map_topology",
            "simulate_jump_arc",
            "run_real_grind_test",
            "run_real_rope_bench",
            "analyze_rope_bench_jsonl",
            "stop_active_run",
        }.issubset(names))

    def test_summarize_grind_log_text_extracts_stuck_signals(self):
        sample = "\n".join([
            "[21:16:18] [pathfsm] 规划 #10→#19：5 步 JUMP_UP | JUMP_LEFT",
            "[21:16:20] [pathfsm] 边失败 (10, 11, 'JUMP_UP', None)：落点不符（期望 #11，实际 #10）",
            "[21:16:21] [pathfsm] 边 (10, 11, 'JUMP_UP', None) 连续失败 4 次 → 拉黑，改走其它路线",
            "[21:16:22] [pathfsm] WALK 撞墙/顶边（按住 right 0.72s 位移 1.2px < 5px）",
            "[21:16:23] [climb] 中止 掉层",
            "[21:16:24] [anchor] yolo 连续 6 次未检出人物框 → 清空旧锚点",
        ])
        s = mcp.summarize_grind_log_text(sample)
        self.assertEqual(s["walk_wall_hits"], 1)
        self.assertEqual(s["anchor_resets"], 1)
        self.assertEqual(s["climb_aborts"].get("掉层"), 1)
        self.assertEqual(s["blacklisted_edges"].get("(10, 11, 'JUMP_UP', None)"), 4)
        self.assertEqual(len(s["edge_failures_top"]), 1)

    def test_simulate_jump_arc_tool_call(self):
        resp = mcp.handle_rpc_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "simulate_jump_arc",
                "arguments": {
                    "x0": 194,
                    "y0": -474,
                    "target_y": -529,
                    "target_x_min": 146,
                    "target_x_max": 218,
                    "direction": "up",
                    "jump_power_pct": 112,
                    "speed_pct": 105,
                },
            },
        })
        self.assertFalse(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["reachable"])

    def test_analyze_rope_jsonl_file(self):
        rows = [
            {"ok": True, "retries": 1},
            {"ok": True, "retries": 2},
            {"ok": False, "failure_class": "knockback_interrupted", "knockback_interrupted": True},
            {"ok": False, "failure_class": "miss_left"},
        ]
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "sample.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
            res = mcp.analyze_rope_jsonl_file(p)
            self.assertTrue(res["ok"])
            self.assertEqual(res["rounds"], 4)
            self.assertAlmostEqual(res["success_rate"], 0.5, places=3)
            self.assertAlmostEqual(res["one_shot_rate"], 0.25, places=3)
            self.assertEqual(res["knockback_interrupted"], 1)
            self.assertEqual(res["failure_buckets"].get("miss_left"), 1)


if __name__ == "__main__":
    unittest.main()
