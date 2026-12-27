"""build_region_rope_slices.py —— 按地图大类（前 3 位 ID）批量生成 40px 绳梯视觉切片并补全 index.json

做什么
------
1. 扫描客户端 Data/Map 中所有地图，按地图前 3 位大类（如 100 射手村、101 魔法森林、
   102 勇士部落、103 废弃都市、104 明珠港、105 林中之城、200 天空之城、211 冰峰雪域、
   220 玩具城等）分组采样；
2. 用 WzMapReader.load_objects() 把每张图的 ladderRope 与真实放置的 Obj 贴图交叉匹配，
   统计各大类实际最常用的绳/梯贴图键（oS_l0_l1_l2）；
3. 对每个命中的贴图（优先读 assets/templates/ropes/imgs/<key>.png，缺失则通过
   WzMapReader.load_obj_sprite() 从 Obj/<oS>.img 直接解码），截取中段 40px
   带真 Alpha 切片（<key>_40.png）；
4. 安全合并写入 assets/templates/ropes/index.json：
   - 保留原有 211040000 实机/UVC 切片与 maps 精确映射，不破坏单测；
   - 补全所有大类的 regions[前缀3位]（ladders / ropes 均优先 40px 切片）；
   - 写入全局 common 兜底（全服最高频 40px 切片）。

用法
----
```powershell
.venv\\Scripts\\python.exe tools\\build_region_rope_slices.py
.venv\\Scripts\\python.exe tools\\build_region_rope_slices.py --max-maps-per-region 15
.venv\\Scripts\\python.exe tools\\build_region_rope_slices.py --regions 100,101,102,103,104,105,200,211,220
.venv\\Scripts\\python.exe tools\\build_region_rope_slices.py --dry-run
```
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
from typing import Dict, List, Optional, Sequence, Set, Tuple

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.vision.masked_template import ALPHA_MIN, REGION_NAMES
from tools.extract_rope_templates import (
    DEFAULT_OUT,
    KEYWORDS,
    candidate_map_roots,
    middle_segment,
    region_of,
    save_png,
)

OBJ_X_TOL = 120
SLICE_TARGET_H = 40
MIN_ALPHA_PIXELS = 40


def _load_config_priority_maps() -> Set[int]:
    """从 config.json 提取常用地图（monster_models 等），采样时优先包含。"""
    out: Set[int] = {100000000, 101000000, 102000000, 103000000, 104040000,
                     105040304, 200010000, 211040000, 220000000}
    cfg_path = os.path.join(ROOT, "config.json")
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as fp:
                cfg = json.load(fp)
            for k in (cfg.get("monster_models") or {}).keys():
                try:
                    out.add(int(k))
                except (TypeError, ValueError):
                    pass
        except Exception:
            pass
    return out


def _is_rope_like_obj(o: Dict) -> bool:
    oS = str(o.get("oS") or "").lower()
    l0 = str(o.get("l0") or "").lower()
    l1 = str(o.get("l1") or "").lower()
    l2 = str(o.get("l2") or "").lower()
    joined = f"{oS}_{l0}_{l1}_{l2}"
    if "connect" in oS:
        return True
    return any(k in joined for k in KEYWORDS)


def _match_map_rope_objs(ropes: Sequence[Dict], objs: Sequence[Dict]) -> List[Tuple[str, bool, Tuple[str, str, str, str]]]:
    """把地图里的 ladderRopes 与 Obj 几何交叉匹配，返回 [(key, is_ladder, (oS,l0,l1,l2)), ...]。

    同一根绳梯往往由多个纵向拼接的 Obj 组成（顶端盖帽 l2=0、中段重复杆身 l2=1/2/3、
    底端盖帽等），它们的 X 坐标几乎相同。这里收集同一条绳梯上所有最小 Δx 邻近的 Obj
    片段，避免只取到排在最前面的 15~23px 顶端盖帽而漏掉真正的杆身贴图。
    """
    rope_objs = [o for o in objs if _is_rope_like_obj(o)]
    if not ropes or not rope_objs:
        return []
    hits: List[Tuple[str, bool, Tuple[str, str, str, str]]] = []
    for r in ropes:
        try:
            rx = int(r.get("x") or 0)
            ry1 = int(r.get("y1") or 0)
            ry2 = int(r.get("y2") or 0)
            is_ladder = bool(int(r.get("l") or 0))
        except (TypeError, ValueError):
            continue
        lo_y, hi_y = min(ry1, ry2) - 60, max(ry1, ry2) + 60
        cands: List[Tuple[int, Dict]] = []
        for o in rope_objs:
            try:
                ox = int(o.get("x") or 0)
                oy = int(o.get("y") or 0)
            except (TypeError, ValueError):
                continue
            dx = abs(ox - rx)
            if dx > OBJ_X_TOL or not (lo_y <= oy <= hi_y):
                continue
            cands.append((dx, o))
        if not cands:
            continue
        min_dx = min(dx for dx, _ in cands)
        seen_keys: Set[str] = set()
        for dx, o in cands:
            if dx > min_dx + 6:
                continue
            parts = tuple(str(o.get(k) or "") for k in ("oS", "l0", "l1", "l2"))
            key = "_".join(parts)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            # 若 Obj 名字本身明确含 ladder/rope，优先以名字为准，否则以 ladderRope.l 为准
            low = key.lower()
            cur_is_ladder = is_ladder
            if "ladder" in low:
                cur_is_ladder = True
            elif "rope" in low:
                cur_is_ladder = False
            hits.append((key, cur_is_ladder, parts))
    return hits


MIN_SHAFT_HEIGHT = 28  # 过滤 15~23px 的顶端/底端盖帽（如 connect_rope_0_0 10x15、connect_ladder_0_0 48x23）


def _ensure_40px_slice(
    key: str,
    parts: Tuple[str, str, str, str],
    is_ladder: bool,
    reader,
    out_dir: str,
    dry_run: bool = False,
) -> Optional[Tuple[str, Dict]]:
    """确保 <key>_40.png（或杆身原图 28~48px）存在且有效，过滤顶端/底端短盖帽，返回 (template_id, template_meta)。"""
    imgs_dir = os.path.join(out_dir, "imgs")
    raw_path = os.path.join(imgs_dir, f"{key}.png")

    img = None
    if os.path.isfile(raw_path):
        img = cv2.imdecode(np.fromfile(raw_path, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    if img is None and reader is not None:
        try:
            img = reader.load_obj_sprite(*parts)
        except Exception:
            img = None
        if img is not None and not dry_run:
            save_png(raw_path, img)
    if img is None:
        return None
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGRA)
    elif img.shape[2] == 3:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)

    h, w = int(img.shape[0]), int(img.shape[1])
    if h < MIN_SHAFT_HEIGHT:
        return None
    if h <= 48:
        seg = img
        tid = key
        rel = f"assets/templates/ropes/imgs/{key}.png"
        dst = raw_path
    else:
        seg = middle_segment(img, target_h=SLICE_TARGET_H)
        tid = f"{key}_{SLICE_TARGET_H}"
        rel = f"assets/templates/ropes/imgs/{tid}.png"
        dst = os.path.join(imgs_dir, f"{tid}.png")

    fg_px = int((seg[:, :, 3] > ALPHA_MIN).sum())
    if fg_px < MIN_ALPHA_PIXELS:
        # 若中段 40px 前景像素不足，退回原图（若原图够大）
        if int((img[:, :, 3] > ALPHA_MIN).sum()) >= MIN_ALPHA_PIXELS:
            seg = img
            tid = key
            rel = f"assets/templates/ropes/imgs/{key}.png"
            dst = raw_path
        else:
            return None

    if not dry_run:
        save_png(dst, seg)

    meta = {
        "path": rel,
        "is_ladder": bool(is_ladder),
        "width": int(seg.shape[1]),
        "height": int(seg.shape[0]),
        "source": f"wz:{'/'.join(parts)}:slice{int(seg.shape[0])}",
    }
    return tid, meta


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="按地图大类（前3位）批量补齐 40px 绳梯视觉切片与 index.json")
    ap.add_argument("--client-root", type=str, default=None, help="客户端根目录（含 Data/Map）")
    ap.add_argument("--out", type=str, default=DEFAULT_OUT, help="模板输出目录（默认 assets/templates/ropes）")
    ap.add_argument("--regions", type=str, default="", help="仅处理指定大类前缀，逗号分隔（空=全服所有大类）")
    ap.add_argument("--max-maps-per-region", type=int, default=12, help="每个大类最多抽样扫描多少张图（默认 12）")
    ap.add_argument("--top-k", type=int, default=3, help="每个大类的 ladders/ropes 最多保留几张模板（默认 3）")
    ap.add_argument("--dry-run", action="store_true", help="只统计打印，不写图片和 index.json")
    args = ap.parse_args(argv)

    if args.client_root:
        import tools.extract_rope_templates as ert
        ert.DATA_ROOT = args.client_root

    from src.vision.wz_map_reader import WzMapReader
    roots = candidate_map_roots()
    if not roots:
        print("[错误] 找不到含 Data/Map 的客户端目录，请用 --client-root 指定。")
        return 2

    reader = None
    for r in roots:
        try:
            reader = WzMapReader(r)
            print(f"[客户端] 使用地图源：{r}")
            break
        except Exception as exc:
            print(f"[警告] 初始化 {r} 失败：{exc}")
    if reader is None:
        print("[错误] 无法初始化 WzMapReader。")
        return 2

    all_ids = sorted(int(m) for m in reader.list_map_ids())
    only_regions: Set[str] = {x.strip() for x in args.regions.split(",") if x.strip()}
    priority_maps = _load_config_priority_maps()

    by_region: Dict[str, List[int]] = collections.defaultdict(list)
    for mid in all_ids:
        if mid < 10000000:  # 跳过极早期的 5~7 位特殊/过场图
            continue
        reg = region_of(mid)
        if only_regions and reg not in only_regions:
            continue
        by_region[reg].append(mid)

    print(f"[扫描] 客户端共 {len(all_ids)} 张图，待处理大类 {len(by_region)} 个"
          f"（每类最多抽样 {args.max_maps_per_region} 张）")

    idx_path = os.path.join(args.out, "index.json")
    data: Dict = {"version": 2, "templates": {}, "maps": {}, "regions": {}, "common": []}
    if os.path.isfile(idx_path):
        with open(idx_path, encoding="utf-8") as fp:
            data = json.load(fp)
    data.setdefault("templates", {})
    data.setdefault("maps", {})
    data.setdefault("regions", {})
    data.setdefault("common", [])

    global_rope_counts: collections.Counter = collections.Counter()
    global_ladder_counts: collections.Counter = collections.Counter()
    key_parts_map: Dict[str, Tuple[str, str, str, str]] = {}
    key_is_ladder: Dict[str, bool] = {}

    region_stats: Dict[str, Tuple[collections.Counter, collections.Counter, int]] = {}

    for reg in sorted(by_region.keys()):
        mids = by_region[reg]
        # 优先扫描 config 常用图，其余均匀抽样
        prio = [m for m in mids if m in priority_maps]
        rest = [m for m in mids if m not in priority_maps]
        cap = max(1, int(args.max_maps_per_region))
        if len(prio) >= cap:
            sample = prio[:cap]
        else:
            need = cap - len(prio)
            if len(rest) <= need:
                sample = prio + rest
            else:
                step = len(rest) / float(need)
                sample = prio + [rest[int(i * step)] for i in range(need)]

        r_ropes: collections.Counter = collections.Counter()
        r_ladders: collections.Counter = collections.Counter()
        scanned_with_ropes = 0

        for mid in sample:
            try:
                m = reader.load_map(mid)
                ropes = m.get("ladderRopes") or []
                if not ropes:
                    continue
                objs = reader.load_objects(mid)
                hits = _match_map_rope_objs(ropes, objs)
                if hits:
                    scanned_with_ropes += 1
                for key, is_lad, parts in hits:
                    key_parts_map[key] = parts
                    key_is_ladder[key] = is_lad
                    if is_lad:
                        r_ladders[key] += 1
                        global_ladder_counts[key] += 1
                    else:
                        r_ropes[key] += 1
                        global_rope_counts[key] += 1
            except Exception:
                continue

        if r_ropes or r_ladders:
            region_stats[reg] = (r_ladders, r_ropes, scanned_with_ropes)

    # 生成 40px 切片并写入 templates / regions
    slice_cache: Dict[str, Optional[Tuple[str, Dict]]] = {}
    top_k = max(1, int(args.top_k))

    def _get_slice(key: str, is_lad: bool) -> Optional[str]:
        if key not in slice_cache:
            res = _ensure_40px_slice(
                key, key_parts_map[key], is_lad, reader, args.out, dry_run=args.dry_run
            )
            slice_cache[key] = res
            if res is not None:
                tid, meta = res
                # 不覆盖已有手工/UVC 切片（带 variants 的条目）
                if tid not in data["templates"] or not data["templates"][tid].get("variants"):
                    data["templates"][tid] = meta
        res = slice_cache[key]
        return res[0] if res is not None else None

    print("\n=== 各大类 40px 绳梯视觉切片补齐结果 ===")
    updated_regions = 0
    for reg in sorted(region_stats.keys()):
        r_ladders, r_ropes, n_maps = region_stats[reg]
        old_reg = data["regions"].get(reg) or {}
        # 保留该大类已有的实机截图/UVC 切片放在最前面（按 shot_<reg>* 自动归属）
        keep_ropes = [t for t in (old_reg.get("ropes") or []) if str(t).startswith("shot_")]
        keep_ladders = [t for t in (old_reg.get("ladders") or []) if str(t).startswith("shot_")]
        for shot_tid, shot_meta in (data.get("templates") or {}).items():
            if not str(shot_tid).startswith(f"shot_{reg}"):
                continue
            if bool((shot_meta or {}).get("is_ladder")):
                if shot_tid not in keep_ladders:
                    keep_ladders.insert(0 if "uvc" in str(shot_tid) else len(keep_ladders), shot_tid)
            else:
                if shot_tid not in keep_ropes:
                    keep_ropes.insert(0 if "uvc" in str(shot_tid) else len(keep_ropes), shot_tid)

        new_ladders = list(keep_ladders)
        for k, _cnt in r_ladders.most_common(top_k * 2):
            if len(new_ladders) >= top_k:
                break
            tid = _get_slice(k, True)
            if tid and tid not in new_ladders:
                new_ladders.append(tid)

        new_ropes = list(keep_ropes)
        for k, _cnt in r_ropes.most_common(top_k * 2):
            if len(new_ropes) >= top_k:
                break
            tid = _get_slice(k, False)
            if tid and tid not in new_ropes:
                new_ropes.append(tid)

        if new_ladders or new_ropes:
            data["regions"][reg] = {"ladders": new_ladders, "ropes": new_ropes}
            updated_regions += 1
            rname = REGION_NAMES.get(reg, "其他大类")
            print(f"  [{reg} {rname}] 命中 {n_maps} 张图 | 梯={new_ladders} | 绳={new_ropes}")

    # 补全 common 全局兜底（最高频 2 绳 + 1 梯）
    common_entries: List[Dict] = []
    common_seen: Set[str] = set()
    for k, _cnt in global_rope_counts.most_common(4):
        if len(common_entries) >= 2:
            break
        tid = _get_slice(k, False)
        if tid and tid in data["templates"] and tid not in common_seen:
            common_entries.append(dict(data["templates"][tid]))
            common_seen.add(tid)
    for k, _cnt in global_ladder_counts.most_common(4):
        if len(common_entries) >= 3:
            break
        tid = _get_slice(k, True)
        if tid and tid in data["templates"] and tid not in common_seen:
            common_entries.append(dict(data["templates"][tid]))
            common_seen.add(tid)
    if common_entries:
        data["common"] = common_entries

    if args.dry_run:
        print(f"\n[dry-run] 预计更新 {updated_regions} 个大类，未写入磁盘。")
        return 0

    os.makedirs(args.out, exist_ok=True)
    with open(idx_path, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
    print(f"\n[完成] 已写入 {idx_path}：共 {len(data['templates'])} 个模板，"
          f"{len(data['regions'])} 个大类，common 兜底 {len(data['common'])} 张。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
