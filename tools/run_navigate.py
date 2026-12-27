"""tools/run_navigate.py - C-443 纯视觉跨图寻路模式（从当前地图自动走到目的地图）。

设计约束（严格遵守双机红线）：
1. 100% 纯视觉（UVC 帧 + 小地图定位 + 标题 OCR/Canvas 切图探测 + 硬件串口 HID），绝不读取游戏内存；
2. 优先使用 `assets/maps/<id>.json`（怀旧服 Unity 已提取地图），缺失时自动回退至 `WzMapReader`；
3. 自动从首帧视觉识别当前所在地图（也支持 `--from-map` 显式指定），BFS 计算最短传送门路径；
4. 40Hz 非阻塞控制环，复用 `VictoriaTourRunner`（已通过 94/94 零失败闭环验收），抵达目标地图后自动停稳松键退出（exit 0）。

用法：
  .venv\\Scripts\\python.exe tools\\run_navigate.py --to-map 101000000
  .venv\\Scripts\\python.exe tools\\run_navigate.py --to-map 魔法密林 --preview
  .venv\\Scripts\\python.exe tools\\run_navigate.py --from-map 100000000 --to-map 102000000 --seconds 600
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
_WZ_ROOT = os.path.join(ROOT, "wz_python_tool")
if _WZ_ROOT not in sys.path:
    sys.path.insert(0, _WZ_ROOT)

import cv2
import numpy as np

from src.core.key_scheduler import KeyScheduler
from src.core.live_telemetry import PreviewLease, TelemetryWriter
from src.engine.platform_graph import PlatformGraph, PlatformGraphBuilder
from src.net.frame_source import RemoteScreenCapture, UvcFrameSource, detect_game_client_rect
from src.net.serial_hid import SerialHidSink
from tools.run_grind import detect_map_id
from tools.run_victoria_tour import (
    DEFAULT_BEIDOU_MAP_DIR,
    BeiDouMapCatalog,
    PortalHop,
    VictoriaTourRunner,
    _fast_detect_map_id,
    _wake_if_screensaver,
    build_portal_adjacency,
    shortest_map_route,
)

MAPS_JSON_DIR = os.path.join(ROOT, "assets", "maps")
MAP_NAME_INDEX_PATH = os.path.join(ROOT, "assets", "map_name_index.json")
CONFIG_PATH = os.path.join(ROOT, "config.json")


def load_config(path: str = CONFIG_PATH) -> Dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def resolve_map_id_arg(raw: str, index_path: str = MAP_NAME_INDEX_PATH) -> int:
    """把地图编号或中文地图名解析为整数 map_id（解析失败抛 ValueError）。"""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("未指定目标地图（--to-map）")
    if s.isdigit():
        return int(s)
    if os.path.isfile(index_path):
        try:
            with open(index_path, encoding="utf-8-sig") as f:
                idx = json.load(f)
            if isinstance(idx, dict):
                if s in idx:
                    return int(idx[s])
                # 精确去空白匹配
                s_low = s.replace(" ", "").casefold()
                for name, mid in idx.items():
                    if str(name).replace(" ", "").casefold() == s_low:
                        return int(mid)
                # 包含匹配（优先最短匹配）
                hits = [
                    (len(str(name)), int(mid), str(name))
                    for name, mid in idx.items()
                    if s_low in str(name).replace(" ", "").casefold()
                ]
                if hits:
                    hits.sort(key=lambda x: x[0])
                    return hits[0][1]
        except Exception:
            pass
    raise ValueError(f"无法将「{s}」解析为地图编号（请检查 assets/map_name_index.json 或直接输入 9 位地图 ID）")


class UnifiedMapCatalog(BeiDouMapCatalog):
    """优先读取 `assets/maps/<id>.json`（怀旧服 Unity 资产），缺失时回退 WZ `.img`。"""

    def __init__(
        self,
        json_dir: str = MAPS_JSON_DIR,
        wz_map_dir: str = DEFAULT_BEIDOU_MAP_DIR,
        *,
        speed_pct: float = 100.0,
        jump_pct: float = 100.0,
        enable_teleport: bool = False,
        log=print,
    ) -> None:
        self.json_dir = json_dir
        self._speed_pct = float(speed_pct)
        self._jump_pct = float(jump_pct)
        self._enable_teleport = bool(enable_teleport)
        self.map_dir = wz_map_dir
        self.log = log
        self.reader = None
        if wz_map_dir and os.path.isdir(wz_map_dir):
            try:
                from src.vision.wz_map_reader import WzMapReader
                self.reader = WzMapReader(wz_map_dir, iv_hex="4D23C72B", parser_root=_WZ_ROOT)
            except Exception:
                self.reader = None
        self._map_dicts: Dict[int, Dict[str, Any]] = {}
        self._graphs: Dict[int, PlatformGraph] = {}
        self._canvases: Dict[int, np.ndarray] = {}
        self._canvases_blk: Dict[int, np.ndarray] = {}
        self._canvases_bgr: Dict[int, np.ndarray] = {}
        self._names: Dict[int, str] = {}
        if os.path.isfile(MAP_NAME_INDEX_PATH):
            try:
                with open(MAP_NAME_INDEX_PATH, encoding="utf-8-sig") as _f:
                    raw_idx = json.load(_f)
                for name, mid in raw_idx.items():
                    self._names.setdefault(int(mid), str(name))
            except Exception:
                pass

    def _json_path(self, map_id: int) -> str:
        return os.path.join(self.json_dir, f"{int(map_id)}.json")

    def available_json_maps(self) -> List[int]:
        if not os.path.isdir(self.json_dir):
            return []
        out: List[int] = []
        for fn in os.listdir(self.json_dir):
            if fn.endswith(".json"):
                stem = fn[:-5]
                if stem.isdigit():
                    out.append(int(stem))
        return sorted(out)

    def load_dict(self, map_id: int) -> Dict[str, Any]:
        mid = int(map_id)
        if mid in self._map_dicts:
            return self._map_dicts[mid]
        jp = self._json_path(mid)
        if os.path.isfile(jp):
            with open(jp, encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._map_dicts[mid] = data
                return data
        if self.reader is not None:
            self._map_dicts[mid] = self.reader.load_map(mid)
            return self._map_dicts[mid]
        raise FileNotFoundError(f"未找到地图 {mid}（assets/maps/{mid}.json 与 WZ 均缺失）")

    def load_graph(self, map_id: int) -> PlatformGraph:
        mid = int(map_id)
        if mid not in self._graphs:
            md = self.load_dict(mid)
            self._graphs[mid] = PlatformGraphBuilder.build_from_map_dict(
                md,
                merge_short_platforms=True,
                enable_teleport=self._enable_teleport,
                movement_speed_percent=self._speed_pct,
                jump_power_percent=self._jump_pct,
            )
        return self._graphs[mid]


def build_cross_map_route(
    catalog: UnifiedMapCatalog,
    src_map: int,
    dst_map: int,
    *,
    max_expand: int = 400,
) -> Tuple[List[int], Dict[int, List[PortalHop]]]:
    """从 `src_map` 到 `dst_map` 做跨图传送门 BFS，返回 `(地图序列, 邻接表)`。"""
    src = int(src_map)
    dst = int(dst_map)
    if src == dst:
        return [src], {src: []}

    # 第 1 步：轻量 BFS 仅扫描 portals 字段，快速找出连通子图与最短路径候选
    q = deque([[src]])
    seen = {src}
    found_path: List[int] = []
    expanded = 0
    while q and expanded < max_expand:
        path = q.popleft()
        cur = path[-1]
        expanded += 1
        try:
            md = catalog.load_dict(cur)
        except Exception:
            continue
        for p in (md.get("portals") or []):
            pt = int(p.get("pt", p.get("portalType", -1)) or -1)
            tm = int(p.get("tm", p.get("toMap", 999999999)) or 999999999)
            if pt not in (1, 2) or tm <= 0 or tm >= 999999999 or tm == cur or tm in seen:
                continue
            try:
                catalog.load_dict(tm)
            except Exception:
                continue
            nxt_path = path + [tm]
            if tm == dst:
                found_path = nxt_path
                break
            seen.add(tm)
            q.append(nxt_path)
        if found_path:
            break

    if not found_path:
        return [], {}

    # 第 2 步：对路径涉及地图（及一跳邻居）构造平台级 PortalHop 邻接，核验每一跳确实有可行传送门
    route_maps = sorted(set(found_path))
    adj = build_portal_adjacency(catalog, route_maps)
    verified = shortest_map_route(adj, src, dst)
    if verified:
        return verified, adj

    # 若直连路径中存在不可站立/特殊门，放宽到所有已发现地图再做一次精确 PortalHop BFS
    all_adj = build_portal_adjacency(catalog, sorted(seen | {dst}))
    verified = shortest_map_route(all_adj, src, dst)
    return verified, all_adj


class _NavTelemetryPublisher:
    """后台低频推送遥测与按需实时标注帧给 Web 控制台（零阻塞 40Hz 控制环）。"""

    def __init__(self, cfg: Dict[str, Any], runner: Any, dst_map: int, log=print) -> None:
        self.runner = runner
        self.dst_map = int(dst_map)
        self.log = log
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._t0 = time.time()
        self._encoded = 0
        lt_cfg = cfg.get("live_telemetry") if isinstance(cfg, dict) else None
        try:
            self._tel = TelemetryWriter(lt_cfg)
        except Exception:
            self._tel = None
        try:
            self._lease = PreviewLease(lt_cfg)
        except Exception:
            self._lease = None

    def start(self) -> "_NavTelemetryPublisher":
        self._thread = threading.Thread(target=self._loop, name="nav-telemetry", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _encode_frame(self, frame: np.ndarray) -> Optional[bytes]:
        if self._lease is None or frame is None:
            return None
        try:
            img = frame
            scale = float(getattr(self._lease, "scale", 1.0) or 1.0)
            if 0.1 <= scale < 0.99:
                img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            else:
                img = img.copy()
            cur_map = getattr(self.runner, "cur_map", 0) or 0
            phase = str(getattr(self.runner, "phase", "INIT") or "INIT")
            cur_pid = getattr(self.runner, "_latest_pid", None)
            hop = getattr(self.runner, "cur_hop", None)
            tgt_pid = getattr(hop, "src_pid", None) if hop is not None else None
            hud = f"NAV {cur_map}->{self.dst_map} | {phase} | P{cur_pid}->P{tgt_pid}"
            cv2.rectangle(img, (8, 8), (min(img.shape[1] - 8, 560), 36), (18, 22, 28), -1)
            cv2.putText(img, hud, (14, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (110, 240, 150), 1, cv2.LINE_AA)
            q = int(getattr(self._lease, "quality", 70) or 70)
            ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), q])
            return buf.tobytes() if ok else None
        except Exception:
            return None

    def _loop(self) -> None:
        try:
            cv2.setNumThreads(1)
        except Exception:
            pass
        while not self._stop.is_set():
            try:
                frame = self.runner._latest_frame()
                lease_active, override = (False, False)
                if self._lease is not None:
                    lease_active, override = self._lease.state()
                    if lease_active and not override and frame is not None and self._lease.due():
                        jpg = self._encode_frame(frame)
                        if jpg and self._lease.publish_jpeg(jpg):
                            self._encoded += 1
                if self._tel is not None:
                    cur_map = int(getattr(self.runner, "cur_map", 0) or 0)
                    phase = str(getattr(self.runner, "phase", "INIT") or "INIT")
                    wp = getattr(self.runner, "_latest_world", None)
                    hop = getattr(self.runner, "cur_hop", None)
                    payload: Dict[str, Any] = {
                        "map_id": str(cur_map or self.dst_map),
                        "state": f"NAV:{phase}",
                        "fps": 40.0,
                        "elapsed": round(time.time() - self._t0, 1),
                        "player_pid": getattr(self.runner, "_latest_pid", None),
                        "target_pid": getattr(hop, "src_pid", None) if hop is not None else None,
                        "preview": {
                            "lease_active": bool(lease_active),
                            "override": bool(override),
                            "encoded": int(self._encoded),
                        },
                    }
                    if isinstance(wp, (tuple, list)) and len(wp) >= 2:
                        payload["player_world"] = [round(float(wp[0]), 1), round(float(wp[1]), 1)]
                    self._tel.publish(payload)
            except Exception:
                pass
            self._stop.wait(0.05)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="C-443 纯视觉跨图寻路模式（从当前地图走到目的地图）")
    ap.add_argument("--to-map", required=True, help="目标地图编号或中文地图名（如 101000000 或 魔法密林）")
    ap.add_argument("--to-pid", default="", help="可选：抵达目标地图后继续前往的目标平台 ID 或 top（最上层平台）")
    ap.add_argument("--from-map", default="", help="可选：显式指定当前起点地图（默认首帧视觉 OCR 自动识别）")
    ap.add_argument("--seconds", type=float, default=600.0, help="最长寻路时长（秒，默认 600）")
    ap.add_argument("--serial-port", default="", help="串口 HID 端口（默认读 config.json）")
    ap.add_argument("--serial-baud", type=int, default=0, help="串口波特率（默认读 config.json）")
    ap.add_argument("--uvc-device", type=int, default=-1, help="UVC 采集卡索引（默认读 config.json）")
    ap.add_argument("--crop", default="", help="手动裁剪 x,y,w,h（留空自动裁框）")
    ap.add_argument("--no-in-map-portal", action="store_true", help="禁用图内传送门与瞬移（仅使用跨图门与跑跳爬绳）")
    ap.add_argument("--preview", action="store_true", default=True)
    ap.add_argument("--no-preview", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_config()
    preview = bool(args.preview and not args.no_preview)
    ts = time.strftime("%Y%m%d_%H%M%S")
    log_dir = os.path.join(ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)
    txt_path = os.path.join(log_dir, f"navigate_{ts}.log")
    jsonl_path = os.path.join(log_dir, f"navigate_{ts}.jsonl")
    log_fp = open(txt_path, "a", encoding="utf-8", buffering=1)

    def log(msg: str) -> None:
        line = time.strftime("[%H:%M:%S] ") + str(msg)
        print(line, flush=True)
        try:
            log_fp.write(line + "\n")
        except Exception:
            pass

    try:
        dst_map = resolve_map_id_arg(args.to_map)
    except ValueError as exc:
        log(f"[寻路][错误] {exc}")
        log_fp.close()
        return 2

    _to_pid_raw = str(args.to_pid or "").strip().lower()
    final_target_pid: Optional[int] = None
    final_target_top = False
    if _to_pid_raw == "top":
        final_target_top = True
    elif _to_pid_raw.isdigit():
        final_target_pid = int(_to_pid_raw)
    elif _to_pid_raw:
        log(f"[寻路][错误] 无效的 --to-pid 参数：{_to_pid_raw}（应为整数平台 ID 或 top）")
        log_fp.close()
        return 2

    _profile = str(cfg.get("player_profile") or "").strip()
    _player_model = ""
    if _profile:
        _cand_pm = os.path.join(ROOT, "assets", "players", _profile, "best.onnx")
        if os.path.isfile(_cand_pm):
            _player_model = _cand_pm

    serial_cfg = cfg.get("serial") if isinstance(cfg.get("serial"), dict) else {}
    uvc_cfg = cfg.get("uvc") if isinstance(cfg.get("uvc"), dict) else {}
    grind_cfg = cfg.get("grind") if isinstance(cfg.get("grind"), dict) else {}

    serial_port = args.serial_port or str(serial_cfg.get("port") or "COM3")
    serial_baud = int(args.serial_baud or serial_cfg.get("baud") or 921600)
    uvc_dev = int(uvc_cfg.get("device_index", 0)) if args.uvc_device < 0 else int(args.uvc_device)
    feet_offset = float(cfg.get("minimap_feet_offset_world", 38.0) or 38.0)
    x_offset = float(cfg.get("minimap_x_offset", 0.0) or 0.0)
    speed_pct = float(cfg.get("movement_speed_percent", 100.0) or 100.0)
    jump_pct = float(cfg.get("jump_power_percent", 100.0) or 100.0)
    allow_in_map_portal = not bool(args.no_in_map_portal)
    enable_tp = False if not allow_in_map_portal else bool(grind_cfg.get("teleport_enabled", False))

    catalog = UnifiedMapCatalog(
        json_dir=MAPS_JSON_DIR,
        wz_map_dir=os.path.join(str(cfg.get("client_root") or ""), "Data", "Map")
        if cfg.get("client_root") else DEFAULT_BEIDOU_MAP_DIR,
        speed_pct=speed_pct,
        jump_pct=jump_pct,
        enable_teleport=enable_tp,
        log=log,
    )
    log(
        f"[寻路] 目标地图：{dst_map} ({catalog.name_of(dst_map)})  "
        f"串口={serial_port}@{serial_baud}  UVC={uvc_dev}  "
        f"图内传送门={'启用' if allow_in_map_portal else '禁用'}  瞬移={'启用' if enable_tp else '禁用'}"
    )

    serial_raw = SerialHidSink(serial_port, serial_baud, log=log).start()
    driver = KeyScheduler(serial_raw, min_pulse_ms=38, min_repress_ms=38, log=log)

    auto_crop = (not bool(args.crop.strip())) and bool(uvc_cfg.get("auto_crop", True))
    crop_val = args.crop.strip() or tuple(uvc_cfg.get("crop") or (104, 32, 1229, 768))
    raw_src = UvcFrameSource(
        device_index=uvc_dev,
        width=int(uvc_cfg.get("width", 1920)),
        height=int(uvc_cfg.get("height", 1080)),
        fps=int(uvc_cfg.get("fps", 60)),
        fourcc=str(uvc_cfg.get("fourcc", "MJPG")),
        auto_crop=auto_crop,
        crop=crop_val,
        output_size=tuple(uvc_cfg.get("output_size") or (1366, 768)),
        buffersize=int(uvc_cfg.get("buffersize", 1)),
        log=log,
    ).start()

    try:
        _wake_if_screensaver(raw_src, serial_raw, log=log)
        f0 = raw_src.read_wait(6.0)
        if f0 is None:
            log("[寻路][失败] 无法读取 UVC 首帧")
            return 2
        if auto_crop and raw_src._auto_crop_rect is None:
            rect = detect_game_client_rect(f0)
            log(f"[UVC] 首帧二次检测裁框: {rect}")

        # 确定当前地图（显式 --from-map 或纯视觉识别）
        src_map = 0
        if args.from_map.strip():
            src_map = resolve_map_id_arg(args.from_map)
            log(f"[寻路] 使用指定起点地图：{src_map} ({catalog.name_of(src_map)})")
        else:
            src_map = _fast_detect_map_id(f0, log=log)
            if not src_map:
                try:
                    det_id = detect_map_id(f0, cfg, log=log)
                    src_map = int(det_id) if det_id else 0
                except Exception:
                    src_map = 0
            if not src_map:
                log("[寻路][失败] 首帧视觉无法识别当前地图，请确保小地图标题清晰或通过 --from-map 指定起点")
                return 2
            log(f"[寻路] 视觉识别当前地图：{src_map} ({catalog.name_of(src_map)})")

        if src_map == dst_map:
            if not (final_target_pid is not None or final_target_top):
                log(f"[寻路] 已在目标地图 {dst_map} ({catalog.name_of(dst_map)})，无需移动")
                return 0
            route, adj = [dst_map], {dst_map: []}
            log(f"[寻路] 已在目标地图 {dst_map} ({catalog.name_of(dst_map)})，直接前往目标平台 ({_to_pid_raw})")
        else:
            route, adj = build_cross_map_route(catalog, src_map, dst_map)
            if not route or route[-1] != dst_map:
                log(f"[寻路][失败] 无法规划从 {src_map}({catalog.name_of(src_map)}) 到 {dst_map}({catalog.name_of(dst_map)}) 的跨图传送门路径")
                return 3
            route_desc = " -> ".join(f"{m}({catalog.name_of(m)})" for m in route)
            log(f"[寻路] 规划完成（共 {len(route) - 1} 跳）：{route_desc}")

        cap = RemoteScreenCapture(raw_src, log=log)
        runner = VictoriaTourRunner(
            catalog=catalog,
            cap=cap,
            driver=driver,
            tour_maps=route,
            mem_obs=None,
            feet_offset=feet_offset,
            x_offset=x_offset,
            preview=preview,
            log=log,
            jsonl_path=jsonl_path,
            max_seconds=float(args.seconds if args.seconds and args.seconds > 0 else 600.0),
            player_model=_player_model or None,
            final_target_pid=final_target_pid,
            final_target_top=final_target_top,
            allow_in_map_portal=allow_in_map_portal,
        )
        runner._adj_all = adj
        runner._targets_all = [dst_map]
        pub = _NavTelemetryPublisher(cfg, runner, dst_map, log=log).start()
        try:
            res = runner.run()
        finally:
            pub.stop()
        visited = res.get("visited_maps") or []
        arrived = bool(visited and int(visited[-1]) == dst_map)
        if final_target_pid is not None or final_target_top:
            arrived = arrived and bool(getattr(runner, "final_arrived", False))
            res["final_target_pid"] = getattr(runner, "_final_resolved_pid", final_target_pid)
            res["final_arrived"] = bool(getattr(runner, "final_arrived", False))
        res["arrived_destination"] = arrived
        res["destination_map"] = dst_map
        log("[寻路][汇总] " + json.dumps(res, ensure_ascii=False))
        return 0 if arrived else 1
    finally:
        try:
            driver.release_all_keys()
        except Exception:
            pass
        try:
            serial_raw.close()
        except Exception:
            pass
        raw_src.close()
        log_fp.close()


if __name__ == "__main__":
    raise SystemExit(main())
