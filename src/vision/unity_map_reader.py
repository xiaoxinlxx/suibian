"""怀旧服（Unity 客户端）`WZJS` 地图数据读取器。

背景（见 DECISIONS D-222 / D-227）：
本机实际运行的是 `Maplestory_Classic.exe`（Unity 6000.3），地图数据不是 WZ，
而是 Addressables bundle `StreamingAssets/aa/w/json_*.bundle` 里
`Assets/WzAssets/Json/Map/Map/MapN/{mapId}.wzjson` 的自定义二进制 `WZJS`。

`WZJS` 布局（实测 104040000 / 105040304 / 211040000 / 101000000 四张图一致）：

    0x00..0x2B   MonoBehaviour 头（m_Name = 地图 id 字符串）
    0x2C..0xBB   自定义头：一组相对「WZJS 起点(0xBC)」的偏移/计数
    0xBC         "WZJS" + u32 版本(5)
    0xC0 起      节点表：32 字节 × nodeCount，8 个 int32
                  [0] 节点 id            [1] 指向父 id
                  [2] 类型(2=容器 6=有值 11/18=…) [3] 名字索引(短名池)
                  [4] 值槽位             [5] ?   [6] ?   [7] 所属父的记录下标
    记录表后     值区：按节点顺序连续存放的定长值
                  foothold = 24 字节 (x1,y1,x2,y2,prev,next)
                  ladderRope = 24 字节 (x,y1,y2,page,uf,isLadder)
                  portal = 16 字节 (x,y,tm,pt)
                  小地图 = portal 区前 6 个 int (width,height,centerX,centerY,mag,0)
    …           短名池（去重后的节点名）+ 偏移表

约束：
- `UnityPy` 只在打开 bundle 时按需加载；本模块不进入 run_grind / VisionWorker 运行链路。
- 值区顺序由客户端的树序列化顺序决定，**不保证**每张图的 portal 都在 foothold 之后，
  因此三类值块都用「特征 + 首尾判定」在值区内独立定位，不依赖固定相对位置。
- foothold 记录**不带 id**，`prev/next` 引用的旧 id 空间与记录顺序无对应关系，
  导出时按几何衔接重建 prev/next（见 `_infer_links`）。
"""
from __future__ import annotations

import re
import os
import statistics
import struct
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

WZJS_MAGIC = b"WZJS"
WZJS_OFFSET = 0xBC
RECORD_SIZE = 32

# 短名池 / 值区 / 字符串值池在自定义头里的相对偏移位置（相对 WZJS 起点）
HDR_NODE_COUNT = 44
HDR_INT_VALUES = 64
HDR_SHORTNAME_POOL = 152
HDR_SHORTNAME_COUNT_LEGACY = 148
HDR_STR_COUNT = 172
HDR_STR_POOL = 176
HDR_STR_OFFSETS = 180


class WzjsReadError(RuntimeError):
    """WZJS 数据无法解析。"""


def _u32(data: bytes, off: int) -> int:
    return struct.unpack_from("<I", data, off)[0]


def _i32(data: bytes, off: int) -> int:
    return struct.unpack_from("<i", data, off)[0]


def find_json_bundle(root: str) -> str:
    """在客户端根目录里找地图 JSON 的 Addressables bundle。

    `root` 可以是客户端根目录（含 `mxdclassic`）或 `mxdclassic` 本身。
    同一个 `aa/w` 下可能有多个 `json_*.bundle`（实测 18 个），只有
    `json_573635e1…` 装的是地图（2000 个 9 位数字名的 MonoBehaviour），
    其余是 NPC/物品等。所以**不能按体积挑**，要按"能不能扫出地图名"挑。
    """
    candidates: List[str] = []
    roots = [root]
    for sub in ("mxdclassic", "Maplestory_Classic", "冒险岛online/mxdclassic"):
        roots.append(os.path.join(root, sub.replace("/", os.sep)))
    for base in roots:
        aa = os.path.join(base, "Maplestory_Classic_Data", "StreamingAssets", "aa", "w")
        if not os.path.isdir(aa):
            continue
        for name in os.listdir(aa):
            if name.startswith("json_") and name.endswith(".bundle"):
                candidates.append(os.path.join(aa, name))
    if not candidates:
        raise FileNotFoundError(
            f"未找到 WZJS 地图 bundle：{root}/*/Maplestory_Classic_Data/StreamingAssets/aa/w/json_*.bundle")
    # 已知地图 bundle 优先（省一次全量扫描）
    known = "json_573635e18aaf09bb1af0a8f165b71c75.bundle"
    for path in candidates:
        if os.path.basename(path) == known:
            return path
    # 回退：逐个试，找能扫出 ≥100 个 9 位数字名的那个
    candidates.sort(key=lambda p: os.path.getsize(p), reverse=True)
    try:
        import UnityPy  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        raise WzjsReadError("缺少 UnityPy，无法识别地图 bundle") from exc
    for path in candidates:
        try:
            env = UnityPy.load(path)
        except Exception:  # noqa: BLE001
            continue
        hits = 0
        for obj in env.objects:
            if obj.type.name != "MonoBehaviour":
                continue
            try:
                name = obj.peek_name()
            except Exception:  # noqa: BLE001
                continue
            if name and name.isdigit() and len(name) == 9:
                hits += 1
                if hits >= 100:
                    return path
    raise FileNotFoundError(f"aa/w 下的 json_*.bundle 里没有地图数据：{root}")


def _find_spritesheet_bundle(root: str) -> Optional[str]:
    """小地图贴图在 `spritesheet_*.bundle` 里，对象名 `{mapId}_0`（Texture2D）。"""
    roots = [root]
    for sub in ("mxdclassic", "Maplestory_Classic", "冒险岛online/mxdclassic"):
        roots.append(os.path.join(root, sub.replace("/", os.sep)))
    best: Optional[Tuple[int, str]] = None
    for base in roots:
        aa = os.path.join(base, "Maplestory_Classic_Data", "StreamingAssets", "aa", "w")
        if not os.path.isdir(aa):
            continue
        for name in os.listdir(aa):
            if not (name.startswith("spritesheet_") and name.endswith(".bundle")):
                continue
            path = os.path.join(aa, name)
            size = os.path.getsize(path)
            if best is None or size > best[0]:
                best = (size, path)
    return best[1] if best else None


def parse_wzjs(data: bytes) -> Dict[str, Any]:
    """把一份 `WZJS` 原始字节解析成结构化字典。"""
    if len(data) < WZJS_OFFSET + 8 or data[WZJS_OFFSET:WZJS_OFFSET + 4] != WZJS_MAGIC:
        raise WzjsReadError("缺少 WZJS 魔数，不是地图 JSON")
    version = _u32(data, WZJS_OFFSET + 4)
    node_count = _u32(data, HDR_NODE_COUNT)
    if not (0 < node_count < 2_000_000):
        raise WzjsReadError(f"节点数异常：{node_count}")

    records_end = WZJS_OFFSET + RECORD_SIZE * node_count
    pool_off = _u32(data, HDR_SHORTNAME_POOL) + WZJS_OFFSET
    if not (records_end < pool_off <= len(data)):
        raise WzjsReadError(f"短名池偏移异常：{pool_off:#x}（记录区结束 {records_end:#x}）")

    records = [
        struct.unpack_from("<8i", data, WZJS_OFFSET + RECORD_SIZE * i)
        for i in range(node_count)
    ]
    names = _read_short_names(data, pool_off, _u32(data, 156) + WZJS_OFFSET)
    value_area = (records_end, pool_off)

    roots = _find_root_nodes(records, names)
    str_pool = _read_string_pool(data)
    expected_fhs = _foothold_leaf_count(records, roots)
    # C-395c / C-396：优先按节点树 int32/string slot 直接解码 foothold / portal / ladderRope / miniMap / life
    # （零启发式，免疫 24B/28B/32B 变长与 back/tile/错位干扰）；无完整节点树时回退扫描。
    footholds, fh_span = _decode_footholds_from_tree(
        data, records, names, roots, records_end, pool_off
    )
    if not footholds:
        footholds, fh_span = _scan_footholds(data, *value_area, expected_count=expected_fhs)
    portals, pt_span = _decode_portals_from_tree(
        data, records, names, roots, records_end, pool_off, str_pool=str_pool
    )
    if not portals:
        portals, pt_span = _scan_portals(data, *value_area)
    expected_ladders = (roots["ladderRope"]["children"]
                        if "ladderRope" in roots else None)
    ropes, ld_span = _decode_ladders_from_tree(
        data, records, names, roots, records_end, pool_off
    )
    if not ropes and (expected_ladders is None or expected_ladders > 0):
        fh_bounds: Optional[Tuple[int, int, int, int]] = None
        horiz_fhs: List[Tuple[int, int, int]] = []
        if footholds:
            xs = [f["x1"] for f in footholds] + [f["x2"] for f in footholds]
            ys = [f["y1"] for f in footholds] + [f["y2"] for f in footholds]
            fh_bounds = (min(xs), max(xs), min(ys), max(ys))
            horiz_fhs = [
                (min(f["x1"], f["x2"]), max(f["x1"], f["x2"]), (f["y1"] + f["y2"]) // 2)
                for f in footholds if f["x1"] != f["x2"]
            ]
        ropes, ld_span = _scan_ladders(
            data, *value_area,
            expected_count=expected_ladders,
            exclude_spans=(fh_span, pt_span),
            fh_bounds=fh_bounds,
            horiz_fhs=horiz_fhs,
        )
    minimap = _decode_minimap_from_tree(
        data, records, names, roots, records_end, pool_off
    )
    if not minimap:
        minimap = _read_minimap(data, pt_span[0] if pt_span else 0)
    mobs, npcs, life_decoded = _decode_life_from_tree(
        data, records, names, roots, records_end, pool_off, str_pool
    )

    return {
        "version": version,
        "node_count": node_count,
        "name_count": len(names),
        "names": names,
        "records": records,
        "value_area": value_area,
        "footholds": footholds,
        "portals": portals,
        "ladder_ropes": ropes,
        "mini_map": minimap,
        "mobs": mobs,
        "npcs": npcs,
        "life_decoded": life_decoded,
        "roots": roots,
        "spans": {"foothold": fh_span, "portal": pt_span, "ladder": ld_span},
        "life_count": _life_count(records, names),
    }


def _life_count(records: List[Tuple[int, ...]], names: List[str]) -> int:
    """`life` 节点的子节点数 = 该图的刷怪/NPC 条目数。

    D-227（待确认）：WZJS 的 **值区** 尚未解码，所以拿不到每个条目的
    `type`（m/n）、`id`、`x/y`、`rx0/rx1` —— 只能拿到"有几条"。
    这对 `--field-only` 够用（野外图 life 必然 > 0），但**分不出怪和 NPC**，
    所以城镇也会命中；`mobs` 列表仍为空，不要拿它当刷怪点用。
    """
    if "life" not in names:
        return 0
    idx = names.index("life")
    for rec in records:
        if rec[3] == idx:
            try:
                return max(0, int(rec[6]))
            except (IndexError, TypeError, ValueError):
                return 0
    return 0


def parse_wzjs_meta(data: bytes) -> Dict[str, int]:
    """**只**读头 + 节点表 + 短名池，不扫值区（约 5~15ms，对比整图 0.9~2s）。

    给 `--field-only` 之类"还没决定要不要这张图"的场景做预筛：
    没有 `life` 节点的地图直接判掉，不必为它付整块 foothold/portal 扫描的代价。
    返回 `{"version", "node_count", "life_count", "foothold_children"}`。
    """
    if len(data) < WZJS_OFFSET + 8 or data[WZJS_OFFSET:WZJS_OFFSET + 4] != WZJS_MAGIC:
        raise WzjsReadError("缺少 WZJS 魔数，不是地图 JSON")
    node_count = _u32(data, HDR_NODE_COUNT)
    if not (0 < node_count < 2_000_000):
        raise WzjsReadError(f"节点数异常：{node_count}")
    records_end = WZJS_OFFSET + RECORD_SIZE * node_count
    pool_off = _u32(data, HDR_SHORTNAME_POOL) + WZJS_OFFSET
    if not (records_end < pool_off <= len(data)):
        raise WzjsReadError(f"短名池偏移异常：{pool_off:#x}（记录区结束 {records_end:#x}）")
    records = [
        struct.unpack_from("<8i", data, WZJS_OFFSET + RECORD_SIZE * i)
        for i in range(node_count)
    ]
    names = _read_short_names(data, pool_off, _u32(data, 156) + WZJS_OFFSET)
    roots = _find_root_nodes(records, names)
    return {
        "version": _u32(data, WZJS_OFFSET + 4),
        "node_count": node_count,
        "life_count": _life_count(records, names),
        "foothold_children": int((roots.get("foothold") or {}).get("children") or 0),
    }


def _find_root_nodes(records: List[Tuple[int, ...]], names: List[str]) -> Dict[str, Dict[str, int]]:
    """定位 foothold / portal / ladderRope / miniMap 这几个顶层节点。

    记录 8 个字段实测含义：
      [0] 节点 id  [1] 父 id  [2] 类型  [3] 名字索引
      [4] 值槽位   [5] 首子记录  [6] **子节点数**  [7] 所属父记录下标
    `children` 用来交叉校验扫描结果（portal 实测 = 子节点数 或 子节点数 - 1，
    其中额外的 1 个是随附的辅助节点）。
    """
    out: Dict[str, Dict[str, int]] = {}
    for key in ("foothold", "portal", "ladderRope", "miniMap", "life"):
        if key not in names:
            continue
        idx = names.index(key)
        for ri, rec in enumerate(records):
            if rec[3] == idx:
                out[key] = {"record": ri, "id": rec[0], "children": rec[6], "slot": rec[4]}
                break
    return out


def _foothold_leaf_count(
    records: List[Tuple[int, ...]],
    roots: Dict[str, Dict[str, int]],
) -> Optional[int]:
    """从 WZJS 节点树直接统计 foothold 叶节点总数（foothold → layer → group → leaf）。"""
    fh_root = roots.get("foothold")
    if not fh_root:
        return None
    fh_rid = int(fh_root["record"])
    layers = {i for i, r in enumerate(records) if int(r[7]) == fh_rid}
    if not layers:
        return 0
    groups = [i for i, r in enumerate(records) if int(r[7]) in layers]
    if not groups:
        return 0
    return sum(max(0, int(records[g][6])) for g in groups)


def _resolve_int_value_base(
    data: bytes,
    records_end: int,
    pool_off: int,
) -> Optional[int]:
    """解析 WZJS int32 值区基址（HDR_INT_VALUES=64，通常等于 records_end + 8）。"""
    if len(data) < HDR_INT_VALUES + 4:
        return None
    value_base = WZJS_OFFSET + _u32(data, HDR_INT_VALUES)
    if not (records_end <= value_base < pool_off):
        value_base = records_end + 8
    if not (records_end <= value_base < pool_off):
        return None
    return value_base


def _read_node_int_children(
    data: bytes,
    records: List[Tuple[int, ...]],
    names: List[str],
    node_idx: int,
    value_base: int,
    pool_off: int,
) -> Optional[Tuple[Dict[str, int], Optional[int], Optional[int]]]:
    """读取节点下全部 `type == 6` 的 int32 子字段，返回 `(vals, min_off, max_off)`。"""
    n_rec = len(records)
    n_names = len(names)
    leaf = records[node_idx]
    first_c = int(leaf[5])
    cnt = int(leaf[6])
    if first_c < 0 or cnt <= 0 or first_c + cnt > n_rec:
        return None
    vals: Dict[str, int] = {}
    min_off: Optional[int] = None
    max_off: Optional[int] = None
    for ci in range(first_c, first_c + cnt):
        crec = records[ci]
        name_idx = int(crec[3])
        if not (0 <= name_idx < n_names):
            continue
        if int(crec[2]) != 6:
            continue
        slot = int(crec[4])
        if slot < 0:
            continue
        off = value_base + 4 * slot
        if not (value_base <= off <= pool_off - 4):
            return None
        vals[names[name_idx]] = struct.unpack_from("<i", data, off)[0]
        if min_off is None or off < min_off:
            min_off = off
        if max_off is None or off > max_off:
            max_off = off
    return vals, min_off, max_off


def _decode_footholds_from_tree(
    data: bytes,
    records: List[Tuple[int, ...]],
    names: List[str],
    roots: Dict[str, Dict[str, int]],
    records_end: int,
    pool_off: int,
) -> Tuple[List[Dict[str, int]], Tuple[int, int]]:
    """C-395c：按 WZJS 节点树 `slot` 直接解码全部 foothold（支持任意 24B/28B/32B 变长字段）。"""
    fh_root = roots.get("foothold")
    if not fh_root:
        return [], (0, 0)
    value_base = _resolve_int_value_base(data, records_end, pool_off)
    if value_base is None:
        return [], (0, 0)

    fh_rid = int(fh_root["record"])
    layers = {i for i, r in enumerate(records) if int(r[7]) == fh_rid}
    if not layers:
        return [], (0, 0)
    groups = {i for i, r in enumerate(records) if int(r[7]) in layers}
    if not groups:
        return [], (0, 0)
    leaves = [i for i, r in enumerate(records) if int(r[7]) in groups]
    if not leaves:
        return [], (0, 0)

    out: List[Dict[str, int]] = []
    min_off: Optional[int] = None
    max_off: Optional[int] = None

    for idx, li in enumerate(leaves):
        res = _read_node_int_children(data, records, names, li, value_base, pool_off)
        if res is None:
            return [], (0, 0)
        vals, lo, hi = res
        if not ("x1" in vals and "y1" in vals and "x2" in vals and "y2" in vals):
            return [], (0, 0)
        x1, y1, x2, y2 = vals["x1"], vals["y1"], vals["x2"], vals["y2"]
        pr = vals.get("prev", 0)
        nx = vals.get("next", 0)
        if not _foothold_valid((x1, y1, x2, y2, pr, nx)):
            return [], (0, 0)
        if lo is not None and (min_off is None or lo < min_off):
            min_off = lo
        if hi is not None and (max_off is None or hi > max_off):
            max_off = hi
        out.append({
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "prev": pr, "next": nx, "_order": idx,
        })

    if not out or min_off is None or max_off is None:
        return [], (0, 0)
    return out, (min_off, max_off + 4)


def _decode_ladders_from_tree(
    data: bytes,
    records: List[Tuple[int, ...]],
    names: List[str],
    roots: Dict[str, Dict[str, int]],
    records_end: int,
    pool_off: int,
) -> Tuple[List[Dict[str, int]], Tuple[int, int]]:
    """C-396：按 WZJS 节点树 `slot` 直接解码全部 ladderRope（零启发式）。"""
    ld_root = roots.get("ladderRope")
    if not ld_root:
        return [], (0, 0)
    value_base = _resolve_int_value_base(data, records_end, pool_off)
    if value_base is None:
        return [], (0, 0)

    ld_rid = int(ld_root["record"])
    leaves = [i for i, r in enumerate(records) if int(r[7]) == ld_rid]
    if not leaves:
        return [], (0, 0)

    items: List[Tuple[int, Dict[str, int]]] = []
    min_off: Optional[int] = None
    max_off: Optional[int] = None
    for li in leaves:
        res = _read_node_int_children(data, records, names, li, value_base, pool_off)
        if res is None:
            continue
        vals, lo, hi = res
        if not ("x" in vals and "y1" in vals and "y2" in vals):
            continue
        x, y1, y2 = vals["x"], vals["y1"], vals["y2"]
        page = vals.get("page", 1)
        uf = vals.get("uf", 0)
        is_ladder = vals.get("l", 0)
        if not (uf in (0, 1) and is_ladder in (0, 1) and y2 > y1):
            continue
        if not (-200000 <= x <= 200000 and -200000 <= y1 <= 200000 and -200000 <= y2 <= 200000):
            continue
        if lo is not None and (min_off is None or lo < min_off):
            min_off = lo
        if hi is not None and (max_off is None or hi > max_off):
            max_off = hi
        items.append((lo if lo is not None else li, {
            "x": x, "y1": y1, "y2": y2, "page": page,
            "uf": uf, "l": is_ladder,
        }))

    if not items or min_off is None or max_off is None:
        return [], (0, 0)
    items.sort(key=lambda pair: pair[0])
    out: List[Dict[str, int]] = []
    for i, (_off, item) in enumerate(items):
        item["_order"] = i
        out.append(item)
    return out, (min_off, max_off + 4)


def _read_string_pool(data: bytes) -> List[str]:
    """C-396：读取 WZJS 字符串值池（HDR_STR_COUNT=172 / POOL=176 / OFFSETS=180）。"""
    if len(data) < HDR_STR_OFFSETS + 4:
        return []
    cnt = _u32(data, HDR_STR_COUNT)
    pool_off = _u32(data, HDR_STR_POOL) + WZJS_OFFSET
    tab_off = _u32(data, HDR_STR_OFFSETS) + WZJS_OFFSET
    if not (0 < cnt < 500_000):
        return []
    if not (WZJS_OFFSET < pool_off < tab_off < len(data)):
        return []
    if tab_off + cnt * 4 > len(data):
        return []
    pool_len = tab_off - pool_off
    offsets = [_u32(data, tab_off + 4 * i) for i in range(cnt)]
    if tab_off + (cnt + 1) * 4 <= len(data):
        end_off = _u32(data, tab_off + 4 * cnt)
        if offsets[-1] <= end_off <= pool_len:
            offsets.append(end_off)
        else:
            offsets.append(pool_len)
    else:
        offsets.append(pool_len)
    out: List[str] = []
    for i in range(cnt):
        a, b = offsets[i], offsets[i + 1]
        if not (0 <= a <= b <= pool_len):
            out.append("")
            continue
        out.append(data[pool_off + a: pool_off + b].decode("utf-8", "replace"))
    return out


def _read_node_str_children(
    records: List[Tuple[int, ...]],
    names: List[str],
    node_idx: int,
    str_pool: Sequence[str],
) -> Dict[str, str]:
    """读取节点下全部 `type == 11` 的字符串子字段。"""
    if not str_pool:
        return {}
    n_rec = len(records)
    n_names = len(names)
    n_str = len(str_pool)
    leaf = records[node_idx]
    first_c = int(leaf[5])
    cnt = int(leaf[6])
    if first_c < 0 or cnt <= 0 or first_c + cnt > n_rec:
        return {}
    out: Dict[str, str] = {}
    for ci in range(first_c, first_c + cnt):
        crec = records[ci]
        if int(crec[2]) != 11:
            continue
        name_idx = int(crec[3])
        slot = int(crec[4])
        if 0 <= name_idx < n_names and 0 <= slot < n_str:
            out[names[name_idx]] = str_pool[slot]
    return out


def _decode_portals_from_tree(
    data: bytes,
    records: List[Tuple[int, ...]],
    names: List[str],
    roots: Dict[str, Dict[str, int]],
    records_end: int,
    pool_off: int,
    str_pool: Sequence[str] = (),
) -> Tuple[List[Dict[str, Any]], Tuple[int, int]]:
    """C-396：按 WZJS 节点树 `slot` 直接解码全部 portal（含 pn/tn 字符串）。"""
    pt_root = roots.get("portal")
    if not pt_root:
        return [], (0, 0)
    value_base = _resolve_int_value_base(data, records_end, pool_off)
    if value_base is None:
        return [], (0, 0)

    pt_rid = int(pt_root["record"])
    leaves = [i for i, r in enumerate(records) if int(r[7]) == pt_rid]
    if not leaves:
        return [], (0, 0)

    items: List[Tuple[int, Dict[str, Any]]] = []
    min_off: Optional[int] = None
    max_off: Optional[int] = None
    for li in leaves:
        res = _read_node_int_children(data, records, names, li, value_base, pool_off)
        if res is None:
            continue
        vals, lo, hi = res
        if not ("x" in vals and "y" in vals and "tm" in vals and "pt" in vals):
            continue
        x, y, tm, pt = vals["x"], vals["y"], vals["tm"], vals["pt"]
        if not _portal_valid((x, y, tm, pt)):
            continue
        svals = _read_node_str_children(records, names, li, str_pool) if str_pool else {}
        if lo is not None and (min_off is None or lo < min_off):
            min_off = lo
        if hi is not None and (max_off is None or hi > max_off):
            max_off = hi
        items.append((lo if lo is not None else li, {
            "x": x, "y": y, "tm": tm, "pt": pt,
            "pn": svals.get("pn", ""),
            "tn": svals.get("tn", ""),
        }))

    if not items or min_off is None or max_off is None:
        return [], (0, 0)
    items.sort(key=lambda pair: pair[0])
    out: List[Dict[str, Any]] = []
    for i, (_off, item) in enumerate(items):
        item["_order"] = i
        out.append(item)
    return out, (min_off, max_off + 4)


def _decode_life_from_tree(
    data: bytes,
    records: List[Tuple[int, ...]],
    names: List[str],
    roots: Dict[str, Dict[str, int]],
    records_end: int,
    pool_off: int,
    str_pool: Sequence[str],
) -> Tuple[List[Dict[str, int]], List[Dict[str, int]], bool]:
    """C-396：按 WZJS 节点树与字符串值池解码 `life` 节点，分离 mobs 与 npcs。"""
    life_root = roots.get("life")
    if not life_root:
        return [], [], True
    if not str_pool:
        return [], [], False
    value_base = _resolve_int_value_base(data, records_end, pool_off)
    if value_base is None:
        return [], [], False

    life_rid = int(life_root["record"])
    leaves = [i for i, r in enumerate(records) if int(r[7]) == life_rid]
    if not leaves:
        return [], [], True

    mobs: List[Dict[str, int]] = []
    npcs: List[Dict[str, int]] = []
    for li in leaves:
        res = _read_node_int_children(data, records, names, li, value_base, pool_off)
        vals = res[0] if res is not None else {}
        svals = _read_node_str_children(records, names, li, str_pool)
        ltype = str(svals.get("type") or "").strip().lower()
        raw_id = svals.get("id")
        if raw_id is None and "id" in vals:
            raw_id = str(vals["id"])
        try:
            entity_id = int(str(raw_id or "").strip())
        except ValueError:
            continue
        if entity_id <= 0:
            continue
        item: Dict[str, int] = {"id": entity_id}
        for k in ("x", "y", "cy", "rx0", "rx1", "fh", "f", "mobTime"):
            if k in vals:
                item[k] = int(vals[k])
        if ltype == "m":
            mobs.append(item)
        elif ltype == "n":
            npcs.append(item)
    return mobs, npcs, True


def _decode_minimap_from_tree(
    data: bytes,
    records: List[Tuple[int, ...]],
    names: List[str],
    roots: Dict[str, Dict[str, int]],
    records_end: int,
    pool_off: int,
) -> Dict[str, int]:
    """C-396：按 WZJS 节点树 `slot` 直接解码 miniMap 元数据。"""
    mm_root = roots.get("miniMap")
    if not mm_root:
        return {}
    value_base = _resolve_int_value_base(data, records_end, pool_off)
    if value_base is None:
        return {}
    res = _read_node_int_children(data, records, names, int(mm_root["record"]), value_base, pool_off)
    if res is None:
        return {}
    vals, _lo, _hi = res
    width = vals.get("width", 0)
    height = vals.get("height", 0)
    cx = vals.get("centerX", 0)
    cy = vals.get("centerY", 0)
    mag = vals.get("mag", vals.get("magnification", 0))
    if not (0 < width <= 100000 and 0 < height <= 100000 and 0 < mag <= 64):
        return {}
    return {
        "width": width,
        "height": height,
        "centerX": cx,
        "centerY": cy,
        "magnification": mag,
    }


def _read_short_names(data: bytes, pool_off: int, tab_off: int) -> List[str]:
    """读短名池。

    布局：`[池字符串][偏移表]`。偏移表可能分两段（主表 + 以 0 分隔的尾表），
    两段合起来才是全部名字（104040000 实测 369 + 15 = 384）。
    """
    vals: List[int] = []
    p = tab_off
    if p + 4 > len(data):
        return []
    if _u32(data, p) != 0 and p + 8 <= len(data) and _u32(data, p + 4) == 0:
        p += 4          # 某些图在表前有 4 字节 pad
    while p + 4 <= len(data):
        v = _u32(data, p)
        if vals and v <= vals[-1]:
            break
        vals.append(v)
        p += 4
    # 尾表：主表后可能有 0 分隔的第二段
    if p + 4 <= len(data) and _u32(data, p) == 0:
        q = p + 4
        tail: List[int] = []
        while q + 4 <= len(data):
            v = _u32(data, q)
            if tail and v <= tail[-1]:
                break
            if v == 0:
                break
            tail.append(v)
            q += 4
        if tail and (not vals or tail[0] > vals[-1]):
            vals.extend(tail)
    if len(vals) < 2:
        return []
    names: List[str] = []
    for i, off in enumerate(vals):
        nxt = vals[i + 1] if i + 1 < len(vals) else off + 2
        raw = data[pool_off + off: pool_off + nxt]
        names.append(raw.decode("utf-8", "replace"))
    return names


def _foothold_valid(f: Sequence[int]) -> bool:
    x1, y1, x2, y2, pr, nx = f
    if not (-200000 <= x1 <= 200000 and -200000 <= y1 <= 200000):
        return False
    if not (-200000 <= x2 <= 200000 and -200000 <= y2 <= 200000):
        return False
    return 0 <= pr <= 1000000 and 0 <= nx <= 1000000


def _is_foothold_junk(f: Sequence[int]) -> bool:
    """首条垃圾判定：索引表/填充/单值被误当成 foothold 的典型形态。

    实测 211040000 块首条是 (-85, 1, 0, 0, 0, 0)，属于前一段数据的尾巴；
    真实 foothold 不会同时出现 `x2 = y2 = 0`。
    """
    x1, y1, x2, y2, pr, nx = f
    if pr == 0 and nx == 0 and x1 == 0 and y1 == 0 and abs(x2) + abs(y2) < 1000:
        return True
    if x2 == 0 and y2 == 0 and abs(x1) + abs(y1) < 1000:
        return True
    return False


def _is_likely_back_tail(f: Sequence[int]) -> bool:
    """识别紧邻 foothold 前方的 back 背景层尾部伪记录（如 (-100,-100,2,0)、(0,0,25,0)、(0,0,9,3)）。"""
    if _is_foothold_junk(f):
        return True
    x1, y1, x2, y2, _pr, _nx = f
    if x1 == 0 and y1 == 0 and abs(x2) <= 100 and abs(y2) <= 100:
        return True
    if y2 == 0 and abs(x2) <= 5 and abs(x1) <= 200 and abs(y1) <= 200:
        return True
    return False


def _foothold_geom_ok(f: Sequence[int]) -> bool:
    """判断单条 foothold 是否符合真实地形段几何（水平 / 垂直墙 / 合理斜坡，且非 back 伪尾）。"""
    if _is_likely_back_tail(f):
        return False
    x1, y1, x2, y2 = f[0], f[1], f[2], f[3]
    dx = abs(x2 - x1)
    dy = abs(y2 - y1)
    if dy == 0 and dx > 0:
        return True
    if dx == 0 and dy > 0:
        return True
    return dx >= 10 and dy <= dx * 2


def _foothold_block_score(
    recs: List[Tuple[int, ...]],
    expected_count: Optional[int],
) -> Tuple[int, int, int, int, int, float]:
    """评估候选 foothold 块质量（C-395b：抑制 tile/obj 块与 4~8B 错位块抢占真 foothold）。

    返回比较元组：`(high_q, fits_exp, q_bucket, n, connected, q_score)`。
    """
    n = len(recs)
    starts = {(r[0], r[1]) for r in recs if not (r[0] == 0 and r[1] == 0)}
    ends = {(r[2], r[3]) for r in recs if not (r[2] == 0 and r[3] == 0)}
    connected = sum(
        1 for r in recs if (r[2], r[3]) in starts or (r[0], r[1]) in ends
    )
    conn_ratio = connected / n
    geom_ratio = sum(1 for r in recs if _foothold_geom_ok(r)) / n
    link_lim = max(n, expected_count or n) * 4 + 50
    link_ok = sum(
        1 for r in recs if 0 <= r[4] <= link_lim and 0 <= r[5] <= link_lim
    ) / n
    small_xy = sum(
        1 for r in recs for v in r[:4] if 0 <= v <= 6
    ) / (4 * n)
    q_score = geom_ratio + conn_ratio + link_ok - 2.0 * small_xy
    high_q = int(
        conn_ratio >= 0.45
        and geom_ratio >= 0.55
        and small_xy <= 0.15
        and link_ok >= 0.70
    )
    fits_exp = int(expected_count is not None and n >= expected_count)
    # 0.25 分桶：高质量块内部避免 2.91(n=37) 压过 2.90(n=50)
    q_bucket = int(round(q_score * 4.0))
    return (high_q, fits_exp, q_bucket, n, connected, q_score)


def _is_shifted_force_head_pair(
    r0: Tuple[int, ...],
    r1: Tuple[int, ...],
) -> bool:
    """识别紧邻在 24B foothold 主体前的两条 28B(`force=1`)错位残尾。

    实测 211041200/211041300/211041400 均出现：
      r0 = (..., 1, x_next)   # r0[4]==1, r0[5]==x_next
      r1 = (y_prev, x_next, y_next, ..., 1)  # r1[1]==r0[5] 且 r1[5]==1
    """
    return (
        r0[4] == 1
        and r1[5] == 1
        and r0[5] == r1[1]
        and abs(r0[5]) >= 50
    )


def _strip_leading_isolated_noise(
    recs: List[Tuple[int, ...]],
    s: int,
    max_strip: int = 8,
) -> Tuple[List[Tuple[int, ...]], int]:
    """C-395b：兜底剥离前导孤立伪记录（back 尾巴 / 28B force=1 残尾 / 非地形孤立头）。"""
    stripped = 0
    while stripped < max_strip and len(recs) > 2:
        if len(recs) >= 4 and _is_shifted_force_head_pair(recs[0], recs[1]):
            body_pts = set()
            for r in recs[2:]:
                if _is_likely_back_tail(r):
                    continue
                if not (r[0] == 0 and r[1] == 0):
                    body_pts.add((r[0], r[1]))
                if not (r[2] == 0 and r[3] == 0):
                    body_pts.add((r[2], r[3]))
            pts01 = {(recs[0][0], recs[0][1]), (recs[0][2], recs[0][3]),
                     (recs[1][0], recs[1][1]), (recs[1][2], recs[1][3])}
            pts01.discard((0, 0))
            if not (pts01 & body_pts):
                recs = recs[2:]
                s += 48
                stripped += 2
                continue
        head = recs[0]
        if not _is_likely_back_tail(head) and _foothold_geom_ok(head):
            break
        body_pts = set()
        for r in recs[1:]:
            if _is_likely_back_tail(r):
                continue
            if not (r[0] == 0 and r[1] == 0):
                body_pts.add((r[0], r[1]))
            if not (r[2] == 0 and r[3] == 0):
                body_pts.add((r[2], r[3]))
        p1 = (head[0], head[1])
        p2 = (head[2], head[3])
        if (p1 in body_pts and p1 != (0, 0)) or (p2 in body_pts and p2 != (0, 0)):
            break
        recs = recs[1:]
        s += 24
        stripped += 1
    return recs, s


def _trim_foothold_window(
    recs: List[Tuple[int, ...]],
    expected_count: int,
) -> int:
    """当扫描到的连续段比节点树真实 foothold 数多出几条时，选出最优窗口起点 shift。"""
    n = len(recs)
    excess = n - expected_count
    if excess <= 0:
        return 0
    best_score: Optional[Tuple[int, int, int]] = None
    best_shift = excess
    for shift in range(excess + 1):
        win = recs[shift: shift + expected_count]
        non_junk = sum(0 if _is_likely_back_tail(r) else 1 for r in win)
        starts = {(r[0], r[1]) for r in win}
        ends = {(r[2], r[3]) for r in win}
        connected = sum(1 for r in win if (r[2], r[3]) in starts or (r[0], r[1]) in ends)
        # 优先级：无杂项 > 端点连通度高 > 优先裁掉前导 back 尾巴（shift 更大）
        score = (non_junk, connected, shift)
        if best_score is None or score > best_score:
            best_score = score
            best_shift = shift
    return best_shift


def _scan_footholds(
    data: bytes,
    start: int,
    end: int,
    *,
    expected_count: Optional[int] = None,
) -> Tuple[List[Dict[str, int]], Tuple[int, int]]:
    """在值区里定位 foothold 块（C-395 / C-395b：几何质量打分 + 窗口裁切 + 前导孤立伪记录剥离）。

    判据：24 字节一组，坐标/链字段在合理范围；块内「段长」中位数 ≥ 15
    （真实 foothold 段长为 0 或 15 的倍数，索引表差值只有 1~2）。
    """
    if expected_count is not None and expected_count <= 0:
        return [], (0, 0)
    best_score: Optional[Tuple[int, int, int, int, int, float]] = None
    best: Optional[Tuple[int, int]] = None   # (length, pos)
    seen_end = set()
    for s in range(start, end - 24 * 8, 4):
        if _is_foothold_junk(struct.unpack_from("<6i", data, s)):
            continue
        n = 0
        p = s
        while p + 24 <= end:
            f = struct.unpack_from("<6i", data, p)
            if not _foothold_valid(f):
                break
            n += 1
            p += 24
        if n < 8 or (p, s % 24) in seen_end:
            continue
        seen_end.add((p, s % 24))
        recs = [struct.unpack_from("<6i", data, s + 24 * i) for i in range(n)]
        med = statistics.median(max(abs(r[2] - r[0]), abs(r[3] - r[1])) for r in recs)
        if med < 15:
            continue
        eval_recs = recs
        if expected_count is not None and 0 < expected_count < n:
            shift = _trim_foothold_window(recs, expected_count)
            eval_recs = recs[shift: shift + expected_count]
        score = _foothold_block_score(eval_recs, expected_count)
        if best_score is None or score > best_score:
            best_score = score
            best = (n, s)
    if best is None:
        return [], (0, 0)
    n, s = best
    recs = [struct.unpack_from("<6i", data, s + 24 * i) for i in range(n)]
    if expected_count is not None and 0 < expected_count < n:
        shift = _trim_foothold_window(recs, expected_count)
        s += 24 * shift
        recs = recs[shift: shift + expected_count]
    recs, s = _strip_leading_isolated_noise(recs, s)
    n = len(recs)
    out = []
    for i, (x1, y1, x2, y2, pr, nx) in enumerate(recs):
        out.append({"x1": x1, "y1": y1, "x2": x2, "y2": y2,
                    "prev": pr, "next": nx, "_order": i})
    return out, (s, s + 24 * n)


def _portal_valid(f: Sequence[int]) -> bool:
    x, y, tm, pt = f
    if not (-200000 <= x <= 200000 and -200000 <= y <= 200000):
        return False
    if not (0 <= pt <= 20):
        return False
    return tm == 999999999 or 100000000 <= tm <= 999999999


def _scan_portals(data: bytes, start: int, end: int) -> Tuple[List[Dict[str, int]], Tuple[int, int]]:
    best: Optional[Tuple[int, int]] = None
    for s in range(start, end - 16 * 3, 4):
        n = 0
        p = s
        while p + 16 <= end:
            if not _portal_valid(struct.unpack_from("<4i", data, p)):
                break
            n += 1
            p += 16
        if n >= 3 and (best is None or n > best[0]):
            best = (n, s)
    if best is None:
        return [], (0, 0)
    n, s = best
    out = []
    for i in range(n):
        x, y, tm, pt = struct.unpack_from("<4i", data, s + 16 * i)
        out.append({"x": x, "y": y, "tm": tm, "pt": pt, "_order": i})
    return out, (s, s + 16 * n)


def _ladder_valid(f: Sequence[int]) -> bool:
    # C-395 实测（101030110/101030111/211040000）：WZJS 绳梯记录真实布局为
    # `(uf, l, x, y1, y2, page)`，前两个 int32 必为 0/1 布尔标志。
    uf, is_ladder, x, y1, y2, page = f
    if uf not in (0, 1) or is_ladder not in (0, 1):
        return False
    if not (-200000 <= x <= 200000 and -200000 <= y1 <= 200000 and -200000 <= y2 <= 200000):
        return False
    # 绳梯恒满足上端 y1 < 下端 y2，且长度在合理区间（防 4 字节错位吞进 page）
    if not (15 <= (y2 - y1) <= 5000):
        return False
    # page 实测出现 1..5（211040000 有 page=4/5），不是固定 1..3
    return 1 <= page <= 8


def _overlaps_any(a: int, b: int, spans: Sequence[Tuple[int, int]]) -> bool:
    for ea, eb in spans:
        if eb > ea and a < eb and b > ea:
            return True
    return False


def _rope_in_bounds(x: int, y1: int, y2: int, fh_bounds: Optional[Tuple[int, int, int, int]],
                    margin: int = 120) -> bool:
    if fh_bounds is None:
        return True
    xmin, xmax, ymin, ymax = fh_bounds
    return (xmin - margin <= x <= xmax + margin
            and y1 >= ymin - margin and y2 <= ymax + margin)


def _rope_fh_snap(
    x: int,
    y1: int,
    y2: int,
    horiz_fhs: Sequence[Tuple[int, int, int]],
    x_tol: int = 40,
    y_tol: int = 35,
) -> int:
    """统计绳梯上下两端 (x, y1)/(x, y2) 各有几端贴合水平平台（0/1/2）。"""
    top_ok = False
    bot_ok = False
    for xlo, xhi, y in horiz_fhs:
        if xlo - x_tol <= x <= xhi + x_tol:
            if not top_ok and abs(y - y1) <= y_tol:
                top_ok = True
            if not bot_ok and abs(y - y2) <= y_tol:
                bot_ok = True
            if top_ok and bot_ok:
                return 2
    return int(top_ok) + int(bot_ok)


def _scan_ladders(
    data: bytes,
    start: int,
    end: int,
    *,
    expected_count: Optional[int] = None,
    exclude_spans: Sequence[Tuple[int, int]] = (),
    fh_bounds: Optional[Tuple[int, int, int, int]] = None,
    horiz_fhs: Sequence[Tuple[int, int, int]] = (),
) -> Tuple[List[Dict[str, int]], Tuple[int, int]]:
    """定位值区中的 ladderRope 块（C-395：按真实 `(uf, l, x, y1, y2, page)` 布局 + 平台端点贴合打分）。"""
    if expected_count is not None and expected_count <= 0:
        return [], (0, 0)
    min_n = 1 if expected_count == 1 else 2
    best_score: Optional[Tuple[int, int, int, int, int]] = None
    best_pos: Optional[Tuple[int, int]] = None
    limit = end - 24 * min_n
    for s in range(start, limit + 1, 4):
        if _overlaps_any(s, s + 24, exclude_spans):
            continue
        n = 0
        p = s
        snap_hits = 0
        in_bounds = 0
        nonzero_x = 0
        while p + 24 <= end:
            if expected_count is not None and n >= expected_count:
                break
            if _overlaps_any(p, p + 24, exclude_spans):
                break
            rec = struct.unpack_from("<6i", data, p)
            if not _ladder_valid(rec):
                break
            if horiz_fhs:
                snap_hits += _rope_fh_snap(rec[2], rec[3], rec[4], horiz_fhs)
            if _rope_in_bounds(rec[2], rec[3], rec[4], fh_bounds):
                in_bounds += 1
            if rec[2] != 0:
                nonzero_x += 1
            n += 1
            p += 24
        if n < min_n:
            continue
        if fh_bounds is not None and in_bounds == 0:
            continue
        exact = 1 if (expected_count is not None and n == expected_count) else 0
        score = (exact, snap_hits, in_bounds, nonzero_x, n)
        if best_score is None or score > best_score:
            best_score = score
            best_pos = (n, s)
    if best_pos is None:
        # C-395c 兜底：若存在期望绳梯数但严格 fh_bounds 过滤无命中（极端高绳/孤岛图），
        # 放宽边界约束再扫一次，避免绳梯归零。
        if fh_bounds is not None and expected_count is not None and expected_count > 0:
            return _scan_ladders(
                data, start, end,
                expected_count=expected_count,
                exclude_spans=exclude_spans,
                fh_bounds=None,
                horiz_fhs=(),
            )
        return [], (0, 0)
    n, s = best_pos
    out = []
    for i in range(n):
        uf, is_ladder, x, y1, y2, page = struct.unpack_from("<6i", data, s + 24 * i)
        out.append({"x": x, "y1": y1, "y2": y2, "page": page,
                    "uf": uf, "l": is_ladder, "_order": i})
    return out, (s, s + 24 * n)


def _read_minimap(data: bytes, portal_start: int) -> Dict[str, int]:
    """小地图元数据紧挨在 portal 值区之前：6 个 int (width,height,centerX,centerY,mag,pad)。"""
    if portal_start < 24:
        return {}
    vals = [_i32(data, portal_start - 24 + 4 * i) for i in range(6)]
    width, height, cx, cy, mag = vals[0], vals[1], vals[2], vals[3], vals[4]
    if not (0 < width <= 100000 and 0 < height <= 100000):
        return {}
    if not (0 < mag <= 64):
        return {}
    return {"width": width, "height": height,
            "centerX": cx, "centerY": cy, "magnification": mag}


def _infer_links(footholds: List[Dict[str, int]], tol: int = 20) -> None:
    """按几何衔接重建 prev/next。

    WZJS 不保存 foothold 的 id，`prev/next` 里的旧 id 空间与记录顺序无对应关系
    （实测 104040000 的互指率只有 2%），所以这里用端点衔接推断：
    右端点 (x2,y2) 与另一段左端点 (x1,y1) 距离 ≤ tol 就认为可续接。
    """
    n = len(footholds)
    for i, f in enumerate(footholds):
        f["id"] = i + 1
    for f in footholds:
        f["prev"] = 0
        f["next"] = 0
    for i, f in enumerate(footholds):
        best_nx = (tol + 1, 0)
        best_pr = (tol + 1, 0)
        for j, g in enumerate(footholds):
            if i == j:
                continue
            dn = max(abs(g["x1"] - f["x2"]), abs(g["y1"] - f["y2"]))
            dp = max(abs(g["x2"] - f["x1"]), abs(g["y2"] - f["y1"]))
            if dn <= tol and dn < best_nx[0]:
                best_nx = (dn, j + 1)
            if dp <= tol and dp < best_pr[0]:
                best_pr = (dn + 0, j + 1)
        f["next"] = best_nx[1]
        f["prev"] = best_pr[1]


def _alias_padded(table: Dict[str, Any]) -> Dict[str, Any]:
    """给"零填充的 9 位数字名"建一个去零别名（C-278）。

    实测：bundle 里除 `101000000` 这类标准 id，还存在 `001000000` / `000020000` 这种
    **补零到 9 位**的资源名。`int("001000000")` 会变成 `1000000`，若只按去零后的
    字符串回查就永远命中不到（本轮 40 张里 26 张"地图不存在"就是这么来的）。
    """
    for key in list(table.keys()):
        if len(key) == 9 and key.isdigit():
            alias = str(int(key))
            if alias != key:
                table.setdefault(alias, table[key])
    return table


class UnityMapReader:
    """从怀旧服（Unity）客户端读取地图，接口对齐 `WzMapReader`。"""

    def __init__(self, client_root: str):
        self.root = os.path.abspath(client_root)
        self.bundle_path = find_json_bundle(self.root)
        self._env = None
        self._objects: Optional[Dict[str, Any]] = None
        self._canvas_env = None
        self._canvas_objects: Optional[Dict[str, Any]] = None
        self._cache: Dict[int, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    # ---- bundle ----
    def _env_objects(self) -> Dict[str, Any]:
        if self._objects is not None:
            return self._objects
        try:
            import UnityPy  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover - 只在缺少依赖时触发
            raise WzjsReadError("缺少 UnityPy，无法读取 Unity 客户端 bundle") from exc
        env = UnityPy.load(self.bundle_path)
        table: Dict[str, Any] = {}
        for obj in env.objects:
            if obj.type.name != "MonoBehaviour":
                continue
            try:
                name = obj.peek_name()
            except Exception:  # noqa: BLE001
                continue
            base = os.path.basename(name or "")
            if base and base not in table:
                table[base] = obj
        _alias_padded(table)
        self._env = env
        self._objects = table
        return table

    def list_map_ids(self) -> List[int]:
        ids = []
        for name in self._env_objects():
            if name.isdigit() and len(name) == 9:
                ids.append(int(name))
        return sorted(ids)

    def has_map(self, map_id: int) -> bool:
        return str(int(map_id)) in self._env_objects()

    def life_count(self, map_id: int) -> int:
        """该图 `life` 条目数（怪 + NPC）；**不扫值区**，约 10ms（D-227 / C-278）。"""
        map_id = int(map_id)
        cached = self._cache.get(map_id)
        if cached is not None:
            return int(cached.get("life_count") or 0)
        obj = self._env_objects().get(str(map_id))
        if obj is None:
            raise FileNotFoundError(f"怀旧服客户端里没有地图 {map_id}")
        return int(parse_wzjs_meta(bytes(obj.get_raw_data()))["life_count"])

    def load_map(self, map_id: int, with_canvas: bool = False) -> Dict[str, Any]:
        map_id = int(map_id)
        with self._lock:
            cached = self._cache.get(map_id)
            if cached is not None:
                if with_canvas and "canvas" not in cached.get("miniMap", {}):
                    canvas = self._load_canvas(map_id)
                    if canvas:
                        cached["miniMap"].update(canvas["meta"])
                        cached["miniMap"]["canvas"] = canvas["png_b64"]
                return cached
            obj = self._env_objects().get(str(map_id))
            if obj is None:
                raise FileNotFoundError(f"怀旧服客户端里没有地图 {map_id}")
            raw = obj.get_raw_data()
            parsed = parse_wzjs(bytes(raw))
            payload = _to_map_dict(parsed, map_id, self.bundle_path)
            if with_canvas:
                canvas = self._load_canvas(map_id)
                if canvas:
                    payload["miniMap"].update(canvas["meta"])
                    payload["miniMap"]["canvas"] = canvas["png_b64"]
            self._cache[map_id] = payload
            return payload

    # ---- C-341：Obj 放置（图层里的 oS/l0/l1/l2 + x/y/z）----
    OBJ_KEYS = ("oS", "l0", "l1", "l2", "x", "y", "z")

    def _record_children(self, records: List[Tuple[int, ...]], rid: int) -> List[int]:
        """按 [父记录下标] 取子记录（records[i][7] == rid）。"""
        out = []
        for i, r in enumerate(records):
            try:
                if int(r[7]) == int(rid):
                    out.append(i)
            except (IndexError, TypeError, ValueError):
                continue
        return out

    def _record_value(self, data: bytes, parsed: Dict[str, Any], rec) -> Any:
        """把一条记录的"值槽位"解出来：能当短名索引就当字符串，否则按 int32 读。"""
        names = parsed.get("names") or []
        va = parsed.get("value_area") or (0, 0)
        slot = int(rec[4])
        if slot < 0:
            return None
        # ① 短名池索引（字符串值：oS / l0 / l1 / l2）
        if 0 <= slot < len(names) and names[slot]:
            return names[slot]
        # ② 值区 int32（x / y / z）
        try:
            off = int(va[0]) + slot * 4
            if 0 <= off <= len(data) - 4:
                return struct.unpack_from("<i", data, off)[0]
        except Exception:
            return None
        return None

    def load_objects(self, map_id: int,
                     bounds: Optional[Tuple[float, float, float, float]] = None
                     ) -> List[Dict[str, Any]]:
        """解析该图的 Obj 放置列表：``[{oS,l0,l1,l2,x,y,z,raw}]``。

        只读 bundle 内存字节；节点树按 WZJS 记录的 `[名字索引] / [父记录下标]` 关系遍历。
        解析不出 `oS/l0/l1/l2` 的条目会被丢弃（宁可留空也不猜）。
        """
        map_id = int(map_id)
        obj = self._env_objects().get(str(map_id))
        if obj is None:
            return []
        try:
            data = bytes(obj.get_raw_data())
            parsed = parse_wzjs(data)
        except Exception:
            return []
        names = parsed.get("names") or []
        records = parsed.get("records") or []
        if "obj" not in names:
            return []
        obj_name_idx = names.index("obj")
        # 取"子节点最多"的 obj 记录作为图层容器
        cands = [ri for ri, r in enumerate(records) if int(r[3]) == obj_name_idx]
        if not cands:
            return []
        cands.sort(key=lambda ri: int(records[ri][6]), reverse=True)
        container = cands[0]
        out: List[Dict[str, Any]] = []
        for layer in self._record_children(records, container):
            item: Dict[str, Any] = {}
            # 图层节点自身的属性
            for ch in self._record_children(records, layer):
                try:
                    nm = names[int(records[ch][3])]
                except (IndexError, TypeError, ValueError):
                    continue
                if nm in self.OBJ_KEYS:
                    item[nm] = self._record_value(data, parsed, records[ch])
                elif nm in ("obj", "obj0", "obj1") and isinstance(item, dict):
                    pass
            # 没有 oS 的图层跳到下一层再找（obj 内可能再套一层）
            if "oS" not in item:
                for sub in self._record_children(records, layer):
                    for ch in self._record_children(records, sub):
                        try:
                            nm = names[int(records[ch][3])]
                        except (IndexError, TypeError, ValueError):
                            continue
                        if nm in self.OBJ_KEYS and nm not in item:
                            item[nm] = self._record_value(data, parsed, records[ch])
            if "oS" not in item:
                continue
            def _i(v, d=0):
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return d
            rec = {"oS": str(item.get("oS") or ""),
                   "l0": str(item.get("l0") or ""),
                   "l1": str(item.get("l1") or ""),
                   "l2": str(item.get("l2") or ""),
                   "x": _i(item.get("x")), "y": _i(item.get("y")),
                   "z": _i(item.get("z")), "layer": int(layer)}
            # C-341：**严格校验**。WZJS 的值编码还没完全解出来时，按名字索引猜出来的
            # 字符串/整数看着"像模像样"但其实是错的（实测把地图 ID 当成 oS）。
            # 宁可返回空（工具侧就留空走兜底），也绝不把错数据写进索引。
            if not self._obj_record_sane(rec, map_id, bounds):
                continue
            out.append(rec)
        if not out:
            self._last_obj_error = ("WZJS 值编码未解：obj 记录的 oS/x 不通过合理性校验"
                                    "（见 D-288，宁可留空）")
        else:
            self._last_obj_error = ""
        return out

    _OBJ_TOKEN_RE = re.compile(r"^[0-9A-Za-z_]{1,32}$")

    def _obj_record_sane(self, rec: Dict[str, Any], map_id: int,
                         bounds: Optional[Tuple[float, float, float, float]] = None) -> bool:
        """Obj 记录合理性：键是短 token、坐标在合理范围、oS 不等于地图 ID。"""
        try:
            for k in ("oS", "l0", "l1", "l2"):
                v = str(rec.get(k) or "")
                if not self._OBJ_TOKEN_RE.fullmatch(v):
                    return False
                if v.isdigit() and int(v) >= 10_000_000:      # 地图 ID 被误当 oS/l*
                    return False
            if str(rec.get("oS")) == str(int(map_id)):
                return False
            x, y = int(rec.get("x") or 0), int(rec.get("y") or 0)
            if not (-100_000 <= x <= 100_000 and -100_000 <= y <= 100_000):
                return False
            # 图上 Obj 的 x 分布应与 foothold 范围同量级（差太远说明解错）
            if abs(x) > 20_000 and abs(x) > 10 * max(1, abs(y)):
                return False
            # C-341：**包围盒校验**（最有效的一条）。Obj 必须落在这张图梯绳的
            # x/y 范围 ±400px 内；WZJS 值编码没解对时，解出来的坐标会散落在
            # 完全无关的位置（实测把 y=105 塞进 y∈[-755,-419] 的雪地图）。
            if bounds is not None:
                x0, x1, y0, y1 = bounds
                if not (x0 - 400 <= x <= x1 + 400):
                    return False
                if not (y0 - 400 <= y <= y1 + 400):
                    return False
            # 单字符 oS 基本是名字池错位（真实贴图键至少两位）
            if len(str(rec.get("oS") or "")) < 2:
                return False
        except (TypeError, ValueError):
            return False
        return True

    # ---- 小地图贴图（图集里按 alpha 裁边）----
    def _canvas_objects_map(self) -> Dict[str, Any]:
        if self._canvas_objects is not None:
            return self._canvas_objects
        try:
            import UnityPy  # noqa: PLC0415
        except ImportError:  # pragma: no cover
            return {}
        bundle = _find_spritesheet_bundle(self.root)
        if not bundle:
            self._canvas_objects = {}
            return self._canvas_objects
        env = UnityPy.load(bundle)
        table: Dict[str, Any] = {}
        for obj in env.objects:
            if obj.type.name != "Texture2D":
                continue
            try:
                name = obj.peek_name()
            except Exception:  # noqa: BLE001
                continue
            if name and name.endswith("_0") and name[:-2].isdigit():
                table[name[:-2]] = obj
        _alias_padded(table)
        self._canvas_env = env
        self._canvas_objects = table
        return table

    def _load_canvas(self, map_id: int) -> Optional[Dict[str, Any]]:
        obj = self._canvas_objects_map().get(str(int(map_id)))
        if obj is None:
            return None
        try:
            import base64  # noqa: PLC0415
            import io  # noqa: PLC0415
            from PIL import Image  # noqa: PLC0415

            tex = obj.read()
            img = tex.image
            if img.mode != "RGBA":
                img = img.convert("RGBA")
            bbox = img.getbbox()
            if not bbox:
                return None
            crop = img.crop(bbox)
            # 透明底合成到黑底：下游黄点/轮廓识别按 WZ 的黑底白线处理
            flat = Image.new("RGB", crop.size, (0, 0, 0))
            flat.paste(crop, mask=crop.split()[3])
            buf = io.BytesIO()
            flat.save(buf, format="PNG")
            return {
                "png_b64": base64.b64encode(buf.getvalue()).decode("ascii"),
                "meta": {"canvasWidth": flat.width, "canvasHeight": flat.height,
                         "_canvas_bbox": list(bbox)},
            }
        except Exception:  # noqa: BLE001
            return None


def _to_map_dict(parsed: Dict[str, Any], map_id: int, source: str) -> Dict[str, Any]:
    footholds = [dict(f) for f in parsed["footholds"]]
    _infer_links(footholds)
    for f in footholds:
        f.pop("_order", None)

    ropes = []
    for i, r in enumerate(parsed["ladder_ropes"]):
        ropes.append({"id": i + 1, "x": r["x"], "y1": r["y1"], "y2": r["y2"],
                      "page": r["page"], "uf": r["uf"], "l": r["l"],
                      "isLadder": bool(r["l"])})
    portals = []
    for i, p in enumerate(parsed["portals"]):
        pn = str(p.get("pn") or "")
        tn = str(p.get("tn") or "")
        portals.append({"id": i, "x": p["x"], "y": p["y"], "tm": p["tm"], "pt": p["pt"],
                        "pn": pn, "tn": tn, "toMap": p["tm"], "toName": tn,
                        "portalName": pn, "type": p["pt"]})

    mini = dict(parsed["mini_map"])
    mini.setdefault("canvasWidth", 0)
    mini.setdefault("canvasHeight", 0)

    mobs = [dict(m) for m in (parsed.get("mobs") or [])]
    npcs = [dict(n) for n in (parsed.get("npcs") or [])]
    life_decoded = bool(parsed.get("life_decoded", False))

    return {
        "id": map_id,
        "name": f"Map_{map_id}",
        "streetName": "UNITY",
        "backgroundMusic": "",
        "returnMap": 999999999,
        "isReturnMap": False,
        "isTown": False,
        "mapMark": "",
        "mobRate": 1.0,
        "miniMap": mini,
        "vrBounds": None,
        "footholds": footholds,
        "ladderRopes": ropes,
        "portals": portals,
        "mobs": mobs,
        "npcs": npcs,
        "life_count": int(parsed.get("life_count") or 0),
        "_life_decoded": life_decoded,
        "_source": "unity_wzjs",
        "_source_path": source,
    }
