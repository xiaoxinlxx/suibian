r"""将本地 YOLO FP32 ONNX 模型转换为同目录 *_fp16.onnx，并可选做 CUDA 耗时基准对比。

用法示例：
  .\.venv\Scripts\python.exe tools\convert_onnx_fp16.py --map 211040000 --bench
  .\.venv\Scripts\python.exe tools\convert_onnx_fp16.py --all --bench
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
import time
from typing import List

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

cv2.setNumThreads(1)


def _fp16_path(src: str) -> str:
    base, ext = os.path.splitext(src)
    return f"{base}_fp16{ext}"


def convert_one(src: str, *, keep_io_types: bool = True, overwrite: bool = False) -> str:
    try:
        import onnx
        from onnxconverter_common import float16
    except ImportError as exc:
        raise RuntimeError(
            "缺少依赖 onnx / onnxconverter-common，请先安装：\n"
            "  .\\.venv\\Scripts\\pip.exe install onnx onnxconverter-common"
        ) from exc

    dst = _fp16_path(src)
    if os.path.isfile(dst) and os.path.getsize(dst) > 0 and not overwrite:
        print(f"[skip] 已存在：{dst}")
        return dst

    model = onnx.load(src)
    model_fp16 = float16.convert_float_to_float16(
        model,
        keep_io_types=keep_io_types,
        disable_shape_infer=False,
    )
    onnx.save(model_fp16, dst)
    mb_in = os.path.getsize(src) / (1024 * 1024)
    mb_out = os.path.getsize(dst) / (1024 * 1024)
    print(f"[ok] {src} ({mb_in:.2f} MB) -> {dst} ({mb_out:.2f} MB)")
    return dst


def bench_pair(fp32_path: str, fp16_path: str, *, runs: int = 30, warmup: int = 5) -> None:
    import onnxruntime as ort
    from src.vision.yolo_detector import _ensure_cuda_dlls

    _ensure_cuda_dlls(ort)
    providers = [
        ("CUDAExecutionProvider", {
            "cudnn_conv_algo_search": "HEURISTIC",
            "do_copy_in_default_stream": "1",
        }),
        "CPUExecutionProvider",
    ]
    dummy = np.random.randint(0, 255, (768, 1366, 3), dtype=np.uint8)
    canvas = np.full((640, 640, 3), 114, dtype=np.uint8)
    cv2.resize(dummy, (640, 360), dst=canvas[140:500, 0:640], interpolation=cv2.INTER_LINEAR)
    blob_f32 = cv2.dnn.blobFromImage(canvas, 1 / 255.0, swapRB=True, crop=False)

    def _run_sess(path: str):
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        sess = ort.InferenceSession(path, so, providers=providers)
        inp0 = sess.get_inputs()[0]
        feed = blob_f32.astype(np.float16) if "float16" in inp0.type.lower() else blob_f32
        for _ in range(warmup):
            out = sess.run(None, {inp0.name: feed})[0]
        dts = []
        for _ in range(runs):
            t0 = time.perf_counter()
            out = sess.run(None, {inp0.name: feed})[0]
            dts.append((time.perf_counter() - t0) * 1000.0)
        dts.sort()
        mean_ms = sum(dts) / len(dts)
        p95_ms = dts[max(0, int(len(dts) * 0.95) - 1)]
        return sess.get_providers()[0], mean_ms, p95_ms, np.asarray(out, dtype=np.float32)

    p32, m32, p95_32, out32 = _run_sess(fp32_path)
    p16, m16, p95_16, out16 = _run_sess(fp16_path)
    max_diff = float(np.max(np.abs(out32 - out16))) if out32.shape == out16.shape else -1.0
    print(
        f"[bench] {os.path.relpath(fp32_path, ROOT)}\n"
        f"  FP32 ({p32}): mean={m32:.2f}ms  P95={p95_32:.2f}ms\n"
        f"  FP16 ({p16}): mean={m16:.2f}ms  P95={p95_16:.2f}ms  "
        f"speedup={m32 / max(m16, 1e-6):.2f}x  max_abs_diff={max_diff:.4f}"
    )


def _collect_targets(args) -> List[str]:
    targets: List[str] = []
    if args.paths:
        targets.extend(args.paths)
    if args.map:
        p = os.path.join(ROOT, "models", str(args.map), "best.onnx")
        if os.path.isfile(p):
            targets.append(p)
        else:
            print(f"[warn] 未找到地图模型：{p}")
    if args.all:
        for pat in (
            os.path.join(ROOT, "models", "*", "best.onnx"),
            os.path.join(ROOT, "assets", "players", "*", "best.onnx"),
        ):
            for p in sorted(glob.glob(pat)):
                if not p.lower().endswith("_fp16.onnx"):
                    targets.append(p)
    # 去重保序
    seen = set()
    uniq = []
    for t in targets:
        ap = os.path.abspath(t)
        if ap not in seen and os.path.isfile(ap):
            seen.add(ap)
            uniq.append(ap)
    return uniq


def main() -> int:
    ap = argparse.ArgumentParser(description="将 YOLO FP32 ONNX 转换为同目录 FP16 ONNX")
    ap.add_argument("paths", nargs="*", help="指定一个或多个 .onnx 路径")
    ap.add_argument("--map", help="按地图 ID 转换 models/<map>/best.onnx")
    ap.add_argument("--all", action="store_true", help="转换 models/*/best.onnx 与 assets/players/*/best.onnx")
    ap.add_argument("--overwrite", action="store_true", help="覆盖已存在的 *_fp16.onnx")
    ap.add_argument("--bench", action="store_true", help="转换后在 CUDA 上做 FP32 vs FP16 耗时对比")
    ap.add_argument("--runs", type=int, default=30, help="bench 迭代次数（默认 30）")
    args = ap.parse_args()

    targets = _collect_targets(args)
    if not targets:
        ap.print_help()
        return 1

    for src in targets:
        dst = convert_one(src, keep_io_types=True, overwrite=args.overwrite)
        if args.bench:
            bench_pair(src, dst, runs=args.runs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
