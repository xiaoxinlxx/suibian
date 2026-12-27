"""C-433: 防误点组队弹窗守护（PartyGuard）。

4 层防误点护栏：
1. 负向关键词黑名单（家族/公会/联盟/好友/交易/结婚/婚礼）命中即丢弃；
2. 底部聊天区重叠防钓鱼：若确认按钮位于底部聊天带，必须同时检测到邻近取消/拒绝按钮；
3. 短 TTL（默认 3.5s）：超时自动作废，防止弹窗消失后误点；
4. 模式可配（notify_only / accept / reject），默认关闭且点击失败自动降级企微通知。
"""
from __future__ import annotations

import queue
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

from src.core.acceptance_gate import append_event_log

NEGATIVE_INVITE_TERMS = (
    "家族", "公会", "公會", "联盟", "聯盟", "好友",
    "交易", "结婚", "結婚", "婚礼", "婚禮",
)
PARTY_POSITIVE_TERMS = ("组队", "組隊", "队伍", "隊伍", "邀请", "邀請")
CONFIRM_TEXTS = {"确定", "確認", "确认", "確定", "接受", "同意", "是", "ok", "yes", "接受y", "确定enter", "同意y", "接受邀请"}
CANCEL_TEXTS = {"取消", "拒绝", "拒絕", "否", "不", "no", "cancel", "取消esc", "拒绝n", "拒绝邀请"}


@dataclass(frozen=True)
class OcrBox:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def center_x(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def center_y(self) -> float:
        return (self.y0 + self.y1) / 2.0


@dataclass(frozen=True)
class PartyAction:
    mode: str  # "notify_only" | "accept" | "reject"
    target_x: float
    target_y: float
    created: float
    expires: float
    summary: str


@dataclass
class PartyGuardConfig:
    enabled: bool = False
    mode: str = "notify_only"  # "notify_only" | "accept" | "reject"
    confirm_method: str = "mouse_or_enter"  # "mouse" | "keyboard" | "mouse_or_enter"
    poll_interval_sec: float = 2.5
    action_ttl_sec: float = 3.5
    cooldown_sec: float = 8.0
    chat_overlap_y_ratio: float = 0.78
    cancel_max_dx: float = 260.0
    cancel_max_dy: float = 70.0
    dialog_roi_ratios: Tuple[float, float, float, float] = (0.0, 0.68, 0.80, 0.98)
    ocr_max_width: int = 480
    roi_diff_threshold: float = 1.5
    roi_heartbeat_sec: float = 8.0
    log_path: str = "logs/party_events.log"


def _compact(text: str) -> str:
    norm = unicodedata.normalize("NFC", text or "")
    return re.sub(r"[\s\[\]()（）【】<>:：!！?？.,，。\"'“”‘’]+", "", norm)


def detect_party_dialog(
    boxes: Sequence[OcrBox],
    frame_height: int,
    cfg: PartyGuardConfig,
    now: float,
) -> Optional[PartyAction]:
    """纯函数检测逻辑：从 OCR 框集合中判断是否出现合法的组队邀请弹窗。"""
    if not boxes:
        return None

    full_text = " ".join(b.text for b in boxes if b.text)
    compact_all = _compact(full_text)

    # 护栏 1：负向关键词熔断
    for bad in NEGATIVE_INVITE_TERMS:
        if bad in compact_all:
            return None

    # 必须包含组队相关正向词
    if not any(term in compact_all for term in ("组队", "組隊")):
        return None
    if not any(term in compact_all for term in ("邀请", "邀請", "加入", "队伍", "隊伍")):
        return None

    confirm_box: Optional[OcrBox] = None
    cancel_boxes: List[OcrBox] = []
    for b in boxes:
        c = _compact(b.text).casefold()
        if c in CONFIRM_TEXTS and confirm_box is None:
            confirm_box = b
        elif c in CANCEL_TEXTS:
            cancel_boxes.append(b)

    if confirm_box is None:
        return None

    # 护栏 2：底部聊天区重叠防钓鱼
    in_chat_band = frame_height > 0 and (
        confirm_box.center_y >= float(frame_height) * cfg.chat_overlap_y_ratio
    )
    nearby_cancel: Optional[OcrBox] = None
    for cb in cancel_boxes:
        if (
            abs(cb.center_x - confirm_box.center_x) <= cfg.cancel_max_dx
            and abs(cb.center_y - confirm_box.center_y) <= cfg.cancel_max_dy
        ):
            nearby_cancel = cb
            break

    if in_chat_band and nearby_cancel is None:
        return None

    mode = cfg.mode if cfg.mode in ("notify_only", "accept", "reject") else "notify_only"
    if mode == "reject":
        if nearby_cancel is None:
            return None
        tx, ty = nearby_cancel.center_x, nearby_cancel.center_y
    else:
        tx, ty = confirm_box.center_x, confirm_box.center_y

    return PartyAction(
        mode=mode,
        target_x=tx,
        target_y=ty,
        created=now,
        expires=now + cfg.action_ttl_sec,
        summary=full_text[:120],
    )


class PartyGuard:
    """后台低频组队弹窗监控，零阻塞主循环。"""

    def __init__(
        self,
        config: Optional[PartyGuardConfig] = None,
        frame_getter: Optional[Callable[[], Any]] = None,
        ocr_fn: Optional[Callable[[Any], Sequence[OcrBox]]] = None,
        notify_fn: Optional[Callable[[str, Any], None]] = None,
        log: Callable[[str], None] = print,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.cfg = config or PartyGuardConfig()
        self._frame_getter = frame_getter
        self._ocr_fn = ocr_fn
        self._notify_fn = notify_fn
        self._log = log
        self._clock = clock
        self._queue: "queue.Queue[PartyAction]" = queue.Queue(maxsize=4)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_trigger: float = -1e9
        self._rapidocr_engine: Any = None
        self._warned_missing_ocr: bool = False

    def start(self) -> None:
        if not self.cfg.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="party-guard", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def poll_action(self) -> Optional[PartyAction]:
        """主循环非阻塞取一个未过期的待执行动作。"""
        now = self._clock()
        while True:
            try:
                act = self._queue.get_nowait()
            except queue.Empty:
                return None
            if now <= act.expires:
                return act

    def inspect_frame(self, frame: Any) -> Optional[PartyAction]:
        """单帧检测入口（方便同步测试与后台线程复用）。"""
        now = self._clock()
        if now - self._last_trigger < self.cfg.cooldown_sec:
            return None
        boxes = self._run_ocr(frame)
        if not boxes:
            return None
        height = int(frame.shape[0]) if hasattr(frame, "shape") else 0
        action = detect_party_dialog(boxes, height, self.cfg, now)
        if action is None:
            return None

        self._last_trigger = now
        append_event_log(
            Path(self.cfg.log_path),
            f"detected mode={action.mode} target=({action.target_x:.1f},{action.target_y:.1f}) text={action.summary}",
        )
        if action.mode == "notify_only":
            if self._notify_fn is not None:
                self._notify_fn(f"检测到组队邀请（仅通知模式）：{action.summary}", frame)
            return action

        try:
            self._queue.put_nowait(action)
        except queue.Full:
            pass
        return action

    def notify_fallback(self, reason: str, action: PartyAction, frame: Any = None) -> None:
        """相对鼠标点击失败/超时时的安全降级通知。"""
        msg = f"组队弹窗自动点击中止（{reason}），已降级人工处理：{action.summary}"
        append_event_log(Path(self.cfg.log_path), msg)
        if self._notify_fn is not None:
            self._notify_fn(msg, frame)

    def _roi_changed(self, roi: Any, now: float) -> bool:
        """亚毫秒级亮文字掩码帧差门控：忽略半透明背景移动，仅在文字/弹窗高亮像素变化时触发 OCR。"""
        if not hasattr(roi, "shape") or getattr(roi, "size", 0) == 0:
            return True
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore

            gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY) if roi.ndim == 3 else roi
            bright = gray >= 195
            prev = getattr(self, "_prev_roi_mask", None)
            last_ocr = float(getattr(self, "_last_ocr_ts", -1e9))
            if prev is not None and prev.shape == bright.shape:
                changed_pct = float(np.mean(bright != prev)) * 100.0
                if changed_pct < float(self.cfg.roi_diff_threshold) and (now - last_ocr) < float(self.cfg.roi_heartbeat_sec):
                    return False
            self._prev_roi_mask = bright.copy()
            self._last_ocr_ts = now
            return True
        except Exception:
            return True

    def _run_ocr(self, frame: Any) -> Sequence[OcrBox]:
        if self._ocr_fn is not None:
            return self._ocr_fn(frame)

        ocr_img = frame
        x_off = 0.0
        y_off = 0.0
        inv_scale = 1.0
        if hasattr(frame, "shape") and len(frame.shape) >= 2:
            h, w = int(frame.shape[0]), int(frame.shape[1])
            rx0, ry0, rx1, ry1 = self.cfg.dialog_roi_ratios
            x0 = max(0, min(w, int(round(w * rx0))))
            y0 = max(0, min(h, int(round(h * ry0))))
            x1 = max(x0, min(w, int(round(w * rx1))))
            y1 = max(y0, min(h, int(round(h * ry1))))
            if x1 > x0 and y1 > y0:
                ocr_img = frame[y0:y1, x0:x1]
                x_off = float(x0)
                y_off = float(y0)
                crop_w = x1 - x0
                max_w = int(self.cfg.ocr_max_width)
                if max_w > 0 and crop_w > max_w:
                    try:
                        import cv2  # type: ignore

                        scale = float(max_w) / float(crop_w)
                        new_h = max(1, int(round((y1 - y0) * scale)))
                        ocr_img = cv2.resize(
                            ocr_img,
                            (max_w, new_h),
                            interpolation=cv2.INTER_AREA,
                        )
                        inv_scale = 1.0 / scale
                    except Exception:
                        inv_scale = 1.0

        if not self._roi_changed(ocr_img, self._clock()):
            return ()

        try:
            from src.social._ocr_shared import run_social_ocr

            result, _ = run_social_ocr(ocr_img)
        except Exception as exc:
            if not self._warned_missing_ocr:
                self._warned_missing_ocr = True
                self._log(f"[PartyGuard] RapidOCR 不可用，组队守护自动降级关闭: {exc}")
            return ()
        if not result:
            return ()
        out: List[OcrBox] = []
        for poly, txt, _score in result:
            xs = [float(pt[0]) * inv_scale + x_off for pt in poly]
            ys = [float(pt[1]) * inv_scale + y_off for pt in poly]
            out.append(OcrBox(str(txt), min(xs), min(ys), max(xs), max(ys)))
        return out

    def _run(self) -> None:
        while not self._stop.is_set():
            t0 = self._clock()
            try:
                if self._frame_getter is not None:
                    frame = self._frame_getter()
                    if frame is not None:
                        self.inspect_frame(frame)
            except Exception as exc:
                self._log(f"[PartyGuard] 后台异常（忽略继续）: {exc}")
            rest = self.cfg.poll_interval_sec - (self._clock() - t0)
            if rest > 0:
                self._stop.wait(rest)
