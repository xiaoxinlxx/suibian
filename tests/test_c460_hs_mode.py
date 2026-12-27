"""C-460 离线单元测试：吃花（HS）模式 Buff 三态检测（抗深色遮罩）+ 四态状态机。

覆盖场景：
  1. enabled=false 时完全不触发吃花流程；
  2. 满亮图标正确识别为 "bright"；叠加半透明深色遮罩后仍能定位并识别为 "dim"
     （不误判为 "absent"，也不误认无关图标）；
  3. Buff 连续丢失或连续变暗 N 次触发 GOTO_HS，单次闪失不误触发；
  4. WAIT_HS 阶段持续看到 "dim" 暗图标时严禁误判为吃到新花提前回图；
  5. 到达花位后检测到 "bright" 满亮（含从 "dim" 恢复为 "bright"）时立即切回 RESUME_PATROL；
  6. 等花超时进入退避冷却，冷却期间不重复触发；
  7. WAIT_HS 掉层或偏离时自动切回 GOTO_HS；
  8. 模板缺失或 ROI 非法时安全降级、不抛异常；
  9. 接管恢复（on_override_resume）不延续旧 WAIT_HS 计时。
"""
from __future__ import annotations

import os
import sys
import numpy as np
import cv2

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.vision.buff_detector import BuffDetector
from src.engine.hs_manager import HsManager, normalize_hs_mode_config


def _make_hs_icon(size: int = 32) -> np.ndarray:
    """合成高辨识度的满亮花 Buff 图标（BGR，32x32）。"""
    img = np.full((size, size, 3), (40, 30, 20), dtype=np.uint8)
    cv2.rectangle(img, (1, 1), (size - 2, size - 2), (220, 210, 180), 1)
    # 中心亮金花瓣 + 十字星纹（强梯度特征 + 高 V 亮度）
    c = size // 2
    cv2.circle(img, (c, c), 9, (120, 230, 250), -1)
    cv2.circle(img, (c, c), 5, (250, 250, 255), -1)
    cv2.line(img, (c - 10, c), (c + 10, c), (60, 140, 255), 2)
    cv2.line(img, (c, c - 10), (c, c + 10), (60, 140, 255), 2)
    return img


def _make_other_icon(size: int = 32) -> np.ndarray:
    """合成无关 Buff 图标（斜三角 + 蓝底，与花图标结构完全不同）。"""
    img = np.full((size, size, 3), (180, 70, 30), dtype=np.uint8)
    pts = np.array([[4, size - 5], [size // 2, 4], [size - 5, size - 5]], np.int32)
    cv2.fillPoly(img, [pts], (240, 220, 90))
    return img


def _darken_overlay(icon: np.ndarray, alpha: float = 0.55) -> np.ndarray:
    """模拟游戏里 Buff 快到期时被半透明深色遮罩覆盖（整块压暗 + 上半扇形加深）。"""
    dark = np.zeros_like(icon, dtype=np.float32)
    out = icon.astype(np.float32) * (1.0 - alpha) + dark * alpha
    # 上半部分再额外加深一点，模拟扇形进度条扫过
    out[: icon.shape[0] // 2] *= 0.85
    return np.clip(out, 0, 255).astype(np.uint8)


def _make_frame_with_icon(icon: np.ndarray | None, *, x: int = 1220, y: int = 20) -> np.ndarray:
    frame = np.full((768, 1366, 3), (35, 45, 55), dtype=np.uint8)
    if icon is not None:
        h, w = icon.shape[:2]
        frame[y:y + h, x:x + w] = icon
    return frame


def _make_manager(icon: np.ndarray, **overrides) -> HsManager:
    cfg = normalize_hs_mode_config({
        "enabled": True,
        "spot": {"platform_id": 2, "world_x": 500.0, "tolerance_x": 20.0},
        "buff_roi": [1100, 0, 266, 120],
        "buff_template_path": "",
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
        **overrides,
    })
    det = BuffDetector(
        roi=cfg["buff_roi"],
        template_path="",
        match_mode=cfg["buff_match_mode"],
        match_threshold=cfg["buff_match_threshold"],
        edge_threshold=cfg["buff_edge_threshold"],
        brightness_min_ratio=cfg["buff_brightness_min_ratio"],
        check_interval_sec=cfg["buff_check_interval_sec"],
    )
    assert det.set_template_image(icon)
    return HsManager(cfg, detector=det)


def test_disabled_never_triggers():
    icon = _make_hs_icon()
    mgr = _make_manager(icon, enabled=False)
    empty = _make_frame_with_icon(None)
    for i in range(5):
        dec = mgr.tick(10.0 + i * 2.0, empty, platform_id=1, world_x=100.0, locate_ok=True)
        assert not dec.active and dec.state == "IDLE"


def test_detector_bright_dim_and_unrelated():
    icon = _make_hs_icon()
    dim_icon = _darken_overlay(icon, alpha=0.55)
    other = _make_other_icon()

    det = BuffDetector(
        roi=[1100, 0, 266, 120],
        template_path="",
        match_mode="hybrid",
        match_threshold=0.80,
        edge_threshold=0.65,
        brightness_min_ratio=0.78,
        check_interval_sec=0.5,
    )
    assert det.set_template_image(icon)

    r_bright = det.check(_make_frame_with_icon(icon), now=1.0, force=True)
    assert r_bright["ok"] and r_bright["state"] == "bright" and r_bright["is_bright"], r_bright
    assert r_bright["v_ratio"] >= 0.95, r_bright

    r_dim = det.check(_make_frame_with_icon(dim_icon), now=2.0, force=True)
    assert r_dim["ok"] and r_dim["state"] == "dim" and r_dim["present"] and not r_dim["is_bright"], r_dim
    assert 0.2 < r_dim["v_ratio"] < 0.78, r_dim

    r_other = det.check(_make_frame_with_icon(other), now=3.0, force=True)
    assert r_other["ok"] and r_other["state"] == "absent" and not r_other["present"], r_other


def test_confirm_streak_prevents_single_glitch():
    icon = _make_hs_icon()
    mgr = _make_manager(icon, buff_miss_confirm=2)
    f_bright = _make_frame_with_icon(icon)
    f_absent = _make_frame_with_icon(None)

    # 先正常满亮
    assert not mgr.tick(1.0, f_bright, platform_id=1, world_x=100.0, locate_ok=True).active
    # 单次丢失不触发
    assert not mgr.tick(2.1, f_absent, platform_id=1, world_x=100.0, locate_ok=True).active
    # 恢复满亮后 streak 清零
    assert not mgr.tick(3.2, f_bright, platform_id=1, world_x=100.0, locate_ok=True).active
    # 再次单次丢失仍不触发
    assert not mgr.tick(4.3, f_absent, platform_id=1, world_x=100.0, locate_ok=True).active
    # 连续第 2 次丢失 → 触发 GOTO_HS
    dec = mgr.tick(5.4, f_absent, platform_id=1, world_x=100.0, locate_ok=True)
    assert dec.active and dec.state == "GOTO_HS" and dec.target_pid == 2


def test_dim_triggers_renew_and_wait_hs_rejects_old_dim_until_bright():
    icon = _make_hs_icon()
    dim_icon = _darken_overlay(icon, alpha=0.55)
    f_dim = _make_frame_with_icon(dim_icon)
    f_bright = _make_frame_with_icon(icon)

    mgr = _make_manager(icon, buff_miss_confirm=2, buff_fresh_confirm=2, buff_renew_on_dim=True)
    # 连续 2 次 dim → 提前续花进入 GOTO_HS
    assert not mgr.tick(1.0, f_dim, platform_id=1, world_x=100.0, locate_ok=True).active
    d1 = mgr.tick(2.1, f_dim, platform_id=1, world_x=100.0, locate_ok=True)
    assert d1.active and d1.state == "GOTO_HS"

    # 到达目标平台 #2 且走到花位 x=505（±20 内）→ WAIT_HS
    d2 = mgr.tick(3.2, f_dim, platform_id=2, world_x=505.0, locate_ok=True)
    assert d2.active and d2.state == "WAIT_HS" and d2.action == "stand_wait"

    # WAIT_HS 期间持续看到旧残花 dim → 严禁误判为吃到新花
    for k in range(3):
        dw = mgr.tick(4.3 + k * 1.1, f_dim, platform_id=2, world_x=505.0, locate_ok=True)
        assert dw.active and dw.state == "WAIT_HS", f"不应把 dim 当新花: {dw}"

    # 队友补花后恢复为 bright（需要连续 buff_fresh_confirm=2 次确认）
    db1 = mgr.tick(8.0, f_bright, platform_id=2, world_x=505.0, locate_ok=True)
    assert db1.active and db1.state == "WAIT_HS"
    db2 = mgr.tick(9.1, f_bright, platform_id=2, world_x=505.0, locate_ok=True)
    assert not db2.active and db2.state == "RESUME_PATROL" and db2.action == "resume"
    assert mgr.state == "IDLE"


def test_wait_timeout_backoff_and_cooldown():
    icon = _make_hs_icon()
    f_absent = _make_frame_with_icon(None)
    mgr = _make_manager(icon, buff_miss_confirm=1, max_wait_sec=5.0, retry_cooldown_sec=20.0)

    d1 = mgr.tick(10.0, f_absent, platform_id=2, world_x=500.0, locate_ok=True)
    assert d1.state == "GOTO_HS"
    d2 = mgr.tick(10.2, f_absent, platform_id=2, world_x=500.0, locate_ok=True)
    assert d2.state == "WAIT_HS"

    # 超时 5s → HS_RETRY_BACKOFF
    d3 = mgr.tick(15.5, f_absent, platform_id=2, world_x=500.0, locate_ok=True)
    assert not d3.active and d3.state == "HS_RETRY_BACKOFF"

    # 冷却期内（15.5 ~ 35.5）即使继续 absent 也不重复触发
    d4 = mgr.tick(25.0, f_absent, platform_id=2, world_x=500.0, locate_ok=True)
    assert not d4.active and d4.state == "IDLE" and d4.reason == "cooldown"

    # 冷却结束后再次触发
    d5 = mgr.tick(36.0, f_absent, platform_id=2, world_x=500.0, locate_ok=True)
    assert d5.active and d5.state == "GOTO_HS"


def test_wait_hs_fall_off_platform_returns_to_goto():
    icon = _make_hs_icon()
    f_absent = _make_frame_with_icon(None)
    mgr = _make_manager(icon, buff_miss_confirm=1)

    mgr.tick(1.0, f_absent, platform_id=2, world_x=500.0, locate_ok=True)
    assert mgr.tick(1.2, f_absent, platform_id=2, world_x=500.0, locate_ok=True).state == "WAIT_HS"

    # 掉到平台 #1 → 自动切回 GOTO_HS 重新寻路
    d_fall = mgr.tick(2.0, f_absent, platform_id=1, world_x=500.0, locate_ok=True)
    assert d_fall.active and d_fall.state == "GOTO_HS" and d_fall.action == "navigate_platform"


def test_missing_template_and_invalid_roi_degrade_safely():
    warns = []
    det_missing = BuffDetector(
        roi=[1100, 0, 200, 100],
        template_path="assets/buffs/definitely_not_exists_hs.png",
        log=warns.append,
    )
    frame = _make_frame_with_icon(None)
    r1 = det_missing.check(frame, now=1.0, force=True)
    assert not r1["ok"] and r1["state"] == "absent"

    # 非法/越界 ROI 安全降级，不抛异常，且只告警一次
    icon = _make_hs_icon()
    det_oob = BuffDetector(roi=[1360, 760, 50, 50], template_path="", log=warns.append)
    det_oob.set_template_image(icon)
    r2 = det_oob.check(frame, now=2.0, force=True)
    assert not r2["ok"] and r2["state"] == "absent"

    # 降级为纯定时兜底（fallback_interval_sec=10s）
    mgr = HsManager(
        {"enabled": True, "spot": {"platform_id": 2, "world_x": 500.0}, "fallback_interval_sec": 10.0},
        detector=det_missing,
    )
    assert not mgr.tick(100.0, frame, platform_id=1, world_x=100.0, locate_ok=True).active
    d_fb = mgr.tick(111.0, frame, platform_id=1, world_x=100.0, locate_ok=True)
    assert d_fb.active and d_fb.state == "GOTO_HS"


def test_override_resume_resets_stale_wait_timer():
    icon = _make_hs_icon()
    f_absent = _make_frame_with_icon(None)
    f_bright = _make_frame_with_icon(icon)
    mgr = _make_manager(icon, buff_miss_confirm=1)

    mgr.tick(1.0, f_absent, platform_id=2, world_x=500.0, locate_ok=True)
    assert mgr.tick(1.2, f_absent, platform_id=2, world_x=500.0, locate_ok=True).state == "WAIT_HS"

    # 人工接管恢复：清空 WAIT_HS 并立刻重检 Buff
    mgr.on_override_resume(now=50.0)
    assert mgr.state == "IDLE"
    # 恢复后若 Buff 已满亮，直接保持 IDLE 不盲目继续等花
    d_after = mgr.tick(50.1, f_bright, platform_id=2, world_x=500.0, locate_ok=True)
    assert not d_after.active and d_after.state == "IDLE"


if __name__ == "__main__":
    test_disabled_never_triggers()
    test_detector_bright_dim_and_unrelated()
    test_confirm_streak_prevents_single_glitch()
    test_dim_triggers_renew_and_wait_hs_rejects_old_dim_until_bright()
    test_wait_timeout_backoff_and_cooldown()
    test_wait_hs_fall_off_platform_returns_to_goto()
    test_missing_template_and_invalid_roi_degrade_safely()
    test_override_resume_resets_stale_wait_timer()
    print("[PASS] C-460 全部 8 项吃花（HS）模式离线单测通过")
