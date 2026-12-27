"""humanize.py - 拟人化输入（偏右对数正态 + 去边界尖峰 + 长时疲劳漂移）

依据 `参考/拟人化.txt` 的 9 条要求实现，并在 C-445 吸收分布级去机械化升级：
  1. 时间节奏用**截断正态 / 偏右对数正态**，超界最多重抽 8 次后平滑落入尾段，
     消除硬 `clamp` 在上下界形成的机械尖峰；
  2. 单键驻留时长 50~120ms（均值 ~82ms，偏态）；
  3. 复合键有 **20~80ms 重叠期**（前键未松开就按下后键）；
  4. 反向换向留 **20~70ms 微间隙**；
  5. 技能后摇/CD 额外 **50~200ms** 波动，连点间隔有起伏；
  6. 松手后 **30~80ms** 收手缓冲再执行下一步；
  7. 行为边界（巡逻折返、起跳点、药线）带随机容差；
  8. 每隔若干轮插入 **0.5~2s** 发呆停顿；
  9. **长时节律漂移（RhythmDrift）**：每 10~35 分钟温和均值回归游走 + 随挂机时长缓慢
     累积疲劳（+0.05/h，封顶 +0.20）、休息 ≥10s 后回落；进攻首拍仅承受 0.4× 漂移保输出。
"""
from __future__ import annotations

import math
import random
import time
from typing import Callable, Optional

_MAX_RESAMPLE = 8


def _soft_tail_fallback(v: float, center: float, lo: float, hi: float,
                        rng: Optional[random.Random] = None) -> float:
    """超界重抽仍失败时，平滑落入上/下尾段而非硬夹紧到边界，消除直方图边界尖峰。"""
    if lo <= v <= hi:
        return v
    if hi <= lo:
        return lo
    c = min(hi, max(lo, center))
    r = rng if rng is not None else random
    frac = r.uniform(0.02, 0.35)
    if v > hi:
        span = max(0.0, hi - c)
        return max(lo, min(hi, hi - span * frac))
    span = max(0.0, c - lo)
    return max(lo, min(hi, lo + span * frac))


def trunc_gauss(mu: float, sigma: float, lo: float, hi: float,
                skew: float = 0.0, rng: Optional[random.Random] = None) -> float:
    """无边界尖峰的截断正态；skew>0 时把分布往右偏（偶尔慢半拍）。"""
    if hi <= lo:
        return float(lo)
    r = rng if rng is not None else random
    last = mu
    for _ in range(_MAX_RESAMPLE):
        v = r.gauss(mu, sigma)
        if skew:
            v += abs(r.gauss(0.0, skew))
        last = v
        if lo <= v <= hi:
            return v
    return _soft_tail_fallback(last, mu, lo, hi, rng=r)


def lognormal(mu: float, sigma: float, lo: float, hi: float,
              rng: Optional[random.Random] = None) -> float:
    """偏右对数正态：最多重抽 8 次，仍超界时平滑落入尾段（消除硬边界堆叠）。"""
    if hi <= lo:
        return float(lo)
    r = rng if rng is not None else random
    eff_med = min(hi, max(lo + 1e-6, mu))
    last = eff_med
    for _ in range(_MAX_RESAMPLE):
        v = r.lognormvariate(math.log(max(1e-4, eff_med)), sigma)
        last = v
        if lo <= v <= hi:
            return v
    return _soft_tail_fallback(last, eff_med, lo, hi, rng=r)


def bounded_offset(center: float, sigma: float, lo: float, hi: float,
                   rng: Optional[random.Random] = None) -> float:
    """围绕中心点的高斯偏置采样，超界重抽后回退三角分布，消除边界堆积。"""
    if hi <= lo:
        return float(lo)
    c = min(hi, max(lo, center))
    r = rng if rng is not None else random
    for _ in range(_MAX_RESAMPLE):
        v = r.gauss(c, sigma)
        if lo <= v <= hi:
            return v
    return r.triangular(lo, hi, c)


class RhythmDrift:
    """C-445：长时节律缓慢漂移 + 疲劳累积与休息回落。

    - 每 600~2100s（偏右对数正态，中位 ~1140s）执行一次均值回归随机游走：
      `offset = clamp(0.60 * offset + N(0, 0.055), -0.05, 0.14)`；
    - 叠加随有效挂机时长线性累积的疲劳偏移（默认 +0.05/h，封顶 +0.20）；
    - 休息 ≥10s 后调用 `note_rest(sec)` 按比例回落疲劳；
    - `scale` 供常规节奏使用（[0.95, 1.32]）；`attack_scale` 供进攻首拍使用
      （仅承受 0.4× 漂移幅度，封顶 1.12，保清怪效率）。
    """

    def __init__(
        self,
        *,
        fatigue_per_hour: float = 0.05,
        fatigue_cap: float = 0.20,
        min_scale: float = 0.95,
        max_scale: float = 1.32,
        attack_drift_ratio: float = 0.40,
        attack_max_scale: float = 1.12,
        clock: Callable[[], float] = time.monotonic,
        rng: Optional[random.Random] = None,
    ) -> None:
        self._fatigue_per_hour = max(0.0, float(fatigue_per_hour))
        self._fatigue_cap = max(0.0, float(fatigue_cap))
        self._min_scale = float(min_scale)
        self._max_scale = max(self._min_scale, float(max_scale))
        self._attack_drift_ratio = max(0.0, min(1.0, float(attack_drift_ratio)))
        self._attack_max_scale = max(1.0, float(attack_max_scale))
        self._clock = clock
        self._rng = rng or random.Random()

        now = self._clock()
        self._last_ts = now
        self._walk_offset = 0.0
        self._fatigue = 0.0
        self._next_step_at = now + self._sample_step_interval()

    def _sample_step_interval(self) -> float:
        return lognormal(1140.0, 0.32, 600.0, 2100.0, rng=self._rng)

    def update(self, now: Optional[float] = None) -> float:
        t = self._clock() if now is None else float(now)
        dt = max(0.0, t - self._last_ts)
        self._last_ts = t
        if dt > 0.0 and self._fatigue_per_hour > 0.0:
            self._fatigue = min(
                self._fatigue_cap,
                self._fatigue + (dt / 3600.0) * self._fatigue_per_hour,
            )
        if t >= self._next_step_at:
            self._walk_offset = max(
                -0.05,
                min(0.14, 0.60 * self._walk_offset + self._rng.gauss(0.0, 0.055)),
            )
            self._next_step_at = t + self._sample_step_interval()
        return self.scale

    def note_rest(self, rest_sec: float) -> None:
        """有效休息（>=10s）后回落疲劳偏移（微休小回落，长休大幅回落）。"""
        sec = float(rest_sec or 0.0)
        if sec < 10.0:
            return
        # 10s 微休约回落 0.015；3~5 分钟大休回落 0.12~0.18
        drop = min(self._fatigue, 0.015 + (sec / 300.0) * 0.12)
        self._fatigue = max(0.0, self._fatigue - drop)
        self._last_ts = self._clock()

    @property
    def scale(self) -> float:
        raw = 1.0 + self._walk_offset + self._fatigue
        return max(self._min_scale, min(self._max_scale, raw))

    @property
    def attack_scale(self) -> float:
        drift = max(0.0, self.scale - 1.0)
        raw = 1.0 + drift * self._attack_drift_ratio
        return max(self._min_scale, min(self._attack_max_scale, raw))


class Humanizer:
    def __init__(self, seed: Optional[int] = None, fidget_every: int = 35,
                 clock: Callable[[], float] = time.monotonic):
        self._rng = random.Random(seed) if seed is not None else random.Random()
        if seed is not None:
            random.seed(seed)
        self.fidget_every = max(5, int(fidget_every))
        self._actions = 0
        self._clock = clock
        self.rhythm = RhythmDrift(clock=clock, rng=self._rng)
        self._speed = 1.0

    # ---------- 基础节奏 ----------
    def _refresh_speed(self) -> float:
        self._speed = self.rhythm.update()
        return self._speed

    def note_rest(self, rest_sec: float) -> None:
        """休息或微停顿结束后调用，回落长时疲劳漂移。"""
        self.rhythm.note_rest(rest_sec)
        self._speed = self.rhythm.scale

    def reaction(self) -> float:
        """看到状态变化后的反应延迟：0.05~0.22s，进攻首拍仅受 0.4× 疲劳漂移。"""
        self._refresh_speed()
        base = trunc_gauss(0.095, 0.03, 0.05, 0.22, skew=0.01, rng=self._rng)
        return _soft_tail_fallback(base * self.rhythm.attack_scale, 0.095, 0.05, 0.24, rng=self._rng)

    def dwell(self) -> float:
        """单键驻留时长(s)：50~120ms，峰值 75~90ms，无边界尖峰。"""
        self._refresh_speed()
        base = trunc_gauss(0.082, 0.018, 0.050, 0.120, skew=0.004, rng=self._rng)
        return _soft_tail_fallback(base * self._speed, 0.082, 0.050, 0.135, rng=self._rng)

    def dwell_ms(self, lo_ms: int = 50, hi_ms: int = 120) -> int:
        """非阻塞单键驻留时长（毫秒，无边界尖峰并夹紧到 [lo_ms, hi_ms]）。"""
        lo = max(20, int(lo_ms))
        hi = max(lo, int(hi_ms))
        if lo == 50 and hi == 120:
            v = int(round(self.dwell() * 1000.0))
            return int(round(_soft_tail_fallback(float(v), 82.0, float(lo), float(hi), rng=self._rng)))
        return int(round(self.gauss_range(float(lo), float(hi), skew=0.004)))

    def combine_overlap(self) -> float:
        """复合键重叠期(s)：20~80ms。"""
        return trunc_gauss(0.045, 0.015, 0.020, 0.080, rng=self._rng)

    def turn_gap(self) -> float:
        """反向换向微间隙(s)：20~70ms。"""
        return trunc_gauss(0.040, 0.014, 0.020, 0.070, rng=self._rng)

    def release_buffer(self) -> float:
        """松手后的收手缓冲(s)：30~80ms。"""
        return trunc_gauss(0.052, 0.014, 0.030, 0.080, rng=self._rng)

    def cd_extra(self) -> float:
        """技能可用后的额外容差(s)：50~200ms，右偏无边界尖峰。"""
        return lognormal(0.085, 0.45, 0.050, 0.200, rng=self._rng)

    def gauss_range(self, lo: float, hi: float, skew: float = 0.0) -> float:
        """C-240/C-445：任意 `[lo, hi]` 区间的无边界尖峰截断正态采样。"""
        self._refresh_speed()
        lo = float(lo)
        hi = float(hi)
        if hi < lo:
            lo, hi = hi, lo
        if abs(hi - lo) < 1e-9:
            return lo
        mu = (lo + hi) / 2.0
        sigma = max(1e-4, (hi - lo) / 6.0)
        v = trunc_gauss(mu, sigma, lo, hi, skew=skew, rng=self._rng) * float(self._speed or 1.0)
        return _soft_tail_fallback(v, mu, lo, hi, rng=self._rng)

    def attack_interval(self, base: float, interval_range=None) -> float:
        """攻击/连点间隔（进攻节奏仅受轻度疲劳漂移）。"""
        self._refresh_speed()
        if interval_range is not None:
            try:
                lo, hi = float(interval_range[0]), float(interval_range[1])
                mu = (lo + hi) / 2.0
                sigma = max(1e-4, (hi - lo) / 6.0)
                v = trunc_gauss(mu, sigma, lo, hi, skew=0.03, rng=self._rng) * self.rhythm.attack_scale
                return max(0.05, _soft_tail_fallback(v, mu, lo, hi, rng=self._rng))
            except (TypeError, ValueError, IndexError):
                pass
        jitter = trunc_gauss(1.0, 0.10, 0.82, 1.18, skew=0.03, rng=self._rng)
        return max(0.08, base * jitter * self.rhythm.attack_scale)

    # ---------- 动作 ----------
    def tap(self, drv, key: str, hold: Optional[float] = None):
        h = hold if hold is not None else self.dwell()
        drv.key_down(key)
        time.sleep(h)
        drv.key_up(key)
        self._tick()

    def hold_for(self, drv, key: str, seconds: float, jitter: float = 0.06):
        """按住固定时长，但时长本身加 6% 左右波动。"""
        d = max(0.04, seconds * trunc_gauss(1.0, jitter, 0.85, 1.15, rng=self._rng))
        drv.key_down(key)
        time.sleep(d)
        drv.key_up(key)
        self._tick()

    def hold_until(self, drv, key: str, condition, timeout: float = 6.0,
                   poll: float = 0.02) -> bool:
        drv.key_down(key)
        t0 = time.time()
        ok = False
        try:
            while time.time() - t0 < timeout:
                if condition():
                    ok = True
                    break
                time.sleep(poll)
        finally:
            drv.key_up(key)
        time.sleep(self.release_buffer())     # 收手缓冲
        self._tick()
        return ok

    def combo(self, drv, first: str, second: str, keep_first: bool = True):
        """复合键：**前键未松开就按下后键**（重叠 20~80ms）。"""
        drv.key_down(first)
        time.sleep(trunc_gauss(0.12, 0.03, 0.06, 0.22, rng=self._rng))   # 起手
        drv.key_down(second)
        time.sleep(self.dwell())
        drv.key_up(second)
        if keep_first:
            time.sleep(self.combine_overlap())
            drv.key_up(first)
        else:
            time.sleep(self.combine_overlap())
            drv.key_up(first)
        self._tick()

    def turn(self, drv, cur: Optional[str], new: str):
        """换向：反向时留 20~70ms 间隙；同向直接返回。"""
        if cur == new:
            return
        if cur:
            drv.key_up(cur)
            time.sleep(self.turn_gap())
        drv.key_down(new)
        self._tick()

    # ---------- 摸鱼 ----------
    def _tick(self):
        self._actions += 1

    def next_fidget_pause(self, count_action: bool = True, prob: float = 0.18) -> float:
        """C-310：非阻塞摸鱼停顿采样（严禁 `time.sleep`）。"""
        if count_action:
            self._tick()
        p = max(0.0, min(1.0, float(prob)))
        if self._actions and self._actions % self.fidget_every == 0:
            if self._rng.random() < p:
                return float(lognormal(0.9, 0.4, 0.5, 2.0, rng=self._rng))
        return 0.0

    def maybe_fidget(self, tag: str = "", log=None) -> bool:
        """每 fidget_every 次动作有 ~18% 概率插入 0.5~2s 停顿（阻塞兼容旧脚本）。"""
        pause = self.next_fidget_pause(count_action=False)
        if pause > 0.0:
            if log:
                log(f"[human] 摸鱼停顿 {pause:.2f}s {tag}")
            time.sleep(pause)
            return True
        return False
