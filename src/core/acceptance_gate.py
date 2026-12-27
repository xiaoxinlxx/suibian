"""C-434: 实机验收门禁（Acceptance Gate）与 256MB 事件截图配额管理。

设计要点：
- 纯 Python 标准库实现，零新增第三方依赖，零 Win32 API（满足双机隔离边界）。
- 汇总 tools/bot_debug_mcp.py 的日志摘要、logs/live_telemetry.json 与可选
  logs/rope_bench_*.jsonl，输出结构化 PASSED / REJECTED 报告到 logs/gates/。
- 支持与 logs/gates/baseline.json 对比并按需更新基线；不通过时写入
  *.rejected.json 防止劣化参数污染基线。
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


@dataclass
class GateConfig:
    """实机回归门禁阈值（可通过 config.json 或参数覆盖）。"""

    max_anchor_resets: int = 2
    max_blacklisted_edges: int = 0
    max_walk_timeouts: int = 3
    max_climb_aborts: int = 2
    min_climb_success_rate: float = 0.85
    min_elapsed_sec: float = 60.0
    max_vision_dropout_ratio: float = 0.03
    allow_dead: bool = False
    require_locate_ok: bool = False


@dataclass
class GateResult:
    """单次实机验收门禁结果。"""

    status: str  # "PASSED" | "REJECTED"
    passed: bool
    timestamp: str
    metrics: Dict[str, Any] = field(default_factory=dict)
    failed_reasons: List[str] = field(default_factory=list)
    baseline_diff: Dict[str, Any] = field(default_factory=dict)
    report_path: str = ""
    baseline_updated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """原子写 JSON，避免并发读到半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def append_event_log(log_path: Path, message: str) -> None:
    """追加写入不轮转的持久化事件日志（chat_history / party_events 等）。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"[{stamp}] {message}\n")


def summarize_grind_log_text(text: str) -> Dict[str, Any]:
    """与 tools/bot_debug_mcp.py 同口径的日志解析器，提取结构化卡点指标。"""
    lines = text.splitlines()
    edge_fails: Counter = Counter()
    blacklists: Counter = Counter()
    climb_aborts: Counter = Counter()
    walk_wall_hits = 0
    walk_timeouts = 0
    anchor_resets = 0
    unhandled_errors = 0
    stationary_failures = 0

    re_edge_fail = re.compile(r"\[pathfsm\]\s+边失败\s+(\([^)]+\))：([^（\n]+)")
    re_blacklist = re.compile(
        r"\[pathfsm\]\s+边\s+(\([^)]+\))\s+连续失败\s+(\d+)\s+次\s*→\s*拉黑"
    )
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
        if "stationary recovery failed" in ln or "脱困失败" in ln:
            stationary_failures += 1
        if "Traceback (most recent call last):" in ln:
            unhandled_errors += 1

    return {
        "total_lines": len(lines),
        "edge_fail_total": sum(edge_fails.values()),
        "edge_failures_top": edge_fails.most_common(10),
        "blacklisted_edges": len(blacklists),
        "blacklists": dict(blacklists),
        "climb_abort_total": sum(climb_aborts.values()),
        "climb_aborts_top": climb_aborts.most_common(10),
        "walk_wall_hits": walk_wall_hits,
        "walk_timeouts": walk_timeouts,
        "anchor_resets": anchor_resets,
        "stationary_failures": stationary_failures,
        "unhandled_errors": unhandled_errors,
    }


def summarize_rope_bench_jsonl(jsonl_path: Path) -> Dict[str, Any]:
    """解析 logs/rope_bench_*.jsonl，计算爬绳成功率与失败分桶。"""
    total = 0
    ok_count = 0
    one_shot = 0
    fail_reasons: Counter = Counter()

    with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if "ok" not in rec and "success" not in rec:
                continue
            total += 1
            is_ok = bool(rec.get("ok", rec.get("success", False)))
            if is_ok:
                ok_count += 1
                retries = int(rec.get("retries", rec.get("attempts", 1)) or 1)
                if retries <= 1:
                    one_shot += 1
            else:
                reason = str(rec.get("reason") or rec.get("error") or "unknown")
                fail_reasons[reason] += 1

    rate = (ok_count / total) if total > 0 else None
    return {
        "rope_trials": total,
        "rope_ok": ok_count,
        "rope_one_shot": one_shot,
        "climb_success_rate": round(rate, 4) if rate is not None else None,
        "rope_fail_reasons": dict(fail_reasons),
    }


def _read_json_safe(path: Optional[Path]) -> Dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _compute_baseline_diff(
    metrics: Dict[str, Any], baseline: Dict[str, Any]
) -> Dict[str, Any]:
    """对比当前指标与上次已通过基线的数值变化。"""
    base_metrics = baseline.get("metrics") if isinstance(baseline, dict) else None
    if not isinstance(base_metrics, dict):
        return {}
    diff: Dict[str, Any] = {}
    compare_keys = (
        "anchor_resets",
        "blacklisted_edges",
        "walk_timeouts",
        "climb_abort_total",
        "edge_fail_total",
        "climb_success_rate",
        "vision_dropout_ratio",
        "avg_exp_per_hour",
    )
    for key in compare_keys:
        cur = metrics.get(key)
        prev = base_metrics.get(key)
        if isinstance(cur, (int, float)) and isinstance(prev, (int, float)):
            diff[key] = {
                "baseline": prev,
                "current": cur,
                "delta": round(cur - prev, 4),
            }
    return diff


def evaluate_grind_run(
    log_path: Optional[str | Path] = None,
    telemetry_path: Optional[str | Path] = None,
    rope_jsonl_path: Optional[str | Path] = None,
    config: Optional[GateConfig] = None,
    gates_dir: Optional[str | Path] = None,
    update_baseline: bool = False,
) -> GateResult:
    """执行实机验收门禁检查并输出结构化报告。"""
    cfg = config or GateConfig()
    ts_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")

    log_summary: Dict[str, Any] = {}
    if log_path:
        lp = Path(log_path)
        if lp.is_file():
            log_summary = summarize_grind_log_text(
                lp.read_text(encoding="utf-8", errors="replace")
            )

    tele = _read_json_safe(Path(telemetry_path) if telemetry_path else None)
    rope_summary: Dict[str, Any] = {}
    if rope_jsonl_path:
        rp = Path(rope_jsonl_path)
        if rp.is_file():
            rope_summary = summarize_rope_bench_jsonl(rp)

    elapsed = float(tele.get("elapsed", 0.0) or 0.0)
    dead = bool(tele.get("dead", False))
    locate_ok = tele.get("locate_ok")
    vision_dropout = tele.get("vision_dropout_ratio")
    avg_exp_per_hour = tele.get("avg_exp_per_hour")

    metrics: Dict[str, Any] = {
        "log_path": str(log_path or ""),
        "telemetry_path": str(telemetry_path or ""),
        "rope_jsonl_path": str(rope_jsonl_path or ""),
        "elapsed_sec": round(elapsed, 2),
        "dead": dead,
        "locate_ok": locate_ok,
        "avg_exp_per_hour": avg_exp_per_hour,
        "vision_dropout_ratio": vision_dropout,
        "anchor_resets": int(log_summary.get("anchor_resets", 0)),
        "blacklisted_edges": int(log_summary.get("blacklisted_edges", 0)),
        "walk_timeouts": int(log_summary.get("walk_timeouts", 0)),
        "climb_abort_total": int(log_summary.get("climb_abort_total", 0)),
        "edge_fail_total": int(log_summary.get("edge_fail_total", 0)),
        "stationary_failures": int(log_summary.get("stationary_failures", 0)),
        "unhandled_errors": int(log_summary.get("unhandled_errors", 0)),
        **rope_summary,
    }

    failed: List[str] = []

    if telemetry_path and elapsed < cfg.min_elapsed_sec:
        failed.append(
            f"运行时间不足: elapsed={elapsed:.1f}s < min_elapsed_sec={cfg.min_elapsed_sec:.1f}s"
        )
    if not cfg.allow_dead and dead:
        failed.append("检测到角色死亡 (dead=True)")
    if cfg.require_locate_ok and locate_ok is False:
        failed.append("结束时定位处于失败状态 (locate_ok=False)")
    if (
        isinstance(vision_dropout, (int, float))
        and float(vision_dropout) > cfg.max_vision_dropout_ratio
    ):
        failed.append(
            f"定位丢失占比过高: {vision_dropout:.3f} > {cfg.max_vision_dropout_ratio:.3f}"
        )
    if metrics["anchor_resets"] > cfg.max_anchor_resets:
        failed.append(
            f"定位重置过多: anchor_resets={metrics['anchor_resets']} > {cfg.max_anchor_resets}"
        )
    if metrics["blacklisted_edges"] > cfg.max_blacklisted_edges:
        failed.append(
            f"存在被拉黑的寻路边: blacklisted_edges={metrics['blacklisted_edges']} > {cfg.max_blacklisted_edges}"
        )
    if metrics["walk_timeouts"] > cfg.max_walk_timeouts:
        failed.append(
            f"走位超时过多: walk_timeouts={metrics['walk_timeouts']} > {cfg.max_walk_timeouts}"
        )
    if metrics["climb_abort_total"] > cfg.max_climb_aborts:
        failed.append(
            f"爬绳中止过多: climb_abort_total={metrics['climb_abort_total']} > {cfg.max_climb_aborts}"
        )
    if metrics["stationary_failures"] > 0:
        failed.append(
            f"触发脱困失败: stationary_failures={metrics['stationary_failures']}"
        )
    if metrics["unhandled_errors"] > 0:
        failed.append(
            f"存在未捕获异常堆栈: unhandled_errors={metrics['unhandled_errors']}"
        )

    climb_rate = metrics.get("climb_success_rate")
    if isinstance(climb_rate, (int, float)) and climb_rate < cfg.min_climb_success_rate:
        failed.append(
            f"爬绳成功率不达标: {climb_rate:.3f} < {cfg.min_climb_success_rate:.3f}"
        )

    passed = len(failed) == 0
    status = "PASSED" if passed else "REJECTED"

    baseline_diff: Dict[str, Any] = {}
    report_path_str = ""
    baseline_updated = False

    if gates_dir:
        gdir = Path(gates_dir)
        gdir.mkdir(parents=True, exist_ok=True)
        baseline_file = gdir / "baseline.json"
        baseline_data = _read_json_safe(baseline_file)
        baseline_diff = _compute_baseline_diff(metrics, baseline_data)

        report_name = f"{ts_tag}_passed.json" if passed else f"{ts_tag}.rejected.json"
        report_file = gdir / report_name
        report_path_str = str(report_file)

        result = GateResult(
            status=status,
            passed=passed,
            timestamp=ts_iso,
            metrics=metrics,
            failed_reasons=failed,
            baseline_diff=baseline_diff,
            report_path=report_path_str,
            baseline_updated=False,
        )
        atomic_write_json(report_file, result.to_dict())

        if passed and update_baseline:
            result.baseline_updated = True
            atomic_write_json(baseline_file, result.to_dict())
            atomic_write_json(report_file, result.to_dict())
        return result

    return GateResult(
        status=status,
        passed=passed,
        timestamp=ts_iso,
        metrics=metrics,
        failed_reasons=failed,
        baseline_diff=baseline_diff,
        report_path=report_path_str,
        baseline_updated=baseline_updated,
    )


class EventSnapshotStore:
    """事件驱动截图存储，按 FIFO 自动淘汰旧文件，硬上限默认 256MB。"""

    def __init__(
        self,
        root_dir: str | Path,
        max_bytes: int = 256 * 1024 * 1024,
        extensions: Sequence[str] = (".png", ".jpg", ".jpeg", ".webp"),
    ):
        self.root_dir = Path(root_dir)
        self.max_bytes = max(1024, int(max_bytes))
        self.extensions = tuple(e.lower() for e in extensions)

    def save_bytes(self, event_tag: str, payload: bytes, ext: str = ".png") -> Path:
        """写入事件截图并立即执行配额裁剪。"""
        self.root_dir.mkdir(parents=True, exist_ok=True)
        safe_tag = re.sub(r"[^a-zA-Z0-9_-]+", "_", event_tag or "event").strip("_")
        if not ext.startswith("."):
            ext = "." + ext
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        target = self.root_dir / f"{stamp}_{safe_tag}{ext.lower()}"
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, target)
        self.enforce_quota()
        return target

    def total_bytes(self) -> int:
        if not self.root_dir.is_dir():
            return 0
        total = 0
        for p in self._iter_snapshots():
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    def enforce_quota(self) -> List[Path]:
        """按 mtime 从旧到新删除超出 max_bytes 的文件。"""
        if not self.root_dir.is_dir():
            return []
        entries = []
        total = 0
        for p in self._iter_snapshots():
            try:
                st = p.stat()
                entries.append((st.st_mtime, st.st_size, p))
                total += st.st_size
            except OSError:
                continue

        if total <= self.max_bytes:
            return []

        entries.sort(key=lambda item: item[0])
        removed: List[Path] = []
        for _, size, p in entries:
            if total <= self.max_bytes:
                break
            try:
                os.remove(p)
                total -= size
                removed.append(p)
            except OSError:
                continue
        return removed

    def _iter_snapshots(self) -> List[Path]:
        return [
            p
            for p in self.root_dir.iterdir()
            if p.is_file() and p.suffix.lower() in self.extensions
        ]
