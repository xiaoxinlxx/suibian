"""mob_tracker.py - 轻量级怪物时序追踪（MOT）与攻击新鲜度硬闸（C-397）。

对齐 `PROJECT.md` 冻结规则 A6/A13 与 `参考/03_多尺度怪物识别与时序追踪.md`：
  1. 维护轻量 `TrackedMob`（track_id、速度估计 vx/vy、最近真实 YOLO 观测时间戳 obs_ts、
     连续全图扫描漏检次数 consecutive_full_scan_misses）；
  2. 为 `GrindBot` 提供统一的攻击新鲜度硬闸：
     `obs_age <= 0.50s` 且 `consecutive_full_scan_misses <= 20`；
  3. 帧间模板补帧（fill_detections）只更新位置与 track_id，绝不刷新 `obs_ts`，
     避免视觉卡帧或 YOLO 停滞时用陈旧补帧框反复空打。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

ATTACK_MAX_OBS_AGE_SEC: float = 0.50
ATTACK_MAX_FULL_SCAN_MISSES: int = 20


@dataclass
class TrackedMob:
    track_id: int
    name: str
    bbox: Tuple[int, int, int, int]
    center: Tuple[float, float]
    score: float
    last_obs_ts: float
    last_update_ts: float
    vx: float = 0.0
    vy: float = 0.0
    consecutive_full_scan_misses: int = 0
    hits: int = 1


def _bbox_iou(a: Sequence[float], b: Sequence[float]) -> float:
    ax1, ay1, aw, ah = float(a[0]), float(a[1]), max(0.0, float(a[2])), max(0.0, float(a[3]))
    bx1, by1, bw, bh = float(b[0]), float(b[1]), max(0.0, float(b[2])), max(0.0, float(b[3]))
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0.0 else 0.0


def _det_center(det: Any) -> Tuple[float, float]:
    c = getattr(det, "center", None)
    if c is not None and len(c) >= 2:
        return float(c[0]), float(c[1])
    b = getattr(det, "bbox", (0, 0, 0, 0))
    return float(b[0]) + float(b[2]) * 0.5, float(b[1]) + float(b[3]) * 0.5


def is_fresh_for_attack(
    mob: Any,
    now: float,
    *,
    yolo_ts: float = 0.0,
    max_obs_age: float = ATTACK_MAX_OBS_AGE_SEC,
    max_misses: int = ATTACK_MAX_FULL_SCAN_MISSES,
) -> bool:
    """判定单个怪物目标是否满足攻击新鲜度硬闸（A6：`obs_age <= 0.50s` 且 `misses <= 20`）。

    兼容不带时间戳的合成测试桩：若 `mob.obs_ts` 与 `yolo_ts` 均为 0，则放行。
    """
    try:
        misses = int(getattr(mob, "consecutive_full_scan_misses", 0) or 0)
    except (TypeError, ValueError):
        misses = 0
    if misses > int(max_misses):
        return False

    try:
        obs_ts = float(getattr(mob, "obs_ts", 0.0) or 0.0)
    except (TypeError, ValueError):
        obs_ts = 0.0
    if obs_ts <= 0.0:
        try:
            obs_ts = float(yolo_ts or 0.0)
        except (TypeError, ValueError):
            obs_ts = 0.0
    if obs_ts <= 0.0:
        return True
    age = float(now) - obs_ts
    return age <= float(max_obs_age)


def filter_fresh_for_attack(
    mobs: Sequence[Any],
    now: float,
    *,
    yolo_ts: float = 0.0,
    max_obs_age: float = ATTACK_MAX_OBS_AGE_SEC,
    max_misses: int = ATTACK_MAX_FULL_SCAN_MISSES,
) -> List[Any]:
    """过滤出满足攻击新鲜度硬闸的怪物列表。"""
    if not mobs:
        return []
    return [
        m for m in mobs
        if is_fresh_for_attack(
            m, now, yolo_ts=yolo_ts, max_obs_age=max_obs_age, max_misses=max_misses
        )
    ]


class MobTracker:
    """无阻塞轻量多目标追踪器（供 VisionWorker 在每次 YOLO 关键帧调用，单次 < 0.1ms）。"""

    def __init__(
        self,
        *,
        max_match_px: float = 95.0,
        min_iou: float = 0.15,
        vel_alpha: float = 0.45,
        max_coast_misses: int = ATTACK_MAX_FULL_SCAN_MISSES,
        max_coast_sec: float = 2.0,
    ) -> None:
        self.max_match_px = max(10.0, float(max_match_px))
        self.min_iou = max(0.0, float(min_iou))
        self.vel_alpha = max(0.05, min(1.0, float(vel_alpha)))
        self.max_coast_misses = max(1, int(max_coast_misses))
        self.max_coast_sec = max(0.2, float(max_coast_sec))
        self._next_id: int = 1
        self.tracks: List[TrackedMob] = []

    def reset(self) -> None:
        self.tracks.clear()

    def update(self, detections: Sequence[Any], now: float) -> List[Any]:
        """用新一帧 YOLO 检测更新追踪表，并在检测对象上附加 `track_id / obs_ts / consecutive_full_scan_misses`。"""
        now = float(now)
        dets = list(detections or [])

        # 构建候选匹配对（速度预测中心距离 + IoU）
        pairs: List[Tuple[float, int, int]] = []
        for ti, trk in enumerate(self.tracks):
            dt = max(0.0, min(0.5, now - trk.last_update_ts))
            pred_x = trk.center[0] + trk.vx * dt
            pred_y = trk.center[1] + trk.vy * dt
            for di, det in enumerate(dets):
                cx, cy = _det_center(det)
                dist = ((cx - pred_x) ** 2 + (cy - pred_y) ** 2) ** 0.5
                iou = _bbox_iou(trk.bbox, getattr(det, "bbox", (0, 0, 0, 0)))
                if dist <= self.max_match_px or iou >= self.min_iou:
                    cost = dist - iou * 40.0
                    pairs.append((cost, ti, di))

        pairs.sort(key=lambda item: item[0])
        matched_t = set()
        matched_d = set()
        for _cost, ti, di in pairs:
            if ti in matched_t or di in matched_d:
                continue
            matched_t.add(ti)
            matched_d.add(di)
            trk = self.tracks[ti]
            det = dets[di]
            cx, cy = _det_center(det)
            dt = max(1e-3, now - trk.last_update_ts)
            if dt <= 1.0:
                inst_vx = max(-600.0, min(600.0, (cx - trk.center[0]) / dt))
                inst_vy = max(-400.0, min(400.0, (cy - trk.center[1]) / dt))
                a = self.vel_alpha
                trk.vx = a * inst_vx + (1.0 - a) * trk.vx
                trk.vy = a * inst_vy + (1.0 - a) * trk.vy
            b = getattr(det, "bbox", trk.bbox)
            trk.bbox = (int(b[0]), int(b[1]), int(b[2]), int(b[3]))
            trk.center = (cx, cy)
            trk.score = float(getattr(det, "score", trk.score) or trk.score)
            trk.name = str(getattr(det, "name", trk.name) or trk.name)
            trk.last_obs_ts = now
            trk.last_update_ts = now
            trk.consecutive_full_scan_misses = 0
            trk.hits += 1
            self._attach_meta(det, trk.track_id, now, 0)

        # 未匹配旧轨迹递增漏检计数并清理过期轨迹
        kept_tracks: List[TrackedMob] = []
        for ti, trk in enumerate(self.tracks):
            if ti in matched_t:
                kept_tracks.append(trk)
                continue
            trk.consecutive_full_scan_misses += 1
            if (trk.consecutive_full_scan_misses <= self.max_coast_misses
                    and (now - trk.last_obs_ts) <= self.max_coast_sec):
                kept_tracks.append(trk)
        self.tracks = kept_tracks

        # 未匹配新检测创建新轨迹
        for di, det in enumerate(dets):
            if di in matched_d:
                continue
            tid = self._next_id
            self._next_id += 1
            cx, cy = _det_center(det)
            b = getattr(det, "bbox", (0, 0, 0, 0))
            trk = TrackedMob(
                track_id=tid,
                name=str(getattr(det, "name", "") or ""),
                bbox=(int(b[0]), int(b[1]), int(b[2]), int(b[3])),
                center=(cx, cy),
                score=float(getattr(det, "score", 0.0) or 0.0),
                last_obs_ts=now,
                last_update_ts=now,
                consecutive_full_scan_misses=0,
                hits=1,
            )
            self.tracks.append(trk)
            self._attach_meta(det, tid, now, 0)

        return dets

    def propagate_to_filled(self, prev_dets: Sequence[Any], filled_dets: Sequence[Any]) -> List[Any]:
        """将上一次真实 YOLO 的 `track_id` 与 `obs_ts` 透传到补帧结果（绝不刷新 `obs_ts`）。"""
        if not filled_dets or not prev_dets:
            return list(filled_dets or [])
        out = list(filled_dets)
        for fd in out:
            if getattr(fd, "track_id", None) is not None and float(getattr(fd, "obs_ts", 0.0) or 0.0) > 0.0:
                continue
            fx, fy = _det_center(fd)
            best_prev = None
            best_dist = 120.0
            for pd in prev_dets:
                px, py = _det_center(pd)
                d = ((fx - px) ** 2 + (fy - py) ** 2) ** 0.5
                if d < best_dist:
                    best_dist = d
                    best_prev = pd
            if best_prev is not None:
                self._attach_meta(
                    fd,
                    getattr(best_prev, "track_id", None),
                    float(getattr(best_prev, "obs_ts", 0.0) or 0.0),
                    int(getattr(best_prev, "consecutive_full_scan_misses", 0) or 0),
                )
        return out

    @staticmethod
    def _attach_meta(det: Any, track_id: Optional[int], obs_ts: float, misses: int) -> None:
        try:
            setattr(det, "track_id", track_id)
            setattr(det, "obs_ts", float(obs_ts))
            setattr(det, "consecutive_full_scan_misses", int(misses))
        except Exception:
            pass
