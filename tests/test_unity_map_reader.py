"""怀旧服（Unity 客户端）WZJS 地图解析的回归测试。

夹具 `tests/fixtures/wzjs/*.wzjson` 是从
`D:/MXD/冒险岛online/mxdclassic/.../aa/w/json_573635e1….bundle` 里
`obj.get_raw_data()` 原样 dump 出来的，不再现场读 640MB bundle，
保证测试可离线跑。

参照值来自 `assets/maps_offline.json` 里由测试客户端（散装 img）导出的同族地图。

已知偏差（2026-12-06 实测确认，非解析缺陷）：
- `211040000`：foothold(170) 与 portal(7) 与测试客户端 **逐条一致**，这是「格式理解正确」的硬证据。
- `104040000`：foothold 181 条**集合一致**（记录顺序 ≠ WZ id 顺序，故比集合）；
  portal 18 条但**条目不同**——两端是同一张图的不同版本（几何未变、出生点被服务器改过）。
  验证依据：测试客户端 ref 的坐标如 `(-83,118)`、`(-77,-526)` 在整个 WZJS 文件里
  `raw.find()` 均不存在，且 `(-322,215)`/`(1625,216)` 两条带真实 tm 的门两端完全一致。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.vision.unity_map_reader import (  # noqa: E402
    WzjsReadError,
    _to_map_dict,
    parse_wzjs,
)

FIXTURES = os.path.join(PROJECT_ROOT, "tests", "fixtures", "wzjs")
OFFLINE = os.path.join(PROJECT_ROOT, "assets", "maps_offline.json")


def _load_raw(map_id: int) -> bytes:
    path = os.path.join(FIXTURES, f"{map_id}.wzjson")
    with open(path, "rb") as fh:
        return fh.read()


def _offline(map_id: int) -> dict:
    with open(OFFLINE, encoding="utf-8") as fh:
        return json.load(fh)[str(map_id)]


class ParseBasicTest(unittest.TestCase):
    def test_magic_and_counts(self):
        parsed = parse_wzjs(_load_raw(104040000))
        self.assertEqual(parsed["version"], 5)
        self.assertEqual(parsed["node_count"], 5163)
        self.assertGreater(parsed["name_count"], 300)
        for key in ("foothold", "portal", "ladderRope", "miniMap"):
            self.assertIn(key, parsed["roots"], f"顶层节点缺失：{key}")

    def test_not_a_map_raises(self):
        with self.assertRaises(WzjsReadError):
            parse_wzjs(b"\x00" * 400)

    def test_holloween_is_obj_not_map(self):
        """holloween 是 obj 文件而不是地图，不应解析出 foothold 块。"""
        raw = _load_raw(910340601)
        parsed = parse_wzjs(raw)
        self.assertNotIn("foothold", parsed["roots"])
        self.assertEqual(parsed["footholds"], [])


class FootholdRegressionTest(unittest.TestCase):
    """104040000：怀旧服与测试客户端 181 条逐条一致。"""

    @classmethod
    def setUpClass(cls):
        cls.parsed = parse_wzjs(_load_raw(104040000))
        cls.map = _to_map_dict(cls.parsed, 104040000, "fixture")
        cls.ref = _offline(104040000)

    def test_count(self):
        self.assertEqual(len(self.map["footholds"]), len(self.ref["footholds"]))
        self.assertEqual(len(self.map["footholds"]), 181)

    def test_foothold_endpoints_match_as_set(self):
        """181 条端点集合一致（WZJS 记录顺序 ≠ WZ id 顺序，故不比序列）。"""
        mine = {(f["x1"], f["y1"], f["x2"], f["y2"]) for f in self.map["footholds"]}
        theirs = {(f["x1"], f["y1"], f["x2"], f["y2"]) for f in self.ref["footholds"]}
        self.assertEqual(mine, theirs)
        self.assertEqual(len(mine), 181)

    def test_ladders_match(self):
        mine = [(r["x"], r["y1"], r["y2"]) for r in self.map["ladderRopes"]]
        theirs = [(r["x"], r["y1"], r["y2"]) for r in self.ref["ladderRopes"]]
        self.assertEqual(mine, theirs)

    def test_portals_same_count_and_targets(self):
        """portal 条目两端不同（同图不同版本），校对节点树全量条数（19）与「带真实目标图的门」。"""
        # C-396：节点树直解补全了旧定长扫描漏掉的第 19 条 portal（与 roots.portal.children 一致）
        self.assertEqual(len(self.map["portals"]), self.parsed["roots"]["portal"]["children"])
        self.assertEqual(len(self.map["portals"]), 19)
        mine = {(p["x"], p["y"], p["tm"]) for p in self.map["portals"]}
        theirs = {(p["x"], p["y"], p["tm"]) for p in self.ref["portals"]}
        shared_targets = {t for t in (mine & theirs) if t[2] != 999999999}
        self.assertEqual(shared_targets, {(-322, 215, 104030000), (1625, 216, 100000000)})

    def test_life_mobs_decoded_and_wired_to_graph(self):
        """C-396：WZJS 字符串池 + life 节点树解码出完整刷怪点并自动灌入 PlatformGraph.mob_spawns。"""
        from src.engine.platform_graph import PlatformGraphBuilder

        self.assertTrue(self.map.get("_life_decoded"))
        mobs = self.map.get("mobs") or []
        npcs = self.map.get("npcs") or []
        self.assertGreater(len(mobs), 0)
        self.assertEqual(len(mobs) + len(npcs), self.map["life_count"])
        for m in mobs:
            self.assertGreater(m["id"], 0)
            self.assertIn("x", m)
            self.assertIn("y", m)
            self.assertIn("rx0", m)
            self.assertIn("rx1", m)
        graph = PlatformGraphBuilder.build_from_map_dict(self.map)
        self.assertGreater(len(graph.mob_spawns), 0)
        self.assertGreater(sum(len(xs) for xs in graph.mob_spawns.values()), 0)

    def test_minimap_meta(self):
        mine, theirs = self.map["miniMap"], self.ref["miniMap"]
        self.assertEqual(mine["width"], theirs["width"])
        self.assertEqual(mine["centerX"], theirs["centerX"])
        self.assertEqual(mine["centerY"], theirs["centerY"])
        self.assertEqual(mine["magnification"], theirs["magnification"])
        # 高度是打包裁边导致的差异（1832 -> 1892），单独标注不参与相等断言
        self.assertGreater(mine["height"], 0)

    def test_links_are_geometric(self):
        """WZJS 不带 foothold id，prev/next 必须重建为合法的块内下标。"""
        n = len(self.map["footholds"])
        for f in self.map["footholds"]:
            self.assertGreaterEqual(f["id"], 1)
            self.assertLessEqual(f["id"], n)
            self.assertTrue(0 <= f["prev"] <= n)
            self.assertTrue(0 <= f["next"] <= n)

    def test_value_area_spans_are_ordered(self):
        spans = self.parsed["spans"]
        for key in ("foothold", "portal", "ladder"):
            start, end = spans[key]
            self.assertLess(start, end, f"{key} 段非法")
            area_start, area_end = self.parsed["value_area"]
            self.assertTrue(area_start <= start < area_end, f"{key} 起点越界")


class OtherMapsTest(unittest.TestCase):
    def test_211040000_counts(self):
        parsed = parse_wzjs(_load_raw(211040000))
        m = _to_map_dict(parsed, 211040000, "fixture")
        # ladder 条数 == 顶层节点子节点数（11），portal 7，foothold 170
        self.assertEqual(len(m["ladderRopes"]), parsed["roots"]["ladderRope"]["children"])
        self.assertEqual(len(m["portals"]), parsed["roots"]["portal"]["children"])
        self.assertEqual(len(m["footholds"]), 170)

    def test_211040000_matches_img_export_exactly(self):
        """硬证据：foothold / portal / ladder 三类与测试客户端 img 导出**逐条一致**。

        这条用例证明 `104040000` 的 portal 差异来自地图版本，而不是解析错位。
        """
        parsed = parse_wzjs(_load_raw(211040000))
        mine = _to_map_dict(parsed, 211040000, "fixture")
        ref = _offline(211040000)

        self.assertEqual(
            {(f["x1"], f["y1"], f["x2"], f["y2"]) for f in mine["footholds"]},
            {(f["x1"], f["y1"], f["x2"], f["y2"]) for f in ref["footholds"]},
        )
        self.assertEqual(
            {(p["x"], p["y"], p["tm"]) for p in mine["portals"]},
            {(p["x"], p["y"], p["tm"]) for p in ref["portals"]},
        )
        self.assertEqual(
            {(r["x"], r["y1"], r["y2"]) for r in mine["ladderRopes"]},
            {(r["x"], r["y1"], r["y2"]) for r in ref["ladderRopes"]},
        )

    def test_portal_count_matches_children_or_minus_one(self):
        for map_id in (104040000, 211040000):
            parsed = parse_wzjs(_load_raw(map_id))
            n = len(parsed["portals"])
            expected = parsed["roots"]["portal"]["children"]
            self.assertIn(n, (expected, expected - 1), f"{map_id} portal 数不匹配")


class UnitySourceWiringTest(unittest.TestCase):
    """`offline_maps` 里怀旧服来源的路径识别与取源顺序（D-225）。"""

    def test_data_root_recognizes_launcher_layout(self):
        from src.vision.offline_maps import unity_data_root_of

        with tempfile.TemporaryDirectory() as tmp:
            deep = os.path.join(tmp, "mxdclassic", "Maplestory_Classic_Data",
                                "StreamingAssets", "aa", "w")
            os.makedirs(deep)
            self.assertEqual(os.path.abspath(unity_data_root_of(tmp)), os.path.abspath(tmp))
            self.assertEqual(unity_data_root_of(os.path.join(tmp, "nope")), "")

    def test_candidate_roots_priority(self):
        from src.vision.offline_maps import candidate_unity_roots

        roots = candidate_unity_roots({"unity_client_root": "X:/unity"}, extra=["Y:/given"])
        self.assertEqual(roots[0], os.path.abspath("Y:/given"))
        self.assertEqual(roots[1], os.path.abspath("X:/unity"))

    def test_load_map_dict_falls_back_to_offline(self):
        """没有怀旧服根目录时不得报错，照旧吃离线缓存，且 source 前缀正确。

        C-278：离线缓存现在有两条来源——分图 `assets/maps/<id>.json` 优先、
        聚合 `maps_offline.json` 兜底，所以 `source` 允许是 `single:` 或 `offline:`。
        """
        from src.vision.offline_maps import load_map_dict

        payload, src = load_map_dict(211040000, client_roots=(), unity_roots=(),
                                     offline_path=OFFLINE)
        self.assertTrue(src.startswith(("offline:", "single:")), src)
        self.assertEqual(len(payload["footholds"]), 170)

        # 只看聚合文件时（关掉分图目录）必须回到 `offline:`
        payload2, src2 = load_map_dict(211040000, client_roots=(), unity_roots=(),
                                       offline_path=OFFLINE, single_dir=None)
        self.assertTrue(src2.startswith("offline:"), src2)
        self.assertEqual(len(payload2["footholds"]), 170)


class LadderScanRegressionTest(unittest.TestCase):
    """C-395：复现第1/2/3军营（101030110~112）绳梯布局、4 字节错位与单绳梯误匹配。"""

    def test_rejects_shifted_header_and_foothold_span(self):
        import struct
        from src.vision.unity_map_reader import _scan_ladders

        # 构造一段包含 5 条假 foothold + 前导杂项 + 4 条真实 (uf, l, x, y1, y2, page) 绳梯 + 尾部下段数据
        fake_fh = b"".join(
            struct.pack("<6i", 215, -90 + 10 * i, 215, 215, 2 + i, 18)
            for i in range(5)
        )
        prefix = struct.pack("<3i", -384, 400, 466)
        real_ropes = (
            struct.pack("<6i", 1, 1, -194, -176, 93, 5)
            + struct.pack("<6i", 1, 1, 301, -478, -280, 5)
            + struct.pack("<6i", 1, 1, -176, -803, -603, 5)
            + struct.pack("<6i", 1, 1, 5, -1137, -837, 5)
        )
        trailer = struct.pack("<2i", 44, -824)
        buf = fake_fh + prefix + real_ropes + trailer
        fh_span = (0, len(fake_fh))

        ropes, _ = _scan_ladders(
            buf, 0, len(buf),
            expected_count=4,
            exclude_spans=(fh_span,),
            fh_bounds=(-450, 450, -1200, 160),
        )
        self.assertEqual(
            [(r["uf"], r["l"], r["x"], r["y1"], r["y2"], r["page"]) for r in ropes],
            [
                (1, 1, -194, -176, 93, 5),
                (1, 1, 301, -478, -280, 5),
                (1, 1, -176, -803, -603, 5),
                (1, 1, 5, -1137, -837, 5),
            ],
        )

    def test_single_rope_prefers_foothold_snapped_over_stray_record(self):
        import struct
        from src.vision.unity_map_reader import _scan_ladders

        # 复现 101030112：值区前部存在包围盒内假记录 (0, 1, -242, -1153, 9, 1)，
        # 真实单绳 (1, 1, 30, -1072, 170, 5) 上下端均贴合真实平台
        bogus = struct.pack("<6i", 0, 1, -242, -1153, 9, 1)
        real = struct.pack("<6i", 1, 1, 30, -1072, 170, 5) + struct.pack("<2i", -222, -1084)
        buf = bogus + real
        ropes, _ = _scan_ladders(
            buf, 0, len(buf),
            expected_count=1,
            fh_bounds=(-391, 481, -1380, 480),
            horiz_fhs=[(-100, 150, -1074), (-300, 300, 160)],
        )
        self.assertEqual(
            [(r["uf"], r["l"], r["x"], r["y1"], r["y2"], r["page"]) for r in ropes],
            [(1, 1, 30, -1072, 170, 5)],
        )

    def test_foothold_scan_trims_leading_back_tail_by_expected_count(self):
        import struct
        from src.vision.unity_map_reader import _scan_footholds

        # 复现 101030110~112：真实 foothold 块前紧邻 3 条 back 尾巴伪记录
        back_tail = (
            struct.pack("<6i", -100, -100, 2, 0, 1, 2)
            + struct.pack("<6i", 0, 0, 25, 0, 3, 0)
            + struct.pack("<6i", -100, -100, 2, 0, 1, 2)
        )
        real_fhs = b"".join(
            struct.pack("<6i", -300 + 90 * i, 215, -210 + 90 * i, 215, i, i + 2)
            for i in range(10)
        )
        buf = back_tail + real_fhs
        fhs, span = _scan_footholds(buf, 0, len(buf), expected_count=10)
        self.assertEqual(len(fhs), 10)
        self.assertEqual(span, (len(back_tail), len(buf)))
        self.assertEqual((fhs[0]["x1"], fhs[0]["y1"], fhs[0]["x2"], fhs[0]["y2"]), (-300, 215, -210, 215))

    def test_foothold_scan_prefers_connected_real_block_over_longer_tile_block(self):
        import struct
        from src.vision.unity_map_reader import _scan_footholds

        # 构造一个更长(16条)但非连通/含大量0..6小整数坐标的 tile 伪块
        tile_junk = b"".join(
            struct.pack("<6i", 1, 0, 90 * (i + 1), 180, 3, 0)
            if i % 2 == 0
            else struct.pack("<6i", 90 * i, 240, 2, 0, 1, 180)
            for i in range(16)
        )
        # 分隔无效段
        sep = struct.pack("<6i", 9999999, 9999999, 9999999, 9999999, 9999999, 9999999)
        # 构造一个更短(10条)但高连通、真几何的 foothold 块
        real_fhs = b"".join(
            struct.pack("<6i", -200 + 80 * i, 120, -120 + 80 * i, 120, i, i + 2)
            for i in range(10)
        )
        buf = tile_junk + sep + real_fhs
        fhs, span = _scan_footholds(buf, 0, len(buf), expected_count=12)
        self.assertEqual(len(fhs), 10)
        self.assertEqual(span, (len(tile_junk) + len(sep), len(buf)))
        self.assertEqual((fhs[0]["x1"], fhs[0]["y1"], fhs[0]["x2"], fhs[0]["y2"]), (-200, 120, -120, 120))

    def test_foothold_scan_strips_leading_back_and_shifted_force_heads(self):
        import struct
        from src.vision.unity_map_reader import _scan_footholds

        # A 类：多条互指的 back 伪头（如 876009750 / 920010000）
        back = (
            struct.pack("<6i", 0, 0, 9, 3, 232, 4)
            + struct.pack("<6i", -80, 4, 0, 0, 255, 0)
            + struct.pack("<6i", 0, 0, 13, 5, 232, 4)
            + struct.pack("<6i", -80, 4, 0, 0, 255, 0)
        )
        real_a = b"".join(
            struct.pack("<6i", 360 + 90 * i, 143, 450 + 90 * i, 143, i, i + 2)
            for i in range(10)
        )
        buf_a = back + real_a
        fhs_a, _ = _scan_footholds(buf_a, 0, len(buf_a), expected_count=20)
        self.assertEqual(len(fhs_a), 10)
        self.assertEqual((fhs_a[0]["x1"], fhs_a[0]["y1"]), (360, 143))

        # B 类：两条 28B force=1 错位残尾（如 211041400）
        shifted_pair = (
            struct.pack("<6i", 895, -750, 20, 15, 1, 815)
            + struct.pack("<6i", -750, 815, -810, 16, 21, 1)
        )
        real_b = b"".join(
            struct.pack("<6i", 950 + 80 * i, -206, 1030 + 80 * i, -206, i, i + 2)
            for i in range(10)
        )
        buf_b = shifted_pair + real_b
        fhs_b, _ = _scan_footholds(buf_b, 0, len(buf_b), expected_count=20)
        self.assertEqual(len(fhs_b), 10)
        self.assertEqual((fhs_b[0]["x1"], fhs_b[0]["y1"]), (950, -206))

    def test_211041100_and_211041400_regression(self):
        from src.vision.offline_maps import first_unity_root
        from src.vision.unity_map_reader import UnityMapReader

        root = first_unity_root()
        if not root:
            self.skipTest("未配置怀旧服客户端根目录")
        rd = UnityMapReader(root)

        d1 = rd.load_map(211041100, with_canvas=False)
        fhs1 = d1["footholds"]
        self.assertEqual(len(fhs1), 141)
        pts1 = {(f["x1"], f["y1"], f["x2"], f["y2"]) for f in fhs1}
        self.assertNotIn((0, 0, 37, 0), pts1)
        self.assertNotIn((-46, -90, 1, 0), pts1)
        self.assertEqual(len(d1["ladderRopes"]), 7)

        d4 = rd.load_map(211041400, with_canvas=False)
        fhs4 = d4["footholds"]
        self.assertEqual(len(fhs4), 108)
        pts4 = {(f["x1"], f["y1"], f["x2"], f["y2"]) for f in fhs4}
        self.assertNotIn((120, 1, 0, 90), pts4)
        self.assertNotIn((895, -750, 20, 15), pts4)
        starts = {(f["x1"], f["y1"]) for f in fhs4 if not (f["x1"] == 0 and f["y1"] == 0)}
        ends = {(f["x2"], f["y2"]) for f in fhs4 if not (f["x2"] == 0 and f["y2"] == 0)}
        conn = sum(1 for f in fhs4 if (f["x2"], f["y2"]) in starts or (f["x1"], f["y1"]) in ends) / len(fhs4)
        self.assertGreaterEqual(conn, 0.90)
        self.assertEqual(len(d4["ladderRopes"]), 5)
        xs4 = [f["x1"] for f in fhs4] + [f["x2"] for f in fhs4]
        ys4 = [f["y1"] for f in fhs4] + [f["y2"] for f in fhs4]
        for r in d4["ladderRopes"]:
            self.assertTrue(min(xs4) - 200 <= r["x"] <= max(xs4) + 200)
            self.assertTrue(min(ys4) - 200 <= r["y1"] <= max(ys4) + 200)
            self.assertTrue(min(ys4) - 200 <= r["y2"] <= max(ys4) + 200)

    def test_211041200_211041300_and_107000000_tree_decode(self):
        from src.vision.offline_maps import first_unity_root
        from src.vision.unity_map_reader import (
            UnityMapReader, _foothold_leaf_count, parse_wzjs
        )

        root = first_unity_root()
        if not root:
            self.skipTest("未配置怀旧服客户端根目录")
        rd = UnityMapReader(root)
        objs = rd._env_objects()

        for mid in (211041200, 211041300):
            parsed = parse_wzjs(bytes(objs[str(mid)].get_raw_data()))
            exp = _foothold_leaf_count(parsed["records"], parsed["roots"])
            d = rd.load_map(mid, with_canvas=False)
            self.assertEqual(len(d["footholds"]), exp)
            self.assertGreater(len(d["ladderRopes"]), 0)

        ds = rd.load_map(107000000, with_canvas=False)
        fhs = ds["footholds"]
        self.assertGreater(len(fhs), 1000)
        starts = {(f["x1"], f["y1"]) for f in fhs if not (f["x1"] == 0 and f["y1"] == 0)}
        ends = {(f["x2"], f["y2"]) for f in fhs if not (f["x2"] == 0 and f["y2"] == 0)}
        conn = sum(1 for f in fhs if (f["x2"], f["y2"]) in starts or (f["x1"], f["y1"]) in ends) / len(fhs)
        self.assertGreaterEqual(conn, 0.80)


if __name__ == "__main__":
    unittest.main()
