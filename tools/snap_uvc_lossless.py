"""snap_uvc_lossless.py - 从 UVC 采集卡抓取一帧 1:1 无损原始 PNG 到桌面。

默认关闭裁剪与缩放（crop=None, output_size=None, auto_crop=False），
以无压缩 PNG（compression=0）保存到当前用户桌面。

用法：
  1. 抓一帧完整采集卡 1:1 原图到桌面：
     .venv\\Scripts\\python.exe tools\\snap_uvc_lossless.py
  2. 只裁出游戏画面但保持 1:1 像素不缩放：
     .venv\\Scripts\\python.exe tools\\snap_uvc_lossless.py --game-1to1
  3. 指定输出路径或尝试无压缩像素格式（如 YUY2）：
     .venv\\Scripts\\python.exe tools\\snap_uvc_lossless.py --fourcc YUY2 --out C:\\Users\\admin\\Desktop\\uvc_1to1.png
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import cv2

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


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="从 UVC 采集卡抓取一帧 1:1 无损 PNG 到桌面")
    p.add_argument("--config", default=os.path.join(ROOT, "config.json"))
    p.add_argument("--out", default="", help="输出 PNG 路径（默认保存到桌面 uvc_1to1_时间戳.png）")
    p.add_argument("--game-1to1", action="store_true", help="自动裁出游戏窗口区域，但保持 1:1 像素不做缩放")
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
    uvc_opts = resolve_uvc_options(args, cfg)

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

    frame = None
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
        print("[错误] UVC 采集超时，未获取到画面。")
        return 2

    raw_h, raw_w = frame.shape[:2]
    if args.game_1to1:
        rect = detect_game_client_rect(frame)
        if rect is not None:
            x0, y0, x1, y1 = rect
            frame = frame[y0:y1, x0:x1].copy()
            print(f"[裁剪] 1:1 游戏框 ({x0}, {y0}, {x1}, {y1}) -> {frame.shape[1]}x{frame.shape[0]}")
        else:
            print("[提示] 未检测到游戏框，保留完整原始帧。")

    if args.out:
        out_path = args.out
    else:
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        ts = time.strftime("%Y%m%d_%H%M%S")
        suffix = "game_1to1" if args.game_1to1 else "raw_1to1"
        out_path = os.path.join(desktop, f"uvc_{suffix}_{ts}.png")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    # 兼容中文路径并写入无压缩无损 PNG
    ok, buf = cv2.imencode(".png", frame, [cv2.IMWRITE_PNG_COMPRESSION, 0])
    if not ok:
        print("[错误] PNG 编码失败。")
        return 3
    with open(out_path, "wb") as f:
        f.write(buf.tobytes())

    h, w = frame.shape[:2]
    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"[完成] 原始帧={raw_w}x{raw_h} | 保存尺寸={w}x{h} | 大小={size_mb:.2f} MB")
    print(f"[路径] {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
