"""web/server.py - 本地 / 私有网 Web 控制台服务端（C-255 / C-450）

安全边界（SKILL.md Step 1 / Phase 7）
-------------------------------------
1. **默认只绑回环**：默认 `127.0.0.1`，未显式开启 `--allow-private` 时非回环地址直接拒绝启动；
2. **远程私有网模式（`--allow-private`）**：
   - 仅放行回环 + RFC1918 私有段（10/8, 172.16/12, 192.168/16）+ Tailscale CGNAT（100.64/10）
     + IPv6 ULA/链路本地，公网 IP 一律 403 拒绝；
   - 本机回环免鉴权，非回环来源强制校验 Token（Cookie / Bearer / X-Auth-Token / ?token=）；
   - Token 默认持久化在 `.secrets/web_token.txt`（自动生成 32 字节安全随机串，不入 Git）；
3. **请求头校验**：`Host` / `Origin` / `Sec-Fetch-Site` 严格校验（私有网模式允许私有 IP 与 `.ts.net`）；
4. **动作白名单 & 数值校验**：`/api/command` 只接受固定动作名，所有数值必须 `math.isfinite()`；
5. 生产模块**零**本地合成输入、零屏幕抓取库、零进程内存读取、零共享内存创建/删除。

启动：
    本机：python web/server.py --port 8765
    远程：python web/server.py --host 0.0.0.0 --port 8765 --allow-private
"""
from __future__ import annotations

import argparse
import hmac
import html
import ipaddress
import json
import math
import os
import secrets
import socket
import sys
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import runtime_engine as RE      # noqa: E402

STATIC_DIR = os.path.join(HERE, "static")
DEFAULT_TOKEN_PATH = os.path.join(ROOT, ".secrets", "web_token.txt")
AUTH_COOKIE_NAME = "maple_token"

# ---- 动作白名单（严格） ----
ALLOWED_ACTIONS = {
    "start", "stop",
    "update_params", "select_patrol", "set_skill", "key_test",
    "set_override", "set_map",
    "pause", "resume", "toggle_pause",       # C-258
    "list_windows",                          # C-266：只读枚举窗口
}
# 允许逐字段传数值的动作（其余动作里的数值也要过 isfinite）
NUMERIC_KEYS = {
    "seconds", "home_pid", "attack_interval_sec", "level_band_px",
    "speed_pct", "teleport_distance", "feet_offset", "reach", "height", "cooldown",
}
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
BIND_WILDCARD_HOSTS = {"0.0.0.0", "::"}

# 私有网 + Tailscale CGNAT 白名单网段
_PRIVATE_NETS_V4 = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),      # Tailscale CGNAT
    ipaddress.ip_network("169.254.0.0/16"),     # Link-local
)
_PRIVATE_NETS_V6 = (
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),           # ULA (含 Tailscale IPv6 fd7a:115c:a1e0::/48)
    ipaddress.ip_network("fe80::/10"),          # Link-local
)


# ================================================================
#  安全校验 & Token 管理（纯函数，便于单测）
# ================================================================
def _parse_ip(raw: Optional[str]):
    if not raw:
        return None
    text = str(raw).strip().lower()
    if text.startswith("[") and "]" in text:
        text = text[1:text.index("]")]
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    # IPv4-mapped IPv6 (e.g. ::ffff:100.64.0.1) -> 解包成 IPv4
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def is_loopback_ip(raw: Optional[str]) -> bool:
    if not raw:
        return False
    if str(raw).strip().lower() in LOOPBACK_HOSTS:
        return True
    ip = _parse_ip(raw)
    return bool(ip is not None and ip.is_loopback)


def is_private_or_tailscale_ip(raw: Optional[str]) -> bool:
    """判断是否为回环、RFC1918 私网、Tailscale CGNAT (100.64.0.0/10) 或 IPv6 ULA。"""
    if not raw:
        return False
    if str(raw).strip().lower() in LOOPBACK_HOSTS:
        return True
    ip = _parse_ip(raw)
    if ip is None:
        return False
    nets = _PRIVATE_NETS_V4 if isinstance(ip, ipaddress.IPv4Address) else _PRIVATE_NETS_V6
    return any(ip in net for net in nets)


def _strip_host_port(host_header: str) -> str:
    h = host_header.strip().lower()
    if h.startswith("["):                       # [::1]:port / [fd7a:...]:port
        return h.split("]", 1)[0].lstrip("[")
    if ":" in h:
        return h.rsplit(":", 1)[0]
    return h


def _hostname_allowed(hostname: str, allow_private: bool = False,
                      extra_hosts: Tuple[str, ...] = ()) -> bool:
    h = (hostname or "").strip().lower()
    if not h:
        return False
    if h in LOOPBACK_HOSTS:
        return True
    if not allow_private:
        return False
    if is_private_or_tailscale_ip(h):
        return True
    # 允许 Tailscale MagicDNS / Funnel 域名（如 desktop-0dvvvt9.tail1234.ts.net）
    if h.endswith(".ts.net") and len(h) > len(".ts.net"):
        return True
    for pat in extra_hosts:
        p = str(pat or "").strip().lower()
        if not p:
            continue
        if p.startswith("*.") and h.endswith(p[1:]) and len(h) > len(p) - 1:
            return True
        if h == p:
            return True
    return False


def is_direct_local_request(client_ip: Optional[str], headers: Any) -> bool:
    """仅当真本机直连（回环 IP + 回环 Host + 无反代转发头）时才免 Token。"""
    if not is_loopback_ip(client_ip):
        return False
    host_hdr = str(headers.get("Host") or "").strip()
    if not host_hdr or _strip_host_port(host_hdr) not in LOOPBACK_HOSTS:
        return False
    for hname in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "CF-Connecting-IP"):
        if str(headers.get(hname) or "").strip():
            return False
    return True


def client_ip_ok(client_ip: Optional[str], allow_private: bool = False) -> bool:
    """校验来访客户端 IP：默认仅回环；开启 allow_private 时允许私网与 Tailscale 段。"""
    if is_loopback_ip(client_ip):
        return True
    if not allow_private:
        return False
    return is_private_or_tailscale_ip(client_ip)


def host_ok(host_header: Optional[str], port: int, allow_private: bool = False,
            extra_hosts: Tuple[str, ...] = ()) -> bool:
    """`Host` 校验：默认仅回环；开启 allow_private 时放行私网 IP、`.ts.net` 与显式白名单域名。"""
    if not host_header:
        return False
    h = _strip_host_port(host_header)
    return _hostname_allowed(h, allow_private=allow_private, extra_hosts=extra_hosts)


def origin_ok(origin: Optional[str], port: int, allow_private: bool = False,
              extra_hosts: Tuple[str, ...] = ()) -> bool:
    """`Origin` 缺省（同源导航）或必须是被允许的回环 / 私有网 / 隧道源。"""
    if not origin:
        return True
    o = origin.strip().lower()
    if o == "null":
        return False
    try:
        u = urllib.parse.urlparse(o)
    except ValueError:
        return False
    return _hostname_allowed(u.hostname or "", allow_private=allow_private, extra_hosts=extra_hosts)


def fetch_site_ok(value: Optional[str]) -> bool:
    """`Sec-Fetch-Site`：允许 same-origin / none（缺省视为同源访问）。"""
    if not value:
        return True
    return value.strip().lower() in ("same-origin", "none")


def action_ok(action: Any) -> bool:
    return isinstance(action, str) and action in ALLOWED_ACTIONS


def _walk_finite(obj: Any) -> bool:
    """递归检查所有数值都是有限值。"""
    if isinstance(obj, bool):
        return True
    if isinstance(obj, (int, float)):
        return math.isfinite(float(obj))
    if isinstance(obj, dict):
        return all(_walk_finite(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return all(_walk_finite(v) for v in obj)
    return True


def params_ok(params: Any) -> Tuple[bool, str]:
    """参数校验：必须是 dict，且所有数值有限。"""
    if params is None:
        return True, ""
    if not isinstance(params, dict):
        return False, "params 必须是对象"
    if not _walk_finite(params):
        return False, "参数含 NaN/Infinity，已拒绝"
    return True, ""


def load_or_create_token(token_path: str = DEFAULT_TOKEN_PATH,
                         explicit_token: Optional[str] = None) -> str:
    """获取远程访问 Token（优先级：命令行显式 > 环境变量 > .secrets 文件 > 自动生成）。"""
    if explicit_token and str(explicit_token).strip():
        return str(explicit_token).strip()
    env_tok = os.environ.get("WEB_AUTH_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        if os.path.isfile(token_path):
            with open(token_path, "r", encoding="utf-8") as f:
                saved = f.read().strip()
            if len(saved) >= 8:
                return saved
    except OSError:
        pass
    tok = secrets.token_urlsafe(24)
    try:
        os.makedirs(os.path.dirname(token_path) or ".", exist_ok=True)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(tok + "\n")
    except OSError:
        pass
    return tok


def extract_token_from_request(headers: Any, query: Dict[str, List[str]]) -> Tuple[str, str]:
    """从请求中提取 Token，返回 `(token, source)`。source ∈ {'query','bearer','header','cookie',''}。"""
    q_tok = str((query.get("token") or [""])[0]).strip()
    if q_tok:
        return q_tok, "query"
    auth = str(headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        b_tok = auth[7:].strip()
        if b_tok:
            return b_tok, "bearer"
    hdr_tok = str(headers.get("X-Auth-Token") or "").strip()
    if hdr_tok:
        return hdr_tok, "header"
    raw_cookie = str(headers.get("Cookie") or "").strip()
    if raw_cookie:
        c = SimpleCookie()
        try:
            c.load(raw_cookie)
            if AUTH_COOKIE_NAME in c:
                c_tok = str(c[AUTH_COOKIE_NAME].value or "").strip()
                if c_tok:
                    return c_tok, "cookie"
        except Exception:
            pass
    return "", ""


def token_matches(candidate: str, expected: str) -> bool:
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def discover_private_ips() -> List[str]:
    """探测本机可用的 Tailscale (100.64/10) 与局域网私有 IPv4，便于打印手机访问链接。"""
    found: List[str] = []
    seen = set()
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        for info in infos:
            ip = info[4][0]
            if ip in seen or is_loopback_ip(ip):
                continue
            if is_private_or_tailscale_ip(ip):
                seen.add(ip)
                found.append(ip)
    except OSError:
        pass
    # Tailscale 100.x 优先排前面
    ts_net = ipaddress.ip_network("100.64.0.0/10")
    found.sort(key=lambda s: (0 if _parse_ip(s) in ts_net else 1, s))
    return found


def _render_login_html(next_path: str, bad_token: bool = False) -> bytes:
    safe_next = html.escape(next_path if next_path.startswith("/") else "/mobile", quote=True)
    err = '<p class="err">Token 不正确，请核对控制台启动时打印的密钥。</p>' if bad_token else ""
    page = f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>远程控制台认证</title>
<style>
  *{{box-sizing:border-box}}
  body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
       background:#0f172a;color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",SimHei,sans-serif;padding:20px}}
  .card{{width:100%;max-width:380px;background:#1e293b;border:1px solid #334155;border-radius:16px;padding:24px}}
  h1{{margin:0 0 8px;font-size:20px}}
  .sub{{margin:0 0 18px;font-size:13px;color:#94a3b8;line-height:1.5}}
  .err{{margin:0 0 14px;padding:10px 12px;border-radius:10px;background:#450a0a;color:#fecaca;font-size:13px}}
  input{{width:100%;padding:14px 12px;border-radius:10px;border:1px solid #475569;background:#0f172a;
        color:#fff;font-size:16px;outline:none;margin-bottom:14px}}
  input:focus{{border-color:#38bdf8}}
  button{{width:100%;padding:14px;border:none;border-radius:9999px;background:#007AFF;color:#fff;
         font-size:16px;font-weight:600;cursor:pointer}}
</style></head><body>
<form class="card" method="get" action="{safe_next}">
  <h1>远程控制台认证</h1>
  <p class="sub">检测到私有网 / Tailscale 远程访问，请输入本机控制台生成的访问 Token（通过一次后手机会自动记住）。</p>
  {err}
  <input name="token" type="password" placeholder="粘贴访问 Token" autocomplete="current-password" required autofocus>
  <button type="submit">进入控制台</button>
</form>
</body></html>"""
    return page.encode("utf-8")


def build_engine(cfg: Optional[dict] = None) -> RE.RuntimeEngine:
    return RE.RuntimeEngine(cfg)


# ================================================================
#  HTTP
# ================================================================
class Handler(BaseHTTPRequestHandler):
    server_version = "MapleWeb/1.1"
    engine: RE.RuntimeEngine = None          # 由 make_server 注入
    port: int = 0
    allow_private: bool = False
    auth_token: str = ""
    extra_hosts: Tuple[str, ...] = ()

    # ---- 基础 ----
    def log_message(self, fmt: str, *args) -> None:      # 静默
        pass

    def _client_ip(self) -> str:
        addr = getattr(self, "client_address", None)
        return str(addr[0]) if addr else ""

    def _common_ok(self) -> bool:
        cip = self._client_ip()
        if cip and not client_ip_ok(cip, allow_private=self.allow_private):
            self._json({"ok": False, "error": "来源 IP 未被允许（仅限回环/私有网/Tailscale）"}, 403)
            return False
        if not host_ok(self.headers.get("Host"), self.port,
                       allow_private=self.allow_private, extra_hosts=self.extra_hosts):
            self._json({"ok": False, "error": "Host 未被允许"}, 403)
            return False
        if not origin_ok(self.headers.get("Origin"), self.port,
                         allow_private=self.allow_private, extra_hosts=self.extra_hosts):
            self._json({"ok": False, "error": "Origin 未被允许"}, 403)
            return False
        if not fetch_site_ok(self.headers.get("Sec-Fetch-Site")):
            self._json({"ok": False, "error": "Sec-Fetch-Site 非法（疑似跨站）"}, 403)
            return False
        return True

    def _auth_ok(self, path: str, query: Dict[str, List[str]], is_html_page: bool = False) -> Tuple[bool, Optional[dict]]:
        """仅本机直连免 Token；私有网、Tailscale 及 Funnel/反代流量一律强制校验 Token。"""
        if not self.allow_private or not self.auth_token:
            return True, None
        if is_direct_local_request(self._client_ip(), self.headers):
            return True, None
        cand, src = extract_token_from_request(self.headers, query)
        if token_matches(cand, self.auth_token):
            if src == "query":
                is_https = str(self.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https"
                sec = "; Secure" if is_https else ""
                cookie_val = (
                    f"{AUTH_COOKIE_NAME}={self.auth_token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000{sec}"
                )
                return True, {"Set-Cookie": cookie_val, "_redirect_clean": "1" if is_html_page else ""}
            return True, None
        if is_html_page:
            self._send(401, _render_login_html(path, bad_token=bool(cand)),
                       "text/html; charset=utf-8")
            return False, None
        self._json({"ok": False, "error": "未授权：请提供有效 Token"}, 401)
        return False, None

    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict] = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            if not str(k).startswith("_"):
                self.send_header(k, str(v))
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _redirect(self, location: str, extra: Optional[dict] = None):
        hdrs = dict(extra or {})
        hdrs["Location"] = location
        self._send(302, b"", "text/plain; charset=utf-8", hdrs)

    def _json(self, obj: dict, code: int = 200, extra: Optional[dict] = None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", extra)

    def _no_content(self, extra: Optional[dict] = None):
        self._send(204, b"", "text/plain; charset=utf-8", extra)

    # ---- GET ----
    def do_GET(self) -> None:       # noqa: N802
        if not self._common_ok():
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        p = u.path
        is_html_page = p in ("/", "/index.html", "/mobile", "/mobile/", "/mobile.html")
        ok, auth_extra = self._auth_ok(p, q, is_html_page=is_html_page)
        if not ok:
            return
        if auth_extra and auth_extra.get("_redirect_clean"):
            return self._redirect(p, {"Set-Cookie": auth_extra["Set-Cookie"]})

        if p in ("/", "/index.html"):
            return self._static("index.html", extra=auth_extra)
        if p in ("/mobile", "/mobile/", "/mobile.html"):
            return self._static("mobile.html", extra=auth_extra)
        if p.startswith("/static/"):
            return self._static(p[len("/static/"):], extra=auth_extra)

        eng = self.engine
        if p == "/api/state":
            return self._json({"ok": True, **eng.snapshot()}, extra=auth_extra)
        if p == "/api/logs":
            n = 200
            try:
                n = max(1, min(400, int((q.get("limit") or ["200"])[0])))
            except ValueError:
                n = 200
            return self._json({"ok": True, "lines": eng.logs(n),
                               "tail": eng.tail_run_log(n)}, extra=auth_extra)
        if p == "/api/topology":
            return self._json(eng.topology((q.get("map") or [None])[0]), extra=auth_extra)
        if p == "/api/maps":
            # C-288：只读地图清单（离线轻量索引；refresh=1 强制重建）
            flag = str((q.get("refresh") or ["0"])[0]).strip().lower()
            return self._json(eng.map_list(refresh=flag in ("1", "true", "yes")), extra=auth_extra)
        if p == "/api/topology/live":
            return self._json(eng.live(), extra=auth_extra)
        if p in ("/api/frame", "/api/minimap_frame"):
            eng.touch_lease()
            stream = "minimap" if p.endswith("minimap_frame") else "main"
            status, jpeg, extra = eng.frame(stream)
            merged = dict(auth_extra or {})
            merged.update(extra or {})
            if status == 200 and jpeg:
                return self._send(200, jpeg, "image/jpeg", merged)
            if status == 503:
                return self._json({"ok": False, "error": "等待首帧"}, 503, extra=merged)
            return self._no_content(merged)
        return self._json({"ok": False, "error": "接口不存在"}, 404, extra=auth_extra)

    # ---- POST ----
    def do_POST(self) -> None:      # noqa: N802
        if not self._common_ok():
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        ok, auth_extra = self._auth_ok(u.path, q, is_html_page=False)
        if not ok:
            return
        if u.path != "/api/command":
            return self._json({"ok": False, "error": "接口不存在"}, 404, extra=auth_extra)
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            return self._json({"ok": False, "error": "请求体不是合法 JSON"}, 400, extra=auth_extra)
        if not isinstance(body, dict):
            return self._json({"ok": False, "error": "请求体必须是对象"}, 400, extra=auth_extra)
        action = body.get("action")
        if not action_ok(action):
            return self._json({"ok": False,
                               "error": f"动作不在白名单：{action!r}",
                               "allowed": sorted(ALLOWED_ACTIONS)}, 400, extra=auth_extra)
        params = body.get("params")
        ok_p, why = params_ok(params)
        if not ok_p:
            return self._json({"ok": False, "error": why}, 400, extra=auth_extra)
        try:
            res = self.engine.command(action, params or {})
        except Exception as e:                              # noqa: BLE001
            return self._json({"ok": False, "error": f"执行失败：{e}"}, 500, extra=auth_extra)
        return self._json(res if isinstance(res, dict) else {"ok": True, "result": res},
                          extra=auth_extra)

    # ---- 静态 ----
    def _static(self, rel: str, extra: Optional[dict] = None):
        rel = rel.split("?", 1)[0].lstrip("/")
        if not rel:
            rel = "index.html"
        target = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not target.startswith(STATIC_DIR + os.sep) and target != STATIC_DIR:
            return self._json({"ok": False, "error": "非法路径"}, 403, extra=extra)
        if not os.path.isfile(target):
            return self._json({"ok": False, "error": "文件不存在"}, 404, extra=extra)
        ext = os.path.splitext(target)[1].lower()
        ctype = STATIC_TYPES.get(ext, "application/octet-stream")
        try:
            with open(target, "rb") as f:
                data = f.read()
        except OSError:
            return self._json({"ok": False, "error": "读取失败"}, 500, extra=extra)
        return self._send(200, data, ctype, extra=extra)


def _bind_host_ok(host: str, allow_private: bool) -> bool:
    h = (host or "").strip().lower()
    if h in LOOPBACK_HOSTS:
        return True
    if not allow_private:
        return False
    if h in BIND_WILDCARD_HOSTS:
        return True
    return is_private_or_tailscale_ip(h)


def make_server(host: str = "127.0.0.1", port: int = 8765,
                engine: Optional[RE.RuntimeEngine] = None,
                allow_private: bool = False,
                token: Optional[str] = None,
                token_path: str = DEFAULT_TOKEN_PATH,
                extra_hosts: Tuple[str, ...] = ()) -> ThreadingHTTPServer:
    if not _bind_host_ok(host, allow_private):
        raise ValueError(
            f"只允许绑定回环地址，收到 {host!r}（远程私有网/Tailscale 请显式开启 --allow-private）"
        )
    eng = engine if engine is not None else build_engine()
    resolved_token = load_or_create_token(token_path, token) if allow_private else ""
    norm_extra = tuple(str(h).strip().lower() for h in (extra_hosts or ()) if str(h).strip())

    class _H(Handler):
        pass
    _H.engine = eng
    _H.port = port
    _H.allow_private = bool(allow_private)
    _H.auth_token = resolved_token
    _H.extra_hosts = norm_extra
    httpd = ThreadingHTTPServer((host, port), _H)
    httpd.daemon_threads = True
    httpd.engine = eng                       # 便于测试取用
    httpd.auth_token = resolved_token        # 便于打印与测试取用
    httpd.allow_private = bool(allow_private)
    return httpd


def main() -> int:
    ap = argparse.ArgumentParser(description="打怪控制台 Web（本地/私有网/隧道控制面）")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1；远程模式可用 0.0.0.0 或 Tailscale IP）")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--allow-private", action="store_true",
                    help="允许局域网私网、Tailscale (100.64.0.0/10) 与 Tailscale Funnel (.ts.net) 访问并启用 Token 鉴权")
    ap.add_argument("--token", default="", help="显式指定远程访问 Token（留空自动读取/生成 .secrets/web_token.txt）")
    ap.add_argument("--allow-host", action="append", default=[],
                    help="额外放行的隧道域名（可多次指定，如 *.trycloudflare.com）")
    args = ap.parse_args()
    try:
        httpd = make_server(args.host, args.port,
                            allow_private=bool(args.allow_private),
                            token=args.token or None,
                            extra_hosts=tuple(args.allow_host or ()))
    except ValueError as e:
        print(f"[失败] {e}")
        return 2
    print(f"[web] 控制台已启动：http://{args.host}:{args.port}")
    if args.allow_private:
        tok = httpd.auth_token
        print(f"[web] 私有网/Tailscale 远程模式已开启（非本机需 Token，公网 IP 一律拒绝）")
        print(f"[web] 访问 Token：{tok}")
        print(f"[web] 本机桌面版：http://127.0.0.1:{args.port}/")
        print(f"[web] 本机手机版：http://127.0.0.1:{args.port}/mobile")
        ips = discover_private_ips()
        for ip in ips:
            tag = "Tailscale" if _parse_ip(ip) in ipaddress.ip_network("100.64.0.0/10") else "局域网"
            print(f"[web] 手机直达（{tag}）：http://{ip}:{args.port}/mobile?token={tok}")
        if not ips:
            print(f"[web] 手机访问格式：http://<电脑的100.x.x.x>:{args.port}/mobile?token={tok}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[web] 退出")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
