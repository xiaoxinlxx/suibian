"""tests/test_beidou_mem_agent.py - 北斗单文件只读内存代理离线单元测试"""
from __future__ import annotations

import ast
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools import beidou_mem_agent as agent_mod


class _MockAgent:
    def __init__(self, attached: bool = True):
        self.attached = attached

    def health(self):
        return {
            "ok": True,
            "attached": self.attached,
            "pid": 1234 if self.attached else None,
            "base": "0x400000" if self.attached else None,
            "process": "BeiDou.exe",
            "error": "" if self.attached else "未找到进程",
            "lan_ips": ["192.168.0.105"],
            "ts": 1.0,
        }

    def read_state(self, include_mobs: bool = False, mob_limit: int = 64):
        out = {
            "mem_x": 100,
            "mem_y": 215,
            "mem_move_action": 4,
            "mem_facing": "right",
            "mem_climbing": False,
            "mem_map_id": 104000000,
            "mem_level": 137,
            "mem_job": 0,
            "mem_hp": 1000,
            "mem_mp": 500,
            "mem_max_hp": 1000,
            "mem_max_mp": 500,
            "mem_exp": 12345,
            "mem_name": "Admin",
            "mem_ok": True,
            "mem_error": "",
            "ts": 2.0,
            "mem_read_ms": 0.2,
            "mem_pid": 1234,
            "mem_base": 0x400000,
        }
        if include_mobs:
            out["mobs"] = self.read_mobs(limit=mob_limit)
        return out

    def read_mobs(self, limit: int = 64):
        mobs = [
            {"uid": 11, "template_id": 100100, "x": 150, "y": 215, "hp_pct": 100, "level": 1, "max_hp": 15},
            {"uid": 12, "template_id": 100100, "x": 200, "y": 215, "hp_pct": 80, "level": 1, "max_hp": 15},
        ]
        return mobs[:limit]


class BeiDouMemAgentTest(unittest.TestCase):
    def test_stdlib_only_imports(self):
        path = os.path.join(ROOT, "tools", "beidou_mem_agent.py")
        with open(path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=path)
        stdlib = set(sys.stdlib_module_names)
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    roots.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, f"禁止相对导入: {node.module}")
                if node.module:
                    roots.add(node.module.split(".", 1)[0])
        non_stdlib = sorted(r for r in roots if r not in stdlib)
        self.assertEqual(non_stdlib, [], f"检测到非标准库导入: {non_stdlib}")

    def test_ztl_decoders_roundtrip_and_checksum(self):
        for val in (0, 1, 137, 104000000, -123456, 0x7FFFFFFF):
            raw = agent_mod.encode_ztl_i32_rotl5(val)
            self.assertEqual(agent_mod.decode_ztl_i32_rotl5(raw), val)
            bad = bytearray(raw)
            bad[-1] ^= 0x01
            self.assertIsNone(agent_mod.decode_ztl_i32_rotl5(bytes(bad)))

        for val in (0, 1, 500, 32767, -100, -32768):
            raw = agent_mod.encode_ztl_i16_xor(val, key=0xBEEF)
            self.assertEqual(agent_mod.decode_ztl_i16_xor(raw), val)
            bad = bytearray(raw)
            bad[0] ^= 0xFF
            self.assertIsNone(agent_mod.decode_ztl_i16_xor(bytes(bad)))

        for val in (0, 1, 137, 255):
            raw = agent_mod.encode_ztl_u8_xor(val, key=0xA5)
            self.assertEqual(agent_mod.decode_ztl_u8_xor(raw), val)
            bad = bytearray(raw)
            bad[-1] ^= 0x10
            self.assertIsNone(agent_mod.decode_ztl_u8_xor(bytes(bad)))

    def test_http_endpoints(self):
        srv = agent_mod.make_server("127.0.0.1", 0, _MockAgent(attached=True))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def get_json(path: str):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            st, data = get_json("/health")
            self.assertEqual(st, 200)
            self.assertTrue(data["ok"])
            self.assertTrue(data["attached"])
            self.assertEqual(data["pid"], 1234)
            self.assertEqual(data["base"], "0x400000")

            st, data = get_json("/state")
            self.assertEqual(st, 200)
            self.assertEqual(data["mem_map_id"], 104000000)
            self.assertEqual(data["mem_level"], 137)
            self.assertEqual(data["mem_name"], "Admin")
            self.assertNotIn("mobs", data)

            st, data = get_json("/state?mobs=1&mob_limit=1")
            self.assertEqual(st, 200)
            self.assertEqual(len(data["mobs"]), 1)
            self.assertEqual(data["mobs"][0]["uid"], 11)

            st, data = get_json("/mobs?limit=2")
            self.assertEqual(st, 200)
            self.assertTrue(data["ok"])
            self.assertEqual(data["count"], 2)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/unknown", timeout=3)
            self.assertEqual(ctx.exception.code, 404)
            err_body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertFalse(err_body["ok"])
            self.assertEqual(err_body["error"], "not_found")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
