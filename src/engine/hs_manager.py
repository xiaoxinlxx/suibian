"""hs_manager.py - 可开关的吃花（HS）状态机（C-460）

核心 4 状态：
  - GOTO_HS          ：前往预设花位 (platform_id, world_x)
  - WAIT_HS          ：到达花位松键站稳，等待检测到连续满亮 "bright" 新花（严禁把旧残花 "dim" 当新花）
  - HS_RETRY_BACKOFF ：超时未吃到，记录冷却截止时间并退避恢复打怪
  - RESUME_PATROL    ：吃到满亮新花，清理临时状态恢复正常巡怪

纯逻辑实现（无 sleep / 无驱动硬依赖），可直接离线单测，并与 ControlWorker / Web UI 协同。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from src.vision.buff_detector import BuffDetector


HS_DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "spot": {
        "platform_id": None,
        "world_x": 0.0,
        "tolerance_x": 20.0,
    },
    "buff_roi": [],
    "buff_template_path": "assets/buffs/hs_icon.png",
    "buff_match_mode": "hybrid",
    "buff_match_threshold": 0.80,
    "buff_edge_threshold": 0.65,
    "buff_brightness_min_ratio": 0.78,
    "buff_renew_on_dim": True,
    "buff_check_interval_sec": 1.0,
    "buff_miss_confirm": 2,
    "buff_fresh_confirm": 1,
    "fallback_interval_sec": 105.0,
    "max_wait_sec": 12.0,
    "retry_cooldown_sec": 20.0,
}


def normalize_hs_mode_config(raw: Any) -> Dict[str, Any]:
    """归一化 `config.json` 里的 `hs_mode` 配置块，缺失项自动补全默认值。"""
    src = raw if isinstance(raw, dict) else {}
    raw_spot = src.get("spot") if isinstance(src.get("spot"), dict) else {}

    pid_raw = raw_spot.get("platform_id", None)
    pid: Optional[int] = None
    if pid_raw is not None and str(pid_raw).strip() != "":
        try:
            pid = int(pid_raw)
        except (TypeError, ValueError):
            pid = None

    def _f(val: Any, default: float, lo: float, hi: float) -> float:
        try:
            fv = float(val)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(fv):
            return default
        return max(lo, min(hi, fv))

    def _i(val: Any, default: int, lo: int, hi: int) -> int:
        try:
            iv = int(val)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, iv))

    roi_out = []
    raw_roi = src.get("buff_roi")
    if isinstance(raw_roi, (list, tuple)) and len(raw_roi) >= 4:
        try:
            rx, ry, rw, rh = int(raw_roi[0]), int(raw_roi[1]), int(raw_roi[2]), int(raw_roi[3])
            if rw > 0 and rh > 0:
                roi_out = [rx, ry, rw, rh]
        except (TypeError, ValueError):
            roi_out = []

    mode = str(src.get("buff_match_mode", HS_DEFAULTS["buff_match_mode"]) or "hybrid").strip().lower()
    if mode not in ("normal", "edge", "hybrid"):
        mode = "hybrid"

    return {
        "enabled": bool(src.get("enabled", False)),
        "spot": {
            "platform_id": pid,
            "world_x": round(_f(raw_spot.get("world_x", 0.0), 0.0, -50000.0, 50000.0), 1),
            "tolerance_x": round(_f(raw_spot.get("tolerance_x", 20.0), 20.0, 4.0, 200.0), 1),
        },
        "buff_roi": roi_out,
        "buff_template_path": str(src.get("buff_template_path", HS_DEFAULTS["buff_template_path"]) or "").strip(),
        "buff_match_mode": mode,
        "buff_match_threshold": round(_f(src.get("buff_match_threshold", 0.80), 0.80, 0.2, 0.99), 3),
        "buff_edge_threshold": round(_f(src.get("buff_edge_threshold", 0.65), 0.65, 0.2, 0.99), 3),
        "buff_brightness_min_ratio": round(_f(src.get("buff_brightness_min_ratio", 0.78), 0.78, 0.2, 1.2), 3),
        "buff_renew_on_dim": bool(src.get("buff_renew_on_dim", True)),
        "buff_check_interval_sec": round(_f(src.get("buff_check_interval_sec", 1.0), 1.0, 0.1, 10.0), 2),
        "buff_miss_confirm": _i(src.get("buff_miss_confirm", 2), 2, 1, 20),
        "buff_fresh_confirm": _i(src.get("buff_fresh_confirm", 1), 1, 1, 10),
        "fallback_interval_sec": round(_f(src.get("fallback_interval_sec", 105.0), 105.0, 10.0, 600.0), 1),
        "max_wait_sec": round(_f(src.get("max_wait_sec", 12.0), 12.0, 2.0, 120.0), 1),
        "retry_cooldown_sec": round(_f(src.get("retry_cooldown_sec", 20.0), 20.0, 1.0, 300.0), 1),
    }


@dataclass
class HsDecision:
    """每 tick 返回给控制层的吃花决策指令。"""
    active: bool = False          # True 时接管控制权（高于普通巡怪/打怪）
    state: str = "IDLE"           # IDLE | GOTO_HS | WAIT_HS | HS_RETRY_BACKOFF | RESUME_PATROL
    action: str = "none"          # none | navigate_platform | walk_x | stand_wait | resume
    target_pid: Optional[int] = None
    target_x: float = 0.0
    reason: str = ""


class HsManager:
    """吃花（HS）四态状态机：GOTO_HS / WAIT_HS / HS_RETRY_BACKOFF / RESUME_PATROL。"""

    def __init__(
        self,
        cfg: Optional[Dict[str, Any]] = None,
        *,
        detector: Optional[BuffDetector] = None,
        log: Optional[Callable[[str], None]] = None,
    ):
        self.log = log
        self.cfg: Dict[str, Any] = normalize_hs_mode_config(cfg)
        self.detector: BuffDetector = detector if detector is not None else self._build_detector(self.cfg)
        self.state: str = "IDLE"
        self._miss_streak: int = 0
        self._dim_streak: int = 0
        self._fresh_streak: int = 0
        self._entered_from_dim: bool = False
        self._enter_v_ratio: float = 0.0
        self._last_fresh_at: Optional[float] = None
        self._wait_started_at: float = 0.0
        self._cooldown_until: float = 0.0
        self._no_spot_warned: bool = False
        self._last_reason: str = ""
        self._last_buff: Dict[str, Any] = {
            "state": "absent",
            "present": False,
            "is_bright": False,
            "score": 0.0,
            "v_ratio": 0.0,
            "mode_used": "none",
            "ok": False,
        }
        self._stats = {"trips": 0, "success": 0, "timeouts": 0}

    def _emit_log(self, msg: str) -> None:
        if callable(self.log):
            try:
                self.log(msg)
            except Exception:
                pass

    def _build_detector(self, c: Dict[str, Any]) -> BuffDetector:
        return BuffDetector(
            roi=c.get("buff_roi"),
            template_path=c.get("buff_template_path", ""),
            match_mode=c.get("buff_match_mode", "hybrid"),
            match_threshold=c.get("buff_match_threshold", 0.80),
            edge_threshold=c.get("buff_edge_threshold", 0.65),
            brightness_min_ratio=c.get("buff_brightness_min_ratio", 0.78),
            check_interval_sec=c.get("buff_check_interval_sec", 1.0),
            log=self.log,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", False))

    @property
    def active(self) -> bool:
        return self.state in ("GOTO_HS", "WAIT_HS")

    def update_config(self, raw_cfg: Dict[str, Any], now: Optional[float] = None) -> None:
        """热更新配置（如 Web 控制台切换开关或记录新花位）。"""
        merged = dict(self.cfg)
        if isinstance(raw_cfg, dict):
            for k, v in raw_cfg.items():
                if k == "spot" and isinstance(v, dict):
                    sp = dict(merged.get("spot") or {})
                    sp.update(v)
                    merged["spot"] = sp
                else:
                    merged[k] = v
        was_enabled = self.enabled
        self.cfg = normalize_hs_mode_config(merged)
        self.detector.configure(
            roi=self.cfg.get("buff_roi"),
            template_path=self.cfg.get("buff_template_path", ""),
            match_mode=self.cfg.get("buff_match_mode", "hybrid"),
            match_threshold=self.cfg.get("buff_match_threshold", 0.80),
            edge_threshold=self.cfg.get("buff_edge_threshold", 0.65),
            brightness_min_ratio=self.cfg.get("buff_brightness_min_ratio", 0.78),
            check_interval_sec=self.cfg.get("buff_check_interval_sec", 1.0),
        )
        self._no_spot_warned = False
        if not self.enabled:
            self._reset_session()
            self.state = "IDLE"
        elif not was_enabled and now is not None:
            self._last_fresh_at = float(now)
            self._miss_streak = 0
            self._dim_streak = 0
            self.detector.invalidate_throttle()

    def _reset_session(self) -> None:
        self._miss_streak = 0
        self._dim_streak = 0
        self._fresh_streak = 0
        self._entered_from_dim = False
        self._enter_v_ratio = 0.0
        self._wait_started_at = 0.0

    def on_override_resume(self, now: Optional[float] = None) -> None:
        """人工接管或急停恢复：不延续旧的 WAIT_HS 计时，清空临时态并立刻重检 Buff。"""
        _ = now
        if self.state in ("GOTO_HS", "WAIT_HS", "RESUME_PATROL", "HS_RETRY_BACKOFF"):
            self._emit_log("[hs] 接管/急停恢复 → 重置吃花等待状态并重新检查 Buff")
        self.state = "IDLE"
        self._reset_session()
        self.detector.invalidate_throttle()

    def _enter_goto(self, now: float, reason: str, *, from_dim: bool = False, v_ratio: float = 0.0) -> HsDecision:
        spot = self.cfg["spot"]
        pid = spot.get("platform_id")
        if pid is None:
            if not self._no_spot_warned:
                self._no_spot_warned = True
                self._emit_log("[hs][warn] 尚未设置花位 (platform_id=null)，无法前往吃花")
            return HsDecision(active=False, state="IDLE", action="none", reason="no_spot")
        self.state = "GOTO_HS"
        self._entered_from_dim = bool(from_dim)
        self._enter_v_ratio = float(v_ratio) if from_dim else 0.0
        self._fresh_streak = 0
        self._wait_started_at = 0.0
        self._last_reason = reason
        self._stats["trips"] += 1
        self._emit_log(
            f"[hs] 触发 GOTO_HS（{reason}）→ 目标平台 #{pid} x={spot['world_x']:.0f}"
        )
        return HsDecision(
            active=True,
            state="GOTO_HS",
            action="navigate_platform",
            target_pid=int(pid),
            target_x=float(spot["world_x"]),
            reason=reason,
        )

    def _is_fresh_bright(self, buff: Dict[str, Any]) -> bool:
        """严格判定吃到新花：必须为 bright，绝不把旧残花 dim 误判为新花。"""
        if not buff.get("ok", False):
            return False
        if buff.get("state") != "bright":
            return False
        min_ratio = float(self.cfg["buff_brightness_min_ratio"])
        vr = float(buff.get("v_ratio", 0.0) or 0.0)
        if vr < min_ratio:
            return False
        if self._entered_from_dim and self._enter_v_ratio > 0.0:
            # 从暗态进入时要求亮度有明显回升（防止刚好卡在阈值边沿抖动）
            if vr < self._enter_v_ratio + 0.04:
                return False
        return True

    def tick(
        self,
        now: float,
        frame: Any,
        *,
        platform_id: Optional[int],
        world_x: float,
        locate_ok: bool,
    ) -> HsDecision:
        """单步评估吃花状态机；关闭时零开销立刻返回 inactive。"""
        if not self.enabled:
            if self.state != "IDLE":
                self.state = "IDLE"
                self._reset_session()
            return HsDecision(active=False, state="IDLE", action="none")

        ts = float(now)
        if self._last_fresh_at is None:
            self._last_fresh_at = ts

        buff = self.detector.check(frame, now=ts)
        self._last_buff = dict(buff)
        is_fresh_sample = bool(buff.get("fresh", False))
        det_ok = bool(buff.get("ok", False))
        b_state = str(buff.get("state", "absent"))

        # ---- 1. IDLE：监控 Buff 丢失 / 变暗 / 定时兜底 ----
        if self.state == "IDLE":
            if det_ok and is_fresh_sample:
                if b_state == "bright":
                    self._miss_streak = 0
                    self._dim_streak = 0
                    self._last_fresh_at = ts
                elif b_state == "absent":
                    self._miss_streak += 1
                    self._dim_streak = 0
                elif b_state == "dim":
                    self._dim_streak += 1
                    self._miss_streak = 0

            if ts < self._cooldown_until:
                return HsDecision(active=False, state="IDLE", action="none", reason="cooldown")

            need_miss = int(self.cfg["buff_miss_confirm"])
            if det_ok and self._miss_streak >= need_miss:
                self._miss_streak = 0
                return self._enter_goto(ts, f"Buff 连续丢失 {need_miss} 次")
            if det_ok and bool(self.cfg["buff_renew_on_dim"]) and self._dim_streak >= need_miss:
                vr = float(buff.get("v_ratio", 0.0) or 0.0)
                self._dim_streak = 0
                return self._enter_goto(
                    ts,
                    f"Buff 变暗快到期 (v_ratio={vr:.2f}) 连续 {need_miss} 次",
                    from_dim=True,
                    v_ratio=vr,
                )
            fb_sec = float(self.cfg["fallback_interval_sec"])
            if self._last_fresh_at is not None and (ts - self._last_fresh_at) >= fb_sec:
                return self._enter_goto(ts, f"定时兜底已达 {fb_sec:.0f}s")
            return HsDecision(active=False, state="IDLE", action="none")

        spot = self.cfg["spot"]
        tgt_pid = spot.get("platform_id")
        tgt_x = float(spot.get("world_x", 0.0))
        tol_x = float(spot.get("tolerance_x", 20.0))

        # ---- 2. GOTO_HS：前往目标花位 ----
        if self.state == "GOTO_HS":
            if tgt_pid is None:
                self.state = "IDLE"
                self._reset_session()
                return HsDecision(active=False, state="IDLE", action="none", reason="no_spot")

            # 路上如果就已经吃到满亮新花（比如队友恰好路过给上了），可直接回图
            if is_fresh_sample and self._is_fresh_bright(buff):
                self._fresh_streak += 1
                if self._fresh_streak >= int(self.cfg["buff_fresh_confirm"]):
                    self._last_fresh_at = ts
                    self._stats["success"] += 1
                    self._emit_log(
                        f"[hs] 前往途中已检测到满亮新花 (v_ratio={buff.get('v_ratio', 0):.2f}) → RESUME_PATROL"
                    )
                    self.state = "IDLE"
                    self._reset_session()
                    return HsDecision(active=False, state="RESUME_PATROL", action="resume", reason="fresh_enroute")
            elif is_fresh_sample:
                self._fresh_streak = 0

            if locate_ok and platform_id is not None and int(platform_id) == int(tgt_pid):
                if abs(float(world_x) - tgt_x) <= tol_x:
                    self.state = "WAIT_HS"
                    self._wait_started_at = ts
                    self._fresh_streak = 0
                    self._emit_log(
                        f"[hs] 已到达花位 #{tgt_pid} x={world_x:.0f}（目标 {tgt_x:.0f}±{tol_x:.0f}）→ WAIT_HS"
                    )
                    return HsDecision(
                        active=True,
                        state="WAIT_HS",
                        action="stand_wait",
                        target_pid=int(tgt_pid),
                        target_x=tgt_x,
                        reason="arrived",
                    )
                return HsDecision(
                    active=True,
                    state="GOTO_HS",
                    action="walk_x",
                    target_pid=int(tgt_pid),
                    target_x=tgt_x,
                    reason="walk_to_spot",
                )
            return HsDecision(
                active=True,
                state="GOTO_HS",
                action="navigate_platform",
                target_pid=int(tgt_pid),
                target_x=tgt_x,
                reason="path_to_platform",
            )

        # ---- 3. WAIT_HS：站稳等花 ----
        if self.state == "WAIT_HS":
            if tgt_pid is None:
                self.state = "IDLE"
                self._reset_session()
                return HsDecision(active=False, state="IDLE", action="none")

            # 被怪撞偏或掉层 → 自动切回 GOTO_HS 重新走位
            drift_tol = max(tol_x * 1.5, tol_x + 15.0)
            if locate_ok and (
                platform_id is None
                or int(platform_id) != int(tgt_pid)
                or abs(float(world_x) - tgt_x) > drift_tol
            ):
                self.state = "GOTO_HS"
                self._fresh_streak = 0
                self._emit_log(
                    f"[hs] 等花期间偏离/掉层（pid={platform_id} x={world_x:.0f}）→ 切回 GOTO_HS"
                )
                act = "walk_x" if (platform_id is not None and int(platform_id) == int(tgt_pid)) else "navigate_platform"
                return HsDecision(
                    active=True,
                    state="GOTO_HS",
                    action=act,
                    target_pid=int(tgt_pid),
                    target_x=tgt_x,
                    reason="drift_reposition",
                )

            # 仅连续检测到 bright 满亮才判定吃到新花（dim 严禁通过）
            if is_fresh_sample:
                if self._is_fresh_bright(buff):
                    self._fresh_streak += 1
                    if self._fresh_streak >= int(self.cfg["buff_fresh_confirm"]):
                        self._last_fresh_at = ts
                        self._stats["success"] += 1
                        self._emit_log(
                            f"[hs] 检测到满亮新花 Buff (score={buff.get('score', 0):.2f}, "
                            f"v_ratio={buff.get('v_ratio', 0):.2f}) → RESUME_PATROL"
                        )
                        self.state = "IDLE"
                        self._reset_session()
                        return HsDecision(
                            active=False,
                            state="RESUME_PATROL",
                            action="resume",
                            reason="fresh_confirmed",
                        )
                else:
                    self._fresh_streak = 0

            # 超时未吃到 → HS_RETRY_BACKOFF
            max_wait = float(self.cfg["max_wait_sec"])
            if (ts - self._wait_started_at) >= max_wait:
                cd = float(self.cfg["retry_cooldown_sec"])
                self._cooldown_until = ts + cd
                self._stats["timeouts"] += 1
                self._emit_log(
                    f"[hs] 未检测到满亮新花 Buff（等待 {max_wait:.0f}s 超时），退避 {cd:.0f} 秒后重试"
                )
                self.state = "IDLE"
                self._reset_session()
                return HsDecision(
                    active=False,
                    state="HS_RETRY_BACKOFF",
                    action="resume",
                    reason="wait_timeout",
                )

            return HsDecision(
                active=True,
                state="WAIT_HS",
                action="stand_wait",
                target_pid=int(tgt_pid),
                target_x=tgt_x,
                reason="waiting_bright_buff",
            )

        self.state = "IDLE"
        self._reset_session()
        return HsDecision(active=False, state="IDLE", action="none")

    def status(self, now: Optional[float] = None) -> Dict[str, Any]:
        ts = time.perf_counter() if now is None else float(now)
        cd_left = max(0.0, self._cooldown_until - ts)
        wait_el = (ts - self._wait_started_at) if self.state == "WAIT_HS" and self._wait_started_at > 0 else 0.0
        return {
            "enabled": self.enabled,
            "state": self.state if self.enabled else "OFF",
            "spot": dict(self.cfg["spot"]),
            "buff": {
                "state": self._last_buff.get("state", "absent"),
                "present": bool(self._last_buff.get("present", False)),
                "is_bright": bool(self._last_buff.get("is_bright", False)),
                "score": float(self._last_buff.get("score", 0.0) or 0.0),
                "v_ratio": float(self._last_buff.get("v_ratio", 0.0) or 0.0),
                "mode_used": str(self._last_buff.get("mode_used", "none") or "none"),
                "ok": bool(self._last_buff.get("ok", False)),
            },
            "cooldown_left_sec": round(cd_left, 1),
            "wait_elapsed_sec": round(wait_el, 1),
            "stats": dict(self._stats),
        }
