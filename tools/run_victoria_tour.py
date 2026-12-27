"""tools/run_victoria_tour.py - 双机纯视觉金银岛巡游器 + 旁路只读内存真值审计。

硬红线（严格遵守 AGENTS.md / SKILL.md）：
1. **生产寻路 100% 纯视觉**：决策/寻路/定位/切图仅依赖 UVC 帧、MinimapTracker、
   MinimapLocator、PlatformGraph、PathFSM、ClimbSession、标题 OCR / WZ Canvas 匹配；
2. **内存真值仅做旁路审计**：后台守护线程 10Hz 轮询 `http://192.168.0.103:24950/state`，
   只记录 JSONL 与控制台对照误差统计，**绝不回灌**给状态机、规划器或切图判定；
3. **强制验收参数**：`enable_teleport=False`、`teleport_distance=0.0`、
   `movement_speed_percent=100`、`jump_power_percent=100`；
4. **40Hz 非阻塞控制环**：主循环 tick 内零 `time.sleep`；全程 `try ... finally: release_all_keys()`；
5. **默认 `--preview`**：开启旁观小窗（AGENTS.md §2.9）。

用法：
  .venv\\Scripts\\python.exe tools\\run_victoria_tour.py --preset smoke --preview
  .venv\\Scripts\\python.exe tools\\run_victoria_tour.py --all --preview --seconds 1800
  .venv\\Scripts\\python.exe tools\\run_victoria_tour.py --maps 104000000,104010000,104010001,104000000 --preview
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import statistics
import sys
import threading
import time
import urllib.request
from collections import deque
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
_WZ_ROOT = os.path.join(ROOT, "wz_python_tool")
if _WZ_ROOT not in sys.path:
    sys.path.insert(0, _WZ_ROOT)

import cv2
import numpy as np

try:
    cv2.setNumThreads(1)
except Exception:
    pass

from src.core.key_scheduler import KeyScheduler
from src.engine.path_fsm import PathFSM
from src.engine.platform_graph import PlatformGraph, PlatformGraphBuilder
from src.engine.rope_climber import RopeClimber
from src.engine.rope_sensor import RopeSensor
from src.net.frame_source import RemoteScreenCapture, UvcFrameSource, detect_game_client_rect
from src.net.serial_hid import SerialHidSink
from src.vision.minimap_locator import MinimapLocator, configure_foot_offset
from src.vision.tracker import MinimapTracker
from src.vision.wz_map_reader import WzMapReader
from tools.run_grind import detect_map_id

DEFAULT_BEIDOU_MAP_DIR = r"C:\Users\admin\Desktop\TLZ\BeiDou_Shapes_v4_Release\BeiDou-Client\Data\Map"
DEFAULT_MEM_URL = "http://192.168.0.103:24950/state"
DEFAULT_HOME_MAP = 104000000
DEFAULT_FEET_OFFSET = 58.0
DEFAULT_X_OFFSET = -10.0
DEFAULT_PLAYER_MODEL = os.path.join(ROOT, "assets", "players", "admin", "best.onnx")
FIVE_TOWNS_ORDER = (104000000, 100000000, 101000000, 102000000, 103000000, 104000000)


class _PlayerAnchorWorker:
    """后台 8Hz 运行 Admin 专用 `best.onnx`，为 `RopeSensor` 提供纯视觉 `player_anchor`。"""

    def __init__(self, frame_fn, model_path: str = DEFAULT_PLAYER_MODEL, hz: float = 8.0, log=print) -> None:
        self.frame_fn = frame_fn
        self.model_path = model_path
        self.interval = 1.0 / max(1.0, float(hz))
        self.log = log
        self._stop = threading.Event()
        self._th: Optional[threading.Thread] = None
        self._snap: Any = None
        self._det: Any = None
        self.hits = 0

    def start(self) -> "_PlayerAnchorWorker":
        if not self.model_path or not os.path.isfile(self.model_path):
            self.log(f"[人物YOLO] 未找到模型 {self.model_path}，跳过")
            return self
        try:
            from src.vision.yolo_detector import YoloDetector
            self._det = YoloDetector(
                self.model_path,
                imgsz=640,
                conf=0.45,
                device="cpu",
                player_class_names=["player", "hero"],
                player_conf=0.45,
            )
            self.log(f"[人物YOLO] 已加载 {os.path.basename(self.model_path)} provider={self._det.provider}")
        except Exception as exc:
            self.log(f"[人物YOLO] 加载失败（降级无锚点）：{exc}")
            return self
        self._stop.clear()
        self._th = threading.Thread(target=self._run, name="admin-yolo", daemon=True)
        self._th.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._th is not None and self._th.is_alive():
            self._th.join(timeout=1.5)

    def snapshot(self) -> Any:
        return self._snap

    def _run(self) -> None:
        from types import SimpleNamespace
        while not self._stop.is_set():
            t0 = time.perf_counter()
            frame = self.frame_fn()
            if frame is not None and self._det is not None:
                try:
                    _mobs, players = self._det.detect_split(frame)
                    best = None
                    for d in (players or ()):
                        sc = float(getattr(d, "score", getattr(d, "conf", 0.0)) or 0.0)
                        if best is None or sc > best[0]:
                            best = (sc, d)
                    if best is not None:
                        d = best[1]
                        center = getattr(d, "center", None)
                        if center is not None and len(center) >= 2:
                            cx, cy = float(center[0]), float(center[1])
                        else:
                            bx, by, bw, bh = getattr(d, "bbox", (0.0, 0.0, 0.0, 0.0))
                            cx, cy = float(bx) + float(bw) * 0.5, float(by) + float(bh) * 0.5
                        self._snap = SimpleNamespace(player_anchor=(cx, cy), ts=time.perf_counter(), player_score=best[0])
                        self.hits += 1
                except Exception:
                    pass
            dt = self.interval - (time.perf_counter() - t0)
            if dt > 0:
                self._stop.wait(dt)


# ---------------------------------------------------------------------------
#  旁路只读内存真值采集器（仅写日志与误差统计，严禁参与任何控制/规划决策）
# ---------------------------------------------------------------------------
class _MemoryAuditObserver:
    """10Hz 守护线程只读拉取北斗内存代理 `/state`，断连/超时静默降级。"""

    def __init__(self, url: str, hz: float = 10.0) -> None:
        self.url = str(url or "").strip()
        self.interval = 1.0 / max(1.0, float(hz))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.latest: Optional[Dict[str, Any]] = None
        self.latest_ts: float = 0.0
        self.errors: int = 0

    def start(self) -> "_MemoryAuditObserver":
        if not self.url:
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mem-audit", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _run(self) -> None:
        while not self._stop.is_set():
            t0 = time.perf_counter()
            try:
                with urllib.request.urlopen(self.url, timeout=0.6) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                if isinstance(data, dict):
                    self.latest = data
                    self.latest_ts = time.perf_counter()
            except Exception:
                self.errors += 1
            dt = self.interval - (time.perf_counter() - t0)
            if dt > 0:
                self._stop.wait(dt)


# ---------------------------------------------------------------------------
#  纯视觉拓扑与跨图闭环路线规划（按 (map_id, platform_id) 建图，100% 离线/纯视觉）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PortalHop:
    src_map: int
    dst_map: int
    portal_name: str
    target_portal_name: str
    portal_x: float
    portal_y: float
    src_pid: int
    dst_pid: int


class BeiDouMapCatalog:
    """惰性加载北斗 WZ 地图，缓存 `map_dict` / `PlatformGraph` / `canvas_gray` 与传送门索引。"""

    def __init__(self, map_dir: str, log=print) -> None:
        self.map_dir = map_dir
        self.log = log
        self.reader = WzMapReader(map_dir, iv_hex="4D23C72B", parser_root=_WZ_ROOT)
        self._map_dicts: Dict[int, Dict[str, Any]] = {}
        self._graphs: Dict[int, PlatformGraph] = {}
        self._canvases: Dict[int, np.ndarray] = {}
        self._canvases_blk: Dict[int, np.ndarray] = {}
        self._canvases_bgr: Dict[int, np.ndarray] = {}
        self._names: Dict[int, str] = {}
        idx_path = os.path.join(ROOT, "assets", "map_name_index.json")
        if os.path.isfile(idx_path):
            try:
                raw_idx = json.load(open(idx_path, encoding="utf-8-sig"))
                for name, mid in raw_idx.items():
                    self._names.setdefault(int(mid), str(name))
            except Exception:
                pass

    def name_of(self, map_id: int) -> str:
        return self._names.get(int(map_id), str(map_id))

    def load_dict(self, map_id: int) -> Dict[str, Any]:
        mid = int(map_id)
        if mid not in self._map_dicts:
            self._map_dicts[mid] = self.reader.load_map(mid)
        return self._map_dicts[mid]

    def load_graph(self, map_id: int) -> PlatformGraph:
        mid = int(map_id)
        if mid not in self._graphs:
            md = self.load_dict(mid)
            self._graphs[mid] = PlatformGraphBuilder.build_from_map_dict(
                md,
                merge_short_platforms=True,
                enable_teleport=False,
                movement_speed_percent=100,
                jump_power_percent=100,
            )
        return self._graphs[mid]

    def canvas_gray(self, map_id: int) -> Optional[np.ndarray]:
        mid = int(map_id)
        if mid in self._canvases:
            return self._canvases[mid]
        md = self.load_dict(mid)
        mm = md.get("miniMap") or {}
        c_b64 = mm.get("canvas")
        if not c_b64:
            return None
        try:
            g = self.load_graph(mid).get_minimap_canvas_gray()
            if g is not None:
                self._canvases[mid] = g
                return g
        except Exception:
            pass
        try:
            raw = base64.b64decode(str(c_b64).split(",", 1)[-1])
            dec = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE)
            if dec is not None:
                self._canvases[mid] = dec
                return dec
        except Exception:
            pass
        return None

    def canvas_gray_black(self, map_id: int) -> Optional[np.ndarray]:
        """返回将透明通道合到纯黑（0）底上的小地图灰度图，适配黑森林/蚂蚁洞等暗底半透明图。"""
        mid = int(map_id)
        if mid in self._canvases_blk:
            return self._canvases_blk[mid]
        md = self.load_dict(mid)
        mm = md.get("miniMap") or {}
        c_b64 = mm.get("canvas")
        if not c_b64:
            return None
        try:
            raw = base64.b64decode(str(c_b64).split(",", 1)[-1])
            dec = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
            if dec is None or dec.size == 0:
                return None
            if dec.ndim == 3 and dec.shape[2] == 4:
                alpha = dec[:, :, 3:4].astype(np.float32) / 255.0
                comp = np.clip(dec[:, :, :3].astype(np.float32) * alpha, 0, 255).astype(np.uint8)
                g_blk = cv2.cvtColor(comp, cv2.COLOR_BGR2GRAY)
            elif dec.ndim == 3:
                g_blk = cv2.cvtColor(dec[:, :, :3], cv2.COLOR_BGR2GRAY)
            else:
                g_blk = dec.astype(np.uint8, copy=False)
            g_blk = np.ascontiguousarray(g_blk)
            self._canvases_blk[mid] = g_blk
            return g_blk
        except Exception:
            return None

    def canvas_bgr(self, map_id: int) -> Optional[np.ndarray]:
        mid = int(map_id)
        if mid in self._canvases_bgr:
            return self._canvases_bgr[mid]
        md = self.load_dict(mid)
        mm = md.get("miniMap") or {}
        c_b64 = mm.get("canvas")
        if not c_b64:
            return None
        try:
            raw = base64.b64decode(str(c_b64).split(",", 1)[-1])
            dec = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
            if dec is not None:
                self._canvases_bgr[mid] = dec
                return dec
        except Exception:
            pass
        return None

    def has_minimap(self, map_id: int) -> bool:
        md = self.load_dict(map_id)
        mm = md.get("miniMap") or {}
        return bool(mm.get("canvas") and int(mm.get("canvasWidth", 0) or 0) > 0)

    @staticmethod
    def platform_for_point(graph: PlatformGraph, px: float, py: float) -> Optional[int]:
        best: Optional[Tuple[float, int]] = None
        for nd in graph.nodes.values():
            if nd.x_min - 25.0 <= px <= nd.x_max + 25.0:
                sx = max(float(nd.x_min), min(float(nd.x_max), float(px)))
                dy = abs(float(nd.surface_y_at(sx)) - float(py))
                cand = (dy, int(nd.id))
                if best is None or cand[0] < best[0]:
                    best = cand
        return None if best is None else best[1]

    def portals_between(self, src_map: int, dst_map: int) -> List[PortalHop]:
        src_md = self.load_dict(src_map)
        dst_md = self.load_dict(dst_map)
        src_g = self.load_graph(src_map)
        dst_g = self.load_graph(dst_map)
        out: List[PortalHop] = []
        for p in (src_md.get("portals") or []):
            pt = int(p.get("pt", p.get("portalType", -1)) or -1)
            tm = int(p.get("tm", p.get("toMap", 999999999)) or 999999999)
            if pt not in (1, 2) or tm != int(dst_map):
                continue
            px, py = float(p.get("x", 0)), float(p.get("y", 0))
            sp = self.platform_for_point(src_g, px, py)
            if sp is None:
                continue
            tn = str(p.get("tn", p.get("toName", "")) or "")
            tp = next((q for q in (dst_md.get("portals") or []) if str(q.get("pn", "") or "") == tn), None)
            if tp is None:
                tp = next(
                    (q for q in (dst_md.get("portals") or [])
                     if int(q.get("tm", 999999999) or 999999999) == int(src_map)),
                    None,
                )
            dp = 1
            if tp is not None:
                found_dp = self.platform_for_point(dst_g, float(tp.get("x", 0)), float(tp.get("y", 0)))
                if found_dp is not None:
                    dp = found_dp
            out.append(PortalHop(
                src_map=int(src_map),
                dst_map=int(dst_map),
                portal_name=str(p.get("pn", "") or ""),
                target_portal_name=tn,
                portal_x=px,
                portal_y=py,
                src_pid=int(sp),
                dst_pid=int(dp),
            ))
        return out


def build_portal_adjacency(catalog: BeiDouMapCatalog, allowed_maps: Sequence[int]) -> Dict[int, List[PortalHop]]:
    allowed = set(int(m) for m in allowed_maps)
    adj: Dict[int, List[PortalHop]] = {m: [] for m in allowed}
    for m in sorted(allowed):
        md = catalog.load_dict(m)
        seen_dst = set()
        for p in (md.get("portals") or []):
            pt = int(p.get("pt", p.get("portalType", -1)) or -1)
            tm = int(p.get("tm", p.get("toMap", 999999999)) or 999999999)
            if pt in (1, 2) and tm in allowed and tm != m and (m, tm, p.get("pn")) not in seen_dst:
                seen_dst.add((m, tm, p.get("pn")))
                for h in catalog.portals_between(m, tm):
                    if h.portal_name == str(p.get("pn", "") or ""):
                        adj[m].append(h)
                        break
    return adj


def discover_victoria_scc(catalog: BeiDouMapCatalog, start_map: int = DEFAULT_HOME_MAP) -> Tuple[List[int], Dict[int, List[PortalHop]]]:
    """发现从 `start_map` 出发、带小地图且按 `(map, platform)` 强连通可回 `start_map` 的全部金银岛地图。"""
    q = deque([int(start_map)])
    seen = {int(start_map)}
    while q:
        m = q.popleft()
        md = catalog.load_dict(m)
        for p in (md.get("portals") or []):
            pt = int(p.get("pt", -1) or -1)
            tm = int(p.get("tm", 999999999) or 999999999)
            if pt in (1, 2) and 100000000 <= tm <= 109999999 and tm != m and tm not in seen:
                seen.add(tm)
                q.append(tm)
    mm_maps = sorted(m for m in seen if catalog.has_minimap(m))
    # 平台级可达图
    adj_state: Dict[Tuple[int, int], set] = {}
    hop_adj = build_portal_adjacency(catalog, mm_maps)
    for m in mm_maps:
        g = catalog.load_graph(m)
        for u, es in g.edges.items():
            for e in es:
                adj_state.setdefault((m, int(u)), set()).add((m, int(e.to_id)))
        for h in hop_adj.get(m, ()):
            adj_state.setdefault((h.src_map, h.src_pid), set()).add((h.dst_map, h.dst_pid))

    # 以 start_map 的主底层平台集合为起点（覆盖明珠港所有可站立出入口平台）
    start_pids = sorted({h.src_pid for h in hop_adj.get(int(start_map), ())}) or [4]
    start_state = (int(start_map), start_pids[0])
    fwd = {start_state}
    qs = deque([start_state])
    while qs:
        u = qs.popleft()
        for v in adj_state.get(u, ()):
            if v not in fwd:
                fwd.add(v)
                qs.append(v)

    rev_state: Dict[Tuple[int, int], set] = {}
    for u, vs in adj_state.items():
        for v in vs:
            rev_state.setdefault(v, set()).add(u)
    bwd = {start_state}
    qs = deque([start_state])
    while qs:
        u = qs.popleft()
        for v in rev_state.get(u, ()):
            if v not in bwd:
                bwd.add(v)
                qs.append(v)

    scc_maps = sorted({m for m, _ in (fwd & bwd)})
    return scc_maps, build_portal_adjacency(catalog, scc_maps)


def shortest_map_route(adj: Dict[int, List[PortalHop]], src: int, dst: int) -> List[int]:
    if src == dst:
        return [src]
    q = deque([[int(src)]])
    seen = {int(src)}
    while q:
        path = q.popleft()
        cur = path[-1]
        for h in adj.get(cur, ()):
            nxt = h.dst_map
            if nxt in seen:
                continue
            np_path = path + [nxt]
            if nxt == int(dst):
                return np_path
            seen.add(nxt)
            q.append(np_path)
    return []


def build_tour_sequence(
    adj: Dict[int, List[PortalHop]],
    start_map: int,
    targets: Sequence[int],
    return_home: bool = True,
    catalog: Optional[BeiDouMapCatalog] = None,
    start_pid: Optional[int] = None,
    home_map: Optional[int] = None,
) -> List[int]:
    """贪心最近邻构造闭环地图序列（`route[0] == start_map`, `route[-1] == target_home`）。

    当传入 `catalog` 时，升级为 `(map_id, platform_id)` 状态级 BFS：
    仅允许经平台级可达的同图路径切换传送门，彻底规避单向下行地形（如 `105040000 P31→P42`）。
    """
    target_home = int(home_map) if home_map is not None else int(start_map)
    unvisited = set(int(m) for m in targets) - {int(start_map)}
    if catalog is None:
        cur = int(start_map)
        route = [cur]
        while unvisited:
            q = deque([[cur]])
            seen = {cur}
            chosen = None
            while q:
                path = q.popleft()
                u = path[-1]
                if u in unvisited:
                    chosen = path
                    break
                for h in adj.get(u, ()):
                    if h.dst_map not in seen:
                        seen.add(h.dst_map)
                        q.append(path + [h.dst_map])
            if chosen is None:
                break
            route.extend(chosen[1:])
            for m in chosen[1:]:
                unvisited.discard(m)
            cur = route[-1]
        if return_home and cur != target_home:
            back = shortest_map_route(adj, cur, target_home)
            if len(back) >= 2:
                route.extend(back[1:])
        return route

    reach_cache: Dict[Tuple[int, int], set] = {}

    def _reachable_pids(m: int, pid: int) -> set:
        key = (int(m), int(pid))
        cached = reach_cache.get(key)
        if cached is not None:
            return cached
        vis = {int(pid)}
        try:
            g = catalog.load_graph(int(m))
            edges_map = g.edges
            qq = deque([int(pid)])
            while qq:
                u = qq.popleft()
                for e in edges_map.get(u, ()):
                    v = int(e.to_id)
                    if v not in vis:
                        vis.add(v)
                        qq.append(v)
        except Exception:
            pass
        reach_cache[key] = vis
        return vis

    def _state_bfs(cur_state: Tuple[int, Optional[int]], goal_fn) -> Optional[List[Tuple[int, int]]]:
        q = deque([[(int(cur_state[0]), cur_state[1])]])
        seen = {(int(cur_state[0]), cur_state[1])}
        while q:
            path = q.popleft()
            u_map, u_pid = path[-1]
            if len(path) >= 2 and goal_fn(u_map, u_pid):
                return [(int(m), None if p is None else int(p)) for m, p in path]
            allowed = None if u_pid is None else _reachable_pids(u_map, u_pid)
            for h in adj.get(u_map, ()):
                if allowed is not None and int(h.src_pid) not in allowed:
                    continue
                nxt = (int(h.dst_map), int(h.dst_pid))
                if nxt in seen:
                    continue
                seen.add(nxt)
                q.append(path + [nxt])
        return None

    cur_state: Tuple[int, Optional[int]] = (
        int(start_map),
        None if start_pid is None else int(start_pid),
    )
    route = [int(start_map)]
    while unvisited:
        chosen = _state_bfs(cur_state, lambda m, _p: m in unvisited)
        if chosen is None:
            break
        for m, _p in chosen[1:]:
            route.append(m)
            unvisited.discard(m)
        cur_state = chosen[-1]
    if return_home and cur_state[0] != target_home:
        back = _state_bfs(cur_state, lambda m, _p: m == target_home)
        if back is not None and len(back) >= 2:
            route.extend(m for m, _p in back[1:])
    return route


def build_five_towns_route(adj: Dict[int, List[PortalHop]], start_map: int = DEFAULT_HOME_MAP) -> List[int]:
    """生成 明珠港→射手村→魔法密林→勇士部落→废弃都市→明珠港 的最短邻接闭环。"""
    waypoints = list(FIVE_TOWNS_ORDER)
    if int(start_map) != waypoints[0]:
        waypoints = [int(start_map)] + [m for m in waypoints if m != int(start_map)]
        if waypoints[-1] != DEFAULT_HOME_MAP:
            waypoints.append(DEFAULT_HOME_MAP)
    route = [waypoints[0]]
    for i in range(len(waypoints) - 1):
        seg = shortest_map_route(adj, waypoints[i], waypoints[i + 1])
        if len(seg) >= 2:
            route.extend(seg[1:])
    return route


def replan_tour_from_start(
    adj: Dict[int, List[PortalHop]],
    actual_start: int,
    planned_targets: Sequence[int],
    return_home: bool = True,
    catalog: Optional[BeiDouMapCatalog] = None,
    prefer_exit: Optional[int] = None,
    start_pid: Optional[int] = None,
) -> List[int]:
    """启动校验发现当前地图与预设起点不同时，按邻接图重算合法闭环。

    若 `actual_start` 不在 `adj`（例如误入隐藏图 `104010002` 海岸打猎场），且提供了
    `catalog`，自动查其出图传送门接回 `prefer_exit` 或任意 `adj` 地图后再续接闭环。
    """
    start = int(actual_start)
    targets = [int(m) for m in planned_targets]
    prefix: List[int] = []
    if start not in adj and catalog is not None:
        try:
            md = catalog.load_dict(start)
            exits = [
                int(p.get("tm", 999999999) or 999999999)
                for p in (md.get("portals") or [])
                if int(p.get("pt", -1) or -1) in (1, 2)
            ]
            exit_map = None
            if prefer_exit is not None and int(prefer_exit) in exits and int(prefer_exit) in adj:
                exit_map = int(prefer_exit)
            else:
                exit_map = next((m for m in exits if m in adj), None)
            if exit_map is not None:
                prefix = [start]
                start = exit_map
        except Exception:
            pass
    if not targets:
        return [*prefix, start]
    home = DEFAULT_HOME_MAP if return_home and DEFAULT_HOME_MAP in adj else start
    eff_start_pid = start_pid if not prefix else None
    seq = build_tour_sequence(
        adj,
        start,
        list(dict.fromkeys([*targets, *([home] if return_home else [])])),
        return_home=return_home,
        catalog=catalog,
        start_pid=eff_start_pid,
        home_map=home,
    )
    return [*prefix, *seq]


def build_smoke_maps(catalog: BeiDouMapCatalog, start_map: int = DEFAULT_HOME_MAP) -> List[int]:
    """围绕明珠港 `104000000` 按 BFS 选取最近 4~5 张带小地图强连通地图。"""
    scc, adj = discover_victoria_scc(catalog, start_map)
    if start_map not in adj:
        return [start_map]
    picked = [int(start_map)]
    seen = {int(start_map)}
    q = deque([int(start_map)])
    while q and len(picked) < 4:
        u = q.popleft()
        for h in adj.get(u, ()):
            v = int(h.dst_map)
            if v not in seen:
                seen.add(v)
                picked.append(v)
                q.append(v)
                if len(picked) >= 4:
                    break
    return picked


# ---------------------------------------------------------------------------
#  纯视觉切图检测（优先目标图小地图 Canvas 模板匹配，其次标题 OCR）
# ---------------------------------------------------------------------------
def _refine_player_dot_by_canvas_diff(
    frame: np.ndarray,
    inner_box: Tuple[int, int, int, int],
    offset: Tuple[float, float],
    canvas_bgr: np.ndarray,
    exclude_pts: Sequence[Tuple[float, float]] = (),
    exclude_radius: float = 4.5,
    prev_xy: Optional[Tuple[float, float]] = None,
) -> Optional[Tuple[float, float]]:
    """用对齐后的干净 WZ 小地图画布差分提取真实前景黄点（剔除路牌/屋顶等静态黄纹理）。

    靠近 NPC 的前景黄点（如角色走到 NPC 身旁）不再硬丢弃：
    1. 若 `prev_xy` 邻近（≤12px）仅命中近 NPC 候选而无干净候选，优先沿用连续轨迹；
    2. 否则优先干净候选；
    3. 若全图无干净候选，再兜底高亮度（median V≥235 优先）的近 NPC 前景黄点，避免退回静态黄树。
    """
    try:
        bx, by, bw, bh = (int(inner_box[0]), int(inner_box[1]), int(inner_box[2]), int(inner_box[3]))
    except (TypeError, ValueError, IndexError):
        return None
    if bw <= 0 or bh <= 0 or frame is None or canvas_bgr is None:
        return None
    if by < 0 or bx < 0 or by + bh > frame.shape[0] or bx + bw > frame.shape[1]:
        return None
    roi = frame[by:by + bh, bx:bx + bw]
    ox, oy = int(round(float(offset[0]))), int(round(float(offset[1])))
    cx0, cy0 = max(0, ox), max(0, oy)
    rx0, ry0 = max(0, -ox), max(0, -oy)
    w_ov = min(int(canvas_bgr.shape[1]) - cx0, bw - rx0)
    h_ov = min(int(canvas_bgr.shape[0]) - cy0, bh - ry0)
    if w_ov < 8 or h_ov < 8:
        return None
    c_ov = canvas_bgr[cy0:cy0 + h_ov, cx0:cx0 + w_ov]
    r_ov = roi[ry0:ry0 + h_ov, rx0:rx0 + w_ov]
    diff = np.abs(r_ov.astype(np.int16) - c_ov.astype(np.int16)).max(axis=2)
    rhsv = cv2.cvtColor(r_ov, cv2.COLOR_BGR2HSV)
    chsv = cv2.cvtColor(c_ov, cv2.COLOR_BGR2HSV)
    y_live = (
        (rhsv[:, :, 0] >= 22) & (rhsv[:, :, 0] <= 38)
        & (rhsv[:, :, 1] >= 120) & (rhsv[:, :, 2] >= 200)
    )
    changed = (diff >= 55) | (chsv[:, :, 2] < 160) | (chsv[:, :, 1] < 100)
    fg = (y_live & changed).astype(np.uint8) * 255
    n, lbl, stats, cents = cv2.connectedComponentsWithStats(fg, connectivity=8)
    clean_cands: List[Tuple[float, float, Tuple[float, float]]] = []
    near_npc_cands: List[Tuple[float, float, Tuple[float, float]]] = []
    r2 = float(exclude_radius) ** 2
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if not (4 <= int(w) <= 9 and 4 <= int(h) <= 9 and 10 <= int(area) <= 45):
            continue
        cx = float(cents[i][0]) + float(rx0)
        cy = float(cents[i][1]) + float(ry0)
        mask_i = lbl == i
        comp_diff = float(diff[mask_i].mean())
        size_fit = max(0.0, 1.0 - abs(float(area) - 22.0) / 22.0)
        sq_fit = 1.0 - abs(float(w - h)) / max(1.0, float(max(w, h)))
        dist_prev = (
            ((cx - float(prev_xy[0])) ** 2 + (cy - float(prev_xy[1])) ** 2) ** 0.5
            if prev_xy is not None
            else float("inf")
        )
        cont = (2.0 * max(0.0, 1.0 - dist_prev / 18.0)) if prev_xy is not None else 0.0
        sc = comp_diff * 0.02 + size_fit * 1.0 + sq_fit * 0.5 + cont
        is_near_npc = bool(
            exclude_pts
            and any((cx - float(ex)) ** 2 + (cy - float(ey)) ** 2 <= r2 for ex, ey in exclude_pts)
        )
        if is_near_npc:
            if float(np.median(rhsv[:, :, 2][mask_i])) >= 235.0:
                sc += 0.5
            near_npc_cands.append((sc, dist_prev, (cx, cy)))
        else:
            clean_cands.append((sc, dist_prev, (cx, cy)))
    if prev_xy is not None:
        near_cont = [c for c in near_npc_cands if c[1] <= 12.0]
        clean_cont = [c for c in clean_cands if c[1] <= 12.0]
        if near_cont and not clean_cont:
            return max(near_cont, key=lambda c: c[0])[2]
    if clean_cands:
        return max(clean_cands, key=lambda c: c[0])[2]
    if near_npc_cands:
        return max(near_npc_cands, key=lambda c: c[0])[2]
    return None


def _match_expected_canvas(frame_bgr: np.ndarray, expected_gray: Optional[np.ndarray]) -> float:
    if frame_bgr is None or expected_gray is None or expected_gray.size == 0:
        return 0.0
    roi = frame_bgr[0:min(frame_bgr.shape[0], 340), 0:min(frame_bgr.shape[1], 450)]
    if roi.size == 0:
        return 0.0
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    eh, ew = expected_gray.shape[:2]
    best = 0.0
    # 1. 仅使用实际小地图内框匹配（无框时才回退默认 ROI），杜绝全 ROI 误匹配不同高度地图
    tr = MinimapTracker()
    tr.set_expected_canvas_image(expected_gray)
    mm_box = tr.find_minimap_inner_box(roi)
    if mm_box is not None:
        cands = [mm_box]
    else:
        cands = []
        if eh >= 40 and ew >= 80:
            vh = min(eh, gray.shape[0] - 72)
            vw = min(ew, 209, gray.shape[1] - 7)
            if vh >= 24 and vw >= 48:
                cands.append((7, 72, vw, vh))
    for bx, by, bw, bh in cands:
        sub = gray[by:by + bh, bx:bx + bw]
        sub_h, sub_w = sub.shape[:2]
        if sub_h < 24 or sub_w < 24:
            continue
        # 尺寸一致性门控：
        # 1) 小地图内框绝不能明显大于目标画布（如 104000400 100×106 不能误配 112×208 视口）
        if sub_w > ew + 6 or sub_h > eh + 6:
            continue
        # 与 MinimapTracker.detect() 一致：外框多出 <=6px 描边时居中裁除，避免整体偏移拉低 NCC
        if ew < sub_w <= ew + 6:
            trim_x = (sub_w - ew) // 2
            sub = sub[:, trim_x:trim_x + ew]
            sub_w = ew
        if eh < sub_h <= eh + 6:
            trim_y = (sub_h - eh) // 2
            sub = sub[trim_y:trim_y + eh, :]
            sub_h = eh
        # 2) 游戏未钳制视口尺寸（未滚动轴）时要求接近同高/同宽；
        #    已钳制（2D 滚动小地图，如三叉路 172×325 在 112×208 视口中滚动；
        #    怀旧服 Unity 端垂直滚动视口约 86~92px，如通天塔 91×198 裁为 91×88）
        #    允许 sub < expected，仅在 sub_h < 84 时拒绝高度不匹配。
        if sub_h < 84 and abs(sub_h - eh) > 10:
            continue
        if (sub_w < 200 or sub_w > 212) and abs(sub_w - ew) > 12:
            continue
        if eh >= sub_h and ew >= sub_w:
            # 窄竖卷轴地图（如通天塔 2~20 层 43~46x103~171）：剥离上下亮白描边并对 expected_gray
            # 做垂直 24px 填充，适配 Unity 顶部留白（offset_y < 0），避免真实楼层得分跌破 0.50 导致误切。
            _eg_use = expected_gray
            _sub_use = sub
            if ew < 140 and eh > sub_h:
                _row_m = _sub_use.mean(axis=1)
                _t0, _b0 = 0, _sub_use.shape[0]
                while _t0 < _b0 - 40 and float(_row_m[_t0]) >= 180.0:
                    _t0 += 1
                while _b0 > _t0 + 40 and float(_row_m[_b0 - 1]) >= 180.0:
                    _b0 -= 1
                if (_b0 - _t0) >= 40:
                    _sub_use = _sub_use[_t0:_b0, :]
                _eg_use = cv2.copyMakeBorder(
                    expected_gray, 24, 24, 0, 0, cv2.BORDER_CONSTANT, value=0
                )
            res = cv2.matchTemplate(_eg_use, _sub_use, cv2.TM_CCOEFF_NORMED)
            sc = float(cv2.minMaxLoc(res)[1])
            if sc < 0.80:
                eg = cv2.magnitude(
                    cv2.Sobel(_eg_use, cv2.CV_32F, 1, 0, ksize=3),
                    cv2.Sobel(_eg_use, cv2.CV_32F, 0, 1, ksize=3),
                )
                sg = cv2.magnitude(
                    cv2.Sobel(_sub_use, cv2.CV_32F, 1, 0, ksize=3),
                    cv2.Sobel(_sub_use, cv2.CV_32F, 0, 1, ksize=3),
                )
                sc_s = float(cv2.minMaxLoc(cv2.matchTemplate(eg, sg, cv2.TM_CCOEFF_NORMED))[1])
                sc = max(sc, sc_s)
        else:
            mh, mw = min(eh, sub_h), min(ew, sub_w)
            res = cv2.matchTemplate(expected_gray[:mh, :mw], sub[:mh, :mw], cv2.TM_CCOEFF_NORMED)
            sc = float(cv2.minMaxLoc(res)[1])
            if sc < 0.80:
                eg = cv2.magnitude(
                    cv2.Sobel(expected_gray[:mh, :mw], cv2.CV_32F, 1, 0, ksize=3),
                    cv2.Sobel(expected_gray[:mh, :mw], cv2.CV_32F, 0, 1, ksize=3),
                )
                sg = cv2.magnitude(
                    cv2.Sobel(sub[:mh, :mw], cv2.CV_32F, 1, 0, ksize=3),
                    cv2.Sobel(sub[:mh, :mw], cv2.CV_32F, 0, 1, ksize=3),
                )
                sc_s = float(cv2.minMaxLoc(cv2.matchTemplate(eg, sg, cv2.TM_CCOEFF_NORMED))[1])
                sc = max(sc, sc_s)
        if sc > best:
            best = sc
    # 窄地图（ew < 120，如 100000006 54x74、第1~3军营 59x129）被客户端居中绘入留白外框中，
    # 允许在 [2..120+ew] x [55..145+eh] 内直接搜索模板（若检测到 mm_box 仍校验高度一致性）。
    if ew < 120 and eh >= 40 and best < 0.80:
        _h_ok = (mm_box is None) or (abs(int(mm_box[3]) - eh) <= 10) or (int(mm_box[3]) >= 105)
        sx0, sy0 = 2, 55
        sx1 = min(gray.shape[1], 120 + ew)
        sy1 = min(gray.shape[0], 145 + eh)
        if _h_ok and (sx1 - sx0) >= ew and (sy1 - sy0) >= eh:
            search = gray[sy0:sy1, sx0:sx1]
            sc_n = float(cv2.minMaxLoc(cv2.matchTemplate(search, expected_gray, cv2.TM_CCOEFF_NORMED))[1])
            if sc_n < 0.80 and ew >= 60:
                eg = cv2.magnitude(
                    cv2.Sobel(expected_gray, cv2.CV_32F, 1, 0, ksize=3),
                    cv2.Sobel(expected_gray, cv2.CV_32F, 0, 1, ksize=3),
                )
                sg = cv2.magnitude(
                    cv2.Sobel(search, cv2.CV_32F, 1, 0, ksize=3),
                    cv2.Sobel(search, cv2.CV_32F, 0, 1, ksize=3),
                )
                sc_n = max(sc_n, float(cv2.minMaxLoc(cv2.matchTemplate(sg, eg, cv2.TM_CCOEFF_NORMED))[1]))
            if sc_n > best:
                best = sc_n
    return best


def _get_shared_ocr():
    """缓存单个 RapidOCR 实例，避免每次切图探测都重建模型耗时 ~2s。"""
    global _SHARED_OCR
    if _SHARED_OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _SHARED_OCR = RapidOCR()
    return _SHARED_OCR


_SHARED_OCR = None
_MAP_NAME_INDEX_NORM = None


def _norm_map_name(x: str) -> str:
    import re
    s = x.replace(" ", "").strip()
    # C-428：将紧跟中文字符后的末尾 ASCII 罗马数字按最长优先归一化（如 '火焰之地V' → '火焰之地5'）
    _roman_tail = (
        ("VIII", "8"), ("VII", "7"), ("III", "3"), ("IV", "4"),
        ("IX", "9"), ("VI", "6"), ("II", "2"), ("V", "5"), ("I", "1"),
    )
    m = re.search(r"([\u4e00-\u9fff])(VIII|VII|III|IV|IX|VI|II|V|I)$", s, flags=re.IGNORECASE)
    if m:
        suf = m.group(2).upper()
        for rk, rv in _roman_tail:
            if suf == rk:
                s = s[:m.start(2)] + rv
                break
    table = {"！": "1", "!": "1", "ｌ": "1", "l": "1", "I": "1", "|": "1",
             "】": "1", "]": "1", "』": "1", "」": "1", "｜": "1", "∣": "1", "丨": "1",
             "Ⅰ": "1", "Ⅱ": "2", "Ⅲ": "3", "Ⅳ": "4", "Ⅴ": "5",
             "Ⅵ": "6", "Ⅶ": "7", "Ⅷ": "8", "Ⅸ": "9",
             "ⅰ": "1", "ⅱ": "2", "ⅲ": "3", "ⅳ": "4", "ⅴ": "5",
             "ⅵ": "6", "ⅶ": "7", "ⅷ": "8", "ⅸ": "9",
             "０": "0", "Ｏ": "O"}
    return "".join(table.get(ch, ch) for ch in s).replace(" ", "").strip()


def _resolve_map_id_from_texts(texts: Sequence[str], index_norm: Optional[Dict[str, int]] = None) -> int:
    global _MAP_NAME_INDEX_NORM
    if index_norm is None:
        if _MAP_NAME_INDEX_NORM is None:
            cache = os.path.join(ROOT, "assets", "map_name_index.json")
            idx = json.load(open(cache, encoding="utf-8-sig")) if os.path.isfile(cache) else {}
            _MAP_NAME_INDEX_NORM = {_norm_map_name(k): int(v) for k, v in idx.items()}
        index_norm = _MAP_NAME_INDEX_NORM

    normed = [_norm_map_name(t) for t in texts if t]
    # 1. 精确匹配优先（禁止子串劫持，防止 "明珠港" 截胡 "明珠港郊外"）
    for t in normed:
        if t in index_norm:
            return int(index_norm[t])
    # 2. 全局最优模糊匹配（长度差 <= 1；常规 >= 0.80，len>=4 且唯一最优等长单字误差放宽到 0.75）
    import difflib
    best = (0.0, 0, "")
    second = 0.0
    best_len_eq = False
    best_t_len = 0
    for t in normed:
        if len(t) < 2:
            continue
        for name, mid in index_norm.items():
            if abs(len(name) - len(t)) > 1:
                continue
            ratio = difflib.SequenceMatcher(None, t, name).ratio()
            if ratio > best[0]:
                second = best[0]
                best = (ratio, int(mid), name)
                best_len_eq = (len(name) == len(t))
                best_t_len = len(t)
            elif ratio > second and int(mid) != best[1]:
                second = ratio
    if best[0] >= 0.80 and (best[0] - second) > 0.01:
        return best[1]
    if best[0] >= 0.75 and best_len_eq and best_t_len >= 4 and (best[0] - second) > 0.01:
        return best[1]
    return 0


def _fast_detect_map_id(frame_bgr: np.ndarray, log=None) -> int:
    if frame_bgr is None or frame_bgr.size == 0:
        return 0
    ocr = _get_shared_ocr()
    roi = frame_bgr[14:72, 0:210]
    big = cv2.resize(roi, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    res, _ = ocr(big)
    texts = [t[1].strip() for t in (res or []) if t and t[1]]
    return _resolve_map_id_from_texts(texts)


class _VisualMapChangeProbe:
    """后台线程纯视觉检查是否进入目标地图（不阻塞 40Hz 控制环）。"""

    def __init__(self, frame_fn, catalog: BeiDouMapCatalog, log=print) -> None:
        self.frame_fn = frame_fn
        self.catalog = catalog
        self.log = log
        self._lock = threading.Lock()
        self._want_src: Optional[int] = None
        self._want_dst: Optional[int] = None
        self._want_active = False
        self._result: Optional[Tuple[int, str, float]] = None
        self._stop = threading.Event()
        self._th = threading.Thread(target=self._run, name="map-change-probe", daemon=True)

    def start(self) -> "_VisualMapChangeProbe":
        self._th.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._th.is_alive():
            self._th.join(timeout=1.5)

    def arm(self, src_map: int, dst_map: int) -> None:
        with self._lock:
            self._want_src = int(src_map)
            self._want_dst = int(dst_map)
            self._result = None
            self._want_active = True
            self._confirm_mid = None
            self._confirm_n = 0
            self._gen = int(getattr(self, "_gen", 0)) + 1

    def disarm(self) -> None:
        with self._lock:
            self._want_active = False
            self._result = None
            self._confirm_mid = None
            self._confirm_n = 0
            self._gen = int(getattr(self, "_gen", 0)) + 1

    def poll(self) -> Optional[Tuple[int, str, float]]:
        with self._lock:
            return self._result

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                active = self._want_active
                src = self._want_src
                dst = self._want_dst
                gen = int(getattr(self, "_gen", 0))
            if not active or dst is None:
                self._stop.wait(0.08)
                continue
            frame = self.frame_fn()
            if frame is None:
                self._stop.wait(0.08)
                continue
            try:
                cand_hit = None
                def _best_canvas_score(mid_val: int) -> float:
                    c1 = self.catalog.canvas_gray(mid_val)
                    sc = _match_expected_canvas(frame, c1) if c1 is not None else 0.0
                    c_blk_fn = getattr(self.catalog, "canvas_gray_black", None)
                    c2 = c_blk_fn(mid_val) if callable(c_blk_fn) else None
                    if c2 is not None and (c1 is None or not np.array_equal(c1, c2)):
                        sc = max(sc, _match_expected_canvas(frame, c2))
                    return sc
                has_dst = int(dst) != int(src or -1) and self.catalog.canvas_gray(int(dst)) is not None
                # 切图探测优先走快速小地图画布匹配（避免每次切图白等 ~1.0s RapidOCR）
                if has_dst:
                    d_score = _best_canvas_score(int(dst))
                    s_score = _best_canvas_score(int(src)) if src is not None else 0.0
                    if (
                        (d_score >= 0.80 and d_score >= s_score + 0.18)
                        or (d_score >= 0.72 and d_score >= s_score + 0.35)
                        or (d_score >= 0.90 and d_score >= s_score + 0.18)
                    ):
                        cand_hit = (int(dst), "canvas_match", d_score)
                else:
                    d_score = 0.0
                    s_score = _best_canvas_score(int(src)) if src is not None else 0.0

                # 画布未高置信命中目标图时，再走 OCR 兜底（同时覆盖误入第三张图与自愈复核）
                if cand_hit is None:
                    ocr_mid = _fast_detect_map_id(frame)
                    if ocr_mid and int(ocr_mid) == int(dst) and int(dst) != int(src or -1):
                        c_score = d_score if has_dst else 1.0
                        _min_c = 0.20 if s_score < 0.15 else (0.30 if s_score < 0.30 else 0.40)
                        _min_margin = 0.12 if s_score < 0.30 else 0.18
                        if (
                            (c_score >= _min_c and c_score >= s_score + _min_margin)
                            or (c_score >= 0.75 and c_score >= s_score + 0.05)
                            or (c_score >= 0.45 and c_score >= s_score + 0.12)
                        ):
                            cand_hit = (int(dst), "ocr+canvas", c_score)
                    elif ocr_mid and src is not None and int(ocr_mid) != int(src) and int(ocr_mid) != int(dst):
                        c_score = _best_canvas_score(int(ocr_mid))
                        _min_c = 0.20 if s_score < 0.15 else (0.30 if s_score < 0.30 else 0.40)
                        _min_margin = 0.15 if s_score < 0.30 else 0.20
                        if (
                            (c_score >= _min_c and c_score >= s_score + _min_margin)
                            or (c_score >= 0.75 and c_score >= s_score + 0.05)
                            or (c_score >= 0.45 and c_score >= s_score + 0.14)
                        ):
                            cand_hit = (int(ocr_mid), "ocr_other+canvas", c_score)

                if cand_hit is not None:
                    with self._lock:
                        if not self._want_active or int(getattr(self, "_gen", 0)) != gen:
                            self._confirm_mid = None
                            self._confirm_n = 0
                            continue
                    prev_mid = getattr(self, "_confirm_mid", None)
                    prev_n = int(getattr(self, "_confirm_n", 0) or 0)
                    if prev_mid == cand_hit[0]:
                        prev_n += 1
                    else:
                        prev_mid = cand_hit[0]
                        prev_n = 1
                    self._confirm_mid = prev_mid
                    self._confirm_n = prev_n
                    if prev_n >= 2:
                        self._confirm_mid = None
                        self._confirm_n = 0
                        with self._lock:
                            if self._want_active and int(getattr(self, "_gen", 0)) == gen:
                                self._result = cand_hit
                                self._want_active = False
                        continue
                else:
                    self._confirm_mid = None
                    self._confirm_n = 0
            except Exception:
                pass
            self._stop.wait(0.12)


# ---------------------------------------------------------------------------
#  非阻塞 40Hz 巡游引擎
# ---------------------------------------------------------------------------
class VictoriaTourRunner:
    def __init__(
        self,
        *,
        catalog: BeiDouMapCatalog,
        cap: RemoteScreenCapture,
        driver: Any,
        tour_maps: Sequence[int],
        mem_obs: Optional[_MemoryAuditObserver] = None,
        feet_offset: float = DEFAULT_FEET_OFFSET,
        x_offset: float = DEFAULT_X_OFFSET,
        preview: bool = True,
        log=print,
        jsonl_path: str = "",
        max_seconds: float = 300.0,
        player_model: Optional[str] = None,
        final_target_pid: Optional[int] = None,
        final_target_top: bool = False,
        allow_in_map_portal: bool = True,
    ) -> None:
        self.catalog = catalog
        self.cap = cap
        self.driver = driver
        self.tour_maps = [int(m) for m in tour_maps]
        self.home_map = self.tour_maps[0] if self.tour_maps else 0
        self.mem_obs = mem_obs
        self.feet_offset = float(feet_offset)
        self.x_offset = float(x_offset)
        self.preview = bool(preview)
        self.log = log
        self.jsonl_path = jsonl_path
        self.max_seconds = float(max_seconds)
        self.player_model = str(player_model or DEFAULT_PLAYER_MODEL)
        self.final_target_pid = int(final_target_pid) if final_target_pid is not None else None
        self.final_target_top = bool(final_target_top)
        self.allow_in_map_portal = bool(allow_in_map_portal)
        self._final_resolved_pid: Optional[int] = None
        self._final_retries: int = 0
        self.final_arrived: bool = False
        self._align_zero_edge_bounces: int = 0
        self._align_entry_wx: Optional[float] = None
        self._align_bounce_guard_logged: bool = False

        self._fp = open(jsonl_path, "a", encoding="utf-8", buffering=1) if jsonl_path else None
        self._last_frame: Optional[np.ndarray] = None
        self._last_frame_lock = threading.Lock()
        self._latest_world: Optional[Tuple[float, float]] = None
        self._latest_pid: Optional[int] = None
        self._latest_loc: Any = None
        self._latest_tr: Any = None
        self._last_loc_ts: float = 0.0

        self.cur_map: int = int(self.tour_maps[0])
        self.graph: Optional[PlatformGraph] = None
        self.locator: Optional[MinimapLocator] = None
        self.tracker: Optional[MinimapTracker] = None
        self.climber: Optional[RopeClimber] = None
        self.sensor: Optional[RopeSensor] = None
        self.path_fsm: Optional[PathFSM] = None
        self.map_probe: Optional[_VisualMapChangeProbe] = None
        self.player_worker: Optional[_PlayerAnchorWorker] = None
        self.viewer: Any = None

        self.tour_idx: int = 0
        self.visited_maps: List[int] = []
        self.hop_ok: int = 0
        self.hop_fail: int = 0
        self.nav_retries: int = 0
        self.phase: str = "INIT"
        self.phase_ts: float = 0.0
        self.cur_hop: Optional[PortalHop] = None
        self.portal_retries: int = 0
        self.portal_key_down: bool = False
        self.portal_key_until: float = 0.0
        self.portal_dir: Optional[str] = None
        self.portal_wait_until: float = 0.0
        self.portal_wiggle_dir: str = "right"
        self.portal_wiggle_until: float = 0.0
        self._portal_settle_until: float = 0.0
        self._portal_pulse_wait: float = 0.0
        self._align_last_dir: Optional[str] = None
        self._align_reversals: int = 0
        self._align_hop_until: float = 0.0
        self._align_hop_used: bool = False
        self._last_audit_ts: float = 0.0
        self._no_world_since: float = 0.0
        self._no_pid_since: float = 0.0
        self._last_fast_reset_ts: float = 0.0
        self._self_heal_armed: bool = False
        self._on_exit_since: float = 0.0
        self._align_stall_x0: Optional[float] = None
        self._align_stall_ts: float = 0.0
        self._align_timeout_sec: float = 35.0
        self._nav_world_ref: Optional[Tuple[float, float]] = None
        self._nav_world_moved_ts: float = 0.0
        self._last_dot_fg_refined: bool = False
        self._last_fg_xy: Optional[Tuple[float, float]] = None
        self._adj_all: Optional[Dict[int, List[PortalHop]]] = None
        self._targets_all: List[int] = []

        # 误差统计
        self.err_x_by_map: Dict[int, List[float]] = {}
        self.err_y_by_map: Dict[int, List[float]] = {}
        self.pid_hit_by_map: Dict[int, List[int]] = {}
        self.edge_stats: Dict[str, List[int]] = {}  # action -> [ok, fail]

    def _emit(self, obj: Dict[str, Any]) -> None:
        if self._fp is None:
            return
        try:
            obj.setdefault("ts", round(time.time(), 3))
            self._fp.write(json.dumps(obj, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _latest_frame(self) -> Optional[np.ndarray]:
        with self._last_frame_lock:
            return self._last_frame

    def _release_portal_keys(self) -> None:
        _jk = getattr(self.climber, "jump_key", "alt") if getattr(self, "climber", None) is not None else "alt"
        for k in ("left", "right", "up", "down", _jk):
            try:
                self.driver.key_up(k)
            except Exception:
                pass
        self.portal_key_down = False
        self.portal_dir = None
        self._align_hop_until = 0.0

    def _load_map_stack(self, map_id: int) -> None:
        mid = int(map_id)
        self.cur_map = mid
        self._last_fg_xy = None
        if not self.visited_maps or self.visited_maps[-1] != mid:
            self.visited_maps.append(mid)
        md = self.catalog.load_dict(mid)
        g = self.catalog.load_graph(mid)
        # C-413：标记跨图传送门坐标，供 C-409 分档斜跳避开在门轴上按 ↑ 误切隐藏图（如 104010000 in01@642）
        _portals_xy = []
        for _p in (md.get("portals") or []):
            try:
                _pt = int(_p.get("pt") or 0)
                _tm = int(_p.get("tm") or 999999999)
                if _pt in (2, 7, 10) and _tm not in (999999999, mid):
                    _portals_xy.append((float(_p["x"]), float(_p["y"])))
            except (TypeError, ValueError, KeyError):
                continue
        g.cross_map_portals = _portals_xy
        self.graph = g

        configure_foot_offset({"minimap_feet_offset_world": self.feet_offset})
        loc = MinimapLocator(g, pad_px=12, min_score=0.55, map_id=mid)
        loc.x_offset = self.x_offset
        npc_n = loc.set_static_npcs(md.get("npcs") or [], radius=4.0)
        self.locator = loc

        tr = MinimapTracker()
        cg = g.get_minimap_canvas_gray()
        cg_blk = self.catalog.canvas_gray_black(mid)
        if cg is not None:
            variants = (cg_blk,) if (cg_blk is not None and not np.array_equal(cg, cg_blk)) else ()
            tr.set_expected_canvas_image(cg, identity=mid, image_variants=variants)
        elif cg_blk is not None:
            tr.set_expected_canvas_image(cg_blk, identity=mid)
        self.tracker = tr

        if self.sensor is not None:
            try:
                self.sensor.stop()
            except Exception:
                pass

        if self.climber is None:
            self.climber = RopeClimber(self.driver, self.cap, jump_key="alt", log=self.log)
        self.climber.graph = g
        self.climber.frame_fn = self._latest_frame
        self.climber.world_fn = self._world_fn
        # 与 MinimapLocator / PathFSM / ClimbSession 严格统一 feet_offset（默认 38 会偏高 24px 误判 P7/P11）
        self.climber.feet_offset_world = self.feet_offset
        self.climber.minimap_x_offset = self.x_offset

        self.sensor = RopeSensor(
            self.climber,
            frame_fn=self._latest_frame,
            world_fn=self._world_fn,
            hz=10.0,
            log=self.log,
            snapshot_fn=(self.player_worker.snapshot if self.player_worker is not None else None),
            map_id_fn=lambda: self.cur_map,
        )
        self.climber.sensor = self.sensor
        self.sensor.start()

        self.path_fsm = PathFSM(
            g,
            self.climber,
            self._world_fn,
            log=self.log,
            allow_portal=self.allow_in_map_portal,
            teleport={"enabled": False},
        )
        self._latest_world = None
        self._latest_pid = None
        self._latest_loc = None
        self._latest_tr = None
        self._last_loc_ts = 0.0
        self._no_world_since = 0.0
        self._self_heal_armed = False
        if self.map_probe is not None:
            self.map_probe.disarm()
        self._no_pid_since = 0.0
        self._last_fast_reset_ts = 0.0
        self._on_exit_since = 0.0
        self._align_stall_x0 = None
        self._align_stall_ts = 0.0
        self._align_timeout_sec = 35.0
        self.log(
            f"[巡游] 载入地图 {mid}({self.catalog.name_of(mid)}) "
            f"平台={len(g.nodes)} 梯绳={len(g.ladder_ropes)} NPC排斥={npc_n} "
            f"feet_offset={self.feet_offset:.1f} x_offset={self.x_offset:.1f}"
        )
        self._emit({
            "event": "load_map",
            "map_id": mid,
            "name": self.catalog.name_of(mid),
            "nodes": len(g.nodes),
            "ladders": len(g.ladder_ropes),
        })

    def _world_fn(self) -> Optional[Tuple[float, float]]:
        return self._latest_world

    def _pick_top_platform_pid(self) -> Optional[int]:
        """选择当前地图最上层（y 最小、同高取最宽且当前可达）的平台 ID。"""
        if self.graph is None or not self.graph.nodes:
            return None
        cur_pid = self._latest_pid
        cands = []
        for nd in self.graph.nodes.values():
            w = float(nd.x_max) - float(nd.x_min)
            cands.append((float(nd.y), -w, int(nd.id)))
        cands.sort()
        if cur_pid is not None and cur_pid in self.graph.nodes:
            for _y, _nw, pid in cands:
                if pid == cur_pid or self.graph.find_path(cur_pid, pid, allow_portal=False):
                    return pid
        return cands[0][2] if cands else None

    def _update_localization(self, frame: np.ndarray, now: float) -> None:
        if self.tracker is None or self.locator is None:
            return
        tr_res = self.tracker.detect(frame)
        self._latest_tr = tr_res
        loc_res = self.locator.locate(frame, tr_res)
        # C-423：同图传送门大跨度瞬移（如 100000100 hp00→hp00_1 +4970px）后，
        # scrolled 快路径可能仍锁在旧 _last_offset ±MATCH_WINDOW 打出无平台伪高分（score≈0.65, pid=None）。
        if (
            loc_res is not None
            and loc_res.matched
            and str(getattr(loc_res, "mode", "")) == "scrolled"
            and loc_res.platform_id is None
            and float(loc_res.score) < 0.85
        ):
            if self._no_pid_since <= 0.0:
                self._no_pid_since = now
            _edge_act = (
                getattr(getattr(self.path_fsm, "_cur_edge", None), "action", None)
                if self.path_fsm is not None else None
            )
            _in_portal_verify = (
                _edge_act == "PORTAL"
                and getattr(self.path_fsm, "state", "") in ("PORTAL", "VERIFY")
            )
            if (
                (_in_portal_verify or (now - self._no_pid_since) >= 0.8)
                and (now - self._last_fast_reset_ts) >= 1.5
            ):
                _old_off = getattr(self.locator, "_last_offset", None)
                _old_scale = getattr(self.locator, "_last_scale", None)
                self.locator.reset_fast_path()
                loc2 = self.locator.locate(frame, tr_res)
                self._last_fast_reset_ts = now
                if (
                    loc2 is not None
                    and loc2.matched
                    and (
                        loc2.platform_id is not None
                        or float(loc2.score) >= float(loc_res.score) + 0.10
                    )
                ):
                    self.log(
                        f"[locate] scrolled 快路径失锁(score={float(loc_res.score):.3f} pid=None) "
                        f"→ 全局重定位命中 pid={loc2.platform_id} score={float(loc2.score):.3f}"
                    )
                    loc_res = loc2
                    self._last_fg_xy = None
                    if loc2.platform_id is not None:
                        self._no_pid_since = 0.0
                else:
                    self.locator._last_offset = _old_off
                    self.locator._last_scale = _old_scale
        elif loc_res is not None and loc_res.platform_id is not None:
            self._no_pid_since = 0.0
        self._last_dot_fg_refined = False
        # C-414：干净 WZ 小地图画布差分提纯真黄点（零延时根治射手村等城镇静态黄路牌/屋顶抢锁）
        if (
            loc_res is not None
            and loc_res.matched
            and loc_res.offset is not None
            and loc_res.inner_box is not None
            and float(loc_res.score) >= 0.45
        ):
            _c_bgr = self.catalog.canvas_bgr(self.cur_map)
            if _c_bgr is not None:
                try:
                    _excl = self.locator.npc_exclude_points(loc_res.inner_box)
                except Exception:
                    _excl = ()
                _fg_xy = _refine_player_dot_by_canvas_diff(
                    frame,
                    loc_res.inner_box,
                    loc_res.offset,
                    _c_bgr,
                    exclude_pts=_excl,
                    prev_xy=getattr(self, "_last_fg_xy", None),
                )
                if _fg_xy is not None:
                    self._last_fg_xy = _fg_xy
                    _cur_xy = getattr(tr_res, "subpixel_pos", None) if tr_res is not None else None
                    _far = (
                        _cur_xy is None
                        or ((_fg_xy[0] - float(_cur_xy[0])) ** 2 + (_fg_xy[1] - float(_cur_xy[1])) ** 2) >= 6.25
                    )
                    if _far and tr_res is not None:
                        _bw = max(1, int(loc_res.inner_box[2]))
                        _bh = max(1, int(loc_res.inner_box[3]))
                        tr_res.is_detected = True
                        tr_res.subpixel_pos = (_fg_xy[0], _fg_xy[1])
                        tr_res.pixel_pos = (int(round(_fg_xy[0])), int(round(_fg_xy[1])))
                        tr_res.norm_pos = (_fg_xy[0] / float(_bw), _fg_xy[1] / float(_bh))
                        self._latest_tr = tr_res
                        loc_res2 = self.locator.locate(frame, tr_res)
                        if loc_res2 is not None and loc_res2.matched:
                            loc_res = loc_res2
                    _final_xy = getattr(tr_res, "subpixel_pos", None) if tr_res is not None else None
                    if _final_xy is not None:
                        _fdx = _fg_xy[0] - float(_final_xy[0])
                        _fdy = _fg_xy[1] - float(_final_xy[1])
                        if (_fdx * _fdx + _fdy * _fdy) <= 9.0:
                            self._last_dot_fg_refined = True
        self._latest_loc = loc_res
        if loc_res is not None and loc_res.matched:
            self._latest_world = (float(loc_res.world_x), float(loc_res.world_y))
            self._latest_pid = loc_res.platform_id
            self._last_loc_ts = now
            if loc_res.platform_id is not None and float(loc_res.score) >= 0.35:
                self._no_world_since = 0.0
        elif (now - self._last_loc_ts) > 0.6:
            # 无论 loc_res 是 None（切图黑屏/tracker 失检）还是 matched=False，超过 0.6s 都必须清掉陈旧坐标，
            # 杜绝 ALIGN_PORTAL 用上一张图的旧 wx 在新图门轴上误按 UP 弹回！
            self._latest_world = None
            self._latest_pid = None
            if self._no_world_since <= 0.0:
                self._no_world_since = now

        # 旁路内存真值审计（只记录，不参与控制）
        if self.mem_obs is not None and self.mem_obs.latest is not None and (now - self._last_audit_ts) >= 0.25:
            if (now - self.mem_obs.latest_ts) <= 1.0:
                self._last_audit_ts = now
                m = self.mem_obs.latest
                mem_map = int(m.get("mem_map_id") or 0)
                mem_x = float(m.get("mem_x") or 0.0)
                mem_y = float(m.get("mem_y") or 0.0)
                mem_pid = None
                if mem_map == self.cur_map and self.graph is not None:
                    mem_pid = self.catalog.platform_for_point(self.graph, mem_x, mem_y)
                vis_ok = bool(loc_res is not None and loc_res.matched)
                err_x = (float(loc_res.world_x) - mem_x) if (vis_ok and mem_map == self.cur_map) else None
                err_y = (float(loc_res.world_y) - mem_y) if (vis_ok and mem_map == self.cur_map) else None
                if err_x is not None and err_y is not None:
                    self.err_x_by_map.setdefault(self.cur_map, []).append(err_x)
                    self.err_y_by_map.setdefault(self.cur_map, []).append(err_y)
                    if mem_pid is not None:
                        self.pid_hit_by_map.setdefault(self.cur_map, []).append(1 if self._latest_pid == mem_pid else 0)
                self._emit({
                    "event": "audit",
                    "phase": self.phase,
                    "vis_map": self.cur_map,
                    "mem_map": mem_map,
                    "vis_ok": vis_ok,
                    "vis_score": None if loc_res is None else round(float(loc_res.score), 3),
                    "vis_wx": None if not vis_ok else round(float(loc_res.world_x), 1),
                    "vis_wy": None if not vis_ok else round(float(loc_res.world_y), 1),
                    "vis_pid": self._latest_pid,
                    "mem_x": round(mem_x, 1),
                    "mem_y": round(mem_y, 1),
                    "mem_pid": mem_pid,
                    "mem_climb": bool(m.get("mem_climbing")),
                    "err_x": None if err_x is None else round(err_x, 1),
                    "err_y": None if err_y is None else round(err_y, 1),
                })

    def _choose_hop(self, src_map: int, dst_map: int) -> Optional[PortalHop]:
        hops = self.catalog.portals_between(src_map, dst_map)
        if not hops:
            return None
        if self._latest_pid is None or self.graph is None:
            return hops[0]
        # 选择当前视觉平台可达且路径最短的门
        best = None
        for h in hops:
            if h.src_pid == self._latest_pid:
                return h
            path = self.graph.find_path(
                self._latest_pid, h.src_pid, allow_portal=self.allow_in_map_portal
            )
            if path:
                cost = sum(float(getattr(e, "cost", 1.0) or 1.0) for e in path)
                if best is None or cost < best[0]:
                    best = (cost, h)
        return best[1] if best is not None else hops[0]

    def _set_phase(self, phase: str, now: float) -> None:
        self.phase = phase
        self.phase_ts = now
        self._on_exit_since = 0.0
        self._align_stall_x0 = None
        self._align_stall_ts = 0.0
        self._align_last_dir = None
        self._align_reversals = 0
        self._align_entry_wx = None
        self._align_bounce_guard_logged = False
        self._align_hop_until = 0.0
        if phase in ("PLAN_HOP", "WAIT_MAP_CHANGE"):
            self._align_hop_used = False
        if phase == "ALIGN_PORTAL" and self.cur_hop is not None and self._latest_world is not None:
            _dist = abs(float(self.cur_hop.portal_x) - float(self._latest_world[0]))
            self._align_timeout_sec = min(120.0, max(35.0, _dist / 90.0 + 15.0))
        else:
            self._align_timeout_sec = 35.0

    def _tick(self, now: float) -> bool:
        """返回 False 表示全部行程已完成或中止。"""
        # 纯视觉自愈：连续 >= 4.0s 丢失世界坐标（可能切图残影/误判了当前图）→ 触发后台复核当前 MapID
        # 在 SETTLE_MAP 期间若发现 MinimapLocator 连续报 `degraded_reason` 低分或未匹配到平台，
        # 立即触发自愈复核 MapID（不必等 self._latest_world is None）。
        _loc_bad = (
            self._latest_loc is not None
            and (
                not self._latest_loc.matched
                or self._latest_loc.platform_id is None
                or float(getattr(self._latest_loc, "score", 1.0) or 1.0) < 0.52
            )
        )
        if self.phase in ("SETTLE_MAP", "NAVIGATE", "ALIGN_PORTAL"):
            if _loc_bad and self._no_world_since <= 0.0:
                self._no_world_since = now
            if self._no_world_since > 0.0 and (now - self._no_world_since) >= 3.0:
                if not self._self_heal_armed and self.map_probe is not None:
                    self._self_heal_armed = True
                    _heal_dst = (
                        int(self.cur_hop.dst_map)
                        if (self.cur_hop is not None and int(self.cur_hop.dst_map) != int(self.cur_map))
                        else int(self.cur_map)
                    )
                    self.map_probe.arm(self.cur_map, _heal_dst)
                    self.log(f"[自愈] 连续 3s 定位失配/低分 → 后台纯视觉复核当前 MapID（现={self.cur_map}）")
                elif self._self_heal_armed and self.map_probe is not None:
                    hit = self.map_probe.poll()
                    if hit is not None:
                        real_map, via, sc = hit
                        self._self_heal_armed = False
                        self._no_world_since = 0.0
                        self.map_probe.disarm()
                        if real_map != self.cur_map:
                            self.log(f"[自愈] 发现实际地图为 {real_map}（原={self.cur_map}），重载并继续行程")
                            self._release_portal_keys()
                            if self.path_fsm is not None:
                                self.path_fsm.abort("自愈切换地图")
                            # 若恰好已进入当前目标跳的下一张图，直接记为成功并推进 tour_idx，不打乱行程
                            if self.cur_hop is not None and int(real_map) == int(self.cur_hop.dst_map):
                                self._emit({"event": "map_changed", "src": self.cur_hop.src_map, "dst": self.cur_hop.dst_map,
                                            "actual": int(real_map), "via": f"self_heal:{via}", "score": round(sc, 3),
                                            "retries": self.portal_retries})
                                self.hop_ok += 1
                                self.tour_idx += 1
                                self._load_map_stack(real_map)
                            else:
                                prev_map = self.cur_map
                                self._load_map_stack(real_map)
                                if self._adj_all is not None and self._targets_all:
                                    remaining = [m for m in self._targets_all if m not in set(self.visited_maps)]
                                    new_seq = replan_tour_from_start(
                                        self._adj_all,
                                        real_map,
                                        remaining or [DEFAULT_HOME_MAP],
                                        return_home=True,
                                        catalog=self.catalog,
                                        prefer_exit=prev_map,
                                    )
                                    self.tour_maps = new_seq
                                    self.tour_idx = 0
                            self._set_phase("SETTLE_MAP", now)
                            return True
            elif self._self_heal_armed and self._no_world_since == 0.0:
                self._self_heal_armed = False
                if self.map_probe is not None:
                    self.map_probe.disarm()

        if self.phase == "SETTLE_MAP":
            if self._latest_world is not None and self._latest_pid is not None and (now - self.phase_ts) >= 0.6:
                self._release_portal_keys()
                self._set_phase("PLAN_HOP", now)
            elif (now - self.phase_ts) >= 2.5 and self._latest_world is None and not self.portal_key_down:
                # 连续 2.5s 无黄点 → 非阻塞轻移 0.25s（最多 1 次/0.8s），避免 40Hz 刷屏
                if (now - self.portal_wiggle_until) >= 0.8:
                    self.portal_wiggle_dir = "left" if (int(now) % 2 == 0) else "right"
                    self.driver.key_down(self.portal_wiggle_dir)
                    self.portal_wiggle_until = now + 0.25
                    self.portal_key_down = True
                    self.log(f"[巡游] 入口 2.5s 无黄点 → 轻移 {self.portal_wiggle_dir} 0.25s 脱离遮挡")
            elif self.portal_key_down and now >= self.portal_wiggle_until:
                self.driver.key_up(self.portal_wiggle_dir)
                self.portal_key_down = False
            elif (now - self.phase_ts) >= 5.0:
                self._release_portal_keys()
                self.log(f"[巡游] 地图 {self.cur_map} 定位稳定超时，继续尝试规划")
                self._set_phase("PLAN_HOP", now)
            return True

        if self.phase == "PLAN_HOP":
            if self.tour_idx + 1 >= len(self.tour_maps):
                if self.final_target_pid is not None or self.final_target_top:
                    _fpid = (
                        self.final_target_pid
                        if self.final_target_pid is not None
                        else self._pick_top_platform_pid()
                    )
                    self._final_resolved_pid = _fpid
                    if _fpid is not None:
                        if self._latest_pid == _fpid:
                            self.final_arrived = True
                            self.log(f"[巡游] 已抵达目标地图 {self.cur_map} 最上/目标平台 P{_fpid}！")
                            self._emit({"event": "final_climb_ok", "map": self.cur_map, "target_pid": _fpid})
                            return False
                        assert self.path_fsm is not None
                        self._final_retries = 0
                        self.log(f"[巡游] 已抵达目标地图 {self.cur_map}，开始登顶/寻路至 P{_fpid}（当前 P{self._latest_pid}）")
                        self.path_fsm.start(_fpid)
                        self._set_phase("FINAL_CLIMB", now)
                        return True
                self.log(f"[巡游] 行程全部完成！当前={self.cur_map} 访问={len(set(self.visited_maps))}张")
                return False
            dst_map = self.tour_maps[self.tour_idx + 1]
            hop = self._choose_hop(self.cur_map, dst_map)
            if (
                hop is not None
                and self._latest_pid is not None
                and self.graph is not None
                and hop.src_pid != self._latest_pid
                and not self.graph.find_path(
                    self._latest_pid, hop.src_pid, allow_portal=self.allow_in_map_portal
                )
                and self._adj_all is not None
                and self._targets_all
            ):
                remaining = [m for m in self._targets_all if m not in set(self.visited_maps)]
                new_seq = replan_tour_from_start(
                    self._adj_all,
                    self.cur_map,
                    remaining or [DEFAULT_HOME_MAP],
                    return_home=True,
                    catalog=self.catalog,
                    start_pid=int(self._latest_pid),
                )
                if len(new_seq) >= 2 and new_seq[1] != dst_map:
                    self.log(
                        f"[巡游] 当前平台 {self.cur_map} P{self._latest_pid} 不可达门 P{hop.src_pid}({dst_map}) "
                        f"→ 按状态级重算路线（{len(new_seq) - 1} 跳，下一跳={new_seq[1]}）"
                    )
                    self.tour_maps = new_seq
                    self.tour_idx = 0
                    dst_map = self.tour_maps[1]
                    hop = self._choose_hop(self.cur_map, dst_map)
            if hop is None:
                self.log(f"[巡游][失败] 无门路线 {self.cur_map} -> {dst_map}")
                self.hop_fail += 1
                self._emit({"event": "hop_fail", "src": self.cur_map, "dst": dst_map, "reason": "no_portal"})
                return False
            self.cur_hop = hop
            self.portal_retries = 0
            self.nav_retries = 0
            self._align_zero_edge_bounces = 0
            self._off_plat_portal_bounces = 0
            self.log(
                f"[巡游] 跳#{self.tour_idx + 1}/{len(self.tour_maps) - 1}: "
                f"{self.cur_map}({self.catalog.name_of(self.cur_map)}) "
                f"P{hop.src_pid} -> 门{hop.portal_name}@X={hop.portal_x:.0f} -> "
                f"{dst_map}({self.catalog.name_of(dst_map)})"
            )
            if self._latest_pid == hop.src_pid:
                self._set_phase("ALIGN_PORTAL", now)
            else:
                assert self.path_fsm is not None
                self.path_fsm.start(hop.src_pid)
                self._set_phase("NAVIGATE", now)
            return True

        if self.phase == "FINAL_CLIMB":
            assert self.path_fsm is not None and self._final_resolved_pid is not None
            self.path_fsm.tick(now)
            if self.path_fsm.done:
                _fpid = int(self._final_resolved_pid)
                if self.path_fsm.ok or self._latest_pid == _fpid:
                    self.final_arrived = True
                    self.log(f"[巡游] 目标平台到达完成！地图={self.cur_map} P{_fpid}（当前 P{self._latest_pid}）")
                    self._emit({"event": "final_climb_ok", "map": self.cur_map, "target_pid": _fpid})
                    return False
                if self._final_retries < 2:
                    self._final_retries += 1
                    self.log(f"[巡游] 终段登顶重试 #{self._final_retries}/2：{self.cur_map} P{self._latest_pid} -> P{_fpid}")
                    self.path_fsm.start(_fpid)
                    self._set_phase("FINAL_CLIMB", now)
                    return True
                self.log(f"[巡游][失败] 终段登顶未到达 {self.cur_map} P{_fpid}（当前 P{self._latest_pid}） fails={dict(self.path_fsm.stats.failures)}")
                self._emit({"event": "final_climb_fail", "map": self.cur_map, "target_pid": _fpid, "cur_pid": self._latest_pid})
                self.hop_fail += 1
                return False
            return True

        if self.phase == "NAVIGATE":
            assert self.path_fsm is not None and self.cur_hop is not None
            self.path_fsm.tick(now)
            # 静止假黄点模板自愈：仅在 WALK/RECOVER 真正按着方向键走位、且非 C-414 前景差分确认真点时，
            # 世界坐标连续 >=4.0s 完全零位移才加入黑名单（杜绝在 CLIMB/TIER_DIRECT/静止等待期间误杀真黄点）
            _tr_heal = getattr(self, "tracker", None)
            _pf_state = getattr(self.path_fsm, "state", "")
            if self._latest_world is not None and _tr_heal is not None:
                wx_n, wy_n = float(self._latest_world[0]), float(self._latest_world[1])
                _wref = getattr(self, "_nav_world_ref", None)
                if (
                    _wref is None
                    or abs(wx_n - _wref[0]) >= 1.0
                    or abs(wy_n - _wref[1]) >= 1.0
                ):
                    self._nav_world_ref = (wx_n, wy_n)
                    self._nav_world_moved_ts = now
                elif _pf_state not in ("WALK", "RECOVER") or getattr(self.path_fsm, "_walk_dir", None) is None or bool(getattr(self, "_last_dot_fg_refined", False)):
                    self._nav_world_moved_ts = now
                elif (now - float(getattr(self, "_nav_world_moved_ts", now))) >= 4.0:
                    _tr_res = getattr(self, "_latest_tr", None)
                    _dot_pos = getattr(_tr_res, "subpixel_pos", None) if _tr_res is not None else None
                    excl_fn = getattr(_tr_heal, "exclude_dot", None)
                    if _dot_pos is not None and callable(excl_fn):
                        excl_fn(float(_dot_pos[0]), float(_dot_pos[1]), ttl_sec=45.0, radius=6.0)
                        self._latest_pid = None
                        self._latest_world = None
                        self.log(f"[locate] 黄点疑锁死静止假点 ({float(_dot_pos[0]):.1f},{float(_dot_pos[1]):.1f}) → 加入 45s 黑名单并重置模板")
                    else:
                        reset_fn = getattr(_tr_heal, "reset_yellow_template", None)
                        if callable(reset_fn):
                            reset_fn()
                            self.log("[locate] 黄点模板疑锁死静止点 → 重置黄点模板")
                    self._nav_world_moved_ts = now
            # 仅在 PathFSM 处于 PLAN（非跳跃/爬绳/走位/VERIFY 中途）且脚底高度稳站在出口平台表面 ±24px 内持续 >=0.35s 时才提前接管
            _on_exit_surface = False
            if (
                getattr(self.path_fsm, "state", "") == "PLAN"
                and self._latest_pid == self.cur_hop.src_pid
                and self._latest_world is not None
            ):
                _exp_y = self.cur_hop.portal_y
                if self.graph is not None and self.cur_hop.src_pid in self.graph.nodes:
                    _nd = self.graph.nodes[self.cur_hop.src_pid]
                    _sx = max(float(_nd.x_min), min(float(_nd.x_max), float(self._latest_world[0])))
                    _exp_y = float(_nd.surface_y_at(_sx))
                _wy_feet = float(self._latest_world[1]) + self.feet_offset
                _on_exit_surface = abs(_wy_feet - _exp_y) <= 24.0
            if _on_exit_surface:
                if self._on_exit_since <= 0.0:
                    self._on_exit_since = now
                elif (now - self._on_exit_since) >= 0.35:
                    self._emit({
                        "event": "nav_ok",
                        "map": self.cur_map,
                        "target_pid": self.cur_hop.src_pid,
                        "edges_done": self.path_fsm.stats.edges_done,
                        "replans": self.path_fsm.stats.replans,
                        "failures": dict(self.path_fsm.stats.failures),
                    })
                    self.path_fsm.abort("已站上出口平台")
                    self._set_phase("ALIGN_PORTAL", now)
                    return True
            else:
                self._on_exit_since = 0.0
            if self.path_fsm.done:
                self._emit({
                    "event": "nav_ok" if (self.path_fsm.ok or self._latest_pid == self.cur_hop.src_pid) else "nav_fail",
                    "map": self.cur_map,
                    "target_pid": self.cur_hop.src_pid,
                    "edges_done": self.path_fsm.stats.edges_done,
                    "replans": self.path_fsm.stats.replans,
                    "failures": dict(self.path_fsm.stats.failures),
                })
                if self.path_fsm.ok or self._latest_pid == self.cur_hop.src_pid:
                    if int(getattr(self.path_fsm.stats, "edges_done", 0) or 0) == 0:
                        self._align_zero_edge_bounces = int(getattr(self, "_align_zero_edge_bounces", 0) or 0) + 1
                    else:
                        self._align_zero_edge_bounces = 0
                    # 防止 MinimapLocator 滞回（hysteresis_px=25）在近距双台（如 P7/P11 只差 30px）
                    # 把刚跳上的目标台仍锁在旧台；重置定位器 _last_pid 并同步 _latest_pid。
                    if self.locator is not None:
                        try:
                            self.locator._last_pid = self.cur_hop.src_pid
                        except Exception:
                            pass
                    self._latest_pid = self.cur_hop.src_pid
                    self._set_phase("ALIGN_PORTAL", now)
                elif (
                    (self._latest_world is None or self._latest_pid is None)
                    and self._self_heal_armed
                    and self._no_world_since > 0.0
                    and (now - self._no_world_since) < 12.0
                ):
                    # 后台自愈正在核对真实 MapID（如误踩 pt=3 自动传送门切入其它地图），先等待不误判整段失败
                    return True
                elif self.nav_retries < 1:
                    self.nav_retries += 1
                    self.log(f"[巡游] PathFSM 重试 #1：{self.cur_map} cur_pid={self._latest_pid} -> P{self.cur_hop.src_pid}")
                    self.path_fsm.start(self.cur_hop.src_pid)
                    self._set_phase("NAVIGATE", now)
                else:
                    self.log(f"[巡游][失败] PathFSM 未到达 {self.cur_map} P{self.cur_hop.src_pid} fails={dict(self.path_fsm.stats.failures)}")
                    self.hop_fail += 1
                    return False
            return True

        if self.phase == "ALIGN_PORTAL":
            hop = self.cur_hop
            assert hop is not None
            # 切图探测可能已命中（例如上一轮按完 UP 恰好在加载中），立刻切入 WAIT_MAP_CHANGE
            if self.map_probe is not None and self.map_probe.poll() is not None:
                self._release_portal_keys()
                self._set_phase("WAIT_MAP_CHANGE", now)
                return True
            if self._latest_world is None:
                self._release_portal_keys()
                _lost_since = self._no_world_since if self._no_world_since > 0.0 else (
                    self._last_loc_ts if self._last_loc_ts > 0.0 else self.phase_ts
                )
                if (now - _lost_since) > 25.0:
                    self.log(f"[巡游][失败] 门前对齐期间连续丢失定位超时 {hop.src_map}->{hop.dst_map}")
                    self._emit({"event": "hop_fail", "src": hop.src_map, "dst": hop.dst_map, "reason": "align_no_world_timeout"})
                    self.hop_fail += 1
                    return False
                return True
            # 若角色离开出口平台且在**出口门附近的预期高度**也明显不符，才退回 NAVIGATE。
            wy_feet = self._latest_world[1] + self.feet_offset
            expected_y = hop.portal_y
            if self.graph is not None and hop.src_pid in self.graph.nodes:
                nd = self.graph.nodes[hop.src_pid]
                sx = max(float(nd.x_min), min(float(nd.x_max), float(self._latest_world[0])))
                expected_y = float(nd.surface_y_at(sx))
            if (self._latest_pid is not None and self._latest_pid != hop.src_pid) or abs(wy_feet - expected_y) > 42.0:
                if (
                    self.portal_retries >= 1
                    and abs(wy_feet - expected_y) > 200.0
                    and (now - self.phase_ts) < 8.0
                    and self.map_probe is not None
                ):
                    self._release_portal_keys()
                    if not getattr(self.map_probe, "_want_active", False):
                        self.map_probe.arm(hop.src_map, hop.dst_map)
                    self.log(
                        f"[门] 按UP后纵坐标突变（feet_y={wy_feet:.0f}, expect_y={expected_y:.0f}）"
                        f"→ 疑似已切图，原地等待 map_probe 确认（防误爬弹回）"
                    )
                    self.portal_wait_until = now + 1.0
                    self._set_phase("WAIT_MAP_CHANGE", now)
                    return True
                _prev_pid = self._latest_pid
                _genuine_other_pid = (_prev_pid is not None and _prev_pid != hop.src_pid)
                _other_closer = False
                if not _genuine_other_pid and self.graph is not None:
                    _wx_chk = float(self._latest_world[0])
                    _cur_dy = abs(wy_feet - expected_y)
                    for _pid_c, _nd_c in self.graph.nodes.items():
                        if _pid_c == hop.src_pid:
                            continue
                        if (float(_nd_c.x_min) - 5.0) <= _wx_chk <= (float(_nd_c.x_max) + 5.0):
                            _sx_c = max(float(_nd_c.x_min), min(float(_nd_c.x_max), _wx_chk))
                            _dy_c = abs(wy_feet - float(_nd_c.surface_y_at(_sx_c)))
                            if _dy_c <= 60.0 and _dy_c + 8.0 < _cur_dy:
                                _other_closer = True
                                break
                if _genuine_other_pid or _other_closer or int(getattr(self, "_align_zero_edge_bounces", 0) or 0) < 2:
                    self._release_portal_keys()
                    if self.locator is not None:
                        try:
                            self.locator._last_pid = None
                        except Exception:
                            pass
                    self._latest_pid = None
                    self._latest_world = None
                    if self.path_fsm is not None:
                        self.log(
                            f"[门] 偏离出口平台 P{hop.src_pid}（当前 P{_prev_pid}, feet_y={wy_feet:.0f}, expect_y={expected_y:.0f}）→ 重新寻路"
                        )
                        # 非出口平台上的误按 UP 不应永久消耗门前扫荡次数，以免真正到达时跳过 portal_x 中心点。
                        if abs(wy_feet - expected_y) > 120.0 and int(getattr(self, "_off_plat_portal_bounces", 0)) < 8:
                            self._off_plat_portal_bounces = int(getattr(self, "_off_plat_portal_bounces", 0)) + 1
                            self.portal_retries = 0
                        self.path_fsm.start(hop.src_pid)
                        self._set_phase("NAVIGATE", now)
                        return True
                elif not bool(getattr(self, "_align_bounce_guard_logged", False)):
                    self._align_bounce_guard_logged = True
                    self.log(
                        f"[门] 出口平台 P{hop.src_pid} 零步往返保护生效（bounces={self._align_zero_edge_bounces}, "
                        f"feet_y={wy_feet:.0f}, expect_y={expected_y:.0f}，无更近平台）→ 保持 ALIGN_PORTAL 直行进门"
                    )
            wx = self._latest_world[0]
            _entry_wx = getattr(self, "_align_entry_wx", None)
            if _entry_wx is None:
                self._align_entry_wx = float(wx)
            elif abs(float(wx) - float(_entry_wx)) >= 40.0:
                self._align_zero_edge_bounces = 0
                self._align_entry_wx = float(wx)
            # C-432：非阻塞越坎轻跳收键与停滞计时重置
            _hop_until = float(getattr(self, "_align_hop_until", 0.0) or 0.0)
            if _hop_until > 0.0:
                if now >= _hop_until:
                    _jk = getattr(self.climber, "jump_key", "alt") if getattr(self, "climber", None) is not None else "alt"
                    try:
                        self.driver.key_up(_jk)
                    except Exception:
                        pass
                    self._align_hop_until = 0.0
                    self._align_stall_x0 = wx
                    self._align_stall_ts = now
                else:
                    return True
            # C-431：重试按 UP 未切图时先原位复按一次，再按 16px 步长对称扫荡（防 C-429 24px+无刹停跨过门宽）
            _PORTAL_SWEEP_OFFSETS = (0.0, 0.0, 16.0, -16.0, 32.0, -32.0, 48.0, -48.0)
            sweep_off = _PORTAL_SWEEP_OFFSETS[min(int(self.portal_retries), len(_PORTAL_SWEEP_OFFSETS) - 1)]
            target_x = float(hop.portal_x) + float(sweep_off)
            if self.graph is not None and hop.src_pid in self.graph.nodes:
                nd = self.graph.nodes[hop.src_pid]
                lo = float(nd.x_min) + 6.0
                hi = float(nd.x_max) - 6.0
                if lo <= hi:
                    target_x = max(lo, min(hi, target_x))
                else:
                    target_x = 0.5 * (float(nd.x_min) + float(nd.x_max))
            dx = target_x - wx
            # C-432：保持 tol=14.0 并允许量化跨门来回反转 >=2 次（|dx|<=24px）时原地停稳按 UP
            tol = 14.0
            _revs = int(getattr(self, "_align_reversals", 0) or 0)
            if abs(dx) <= tol or (abs(dx) <= 24.0 and _revs >= 2):
                # C-431：刚从移动进入门窗时先非阻塞松键刹车停稳 0.16s 再按 UP，消除惯性滑过门心
                if self.portal_dir is not None:
                    self._release_portal_keys()
                    self._portal_settle_until = now + 0.16
                    return True
                if now < float(getattr(self, "_portal_settle_until", 0.0) or 0.0):
                    return True
                self._release_portal_keys()
                self._portal_settle_until = 0.0
                self._portal_pulse_wait = 0.0
                self._align_last_dir = None
                self._align_reversals = 0
                self._align_hop_used = False
                if self.map_probe is not None:
                    self.map_probe.arm(hop.src_map, hop.dst_map)
                self.driver.key_down("up")
                self.portal_key_down = True
                # 进门 UP 点按 0.14s（兼顾触发传送门与避免新图落地瞬间仍按住 UP 被对面门弹回）
                self.portal_key_until = now + 0.14
                self.portal_wait_until = now + 4.5
                self.portal_retries += 1
                self.log(
                    f"[门] 对齐完成 wx={wx:.1f} target_x={target_x:.0f} "
                    f"portal_x={hop.portal_x:.0f} (第{self.portal_retries}次按UP)"
                )
                self._set_phase("WAIT_MAP_CHANGE", now)
                return True
            if now < float(getattr(self, "_portal_pulse_wait", 0.0) or 0.0):
                return True
            want_dir = "right" if dx > 0 else "left"
            _prev_d = getattr(self, "_align_last_dir", None)
            if abs(dx) <= 24.0 and _prev_d is not None and _prev_d != want_dir:
                self._align_reversals = int(getattr(self, "_align_reversals", 0) or 0) + 1
            elif abs(dx) > 36.0:
                self._align_reversals = 0
            self._align_last_dir = want_dir
            if self.portal_dir != want_dir:
                if self.portal_dir is not None:
                    self.driver.key_up(self.portal_dir)
                self.driver.key_down(want_dir)
                self.portal_dir = want_dir
            # 撞墙/被低台卡住检测：按住方向键但 >=2.0s 横移 <8px → 若距门 >24px 先非阻塞轻跳越坎 120ms，否则退回 NAVIGATE
            if self._align_stall_x0 is None or abs(wx - self._align_stall_x0) >= 8.0:
                self._align_stall_x0 = wx
                self._align_stall_ts = now
                self._align_hop_used = False
            elif (now - self._align_stall_ts) >= 2.0:
                _stall_dir = self.portal_dir or want_dir
                if not bool(getattr(self, "_align_hop_used", False)) and abs(dx) > 24.0:
                    _jk = getattr(self.climber, "jump_key", "alt") if getattr(self, "climber", None) is not None else "alt"
                    self.portal_dir = want_dir
                    self.driver.key_down(_jk)
                    self._align_hop_until = now + 0.12
                    self._align_hop_used = True
                    self.portal_key_down = False
                    self.log(f"[门] 对齐走位停滞 2.0s（wx={wx:.1f}, portal_x={hop.portal_x:.0f}, dir={_stall_dir}）→ 非阻塞轻跳越坎 120ms")
                    return True
                if self._latest_pid == hop.src_pid and abs(dx) <= 28.0:
                    self._release_portal_keys()
                    self._align_stall_x0 = None
                    self._align_stall_ts = 0.0
                    self._portal_settle_until = 0.0
                    self._portal_pulse_wait = 0.0
                    self._align_last_dir = None
                    self._align_reversals = 0
                    self._align_hop_used = False
                    if self.map_probe is not None:
                        self.map_probe.arm(hop.src_map, hop.dst_map)
                    self.driver.key_down("up")
                    self.portal_key_down = True
                    self.portal_key_until = now + 0.14
                    self.portal_wait_until = now + 4.5
                    self.portal_retries += 1
                    self.log(
                        f"[门] 对齐抵边停滞（wx={wx:.1f}, target_x={target_x:.0f}, "
                        f"dir={_stall_dir}）→ 原地尝试按UP (第{self.portal_retries}次)"
                    )
                    self._set_phase("WAIT_MAP_CHANGE", now)
                    return True
                self._release_portal_keys()
                if self.locator is not None:
                    try:
                        self.locator._last_pid = None
                    except Exception:
                        pass
                self._latest_pid = None
                self._latest_world = None
                if self.path_fsm is not None:
                    self.log(f"[门] 对齐走位停滞 2.0s（wx={wx:.1f}, portal_x={hop.portal_x:.0f}, dir={_stall_dir}）→ 退回重新寻路")
                    self.path_fsm.start(hop.src_pid)
                    self._set_phase("NAVIGATE", now)
                    return True
            # 近门（|dx| <= 45px）改用短脉冲逼近 + 0.18s 观测冷却，避免 100% 移速 + 200ms 延迟反复跨过门轴震荡
            if abs(dx) <= 45.0 and not self.portal_key_down:
                self.portal_key_until = now + 0.08
                self.portal_key_down = True
            elif self.portal_key_down and now >= self.portal_key_until:
                self._release_portal_keys()
                self._portal_pulse_wait = now + 0.18
            if (now - self.phase_ts) > float(getattr(self, "_align_timeout_sec", 35.0)):
                self._release_portal_keys()
                self.log(f"[巡游][失败] 门前对齐超时 wx={wx:.1f} portal_x={hop.portal_x:.0f} limit={self._align_timeout_sec:.0f}s")
                self.hop_fail += 1
                return False
            return True

        if self.phase == "WAIT_MAP_CHANGE":
            hop = self.cur_hop
            assert hop is not None
            if self.portal_key_down and now >= self.portal_key_until:
                self.driver.key_up("up")
                self.portal_key_down = False
            # 切图保护：一旦画面突然出现“黑屏/加载”或内框消失，立刻提前松开 UP 键！
            if self.portal_key_down and self._latest_world is None:
                self.driver.key_up("up")
                self.portal_key_down = False
            if self.map_probe is not None:
                hit = self.map_probe.poll()
                if hit is not None:
                    new_map, via, sc = hit
                    self._release_portal_keys()
                    self.map_probe.disarm()
                    self.log(f"[切图] {hop.src_map} -> {new_map}({self.catalog.name_of(new_map)}) via={via} score={sc:.2f}")
                    self._emit({"event": "map_changed", "src": hop.src_map, "dst": hop.dst_map,
                                "actual": new_map, "via": via, "score": round(sc, 3),
                                "retries": self.portal_retries})
                    self.hop_ok += 1
                    self.tour_idx += 1
                    self._load_map_stack(new_map)
                    if new_map != hop.dst_map:
                        self.log(f"[巡游][警告] 预期 {hop.dst_map}，实际进入 {new_map} → 终止复查")
                        return False
                    self._set_phase("SETTLE_MAP", now)
                    return True
            if now >= self.portal_wait_until:
                # 黑屏/加载/丢失坐标期间（self._latest_world is None）或按UP后纵坐标突变 >200px 严禁提前晃动或切回 ALIGN_PORTAL 重按 UP！
                _portal_y_jump = (
                    self._latest_world is not None
                    and abs((float(self._latest_world[1]) + float(self.feet_offset)) - float(hop.portal_y)) > 200.0
                )
                if (self._latest_world is None or _portal_y_jump) and (now - self.phase_ts) < 8.0:
                    self.portal_wait_until = now + 0.6
                    return True
                # **必须**先再查一次 map_probe.poll()，避免刚好切图完成却被判超时退出！
                if self.map_probe is not None and self.map_probe.poll() is not None:
                    return True
                if self.portal_retries >= 8:
                    self._release_portal_keys()
                    if self.map_probe is not None:
                        self.map_probe.disarm()
                    self.log(f"[巡游][失败] 连续 8 次按 UP 未切图 {hop.src_map}->{hop.dst_map}")
                    self._emit({"event": "hop_fail", "src": hop.src_map, "dst": hop.dst_map, "reason": "portal_timeout"})
                    self.hop_fail += 1
                    return False
                # 门前对齐容差 14px，第 1~2 次未切图说明可能在门边缘 15~25px（如 err_x=-14px）
                # 小范围向门轴外/内轻移 0.14s 后再按 UP
                self.portal_wiggle_dir = "left" if (self.portal_retries % 2 == 1) else "right"
                self.driver.key_down(self.portal_wiggle_dir)
                self.portal_wiggle_until = now + 0.12
                self._set_phase("PORTAL_WIGGLE", now)
            return True

        if self.phase == "PORTAL_WIGGLE":
            if self.map_probe is not None:
                hit = self.map_probe.poll()
                if hit is not None:
                    self._release_portal_keys()
                    self._set_phase("WAIT_MAP_CHANGE", now)
                    return True
            if now >= self.portal_wiggle_until:
                self.driver.key_up(self.portal_wiggle_dir)
                self._portal_settle_until = 0.0
                self._portal_pulse_wait = 0.0
                self._set_phase("ALIGN_PORTAL", now)
            return True

        return True

    def run(self) -> Dict[str, Any]:
        from src.vision.debug_overlay import DebugViewer

        if self.preview:
            try:
                self.viewer = DebugViewer(preview=True, scale=0.6, log=self.log)
                self.viewer.start()
            except Exception as exc:
                self.log(f"[预览] 启动失败（忽略）：{exc}")
                self.viewer = None

        self.player_worker = _PlayerAnchorWorker(self._latest_frame, self.player_model, hz=8.0, log=self.log).start()
        self.map_probe = _VisualMapChangeProbe(self._latest_frame, self.catalog, log=self.log).start()
        # 40Hz 控制主循环，不堵塞
        self._load_map_stack(self.tour_maps[0])
        # 切换前检查当前实际所在地图
        self._set_phase("SETTLE_MAP", time.perf_counter())

        t_end = time.perf_counter() + self.max_seconds
        period = 1.0 / 40.0
        try:
            while time.perf_counter() < t_end:
                t0 = time.perf_counter()
                frame = self.cap.capture_frame()
                if frame is not None:
                    with self._last_frame_lock:
                        self._last_frame = frame
                    self._update_localization(frame, t0)
                if not self._tick(t0):
                    break
                if self.viewer is not None and frame is not None:
                    try:
                        extra = {
                            "target_pid": self.cur_hop.src_pid if self.cur_hop else None,
                            "patrol_target": self.cur_hop.portal_x if self.cur_hop else None,
                            "map_id": self.cur_map,
                        }
                        self.viewer.submit(frame, None, f"TOUR:{self.phase}:{self.cur_map}",
                                           self.path_fsm, [], 40.0, extra)
                    except Exception:
                        pass
                rest = period - (time.perf_counter() - t0)
                if rest > 0:
                    time.sleep(rest)
        finally:
            self._release_portal_keys()
            if self.path_fsm is not None:
                try:
                    self.path_fsm.abort("退出清理")
                except Exception:
                    pass
            try:
                self.driver.release_all_keys()
            except Exception:
                pass
            if self.sensor is not None:
                self.sensor.stop()
            if self.map_probe is not None:
                self.map_probe.stop()
            if self.player_worker is not None:
                self.player_worker.stop()
            if self.viewer is not None:
                self.viewer.stop()
            if self._fp is not None:
                self._fp.close()

        return self.summary()

    def summary(self) -> Dict[str, Any]:
        loc_stats = {}
        for mid in sorted(set(self.err_x_by_map) | set(self.err_y_by_map)):
            exs = self.err_x_by_map.get(mid, [])
            eys = self.err_y_by_map.get(mid, [])
            pids = self.pid_hit_by_map.get(mid, [])
            loc_stats[str(mid)] = {
                "samples": len(exs),
                "err_x_mean": round(statistics.mean(exs), 1) if exs else None,
                "err_x_abs_p95": round(sorted(abs(x) for x in exs)[int(len(exs) * 0.95) - 1], 1) if exs else None,
                "err_y_mean": round(statistics.mean(eys), 1) if eys else None,
                "pid_hit_rate": round(sum(pids) / len(pids), 3) if pids else None,
            }
        return {
            "home_map": self.home_map,
            "planned_maps": self.tour_maps,
            "visited_maps": self.visited_maps,
            "unique_visited": len(set(self.visited_maps)),
            "returned_home": bool(self.visited_maps and self.visited_maps[-1] == self.home_map and self.hop_fail == 0 and self.tour_idx + 1 >= len(self.tour_maps)),
            "hop_ok": self.hop_ok,
            "hop_fail": self.hop_fail,
            "yolo_hits": int(self.player_worker.hits) if self.player_worker is not None else 0,
            "loc_stats": loc_stats,
            "jsonl": self.jsonl_path,
        }


def _wake_if_screensaver(src: UvcFrameSource, driver: Any, log=print) -> None:
    f = src.read_wait(4.0)
    if f is None or float(f.mean()) >= 8.0:
        return
    log(f"[唤醒] 检测到黑屏/屏保（亮度={f.mean():.1f}），发送 shift + 轻微鼠标唤醒")
    try:
        driver.press_key("shift")
        if hasattr(driver, "mouse_move"):
            driver.mouse_move(20, 0)
            time.sleep(0.15)
            driver.mouse_move(-20, 0)
    except Exception:
        pass
    time.sleep(0.8)


def main() -> int:
    ap = argparse.ArgumentParser(description="双机纯视觉金银岛巡游器 + 旁路内存真值审计")
    ap.add_argument("--preset", choices=("smoke", "five_towns", ""), default="smoke")
    ap.add_argument("--all", action="store_true", help="覆盖全部强连通带小地图金银岛地图并返回明珠港")
    ap.add_argument("--skip-maps", default="", help="逗号分隔：配合 --all 跳过已验收地图（仍保留在邻接图中供最短路与回程）")
    ap.add_argument("--maps", default="", help="逗号分隔的显式地图序列，例如 104000000,104010000,104000000")
    ap.add_argument("--map-dir", default=DEFAULT_BEIDOU_MAP_DIR)
    ap.add_argument("--serial-port", default="COM3")
    ap.add_argument("--serial-baud", type=int, default=921600)
    ap.add_argument("--uvc-device", type=int, default=0)
    ap.add_argument("--crop", default="", help="留空则首帧自动框选，失败回退 348,104,1229,767")
    ap.add_argument("--mem-url", default=DEFAULT_MEM_URL)
    ap.add_argument("--no-mem-audit", action="store_true")
    ap.add_argument("--feet-offset", type=float, default=DEFAULT_FEET_OFFSET)
    ap.add_argument("--x-offset", type=float, default=DEFAULT_X_OFFSET)
    ap.add_argument("--seconds", type=float, default=240.0)
    ap.add_argument("--preview", action="store_true", default=True)
    ap.add_argument("--no-preview", action="store_true")
    args = ap.parse_args()

    preview = bool(args.preview and not args.no_preview)
    ts = time.strftime("%Y%m%d_%H%M%S")
    log_dir = os.path.join(ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)
    jsonl_path = os.path.join(log_dir, f"victoria_tour_{ts}.jsonl")
    txt_path = os.path.join(log_dir, f"victoria_tour_{ts}.log")
    log_fp = open(txt_path, "a", encoding="utf-8", buffering=1)

    def log(msg: str) -> None:
        line = time.strftime("[%H:%M:%S] ") + str(msg)
        print(line, flush=True)
        try:
            log_fp.write(line + "\n")
        except Exception:
            pass

    catalog = BeiDouMapCatalog(args.map_dir, log=log)
    adj_for_replan: Optional[Dict[int, List[PortalHop]]] = None
    target_set_for_replan: List[int] = []
    if args.maps.strip():
        tour_maps = [int(x.strip()) for x in args.maps.split(",") if x.strip()]
    elif args.all:
        scc, adj_for_replan = discover_victoria_scc(catalog, DEFAULT_HOME_MAP)
        skip_set = {int(x.strip()) for x in args.skip_maps.split(",") if x.strip()} if args.skip_maps.strip() else set()
        target_set_for_replan = [m for m in scc if m not in skip_set] or [DEFAULT_HOME_MAP]
        if skip_set:
            log(f"[行程] --skip-maps 跳过 {len(skip_set & set(scc))} 张，剩余目标 {len(target_set_for_replan)} 张（仍保留全图邻接）")
        tour_maps = build_tour_sequence(
            adj_for_replan,
            DEFAULT_HOME_MAP,
            target_set_for_replan,
            return_home=True,
            catalog=catalog,
        )
    elif args.preset == "five_towns":
        _, adj_for_replan = discover_victoria_scc(catalog, DEFAULT_HOME_MAP)
        target_set_for_replan = list(FIVE_TOWNS_ORDER)
        tour_maps = build_five_towns_route(adj_for_replan, DEFAULT_HOME_MAP)
    else:
        smoke_targets = build_smoke_maps(catalog, DEFAULT_HOME_MAP)
        adj_for_replan = build_portal_adjacency(catalog, smoke_targets)
        target_set_for_replan = list(smoke_targets)
        tour_maps = build_tour_sequence(adj_for_replan, DEFAULT_HOME_MAP, smoke_targets, return_home=True)

    log(f"[行程] 计划经过 {len(tour_maps)} 跳（覆盖 {len(set(tour_maps))} 张图）: {tour_maps[:20]}" + (" ..." if len(tour_maps) > 20 else ""))
    log(f"[参数] 锁定 teleport=OFF speed=100 jump=100 feet_offset={args.feet_offset:.1f} x_offset={args.x_offset:.1f} preview={preview}")

    serial_raw = SerialHidSink(args.serial_port, args.serial_baud, log=log).start()
    driver = KeyScheduler(serial_raw, min_pulse_ms=38, min_repress_ms=38, log=log)

    raw_src = UvcFrameSource(
        device_index=args.uvc_device,
        width=1920,
        height=1080,
        fps=60,
        fourcc="MJPG",
        auto_crop=(not bool(args.crop.strip())),
        crop=(args.crop.strip() or (348, 104, 1229, 767)),
        output_size=(1366, 768),
        buffersize=1,
        log=log,
    ).start()
    mem_obs = None
    try:
        _wake_if_screensaver(raw_src, serial_raw, log=log)
        f0 = raw_src.read_wait(6.0)
        if f0 is None:
            log("[失败] 无法读取 UVC 首帧")
            return 2
        if not args.crop.strip() and raw_src._auto_crop_rect is None:
            rect = detect_game_client_rect(f0)
            log(f"[UVC] 首帧二次检测裁框: {rect}")
        log(f"[UVC] 首帧={f0.shape[1]}x{f0.shape[0]} auto_crop_rect={raw_src._auto_crop_rect} crop={raw_src.crop}")

        # 纯视觉核对启动地图（不读取内存）
        start_ocr = _fast_detect_map_id(f0)
        log(f"[视觉启动校验] OCR={start_ocr} 计划起点={tour_maps[0]}")
        if start_ocr and start_ocr != tour_maps[0] and not args.maps.strip() and adj_for_replan is not None:
            if args.preset == "five_towns" and not args.all and start_ocr in adj_for_replan:
                tour_maps = build_five_towns_route(adj_for_replan, start_ocr)
            else:
                tour_maps = replan_tour_from_start(
                    adj_for_replan, start_ocr, target_set_for_replan,
                    return_home=True, catalog=catalog,
                )
            log(f"[视觉启动校验] 已按邻接图重算路线（{len(tour_maps)} 跳）：{tour_maps[:12]}")

        if not args.no_mem_audit and args.mem_url:
            mem_obs = _MemoryAuditObserver(args.mem_url, hz=10.0).start()
            log(f"[审计] 旁路内存真值已启动（仅日志对照）：{args.mem_url}")

        cap = RemoteScreenCapture(raw_src, log=log)
        runner = VictoriaTourRunner(
            catalog=catalog,
            cap=cap,
            driver=driver,
            tour_maps=tour_maps,
            mem_obs=mem_obs,
            feet_offset=args.feet_offset,
            x_offset=args.x_offset,
            preview=preview,
            log=log,
            jsonl_path=jsonl_path,
            max_seconds=args.seconds,
        )
        runner._adj_all = adj_for_replan
        runner._targets_all = list(target_set_for_replan)
        res = runner.run()
        log("[汇总] " + json.dumps(res, ensure_ascii=False))
        return 0 if res.get("returned_home") else 1
    finally:
        if mem_obs is not None:
            mem_obs.stop()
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
