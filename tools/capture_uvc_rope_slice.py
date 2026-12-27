"""capture_uvc_rope_slice.py - 从 UVC 实机画面自动截取 40px 头顶绳梯视觉切片并注册到 index.json。

解决 WZ 解包原图在 UVC 采集卡色度子采样/缩放后 `match_head_roi` 得分偏低（如 0.54 < 0.70）的问题。
用法：
  1. 游戏角色站到目标绳正下方（或左右 ±35px 内），运行：
     .venv\\Scripts\\python.exe tools\\capture_uvc_rope_slice.py --map 101000000
  2. 只测试与出预览图、不写入 index.json：
     .venv\\Scripts\\python.exe tools\\capture_uvc_rope_slice.py --map 101000000 --dry-run
  3. 用已有 UVC 截图离线提取：
     .venv\\Scripts\\python.exe tools\\capture_uvc_rope_slice.py --map 101000000 --image logs\\_probe\\uvc_101.png
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.vision.masked_template import (
    HEAD_ROI_BOTTOM,
    HEAD_ROI_DX,
    HEAD_ROI_TOP,
    _grad,
    head_safe_roi,
    load_template_png,
    match_head_roi,
    region_of,
)
from tools.run_grind import resolve_uvc_options

INDEX_PATH = os.path.join(ROOT, "assets", "templates", "ropes", "index.json")
IMGS_DIR = os.path.join(ROOT, "assets", "templates", "ropes", "imgs")
PREVIEW_DIR = os.path.join(ROOT, "logs", "_probe")


def _load_cfg_json(path: str) -> dict:
    if os.path.isfile(path):
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f) or {}
    return {}


def _build_player_locator(cfg: dict, profile_name: str = ""):
    from src.core.player_profiles import resolve_profile

    prof_name = (profile_name or str(cfg.get("player_profile") or "default")).strip()
    prof = resolve_profile(prof_name, cfg)
    tdir = str(prof.get("template_dir") or "") if isinstance(prof, dict) else ""
    if tdir and not os.path.isabs(tdir):
        tdir = os.path.join(ROOT, tdir)
    if not tdir or not os.path.isfile(os.path.join(tdir, "player_nametag.png")):
        tdir = os.path.join(ROOT, "assets", "templates")
    if not os.path.isfile(os.path.join(tdir, "player_nametag.png")):
        return None
    hat_to_feet = float(
        prof.get("player_hat_to_feet")
        if isinstance(prof, dict) and prof.get("player_hat_to_feet") is not None
        else (cfg.get("player_hat_to_feet", 62.0) or 62.0)
    )
    from src.vision.player_locator import PlayerLocator

    return PlayerLocator(
        tdir,
        hat_to_feet=hat_to_feet,
        exclusion_regions=cfg.get("recognition_exclusion_regions"),
        regions_base_size=cfg.get("recognition_exclusion_base_size"),
        nametag_masked=bool(cfg.get("player_nametag_masked", True)),
        nametag_masked_thr=float(cfg.get("player_nametag_masked_thr", 0.60)),
    )


def _grab_uvc_frames(args, cfg: dict, count: int = 6, timeout_sec: float = 8.0) -> List[np.ndarray]:
    from src.net.frame_source import UvcFrameSource

    uvc_opts = resolve_uvc_options(args, cfg)
    src = UvcFrameSource(
        device_index=uvc_opts["device_index"],
        width=uvc_opts["width"],
        height=uvc_opts["height"],
        fps=uvc_opts["fps"],
        fourcc=uvc_opts["fourcc"],
        crop=uvc_opts["crop"],
        output_size=uvc_opts["output_size"],
        auto_crop=uvc_opts["auto_crop"],
        buffersize=uvc_opts["buffersize"],
        reconnect_sec=uvc_opts["reconnect_sec"],
        stale_sec=uvc_opts["stale_sec"],
        log=print,
    ).start()
    frames: List[np.ndarray] = []
    t0 = time.perf_counter()
    try:
        first = src.read_wait(timeout=timeout_sec)
        if first is not None and first.size > 0:
            frames.append(first.copy())
        while len(frames) < count and (time.perf_counter() - t0) < timeout_sec:
            time.sleep(0.08)
            f = src.read()
            if f is not None and f.size > 0:
                frames.append(f.copy())
    finally:
        src.close()
    return frames


def _pick_point_interactive(frame: np.ndarray, title: str) -> Optional[Tuple[float, float]]:
    picked: List[Tuple[float, float]] = []

    def _on_mouse(event, x, y, _flags, _param):
        if event == cv2.EVENT_LBUTTONDOWN:
            picked.append((float(x), float(y)))

    win = "UVC_ROPE_PICK"
    cv2.namedWindow(win, cv2.WINDOW_NORMAL)
    cv2.setMouseCallback(win, _on_mouse)
    disp = frame.copy()
    cv2.putText(disp, title, (16, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (0, 255, 255), 2)
    while not picked:
        cv2.imshow(win, disp)
        key = cv2.waitKey(30) & 0xFF
        if key in (27, ord("q")):
            break
    cv2.destroyWindow(win)
    return picked[0] if picked else None


def _locate_feet_yolo(frames: List[np.ndarray], cfg: dict, profile_name: str = "") -> Optional[Tuple[int, float, float]]:
    try:
        from src.core.player_profiles import resolve_profile
        from src.vision.yolo_detector import YoloDetector

        prof_name = (profile_name or str(cfg.get("player_profile") or "default")).strip()
        prof = resolve_profile(prof_name, cfg)
        pm = str((prof.get("model_path") if isinstance(prof, dict) else "") or cfg.get("player_model_path") or "")
        if pm and not os.path.isabs(pm):
            pm = os.path.join(ROOT, pm)
        if not pm or not os.path.isfile(pm):
            return None
        det = YoloDetector(
            pm,
            imgsz=int(cfg.get("player_infer_imgsz", 640)),
            conf=float(cfg.get("player_yolo_confidence", 0.50)),
            device=str(cfg.get("compute_device", "cpu")),
            intra_threads=int(cfg.get("infer_intra_threads", 0) or 0),
            exclusion_regions=cfg.get("recognition_exclusion_regions"),
            player_class_names=cfg.get("player_class_names") or ["player", "hero"],
            player_conf=float(cfg.get("player_yolo_confidence", 0.50)),
            regions_base_size=cfg.get("recognition_exclusion_base_size"),
        )
        best = None
        for idx, fr in enumerate(frames):
            _mons, players = det.detect_split(fr)
            for p in players:
                conf = float(getattr(p, "confidence", getattr(p, "conf", 0.0)) or 0.0)
                cx = float(getattr(p, "cx", (getattr(p, "x1", 0.0) + getattr(p, "x2", 0.0)) / 2.0))
                y2 = float(getattr(p, "y2", getattr(p, "y", 0.0) + getattr(p, "h", 0.0)))
                if best is None or conf > best[0]:
                    best = (conf, idx, cx, y2)
        if best is not None:
            conf, idx, cx, y2 = best
            print(f"[定位] YOLO 人物兜底命中 帧#{idx + 1} conf={conf:.3f} feet=({cx:.1f}, {y2:.1f})")
            return idx, cx, y2
    except Exception as exc:
        print(f"[定位] YOLO 兜底跳过: {exc}")
    return None


def _locate_feet(
    frames: List[np.ndarray],
    cfg: dict,
    feet_override: str,
    profile_name: str = "",
    pick: bool = False,
) -> Tuple[int, Tuple[float, float]]:
    if feet_override:
        parts = [p.strip() for p in feet_override.split(",")]
        if len(parts) == 2:
            return 0, (float(parts[0]), float(parts[1]))
        raise ValueError(f"--feet 格式应为 x,y，收到: {feet_override!r}")

    if pick:
        pt = _pick_point_interactive(frames[0], "Click on the ROPE/LADDER segment (ESC to cancel)")
        if pt is None:
            raise RuntimeError("已取消手动选点。")
        # 将点击的绳体中点反推为虚拟脚底（绳体在脚底上方 110px 处）
        print(f"[定位] 手动选点 rope_pt=({pt[0]:.1f}, {pt[1]:.1f})")
        return 0, (pt[0], pt[1] + 110.0)

    loc = _build_player_locator(cfg, profile_name=profile_name)
    best_ar = None
    if loc is not None:
        for idx, fr in enumerate(frames):
            ar = loc.find(fr)
            if ar is not None and getattr(ar, "matched", False) and getattr(ar, "anchor", None):
                if best_ar is None or float(ar.score) > best_ar[0]:
                    best_ar = (float(ar.score), idx, ar)
    if best_ar is not None:
        _sc, idx, ar = best_ar
        fx, fy = ar.anchor
        print(f"[定位] 铭牌命中 帧#{idx + 1} source={ar.source} score={ar.score:.3f} feet=({fx}, {fy})")
        return idx, (float(fx), float(fy))

    yolo_hit = _locate_feet_yolo(frames, cfg, profile_name=profile_name)
    if yolo_hit is not None:
        idx, fx, fy = yolo_hit
        return idx, (fx, fy)

    print("[定位] 铭牌与 YOLO 均未命中，自动弹出画面窗口，请用鼠标左键直接点击目标绳/梯中段...")
    pt = _pick_point_interactive(frames[0], "Click on target ROPE/LADDER segment (ESC to cancel)")
    if pt is None:
        raise RuntimeError("未识别到人物且已取消手动选点，可传 --feet X,Y 或 --pick 重试。")
    print(f"[定位] 手动选点 rope_pt=({pt[0]:.1f}, {pt[1]:.1f})")
    return 0, (pt[0], pt[1] + 110.0)


def _extract_rope_patch(
    frame: np.ndarray,
    feet: Tuple[float, float],
    search_dx: int = 35,
    patch_w: int = 16,
    patch_h: int = 40,
    core_w: int = 8,
    offset_x: int = 0,
    offset_y: int = 0,
) -> Tuple[np.ndarray, Tuple[int, int, int, int], float]:
    """在头顶安全 ROI 内搜索竖向梯度最强的绳段，生成带真 Alpha 的 BGRA 切片。"""
    h, w = frame.shape[:2]
    rx0, rx1, ry0, ry1 = head_safe_roi(feet[0], feet[1], frame.shape)
    cx_center = int(round(feet[0])) + int(offset_x)
    sx0 = max(rx0 + patch_w // 2, cx_center - int(search_dx))
    sx1 = min(rx1 - patch_w // 2, cx_center + int(search_dx))
    if sx1 <= sx0:
        sx0 = max(patch_w // 2, cx_center - 8)
        sx1 = min(w - patch_w // 2, cx_center + 8)

    # 避开头顶紧贴人物头发的底部 12px，优先取中上段干净绳体
    sy0 = max(ry0, 0)
    sy1 = max(sy0 + patch_h + 1, min(ry1 - 12, h) - patch_h)
    if sy1 <= sy0:
        sy1 = max(sy0 + 1, ry1 - patch_h)

    grad = _grad(frame).astype(np.float32)
    half_core = max(2, core_w // 2)
    half_w = patch_w // 2

    best_score = -1e9
    best_xy = (cx_center, sy0)

    for cx in range(sx0, sx1 + 1):
        # 中央 core_w 列的平均竖向梯度 vs 左右外缘的梯度
        c0, c1 = cx - half_core, cx - half_core + core_w
        l0, l1 = cx - half_w, c0
        r0, r1 = c1, cx - half_w + patch_w
        if l0 < 0 or r1 > w:
            continue
        for y in range(sy0, sy1 + 1, 2):
            y_end = y + patch_h
            if y_end > h:
                continue
            core_g = grad[y:y_end, c0:c1]
            # 绳体要求整段 40px 上下连续都有竖向边缘（用 25% 分位数防止只命中局部杂物）
            row_energy = core_g.max(axis=1)
            continuity = float(np.percentile(row_energy, 25))
            core_mean = float(core_g.mean())
            side_parts = []
            if l1 > l0:
                side_parts.append(float(grad[y:y_end, l0:l1].mean()))
            if r1 > r0:
                side_parts.append(float(grad[y:y_end, r0:r1].mean()))
            side_mean = float(np.mean(side_parts)) if side_parts else 0.0
            # 轻微偏好靠近头顶正中
            dist_pen = 0.08 * abs(cx - cx_center)
            sc = core_mean + 0.55 * continuity - 0.35 * side_mean - dist_pen
            if sc > best_score:
                best_score = sc
                best_xy = (cx, y)

    bx, by = best_xy
    by = max(0, min(h - patch_h, by + int(offset_y)))
    x0 = max(0, min(w - patch_w, bx - half_w))
    y0 = by
    crop_bgr = frame[y0 : y0 + patch_h, x0 : x0 + patch_w].copy()

    # 构造真 Alpha BGRA：中央 core_w 列不透明，两侧透明且填充中性灰 (160,160,160) 防暗边伪影
    bgra = np.zeros((patch_h, patch_w, 4), dtype=np.uint8)
    bgra[:, :, :3] = (160, 160, 160)
    bgra[:, :, 3] = 0
    m0 = max(0, (patch_w - core_w) // 2)
    m1 = min(patch_w, m0 + core_w)
    bgra[:, m0:m1, :3] = crop_bgr[:, m0:m1, :]
    bgra[:, m0:m1, 3] = 255
    return bgra, (x0, y0, x0 + patch_w, y0 + patch_h), float(best_score)


def _save_preview(
    frame: np.ndarray,
    feet: Tuple[float, float],
    box: Tuple[int, int, int, int],
    patch_bgra: np.ndarray,
    out_path: str,
) -> None:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    rx0, rx1, ry0, ry1 = head_safe_roi(feet[0], feet[1], frame.shape)
    pad = 24
    h, w = frame.shape[:2]
    vx0 = max(0, rx0 - pad)
    vx1 = min(w, rx1 + pad)
    vy0 = max(0, ry0 - pad)
    vy1 = min(h, int(feet[1]) + 20)
    vis = frame[vy0:vy1, vx0:vx1].copy()
    # 画头顶安全 ROI（黄色）和裁取框（亮绿）以及脚底点（红）
    cv2.rectangle(vis, (rx0 - vx0, ry0 - vy0), (rx1 - vx0, ry1 - vy0), (0, 220, 255), 1)
    cv2.rectangle(vis, (box[0] - vx0, box[1] - vy0), (box[2] - vx0, box[3] - vy0), (0, 255, 0), 2)
    cv2.circle(vis, (int(feet[0]) - vx0, int(feet[1]) - vy0), 4, (0, 0, 255), -1)

    # 右侧拼接 4× 放大切片预览
    scale = 4
    ph, pw = patch_bgra.shape[:2]
    zoom = cv2.resize(patch_bgra[:, :, :3], (pw * scale, ph * scale), interpolation=cv2.INTER_NEAREST)
    canvas_h = max(vis.shape[0], zoom.shape[0] + 20)
    canvas_w = vis.shape[1] + zoom.shape[1] + 24
    canvas = np.full((canvas_h, canvas_w, 3), 32, dtype=np.uint8)
    canvas[: vis.shape[0], : vis.shape[1]] = vis
    canvas[10 : 10 + zoom.shape[0], vis.shape[1] + 12 : vis.shape[1] + 12 + zoom.shape[1]] = zoom
    cv2.imwrite(out_path, canvas)


def _register_index(
    index_path: str,
    tid: str,
    rel_path: str,
    map_id: int,
    is_ladder: bool,
    width: int,
    height: int,
    frame_shape: Tuple[int, ...],
) -> None:
    with open(index_path, encoding="utf-8") as f:
        data = json.load(f)

    data.setdefault("templates", {})
    data.setdefault("maps", {})
    data.setdefault("regions", {})

    fh, fw = int(frame_shape[0]), int(frame_shape[1])
    data["templates"][tid] = {
        "path": rel_path.replace("\\", "/"),
        "is_ladder": bool(is_ladder),
        "width": int(width),
        "height": int(height),
        "source": f"uvc_{fw}x{fh}:{int(map_id)}",
    }

    reg = region_of(map_id)
    list_key = "ladders" if is_ladder else "ropes"
    if reg:
        reg_entry = data["regions"].setdefault(reg, {"ladders": [], "ropes": []})
        lst = [x for x in (reg_entry.get(list_key) or []) if x != tid]
        lst.insert(0, tid)
        reg_entry[list_key] = lst
        # 若该大类已有主模板（如 connect_rope_0_2），把 UVC 切片挂为 variant
        for other in lst[1:]:
            tpl_meta = data["templates"].get(other)
            if isinstance(tpl_meta, dict):
                v = list(tpl_meta.get("variants") or [])
                if tid not in v:
                    v.insert(0, tid)
                    tpl_meta["variants"] = v

    m_key = str(int(map_id))
    m_entry = data["maps"].setdefault(m_key, {})
    if isinstance(m_entry, dict):
        dkey = "default_ladders" if is_ladder else "default_ropes"
        dlst = [x for x in (m_entry.get(dkey) or []) if x != tid]
        dlst.insert(0, tid)
        m_entry[dkey] = dlst

    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="从 UVC 画面截取 40px 头顶绳梯视觉切片并注册到 index.json")
    p.add_argument("--config", default=os.path.join(ROOT, "config.json"))
    p.add_argument("--map", type=int, required=True, help="目标地图 ID（如 101000000）")
    p.add_argument("--is-ladder", action="store_true", help="截取梯子而非绳子（默认绳子 16x40）")
    p.add_argument("--image", default="", help="可选：从已有 UVC 截图提取，不连接采集卡")
    p.add_argument("--feet", default="", help="可选：手动指定脚底像素坐标 x,y（默认自动名牌定位）")
    p.add_argument("--search-dx", type=int, default=35, help="在脚底正上方左右搜索绳子的范围 px（默认 35）")
    p.add_argument("--offset-x", type=int, default=0, help="搜索中心水平偏移 px")
    p.add_argument("--offset-y", type=int, default=0, help="裁取框竖直微调 px")
    p.add_argument("--patch-w", type=int, default=0, help="切片宽度（默认绳 16 / 梯 32）")
    p.add_argument("--core-w", type=int, default=0, help="不透明核心宽度（默认绳 8 / 梯 24）")
    p.add_argument("--player-profile", default="", help="角色预设名（默认读 config.player_profile）")
    p.add_argument("--pick", action="store_true", help="弹窗直接鼠标点击要截取的绳/梯中段（免人物定位）")
    p.add_argument("--dry-run", action="store_true", help="仅自测与生成预览图，不写入切片和 index.json")
    # UVC 覆盖参数（与 bench_rope_grab_dual.py 保持一致）
    p.add_argument("--uvc-index", type=int, default=None)
    p.add_argument("--uvc-size", default="")
    p.add_argument("--uvc-fps", type=int, default=0)
    p.add_argument("--uvc-fourcc", default="")
    p.add_argument("--capture-crop", default="")
    p.add_argument("--uvc-output-size", default="")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    cfg = _load_cfg_json(args.config)

    if args.image:
        img = cv2.imread(args.image, cv2.IMREAD_COLOR)
        if img is None:
            print(f"[错误] 无法读取图片: {args.image}")
            return 2
        frames = [img]
    else:
        print("[UVC] 正在采集实机帧...")
        frames = _grab_uvc_frames(args, cfg, count=6)
        if not frames:
            print("[错误] UVC 采集超时，未获取到画面。")
            return 2

    best_idx, feet = _locate_feet(frames, cfg, args.feet, profile_name=args.player_profile, pick=args.pick)
    frame0 = frames[best_idx]
    patch_w = int(args.patch_w or (32 if args.is_ladder else 16))
    core_w = int(args.core_w or (24 if args.is_ladder else 8))

    patch_bgra, box, raw_sc = _extract_rope_patch(
        frame0,
        feet,
        search_dx=args.search_dx,
        patch_w=patch_w,
        patch_h=40,
        core_w=core_w,
        offset_x=args.offset_x,
        offset_y=args.offset_y,
    )
    cx = (box[0] + box[2]) / 2.0
    print(
        f"[提取] 人物脚底=({feet[0]:.1f}, {feet[1]:.1f}) | 裁取框={box} "
        f"(dx={cx - feet[0]:+.1f}px) | 梯度得分={raw_sc:.1f}"
    )

    kind = "ladder" if args.is_ladder else "rope"
    tid = f"shot_{int(args.map)}_{kind}_uvc_40"
    preview_path = os.path.join(PREVIEW_DIR, f"uvc_{kind}_slice_{int(args.map)}_preview.png")
    _save_preview(frame0, feet, box, patch_bgra, preview_path)
    print(f"[预览] 已保存可视化核对图: {preview_path}")

    # 写入临时/正式切片并用 match_head_roi 做多帧自测
    os.makedirs(IMGS_DIR, exist_ok=True)
    tmp_path = os.path.join(PREVIEW_DIR, f"_tmp_{tid}.png")
    cv2.imwrite(tmp_path, patch_bgra)
    tpl = load_template_png(tmp_path, is_ladder=args.is_ladder, map_ids=[int(args.map)])
    if tpl is None:
        print("[错误] 切片前景像素不足，加载失败。请调整站位或 --core-w。")
        return 3

    scores: List[float] = []
    dxs: List[float] = []
    for i, fr in enumerate(frames):
        hit = match_head_roi(fr, [tpl], feet, expected_x=cx, threshold=0.30, short=True)
        if hit is not None:
            sc, hcx, hdx = hit
            scores.append(sc)
            dxs.append(hdx)
            print(f"  [自测帧 {i + 1}/{len(frames)}] score={sc:.3f}  hit_x={hcx:.1f}  dx={hdx:+.1f}px")
        else:
            print(f"  [自测帧 {i + 1}/{len(frames)}] 未命中")

    try:
        os.remove(tmp_path)
    except OSError:
        pass

    if not scores or min(scores) < 0.70:
        print(
            f"[警告] 自测最低分={min(scores) if scores else 0.0:.3f} < 0.70，"
            f"请先打开预览图核对绿框是否对准纯绳段，再用 --offset-x / --offset-y 微调。"
        )
        if args.dry_run:
            return 1

    print(
        f"[自测汇总] 命中={len(scores)}/{len(frames)} | "
        f"min={min(scores):.3f} avg={sum(scores)/len(scores):.3f} max={max(scores):.3f}"
    )

    if args.dry_run:
        print("[dry-run] 未写入 assets/templates/ropes/index.json。")
        return 0

    out_png = os.path.join(IMGS_DIR, f"{tid}.png")
    cv2.imwrite(out_png, patch_bgra)
    rel_path = f"assets/templates/ropes/imgs/{tid}.png"
    _register_index(
        INDEX_PATH,
        tid=tid,
        rel_path=rel_path,
        map_id=int(args.map),
        is_ladder=args.is_ladder,
        width=patch_w,
        height=40,
        frame_shape=frame0.shape,
    )
    print(f"[完成] 已写入切片 {rel_path} 并注册到 index.json（map={args.map}, region={region_of(args.map)}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
