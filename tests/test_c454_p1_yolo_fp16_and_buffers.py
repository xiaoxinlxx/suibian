"""C-454 P1 YOLO 前处理缓冲复用与 FP16 自动选择单测。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.vision.yolo_detector import YoloDetector


class _FakeSess:
    def __init__(self, path, so, providers=None, input_type="tensor(float)"):
        self.path = path
        self.providers_arg = providers
        self._input_type = input_type
        self.last_feed = None

    def get_providers(self):
        first = self.providers_arg[0] if self.providers_arg else "CPUExecutionProvider"
        return [first[0] if isinstance(first, tuple) else first]

    def get_inputs(self):
        return [SimpleNamespace(name="images", shape=[1, 3, 640, 640], type=self._input_type)]

    def run(self, _out, feed):
        self.last_feed = feed["images"]
        # 返回空检测 (1, 6, 8400)
        dtype = np.float16 if "float16" in self._input_type else np.float32
        return [np.zeros((1, 6, 10), dtype=dtype)]


class TestP1YoloBuffersAndFp16(unittest.TestCase):
    def test_letterbox_reuses_preallocated_canvas(self):
        det = YoloDetector.__new__(YoloDetector)
        det.imgsz = 640
        det._canvas = None
        det._canvas_key = None

        img1 = np.full((768, 1366, 3), 50, dtype=np.uint8)
        c1, r1, l1, t1 = det._letterbox(img1)
        id1 = id(c1)
        self.assertEqual(c1.shape, (640, 640, 3))
        self.assertEqual(int(c1[0, 0, 0]), 114)  # 顶部 padding 保持 114
        self.assertEqual(int(c1[320, 320, 0]), 50)

        img2 = np.full((768, 1366, 3), 200, dtype=np.uint8)
        c2, r2, l2, t2 = det._letterbox(img2)
        self.assertEqual(id(c2), id1, "相同分辨率下应复用同一块画布内存")
        self.assertEqual((r1, l1, t1), (r2, l2, t2))
        self.assertEqual(int(c2[0, 0, 0]), 114)
        self.assertEqual(int(c2[320, 320, 0]), 200)

    def test_cuda_auto_selects_fp16_sibling_while_cpu_keeps_fp32(self):
        with tempfile.TemporaryDirectory() as td:
            fp32 = os.path.join(td, "best.onnx")
            fp16 = os.path.join(td, "best_fp16.onnx")
            with open(fp32, "wb") as f:
                f.write(b"fp32")
            with open(fp16, "wb") as f:
                f.write(b"fp16")

            fake_ort = SimpleNamespace(
                SessionOptions=lambda: SimpleNamespace(
                    intra_op_num_threads=0,
                    graph_optimization_level=None,
                    add_session_config_entry=lambda *a, **k: None,
                ),
                GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL=99),
                get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
                InferenceSession=lambda p, so, providers=None: _FakeSess(
                    p, so, providers=providers, input_type="tensor(float16)"
                ),
            )
            with mock.patch.dict(sys.modules, {"onnxruntime": fake_ort}), \
                 mock.patch("src.vision.yolo_detector._ensure_cuda_dlls"):
                det_cuda = YoloDetector(fp32, device="cuda")
                self.assertEqual(det_cuda.onnx_path, fp16)
                self.assertTrue(det_cuda._input_is_fp16)

                # 验证 float16 输入自动转换且不报错
                frame = np.zeros((768, 1366, 3), dtype=np.uint8)
                mons, pls = det_cuda.detect_split(frame)
                self.assertEqual((mons, pls), ([], []))
                self.assertEqual(det_cuda.session.last_feed.dtype, np.float16)

                det_cpu = YoloDetector(fp32, device="cpu")
                self.assertEqual(det_cpu.onnx_path, fp32)


if __name__ == "__main__":
    unittest.main()
