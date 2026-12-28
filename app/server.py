# -*- coding: utf-8 -*-
"""
server.py —— MeshKit AI 软件后端（Python 3，仅标准库）

启动：
    python server.py            # 默认 http://127.0.0.1:8765
浏览器打开该地址即为软件界面。

与 Mechanical 的通信：
    写 app/ipc/cmd.json  →  Mechanical 里的 bridge_agent 轮询执行
    ← 写 app/ipc/result.json

API：
    GET  /api/ping              探测桥接是否在线
    GET  /api/status            模型状态
    POST /api/op                通用命令 {op, payload}
    POST /api/ai                AI 分析（规则 + 可选大模型）
    GET  /api/config            读取配置（尺寸方案等）
    POST /api/config            保存配置
    GET  /api/reports           历史报告列表
    GET  /api/report?name=      读取某份报告
"""
from __future__ import annotations

import gzip
import math
import hashlib
import json
import re
import subprocess
import os
import sys
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(APP_DIR)
# 让窗口坐标一律用物理像素（多屏/缩放下必须）
try:
    import ctypes as _ct
    try:
        _ct.windll.user32.SetProcessDpiAwarenessContext(_ct.c_void_p(-4))
    except Exception:
        try:
            _ct.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
except Exception:
    pass

IPC_DIR = os.path.join(APP_DIR, "ipc")
STATIC_DIR = os.path.join(APP_DIR, "static")
REPORTS_DIR = os.path.join(ROOT, "reports")
CFG_PATH = os.path.join(APP_DIR, "config.json")
MAT_LIB_PATH = os.path.join(APP_DIR, "material_library.json")
CMD_PATH = os.path.join(IPC_DIR, "cmd.json")
RES_PATH = os.path.join(IPC_DIR, "result.json")
STATE_PATH = os.path.join(IPC_DIR, "bridge_state.json")
CANCEL_PATH = os.path.join(IPC_DIR, "cancel.flag")
PROGRESS_PATH = os.path.join(IPC_DIR, "progress.json")

HOST = "127.0.0.1"
PORT = int(os.environ.get("MESHKIT_PORT", "8765"))
APP_VERSION = "2026-12-02.33"


def _expected_agent_version() -> str:
    """从同目录 bridge_agent.py 读取当前最新代理版本号"""
    try:
        p = os.path.join(APP_DIR, "bridge_agent.py")
        with open(p, "r", encoding="utf-8-sig", errors="ignore") as f:
            for _ in range(120):
                line = f.readline()
                if not line:
                    break
                m = re.search(r'AGENT_VERSION\s*=\s*u?["\']([^"\']+)["\']', line)
                if m:
                    return m.group(1)
    except Exception:
        pass
    return APP_VERSION


OP_TIMEOUT = {"ping": 8, "status": 30, "apply": 600, "mesh": 2400,
              "fix_failed": 3000, "quality": 600, "exec": 900,
              "analyze_contacts": 180, "focus_contact": 30, "modify_contacts": 300,
              "export_mech_3d": 120, "list_materials": 30, "set_materials": 120,
              "add_wb_materials": 90, "read_wb_material_props": 30}

_DEFAULT_MATERIAL_LIBRARY = [
    {"name": "Q235B", "category": "碳素结构钢", "density": 7850, "youngs_mpa": 206000, "poisson": 0.30, "yield_mpa": 235, "ultimate_mpa": 375, "builtin": True},
    {"name": "Q355B", "category": "低合金高强钢", "density": 7850, "youngs_mpa": 206000, "poisson": 0.30, "yield_mpa": 355, "ultimate_mpa": 470, "builtin": True},
    {"name": "SUS304", "category": "不锈钢", "density": 7930, "youngs_mpa": 193000, "poisson": 0.31, "yield_mpa": 205, "ultimate_mpa": 520, "builtin": True},
    {"name": "PE", "category": "塑料/储罐内胆", "density": 950, "youngs_mpa": 1070, "poisson": 0.41, "yield_mpa": 26, "ultimate_mpa": 33, "builtin": True},
    {"name": "PP", "category": "塑料/管路", "density": 910, "youngs_mpa": 1500, "poisson": 0.42, "yield_mpa": 32, "ultimate_mpa": 38, "builtin": True},
    {"name": "EPDM_Rubber", "category": "橡胶隔震垫", "density": 1200, "youngs_mpa": 10, "poisson": 0.48, "yield_mpa": None, "ultimate_mpa": None, "builtin": True},
]
_MAT_LIB_LOCK = threading.Lock()


def _norm_mat_item(item: dict):
    if not isinstance(item, dict):
        return None
    name = str(item.get("name") or "").strip()
    if not name:
        return None
    def _num(k):
        v = item.get(k)
        if v is None or v == "":
            return None
        try:
            return round(float(v), 4)
        except Exception:
            return None
    return {
        "name": name,
        "category": str(item.get("category") or "自定义材料").strip() or "自定义材料",
        "density": _num("density"),
        "youngs_mpa": _num("youngs_mpa"),
        "poisson": _num("poisson"),
        "yield_mpa": _num("yield_mpa"),
        "ultimate_mpa": _num("ultimate_mpa"),
        "builtin": bool(item.get("builtin", False)),
        "updated_at": str(item.get("updated_at") or time.strftime("%Y-%m-%d %H:%M")),
    }


def load_material_library() -> list:
    with _MAT_LIB_LOCK:
        if os.path.isfile(MAT_LIB_PATH):
            try:
                with open(MAT_LIB_PATH, "r", encoding="utf-8-sig") as f:
                    d = json.load(f)
                items = d.get("materials") if isinstance(d, dict) else (d if isinstance(d, list) else None)
                if isinstance(items, list):
                    return [x for x in (_norm_mat_item(i) for i in items) if x]
            except Exception:
                pass
        init_list = [dict(x, updated_at=time.strftime("%Y-%m-%d %H:%M")) for x in _DEFAULT_MATERIAL_LIBRARY]
        try:
            with open(MAT_LIB_PATH, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "materials": init_list}, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return init_list


def save_material_library(items: list) -> list:
    with _MAT_LIB_LOCK:
        clean = [x for x in (_norm_mat_item(i) for i in (items or [])) if x]
        tmp = MAT_LIB_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "materials": clean}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, MAT_LIB_PATH)
        return clean


def upsert_material_library(new_items: list) -> list:
    cur = load_material_library()
    by_low = {x["name"].lower(): i for i, x in enumerate(cur)}
    now_ts = time.strftime("%Y-%m-%d %H:%M")
    for raw in (new_items or []):
        nm_obj = _norm_mat_item(raw)
        if not nm_obj:
            continue
        nm_obj["updated_at"] = now_ts
        low = nm_obj["name"].lower()
        if low in by_low:
            old = cur[by_low[low]]
            merged = dict(old)
            for k in ("name", "category", "density", "youngs_mpa", "poisson", "yield_mpa", "ultimate_mpa", "updated_at"):
                if nm_obj.get(k) is not None and nm_obj.get(k) != "":
                    merged[k] = nm_obj[k]
            merged["builtin"] = False if not raw.get("builtin") else old.get("builtin", False)
            cur[by_low[low]] = merged
        else:
            nm_obj["builtin"] = False
            cur.insert(0, nm_obj)
            by_low = {x["name"].lower(): i for i, x in enumerate(cur)}
    return save_material_library(cur)


def delete_material_from_library(name: str) -> list:
    low = (name or "").strip().lower()
    cur = [x for x in load_material_library() if x["name"].lower() != low]
    return save_material_library(cur)

_ipc_lock = threading.Lock()

DEFAULT_SIZES = {
    "垫板": 40, "横梁": 35, "纵梁": 35, "板": 25, "立柱": 25, "侧封板": 25,
    "波纹墙": 30, "隔板": 30, "顶部支撑梁": 30, "薄垫板": 20, "薄板": 20,
    "百叶窗框": 35, "电缆口框": 35, "侧板固定件": 30, "结构件": 30, "块体": 40,
}
DEFAULT_SETTINGS = {
    "ElementSize": 40, "MinimumSize": 10, "DefeatureTolerance": 1,
    "CurvatureNormalAngle": 18, "CaptureCurvature": True, "CaptureProximity": False,
}
TANK_DEFAULT_SIZES = {
    "流体域": 40, "储罐主体": 30, "薄壁件": 20, "接管/法兰": 15, "支座/鞍座": 25, "其他": 30,
}
TANK_DEFAULT_SETTINGS = {
    "ElementSize": 40, "MinimumSize": 8, "DefeatureTolerance": 1,
    "CurvatureNormalAngle": 18, "CaptureCurvature": True, "CaptureProximity": False,
}

VALID_MODES = ("container", "tank")
_MODE_STATE = {"mode": None}


def current_mode() -> str:
    """当前工作模式：container（集装箱）或 tank（单储罐），彻底隔离两套规则/配置"""
    m = _MODE_STATE.get("mode")
    if m in VALID_MODES:
        return m
    try:
        if os.path.isfile(CFG_PATH):
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f) or {}
            m = raw.get("mode")
            if m in VALID_MODES:
                _MODE_STATE["mode"] = m
                return m
    except Exception:
        pass
    _MODE_STATE["mode"] = "container"
    return "container"


def set_mode(mode: str) -> str:
    m = (mode or "").strip().lower()
    if m not in VALID_MODES:
        m = "container"
    _MODE_STATE["mode"] = m
    gcfg = {}
    if os.path.isfile(CFG_PATH):
        try:
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                gcfg = json.load(f) or {}
        except Exception:
            gcfg = {}
    gcfg["mode"] = m
    try:
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(gcfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    try:
        cache_invalidate()
    except Exception:
        pass
    return m


def _scoped_model_key(key=None) -> str:
    k = key or _model_key()
    return ("tank__" + k) if current_mode() == "tank" else k


def _recognize_bodies(bodies):
    """按当前模式分派识别器：集装箱走 geo_recognize，单储罐走 tank_recognize"""
    sys.path.insert(0, APP_DIR)
    if current_mode() == "tank":
        import tank_recognize
        return tank_recognize.recognize(bodies, kb_extra_rules())
    import geo_recognize
    return geo_recognize.recognize(bodies, kb_extra_rules())


# ============================================================================
#  配置
# ============================================================================
_MODEL_CFG_KEYS = ("sizes", "methods", "thin_divisions", "settings", "advanced", "plate_thresholds", "ns_sizes", "ns_inflations", "ns_inf_details", "ns_curvatures")


def _model_cfg_path(key=None):
    try:
        k = _scoped_model_key(key)
    except Exception:
        k = "tank__default" if current_mode() == "tank" else "default"
    return os.path.join(APP_DIR, "model_config__%s.json" % k)


def load_config() -> dict:
    mode = current_mode()
    cfg = {}
    if os.path.isfile(CFG_PATH):
        try:
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}
    # 单储罐模式下不继承全局 config.json 中残留的集装箱 sizes/methods/settings
    if mode == "tank":
        for k in _MODEL_CFG_KEYS:
            cfg.pop(k, None)
    # 叠加当前模型独立配置（sizes/methods/thin_divisions/settings/advanced）
    try:
        mp = _model_cfg_path()
        if os.path.isfile(mp):
            with open(mp, "r", encoding="utf-8") as f:
                mcfg = json.load(f) or {}
            for k in _MODEL_CFG_KEYS:
                if k in mcfg:
                    cfg[k] = mcfg[k]
    except Exception:
        pass
    # 同步当前模型的分模型标记（thin_cats/hole_cats/locked_cats/sweep_ok）
    try:
        md, mok = _flags_load()
        if mok:
            for fk in ("thin_cats", "thin_off", "hole_cats", "locked_cats", "sweep_ok"):
                if fk in md:
                    cfg[fk] = list(md.get(fk) or [])
    except Exception:
        pass
    cfg["mode"] = mode
    cfg.setdefault("sizes", dict(TANK_DEFAULT_SIZES if mode == "tank" else DEFAULT_SIZES))
    cfg.setdefault("settings", dict(TANK_DEFAULT_SETTINGS if mode == "tank" else DEFAULT_SETTINGS))
    cfg.setdefault("methods", {})          # {类别: 方法名}，默认空=全部 Automatic
    cfg.setdefault("advanced", {})         # {类别: {参数 API 名: 值}} 高级参数
    cfg.setdefault("history", {})          # 旧版自动记录（仅用于一次性迁移）
    cfg.setdefault("sweep_ok", [])         # 已验证扫掠成功的类别
    cfg.setdefault("hole_cats", [])        # 圆孔标签
    cfg.setdefault("locked_cats", [])      # 已锁定的类别
    cfg.setdefault("thin_cats", [])        # 薄板标签（按模型独立）
    cfg.setdefault("budget_nodes", 7000000)
    cfg.setdefault("budget_elements", 1450000)
    cfg.setdefault("llm", {})
    cfg["llm"].setdefault("api_key", "")
    cfg["llm"].setdefault("model", "deepseek-chat")
    cfg["llm"].setdefault("base_url", "https://api.deepseek.com")
    return cfg


def save_config(cfg: dict) -> None:
    # 模型级字段单独写入 model_config__<model>.json，避免跨模型串写
    try:
        mdata = {k: cfg[k] for k in _MODEL_CFG_KEYS if k in cfg}
        with open(_model_cfg_path(), "w", encoding="utf-8") as f:
            json.dump(mdata, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    # 全局配置仅保存跨模型字段，不再把当前模型的 sizes/methods 写回全局 config.json
    gcfg = {}
    if os.path.isfile(CFG_PATH):
        try:
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                gcfg = json.load(f) or {}
        except Exception:
            gcfg = {}
    # 全局文件里不再保留模型级字段（避免新模型继承上一个模型的尺寸/方法）
    for _k in _MODEL_CFG_KEYS:
        gcfg.pop(_k, None)
    for k, v in cfg.items():
        if k in _MODEL_CFG_KEYS:
            continue
        gcfg[k] = v
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(gcfg, f, ensure_ascii=False, indent=2)


# ============================================================================
#  常用配置（手动保存）
# ============================================================================
FAVORITE_THRESHOLD = 3          # 仅用于迁移旧版"用满 3 次"的记录


def favorites_list() -> list:
    cfg = load_config()
    favs = cfg.get("favorites")
    # 一次性迁移：把旧版"用满 3 次自动收录"的记录转成手动配置
    if not cfg.get("favorites_migrated"):
        if favs is None:
            favs = []
        if cfg.get("history"):
            for entry in (cfg.get("history") or {}).values():
                if int(entry.get("count", 0)) < FAVORITE_THRESHOLD:
                    continue
                favs.append({"name": "配置 %d" % (len(favs) + 1),
                             "sizes": entry.get("sizes") or {},
                             "methods": entry.get("methods") or {},
                             "created": entry.get("last") or "",
                             "uses": int(entry.get("count", 0))})
        cfg["favorites"] = favs
        cfg["favorites_migrated"] = True
        save_config(cfg)
    out = []
    for i, f in enumerate(favs or []):
        out.append({"index": i,
                    "name": f.get("name") or ("配置 %d" % (i + 1)),
                    "sizes": f.get("sizes") or {},
                    "methods": f.get("methods") or {},
                    "created": f.get("created") or "",
                    "uses": int(f.get("uses") or 0)})
    return out


def favorite_save(name: str, sizes: dict, methods: dict) -> dict:
    """手动保存：同名覆盖，否则新增"""
    cfg = load_config()
    favs = cfg.setdefault("favorites", favorites_list())
    name = (name or "").strip() or ("配置 %d" % (len(favs) + 1))
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for f in favs:
        if (f.get("name") or "").strip() == name:
            f["sizes"] = dict(sizes or {})
            f["methods"] = dict(methods or {})
            f["created"] = now
            save_config(cfg)
            return {"ok": True, "updated": True, "name": name}
    favs.append({"name": name, "sizes": dict(sizes or {}),
                 "methods": dict(methods or {}), "created": now, "uses": 0})
    save_config(cfg)
    return {"ok": True, "updated": False, "name": name}


def favorite_rename(old: str, new: str) -> bool:
    cfg = load_config()
    favs = cfg.get("favorites") or []
    new = (new or "").strip()
    if not new:
        return False
    for f in favs:
        if (f.get("name") or "") == old:
            f["name"] = new[:30]
            save_config(cfg)
            return True
    return False


def favorite_delete(name: str) -> bool:
    cfg = load_config()
    favs = cfg.get("favorites") or []
    kept = [f for f in favs if (f.get("name") or "") != name]
    if len(kept) == len(favs):
        return False
    cfg["favorites"] = kept
    save_config(cfg)
    return True


def favorite_bump_uses(sizes: dict, methods: dict) -> None:
    """应用后给完全一致的配置"使用次数 +1"（只用于显示）"""
    cfg = load_config()
    favs = cfg.get("favorites") or []
    for f in favs:
        if (f.get("sizes") or {}) == (sizes or {}) and \
           (f.get("methods") or {}) == (methods or {}):
            f["uses"] = int(f.get("uses") or 0) + 1
            save_config(cfg)
            return


# ============================================================================
#  错误监视器：把"真正失败"的体记录到 reports/错误记录_YYYYMMDD.md
# ============================================================================
_MON = {"seen": set(), "loaded": False}
_MON_LOCK = threading.Lock()


def _errlog_path():
    return os.path.join(REPORTS_DIR, u"错误记录_%s.md" % time.strftime("%Y%m%d"))


def _errlog_load():
    """启动时把今天已记录的体名读进来，避免重复写"""
    path = _errlog_path()
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("- "):
                    parts = line[2:].split(" | ")
                    if parts:
                        _MON["seen"].add(parts[0].strip())
    except Exception:
        pass


def _errlog_append(name, state, elements, nodes):
    path = _errlog_path()
    new_file = not os.path.isfile(path)
    with open(path, "a", encoding="utf-8") as f:
        if new_file:
            f.write(u"# 网格错误记录 %s\n\n" % time.strftime("%Y-%m-%d"))
            f.write(u"格式：`体名 | ObjectState | 单元数 | 节点数 | 时间`\n\n")
        f.write(u"- %s | %s | %s | %s | %s\n"
                % (name, state, elements, nodes, time.strftime("%H:%M:%S")))


def monitor_loop(poll=12):
    """每 poll 秒读一次状态，把"真正的失败体"记下来。

    判据：网格有单元，且失败体数量在合理范围（1~40）。
    - 失败体 > 40 说明是"网格过期"造成的假失败（改尺寸/换单位后所有体都非 Meshed），不记录
    - 失败体 0 时无事可记
    """
    while True:
        try:
            if bridge_alive():
                with _MON_LOCK:
                    if not _MON["loaded"]:
                        _errlog_load()
                        _MON["loaded"] = True
                st = call_bridge("status", timeout=20)
                if st.get("ok"):
                    failed = st.get("failed_bodies") or []
                    els = st.get("elements") or 0
                    if els > 0 and 0 < len(failed) <= 40:
                        nds = st.get("nodes")
                        for b in failed:
                            nm = b.get("name") or "?"
                            if nm in _MON["seen"]:
                                continue
                            _MON["seen"].add(nm)
                            try:
                                _errlog_append(nm, b.get("state", "?"), els, nds)
                            except Exception:
                                pass
        except Exception:
            pass
        time.sleep(poll)


# 结构角色 -> 推荐尺寸系数（>1 放大/变粗，<1 细化）
SIZE_FACTORS = {
    u"窗框架": 1.8, u"上下框架": 1.8, u"连接结构": 1.6,
    u"两侧隔断支撑架": 1.6,
    u"侧支撑板": 1.8,
    u"角件": 0.55,      # 重要承重结构，需要更细
    u"小三角支撑": 0.7,
}


def apply_size_factor(cat, size):
    """按结构角色调整推荐尺寸；不超过全局尺寸，也不低于最小尺寸"""
    try:
        if size is None:
            return size
        f = SIZE_FACTORS.get(cat)
        if not f:
            return size
        return round(float(size) * f, 1)
    except Exception:
        return size


def els_of(status):
    try:
        return int((status or {}).get("elements") or 0)
    except Exception:
        return 0


# ---------------- 经验库状态 ----------------
_EXP = {"last_action": None, "last_action_ts": 0.0,
        "failed_before": set(), "bodies_cache": None, "bodies_ts": 0.0}


def _bodies_features():
    """体名 -> 几何特征（缓存 90 秒）"""
    now = time.time()
    if _EXP.get("bodies_cache") and now - _EXP.get("bodies_ts", 0) < 90:
        return _EXP["bodies_cache"]
    try:
        sys.path.insert(0, APP_DIR)
        import experience
        res = call_bridge("list_bodies", timeout=60)
        out = {}
        for b in (res.get("bodies") or []):
            f = experience.features(b)
            if f:
                out[b.get("name")] = {"features": f,
                                      "group": b.get("category") or ""}
        _EXP.update({"bodies_cache": out, "bodies_ts": now})
        return out
    except Exception:
        return _EXP.get("bodies_cache") or {}


def _remember_failed(status):
    """随时记住当前失败体集合，供 mesh 后对比"""
    try:
        names = set(b.get("name") for b in (status.get("failed_bodies") or []))
        _EXP["failed_before"] = names
    except Exception:
        pass


def _record_mesh_experience(new_failed):
    """网格化后：对比前后失败集合，写入经验"""
    before = set(_EXP.get("failed_before") or set())
    after = set(new_failed or [])
    if not before and not after:
        return {"fixed": 0, "no_effect": 0, "skipped": "no_failure"}
    # ---- 噪声过滤 ----
    # 1) 失败体异常多：多半是"网格过期"造成的假失败，不能当经验
    if len(before) > 40 or len(after) > 40:
        return {"fixed": 0, "no_effect": 0,
                "skipped": "too_many(%d/%d)" % (len(before), len(after))}
    # 2) 没有记录到"做了什么"，无法归因
    if not _EXP.get("last_action"):
        return {"fixed": 0, "no_effect": 0, "skipped": "no_action"}
    # 3) 同一动作、同一失败集合已记过 -> 不重复记
    sig = (json.dumps(_EXP.get("last_action"), sort_keys=True, ensure_ascii=False),
           ",".join(sorted(before)), ",".join(sorted(after)))
    if _EXP.get("last_sig") == sig:
        return {"fixed": 0, "no_effect": 0, "skipped": "duplicate"}
    _EXP["last_sig"] = sig
    feats = _bodies_features()
    action = _EXP.get("last_action") or {"type": "mesh", "note": "重新划分"}
    fixed = [n for n in before if n not in after]
    still = [n for n in (before & after)]
    pairs = []
    for n in fixed:
        info = feats.get(n) or {}
        pairs.append({"body": n, "group": info.get("group"),
                      "problem": "mesh_failed", "outcome": "fixed",
                      "features": info.get("features")})
    for n in still:
        info = feats.get(n) or {}
        pairs.append({"body": n, "group": info.get("group"),
                      "problem": "mesh_failed", "outcome": "no_effect",
                      "features": info.get("features")})
    try:
        sys.path.insert(0, APP_DIR)
        import experience
        n = experience.record_batch(pairs, action, model="")
        return {"fixed": len(fixed), "no_effect": len(still), "recorded": n}
    except Exception:
        return {"fixed": len(fixed), "no_effect": len(still), "recorded": 0}


_BRIDGE_LOCK = threading.RLock()

_QCACHE = {"els": -1, "ts": 0.0, "items": {}}
# 默认只算这三项（稳定、够用）；其余按需单独算
_QUALITY_DEFAULT = [u"Element Quality", u"Skewness", u"Aspect Ratio"]
_QUALITY_EXTRA = [u"Orthogonal Quality", u"Jacobian Ratio (MAPDL)", u"Warping Factor",
                  u"Maximum Corner Angle", u"Parallel Deviation"]

# 单储罐流体域网格质量验收标准（硬性阈值）
TANK_FLUID_QUALITY_METRICS = [u"Skewness", u"Orthogonal Quality", u"Aspect Ratio"]
TANK_FLUID_QUALITY_SPECS = [
    {
        "metric": u"Skewness",
        "label": u"网格倾斜率",
        "field": "max",
        "op": "<",
        "limit": 0.97,
        "warn": 0.90,
        "rule_text": u"Max < 0.97",
        "fix_advice": u"倾斜率超限（≥ 0.97）：优先在左侧「SpaceClaim 分组部位细化」对小孔/进出口/窄缝分组加密尺寸，并适当调小全局 Minimum Size；若尖角处反复超限，需回 SpaceClaim 修整流体域尖角或极窄碎面。",
    },
    {
        "metric": u"Orthogonal Quality",
        "label": u"正交性",
        "field": "min",
        "op": ">",
        "limit": 0.01,
        "warn": 0.10,
        "rule_text": u"Min > 0.01",
        "fix_advice": u"正交性过低（≤ 0.01）：对高曲率/接管口分组做局部细化，适当减小 Curvature Normal Angle；如设置了边界层膨胀，检查转角处是否挤压（尝试减少层数），必要时回 SpaceClaim 优化流体域几何过渡。",
    },
    {
        "metric": u"Aspect Ratio",
        "label": u"长宽比",
        "field": "max",
        "op": "<",
        "limit": 100.0,
        "warn": 50.0,
        "rule_text": u"Max < 100",
        "fix_advice": u"长宽比过大（≥ 100）：检查局部细化与全局尺寸的过渡比例是否过陡，避免相邻区域尺寸悬殊；如狭缝或薄壁流道导致细长单元，减小局部尺寸或回 SpaceClaim 简化狭长几何。",
    },
]


def _q_float(v):
    try:
        if v is None or v == "":
            return None
        return float(str(v).split("[")[0].strip())
    except Exception:
        return None


def _quality_items(status):
    """只读缓存，不触发计算"""
    els = status.get("elements") or 0
    if _QCACHE.get("els") != els:
        _QCACHE.update({"els": els, "ts": 0.0, "items": {}})
    return dict(_QCACHE.get("items") or {})


def _quality_run(status, names, force=False):
    """逐个指标计算（每次只算一个，避免 Mechanical 内存爆掉）"""
    els = status.get("elements") or 0
    if _QCACHE.get("els") != els:
        _QCACHE.update({"els": els, "ts": 0.0, "items": {}})
    fresh = []
    for nm in names:
        if (not force) and nm in (_QCACHE.get("items") or {}):
            prev = _QCACHE["items"].get(nm) or {}
            if prev.get("ok") and not prev.get("error"):
                continue
        res = call_bridge("quality_one", {"name": nm}, timeout=300)
        if res.get("ok"):
            _QCACHE["items"][nm] = res
            fresh.append(nm)
        else:
            _QCACHE["items"][nm] = {"name": nm, "error": res.get("error")}
        time.sleep(1.5)
    _QCACHE["ts"] = time.time()
    return {"ok": True, "computed": fresh, "items": _QCACHE.get("items") or {}}


def _evaluate_tank_quality(status, items_map=None):
    """按储罐流体域验收标准（倾斜率<0.97 / 正交性>0.01 / 长宽比<100）评估网格质量"""
    st = status or {}
    els = int(st.get("elements") or 0)
    nodes = int(st.get("nodes") or 0)
    if items_map is None:
        items_map = _quality_items(st)
    rows = []
    advice_list = []
    pass_cnt = 0
    fail_cnt = 0
    done_cnt = 0
    for spec in TANK_FLUID_QUALITY_SPECS:
        nm = spec["metric"]
        raw = (items_map or {}).get(nm) or {}
        err = raw.get("error")
        vmin = _q_float(raw.get("min"))
        vavg = _q_float(raw.get("avg"))
        vmax = _q_float(raw.get("max"))
        val = vmin if spec["field"] == "min" else vmax
        row = {
            "metric": nm,
            "label": spec["label"],
            "rule_text": spec["rule_text"],
            "field": spec["field"],
            "op": spec["op"],
            "limit": spec["limit"],
            "warn": spec["warn"],
            "min": vmin,
            "avg": vavg,
            "max": vmax,
            "value": val,
            "error": err,
            "status": "pending",
            "passed": None,
            "verdict": u"待评估",
            "advice": "",
        }
        if err:
            row["status"] = "error"
            row["verdict"] = u"读取失败"
        elif els > 0 and val is not None:
            done_cnt += 1
            if spec["op"] == "<":
                passed = val < spec["limit"]
                is_warn = passed and (val >= spec["warn"])
            else:
                passed = val > spec["limit"]
                is_warn = passed and (val <= spec["warn"])
            row["passed"] = passed
            if not passed:
                fail_cnt += 1
                row["status"] = "bad"
                row["verdict"] = u"不合格"
                row["advice"] = spec["fix_advice"]
                advice_list.append(spec["fix_advice"])
            elif is_warn:
                pass_cnt += 1
                row["status"] = "warn"
                row["verdict"] = u"合格(偏近阈值)"
                row["advice"] = u"%s 已满足 %s，但接近临界值，建议对局部高曲率/窄缝分组适当加密。" % (
                    spec["label"], spec["rule_text"])
            else:
                pass_cnt += 1
                row["status"] = "good"
                row["verdict"] = u"合格"
        rows.append(row)

    if els <= 0:
        overall = "not_meshed"
        summary = u"当前模型尚未生成网格（0 单元），请先完成网格生成后再执行三项质量验收。"
    elif done_cnt == 0:
        overall = "pending"
        summary = u"已有 %s 单元，点击「一键验收」评估倾斜率(<0.97)、正交性(>0.01)、长宽比(<100)。" % "{:,}".format(els)
    elif fail_cnt > 0:
        overall = "fail"
        bad_names = u"、".join(r["label"] for r in rows if r["status"] == "bad")
        summary = u"未达标（%d/%d 项合格）：%s 超出流体域验收标准，请调整网格尺寸或回 SpaceClaim 优化流体域几何结构。" % (
            pass_cnt, len(rows), bad_names)
    elif done_cnt < len(rows):
        overall = "pending"
        summary = u"已评估 %d/%d 项（暂全部合格），请补测其余指标。" % (done_cnt, len(rows))
    else:
        overall = "pass"
        has_warn = any(r["status"] == "warn" for r in rows)
        summary = (u"验收通过（3/3 项全部达标，个别指标偏近临界值，可酌情微调局部细化）。"
                   if has_warn else u"验收通过（3/3 项全部满足储罐流体域网格质量标准）。")

    return {
        "ok": True,
        "mode": current_mode(),
        "elements": els,
        "nodes": nodes,
        "mesh_state": st.get("mesh_state") or "",
        "computed": done_cnt == len(rows) and els > 0,
        "overall": overall,
        "pass_count": pass_cnt,
        "fail_count": fail_cnt,
        "total_count": len(rows),
        "summary": summary,
        "items": rows,
        "advice_list": advice_list,
        "ts": time.strftime("%H:%M:%S", time.localtime(_QCACHE.get("ts") or time.time()))
              if _QCACHE.get("ts") else "",
    }


# 逐体判定的指标与阈值：(指标, 取值方向, 合格上限/下限, 超限阈值, 建议)
# 判定按"平均值"看整块好坏（用最差值会把几乎所有体都判成不合格）：
#   Element Quality 平均 < 0.2 差、< 0.45 偏差
#   Aspect Ratio 平均 > 8 偏差、> 15 差
#   Skewness 平均 > 0.75 偏差、> 0.90 差
BODY_METRIC_RULES = [
    (u"Element Quality", "avg_min", 0.45, 0.20,
     u"整块单元质量差：该组尺寸偏大导致畸变，降到 2.5×壁厚；规整件改扫掠+Automatic Thin"),
    (u"Aspect Ratio", "avg_max", 8.0, 15.0,
     u"单元普遍细长：放宽尺寸或改扫掠，让长方向均匀分段"),
    (u"Skewness", "avg_max", 0.75, 0.90,
     u"单元普遍歪斜：该处需局部加密（Face Sizing）或改善几何过渡"),
]

_QBODY = {"els": -1, "ts": 0.0, "data": None}


def _body_judge(rule, stats):
    """按平均值判定；返回 (等级, 说明, 用于排序的键值)"""
    mode = rule[1]
    key_name = "avg"
    v = stats.get(key_name)
    if v is None:
        return "muted", u"无数据", 0.0
    good, bad = rule[2], rule[3]
    if mode.startswith("avg_min"):
        if v < bad:
            return "bad", u"差", v
        if v < good:
            return "warn", u"偏差", v
        return "ok", u"合格", v
    else:
        if v > bad:
            return "bad", u"差", v
        if v > good:
            return "warn", u"偏差", v
        return "ok", u"合格", v


_HQ = {"els": -1, "ts": 0.0, "data": None}


def hole_quality(st, force=False):
    """只对"圆孔"标签的类别做质量分析（全自动，范围小）"""
    els = st.get("elements") or 0
    now = time.time()
    if (not force and _HQ.get("data") is not None
            and _HQ.get("els") == els and now - _HQ.get("ts", 0) < 600):
        return _HQ["data"]

    cfg = load_config()
    hole_cats = cfg.get("hole_cats") or []
    data = {"cats": hole_cats, "metric": "Element Quality",
            "bodies": [], "offenders": [], "ok_count": 0, "total": 0,
            "error": None}
    if not hole_cats:
        data["error"] = "还没有类别打上「圆孔」标签（该标签需在类别行手动点「+圆孔」，程序不会自动判断）"
        _HQ.update({"els": els, "ts": now, "data": data})
        return data

    plan = call_bridge("read_plan", timeout=60)
    if not plan.get("ok"):
        data["error"] = plan.get("error") or "读不到控制项"
        return data

    want = set()
    for c in plan.get("controls") or []:
        nm = c.get("name") or ""
        if nm.startswith("METHOD_"):
            continue
        g = nm
        for pre in ("SIZE_FIX_", "SIZE_", "SWEEP_", "SHELL_"):
            if g.startswith(pre):
                g = g[len(pre):]
                break
        if g in hole_cats:
            for b in (c.get("bodies") or []):
                want.add(b)
    if not want:
        data["error"] = "圆孔类别的体没找到（可能标签的类别名与控制项不一致）"
        _HQ.update({"els": els, "ts": now, "data": data})
        return data

    res = call_bridge("quality_for_bodies",
                      {"metric": "Element Quality", "names": sorted(want)},
                      timeout=600)
    if not res.get("ok"):
        data["error"] = res.get("error") or "质量计算失败"
        return data

    rule = BODY_METRIC_RULES[0]
    rows = res.get("bodies") or []
    off = []
    ok_n = 0
    for r in rows:
        lvl, verdict, _sv = _body_judge(rule, r)
        item = {"name": r.get("name"), "min": r.get("min"),
                "max": r.get("max"), "avg": r.get("avg"),
                "elements": r.get("elements") or 0,
                "level": lvl, "verdict": verdict}
        if lvl in ("bad", "warn"):
            off.append(item)
        else:
            ok_n += 1
    off.sort(key=lambda d: (d["level"] != "bad", d["avg"] or 0))

    data.update({"bodies": rows, "offenders": off, "ok_count": ok_n,
                 "total": len(rows), "rule": rule[4]})
    _HQ.update({"els": els, "ts": now, "data": data})
    return data


def quality_bodies(status, force=False):
    """只读当前已算好的指标（不切换 MeshMetric，避免重算导致闪退）"""
    els = status.get("elements") or 0
    now = time.time()
    if (not force and _QBODY.get("data") is not None
            and _QBODY.get("els") == els and now - _QBODY.get("ts", 0) < 600):
        return _QBODY["data"]

    # 只分析高风险区域（几何风险前 N 个），大幅减少读取量与内存压力
    focus = []
    try:
        focus = [r["name"] for r in body_risk_rows(24)]
    except Exception:
        focus = []
    res = call_bridge("read_body_quality", {"names": focus} if focus else {},
                      timeout=300)
    if not res.get("ok"):
        return {"error": res.get("error")}

    metric = res.get("metric") or u"?"
    rows = res.get("bodies") or []
    # 按指标名找规则；找不到就用 Element Quality 的规则（但只做展示）
    rule = None
    for r in BODY_METRIC_RULES:
        if r[0].replace(" ", "").lower() == metric.replace(" ", "").lower():
            rule = r
            break
    if rule is None:
        rule = BODY_METRIC_RULES[0]

    off, ok_n = [], 0
    for r in rows:
        if r.get("min") is None:
            continue
        lvl, verdict, _sv = _body_judge(rule, r)
        if lvl in ("bad", "warn"):
            off.append({"name": r.get("name"), "min": r.get("min"),
                        "max": r.get("max"), "avg": r.get("avg"),
                        "elements": r.get("elements") or 0,
                        "level": lvl, "verdict": verdict})
        else:
            ok_n += 1
    off.sort(key=lambda d: (d["level"] != "bad",
                            d["avg"] if rule[1].startswith("avg_min") else -d["avg"]))

    data = {"current_metric": metric, "focus_count": len(focus),
            "total_bodies": len(rows),
            "metric": {"offenders": off, "ok": ok_n, "total": len(rows),
                       "rule": rule[4], "dir": rule[1]}}
    _QBODY.update({"els": els, "ts": now, "data": data})
    return data


_PROJ = {"ts": 0.0, "data": None}


def safe_save(tag=""):
    """保存工程：先试代理接口，失败再用 UI 自动化按 Ctrl+S"""
    r1 = {}
    try:
        r1 = call_bridge("save_project", timeout=120)
        if r1.get("ok"):
            r1["tag"] = tag
            r1["via"] = "agent"
            return r1
    except Exception as e:
        r1 = {"ok": False, "error": str(e)[:120]}

    # UI 自动化保存
    try:
        ps = os.path.join(APP_DIR, "tools", "save_mech.ps1")
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", ps]
        out = subprocess.run(cmd, capture_output=True, timeout=90,
                             creationflags=0x08000000)
        txt = (out.stdout or b"").decode("mbcs", "replace").strip()
        try:
            r2 = json.loads(txt.splitlines()[-1]) if txt else {"ok": False}
        except Exception:
            r2 = {"ok": False, "raw": txt[:200]}
        r2["tag"] = tag
        r2["via"] = "ui"
        r2["agent_error"] = (r1.get("error") or "")[:120]
        return r2
    except Exception as e:
        return {"ok": False, "tag": tag, "via": "ui",
                "error": str(e)[:160]}

def project_file(force=False):
    """读取当前 .wbpj 工程路径（缓存 60 秒）"""
    now = time.time()
    if not force and _PROJ.get("data") and now - _PROJ.get("ts", 0) < 60:
        return _PROJ["data"]
    data = {"ok": False, "name": None, "path": None}
    try:
        cmd = [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "(Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'AnsysFWW.exe' "
            "-or $_.Name -eq 'RunWB2.exe' } | Select-Object -ExpandProperty CommandLine)"
        ]
        out = subprocess.run(cmd, capture_output=True, timeout=15,
                             creationflags=0x08000000)   # CREATE_NO_WINDOW
        text = (out.stdout or b"").decode("mbcs", "replace")
        best = None
        for line in text.splitlines():
            m = re.search(r'([A-Za-z]:\\[^"]*?\.wbpj)', line, re.I) or \
                re.search(r'([A-Za-z]:[^"]*?\.wbpj)', line, re.I)
            if m:
                best = m.group(1).strip().strip('"')
                break
        if best:
            data["path"] = best
            base = best.replace("/", "\\").split("\\")[-1]
            data["name"] = base[:-5] if base.lower().endswith(".wbpj") else base
            data["ok"] = True
    except Exception as e:
        data["error"] = str(e)
    _PROJ.update({"ts": now, "data": data})
    return data


def detect_tank(body: dict) -> bool:
    """判断是否是"集装箱内的大立方体结构"= 储罐"""
    try:
        dims = sorted([body.get("lx") or 0, body.get("ly") or 0, body.get("lz") or 0])
        if dims[0] < 1500:
            return False
        if dims[0] <= 0:
            return False
        if (dims[2] / dims[0]) > 2.5:
            return False
        bbox = dims[0] * dims[1] * dims[2]
        vol = body.get("vol") or 0
        fill = (vol / bbox) if bbox else 0
        return fill >= 0.5
    except Exception:
        return False


def body_suppressed(b):
    """体是否被抑制"""
    try:
        return bool(b.get("suppressed"))
    except Exception:
        return False


def _is_wave(name):
    return ("波纹" in name) or ("WAVE" in name.upper())


def _is_bottom_plate(b, name):
    """大平面底板：扁平、面积大"""
    try:
        d = sorted([b.get("lx") or 0, b.get("ly") or 0, b.get("lz") or 0])
        flat = d[0] < 60 and d[1] > 400 and d[2] > 400
        return flat or ("底板" in name)
    except Exception:
        return "底板" in name


def _bodies_once():
    """取一次体列表（含 id 与 name）"""
    try:
        r = call_bridge("list_bodies", timeout=300)
        if r.get("ok"):
            return r.get("bodies") or []
    except Exception:
        pass
    return []


def migrate_overrides_per_model():
    """旧全局覆盖表 → 按模型拆分（只保留能解析的体 Id/体名）"""
    legacy = os.path.join(APP_DIR, "group_overrides.json")
    if not os.path.isfile(legacy):
        return {"ok": True, "note": "没有旧文件"}
    try:
        with open(legacy, encoding="utf-8") as f:
            old = json.load(f) or {}
    except Exception as e:
        return {"ok": False, "error": str(e)[:80]}
    if not old:
        return {"ok": True, "note": "旧文件为空"}

    report = []
    for a in _agents_raw():
        pid = int(a.get("pid"))
        try:
            name, path = _project_of_pid(pid)
        except Exception:
            name, path = (a.get("project"), a.get("project"))
        base = (name or "").strip()
        if base.lower().endswith(".wbpj"):
            base = base[:-5]
        key = "".join(c if (c.isalnum() or c in "-_") else "_" for c in base)[:60]
        if not key:
            continue
        try:
            lb = call_bridge_pid(pid, "list_bodies", {}, timeout=40)
        except Exception:
            continue
        if not lb.get("ok"):
            report.append({"model": key, "error": "读不到体"})
            continue
        id2name = {}
        names = set()
        for b in (lb.get("bodies") or []):
            if b.get("id") is not None:
                id2name[str(b["id"])] = b.get("name")
            if b.get("name"):
                names.add(b["name"])
        keep = {}
        dropped = 0
        for k, v in old.items():
            if str(k) in id2name:
                keep[str(k)] = v
            elif str(k) in names:
                keep[str(k)] = v
            else:
                dropped += 1
        outp = os.path.join(APP_DIR, "group_overrides__%s.json" % key)
        try:
            with open(outp, "w", encoding="utf-8") as f:
                json.dump(keep, f, ensure_ascii=False, indent=1)
        except Exception as e:
            report.append({"model": key, "error": str(e)[:60]})
            continue
        report.append({"model": key, "kept": len(keep), "dropped": dropped})
    try:
        os.rename(legacy, legacy + ".bak")
    except Exception:
        pass
    return {"ok": True, "report": report, "legacy": "已改名为 .bak"}


def _model_key():
    """当前目标模型的短标识（工程文件名，去掉扩展名）"""
    try:
        tp = target_pid()
        if tp:
            name, path = _project_of_pid(tp)
            base = name or (os.path.basename(path or "") if path else "")
            base = (base or "").strip()
            if base.lower().endswith(".wbpj"):
                base = base[:-5]
            if base:
                return "".join(c if (c.isalnum() or c in "-_") else "_"
                               for c in base)[:60]
    except Exception:
        pass
    return "default"


def _ovr_path(key=None):
    return os.path.join(APP_DIR, "group_overrides__%s.json" % _scoped_model_key(key))


def _ovr_load():
    """读当前模型的覆盖表；集装箱模式无分模型表时回退旧全局文件，单储罐模式严格隔离"""
    cands = [_ovr_path()]
    if current_mode() != "tank":
        cands.append(os.path.join(APP_DIR, "group_overrides.json"))
    for p in cands:
        try:
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    return json.load(f) or {}, p
        except Exception:
            continue
    return {}, None


def _ovr_save(data):
    """写当前模型的覆盖表"""
    try:
        with open(_ovr_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        return True
    except Exception:
        return False


def merge_custom_groups(groups):
    """把人工分组叠加到识别结果上（按当前模式与模型隔离）
       - 覆盖表键：体 Id（新）或体名（兼容旧数据）
       - 自定义分组即使为空也保留
    """
    try:
        ov, _ = _ovr_load()
    except Exception:
        ov = {}
    cust_file = "custom_groups_tank.json" if current_mode() == "tank" else "custom_groups.json"
    try:
        with open(os.path.join(APP_DIR, cust_file), encoding="utf-8") as f:
            cust = json.load(f) or []
    except Exception:
        cust = []

    groups = {k: list(v) for k, v in (groups or {}).items()}

    if ov:
        bodies = _bodies_once()
        id2name = {}
        for b in bodies:
            _bid = b.get("id")
            _bn = b.get("name")
            if _bid is not None and _bn:
                id2name[str(_bid)] = _bn

        where = {}
        for g, ns in groups.items():
            for n in ns:
                where[n] = g

        _names_set = set(id2name.values())
        _stale = 0
        for key, target in ov.items():
            n = id2name.get(str(key))
            if not n:
                # 兼容旧数据：键本身就是当前模型的体名才认
                if str(key) in _names_set:
                    n = str(key)
                else:
                    _stale += 1
                    continue
            if not n:
                continue
            cur = where.get(n)
            if cur == target:
                continue
            if cur and n in groups.get(cur, []):
                groups[cur] = [x for x in groups[cur] if x != n]
            groups.setdefault(target, [])
            if n not in groups[target]:
                groups[target].append(n)
            where[n] = target
        groups = {k: v for k, v in groups.items() if v}

    for c in cust:
        groups.setdefault(c, [])
    return groups

# ---- 网格消息归类规则（按 Mechanical 常见消息）----
_MESH_RULES = [
    (("jacobian",), "单元质量差（雅可比超限）",
     "该体存在退化单元：把该体尺寸减小 20~30%，或改用扫掠/六面体主导"),
    (("not be oriented correctly", "surfaces or surface boundaries"),
     "几何面朝向异常", "检查该体几何是否有翻转面/极小面；必要时用虚拟拓扑合并"),
    (("mesher failed to generate mesh",),
     "网格生成失败（尺寸或方法不当）",
     "先用该体单独尺寸调小；仍失败则改扫掠或 Automatic Thin"),
    (("surface meshing was successful", "tetrahedron meshing failed"),
     "面网格成功但体网格失败",
     "该体形状不适合四面体：改用扫掠（若为长构件）或加大去特征值"),
    (("target metrics", "problematic bodies"),
     "质量指标未达标", "放宽目标指标或减小该体尺寸重新划分"),
    (("minimum size",), "最小尺寸设置冲突",
     "最小尺寸必须 ≥ 去特征尺寸，否则网格静默失败"),
    (("defeature",), "去特征值相关", "去特征值过大可能删除重要特征；按体单独调整"),
    (("surface mesh is intersecting", "close to intersecting", "self intersecting", "self-intersecting"),
     "表面网格自交或零间隙贴合",
     "存在零厚度夹缝或极近贴合壁面，需先清理几何（单调网格尺寸通常无法绕过）"),
    (("a mesh could not be generated",),
     "体网格未能生成",
     "请优先排查上方具体体的表面自交/失败原因"),
    (("contact",), "接触相关", "检查接触面网格是否匹配"),
    (("zero", "degenerate"), "退化几何", "存在零厚度/退化面，需要清理几何"),
]


def _fmt_coord(c):
    if not c or len(c) < 3:
        return "未知坐标"
    return "(%.1f, %.1f, %.1f) mm" % (float(c[0]), float(c[1]), float(c[2]))


def _axis_label(n):
    if not n or len(n) < 3:
        return ""
    ax = [("X", abs(n[0]), n[0]), ("Y", abs(n[1]), n[1]), ("Z", abs(n[2]), n[2])]
    ax.sort(key=lambda x: -x[1])
    if ax[0][1] > 0.95:
        return "%s 方向（法向 %.0f, %.0f, %.0f）" % (ax[0][0], n[0], n[1], n[2])
    return "法向 (%.2f, %.2f, %.2f)" % (n[0], n[1], n[2])


def _stype_cn(st):
    m = {
        "GeoSurfacePlane": "平面",
        "GeoSurfaceCylinder": "圆柱面",
        "GeoSurfaceCone": "圆锥面",
        "GeoSurfaceTorus": "环面/弯头",
        "GeoSurfaceSphere": "球面",
        "GeoSurfaceBSpline": "样条曲面",
    }
    return m.get(st or "", st or "未知面")


def _build_deep_mesh_analysis(forensics):
    """基于 bridge_agent.op_mesh_error_forensics 返回的底层取证数据，
    合成详尽的工程根因分析、异常面明细表、修改意见以及可分享给 SpaceClaim 的 Markdown 清单。
    """
    items = forensics.get("messages") or []
    stage = forensics.get("stage") or "unknown"
    md = forensics.get("meshdata") or {}
    mesh_cfg = forensics.get("mesh") or {}
    inflations = forensics.get("inflation") or []
    overlaps = forensics.get("overlapping_pairs") or []
    blowups = forensics.get("dense_blowup_faces") or []
    slivers = forensics.get("sliver_faces") or []
    inspected = forensics.get("inspected_bodies") or []
    ns_sizes = forensics.get("ns_sizes") or {}
    ungrouped = int(forensics.get("ungrouped_count") or 0)

    total_elems = int(md.get("elem_count") or 0)
    total_nodes = int(md.get("node_count") or 0)
    ratio = float(md.get("ratio") or 0.0)
    etypes = md.get("sample_elem_types") or {}
    et_str = " / ".join("%s" % k for k in sorted(etypes.keys())) if etypes else "未知"

    # 1) 阶段结论
    if stage == "surface_only":
        stage_label = "停留在纯表面网格阶段（体网格未生成）"
        stage_detail = (
            "当前残留 %s 个纯表面单元（%s）与 %s 个节点（单元/节点比 %.2f），"
            "说明表面网格阶段出现自交或贴合冲突，未能进入内部体网格填充。"
            % ("{:,}".format(total_elems), et_str, "{:,}".format(total_nodes), ratio)
        )
    elif stage == "volume_partial":
        stage_label = "部分体网格已生成，但存在失败体/报错"
        stage_detail = (
            "当前已有 %s 个单元 / %s 个节点（单元类型：%s），但存在报错或未完成划分的几何体。"
            % ("{:,}".format(total_elems), "{:,}".format(total_nodes), et_str)
        )
    elif stage == "empty":
        stage_label = "尚未生成有效网格（0 单元）"
        stage_detail = "当前 MeshData 中无单元，网格在初始化或表面网格早期即中止。"
    else:
        stage_label = "体网格已生成"
        stage_detail = (
            "当前共 %s 个单元 / %s 个节点（单元类型：%s）。"
            % ("{:,}".format(total_elems), "{:,}".format(total_nodes), et_str)
        )

    stage_info = {
        "stage": stage,
        "label": stage_label,
        "detail": stage_detail,
        "elem_count": total_elems,
        "node_count": total_nodes,
        "ratio": ratio,
        "elem_types": etypes,
    }

    # 2) 传统消息归类（保持向后兼容）
    buckets = {}
    by_body = {}
    for it in items:
        text = (it.get("text") or "")
        low = text.lower()
        sev = (it.get("severity") or "")
        src = (it.get("source") or "")
        hit = None
        for keys, title, advice in _MESH_RULES:
            if any(k in low for k in keys):
                hit = (title, advice)
                break
        if hit is None:
            if sev.lower() == "error":
                hit = ("其他错误", "查看 Mechanical 消息原文定位")
            elif "warning" in sev.lower():
                hit = ("其他警告", "一般可忽略，注意观察质量指标")
            else:
                continue
        title, advice = hit
        b = buckets.setdefault(title, {"issue": title, "count": 0,
                                       "bodies": [], "advice": advice})
        b["count"] += 1
        if src and src not in b["bodies"] and len(b["bodies"]) < 20:
            b["bodies"].append(src)
        if src:
            by_body.setdefault(src, []).append(title)
    issues = sorted(buckets.values(), key=lambda x: -x["count"])

    body_advice = []
    for name, titles in by_body.items():
        uniq = []
        for t in titles:
            if t not in uniq:
                uniq.append(t)
        body_advice.append({"body": name, "issues": uniq[:4],
                            "action": _action_for(uniq)})
    body_advice.sort(key=lambda x: -len(x["issues"]))

    # 3) 深度根因推理（root_causes + culprit_table + spaceclaim_brief）
    root_causes = []
    culprit_table = []
    seen_culprit_ids = set()
    primary_face_ids = []
    sliver_face_ids = []

    overlap_face_set = set()
    # ---- 根因 A：零间隙 / 背靠背重合平面配对 ----
    if overlaps:
        for idx, opair in enumerate(overlaps[:5]):
            f1, f2 = opair["f1"], opair["f2"]
            overlap_face_set.add(f1)
            overlap_face_set.add(f2)
            for fid in (f1, f2):
                if fid not in primary_face_ids:
                    primary_face_ids.append(fid)
            ns1 = ",".join(opair.get("ns1") or [])
            ns2 = ",".join(opair.get("ns2") or [])
            c_txt = _fmt_coord(opair.get("centroid_mm"))
            gap = float(opair.get("normal_gap_mm") or 0.0)
            anti = bool(opair.get("anti_parallel"))
            comb = int(opair.get("combined_elems") or 0)
            share = float(opair.get("elem_share_pct") or 0.0)
            d_in = opair.get("est_dia_in_mm")
            d_out = opair.get("est_dia_out_mm")
            w_mm = opair.get("approx_width_mm")
            area1 = opair.get("area1_mm2")

            # 查找被连带牵连的相邻失控面
            adj_fids = set()
            for a in (opair.get("adj1") or []) + (opair.get("adj2") or []):
                adj_fids.add(a.get("fid"))
            ripple_faces = [bf for bf in blowups if (bf["id"] in adj_fids) and (bf["id"] not in (f1, f2))]

            ring_desc = ""
            if d_in and d_out:
                ring_desc = "（环形端面：内径约 Ø%.1f mm / 外径约 Ø%.1f mm，环宽约 %.2f mm，单面面积 %.2f mm²）" % (
                    d_in, d_out, w_mm or 0.0, area1 or 0.0
                )
            elif area1:
                ring_desc = "（单面面积 %.2f mm²，特征宽约 %.2f mm）" % (area1, w_mm or 0.0)

            ev = [
                "位置：%s，%s，体 `%s`（分组：`%s`）" % (
                    c_txt, _axis_label(opair.get("n1")), opair.get("body") or "",
                    ns1 if ns1 == ns2 else ("%s / %s" % (ns1, ns2))
                ),
                "重合面：面 %d 与面 %d %s，两面法向%s，法向间距仅 %.4f mm（质心距 %.4f mm）" % (
                    f1, f2, ring_desc,
                    "完全相反（背靠背贴死）" if anti else "近似平行极近",
                    gap, float(opair.get("centroid_dist_mm") or 0.0)
                ),
            ]
            if comb > 0:
                ev.append(
                    "划网失控铁证：仅这两张小面就被迫细分出 %s 个单元（面 %d: %s 个、均尺寸 %s mm；面 %d: %s 个、均尺寸 %s mm），单独吃掉全模型 %.1f%% 的网格！"
                    % (
                        "{:,}".format(comb), f1, "{:,}".format(int(opair.get("ec1") or 0)),
                        opair.get("avg_sz1_mm") if opair.get("avg_sz1_mm") is not None else "-",
                        f2, "{:,}".format(int(opair.get("ec2") or 0)),
                        opair.get("avg_sz2_mm") if opair.get("avg_sz2_mm") is not None else "-",
                        share,
                    )
                )
            if ripple_faces:
                rdesc = "、".join(
                    "面 %d（%s，%s 单元，均尺寸 %.2f mm）" % (
                        rf["id"], ",".join(rf.get("ns") or []),
                        "{:,}".format(int(rf.get("elem_count") or 0)),
                        float(rf.get("avg_elem_size_mm") or 0.0)
                    ) for rf in ripple_faces[:3]
                )
                ev.append("相邻连带加密：%s" % rdesc)

            is_critical = (gap < 0.05) or (comb >= 5000) or (share >= 5.0)
            root_causes.append({
                "severity": "critical" if is_critical else "warning",
                "tag": "头号直接元凶 · 必改" if (idx == 0 and is_critical) else "几何零间隙冲突",
                "category": "geometry_overlap",
                "title": "背靠背零间隙重合面导致表面网格自交（面 %d / 面 %d）" % (f1, f2),
                "evidence": ev,
                "why": (
                    "在 SpaceClaim 抽取流体域之前，此处相接的两个固体零件（如直管与弯头/接管）大概率仅端面相贴而未先 Combine 合并，"
                    "导致抽出的流体域在此被切出一条厚度接近 0 mm 的夹缝（两张法向相反的壁面死贴在一起）。"
                    "划网器为了避免两面三角形相交而被迫无限加密，最终仍触发自交报错；单靠在 Mechanical 调大/调小尺寸无法根治。"
                ),
                "fixes": [
                    "【推荐 · 方案 A（SpaceClaim 彻底修复）】回到原固体装配体，先用 Combine 将相接的管段/弯头/部件合并为完整连续固体，再重新 Volume Extract 抽取流体域，这两张重合端面会自动消失。",
                    "【快捷 · 方案 B（直接在流体域修补）】在 SpaceClaim 中定位到坐标 %s，选中这两张贴合的零间隙面，使用 Fill（填充）或修复缝隙消除该 0 mm 夹层，使壁面连续贯通。" % c_txt,
                    "修复后刷新到 Mechanical 重新划网，表面单元数会立刻回落至正常量级并顺利生成体网格。",
                ],
                "face_ids": [f1, f2],
                "centroid_mm": opair.get("centroid_mm"),
            })

            for fid, ns_l, area_v, ec_v, sz_v in [
                (f1, opair.get("ns1"), opair.get("area1_mm2"), opair.get("ec1"), opair.get("avg_sz1_mm")),
                (f2, opair.get("ns2"), opair.get("area2_mm2"), opair.get("ec2"), opair.get("avg_sz2_mm")),
            ]:
                if fid not in seen_culprit_ids:
                    seen_culprit_ids.add(fid)
                    culprit_table.append({
                        "id": fid,
                        "ns": ",".join(ns_l or []),
                        "stype": _stype_cn(opair.get("stype")),
                        "centroid": c_txt,
                        "area_mm2": area_v,
                        "elem_count": int(ec_v or 0),
                        "avg_size_mm": sz_v,
                        "tag": "零间隙重合面",
                    })

    # ---- 根因 B：其他独立异常密分面（排除已被重合面解释的）----
    extra_blowups = []
    for bf in blowups:
        fid = bf["id"]
        if fid in overlap_face_set:
            continue
        extra_blowups.append(bf)
        if fid not in seen_culprit_ids and len(culprit_table) < 12:
            seen_culprit_ids.add(fid)
            culprit_table.append({
                "id": fid,
                "ns": ",".join(bf.get("ns") or []),
                "stype": _stype_cn(bf.get("stype")),
                "centroid": _fmt_coord(bf.get("centroid_mm")),
                "area_mm2": bf.get("area_mm2"),
                "elem_count": int(bf.get("elem_count") or 0),
                "avg_size_mm": bf.get("avg_elem_size_mm"),
                "tag": "相邻连带加密" if any(a.get("fid") in overlap_face_set for a in (bf.get("adj") or [])) else "异常密分",
            })

    independent_blowups = [
        bf for bf in extra_blowups
        if not any(a.get("fid") in overlap_face_set for a in (bf.get("adj") or []))
    ]
    if independent_blowups:
        top_b = independent_blowups[:5]
        for bf in top_b:
            if bf["id"] not in primary_face_ids:
                primary_face_ids.append(bf["id"])
        ev = [
            "面 %d（%s，%s，坐标 %s）：生成 %s 个单元（占 %.1f%%），实际平均尺寸 %.2f mm%s" % (
                bf["id"], ",".join(bf.get("ns") or []), _stype_cn(bf.get("stype")),
                _fmt_coord(bf.get("centroid_mm")), "{:,}".format(int(bf.get("elem_count") or 0)),
                float(bf.get("elem_share_pct") or 0.0), float(bf.get("avg_elem_size_mm") or 0.0),
                ("，远小于组设定 %.1f mm" % bf["target_size_mm"]) if bf.get("target_size_mm") else ""
            ) for bf in top_b
        ]
        root_causes.append({
            "severity": "critical" if (not overlaps and stage in ("surface_only", "volume_partial")) else "warning",
            "tag": "局部异常密分",
            "category": "mesh_blowup",
            "title": "发现 %d 张局部网格异常密分面（尺寸远小于设定值）" % len(independent_blowups),
            "evidence": ev,
            "why": "局部小半径圆角/尖角/短边或过严的曲率法向角（Curvature Normal Angle）会迫使局部网格急剧加密，既拖慢划网也容易在窄隙处引发表面自交。",
            "fixes": [
                "检查这些坐标处是否有微小圆角、尖锐交线或极窄间隙，可在 SpaceClaim 用 Repair/Remove Rounds 简化；",
                "在 Mechanical 中适当调大全局 Minimum Size 或将局部曲率角由 12° 放宽至 18°。",
            ],
            "face_ids": [bf["id"] for bf in top_b],
        })

    # ---- 根因 C：极窄细条面 / 零面积面 ----
    sliver_list = []
    if slivers:
        active_slivers = [sl for sl in slivers if int(sl.get("elem_count") or 0) > 0]
        defeat_slivers = [sl for sl in slivers if int(sl.get("elem_count") or 0) == 0]
        for sl in slivers[:10]:
            sliver_face_ids.append(sl["id"])
            sliver_list.append({
                "id": sl["id"],
                "ns": ",".join(sl.get("ns") or []),
                "stype": _stype_cn(sl.get("stype")),
                "centroid": _fmt_coord(sl.get("centroid_mm")),
                "area_mm2": sl.get("area_mm2"),
                "approx_width_mm": sl.get("approx_width_mm"),
                "max_edge_mm": sl.get("max_edge_mm"),
                "est_dia_mm": sl.get("est_dia_mm"),
                "elem_count": int(sl.get("elem_count") or 0),
                "defeatured": bool(sl.get("defeatured")),
            })
        ev = []
        for sl in slivers[:6]:
            dia_s = ("（约 Ø%.1f mm）" % sl["est_dia_mm"]) if sl.get("est_dia_mm") else ""
            st_s = "已生成 %d 单元（易引发极差 Skewness）" % sl["elem_count"] if sl["elem_count"] > 0 else "本次已被去特征抑制（0 单元）"
            ev.append(
                "面 %d（%s，%s，坐标 %s）：面积 %.4f mm²，估计宽度 %.5f mm，边长 %.1f mm%s — %s" % (
                    sl["id"], ",".join(sl.get("ns") or []), _stype_cn(sl.get("stype")),
                    _fmt_coord(sl.get("centroid_mm")), float(sl.get("area_mm2") or 0.0),
                    float(sl.get("approx_width_mm") or 0.0), float(sl.get("max_edge_mm") or 0.0),
                    dia_s, st_s
                )
            )
        root_causes.append({
            "severity": "warning" if active_slivers else "info",
            "tag": "活跃细条面 · 需清理" if active_slivers else "次要几何瑕疵 · 建议顺手清理",
            "category": "sliver_faces",
            "title": "检出 %d 处零面积/极窄细条面（其中 %d 处已参与划网，%d 处被去特征抑制）" % (
                len(slivers), len(active_slivers), len(defeat_slivers)
            ),
            "evidence": ev,
            "why": (
                "宽度在微米级或面积接近 0 mm² 的细条锥面/台阶面通常源于建模布尔残留或微小错位；"
                + ("当前已有细条面实际生成单元，极易导致体网格 Skewness 超标或自交。"
                   if active_slivers else
                   "本次虽被 Defeature Size 抑制，未直接引发报错，但修几何时顺手清除可显著提升体网格 Skewness 与正交性。")
            ),
            "fixes": [
                "在 SpaceClaim 的 Repair 页签运行 Extra Edges / Small Faces / Merge Faces，将这些极窄细条面与相邻大面合并。",
            ],
            "face_ids": [sl["id"] for sl in slivers[:10]],
        })

    # ---- 根因 D：参数/膨胀层/分组提示 ----
    cfg_hints = []
    if ungrouped > 0 and ns_sizes:
        cfg_hints.append("模型中有 %d 张面未归入任何 Named Selection 分组（将沿用全局尺寸），如涉及接口/关键壁面可在 SpaceClaim 补入对应组。" % ungrouped)
    for inf in inflations:
        if str(inf.get("Suppressed", "")).lower() == "true":
            continue
        tr = inf.get("TransitionRatio")
        if tr is not None and str(tr).strip() in ("0", "0.0"):
            cfg_hints.append("膨胀层 `%s`（边界 `%s`，%s 层）当前读到 TransitionRatio = 0，若后续边界层生成异常建议核对过渡比（Smooth Transition 默认 0.272）或改为 First Layer Thickness。" % (
                inf.get("name"), inf.get("boundary_name") or "-", inf.get("MaximumLayers") or "-"
            ))
    if cfg_hints:
        root_causes.append({
            "severity": "info",
            "tag": "设置核对提示",
            "category": "mesh_settings",
            "title": "网格控制项与分组核对建议",
            "evidence": cfg_hints,
            "why": "参数与分组覆盖完整度会影响后续体网格边界层与局部质量验收。",
            "fixes": ["修复主几何缺陷并成功出体网格后，再按实际质量验收结果微调上述参数即可。"],
            "face_ids": [],
        })

    # ---- 4) 生成可直接复制给 SpaceClaim 的 Markdown 修复清单 ----
    body_names = ", ".join(b.get("name") or "" for b in inspected if b.get("name")) or "当前模型"
    err_texts = [m.get("text") for m in items if "error" in (m.get("severity") or "").lower()]
    sc_lines = [
        "【来自 ANSYS Mechanical 划网排查的几何修复需求（模型：%s）】" % body_names,
        "",
    ]
    if err_texts:
        sc_lines.append("当前在 Mechanical 中生成网格失败，报错：")
        for et in err_texts[:2]:
            sc_lines.append("`%s`" % et)
        sc_lines.append("")
    sc_lines.append("阶段状态：%s（%s）" % (stage_label, stage_detail))
    sc_lines.append("")

    sec_no = 1
    if overlaps:
        sc_lines.append("### %d. 必改项（导致划网失败的直接元凶）：零厚度重合面 / 贴合夹缝" % sec_no)
        sec_no += 1
        for k, opair in enumerate(overlaps[:5], 1):
            c_txt = _fmt_coord(opair.get("centroid_mm"))
            d_in = opair.get("est_dia_in_mm")
            d_out = opair.get("est_dia_out_mm")
            w_mm = opair.get("approx_width_mm")
            dim_s = (
                "圆环平面，内径约 `Ø%.1f mm`、外径约 `Ø%.1f mm`、壁厚约 `%.2f mm`、单面面积 `%.2f mm²`"
                % (d_in, d_out, w_mm or 0.0, opair.get("area1_mm2") or 0.0)
                if (d_in and d_out) else
                "平面，单面面积 `%.2f mm²`、特征宽约 `%.2f mm`" % (opair.get("area1_mm2") or 0.0, w_mm or 0.0)
            )
            sc_lines.append("- **问题位置 #%d**：`%s`（%s，所属分组 `%s`）" % (
                k, c_txt, _axis_label(opair.get("n1")), ",".join(opair.get("ns1") or [])
            ))
            sc_lines.append("  - **特征尺寸**：%s" % dim_s)
            sc_lines.append("  - **问题现象**：此处存在两张完全重合、法向%s、间距 `%.4f mm` 的平面；Mechanical 划网时仅这两张小面就被迫细分出 `%s` 个单元（占全模型 `%.1f%%`）并发生表面自交。" % (
                "相反" if opair.get("anti_parallel") else "平行",
                float(opair.get("normal_gap_mm") or 0.0),
                "{:,}".format(int(opair.get("combined_elems") or 0)),
                float(opair.get("elem_share_pct") or 0.0),
            ))
        sc_lines.append("- **修复方式（二选一，推荐方案 A）**：")
        sc_lines.append("  - **方案 A（推荐）**：回到原固体装配体，先用 `Combine` 将该处相接的管段/弯头/部件合并成连续固体，再重新 `Volume Extract` 抽取流体域。")
        sc_lines.append("  - **方案 B**：直接在当前流体域定位上述坐标，用 `Fill` / 修复缝隙消除这两张贴合的零间隙面，使壁面连续贯通。")
        sc_lines.append("")

    if slivers:
        sc_lines.append("### %d. 建议一并清理的 %d 处极窄细条面（Sliver Faces）" % (sec_no, len(slivers)))
        sec_no += 1
        sc_lines.append("建议在 SpaceClaim 用 `Repair → Extra Edges / Small Faces / Merge Faces` 顺手清理以下位置：")
        for k, sl in enumerate(slivers[:8], 1):
            dia_s = ("（约 `Ø%.1f mm`）" % sl["est_dia_mm"]) if sl.get("est_dia_mm") else ""
            sc_lines.append("%d. 坐标约 `%s`（分组 `%s`）：%s，边长 `%.1f mm`%s，面积 `%.4f mm²`，宽度 `%.5f mm`" % (
                k, _fmt_coord(sl.get("centroid_mm")), ",".join(sl.get("ns") or []),
                _stype_cn(sl.get("stype")), float(sl.get("max_edge_mm") or 0.0), dia_s,
                float(sl.get("area_mm2") or 0.0), float(sl.get("approx_width_mm") or 0.0)
            ))
        sc_lines.append("")

    if (not overlaps) and independent_blowups:
        sc_lines.append("### %d. 局部异常密分区域（建议检查小圆角/窄隙）" % sec_no)
        sec_no += 1
        for k, bf in enumerate(independent_blowups[:5], 1):
            sc_lines.append("%d. 坐标约 `%s`（分组 `%s`，%s）：生成 `%s` 个单元，实际均尺寸 `%.2f mm`" % (
                k, _fmt_coord(bf.get("centroid_mm")), ",".join(bf.get("ns") or []),
                _stype_cn(bf.get("stype")), "{:,}".format(int(bf.get("elem_count") or 0)),
                float(bf.get("avg_elem_size_mm") or 0.0)
            ))
        sc_lines.append("")

    sc_lines.append("### %d. 导出前核对要求" % sec_no)
    if ns_sizes:
        sc_lines.append("- 保留现有 Groups（Named Selections）：%s。" % "、".join("`%s`" % k for k in sorted(ns_sizes.keys())))
    sc_lines.append("- 运行 `Check Geometry` 无报错；确认上述坐标处不再存在 0 mm 贴合双层平面，且无面积 `< 1 mm²` 的极窄细条面。")
    spaceclaim_brief = "\n".join(sc_lines)

    # ---- 5) 顶部一句话总结 ----
    errs = sum(1 for i in items if "error" in (i.get("severity") or "").lower())
    warns = sum(1 for i in items if "warning" in (i.get("severity") or "").lower())
    sum_parts = []
    if errs or warns:
        sum_parts.append("共 %d 条报错、%d 条警告；%s。" % (errs, warns, stage_label))
    else:
        sum_parts.append("当前无报错消息；%s。" % stage_label)
    if overlaps:
        op0 = overlaps[0]
        sum_parts.append("已精准定位直接元凶：%s 处存在零间隙背靠背重合面（面 %d / 面 %d，间距 %.4f mm，占全模型 %.1f%% 单元），需在 SpaceClaim 合并消除。" % (
            _fmt_coord(op0.get("centroid_mm")), op0["f1"], op0["f2"],
            float(op0.get("normal_gap_mm") or 0.0), float(op0.get("elem_share_pct") or 0.0)
        ))
    elif independent_blowups:
        bf0 = independent_blowups[0]
        sum_parts.append("检出局部异常密分面（面 %d，均尺寸 %.2f mm，%s 单元），建议检查对应位置小特征或放宽曲率角。" % (
            bf0["id"], float(bf0.get("avg_elem_size_mm") or 0.0), "{:,}".format(int(bf0.get("elem_count") or 0))
        ))
    elif slivers:
        sum_parts.append("未见重合面，但检出 %d 处极窄细条面，建议在 SpaceClaim 清理。" % len(slivers))
    elif issues:
        sum_parts.append("主要问题：「%s」。" % issues[0]["issue"])

    return {
        "ok": True,
        "deep": True,
        "elapsed_s": forensics.get("elapsed_s"),
        "messages": items[:60],
        "total": len(items),
        "raw_total": forensics.get("raw_total"),
        "skipped_old": forensics.get("skipped_old"),
        "used_all_messages": bool(forensics.get("used_all_messages")),
        "stage_info": stage_info,
        "mesh": mesh_cfg,
        "inspected_bodies": inspected,
        "root_causes": root_causes,
        "culprit_table": culprit_table,
        "sliver_list": sliver_list,
        "highlight_face_ids": primary_face_ids,
        "sliver_face_ids": sliver_face_ids,
        "spaceclaim_brief": spaceclaim_brief,
        "issues": issues,
        "bodies": body_advice[:20],
        "summary": " ".join(sum_parts),
    }


def analyze_mesh_messages(deep=True):
    """生成网格后或点「深度分析」：读取全部报错消息 + 深度几何/网格取证 + 给出具体修改意见"""
    if deep:
        fres = call_bridge("mesh_error_forensics", {"include_all_messages": True}, timeout=90)
        if fres.get("ok"):
            return _build_deep_mesh_analysis(fres)
        # 若旧版代理不支持 mesh_error_forensics，自动退回基础消息分析
        err_s = str(fres.get("error") or "")
        if "未知命令" not in err_s:
            # 非旧版本问题但出错时，仍尝试退回基础消息分析
            pass

    msg = call_bridge("mesh_messages", {"since": 0}, timeout=120)
    if not msg.get("ok"):
        return {"ok": False, "error": msg.get("error") or "读不到消息"}
    items = msg.get("items") or []

    buckets = {}
    by_body = {}
    for it in items:
        text = (it.get("text") or "")
        low = text.lower()
        sev = (it.get("severity") or "")
        src = (it.get("source") or "")
        hit = None
        for keys, title, advice in _MESH_RULES:
            if any(k in low for k in keys):
                hit = (title, advice)
                break
        if hit is None:
            if sev.lower() == "error":
                hit = ("其他错误", "查看 Mechanicl 消息原文定位")
            elif "warning" in sev.lower():
                hit = ("其他警告", "一般可忽略，注意观察质量指标")
            else:
                continue
        title, advice = hit
        b = buckets.setdefault(title, {"issue": title, "count": 0,
                                       "bodies": [], "advice": advice})
        b["count"] += 1
        if src and src not in b["bodies"] and len(b["bodies"]) < 20:
            b["bodies"].append(src)
        if src:
            by_body.setdefault(src, []).append(title)

    issues = sorted(buckets.values(), key=lambda x: -x["count"])

    # 每个体的主要问题 + 建议动作
    body_advice = []
    for name, titles in by_body.items():
        uniq = []
        for t in titles:
            if t not in uniq:
                uniq.append(t)
        body_advice.append({"body": name, "issues": uniq[:4],
                            "action": _action_for(uniq)})
    body_advice.sort(key=lambda x: -len(x["issues"]))

    # 总体结论
    summary = []
    if not issues:
        if not items:
            summary.append("本次运行没有产生新的报错或警告。")
        else:
            summary.append("本次运行只有提示类消息，没有报错或警告。")
    else:
        errs = sum(1 for i in items if "error" in (i.get("severity") or "").lower())
        warns = sum(1 for i in items if "warning" in (i.get("severity") or "").lower())
        summary.append("本次运行共 %d 条新消息：错误 %d 条、警告 %d 条。"
                       % (len(items), errs, warns))
        if body_advice:
            summary.append("涉及 %d 个体，主要是「%s」。"
                           % (len(body_advice), issues[0]["issue"]))

    return {"ok": True, "messages": items[:60], "total": len(items),
            "since": msg.get("since"), "since_source": msg.get("since_source"),
            "raw_total": msg.get("raw_total"), "skipped_old": msg.get("skipped_old"),
            "issues": issues, "bodies": body_advice[:20],
            "summary": " ".join(summary)}


def _action_for(titles):
    """按问题组合给出下一步动作"""
    t = " ".join(titles)
    if "网格生成失败" in t or "体网格失败" in t:
        return "先减半尺寸单划；不行改扫掠"
    if "单元质量差" in t:
        return "减小 20~30% 尺寸或开扫掠"
    if "朝向异常" in t or "自相交" in t or "自交" in t:
        return "在 SpaceClaim 合并消除零间隙重合面 / 清理细条面"
    if "质量指标未达标" in t:
        return "放宽指标或减小尺寸"
    if "最小尺寸" in t:
        return "提高最小尺寸或降低去特征值"
    return "查看消息原文"


MECH_CONNECT_CMD = (
    'import os;os.environ["MESHKIT_ROOT"]=r"%s";'
    'execfile(r"%s")'
) % (ROOT, os.path.join(APP_DIR, "bridge_agent.py").replace("\\", "/"))


_PROCS_CACHE = {"ts": 0, "data": []}


def _list_mech_procs(ttl=60.0):
    """所有正在运行的 AnsysWBU 进程 + 其 Workbench 父进程里的工程路径（带缓存）"""
    now = time.time()
    if _PROCS_CACHE["data"] and now - _PROCS_CACHE["ts"] < ttl:
        return list(_PROCS_CACHE["data"])
    try:
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='AnsysWBU.exe'\" | "
              "ForEach-Object { $p=$_; $q=Get-CimInstance Win32_Process "
              "-Filter \"ProcessId=$($p.ParentProcessId)\" -ErrorAction SilentlyContinue; "
              "\"$($p.ProcessId)|$($q.CommandLine)\" }")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=30, creationflags=0x08000000)
        text = (r.stdout or b"").decode("mbcs", "ignore")
    except Exception:
        return []
    out = []
    for line in text.splitlines():
        if "|" not in line:
            continue
        pid_s, cmd = line.split("|", 1)
        pid_s = pid_s.strip()
        if not pid_s.isdigit():
            continue
        proj = None
        m = cmd.find(".wbpj")
        if m > 0:
            start = cmd.rfind('"', 0, m)
            proj = cmd[start + 1:m + 5] if start >= 0 else None
            if proj:
                proj = os.path.basename(proj)[:-5]
        out.append({"pid": int(pid_s), "project": proj})
    _PROCS_CACHE["ts"] = time.time()
    _PROCS_CACHE["data"] = list(out)
    return out


def _prefetch_procs():
    try:
        _list_mech_procs(ttl=0)
    except Exception:
        pass


try:
    import threading as _th
    _th.Thread(target=_prefetch_procs, daemon=True).start()
except Exception:
    pass


def instances_list():
    """所有 Mechanical 实例（含未连接）+ 连接状态"""
    raw = _agents_raw() if "_agents_raw" in globals() else []
    reg = {}
    for a in raw:
        pid = a.get("pid")
        try:
            pid = int(pid)
        except Exception:
            continue
        if _pid_alive(pid):
            reg[pid] = a
    tgt = target_pid()
    out = []
    for proc in _list_mech_procs():
        pid = proc["pid"]
        a = reg.get(pid)
        out.append({
            "pid": pid,
            "project": proc.get("project") or (a or {}).get("project"),
            "connected": bool(a),
            "version": (a or {}).get("version"),
            "busy": bool((a or {}).get("busy")),
            "target": (pid == tgt),
        })
    alive_pids = set(x["pid"] for x in out)
    if out and tgt not in alive_pids:
        # 选中的实例已关闭：切到第一个（优先已连接）
        pick = next((x["pid"] for x in out if x["connected"]), out[0]["pid"])
        try:
            cfg = load_config()
            cfg["target_pid"] = pick
            save_config(cfg)
            tgt = pick
            for x in out:
                x["target"] = (x["pid"] == pick)
        except Exception:
            pass
    out.sort(key=lambda x: (not x["connected"], x["pid"]))
    _fg = _foreground_mech_pid()
    for x in out:
        x["foreground"] = (x["pid"] == _fg)
        try:
            x["screen"] = window_screen(x["pid"]).get("monitor")
        except Exception:
            x["screen"] = None
        if x.get("connected"):
            try:
                x.update(instance_summary(x["pid"]))
            except Exception:
                pass
    return {"ok": True, "instances": out,
            "connected_count": sum(1 for x in out if x["connected"]),
            "target": tgt, "foreground": _fg,
            "connect_cmd": MECH_CONNECT_CMD}


def _scripting_pane_open(pid):
    """UIA 检查该窗口是否已有 Scripting 面板（ACTConsole）"""
    try:
        ps = (
            "Add-Type -AssemblyName UIAutomationClient;"
            "Add-Type -AssemblyName UIAutomationTypes;"
            "$AE=[System.Windows.Automation.AutomationElement];"
            "$root=$AE::RootElement;"
            "$all=$root.FindAll([System.Windows.Automation.TreeScope]::Children,"
            "[System.Windows.Automation.Condition]::TrueCondition);"
            "foreach($w in $all){ if($w.Current.ProcessId -eq %d){"
            " $kids=$w.FindAll([System.Windows.Automation.TreeScope]::Descendants,"
            "[System.Windows.Automation.Condition]::TrueCondition);"
            " $hit=0;"
            " foreach($k in $kids){ if($k.Current.Name -match 'ACTConsole|Mechanical Scripting'){$hit++} };"
            " if($hit -gt 0){'yes'}else{'no'}; break } }"
        ) % int(pid)
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=25, creationflags=0x08000000)
        out = (r.stdout or b"").decode("mbcs", "ignore").strip().lower()
        return "yes" in out
    except Exception:
        return False


SCRIPT_STATE = os.path.join(os.environ.get("APPDATA", ""),
                            r"Ansys\v221\ACT\preferences",
                            "ScriptStateMechanical_NewScripting.json")

CONNECT_CODE = MECH_CONNECT_CMD if "MECH_CONNECT_CMD" in globals() else (
    'import os;os.environ["MESHKIT_ROOT"]=r"%s";execfile(r"%s")'
    % (ROOT, os.path.join(APP_DIR, "bridge_agent.py").replace("\\", "/"))
)


def _ensure_script_state():
    """把加载命令写进 Mechanical 的 Scripting 脚本状态文件
       这样新开的 Mechanical 打开 Scripting 时编辑器里就有这条命令
    """
    try:
        if not os.path.isfile(SCRIPT_STATE):
            return False
        with open(SCRIPT_STATE, "r", encoding="utf-8") as f:
            data = json.load(f)
        user = data.setdefault("User", {})
        # 找到任意一个已有条目，或新建
        key = None
        for k, v in user.items():
            if isinstance(v, dict):
                key = k
                break
        if key is None:
            key = "New Script  1"
            user[key] = {"Name": key, "Code": "", "Description": "",
                         "FilePath": "", "Edited": False,
                         "BreakPoints": [], "OnDisk": False}
        item = user[key]
        cmd = globals().get("MECH_CONNECT_CMD") or CONNECT_CODE
        code = (item.get("Code") or "").strip()
        if "bridge_agent" in code and "MESHKIT_ROOT" in code:
            return True
        item["Code"] = cmd
        item["Edited"] = False
        with open(SCRIPT_STATE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return True
    except Exception:
        return False


def _scripting_pane_rect(pid):
    """UIA 取 Scripting 面板矩形（物理像素）"""
    try:
        ps = (
            "Add-Type -AssemblyName UIAutomationClient;"
            "Add-Type -AssemblyName UIAutomationTypes;"
            "$AE=[System.Windows.Automation.AutomationElement];"
            "$root=$AE::RootElement;"
            "$all=$root.FindAll([System.Windows.Automation.TreeScope]::Children,"
            "[System.Windows.Automation.Condition]::TrueCondition);"
            "foreach($w in $all){ if($w.Current.ProcessId -eq %d){"
            " $kids=$w.FindAll([System.Windows.Automation.TreeScope]::Descendants,"
            "[System.Windows.Automation.Condition]::TrueCondition);"
            " foreach($k in $kids){ if($k.Current.Name -match 'Mechanical Scripting'){"
            "  $r=$k.Current.BoundingRectangle;"
            "  Write-Output ('R|' + [int]$r.X + '|' + [int]$r.Y + '|' + [int]$r.Width + '|' + [int]$r.Height);"
            "  break } } } }"
        ) % int(pid)
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=25, creationflags=0x08000000)
        out = (r.stdout or b"").decode("mbcs", "ignore")
        for line in out.splitlines():
            if line.startswith("R|"):
                parts = line.split("|")
                return tuple(int(x) for x in parts[1:5])
    except Exception:
        pass
    return None


MUTATING_OPS = {
    "apply", "mesh", "group_geometry", "ungroup_folders", "rename_bodies",
    "fix_body", "fix_failed", "quality_run", "set_local_defeature",
    "save_project", "op_apply", "regroup", "apply_ns_refinement",
    "modify_contacts",
}


_INST_CACHE = {}


def call_bridge_pid(pid, op, payload=None, timeout=30):
    """直接向指定 pid 的代理下命令（不改当前目标）
       与 call_bridge 共用同一把按实例锁，避免两条命令抢同一个 cmd_<pid>.json
    """
    pid = int(pid)
    os.makedirs(IPC_DIR, exist_ok=True)
    _lk = _pid_lock(pid)
    if not _lk.acquire(timeout=min(timeout, 15)):
        return {"ok": False, "busy": True, "error": "该实例正在忙"}
    try:
        return _call_bridge_pid_locked(pid, op, payload, timeout)
    finally:
        try:
            _lk.release()
        except Exception:
            pass


def _repair_ipy_mojibake(obj):
    """无损还原 IronPython 2.7 在带 BOM 脚本中把 UTF-8 字面量按 Latin-1 解析产生的双重编码乱码"""
    if isinstance(obj, str):
        if obj and any(ord(c) >= 128 for c in obj):
            if all(ord(c) < 256 for c in obj):
                try:
                    fixed = obj.encode("latin1").decode("utf-8")
                    if fixed != obj:
                        return fixed
                except Exception:
                    pass
            else:
                out = []
                buf = []
                for ch in obj:
                    if ord(ch) < 256:
                        buf.append(ch)
                    else:
                        if buf:
                            seg = "".join(buf)
                            if any(ord(c) >= 128 for c in seg):
                                try:
                                    seg = seg.encode("latin1").decode("utf-8")
                                except Exception:
                                    pass
                            out.append(seg)
                            buf = []
                        out.append(ch)
                if buf:
                    seg = "".join(buf)
                    if any(ord(c) >= 128 for c in seg):
                        try:
                            seg = seg.encode("latin1").decode("utf-8")
                        except Exception:
                            pass
                    out.append(seg)
                return "".join(out)
        return obj
    if isinstance(obj, list):
        return [_repair_ipy_mojibake(x) for x in obj]
    if isinstance(obj, dict):
        return {(_repair_ipy_mojibake(k) if isinstance(k, str) else k): _repair_ipy_mojibake(v) for k, v in obj.items()}
    return obj


def _call_bridge_pid_locked(pid, op, payload=None, timeout=30):
    seq = uuid.uuid4().hex[:12]
    cmd_path = os.path.join(IPC_DIR, "cmd_%d.json" % pid)
    res_path = os.path.join(IPC_DIR, "result_%d.json" % pid)
    try:
        if os.path.isfile(res_path):
            os.remove(res_path)
    except Exception:
        pass
    try:
        with open(cmd_path, "w", encoding="utf-8") as f:
            json.dump({"seq": seq, "op": op, "payload": payload or {}}, f)
    except Exception as e:
        return {"ok": False, "error": "写命令失败: %s" % str(e)[:80]}
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.25)
        try:
            with open(res_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if data.get("seq") == seq:
            return _repair_ipy_mojibake(data)
    return {"ok": False, "error": "超时（%ds 无回应）" % timeout}


_INST_BUSY = {}


def _refresh_summary(pid):
    """后台线程：真正去问 Mechanical"""
    pid = int(pid)
    try:
        info = {"bodies": None, "groups": None, "ungrouped": None}
        lb = call_bridge_pid(pid, "list_bodies", {}, timeout=20)
        if lb.get("ok"):
            info["bodies"] = len(lb.get("bodies") or [])
        gg = call_bridge_pid(pid, "geom_groups", {}, timeout=20)
        if gg.get("ok"):
            info["groups"] = len(gg.get("groups") or [])
            info["ungrouped"] = len(gg.get("ungrouped") or [])
        if info["bodies"] is not None or info["groups"] is not None:
            _INST_CACHE[pid] = (time.time(), info)
    except Exception:
        pass
    finally:
        _INST_BUSY[pid] = False


def instance_summary(pid, ttl=30):
    """立即返回缓存；缓存过期则后台刷新（不阻塞页面）"""
    pid = int(pid)
    now = time.time()
    c = _INST_CACHE.get(pid)
    if c and now - c[0] < ttl:
        return c[1]
    if not _INST_BUSY.get(pid):
        _INST_BUSY[pid] = True
        try:
            import threading
            threading.Thread(target=_refresh_summary, args=(pid,),
                             daemon=True).start()
        except Exception:
            _INST_BUSY[pid] = False
    if c:
        return c[1]
    return {"bodies": None, "groups": None, "ungrouped": None}


def _monitors():
    """所有显示器矩形：[{index,x,y,w,h,primary}]（物理像素）"""
    out = []
    try:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT),
                        ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]

        proc = ctypes.WINFUNCTYPE(ctypes.c_int, wt.HMONITOR, wt.HDC,
                                  ctypes.POINTER(wt.RECT), wt.LPARAM)

        def cb(hmon, hdc, lprc, lp):
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcMonitor
                out.append({"x": r.left, "y": r.top,
                            "w": r.right - r.left, "h": r.bottom - r.top,
                            "primary": bool(mi.dwFlags & 1)})
            return 1

        user32.EnumDisplayMonitors(0, 0, proc(cb), 0)
    except Exception:
        pass
    # 先主屏，再按 x 排副屏
    out.sort(key=lambda m: (0 if m.get("primary") else 1, m["x"]))
    for i, m in enumerate(out):
        m["index"] = i + 1
        m["label"] = "主屏" if m.get("primary") else ("副屏%d" % i)
    return out


def _window_rect(pid):
    try:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32
        res = []

        class RECT(ctypes.Structure):
            _fields_ = [("L", ctypes.c_long), ("T", ctypes.c_long),
                        ("R", ctypes.c_long), ("B", ctypes.c_long)]

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
        def cb(h, l):
            p = wt.DWORD()
            user32.GetWindowThreadProcessId(h, ctypes.byref(p))
            if p.value == int(pid) and user32.IsWindowVisible(h):
                r = RECT()
                user32.GetWindowRect(h, ctypes.byref(r))
                if r.R - r.L > 600 and r.B - r.T > 400:
                    res.append((r.L, r.T, r.R - r.L, r.B - r.T))
            return True

        user32.EnumWindows(cb, 0)
        if not res:
            return None
        return max(res, key=lambda x: x[2] * x[3])
    except Exception:
        return None


def window_screen(pid):
    """目标窗口在哪块屏幕：{monitor:{...}, rect:[x,y,w,h], offscreen:bool}"""
    rect = _window_rect(pid)
    mons = _monitors()
    if not rect:
        return {"monitor": None, "rect": None, "offscreen": False,
                "monitors": mons}
    x, y, w, h = rect
    cx, cy = x + w // 2, y + h // 2
    hit = None
    for m in mons:
        if m["x"] <= cx < m["x"] + m["w"] and m["y"] <= cy < m["y"] + m["h"]:
            hit = m
            break
    return {"monitor": hit, "rect": list(rect),
            "offscreen": hit is None, "monitors": mons}


def _ensure_window_visible(pid):
    """窗口整块在屏幕外（例如副屏被拔掉）时，挪回主屏"""
    info = window_screen(pid)
    if not info.get("offscreen"):
        return False
    mons = info.get("monitors") or []
    prim = next((m for m in mons if m.get("primary")), mons[0] if mons else None)
    rect = info.get("rect")
    if not prim or not rect:
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32
        res = []

        class RECT(ctypes.Structure):
            _fields_ = [("L", ctypes.c_long), ("T", ctypes.c_long),
                        ("R", ctypes.c_long), ("B", ctypes.c_long)]

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
        def cb(h, l):
            p = wt.DWORD()
            user32.GetWindowThreadProcessId(h, ctypes.byref(p))
            if p.value == int(pid) and user32.IsWindowVisible(h):
                r = RECT()
                user32.GetWindowRect(h, ctypes.byref(r))
                if r.R - r.L > 600 and r.B - r.T > 400:
                    res.append(h)
            return True

        user32.EnumWindows(cb, 0)
        if not res:
            return False
        user32.SetWindowPos(res[0], 0, prim["x"] + 40, prim["y"] + 40,
                            0, 0, 0x0001 | 0x0004 | 0x0010)
        time.sleep(0.3)
        return True
    except Exception:
        return False


def _foreground_mech_pid():
    """当前前台窗口如果是 Mechanical 进程，返回其 pid，否则 None
       （按进程判定，未注册代理的 Mechanical 也算）
    """
    try:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32
        h = user32.GetForegroundWindow()
        if not h:
            return None
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        p = int(pid.value)
        # 先看已注册代理
        for a in _agents_raw():
            if int(a.get("pid") or 0) == p:
                return p
        # 再看所有 Mechanical 进程（覆盖未注册代理的窗口）
        try:
            for item in _list_mech_procs():
                if int(item.get("pid") or 0) == p:
                    return p
        except Exception:
            pass
        return None
    except Exception:
        return None


def ensure_target_front(strict=True):
    """确保目标实例可用（现代架构通过 PID 专属 IPC 通信，不再依赖前台抢焦点）
       返回 dict: {ok, switched, front_before, front_after}
    """
    tgt = target_pid()
    if not tgt:
        return {"ok": False, "switched": False, "front_before": None,
                "front_after": None, "error": "没有可用的目标实例"}
    front = _foreground_mech_pid()
    if front == tgt:
        return {"ok": True, "switched": False, "front_before": front,
                "front_after": front}
    # 浏览器或其它非 Mechanical 窗口在前台时，IPC 仍精确投递到 cmd_<tgt>.json，绝不拦截
    if front is None:
        return {"ok": True, "switched": False, "front_before": None,
                "front_after": None}
    # 仅当另一个 Mechanical 实例在前台时尝试切到目标实例（失败也不阻断 PID 精准 IPC）
    switched = False
    try:
        if bool(_activate_window(int(tgt))):
            switched = True
    except Exception:
        pass
    time.sleep(0.2)
    after = _foreground_mech_pid()
    return {"ok": True, "switched": switched, "front_before": front,
            "front_after": after}


_CACHE = {}
_CACHE_BUSY = {}


def cache_get(key, ttl, producer, block=False):
    """缓存读取；过期则后台刷新，先返回旧值；没有旧值时返回 loading"""
    now = time.time()
    hit = _CACHE.get(key)

    def _tag(data, refreshing=False):
        if isinstance(data, dict):
            data = dict(data)
            if hit:
                data["cached"] = True
                data["cache_age"] = round(now - hit[0], 1)
            if refreshing:
                data["refreshing"] = True
        return data

    if hit and now - hit[0] < ttl:
        return _tag(hit[1])

    def _spawn():
        _CACHE_BUSY[key] = True

        def _bg():
            try:
                val = producer()
                if isinstance(val, dict) and val.get("ok"):
                    _CACHE[key] = (time.time(), val)
            except Exception:
                pass
            finally:
                _CACHE_BUSY[key] = False

        try:
            import threading
            threading.Thread(target=_bg, daemon=True).start()
        except Exception:
            _CACHE_BUSY[key] = False

    if hit:
        if not _CACHE_BUSY.get(key):
            _spawn()
        return _tag(hit[1], refreshing=True)

    if not block:
        if not _CACHE_BUSY.get(key):
            _spawn()
        return {"ok": False, "loading": True,
                "error": "首次读取中（Mechanical 较慢），几秒后自动刷新"}

    val = producer()
    if isinstance(val, dict) and val.get("ok"):
        # 控制项还没读到 -> 不缓存，否则"全灰"会停留 60 秒
        if not (isinstance(val, dict) and val.get("_ctrl_known") is False):
            _CACHE[key] = (time.time(), val)
    return val


def cache_invalidate(prefix=""):
    for k in list(_CACHE.keys()):
        if not prefix or str(k).startswith(str(prefix)):
            _CACHE.pop(k, None)
    if not prefix:
        _CTRL_CACHE.clear()
    if not prefix:
        _CTRL_CACHE.clear()


def _warm_categories():
    """同步重建类别缓存（改动标记后调用，保证页面下一次读到新结果）"""
    try:
        tp = target_pid()
        val = categories_from_recognition(fast=True)
        if isinstance(val, dict) and val.get("ok"):
            _CACHE[("categories", tp)] = (time.time(), val)
        return True
    except Exception:
        return False


def _warm_cache():
    """后台预热：连上就先把重的数据算好"""
    try:
        _tp = target_pid()
        if not _tp:
            return
        for key, ttl, fn in (
            (("status", _tp), 30, lambda: call_bridge("status", timeout=180)),
            (("categories", _tp), 60,
             lambda: categories_from_recognition(fast=True)),
            (("body_counts", _tp), 90, lambda: call_bridge("body_counts", timeout=180)),
        ):
            try:
                if key not in _CACHE:
                    val = fn()
                    if isinstance(val, dict) and val.get("ok"):
                        _CACHE[key] = (time.time(), val)
            except Exception:
                pass
    except Exception:
        pass


_CTRL_CACHE = {}
_CTRL_BUSY = {}


def ctrl_names_cached(pid=None, ttl=300, wait=False):
    """Mesh 控制项名字缓存；wait=True 时同步读一次（约 0.8 秒）"""
    pid = pid or target_pid()
    now = time.time()
    hit = _CTRL_CACHE.get(pid)
    if hit and now - hit[0] < ttl:
        return list(hit[1]), round(now - hit[0], 1)

    if wait:
        try:
            rp = call_bridge("read_plan", timeout=120)
            items = []
            for c in (rp.get("controls") or []):
                nm = (c.get("name") or "").strip()
                if not nm:
                    continue
                for pre in ("SIZE_FIX_", "SIZE_", "METHOD_", "SWEEP_", "SHELL_"):
                    if nm.startswith(pre):
                        nm = nm[len(pre):]
                        break
                items.append({"name": nm,
                              "size": c.get("size_mm"),
                              "method": c.get("method"),
                              "bodies": c.get("count")})
            if rp.get("ok"):
                _CTRL_CACHE[pid] = (time.time(), items)
                _CTRL_BUSY[pid] = False
                return items, 0.0
        except Exception:
            pass

    def _spawn():
        _CTRL_BUSY[pid] = True

        def _bg():
            try:
                rp = call_bridge("read_plan", timeout=120)
                items = []
                for c in (rp.get("controls") or []):
                    nm = (c.get("name") or "").strip()
                    if not nm:
                        continue
                    for pre in ("SIZE_FIX_", "SIZE_", "METHOD_", "SWEEP_", "SHELL_"):
                        if nm.startswith(pre):
                            nm = nm[len(pre):]
                            break
                    items.append({"name": nm,
                                  "size": c.get("size_mm"),
                                  "method": c.get("method"),
                                  "bodies": c.get("count")})
                if rp.get("ok"):
                    _CTRL_CACHE[pid] = (time.time(), items)
            except Exception:
                pass
            finally:
                _CTRL_BUSY[pid] = False

        try:
            import threading
            threading.Thread(target=_bg, daemon=True).start()
        except Exception:
            _CTRL_BUSY[pid] = False

    if hit:
        if not _CTRL_BUSY.get(pid):
            _spawn()
        return list(hit[1]), round(now - hit[0], 1)

    if not _CTRL_BUSY.get(pid):
        _spawn()
    return None, None


def premesh_check():
    """网格前预估：单元/节点数 + 是否超预算"""
    try:
        lb = call_bridge("list_bodies", timeout=300)
        if not lb.get("ok"):
            return {"ok": False, "error": lb.get("error") or "读不到体"}
        bodies = lb.get("bodies") or []
        cats = categories_from_recognition(fast=True)
        groups = {}
        for c in (cats.get("categories") or []):
            groups[c.get("name")] = c.get("body_names") or []
        cfg = load_config()
        sizes = cfg.get("sizes") or {}
        sset = cfg.get("settings") or {}
        global_size = float(sset.get("ElementSize") or 40.0)
        budget_nodes = int(cfg.get("budget_nodes") or 7000000)
        bmap = {b.get("name"): b for b in bodies}

        detail = []
        est_total = 0.0
        for name, names in groups.items():
            if name in ("未分组", "其他"):
                continue
            size = sizes.get(name) or global_size
            try:
                size = float(size)
            except Exception:
                size = global_size
            if size <= 0:
                continue
            est = 0.0
            vol = 0.0
            for n in names:
                b = bmap.get(n) or {}
                try:
                    _v = float(b.get("vol") or 0)
                except Exception:
                    _v = 0.0
                vol += _v
                _d = sorted([float(b.get("lx") or 0), float(b.get("ly") or 0),
                             float(b.get("lz") or 0)])
                if _d[0] <= 0:
                    continue
                if _d[0] <= 12:
                    # 薄板：面积 × 厚度方向 2 层
                    est += (_d[1] * _d[2]) / (size * size) * 2.0
                elif _v > 0:
                    est += _v / (size ** 3)
                else:
                    est += (_d[1] * _d[2]) / (size * size) * (_d[0] / size)
            if est <= 0:
                continue
            est_total += est
            detail.append({"category": name, "bodies": len(names),
                           "size": size, "volume": round(vol, 1),
                           "est_elements": int(est)})
        detail.sort(key=lambda x: -x["est_elements"])
        est_nodes = int(est_total * 1.6)
        return {"ok": True,
                "est_elements": int(est_total),
                "est_nodes": est_nodes,
                "budget_nodes": budget_nodes,
                "budget_elements": int(cfg.get("budget_elements") or 1450000),
                "over": est_nodes > budget_nodes,
                "ratio": round(float(est_nodes) / budget_nodes, 2) if budget_nodes else 0,
                "top": detail[:8],
                "current_elements": cats.get("elements") or 0}
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}


def _ctrl_validation_fallback():
    """用 read_plan + 全局设置做校验（代理未重载时的兜底）"""
    try:
        rp = call_bridge("read_plan", timeout=120)
    except Exception:
        return {"ok": False, "error": "read_plan 失败"}
    if not rp.get("ok"):
        return rp
    cfg = load_config()
    st = cfg.get("settings") or {}
    g_min = float(st.get("MinimumSize") or 0)
    g_def = float(st.get("DefeatureTolerance") or 0)
    g_size = float(st.get("ElementSize") or 0)
    controls, fatal, warn = [], [], []
    for c in (rp.get("controls") or []):
        nm = (c.get("name") or "").strip()
        if not nm:
            continue
        kind = "sizing" if ("Sizing" in (c.get("category") or "")
                            or nm.startswith("SIZE_")) else "method"
        item = {"name": nm, "kind": kind, "bodies": c.get("count") or 0,
                "size_mm": c.get("size_mm"), "method": c.get("method"),
                "fatal": [], "warn": []}
        if not item["bodies"]:
            item["fatal"].append("作用域为空（控制项没有指定任何体）")
        if kind == "sizing":
            sz = item["size_mm"] or 0
            if not sz:
                item["fatal"].append("未设置尺寸（ElementSize 为空）")
            else:
                if g_min and sz < g_min:
                    item["warn"].append("尺寸 %.2f 小于全局最小尺寸 %.2f" % (sz, g_min))
                if g_def and sz < g_def:
                    item["warn"].append("尺寸 %.2f 小于去特征尺寸 %.2f" % (sz, g_def))
                if g_size and sz > g_size * 2.5:
                    item["warn"].append("尺寸 %.2f 明显大于全局 %.2f" % (sz, g_size))
        else:
            if not item["method"]:
                item["fatal"].append("方法类型未设置")
        item["problems"] = item["fatal"] + item["warn"]
        if item["fatal"]:
            fatal.append({"name": nm, "problems": item["fatal"]})
        elif item["warn"]:
            warn.append({"name": nm, "problems": item["warn"]})
        controls.append(item)
    return {"ok": True, "controls": controls, "fatal": fatal, "warn": warn,
            "settings": {"ElementSize": g_size, "MinimumSize": g_min,
                         "DefeatureTolerance": g_def},
            "source": "fallback"}


def _ctrl_validation():
    """调用代理校验已有控制项（缓存 30 秒）；代理不支持时用 read_plan 兜底"""
    tp = target_pid()
    cached = cache_get(("ctrlval", tp), 30,
                       lambda: call_bridge("validate_controls", timeout=120),
                       block=False)
    if isinstance(cached, dict) and cached.get("ok"):
        return cached
    # 代理还没有 validate_controls（未重载）→ 兜底
    try:
        return cache_get(("ctrlval_fb", tp), 30, _ctrl_validation_fallback)
    except Exception:
        return {"ok": False, "error": "控制项校验不可用"}


def _strip_ctrl_prefix(name):
    for pre in ("SIZE_FIX_", "SIZE_", "METHOD_", "SWEEP_", "SHELL_"):
        if name.startswith(pre):
            return name[len(pre):]
    return name


def _lights_from_controls(cats):
    """用控制项校验结果覆盖类别灯色；返回是否成功"""
    try:
        val = _ctrl_validation()
    except Exception:
        return False
    if not isinstance(val, dict) or not val.get("ok"):
        return False
    fatal, warn = {}, {}
    for item in (val.get("controls") or []):
        cat = _strip_ctrl_prefix(item.get("name") or "")
        if not cat:
            continue
        if item.get("fatal"):
            fatal.setdefault(cat, []).extend(item["fatal"])
        elif item.get("warn"):
            warn.setdefault(cat, []).extend(item["warn"])
    have = set()
    for item in (val.get("controls") or []):
        have.add(_strip_ctrl_prefix(item.get("name") or ""))

    for c in (cats or []):
        name = c.get("name")
        if c.get("is_all_suppressed"):
            c["light"], c["light_reason"] = "muted", "全部已抑制（不参与网格）"
            continue
        if name in fatal:
            c["light"] = "red"
            c["light_reason"] = "控制项问题：" + "；".join(fatal[name][:3])
        elif name in warn:
            c["light"] = "yellow"
            c["light_reason"] = "控制项告警：" + "；".join(warn[name][:3])
        elif name in have:
            c["light"] = "green"
            c["light_reason"] = "控制项正常"
        else:
            c["light"] = "red"
            c["light_reason"] = "Mesh 里没有该类别控制项（点「应用设置与尺寸」生成）"
    return True


def _flags_path(key=None):
    return os.path.join(APP_DIR, "model_flags__%s.json" % _scoped_model_key(key))


def _flags_load():
    """按模型读标记：thin_cats/thin_off/hole_cats/locked_cats/sweep_ok"""
    try:
        p = _flags_path()
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                d = json.load(f) or {}
            return d, True
    except Exception:
        pass
    return {}, False


def _flags_save(d):
    try:
        with open(_flags_path(), "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        return True
    except Exception:
        return False


def _flags_get(cfg, key):
    """优先按模型；没有记录时回退全局配置"""
    d, ok = _flags_load()
    if ok and key in d:
        return list(d.get(key) or [])
    return list(cfg.get(key) or [])


def _flags_set(key, value):
    d, _ = _flags_load()
    d[key] = list(value or [])
    return _flags_save(d)


def _mech_busy():
    """Mechanical 是否在跑长任务
       只看真正耗时的步骤（网格/修复），不看内部读操作，避免把读接口挡掉
    """
    try:
        d = _read_json(PROGRESS_PATH) or {}
        step = (d.get("step") or "").strip()
        op = (d.get("op") or "").strip().lower()
        ts = d.get("ts") or ""
        long_ops = ("mesh", "fix_failed", "group_geometry", "rename_bodies",
                    "ungroup_folders", "controls_from_plan", "apply")
        if op not in long_ops:
            return ""
        if not step or step in ("已结束", "结束", "完成", "开始", "idle"):
            return ""
        try:
            import datetime as _dt
            t0 = _dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
            if (time.time() - t0.timestamp()) < 1800:
                return step
        except Exception:
            return step
    except Exception:
        pass
    return ""

def _uia_invoke_or_rect(pid, name_pattern, exact=False, timeout=12):
    """通过 UIA 查找并直接 Invoke/Select 指定控件，失败时返回其屏幕物理像素坐标 (x, y, w, h)"""
    try:
        cmp_expr = ("$nm -eq '%s'" % name_pattern) if exact else ("$nm -match '%s'" % name_pattern)
        ps = (
            "Add-Type -AssemblyName UIAutomationClient;"
            "Add-Type -AssemblyName UIAutomationTypes;"
            "$AE=[System.Windows.Automation.AutomationElement];"
            "$root=$AE::RootElement;"
            "$all=$root.FindAll([System.Windows.Automation.TreeScope]::Children,"
            "[System.Windows.Automation.Condition]::TrueCondition);"
            "foreach($w in $all){ if($w.Current.ProcessId -eq %d){"
            " $kids=$w.FindAll([System.Windows.Automation.TreeScope]::Descendants,"
            "[System.Windows.Automation.Condition]::TrueCondition);"
            " foreach($k in $kids){"
            "  $nm=$k.Current.Name;"
            "  if(%s){"
            "   $inv=$null;"
            "   if($k.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$inv)){"
            "    $inv.Invoke(); Write-Output 'INVOKED'; exit 0"
            "   }"
            "   $sel=$null;"
            "   if($k.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern,[ref]$sel)){"
            "    $sel.Select(); Write-Output 'SELECTED'; exit 0"
            "   }"
            "   $r=$k.Current.BoundingRectangle;"
            "   if($r.Width -gt 0 -and $r.Height -gt 0){"
            "    Write-Output ('RECT|' + [int]$r.X + '|' + [int]$r.Y + '|' + [int]$r.Width + '|' + [int]$r.Height); exit 0"
            "   }"
            "  }"
            " }"
            " break } }"
        ) % (int(pid), cmp_expr)
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, timeout=timeout, creationflags=0x08000000)
        out = (r.stdout or b"").decode("mbcs", "ignore").strip()
        if "INVOKED" in out or "SELECTED" in out:
            return {"ok": True, "action": "uia"}
        for ln in out.splitlines():
            if ln.startswith("RECT|"):
                parts = ln.split("|")
                if len(parts) == 5:
                    return {"ok": True, "action": "rect",
                            "rect": (int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4]))}
        return {"ok": False}
    except Exception:
        return {"ok": False}


def _click_phys(x, y):
    import ctypes
    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.15)
    user32.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.08)
    user32.mouse_event(0x0004, 0, 0, 0, 0)
    time.sleep(0.25)


def _send_chord(mod_vk, key_vk):
    import ctypes
    user32 = ctypes.windll.user32
    user32.keybd_event(mod_vk, 0, 0, 0)
    time.sleep(0.06)
    user32.keybd_event(key_vk, 0, 0, 0)
    time.sleep(0.08)
    user32.keybd_event(key_vk, 0, 2, 0)
    time.sleep(0.06)
    user32.keybd_event(mod_vk, 0, 2, 0)
    time.sleep(0.25)


def _mech_auto_connect(pid):
    """网页一键自动连接 Mechanical（依赖幂等版 bridge_agent.py）：
       1) 激活窗口
       2) 优先通过 UIA 触发 MeshKit_Check / 加载桥接 按钮
       3) 否则打开 Automation -> Scripting，聚焦代码区，粘贴命令并 Ctrl+F5（或点击 Run Script）
    """
    pid = int(pid)
    cmd = globals().get("MECH_CONNECT_CMD") or CONNECT_CODE

    def agent_file():
        return os.path.join(APP_DIR, "ipc", "agents", "%d.json" % pid)

    def registered(max_age=18.0):
        f = agent_file()
        if not os.path.isfile(f):
            return False
        try:
            age = time.time() - os.path.getmtime(f)
            return age < max_age and _pid_alive(pid)
        except Exception:
            return False

    def wait_registered(sec=6.0):
        deadline = time.time() + sec
        while time.time() < deadline:
            if registered():
                return True
            time.sleep(0.5)
        return False

    if registered():
        return {"ok": True, "stage": "已在线"}

    # 1) 激活 Mechanical 窗口
    act = _activate_window(pid)
    if act == "nowin":
        return {"ok": False, "stage": "找不到窗口",
                "error": "未找到 Mechanical 主窗口（请确认窗口未关闭）"}
    time.sleep(0.35)

    # 2) 快捷路径：若已装 MeshKit_Check / 加载桥接 按钮，直接 UIA 触发
    try:
        btn_hit = _uia_invoke_or_rect(pid, "MeshKit_Check|加载桥接", exact=False, timeout=8)
        if btn_hit.get("ok"):
            if btn_hit.get("action") == "rect":
                rx, ry, rw, rh = btn_hit["rect"]
                _click_phys(rx + rw // 2, ry + rh // 2)
            if wait_registered(5.0):
                return {"ok": True, "stage": "工具栏按钮自动连接"}
    except Exception:
        pass

    # 3) 写入脚本状态文件并确保 Scripting 面板打开
    try:
        _ensure_script_state()
    except Exception:
        pass

    if not _scripting_pane_open(pid):
        _open_scripting_pane(pid)
        time.sleep(1.0)
        if not _scripting_pane_open(pid):
            _open_scripting_pane(pid)
            time.sleep(1.0)
    if not _scripting_pane_open(pid):
        return {"ok": False, "stage": "面板未打开",
                "error": "无法自动打开 Scripting 面板，请手动点 Automation → Scripting 后再试"}

    # 4) 直接聚焦 Scripting 代码区 → 粘贴最新命令 → Ctrl+F5 执行
    _set_clipboard(cmd)
    rect = _scripting_pane_rect(pid)
    if rect and len(rect) == 4 and rect[2] > 60 and rect[3] > 60:
        rx, ry, rw, rh = rect
        # server.py 已启用 Per-Monitor DPI-Aware v2，UIA 坐标即物理屏幕坐标
        cx = int(rx + rw * 0.5)
        cy = int(ry + min(max(rh * 0.30, 90), 220))
        _click_phys(cx, cy)
        time.sleep(0.25)
        _send_chord(0x11, 0x41)   # Ctrl+A
        _send_chord(0x11, 0x56)   # Ctrl+V
        time.sleep(0.25)
        _send_chord(0x11, 0x74)   # Ctrl+F5
        if wait_registered(7.0):
            return {"ok": True, "stage": "Scripting 自动粘贴并运行成功"}

    # 5) 兜底：尝试直接发 Ctrl+F5 或 UIA 点击 Run Script
    _send_chord(0x11, 0x74)
    if wait_registered(4.0):
        return {"ok": True, "stage": "Ctrl+F5 运行成功"}

    try:
        run_hit = _uia_invoke_or_rect(pid, "Run Script", exact=False, timeout=8)
        if run_hit.get("ok"):
            if run_hit.get("action") == "rect":
                rx, ry, rw, rh = run_hit["rect"]
                _click_phys(rx + rw // 2, ry + rh // 2)
            if wait_registered(5.0):
                return {"ok": True, "stage": "Run Script 按钮运行成功"}
    except Exception:
        pass

    return {"ok": False, "stage": "运行后仍未连接",
            "error": "已自动打开 Scripting 并尝试运行，但代理仍未上线。"
                     "请在 Mechanical 的 Scripting 代码区点一下，按 Ctrl+V 和 Ctrl+F5"}


def _open_scripting_pane(pid):
    """优先通过 UIA 切到 Automation 标签并点击 Scripting 按钮；失败时回退相对坐标"""
    try:
        _activate_window(pid)
        time.sleep(0.25)
        # 1) 先切到 Automation 选项卡
        tab = _uia_invoke_or_rect(pid, "Automation", exact=True, timeout=8)
        if tab.get("ok"):
            if tab.get("action") == "rect":
                rx, ry, rw, rh = tab["rect"]
                _click_phys(rx + rw // 2, ry + rh // 2)
            time.sleep(0.45)
        # 2) 再点击 Scripting 按钮
        btn = _uia_invoke_or_rect(pid, "Scripting", exact=True, timeout=8)
        if btn.get("ok"):
            if btn.get("action") == "rect":
                rx, ry, rw, rh = btn["rect"]
                _click_phys(rx + rw // 2, ry + rh // 2)
            time.sleep(1.0)
            return "ok"
    except Exception:
        pass

    # 3) 兜底：按相对坐标点击
    try:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32

        class RECT(ctypes.Structure):
            _fields_ = [("L", ctypes.c_long), ("T", ctypes.c_long),
                        ("R", ctypes.c_long), ("B", ctypes.c_long)]

        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
        def cb(h, l):
            p = wt.DWORD()
            user32.GetWindowThreadProcessId(h, ctypes.byref(p))
            if p.value == int(pid) and user32.IsWindowVisible(h):
                r = RECT()
                user32.GetWindowRect(h, ctypes.byref(r))
                if r.R - r.L > 800 and r.B - r.T > 600:
                    found.append((h, r.L, r.T))
            return True

        user32.EnumWindows(cb, 0)
        if not found:
            return "nowin"
        h, L, T = found[0]
        user32.SetForegroundWindow(h)
        time.sleep(0.3)
        _click_phys(L + 155, T + 76)
        time.sleep(1.0)
        return "ok"
    except Exception as e:
        return "err:%s" % str(e)[:40]


def _activate_window(pid):
    """把指定 pid 的 Mechanical 窗口切到前台（AttachThreadInput 方式）"""
    try:
        _ensure_window_visible(pid)
    except Exception:
        pass
    try:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32

        class RECT(ctypes.Structure):
            _fields_ = [("L", ctypes.c_long), ("T", ctypes.c_long),
                        ("R", ctypes.c_long), ("B", ctypes.c_long)]

        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
        def cb(h, l):
            p = wt.DWORD()
            user32.GetWindowThreadProcessId(h, ctypes.byref(p))
            if p.value == int(pid) and user32.IsWindowVisible(h):
                r = RECT()
                user32.GetWindowRect(h, ctypes.byref(r))
                if r.R - r.L > 800 and r.B - r.T > 600:
                    found.append(h)
            return True

        user32.EnumWindows(cb, 0)
        if not found:
            return "nowin"
        h = found[0]
        # 1) 若最小化先恢复
        if user32.IsIconic(h):
            user32.ShowWindow(h, 9)
            time.sleep(0.25)
        # 2) 强制置顶（HWND_TOPMOST=-1, SWP 标志）
        user32.SetWindowPos(h, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
        # 3) AttachThreadInput 方式抢焦点
        user32.keybd_event(0x12, 0, 0, 0)
        user32.keybd_event(0x12, 0, 2, 0)
        time.sleep(0.12)
        cur = k32.GetCurrentThreadId()
        tgt = user32.GetWindowThreadProcessId(h, None)
        user32.AttachThreadInput(cur, tgt, True)
        user32.BringWindowToTop(h)
        user32.SetForegroundWindow(h)
        user32.AttachThreadInput(cur, tgt, False)
        # 4) 任务栏闪烁提醒
        try:
            class FLASHWINFO(ctypes.Structure):
                _fields_ = [("cbSize", wt.UINT), ("hwnd", wt.HWND),
                            ("dwFlags", wt.DWORD), ("uCount", wt.UINT),
                            ("dwTimeout", wt.DWORD)]
            fi = FLASHWINFO(ctypes.sizeof(FLASHWINFO), h, 3 | 12, 6, 0)
            user32.FlashWindowEx(ctypes.byref(fi))
        except Exception:
            pass
        # 4.5) 兜底：SwitchToThisWindow（对某些前台锁有效）
        try:
            user32.SwitchToThisWindow(h, True)
            time.sleep(0.2)
        except Exception:
            pass
        time.sleep(0.4)
        # 5) 取消置顶，避免永远压着别的窗口
        try:
            user32.SetWindowPos(h, -2, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
        except Exception:
            pass
        return "ok" if user32.GetForegroundWindow() == h else "no"
    except Exception as e:
        return "err:%s" % str(e)[:40]


def _activate_window_ps(pid):
    """旧的 powershell 兜底方式"""
    try:
        cmd = [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "$sig='[DllImport(\"user32.dll\")] public static extern bool "
            "SetForegroundWindow(IntPtr h);"
            "[DllImport(\"user32.dll\")] public static extern bool "
            "BringWindowToTop(IntPtr h);"
            "[DllImport(\"user32.dll\")] public static extern IntPtr "
            "GetForegroundWindow();';"
            "$t=Add-Type -MemberDefinition $sig -Name W -Namespace MK "
            "-PassThru;"
            "$p=Get-Process -Id %d -ErrorAction SilentlyContinue;"
            "if($p -and $p.MainWindowHandle -ne 0){"
            " $h=$p.MainWindowHandle;"
            " [MK.W]::BringWindowToTop($h) | Out-Null;"
            " [MK.W]::SetForegroundWindow($h) | Out-Null;"
            " Start-Sleep -Milliseconds 300;"
            " if([MK.W]::GetForegroundWindow() -eq $h){'ok'}else{'no'}"
            "} else {'nowin'}" % int(pid)
        ]
        r = subprocess.run(cmd, capture_output=True, timeout=20,
                           creationflags=0x08000000)
        return (r.stdout or b"").decode("mbcs", "ignore").strip()
    except Exception as e:
        return "err:%s" % str(e)[:40]


def _set_clipboard(text):
    try:
        import subprocess as _sp
        esc = text.replace("'", "''")
        r = _sp.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "Set-Clipboard -Value '%s'" % esc],
                    capture_output=True, timeout=20, creationflags=0x08000000)
        return r.returncode == 0
    except Exception:
        return False


def _mech_addin_status():
    try:
        addin_dir = os.path.join(APP_DIR, "mech_addin")
        if addin_dir not in sys.path:
            sys.path.insert(0, addin_dir)
        import install_mech_addin
        return install_mech_addin.status()
    except Exception as e:
        return {"ok": False, "installed": False, "error": str(e)[:120]}


def _mech_addin_install():
    try:
        addin_dir = os.path.join(APP_DIR, "mech_addin")
        if addin_dir not in sys.path:
            sys.path.insert(0, addin_dir)
        import install_mech_addin
        return install_mech_addin.install(root_dir=ROOT)
    except Exception as e:
        return {"ok": False, "installed": False, "error": str(e)[:160]}


def connect_instance(pid):
    """新版连接（摒弃 UIA/模拟按键/像素点击）：
       1) 实例已在线 → 立即切换目标并清缓存
       2) 实例刚打开 → 短暂等待 2.5s 让 Mechanical 原生 ACT 插件（MeshKitBridge）完成自连
       3) 仍未在线 → 返回原生插件状态 + 一键安装引导（同时复制兜底命令到剪贴板）
    """
    pid = int(pid)
    for proc in _list_mech_procs():
        if proc["pid"] == pid:
            break
    else:
        return {"ok": False, "error": "该 Mechanical 进程不存在（可能已关闭）"}

    def _is_online():
        for a in (_agents_raw() if "_agents_raw" in globals() else []):
            try:
                if int(a.get("pid")) == pid and _pid_alive(pid):
                    return True
            except Exception:
                pass
        return False

    def _select_target(msg, stage="已在线"):
        try:
            _TARGET["pid"] = int(pid)
            _target_save(int(pid))
        except Exception:
            pass
        try:
            cfg = load_config()
            cfg["target_pid"] = int(pid)
            save_config(cfg)
        except Exception:
            pass
        try:
            cache_invalidate()
        except Exception:
            pass
        return {"ok": True, "connected": True, "pid": pid,
                "message": msg, "stage": stage}

    if _is_online():
        return _select_target("已切换到该 Mechanical 实例", "已在线")

    # 若刚打开 Mechanical，等待原生 ACT 扩展（MeshKitBridge）完成 1.5s 延迟自连
    deadline = time.time() + 2.5
    while time.time() < deadline:
        time.sleep(0.5)
        if _is_online():
            return _select_target("Mechanical 原生插件已自动连接并切换", "原生插件自连")

    clip = _set_clipboard(MECH_CONNECT_CMD)
    st = _mech_addin_status()
    installed = bool(st.get("installed"))
    if installed:
        msg = ("该 Mechanical 实例尚未加载桥接。原生自动连接插件已安装："
               "若为首次使用，请在 Workbench 菜单 Extensions → Manage Extensions 勾选 "
               "MeshKitBridge（Load as default）；当前窗口也可直接点工具栏「重载桥接」"
               "或在 Scripting 粘贴命令按 Ctrl+F5。")
    else:
        msg = ("该 Mechanical 实例尚未连接。请点下方「一键安装 Mechanical 自动连接插件」"
               "（类似 SpaceClaim 插件，安装后每次打开 Mechanical 自动连接，不再需要手动操作）。")
    return {"ok": True, "connected": False, "pid": pid,
            "clipboard": clip,
            "addin_installed": installed,
            "stage": "插件已安装-待启用" if installed else "未安装原生插件",
            "command": MECH_CONNECT_CMD,
            "message": msg}


# ============================================================================
#  知识包（常用配置 + 分组几何特征）
# ============================================================================
KB_PATH = os.path.join(APP_DIR, "presets_kb.json")


def _kb_path():
    return os.path.join(APP_DIR, "presets_kb_tank.json" if current_mode() == "tank" else "presets_kb.json")


def _kb_load():
    try:
        with open(_kb_path(), encoding="utf-8") as f:
            return json.load(f) or {"packs": [], "enabled": []}
    except Exception:
        return {"packs": [], "enabled": []}


def _kb_save(d):
    with open(_kb_path(), "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


def kb_list():
    d = _kb_load()
    en = set(d.get("enabled") or [])
    out = []
    for p in d.get("packs") or []:
        cats = p.get("categories") or {}
        out.append({"name": p.get("name"), "created": p.get("created"),
                    "categories": len(cats), "enabled": p.get("name") in en,
                    "sigs": sum(len(v.get("sigs") or []) for v in cats.values())})
    return {"ok": True, "packs": out, "enabled": sorted(en)}


def kb_capture(name, overwrite=True):
    """把当前模型「识别分组 + 几何尺寸」记成一条知识包"""
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "缺少名称"}
    lb = call_bridge("list_bodies", timeout=300)
    bodies = lb.get("bodies") or []
    bmap = {b.get("name"): b for b in bodies}
    gg = call_bridge("geom_groups", timeout=300)
    groups = {}
    for g in (gg.get("groups") or []):
        groups[g.get("name")] = list(g.get("bodies") or [])
    for n in (gg.get("ungrouped") or []):
        groups.setdefault("未分组", []).append(n)
    if not groups:
        return {"ok": False, "error": "当前模型没有分组，先执行 ② 落地"}

    cats = {}
    for cat, names in groups.items():
        if cat in ("未分组",):
            continue
        sigs = []
        for n in names:
            b = bmap.get(n) or {}
            d = sorted([round(b.get("lx") or 0), round(b.get("ly") or 0),
                        round(b.get("lz") or 0)])
            if d[0] > 0:
                s = "%dx%dx%d" % (d[0], d[1], d[2])
                if s not in sigs:
                    sigs.append(s)
        if sigs:
            cats[cat] = {"sigs": sigs[:40], "count": len(names)}

    cfg = load_config()
    sizes = cfg.get("sizes") or {}
    methods = cfg.get("methods") or {}
    pack = {"name": name, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "categories": cats,
            "sizes": {k: v for k, v in sizes.items() if k in cats},
            "methods": {k: v for k, v in methods.items() if k in cats}}

    d = _kb_load()
    packs = [p for p in (d.get("packs") or []) if p.get("name") != name]
    packs.append(pack)
    d["packs"] = packs
    if name not in (d.get("enabled") or []):
        d.setdefault("enabled", []).append(name)
    _kb_save(d)
    return {"ok": True, "name": name, "categories": len(cats),
            "enabled": d.get("enabled")}


def kb_toggle(name, on):
    d = _kb_load()
    en = [x for x in (d.get("enabled") or []) if x != name]
    if on:
        en.append(name)
    d["enabled"] = en
    _kb_save(d)
    return {"ok": True, "enabled": en}


def kb_delete(name):
    d = _kb_load()
    d["packs"] = [p for p in (d.get("packs") or []) if p.get("name") != name]
    d["enabled"] = [x for x in (d.get("enabled") or []) if x != name]
    _kb_save(d)
    return {"ok": True, "packs": len(d["packs"])}


def kb_apply_pack(name):
    """把某个知识包里的尺寸/方法写进当前配置（立即生效）"""
    d = _kb_load()
    pack = None
    for p in d.get("packs") or []:
        if p.get("name") == name:
            pack = p
            break
    if not pack:
        return {"ok": False, "error": "找不到该知识包"}
    cfg = load_config()
    sizes = cfg.setdefault("sizes", {})
    methods = cfg.setdefault("methods", {})
    n_s = n_m = 0
    for k, v in (pack.get("sizes") or {}).items():
        if v:
            sizes[k] = v
            n_s += 1
    for k, v in (pack.get("methods") or {}).items():
        if v:
            methods[k] = v
            n_m += 1
    save_config(cfg)
    return {"ok": True, "sizes": n_s, "methods": n_m}


def kb_extra_rules():
    """勾选的知识包 → {类别: [尺寸签名]}，用于增强识别"""
    d = _kb_load()
    en = set(d.get("enabled") or [])
    table = {}
    for p in d.get("packs") or []:
        if p.get("name") not in en:
            continue
        for cat, info in (p.get("categories") or {}).items():
            table.setdefault(cat, [])
            for s in (info.get("sigs") or []):
                if s not in table[cat]:
                    table[cat].append(s)
    return table


def kb_apply_sizes(cats):
    """把勾选知识包里的尺寸/方法套到同名类别（返回补充了多少）"""
    d = _kb_load()
    en = set(d.get("enabled") or [])
    cfg = load_config()
    sizes = cfg.setdefault("sizes", {})
    methods = cfg.setdefault("methods", {})
    added = 0
    names = {c.get("name") for c in (cats or [])}
    for p in d.get("packs") or []:
        if p.get("name") not in en:
            continue
        for cat, v in (p.get("sizes") or {}).items():
            if cat in names and cat not in sizes and v:
                sizes[cat] = v
                added += 1
        for cat, v in (p.get("methods") or {}).items():
            if cat in names and cat not in methods and v:
                methods[cat] = v
    if added:
        save_config(cfg)
    return added


def zones_preview():
    """按 7 原则给出分组预览（不改模型）"""
    lb = call_bridge("list_bodies", timeout=300)
    if not lb.get("ok"):
        return {"ok": False, "error": lb.get("error") or "读不到体"}
    bs = [b for b in (lb.get("bodies") or []) if not b.get("suppressed")]
    if not bs:
        return {"ok": False, "error": "没有可用的体（都被抑制？）"}

    ys = sorted([b.get("cy") or 0 for b in bs])
    y0, y1 = ys[0], ys[-1]
    span = max(1.0, y1 - y0)

    xs = sorted([abs(b.get("cx") or 0) for b in bs])
    zs = sorted([abs(b.get("cz") or 0) for b in bs])
    xmax = xs[-1] if xs else 1.0
    zmax = zs[-1] if zs else 1.0

    _pos = sum(1 for b in bs if (b.get("cx") or 0) > 0)
    _inner_pos = (_pos >= (len(bs) - _pos))

    groups = {}
    for b in bs:
        n = (b.get("name") or "").strip()
        cy = b.get("cy") or 0
        # 绝对分层线（之前定过的标准）：下部 <3748，中部 3748~6664，上部 >6664
        layer = "下" if cy < 3748 else ("上" if cy > 6664 else "中")

        # 内外侧：X 正负两侧，件多的一侧=内侧（波纹板壁有原件的一侧）
        _cx = b.get("cx") or 0
        side = "内" if (_cx > 0) == (_inner_pos) else "外"

        elem = "壳" if b.get("shell") else "实体"

        # 角色桶
        if layer == "上":
            role = "上层整体"
        elif _is_wave(n):
            role = "波纹板"
        elif layer == "下" and _is_bottom_plate(b, n):
            role = "大平面底板"
        else:
            role = "其余结构"

        _dd = sorted([round(b.get("lx") or 0), round(b.get("ly") or 0),
                      round(b.get("lz") or 0)])
        _sig = "%dx%dx%d" % (_dd[0], _dd[1], _dd[2])
        key = "%s_%s侧_%s层_%s_%s" % (elem, side, layer, role, _sig)
        groups.setdefault(key, []).append(n)

    out = []
    for k, names in groups.items():
        out.append({"group": k, "count": len(names), "samples": names[:3]})
    out.sort(key=lambda x: -x["count"])
    return {"ok": True, "total": len(bs), "groups": out}


def refresh_derived_data():
    """体重命名/分组变化后，刷新所有按体名索引的数据"""
    out = {"ok": True}
    try:
        lb = call_bridge("list_bodies", timeout=300)
        bodies = lb.get("bodies") or []
        cur = set(b.get("name") for b in bodies if not b.get("suppressed"))
        bmap = {b.get("name"): b for b in bodies}

        sys.path.insert(0, APP_DIR)
        import geo_recognize
        out["overrides"] = geo_recognize.prune_overrides(cur)

        # 按当前 Geometry 分组重建识别规则表
        gg = call_bridge("geom_groups", timeout=300)
        rules = {}
        for grp in (gg.get("groups") or []):
            names = [n for n in (grp.get("bodies") or []) if n in bmap]
            if not names:
                continue
            buckets = {}
            for n in names:
                b = bmap[n]
                d = sorted([round(b.get("lx") or 0), round(b.get("ly") or 0),
                            round(b.get("lz") or 0)])
                bbox = max(1.0, d[0] * d[1] * d[2])
                fill = round((b.get("vol") or 0) / bbox / 0.05) * 0.05
                sig = "%dx%dx%d" % (d[0], d[1], d[2])
                e = buckets.setdefault(sig, {"count": 0, "fill": fill,
                                             "shell": bool(b.get("shell")),
                                             "samples": []})
                e["count"] += 1
                if len(e["samples"]) < 2:
                    e["samples"].append(n)
            rules[grp["name"]] = {
                "sizes": [{"sig": k, "count": v["count"], "fill": v["fill"],
                           "shell": v["shell"], "samples": v["samples"]}
                          for k, v in sorted(buckets.items(),
                                             key=lambda kv: -kv[1]["count"])],
                "total": len(names),
            }
        if rules:
            with open(os.path.join(APP_DIR, "part_rules.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"source": "auto_refresh",
                           "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "rules": rules}, f, ensure_ascii=False, indent=1)
            out["rules_groups"] = len(rules)
    except Exception as e:
        out["ok"] = False
        out["error"] = str(e)[:160]
    return out


def is_thin_plate(body: dict, wall=None, plate_cfg=None) -> bool:
    """薄板/波纹板几何判定（纯函数，可用于单测与每模型阈值定制）：
       1) 实心薄板：最薄边 <= 8mm 且 长宽比 d1/d0 >= 3
       2) 薄壁折弯件：长宽比 >= 3 且 最薄边 <= 60mm 且 估算壁厚 <= 4.5mm
       3) 波纹板/压型板（壁厚/投影面积组合判据）：
          最薄边 <= 80mm、长宽比 >= 3、投影面积 d1*d2 >= 40000 mm^2，
          且等效厚度 t_eff = vol / (d1*d2) <= 6.5mm、填充率 <= 0.35
    """
    cfg = plate_cfg or {}
    d = sorted([float(body.get("lx") or 0),
                float(body.get("ly") or 0),
                float(body.get("lz") or 0)])
    if d[0] <= 0:
        return False
    ratio = d[1] / d[0]
    min_ratio = float(cfg.get("min_ratio", 3.0))
    solid_max = float(cfg.get("solid_max_mm", 8.0))
    if d[0] <= solid_max and ratio >= min_ratio:
        return True
    wall_max = float(cfg.get("wall_max_mm", 4.5))
    hollow_d0_max = float(cfg.get("hollow_d0_max_mm", 60.0))
    if ratio >= min_ratio and d[0] <= hollow_d0_max and wall and float(wall) <= wall_max:
        return True
    # 组合判据：波纹板（如 45mm 轮廓厚，实际板厚 1.5~6mm，投影面积大）
    vol = float(body.get("vol") or 0)
    area = d[1] * d[2]
    bbox = d[0] * area
    if vol > 0 and area >= float(cfg.get("min_area_mm2", 40000.0)) and bbox > 0:
        t_eff = vol / area
        fill = vol / bbox
        if (d[0] <= float(cfg.get("corrugated_d0_max_mm", 80.0))
                and ratio >= min_ratio
                and t_eff <= float(cfg.get("eff_wall_max_mm", 6.5))
                and fill <= float(cfg.get("max_fill", 0.35))):
            return True
    return False


def debug_thin_detail(cat):
    """诊断：某类别内每个体的薄板判定明细"""
    sys.path.insert(0, APP_DIR)
    import geo_recognize
    try:
        import experience as _exp
        _exp_err = None
    except Exception as e:
        _exp = None
        _exp_err = str(e)[:100]
    lb = call_bridge("list_bodies", timeout=300)
    bodies = lb.get("bodies") or []
    rec = geo_recognize.recognize(bodies, kb_extra_rules())
    groups = rec.get("groups") or {}
    names = groups.get(cat) or []
    bmap = {b.get("name"): b for b in bodies}
    plate_cfg = (load_config().get("plate_thresholds") or {})
    out = []
    plate = 0
    for n in names:
        b = bmap.get(n) or {}
        d = sorted([b.get("lx") or 0, b.get("ly") or 0, b.get("lz") or 0])
        if d[0] <= 0:
            continue
        ratio = d[1] / d[0]
        w = None
        if _exp is not None:
            try:
                w = (_exp.features(b) or {}).get("wall")
            except Exception:
                w = None
        area = d[1] * d[2]
        t_eff = round((b.get("vol") or 0) / area, 2) if area > 0 else None
        is_plate = is_thin_plate(b, wall=w, plate_cfg=plate_cfg)
        if is_plate:
            plate += 1
        out.append({"name": n, "dims": [round(x, 1) for x in d],
                    "ratio": round(ratio, 2), "wall": w, "t_eff": t_eff,
                    "vol": b.get("vol"), "plate": is_plate})
    return {"ok": True, "cat": cat, "n": len(names), "plate": plate,
            "auto_thin": bool(names and plate * 2 >= len(names)),
            "exp_ok": _exp is not None, "exp_err": _exp_err, "bodies": out}


def categories_from_recognition(fast=False):
    """类别 = 几何识别出的分组（与扫描结果一致）"""
    sys.path.insert(0, APP_DIR)
    import geo_recognize
    lb = call_bridge("list_bodies", timeout=300)
    if not lb.get("ok"):
        return {"ok": False, "error": lb.get("error") or "读不到体"}
    bodies = lb.get("bodies") or []
    rec = _recognize_bodies(bodies)
    groups = merge_custom_groups(rec.get("groups") or {})   # 叠加人工分组
    if not groups:
        return {"ok": False, "error": "识别结果为空"}

    # 仅当模型里实际已建有 Geometry 分组文件夹时，才以 Geometry 分组为准
    # （避免单储罐等未建文件夹的新模型被覆盖成"未分组"）
    try:
        _gg = call_bridge("geom_groups", timeout=300)
        _gg_folders = _gg.get("groups") or []
        if _gg_folders:
            _g = {}
            _allnames = set(b.get("name") for b in bodies)
            for _x in _gg_folders:
                _ns = [n for n in (_x.get("bodies") or []) if n in _allnames]
                if _ns:
                    _g[_x.get("name")] = _ns
            _un = [n for n in (_gg.get("ungrouped") or []) if n in _allnames]
            if _un:
                _g.setdefault("未分组", []).extend(_un)
            if _g and sum(len(v) for v in _g.values()) == len(bodies):
                groups = _g
    except Exception:
        pass

    # 勾选的知识包：把里面同名类别的尺寸/方法自动补齐（不用手点应用）
    try:
        _filled = kb_apply_sizes([{"name": g} for g in groups])
    except Exception:
        _filled = 0

    cfg = load_config()
    sz = cfg.get("sizes") or {}
    md = cfg.get("methods") or {}
    _cur_names = set(groups.keys())
    def _only_current(lst):
        return [x for x in (lst or []) if x in _cur_names]

    thin = _only_current(_flags_get(cfg, "thin_cats"))
    hole = _only_current(_flags_get(cfg, "hole_cats"))
    lock = _only_current(_flags_get(cfg, "locked_cats"))
    sw = _only_current(_flags_get(cfg, "sweep_ok"))
    _thin_off = _only_current(_flags_get(cfg, "thin_off"))
    setts = cfg.get("settings") or {}
    minsize = setts.get("MinimumSize") or 10

    ctrl_info = {}
    ctrl_known = True
    try:
        if fast:
            _cn, _cage = ctrl_names_cached(wait=True)
            if _cn is None:
                ctrl_known = False          # 还在后台读，先不判灯
                _cn = []
            for _it in _cn:
                if isinstance(_it, dict):
                    _n = _it.get("name")
                    if _n and _n != "未覆盖":
                        cur_info = ctrl_info.setdefault(_n, {})
                        if _it.get("size") is not None and cur_info.get("size") is None:
                            cur_info["size"] = _it.get("size")
                        if _it.get("method") and not cur_info.get("method"):
                            cur_info["method"] = _it.get("method")
                elif _it and _it != "未覆盖":
                    ctrl_info.setdefault(_it, {})
        else:
            sc = call_bridge("scan_categories", timeout=120)
            for c in (sc.get("categories") or []):
                n = c.get("name")
                if n and n != "未覆盖":
                    ctrl_info[n] = {"size": c.get("size_mm"),
                                    "method": c.get("method")}
    except Exception:
        ctrl_known = False
    ctrl_names = set(ctrl_info.keys())

    bmap = {b.get("name"): b for b in bodies}
    cats = []
    for g, names in groups.items():
        walls = []
        sup = 0
        try:
            import experience as _exp
        except Exception:
            _exp = None
        for n in names:
            b = bmap.get(n) or {}
            _w = None
            if _exp is not None:
                try:
                    _f = _exp.features(b) or {}
                    _w = _f.get("wall")
                except Exception:
                    _w = None
            if not _w:
                d = sorted([b.get("lx") or 0, b.get("ly") or 0, b.get("lz") or 0])
                _w = d[0]
            if _w and _w > 0:
                walls.append(_w)
            if b.get("suppressed"):
                sup += 1
        rec_size = None
        basis = None
        med = None
        if walls:
            walls.sort()
            med = walls[len(walls) // 2]
            rec_size = max(2.0, min(40.0, round(med * 2.5, 1)))
            basis = "2.5×壁厚（中位 %.2f mm）" % med

        # 薄板判定：实心薄板 / 薄壁件 / 波纹板（壁厚+投影面积组合判据）
        _plate_cfg = cfg.get("plate_thresholds") or {}
        _plate = 0
        for n in names:
            b = bmap.get(n) or {}
            _w = None
            if _exp is not None:
                try:
                    _w = (_exp.features(b) or {}).get("wall")
                except Exception:
                    _w = None
            if is_thin_plate(b, wall=_w, plate_cfg=_plate_cfg):
                _plate += 1
        auto_thin = bool(names and _plate * 2 >= len(names))

        ci = ctrl_info.get(g) or {}
        # 输入框只显示 Mesh 里的真实尺寸；配置值仅作为推荐/占位
        size = ci.get("size") if ci.get("size") is not None else None
        if size is None and ci:
            size = None
        _ratio = (float(_plate) / len(names)) if names else 0.0
        # 用户明确取消过（thin_off）就不再自动标薄板
        _auto = auto_thin and (g not in _thin_off)
        # 规则只有两条：标了薄板 = 扫掠；没标 = 自动
        _is_thin_now = (g in thin) or _auto
        if _is_thin_now:
            method = "Sweep"
        else:
            method = md.get(g) or "Automatic"
            if method == "Sweep" and g not in sw and g not in thin:
                method = "Automatic"

        if sup and sup >= len(names) and names:
            light, reason = "muted", "全部已抑制（不参与网格）"
        elif not ctrl_known:
            light, reason = "muted", "控制项清单读取中（后台刷新，稍后自动更新）"
        elif g not in ctrl_names:
            light, reason = "red", "Mesh 里没有该类别控制项（点「应用设置与尺寸」生成）"
        else:
            probs = []
            if size is None:
                probs.append("控制项没设尺寸")
            else:
                if size < minsize:
                    probs.append("尺寸 %g 小于最小尺寸 %g" % (size, minsize))
                # 尺寸由用户按标准设定，这里不再因"大于推荐值"报警
            if method == "Sweep" and g not in sw and g not in thin and not _auto:
                probs.append("扫掠可能不适用，建议改自动")
            if probs:
                light, reason = "yellow", "；".join(probs)
            else:
                light = "green"
                reason = ("已建控制项：%g mm" % size) if size is not None else "已建控制项"

        cats.append({
            "name": g, "bodies": len(names), "body_names": names[:400],
            "size_mm": size, "size_recommended": rec_size, "size_basis": basis,
            "method": method,
            "is_thin_cat": (g in thin) or _auto,
            "auto_thin": _auto,
            "plate_bodies": _plate,
            "thin_ratio": (round(float(_plate) / len(names), 3) if names else 0),
            "thin_divisions": (2 if ((g in thin) or _auto) else None),
            "median_wall": med, "is_hole_cat": g in hole,
            "is_locked": g in lock, "is_sweep_ok": g in sw,
            "source": "recognize",
            "suppressed": sup, "is_all_suppressed": bool(names) and sup >= len(names),
            "light": light, "light_reason": reason,
        })
    cats.sort(key=lambda c: -c["bodies"])
    # 灯色以「Mesh 里已有控制项的真实校验」为准
    try:
        _ok_lights = _lights_from_controls(cats)
    except Exception:
        _ok_lights = False
    if not _ok_lights:
        for _c in cats:
            if _c.get("light") != "muted":
                _c["light"] = "muted"
                _c["light_reason"] = "控制项校验暂不可用（Mechanical 忙），稍后自动刷新"
    return {"ok": True, "categories": cats,
            "_ctrl_known": bool(ctrl_known),
            "ctrl_pending": (not ctrl_known),
            "total_bodies": rec.get("total") or len(bodies),
            "methods_available": ["Automatic", "Tetrahedrons", "HexDominant",
                                  "Sweep", "MultiZone", "CutCell"],
            "source": "recognize", "hole_cats": hole, "locked_cats": lock,
            "sweep_ok": sw, "suggestion": None}


def categories_by_prefix():
    """按体名前缀生成类别"""
    sys.path.insert(0, APP_DIR)
    lb = call_bridge("list_bodies", timeout=300)
    if not lb.get("ok"):
        return {"ok": False, "error": lb.get("error") or "读不到体"}
    bodies = lb.get("bodies") or []
    cfg = load_config()
    sz = cfg.get("sizes") or {}
    md = cfg.get("methods") or {}
    thin = cfg.get("thin_cats") or []
    hole = cfg.get("hole_cats") or []
    lock = cfg.get("locked_cats") or []
    sw = cfg.get("sweep_ok") or []

    # 词表：优先用"使用中"的那份记忆；没有则用全部记忆
    _vocab = set()
    _active = (cfg.get("active_memory") or "").strip()
    try:
        import model_memory as _MM
        _picks = []
        if _active:
            _p = _MM.get_profile(_active)
            if _p:
                _picks = [_p]
        if not _picks:
            for _pp in _MM.list_profiles():
                _p = _MM.get_profile(_pp["name"])
                if _p:
                    _picks.append(_p)
        for _prof in _picks:
            for _c in (_prof.get("categories") or []):
                _cn = _c.get("name")
                if _cn:
                    _vocab.add(_cn)
    except Exception:
        pass
    _vocab = sorted([v for v in _vocab if v], key=len, reverse=True)  # 长词优先

    groups = {}
    for b in bodies:
        n = (b.get("name") or "").strip()
        if not n:
            continue
        g = None
        _nl = n.lower()
        if any(k in _nl for k in (u"角件", u"角块", u"corner casting", u"corner fitting", u"corner block")):
            g = u"角件"
        # ---- 按尺寸识别（名字被改乱后靠这个恢复）----
        if g is None:
            try:
                _d = sorted([b.get("lx") or 0, b.get("ly") or 0, b.get("lz") or 0])
                _d0, _d2 = _d[0], _d[2]
                _generic = (u"结构件" in n) or (u"块体" in n) or (u"未分类" in n)
                if _generic and 100 <= _d0 and _d2 <= 260:
                    g = u"角件"                     # 118×162×178 / 125×162×178 / 118×178×218
                elif _generic and 20 <= _d0 <= 30 and 60 <= _d[1] <= 90 and 60 <= _d2 <= 90:
                    g = u"小三角支撑"                # 25×75×75
            except Exception:
                g = None

        # 储罐单独成类：名字含"储罐"，或名字是"块体"且已被抑制
        if (u"储罐" in n) or ((u"块体" in n) and body_suppressed(b)):
            g = u"储罐"
        for v in (_vocab if g is None else []):   # 关键词命中（长词优先）
            if v and v in n:
                g = v
                break
        if g is None:                    # 没命中 -> 去掉末尾序号
            import re as _re2
            _m2 = _re2.match(r"^(.*?)[_\- ](\d{1,3})$", n)
            g = _m2.group(1) if _m2 else n
        groups.setdefault(g, []).append(b)

    # 已有控制项的类别名
    ctrl_info = {}
    try:
        sc = call_bridge("scan_categories", timeout=90)
        for c in (sc.get("categories") or []):
            n = c.get("name")
            if n and n != "未覆盖":
                ctrl_info[n] = {"size": c.get("size_mm"),
                                "method": c.get("method")}
    except Exception:
        pass
    ctrl_names = set(ctrl_info.keys())

    cats = []
    for g, items in groups.items():
        names = [x.get("name") for x in items]
        sup_n = sum(1 for x in items if x.get("suppressed"))
        walls = []
        for x in items:
            dims = sorted([x.get("lx") or 0, x.get("ly") or 0, x.get("lz") or 0])
            if dims[0] > 0:
                walls.append(dims[0])
        rec = None
        basis = None
        if walls:
            walls.sort()
            med = walls[len(walls) // 2]
            rec = max(2.0, min(40.0, round(med * 2.5, 1)))
            basis = "2.5×壁厚（中位 %.2f mm）" % med
        _ci = ctrl_info.get(g) or {}
        size = _ci.get("size") if _ci.get("size") is not None else sz.get(g)
        _method = _ci.get("method") or md.get(g) or ("Sweep" if (g in thin or g in sw) else "Automatic")
        cats.append({
            "name": g, "bodies": len(names), "body_names": names[:400],
            "size_mm": size, "size_recommended": rec, "size_basis": basis,
            "method": _method,
            "is_thin_cat": g in thin, "is_hole_cat": g in hole,
            "is_locked": g in lock, "is_sweep_ok": g in sw,
            "source": "name",
            "suppressed": sup_n,
            "is_all_suppressed": (sup_n == len(names) and len(names) > 0),
            "light": "red", "light_reason": "",
        })
    # 去重：同名类别合并（防止名字里夹杂不可见差异）
    merged = {}
    for c in cats:
        k = c["name"]
        if k not in merged:
            merged[k] = c
        else:
            have = set(merged[k].get("body_names") or [])
            for n in (c.get("body_names") or []):
                if n not in have:
                    merged[k]["body_names"].append(n)
                    have.add(n)
            merged[k]["bodies"] = len(have)
    cats = list(merged.values())

    _setts = cfg.get("settings") or {}
    _minsize = _setts.get("MinimumSize") or 10
    for _c in cats:
        _n = _c["name"]
        _cnt = len(_c.get("body_names") or [])
        _sup = _c.get("suppressed") or 0
        if _sup and _sup >= _cnt:
            _c["light"] = "muted"
            _c["light_reason"] = "全部已抑制（不参与网格）"
            continue
        if _n not in ctrl_names:
            _c["light"] = "red"
            _c["light_reason"] = "Mesh 里没有该类别控制项（点「应用设置与尺寸」生成）"
            continue
        _probs = []
        _szv = _c.get("size_mm")
        if _szv is None:
            _probs.append("控制项没设尺寸")
        else:
            if _szv < _minsize:
                _probs.append("尺寸 %g 小于最小尺寸 %g" % (_szv, _minsize))
            _rec = _c.get("size_recommended")
            if _rec and _szv > _rec * 3:
                _probs.append("尺寸 %g 远大于推荐 %g，易畸形" % (_szv, _rec))
        if _c.get("method") == "Sweep" and _n not in sw:
            _probs.append("扫掠不适用于不规则件，建议改自动")
        if _probs:
            _c["light"] = "yellow"
            _c["light_reason"] = "；".join(_probs)
        else:
            _c["light"] = "green"
            _c["light_reason"] = ("已建控制项：%g mm" % _szv) if _szv is not None else "已建控制项"

    cats.sort(key=lambda c: -c["bodies"])
    return {"ok": True, "categories": cats,
            "total_bodies": len(bodies), "methods_available":
            ["Automatic", "Tetrahedrons", "HexDominant", "Sweep", "MultiZone", "CutCell"],
            "source": "name", "hole_cats": hole, "locked_cats": lock,
            "sweep_ok": sw, "suggestion": None}


def regroup_by_name(dry=False):
    """按体名前缀重建 Geometry 分组"""
    sys.path.insert(0, APP_DIR)
    lb = call_bridge("list_bodies", timeout=300)
    if not lb.get("ok"):
        return {"ok": False, "error": lb.get("error") or "读不到体"}
    bodies = lb.get("bodies") or []
    groups = {}
    for b in bodies:
        n = (b.get("name") or "").strip()
        if not n:
            continue
        g = n
        # 去掉末尾的 _01 / -3 / (2) 之类序号
        i = len(g) - 1
        while i >= 0 and (g[i].isdigit() or g[i] in "_- ()"):
            i -= 1
        if i > 0:
            g = g[:i + 1].rstrip("_- ()")
        elif g == n:
            # 没有序号：用整体名做组
            g = n
        groups.setdefault(g, []).append(n)
    items = [{"group": k, "bodies": v} for k, v in groups.items() if v]
    if dry:
        return {"ok": True, "dry": True,
                "groups": [{"name": k, "count": len(v)} for k, v in groups.items()]}
    r = call_bridge("group_geometry", {"items": items}, timeout=3600)
    return {"ok": bool(r.get("ok")), "made": len(r.get("groups") or []),
            "moved": r.get("moved") or 0, "failed": r.get("failed") or [],
            "detail": r.get("groups") or []}


def _snapshot_groups():
    """当前 Geometry 分组快照 {名字: [体名]}"""
    try:
        gg = call_bridge("geom_groups", timeout=300)
        out = {}
        for g in (gg.get("groups") or []):
            ns = list(g.get("bodies") or [])
            if ns:
                out[g.get("name")] = ns
        return out
    except Exception:
        return {}


def _verify_groups(expected):
    """校验分组是否都建好；返回缺失/不一致列表"""
    try:
        gg = call_bridge("geom_groups", timeout=300)
        have = {}
        for g in (gg.get("groups") or []):
            have[g.get("name")] = set(g.get("bodies") or [])
        bad = []
        for name, members in expected.items():
            got = have.get(name)
            if got is None:
                bad.append({"group": name, "reason": "缺失",
                            "want": len(members), "got": 0})
                continue
            want = set(members)
            if got != want:
                bad.append({"group": name, "reason": "成员不一致",
                            "want": len(want), "got": len(got),
                            "missing": sorted(want - got)[:5],
                            "extra": sorted(got - want)[:5]})
        return bad
    except Exception as e:
        return [{"group": "-", "reason": "校验失败: %s" % str(e)[:80]}]


def _restore_groups(snapshot):
    """用快照把分组重建回去（尽力而为）"""
    if not snapshot:
        return {"ok": False, "error": "没有快照"}
    items = [{"group": k, "bodies": v} for k, v in snapshot.items() if v]
    try:
        call_bridge("ungroup_folders", {"names": ["*"]}, timeout=1800)
        r = call_bridge("group_geometry", {"items": items}, timeout=3600)
        return {"ok": bool(r.get("ok")), "groups": r.get("groups"),
                "failed": r.get("failed")}
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}


def scan_groups():
    """扫描分组（不改模型）：返回 {ok, groups:{类别: [体名]}, total, source}
       与 ① 扫描（/api/auto_scan）完全同源：几何识别 + 人工覆盖
    """
    lb = call_bridge("list_bodies", timeout=300)
    if not lb.get("ok"):
        return {"ok": False, "groups": {},
                "error": lb.get("error") or "读不到体"}
    bodies = lb.get("bodies") or []
    try:
        r = _recognize_bodies(bodies)
        groups = merge_custom_groups(r.get("groups") or {})
        return {"ok": True, "groups": groups,
                "total": r.get("total") or len(bodies),
                "source": "recognize+overrides"}
    except Exception as e:
        return {"ok": False, "groups": {}, "error": str(e)[:160]}

def scan_model(profile_name=None):
    """全局扫描：每个体给出建议组名 + 几何依据（不改模型）"""
    sys.path.insert(0, APP_DIR)
    import experience
    import model_memory as M

    bodies = call_bridge("list_bodies", timeout=120)
    if not bodies.get("ok"):
        return {"ok": False, "error": bodies.get("error") or "读取体失败"}
    bl = bodies.get("bodies") or []

    prof = None
    if profile_name:
        prof = M.get_profile(profile_name)
    if prof is None:
        _cfg2 = load_config()
        _act2 = (_cfg2.get("active_memory") or "").strip()
        if _act2:
            prof = M.get_profile(_act2)
    if prof is None:
        pf = M.list_profiles()
        if pf:
            # 优先用"我的划分"（用户手工确认过的）
            names = [x["name"] for x in pf]
            pick = None
            for n in names:
                if "我的划分" in n:
                    pick = n
                    break
            prof = M.get_profile(pick or names[0])

    plan = []
    if prof:
        res = M.plan_for(bl, prof)
        for p in res.get("plan") or []:
            for n in p["bodies"]:
                plan.append({"body": n, "group": p["category"],
                             "size": p.get("size")})
        unmatched = res.get("unmatched") or []
    else:
        unmatched = [b.get("name") for b in bl]

    # 补充几何依据与经验建议
    # 未匹配的体：先按"大立方体=储罐"规则归类
    feat_map = {b.get("name"): experience.features(b) for b in bl}
    by_name_raw = {b.get("name"): b for b in bl}
    tanks = []
    still_un = []
    for nm in unmatched:
        b = by_name_raw.get(nm)
        if b is not None and detect_tank(b):
            tanks.append(nm)
            plan.append({"body": nm, "group": "储罐", "size": 40.0})
        else:
            still_un.append(nm)
    unmatched = still_un

    rows = []
    for item in plan:
        f = feat_map.get(item["body"]) or {}
        adv = []
        try:
            adv = experience.advise(f, limit=2)
        except Exception:
            adv = []
        rows.append({"body": item["body"], "group": item["group"],
                     "size": item.get("size"),
                     "wall": f.get("wall"), "aspect": f.get("aspect"),
                     "hollow": f.get("hollow"),
                     "advice": adv[0] if adv else None})

    # 记忆没匹配到任何体 → 退回"按体名前缀分组"，保证扫描有结果
    if not rows:
        try:
            _pf = categories_by_prefix()
            if _pf.get("ok"):
                for _c in (_pf.get("categories") or []):
                    for _bn in (_c.get("body_names") or []):
                        _f = feat_map.get(_bn) or {}
                        rows.append({"body": _bn, "group": _c["name"],
                                     "size": _c.get("size_mm"),
                                     "wall": _f.get("wall"),
                                     "aspect": _f.get("aspect"),
                                     "hollow": _f.get("hollow"),
                                     "advice": None})
                unmatched = []
        except Exception:
            pass

    return {"ok": True,
            "profile": prof.get("name") if prof else None,
            "total": len(bl),
            "matched": len(plan),
            "unmatched": unmatched,
            "rows": rows,
            "groups": sorted(set(r["group"] for r in rows))}


def body_group_map():
    """体名 -> 所属组（按实际控制项）"""
    try:
        plan = call_bridge("read_plan", timeout=60)
    except Exception:
        return {}
    if not plan.get("ok"):
        return {}
    out = {}
    for c in plan.get("controls") or []:
        nm = c.get("name") or ""
        if nm.startswith("METHOD_"):
            continue
        g = nm
        for pre in ("SIZE_FIX_", "SIZE_", "SWEEP_", "SHELL_"):
            if g.startswith(pre):
                g = g[len(pre):]
                break
        for b in (c.get("bodies") or []):
            out.setdefault(b, g)
    return out


def body_risk_rows(limit=40):
    """按几何风险给体排序：壁厚/长细比/面数/单元数 -> 风险分与原因"""
    try:
        bodies = call_bridge("list_bodies", timeout=60)
        plan = call_bridge("read_plan", timeout=60)
        counts = call_bridge("body_counts", timeout=60)
    except Exception:
        return []
    if not bodies.get("ok"):
        return []
    els = {r.get("name"): r.get("elements") or 0
           for r in (counts.get("bodies") or [])}
    group_of = {}
    for c in ((plan.get("controls") if plan.get("ok") else None) or []):
        nm = c.get("name") or ""
        if nm.startswith("METHOD_"):
            continue
        g = nm
        for pre in ("SIZE_FIX_", "SIZE_", "SWEEP_", "SHELL_"):
            if g.startswith(pre):
                g = g[len(pre):]
                break
        for b in (c.get("bodies") or []):
            group_of.setdefault(b, g)

    rows = []
    for b in bodies.get("bodies") or []:
        dims = sorted([b.get("lx") or 0, b.get("ly") or 0, b.get("lz") or 0])
        if dims[0] <= 0:
            continue
        bbox = dims[0] * dims[1] * dims[2] or 1.0
        fill = max(0.0, min(1.0, (b.get("vol") or 0) / bbox))
        if fill >= 0.6:
            wall = dims[0]
        else:
            wall = 0.5 * dims[1] * (1.0 - max(0.0, 1.0 - fill) ** 0.5)
            wall = max(0.3, min(wall, dims[0]))
        aspect = (dims[2] / dims[0]) if dims[0] else 0
        e = els.get(b.get("name")) or 0
        # 风险分：薄壁 + 长细 + 单元占比
        score = 0.0
        if fill < 0.6:
            score += 2.0 * (40.0 / max(wall, 0.3))
        score += 1.5 * min(aspect, 50) / 10.0
        score += 1.0 * (e / 50000.0)
        why = []
        if fill < 0.6 and wall < 4:
            why.append(u"薄壁 %.1fmm" % wall)
        if aspect > 20:
            why.append(u"长细比 %.0f" % aspect)
        if e > 50000:
            why.append(u"单元多 %.0f万" % (e / 10000.0))
        rows.append({"name": b.get("name"), "group": group_of.get(b.get("name"), u"-"),
                     "wall": round(wall, 2), "aspect": round(aspect, 1),
                     "elements": e, "score": round(score, 1),
                     "why": u"、".join(why) or u"形状/尺寸一般"})
    rows.sort(key=lambda d: -d["score"])
    return rows[:limit]


def compute_light(item: dict, cfg: dict) -> tuple:
    """状态灯：green=尺寸方法都配好；yellow=配置有问题；red=未配置"""
    settings = cfg.get("settings") or {}
    try:
        floor = float(settings.get("MinimumSize") or 10.0)
        cap = float(settings.get("ElementSize") or 40.0)
    except Exception:
        floor, cap = 10.0, 40.0

    size = item.get("size_mm")
    method = item.get("method") or "Automatic"
    shells = item.get("shells") or 0

    if not item.get("has_size_ctrl"):
        return "red", "没有尺寸控制项"
    if size is None:
        return "yellow", "尺寸未设置（跟随全局 %g mm）" % cap
    if size < floor - 1e-6 or size > cap + 1e-6:
        return "yellow", "尺寸 %g 超出 %g~%g mm" % (size, floor, cap)
    if shells and method in ("Sweep", "MultiZone"):
        return "yellow", "含壳体，不支持%s" % method
    if method != "Automatic" and not item.get("has_method_ctrl"):
        return "yellow", "方法控制项缺失"
    if method == "Automatic" and item.get("has_method_ctrl"):
        return "yellow", "存在多余的方法控制项"
    return "green", "尺寸/方法已配置"


# ============================================================================
#  IPC
# ============================================================================
def _read_json(path):
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, default=str)
    if os.path.isfile(path):
        os.remove(path)
    os.rename(tmp, path)


AGENTS_DIR = os.path.join(IPC_DIR, "agents")
_TARGET = {"pid": None}


def _agents_raw():
    """读取 ipc/agents 下的注册文件，返回仍活着的实例"""
    out = []
    try:
        if not os.path.isdir(AGENTS_DIR):
            return out
        for fn in os.listdir(AGENTS_DIR):
            if not fn.endswith(".json"):
                continue
            d = _read_json(os.path.join(AGENTS_DIR, fn)) or {}
            pid = d.get("pid")
            if not pid:
                continue
            age = time.time() - os.path.getmtime(os.path.join(AGENTS_DIR, fn))
            if age > 20:
                continue
            d["age"] = round(age, 1)
            out.append(d)
    except Exception:
        pass
    out.sort(key=lambda d: d.get("pid") or 0)
    return out


def _pid_alive(pid):
    """该 pid 是否还活着（ctypes，毫秒级）"""
    try:
        import ctypes
        import ctypes.wintypes as wt
        k32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        code = wt.DWORD()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == STILL_ACTIVE
    except Exception:
        return True

def agents_list():
    """在线实例 + 工程名（沿父进程找到 Workbench 的 wbpj）"""
    out = []
    for a in _agents_raw():
        if not _pid_alive(a.get("pid")):
            continue
        pid = a.get("pid")
        item = {"pid": pid, "version": a.get("version"),
                "busy": bool(a.get("busy")), "age": a.get("age"),
                "project": None, "path": None}
        try:
            item["project"], item["path"] = _project_of_pid(pid)
        except Exception:
            pass
        out.append(item)
    return out


_PID_PROJ = {}


def _project_of_pid(pid):
    """沿 Mechanical 的父进程（Workbench）读工程路径，缓存 60 秒"""
    now = time.time()
    c = _PID_PROJ.get(pid)
    if c and now - c[0] < 60:
        return c[1], c[2]
    name = path = None
    try:
        cmd = [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "$p=Get-CimInstance Win32_Process -Filter \"ProcessId=%d\";"
            "if($p){$q=Get-CimInstance Win32_Process -Filter "
            "\"ProcessId=$($p.ParentProcessId)\";"
            "if($q){$q.CommandLine}} else {''}" % pid
        ]
        r = subprocess.run(cmd, capture_output=True, timeout=15,
                           creationflags=0x08000000)
        text = (r.stdout or b"").decode("mbcs", "replace")
        m = re.search(r'([A-Za-z]:[^"]*?\.wbpj)', text, re.I)
        if m:
            path = m.group(1).strip().strip('"')
            base = path.replace("/", "\\").split("\\")[-1]
            name = base[:-5] if base.lower().endswith(".wbpy") else base
            if name.lower().endswith(".wbpj"):
                name = name[:-5]
    except Exception:
        pass
    _PID_PROJ[pid] = (now, name, path)
    return name, path


TARGET_FILE = os.path.join(IPC_DIR, "target.json")


def _target_load():
    try:
        with open(TARGET_FILE, encoding="utf-8") as f:
            return (json.load(f) or {}).get("pid")
    except Exception:
        return None


def _target_save(pid):
    try:
        os.makedirs(IPC_DIR, exist_ok=True)
        with open(TARGET_FILE, "w", encoding="utf-8") as f:
            json.dump({"pid": pid}, f)
    except Exception:
        pass


def target_pid():
    """当前选中的实例：内存 → target.json → 第一个在线实例
       注意：target.json 记录的是"用户选择"，只要那个 Mechanical 进程还在就认它
             （代理文件可能暂时过期，但进程在就说明模型还开着）
    """
    alive = [a["pid"] for a in _agents_raw()]
    # 进程集合必须一直算（带缓存，毫秒级）：
    # 长任务期间代理文件不刷新，若只看代理文件会把目标误判为离线
    procs = set()
    try:
        procs = set(p["pid"] for p in _list_mech_procs())
    except Exception:
        procs = set()

    cur = _TARGET.get("pid")
    if cur in alive or cur in procs:
        return cur

    saved = _target_load()
    if saved is not None and (saved in alive or saved in procs):
        _TARGET["pid"] = saved
        return saved

    if alive:
        _TARGET["pid"] = alive[0]
        return alive[0]
    if procs:
        pick = sorted(procs)[0]
        _TARGET["pid"] = pick
        return pick
    _TARGET["pid"] = None
    return None


def bridge_alive(max_age=15.0) -> bool:
    """目标实例是否在线"""
    return target_pid() is not None


def _call_bridge_impl(op: str, payload: dict | None = None, timeout: float | None = None) -> dict:
    os.makedirs(IPC_DIR, exist_ok=True)
    seq = uuid.uuid4().hex[:12]
    timeout = timeout if timeout is not None else OP_TIMEOUT.get(op, 120)

    pid = target_pid()
    if pid is None:
        return {"ok": False, "error": "没有在线的 Mechanical 实例"}
    cmd_path = os.path.join(IPC_DIR, "cmd_%d.json" % pid)
    res_path = os.path.join(IPC_DIR, "result_%d.json" % pid)

    # 按实例独立文件队列，由外层 _PID_LOCKS[pid] 保证单实例串行，不再用全局锁互堵
    try:
        if os.path.isfile(res_path):
            os.remove(res_path)
    except Exception:
        pass
    _write_json(cmd_path, {"seq": seq, "op": op, "payload": payload or {}})

    deadline = time.time() + timeout
    while time.time() < deadline:
        res = _read_json(res_path)
        if res and res.get("seq") == seq:
            try:
                os.remove(res_path)
            except Exception:
                pass
            return _repair_ipy_mojibake(res)
        time.sleep(0.4)

    return {
        "ok": False,
        "error": (
            "桥接代理超时（%ss）。请在 Mechanical 的 Scripting 面板运行：\n"
            "execfile(\"D:/ai/meshkit/app/bridge_agent.py\")" % int(timeout)
        ),
        "bridge_offline": True,
    }


# ============================================================================
#  HTTP
# ============================================================================

READ_OPS = frozenset((
    "ping", "status", "list_bodies", "geom_groups", "read_plan",
    "scan_categories", "validate_controls", "body_counts", "failed_detail",
    "mesh_messages", "mesh_error_forensics", "diagnose", "quality_metrics", "get_params",
    "probe_tree", "probe_geom_groups", "project_info", "probe_ctrl_scope",
    "list_named_selections",
))


_PID_LOCKS = {}
_PID_LOCK_TS = {}


def _pid_lock(pid):
    """每个实例一把锁：一个实例卡住不影响另一个"""
    pid = int(pid or 0)
    lk = _PID_LOCKS.get(pid)
    if lk is None:
        lk = threading.RLock()
        _PID_LOCKS[pid] = lk
    return lk


def reset_bridge_locks():
    """强制丢弃所有按实例锁（卡死时用）"""
    n = len(_PID_LOCKS)
    _PID_LOCKS.clear()
    _PID_LOCK_TS.clear()
    return n


def call_bridge(op, payload=None, timeout=None, wait=None):
    """串行化包装（按实例）：读操作拿不到锁立刻返回 busy，写操作最多等 180 秒"""
    pid = target_pid()
    if pid is None:
        return {"ok": False, "error": "没有在线的 Mechanical 实例"}
    lk = _pid_lock(pid)
    if wait is None:
        # 读操作排队等 12 秒（页面会并发发多个读请求，直接拒绝会让列表空白）
        wait = 12.0 if op in READ_OPS else 180.0
    if not lk.acquire(timeout=wait):
        held = round(time.time() - _PID_LOCK_TS.get(int(pid), time.time()), 1)
        return {"ok": False, "busy": True,
                "error": "该实例正在忙（上一个操作已占用 %.0f 秒），可稍候或点「解除卡住」" % max(held, 0)}
    _PID_LOCK_TS[int(pid)] = time.time()
    try:
        return _call_bridge_impl(op, payload, timeout)
    finally:
        try:
            lk.release()
        except Exception:
            pass
        _PID_LOCK_TS.pop(int(pid), None)


_JOBS = {}
_JOBS_LOCK = threading.Lock()


def _prune_jobs_locked():
    if len(_JOBS) <= 50:
        return
    ordered = sorted(_JOBS.items(), key=lambda kv: kv[1].get("created_at", 0))
    for k, _ in ordered[:-50]:
        if _JOBS[k].get("status") != "running":
            _JOBS.pop(k, None)


def _start_async_job(op, fn):
    jid = uuid.uuid4().hex[:12]
    job = {
        "job_id": jid, "op": op, "status": "running",
        "created_at": time.time(), "finished_at": None,
        "result": None, "error": None,
    }
    with _JOBS_LOCK:
        _JOBS[jid] = job
        _prune_jobs_locked()

    def _run():
        try:
            res = fn()
            with _JOBS_LOCK:
                job["result"] = res
                job["status"] = "done" if (isinstance(res, dict) and res.get("ok")) else "error"
                if isinstance(res, dict) and not res.get("ok"):
                    job["error"] = res.get("error") or ""
                job["finished_at"] = time.time()
        except Exception:
            with _JOBS_LOCK:
                job["status"] = "error"
                job["error"] = traceback.format_exc()
                job["result"] = {"ok": False, "error": job["error"]}
                job["finished_at"] = time.time()

    threading.Thread(target=_run, daemon=True).start()
    return jid


# ============================================================================
#  SpaceClaim 只读体检通道（scdm_agent.py 在 SpaceClaim 的 Scripting 里运行）
# ============================================================================
SCDM_CMD_PATH = os.path.join(IPC_DIR, "scdm_cmd.json")
SCDM_RES_PATH = os.path.join(IPC_DIR, "scdm_result.json")
SCDM_STATE_PATH = os.path.join(IPC_DIR, "scdm_state.json")
SCDM_CONNECT_CMD = (
    'import os;os.environ["MESHKIT_ROOT"]=r"%s";execfile(r"%s")'
) % (ROOT, os.path.join(APP_DIR, "scdm_agent.py").replace("\\", "/"))


def scdm_state(max_age=20.0):
    """SpaceClaim 代理是否在线：读心跳文件"""
    d = _read_json(SCDM_STATE_PATH)
    if not d:
        return {"ok": False, "online": False, "error": "未加载 scdm_agent.py"}
    try:
        ts = time.mktime(time.strptime(d.get("ts") or "", "%Y-%m-%d %H:%M:%S"))
        age = time.time() - ts
    except Exception:
        age = 9999
    d["age"] = round(age, 1)
    d["online"] = age <= max_age
    d["ok"] = True
    return d


def call_scdm(op, payload=None, timeout=120):
    """给 SpaceClaim 代理下命令（单实例，文件队列）"""
    try:
        if os.path.isfile(SCDM_RES_PATH):
            os.remove(SCDM_RES_PATH)
    except Exception:
        pass
    seq = uuid.uuid4().hex[:12]
    try:
        _write_json(SCDM_CMD_PATH, {"seq": seq, "op": op, "payload": payload or {}})
    except Exception as e:
        return {"ok": False, "error": "写命令失败: %s" % str(e)[:80]}
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.25)
        d = _read_json(SCDM_RES_PATH)
        if d and d.get("seq") == seq:
            try:
                os.remove(SCDM_RES_PATH)
            except Exception:
                pass
            return d
    return {"ok": False, "timeout": True,
            "error": "SpaceClaim 代理超时（%ss）" % int(timeout)}


def scdm_connect():
    """把加载命令放进剪贴板，并给出指引"""
    ok = _set_clipboard(SCDM_CONNECT_CMD)
    return {"ok": True, "clipboard": ok, "command": SCDM_CONNECT_CMD,
            "state": scdm_state(),
            "message": "命令已复制到剪贴板：到 SpaceClaim 的 Scripting 面板粘贴后按 Run"}


# ---------------------------------------------------------------------------
#  SpaceClaim 全自动体检（headless）
# ---------------------------------------------------------------------------
SCDM_BATCH_SCRIPT = os.path.join(APP_DIR, "scdm_batch.py")
SCDM_TEMP = os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Temp"
SCDM_JOB = os.path.join(SCDM_TEMP, "meshkit_scdm_job.json")
SCDM_RESULT = os.path.join(SCDM_TEMP, "meshkit_scdm_result.json")


SCDM_LIVE_CMD = os.path.join(SCDM_TEMP, "meshkit_scdm_live_cmd.json")
SCDM_LIVE_RES = os.path.join(SCDM_TEMP, "meshkit_scdm_live_res.json")
SCDM_LIVE_STATE = os.path.join(SCDM_TEMP, "meshkit_scdm_live_state.json")
SCDM_LIVE_SCRIPT = os.path.join(SCDM_TEMP, "meshkit_scdm_live_agent.py")


def _read_json_utf8sig(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return None


def _win_pid_alive(pid):
    try:
        pid = int(pid or 0)
        if pid <= 0:
            return False
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def _scdm_list_live_instances(max_age=15.0):
    """枚举全部在线 SpaceClaim 实时插件窗口（按有文档优先、最近心跳排序）"""
    import glob as _glob
    base_dir = os.path.dirname(SCDM_LIVE_STATE)
    out = []
    seen_pids = set()
    for p in _glob.glob(os.path.join(base_dir, "meshkit_scdm_live_state_*.json")):
        d = _read_json_utf8sig(p)
        if not d:
            continue
        try:
            ts = time.mktime(time.strptime(d.get("ts") or "", "%Y-%m-%d %H:%M:%S"))
            age = time.time() - ts
        except Exception:
            age = 9999.0
        pid = int(d.get("pid") or 0)
        if not pid or pid in seen_pids:
            continue
        online = (age <= max_age) or (age <= 300.0 and _win_pid_alive(pid))
        if not online:
            continue
        seen_pids.add(pid)
        out.append({
            "pid": pid,
            "doc": (d.get("doc") or "").strip(),
            "age": round(age, 1),
            "version": d.get("version"),
            "mode": d.get("mode"),
            "is_modified": bool(d.get("is_modified", False)),
            "undo_count": int(d.get("undo_count") or 0),
            "live_sig": str(d.get("live_sig") or ""),
            "online": True,
        })
    # 有实际模型路径的窗口排在空白 Design 窗口前面
    out.sort(key=lambda x: (0 if x.get("doc") else 1, x.get("age", 999.0)))
    return out


def scdm_live_status(max_age=15.0, target_pid=0):
    """检查 SpaceClaim 实时联动代理心跳（全走 %TEMP%，多窗口时优先选有文档的在线窗口，并返回全部在线 instances）"""
    cmd_str = 'execfile(r"%s")' % SCDM_LIVE_SCRIPT
    instances = _scdm_list_live_instances(max_age=max_age)
    if target_pid:
        pid_path = os.path.join(os.path.dirname(SCDM_LIVE_STATE),
                                "meshkit_scdm_live_state_%d.json" % int(target_pid))
        d = _read_json_utf8sig(pid_path) if os.path.isfile(pid_path) else None
    else:
        # 优先取已有打开文档的在线实例，避免被空白 Design26 窗口抢占默认路由
        if instances:
            best = instances[0]
            return {
                "ok": True,
                "online": True,
                "age": best["age"],
                "pid": best["pid"],
                "version": best["version"],
                "mode": best["mode"],
                "doc": best["doc"],
                "is_modified": best.get("is_modified", False),
                "undo_count": best.get("undo_count", 0),
                "live_sig": best.get("live_sig", ""),
                "instances": instances,
                "cmd": cmd_str,
            }
        d = _read_json_utf8sig(SCDM_LIVE_STATE)
    if not d:
        return {"ok": True, "online": False, "instances": instances, "cmd": cmd_str}
    try:
        ts = time.mktime(time.strptime(d.get("ts") or "", "%Y-%m-%d %H:%M:%S"))
        age = time.time() - ts
    except Exception:
        age = 9999.0
    pid = d.get("pid")
    online = (age <= max_age) or (age <= 300.0 and _win_pid_alive(pid))
    return {
        "ok": True,
        "online": online,
        "age": round(age, 1),
        "pid": pid,
        "version": d.get("version"),
        "mode": d.get("mode"),
        "doc": (d.get("doc") or "").strip(),
        "is_modified": bool(d.get("is_modified", False)),
        "undo_count": int(d.get("undo_count") or 0),
        "live_sig": str(d.get("live_sig") or ""),
        "instances": instances,
        "cmd": cmd_str,
    }


_SCDM_LIVE_LOCK = threading.Lock()
_SCDM_HL_GEN_LOCK = threading.Lock()
_SCDM_HL_GEN = 0


def _write_json_atomic(path, obj):
    tmp = path + "." + uuid.uuid4().hex[:6] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def scdm_live_highlight(dims_list=None, mode="", tol_mm=0.6, timeout=6.0, bboxes=None, target_pid=0):
    """向 SpaceClaim 实时联动代理发送高亮指令（加锁串行 + 最新优先防踩踏，0.2s 内同步高亮）"""
    global _SCDM_HL_GEN
    with _SCDM_HL_GEN_LOCK:
        _SCDM_HL_GEN += 1
        my_gen = _SCDM_HL_GEN

    st = scdm_live_status(target_pid=target_pid)
    if not st.get("online"):
        cmd_str = st.get("cmd") or ('execfile(r"%s")' % SCDM_LIVE_SCRIPT)
        copied = False
        try:
            copied = bool(_set_clipboard(cmd_str))
        except Exception:
            pass
        return {"ok": False, "offline": True, "cmd": cmd_str, "clipboard": copied,
                "error": "SpaceClaim 实时联动代理未启动"}

    with _SCDM_LIVE_LOCK:
        # 若排队期间已有更新的高亮请求到达，直接跳过本次旧请求，避免覆盖最新选中
        if my_gen != _SCDM_HL_GEN:
            return {"ok": True, "superseded": True, "matched": 0}
        try:
            if os.path.isfile(SCDM_LIVE_RES):
                os.remove(SCDM_LIVE_RES)
        except Exception:
            pass
        seq = uuid.uuid4().hex[:12]
        payload = {"mode": mode or "", "tol_mm": float(tol_mm or 0.6)}
        if dims_list:
            payload["dims_list"] = dims_list
        if bboxes:
            payload["bboxes"] = bboxes
        cmd_obj = {"seq": seq, "op": "highlight", "payload": payload}
        if target_pid:
            cmd_obj["target_pid"] = int(target_pid)
        _write_json_atomic(SCDM_LIVE_CMD, cmd_obj)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.05)
            res = _read_json_utf8sig(SCDM_LIVE_RES)
            if res and res.get("seq") == seq:
                return res
        return {"ok": False, "timeout": True, "error": "SpaceClaim 实时联动响应超时"}


def scdm_live_cmd(op, payload=None, timeout=15.0, target_pid=0):
    """通用向 SpaceClaim 实时插件发送命令（加锁串行 + target_pid 多窗口路由）"""
    st = scdm_live_status(target_pid=target_pid)
    if not st.get("online"):
        return {"ok": False, "offline": True, "error": "SpaceClaim 实时插件未在线"}
    with _SCDM_LIVE_LOCK:
        try:
            if os.path.isfile(SCDM_LIVE_RES):
                os.remove(SCDM_LIVE_RES)
        except Exception:
            pass
        seq = uuid.uuid4().hex[:12]
        cmd_obj = {"seq": seq, "op": op, "payload": payload or {}}
        if target_pid:
            cmd_obj["target_pid"] = int(target_pid)
        _write_json_atomic(SCDM_LIVE_CMD, cmd_obj)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.08)
            res = _read_json_utf8sig(SCDM_LIVE_RES)
            if res and res.get("seq") == seq:
                return res
        return {"ok": False, "timeout": True, "error": "SpaceClaim 实时插件响应超时"}


def scdm_live_suppress(dims_list=None, suppress=True, hide=True, tol_mm=0.6, target_pid=0, bboxes=None):
    """优先走实时插件完成抑制/取消抑制并保存（支持精确 bboxes 与 target_pid 多窗口路由），同时即时刷新缓存分类表"""
    dims = dims_list or []
    boxes = bboxes or []
    if not dims and not boxes:
        return {"ok": False, "error": "未指定规格组或目标包围盒"}
    op = "suppress" if suppress else "unsuppress"
    cmd_payload = {"dims_list": dims, "hide": bool(hide), "tol_mm": float(tol_mm or 0.6)}
    if boxes:
        cmd_payload["bboxes"] = boxes
    r = scdm_live_cmd(op, cmd_payload, timeout=60.0, target_pid=target_pid)
    if not r.get("ok"):
        return r
    if r.get("ok"):
        _invalidate_scdm_mesh_cache()
    sv = scdm_live_cmd("save", {}, timeout=40.0, target_pid=target_pid)
    # 同步刷新本地缓存的 meshkit_scdm_result.json 并重算分类汇总
    updated_scan = None
    try:
        d = _read_json(SCDM_RESULT)
        if d and d.get("parts"):
            targets = [sorted([float(v) for v in x]) for x in dims if len(x) == 3]
            t_boxes = [[float(v) for v in b] for b in boxes if len(b) == 6]
            for it in d["parts"]:
                if t_boxes:
                    bb = it.get("bbox")
                    if not bb:
                        continue
                    mn, mx = bb["min"], bb["max"]
                    for tb in t_boxes:
                        if (abs(mn[0] - tb[0]) <= 3.0 and abs(mn[1] - tb[1]) <= 3.0 and abs(mn[2] - tb[2]) <= 3.0
                                and abs(mx[0] - tb[3]) <= 3.0 and abs(mx[1] - tb[4]) <= 3.0 and abs(mx[2] - tb[5]) <= 3.0):
                            it["suppressed"] = bool(suppress)
                            break
                else:
                    dm = it.get("dims")
                    if not dm:
                        continue
                    sd = sorted(dm)
                    for t in targets:
                        if all(abs(sd[k] - t[k]) <= float(tol_mm or 0.6) for k in range(3)):
                            it["suppressed"] = bool(suppress)
                            break
            # 复用 scdm_batch.py 里的 build_scan_summary 重算结构类别
            src = open(SCDM_BATCH_SCRIPT, "r", encoding="utf-8").read()
            cut = src.find("\ntry:\n    main()")
            ns = {"__name__": "scdm_batch_lib"}
            exec(compile(src[:cut], SCDM_BATCH_SCRIPT, "exec"), ns)
            d["scan_summary"] = ns["build_scan_summary"](d["parts"])
            _write_json(SCDM_RESULT, d)
            updated_scan = d
    except Exception:
        pass
    out = {
        "ok": True,
        "live": True,
        "suppress": bool(suppress),
        "suppress_result": {"matched": r.get("matched", 0), "changed": r.get("changed", 0), "saved": bool(sv.get("saved"))},
    }
    if updated_scan:
        out["parts"] = updated_scan.get("parts")
        out["scan_summary"] = updated_scan.get("scan_summary")
        out["body_count"] = updated_scan.get("body_count")
        out["model"] = updated_scan.get("model")
        out["doc"] = updated_scan.get("doc")
    return out


def scdm_exe():
    """定位 SpaceClaim.exe"""
    root = os.environ.get("AWP_ROOT221") or os.environ.get("AWP_ROOT")
    cands = []
    if root:
        cands.append(os.path.join(root, "scdm", "SpaceClaim.exe"))
        cands.append(os.path.join(root, "SCDM", "SpaceClaim.exe"))
    cands += [
        r"D:\Program Files\ANSYS Inc\v221\scdm\SpaceClaim.exe",
        r"C:\Program Files\ANSYS Inc\v221\scdm\SpaceClaim.exe",
        r"D:\Program Files\ANSYS Inc\v221\SCDM\SpaceClaim.exe",
        r"C:\Program Files\ANSYS Inc\v221\SCDM\SpaceClaim.exe",
    ]
    for p in cands:
        if p and os.path.isfile(p):
            return p
    return None


_SCDM_MODELS_CACHE = {"ts": 0, "data": []}


def scdm_models(limit=30, refresh=False):
    """列出磁盘上最近的 .scdoc 模型（带 60 秒缓存，限制扫描深度）"""
    now = time.time()
    if (not refresh) and _SCDM_MODELS_CACHE["data"] \
            and now - _SCDM_MODELS_CACHE["ts"] < 60:
        return _SCDM_MODELS_CACHE["data"]
    import glob
    roots = []
    _home = os.path.expanduser("~")
    for r in (os.path.join("D:" + os.sep, "ai"),
              os.path.join("E:" + os.sep, "ai"),
              os.path.join(_home, "Desktop"),
              os.path.join(_home, "Documents")):
        if r and os.path.isdir(r):
            roots.append(r)
    found = []
    for root in roots:
        pats = [os.path.join(root, "*.scdoc"),
                os.path.join(root, "*", "*.scdoc"),
                os.path.join(root, "*", "*", "*.scdoc"),
                os.path.join(root, "*", "*", "*", "*.scdoc")]
        for pt in pats:
            try:
                for p in glob.glob(pt):
                    try:
                        st = os.stat(p)
                    except Exception:
                        continue
                    found.append({"path": p, "mtime": st.st_mtime,
                                  "size_mb": round(st.st_size / 1048576.0, 1)})
            except Exception:
                continue
    found.sort(key=lambda x: x["mtime"], reverse=True)
    seen = set()
    out = []
    for f in found:
        if f["path"] in seen:
            continue
        seen.add(f["path"])
        f["mtime_str"] = time.strftime("%m-%d %H:%M", time.localtime(f["mtime"]))
        out.append(f)
        if len(out) >= limit:
            break
    _SCDM_MODELS_CACHE["ts"] = now
    _SCDM_MODELS_CACHE["data"] = out
    return out


def _write_scdm_report(d, model, tol_mm, max_gap_mm):
    """将 SpaceClaim 体检结果写成 Markdown 报告到 reports/ 目录"""
    try:
        os.makedirs(REPORTS_DIR, exist_ok=True)
        base = os.path.splitext(os.path.basename(model or d.get("doc") or "model"))[0]
        safe = re.sub(r'[\\/:*?"<>|\s]+', '_', base).strip('_') or "model"
        ts = time.strftime("%Y%m%d_%H%M%S")
        fname = u"体检_%s_%s.md" % (safe, ts)
        fpath = os.path.join(REPORTS_DIR, fname)

        sym = d.get("symmetry") or {}
        pairs = d.get("pairs") or {}
        issues = sym.get("issues") or []
        gaps = pairs.get("gaps") or []
        interf = pairs.get("interference") or []
        isum = pairs.get("interference_summary") or {}
        parts = d.get("parts") or []

        def _fmt_pt(pt):
            if not pt:
                return "—"
            return "(%s)" % ", ".join(str(x) for x in pt)

        def _fmt_face(f):
            if not f:
                return "—"
            fid = f.get("id") or ("#F%s" % f.get("index", "?"))
            cen = _fmt_pt(f.get("center"))
            area = f.get("area_mm2")
            if area is not None:
                return "`%s` 中心 %s 面积 %s mm²" % (fid, cen, area)
            return "`%s` 中心 %s" % (fid, cen)

        lines = []
        lines.append("# SpaceClaim 模型体检报告：%s" % base)
        lines.append("")
        lines.append("- **模型路径**：`%s`" % (model or d.get("doc") or ""))
        lines.append("- **生成时间**：%s" % (d.get("ts") or time.strftime("%Y-%m-%d %H:%M:%S")))
        lines.append("- **体总数**：%s" % d.get("body_count", 0))
        lines.append("- **耗时**：%s 秒" % d.get("seconds", "?"))
        lines.append("- **参数**：对称公差 `%s mm`，最大间隙 `%s mm`" % (tol_mm, max_gap_mm))
        lines.append("")
        lines.append("## 一、体检摘要")
        lines.append("")
        lines.append("| 检查项 | 数量 | 说明 |")
        lines.append("|---|---:|---|")
        lines.append("| 对称/位置偏差 | %d | %d 组同尺寸，比对 %d 对 |" % (
            len(issues), sym.get("groups", 0), sym.get("checked", 0)))
        lines.append("| 疑似间隙（精确到面） | %d | ≤ %s mm |" % (len(gaps), max_gap_mm))
        lines.append("| 干涉（布尔求交分级） | %d | 真干涉 %d / 疑似过盈配合 %d / 疑似建模误差 %d |" % (
            len(interf),
            isum.get("真干涉", 0),
            isum.get("疑似过盈配合", 0),
            isum.get("疑似建模误差", 0)))
        lines.append("")

        lines.append("## 二、干涉分级明细（共 %d 对）" % len(interf))
        lines.append("")
        if interf:
            lines.append("| # | 分级 | 体 A | 体 B | 干涉体积 (mm³) | 干涉中心 (mm) | 穿透尺寸 (mm) | 占小体 (%) | 判定依据 |")
            lines.append("|---:|---|---|---|---:|---|---|---:|---|")
            for idx, x in enumerate(interf, 1):
                vol = x.get("volume_mm3")
                vol_s = ("%.3f" % vol) if vol is not None else "—"
                dims = x.get("dims_mm")
                dims_s = " × ".join(str(v) for v in dims) if dims else "—"
                lines.append("| %d | **%s** | %s | %s | %s | %s | %s | %s | %s |" % (
                    idx, x.get("level") or "—", x.get("a") or "", x.get("b") or "",
                    vol_s, _fmt_pt(x.get("center")), dims_s,
                    x.get("ratio_pct", "—"), x.get("reason") or ""))
        else:
            lines.append("未发现干涉。")
        lines.append("")

        lines.append("## 三、间隙明细（精确到面，共 %d 对）" % len(gaps))
        lines.append("")
        if gaps:
            lines.append("| # | 体 A | A 最近面（标识/中心） | 体 B | B 最近面（标识/中心） | 距离 (mm) | A 侧点 | B 侧点 |")
            lines.append("|---:|---|---|---|---|---:|---|---|")
            for idx, g in enumerate(gaps, 1):
                lines.append("| %d | %s | %s | %s | %s | %.3f | %s | %s |" % (
                    idx, g.get("a") or "", _fmt_face(g.get("face_a")),
                    g.get("b") or "", _fmt_face(g.get("face_b")),
                    float(g.get("distance_mm") or 0.0),
                    _fmt_pt(g.get("point_a")), _fmt_pt(g.get("point_b"))))
        else:
            lines.append("未发现 ≤ %s mm 的间隙。" % max_gap_mm)
        lines.append("")

        lines.append("## 四、对称/位置偏差（共 %d 处）" % len(issues))
        lines.append("")
        if issues:
            lines.append("| # | 轴 | 体 A | 体 B | 期望 (mm) | 实际 (mm) | 偏差 (mm) | 建议平移 (mm) |")
            lines.append("|---:|---|---|---|---:|---:|---:|---:|")
            for idx, x in enumerate(issues, 1):
                lines.append("| %d | %s | %s | %s | %s | %s | %s | %s |" % (
                    idx, x.get("axis"), x.get("a"), x.get("b"),
                    x.get("expected"), x.get("actual"),
                    x.get("deviation"), x.get("suggest_shift")))
        else:
            lines.append("未发现明显对称/位置偏差。")
        lines.append("")

        if parts:
            lines.append("## 五、零件体清单（共 %d 个）" % len(parts))
            lines.append("")
            lines.append("| # | 体名 | 尺寸 (mm) | 中心 (mm) | 体积 (mm³) |")
            lines.append("|---:|---|---|---|---:|")
            for idx, p in enumerate(parts[:200], 1):
                dm = " × ".join(str(v) for v in (p.get("dims") or [])) or "—"
                lines.append("| %d | %s | %s | %s | %s |" % (
                    idx, p.get("name") or "", dm,
                    _fmt_pt(p.get("center")),
                    p.get("volume_mm3") if p.get("volume_mm3") is not None else "—"))
            if len(parts) > 200:
                lines.append("")
                lines.append("*（仅展示前 200 个体，共 %d 个）*" % len(parts))
            lines.append("")

        with open(fpath, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return fpath, fname
    except Exception as e:
        return None, str(e)


def _find_live_scdm_for_model(model="", target_pid=0):
    """在所有在线 SpaceClaim AddIn 心跳中精确匹配 target_pid 或 model 路径，避免多窗口串台"""
    pid = int(target_pid or 0)
    if pid > 0:
        st = scdm_live_status(max_age=180.0, target_pid=pid)
        if st and st.get("online"):
            return st
    want = os.path.normcase(os.path.abspath(model)) if model else ""
    import glob as _glob
    cands = []
    pat = os.path.join(os.path.dirname(SCDM_LIVE_STATE), "meshkit_scdm_live_state_*.json")
    for fp in _glob.glob(pat):
        try:
            d = _read_json_utf8sig(fp) or {}
            p = int(d.get("pid") or 0)
            if not p:
                continue
            st = scdm_live_status(max_age=180.0, target_pid=p)
            if not (st and st.get("online")):
                continue
            doc = (st.get("doc") or "").strip()
            if want and doc and os.path.normcase(os.path.abspath(doc)) == want:
                return st
            cands.append(st)
        except Exception:
            pass
    if not want and cands:
        cands.sort(key=lambda x: float(x.get("age") if x.get("age") is not None else 9999.0))
        return cands[0]
    return scdm_live_status(max_age=180.0, target_pid=pid)


def scdm_batch(op="all", model="", tol_mm=1.0, max_gap_mm=3.0,
               whitelist=None, timeout=900, extra_job=None, target_pid=0):
    """优先在已打开的 SpaceClaim 窗口内实时原地执行（免开关文件，严格按 target_pid 路由防多窗口串台）"""
    pid = int(target_pid or 0)
    st_live = _find_live_scdm_for_model(model=model, target_pid=pid)
    live_online = bool(st_live and st_live.get("online"))
    live_doc = (st_live.get("doc") or "").strip() if live_online else ""
    live_pid = int(st_live.get("pid") or 0) if live_online else 0
    same_doc = False
    if live_online:
        if pid and live_pid == pid:
            same_doc = True
        elif (not model) and live_doc:
            same_doc = True
        elif model and live_doc and os.path.normcase(os.path.abspath(live_doc)) == os.path.normcase(os.path.abspath(model)):
            same_doc = True

    if not same_doc and (not model or not os.path.isfile(model)):
        return {"ok": False, "error": "模型文件不存在且 SpaceClaim 实时插件未连接到目标窗口: %s" % (model or "（未指定）")}

    eff_model = model or live_doc
    job = {"op": op, "result": SCDM_RESULT,
           "tol_mm": float(tol_mm or 1.0),
           "max_gap_mm": float(max_gap_mm or 3.0),
           "whitelist": whitelist or []}
    if extra_job:
        job.update(extra_job)
    _write_json(SCDM_JOB, job)
    try:
        if os.path.isfile(SCDM_RESULT):
            os.remove(SCDM_RESULT)
    except Exception:
        pass
    t0 = time.time()

    # 1) 优先走目标 SpaceClaim 实时插件（严格带 target_pid，支持未保存/内存态文档直接原地执行）
    if not (extra_job or {}).get("force_headless") and same_doc and live_pid > 0:
        try:
            lr = scdm_live_cmd("run_script", {"script": SCDM_BATCH_SCRIPT},
                               timeout=min(float(timeout), 300.0), target_pid=live_pid)
            if lr.get("ok"):
                d = _read_json(SCDM_RESULT)
                if d:
                    d["seconds"] = round(time.time() - t0, 1)
                    d["model"] = eff_model or d.get("doc") or ""
                    d["pid"] = live_pid
                    d["live"] = True
                    if d.get("ok") and op in ("all", "gaps", "interference", "symmetry"):
                        rpath, rname = _write_scdm_report(
                            d, d["model"], job["tol_mm"], job["max_gap_mm"])
                        if rpath:
                            d["report_path"] = rpath
                            d["report_name"] = rname
                        else:
                            d["report_error"] = rname
                    return d
        except Exception:
            pass

    # 2) 回退：启动 headless SpaceClaim（仅当磁盘文件存在时）
    if not model or not os.path.isfile(model):
        return {"ok": False, "error": "实时 SpaceClaim 插件执行失败，且磁盘模型文件不存在: %s" % (eff_model or "（未保存）")}
    exe = scdm_exe()
    if not exe:
        return {"ok": False, "error": "未找到 SpaceClaim.exe"}
    # 注意：直接传参数，不要手工加引号（subprocess 会自己处理空格）
    args = [model,
            '/RunScript=%s' % SCDM_BATCH_SCRIPT,
            '/Headless=True', '/ExitAfterScript=True', '/Splash=False']
    import subprocess
    try:
        subprocess.Popen([exe] + args, close_fds=True)
    except Exception as e:
        return {"ok": False, "error": "启动 SpaceClaim 失败: %s" % str(e)[:120]}
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(1.0)
        d = _read_json(SCDM_RESULT)
        if d:
            d["seconds"] = round(time.time() - t0, 1)
            d["model"] = model
            if d.get("ok") and op in ("all", "gaps", "interference", "symmetry"):
                rpath, rname = _write_scdm_report(
                    d, model, job["tol_mm"], job["max_gap_mm"])
                if rpath:
                    d["report_path"] = rpath
                    d["report_name"] = rname
                else:
                    d["report_error"] = rname
            return d
    return {"ok": False, "timeout": True, "seconds": round(time.time() - t0, 1),
            "error": "体检超时（%ss）：模型可能过大，或 SpaceClaim 启动失败" % int(timeout)}


# ---------------------------------------------------------------------------
#  SpaceClaim 自动连接（不需要在 SCDM 里跑脚本）
# ---------------------------------------------------------------------------
def _scdm_windows():
    """枚举当前打开的 SpaceClaim 窗口（纯 ctypes，无依赖）"""
    out = []
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        found = []

        def _cb(hwnd, lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                title = buf.value
                if title.endswith("- SpaceClaim"):
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    found.append({"pid": int(pid.value),
                                  "title": title,
                                  "doc": title[:-len("- SpaceClaim")].strip()})
            except Exception:
                pass
            return True

        user32.EnumWindows(proc_type(_cb), 0)
        out = found
    except Exception:
        pass
    return out


def scdm_recent_files(limit=20):
    """从 SpaceClaim 的 journal 文件解析 MruFileList（最近真正打开过的模型路径）"""
    import glob as _g
    import re as _re
    appdata = os.environ.get("APPDATA") or ""
    jdir = os.path.join(appdata, "SpaceClaim", "Journal Files")
    if not os.path.isdir(jdir):
        return []
    files = []
    try:
        for p in _g.glob(os.path.join(jdir, "*.scjournal")):
            try:
                files.append((os.path.getmtime(p), p))
            except Exception:
                continue
    except Exception:
        return []
    files.sort(reverse=True)
    out = []
    seen = set()
    for ts, p in files[:40]:
        try:
            _f = open(p, "rb")
            try:
                raw = _f.read()
            finally:
                _f.close()
        except Exception:
            continue
        txt = raw.decode("utf-8", "replace")
        blocks = _re.findall(r"<MruFileList>(.*?)</MruFileList>", txt, _re.S)
        for b in blocks:
            for m in _re.findall(r"<string>(.*?)</string>", b, _re.S):
                path = m.strip()
                if not path.lower().endswith(".scdoc"):
                    continue
                if path in seen:
                    continue
                seen.add(path)
                out.append({"path": path,
                            "exists": os.path.isfile(path),
                            "journal_ts": ts,
                            "journal": os.path.basename(p)})
                if len(out) >= limit:
                    return out
    return out


def _scdm_pids():
    """获取当前正在运行的 SpaceClaim.exe PID 列表（不依赖窗口可见性）"""
    import subprocess as _sp
    import csv as _csv
    import io as _io
    pids = []
    try:
        si = _sp.STARTUPINFO()
        si.dwFlags |= _sp.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        out = _sp.check_output(
            ["tasklist", "/FI", "IMAGENAME eq SpaceClaim.exe", "/FO", "CSV", "/NH"],
            stderr=_sp.DEVNULL, timeout=5,
            creationflags=0x08000000, startupinfo=si
        )
        txt = out.decode("gbk", "replace")
        for row in _csv.reader(_io.StringIO(txt)):
            if len(row) >= 2 and "spaceclaim" in row[0].lower():
                try:
                    pids.append(int(row[1].strip()))
                except Exception:
                    pass
    except Exception:
        pass
    return pids


def _scdm_doc_from_journal(pid):
    """根据运行中的 SpaceClaim PID 读取其最新 journal，解析当前打开/保存的模型完整路径"""
    import glob as _g
    import re as _re
    appdata = os.environ.get("APPDATA") or ""
    jdir = os.path.join(appdata, "SpaceClaim", "Journal Files")
    if not os.path.isdir(jdir):
        return None
    matches = _g.glob(os.path.join(jdir, "*_%d.scjournal" % int(pid)))
    if not matches:
        return None
    matches.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    jpath = matches[0]
    try:
        with open(jpath, "rb") as f:
            raw = f.read()
        txt = raw.decode("utf-8", "replace")
    except Exception:
        return None
    # 按出现顺序找最后一次 SaveDesignCommand / OpenDocumentCommand
    last_path = ""
    for m in _re.finditer(
            r'DC=(?:SaveDesignCommand|OpenDocumentCommand),"([^"]+)"', txt):
        cand = m.group(1).strip()
        if cand:
            last_path = cand
    if not last_path:
        return None
    try:
        jts = os.path.getmtime(jpath)
    except Exception:
        jts = 0.0
    return {"path": last_path, "journal": os.path.basename(jpath), "journal_ts": jts}


def _scdm_running_instances():
    """汇总当前正在运行的 SpaceClaim 实例（优先读实时 AddIn 心跳文档路径，其次回退 journal）"""
    wins = _scdm_windows()
    win_by_pid = {}
    for w in wins:
        win_by_pid[w["pid"]] = w
    pids = _scdm_pids()
    for pid in win_by_pid:
        if pid not in pids:
            pids.append(pid)
    out = []
    for pid in pids:
        w = win_by_pid.get(pid) or {}
        st_live = scdm_live_status(max_age=180.0, target_pid=pid)
        live_online = bool(st_live and st_live.get("online") and int(st_live.get("pid") or 0) == int(pid))
        live_doc = (st_live.get("doc") or "").strip() if live_online else ""
        live_age = float(st_live.get("age")) if (live_online and st_live.get("age") is not None) else 9999.0
        jinfo = _scdm_doc_from_journal(pid) or {}
        path = live_doc or (jinfo.get("path") or "")
        exists = bool(path and os.path.isfile(path))
        size_mb = None
        mtime_str = ""
        if exists:
            try:
                st = os.stat(path)
                size_mb = round(st.st_size / 1048576.0, 1)
                mtime_str = time.strftime("%m-%d %H:%M", time.localtime(st.st_mtime))
            except Exception:
                pass
        doc = os.path.basename(path) if path else (w.get("doc") or "")
        out.append({
            "pid": pid,
            "title": w.get("title") or "",
            "doc": doc or ("SpaceClaim (PID %d)" % pid),
            "path": path,
            "exists": exists,
            "live_online": live_online,
            "live_age": round(live_age, 1) if live_online else None,
            "can_connect": bool(exists or live_online),
            "size_mb": size_mb,
            "mtime_str": mtime_str,
            "journal": jinfo.get("journal") or "",
            "journal_ts": jinfo.get("journal_ts") or 0.0,
        })
    # 只要实时在线或磁盘存在均视为可连接；最近活跃的实例优先排最前
    out.sort(key=lambda x: (
        0 if (x["live_online"] or x["exists"]) else 1,
        0 if x["live_online"] else 1,
        -(x["journal_ts"] or 0.0),
        x["live_age"] if x["live_age"] is not None else 9999.0,
        -x["pid"],
    ))
    return out


def scdm_auto_info():
    """连接信息：exe、版本、当前打开的 SpaceClaim 实例与文档、最近模型"""
    exe = scdm_exe()
    ver = ""
    if exe:
        try:
            import re as _re
            m = _re.search(r"v(\d{3})\\", exe)
            if m:
                v = m.group(1)
                ver = "20%s R%s" % (v[:2], v[2])
        except Exception:
            ver = ""
    instances = _scdm_running_instances()
    active = instances[0] if instances else None
    return {"ok": bool(exe), "mode": "auto", "exe": exe, "version": ver,
            "instances": instances,
            "active_instance": active,
            "windows": _scdm_windows(),
            "recent": scdm_recent_files(limit=12),
            "models": scdm_models(limit=10)}


def scdm_connect_auto():
    info = scdm_auto_info()
    if not info.get("ok"):
        info["error"] = "未找到 SpaceClaim.exe（可通过环境变量 AWP_ROOT221 指定）"
        return info
    act = info.get("active_instance")
    if act and (act.get("exists") or act.get("live_online")):
        sz_txt = ("，%s MB" % act.get("size_mb")) if act.get("size_mb") is not None else "（实时内存直连）"
        info["message"] = (
            "已连接当前打开的 SpaceClaim（PID %d · %s%s），可直接点「一键扫描整体」"
            % (act["pid"], act["doc"], sz_txt)
        )
    elif act:
        info["message"] = (
            "已检测到运行中的 SpaceClaim（PID %d），但当前文档尚未保存或路径不可用；"
            "请先在 SpaceClaim 中保存（Ctrl+S）或在下方选择模型" % act["pid"]
        )
    else:
        info["message"] = (
            "未检测到正在运行的 SpaceClaim 窗口；可从下方选择已有 .scdoc 模型直接扫描"
        )
    return info


def scdm_trim_column_tops(model="", timeout=300):
    """自动识别立柱顶面插入上方水平角板的重叠并将立柱顶面缩齐至 0.00mm 贴合（操作前自动备份）"""
    target = (model or "").strip()
    if not target:
        for ins in _scdm_running_instances():
            if ins.get("exists"):
                target = ins["path"]
                break
    if not target or not os.path.isfile(target):
        return {"ok": False, "error": "未找到目标模型文件"}
    bak_path = ""
    try:
        stem, ext = os.path.splitext(target)
        bak_cand = stem + "_立柱缩高前备份" + ext
        if not os.path.isfile(bak_cand):
            import shutil as _sh
            _sh.copy2(target, bak_cand)
        bak_path = bak_cand
    except Exception:
        pass
    res = scdm_batch(op="trim_column_tops", model=target, timeout=timeout,
                     extra_job={"save": True})
    if bak_path:
        res["backup_path"] = bak_path
    return res


def scdm_align_corner_columns(model="", timeout=300):
    """自动对齐四角内立柱到主纵梁内侧面与端梁内侧面（操作前自动备份）"""
    target = (model or "").strip()
    if not target:
        for ins in _scdm_running_instances():
            if ins.get("exists"):
                target = ins["path"]
                break
    if not target or not os.path.isfile(target):
        return {"ok": False, "error": "未找到目标模型文件"}
    bak_path = ""
    try:
        stem, ext = os.path.splitext(target)
        bak_cand = stem + "_立柱对齐前备份" + ext
        if not os.path.isfile(bak_cand):
            import shutil as _sh
            _sh.copy2(target, bak_cand)
        bak_path = bak_cand
    except Exception:
        pass
    res = scdm_batch(op="align_corner_columns", model=target, timeout=timeout,
                     extra_job={"save": True})
    if bak_path:
        res["backup_path"] = bak_path
    return res


def scdm_fix_top_plates(model="", timeout=300, restore_from=""):
    """自动识别顶部端头连接板小间隙并执行「平移贴合 + 梁端面延长」（操作前自动备份）"""
    target = (model or "").strip()
    if not target:
        for ins in _scdm_running_instances():
            if ins.get("exists"):
                target = ins["path"]
                break
    if not target or not os.path.isfile(target):
        return {"ok": False, "error": "未找到目标模型文件"}
    bak_path = ""
    try:
        stem, ext = os.path.splitext(target)
        bak_cand = stem + "_顶部连接板修复前备份" + ext
        if not os.path.isfile(bak_cand):
            import shutil as _sh
            _sh.copy2(target, bak_cand)
        bak_path = bak_cand
    except Exception:
        pass
    extra = {"save": True}
    if restore_from and os.path.isfile(restore_from):
        extra["restore_from"] = restore_from
        extra["restore_to"] = target
    res = scdm_batch(op="fix_top_plates", model=target, timeout=timeout,
                     extra_job=extra)
    if bak_path:
        res["backup_path"] = bak_path
    return res


def scdm_cut_openings(model="", timeout=300):
    """自动识别侧壁百叶窗/小窗外框并切除框内波纹板（操作前自动备份）"""
    target = (model or "").strip()
    if not target:
        for ins in _scdm_running_instances():
            if ins.get("exists"):
                target = ins["path"]
                break
    if not target or not os.path.isfile(target):
        return {"ok": False, "error": "未找到目标模型文件"}
    bak_path = ""
    try:
        stem, ext = os.path.splitext(target)
        bak_cand = stem + "_波纹板开孔前备份" + ext
        if not os.path.isfile(bak_cand):
            import shutil as _sh
            _sh.copy2(target, bak_cand)
        bak_path = bak_cand
    except Exception:
        pass
    res = scdm_batch(op="cut_openings", model=target, timeout=timeout,
                     extra_job={"save": True})
    if bak_path:
        res["backup_path"] = bak_path
    return res


def scdm_merge_tanks(model="", timeout=300):
    """自动将储罐附带件与相邻储罐布尔合并（合并前自动备份）"""
    target = (model or "").strip()
    if not target:
        for ins in _scdm_running_instances():
            if ins.get("exists"):
                target = ins["path"]
                break
    if not target or not os.path.isfile(target):
        return {"ok": False, "error": "未找到目标模型文件"}
    bak_path = ""
    try:
        stem, ext = os.path.splitext(target)
        bak_cand = stem + "_合并储罐前备份" + ext
        if not os.path.isfile(bak_cand):
            import shutil as _sh
            _sh.copy2(target, bak_cand)
        bak_path = bak_cand
    except Exception:
        pass
    res = scdm_batch(op="merge_tanks", model=target, timeout=timeout,
                     extra_job={"save": True})
    if bak_path:
        res["backup_path"] = bak_path
    return res


def scdm_merge_walls(model="", timeout=300):
    """自动将集装箱四周单面波纹板合并为 4 个整体（合并前自动备份）"""
    target = (model or "").strip()
    if not target:
        for ins in _scdm_running_instances():
            if ins.get("exists"):
                target = ins["path"]
                break
    if not target or not os.path.isfile(target):
        return {"ok": False, "error": "未找到目标模型文件"}
    bak_path = ""
    try:
        stem, ext = os.path.splitext(target)
        bak_cand = stem + "_合并波纹板前备份" + ext
        if not os.path.isfile(bak_cand):
            import shutil as _sh
            _sh.copy2(target, bak_cand)
        bak_path = bak_cand
    except Exception:
        pass
    res = scdm_batch(op="merge_walls", model=target, timeout=timeout,
                     extra_job={"save": True})
    if bak_path:
        res["backup_path"] = bak_path
    return res


def scdm_suppress(model="", dims_list=None, suppress=True, hide=True,
                  tol_mm=0.6, timeout=300):
    """全自动批量抑制/取消抑制指定尺寸规格组并保存（首次修改前自动备份）"""
    target = (model or "").strip()
    if not target:
        for ins in _scdm_running_instances():
            if ins.get("exists"):
                target = ins["path"]
                break
    if not target or not os.path.isfile(target):
        return {"ok": False, "error": "未找到目标模型文件"}
    dims = dims_list or []
    if not dims:
        return {"ok": False, "error": "请先勾选至少一个规格组"}
    # 首次抑制前自动备份原文件（若尚无备份）
    bak_path = ""
    try:
        stem, ext = os.path.splitext(target)
        bak_cand = stem + "_备份" + ext
        if not os.path.isfile(bak_cand):
            import shutil as _sh
            _sh.copy2(target, bak_cand)
        bak_path = bak_cand
    except Exception:
        pass
    res = scdm_batch(
        op="suppress" if suppress else "unsuppress",
        model=target, tol_mm=tol_mm, timeout=timeout,
        extra_job={"dims_list": dims, "hide": bool(hide), "save": True}
    )
    if bak_path:
        res["backup_path"] = bak_path
    return res


def scdm_scan(model="", target_pid=0, timeout=300, force=False):
    """一键扫描整体：优先严格路由到 target_pid；未修改的模型默认秒命中持久化扫描缓存，force=True 强制重扫"""
    target = (model or "").strip()
    pid = int(target_pid or 0)
    active = None
    insts = _scdm_running_instances()
    if pid > 0:
        for ins in insts:
            if int(ins.get("pid") or 0) == pid:
                active = ins
                if not target:
                    target = ins.get("path") or ""
                break
    elif target:
        norm_t = os.path.normcase(os.path.abspath(target))
        for ins in insts:
            p = ins.get("path") or ""
            if p and os.path.normcase(os.path.abspath(p)) == norm_t:
                active = ins
                pid = int(ins.get("pid") or 0)
                break
    else:
        for ins in insts:
            if ins.get("live_online") or ins.get("exists"):
                active = ins
                target = ins.get("path") or ""
                pid = int(ins.get("pid") or 0)
                break
        if not target and not pid:
            return {
                "ok": False,
                "error": "未检测到当前打开的 SpaceClaim 模型：请先打开模型或手动选择 .scdoc 文件"
            }

    _live_st = scdm_live_status(target_pid=pid) if pid else scdm_live_status()
    _live_sig = str((_live_st or {}).get("live_sig") or "") if (_live_st and _live_st.get("online")) else ""
    doc_key, doc_mtime, doc_size = _scdm_doc_fingerprint(target, pid, live_sig=_live_sig)
    if not force and doc_key:
        cached_scan = _scdm_scan_cache_get(doc_key, doc_mtime, doc_size)
        if cached_scan and cached_scan.get("ok") and cached_scan.get("parts"):
            cached_scan = dict(cached_scan)
            cached_scan["cached"] = True
            cached_scan["seconds"] = 0.02
            if pid:
                cached_scan["pid"] = pid
            if active:
                cached_scan["active_instance"] = active
            try:
                _write_json(SCDM_RESULT, cached_scan)
            except Exception:
                pass
            return cached_scan

    res = scdm_batch(op="scan", model=target, timeout=timeout, target_pid=pid)
    if active:
        res["active_instance"] = active
    if res.get("ok"):
        eff_doc = res.get("model") or res.get("doc") or target
        _res_pid = int(res.get("pid") or pid or 0)
        _st2 = scdm_live_status(target_pid=_res_pid) if _res_pid else _live_st
        _sig2 = str((_st2 or {}).get("live_sig") or "") if (_st2 and _st2.get("online")) else ""
        dk2, mt2, sz2 = _scdm_doc_fingerprint(eff_doc, _res_pid, live_sig=_sig2)
        if dk2:
            _scdm_scan_cache_put(dk2, mt2, sz2, res)
        if force:
            _invalidate_scdm_mesh_cache(eff_doc)
    if res.get("ok") and int(res.get("pid") or pid or 0) > 0:
        try:
            _vp = os.path.join(IPC_DIR, "viewer3d_prefs.json")
            _cur = _read_json(_vp) if os.path.isfile(_vp) else {}
            if not isinstance(_cur, dict):
                _cur = {}
            _cur["scdm_pid"] = int(res.get("pid") or pid)
            _cur["updated_at"] = round(time.time(), 1)
            _write_json(_vp, _cur)
        except Exception:
            pass
    return res


# ---------------------------------------------------------------------------
#  SpaceClaim 模型处理流水线（Tab 2：全模型扫描诊断 / 分阶段修复 / 一键还原初始模型）
# ---------------------------------------------------------------------------
import tempfile
SCDM_PROCESS_SCRIPT = os.path.join(APP_DIR, "scdm_process.py")
SCDM_PROC_JOB = os.path.join(tempfile.gettempdir(), "meshkit_scdm_proc_job.json")
SCDM_PROC_RES = os.path.join(tempfile.gettempdir(), "meshkit_scdm_proc_res.json")
SCDM_MESH_SCRIPT = os.path.join(APP_DIR, "scdm_mesh_preview.py")
SCDM_MESH_JOB = os.path.join(tempfile.gettempdir(), "meshkit_scdm_mesh_job.json")
SCDM_MESH_RES = os.path.join(tempfile.gettempdir(), "meshkit_scdm_mesh_res.json")
SCDM_MESH_BIN = os.path.join(tempfile.gettempdir(), "meshkit_preview_mesh.bin")
SCDM_GROUPS_SCRIPT = os.path.join(APP_DIR, "scdm_groups.py")
SCDM_GROUPS_JOB = os.path.join(tempfile.gettempdir(), "meshkit_scdm_groups_job.json")
SCDM_GROUPS_RES = os.path.join(tempfile.gettempdir(), "meshkit_scdm_groups_res.json")
SCDM_GROUPS_BIN = os.path.join(tempfile.gettempdir(), "meshkit_scdm_face_mesh.bin")
_SCDM_GROUPS_LOCK = threading.Lock()
_SCDM_GROUPS_CACHE = {}  # key -> {"res": dict, "bin_bytes": bytes, "ts": float}
_SCDM_MESH_LOCK = threading.Lock()
_SCDM_MESH_CACHE = {}  # key: (doc_key, q, doc_mtime, doc_size, inc_sup) -> {"bytes": bytes, "ts": float}
_SCDM_SCAN_CACHE = {}  # key: (doc_key, doc_mtime, doc_size) -> {"data": dict, "ts": float}
SCDM_SCAN_CACHE_VER = "20261228_v2"
SCDM_CACHE_ROOT = os.path.join(
    os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(),
    "MeshKit_AI", "cache"
)
SCDM_MESH_CACHE_DIR = os.path.join(SCDM_CACHE_ROOT, "mesh")
SCDM_SCAN_CACHE_DIR = os.path.join(SCDM_CACHE_ROOT, "scan")
SCDM_MESH_CACHE_DIR_LEGACY = os.path.join(IPC_DIR, "mesh_cache")


def _scdm_doc_fingerprint(eff_doc, pid=0, live_sig=""):
    """生成跨 SpaceClaim/电脑重启稳定、且能实时感知未保存改动的模型指纹：
    - 磁盘真实文件且未处于修改态（live_sig=""）：按 (规范路径, mtime, size) 建键，重开软件/重启电脑照样秒命中；
    - 一旦在 SpaceClaim 里做了未保存改动（抑制/开孔/删件/平移等）：live_sig 自动拼入指纹，立刻失效重拉最新几何！"""
    p = (eff_doc or "").strip()
    sig = str(live_sig or "").strip()
    sig_suffix = ("|sig=%s" % sig) if sig else ""
    if p and os.path.isfile(p):
        norm = os.path.normcase(os.path.abspath(p))
        try:
            st = os.stat(p)
            return (norm + sig_suffix), round(float(st.st_mtime), 2), int(st.st_size)
        except Exception:
            return (norm + sig_suffix), 0.0, 0
    if p:
        norm = os.path.normcase(os.path.abspath(p))
        return ("%s|pid=%d%s" % (norm, int(pid or 0), sig_suffix)), 0.0, 0
    if pid:
        return ("live_pid=%d%s" % (int(pid), sig_suffix)), 0.0, 0
    return "", 0.0, 0


def _scdm_doc_tag(doc_key):
    base = str(doc_key or "").split("|sig=", 1)[0]
    return hashlib.md5(base.encode("utf-8", "ignore")).hexdigest()[:12]


def _scdm_mesh_cache_digest(doc_key, q, doc_mtime, doc_size, inc_sup):
    raw = "%s|%s|%.2f|%d|%d" % (doc_key, q, float(doc_mtime), int(doc_size), 1 if inc_sup else 0)
    return hashlib.md5(raw.encode("utf-8", "ignore")).hexdigest()


def _scdm_mesh_cache_file(doc_key, q, doc_mtime, doc_size, inc_sup):
    dtag = _scdm_doc_tag(doc_key)
    digest = _scdm_mesh_cache_digest(doc_key, q, doc_mtime, doc_size, inc_sup)
    return os.path.join(SCDM_MESH_CACHE_DIR, "scdm_%s_%s.bin" % (dtag, digest)), digest


def _scdm_mesh_cache_get(doc_key, q, doc_mtime, doc_size, inc_sup):
    if not doc_key:
        return None, ""
    keys_to_try = [(doc_key, q, doc_mtime, doc_size, bool(inc_sup))]
    # Full mesh (include_suppressed=True) is a superset of active-only mesh (include_suppressed=False)
    if not inc_sup:
        keys_to_try.append((doc_key, q, doc_mtime, doc_size, True))
    for k in keys_to_try:
        ent = _SCDM_MESH_CACHE.get(k)
        if ent and ent.get("bytes"):
            ent["ts"] = time.time()
            return ent["bytes"], _scdm_mesh_cache_digest(*k)
    for k in keys_to_try:
        fpath, digest = _scdm_mesh_cache_file(*k)
        if os.path.isfile(fpath):
            try:
                if os.path.getsize(fpath) > 64:
                    with open(fpath, "rb") as _cf:
                        blob = _cf.read()
                    _scdm_mesh_cache_put_ram(k, blob)
                    return blob, digest
            except Exception:
                pass
    return None, _scdm_mesh_cache_digest(doc_key, q, doc_mtime, doc_size, bool(inc_sup))


def _scdm_mesh_cache_put_ram(cache_key, blob):
    _SCDM_MESH_CACHE[cache_key] = {"bytes": blob, "ts": time.time()}
    if len(_SCDM_MESH_CACHE) > 6:
        oldest_k = min(_SCDM_MESH_CACHE.keys(), key=lambda x: _SCDM_MESH_CACHE[x].get("ts", 0.0))
        if oldest_k != cache_key:
            _SCDM_MESH_CACHE.pop(oldest_k, None)


def _scdm_mesh_cache_put(doc_key, q, doc_mtime, doc_size, inc_sup, blob):
    if not doc_key or not blob or len(blob) < 64:
        return ""
    cache_key = (doc_key, q, doc_mtime, doc_size, bool(inc_sup))
    _scdm_mesh_cache_put_ram(cache_key, blob)
    fpath, digest = _scdm_mesh_cache_file(*cache_key)
    try:
        os.makedirs(SCDM_MESH_CACHE_DIR, exist_ok=True)
        tmp_f = fpath + ".tmp"
        with open(tmp_f, "wb") as _cf:
            _cf.write(blob)
        os.replace(tmp_f, fpath)
        # 磁盘最多保留 12 个最新模型网格缓存
        files = []
        for fn in os.listdir(SCDM_MESH_CACHE_DIR):
            if fn.startswith("scdm_") and fn.endswith(".bin"):
                fp = os.path.join(SCDM_MESH_CACHE_DIR, fn)
                try:
                    files.append((os.path.getmtime(fp), fp))
                except Exception:
                    pass
        if len(files) > 12:
            files.sort(reverse=True)
            for _, old_fp in files[12:]:
                try:
                    os.remove(old_fp)
                except Exception:
                    pass
    except Exception:
        pass
    return digest


def _scdm_scan_cache_file(doc_key, doc_mtime, doc_size):
    dtag = _scdm_doc_tag(doc_key)
    raw = "%s|%s|%.2f|%d" % (SCDM_SCAN_CACHE_VER, doc_key, float(doc_mtime), int(doc_size))
    digest = hashlib.md5(raw.encode("utf-8", "ignore")).hexdigest()
    return os.path.join(SCDM_SCAN_CACHE_DIR, "scan_%s_%s.json" % (dtag, digest))


def _scdm_scan_cache_get(doc_key, doc_mtime, doc_size):
    if not doc_key:
        return None
    k = (doc_key, doc_mtime, doc_size)
    ent = _SCDM_SCAN_CACHE.get(k)
    if ent and ent.get("data"):
        ent["ts"] = time.time()
        return ent["data"]
    fpath = _scdm_scan_cache_file(doc_key, doc_mtime, doc_size)
    if os.path.isfile(fpath):
        d = _read_json(fpath)
        if isinstance(d, dict) and d.get("ok") and d.get("parts"):
            _SCDM_SCAN_CACHE[k] = {"data": d, "ts": time.time()}
            return d
    return None


def _scdm_scan_cache_put(doc_key, doc_mtime, doc_size, data):
    if not doc_key or not isinstance(data, dict) or not data.get("ok") or not data.get("parts"):
        return
    k = (doc_key, doc_mtime, doc_size)
    _SCDM_SCAN_CACHE[k] = {"data": data, "ts": time.time()}
    if len(_SCDM_SCAN_CACHE) > 8:
        oldest_k = min(_SCDM_SCAN_CACHE.keys(), key=lambda x: _SCDM_SCAN_CACHE[x].get("ts", 0.0))
        if oldest_k != k:
            _SCDM_SCAN_CACHE.pop(oldest_k, None)
    try:
        os.makedirs(SCDM_SCAN_CACHE_DIR, exist_ok=True)
        fpath = _scdm_scan_cache_file(doc_key, doc_mtime, doc_size)
        _write_json_atomic(fpath, data)
        files = []
        for fn in os.listdir(SCDM_SCAN_CACHE_DIR):
            if fn.startswith("scan_") and fn.endswith(".json"):
                fp = os.path.join(SCDM_SCAN_CACHE_DIR, fn)
                try:
                    files.append((os.path.getmtime(fp), fp))
                except Exception:
                    pass
        if len(files) > 24:
            files.sort(reverse=True)
            for _, old_fp in files[24:]:
                try:
                    os.remove(old_fp)
                except Exception:
                    pass
    except Exception:
        pass


def _invalidate_scdm_mesh_cache(doc_path=None):
    """精准清理指定模型的扫描与 3D 网格缓存；doc_path 为空时清空全部缓存"""
    dtag = None
    if doc_path:
        dk, _, _ = _scdm_doc_fingerprint(doc_path, 0)
        if dk:
            dtag = _scdm_doc_tag(dk)
    if dtag:
        for k in list(_SCDM_MESH_CACHE.keys()):
            if _scdm_doc_tag(k[0]) == dtag:
                _SCDM_MESH_CACHE.pop(k, None)
        for k in list(_SCDM_SCAN_CACHE.keys()):
            if _scdm_doc_tag(k[0]) == dtag:
                _SCDM_SCAN_CACHE.pop(k, None)
    else:
        _SCDM_MESH_CACHE.clear()
        _SCDM_SCAN_CACHE.clear()
    for cdir, pref in (
        (SCDM_MESH_CACHE_DIR, "scdm_" + (dtag + "_" if dtag else "")),
        (SCDM_SCAN_CACHE_DIR, "scan_" + (dtag + "_" if dtag else "")),
        (SCDM_MESH_CACHE_DIR_LEGACY, "scdm_"),
    ):
        try:
            if os.path.isdir(cdir):
                for fn in os.listdir(cdir):
                    if fn.startswith(pref):
                        try:
                            os.remove(os.path.join(cdir, fn))
                        except Exception:
                            pass
        except Exception:
            pass


def _scdm_cache_stats():
    mesh_cnt, mesh_bytes, scan_cnt, scan_bytes = 0, 0, 0, 0
    for cdir, is_mesh in ((SCDM_MESH_CACHE_DIR, True), (SCDM_SCAN_CACHE_DIR, False)):
        if not os.path.isdir(cdir):
            continue
        for fn in os.listdir(cdir):
            fp = os.path.join(cdir, fn)
            if not os.path.isfile(fp):
                continue
            sz = os.path.getsize(fp)
            if is_mesh and fn.endswith(".bin"):
                mesh_cnt += 1
                mesh_bytes += sz
            elif (not is_mesh) and fn.endswith(".json"):
                scan_cnt += 1
                scan_bytes += sz
    return {
        "ok": True,
        "cache_dir": SCDM_CACHE_ROOT,
        "mesh_count": mesh_cnt,
        "mesh_mb": round(mesh_bytes / 1048576.0, 2),
        "scan_count": scan_cnt,
        "scan_mb": round(scan_bytes / 1048576.0, 2),
        "total_mb": round((mesh_bytes + scan_bytes) / 1048576.0, 2),
    }


def _ensure_scdm_addin_built():
    """启动时自动检测 MeshKitScdmBridge.cs 是否有更新，若有则静默编译安装（优先免管理员 %APPDATA% 并补齐 XML 清单）"""
    try:
        import setup_ansys_plugins as _sap
        info = _sap.detect_ansys_installs()
        _sap.setup_spaceclaim(APP_DIR, info, force=False)
    except Exception:
        pass


def _initial_backup_path(model):
    """每个模型仅保留 1 份不可变的初始备份，绝不按步骤重复备份"""
    if not model:
        return ""
    base, ext = os.path.splitext(model)
    return base + "__初始备份" + (ext or ".scdoc")


def _ensure_initial_backup(model):
    bak = _initial_backup_path(model)
    if not bak or not os.path.isfile(model):
        return ""
    if not os.path.isfile(bak):
        try:
            shutil.copy2(model, bak)
        except Exception:
            return ""
    return bak


def _resolve_target_model(model="", target_pid=0):
    target = (model or "").strip()
    pid = int(target_pid or 0)
    insts = _scdm_running_instances()
    if pid > 0:
        for ins in insts:
            if int(ins.get("pid") or 0) == pid:
                if not target:
                    target = ins.get("path") or ""
                return target, pid
    if target:
        norm_t = os.path.normcase(os.path.abspath(target))
        for ins in insts:
            p = ins.get("path") or ""
            if p and os.path.normcase(os.path.abspath(p)) == norm_t:
                return target, int(ins.get("pid") or 0)
        return target, pid
    for ins in insts:
        if ins.get("live_online") or ins.get("exists"):
            return (ins.get("path") or ""), int(ins.get("pid") or 0)
    return target, pid


_SCDM_PROC_LOCK = threading.Lock()


def _run_scdm_process_script(job, model="", target_pid=0, timeout=300):
    if not _SCDM_PROC_LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "SpaceClaim 正在执行上一次扫描/修复任务，请稍候完成后再试"}
    try:
        return _run_scdm_process_script_inner(job, model=model, target_pid=target_pid, timeout=timeout)
    finally:
        _SCDM_PROC_LOCK.release()


def _run_scdm_process_script_inner(job, model="", target_pid=0, timeout=300):
    target, pid = _resolve_target_model(model, target_pid)
    if not target or not os.path.isfile(target):
        return {"ok": False, "error": "模型文件不存在或未在 SpaceClaim 中保存"}
    # 自动把「工艺记忆库」里的偏好参数注入给 scdm_process.py
    job = dict(job)
    try:
        import scdm_memory as _sm
        job["preferences"] = _sm.load_memory(APP_DIR).get("preferences") or {}
    except Exception:
        pass
    # 阶段一快速重扫：在删除旧结果前复用同模型的阶段二/三结果，避免重复耗时全局 3D 布尔求交
    if job.get("op") == "fix" and os.path.isfile(SCDM_PROC_RES):
        try:
            prev = _read_json(SCDM_PROC_RES)
            prev_doc = (prev or {}).get("doc") or ""
            if prev and prev.get("issues") and prev_doc and (
                os.path.normcase(os.path.abspath(prev_doc)) == os.path.normcase(os.path.abspath(target))
            ):
                s23 = [x for x in prev.get("issues", []) if x.get("stage") in (2, 3)]
                if s23:
                    job["prev_stage23"] = s23
                    job["prev_global_interfs"] = prev.get("global_interferences") or []
        except Exception:
            pass
    _write_json(SCDM_PROC_JOB, job)
    try:
        if os.path.isfile(SCDM_PROC_RES):
            os.remove(SCDM_PROC_RES)
    except Exception:
        pass
    t0 = time.time()

    # 1) 优先走当前打开的 SpaceClaim 实时插件原地执行
    try:
        st = scdm_live_status(target_pid=pid)
        live_doc = (st.get("doc") or "").strip()
        same_doc = (
            st.get("online") and live_doc and
            os.path.normcase(os.path.abspath(live_doc)) == os.path.normcase(os.path.abspath(target))
        )
        if same_doc:
            lr = scdm_live_cmd("run_script", {"script": SCDM_PROCESS_SCRIPT},
                               timeout=min(float(timeout), 300.0), target_pid=pid)
            if lr.get("ok"):
                d = _read_json(SCDM_PROC_RES)
                if d:
                    d["seconds"] = round(time.time() - t0, 1)
                    d["model"] = target
                    d["live"] = True
                    bak = _initial_backup_path(target)
                    d["backup_path"] = bak
                    d["backup_exists"] = os.path.isfile(bak)
                    return d
            # 实时插件在线且已打开该文档时，严禁回退启动 headless（文件已被锁定，只会空等超时）
            d_err = _read_json(SCDM_PROC_RES) if os.path.isfile(SCDM_PROC_RES) else None
            err_msg = (d_err and d_err.get("error")) or lr.get("error") or "SpaceClaim 实时脚本执行失败，请检查模型状态"
            return {"ok": False, "error": err_msg, "live": True, "seconds": round(time.time() - t0, 1)}
    except Exception as e_live:
        pass

    # 2) 回退 headless SpaceClaim（仅在 SpaceClaim 未打开该文件时使用）
    exe = scdm_exe()
    if not exe:
        return {"ok": False, "error": "未找到 SpaceClaim.exe"}
    import subprocess
    args = [target, '/RunScript=%s' % SCDM_PROCESS_SCRIPT,
            '/Headless=True', '/ExitAfterScript=True', '/Splash=False']
    try:
        proc = subprocess.Popen([exe] + args, close_fds=True)
    except Exception as e:
        return {"ok": False, "error": "启动 SpaceClaim 失败: %s" % str(e)[:120]}
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(1.0)
        d = _read_json(SCDM_PROC_RES)
        if d:
            d["seconds"] = round(time.time() - t0, 1)
            d["model"] = target
            bak = _initial_backup_path(target)
            d["backup_path"] = bak
            d["backup_exists"] = os.path.isfile(bak)
            return d
        if proc.poll() is not None:
            return {"ok": False, "error": "后台 SpaceClaim 进程已退出但未产出结果（文件可能被占用）",
                    "seconds": round(time.time() - t0, 1)}
    return {"ok": False, "timeout": True, "error": "模型处理扫描超时"}


def scdm_process_diagnose(model="", target_pid=0, timeout=300, model_type="auto"):
    return _run_scdm_process_script(
        {"op": "diagnose", "model_type": (model_type or "auto").strip().lower()},
        model=model, target_pid=target_pid, timeout=timeout
    )


def scdm_process_fix(step_ids, model="", target_pid=0, timeout=300, model_type="auto"):
    target, pid = _resolve_target_model(model, target_pid)
    if not target or not os.path.isfile(target):
        return {"ok": False, "error": "模型文件不存在"}
    # 修改前确保已创建唯一的初始备份（只建一次，不重复建每步备份）
    bak = _ensure_initial_backup(target)
    if isinstance(step_ids, str):
        step_ids = [step_ids]
    step_ids = [s for s in (step_ids or []) if s]
    if not step_ids:
        return {"ok": False, "error": "未指定需要修复的项目"}

    # 所有阶段一、阶段二修复项全部直连实时 scdm_process.py 原地执行（不再走旧 headless 批处理拦截）
    batch_routes = {}
    proc_steps = []
    extra_logs = []
    for sid in step_ids:
        if sid in batch_routes:
            r = batch_routes[sid]()
            extra_logs.append({"id": sid, "ok": bool(r and r.get("ok")),
                               "msg": (r or {}).get("error") or "执行完成"})
        else:
            proc_steps.append(sid)

    mt = (model_type or "auto").strip().lower()
    if proc_steps:
        res = _run_scdm_process_script(
            {"op": "fix", "step_ids": proc_steps, "save": True, "model_type": mt},
            model=target, target_pid=pid, timeout=timeout
        )
        if extra_logs:
            res["fix_logs"] = extra_logs + (res.get("fix_logs") or [])
    else:
        res = scdm_process_diagnose(model=target, target_pid=pid, timeout=timeout, model_type=mt)
        res["op"] = "fix"
        res["fix_logs"] = extra_logs

    if bak:
        res["backup_path"] = bak
        res["backup_exists"] = os.path.isfile(bak)
    return res


def _run_scdm_groups_script(job, model="", target_pid=0, timeout=180, force=False):
    """在当前在线的 SpaceClaim 窗口中执行面级 Groups（命名选择）脚本（支持文档签名缓存秒开）"""
    if not _SCDM_GROUPS_LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "SpaceClaim 正在执行上一次分组操作，请稍候完成后再试"}
    try:
        t0 = time.time()
        op = (job or {}).get("op") or "load"
        target, pid = _resolve_target_model(model, target_pid)
        st = _find_live_scdm_for_model(model=target, target_pid=pid)
        if not (st and st.get("online")):
            st = scdm_live_status(target_pid=pid) if pid else scdm_live_status()
        if not (st and st.get("online")):
            return {"ok": False, "error": "未检测到在线的 SpaceClaim 实时插件，请先打开模型并连接 SpaceClaim"}
        live_pid = int(st.get("pid") or pid or 0)
        live_doc = (st.get("doc") or target or "").strip()
        live_sig = str(st.get("live_sig") or "")
        doc_key, doc_mtime, doc_size = _scdm_doc_fingerprint(live_doc, live_pid, live_sig=live_sig)

        cache_key = None
        if op == "load":
            b_sel = tuple(sorted([int(x) for x in (job.get("body_indices") or [])]))
            e_sel = tuple(sorted([int(x) for x in (job.get("expand_bodies") or [])]))
            cache_key = (doc_key, doc_mtime, doc_size, int(job.get("max_faces") or 10000), b_sel, e_sel)
            if (not force) and cache_key in _SCDM_GROUPS_CACHE:
                hit = _SCDM_GROUPS_CACHE[cache_key]
                if hit.get("res") and hit.get("bin_bytes"):
                    try:
                        with open(SCDM_GROUPS_BIN, "wb") as _bf:
                            _bf.write(hit["bin_bytes"])
                    except Exception:
                        pass
                    out = dict(hit["res"])
                    out["cached"] = True
                    out["seconds"] = 0.02
                    out["elapsed_s"] = 0.02
                    return out

        _write_json(SCDM_GROUPS_JOB, dict(job or {}))
        try:
            if os.path.isfile(SCDM_GROUPS_RES):
                os.remove(SCDM_GROUPS_RES)
        except Exception:
            pass
        lr = scdm_live_cmd("run_script", {"script": SCDM_GROUPS_SCRIPT},
                           timeout=min(float(timeout), 240.0), target_pid=live_pid)
        if lr.get("ok"):
            d = _read_json(SCDM_GROUPS_RES)
            if d:
                d["seconds"] = round(time.time() - t0, 2)
                d["pid"] = live_pid
                d["live"] = True
                if op == "load" and d.get("ok") and cache_key is not None and os.path.isfile(SCDM_GROUPS_BIN):
                    try:
                        with open(SCDM_GROUPS_BIN, "rb") as _bf:
                            raw_b = _bf.read()
                        if len(_SCDM_GROUPS_CACHE) >= 4:
                            _SCDM_GROUPS_CACHE.clear()
                        _SCDM_GROUPS_CACHE[cache_key] = {"res": dict(d), "bin_bytes": raw_b, "ts": time.time()}
                    except Exception:
                        pass
                elif op in ("create_group", "append_group", "remove_from_group", "rename_group", "delete_group") and d.get("ok"):
                    _SCDM_GROUPS_CACHE.clear()
                return d
        d_err = _read_json(SCDM_GROUPS_RES) if os.path.isfile(SCDM_GROUPS_RES) else None
        err_msg = (d_err and d_err.get("error")) or lr.get("error") or "SpaceClaim 分组命名脚本执行失败"
        return {"ok": False, "error": err_msg, "live": True, "seconds": round(time.time() - t0, 2)}
    finally:
        _SCDM_GROUPS_LOCK.release()


def scdm_process_restore(model="", target_pid=0):
    """一键还原初始模型：从唯一初始备份恢复，并在打开的 SpaceClaim 窗口中原地重开"""
    target, pid = _resolve_target_model(model, target_pid)
    if not target:
        return {"ok": False, "error": "未指定模型路径"}
    bak = _initial_backup_path(target)
    if not os.path.isfile(bak):
        return {"ok": False, "error": "尚未找到初始备份文件：%s（首次执行修复时会自动生成）" % bak}
    st = scdm_live_status(target_pid=pid)
    live_doc = (st.get("doc") or "").strip()
    same_doc = (
        st.get("online") and live_doc and
        os.path.normcase(os.path.abspath(live_doc)) == os.path.normcase(os.path.abspath(target))
    )
    if same_doc:
        lr = scdm_live_cmd("reopen", {"path": target, "copy_from": bak}, timeout=60.0, target_pid=pid)
        if lr.get("ok"):
            _invalidate_scdm_mesh_cache()
            return {"ok": True, "restored": True, "live": True, "model": target, "backup_path": bak}
    try:
        shutil.copy2(bak, target)
        _invalidate_scdm_mesh_cache()
        return {"ok": True, "restored": True, "live": False, "model": target, "backup_path": bak,
                "message": "已将初始备份覆盖回原文件，请在 SpaceClaim 中重新打开或刷新"}
    except Exception as e:
        return {"ok": False, "error": "还原失败（文件可能正被占用）：%s" % str(e)}


def scdm_preview_mesh(model="", target_pid=0, include_suppressed=False, quality="high", timeout=240, force=False, check_only=False):
    """导出当前 SpaceClaim 模型的高精度三角化网格 + B-Rep 特征边（跨重启持久化缓存 + 浏览器 IndexedDB 校验键）"""
    target, pid = _resolve_target_model(model, target_pid)
    q = (quality or "high").strip().lower()
    if q not in ("fast", "high", "ultra"):
        q = "high"
    inc_sup = bool(include_suppressed)

    with _SCDM_MESH_LOCK:
        st = None
        live_doc = ""
        live_pid = 0
        try:
            st = _find_live_scdm_for_model(model=target, target_pid=pid)
            if st and st.get("online"):
                live_doc = (st.get("doc") or "").strip()
                live_pid = int(st.get("pid") or 0)
                if not pid and live_pid:
                    pid = live_pid
        except Exception:
            st = None
        eff_doc = live_doc if (pid and live_pid == pid and live_doc) else (target or live_doc)
        live_sig = str((st or {}).get("live_sig") or "") if (st and st.get("online")) else ""
        cache_doc_key, doc_mtime, doc_size = _scdm_doc_fingerprint(eff_doc, pid, live_sig=live_sig)

        if check_only:
            blob_hit, digest = _scdm_mesh_cache_get(cache_doc_key, q, doc_mtime, doc_size, inc_sup) if cache_doc_key else (None, "")
            return {
                "ok": True,
                "check_only": True,
                "cache_key": digest,
                "server_cached": bool(blob_hit),
                "is_modified": bool((st or {}).get("is_modified", False)),
                "live_sig": live_sig,
                "doc": eff_doc,
                "pid": pid,
            }

        if not force and cache_doc_key:
            cached_blob, digest = _scdm_mesh_cache_get(cache_doc_key, q, doc_mtime, doc_size, inc_sup)
            if cached_blob:
                return {
                    "ok": True, "bin_bytes": cached_blob, "live": True,
                    "cached": True, "cache_key": digest, "seconds": 0.01
                }

        _write_json(SCDM_MESH_JOB, {
            "include_suppressed": inc_sup,
            "quality": q,
        })
        for p in (SCDM_MESH_RES, SCDM_MESH_BIN):
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except Exception:
                pass
        t0 = time.time()

        # 1) 优先直连目标 SpaceClaim 实时插件（严格按 target_pid 路由，支持未保存/内存态文档直接导出）
        can_live = bool(st and st.get("online") and live_pid > 0) and (
            (pid and live_pid == pid) or (not target) or (
                live_doc and
                os.path.normcase(os.path.abspath(live_doc)) == os.path.normcase(os.path.abspath(target))
            )
        )
        if can_live:
            try:
                lr = scdm_live_cmd("run_script", {"script": SCDM_MESH_SCRIPT},
                                   timeout=min(float(timeout), 300.0), target_pid=live_pid)
                if lr.get("ok") and os.path.isfile(SCDM_MESH_BIN):
                    with open(SCDM_MESH_BIN, "rb") as f:
                        blob = f.read()
                    d_ok = _read_json(SCDM_MESH_RES) if os.path.isfile(SCDM_MESH_RES) else {}
                    actual_doc = (d_ok or {}).get("doc") or eff_doc
                    st_after = scdm_live_status(target_pid=live_pid)
                    sig_after = str((st_after or {}).get("live_sig") or live_sig)
                    dk2, mt2, sz2 = _scdm_doc_fingerprint(actual_doc, live_pid, live_sig=sig_after)
                    digest = ""
                    if (d_ok or {}).get("body_count", 1) > 0 and (dk2 or cache_doc_key):
                        digest = _scdm_mesh_cache_put(dk2 or cache_doc_key, q, mt2, sz2, inc_sup, blob)
                    try:
                        latest_path = os.path.join(IPC_DIR, "scdm_3d_latest.bin")
                        if len(blob) > 128 and (inc_sup or not os.path.isfile(latest_path)):
                            with open(latest_path, "wb") as _sf:
                                _sf.write(blob)
                            _write_json(os.path.join(IPC_DIR, "scdm_3d_latest.meta.json"), {
                                "pid": live_pid,
                                "doc": actual_doc,
                                "doc_mtime": mt2,
                                "ts": time.time(),
                                "bytes": len(blob),
                            })
                    except Exception:
                        pass
                    return {"ok": True, "bin_bytes": blob, "live": True, "cached": False,
                            "cache_key": digest, "pid": live_pid, "doc": actual_doc,
                            "seconds": round(time.time() - t0, 2)}
                d_err = _read_json(SCDM_MESH_RES) if os.path.isfile(SCDM_MESH_RES) else None
                err_msg = (d_err and d_err.get("error")) or lr.get("error") or "SpaceClaim 高精度网格导出失败"
                return {"ok": False, "error": err_msg, "live": True}
            except Exception as e:
                return {"ok": False, "error": "实时 SpaceClaim 网格导出异常: %s" % str(e)[:120], "live": True}

        # 2) 实时插件离线时回退 headless SpaceClaim（仅在目标文件存在时）
        if not target or not os.path.isfile(target):
            return {"ok": False, "error": "SpaceClaim 实时插件未在线且未指定有效模型文件"}
        exe = scdm_exe()
        if not exe:
            return {"ok": False, "error": "未找到 SpaceClaim.exe"}
        import subprocess
        args = [target, '/RunScript=%s' % SCDM_MESH_SCRIPT,
                '/Headless=True', '/ExitAfterScript=True', '/Splash=False']
        try:
            proc = subprocess.Popen([exe] + args, close_fds=True)
        except Exception as e:
            return {"ok": False, "error": "启动 SpaceClaim 失败: %s" % str(e)[:120]}
        deadline = time.time() + float(timeout)
        while time.time() < deadline:
            time.sleep(0.5)
            d = _read_json(SCDM_MESH_RES) if os.path.isfile(SCDM_MESH_RES) else None
            if d:
                if d.get("ok") and os.path.isfile(SCDM_MESH_BIN):
                    with open(SCDM_MESH_BIN, "rb") as f:
                        blob = f.read()
                    digest = ""
                    if d.get("body_count", 1) > 0 and cache_doc_key:
                        digest = _scdm_mesh_cache_put(cache_doc_key, q, doc_mtime, doc_size, inc_sup, blob)
                    return {"ok": True, "bin_bytes": blob, "live": False, "cached": False,
                            "cache_key": digest, "seconds": round(time.time() - t0, 2)}
                return {"ok": False, "error": d.get("error") or "后台导出网格失败"}
            if proc.poll() is not None:
                return {"ok": False, "error": "后台 SpaceClaim 进程已退出但未产出网格文件"}
        return {"ok": False, "timeout": True, "error": "高精度 3D 网格导出超时"}


def _build_ai_tool_ctx() -> dict:
    """将 ai_gateway.TOOLS 中的 17 个外部 AI 工具绑定到本机实时桥接函数"""
    def _t_status(_args):
        import fluent_setup as _fs
        mech_ok = bridge_alive()
        mech_info = {"alive": mech_ok, "target_pid": target_pid(), "version": _expected_agent_version()}
        if mech_ok:
            try:
                p = call_bridge("ping", timeout=8)
                mech_info["project"] = p.get("project")
                mech_info["agent_version"] = p.get("version")
            except Exception:
                pass
        try:
            scdm_st = scdm_live_status()
        except Exception as e:
            scdm_st = {"alive": False, "error": str(e)[:120]}
        try:
            fl_st = _fs.fluent_bridge_status(APP_DIR)
        except Exception as e:
            fl_st = {"alive": False, "error": str(e)[:120]}
        return {
            "ok": True,
            "mode": current_mode(),
            "app_version": APP_VERSION,
            "mechanical": mech_info,
            "spaceclaim": scdm_st,
            "fluent": fl_st,
            "instances": agents_list(),
        }

    def _t_set_mode(args):
        m = set_mode(args.get("mode") or "container")
        return {"ok": True, "mode": m}

    def _t_scdm_status(_args):
        st = scdm_live_status()
        last = _read_json(SCDM_PROC_RES) or _read_json(SCDM_RESULT) or {}
        return {"ok": True, "live": st, "last_summary": {
            "issues_count": len(last.get("issues") or []),
            "parts_count": len(last.get("parts") or []),
            "ok": last.get("ok"),
        }}

    def _t_scdm_get_selection(args):
        tpid = int((args or {}).get("target_pid") or 0)
        st = scdm_live_status(target_pid=tpid)
        if not tpid:
            tpid = int(st.get("pid") or 0)
        if not st.get("online"):
            return {"ok": False, "offline": True, "error": "SpaceClaim 实时插件未在线"}
        r = scdm_live_cmd("get_selection", {}, timeout=8.0, target_pid=tpid)
        if isinstance(r, dict):
            r["pid"] = tpid
            r["doc"] = st.get("doc") or ""
        return r

    def _t_scdm_feedback(_args):
        import scdm_feedback as _fb
        return _fb.list_feedback(APP_DIR)

    # ---------- SpaceClaim 空间结构识别 / 定位 / 抑制删除 / 开孔 / 几何修改（面向 DeepSeek/MCP） ----------
    def _scdm_load_scan_data(refresh=False, target_pid=0):
        st = scdm_live_status(target_pid=int(target_pid or 0))
        eff_pid = int(target_pid or st.get("pid") or 0)
        data = None if refresh else (_read_json(SCDM_RESULT) or {})
        if not data or data.get("ok") is False or not (data.get("parts") or []) or not (data.get("scan_summary") or {}).get("category_groups"):
            data = scdm_scan(target_pid=eff_pid)
            if not (data and data.get("ok")):
                err_msg = (data or {}).get("error") or "无法获取 SpaceClaim 模型扫描数据，请确认 SpaceClaim 已打开模型"
                return {
                    "ok": False,
                    "error": str(err_msg)[:600],
                    "pid": eff_pid,
                    "scdm_instances": st.get("instances") or [],
                }
        data.setdefault("_resolved_pid", eff_pid)
        data.setdefault("_scdm_instances", st.get("instances") or [])
        return data

    def _scdm_axis_info(ob):
        bmin = (ob or {}).get("min") or [0.0, 0.0, 0.0]
        bmax = (ob or {}).get("max") or [1.0, 1.0, 1.0]
        spans = [max(float(bmax[i]) - float(bmin[i]), 1.0) for i in range(3)]
        order = sorted([0, 1, 2], key=lambda a: spans[a], reverse=True)
        long_ax = order[0]
        rem = [a for a in (0, 1, 2) if a != long_ax]
        if 1 in rem and 2 in rem:
            up_ax = 2 if (spans[2] > spans[1] * 1.05 and spans[2] >= 2000.0) else 1
        else:
            up_ax = rem[0] if spans[rem[0]] >= spans[rem[1]] else rem[1]
        short_ax = [a for a in (0, 1, 2) if a != long_ax and a != up_ax][0]
        names = ["X", "Y", "Z"]
        return {
            "up_axis": up_ax, "long_axis": long_ax, "short_axis": short_ax,
            "up_name": names[up_ax], "long_name": names[long_ax], "short_name": names[short_ax],
            "min": [round(float(x), 1) for x in bmin],
            "max": [round(float(x), 1) for x in bmax],
            "spans": [round(s, 1) for s in spans],
        }

    def _scdm_part_location_tag(p, ax):
        cen = p.get("center")
        bb = p.get("bbox")
        if not cen or not bb:
            return "未知方位"
        bmin, bmax, spans = ax["min"], ax["max"], ax["spans"]
        ua, la, sa = ax["up_axis"], ax["long_axis"], ax["short_axis"]
        fu = (float(cen[ua]) - bmin[ua]) / max(spans[ua], 1.0)
        fl = (float(cen[la]) - bmin[la]) / max(spans[la], 1.0)
        fs = (float(cen[sa]) - bmin[sa]) / max(spans[sa], 1.0)
        v_tag = "底部" if fu <= 0.22 else ("顶部" if fu >= 0.78 else ("中下部" if fu < 0.5 else "中上部"))
        s_tag = "左侧壁" if fs <= 0.20 else ("右侧壁" if fs >= 0.80 else "中部")
        l_tag = "前端" if fl <= 0.22 else ("后端" if fl >= 0.78 else "中段")
        near_shell = (
            (float(bb["min"][sa]) - bmin[sa]) <= 260.0 or (bmax[sa] - float(bb["max"][sa])) <= 260.0 or
            (float(bb["min"][la]) - bmin[la]) <= 260.0 or (bmax[la] - float(bb["max"][la])) <= 260.0 or
            (float(bb["min"][ua]) - bmin[ua]) <= 220.0 or (bmax[ua] - float(bb["max"][ua])) <= 220.0
        )
        io_tag = "外壳" if near_shell else "箱内"
        return f"{v_tag}·{s_tag}·{l_tag}·{io_tag}"

    def _scdm_filter_parts(parts, ax, category="", keyword="", zone="", body_names=None, include_suppressed=False):
        cats = [c.strip().lower() for c in str(category or "").replace("，", ",").split(",") if c.strip()]
        kw = str(keyword or "").strip().lower()
        zn = str(zone or "").strip().lower()
        bn_set = set([str(x).strip().lower() for x in (body_names or []) if x])
        out = []
        for p in parts:
            if (not include_suppressed) and p.get("suppressed"):
                continue
            p_cat = str(p.get("category") or "")
            p_name = str(p.get("name") or "")
            p_path = str(p.get("path") or "")
            loc = _scdm_part_location_tag(p, ax)
            if bn_set and p_name.strip().lower() not in bn_set:
                continue
            if cats and not any(c in p_cat.lower() for c in cats):
                continue
            if kw and (kw not in p_name.lower() and kw not in p_path.lower() and kw not in p_cat.lower()):
                continue
            if zn:
                # 兼容「左侧/右侧/顶部/底部/前端/后端/箱内/外壳/中部」模糊匹配
                zn_norm = zn.replace("面", "").replace("墙", "").replace("区", "")
                if zn_norm not in loc.lower():
                    continue
            out.append((p, loc))
        return out

    def _t_scdm_spatial_map(args):
        refresh = bool(args.get("refresh", False))
        tpid = int(args.get("target_pid") or 0)
        data = _scdm_load_scan_data(refresh=refresh, target_pid=tpid)
        if not data or data.get("ok") is False:
            return data or {"ok": False, "error": "扫描失败"}
        parts = data.get("parts") or []
        sm = data.get("scan_summary") or {}
        ob = sm.get("overall_bbox") or {}
        ax = _scdm_axis_info(ob)

        zone_counts = {}
        cat_zones = {}
        cat_samples = {}
        for p in parts:
            if p.get("suppressed"):
                continue
            loc = _scdm_part_location_tag(p, ax)
            for tok in loc.split("·"):
                zone_counts[tok] = zone_counts.get(tok, 0) + 1
            c = str(p.get("category") or "其他")
            cat_zones.setdefault(c, {})
            for tok in loc.split("·")[:2]:
                cat_zones[c][tok] = cat_zones[c].get(tok, 0) + 1
            if len(cat_samples.setdefault(c, [])) < 5:
                dm = [round(float(x), 0) for x in (p.get("dims") or [])]
                cat_samples[c].append(f"{p.get('name')} ({dm[0]:.0f}x{dm[1]:.0f}x{dm[2]:.0f}mm, {loc})" if len(dm) == 3 else str(p.get("name")))

        sug_groups = []
        core_groups = []
        for cg in (sm.get("category_groups") or []):
            cname = str(cg.get("category") or "")
            top_z = sorted((cat_zones.get(cname) or {}).items(), key=lambda kv: -kv[1])[:3]
            entry = {
                "category": cname,
                "active_count": cg.get("active_count", 0),
                "suppressed_count": cg.get("suppressed_count", 0),
                "main_zones": [z for z, _ in top_z],
                "samples": cat_samples.get(cname, []),
            }
            if "建议抑制" in cname:
                sug_groups.append(entry)
            else:
                core_groups.append(entry)

        return {
            "ok": True,
            "pid": data.get("_resolved_pid") or tpid or 0,
            "scdm_instances": data.get("_scdm_instances") or [],
            "model": data.get("model") or data.get("doc") or "",
            "body_count": len(parts),
            "active_count": sm.get("active_count", 0),
            "suppressed_count": sm.get("suppressed_count", 0),
            "coordinate_system": {
                "convention": f"{ax['up_name']}-up（长轴={ax['long_name']}, 宽轴={ax['short_name']}, 高度轴={ax['up_name']}）",
                "dims_mm": {
                    "length": ax["spans"][ax["long_axis"]],
                    "width": ax["spans"][ax["short_axis"]],
                    "height": ax["spans"][ax["up_axis"]],
                },
                "bbox_min_mm": ax["min"],
                "bbox_max_mm": ax["max"],
            },
            "zone_active_counts": zone_counts,
            "suggested_suppress_groups": sug_groups,
            "core_structure_groups": core_groups,
            "usage_tip": "先用 scdm_find_parts 按 category/keyword/zone 查准目标零件与 bbox，再用 scdm_highlight_parts 高亮确认，随后可用 scdm_suppress_parts 抑制删除或 scdm_edit_body 执行物理删除/开孔/平移。",
        }

    def _t_scdm_find_parts(args):
        data = _scdm_load_scan_data(refresh=False, target_pid=int(args.get("target_pid") or 0))
        if not data or data.get("ok") is False:
            return data or {"ok": False, "error": "无扫描数据"}
        parts = data.get("parts") or []
        sm = data.get("scan_summary") or {}
        ax = _scdm_axis_info(sm.get("overall_bbox") or {})
        hits = _scdm_filter_parts(
            parts, ax,
            category=args.get("category") or "",
            keyword=args.get("keyword") or "",
            zone=args.get("zone") or "",
            body_names=args.get("body_names") or None,
            include_suppressed=bool(args.get("include_suppressed", False)),
        )
        lim = max(1, min(int(args.get("limit") or 40), 120))
        items = []
        for p, loc in hits[:lim]:
            bb = p.get("bbox") or {}
            b6 = (list(bb.get("min") or []) + list(bb.get("max") or [])) if bb else None
            items.append({
                "name": p.get("name"),
                "path": p.get("path") or "",
                "category": p.get("category") or "",
                "location": loc,
                "dims_mm": [round(float(x), 1) for x in (p.get("dims") or [])],
                "center_mm": [round(float(x), 1) for x in (p.get("center") or [])],
                "volume_cm3": round(float(p.get("volume_mm3") or 0.0) / 1000.0, 1),
                "suppressed": bool(p.get("suppressed")),
                "bbox": [round(float(x), 2) for x in b6] if b6 and len(b6) == 6 else None,
            })
        return {
            "ok": True,
            "total_matched": len(hits),
            "returned": len(items),
            "parts": items,
        }

    def _t_scdm_highlight_parts(args):
        tpid = int(args.get("target_pid") or 0)
        if not tpid:
            tpid = int(scdm_live_status().get("pid") or 0)
        if args.get("clear"):
            return scdm_live_highlight(mode="clear", target_pid=tpid)
        bboxes = list(args.get("bboxes") or [])
        if not bboxes:
            data = _scdm_load_scan_data(refresh=False, target_pid=tpid)
            if not data or data.get("ok") is False:
                return data or {"ok": False, "error": "无扫描数据"}
            parts = data.get("parts") or []
            ax = _scdm_axis_info((data.get("scan_summary") or {}).get("overall_bbox") or {})
            hits = _scdm_filter_parts(
                parts, ax,
                category=args.get("category") or "",
                keyword=args.get("keyword") or "",
                zone=args.get("zone") or "",
                body_names=args.get("body_names") or None,
                include_suppressed=True,
            )
            for p, _ in hits:
                bb = p.get("bbox") or {}
                if bb.get("min") and bb.get("max"):
                    bboxes.append(list(bb["min"]) + list(bb["max"]))
        if not bboxes:
            return {"ok": False, "error": "未匹配到要高亮的零件，请检查 category / keyword / zone / body_names"}
        r = scdm_live_highlight(bboxes=bboxes, target_pid=tpid)
        # 若正在运行的 SpaceClaim 仍加载旧版 DLL 导致大量体被 Master.IsSuppressed 跳过，自动切换实时脚本全量高亮
        if r and r.get("ok") and int(r.get("matched") or 0) < len(bboxes):
            _tmp_dir = os.path.dirname(SCDM_RESULT)
            qedit_job = os.path.join(_tmp_dir, "meshkit_scdm_qedit_job.json")
            qedit_res = os.path.join(_tmp_dir, "meshkit_scdm_qedit_res.json")
            qedit_script = os.path.join(APP_DIR, "scdm_quick_edit.py")
            _write_json(qedit_job, {
                "action": "highlight",
                "bboxes": bboxes,
                "body_names": list(args.get("body_names") or []),
                "tol_mm": 3.5,
                "include_suppressed": False,
            })
            try:
                if os.path.isfile(qedit_res):
                    os.remove(qedit_res)
            except Exception:
                pass
            scdm_live_cmd("run_script", {"script": qedit_script}, timeout=60.0, target_pid=tpid)
            r2 = _read_json(qedit_res)
            if r2 and r2.get("ok") and int(r2.get("matched") or 0) > int(r.get("matched") or 0):
                r2["requested_count"] = len(bboxes)
                r2["pid"] = tpid
                return r2
        r["requested_count"] = len(bboxes)
        r["pid"] = tpid
        return r

    def _t_scdm_suppress_parts(args):
        tpid = int(args.get("target_pid") or 0)
        suppress_val = bool(args.get("suppress", True))
        dry_run = bool(args.get("dry_run", False))
        allow_core = bool(args.get("allow_core_delete", False))
        bboxes = list(args.get("bboxes") or [])
        matched_info = []

        if not bboxes:
            data = _scdm_load_scan_data(refresh=False, target_pid=tpid)
            if not data or data.get("ok") is False:
                return data or {"ok": False, "error": "无扫描数据"}
            parts = data.get("parts") or []
            ax = _scdm_axis_info((data.get("scan_summary") or {}).get("overall_bbox") or {})
            hits = _scdm_filter_parts(
                parts, ax,
                category=args.get("category") or "",
                keyword=args.get("keyword") or "",
                zone=args.get("zone") or "",
                body_names=args.get("body_names") or None,
                include_suppressed=(not suppress_val),
            )
            if suppress_val and (not allow_core):
                corners = [p for p, _ in hits if "集装箱角件" in str(p.get("category") or "")]
                if corners:
                    return {
                        "ok": False,
                        "blocked_core_count": len(corners),
                        "error": f"安全拦截：本次命中 {len(corners)} 个集装箱角件（核心吊装/固定边界，默认禁止抑制）。如需确实抑制角件请显式传 allow_core_delete=true，否则请排除角件类别。",
                    }
            for p, loc in hits:
                bb = p.get("bbox") or {}
                if bb.get("min") and bb.get("max"):
                    bboxes.append(list(bb["min"]) + list(bb["max"]))
                    if len(matched_info) < 25:
                        matched_info.append({"name": p.get("name"), "category": p.get("category"), "location": loc})

        if not bboxes:
            return {"ok": False, "error": "未匹配到符合条件的零件"}
        if dry_run:
            return {"ok": True, "dry_run": True, "matched_count": len(bboxes), "samples": matched_info}

        r = scdm_live_suppress(bboxes=bboxes, suppress=suppress_val, hide=True, target_pid=tpid)
        if r and r.get("ok"):
            _invalidate_scdm_mesh_cache()
        r["requested_count"] = len(bboxes)
        return r

    def _t_scdm_diagnose_geometry(args):
        return scdm_process_diagnose(
            model=str(args.get("model") or "").strip(),
            target_pid=int(args.get("target_pid") or 0),
            model_type=str(args.get("model_type") or "auto").strip().lower(),
        )

    def _t_scdm_modify_geometry(args):
        act = str(args.get("action") or "").strip().lower()
        model = str(args.get("model") or "").strip()
        tpid = int(args.get("target_pid") or 0)
        mt = str(args.get("model_type") or "auto").strip().lower()
        if act == "fix_steps":
            sids = args.get("step_ids") or []
            r = scdm_process_fix(step_ids=sids, model=model, target_pid=tpid, model_type=mt)
        elif act == "cut_openings":
            r = scdm_cut_openings(model=model)
        elif act == "merge_walls":
            r = scdm_merge_walls(model=model)
        elif act == "merge_tanks":
            r = scdm_merge_tanks(model=model)
        elif act == "trim_column_tops":
            r = scdm_trim_column_tops(model=model)
        elif act == "align_corner_columns":
            r = scdm_align_corner_columns(model=model)
        elif act == "fix_top_plates":
            r = scdm_fix_top_plates(model=model)
        elif act == "restore_backup":
            r = scdm_process_restore(model=model, target_pid=tpid)
        else:
            return {"ok": False, "error": f"未知几何修改动作 action={act}"}
        if r and r.get("ok"):
            _invalidate_scdm_mesh_cache()
        return r

    def _t_scdm_edit_body(args):
        act = str(args.get("action") or "").strip().lower()
        if act not in ("delete", "cut_box", "cut_cylinder", "move", "undo", "redo"):
            return {"ok": False, "error": f"action 必须为 delete / cut_box / cut_cylinder / move / undo / redo，当前为: {act}"}
        tpid = int(args.get("target_pid") or 0)
        allow_core = bool(args.get("allow_core_delete", False))
        bboxes = list(args.get("bboxes") or [])
        body_names = list(args.get("body_names") or [])

        # 若传了 category/keyword/zone，先从空间映射里解析成精确 bboxes（undo/redo 不需要目标体）
        if act not in ("undo", "redo") and (not bboxes) and (args.get("category") or args.get("keyword") or args.get("zone") or body_names):
            data = _scdm_load_scan_data(refresh=False, target_pid=tpid)
            if data and data.get("parts"):
                ax = _scdm_axis_info((data.get("scan_summary") or {}).get("overall_bbox") or {})
                hits = _scdm_filter_parts(
                    data.get("parts") or [], ax,
                    category=args.get("category") or "",
                    keyword=args.get("keyword") or "",
                    zone=args.get("zone") or "",
                    body_names=body_names or None,
                    include_suppressed=False,
                )
                if act == "delete" and (not allow_core):
                    corners = [p for p, _ in hits if "集装箱角件" in str(p.get("category") or "")]
                    if corners:
                        return {
                            "ok": False,
                            "blocked_core_count": len(corners),
                            "error": f"安全拦截：本次物理删除命中 {len(corners)} 个集装箱角件，默认禁止删除。如确需删除请显式传 allow_core_delete=true。",
                        }
                for p, _ in hits:
                    bb = p.get("bbox") or {}
                    if bb.get("min") and bb.get("max"):
                        bboxes.append(list(bb["min"]) + list(bb["max"]))

        st = scdm_live_status(target_pid=tpid)
        if not st.get("online"):
            return {"ok": False, "offline": True, "error": "SpaceClaim 实时插件未在线，请确认 SpaceClaim 已打开且 MeshKitScdmBridge 插件处于激活状态"}

        _tmp_dir = os.path.dirname(SCDM_RESULT)
        qedit_job = os.path.join(_tmp_dir, "meshkit_scdm_qedit_job.json")
        qedit_res = os.path.join(_tmp_dir, "meshkit_scdm_qedit_res.json")
        qedit_script = os.path.join(APP_DIR, "scdm_quick_edit.py")
        payload = {
            "action": act,
            "bboxes": bboxes,
            "body_names": body_names,
            "tol_mm": float(args.get("tol_mm") or 3.0),
            "center_mm": args.get("center_mm"),
            "size_mm": args.get("size_mm"),
            "box_min_mm": args.get("box_min_mm"),
            "box_max_mm": args.get("box_max_mm"),
            "axis": args.get("axis"),
            "diameter_mm": args.get("diameter_mm"),
            "depth_mm": args.get("depth_mm"),
            "delta_mm": args.get("delta_mm"),
            "steps": int(args.get("steps") or 1),
            "force": bool(args.get("force", False)),
            "max_delete": int(args.get("max_delete") or 50),
        }
        _write_json(qedit_job, payload)
        try:
            if os.path.isfile(qedit_res):
                os.remove(qedit_res)
        except Exception:
            pass
        lr = scdm_live_cmd("run_script", {"script": qedit_script}, timeout=120.0, target_pid=tpid or int(st.get("pid") or 0))
        res = _read_json(qedit_res)
        if res:
            if res.get("ok"):
                _invalidate_scdm_mesh_cache()
            return res
        return {"ok": False, "error": (lr or {}).get("error") or "SpaceClaim 几何修改脚本未返回结果"}

    def _t_mech_list_bodies(_args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        return call_bridge("list_bodies", timeout=120)

    def _t_mech_auto_scan(_args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        return scan_groups()

    def _t_mech_apply_rename_group(args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        sg = scan_groups()
        if not sg.get("ok"):
            return sg
        groups = sg.get("groups") or {}
        out = {"ok": True, "renamed": 0, "geom_groups": 0, "errors": []}
        if args.get("rename", True):
            mapping = []
            for g, ns in groups.items():
                for idx, n in enumerate(ns, 1):
                    mapping.append({"old": n, "new": "%s_%02d" % (g, idx)})
            rr = call_bridge("rename_bodies", {"items": mapping}, timeout=1200)
            out["renamed"] = rr.get("renamed", 0)
            if rr.get("failed"):
                out["errors"].extend(rr["failed"][:5])
            sg2 = scan_groups()
            if sg2.get("groups"):
                groups = sg2["groups"]
        if args.get("geom_group", True):
            try:
                call_bridge("ungroup_folders", {"names": ["*"]}, timeout=1200)
            except Exception:
                pass
            items = [{"group": g, "bodies": ns} for g, ns in groups.items() if ns]
            gg = call_bridge("group_geometry", {"items": items}, timeout=1800)
            out["geom_groups"] = len(gg.get("groups") or [])
            if gg.get("failed"):
                out["errors"].extend(gg["failed"][:5])
        try:
            cache_invalidate()
            _m3d = os.path.join(IPC_DIR, "mech_3d_latest.bin")
            if os.path.isfile(_m3d):
                os.remove(_m3d)
        except Exception:
            pass
        return out

    def _t_mech_move_body(args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        name = (args.get("body") or "").strip()
        to = (args.get("to") or "").strip()
        if not name or not to:
            return {"ok": False, "error": "缺少 body 或 to 参数"}
        bodies = _bodies_once()
        bid = next((b.get("id") for b in bodies if b.get("name") == name), None)
        if bid is None:
            return {"ok": False, "error": f"未找到几何体: {name}"}
        ov, _ = _ovr_load()
        ov[str(bid)] = to
        _ovr_save(ov)
        return {"ok": True, "body": name, "id": bid, "to": to}

    def _t_mech_analyze_contacts(args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        pl = {
            "gap_tol_mm": float(args.get("gap_tol_mm", 3.0)),
            "missing_tol_mm": float(args.get("missing_tol_mm", 3.0)),
            "shell_edge_tol_mm": float(args.get("shell_edge_tol_mm", 8.0)),
        }
        return call_bridge("analyze_contacts", pl, timeout=180)

    def _t_mech_modify_contacts(args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        return call_bridge("modify_contacts", dict(args), timeout=300)

    def _t_mech_focus(args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        return call_bridge("focus_contact", dict(args), timeout=30)

    def _t_mech_refresh_geom(_args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        return call_bridge("refresh_geometry", {}, timeout=600)

    def _t_mech_mesh_status(_args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        st = call_bridge("status", timeout=30)
        cats = call_bridge("scan_categories", timeout=60)
        return {"ok": True, "status": st, "categories": (cats.get("categories") if isinstance(cats, dict) else [])}

    def _t_mech_mesh_errors(_args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        return analyze_mesh_messages()

    def _t_mech_tank_quality(args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        st = call_bridge("status", timeout=60)
        return _evaluate_tank_quality(st)

    def _t_fluent_config(_args):
        import fluent_setup as _fs
        cfg = _fs.load_fluent_config(APP_DIR)
        return {
            "ok": True,
            "config": cfg,
            "bridge": _fs.fluent_bridge_status(APP_DIR),
            "env": _fs.detect_fluent_env(),
        }

    def _t_fluent_apply(args):
        import fluent_setup as _fs
        step = (args.get("step") or "all").strip().lower()
        if step == "sync_zones":
            st = _fs.fluent_bridge_status(APP_DIR)
            if not st.get("alive"):
                return {"ok": False, "error": "Fluent 桥接未在线", "connect_cmd": st.get("connect_cmd")}
            _fs.send_fluent_commands(APP_DIR, [], timeout=15.0)
            cfg = _fs.load_fluent_config(APP_DIR)
            cfg, synced = _fs.sync_geometry_from_live_fluent(APP_DIR, cfg)
            cfg = _fs.save_fluent_config(APP_DIR, cfg)
            return {"ok": True, "synced": synced, "bridge": _fs.fluent_bridge_status(APP_DIR)}
        return _fs.apply_to_live_fluent(ROOT, APP_DIR, None, action=step)

    def _pick_pid(args, allow_solving=False):
        p = (args or {}).get("pid")
        if p:
            try:
                return int(p)
            except Exception:
                pass
        import solve_monitor as _sm
        insts = (_sm.list_solve_instances(IPC_DIR) or {}).get("instances") or []
        if not allow_solving:
            idle = [x for x in insts if x.get("connected") and not x.get("is_solving")]
            if idle:
                return int(idle[0]["pid"])
        conn = [x for x in insts if x.get("connected")]
        if conn:
            return int(conn[0]["pid"])
        if insts:
            return int(insts[0]["pid"])
        tp = target_pid()
        return int(tp) if tp else None

    def _t_playbook(_args):
        import ai_gateway as _ag
        return _ag.build_ai_playbook("http://127.0.0.1:8765", live_status=_t_status({}))

    def _t_mech_diagnose(_args):
        import setup_ansys_plugins as _sap
        import solve_monitor as _sm
        diag = _sap.diagnose_mechanical(ROOT, APP_DIR)
        diag["live_instances"] = _sm.list_solve_instances(IPC_DIR)
        return diag

    def _t_scdm_memory(_args):
        import scdm_memory as _scm
        return {"ok": True, "memory": _scm.load_memory(APP_DIR)}

    def _t_mech_list_materials(_args):
        lib = load_material_library()
        mech_mats = []
        if bridge_alive():
            try:
                mr = call_bridge("list_materials", timeout=20)
                if mr and mr.get("ok"):
                    mech_mats = mr.get("materials") or []
            except Exception:
                pass
        return {"ok": True, "library": lib, "mech_materials": mech_mats}

    def _t_mech_set_body_materials(args):
        pid_i = _pick_pid(args, allow_solving=False)
        if not pid_i:
            return {"ok": False, "error": "未检测到已连接的空闲 Mechanical 实例"}
        mat = (args.get("material") or "").strip()
        bods = args.get("bodies") or []
        if not mat or not bods:
            return {"ok": False, "error": "缺少 material 或 bodies 参数"}
        return call_bridge_pid(pid_i, "apply_solver_fixes", {
            "fixes": [{"id": "ai_mat", "title": f"指派材料 {mat}", "action": "set_body_material",
                       "params": {"material_name": mat, "body_names": list(bods)}}]
        }, timeout=90)

    def _t_mech_apply_mesh_settings(args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        cfg = load_config()
        if isinstance(args.get("sizes"), dict):
            cfg.setdefault("sizes", {}).update(args["sizes"])
        if isinstance(args.get("methods"), dict):
            cfg.setdefault("methods", {}).update(args["methods"])
        if isinstance(args.get("settings"), dict):
            cfg.setdefault("settings", {}).update(args["settings"])
        save_config(cfg)
        return call_bridge("apply", cfg, timeout=600)

    def _t_mech_generate_mesh(_args):
        if not bridge_alive():
            return {"ok": False, "error": "Mechanical 桥接未在线"}
        return call_bridge("mesh", {}, timeout=1800)

    def _t_solve_list_instances(_args):
        import solve_monitor as _sm
        return _sm.list_solve_instances(IPC_DIR)

    def _t_solve_monitor(args):
        import solve_monitor as _sm
        pid_i = _pick_pid(args, allow_solving=True)
        return _sm.get_solve_monitor(IPC_DIR, pid=pid_i)

    def _t_solve_locate_errors(args):
        import solve_monitor as _sm
        pid_i = _pick_pid(args, allow_solving=False)
        if not pid_i:
            return {"ok": False, "error": "未检测到空闲直连的 Mechanical 实例"}
        mon = _sm.get_solve_monitor(IPC_DIR, pid=pid_i)
        ed = mon.get("error_diagnosis") or {}
        loc_req = ed.get("locatable") or {}
        nids = args.get("node_ids") if args.get("node_ids") is not None else (loc_req.get("node_ids") or [])
        eids = args.get("element_ids") if args.get("element_ids") is not None else (loc_req.get("element_ids") or [])
        res = call_bridge_pid(pid_i, "locate_solver_entities", {
            "node_ids": nids, "element_ids": eids, "include_messages": True
        }, timeout=35)
        if not (res and res.get("ok")):
            return res or {"ok": False, "error": "反查实体失败"}
        merged = _sm.analyze_solver_errors(mon.get("solve_out"), mon.get("file_err"), mon.get("file_cnd"), mech_messages=res.get("mech_messages") or [])
        return {"ok": True, "pid": pid_i, "nodes": res.get("nodes"), "elements": res.get("elements"), "error_diagnosis": merged}

    def _t_solve_focus_location(args):
        pid_i = _pick_pid(args, allow_solving=False)
        if not pid_i:
            return {"ok": False, "error": "未检测到空闲直连的 Mechanical 实例"}
        return call_bridge_pid(pid_i, "focus_solver_location", dict(args), timeout=25)

    def _t_solve_apply_fixes(args):
        pid_i = _pick_pid(args, allow_solving=False)
        if not pid_i:
            return {"ok": False, "error": "未检测到空闲直连的 Mechanical 实例"}
        fixes = args.get("fixes") or []
        if not fixes:
            return {"ok": False, "error": "缺少 fixes 列表"}
        return call_bridge_pid(pid_i, "apply_solver_fixes", {"fixes": fixes}, timeout=120)

    def _t_fluent_metrics(args):
        import fluent_report as _fr
        return _fr.query_fluent_metrics(
            APP_DIR,
            inlet_zone=(args.get("inlet_zone") or "inlet"),
            species_field=(args.get("species_field") or "v5"),
        )

    def _t_rep_case_summary(args):
        pid_i = _pick_pid(args, allow_solving=False)
        if not pid_i:
            return {"ok": False, "error": "未检测到空闲直连的 Mechanical 实例"}
        return call_bridge_pid(pid_i, "collect_case_summary", {}, timeout=60)

    def _t_rep_extract_shell(args):
        pid_i = _pick_pid(args, allow_solving=False)
        if not pid_i:
            return {"ok": False, "error": "未检测到空闲直连的 Mechanical 实例"}
        return call_bridge_pid(pid_i, "result_extract_faces", {
            "body_pattern": args.get("body_pattern") or "SteelJacket",
            "rule": "envelope", "tol_mm": 1.5, "keep_chamfers": True, "keep_big_plates": True,
            "result_type": "EquivalentStress", "name": "无钢筋纯钢壳等效应力", "overwrite": True,
        }, timeout=180)

    def _t_rep_export_images(args):
        pid_i = _pick_pid(args, allow_solving=False)
        if not pid_i:
            return {"ok": False, "error": "未检测到空闲直连的 Mechanical 实例"}
        tag = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff\-]+", "_", str(args.get("case_tag") or "ai_shots")).strip("_")
        out_dir = os.path.abspath(os.path.join(ROOT, "reports", f"shots_{tag}_{time.strftime('%Y%m%d_%H%M%S')}"))
        os.makedirs(out_dir, exist_ok=True)
        pl = dict(args)
        pl["out_dir"] = out_dir
        return call_bridge_pid(pid_i, "export_report_images", pl, timeout=240)

    def _t_rep_red_zones(args):
        pid_i = _pick_pid(args, allow_solving=False)
        if not pid_i:
            return {"ok": False, "error": "未检测到空闲直连的 Mechanical 实例"}
        y = float(args.get("yield_mpa") or 235.0)
        sf = float(args.get("safety_factor") or 1.25)
        allow = float(args.get("allowable_mpa") or round(y / sf, 2))
        out_dir = os.path.abspath(os.path.join(ROOT, "reports", f"red_zones_ai_{time.strftime('%Y%m%d_%H%M%S')}"))
        os.makedirs(out_dir, exist_ok=True)
        pl = {
            "material_name": args.get("material_name") or "Q235",
            "yield_mpa": y, "safety_factor": sf, "allowable_mpa": allow,
            "min_dist_mm": float(args.get("min_dist_mm") or 185.0),
            "out_dir": out_dir, "export_images": True,
        }
        return call_bridge_pid(pid_i, "extract_red_zones", pl, timeout=240)

    def _t_rep_list_schemes(_args):
        import report_memory as _rm
        return {"ok": True, "schemes": _rm.list_schemes(APP_DIR)}

    def _t_rep_generate_word(args):
        import report_generator as _rg
        rep_root = os.path.abspath(os.path.join(ROOT, "reports"))
        os.makedirs(rep_root, exist_ok=True)
        st = (args.get("solver_type") or "mechanical").lower()
        proj = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff\-]+", "_", str(args.get("project_name") or "仿真报告")).strip("_")
        out_path = os.path.join(rep_root, f"{proj}_AI报告_{time.strftime('%Y%m%d_%H%M%S')}.docx")
        res = _rg.generate_fluent_report(out_path, args) if st == "fluent" else _rg.generate_executive_report(out_path, args)
        rel = os.path.relpath(out_path, rep_root).replace("\\", "/")
        return dict(res, path=out_path, rel=rel, download_url="/api/reports/file?download=1&path=" + rel)

    def _list_live_scdm_instances():
        import glob as _glob
        out = []
        now = time.time()
        pat = os.path.join(SCDM_TEMP, "meshkit_scdm_live_state_*.json")
        for fp in _glob.glob(pat):
            try:
                age = now - os.path.getmtime(fp)
                if age > 300.0:
                    continue
                d = _read_json(fp) or {}
                pid = int(d.get("pid") or 0)
                if not pid:
                    continue
                doc = str(d.get("doc") or "").strip()
                label = os.path.basename(doc) if doc else f"空白文档 (PID {pid})"
                out.append({
                    "pid": pid,
                    "doc": doc,
                    "label": label,
                    "age_s": round(age, 1),
                    "has_doc": bool(doc),
                })
            except Exception:
                pass
        out.sort(key=lambda x: (0 if x["has_doc"] else 1, x["age_s"]))
        return out

    def _viewer3d_prefs_path():
        return os.path.join(IPC_DIR, "viewer3d_prefs.json")

    def _load_viewer3d_prefs():
        d = _read_json(_viewer3d_prefs_path())
        return d if isinstance(d, dict) else {}

    def _save_viewer3d_prefs(source=None, target_pid=None, mode=None):
        cur = _load_viewer3d_prefs()
        if source in ("scdm", "mech"):
            cur["source"] = source
        if target_pid is not None and int(target_pid or 0) > 0:
            cur["scdm_pid"] = int(target_pid)
        if mode in ("solid", "xray", "wire"):
            cur["mode"] = mode
        cur["updated_at"] = round(time.time(), 1)
        try:
            _write_json(_viewer3d_prefs_path(), cur)
        except Exception:
            pass
        return cur

    def _viewer3d_export_state():
        if not hasattr(_build_ai_tool_ctx, "_v3d_lock"):
            _build_ai_tool_ctx._v3d_lock = threading.Lock()
            _build_ai_tool_ctx._v3d_job = {
                "running": False,
                "source": "",
                "target_pid": 0,
                "started_at": 0.0,
                "error": "",
                "done_at": 0.0,
            }
        return _build_ai_tool_ctx._v3d_lock, _build_ai_tool_ctx._v3d_job

    def _start_async_viewer3d_export(src, target_pid, force=False):
        lock, job = _viewer3d_export_state()
        with lock:
            if job["running"]:
                return dict(job)
            job.update({
                "running": True,
                "source": src,
                "target_pid": int(target_pid or 0),
                "started_at": time.time(),
                "error": "",
            })

        def _worker():
            err = ""
            try:
                if src == "scdm":
                    r = scdm_preview_mesh(
                        target_pid=int(target_pid or 0),
                        include_suppressed=True,
                        quality="fast",
                        timeout=180,
                        force=True,
                    )
                    if not (r and r.get("ok") and r.get("bin_bytes")):
                        err = (r or {}).get("error") or "SpaceClaim 3D 提取失败"
                    else:
                        actual_doc = str(r.get("doc") or "").strip()
                        doc_mtime = 0.0
                        try:
                            if actual_doc and os.path.isfile(actual_doc):
                                doc_mtime = round(os.path.getmtime(actual_doc), 2)
                        except Exception:
                            pass
                        meta = {
                            "pid": int(r.get("pid") or target_pid or 0),
                            "doc": actual_doc,
                            "doc_mtime": doc_mtime,
                            "ts": time.time(),
                            "bytes": len(r["bin_bytes"]),
                        }
                        try:
                            _write_json(os.path.join(IPC_DIR, "scdm_3d_latest.meta.json"), meta)
                        except Exception:
                            pass
                else:
                    out_bin = os.path.join(IPC_DIR, "mech_3d_latest.bin")
                    r3d = call_bridge("export_mech_3d", {"out_path": out_bin}, timeout=120)
                    if not (r3d and r3d.get("ok")) or not os.path.isfile(out_bin):
                        err = (r3d or {}).get("error") or "导出 Mechanical 3D 网格失败"
            except Exception as exc:
                err = str(exc)[:220]
            with lock:
                job["running"] = False
                job["error"] = err
                job["done_at"] = time.time()

        threading.Thread(target=_worker, daemon=True, name="viewer3d-export").start()
        with lock:
            return dict(job)

    def _resolve_preferred_source(req_src, st):
        if req_src in ("scdm", "mech"):
            return req_src
        prefs = _load_viewer3d_prefs()
        saved = prefs.get("source")
        if saved == "scdm" and (st["spaceclaim_connected"] or st["scdm_cached"]):
            return "scdm"
        if saved == "mech" and (st["mechanical_connected"] or st["mech_cached"]):
            return "mech"
        if st["mechanical_connected"]:
            return "mech"
        if st["spaceclaim_connected"]:
            return "scdm"
        if st["scdm_cached"]:
            return "scdm"
        if st["mech_cached"]:
            return "mech"
        return "mech"

    def _viewer3d_status_dict():
        mech_ok = bool(bridge_alive())
        scdm_insts = _list_live_scdm_instances()
        if not scdm_insts:
            try:
                st_sc = scdm_live_status(max_age=180.0)
                if st_sc and st_sc.get("online"):
                    doc = str(st_sc.get("doc") or "").strip()
                    pid = int(st_sc.get("pid") or 0)
                    scdm_insts.append({
                        "pid": pid,
                        "doc": doc,
                        "label": os.path.basename(doc) if doc else f"空白文档 (PID {pid})",
                        "age_s": round(float(st_sc.get("age") or 0), 1),
                        "has_doc": bool(doc),
                    })
            except Exception:
                pass
        scdm_ok = len(scdm_insts) > 0
        mech_bin = os.path.join(IPC_DIR, "mech_3d_latest.bin")
        scdm_bin = os.path.join(IPC_DIR, "scdm_3d_latest.bin")
        mech_insts = []
        try:
            mech_insts = _t_solve_list_instances({}).get("instances") or []
        except Exception:
            pass
        prefs = _load_viewer3d_prefs()
        _, job = _viewer3d_export_state()
        return {
            "ok": True,
            "spaceclaim_connected": scdm_ok,
            "mechanical_connected": mech_ok,
            "scdm_instances": scdm_insts,
            "mech_instances": mech_insts,
            "mech_cached": os.path.isfile(mech_bin) and os.path.getsize(mech_bin) > 128,
            "scdm_cached": os.path.isfile(scdm_bin) and os.path.getsize(scdm_bin) > 128,
            "prefs": prefs,
            "exporting": bool(job.get("running")),
            "export_source": job.get("source") or "",
            "export_elapsed_s": round(time.time() - float(job.get("started_at") or time.time()), 1) if job.get("running") else 0.0,
        }

    def _t_open_3d_viewer(args):
        st = _viewer3d_status_dict()
        prefs = st.get("prefs") or {}
        req_src = str((args or {}).get("source") or "auto").strip().lower()
        if req_src not in ("auto", "scdm", "mech"):
            req_src = "auto"
        pref = _resolve_preferred_source(req_src, st)
        if req_src in ("scdm", "mech"):
            _save_viewer3d_prefs(source=req_src)
        focus_body = str((args or {}).get("focus_body") or "").strip()
        mode = str((args or {}).get("mode") or prefs.get("mode") or "solid").strip().lower()
        if mode not in ("solid", "xray", "wire"):
            mode = "solid"
        refresh = bool((args or {}).get("refresh", False))
        return {
            "ok": True,
            "source": req_src,
            "preferred_source": pref,
            "scdm_pid": int(prefs.get("scdm_pid") or 0),
            "focus_body": focus_body,
            "mode": mode,
            "refresh": refresh,
            "spaceclaim_connected": st["spaceclaim_connected"],
            "mechanical_connected": st["mechanical_connected"],
            "scdm_instances": st["scdm_instances"],
            "mech_cached": st["mech_cached"],
            "scdm_cached": st["scdm_cached"],
            "viewer_url": "http://127.0.0.1:8765/viewer3d",
            "message": (
                f"已打开 MeshKit 实时 3D 视口（当前显示：{'SpaceClaim' if pref == 'scdm' else 'Mechanical'}，"
                f"SpaceClaim={'在线(' + str(len(st['scdm_instances'])) + '窗口)' if st['spaceclaim_connected'] else '离线'} / "
                f"Mechanical={'在线' if st['mechanical_connected'] else ('离线·有缓存模型' if st['mech_cached'] else '离线')}）"
                + (f"，聚焦零件：{focus_body}" if focus_body else "")
            ),
        }

    def _viewer3d_parked_path():
        return os.path.join(IPC_DIR, "viewer3d_parked.json")

    def _load_viewer3d_parked():
        d = _read_json(_viewer3d_parked_path())
        if isinstance(d, dict) and isinstance(d.get("items"), dict):
            return d
        return {"rev": 0, "items": {}, "last_note": ""}

    def _save_viewer3d_parked(items_dict, note=""):
        cur = _load_viewer3d_parked()
        out = {
            "rev": int(cur.get("rev") or 0) + 1,
            "items": items_dict,
            "last_note": str(note or ""),
            "updated_at": round(time.time(), 1),
        }
        try:
            _write_json(_viewer3d_parked_path(), out)
        except Exception:
            pass
        return out

    def _read_mesh_header_bodies(src="auto"):
        import struct as _struct
        st = _viewer3d_status_dict()
        eff = _resolve_preferred_source(src, st)
        fp = os.path.join(IPC_DIR, "scdm_3d_latest.bin" if eff == "scdm" else "mech_3d_latest.bin")
        if not (os.path.isfile(fp) and os.path.getsize(fp) > 16):
            alt = os.path.join(IPC_DIR, "mech_3d_latest.bin" if eff == "scdm" else "scdm_3d_latest.bin")
            if os.path.isfile(alt) and os.path.getsize(alt) > 16:
                fp = alt
            else:
                return []
        try:
            with open(fp, "rb") as f:
                head = f.read(8)
                if head[:4] == b"MK3D":
                    hlen = _struct.unpack("<I", head[4:8])[0]
                    raw = f.read(hlen)
                else:
                    hlen = _struct.unpack("<I", head[:4])[0]
                    raw = head[4:8] + f.read(max(0, hlen - 4))
            hdr = json.loads(raw.decode("utf-8", errors="replace"))
            return [str(b.get("name") or "") for b in (hdr.get("bodies") or []) if b.get("name")]
        except Exception:
            return []

    def _t_3d_set_aside(args):
        a = args or {}
        act = str(a.get("action") or a.get("sub_action") or "list").strip().lower()
        side = str(a.get("side") or "right").strip().lower()
        if side not in ("right", "left", "top", "front", "back"):
            side = "right"
        src = str(a.get("source") or "auto").strip().lower()
        cur = _load_viewer3d_parked()
        items = dict(cur.get("items") or {})

        if act == "list":
            all_names = _read_mesh_header_bodies(src)
            kws = [str(k).strip().lower() for k in (a.get("keywords") or []) if str(k).strip()]
            matched = [n for n in all_names if any(k in n.lower() for k in kws)] if kws else all_names[:120]
            return {
                "ok": True,
                "rev": cur.get("rev", 0),
                "parked_count": len(items),
                "items": items,
                "model_body_count": len(all_names),
                "sample_bodies": matched[:120],
            }

        if act == "restore_all":
            cnt = len(items)
            saved = _save_viewer3d_parked({}, note=f"已将 {cnt} 个零件全部归位" if cnt else "当前无移旁零件")
            return {"ok": True, "action": "restore_all", "restored_count": cnt, "parked_count": 0, **saved}

        req_names = [str(x).strip() for x in (a.get("body_names") or []) if str(x).strip()]
        if a.get("body_name"):
            req_names.append(str(a["body_name"]).strip())
        kws = [str(k).strip().lower() for k in (a.get("keywords") or []) if str(k).strip()]

        targets = list(dict.fromkeys(req_names))
        if kws:
            all_names = _read_mesh_header_bodies(src)
            for n in all_names:
                nl = n.lower()
                if any(k in nl for k in kws) and n not in targets:
                    targets.append(n)
            if act == "restore":
                for n in list(items.keys()):
                    nl = n.lower()
                    if any(k in nl for k in kws) and n not in targets:
                        targets.append(n)

        if not targets:
            return {"ok": False, "error": "未匹配到任何零件（请提供 body_names 或 keywords）", "parked_count": len(items), "items": items}

        if act == "move_aside":
            next_slot = max([int(v.get("slot") or 0) for v in items.values()] + [0]) + 1
            moved = []
            for nm in targets:
                if nm not in items:
                    items[nm] = {"side": side, "slot": next_slot}
                    next_slot += 1
                else:
                    items[nm]["side"] = side
                moved.append(nm)
            note = f"已将 {len(moved)} 个零件移到旁边"
            saved = _save_viewer3d_parked(items, note=note)
            return {
                "ok": True,
                "action": "move_aside",
                "moved_count": len(moved),
                "moved": moved[:60],
                "parked_count": len(items),
                **saved,
            }

        if act == "restore":
            restored = []
            for nm in targets:
                if nm in items:
                    del items[nm]
                    restored.append(nm)
            note = f"已将 {len(restored)} 个零件放回原位"
            saved = _save_viewer3d_parked(items, note=note)
            return {
                "ok": True,
                "action": "restore",
                "restored_count": len(restored),
                "restored": restored[:60],
                "parked_count": len(items),
                **saved,
            }

        return {"ok": False, "error": f"Unknown set_aside action: {act}"}

    def _t_viewer3d_data(args):
        import base64 as _b64
        import gzip as _gzip
        a = args or {}
        act = str(a.get("action") or "status").strip().lower()
        if act == "status":
            return _viewer3d_status_dict()

        if act == "save_prefs":
            saved = _save_viewer3d_prefs(
                source=a.get("source"),
                target_pid=a.get("target_pid"),
                mode=a.get("mode"),
            )
            return {"ok": True, "prefs": saved}

        if act == "parked":
            p = _load_viewer3d_parked()
            return {"ok": True, "rev": p.get("rev", 0), "items": p.get("items") or {}, "last_note": p.get("last_note") or ""}

        if act == "set_aside":
            sub = dict(a)
            sub["action"] = a.get("sub_action") or "move_aside"
            return _t_3d_set_aside(sub)

        if act == "focus":
            src = str(a.get("source") or "mech").strip().lower()
            if src == "mech":
                return _t_mech_focus({"body_name": a.get("body_name") or "", "pid": a.get("target_pid") or 0})
            bbox = a.get("bbox")
            if not (isinstance(bbox, list) and len(bbox) == 6):
                return {"ok": False, "error": "缺少零件包围盒，无法同步定位"}
            pid = int(a.get("target_pid") or 0)
            if not pid:
                insts = _list_live_scdm_instances()
                if insts:
                    pid = insts[0]["pid"]
            return scdm_live_cmd("highlight", {"bboxes": [bbox]}, timeout=8.0, target_pid=pid)

        if act == "mesh":
            st = _viewer3d_status_dict()
            prefs = st.get("prefs") or {}
            req_src = str(a.get("source") or "auto").strip().lower()
            force = bool(a.get("force", False))
            src = _resolve_preferred_source(req_src, st)
            if req_src in ("scdm", "mech"):
                _save_viewer3d_prefs(source=req_src, target_pid=a.get("target_pid"))

            target_pid = int(a.get("target_pid") or 0)
            if src == "scdm":
                insts = st["scdm_instances"]
                if not target_pid:
                    saved_pid = int(prefs.get("scdm_pid") or 0)
                    if saved_pid and any(x["pid"] == saved_pid for x in insts):
                        target_pid = saved_pid
                    elif insts:
                        target_pid = insts[0]["pid"]

            lock, job = _viewer3d_export_state()
            with lock:
                job_snap = dict(job)

            # Check if an async export for this source is already in flight
            if job_snap.get("running") and job_snap.get("source") == src:
                return {
                    "ok": True,
                    "pending": True,
                    "source": src,
                    "target_pid": target_pid,
                    "elapsed_s": round(time.time() - float(job_snap.get("started_at") or time.time()), 1),
                    "message": f"正在后台提取 {'SpaceClaim' if src == 'scdm' else 'Mechanical'} 轻量 3D 网格（已用时 {int(time.time() - float(job_snap.get('started_at') or time.time()))}s）…",
                    "status": st,
                }

            bin_path = os.path.join(IPC_DIR, "mech_3d_latest.bin" if src == "mech" else "scdm_3d_latest.bin")
            has_disk = os.path.isfile(bin_path) and os.path.getsize(bin_path) > 128

            # Determine if we need to kick off a non-blocking background export
            need_export = False
            if src == "mech":
                if st["mechanical_connected"] and (force or not has_disk or (time.time() - os.path.getmtime(bin_path) > 300.0)):
                    need_export = True
                elif not has_disk:
                    return {"ok": False, "source": "mech", "error": "Mechanical 当前未运行且无缓存模型；请打开 Mechanical 或切换至 SpaceClaim", "status": st}
            else:
                meta = _read_json(os.path.join(IPC_DIR, "scdm_3d_latest.meta.json")) or {}
                picked_inst = next((x for x in st["scdm_instances"] if int(x["pid"]) == int(target_pid)), None)
                live_doc = str((picked_inst or {}).get("doc") or "").strip()
                live_mtime = 0.0
                try:
                    if live_doc and os.path.isfile(live_doc):
                        live_mtime = round(os.path.getmtime(live_doc), 2)
                except Exception:
                    pass
                pid_changed = bool(target_pid and int(meta.get("pid") or 0) != int(target_pid))
                meta_doc = str(meta.get("doc") or "").strip()
                doc_changed = bool(live_doc and (
                    (not meta_doc) or
                    os.path.normcase(os.path.abspath(meta_doc)) != os.path.normcase(os.path.abspath(live_doc))
                ))
                mtime_changed = bool(live_mtime > 0 and abs(float(meta.get("doc_mtime") or 0.0) - live_mtime) > 0.5)
                if st["spaceclaim_connected"] and (force or not has_disk or pid_changed or doc_changed or mtime_changed):
                    need_export = True
                elif not has_disk:
                    return {"ok": False, "source": "scdm", "error": "SpaceClaim 当前未连接且无缓存模型", "status": st}

            # If a recent background export just failed on this source, surface its error instead of looping
            if need_export and (not force) and job_snap.get("error") and job_snap.get("source") == src and (time.time() - float(job_snap.get("done_at") or 0) < 15.0):
                if not has_disk:
                    return {"ok": False, "source": src, "error": job_snap["error"], "status": st}
                need_export = False

            if need_export:
                _start_async_viewer3d_export(src, target_pid, force=force)
                return {
                    "ok": True,
                    "pending": True,
                    "source": src,
                    "target_pid": target_pid,
                    "elapsed_s": 0.0,
                    "message": f"已启动后台提取 {'SpaceClaim' if src == 'scdm' else 'Mechanical'} 轻量 3D 网格，完成后自动缓存秒开…",
                    "status": st,
                }

            with open(bin_path, "rb") as f:
                raw_bin = f.read()

            if src == "mech":
                from_cache = not st["mechanical_connected"]
                label = "Mechanical · 实时" if st["mechanical_connected"] else "Mechanical · 缓存预览（当前未连接）"
            else:
                from_cache = not st["spaceclaim_connected"]
                picked = next((x for x in st["scdm_instances"] if x["pid"] == target_pid), None)
                label = f"SpaceClaim · {picked['label'] if picked else '缓存预览'}"

            ts_tag = int(os.path.getmtime(bin_path))
            bin_url = f"http://127.0.0.1:{PORT}/api/viewer3d/bin?source={src}&t={ts_tag}"
            gz = _gzip.compress(raw_bin, compresslevel=5) if len(raw_bin) <= 18 * 1024 * 1024 else b""
            res_obj = {
                "ok": True,
                "pending": False,
                "source": src,
                "from_cache": from_cache,
                "label": label,
                "target_pid": target_pid,
                "raw_bytes": len(raw_bin),
                "gz_bytes": len(gz),
                "bin_url": bin_url,
                "status": st,
            }
            # Hard safety cap: never shove >4.5 MB gzipped base64 over Electron postMessage IPC
            if gz and len(gz) <= 4_500_000:
                res_obj["bin_gz_b64"] = _b64.b64encode(gz).decode("ascii")
            else:
                res_obj["large_binary"] = True
            return res_obj

        return {"ok": False, "error": f"Unknown viewer3d action: {act}"}

    def _t_discover_api(a):
        import ai_gateway as _ag
        a = a or {}
        return _ag.discover_meshkit_apis(
            APP_DIR,
            query=str(a.get("query") or ""),
            kind=str(a.get("kind") or "all"),
            limit=int(a.get("limit") or 25),
            base_url=f"http://127.0.0.1:{PORT}",
        )

    def _t_call_api(a):
        a = a or {}
        method = str(a.get("method") or "POST").strip().upper()
        if method not in ("GET", "POST"):
            return {"ok": False, "error": f"不支持的 HTTP 方法: {method}（仅支持 GET / POST）"}
        rpath = str(a.get("path") or "").strip()
        if not rpath.startswith("/api/") or ".." in rpath or "\n" in rpath or "\r" in rpath or "://" in rpath:
            return {"ok": False, "error": "安全限制：path 必须是以 /api/ 开头的本机相对路径（例如 /api/scdm/groups/load）"}
        if rpath.split("?", 1)[0] in ("/api/config", "/api/ai/config"):
            return {"ok": False, "error": "安全限制：不允许通过通用调用器读取/修改密钥配置端点"}
        timeout_s = max(3.0, min(float(a.get("timeout_s") or 120.0), 300.0))
        url = f"http://127.0.0.1:{PORT}{rpath}"
        data_bytes = None
        headers = {}
        if method == "POST":
            body_obj = a.get("body")
            if body_obj is None:
                body_obj = {}
            data_bytes = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        def _redact_secrets(obj):
            if isinstance(obj, dict):
                return {k: ("***" if "api_key" in str(k).lower() or "token" in str(k).lower() else _redact_secrets(v)) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_redact_secrets(x) for x in obj]
            return obj

        import urllib.request as _ureq
        import urllib.error as _uerr
        try:
            req = _ureq.Request(url, data=data_bytes, headers=headers, method=method)
            with _ureq.urlopen(req, timeout=timeout_s) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                raw = resp.read()
                if "application/octet-stream" in ctype or "image/" in ctype:
                    return {
                        "ok": True,
                        "status": resp.status,
                        "path": rpath,
                        "content_type": ctype,
                        "bytes": len(raw),
                        "note": "返回为二进制/图片数据，已省略原始内容",
                    }
                txt = raw.decode("utf-8", errors="replace")
                try:
                    parsed = _redact_secrets(json.loads(txt))
                    if isinstance(parsed, dict):
                        parsed.setdefault("_called", f"{method} {rpath}")
                        return parsed
                    return {"ok": True, "_called": f"{method} {rpath}", "data": parsed}
                except Exception:
                    return {"ok": True, "status": resp.status, "path": rpath, "text": txt[:4000]}
        except _uerr.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                err_body = str(e)
            return {"ok": False, "status": e.code, "path": rpath, "error": f"HTTP {e.code}: {err_body}"}
        except Exception as e:
            return {"ok": False, "path": rpath, "error": str(e)[:300]}

    return {
        "meshkit_open_3d_viewer": _t_open_3d_viewer,
        "meshkit_3d_set_aside": _t_3d_set_aside,
        "meshkit_viewer3d_data": _t_viewer3d_data,
        "meshkit_status": _t_status,
        "meshkit_playbook": _t_playbook,
        "meshkit_discover_api": _t_discover_api,
        "meshkit_call_api": _t_call_api,
        "meshkit_set_mode": _t_set_mode,
        "mech_diagnose_connection": _t_mech_diagnose,
        "scdm_get_status": _t_scdm_status,
        "scdm_get_selection": _t_scdm_get_selection,
        "scdm_get_feedback": _t_scdm_feedback,
        "scdm_get_memory": _t_scdm_memory,
        "scdm_spatial_map": _t_scdm_spatial_map,
        "scdm_find_parts": _t_scdm_find_parts,
        "scdm_highlight_parts": _t_scdm_highlight_parts,
        "scdm_suppress_parts": _t_scdm_suppress_parts,
        "scdm_diagnose_geometry": _t_scdm_diagnose_geometry,
        "scdm_modify_geometry": _t_scdm_modify_geometry,
        "scdm_edit_body": _t_scdm_edit_body,
        "mech_list_bodies": _t_mech_list_bodies,
        "mech_auto_scan_groups": _t_mech_auto_scan,
        "mech_apply_rename_group": _t_mech_apply_rename_group,
        "mech_move_body_group": _t_mech_move_body,
        "mech_list_materials": _t_mech_list_materials,
        "mech_set_body_materials": _t_mech_set_body_materials,
        "mech_analyze_contacts": _t_mech_analyze_contacts,
        "mech_modify_contacts": _t_mech_modify_contacts,
        "mech_focus_entity": _t_mech_focus,
        "mech_refresh_geometry": _t_mech_refresh_geom,
        "mech_get_mesh_status": _t_mech_mesh_status,
        "mech_apply_mesh_settings": _t_mech_apply_mesh_settings,
        "mech_generate_mesh": _t_mech_generate_mesh,
        "mech_analyze_mesh_errors": _t_mech_mesh_errors,
        "mech_tank_fluid_quality": _t_mech_tank_quality,
        "solve_list_instances": _t_solve_list_instances,
        "solve_monitor": _t_solve_monitor,
        "solve_locate_errors": _t_solve_locate_errors,
        "solve_focus_location": _t_solve_focus_location,
        "solve_apply_fixes": _t_solve_apply_fixes,
        "fluent_get_config": _t_fluent_config,
        "fluent_apply_step": _t_fluent_apply,
        "fluent_get_metrics": _t_fluent_metrics,
        "report_collect_case_summary": _t_rep_case_summary,
        "report_extract_pure_steel_shell": _t_rep_extract_shell,
        "report_export_images": _t_rep_export_images,
        "report_extract_red_zones": _t_rep_red_zones,
        "report_list_schemes": _t_rep_list_schemes,
        "report_generate_word": _t_rep_generate_word,
        "meshkit_ai_inbox": lambda a: __import__("ai_relay").list_inbox(
            IPC_DIR, agent=(a or {}).get("agent") or "all", status=(a or {}).get("status") or "pending_relay"
        ),
        "meshkit_ai_reply": lambda a: __import__("ai_relay").post_reply(
            IPC_DIR, msg_id=(a or {}).get("msg_id") or "", reply=(a or {}).get("reply") or "", agent=(a or {}).get("agent") or "external_ai"
        ),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "MeshKitAI/1.0"

    def log_message(self, fmt, *args):  # 静音
        pass

    # ---------- 工具 ----------
    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", extra_headers=None):
        use_gzip = False
        if (
            len(body) > 32768
            and ctype == "application/octet-stream"
            and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        ):
            try:
                body = gzip.compress(body, compresslevel=1)
                use_gzip = True
            except Exception:
                use_gzip = False
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(str(hk), str(hv))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "X-MeshKit-Cache, X-MeshKit-Cache-Key")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Mcp-Session-Id")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Mcp-Session-Id")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def _json(self, obj, code=200):
        def _clean(v):
            if isinstance(v, float):
                if math.isnan(v) or math.isinf(v):
                    return None
                return 0.0 if v == 0.0 else v
            if isinstance(v, dict):
                return {k: _clean(val) for k, val in v.items()}
            if isinstance(v, (list, tuple)):
                return [_clean(val) for val in v]
            return v
        self._send(code, json.dumps(_clean(obj), ensure_ascii=False, default=str).encode("utf-8"))

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    # ---------- 路由 ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path in ("/scdm", "/scdm/", "/scdm.html"):
                return self._static("scdm.html")
            if path in ("/organize", "/organize/", "/organize.html"):
                return self._static("organize.html")
            if path in ("/contacts", "/contacts/", "/contacts.html"):
                return self._static("contacts.html")
            if path in ("/solve", "/solve/", "/solve.html"):
                return self._static("solve.html")
            if path in ("/fluent", "/fluent/", "/fluent.html"):
                return self._static("fluent.html")
            if path in ("/report", "/report/", "/report.html"):
                return self._static("report.html")
            if path in ("/viewer3d", "/viewer3d/", "/viewer3d.html"):
                return self._static("mcp_viewer3d.html")
            if path == "/api/reports/file":
                rel = (qs.get("path") or [""])[0].strip()
                dl = (qs.get("download") or ["0"])[0] in ("1", "true", "yes")
                rep_root = os.path.abspath(os.path.join(ROOT, "reports"))
                cand = os.path.abspath(rel) if os.path.isabs(rel) else os.path.abspath(os.path.join(rep_root, rel))
                if not (cand.startswith(rep_root + os.sep) and os.path.isfile(cand)):
                    return self._json({"ok": False, "error": "文件不存在或路径越界"}, 404)
                ext_l = os.path.splitext(cand)[1].lower()
                ctype = {
                    ".png": "image/png",
                    ".jpg": "image/jpeg",
                    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ".csv": "text/csv; charset=utf-8",
                    ".json": "application/json; charset=utf-8",
                }.get(ext_l, "application/octet-stream")
                with open(cand, "rb") as f:
                    raw = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                if dl or ext_l in (".docx", ".csv"):
                    from urllib.parse import quote
                    fname = os.path.basename(cand)
                    self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(fname)}")
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/reports/list":
                rep_root = os.path.abspath(os.path.join(ROOT, "reports"))
                items = []
                if os.path.isdir(rep_root):
                    for root_d, _, fnames in os.walk(rep_root):
                        for fn in fnames:
                            if os.path.splitext(fn)[1].lower() in (".docx", ".csv", ".png"):
                                full = os.path.join(root_d, fn)
                                rel = os.path.relpath(full, rep_root).replace("\\", "/")
                                st = os.stat(full)
                                items.append({
                                    "name": fn,
                                    "rel": rel,
                                    "path": full,
                                    "ext": os.path.splitext(fn)[1].lower(),
                                    "size_kb": round(st.st_size / 1024.0, 1),
                                    "mtime": st.st_mtime,
                                    "mtime_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                                })
                items.sort(key=lambda x: x["mtime"], reverse=True)
                return self._json({"ok": True, "items": items[:60]})
            if path == "/api/report/schemes":
                import report_memory as _rm
                return self._json(_rm.list_schemes(APP_DIR))
            if path == "/api/fluent/report/status":
                import fluent_report as _fr
                return self._json(_fr.get_fluent_post_status(APP_DIR))
            if path == "/api/report/ai_status":
                import report_ai as _ra
                jid = (qs.get("job_id") or [""])[0].strip()
                return self._json(_ra.get_ai_report_job(jid))
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])

            if path == "/api/solve/instances":
                import solve_monitor as _sm
                return self._json(_sm.list_solve_instances(IPC_DIR))

            if path in ("/api/solve/monitor", "/api/solve/status"):
                import solve_monitor as _sm
                pid_q = (qs.get("pid") or [""])[0].strip()
                wdir_q = (qs.get("working_dir") or [""])[0].strip()
                pid_i = int(pid_q) if pid_q.isdigit() else None
                return self._json(_sm.get_solve_monitor(IPC_DIR, pid=pid_i, working_dir=wdir_q or None))

            if path == "/openapi.json":
                import ai_gateway as _ag
                host = self.headers.get("Host") or f"{HOST}:{PORT}"
                return self._json(_ag.build_openapi_spec(f"http://{host}"))

            if path == "/api/v1/tools":
                import ai_gateway as _ag
                return self._json({"ok": True, "count": len(_ag.TOOLS), "tools": _ag.TOOLS})

            if path == "/api/ai/playbook":
                import ai_gateway as _ag
                return self._json(_ag.build_ai_playbook("http://127.0.0.1:8765"))

            if path == "/api/ai/routes":
                import ai_gateway as _ag
                q_arg = (qs.get("q") or qs.get("query") or [""])[0].strip()
                k_arg = (qs.get("kind") or ["all"])[0].strip()
                l_arg = (qs.get("limit") or ["25"])[0].strip()
                lim_i = int(l_arg) if l_arg.isdigit() else 25
                return self._json(_ag.discover_meshkit_apis(
                    APP_DIR, query=q_arg, kind=k_arg, limit=lim_i, base_url=f"http://127.0.0.1:{PORT}"
                ))

            if path == "/api/mech/diagnose":
                import setup_ansys_plugins as _sap
                import solve_monitor as _sm
                d = _sap.diagnose_mechanical(ROOT, APP_DIR)
                d["live_instances"] = _sm.list_solve_instances(IPC_DIR)
                return self._json(d)

            if path == "/api/ai/relay/status":
                import ai_relay as _ar
                return self._json(_ar.get_agents_status(IPC_DIR))

            if path == "/api/ai/relay/inbox":
                import ai_relay as _ar
                ag = (qs.get("agent") or ["all"])[0]
                st = (qs.get("status") or ["pending_relay"])[0]
                return self._json(_ar.list_inbox(IPC_DIR, agent=ag, status=st))

            if path == "/api/ai/relay/poll":
                import ai_relay as _ar
                mid = (qs.get("id") or [""])[0].strip() or None
                return self._json(_ar.poll_message(IPC_DIR, msg_id=mid))

            if path == "/api/ai/status":
                import scdm_memory as _sm
                cfg = _sm._load_llm_cfg(APP_DIR)
                u = (cfg.get("base_url") or "").lower()
                is_local = ("127.0.0.1" in u or "localhost" in u)
                has_llm = bool((cfg.get("api_key") or "").strip() or is_local)
                return self._json({
                    "ok": True,
                    "has_llm": has_llm,
                    "model": cfg.get("model") or "deepseek-chat",
                    "base_url": cfg.get("base_url") or "",
                })

            if path == "/api/ai/bridge_info":
                import ai_gateway as _ag
                host = self.headers.get("Host") or f"{HOST}:{PORT}"
                cfg = load_config()
                llm = dict(cfg.get("llm") or {})
                has_key = bool((llm.get("api_key") or "").strip())
                safe_llm = {
                    "base_url": llm.get("base_url") or "https://api.deepseek.com/v1",
                    "model": llm.get("model") or "deepseek-chat",
                    "has_key": has_key,
                    "api_key_masked": (llm["api_key"][:4] + "****" + llm["api_key"][-4:]) if has_key and len(llm["api_key"]) >= 10 else ("已配置" if has_key else ""),
                }
                info = _ag.build_integration_snippets(f"http://{host}", ROOT, sys.executable)
                info.update({
                    "ok": True,
                    "providers": _ag.LLM_PROVIDERS,
                    "llm": safe_llm,
                    "tools": _ag.TOOLS,
                })
                return self._json(info)

            if path == "/api/update/check":
                import updater as _upd
                force = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
                cfg = load_config()
                return self._json(_upd.check_for_update(APP_DIR, updater_cfg=cfg.get("updater") or {}, force=force))

            if path == "/api/update/status":
                import updater as _upd
                return self._json({"ok": True, **_upd.get_update_status()})

            if path == "/api/viewer3d/parked":
                p = _read_json(os.path.join(IPC_DIR, "viewer3d_parked.json"))
                if not (isinstance(p, dict) and isinstance(p.get("items"), dict)):
                    p = {"rev": 0, "items": {}, "last_note": ""}
                return self._json({"ok": True, "rev": int(p.get("rev") or 0), "items": p.get("items") or {}, "last_note": p.get("last_note") or ""})

            if path == "/api/viewer3d/bin":
                src = (qs.get("source") or ["mech"])[0].strip().lower()
                fp = os.path.join(IPC_DIR, "scdm_3d_latest.bin" if src == "scdm" else "mech_3d_latest.bin")
                if not (os.path.isfile(fp) and os.path.getsize(fp) > 128):
                    return self._json({"ok": False, "error": "3D 缓存文件不存在"}, 404)
                with open(fp, "rb") as f:
                    raw_bin = f.read()
                return self._send(200, raw_bin, "application/octet-stream")

            if path == "/api/mech/mesh3d":
                force = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
                if not bridge_alive():
                    return self._json({"ok": False, "error": "Mechanical 桥接代理未运行"}, 503)
                out_bin = os.path.join(IPC_DIR, "mech_3d_latest.bin")
                need_gen = force or (not os.path.isfile(out_bin)) or ((time.time() - os.path.getmtime(out_bin)) > 300.0)
                if need_gen:
                    r3d = call_bridge("export_mech_3d", {"out_path": out_bin}, timeout=120)
                    if not (r3d and r3d.get("ok")) or not os.path.isfile(out_bin):
                        return self._json({"ok": False, "error": (r3d or {}).get("error") or "导出 Mechanical 3D 网格失败"}, 500)
                with open(out_bin, "rb") as f:
                    raw_bin = f.read()
                return self._send(200, raw_bin, "application/octet-stream")

            if path == "/api/ping":
                _exp = _expected_agent_version()
                return self._json({"ok": True, "bridge": bridge_alive(),
                                   "pid": os.getpid(), "time": time.strftime("%H:%M:%S"),
                                   "version": _exp or APP_VERSION,
                                   "expected_agent_version": _exp,
                                   "mode": current_mode()})

            if path == "/api/mode":
                return self._json({"ok": True, "mode": current_mode()})

            if path == "/api/named_selections":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                res = call_bridge("list_named_selections", {}, timeout=60)
                if res.get("ok"):
                    cfg = load_config()
                    saved_sz = cfg.get("ns_sizes") or {}
                    saved_inf = cfg.get("ns_inflations") or {}
                    saved_inf_d = cfg.get("ns_inf_details") or {}
                    saved_curv = cfg.get("ns_curvatures") or {}
                    for it in (res.get("items") or []):
                        nm = it.get("name")
                        if it.get("size_mm") is None and nm in saved_sz:
                            it["saved_size_mm"] = saved_sz[nm]
                        if not it.get("inflation_layers") and nm in saved_inf:
                            it["saved_inflation_layers"] = saved_inf[nm]
                        if nm in saved_inf_d and isinstance(saved_inf_d[nm], dict):
                            if saved_inf_d[nm].get("option") is not None:
                                it["saved_inflation_option"] = int(saved_inf_d[nm]["option"])
                            if saved_inf_d[nm].get("first_layer_mm") is not None:
                                it["saved_first_layer_mm"] = float(saved_inf_d[nm]["first_layer_mm"])
                            if saved_inf_d[nm].get("growth_rate") is not None:
                                it["saved_growth_rate"] = float(saved_inf_d[nm]["growth_rate"])
                        if nm in saved_curv and isinstance(saved_curv[nm], dict):
                            it["saved_capture_curvature"] = bool(saved_curv[nm].get("enabled"))
                            if saved_curv[nm].get("angle") is not None:
                                it["saved_curvature_angle"] = saved_curv[nm].get("angle")
                            if saved_curv[nm].get("min_mm") is not None:
                                it["saved_curvature_min"] = saved_curv[nm].get("min_mm")
                return self._json(res)

            if path == "/api/mech_addin/status":
                return self._json(_mech_addin_status())

            if path == "/api/job":
                jid = (qs.get("id") or [""])[0].strip()
                if not jid:
                    with _JOBS_LOCK:
                        items = [
                            {k: v for k, v in j.items() if k != "result"}
                            for j in sorted(_JOBS.values(),
                                            key=lambda x: x.get("created_at", 0),
                                            reverse=True)[:20]
                        ]
                    return self._json({"ok": True, "jobs": items})
                with _JOBS_LOCK:
                    job = _JOBS.get(jid)
                    snap = dict(job) if job else None
                if not snap:
                    return self._json({"ok": False, "error": "任务不存在或已清理"}, 404)
                snap["ok"] = True
                snap["progress"] = _read_json(PROGRESS_PATH) or {}
                return self._json(snap)

            if path == "/api/auto_scan":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                lb = call_bridge("list_bodies", timeout=300)
                if not lb.get("ok"):
                    return self._json({"ok": False, "error": lb.get("error")})
                r = _recognize_bodies(lb.get("bodies") or [])
                r["groups"] = merge_custom_groups(r.get("groups") or {})
                r["group_count"] = len(r["groups"])
                r["mode"] = current_mode()
                r["materials"] = lb.get("materials") or []
                r["body_materials"] = {
                    b["name"]: (b.get("material") or "")
                    for b in (lb.get("bodies") or [])
                    if b.get("name") and not b.get("suppressed")
                }
                return self._json(r)

            if path == "/api/materials":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                return self._json(call_bridge("list_materials", timeout=30))

            if path == "/api/material_library":
                lib = load_material_library()
                mech_mats = []
                if bridge_alive():
                    try:
                        mr = call_bridge("list_materials", timeout=20)
                        if mr.get("ok"):
                            mech_mats = mr.get("materials") or []
                    except Exception:
                        pass
                return self._json({"ok": True, "library": lib, "mech_materials": mech_mats})

            if path == "/api/zones":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                return self._json(zones_preview())

            if path == "/api/scan":
                q = self.path.split("?", 1)[-1]
                prof_name = None
                for kv in q.split("&"):
                    if kv.startswith("profile="):
                        from urllib.parse import unquote
                        prof_name = unquote(kv[8:])
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                return self._json(scan_model(prof_name))

            if path == "/api/experience":
                sys.path.insert(0, APP_DIR)
                import experience
                return self._json({"ok": True, "stats": experience.stats(),
                                   "recent": (experience._load().get("cases") or [])[-12:]})

            if path == "/api/advice":
                sys.path.insert(0, APP_DIR)
                import experience
                q = self.path.split("?", 1)[-1]
                body_name = None
                for kv in q.split("&"):
                    if kv.startswith("body="):
                        from urllib.parse import unquote
                        body_name = unquote(kv[5:])
                feats = _bodies_features()
                info = feats.get(body_name) or {}
                if not info.get("features"):
                    return self._json({"ok": False, "error": "找不到该体的几何信息"})
                adv = experience.advise(info["features"])
                return self._json({"ok": True, "body": body_name,
                                   "group": info.get("group"),
                                   "advice": adv})

            if path == "/api/instances":
                return self._json(instances_list())

            if path == "/api/agents":
                return self._json({"ok": True, "agents": agents_list(),
                                   "target": target_pid()})

            if path == "/api/project":
                return self._json(project_file(force=self.path.endswith("?force=1")))

            if path == "/api/status":

                _busy = _mech_busy()
                if _busy:
                    return self._json({"ok": False, "busy": True,
                                       "step": _busy,
                                       "error": "Mechanical 正在忙：%s，稍后自动重试" % _busy})
                if not bridge_alive():
                    return self._json({"ok": False, "bridge_offline": True,
                                       "error": "桥接代理未运行。请在 Mechanical 里运行 bridge_agent.py"})
                _tp_s = target_pid()
                _want_fresh = (qs.get("fresh") or ["0"])[0] in ("1", "true", "yes")
                if _want_fresh:
                    _CACHE.pop(("status", _tp_s), None)
                    _st = call_bridge("status", timeout=60)
                    if isinstance(_st, dict) and _st.get("ok"):
                        _CACHE[("status", _tp_s)] = (time.time(), _st)
                else:
                    _st = cache_get(("status", _tp_s), 30,
                                    lambda: call_bridge("status", timeout=180))
                try:
                    _remember_failed(_st)      # status_remember
                except Exception:
                    pass
                return self._json(_st)

            if path == "/api/categories":

                _busy = _mech_busy()
                if _busy:
                    return self._json({"ok": False, "busy": True,
                                       "step": _busy,
                                       "error": "Mechanical 正在忙：%s，稍后自动重试" % _busy})
                if not bridge_alive():
                    return self._json({"ok": False, "bridge_offline": True,
                                       "error": "桥接代理未运行（bridge_agent.py）"})
                
                # ⓿ 优先用几何识别结果（与扫描分组一致）—— 60 秒缓存
                _tp_c = target_pid()
                _rec = cache_get(("categories", _tp_c), 60,
                                 lambda: categories_from_recognition(fast=True))
                if _rec.get("loading"):
                    return self._json(_rec)
                # 灯色每次按「控制项校验」实时套用（校验结果自身有 30 秒缓存）
                try:
                    if _rec.get("categories"):
                        _lights_from_controls(_rec["categories"])
                except Exception:
                    pass
                if _rec.get("ok"):
                    try:
                        _tp0 = target_pid()
                        _pn0, _pp0 = _project_of_pid(_tp0)
                        _rec["pid"] = _tp0
                        _rec["project"] = _pn0
                    except Exception:
                        pass
                    return self._json(_rec)

                # ⓿b 退化：按体名前缀分组
                _pref = categories_by_prefix()
                if _pref.get("ok") and (_pref.get("categories") or []):
                    return self._json(_pref)
                
                # ① 优先用 Geometry 分组作为类别来源
                _gg = call_bridge("geom_groups", timeout=180)
                if _gg.get("ok") and (_gg.get("groups") or []):
                    _cfg = load_config()
                    _sz = _cfg.get("sizes") or {}
                    _md = _cfg.get("methods") or {}
                    _thin = _cfg.get("thin_cats") or []
                    _hole = _cfg.get("hole_cats") or []
                    _lock = _cfg.get("locked_cats") or []
                    _sw = _cfg.get("sweep_ok") or []
                    _cats = []
                    for _g in (_gg.get("groups") or []):
                        _n = _g.get("name")
                        _bs = _g.get("bodies") or []
                        _cats.append({"name": _n, "bodies": len(_bs),
                                      "body_names": _bs[:400],
                                      "size_mm": _sz.get(_n),
                                      "method": _md.get(_n) or ("Sweep" if (_n in _thin or _n in _sw) else "Automatic"),
                                      "is_thin_cat": _n in _thin,
                                      "is_hole_cat": _n in _hole,
                                      "is_locked": _n in _lock,
                                      "is_sweep_ok": _n in _sw,
                                      "source": "geometry"})
                    _un = _gg.get("ungrouped") or []
                    if _un:
                        _cats.append({"name": "未分组", "bodies": len(_un),
                                      "body_names": _un[:400],
                                      "size_mm": _sz.get("未分组"),
                                      "method": _md.get("未分组") or "Automatic",
                                      "is_thin_cat": False, "is_hole_cat": False,
                                      "is_locked": False, "is_sweep_ok": False,
                                      "source": "geometry"})
                    # 合并 Mesh 里的控制项类别（Geometry 分组丢失时也能读全）
                    try:
                        _sc = call_bridge("scan_categories", timeout=90)
                        _have = set(c["name"] for c in _cats)
                        for _c in (_sc.get("categories") or []):
                            _n2 = _c.get("name")
                            if not _n2 or _n2 in _have or _n2 == "未覆盖":
                                continue
                            _cats.append({"name": _n2, "bodies": _c.get("bodies") or 0,
                                          "body_names": _c.get("body_names") or [],
                                          "size_mm": _c.get("size_mm"),
                                          "method": _c.get("method") or "Automatic",
                                          "is_thin_cat": _n2 in _thin,
                                          "is_hole_cat": _n2 in _hole,
                                          "is_locked": _n2 in _lock,
                                          "is_sweep_ok": _n2 in _sw,
                                          "source": "mesh"})
                            _have.add(_n2)
                    except Exception:
                        pass
                    # 推荐尺寸：按各组体的"中位壁厚 × 2.5"给建议
                    try:
                        _feats = _bodies_features()
                        for _c in _cats:
                            _ws = []
                            for _bn in (_c.get("body_names") or []):
                                _fi = _feats.get(_bn) or {}
                                _w = (_fi.get("features") or {}).get("wall")
                                if _w:
                                    _ws.append(_w)
                            if _ws:
                                _ws.sort()
                                _med = _ws[len(_ws) // 2]
                                _c["size_recommended"] = max(2.0, min(40.0, round(_med * 2.5, 1)))
                                _c["size_basis"] = "2.5×壁厚（中位 %.2f mm）" % _med
                    except Exception:
                        pass
                    
                    _METHODS = ["Automatic", "Tetrahedrons", "HexDominant",
                                "Sweep", "MultiZone", "CutCell"]
                    # 状态灯：红灯=未设尺寸；黄灯=有尺寸但未建控制项；绿灯=已建控制项
                    try:
                        _mesh_names = set(c["name"] for c in _cats if c.get("source") == "mesh")
                        for _c in _cats:
                            _szv = _c.get("size_mm")
                            if _szv is None:
                                _c["light"] = "red"
                                _c["light_reason"] = "未设尺寸（跟随全局 %g mm）" % (_sz.get("ElementSize") or 40)
                            elif _c.get("source") == "mesh" or _c["name"] in _mesh_names:
                                _c["light"] = "green"
                                _c["light_reason"] = "已建控制项：%g mm" % _szv
                            else:
                                _c["light"] = "yellow"
                                _c["light_reason"] = "已设 %g mm，尚未应用到 Mesh（点「应用设置与尺寸」）" % _szv
                    except Exception:
                        pass
                    _cats.sort(key=lambda c: -c["bodies"])
                    return self._json({"ok": True, "categories": _cats,
                                       "total_bodies": _gg.get("total") or 0,
                                       "methods_available": _METHODS, "source": "geometry",
                                       "hole_cats": _hole, "locked_cats": _lock,
                                       "sweep_ok": _sw, "suggestion": None})
                res = call_bridge("scan_categories", timeout=90)
                if not res.get("ok"):
                    return self._json(res)
                cfg = load_config()
                sizes = cfg.get("sizes") or {}
                methods = cfg.get("methods") or {}
                for item in (res.get("categories") or []):
                    cat = item.get("name")
                    base = item.get("base") or cat
                    if item.get("size_mm") is None:
                        # 模型里没有尺寸控制：先用配置（含按基础类别继承），再用建议值
                        val = sizes.get(cat)
                        if val is None:
                            val = sizes.get(base)
                        if val is None:
                            val = item.get("size_suggested")
                        item["size_mm"] = val
                        item["size_is_default"] = True
                    elif cat not in sizes:
                        sizes[cat] = item["size_mm"]
                    if item.get("method") in (None, "", "Automatic"):
                        item["method"] = (methods.get(cat)
                                          or methods.get(base) or "Automatic")
                cfg["sizes"] = sizes
                # 手动标记为薄板的类别：覆盖自动判定
                thin_cats = cfg.get("thin_cats") or []
                for item in (res.get("categories") or []):
                    if item.get("name") in thin_cats:
                        item["is_thin_cat"] = True
                        item["thin"] = max(int(item.get("thin") or 0),
                                           int(item.get("bodies") or 1))
                        item["thin_manual"] = True
                    else:
                        item["thin_manual"] = False
                res["thin_cats"] = thin_cats
                sweep_ok = cfg.get("sweep_ok") or []
                hole_cats = cfg.get("hole_cats") or []
                for item in (res.get("categories") or []):
                    item["is_sweep_ok"] = item.get("name") in sweep_ok
                    item["is_hole_cat"] = item.get("name") in hole_cats
                res["sweep_ok"] = sweep_ok
                res["hole_cats"] = hole_cats
                locked = cfg.get("locked_cats") or []
                for item in (res.get("categories") or []):
                    item["is_locked"] = item.get("name") in locked
                res["locked_cats"] = locked
                save_config(cfg)
                res["methods_available"] = ["Automatic", "Tetrahedrons", "HexDominant",
                                            "Sweep", "MultiZone", "CutCell"]
                # 尺寸推荐（按几何特征 + 单元预算）
                try:
                    sys.path.insert(0, APP_DIR)
                    import sizing_advisor
                    cats = res.get("categories") or []
                    sug = sizing_advisor.recommend(
                        cats, cfg,
                        budget_elements=cfg.get("budget_elements"),
                        current_elements=res.get("elements") or 0)
                    rec = {it["name"]: it for it in sug.get("items") or []}
                    for item in cats:
                        r = rec.get(item.get("name"))
                        if r:
                            item["size_recommended"] = r["size_budget"]
                            item["size_feature"] = r["size"]
                            item["size_basis"] = r["basis"]
                    # 按结构角色调整推荐尺寸（框架放大、角件细化…），并按全局上下限收敛
                    _s = cfg.get("settings") or {}
                    _cap = float(_s.get("ElementSize") or 40.0)
                    _floor = float(_s.get("MinimumSize") or 2.0)
                    for item in cats:
                        for key in ("size_recommended", "size_feature"):
                            v = item.get(key)
                            if not v:
                                continue
                            v = apply_size_factor(item.get("name"), v)
                            item[key] = round(max(_floor, min(_cap, v)), 1)
                    res["suggestion"] = {
                        "k": sug.get("k"), "scale": sug.get("scale"),
                        "budget_elements": sug.get("budget_elements"),
                        "est_elements": sug.get("est_elements"),
                        "est_feature": sug.get("est_feature"),
                        "current_elements": sug.get("current_elements"),
                        "floor": sug.get("floor"), "cap": sug.get("cap"),
                        "over_budget": sug.get("over_budget"),
                        "note": sug.get("note"),
                    }
                    # 状态灯
                    for item in cats:
                        light, reason = compute_light(item, cfg)
                        item["light"] = light
                        item["light_reason"] = reason
                    res["summary_lights"] = {
                        "green": len([c for c in cats if c.get("light") == "green"]),
                        "yellow": len([c for c in cats if c.get("light") == "yellow"]),
                        "red": len([c for c in cats if c.get("light") == "red"]),
                    }
                except Exception:
                    res["suggestion_error"] = traceback.format_exc()[-800:]
                return self._json(res)

            if path == "/api/params":
                if not bridge_alive():
                    return self._json({"ok": False, "bridge_offline": True,
                                       "error": "桥接代理未运行（bridge_agent.py）"})
                cat = (qs.get("category") or [""])[0]
                cname = (qs.get("control_name") or [""])[0]
                method = (qs.get("method") or [""])[0]
                res = call_bridge("get_params",
                                  {"category": cat, "control_name": cname,
                                   "method": method}, timeout=60)
                if res.get("ok"):
                    cfg = load_config()
                    saved = ((cfg.get("advanced") or {}).get(cat) or {})
                    for p in res.get("params") or []:
                        p["saved"] = saved.get(p["api"])
                return self._json(res)

            if path == "/api/memory":
                sys.path.insert(0, APP_DIR)
                import model_memory
                _cfg = load_config()
                _act = _cfg.get("active_memory")
                _items = model_memory.list_profiles()
                for _it in _items:
                    _it["active"] = (_it.get("name") == _act)
                return self._json({"ok": True, "items": _items,
                                   "active": _act})

            if path == "/api/risk":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                bodies = call_bridge("list_bodies", timeout=120)
                if not bodies.get("ok"):
                    return self._json({"ok": False, "error": bodies.get("error")})
                plan = call_bridge("read_plan", timeout=120)
                sys.path.insert(0, APP_DIR)
                import mesh_risk
                cfg = load_config()
                gsize = float((cfg.get("settings") or {}).get("ElementSize") or 40.0)

                # 用"用户控制项"给每个体打组名 + 该组的当前尺寸
                grp_of, size_of = {}, {}
                for c in ((plan.get("controls") if plan.get("ok") else None) or []):
                    nm = c.get("name") or ""
                    if nm.startswith("SIZE_FIX_") or nm.startswith("METHOD_"):
                        continue
                    # 去掉 SIZE_ 等前缀，与类别表保持一致
                    g = nm
                    for pre in ("SIZE_", "SWEEP_", "SHELL_"):
                        if g.startswith(pre):
                            g = g[len(pre):]
                            break
                    for b in (c.get("bodies") or []):
                        grp_of.setdefault(b, g)
                    if c.get("size_mm") and g not in size_of:
                        size_of[g] = c.get("size_mm")

                bl = bodies.get("bodies") or []
                for b in bl:
                    b["group"] = grp_of.get(b.get("name")) or u"未分组"
                res = mesh_risk.assess(bl, gsize)
                res["categories"] = mesh_risk.assess_categories(
                    [dict(b, category=b["group"]) for b in bl], size_of, gsize)
                # 每个类别里"尺寸修不了"的体（极薄壁长梁）
                bad_method = []
                for x in res["items"]:
                    if x["level"] == "high" and x["size"] is None:
                        bad_method.append({"name": x["name"],
                                           "group": grp_of.get(x["name"]),
                                           "wall": x["wall"], "aspect": x["aspect"]})
                res["bad_method"] = bad_method
                res["ok"] = True
                res["global_size"] = gsize
                return self._json(res)

            if path == "/api/body_counts":

                _busy = _mech_busy()
                if _busy:
                    return self._json({"ok": False, "busy": True,
                                       "step": _busy,
                                       "error": "Mechanical 正在忙：%s，稍后自动重试" % _busy})
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                _tp_b = target_pid()
                return self._json(cache_get(("body_counts", _tp_b), 90,
                                            lambda: call_bridge("body_counts",
                                                                timeout=180)))

            if path == "/api/diagnose":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                return self._json(call_bridge("diagnose", timeout=120))

            if path == "/report":
                return self._report_page()

            if path == "/api/mesh_analyze":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                return self._json(analyze_mesh_messages())

            if path == "/api/failed":
                if not bridge_alive():
                    return self._json({"ok": False, "bridge_offline": True,
                                       "error": "桥接代理未运行（bridge_agent.py）"})
                return self._json(call_bridge("failed_detail", timeout=60))

            if path == "/api/errorlog":
                path_file = _errlog_path()
                text = u""
                if os.path.isfile(path_file):
                    try:
                        with open(path_file, "r", encoding="utf-8") as f:
                            text = f.read()
                    except Exception:
                        pass
                entries = [ln[2:].strip() for ln in text.splitlines() if ln.startswith("- ")]
                return self._json({"ok": True, "file": os.path.basename(path_file),
                                   "count": len(entries), "entries": entries[-60:],
                                   "text": text[-8000:]})

            if path == "/api/progress":
                prog = _repair_ipy_mojibake(_read_json(PROGRESS_PATH) or {})
                prog["cancelled"] = os.path.isfile(CANCEL_PATH)
                prog["ok"] = True
                return self._json(prog)

            if path == "/api/ovr/migrate":
                return self._json(migrate_overrides_per_model())

            if path == "/api/debug/thin":
                _cat = ""
                try:
                    _qs = self.path.split("?", 1)[1] if "?" in self.path else ""
                    for _kv in _qs.split("&"):
                        if _kv.startswith("cat="):
                            _cat = unquote(_kv[4:].replace("+", " "))
                except Exception:
                    _cat = ""
                return self._json(debug_thin_detail(_cat))

            if path == "/api/debug/ctrl":
                _out = {"cache": {str(k): (v[0], len(v[1])) for k, v in _CTRL_CACHE.items()},
                        "busy": dict(_CTRL_BUSY)}
                try:
                    _rp = call_bridge("read_plan", timeout=120)
                    _out["plan_ok"] = _rp.get("ok")
                    _out["plan_n"] = len(_rp.get("controls") or [])
                    _out["plan_err"] = (_rp.get("error") or "")[:120]
                except Exception as _e:
                    _out["plan_err"] = str(_e)[:120]
                try:
                    _cn, _age = ctrl_names_cached()
                    _out["cached_n"] = None if _cn is None else len(_cn)
                    _out["cached_age"] = _age
                except Exception as _e:
                    _out["cached_err"] = str(_e)[:120]
                return self._json(_out)

            if path == "/api/controls_validate":
                return self._json(_ctrl_validation())

            if path == "/api/premesh":
                return self._json(premesh_check())

            if path == "/api/scdm/live/status":
                return self._json(scdm_live_status())

            if path == "/api/scdm/last_scan":
                d = _read_json(SCDM_RESULT)
                if d and d.get("ok") and d.get("parts"):
                    return self._json(d)
                return self._json({"ok": False, "empty": True})

            if path == "/api/scdm/process/last":
                d = _read_json(SCDM_PROC_RES)
                if d and d.get("ok") and d.get("issues"):
                    return self._json(d)
                return self._json({"ok": False, "empty": True})

            if path == "/api/scdm/groups/mesh":
                if os.path.isfile(SCDM_GROUPS_BIN):
                    try:
                        with open(SCDM_GROUPS_BIN, "rb") as _f:
                            raw = _f.read()
                        return self._send(200, raw, "application/octet-stream")
                    except Exception as _e:
                        return self._json({"ok": False, "error": "读取面级网格失败: %s" % str(_e)})
                return self._json({"ok": False, "empty": True, "error": "尚未加载面级 3D 网格"})

            if path == "/api/scdm/memory":
                import scdm_memory as _sm
                mem = _sm.load_memory(APP_DIR)
                has_llm = bool(_sm._load_llm_cfg(APP_DIR).get("api_key"))
                return self._json({"ok": True, "memory": mem, "has_llm": has_llm})

            if path == "/api/fluent/config":
                import fluent_setup as _fs
                cfg = _fs.load_fluent_config(APP_DIR)
                prev = _fs.preview_fluent_files(ROOT, cfg)
                return self._json({
                    "ok": True,
                    "config": cfg,
                    "preview": prev,
                    "metrics": prev.get("metrics") or {},
                    "presets": _fs.list_presets(APP_DIR),
                    "env": _fs.detect_fluent_env(),
                    "bridge": _fs.fluent_bridge_status(APP_DIR),
                    "mech_bridge": bridge_alive(),
                    "version": APP_VERSION,
                })

            if path == "/api/fluent/bridge/status":
                import fluent_setup as _fs
                return self._json({
                    "ok": True,
                    "bridge": _fs.fluent_bridge_status(APP_DIR),
                    "env": _fs.detect_fluent_env(),
                })

            if path == "/api/fluent/download":
                import fluent_setup as _fs
                kind = ((qs.get("kind") or ["jou"])[0] or "jou").strip().lower()
                cfg = _fs.load_fluent_config(APP_DIR)
                res = _fs.write_fluent_files(ROOT, cfg)
                fpath = res["scm_path"] if kind == "scm" else res["jou_path"]
                text = res["scm_text"] if kind == "scm" else res["jou_text"]
                fname = os.path.basename(fpath)
                data = text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/scdm/mesh_feedback":
                import scdm_feedback as _fb
                return self._json(_fb.list_feedback(APP_DIR))

            if path == "/api/scdm/live/selection":
                _tpid = int((qs.get("target_pid") or [0])[0] or 0)
                if not _tpid:
                    _tpid = int(scdm_live_status().get("pid") or 0)
                r = scdm_live_cmd("get_selection", {}, timeout=6.0, target_pid=_tpid)
                if isinstance(r, dict):
                    r["pid"] = _tpid
                return self._json(r)

            if path == "/api/scdm/models":
                return self._json({"ok": True, "models": scdm_models(),
                                   "exe": scdm_exe()})

            if path == "/api/scdm/status":
                return self._json(dict(scdm_state(), connect_cmd=SCDM_CONNECT_CMD))

            if path == "/api/model_key":
                try:
                    _k = _model_key()
                    return self._json({"ok": True, "key": _k,
                                       "path": _ovr_path(_k),
                                       "exists": os.path.isfile(_ovr_path(_k))})
                except Exception as e:
                    return self._json({"ok": False, "error": str(e)[:80]})

            if path == "/api/kb":
                return self._json(kb_list())

            if path == "/api/favorites":
                return self._json({"ok": True, "items": favorites_list()})

            if path == "/api/tank_quality":
                st = {}
                if bridge_alive():
                    try:
                        _tp_q = target_pid()
                        st = cache_get(("status", _tp_q), 60,
                                       lambda: call_bridge("status", timeout=20))
                    except Exception:
                        st = {}
                return self._json(_evaluate_tank_quality(st))

            if path == "/api/config":
                return self._json({"ok": True, "config": load_config()})

            if path == "/api/reports":
                items = []
                if os.path.isdir(REPORTS_DIR):
                    for fn in sorted(os.listdir(REPORTS_DIR), reverse=True):
                        if fn.endswith(".md"):
                            full = os.path.join(REPORTS_DIR, fn)
                            items.append({"name": fn, "size": os.path.getsize(full),
                                          "mtime": time.strftime(
                                              "%Y-%m-%d %H:%M:%S",
                                              time.localtime(os.path.getmtime(full)))})
                return self._json({"ok": True, "reports": items[:60]})

            if path == "/api/report":
                name = (qs.get("name") or [""])[0]
                full = os.path.join(REPORTS_DIR, os.path.basename(name))
                if not os.path.isfile(full):
                    return self._json({"ok": False, "error": "报告不存在"}, 404)
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    return self._json({"ok": True, "name": name, "text": f.read()})

            return self._json({"ok": False, "error": "not found: " + path}, 404)
        except Exception:
            return self._json({"ok": False, "error": traceback.format_exc()}, 500)


    # 质量指标的判定标准与建议（ANSYS 常用工程经验值）
    QUALITY_RULES = [
        (u"Element Quality", u"单元质量", u"越高越好", 0.20, 0.50, u"lower",
         u"低于 0.2 的单元属畸变，需局部加密、改扫掠或修几何"),
        (u"Aspect Ratio", u"长宽比", u"越低越好", 10.0, 20.0, u"upper",
         u"大于 10 偏细长、大于 20 很差；优先放宽局部尺寸或改扫掠"),
        (u"Jacobian Ratio (MAPDL)", u"雅可比比", u"越接近 1 越好", 10.0, 20.0, u"upper",
         u"过大说明单元扭曲，检查尖角/薄壁处"),
        (u"Jacobian Ratio (Gauss Points)", u"雅可比比(高斯点)", u"越接近 1 越好",
         10.0, 20.0, u"upper", u"同上，高斯点版本更敏感"),
        (u"Jacobian Ratio (Corner Nodes)", u"雅可比比(角节点)", u"越接近 1 越好",
         0.30, 0.10, u"lower", u"过低说明角部单元畸形"),
        (u"Skewness", u"偏斜度", u"越低越好", 0.80, 0.95, u"upper",
         u"大于 0.8 偏差、大于 0.95 不可接受；该区域需加密"),
        (u"Orthogonal Quality", u"正交性", u"越高越好", 0.10, 0.01, u"lower",
         u"低于 0.01 不可接受；需局部细化、检查膨胀层或修整尖角几何"),
        (u"Warping Factor", u"翘曲因子", u"越低越好", 0.05, 0.10, u"upper",
         u"薄板常见；建议用扫掠生成规整单元"),
        (u"Maximum Corner Angle", u"最大角", u"四面体理想 60~120°", 165.0, 175.0, u"upper",
         u"接近 180° 是扁平单元，需重划该处"),
        (u"Parallel Deviation", u"平行偏差", u"越低越好", 60.0, 90.0, u"upper",
         u"过大说明对面边不平行，薄壁扫掠尤其要关注"),
    ]

    def _fmt_num(self, v):
        try:
            f = float(v)
            if abs(f) < 1e-3 and f != 0:
                return "%.2e" % f
            if f >= 1000:
                return "%.1f" % f
            return "%.4g" % f
        except Exception:
            return "-"

    def _judge(self, rule, val):
        """返回 (等级, 说明)"""
        try:
            f = float(val)
        except Exception:
            return "muted", u"未取到"
        _, _, _, good, bad, direction, _adv = rule
        if direction == "upper":
            if f <= good:
                return "good", u"合格"
            if f <= bad:
                return "warn", u"偏高"
            return "bad", u"超限"
        else:
            if f >= good:
                return "good", u"合格"
            if f >= bad:
                return "warn", u"偏低"
            return "bad", u"超限"

    def _report_page(self):
        if not bridge_alive():
            return self._html_page(
                "<h1>网格质量报告</h1><p class='alert'>未连接到 Mechanical。"
                "请先在 Mechanical 里点 <b>MeshKit_Check</b> 启动桥接，再刷新本页。</p>")
        try:
            st = call_bridge("status", timeout=20)
            q = {"metrics": list(_quality_items(st).values())}
            if not q["metrics"]:
                q["metrics"] = []
                q["empty"] = True
            qb = _QBODY.get("data") if _QBODY.get("els") == els_of(st) else None
            try:
                hq = hole_quality(st)
            except Exception:
                hq = {"error": "圆孔质量分析失败"}
            counts = call_bridge("body_counts", timeout=25)
            diag = call_bridge("diagnose", timeout=25)
        except Exception as exc:
            return self._html_page("<h1>报告生成失败</h1><p>%s</p>" % exc)

        def fmt(n):
            try:
                return "{:,}".format(int(n))
            except Exception:
                return str(n)

        metrics = {m.get("name"): m for m in (q.get("metrics") or [])}
        parts = []
        parts.append(u"<h1>网格质量报告</h1>")
        parts.append(u"<div class='meta'>%s ｜ 网格状态 <b>%s</b> ｜ "
                     u"规模：单元 %s / 节点 %s ｜ 失败体 %d</div>"
                     % (time.strftime("%Y-%m-%d %H:%M:%S"),
                        st.get("mesh_state") or "-",
                        fmt(q.get("elements") or st.get("elements")),
                        fmt(q.get("nodes") or st.get("nodes")),
                        len(st.get("failed_bodies") or [])))

        # ================= 一、质量结论 =================
        rows, worst = [], []
        for rule in self.QUALITY_RULES:
            nm = rule[0]
            m = metrics.get(nm)
            if not m:
                continue
            vmin, vmax, vavg = m.get("min"), m.get("max"), m.get("avg")
            key_val = vmin if rule[5] == "lower" else vmax
            level, verdict = self._judge(rule, key_val)
            rows.append(
                u"<tr class='%s'><td><b>%s</b><div class='sub'>%s</div></td>"
                u"<td>%s</td><td>%s</td><td>%s</td>"
                u"<td><span class='tag %s'>%s</span></td>"
                u"<td class='tip'>%s</td></tr>"
                % (level, rule[1], nm, self._fmt_num(vmin), self._fmt_num(vavg),
                   self._fmt_num(vmax), level, verdict, rule[6]))
            if level == "bad":
                worst.append((rule[1], key_val, rule[6]))

        # ================= 单储罐专属：流体域网格质量验收标准 =================
        if current_mode() == "tank":
            tq = _evaluate_tank_quality(st, metrics)
            cls_map = {"pass": "ok", "fail": "alert", "pending": "muted", "not_meshed": "muted"}
            parts.append(u"<h2>零、储罐流体域网格质量验收（倾斜率 &lt; 0.97 ｜ 正交性 &gt; 0.01 ｜ 长宽比 &lt; 100）</h2>")
            parts.append(u"<p class='%s'>%s</p>" % (cls_map.get(tq["overall"], "muted"), tq["summary"]))
            parts.append(u"<table><tr><th>验收指标</th><th>验收标准</th><th>最小 (Min)</th>"
                         u"<th>平均 (Avg)</th><th>最大 (Max)</th><th>判定</th><th>整改建议</th></tr>")
            for it in tq["items"]:
                st_cls = it["status"] if it["status"] in ("good", "warn", "bad") else ""
                tag_cls = st_cls or "warn"
                parts.append(
                    u"<tr class='%s'><td><b>%s</b><div class='sub'>%s</div></td>"
                    u"<td><b>%s</b></td><td>%s</td><td>%s</td><td>%s</td>"
                    u"<td><span class='tag %s'>%s</span></td>"
                    u"<td class='tip'>%s</td></tr>"
                    % (st_cls, it["label"], it["metric"], it["rule_text"],
                       self._fmt_num(it["min"]), self._fmt_num(it["avg"]),
                       self._fmt_num(it["max"]), tag_cls, it["verdict"],
                       it["advice"] or u"—"))
            parts.append(u"</table>")
            parts.append(
                u"<button id='tqb' onclick='runTankQ()' style=\"padding:8px 16px;"
                u"font-size:14px;background:#0284c7;color:#fff;border:0;"
                u"border-radius:7px;cursor:pointer;margin-bottom:8px\">一键运行流体域三项质量验收</button>"
                u"<div id='tqbs' class='muted' style='margin-bottom:10px'></div>"
                u"<script>"
                u"async function runTankQ(){"
                u"  const b=document.getElementById('tqb'), s=document.getElementById('tqbs');"
                u"  b.disabled=true; s.textContent='正在依次计算 Skewness / Orthogonal Quality / Aspect Ratio…';"
                u"  try{"
                u"    const r=await fetch('/api/tank_quality',{method:'POST',"
                u"      headers:{'Content-Type':'application/json'},"
                u"      body:JSON.stringify({force:true})});"
                u"    let j=await r.json();"
                u"    if(j.need_confirm && confirm(j.message)){"
                u"      const r2=await fetch('/api/tank_quality',{method:'POST',"
                u"        headers:{'Content-Type':'application/json'},"
                u"        body:JSON.stringify({force:true,confirm:true})});"
                u"      j=await r2.json();"
                u"    }"
                u"    if(j.ok){ s.textContent='完成，正在刷新…'; location.reload(); }"
                u"    else { s.textContent='失败：'+(j.error||j.message||''); b.disabled=false; }"
                u"  }catch(e){ s.textContent='异常：'+e; b.disabled=false; }"
                u"}"
                u"</script>")

        # ================= 零、圆孔区域质量（全自动） =================
        if hq and current_mode() != "tank":
            parts.append(u"<h2>零、圆孔区域质量（全自动）</h2>")
            cats = hq.get("cats") or []
            if hq.get("error"):
                parts.append(u"<p class='muted'>%s</p>" % hq["error"])
            else:
                offs_h = hq.get("offenders") or []
                parts.append(u"<p class='meta'>分析范围：圆孔标签类别 <b>%s</b>　"
                             u"共 %d 体　不合格 %d 体</p>"
                             % (u"、".join(cats), hq.get("total") or 0, len(offs_h)))
                if offs_h:
                    parts.append(u"<table><tr><th>#</th><th>体</th><th>所属组</th>"
                                 u"<th>平均</th><th>最差</th><th>单元</th>"
                                 u"<th>判定</th><th>怎么改</th></tr>")
                    for i, o in enumerate(offs_h[:30], 1):
                        parts.append(
                            u"<tr class='%s'><td>%d</td><td>%s</td>"
                            u"<td class='sub'>%s</td><td>%s</td><td>%s</td>"
                            u"<td>%s</td><td><span class='tag %s'>%s</span></td>"
                            u"<td class='tip'>%s</td></tr>"
                            % (o.get("level"), i, o.get("name"),
                               groups_of.get(o.get("name"), u"-"),
                               self._fmt_num(o.get("avg")),
                               self._fmt_num(o.get("min")),
                               fmt(o.get("elements")), o.get("level"),
                               o.get("verdict"), hq.get("rule")))
                    parts.append(u"</table>")
                else:
                    parts.append(u"<p class='ok'>圆孔区域全部合格。</p>")

        # ================= 一、不合格体清单（当前指标） =================
        parts.append(u"<h2>一、不合格体清单（按体的真实网格质量）</h2>")
        groups_of = body_group_map()
        cur_metric = (qb or {}).get("current_metric") if isinstance(qb, dict) else None
        focus_n = (qb or {}).get("focus_count") if isinstance(qb, dict) else None
        one = (qb or {}).get("metric") if isinstance(qb, dict) else None
        if one and cur_metric:
            rule_dir = one.get("dir") or "avg_min"
            keyname = u"最差单元" if rule_dir.startswith("avg_min") else u"最大单元"
            offs = one.get("offenders") or []
            scope = (u"（只分析了风险最高的 %d 个区域）" % focus_n) if focus_n else ""
            parts.append(u"<p class='meta'>当前指标：<b>%s</b>　"
                         u"不合格 %d / %d 体（判定依据：该体平均值）%s</p>"
                         % (cur_metric, len(offs), one.get("total") or 0, scope))
            if offs:
                parts.append(u"<table><tr><th>#</th><th>体</th><th>所属组</th>"
                             u"<th>平均</th><th>最差</th><th>单元</th>"
                             u"<th>判定</th><th>怎么改</th></tr>")
                for i, o in enumerate(offs[:30], 1):
                    parts.append(
                        u"<tr class='%s'><td>%d</td><td>%s</td>"
                        u"<td class='sub'>%s</td><td>%s</td><td>%s</td>"
                        u"<td>%s</td><td><span class='tag %s'>%s</span></td>"
                        u"<td class='tip'>%s</td></tr>"
                        % (o.get("level"), i, o.get("name"),
                           groups_of.get(o.get("name"), u"-"),
                           self._fmt_num(o.get("avg")),
                           self._fmt_num(o.get("min") if rule_dir.startswith("avg_min")
                                         else o.get("max")),
                           fmt(o.get("elements")), o.get("level"),
                           o.get("verdict"), one.get("rule")))
                parts.append(u"</table>")
                if len(offs) > 30:
                    parts.append(u"<p class='muted'>还有 %d 个未列出（已按严重程度排序）。</p>"
                                 % (len(offs) - 30))
            else:
                parts.append(u"<p class='ok'>该指标下全部体合格。</p>")
            parts.append(u"<p class='muted'>要看其它指标：在 Mechanical 里 "
                         u"Mesh → Details → <b>Mesh Metric</b> 切换指标（这一步由 Mechanical "
                         u"自己计算），再回本页点「读取当前指标」。"
                         u"程序不会自动切换指标——那样会反复重算导致 Mechanical 内存溢出。</p>")
        else:
            parts.append(u"<p class='alert'>还没有质量数据。请先在 Mechanical 里把 "
                         u"Mesh → Details → <b>Mesh Metric</b> 选一个指标（如 Element Quality），"
                         u"等它算完，再点下面按钮读取。</p>")
        parts.append(u"<button id='qb' onclick='runQB()' style=\"padding:8px 16px;"
                     u"font-size:14px;background:#2563eb;color:#fff;border:0;"
                     u"border-radius:7px;cursor:pointer\">读取当前指标</button>"
                     u"<div id='qbs' class='muted' style='margin-top:8px'></div>"
                     u"<script>"
                     u"async function runQB(){"
                     u"  const b=document.getElementById('qb'), s=document.getElementById('qbs');"
                     u"  b.disabled=true; s.textContent='正在读取（纯读取，不会触发重算）…';"
                     u"  try{"
                     u"    const r=await fetch('/api/quality_bodies',{method:'POST',"
                     u"      headers:{'Content-Type':'application/json'},"
                     u"      body:JSON.stringify({force:true})});"
                     u"    let j=await r.json();"
                     u"    if(j.need_confirm){"
                     u"      if(confirm(j.message)){"
                     u"        const r2=await fetch('/api/quality_bodies',{method:'POST',"
                     u"          headers:{'Content-Type':'application/json'},"
                     u"          body:JSON.stringify({force:true,confirm:true})});"
                     u"        j=await r2.json();"
                     u"      } else { b.disabled=false; s.textContent='已取消'; return; }"
                     u"    }"
                     u"    if(j.ok){ s.textContent='完成，正在刷新…'; location.reload(); }"
                     u"    else { s.textContent='失败：'+(j.error||j.message||''); b.disabled=false; }"
                     u"  }catch(e){ s.textContent='异常：'+e; b.disabled=false; }"
                     u"}"
                     u"</script>")

        # ================= 二、全局指标汇总 =================
        parts.append(u"<h2>二、质量指标汇总（全模型）</h2>")
        if rows:
            parts.append(u"<table><tr><th>指标</th><th>最差</th><th>平均</th>"
                         u"<th>最好/最差端</th><th>判定</th><th>该怎么处理</th></tr>"
                         + u"".join(rows) + u"</table>")
        else:
            parts.append(u"<p class='muted'>未计算（点上面按钮即可，逐体清单会一并给出）。</p>")

        # ================= 三、问题位置 =================
        dbs = (diag.get("bodies") or []) if isinstance(diag, dict) else []
        parts.append(u"<h2>二、问题位置与处理方式</h2>")
        if dbs:
            parts.append(u"<table><tr><th>体</th><th>尺寸(mm)</th><th>形状</th>"
                         u"<th>原因</th><th>建议</th></tr>")
            for b in dbs[:30]:
                shape = u"%s 面 / %s 边" % (b.get("faces") or "-", b.get("edges") or "-")
                reg = u"规整" if b.get("regular") else u"不规则"
                parts.append(u"<tr class='bad'><td>%s</td><td>%s</td>"
                             u"<td class='sub'>%s · %s</td><td>%s</td>"
                             u"<td class='tip'>%s</td></tr>"
                             % (b.get("name"),
                                u"×".join(str(x) for x in (b.get("dims") or [])),
                                shape, reg, b.get("cause"), b.get("fix")))
            parts.append(u"</table>")
        else:
            # 没有失败体时，指出质量最可能差的地方（规模最大的薄壁件）
            rows2 = (counts.get("bodies") or [])[:8]
            if rows2:
                parts.append(u"<p>当前没有失败体。但从规模看，下列体单元最多、"
                             u"通常也是质量最差的区域，建议优先检查：</p>")
                parts.append(u"<table><tr><th>体</th><th>单元</th><th>建议</th></tr>")
                for r in rows2:
                    parts.append(u"<tr><td>%s</td><td>%s</td>"
                                 u"<td class='tip'>检查该处 Aspect Ratio / Skewness；"
                                 u"薄壁优先改扫掠，否则放宽尺寸</td></tr>"
                                 % (r.get("name"), fmt(r.get("elements"))))
                parts.append(u"</table>")
            else:
                parts.append(u"<p class='muted'>无失败体。</p>")

        # ================= 二点五、按体定位（风险排序） =================
        risk_rows = body_risk_rows(30)
        if risk_rows:
            parts.append(u"<h2>三、按体定位：最该检查的体（风险排序）</h2>")
            parts.append(u"<p class='muted'>口径说明：本版本的脚本接口无法直接读【逐个体】的"
                         u"质量数值（读数为 0），因此这里按几何与规模给出风险排序，"
                         u"用于快速定位，不替代机械端逐体指标。</p>")
            parts.append(u"<table><tr><th>#</th><th>体</th><th>所属组</th>"
                         u"<th>壁厚</th><th>长细比</th><th>单元</th>"
                         u"<th>风险点</th><th>建议</th></tr>")
            for i, r in enumerate(risk_rows, 1):
                adv = (u"优先改扫掠+Automatic Thin（形状规整时）" if r["aspect"] > 15
                       else u"局部尺寸降到 2.5×壁厚，或加大去特征")
                parts.append(u"<tr><td>%d</td><td>%s</td><td class='sub'>%s</td>"
                             u"<td>%.1f mm</td><td>%.0f</td><td>%s</td>"
                             u"<td class='tip'>%s</td><td class='tip'>%s</td></tr>"
                             % (i, r["name"], r["group"], r["wall"], r["aspect"],
                                fmt(r["elements"]), r["why"], adv))
            parts.append(u"</table>")

        # ================= 四、规模统计（非质量） =================
        rows3 = (counts.get("bodies") or [])
        if rows3:
            total = counts.get("total_elements") or 1
            parts.append(u"<h2>三、规模统计（仅看数量，不代表质量）</h2>")
            parts.append(u"<table><tr><th>#</th><th>体</th><th>单元</th>"
                         u"<th>节点</th><th>占比</th></tr>")
            for i, r in enumerate(rows3[:20], 1):
                if not r.get("elements"):
                    continue
                parts.append(u"<tr><td>%d</td><td>%s</td><td>%s</td><td>%s</td>"
                             u"<td>%.1f%%</td></tr>"
                             % (i, r.get("name"), fmt(r.get("elements")),
                                fmt(r.get("nodes")),
                                100.0 * r["elements"] / total))
            parts.append(u"</table>")

        return self._html_page(u"\n".join(parts))

    def _html_page(self, body):
        html = u"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>MeshKit 质量报告</title><style>
body{background:#0f1319;color:#e8eef7;font:14px/1.6 "Microsoft YaHei",sans-serif;
 margin:0;padding:26px 30px}
h1{font-size:22px;margin:0 0 6px}
h2{font-size:16px;margin:26px 0 8px;color:#9fd2ff;border-left:3px solid #2b6cb0;
 padding-left:9px}
.meta{color:#8fa3bd;font-size:13px;margin-bottom:14px}
table{border-collapse:collapse;width:100%;margin-bottom:10px;font-size:13px}
th{text-align:left;color:#8fa3bd;font-weight:600;border-bottom:1px solid #263242;
 padding:7px 9px;background:#141a22}
td{border-bottom:1px solid #1b2430;padding:6px 9px;vertical-align:top}
tr.bad td{color:#ffb4b4}
tr:hover td{background:#141a22}
.tip{color:#9fb8d4;font-size:12.5px}
.muted{color:#7f8fa6;font-size:12.5px}
.good td{color:#9ff0c4}
.warn td{color:#ffe08a}
.bad td{color:#ffb4b4}
.tag{padding:1px 7px;border-radius:9px;font-size:11.5px}
.tag.good{background:#123a26;color:#7ee2a8}
.tag.warn{background:#3a3212;color:#ffd48a}
.tag.bad{background:#3b1d1d;color:#ffb4b4}
.sub{color:#7f8fa6;font-size:11.5px;font-weight:400}
.alert{color:#ffb4b4;background:#3b1d1d;padding:8px 12px;border-radius:6px}
.ok{color:#7ee2a8;background:#123a26;padding:8px 12px;border-radius:6px}

</style></head><body>__BODY__</body></html>"""
        html = html.replace("__BODY__", body)
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path in ("/mcp", "/mcp/"):
                import ai_gateway as _ag
                body = self._body()
                return self._json(_ag.handle_mcp_rpc(body, _build_ai_tool_ctx()))

            if path.startswith("/api/v1/tools/"):
                import ai_gateway as _ag
                tname = path[len("/api/v1/tools/"):].strip("/")
                body = self._body()
                return self._json(_ag.dispatch_tool(tname, body, _build_ai_tool_ctx()))

            if path == "/api/ai/relay/send":
                import ai_relay as _ar
                body = self._body()
                return self._json(_ar.send_message(
                    IPC_DIR, ROOT,
                    target=body.get("target") or "antigravity",
                    message=body.get("message") or "",
                    step=body.get("step") or "general",
                    step_label=body.get("step_label") or "MeshKit",
                    context=body.get("context") or {},
                    history=body.get("history") or [],
                ))

            if path == "/api/ai/relay/reply":
                import ai_relay as _ar
                body = self._body()
                return self._json(_ar.post_reply(
                    IPC_DIR,
                    msg_id=body.get("msg_id") or "",
                    reply=body.get("reply") or "",
                    agent=body.get("agent") or "external_ai",
                ))

            if path == "/api/ai/relay/dsh_heartbeat":
                import ai_relay as _ar
                body = self._body()
                return self._json(_ar.record_dsh_heartbeat(body))

            if path == "/api/ai/relay/claim":
                import ai_relay as _ar
                body = self._body()
                return self._json(_ar.claim_message(
                    IPC_DIR,
                    msg_id=body.get("msg_id") or "",
                    agent=body.get("agent") or "deepseek_harness",
                    progress=body.get("progress") or "",
                    progress_only=bool(body.get("progress_only")),
                ))

            if path == "/api/ai/relay/install_dsh_plugin":
                import ai_relay as _ar
                return self._json(_ar.install_dsh_plugin(APP_DIR))

            if path == "/api/ai/relay/auto_setup":
                import setup_ai_integrations as _sai
                return self._json(_sai.run_all(APP_DIR))

            if path == "/api/update/apply":
                import updater as _upd
                body = self._body()
                force_solve = bool(body.get("force", False))
                if not force_solve:
                    try:
                        import solve_monitor as _sm_upd
                        insts = (_sm_upd.list_mechanical_instances(IPC_DIR) or {}).get("instances") or []
                        solving = [x for x in insts if x.get("is_solving")]
                        if solving:
                            return self._json({
                                "ok": False,
                                "blocked_by_solve": True,
                                "error": f"检测到 Mechanical (PID {solving[0].get('pid')}) 正在求解计算中，为避免中断计算已暂停自动重启更新；请等待求解完成后再更新，或勾选强制更新。",
                            }, 409)
                    except Exception:
                        pass
                cfg = load_config()
                return self._json(_upd.start_update(
                    APP_DIR,
                    ROOT,
                    updater_cfg=cfg.get("updater") or {},
                    download_url=str(body.get("download_url") or ""),
                    expected_sha256=str(body.get("sha256") or ""),
                    target_version=str(body.get("target_version") or ""),
                ))

            if path == "/api/update/config":
                body = self._body()
                cfg = load_config()
                uc = dict(cfg.get("updater") or {})
                if "github_repo" in body:
                    uc["github_repo"] = str(body.get("github_repo") or "").strip()
                if "custom_url" in body:
                    uc["custom_url"] = str(body.get("custom_url") or "").strip()
                cfg["updater"] = uc
                save_config(cfg)
                return self._json({"ok": True, "updater": uc})

            if path == "/api/ansys/auto_setup":
                import setup_ansys_plugins as _sap
                return self._json(_sap.run_all(ROOT, APP_DIR))

            if path == "/api/ai/chat":
                import scdm_memory as _sm
                body = self._body()
                msg = (body.get("message") or "").strip()
                step = (body.get("step") or "general").strip().lower()
                step_label = (body.get("step_label") or step).strip()
                ctx = body.get("context") or {}
                hist = body.get("history") or []
                if not msg:
                    return self._json({"ok": False, "error": "请输入问题或想法"}, 400)

                llm_cfg = _sm._load_llm_cfg(APP_DIR)
                u = (llm_cfg.get("base_url") or "").lower()
                has_llm = bool((llm_cfg.get("api_key") or "").strip() or ("127.0.0.1" in u or "localhost" in u))
                if not has_llm:
                    return self._json({
                        "ok": True,
                        "mode": "rule",
                        "need_llm_config": True,
                        "reply": (
                            f"当前处于「{step_label}」页面，尚未配置大模型 API Key。\n"
                            "你可以：\n"
                            "1. 点右上角「⚙ 配置模型」（或顶部「AI 对接」）填入 DeepSeek / OpenAI / 本地 Ollama 地址即可开启智能问答；\n"
                            "2. 或点下方「🚀 打包发外部AI」把当前页面上下文和你的想法一键复制给 Codex / DeepSeek Harness / Claude Code 等外部 AI 助手。"
                        ),
                    })

                ctx_str = json.dumps(ctx, ensure_ascii=False)[:3500]
                sys_prompt = (
                    "你是 MeshKit AI 内置的 ANSYS 仿真工程专家助手（精通 SpaceClaim 几何前处理、Mechanical 分组/材料/接触/网格/非线性求解收敛诊断、Fluent 流体仿真）。\n"
                    f"用户当前位于 MeshKit 工作流步骤：【{step_label}】。\n"
                    f"以下是当前页面实时采集的工程上下文（JSON）：\n{ctx_str}\n\n"
                    "回答原则：\n"
                    "1. 紧扣当前页面的实时数据（具体零件名、接触 WB ID、迭代残差、Line Search、file.cnd 接触力/阻尼能等）给出直接、可落地的工程诊断与操作建议；\n"
                    "2. 语言简洁专业（中文），分条列出关键结论与下一步操作，避免空泛套话。"
                )
                msgs = [{"role": "system", "content": sys_prompt}]
                for h in hist[-8:]:
                    if isinstance(h, dict) and h.get("role") in ("user", "assistant") and h.get("content"):
                        msgs.append({"role": h["role"], "content": str(h["content"])[:1800]})
                msgs.append({"role": "user", "content": msg})
                try:
                    reply = _sm._call_llm_messages(msgs, llm_cfg)
                    return self._json({"ok": True, "mode": "llm", "model": llm_cfg.get("model"), "reply": reply})
                except Exception as exc:
                    return self._json({"ok": False, "error": "大模型调用失败：" + str(exc)[:200]}, 500)

            if path == "/api/ai/handoff":
                body = self._body()
                step_label = (body.get("step_label") or "MeshKit").strip()
                idea = (body.get("idea") or "").strip()
                ctx = body.get("context") or {}
                lines = [
                    f"【MeshKit AI 跨步骤协同上下文 · {step_label}】",
                    f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
                    f"工程目录：{ROOT}",
                ]
                if idea:
                    lines.append(f"用户需求/想法：{idea}")
                lines.append("当前页面实时状态：")
                lines.append(json.dumps(ctx, ensure_ascii=False, indent=2)[:4000])
                prompt_text = "\n".join(lines)
                hdir = os.path.join(IPC_DIR, "handoff")
                os.makedirs(hdir, exist_ok=True)
                hfile = os.path.join(hdir, "handoff_latest.txt")
                try:
                    with open(hfile, "w", encoding="utf-8") as f:
                        f.write(prompt_text)
                except Exception:
                    hfile = ""
                clip_ok = _set_clipboard(prompt_text)
                return self._json({
                    "ok": True,
                    "clipboard": clip_ok,
                    "handoff_file": hfile,
                    "prompt_text": prompt_text,
                })

            if path == "/api/ai/llm_test":
                import ai_gateway as _ag
                body = self._body()
                cfg = load_config().get("llm") or {}
                burl = (body.get("base_url") or cfg.get("base_url") or "https://api.deepseek.com/v1").strip()
                akey = (body.get("api_key") or "").strip()
                if not akey:
                    akey = (cfg.get("api_key") or "").strip()
                mdl = (body.get("model") or cfg.get("model") or "deepseek-chat").strip()
                return self._json(_ag.test_llm_connection(burl, akey, mdl))

            if path == "/api/solve/audit":
                import solve_monitor as _sm
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                res = call_bridge_pid(int(pid_v), "solve_audit", body, timeout=90)
                if res and res.get("ok"):
                    _sm.update_pid_cache(int(pid_v), res.get("working_dir"), res.get("contact_name_map"))
                return self._json(res)

            if path == "/api/solve/locate_errors":
                import solve_monitor as _sm
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "请先选择目标 Mechanical 实例 PID"}, 400)
                pid_i = int(pid_v)
                mon = _sm.get_solve_monitor(IPC_DIR, pid=pid_i, working_dir=body.get("working_dir"))
                inst = mon.get("instance") or {}
                if inst.get("is_solving"):
                    return self._json({"ok": False, "error": "当前实例正在求解中，为避免阻塞 Mechanical UI 暂不执行模型树反查，请待求解停止/结束后再点击定位"}, 409)
                ed = mon.get("error_diagnosis") or {}
                loc_req = ed.get("locatable") or {}
                nids = body.get("node_ids") if body.get("node_ids") is not None else (loc_req.get("node_ids") or [])
                eids = body.get("element_ids") if body.get("element_ids") is not None else (loc_req.get("element_ids") or [])
                res = call_bridge_pid(pid_i, "locate_solver_entities", {
                    "node_ids": nids,
                    "element_ids": eids,
                    "include_messages": True,
                }, timeout=35)
                if not (res and res.get("ok")):
                    return self._json(res or {"ok": False, "error": "反查 Mechanical 实体失败"})
                # 将 Mechanical Messages 一并融合进错误诊断列表，并回填每个报错对应的真实中文零件名与 3D 坐标
                merged_diag = _sm.analyze_solver_errors(
                    mon.get("solve_out"), mon.get("file_err"), mon.get("file_cnd"),
                    mech_messages=res.get("mech_messages") or [],
                )
                nmap = res.get("nodes") or {}
                emap = res.get("elements") or {}
                for it in (merged_diag.get("items") or []):
                    ent = it.get("entities") or {}
                    resolved = []
                    for nid in (ent.get("node_ids") or [])[:4]:
                        rinfo = nmap.get(str(nid))
                        if rinfo:
                            resolved.append(dict(rinfo, kind="node", id=nid))
                    for eid in (ent.get("element_ids") or [])[:4]:
                        rinfo = emap.get(str(eid))
                        if rinfo:
                            resolved.append(dict(rinfo, kind="element", id=eid))
                    it["resolved_locations"] = resolved
                return self._json({
                    "ok": True,
                    "pid": pid_i,
                    "nodes": nmap,
                    "elements": emap,
                    "mech_messages": res.get("mech_messages") or [],
                    "error_diagnosis": merged_diag,
                })

            if path == "/api/solve/focus_location":
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "请先选择目标 Mechanical 实例 PID"}, 400)
                res = call_bridge_pid(int(pid_v), "focus_solver_location", body, timeout=25)
                return self._json(res or {"ok": False, "error": "Mechanical 定位失败"})

            if path == "/api/solve/ai_diagnose":
                import ai_relay as _ar
                body = self._body()
                target = (body.get("target_ai") or "auto").strip()
                if target == "auto":
                    st_all = _ar.get_agents_status(IPC_DIR)
                    agents = (st_all or {}).get("agents") or {}
                    if (agents.get("deepseek_harness") or {}).get("direct"):
                        target = "deepseek_harness"
                    elif (agents.get("antigravity") or {}).get("direct"):
                        target = "antigravity"
                    else:
                        target = "deepseek_harness"
                proj = body.get("project") or "当前 ANSYS Mechanical 模型"
                diag = body.get("error_diagnosis") or {}
                items = (diag.get("items") or [])[:12]
                cnd_top = (body.get("cnd_top5") or [])[:5]
                tail = (body.get("solve_out_tail") or [])[-35:]
                lines = [
                    "你是资深 ANSYS Mechanical 求解排错与自动修复专家。请根据以下实测求解报错、已反查的报错位置/零件/坐标及接触诊断，用简明中文回答：",
                    "1. 【出错位置与核心根因】（逐条指出最关键的致命错误或高危警告发生在哪一步、哪个零件/坐标/接触对、物理原因是什么；无害系统提示简述即可）",
                    "2. 【按优先级排序的解决方案与复核要点】",
                    "3. 【必须放在回答最末尾的结构化自动修复 JSON 块】：MeshKit 前端会自动解析你末尾的 ```json ... ``` 代码块，让用户勾选并一键在 Mechanical 中自动落地执行！",
                    "",
                    "可调用的自动修复 action 白名单与精确参数格式如下（严禁编造不存在的 action 或虚构 WB ID，只能用下方实测数据里真实出现的 wb_id / body_name / body_oid）：",
                    "- action=\"set_analysis_settings\": params 可选字段 { \"large_deflection\": true/false, \"weak_springs\": \"Off\"|\"On\"|\"ProgramControlled\", \"solver_type\": \"Direct\"|\"Iterative\"|\"ProgramControlled\", \"auto_time_stepping\": \"On\"|\"Off\", \"initial_substeps\": 20, \"min_substeps\": 5, \"max_substeps\": 200, \"nr_residuals\": 3 }",
                    "- action=\"fix_contact_properties\": params 可选字段 { \"oids\": [8463, 8469], \"scope\": \"nonlinear\"|\"bonded\"|\"all\"(不填 oids 时生效), \"contact_type\": \"Bonded\"|\"NoSeparation\"|\"Frictionless\"|\"Frictional\", \"friction_coefficient\": 0.15, \"formulation\": \"AugmentedLagrange\"|\"PurePenalty\"|\"NormalLagrange\"|\"MPC\", \"normal_stiffness_factor\": 0.2, \"update_stiffness\": \"EachIteration\"|\"EachIterationAggressive\"|\"Never\", \"interface_treatment\": \"AdjustToTouch\"|\"AddOffsetRampedEffects\"|\"AddOffsetNoRamping\", \"pinball_mm\": 15.0, \"shell_thickness_effect\": true, \"stabilization_damping\": 0.0, \"suppress\": false }",
                    "- action=\"zero_damping\": params 可选 { \"oids\": [...] }（将非线性接触虚假阻尼归零）",
                    "- action=\"fix_double_sided\": params 可选 { \"oids\": [...] }（修复非线性接触双面法向抵消）",
                    "- action=\"clean_bonded_non_horiz\": params { \"oids\": [...], \"nz_tol\": 0.9 }（清理 Bonded 误选非水平侧面）",
                    "- action=\"refine_body_mesh\": params { \"body_names\": [\"薄壁门框\"], \"body_oids\": [...], \"element_size_mm\": 12.0, \"sweep_divisions\": 2 }（对畸变或单层薄壁零件加局部尺寸或 2 层扫掠）",
                    "- action=\"set_body_material\": params { \"body_names\": [...], \"body_oids\": [...], \"material_name\": \"Q235\" }",
                    "",
                    "末尾 JSON 块必须严格遵循以下结构（优先给出 2~5 条最安全、最直接有效的可执行修复项；涉及删除/抑制接触等高风险动作务必标 risk=\"high\"）：",
                    "```json",
                    "{",
                    "  \"summary\": \"一句话总结自动修复目标\",",
                    "  \"fixes\": [",
                    "    {",
                    "      \"id\": \"fix_1\",",
                    "      \"title\": \"简明中文修复标题\",",
                    "      \"priority\": \"P0\",",
                    "      \"risk\": \"low\",",
                    "      \"reason\": \"为什么做这项修改（引用具体指标/接触号/警告）\",",
                    "      \"action\": \"set_analysis_settings\",",
                    "      \"params\": { \"auto_time_stepping\": \"On\", \"initial_substeps\": 20, \"max_substeps\": 200, \"nr_residuals\": 3 }",
                    "    }",
                    "  ]",
                    "}",
                    "```",
                    "",
                    "工程名称：" + str(proj),
                    "诊断总览：" + str(diag.get("headline") or ""),
                    "",
                    "=== 解析到的报错与警告条目 ===",
                    json.dumps(items, ensure_ascii=False, indent=2),
                    "",
                    "=== file.cnd 接触力剧变 Top 5 ===",
                    json.dumps(cnd_top, ensure_ascii=False, indent=2),
                    "",
                    "=== solve.out 尾段日志 ===",
                    "\n".join(str(x) for x in tail),
                ]
                prompt = "\n".join(lines)
                sent = _ar.send_message(
                    IPC_DIR, ROOT,
                    target=target,
                    message=prompt,
                    step="solve",
                    step_label="5 求解监控 · AI 排错与自动修复规划",
                    context={"project": proj, "error_count": diag.get("error_count", 0)},
                    history=[],
                )
                return self._json(sent)

            if path == "/api/solve/apply_fixes":
                import solve_monitor as _sm
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                pid_i = int(pid_v)
                fixes = body.get("fixes") or []
                if not isinstance(fixes, list) or not fixes:
                    return self._json({"ok": False, "error": "请至少勾选 1 项待执行的自动修复动作"}, 400)
                # 严防在求解进行中操作 Mechanical UI
                insts = (_sm.list_solve_instances(IPC_DIR) or {}).get("instances") or []
                cur_inst = next((x for x in insts if int(x.get("pid") or 0) == pid_i), None)
                if cur_inst and cur_inst.get("is_solving"):
                    return self._json({"ok": False, "error": "当前实例正在求解中，请先等待求解停止/结束后再执行自动修复"}, 409)
                res = call_bridge_pid(pid_i, "apply_solver_fixes", {"fixes": fixes}, timeout=120)
                return self._json(res or {"ok": False, "error": "Mechanical 执行自动修复超时或失败"})

            if path == "/api/solve/fix_contacts":
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                res = call_bridge_pid(int(pid_v), "solve_fix_contacts", body, timeout=120)
                return self._json(res)

            if path == "/api/solve/set_params":
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                res = call_bridge_pid(int(pid_v), "solve_set_params", body, timeout=90)
                return self._json(res)

            if path == "/api/solve/set_material":
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                res = call_bridge_pid(int(pid_v), "set_materials", body, timeout=90)
                return self._json(res)

            if path == "/api/solve/preview_faces":
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                res = call_bridge_pid(int(pid_v), "result_preview_faces", body, timeout=90)
                return self._json(res)

            if path == "/api/solve/extract_result":
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                res = call_bridge_pid(int(pid_v), "result_extract_faces", body, timeout=180)
                return self._json(res)

            if path == "/api/solve/case_summary":
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                res = call_bridge_pid(int(pid_v), "collect_case_summary", body, timeout=60)
                return self._json(res)

            if path == "/api/solve/capture_camera":
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                res = call_bridge_pid(int(pid_v), "capture_current_camera", body, timeout=30)
                return self._json(res)

            if path == "/api/report/schemes/save":
                import report_memory as _rm
                return self._json(_rm.save_scheme(APP_DIR, self._body()))

            if path == "/api/report/schemes/delete":
                import report_memory as _rm
                body = self._body()
                return self._json(_rm.delete_scheme(APP_DIR, body.get("id")))

            if path == "/api/report/schemes/match":
                import report_memory as _rm
                body = self._body()
                return self._json(_rm.match_best_scheme(
                    APP_DIR,
                    body.get("case_summary"),
                    solver_type=body.get("solver_type") or "mechanical",
                ))

            if path == "/api/report/ai_generate":
                import report_ai as _ra
                return self._json(_ra.start_ai_report_job(IPC_DIR, ROOT, self._body(), app_dir=APP_DIR, call_bridge_pid_fn=call_bridge_pid))

            if path == "/api/report/ai_plan_shots":
                import report_ai as _ra
                return self._json(_ra.start_ai_shot_job(IPC_DIR, APP_DIR, ROOT, self._body(), call_bridge_pid))

            if path == "/api/fluent/report/metrics":
                import fluent_report as _fr
                body = self._body()
                return self._json(_fr.query_fluent_metrics(
                    APP_DIR,
                    inlet_zone=body.get("inlet_zone") or "",
                    outlet_zone=body.get("outlet_zone") or "",
                    fluid_zone=body.get("fluid_zone") or "",
                    species_field=body.get("species_field") or "",
                ))

            if path == "/api/fluent/report/capture_view":
                import fluent_report as _fr
                body = self._body()
                return self._json(_fr.capture_fluent_view(APP_DIR, body.get("view_name") or ""))

            if path == "/api/fluent/report/export_images":
                import fluent_report as _fr
                return self._json(_fr.export_fluent_images(APP_DIR, ROOT, self._body()))

            if path == "/api/fluent/report/generate":
                import report_generator as _rg
                from urllib.parse import quote
                body = self._body()
                rep_root = os.path.abspath(os.path.join(ROOT, "reports"))
                os.makedirs(rep_root, exist_ok=True)
                proj_clean = re.sub(r'[^A-Za-z0-9_\u4e00-\u9fff\-]+', '_', str(body.get("project_name") or "Fluent流体仿真")).strip("_")
                fname = f"{proj_clean}_Fluent精简分析报告_{time.strftime('%Y%m%d_%H%M%S')}.docx"
                out_path = os.path.join(rep_root, fname)
                def _resolve_fl_img(v):
                    s = str(v or "").strip()
                    if not s:
                        return ""
                    cand = os.path.abspath(s) if os.path.isabs(s) else os.path.abspath(os.path.join(rep_root, s))
                    return cand if (cand.startswith(rep_root + os.sep) and os.path.isfile(cand)) else ""
                body["mesh_image"] = _resolve_fl_img(body.get("mesh_image"))
                for c in (body.get("cases") or []):
                    for ik in ("velocity_image", "pressure_image", "species_image", "temperature_image", "vector_image", "pathlines_image"):
                        if ik in c:
                            c[ik] = _resolve_fl_img(c.get(ik))
                    if isinstance(c.get("custom_images"), list):
                        for ci in c["custom_images"]:
                            if isinstance(ci, dict) and ci.get("path"):
                                ci["path"] = _resolve_fl_img(ci.get("path"))
                for ch in (body.get("custom_chapters") or []):
                    if isinstance(ch, dict) and isinstance(ch.get("images"), list):
                        for ci in ch["images"]:
                            if isinstance(ci, dict) and ci.get("path"):
                                ci["path"] = _resolve_fl_img(ci.get("path"))
                res = _rg.generate_fluent_report(out_path, body)
                if res.get("ok"):
                    rel = os.path.relpath(out_path, rep_root).replace("\\", "/")
                    res["filename"] = fname
                    res["rel"] = rel
                    res["download_url"] = "/api/reports/file?download=1&path=" + quote(rel)
                return self._json(res)

            if path == "/api/solve/export_images":
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                rep_root = os.path.abspath(os.path.join(ROOT, "reports"))
                if not body.get("out_dir"):
                    tag = re.sub(r'[^A-Za-z0-9_\u4e00-\u9fff\-]+', '_', str(body.get("case_tag") or f"pid{pid_v}")).strip("_")
                    body["out_dir"] = os.path.join(rep_root, f"screenshots_{tag}_{time.strftime('%Y%m%d_%H%M%S')}")
                os.makedirs(body["out_dir"], exist_ok=True)
                res = call_bridge_pid(int(pid_v), "export_report_images", body, timeout=240)
                if res and res.get("ok"):
                    from urllib.parse import quote
                    for it in (res.get("exported") or []):
                        p0 = it.get("path") or ""
                        if p0 and os.path.abspath(p0).startswith(rep_root + os.sep):
                            rel = os.path.relpath(p0, rep_root).replace("\\", "/")
                            it["rel"] = rel
                            it["url"] = "/api/reports/file?path=" + quote(rel)
                return self._json(res)

            if path == "/api/solve/red_zones":
                import report_generator as _rg
                from urllib.parse import quote
                body = self._body()
                pid_v = body.get("pid")
                if not pid_v:
                    return self._json({"ok": False, "error": "多实例安全保护：请先显式选择目标 Mechanical 实例 PID"}, 400)
                rep_root = os.path.abspath(os.path.join(ROOT, "reports"))
                tag = re.sub(r'[^A-Za-z0-9_\u4e00-\u9fff\-]+', '_', str(body.get("project") or f"pid{pid_v}")).strip("_")
                out_dir = body.get("out_dir") or os.path.join(rep_root, f"red_zones_{tag}_{time.strftime('%Y%m%d_%H%M%S')}")
                body["out_dir"] = out_dir
                os.makedirs(out_dir, exist_ok=True)
                res = call_bridge_pid(int(pid_v), "extract_red_zones", body, timeout=240)
                if res and res.get("ok"):
                    for it in (res.get("exported_images") or []):
                        p0 = it.get("path") or ""
                        if p0 and os.path.abspath(p0).startswith(rep_root + os.sep):
                            rel = os.path.relpath(p0, rep_root).replace("\\", "/")
                            it["rel"] = rel
                            it["url"] = "/api/reports/file?path=" + quote(rel)
                    if body.get("export_package", True) and (res.get("points") or []):
                        meta = {
                            "project": body.get("project") or res.get("result_name") or "储罐结构",
                            "allowable_mpa": res.get("allowable_mpa"),
                            "material_name": body.get("material_name") or "",
                            "yield_mpa": body.get("yield_mpa"),
                            "safety_factor": body.get("safety_factor"),
                            "min_dist_mm": res.get("min_dist_mm"),
                            "total_over_nodes": res.get("total_over_nodes"),
                            "ext_count": res.get("ext_count"),
                            "int_count": res.get("int_count"),
                        }
                        pkg = _rg.export_red_zone_package(out_dir, meta, res.get("points"), res.get("exported_images"))
                        for k in ("docx_path", "csv_path"):
                            p0 = pkg.get(k) or ""
                            if p0 and os.path.abspath(p0).startswith(rep_root + os.sep):
                                rel = os.path.relpath(p0, rep_root).replace("\\", "/")
                                pkg[k.replace("_path", "_url")] = "/api/reports/file?download=1&path=" + quote(rel)
                                pkg[k.replace("_path", "_rel")] = rel
                        res["package"] = pkg
                return self._json(res)

            if path == "/api/solve/generate_report":
                import report_generator as _rg
                from urllib.parse import quote
                body = self._body()
                rep_root = os.path.abspath(os.path.join(ROOT, "reports"))
                os.makedirs(rep_root, exist_ok=True)
                proj_clean = re.sub(r'[^A-Za-z0-9_\u4e00-\u9fff\-]+', '_', str(body.get("project_name") or "储罐仿真")).strip("_")
                fname = f"{proj_clean}_领导审阅版仿真报告_{time.strftime('%Y%m%d_%H%M%S')}.docx"
                out_path = os.path.join(rep_root, fname)
                # 将前端传入的 rel 路径还原为绝对路径（严格限定在 rep_root 内）
                def _resolve_img(v):
                    s = str(v or "").strip()
                    if not s:
                        return ""
                    cand = os.path.abspath(s) if os.path.isabs(s) else os.path.abspath(os.path.join(rep_root, s))
                    return cand if (cand.startswith(rep_root + os.sep) and os.path.isfile(cand)) else ""
                body["geometry_image"] = _resolve_img(body.get("geometry_image"))
                body["mesh_image"] = _resolve_img(body.get("mesh_image"))
                for c in (body.get("cases") or []):
                    for ik in ("hydro_image", "loads_image", "total_stress_image", "total_deform_image", "shell_ext_image", "shell_int_image"):
                        if ik in c:
                            c[ik] = _resolve_img(c.get(ik))
                    if isinstance(c.get("custom_images"), list):
                        for ci in c["custom_images"]:
                            if isinstance(ci, dict) and ci.get("path"):
                                ci["path"] = _resolve_img(ci.get("path"))
                for ch in (body.get("custom_chapters") or []):
                    if isinstance(ch, dict) and isinstance(ch.get("images"), list):
                        for ci in ch["images"]:
                            if isinstance(ci, dict) and ci.get("path"):
                                ci["path"] = _resolve_img(ci.get("path"))
                res = _rg.generate_executive_report(out_path, body)
                if res.get("ok"):
                    rel = os.path.relpath(out_path, rep_root).replace("\\", "/")
                    res["filename"] = fname
                    res["rel"] = rel
                    res["download_url"] = "/api/reports/file?download=1&path=" + quote(rel)
                return self._json(res)

            if path == "/api/cancel":
                # 直接写文件下指令，不经过机械端，所以即使它正忙也能立刻生效
                try:
                    with open(CANCEL_PATH, "w", encoding="utf-8") as f:
                        f.write(time.strftime("%Y-%m-%d %H:%M:%S"))
                    return self._json({"ok": True, "message": "已发送停止指令"})
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)}, 500)

            if path == "/api/memory/save":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                name = (body.get("name") or "").strip() or ("模型 %s" % time.strftime("%m%d-%H%M"))
                bodies = call_bridge("list_bodies", timeout=120)
                if not bodies.get("ok"):
                    return self._json({"ok": False, "error": bodies.get("error")})
                cats = call_bridge("scan_categories", timeout=120)
                if not cats.get("ok"):
                    return self._json({"ok": False, "error": cats.get("error")})
                sys.path.insert(0, APP_DIR)
                import model_memory
                prof = model_memory.build_profile(bodies.get("bodies") or [],
                                                  cats.get("categories") or [], name)
                model_memory.save_profile(prof)
                return self._json({"ok": True, "profile": prof,
                                   "items": model_memory.list_profiles()})

            if path == "/api/memory/use":
                body = self._body()
                name = (body.get("name") or "").strip()
                cfg = load_config()
                if name:
                    cfg["active_memory"] = name
                    save_config(cfg)
                return self._json({"ok": True, "active": cfg.get("active_memory")})

            if path == "/api/memory/plan":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                sys.path.insert(0, APP_DIR)
                import model_memory
                prof = model_memory.get_profile(body.get("name") or "")
                if not prof:
                    return self._json({"ok": False, "error": "找不到该记忆"})
                bodies = call_bridge("list_bodies", timeout=120)
                if not bodies.get("ok"):
                    return self._json({"ok": False, "error": bodies.get("error")})
                res = model_memory.plan_for(bodies.get("bodies") or [], prof)
                if res.get("ok") and body.get("apply"):
                    plan = [{"category": p["category"], "size": p["size"],
                             "method": p["method"], "bodies": p["bodies"]}
                            for p in res["plan"]]
                    applied = call_bridge("controls_from_plan",
                                          {"plan": plan}, timeout=600)
                    res["applied"] = applied
                return self._json(res)

            if path == "/api/memory/capture":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                name = (body.get("name") or "").strip() or ("我规划 %s" % time.strftime("%m%d-%H%M"))
                plan = call_bridge("read_plan", timeout=180)
                if not plan.get("ok"):
                    return self._json({"ok": False, "error": plan.get("error")})
                bodies = call_bridge("list_bodies", timeout=120)
                if not bodies.get("ok"):
                    return self._json({"ok": False, "error": bodies.get("error")})
                sys.path.insert(0, APP_DIR)
                import model_memory
                prof = model_memory.build_profile_from_plan(
                    bodies.get("bodies") or [], plan.get("controls") or [], name)
                model_memory.save_profile(prof)
                return self._json({"ok": True, "profile": prof,
                                   "controls": plan.get("controls") or [],
                                   "uncovered": plan.get("uncovered") or [],
                                   "items": model_memory.list_profiles()})

            if path == "/api/memory/detail":
                body = self._body()
                sys.path.insert(0, APP_DIR)
                import model_memory
                prof = model_memory.get_profile(body.get("name") or "")
                if not prof:
                    return self._json({"ok": False, "error": "找不到该记忆"})
                cats = [{"name": c.get("name"), "count": c.get("count"),
                         "size": c.get("size"), "method": c.get("method"),
                         "samples": len(c.get("samples") or []),
                         "mixed": c.get("mixed") or [],
                         "source_control": c.get("source_control")}
                        for c in (prof.get("categories") or [])]
                return self._json({"ok": True, "name": prof.get("name"),
                                   "body_count": prof.get("body_count"),
                                   "created": prof.get("created"),
                                   "categories": cats})

            if path == "/api/memory/rename":
                body = self._body()
                sys.path.insert(0, APP_DIR)
                import model_memory
                prof = model_memory.get_profile(body.get("name") or "")
                if not prof:
                    return self._json({"ok": False, "error": "找不到该记忆"})
                old = (body.get("from") or "").strip()
                new = (body.get("to") or "").strip()
                if not old or not new:
                    return self._json({"ok": False, "error": "缺少参数"})
                hit = False
                for c in (prof.get("categories") or []):
                    if (c.get("name") or "") == old:
                        c["name"] = new[:30]
                        hit = True
                if not hit:
                    return self._json({"ok": False, "error": "找不到该类别"})
                model_memory.save_profile(prof)
                return self._json({"ok": True, "categories": [
                    {"name": c.get("name"), "count": c.get("count")}
                    for c in (prof.get("categories") or [])]})

            if path == "/api/memory/delete":
                body = self._body()
                sys.path.insert(0, APP_DIR)
                import model_memory
                ok = model_memory.delete_profile(body.get("name") or "")
                return self._json({"ok": ok, "items": model_memory.list_profiles()})

            if path == "/api/sweep":
                body = self._body()
                cfg = load_config()
                ok = cfg.setdefault("sweep_ok", [])
                cat = (body.get("cat") or "").strip()
                if "mark" in body:
                    if body.get("mark") and cat not in ok:
                        ok.append(cat)
                    elif not body.get("mark") and cat in ok:
                        ok.remove(cat)
                    cfg["sweep_ok"] = ok
                    save_config(cfg)
                    try:
                        _flags_set("sweep_ok", ok)
                        cache_invalidate()
                    except Exception:
                        pass
                return self._json({"ok": True, "sweep_ok": ok})

            if path == "/api/hole_quality":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                st = call_bridge("status", timeout=20)
                return self._json({"ok": True,
                                   "data": hole_quality(st, force=bool(body.get("force")))})

            if path == "/api/quality_bodies":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                st = call_bridge("status", timeout=20)
                # 只读当前指标、且只读高风险区域，没有内存风险，不再需要确认
                data = quality_bodies(st, force=bool(body.get("force")))
                return self._json({"ok": True, "data": data})

            if path == "/api/tank_quality":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                st = call_bridge("status", timeout=60)
                els = els_of(st)
                if els <= 0:
                    ev = _evaluate_tank_quality(st, {})
                    ev["ok"] = False
                    ev["error"] = u"当前模型尚未生成网格（0 单元），请先点击「生成网格」后再验收。"
                    return self._json(ev)
                if els > 2000000 and not body.get("confirm"):
                    return self._json({
                        "ok": False, "need_confirm": True,
                        "elements": els,
                        "message": u"网格规模较大（%s 单元），逐项评估三项指标可能需要 1~3 分钟。确认继续？"
                                   % "{:,}".format(els)})
                res = _quality_run(st, TANK_FLUID_QUALITY_METRICS,
                                   force=bool(body.get("force")))
                ev = _evaluate_tank_quality(st, res.get("items") or {})
                ev["computed_now"] = res.get("computed") or []
                return self._json(ev)

            if path == "/api/quality_run":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                st = call_bridge("status", timeout=60)
                default_names = (TANK_FLUID_QUALITY_METRICS
                                 if current_mode() == "tank" else _QUALITY_DEFAULT)
                names = body.get("names") or default_names
                if els_of(st) > 800000 and not body.get("confirm"):
                    return self._json({
                        "ok": False, "need_confirm": True,
                        "elements": els_of(st),
                        "message": "网格规模较大（%s 单元），质量计算较慢且占用内存。"
                                   "确认后再执行。" % "{:,}".format(els_of(st))})
                res = _quality_run(st, names, force=bool(body.get("force")))
                return self._json(res)

            if path == "/api/hole":
                body = self._body()
                cfg = load_config()
                cats = cfg.setdefault("hole_cats", [])
                cat = (body.get("cat") or "").strip()
                on = bool(body.get("hole"))
                if on and cat not in cats:
                    cats.append(cat)
                elif (not on) and cat in cats:
                    cats.remove(cat)
                cfg["hole_cats"] = cats
                save_config(cfg)
                try:
                    _flags_set("hole_cats", cats)
                    cache_invalidate()
                    _warm_categories()
                except Exception:
                    pass
                return self._json({"ok": True, "hole_cats": cats})

            if path == "/api/mode":
                body = self._body()
                m = set_mode(body.get("mode") or "container")
                return self._json({"ok": True, "mode": m})

            if path == "/api/named_selections/apply":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                items = body.get("items") or []
                res = call_bridge("apply_ns_refinement", {"items": items}, timeout=300)
                if res.get("ok") or res.get("applied") or res.get("inflations"):
                    try:
                        cfg = load_config()
                        ns_sz = dict(cfg.get("ns_sizes") or {})
                        ns_inf = dict(cfg.get("ns_inflations") or {})
                        ns_inf_d = dict(cfg.get("ns_inf_details") or {})
                        ns_curv = dict(cfg.get("ns_curvatures") or {})
                        for it in items:
                            nm = (it.get("name") or "").strip()
                            if not nm:
                                continue
                            v = it.get("size")
                            if v not in (None, ""):
                                ns_sz[nm] = float(v)
                            else:
                                ns_sz.pop(nm, None)
                            lv = it.get("inflation_layers")
                            if lv and int(lv) >= 2:
                                ns_inf[nm] = int(lv)
                                _opt = it.get("inflation_option")
                                _fh = it.get("first_layer_mm")
                                _gr = it.get("inflation_growth_rate")
                                ns_inf_d[nm] = {
                                    "option": int(_opt) if _opt not in (None, "") else 1,
                                    "first_layer_mm": float(_fh) if _fh not in (None, "") else None,
                                    "growth_rate": float(_gr) if _gr not in (None, "") else 1.2,
                                }
                            elif "inflation_layers" in it:
                                ns_inf.pop(nm, None)
                                ns_inf_d.pop(nm, None)
                            if "capture_curvature" in it:
                                en = bool(it.get("capture_curvature"))
                                ang = it.get("curvature_angle")
                                cmin = it.get("curvature_min")
                                ns_curv[nm] = {
                                    "enabled": en,
                                    "angle": float(ang) if ang not in (None, "") else None,
                                    "min_mm": float(cmin) if cmin not in (None, "") else None,
                                }
                        cfg["ns_sizes"] = ns_sz
                        cfg["ns_inflations"] = ns_inf
                        cfg["ns_inf_details"] = ns_inf_d
                        cfg["ns_curvatures"] = ns_curv
                        save_config(cfg)
                        cache_invalidate()
                    except Exception:
                        pass
                return self._json(res)

            if path == "/api/set_units":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                res = call_bridge("set_units", {}, timeout=30)
                try:
                    cache_invalidate()
                except Exception:
                    pass
                return self._json(res)

            if path == "/api/refresh_geometry":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                res = call_bridge("refresh_geometry", {}, timeout=180)
                try:
                    cache_invalidate()
                except Exception:
                    pass
                return self._json(res)

            if path == "/api/highlight_faces":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                body = self._body()
                fids = body.get("face_ids") or []
                ns_name = str(body.get("name") or "ERR_DIAG_FACES").strip() or "ERR_DIAG_FACES"
                return self._json(call_bridge("highlight_faces",
                                              {"face_ids": fids, "name": ns_name},
                                              timeout=30))

            if path == "/api/reload_agent":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                res = call_bridge("reload_self", {}, timeout=30)
                try:
                    cache_invalidate()
                except Exception:
                    pass
                return self._json(res)

            if path == "/api/mech_addin/install":
                return self._json(_mech_addin_install())

            if path == "/api/connect":
                body = self._body()
                try:
                    pid = int(body.get("pid") or 0)
                except Exception:
                    pid = 0
                if not pid:
                    return self._json({"ok": False, "error": "缺少 pid"})
                try:
                    _res = connect_instance(pid)
                except Exception as _e:
                    _res = {"ok": False, "error": "exception: %s" % str(_e)[:200]}
                try:
                    with open(os.path.join(APP_DIR, "ipc", "connect.log"), "a",
                              encoding="utf-8") as _f:
                        _f.write("%s pid=%s -> %s\n" % (
                            time.strftime("%H:%M:%S"), pid,
                            {k: _res.get(k) for k in ("ok", "connected", "activated", "clipboard", "error")}))
                except Exception:
                    pass
                return self._json(_res)

            if path == "/api/controls_dedupe":
                _r = call_bridge("dedupe_controls", {}, timeout=300)
                try:
                    cache_invalidate()
                except Exception:
                    pass
                return self._json(_r)

            if path == "/api/bridge/reset":
                _n = reset_bridge_locks()
                try:
                    cache_invalidate()
                except Exception:
                    pass
                return self._json({"ok": True, "released": _n,
                                   "message": "已重置桥接锁，可重新操作"})

            if path == "/api/scdm/live/suppress":
                body = self._body()
                r = scdm_live_suppress(
                    dims_list=body.get("dims_list") or [],
                    suppress=bool(body.get("suppress", True)),
                    hide=bool(body.get("hide", True)),
                    tol_mm=float(body.get("tol_mm") or 0.6),
                    target_pid=int(body.get("target_pid") or 0),
                    bboxes=body.get("bboxes") or None)
                return self._json(r)

            if path == "/api/scdm/live/highlight":
                body = self._body()
                r = scdm_live_highlight(
                    dims_list=body.get("dims_list") or None,
                    mode=body.get("mode") or "",
                    tol_mm=float(body.get("tol_mm") or 0.6),
                    bboxes=body.get("bboxes") or None,
                    target_pid=int(body.get("target_pid") or 0))
                return self._json(r)

            if path == "/api/scdm/process/diagnose":
                body = self._body()
                r = scdm_process_diagnose(
                    model=(body.get("model") or "").strip(),
                    target_pid=int(body.get("target_pid") or 0),
                    timeout=float(body.get("timeout") or 300),
                    model_type=(body.get("model_type") or "auto").strip().lower())
                return self._json(r)

            if path == "/api/scdm/process/fix":
                body = self._body()
                r = scdm_process_fix(
                    step_ids=body.get("step_ids") or [],
                    model=(body.get("model") or "").strip(),
                    target_pid=int(body.get("target_pid") or 0),
                    timeout=float(body.get("timeout") or 300),
                    model_type=(body.get("model_type") or "auto").strip().lower())
                return self._json(r)

            if path == "/api/scdm/preview_mesh":
                body = self._body()
                r = scdm_preview_mesh(
                    model=(body.get("model") or "").strip(),
                    target_pid=int(body.get("target_pid") or 0),
                    include_suppressed=bool(body.get("include_suppressed", False)),
                    quality=(body.get("quality") or "high").strip().lower(),
                    timeout=float(body.get("timeout") or 240),
                    force=bool(body.get("force", False)),
                    check_only=bool(body.get("check_only", False)))
                if body.get("check_only"):
                    return self._json(r)
                if r.get("ok") and r.get("bin_bytes") is not None:
                    return self._send(200, r["bin_bytes"], "application/octet-stream", extra_headers={
                        "X-MeshKit-Cache": "hit" if r.get("cached") else "miss",
                        "X-MeshKit-Cache-Key": r.get("cache_key") or "",
                    })
                return self._json({"ok": False, "error": r.get("error") or "导出网格失败"})

            if path == "/api/scdm/cache/status":
                return self._json(_scdm_cache_stats())

            if path == "/api/scdm/cache/clear":
                body = self._body()
                doc_p = (body.get("model") or "").strip() or None
                _invalidate_scdm_mesh_cache(doc_p)
                st_c = _scdm_cache_stats()
                st_c["cleared"] = True
                return self._json(st_c)

            if path == "/api/scdm/process/restore":
                body = self._body()
                r = scdm_process_restore(
                    model=(body.get("model") or "").strip(),
                    target_pid=int(body.get("target_pid") or 0))
                return self._json(r)

            if path == "/api/scdm/groups/load":
                body = self._body()
                job = {
                    "op": "load",
                    "max_faces": int(body.get("max_faces") or 10000),
                }
                if isinstance(body.get("body_indices"), list) and len(body.get("body_indices")) > 0:
                    job["body_indices"] = [int(x) for x in body.get("body_indices")]
                if isinstance(body.get("expand_bodies"), list) and len(body.get("expand_bodies")) > 0:
                    job["expand_bodies"] = [int(x) for x in body.get("expand_bodies")]
                r = _run_scdm_groups_script(
                    job,
                    model=(body.get("model") or "").strip(),
                    target_pid=int(body.get("target_pid") or 0),
                    timeout=float(body.get("timeout") or 180),
                    force=bool(body.get("force", False)))
                return self._json(r)

            if path == "/api/scdm/groups/action":
                body = self._body()
                op = (body.get("op") or "").strip().lower()
                allowed_ops = (
                    "get_selection", "highlight_faces", "create_group",
                    "append_group", "remove_from_group", "rename_group", "delete_group",
                )
                if op not in allowed_ops:
                    return self._json({"ok": False, "error": "不支持的分组操作: %s" % op})
                job = {
                    "op": op,
                    "name": (body.get("name") or "").strip(),
                    "old_name": (body.get("old_name") or "").strip(),
                    "new_name": (body.get("new_name") or "").strip(),
                    "group_name": (body.get("group_name") or "").strip(),
                    "face_keys": body.get("face_keys") or [],
                    "replace": bool(body.get("replace", True)),
                    "use_scdm_selection": bool(body.get("use_scdm_selection", False)),
                }
                r = _run_scdm_groups_script(
                    job,
                    model=(body.get("model") or "").strip(),
                    target_pid=int(body.get("target_pid") or 0),
                    timeout=float(body.get("timeout") or 120))
                return self._json(r)

            if path == "/api/scdm/memory/rule":
                import scdm_memory as _sm
                body = self._body()
                act = (body.get("action") or "add").strip()
                if act == "delete":
                    return self._json(_sm.delete_rule(APP_DIR, (body.get("id") or "").strip()))
                return self._json(_sm.add_rule(
                    APP_DIR,
                    title=body.get("title") or "",
                    content=body.get("content") or "",
                    category=body.get("category") or "自定义工艺",
                    source=body.get("source") or "user",
                    model_type=(body.get("model_type") or "common").strip().lower()))

            if path == "/api/scdm/memory/pref":
                import scdm_memory as _sm
                body = self._body()
                return self._json(_sm.update_preference(
                    APP_DIR, (body.get("key") or "").strip(), body.get("value")))

            if path == "/api/scdm/ai/chat":
                import scdm_memory as _sm
                body = self._body()
                sel_items = body.get("scdm_selection")
                if sel_items is None and body.get("grab_selection", True):
                    try:
                        sr = scdm_live_cmd("get_selection", {}, timeout=4.0,
                                           target_pid=int(body.get("target_pid") or 0))
                        if sr and sr.get("ok"):
                            sel_items = sr.get("items") or []
                    except Exception:
                        sel_items = []
                r = _sm.ai_chat(
                    APP_DIR,
                    user_msg=body.get("message") or "",
                    model_path=(body.get("model") or "").strip(),
                    selected_issue=body.get("selected_issue"),
                    scdm_selection=sel_items or [],
                    diagnose_summary=body.get("diagnose_summary"),
                    chat_history=body.get("history") or [],
                    model_type=(body.get("model_type") or "auto").strip().lower())
                r["scdm_selection"] = sel_items or []
                return self._json(r)

            if path == "/api/fluent/config":
                import fluent_setup as _fs
                body = self._body()
                raw_cfg = body.get("config") if isinstance(body.get("config"), dict) else body
                cfg = _fs.save_fluent_config(APP_DIR, raw_cfg)
                prev = _fs.preview_fluent_files(ROOT, cfg)
                return self._json({
                    "ok": True,
                    "config": cfg,
                    "preview": prev,
                    "metrics": prev.get("metrics") or {},
                })

            if path == "/api/fluent/bridge/install":
                import fluent_setup as _fs
                return self._json(_fs.install_fluent_autostart(APP_DIR))

            if path == "/api/fluent/bridge/apply":
                import fluent_setup as _fs
                body = self._body()
                raw_cfg = body.get("config") if isinstance(body.get("config"), dict) else None
                act = (body.get("action") or "all").strip().lower()
                raw_cmd = body.get("raw_cmd") or ""
                res = _fs.apply_to_live_fluent(ROOT, APP_DIR, raw_cfg, action=act, raw_cmd=raw_cmd)
                if isinstance(res.get("config"), dict):
                    _prev = _fs.preview_fluent_files(ROOT, res["config"])
                    res["preview"] = _prev
                    res["metrics"] = _prev.get("metrics") or {}
                res["bridge"] = _fs.fluent_bridge_status(APP_DIR)
                return self._json(res)

            if path == "/api/fluent/bridge/sync_zones":
                import fluent_setup as _fs
                st = _fs.fluent_bridge_status(APP_DIR)
                if not st["alive"]:
                    return self._json({"ok": False, "bridge_offline": True,
                                       "error": "Fluent 桥接未在线，请先在 Fluent 控制台执行一次连接命令",
                                       "connect_cmd": st["connect_cmd"]})
                # 触发一次即时刷新并自动同步当前 Fluent 网格的真实区域与尺寸（体积 + 进出口等效水力直径）
                _fs.send_fluent_commands(APP_DIR, [], timeout=15.0)
                cfg = _fs.load_fluent_config(APP_DIR)
                cfg, synced = _fs.sync_geometry_from_live_fluent(APP_DIR, cfg)
                cfg = _fs.save_fluent_config(APP_DIR, cfg)
                st = _fs.fluent_bridge_status(APP_DIR)
                zones = st.get("zones") or []
                prev = _fs.preview_fluent_files(ROOT, cfg)
                return self._json({
                    "ok": True,
                    "synced": synced,
                    "zones": zones,
                    "config": cfg,
                    "preview": prev,
                    "metrics": prev.get("metrics") or {},
                    "bridge": st,
                })

            if path == "/api/fluent/generate":
                import fluent_setup as _fs
                body = self._body()
                raw_cfg = body.get("config") if isinstance(body.get("config"), dict) else None
                cfg = _fs.save_fluent_config(APP_DIR, raw_cfg) if raw_cfg is not None else _fs.load_fluent_config(APP_DIR)
                res = _fs.write_fluent_files(ROOT, cfg)
                res["config"] = cfg
                return self._json(res)

            if path == "/api/fluent/sync_mech":
                import fluent_setup as _fs
                if not bridge_alive():
                    return self._json({"ok": False, "error": "Mechanical 桥接代理未运行（可直接在左侧手动填写边界名）"})
                cfg = _fs.load_fluent_config(APP_DIR)
                st = call_bridge("status", timeout=30)
                ns_r = call_bridge("list_named_selections", {}, timeout=30)
                synced = []
                if ns_r and ns_r.get("ok"):
                    items = ns_r.get("items") or []
                    walls = []
                    for it in items:
                        nm = (it.get("name") or "").strip()
                        if not nm or nm.upper().startswith("ERR_DIAG_"):
                            continue
                        low = nm.lower()
                        if low == "inlet" or ("inlet" in low and "wall" not in low):
                            cfg["zones"]["inlet"]["name"] = nm
                            synced.append("inlet=" + nm)
                        elif low == "outlet" or ("outlet" in low and "wall" not in low):
                            cfg["zones"]["outlet"]["name"] = nm
                            synced.append("outlet=" + nm)
                        elif it.get("entity_type") in ("Face", "Geometry"):
                            walls.append(nm)
                    if walls:
                        cfg["zones"]["wall_zones"] = walls
                        synced.append("walls=%d个" % len(walls))
                try:
                    bl = call_bridge("list_bodies", {}, timeout=30)
                    bodies = [b for b in (bl.get("bodies") or []) if not b.get("suppressed")]
                    if bodies:
                        bname = (bodies[0].get("name") or "").split("\\")[-1].strip()
                        if bname:
                            cfg["zones"]["fluid_zone"] = bname
                            synced.append("fluid_zone=" + bname)
                except Exception:
                    pass
                cfg = _fs.save_fluent_config(APP_DIR, cfg)
                prev = _fs.preview_fluent_files(ROOT, cfg)
                return self._json({
                    "ok": True,
                    "synced": synced,
                    "mesh_elements": int((st or {}).get("elements") or 0),
                    "mesh_nodes": int((st or {}).get("nodes") or 0),
                    "config": cfg,
                    "preview": prev,
                    "metrics": prev.get("metrics") or {},
                })

            if path == "/api/fluent/preset":
                import fluent_setup as _fs
                body = self._body()
                act = (body.get("action") or "").strip().lower()
                if act == "save":
                    return self._json(_fs.save_user_preset(APP_DIR, body.get("name") or "", body.get("config") or {}))
                if act == "delete":
                    return self._json(_fs.delete_user_preset(APP_DIR, body.get("name") or ""))
                if act == "reset":
                    cfg = _fs.save_fluent_config(APP_DIR, _fs.default_config())
                    prev = _fs.preview_fluent_files(ROOT, cfg)
                    return self._json({"ok": True, "config": cfg, "preview": prev, "metrics": prev.get("metrics") or {}})
                return self._json({"ok": False, "error": "未知操作: " + act}, 400)

            if path == "/api/scdm/mesh_feedback":
                import scdm_feedback as _fb
                try:
                    n_len = int(self.headers.get("Content-Length") or 0)
                    raw_bytes = self.rfile.read(n_len) if n_len else b"{}"
                    raw_txt = raw_bytes.decode("utf-8", "replace").strip()
                    try:
                        payload = json.loads(raw_txt) if raw_txt else {}
                    except Exception:
                        payload = {"markdown": raw_txt, "source": "raw_text"}
                except Exception:
                    payload = {}
                return self._json(_fb.submit_feedback(APP_DIR, payload))

            if path == "/api/scdm/mesh_feedback/action":
                import scdm_feedback as _fb
                body = self._body()
                act = (body.get("action") or "").strip().lower()
                fid = (body.get("id") or "").strip()
                if act in ("mark_fixed", "fixed"):
                    return self._json(_fb.update_feedback(APP_DIR, fid, "fixed", body.get("note") or ""))
                if act in ("dismiss", "dismissed"):
                    return self._json(_fb.update_feedback(APP_DIR, fid, "dismissed", body.get("note") or ""))
                if act in ("reopen", "pending"):
                    return self._json(_fb.update_feedback(APP_DIR, fid, "pending", ""))
                if act == "delete":
                    return self._json(_fb.delete_feedback(APP_DIR, fid))
                if act == "clear":
                    return self._json(_fb.clear_feedback(APP_DIR, only_resolved=bool(body.get("only_resolved", False))))
                if act == "handoff":
                    sel_items = []
                    try:
                        sr = scdm_live_cmd("get_selection", {}, timeout=4.0,
                                           target_pid=int(body.get("target_pid") or 0))
                        if sr and sr.get("ok"):
                            sel_items = sr.get("items") or []
                    except Exception:
                        pass
                    r = _fb.build_feedback_handoff(
                        APP_DIR, fid,
                        model_path=(body.get("model") or "").strip(),
                        scdm_selection=sel_items)
                    try:
                        r["clipboard"] = bool(_set_clipboard(r.get("prompt_text") or ""))
                    except Exception:
                        r["clipboard"] = False
                    return self._json(r)
                if act == "auto_repair":
                    mode = (body.get("repair_mode") or "heal_slivers").strip().lower()
                    steps = ["tank_extract_fluid", "tank_named_selections"] if mode == "reextract_tank" else ["heal_slivers"]
                    mt = "tank" if mode == "reextract_tank" else (body.get("model_type") or "auto")
                    r = scdm_process_fix(
                        step_ids=steps,
                        model=(body.get("model") or "").strip(),
                        target_pid=int(body.get("target_pid") or 0),
                        timeout=float(body.get("timeout") or 240),
                        model_type=mt)
                    if r and r.get("ok") and fid:
                        msgs = "；".join([fl.get("msg") or "" for fl in (r.get("fix_logs") or []) if fl.get("msg")])
                        _fb.update_feedback(APP_DIR, fid, "fixed", msgs or "已在 SpaceClaim 自动修复并保存")
                    return self._json(r)
                return self._json({"ok": False, "error": "未知操作: " + act}, 400)

            if path == "/api/scdm/ai/handoff":
                import scdm_memory as _sm
                body = self._body()
                sel_items = body.get("scdm_selection")
                if sel_items is None:
                    try:
                        sr = scdm_live_cmd("get_selection", {}, timeout=4.0,
                                           target_pid=int(body.get("target_pid") or 0))
                        if sr and sr.get("ok"):
                            sel_items = sr.get("items") or []
                    except Exception:
                        sel_items = []
                r = _sm.build_ai_handoff(
                    APP_DIR,
                    user_idea=body.get("idea") or "",
                    model_path=(body.get("model") or "").strip(),
                    selected_issue=body.get("selected_issue"),
                    scdm_selection=sel_items or [],
                    diagnose_summary=body.get("diagnose_summary"))
                try:
                    r["clipboard"] = bool(_set_clipboard(r.get("prompt_text") or ""))
                except Exception:
                    r["clipboard"] = False
                r["scdm_selection"] = sel_items or []
                return self._json(r)

            if path == "/api/scdm/trim_column_tops":
                body = self._body()
                r = scdm_trim_column_tops(
                    model=(body.get("model") or body.get("doc_path") or "").strip(),
                    timeout=float(body.get("timeout") or 300))
                return self._json(r)

            if path == "/api/scdm/align_corner_columns":
                body = self._body()
                r = scdm_align_corner_columns(
                    model=(body.get("model") or body.get("doc_path") or "").strip(),
                    timeout=float(body.get("timeout") or 300))
                return self._json(r)

            if path == "/api/scdm/fix_top_plates":
                body = self._body()
                r = scdm_fix_top_plates(
                    model=(body.get("model") or body.get("doc_path") or "").strip(),
                    timeout=float(body.get("timeout") or 300),
                    restore_from=(body.get("restore_from") or "").strip())
                return self._json(r)

            if path == "/api/scdm/cut_openings":
                body = self._body()
                r = scdm_cut_openings(
                    model=(body.get("model") or "").strip(),
                    timeout=float(body.get("timeout") or 300))
                return self._json(r)

            if path == "/api/scdm/merge_tanks":
                body = self._body()
                r = scdm_merge_tanks(
                    model=(body.get("model") or "").strip(),
                    timeout=float(body.get("timeout") or 300))
                return self._json(r)

            if path == "/api/scdm/merge_walls":
                body = self._body()
                r = scdm_merge_walls(
                    model=(body.get("model") or "").strip(),
                    timeout=float(body.get("timeout") or 300))
                return self._json(r)

            if path == "/api/scdm/suppress":
                body = self._body()
                r = scdm_suppress(
                    model=(body.get("model") or "").strip(),
                    dims_list=body.get("dims_list") or [],
                    suppress=bool(body.get("suppress", True)),
                    hide=bool(body.get("hide", True)),
                    tol_mm=float(body.get("tol_mm") or 0.6),
                    timeout=float(body.get("timeout") or 300))
                return self._json(r)

            if path == "/api/scdm/scan":
                body = self._body()
                r = scdm_scan(model=(body.get("model") or "").strip(),
                              target_pid=int(body.get("target_pid") or 0),
                              timeout=float(body.get("timeout") or 300),
                              force=bool(body.get("force", False)))
                return self._json(r)

            if path == "/api/scdm/batch":
                body = self._body()
                r = scdm_batch(op=body.get("op") or "all",
                               model=(body.get("model") or "").strip(),
                               tol_mm=body.get("tol_mm") or 1.0,
                               max_gap_mm=body.get("max_gap_mm") or 3.0,
                               whitelist=body.get("whitelist") or [],
                               timeout=float(body.get("timeout") or 900),
                               target_pid=int(body.get("target_pid") or 0))
                return self._json(r)

            if path == "/api/scdm/connect":
                return self._json(scdm_connect_auto())

            if path == "/api/scdm/command":
                return self._json(scdm_connect())

            if path == "/api/scdm/op":
                body = self._body()
                op = body.get("op") or ""
                payload = body.get("payload") or {}
                if not scdm_state().get("online"):
                    return self._json({"ok": False, "offline": True,
                                       "error": "SpaceClaim 代理未运行：请在 SpaceClaim 的 Scripting 面板加载 scdm_agent.py"})
                return self._json(call_scdm(op, payload,
                                            timeout=float(body.get("timeout") or 180)))

            if path == "/api/agent/reload":
                body = self._body()
                try:
                    _pid_r = int(body.get("pid") or target_pid())
                except Exception:
                    _pid_r = target_pid()
                if not _pid_r:
                    return self._json({"ok": False, "error": "没有目标实例"})
                # 先移除注册文件，强制走一次真正的 Ctrl+F5 重载
                try:
                    _rf = os.path.join(IPC_DIR, "agents", "%d.json" % int(_pid_r))
                    if os.path.isfile(_rf):
                        os.remove(_rf)
                except Exception:
                    pass
                _r = _mech_auto_connect(_pid_r)
                return self._json({"ok": bool(_r.get("ok")),
                                   "pid": _pid_r, "stage": _r.get("stage"),
                                   "error": _r.get("error"),
                                   "message": "已重新加载代理" if _r.get("ok") else "自动加载未成功，请手动 Ctrl+F5"})

            if path == "/api/agent/select":
                body = self._body()
                try:
                    _pid_sel = int(body.get("pid"))
                    _TARGET["pid"] = _pid_sel
                    _target_save(_pid_sel)
                except Exception:
                    return self._json({"ok": False, "error": "pid 无效"})
                return self._json({"ok": True, "target": _TARGET["pid"],
                                   "agents": agents_list()})

            if path == "/api/lock":
                body = self._body()
                cfg = load_config()
                cats = cfg.setdefault("locked_cats", [])
                cat = (body.get("cat") or "").strip()
                on = bool(body.get("locked"))
                if on and cat not in cats:
                    cats.append(cat)
                elif (not on) and cat in cats:
                    cats.remove(cat)
                cfg["locked_cats"] = cats
                save_config(cfg)
                try:
                    _flags_set("locked_cats", cats)
                    cache_invalidate()
                    _warm_categories()
                except Exception:
                    pass
                return self._json({"ok": True, "locked_cats": cats})

            if path == "/api/ungroup":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                names = body.get("names") or ["*"]
                r = call_bridge("ungroup_folders", {"names": names}, timeout=1800)
                return self._json(r)

            if path == "/api/group_restore":
                sys.path.insert(0, APP_DIR)
                import geo_recognize
                return self._json(geo_recognize.restore_last())

            if path == "/api/group_delete":
                body = self._body()
                sys.path.insert(0, APP_DIR)
                import geo_recognize
                lb = call_bridge("list_bodies", timeout=300)
                rec = geo_recognize.recognize(lb.get("bodies") or [], kb_extra_rules())
                r = geo_recognize.delete_group(body.get("name"),
                                               rec.get("groups") or {})
                return self._json(r)

            if path == "/api/group_rename":
                body = self._body()
                sys.path.insert(0, APP_DIR)
                import geo_recognize
                lb = call_bridge("list_bodies", timeout=300)
                rec = geo_recognize.recognize(lb.get("bodies") or [], kb_extra_rules())
                r = geo_recognize.rename_group(body.get("from"), body.get("to"),
                                               rec.get("groups") or {})
                return self._json(r)

            if path == "/api/group_new":
                body = self._body()
                sys.path.insert(0, APP_DIR)
                import geo_recognize
                return self._json(geo_recognize.add_group(body.get("name")))

            if path == "/api/body_move":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                name = (body.get("body") or "").strip()
                to = (body.get("to") or "").strip()
                if not name or not to:
                    return self._json({"ok": False, "error": "参数不完整"})
                bodies = _bodies_once()
                bid = None
                for b in bodies:
                    if b.get("name") == name:
                        bid = b.get("id")
                        break
                if bid is None:
                    return self._json({"ok": False, "error": "找不到该体"})
                ov, _src = _ovr_load()
                ov[str(bid)] = to
                _ovr_save(ov)
                return self._json({"ok": True, "body": name, "id": bid, "to": to,
                                   "overrides": len(ov)})

            if path == "/api/body_move_reset":
                sys.path.insert(0, APP_DIR)
                import geo_recognize
                geo_recognize.clear_overrides()
                _ovr_save({})
                cache_invalidate()
                return self._json({"ok": True})

            if path == "/api/regroup":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                return self._json(regroup_by_name(dry=bool(body.get("dry"))))

            if path == "/api/scan_apply":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                try:
                    _guard = ensure_target_front(strict=True)
                except Exception:
                    _guard = {"ok": True}
                if not _guard.get("ok"):
                    return self._json({
                        "ok": False, "blocked": True,
                        "error": _guard.get("error") or "目标实例不在前台",
                        "front_pid": _guard.get("front_after"),
                        "target_pid": target_pid()})
                # 1) 纯几何识别（不看名字）
                lb = call_bridge("list_bodies", timeout=300)
                if not lb.get("ok"):
                    return self._json({"ok": False, "error": lb.get("error") or "读不到体"})
                sys.path.insert(0, APP_DIR)
                import geo_recognize
                # 与「① 扫描」用同一来源，避免两边不一致
                _sg = scan_groups()
                if not _sg.get("ok"):
                    return self._json({"ok": False,
                                       "error": _sg.get("error") or "扫描失败"})
                groups = dict(_sg.get("groups") or {})
                if not groups:
                    return self._json({"ok": False, "error": "分组结果为空"})

                # 安全闸：分组数过少 / 覆盖体数不符 → 拒绝落地（避免把模型并成"未分组"）
                _lb_n = len(lb.get("bodies") or [])
                _sum_n = sum(len(v) for v in groups.values())
                if len(groups) < 2 or _sum_n != _lb_n:
                    return self._json({
                        "ok": False,
                        "error": ("扫描结果异常（%d 组 / %d 体，模型有 %d 体），"
                                  "已中止，未改动模型。请先点①扫描确认结果。"
                                  % (len(groups), _sum_n, _lb_n)),
                        "groups": len(groups), "covered": _sum_n, "bodies": _lb_n})

                # 剔除成员名在模型里不存在的组（知识包残留旧体名等）
                _allnames = set(b.get("name") for b in (lb.get("bodies") or []))
                _dropped = {}
                _clean = {}
                for _g, _ns in groups.items():
                    _keep = [n for n in _ns if n in _allnames]
                    if _keep:
                        if len(_keep) != len(_ns):
                            _dropped[_g] = len(_ns) - len(_keep)
                        _clean[_g] = _keep
                groups = _clean
                if not groups:
                    return self._json({"ok": False, "error": "分组结果为空（成员都不存在）"})

                out = {"ok": True, "renamed": 0, "geom_groups": 0, "errors": [],
                       "group_count": len(groups),
                       "total": _sg.get("total") or len(_allnames),
                       "source": _sg.get("source")}
                if _dropped:
                    out["dropped_members"] = _dropped
                    out["errors"].append(
                        "以下分组的部分成员在模型里不存在，已忽略：%s"
                        % ", ".join("%s(%d)" % (k, v)
                                    for k, v in list(_dropped.items())[:6]))
            
                # 2) 重命名：部位_序号（已符合命名的不动）
                if body.get("rename"):
                    items = []
                    for g, names in groups.items():
                        # 「其他」「未分组」里的体不改名（用户要求）
                        if g in ("其他", "未分组"):
                            continue
                        for n in names:
                            items.append({"body": n, "group": g})
                    rr = call_bridge("rename_bodies", {"mode": "prefix", "items": items},
                                     timeout=1800)
                    out["renamed"] = rr.get("count") or 0
                    out["rename_skipped"] = len(rr.get("skipped") or [])
                    if rr.get("failed"):
                        out["errors"].extend(rr["failed"][:5])
            
                    # 名字变了 → 重新扫描一次，保证分组用的是新名字（list_bodies 只调一次）
                    try:
                        _sg2 = scan_groups()
                        if _sg2.get("groups"):
                            _lb2 = call_bridge("list_bodies", timeout=300)
                            _names2 = set(b.get("name") for b in (_lb2.get("bodies") or []))
                            groups = {g: [n for n in ns if n in _names2]
                                      for g, ns in _sg2["groups"].items()}
                            groups = {g: ns for g, ns in groups.items() if ns}
                    except Exception:
                        pass
            
                # 解散前先记下当前分组（失败可回滚）
                _before = _snapshot_groups()
                out["snapshot_groups"] = len(_before)
                try:
                    call_bridge("ungroup_folders", {"names": ["*"]},
                                timeout=1800)
                    out["cleared"] = True
                except Exception as e:
                    out["errors"].append("清空旧分组失败: %s" % str(e)[:80])

                # 3) 在 Geometry 树里建分组（已存在的会自动跳过）
                if body.get("geom_group", True):
                    items = [{"group": g, "bodies": ns} for g, ns in groups.items() if ns]
                    gg = call_bridge("group_geometry", {"items": items}, timeout=3600)
                    out["geom_groups"] = len(gg.get("groups") or [])
                    out["geom_skipped"] = len(gg.get("skipped") or [])
                    if gg.get("failed"):
                        out["errors"].extend(gg["failed"][:5])

                    # 建完核对：缺组/成员不一致 → 重试一次 → 仍不行就回滚
                    _failed_groups = set()
                    for _m in (gg.get("failed") or []):
                        try:
                            _failed_groups.add(str(_m).split(":")[0].strip())
                        except Exception:
                            pass
                    _want = {g: ns for g, ns in groups.items()
                             if ns and g not in _failed_groups}
                    _bad = _verify_groups(_want)
                    if _bad:
                        out["verify_failed"] = _bad[:8]
                        try:
                            _items = [{"group": g, "bodies": ns}
                                      for g, ns in groups.items() if ns]
                            call_bridge("group_geometry", {"items": _items},
                                        timeout=3600)
                            _bad2 = _verify_groups(
                                {g: ns for g, ns in groups.items() if ns})
                        except Exception:
                            _bad2 = _bad
                        if _bad2:
                            out["errors"].append(
                                "分组重建未通过校验，已尝试回滚到原分组")
                            _rb = _restore_groups(_before)
                            out["rollback"] = _rb
                        else:
                            out["verify_failed"] = []
                            out["retried"] = True
            
                # 4) 自动保存（防崩溃丢结果）并失效 3D 体名缓存
                try:
                    cache_invalidate()
                except Exception:
                    pass
                try:
                    _m3d = os.path.join(IPC_DIR, "mech_3d_latest.bin")
                    if os.path.isfile(_m3d):
                        os.remove(_m3d)
                except Exception:
                    pass
                out["saved"] = safe_save("scan_apply")
                return self._json(out)

            if path == "/api/set_materials":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                body = self._body()
                res = call_bridge("set_materials", body, timeout=120)
                if res.get("ok"):
                    try:
                        cache_invalidate()
                    except Exception:
                        pass
                return self._json(res)

            if path == "/api/material_library/save":
                body = self._body()
                items = body.get("materials") if isinstance(body.get("materials"), list) else [body]
                lib = upsert_material_library(items)
                return self._json({"ok": True, "library": lib})

            if path == "/api/material_library/delete":
                body = self._body()
                nm = str(body.get("name") or "").strip()
                if not nm:
                    return self._json({"ok": False, "error": "缺少材料名称"})
                lib = delete_material_from_library(nm)
                return self._json({"ok": True, "library": lib})

            if path == "/api/material_library/import_from_mech":
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                pr = call_bridge("read_wb_material_props", {}, timeout=30)
                if not pr.get("ok"):
                    return self._json({"ok": False, "error": pr.get("error") or "读取工程材料失败"})
                raw_mats = [m for m in (pr.get("materials") or []) if m.get("name") and m["name"].lower() != "structural steel"]
                lib = upsert_material_library(raw_mats) if raw_mats else load_material_library()
                return self._json({"ok": True, "imported": [m["name"] for m in raw_mats], "library": lib})

            if path == "/api/wb/add_materials":
                body = self._body()
                items = body.get("materials") if isinstance(body.get("materials"), list) else [body]
                clean_items = [x for x in (_norm_mat_item(i) for i in items) if x]
                if not clean_items:
                    return self._json({"ok": False, "error": "请填写有效的材料名称"})
                # 自动保存到本地持久化常用材料库，方便下次一键添加
                save_flag = body.get("save_to_library", True)
                lib = upsert_material_library(clean_items) if save_flag else load_material_library()
                if not bridge_alive():
                    return self._json({
                        "ok": False,
                        "saved_to_library": bool(save_flag),
                        "library": lib,
                        "error": "材料已保存到本地常用库，但当前 Mechanical 桥接未连接，无法写入 Workbench Engineering Data",
                    })
                # 透传 overwrite 标记
                ov_map = {str(i.get("name") or "").strip().lower(): bool(i.get("overwrite", False)) for i in items if isinstance(i, dict)}
                payload_mats = []
                for it in clean_items:
                    d = dict(it)
                    d["overwrite"] = ov_map.get(it["name"].lower(), bool(body.get("overwrite", False)))
                    payload_mats.append(d)
                res = call_bridge("add_wb_materials", {"materials": payload_mats}, timeout=90)
                if res.get("ok"):
                    try:
                        cache_invalidate()
                    except Exception:
                        pass
                res["library"] = lib
                res["saved_to_library"] = bool(save_flag)
                return self._json(res)

            if path == "/api/op":
                body = self._body()
                op = body.get("op") or ""
                payload = body.get("payload") or {}
                is_async = bool(body.get("async"))
                _ran_on = None
                if op in MUTATING_OPS:
                    try:
                        _guard = ensure_target_front(strict=True)
                    except Exception:
                        _guard = {"ok": True}
                    if not _guard.get("ok"):
                        return self._json({
                            "ok": False, "blocked": True,
                            "error": _guard.get("error") or "目标实例不在前台",
                            "front_pid": _guard.get("front_after"),
                            "target_pid": target_pid()})
                    try:
                        _tp = target_pid()
                        _pn, _pp = _project_of_pid(_tp)
                        _ran_on = {"pid": _tp, "project": _pn}
                    except Exception:
                        _ran_on = {"pid": target_pid()}
                if not bridge_alive():
                    return self._json({"ok": False, "bridge_offline": True,
                                       "error": "桥接代理未运行（bridge_agent.py）"})

                def _persist_apply_cfg(pl):
                    try:
                        cfg = load_config()
                        if pl.get("settings"):
                            st_cfg = dict(cfg.get("settings") or {})
                            st_cfg.update(pl["settings"])
                            cfg["settings"] = st_cfg
                        if pl.get("sizes"):
                            sz_cfg = dict(cfg.get("sizes") or {})
                            sz_cfg.update(pl["sizes"])
                            cfg["sizes"] = sz_cfg
                        if pl.get("methods"):
                            md_cfg = dict(cfg.get("methods") or {})
                            md_cfg.update(pl["methods"])
                            cfg["methods"] = md_cfg
                        save_config(cfg)
                    except Exception:
                        pass

                # apply：过滤无效的 <=0 数值全局参数，避免把 Mechanical 冲回 0 [m]
                if op == "apply" and isinstance(payload, dict):
                    _raw_st = payload.get("settings")
                    if isinstance(_raw_st, dict):
                        _clean_st = {}
                        for _k, _v in _raw_st.items():
                            if _k in ("ElementSize", "MinimumSize",
                                      "DefeatureTolerance", "CurvatureNormalAngle"):
                                try:
                                    _fv = float(_v)
                                    if _fv > 0:
                                        _clean_st[_k] = _fv
                                except Exception:
                                    pass
                            else:
                                _clean_st[_k] = _v
                        payload = dict(payload)
                        payload["settings"] = _clean_st

                def _run_op_sync():
                    # apply：先把"类别->体"用 Geometry 分组（或单储罐识别结果）翻译成 plan，再用可靠接口建控制项
                    if op == "apply":
                        try:
                            _sz = (payload or {}).get("sizes") or {}
                            _mtd = (payload or {}).get("methods") or {}
                            _div = (payload or {}).get("divisions") or {}
                            if _sz or _mtd:
                                _gg = call_bridge("geom_groups", timeout=180)
                                _byg = {}
                                for _g in (_gg.get("groups") or []):
                                    _byg[_g.get("name")] = _g.get("bodies") or []
                                # 单储罐模式下未建 Geometry 文件夹时，用单储罐几何识别结果映射类别->体
                                _is_tank = (current_mode() == "tank")
                                if _is_tank and any(
                                        k not in _byg for k in (set(_sz.keys()) | set(_mtd.keys()))):
                                    try:
                                        _sg_t = scan_groups()
                                        if _sg_t.get("ok"):
                                            for _c, _blist in (_sg_t.get("groups") or {}).items():
                                                if _c and _blist and not _byg.get(_c):
                                                    _byg[_c] = list(_blist)
                                    except Exception:
                                        pass
                                # 已有控制项的类别 -> 改原控制项；没有的 -> 才新建
                                _existing = set()
                                try:
                                    _rp = call_bridge("read_plan", timeout=120)
                                    if not _rp.get("ok"):
                                        return {
                                            "ok": False, "busy": bool(_rp.get("busy")),
                                            "error": "读不到现有控制项清单，已中止（避免建出重复/空控制项）：%s"
                                                     % (_rp.get("error") or "")}
                                    for _c in (_rp.get("controls") or []):
                                        _nm = (_c.get("name") or "").strip()
                                        for _pre in ("SIZE_FIX_", "SIZE_",
                                                     "METHOD_", "SWEEP_", "SHELL_"):
                                            if _nm.startswith(_pre):
                                                _nm = _nm[len(_pre):]
                                                break
                                        if _nm:
                                            _existing.add(_nm)
                                except Exception:
                                    pass

                                _names = set(_sz.keys()) | set(_mtd.keys())
                                _plan = []
                                _plan_cats = set()
                                for _n in _names:
                                    # 单储罐模式全部走 controls_from_plan（支持新建和更新尺寸+方法，不依赖集装箱识别）
                                    if (not _is_tank) and (_n in _existing):
                                        continue          # 集装箱模式已存在 -> 走 apply 修改
                                    _bs = _byg.get(_n) or []
                                    if not _bs:
                                        continue
                                    _item = {"category": _n,
                                             "bodies": _bs,
                                             "size": _sz.get(_n),
                                             "method": _mtd.get(_n) or "Automatic"}
                                    if _div.get(_n):
                                        _item["divisions"] = _div.get(_n)
                                    _plan.append(_item)
                                    _plan_cats.add(_n)
                                if _plan:
                                    _cr = call_bridge("controls_from_plan",
                                                      {"plan": _plan}, timeout=3600)
                                    _payload2 = dict(payload or {})
                                    _payload2["sizes"] = dict((k, v) for k, v in _sz.items()
                                                              if k in _existing and k not in _plan_cats)
                                    _payload2["methods"] = dict((k, v) for k, v in _mtd.items()
                                                                if k in _existing and k not in _plan_cats)
                                    _res2 = call_bridge("apply", _payload2, timeout=600)
                                    _res2["plan_created"] = len(_cr.get("created") or [])
                                    _res2["plan_detail"] = _cr.get("created") or []
                                    _res2["plan_methods"] = _cr.get("methods") or []
                                    _res2.setdefault("settings", [])
                                    _res2.setdefault("errors", [])
                                    _res2["errors"].extend((_cr.get("errors") or [])[:5])
                                    _res2["sizes"] = list(_plan_cats | set(_res2.get("sizes") or []))
                                    _res2["saved"] = safe_save("apply")
                                    if _res2.get("ok"):
                                        _persist_apply_cfg(payload or {})
                                    if _ran_on and isinstance(_res2, dict):
                                        _res2["ran_on"] = _ran_on
                                    try:
                                        cache_invalidate()
                                    except Exception:
                                        pass
                                    return _res2
                        except Exception:
                            pass

                    # mesh 之前先记下"当前失败集合"（用来对比效果）
                    if op == "mesh":
                        try:
                            st0 = call_bridge("status", timeout=20)
                            _remember_failed(st0)
                        except Exception:
                            pass

                    res = call_bridge(op, payload)

                    # 记住这次应用的动作（供经验库归因 & 持久化配置）
                    if op == "apply" and res.get("ok"):
                        _persist_apply_cfg(payload or {})
                        try:
                            favorite_bump_uses(payload.get("sizes") or {},
                                               payload.get("methods") or {})
                        except Exception:
                            pass
                        act = {"type": "apply"}
                        if payload.get("sizes"):
                            act["sizes"] = payload.get("sizes")
                        if payload.get("methods"):
                            act["methods"] = payload.get("methods")
                        if payload.get("settings"):
                            act["settings"] = payload.get("settings")
                        _EXP["last_action"] = act
                        _EXP["last_action_ts"] = time.time()

                    # mesh 之后：对比并记录经验
                    if op == "mesh" and res.get("ok"):
                        try:
                            new_failed = [b.get("name") for b in (res.get("failed_bodies") or [])]
                            info = _record_mesh_experience(new_failed)
                            res["experience"] = info
                            _EXP["failed_before"] = set(new_failed)
                        except Exception:
                            pass
                    if _ran_on and isinstance(res, dict):
                        res["ran_on"] = _ran_on
                    try:
                        if op in MUTATING_OPS or op in ("mesh", "apply", "fix_failed"):
                            cache_invalidate()
                    except Exception:
                        pass
                    return res

                if is_async:
                    jid = _start_async_job(op, _run_op_sync)
                    return self._json({"ok": True, "async": True, "job_id": jid,
                                       "op": op, "status": "running"})
                return self._json(_run_op_sync())

            if path == "/api/kb/capture":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                return self._json(kb_capture(body.get("name") or ""))

            if path == "/api/kb/apply":
                body = self._body()
                return self._json(kb_apply_pack(body.get("name") or ""))

            if path == "/api/kb/toggle":
                body = self._body()
                return self._json(kb_toggle(body.get("name") or "",
                                            bool(body.get("on"))))

            if path == "/api/kb/delete":
                body = self._body()
                return self._json(kb_delete(body.get("name") or ""))

            if path == "/api/favorites/save":
                body = self._body()
                r = favorite_save(body.get("name") or "",
                                  body.get("sizes") or {}, body.get("methods") or {})
                r["items"] = favorites_list()
                return self._json(r)

            if path == "/api/favorites/delete":
                body = self._body()
                ok = favorite_delete(body.get("name") or "")
                return self._json({"ok": ok, "items": favorites_list()})

            if path == "/api/favorites/rename":
                body = self._body()
                ok = favorite_rename(body.get("from") or body.get("name") or "",
                                     body.get("to") or body.get("new") or "")
                return self._json({"ok": ok, "items": favorites_list()})

            if path == "/api/thin":
                body = self._body()
                cat = (body.get("cat") or "").strip()
                on = bool(body.get("thin"))
                cfg = load_config()
                d, _ok = _flags_load()
                cats = list(d["thin_cats"] if "thin_cats" in d
                            else _flags_get(cfg, "thin_cats"))
                off = list(d["thin_off"] if "thin_off" in d
                           else _flags_get(cfg, "thin_off"))
                methods = cfg.setdefault("methods", {})
                divs = cfg.setdefault("thin_divisions", {})
                if on:
                    if cat and cat not in cats:
                        cats.append(cat)
                    off = [x for x in off if x != cat]
                    methods[cat] = "Sweep"
                    divs[cat] = 2
                else:
                    cats = [x for x in cats if x != cat]
                    if cat and cat not in off:
                        off.append(cat)
                    methods[cat] = "Automatic"
                    divs.pop(cat, None)
                cfg["methods"] = methods
                cfg["thin_divisions"] = divs
                save_config(cfg)
                d["thin_cats"] = cats
                d["thin_off"] = off
                _flags_save(d)
                try:
                    cache_invalidate()
                    _warm_categories()
                except Exception:
                    pass
                return self._json({"ok": True, "thin_cats": cats,
                                   "thin_off": off,
                                   "methods": methods, "divisions": divs})

            if path == "/api/clear":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "bridge_offline": True,
                                       "error": "桥接代理未运行"})
                res = call_bridge("clear_all", timeout=120)
                if res.get("ok"):
                    cfg = load_config()
                    cfg["sizes"] = dict(DEFAULT_SIZES)
                    cfg["methods"] = {}
                    cfg["advanced"] = {}
                    save_config(cfg)
                    res["config_reset"] = True
                    try:
                        cache_invalidate()
                    except Exception:
                        pass
                return self._json(res)

            if path == "/api/ai":
                body = self._body()
                status = body.get("status")
                if status is None:
                    if not bridge_alive():
                        status = {"ok": False}
                    else:
                        status = call_bridge("status", timeout=30)
                quality = body.get("quality") or ""
                mode = current_mode()
                tq = _evaluate_tank_quality(status) if mode == "tank" else None
                sys.path.insert(0, APP_DIR)
                import ai_engine
                return self._json({"ok": True,
                                   "analysis": ai_engine.analyze(
                                       status, quality, APP_DIR,
                                       mode=mode, tank_quality=tq)})

            if path == "/api/params":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "bridge_offline": True,
                                       "error": "桥接代理未运行"})
                cat = body.get("category") or ""
                api = body.get("api") or ""
                value = body.get("value")
                if not api:
                    return self._json({"ok": False, "error": "缺少 api"})
                res = call_bridge("set_param",
                                  {"category": cat, "api": api, "value": value},
                                  timeout=60)
                if res.get("ok"):
                    cfg = load_config()
                    adv = cfg.setdefault("advanced", {})
                    adv.setdefault(cat, {})[api] = value
                    save_config(cfg)
                return self._json(res)

            if path == "/api/body_fix":
                body = self._body()
                if not bridge_alive():
                    return self._json({"ok": False, "error": "桥接代理未运行"})
                return self._json(call_bridge("fix_body", body, timeout=300))

            if path == "/api/config":
                body = self._body()
                cfg = load_config()
                cfg.update({k: v for k, v in body.items()
                            if k in ("sizes", "methods", "settings", "budget_nodes")})
                if "llm" in body and isinstance(body["llm"], dict):
                    cfg["llm"].update(body["llm"])
                save_config(cfg)
                try:
                    cache_invalidate()
                except Exception:
                    pass
                return self._json({"ok": True, "config": cfg})

            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception:
            return self._json({"ok": False, "error": traceback.format_exc()}, 500)

    # ---------- 静态文件 ----------
    def _static(self, rel: str):
        rel = rel.replace("\\", "/").lstrip("/")
        full = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not full.startswith(STATIC_DIR) or not os.path.isfile(full):
            return self._json({"ok": False, "error": "static not found: " + rel}, 404)
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".json": "application/json; charset=utf-8",
        }.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype)


def main():
    os.makedirs(IPC_DIR, exist_ok=True)
    os.makedirs(STATIC_DIR, exist_ok=True)
    # 兼容 pythonw.exe 无控制台启动：将 None 的 stdout/stderr 重定向到日志，避免 traceback 写 None 崩溃
    if sys.stdout is None or sys.stderr is None:
        try:
            _log_f = open(os.path.join(IPC_DIR, "server_boot.log"), "a", encoding="utf-8", buffering=1)
            if sys.stdout is None:
                sys.stdout = _log_f
            if sys.stderr is None:
                sys.stderr = _log_f
        except Exception:
            pass
    if not os.path.isfile(CFG_PATH):
        save_config(load_config())

    # 后台监视器：记录网格失败体 & 自动检查更新 SpaceClaim 实时插件 DLL
    try:
        t = threading.Thread(target=monitor_loop, daemon=True)
        t.start()
        threading.Thread(target=_ensure_scdm_addin_built, daemon=True).start()
    except Exception:
        pass

    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://{HOST}:{PORT}"
    print("=" * 66)
    print("  MeshKit AI  —  ANSYS 网格智能助手")
    print("=" * 66)
    print(f"  界面地址: {url}")
    print(f"  工程目录: {ROOT}")
    print()
    print("  提示：先打开 Mechanical，在 Scripting 面板运行")
    print('        execfile("D:/ai/meshkit/app/bridge_agent.py")')
    print("=" * 66)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


def _boot_warm():
    time.sleep(5)
    try:
        _warm_cache()
    except Exception:
        pass


# 不在启动时自动预热：Mechanical 刚起来时连续命令容易引起闪退
# （需要时页面会自行触发首次读取）


if __name__ == "__main__":
    main()
