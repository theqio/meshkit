# -*- coding: utf-8 -*-
"""tank_recognize.py —— 单储罐/流体域 纯几何识别模块（与集装箱完全隔离，不看体名）

识别规则（纯几何特征：尺寸/填充率/壳体标志/相对高度/接触关系）：
  1) 流体域：三向均较大（最薄边 >= 800mm、长宽比 <= 3.0）、高填充率实心体（fill >= 0.65 且非壳体）
  2) 储罐主体：三向均较大（最薄边 >= 800mm、长宽比 <= 3.0）、空心或壳体（fill < 0.65 或 shell=True）
  3) 可选规则表 / 知识包：part_rules_tank.json + 勾选的单储罐知识包尺寸签名
  4) 薄壁件：壳体，或最薄边 <= 12mm 且宽厚比 >= 4，或等效厚度 <= 6.5mm 且投影面积 >= 40000mm²
  5) 支座/鞍座：位于装配体底部 25% 高度内且与储罐主体/流体域接触的构件
  6) 接管/法兰：与储罐主体/流体域接触的中小尺寸构件（最薄边 < 600mm）
  7) 兜底：其他
"""
from __future__ import annotations

import json
import math
import os

HERE = os.path.dirname(os.path.abspath(__file__))
TANK_RULES_PATH = os.path.join(HERE, "part_rules_tank.json")
TOL = 5.0


def _load_json(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _dims(b):
    return sorted([float(b.get("lx") or 0), float(b.get("ly") or 0), float(b.get("lz") or 0)])


def _box(b):
    cx, cy, cz = float(b.get("cx") or 0), float(b.get("cy") or 0), float(b.get("cz") or 0)
    hx = float(b.get("lx") or 0) / 2.0
    hy = float(b.get("ly") or 0) / 2.0
    hz = float(b.get("lz") or 0) / 2.0
    return (cx - hx, cx + hx, cy - hy, cy + hy, cz - hz, cz + hz)


def _gap(a, b):
    gx = max(0.0, max(a[0], b[0]) - min(a[1], b[1]))
    gy = max(0.0, max(a[2], b[2]) - min(a[3], b[3]))
    gz = max(0.0, max(a[4], b[4]) - min(a[5], b[5]))
    return math.sqrt(gx * gx + gy * gy + gz * gz)


def _parse_sig(sig):
    try:
        parts = str(sig).split("x")
        if len(parts) != 3:
            return None
        return (float(parts[0]), float(parts[1]), float(parts[2]))
    except Exception:
        return None


def _match_size(dims, table, axis_tol=0.20, total_tol=0.15):
    best = (None, None)
    for sig_dims, lab in table:
        if sig_dims is None:
            continue
        cost = 0.0
        ok = True
        for x, y in zip(dims, sig_dims):
            if y <= 0:
                ok = False
                break
            c = abs(x - y) / y
            if c > axis_tol:
                ok = False
                break
            if c > cost:
                cost = c
        if not ok or cost > total_tol:
            continue
        if best[1] is None or cost < best[1]:
            best = (lab, cost)
    return best


def recognize(bodies, extra=None):
    """纯几何识别单储罐模型 → {"ok": True, "mode": "tank", "total": N, "groups": {...}, "group_count": M}"""
    bodies = list(bodies or [])
    if not bodies:
        return {"ok": True, "mode": "tank", "total": 0, "groups": {}, "group_count": 0}

    names = [b.get("name") for b in bodies]
    dmap = {b.get("name"): b for b in bodies}
    boxes = {b.get("name"): _box(b) for b in bodies}

    # 装配体全局 Y 范围（用于判断底部支座）
    y_mins = [boxes[n][2] for n in names]
    y_maxs = [boxes[n][3] for n in names]
    y_lo = min(y_mins)
    y_hi = max(y_maxs)
    y_span = max(1.0, y_hi - y_lo)

    # 接触图
    adj = {n: set() for n in names}
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            if _gap(boxes[a], boxes[b]) <= TOL:
                adj[a].add(b)
                adj[b].add(a)

    # 可选单储罐规则表 + 单储罐知识包
    sig_table = []
    rules = _load_json(TANK_RULES_PATH, {}).get("rules", {})
    for lab, info in rules.items():
        for s in (info.get("sizes") or []):
            sd = _parse_sig(s.get("sig") or "")
            if sd:
                sig_table.append((sd, lab))
    if extra:
        for lab, sigs in (extra or {}).items():
            for s in sigs or []:
                sd = _parse_sig(s)
                if sd:
                    sig_table.append((sd, lab))

    pred = {}
    vessels = set()

    # 1) 优先识别大型主体：流体域 vs 储罐主体
    for n in names:
        b = dmap[n]
        d = _dims(b)
        if d[0] < 800.0:
            continue
        ratio = d[2] / max(1.0, d[0])
        if ratio > 3.0:
            continue
        bbox = max(1.0, d[0] * d[1] * d[2])
        fill = max(0.0, min(1.0, float(b.get("vol") or 0) / bbox))
        is_shell = bool(b.get("shell"))
        if (not is_shell) and fill >= 0.65:
            pred[n] = "流体域"
            vessels.add(n)
        else:
            pred[n] = "储罐主体"
            vessels.add(n)

    # 2) 单储罐规则表 / 知识包尺寸签名匹配
    if sig_table:
        for n in names:
            if n in pred:
                continue
            d = _dims(dmap[n])
            if d[0] <= 0:
                continue
            lab, _ = _match_size(d, sig_table)
            if lab:
                pred[n] = lab

    # 3) 薄壁件 / 支座 / 接管法兰（按纯几何 + 与主体接触关系）
    for n in names:
        if n in pred:
            continue
        b = dmap[n]
        d = _dims(b)
        if d[0] <= 0:
            continue
        bbox = max(1.0, d[0] * d[1] * d[2])
        vol = float(b.get("vol") or 0)
        area = d[1] * d[2]
        t_eff = vol / area if area > 0 else d[0]
        is_shell = bool(b.get("shell"))
        touches_vessel = any(nb in vessels for nb in adj[n])
        cy_rel = (float(b.get("cy") or 0) - y_lo) / y_span

        if touches_vessel and cy_rel <= 0.25 and len(names) > 1:
            pred[n] = "支座/鞍座"
        elif is_shell or (d[0] <= 12.0 and d[1] / d[0] >= 4.0) or (area >= 40000.0 and d[0] <= 80.0 and t_eff <= 6.5):
            pred[n] = "薄壁件"
        elif touches_vessel and d[0] < 600.0:
            pred[n] = "接管/法兰"

    # 4) 兜底
    for n in names:
        pred.setdefault(n, "其他")

    groups = {}
    for n, lab in pred.items():
        groups.setdefault(lab, []).append(n)
    return {
        "ok": True,
        "mode": "tank",
        "total": len(names),
        "groups": groups,
        "group_count": len(groups),
    }
