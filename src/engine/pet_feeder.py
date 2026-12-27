"""Monotonic F6-session timer and non-blocking PetFeeder for automatic pet feeding."""

from __future__ import annotations

import math
import random
import time
from typing import Any, Callable, Dict, Optional


class PetFeedTimer:
    """The first feed is due one full interval after F6 starts."""

    def __init__(self) -> None:
        self.session_id = None
        self.interval_sec = 0.0
        self.next_due_at = 0.0

    def reset(self) -> None:
        self.session_id = None
        self.interval_sec = 0.0
        self.next_due_at = 0.0

    def due(self, *, session_id: int, started_at: float,
            interval_sec: float, now: float) -> bool:
        interval_sec = max(1.0, float(interval_sec))
        if self.session_id != session_id:
            self.session_id = session_id
            self.interval_sec = interval_sec
            self.next_due_at = float(started_at) + interval_sec
        elif self.interval_sec != interval_sec:
            # A live settings change starts a new full wait; it must not feed
            # immediately because the previous shorter interval has elapsed.
            self.interval_sec = interval_sec
            self.next_due_at = now + interval_sec
        if now < self.next_due_at:
            return False
        self.next_due_at = now + interval_sec
        return True


def normalize_pet_feed_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """C-394：规整自动投喂宠物配置，供 GrindBot 与 Web 控制面共用。"""
    src = raw if isinstance(raw, dict) else {}
    enabled = bool(src.get("enabled", False))
    key = str(src.get("key") or "").strip().lower()[:16]
    try:
        iv = float(src.get("interval_sec", 600.0))
        if not math.isfinite(iv):
            iv = 600.0
    except (TypeError, ValueError):
        iv = 600.0
    iv = round(max(30.0, min(3600.0, iv)), 1)

    try:
        burst = int(src.get("burst_count", 1))
    except (TypeError, ValueError):
        burst = 1
    burst = max(1, min(3, burst))

    try:
        gap = float(src.get("burst_gap_sec", 0.45))
        if not math.isfinite(gap):
            gap = 0.45
    except (TypeError, ValueError):
        gap = 0.45
    gap = round(max(0.15, min(3.0, gap)), 2)

    try:
        jitter = float(src.get("jitter_ratio", 0.08))
        if not math.isfinite(jitter):
            jitter = 0.08
    except (TypeError, ValueError):
        jitter = 0.08
    jitter = round(max(0.0, min(0.25, jitter)), 3)

    return {
        "enabled": enabled,
        "key": key,
        "interval_sec": iv,
        "burst_count": burst,
        "burst_gap_sec": gap,
        "jitter_ratio": jitter,
        "feed_on_start": bool(src.get("feed_on_start", False)),
    }


class PetFeeder:
    """C-394：非阻塞自动投喂宠物调度器（支持拟人抖动与多连按补满饱食度）。"""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None,
                 rng: Callable[[], float] = random.random) -> None:
        self._rng = rng
        norm = normalize_pet_feed_config(cfg)
        self.enabled: bool = norm["enabled"]
        self.key: str = norm["key"]
        self.interval_sec: float = norm["interval_sec"]
        self.burst_count: int = norm["burst_count"]
        self.burst_gap_sec: float = norm["burst_gap_sec"]
        self.jitter_ratio: float = norm["jitter_ratio"]
        self.feed_on_start: bool = norm["feed_on_start"]
        self.next_due_at: Optional[float] = None
        self._burst_left: int = 0
        self._next_burst_at: float = 0.0
        self.feeds: int = 0
        self.last_feed_at: Optional[float] = None
        self._last_now: float = 0.0

    def reset(self) -> None:
        self.next_due_at = None
        self._burst_left = 0
        self._next_burst_at = 0.0

    def _next_interval(self) -> float:
        base = max(30.0, float(self.interval_sec))
        r = max(0.0, min(0.25, float(self.jitter_ratio)))
        if r <= 0.0:
            return base
        lo = max(30.0, base * (1.0 - r))
        hi = base * (1.0 + r * 0.5)
        return lo + (hi - lo) * float(self._rng())

    def tick(self, *, now: float, dead: bool = False,
             override: bool = False, climbing: bool = False) -> Optional[str]:
        """单帧推进：到期且状态安全时返回要按的宠物粮食按键，否则返回 None。"""
        now = float(now)
        self._last_now = now
        if not (self.enabled and self.key):
            return None
        if self.next_due_at is None:
            if self.feed_on_start:
                self.next_due_at = now + 1.0
            else:
                self.next_due_at = now + self._next_interval()

        if dead or override or climbing:
            return None

        # 正在执行连按队列
        if self._burst_left > 0:
            if now >= self._next_burst_at:
                self._burst_left -= 1
                self._next_burst_at = now + self.burst_gap_sec
                self.feeds += 1
                self.last_feed_at = now
                return self.key
            return None

        if now >= self.next_due_at:
            self.next_due_at = now + self._next_interval()
            self._burst_left = max(0, int(self.burst_count) - 1)
            self._next_burst_at = now + self.burst_gap_sec
            self.feeds += 1
            self.last_feed_at = now
            return self.key

        return None

    def status(self, now: Optional[float] = None) -> Dict[str, Any]:
        """供 live_telemetry 与 Web 控制面实时展示喂食倒计时。"""
        t = self._last_now if (now is None and self._last_now > 0.0) else (
            time.perf_counter() if now is None else float(now))
        left = None
        if self.enabled and self.key and self.next_due_at is not None:
            left = round(max(0.0, self.next_due_at - t), 1)
        return {
            "enabled": bool(self.enabled and self.key),
            "key": self.key,
            "interval_sec": self.interval_sec,
            "burst_count": self.burst_count,
            "left_sec": left,
            "feeds": self.feeds,
            "last_feed_age": round(max(0.0, t - self.last_feed_at), 1) if self.last_feed_at is not None else None,
        }
