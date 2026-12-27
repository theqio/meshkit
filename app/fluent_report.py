# -*- coding: utf-8 -*-
"""
fluent_report.py —— MeshKit ANSYS Fluent 2022 R1 标准化截云图、流场指标读取与视角捕获引擎
通过已有 fluent_bridge.scm (TUI/Scheme 双向桥接) 实现：
  1. 查询当前在线 Fluent 状态（区域、已建截面、监测定义、组分/瞬态/重力模式）
  2. 一键读取进出口压降、流速、质量流量、组分占比/温度等关键定量指标
  3. 标准化批量导出 1600×900 高清 PNG（网格、速度云图、压力云图、组分云图、温度云图、速度矢量、流线及自定义截面视图）
  4. 捕获当前 Fluent 图形窗口视角，供存入方案记忆复用
"""
import os
import re
import time

import fluent_setup as _fs


def get_fluent_post_status(app_dir: str) -> dict:
    st = _fs.fluent_bridge_status(app_dir)
    cfg = _fs.load_fluent_config(app_dir)
    zones = st.get("zones") or []
    surfaces = st.get("surfaces") or []
    reports = st.get("reports") or []

    inlet_zones = [z["name"] for z in zones if "inlet" in str(z.get("type") or "").lower() or "inlet" in str(z.get("name") or "").lower()]
    outlet_zones = [z["name"] for z in zones if "outlet" in str(z.get("type") or "").lower() or "outlet" in str(z.get("name") or "").lower()]
    wall_zones = [z["name"] for z in zones if "wall" in str(z.get("type") or "").lower()]
    fluid_zones = [z["name"] for z in zones if "fluid" in str(z.get("type") or "").lower()]
    plane_surfaces = [s for s in surfaces if ("plane" in s.lower() or "sec" in s.lower() or "iso" in s.lower() or "slice" in s.lower())]

    return {
        "ok": True,
        "alive": bool(st.get("alive")),
        "version": st.get("version") or "",
        "mesh_valid": bool(st.get("mesh_valid")),
        "case_valid": bool(st.get("case_valid")),
        "data_valid": bool(st.get("data_valid")),
        "species_on": str(st.get("species_on") or "") in ("#t", "True", "true", "1"),
        "unsteady": str(st.get("unsteady") or "") in ("#t", "True", "true", "1"),
        "gravity_on": str(st.get("gravity_on") or "") in ("#t", "True", "true", "1"),
        "gravity_vec": st.get("gravity_vec") or "",
        "connect_cmd": st.get("connect_cmd") or "",
        "zones": zones,
        "surfaces": surfaces,
        "plane_surfaces": plane_surfaces,
        "reports": reports,
        "inlet_zones": inlet_zones,
        "outlet_zones": outlet_zones,
        "wall_zones": wall_zones,
        "fluid_zones": fluid_zones,
        "saved_config": {
            "inlet": (cfg.get("bc") or {}).get("inlet_zone") or (inlet_zones[0] if inlet_zones else "inlet"),
            "outlet": (cfg.get("bc") or {}).get("outlet_zone") or (outlet_zones[0] if outlet_zones else "outlet"),
            "species": ((cfg.get("materials") or {}).get("v5_name") or "v5"),
            "turbulence": (cfg.get("models") or {}).get("turbulence") or "k-omega-sst",
        },
    }


def _parse_fluent_integral_file(path: str) -> dict:
    """解析 Fluent /report/surface-integrals 导出的文本，返回 {zone_name: float_value} 与 net 值"""
    out = {"values": {}, "net": None}
    if not os.path.isfile(path):
        return out
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                s = ln.strip()
                if not s or s.startswith("-") or s.startswith("Area-") or s.startswith("Mass-") or s.startswith("Facet") or s.startswith("Volume"):
                    continue
                m = re.match(r"^([^\s]+)\s+([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*$", s)
                if m:
                    k = m.group(1).strip()
                    v = float(m.group(2))
                    if k.lower() == "net":
                        out["net"] = v
                    else:
                        out["values"][k] = v
    except Exception:
        pass
    return out


def query_fluent_metrics(app_dir: str, inlet_zone: str = "", outlet_zone: str = "", fluid_zone: str = "", species_field: str = "") -> dict:
    """从在线 Fluent 读取进出口压力/压降、流速、质量流量、最大流速及组分/温度指标"""
    st = get_fluent_post_status(app_dir)
    if not st["alive"]:
        return {
            "ok": False,
            "bridge_offline": True,
            "error": "Fluent 桥接代理未连接（请先打开 Fluent 并确认 ~/.fluent 已加载，或点击复制连接命令）。",
            "connect_cmd": st["connect_cmd"],
        }
    if not st["data_valid"]:
        return {
            "ok": False,
            "error": "当前 Fluent 尚未初始化或无求解数据（data_valid=false），请先求解完成后再提取指标。",
            "status": st,
        }

    inlet = (inlet_zone or (st["inlet_zones"][0] if st["inlet_zones"] else "") or st["saved_config"]["inlet"]).strip()
    outlet = (outlet_zone or (st["outlet_zones"][0] if st["outlet_zones"] else "") or st["saved_config"]["outlet"]).strip()
    fluid = (fluid_zone or (st["fluid_zones"][0] if st["fluid_zones"] else "")).strip()
    io_list = [z for z in (inlet, outlet) if z]
    if not io_list:
        return {"ok": False, "error": "未识别到进出口边界区名，请手动指定进口/出口区名。"}

    ps = _fs._fl_ipc_paths(app_dir)
    ipc = ps["ipc"]
    f_p = os.path.join(ipc, "fl_rep_p.txt")
    f_v = os.path.join(ipc, "fl_rep_v.txt")
    f_m = os.path.join(ipc, "fl_rep_m.txt")
    f_vmax = os.path.join(ipc, "fl_rep_vmax.txt")
    f_sp = os.path.join(ipc, "fl_rep_sp.txt")
    for p in (f_p, f_v, f_m, f_vmax, f_sp):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass

    io_str = " ".join(io_list)
    cmds = [
        f'/report/surface-integrals/area-weighted-avg ({io_str}) () pressure yes "{f_p.replace(chr(92), "/")}"',
        f'/report/surface-integrals/area-weighted-avg ({io_str}) () velocity-magnitude yes "{f_v.replace(chr(92), "/")}"',
        f'/report/surface-integrals/mass-flow-rate ({io_str}) () yes "{f_m.replace(chr(92), "/")}"',
    ]
    if fluid:
        cmds.append(f'/report/volume-integrals/maximum ({fluid}) () velocity-magnitude yes "{f_vmax.replace(chr(92), "/")}"')
    sp_f = (species_field or "").strip()
    if not sp_f and st["species_on"]:
        sp_f = st["saved_config"]["species"]
    if sp_f:
        cmds.append(f'/report/surface-integrals/area-weighted-avg ({io_str}) () {sp_f} yes "{f_sp.replace(chr(92), "/")}"')

    res = _fs.send_fluent_commands(app_dir, cmds, timeout=60.0)
    if not res.get("ok") and res.get("bridge_offline"):
        return res

    dp_dat = _parse_fluent_integral_file(f_p)
    dv_dat = _parse_fluent_integral_file(f_v)
    dm_dat = _parse_fluent_integral_file(f_m)
    vmax_dat = _parse_fluent_integral_file(f_vmax)
    sp_dat = _parse_fluent_integral_file(f_sp)

    p_in = dp_dat["values"].get(inlet)
    p_out = dp_dat["values"].get(outlet)
    delta_p = round(p_in - p_out, 3) if (p_in is not None and p_out is not None) else None
    v_in = dv_dat["values"].get(inlet)
    v_out = dv_dat["values"].get(outlet)
    m_in = dm_dat["values"].get(inlet)
    m_out = dm_dat["values"].get(outlet)
    v_max = vmax_dat["values"].get(fluid) if fluid else vmax_dat["net"]
    if v_max is None and vmax_dat["values"]:
        v_max = max(vmax_dat["values"].values())
    sp_in = sp_dat["values"].get(inlet)
    sp_out = sp_dat["values"].get(outlet)

    return {
        "ok": True,
        "inlet_zone": inlet,
        "outlet_zone": outlet,
        "fluid_zone": fluid,
        "species_field": sp_f,
        "p_in_pa": round(p_in, 3) if p_in is not None else None,
        "p_out_pa": round(p_out, 3) if p_out is not None else None,
        "delta_p_pa": delta_p,
        "v_in_ms": round(v_in, 4) if v_in is not None else None,
        "v_out_ms": round(v_out, 4) if v_out is not None else None,
        "v_max_ms": round(v_max, 4) if v_max is not None else None,
        "mass_in_kgs": round(m_in, 5) if m_in is not None else None,
        "mass_out_kgs": round(m_out, 5) if m_out is not None else None,
        "species_in": round(sp_in, 5) if sp_in is not None else None,
        "species_out": round(sp_out, 5) if sp_out is not None else None,
        "status": st,
    }


def capture_fluent_view(app_dir: str, view_name: str = "") -> dict:
    """将用户当前在 Fluent 图形窗口中旋转好的视角保存为命名视图，存入方案记忆复用"""
    vname = re.sub(r"[^A-Za-z0-9_\-]+", "_", (view_name or f"meshkit_view_{int(time.time()) % 100000}")).strip("_")
    cmds = [f"/views/save-view {vname}"]
    res = _fs.send_fluent_commands(app_dir, cmds, timeout=25.0)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "保存 Fluent 视角失败", "raw": res}
    return {"ok": True, "view_name": vname}


def export_fluent_images(app_dir: str, root_dir: str, payload: dict) -> dict:
    """按统一 1600×900 高清规范通过 Fluent TUI 批量导出云图、矢量图、流线图及自定义截面视图"""
    payload = payload or {}
    st = get_fluent_post_status(app_dir)
    if not st["alive"]:
        return {
            "ok": False,
            "bridge_offline": True,
            "error": "Fluent 桥接代理未连接，请先打开 Fluent 并确认自动桥接在线。",
            "connect_cmd": st["connect_cmd"],
        }

    rep_root = os.path.abspath(os.path.join(root_dir, "reports"))
    tag = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff\-]+", "_", str(payload.get("case_tag") or "fluent")).strip("_")
    out_dir = payload.get("out_dir") or os.path.join(rep_root, f"fluent_shots_{tag}_{time.strftime('%Y%m%d_%H%M%S')}")
    os.makedirs(out_dir, exist_ok=True)

    width = int(payload.get("width") or 1600)
    height = int(payload.get("height") or 900)
    view_preset = str(payload.get("view") or "isometric").strip()
    surfaces = payload.get("surfaces") or []
    if isinstance(surfaces, str):
        surfaces = [s.strip() for s in re.split(r"[,，\s]+", surfaces) if s.strip()]
    if not surfaces:
        surfaces = st["plane_surfaces"][:4] or st["wall_zones"][:3] or (st["surfaces"][:3] if st["surfaces"] else [])
    surf_str = " ".join(surfaces)

    inlet_z = str(payload.get("inlet_zone") or (st["inlet_zones"][0] if st["inlet_zones"] else "inlet")).strip()
    species_field = str(payload.get("species_field") or st["saved_config"]["species"] or "v5").strip()
    kinds = payload.get("kinds") or ["mesh", "velocity_contour", "pressure_contour"]
    custom_views = payload.get("custom_views") or []

    # 统一 Fluent 1600x900 高清白底/彩色 PNG 导出设置
    setup_cmds = [
        "/display/set/picture/driver png",
        f"/display/set/picture/x-resolution {width}",
        f"/display/set/picture/y-resolution {height}",
        "/display/set/picture/color-mode color",
        "/display/set/picture/invert-background no",
        "/display/set/contours/filled-contours yes",
        "/display/set/contours/coloring yes",
    ]

    def _view_cmds(vname):
        vn = str(vname or "").strip()
        if not vn or vn == "current":
            return []
        return [f"/views/restore-view {vn}", "/views/auto-scale"]

    planned = []
    if "mesh" in kinds:
        planned.append({
            "kind": "mesh",
            "filename": f"01_流体域网格_{tag}.png",
            "title": "流体域网格模型",
            "cmds": ["/display/mesh"] + _view_cmds(view_preset),
        })
    if "velocity_contour" in kinds and surf_str:
        planned.append({
            "kind": "velocity_contour",
            "filename": f"02_截面速度云图_{tag}.png",
            "title": f"速度场分布云图（{', '.join(surfaces[:3])}）",
            "cmds": [
                f"/display/set/contours/surfaces {surf_str} ()",
                "/display/contour velocity-magnitude , ,",
            ] + _view_cmds(view_preset),
        })
    if "pressure_contour" in kinds and surf_str:
        planned.append({
            "kind": "pressure_contour",
            "filename": f"03_压力分布云图_{tag}.png",
            "title": f"静压分布云图（{', '.join(surfaces[:3])}）",
            "cmds": [
                f"/display/set/contours/surfaces {surf_str} ()",
                "/display/contour pressure , ,",
            ] + _view_cmds(view_preset),
        })
    if "species_contour" in kinds and surf_str and species_field:
        planned.append({
            "kind": "species_contour",
            "filename": f"04_组分分布云图_{species_field}_{tag}.png",
            "title": f"组分 {species_field} 浓度分布云图",
            "cmds": [
                f"/display/set/contours/surfaces {surf_str} ()",
                f"/display/contour {species_field} , ,",
            ] + _view_cmds(view_preset),
        })
    if "temperature_contour" in kinds and surf_str:
        planned.append({
            "kind": "temperature_contour",
            "filename": f"05_温度场云图_{tag}.png",
            "title": "温度场分布云图",
            "cmds": [
                f"/display/set/contours/surfaces {surf_str} ()",
                "/display/contour temperature , ,",
            ] + _view_cmds(view_preset),
        })
    if "velocity_vector" in kinds and surf_str:
        planned.append({
            "kind": "velocity_vector",
            "filename": f"06_速度矢量图_{tag}.png",
            "title": "截面速度矢量分布图",
            "cmds": [
                f"/display/set/velocity-vectors/surfaces {surf_str} ()",
                "/display/vector velocity-magnitude velocity-magnitude , , , ,",
            ] + _view_cmds(view_preset),
        })
    if "pathlines" in kinds and inlet_z:
        planned.append({
            "kind": "pathlines",
            "filename": f"07_流体迹线图_{tag}.png",
            "title": f"进口（{inlet_z}）三维流线图",
            "cmds": [
                f"/display/path-lines/path-lines velocity-magnitude {inlet_z} () 0 500 velocity-magnitude , ,",
            ] + _view_cmds(view_preset),
        })

    for idx, cv in enumerate(custom_views, start=1):
        if not isinstance(cv, dict):
            continue
        field = str(cv.get("field") or "velocity-magnitude").strip()
        s_list = cv.get("surfaces") or surfaces
        if isinstance(s_list, str):
            s_list = [x.strip() for x in re.split(r"[,，\s]+", s_list) if x.strip()]
        s_str = " ".join(s_list)
        if not s_str:
            continue
        c_title = str(cv.get("title") or f"{field} ({','.join(s_list[:2])})").strip()
        c_fn = re.sub(r'[\\/:*?"<>|]+', "_", c_title)[:44]
        planned.append({
            "kind": f"custom_{idx}",
            "filename": f"FC{idx:02d}_{c_fn}_{tag}.png",
            "title": c_title,
            "cmds": [
                f"/display/set/contours/surfaces {s_str} ()",
                f"/display/contour {field} , ,",
            ] + _view_cmds(cv.get("view") or view_preset),
        })

    if not planned:
        return {"ok": False, "error": "请至少勾选一种导出图类并确认目标截面/区域非空"}

    all_cmds = list(setup_cmds)
    for item in planned:
        fpath = os.path.join(out_dir, item["filename"])
        item["path"] = fpath
        fwd = fpath.replace("\\", "/")
        all_cmds.extend(item["cmds"])
        all_cmds.append(f'/display/save-picture "{fwd}"')

    res = _fs.send_fluent_commands(app_dir, all_cmds, timeout=180.0)
    from urllib.parse import quote
    exported = []
    errors = []
    for item in planned:
        p0 = item["path"]
        if os.path.isfile(p0) and os.path.getsize(p0) > 512:
            rel = os.path.relpath(p0, rep_root).replace("\\", "/")
            exported.append({
                "kind": item["kind"],
                "filename": item["filename"],
                "title": item["title"],
                "path": p0,
                "rel": rel,
                "url": "/api/reports/file?path=" + quote(rel),
                "width": width,
                "height": height,
            })
        else:
            errors.append({"kind": item["kind"], "filename": item["filename"], "error": "Fluent 未生成该图片（请确认对应物理场/截面存在且数据已初始化）"})

    return {
        "ok": True,
        "out_dir": out_dir,
        "exported": exported,
        "errors": errors,
        "fluent_exec": {"done": res.get("done"), "failed": res.get("failed"), "failed_cmds": res.get("failed_cmds") or []},
    }
