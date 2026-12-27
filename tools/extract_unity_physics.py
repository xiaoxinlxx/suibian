"""tools/extract_unity_physics.py - 从 Unity 实际端 json_*.bundle 提取 Physics.wzjson 物理常量。

用法：
  .venv\\Scripts\\python.exe tools\\extract_unity_physics.py
  .venv\\Scripts\\python.exe tools\\extract_unity_physics.py --client-root "D:\\MXD\\冒险岛online"
"""
from __future__ import annotations

import argparse
import json
import os
import struct
import sys
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.vision.unity_map_reader import (
    HDR_INT_VALUES,
    HDR_NODE_COUNT,
    HDR_SHORTNAME_POOL,
    HDR_STR_COUNT,
    HDR_STR_OFFSETS,
    HDR_STR_POOL,
    RECORD_SIZE,
    WZJS_MAGIC,
    WZJS_OFFSET,
    _read_short_names,
    _read_string_pool,
    _u32,
    find_json_bundle,
)


def _find_wzjs_offset(data: bytes) -> Optional[int]:
    if len(data) >= WZJS_OFFSET + 8 and data[WZJS_OFFSET:WZJS_OFFSET + 4] == WZJS_MAGIC:
        return WZJS_OFFSET
    idx = data.find(WZJS_MAGIC)
    return idx if idx >= 0 else None


def _decode_wzjs_generic(data: bytes) -> Dict[str, Any]:
    """通用 WZJS 节点树解码（支持 int32 / float32 / float64 / string 值区）。"""
    off0 = _find_wzjs_offset(data)
    if off0 is None:
        # 兜底：检查是否直接是 UTF-8 JSON 文本
        text = data.decode("utf-8", errors="ignore")
        pos = text.find("{")
        if pos >= 0:
            try:
                return {"format": "plain_json", "values": json.loads(text[pos:])}
            except Exception:
                pass
        raise RuntimeError(f"未找到 WZJS 魔数且非明文 JSON（长度={len(data)}，前32B={data[:32].hex()}）")

    # 相对 WZJS_OFFSET (0xBC) 的偏移表（头在 off0 - 0x90..off0 之间）
    hdr_shift = off0 - WZJS_OFFSET
    header_u32 = [
        _u32(data, hdr_shift + i)
        for i in range(40, min(off0, hdr_shift + 188), 4)
    ]

    version = _u32(data, off0 + 4)
    node_count = _u32(data, hdr_shift + HDR_NODE_COUNT)
    records_end = off0 + RECORD_SIZE * node_count
    pool_off = _u32(data, hdr_shift + HDR_SHORTNAME_POOL) + off0
    pool_end = _u32(data, hdr_shift + 156) + off0

    records = [
        struct.unpack_from("<8i", data, off0 + RECORD_SIZE * i)
        for i in range(node_count)
    ]
    names = _read_short_names(data, pool_off, pool_end)
    str_pool = _read_string_pool(data) if hdr_shift == 0 else []

    # 收集头里所有指向 [records_end, pool_off) 之间的值区基址
    # 常见类型：6=int32, 7=int64?, 8=float32, 9=float64, 10=string (不同版本可能略有差异)
    int_base = off0 + _u32(data, hdr_shift + HDR_INT_VALUES)
    # 解析头部每 12B/8B 组中的偏移表（44..184 范围）
    hdr_pairs: List[Tuple[int, int]] = []
    for h_off in range(44, 184, 4):
        if hdr_shift + h_off + 4 <= len(data):
            hdr_pairs.append((h_off, _u32(data, hdr_shift + h_off)))

    # 根据各节点 type 统计最大 slot，反推各类型值区基址
    type_slots: Dict[int, List[int]] = {}
    for rec in records:
        t = int(rec[2])
        s = int(rec[4])
        if s >= 0:
            type_slots.setdefault(t, []).append(s)

    # WZJS v5 头布局常见偏移（相对 off0）：
    # 60/64: int32 count/off; 76/80 or 84/88: float/double count/off
    # 先把所有值区候选偏移按 (off_in_header, count, rel_off) 打印出来，方便 100% 精准确认
    section_candidates: List[Dict[str, Any]] = []
    for h_off in range(44, 180, 4):
        val = _u32(data, hdr_shift + h_off)
        abs_pos = off0 + val
        if records_end <= abs_pos <= pool_off:
            prev_cnt = _u32(data, hdr_shift + h_off - 4) if h_off >= 48 else 0
            section_candidates.append({
                "hdr_off": h_off,
                "prev_u32": prev_cnt,
                "rel_off": val,
                "abs_off": abs_pos,
            })

    # 尝试解码所有叶子节点
    nodes_dump: List[Dict[str, Any]] = []
    values: Dict[str, Any] = {}
    # 按类型查匹配的值区（优先按 prev_u32 == max(slots)+1 匹配）
    type_base: Dict[int, Tuple[int, int]] = {}  # type -> (abs_base, elem_size)
    # 已知 type 6 = int32 (4B) @ int_base
    if records_end <= int_base < pool_off:
        type_base[6] = (int_base, 4)

    # 尝试自动匹配 float32(4B) / float64(8B) / int64(8B)
    for t, slots in type_slots.items():
        if t in (2, 6) or not slots:
            continue
        need_cnt = max(slots) + 1
        for sec in section_candidates:
            if sec["prev_u32"] == need_cnt and sec["abs_off"] != int_base:
                # 根据与下一个段或 pool_off 的距离判断元素宽度（4B 或 8B）
                next_offs = [
                    s["abs_off"] for s in section_candidates if s["abs_off"] > sec["abs_off"]
                ]
                end_pos = min(next_offs) if next_offs else pool_off
                span = end_pos - sec["abs_off"]
                elem_sz = 8 if span >= need_cnt * 8 else 4
                type_base[t] = (sec["abs_off"], elem_sz)
                break

    for idx, rec in enumerate(records):
        nid, pid, ntype, name_idx, slot, first_c, cnt, p_idx = rec
        name = names[name_idx] if 0 <= name_idx < len(names) else f"#{name_idx}"
        val: Any = None
        if ntype == 6 and slot >= 0 and 6 in type_base:
            base, _ = type_base[6]
            pos = base + 4 * slot
            if pos + 4 <= len(data):
                val = struct.unpack_from("<i", data, pos)[0]
        elif ntype in type_base and slot >= 0:
            base, esz = type_base[ntype]
            pos = base + esz * slot
            if pos + esz <= len(data):
                if esz == 8:
                    d_val = struct.unpack_from("<d", data, pos)[0]
                    q_val = struct.unpack_from("<q", data, pos)[0]
                    val = d_val if (abs(d_val) == 0.0 or 1e-6 < abs(d_val) < 1e12) else q_val
                else:
                    f_val = struct.unpack_from("<f", data, pos)[0]
                    i_val = struct.unpack_from("<i", data, pos)[0]
                    val = round(f_val, 6) if (abs(f_val) == 0.0 or 1e-6 < abs(f_val) < 1e12) else i_val
        elif slot >= 0 and str_pool and slot < len(str_pool) and ntype not in (2, 6):
            val = str_pool[slot]

        nodes_dump.append({
            "idx": idx,
            "id": nid,
            "parent": pid,
            "type": ntype,
            "name": name,
            "slot": slot,
            "val": val,
        })
        if ntype != 2 and name and val is not None:
            values[name] = val

    return {
        "format": f"WZJS_v{version}",
        "wzjs_offset": off0,
        "node_count": node_count,
        "records_end": records_end,
        "pool_off": pool_off,
        "section_candidates": section_candidates,
        "type_slots_summary": {str(k): {"count": len(v), "max": max(v)} for k, v in type_slots.items()},
        "type_base": {str(k): {"abs_off": v[0], "elem_size": v[1]} for k, v in type_base.items()},
        "values": values,
        "nodes": nodes_dump,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="提取 Unity 实际端 Physics.wzjson 物理参数")
    ap.add_argument("--client-root", default=r"D:\MXD\冒险岛online", help="Unity 客户端根目录")
    ap.add_argument("--out", default=os.path.join(ROOT, "assets", "unity_physics.json"), help="输出 JSON 路径")
    args = ap.parse_args()

    import UnityPy  # noqa: PLC0415

    bundle_path = find_json_bundle(args.client_root)
    print(f"[physics] 加载 bundle: {bundle_path}")
    env = UnityPy.load(bundle_path)
    target_key = None
    target_obj = None
    for k, obj in env.container.items():
        if "physics.wzjson" in k.lower():
            target_key = k
            target_obj = obj
            break
    if target_obj is None:
        print("[physics] 未找到 Physics.wzjson")
        return 1

    if hasattr(target_obj, "deref"):
        raw = bytes(target_obj.deref().get_raw_data())
    elif hasattr(target_obj, "get_raw_data"):
        raw = bytes(target_obj.get_raw_data())
    else:
        raise RuntimeError(f"无法读取对象原始字节: type={type(target_obj)}")
    print(f"[physics] 命中 {target_key}（原始字节={len(raw)}B）")
    decoded = _decode_wzjs_generic(raw)

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(decoded, f, ensure_ascii=False, indent=2)
    print(f"[physics] 已写入 {args.out}")

    vals = decoded.get("values") or {}
    print("\n=== Unity 实际端 Physics.wzjson 解码结果 ===")
    for k, v in vals.items():
        print(f"  {k:24s} = {v}")

    if not vals:
        print("\n[调试] 未直接解出值，打印所有节点供核对：")
        for n in decoded.get("nodes", []):
            print(" ", n)
        print("[调试] section_candidates:", decoded.get("section_candidates"))
        print("[调试] type_slots_summary:", decoded.get("type_slots_summary"))

    # 与当前 jump_model.py 对比
    from src.engine.jump_model import PHYS

    mapping = [
        ("walkForce", PHYS.walk_force),
        ("walkSpeed", PHYS.walk_speed),
        ("walkDrag", PHYS.walk_drag),
        ("floatDrag1", PHYS.float_drag),
        ("floatCoefficient", PHYS.float_coefficient),
        ("gravityAcc", PHYS.gravity),
        ("fallSpeed", PHYS.terminal_fall),
        ("jumpSpeed", abs(PHYS.jump_vy0)),
    ]
    print("\n=== 与当前 src/engine/jump_model.py (PHYS) 对比 ===")
    for key, cur in mapping:
        u_val = vals.get(key)
        mark = "一致" if (u_val is not None and abs(float(u_val) - float(cur)) < 1e-4) else "需核对"
        print(f"  {key:20s}  Unity={str(u_val):>12s}   当前PHYS={cur:<10}  [{mark}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
