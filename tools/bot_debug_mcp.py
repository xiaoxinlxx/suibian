"""bot_debug_mcp.py - 冒险岛挂机主程序实机联调与诊断 MCP Server（stdio JSON-RPC 2.0, 2024-11-05）。

设计目的：
  让外部 AI（Antigravity / Cursor / Claude Desktop 等）通过标准 MCP 工具直接观测与驱动
  本仓库**真实主程序**（`tools/run_grind.py` 与 `tools/bench_rope_grab_dual.py`），
  避免 AI 另起临时脚本脱离真实链路：
    1. `get_live_state`          ：只读读取 `logs/live_telemetry.json`，零侵入查看实时坐标/状态/卡顿；
    2. `get_recent_logs`         ：读取最新 `grind_*.log` / `rope_bench_*.log` 尾部并自动提取卡住/失败摘要；
    3. `inspect_map_topology`    ：离线查询指定地图平台/梯绳/动作边精确几何（核对起跳点/落点/台宽）；
    4. `simulate_jump_arc`       ：调用 `src/engine/jump_model.py` 离线校验抛物线跳台/斜跳可达性；
    5. `run_real_grind_test`     ：受控拉起真实 `tools/run_grind.py`（强制有界时长 + 互斥防冲突 + 自动日志归因）；
    6. `run_real_rope_bench`     ：受控拉起真实 `tools/bench_rope_grab_dual.py`（双机爬绳闭环压测 + JSONL 汇总）；
    7. `analyze_rope_bench_jsonl`：解析任意 `logs/rope_bench_*.jsonl` 输出成功率、1-shot 率与失败分桶；
    8. `stop_active_run`         ：安全终止当前由 MCP 拉起的实机测试进程。

启动方式（MCP Client stdio 配置）：
  command: C:\\Users\\admin\\Desktop\\TLZ\\The_Hand_of_the_Discussion_Group\\.venv\\Scripts\\python.exe
  args:    ["C:\\Users\\admin\\Desktop\\TLZ\\The_Hand_of_the_Discussion_Group\\tools\\bot_debug_mcp.py"]
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "maple-bot-debug-mcp", "version": "1.0.0"}

_PROC_LOCK = threading.Lock()
_ACTIVE_PROC: Optional[subprocess.Popen] = None
_ACTIVE_CMD: str = ""


def _venv_python() -> str:
    cand = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
    return cand if os.path.isfile(cand) else sys.executable


def _load_config() -> Dict[str, Any]:
    path = os.path.join(ROOT, "config.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _latest_file(pattern: str) -> Optional[str]:
    files = glob.glob(os.path.join(ROOT, pattern))
    if not files:
        return None
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return files[0]


def _resolve_log_path(path: str, kind: str = "grind") -> Optional[str]:
    text = str(path or "").strip()
    if text:
        full = text if os.path.isabs(text) else os.path.join(ROOT, text)
        return full if os.path.isfile(full) else None
    pat = "logs/rope_bench_*.log" if kind == "rope_bench" else "logs/grind_*.log"
    return _latest_file(pat)


def summarize_grind_log_text(text: str) -> Dict[str, Any]:
    """从 run_grind 日志提取结构化卡点/失败信号，便于 AI 快速定位根因。"""
    lines = text.splitlines()
    edge_fails: Counter = Counter()
    blacklists: Counter = Counter()
    climb_aborts: Counter = Counter()
    walk_wall_hits = 0
    walk_timeouts = 0
    anchor_resets = 0
    last_vision = ""
    last_control = ""
    last_plan = ""

    re_edge_fail = re.compile(r"\[pathfsm\]\s+边失败\s+(\([^)]+\))：([^（\n]+)")
    re_blacklist = re.compile(r"\[pathfsm\]\s+边\s+(\([^)]+\))\s+连续失败\s+(\d+)\s+次\s*→\s*拉黑")
    re_climb_abort = re.compile(r"\[climb\]\s+中止\s+(.+)")

    for ln in lines:
        m = re_edge_fail.search(ln)
        if m:
            edge_fails[f"{m.group(1)} | {m.group(2).strip()}"] += 1
        m2 = re_blacklist.search(ln)
        if m2:
            blacklists[m2.group(1)] = max(blacklists[m2.group(1)], int(m2.group(2)))
        m3 = re_climb_abort.search(ln)
        if m3:
            climb_aborts[m3.group(1).strip()] += 1
        if "WALK 撞墙/顶边" in ln:
            walk_wall_hits += 1
        if "走位超时" in ln:
            walk_timeouts += 1
        if "连续 6 次定位失败" in ln or "连续 6 次未检出人物框" in ln:
            anchor_resets += 1
        if "[vision] 均值/P95" in ln:
            last_vision = ln.strip()
        if "[control] tick" in ln:
            last_control = ln.strip()
        if "[pathfsm] 规划 " in ln:
            last_plan = ln.strip()

    return {
        "total_lines": len(lines),
        "edge_failures_top": edge_fails.most_common(10),
        "blacklisted_edges": dict(blacklists),
        "climb_aborts": dict(climb_aborts),
        "walk_wall_hits": walk_wall_hits,
        "walk_timeouts": walk_timeouts,
        "anchor_resets": anchor_resets,
        "last_plan": last_plan,
        "last_vision": last_vision,
        "last_control": last_control,
    }


def analyze_rope_jsonl_file(jsonl_path: str) -> Dict[str, Any]:
    """解析双机爬绳压测 JSONL，返回成功率、1-shot 率、失败分桶与建议。"""
    if not jsonl_path or not os.path.isfile(jsonl_path):
        return {"ok": False, "error": f"JSONL 不存在: {jsonl_path}"}
    records: List[Dict[str, Any]] = []
    with open(jsonl_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    records.append(obj)
            except json.JSONDecodeError:
                continue
    if not records:
        return {"ok": True, "jsonl_path": jsonl_path, "rounds": 0, "note": "无有效轮次记录"}

    total = len(records)
    ok_cnt = sum(1 for r in records if r.get("ok") or r.get("success"))
    one_shot = sum(
        1 for r in records
        if (r.get("ok") or r.get("success")) and int(r.get("retries", r.get("attempts", 1)) or 0) <= 1
    )
    knockbacks = sum(1 for r in records if r.get("knockback_interrupted") or r.get("failure_class") == "knockback_interrupted")
    fail_buckets: Counter = Counter()
    for r in records:
        if not (r.get("ok") or r.get("success")):
            bucket = str(r.get("failure_class") or r.get("reason") or "unknown").strip()
            fail_buckets[bucket] += 1

    non_kb_total = max(1, total - knockbacks)
    return {
        "ok": True,
        "jsonl_path": os.path.relpath(jsonl_path, ROOT),
        "rounds": total,
        "success_count": ok_cnt,
        "success_rate": round(ok_cnt / total, 4),
        "pure_non_knockback_rate": round(ok_cnt / non_kb_total, 4),
        "one_shot_count": one_shot,
        "one_shot_rate": round(one_shot / total, 4),
        "knockback_interrupted": knockbacks,
        "failure_buckets": dict(fail_buckets.most_common(12)),
    }


# ---------------- Tool Handlers ----------------

def tool_get_live_state(args: Dict[str, Any]) -> Dict[str, Any]:
    _ = args
    tel_path = os.path.join(ROOT, "logs", "live_telemetry.json")
    if not os.path.isfile(tel_path):
        return {"ok": False, "running": False, "error": "logs/live_telemetry.json 不存在（主程序未启动或未开启遥测）"}
    mtime = os.path.getmtime(tel_path)
    age_sec = round(max(0.0, time.time() - mtime), 3)
    try:
        with open(tel_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        return {"ok": False, "error": f"读取遥测失败: {exc}", "age_sec": age_sec}
    return {
        "ok": True,
        "running": age_sec <= 3.5,
        "age_sec": age_sec,
        "telemetry": data,
    }


def tool_get_recent_logs(args: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(args.get("kind") or "grind").strip().lower()
    tail_lines = max(10, min(400, int(args.get("tail_lines", 120) or 120)))
    log_path = _resolve_log_path(str(args.get("path") or ""), kind=kind)
    if not log_path:
        return {"ok": False, "error": f"未找到 {kind} 日志文件"}
    with open(log_path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    lines = text.splitlines()
    summary = summarize_grind_log_text(text)
    return {
        "ok": True,
        "log_path": os.path.relpath(log_path, ROOT),
        "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(log_path))),
        "summary": summary,
        "tail": "\n".join(lines[-tail_lines:]),
    }


def tool_inspect_map_topology(args: Dict[str, Any]) -> Dict[str, Any]:
    map_id = int(args.get("map_id", 0) or 0)
    if map_id <= 0:
        return {"ok": False, "error": "请提供有效的 map_id（例如 101030111 / 211040000）"}
    focus_pid = args.get("focus_pid")
    focus_pid = int(focus_pid) if focus_pid is not None else None

    cfg = _load_config()
    from src.engine.platform_graph import PlatformGraphBuilder
    from src.vision.offline_maps import load_map_dict

    map_dict, source = load_map_dict(map_id, [], allow_wz=False, unity_roots=[], allow_unity=False)
    graph = PlatformGraphBuilder.build_from_map_dict(
        map_dict,
        merge_short_platforms=True,
        movement_speed_percent=float(cfg.get("movement_speed_percent", 100) or 100),
        jump_power_percent=float(cfg.get("jump_power_percent", 100) or 100),
    )

    nodes = []
    for pid, n in sorted(graph.nodes.items()):
        if focus_pid is not None and abs(int(pid) - focus_pid) > 5:
            continue
        nodes.append({
            "id": int(pid),
            "x_min": round(float(n.x_min), 1),
            "x_max": round(float(n.x_max), 1),
            "width": round(float(n.x_max) - float(n.x_min), 1),
            "y": round(float(n.y), 1),
        })

    ladders = []
    for lid, lr in sorted((getattr(graph, "ladder_ropes", None) or {}).items()):
        ladders.append({
            "id": int(lid),
            "x": round(float(lr.x), 1),
            "y1": round(float(lr.y1), 1),
            "y2": round(float(lr.y2), 1),
            "height": round(float(lr.y2) - float(lr.y1), 1),
        })

    edges = []
    if focus_pid is not None:
        for e in graph.get_edges_from(focus_pid) or []:
            edges.append({
                "from_id": int(e.from_id),
                "to_id": int(e.to_id),
                "action": str(e.action),
                "takeoff_x": round(float(getattr(e, "takeoff_x", getattr(e, "trigger_x", 0.0)) or 0.0), 1),
                "landing_x": round(float(getattr(e, "landing_x", 0.0) or 0.0), 1),
                "ladder_id": getattr(e, "ladder_id", None),
            })

    return {
        "ok": True,
        "map_id": map_id,
        "source": source,
        "platform_count": len(graph.nodes),
        "ladder_count": len(ladders),
        "calibration": (cfg.get("minimap_calibration") or {}).get(str(map_id)),
        "nodes": nodes,
        "ladders": ladders,
        "edges_from_focus": edges,
    }


def tool_simulate_jump_arc(args: Dict[str, Any]) -> Dict[str, Any]:
    from src.engine.jump_model import landing_time_for_dy, peak_height, physics_for, reach_test

    cfg = _load_config()
    jp = float(args.get("jump_power_pct", cfg.get("jump_power_percent", 100)) or 100)
    sp = float(args.get("speed_pct", cfg.get("movement_speed_percent", 100)) or 100)
    x0 = float(args["x0"])
    y0 = float(args["y0"])
    target_y = float(args["target_y"])
    x_min = float(args["target_x_min"])
    x_max = float(args["target_x_max"])
    direction = str(args.get("direction", "right")).strip().lower()

    p = physics_for(jump_power_pct=jp, speed_pct=sp)
    vx = 0.0 if direction == "up" else (-p.walk_speed if direction == "left" else p.walk_speed)
    ok, detail = reach_test(x0, y0, vx, target_y, (x_min, x_max), p=p)
    t_desc = landing_time_for_dy(target_y - y0, p=p)
    return {
        "ok": True,
        "reachable": bool(ok),
        "jump_power_pct": jp,
        "speed_pct": sp,
        "walk_speed": round(p.walk_speed, 2),
        "peak_height": round(peak_height(p=p), 2),
        "landing_time_sec": None if t_desc is None else round(t_desc, 4),
        "detail": detail,
    }


def _run_managed_subprocess(cmd: List[str], timeout_sec: float) -> Tuple[int, str, str, bool]:
    global _ACTIVE_PROC, _ACTIVE_CMD
    with _PROC_LOCK:
        if _ACTIVE_PROC is not None and _ACTIVE_PROC.poll() is None:
            raise RuntimeError(f"已有运行中的实机任务（{_ACTIVE_CMD}），请先等待完成或调用 stop_active_run")
        proc = subprocess.Popen(
            cmd,
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        _ACTIVE_PROC = proc
        _ACTIVE_CMD = " ".join(cmd[:4])

    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout_sec)
        rc = int(proc.returncode or 0)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        rc = int(proc.returncode if proc.returncode is not None else -15)
    finally:
        with _PROC_LOCK:
            if _ACTIVE_PROC is proc:
                _ACTIVE_PROC = None
                _ACTIVE_CMD = ""
    return rc, out, err, timed_out


def tool_run_real_grind_test(args: Dict[str, Any]) -> Dict[str, Any]:
    map_id = int(args.get("map_id", 0) or 0)
    if map_id <= 0:
        return {"ok": False, "error": "请提供有效的 map_id"}
    seconds = max(5, min(300, int(args.get("seconds", 30) or 30)))
    home_pid = args.get("home_pid")
    grind_mode = str(args.get("grind_mode") or "patrol").strip()
    dry_run = bool(args.get("dry_run", False))
    capture_source = str(args.get("capture_source") or "uvc").strip()
    input_sink = str(args.get("input_sink") or "serial").strip()
    serial_port = str(args.get("serial_port") or "COM3").strip()

    cmd = [
        _venv_python(),
        os.path.join(ROOT, "tools", "run_grind.py"),
        "--map", str(map_id),
        "--seconds", str(seconds),
        "--grind-mode", grind_mode,
        "--no-preview",
        "--capture-source", capture_source,
        "--input-sink", input_sink,
        "--serial-port", serial_port,
    ]
    if home_pid is not None:
        cmd += ["--home-pid", str(int(home_pid))]
    if dry_run:
        cmd.append("--dry-run")

    before_log = _latest_file("logs/grind_*.log")
    before_mtime = os.path.getmtime(before_log) if before_log else 0.0

    try:
        rc, out, err, timed_out = _run_managed_subprocess(cmd, timeout_sec=float(seconds) + 45.0)
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}

    after_log = _latest_file("logs/grind_*.log")
    log_summary: Dict[str, Any] = {}
    log_rel = ""
    if after_log and os.path.getmtime(after_log) >= before_mtime:
        log_rel = os.path.relpath(after_log, ROOT)
        with open(after_log, encoding="utf-8", errors="replace") as f:
            log_summary = summarize_grind_log_text(f.read())

    return {
        "ok": rc == 0 and not timed_out,
        "returncode": rc,
        "timed_out": timed_out,
        "log_path": log_rel,
        "summary": log_summary,
        "stdout_tail": "\n".join(out.splitlines()[-30:]),
        "stderr_tail": "\n".join(err.splitlines()[-20:]),
    }


def tool_run_real_rope_bench(args: Dict[str, Any]) -> Dict[str, Any]:
    map_id = int(args.get("map_id", 211040000) or 211040000)
    rounds = max(1, min(50, int(args.get("rounds", 10) or 10)))
    ladder_id = args.get("ladder_id")
    dry_run = bool(args.get("dry_run", False))
    momentum_dynamic = bool(args.get("momentum_dynamic", True))
    golden_diag = bool(args.get("golden_diag", False))
    serial_port = str(args.get("serial_port") or "COM3").strip()

    ts = time.strftime("%Y%m%d_%H%M%S")
    jsonl_rel = os.path.join("logs", f"rope_bench_{map_id}_{ts}_mcp.jsonl")
    jsonl_abs = os.path.join(ROOT, jsonl_rel)

    cmd = [
        _venv_python(),
        os.path.join(ROOT, "tools", "bench_rope_grab_dual.py"),
        "--map", str(map_id),
        "--rounds", str(rounds),
        "--jsonl", jsonl_abs,
        "--capture-source", "uvc",
        "--input-sink", "serial",
        "--serial-port", serial_port,
    ]
    if ladder_id is not None:
        cmd += ["--ladder-id", str(int(ladder_id))]
    if dry_run:
        cmd.append("--dry-run")
    if not momentum_dynamic:
        cmd.append("--no-momentum-dynamic")
    if golden_diag:
        cmd.append("--golden-diag")

    timeout_sec = max(90.0, float(rounds) * 35.0)
    try:
        rc, out, err, timed_out = _run_managed_subprocess(cmd, timeout_sec=timeout_sec)
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}

    analysis = analyze_rope_jsonl_file(jsonl_abs) if os.path.isfile(jsonl_abs) else {}
    return {
        "ok": rc == 0 and not timed_out,
        "returncode": rc,
        "timed_out": timed_out,
        "jsonl_path": jsonl_rel.replace("\\", "/"),
        "analysis": analysis,
        "stdout_tail": "\n".join(out.splitlines()[-30:]),
        "stderr_tail": "\n".join(err.splitlines()[-20:]),
    }


def tool_analyze_rope_bench_jsonl(args: Dict[str, Any]) -> Dict[str, Any]:
    path = str(args.get("path") or "").strip()
    if path:
        full = path if os.path.isabs(path) else os.path.join(ROOT, path)
    else:
        full = _latest_file("logs/rope_bench_*.jsonl") or ""
    return analyze_rope_jsonl_file(full)


def tool_stop_active_run(args: Dict[str, Any]) -> Dict[str, Any]:
    _ = args
    with _PROC_LOCK:
        proc = _ACTIVE_PROC
        cmd_desc = _ACTIVE_CMD
    if proc is None or proc.poll() is not None:
        return {"ok": True, "stopped": False, "note": "当前无正在运行的 MCP 实机任务"}
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
    return {"ok": True, "stopped": True, "command": cmd_desc}


def tool_evaluate_run_gate(args: Dict[str, Any]) -> Dict[str, Any]:
    """C-432: 评估最新或指定实机运行是否通过验收门禁并对比基线。"""
    from src.core.acceptance_gate import GateConfig, evaluate_grind_run

    log_path = _resolve_log_path(str(args.get("log_path") or ""), kind="grind")
    rope_raw = str(args.get("rope_jsonl_path") or "").strip()
    if rope_raw:
        rope_path = rope_raw if os.path.isabs(rope_raw) else os.path.join(ROOT, rope_raw)
    else:
        rope_path = None
    tele_path = os.path.join(ROOT, "logs", "live_telemetry.json")
    if not os.path.isfile(tele_path):
        tele_path = None
    cfg = GateConfig(
        min_elapsed_sec=float(args.get("min_elapsed_sec", 60.0)),
        min_climb_success_rate=float(args.get("min_climb_success_rate", 0.85)),
    )
    res = evaluate_grind_run(
        log_path=log_path,
        telemetry_path=tele_path,
        rope_jsonl_path=rope_path,
        config=cfg,
        gates_dir=os.path.join(ROOT, "logs", "gates"),
        update_baseline=bool(args.get("update_baseline", False)),
    )
    payload = res.to_dict()
    payload["ok"] = True
    return payload


# ---------------- Tool Registry & MCP Protocol ----------------

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "get_live_state",
        "description": "只读读取 logs/live_telemetry.json，获取当前运行中主程序的实时世界坐标、平台 ID、状态机相位、PathFSM 边与耗时。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_recent_logs",
        "description": "读取最新（或指定）实机日志文件尾部，并自动统计边失败 Top10、拉黑边、爬绳中止、撞墙与走位超时次数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["grind", "rope_bench"], "default": "grind"},
                "path": {"type": "string", "description": "可选相对/绝对日志路径；留空则取最新日志"},
                "tail_lines": {"type": "integer", "default": 120},
            },
        },
    },
    {
        "name": "inspect_map_topology",
        "description": "离线查询指定地图的平台几何、梯绳坐标、小地图校准项，以及从 focus_pid 出发的所有动作边（含 takeoff_x/landing_x）。",
        "inputSchema": {
            "type": "object",
            "required": ["map_id"],
            "properties": {
                "map_id": {"type": "integer"},
                "focus_pid": {"type": "integer", "description": "可选关注平台 ID，返回周边平台及该平台出发的边"},
            },
        },
    },
    {
        "name": "simulate_jump_arc",
        "description": "调用 src/engine/jump_model.py 离线验证给定移速/跳跃力与起跳点能否通过抛物线落到目标平台。",
        "inputSchema": {
            "type": "object",
            "required": ["x0", "y0", "target_y", "target_x_min", "target_x_max"],
            "properties": {
                "x0": {"type": "number"},
                "y0": {"type": "number"},
                "target_y": {"type": "number"},
                "target_x_min": {"type": "number"},
                "target_x_max": {"type": "number"},
                "direction": {"type": "string", "enum": ["left", "right", "up"], "default": "right"},
                "jump_power_pct": {"type": "number"},
                "speed_pct": {"type": "number"},
            },
        },
    },
    {
        "name": "run_real_grind_test",
        "description": "拉起仓库真实主程序 tools/run_grind.py 进行有界实机测试（带超时保护与互斥锁），结束后自动返回日志路径与卡点归因摘要。",
        "inputSchema": {
            "type": "object",
            "required": ["map_id"],
            "properties": {
                "map_id": {"type": "integer"},
                "home_pid": {"type": "integer"},
                "seconds": {"type": "integer", "default": 30, "minimum": 5, "maximum": 300},
                "grind_mode": {"type": "string", "default": "patrol"},
                "dry_run": {"type": "boolean", "default": False},
                "capture_source": {"type": "string", "default": "uvc"},
                "input_sink": {"type": "string", "default": "serial"},
                "serial_port": {"type": "string", "default": "COM3"},
            },
        },
    },
    {
        "name": "run_real_rope_bench",
        "description": "拉起真实双机闭环爬绳压测 tools/bench_rope_grab_dual.py（最多 50 轮），自动解析产出 JSONL 返回总成功率、1-shot 率与失败分类。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "map_id": {"type": "integer", "default": 211040000},
                "ladder_id": {"type": "integer"},
                "rounds": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
                "dry_run": {"type": "boolean", "default": False},
                "momentum_dynamic": {"type": "boolean", "default": True},
                "golden_diag": {"type": "boolean", "default": False},
                "serial_port": {"type": "string", "default": "COM3"},
            },
        },
    },
    {
        "name": "analyze_rope_bench_jsonl",
        "description": "解析指定或最新的 logs/rope_bench_*.jsonl，输出总成功率、去击退纯算法成功率、1-shot 率与失败桶统计。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "可选 JSONL 路径；留空取最新"},
            },
        },
    },
    {
        "name": "stop_active_run",
        "description": "安全终止当前由 MCP 拉起的实机测试进程。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "evaluate_run_gate",
        "description": "C-432 实机验收门禁：汇总日志、遥测与可选爬绳压测 JSONL，输出 PASSED/REJECTED 判定与基线对比并落盘 logs/gates/。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "log_path": {"type": "string", "description": "可选 grind 日志路径；留空取最新"},
                "rope_jsonl_path": {"type": "string", "description": "可选爬绳压测 JSONL 路径"},
                "min_elapsed_sec": {"type": "number", "default": 60.0},
                "min_climb_success_rate": {"type": "number", "default": 0.85},
                "update_baseline": {"type": "boolean", "default": False},
            },
        },
    },
]

HANDLERS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "get_live_state": tool_get_live_state,
    "get_recent_logs": tool_get_recent_logs,
    "inspect_map_topology": tool_inspect_map_topology,
    "simulate_jump_arc": tool_simulate_jump_arc,
    "run_real_grind_test": tool_run_real_grind_test,
    "run_real_rope_bench": tool_run_real_rope_bench,
    "analyze_rope_bench_jsonl": tool_analyze_rope_bench_jsonl,
    "stop_active_run": tool_stop_active_run,
    "evaluate_run_gate": tool_evaluate_run_gate,
}


def handle_rpc_request(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """处理单条 MCP JSON-RPC 2.0 请求；通知消息（无 id）返回 None。"""
    req_id = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        fn = HANDLERS.get(name)
        if fn is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {name}"},
            }
        try:
            payload = fn(arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": not bool(payload.get("ok", True)),
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_rpc_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
