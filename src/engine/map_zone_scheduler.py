"""全图寻怪模式（map）空间分区、疲劳惩罚、超龄饥饿与 UCB1 探索调度器（C-390）。

设计目标（针对 2026-12-21 `211030000` 43 分钟实机日志暴露的局部粘滞问题）：
1. 空间大区（Macro-Zone）+ 超长平台子区（Sub-Zone）：
   - 按全图候选平台的 X 轴跨度自动划分为 2~5 个空间大区（小图 <=1200px 自动退化为 1 区）。
   - 超长平台（如 2869px 主台）沿 X 轴拆分为 2~3 个逻辑子区，支持同台跨区转移。
2. 空间大区指数衰减疲劳惩罚（Zone Fatigue / Anti-Camping）：
   - 停留在同一空间大区时持续累加疲劳度，离开后按半衰期衰减。
   - 即使在右区的 `#1-右 ↔ #3` 之间来回切台，因同属右大区，疲劳度不会清零，强迫跳出局部乒乓。
3. 非线性超龄饥饿（HCR / Idleness）+ 衰减 UCB1 探索：
   - 取消 30s 硬封顶，30s 后继续累加超龄饥饿分，防止边缘平台（如 `#2/#4/#0`）长期饿死。
   - 结合访问次数与出怪率 EMA 给出 UCB1 探索奖励：久未抽检的视野盲区定期巡检，
     真无怪的空角会自动降频而非永久死磕。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple


@dataclass(frozen=True)
class ZoneUnit:
    key: str
    pid: int
    seg_idx: int
    seg_count: int
    x_lo: float
    x_hi: float
    center_x: float
    macro_zone: int


class MapZoneScheduler:
    """轻量级纯内存空间分区与探索调度器（零 IO，单次调用 <0.05ms）。"""

    def __init__(
        self,
        *,
        zone_width_px: float = 950.0,
        long_platform_split_px: float = 1500.0,
        fatigue_half_life_sec: float = 90.0,
        fatigue_ref_sec: float = 45.0,
        fatigue_cap_sec: float = 135.0,
        w_fatigue: float = 3.5,
        w_overdue_starve: float = 1.2,
        overdue_cap_ratio: float = 6.0,
        w_ucb: float = 1.6,
        ucb_cap: float = 4.0,
    ) -> None:
        self.zone_width_px = max(300.0, float(zone_width_px))
        self.long_platform_split_px = max(600.0, float(long_platform_split_px))
        self.fatigue_half_life_sec = max(10.0, float(fatigue_half_life_sec))
        self.fatigue_ref_sec = max(10.0, float(fatigue_ref_sec))
        self.fatigue_cap_sec = max(self.fatigue_ref_sec, float(fatigue_cap_sec))
        self.w_fatigue = max(0.0, float(w_fatigue))
        self.w_overdue_starve = max(0.0, float(w_overdue_starve))
        self.overdue_cap_ratio = max(0.0, float(overdue_cap_ratio))
        self.w_ucb = max(0.0, float(w_ucb))
        self.ucb_cap = max(0.0, float(ucb_cap))

        self._cache_sig: Optional[Tuple[int, Tuple[int, ...]]] = None
        self.zones: Dict[str, ZoneUnit] = {}
        self.pid_zones: Dict[int, List[ZoneUnit]] = {}
        self.macro_x_min: float = 0.0
        self.macro_x_max: float = 0.0
        self.num_macro_zones: int = 1

        self.macro_fatigue: Dict[int, float] = {}
        self.last_visited_ts: Dict[str, float] = {}
        self.visit_count: Dict[str, int] = {}
        self.yield_ema: Dict[str, float] = {}
        self.total_visits: int = 0
        self._active_zone_key: Optional[str] = None
        self._last_observe_ts: Optional[float] = None
        # C-391：实测跨台耗时 EMA（修正爬绳低估成本）与连续空台计数（压制 #4 等真无怪台反复白爬）
        self.travel_sec_ema: Dict[int, float] = {}
        self.empty_visit_streak: Dict[int, int] = {}

    def sync_graph(self, graph, pool_pids: Iterable[int]) -> None:
        """根据平台图与候选平台池自动构建空间大区与超长平台子区。"""
        pids = tuple(sorted(set(int(p) for p in pool_pids)))
        nodes = getattr(graph, "nodes", None) or {}
        sig = (id(graph), pids)
        if sig == self._cache_sig and self.zones:
            return
        self._cache_sig = sig
        self.zones = {}
        self.pid_zones = {}

        valid_nodes: List[Tuple[int, float, float]] = []
        for pid in pids:
            nd = nodes.get(pid)
            if nd is None:
                continue
            try:
                x_min = float(nd.x_min)
                x_max = float(nd.x_max)
            except Exception:
                continue
            if x_max < x_min:
                x_min, x_max = x_max, x_min
            valid_nodes.append((pid, x_min, x_max))

        if not valid_nodes:
            self.macro_x_min = 0.0
            self.macro_x_max = 0.0
            self.num_macro_zones = 1
            return

        g_min = min(v[1] for v in valid_nodes)
        g_max = max(v[2] for v in valid_nodes)
        g_span = max(1.0, g_max - g_min)
        self.macro_x_min = g_min
        self.macro_x_max = g_max
        if g_span <= 1200.0:
            self.num_macro_zones = 1
        else:
            self.num_macro_zones = max(2, min(5, int(round(g_span / self.zone_width_px))))

        for pid, x_min, x_max in valid_nodes:
            span = max(1.0, x_max - x_min)
            if span >= self.long_platform_split_px:
                seg_cnt = max(2, min(4, int(round(span / self.zone_width_px))))
            else:
                seg_cnt = 1
            seg_w = span / float(seg_cnt)
            plist: List[ZoneUnit] = []
            for idx in range(seg_cnt):
                lo = x_min + idx * seg_w
                hi = x_max if idx == seg_cnt - 1 else (lo + seg_w)
                cx = 0.5 * (lo + hi)
                mz = self.macro_zone_for_x(cx)
                key = f"{pid}:{idx}"
                zu = ZoneUnit(
                    key=key,
                    pid=pid,
                    seg_idx=idx,
                    seg_count=seg_cnt,
                    x_lo=lo,
                    x_hi=hi,
                    center_x=cx,
                    macro_zone=mz,
                )
                self.zones[key] = zu
                plist.append(zu)
            self.pid_zones[pid] = plist

    def macro_zone_for_x(self, world_x: float) -> int:
        if self.num_macro_zones <= 1:
            return 0
        span = max(1.0, self.macro_x_max - self.macro_x_min)
        rel = (float(world_x) - self.macro_x_min) / span
        idx = int(rel * self.num_macro_zones)
        return max(0, min(self.num_macro_zones - 1, idx))

    def zone_for_pos(self, pid: Optional[int], world_x: Optional[float]) -> Optional[ZoneUnit]:
        if pid is None:
            return None
        plist = self.pid_zones.get(int(pid))
        if not plist:
            return None
        if len(plist) == 1 or world_x is None:
            return plist[0]
        wx = float(world_x)
        for zu in plist:
            if zu.x_lo - 1e-6 <= wx <= zu.x_hi + 1e-6:
                return zu
        return min(plist, key=lambda zu: abs(zu.center_x - wx))

    def observe(
        self,
        pid: Optional[int],
        world_x: Optional[float],
        now: float,
        *,
        has_mobs: Optional[bool] = None,
    ) -> Optional[ZoneUnit]:
        """每个控制 tick 增量更新当前空间大区疲劳度、访问次数与出怪率 EMA。"""
        now_f = float(now)
        last_ts = self._last_observe_ts
        dt = 0.0 if last_ts is None else min(1.0, max(0.0, now_f - last_ts))
        self._last_observe_ts = now_f

        zu = self.zone_for_pos(pid, world_x)
        cur_mz: Optional[int] = None
        if zu is not None:
            cur_mz = zu.macro_zone
        elif world_x is not None and self.num_macro_zones > 1:
            cur_mz = self.macro_zone_for_x(float(world_x))

        if dt > 0.0 and self.num_macro_zones > 1:
            decay = 0.5 ** (dt / self.fatigue_half_life_sec)
            for mz in range(self.num_macro_zones):
                prev = float(self.macro_fatigue.get(mz, 0.0))
                if cur_mz is not None and mz == cur_mz:
                    self.macro_fatigue[mz] = min(self.fatigue_cap_sec, prev + dt)
                else:
                    self.macro_fatigue[mz] = prev * decay

        if zu is not None:
            if zu.key != self._active_zone_key:
                self._active_zone_key = zu.key
                self.visit_count[zu.key] = int(self.visit_count.get(zu.key, 0)) + 1
                self.total_visits += 1
            self.last_visited_ts[zu.key] = now_f
            if has_mobs is not None and dt > 0.0:
                prev_y = float(self.yield_ema.get(zu.key, 0.5))
                alpha = min(0.25, dt * 0.15)
                obs = 1.0 if bool(has_mobs) else 0.0
                self.yield_ema[zu.key] = (1.0 - alpha) * prev_y + alpha * obs
        return zu

    def mark_left(self, pid: Optional[int], world_x: Optional[float], now: float) -> None:
        zu = self.zone_for_pos(pid, world_x)
        if zu is not None:
            self.last_visited_ts[zu.key] = float(now)

    def record_travel_result(self, pid: Optional[int], elapsed_sec: float, ok: bool = True) -> None:
        """C-391：记录前往某平台的实机耗时 EMA，动态修正爬绳低估成本。"""
        if pid is None:
            return
        p = int(pid)
        sample = max(1.0, min(60.0, float(elapsed_sec))) if ok else max(30.0, min(60.0, float(elapsed_sec)))
        prev = self.travel_sec_ema.get(p)
        self.travel_sec_ema[p] = sample if prev is None else (0.55 * prev + 0.45 * sample)

    def effective_cost(self, pid: int, base_cost: float) -> float:
        """C-391：将实测爬绳耗时 EMA（按 4s≈1 cost）融合进理论 A* 代价，防止高耗时绳梯被低估。"""
        ema_sec = self.travel_sec_ema.get(int(pid))
        if ema_sec is None:
            return float(base_cost)
        measured_cost = float(ema_sec) / 4.0
        return max(float(base_cost), 0.5 * float(base_cost) + 0.5 * measured_cost)

    def record_visit_outcome(self, pid: Optional[int], stay_sec: float, was_empty_leave: bool) -> None:
        """C-391：记录某平台本轮访问是否空场秒退（如 #4 0~1s 空场跳下），压制空台反复白爬。"""
        if pid is None:
            return
        p = int(pid)
        if bool(was_empty_leave) and float(stay_sec) < 3.5:
            self.empty_visit_streak[p] = int(self.empty_visit_streak.get(p, 0)) + 1
        elif float(stay_sec) >= 5.0 or not bool(was_empty_leave):
            self.empty_visit_streak[p] = 0

    def score_zone_terms(
        self,
        zone: ZoneUnit,
        now: float,
        *,
        starve_cap: float,
        w_starve: float,
        fallback_last_ts: float,
    ) -> Dict[str, float]:
        """计算单个逻辑子区的非线性饥饿分、UCB1 探索分与空间大区疲劳惩罚。"""
        now_f = float(now)
        last_ts = float(self.last_visited_ts.get(zone.key, fallback_last_ts))
        starve_raw = max(0.0, now_f - last_ts)
        cap = max(1e-6, float(starve_cap or 30.0))
        starve_n = min(1.0, starve_raw / cap)

        # 1) 基础饥饿分（0~cap 线性）+ 超龄加速饥饿分（>cap 继续累加，防边缘区饿死）
        base_starve = float(w_starve) * starve_n * 10.0
        overdue_ratio = max(0.0, (starve_raw - cap) / cap)
        overdue_bonus = self.w_overdue_starve * min(self.overdue_cap_ratio, overdue_ratio)

        # 2) UCB1 探索奖励（平衡热力图“利用”与盲区“探索”）
        n_z = int(self.visit_count.get(zone.key, 0))
        n_tot = max(1, int(self.total_visits))
        ucb_raw = self.w_ucb * math.sqrt(math.log(float(n_tot) + 1.0) / float(n_z + 1))
        ucb_bonus = min(self.ucb_cap, ucb_raw)

        # C-391：连续空台秒退（如 #4 0~1s 无怪跳下）强降频，不再每 3 分钟白爬；真刷出怪时仍可凭 mobs 召回
        streak = int(self.empty_visit_streak.get(int(zone.pid), 0))
        y_ema = float(self.yield_ema.get(zone.key, 0.5))
        if streak >= 2:
            overdue_bonus *= 0.15
            ucb_bonus *= 0.15
        elif streak == 1:
            overdue_bonus *= 0.50
            ucb_bonus *= 0.50
        elif n_z >= 2 and y_ema < 0.15:
            scale = 0.4 + 3.0 * max(0.0, y_ema)
            overdue_bonus *= scale
            ucb_bonus *= scale

        # 3) 空间大区疲劳惩罚（打破同区短平台乒乓，如 #1-右 ↔ #3）
        fat_sec = float(self.macro_fatigue.get(zone.macro_zone, 0.0))
        if self.num_macro_zones <= 1:
            pen_fatigue = 0.0
        else:
            pen_fatigue = self.w_fatigue * (fat_sec / self.fatigue_ref_sec)

        return {
            "starve_raw": starve_raw,
            "starve_n": starve_n,
            "bonus_starve": base_starve + overdue_bonus,
            "bonus_overdue": overdue_bonus,
            "bonus_ucb": ucb_bonus,
            "pen_fatigue": pen_fatigue,
            "fatigue_sec": fat_sec,
            "macro_zone": float(zone.macro_zone),
            "target_x": float(zone.center_x),
            "yield_ema": y_ema,
        }
