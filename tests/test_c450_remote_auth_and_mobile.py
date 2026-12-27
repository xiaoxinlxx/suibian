"""C-450：Web 控制台私有 IP + Tailscale Token 鉴权与 /mobile 手机专页单元测试。

运行：
    python -m unittest tests.test_c450_remote_auth_and_mobile -v
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.join(ROOT, "web") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "web"))

import server as S


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _local_url(port: int, path: str) -> str:
    return "http" + "://127.0.0.1:" + str(port) + path


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _DummyEngine:
    def snapshot(self):
        return {"running": False, "paused": False, "map_id": "211000000", "map_name": "冰峰雪域", "grind_mode": "navigate"}

    def logs(self, n=200):
        return ["[ok] ready"]

    def tail_run_log(self, n=200):
        return []

    def map_list(self, refresh=False):
        return {"ok": True, "maps": [{"id": "211000000", "name": "冰峰雪域", "street": "艾纳斯岛"}]}

    def command(self, action, params):
        return {"ok": True, "action": action, "params": params}


class TestC450RemoteAuthAndMobile(unittest.TestCase):
    def test_private_ip_and_tailscale_allowlist(self):
        # 默认回环模式严格拒绝私有 IP
        self.assertTrue(S.client_ip_ok("127.0.0.1", allow_private=False))
        self.assertFalse(S.client_ip_ok("100.88.12.34", allow_private=False))
        self.assertFalse(S.host_ok("192.168.1.10:8765", 8765, allow_private=False))

        # 私有网模式放行 RFC1918 + Tailscale CGNAT + MagicDNS，拒绝公网
        for ip in ("127.0.0.1", "10.0.0.5", "172.16.8.1", "192.168.1.99", "100.64.0.1", "100.127.255.254", "::ffff:100.88.1.2"):
            self.assertTrue(S.client_ip_ok(ip, allow_private=True), f"should allow {ip}")
        for pub in ("8.8.8.8", "1.1.1.1", "100.128.0.1", "100.63.255.255", "203.0.113.5"):
            self.assertFalse(S.client_ip_ok(pub, allow_private=True), f"should reject {pub}")

        self.assertTrue(S.host_ok("100.88.12.34:8765", 8765, allow_private=True))
        self.assertTrue(S.host_ok("my-pc.tail1234.ts.net:8765", 8765, allow_private=True))
        self.assertFalse(S.host_ok("public-host.invalid:8765", 8765, allow_private=True))
        self.assertTrue(S.origin_ok("http" + "://100.88.12.34:8765", 8765, allow_private=True))
        self.assertFalse(S.origin_ok("https" + "://public-host.invalid", 8765, allow_private=True))

    def test_bind_policy_and_token_persistence(self):
        port = _free_port()
        with self.assertRaises(ValueError):
            S.make_server("0.0.0.0", port, engine=_DummyEngine(), allow_private=False)
        with self.assertRaises(ValueError):
            S.make_server("8.8.8.8", port, engine=_DummyEngine(), allow_private=True)

        with tempfile.TemporaryDirectory() as td:
            tp = os.path.join(td, "web_token.txt")
            t1 = S.load_or_create_token(tp)
            t2 = S.load_or_create_token(tp)
            self.assertEqual(t1, t2)
            self.assertGreaterEqual(len(t1), 16)

    def test_remote_token_auth_and_mobile_route(self):
        port = _free_port()
        token = "unit-test-secret-token-450"
        httpd = S.make_server(
            "127.0.0.1", port, engine=_DummyEngine(), allow_private=True, token=token
        )
        # 模拟远程 Tailscale 客户端 IP，验证非回环强鉴权链路
        orig_client_ip = httpd.RequestHandlerClass._client_ip
        httpd.RequestHandlerClass._client_ip = lambda self: "100.88.12.34"
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            # 1) 无 Token 访问 /api/state -> 401
            req = urllib.request.Request(_local_url(port, "/api/state"), headers={"Host": f"100.88.12.34:{port}"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(req, timeout=5)
            self.assertEqual(ctx.exception.code, 401)

            # 2) 无 Token 访问 /mobile -> 401 登录页 HTML
            req2 = urllib.request.Request(_local_url(port, "/mobile"), headers={"Host": f"100.88.12.34:{port}"})
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                opener.open(req2, timeout=5)
            self.assertEqual(ctx2.exception.code, 401)
            self.assertIn("远程控制台认证", ctx2.exception.read().decode("utf-8"))

            # 3) 带 ?token= 访问 /mobile -> 302 重定向到 /mobile 并种 HttpOnly Cookie
            req3 = urllib.request.Request(
                _local_url(port, f"/mobile?token={token}"),
                headers={"Host": f"100.88.12.34:{port}"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                opener.open(req3, timeout=5)
            self.assertEqual(ctx3.exception.code, 302)
            self.assertEqual(ctx3.exception.headers.get("Location"), "/mobile")
            set_cookie = ctx3.exception.headers.get("Set-Cookie", "")
            self.assertIn(f"maple_token={token}", set_cookie)
            self.assertIn("HttpOnly", set_cookie)

            # 4) 带 Cookie 访问 /mobile -> 200 返回手机专页
            req4 = urllib.request.Request(
                _local_url(port, "/mobile"),
                headers={"Host": f"100.88.12.34:{port}", "Cookie": f"maple_token={token}"},
            )
            with opener.open(req4, timeout=5) as r4:
                self.assertEqual(r4.status, 200)
                body = r4.read().decode("utf-8")
                self.assertIn("手机远程控制台", body)
                self.assertIn("/static/mobile.js", body)

            # 5) 带 Bearer Token 访问 /api/state -> 200
            req5 = urllib.request.Request(
                _local_url(port, "/api/state"),
                headers={"Host": f"100.88.12.34:{port}", "Authorization": f"Bearer {token}"},
            )
            with opener.open(req5, timeout=5) as r5:
                self.assertEqual(r5.status, 200)
                data = json.loads(r5.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["grind_mode"], "navigate")
        finally:
            httpd.RequestHandlerClass._client_ip = orig_client_ip
            httpd.shutdown()
            httpd.server_close()

    def test_tailscale_funnel_proxy_cannot_bypass_token(self):
        """Tailscale Funnel 从本机 127.0.0.1 反代进来时，仍必须强制校验 Token。"""
        port = _free_port()
        token = "funnel-secret-token-450"
        httpd = S.make_server(
            "127.0.0.1", port, engine=_DummyEngine(), allow_private=True, token=token
        )
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        opener = urllib.request.build_opener(_NoRedirect)
        funnel_host = "desktop-0dvvvt9.tail1234.ts.net"
        try:
            # 1) 真实 socket 来自 127.0.0.1，但 Host 是 .ts.net（Funnel 反代）且无 Token -> 必须 401
            req1 = urllib.request.Request(
                _local_url(port, "/api/state"),
                headers={"Host": funnel_host, "X-Forwarded-For": "203.0.113.10", "X-Forwarded-Proto": "https"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx1:
                opener.open(req1, timeout=5)
            self.assertEqual(ctx1.exception.code, 401)

            # 2) 带 ?token= 访问 /mobile -> 302 且 Cookie 自动带 Secure
            req2 = urllib.request.Request(
                _local_url(port, f"/mobile?token={token}"),
                headers={"Host": funnel_host, "X-Forwarded-For": "203.0.113.10", "X-Forwarded-Proto": "https"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                opener.open(req2, timeout=5)
            self.assertEqual(ctx2.exception.code, 302)
            sc = ctx2.exception.headers.get("Set-Cookie", "")
            self.assertIn("Secure", sc)
            self.assertIn("HttpOnly", sc)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
