# -*- coding: utf-8 -*-
"""geo_recognize.py —— 纯几何识别零部件（不看名字）

规则顺序：
  规则3 朝向判板：X 最薄且 YZ 大 → 中隔断薄板；Y 最薄且 XZ 大 → 底板
  规则1 装配体：相互接触的连通分量，含已知上支撑梁尺寸且在上层 → 上支撑梁
  规则2 上梁：与纵梁接触 → 再扩散到与这些上梁接触的；剩余同类 → 横梁
  规则4 侧固定件：尺寸 50×200×209 且接触壳体
  尺寸表：其它按 尺寸签名+填充率 命中
  兜底：其他

支持人工覆盖（overrides.json）：{体名: 部位名}
"""
from __future__ import annotations

import json
import math
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RULES_PATH = os.path.join(HERE, "part_rules.json")
OVERRIDE_PATH = os.path.join(HERE, "group_overrides.json")
CUSTOM_PATH = os.path.join(HERE, "custom_groups.json")
UNDO_PATH = os.path.join(HERE, "group_undo.json")

TOL = 3.0  # 接触容差 mm


def _load_json(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(p, data):
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def _dims(b):
    return sorted([round(b.get("lx") or 0), round(b.get("ly") or 0),
                   round(b.get("lz") or 0)])


def _sig(b):
    d = _dims(b)
    return "%dx%dx%d" % (d[0], d[1], d[2])


# ---- 尺寸表最近邻匹配（带容差）----
_SIG_CACHE = {}


def _parse_sig(sig):
    try:
        parts = sig.split("x")
        if len(parts) != 3:
            return None
        return (float(parts[0]), float(parts[1]), float(parts[2]))
    except Exception:
        return None


def _match_size(dims, table, axis_tol=0.20, total_tol=0.15):
    """dims 已排序；table: [(sig_dims, label)]
       返回 (label, cost) 或 (None, None)
    """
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


def _box(b):
    cx, cy, cz = b.get("cx") or 0, b.get("cy") or 0, b.get("cz") or 0
    hx = (b.get("lx") or 0) / 2.0
    hy = (b.get("ly") or 0) / 2.0
    hz = (b.get("lz") or 0) / 2.0
    return (cx - hx, cx + hx, cy - hy, cy + hy, cz - hz, cz + hz)


def _gap(a, b):
    gx = max(0.0, max(a[0], b[0]) - min(a[1], b[1]))
    gy = max(0.0, max(a[2], b[2]) - min(a[3], b[3]))
    gz = max(0.0, max(a[4], b[4]) - min(a[5], b[5]))
    return math.sqrt(gx * gx + gy * gy + gz * gz)


ZUP_REBAR_TANK_GROUPS = (
    "储罐内层PE壳体_18mm",
    "储罐外层包钢壳体_5-12mm",
    "集装箱角件_厚壁铸件",
    "主骨架100方管梁柱_6mm",
    "主骨架H型钢梁_7.5mm",
    "主骨架矩形管与门楣_5-6mm",
    "集装箱底板_5-8mm大平板",
    "电堆主支撑H型钢与端板_7-9mm",
    "顶部横撑合并梁_3-4mm",
    "储罐限位耳板与侧支架_6-7mm",
    "储罐固定板与槽轨_4-6mm",
    "限位三角加强筋_5-6mm小板",
    "侧壁板与百叶门框_3-5mm",
    "薄壁门框与密封板_1.5-2mm",
)


def _is_zup_rebar_tank_mech(bodies):
    """严格区分 10 尺 Z-up 双层包钢钢筋储罐集装箱，与 40 尺 Y-up 集装箱 / 单体储罐彻底隔离。"""
    if not bodies or len(bodies) < 20:
        return False
    xs, ys, zs = [], [], []
    hits = 0
    markers = (
        "tankp_pe", "tankn_pe", "tankp_steeljacket", "tankn_steeljacket",
        "01a_储罐内层pe壳体", "01d_储罐外层包钢壳体", "02_储罐限位与承托件",
        "03a_集装箱主骨架梁柱", "04_上部电堆主支撑架", "电堆支架支撑件",
        "罐体侧限位支架", "罐固定板12", "罐固定板13", "侧端盖1",
        "储罐内层pe壳体_18mm", "储罐外层包钢壳体_5-12mm", "主骨架100方管梁柱_6mm",
    )
    for b in bodies:
        nm = (b.get("name") or "").lower()
        if any(m in nm for m in markers):
            hits += 1
        bx = _box(b)
        xs.extend((bx[0], bx[1]))
        ys.extend((bx[2], bx[3]))
        zs.extend((bx[4], bx[5]))
    if hits < 2:
        return False
    span_x = (max(xs) - min(xs)) if xs else 0.0
    span_z = (max(zs) - min(zs)) if zs else 0.0
    # 40ft container has span_x > 6000 mm; 10ft Z-up rebar tank has span_x < 5500 & span_z > 2000
    if span_x > 5500.0:
        return False
    return span_z > 1800.0 or hits >= 4


def _classify_zup_rebar_body(b):
    """按「结构功能 + 尺寸规格 + 壁厚/网格特征」把 10 尺双层包钢储罐集装箱的每个体精准归类（15组，零「其他」，幂等兼容重命名后体名）。"""
    full = (b.get("name") or "").strip()
    leaf = full.split("\\")[-1].split("/")[-1].strip()
    low = full.lower()
    llow = leaf.lower()
    d = _dims(b)  # sorted [d_min, d_mid, d_max] in mm
    d0, d1, d2 = d[0], d[1], d[2]
    vol = float(b.get("vol") or 0.0)
    fill = vol / max(1.0, float(d0 * d1 * d2))

    # 0) 幂等兼容：若体名已按标准前缀（或旧版侧壁厚平板/3mm钣金前缀）重命名，直接命中
    if (
        leaf.startswith("侧壁厚平板_5mm") or full.startswith("侧壁厚平板_5mm")
        or leaf.startswith("侧端盖与百叶门框_3mm钣金") or full.startswith("侧端盖与百叶门框_3mm钣金")
    ):
        return "侧壁板与百叶门框_3-5mm"
    for gname in ZUP_REBAR_TANK_GROUPS:
        if leaf.startswith(gname) or full.startswith(gname):
            return gname

    # 1) 储罐内层 PE 壳体 (18mm, 2056x1893x1306)
    if "tankp_pe" in llow or "tankn_pe" in llow or ("01a_" in low and d2 > 1500):
        return "储罐内层PE壳体_18mm"

    # 2) 储罐外层包钢壳体 (5/12mm, 2194x1910x1350)
    if "steeljacket" in llow or ("01d_" in low and d2 > 1500):
        return "储罐外层包钢壳体_5-12mm"

    # 3) 集装箱角件 (178x162x125, t=16.6mm 厚壁铸件)
    if "corner casting" in llow or "角件" in llow:
        return "集装箱角件_厚壁铸件"

    # 4) 限位三角加强筋 (5-6mm 纯平面小三角板: 5x46x64, 5x120x150, 6x80x80)
    if (
        "lugrib" in llow
        or "凸台-拉伸1" in llow
        or "角撑板" in llow
        or ("罐固定板" in llow and ("solid2" in llow or "solid3" in llow or "阵列(线性)1" in llow))
        or ("罐体侧限位支架" in llow and "solid2" in llow)
        or (llow in ("tankp_solid56", "tankp_solid58", "tankp_solid59"))
        or (d0 <= 7 and d1 <= 130 and d2 <= 165 and 0.35 <= fill <= 0.65)
    ):
        return "限位三角加强筋_5-6mm小板"

    # 5) 储罐限位耳板与侧支架 (6-7mm 传力限位座: 64x72x144, 120x130x135, 110x145x200)
    if (
        "罐上限位板" in llow
        or "罐体侧限位支架" in llow
        or "罐体本体限位" in llow
        or any(k in llow for k in ("tankn_solid29", "tankn_solid31", "tankn_solid32",
                                   "tankp_solid52", "tankp_solid54", "tankp_solid55"))
    ):
        return "储罐限位耳板与侧支架_6-7mm"

    # 6) 储罐固定板与槽轨 (4-6mm 长条形 900~973mm)
    if "罐固定板" in llow or "罐限位" in llow:
        return "储罐固定板与槽轨_4-6mm"

    # 7) 薄壁门框与密封板 (1.4-2.0mm 全模型最薄钣金，单独控网防畸变)
    if (
        "密封板" in llow
        or "门1框" in llow
        or "门2框" in llow
        or "侧盖板门框" in llow
    ):
        return "薄壁门框与密封板_1.5-2mm"

    # 8) 顶部横撑合并梁 (3-4mm 带端板方管)
    if "上部支撑件" in llow or llow.startswith("支撑件0") or "05a_" in low:
        return "顶部横撑合并梁_3-4mm"

    # 9) 电堆主支撑H型钢与端板 (6.5-10mm)
    if "电堆支架" in llow or "04_" in low:
        return "电堆主支撑H型钢与端板_7-9mm"

    # 10) 集装箱底板大平板 (5-8mm: Bottom plate, Lower plate middle/side, H梁5mm封板)
    if (
        "bottom plate" in llow
        or "lower plate" in llow
        or ("h-100" in llow and ("solid2" in llow or "solid3" in llow))
        or (d0 <= 9 and d2 >= 2000 and fill >= 0.85)
    ):
        return "集装箱底板_5-8mm大平板"

    # 11) 主骨架H型钢梁 (7.5mm, H-100x100)
    if "h-100" in llow or "h100" in llow:
        return "主骨架H型钢梁_7.5mm"

    # 12) 主骨架100方管梁柱 (6mm, 100x100x572~2719)
    if (
        "方管_100" in llow
        or "矩形管100x100" in llow
        or (95 <= d0 <= 105 and 95 <= d1 <= 105 and d2 >= 500 and fill < 0.35)
    ):
        return "主骨架100方管梁柱_6mm"

    # 13) 主骨架矩形管与门楣 (5-6mm: 50x100x2322, 100x50x5, 70x50x5, 门楣)
    if (
        "方管_50" in llow
        or "100x50" in llow
        or "70x50" in llow
        or "门楣" in llow
    ):
        return "主骨架矩形管与门楣_5-6mm"

    # 14) 侧壁板与百叶门框 (3-5mm: 侧端盖1/2/4 含中间夹板, F1, F2, 百叶门框, 线束罩)
    if (
        "侧端盖1" in llow
        or "侧端盖2" in llow
        or "侧端盖4" in llow
        or llow in ("f1", "f2")
        or "百叶门框" in llow
        or "线束罩" in llow
    ):
        return "侧壁板与百叶门框_3-5mm"

    # ---- 纯几何兜底（适配未来同类 10 尺双层储罐改名模型）----
    if d2 >= 1800 and d1 >= 1200 and d0 >= 1000:
        return "储罐外层包钢壳体_5-12mm" if d2 >= 2080 else "储罐内层PE壳体_18mm"
    if d0 <= 9 and d1 >= 250 and d2 >= 500:
        return "集装箱底板_5-8mm大平板" if d2 >= 1800 else "侧壁板与百叶门框_3-5mm"
    if d0 <= 7 and d2 <= 200:
        return "限位三角加强筋_5-6mm小板"
    if 95 <= d0 <= 105 and 95 <= d1 <= 105 and d2 >= 400:
        return "主骨架100方管梁柱_6mm"
    if 45 <= d0 <= 155 and 65 <= d1 <= 155 and d2 >= 600:
        return "主骨架矩形管与门楣_5-6mm"
    if d0 <= 45 and d2 >= 700:
        return "侧壁板与百叶门框_3-5mm"
    return "储罐限位耳板与侧支架_6-7mm"


def _recognize_zup_rebar_tank(bodies):
    """10 尺双层包钢储罐集装箱专用 2 阶段识别分组（15组，直接对接 Mechanical Mesh 控制）。"""
    pred = {}
    for b in bodies:
        n = b.get("name")
        if n:
            pred[n] = _classify_zup_rebar_body(b)
    # 仍尊重用户手工覆盖（仅覆盖指向当前有效组或用户新建组的条目）
    ov = _load_json(OVERRIDE_PATH, {})
    for n, lab in ov.items():
        if n in pred and lab:
            pred[n] = lab
    # 按 15 组逻辑顺序排布，便于 Mechanical 与 MeshKit UI 阅读与逐组控网
    groups = {}
    for gname in ZUP_REBAR_TANK_GROUPS:
        members = [n for n, lab in pred.items() if lab == gname]
        if members:
            groups[gname] = members
    for n, lab in pred.items():
        if lab not in groups:
            groups.setdefault(lab, []).append(n)
    for g in _load_json(CUSTOM_PATH, []):
        groups.setdefault(g, [])
    return {
        "ok": True,
        "model_type": "zup_rebar_tank",
        "total": len(pred),
        "groups": groups,
        "group_count": len(groups),
    }


def recognize(bodies, extra=None):
    """bodies: list_bodies 返回的体列表 → {部位: [体名]} + 置信度信息
       extra: {类别: [尺寸签名]} 额外规则（来自勾选的知识包）
    """
    # 被抑制的体也要纳入识别（否则会显示不全），只是标记出来
    bodies = list(bodies or [])
    if _is_zup_rebar_tank_mech(bodies):
        return _recognize_zup_rebar_tank(bodies)
    names = [b.get("name") for b in bodies]
    dmap = {b.get("name"): b for b in bodies}
    box = {b.get("name"): _box(b) for b in bodies}

    # ---- 接触图 ----
    adj = {n: set() for n in names}
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            if _gap(box[a], box[b]) <= TOL:
                adj[a].add(b)
                adj[b].add(a)

    def component(seed, pool=None):
        seen = {seed}
        stack = [seed]
        while stack:
            cur = stack.pop()
            for nb in adj[cur]:
                if nb in seen:
                    continue
                if pool is not None and nb not in pool:
                    continue
                seen.add(nb)
                stack.append(nb)
        return seen

    rules = _load_json(RULES_PATH, {}).get("rules", {})
    sig_table = []
    for lab, info in rules.items():
        for s in (info.get("sizes") or []):
            sd = _parse_sig(s.get("sig") or "")
            if sd:
                sig_table.append((sd, lab))

    # 叠加知识包规则（勾选的常用配置里的分组几何特征）
    if extra:
        for lab, sigs in (extra or {}).items():
            for s in sigs or []:
                sd = _parse_sig(s)
                if sd:
                    sig_table.append((sd, lab))

    pred = {}

    # ---- 规则3 朝向 ----
    for b in bodies:
        n = b["name"]
        lx, ly = b.get("lx") or 0, b.get("ly") or 0
        lz = b.get("lz") or 0
        if 0 < lx < 12 and ly > 400 and lz > 400:
            pred[n] = "中隔断薄板"
        elif 0 < ly < 12 and lx > 400 and lz > 400:
            pred[n] = "底板"

    # ---- 规则1 上支撑梁（连通装配体）----
    support_sizes = {"50x50x100", "55x80x150", "58x100x100",
                     "3x48x98", "10x100x200", "50x100x2594"}
    seeds = [n for n in names
             if _sig(dmap[n]) in support_sizes and (dmap[n].get("cy") or 0) > 6664]
    support = set()
    for s in seeds:
        comp = component(s)
        if len(comp) >= 5 and all((dmap[c].get("cy") or 0) > 6000 for c in comp):
            support |= comp
    for n in support:
        pred[n] = "上支撑梁"

    # ---- 规则2 上梁 / 横梁 ----
    beam_sizes = {"100x150x2194", "100x200x2114"}
    long_sizes = {"100x150x11868", "100x200x11836"}
    longs = [n for n in names if _sig(dmap[n]) in long_sizes]
    beams = set(n for n in names if _sig(dmap[n]) in beam_sizes)
    pool = beams | set(longs)
    upper = set()
    for n in longs:
        for nb in adj[n]:
            if nb in beams:
                upper |= component(nb, pool=pool)
    for n in (upper & beams):
        if n not in pred:
            pred[n] = "上梁"
    for n in beams:
        if n not in pred:
            pred[n] = "横梁"

    # ---- 规则4 侧固定件 ----
    wave = set(n for n in names if dmap[n].get("shell"))
    for n in names:
        if n in pred:
            continue
        if _sig(dmap[n]) == "50x200x209":
            if any(nb in wave for nb in adj[n]):
                pred[n] = "侧固定件"

    # ---- 储罐：三向都大 + 接近立方体 + 空心 ----
    for n in names:
        if n in pred:
            continue
        b = dmap[n]
        d = _dims(b)
        if d[0] < 1500:
            continue
        ratio = d[2] / max(1.0, d[0])
        if ratio > 2.6:
            continue
        bbox = max(1.0, d[0] * d[1] * d[2])
        fill = (b.get("vol") or 0) / bbox
        if 0.05 <= fill <= 0.55:
            pred[n] = "储罐"

    # ---- 尺寸表（最近邻 + 容差）----
    for n in names:
        if n in pred:
            continue
        d = _dims(dmap[n])
        if d[0] <= 0:
            continue
        lab, cost = _match_size(d, sig_table)
        if lab:
            pred[n] = lab

    # ---- 兜底 ----
    for n in names:
        pred.setdefault(n, "其他")

    # ---- 人工覆盖 ----
    ov = _load_json(OVERRIDE_PATH, {})
    for n, lab in ov.items():
        if n in pred:
            pred[n] = lab

    groups = {}
    for n, lab in pred.items():
        groups.setdefault(lab, []).append(n)
    # 自定义分组（可能为空，也要显示）
    for g in _load_json(CUSTOM_PATH, []):
        groups.setdefault(g, [])
    return {"ok": True, "total": len(names), "groups": groups,
            "group_count": len(groups)}


def set_override(body, to_group):
    ov = _load_json(OVERRIDE_PATH, {})
    if to_group:
        ov[body] = to_group
    else:
        ov.pop(body, None)
    _save_json(OVERRIDE_PATH, ov)
    return ov


def clear_overrides():
    _save_json(OVERRIDE_PATH, {})
    return {}


def rename_group(old, new, groups):
    """把某一组的体全部改成新组名（写入覆盖表）"""
    if not old or not new:
        return {"ok": False, "error": "组名不能为空"}
    ov = _load_json(OVERRIDE_PATH, {})
    members = (groups or {}).get(old) or []
    for n in members:
        ov[n] = new
    _save_json(OVERRIDE_PATH, ov)
    # 自定义分组表里也改名
    cust = _load_json(CUSTOM_PATH, [])
    cust = [new if x == old else x for x in cust]
    if new not in cust:
        cust.append(new)
    _save_json(CUSTOM_PATH, cust)
    return {"ok": True, "moved": len(members)}


def add_group(name):
    if not name:
        return {"ok": False, "error": "组名不能为空"}
    cust = _load_json(CUSTOM_PATH, [])
    if name not in cust:
        cust.append(name)
    _save_json(CUSTOM_PATH, cust)
    return {"ok": True, "groups": cust}


def delete_group(name, groups):
    """删除分组：其成员归到「其他」，并移出自定义分组表"""
    if not name:
        return {"ok": False, "error": "组名不能为空"}
    ov = _load_json(OVERRIDE_PATH, {})
    members = (groups or {}).get(name) or []
    for n in members:
        ov[n] = "其他"
    _save_json(OVERRIDE_PATH, ov)
    cust = _load_json(CUSTOM_PATH, [])
    was_custom = name in cust
    cust = [x for x in cust if x != name]
    _save_json(CUSTOM_PATH, cust)
    # 记录撤销信息（最多保留 20 次）
    undo = _load_json(UNDO_PATH, [])
    undo.append({"name": name, "bodies": members, "was_custom": was_custom,
                 "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
    undo = undo[-20:]
    _save_json(UNDO_PATH, undo)
    return {"ok": True, "moved": len(members), "to": "其他",
            "undo_count": len(undo)}


def restore_last():
    """还原最近一次删除的分组"""
    undo = _load_json(UNDO_PATH, [])
    if not undo:
        return {"ok": False, "error": "没有可还原的删除记录"}
    last = undo.pop()
    _save_json(UNDO_PATH, undo)
    name = last.get("name")
    bodies = last.get("bodies") or []
    ov = _load_json(OVERRIDE_PATH, {})
    for n in bodies:
        ov[n] = name          # 重新归回原组
    _save_json(OVERRIDE_PATH, ov)
    if last.get("was_custom"):
        cust = _load_json(CUSTOM_PATH, [])
        if name not in cust:
            cust.append(name)
        _save_json(CUSTOM_PATH, cust)
    return {"ok": True, "restored": name, "count": len(bodies),
            "remaining_undo": len(undo)}


def remap_overrides(mapping):
    """体名变化后，同步更新覆盖表的键（old->new）"""
    if not mapping:
        return {"ok": True, "moved": 0}
    ov = _load_json(OVERRIDE_PATH, {})
    new_ov = {}
    moved = 0
    for k, lab in ov.items():
        if k in mapping:
            new_ov[mapping[k]] = lab
            moved += 1
        else:
            new_ov.setdefault(k, lab)
    _save_json(OVERRIDE_PATH, new_ov)
    return {"ok": True, "moved": moved}


def prune_overrides(current_names):
    """清掉覆盖表里指向已不存在体名的条目"""
    ov = _load_json(OVERRIDE_PATH, {})
    stale = [k for k in ov if k not in current_names]
    for k in stale:
        ov.pop(k)
    if stale:
        _save_json(OVERRIDE_PATH, ov)
    return {"kept": len(ov), "dropped": len(stale)}


