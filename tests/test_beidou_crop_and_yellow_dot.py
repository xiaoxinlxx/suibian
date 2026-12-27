"""tests/test_beidou_crop_and_yellow_dot.py - 北斗自动裁框与 UVC MJPG 黄点检测单元测试"""
from __future__ import annotations

import os
import unittest

import cv2
import numpy as np

from src.net.frame_source import detect_game_client_rect
from src.vision.tracker import MinimapTracker


class TestBeiDouCropAndYellowDot(unittest.TestCase):
    def test_detect_beidou_classic_bottom_bar_synthetic(self) -> None:
        """合成经典北斗窗口（无绿色拍卖按钮，只有红商城 + 蓝按钮组 + 白标题栏）。"""
        frame = np.full((1080, 1920, 3), (40, 50, 60), dtype=np.uint8)
        x0, y_tb, w, h_tb, h_client = 348, 80, 1229, 24, 768
        y_top = y_tb + h_tb
        y_bot = y_top + h_client
        # 白色标题栏
        frame[y_tb:y_top, x0:x0 + w] = (248, 248, 248)
        # 游戏客户区底色
        frame[y_top:y_bot, x0:x0 + w] = (120, 160, 180)
        # 左下深灰状态栏
        bar_y0 = y_bot - 36
        frame[bar_y0:y_bot, x0:x0 + 620] = (65, 65, 65)
        # 右侧红(商城)按钮（在蓝按钮组左侧）
        frame[bar_y0 + 2:y_bot - 4, x0 + 560:x0 + 615] = (30, 35, 220)
        # 蓝色按钮组（帮助/目录/界面）
        frame[bar_y0 + 2:y_bot - 4, x0 + 625:x0 + 780] = (210, 130, 20)
        # 模拟右侧快捷栏（深灰框）盖住底栏最右侧
        frame[bar_y0 - 26:y_bot, x0 + 785:x0 + 1140] = (72, 72, 72)

        rect = detect_game_client_rect(frame)
        self.assertIsNotNone(rect)
        rx, ry, rw, rh = rect
        self.assertLessEqual(abs(rx - x0), 4, f"x mismatch: {rect}")
        self.assertLessEqual(abs(ry - y_top), 4, f"y mismatch: {rect}")
        self.assertLessEqual(abs(rw - w), 6, f"w mismatch: {rect}")
        self.assertLessEqual(abs(rh - h_client), 6, f"h mismatch: {rect}")

    def test_uvc_mjpg_diamond_yellow_dot_detected_and_decoys_rejected(self) -> None:
        """UVC MJPG 压缩后的北斗菱形黄点应检出，暗黄屋顶与 2x3 感叹号应被拒收。"""
        frame = np.full((360, 450, 3), (35, 35, 40), dtype=np.uint8)
        bx, by, bw, bh = 7, 72, 209, 128
        inner = frame[by:by + bh, bx:bx + bw]
        inner[:] = (90, 95, 100)

        # 诱饵 1：暗黄屋顶 (5x3, H=26, S=170, V=200)
        roof_bgr = cv2.cvtColor(np.uint8([[[26, 170, 200]]]), cv2.COLOR_HSV2BGR)[0, 0]
        inner[49:52, 137:142] = roof_bgr

        # 诱饵 2：2x3 亮黄感叹号 (H=30, S=160, V=245)
        bang_bgr = cv2.cvtColor(np.uint8([[[30, 160, 245]]]), cv2.COLOR_HSV2BGR)[0, 0]
        inner[80:83, 62:64] = bang_bgr

        # 真黄点：7x6 菱形（H=31, 核心 S=187 V=255，边缘抗锯齿 S=155 V=240）
        dot_core = cv2.cvtColor(np.uint8([[[31, 187, 255]]]), cv2.COLOR_HSV2BGR)[0, 0]
        dot_edge = cv2.cvtColor(np.uint8([[[31, 155, 240]]]), cv2.COLOR_HSV2BGR)[0, 0]
        # 注入较大 B 通道波动，确保走的是 uvc_mjpg_dot 而非 uniform_capture / antialiased_dot
        dot_edge_noisy = np.array([min(255, int(dot_edge[0]) + 75), int(dot_edge[1]), int(dot_edge[2])], dtype=np.uint8)
        diamond = np.array([
            [0, 0, 2, 1, 2, 0, 0],
            [0, 2, 1, 1, 1, 2, 0],
            [2, 1, 1, 1, 1, 1, 2],
            [2, 1, 1, 1, 1, 1, 2],
            [0, 2, 1, 1, 1, 2, 0],
            [0, 0, 2, 1, 2, 0, 0],
        ], dtype=np.uint8)
        dy0, dx0 = 96, 179
        for r in range(diamond.shape[0]):
            for c in range(diamond.shape[1]):
                if diamond[r, c] == 1:
                    inner[dy0 + r, dx0 + c] = dot_core
                elif diamond[r, c] == 2:
                    inner[dy0 + r, dx0 + c] = dot_edge_noisy

        tr = MinimapTracker()
        tr.set_manual_inner_box((bx, by, bw, bh))
        res = tr.detect(frame)
        self.assertTrue(res.is_detected)
        self.assertIsNotNone(res.subpixel_pos)
        self.assertAlmostEqual(res.subpixel_pos[0], dx0 + 3.0, delta=1.5)
        self.assertAlmostEqual(res.subpixel_pos[1], dy0 + 2.5, delta=1.5)

    def test_uvc_mjpg_decoys_alone_are_rejected(self) -> None:
        """只有暗黄屋顶和 2x3 感叹号时，不应误报黄点。"""
        frame = np.full((360, 450, 3), (35, 35, 40), dtype=np.uint8)
        bx, by, bw, bh = 7, 72, 209, 128
        inner = frame[by:by + bh, bx:bx + bw]
        inner[:] = (90, 95, 100)
        roof_bgr = cv2.cvtColor(np.uint8([[[26, 170, 200]]]), cv2.COLOR_HSV2BGR)[0, 0]
        inner[49:52, 137:142] = roof_bgr
        bang_bgr = cv2.cvtColor(np.uint8([[[30, 160, 245]]]), cv2.COLOR_HSV2BGR)[0, 0]
        inner[80:83, 62:64] = bang_bgr

        tr = MinimapTracker()
        tr.set_manual_inner_box((bx, by, bw, bh))
        res = tr.detect(frame)
        self.assertFalse(res.is_detected)

    def test_template_tracking_rejects_dark_brown_tile_cosine_match(self) -> None:
        """TM_CCORR_NORMED 方向余弦不能把同色相的暗棕地砖误认成亮黄点。"""
        frame = np.full((360, 450, 3), (35, 35, 40), dtype=np.uint8)
        bx, by, bw, bh = 7, 72, 209, 128
        inner = frame[by:by + bh, bx:bx + bw]
        inner[:] = (20, 67, 69)  # 暗棕地砖（同 Hue、低 V≈69）

        # 第 1 帧在 (80, 80) 放真实 6x6 亮黄点建模板
        dot_bgr = cv2.cvtColor(np.uint8([[[31, 200, 250]]]), cv2.COLOR_HSV2BGR)[0, 0]
        inner[77:83, 77:83] = dot_bgr
        tr = MinimapTracker()
        tr.set_manual_inner_box((bx, by, bw, bh))
        r1 = tr.detect(frame)
        self.assertTrue(r1.is_detected)

        # 第 2 帧移走黄点，只留下暗棕地砖 → 绝不能锁死在暗砖上
        inner[77:83, 77:83] = (20, 67, 69)
        r2 = tr.detect(frame)
        self.assertFalse(r2.is_detected)

    def test_portal_overlaid_yellow_dot_detected_and_grass_rejected(self) -> None:
        """黄点叠在蓝色传送门图标上（H 延伸到 41）应通过回退扫描检出，绿草条应被拒收。"""
        frame = np.full((360, 450, 3), (35, 35, 40), dtype=np.uint8)
        bx, by, bw, bh = 7, 72, 213, 79
        inner = frame[by:by + bh, bx:bx + bw]
        inner[:] = (40, 45, 50)

        # 绿草条诱饵 (7x1, H=44, S=129, V=191)
        grass = cv2.cvtColor(np.uint8([[[44, 129, 191]]]), cv2.COLOR_HSV2BGR)[0, 0]
        inner[58:59, 17:24] = grass

        # 先验证只有绿草条时不误报
        tr = MinimapTracker()
        tr.set_manual_inner_box((bx, by, bw, bh))
        self.assertFalse(tr.detect(frame).is_detected)

        # 叠加蓝门黄点 (5x6, 核心 H=34 S=162 V=252, 青黄边 H=40 S=155 V=242)
        core = cv2.cvtColor(np.uint8([[[34, 162, 252]]]), cv2.COLOR_HSV2BGR)[0, 0]
        edge = cv2.cvtColor(np.uint8([[[40, 155, 242]]]), cv2.COLOR_HSV2BGR)[0, 0]
        blob = np.array([
            [0, 2, 1, 2, 0],
            [2, 1, 1, 1, 2],
            [2, 1, 1, 1, 2],
            [2, 1, 1, 1, 2],
            [2, 1, 1, 1, 2],
            [0, 2, 1, 2, 0],
        ], dtype=np.uint8)
        for r in range(6):
            for c in range(5):
                if blob[r, c] == 1:
                    inner[33 + r, 197 + c] = core
                elif blob[r, c] == 2:
                    inner[33 + r, 197 + c] = edge
        res = tr.detect(frame)
        self.assertTrue(res.is_detected)
        self.assertAlmostEqual(res.subpixel_pos[0], 199.0, delta=1.0)
        self.assertAlmostEqual(res.subpixel_pos[1], 35.5, delta=1.0)

    def test_find_canvas_backed_inner_box_snaps_clipped_full_thumb(self) -> None:
        """完整画布轮廓若被裁掉 1px（7,72,245,100），应依据 match_loc=(1,0) 吸附回 (6,72,246,100)。"""
        from unittest.mock import patch

        rng = np.random.default_rng(7)
        canvas = rng.integers(30, 220, size=(100, 246), dtype=np.uint8)
        roi = np.zeros((260, 320, 3), dtype=np.uint8)
        roi[72:172, 6:252] = np.repeat(canvas[:, :, None], 3, axis=2)

        # 构造一个被裁掉左侧 1px 的轮廓 (7, 72, 245, 100)
        clipped_cnt = np.array([[[7, 72]], [[251, 72]], [[251, 171]], [[7, 171]]], dtype=np.int32)
        tr = MinimapTracker()
        tr.set_expected_canvas_image(canvas, identity=104010002)
        # 跳过 _find_full_canvas_box 直测 _find_canvas_backed_inner_box 的 match_loc 吸附路径
        with (
            patch.object(tr, "_find_full_canvas_box", return_value=None),
            patch.object(tr, "_refine_minimap_inner_box", return_value=(7, 72, 245, 100)),
        ):
            box = tr._find_canvas_backed_inner_box(roi, [clipped_cnt])
        self.assertEqual(box, (6, 72, 246, 100))

    def test_pale_yellow_roof_rejected_and_real_dot_selected(self) -> None:
        """104030000 静态淡黄屋顶 (H=24, S=118, V=196, 6x5) 单独存在必须拒收，与真黄点共存只命真黄点。"""
        frame = np.full((360, 450, 3), (35, 35, 40), dtype=np.uint8)
        bx, by, bw, bh = 7, 73, 222, 132
        inner = frame[by:by + bh, bx:bx + bw]
        inner[:] = (90, 95, 100)

        pale_roof = cv2.cvtColor(np.uint8([[[24, 118, 196]]]), cv2.COLOR_HSV2BGR)[0, 0]
        inner[14:19, 145:151] = pale_roof

        tr = MinimapTracker()
        tr.set_manual_inner_box((bx, by, bw, bh))
        res_only_roof = tr.detect(frame)
        self.assertFalse(res_only_roof.is_detected)

        real_dot = cv2.cvtColor(np.uint8([[[33, 184, 241]]]), cv2.COLOR_HSV2BGR)[0, 0]
        inner[109:115, 100:106] = real_dot
        res_both = tr.detect(frame)
        self.assertTrue(res_both.is_detected)
        self.assertAlmostEqual(res_both.subpixel_pos[0], 102.5, delta=1.5)
        self.assertAlmostEqual(res_both.subpixel_pos[1], 111.5, delta=1.5)

        tr.reset_yellow_template()
        self.assertIsNone(tr._yellow_dot_template)
        self.assertEqual(len(tr.position_history), 0)

    def test_exclude_dot_skips_frozen_decoy_and_picks_real_dot(self) -> None:
        """黑名单排除静止假点后，下一帧必须立刻切到另一真实亮黄点。"""
        frame = np.full((360, 450, 3), (35, 35, 40), dtype=np.uint8)
        bx, by, bw, bh = 7, 72, 209, 86
        inner = frame[by:by + bh, bx:bx + bw]
        inner[:] = (80, 85, 90)
        decoy = cv2.cvtColor(np.uint8([[[34, 210, 250]]]), cv2.COLOR_HSV2BGR)[0, 0]
        real = cv2.cvtColor(np.uint8([[[32, 185, 253]]]), cv2.COLOR_HSV2BGR)[0, 0]
        inner[53:59, 122:128] = decoy
        inner[63:69, 120:126] = real
        tr = MinimapTracker()
        tr.set_manual_inner_box((bx, by, bw, bh))
        r1 = tr.detect(frame)
        self.assertTrue(r1.is_detected)
        dx, dy = r1.subpixel_pos
        tr.exclude_dot(dx, dy, ttl_sec=30.0, radius=5.0)
        r2 = tr.detect(frame)
        self.assertTrue(r2.is_detected)
        dist = ((r2.subpixel_pos[0] - dx) ** 2 + (r2.subpixel_pos[1] - dy) ** 2) ** 0.5
        self.assertGreater(dist, 5.0)

    def test_scrolled_minimap_sobel_fallback_tracks_vertical_scroll(self) -> None:
        """半透明scrolled小地图灰度NCC低迷时，Sobel梯度回退应准确跟踪竖向卷轴偏移不冻结。"""
        from types import SimpleNamespace
        from src.vision.minimap_locator import MODE_SCROLLED, MinimapLocator

        rng = np.random.default_rng(7)
        # 构造带清晰纹理的 160x180 滚动小地图画布
        canv = np.full((160, 180), 40, dtype=np.uint8)
        for y in range(10, 150, 22):
            cv2.line(canv, (10, y), (170, y), 185, 2)
        for x in range(14, 170, 28):
            cv2.line(canv, (x, 12), (x, 148), 160, 2)
        canv = np.clip(canv.astype(np.int16) + rng.integers(-12, 13, size=canv.shape), 0, 255).astype(np.uint8)
        ok, buf = cv2.imencode(".png", canv)
        self.assertTrue(ok)
        import base64
        b64 = base64.b64encode(buf.tobytes()).decode("ascii")

        node = SimpleNamespace(
            id=1, x_min=-900.0, x_max=900.0, y=500.0, center_x=0.0,
            surface_y_at=lambda _x: 500.0,
        )
        graph = SimpleNamespace(
            map_id=999001,
            nodes={1: node},
            edges={},
            ladder_ropes={},
            minimap_meta={"canvas": b64, "width": 1800, "height": 1600, "centerX": 900, "centerY": 800, "mag": 4},
            get_minimap_canvas_gray=lambda: canv,
            get_minimap_canvas_size=lambda: (180.0, 160.0),
            minimap_norm_to_world=lambda nx, ny: (nx * 1800.0 - 900.0, ny * 1600.0 - 800.0),
        )
        loc = MinimapLocator(graph, pad_px=12, min_score=0.55, map_id=999001)
        loc.minimap_mode = MODE_SCROLLED

        def _make_frame(ox: int, oy: int, bh: int = 96, bw: int = 160):
            crop = canv[oy:oy + bh, ox:ox + bw].astype(np.float32)
            # 叠加强低频暗/亮渐变模拟半透明森林底色（压低灰度 NCC，保留边缘梯度）
            ramp = np.linspace(-110.0, 110.0, bh, dtype=np.float32)[:, None]
            tinted = np.clip(crop * 0.45 + 100.0 + ramp, 0, 255).astype(np.uint8)
            frame = np.zeros((300, 400, 3), dtype=np.uint8)
            frame[20:20 + bh, 10:10 + bw] = np.repeat(tinted[:, :, None], 3, axis=2)
            return frame

        # 先在 oy=40 建立先验，再竖向滚动到 oy=42（<= VY_JUMP_MAX=3），验证 Sobel 快路径正确跟随
        loc._last_offset = (10.0, 40.0)
        loc._last_scale = 1.0
        f2 = _make_frame(10, 42)
        tr_res = SimpleNamespace(
            is_detected=True,
            inner_box=(10, 20, 160, 96),
            subpixel_pos=(80.0, 48.0),
            pixel_pos=(80, 48),
        )
        # 验证原始灰度 NCC 确已跌破 fast_min_score_scrolled
        view = cv2.cvtColor(f2[20:116, 10:170], cv2.COLOR_BGR2GRAY)
        _, g_score, _, _ = cv2.minMaxLoc(cv2.matchTemplate(canv[42:138, 10:170], view, cv2.TM_CCOEFF_NORMED))
        self.assertLess(g_score, 0.55)
        r = loc.locate(f2, tr_res)
        self.assertIsNotNone(r)
        self.assertTrue(r.matched)
        self.assertGreater(getattr(loc, "sobel_hits", 0), 0)
        self.assertAlmostEqual(r.offset[1], 42.0, delta=1.5)

    def test_narrow_centered_minimap_detected_and_cached(self) -> None:
        """窄小地图（56x74）居中绘入浅蓝留白外框（148x74）时应稳定检出居中画布与黄点。"""
        rng = np.random.default_rng(11)
        canv = np.full((74, 56), 35, dtype=np.uint8)
        canv[55:68, 6:50] = 95
        canv[14:22, 18:38] = 140
        canv = np.clip(canv.astype(np.int16) + rng.integers(-6, 7, size=canv.shape), 0, 255).astype(np.uint8)
        frame = np.full((300, 400, 3), (200, 190, 175), dtype=np.uint8)
        # 浅蓝留白小地图窗 (7, 72, 148, 74) + 深灰矩形边框
        cv2.rectangle(frame, (6, 71), (155, 146), (120, 120, 120), 1)
        frame[72:146, 7:155] = (232, 212, 186)
        # 56x74 真实画布居中在 x=53..109
        frame[72:146, 53:109] = np.repeat(canv[:, :, None], 3, axis=2)
        dot_bgr = cv2.cvtColor(np.uint8([[[31, 200, 250]]]), cv2.COLOR_HSV2BGR)[0, 0]
        frame[72 + 48:72 + 54, 53 + 24:53 + 30] = dot_bgr

        tr = MinimapTracker()
        tr.set_expected_canvas_image(canv, identity=100000006)
        r1 = tr.detect(frame)
        r2 = tr.detect(frame)
        self.assertIsNotNone(r1.inner_box)
        self.assertEqual(r1.inner_box, (53, 72, 56, 74))
        self.assertEqual(r2.inner_box, (53, 72, 56, 74))
        self.assertTrue(r2.is_detected)
        self.assertAlmostEqual(r2.subpixel_pos[0], 26.5, delta=1.5)
        self.assertAlmostEqual(r2.subpixel_pos[1], 50.5, delta=1.5)

    def test_exact_white_border_box_fallback_on_translucent_dark_map(self) -> None:
        """半透明暗底地图叠加亮绿背景导致灰度 NCC 低时，白框精确尺寸+Sobel 兜底应检出内框。"""
        cw, ch = 120, 79
        canv = np.zeros((ch, cw), dtype=np.uint8)
        # 多层亮灰平台与梯绳结构（产生强 Sobel 边缘）
        canv[20:24, 10:110] = 220
        canv[45:49, 15:95] = 210
        canv[66:70, 5:115] = 230
        canv[22:68, 52:55] = 195
        canv[47:68, 84:87] = 195

        roi = np.zeros((220, 300, 3), dtype=np.uint8)
        x0, y0 = 7, 72
        # 模拟亮绿沼泽背景透穿 + 平台线叠加，使灰度相关性降低而结构 Sobel 边缘仍清晰
        rng = np.random.default_rng(7)
        bg = np.zeros((ch, cw, 3), dtype=np.uint8)
        bg[:, :, 1] = np.clip(110 + rng.integers(0, 80, size=(ch, cw)), 0, 255)
        bg[:, :, 0] = rng.integers(20, 55, size=(ch, cw))
        bg[:, :, 2] = rng.integers(10, 45, size=(ch, cw))
        # 加斜向大块亮度渐变，进一步拉低整图灰度 NCC 但不抹掉水平平台边缘
        grad = np.linspace(0, 120, cw, dtype=np.float32)[None, :]
        bg[:, :, 1] = np.clip(bg[:, :, 1].astype(np.float32) * 0.5 + grad, 0, 255).astype(np.uint8)
        blended = np.clip(bg.astype(np.float32) * 0.72 + canv[:, :, None].astype(np.float32) * 0.55, 0, 255).astype(np.uint8)
        roi[y0:y0 + ch, x0:x0 + cw] = blended
        cv2.rectangle(roi, (x0 - 1, y0 - 1), (x0 + cw, y0 + ch), (245, 245, 245), 1)

        tr = MinimapTracker()
        tr.set_expected_canvas_image(canv, identity=107000100)
        # 构造与内框尺寸精确一致的轮廓，直接验证 _find_exact_white_border_box
        cnt = np.array(
            [[[x0, y0]], [[x0 + cw - 1, y0]], [[x0 + cw - 1, y0 + ch - 1]], [[x0, y0 + ch - 1]]],
            dtype=np.int32,
        )
        box = tr._find_exact_white_border_box(roi, [cnt], cw, ch)
        self.assertIsNotNone(box)
        self.assertAlmostEqual(box[0], x0, delta=2)
        self.assertAlmostEqual(box[1], y0, delta=2)
        self.assertEqual((box[2], box[3]), (cw, ch))

    def test_bright_bottom_edge_prefers_inset_full_canvas_over_overtrimmed_box(self) -> None:
        """C-427：亮底边导致 _refine_minimap_inner_box 高度误裁 >8px 时，应选回高置信 1px 内缩全框。"""
        cw, ch = 160, 112
        rng = np.random.default_rng(42)
        canv = np.clip(rng.integers(25, 195, size=(ch, cw), dtype=np.int16), 0, 255).astype(np.uint8)
        # 底端 26px 模拟亮砂岩地板，诱使 _refine_pure_dark_client_rect 向上剥掉
        canv[ch - 26:ch, :] = 215
        canv[ch - 18:ch - 12, 10:150:14] = 175

        roi = np.full((240, 260, 3), 120, dtype=np.uint8)
        x0, y0 = 7, 72
        roi[y0:y0 + ch, x0:x0 + cw] = np.repeat(canv[:, :, None], 3, axis=2)
        cv2.rectangle(roi, (x0 - 1, y0 - 1), (x0 + cw, y0 + ch), (245, 245, 245), 1)

        tr = MinimapTracker()
        tr.set_expected_canvas_image(canv, identity=102000000)
        raw_box = (x0 - 1, y0 - 1, cw + 2, ch + 2)
        orig_refine = tr._refine_minimap_inner_box
        tr._refine_minimap_inner_box = lambda _r, _b: (x0, y0 + 1, cw, ch - 26)
        try:
            box = tr._find_canvas_backed_inner_box(
                roi,
                [np.array([[[raw_box[0], raw_box[1]]], [[raw_box[0] + raw_box[2] - 1, raw_box[1]]],
                           [[raw_box[0] + raw_box[2] - 1, raw_box[1] + raw_box[3] - 1]],
                           [[raw_box[0], raw_box[1] + raw_box[3] - 1]]], dtype=np.int32)],
            )
        finally:
            tr._refine_minimap_inner_box = orig_refine
        self.assertEqual(box, (x0, y0, cw, ch))


if __name__ == "__main__":
    unittest.main()
