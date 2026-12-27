"""C-458 离线单测：静态 UI 误锁看门狗（AnchorFreezeWatchdog）与临时坐标拉黑（ban_point）。"""
from __future__ import annotations

import os
import sys
import time
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.vision.player_locator import AnchorFreezeWatchdog, PlayerLocator


def _make_locator_with_tpl() -> tuple[PlayerLocator, np.ndarray]:
    rng = np.random.default_rng(42)
    tpl = rng.integers(30, 230, size=(16, 68), dtype=np.uint8)
    # 构造带清晰高对比笔画的假铭牌模板
    tpl[4:12, 8:60:4] = 245
    tpl[4:12, 10:60:4] = 20

    loc = PlayerLocator.__new__(PlayerLocator)
    loc.min_score = 0.55
    loc.prev_radius = 150
    loc.min_votes = 2
    loc.hat_to_feet = 62.0
    loc.coarse_scale = 0.5
    loc.parts = [("full", tpl, 0.0, 0.0)]
    loc.nametag_size = (tpl.shape[1], tpl.shape[0])
    loc.feet_offset_y = 0
    loc.hat = None
    loc.hats = []
    loc._raw_regions = ()
    loc.exclusion_regions = ()
    loc._regions_key = None
    loc.regions_base_size = None
    loc.nametag_masked = True
    loc.nametag_masked_thr = 0.60
    loc._nt = None
    loc._nt_low_streak = 0
    loc.nt_disabled_reason = ""
    loc._temp_bans = []
    loc._build_nametag_mask()
    return loc, tpl


def test_ban_point_rejects_and_expires():
    loc, tpl = _make_locator_with_tpl()
    frame = np.full((768, 1366), 80, dtype=np.uint8)
    th, tw = tpl.shape
    # 贴在 (1041 - tw/2, 144) 附近，模拟右上角静态假峰
    x0, y0 = 1041 - tw // 2, 144
    frame[y0:y0 + th, x0:x0 + tw] = tpl

    ar1 = loc.find(frame, prev=(1041, 144), allow_global=False, fast_only=True)
    assert ar1.matched and ar1.source == "nametag_fast", f"期望先命中: {ar1}"

    # 拉黑该点后，fast_only 与全局搜索都必须拒绝它
    now = time.perf_counter()
    loc.ban_point(1041, 144, radius=28.0, ttl_sec=5.0, now=now)
    ar2 = loc.find(frame, prev=(1041, 144), allow_global=False, fast_only=True)
    assert not ar2.matched, f"拉黑后 fast_only 应拒绝: {ar2}"

    ar3 = loc.find(frame, prev=None, allow_global=True, fast_only=False)
    assert not ar3.matched, f"拉黑后全局搜索也应拒绝: {ar3}"

    # 过期后恢复正常匹配
    loc._temp_bans = [(1041.0, 144.0, 28.0, now - 1.0)]
    ar4 = loc.find(frame, prev=(1041, 144), allow_global=False, fast_only=True)
    assert ar4.matched, f"TTL 过期后应恢复匹配: {ar4}"


def test_watchdog_trips_on_offcenter_static_anchor():
    wd = AnchorFreezeWatchdog(hold_sec=1.2, still_px=3.0, offcenter_world_px=60.0)
    t = 100.0
    # 模拟 170325.log：锚点钉死在 (1041, 144)，world_x 从 731 走到 810
    assert not wd.update(t, (1041, 144), (731, 400), "nametag_fast", (768, 1366))
    assert not wd.update(t + 0.6, (1041, 144), (775, 400), "nametag_fast", (768, 1366))
    tripped = wd.update(t + 1.3, (1041, 144), (810, 400), "nametag_fast", (768, 1366))
    assert tripped, "右上角静态锚点在 world 移动 79px / 1.3s 后应触发看门狗"
    assert wd.triggers == 1


def test_watchdog_ignores_camera_centered_straight_walk_and_anchor_motion():
    wd = AnchorFreezeWatchdog(hold_sec=1.2, still_px=3.0, offcenter_world_px=60.0)
    t = 200.0
    # 画面中心 (683, 500) 单向平稳跟随 100px：不应误报
    assert not wd.update(t, (683, 500), (500, 400), "nametag_fast", (768, 1366))
    assert not wd.update(t + 1.5, (684, 500), (600, 400), "nametag_fast", (768, 1366))

    # 只要锚点自己动了 >3px，立即重置不触发
    assert not wd.update(t + 2.0, (690, 500), (700, 400), "nametag_fast", (768, 1366))
    assert wd.triggers == 0

    # 画面中心若折返累计走 >=180px 且锚点纹丝不动 → 仍能抓出中心静态误锁
    t2 = 300.0
    assert not wd.update(t2, (683, 500), (500, 400), "nametag_fast", (768, 1366))
    assert not wd.update(t2 + 0.8, (683, 500), (610, 400), "nametag_fast", (768, 1366))
    assert wd.update(t2 + 1.6, (683, 500), (510, 400), "nametag_fast", (768, 1366))


def test_watchdog_ignores_non_nametag_source():
    wd = AnchorFreezeWatchdog(hold_sec=1.2)
    t = 400.0
    assert not wd.update(t, (1041, 144), (731, 400), "yolo", (768, 1366))
    assert not wd.update(t + 2.0, (1041, 144), (900, 400), "yolo", (768, 1366))
    assert wd.triggers == 0


if __name__ == "__main__":
    test_ban_point_rejects_and_expires()
    test_watchdog_trips_on_offcenter_static_anchor()
    test_watchdog_ignores_camera_centered_straight_walk_and_anchor_motion()
    test_watchdog_ignores_non_nametag_source()
    print("[PASS] C-458 全部 4 项静态锚点误锁看门狗单测通过")
