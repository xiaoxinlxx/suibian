"""buff_detector.py - 右上角 Buff 图标检测（抗半透明深色遮罩 + 三态识别，C-460）

针对 MapleStory Buff 栏图标快到期时「被深色半透明扇形/遮罩覆盖」的特点：
  1. 预计算满亮模板的灰度图、Sobel 梯度幅值图（抗亮度整体压暗）以及模板中心区域的
     HSV V 通道平均亮度 `template_v_mean`；
  2. 支持三种匹配模式：
     - "normal"：常规灰度 TM_CCOEFF_NORMED；
     - "edge"  ：Sobel 梯度幅值 TM_CCOEFF_NORMED（对深色遮罩鲁棒，避免拉低原图阈值误认其他 Buff）；
     - "hybrid"：先 normal，分值不足再走 edge 择优；
  3. 命中后计算框内 HSV V 通道均值与 `template_v_mean` 的比值 `v_ratio`，输出三态：
     - "absent"：未命中
     - "dim"   ：命中但 `v_ratio < brightness_min_ratio`（快到期变暗）
     - "bright"：命中且 `v_ratio >= brightness_min_ratio`（健康满亮 / 刚吃到新花）

低频节流执行，模板缺失 / ROI 越界 / 空帧安全降级（仅告警一次，绝不抛异常）。
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

import cv2
import numpy as np


def _sobel_mag(gray: np.ndarray) -> np.ndarray:
    """轻量 Sobel 梯度幅值（float32），对整体亮度衰减/半透明深色遮罩不敏感。"""
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    return cv2.magnitude(gx, gy)


def _center_slice(h: int, w: int, ratio: float) -> Tuple[slice, slice]:
    """取中心子块切片，避开图标外框/倒计时边缘像素干扰。"""
    r = max(0.2, min(1.0, float(ratio)))
    if r >= 0.999 or h < 6 or w < 6:
        return slice(0, h), slice(0, w)
    mh = max(0, int(round(h * (1.0 - r) * 0.5)))
    mw = max(0, int(round(w * (1.0 - r) * 0.5)))
    y1, y2 = mh, max(mh + 1, h - mh)
    x1, x2 = mw, max(mw + 1, w - mw)
    return slice(y1, y2), slice(x1, x2)


def _mean_v(bgr: np.ndarray, ys: slice, xs: slice) -> float:
    if bgr is None or bgr.size == 0:
        return 0.0
    sub = bgr[ys, xs]
    if sub.size == 0:
        return 0.0
    if sub.ndim == 2:
        return float(sub.mean())
    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
    return float(hsv[:, :, 2].mean())


class BuffDetector:
    """右上角 Buff 图标三态检测器（bright / dim / absent）。"""

    def __init__(
        self,
        roi: Optional[Sequence[int]] = None,
        template_path: str = "",
        *,
        match_mode: str = "hybrid",
        match_threshold: float = 0.80,
        edge_threshold: float = 0.65,
        brightness_min_ratio: float = 0.78,
        check_interval_sec: float = 1.0,
        center_mask_ratio: float = 0.70,
        log: Optional[Callable[[str], None]] = None,
    ):
        self.log = log
        self._warned_reason: str = ""
        self._tpl_bgr: Optional[np.ndarray] = None
        self._tpl_gray: Optional[np.ndarray] = None
        self._tpl_edge: Optional[np.ndarray] = None
        self._tpl_v_mean: float = 0.0
        self._tpl_hw: Tuple[int, int] = (0, 0)
        self._v_slices: Tuple[slice, slice] = (slice(None), slice(None))
        self._last_check_ts: float = -1e9
        self._last_result: Dict[str, Any] = self._make_result("absent", ok=False)

        self.roi: Optional[Tuple[int, int, int, int]] = None
        self.template_path: str = ""
        self.match_mode: str = "hybrid"
        self.match_threshold: float = 0.80
        self.edge_threshold: float = 0.65
        self.brightness_min_ratio: float = 0.78
        self.check_interval_sec: float = 1.0
        self.center_mask_ratio: float = 0.70

        self.configure(
            roi=roi,
            template_path=template_path,
            match_mode=match_mode,
            match_threshold=match_threshold,
            edge_threshold=edge_threshold,
            brightness_min_ratio=brightness_min_ratio,
            check_interval_sec=check_interval_sec,
            center_mask_ratio=center_mask_ratio,
        )

    @staticmethod
    def _make_result(
        state: str = "absent",
        *,
        score: float = 0.0,
        v_ratio: float = 0.0,
        mode_used: str = "none",
        ok: bool = True,
        bbox: Optional[Tuple[int, int, int, int]] = None,
        fresh: bool = True,
    ) -> Dict[str, Any]:
        st = state if state in ("bright", "dim", "absent") else "absent"
        return {
            "state": st,
            "present": st in ("bright", "dim"),
            "is_bright": st == "bright",
            "score": round(float(score), 4),
            "v_ratio": round(float(v_ratio), 4),
            "mode_used": str(mode_used or "none"),
            "ok": bool(ok),
            "bbox": bbox,
            "fresh": bool(fresh),
        }

    def _warn_once(self, key: str, msg: str) -> None:
        if self._warned_reason == key:
            return
        self._warned_reason = key
        if callable(self.log):
            try:
                self.log(msg)
            except Exception:
                pass

    def invalidate_throttle(self) -> None:
        """清除节流时间戳，下次 check() 立即重新采样（接管恢复 / 状态切换用）。"""
        self._last_check_ts = -1e9

    def configure(
        self,
        *,
        roi: Optional[Sequence[int]] = None,
        template_path: str = "",
        match_mode: str = "hybrid",
        match_threshold: float = 0.80,
        edge_threshold: float = 0.65,
        brightness_min_ratio: float = 0.78,
        check_interval_sec: float = 1.0,
        center_mask_ratio: float = 0.70,
    ) -> None:
        parsed_roi: Optional[Tuple[int, int, int, int]] = None
        if isinstance(roi, (list, tuple)) and len(roi) >= 4:
            try:
                rx, ry, rw, rh = int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])
                if rw > 0 and rh > 0:
                    parsed_roi = (rx, ry, rw, rh)
            except (TypeError, ValueError):
                parsed_roi = None
        self.roi = parsed_roi
        mode = str(match_mode or "hybrid").strip().lower()
        self.match_mode = mode if mode in ("normal", "edge", "hybrid") else "hybrid"
        self.match_threshold = max(0.1, min(0.99, float(match_threshold)))
        self.edge_threshold = max(0.1, min(0.99, float(edge_threshold)))
        self.brightness_min_ratio = max(0.1, min(1.5, float(brightness_min_ratio)))
        self.check_interval_sec = max(0.05, float(check_interval_sec))
        self.center_mask_ratio = max(0.2, min(1.0, float(center_mask_ratio)))

        tpath = str(template_path or "").strip()
        if tpath != self.template_path or self._tpl_bgr is None:
            self.template_path = tpath
            self._warned_reason = ""
            self._load_template(tpath)
        self.invalidate_throttle()

    def set_template_image(self, img_bgr: np.ndarray) -> bool:
        """直接注入内存 BGR 模板（供离线单测或动态标定复用）。"""
        if img_bgr is None or not isinstance(img_bgr, np.ndarray) or img_bgr.size == 0:
            self._clear_template()
            return False
        if img_bgr.ndim == 2:
            bgr = cv2.cvtColor(img_bgr, cv2.COLOR_GRAY2BGR)
        else:
            bgr = img_bgr[:, :, :3].copy()
        h, w = bgr.shape[:2]
        if h < 6 or w < 6:
            self._clear_template()
            return False
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        edge = _sobel_mag(gray)
        ys, xs = _center_slice(h, w, self.center_mask_ratio)
        v_mean = _mean_v(bgr, ys, xs)
        self._tpl_bgr = bgr
        self._tpl_gray = gray
        self._tpl_edge = edge
        self._tpl_hw = (h, w)
        self._v_slices = (ys, xs)
        self._tpl_v_mean = max(1.0, float(v_mean))
        self._warned_reason = ""
        return True

    def _clear_template(self) -> None:
        self._tpl_bgr = None
        self._tpl_gray = None
        self._tpl_edge = None
        self._tpl_hw = (0, 0)
        self._tpl_v_mean = 0.0

    def _load_template(self, path: str) -> None:
        self._clear_template()
        if not path:
            return
        if not os.path.isfile(path):
            self._warn_once(
                f"missing:{path}",
                f"[hs][warn] Buff 模板不存在：{path} → 自动降级为纯定时兜底",
            )
            return
        try:
            raw = np.fromfile(path, dtype=np.uint8)
            img = cv2.imdecode(raw, cv2.IMREAD_COLOR)
        except Exception as exc:
            self._warn_once(
                f"load_err:{path}",
                f"[hs][warn] 读取 Buff 模板失败（{exc}）→ 自动降级为纯定时兜底",
            )
            return
        if img is None or not self.set_template_image(img):
            self._warn_once(
                f"bad_tpl:{path}",
                f"[hs][warn] Buff 模板无效或尺寸过小：{path} → 自动降级为纯定时兜底",
            )

    @property
    def ready(self) -> bool:
        return self.roi is not None and self._tpl_gray is not None and self._tpl_edge is not None

    @property
    def last_result(self) -> Dict[str, Any]:
        return dict(self._last_result)

    def check(
        self,
        frame: Optional[np.ndarray],
        now: Optional[float] = None,
        *,
        force: bool = False,
    ) -> Dict[str, Any]:
        """按节流频率检测一次 Buff 状态；节流期内返回缓存结果（fresh=False）。"""
        ts = time.perf_counter() if now is None else float(now)
        if not force and (ts - self._last_check_ts) < self.check_interval_sec:
            cached = dict(self._last_result)
            cached["fresh"] = False
            return cached
        self._last_check_ts = ts

        if self.roi is None:
            self._warn_once(
                "no_roi",
                "[hs][warn] 未配置有效的 buff_roi → 跳过图像检测，退化为纯定时兜底",
            )
            res = self._make_result("absent", ok=False, fresh=True)
            self._last_result = res
            return dict(res)

        if self._tpl_gray is None or self._tpl_edge is None:
            self._warn_once(
                "no_tpl",
                "[hs][warn] Buff 模板未加载 → 跳过图像检测，退化为纯定时兜底",
            )
            res = self._make_result("absent", ok=False, fresh=True)
            self._last_result = res
            return dict(res)

        if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
            self._warn_once("empty_frame", "[hs][warn] 图像帧为空 → 跳过本次 Buff 检测")
            res = self._make_result("absent", ok=False, fresh=True)
            self._last_result = res
            return dict(res)

        try:
            fh, fw = int(frame.shape[0]), int(frame.shape[1])
            rx, ry, rw, rh = self.roi
            x1 = max(0, rx)
            y1 = max(0, ry)
            x2 = min(fw, rx + rw)
            y2 = min(fh, ry + rh)
            th, tw = self._tpl_hw
            if x2 - x1 < tw or y2 - y1 < th:
                self._warn_once(
                    f"oob:{self.roi}:{fw}x{fh}",
                    f"[hs][warn] buff_roi={self.roi} 越界或小于模板 {tw}x{th}（帧 {fw}x{fh}）→ 降级为定时兜底",
                )
                res = self._make_result("absent", ok=False, fresh=True)
                self._last_result = res
                return dict(res)

            roi_img = frame[y1:y2, x1:x2]
            if roi_img.ndim == 2:
                roi_gray = roi_img
                roi_bgr = cv2.cvtColor(roi_img, cv2.COLOR_GRAY2BGR)
            else:
                roi_bgr = roi_img[:, :, :3]
                roi_gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)

            matched = False
            best_score = 0.0
            best_loc = (0, 0)
            mode_used = "none"

            if self.match_mode in ("normal", "hybrid"):
                m_norm = cv2.matchTemplate(roi_gray, self._tpl_gray, cv2.TM_CCOEFF_NORMED)
                _, sc_n, _, loc_n = cv2.minMaxLoc(m_norm)
                sc_n = float(sc_n) if np.isfinite(sc_n) else 0.0
                best_score = sc_n
                best_loc = (int(loc_n[0]), int(loc_n[1]))
                mode_used = "normal"
                if sc_n >= self.match_threshold:
                    matched = True

            if (not matched) and self.match_mode in ("edge", "hybrid"):
                roi_edge = _sobel_mag(roi_gray)
                m_edge = cv2.matchTemplate(roi_edge, self._tpl_edge, cv2.TM_CCOEFF_NORMED)
                _, sc_e, _, loc_e = cv2.minMaxLoc(m_edge)
                sc_e = float(sc_e) if np.isfinite(sc_e) else 0.0
                if sc_e >= self.edge_threshold:
                    matched = True
                    best_score = sc_e
                    best_loc = (int(loc_e[0]), int(loc_e[1]))
                    mode_used = "edge"
                elif self.match_mode == "edge" or sc_e > best_score:
                    best_score = sc_e
                    best_loc = (int(loc_e[0]), int(loc_e[1]))
                    mode_used = "edge"

            if not matched:
                res = self._make_result(
                    "absent",
                    score=best_score,
                    v_ratio=0.0,
                    mode_used=mode_used,
                    ok=True,
                    fresh=True,
                )
                self._last_result = res
                return dict(res)

            lx, ly = best_loc
            patch = roi_bgr[ly:ly + th, lx:lx + tw]
            cur_v = _mean_v(patch, self._v_slices[0], self._v_slices[1])
            v_ratio = cur_v / max(self._tpl_v_mean, 1.0)
            state = "bright" if v_ratio >= self.brightness_min_ratio else "dim"
            res = self._make_result(
                state,
                score=best_score,
                v_ratio=v_ratio,
                mode_used=mode_used,
                ok=True,
                bbox=(x1 + lx, y1 + ly, tw, th),
                fresh=True,
            )
            self._last_result = res
            return dict(res)
        except Exception as exc:
            self._warn_once("runtime_err", f"[hs][warn] Buff 检测异常（{exc}）→ 降级为定时兜底")
            res = self._make_result("absent", ok=False, fresh=True)
            self._last_result = res
            return dict(res)
