"""一键刷新 `assets/maps/*.json` 的 C-396 节点树解析字段（mobs/npcs/portals/ladderRopes/footholds）。

特点：
  - 复用 `first_unity_root()` 自动定位怀旧服 Unity 客户端，不依赖命令行中文路径；
  - 保留既有 `miniMap`（含 base64 canvas）、`name`、`streetName`、`_source*` 及全部 `MANUAL_KEYS`；
  - 不重复解码 367 张小地图 PNG，单进程全库刷新仅需约 5~10 秒；
  - 刷盘结束后自动输出全库统计（总张数、有刷怪点张数、纯 NPC 城镇张数）并抽检重点地图的 `mob_spawns`。
"""
from __future__ import annotations

import glob
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.engine.platform_graph import PlatformGraphBuilder
from src.vision.offline_maps import first_unity_root
from src.vision.unity_map_reader import UnityMapReader
from tools.extract_retro_maps import MANUAL_KEYS, normalize_map


def main() -> int:
    t0 = time.perf_counter()
    unity_root = first_unity_root()
    if not unity_root:
        print("[失败] 未找到怀旧服 Unity 客户端目录（请检查 config.json 的 unity_client_root 或 D:/MXD）")
        return 2

    maps_dir = os.path.join(ROOT, "assets", "maps")
    files = sorted(glob.glob(os.path.join(maps_dir, "*.json")))
    if not files:
        print(f"[失败] {maps_dir} 下没有可刷新的地图 JSON")
        return 1

    print(f"[启动] Unity 根目录：{unity_root}，待刷新分图：{len(files)} 张")
    rdr = UnityMapReader(unity_root)

    ok = 0
    fail = 0
    has_mobs = 0
    town_only = 0
    total_mobs = 0
    spot_ids = (104040000, 101030112, 211040000, 211041400)
    spots = {}

    for path in files:
        stem = os.path.splitext(os.path.basename(path))[0]
        if not stem.isdigit():
            continue
        mid = int(stem)
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                old = json.load(f)
            if not isinstance(old, dict):
                fail += 1
                continue
            raw = rdr.load_map(mid, with_canvas=False)
            norm = normalize_map(
                raw,
                map_id=mid,
                name=str(old.get("name") or ""),
                street=str(old.get("streetName") or ""),
            )
            # 保留旧 miniMap（含 canvas）与来源/手工标定字段
            if isinstance(old.get("miniMap"), dict) and old["miniMap"].get("canvas"):
                mm = dict(old["miniMap"])
                for k in ("width", "height", "centerX", "centerY", "magnification"):
                    if isinstance(norm.get("miniMap"), dict) and norm["miniMap"].get(k):
                        mm[k] = norm["miniMap"][k]
                norm["miniMap"] = mm
            for k in ("_source", "_offline_source", "_source_path"):
                if k in old and old[k]:
                    norm[k] = old[k]
            for k in MANUAL_KEYS:
                if k in old and old[k] is not None:
                    norm[k] = old[k]
            norm["_offline_exported_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            norm["_life_decoded"] = bool(raw.get("_life_decoded", True))

            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(norm, f, ensure_ascii=False, indent=1, sort_keys=True)
            os.replace(tmp, path)

            ok += 1
            m_cnt = len(norm.get("mobs") or [])
            n_cnt = len(norm.get("npcs") or [])
            total_mobs += m_cnt
            if m_cnt > 0:
                has_mobs += 1
            elif n_cnt > 0:
                town_only += 1
            if mid in spot_ids:
                g = PlatformGraphBuilder.build_from_map_dict(norm)
                spots[mid] = (m_cnt, n_cnt, len(norm.get("portals") or []), len(g.mob_spawns))
        except Exception as exc:  # noqa: BLE001
            fail += 1
            print(f"[异常] map={mid}: {exc}")

    dt = time.perf_counter() - t0
    print(f"[完成] 耗时 {dt:.1f}s | ok={ok} fail={fail} | 有怪图={has_mobs} 纯NPC城镇={town_only} 总刷怪点={total_mobs}")
    for mid in spot_ids:
        if mid in spots:
            m_cnt, n_cnt, p_cnt, sp_plats = spots[mid]
            print(f"  抽检 {mid}: mobs={m_cnt} npcs={n_cnt} portals={p_cnt} mob_spawns平台数={sp_plats}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
