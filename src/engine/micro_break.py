"""micro_break.py - C-447：波次对齐中尺度微停顿（短休 3~12s / 长休 10~28s）+ 威胁分级唤醒。

补齐 0.5~2s `fidget` 与 3~8 分钟 `RestMode` 之间的中尺度拟人化停顿：
  - 严格非阻塞（40Hz 控制线程零 `time.sleep`）；
  - 优先对齐刚清完怪（场上无近身怪）的波次空窗起手；
  - 短休遇贴身怪（|dx|<=55, |dy|<=60）、堆怪>=4、击退>=25px 或离地/换台立即唤醒；
  - 长休仅守住安全底线（离地/挂绳、换台、死亡/低血），若 <3.0s 被迫秒醒则短周期补歇（最多 2 次）；
  - 微停顿结束后通知 `Humanizer.note_rest(elapsed)` 回落疲劳漂移。
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass
from typing import Callable, Optional, Sequence, Tuple

from src.core.humanize import lognormal


@dataclass
class MicroBreakCfg:
    enabled: bool = True
    short_interval_range: Tuple[float, float] = (480.0, 1800.0)
    short_duration_range: Tuple[float, float] = (3.0, 12.0)
    long_interval_range: Tuple[float, float] = (2700.0, 7200.0)
    long_duration_range: Tuple[float, float] = (10.0, 28.0)
    close_mob_dx: float = 55.0
    close_mob_dy: float = 60.0
    crowd_wake_count: int = 4
    knockback_wake_px: float = 25.0
    short_wake_retry_sec: float = 3.0
    max_retry_count: int = 2

    @classmethod
    def from_dict(cls, raw: Optional[dict]) -> "MicroBreakCfg":
        cfg = cls()
        if not isinstance(raw, dict):
            return cfg
        cfg.enabled = bool(raw.get("enabled", True))
        for field in (
            "short_interval_range",
            "short_duration_range",
            "long_interval_range",
            "long_duration_range",
        ):
            v = raw.get(field)
            if isinstance(v, (list, tuple)) and len(v) >= 2:
                lo, hi = float(v[0]), float(v[1])
                if hi < lo:
                    lo, hi = hi, lo
                setattr(cfg, field, (max(1.0, lo), max(1.0, hi)))
        return cfg


@dataclass(frozen=True)
class BreakWakeSignal:
    should_wake: bool
    reason: str


class MicroBreakScheduler:
    """40Hz 非阻塞中尺度微停顿调度器。"""

    def __init__(
        self,
        cfg: Optional[MicroBreakCfg] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.cfg = cfg or MicroBreakCfg()
        self._clock = clock
        self._rng = rng or random.Random()

        now = self._clock()
        self._next_short_at = now + self._sample_range(self.cfg.short_interval_range)
        self._next_long_at = now + self._sample_range(self.cfg.long_interval_range)

        self.active: bool = False
        self.kind: str = ""                 # "short" | "long"
        self._started_at: float = 0.0
        self._until: float = 0.0
        self._start_world_x: Optional[float] = None
        self._start_pid: Optional[int] = None
        self._retry_count: int = 0
        self.completed_short: int = 0
        self.completed_long: int = 0

    def _sample_range(self, pair: Tuple[float, float]) -> float:
        lo, hi = float(pair[0]), float(pair[1])
        if hi <= lo:
            return lo
        med = lo + (hi - lo) * 0.42
        return lognormal(med, 0.35, lo, hi, rng=self._rng)

    def maybe_start(
        self,
        now: float,
        *,
        safe_to_pause: bool,
        box_mobs: int,
        world_x: Optional[float] = None,
        platform_id: Optional[int] = None,
    ) -> Optional[str]:
        """波次空窗起手检查：仅在安全且攻击盒已清空（box_mobs==0）时进入微停顿。"""
        if not self.cfg.enabled or self.active or not safe_to_pause:
            return None
        if int(box_mobs) > 0:
            return None

        kind = ""
        dur = 0.0
        if now >= self._next_long_at:
            kind = "long"
            dur = self._sample_range(self.cfg.long_duration_range)
        elif now >= self._next_short_at:
            kind = "short"
            dur = self._sample_range(self.cfg.short_duration_range)
        else:
            return None

        self.active = True
        self.kind = kind
        self._started_at = float(now)
        self._until = float(now) + dur
        self._start_world_x = float(world_x) if world_x is not None else None
        self._start_pid = platform_id
        return kind

    def evaluate_wake(
        self,
        now: float,
        *,
        mob_offsets: Sequence[Tuple[float, float]] = (),
        world_x: Optional[float] = None,
        platform_id: Optional[int] = None,
        on_rope_or_air: bool = False,
        emergency: bool = False,
    ) -> BreakWakeSignal:
        """在活跃微停顿期间判断是否需要提前唤醒或自然到期。"""
        if not self.active:
            return BreakWakeSignal(False, "inactive")
        if now >= self._until:
            return BreakWakeSignal(True, "expired")
        if emergency:
            return BreakWakeSignal(True, "emergency")
        if on_rope_or_air:
            return BreakWakeSignal(True, "on_rope_or_air")
        if self._start_pid is not None and platform_id is not None and platform_id != self._start_pid:
            return BreakWakeSignal(True, "platform_changed")

        # 长休忽略普通战斗唤醒，只守安全底线
        if self.kind == "long":
            return BreakWakeSignal(False, "long_hold")

        # 短休：击退、贴身、堆怪触发唤醒；远端 1~2 只怪不打断
        if self._start_world_x is not None and world_x is not None:
            if abs(float(world_x) - self._start_world_x) >= self.cfg.knockback_wake_px:
                return BreakWakeSignal(True, "knockback")
        if len(mob_offsets) >= self.cfg.crowd_wake_count:
            return BreakWakeSignal(True, "crowd")
        for dx, dy in mob_offsets:
            if abs(float(dx)) <= self.cfg.close_mob_dx and abs(float(dy)) <= self.cfg.close_mob_dy:
                return BreakWakeSignal(True, "close_mob")
        return BreakWakeSignal(False, "short_hold")

    def finish(self, now: float, reason: str) -> float:
        """结束当前微停顿，安排下一次触发时间，并返回实际休息秒数。"""
        if not self.active:
            return 0.0
        elapsed = max(0.0, float(now) - self._started_at)
        kind = self.kind
        self.active = False
        self.kind = ""
        self._until = 0.0

        if kind == "long":
            if reason != "expired" and elapsed < self.cfg.short_wake_retry_sec and self._retry_count < self.cfg.max_retry_count:
                self._retry_count += 1
                self._next_long_at = float(now) + self._rng.uniform(25.0, 55.0)
            else:
                self._retry_count = 0
                self.completed_long += 1
                self._next_long_at = float(now) + self._sample_range(self.cfg.long_interval_range)
                # 长休刚结束顺延短休，避免连着停
                self._next_short_at = max(self._next_short_at, float(now) + 180.0)
        else:
            self.completed_short += 1
            self._next_short_at = float(now) + self._sample_range(self.cfg.short_interval_range)

        return elapsed

    @property
    def remaining(self) -> float:
        if not self.active:
            return 0.0
        return max(0.0, self._until - self._clock())
