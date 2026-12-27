"""snap_uvc_lossless.py - 从 UVC 采集卡抓取无损 PNG 或按运行时 1366x768 精裁铭牌模板。

用法：
  1. 抓一帧完整采集卡 1:1 原图到桌面：
     .venv\\Scripts\\python.exe tools\\snap_uvc_lossless.py
  2. 只裁出游戏画面但保持 1:1 像素不缩放：
     .venv\\Scripts\\python.exe tools\\snap_uvc_lossless.py --game-1to1
  3. 按 run_grind.py 运行时完全一致的管线（自动裁游戏框 + 还原 1366x768）抓图：
     .venv\\Scripts\\python.exe tools\\snap_uvc_lossless.py --runtime-1366
  4. 直接抓取 1366x768 运行时帧并两步放大精裁 player_nametag.png（含当场 PlayerLocator 自检）：
     .venv\\Scripts\\python.exe tools\\snap_uvc_lossless.py --crop-nametag
  5. 对已有 1366x768 截图重新精裁铭牌（不重新开采集卡）：
     .venv\\Scripts\\python.exe tools\\snap_uvc_lossless.py --crop-nametag --from-image C:\\path\\to\\frame.png
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from typing import Optional, Tuple

import cv2
import numpy as np

cv2.setNumThreads(1)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.net.frame_source import UvcFrameSource, detect_game_client_rect
from tools.run_grind import resolve_uvc_options


def _load_cfg_json(path: str) -> dict:
    if os.path.isfile(path):
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f) or {}
    return {}


def _save_png_lossless(path: str, img: np.ndarray) -> bool:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    ok, buf = cv2.imencode(".png", img, [cv2.IMWRITE_PNG_COMPRESSION, 0])
    if not ok:
        return False
    with open(path, "wb") as f:
        f.write(buf.tobytes())
    return True


def _read_image_cn(path: str) -> Optional[np.ndarray]:
    if not os.path.isfile(path):
        return None
    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def _interactive_crop_nametag(frame: np.ndarray, zoom: int = 4) -> Optional[Tuple[np.ndarray, Tuple[int, int, int, int]]]:
    """两步交互精裁铭牌：先粗框角色周边，再 4x 最近邻放大精框文字条。"""
    h, w = frame.shape[:2]
    print("\n[步骤 1/2] 弹出全屏 1366x768 画面：用鼠标粗框角色和铭牌附近区域，按 Enter/Space 确认（ESC 取消）。")
    win1 = "Step 1/2: Rough box around player (ENTER=OK, ESC=Cancel)"
    r1 = cv2.selectROI(win1, frame, showCrosshair=True, fromCenter=False)
    cv2.destroyWindow(win1)
    x1, y1, w1, h1 = (int(v) for v in r1)
    if w1 <= 4 or h1 <= 4:
        print("[取消] 未选择粗框区域。")
        return None

    x1 = max(0, min(w - 1, x1))
    y1 = max(0, min(h - 1, y1))
    x2 = max(x1 + 1, min(w, x1 + w1))
    y2 = max(y1 + 1, min(h, y1 + h1))
    rough = frame[y1:y2, x1:x2]

    scale = max(2, int(zoom))
    # 防止粗框太大导致放大后超出屏幕
    while scale > 2 and (rough.shape[1] * scale > 1600 or rough.shape[0] * scale > 900):
        scale -= 1
    zoomed = cv2.resize(
        rough,
        (rough.shape[1] * scale, rough.shape[0] * scale),
        interpolation=cv2.INTER_NEAREST,
    )

    print(
        f"[步骤 2/2] 已放大 {scale}x：请紧贴铭牌文字框出整条名字（建议约 65~80 x 14~20 px），"
        "按 Enter/Space 确认（ESC 取消）。"
    )
    win2 = f"Step 2/2: {scale}x Zoom tight box on nametag (ENTER=OK, ESC=Cancel)"
    r2 = cv2.selectROI(win2, zoomed, showCrosshair=True, fromCenter=False)
    cv2.destroyWindow(win2)
    zx, zy, zw, zh = (int(v) for v in r2)
    if zw <= 4 or zh <= 4:
        print("[取消] 未选择铭牌区域。")
        return None

    rx0 = x1 + int(round(zx / scale))
    ry0 = y1 + int(round(zy / scale))
    rx1 = x1 + int(round((zx + zw) / scale))
    ry1 = y1 + int(round((zy + zh) / scale))
    rx0 = max(0, min(w - 1, rx0))
    ry0 = max(0, min(h - 1, ry0))
    rx1 = max(rx0 + 1, min(w, rx1))
    ry1 = max(ry0 + 1, min(h, ry1))

    crop = frame[ry0:ry1, rx0:rx1].copy()
    return crop, (rx0, ry0, rx1 - rx0, ry1 - ry0)


def _verify_nametag_match(frame: np.ndarray, tpl_dir: str, cfg: dict) -> None:
    """用与 run_grind.py 完全相同的参数当场验证铭牌全局首帧与 prev 跟踪命中。"""
    from src.vision.player_locator import PlayerLocator

    loc = PlayerLocator(
        tpl_dir,
        hat_to_feet=float(cfg.get("player_hat_to_feet", 38.0)),
        exclusion_regions=cfg.get("recognition_exclusion_regions"),
        regions_base_size=cfg.get("client_size"),
        nametag_masked=bool(cfg.get("player_nametag_masked", True)),
        nametag_masked_thr=float(cfg.get("player_nametag_masked_thr", 0.60)),
    )
    t0 = time.perf_counter()
    res = loc.find(frame, prev=None)
    dt_global = (time.perf_counter() - t0) * 1000.0
    print(
        f"[自检-全局] matched={res.matched} | source={res.source} | "
        f"score={res.score:.3f} | anchor={res.anchor} | peaks={res.peaks} | 耗时={dt_global:.1f}ms"
    )
    if res.matched and res.anchor is not None:
        t1 = time.perf_counter()
        res_fast = loc.find(frame, prev=res.anchor, allow_global=False)
        dt_fast = (time.perf_counter() - t1) * 1000.0
        print(
            f"[自检-跟踪] matched={res_fast.matched} | source={res_fast.source} | "
            f"score={res_fast.score:.3f} | anchor={res_fast.anchor} | 耗时={dt_fast:.2f}ms"
        )
        if res_fast.matched and res_fast.score >= 0.85:
            print("[结论] 铭牌模板合格，可直接启动 fusion 模式实战验证！")
        else:
            print("[提示] 命中分数偏低，建议把人物站到纯色/干净背景处重新精裁一次。")
    else:
        print("[警告] 当场自检未命中！请检查框选是否紧贴铭牌文字，或人物是否落在屏蔽区内。")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="从 UVC 采集卡抓取无损 PNG 或精裁 1366x768 铭牌模板")
    p.add_argument("--config", default=os.path.join(ROOT, "config.json"))
    p.add_argument("--out", default="", help="输出 PNG 路径（默认保存到桌面 uvc_1to1_时间戳.png）")
    p.add_argument("--game-1to1", action="store_true", help="自动裁出游戏窗口区域，但保持 1:1 像素不做缩放")
    p.add_argument(
        "--runtime-1366",
        action="store_true",
        help="按 run_grind.py 运行时管线抓取（自动裁游戏框并缩放到 1366x768）",
    )
    p.add_argument(
        "--crop-nametag",
        action="store_true",
        help="抓取运行时 1366x768 帧并两步放大精裁 player_nametag.png，保存后当场跑 PlayerLocator 自检",
    )
    p.add_argument("--profile", default="", help="角色模板目录名（默认读取 config.json 的 player_profile）")
    p.add_argument("--from-image", default="", help="配合 --crop-nametag 使用：直接从已有 1366x768 图片精裁")
    p.add_argument("--zoom", type=int, default=4, help="--crop-nametag 第二步放大倍数（默认 4）")
    p.add_argument("--uvc-index", type=int, default=None)
    p.add_argument("--uvc-size", default="")
    p.add_argument("--uvc-fps", type=int, default=0)
    p.add_argument("--uvc-fourcc", default="", help="覆盖采集卡像素格式（如 YUY2 / NV12 / MJPG）")
    p.add_argument("--capture-crop", default="")
    p.add_argument("--uvc-output-size", default="")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    cfg = _load_cfg_json(args.config)
    use_runtime_1366 = bool(args.runtime_1366 or args.crop_nametag)

    frame = None
    raw_w = raw_h = 0

    if args.from_image:
        frame = _read_image_cn(args.from_image)
        if frame is None or frame.size == 0:
            print(f"[错误] 无法读取图片：{args.from_image}")
            return 2
        raw_h, raw_w = frame.shape[:2]
        print(f"[加载] 本地图片 {args.from_image} ({raw_w}x{raw_h})")
    else:
        uvc_opts = resolve_uvc_options(args, cfg)
        if use_runtime_1366:
            client_sz = cfg.get("client_size") or [1366, 768]
            default_out = (int(client_sz[0]), int(client_sz[1]))
            out_sz = uvc_opts["output_size"] or default_out
            src = UvcFrameSource(
                device_index=uvc_opts["device_index"],
                width=uvc_opts["width"],
                height=uvc_opts["height"],
                fps=uvc_opts["fps"],
                fourcc=uvc_opts["fourcc"],
                crop=uvc_opts["crop"],
                output_size=out_sz,
                auto_crop=uvc_opts["auto_crop"],
                buffersize=uvc_opts["buffersize"],
                reconnect_sec=uvc_opts["reconnect_sec"],
                stale_sec=uvc_opts["stale_sec"],
                log=print,
            ).start()
        else:
            src = UvcFrameSource(
                device_index=uvc_opts["device_index"],
                width=uvc_opts["width"],
                height=uvc_opts["height"],
                fps=uvc_opts["fps"],
                fourcc=uvc_opts["fourcc"],
                crop=None,
                output_size=None,
                auto_crop=False,
                buffersize=uvc_opts["buffersize"],
                reconnect_sec=uvc_opts["reconnect_sec"],
                stale_sec=uvc_opts["stale_sec"],
                log=print,
            ).start()

        try:
            frame = src.read_wait(timeout=8.0)
            # 跳过前几帧缓冲，取稳定最新帧
            for _ in range(5):
                time.sleep(0.06)
                f = src.read()
                if f is not None and f.size > 0:
                    frame = f
            if frame is not None:
                frame = frame.copy()
        finally:
            src.close()

        if frame is None or frame.size == 0:
            print("[错误] UVC 采集超时，未获取到画面（请确认挂机程序已先停止，采集卡未被占用）。")
            return 2

        raw_h, raw_w = frame.shape[:2]
        if args.game_1to1 and not use_runtime_1366:
            rect = detect_game_client_rect(frame)
            if rect is not None:
                x0, y0, x1, y1 = rect
                frame = frame[y0:y1, x0:x1].copy()
                print(f"[裁剪] 1:1 游戏框 ({x0}, {y0}, {x1}, {y1}) -> {frame.shape[1]}x{frame.shape[0]}")
            else:
                print("[提示] 未检测到游戏框，保留完整原始帧。")

    if args.crop_nametag:
        profile = (args.profile or str(cfg.get("player_profile") or "龙港守法市民")).strip()
        tpl_dir = os.path.join(ROOT, "assets", "players", profile)
        if not os.path.isdir(tpl_dir):
            os.makedirs(tpl_dir, exist_ok=True)

        if args.out:
            if _save_png_lossless(args.out, frame):
                print(f"[留档] 运行时整帧已保存：{args.out}")

        res = _interactive_crop_nametag(frame, zoom=args.zoom)
        if res is None:
            return 1
        crop, (rx, ry, rw, rh) = res
        print(f"[精裁] 铭牌位置=({rx}, {ry}) | 尺寸={rw}x{rh} px")
        if rh > 28 or rw > 130 or rw < 20 or rh < 8:
            print("[提示] 常见 1366x768 铭牌尺寸约 65~80 x 14~20 px，当前尺寸偏异常，如自检偏低可重裁。")

        nt_path = os.path.join(tpl_dir, "player_nametag.png")
        if os.path.isfile(nt_path):
            bak_path = nt_path + ".bak"
            shutil.copy2(nt_path, bak_path)
            print(f"[备份] 旧模板已备份至：{bak_path}")

        if not _save_png_lossless(nt_path, crop):
            print("[错误] 铭牌 PNG 写入失败。")
            return 3
        print(f"[保存] 新铭牌已写入：{nt_path} ({rw}x{rh}, BGR)")

        shared_nt = os.path.join(ROOT, "assets", "templates", "player_nametag.png")
        if os.path.isfile(shared_nt):
            _save_png_lossless(shared_nt, crop)
            print(f"[同步] 已同步更新：{shared_nt}")

        _verify_nametag_match(frame, tpl_dir, cfg)
        return 0

    if args.out:
        out_path = args.out
    else:
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        ts = time.strftime("%Y%m%d_%H%M%S")
        suffix = "runtime_1366" if use_runtime_1366 else ("game_1to1" if args.game_1to1 else "raw_1to1")
        out_path = os.path.join(desktop, f"uvc_{suffix}_{ts}.png")

    if not _save_png_lossless(out_path, frame):
        print("[错误] PNG 编码失败。")
        return 3

    h, w = frame.shape[:2]
    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"[完成] 原始帧={raw_w}x{raw_h} | 保存尺寸={w}x{h} | 大小={size_mb:.2f} MB")
    print(f"[路径] {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
