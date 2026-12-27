"""idle_mouse.py - C-447：平时多元化轻挪鼠 + 停放舒适区 + 防“三只手”门控。

参考 `Veneno670/MapleTool` 的 `anticheat/idle_mouse.py`，适配 40Hz 非阻塞控制循环与
ESP32-S3 双机纯 HID 相对鼠标接口（`driver.mouse_move(dx, dy)`）：
  - 每次运行随机生成 2~3 个偏中右的“停放舒适区”（避开左上小地图、底部状态栏与画面正中人物区）；
  - 5 种权重动作：`move`(0.45) / `circle`(0.15) / `wiggle`(0.15) / `two_step`(0.15) / `micro`(0.10)；
  - **防“三只手”门控**：
      · 右手方向键/瞬移键按下时立刻硬停并清空轨迹；
      · 左手仅技能键按下时温和减速收尾（不再起新动作）；
      · 仅在正常巡逻/微停顿态生效，测谎/组队接管期间完全让路。
"""
from __future__ import annotations

import math
import random
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, List, Optional, Tuple

from src.core.humanize import bounded_offset, lognormal


@dataclass
class IdleMouseCfg:
    enabled: bool = True
    interval_range_sec: Tuple[float, float] = (18.0, 55.0)
    move_idle_grace_sec: float = 0.25       # 右手移动键松开至少 0.25s 后才允许挪鼠
    screen_w: int = 1366
    screen_h: int = 768
    step_max_px: int = 18

    @classmethod
    def from_dict(cls, raw: Optional[dict]) -> "IdleMouseCfg":
        cfg = cls()
        if not isinstance(raw, dict):
            return cfg
        cfg.enabled = bool(raw.get("enabled", True))
        v = raw.get("interval_range_sec")
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            lo, hi = float(v[0]), float(v[1])
            if hi < lo:
                lo, hi = hi, lo
            cfg.interval_range_sec = (max(3.0, lo), max(3.0, hi))
        return cfg


class IdleMouse:
    """非阻塞 40Hz 平时多元化挪鼠器（只发相对位移 dx, dy，零绝对坐标依赖）。"""

    ACTION_WEIGHTS: Tuple[Tuple[str, float], ...] = (
        ("move", 0.45),
        ("circle", 0.15),
        ("wiggle", 0.15),
        ("two_step", 0.15),
        ("micro", 0.10),
    )

    def __init__(
        self,
        cfg: Optional[IdleMouseCfg] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.cfg = cfg or IdleMouseCfg()
        self._clock = clock
        self._rng = rng or random.Random()

        # 每次运行随机生成 2~3 个偏中右的停放舒适区（避开左上小地图、正中人物、底部状态栏）
        n_zones = self._rng.choice((2, 3))
        w, h = float(self.cfg.screen_w), float(self.cfg.screen_h)
        self.comfort_zones: List[Tuple[float, float]] = [
            (
                self._rng.uniform(w * 0.60, w * 0.88),
                self._rng.uniform(h * 0.22, h * 0.62),
            )
            for _ in range(n_zones)
        ]
        # 估计当前光标停放点（用于控制相对位移不飘出屏幕舒适区）
        self._est_x, self._est_y = self.comfort_zones[0]
        self._queue: Deque[Tuple[int, int]] = deque()
        self._next_at: float = self._clock() + self._sample_interval()
        self._pause_steps: int = 0
        self.actions_started: int = 0
        self.hard_aborts: int = 0

    def _sample_interval(self) -> float:
        lo, hi = self.cfg.interval_range_sec
        med = lo + (hi - lo) * 0.45
        return lognormal(med, 0.35, lo, hi, rng=self._rng)

    def _pick_action(self) -> str:
        r = self._rng.random()
        acc = 0.0
        for name, w in self.ACTION_WEIGHTS:
            acc += w
            if r <= acc:
                return name
        return "move"

    def _enqueue_curve(self, dx_total: float, dy_total: float, steps: int) -> None:
        steps = max(2, int(steps))
        # 带轻微手腕弧偏的钟形速度分布
        arc = self._rng.uniform(-0.18, 0.18)
        perp_x = -dy_total * arc
        perp_y = dx_total * arc
        prev_x = 0.0
        prev_y = 0.0
        for i in range(1, steps + 1):
            t = i / float(steps)
            # 平滑 S 曲线
            s = t * t * (3.0 - 2.0 * t)
            bell = math.sin(math.pi * t)
            cur_x = dx_total * s + perp_x * bell
            cur_y = dy_total * s + perp_y * bell
            sx = int(round(cur_x - prev_x))
            sy = int(round(cur_y - prev_y))
            prev_x += sx
            prev_y += sy
            if sx != 0 or sy != 0:
                self._queue.append((sx, sy))

    def _plan_action(self, action: Optional[str] = None) -> str:
        act = action or self._pick_action()
        self._queue.clear()
        zx, zy = self._rng.choice(self.comfort_zones)
        tx = bounded_offset(zx, 42.0, self.cfg.screen_w * 0.52, self.cfg.screen_w * 0.94, rng=self._rng)
        ty = bounded_offset(zy, 36.0, self.cfg.screen_h * 0.16, self.cfg.screen_h * 0.68, rng=self._rng)

        if act == "move":
            self._enqueue_curve(tx - self._est_x, ty - self._est_y, self._rng.randint(8, 16))
        elif act == "two_step":
            mx = (self._est_x + tx) * 0.5 + self._rng.uniform(-35.0, 35.0)
            my = (self._est_y + ty) * 0.5 + self._rng.uniform(-25.0, 25.0)
            self._enqueue_curve(mx - self._est_x, my - self._est_y, self._rng.randint(5, 9))
            for _ in range(self._rng.randint(2, 5)):
                self._queue.append((0, 0))
            self._enqueue_curve(tx - mx, ty - my, self._rng.randint(5, 9))
        elif act == "circle":
            rad = self._rng.uniform(12.0, 28.0)
            n = self._rng.randint(10, 16)
            direction = self._rng.choice((-1.0, 1.0))
            px, py = 0.0, 0.0
            for i in range(1, n + 1):
                ang = direction * 2.0 * math.pi * (i / float(n))
                nx = rad * (math.cos(ang) - 1.0)
                ny = rad * math.sin(ang)
                sx, sy = int(round(nx - px)), int(round(ny - py))
                px += sx
                py += sy
                self._queue.append((sx, sy))
        elif act == "wiggle":
            amp = self._rng.uniform(8.0, 22.0)
            for sign in (1.0, -1.0, 0.6, -0.6):
                self._enqueue_curve(amp * sign, self._rng.uniform(-4.0, 4.0), 3)
        else:  # micro
            self._enqueue_curve(
                self._rng.uniform(-16.0, 16.0),
                self._rng.uniform(-12.0, 12.0),
                self._rng.randint(3, 6),
            )
        self.actions_started += 1
        return act

    def abort(self) -> None:
        if self._queue:
            self._queue.clear()
            self.hard_aborts += 1

    def tick(
        self,
        now: float,
        driver: object,
        *,
        allowed: bool,
        right_hand_active: bool,
        left_hand_skill_active: bool = False,
        in_long_break: bool = False,
    ) -> Optional[Tuple[int, int]]:
        """在 40Hz 控制循环中推进一步，返回本次实际发出的 (dx, dy) 或 None。"""
        if not self.cfg.enabled or not allowed:
            self.abort()
            return None

        # 防“三只手”核心门控：右手方向/瞬移按下立刻硬停
        if right_hand_active:
            self.abort()
            return None

        move_fn = getattr(driver, "mouse_move", None)
        if not callable(move_fn):
            self._queue.clear()
            return None

        if not self._queue:
            # 左手施法期间不新起动作；长休息期间允许低概率轻挪
            if left_hand_skill_active:
                return None
            if now < self._next_at:
                return None
            if in_long_break and self._rng.random() > 0.45:
                self._next_at = float(now) + self._sample_interval()
                return None
            self._plan_action()
            self._next_at = float(now) + self._sample_interval()

        if not self._queue:
            return None

        dx, dy = self._queue.popleft()
        # 左手按技能键时温和减速收尾（截断剩余长尾巴）
        if left_hand_skill_active and len(self._queue) > 3:
            while len(self._queue) > 3:
                self._queue.pop()
            dx = int(round(dx * 0.6))
            dy = int(round(dy * 0.6))

        if dx == 0 and dy == 0:
            return (0, 0)

        cap = max(4, int(self.cfg.step_max_px))
        dx = max(-cap, min(cap, int(dx)))
        dy = max(-cap, min(cap, int(dy)))
        try:
            move_fn(dx, dy)
            self._est_x = max(0.0, min(float(self.cfg.screen_w), self._est_x + dx))
            self._est_y = max(0.0, min(float(self.cfg.screen_h), self._est_y + dy))
            return (dx, dy)
        except Exception:
            self._queue.clear()
            return None
