# -*- coding: utf-8 -*-
"""
report_memory.py —— MeshKit 仿真后处理与报告「方案记忆库」
支持针对任意仿真类型（静力压力、吊装拉压、海运加速度、热分析、模态、自定义载荷等）
沉淀用户的定制要求、截图清单与相机视角、材料/安全系数规则、红区参数与报告模板，
并在打开相似新工况时自动匹配推荐，一键仿照复用。
"""
import copy
import json
import os
import re
import threading
import time
import uuid

_LOCK = threading.RLock()
_FILE_NAME = "report_schemes.json"

DEFAULT_SCHEMES = [
    {
        "id": "general_static",
        "solver_type": "mechanical",
        "name": "通用结构仿真方案（自适应任意载荷）",
        "built_in": True,
        "description": "适用于所有静力/压力/吊装/支撑/热力等常规仿真，自动读取模型真实载荷与结果，不假设存在加速度或静液压力。",
        "load_signature": ["Force", "Pressure", "StandardEarthGravity", "FixedSupport", "ThermalCondition"],
        "keywords": ["通用", "静力", "压力", "吊装", "支撑", "结构", "热", "模态"],
        "user_requirements": "按模型实际施加的载荷与边界条件客观呈现结构整体与关键部位的位移、应力结果，结合当前材料屈服强度与安全系数给出清晰的强度校核结论。",
        "material_policy": {
            "auto_read": True,
            "material_name": "Q235",
            "yield_mpa": 235.0,
            "safety_factor": 1.25,
        },
        "shot_kinds": ["geometry", "mesh", "loads", "total_stress", "total_deform"],
        "custom_shots": [],
        "red_zone_policy": {
            "enabled": True,
            "target_match": "",
            "min_dist_mm": 185.0,
            "bottom_thresh_mm": 130.0,
            "max_ext": 16,
            "max_int": 12,
        },
        "report_template": {
            "mode": "universal",
            "title_template": "{project}结构强度及位移仿真分析报告",
            "simplify_desc": "计算前对三维几何模型进行合理工程简化，去除非承重小件与装饰特征，完整保留主承力结构及关键接触传力部位。",
            "target_desc": "评估结构在设定载荷与边界条件下的形变位移及等效应力分布，并按当前材料许用应力完成强度校核。",
            "forbidden_rules": ["支座反力", "优化建议", "收敛曲线", "接触清单"],
            "strict_four_no": True,
        },
        "usage_count": 0,
        "updated_at": 0,
    },
    {
        "id": "marine_tank_accel",
        "solver_type": "mechanical",
        "name": "海运储罐多工况方案（加速度 + 静液压力）",
        "built_in": True,
        "description": "适用于集装箱/包钢储罐海运多向加速度 + 静液压力工况，严格执行 578 面纯钢壳、静液压力纵切、内部 60% 水平剖切纯俯视与 6 列汇总表规范。",
        "load_signature": ["Acceleration", "HydrostaticPressure"],
        "keywords": ["海运", "储罐", "集装箱", "加速度", "1.5g", "0.75g", "静液压力", "包钢", "钢壳"],
        "user_requirements": "面向领导审阅的精简四章报告：严守“四不做”原则（不放支座反力表、不写发散性优化建议、不放冗余接触与收敛细节）；每工况 2 段文字 + 4 张高清云图（含无钢筋纯钢壳外部与内部俯视），文末附固定 6 列多工况对比表。",
        "material_policy": {
            "auto_read": True,
            "material_name": "Q235",
            "yield_mpa": 235.0,
            "safety_factor": 1.25,
        },
        "shot_kinds": ["geometry", "mesh", "hydrostatic", "total_stress", "total_deform", "shell_ext", "shell_int"],
        "custom_shots": [],
        "red_zone_policy": {
            "enabled": True,
            "target_match": "纯钢壳",
            "min_dist_mm": 185.0,
            "bottom_thresh_mm": 130.0,
            "max_ext": 16,
            "max_int": 12,
        },
        "report_template": {
            "mode": "marine_tank",
            "title_template": "{project}集装箱海运储罐应力及位移情况",
            "simplify_desc": "计算前对集装箱与储罐模型进行工程简化，去除电气件、电堆及非承重附件，完整保留集装箱主框架、底板及与储罐发生接触限位的挡板、侧支架与加强筋结构。",
            "target_desc": "评估海运水平 1.5g 与垂直 0.75g 惯性工况下的结构形变位移和应力情况（注：ANSYS 中设置的加速度方向与结构实际承受的惯性力方向相反）。",
            "forbidden_rules": ["支座反力", "优化建议", "收敛曲线", "接触清单"],
            "strict_four_no": True,
        },
        "usage_count": 0,
        "updated_at": 0,
    },
    {
        "id": "pressure_vessel",
        "solver_type": "mechanical",
        "name": "承压容器/储罐内压静力方案（无加速度）",
        "built_in": True,
        "description": "适用于内压/水压试验/静液自重等无加速度承压分析，自动截取压力载荷剖切面、整体位移、整体应力与关键壳体应力。",
        "load_signature": ["Pressure", "HydrostaticPressure", "StandardEarthGravity"],
        "keywords": ["压力容器", "内压", "水压", "耐压", "承压", "保压", "罐体"],
        "user_requirements": "重点呈现承压壳体在工作压力/试验压力下的膜应力与局部弯曲应力集中区，按当前材料与安全系数给出清晰的超限检查结论，精简干练不冗余。",
        "material_policy": {
            "auto_read": True,
            "material_name": "Q355",
            "yield_mpa": 355.0,
            "safety_factor": 1.5,
        },
        "shot_kinds": ["geometry", "mesh", "loads", "total_stress", "total_deform"],
        "custom_shots": [],
        "red_zone_policy": {
            "enabled": True,
            "target_match": "",
            "min_dist_mm": 150.0,
            "bottom_thresh_mm": 130.0,
            "max_ext": 16,
            "max_int": 12,
        },
        "report_template": {
            "mode": "universal",
            "title_template": "{project}承压强度及变形仿真分析报告",
            "simplify_desc": "计算前对承压结构及支撑件进行合理几何简化，保留承压壳体、封头、法兰接管及主要加强筋特征。",
            "target_desc": "评估结构在内压/静液及自重载荷作用下的整体变形与应力分布，按材料许用应力进行强度校核。",
            "forbidden_rules": ["支座反力", "优化建议", "收敛曲线", "接触清单"],
            "strict_four_no": True,
        },
        "usage_count": 0,
        "updated_at": 0,
    },
    {
        "id": "fluent_tank_cfd",
        "solver_type": "fluent",
        "name": "Fluent 储罐流场与组分平衡方案（速度/压力/V5+/死区截面）",
        "built_in": True,
        "description": "适用于液流电池/储罐 Fluent 稳态或瞬态流场分析，导出进出口 XY 中心截面与多高度 Z 等分死区截面速度、压力、V5+ 组分云图，汇总压降与进出口平衡指标。",
        "load_signature": ["Fluent", "Species", "VelocityInlet", "PressureOutlet"],
        "keywords": ["fluent", "流体", "储罐", "电解液", "v5", "死区", "组分", "截面", "流场"],
        "user_requirements": "重点展示进出口中心 XY 截面与各等分高度 Z 截面的速度场、静压分布及 V5+ 组分均匀性，识别低速死区并对比进出口压降与平衡状态，精简干练呈现结论。",
        "fluent_policy": {
            "view": "isometric",
            "surfaces": "plane_xy_io, plane_z_01, plane_z_02",
            "species_field": "v5",
            "kinds": ["mesh", "velocity_contour", "pressure_contour", "species_contour", "pathlines"],
            "custom_views": [],
        },
        "report_template": {
            "mode": "fluent_cfd",
            "title_template": "{project}Fluent 流场与组分分布仿真分析报告",
            "simplify_desc": "提取储罐内部完整流体域并保留进出口接管与底部布管结构，合理加密近壁边界层与死区监测截面网格。",
            "target_desc": "评估电解液在储罐流体域内的速度分布、进出口压降、低速死区范围及 V5+/V4+ 组分平衡特性。",
            "strict_four_no": True,
        },
        "usage_count": 0,
        "updated_at": 0,
    },
    {
        "id": "fluent_general_cfd",
        "solver_type": "fluent",
        "name": "Fluent 通用流体/传热仿真方案（速度/压力/温度/流线）",
        "built_in": True,
        "description": "适用于任意管道、阀门、换热器、风道、机箱散热等 Fluent CFD 仿真，自适应截取速度场、压力场、温度场、速度矢量与三维流线。",
        "load_signature": ["Fluent", "Fluid", "HeatTransfer"],
        "keywords": ["fluent", "cfd", "流体", "风道", "管道", "散热", "传热", "温度", "压力", "流线"],
        "user_requirements": "按实际流体域模型与边界条件呈现速度分布、进出口压降、温度/浓度特征及三维流线形态，给出简洁清晰的工程结论。",
        "fluent_policy": {
            "view": "isometric",
            "surfaces": "",
            "species_field": "",
            "kinds": ["mesh", "velocity_contour", "pressure_contour", "temperature_contour", "velocity_vector", "pathlines"],
            "custom_views": [],
        },
        "report_template": {
            "mode": "fluent_cfd",
            "title_template": "{project}Fluent 流体仿真分析报告",
            "simplify_desc": "对流体域几何进行清理与边界命名，确保进出口管段充分发展并控制近壁面网格质量。",
            "target_desc": "评估流体域内的速度场、压力损失及温度/标量分布特性，检验流道设计的合理性与均匀性。",
            "strict_four_no": True,
        },
        "usage_count": 0,
        "updated_at": 0,
    },
]


def _store_path(app_dir):
    return os.path.join(app_dir, _FILE_NAME)


def _load_all(app_dir):
    with _LOCK:
        p = _store_path(app_dir)
        saved = []
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8-sig") as f:
                    raw = json.load(f)
                if isinstance(raw, dict) and isinstance(raw.get("schemes"), list):
                    saved = raw["schemes"]
                elif isinstance(raw, list):
                    saved = raw
            except Exception:
                saved = []
        by_id = {}
        # 先铺内置默认模板，再让用户保存的同名/新方案覆盖或追加
        for s in DEFAULT_SCHEMES:
            by_id[s["id"]] = copy.deepcopy(s)
        for s in saved:
            if isinstance(s, dict) and s.get("id"):
                by_id[s["id"]] = s
        # 排序：用户自定义方案优先（按更新时间倒序），其次内置方案
        out = list(by_id.values())
        out.sort(key=lambda x: (0 if not x.get("built_in") else 1, -(x.get("updated_at") or 0)))
        return out


def _save_all(app_dir, schemes):
    with _LOCK:
        p = _store_path(app_dir)
        tmp = p + ".tmp"
        payload = {"version": 1, "updated_at": time.time(), "schemes": schemes}
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)


def list_schemes(app_dir):
    return {"ok": True, "schemes": _load_all(app_dir)}


def save_scheme(app_dir, scheme_data):
    if not isinstance(scheme_data, dict):
        return {"ok": False, "error": "无效的方案数据"}
    name = str(scheme_data.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "请填写方案名称（例如：吊装校核方案 / 压力容器内压方案）"}

    schemes = _load_all(app_dir)
    sid = str(scheme_data.get("id") or "").strip()
    is_new = False
    if not sid:
        slug = re.sub(r"[^a-zA-Z0-9]+", "_", name).strip("_").lower()[:20]
        sid = (slug + "_" if slug else "scheme_") + uuid.uuid4().hex[:6]
        is_new = True

    existing = next((s for s in schemes if s.get("id") == sid), None)
    rec = copy.deepcopy(existing) if existing else {}
    rec.update({
        "id": sid,
        "solver_type": str(scheme_data.get("solver_type") or rec.get("solver_type") or "mechanical").strip().lower(),
        "name": name,
        "built_in": bool(existing.get("built_in")) if existing and not is_new else False,
        "description": str(scheme_data.get("description") or rec.get("description") or "").strip(),
        "load_signature": list(scheme_data.get("load_signature") or rec.get("load_signature") or []),
        "keywords": list(scheme_data.get("keywords") or rec.get("keywords") or []),
        "user_requirements": str(scheme_data.get("user_requirements") or "").strip(),
        "material_policy": dict(scheme_data.get("material_policy") or rec.get("material_policy") or {}),
        "fluent_policy": dict(scheme_data.get("fluent_policy") or rec.get("fluent_policy") or {}),
        "shot_kinds": list(scheme_data.get("shot_kinds") or rec.get("shot_kinds") or ["geometry", "mesh", "total_stress", "total_deform"]),
        "custom_shots": list(scheme_data.get("custom_shots") if scheme_data.get("custom_shots") is not None else (rec.get("custom_shots") or [])),
        "red_zone_policy": dict(scheme_data.get("red_zone_policy") or rec.get("red_zone_policy") or {}),
        "report_template": dict(scheme_data.get("report_template") or rec.get("report_template") or {}),
        "usage_count": int(rec.get("usage_count") or 0) + (1 if scheme_data.get("bump_usage") else 0),
        "updated_at": time.time(),
    })

    # 若未填关键词，从方案名和要求中自动抽取关键词便于后续相似工况匹配
    if not rec["keywords"]:
        tokens = re.findall(r"[\u4e00-\u9fff]{2,6}|[A-Za-z0-9\.\+\-]{2,16}", name + " " + rec["user_requirements"])
        seen = []
        for tk in tokens:
            if tk not in seen:
                seen.append(tk)
            if len(seen) >= 12:
                break
        rec["keywords"] = seen

    new_list = [s for s in schemes if s.get("id") != sid]
    new_list.insert(0, rec)
    _save_all(app_dir, new_list)
    return {"ok": True, "scheme": rec, "schemes": _load_all(app_dir)}


def delete_scheme(app_dir, scheme_id):
    sid = str(scheme_id or "").strip()
    if not sid:
        return {"ok": False, "error": "缺少 scheme_id"}
    schemes = _load_all(app_dir)
    target = next((s for s in schemes if s.get("id") == sid), None)
    if not target:
        return {"ok": False, "error": "未找到该方案"}
    if target.get("built_in"):
        return {"ok": False, "error": "内置基础模板不可删除，你可以直接修改覆盖或另存为新方案"}
    new_list = [s for s in schemes if s.get("id") != sid]
    _save_all(app_dir, new_list)
    return {"ok": True, "deleted": sid, "schemes": _load_all(app_dir)}


def match_best_scheme(app_dir, case_summary=None, solver_type="mechanical"):
    """根据当前 Mechanical 或 Fluent 实例的真实载荷/物理模型、工程名与结果名，自动匹配最相似的历史记忆方案！"""
    stype = (solver_type or "mechanical").strip().lower()
    schemes = [s for s in _load_all(app_dir) if (s.get("solver_type") or "mechanical") == stype]
    if not schemes:
        schemes = _load_all(app_dir)
    if not case_summary or not isinstance(case_summary, dict):
        return {"ok": True, "recommended": schemes[0] if schemes else None, "reason": "默认通用方案", "scores": []}

    if stype == "fluent":
        sp_on = bool(case_summary.get("species_on"))
        surfs_txt = " ".join(case_summary.get("surfaces") or []).lower()
        scored = []
        for s in schemes:
            sc = 10.0 if not s.get("built_in") else 0.0
            rs = []
            if sp_on and ("species" in str(s.get("load_signature") or "").lower() or "组分" in s.get("name", "")):
                sc += 25.0
                rs.append("已开启组分输运")
            if ("plane_z" in surfs_txt or "plane_xy" in surfs_txt) and s.get("id") == "fluent_tank_cfd":
                sc += 18.0
                rs.append("检测到储罐监测截面")
            if (not sp_on) and s.get("id") == "fluent_general_cfd":
                sc += 15.0
                rs.append("通用流体/传热")
            scored.append({"id": s["id"], "name": s["name"], "score": sc, "reason": "；".join(rs) or "Fluent 默认匹配", "scheme": s})
        scored.sort(key=lambda x: x["score"], reverse=True)
        best = scored[0] if scored else None
        return {
            "ok": True,
            "recommended": best["scheme"] if best else None,
            "reason": best["reason"] if best else "",
            "detected_loads": (["Species"] if sp_on else []) + (["Unsteady"] if case_summary.get("unsteady") else ["Steady"]) + (["Gravity"] if case_summary.get("gravity_on") else []),
            "scores": [{"id": x["id"], "name": x["name"], "score": x["score"], "reason": x["reason"]} for x in scored[:5]],
        }

    proj = str(case_summary.get("project") or "").lower()
    active_loads = case_summary.get("active_loads") or []
    load_cats = set()
    load_names_txt = proj
    for ld in active_loads:
        cat = str(ld.get("category") or "")
        if cat:
            load_cats.add(cat)
        load_names_txt += " " + str(ld.get("name") or "").lower() + " " + cat.lower()
    for r in (case_summary.get("results") or []):
        load_names_txt += " " + str(r.get("name") or "").lower()

    has_accel = any("Acceleration" in c for c in load_cats)
    has_hydro = any("Hydrostatic" in c for c in load_cats)
    has_press = any(c == "Pressure" or "Pressure" in c for c in load_cats)

    scored = []
    for s in schemes:
        score = 0.0
        reasons = []
        sig = set(s.get("load_signature") or [])
        if sig and load_cats:
            overlap = []
            for sg in sig:
                if any(sg.lower() in lc.lower() for lc in load_cats):
                    overlap.append(sg)
            if overlap:
                score += len(overlap) * 18.0
                reasons.append("载荷匹配(" + "+".join(overlap) + ")")
            # 若方案强依赖 Acceleration 但当前模型完全没有加速度，大幅降权避免误套海运方案！
            if ("Acceleration" in sig) and (not has_accel):
                score -= 25.0
                reasons.append("当前模型无加速度载荷")
        # 关键词匹配
        kw_hits = []
        for kw in (s.get("keywords") or []):
            k = str(kw or "").strip().lower()
            if len(k) >= 2 and k in load_names_txt:
                kw_hits.append(kw)
        if kw_hits:
            score += min(30.0, len(kw_hits) * 7.0)
            reasons.append("关键词(" + "/".join(kw_hits[:4]) + ")")
        # 用户亲手保存的方案在同等匹配度下略优先（仿照用户过往习惯！）
        if not s.get("built_in"):
            score += 6.0
        if s.get("id") == "general_static":
            score += 4.0  # 通用保底微调
        if s.get("id") == "marine_tank_accel" and has_accel and has_hydro:
            score += 15.0
        if s.get("id") == "pressure_vessel" and has_press and (not has_accel):
            score += 10.0

        scored.append({
            "id": s["id"],
            "name": s["name"],
            "score": round(score, 1),
            "built_in": bool(s.get("built_in")),
            "reason": "；".join(reasons) if reasons else "通用匹配",
            "scheme": s,
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    best = scored[0] if scored else None
    return {
        "ok": True,
        "recommended": best["scheme"] if best else None,
        "reason": best["reason"] if best else "",
        "detected_loads": sorted(load_cats),
        "scores": [{"id": x["id"], "name": x["name"], "score": x["score"], "reason": x["reason"]} for x in scored[:5]],
    }
