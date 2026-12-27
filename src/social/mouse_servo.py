"""C-433: 纯相对鼠标视觉闭环伺服状态机（RelativeMouseFSM）。

设计约束：
- 仅调用 KeySink.mouse_move(dx, dy) 与 KeySink.mouse_button("left", True/False)，
  绝不使用 HID_MOUSE_ABSOLUTE 或 Win32 SendInput/SetCursorPos。
- 完全非阻塞（40Hz 主循环每 tick 推进一次，零 time.sleep）。
- 任意时刻触发低血量危机（emergency_abort=True）、超时（1.2s）或光标丢失
  （0.4s）时，立即松开鼠标键并中止，交由上层降级推送企微通知。
"""
from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple


@dataclass
class RelativeMouseConfig:
    gain: float = 0.65
    max_step_px: int = 45
    converge_radius_px: float = 8.0
    timeout_sec: float = 1.2
    cursor_lost_timeout_sec: float = 0.4
    click_hold_min_sec: float = 0.045
    click_hold_max_sec: float = 0.075
    jitter_px: int = 1
    probe_dx: int = 10
    probe_dy: int = 6


class RelativeMouseFSM:
    """40Hz 非阻塞相对鼠标闭环点击状态机。"""

    IDLE = "IDLE"
    SEEK = "SEEK"
    CLICK_DOWN = "CLICK_DOWN"
    CLICK_UP = "CLICK_UP"
    DONE = "DONE"
    ABORTED = "ABORTED"

    def __init__(
        self,
        config: Optional[RelativeMouseConfig] = None,
        rng: Optional[random.Random] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = config or RelativeMouseConfig()
        self._rng = rng or random.Random()
        self._clock = clock
        self.state: str = self.IDLE
        self.abort_reason: str = ""
        self._target: Tuple[float, float] = (0.0, 0.0)
        self._button: str = "left"
        self._started_at: float = 0.0
        self._expires_at: float = 0.0
        self._last_cursor_at: float = 0.0
        self._click_release_at: float = 0.0
        self._button_held: bool = False
        self._probed: bool = False
        self.last_move: Tuple[int, int] = (0, 0)
        self.steps: int = 0

    @property
    def active(self) -> bool:
        return self.state in (self.SEEK, self.CLICK_DOWN, self.CLICK_UP)

    def start(
        self,
        target_x: float,
        target_y: float,
        *,
        button: str = "left",
        ttl_expires_at: Optional[float] = None,
    ) -> None:
        now = self._clock()
        self._target = (float(target_x), float(target_y))
        self._button = str(button or "left")
        self._started_at = now
        self._last_cursor_at = now
        self._expires_at = (
            float(ttl_expires_at)
            if ttl_expires_at is not None
            else now + self.cfg.timeout_sec
        )
        self._click_release_at = 0.0
        self._button_held = False
        self._probed = False
        self.last_move = (0, 0)
        self.abort_reason = ""
        self.steps = 0
        self.state = self.SEEK

    def abort(self, sink: Any, reason: str) -> str:
        if self._button_held and sink is not None:
            try:
                sink.mouse_button(self._button, False)
            except Exception:
                pass
            self._button_held = False
        self.abort_reason = str(reason or "aborted")
        self.state = self.ABORTED
        return self.state

    def reset(self) -> None:
        self.state = self.IDLE
        self.abort_reason = ""
        self._button_held = False
        self.last_move = (0, 0)
        self.steps = 0

    def tick(
        self,
        sink: Any,
        cursor_pos: Optional[Tuple[float, float]],
        *,
        emergency_abort: bool = False,
    ) -> str:
        """在 40Hz 主循环中非阻塞推进一帧，返回当前状态。"""
        if not self.active:
            return self.state

        if emergency_abort:
            return self.abort(sink, "emergency_abort")

        now = self._clock()
        if now > self._expires_at:
            return self.abort(sink, "ttl_expired")
        if now - self._started_at > self.cfg.timeout_sec:
            return self.abort(sink, "timeout")

        if self.state == self.SEEK:
            if cursor_pos is None:
                if not self._probed:
                    self._probed = True
                    sink.mouse_move(self.cfg.probe_dx, self.cfg.probe_dy)
                    self.last_move = (int(self.cfg.probe_dx), int(self.cfg.probe_dy))
                    self.steps += 1
                    return self.state
                if now - self._last_cursor_at > self.cfg.cursor_lost_timeout_sec:
                    return self.abort(sink, "cursor_lost")
                return self.state

            self._last_cursor_at = now
            cx, cy = float(cursor_pos[0]), float(cursor_pos[1])
            tx, ty = self._target
            ex, ey = tx - cx, ty - cy
            dist = math.hypot(ex, ey)

            if dist <= self.cfg.converge_radius_px:
                sink.mouse_button(self._button, True)
                self._button_held = True
                self.last_move = (0, 0)
                hold = self._rng.uniform(
                    self.cfg.click_hold_min_sec, self.cfg.click_hold_max_sec
                )
                self._click_release_at = now + hold
                self.state = self.CLICK_DOWN
                return self.state

            step_x = int(round(ex * self.cfg.gain))
            step_y = int(round(ey * self.cfg.gain))
            if step_x == 0 and abs(ex) >= 1.0:
                step_x = 1 if ex > 0 else -1
            if step_y == 0 and abs(ey) >= 1.0:
                step_y = 1 if ey > 0 else -1

            if dist > self.cfg.converge_radius_px * 2.0 and self.cfg.jitter_px > 0:
                step_x += self._rng.randint(-self.cfg.jitter_px, self.cfg.jitter_px)
                step_y += self._rng.randint(-self.cfg.jitter_px, self.cfg.jitter_px)

            lim = max(1, int(self.cfg.max_step_px))
            dx = max(-lim, min(lim, step_x))
            dy = max(-lim, min(lim, step_y))
            sink.mouse_move(dx, dy)
            self.last_move = (int(dx), int(dy))
            self.steps += 1
            return self.state

        if self.state == self.CLICK_DOWN:
            if now >= self._click_release_at:
                sink.mouse_button(self._button, False)
                self._button_held = False
                self.state = self.DONE
            return self.state

        return self.state


class MotionCursorLocator:
    """C-442: 纯视觉无模板相对位移光标定位器（双机合规，零系统 API）。

    在 RelativeMouseFSM 发出相对位移 (dx, dy) 后，通过前后帧差分匹配尺寸符合光标
    的成对变化斑点（旧位置消失 + 新位置出现，位移向量与 (dx, dy) 同向），锁定并
    在局部窗口内闭环跟踪光标坐标。
    """

    def __init__(self, diff_thr: int = 24, local_radius: int = 56) -> None:
        self.diff_thr = int(diff_thr)
        self.local_radius = int(local_radius)
        self._prev_gray: Any = None
        self._pos: Optional[Tuple[float, float]] = None

    @staticmethod
    def _to_gray(frame: Any) -> Any:
        if frame is None:
            return None
        try:
            import cv2  # type: ignore

            if len(frame.shape) == 3:
                return cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            return frame
        except Exception:
            return None

    def reset(self, frame: Any = None) -> None:
        self._prev_gray = self._to_gray(frame)
        self._pos = None

    def __call__(
        self,
        frame: Any,
        last_move: Tuple[int, int] = (0, 0),
    ) -> Optional[Tuple[float, float]]:
        gray = self._to_gray(frame)
        if gray is None:
            return self._pos
        prev = self._prev_gray
        self._prev_gray = gray
        if prev is None or prev.shape != gray.shape:
            return self._pos

        dx, dy = int(last_move[0]), int(last_move[1])
        cmd_norm = math.hypot(dx, dy)
        if cmd_norm < 1.0:
            return self._pos

        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore

            h, w = int(gray.shape[0]), int(gray.shape[1])
            # 已锁定光标：优先在预测坐标周边局部窗口做差分跟踪
            if self._pos is not None:
                px = self._pos[0] + dx
                py = self._pos[1] + dy
                r = self.local_radius
                x0 = max(0, int(round(px - r)))
                y0 = max(0, int(round(py - r)))
                x1 = min(w, int(round(px + r)))
                y1 = min(h, int(round(py + r)))
                if x1 > x0 + 8 and y1 > y0 + 8:
                    diff = cv2.absdiff(gray[y0:y1, x0:x1], prev[y0:y1, x0:x1])
                    mask = (diff >= self.diff_thr).astype(np.uint8)
                    num, _lbl, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
                    best = None
                    best_d = 1e9
                    for i in range(1, int(num)):
                        area = int(stats[i, cv2.CC_STAT_AREA])
                        bw = int(stats[i, cv2.CC_STAT_WIDTH])
                        bh = int(stats[i, cv2.CC_STAT_HEIGHT])
                        if not (12 <= area <= 2400 and 4 <= bw <= 60 and 4 <= bh <= 60):
                            continue
                        cx = float(centroids[i][0]) + x0
                        cy = float(centroids[i][1]) + y0
                        d_pred = math.hypot(cx - px, cy - py)
                        if d_pred < best_d and d_pred <= max(28.0, cmd_norm * 1.4):
                            best_d = d_pred
                            best = (cx, cy)
                    if best is not None:
                        self._pos = best
                        return self._pos
                # 局部窗口微步可能被噪声遮挡，短步直接递推预测
                self._pos = (max(0.0, min(float(w - 1), px)), max(0.0, min(float(h - 1), py)))
                return self._pos

            # 未锁定：用有符号帧差分离「旧位置消失」与「新位置出现」，同时兼容重叠微移与亮/暗光标
            diff_s = gray.astype(np.int16) - prev.astype(np.int16)
            pos_mask = (diff_s >= self.diff_thr).astype(np.uint8)
            neg_mask = (diff_s <= -self.diff_thr).astype(np.uint8)

            def _extract_blobs(m: Any) -> list[Tuple[float, float, int]]:
                n, _l, st, ct = cv2.connectedComponentsWithStats(m, connectivity=8)
                res: list[Tuple[float, float, int]] = []
                for idx in range(1, int(n)):
                    area = int(st[idx, cv2.CC_STAT_AREA])
                    bw = int(st[idx, cv2.CC_STAT_WIDTH])
                    bh = int(st[idx, cv2.CC_STAT_HEIGHT])
                    if 12 <= area <= 2400 and 4 <= bw <= 60 and 4 <= bh <= 60:
                        res.append((float(ct[idx][0]), float(ct[idx][1]), area))
                return res

            pos_blobs = _extract_blobs(pos_mask)
            neg_blobs = _extract_blobs(neg_mask)
            if len(pos_blobs) > 60 or len(neg_blobs) > 60:
                return None

            best_pair = None
            best_score = -1e9
            # 亮光标移动：neg(旧) -> pos(新)；暗光标移动：pos(旧) -> neg(新)
            for old_list, new_list in ((neg_blobs, pos_blobs), (pos_blobs, neg_blobs)):
                for x_a, y_a, area_a in old_list:
                    for x_b, y_b, area_b in new_list:
                        vx, vy = x_b - x_a, y_b - y_a
                        v_norm = math.hypot(vx, vy)
                        if v_norm < max(2.0, cmd_norm * 0.30) or v_norm > max(28.0, cmd_norm * 3.0):
                            continue
                        cos = (vx * dx + vy * dy) / (v_norm * cmd_norm)
                        if cos < 0.72:
                            continue
                        area_ratio = min(area_a, area_b) / max(1.0, float(max(area_a, area_b)))
                        if area_ratio < 0.35:
                            continue
                        score = cos * 2.0 + area_ratio - abs(v_norm - cmd_norm) / max(10.0, cmd_norm)
                        if score > best_score:
                            best_score = score
                            best_pair = (x_b, y_b)
            if best_pair is not None:
                self._pos = best_pair
                return self._pos
        except Exception:
            return self._pos
        return self._pos
