# -*- coding: utf-8 -*-
"""
fluent_setup.py —— 储罐液体流域 ANSYS Fluent 22.1 自动化设置引擎（完全对齐 6.1 计算设置规范）

功能：
  1. 对齐《6.1 计算设置》9 项规范：
     (1) 网格质量检查 (/mesh/check) 与 Scale 尺度核对 (/mesh/scale-info)
     (2) 总体设置：压力基 + 重力项（开重力时参考密度勾选并设为 0）+ 稳态/瞬态
     (3) 计算模型：组分输运（Species Transport）+ 湍流模型，不求解能量方程
     (4) 材料：v5+、v4+（157 g/mol、1350 kg/m³、0.0044 Pa·s）与混合物
         （体积平均密度、质量平均粘度、扩散系数 1e-9 m²/s）
     (5) 边界条件：进口支持速度进口/质量流量进口（支持由流量 Q 自动换算），出口支持压力出口/自由流出
     (6) 求解器：稳态默认 Coupled + 伪时间步长（Pseudo Transient）
     (7) 控制方法：默认松弛因子，支持一键开启发散保守松弛因子
     (8) 监测：支持新建流体域内部监测点（Point）/监测线（Line）并挂接 v5+ 组分浓度监测
     (9) 初始化：混合初始化（Hybrid Initialization）+ 可选初始组分 Patch + 步数设置
  2. 生成零位置提示依赖的 ANSYS Fluent 22.1 配套文件：
     - <case>_materials.scm : 官方 propdb.scm 格式用户材料库
     - <case>_setup.jou     : 标准 Fluent 22.1 TUI Journal
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import subprocess
import time

FLUENT_CFG_FILE = "fluent_tank_config.json"
FLUENT_PRESETS_FILE = "fluent_tank_presets.json"


def _clean_mat_symbol(name: str, fallback: str) -> str:
    """Fluent Scheme 材料标识符：允许字母、数字、-、_、+（如 v5+ / v4+）"""
    s = re.sub(r"[^a-zA-Z0-9_\-\+]", "-", (name or "").strip().lower())
    s = re.sub(r"-+", "-", s).strip("-")
    if not s or not s[0].isalpha():
        return fallback
    return s[:48]


def _clean_id(name: str, fallback: str) -> str:
    """文件名/监测项安全标识符"""
    s = re.sub(r"[^a-zA-Z0-9_\-]", "-", (name or "").strip().lower())
    s = re.sub(r"-+", "-", s).strip("-")
    if not s or not s[0].isalpha():
        return fallback
    return s[:48]


def default_config() -> dict:
    """完全对齐《6.1 计算设置》规范的液流电池正极储罐默认 Fluent 设置"""
    return {
        "case_name": "tank_v5_v4",
        # 1. General（网格检查 + Scale + 求解器 + 速度格式 + 重力 + 参考密度=0）
        "general": {
            "solver_type": "pressure-based",
            "velocity_formulation": "absolute",  # absolute | relative
            "time_mode": "steady",           # steady | transient
            "mesh_check": True,
            "scale_info": True,
            "gravity_enabled": True,
            "gravity_axis": "-Y",            # -Y | -Z | -X | +Y | +Z | custom
            "gx": 0.0,
            "gy": -9.81,
            "gz": 0.0,
            "operating_pressure_pa": 101325.0,
            # 规范 6.1-(5)：启动重力项时，勾选参考密度并设置为 0
            "operating_density_enabled": True,
            "operating_density": 0.0,
        },
        # 2. Models（组分输运 + 湍流模型；规范 6.1-(3)：忽略温度影响，不求解能量方程）
        "models": {
            "viscous_model": "kw-sst",       # kw-sst | ke-standard | ke-realizable | ke-rng | laminar
            "ke_wall_treatment": "scalable-wall-functions",
            "species_enabled": True,
            "inlet_diffusion": True,
            "energy_enabled": False,
        },
        # 3. Materials（规范 6.1-(4)：V5+ / V4+，157 g/mol，1350 kg/m³，0.0044 Pa·s，扩散 1e-9 m²/s）
        "materials": {
            "v5": {
                "name": "v5+",
                "formula": "v5",
                "density": 1350.0,
                "viscosity": 0.0044,
                "molecular_weight": 157.0,
                "cp": 3200.0,
                "thermal_conductivity": 0.55,
            },
            "v4": {
                "name": "v4+",
                "formula": "v4",
                "density": 1350.0,
                "viscosity": 0.0044,
                "molecular_weight": 157.0,
                "cp": 3200.0,
                "thermal_conductivity": 0.55,
            },
            "mixture": {
                "name": "v5-v4-mixture",
                "density_law": "volume-weighted-mixing-law",   # 体积平均混合法
                "viscosity_law": "mass-weighted-mixing-law",   # 质量平均混合法
                "mass_diffusivity": 1.0e-9,                    # 1E-9 m²/s
            },
        },
        # 4. Cell Zone & Boundary Conditions（规范 6.1-(5)：质量/速度进口，压力/自由流出出口）
        "zones": {
            "fluid_zone": "fluid_domain",
            "tank_volume_m3": 15.23,
            "manual_geo_override": False,        # 默认由在线 Fluent 网格自动测算尺寸；离线/异形口可手动覆盖
            "domain_bbox_mm": {},                # 由 /mesh/check 自动获取流体域实际范围 {x_min,x_max,y_min,y_max,z_min,z_max} (mm)
            "zone_centroids_mm": {},             # 由 Fluent 自动获取 inlet/outlet/布管 等特征面真实质心 (mm)
            "inlet": {
                "name": "inlet",
                "bc_type": "velocity-inlet",     # velocity-inlet | mass-flow-inlet
                "input_mode": "flow_rate",       # flow_rate | velocity | mass_flow
                "flow_rate_m3h": 36.0,
                "diameter_mm": 142.0,
                "velocity_ms": 0.6347,
                "mass_flow_kgs": 13.5,
                "turb_intensity_pct": 5.0,
                "v5_mass_fraction": 1.0,
            },
            "outlet": {
                "name": "outlet",
                "bc_type": "pressure-outlet",    # pressure-outlet | outflow
                "gauge_pressure_pa": 0.0,
                "diameter_mm": 81.4,
                "backflow_turb_intensity_pct": 5.0,
                "backflow_v5_fraction": 0.0,
            },
            "wall_zones": [
                "fluid_outer_wall",
                "pipe_inner_wall",
                "pipe_outer_wall",
                "small_holes",
                "front_ports",
            ],
        },
        # 5. Solution Methods, Controls, Monitors & Initialization（规范 6.1-(6)(7)(8)(9)）
        "solution": {
            "pv_coupling": "coupled",            # coupled | simple | piso
            "pseudo_transient": True,            # 规范 6.1-(6)：稳态 Coupled + 伪时间步长法
            "pseudo_timescale_factor": 1.0,
            "discretization": "second-order",    # second-order | first-order
            # 规范 6.1-(7)：默认松弛因子，发散时可勾选降低
            "use_default_urf": True,
            "urf_pressure": 0.3,
            "urf_momentum": 0.5,
            "urf_turbulence": 0.6,
            "urf_species": 0.8,
            "residual_continuity": 1e-4,
            "residual_velocity": 1e-4,
            "residual_turbulence": 1e-4,
            "residual_species": 1e-5,
            # 规范 6.1-(8)：核心平衡判定监测（进出口 V5+ 占比、进出口压强、质量流量守恒）+ 可选罐内监测 + 内部点/线
            "monitors": {
                "io_pressure": True,     # 进出口压强同图对比
                "io_v5": True,           # 进出口 V5+ 占比同图对比
                "mass_balance": True,    # 进出口质量流量守恒同图对比
                "v5_tank_avg": False,    # 可选：罐内 V5+ 体积平均
                "v5_tank_min": False,    # 可选：罐内 V5+ 最低浓度（死区）
            },
            "auto_points_count": 0,      # 内部监测点数量 (0~30，支持 3/5/9/12/18/27 全域三维等分布)
            "auto_points_mode": "3d",    # 3d (三维全域覆盖) | vertical (仅中心轴底到顶)
            "auto_lines_count": 0,       # 内部监测线数量 (0~30，支持 3/5/9/12 多层多排横穿覆盖)
            "auto_line_axis": "auto",    # 监测线横穿轴向：auto (最长水平轴) | x | y | z
            "feature_planes": {
                "bottom_pipe": True,     # 底部布管水平截面（自动按布管/小孔高度定位）
                "io_plane": True,        # 进出口中心共面截面（自动识别共面轴向，如 XY 截面同时看进出口；不共面时自动拆为两张）
            },
            "auto_planes_count": 0,      # 死区观察等分截面数量 (0~20，支持 0/3/5/7/9)
            "auto_plane_axis": "vertical",  # vertical (水平分层从底到顶) | x | y | z
            "auto_planes_monitor": True, # 同时为截面创建 V5+ 均浓度监测（plot-planes-all）
            "monitor_points": [],
            "monitor_lines": [],
            "monitor_planes": [],
            # 规范 6.1-(9)：混合初始化
            "init_method": "hybrid",             # hybrid | standard
            "patch_enabled": False,              # 稳态默认关；瞬态混合时可开（初始满罐 V4+ -> Y_v5=0）
            "patch_v5_fraction": 0.0,
            "steady_iterations": 500,
            "transient_dt_s": 1.0,
            "transient_steps": 300,
            "transient_max_iter_per_step": 20,
            "autosave_freq": 20,
            "auto_run_calc": False,
            "auto_write_case": False,
        },
    }


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    if not isinstance(override, dict):
        return out
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _valid_bbox_mm(bbox: dict | None) -> dict | None:
    if not isinstance(bbox, dict):
        return None
    out = {}
    for ax in ("x", "y", "z"):
        k0, k1 = f"{ax}_min", f"{ax}_max"
        if k0 not in bbox or k1 not in bbox:
            return None
        try:
            lo, hi = float(bbox[k0]), float(bbox[k1])
        except Exception:
            return None
        if not (hi > lo):
            return None
        out[k0] = round(lo, 1)
        out[k1] = round(hi, 1)
    return out


def _axis_positions(lo: float, hi: float, count: int, margin: float = 0.05) -> list[tuple[float, float]]:
    """在 [lo, hi] 内贴近两端壁面按 margin ~ (1-margin) 等距布点/布线（count=1 取中点；count>=2 从 margin 到 1-margin 均匀铺开）"""
    if count <= 0:
        return []
    span = hi - lo
    if count == 1:
        pos = round(lo + 0.5 * span, 1)
        return [(pos, 50.0)]
    eff_lo = lo + margin * span
    eff_hi = hi - margin * span
    eff_span = eff_hi - eff_lo
    out = []
    for i in range(count):
        frac = i / float(count - 1)
        pos = round(eff_lo + frac * eff_span, 1)
        pct = round(((pos - lo) / span) * 100.0, 1) if abs(span) > 1e-9 else 50.0
        out.append((pos, pct))
    return out


def _factor_3d_points(n: int) -> tuple[int, int, int]:
    """将总点数 n 拆分为 (n_vertical层高, n_long主水平轴, n_short次水平轴) 以均匀覆盖整个三维流体域"""
    preset = {
        1: (1, 1, 1),
        2: (2, 1, 1),
        3: (3, 1, 1),
        4: (2, 2, 1),
        5: (5, 1, 1),
        6: (3, 2, 1),
        8: (2, 2, 2),
        9: (3, 3, 1),
        10: (5, 2, 1),
        12: (3, 2, 2),
        15: (5, 3, 1),
        16: (4, 2, 2),
        18: (3, 3, 2),
        20: (5, 2, 2),
        24: (4, 3, 2),
        27: (3, 3, 3),
        30: (5, 3, 2),
    }
    if n in preset:
        return preset[n]
    # 其余任意数字尽量按 3 层或因子分解，质数则沿高度等分
    for nv in (3, 4, 2, 5):
        if n % nv == 0 and n > nv:
            rem = n // nv
            for nh2 in (3, 2):
                if rem % nh2 == 0 and rem > nh2:
                    return (nv, rem // nh2, nh2)
            return (nv, rem, 1)
    return (n, 1, 1)


def _factor_2d_lines(n: int) -> tuple[int, int]:
    """将总监测线数 n 拆分为 (n_vertical层高, n_depth水平排数) 以横穿覆盖整个三维流体域"""
    preset = {
        1: (1, 1),
        2: (2, 1),
        3: (3, 1),
        4: (4, 1),
        5: (5, 1),
        6: (3, 2),
        8: (4, 2),
        9: (3, 3),
        10: (5, 2),
        12: (4, 3),
        15: (5, 3),
        16: (4, 4),
        18: (6, 3),
        20: (5, 4),
        24: (6, 4),
        25: (5, 5),
        27: (9, 3),
        30: (6, 5),
    }
    if n in preset:
        return preset[n]
    for nd in (3, 2, 4):
        if n % nd == 0 and n > nd:
            return (n // nd, nd)
    return (n, 1)


def compute_auto_monitors(cfg: dict) -> tuple[list, list, dict]:
    """根据当前模型真实包围盒与重力方向，在整个三维流体域内从底部到顶部均匀分布监测点与监测线"""
    g = cfg.get("general") or {}
    sol = cfg.get("solution") or {}
    z = cfg.get("zones") or {}
    v5_name = (cfg.get("materials") or {}).get("v5", {}).get("name") or "v5+"

    n_pts = max(0, min(30, int(sol.get("auto_points_count") or 0)))
    pt_mode = (sol.get("auto_points_mode") or "3d").strip().lower()
    if pt_mode not in ("3d", "vertical"):
        pt_mode = "3d"
    n_lns = max(0, min(30, int(sol.get("auto_lines_count") or 0)))
    ax_pref = (sol.get("auto_line_axis") or "auto").strip().lower()
    if ax_pref not in ("auto", "x", "y", "z"):
        ax_pref = "auto"

    # 判定垂直方向（底部 -> 顶部 = 重力反方向）
    gx = abs(float(g.get("gx") or 0.0))
    gy = abs(float(g.get("gy") or 0.0))
    gz = abs(float(g.get("gz") or 0.0))
    if not g.get("gravity_enabled", True) or (gx == 0.0 and gy == 0.0 and gz == 0.0):
        v_ax, up_pos = "y", True
    elif gy >= gx and gy >= gz:
        v_ax, up_pos = "y", float(g.get("gy") or -9.81) <= 0.0
    elif gz >= gx and gz >= gy:
        v_ax, up_pos = "z", float(g.get("gz") or -9.81) <= 0.0
    else:
        v_ax, up_pos = "x", float(g.get("gx") or -9.81) <= 0.0

    h_axes = [ax for ax in ("x", "y", "z") if ax != v_ax]
    bbox = _valid_bbox_mm(z.get("domain_bbox_mm"))
    meta = {"vertical_axis": v_ax, "up_positive": up_pos, "has_bbox": bool(bbox)}
    if not bbox:
        return [], [], meta

    v_min, v_max = bbox[f"{v_ax}_min"], bbox[f"{v_ax}_max"]
    v_bot = v_min if up_pos else v_max
    v_top = v_max if up_pos else v_min
    mids = {ax: round(0.5 * (bbox[f"{ax}_min"] + bbox[f"{ax}_max"]), 1) for ax in ("x", "y", "z")}
    spans = {ax: round(bbox[f"{ax}_max"] - bbox[f"{ax}_min"], 1) for ax in ("x", "y", "z")}
    # 水平主轴（较宽）与次轴（较窄）
    if spans[h_axes[0]] >= spans[h_axes[1]]:
        h_long, h_short = h_axes[0], h_axes[1]
    else:
        h_long, h_short = h_axes[1], h_axes[0]

    # 1. 生成监测点（支持 3D 全域贴壁外扩等分布，如 9=3×3×1、12=3×2×2、27=3×3×3）
    pts = []
    if n_pts > 0:
        nv, nh1, nh2 = (n_pts, 1, 1) if pt_mode == "vertical" else _factor_3d_points(n_pts)
        # 高度 5%~95% 覆盖近底与近顶；多列水平取 8%~92% 兼顾近壁覆盖与避开圆角出界
        h_margin = 0.08 if (nh1 > 1 and nh2 > 1) else 0.06
        v_list = _axis_positions(v_bot, v_top, nv, margin=0.05)
        h1_list = _axis_positions(bbox[f"{h_long}_min"], bbox[f"{h_long}_max"], nh1, margin=h_margin)
        h2_list = _axis_positions(bbox[f"{h_short}_min"], bbox[f"{h_short}_max"], nh2, margin=h_margin)
        idx = 0
        for iv, (v_pos, v_pct) in enumerate(v_list):
            for ih2, (h2_pos, _) in enumerate(h2_list):
                for ih1, (h1_pos, _) in enumerate(h1_list):
                    idx += 1
                    pos = dict(mids)
                    pos[v_ax] = v_pos
                    pos[h_long] = h1_pos
                    pos[h_short] = h2_pos
                    tag = f"L{iv+1}/{nv}" if (nh1 == 1 and nh2 == 1) else f"L{iv+1}/{nv} · {h_long.upper()}{ih1+1}/{nh1}" + (f" · {h_short.upper()}{ih2+1}/{nh2}" if nh2 > 1 else "")
                    pts.append({
                        "name": f"pt-{idx}",
                        "x_mm": pos["x"],
                        "y_mm": pos["y"],
                        "z_mm": pos["z"],
                        "height_pct": v_pct,
                        "grid_tag": tag,
                        "layout": f"{nv}层×{nh1}×{nh2}",
                        "field": v5_name,
                    })
        meta["points_layout"] = f"{nv}层高 × {nh1}({h_long.upper()}) × {nh2}({h_short.upper()})"

    # 2. 生成监测线（横穿主轴，按 高度层 × 水平排数 全域覆盖，如 9=3层×3排、12=4层×3排）
    if ax_pref == "auto" or ax_pref == v_ax:
        span_ax = h_long
        depth_ax = h_short
    else:
        span_ax = ax_pref
        depth_ax = h_short if span_ax == h_long else h_long

    lines = []
    if n_lns > 0:
        if ax_pref == v_ax:
            # 显式沿高度垂直画线时，在水平面 (h_long × h_short) 贴壁 5%~95% 二维等分布
            nd1, nd2 = _factor_2d_lines(n_lns)
            d1_list = _axis_positions(bbox[f"{h_long}_min"], bbox[f"{h_long}_max"], nd1, margin=0.05)
            d2_list = _axis_positions(bbox[f"{h_short}_min"], bbox[f"{h_short}_max"], nd2, margin=0.05)
            v_margin = 0.01 * (v_max - v_min)
            idx = 0
            for i2, (d2_pos, _) in enumerate(d2_list):
                for i1, (d1_pos, d1_pct) in enumerate(d1_list):
                    idx += 1
                    p0, p1 = dict(mids), dict(mids)
                    p0[h_long] = p1[h_long] = d1_pos
                    p0[h_short] = p1[h_short] = d2_pos
                    p0[v_ax] = round(v_min + v_margin, 1)
                    p1[v_ax] = round(v_max - v_margin, 1)
                    lines.append({
                        "name": f"line-{idx}",
                        "x0_mm": p0["x"], "y0_mm": p0["y"], "z0_mm": p0["z"],
                        "x1_mm": p1["x"], "y1_mm": p1["y"], "z1_mm": p1["z"],
                        "height_pct": d1_pct,
                        "grid_tag": f"{h_long.upper()}{i1+1}/{nd1} · {h_short.upper()}{i2+1}/{nd2}",
                        "layout": f"{nd1}×{nd2}竖线",
                        "span_axis": v_ax.upper(),
                        "field": v5_name,
                    })
            meta["lines_layout"] = f"{nd1}({h_long.upper()}) × {nd2}({h_short.upper()}) 竖向贯穿"
        else:
            nv, nd = _factor_2d_lines(n_lns)
            # 贴壁外扩：高度 5%~95%、前后排 5%~95%，横穿方向延展至 1%~99%
            v_list = _axis_positions(v_bot, v_top, nv, margin=0.05)
            d_list = _axis_positions(bbox[f"{depth_ax}_min"], bbox[f"{depth_ax}_max"], nd, margin=0.05)
            s_min, s_max = bbox[f"{span_ax}_min"], bbox[f"{span_ax}_max"]
            margin = 0.01 * (s_max - s_min)
            idx = 0
            for iv, (v_pos, v_pct) in enumerate(v_list):
                for idp, (d_pos, _) in enumerate(d_list):
                    idx += 1
                    p0, p1 = dict(mids), dict(mids)
                    p0[v_ax] = p1[v_ax] = v_pos
                    p0[depth_ax] = p1[depth_ax] = d_pos
                    p0[span_ax] = round(s_min + margin, 1)
                    p1[span_ax] = round(s_max - margin, 1)
                    tag = f"L{iv+1}/{nv}" if nd == 1 else f"L{iv+1}/{nv} · {depth_ax.upper()}{idp+1}/{nd}"
                    lines.append({
                        "name": f"line-{idx}",
                        "x0_mm": p0["x"], "y0_mm": p0["y"], "z0_mm": p0["z"],
                        "x1_mm": p1["x"], "y1_mm": p1["y"], "z1_mm": p1["z"],
                        "height_pct": v_pct,
                        "grid_tag": tag,
                        "layout": f"{nv}层×{nd}排",
                        "span_axis": span_ax.upper(),
                        "field": v5_name,
                    })
            meta["lines_layout"] = f"{nv}层高 × {nd}排({depth_ax.upper()}) 沿{span_ax.upper()}横穿"

    meta["line_span_axis"] = span_ax.upper() if ax_pref != v_ax else v_ax.upper()
    return pts, lines, meta


def compute_auto_planes(cfg: dict) -> list:
    """根据当前模型真实包围盒、重力方向与进出口/底部布管质心，自动生成特征截面与死区等分截面"""
    g = cfg.get("general") or {}
    sol = cfg.get("solution") or {}
    z = cfg.get("zones") or {}
    v5_name = (cfg.get("materials") or {}).get("v5", {}).get("name") or "v5+"
    bbox = _valid_bbox_mm(z.get("domain_bbox_mm"))
    if not bbox:
        return []

    # 判定垂直轴（重力轴）
    gx = abs(float(g.get("gx") or 0.0))
    gy = abs(float(g.get("gy") or 0.0))
    gz = abs(float(g.get("gz") or 0.0))
    if not g.get("gravity_enabled", True) or (gx == 0.0 and gy == 0.0 and gz == 0.0):
        v_ax, up_pos = "y", True
    elif gy >= gx and gy >= gz:
        v_ax, up_pos = "y", float(g.get("gy") or -9.81) <= 0.0
    elif gz >= gx and gz >= gy:
        v_ax, up_pos = "z", float(g.get("gz") or -9.81) <= 0.0
    else:
        v_ax, up_pos = "x", float(g.get("gx") or -9.81) <= 0.0

    h_axes = [ax for ax in ("x", "y", "z") if ax != v_ax]
    plane_type_map = {"x": "yz-plane", "y": "zx-plane", "z": "xy-plane"}
    v_min, v_max = bbox[f"{v_ax}_min"], bbox[f"{v_ax}_max"]
    v_bot = v_min if up_pos else v_max
    v_top = v_max if up_pos else v_min
    centroids = z.get("zone_centroids_mm") or {}

    def _pick_pipe_normal(c_dict: dict) -> tuple[str, float]:
        """自动判断管口轴向，选择穿过管轴与重力轴的纵剖面法向"""
        # 比较管口质心距离两个水平边界面的远近：离哪个水平轴边界更近，说明管子沿该轴进出，法向取另一水平轴
        d0 = min(abs(c_dict[f"{h_axes[0]}_mm"] - bbox[f"{h_axes[0]}_min"]),
                 abs(bbox[f"{h_axes[0]}_max"] - c_dict[f"{h_axes[0]}_mm"]))
        d1 = min(abs(c_dict[f"{h_axes[1]}_mm"] - bbox[f"{h_axes[1]}_min"]),
                 abs(bbox[f"{h_axes[1]}_max"] - c_dict[f"{h_axes[1]}_mm"]))
        n_ax = h_axes[1] if d0 < d1 else h_axes[0]
        return n_ax, round(float(c_dict[f"{n_ax}_mm"]), 1)

    planes = []
    fp = sol.get("feature_planes") or {}

    # 1. 底部布管水平截面（优先按 small_holes / pipe 类壁面质心高度定位，无则取底部 10% 高度）
    if fp.get("bottom_pipe", True):
        pipe_src = None
        for cand_kw in ("small_holes", "hole", "pipe_outer", "pipe_inner", "pipe"):
            for zn, cd in centroids.items():
                if cand_kw in zn.lower() and isinstance(cd, dict) and f"{v_ax}_mm" in cd:
                    pipe_src = (zn, round(float(cd[f"{v_ax}_mm"]), 1))
                    break
            if pipe_src:
                break
        if pipe_src:
            src_name, coord_mm = pipe_src
            desc = f"底部布管水平面（按 {src_name} 质心定位）"
        else:
            coord_mm = round(v_bot + 0.10 * (v_top - v_bot), 1)
            desc = "底部布管水平面（默认底部 10% 高度）"
        planes.append({
            "name": "plane-bottom-pipe",
            "plane_type": plane_type_map[v_ax],
            "normal_axis": v_ax.upper(),
            "coord_mm": coord_mm,
            "desc": desc,
            "kind": "feature",
            "field": v5_name,
        })

    # 2. 进出口中心共面截面（自动识别 inlet 与 outlet 共面轴向，切 1 张同时看进/出口流场；若新模型不共面则自动拆为 2 张）
    in_name = (z.get("inlet") or {}).get("name") or "inlet"
    out_name = (z.get("outlet") or {}).get("name") or "outlet"
    io_enabled = fp.get("io_plane")
    if io_enabled is None:
        io_enabled = bool(fp.get("inlet_pipe", True) or fp.get("outlet_pipe", True))
    if io_enabled:
        in_cd = centroids.get(in_name)
        out_cd = centroids.get(out_name)
        has_in = isinstance(in_cd, dict) and all(f"{a}_mm" in in_cd for a in ("x", "y", "z"))
        has_out = isinstance(out_cd, dict) and all(f"{a}_mm" in out_cd for a in ("x", "y", "z"))
        plane_label_map = {"x": "YZ 截面", "y": "XZ 截面", "z": "XY 截面"}
        if has_in and has_out:
            spans = {ax: max(1.0, bbox[f"{ax}_max"] - bbox[f"{ax}_min"]) for ax in ("x", "y", "z")}
            cands = []
            for ax in ("x", "y", "z"):
                v_in, v_out = float(in_cd[f"{ax}_mm"]), float(out_cd[f"{ax}_mm"])
                mid = 0.5 * (v_in + v_out)
                rel_diff = abs(v_in - v_out) / spans[ax]
                wall_clr = min(mid - bbox[f"{ax}_min"], bbox[f"{ax}_max"] - mid) / spans[ax]
                if rel_diff <= 0.08 and wall_clr >= 0.01:
                    cands.append((rel_diff, -wall_clr, ax, round(mid, 1)))
            if cands:
                cands.sort()
                _, _, n_ax, coord_mm = cands[0]
                planes.append({
                    "name": "plane-inlet-outlet",
                    "plane_type": plane_type_map[n_ax],
                    "normal_axis": n_ax.upper(),
                    "coord_mm": coord_mm,
                    "desc": f"进出口中心共面 {plane_label_map[n_ax]}（同时过 {in_name} 与 {out_name} 质心）",
                    "kind": "feature",
                    "field": v5_name,
                })
            else:
                # 若换用进出口三维错开、不共面的模型，自动回退为两张独立截面
                n_ax1, c1 = _pick_pipe_normal(in_cd)
                n_ax2, c2 = _pick_pipe_normal(out_cd)
                planes.append({
                    "name": "plane-inlet",
                    "plane_type": plane_type_map[n_ax1],
                    "normal_axis": n_ax1.upper(),
                    "coord_mm": c1,
                    "desc": f"进口管中心截面（进出口不共面，自动拆分为 {in_name} 独立截面）",
                    "kind": "feature",
                    "field": v5_name,
                })
                planes.append({
                    "name": "plane-outlet",
                    "plane_type": plane_type_map[n_ax2],
                    "normal_axis": n_ax2.upper(),
                    "coord_mm": c2,
                    "desc": f"出口管中心截面（进出口不共面，自动拆分为 {out_name} 独立截面）",
                    "kind": "feature",
                    "field": v5_name,
                })
        elif has_in or has_out:
            cd = in_cd if has_in else out_cd
            src = in_name if has_in else out_name
            n_ax, coord_mm = _pick_pipe_normal(cd)
            planes.append({
                "name": "plane-inlet-outlet",
                "plane_type": plane_type_map[n_ax],
                "normal_axis": n_ax.upper(),
                "coord_mm": coord_mm,
                "desc": f"进出口中心截面（按 {src} 质心定位）",
                "kind": "feature",
                "field": v5_name,
            })
        else:
            n_ax = "z" if "z" in h_axes else h_axes[0]
            coord_mm = round(0.5 * (bbox[f"{n_ax}_min"] + bbox[f"{n_ax}_max"]), 1)
            planes.append({
                "name": "plane-inlet-outlet",
                "plane_type": plane_type_map[n_ax],
                "normal_axis": n_ax.upper(),
                "coord_mm": coord_mm,
                "desc": f"进出口中心共面截面（待同步 {in_name}/{out_name} 质心自动定位）",
                "kind": "feature",
                "field": v5_name,
            })

    # 4. 死区观察等分截面（plane-1 .. plane-N）
    n_pl = max(0, min(20, int(sol.get("auto_planes_count") or 0)))
    pl_ax_pref = (sol.get("auto_plane_axis") or "vertical").strip().lower()
    if pl_ax_pref in ("x", "y", "z"):
        s_ax = pl_ax_pref
        s_lo, s_hi = bbox[f"{s_ax}_min"], bbox[f"{s_ax}_max"]
        if s_ax == v_ax and not up_pos:
            s_lo, s_hi = s_hi, s_lo
    else:
        s_ax = v_ax
        s_lo, s_hi = v_bot, v_top
    if n_pl > 0:
        pos_list = _axis_positions(s_lo, s_hi, n_pl, margin=0.05)
        for idx, (pos_mm, pct) in enumerate(pos_list, 1):
            planes.append({
                "name": f"plane-{idx}",
                "plane_type": plane_type_map[s_ax],
                "normal_axis": s_ax.upper(),
                "coord_mm": pos_mm,
                "desc": f"死区等分切片 {idx}/{n_pl}（{pct}%）",
                "kind": "slice",
                "field": v5_name,
            })

    return planes


def _apply_gravity_axis(cfg: dict):
    g = cfg["general"]
    ax = (g.get("gravity_axis") or "-Y").strip().upper()
    preset = {
        "-Y": (0.0, -9.81, 0.0),
        "+Y": (0.0, 9.81, 0.0),
        "-Z": (0.0, 0.0, -9.81),
        "+Z": (0.0, 0.0, 9.81),
        "-X": (-9.81, 0.0, 0.0),
        "+X": (9.81, 0.0, 0.0),
    }
    if ax in preset:
        g["gx"], g["gy"], g["gz"] = preset[ax]
    else:
        g["gx"] = float(g.get("gx") or 0.0)
        g["gy"] = float(g.get("gy") or 0.0)
        g["gz"] = float(g.get("gz") or 0.0)


def normalize_config(raw: dict | None) -> dict:
    cfg = _deep_merge(default_config(), raw or {})
    _apply_gravity_axis(cfg)

    mats = cfg["materials"]
    mats["v5"]["name"] = _clean_mat_symbol(mats["v5"].get("name"), "v5+")
    mats["v4"]["name"] = _clean_mat_symbol(mats["v4"].get("name"), "v4+")
    if mats["v5"]["name"] == mats["v4"]["name"]:
        mats["v4"]["name"] = mats["v5"]["name"] + "-b"
    mats["mixture"]["name"] = _clean_id(mats["mixture"].get("name"), "v5-v4-mixture")

    rho_in = max(1.0, float(mats["v5"].get("density") or 1350.0))

    # 入口体积流量 / 流速 / 质量流量三者自动联动换算
    inl = cfg["zones"]["inlet"]
    d_in_m = max(0.001, float(inl.get("diameter_mm") or 142.0) / 1000.0)
    a_in = math.pi * (d_in_m * 0.5) ** 2
    mode = (inl.get("input_mode") or "flow_rate").strip().lower()
    if mode == "velocity":
        v_ms = max(0.0, float(inl.get("velocity_ms") or 0.0))
        q_m3s = v_ms * a_in
        inl["flow_rate_m3h"] = round(q_m3s * 3600.0, 3)
        inl["mass_flow_kgs"] = round(q_m3s * rho_in, 4)
    elif mode == "mass_flow":
        mdot = max(0.0, float(inl.get("mass_flow_kgs") or 0.0))
        q_m3s = mdot / rho_in
        inl["flow_rate_m3h"] = round(q_m3s * 3600.0, 3)
        inl["velocity_ms"] = round(q_m3s / a_in, 5) if a_in > 0 else 0.0
    else:
        q_m3h = max(0.0, float(inl.get("flow_rate_m3h") or 0.0))
        q_m3s = q_m3h / 3600.0
        inl["velocity_ms"] = round(q_m3s / a_in, 5) if a_in > 0 else 0.0
        inl["mass_flow_kgs"] = round(q_m3s * rho_in, 4)

    inl["v5_mass_fraction"] = min(1.0, max(0.0, float(inl.get("v5_mass_fraction") if inl.get("v5_mass_fraction") is not None else 1.0)))
    outl = cfg["zones"]["outlet"]
    outl["backflow_v5_fraction"] = min(1.0, max(0.0, float(outl.get("backflow_v5_fraction") or 0.0)))
    cfg["solution"]["patch_v5_fraction"] = min(1.0, max(0.0, float(cfg["solution"].get("patch_v5_fraction") or 0.0)))

    # 清洗包围盒与等分监测点/线/截面设置
    bbox = _valid_bbox_mm(cfg["zones"].get("domain_bbox_mm"))
    cfg["zones"]["domain_bbox_mm"] = bbox or {}
    if not isinstance(cfg["zones"].get("zone_centroids_mm"), dict):
        cfg["zones"]["zone_centroids_mm"] = {}

    sol = cfg["solution"]
    try:
        sol["auto_points_count"] = max(0, min(30, int(sol.get("auto_points_count") or 0)))
    except Exception:
        sol["auto_points_count"] = 0
    pt_mode = (sol.get("auto_points_mode") or "3d").strip().lower()
    sol["auto_points_mode"] = pt_mode if pt_mode in ("3d", "vertical") else "3d"
    try:
        sol["auto_lines_count"] = max(0, min(30, int(sol.get("auto_lines_count") or 0)))
    except Exception:
        sol["auto_lines_count"] = 0
    ax_pref = (sol.get("auto_line_axis") or "auto").strip().lower()
    sol["auto_line_axis"] = ax_pref if ax_pref in ("auto", "x", "y", "z") else "auto"

    fp = sol.get("feature_planes")
    if not isinstance(fp, dict):
        fp = {}
    io_pl_val = fp.get("io_plane")
    if io_pl_val is None:
        io_pl_val = bool(fp.get("inlet_pipe", True) or fp.get("outlet_pipe", True))
    sol["feature_planes"] = {
        "bottom_pipe": bool(fp.get("bottom_pipe", True)),
        "io_plane": bool(io_pl_val),
    }
    try:
        sol["auto_planes_count"] = max(0, min(20, int(sol.get("auto_planes_count") or 0)))
    except Exception:
        sol["auto_planes_count"] = 0
    pl_ax = (sol.get("auto_plane_axis") or "vertical").strip().lower()
    sol["auto_plane_axis"] = pl_ax if pl_ax in ("vertical", "x", "y", "z") else "vertical"
    sol["auto_planes_monitor"] = bool(sol.get("auto_planes_monitor", True))

    auto_pts, auto_lines, mon_meta = compute_auto_monitors(cfg)
    sol["monitor_points"] = auto_pts
    sol["monitor_lines"] = auto_lines
    sol["monitor_layout_meta"] = mon_meta
    sol["monitor_planes"] = compute_auto_planes(cfg)

    return cfg


def load_fluent_config(app_dir: str) -> dict:
    p = os.path.join(app_dir, FLUENT_CFG_FILE)
    raw = {}
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                raw = json.load(f) or {}
        except Exception:
            raw = {}
    return normalize_config(raw)


def save_fluent_config(app_dir: str, cfg: dict) -> dict:
    norm = normalize_config(cfg)
    p = os.path.join(app_dir, FLUENT_CFG_FILE)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(norm, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return norm


def compute_engineering_metrics(cfg: dict) -> dict:
    """核算储罐流体域关键 CFD 工况参数与 6.1 规范符合性检查"""
    cfg = normalize_config(cfg)
    g = cfg["general"]
    m = cfg["models"]
    v5 = cfg["materials"]["v5"]
    v4 = cfg["materials"]["v4"]
    inl = cfg["zones"]["inlet"]
    outl = cfg["zones"]["outlet"]
    sol = cfg["solution"]

    rho5 = max(1.0, float(v5["density"]))
    mu5 = max(1e-7, float(v5["viscosity"]))
    rho4 = max(1.0, float(v4["density"]))
    mu4 = max(1e-7, float(v4["viscosity"]))
    nu5 = mu5 / rho5
    nu4 = mu4 / rho4
    nu_avg = 0.5 * (nu5 + nu4)
    drho = rho5 - rho4

    d_in = max(0.001, float(inl["diameter_mm"]) / 1000.0)
    d_out = max(0.001, float(outl["diameter_mm"]) / 1000.0)
    a_in = math.pi * (d_in * 0.5) ** 2
    a_out = math.pi * (d_out * 0.5) ** 2
    u_in = float(inl["velocity_ms"])
    q_m3s = u_in * a_in
    q_m3h = q_m3s * 3600.0
    mdot = q_m3s * rho5
    u_out = q_m3s / a_out if a_out > 0 else 0.0

    re_in = u_in * d_in / nu5 if nu5 > 0 else 0.0
    re_out = u_out * d_out / nu_avg if nu_avg > 0 else 0.0

    vol_m3 = max(0.01, float(cfg["zones"].get("tank_volume_m3") or 15.23))
    tau_s = (vol_m3 / q_m3s) if q_m3s > 1e-9 else 0.0

    # 规范 6.1 逐条检查
    checks = []
    if (g.get("solver_type") or "pressure-based") != "pressure-based":
        checks.append({"level": "warn", "text": "当前选了密度基（Density-Based）；储罐电解液为不可压缩低速液相流，规范 6.1-(2) 要求使用压力基（Pressure-Based）。"})
    if g.get("gravity_enabled"):
        g_mag = math.sqrt(g["gx"] ** 2 + g["gy"] ** 2 + g["gz"] ** 2)
        if g_mag < 0.1:
            checks.append({"level": "warn", "text": "已开启重力但重力矢量模长为 0，请确认 gx/gy/gz 方向。"})
        elif (not g.get("operating_density_enabled")) or abs(float(g.get("operating_density") or 0.0)) > 1e-6:
            checks.append({"level": "warn", "text": "规范 6.1-(5) 要求：启动重力项时，必须勾选参考密度（Operating Density）并设置为 0。"})
        else:
            checks.append({"level": "ok", "text": "重力已开启（%.2f, %.2f, %.2f m/s²），且参考密度已按规范勾选设为 0。" % (g["gx"], g["gy"], g["gz"])})
    else:
        checks.append({"level": "warn", "text": "未开启重力项：按规范 6.1-(2) 建议在 General 中开启 Gravity。"})

    if not m.get("energy_enabled"):
        checks.append({"level": "ok", "text": "能量方程关闭（符合规范 6.1-(3)：忽略温度影响）。"})
    else:
        checks.append({"level": "info", "text": "当前开启了能量方程；规范 6.1-(3) 默认忽略温度影响、不求解能量方程。"})

    if g.get("time_mode") == "steady":
        if sol.get("pv_coupling") == "coupled" and sol.get("pseudo_transient"):
            checks.append({"level": "ok", "text": "稳态求解已采用 Coupled + 伪时间步长法（符合规范 6.1-(6)）。"})
        else:
            checks.append({"level": "warn", "text": "规范 6.1-(6) 推荐稳态计算采用 Coupled 结合伪时间步长（Pseudo Transient）。"})
    else:
        sim_t = float(sol.get("transient_dt_s") or 1.0) * int(sol.get("transient_steps") or 300)
        checks.append({"level": "info", "text": "瞬态总模拟时长 %.0f s（%.1f min），占储罐理论停留时间（%.1f min）的 %.1f%%。" % (
            sim_t, sim_t / 60.0, tau_s / 60.0, (100.0 * sim_t / tau_s) if tau_s > 0 else 0.0
        )})

    if re_out >= 4000 and m.get("viscous_model") == "laminar":
        checks.append({"level": "warn", "text": "出口/主管道雷诺数 %.0f（湍流区），建议使用 k-ω SST 或标准 k-ε。" % re_out})
    else:
        checks.append({"level": "ok", "text": "湍流模型 %s 与工况雷诺数（进口 %.0f / 出口 %.0f）匹配。" % (m.get("viscous_model"), re_in, re_out)})

    return {
        "q_m3h": round(q_m3h, 3),
        "q_m3s": round(q_m3s, 6),
        "mass_flow_kgs": round(mdot, 4),
        "u_in_ms": round(u_in, 4),
        "u_out_ms": round(u_out, 4),
        "a_in_mm2": round(a_in * 1e6, 1),
        "a_out_mm2": round(a_out * 1e6, 1),
        "re_in": round(re_in, 0),
        "re_out": round(re_out, 0),
        "nu_v5": nu5,
        "nu_v4": nu4,
        "delta_rho": round(drho, 2),
        "residence_time_s": round(tau_s, 1),
        "residence_time_min": round(tau_s / 60.0, 2),
        "checks": checks,
    }


def generate_materials_scm(cfg: dict) -> str:
    """生成 ANSYS Fluent 22.1 标准用户材料库文件（propdb.scm 格式）"""
    cfg = normalize_config(cfg)
    v5 = cfg["materials"]["v5"]
    v4 = cfg["materials"]["v4"]
    mix = cfg["materials"]["mixture"]

    v5_name = v5["name"]
    v4_name = v4["name"]
    mix_name = mix["name"]
    v5_form = _clean_id(v5.get("formula") or "v5", "v5")
    v4_form = _clean_id(v4.get("formula") or "v4", "v4")

    dens_law = mix.get("density_law") or "volume-weighted-mixing-law"
    if dens_law == "constant":
        avg_rho = round(0.5 * (float(v5["density"]) + float(v4["density"])), 4)
        mix_dens_expr = f"(density (constant . {avg_rho}))"
    else:
        mix_dens_expr = f"(density ({dens_law} . #f))"

    visc_law = mix.get("viscosity_law") or "mass-weighted-mixing-law"
    if visc_law == "constant":
        avg_mu = round(0.5 * (float(v5["viscosity"]) + float(v4["viscosity"])), 7)
        mix_visc_expr = f"(viscosity (constant . {avg_mu}))"
    else:
        mix_visc_expr = f"(viscosity ({visc_law} . #f))"

    diff = float(mix.get("mass_diffusivity") or 1.0e-9)

    lines = [
        ";;; MeshKit AI - ANSYS Fluent 22.1 User-Defined Material Database",
        f";;; Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        ";;; Spec 6.1-(4): V5+ / V4+ (MW=157 g/mol, rho=1350 kg/m3, mu=0.0044 Pa.s, D=1e-9 m2/s)",
        "(",
        f" ({v5_name}",
        "  fluid",
        f"  (chemical-formula . {v5_form})",
        f"  (density (constant . {float(v5['density']):g}))",
        f"  (specific-heat (constant . {float(v5['cp']):g}))",
        f"  (thermal-conductivity (constant . {float(v5['thermal_conductivity']):g}))",
        f"  (viscosity (constant . {float(v5['viscosity']):g}))",
        f"  (molecular-weight (constant . {float(v5['molecular_weight']):g}))",
        " )",
        "",
        f" ({v4_name}",
        "  fluid",
        f"  (chemical-formula . {v4_form})",
        f"  (density (constant . {float(v4['density']):g}))",
        f"  (specific-heat (constant . {float(v4['cp']):g}))",
        f"  (thermal-conductivity (constant . {float(v4['thermal_conductivity']):g}))",
        f"  (viscosity (constant . {float(v4['viscosity']):g}))",
        f"  (molecular-weight (constant . {float(v4['molecular_weight']):g}))",
        " )",
        "",
        f" ({mix_name}",
        "  mixture",
        "  (chemical-formula . #f)",
        f"  (species (names {v5_name} {v4_name}))",
        f"  {mix_dens_expr}",
        "  (specific-heat (mixing-law . #f))",
        "  (thermal-conductivity (mass-weighted-mixing-law . #f))",
        f"  {mix_visc_expr}",
        f"  (mass-diffusivity (constant-dilute-appx {diff:.6e}))",
        " )",
        ")",
        "",
    ]
    return "\n".join(lines)


def generate_journal(cfg: dict, scm_path: str, out_dir: str) -> str:
    """生成严格对齐《6.1 计算设置》的 ANSYS Fluent 22.1 标准 TUI Journal (.jou)"""
    cfg = normalize_config(cfg)
    g = cfg["general"]
    m = cfg["models"]
    v5 = cfg["materials"]["v5"]
    v4 = cfg["materials"]["v4"]
    mix = cfg["materials"]["mixture"]
    z = cfg["zones"]
    inl = z["inlet"]
    outl = z["outlet"]
    sol = cfg["solution"]
    metrics = compute_engineering_metrics(cfg)

    scm_fwd = scm_path.replace("\\", "/")
    out_fwd = out_dir.replace("\\", "/")
    case_tag = _clean_id(cfg.get("case_name") or "tank_v5_v4", "tank-v5-v4")

    v5_name = v5["name"]
    v4_name = v4["name"]
    mix_name = mix["name"]
    fzone = (z.get("fluid_zone") or "fluid_domain").strip()
    in_name = (inl.get("name") or "inlet").strip()
    out_name = (outl.get("name") or "outlet").strip()

    lines = [
        "; ==========================================================================",
        f"; MeshKit AI — ANSYS Fluent 22.1 储罐流体域自动化设置脚本 ({case_tag})",
        f"; 生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')} （依据 6.1 计算设置规范）",
        f"; 工况摘要: Q={metrics['q_m3h']} m3/h ({metrics['mass_flow_kgs']} kg/s) | U_in={metrics['u_in_ms']} m/s | Re_in={int(metrics['re_in'])} | Re_out={int(metrics['re_out'])}",
        "; 使用方式: 在已打开的 Fluent 菜单点击 File -> Read -> Journal... 选择本文件",
        "; ==========================================================================",
        "",
        "/file/set-batch-options no no no",
        "",
        "; ---------------- 1. 网格质量检查与 Scale 尺度核对（规范 6.1-(1)） ----------------",
    ]
    if g.get("mesh_check", True):
        lines.append("/mesh/check")
    if g.get("scale_info", True):
        lines.append("/mesh/scale-info")

    vel_abs = (g.get("velocity_formulation") or "absolute").strip().lower() != "relative"
    if g.get("solver_type") in ("density-based", "density-based-implicit", "density-based-explicit"):
        vel_abs = True  # Fluent 密度基求解器仅支持绝对速度格式
    lines.extend([
        "",
        "; ---------------- 2. 总体设置 General：压力基/密度基、速度格式、稳态/瞬态、重力与参考密度（规范 6.1-(2)/(5)） ----------------",
        f"/define/models/solver/{'density-based-explicit' if g.get('solver_type') == 'density-based-explicit' else ('density-based-implicit' if g.get('solver_type') in ('density-based', 'density-based-implicit') else 'pressure-based')} yes",
        f"(rpsetvar 'solve-absolute-velocities? {'#t' if vel_abs else '#f'})",
    ])
    if g.get("time_mode") == "transient":
        lines.append("/define/models/unsteady-2nd-order yes")
    else:
        lines.append("/define/models/steady yes")

    if g.get("gravity_enabled", True):
        lines.append(
            f"/define/operating-conditions/gravity yes {float(g['gx']):g} {float(g['gy']):g} {float(g['gz']):g}"
        )
    else:
        lines.append("/define/operating-conditions/gravity no")

    lines.append(f"/define/operating-conditions/operating-pressure {float(g['operating_pressure_pa']):g}")
    if g.get("gravity_enabled", True) and g.get("operating_density_enabled", True):
        lines.append(f"; 规范 6.1-(5)：启动重力项时勾选参考密度并设为 {float(g.get('operating_density') or 0.0):g}")
        lines.append(f"/define/operating-conditions/operating-density yes {float(g.get('operating_density') or 0.0):g}")
    else:
        lines.append("/define/operating-conditions/operating-density no")

    lines.extend([
        "",
        "; ---------------- 3. Fluid 材料组分添加：先在 Fluid 中导入 V5+、V4+（规范 6.1-(4)） ----------------",
        f'; 通过用户材料库 "{scm_fwd}" 先导入流体组分 {v5_name} 与 {v4_name}',
        f'/define/materials/data-base/database-type user-defined "{scm_fwd}"',
        f"/define/materials/copy fluid {v5_name}",
        f"/define/materials/copy fluid {v4_name}",
        "/define/materials/data-base/database-type fluent-database",
        "",
        "; ---------------- 4. 计算模型 Models 与混合物 Mixture：湍流、不求能量、Species 与混合物（规范 6.1-(3)/(4)） ----------------",
    ])
    vm = m.get("viscous_model") or "kw-sst"
    if vm == "kw-sst":
        lines.append("/define/models/viscous/kw-sst yes")
    elif vm == "ke-standard":
        lines.append("/define/models/viscous/ke-standard yes")
        wt = m.get("ke_wall_treatment") or "scalable-wall-functions"
        if wt == "scalable-wall-functions":
            lines.append("/define/models/viscous/near-wall-treatment/scalable-wall-functions yes")
        elif wt == "enhanced-wall-treatment":
            lines.append("/define/models/viscous/near-wall-treatment/enhanced-wall-treatment yes")
        else:
            lines.append("/define/models/viscous/near-wall-treatment/standard-wall-fn yes")
    elif vm == "ke-realizable":
        lines.append("/define/models/viscous/ke-realizable yes")
        wt = m.get("ke_wall_treatment") or "scalable-wall-functions"
        if wt == "scalable-wall-functions":
            lines.append("/define/models/viscous/near-wall-treatment/scalable-wall-functions yes")
        elif wt == "enhanced-wall-treatment":
            lines.append("/define/models/viscous/near-wall-treatment/enhanced-wall-treatment yes")
    elif vm == "ke-rng":
        lines.append("/define/models/viscous/ke-rng yes")
    else:
        lines.append("/define/models/viscous/laminar yes")

    if m.get("energy_enabled"):
        lines.append("/define/models/energy yes no no no yes")
    else:
        lines.append("; 规范 6.1-(3)：忽略温度影响，保持能量方程关闭")
        lines.append("/define/models/energy no")

    if m.get("species_enabled", True):
        lines.append(f'/define/materials/data-base/database-type user-defined "{scm_fwd}"')
        lines.append(f"/define/models/species/species-transport? yes {mix_name}")
        if m.get("inlet_diffusion", True):
            lines.append("/define/models/species/inlet-diffusion? yes")
        lines.append("/define/materials/data-base/database-type fluent-database")

    mat_for_zone = mix_name if m.get("species_enabled", True) else v5_name
    lines.extend([
        "",
        "; ---------------- 5. 流体域 Cell Zone 与边界条件 Boundary Conditions（规范 6.1-(5)） ----------------",
    ])
    if not m.get("species_enabled", True):
        lines.append(f'/define/boundary-conditions/set/fluid {fzone} () material yes {mat_for_zone} q')

    d_in_m = round(float(inl["diameter_mm"]) / 1000.0, 5)
    d_out_m = round(float(outl["diameter_mm"]) / 1000.0, 5)
    in_bc_type = (inl.get("bc_type") or "velocity-inlet").strip().lower()
    if in_bc_type == "mass-flow-inlet":
        lines.append(f"/define/boundary-conditions/modify-zones/zone-type {in_name} mass-flow-inlet")
        in_parts = [
            f"/define/boundary-conditions/set/mass-flow-inlet {in_name} ()",
            f"mass-flow no {float(inl['mass_flow_kgs']):g}",
        ]
    else:
        lines.append(f"/define/boundary-conditions/modify-zones/zone-type {in_name} velocity-inlet")
        in_parts = [
            f"/define/boundary-conditions/set/velocity-inlet {in_name} ()",
            f"vmag no {float(inl['velocity_ms']):g}",
        ]
    if vm != "laminar":
        in_parts.extend([
            "ke-spec no no no yes",
            f"turb-intensity {float(inl['turb_intensity_pct']):g}",
            f"turb-hydraulic-diam {d_in_m:g}",
        ])
    if m.get("species_enabled", True):
        in_parts.extend([
            "species-in-mole-fractions no",
            f"mf no {float(inl['v5_mass_fraction']):g}",
        ])
    in_parts.append("q")
    lines.append(" ".join(in_parts))

    out_bc_type = (outl.get("bc_type") or "pressure-outlet").strip().lower()
    if out_bc_type == "outflow":
        lines.append(f"/define/boundary-conditions/modify-zones/zone-type {out_name} outflow")
    else:
        lines.append(f"/define/boundary-conditions/modify-zones/zone-type {out_name} pressure-outlet")
        out_parts = [
            f"/define/boundary-conditions/set/pressure-outlet {out_name} ()",
            f"gauge-pressure no {float(outl.get('gauge_pressure_pa') or 0.0):g}",
        ]
        if vm != "laminar":
            out_parts.extend([
                "ke-spec no no no yes",
                f"turb-intensity {float(outl.get('backflow_turb_intensity_pct') or 5.0):g}",
                f"turb-hydraulic-diam {d_out_m:g}",
            ])
        if m.get("species_enabled", True):
            out_parts.extend([
                "species-in-mole-fractions no",
                f"mf no {float(outl.get('backflow_v5_fraction') or 0.0):g}",
            ])
        out_parts.append("q")
        lines.append(" ".join(out_parts))

    lines.extend([
        "",
        "; ---------------- 6. 求解器方法与控制方法（规范 6.1-(6)/(7)） ----------------",
    ])
    pv_map = {"simple": 20, "simplec": 21, "piso": 22, "coupled": 24}
    pv_code = pv_map.get((sol.get("pv_coupling") or "coupled").lower(), 24)
    lines.append(f"/solve/set/p-v-coupling {pv_code}")
    if g.get("time_mode") == "steady" and pv_code == 24:
        if sol.get("pseudo_transient", True):
            tsf = float(sol.get("pseudo_timescale_factor") or 1.0)
            lines.append(f"/solve/set/pseudo-transient yes yes 1 {tsf:g} 0")
        else:
            lines.append("/solve/set/pseudo-transient no")

    disc = 1 if (sol.get("discretization") == "second-order") else 0
    lines.append(f"/solve/set/discretization-scheme/pressure {12 if disc == 1 else 10}")
    lines.append(f"/solve/set/discretization-scheme/mom {disc}")
    if vm in ("ke-standard", "ke-realizable", "ke-rng"):
        lines.append(f"/solve/set/discretization-scheme/k {disc}")
        lines.append(f"/solve/set/discretization-scheme/epsilon {disc}")
    elif vm == "kw-sst":
        lines.append(f"/solve/set/discretization-scheme/k {disc}")
        lines.append(f"/solve/set/discretization-scheme/omega {disc}")
    if m.get("species_enabled", True):
        lines.append(f"/solve/set/discretization-scheme/species-0 {disc}")

    # 规范 6.1-(7)：默认松弛因子；若勾选保守模式则调低松弛因子
    if not sol.get("use_default_urf", True):
        lines.append("; 已启用发散保守松弛因子（规范 6.1-(7)）")
        lines.append(f"/solve/set/under-relaxation/pressure {float(sol.get('urf_pressure') or 0.3):g}")
        lines.append(f"/solve/set/under-relaxation/mom {float(sol.get('urf_momentum') or 0.5):g}")
        if vm in ("ke-standard", "ke-realizable", "ke-rng"):
            lines.append(f"/solve/set/under-relaxation/k {float(sol.get('urf_turbulence') or 0.6):g}")
            lines.append(f"/solve/set/under-relaxation/epsilon {float(sol.get('urf_turbulence') or 0.6):g}")
        elif vm == "kw-sst":
            lines.append(f"/solve/set/under-relaxation/k {float(sol.get('urf_turbulence') or 0.6):g}")
            lines.append(f"/solve/set/under-relaxation/omega {float(sol.get('urf_turbulence') or 0.6):g}")
        if m.get("species_enabled", True):
            lines.append(f"/solve/set/under-relaxation/species-0 {float(sol.get('urf_species') or 0.8):g}")

    rc = float(sol.get("residual_continuity") or 1e-4)
    rv = float(sol.get("residual_velocity") or 1e-4)
    rt = float(sol.get("residual_turbulence") or 1e-4)
    rs = float(sol.get("residual_species") or 1e-5)
    res_vals = [rc, rv, rv, rv]
    if m.get("energy_enabled"):
        res_vals.append(1e-6)
    if vm != "laminar":
        res_vals.extend([rt, rt])
    if m.get("species_enabled", True):
        res_vals.append(rs)
    lines.append("/solve/monitors/residual/convergence-criteria " + " ".join(f"{x:g}" for x in res_vals))

    # 规范 6.1-(8)：监测点/线创建 + Report Definitions
    mons = sol.get("monitors") or {}
    pts = sol.get("monitor_points") or []
    mlines = sol.get("monitor_lines") or []
    mplanes = sol.get("monitor_planes") or []
    if any(mons.values()) or pts or mlines or mplanes:
        lines.extend([
            "",
            "; ---------------- 7. 监测点/线/截面与 Report Definitions（规范 6.1-(8)） ----------------",
        ])
        pt_rds = []
        for pt in pts:
            pn = pt["name"]
            xm, ym, zm = pt["x_mm"] / 1000.0, pt["y_mm"] / 1000.0, pt["z_mm"] / 1000.0
            fld = pt.get("field") or v5_name
            lines.append(f"/surface/point-surface {pn} {xm:g} {ym:g} {zm:g}")
            lines.append(
                f"/solve/report-definitions/add mon-{pn} surface-vertexavg field {fld} surface-names ({pn}) quit"
            )
            pt_rds.append(f"mon-{pn}")
        if pt_rds:
            lines.append(f"/solve/report-plots/add plot-pts-all report-defs ({' '.join(pt_rds)}) quit")

        ln_rds = []
        for ln in mlines:
            ln_n = ln["name"]
            x0, y0, z0 = ln["x0_mm"] / 1000.0, ln["y0_mm"] / 1000.0, ln["z0_mm"] / 1000.0
            x1, y1, z1 = ln["x1_mm"] / 1000.0, ln["y1_mm"] / 1000.0, ln["z1_mm"] / 1000.0
            fld = ln.get("field") or v5_name
            lines.append(f"/surface/line-surface {ln_n} {x0:g} {y0:g} {z0:g} {x1:g} {y1:g} {z1:g}")
            lines.append(
                f"/solve/report-definitions/add mon-{ln_n} surface-vertexavg field {fld} surface-names ({ln_n}) quit"
            )
            ln_rds.append(f"mon-{ln_n}")
        if ln_rds:
            lines.append(f"/solve/report-plots/add plot-lines-all report-defs ({' '.join(ln_rds)}) quit")

        pl_rds = []
        for pl in mplanes:
            pln = pl["name"]
            ptp = pl["plane_type"]
            cm = pl["coord_mm"] / 1000.0
            fld = pl.get("field") or v5_name
            lines.append(f"/surface/plane-surface {pln} {ptp} {cm:g}")
            if sol.get("auto_planes_monitor", True) and m.get("species_enabled", True):
                lines.append(
                    f"/solve/report-definitions/add mon-{pln} surface-areaavg field {fld} surface-names ({pln}) quit"
                )
                pl_rds.append(f"mon-{pln}")
        if pl_rds:
            lines.append(f"/solve/report-plots/add plot-planes-all report-defs ({' '.join(pl_rds)}) quit")

        if mons.get("io_pressure", mons.get("dp_inlet", True)):
            lines.append(
                f"/solve/report-definitions/add p-inlet-avg surface-areaavg field pressure surface-names ({in_name}) quit"
            )
            lines.append(
                f"/solve/report-definitions/add p-outlet-avg surface-areaavg field pressure surface-names ({out_name}) quit"
            )
            lines.append("/solve/report-plots/add p-inout-plot report-defs (p-inlet-avg p-outlet-avg) quit")
        if mons.get("mass_balance", True):
            lines.append(
                f"/solve/report-definitions/add mass-flow-in flux-massflow zone-names ({in_name}) quit"
            )
            lines.append(
                f"/solve/report-definitions/add mass-flow-out flux-massflow zone-names ({out_name}) quit"
            )
            lines.append("/solve/report-plots/add mass-flow-plot report-defs (mass-flow-in mass-flow-out) quit")
        if m.get("species_enabled", True):
            if mons.get("io_v5", mons.get("v5_outlet", True)):
                lines.append(
                    f"/solve/report-definitions/add v5-inlet-avg surface-areaavg field {v5_name} surface-names ({in_name}) quit"
                )
                lines.append(
                    f"/solve/report-definitions/add v5-outlet-avg surface-areaavg field {v5_name} surface-names ({out_name}) quit"
                )
                lines.append("/solve/report-plots/add v5-inout-plot report-defs (v5-inlet-avg v5-outlet-avg) quit")
            if mons.get("v5_tank_avg"):
                lines.append(
                    f"/solve/report-definitions/add v5-tank-avg volume-average field {v5_name} zone-names ({fzone}) quit"
                )
                lines.append("/solve/report-plots/add v5-tank-avg-plot report-defs (v5-tank-avg) quit")
            if mons.get("v5_tank_min"):
                lines.append(
                    f"/solve/report-definitions/add v5-tank-min volume-min field {v5_name} zone-names ({fzone}) quit"
                )
                lines.append("/solve/report-plots/add v5-tank-min-plot report-defs (v5-tank-min) quit")

    lines.extend([
        "",
        "; ---------------- 8. 初始化 Initialization（规范 6.1-(9)） ----------------",
    ])
    if (sol.get("init_method") or "hybrid") == "hybrid":
        lines.append("/solve/initialize/hyb-initialization")
    else:
        lines.append(f"/solve/initialize/compute-defaults/{in_bc_type} {in_name}")
        lines.append("/solve/initialize/initialize-flow")

    if m.get("species_enabled", True) and sol.get("patch_enabled"):
        pv5 = float(sol.get("patch_v5_fraction") or 0.0)
        lines.append(f"; 初始组分 Patch：流体域 {fzone} 的 {v5_name} 设为 {pv5:g}（其余为 {v4_name}）")
        lines.append(f"/solve/patch ({fzone}) () {v5_name} {pv5:g}")

    lines.extend([
        "",
        "; ---------------- 9. 数值计算 Run Calculation & 保存 ----------------",
    ])
    if g.get("time_mode") == "transient":
        dt = float(sol.get("transient_dt_s") or 1.0)
        nsteps = int(sol.get("transient_steps") or 300)
        max_it = int(sol.get("transient_max_iter_per_step") or 20)
        as_freq = int(sol.get("autosave_freq") or 20)
        lines.append(f"/solve/set/time-step {dt:g}")
        if as_freq > 0:
            lines.append(f"/file/auto-save/data-frequency {as_freq}")
            lines.append(f'/file/auto-save/root-name "{out_fwd}/{case_tag}"')
        if sol.get("auto_run_calc"):
            lines.append(f"/solve/dual-time-iterate {nsteps} {max_it}")
        else:
            lines.append(f"; （默认暂停自动求解，核对无误后可手动执行）: /solve/dual-time-iterate {nsteps} {max_it}")
    else:
        iters = int(sol.get("steady_iterations") or 500)
        if sol.get("auto_run_calc"):
            lines.append(f"/solve/iterate {iters}")
        else:
            lines.append(f"; （默认暂停自动求解，核对无误后可手动执行）: /solve/iterate {iters}")

    if sol.get("auto_write_case"):
        lines.append(f'/file/write-case-data "{out_fwd}/{case_tag}_done.cas.h5" yes')
    else:
        lines.append(f'; 如需保存结果，可运行: /file/write-case-data "{out_fwd}/{case_tag}_done.cas.h5" yes')

    lines.append("")
    return "\n".join(lines)


def write_fluent_files(root_dir: str, cfg: dict) -> dict:
    """将 <case>_materials.scm 与 <case>_setup.jou 落盘到 reports/fluent_scripts/"""
    cfg = normalize_config(cfg)
    out_dir = os.path.join(root_dir, "reports", "fluent_scripts")
    os.makedirs(out_dir, exist_ok=True)
    case_tag = _clean_id(cfg.get("case_name") or "tank_v5_v4", "tank-v5-v4")
    scm_path = os.path.join(out_dir, f"{case_tag}_materials.scm")
    jou_path = os.path.join(out_dir, f"{case_tag}_setup.jou")

    scm_text = generate_materials_scm(cfg)
    jou_text = generate_journal(cfg, scm_path, out_dir)

    with open(scm_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(scm_text)
    with open(jou_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(jou_text)

    return {
        "ok": True,
        "out_dir": out_dir,
        "scm_path": scm_path,
        "jou_path": jou_path,
        "scm_text": scm_text,
        "jou_text": jou_text,
        "metrics": compute_engineering_metrics(cfg),
    }


def preview_fluent_files(root_dir: str, cfg: dict) -> dict:
    cfg = normalize_config(cfg)
    out_dir = os.path.join(root_dir, "reports", "fluent_scripts")
    case_tag = _clean_id(cfg.get("case_name") or "tank_v5_v4", "tank-v5-v4")
    scm_path = os.path.join(out_dir, f"{case_tag}_materials.scm")
    jou_path = os.path.join(out_dir, f"{case_tag}_setup.jou")
    return {
        "ok": True,
        "out_dir": out_dir,
        "scm_path": scm_path,
        "jou_path": jou_path,
        "scm_text": generate_materials_scm(cfg),
        "jou_text": generate_journal(cfg, scm_path, out_dir),
        "metrics": compute_engineering_metrics(cfg),
    }


def detect_fluent_env() -> dict:
    """检测本机 ANSYS Fluent 22.1 安装与当前运行进程"""
    exe_cands = [
        r"D:\Program Files\ANSYS Inc\v221\fluent\ntbin\win64\fluent.exe",
        r"C:\Program Files\ANSYS Inc\v221\fluent\ntbin\win64\fluent.exe",
    ]
    exe = ""
    for c in exe_cands:
        if os.path.isfile(c):
            exe = c
            break
    pids = []
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -match '^(fluent|fl2210)$' } | Select-Object -ExpandProperty Id"],
            capture_output=True, timeout=6, creationflags=0x08000000
        )
        txt = (r.stdout or b"").decode("mbcs", "ignore")
        for ln in txt.splitlines():
            ln = ln.strip()
            if ln.isdigit():
                pids.append(int(ln))
    except Exception:
        pass
    return {
        "installed": bool(exe),
        "exe": exe,
        "running": bool(pids),
        "pids": pids,
    }


def builtin_presets() -> list:
    c_steady = default_config()
    c_steady["case_name"] = "tank_v5_v4_steady"

    c_trans = default_config()
    c_trans["case_name"] = "tank_v5_v4_transient"
    c_trans["general"]["time_mode"] = "transient"
    c_trans["solution"]["pseudo_transient"] = False
    c_trans["solution"]["patch_enabled"] = True
    c_trans["solution"]["patch_v5_fraction"] = 0.0
    c_trans["solution"]["transient_dt_s"] = 1.0
    c_trans["solution"]["transient_steps"] = 600

    c_mass = default_config()
    c_mass["case_name"] = "tank_v5_v4_massflow"
    c_mass["zones"]["inlet"]["bc_type"] = "mass-flow-inlet"
    c_mass["zones"]["inlet"]["input_mode"] = "flow_rate"
    c_mass["models"]["viscous_model"] = "ke-standard"
    c_mass["models"]["ke_wall_treatment"] = "scalable-wall-functions"

    return [
        {"name": "6.1 规范默认 · 稳态（Coupled+伪时间步+重力+参考密度0）", "builtin": True, "config": c_steady},
        {"name": "正极储罐 · 瞬态混合（初始满罐 V4+，注入 V5+）", "builtin": True, "config": c_trans},
        {"name": "正极储罐 · 质量流量进口 + 标准 k-ε", "builtin": True, "config": c_mass},
    ]


def list_presets(app_dir: str) -> list:
    p = os.path.join(app_dir, FLUENT_PRESETS_FILE)
    user_list = []
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                user_list = data
        except Exception:
            pass
    return builtin_presets() + user_list


def save_user_preset(app_dir: str, name: str, cfg: dict) -> dict:
    nm = (name or "").strip()
    if not nm:
        return {"ok": False, "error": "请输入方案名称"}
    p = os.path.join(app_dir, FLUENT_PRESETS_FILE)
    user_list = []
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                user_list = data
        except Exception:
            pass
    norm = normalize_config(cfg)
    user_list = [x for x in user_list if x.get("name") != nm]
    user_list.insert(0, {"name": nm, "builtin": False, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), "config": norm})
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(user_list[:30], f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return {"ok": True, "presets": list_presets(app_dir)}


def delete_user_preset(app_dir: str, name: str) -> dict:
    p = os.path.join(app_dir, FLUENT_PRESETS_FILE)
    user_list = []
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                user_list = data
        except Exception:
            pass
    user_list = [x for x in user_list if x.get("name") != name]
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(user_list[:30], f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return {"ok": True, "presets": list_presets(app_dir)}


# ============================================================================
#  Fluent 实时桥接（Cortex Scheme 定时器 + 文件队列 IPC，类似 Mechanical/SCDM）
# ============================================================================
import threading as _threading
import uuid as _uuid

_FL_LOCK = _threading.RLock()


def _fl_ipc_paths(app_dir: str) -> dict:
    ipc = os.path.join(app_dir, "ipc")
    os.makedirs(ipc, exist_ok=True)
    bridge_scm = os.path.join(app_dir, "fluent_bridge.scm").replace("\\", "/")
    hd = os.environ.get("HOMEDRIVE") or ""
    hp = os.environ.get("HOMEPATH") or ""
    home_alt = os.path.join(hd + hp, ".fluent") if (hd and hp) else ""
    home_up = os.path.join(os.path.expanduser("~"), ".fluent")
    dot_files = []
    for p in (home_alt, home_up):
        if p and p not in dot_files:
            dot_files.append(p)
    return {
        "ipc": ipc,
        "bridge_scm": bridge_scm,
        "state": os.path.join(ipc, "fluent_state.json"),
        "cmd": os.path.join(ipc, "fluent_cmd.scm"),
        "res": os.path.join(ipc, "fluent_res.json"),
        "dot_fluent": dot_files[0] if dot_files else home_up,
        "dot_fluents": dot_files,
    }


def fluent_bridge_status(app_dir: str) -> dict:
    ps = _fl_ipc_paths(app_dir)
    state = {}
    alive = False
    age_s = None
    if os.path.isfile(ps["state"]):
        try:
            age_s = round(max(0.0, time.time() - os.path.getmtime(ps["state"])), 1)
            with open(ps["state"], "r", encoding="utf-8", errors="replace") as f:
                state = json.loads(f.read() or "{}")
            alive = bool(state.get("alive")) and (age_s <= 15.0)
        except Exception:
            state = {}
            alive = False

    autostart_ok = False
    for dp in (ps.get("dot_fluents") or [ps["dot_fluent"]]):
        if os.path.isfile(dp):
            try:
                with open(dp, "r", encoding="utf-8", errors="ignore") as f:
                    if "fluent_bridge.scm" in f.read():
                        autostart_ok = True
                        break
            except Exception:
                pass

    return {
        "ok": True,
        "alive": alive,
        "age_s": age_s,
        "version": state.get("version") or "",
        "mesh_valid": bool(state.get("mesh_valid")),
        "case_valid": bool(state.get("case_valid")),
        "data_valid": bool(state.get("data_valid")),
        "gravity_on": state.get("gravity_on") or "",
        "gravity_vec": state.get("gravity_vec") or "",
        "species_on": state.get("species_on") or "",
        "unsteady": state.get("unsteady") or "",
        "zones": state.get("zones") or [],
        "autostart_installed": autostart_ok,
        "dot_fluent_path": ps["dot_fluent"],
        "connect_cmd": f'(load "{ps["bridge_scm"]}")',
    }


def install_fluent_autostart(app_dir: str) -> dict:
    ps = _fl_ipc_paths(app_dir)
    snippet = (
        '\n;;; MeshKit AI - ANSYS Fluent 22.1 Auto-Bridge Startup\n'
        f'(if (file-exists? "{ps["bridge_scm"]}")\n'
        f'  (load "{ps["bridge_scm"]}"))\n'
    )
    written = []
    for dot_p in (ps.get("dot_fluents") or [ps["dot_fluent"]]):
        try:
            existing = ""
            if os.path.isfile(dot_p):
                with open(dot_p, "r", encoding="utf-8", errors="ignore") as f:
                    existing = f.read()
            if "fluent_bridge.scm" not in existing:
                with open(dot_p, "w", encoding="utf-8", newline="\n") as f:
                    f.write((existing.rstrip() + "\n" if existing.strip() else "") + snippet.lstrip("\n"))
            written.append(dot_p)
        except Exception:
            pass
    return {"ok": True, "dot_fluent": ps["dot_fluent"], "written": written, "status": fluent_bridge_status(app_dir)}


def _scm_quote(s: str) -> str:
    return '"' + (s or "").replace("\\", "\\\\").replace('"', '\\"') + '"'


def extract_tui_commands(jou_text: str) -> list:
    cmds = []
    for ln in (jou_text or "").splitlines():
        s = ln.strip()
        if not s or s.startswith(";"):
            continue
        cmds.append(s)
    return cmds


def send_fluent_commands(app_dir: str, cmd_list: list, timeout: float = 120.0) -> dict:
    st = fluent_bridge_status(app_dir)
    if not st["alive"]:
        return {
            "ok": False,
            "bridge_offline": True,
            "error": "Fluent 桥接代理未连接。已打开的 Fluent 请在控制台粘贴连接命令回车一次；下次打开 Fluent 将通过 ~/.fluent 自动连接。",
            "connect_cmd": st["connect_cmd"],
        }

    ps = _fl_ipc_paths(app_dir)
    seq = _uuid.uuid4().hex[:10]
    quoted = " ".join(_scm_quote(c) for c in cmd_list)
    scm_body = f'(meshkit-fl-run-commands {_scm_quote(seq)} (list {quoted}))\n'

    with _FL_LOCK:
        # 清掉旧结果文件
        try:
            if os.path.isfile(ps["res"]):
                os.remove(ps["res"])
        except Exception:
            pass

        tmp = ps["cmd"] + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(scm_body)
        os.replace(tmp, ps["cmd"])

        t0 = time.time()
        while time.time() - t0 < timeout:
            if os.path.isfile(ps["res"]):
                try:
                    with open(ps["res"], "r", encoding="utf-8", errors="replace") as f:
                        data = json.loads(f.read() or "{}")
                    if data.get("seq") == seq:
                        data["elapsed_s"] = round(time.time() - t0, 2)
                        data["sent_count"] = len(cmd_list)
                        return data
                except Exception:
                    pass
            time.sleep(0.25)

    return {
        "ok": False,
        "timeout": True,
        "error": f"等待 Fluent 执行超时（>{int(timeout)}s），请查看 Fluent 控制台是否正在求解或弹出了交互提示。",
        "sent_count": len(cmd_list),
    }


def query_fluent_mesh_geometry(app_dir: str, zone_names: list, centroid_zones: list | None = None) -> dict:
    """从在线 Fluent 网格一次读取边界面积/水力直径、特征面质心、流体域总体积及包围盒"""
    names = [str(z).strip() for z in (zone_names or []) if str(z).strip()]
    c_names = [str(z).strip() for z in (centroid_zones or names) if str(z).strip()]
    ps = _fl_ipc_paths(app_dir)
    rep_path = os.path.join(ps["ipc"], "fluent_areas.txt")
    vol_path = os.path.join(ps["ipc"], "fluent_vol.txt")
    cx_path = os.path.join(ps["ipc"], "fluent_cx.txt")
    cy_path = os.path.join(ps["ipc"], "fluent_cy.txt")
    cz_path = os.path.join(ps["ipc"], "fluent_cz.txt")
    rep_fwd = rep_path.replace("\\", "/")
    vol_fwd = vol_path.replace("\\", "/")
    cx_fwd, cy_fwd, cz_fwd = cx_path.replace("\\", "/"), cy_path.replace("\\", "/"), cz_path.replace("\\", "/")
    all_tmp = (rep_path, vol_path, cx_path, cy_path, cz_path)
    for p in all_tmp:
        try:
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass
    cmds = []
    if names:
        cmds.append(f'/report/surface-integrals/area ({" ".join(names)}) () yes "{rep_fwd}"')
    if c_names:
        c_str = " ".join(c_names)
        cmds.append(f'/report/surface-integrals/area-weighted-avg ({c_str}) x-coordinate yes "{cx_fwd}"')
        cmds.append(f'/report/surface-integrals/area-weighted-avg ({c_str}) y-coordinate yes "{cy_fwd}"')
        cmds.append(f'/report/surface-integrals/area-weighted-avg ({c_str}) z-coordinate yes "{cz_fwd}"')
    cmds.extend([
        "/file/stop-transcript",
        f'/file/start-transcript "{vol_fwd}"',
        "/mesh/check",
        "/file/stop-transcript",
    ])
    res = send_fluent_commands(app_dir, cmds, timeout=40.0)
    areas = {}
    if os.path.isfile(rep_path):
        try:
            with open(rep_path, "r", encoding="utf-8", errors="ignore") as f:
                for ln in f:
                    parts = ln.strip().split()
                    if len(parts) == 2 and parts[0] in names:
                        try:
                            area = float(parts[1])
                            if area > 0:
                                dia_mm = round(math.sqrt(4.0 * area / math.pi) * 1000.0, 2)
                                areas[parts[0]] = {"area_m2": area, "diameter_mm": dia_mm}
                        except Exception:
                            pass
        except Exception:
            pass
    centroids_mm = {}
    for axis_key, fpath in (("x_mm", cx_path), ("y_mm", cy_path), ("z_mm", cz_path)):
        if not os.path.isfile(fpath):
            continue
        try:
            with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                for ln in f:
                    parts = ln.strip().split()
                    if len(parts) == 2 and parts[0] in c_names:
                        try:
                            val_mm = round(float(parts[1]) * 1000.0, 1)
                            centroids_mm.setdefault(parts[0], {})[axis_key] = val_mm
                        except Exception:
                            pass
        except Exception:
            pass
    centroids_mm = {k: v for k, v in centroids_mm.items() if len(v) == 3}

    total_vol_m3 = None
    bbox_mm = {}
    if os.path.isfile(vol_path):
        try:
            txt = open(vol_path, "r", encoding="utf-8", errors="ignore").read()
            m = re.search(r"total volume\s*\(m3\)\s*:\s*([0-9eE+\-\.]+)", txt, re.I)
            if m:
                v = float(m.group(1))
                if v > 0:
                    total_vol_m3 = round(v, 3)
            for ax in ("x", "y", "z"):
                mb = re.search(
                    rf"{ax}-coordinate:\s*min\s*\(m\)\s*=\s*([0-9eE+\-\.]+)\s*,\s*max\s*\(m\)\s*=\s*([0-9eE+\-\.]+)",
                    txt, re.I,
                )
                if mb:
                    lo, hi = float(mb.group(1)) * 1000.0, float(mb.group(2)) * 1000.0
                    if hi > lo:
                        bbox_mm[f"{ax}_min"] = round(lo, 1)
                        bbox_mm[f"{ax}_max"] = round(hi, 1)
        except Exception:
            pass
    for p in all_tmp:
        try:
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass
    return {
        "areas": areas,
        "total_volume_m3": total_vol_m3,
        "domain_bbox_mm": bbox_mm,
        "zone_centroids_mm": centroids_mm,
    }


def query_fluent_zone_areas(app_dir: str, zone_names: list) -> dict:
    return query_fluent_mesh_geometry(app_dir, zone_names).get("areas") or {}


def sync_geometry_from_live_fluent(app_dir: str, cfg: dict) -> tuple:
    """按在线 Fluent 网格自动同步区域名及真实尺寸（流体总体积 + 进出口水力直径），返回 (cfg, synced_list)"""
    st = fluent_bridge_status(app_dir)
    if not st.get("alive") or not st.get("mesh_valid"):
        return cfg, []
    zones = st.get("zones") or []
    synced = []
    walls = []
    live_names = { (z.get("name") or "").strip() for z in zones }
    for z in zones:
        zn = (z.get("name") or "").strip()
        zt = (z.get("type") or "").strip().lower()
        if not zn or zt == "interior":
            continue
        low = zn.lower()
        if zt == "fluid":
            cfg["zones"]["fluid_zone"] = zn
            synced.append("fluid=" + zn)
        elif ("inlet" in zt) or (low == "inlet") or ("inlet" in low and "wall" not in low):
            cfg["zones"]["inlet"]["name"] = zn
            synced.append("inlet=" + zn)
        elif ("outlet" in zt) or (zt == "outflow") or (low == "outlet") or ("outlet" in low and "wall" not in low):
            cfg["zones"]["outlet"]["name"] = zn
            synced.append("outlet=" + zn)
        elif zt == "wall":
            walls.append(zn)
    if walls:
        cfg["zones"]["wall_zones"] = walls
        synced.append("walls=%d个" % len(walls))

    if not cfg["zones"].get("manual_geo_override"):
        in_zn = cfg["zones"]["inlet"].get("name") or ""
        out_zn = cfg["zones"]["outlet"].get("name") or ""
        q_names = [zn for zn in (in_zn, out_zn) if zn and zn in live_names]
        # 额外采集底部布管/小孔等特征壁面质心，供特征截面自动定位
        c_names = list(q_names)
        for wn in walls:
            low_w = wn.lower()
            if any(k in low_w for k in ("hole", "pipe", "nozzle", "port")) and wn not in c_names:
                c_names.append(wn)
        geo = query_fluent_mesh_geometry(app_dir, q_names, centroid_zones=c_names)
        areas = geo.get("areas") or {}
        if in_zn in areas:
            cfg["zones"]["inlet"]["diameter_mm"] = areas[in_zn]["diameter_mm"]
            synced.append("D_in=%.2fmm" % areas[in_zn]["diameter_mm"])
        if out_zn in areas:
            cfg["zones"]["outlet"]["diameter_mm"] = areas[out_zn]["diameter_mm"]
            synced.append("D_out=%.2fmm" % areas[out_zn]["diameter_mm"])
        if geo.get("total_volume_m3"):
            cfg["zones"]["tank_volume_m3"] = geo["total_volume_m3"]
            synced.append("V=%.3fm³" % geo["total_volume_m3"])
        if len(geo.get("domain_bbox_mm") or {}) == 6:
            cfg["zones"]["domain_bbox_mm"] = geo["domain_bbox_mm"]
            synced.append("BBox已更新")
        if geo.get("zone_centroids_mm"):
            cfg["zones"]["zone_centroids_mm"] = geo["zone_centroids_mm"]
            synced.append("质心=%d面" % len(geo["zone_centroids_mm"]))

    cfg = normalize_config(cfg)
    return cfg, synced


def build_step_commands(cfg: dict, scm_path: str, out_dir: str) -> dict:
    """按页面步骤拆分每一步对应的精确 Fluent 22.1 TUI 命令列表，方便逐步骤下发与排错"""
    cfg = normalize_config(cfg)
    g = cfg["general"]
    m = cfg["models"]
    v5 = cfg["materials"]["v5"]
    v4 = cfg["materials"]["v4"]
    mix = cfg["materials"]["mixture"]
    z = cfg["zones"]
    inl = z["inlet"]
    outl = z["outlet"]
    sol = cfg["solution"]

    scm_fwd = scm_path.replace("\\", "/")
    out_fwd = out_dir.replace("\\", "/")
    case_tag = _clean_id(cfg.get("case_name") or "tank_v5_v4", "tank-v5-v4")
    v5_name = v5["name"]
    v4_name = v4["name"]
    mix_name = mix["name"]
    fzone = (z.get("fluid_zone") or "fluid_domain").strip()
    in_name = (inl.get("name") or "inlet").strip()
    out_name = (outl.get("name") or "outlet").strip()
    vm = m.get("viscous_model") or "kw-sst"

    # ---- Step 1: General（网格检查 + Scale + 压力基 + 稳态/瞬态 + 重力 + 参考密度） ----
    s1 = []
    if g.get("mesh_check", True):
        s1.append("/mesh/check")
    if g.get("scale_info", True):
        s1.append("/mesh/scale-info")
    _sol_cmd = (
        "density-based-explicit" if g.get("solver_type") == "density-based-explicit"
        else ("density-based-implicit" if g.get("solver_type") in ("density-based", "density-based-implicit") else "pressure-based")
    )
    _vel_abs = (g.get("velocity_formulation") or "absolute").strip().lower() != "relative"
    if _sol_cmd != "pressure-based":
        _vel_abs = True
    s1.append(f"/define/models/solver/{_sol_cmd} yes")
    s1.append(f"(rpsetvar 'solve-absolute-velocities? {'#t' if _vel_abs else '#f'})")
    s1.append("/define/models/unsteady-2nd-order yes" if g.get("time_mode") == "transient" else "/define/models/steady yes")
    if g.get("gravity_enabled", True):
        s1.append(f"/define/operating-conditions/gravity yes {float(g['gx']):g} {float(g['gy']):g} {float(g['gz']):g}")
    else:
        s1.append("/define/operating-conditions/gravity no")
    s1.append(f"/define/operating-conditions/operating-pressure {float(g['operating_pressure_pa']):g}")
    if g.get("gravity_enabled", True) and g.get("operating_density_enabled", True):
        s1.append(f"/define/operating-conditions/operating-density yes {float(g.get('operating_density') or 0.0):g}")
    else:
        s1.append("/define/operating-conditions/operating-density no")

    # ---- Step 2: Materials（先在 Fluid 中幂等添加 V5+、V4+ 组分材料） ----
    s2 = [
        f'/define/materials/data-base/database-type user-defined "{scm_fwd}"',
        f'(if (not (rp-spe?)) (begin (if (memq \'{v5_name} (inquire-material-names)) (ti-menu-load-string "/define/materials/delete {v5_name}")) (ti-menu-load-string "/define/materials/copy fluid {v5_name}")))',
        f'(if (not (rp-spe?)) (begin (if (memq \'{v4_name} (inquire-material-names)) (ti-menu-load-string "/define/materials/delete {v4_name}")) (ti-menu-load-string "/define/materials/copy fluid {v4_name}")))',
        "/define/materials/data-base/database-type fluent-database",
    ]

    # ---- Step 3: Models & Mixture（湍流 + 能量方程 + Species Transport + 混合物设置） ----
    s3 = []
    if vm == "kw-sst":
        s3.append("/define/models/viscous/kw-sst yes")
    elif vm == "ke-standard":
        s3.append("/define/models/viscous/ke-standard yes")
        wt = m.get("ke_wall_treatment") or "scalable-wall-functions"
        if wt == "scalable-wall-functions":
            s3.append("/define/models/viscous/near-wall-treatment/scalable-wall-functions yes")
        elif wt == "enhanced-wall-treatment":
            s3.append("/define/models/viscous/near-wall-treatment/enhanced-wall-treatment yes")
        else:
            s3.append("/define/models/viscous/near-wall-treatment/standard-wall-fn yes")
    elif vm == "ke-realizable":
        s3.append("/define/models/viscous/ke-realizable yes")
        wt = m.get("ke_wall_treatment") or "scalable-wall-functions"
        if wt == "scalable-wall-functions":
            s3.append("/define/models/viscous/near-wall-treatment/scalable-wall-functions yes")
        elif wt == "enhanced-wall-treatment":
            s3.append("/define/models/viscous/near-wall-treatment/enhanced-wall-treatment yes")
    elif vm == "ke-rng":
        s3.append("/define/models/viscous/ke-rng yes")
    else:
        s3.append("/define/models/viscous/laminar yes")

    if m.get("energy_enabled"):
        s3.append("/define/models/energy yes no no no yes")
    else:
        s3.append("/define/models/energy no")

    if m.get("species_enabled", True):
        # 开启组分输运并直接绑定用户材料库中的混合物（自动关联 V5+/V4+ 与混合律/扩散系数）
        s3.extend([
            f'/define/materials/data-base/database-type user-defined "{scm_fwd}"',
            f'(if (rp-spe?) (ti-menu-load-string "/define/models/species/species-transport? yes") (ti-menu-load-string "/define/models/species/species-transport? yes {mix_name}"))',
        ])
        if m.get("inlet_diffusion", True):
            s3.append("/define/models/species/inlet-diffusion? yes")
        s3.append("/define/materials/data-base/database-type fluent-database")
    else:
        s3.append("/define/models/species/species-transport? no")

    # ---- Step 4: Cell Zone & Boundary Conditions ----
    mat_for_zone = mix_name if m.get("species_enabled", True) else v5_name
    d_in_m = round(float(inl["diameter_mm"]) / 1000.0, 5)
    d_out_m = round(float(outl["diameter_mm"]) / 1000.0, 5)
    in_bc_type = (inl.get("bc_type") or "velocity-inlet").strip().lower()
    s4 = []
    if not m.get("species_enabled", True):
        s4.append(f"/define/boundary-conditions/set/fluid {fzone} () material yes {mat_for_zone} q")
    if in_bc_type == "mass-flow-inlet":
        s4.append(f"/define/boundary-conditions/modify-zones/zone-type {in_name} mass-flow-inlet")
        in_parts = [
            f"/define/boundary-conditions/set/mass-flow-inlet {in_name} ()",
            f"mass-flow no {float(inl['mass_flow_kgs']):g}",
        ]
    else:
        s4.append(f"/define/boundary-conditions/modify-zones/zone-type {in_name} velocity-inlet")
        in_parts = [
            f"/define/boundary-conditions/set/velocity-inlet {in_name} ()",
            f"vmag no {float(inl['velocity_ms']):g}",
        ]
    if vm != "laminar":
        in_parts.extend([
            "ke-spec no no no yes",
            f"turb-intensity {float(inl['turb_intensity_pct']):g}",
            f"turb-hydraulic-diam {d_in_m:g}",
        ])
    if m.get("species_enabled", True):
        in_parts.extend([
            "species-in-mole-fractions no",
            f"mf no {float(inl['v5_mass_fraction']):g}",
        ])
    in_parts.append("q")
    s4.append(" ".join(in_parts))

    out_bc_type = (outl.get("bc_type") or "pressure-outlet").strip().lower()
    if out_bc_type == "outflow":
        s4.append(f"/define/boundary-conditions/modify-zones/zone-type {out_name} outflow")
    else:
        s4.append(f"/define/boundary-conditions/modify-zones/zone-type {out_name} pressure-outlet")
        out_parts = [
            f"/define/boundary-conditions/set/pressure-outlet {out_name} ()",
            f"gauge-pressure no {float(outl.get('gauge_pressure_pa') or 0.0):g}",
        ]
        if vm != "laminar":
            out_parts.extend([
                "ke-spec no no no yes",
                f"turb-intensity {float(outl.get('backflow_turb_intensity_pct') or 5.0):g}",
                f"turb-hydraulic-diam {d_out_m:g}",
            ])
        if m.get("species_enabled", True):
            out_parts.extend([
                "species-in-mole-fractions no",
                f"mf no {float(outl.get('backflow_v5_fraction') or 0.0):g}",
            ])
        out_parts.append("q")
        s4.append(" ".join(out_parts))

    # ---- Step 5: 监测设置（进出口平衡监测 + 全域等分监测点/线，先监测） ----
    s5_mon = []
    # 自包含存在性清理：仅当 report-def / surface 实际存在于 Fluent 时才删（兼容 .38/.39 无需重载，绝不卡 prompt）
    _core_pairs = (
        '("dp-inlet-pa" . "dp-inlet-plot") ("p-inlet-avg" . "p-inout-plot") ("p-outlet-avg" . "") '
        '("mass-flow-in" . "mass-flow-plot") ("mass-flow-out" . "") '
        '("v5-inlet-avg" . "v5-inout-plot") ("v5-outlet-avg" . "v5-outlet-plot") '
        '("v5-tank-avg" . "v5-tank-avg-plot") ("v5-tank-min" . "v5-tank-min-plot") ("v5-tank-sd" . "v5-tank-sd-plot")'
    )
    s5_mon.append(
        '(let* ((rds-raw (let ((r (quote ()))) (err-protect (set! r (get-all-report-defn-names))) r)) '
        '(rds (if (pair? rds-raw) (map (lambda (x) (format #f "~a" x)) rds-raw) (quote ()))) '
        '(sfs-raw (let ((r (quote ()))) (err-protect (set! r (inquire-surface-names))) r)) '
        '(sfs (if (pair? sfs-raw) (map (lambda (x) (format #f "~a" x)) sfs-raw) (quote ())))) '
        f'(for-each (lambda (pr) (if (member (car pr) rds) (begin '
        '(if (> (string-length (cdr pr)) 0) (err-protect (ti-menu-load-string (string-append "/solve/report-plots/delete " (cdr pr))))) '
        f'(err-protect (ti-menu-load-string (string-append "/solve/report-definitions/delete " (car pr))))))) (quote ({_core_pairs}))) '
        '(if (member "mon-pt-1" rds) (err-protect (ti-menu-load-string "/solve/report-plots/delete plot-pts-all"))) '
        '(if (member "mon-line-1" rds) (err-protect (ti-menu-load-string "/solve/report-plots/delete plot-lines-all"))) '
        '(if (or (member "mon-plane-bottom-pipe" rds) (member "mon-plane-inlet-outlet" rds) (member "mon-plane-inlet" rds) (member "mon-plane-outlet" rds) (member "mon-plane-1" rds)) (err-protect (ti-menu-load-string "/solve/report-plots/delete plot-planes-all"))) '
        '(for-each (lambda (pn) (let ((mp (string-append "mon-" pn))) (if (member mp rds) (err-protect (ti-menu-load-string (string-append "/solve/report-definitions/delete " mp)))) (if (member pn sfs) (err-protect (ti-menu-load-string (string-append "/surface/delete-surface " pn)))))) (quote ("plane-bottom-pipe" "plane-inlet-outlet" "plane-inlet" "plane-outlet"))) '
        '(let loop ((i 1)) (if (<= i 30) (let* ((k (number->string i)) (mp (string-append "mon-pt-" k)) (pp (string-append "plot-pt-" k)) (sp (string-append "pt-" k)) (ml (string-append "mon-line-" k)) (pl (string-append "plot-line-" k)) (sl (string-append "line-" k)) (mpl (string-append "mon-plane-" k)) (spl (string-append "plane-" k))) '
        '(if (member mp rds) (begin (err-protect (ti-menu-load-string (string-append "/solve/report-plots/delete " pp))) (err-protect (ti-menu-load-string (string-append "/solve/report-definitions/delete " mp))))) '
        '(if (member sp sfs) (err-protect (ti-menu-load-string (string-append "/surface/delete-surface " sp)))) '
        '(if (member ml rds) (begin (err-protect (ti-menu-load-string (string-append "/solve/report-plots/delete " pl))) (err-protect (ti-menu-load-string (string-append "/solve/report-definitions/delete " ml))))) '
        '(if (member sl sfs) (err-protect (ti-menu-load-string (string-append "/surface/delete-surface " sl)))) '
        '(if (member mpl rds) (err-protect (ti-menu-load-string (string-append "/solve/report-definitions/delete " mpl)))) '
        '(if (member spl sfs) (err-protect (ti-menu-load-string (string-append "/surface/delete-surface " spl)))) '
        '(loop (+ i 1))))) #t)'
    )

    mons = sol.get("monitors") or {}
    pt_rds = []
    for pt in (sol.get("monitor_points") or []):
        pn = pt["name"]
        xm, ym, zm = pt["x_mm"] / 1000.0, pt["y_mm"] / 1000.0, pt["z_mm"] / 1000.0
        fld = pt.get("field") or v5_name
        s5_mon.append(f"/surface/point-surface {pn} {xm:g} {ym:g} {zm:g}")
        s5_mon.append(f"/solve/report-definitions/add mon-{pn} surface-vertexavg field {fld} surface-names ({pn}) quit")
        pt_rds.append(f"mon-{pn}")
    if pt_rds:
        s5_mon.append(f"/solve/report-plots/add plot-pts-all report-defs ({' '.join(pt_rds)}) quit")

    ln_rds = []
    for ln in (sol.get("monitor_lines") or []):
        ln_n = ln["name"]
        x0, y0, z0 = ln["x0_mm"] / 1000.0, ln["y0_mm"] / 1000.0, ln["z0_mm"] / 1000.0
        x1, y1, z1 = ln["x1_mm"] / 1000.0, ln["y1_mm"] / 1000.0, ln["z1_mm"] / 1000.0
        fld = ln.get("field") or v5_name
        s5_mon.append(f"/surface/line-surface {ln_n} {x0:g} {y0:g} {z0:g} {x1:g} {y1:g} {z1:g}")
        s5_mon.append(f"/solve/report-definitions/add mon-{ln_n} surface-vertexavg field {fld} surface-names ({ln_n}) quit")
        ln_rds.append(f"mon-{ln_n}")
    if ln_rds:
        s5_mon.append(f"/solve/report-plots/add plot-lines-all report-defs ({' '.join(ln_rds)}) quit")

    pl_rds = []
    for pl in (sol.get("monitor_planes") or []):
        pln = pl["name"]
        ptp = pl["plane_type"]
        cm = pl["coord_mm"] / 1000.0
        fld = pl.get("field") or v5_name
        s5_mon.append(f"/surface/plane-surface {pln} {ptp} {cm:g}")
        if sol.get("auto_planes_monitor", True) and m.get("species_enabled", True):
            s5_mon.append(f"/solve/report-definitions/add mon-{pln} surface-areaavg field {fld} surface-names ({pln}) quit")
            pl_rds.append(f"mon-{pln}")
    if pl_rds:
        s5_mon.append(f"/solve/report-plots/add plot-planes-all report-defs ({' '.join(pl_rds)}) quit")

    if mons.get("io_pressure", mons.get("dp_inlet", True)):
        s5_mon.append(f"/solve/report-definitions/add p-inlet-avg surface-areaavg field pressure surface-names ({in_name}) quit")
        s5_mon.append(f"/solve/report-definitions/add p-outlet-avg surface-areaavg field pressure surface-names ({out_name}) quit")
        s5_mon.append("/solve/report-plots/add p-inout-plot report-defs (p-inlet-avg p-outlet-avg) quit")
    if mons.get("mass_balance", True):
        s5_mon.append(f"/solve/report-definitions/add mass-flow-in flux-massflow zone-names ({in_name}) quit")
        s5_mon.append(f"/solve/report-definitions/add mass-flow-out flux-massflow zone-names ({out_name}) quit")
        s5_mon.append("/solve/report-plots/add mass-flow-plot report-defs (mass-flow-in mass-flow-out) quit")
    if m.get("species_enabled", True):
        if mons.get("io_v5", mons.get("v5_outlet", True)):
            s5_mon.append(f"/solve/report-definitions/add v5-inlet-avg surface-areaavg field {v5_name} surface-names ({in_name}) quit")
            s5_mon.append(f"/solve/report-definitions/add v5-outlet-avg surface-areaavg field {v5_name} surface-names ({out_name}) quit")
            s5_mon.append("/solve/report-plots/add v5-inout-plot report-defs (v5-inlet-avg v5-outlet-avg) quit")
        if mons.get("v5_tank_avg"):
            s5_mon.append(f"/solve/report-definitions/add v5-tank-avg volume-average field {v5_name} zone-names ({fzone}) quit")
            s5_mon.append("/solve/report-plots/add v5-tank-avg-plot report-defs (v5-tank-avg) quit")
        if mons.get("v5_tank_min"):
            s5_mon.append(f"/solve/report-definitions/add v5-tank-min volume-min field {v5_name} zone-names ({fzone}) quit")
            s5_mon.append("/solve/report-plots/add v5-tank-min-plot report-defs (v5-tank-min) quit")

    # ---- Step 6: 求解器方法、松弛控制、残差与瞬态步长（后求解） ----
    s6_sol = []
    pv_map = {"simple": 20, "simplec": 21, "piso": 22, "coupled": 24}
    pv_code = pv_map.get((sol.get("pv_coupling") or "coupled").lower(), 24)
    s6_sol.append(f"/solve/set/p-v-coupling {pv_code}")
    if g.get("time_mode") == "steady" and pv_code == 24:
        if sol.get("pseudo_transient", True):
            tsf = float(sol.get("pseudo_timescale_factor") or 1.0)
            s6_sol.append(f"/solve/set/pseudo-transient yes yes 1 {tsf:g} 0")
        else:
            s6_sol.append("/solve/set/pseudo-transient no")

    disc = 1 if (sol.get("discretization") == "second-order") else 0
    s6_sol.append(f"/solve/set/discretization-scheme/pressure {12 if disc == 1 else 10}")
    s6_sol.append(f"/solve/set/discretization-scheme/mom {disc}")
    if vm in ("ke-standard", "ke-realizable", "ke-rng"):
        s6_sol.append(f"/solve/set/discretization-scheme/k {disc}")
        s6_sol.append(f"/solve/set/discretization-scheme/epsilon {disc}")
    elif vm == "kw-sst":
        s6_sol.append(f"/solve/set/discretization-scheme/k {disc}")
        s6_sol.append(f"/solve/set/discretization-scheme/omega {disc}")
    if m.get("species_enabled", True):
        s6_sol.append(f"/solve/set/discretization-scheme/species-0 {disc}")

    if not sol.get("use_default_urf", True):
        s6_sol.append(f"/solve/set/under-relaxation/pressure {float(sol.get('urf_pressure') or 0.3):g}")
        s6_sol.append(f"/solve/set/under-relaxation/mom {float(sol.get('urf_momentum') or 0.5):g}")
        if vm in ("ke-standard", "ke-realizable", "ke-rng"):
            s6_sol.append(f"/solve/set/under-relaxation/k {float(sol.get('urf_turbulence') or 0.6):g}")
            s6_sol.append(f"/solve/set/under-relaxation/epsilon {float(sol.get('urf_turbulence') or 0.6):g}")
        elif vm == "kw-sst":
            s6_sol.append(f"/solve/set/under-relaxation/k {float(sol.get('urf_turbulence') or 0.6):g}")
            s6_sol.append(f"/solve/set/under-relaxation/omega {float(sol.get('urf_turbulence') or 0.6):g}")
        if m.get("species_enabled", True):
            s6_sol.append(f"/solve/set/under-relaxation/species-0 {float(sol.get('urf_species') or 0.8):g}")

    rc = float(sol.get("residual_continuity") or 1e-4)
    rv = float(sol.get("residual_velocity") or 1e-4)
    rt = float(sol.get("residual_turbulence") or 1e-4)
    rs = float(sol.get("residual_species") or 1e-5)
    res_vals = [rc, rv, rv, rv]
    if m.get("energy_enabled"):
        res_vals.append(1e-6)
    if vm != "laminar":
        res_vals.extend([rt, rt])
    if m.get("species_enabled", True):
        res_vals.append(rs)
    s6_sol.append("/solve/monitors/residual/convergence-criteria " + " ".join(f"{x:g}" for x in res_vals))

    if g.get("time_mode") == "transient":
        s6_sol.append(f"/solve/set/time-step {float(sol.get('transient_dt_s') or 1.0):g}")
        as_freq = int(sol.get("autosave_freq") or 0)
        if as_freq > 0:
            s6_sol.append(f"/file/auto-save/data-frequency {as_freq}")
            s6_sol.append(f'/file/auto-save/root-name "{out_fwd}/{case_tag}"')

    # ---- Init & Patch ----
    s_init = []
    if (sol.get("init_method") or "hybrid") == "hybrid":
        s_init.append("/solve/initialize/hyb-initialization")
    else:
        s_init.append(f"/solve/initialize/compute-defaults/{in_bc_type} {in_name}")
        s_init.append("/solve/initialize/initialize-flow")
    if m.get("species_enabled", True) and sol.get("patch_enabled"):
        s_init.append(f"/solve/patch ({fzone}) () {v5_name} {float(sol.get('patch_v5_fraction') or 0.0):g}")

    # ---- Calculate ----
    if g.get("time_mode") == "transient":
        s_calc = [
            f"/solve/set/time-step {float(sol.get('transient_dt_s') or 1.0):g}",
            f"/solve/dual-time-iterate {int(sol.get('transient_steps') or 300)} {int(sol.get('transient_max_iter_per_step') or 20)}",
        ]
    else:
        s_calc = [f"/solve/iterate {int(sol.get('steady_iterations') or 500)}"]
    if sol.get("auto_write_case"):
        s_calc.append(f'/file/write-case-data "{out_fwd}/{case_tag}_done.cas.h5" yes')

    return {
        "step1_general": s1,
        "step2_materials": s2,
        "step3_models": s3,
        "step4_zones": s4,
        "step5_monitors": s5_mon,
        "step6_solution": s6_sol,
        "init": s_init,
        "calculate": s_calc,
    }


def apply_to_live_fluent(root_dir: str, app_dir: str, cfg: dict | None, action: str = "all", raw_cmd: str = "") -> dict:
    cfg = save_fluent_config(app_dir, cfg) if cfg is not None else load_fluent_config(app_dir)
    act = (action or "all").strip().lower()

    if act == "raw":
        cmds = extract_tui_commands(raw_cmd)
        if not cmds:
            return {"ok": False, "error": "请输入至少一条 Fluent TUI 命令"}
        res = send_fluent_commands(app_dir, cmds, timeout=120.0)
        res["commands"] = cmds
        return res

    if act == "ping":
        return send_fluent_commands(app_dir, [], timeout=15.0)

    if act == "mesh_check":
        cmds = ["/mesh/check", "/mesh/scale-info"]
        res = send_fluent_commands(app_dir, cmds, timeout=60.0)
        res["commands"] = cmds
        return res

    if act == "step2_materials":
        _st_m2 = fluent_bridge_status(app_dir)
        if _st_m2.get("alive") and _st_m2.get("species_on") == "#t":
            mix_n = (cfg.get("materials") or {}).get("mixture", {}).get("name") or "v5-v4-mixture"
            v5_n = (cfg.get("materials") or {}).get("v5", {}).get("name") or "v5+"
            v4_n = (cfg.get("materials") or {}).get("v4", {}).get("name") or "v4+"
            return {
                "ok": True,
                "done": 0,
                "sent_count": 0,
                "elapsed_s": 0.0,
                "note": f"当前 Fluent 已开启 Species Transport，{v5_n} 与 {v4_n} 已由 Fluent 归并到 Materials → Mixture → {mix_n} 下（Fluid 节点不再重复显示，避免产生 -new 冗余项）。",
                "commands": [],
                "config": cfg,
                "action": act,
            }

    if act in ("step4_zones", "step5_monitors", "step6_solution") and cfg.get("models", {}).get("species_enabled", True):
        _st_pre = fluent_bridge_status(app_dir)
        if _st_pre.get("alive") and _st_pre.get("species_on") == "#f":
            return {
                "ok": False,
                "error": "当前 Fluent 尚未开启组分输运（Species Transport）与 v5+ 组分，请先依次点击「第 1 步 → 第 2 步 → 第 3 步」（或点击右侧「一键全量复现」），再执行本步。",
                "config": cfg,
                "action": act,
            }

    # 应用第 4 步 / 全量下发 / 第 5 步监测前，如未勾选手动覆盖，自动按当前在线 Fluent 网格重测真实尺寸、包围盒与特征质心
    _fp = cfg.get("solution", {}).get("feature_planes") or {}
    need_geo_sync = act in ("step4_zones", "all") or (
        act == "step5_monitors"
        and (
            int(cfg.get("solution", {}).get("auto_points_count") or 0) > 0
            or int(cfg.get("solution", {}).get("auto_lines_count") or 0) > 0
            or int(cfg.get("solution", {}).get("auto_planes_count") or 0) > 0
            or any(_fp.values())
            or not _valid_bbox_mm(cfg.get("zones", {}).get("domain_bbox_mm"))
            or not (cfg.get("zones", {}).get("zone_centroids_mm"))
        )
    )
    if need_geo_sync and not cfg.get("zones", {}).get("manual_geo_override"):
        cfg, _auto_synced = sync_geometry_from_live_fluent(app_dir, cfg)
        if _auto_synced:
            cfg = save_fluent_config(app_dir, cfg)

    # 先落盘最新 .scm 材料库和 .jou
    files = write_fluent_files(root_dir, cfg)
    steps = build_step_commands(cfg, files["scm_path"], files["out_dir"])

    if act in steps:
        cmds = steps[act]
        tmo = 600.0 if act == "calculate" else (180.0 if act == "init" else 120.0)
        res = send_fluent_commands(app_dir, cmds, timeout=tmo)
        res["config"] = cfg
        res["action"] = act
        res["commands"] = cmds
        return res

    # 默认 all：把完整 6.1 配置按顺序实时下发到已打开的 Fluent
    cmds = extract_tui_commands(files["jou_text"])
    res = send_fluent_commands(app_dir, cmds, timeout=240.0)
    res["config"] = cfg
    res["action"] = "all"
    res["commands"] = cmds
    res["jou_path"] = files["jou_path"]
    res["scm_path"] = files["scm_path"]
    return res

