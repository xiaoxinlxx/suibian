"""x_kalman.py - 1D（world_x）输入感知 Kalman 滤波与高低频导航融合（C-179 / C-364）

小地图定位有两个先天缺陷，靠阈值补不住：

1. **黄点短暂丢失**：`find_player_dot()` 在怪物特效/传送/贴边时会连续几帧返回 None，
   上层于是拿到 `world_x = 上一帧`，控制环看到的是"人不动" → 误触发卡住自救/回位。
2. **滚动切换 / 16px 量化台阶**：`locate_scrolled()` 接管瞬间跳 40~200px；日常小地图
   1px 对应世界 16px，直接喂给起跳/对齐会导致台阶跳变。

本模块包含：
- `XKalman`：标量常速 Kalman（[x, v]），支持 `step_micro()` 1px 级高频低噪融合与
  `quant_step` 量化死区防漂移锚定；微观缺失时平滑退回纯小地图 + `apply_tap_impulse` 预测。
- `CameraDeadzoneProjector`：Self 身份连续性追踪 + 地图边缘死区物理模型（单屏 / 左死区 /
  右死区 / 中间镜头跟随）；中间跟随区缺少相机位移 `cam_dx_screen` 时严禁拿未补偿
  视口坐标位移直接冒充世界位移。
- `UnifiedNavEstimator`：Macro(5Hz 小地图) + Micro(60Hz 主屏) 统一导航状态输出 `NavState`。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass
class CameraDelta:
    valid: bool
    delta_wx: float = 0.0
    regime: str = "fallback"   # single_screen | left_deadzone | right_deadzone | follow | fallback
    confidence: float = 0.0
    reason: str = ""


@dataclass
class NavState:
    world_x: float
    world_y: float = 0.0
    vx: float = 0.0
    confidence: float = 0.0
    regime: str = "minimap_only"
    micro_active: bool = False
    ts: float = 0.0


class XKalman:
    """1D 输入感知 Kalman：state = [x, v]（世界像素 / 世界像素每秒）。

    当传入 `quant_step > 0` 且无主屏微观测（`not micro_alive`）时，启用
    `01_小地图定位与世界坐标解算` §7 运动学 + 量化区间观测模型：
      - 按住方向键按 `push_accel` 加速至 `v_max=self.speed`，松键按 `drag_accel` 减速；
      - 每次小地图 `meas` 视为 `[meas - quant_step/2, meas + quant_step/2]` 区间，
        预测仍在区间内时不拉回格心，越界时只用最近边界修正并投影回区间；
      - 松键且量化观测连续稳定 ≥150ms 时施加 `v=0` 约束，保留格内连续位置。
    """

    def __init__(self, walk_speed_px_s: float = 110.0, meas_var: float = 32.0 ** 2,
                 process_var: float = 140.0 ** 2, teleport_px: float = 300.0,
                 max_extrap_sec: float = 0.6,
                 push_accel: float = 1400.0, drag_accel: float = 800.0,
                 process_accel_noise: float = 520.0,
                 meas_noise_floor: float = 4.0) -> None:
        self.speed = max(1.0, float(walk_speed_px_s))
        self.r = max(1.0, float(meas_var))
        self.q = max(1.0, float(process_var))
        self.teleport_px = max(10.0, float(teleport_px))
        self.max_extrap_sec = max(0.05, float(max_extrap_sec))
        self.push_accel = max(10.0, float(push_accel))
        self.drag_accel = max(10.0, float(drag_accel))
        self.process_accel_noise = max(10.0, float(process_accel_noise))
        self.meas_noise_floor = max(1.0, float(meas_noise_floor))

        self.x: Optional[float] = None
        self.v: float = 0.0
        self.p00: float = 0.0
        self.p01: float = 0.0
        self.p11: float = 0.0
        self.t: Optional[float] = None
        self.last_state: str = "idle"      # idle / meas / micro / extrap / snap / stale
        self.updates: int = 0
        self.micro_updates: int = 0
        self.last_micro_ts: Optional[float] = None
        self.extrapolations: int = 0
        self.snaps: int = 0
        self.impulses: int = 0             # C-285：apply_tap_impulse 次数
        self._last_meas: Optional[float] = None
        self._last_meas_change_t: Optional[float] = None
        self._dir_zero_since: Optional[float] = None
        self._last_dir_cmd: int = 0

    def set_speed_percent(self, speed_percent: float) -> float:
        """按人物移速百分比（如 105%）更新水平速度上限 `125 * pct / 100`。"""
        pct = max(1.0, min(200.0, float(speed_percent)))
        self.speed = 125.0 * pct / 100.0
        if self.v > self.speed:
            self.v = self.speed
        elif self.v < -self.speed:
            self.v = -self.speed
        return self.speed

    # ---------------- 内部 ----------------
    def reset(self) -> None:
        self.x = None
        self.v = 0.0
        self.p00 = self.p01 = self.p11 = 0.0
        self.t = None
        self.last_micro_ts = None
        self.last_state = "idle"
        self._last_meas = None
        self._last_meas_change_t = None
        self._dir_zero_since = None
        self._last_dir_cmd = 0

    def _init(self, now: float, meas: float, dir_cmd: int,
              quant_step: float = 0.0) -> None:
        self.x = float(meas)
        self.v = float(dir_cmd) * self.speed * 0.5
        if quant_step > 0.0:
            self.p00 = max(1.0, (float(quant_step) ** 2) / 12.0)
            self.p11 = max(100.0, self.speed ** 2)
        else:
            self.p00 = self.r
            self.p11 = (self.speed * 1.5) ** 2
        self.p01 = 0.0
        self.t = float(now)
        self._last_meas = float(meas)
        self._last_meas_change_t = float(now)
        d = int(max(-1, min(1, int(dir_cmd or 0))))
        self._last_dir_cmd = d
        self._dir_zero_since = float(now) if d == 0 else None

    def _predict(self, dt: float, q_scale: float = 1.0) -> None:
        if dt <= 0.0:
            return
        self.x = float(self.x) + self.v * dt
        q = self.q * q_scale
        p00 = self.p00 + dt * (2.0 * self.p01 + dt * self.p11) + q * dt ** 3 / 3.0
        p01 = self.p01 + dt * self.p11 + q * dt ** 2 / 2.0
        p11 = self.p11 + q * dt
        self.p00, self.p01, self.p11 = p00, p01, p11

    def _predict_input(self, dt: float, dir_cmd: int, q_scale: float = 1.0) -> None:
        """按键推力/阻力驱动的运动学预测（单步 dt 限制在 0~0.25s）。"""
        dt = max(0.0, min(0.25, float(dt)))
        if dt <= 0.0:
            return
        d = int(max(-1, min(1, int(dir_cmd or 0))))
        old_v = float(self.v)
        if d != 0:
            accel = 0.0 if (old_v * d >= self.speed) else (d * self.push_accel)
        elif old_v > 0.0:
            accel = -min(self.drag_accel, old_v / max(dt, 1e-6))
        elif old_v < 0.0:
            accel = min(self.drag_accel, -old_v / max(dt, 1e-6))
        else:
            accel = 0.0
        new_v = old_v + accel * dt
        if new_v > self.speed:
            new_v = self.speed
        elif new_v < -self.speed:
            new_v = -self.speed
        self.x = float(self.x) + 0.5 * (old_v + new_v) * dt
        self.v = new_v
        q = (self.process_accel_noise ** 2) * q_scale
        p00 = self.p00 + dt * (2.0 * self.p01 + dt * self.p11) + q * (dt ** 4) / 4.0
        p01 = self.p01 + dt * self.p11 + q * (dt ** 3) / 2.0
        p11 = self.p11 + q * (dt ** 2)
        self.p00, self.p01, self.p11 = p00, p01, p11

    def _clamp_v(self) -> None:
        lim = self.speed * 1.8
        if self.v > lim:
            self.v = lim
        elif self.v < -lim:
            self.v = -lim

    # ---------------- 对外 ----------------
    def step(self, now: float, meas: Optional[float], dir_cmd: int = 0,
             quant_step: float = 0.0) -> Optional[float]:
        """喂一次宏观测量（可为 None），返回当前最优世界 X。

        `dir_cmd`：-1 左 / 0 静止 / +1 右。
        - 当 `quant_step > 0` 且无主屏微观测（`not micro_alive`）时，走输入感知推力/阻力
          + 量化区间观测 `[meas - quant_step/2, meas + quant_step/2]`；
        - 当 `micro_alive` 时保持微观测优先、宏观量化降权防漂移；
        - 当 `quant_step <= 0` 时保留传统点观测行为兼容既有调用。
        """
        now = float(now)
        d = int(max(-1, min(1, int(dir_cmd or 0))))
        if d == 0 and self._last_dir_cmd != 0:
            self._dir_zero_since = now
        elif d != 0:
            self._dir_zero_since = None
        elif self._dir_zero_since is None:
            self._dir_zero_since = now
        self._last_dir_cmd = d

        if meas is None:
            return self.extrapolate(now, d)
        meas = float(meas)
        qs = float(quant_step or 0.0)
        if self.x is None or self.t is None:
            self._init(now, meas, d, quant_step=qs)
            self.last_state = "meas"
            self.updates += 1
            return self.x

        dt = now - self.t
        if dt < 0 or dt > 1.0:                      # 时间倒退/长时间没喂 → 重新起算
            self._init(now, meas, d, quant_step=qs)
            self.last_state = "meas"
            self.updates += 1
            return self.x
        if abs(meas - self.x) > self.teleport_px:   # 切图/传送/滚动接管：直接吸附
            self.x = meas
            self.v = 0.0
            self.p00 = max(1.0, (qs ** 2) / 12.0) if qs > 0.0 else self.r
            self.p01 = 0.0
            self.p11 = max(100.0, self.speed ** 2) if qs > 0.0 else (self.speed * 1.5) ** 2
            self.t = now
            self._last_meas = meas
            self._last_meas_change_t = now
            self.last_state = "snap"
            self.snaps += 1
            self.updates += 1
            return self.x

        micro_alive = (
            self.last_micro_ts is not None
            and 0.0 <= (now - float(self.last_micro_ts)) <= 0.30
            and qs > 0.0
        )

        # ---- 路径 A：输入感知推力/阻力 + 量化区间观测（01 文档 §7） ----
        if (not micro_alive) and qs > 0.0:
            self._predict_input(dt, d, q_scale=1.0)
            half_step = max(0.5, qs * 0.5)
            lo = meas - half_step
            hi = meas + half_step
            pred_x = float(self.x)
            if pred_x < lo:
                interval_innov = lo - pred_x
                boundary = lo
            elif pred_x > hi:
                interval_innov = hi - pred_x
                boundary = hi
            else:
                interval_innov = 0.0
                boundary = pred_x

            reanchor_limit = max(60.0, qs * 2.25)
            if abs(interval_innov) >= reanchor_limit:
                self.x = meas
                self.v = 0.0
                self.p00 = max(1.0, (qs ** 2) / 12.0)
                self.p01 = 0.0
                self.p11 = max(100.0, self.speed ** 2)
                self.t = now
                self._last_meas = meas
                self._last_meas_change_t = now
                self.last_state = "snap"
                self.snaps += 1
                self.updates += 1
                return self.x

            if self._last_meas is None or abs(meas - self._last_meas) >= 1e-6:
                self._last_meas = meas
                self._last_meas_change_t = now

            if interval_innov != 0.0:
                r_eff = max(self.meas_noise_floor, (qs ** 2) / 12.0)
                y = boundary - pred_x
                s = self.p00 + r_eff
                k0 = self.p00 / max(s, 1e-9)
                k1 = self.p01 / max(s, 1e-9)
                self.x = pred_x + k0 * y
                self.v = float(self.v) + k1 * y
                self.p00 -= k0 * self.p00
                self.p01 -= k0 * self.p01
                self.p11 -= k1 * self.p01
                # 区间硬约束 + 速度裁剪
                if self.x < lo:
                    self.x = lo
                elif self.x > hi:
                    self.x = hi
                if self.v > self.speed:
                    self.v = self.speed
                elif self.v < -self.speed:
                    self.v = -self.speed

            # 松键且量化观测连续稳定 ≥150ms：施加 v=0 约束，保留格内连续 X
            stable_from = max(
                self._dir_zero_since if self._dir_zero_since is not None else now,
                self._last_meas_change_t if self._last_meas_change_t is not None else now,
            )
            if d == 0 and (now - stable_from) >= 0.15:
                self.v = 0.0
                self.p01 = 0.0
                self.p11 = min(float(self.p11), 4.0)

            self.t = now
            self.last_state = "meas"
            self.updates += 1
            return self.x

        # ---- 路径 B：微观测活跃或传统点观测（quant_step<=0） ----
        if (not micro_alive) and d == 0:
            self.v *= max(0.0, 1.0 - min(dt, 0.35) * 4.5)
        self._predict(dt, q_scale=1.0)
        y = meas - self.x
        # C-440：微观测活跃期间若宏观真值与 kf.x 发生严重偏离（如 follow 视差低报 cam_dx≈0
        # 导致 45Hz step_micro 压塌 p00 并把 kf.x 钉死在 ±85~100px），禁止仅靠极低增益慢拖，
        # 立即强制吸附回宏观真值并重置协方差/微观测时间戳。
        if micro_alive and abs(y) > max(24.0, qs * 1.5):
            self.x = meas
            self.v = 0.0
            self.p00 = max(1.0, (qs ** 2) / 12.0)
            self.p01 = 0.0
            self.p11 = max(100.0, self.speed ** 2)
            self.t = now
            self.last_micro_ts = None
            self._last_meas = meas
            self._last_meas_change_t = now
            self.last_state = "snap"
            self.snaps += 1
            self.updates += 1
            return self.x
        if micro_alive:
            if abs(y) <= qs * 0.75:
                r_eff = (qs * 1.8) ** 2
            else:
                r_eff = (qs * 0.65) ** 2
        else:
            r_eff = self.r
        s = self.p00 + r_eff
        k0 = self.p00 / s
        k1 = self.p01 / s
        self.x += k0 * y
        self.v += k1 * y
        self._clamp_v()
        self.p00 -= k0 * self.p00
        self.p01 -= k0 * self.p01
        self.p11 -= k1 * self.p01
        self.t = now
        if d == 0 and (not micro_alive):
            self.v *= 0.35
        self.last_state = "meas"
        self.updates += 1
        return self.x

    def step_micro(self, now: float, delta_wx: float, *,
                   meas_std: float = 2.0, max_dt: float = 0.35,
                   base_x: Optional[float] = None) -> Optional[float]:
        """融入主屏 1px 级补偿世界位移，消除 16px 小地图量化台阶并平滑 vx。"""
        if self.x is None or self.t is None:
            return None
        now = float(now)
        dt = now - self.t
        if dt < 0.0 or dt > float(max_dt):
            return self.x
        try:
            dwx = float(delta_wx)
        except (TypeError, ValueError):
            return self.x
        if dwx != dwx or abs(dwx) > self.teleport_px:
            return self.x
        ref_x = float(self.x) if base_x is None else float(base_x)
        z = ref_x + dwx
        self._predict(dt, q_scale=1.0)
        y = z - float(self.x)
        r_micro = max(0.25, float(meas_std) ** 2)
        if dt > 0.0 and abs(dwx) / max(dt, 0.015) > self.speed * 2.5:
            r_micro = max(r_micro, max(8.0, abs(dwx) * 0.5) ** 2)
        s = self.p00 + r_micro
        k0 = self.p00 / s
        k1 = self.p01 / s
        self.x += k0 * y
        self.v += k1 * y
        self._clamp_v()
        self.p00 -= k0 * self.p00
        self.p01 -= k0 * self.p01
        self.p11 -= k1 * self.p01
        self.t = now
        self.last_micro_ts = now
        self.last_state = "micro"
        self.micro_updates += 1
        return self.x

    def extrapolate(self, now: float, dir_cmd: int = 0) -> Optional[float]:
        """没有测量时按 `dir_cmd` 速度先验外推（位移有硬上限）。"""
        if self.x is None or self.t is None:
            return None
        now = float(now)
        dt = now - self.t
        if dt <= 0.0:
            return self.x
        if dt > self.max_extrap_sec * 2.0:          # 太久没数据：别硬撑，交给上层判失效
            self.last_state = "stale"
            return self.x
        # 输入感知：知道在往哪走，就按行走速度把速度拉过去（时间常数 ~0.2s）
        if dir_cmd:
            target_v = float(dir_cmd) * self.speed
            a = min(1.0, dt / 0.2)
            self.v = self.v * (1.0 - a) + target_v * a
        else:
            self.v *= max(0.0, 1.0 - dt * 3.0)      # 无指令 → 速度快速衰减到 0
        x0 = self.x
        self._predict(dt, q_scale=6.0)              # 外推放大过程噪声，下次测量权重更高
        lim = self.speed * self.max_extrap_sec
        if self.x - x0 > lim:
            self.x = x0 + lim
        elif self.x - x0 < -lim:
            self.x = x0 - lim
        self.t = now
        self.last_state = "extrap"
        self.extrapolations += 1
        return self.x

    def snap_to(self, target: float) -> float:
        """把 x 直接吸附到目标（爬绳对齐用），速度与协方差一起收敛。"""
        self.x = float(target)
        self.v = 0.0
        self.p00 = min(self.p00, self.r * 0.25)
        self.p01 = 0.0
        if self.p11 > (self.speed * 0.3) ** 2:
            self.p11 = (self.speed * 0.3) ** 2
        self.last_state = "snap"
        self.snaps += 1
        return self.x

    def apply_tap_impulse(self, dx_px: float) -> Optional[float]:
        """C-285：把一次"点按位移"**原子**并入状态（子帧微调脉冲补偿）。"""
        if self.x is None:
            return None
        try:
            dx = float(dx_px)
        except (TypeError, ValueError):
            return self.x
        if dx != dx or dx in (float("inf"), float("-inf")):
            return self.x
        self.x = float(self.x) + dx
        self.impulses += 1
        return self.x

    def stats_text(self) -> str:
        return (f"kf_upd={self.updates} micro={self.micro_updates} extrap={self.extrapolations} "
                f"snap={self.snaps} state={self.last_state}")


class CameraDeadzoneProjector:
    """C-364：镜头边缘死区判定 + Self 连续性追踪 + 视口→世界增量投影（严禁未补偿直算）。"""

    def __init__(
        self,
        map_bounds: Optional[Tuple[float, float]] = None,
        frame_w: float = 1366.0,
        deadzone_margin_px: float = 16.0,
        max_self_jump_px: float = 90.0,
        min_anchor_score: float = 0.55,
    ) -> None:
        self.map_bounds = map_bounds
        self.frame_w = max(320.0, float(frame_w))
        self.deadzone_margin_px = max(0.0, float(deadzone_margin_px))
        self.max_self_jump_px = max(25.0, float(max_self_jump_px))
        self.min_anchor_score = max(0.0, float(min_anchor_score))
        self._prev_anchor_x: Optional[float] = None
        self._prev_ts: Optional[float] = None
        self.jump_rejects: int = 0
        self.uncompensated_rejects: int = 0

    def reset(self) -> None:
        self._prev_anchor_x = None
        self._prev_ts = None

    def classify_regime(self, macro_wx: Optional[float], frame_w: Optional[float] = None) -> str:
        if self.map_bounds is None or macro_wx is None:
            return "follow"
        mx0, mx1 = float(self.map_bounds[0]), float(self.map_bounds[1])
        fw = max(320.0, float(frame_w or self.frame_w))
        if (mx1 - mx0) <= fw:
            return "single_screen"
        half_fw = 0.5 * fw
        if float(macro_wx) <= mx0 + half_fw - self.deadzone_margin_px:
            return "left_deadzone"
        if float(macro_wx) >= mx1 - half_fw + self.deadzone_margin_px:
            return "right_deadzone"
        return "follow"

    def project(
        self,
        now: float,
        *,
        anchor_x: Optional[float],
        anchor_score: float = 1.0,
        macro_wx: Optional[float] = None,
        cam_dx_screen: Optional[float] = None,
        frame_w: Optional[float] = None,
    ) -> CameraDelta:
        now = float(now)
        if anchor_x is None or float(anchor_score) < self.min_anchor_score:
            self.reset()
            return CameraDelta(False, 0.0, "fallback", 0.0, "no_anchor")
        ax = float(anchor_x)
        if ax != ax:
            self.reset()
            return CameraDelta(False, 0.0, "fallback", 0.0, "nan_anchor")

        regime = self.classify_regime(macro_wx, frame_w=frame_w)
        if self._prev_anchor_x is None or self._prev_ts is None:
            self._prev_anchor_x = ax
            self._prev_ts = now
            return CameraDelta(False, 0.0, regime, 0.0, "init")

        dt = now - self._prev_ts
        if dt <= 0.0 or dt > 0.35:
            self._prev_anchor_x = ax
            self._prev_ts = now
            return CameraDelta(False, 0.0, regime, 0.0, "stale_anchor")

        da = ax - self._prev_anchor_x
        jump_lim = max(self.max_self_jump_px, 280.0 * dt)
        if abs(da) > jump_lim:
            # Self 连续性护栏：防锚点跳锁到同屏其他玩家
            self._prev_anchor_x = ax
            self._prev_ts = now
            self.jump_rejects += 1
            return CameraDelta(False, 0.0, "fallback", 0.0, "self_jump")

        self._prev_anchor_x = ax
        self._prev_ts = now

        if regime in ("single_screen", "left_deadzone", "right_deadzone"):
            return CameraDelta(True, da, regime, 0.95, "deadzone_direct")

        if cam_dx_screen is None:
            self.uncompensated_rejects += 1
            return CameraDelta(False, 0.0, "fallback", 0.0, "no_cam_dx_in_follow")

        cdx = float(cam_dx_screen)
        if cdx != cdx:
            return CameraDelta(False, 0.0, "fallback", 0.0, "nan_cam_dx")
        # 相机右移时背景/物体在屏幕上左移（cam_dx_screen < 0）→ 世界位移 = Δanchor_x - cam_dx_screen
        return CameraDelta(True, da - cdx, "follow", 0.85, "follow_compensated")


class UnifiedNavEstimator:
    """高低频融合统一导航状态估计器（5Hz 小地图宏观锚定 + 60Hz 主屏微观补偿）。"""

    def __init__(
        self,
        kf: XKalman,
        projector: CameraDeadzoneProjector,
        *,
        quant_step: float = 16.0,
    ) -> None:
        self.kf = kf
        self.projector = projector
        self.quant_step = max(0.0, float(quant_step))
        self.world_y: float = 0.0
        self.macro_wx: Optional[float] = None
        self.macro_ts: float = 0.0
        self.regime: str = "minimap_only"
        self.confidence: float = 0.0
        self.micro_active: bool = False
        self.last_ts: float = 0.0
        self._prev_anchor_wx: Optional[float] = None
        self._prev_anchor_ts: float = 0.0
        self._last_idle_ts: Optional[float] = None
        # C-440：follow 模式下若背景视差触发宏观散度复位，短暂抑制 follow 微融合（不阻断死区）
        self._follow_suppress_until: float = 0.0
        self.follow_parallax_resets: int = 0

    def reset(self) -> None:
        self.kf.reset()
        self.projector.reset()
        self.macro_wx = None
        self.macro_ts = 0.0
        self.regime = "minimap_only"
        self.confidence = 0.0
        self.micro_active = False
        self.last_ts = 0.0
        self._prev_anchor_wx = None
        self._prev_anchor_ts = 0.0
        self._last_idle_ts = None
        self._follow_suppress_until = 0.0

    def update_macro(
        self,
        now: float,
        world_x: Optional[float],
        world_y: Optional[float] = None,
        *,
        matched: bool = True,
        dir_cmd: int = 0,
    ) -> Optional[NavState]:
        now = float(now)
        if world_y is not None:
            self.world_y = float(world_y)
        meas = float(world_x) if (matched and world_x is not None) else None
        if meas is not None:
            self.macro_wx = meas
            self.macro_ts = now
        prev_regime = self.regime
        x = self.kf.step(now, meas, dir_cmd=int(dir_cmd or 0), quant_step=self.quant_step)
        if x is None:
            return None
        if self.kf.last_state == "snap":
            self._prev_anchor_wx = None
            self._prev_anchor_ts = 0.0
            self.projector.reset()
            if prev_regime == "follow":
                self._follow_suppress_until = max(self._follow_suppress_until, now + 2.0)
                self.follow_parallax_resets += 1
        self.last_ts = now
        self.micro_active = (
            self.kf.last_micro_ts is not None
            and 0.0 <= (now - float(self.kf.last_micro_ts)) <= 0.30
        )
        if not self.micro_active:
            self.regime = "minimap_only" if matched else "kf_extrap"
            self.confidence = 0.55 if matched else 0.25
        return self.state(now)

    def update_micro(
        self,
        now: float,
        *,
        anchor_x: Optional[float],
        anchor_score: float = 1.0,
        cam_dx_screen: Optional[float] = None,
        frame_w: Optional[float] = None,
        world_y: Optional[float] = None,
        dir_cmd: int = 0,
    ) -> Optional[NavState]:
        now = float(now)
        if world_y is not None:
            self.world_y = float(world_y)
        if self.kf.x is None:
            return None
        cd = self.projector.project(
            now,
            anchor_x=anchor_x,
            anchor_score=anchor_score,
            macro_wx=self.macro_wx if self.macro_wx is not None else self.kf.x,
            cam_dx_screen=cam_dx_screen,
            frame_w=frame_w,
        )
        _div_lim = max(24.0, self.quant_step * 1.5)
        _macro_fresh = (self.macro_wx is not None and 0.0 <= (now - self.macro_ts) <= 0.15)
        if cd.valid and cd.regime == "follow" and now < self._follow_suppress_until:
            # C-440：follow 视差抑制窗口内，跳过低置信背景位移微融合，退回纯小地图 + 输入感知路径 A
            self._prev_anchor_wx = None
            self._last_idle_ts = now
            self.micro_active = False
            self.regime = "minimap_only"
            self.confidence = 0.55 if self.macro_wx is not None else 0.25
        elif cd.valid:
            _diverged = _macro_fresh and abs(float(self.kf.x) - float(self.macro_wx)) > _div_lim
            if not _diverged:
                base_x = (
                    self._prev_anchor_wx
                    if (self._prev_anchor_wx is not None and 0.0 < (now - self._prev_anchor_ts) <= 0.35)
                    else None
                )
                self.kf.step_micro(now, cd.delta_wx, base_x=base_x)
                _diverged = _macro_fresh and abs(float(self.kf.x) - float(self.macro_wx)) > _div_lim
            # C-440：即便 cd.valid，只要宏观真值新鲜且严重偏离，立即强制复位并抑制 follow 视差
            if _diverged:
                self.kf.x = float(self.macro_wx)
                self.kf.v = 0.0
                self.kf.p00 = max(1.0, (self.quant_step ** 2) / 12.0) if self.quant_step > 0.0 else self.kf.r
                self.kf.p01 = 0.0
                self.kf.last_micro_ts = None
                self.kf.last_state = "snap"
                self._prev_anchor_wx = None
                self._prev_anchor_ts = 0.0
                self.projector.reset()
                self.micro_active = False
                self.regime = "minimap_only"
                self.confidence = 0.55
                if cd.regime == "follow":
                    self._follow_suppress_until = max(self._follow_suppress_until, now + 2.0)
                    self.follow_parallax_resets += 1
            else:
                self._prev_anchor_wx = float(self.kf.x)
                self._prev_anchor_ts = now
                self._last_idle_ts = now
                self.micro_active = True
                self.regime = cd.regime
                self.confidence = cd.confidence
        else:
            _idle_ref = self._last_idle_ts if self._last_idle_ts is not None else self.kf.t
            if _idle_ref is not None:
                dt_idle = max(0.0, min(0.35, now - float(_idle_ref)))
                if int(dir_cmd or 0) == 0:
                    self.kf.v *= max(0.0, 1.0 - dt_idle * 8.0)
            self._last_idle_ts = now
            if cd.reason == "init" and self.kf.x is not None:
                self._prev_anchor_wx = float(self.kf.x)
                self._prev_anchor_ts = now
            elif cd.reason in ("no_anchor", "low_score", "bad_dt") and (now - self._prev_anchor_ts) > 0.35:
                self._prev_anchor_wx = None
            if (
                self.macro_wx is not None
                and abs(float(self.kf.x) - float(self.macro_wx)) > max(20.0, self.quant_step * 1.5)
                and cd.reason in ("no_anchor", "self_jump", "no_cam_dx_in_follow", "stale_anchor")
            ):
                self.kf.x = float(self.macro_wx)
                self.kf.v = 0.0
                self.kf.last_micro_ts = None
                self.kf.last_state = "meas"
                self._prev_anchor_wx = None
                self._prev_anchor_ts = 0.0
                self.micro_active = False
                self.regime = "minimap_only"
                self.confidence = 0.55
                self.last_ts = now
                return self.state(now)
            self.micro_active = (
                self.kf.last_micro_ts is not None
                and 0.0 <= (now - float(self.kf.last_micro_ts)) <= 0.30
            )
            if not self.micro_active:
                self.regime = "minimap_only"
                self.confidence = max(0.25, 0.50 if self.macro_wx is not None else 0.20)
        self.last_ts = now
        return self.state(now)

    def state(self, now: Optional[float] = None) -> Optional[NavState]:
        if self.kf.x is None:
            return None
        ts = float(self.last_ts if now is None else now)
        return NavState(
            world_x=float(self.kf.x),
            world_y=float(self.world_y),
            vx=float(self.kf.v),
            confidence=float(self.confidence),
            regime=str(self.regime),
            micro_active=bool(self.micro_active),
            ts=ts,
        )
