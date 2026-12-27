"""combat_fluidity.py - C-446：在线滑行模型（CoastModel）+ 顺滑无刹车走位 + 对称 AOE 推拉面向。

参考 `Veneno670/MapleTool` 的 `combat/sweep/motion.py` 与 `combat/facing_push.py`，
全部为纯计算、零阻塞（40Hz 控制循环友好）：
  1. `CoastModel`：用 EMA（alpha=0.30）在线学习当前移速/雪地摩擦下满速松键后的滑行距离，
     支持 `flow_walk` 提前松键滑行到位（不刹车、不回头微调），残差由攻击盒与随机尾偏吸收；
  2. `choose_symmetric_aoe_facing()`：针对对称双向群攻（如冰雷双向 AOE），用 1 步推拉物理
     前瞻评分，兼顾悬崖防自杀吸怪、防背后近身怪吸到贴脸、以及把边缘怪聚回平台腹地。
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

from src.core.humanize import bounded_offset


class CoastModel:
    """在线滑行距离 EMA 估计器（默认初始 24px，范围 [0, 80]px）。"""

    def __init__(
        self,
        *,
        initial_px: float = 24.0,
        alpha: float = 0.30,
        min_px: float = 0.0,
        max_px: float = 80.0,
        settle_min_sec: float = 0.22,
        settle_max_sec: float = 0.48,
        rng: Optional[random.Random] = None,
    ) -> None:
        self._min_px = float(min_px)
        self._max_px = max(self._min_px, float(max_px))
        self._alpha = max(0.05, min(1.0, float(alpha)))
        self._coast_px = max(self._min_px, min(self._max_px, float(initial_px)))
        self._settle_min = float(settle_min_sec)
        self._settle_max = max(self._settle_min, float(settle_max_sec))
        self._rng = rng or random.Random()
        self.samples = 0

        # 待结算的最近一次松键样本：(release_x, dir_sign, release_ts)
        self._pending: Optional[Tuple[float, int, float]] = None

    @property
    def coast_px(self) -> float:
        return self._coast_px

    def note_release(self, world_x: float, direction: str, now: float) -> None:
        """满速走位松开方向键时记录起点，待 0.22~0.48s 静止后自动结算真实滑行距离。"""
        sign = 1 if str(direction) == "right" else (-1 if str(direction) == "left" else 0)
        if sign == 0:
            self._pending = None
            return
        self._pending = (float(world_x), sign, float(now))

    def cancel_pending(self) -> None:
        """重新按下方向键、跳起或被击退时取消未结算的滑行样本。"""
        self._pending = None

    def observe(self, world_x: float, now: float, *, moving_key_held: bool = False) -> Optional[float]:
        """在 40Hz tick 中喂入最新 world_x，到期自动更新 EMA。"""
        if moving_key_held:
            self._pending = None
            return None
        if self._pending is None:
            return None
        rel_x, sign, rel_ts = self._pending
        age = float(now) - rel_ts
        if age < self._settle_min:
            return None
        self._pending = None
        if age > self._settle_max:
            return None
        delta = sign * (float(world_x) - rel_x)
        # 过滤反向击退或瞬移跳变
        if delta < -8.0 or delta > self._max_px * 1.6:
            return None
        obs = max(self._min_px, min(self._max_px, delta))
        self._coast_px = (1.0 - self._alpha) * self._coast_px + self._alpha * obs
        self.samples += 1
        return self._coast_px

    def sample_walk_tail_px(self, lo: float = -6.0, hi: float = 12.0) -> float:
        """为日常走位增加轻度随机尾偏，避免每次滑行停在完全一致的像素。"""
        return bounded_offset(2.0, 3.2, lo, hi, rng=self._rng)

    def should_release_flow_walk(
        self,
        cur_x: float,
        target_x: float,
        direction: str,
        *,
        tail_bias_px: float = 0.0,
        min_remaining_px: float = 4.0,
    ) -> bool:
        """判断是否已进入滑行提前量——到达即松键，不刹车也不回头微调。"""
        sign = 1 if str(direction) == "right" else (-1 if str(direction) == "left" else 0)
        if sign == 0:
            return True
        remaining = sign * (float(target_x) - float(cur_x))
        threshold = max(float(min_remaining_px), self._coast_px + float(tail_bias_px))
        return remaining <= threshold


@dataclass(frozen=True)
class FacingPushDecision:
    facing: str              # "left" | "right"
    score_left: float
    score_right: float
    urgent: bool             # True 表示悬崖防自杀吸怪，建议立即转向
    reason: str


def choose_symmetric_aoe_facing(
    *,
    player_x: float,
    cur_facing: str,
    mob_dxs: Sequence[float],
    left_margin_px: Optional[float] = None,
    right_margin_px: Optional[float] = None,
    aoe_reach: float = 150.0,
    push_px: float = 21.0,
    cliff_margin_px: float = 110.0,
    suck_bump_px: float = 78.0,
    switch_hysteresis: float = 45.0,
) -> FacingPushDecision:
    """为对称双向 AOE 技能评估左/右朝向风险与聚怪收益（1 步推拉物理模拟）。

    约定：
    - `mob_dxs`: 盒内（或近距）活怪相对角色的水平偏移 `mob_x - player_x`（右为正、左为负）。
    - 假设对称群攻施法时，怪物整体沿 `facing` 方向产生约 `push_px` 位移（面向右则 `dx += push_px`，
      面向左则 `dx -= push_px`；即身后的怪会被往角色方向拉近，身前的怪会被往外推）。
    """
    cur = "left" if str(cur_facing) == "left" else "right"
    if not mob_dxs:
        return FacingPushDecision(cur, 0.0, 0.0, False, "no_mobs")

    def _eval(cand: str) -> Tuple[float, bool, str]:
        shift = float(push_px) if cand == "right" else -float(push_px)
        score = 0.0
        urgent = False
        reason = "balanced"

        near_left_cliff = left_margin_px is not None and float(left_margin_px) <= cliff_margin_px
        near_right_cliff = right_margin_px is not None and float(right_margin_px) <= cliff_margin_px

        for dx in mob_dxs:
            dx_f = float(dx)
            next_dx = dx_f + shift
            # 1. 悬崖防自杀吸怪（最高权重）
            # 角色贴近左崖且怪在右侧（内侧）→ 若面向左，shift<0 会把右侧怪拉向角色/左崖
            if near_left_cliff and dx_f > 0.0 and shift < 0.0 and abs(next_dx) < abs(dx_f):
                score -= 1200.0
                urgent = True
                reason = "cliff_protect_left"
            elif near_right_cliff and dx_f < 0.0 and shift > 0.0 and abs(next_dx) < abs(dx_f):
                score -= 1200.0
                urgent = True
                reason = "cliff_protect_right"

            # 2. 防背后近身怪被吸到贴脸撞飞（<78px）
            if abs(dx_f) <= suck_bump_px and abs(next_dx) < abs(dx_f) and abs(next_dx) <= 45.0:
                score -= 500.0
                if not urgent:
                    reason = "avoid_suck_bump"

            # 3. 聚怪进攻击盒腹地 / 避免把边缘怪推出有效射程
            was_in = abs(dx_f) <= aoe_reach
            still_in = abs(next_dx) <= aoe_reach
            if was_in and not still_in:
                score -= 120.0
            elif still_in and abs(next_dx) < abs(dx_f) and abs(next_dx) > 45.0:
                score += 65.0
                if reason == "balanced":
                    reason = "pull_into_box"

            # 4. 平台内侧偏好（远离已知崖边）
            if near_left_cliff and next_dx > dx_f:
                score += 35.0
            elif near_right_cliff and next_dx < dx_f:
                score += 35.0

        return score, urgent, reason

    sl, ul, rl = _eval("left")
    sr, ur, rr = _eval("right")

    # 若另一朝向明显更优（超过迟滞阈值或触发悬崖急护），才切换朝向，防抽搐
    if cur == "left":
        if sr > sl + float(switch_hysteresis) or (ul and not ur and sr > sl):
            return FacingPushDecision("right", sl, sr, ul, rr if rr != "balanced" else rl)
        return FacingPushDecision("left", sl, sr, False, rl)
    else:
        if sl > sr + float(switch_hysteresis) or (ur and not ul and sl > sr):
            return FacingPushDecision("left", sl, sr, ur, rl if rl != "balanced" else rr)
        return FacingPushDecision("right", sl, sr, False, rr)


@dataclass(frozen=True)
class ChaseStepDecision:
    """C-448：追怪一步决策（迎面来怪原地等 vs 外推落点追击）。"""
    action: str          # "wait" | "chase"
    goal_dx: float       # 相对当前角色位置的目标水平位移（正=右，负=左）
    est_vx: float        # 估计的怪物水平速度（px/s）
    reason: str


class MobVelocityTracker:
    """C-448：轻量级怪物横向速度估计器（纯最近邻匹配，零依赖、零阻塞）。"""

    def __init__(
        self,
        *,
        max_match_px: float = 65.0,
        max_mob_speed: float = 180.0,
        min_track_age_s: float = 0.18,
        ttl_s: float = 0.8,
    ) -> None:
        self._max_match = float(max_match_px)
        self._max_speed = float(max_mob_speed)
        self._min_age = float(min_track_age_s)
        self._ttl = float(ttl_s)
        # list of [first_ts, last_ts, last_x, last_y, vx]
        self._tracks: list = []

    def update(self, mob_points: Sequence[Tuple[float, float]], now: float) -> None:
        t = float(now)
        alive = [tr for tr in self._tracks if (t - tr[1]) <= self._ttl]
        used = set()
        new_tracks = []
        for mx, my in mob_points:
            mx_f, my_f = float(mx), float(my)
            best_i = -1
            best_d = self._max_match
            for idx, tr in enumerate(alive):
                if idx in used:
                    continue
                d = abs(mx_f - tr[2]) + 0.5 * abs(my_f - tr[3])
                if d <= best_d:
                    best_d = d
                    best_i = idx
            if best_i >= 0:
                used.add(best_i)
                tr = alive[best_i]
                dt = t - tr[1]
                vx = tr[4]
                if dt >= 0.03:
                    raw_vx = (mx_f - tr[2]) / dt
                    if abs(raw_vx) <= self._max_speed * 1.5:
                        vx = 0.55 * tr[4] + 0.45 * max(-self._max_speed, min(self._max_speed, raw_vx))
                new_tracks.append([tr[0], t, mx_f, my_f, vx])
            else:
                new_tracks.append([t, t, mx_f, my_f, 0.0])
        self._tracks = new_tracks

    def velocity_near(self, mx: float, my: float, now: float) -> float:
        t = float(now)
        best_d = self._max_match
        best_vx = 0.0
        for tr in self._tracks:
            if (t - tr[1]) > self._ttl:
                continue
            d = abs(float(mx) - tr[2]) + 0.5 * abs(float(my) - tr[3])
            if d <= best_d:
                best_d = d
                if (tr[1] - tr[0]) >= self._min_age and abs(tr[4]) <= self._max_speed:
                    best_vx = float(tr[4])
        return best_vx


def evaluate_chase_step(
    *,
    dx: float,
    mob_vx: float,
    attack_reach_px: float,
    incoming_wait_s: float = 0.9,
    min_incoming_speed: float = 20.0,
    predict_s: float = 0.35,
    max_predict_px: float = 55.0,
    near_gap_px: float = 0.0,
) -> ChaseStepDecision:
    """C-448：判断是原地等迎面来怪走进攻击盒，还是按速度外推落点追击。"""
    dx_f = float(dx)
    vx_f = float(mob_vx)
    reach = max(30.0, float(attack_reach_px))
    gap = abs(dx_f) - reach

    # 1. 迎面来怪判定：怪正朝角色走来且预计 incoming_wait_s 内自然入盒 → 原地等，不迎面撞脸
    if gap > 0.0 and (dx_f * vx_f) < 0.0 and abs(vx_f) >= float(min_incoming_speed):
        eta = gap / abs(vx_f)
        if eta <= float(incoming_wait_s):
            return ChaseStepDecision("wait", 0.0, vx_f, f"incoming_wait({eta:.2f}s)")

    # 2. 速度外推追击：外逃怪适当提前量，限制在 ±max_predict_px
    pred_shift = max(-float(max_predict_px), min(float(max_predict_px), vx_f * float(predict_s)))
    pred_dx = dx_f + pred_shift
    # 若存在近端盲区且怪已经贴太近，留出最小安全距离
    ng = max(0.0, float(near_gap_px or 0.0))
    if ng > 0.0 and abs(pred_dx) < ng:
        sign = 1.0 if pred_dx >= 0.0 else -1.0
        return ChaseStepDecision("chase", -sign * (ng - abs(pred_dx) + 15.0), vx_f, "near_gap_backoff")
    return ChaseStepDecision("chase", pred_dx, vx_f, "chase_pred")


@dataclass(frozen=True)
class TeleportTiming:
    """C-449：单次瞬移的同/反向提前量与落地延续按住时长。"""
    lead_s: float
    hold_after_s: float
    is_reverse: bool


class TeleportGuard:
    """C-449：非阻塞瞬移护盾（同/反向提前量、连续吞键退避、反方向卡键自愈）。"""

    def __init__(
        self,
        *,
        miss_backoff_streak: int = 2,
        min_backoff_sec: float = 1.5,
        phantom_reverse_px: float = 15.0,
        rng: Optional[random.Random] = None,
    ) -> None:
        self._backoff_streak = max(1, int(miss_backoff_streak))
        self._min_backoff = max(0.5, float(min_backoff_sec))
        self._phantom_px = max(5.0, float(phantom_reverse_px))
        self._rng = rng or random.Random()
        self.miss_streak: int = 0
        self.total_misses: int = 0
        self.phantom_resyncs: int = 0

    def sample_timing(self, *, direction: str, cur_facing: str, already_held: bool) -> TeleportTiming:
        """采样方向键提前量与瞬移后延续按住时长：反向瞬移更长以覆盖转身与落地。"""
        is_rev = (not already_held) and (str(cur_facing) != str(direction))
        if already_held:
            lead = 0.0
            hold_after = bounded_offset(0.072, 0.012, 0.050, 0.100, rng=self._rng)
        elif is_rev:
            lead = bounded_offset(0.062, 0.012, 0.042, 0.090, rng=self._rng)
            hold_after = bounded_offset(0.120, 0.018, 0.090, 0.165, rng=self._rng)
        else:
            lead = bounded_offset(0.020, 0.006, 0.010, 0.035, rng=self._rng)
            hold_after = bounded_offset(0.075, 0.012, 0.055, 0.105, rng=self._rng)
        return TeleportTiming(lead_s=lead, hold_after_s=hold_after, is_reverse=is_rev)

    def note_hit(self) -> None:
        """确认瞬移成功跳变，清零连续未跳变计数。"""
        self.miss_streak = 0

    def note_miss(
        self,
        *,
        base_cd: float,
        exp_dir: str,
        signed_dx: Optional[float] = None,
    ) -> Tuple[float, Optional[str]]:
        """记录一次瞬移未跳变（吞键/卡墙），返回 `(额外退避秒数, 疑似卡住的反方向键或None)`。"""
        self.miss_streak += 1
        self.total_misses += 1
        backoff = 0.0
        if self.miss_streak >= self._backoff_streak:
            backoff = max(float(base_cd) * 1.5, self._min_backoff)
        phantom_key = None
        if signed_dx is not None and float(signed_dx) <= -self._phantom_px:
            phantom_key = "left" if str(exp_dir) == "right" else "right"
            self.phantom_resyncs += 1
        return backoff, phantom_key
