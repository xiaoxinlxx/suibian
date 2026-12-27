"""Non-blocking, humanized auto-buff manager for MapleStory grinding (C-394).

纯逻辑层（不直接依赖驱动/键盘），由 GrindBot 在安全地面态以 40Hz 轮询驱动：
- 支持任意数量的独立 Buff 槽位（各自按键、冷却间隔、施法锁时长、开局即放开关）；
- 串行施法锁（cast_lock_sec + global_gap_sec）：多个 Buff 同时到期时逐个释放，
  避免并发按键被游戏吞键；
- 拟人化提前续杯抖动（默认在设定间隔的 92%~104% 间轻微漂移，不固定死周期）；
- 严苛安全门禁：死亡 / 小游戏接管 / 爬绳 / 跨层寻路 / 休息中 / 滞空 一律延后，
  等回到安全平地后再自动补放。
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional


DEFAULT_BUFF_SLOTS: List[Dict[str, Any]] = [
    {"name": "Buff 1", "key": "", "interval_sec": 180.0, "cast_lock_sec": 0.75, "cast_on_start": True, "enabled": True},
    {"name": "Buff 2", "key": "", "interval_sec": 180.0, "cast_lock_sec": 0.75, "cast_on_start": True, "enabled": True},
    {"name": "Buff 3", "key": "", "interval_sec": 180.0, "cast_lock_sec": 0.75, "cast_on_start": True, "enabled": True},
    {"name": "Buff 4", "key": "", "interval_sec": 300.0, "cast_lock_sec": 0.75, "cast_on_start": True, "enabled": True},
]


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _jitter_interval(base_sec: float, jitter_ratio: float,
                     rng: Callable[[], float] = random.random) -> float:
    """在 [base*(1-r), base*(1+0.5*r)] 内生成拟人间隔（略偏提前，防止 Buff 断档）。"""
    base = max(5.0, float(base_sec))
    r = _clamp(float(jitter_ratio), 0.0, 0.25)
    if r <= 0.0:
        return base
    lo = max(5.0, base * (1.0 - r))
    hi = base * (1.0 + r * 0.5)
    return lo + (hi - lo) * float(rng())


@dataclass
class BuffSlot:
    name: str
    key: str
    interval_sec: float = 180.0
    cast_lock_sec: float = 0.75
    cast_on_start: bool = True
    enabled: bool = True
    next_due_at: Optional[float] = None
    last_cast_at: Optional[float] = None
    casts: int = 0


def normalize_buffs_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """规整配置为统一结构，供引擎初始化与 Web 控制面共用。"""
    src = raw if isinstance(raw, dict) else {}
    enabled = bool(src.get("enabled", False))
    try:
        gap = float(src.get("global_gap_sec", 0.35))
        if not math.isfinite(gap):
            gap = 0.35
    except (TypeError, ValueError):
        gap = 0.35
    gap = round(_clamp(gap, 0.05, 5.0), 2)

    try:
        jitter = float(src.get("jitter_ratio", 0.06))
        if not math.isfinite(jitter):
            jitter = 0.06
    except (TypeError, ValueError):
        jitter = 0.06
    jitter = round(_clamp(jitter, 0.0, 0.25), 3)

    raw_slots = src.get("slots")
    if not isinstance(raw_slots, list) or not raw_slots:
        raw_slots = [dict(s) for s in DEFAULT_BUFF_SLOTS]

    slots: List[Dict[str, Any]] = []
    for i, item in enumerate(raw_slots[:8]):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or f"Buff {i + 1}").strip()[:24]
        key = str(item.get("key") or "").strip().lower()[:16]
        try:
            iv = float(item.get("interval_sec", 180.0))
            if not math.isfinite(iv):
                iv = 180.0
        except (TypeError, ValueError):
            iv = 180.0
        iv = round(_clamp(iv, 5.0, 3600.0), 1)

        try:
            cl = float(item.get("cast_lock_sec", 0.75))
            if not math.isfinite(cl):
                cl = 0.75
        except (TypeError, ValueError):
            cl = 0.75
        cl = round(_clamp(cl, 0.15, 3.0), 2)

        slots.append({
            "name": name or f"Buff {i + 1}",
            "key": key,
            "interval_sec": iv,
            "cast_lock_sec": cl,
            "cast_on_start": bool(item.get("cast_on_start", True)),
            "enabled": bool(item.get("enabled", True)),
        })

    while len(slots) < 4:
        idx = len(slots)
        slots.append(dict(DEFAULT_BUFF_SLOTS[idx]))

    return {
        "enabled": enabled,
        "global_gap_sec": gap,
        "jitter_ratio": jitter,
        "slots": slots,
    }


class BuffManager:
    """非阻塞自动补 Buff 调度器（纯时间戳状态机，零阻塞）。"""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None,
                 rng: Callable[[], float] = random.random) -> None:
        self._rng = rng
        norm = normalize_buffs_config(cfg)
        self.enabled: bool = norm["enabled"]
        self.global_gap_sec: float = norm["global_gap_sec"]
        self.jitter_ratio: float = norm["jitter_ratio"]
        self.slots: List[BuffSlot] = [
            BuffSlot(
                name=s["name"],
                key=s["key"],
                interval_sec=s["interval_sec"],
                cast_lock_sec=s["cast_lock_sec"],
                cast_on_start=s["cast_on_start"],
                enabled=s["enabled"],
            )
            for s in norm["slots"]
        ]
        self._started_at: Optional[float] = None
        self._cast_lock_until: float = 0.0
        self._next_allowed_at: float = 0.0
        self._active_cast_name: Optional[str] = None
        self.total_casts: int = 0
        self._last_now: float = 0.0

    def reset(self) -> None:
        self._started_at = None
        self._cast_lock_until = 0.0
        self._next_allowed_at = 0.0
        self._active_cast_name = None
        for s in self.slots:
            s.next_due_at = None

    def is_casting(self, now: Optional[float] = None) -> bool:
        t = time.perf_counter() if now is None else float(now)
        return t < self._cast_lock_until

    def tick(self, *, now: float, safe: bool = True,
             dead: bool = False, override: bool = False,
             resting: bool = False, climbing: bool = False,
             path_active: bool = False) -> Dict[str, Any]:
        """单帧推进。

        返回字典：
        - ``cast_key``: 本帧需要点按的按键（None 表示本帧无需按键）
        - ``slot_name``: 对应 Buff 名称
        - ``holding``: True 表示仍处于施法后摇锁定期，主循环应暂停移动/攻击
        """
        now = float(now)
        self._last_now = now
        if not self.enabled:
            self._active_cast_name = None
            return {"cast_key": None, "slot_name": None, "holding": False}

        # 初始化各槽位首次到期时间
        if self._started_at is None:
            self._started_at = now
            for i, s in enumerate(self.slots):
                if not (s.enabled and s.key):
                    continue
                if s.cast_on_start:
                    # 错开 0.4s 启动，避免与进图首帧抢占
                    s.next_due_at = now + 0.4 + 0.05 * i
                else:
                    s.next_due_at = now + _jitter_interval(
                        s.interval_sec, self.jitter_ratio, self._rng)

        # 死亡或接管：立即释放施法锁并暂停补 Buff
        if dead or override:
            self._cast_lock_until = 0.0
            self._active_cast_name = None
            return {"cast_key": None, "slot_name": None, "holding": False}

        # 仍在上一记 Buff 的施法锁窗口内：保持让出控制权，不连发
        if now < self._cast_lock_until:
            return {
                "cast_key": None,
                "slot_name": self._active_cast_name,
                "holding": True,
            }
        self._active_cast_name = None

        # 非安全地面态（爬绳 / 寻路切层 / 休息中 / 滞空 / 围栏回撤）：延后
        if (not safe) or resting or climbing or path_active:
            return {"cast_key": None, "slot_name": None, "holding": False}

        # 两个 Buff 之间的全局安全间隔
        if now < self._next_allowed_at:
            return {"cast_key": None, "slot_name": None, "holding": False}

        # 选取最先到期的有效槽位（保证配置顺序确定性）
        for s in self.slots:
            if not (s.enabled and s.key):
                continue
            if s.next_due_at is None:
                s.next_due_at = (
                    now if s.cast_on_start
                    else now + _jitter_interval(s.interval_sec, self.jitter_ratio, self._rng)
                )
            if now >= s.next_due_at:
                s.last_cast_at = now
                s.casts += 1
                self.total_casts += 1
                s.next_due_at = now + _jitter_interval(
                    s.interval_sec, self.jitter_ratio, self._rng)
                self._cast_lock_until = now + s.cast_lock_sec
                self._next_allowed_at = self._cast_lock_until + self.global_gap_sec
                self._active_cast_name = s.name
                return {
                    "cast_key": s.key,
                    "slot_name": s.name,
                    "holding": True,
                }

        return {"cast_key": None, "slot_name": None, "holding": False}

    def status(self, now: Optional[float] = None) -> Dict[str, Any]:
        """供 live_telemetry 与 Web 控制面实时展示倒计时。"""
        t = self._last_now if (now is None and self._last_now > 0.0) else (
            time.perf_counter() if now is None else float(now))
        out_slots = []
        for s in self.slots:
            if not (s.enabled and s.key):
                continue
            left = None
            if s.next_due_at is not None:
                left = round(max(0.0, s.next_due_at - t), 1)
            out_slots.append({
                "name": s.name,
                "key": s.key,
                "interval_sec": s.interval_sec,
                "left_sec": left,
                "casts": s.casts,
            })
        return {
            "enabled": self.enabled,
            "active_cast": self._active_cast_name if t < self._cast_lock_until else None,
            "casts": self.total_casts,
            "slots": out_slots,
        }
