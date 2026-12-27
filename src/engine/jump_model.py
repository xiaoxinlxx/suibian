"""jump_model.py - 跳跃运动学模型（解析公式 + 离散步进仿真）

参考依据：
  `参考/SKILL.md`：gravity≈2000、jump_vy0≈-555、max_fall_speed≈670、walk_speed=125×speed%
  `参考/04_拓扑地图建模与路径规划.md`：`natural_fall_time(drop_y, gravity=2000, terminal=670)`
  `src/engine/motion_controller.py`：`fall_sec = sqrt(2*drop_y/g)`、跳跃顶点/滞空推导

本文件新增（参考里没有的）：
  1. **解析解**：给定竖直差 Δy 求落地时间与极限水平跨度；
  2. **离散步进仿真** `simulate_jump()`：用于拓扑建图时判定"跳不跳得上"，避免解方程踩边界；
  4. `reach_test()`：把轨迹与 foothold 线段做相交测试，并留安全边距（默认 18px）。

坐标系约定：**屏幕坐标（y 向下为正）**，因此 v_y0 为负值表示向上。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple


@dataclass
class JumpPhysics:
    gravity: float = 2000.0            # px/s²
    jump_vy0: float = -555.0           # px/s（负=向上）
    walk_speed: float = 125.0          # px/s @100% 移速
    terminal_fall: float = 670.0       # px/s
    safety_margin: float = 18.0        # 建图/判定安全边距
    # C-410 / C-437：Unity 实际端 Physics.wzjson 实测全量常量（assets/unity_physics.json 验证一致）
    walk_force: float = 140000.0       # 地面推力（walkForce）
    walk_drag: float = 80000.0         # 地面阻力（walkDrag）
    float_drag1: float = 100000.0      # 空中超速阻力（floatDrag1）
    float_drag: float = 10000.0        # 空中常规阻力（floatDrag2）
    float_coefficient: float = 0.01    # 空中水平力/阻力系数（floatCoefficient）
    slip_force: float = 60000.0        # 滑行地形推力（slipForce）
    slip_speed: float = 120.0          # 滑行地形极速（slipSpeed）
    min_friction: float = 0.05         # 最小摩擦系数（minFriction）
    max_friction: float = 2.0          # 最大摩擦系数（maxFriction）
    mass: float = 100.0                # 角色质量
    map_fs: float = 1.0                # 地面摩擦系数 fs（普通地形=1.0）


PHYS = JumpPhysics()


def physics_for(
    jump_power_pct: float = 100.0,
    speed_pct: float = 100.0,
    p: JumpPhysics = PHYS,
) -> JumpPhysics:
    """按跳跃力与移速百分比返回缩放后的 JumpPhysics（默认 100% 与 PHYS 一致）。"""
    jp = max(0.5, min(2.0, float(jump_power_pct) / 100.0))
    sp = max(0.2, min(3.0, float(speed_pct) / 100.0))
    return JumpPhysics(
        gravity=p.gravity,
        jump_vy0=p.jump_vy0 * jp,
        walk_speed=p.walk_speed * sp,
        terminal_fall=p.terminal_fall,
        safety_margin=p.safety_margin,
        walk_force=p.walk_force,
        walk_drag=p.walk_drag,
        float_drag1=p.float_drag1,
        float_drag=p.float_drag,
        float_coefficient=p.float_coefficient,
        slip_force=p.slip_force,
        slip_speed=p.slip_speed,
        min_friction=p.min_friction,
        max_friction=p.max_friction,
        mass=p.mass,
        map_fs=p.map_fs,
    )


# ---------------- C-410：客户端原版地面/空中物理纯函数 ----------------
def walk_accel(p: JumpPhysics = PHYS, fs: Optional[float] = None) -> float:
    """地面按住方向键加速度（px/s²）：`(walk_force / mass) * fs`，默认 1400.0。"""
    eff_fs = float(p.map_fs if fs is None else fs)
    return (float(p.walk_force) / max(1e-6, float(p.mass))) * eff_fs


def walk_decel(p: JumpPhysics = PHYS, fs: Optional[float] = None) -> float:
    """地面松键减速度（px/s²）：`(walk_drag / mass) * fs`，默认 800.0。"""
    eff_fs = float(p.map_fs if fs is None else fs)
    return (float(p.walk_drag) / max(1e-6, float(p.mass))) * eff_fs


def walk_distance(t: float, p: JumpPhysics = PHYS, fs: Optional[float] = None) -> float:
    """从静止持续按住方向键 `t` 秒的精确位移（先匀加速至 walk_speed，后匀速巡航）。"""
    t = max(0.0, float(t))
    if t <= 0.0:
        return 0.0
    a = walk_accel(p, fs=fs)
    v_max = max(0.0, float(p.walk_speed))
    if a <= 1e-9:
        return 0.0
    t_acc = v_max / a
    if t <= t_acc:
        return 0.5 * a * t * t
    return 0.5 * a * t_acc * t_acc + v_max * (t - t_acc)


def stop_distance(vx: float, p: JumpPhysics = PHYS, fs: Optional[float] = None) -> float:
    """松开方向键后地面滑行制动距离：`vx² / (2 * walk_decel)`。"""
    d = walk_decel(p, fs=fs)
    if d <= 1e-9:
        return 0.0
    v = float(vx)
    return (v * v) / (2.0 * d)


def brake_hold_time(vx: float, p: JumpPhysics = PHYS, fs: Optional[float] = None) -> float:
    """C-437：地面按反方向键主动刹停所需时长：`|vx| / (walk_accel + walk_decel)`。"""
    a_total = walk_accel(p, fs=fs) + walk_decel(p, fs=fs)
    if a_total <= 1e-9:
        return 0.0
    return abs(float(vx)) / a_total


def walk_time_for_distance(dist: float, p: JumpPhysics = PHYS, fs: Optional[float] = None) -> float:
    """C-437：`walk_distance` 解析反函数——从静止走完 `dist` 像素所需持续按键时长（秒）。"""
    d = max(0.0, float(dist))
    if d <= 0.0:
        return 0.0
    a = walk_accel(p, fs=fs)
    v_max = max(0.0, float(p.walk_speed))
    if a <= 1e-9 or v_max <= 1e-9:
        return 0.0
    t_acc = v_max / a
    d_acc = 0.5 * a * t_acc * t_acc
    if d <= d_acc:
        return math.sqrt(2.0 * d / a)
    return t_acc + (d - d_acc) / v_max


def air_step(
    x: float,
    y: float,
    vx: float,
    vy: float,
    direction: int,
    dt: float,
    p: JumpPhysics = PHYS,
) -> Tuple[float, float, float, float]:
    """空中单步积分（还原 `Physics.wzjson`：`floatCoefficient=0.01` + `floatDrag1/2` 分段阻力）。"""
    dt = max(0.0, float(dt))
    x = float(x)
    y = float(y)
    vx = float(vx)
    vy = float(vy)
    d = int(max(-1, min(1, int(direction or 0))))
    mass = max(1e-6, float(p.mass))
    fc = float(p.float_coefficient)
    v_cap = float(p.walk_speed)
    if d != 0:
        ax = (float(p.walk_force) * fc / mass) * float(d)
        vx_new = vx + ax * dt
        if d > 0 and vx < v_cap:
            vx_new = min(v_cap, vx_new)
        elif d < 0 and vx > -v_cap:
            vx_new = max(-v_cap, vx_new)
    else:
        drag = float(p.float_drag1) if abs(vx) > v_cap else float(p.float_drag)
        ad = (drag * fc / mass)
        if vx > 0.0:
            vx_new = max(0.0, vx - ad * dt)
        elif vx < 0.0:
            vx_new = min(0.0, vx + ad * dt)
        else:
            vx_new = 0.0
    vy_new = min(float(p.terminal_fall), vy + float(p.gravity) * dt)
    x_new = x + 0.5 * (vx + vx_new) * dt
    y_new = y + 0.5 * (vy + vy_new) * dt
    return x_new, y_new, vx_new, vy_new


def rope_runup_for_offset(
    offset_px: float,
    p: JumpPhysics = PHYS,
    *,
    jump_pct: float = 100.0,
    fs: Optional[float] = None,
    air_cross_frac: float = 1.55,
    min_runup: float = 0.08,
    max_runup: float = 0.42,
) -> float:
    """C-437：基于 `Physics.wzjson` 反算斜跳抓绳的最佳助跑时长。

    求解 `walk_distance(t) + air_dx(vx_takeoff(t), t_grab) == offset_px`，
    其中 `t_grab = peak_time * air_cross_frac` 落在跳跃顶点至上升/下降抓绳窗口内。
    纯计算（12 步二分 <0.02ms），自动适配任意 `speed_pct / jump_pct / map_fs`。
    """
    off = max(0.0, float(offset_px))
    if off <= 1.0:
        return float(min_runup)
    t_grab = max(0.08, peak_time(p, jump_pct=jump_pct) * float(air_cross_frac))
    a = walk_accel(p, fs=fs)
    v_max = max(1.0, float(p.walk_speed))
    vy0 = _eff_vy0(p, jump_pct)

    def _total_dx(t_run: float) -> float:
        g_dx = walk_distance(t_run, p, fs=fs)
        vx0 = min(v_max, a * t_run)
        x, y, vx, vy = 0.0, 0.0, vx0, vy0
        steps = 8
        dt = t_grab / float(steps)
        for _ in range(steps):
            x, y, vx, vy = air_step(x, y, vx, vy, 1, dt, p)
        return g_dx + x

    lo, hi = float(min_runup), float(max_runup)
    if _total_dx(lo) >= off:
        return lo
    if _total_dx(hi) <= off:
        return hi
    for _ in range(12):
        mid = 0.5 * (lo + hi)
        if _total_dx(mid) < off:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi), 4)


# ---------------- 解析公式 ----------------
def _eff_vy0(p: JumpPhysics, jump_pct: float = 100.0) -> float:
    jp = max(0.5, min(2.0, float(jump_pct) / 100.0))
    return p.jump_vy0 * jp


def peak_height(p: JumpPhysics = PHYS, jump_pct: float = 100.0) -> float:
    vy0 = _eff_vy0(p, jump_pct)
    return (vy0 ** 2) / (2.0 * p.gravity)


def peak_time(p: JumpPhysics = PHYS, jump_pct: float = 100.0) -> float:
    return abs(_eff_vy0(p, jump_pct)) / p.gravity


def air_time_same_level(p: JumpPhysics = PHYS, jump_pct: float = 100.0) -> float:
    return 2.0 * peak_time(p, jump_pct=jump_pct)


def max_span_same_level(speed_pct: float = 100.0, p: JumpPhysics = PHYS,
                        jump_pct: float = 100.0) -> float:
    return p.walk_speed * (speed_pct / 100.0) * air_time_same_level(p, jump_pct=jump_pct)


def landing_time_for_dy(dy: float, p: JumpPhysics = PHYS,
                        jump_pct: float = 100.0) -> Optional[float]:
    """跳起后下降支落到相对高度 dy（屏幕坐标，向上为负）所需时间；无解返回 None。

    解 0.5*g*t² + v_y0*t - dy = 0，取下降支正根 (-v_y0 + sqrt(disc)) / g
    （与 04_拓扑地图建模与路径规划 §4.2 及 platform_graph._jump_model_landing_x 一致；
    避免 dy < 0 时误取上升支穿台时间）。
    """
    a = 0.5 * p.gravity
    b = _eff_vy0(p, jump_pct)
    c = -dy
    disc = b * b - 4 * a * c
    if disc < 0:
        return None
    t_desc = (-b + math.sqrt(disc)) / (2 * a)
    return t_desc if t_desc > 0 else None


def max_span_for_dy(dy: float, speed_pct: float = 100.0,
                    p: JumpPhysics = PHYS,
                    jump_pct: float = 100.0) -> Optional[float]:
    t = landing_time_for_dy(dy, p, jump_pct=jump_pct)
    if t is None:
        return None
    return p.walk_speed * (speed_pct / 100.0) * t


# ---------------- 离散步进仿真 ----------------
def simulate_jump(x0: float, y0: float, vx: float, vy0: Optional[float] = None,
                  p: JumpPhysics = PHYS, dt: float = 0.016,
                  max_t: float = 1.5, direction: int = 0) -> List[Tuple[float, float, float]]:
    """C-437：基于 `Physics.wzjson` `air_step` 的离散跳跃轨迹仿真 `[(t, x, y)...]`。"""
    vy = float(p.jump_vy0 if vy0 is None else vy0)
    x, y, cur_vx = float(x0), float(y0), float(vx)
    t = 0.0
    out: List[Tuple[float, float, float]] = []
    while t < max_t:
        x, y, cur_vx, vy = air_step(x, y, cur_vx, vy, direction, dt, p)
        t += dt
        out.append((t, x, y))
    return out


def reach_test(x0: float, y0: float, vx: float, target_y: float,
               x_range: Tuple[float, float], p: JumpPhysics = PHYS,
               dt: float = 0.016) -> Tuple[bool, dict]:
    """跳跃能否落到目标高度且水平落在 [x1,x2]（含安全边距）。"""
    lo, hi = x_range
    lo += p.safety_margin
    hi -= p.safety_margin
    if hi <= lo:
        return False, {"reason": "目标平台太窄"}
    traj = simulate_jump(x0, y0, vx, p=p, dt=dt)
    # 先上升越过目标高度（y <= target_y），再下降回落穿过该高度时才算"落到平台上"
    above = False
    for (t, x, y) in traj:
        if not above and y <= target_y:
            above = True
        if above and y > target_y:
            ok = lo <= x <= hi
            return ok, {"t": round(t, 3), "x": round(x, 1), "y": round(y, 1),
                        "range": (round(lo, 1), round(hi, 1))}
    if above:
        return True, {"reason": "越过目标高度且未回落（视为可落上）"}
    return False, {"reason": "未到达目标高度"}


@dataclass
class JumpFeasibility:
    """起跳前动作可行性评估结果（C-364，纯计算，零阻塞）。"""
    ok: bool
    decision: str = "go"          # go | delay | brake | realign
    reason: str = ""
    delay_sec: float = 0.05


def evaluate_jump_feasibility(
    action: str,
    *,
    world_x: Optional[float] = None,
    vx: Optional[float] = None,
    confidence: float = 1.0,
    from_bounds: Optional[Tuple[float, float]] = None,
    aim_dir: Optional[str] = None,
    max_up_vx: float = 45.0,
    max_rope_vx: float = 40.0,
    max_opp_vx: float = 45.0,
    min_edge_margin: float = 10.0,
    min_confidence: float = 0.35,
) -> JumpFeasibility:
    """C-364：起跳前动作可行性评估（基于统一状态 `(world_x, vx, confidence)`）。

    - `JUMP_UP` / `JUMP_CLIMB_ROPE_UP`：置信度不足或横向余速未刹停时延后 1~2 帧或刹车；
    - `JUMP_LEFT` / `JUMP_RIGHT`：反向余速过大 → 刹车；或高速惯性 80ms 内将越出台沿
      `min_edge_margin` → 拦截延后/微修，防硬跳飞过头。
    """
    conf = float(confidence if confidence is not None else 1.0)
    if conf < float(min_confidence):
        return JumpFeasibility(
            ok=False,
            decision="delay",
            reason=f"定位置信度偏低({conf:.2f}<{min_confidence:.2f})",
            delay_sec=0.05,
        )

    act = str(action or "").upper()
    v = None if vx is None else float(vx)

    if act == "JUMP_UP":
        if v is not None and abs(v) > float(max_up_vx):
            dec = "brake" if abs(v) > 75.0 else "delay"
            return JumpFeasibility(
                ok=False,
                decision=dec,
                reason=f"JUMP_UP 横向余速未刹停(vx={v:+.0f}px/s)",
                delay_sec=0.05,
            )
        return JumpFeasibility(ok=True, decision="go", reason="ok")

    if act.startswith("JUMP_CLIMB"):
        if v is not None and abs(v) > float(max_rope_vx):
            dec = "brake" if abs(v) > 75.0 else "delay"
            return JumpFeasibility(
                ok=False,
                decision=dec,
                reason=f"抓绳前横向余速过大(vx={v:+.0f}px/s)",
                delay_sec=0.05,
            )
        return JumpFeasibility(ok=True, decision="go", reason="ok")

    if act.startswith(("JUMP_LEFT", "JUMP_RIGHT")):
        d = str(aim_dir or ("left" if act.startswith("JUMP_LEFT") else "right")).lower()
        if v is not None:
            if (d == "left" and v > float(max_opp_vx)) or (d == "right" and v < -float(max_opp_vx)):
                return JumpFeasibility(
                    ok=False,
                    decision="brake",
                    reason=f"{act} 反向余速过大(vx={v:+.0f}px/s)",
                    delay_sec=0.05,
                )
            if world_x is not None and from_bounds is not None:
                try:
                    x0, x1 = float(from_bounds[0]), float(from_bounds[1])
                    wx = float(world_x)
                    pred_wx = wx + v * 0.08
                    if d == "right" and v > float(max_up_vx):
                        if (x1 - pred_wx) < float(min_edge_margin) and (x1 - wx) >= 0.0:
                            return JumpFeasibility(
                                ok=False,
                                decision="realign",
                                reason=f"向右助跑惯性接近崖沿(余量 {x1 - pred_wx:.1f}px)",
                                delay_sec=0.05,
                            )
                    elif d == "left" and v < -float(max_up_vx):
                        if (pred_wx - x0) < float(min_edge_margin) and (wx - x0) >= 0.0:
                            return JumpFeasibility(
                                ok=False,
                                decision="realign",
                                reason=f"向左助跑惯性接近崖沿(余量 {pred_wx - x0:.1f}px)",
                                delay_sec=0.05,
                            )
                except (TypeError, ValueError, IndexError):
                    pass

    return JumpFeasibility(ok=True, decision="go", reason="ok")


def describe(p: JumpPhysics = PHYS) -> str:
    return (f"重力={p.gravity} 起跳速度={p.jump_vy0} 顶点高={peak_height(p):.1f}px "
            f"滞空={air_time_same_level(p):.3f}s 平地跨度@100%={max_span_same_level(100, p):.1f}px "
            f"@140%={max_span_same_level(140, p):.1f}px")
