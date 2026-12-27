"""轻量级镜头世界坐标先验与背景光流兜底（借鉴开源 CV 人物定位演示源码）。

职责：
  1. 正常小地图定位（locate_ok=True）且主视口人物脚底锚点可用时，平滑锚定镜头左上角
     的世界坐标 `camera_world = world - player_anchor`；
  2. 当小地图黄点瞬丢（队友/NPC/传送门/升级动画遮挡，持续 0.3~2.5s）时，利用 256px
     降采样稀疏背景光流（Shield UI 与人物框）估算帧间镜头位移 `dcam`，结合当前主视口
     人物锚点输出兜底世界坐标 `world = camera_world + player_anchor`，避免控制循环停摆；
  3. 即使主视口人物锚点偶发瞬丢，只要镜头先验新鲜，仍可将主视口怪物屏幕坐标直接换算
     为精确世界坐标 `screen_to_world(sx, sy)`，服务全图寻怪的平台归属统计。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Tuple

import cv2
import numpy as np


@dataclass(frozen=True)
class CameraPriorResult:
    camera_world: Optional[Tuple[float, float]] = None
    fallback_world: Optional[Tuple[float, float]] = None
    source: str = "none"          # "anchored" | "flow_fallback" | "coast_camera" | "expired" | "none"
    coast_age: float = 0.0
    flow_valid: bool = False
    flow_dx: float = 0.0
    flow_dy: float = 0.0


class BackgroundCameraFlow:
    """256px 两级降采样稀疏背景光流（屏蔽顶部/底部 HUD 与人物区域）。"""

    def __init__(self, target_width: float = 256.0, max_step_px: float = 80.0):
        self.target_width = max(64.0, float(target_width))
        self.max_step_px = max(10.0, float(max_step_px))
        self.reset()

    def reset(self) -> None:
        self._prev_gray: Optional[np.ndarray] = None
        self._prev_mask: Optional[np.ndarray] = None
        self._key: Optional[Tuple[int, int, int]] = None
        self._at: float = 0.0

    @staticmethod
    def _resize_gray(frame: np.ndarray, size: Tuple[int, int]) -> np.ndarray:
        fh, fw = frame.shape[:2]
        if fw >= size[0] * 3 and fh >= size[1] * 3:
            frame = cv2.resize(frame, (fw // 2, fh // 2), interpolation=cv2.INTER_AREA)
        small = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
        if small.ndim == 3:
            return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        return small

    def observe(
        self,
        frame: Optional[np.ndarray],
        now: float,
        *,
        map_id: int = 0,
        exclude_regions: Iterable[Tuple[float, float, float, float]] = (),
    ) -> Tuple[float, float, bool]:
        """返回 `(dcam_x, dcam_y, valid)`，单位为原图屏幕像素（镜头右移为正）。"""
        if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
            return 0.0, 0.0, False
        fh, fw = frame.shape[:2]
        if fh < 16 or fw < 16:
            return 0.0, 0.0, False
        scale = min(1.0, self.target_width / float(fw))
        sw = max(1, int(round(fw * scale)))
        sh = max(1, int(round(fh * scale)))
        gray = self._resize_gray(frame, (sw, sh))

        mask = np.full((sh, sw), 255, dtype=np.uint8)
        # 屏蔽顶部小地图/公告条与底部血蓝技能栏
        mask[: int(round(sh * 0.23)), :] = 0
        mask[int(round(sh * 0.83)) :, :] = 0
        for rx, ry, rw, rh in exclude_regions or ():
            x0 = max(0, int(round(rx * scale)))
            y0 = max(0, int(round(ry * scale)))
            x1 = min(sw, int(round((rx + rw) * scale)))
            y1 = min(sh, int(round((ry + rh) * scale)))
            if x1 > x0 and y1 > y0:
                mask[y0:y1, x0:x1] = 0

        key = (int(map_id), fh, fw)
        dcam_x, dcam_y, valid = 0.0, 0.0, False
        if (
            self._prev_gray is not None
            and self._key == key
            and 0.0 < (float(now) - self._at) <= 0.45
        ):
            pts = cv2.goodFeaturesToTrack(
                self._prev_gray, maxCorners=48, qualityLevel=0.04, minDistance=8, mask=self._prev_mask
            )
            if pts is not None and len(pts) >= 8:
                moved, status, err = cv2.calcOpticalFlowPyrLK(
                    self._prev_gray, gray, pts, None, winSize=(11, 11), maxLevel=2
                )
                if moved is not None and status is not None:
                    old = pts.reshape(-1, 2)
                    new = moved.reshape(-1, 2)
                    good = status.ravel().astype(bool) & np.isfinite(new).all(axis=1)
                    if err is not None:
                        good &= err.ravel() < 25.0
                    if int(np.count_nonzero(good)) >= 6:
                        # 仅保留落在新帧有效背景掩码内的点
                        ni = np.rint(new[good]).astype(int)
                        in_b = (
                            (ni[:, 0] >= 0) & (ni[:, 0] < sw) & (ni[:, 1] >= 0) & (ni[:, 1] < sh)
                        )
                        if int(np.count_nonzero(in_b)) >= 6:
                            ok_idx = np.flatnonzero(good)[in_b]
                            ni_ok = ni[in_b]
                            bg_ok = mask[ni_ok[:, 1], ni_ok[:, 0]] > 0
                            if int(np.count_nonzero(bg_ok)) >= 6:
                                sel = ok_idx[bg_ok]
                                delta_bg = new[sel] - old[sel]
                                # 镜头向右移动 +dx 时，静止背景像素向左移动 -dx
                                med = np.median(delta_bg, axis=0)
                                cand_x = float(-med[0] / scale)
                                cand_y = float(-med[1] / scale)
                                if (
                                    abs(cand_x) <= self.max_step_px
                                    and abs(cand_y) <= self.max_step_px
                                ):
                                    dcam_x, dcam_y, valid = cand_x, cand_y, True

        self._prev_gray = gray
        self._prev_mask = mask
        self._key = key
        self._at = float(now)
        return dcam_x, dcam_y, valid


class CameraWorldPrior:
    """维护镜头世界坐标先验，并在黄点瞬丢期提供 0.3~2.5s 光流兜底定位。"""

    def __init__(
        self,
        max_coast_sec: float = 2.5,
        ema_alpha: float = 0.45,
        snap_jump_px: float = 120.0,
    ):
        self.max_coast_sec = max(0.2, float(max_coast_sec))
        self.ema_alpha = min(1.0, max(0.05, float(ema_alpha)))
        self.snap_jump_px = max(20.0, float(snap_jump_px))
        self.flow = BackgroundCameraFlow()
        self.reset()

    def reset(self) -> None:
        self.camera_world: Optional[Tuple[float, float]] = None
        self.last_anchor_ts: float = 0.0
        self.coast_started_at: Optional[float] = None
        self._map_id: int = 0
        self.flow.reset()

    def update(
        self,
        frame: Optional[np.ndarray],
        now: float,
        *,
        locate_ok: bool,
        world_xy: Optional[Tuple[float, float]] = None,
        player_anchor: Optional[Tuple[float, float]] = None,
        map_id: int = 0,
    ) -> CameraPriorResult:
        now = float(now)
        if int(map_id) != self._map_id:
            self.reset()
            self._map_id = int(map_id)

        excl = ()
        if player_anchor is not None:
            ax, ay = float(player_anchor[0]), float(player_anchor[1])
            excl = ((ax - 60.0, ay - 110.0, 120.0, 130.0),)

        dcam_x, dcam_y, flow_ok = self.flow.observe(
            frame, now, map_id=self._map_id, exclude_regions=excl
        )

        # 1) 正常有黄点且有人物脚底锚点 → 锚定/平滑更新镜头世界坐标
        if locate_ok and world_xy is not None and player_anchor is not None:
            raw_cx = float(world_xy[0]) - float(player_anchor[0])
            raw_cy = float(world_xy[1]) - float(player_anchor[1])
            if self.camera_world is None:
                self.camera_world = (raw_cx, raw_cy)
            else:
                pred_cx = self.camera_world[0] + (dcam_x if flow_ok else 0.0)
                pred_cy = self.camera_world[1] + (dcam_y if flow_ok else 0.0)
                if (
                    abs(raw_cx - pred_cx) > self.snap_jump_px
                    or abs(raw_cy - pred_cy) > self.snap_jump_px
                ):
                    self.camera_world = (raw_cx, raw_cy)
                else:
                    a = self.ema_alpha
                    self.camera_world = (
                        a * raw_cx + (1.0 - a) * pred_cx,
                        a * raw_cy + (1.0 - a) * pred_cy,
                    )
            self.last_anchor_ts = now
            self.coast_started_at = None
            return CameraPriorResult(
                camera_world=self.camera_world,
                fallback_world=None,
                source="anchored",
                coast_age=0.0,
                flow_valid=flow_ok,
                flow_dx=dcam_x,
                flow_dy=dcam_y,
            )

        # 2) 黄点丢失（或人物锚点瞬丢）：若有近期有效镜头先验，用光流顺推镜头坐标
        if self.camera_world is not None:
            if self.coast_started_at is None:
                self.coast_started_at = now
            coast_age = max(0.0, now - self.coast_started_at)
            if coast_age <= self.max_coast_sec:
                if flow_ok:
                    self.camera_world = (
                        self.camera_world[0] + dcam_x,
                        self.camera_world[1] + dcam_y,
                    )
                if not locate_ok and player_anchor is not None:
                    fb_x = self.camera_world[0] + float(player_anchor[0])
                    fb_y = self.camera_world[1] + float(player_anchor[1])
                    return CameraPriorResult(
                        camera_world=self.camera_world,
                        fallback_world=(fb_x, fb_y),
                        source="flow_fallback",
                        coast_age=coast_age,
                        flow_valid=flow_ok,
                        flow_dx=dcam_x,
                        flow_dy=dcam_y,
                    )
                return CameraPriorResult(
                    camera_world=self.camera_world,
                    fallback_world=None,
                    source="coast_camera",
                    coast_age=coast_age,
                    flow_valid=flow_ok,
                    flow_dx=dcam_x,
                    flow_dy=dcam_y,
                )
            return CameraPriorResult(
                camera_world=None,
                fallback_world=None,
                source="expired",
                coast_age=coast_age,
                flow_valid=flow_ok,
                flow_dx=dcam_x,
                flow_dy=dcam_y,
            )

        return CameraPriorResult(
            camera_world=None,
            fallback_world=None,
            source="none",
            coast_age=0.0,
            flow_valid=flow_ok,
            flow_dx=dcam_x,
            flow_dy=dcam_y,
        )

    def screen_to_world(self, sx: float, sy: float, now: Optional[float] = None) -> Optional[Tuple[float, float]]:
        if self.camera_world is None:
            return None
        if now is not None and self.last_anchor_ts > 0.0:
            if (float(now) - self.last_anchor_ts) > self.max_coast_sec:
                return None
        return (self.camera_world[0] + float(sx), self.camera_world[1] + float(sy))
