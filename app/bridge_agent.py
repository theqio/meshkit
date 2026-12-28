# -*- coding: utf-8 -*-
"""
bridge_agent.py —— 运行在 ANSYS Mechanical 内部的桥接代理（IronPython 2.7）

作用：让外部 AI 软件（本地网页应用）能实时读取模型状态、下发命令。

原理：
    Mechanical 里用 DispatcherTimer 每 1 秒在 **UI 线程**轮询命令文件
        <IPC>/cmd.json     ← 外部写入
        <IPC>/result.json  ← 本代理写回
    用 UI 线程执行，避免跨线程调用 Mechanical API 导致崩溃。

安装（只需一次，每次重启 Mechanical 后要重新执行）：
    在 Mechanical 的 Automation → Scripting 里粘贴：
        execfile("D:/ai/meshkit/app/bridge_agent.py")
    Ctrl+F5 运行，看到 "[bridge] 已启动" 即成功。

支持的命令（cmd.json 里 op 字段）：
    ping                          连通性测试
    status                        模型状态：单位/设置/单元节点数/体状态/控制项
    apply                         应用全局设置与类别尺寸（参数见 payload）
    mesh                          清空并重新生成网格
    fix_failed                    自动修复失败体（减半尺寸 + 重划，最多 N 轮）
    quality                       质量报告
    exec                          执行指定脚本
"""
from __future__ import division

import codecs
import json
import os
import sys
import time
import traceback

# ---- 安装目录自动定位（兼容中文路径、多机安装目录、IronPython 2.7 / CPython 3）----
def _exec_py_file(path, ns):
    f = open(path, "rb")
    try:
        raw = f.read()
    finally:
        f.close()
    if raw.startswith(codecs.BOM_UTF8):
        raw = raw[len(codecs.BOM_UTF8):]
    code = compile(raw, "bridge_agent.py", "exec")
    exec(code, ns)


def _resolve_root():
    cands = []
    try:
        ov = globals().get("MESHKIT_ROOT_OVERRIDE")
        if ov:
            cands.append(ov)
    except Exception:
        pass
    try:
        env = os.environ.get("MESHKIT_ROOT")
        if env:
            cands.append(env)
    except Exception:
        pass
    try:
        cands.append(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
    except Exception:
        pass
    try:
        local_app = os.environ.get("LOCALAPPDATA") or u""
        if local_app:
            cands.append(os.path.join(local_app, "MeshKit AI"))
        home = os.path.expanduser("~")
        if home:
            cands.append(os.path.join(home, ".gemini", "antigravity", "scratch", "meshkit"))
    except Exception:
        pass
    try:
        cands.append(os.getcwd())
        cands.append(os.path.join(os.getcwd(), "meshkit"))
    except Exception:
        pass
    for c in cands:
        try:
            if c and os.path.isdir(os.path.join(c, "app")):
                return c
        except Exception:
            continue
    return r"D:\ai\meshkit"


ROOT = _resolve_root()
IPC_DIR = os.path.join(ROOT, "app", "ipc")
AGENT_PID = os.getpid()
AGENTS_DIR = os.path.join(IPC_DIR, "agents")
try:
    os.makedirs(AGENTS_DIR)
except Exception:
    pass
CMD_PATH = os.path.join(IPC_DIR, "cmd_%d.json" % AGENT_PID)
RES_PATH = os.path.join(IPC_DIR, "result_%d.json" % AGENT_PID)
REG_PATH = os.path.join(AGENTS_DIR, "%d.json" % AGENT_PID)
STATE_PATH = os.path.join(IPC_DIR, "bridge_state.json")
# ROOT 已在文件开头自动定位
AGENT_VERSION = u"2026-12-26.1"   # 每次改代理代码都要改这里，用来确认是否已重载
_AGENT_FILE = os.path.join(ROOT, "app", "bridge_agent.py")
try:
    _AGENT_MTIME = os.path.getmtime(_AGENT_FILE)
except Exception:
    _AGENT_MTIME = 0.0

# 允许的类别尺寸上下限（mm）
SIZE_MIN = 2.0
SIZE_MAX = 60.0

_keep = globals().get("_keep") or []          # 持有 timer 引用，防止被 GC（重载时保持幂等）
_busy = globals().get("_busy") or []          # 简单重入保护
_hb = globals().get("_hb") or [0.0]           # 心跳时间戳

CANCEL_PATH = os.path.join(IPC_DIR, "cancel.flag")
PROGRESS_PATH = os.path.join(IPC_DIR, "progress.json")


def _clear_cancel():
    try:
        if os.path.isfile(CANCEL_PATH):
            os.remove(CANCEL_PATH)
    except Exception:
        pass


def _cancelled():
    """用户点"停止"后，服务器会写这个文件"""
    try:
        return os.path.isfile(CANCEL_PATH)
    except Exception:
        return False


def _progress(op, step, done=None, total=None, note=u""):
    try:
        _write_json(PROGRESS_PATH, {
            "op": op, "step": step, "done": done, "total": total,
            "note": note, "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
    except Exception:
        pass


# ============================================================================
#  基础 IO
# ============================================================================
def _read_json(path):
    if not os.path.isfile(path):
        return None
    try:
        f = codecs.open(path, "r", encoding="utf-8")
        try:
            return json.loads(f.read())
        finally:
            f.close()
    except Exception:
        return None


def _write_json(path, obj):
    tmp = path + ".tmp"
    try:
        f = codecs.open(tmp, "w", encoding="utf-8")
        try:
            f.write(json.dumps(obj, ensure_ascii=False, default=str))
        finally:
            f.close()
        if os.path.isfile(path):
            os.remove(path)
        os.rename(tmp, path)
        return True
    except Exception:
        return False


def _tail(text, n=3000):
    t = text or u""
    return t[-n:]


# ============================================================================
#  取对象
# ============================================================================
def _extapi():
    return globals().get("ExtAPI")


def _model():
    return _extapi().DataModel.Project.Model


def _mesh():
    return _model().Mesh


def _num(v):
    """Quantity / 字符串 / 数字 -> float（先按显示字符串解析，再退回 .Value）"""
    if v is None:
        return 0.0
    try:
        return float(v)
    except Exception:
        pass
    try:
        s = _txt(v).strip()
        if s:
            return float(s.split()[0])
    except Exception:
        pass
    try:
        return float(v.Value)
    except Exception:
        return 0.0


def _safe(obj, attr, default=None):
    try:
        return getattr(obj, attr)
    except Exception:
        return default


def _counts():
    """单元/节点数：本版本必须用 Mesh.Elements / Mesh.Nodes（MeshData 不可靠）"""
    mesh = _mesh()
    return (int(_num(_safe(mesh, "Elements", 0))),
            int(_num(_safe(mesh, "Nodes", 0))))


_EXTRA_BODIES = {}


def _bodies():
    """所有体：常规递归 + 分组文件夹（可嵌套）里的体，按名字去重"""
    out, seen = [], set()

    def cat_of(o):
        try:
            return _txt(o.DataModelObjectCategory)
        except Exception:
            return u""

    def add(lst):
        for b in lst:
            c = cat_of(b)
            if "Body" not in c:
                continue
            nk = u"n:" + _txt(_safe(b, "Name", u""))
            if nk in seen:
                continue
            seen.add(nk)
            out.append(b)

    def bodies_in(node):
        acc = []
        try:
            kids = list(node.Children)
        except Exception:
            kids = []
        for k in kids:
            c = cat_of(k)
            if "Body" in c:
                acc.append(k)
            elif "Part" in c:
                try:
                    bs = [x for x in k.Children if "Body" in cat_of(x)]
                except Exception:
                    bs = []
                if bs:
                    acc.extend(bs)
                else:
                    acc.append(k)      # 没有体的 Part 也保留，避免漏
            elif "roupingFolder" in c:
                acc.extend(bodies_in(k))
        return acc

    def walk(nodes):
        for x in nodes:
            c = cat_of(x)
            if "roupingFolder" in c:
                add(bodies_in(x))
            else:
                try:
                    kids = list(x.Children)
                except Exception:
                    kids = []
                if kids:
                    walk(kids)

    try:
        geo = _model().Geometry
    except Exception:
        return []

    try:
        from Ansys.Mechanical.DataModel.Enums import DataModelObjectCategory as cats
        add(list(geo.GetChildren(cats.Body, True)))
    except Exception:
        pass

    try:
        walk(list(geo.Children))
    except Exception:
        pass

    # 追加由分组扫描发现的体（嵌套文件夹里的）
    try:
        for _n, _o in list(_EXTRA_BODIES.items()):
            out.append(_o)
    except Exception:
        pass

    # 补充：遍历所有 Part，把其中的体都收进来（最不容易漏）
    try:
        from Ansys.Mechanical.DataModel.Enums import DataModelObjectCategory as _cats3
        _geo3 = _model().Geometry
        for _part in _geo3.GetChildren(_cats3.Part, True):
            try:
                _kids = list(_part.Children)
            except Exception:
                _kids = []
            for _kb in _kids:
                _kc = _txt(_safe(_kb, "DataModelObjectCategory", u""))
                if "Body" in _kc:
                    out.append(_kb)
    except Exception:
        pass

    # 最终去重：按对象 id + 当前名字（重命名后旧缓存名字会失效）
    if out:
        _uniq, _seen_key = [], set()
        for _b in out:
            _k = None
            try:
                _k = int(_b.GetGeoBody().Id)
            except Exception:
                _k = None
            if _k is None:
                _k = (u"%s|%s|%s|%s" % (
                    _txt(_safe(_b, "Name", u"")),
                    round(_mm_value(_safe(_b, "CentroidX", 0)), 1),
                    round(_mm_value(_safe(_b, "CentroidY", 0)), 1),
                    round(_mm_value(_safe(_b, "CentroidZ", 0)), 1)))
            if _k in _seen_key:
                continue
            _seen_key.add(_k)
            _uniq.append(_b)
        return _uniq
    try:
        return [x for x in geo.Children if "Body" in cat_of(x)]
    except Exception:
        return []



def _txt(v):
    try:
        return u"%s" % v
    except Exception:
        return u"?"


def _mm(value):
    """把带单位的量统一换算成 mm 数值（工程单位可能是 m 或 mm）"""
    try:
        s = u"%s" % value
    except Exception:
        return 0.0
    try:
        num = float(s.split(u"[")[0].strip())
    except Exception:
        return 0.0
    if u"m]" in s.replace(u" ", u"") and u"mm]" not in s.replace(u" ", u""):
        # 单位是 m
        if u"[m]" in s.replace(u" ", u""):
            return num * 1000.0
    return num


# ============================================================================
#  命令实现
# ============================================================================
_AUTO_MM_STATE = globals().get("_AUTO_MM_STATE") or {"t0": time.time(), "done": False, "seen_bodies": False}

def _active_unit_system():
    """读取 Mechanical 界面当前真实使用的单位系统（优先 ActiveUnitSystem）"""
    try:
        app = _extapi().Application
        u = getattr(app, "ActiveUnitSystem", None)
        if u is not None:
            s = _txt(u)
            if s:
                return s
    except Exception:
        pass
    try:
        return _txt(_extapi().DataModel.Project.UnitSystem)
    except Exception:
        return u"-"


def _units_enum_names():
    """列出单位系统枚举的全部成员名"""
    try:
        import System
        proj = _extapi().DataModel.Project
        cur = proj.UnitSystem
        t = cur.GetType()
        return list(System.Enum.GetNames(t)), _txt(cur)
    except Exception:
        return [], u"?"


def _is_mm_unit(u_str):
    s = _txt(u_str).lower()
    return (u"standardnmm" in s) or (u"nmm" in s and u"ton" not in s and u"dat" not in s)


def _set_units_mm():
    """把 Mechanical 界面使用单位切为 Metric (mm, kg, N, s, mV, mA)（StandardNMM）"""
    msgs = []
    names, _ = _units_enum_names()
    cur_before = _active_unit_system()
    if _is_mm_unit(cur_before):
        return True, u"已是 %s" % cur_before, names

    # 1) 官方主接口：ExtAPI.Application.ActiveUnitSystem = MechanicalUnitSystem.StandardNMM
    try:
        from Ansys.ACT.Interfaces.Common import MechanicalUnitSystem
        app = _extapi().Application
        app.ActiveUnitSystem = MechanicalUnitSystem.StandardNMM
        msgs.append(u"ActiveUnitSystem=StandardNMM")
    except Exception as e1:
        msgs.append(u"ActiveUnitSystem失败:%s" % _txt(e1)[:80])

    # 2) 同步 DataModel Project.UnitSystem（兜底 + 保持一致）
    try:
        import System
        proj = _extapi().DataModel.Project
        want = None
        for cand in (u"StandardNMM", u"Metric_mm_kg_N", u"Metric_mm_t_N"):
            if cand in names:
                want = cand
                break
        if want:
            t = proj.UnitSystem.GetType()
            proj.UnitSystem = System.Enum.Parse(t, want, True)
            msgs.append(u"Project.UnitSystem=%s" % want)
    except Exception as e2:
        msgs.append(u"Project.UnitSystem失败:%s" % _txt(e2)[:80])

    now = _active_unit_system()
    ok = _is_mm_unit(now)
    return ok, u"%s（现为 %s）" % (u"; ".join(msgs), now), names


def _auto_mm_tick():
    """启动阶段（几何从 Workbench 加载完成后）自动把 Mechanical 界面单位切到 mm，仅执行一次不干扰后续手动切换"""
    if _AUTO_MM_STATE.get("done"):
        return
    try:
        elapsed = time.time() - float(_AUTO_MM_STATE.get("t0") or 0.0)
        has_bodies = False
        try:
            has_bodies = len(_bodies()) > 0
        except Exception:
            has_bodies = False
        if has_bodies:
            _AUTO_MM_STATE["seen_bodies"] = True
        cur = _active_unit_system()
        if not _is_mm_unit(cur):
            ok, msg, _ = _set_units_mm()
            try:
                import tempfile
                lp = os.path.join(tempfile.gettempdir(), "meshkit_mech_addin.log")
                f = codecs.open(lp, "a", encoding="utf-8")
                try:
                    f.write(u"%s [pid=%d] auto_mm(elapsed=%.1fs, bodies=%s): ok=%s %s\r\n" % (
                        time.strftime("%Y-%m-%d %H:%M:%S"), AGENT_PID,
                        elapsed, has_bodies, ok, msg))
                finally:
                    f.close()
            except Exception:
                pass
        # 几何已加载且超过 12 秒（或空项目超过 25 秒），结束启动期自动切换，尊重用户后续手动切单位
        if (_AUTO_MM_STATE.get("seen_bodies") and elapsed >= 12.0 and _is_mm_unit(_active_unit_system())) \
                or elapsed >= 25.0:
            _AUTO_MM_STATE["done"] = True
    except Exception:
        pass


def op_project_info(payload):
    """读取当前工程信息：名称 / 路径 / 单位"""
    out = {"ok": True}
    try:
        proj = _extapi().DataModel.Project
    except Exception as e:
        return {"ok": False, "error": _txt(e)}

    for attr in ("Name", "ProjectName", "FileName", "ProjectDirectory",
                 "Directory", "Path", "UserFilesDirectory"):
        try:
            out[attr] = _txt(getattr(proj, attr))
        except Exception:
            pass

    # 模型对象路径上再兜一次
    try:
        model = _model()
        for attr in ("Name", "FileName", "Path"):
            try:
                k = "model_" + attr
                if k not in out:
                    out[k] = _txt(getattr(model, attr))
            except Exception:
                pass
    except Exception:
        pass

    # 若只有目录，取最后一段作为工程名
    if not out.get("Name") and out.get("ProjectDirectory"):
        try:
            p = out["ProjectDirectory"].rstrip("\\/")
            out["Name"] = p.split("\\")[-1].split("/")[-1]
        except Exception:
            pass

    return out


def op_set_units(payload):
    ok, msg, names = _set_units_mm()
    return {"ok": ok, "message": msg, "available": names[:20]}


def op_probe_messages(payload):
    out = {"paths": [], "messages": []}
    try:
        dm = _extapi().DataModel
    except Exception:
        return {"ok": False, "error": "no DataModel"}

    # 依次尝试几种常见位置
    cands = []
    try:
        cands.append(("DataModel.Messages", list(dm.Messages)))
    except Exception as e:
        out["paths"].append("DataModel.Messages: %s" % e)
    try:
        proj = dm.Project
        cands.append(("Project.Messages", list(proj.Messages)))
    except Exception as e:
        out["paths"].append("Project.Messages: %s" % e)
    try:
        tree = dm.Tree
        cands.append(("Tree.Messages", list(tree.Messages)))
    except Exception as e:
        out["paths"].append("Tree.Messages: %s" % e)

    for label, msgs in cands:
        out["paths"].append("%s: %d 条" % (label, len(msgs)))
        for m in msgs[-40:]:
            try:
                item = {"where": label,
                        "severity": _txt(getattr(m, "Severity", u"")),
                        "text": _txt(getattr(m, "Text", u"")),
                        "time": _txt(getattr(m, "Time", u""))}
                out["messages"].append(item)
            except Exception:
                pass
    return {"ok": True, "result": out}


def op_save_project(payload):
    """保存工程（防崩溃）；多种入口依次尝试"""
    errs = []
    proj = None
    try:
        proj = _extapi().DataModel.Project
    except Exception as e:
        errs.append("Project: " + _txt(e)[:60])

    for how in ("Save", "SaveProject"):
        if proj is None:
            break
        try:
            getattr(proj, how)()
            return {"ok": True, "how": how, "file": _txt(_safe(proj, "Name", u""))}
        except Exception as e:
            errs.append(how + ": " + _txt(e)[:60])

    try:
        _model().Save()
        return {"ok": True, "how": "model.Save", "file": ""}
    except Exception as e:
        errs.append("model.Save: " + _txt(e)[:60])
    return {"ok": False, "error": u" | ".join(errs)}


def op_probe_all_bodies(payload):
    """遍历整棵树，统计所有 Body 节点（用于对比 _bodies() 漏了谁）"""
    model = _model()
    found = []
    seen = set()

    def cat_of(o):
        try:
            return _txt(o.DataModelObjectCategory)
        except Exception:
            return u"?"

    def walk(nodes, depth):
        if depth > 8:
            return
        for x in nodes:
            try:
                xid = id(x)
            except Exception:
                xid = 0
            if xid in seen:
                continue
            seen.add(xid)
            c = cat_of(x)
            if "Body" in c:
                found.append({"name": _txt(_safe(x, "Name", u"")),
                              "cat": c,
                              "sup": bool(_safe(x, "Suppressed", False)),
                              "state": _txt(_safe(x, "ObjectState", u""))})
            try:
                kids = list(x.Children)
            except Exception:
                kids = []
            if kids:
                walk(kids, depth + 1)

    try:
        walk([model], 0)
    except Exception as e:
        return {"ok": False, "error": _txt(e)}

    cur = set(_txt(_safe(b, "Name", u"")) for b in _bodies())
    names = set(f["name"] for f in found)
    return {"ok": True,
            "tree_bodies": len(found),
            "func_bodies": len(cur),
            "only_in_tree": sorted(names - cur)[:30],
            "only_in_func": sorted(cur - names)[:30],
            "suppressed": sum(1 for f in found if f["sup"])}


def op_fix_dup_names(payload):
    """修复重名体：给重复名字的体加后缀 _b/_c…（保留原始序号）"""
    bodies = _bodies()
    from collections import Counter
    names = [_txt(_safe(b, "Name", u"")) for b in bodies]
    cnt = Counter(names)
    dup = {n: c for n, c in cnt.items() if c > 1 and n}
    if not dup:
        return {"ok": True, "fixed": 0, "dup_groups": 0}
    suffix = "abcdefghijklmnopqrstuvwxyz"
    seen = {}
    items = []
    for b in bodies:
        n = _txt(_safe(b, "Name", u""))
        if n not in dup:
            continue
        k = seen.get(n, 0)
        seen[n] = k + 1
        if k == 0:
            continue          # 第一个保持原名
        items.append({"body": n, "name": u"%s_%s" % (n, suffix[(k - 1) % 26])})
    # 逐个改名（同名会冲突，用对象直改）
    by_name = {}
    for b in bodies:
        by_name.setdefault(_txt(_safe(b, "Name", u"")), []).append(b)
    fixed = 0
    for b in bodies:
        n = _txt(_safe(b, "Name", u""))
        if n not in dup:
            continue
        lst = by_name.get(n) or []
        idx = lst.index(b) if b in lst else -1
        if idx <= 0:
            continue
        try:
            b.Name = u"%s_%s" % (n, suffix[(idx - 1) % 26])
            fixed += 1
        except Exception:
            pass
    return {"ok": True, "fixed": fixed, "dup_groups": len(dup),
            "dups": list(dup.items())[:10]}


def op_dedupe_names(payload):
    """把重名体改成唯一名字（名字只作标识，不参与分类）"""
    bodies = _bodies()
    from collections import defaultdict
    groups = defaultdict(list)
    for b in bodies:
        groups[_txt(_safe(b, "Name", u""))].append(b)

    fixed, failed = [], []
    for name, items in groups.items():
        if len(items) <= 1:
            continue
        for i, b in enumerate(items[1:], 2):
            new = u"%s#%d" % (name, i)
            try:
                b.Name = new
                fixed.append(u"%s -> %s" % (name, new))
            except Exception as e:
                failed.append(u"%s: %s" % (name, _txt(e)[:60]))
    return {"ok": not failed, "fixed": len(fixed),
            "samples": fixed[:10], "failed": failed[:5]}


def op_probe_save_api(payload):
    """找 Mechanical 里可用的保存接口"""
    out = {"ok": True, "candidates": {}}
    targets = {}
    try:
        ext = _extapi()
        targets["application"] = ext.Application
        targets["datamodel"] = ext.DataModel
        targets["project"] = ext.DataModel.Project
        targets["model"] = _model()
    except Exception as e:
        return {"ok": False, "error": _txt(e)}

    for name, obj in targets.items():
        try:
            names = [n for n in dir(obj) if "ave" in n or "rite" in n]
            out["candidates"][name] = names[:20]
        except Exception as e:
            out["candidates"][name] = ["ERR " + _txt(e)[:40]]
    return out


def op_probe_fix_props(payload):
    """探测：SIZE_FIX 控制项上可用的属性（是否支持 Defeature / Method）"""
    out = {"ok": True, "controls": []}
    mesh = _mesh()
    for c in (mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        if not nm.startswith(u"SIZE_FIX_"):
            continue
        props = []
        try:
            for p in c.GetVisibleProperties():
                try:
                    props.append(_txt(p.Name))
                except Exception:
                    pass
        except Exception:
            pass
        out["controls"].append({"name": nm, "props": props[:40]})
        if len(out["controls"]) >= 3:
            break
    # 全局 Mesh 上与方法/去特征相关的属性
    try:
        g = [n for n in dir(mesh) if "efeature" in n or "Metric" in n]
    except Exception:
        g = []
    out["mesh_props"] = g[:20]
    return out


def op_dedupe_controls(payload):
    """删除重复控制项：同一 (名字, 类型) 只保留一个
       保留策略：作用域体数多的优先；相同时保留先出现的
       返回 {ok, removed:[...], kept:[...]}
    """
    try:
        _touch_ctrl()
    except Exception:
        pass
    mesh = _mesh()
    groups = {}
    removed, kept, errors = [], [], []
    for c in list(mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        cat = _txt(_safe(c, "DataModelObjectCategory", u"")) or u""
        low = cat.lower()
        is_sizing = (u"sizing" in low) or nm.startswith(u"SIZE_")
        is_method = (u"method" in low) or nm.startswith(u"METHOD_")
        if not (is_sizing or is_method):
            continue
        kind = "sizing" if is_sizing else "method"
        try:
            ids = [int(x) for x in (_safe(_safe(c, "Location"), "Ids") or [])]
        except Exception:
            ids = []
        groups.setdefault((nm, kind), []).append((len(ids), c))
    for (nm, kind), items in groups.items():
        if len(items) <= 1:
            continue
        items.sort(key=lambda x: -x[0])
        for cnt, c in items[1:]:
            try:
                c.Delete()
                removed.append(nm)
            except Exception as e:
                errors.append(u"%s: %s" % (nm, _txt(e)[:50]))
        kept.append(nm)
    return {"ok": True, "removed": removed, "kept": kept,
            "removed_count": len(removed), "errors": errors,
            "groups": len(groups)}


def op_fix_body(payload):
    """对单个失败体设置 尺寸 / 方法 / 去特征值"""
    payload = payload or {}
    name = _txt(payload.get("name") or u"")
    size = payload.get("size")
    method = _txt(payload.get("method") or u"")
    defeature = payload.get("defeature")
    out = {"ok": True, "name": name, "actions": [], "errors": []}
    try:
        _touch_ctrl()
    except Exception:
        pass

    body = None
    for b in _bodies():
        if _txt(_safe(b, "Name", u"")) == name:
            body = b
            break
    if body is None:
        return {"ok": False, "error": u"找不到体: %s" % name}

    try:
        gid = int(body.GetGeoBody().Id)
    except Exception:
        gid = None
    if gid is None:
        return {"ok": False, "error": u"取不到几何 Id"}

    mesh = _mesh()

    # ---- 去特征（逐体：Sizing 的 LocalDefeaturingTolerance）----
    if defeature not in (None, u"", 0):
        try:
            v = float(defeature)
            cname = u"SIZE_FIX_%s" % name
            ctrl = None
            for c in (mesh.Children or []):
                if _txt(_safe(c, "Name", u"")) == cname:
                    ctrl = c
                    break
            if ctrl is None:
                # 没有尺寸控制项就建一个（沿用全局单元尺寸）
                try:
                    manager = _extapi().SelectionManager
                    info = manager.CreateSelectionInfo(_sel_enum())
                    info.Ids = [gid]
                    ctrl = mesh.AddSizing()
                    ctrl.Location = info
                    ctrl.Name = cname
                except Exception as e:
                    out["errors"].append(u"建尺寸控制项失败: %s" % _txt(e)[:70])
                    ctrl = None
            if ctrl is not None:
                prop = None
                for p in ctrl.Properties:
                    if _txt(_safe(p, "Name", u"")) == "LocalDefeaturingTolerance":
                        prop = p
                        break
                if prop is None:
                    out["errors"].append(u"该控制项没有 LocalDefeaturingTolerance")
                else:
                    prop.InternalValue = v
                    out["actions"].append(u"去特征=%.2fmm（仅该体）" % v)
        except Exception as e:
            out["errors"].append(u"逐体去特征失败: %s" % _txt(e)[:80])

    # ---- 尺寸（逐体）----
    if size not in (None, u"", 0):
        try:
            v = float(size)
            ctrl = None
            cname = u"SIZE_FIX_%s" % name
            for c in (mesh.Children or []):
                if _txt(_safe(c, "Name", u"")) == cname:
                    ctrl = c
                    break
            if ctrl is None:
                from Ansys.Mechanical.DataModel.Enums import DataModelObjectCategory as _cats
                manager = _extapi().SelectionManager
                info = manager.CreateSelectionInfo(_sel_enum())
                info.Ids = [gid]
                ctrl = mesh.AddSizing()
                ctrl.Location = info
                ctrl.Name = cname
            from Ansys.Core.Units import Quantity
            ctrl.ElementSize = Quantity(u"%.3f [mm]" % v)
            out["actions"].append(u"尺寸=%.2fmm" % v)
        except Exception as e:
            out["errors"].append(u"尺寸设置失败: %s" % _txt(e)[:80])

    # ---- 方法（逐体）----
    if method:
        try:
            mname = u"METHOD_%s" % name
            ctrl = None
            for c in (mesh.Children or []):
                if _txt(_safe(c, "Name", u"")) == mname:
                    ctrl = c
                    break
            if method == u"Automatic":
                if ctrl is not None:
                    try:
                        ctrl.Delete()
                    except Exception:
                        pass
                out["actions"].append(u"方法=自动")
            else:
                if ctrl is None:
                    manager = _extapi().SelectionManager
                    info = manager.CreateSelectionInfo(_sel_enum())
                    info.Ids = [gid]
                    ctrl = mesh.AddAutomaticMethod()
                    ctrl.Name = mname
                    ctrl.Location = info
                from Ansys.Mechanical.DataModel.Enums import MethodType
                target = u"Sweep" if method.startswith(u"Sweep") else u"Automatic"
                try:
                    ctrl.Method = getattr(MethodType, target)
                except Exception as e:
                    out["errors"].append(u"方法设置失败: %s" % _txt(e)[:60])
                if method == u"Sweep + Automatic Thin":
                    _set_auto_thin(ctrl)
                out["actions"].append(u"方法=%s" % method)
        except Exception as e:
            out["errors"].append(u"方法异常: %s" % _txt(e)[:80])

    # 单建了控制项后，把这个体从类别控制项里摘掉，避免重复/冲突
    if out.get("actions"):
        try:
            removed, errs = _exclude_body_from_categories(gid, name)
            if removed:
                out["excluded_from"] = removed
            if errs:
                out["errors"].extend(errs)
        except Exception as e:
            out["errors"].append(u"摘除类别范围失败: %s" % _txt(e)[:70])

    out["ok"] = not out["errors"]
    return out


def op_probe_defeature(payload):
    """探测：Sizing / Mesh 上是否有逐体的去特征属性"""
    out = {"ok": True}
    mesh = _mesh()
    try:
        out["mesh_defeature"] = _txt(_safe(mesh, "DefeatureTolerance", u""))
    except Exception as e:
        out["mesh_defeature"] = "ERR " + _txt(e)[:40]
    # 找任意一个 Sizing 控制项，列出含 feat 的属性
    found = []
    for c in (mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        try:
            props = [_txt(p.Name) for p in c.GetVisibleProperties()]
        except Exception:
            continue
        hit = [p for p in props if "feat" in p.lower()]
        if hit:
            found.append({"control": nm, "defeature_props": hit,
                          "all": props[:30]})
        if len(found) >= 3:
            break
    out["with_defeature"] = found
    return out


def op_probe_body_defeature(payload):
    """探测体对象上是否有 Defeature 相关属性"""
    out = {"ok": True, "bodies": []}
    for b in _bodies()[:5]:
        item = {"name": _txt(_safe(b, "Name", u""))}
        try:
            props = [_txt(p.Name) for p in b.GetVisibleProperties()]
        except Exception as e:
            props = ["ERR " + _txt(e)[:40]]
        item["defeature_props"] = [p for p in props if "feat" in p.lower()]
        item["sample_props"] = props[:18]
        out["bodies"].append(item)
    # 方法控制项上是否有 Defeature
    m = _mesh()
    for c in (m.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        if nm.startswith(u"METHOD_"):
            try:
                props = [_txt(p.Name) for p in c.GetVisibleProperties()]
            except Exception:
                continue
            out["method_control"] = {"name": nm,
                                     "defeature_props": [p for p in props if "feat" in p.lower()],
                                     "props": props[:25]}
            break
    return out


def op_probe_mesh_methods(payload):
    """探测 Mesh 上可用于"只重划某个体"的方法"""
    m = _mesh()
    names = []
    for n in dir(m):
        low = n.lower()
        if ("mesh" in low and ("generat" in low or "clear" in low)):
            names.append(n)
    extra = [n for n in dir(m) if n in (
        "GenerateMesh", "ClearGeneratedMesh", "ClearGeneratedMeshData",
        "GenerateMeshOnSelection", "ClearGeneratedMeshAndData")]
    return {"ok": True, "candidates": sorted(set(names + extra))[:30]}


def op_probe_sizing_defeature(payload):
    """在 Sizing 控制项上试 DefeatureSize"""
    mesh = _mesh()
    out = {"ok": True, "controls": []}
    for c in (mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        if not nm.startswith(u"SIZE_FIX_"):
            continue
        item = {"name": nm}
        item["dir_defeature"] = [n for n in dir(c) if "efeat" in n]
        for attr in ("DefeatureSize", "Defeature", "DefeatureTolerance"):
            try:
                v = getattr(c, attr)
                item[attr] = _txt(v)
            except Exception as e:
                item[attr] = "ERR " + _txt(e)[:40]
        out["controls"].append(item)
        if len(out["controls"]) >= 3:
            break
    if not out["controls"]:
        out["note"] = "当前没有 SIZE_FIX 控制项"
    return out


def op_probe_sizing_reflect(payload):
    """"反射探测 Sizing 的真实类型与属性列表"""
    mesh = _mesh()
    out = {"ok": True}
    for c in (mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        if not nm.startswith(u"SIZE_FIX_"):
            continue
        out["name"] = nm
        try:
            out["type"] = _txt(c.GetType().Name)
        except Exception as e:
            out["type"] = "ERR " + _txt(e)[:40]
        props = []
        try:
            for p in c.GetType().GetProperties():
                try:
                    pn = _txt(p.Name)
                except Exception:
                    continue
                if "efeat" in pn.lower() or "dvanc" in pn.lower():
                    props.append(pn)
        except Exception as e:
            props.append("ERR " + _txt(e)[:50])
        out["reflect_defeature"] = props
        # 全部属性名（截断）
        allp = []
        try:
            for p in c.GetType().GetProperties():
                try:
                    allp.append(_txt(p.Name))
                except Exception:
                    pass
        except Exception:
            pass
        out["all_props_count"] = len(allp)
        out["all_props"] = allp[:60]
        break
    return out


def op_probe_props_list(payload):
    """"遍历 c.Properties 集合，找 Defeature 项（GUI 里的 Details 项）"""
    mesh = _mesh()
    out = {"ok": True, "items": [], "count": 0}
    for c in (mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        if not nm.startswith(u"SIZE_FIX_"):
            continue
        try:
            plist = list(c.Properties)
        except Exception as e:
            out["error"] = _txt(e)[:80]
            return out
        out["count"] = len(plist)
        for p in plist:
            try:
                pn = _txt(p.Name)
            except Exception:
                continue
            if "efeat" in pn.lower():
                item = {"name": pn}
                try:
                    item["value"] = _txt(p.Value)
                except Exception as e:
                    item["value"] = "ERR " + _txt(e)[:40]
                try:
                    item["readonly"] = bool(p.ReadOnly)
                except Exception:
                    pass
                out["items"].append(item)
            elif "dvanc" in pn.lower():
                out.setdefault("advanced_groups", []).append(pn)
        if not out["items"]:
            out["all_names"] = []
            for p in plist[:40]:
                try:
                    out["all_names"].append(_txt(p.Name))
                except Exception:
                    pass
        break
    return out


def op_probe_local_defeature(payload):
    """读取/设置 Sizing 上的 LocalDefeaturingTolerance"""
    mesh = _mesh()
    out = {"ok": True}
    for c in (mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        if not nm.startswith(u"SIZE_FIX_"):
            continue
        for p in c.Properties:
            pn = _txt(_safe(p, "Name", u""))
            if pn != "LocalDefeaturingTolerance":
                continue
            out["found_on"] = nm
            out["prop_attrs"] = [n for n in dir(p) if not n.startswith("_")][:25]
            for attr in ("Value", "ValueString", "InternalValue", "StringValue",
                         "DoubleValue", "Quantity", "DisplayString"):
                try:
                    out[attr] = _txt(getattr(p, attr))
                except Exception:
                    pass
            break
        break
    return out


def op_set_local_defeature(payload):
    """设置 Sizing 上的 LocalDefeaturingTolerance（逐体去特征）"""
    payload = payload or {}
    name = _txt(payload.get("name") or u"")
    value = payload.get("value")
    mesh = _mesh()
    ctrl = None
    for c in (mesh.Children or []):
        if _txt(_safe(c, "Name", u"")) == u"SIZE_FIX_%s" % name:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"该体还没有 SIZE_FIX 控制项，请先设尺寸"}
    prop = None
    for p in ctrl.Properties:
        if _txt(_safe(p, "Name", u"")) == "LocalDefeaturingTolerance":
            prop = p
            break
    if prop is None:
        return {"ok": False, "error": u"没有 LocalDefeaturingTolerance 属性"}
    out = {"ok": True, "before": _txt(_safe(prop, "StringValue", u"")),
           "api_name": _txt(_safe(prop, "RecordableAPIName", u""))}
    if value not in (None, u""):
        try:
            prop.InternalValue = float(value)
            out["set"] = float(value)
        except Exception as e:
            out["ok"] = False
            out["error"] = _txt(e)[:120]
    out["after"] = _txt(_safe(prop, "StringValue", u""))
    return out


def _ctl_ids(ctrl):
    """取控制项 Location 里的几何 Id 列表"""
    try:
        loc = _safe(ctrl, "Location")
        ids = _safe(loc, "Ids")
        return [int(x) for x in (ids or [])]
    except Exception:
        return []


def _set_ctl_ids(ctrl, ids):
    """把控制项 Location 设为给定 Id 列表"""
    try:
        manager = _extapi().SelectionManager
        info = manager.CreateSelectionInfo(_sel_enum())
        info.Ids = list(ids)
        ctrl.Location = info
        return True
    except Exception:
        return False


def _is_sizing_or_method(ctrl):
    """判断控制项是否属于"尺寸/方法"类（不依赖名字）"""
    try:
        cat = _txt(_safe(ctrl, "DataModelObjectCategory", u""))
    except Exception:
        cat = u""
    if cat:
        low = cat.lower()
        for k in ("sizing", "method", "sweep", "hexdominant", "tetrahedral",
                  "quadrilateral", "triangular", "cartesian", "multiZone"):
            if k in low:
                return True
    try:
        tn = _txt(ctrl.GetType().Name)
    except Exception:
        tn = u""
    low = tn.lower()
    return ("sizing" in low) or ("method" in low)


def _exclude_body_from_categories(gid, body_name=u"", keep_prefixes=None):
    """把这个体从所有类别级尺寸/方法控制项里摘掉
       - 按"控制项类型"识别，不依赖名字
       - 该体自己的 SIZE_FIX_<体名> / METHOD_<体名> 保持不动
    """
    removed, errors = [], []
    own = set()
    if body_name:
        own.add(u"SIZE_FIX_%s" % body_name)
        own.add(u"METHOD_%s" % body_name)
    mesh = _mesh()
    for c in (mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        if nm in own:
            continue
        if not _is_sizing_or_method(c):
            continue
        ids = _ctl_ids(c)
        if not ids or gid not in ids:
            continue
        rest = [x for x in ids if x != gid]
        if not rest:
            try:
                c.Delete()
                removed.append(nm + u"(整项删除)")
            except Exception as e:
                errors.append(u"%s: %s" % (nm, _txt(e)[:50]))
            continue
        if _set_ctl_ids(c, rest):
            removed.append(u"%s(%d→%d)" % (nm, len(ids), len(rest)))
        else:
            errors.append(u"%s: 更新范围失败" % nm)
    return removed, errors

def op_probe_ctrl_scope(payload):
    """列出控制项及其包含的体 Id，检查某体是否在其中"""
    name = _txt((payload or {}).get("body") or u"")
    gid = None
    for b in _bodies():
        if _txt(_safe(b, "Name", u"")) == name:
            try:
                gid = int(b.GetGeoBody().Id)
            except Exception:
                pass
            break
    out = {"ok": True, "body": name, "gid": gid, "controls": []}
    for c in (_mesh().Children or []):
        nm = _txt(_safe(c, "Name", u""))
        if not (nm.startswith(u"SIZE_") or nm.startswith(u"METHOD_")):
            continue
        ids = _ctl_ids(c)
        out["controls"].append({"name": nm, "count": len(ids),
                                "has_body": (gid in ids) if gid else None})
    return out


def op_probe_states(payload):
    from collections import Counter
    cnt = Counter()
    detail = []
    for b in _bodies():
        st = _txt(_safe(b, 'ObjectState', u''))
        cnt[st] += 1
        if st != u'Meshed' and len(detail) < 12:
            detail.append({'name': _txt(_safe(b, 'Name', u'')), 'state': st})
    out = {'ok': True, 'counts': dict(cnt), 'non_meshed': detail}
    try:
        out['mesh_state'] = _txt(_safe(_mesh(), 'ObjectState', u''))
    except Exception:
        pass
    return out


_STAMP_PATH = os.path.join(IPC_DIR, "mesh_stamp.json")


def _stamp_read():
    try:
        with open(_STAMP_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _stamp_write(**kw):
    d = _stamp_read()
    d.update(kw)
    try:
        with open(_STAMP_PATH, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def _touch_ctrl():
    """控制项被改动：网格变过期"""
    _stamp_write(ctrl_ts=time.time())


def _touch_mesh():
    """网格刚生成"""
    _stamp_write(mesh_ts=time.time())


def op_probe_app_messages(payload):
    out = {'ok': True, 'paths': []}
    ext = _extapi()
    cands = [('Application', ext.Application),
             ('Model', _model()),
             ('Mesh', _mesh())]
    for nm, obj in cands:
        for attr in ('Messages', 'MessageList', 'GetMessages'):
            try:
                v = getattr(obj, attr)
                items = []
                try:
                    for m in v:
                        items.append(_txt(_safe(m, 'DisplayString') or _safe(m, 'Text') or m))
                except Exception:
                    items = [_txt(v)]
                out['paths'].append({'obj': nm, 'attr': attr, 'count': len(items),
                                     'sample': items[:6]})
            except Exception as e:
                out['paths'].append({'obj': nm, 'attr': attr, 'err': _txt(e)[:50]})
    return out


def op_probe_msg_fields(payload):
    out = {'ok': True, 'items': []}
    try:
        msgs = list(_extapi().Application.Messages)
    except Exception as e:
        return {'ok': False, 'error': _txt(e)[:100]}
    for m in msgs[:6]:
        item = {}
        item['attrs'] = [n for n in dir(m) if not n.startswith('_')][:25]
        for a in ('DisplayString', 'Text', 'DetailText', 'Severity', 'Source',
                  'ObjectName', 'Object', 'EntityName', 'TimeStamp'):
            try:
                item[a] = _txt(getattr(m, a))[:120]
            except Exception:
                pass
        out['items'].append(item)
    return out


def op_probe_controls_all(payload):
    out = {'ok': True, 'items': []}
    mesh = _mesh()
    for c in (mesh.Children or []):
        nm = _txt(_safe(c, 'Name', u''))
        try:
            cat = _txt(_safe(c, 'DataModelObjectCategory', u''))
        except Exception:
            cat = u''
        ids = _ctl_ids(c)
        out['items'].append({'name': nm, 'cat': cat, 'ids': len(ids)})
    return out


def op_mesh_messages(payload):
    """只返回本次网格运行之后产生的消息
       since 可由 payload 指定；默认用 mesh_start_ts（点生成网格时记录）
    """
    payload = payload or {}
    since = payload.get("since")
    src_note = "payload"
    if since in (None, u"", 0):
        st = _stamp_read()
        since = float(st.get("mesh_start_ts") or 0)
        src_note = "mesh_start_ts"
    try:
        since = float(since)
    except Exception:
        since = 0.0

    out = {"ok": True, "items": [], "since_source": src_note,
           "since": since, "raw_total": 0, "skipped_old": 0}
    try:
        msgs = list(_extapi().Application.Messages)
    except Exception as e:
        return {"ok": False, "error": _txt(e)[:120]}
    out["raw_total"] = len(msgs)

    import datetime as _dt
    for m in msgs:
        try:
            text = _txt(_safe(m, "DisplayString", u""))
            sev = _txt(_safe(m, "Severity", u""))
            ts = _txt(_safe(m, "TimeStamp", u""))
        except Exception:
            continue
        # 只保留本次运行之后的消息
        if since > 0 and ts:
            try:
                _t = _dt.datetime.strptime(ts.strip(), "%Y/%m/%d %H:%M:%S")
                if time.mktime(_t.timetuple()) < since - 5:
                    out["skipped_old"] += 1
                    continue
            except Exception:
                pass
        sname = u""
        try:
            s = _safe(m, "Source")
            if s is not None:
                sname = _txt(_safe(s, "Name", u""))
        except Exception:
            pass
        out["items"].append({"text": text[:300], "severity": sev,
                             "source": sname, "time": ts})
    return out

def op_ping(payload):
    return {"ok": True, "msg": u"bridge alive", "version": AGENT_VERSION,
            "time": time.strftime("%Y-%m-%d %H:%M:%S")}


def op_status(payload):
    mesh = _mesh()
    out = {"ok": True}
    # 全局设置
    settings = {}
    for attr in ("ElementSize", "MinimumSize", "ProximityMinimumSize",
                 "DefeatureTolerance", "CurvatureNormalAngle",
                 "CaptureCurvature", "CaptureProximity", "GrowthRate"):
        try:
            settings[attr] = _txt(getattr(mesh, attr))
        except Exception:
            settings[attr] = u"-"
    out["settings"] = settings
    out["mesh_state"] = _txt(getattr(mesh, "ObjectState", u"-"))
    out["mesh_detail_state"] = _txt(getattr(mesh, "State", u"-"))
    out["agent_version"] = AGENT_VERSION

    # 单位系统（优先读 Mechanical 界面实时 ActiveUnitSystem）
    try:
        out["unit_system"] = _active_unit_system()
    except Exception:
        out["unit_system"] = u"-"

    # 规模
    try:
        out["elements"], out["nodes"] = _counts()
    except Exception:
        out["elements"], out["nodes"] = 0, 0

    # 体状态
    counts = {}
    failed = []
    total = 0
    try:
        bodies = _bodies()
    except Exception:
        bodies = []
    for b in (bodies or []):
        try:
            if b.Suppressed:
                counts[u"抑制"] = counts.get(u"抑制", 0) + 1
                continue
        except Exception:
            pass
        total += 1
        st = u"?"
        try:
            st = _txt(b.ObjectState)
        except Exception:
            pass
        counts[st] = counts.get(st, 0) + 1
        if st != u"Meshed":
            failed.append({"name": _txt(b.Name), "state": st})
    out["body_total"] = total
    out["body_states"] = counts
    out["failed_bodies"] = failed

    # 控制项
    ctrls = []
    try:
        for c in (_model().Mesh.Children or []):
            item = {"name": _txt(getattr(c, "Name", u"?")),
                    "type": _txt(getattr(c, "Type", u""))}
            try:
                item["size"] = _txt(c.ElementSize)
            except Exception:
                item["size"] = u""
            try:
                item["scope"] = len(list(c.Location.Ids))
            except Exception:
                item["scope"] = 0
            ctrls.append(item)
    except Exception:
        pass
    out["controls"] = ctrls
    out["control_count"] = len(ctrls)
    return out


def _geom_group_ids():
    """Geometry 分组名 -> 体中 id 列表（用名字映射，避免复杂枚举）"""
    out = {}
    try:
        id_by_name = {}
        for b in _bodies():
            try:
                id_by_name[_txt(_safe(b, "Name", u""))] = int(b.Id)
            except Exception:
                pass
    except Exception:
        return out

    def cat_of(o):
        try:
            return _txt(o.DataModelObjectCategory)
        except Exception:
            return u""

    def names_in(node):
        acc = []
        try:
            kids = list(node.Children)
        except Exception:
            kids = []
        for k in kids:
            c = cat_of(k)
            if "Body" in c:
                acc.append(_txt(_safe(k, "Name", u"")))
            elif "Part" in c:
                try:
                    for x in k.Children:
                        if "Body" in cat_of(x):
                            acc.append(_txt(_safe(x, "Name", u"")))
                except Exception:
                    pass
                if not acc:
                    acc.append(_txt(_safe(k, "Name", u"")))
            elif "roupingFolder" in c:
                acc.extend(names_in(k))
        return acc

    def walk(nodes, depth):
        if depth > 4:
            return
        for x in nodes:
            c = cat_of(x)
            if "roupingFolder" in c:
                g = _txt(_safe(x, "Name", u""))
                ids = [id_by_name[n] for n in names_in(x) if n in id_by_name]
                if g and ids:
                    out[g] = ids
            try:
                kids = list(x.Children)
            except Exception:
                kids = []
            if kids:
                walk(kids, depth + 1)

    try:
        walk(list(_model().Geometry.Children), 0)
    except Exception:
        pass
    return out



def op_dump_geom_ids(payload):
    """调试：Geometry 分组 -> 体 id 的解析结果"""
    m = _geom_group_ids()
    return {"ok": True, "count": len(m),
            "groups": [{"name": k, "ids": len(v)} for k, v in m.items()]}


def op_probe_folder(payload):
    """探测：分组文件夹在哪一层、子节点是什么类别"""
    model = _model()
    out = {"ok": True, "paths": []}

    def cat_of(o):
        try:
            return _txt(o.DataModelObjectCategory)
        except Exception:
            return u"?"

    def nm(o):
        try:
            return _txt(o.Name)
        except Exception:
            return u"?"

    def walk(nodes, path, depth):
        if depth > 5 or len(out["paths"]) > 40:
            return
        for x in nodes:
            c = cat_of(x)
            p = path + "/" + nm(x)
            if "roupingFolder" in c:
                kids = []
                try:
                    for k in x.Children:
                        kids.append({"cat": cat_of(k), "name": nm(k)})
                except Exception as e:
                    kids = [{"err": _txt(e)[:60]}]
                out["paths"].append({"path": p, "cat": c, "kids": kids[:6],
                                     "kid_count": len(kids)})
            try:
                kids2 = list(x.Children)
            except Exception:
                kids2 = []
            if kids2:
                walk(kids2, p, depth + 1)

    try:
        walk([model], u"Model", 0)
    except Exception as e:
        return {"ok": False, "error": _txt(e)}
    return out


def op_apply(payload):
    try:
        _touch_ctrl()
    except Exception:
        pass
    """应用全局设置 + 类别尺寸
    payload = {
      "settings": {"ElementSize": 40, "MinimumSize": 10, "DefeatureTolerance": 1,
                   "CurvatureNormalAngle": 18, "CaptureCurvature": true,
                   "CaptureProximity": false},
      "sizes": {"垫板": 40, "横梁": 35, ...}
    }
    """
    from Ansys.Core.Units import Quantity
    mesh = _mesh()
    applied = {"settings": [], "sizes": [], "errors": [], "auto_adjusted": []}

    settings = dict((payload or {}).get("settings") or {})
    unit_map = {
        "ElementSize": u"%s [mm]",
        "MinimumSize": u"%s [mm]",
        "ProximityMinimumSize": u"%s [mm]",
        "DefeatureTolerance": u"%s [mm]",
        "CurvatureNormalAngle": u"%s [deg]",
    }

    def _fpos(v):
        try:
            fv = float(v)
            return fv if fv > 0 else None
        except Exception:
            return None

    cur_el = _fpos(_mm_value(_safe(mesh, "ElementSize", 0)))
    cur_min = _fpos(_mm_value(_safe(mesh, "MinimumSize", 0)))
    cur_def = _fpos(_mm_value(_safe(mesh, "DefeatureTolerance", 0)))
    cur_prox = bool(_safe(mesh, "CaptureProximity", False))

    want_prox = bool(settings["CaptureProximity"]) if "CaptureProximity" in settings else cur_prox
    t_el = _fpos(settings.get("ElementSize")) or cur_el
    t_min = _fpos(settings.get("MinimumSize")) or cur_min
    t_def = _fpos(settings.get("DefeatureTolerance")) or cur_def

    # 1) 防冲突：MinimumSize 不能大于 ElementSize
    if t_el is not None and t_min is not None and t_min > t_el:
        t_min = t_el
        settings["MinimumSize"] = t_min
        applied["auto_adjusted"].append(u"最小尺寸超过全局尺寸，已自动限制为 %.3g mm" % t_min)

    # 2) 防冲突：DefeatureTolerance 必须 <= MinimumSize（否则 Mechanical 亮黄）
    if t_min is not None and t_def is not None and t_def > t_min:
        t_def = round(max(0.01, t_min * 0.5), 4)
        settings["DefeatureTolerance"] = t_def
        applied["auto_adjusted"].append(
            u"去特征尺寸大于最小尺寸，已自动调整为 %.3g mm（避免黄色项冲突）" % t_def)

    # 3) 防冲突：开启 CaptureProximity 时，同步设置 ProximityMinimumSize
    #    （Mechanical 默认将其设为极小值如 0.2mm，导致 Defeature > ProximityMinSize 亮黄）
    if want_prox:
        t_pmin = _fpos(settings.get("ProximityMinimumSize"))
        if t_pmin is None:
            cand = t_min if t_min is not None else t_def
            if cand is not None:
                settings["ProximityMinimumSize"] = cand
                applied["auto_adjusted"].append(
                    u"已同步 Proximity Min Size = %.3g mm（与最小尺寸一致，避免和 Defeature 冲突）" % cand)
        elif t_def is not None and t_def > t_pmin:
            t_def = round(max(0.01, t_pmin * 0.5), 4)
            settings["DefeatureTolerance"] = t_def
            applied["auto_adjusted"].append(
                u"去特征尺寸大于 Proximity Min Size，已自动调整为 %.3g mm" % t_def)

    # 4) 按安全顺序写入：若正在调小 Defeature，先写 Defeature 再降 MinimumSize；否则先写尺寸再写 Defeature
    lowering_def = (
        "DefeatureTolerance" in settings and cur_def is not None
        and _fpos(settings.get("DefeatureTolerance")) is not None
        and _fpos(settings.get("DefeatureTolerance")) < cur_def
    )
    if lowering_def:
        write_order = [
            "CaptureCurvature", "CaptureProximity", "DefeatureTolerance",
            "ElementSize", "MinimumSize", "ProximityMinimumSize", "CurvatureNormalAngle",
        ]
    else:
        write_order = [
            "CaptureCurvature", "CaptureProximity", "ElementSize",
            "MinimumSize", "ProximityMinimumSize", "DefeatureTolerance", "CurvatureNormalAngle",
        ]
    ordered_keys = [k for k in write_order if k in settings]
    for k in settings.keys():
        if k not in ordered_keys:
            ordered_keys.append(k)

    for key in ordered_keys:
        value = settings[key]
        try:
            if key in unit_map:
                fv = _fpos(value)
                if fv is None:
                    continue
                cur_val = _mm_value(_safe(mesh, key, None))
                try:
                    if cur_val is not None and abs(float(cur_val) - fv) < 1e-3:
                        applied["settings"].append(key)
                        continue
                except Exception:
                    pass
                setattr(mesh, key, Quantity(unit_map[key] % fv))
            else:
                want_bool = bool(value)
                cur_bool = _safe(mesh, key, None)
                if cur_bool is not None and bool(cur_bool) == want_bool:
                    applied["settings"].append(key)
                    continue
                setattr(mesh, key, want_bool)
            applied["settings"].append(key)
        except Exception:
            applied["errors"].append(u"%s: %s" % (key, _tail(traceback.format_exc(), 200)))

    sizes = (payload or {}).get("sizes") or {}
    methods = (payload or {}).get("methods") or {}
    _mesh_children = list(_model().Mesh.Children or [])

    # 先快速扫描现有尺寸控制项（仅遍历 Mesh.Children，无需全量扫描几何体）
    existing_size_ctrls = {}
    for c in _mesh_children:
        try:
            nm = _txt(c.Name)
        except Exception:
            continue
        if nm.startswith(u"SIZE_FIX_") or nm.startswith(u"METHOD_"):
            continue
        cat = _ctrl_category(nm)
        if cat and cat not in existing_size_ctrls:
            existing_size_ctrls[cat] = c

    _missing_size_cats = [c for c in sizes if c not in existing_size_ctrls]
    _cached_grouped = None
    _cached_owners = None
    _need_body_scan = bool(_missing_size_cats) or bool(methods)
    if _need_body_scan:
        try:
            _recs = _body_records()
            _cached_grouped, _cached_owners = _plan_groups(_recs)
        except Exception:
            _cached_grouped, _cached_owners = None, None

    if sizes:
        # 仅当存在缺失控制项时，才扫描 Geometry 分组并补建
        if _missing_size_cats:
            try:
                _grouped = _cached_grouped if _cached_grouped is not None else {}
                cat_ids = {}
                for _cat, _items in _grouped.items():
                    cat_ids[_cat] = [r["id"] for r in _items if r.get("id") is not None]
                if any(not cat_ids.get(c) for c in _missing_size_cats):
                    try:
                        for _g, _ids in _geom_group_ids().items():
                            if _g and _ids and not cat_ids.get(_g):
                                cat_ids[_g] = _ids
                    except Exception:
                        pass
                _total_new = len([c for c in _missing_size_cats if cat_ids.get(c)])
                _done_new = 0
                for cat in _missing_size_cats:
                    val = sizes[cat]
                    if _cancelled():
                        applied["errors"].append(u"已被用户停止（补建控制项阶段）")
                        applied["cancelled"] = True
                        break
                    ids = cat_ids.get(cat) or []
                    if not ids:
                        continue
                    _done_new += 1
                    _progress(u"apply", u"补建控制项", _done_new, max(_total_new, 1))
                    ctrl, err = _new_sizing(cat, ids, val)
                    if ctrl is None:
                        applied["errors"].append(u"新建 SIZE_%s 失败: %s" % (cat, err))
                    else:
                        existing_size_ctrls[cat] = ctrl
                        applied.setdefault("created", []).append(u"SIZE_%s=%g" % (cat, val))
                        if cat not in applied["sizes"]:
                            applied["sizes"].append(cat)
            except Exception:
                applied["errors"].append(u"补建控制项异常: %s" % _tail(traceback.format_exc(), 300))

        # 仅更新已有控制项（新建的控制项已在 _new_sizing 里写好尺寸，跳过重复写）
        _created_cats = set(applied["sizes"])
        for c in _mesh_children:
            try:
                nm = _txt(c.Name)
            except Exception:
                continue
            if nm.startswith(u"SIZE_FIX_") or nm.startswith(u"METHOD_"):
                continue      # 方法控制项没有 ElementSize
            cat = _ctrl_category(nm)
            if cat not in sizes or cat in _created_cats:
                continue
            if _cancelled():
                applied["errors"].append(u"已被用户停止")
                applied["cancelled"] = True
                break
            try:
                v = float(sizes[cat])
                v = max(SIZE_MIN, min(SIZE_MAX, v))
                cur_sz = _ctrl_size(c)
                if cur_sz is None or abs(float(cur_sz) - v) >= 1e-3:
                    c.ElementSize = Quantity(u"%.3f [mm]" % v)
                if cat not in applied["sizes"]:
                    applied["sizes"].append(cat)
            except Exception:
                applied["errors"].append(u"%s: %s" % (cat, _tail(traceback.format_exc(), 200)))

    if methods:
        try:
            applied["methods"] = _apply_methods(
                methods, (payload or {}).get("divisions") or {},
                grouped=_cached_grouped)
        except Exception:
            applied["errors"].append(u"methods: %s" % _tail(traceback.format_exc(), 400))

    applied["mesh_state"] = _txt(getattr(mesh, "ObjectState", u"-"))
    applied["ok"] = True
    # 仅在新建了控制项时才自动去重，避免无变更时额外耗时
    _has_new = bool(applied.get("created")) or bool(
        (applied.get("methods") or {}).get("created"))
    if _has_new:
        try:
            _dd = op_dedupe_controls({})
            if _dd.get("removed_count"):
                applied["deduped"] = _dd.get("removed")
        except Exception:
            pass
    return applied


def op_set_by_label(payload):
    """payload={"control","prop","label","max":N}"""
    cname = _txt((payload or {}).get("control") or u"")
    pname = _txt((payload or {}).get("prop") or u"")
    label = _txt((payload or {}).get("label") or u"")
    maxn = int((payload or {}).get("max") or 12)
    ctrl = None
    for c in (_mesh().Children or []):
        if _txt(_safe(c, "Name", u"")) == cname:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"找不到 %s" % cname}
    try:
        prop = ctrl.PropertyByAPIName(pname)
    except Exception as e:
        return {"ok": False, "error": _txt(e)}

    original = prop.InternalValue
    original_label = _txt(prop.StringValue)
    mapping = []

    # 先把当前值也记进映射
    mapping.append({"raw": _txt(original), "label": original_label})

    found = None
    # 1) 先试字符串
    try:
        prop.InternalValue = label
        cur = _txt(prop.StringValue)
        mapping.append({"raw": label, "label": cur})
        if cur.strip().lower() == label.strip().lower():
            found = label
    except Exception:
        pass

    # 2) 逐个数值枚举，读回标签
    if found is None:
        for i in range(0, maxn + 1):
            try:
                prop.InternalValue = i
                cur = _txt(prop.StringValue)
                mapping.append({"raw": i, "label": cur})
                if cur.strip().lower() == label.strip().lower():
                    found = i
                    break
            except Exception:
                continue

    if found is None:
        # 恢复原值
        try:
            prop.InternalValue = original
        except Exception:
            pass
        return {"ok": False, "error": u"没有找到标签为 %s 的取值" % label,
                "mapping": mapping, "restored": original_label}

    return {"ok": True, "set": found, "label_now": _txt(prop.StringValue),
            "mapping": mapping}


def op_set_string_value(payload):
    """按 StringValue 设置控制项属性；payload={"control","props":{"API名":"界面文字"}}"""
    cname = _txt((payload or {}).get("control") or u"")
    wants = (payload or {}).get("props") or {}
    ctrl = None
    for c in (_mesh().Children or []):
        if _txt(_safe(c, "Name", u"")) == cname:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"找不到 %s" % cname}

    results = []
    ok_all = True
    for pn, val in wants.items():
        entry = {"prop": pn, "want": val}
        try:
            prop = ctrl.PropertyByAPIName(_txt(pn))
            entry["before"] = _txt(prop.StringValue)
            prop.StringValue = _txt(val)
            entry["after"] = _txt(prop.StringValue)
            entry["ok"] = (entry["after"].strip().lower() == _txt(val).strip().lower())
            try:
                entry["caption"] = _txt(prop.Caption)
            except Exception:
                pass
        except Exception as e:
            entry["ok"] = False
            entry["error"] = _txt(e)
        ok_all = ok_all and entry.get("ok", False)
        results.append(entry)
    return {"ok": ok_all, "control": cname, "results": results}


def op_prop_dir(payload):
    """列出属性对象成员，并尝试读取合法取值"""
    cname = _txt((payload or {}).get("control") or u"")
    pname = _txt((payload or {}).get("prop") or u"")
    ctrl = None
    for c in (_mesh().Children or []):
        if _txt(_safe(c, "Name", u"")) == cname:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"找不到 %s" % cname}
    try:
        prop = ctrl.PropertyByAPIName(pname)
    except Exception as e:
        return {"ok": False, "error": _txt(e)}

    out = {"control": cname, "prop": pname, "members": [], "values": None,
           "display": None}
    try:
        out["members"] = [n for n in dir(prop) if not n.startswith("_")]
    except Exception as e:
        out["members_error"] = _txt(e)
    for attr in ("DisplayValue", "Value", "ValueString", "StringValue",
                 "SelectedValue", "DisplayString"):
        try:
            out["display_%s" % attr] = _txt(getattr(prop, attr))
        except Exception:
            pass
    for fn in ("GetValidValues", "GetValues", "GetAllowedValues",
               "GetPossibleValues", "GetEnumValues"):
        try:
            f = getattr(prop, fn)
            out["values"] = [_txt(v) for v in f()]
            out["values_via"] = fn
            break
        except Exception:
            pass
    for attr in ("ValidValues", "Options", "AllowedValues", "OptionsList"):
        try:
            v = getattr(prop, attr)
            vals = []
            for x in v:
                try:
                    vals.append(_txt(x))
                except Exception:
                    vals.append(repr(x))
            out["values"] = vals
            out["values_via"] = attr
            break
        except Exception:
            pass
    return {"ok": True, "result": out}


def op_src_target(payload):
    """读写 SourceTargetSelection（Src/Trg Selection）"""
    cname = _txt((payload or {}).get("control") or u"")
    set_to = _txt((payload or {}).get("set_to") or u"")
    ctrl = None
    for c in (_mesh().Children or []):
        if _txt(_safe(c, "Name", u"")) == cname:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"找不到 %s" % cname}

    out = {"control": cname}
    try:
        prop = ctrl.PropertyByAPIName(u"SourceTargetSelection")
    except Exception as e:
        return {"ok": False, "error": u"取不到属性: %s" % _txt(e)}

    for attr in ("DisplayValue", "InternalValue", "ParameterType", "Name"):
        try:
            v = getattr(prop, attr)
            out[attr] = _txt(v)
        except Exception:
            pass

    # 枚举取值
    options = []
    try:
        iv = prop.InternalValue
        import System
        t = iv.GetType()
        out["enum_type"] = _txt(t)
        options = list(System.Enum.GetNames(t))
        out["options"] = options
    except Exception as e:
        out["options_error"] = _txt(e)

    if set_to:
        done = False
        # 1) 枚举名精确/包含匹配
        for opt in options:
            if opt.lower() == set_to.lower() or set_to.lower() in opt.lower():
                try:
                    import System
                    iv = prop.InternalValue
                    v = System.Enum.Parse(iv.GetType(), opt, True)
                    prop.InternalValue = v
                    done = True
                    out["set_to"] = opt
                    break
                except Exception as e:
                    out["set_error"] = _txt(e)
        # 2) 直接写字符串
        if not done:
            try:
                prop.InternalValue = set_to
                done = True
                out["set_to"] = set_to
            except Exception as e:
                out["set_error"] = _txt(e)
        out["set_ok"] = done
        try:
            out["now_display"] = _txt(prop.DisplayValue)
        except Exception:
            pass
    return {"ok": True, "result": out}


def op_ui_props(payload):
    """列出控制项的可见属性（界面名）、显示值，以及指定属性的合法取值"""
    cname = _txt((payload or {}).get("control") or u"")
    want = (payload or {}).get("names") or []
    ctrl = None
    for c in (_mesh().Children or []):
        if _txt(_safe(c, "Name", u"")) == cname:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"找不到 %s" % cname}

    out = {"control": cname, "visible_names": [], "props": {}}
    try:
        out["visible_names"] = list(ctrl.GetVisiblePropertyNames())
    except Exception as e:
        out["visible_error"] = _txt(e)

    for nm in (want or out["visible_names"][:40]):
        entry = {}
        try:
            prop = ctrl.PropertyByName(_txt(nm))
        except Exception as e:
            out["props"][nm] = {"error": _txt(e)}
            continue
        for attr in ("DisplayValue", "InternalValue", "Name"):
            try:
                entry[attr] = _txt(getattr(prop, attr))
            except Exception:
                pass
        for attr in ("Options", "ValidValues", "AllowedValues", "Range"):
            try:
                v = getattr(prop, attr)
                entry[attr] = [_txt(x) for x in v] if hasattr(v, "__iter__") else _txt(v)
            except Exception:
                pass
        # 有些版本提供 GetValidValues()
        try:
            entry["valid"] = [_txt(x) for x in prop.GetValidValues()]
        except Exception:
            pass
        out["props"][nm] = entry
    return {"ok": True, "result": out}


def op_dir_mesh(payload):
    """列出 Mesh 对象上的可用成员（可按关键字过滤）"""
    keys = [k.lower() for k in ((payload or {}).get("filters")
                                or ["add", "sweep", "method", "size", "defeat"])]
    mesh = _mesh()
    out = {}
    try:
        names = [n for n in dir(mesh) if not n.startswith("_")]
    except Exception as e:
        return {"ok": False, "error": _txt(e)}
    for k in keys:
        out[k] = sorted(n for n in names if k in n.lower())
    return {"ok": True, "count": len(names), "groups": out}


def op_dir_control(payload):
    """列出控制项的 .NET 属性名（可按关键字过滤）"""
    cname = _txt((payload or {}).get("control") or u"")
    key = (_txt((payload or {}).get("filter") or u"")).lower()
    ctrl = None
    for c in (_mesh().Children or []):
        if _txt(_safe(c, "Name", u"")) == cname:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"找不到 %s" % cname}
    names = []
    try:
        for n in dir(ctrl):
            if n.startswith(u"_"):
                continue
            if key and key not in n.lower():
                continue
            names.append(n)
    except Exception as e:
        return {"ok": False, "error": _txt(e)}
    return {"ok": True, "names": sorted(names), "count": len(names)}


def op_set_src_thin(payload):
    """尝试多种属性名/取值，把 Sweep 的源面选择设为 Automatic Thin"""
    cname = _txt((payload or {}).get("control") or u"")
    ctrl = None
    for c in (_mesh().Children or []):
        if _txt(_safe(c, "Name", u"")) == cname:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"找不到 %s" % cname}

    names = [u"SrcSelection", u"SrcTrgSelection", u"SrcTrgSelectionType",
             u"SourceSelection", u"SweepSrcSelection"]
    values = [u"AutomaticThin", u"Automatic_Thin", u"AutoThin",
              u"Automatic Thin", u"Thin"]
    tried, ok_info = [], None

    # 先看看每个属性能不能枚举出候选值
    avail = {}
    for pn in names:
        try:
            obj = ctrl.PropertyByAPIName(pn)
            cur = obj.InternalValue
            entry = {"current": _txt(cur)}
            try:
                import System
                entry["options"] = list(System.Enum.GetNames(cur.GetType()))
            except Exception:
                pass
            avail[pn] = entry
        except Exception as e:
            avail[pn] = {"error": _txt(e)}

    for pn, info in avail.items():
        if "options" not in info:
            continue
        for v in values:
            if v not in info["options"]:
                continue
            try:
                obj = ctrl.PropertyByAPIName(pn)
                import System
                cur = obj.InternalValue
                t = cur.GetType()
                obj.InternalValue = System.Enum.Parse(t, v, True)
                tried.append(u"%s=%s 成功" % (pn, v))
                ok_info = {"prop": pn, "value": v}
                break
            except Exception as e:
                tried.append(u"%s=%s 失败: %s" % (pn, v, _txt(e)[:60]))
        if ok_info:
            break

    return {"ok": ok_info is not None, "set": ok_info,
            "available": avail, "tried": tried}


def op_method_props(payload):
    """读取方法控制项的可设置属性与枚举值；可选按 payload["set"] 赋值"""
    cname = _txt((payload or {}).get("control") or u"")
    ctrl = None
    for c in (_mesh().Children or []):
        if _txt(_safe(c, "Name", u"")) == cname:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"找不到控制项 %s" % cname}

    out = {"control": cname, "props": {}, "set_result": []}
    # 常见的扫掠属性
    prop_names = (payload or {}).get("names") or [
        u"Method", u"SrcSelection", u"FreeFaceMeshType",
        u"SweepNumberDivisions", u"SweepESizeType", u"SweepSizeBehavior",
        u"SweepThickness", u"SweepBiasType", u"SweepBiasValue",
        u"ElementOrder", u"Algorithm", u"SweepElementSize"]
    for pn in prop_names:
        try:
            val = getattr(ctrl, pn)
            txt = _txt(val)
            entry = {"value": txt}
            try:
                import System
                ent = System.Enum.GetNames(val.GetType())
                entry["options"] = list(ent)
            except Exception:
                pass
            out["props"][pn] = entry
        except Exception as e:
            out["props"][pn] = {"error": _txt(e)}

    wants = (payload or {}).get("set") or {}
    for pn, target in wants.items():
        done = False
        # 1) 直接按枚举名赋值
        try:
            cur = getattr(ctrl, pn)
            import System
            t = cur.GetType()
            v = System.Enum.Parse(t, _txt(target), True)
            setattr(ctrl, pn, v)
            out["set_result"].append(u"%s = %s（枚举）" % (pn, target))
            done = True
        except Exception:
            done = False
        if not done:
            # 2) 通过 PropertyByAPIName 写 InternalValue
            try:
                obj = ctrl.PropertyByAPIName(_txt(pn))
                obj.InternalValue = target
                out["set_result"].append(u"%s = %s（PropertyByAPIName）" % (pn, target))
                done = True
            except Exception as e:
                out["set_result"].append(u"%s 设置失败: %s" % (pn, _txt(e)))
    return {"ok": True, "result": out}


def _prop_string(ctrl, api_name):
    """读取属性：返回 (是否存在, 界面值, API名)"""
    try:
        prop = ctrl.PropertyByAPIName(api_name)
        return True, _txt(prop.StringValue), api_name
    except Exception:
        return False, u"", api_name


def op_cat_params_v2(payload):
    """精简参数面板：
       网格级: Defeature Size / Capture Curvature / Min(MinimumSize) / Nor(CurvatureNormalAngle)
       扫掠时: Src/Trg Selection（全选项）+ 层数(SweepNumberDivisions)
       payload={"category","control","method","set":{"api":value}}
    """
    cat = _txt((payload or {}).get("category") or u"")
    cname = _txt((payload or {}).get("control") or u"")
    method = _txt((payload or {}).get("method") or u"")
    mesh = _mesh()

    ctrl = None
    if cname:
        for c in (_mesh().Children or []):
            if _txt(_safe(c, "Name", u"")) == cname:
                ctrl = c
                break
    if ctrl is None and cat:
        for c in (_mesh().Children or []):
            if _txt(_safe(c, "Name", u"")) == cat:
                ctrl = c
                break
    if method in (u"", u"Automatic") and ctrl is not None:
        try:
            method = _txt(_safe(ctrl, "Method", u"Automatic"))
        except Exception:
            pass

    out = {"ok": True, "category": cat, "method": method, "params": []}

    def add(api, label, kind, value, options=None, scope="mesh"):
        item = {"api": api, "label": label, "kind": kind, "value": value,
                "scope": scope}
        if options:
            item["options"] = options
        out["params"].append(item)

    # ---- 网格级参数 ----
    try:
        add(u"DefeatureTolerance", u"Defeature Size",
            "length", _txt(getattr(mesh, "DefeatureTolerance")))
    except Exception:
        pass
    try:
        add(u"CaptureCurvature", u"Capture Curvature", "bool",
            bool(getattr(mesh, "CaptureCurvature")))
    except Exception:
        pass
    try:
        add(u"MinimumSize", u"Min（最小尺寸）", "length", _txt(getattr(mesh, "MinimumSize")))
    except Exception:
        pass
    try:
        add(u"CurvatureNormalAngle", u"Nor（曲率法向角）", "angle",
            _txt(getattr(mesh, "CurvatureNormalAngle")))
    except Exception:
        pass

    # ---- 扫掠参数（只要方法=扫掠就显示；没有控制项时给默认值） ----
    if method == u"Sweep":
        opts = [u"Automatic", u"Manual Source",
                u"Manual Source and Target", u"Manual Target",
                u"Automatic Thin"]
        val = u"Automatic"
        if ctrl is not None:
            try:
                ok, v2, _ = _prop_string(ctrl, u"SourceTargetSelection")
                if ok and v2:
                    val = v2
            except Exception:
                pass
        add(u"SourceTargetSelection", u"Src/Trg Selection", "enum", val,
            options=opts, scope="control" if ctrl is not None else "pending")

        div = u"2"                     # 扫掠默认 2 层
        if ctrl is not None:
            try:
                _d = _txt(getattr(ctrl, "SweepNumberDivisions")).strip()
                # 0 / 空 都视为"没设过"，显示默认 2
                if _d and not _d.startswith("0"):
                    div = _d
            except Exception:
                pass
        add(u"SweepNumberDivisions", u"层数（Number of Divisions）", "int", div,
            scope="control" if ctrl is not None else "pending")

    # ---- 应用修改 ----
    sets = (payload or {}).get("set") or {}
    applied, errors = [], []
    if sets and ctrl is None:
        return {"ok": False,
                "error": u"该类别还没有扫掠控制项：请先把方法设为扫掠并点「应用设置与尺寸」"}
    for api, val in sets.items():
            try:
                api = _txt(api)
                if api == u"SourceTargetSelection":
                    prop = ctrl.PropertyByAPIName(api)
                    done = False
                    for i in range(0, 8):
                        try:
                            prop.InternalValue = i
                            if _txt(prop.StringValue).strip().lower() == _txt(val).strip().lower():
                                done = True
                                break
                        except Exception:
                            break
                    if not done:
                        raise Exception("no matching label")
                    applied.append(api)
                elif api == u"SweepNumberDivisions":
                    setattr(ctrl, api, int(val))
                    applied.append(api)
                elif api == u"CaptureCurvature":
                    setattr(mesh, api, bool(val))
                    applied.append(api)
                else:
                    from Ansys.Core.Units import Quantity
                    unit = u" [deg]" if api == u"CurvatureNormalAngle" else u" [mm]"
                    setattr(mesh, api, Quantity(u"%s%s" % (val, unit)))
                    applied.append(api)
            except Exception:
                errors.append(u"%s: %s" % (api, _tail(traceback.format_exc(), 160)))
    out["applied"] = applied
    out["errors"] = errors
    return out


def _norm(s):
    out = []
    for ch in _txt(s).lower():
        if ch.isalnum():
            out.append(ch)
    return u"".join(out)


def op_quality_one(payload):
    """只计算一个质量指标（避免一次切换多个指标导致 Mechanical 内存爆掉）"""
    mesh = _mesh()
    nm = _txt((payload or {}).get("name") or u"Element Quality")
    out = {"ok": True, "name": nm, "elements": 0, "nodes": 0}

    try:
        out["elements"] = int(_safe(mesh, "Elements", 0))
        out["nodes"] = int(_safe(mesh, "Nodes", 0))
    except Exception:
        pass

    # 枚举名匹配（'Element Quality' -> ElementQuality）
    def _n(x):
        s = []
        for ch in _txt(x).lower():
            if ch.isalnum():
                s.append(ch)
        return u"".join(s)

    enum_name = None
    _METRIC_ALIASES = {
        u"orthogonalquality": u"OrthogonalAngle",
        u"orthogonal": u"OrthogonalAngle",
    }
    try:
        import System
        from Ansys.Mechanical.DataModel.Enums import MeshMetricType
        want = _n(nm)
        names = list(System.Enum.GetNames(MeshMetricType))
        alias_en = _METRIC_ALIASES.get(want)
        if alias_en and alias_en in names:
            enum_name = alias_en
        if enum_name is None:
            for en in names:
                if _n(en) == want:
                    enum_name = en
                    break
        if enum_name is None:
            for en in names:
                if want and (want in _n(en) or _n(en) in want):
                    enum_name = en
                    break
    except Exception:
        enum_name = None

    set_ok = False
    if enum_name:
        try:
            from Ansys.Mechanical.DataModel.Enums import MeshMetricType
            mesh.MeshMetric = getattr(MeshMetricType, enum_name)
            set_ok = True
            out["enum"] = enum_name
        except Exception:
            set_ok = False
    if not set_ok:
        try:
            mesh.MeshMetric = nm
            set_ok = True
        except Exception as e:
            return {"ok": False, "error": _txt(e), "name": nm}

    for attr, key in ((u"Minimum", u"min"), (u"Maximum", u"max"),
                      (u"Average", u"avg"), (u"StandardDeviation", u"std")):
        try:
            out[key] = _txt(getattr(mesh, attr))
        except Exception:
            pass
    return out


def op_quality_metrics(payload):
    """读取网格质量指标（Element Quality / Aspect Ratio / Skewness / Jacobian ...）"""
    mesh = _mesh()
    out = {"ok": True, "metrics": [], "unavailable": [], "elements": 0, "nodes": 0,
           "available_names": []}

    try:
        out["elements"] = int(_safe(mesh, "Elements", 0))
        out["nodes"] = int(_safe(mesh, "Nodes", 0))
    except Exception:
        pass

    # 1) 界面上的指标名
    names = []
    try:
        n = int(getattr(mesh, "NumberOfMeshQualityMetrics"))
        for i in range(n):
            try:
                nm = _txt(mesh.GetVolumeMeshQualityName(i))
                if nm:
                    names.append(nm)
            except Exception:
                pass
    except Exception:
        pass
    out["available_names"] = names
    only = (payload or {}).get("only")
    if only:
        wanted = set(_norm(x) for x in only)
        names = [x for x in names if _norm(x) in wanted]

    # 2) 枚举成员名（用于匹配）
    enum_pairs = []
    try:
        import System
        from Ansys.Mechanical.DataModel.Enums import MeshMetricType
        for en in System.Enum.GetNames(MeshMetricType):
            enum_pairs.append((_norm(en), en))
    except Exception:
        pass

    _METRIC_ALIASES2 = {
        u"orthogonalquality": u"OrthogonalAngle",
        u"orthogonal": u"OrthogonalAngle",
    }

    def resolve(nm):
        key = _norm(nm)
        alias_en = _METRIC_ALIASES2.get(key)
        if alias_en:
            for nk, en in enum_pairs:
                if en == alias_en:
                    return en
        for nk, en in enum_pairs:
            if nk == key:
                return en
        for nk, en in enum_pairs:
            if key and (key in nk or nk in key):
                return en
        return None

    for nm in names:
        item = {"name": nm}
        try:
            item["warning_limit"] = _txt(mesh.GetVolumeMeshQualityWarningLimit(nm))
            item["error_limit"] = _txt(mesh.GetVolumeMeshQualityErrorLimit(nm))
        except Exception:
            pass
        en = resolve(nm)
        set_ok = False
        if en:
            try:
                from Ansys.Mechanical.DataModel.Enums import MeshMetricType
                mesh.MeshMetric = getattr(MeshMetricType, en)
                set_ok = True
                item["enum"] = en
            except Exception:
                set_ok = False
        if not set_ok:
            try:
                mesh.MeshMetric = nm
                set_ok = True
            except Exception as e:
                out["unavailable"].append({"name": nm, "error": _txt(e)})
                continue
        for attr, key in ((u"Minimum", u"min"), (u"Maximum", u"max"),
                          (u"Average", u"avg"), (u"StandardDeviation", u"std")):
            try:
                item[key] = _txt(getattr(mesh, attr))
            except Exception:
                pass
        out["metrics"].append(item)

    return out


def op_probe_perbody2(payload):
    """再试几种读取顺序，看哪种能拿到逐体数值"""
    mesh = _mesh()
    res = {"tries": []}

    def snap(tag, b):
        d = {"tag": tag, "body": _txt(_safe(b, "Name", u""))}
        for attr in ("Minimum", "Maximum", "Average"):
            try:
                d[attr] = _txt(getattr(b, attr))
            except Exception as e:
                d[attr + "_err"] = _txt(e)
        res["tries"].append(d)

    try:
        from Ansys.Mechanical.DataModel.Enums import MeshMetricType
        mesh.MeshMetric = MeshMetricType.Skewness
    except Exception as e:
        res["set_err"] = _txt(e)

    body = None
    for b in _bodies():
        if _txt(_safe(b, "ObjectState", u"")) == u"Meshed":
            body = b
            break
    if body is None:
        return {"ok": False, "error": u"没有已划网格的体"}

    snap("set后立即读", body)
    time.sleep(1.0)
    snap("等1秒再读", body)
    try:
        res["body_metric_getter"] = _txt(body.MeshMetric)
    except Exception as e:
        res["body_metric_getter_err"] = _txt(e)
    snap("读MeshMetric后再读", body)
    try:
        _ = mesh.Minimum
    except Exception:
        pass
    snap("读全局后再读", body)
    try:
        body.GenerateMesh()
    except Exception as e:
        res["genmesh_err"] = _txt(e)[:80]
    snap("GenerateMesh后读", body)
    return {"ok": True, "result": res}


def op_probe_perbody(payload):
    out = {"steps": []}
    mesh = _mesh()

    def rec(k, v):
        out["steps"].append({k: _txt(v)})

    # 全局设 Skewness
    try:
        from Ansys.Mechanical.DataModel.Enums import MeshMetricType
        mesh.MeshMetric = MeshMetricType.Skewness
        rec("global_set", "Skewness")
        rec("global_min", mesh.Minimum)
        rec("global_max", mesh.Maximum)
    except Exception as e:
        rec("global_error", e)

    # 取一个已划网格的体
    body = None
    for b in _bodies():
        if _txt(_safe(b, "ObjectState", u"")) == u"Meshed":
            body = b
            break
    if body is not None:
        rec("body", _safe(body, "Name", u""))
        try:
            from Ansys.Mechanical.DataModel.Enums import MeshMetricType
            body.MeshMetric = MeshMetricType.Skewness
            rec("body_metric_set", "Skewness")
        except Exception as e:
            rec("body_metric_error", e)
        for attr in ("Minimum", "Maximum", "Average", "StandardDeviation",
                     "Elements", "Nodes"):
            try:
                rec("body_" + attr, getattr(body, attr))
            except Exception as e:
                rec("body_" + attr + "_err", e)

    # 其它入口
    for path in ("DataModel.MeshData", "DataModel.Project.Model.MeshData"):
        try:
            obj = _extapi()
            for part in path.split("."):
                obj = getattr(obj, part)
            names = [n for n in dir(obj) if not n.startswith("_")]
            out["meshdata_path"] = path
            out["meshdata_members"] = [n for n in names
                                       if "etric" in n or "quality" in n.lower()][:20]
            break
        except Exception as e:
            out.setdefault("meshdata_try", []).append({path: _txt(e)})

    return {"ok": True, "result": out}


def op_quality_for_bodies(payload):
    """给指定体做质量分析：只设一次指标，只读这些体（范围小、开销低）"""
    mesh = _mesh()
    nm = _txt((payload or {}).get("metric") or u"Element Quality")
    names = [_txt(x) for x in ((payload or {}).get("names") or [])]
    out = {"ok": True, "metric": nm, "bodies": [], "elements": 0,
           "set_metric": False}

    def _n(x):
        s = []
        for ch in _txt(x).lower():
            if ch.isalnum():
                s.append(ch)
        return u"".join(s)

    enum_name = None
    try:
        import System
        from Ansys.Mechanical.DataModel.Enums import MeshMetricType
        want = _n(nm)
        names_all = list(System.Enum.GetNames(MeshMetricType))
        for en in names_all:
            if _n(en) == want:
                enum_name = en
                break
        if enum_name is None:
            for en in names_all:
                if want and (want in _n(en) or _n(en) in want):
                    enum_name = en
                    break
        if enum_name:
            mesh.MeshMetric = getattr(MeshMetricType, enum_name)
            out["set_metric"] = True
            out["enum"] = enum_name
    except Exception as e:
        out["metric_error"] = _txt(e)

    try:
        out["elements"] = int(_safe(mesh, "Elements", 0))
    except Exception:
        pass

    want_set = set(names)
    for b in _bodies():
        _sup = bool(_safe(b, "Suppressed", False))
        bn = _txt(_safe(b, "Name", u""))
        if want_set and bn not in want_set:
            continue
        item = {"name": bn}
        try:
            item["min"] = _num(_safe(b, "Minimum"))
            item["max"] = _num(_safe(b, "Maximum"))
            item["avg"] = _num(_safe(b, "Average"))
            item["std"] = _num(_safe(b, "StandardDeviation"))
        except Exception as e:
            item["error"] = _txt(e)
        try:
            item["elements"] = int(_safe(b, "Elements", 0))
        except Exception:
            item["elements"] = 0
        try:
            item["meshed"] = (_txt(_safe(b, "ObjectState", u"")) == u"Meshed")
        except Exception:
            item["meshed"] = False
        out["bodies"].append(item)
    return out


def op_read_body_quality(payload):
    """纯读取：不设置 MeshMetric，只读当前指标及各体的 min/max/avg。
       Mechanical 里已选好的指标才会被算过；本操作不触发任何重算。
    """
    mesh = _mesh()
    out = {"ok": True, "metric": None, "bodies": [], "elements": 0}

    try:
        out["metric"] = _txt(mesh.MeshMetric)
    except Exception as e:
        out["metric_error"] = _txt(e)
    try:
        out["elements"] = int(_safe(mesh, "Elements", 0))
    except Exception:
        pass
    try:
        out["global_min"] = _num(_safe(mesh, "Minimum"))
        out["global_max"] = _num(_safe(mesh, "Maximum"))
    except Exception:
        pass

    limit = int((payload or {}).get("limit") or 0)
    only = (payload or {}).get("names")
    only_set = set(_txt(x) for x in only) if only else None
    n = 0
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        if only_set is not None and _txt(_safe(b, "Name", u"")) not in only_set:
            continue
        if limit and n >= limit:
            break
        n += 1
        item = {"name": _txt(_safe(b, "Name", u""))}
        try:
            item["min"] = _num(_safe(b, "Minimum"))
            item["max"] = _num(_safe(b, "Maximum"))
            item["avg"] = _num(_safe(b, "Average"))
            item["std"] = _num(_safe(b, "StandardDeviation"))
        except Exception as e:
            item["error"] = _txt(e)
        try:
            item["elements"] = int(_safe(b, "Elements", 0))
        except Exception:
            item["elements"] = 0
        try:
            item["meshed"] = (_txt(_safe(b, "ObjectState", u"")) == u"Meshed")
        except Exception:
            item["meshed"] = False
        out["bodies"].append(item)
    return out


def op_body_quality(payload):
    """按体读取质量指标：payload={"metric":"Element Quality"}
       全局只设置一次指标，然后逐个体读 Minimum/Maximum/Average（避免反复重算）
    """
    mesh = _mesh()
    nm = _txt((payload or {}).get("metric") or u"Element Quality")
    out = {"ok": True, "metric": nm, "bodies": [], "elements": 0}

    def _n(x):
        s = []
        for ch in _txt(x).lower():
            if ch.isalnum():
                s.append(ch)
        return u"".join(s)

    enum_name = None
    try:
        import System
        from Ansys.Mechanical.DataModel.Enums import MeshMetricType
        want = _n(nm)
        for en in System.Enum.GetNames(MeshMetricType):
            if _n(en) == want:
                enum_name = en
                break
        if enum_name is None:
            for en in System.Enum.GetNames(MeshMetricType):
                if want and (want in _n(en) or _n(en) in want):
                    enum_name = en
                    break
    except Exception:
        enum_name = None

    try:
        if enum_name:
            from Ansys.Mechanical.DataModel.Enums import MeshMetricType
            mesh.MeshMetric = getattr(MeshMetricType, enum_name)
            out["enum"] = enum_name
        else:
            mesh.MeshMetric = nm
    except Exception as e:
        return {"ok": False, "error": _txt(e), "metric": nm}

    try:
        out["elements"] = int(_safe(mesh, "Elements", 0))
    except Exception:
        pass
    # 关键：先读一次全局统计，触发 Mechanical 完成该指标的计算
    #      （否则逐体 Minimum/Maximum 会是 0）
    try:
        _gmin = mesh.Minimum
        _gmax = mesh.Maximum
        out["global_min"] = _num(_gmin)
        out["global_max"] = _num(_gmax)
    except Exception as e:
        out["global_error"] = _txt(e)
    time.sleep(0.8)

    limit = int((payload or {}).get("limit") or 0)
    seen = 0
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        if limit and seen >= limit:
            break
        seen += 1
        item = {"name": _txt(_safe(b, "Name", u""))}
        try:
            item["min"] = _num(_safe(b, "Minimum"))
            item["max"] = _num(_safe(b, "Maximum"))
            item["avg"] = _num(_safe(b, "Average"))
            item["std"] = _num(_safe(b, "StandardDeviation"))
            if item["min"] is None:
                item["error"] = u"Minimum 不可读"
        except Exception as _e:
            item["error"] = _txt(_e)
        try:
            item["mesh_metric_now"] = _txt(b.MeshMetric)
        except Exception as _e2:
            item["mesh_metric_err"] = _txt(_e2)
        try:
            item["elements"] = int(_safe(b, "Elements", 0))
        except Exception:
            item["elements"] = 0
        try:
            item["meshed"] = (_txt(_safe(b, "ObjectState", u"")) == u"Meshed")
        except Exception:
            item["meshed"] = False
        out["bodies"].append(item)

    return out


def op_dir_body(payload):
    """列出体对象成员（默认过滤 metric/quality/element/node）"""
    want = _txt((payload or {}).get("body") or u"")
    keys = [k.lower() for k in ((payload or {}).get("filters")
                                or ["metric", "quality", "element", "node", "mesh"])]
    target = None
    for b in _bodies():
        if _txt(_safe(b, "Name", u"")) == want:
            target = b
            break
    if target is None:
        return {"ok": False, "error": u"找不到体 %s" % want}
    try:
        names = [n for n in dir(target) if not n.startswith("_")]
    except Exception as e:
        return {"ok": False, "error": _txt(e)}
    out = {}
    for k in keys:
        out[k] = sorted(n for n in names if k in n.lower())
    return {"ok": True, "count": len(names), "groups": out}


def op_body_counts(payload):
    """每个体的单元数/节点数，按单元数降序"""
    rows = []
    total_e = 0
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        nm = _txt(_safe(b, "Name", u""))
        e = n = 0
        got = False
        for attr in (u"ElementCount", u"Elements"):
            try:
                e = int(getattr(b, attr))
                got = True
                break
            except Exception:
                continue
        for attr in (u"NodeCount", u"Nodes"):
            try:
                n = int(getattr(b, attr))
                break
            except Exception:
                continue
        if not got:
            # 估算：体积 / (当前类尺寸)^3
            vol = _vol_value(_safe(b, "Volume", 0))
            e = int(vol / (10.0 ** 3)) if vol else 0
        total_e += e
        rows.append({"name": nm, "elements": e, "nodes": n,
                     "meshed": (_txt(_safe(b, "ObjectState", u"")) == u"Meshed")})
    rows.sort(key=lambda d: -d["elements"])
    return {"ok": True, "count": len(rows), "total_elements": total_e, "bodies": rows}


def _shape_stats(body):
    """返回 (面数, 边数)；失败时 (None, None)"""
    try:
        geo = body.GetGeoBody()
    except Exception:
        return None, None
    try:
        nf = len(list(geo.Faces))
    except Exception:
        nf = None
    try:
        ne = len(list(geo.Edges))
    except Exception:
        ne = None
    return nf, ne


def op_diagnose(payload):
    """网格失败诊断：结合形状规整度给出原因与建议（不盲目推荐扫掠）"""
    limit = int((payload or {}).get("shape_limit") or 40)
    rows = []
    count = 0
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        if _txt(_safe(b, "ObjectState", u"")) == u"Meshed":
            continue
        count += 1
        nm = _txt(_safe(b, "Name", u""))
        dims = sorted([_mm_value(_safe(b, "LengthX", 0)),
                       _mm_value(_safe(b, "LengthY", 0)),
                       _mm_value(_safe(b, "LengthZ", 0))])
        vol = _vol_value(_safe(b, "Volume", 0))
        bbox = dims[0] * dims[1] * dims[2] or 1.0
        fill = max(0.0, min(1.0, vol / bbox)) if vol else 0.0
        d1, d2, d3 = dims
        wall = d1 if fill >= 0.6 else max(0.3, 0.5 * d2 * (1.0 - max(0.0, 1.0 - fill) ** 0.5))
        aspect = (d3 / d1) if d1 else 0

        faces = edges = None
        if count <= limit:
            faces, edges = _shape_stats(b)

        # 形状规整度：面少、边少、有一定长细比 -> 扫掠成功率高
        regular = None
        if faces is not None and edges is not None:
            regular = (faces <= 30 and edges <= 90 and aspect >= 4.0)

        cause, fix, level = u"", u"", u"warn"
        if regular:
            level = u"high"
            cause = u"规整件（%d 面/%d 边）划不出：壁厚 %.1fmm 与单元尺寸不匹配" % (
                faces, edges, wall)
            fix = u"改扫掠 + Automatic Thin（形状规整，成功率高）"
        elif faces is not None and not regular:
            level = u"high"
            cause = u"形状不规则（%d 面/%d 边，长细比 %.0f）" % (faces, edges, aspect)
            fix = u"不建议扫掠；优先把局部尺寸降到 %.1fmm，或加大 Defeature Size / 虚拟拓扑" % max(
                6.0, round(2.5 * wall, 1))
        elif fill < 0.6 and wall < 3.0 and aspect >= 12:
            level = u"high"
            cause = u"极薄壁长梁（壁厚 %.1fmm、长细比 %.0f）" % (wall, aspect)
            fix = u"确认形状是否规整：规整则扫掠+Automatic Thin；否则加厚壁或做几何简化"
        elif fill < 0.6 and wall < 8.0:
            level = u"high"
            cause = u"薄壁件（壁厚 %.1fmm）壁内放不下单元" % wall
            fix = u"局部尺寸降到 %.1fmm 或加去特征" % max(6.0, round(2.5 * wall, 1))
        elif aspect >= 20:
            cause = u"长细比过大（%.0f）" % aspect
            fix = u"规整则扫掠；否则放大局部尺寸减少长条单元"
        else:
            cause = u"几何局部特征（面数多/小面多）"
            fix = u"加大 Defeature Size 或做虚拟拓扑"

        rows.append({"name": nm, "level": level, "cause": cause, "fix": fix,
                     "wall": round(wall, 2), "aspect": round(aspect, 1),
                     "faces": faces, "edges": edges, "regular": regular,
                     "dims": [round(x, 1) for x in dims]})
    return {"ok": True, "count": len(rows), "bodies": rows,
            "shape_checked": min(count, limit)}


def op_set_methods_thin(payload):
    """批量设 Sweep + Automatic Thin；payload={"categories":[...]}"""
    cats = (payload or {}).get("categories") or []
    recs = _body_records()
    grouped, _owners = _plan_groups(recs)
    ok_list, bad = [], []
    for cat in cats:
        ids = [r["id"] for r in grouped.get(cat, []) if r.get("id") is not None]
        if not ids:
            bad.append(u"%s：找不到体" % cat)
            continue
        ok, err = _set_method_for(cat, ids, u"Sweep")
        if not ok:
            bad.append(u"%s：%s" % (cat, err))
            continue
        # 设 Automatic Thin
        ctrl = None
        for c in (_mesh().Children or []):
            if _txt(_safe(c, "Name", u"")) == u"METHOD_" + cat:
                ctrl = c
                break
        if ctrl is None:
            bad.append(u"%s：方法控制项未创建" % cat)
            continue
        try:
            prop = ctrl.PropertyByAPIName(u"SourceTargetSelection")
            done = False
            for i in range(0, 8):
                prop.InternalValue = i
                if _txt(prop.StringValue).strip().lower() == u"automatic thin":
                    done = True
                    break
            if done:
                ok_list.append(cat)
            else:
                bad.append(u"%s：设不了 Automatic Thin" % cat)
        except Exception:
            bad.append(u"%s：%s" % (cat, _tail(traceback.format_exc(), 120)))
    return {"ok": not bad, "done": ok_list, "failed": bad}


def op_validate_controls(payload):
    """逐个校验 Mesh 里已有的尺寸/方法控制项
       返回每个控制项：类别、体数、尺寸、方法、状态、问题列表（fatal/warn）
    """
    out = {"ok": True, "controls": [], "fatal": [], "warn": [],
           "settings": {}, "errors": []}
    mesh = _mesh()

    def mm(obj, name, default=0.0):
        try:
            return _mm_value(_safe(obj, name, 0))
        except Exception:
            return default

    g_min = mm(mesh, "MinimumSize")
    g_def = mm(mesh, "DefeatureTolerance")
    g_size = mm(mesh, "ElementSize")
    out["settings"] = {"ElementSize": g_size, "MinimumSize": g_min,
                       "DefeatureTolerance": g_def}

    ok_states = (u"FullyDefined", u"Solved", u"UpToDate", u"NotSolved", u"")

    for c in list(mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        cat = _txt(_safe(c, "DataModelObjectCategory", u"")) or u""
        low = cat.lower()
        is_sizing = (u"sizing" in low) or nm.startswith(u"SIZE_")
        is_method = (u"method" in low) or nm.startswith(u"METHOD_")
        if not (is_sizing or is_method):
            continue
        item = {"name": nm, "category": cat,
                "kind": ("sizing" if is_sizing else "method"),
                "bodies": 0, "size_mm": None, "method": None,
                "state": u"", "problems": [], "fatal": [], "warn": []}
        try:
            ids = [int(x) for x in (_safe(_safe(c, "Location"), "Ids") or [])]
            item["bodies"] = len(ids)
        except Exception:
            ids = []
            item["bodies"] = 0
        if not ids:
            item["fatal"].append(u"作用域为空（控制项没有指定任何体）")

        if is_sizing:
            sz = mm(c, "ElementSize")
            item["size_mm"] = round(sz, 2) if sz > 0 else None
            if sz <= 0:
                item["fatal"].append(u"未设置尺寸（ElementSize 为空）")
            else:
                if g_min > 0 and sz < g_min:
                    item["warn"].append(
                        u"尺寸 %.2f 小于全局最小尺寸 %.2f（会被顶住）" % (sz, g_min))
                if g_def > 0 and sz < g_def:
                    item["warn"].append(
                        u"尺寸 %.2f 小于去特征尺寸 %.2f（细碎特征会被吃掉）" % (sz, g_def))
                if g_size > 0 and sz > g_size * 2.5:
                    item["warn"].append(
                        u"尺寸 %.2f 明显大于全局 %.2f（网格会很粗）" % (sz, g_size))
            try:
                beh = _txt(_safe(c, "Behavior", u""))
                if not beh:
                    item["warn"].append(u"Behavior 为空")
            except Exception:
                pass

        if is_method:
            mth = u""
            try:
                mth = _txt(_safe(c, "Method", u""))
            except Exception:
                mth = u""
            item["method"] = mth or None
            if not mth:
                item["fatal"].append(u"方法类型未设置")
            else:
                ml = mth.lower()
                if "sweep" in ml:
                    # 扫掠需要源/目标面或可扫掠拓扑
                    try:
                        has_src = bool(_safe(_safe(c, "SweepNumberDivisions"), None) is not None)
                    except Exception:
                        has_src = True
                    try:
                        nm_div = int(_mm_value(_safe(c, "SweepNumberDivisions", 0)) or 0)
                    except Exception:
                        nm_div = 0
                    if nm_div < 1:
                        item["warn"].append(u"扫掠层数未设置（穿过厚度方向的分段数=空）；薄板建议 2 层，点「应用设置与尺寸」会自动写入")
                if "hex" in ml or "multizone" in ml:
                    pass
            try:
                _eo = _txt(_safe(c, "ElementOrder", u""))
            except Exception:
                _eo = u""

        st = u""
        for key in ("ObjectState", "State"):
            try:
                st = _txt(_safe(c, key, u""))
                if st:
                    break
            except Exception:
                continue
        # 记录扫掠层数，便于确认薄板是否真的写了 2 层
        try:
            if is_method:
                item["divisions"] = int(_mm_value(_safe(c, "SweepNumberDivisions", 0)) or 0)
        except Exception:
            item["divisions"] = None
        item["state"] = st
        if st and st not in ok_states:
            item["fatal"].append(u"控制项状态异常：%s" % st)

        item["problems"] = item["fatal"] + item["warn"]
        if item["fatal"]:
            out["fatal"].append({"name": nm, "problems": item["fatal"]})
        elif item["warn"]:
            out["warn"].append({"name": nm, "problems": item["warn"]})
        out["controls"].append(item)

    # 网格对象本身的状态
    try:
        out["mesh_state"] = [_txt(_safe(mesh, "ObjectState", u"")),
                             _txt(_safe(mesh, "State", u""))]
    except Exception:
        out["mesh_state"] = []
    return out


def op_pre_mesh_check(payload):
    """网格化前检查；payload={"fix": true} 表示自动修正可修项"""
    do_fix = bool((payload or {}).get("fix", True))
    mesh = _mesh()
    res = {"ok": True, "errors": [], "warnings": [], "fixes": [],
           "settings": {}, "states": {}}

    def mm(obj, name):
        try:
            return _mm_value(_safe(obj, name, 0))
        except Exception:
            return 0.0

    esize = mm(mesh, "ElementSize")
    mini = mm(mesh, "MinimumSize")
    defe = mm(mesh, "DefeatureTolerance")
    prox_on = bool(_safe(mesh, "CaptureProximity", False))
    pmini = mm(mesh, "ProximityMinimumSize")
    res["settings"] = {"ElementSize": esize, "MinimumSize": mini,
                       "ProximityMinimumSize": pmini,
                       "DefeatureTolerance": defe,
                       "CaptureProximity": prox_on}

    # --- 1) 黄色项：MinimumSize 必须 >= DefeatureTolerance ---
    if mini > 0 and defe > 0 and mini < defe:
        if do_fix:
            try:
                from Ansys.Core.Units import Quantity
                new_defe = round(max(0.01, mini * 0.5), 4)
                mesh.DefeatureTolerance = Quantity(u"%.4f [mm]" % new_defe)
                res["fixes"].append(
                    u"去特征 %.3g > 最小尺寸 %.3g -> 已将去特征自动降为 %.3g mm" % (defe, mini, new_defe))
                defe = new_defe
                res["settings"]["DefeatureTolerance"] = defe
            except Exception:
                res["errors"].append(u"最小尺寸 < 去特征，自动修正失败")
        else:
            res["errors"].append(
                u"最小尺寸 %.2f < 去特征尺寸 %.2f（黄色项，网格会生成失败）" % (mini, defe))

    # --- 1b) 黄色项：开启 CaptureProximity 时，ProximityMinimumSize 必须 >= DefeatureTolerance ---
    if prox_on and defe > 0 and (pmini <= 0 or pmini < defe):
        if do_fix:
            try:
                from Ansys.Core.Units import Quantity
                target_pmin = mini if (mini > 0 and mini >= defe) else defe
                mesh.ProximityMinimumSize = Quantity(u"%.4f [mm]" % target_pmin)
                res["fixes"].append(
                    u"开启邻近捕捉时 Proximity Min Size(%.3g) < Defeature(%.3g) -> 已同步设为 %.3g mm"
                    % (pmini, defe, target_pmin))
                pmini = target_pmin
                res["settings"]["ProximityMinimumSize"] = pmini
            except Exception:
                res["errors"].append(u"Proximity Min Size < 去特征，自动修正失败")
        else:
            res["errors"].append(
                u"开启邻近捕捉时 Proximity Min Size(%.3g) < 去特征(%.3g)（黄色项）" % (pmini, defe))

    # --- 2) 网格状态 ---
    st = _txt(_safe(mesh, "ObjectState", u""))
    sd = _txt(_safe(mesh, "State", u""))
    res["states"]["mesh"] = [st, sd]
    if st == u"UnderDefined" or sd == u"Unfulfilled":
        res["errors"].append(
            u"网格对象状态 %s/%s（必填项不满足，通常是上面的黄色项）" % (st, sd))

    # --- 3) 控制项检查 ---
    bad_scope, not_defined = [], []
    sizes_below_min = []
    for c in list(mesh.Children or []):
        nm = _txt(_safe(c, "Name", u""))
        ost = _txt(_safe(c, "ObjectState", u""))
        if ost not in (u"FullyDefined", u"Solved", u"UpToDate", u"NotSolved", u""):
            not_defined.append(u"%s(%s)" % (nm, ost))
        try:
            n = len(list(_safe(_safe(c, "Location"), "Ids") or []))
        except Exception:
            n = 0
        if n == 0:
            bad_scope.append(nm)
        if nm.startswith(u"SIZE_") or (not nm.startswith(u"METHOD_")):
            sz = mm(c, "ElementSize")
            if sz > 0 and mini > 0 and sz < mini:
                sizes_below_min.append(u"%s(%.1f<%.1f)" % (nm, sz, mini))

    if not_defined:
        res["warnings"].append(u"状态异常的控制项: " + u", ".join(not_defined[:6]))
    if bad_scope:
        res["errors"].append(u"作用域为空的控制项: " + u", ".join(bad_scope[:6]))
    if sizes_below_min:
        res["warnings"].append(
            u"局部尺寸小于最小尺寸（会被顶住）: " + u", ".join(sizes_below_min[:6]))

    # --- 4) 覆盖检查 ---
    try:
        plan = op_read_plan({})
        if plan.get("uncovered_count"):
            res["warnings"].append(u"有 %d 个体未被任何控制项覆盖"
                                   % plan["uncovered_count"])
    except Exception:
        pass

    res["ok"] = not res["errors"]
    return res


def op_mesh(payload):
    """清空并生成网格（含黄色项前置校验与超时保护）"""
    mesh = _mesh()
    started = time.time()
    fixes = []

    # ---- 前置检查：任何 error 直接拒绝网格化，避免长时间空转 ----
    try:
        chk = op_pre_mesh_check({"fix": True})
        fixes.extend(chk.get("fixes") or [])
        if not chk.get("ok"):
            return {"ok": False, "elements": 0, "nodes": 0,
                    "fixes": fixes,
                    "precheck": chk,
                    "error": u"网格前检查未通过：" + u"；".join(chk.get("errors") or [])}
    except Exception:
        pass

    # ---- 黄色项校验：MinimumSize >= DefeatureTolerance ----
    try:
        mini = _mm_value(_safe(mesh, "MinimumSize", 0))
        defe = _mm_value(_safe(mesh, "DefeatureTolerance", 0))
        if mini > 0 and defe > 0 and mini < defe:
            from Ansys.Core.Units import Quantity
            new_mini = round(defe + 0.5, 2)
            mesh.MinimumSize = Quantity(u"%.3f [mm]" % new_mini)
            fixes.append(u"最小尺寸 %.2f < 去特征 %.2f，已自动提到 %.2f（去特征+0.5）" % (mini, defe, new_mini))
    except Exception:
        pass

    # ---- 若网格仍处于 UnderDefined/Unfulfilled，说明还有必填项缺失 ----
    st0 = _txt(_safe(mesh, "ObjectState", u""))
    sd0 = _txt(_safe(mesh, "State", u""))
    if st0 == u"UnderDefined" or sd0 == u"Unfulfilled":
        return {"ok": False, "elements": 0, "nodes": 0,
                "mesh_state": st0, "mesh_detail": sd0, "fixes": fixes,
                "error": u"网格处于 %s/%s（有必填项不满足，通常是 最小尺寸 < 去特征尺寸），"
                         u"已停止以免长时间空转" % (st0, sd0)}
    if (payload or {}).get("clear"):
        try:
            mesh.ClearGeneratedData()
        except Exception:
            pass
    try:
        _stamp_write(mesh_start_ts=time.time())
    except Exception:
        pass
    timeout = int((payload or {}).get("timeout", 1800))
    try:
        mesh.GenerateMesh()
    except Exception:
        return {"ok": False, "error": _tail(traceback.format_exc(), 1500)}

    elements = 0
    nodes = 0
    idle_limit = min(timeout, 240)      # 无单元时最多等 4 分钟
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            elements, nodes = _counts()
        except Exception:
            elements, nodes = 0, 0
        if elements > 0:
            break
        if time.time() - started > idle_limit:
            break
        if _cancelled():
            return {"ok": False, "cancelled": True, "elements": elements,
                    "nodes": nodes, "error": u"已被用户停止"}
        time.sleep(2)

    # 体状态复查
    counts = {}
    failed = []
    try:
        for b in _bodies():
            try:
                if b.Suppressed:
                    continue
            except Exception:
                pass
            st = u"?"
            try:
                st = _txt(b.ObjectState)
            except Exception:
                pass
            counts[st] = counts.get(st, 0) + 1
            if st != u"Meshed":
                failed.append({"name": _txt(b.Name), "state": st})
    except Exception:
        pass

    if elements > 0:
        try:
            _touch_mesh()
        except Exception:
            pass

    return {"ok": elements > 0, "elements": elements, "nodes": nodes,
            "seconds": round(time.time() - started, 1),
            "body_states": counts, "failed_bodies": failed,
            "mesh_state": _txt(getattr(mesh, "ObjectState", u"-"))}


def op_fix_failed(payload):
    """自动修复失败体：减半尺寸并重划，最多 rounds 轮

    重要：只有**网格已生成且状态为 Solved** 时，ObjectState 才代表"真的失败"。
    网格过期（NotSolved/OutOfDate）时所有体都不是 Meshed，绝不能当成失败体批量建控制项。
    """
    from Ansys.Core.Units import Quantity
    rounds = int((payload or {}).get("rounds", 2))
    floor_mm = float((payload or {}).get("floor_mm", 2.0))
    max_fix = int((payload or {}).get("max_fix", 40))
    manager = _extapi().SelectionManager

    log = []
    unfixable = []          # 已到尺寸下限仍失败的体（尺寸无法修复）
    # ---- 前置检查：网格必须是已求解状态，否则先重划
    mesh = _mesh()
    state = _txt(_safe(mesh, "ObjectState", u""))
    detail = _txt(_safe(mesh, "State", u""))
    if state != u"Solved" or detail != u"UpToDate":
        log.append(u"网格状态为 %s/%s（未求解或已过期），先重新生成再判断失败体" % (state, detail))
        try:
            compat_clear = _safe(mesh, "ClearGeneratedData")
            if callable(compat_clear):
                compat_clear()
        except Exception:
            pass
        try:
            _safe(mesh, "GenerateMesh")()
        except Exception:
            log.append(u"  生成网格异常: %s" % _tail(traceback.format_exc(), 300))
        state = _txt(_safe(mesh, "ObjectState", u""))
        detail = _txt(_safe(mesh, "State", u""))
        log.append(u"  重生成后状态：%s/%s（失败体数量会在下面按上限判断）" % (state, detail))

    for round_no in range(1, rounds + 1):
        if _cancelled():
            log.append(u"已被用户停止（第 %d 轮之前）" % round_no)
            return {"ok": False, "cancelled": True, "rounds_log": log,
                    "still_failed": []}
        # 找失败体
        failed = []
        try:
            for b in _bodies():
                try:
                    if b.Suppressed:
                        continue
                except Exception:
                    pass
                if _txt(getattr(b, "ObjectState", u"")) == u"Meshed":
                    continue
                failed.append(b)
        except Exception:
            pass
        if not failed:
            log.append(u"第 %d 轮：没有失败体" % round_no)
            break
        # 安全上限：失败体异常多说明是误判（如网格过期），不要批量建控制项
        if len(failed) > max_fix:
            log.append(u"第 %d 轮：失败体 %d 个，超过上限 %d，判定为异常，已中止（未创建任何控制项）"
                       % (round_no, len(failed), max_fix))
            log.append(u"  若网格刚改过尺寸尚未生成，请先点「生成网格」再修复")
            return {"ok": False, "rounds_log": log, "still_failed": [],
                    "error": u"失败体数量 %d 超过安全上限 %d，已中止" % (len(failed), max_fix)}
        log.append(u"第 %d 轮：发现 %d 个失败体" % (round_no, len(failed)))

        # 为每个失败体设置局部尺寸（在已有 SIZE_FIX 上减半）
        changed = 0
        for _idx, b in enumerate(failed, 1):
            if _cancelled():
                log.append(u"  已被用户停止（处理到第 %d/%d 个失败体）" % (_idx, len(failed)))
                return {"ok": False, "cancelled": True, "rounds_log": log,
                        "still_failed": []}
            _progress(u"fix_failed", u"处理失败体", _idx, len(failed))
            try:
                bid = int(b.GetGeoBody().Id)
            except Exception:
                continue
            target = None
            for c in (_model().Mesh.Children or []):
                try:
                    if not _txt(c.Name).startswith(u"SIZE_FIX_"):
                        continue
                    ids = [int(x) for x in c.Location.Ids]
                except Exception:
                    continue
                if bid in ids:
                    target = c
                    break
            try:
                if target is not None:
                    cur = _mm_value(_safe(target, "ElementSize", 0))
                    if cur <= floor_mm + 0.01:
                        # 已在下限仍失败 -> 尺寸无法修复，不再反复减半
                        log.append(u"  %s: 已是下限 %g mm，尺寸无法修复（需换方法/修几何）"
                                   % (_txt(b.Name)[:40], floor_mm))
                        unfixable.append(_txt(b.Name))
                        continue
                    newval = max(floor_mm, cur * 0.5)
                    from Ansys.Core.Units import Quantity
                    target.ElementSize = Quantity(u"%.3f [mm]" % newval)
                    changed += 1
                    log.append(u"  %s: %.1f -> %.1f mm" % (_txt(b.Name)[:40], cur, newval))
                    try:
                        _rm2, _er2 = _exclude_body_from_categories(
                            bid, _txt(b.Name))
                        if _rm2:
                            log.append(u"  %s: 已从 %s 摘除"
                                       % (_txt(b.Name)[:30], u"、".join(_rm2[:3])))
                    except Exception:
                        pass
                else:
                    # 新建 SIZE_FIX_ 控制项
                    new_name = u"SIZE_FIX_" + _txt(b.Name).replace(u"\\", u"_")[:24]
                    ctrl, err = _new_sizing_named(new_name, [bid], 10.0)
                    if ctrl is None:
                        log.append(u"  %s: 新建失败 %s" % (_txt(b.Name)[:30], err))
                    else:
                        changed += 1
                        log.append(u"  %s: 新建 10 mm" % (_txt(b.Name)[:40]))
                        # 关键：把它从类别级尺寸/方法控制项里摘掉，
                        # 否则类别控制项仍覆盖该体，局部尺寸不生效（一直失败）
                        try:
                            _rm, _er = _exclude_body_from_categories(
                                bid, _txt(b.Name))
                            if _rm:
                                log.append(u"  %s: 已从 %s 摘除"
                                           % (_txt(b.Name)[:30], u"、".join(_rm[:3])))
                            if _er:
                                log.append(u"  %s: 摘除告警 %s"
                                           % (_txt(b.Name)[:30], u"、".join(_er[:2])))
                        except Exception as _e:
                            log.append(u"  %s: 摘除失败 %s"
                                       % (_txt(b.Name)[:30], _txt(_e)[:60]))
            except Exception:
                log.append(u"  %s: 处理失败 %s" % (_txt(b.Name)[:30],
                                                  _tail(traceback.format_exc(), 200)))

        if changed == 0:
            log.append(u"第 %d 轮：无可调整项（均已达尺寸下限），跳过重划" % round_no)
            break

        # 重划
        try:
            _mesh().ClearGeneratedData()
        except Exception:
            pass
        try:
            _mesh().GenerateMesh()
            _touch_mesh()
        except Exception:
            log.append(u"  GenerateMesh 异常: %s" % _tail(traceback.format_exc(), 300))

    # 最终统计
    elements = nodes = 0
    try:
        elements, nodes = _counts()
    except Exception:
        pass
    still = []
    try:
        for b in _bodies():
            try:
                if b.Suppressed:
                    continue
            except Exception:
                pass
            if _txt(getattr(b, "ObjectState", u"")) != u"Meshed":
                still.append(_txt(b.Name))
    except Exception:
        pass
    return {"ok": not still, "rounds_log": log, "elements": elements, "nodes": nodes,
            "still_failed": still, "unfixable_by_size": unfixable}


def op_quality(payload):
    """质量报告：调用 run_mesh.py 并回传报告正文"""
    path = os.path.join(ROOT, "run_mesh.py")
    if not os.path.isfile(path):
        return {"ok": False, "error": u"找不到 %s" % path}
    try:
        execfile(path, {"__name__": "__main__"})
    except Exception:
        return {"ok": False, "error": _tail(traceback.format_exc(), 1500)}

    # 找最新报告
    rep_dir = os.path.join(ROOT, "reports")
    latest = None
    latest_t = 0
    try:
        for fn in os.listdir(rep_dir):
            if not fn.startswith(u"网格自动化报告_"):
                continue
            full = os.path.join(rep_dir, fn)
            mt = os.path.getmtime(full)
            if mt > latest_t:
                latest_t = mt
                latest = full
    except Exception:
        pass
    text = u""
    if latest:
        try:
            f = codecs.open(latest, "r", encoding="utf-8")
            try:
                text = f.read()
            finally:
                f.close()
        except Exception:
            pass
    return {"ok": True, "report_path": latest, "report": text}


def op_exec(payload):
    """执行指定脚本"""
    script = (payload or {}).get("script") or u""
    if not script:
        return {"ok": False, "error": u"缺少 script 参数"}
    path = script if os.path.isabs(script) else os.path.join(ROOT, script)
    if not os.path.isfile(path):
        return {"ok": False, "error": u"找不到 %s" % path}
    try:
        execfile(path, {"__name__": "__main__", "ExtAPI": _extapi()})
        return {"ok": True, "script": path}
    except Exception:
        return {"ok": False, "error": _tail(traceback.format_exc(), 1500)}


# ============================================================================
#  类别扫描（按模型里的部件名自动归类）+ 方法选择
# ============================================================================
def _len_factor():
    """项目长度单位换算到 mm 的系数"""
    s = _txt(_safe(_mesh(), "ElementSize", u""))
    low = s.replace(u" ", u"").lower()
    if u"[mm]" in low:
        return 1.0
    if u"[m]" in low:
        return 1000.0
    return 1.0


def _mm_value(value):
    """把 '119.99 [mm]' / '0.12 [m]' 这类 Quantity 统一解析成 mm 数值"""
    s = _txt(value)
    try:
        num = float(s.split(u"[")[0].strip())
    except Exception:
        try:
            num = float(s)
        except Exception:
            return 0.0
    low = s.replace(u" ", u"").lower()
    if u"[mm]" in low:
        return num
    if u"[m]" in low:
        return num * 1000.0
    if u"[um]" in low:
        return num / 1000.0
    return num


def _vol_value(value):
    """体积统一解析成 mm^3"""
    s = _txt(value)
    try:
        num = float(s.split(u"[")[0].strip())
    except Exception:
        try:
            num = float(s)
        except Exception:
            return 0.0
    low = s.replace(u" ", u"").lower()
    if u"[mmmmmm]" in low:
        return num
    if u"[mmm]" in low:
        return num * 1.0e9
    if u"[mmmm]" in low:
        return num * 1000.0
    return num


def _category_of(name, fallback):
    """我们的命名规则：<层号>_<层名>_<类别>_<尺寸>_<序号>[_S]"""
    parts = [p for p in _txt(name).split(u"_") if p != u""]
    if len(parts) >= 3 and parts[0] in (u"1", u"2", u"3"):
        return parts[2]
    if len(parts) >= 2:
        return parts[-1] if len(parts) == 2 else parts[1]
    return fallback or u"未分类"


def _method_ctrls():
    """{类别: 控制项对象}，来自 METHOD_<类别>"""
    out = {}
    try:
        for c in (_mesh().Children or []):
            nm = _txt(_safe(c, "Name", u""))
            if nm.startswith(u"METHOD_"):
                out[nm[7:]] = c
    except Exception:
        pass
    return out


def _size_ctrls():
    """{类别: 控制项对象}，同时识别 SIZE_<类别> 与不带前缀的同名尺寸控制项（如「流体域」）"""
    out = {}
    try:
        for c in list(_mesh().Children or []):
            nm = _txt(_safe(c, "Name", u""))
            if (not nm) or nm.startswith(u"SIZE_FIX_") or nm.startswith(u"NS_SIZE_") \
                    or nm.startswith(u"NS_INF_") or nm.startswith(u"METHOD_") \
                    or nm.startswith(u"SWEEP_") or nm.startswith(u"SHELL_"):
                continue
            dm_cat = _txt(_safe(c, "DataModelObjectCategory", u"")).lower()
            is_sizing = (u"sizing" in dm_cat) or nm.startswith(u"SIZE_")
            if not is_sizing:
                continue
            key = nm[5:] if nm.startswith(u"SIZE_") else nm
            if key and key not in out:
                out[key] = c
    except Exception:
        pass
    return out


def _median(values):
    v = sorted([x for x in (values or []) if x is not None])
    n = len(v)
    if n == 0:
        return None
    if n % 2 == 1:
        return v[n // 2]
    return 0.5 * (v[n // 2 - 1] + v[n // 2])


_CTRL_PREFIXES = (u"SIZE_FIX_", u"SIZE_", u"METHOD_", u"SWEEP_", u"SHELL_")


def _ctrl_category(nm):
    """控制项名 -> 类别名（去掉 SIZE_/METHOD_ 等前缀）"""
    key = _txt(nm)
    for pre in _CTRL_PREFIXES:
        if key.startswith(pre):
            key = key[len(pre):]
            break
    if key.endswith(u"_实体"):
        key = key[:-3]
    return key


def _plan_groups(recs):
    """按 Mechanical 里"实际存在的控制项"分组。
    返回 (grouped{类别: [rec]}, owners{类别: [控制项]})。
    这样一个类别可以对应你自建的 Body Sizing，也可以对应程序的 SIZE_xxx。
    """
    by_id = {}
    for r in recs:
        if r.get("id") is not None:
            by_id[r["id"]] = r
    by_name = {r["name"]: r for r in recs}

    grouped, owners, seen = {}, {}, {}
    try:
        children = list(_mesh().Children or [])
    except Exception:
        children = []
    for c in children:
        nm = _txt(_safe(c, "Name", u""))
        if not nm or nm.startswith(u"SIZE_FIX_"):
            continue
        key = _ctrl_category(nm)
        if not key:
            continue
        owners.setdefault(key, []).append(c)
        ids = []
        try:
            ids = [int(x) for x in (_safe(_safe(c, "Location"), "Ids") or [])]
        except Exception:
            pass
        for gid in ids:
            r = by_id.get(gid)
            if r is None:
                continue
            if r["name"] in seen.get(key, set()):
                continue
            seen.setdefault(key, set()).add(r["name"])
            grouped.setdefault(key, []).append(r)

    # 没有任何控制项覆盖的体，单独成一行，避免"看不见"
    rest = [r for r in recs if r["name"] not in set(
        n for s in seen.values() for n in s)]
    if rest:
        grouped[u"未覆盖"] = rest
        owners[u"未覆盖"] = []
    return grouped, owners


def _ctrl_size(ctrl):
    try:
        v = _mm_value(_safe(ctrl, "ElementSize", 0))
        return round(v, 2) if v > 0 else None
    except Exception:
        return None


def op_scan_categories(payload):
    """扫描当前模型的所有体，按"形状 + 位置"归类，并给出薄板/壳体标记与已设方法"""
    factor = _len_factor()
    recs = _body_records()
    grouped, owners = _plan_groups(recs)
    methods = {}
    sizes = {}
    for cat, ctrls in owners.items():
        for c in ctrls:
            nm = _txt(_safe(c, "Name", u""))
            if nm.startswith(u"METHOD_"):
                methods.setdefault(cat, c)
            elif _ctrl_size(c) is not None:
                sizes.setdefault(cat, c)
    total = len(recs)
    debug_samples = []

    out = []
    for cat, items in grouped.items():
        info = {"name": cat, "base": _base_name_of(cat), "bodies": 0, "shells": 0,
                "thin": 0, "min_dim": None, "max_dim": None, "volume": 0.0,
                "samples": [], "dims_list": [], "fill_list": [],
                "bbox_vol": 0.0, "bbox_area": 0.0,
                "zone": items[0]["zone"] if items else u""}

        for r in items:
            info["bodies"] += 1
            if r["shell"]:
                info["shells"] += 1
            lx, ly, lz = r["lx"], r["ly"], r["lz"]
            dims = sorted([d for d in (lx, ly, lz) if d > 0])
            if len(dims) == 3:
                smallest, middle, largest = dims
                thin_ratio = smallest / largest if largest > 0 else 1.0
                # 薄板判据：最薄方向 < 最大方向的 3%，中间方向不小；壳体不重复标
                if (not r["shell"]) and thin_ratio < 0.03 and middle / largest > 0.2:
                    info["thin"] += 1
                if info["min_dim"] is None or smallest < info["min_dim"]:
                    info["min_dim"] = smallest
                if info["max_dim"] is None or largest > info["max_dim"]:
                    info["max_dim"] = largest
                info["dims_list"].append(dims)
                info["bbox_vol"] += smallest * middle * largest
                info["bbox_area"] += 2.0 * (smallest * middle + middle * largest +
                                            smallest * largest)
                if largest > 0 and (smallest * middle * largest) > 0:
                    info["fill_list"].append(r["vol"] / (smallest * middle * largest))
            info["volume"] += r["vol"]
            if len(info["samples"]) < 3:
                info["samples"].append(r["name"])
            if len(debug_samples) < 3:
                debug_samples.append({"name": r["name"], "zone": r["zone"],
                                      "base": r["base"]})

        dims_list = info.pop("dims_list", []) or []
        fill_list = info.pop("fill_list", []) or []
        small_med = _median([d[0] for d in dims_list])
        mid_med = _median([d[1] for d in dims_list])
        large_med = _median([d[2] for d in dims_list])
        fill_med = _median(fill_list)
        info["d_small"] = round(small_med, 2) if small_med else None
        info["d_mid"] = round(mid_med, 2) if mid_med else None
        info["d_large"] = round(large_med, 2) if large_med else None
        info["fill_med"] = round(fill_med, 4) if fill_med is not None else None
        # 壁厚估算：实心件取薄向尺寸；空心薄壁按截面填充率反推
        wall = None
        try:
            if fill_med is not None and mid_med:
                if fill_med > 0.6 or small_med is None:
                    wall = small_med
                else:
                    ratio = 1.0 - fill_med
                    if ratio > 0:
                        wall = 0.5 * mid_med * (1.0 - (ratio ** 0.5))
        except Exception:
            wall = small_med
        info["wall_mm"] = round(wall, 2) if wall else None
        info["bbox_area"] = round(info.get("bbox_area") or 0.0, 1)
        info["bbox_vol"] = round(info.get("bbox_vol") or 0.0, 1)

        size_ctrl = sizes.get(cat)
        method_ctrl = methods.get(cat)
        info["size_mm"] = None
        if size_ctrl is not None:
            v = _mm_value(_safe(size_ctrl, "ElementSize", 0))
            info["size_mm"] = round(v, 2) if v > 0 else None
        # 模型里没有该类的尺寸控制时，给一个建议值（前端/后端可被配置覆盖）
        if info["shells"] > 0:
            info["size_suggested"] = 30.0
        elif info["thin"] > 0:
            info["size_suggested"] = 20.0
        else:
            info["size_suggested"] = 30.0
        info["method"] = u"Automatic"
        if method_ctrl is not None:
            info["method"] = _txt(_safe(method_ctrl, "Method", u"Automatic"))
        # 只要该类别下有非方法类控制项（不管有没有设尺寸）就算"有尺寸控制项"
        _own = owners.get(cat) or []
        _size_owner = None
        for _c in _own:
            if not _txt(_safe(_c, "Name", u"")).startswith(u"METHOD_"):
                _size_owner = _c
                break
        info["has_size_ctrl"] = _size_owner is not None
        info["size_is_set"] = size_ctrl is not None
        info["control_name"] = (_txt(_safe(_size_owner, "Name", u""))
                                if _size_owner is not None else None)
        info["has_method_ctrl"] = method_ctrl is not None
        info["is_shell_cat"] = info["shells"] > 0
        info["is_thin_cat"] = info["thin"] > 0
        out.append(info)

    out.sort(key=lambda d: -d["bodies"])
    try:
        cur_elements, cur_nodes = _counts()
    except Exception:
        cur_elements, cur_nodes = 0, 0
    return {"ok": True, "total_bodies": total, "categories": out,
            "elements": cur_elements, "nodes": cur_nodes,
            "length_unit_factor": factor, "debug_samples": debug_samples,
            "debug_size_ctrls": sorted(sizes.keys()),
            "debug_method_ctrls": sorted(methods.keys()),
            "debug_children": len(list(_mesh().Children or []))}


def _set_method(ctrl, member_name):
    """设置方法控制项的 Method（2022 R1 实测：MethodType 枚举 + Property.InternalValue）"""
    # 1) 取 MethodType 枚举成员（本版本唯一的正确入口）
    value = None
    errs = []
    try:
        from Ansys.Mechanical.DataModel.Enums import MethodType
        value = getattr(MethodType, member_name, None)
    except Exception:
        errs.append(u"MethodType 导入失败")
    if value is None:
        errs.append(u"MethodType.%s 不存在" % member_name)

    # 2) 写 Property.InternalValue
    try:
        getter = _safe(ctrl, "PropertyByAPIName")
        if not callable(getter):
            return False, u"没有 PropertyByAPIName"
        prop = getter("Method")
        if prop is None:
            return False, u"Method 属性为空"
        if value is not None:
            prop.InternalValue = value
            return True, u""
        # 3) 兜底：若当前值本身是枚举，用 Enum.Parse
        current = _safe(prop, "InternalValue")
        import System
        t = current.GetType()
        if t is not None and t.IsEnum:
            prop.InternalValue = System.Enum.Parse(t, member_name, True)
            return True, u""
        return False, u"; ".join(errs) or u"无法解析枚举"
    except Exception:
        return False, _tail(traceback.format_exc(), 300)


def _sel_enum():
    """几何实体选择类型枚举（2022 R1 实测入口）"""
    try:
        from Ansys.ACT.Interfaces.Common import SelectionTypeEnum
        return SelectionTypeEnum.GeometryEntities
    except Exception:
        pass
    try:
        import Ansys.ACT.Interfaces.Common as C
        return C.SelectionTypeEnum.GeometryEntities
    except Exception:
        pass
    return 1


def _apply_methods(methods_cfg, divisions=None, grouped=None):
    """按 {类别: 方法名} 建立/更新/删除方法控制项（复用分组，仅更新有变化项）"""
    result = {"created": [], "updated": [], "deleted": [], "skipped": [],
              "errors": [], "cat_count": 0, "id_total": 0}
    if not methods_cfg:
        return result
    divisions = divisions or {}

    if grouped is None:
        recs = _body_records()
        grouped, _owners = _plan_groups(recs)
    result["cat_count"] = len(grouped)
    result["id_total"] = sum(len(v) for v in grouped.values())
    existing = _method_ctrls()

    for cat, method in methods_cfg.items():
        if _cancelled():
            result["errors"].append(u"已被用户停止")
            break
        m = _txt(method).strip()
        ids = [r["id"] for r in grouped.get(cat, []) if r.get("id") is not None]
        if not ids:
            result["errors"].append(u"%s: 找不到该类的体" % cat)
            continue
        cur_ctrl = existing.get(cat)
        was = cur_ctrl is not None
        ok, err, changed = _set_method_for(
            cat, ids, m, divisions.get(cat), existing_ctrl=cur_ctrl, return_changed=True)
        if not ok:
            result["errors"].append(u"%s: %s" % (cat, err))
            continue
        if m in (u"", u"Automatic", u"自动"):
            if was:
                result["deleted"].append(cat)
            else:
                result["skipped"].append(cat)
        elif not changed:
            result["skipped"].append(cat)
        elif was:
            result["updated"].append(cat)
        else:
            result["created"].append(cat)
    return result


def _group_of(api):
    """参数归到哪个折叠分组"""
    name = _txt(api)
    for group, keys in _PARAM_GROUPS:
        for k in keys:
            if k.lower() in name.lower():
                return group
    return u"其它"


def _find_ctrl(payload):
    """按类别或控制项名找控制项对象"""
    cat = (payload or {}).get("category")
    cname = (payload or {}).get("control_name")
    try:
        children = list(_mesh().Children or [])
    except Exception:
        return None, u"读取 Mesh.Children 失败"
    if cname:
        for c in children:
            if _txt(_safe(c, "Name", u"")) == _txt(cname):
                return c, u""
        return None, u"找不到控制项 %s" % cname
    if cat:
        for prefix in (u"METHOD_", u"SIZE_"):
            for c in children:
                if _txt(_safe(c, "Name", u"")) == prefix + _txt(cat):
                    return c, u""
        return None, u"类别 %s 还没有尺寸/方法控制项" % cat
    return None, u"缺少 category 或 control_name"


def _param_kind(value):
    """判断参数类型，返回 (kind, 当前值文本, options)；非标量返回 (None, None, [])"""
    if value is None or value is _UNSET:
        return None, None, []
    # 枚举
    try:
        t = value.GetType()
        if t is not None and t.IsEnum:
            import System
            names = list(System.Enum.GetNames(t))
            return "enum", _txt(value), names
        tname = _txt(t.FullName) if t is not None else u""
    except Exception:
        tname = u""
    if isinstance(value, bool):
        return "bool", u"True" if value else u"False", []
    # 带单位的量（Quantity）
    if u"Quantity" in tname:
        return "quantity", _txt(value), []
    if isinstance(value, int) and not isinstance(value, bool):
        return "number", _txt(value), []
    if isinstance(value, float):
        return "number", _txt(value), []
    if isinstance(value, _STR_TYPES):
        s = _txt(value)
        if s and not s.startswith(u"<") and not s.startswith(u"List["):
            return "string", s, []
        return None, None, []
    return None, None, []


def _collect_from_props(ctrl):
    """优先用 VisibleProperties（等价于 Details 面板里显示的参数）"""
    props = _safe(ctrl, "VisibleProperties", None)
    if props is None:
        return None
    out = []
    try:
        plist = list(props)
    except Exception:
        return None
    for p in plist:
        api = _txt(_safe(p, "Name", u""))
        if not api:
            continue
        val = _safe(p, "InternalValue", _UNSET)
        kind, text, options = _param_kind(val)
        if kind is None:
            continue
        out.append({
            "api": api,
            "value": text,
            "kind": kind,
            "options": options,
            "readonly": bool(_safe(p, "ReadOnly", False)),
            "unit": _txt(_safe(p, "Unit", u"") or u""),
        })
    return out


def _collect_from_dir(ctrl):
    """兜底：反射枚举（VisibleProperties 不可用时）"""
    try:
        names = [n for n in dir(ctrl) if not n.startswith(u"_")]
    except Exception:
        return []
    out = []
    for attr in names:
        if attr in _PARAM_SKIP:
            continue
        value = _safe(ctrl, attr, _UNSET)
        if value is _UNSET or callable(value):
            continue
        kind, text, options = _param_kind(value)
        if kind is None:
            continue
        readonly = False
        unit = u""
        try:
            getter = _safe(ctrl, "PropertyByAPIName")
            if callable(getter):
                prop = getter(attr)
                if prop is not None:
                    readonly = bool(_safe(prop, "ReadOnly", False))
                    unit = _txt(_safe(prop, "Unit", u"") or u"")
        except Exception:
            pass
        out.append({"api": attr, "value": text, "kind": kind, "options": options,
                    "readonly": readonly, "unit": unit})
    return out


_ZONE_NAMES = {u"1": u"下", u"2": u"中", u"3": u"上"}
_ZONE_Y = (3748.0, 6664.0)          # 下/中 与 中/上 的分界（mm）


def _zone_of_body(name, cy):
    parts = _txt(name).split(u"_")
    if parts and parts[0] in _ZONE_NAMES:
        return _ZONE_NAMES[parts[0]]
    if cy < _ZONE_Y[0]:
        return u"下"
    if cy <= _ZONE_Y[1]:
        return u"中"
    return u"上"


def _base_of(name, fallback):
    parts = [p for p in _txt(name).split(u"_") if p]
    if len(parts) >= 3 and parts[0] in _ZONE_NAMES:
        return parts[2]
    return fallback or u"未分类"


def _is_corner_fitting(dims):
    """角件判据：三个方向都 >=80mm，且最长/最短 <=3（立方块状，排除梁和薄板）"""
    ds = sorted([d for d in dims if d > 0])
    if len(ds) != 3:
        return False
    if ds[0] < 80:
        return False
    if ds[2] > 500:
        return False
    return (ds[2] / ds[0]) <= 3.0


def _classify_fix(base, dims, is_shell):
    """分类修正规则：
       1) 波纹墙 -> 波纹板
       2) 板 里的壳体（波纹板）-> 隔板
       3) 薄垫板 里竖直的中间隔断板 -> 中间隔断板
       4) 块体 / 结构件 里立方块状的 -> 角件（上下共 8 个）
    """
    if base == u"波纹墙":
        base = u"波纹板"
    if base == u"板" and is_shell:
        base = u"隔板"
    if base == u"薄垫板" and len(dims) == 3:
        lx, ly, lz = dims
        # 竖直：Y 最长，且 X 是最薄方向
        if ly >= max(lx, lz) - 1e-6 and lx <= min(ly, lz):
            base = u"中间隔断板"
    if base in (u"块体", u"结构件") and _is_corner_fitting(dims):
        base = u"角件"
    return base


def _body_records():
    """收集所有体的分类所需信息"""
    recs = []
    for b in _bodies():
        _sup0 = bool(_safe(b, "Suppressed", False))
        name = _txt(_safe(b, "Name", u"?"))
        lx = _mm_value(_safe(b, "LengthX", 0))
        ly = _mm_value(_safe(b, "LengthY", 0))
        lz = _mm_value(_safe(b, "LengthZ", 0))
        cy = _mm_value(_safe(b, "CentroidY", 0))
        is_shell = u"urface" in _txt(_safe(b, "GeometryType", u""))
        try:
            gid = int(b.GetGeoBody().Id)
        except Exception:
            gid = None
        base = _base_of(name, u"未分类")
        base = _classify_fix(base, (lx, ly, lz), is_shell)
        recs.append({"suppressed": _sup0, "obj": b, "name": name, "id": gid, "lx": lx, "ly": ly, "lz": lz,
                     "cy": cy, "shell": is_shell, "base": base,
                     "zone": _zone_of_body(name, cy),
                     "vol": _vol_value(_safe(b, "Volume", 0))})
    return recs


_NO_ZONE_SPLIT = set([u"角件"])     # 角件上下共 8 个，合成一类


def _final_categories(recs):
    """按 base 分组；若跨多个位置且尺寸不一致，则按位置拆成"下_横梁"这样的独立类别"""
    by_base = {}
    for r in recs:
        by_base.setdefault(r["base"], []).append(r)

    result = {}          # final_name -> list[rec]
    for base, items in by_base.items():
        zones = {}
        for r in items:
            zones.setdefault(r["zone"], []).append(r)
        if len(zones) <= 1 or base in _NO_ZONE_SPLIT:
            result[base] = items
            continue
        # 各位置的"尺寸签名集合"是否完全一致
        sig_sets = []
        for z, rs in zones.items():
            sig_sets.append(frozenset(
                (round(r["lx"]), round(r["ly"]), round(r["lz"])) for r in rs))
        if len(set(sig_sets)) == 1:
            result[base] = items           # 尺寸一模一样 -> 合并
        else:
            for z, rs in zones.items():
                result[u"%s_%s" % (z, base)] = rs
    return result


def _base_name_of(cat):
    """'下_横梁' -> '横梁'；'波纹板' -> '波纹板'"""
    c = _txt(cat)
    if len(c) > 2 and c[0] in (u"下", u"中", u"上") and c[1] == u"_":
        return c[2:]
    return c


def _category_ids():
    """{最终类别: [geo id, ...]}，同时返回 {类别: 是否含壳体}"""
    recs = _body_records()
    grouped = _final_categories(recs)
    cat_ids = {}
    has_shell = {}
    for cat, items in grouped.items():
        ids = [r["id"] for r in items if r["id"] is not None]
        if ids:
            cat_ids[cat] = ids
        if any(r["shell"] for r in items):
            has_shell[cat] = True
    return cat_ids, has_shell


def _new_sizing_named(ctrl_name, ids, size_mm):
    """按指定名字新建一个尺寸控制项"""
    manager = _extapi().SelectionManager
    info = None
    try:
        info = manager.CreateSelectionInfo(_sel_enum())
    except Exception:
        info = None
    if info is None:
        return None, u"CreateSelectionInfo 失败"
    try:
        info.Ids = list(ids)
    except Exception:
        return None, u"Ids 赋值失败"
    adder = _safe(_mesh(), "AddSizing")
    if not callable(adder):
        return None, u"没有 AddSizing()"
    try:
        ctrl = adder()
        ctrl.Name = ctrl_name
        ctrl.Location = info                 # 先设作用域
        from Ansys.Core.Units import Quantity
        ctrl.ElementSize = Quantity(u"%.3f [mm]" % float(size_mm))
        return ctrl, u""
    except Exception:
        return None, _tail(traceback.format_exc(), 300)


def _new_sizing(cat, ids, size_mm):
    """为类别新建 SIZE_<类别> 控制项"""
    return _new_sizing_named(u"SIZE_" + _txt(cat), ids, size_mm)


def op_ensure_controls(payload):
    """为缺少尺寸控制的类别补建 SIZE_ 控制项"""
    sizes_cfg = (payload or {}).get("sizes") or {}
    default_size = float((payload or {}).get("default_size") or 30.0)
    cat_ids, _ = _category_ids()
    existing = _size_ctrls()
    created = []
    errors = []
    for cat, ids in cat_ids.items():
        if cat in existing or not ids:
            continue
        if _cancelled():
            errors.append(u"已被用户停止")
            break
        val = sizes_cfg.get(cat, default_size)
        ctrl, err = _new_sizing(cat, ids, val)
        if ctrl is None:
            errors.append(u"%s: %s" % (cat, err))
        else:
            created.append(u"%s=%g" % (cat, val))
    return {"ok": not errors, "created": created, "errors": errors,
            "total_categories": len(cat_ids)}


def op_probe_tree(payload):
    """列出 Model 子树结构（含分组文件夹），供读取 Geometry 分组用"""
    model = _model()
    out = {"ok": True, "items": []}

    def cat_of(obj):
        try:
            return _txt(obj.DataModelObjectCategory)
        except Exception:
            return u""

    def nm(obj):
        try:
            return _txt(obj.Name)
        except Exception:
            return u""

    try:
        children = list(model.Children)
    except Exception as e:
        return {"ok": False, "error": _txt(e)}

    # 第一层
    for ch in children:
        c = cat_of(ch)
        item = {"lvl": 1, "cat": c, "name": nm(ch)}
        sub = []
        if "roup" in c or "Folder" in c:
            try:
                for g in ch.Children:
                    sub.append({"cat": cat_of(g), "name": nm(g)})
            except Exception:
                pass
            item["children"] = sub[:200]
            item["child_count"] = len(sub)
        out["items"].append(item)

    # 若 Model.Geometry 下也有分组，补一层
    try:
        geo = model.Geometry
        gitems = []
        for g in geo.Children:
            gitems.append({"cat": cat_of(g), "name": nm(g)})
        out["geometry_children"] = gitems[:80]
    except Exception as e:
        out["geometry_error"] = _txt(e)
    return out


def op_probe_geometry_groups(payload):
    """探测：Model 上是否有 Groups（Geometry 分组）以及可用方法"""
    out = {"ok": True}
    model = _model()
    try:
        names = [n for n in dir(model) if not n.startswith("_")]
    except Exception as e:
        return {"ok": False, "error": _txt(e)}

    out["group_members"] = [n for n in names if "roup" in n]
    out["geom_members"] = [n for n in names if "eometry" in n]

    # 尝试拿到 Groups 容器
    for attr in ("Groups", "GeometryGroups", "NamedSelections"):
        try:
            obj = getattr(model, attr)
            out[attr] = {
                "type": _txt(type(obj)),
                "count": len(list(obj)) if hasattr(obj, "__iter__") else None,
                "members": [n for n in dir(obj) if not n.startswith("_")][:40],
            }
        except Exception as e:
            out[attr] = {"error": _txt(e)[:120]}
    return out


def op_geom_groups(payload):
    """读取 Geometry 下的分组文件夹（TreeGroupingFolder）与成员体名
       返回 {"groups":[{"name":..,"bodies":[..]}], "ungrouped":[..], "total": n}
    """
    model = _model()
    out = {"ok": True, "groups": [], "ungrouped": [], "total": 0}
    grouped = set()

    def cat_of(o):
        try:
            return _txt(o.DataModelObjectCategory)
        except Exception:
            return u""

    def nm(o):
        try:
            return _txt(o.Name)
        except Exception:
            return u""

    try:
        geo = model.Geometry
        children = list(geo.Children)
    except Exception as e:
        return {"ok": False, "error": _txt(e)}

    # 递归收集所有分组文件夹（文件夹可能嵌套）
    folders = []

    def _walk(nodes, depth):
        if depth > 4:
            return
        for x in nodes:
            c = cat_of(x)
            if "roupingFolder" in c:
                folders.append(x)
            try:
                kids = list(x.Children)
            except Exception:
                kids = []
            if kids and "Part" not in c and "Body" not in c:
                _walk(kids, depth + 1)

    try:
        _walk(children, 0)
    except Exception:
        folders = []
    if folders:
        children = folders

    for ch in children:
        c = cat_of(ch)
        if "TreeGroupingFolder" not in c and "GroupingFolder" not in c:
            continue
        members = []
        # 先用 GetChildren 直接取文件夹里的体（最可靠）
        try:
            from Ansys.Mechanical.DataModel.Enums import DataModelObjectCategory as _gc
            for _b in ch.GetChildren(_gc.Body, True):
                _bn = nm(_b)
                if _bn and _bn not in members:
                    members.append(_bn)
                try:
                    _EXTRA_BODIES[_bn] = _b
                except Exception:
                    pass
        except Exception:
            pass
        try:
            for sub in ch.Children:
                if members:
                    break
                sc = cat_of(sub)
                if "Body" in sc:
                    members.append(nm(sub))
                    try:
                        _EXTRA_BODIES[nm(sub)] = sub
                    except Exception:
                        pass
                elif "Part" in sc:
                    # 文件夹里可能是 Part：展开成其中的体名
                    got = []
                    try:
                        from Ansys.Mechanical.DataModel.Enums import DataModelObjectCategory as _cats
                        got = [nm(x) for x in sub.GetChildren(_cats.Body, True)]
                    except Exception:
                        got = []
                    if not got:
                        try:
                            got = [nm(x) for x in sub.Children]
                        except Exception:
                            got = []
                    for _x in sub.Children:
                        try:
                            if "Body" in cat_of(_x):
                                _EXTRA_BODIES[nm(_x)] = _x
                        except Exception:
                            pass
                    members.extend(got or [nm(sub)])
        except Exception:
            pass
        if not members:
            continue
        for m in members:
            grouped.add(m)
        out["groups"].append({"name": nm(ch), "bodies": members})

    allb = []
    for b in _bodies():
        allb.append(_txt(_safe(b, "Name", u"")))
    # 合并同名分组（嵌套会产生同名重复）
    _merged = {}
    for _g in out["groups"]:
        _k = _g["name"]
        if _k not in _merged:
            _merged[_k] = {"name": _k, "bodies": list(_g["bodies"])}
        else:
            _have = set(_merged[_k]["bodies"])
            for _b in _g["bodies"]:
                if _b not in _have:
                    _merged[_k]["bodies"].append(_b)
                    _have.add(_b)
    out["groups"] = list(_merged.values())

    out["total"] = len(allb)
    out["ungrouped"] = [n for n in allb if n not in grouped]
    _cache_put(_CACHE_GROUPS, out)
    return out


def op_ungroup_folders(payload):
    """取消分组（Ungroup）：把分组文件夹解散，体回到 Geometry，不删体
       payload={"names":["组名",...]} 或 {"names":["*"]} 表示全部
    """
    names = [_txt(x) for x in ((payload or {}).get("names") or [])]
    all_flag = ("*" in names) or (not names)
    want = set(n for n in names if n != "*")
    model = _model()

    def cat_of(o):
        try:
            return _txt(o.DataModelObjectCategory)
        except Exception:
            return u""

    found = []
    seen_ids = set()

    def walk(nodes, depth):
        if depth > 8:
            return
        for x in nodes:
            try:
                _xid = id(x)
            except Exception:
                _xid = 0
            if _xid in seen_ids:
                continue
            seen_ids.add(_xid)
            if "roupingFolder" in cat_of(x):
                nm = _txt(_safe(x, "Name", u""))
                if all_flag or nm in want:
                    found.append((nm, x))
            try:
                kids = list(x.Children)
            except Exception:
                kids = []
            if kids:
                walk(kids, depth + 1)

    try:
        walk([model], 0)
    except Exception as e:
        return {"ok": False, "error": _txt(e)}

    done, failed = [], []
    for nm, obj in found:
        if _cancelled():
            return {"ok": False, "cancelled": True, "done": done, "failed": failed}
        ok = False
        for how in ("Ungroup", "DeleteTreeGroupAndChildren"):
            try:
                getattr(obj, how)()
                ok = True
                break
            except Exception as e:
                err = _txt(e)
        if ok:
            done.append(nm)
        else:
            failed.append(u"%s: %s" % (nm, err[:80]))
    _cache_bust()
    return {"ok": not failed, "done": done, "failed": failed,
            "count": len(done), "found": len(found)}


def op_probe_ungroup(payload):
    """探测分组文件夹上可用的"取消分组"方法"""
    model = _model()
    out = {"ok": True, "found": None, "methods": []}

    def cat_of(o):
        try:
            return _txt(o.DataModelObjectCategory)
        except Exception:
            return u""

    def find(nodes, depth):
        if depth > 6 or out["found"] is not None:
            return
        for x in nodes:
            if "roupingFolder" in cat_of(x):
                out["found"] = _txt(_safe(x, "Name", u""))
                try:
                    out["methods"] = [n for n in dir(x) if not n.startswith("_")]
                except Exception:
                    pass
                return
            try:
                kids = list(x.Children)
            except Exception:
                kids = []
            if kids:
                find(kids, depth + 1)

    try:
        find([model], 0)
    except Exception as e:
        out["error"] = _txt(e)
    return out


def op_group_geometry(payload):
    """在 Geometry 树中按组建立文件夹并把体移入
       payload={"items":[{"group":"垫板","bodies":["...","..."]}]}
    """
    items = (payload or {}).get("items") or []
    model = _model()

    # 先收集已存在的分组名（避免重复建同名组）
    _existing = set()
    _folders = {}
    _members = {}

    def _scan_folders(nodes, depth):
        if depth > 6:
            return
        for x in nodes:
            try:
                c = _txt(x.DataModelObjectCategory)
            except Exception:
                c = u""
            if "roupingFolder" in c:
                try:
                    _nmx = _txt(x.Name)
                    _existing.add(_nmx)
                    _folders.setdefault(_nmx, x)
                    _ms = []
                    for _k in x.Children:
                        _kc = _txt(_k.DataModelObjectCategory)
                        if "Body" in _kc:
                            _ms.append(_txt(_k.Name))
                        elif "Part" in _kc:
                            try:
                                for _b2 in _k.Children:
                                    if "Body" in _txt(_b2.DataModelObjectCategory):
                                        _ms.append(_txt(_b2.Name))
                            except Exception:
                                pass
                    _members.setdefault(_nmx, set()).update(_ms)
                except Exception:
                    pass
            try:
                kids = list(x.Children)
            except Exception:
                kids = []
            if kids and "Body" not in c and "Part" not in c:
                _scan_folders(kids, depth + 1)

    try:
        _scan_folders([model], 0)
    except Exception:
        pass

    by_name = {}
    for b in _bodies():
        by_name[_txt(_safe(b, "Name", u""))] = b

    made, failed, skipped = [], [], []
    moved = 0
    for it in items:
        if _cancelled():
            return {"ok": False, "cancelled": True, "groups": made,
                    "failed": failed, "moved": moved}
        gname = _txt(it.get("group") or u"分组")
        names = it.get("bodies") or []
        bodies = [by_name[n] for n in names if n in by_name]
        if not bodies:
            failed.append(u"%s: 没有可用体" % gname)
            continue

        if gname in _existing:
            _folder0 = _folders.get(gname)
            if _folder0 is None:
                skipped.append(u"%s（已存在，跳过）" % gname)
                continue
            try:
                _folder0.Ungroup()
            except Exception:
                try:
                    _folder0.DeleteTreeGroupAndChildren()
                except Exception:
                    skipped.append(u"%s（已存在且无法更新，跳过）" % gname)
                    continue
            _existing.discard(gname)
            _folders.pop(gname, None)

        folder = None
        last_err = u""
        # AddTreeGroupingFolder(对象集合)：直接把体传进去，一次成型
        try:
            folder = model.AddTreeGroupingFolder(bodies)
        except Exception as e:
            last_err = _txt(e)
            folder = None
        if folder is not None:
            try:
                folder.Name = gname
            except Exception:
                pass
            made.append(u"%s(%d 体)" % (gname, len(bodies)))
            moved += len(bodies)
            continue
        if folder is None:
            failed.append(u"%s: 建分组失败 %s" % (gname, last_err[:80]))
            continue

        # 2) 把体放进文件夹（多种方式）
        ok_n = 0
        for b in bodies:
            done = False
            for how in ("AddObject", "children_add", "parent"):
                try:
                    if how == "AddObject":
                        folder.AddObject(b)
                    elif how == "children_add":
                        folder.Children.Add(b)
                    else:
                        b.Parent = folder
                    done = True
                    break
                except Exception:
                    done = False
            if done:
                ok_n += 1
        moved += ok_n
        made.append(u"%s(%d/%d)" % (gname, ok_n, len(bodies)))

    _cache_bust()
    return {"ok": not failed, "groups": made, "failed": failed,
            "moved": moved, "skipped": skipped}


def op_rename_bodies(payload):
    """批量重命名体：payload={"items":[{"body":"旧名","name":"新名"}]}
       或 {"mode":"prefix","items":[{"body":"旧名","group":"组名"}]}
    """
    items = (payload or {}).get("items") or []
    mode = _txt((payload or {}).get("mode") or u"exact")
    by_name = {}
    for b in _bodies():
        by_name[_txt(_safe(b, "Name", u""))] = b

    renamed, failed, skipped = [], [], []
    used_names = set()
    try:
        for _b0 in _bodies():
            used_names.add(_txt(_safe(_b0, "Name", u"")))
    except Exception:
        pass
    idx = {}
    for it in items:
        if _cancelled():
            return {"ok": False, "cancelled": True, "renamed": renamed,
                    "failed": failed}
        old = _txt(it.get("body") or u"")
        b = by_name.get(old)
        if b is None:
            failed.append(u"%s: 找不到" % old)
            continue
        if mode == "prefix":
            g = _txt(it.get("group") or u"未分类")
            _m = None
            try:
                import re as _re
                _m = _re.match(r"^(.+?)_(\d+)$", old)
            except Exception:
                _m = None
            if _m and _m.group(1) == g:
                skipped.append(old)
                continue
            # 序号从该组已有最大号之后继续，且保证全局不重复
            if g not in idx:
                _maxn = 0
                for _b in _bodies():
                    _bn = _txt(_safe(_b, "Name", u""))
                    _mm = None
                    try:
                        _mm = _re.match(r"^" + _re.escape(g) + r"_(\d+)$", _bn)
                    except Exception:
                        _mm = None
                    if _mm:
                        try:
                            _maxn = max(_maxn, int(_mm.group(1)))
                        except Exception:
                            pass
                for _bn in used_names:
                    _mm = None
                    try:
                        _mm = _re.match(r"^" + _re.escape(g) + r"_(\d+)$", _bn)
                    except Exception:
                        _mm = None
                    if _mm:
                        try:
                            _maxn = max(_maxn, int(_mm.group(1)))
                        except Exception:
                            pass
                idx[g] = _maxn
            idx[g] = idx.get(g, 0) + 1
            new = u"%s_%02d" % (g, idx[g])
        else:
            new = _txt(it.get("name") or u"")
        if not new or new == old:
            skipped.append(old)
            continue
        try:
            b.Name = new
            by_name.pop(old, None)
            by_name[new] = b
            renamed.append({"old": old, "new": new})
        except Exception as e:
            failed.append(u"%s: %s" % (old, _txt(e)[:80]))
    _cache_bust()
    return {"ok": not failed, "renamed": renamed, "failed": failed,
            "skipped": skipped, "count": len(renamed)}


# ---------------------------------------------------------------- 读缓存
_CACHE_BODIES = {"t": 0.0, "v": None}
_CACHE_GROUPS = {"t": 0.0, "v": None}
CACHE_TTL = 15.0


def _cache_bust():
    _CACHE_BODIES["t"] = 0.0
    _CACHE_BODIES["v"] = None
    _CACHE_GROUPS["t"] = 0.0
    _CACHE_GROUPS["v"] = None


def _cache_get(slot):
    try:
        if slot["v"] is not None and (time.time() - slot["t"]) < CACHE_TTL:
            return slot["v"]
    except Exception:
        pass
    return None


def _cache_put(slot, val):
    slot["t"] = time.time()
    slot["v"] = val


def _available_materials():
    """读取 Mechanical 工程 Materials 树中全部可用的 Engineering Data 材料名"""
    mats = []
    seen = set()
    try:
        m_folder = _safe(_model(), "Materials", None)
        if m_folder is not None:
            for ch in (m_folder.Children or []):
                try:
                    tname = type(ch).__name__
                    if tname != "Material":
                        # 跳过 MaterialAssignment / MaterialPlot / Comment 等非材料定义节点
                        cat_txt = _txt(_safe(ch, "DataModelObjectCategory", u""))
                        if cat_txt != u"Material":
                            continue
                    if _safe(ch, "Suppressed", False):
                        continue
                    nm = _txt(_safe(ch, "Name", u"")).strip()
                    if nm and nm not in seen:
                        seen.add(nm)
                        mats.append(nm)
                except Exception:
                    pass
    except Exception:
        pass
    return mats


def _body_material(b):
    """读取单个几何体当前已赋予的材料名（未赋值返回空串）"""
    for attr in ("Material", "Assignment"):
        try:
            v = _safe(b, attr, u"")
            if v is not None:
                s = _txt(v).strip()
                if s and s.lower() not in (u"none", u"null"):
                    return s
        except Exception:
            pass
    return u""


def op_list_materials(payload):
    """列出当前工程可用材料库及全部非抑制几何体的当前材料赋值"""
    mats = _available_materials()
    bmap = {}
    summary = {}
    total = 0
    for b in _bodies():
        try:
            if _safe(b, "Suppressed", False):
                continue
        except Exception:
            pass
        nm = _txt(_safe(b, "Name", u"")).strip()
        if not nm:
            continue
        mat = _body_material(b)
        bmap[nm] = mat
        k = mat if mat else u"未赋材"
        summary[k] = summary.get(k, 0) + 1
        total += 1
    return {
        "ok": True,
        "materials": mats,
        "body_materials": bmap,
        "summary": summary,
        "total": total,
    }


def op_set_materials(payload):
    """批量或单个修改 Mechanical 几何体的材料赋值（须为 Engineering Data 中已有材料）"""
    pl = payload or {}
    avail = _available_materials()
    avail_low = dict((m.lower(), m) for m in avail)

    # 构造目标映射 target_map: body_name -> canonical_material_name
    target_map = {}
    raw_assigns = pl.get("assignments")
    if isinstance(raw_assigns, list) and raw_assigns:
        for item in raw_assigns:
            if not isinstance(item, dict):
                continue
            bn = _txt(item.get("body") or u"").strip()
            mn = _txt(item.get("material") or u"").strip()
            if not bn or not mn:
                continue
            canon = avail_low.get(mn.lower())
            if not canon:
                return {
                    "ok": False,
                    "error": u"工程材料库中不存在材料「%s」（当前可用：%s）。请先在 Workbench → Engineering Data 中添加该材料。"
                    % (mn, u"、".join(avail) if avail else u"无"),
                    "materials": avail,
                }
            target_map[bn] = canon
    else:
        mn = _txt(pl.get("material") or u"").strip()
        bnames = pl.get("bodies") or []
        if not mn:
            return {"ok": False, "error": u"未指定目标材料名称", "materials": avail}
        canon = avail_low.get(mn.lower())
        if not canon:
            return {
                "ok": False,
                "error": u"工程材料库中不存在材料「%s」（当前可用：%s）。请先在 Workbench → Engineering Data 中添加该材料。"
                % (mn, u"、".join(avail) if avail else u"无"),
                "materials": avail,
            }
        for bn in bnames:
            s = _txt(bn).strip()
            if s:
                target_map[s] = canon

    if not target_map:
        return {"ok": False, "error": u"未指定任何需要修改材料的零部件", "materials": avail}

    # 建名称 -> 体对象映射（兼容同名多体）
    by_name = {}
    for b in _bodies():
        try:
            if _safe(b, "Suppressed", False):
                continue
        except Exception:
            pass
        nm = _txt(_safe(b, "Name", u"")).strip()
        if nm:
            by_name.setdefault(nm, []).append(b)

    updated = [0]
    failed = []
    missing = []

    def _apply_all():
        for bn, canon_mat in target_map.items():
            bs = by_name.get(bn)
            if not bs:
                missing.append(bn)
                continue
            for b in bs:
                ok_one = False
                err_one = u""
                try:
                    b.Material = canon_mat
                    if _body_material(b).lower() == canon_mat.lower():
                        ok_one = True
                except Exception as e1:
                    err_one = _txt(e1)
                if not ok_one:
                    try:
                        b.Assignment = canon_mat
                        if _body_material(b).lower() == canon_mat.lower():
                            ok_one = True
                    except Exception as e2:
                        err_one = _txt(e2)
                if ok_one:
                    updated[0] += 1
                else:
                    failed.append({"body": bn, "error": err_one or u"赋值未生效"})

    if len(target_map) >= 5:
        try:
            tree = ExtAPI.DataModel.Tree
            with tree.Suspend():
                _apply_all()
        except Exception:
            _apply_all()
    else:
        _apply_all()

    _cache_bust()
    try:
        ExtAPI.DataModel.Tree.Refresh()
    except Exception:
        pass

    # 回传最新材料映射，供前端即时刷新
    bmap = {}
    for b in _bodies():
        try:
            if _safe(b, "Suppressed", False):
                continue
        except Exception:
            pass
        nm = _txt(_safe(b, "Name", u"")).strip()
        if nm:
            bmap[nm] = _body_material(b)

    return {
        "ok": True,
        "updated": updated[0],
        "missing": missing[:20],
        "failed": failed[:20],
        "materials": avail,
        "body_materials": bmap,
    }


def _parse_mat_prop_scalar(val_dict, key_name, unit_scale_to_mpa=False):
    """从 Material.GetAsDictionary() 的子项解析第一个数值"""
    if not isinstance(val_dict, dict):
        return None
    for k, v in val_dict.items():
        if _txt(k).strip().lower() == key_name.lower():
            try:
                if isinstance(v, (tuple, list)) and len(v) >= 2:
                    unit = _txt(v[0]).strip()
                    nums = v[1]
                    if isinstance(nums, (tuple, list)) and nums:
                        x = float(nums[0])
                        if unit_scale_to_mpa:
                            ul = unit.lower()
                            if ul == u"pa":
                                x = x / 1e6
                            elif ul == u"kpa":
                                x = x / 1e3
                            elif ul == u"gpa":
                                x = x * 1e3
                        return round(x, 4)
            except Exception:
                pass
    return None


def op_read_wb_material_props(payload):
    """读取当前 Mechanical 工程中已有材料的物性参数，便于一键收藏到常用材料库"""
    out = []
    try:
        m_folder = _safe(_model(), "Materials", None)
        if m_folder is not None:
            for ch in (m_folder.Children or []):
                try:
                    tname = type(ch).__name__
                    if tname != "Material" and _txt(_safe(ch, "DataModelObjectCategory", u"")) != u"Material":
                        continue
                    if _safe(ch, "Suppressed", False):
                        continue
                    nm = _txt(_safe(ch, "Name", u"")).strip()
                    if not nm:
                        continue
                    d = ch.GetAsDictionary() or {}
                    den = None
                    ym = None
                    pr = None
                    ty = None
                    tu = None
                    for pk, pv in d.items():
                        pkl = _txt(pk).strip().lower()
                        if pkl == u"density":
                            den = _parse_mat_prop_scalar(pv, u"Density", False)
                        elif u"elasticity" in pkl:
                            ym = _parse_mat_prop_scalar(pv, u"Young's Modulus", True)
                            pr = _parse_mat_prop_scalar(pv, u"Poisson's Ratio", False)
                        elif u"tensile yield" in pkl:
                            ty = _parse_mat_prop_scalar(pv, u"Tensile Yield Strength", True)
                        elif u"tensile ultimate" in pkl:
                            tu = _parse_mat_prop_scalar(pv, u"Tensile Ultimate Strength", True)
                    out.append({
                        "name": nm,
                        "density": den,
                        "youngs_mpa": ym,
                        "poisson": pr,
                        "yield_mpa": ty,
                        "ultimate_mpa": tu,
                    })
                except Exception:
                    pass
    except Exception as e:
        return {"ok": False, "error": _txt(e)}
    return {"ok": True, "materials": out}


def op_add_wb_materials(payload):
    """通过 Workbench wbjn 直接在 Engineering Data 中新增/更新材料，并刷新到当前 Mechanical"""
    pl = payload or {}
    items = pl.get("materials") or []
    if not isinstance(items, list) or not items:
        return {"ok": False, "error": u"未提供要添加的材料数据"}

    clean_items = []
    for it in items:
        if not isinstance(it, dict):
            continue
        nm = _txt(it.get("name") or u"").strip()
        if not nm:
            continue
        def _fval(k):
            v = it.get(k)
            if v is None or v == u"":
                return None
            try:
                return float(v)
            except Exception:
                return None
        clean_items.append({
            "name": nm,
            "density": _fval("density"),
            "youngs_mpa": _fval("youngs_mpa"),
            "poisson": _fval("poisson"),
            "yield_mpa": _fval("yield_mpa"),
            "ultimate_mpa": _fval("ultimate_mpa"),
            "overwrite": bool(it.get("overwrite", False)),
        })

    if not clean_items:
        return {"ok": False, "error": u"材料名称不能为空"}

    try:
        import wbjn
    except Exception as e:
        return {"ok": False, "error": u"当前 Mechanical 未挂接 Workbench（无法导入 wbjn）：%s" % _txt(e)}

    tmp_dir = os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Temp"
    job_p = os.path.join(tmp_dir, "meshkit_wb_mat_job.json")
    res_p = os.path.join(tmp_dir, "meshkit_wb_mat_res.json")
    _write_json(job_p, {"materials": clean_items})
    try:
        if os.path.isfile(res_p):
            os.remove(res_p)
    except Exception:
        pass

    wb_cmd = u'''
import os, json, traceback
tmp_dir = os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\\Temp"
job_p = os.path.join(tmp_dir, "meshkit_wb_mat_job.json")
res_p = os.path.join(tmp_dir, "meshkit_wb_mat_res.json")
out = {"ok": False, "added": [], "updated": [], "existed": [], "errors": [], "systems": []}
try:
    raw = open(job_p, "rb").read()
    if raw.startswith("\\xef\\xbb\\xbf"):
        raw = raw[3:]
    job = json.loads(raw.decode("utf-8"))
    items = job.get("materials") or []
    eds = []
    seen_ed = set()
    for s in GetAllSystems():
        try:
            ed = s.GetContainer(ComponentName="Engineering Data")
            if ed is None:
                continue
            eid = None
            try:
                eid = unicode(ed.Name)
            except Exception:
                eid = id(ed)
            if eid in seen_ed:
                continue
            seen_ed.add(eid)
            eds.append((unicode(s.Name), ed))
        except Exception:
            pass
    if not eds:
        out["errors"].append(u"当前 Workbench 项目中未找到 Engineering Data 容器")
    else:
        for sname, ed in eds:
            out["systems"].append(sname)
            for it in items:
                nm = it["name"]
                try:
                    existing = None
                    try:
                        for m0 in (ed.GetMaterials() or []):
                            if unicode(m0.DisplayName).strip().lower() == nm.strip().lower():
                                existing = m0
                                break
                    except Exception:
                        existing = ed.GetMaterial(Name=nm)
                    if existing is not None and not it.get("overwrite"):
                        if nm not in out["existed"]:
                            out["existed"].append(nm)
                        continue
                    is_upd = existing is not None
                    mat = existing if is_upd else ed.CreateMaterial(Name=nm)

                    def _get_prop(m_obj, pname):
                        try:
                            return m_obj.GetProperty(Name=pname)
                        except Exception:
                            return None

                    if it.get("density") is not None:
                        p_den = _get_prop(mat, "Density")
                        if p_den is None:
                            p_den = mat.CreateProperty(Name="Density", Qualifiers={"Definition": "", "Behavior": ""})
                        p_den.SetData(Variables=["Density"], Values=[["%s [kg m^-3]" % it["density"]]])

                    if it.get("youngs_mpa") is not None and it.get("poisson") is not None:
                        p_el = _get_prop(mat, "Elasticity")
                        if p_el is None:
                            p_el = mat.CreateProperty(Name="Elasticity", Behavior="Isotropic", Qualifiers={"Definition": "", "Behavior": "Isotropic"})
                        try:
                            p_el.SetVariableProperty(VariableName="Young's Modulus", Property="Unit", Value="MPa")
                        except Exception:
                            pass
                        p_el.SetData(Variables=["Young's Modulus"], Values=[["%s [MPa]" % it["youngs_mpa"]]])
                        p_el.SetData(Variables=["Poisson's Ratio"], Values=[["%s" % it["poisson"]]])

                    if it.get("yield_mpa") is not None:
                        p_ty = _get_prop(mat, "Tensile Yield Strength")
                        if p_ty is None:
                            p_ty = mat.CreateProperty(Name="Tensile Yield Strength", Qualifiers={"Definition": "", "Behavior": ""})
                        try:
                            p_ty.SetVariableProperty(VariableName="Tensile Yield Strength", Property="Unit", Value="MPa")
                        except Exception:
                            pass
                        p_ty.SetData(Variables=["Tensile Yield Strength"], Values=[["%s [MPa]" % it["yield_mpa"]]])

                    if it.get("ultimate_mpa") is not None:
                        p_tu = _get_prop(mat, "Tensile Ultimate Strength")
                        if p_tu is None:
                            p_tu = mat.CreateProperty(Name="Tensile Ultimate Strength", Qualifiers={"Definition": "", "Behavior": ""})
                        try:
                            p_tu.SetVariableProperty(VariableName="Tensile Ultimate Strength", Property="Unit", Value="MPa")
                        except Exception:
                            pass
                        p_tu.SetData(Variables=["Tensile Ultimate Strength"], Values=[["%s [MPa]" % it["ultimate_mpa"]]])

                    if is_upd:
                        if nm not in out["updated"]:
                            out["updated"].append(nm)
                    else:
                        if nm not in out["added"]:
                            out["added"].append(nm)
                except Exception as ex:
                    out["errors"].append(u"%s: %s" % (nm, unicode(str(ex))))
        for s in GetAllSystems():
            try:
                ed_comp = s.GetComponent(Name="Engineering Data")
                if ed_comp is not None:
                    ed_comp.Update(AllDependencies=True)
            except Exception:
                pass
        out["ok"] = (len(out["errors"]) == 0) or (len(out["added"]) + len(out["updated"]) + len(out["existed"]) > 0)
except Exception:
    out["errors"].append(unicode(traceback.format_exc()[-400:]))
txt = json.dumps(out, ensure_ascii=False)
f = open(res_p, "wb")
try:
    f.write(txt.encode("utf-8"))
finally:
    f.close()
returnValue(txt)
'''
    try:
        ret = wbjn.ExecuteCommand(ExtAPI, wb_cmd)
    except Exception as e:
        return {"ok": False, "error": u"Workbench Engineering Data 写入失败：%s" % _txt(e)}

    wb_res = None
    try:
        if os.path.isfile(res_p):
            wb_res = _read_json(res_p)
    except Exception:
        pass
    if wb_res is None and ret:
        try:
            wb_res = json.loads(ret)
        except Exception:
            wb_res = {"ok": False, "errors": [_txt(ret)[:300]]}
    if not isinstance(wb_res, dict):
        wb_res = {"ok": False, "errors": [u"Workbench 未返回有效结果"]}

    # 立刻刷新 Mechanical 材料库，让新材料马上出现在 Mechanical 和网页下拉框中
    try:
        _model().Materials.RefreshMaterials()
    except Exception:
        pass
    _cache_bust()
    try:
        ExtAPI.DataModel.Tree.Refresh()
    except Exception:
        pass

    mats_now = _available_materials()
    bmap = {}
    for b in _bodies():
        try:
            if _safe(b, "Suppressed", False):
                continue
        except Exception:
            pass
        nm = _txt(_safe(b, "Name", u"")).strip()
        if nm:
            bmap[nm] = _body_material(b)

    return {
        "ok": bool(wb_res.get("ok")),
        "added": wb_res.get("added") or [],
        "updated": wb_res.get("updated") or [],
        "existed": wb_res.get("existed") or [],
        "errors": wb_res.get("errors") or [],
        "systems": wb_res.get("systems") or [],
        "materials": mats_now,
        "body_materials": bmap,
        "error": u"；".join(wb_res.get("errors") or []) if not wb_res.get("ok") else u"",
    }


def op_list_bodies(payload):

    _cv = _cache_get(_CACHE_BODIES)
    if _cv is not None:
        return _cv
    """列出全部体的几何信息（含最终类别名，用于核对与建模记忆）"""
    factor = _len_factor()

    # 先算"最终类别"，保证和界面上的类别一致
    recs = _body_records()
    grouped = _final_categories(recs)
    final_cat = {}
    for cat, items in grouped.items():
        for r in items:
            final_cat[r["name"]] = cat

    out = []
    for b in _bodies():
        _sup = bool(_safe(b, "Suppressed", False))
        name = _txt(_safe(b, "Name", u"?"))
        lx = _mm_value(_safe(b, "LengthX", 0))
        ly = _mm_value(_safe(b, "LengthY", 0))
        lz = _mm_value(_safe(b, "LengthZ", 0))
        cy = _mm_value(_safe(b, "CentroidY", 0))
        cx = _mm_value(_safe(b, "CentroidX", 0))
        cz = _mm_value(_safe(b, "CentroidZ", 0))
        gid = None
        try:
            gid = int(_safe(b, "GetGeoBody")().Id)
        except Exception:
            pass
        # 跳过无几何的空壳节点（例如 Part 占位节点：无 id、尺寸全 0）
        if gid is None and lx <= 0 and ly <= 0 and lz <= 0:
            continue
        out.append({"name": name, "id": gid, "suppressed": _sup,
                    "lx": round(lx, 1), "ly": round(ly, 1), "lz": round(lz, 1),
                    "cx": round(cx, 1), "cy": round(cy, 1), "cz": round(cz, 1),
                    "shell": u"urface" in _txt(_safe(b, "GeometryType", u"")),
                    "vol": round(_vol_value(_safe(b, "Volume", 0)), 1),
                    "material": _body_material(b),
                    "category": final_cat.get(name) or _category_of(name, u"未分类")})
    out.sort(key=lambda d: (d["category"], d["name"]))
    _res1 = {"ok": True, "count": len(out), "bodies": out, "materials": _available_materials()}
    _cache_put(_CACHE_BODIES, _res1)
    return _res1


def op_failed_detail(payload):
    """失败体清单：以 Mechanical 的消息为依据区分黄色失败 / 粉色过期"""
    # ---- 1) 体基本信息 ----
    bodies = []
    for b in _bodies():
        try:
            if _safe(b, "Suppressed", False):
                continue
        except Exception:
            pass
        st = _txt(_safe(b, "ObjectState", u""))
        gid = None
        try:
            gid = int(b.GetGeoBody().Id)
        except Exception:
            pass
        dims = sorted([_mm_value(_safe(b, "LengthX", 0)),
                       _mm_value(_safe(b, "LengthY", 0)),
                       _mm_value(_safe(b, "LengthZ", 0))])
        bodies.append({"obj": b, "name": _txt(_safe(b, "Name", u"")),
                       "state": st, "id": gid, "dims": dims})

    # ---- 2) 从消息里取"真正失败"的体 ----
    failed_names = set()
    msgs_info = []
    try:
        msgs = list(_extapi().Application.Messages)
    except Exception:
        msgs = []
    _st = _stamp_read()
    _start_ts = float(_st.get("mesh_start_ts") or 0)
    _mesh_ts = float(_st.get("mesh_ts") or 0)
    _ctrl_ts = float(_st.get("ctrl_ts") or 0)
    body_name_set = set(x["name"] for x in bodies)
    for m in msgs:
        try:
            text = _txt(_safe(m, "DisplayString", u""))
            sev = _txt(_safe(m, "Severity", u""))
            ts = _txt(_safe(m, "TimeStamp", u""))
        except Exception:
            continue
        # 只采信本次网格之后的失败消息（IronPython 2.7 用 time.mktime，不能用 datetime.timestamp）
        if _start_ts > 0 and ts:
            try:
                import datetime as _dt
                _t = _dt.datetime.strptime(ts.strip(), "%Y/%m/%d %H:%M:%S")
                if time.mktime(_t.timetuple()) < _start_ts - 5:
                    continue
            except Exception:
                pass
        low = text.lower()
        is_fail = (
            (sev.lower() == u"error")
            or (u"fail" in low)
            or (u"could not be generated" in low)
            or (u"cannot be meshed" in low)
            or (u"unsuitable for thin model sweeping" in low)
            or (u"无法" in text)
        )
        src_obj = None
        try:
            src_obj = _safe(m, "Source")
        except Exception:
            src_obj = None
        sname = u""
        if src_obj is not None:
            try:
                sname = _txt(_safe(src_obj, "Name", u""))
            except Exception:
                sname = u""
        if is_fail:
            msgs_info.append({"text": text[:120], "severity": sev,
                              "source": sname, "time": ts})
            if sname and (u"Body" in _txt(src_obj.GetType().Name if src_obj is not None else u"")
                          or sname in body_name_set):
                failed_names.add(sname)

    try:
        els = int(_safe(_mesh(), "Elements", 0))
    except Exception:
        els = 0

    # 关键：刚完成划网（mesh_ts >= ctrl_ts）或存在 Mesh 级失败消息且未在划网后再改控制项时，
    # Mechanical 常把多个失败体合并到一条 Mesh 级 Error 中而不逐体报 Source；
    # 此时所有非 Meshed 体都是真正的失败体，不能误判为"粉色过期"！
    ctrl_modified_after_mesh = (_ctrl_ts > 0 and _mesh_ts > 0 and _ctrl_ts > _mesh_ts + 1.0)
    has_mesh_level_err = any(
        (mi.get("source") == u"Mesh")
        or (u"could not be generated" in (mi.get("text") or u"").lower())
        for mi in msgs_info
    )
    treat_unmeshed_as_failed = (
        els > 0
        and (not ctrl_modified_after_mesh)
        and ((_mesh_ts > 0 and _mesh_ts >= _ctrl_ts) or has_mesh_level_err)
    )

    # ---- 3) 组织输出 ----
    out = []
    pink = []
    for item in bodies:
        b = item["obj"]
        name = item["name"]
        st = item["state"]
        has_fix = False
        try:
            want = u"SIZE_FIX_%s" % name
            for c in (_mesh().Children or []):
                if _txt(_safe(c, "Name", u"")) == want:
                    has_fix = True
                    break
        except Exception:
            has_fix = False

        defeature = None
        fix_size = None
        try:
            want = u"SIZE_FIX_%s" % name
            for c in (_mesh().Children or []):
                if _txt(_safe(c, "Name", u"")) != want:
                    continue
                fix_size = round(_mm_value(_safe(c, "ElementSize", 0)), 2) or None
                for p in c.Properties:
                    if _txt(_safe(p, "Name", u"")) == "LocalDefeaturingTolerance":
                        sv = _txt(_safe(p, "StringValue", u""))
                        if sv and not sv.startswith(u"Default"):
                            try:
                                defeature = float(sv.split()[0])
                            except Exception:
                                pass
                        break
                break
        except Exception:
            pass

        dims = item["dims"]
        row = {"name": name, "id": item["id"], "state": st,
               "meshed": (st == u"Meshed"),
               "fix_size": fix_size, "defeature": defeature,
               "min_dim": round(dims[0], 1) if dims and dims[0] > 0 else None,
               "max_dim": round(dims[-1], 1) if dims else None}

        if st == u"Meshed":
            if has_fix:
                out.append(row)          # 历史记录：已成功，绿灯
            continue
        if name in failed_names or treat_unmeshed_as_failed:
            out.append(row)              # 黄色：真失败
        else:
            pink.append(row)             # 粉色：改控制项后过期，不列入失败

    # 回退：有失败消息但没指向具体体时，非 Meshed 全部当失败（标注 uncertain）
    uncertain = False
    if not failed_names and msgs_info and not treat_unmeshed_as_failed:
        uncertain = True
        out2 = []
        for item in bodies:
            if item["state"] == u"Meshed":
                continue
            out2.append({"name": item["name"], "id": item["id"],
                         "state": item["state"], "meshed": False,
                         "fix_size": None, "defeature": None,
                         "min_dim": round(item["dims"][0], 1) if item["dims"] and item["dims"][0] > 0 else None,
                         "max_dim": round(item["dims"][-1], 1) if item["dims"] else None})
        if out2:
            out = out2
            pink = []

    out.sort(key=lambda d: d["name"])
    return {"ok": True, "count": len(out), "bodies": out,
            "raw_count": len(out) + len(pink),
            "pink_count": len(pink),
            "pink": [p["name"] for p in pink][:60],
            "stale": els <= 0,
            "mesh_state": _txt(_safe(_mesh(), "ObjectState", u"-")),
            "uncertain": uncertain,
            "messages": msgs_info[:8]}

def op_set_body_size(payload):
    """给单个体设置/更新 SIZE_FIX 尺寸"""
    body_name = _txt((payload or {}).get("body_name") or u"")
    try:
        size = float((payload or {}).get("size"))
    except Exception:
        return {"ok": False, "error": u"size 无效"}
    if not body_name:
        return {"ok": False, "error": u"缺少 body_name"}

    target = None
    bid = None
    for b in _bodies():
        if _txt(_safe(b, "Name", u"")) == body_name:
            target = b
            try:
                bid = int(b.GetGeoBody().Id)
            except Exception:
                bid = None
            break
    if target is None or bid is None:
        return {"ok": False, "error": u"找不到体 %s" % body_name}

    # 找已有的 SIZE_FIX
    ctrl = None
    for c in (_mesh().Children or []):
        nm = _txt(_safe(c, "Name", u""))
        if not nm.startswith(u"SIZE_FIX_"):
            continue
        try:
            ids = [int(x) for x in (_safe(_safe(c, "Location"), "Ids") or [])]
        except Exception:
            continue
        if bid in ids:
            ctrl = c
            break

    from Ansys.Core.Units import Quantity
    if ctrl is not None:
        try:
            ctrl.ElementSize = Quantity(u"%.3f [mm]" % size)
            out = {"ok": True, "control": _txt(_safe(ctrl, "Name", u"")),
                   "size_mm": size, "created": False,
                   "value": _txt(_safe(ctrl, "ElementSize", u""))}
            # 关键：从类别控制项里摘除，否则类别尺寸仍会覆盖该体
            try:
                _rm, _er = _exclude_body_from_categories(bid, body_name)
                if _rm:
                    out["excluded_from"] = _rm
                if _er:
                    out["exclude_errors"] = _er
            except Exception as _e:
                out["exclude_errors"] = [_txt(_e)[:60]]
            return out
        except Exception:
            return {"ok": False, "error": _tail(traceback.format_exc(), 300)}

    ctrl, err = _new_sizing_named(u"SIZE_FIX_" + body_name.replace(u"\\", u"_")[:24],
                                  [bid], size)
    if ctrl is None:
        return {"ok": False, "error": err}
    _out2 = {"excluded_from": []}
    try:
        _rm2, _er2 = _exclude_body_from_categories(bid, body_name)
        if _rm2:
            _out2["excluded_from"] = _rm2
        if _er2:
            _out2["exclude_errors"] = _er2
    except Exception as _e:
        _out2["exclude_errors"] = [_txt(_e)[:60]]
    _out2.update({"ok": True,
                  "control": _txt(_safe(ctrl, "Name", u"")),
                  "size_mm": size,
                  "created": True,
                  "value": _txt(_safe(ctrl, "ElementSize", u""))})
    return _out2


def op_set_bodies_size(payload):
    """批量给多个失败体设修复尺寸；可选顺带重新生成网格"""
    items = (payload or {}).get("items") or []
    regen = bool((payload or {}).get("regenerate"))
    results = []
    ok_all = True
    for it in items:
        if _cancelled():
            results.append({"body": it.get("body_name"), "ok": False,
                            "error": u"已被用户停止"})
            ok_all = False
            break
        r = op_set_body_size(it)
        if not r.get("ok"):
            ok_all = False
        results.append({"body": it.get("body_name"), "ok": bool(r.get("ok")),
                        "control": r.get("control"), "created": r.get("created"),
                        "error": r.get("error")})
        _progress(u"set_bodies_size", u"设置修复尺寸", len(results), len(items))

    out = {"ok": ok_all, "count": len(results), "results": results}
    if regen:
        _progress(u"set_bodies_size", u"重新生成网格")
        m = op_mesh({"timeout": 1800})
        out["mesh"] = {"ok": m.get("ok"), "elements": m.get("elements"),
                       "nodes": m.get("nodes"),
                       "failed": len(m.get("failed_bodies") or []),
                       "mesh_state": m.get("mesh_state")}
    return out


def op_add_to_control(payload):
    """把若干体加进已有控制项的作用域（保留原有的体）"""
    cname = _txt((payload or {}).get("control") or u"")
    names = (payload or {}).get("bodies") or []
    if not cname or not names:
        return {"ok": False, "error": u"缺少 control 或 bodies"}

    ctrl = None
    for c in (_mesh().Children or []):
        if _txt(_safe(c, "Name", u"")) == cname:
            ctrl = c
            break
    if ctrl is None:
        return {"ok": False, "error": u"找不到控制项 %s" % cname}

    ids = []
    try:
        ids = [int(x) for x in (_safe(_safe(ctrl, "Location"), "Ids") or [])]
    except Exception:
        ids = []

    id_by_name = {}
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        try:
            id_by_name[_txt(_safe(b, "Name", u""))] = int(b.GetGeoBody().Id)
        except Exception:
            continue

    added, missing = [], []
    for nm in names:
        gid = id_by_name.get(nm)
        if gid is None:
            missing.append(nm)
            continue
        if gid not in ids:
            ids.append(gid)
            added.append(nm)

    if not added:
        return {"ok": True, "control": cname, "added": [], "missing": missing,
                "total_ids": len(ids), "message": u"已包含，无需改动"}

    manager = _extapi().SelectionManager
    try:
        info = manager.CreateSelectionInfo(_sel_enum())
        info.Ids = list(ids)
        ctrl.Location = info
    except Exception:
        return {"ok": False, "error": _tail(traceback.format_exc(), 300)}

    return {"ok": True, "control": cname, "added": added, "missing": missing,
            "total_ids": len(ids)}


def op_delete_controls(payload):
    """按名字删除控制项；names=[...] 或 prefix='SIZE_'"""
    names = [n for n in ((payload or {}).get("names") or []) if n]
    prefix = (payload or {}).get("prefix") or u""
    nameset = set(names)
    removed, failed = [], []
    for c in list(_mesh().Children or []):
        if _cancelled():
            return {"ok": False, "cancelled": True, "removed": removed,
                    "failed": failed, "error": u"已被用户停止"}
        nm = _txt(_safe(c, "Name", u""))
        hit = nm in nameset or (prefix and nm.startswith(prefix))
        if not hit:
            continue
        try:
            c.Delete()
            removed.append(nm)
        except Exception:
            failed.append(nm)
    return {"ok": not failed, "removed": removed, "count": len(removed),
            "failed": failed}


def op_body_quality_scan(payload):
    """扫描体的几何质量：面数/最小面面积/最短边/微小面个数
    微小面(sliver)和极短边是网格失败最常见的原因。
    """
    factor = _len_factor()
    out = []
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        name = _txt(_safe(b, "Name", u"?"))
        lx = _mm_value(_safe(b, "LengthX", 0))
        ly = _mm_value(_safe(b, "LengthY", 0))
        lz = _mm_value(_safe(b, "LengthZ", 0))
        dims = sorted([d for d in (lx, ly, lz) if d > 0])
        small_dim = dims[0] if dims else 0.0
        item = {"name": name, "dim_small": round(small_dim, 2),
                "faces": 0, "edges": 0, "min_face_area": None,
                "min_edge_mm": None, "sliver_faces": 0, "short_edges": 0}
        faces = []
        try:
            faces = list(b.Faces)
        except Exception:
            faces = []
        item["faces"] = len(faces)
        areas = []
        for f in faces:
            try:
                a = float(_safe(f, "Area", 0.0))
                if a > 0:
                    areas.append(a / (factor * factor))
            except Exception:
                pass
        if areas:
            item["min_face_area"] = round(min(areas), 6)
            ref = (small_dim * small_dim) if small_dim > 0 else 0
            if ref > 0:
                item["sliver_faces"] = len([a for a in areas if a < ref * 0.01])
        edges = []
        try:
            edges = list(b.Edges)
        except Exception:
            edges = []
        item["edges"] = len(edges)
        lens = []
        for e in edges:
            try:
                L = float(_safe(e, "Length", 0.0))
                if L > 0:
                    lens.append(L / factor)
            except Exception:
                pass
        if lens:
            item["min_edge_mm"] = round(min(lens), 4)
            if small_dim > 0:
                item["short_edges"] = len([L for L in lens if L < small_dim * 0.02])
        # 便捷判据
        item["bad"] = bool(
            (item["min_edge_mm"] is not None and small_dim > 0 and
             item["min_edge_mm"] < small_dim * 0.005) or
            item["sliver_faces"] > 0 or item["short_edges"] > 0
        )
        out.append(item)
    out.sort(key=lambda d: (-d["sliver_faces"], -d["short_edges"]))
    return {"ok": True, "count": len(out), "bodies": out,
            "bad_count": len([x for x in out if x["bad"]])}


def op_diag_states(payload):
    """诊断：网格与各控制项的 ObjectState / State / 错误信息"""
    mesh = _mesh()
    out = {"mesh": {}, "children": [], "problems": []}

    def _state(obj):
        return {"name": _txt(_safe(obj, "Name", u"")),
                "category": _txt(_safe(obj, "DataModelObjectCategory", u"")),
                "ObjectState": _txt(_safe(obj, "ObjectState", u"")),
                "State": _txt(_safe(obj, "State", u"")),
                "Suppressed": bool(_safe(obj, "Suppressed", False))}

    try:
        out["mesh"] = _state(mesh)
        out["mesh"]["elements"] = _safe(mesh, "Elements", 0)
        out["mesh"]["nodes"] = _safe(mesh, "Nodes", 0)
        for attr in ("ElementSize", "MinimumSize", "DefeatureTolerance",
                     "CurvatureNormalAngle", "CaptureCurvature", "CaptureProximity"):
            try:
                out["mesh"][attr] = _txt(getattr(mesh, attr))
            except Exception:
                pass
    except Exception:
        out["mesh"]["error"] = _tail(traceback.format_exc(), 300)

    for c in list(_mesh().Children or []):
        st = _state(c)
        try:
            st["elementsize"] = _txt(_safe(c, "ElementSize", u""))
        except Exception:
            pass
        try:
            st["method"] = _txt(_safe(c, "Method", u""))
        except Exception:
            pass
        try:
            st["scope"] = len(list(_safe(_safe(c, "Location"), "Ids") or []))
        except Exception:
            st["scope"] = 0
        out["children"].append(st)
        if st["ObjectState"] not in (u"FullyDefined", u"Solved", u"UpToDate", u"NotSolved"):
            out["problems"].append(st)
        elif st["Suppressed"]:
            out["problems"].append(st)
        elif st["scope"] == 0:
            out["problems"].append(st)
    return {"ok": True, "result": out}


def op_geo_faces(payload):
    """查询几何拓扑：面数/边数/最小面面积/最短边长（判断是否有小特征、突出）"""
    want = _txt((payload or {}).get("body") or u"")
    factor = _len_factor()
    out = []
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        nm = _txt(_safe(b, "Name", u""))
        if want and nm != want:
            continue
        item = {"name": nm, "faces": None, "edges": None,
                "min_face_area": None, "min_edge_mm": None,
                "small_faces": 0, "short_edges": 0, "err": None}
        try:
            geo = b.GetGeoBody()
        except Exception:
            geo = None
        faces, edges = [], []
        try:
            faces = list(geo.Faces) if geo is not None else []
        except Exception as e1:
            item["err"] = u"faces: %s" % e1
        try:
            edges = list(geo.Edges) if geo is not None else []
        except Exception as e2:
            item["err"] = (item["err"] or u"") + u" edges: %s" % e2
        item["faces"] = len(faces)
        item["edges"] = len(edges)

        areas = []
        for f in faces:
            try:
                a = float(f.Area) / (factor * factor)
                if a > 0:
                    areas.append(a)
            except Exception:
                pass
        lens = []
        for e in edges:
            try:
                L = float(e.Length) / factor
                if L > 0:
                    lens.append(L)
            except Exception:
                pass
        if areas:
            areas.sort()
            item["min_face_area"] = round(areas[0], 4)
            item["area_p10"] = round(areas[max(0, len(areas) // 10)], 2)
            med = areas[len(areas) // 2]
            item["small_faces"] = len([a for a in areas if med > 0 and a < med * 0.01])
        if lens:
            lens.sort()
            item["min_edge_mm"] = round(lens[0], 4)
            mede = lens[len(lens) // 2]
            item["short_edges"] = len([l for l in lens if mede > 0 and l < mede * 0.02])
        out.append(item)
    return {"ok": True, "count": len(out), "bodies": out}


def op_read_plan(payload):
    """读取 Mechanical 里现有的网格规划：每个控制项 + 它覆盖的体"""
    # geo id -> 体名
    id_name = {}
    bodies_all = []
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        nm = _txt(_safe(b, "Name", u"?"))
        try:
            gid = int(_safe(b, "GetGeoBody")().Id)
        except Exception:
            gid = None
        if gid is not None:
            id_name[gid] = nm
        bodies_all.append(nm)

    controls = []
    covered = set()
    try:
        children = list(_mesh().Children or [])
    except Exception:
        children = []
    for c in children:
        nm = _txt(_safe(c, "Name", u""))
        cat = _txt(_safe(c, "DataModelObjectCategory", u""))
        ids = []
        try:
            ids = [int(x) for x in (_safe(_safe(c, "Location"), "Ids") or [])]
        except Exception:
            pass
        names = [id_name[i] for i in ids if i in id_name]
        covered.update(names)
        item = {"name": nm, "category": cat, "count": len(names),
                "bodies": names}
        try:
            v = _mm_value(_safe(c, "ElementSize", 0))
            item["size_mm"] = round(v, 2) if v > 0 else None
        except Exception:
            item["size_mm"] = None
        try:
            item["method"] = _txt(_safe(c, "Method", u"")) or None
        except Exception:
            item["method"] = None
        for extra in ("Behavior", "SweepNumberDivisions", "FreeFaceMeshType",
                      "ElementOrder", "Algorithm"):
            try:
                val = _safe(c, extra, None)
                if val is not None:
                    item[extra] = _txt(val)
            except Exception:
                pass
        controls.append(item)

    controls.sort(key=lambda d: -d["count"])
    uncovered = sorted([n for n in bodies_all if n not in covered])
    return {"ok": True, "controls": controls, "control_count": len(controls),
            "body_count": len(bodies_all), "uncovered_count": len(uncovered),
            "uncovered": uncovered[:80]}


def op_controls_from_plan(payload):
    """按"记忆方案"建控制项：plan = [{category, size, method, bodies:[体名]}]"""
    plan = (payload or {}).get("plan") or []
    if not plan:
        return {"ok": False, "error": u"plan 为空"}

    ids_by_name = {}
    body_geom = {}
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        try:
            bid = int(b.GetGeoBody().Id)
            ids_by_name[_txt(_safe(b, "Name", u""))] = bid
            dims = sorted([_mm_value(_safe(b, "LengthX", 0)),
                           _mm_value(_safe(b, "LengthY", 0)),
                           _mm_value(_safe(b, "LengthZ", 0))])
            vol = _vol_value(_safe(b, "Volume", 0))
            body_geom[bid] = (dims, vol)
        except Exception:
            continue

    existing_sizes = _size_ctrls()
    existing_methods = _method_ctrls()
    created, methods, errors, skipped = [], [], [], []
    for item in plan:
        if _cancelled():
            errors.append(u"已被用户停止")
            break
        cat = _txt(item.get("category"))
        names = item.get("bodies") or []
        ids = [ids_by_name[n] for n in names if n in ids_by_name]
        if not ids:
            skipped.append(u"%s（找不到体）" % cat)
            continue
        try:
            size = float(item.get("size") or 30)
        except Exception:
            size = 30.0

        # 尺寸控制项：已有则更新（按 ObjectId 精准保留 existing，只删多余重复项），没有才新建
        existing = existing_sizes.get(cat)
        if existing is not None:
            # 顺手清理同名重复尺寸控制项（必须按 ObjectId 判等，绝不能用 is，否则 COM 包装对象不同会全删）
            try:
                _keep_oid = _safe(existing, "ObjectId", None)
                _kept_one = False
                for _dup in list(_mesh().Children or []):
                    _dnm = _txt(_safe(_dup, "Name", u""))
                    _dcat = _txt(_safe(_dup, "DataModelObjectCategory", u"")).lower()
                    if not ((u"sizing" in _dcat or _dnm.startswith(u"SIZE_")) and (
                            _dnm == cat or _dnm == (u"SIZE_" + cat))):
                        continue
                    _doid = _safe(_dup, "ObjectId", None)
                    if (_keep_oid is not None and _doid == _keep_oid) or (not _kept_one):
                        _kept_one = True
                        existing = _dup
                        continue
                    try:
                        _dup.Delete()
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                cur_sz = _ctrl_size(existing)
                if cur_sz is None or abs(float(cur_sz) - size) >= 1e-3:
                    from Ansys.Core.Units import Quantity
                    existing.ElementSize = Quantity(u"%.3f [mm]" % size)
                created.append(u"%s（更新 %s）" % (cat, size))
            except Exception:
                errors.append(u"%s: 更新尺寸失败" % cat)
        else:
            ctrl, err = _new_sizing(cat, ids, size)
            if ctrl is None:
                errors.append(u"%s: %s" % (cat, err))
            else:
                # 用类别原名，不加 SIZE_ 前缀（保持用户自己的命名）
                try:
                    if _txt(_safe(ctrl, "Name", u"")) != cat:
                        ctrl.Name = cat
                except Exception:
                    pass
                existing_sizes[cat] = ctrl
                created.append(u"%s（新建 %s）" % (cat, size))

        # 方法（复用外层 existing_methods 与 body_geom，避免重复扫描 COM）
        method = _txt(item.get("method") or u"Automatic")
        try:
            div = item.get("divisions")
            if div is None and method == u"Sweep" and _is_plate_like(ids, body_geom=body_geom):
                div = 2          # 仅薄板/波纹板类默认 2 层
            okm, errm = _set_method_for(
                cat, ids, method, div,
                existing_ctrl=existing_methods.get(cat),
                body_geom=body_geom)
            if okm:
                if method not in (u"", u"Automatic"):
                    methods.append(u"%s=%s" % (cat, method))
            else:
                errors.append(u"%s 方法: %s" % (cat, errm))
        except Exception:
            errors.append(u"%s 方法异常" % cat)
        _progress(u"controls_from_plan", u"按记忆建控制项",
                  len(created) + len(errors), len(plan))

    return {"ok": not errors, "created": created, "methods": methods,
            "errors": errors, "skipped": skipped,
            "category_count": len(plan)}


def _is_plate_like_body(dims, vol):
    """单体的薄板/波纹板几何判定（IronPython 2.7 纯计算，不触发 COM）"""
    if not dims or dims[0] <= 0:
        return False
    d0, d1, d2 = dims[0], dims[1], dims[2]
    bbox = d0 * d1 * d2 or 1.0
    fill = max(0.0, min(1.0, vol / bbox))
    ratio = d1 / d0 if d0 > 0 else 0.0
    if fill >= 0.6:
        return d0 <= 8.0 and ratio >= 3.0
    w = 0.5 * d1 * (1.0 - (max(0.0, 1.0 - fill)) ** 0.5)
    w = max(0.3, min(w, d0))
    if w <= 8.0 and d0 <= 60.0:
        return True
    # 波纹板/压型板：壁厚/投影面积组合判据（等效厚度 t_eff = vol / (d1*d2)）
    area = d1 * d2
    if area >= 40000.0 and d0 <= 80.0 and ratio >= 3.0 and fill <= 0.35:
        t_eff = vol / area
        if 0.0 < t_eff <= 6.5:
            return True
    return False


def _is_plate_like(ids, body_geom=None):
    """判断作用域里的体是不是"薄板/薄壁/波纹板结构"（支持复用已扫描几何缓存）"""
    try:
        id_set = set(int(x) for x in (ids or []))
        if not id_set:
            return False
        plate_cnt = 0
        total_cnt = 0
        if body_geom is not None:
            for bid in id_set:
                g = body_geom.get(bid)
                if not g:
                    continue
                total_cnt += 1
                if _is_plate_like_body(g[0], g[1]):
                    plate_cnt += 1
            return bool(total_cnt and plate_cnt * 2 >= total_cnt)
        for b in _bodies():
            try:
                if int(b.GetGeoBody().Id) not in id_set:
                    continue
            except Exception:
                continue
            dims = sorted([_mm_value(_safe(b, "LengthX", 0)),
                           _mm_value(_safe(b, "LengthY", 0)),
                           _mm_value(_safe(b, "LengthZ", 0))])
            if dims[0] <= 0:
                continue
            vol = _vol_value(_safe(b, "Volume", 0))
            total_cnt += 1
            if _is_plate_like_body(dims, vol):
                plate_cnt += 1
        return bool(total_cnt and plate_cnt * 2 >= total_cnt)
    except Exception:
        return False


def _set_auto_thin(ctrl):
    """把方法控制项的 Src/Trg Selection 设为 Automatic Thin（按标签验证）"""
    try:
        prop = ctrl.PropertyByAPIName(u"SourceTargetSelection")
        for i in range(0, 8):
            try:
                prop.InternalValue = i
            except Exception:
                return False
            if _txt(prop.StringValue).strip().lower() == u"automatic thin":
                return True
        return False
    except Exception:
        return False


def _apply_sweep_divisions(ctrl, method, divisions, ids=None, force=False):
    """扫掠层数（穿过厚度方向分段数）；任何异常都不外抛
       force=True：调用方已明确这是薄板类别，跳过"板状"几何门槛
    """
    try:
        if method not in (u"Sweep", u"MultiZone") or not divisions:
            return False
        if (not force) and ids is not None and not _is_plate_like(ids):
            return False
        try:
            n = int(divisions)
        except Exception:
            return False
        for prop in (u"SweepNumDivisions", u"SweepNumberDivisions"):
            try:
                setattr(ctrl, prop, n)
                # 回读确认，避免"设了但没生效"
                try:
                    cur = _mm_value(_safe(ctrl, prop, 0))
                    if int(cur) == n:
                        return True
                except Exception:
                    return True
            except Exception:
                pass
        for pname in (u"SweepNumDivisions", u"SweepNumberDivisions", u"Divisions"):
            try:
                obj = ctrl.PropertyByAPIName(pname)
                if obj is not None:
                    obj.InternalValue = n
                    return True
            except Exception:
                pass
        return False
    except Exception:
        return False


_UNSET_CTRL = object()


def _set_method_for(cat, ids, method, divisions=None, existing_ctrl=_UNSET_CTRL, return_changed=False, body_geom=None):
    """给指定类别（按给定体 id）设置方法控制项（差异更新，避免重复写 COM）"""
    def _ret(ok, err, changed):
        if return_changed:
            return ok, err, changed
        return ok, err

    existing = _method_ctrls().get(cat) if existing_ctrl is _UNSET_CTRL else existing_ctrl
    if method in (u"", u"Automatic", u"自动"):
        if existing is not None:
            try:
                existing.Delete()
            except Exception:
                pass
            return _ret(True, u"", True)
        return _ret(True, u"", False)

    want_thin = bool(divisions) or (method == u"Sweep" and _is_plate_like(ids, body_geom=body_geom))

    # 差异校验：已有控制项且方法/作用域/层数均一致则直接跳过
    if existing is not None:
        try:
            cur_m = _txt(_safe(existing, "Method", u"")).strip()
            cur_ids = set(_ctl_ids(existing))
            want_ids = set(int(x) for x in ids)
            same_div = True
            if divisions:
                cur_div = None
                for _p in (u"SweepNumDivisions", u"SweepNumberDivisions"):
                    _v = _safe(existing, _p, None)
                    if _v is not None:
                        try:
                            cur_div = int(float(_txt(_v).split(u"[")[0].strip()))
                            break
                        except Exception:
                            pass
                same_div = (cur_div == int(divisions))
            if cur_m.lower() == method.lower() and cur_ids == want_ids and same_div:
                return _ret(True, u"", False)
        except Exception:
            pass

    manager = _extapi().SelectionManager
    info = None
    try:
        info = manager.CreateSelectionInfo(_sel_enum())
    except Exception:
        info = None
    if info is None:
        return _ret(False, u"CreateSelectionInfo 失败", False)
    try:
        info.Ids = list(ids)
    except Exception:
        return _ret(False, u"Ids 赋值失败", False)
    if existing is not None:
        try:
            existing.Location = info
        except Exception:
            pass
        ok, err = _set_method(existing, method)
        if ok:
            if method == u"Sweep" and want_thin:
                _set_auto_thin(existing)
            if divisions:
                _apply_sweep_divisions(existing, method, divisions, ids, force=True)
        return _ret(ok, err, ok)
    try:
        adder = _safe(_mesh(), "AddAutomaticMethod")
        ctrl = adder()
        ctrl.Name = u"METHOD_" + cat
        ctrl.Location = info
        ok, err = _set_method(ctrl, method)
        if ok:
            if method == u"Sweep" and want_thin:
                _set_auto_thin(ctrl)
            if divisions:
                _apply_sweep_divisions(ctrl, method, divisions, ids, force=True)
        return _ret(ok, err, ok)
    except Exception:
        return _ret(False, _tail(traceback.format_exc(), 200), False)


def op_delete_fix_controls(payload):
    """删除全部 SIZE_FIX_* 控制项（仅这些，不动类别控制项）"""
    keep = set((payload or {}).get("keep") or [])
    deleted = []
    kept = []
    try:
        children = list(_mesh().Children or [])
    except Exception:
        return {"ok": False, "error": u"读取控制项失败"}
    for c in children:
        nm = _txt(_safe(c, "Name", u""))
        if not nm.startswith(u"SIZE_FIX_"):
            continue
        if nm in keep:
            kept.append(nm)
            continue
        try:
            c.Delete()
            deleted.append(nm)
        except Exception:
            kept.append(nm)
    return {"ok": True, "deleted_count": len(deleted), "deleted": deleted[:40],
            "kept": kept[:40]}


def op_prune_controls(payload):
    """删除"类别已不存在"的控制项（分类规则变化后留下的孤儿），SIZE_FIX_ 保留"""
    recs = _body_records()
    grouped = _final_categories(recs)
    valid = set(grouped.keys())
    deleted = []
    kept = []
    try:
        children = list(_mesh().Children or [])
    except Exception:
        return {"ok": False, "error": u"读取控制项失败"}
    for c in children:
        nm = _txt(_safe(c, "Name", u""))
        if nm.startswith(u"SIZE_FIX_"):
            kept.append(nm)
            continue
        suffix = None
        for pre in (u"SIZE_", u"METHOD_", u"SWEEP_", u"SHELL_"):
            if nm.startswith(pre):
                suffix = nm[len(pre):].replace(u"_实体", u"")
                break
        if suffix is None:
            kept.append(nm)
            continue
        if suffix in valid:
            kept.append(nm)
            continue
        try:
            c.Delete()
            deleted.append(nm)
        except Exception:
            kept.append(nm)
    return {"ok": True, "deleted": deleted, "kept": len(kept),
            "valid_categories": len(valid)}


def op_clear_all(payload):
    """一键清理：删除 Mesh 下的全部控制项（尺寸/方法/扫掠/壳体等）"""
    try:
        children = list(_mesh().Children or [])
    except Exception:
        return {"ok": False, "error": _tail(traceback.format_exc(), 400)}

    removed = []
    failed = []
    for c in children:
        if _cancelled():
            return {"ok": False, "cancelled": True, "count": len(removed),
                    "removed": removed[:40], "failed": failed,
                    "error": u"已被用户停止"}
        nm = _txt(_safe(c, "Name", u""))
        try:
            c.Delete()
            removed.append(nm)
        except Exception:
            failed.append(nm)
    return {"ok": len(failed) == 0, "count": len(removed),
            "removed": removed, "failed": failed,
            "remaining": len(list(_mesh().Children or []))}


def op_get_params(payload):
    """列出某控制项的参数（优先 Details 面板可见项）"""
    ctrl, err = _find_ctrl(payload)
    if ctrl is None:
        return {"ok": False, "error": err}

    name = _txt(_safe(ctrl, "Name", u""))
    method = _txt(_safe(ctrl, "Method", u"")) or u"Automatic"
    # 允许前端指定"将要使用的方法"，从而显示该方法专属参数
    requested = _txt((payload or {}).get("method") or u"").strip()
    if requested:
        method = requested

    params = _collect_from_dir(ctrl)
    source = "dir"
    if not params:
        params = _collect_from_props(ctrl) or []
        source = "VisibleProperties"

    key = method if method in _METHOD_PARAMS else u"Automatic"
    primary_names = _METHOD_PARAMS.get(key, _DEFAULT_PARAMS)
    for p in params:
        p["primary"] = p["api"] in primary_names
        p["group"] = _group_of(p["api"])
    params.sort(key=lambda p: (0 if p["primary"] else 1, p["group"], p["api"]))

    groups = []
    for p in params:
        if p["group"] not in groups:
            groups.append(p["group"])

    return {"ok": True, "control": name, "method": method,
            "source": source, "params": params, "groups": groups}


def op_set_param(payload):
    """按 API 名写一个参数"""
    ctrl, err = _find_ctrl(payload)
    if ctrl is None:
        return {"ok": False, "error": err}

    api = _txt((payload or {}).get("api") or u"")
    raw = (payload or {}).get("value")
    if not api:
        return {"ok": False, "error": u"缺少 api 参数"}

    current = _safe(ctrl, api, _UNSET)
    if current is _UNSET:
        return {"ok": False, "error": u"控制项没有属性 %s" % api}

    # 目标值转换
    target = raw
    kind, _, options = _param_kind(current)
    try:
        if kind == "bool":
            if isinstance(raw, _STR_TYPES):
                target = _txt(raw).strip().lower() in (u"true", u"1", u"yes", u"是")
            else:
                target = bool(raw)
        elif kind == "number":
            f = float(raw)
            target = int(f) if abs(f - int(f)) < 1e-9 and isinstance(current, int) else f
        elif kind == "enum":
            import System
            t = current.GetType()
            member = _txt(raw)
            if member not in options:
                return {"ok": False, "error": u"%s 不是合法枚举（可选：%s）"
                        % (member, u", ".join(options))}
            target = System.Enum.Parse(t, member, True)
        elif kind == "quantity":
            from Ansys.Core.Units import Quantity
            text = _txt(raw)
            if u"[" not in text:
                unit = u"[mm]"
                try:
                    getter = _safe(ctrl, "PropertyByAPIName")
                    prop = getter(api) if callable(getter) else None
                    unit = _txt(_safe(prop, "Unit", u"[mm]") or u"[mm]")
                except Exception:
                    pass
                text = u"%s %s" % (_txt(raw), unit)
            target = Quantity(text)
    except Exception:
        return {"ok": False, "error": _tail(traceback.format_exc(), 400)}

    # 写入：优先走 Property.InternalValue
    written = False
    try:
        getter = _safe(ctrl, "PropertyByAPIName")
        if callable(getter):
            prop = getter(api)
            if prop is not None:
                prop.InternalValue = target
                written = True
    except Exception:
        written = False
    if not written:
        try:
            setattr(ctrl, api, target)
            written = True
        except Exception:
            return {"ok": False, "error": _tail(traceback.format_exc(), 400)}

    after = _txt(_safe(ctrl, api, u"?"))
    return {"ok": True, "control": _txt(_safe(ctrl, "Name", u"")),
            "api": api, "value": after}


def _ns_entity_kind(ns):
    """识别 Named Selection 包含的几何实体类型（Face/Edge/Body/Vertex/Geometry）"""
    try:
        loc = _safe(ns, "Location")
        ents = getattr(loc, "Entities", None) if loc is not None else None
        if ents:
            for e in ents:
                tn = _txt(e.GetType().Name).lower()
                if u"face" in tn:
                    return u"Face"
                if u"edge" in tn:
                    return u"Edge"
                if u"body" in tn:
                    return u"Body"
                if u"vert" in tn:
                    return u"Vertex"
                break
    except Exception:
        pass
    try:
        loc = _safe(ns, "Location")
        if loc is not None:
            ids = list(getattr(loc, "Ids", None) or [])
            if ids:
                geo = _extapi().DataModel.GeoData.GeoEntityById(int(ids[0]))
                if geo is not None:
                    tn = _txt(geo.GetType().Name).lower()
                    if u"face" in tn:
                        return u"Face"
                    if u"edge" in tn:
                        return u"Edge"
                    if u"body" in tn:
                        return u"Body"
                    if u"vert" in tn:
                        return u"Vertex"
    except Exception:
        pass
    return u"Geometry"


def _ns_match_ctrl(ctrl, ns_name):
    """判断网格控制项是否绑定到了名为 ns_name 的 Named Selection"""
    try:
        nm = _txt(_safe(ctrl, "Name", u""))
        if nm == (u"NS_SIZE_" + ns_name) or nm == (u"NS_INF_" + ns_name):
            return True
    except Exception:
        pass
    for attr in ("Location", "NamedSelection", "Boundary"):
        try:
            obj = _safe(ctrl, attr)
            if obj is not None and _txt(_safe(obj, "Name", u"")) == ns_name:
                return True
        except Exception:
            pass
    return False


def op_list_named_selections(payload):
    """列出 SpaceClaim 导入的所有 Named Selections 及其已配置的局部细化/边界层"""
    ns_root = _safe(_model(), "NamedSelections")
    if ns_root is None:
        return {"ok": True, "items": [], "count": 0}
    children = list(getattr(ns_root, "Children", None) or [])
    mesh_children = list(getattr(_mesh(), "Children", None) or [])

    items = []
    for ns in children:
        try:
            if _safe(ns, "Suppressed", False):
                continue
        except Exception:
            pass
        name = _txt(_safe(ns, "Name", u""))
        if not name:
            continue
        cnt = 0
        try:
            loc = _safe(ns, "Location")
            if loc is not None and getattr(loc, "Ids", None) is not None:
                cnt = len(list(loc.Ids))
        except Exception:
            cnt = 0
        kind = _ns_entity_kind(ns)

        # 查找对应的 Sizing 与 Inflation 控制项
        sizing_name = None
        size_mm = None
        behavior = u"Soft"
        capture_curvature = False
        curvature_min_mm = None
        curvature_angle_deg = None
        inf_name = None
        inf_layers = 0
        inf_option = None
        first_layer_mm = None
        inf_growth = None
        for c in mesh_children:
            cname = _txt(_safe(c, "Name", u""))
            ccat = _txt(_safe(c, "DataModelObjectCategory", u""))
            if not _ns_match_ctrl(c, name):
                continue
            if u"Sizing" in ccat or cname.startswith(u"NS_SIZE_"):
                sizing_name = cname
                sz = _ctrl_size(c)
                if sz is not None:
                    size_mm = round(float(sz), 2)
                b_txt = _txt(_safe(c, "Behavior", u"Soft"))
                if u"Hard" in b_txt:
                    behavior = u"Hard"
                else:
                    behavior = u"Soft"
                try:
                    _io_c = getattr(c, "InternalObject", None)
                    if _io_c is not None:
                        capture_curvature = bool(getattr(_io_c, "UseCurvatureSize", False))
                except Exception:
                    pass
                try:
                    _cmin = _mm_value(_safe(c, "LocalMinimumSize", 0))
                    if _cmin > 0:
                        curvature_min_mm = round(float(_cmin), 3)
                except Exception:
                    pass
                try:
                    _cang = _mm_value(_safe(c, "CurvatureNormalAngle", 0))
                    if _cang > 0:
                        curvature_angle_deg = round(float(_cang), 1)
                except Exception:
                    pass
            elif u"Inflation" in ccat or cname.startswith(u"NS_INF_"):
                inf_name = cname
                try:
                    inf_layers = int(float(_txt(_safe(c, "MaximumLayers", 0)).split(u"[")[0].strip()))
                except Exception:
                    inf_layers = 0
                try:
                    _io_val = _safe(c, "InflationOption", None)
                    if _io_val is not None:
                        inf_option = int(_io_val)
                except Exception:
                    inf_option = None
                try:
                    _fh = _mm_value(_safe(c, "FirstLayerHeight", 0))
                    if _fh > 0:
                        first_layer_mm = round(float(_fh), 4)
                except Exception:
                    first_layer_mm = None
                try:
                    _gr = _num(_safe(c, "GrowthRate", 0))
                    if _gr > 0:
                        inf_growth = round(float(_gr), 3)
                except Exception:
                    inf_growth = None

        items.append({
            "name": name,
            "count": cnt,
            "entity_type": kind,
            "sizing_name": sizing_name,
            "size_mm": size_mm,
            "behavior": behavior,
            "capture_curvature": capture_curvature,
            "curvature_min_mm": curvature_min_mm,
            "curvature_angle_deg": curvature_angle_deg,
            "inflation_name": inf_name,
            "inflation_layers": inf_layers,
            "inflation_option": inf_option,
            "first_layer_mm": first_layer_mm,
            "inflation_growth_rate": inf_growth,
        })
    return {"ok": True, "count": len(items), "items": items}


def _ns_component_id(ns):
    """取 Named Selection 的底层组件 ID（Int32，供 ComponentSelection 绑定使用）"""
    try:
        io = getattr(ns, "InternalObject", None)
        if io is not None:
            v = getattr(io, "ID", None)
            if v is not None:
                return int(v)
    except Exception:
        pass
    try:
        v = getattr(ns, "ObjectId", None)
        if v is not None:
            return int(v)
    except Exception:
        pass
    return None


def _scope_ctrl_to_ns(ctrl, ns, boundary_only=False):
    """把 Sizing/Inflation 的作用域切为 Named Selection 并直接绑定到指定分组对象 ns"""
    ns_id = _ns_component_id(ns)
    io = getattr(ctrl, "InternalObject", None)

    if boundary_only:
        # Inflation 边界：直接赋 BoundaryLocation = ns 会自动将 BoundaryDefineBy 切为 1 (Named Selection)
        try:
            ctrl.BoundaryLocation = ns
            return True, u""
        except Exception:
            pass
        if io is not None and ns_id is not None:
            try:
                io.BoundaryDefineBy = 1
                io.BoundaryComponentSelection = unicode(ns_id)
                return True, u""
            except Exception:
                pass
        try:
            ctrl.BoundaryLocation = ns.Location
            return True, u""
        except Exception:
            return False, _tail(traceback.format_exc(), 200)

    # Sizing：直接赋 Location = ns 会自动将 GeometryDefineBy 切为 1 (Named Selection) 并选中该组
    try:
        ctrl.Location = ns
        return True, u""
    except Exception:
        pass
    if io is not None and ns_id is not None:
        try:
            io.GeometryDefineBy = 1
            io.ComponentSelection = int(ns_id)
            return True, u""
        except Exception:
            pass
    try:
        ctrl.Location = ns.Location
        return True, u""
    except Exception:
        return False, _tail(traceback.format_exc(), 200)


def op_apply_ns_refinement(payload):
    """按 SpaceClaim 分组（Named Selections）批量应用局部细化尺寸与可选边界层
    payload = {
      "items": [{"name": "inlet", "size": 5.0, "behavior": "Soft", "inflation_layers": 0}, ...]
    }
    """
    from Ansys.Core.Units import Quantity
    try:
        _touch_ctrl()
    except Exception:
        pass
    ns_root = _safe(_model(), "NamedSelections")
    if ns_root is None:
        return {"ok": False, "error": u"当前模型没有 Named Selections"}
    ns_map = {}
    for ns in list(getattr(ns_root, "Children", None) or []):
        nm = _txt(_safe(ns, "Name", u""))
        if nm:
            ns_map[nm] = ns

    items = (payload or {}).get("items") or []
    mesh = _mesh()
    mesh_children = list(getattr(mesh, "Children", None) or [])

    applied, removed, inflations, errors = [], [], [], []
    # 预先获取活动体 ID（供边界层 Inflation 的 Geometry 作用域使用）
    active_body_ids = []
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        try:
            active_body_ids.append(int(b.GetGeoBody().Id))
        except Exception:
            pass

    for it in items:
        if _cancelled():
            errors.append(u"已被用户停止")
            break
        name = _txt(it.get("name") or u"").strip()
        if not name or name not in ns_map:
            errors.append(u"找不到分组: %s" % name)
            continue
        ns = ns_map[name]

        # 1) 局部细化尺寸 NS_SIZE_<name>
        raw_sz = it.get("size")
        want_sz = None
        if raw_sz not in (None, u"", ""):
            try:
                v = float(raw_sz)
                if v > 0:
                    want_sz = max(0.2, min(200.0, v))
            except Exception:
                want_sz = None

        cur_sz_ctrl = None
        cur_inf_ctrl = None
        for c in mesh_children:
            cname = _txt(_safe(c, "Name", u""))
            ccat = _txt(_safe(c, "DataModelObjectCategory", u""))
            if not _ns_match_ctrl(c, name):
                continue
            if u"Sizing" in ccat or cname.startswith(u"NS_SIZE_"):
                cur_sz_ctrl = c
            elif u"Inflation" in ccat or cname.startswith(u"NS_INF_"):
                cur_inf_ctrl = c

        if want_sz is None:
            if cur_sz_ctrl is not None and it.get("remove_if_empty", True):
                try:
                    cur_sz_ctrl.Delete()
                    removed.append(name)
                except Exception:
                    errors.append(u"%s 删除尺寸失败: %s" % (name, _tail(traceback.format_exc(), 150)))
        else:
            try:
                if cur_sz_ctrl is None:
                    cur_sz_ctrl = mesh.AddSizing()
                    cur_sz_ctrl.Name = u"NS_SIZE_" + name
                    mesh_children.append(cur_sz_ctrl)
                # 无论新建还是已有控制项，都确保 GeometryDefineBy == 1 (Named Selection) 并绑定到对应组
                _io_sz = getattr(cur_sz_ctrl, "InternalObject", None)
                _cur_gdb = None
                _cur_cid = None
                try:
                    _cur_gdb = int(getattr(_io_sz, "GeometryDefineBy", 0))
                    _cur_cid = int(getattr(_io_sz, "ComponentSelection", 0))
                except Exception:
                    pass
                _want_cid = _ns_component_id(ns)
                if (_cur_gdb != 1) or (_want_cid is not None and _cur_cid != _want_cid):
                    ok_sc, err_sc = _scope_ctrl_to_ns(cur_sz_ctrl, ns, boundary_only=False)
                    if not ok_sc:
                        errors.append(u"%s 绑定分组失败: %s" % (name, err_sc))
                        continue
                cur_val = _ctrl_size(cur_sz_ctrl)
                if cur_val is None or abs(float(cur_val) - want_sz) >= 1e-3:
                    cur_sz_ctrl.ElementSize = Quantity(u"%.3f [mm]" % want_sz)
                want_curv = bool(it.get("capture_curvature")) if ("capture_curvature" in it) else None
                beh = _txt(it.get("behavior") or u"Soft").strip()
                # 开启局部 Capture Curvature 时，Behavior 必须为 Soft（Hard 下 Mechanical 不支持局部曲率捕捉）
                if want_curv is True:
                    beh = u"Soft"
                if beh in (u"Soft", u"Hard"):
                    try:
                        from Ansys.Mechanical.DataModel.Enums import SizingBehavior
                        cur_b = _txt(_safe(cur_sz_ctrl, "Behavior", u""))
                        if beh not in cur_b:
                            cur_sz_ctrl.Behavior = getattr(SizingBehavior, beh)
                    except Exception:
                        pass
                # 局部 Capture Curvature（孔类结构优化）
                curv_tag = u""
                if want_curv is not None:
                    try:
                        _io_cv = getattr(cur_sz_ctrl, "InternalObject", None)
                        if _io_cv is not None and beh == u"Soft":
                            _io_cv.UseCurvatureSize = bool(want_curv)
                            if want_curv:
                                curv_tag = u"+曲率"
                                raw_cmin = it.get("curvature_min")
                                if raw_cmin not in (None, u"", ""):
                                    try:
                                        _fv_min = float(raw_cmin)
                                        if _fv_min > 0:
                                            cur_sz_ctrl.LocalMinimumSize = Quantity(u"%.3f [mm]" % _fv_min)
                                    except Exception:
                                        pass
                                raw_cang = it.get("curvature_angle")
                                if raw_cang not in (None, u"", ""):
                                    try:
                                        _fv_ang = float(raw_cang)
                                        if 5.0 <= _fv_ang <= 60.0:
                                            cur_sz_ctrl.CurvatureNormalAngle = Quantity(u"%.1f [deg]" % _fv_ang)
                                            curv_tag = u"+曲率(%g°)" % _fv_ang
                                    except Exception:
                                        pass
                    except Exception:
                        errors.append(u"%s 曲率捕捉设置失败: %s" % (name, _tail(traceback.format_exc(), 140)))
                applied.append(u"%s=%gmm%s" % (name, want_sz, curv_tag))
            except Exception:
                errors.append(u"%s 细化设置失败: %s" % (name, _tail(traceback.format_exc(), 200)))

        # 2) 可选流体边界层 NS_INF_<name>
        raw_inf = it.get("inflation_layers")
        want_layers = 0
        if raw_inf not in (None, u"", ""):
            try:
                want_layers = int(float(raw_inf))
            except Exception:
                want_layers = 0

        if want_layers >= 2:
            try:
                if cur_inf_ctrl is None:
                    cur_inf_ctrl = mesh.AddInflation()
                    cur_inf_ctrl.Name = u"NS_INF_" + name
                    mesh_children.append(cur_inf_ctrl)
                # 新建或几何刷新后体 ID 失效（UnderDefined / 空作用域）时，自动绑定到当前活跃体
                _inf_st = _txt(_safe(cur_inf_ctrl, "ObjectState", u""))
                if active_body_ids and ((_inf_st == u"UnderDefined") or (not _ctl_ids(cur_inf_ctrl))):
                    sel = _extapi().SelectionManager.CreateSelectionInfo(_sel_enum())
                    try:
                        from System.Collections.Generic import List as _NetList
                        _nl = _NetList[int]()
                        for _bid in active_body_ids:
                            _nl.Add(int(_bid))
                        sel.Ids = _nl
                    except Exception:
                        sel.Ids = list(active_body_ids)
                    cur_inf_ctrl.Location = sel
                # 确保边界层 BoundaryDefineBy == 1 (Named Selection) 并绑定到对应组
                _io_inf = getattr(cur_inf_ctrl, "InternalObject", None)
                _cur_bd = None
                _cur_bcs = u""
                try:
                    _cur_bd = int(getattr(_io_inf, "BoundaryDefineBy", 0))
                    _cur_bcs = _txt(getattr(_io_inf, "BoundaryComponentSelection", u""))
                except Exception:
                    pass
                _want_cid = _ns_component_id(ns)
                if (_cur_bd != 1) or (_want_cid is not None and unicode(_want_cid) not in _cur_bcs):
                    ok_b, err_b = _scope_ctrl_to_ns(cur_inf_ctrl, ns, boundary_only=True)
                    if not ok_b:
                        errors.append(u"%s 边界层绑定失败: %s" % (name, err_b))
                        continue
                # 设置 Inflation Option（默认 1 = First Layer Thickness；0=TotalThickness, 2=SmoothTransition）
                raw_opt = it.get("inflation_option")
                inf_opt = 1
                if raw_opt not in (None, u"", ""):
                    _os = _txt(raw_opt).strip().lower()
                    if _os in (u"0", u"total", u"totalthickness", u"total thickness"):
                        inf_opt = 0
                    elif _os in (u"1", u"first", u"firstlayer", u"first_layer", u"first layer thickness"):
                        inf_opt = 1
                    elif _os in (u"2", u"smooth", u"smoothtransition", u"smooth transition"):
                        inf_opt = 2
                    elif _os in (u"3", u"firstaspectratio", u"first aspect ratio"):
                        inf_opt = 3
                    elif _os in (u"4", u"lastaspectratio", u"last aspect ratio"):
                        inf_opt = 4
                    else:
                        try:
                            inf_opt = int(float(_os))
                        except Exception:
                            inf_opt = 1
                cur_inf_ctrl.InflationOption = inf_opt

                fh_note = u""
                if inf_opt == 1:
                    # First Layer Thickness：写入首层厚度（mm）
                    raw_fh = it.get("first_layer_mm")
                    fh_val = None
                    if raw_fh not in (None, u"", ""):
                        try:
                            v = float(raw_fh)
                            if v > 0:
                                fh_val = v
                        except Exception:
                            fh_val = None
                    if fh_val is None:
                        _old_fh = _mm_value(_safe(cur_inf_ctrl, "FirstLayerHeight", 0))
                        fh_val = _old_fh if _old_fh > 0 else 0.5
                    cur_inf_ctrl.FirstLayerHeight = Quantity(u"%.4f [mm]" % fh_val)
                    fh_note = u",首层%.4gmm" % fh_val

                cur_inf_ctrl.MaximumLayers = want_layers

                raw_gr = it.get("inflation_growth_rate")
                gr_val = 1.2
                if raw_gr not in (None, u"", ""):
                    try:
                        gv = float(raw_gr)
                        if 1.0 < gv <= 3.0:
                            gr_val = gv
                    except Exception:
                        pass
                try:
                    cur_inf_ctrl.GrowthRate = float(gr_val)
                except Exception:
                    pass

                opt_tag = u"首层厚度" if inf_opt == 1 else (u"平滑过渡" if inf_opt == 2 else u"opt=%d" % inf_opt)
                inflations.append(u"%s=%d层(%s%s,增长%.2g)" % (name, want_layers, opt_tag, fh_note, gr_val))
            except Exception:
                errors.append(u"%s 边界层设置失败: %s" % (name, _tail(traceback.format_exc(), 200)))
        elif want_layers == 0 and cur_inf_ctrl is not None and ("inflation_layers" in it):
            try:
                cur_inf_ctrl.Delete()
                removed.append(u"%s(边界层)" % name)
            except Exception:
                pass

    return {
        "ok": not errors,
        "applied": applied,
        "removed": removed,
        "inflations": inflations,
        "errors": errors,
    }


# 注册到命令表
OPS = {
    "ping": op_ping,
    "list_named_selections": op_list_named_selections,
    "apply_ns_refinement": op_apply_ns_refinement,
    "mesh_messages": op_mesh_messages,
    "probe_controls_all": op_probe_controls_all,
    "probe_msg_fields": op_probe_msg_fields,
    "probe_app_messages": op_probe_app_messages,
    "probe_states": op_probe_states,
    "probe_ctrl_scope": op_probe_ctrl_scope,
    "set_local_defeature": op_set_local_defeature,
    "probe_local_defeature": op_probe_local_defeature,
    "probe_props_list": op_probe_props_list,
    "probe_sizing_reflect": op_probe_sizing_reflect,
    "probe_sizing_defeature": op_probe_sizing_defeature,
    "probe_mesh_methods": op_probe_mesh_methods,
    "probe_body_defeature": op_probe_body_defeature,
    "probe_defeature": op_probe_defeature,
    "fix_body": op_fix_body,
    "probe_fix_props": op_probe_fix_props,
    "probe_save_api": op_probe_save_api,
    "dedupe_names": op_dedupe_names,
    "fix_dup_names": op_fix_dup_names,
    "probe_all_bodies": op_probe_all_bodies,
    "save_project": op_save_project,
    "probe_messages": op_probe_messages,
    "set_units": op_set_units,
    "project_info": op_project_info,
    "status": op_status,
    "scan_categories": op_scan_categories,
    "get_params": op_get_params,
    "set_param": op_set_param,
    "clear_all": op_clear_all,
    "failed_detail": op_failed_detail,
    "set_body_size": op_set_body_size,
    "set_bodies_size": op_set_bodies_size,
    "add_to_control": op_add_to_control,
    "delete_controls": op_delete_controls,
    "quality_scan": op_body_quality_scan,
    "geo_faces": op_geo_faces,
    "diag_states": op_diag_states,
    "method_props": op_method_props,
    "set_src_thin": op_set_src_thin,
    "dir_control": op_dir_control,
    "dir_mesh": op_dir_mesh,
    "ui_props": op_ui_props,
    "src_target": op_src_target,
    "prop_dir": op_prop_dir,
    "set_string_value": op_set_string_value,
    "set_by_label": op_set_by_label,
    "pre_mesh_check": op_pre_mesh_check,
    "dedupe_controls": op_dedupe_controls,
    "validate_controls": op_validate_controls,
    "cat_params_v2": op_cat_params_v2,
    "body_counts": op_body_counts,
    "dir_body": op_dir_body,
    "body_quality": op_body_quality,
    "read_body_quality": op_read_body_quality,
    "quality_for_bodies": op_quality_for_bodies,
    "probe_perbody": op_probe_perbody,
    "probe_perbody2": op_probe_perbody2,
    "quality_metrics": op_quality_metrics,
    "quality_one": op_quality_one,
    "diagnose": op_diagnose,
    "set_methods_thin": op_set_methods_thin,
    "read_plan": op_read_plan,
    "controls_from_plan": op_controls_from_plan,
    "prune_controls": op_prune_controls,
    "ensure_controls": op_ensure_controls,
    "list_bodies": op_list_bodies,
    "list_materials": op_list_materials,
    "set_materials": op_set_materials,
    "add_wb_materials": op_add_wb_materials,
    "read_wb_material_props": op_read_wb_material_props,
    "rename_bodies": op_rename_bodies,
    "group_geometry": op_group_geometry,
    "probe_ungroup": op_probe_ungroup,
    "ungroup_folders": op_ungroup_folders,
    "geom_groups": op_geom_groups,
    "probe_geom_groups": op_probe_geometry_groups,
    "probe_tree": op_probe_tree,
    "apply": op_apply,
    "probe_folder": op_probe_folder,
    "dump_geom_ids": op_dump_geom_ids,
    "mesh": op_mesh,
    "fix_failed": op_fix_failed,
    "quality": op_quality,
    "exec": op_exec,
    "reload_self": None,   # 在下方定义后回填
}


def _stop_timers(lst):
    for t in list(lst or []):
        try:
            t.Stop()
        except Exception:
            pass
        try:
            t.Dispose()
        except Exception:
            pass


def _write_reg_now(ns=None):
    try:
        g = ns if isinstance(ns, dict) else globals()
        _ts = time.strftime("%Y-%m-%d %H:%M:%S")
        _write_json(REG_PATH, {
            "pid": AGENT_PID,
            "version": g.get("AGENT_VERSION", AGENT_VERSION),
            "ts": _ts,
            "busy": False,
        })
        hb = g.get("_hb")
        if isinstance(hb, list) and hb:
            hb[0] = time.time()
    except Exception:
        pass


def op_mesh_error_forensics(payload):
    """深度网格报错取证（只读安全）：
    读取 Mechanical 报错/警告 + MeshData 阶段（纯表面/体网格）+ 逐面网格密度异常
    + 零间隙背靠背重合面检测 + 极窄细条面检测，用于定位具体问题面与坐标。
    """
    import math as _m
    import datetime as _dt

    t0 = time.time()
    payload = payload or {}
    max_bodies = int(payload.get("max_bodies") or 5)
    max_faces_total = int(payload.get("max_faces") or 1500)

    out = {
        "ok": True,
        "agent_version": AGENT_VERSION,
        "messages": [],
        "raw_total": 0,
        "skipped_old": 0,
        "used_all_messages": False,
        "stage": u"unknown",
        "mesh": {},
        "meshdata": {"node_count": 0, "elem_count": 0, "ratio": 0.0, "sample_elem_types": {}},
        "inflation": [],
        "inspected_bodies": [],
        "overlapping_pairs": [],
        "dense_blowup_faces": [],
        "sliver_faces": [],
        "ns_mesh_counts": {},
        "ns_sizes": {},
        "ungrouped_count": 0,
        "elapsed_s": 0.0,
    }

    model = _model()
    mesh = _mesh()
    ext = _extapi()

    # ---- 1) 读全部 Mechanical 消息（优先本次，若为空则回退读全部当前消息）----
    since = 0.0
    if not payload.get("include_all_messages"):
        try:
            st = _stamp_read()
            since = float(st.get("mesh_start_ts") or 0.0)
        except Exception:
            since = 0.0
    all_msgs = []
    recent_msgs = []
    try:
        raw_msgs = list(ext.Application.Messages)
    except Exception:
        raw_msgs = []
    out["raw_total"] = len(raw_msgs)

    for m in raw_msgs:
        try:
            text = _txt(_safe(m, "DisplayString", u""))
            sev = _txt(_safe(m, "Severity", u""))
            ts = _txt(_safe(m, "TimeStamp", u""))
        except Exception:
            continue
        sname = u""
        try:
            s_obj = _safe(m, "Source")
            if s_obj is not None:
                sname = _txt(_safe(s_obj, "Name", u""))
        except Exception:
            pass
        item = {"text": text[:400], "severity": sev, "source": sname, "time": ts}
        all_msgs.append(item)
        keep_recent = True
        if since > 0.0 and ts:
            try:
                _t = _dt.datetime.strptime(ts.strip(), "%Y/%m/%d %H:%M:%S")
                if time.mktime(_t.timetuple()) < since - 5.0:
                    keep_recent = False
            except Exception:
                pass
        if keep_recent:
            recent_msgs.append(item)

    if recent_msgs:
        out["messages"] = recent_msgs[-60:]
        out["skipped_old"] = max(0, len(all_msgs) - len(recent_msgs))
    else:
        out["messages"] = all_msgs[-60:]
        out["used_all_messages"] = True

    # ---- 2) 读全局 Mesh 设置与膨胀层控制项（仅安全直读属性）----
    for k in [
        "PhysicsPreference", "ElementOrder", "UseAdaptiveSizing",
        "ElementSize", "MinimumSize", "MaximumSize", "DefeatureTolerance",
        "CaptureCurvature", "CurvatureNormalAngle",
        "CaptureProximity", "ProximityMinimumSize", "GrowthRate",
        "Elements", "Nodes", "ObjectState"
    ]:
        v = _safe(mesh, k, None)
        if v is not None:
            out["mesh"][k] = _txt(v)

    ns_sizes = {}
    for c in (_safe(mesh, "Children", []) or []):
        cat = _txt(_safe(c, "DataModelObjectCategory", u""))
        nm = _txt(_safe(c, "Name", u""))
        if u"Inflation" in cat or nm.startswith(u"NS_INF_"):
            info = {"name": nm, "cat": cat}
            for k in ["InflationOption", "MaximumLayers", "TransitionRatio",
                      "GrowthRate", "FirstLayerHeight", "Suppressed", "ObjectState"]:
                v = _safe(c, k, None)
                if v is not None:
                    info[k] = _txt(v)
            bloc = _safe(c, "BoundaryLocation", None)
            info["boundary_name"] = _txt(_safe(bloc, "Name", u"")) if bloc is not None else u""
            out["inflation"].append(info)
        elif nm.startswith(u"NS_SIZE_"):
            sz_mm = _mm_value(_safe(c, "ElementSize", 0))
            if sz_mm > 0:
                ns_sizes[nm[8:]] = round(sz_mm, 3)
    out["ns_sizes"] = ns_sizes

    # ---- 3) 读 MeshData（判断停在纯表面网格还是体网格）----
    md = None
    try:
        md = ext.DataModel.MeshDataByName("Global")
    except Exception:
        md = None

    total_elems = 0
    total_nodes = 0
    etypes = {}
    if md is not None:
        try:
            total_nodes = int(md.NodeCount)
            total_elems = int(md.ElementCount)
        except Exception:
            total_nodes, total_elems = _counts()
        try:
            ecnt = 0
            for eid in md.ElementIds:
                el = md.ElementById(eid)
                et = _txt(_safe(el, "Type", u""))
                etypes[et] = etypes.get(et, 0) + 1
                ecnt += 1
                if ecnt >= 2000:
                    break
        except Exception:
            pass
    else:
        total_elems, total_nodes = _counts()

    ratio = round(float(total_elems) / float(total_nodes), 3) if total_nodes > 0 else 0.0
    out["meshdata"] = {
        "node_count": total_nodes,
        "elem_count": total_elems,
        "ratio": ratio,
        "sample_elem_types": etypes,
    }

    has_vol_el = False
    has_surf_el = False
    for ek in etypes.keys():
        kl = ek.lower()
        if ("tet" in kl) or ("hex" in kl) or ("wed" in kl) or ("pyr" in kl):
            has_vol_el = True
        elif ("tri" in kl) or ("quad" in kl):
            has_surf_el = True
    has_err_msg = any(u"error" in (m.get("severity") or u"").lower() for m in out["messages"])
    if total_elems <= 0:
        out["stage"] = u"empty"
    elif has_surf_el and (not has_vol_el):
        out["stage"] = u"surface_only"
    elif has_err_msg:
        out["stage"] = u"volume_partial"
    else:
        out["stage"] = u"volume_ok"

    # ---- 4) Named Selections 反向索引（实体 ID -> 分组名列表）----
    id_to_ns = {}
    try:
        nss = list(model.NamedSelections.Children)
    except Exception:
        nss = []
    for ns in nss:
        nm = _txt(_safe(ns, "Name", u""))
        if nm.startswith(u"ERR_DIAG_"):
            continue
        loc = _safe(ns, "Location", None)
        if loc is not None:
            try:
                for eid in loc.Ids:
                    id_to_ns.setdefault(int(eid), []).append(nm)
            except Exception:
                pass

    # ---- 5) 挑选需要取证的体（报错/失败体优先，单流体域/小模型直接全查）----
    geo_unit = u""
    try:
        geo_unit = _txt(_safe(ext.DataModel.GeoData, "Unit", u""))
    except Exception:
        geo_unit = u""
    to_mm = 1.0 if (u"mm" in geo_unit.lower() or u"millimeter" in geo_unit.lower()) else 1000.0

    err_sources = set()
    for m in out["messages"]:
        if (u"error" in (m.get("severity") or u"").lower()) or (u"warning" in (m.get("severity") or u"").lower()):
            sn = m.get("source") or u""
            if sn and sn != u"Mesh":
                err_sources.add(sn)

    all_bodies = [b for b in _bodies() if not _safe(b, "Suppressed", False)]
    prioritized = []
    others = []
    for b in all_bodies:
        bn = _txt(_safe(b, "Name", u""))
        bst = _txt(_safe(b, "ObjectState", u""))
        if (bn in err_sources) or (bst != u"Meshed"):
            prioritized.append(b)
        else:
            others.append(b)
    targets = prioritized[:max_bodies]
    if not targets:
        targets = all_bodies[:min(3, max_bodies)]

    global_min_mm = _mm_value(_safe(mesh, "MinimumSize", 0))
    if global_min_mm <= 0:
        global_min_mm = _mm_value(_safe(mesh, "ElementSize", 0)) * 0.2
    if global_min_mm <= 0:
        global_min_mm = 2.0

    overlapping_pairs = []
    dense_blowup_faces = []
    sliver_faces = []
    ns_mesh_counts = {}
    ungrouped_count = 0
    total_faces_checked = 0

    for b in targets:
        if total_faces_checked >= max_faces_total:
            break
        bname = _txt(_safe(b, "Name", u""))
        try:
            gb = b.GetGeoBody()
            gfaces = list(gb.Faces) if gb is not None else []
        except Exception:
            gfaces = []

        binfo = {
            "name": bname,
            "state": _txt(_safe(b, "ObjectState", u"")),
            "faces": len(gfaces),
            "lx_mm": round(_mm_value(_safe(b, "LengthX", 0)), 1),
            "ly_mm": round(_mm_value(_safe(b, "LengthY", 0)), 1),
            "lz_mm": round(_mm_value(_safe(b, "LengthZ", 0)), 1),
        }
        out["inspected_bodies"].append(binfo)

        fdatas = []
        for f in gfaces:
            if total_faces_checked >= max_faces_total:
                break
            total_faces_checked += 1
            fid = int(f.Id)
            try:
                area_mm2 = float(f.Area) * (to_mm * to_mm)
            except Exception:
                area_mm2 = 0.0
            stype = _txt(_safe(f, "SurfaceType", u""))
            edges = []
            elens = []
            try:
                edges = list(f.Edges)
                for e in edges:
                    try:
                        elens.append(float(e.Length) * to_mm)
                    except Exception:
                        pass
            except Exception:
                pass
            perim = sum(elens)
            min_e = min(elens) if elens else 0.0
            max_e = max(elens) if elens else 0.0
            approx_w = (2.0 * area_mm2 / perim) if perim > 1e-9 else 0.0

            cent = None
            try:
                cc = f.Centroid
                cent = [float(cc[0]) * to_mm, float(cc[1]) * to_mm, float(cc[2]) * to_mm]
            except Exception:
                cent = None
            if cent is None:
                # 零面积退化面无质心：回退取相邻面质心或边端点坐标
                try:
                    for e in edges:
                        for af in list(e.Faces):
                            if int(af.Id) != fid:
                                try:
                                    ac = af.Centroid
                                    cent = [float(ac[0]) * to_mm, float(ac[1]) * to_mm, float(ac[2]) * to_mm]
                                    break
                                except Exception:
                                    pass
                        if cent is not None:
                            break
                except Exception:
                    pass
            if cent is None:
                try:
                    for e in edges:
                        v0 = _safe(e, "StartVertex", None)
                        if v0 is not None:
                            cent = [float(v0.X) * to_mm, float(v0.Y) * to_mm, float(v0.Z) * to_mm]
                            break
                except Exception:
                    pass
            norm = None
            try:
                nn = f.NormalAtParam(0.5, 0.5)
                norm = [float(nn[0]), float(nn[1]), float(nn[2])]
            except Exception:
                norm = None

            ns_tags = id_to_ns.get(fid) or [u"<未分组>"]
            if ns_tags == [u"<未分组>"]:
                ungrouped_count += 1

            ec = 0
            if md is not None:
                try:
                    reg = md.MeshRegionById(fid)
                    ec = int(reg.ElementCount) if reg is not None else 0
                except Exception:
                    ec = 0

            if ec > 0:
                nkey = u",".join(ns_tags)
                ns_mesh_counts[nkey] = ns_mesh_counts.get(nkey, 0) + ec

            avg_sz = None
            if ec > 0 and area_mm2 > 1e-6:
                avg_sz = round(_m.sqrt(4.0 * area_mm2 / (_m.sqrt(3.0) * ec)), 4)

            adj = []
            try:
                seen_adj = set()
                for e in edges:
                    for af in list(e.Faces):
                        afid = int(af.Id)
                        if afid != fid and afid not in seen_adj:
                            seen_adj.add(afid)
                            adj.append({
                                "fid": afid,
                                "ns": id_to_ns.get(afid) or [u"<未分组>"],
                                "stype": _txt(_safe(af, "SurfaceType", u"")),
                            })
                            if len(adj) >= 4:
                                break
                    if len(adj) >= 4:
                        break
            except Exception:
                pass

            fd = {
                "id": fid,
                "body": bname,
                "ns": ns_tags,
                "stype": stype,
                "area_mm2": round(area_mm2, 4),
                "perim_mm": round(perim, 2),
                "n_edges": len(edges),
                "min_edge_mm": round(min_e, 3),
                "max_edge_mm": round(max_e, 3),
                "approx_width_mm": round(approx_w, 5),
                "centroid_mm": [round(x, 3) for x in cent] if cent else None,
                "_c_raw": cent,
                "normal": [round(x, 4) for x in norm] if norm else None,
                "_n_raw": norm,
                "elem_count": ec,
                "avg_elem_size_mm": avg_sz,
                "adj": adj,
            }
            fdatas.append(fd)

            # 检测器 C：零面积 / 极窄细条面
            if (area_mm2 < 1.0) or (approx_w < 0.2 and perim > 5.0):
                est_d = round(max_e / _m.pi, 1) if (len(edges) == 2 and max_e > 1.0) else None
                sliver_faces.append({
                    "id": fid,
                    "body": bname,
                    "ns": ns_tags,
                    "stype": stype,
                    "area_mm2": round(area_mm2, 4),
                    "perim_mm": round(perim, 2),
                    "max_edge_mm": round(max_e, 2),
                    "est_dia_mm": est_d,
                    "approx_width_mm": round(approx_w, 5),
                    "centroid_mm": [round(x, 2) for x in cent] if cent else None,
                    "elem_count": ec,
                    "defeatured": (ec == 0 and total_elems > 0),
                    "adj": adj,
                })

            # 检测器 B：异常密分/网格失控面
            target_sz = None
            for nt in ns_tags:
                if nt in ns_sizes:
                    target_sz = ns_sizes[nt]
                    break
            blowup_thresh = min(2.0, global_min_mm * 0.7)
            if target_sz and target_sz * 0.22 > blowup_thresh:
                blowup_thresh = min(2.2, target_sz * 0.22)
            if ec >= 500 and avg_sz is not None and (
                (avg_sz < blowup_thresh) or (ec >= 5000 and avg_sz < 3.0)
            ):
                share = round(100.0 * ec / float(total_elems), 2) if total_elems > 0 else 0.0
                dense_blowup_faces.append({
                    "id": fid,
                    "body": bname,
                    "ns": ns_tags,
                    "stype": stype,
                    "area_mm2": round(area_mm2, 2),
                    "approx_width_mm": round(approx_w, 3),
                    "centroid_mm": [round(x, 2) for x in cent] if cent else None,
                    "normal": [round(x, 3) for x in norm] if norm else None,
                    "elem_count": ec,
                    "elem_share_pct": share,
                    "avg_elem_size_mm": avg_sz,
                    "target_size_mm": target_sz,
                    "adj": adj,
                })

        # 检测器 A：零间隙 / 背靠背重合平面配对（在当前体的平面里做快速扫描）
        planes = [x for x in fdatas if (x["stype"] == u"GeoSurfacePlane") and (x["area_mm2"] >= 1.0) and (x["_c_raw"] is not None) and (x["_n_raw"] is not None)]
        np_len = len(planes)
        for i in range(np_len):
            p1 = planes[i]
            c1 = p1["_c_raw"]
            n1 = p1["_n_raw"]
            a1 = p1["area_mm2"]
            for j in range(i + 1, np_len):
                p2 = planes[j]
                c2 = p2["_c_raw"]
                # 快速包围盒过滤
                dx = c1[0] - c2[0]
                if abs(dx) > 5.0:
                    continue
                dy = c1[1] - c2[1]
                if abs(dy) > 5.0:
                    continue
                dz = c1[2] - c2[2]
                if abs(dz) > 5.0:
                    continue
                n2 = p2["_n_raw"]
                dot = n1[0] * n2[0] + n1[1] * n2[1] + n1[2] * n2[2]
                # 只报背靠背法向相反（dot < -0.98）的重合壁面，排除同向共面的正常同心环
                if dot > -0.98:
                    continue
                normal_gap = abs(dx * n1[0] + dy * n1[1] + dz * n1[2])
                if normal_gap > 0.5:
                    continue
                a2 = p2["area_mm2"]
                aratio = (a1 / a2) if a2 > 0 else 99.0
                if aratio < 0.65 or aratio > 1.55:
                    continue
                cdist = _m.sqrt(dx * dx + dy * dy + dz * dz)
                comb_ec = int(p1["elem_count"]) + int(p2["elem_count"])
                share = round(100.0 * comb_ec / float(total_elems), 2) if total_elems > 0 else 0.0
                d_in = round(p1["min_edge_mm"] / _m.pi, 1) if (p1["n_edges"] == 2 and p1["min_edge_mm"] > 1.0) else None
                d_out = round(p1["max_edge_mm"] / _m.pi, 1) if (p1["n_edges"] == 2 and p1["max_edge_mm"] > 1.0) else None
                overlapping_pairs.append({
                    "body": bname,
                    "f1": p1["id"],
                    "f2": p2["id"],
                    "ns1": p1["ns"],
                    "ns2": p2["ns"],
                    "stype": p1["stype"],
                    "area1_mm2": round(a1, 2),
                    "area2_mm2": round(a2, 2),
                    "approx_width_mm": round(p1["approx_width_mm"], 2),
                    "min_edge_mm": round(p1["min_edge_mm"], 2),
                    "max_edge_mm": round(p1["max_edge_mm"], 2),
                    "est_dia_in_mm": d_in,
                    "est_dia_out_mm": d_out,
                    "centroid_mm": [round(x, 2) for x in c1],
                    "n1": [round(x, 3) for x in n1],
                    "n2": [round(x, 3) for x in n2],
                    "anti_parallel": (dot < -0.98),
                    "normal_gap_mm": round(normal_gap, 5),
                    "centroid_dist_mm": round(cdist, 5),
                    "ec1": p1["elem_count"],
                    "ec2": p2["elem_count"],
                    "avg_sz1_mm": p1["avg_elem_size_mm"],
                    "avg_sz2_mm": p2["avg_elem_size_mm"],
                    "combined_elems": comb_ec,
                    "elem_share_pct": share,
                    "adj1": p1["adj"],
                    "adj2": p2["adj"],
                })

    overlapping_pairs.sort(key=lambda x: (-x["combined_elems"], x["normal_gap_mm"]))
    dense_blowup_faces.sort(key=lambda x: -x["elem_count"])
    sliver_faces.sort(key=lambda x: (x["area_mm2"], x["approx_width_mm"]))

    out["overlapping_pairs"] = overlapping_pairs[:15]
    out["dense_blowup_faces"] = dense_blowup_faces[:15]
    out["sliver_faces"] = sliver_faces[:20]
    out["ns_mesh_counts"] = ns_mesh_counts
    out["ungrouped_count"] = ungrouped_count
    out["elapsed_s"] = round(time.time() - t0, 2)
    return out


def op_highlight_faces(payload):
    """在 Mechanical 中创建/更新临时 Named Selection 并高亮选中指定问题面"""
    payload = payload or {}
    raw_ids = payload.get("face_ids") or []
    ns_name = _txt(payload.get("name") or u"ERR_DIAG_FACES").strip() or u"ERR_DIAG_FACES"
    clean_ids = []
    seen = set()
    ext = _extapi()
    gdata = _safe(ext.DataModel, "GeoData", None)
    for x in raw_ids:
        try:
            fid = int(x)
        except Exception:
            continue
        if fid in seen:
            continue
        if gdata is not None:
            try:
                if gdata.GeoEntityById(fid) is None:
                    continue
            except Exception:
                continue
        seen.add(fid)
        clean_ids.append(fid)

    if not clean_ids:
        return {"ok": False, "error": u"没有在当前几何中找到可高亮的有效面 ID"}

    model = _model()
    nss = model.NamedSelections
    target_ns = None
    for ch in (list(_safe(nss, "Children", []) or [])):
        if _txt(_safe(ch, "Name", u"")) == ns_name:
            target_ns = ch
            break
    created = False
    if target_ns is None:
        target_ns = nss.AddNamedSelection()
        target_ns.Name = ns_name
        created = True

    sel = ext.SelectionManager.CreateSelectionInfo(_sel_enum())
    try:
        from System.Collections.Generic import List as _NetList
        nl = _NetList[int]()
        for fid in clean_ids:
            nl.Add(fid)
        sel.Ids = nl
    except Exception:
        sel.Ids = clean_ids
    target_ns.Location = sel
    try:
        target_ns.Activate()
    except Exception:
        pass
    try:
        ext.SelectionManager.NewSelection(sel)
    except Exception:
        pass
    return {"ok": True, "name": ns_name, "created": created, "count": len(clean_ids), "face_ids": clean_ids}


def _rebind_broken_controls():
    """几何刷新（UpdateGeometryFromSource）后，自动重绑丢失体 ID / 变为问号(UnderDefined) 的 Mesh 控制项"""
    model = _model()
    mesh = _mesh()
    ext = _extapi()

    active_bodies = [b for b in _bodies() if not _safe(b, "Suppressed", False)]
    active_body_ids = []
    body_by_name = {}
    for b in active_bodies:
        try:
            gid = int(b.GetGeoBody().Id)
            active_body_ids.append(gid)
            body_by_name[_txt(_safe(b, "Name", u""))] = gid
        except Exception:
            pass

    # 收集 Geometry 文件夹 -> 体 ID 列表（供多体模型按类别名匹配）
    folder_bodies = {}
    try:
        for ch in list(_safe(model.Geometry, "Children", []) or []):
            cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
            if u"roupingFolder" in cat:
                fnm = _txt(_safe(ch, "Name", u""))
                fids = []
                for sub in list(_safe(ch, "Children", []) or []):
                    try:
                        if not _safe(sub, "Suppressed", False):
                            fids.append(int(sub.GetGeoBody().Id))
                    except Exception:
                        pass
                if fids:
                    folder_bodies[fnm] = fids
    except Exception:
        pass

    # 收集 Named Selections（name -> obj）
    ns_by_name = {}
    try:
        for ns in list(_safe(model.NamedSelections, "Children", []) or []):
            nm = _txt(_safe(ns, "Name", u""))
            if nm:
                ns_by_name[nm] = ns
    except Exception:
        pass

    def _set_body_loc(ctrl, bids):
        sel = ext.SelectionManager.CreateSelectionInfo(_sel_enum())
        try:
            from System.Collections.Generic import List as _NetList
            nl = _NetList[int]()
            for x in bids:
                nl.Add(int(x))
            sel.Ids = nl
        except Exception:
            sel.Ids = [int(x) for x in bids]
        ctrl.Location = sel

    def _strip_prefix(name):
        for pfx in (u"SIZE_", u"METH_", u"FIX_", u"INF_"):
            if name.startswith(pfx):
                return name[len(pfx):]
        return name

    rebound = []
    errors = []
    for c in list(_safe(mesh, "Children", []) or []):
        if _safe(c, "Suppressed", False):
            continue
        nm = _txt(_safe(c, "Name", u""))
        cat = _txt(_safe(c, "DataModelObjectCategory", u""))
        st = _txt(_safe(c, "ObjectState", u""))
        cur_ids = _ctl_ids(c)
        loc_broken = (st == u"UnderDefined") or (len(cur_ids) == 0)

        # 1) Inflation 控制项（如 NS_INF_fluid_outer_wall）：体 Location + 边界 BoundaryLocation
        if (u"Inflation" in cat) or nm.startswith(u"NS_INF_"):
            did = False
            try:
                if loc_broken and active_body_ids:
                    # 若能从对应 NamedSelection 的面反查所属体则精准绑定，否则绑定全部活跃体
                    target_bids = []
                    if nm.startswith(u"NS_INF_"):
                        ns_obj = ns_by_name.get(nm[7:])
                        if ns_obj is not None:
                            gdata = _safe(ext.DataModel, "GeoData", None)
                            nloc = _safe(ns_obj, "Location", None)
                            if gdata is not None and nloc is not None:
                                seen_b = set()
                                try:
                                    for fid in list(nloc.Ids)[:20]:
                                        ent = gdata.GeoEntityById(int(fid))
                                        gb = _safe(ent, "Body", None)
                                        if gb is not None:
                                            bid = int(gb.Id)
                                            if bid not in seen_b:
                                                seen_b.add(bid)
                                                target_bids.append(bid)
                                except Exception:
                                    pass
                    if not target_bids:
                        target_bids = list(active_body_ids)
                    _set_body_loc(c, target_bids)
                    did = True
                if nm.startswith(u"NS_INF_"):
                    ns_obj = ns_by_name.get(nm[7:])
                    if ns_obj is not None:
                        _io = _safe(c, "InternalObject", None)
                        _bd = _safe(_io, "BoundaryDefineBy", 0)
                        _bcs = _txt(_safe(_io, "BoundaryComponentSelection", u""))
                        _cid = _ns_component_id(ns_obj)
                        if (int(_bd or 0) != 1) or (_cid is not None and unicode(_cid) not in _bcs) or (_txt(_safe(c, "ObjectState", u"")) == u"UnderDefined"):
                            _scope_ctrl_to_ns(c, ns_obj, boundary_only=True)
                            did = True
                if did:
                    rebound.append({
                        "name": nm, "cat": cat, "old_state": st,
                        "new_state": _txt(_safe(c, "ObjectState", u"")),
                        "scope": len(_ctl_ids(c)),
                    })
            except Exception as e:
                errors.append(u"%s: %s" % (nm, _txt(e)[:120]))
            continue

        # 2) NS_SIZE_<name> 局部细化控制项：按 Named Selection 重绑
        if nm.startswith(u"NS_SIZE_"):
            if loc_broken:
                ns_obj = ns_by_name.get(nm[8:])
                if ns_obj is not None:
                    try:
                        _scope_ctrl_to_ns(c, ns_obj, boundary_only=False)
                        rebound.append({
                            "name": nm, "cat": cat, "old_state": st,
                            "new_state": _txt(_safe(c, "ObjectState", u"")),
                            "scope": len(_ctl_ids(c)),
                        })
                    except Exception as e:
                        errors.append(u"%s: %s" % (nm, _txt(e)[:120]))
            continue

        # 3) 体级 Sizing / MeshMethod 控制项（如「流体域」/ SIZE_* / FIX_*）
        if loc_broken and ((u"Sizing" in cat) or (u"Method" in cat)) and active_body_ids:
            target_bids = []
            if len(active_body_ids) == 1:
                target_bids = [active_body_ids[0]]
            else:
                bare = _strip_prefix(nm)
                if nm in folder_bodies:
                    target_bids = folder_bodies[nm]
                elif bare in folder_bodies:
                    target_bids = folder_bodies[bare]
                elif nm in body_by_name:
                    target_bids = [body_by_name[nm]]
                elif bare in body_by_name:
                    target_bids = [body_by_name[bare]]
            if target_bids:
                try:
                    _set_body_loc(c, target_bids)
                    rebound.append({
                        "name": nm, "cat": cat, "old_state": st,
                        "new_state": _txt(_safe(c, "ObjectState", u"")),
                        "scope": len(_ctl_ids(c)),
                    })
                except Exception as e:
                    errors.append(u"%s: %s" % (nm, _txt(e)[:120]))

    return rebound, errors


def op_rebind_controls(payload):
    """手动/自动重绑因刷新几何而丢失作用域（问号 UnderDefined）的控制项"""
    rebound, errors = _rebind_broken_controls()
    return {"ok": not errors, "rebound": rebound, "count": len(rebound), "errors": errors}


def op_refresh_geometry(payload):
    """从源 CAD / SpaceClaim 刷新更新几何模型（Update Geometry from Source）"""
    t0 = time.time()
    model = _model()

    def _snap():
        bs = [b for b in _bodies() if not _safe(b, "Suppressed", False)]
        fc = 0
        for b in bs:
            try:
                gb = b.GetGeoBody()
                if gb is not None:
                    fc += len(list(gb.Faces))
            except Exception:
                pass
        try:
            nsc = len(list(model.NamedSelections.Children))
        except Exception:
            nsc = 0
        return len(bs), fc, nsc

    b0, f0, ns0 = _snap()
    _progress(u"refresh_geometry", u"正在从源 CAD / SpaceClaim 更新几何模型…")

    method_used = u""
    errs = []
    ok = False
    # 优先 Geometry.UpdateGeometryFromSource()，失败时回退 Model.UpdateGeometryFromSource()
    try:
        geom = _safe(model, "Geometry", None)
        if geom is not None and hasattr(geom, "UpdateGeometryFromSource"):
            geom.UpdateGeometryFromSource()
            method_used = u"Geometry.UpdateGeometryFromSource"
            ok = True
    except Exception as e1:
        errs.append(u"Geometry.UpdateGeometryFromSource: %s" % _txt(e1)[:200])

    if not ok:
        try:
            if hasattr(model, "UpdateGeometryFromSource"):
                model.UpdateGeometryFromSource()
                method_used = u"Model.UpdateGeometryFromSource"
                ok = True
        except Exception as e2:
            errs.append(u"Model.UpdateGeometryFromSource: %s" % _txt(e2)[:200])

    if not ok:
        return {"ok": False, "error": u"更新模型失败：" + (u" | ".join(errs) or u"未找到 UpdateGeometryFromSource 接口")}

    # Workbench 刷新几何后有时会重置单位，立即切回 mm 单位制
    unit_msg = u""
    try:
        _ok_u, _msg_u, _ = _set_units_mm()
        unit_msg = _msg_u
    except Exception:
        pass

    # 自动重绑因重新抽取/替换实体而变成问号（UnderDefined）的体级控制项与边界层
    rebound = []
    rebind_errs = []
    try:
        rebound, rebind_errs = _rebind_broken_controls()
    except Exception as e_rb:
        rebind_errs.append(_txt(e_rb)[:160])

    b1, f1, ns1 = _snap()
    cur_unit = u""
    try:
        cur_unit = _txt(_safe(_extapi().Application, "ActiveUnitSystem", u""))
    except Exception:
        pass

    return {
        "ok": True,
        "method": method_used,
        "seconds": round(time.time() - t0, 2),
        "bodies_before": b0,
        "bodies_after": b1,
        "faces_before": f0,
        "faces_after": f1,
        "ns_before": ns0,
        "ns_after": ns1,
        "unit_system": cur_unit,
        "unit_note": unit_msg,
        "rebound": rebound,
        "rebind_errors": rebind_errs,
    }


def op_reload_self(payload):
    """在 Mechanical UI 线程中原地热重载最新版 bridge_agent.py（无需重启 Mechanical）"""
    try:
        if not os.path.isfile(_AGENT_FILE):
            return {"ok": False, "error": u"找不到代理文件: %s" % _AGENT_FILE}
        ns = globals()
        try:
            ns["_AGENT_MTIME"] = os.path.getmtime(_AGENT_FILE)
        except Exception:
            pass
        _exec_py_file(_AGENT_FILE, ns)
        _write_reg_now(ns)
        return {"ok": True, "version": ns.get("AGENT_VERSION", AGENT_VERSION)}
    except Exception:
        return {"ok": False, "error": _tail(traceback.format_exc(), 1200)}


def _global_bb_mm(geo_obj):
    """用全局世界坐标计算精确包围盒 [x0,y0,z0,x1,y1,z1] (mm)：
       优先使用 GeoFace/GeoEdge 自带的全局离散点 Points（兼容直线/圆弧/封闭圆柱面/实例化零件，绝不做立方体膨胀）；
       GeoBody 无 Points 时退回全局 Vertices。
    """
    try:
        pts = getattr(geo_obj, "Points", None)
        if pts is not None:
            plen = len(pts)
            if plen >= 3:
                x0 = x1 = float(pts[0])
                y0 = y1 = float(pts[1])
                z0 = z1 = float(pts[2])
                step = 3 if plen <= 900 else max(3, ((plen // 3) // 300) * 3)
                for k in range(step, plen - 2, step):
                    vx, vy, vz = float(pts[k]), float(pts[k + 1]), float(pts[k + 2])
                    if vx < x0: x0 = vx
                    elif vx > x1: x1 = vx
                    if vy < y0: y0 = vy
                    elif vy > y1: y1 = vy
                    if vz < z0: z0 = vz
                    elif vz > z1: z1 = vz
                # 确保末尾点纳入
                vx, vy, vz = float(pts[plen - 3]), float(pts[plen - 2]), float(pts[plen - 1])
                if vx < x0: x0 = vx
                elif vx > x1: x1 = vx
                if vy < y0: y0 = vy
                elif vy > y1: y1 = vy
                if vz < z0: z0 = vz
                elif vz > z1: z1 = vz
                return [x0 * 1000.0, y0 * 1000.0, z0 * 1000.0, x1 * 1000.0, y1 * 1000.0, z1 * 1000.0]
    except Exception:
        pass
    try:
        vs = getattr(geo_obj, "Vertices", None)
        if vs is not None and vs.Count > 0:
            v0 = vs[0]
            x0 = x1 = float(v0.X)
            y0 = y1 = float(v0.Y)
            z0 = z1 = float(v0.Z)
            vcnt = vs.Count
            step = 1 if vcnt <= 250 else max(1, vcnt // 250)
            for i in range(step, vcnt, step):
                v = vs[i]
                vx, vy, vz = float(v.X), float(v.Y), float(v.Z)
                if vx < x0: x0 = vx
                elif vx > x1: x1 = vx
                if vy < y0: y0 = vy
                elif vy > y1: y1 = vy
                if vz < z0: z0 = vz
                elif vz > z1: z1 = vz
            return [x0 * 1000.0, y0 * 1000.0, z0 * 1000.0, x1 * 1000.0, y1 * 1000.0, z1 * 1000.0]
    except Exception:
        pass
    try:
        c = geo_obj.Centroid
        cx, cy, cz = float(c[0]) * 1000.0, float(c[1]) * 1000.0, float(c[2]) * 1000.0
        return [cx, cy, cz, cx, cy, cz]
    except Exception:
        return None


def _pt_tri_dist_sq(p, a, b, c):
    """精确计算 3D 点 p 到三角形 (a, b, c) 的最短距离平方（Ericson Real-Time Collision Detection 算法）"""
    abx = b[0] - a[0]; aby = b[1] - a[1]; abz = b[2] - a[2]
    acx = c[0] - a[0]; acy = c[1] - a[1]; acz = c[2] - a[2]
    apx = p[0] - a[0]; apy = p[1] - a[1]; apz = p[2] - a[2]
    d1 = abx * apx + aby * apy + abz * apz
    d2 = acx * apx + acy * apy + acz * apz
    if d1 <= 0.0 and d2 <= 0.0:
        return apx * apx + apy * apy + apz * apz
    bpx = p[0] - b[0]; bpy = p[1] - b[1]; bpz = p[2] - b[2]
    d3 = abx * bpx + aby * bpy + abz * bpz
    d4 = acx * bpx + acy * bpy + acz * bpz
    if d3 >= 0.0 and d4 <= d3:
        return bpx * bpx + bpy * bpy + bpz * bpz
    vc = d1 * d4 - d3 * d2
    if vc <= 0.0 and d1 >= 0.0 and d3 <= 0.0:
        v = d1 / (d1 - d3) if (d1 - d3) != 0.0 else 0.0
        dx = apx - v * abx; dy = apy - v * aby; dz = apz - v * abz
        return dx * dx + dy * dy + dz * dz
    cpx = p[0] - c[0]; cpy = p[1] - c[1]; cpz = p[2] - c[2]
    d5 = abx * cpx + aby * cpy + abz * cpz
    d6 = acx * cpx + acy * cpy + acz * cpz
    if d6 >= 0.0 and d5 <= d6:
        return cpx * cpx + cpy * cpy + cpz * cpz
    vb = d5 * d2 - d1 * d6
    if vb <= 0.0 and d2 >= 0.0 and d6 <= 0.0:
        w = d2 / (d2 - d6) if (d2 - d6) != 0.0 else 0.0
        dx = apx - w * acx; dy = apy - w * acy; dz = apz - w * acz
        return dx * dx + dy * dy + dz * dz
    va = d3 * d6 - d5 * d4
    if va <= 0.0 and (d4 - d3) >= 0.0 and (d5 - d6) >= 0.0:
        den = (d4 - d3) + (d5 - d6)
        w = (d4 - d3) / den if den != 0.0 else 0.0
        dx = bpx - w * (c[0] - b[0]); dy = bpy - w * (c[1] - b[1]); dz = bpz - w * (c[2] - b[2])
        return dx * dx + dy * dy + dz * dz
    den = va + vb + vc
    if den == 0.0:
        return apx * apx + apy * apy + apz * apz
    inv = 1.0 / den
    v = vb * inv; w = vc * inv
    dx = apx - abx * v - acx * w
    dy = apy - aby * v - acy * w
    dz = apz - abz * v - acz * w
    return dx * dx + dy * dy + dz * dz


def _extract_face_tris_mm(face_obj):
    """提取 GeoFace 的全局 3D 三角面片列表（mm），供精确点到面最短距离计算"""
    tris = []
    try:
        pts = face_obj.Points
        inds = face_obj.Indices
        if pts is None or inds is None:
            return tris
        plen = len(pts)
        n_v = plen // 3
        if n_v < 3:
            return tris
        vlist = [(float(pts[k]) * 1000.0, float(pts[k + 1]) * 1000.0, float(pts[k + 2]) * 1000.0) for k in range(0, plen, 3)]
        ilen = len(inds)
        p = 0
        while p < ilen:
            nv = int(inds[p])
            p += 1
            if nv < 3 or (p + nv) > ilen:
                break
            i0 = int(inds[p])
            for m in range(1, nv - 1):
                i1 = int(inds[p + m])
                i2 = int(inds[p + m + 1])
                if i0 < n_v and i1 < n_v and i2 < n_v:
                    tris.append((vlist[i0], vlist[i1], vlist[i2]))
            p += nv
    except Exception:
        pass
    return tris


def _edge_sample_pts_mm(edge_obj):
    """在 GeoEdge 上均匀采样 5 个全局 3D 点（起/25%/中/75%/终，mm）"""
    try:
        pts = edge_obj.Points
        if pts is not None and len(pts) >= 6:
            n = len(pts) // 3
            raw = [(float(pts[k]) * 1000.0, float(pts[k + 1]) * 1000.0, float(pts[k + 2]) * 1000.0) for k in range(0, len(pts), 3)]
            if n == 2:
                a, b = raw[0], raw[1]
                return [
                    a,
                    (0.75 * a[0] + 0.25 * b[0], 0.75 * a[1] + 0.25 * b[1], 0.75 * a[2] + 0.25 * b[2]),
                    (0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1]), 0.5 * (a[2] + b[2])),
                    (0.25 * a[0] + 0.75 * b[0], 0.25 * a[1] + 0.75 * b[1], 0.25 * a[2] + 0.75 * b[2]),
                    b,
                ]
            idxs = [0, n // 4, n // 2, (3 * n) // 4, n - 1]
            return [raw[i] for i in idxs]
    except Exception:
        pass
    return []


def _tris_avg_normal(tris):
    """计算一组三角面片的面积加权单位法向量（用于判断壳面与邻面是共面贴合还是 90° T 型垂直）"""
    if not tris:
        return None
    nx = ny = nz = 0.0
    for (a, b, c) in tris[:16]:
        ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
        nx += uy * vz - uz * vy
        ny += uz * vx - ux * vz
        nz += ux * vy - uy * vx
    import math as _m
    ln = _m.sqrt(nx * nx + ny * ny + nz * nz)
    if ln < 1e-9:
        return None
    return (nx / ln, ny / ln, nz / ln)


def _pt_to_tris_dist_mm(p, tris):
    best_sq = None
    for (a, b, c) in tris:
        dsq = _pt_tri_dist_sq(p, a, b, c)
        if best_sq is None or dsq < best_sq:
            best_sq = dsq
            if best_sq < 1e-6:
                return 0.0
    if best_sq is None:
        return None
    import math as _m
    return round(_m.sqrt(best_sq), 2)


def _edge_to_face_contact_dist(edge_pts, edge_len_mm, face_tris, tol_mm):
    """精确计算边与面的真实 3D 最短距离及贴合点数：
       返回 (min_dist_mm, close_pt_count)；若边长 >= 15 mm 仅单角点擦边（close_pt_count < 2）则不视为沿边接触！
    """
    if not edge_pts or not face_tris:
        return None, 0
    ds = []
    for p in edge_pts:
        d = _pt_to_tris_dist_mm(p, face_tris)
        if d is not None:
            ds.append(d)
    if not ds:
        return None, 0
    d_min = min(ds)
    close_cnt = sum(1 for d in ds if d <= tol_mm)
    # 长边必须至少有 2 个采样点落在容差内（说明边真正贴着该面走，而不是端点碰巧擦到垂直接头）
    if edge_len_mm >= 15.0 and close_cnt < 2:
        return None, 0
    # 短波纹边 (<15 mm) 以中点距离为准
    if edge_len_mm < 15.0:
        d_mid = ds[len(ds) // 2]
        if d_mid > tol_mm:
            return None, 0
        return d_mid, close_cnt
    return d_min, close_cnt


def _face_to_face_contact_dist(tris_a, tris_b, tol_mm, require_opposing=False):
    """精确判定两个 GeoFace 是否存在真实的「面-面贴合接触」：
       1) 法向共面/平行校验：|n_a · n_b| >= 0.85（两实体时要求外法向相向 n_a · n_b <= -0.85），彻底滤除 90° T 型面、45° 斜切面与 6~8 mm 方管倒圆角擦边；
       2) 切平面二维重叠面积校验：两面在共享切平面 (u, v) 上的投影重叠 >= 2.0 × 2.0 mm，且法向平面间距 <= tol_mm；
       3) 实际 3D 贴合点二维展宽校验：至少 3 个落在容差内的贴合点且在 (u, v) 两个方向展宽均 >= 1.5 mm，彻底杜绝 0D 角点/1D 棱线擦边误报！
    """
    if not tris_a or not tris_b:
        return None
    import math as _m
    na = _tris_avg_normal(tris_a)
    nb = _tris_avg_normal(tris_b)
    if na is None or nb is None:
        return None
    dot_n = na[0] * nb[0] + na[1] * nb[1] + na[2] * nb[2]
    if require_opposing:
        if dot_n > -0.85:
            return None
    else:
        if abs(dot_n) < 0.85:
            return None

    # 构造共享法向 na 对应的正交切平面基 (u, v)
    hx, hy, hz = (1.0, 0.0, 0.0) if abs(na[0]) < 0.8 else (0.0, 1.0, 0.0)
    ux = na[1] * hz - na[2] * hy
    uy = na[2] * hx - na[0] * hz
    uz = na[0] * hy - na[1] * hx
    ul = _m.sqrt(ux * ux + uy * uy + uz * uz)
    if ul < 1e-12:
        return None
    u = (ux / ul, uy / ul, uz / ul)
    v = (na[1] * u[2] - na[2] * u[1], na[2] * u[0] - na[0] * u[2], na[0] * u[1] - na[1] * u[0])

    def _proj_and_sample(tris):
        u0 = v0 = w0 = 1e18
        u1 = v1 = w1 = -1e18
        pts = []
        seen = set()
        step = 1 if len(tris) <= 16 else max(1, len(tris) // 16)
        for idx_t, (a, b, c) in enumerate(tris):
            for q in (a, b, c):
                qu = q[0] * u[0] + q[1] * u[1] + q[2] * u[2]
                qv = q[0] * v[0] + q[1] * v[1] + q[2] * v[2]
                qw = q[0] * na[0] + q[1] * na[1] + q[2] * na[2]
                if qu < u0: u0 = qu
                if qu > u1: u1 = qu
                if qv < v0: v0 = qv
                if qv > v1: v1 = qv
                if qw < w0: w0 = qw
                if qw > w1: w1 = qw
            if (idx_t % step == 0) and len(pts) < 32:
                cen = ((a[0] + b[0] + c[0]) / 3.0, (a[1] + b[1] + c[1]) / 3.0, (a[2] + b[2] + c[2]) / 3.0)
                for q in (a, b, c, cen):
                    key = (round(q[0], 1), round(q[1], 1), round(q[2], 1))
                    if key not in seen:
                        seen.add(key)
                        pts.append(q)
                        if len(pts) >= 32:
                            break
        return (u0, u1, v0, v1, w0, w1), pts

    ba, pa = _proj_and_sample(tris_a)
    bb, pb = _proj_and_sample(tris_b)
    gap_w = max(0.0, max(ba[4], bb[4]) - min(ba[5], bb[5]))
    if gap_w > tol_mm:
        return None
    ov_u = min(ba[1], bb[1]) - max(ba[0], bb[0])
    ov_v = min(ba[3], bb[3]) - max(ba[2], bb[2])
    if ov_u < 2.0 or ov_v < 2.0:
        return None

    # 双向测距，收集所有真实落在容差内的贴合点，并验证贴合点确实构成二维接触面（而非 1D 棱线）
    best = None
    close_pts = []
    for p in pa:
        d = _pt_to_tris_dist_mm(p, tris_b)
        if d is not None:
            if best is None or d < best:
                best = d
            if d <= tol_mm:
                close_pts.append(p)
    for p in pb:
        d = _pt_to_tris_dist_mm(p, tris_a)
        if d is not None:
            if best is None or d < best:
                best = d
            if d <= tol_mm:
                close_pts.append(p)
    if best is None or best > tol_mm or len(close_pts) < 3:
        return None
    cu = [p[0] * u[0] + p[1] * u[1] + p[2] * u[2] for p in close_pts]
    cv = [p[0] * v[0] + p[1] * v[1] + p[2] * v[2] for p in close_pts]
    if (max(cu) - min(cu)) < 1.5 or (max(cv) - min(cv)) < 1.5:
        return None
    return best


def _bb_gap_mm(bb1, bb2):
    """两个 [x0,y0,z0,x1,y1,z1] (mm) 包围盒之间的最小欧氏距离（重叠返回 0.0）"""
    if not bb1 or not bb2:
        return None
    dx = max(0.0, max(bb1[0], bb2[0]) - min(bb1[3], bb2[3]))
    dy = max(0.0, max(bb1[1], bb2[1]) - min(bb1[4], bb2[4]))
    dz = max(0.0, max(bb1[2], bb2[2]) - min(bb1[5], bb2[5]))
    if dx == 0.0 and dy == 0.0 and dz == 0.0:
        return 0.0
    import math as _m
    return round(_m.sqrt(dx * dx + dy * dy + dz * dz), 2)


def _union_bb(bbs):
    if not bbs:
        return None
    x0 = min(b[0] for b in bbs)
    y0 = min(b[1] for b in bbs)
    z0 = min(b[2] for b in bbs)
    x1 = max(b[3] for b in bbs)
    y1 = max(b[4] for b in bbs)
    z1 = max(b[5] for b in bbs)
    return [x0, y0, z0, x1, y1, z1]


def _bb_expand(bb, pad):
    if not bb:
        return None
    return [bb[0] - pad, bb[1] - pad, bb[2] - pad, bb[3] + pad, bb[4] + pad, bb[5] + pad]


def _bb_overlap(bb1, bb2):
    if not bb1 or not bb2:
        return False
    return not (bb1[3] < bb2[0] or bb2[3] < bb1[0] or
                bb1[4] < bb2[1] or bb2[4] < bb1[1] or
                bb1[5] < bb2[2] or bb2[5] < bb1[2])


def _bb_intersect(bb1, bb2):
    if not bb1 or not bb2:
        return None
    x0 = max(bb1[0], bb2[0]); y0 = max(bb1[1], bb2[1]); z0 = max(bb1[2], bb2[2])
    x1 = min(bb1[3], bb2[3]); y1 = min(bb1[4], bb2[4]); z1 = min(bb1[5], bb2[5])
    if x0 > x1 or y0 > y1 or z0 > z1:
        return None
    return [x0, y0, z0, x1, y1, z1]


def _side_label_for_edge(ebb, bbb):
    """根据边界边相对壳体总包围盒的位置，给出直观中文方位（如 顶部边 / 底部边 / 左侧边 / 右侧边 / 前侧边 / 后侧边 / 内部开孔边）"""
    if not ebb or not bbb:
        return u"边界边"
    sx = max(1.0, bbb[3] - bbb[0])
    sy = max(1.0, bbb[4] - bbb[1])
    sz = max(1.0, bbb[5] - bbb[2])
    # 按跨度排序，找出壳体的两个主平面轴（忽略最薄的厚度/波纹方向）
    spans = [(sx, 0, u"X-边", u"X+边"), (sy, 1, u"底部边(Y-)", u"顶部边(Y+)"), (sz, 2, u"后侧边(Z-)", u"前侧边(Z+)")]
    spans_sorted = sorted(spans, key=lambda t: -t[0])
    # 只在主跨度轴（> 30mm）上判断贴边，避免把整块板厚度方向都判成贴边
    ec = [0.5 * (ebb[0] + ebb[3]), 0.5 * (ebb[1] + ebb[4]), 0.5 * (ebb[2] + ebb[5])]
    best = None
    best_rel = 0.08  # 距边界小于该轴总跨度的 8% 判定为外周对应侧边
    for sp, ax, lo_lbl, hi_lbl in spans_sorted[:2]:
        if sp < 30.0:
            continue
        d_lo = abs(ec[ax] - bbb[ax]) / sp
        d_hi = abs(bbb[ax + 3] - ec[ax]) / sp
        if d_lo < best_rel:
            best_rel = d_lo
            best = lo_lbl
        if d_hi < best_rel:
            best_rel = d_hi
            best = hi_lbl
    if best:
        return best
    return u"内部/斜向边界边"


def op_analyze_contacts(payload):
    """全面分析 Mechanical Connections：
       1) 不应接触却接触（误接触）：跨间隙隔空粘连、重复接触、同体自接触、失效问号、宽选误包远处面；
       2) 应接触但没接触（漏接触）：中面壳体（波纹板等）逐边体检 + 全局实体紧贴漏接触 + 孤立/脱离主装配体。
    """
    t0 = time.time()
    payload = payload or {}
    try:
        gap_tol_mm = float(payload.get("gap_tol_mm", 3.0))
    except Exception:
        gap_tol_mm = 3.0
    if gap_tol_mm < 0.05:
        gap_tol_mm = 0.05
    try:
        missing_tol_mm = float(payload.get("missing_tol_mm", 3.0))
    except Exception:
        missing_tol_mm = 3.0
    if missing_tol_mm < 0.1:
        missing_tol_mm = 0.1
    try:
        shell_edge_tol_mm = float(payload.get("shell_edge_tol_mm", 8.0))
    except Exception:
        shell_edge_tol_mm = 8.0
    if shell_edge_tol_mm < 0.5:
        shell_edge_tol_mm = 0.5
    try:
        max_rows = int(payload.get("max_rows", 800))
    except Exception:
        max_rows = 800

    ext = _extapi()
    model = _model()
    gd = _safe(ext.DataModel, "GeoData", None)
    conns = _safe(model, "Connections", None)

    _progress(u"analyze_contacts", u"读取几何体、中面壳体与全局包围盒…")
    # 1. 收集所有未抑制的几何体信息
    active_bodies = {}     # name -> dict
    body_objs = {}         # name -> Mechanical Body obj
    gid_to_name = {}       # geo_body_id -> name
    part_members = {}      # part_oid -> [body_name, ...]
    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        nm = _txt(_safe(b, "Name", u""))
        if not nm:
            continue
        oid = _safe(b, "ObjectId", None)
        part_oid = None
        try:
            par = _safe(b, "Parent", None)
            if par is not None and (u"Part" in _txt(_safe(par, "DataModelObjectCategory", u""))):
                part_oid = _safe(par, "ObjectId", None)
        except Exception:
            pass
        bb_mm = None
        dims_mm = []
        is_shell = False
        thick_mm = 0.0
        gid = None
        try:
            gb = b.GetGeoBody()
            if gb is not None:
                gid = int(gb.Id)
                is_shell = (u"Sheet" in _txt(_safe(gb, "BodyType", u"")))
                if is_shell:
                    try:
                        thick_mm = round(_num(_safe(b, "Thickness", 0.0)), 2)
                    except Exception:
                        thick_mm = 0.0
                    if thick_mm <= 0.0:
                        try:
                            thick_mm = round(float(_safe(gb, "Thickness", 0.0) or 0.0) * 1000.0, 2)
                        except Exception:
                            thick_mm = 0.0
                bb_mm = _global_bb_mm(gb)
                if bb_mm is not None:
                    dims_mm = [
                        round(abs(bb_mm[3] - bb_mm[0]), 1),
                        round(abs(bb_mm[4] - bb_mm[1]), 1),
                        round(abs(bb_mm[5] - bb_mm[2]), 1),
                    ]
        except Exception:
            pass
        active_bodies[nm] = {
            "name": nm, "oid": oid, "gid": gid, "bb": bb_mm,
            "dims_mm": dims_mm, "is_shell": is_shell, "thickness_mm": thick_mm,
            "part_oid": part_oid,
        }
        body_objs[nm] = b
        if gid is not None:
            gid_to_name[gid] = nm
        if part_oid is not None:
            part_members.setdefault(part_oid, []).append(nm)

    if conns is None:
        return {
            "ok": True,
            "has_connections": False,
            "summary": {
                "total_contacts": 0, "active_contacts": 0, "suppressed_contacts": 0,
                "unique_pairs": 0, "duplicate_contacts": 0, "duplicate_pairs": 0,
                "broken_contacts": 0, "large_gap_contacts": 0, "self_contacts": 0,
                "wide_scope_contacts": 0, "heavy_contacts": 0, "shell_no_thick_contacts": 0,
                "false_contacts_total": 0, "missing_contacts_total": 0,
                "shell_edge_gaps_total": 0, "solid_missing_total": 0,
                "total_bodies": len(active_bodies), "shell_bodies": sum(1 for v in active_bodies.values() if v["is_shell"]),
                "connected_bodies": 0, "isolated_bodies": len(active_bodies),
                "component_count": len(active_bodies), "gap_tol_mm": gap_tol_mm,
                "missing_tol_mm": missing_tol_mm, "shell_edge_tol_mm": shell_edge_tol_mm,
                "elapsed_s": round(time.time() - t0, 2),
            },
            "groups": [],
            "findings": [{"level": "warn", "title": u"模型中未找到 Connections 节点", "detail": u"当前 Mechanical 模型不存在 Connections 节点，请先确认是否已加载多体装配体。"}],
            "components": [],
            "isolated": [],
            "shell_edge_gaps": [],
            "missing_contacts": [],
            "contacts": [],
            "duplicate_oids": [],
            "broken_oids": [],
            "large_gap_oids": [],
        }

    # 2. 面/边几何实体缓存（按 ID 只查一次）
    ent_cache = {}  # eid -> (bb_mm_or_None, [body_name, ...])

    def _get_ent_info(eid):
        eid_i = int(eid)
        if eid_i in ent_cache:
            return ent_cache[eid_i]
        bb = None
        bnames = []
        if gd is not None:
            try:
                ent = gd.GeoEntityById(eid_i)
                if ent is not None:
                    bb = _global_bb_mm(ent)
                    try:
                        bs = _safe(ent, "Bodies", None)
                        if bs:
                            for gb in bs:
                                bn = gid_to_name.get(int(gb.Id))
                                if bn and bn not in bnames:
                                    bnames.append(bn)
                        else:
                            gb = _safe(ent, "Body", None)
                            if gb is not None:
                                bn = gid_to_name.get(int(gb.Id))
                                if bn:
                                    bnames.append(bn)
                    except Exception:
                        pass
            except Exception:
                pass
        ent_cache[eid_i] = (bb, bnames)
        return bb, bnames

    def _resolve_loc(loc, raw_body_str):
        """解析接触侧实体数、全量实体 ID（绝不截断，避免 358 段波纹边漏判）、涉及体名及跨全程均匀采样的面/边包围盒"""
        ids = []
        if loc is not None:
            try:
                ids = [int(x) for x in list(loc.Ids)]
            except Exception:
                ids = []
        cnt = len(ids)
        need_body_lookup = (not raw_body_str) or (raw_body_str == u"Multiple") or (raw_body_str not in active_bodies)
        bnames = [] if need_body_lookup else [raw_body_str]
        ent_owner_map = {}  # eid -> [body_name, ...]（仅 Multiple 时填充精确归属）
        bbs = []
        if need_body_lookup:
            # 多体选区全量解析每个实体的真实所属体，均匀抽样算包围盒
            bb_step = 1 if cnt <= 48 else max(1, cnt // 48)
            for idx_e, eid in enumerate(ids):
                bb, ebs = _get_ent_info(eid)
                if bb is not None and (idx_e % bb_step == 0 or idx_e == cnt - 1):
                    bbs.append(bb)
                if ebs:
                    ent_owner_map[eid] = ebs
                    for bn in ebs:
                        if bn not in bnames:
                            bnames.append(bn)
        else:
            # 单体选区：无需逐条查 GeoEntityById 即可全量记录所有实体 ID；包围盒按全程均匀抽样覆盖整条长边
            bb_step = 1 if cnt <= 48 else max(1, cnt // 48)
            for idx_e in range(0, cnt, bb_step):
                bb, _ = _get_ent_info(ids[idx_e])
                if bb is not None:
                    bbs.append(bb)
            if cnt > 1 and ((cnt - 1) % bb_step != 0):
                bb, _ = _get_ent_info(ids[-1])
                if bb is not None:
                    bbs.append(bb)
        if not bnames and raw_body_str and raw_body_str != u"Multiple":
            bnames = [raw_body_str]
        return cnt, ids, bnames, bbs, ent_owner_map

    _progress(u"analyze_contacts", u"遍历接触组与接触区域…")
    groups_info = []
    all_contacts = []
    other_conn_edges = []
    other_conn_counts = {}
    # 记录已建立的有效接触所覆盖的几何实体 ID（供后续壳体边界漏接触精确判定）
    contact_ent_partners = {}  # (body_name, ent_id) -> set(partner_body_names)
    contact_pair_zones = {}    # (body_a, body_b) -> list of (bb_on_a, bb_on_b)

    def _collect_contact_region(cr, grp_name, grp_oid, grp_sup):
        oid = _safe(cr, "ObjectId", None)
        nm = _txt(_safe(cr, "Name", u""))
        sup = bool(_safe(cr, "Suppressed", False)) or bool(grp_sup)
        st = _txt(_safe(cr, "ObjectState", u""))
        ctype = _txt(_safe(cr, "ContactType", u""))
        form = _txt(_safe(cr, "ContactFormulation", u""))
        behav = _txt(_safe(cr, "Behavior", u""))
        scope_m = _txt(_safe(cr, "ScopeMode", u""))
        sh_eff = bool(_safe(cr, "ShellThicknessEffect", False))
        fric = _num(_safe(cr, "FrictionCoefficient", 0.0))
        cb_raw = _txt(_safe(cr, "ContactBodies", u""))
        tb_raw = _txt(_safe(cr, "TargetBodies", u""))
        sloc = _safe(cr, "SourceLocation", None)
        tloc = _safe(cr, "TargetLocation", None)

        if not sup:
            src_cnt, src_ids, c_bodies, src_bbs, src_owners = _resolve_loc(sloc, cb_raw)
            tgt_cnt, tgt_ids, t_bodies, tgt_bbs, tgt_owners = _resolve_loc(tloc, tb_raw)
        else:
            src_cnt = len(list(sloc.Ids)) if (sloc is not None and hasattr(sloc, "Ids")) else 0
            tgt_cnt = len(list(tloc.Ids)) if (tloc is not None and hasattr(tloc, "Ids")) else 0
            src_ids, tgt_ids = [], []
            src_owners, tgt_owners = {}, {}
            c_bodies = [cb_raw] if cb_raw else []
            t_bodies = [tb_raw] if tb_raw else []
            src_bbs, tgt_bbs = [], []

        gap_mm = None
        max_face_gap_mm = None
        s_union = None
        t_union = None
        if not sup:
            s_union = _union_bb(src_bbs)
            t_union = _union_bb(tgt_bbs)
            gap_mm = _bb_gap_mm(s_union, t_union)
            if src_bbs and tgt_bbs and len(src_bbs) <= 12 and len(tgt_bbs) <= 12:
                best_g = None
                worst_s = 0.0
                for sb in src_bbs:
                    s_min = None
                    for tb in tgt_bbs:
                        g = _bb_gap_mm(sb, tb)
                        if g is not None:
                            if s_min is None or g < s_min:
                                s_min = g
                            if best_g is None or g < best_g:
                                best_g = g
                    if s_min is not None and s_min > worst_s:
                        worst_s = s_min
                if gap_mm == 0.0 and best_g is not None:
                    gap_mm = best_g
                if len(src_bbs) >= 2 or len(tgt_bbs) >= 2:
                    max_face_gap_mm = round(worst_s, 1)
            if gap_mm is None and len(c_bodies) == 1 and len(t_bodies) == 1:
                bi1 = active_bodies.get(c_bodies[0])
                bi2 = active_bodies.get(t_bodies[0])
                if bi1 and bi2:
                    gap_mm = _bb_gap_mm(bi1.get("bb"), bi2.get("bb"))
        if s_union is None and c_bodies:
            s_union = _union_bb([active_bodies[x]["bb"] for x in c_bodies if x in active_bodies and active_bodies[x].get("bb")])
        if t_union is None and t_bodies:
            t_union = _union_bb([active_bodies[x]["bb"] for x in t_bodies if x in active_bodies and active_bodies[x].get("bb")])

        if not sup and c_bodies and t_bodies:
            if src_owners:
                for eid in src_ids:
                    for cb in (src_owners.get(eid) or c_bodies):
                        contact_ent_partners.setdefault((cb, eid), set()).update(t_bodies)
            else:
                for cb in c_bodies:
                    for eid in src_ids:
                        contact_ent_partners.setdefault((cb, eid), set()).update(t_bodies)
            if tgt_owners:
                for eid in tgt_ids:
                    for tb in (tgt_owners.get(eid) or t_bodies):
                        contact_ent_partners.setdefault((tb, eid), set()).update(c_bodies)
            else:
                for tb in t_bodies:
                    for eid in tgt_ids:
                        contact_ent_partners.setdefault((tb, eid), set()).update(c_bodies)
            for cb in c_bodies:
                for tb in t_bodies:
                    if cb != tb:
                        contact_pair_zones.setdefault((cb, tb), []).append((s_union, t_union))
                        contact_pair_zones.setdefault((tb, cb), []).append((t_union, s_union))

        has_shell = any((active_bodies.get(bn) or {}).get("is_shell") for bn in (c_bodies + t_bodies))

        all_contacts.append({
            "oid": oid,
            "name": nm,
            "group": grp_name,
            "group_oid": grp_oid,
            "suppressed": sup,
            "state": st,
            "contact_type": ctype,
            "formulation": form,
            "behavior": behav,
            "scope_mode": scope_m,
            "shell_thickness": sh_eff,
            "has_shell": has_shell,
            "friction": round(fric, 4),
            "contact_bodies": c_bodies,
            "target_bodies": t_bodies,
            "contact_body_str": u", ".join(c_bodies) if c_bodies else (cb_raw or u"—"),
            "target_body_str": u", ".join(t_bodies) if t_bodies else (tb_raw or u"—"),
            "src_count": src_cnt,
            "tgt_count": tgt_cnt,
            "src_is_edge": False,
            "tgt_is_edge": False,
            "src_sample_ids": src_ids[:8],
            "tgt_sample_ids": tgt_ids[:8],
            "src_bb": [round(x, 1) for x in s_union] if s_union else None,
            "tgt_bb": [round(x, 1) for x in t_union] if t_union else None,
            "gap_mm": gap_mm,
            "max_face_gap_mm": max_face_gap_mm,
            "issues": [],
            "dup_of": u"",
            "delete_reason": u"",
        })
        if not sup and gd is not None:
            try:
                if src_ids:
                    e0 = gd.GeoEntityById(src_ids[0])
                    if e0 is not None and (u"Edge" in _txt(_safe(e0, "Type", u""))):
                        all_contacts[-1]["src_is_edge"] = True
                if tgt_ids:
                    e1 = gd.GeoEntityById(tgt_ids[0])
                    if e1 is not None and (u"Edge" in _txt(_safe(e1, "Type", u""))):
                        all_contacts[-1]["tgt_is_edge"] = True
            except Exception:
                pass

    def _walk_conn_node(node, grp_name=u"Connections", grp_oid=None, grp_sup=False):
        try:
            kids = list(node.Children)
        except Exception:
            kids = []
        for ch in kids:
            cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
            if u"ConnectionGroup" in cat:
                gn = _txt(_safe(ch, "Name", u""))
                goid = _safe(ch, "ObjectId", None)
                gsup = bool(_safe(ch, "Suppressed", False))
                tol_mm = round(_num(_safe(ch, "ToleranceValue", 0.0)), 2)
                before_n = len(all_contacts)
                _walk_conn_node(ch, gn, goid, gsup)
                sub_items = all_contacts[before_n:]
                act_n = sum(1 for x in sub_items if not x["suppressed"])
                sup_n = sum(1 for x in sub_items if x["suppressed"])
                brk_n = sum(1 for x in sub_items if (not x["suppressed"]) and ((u"UnderDefined" in x["state"]) or (u"Invalid" in x["state"]) or x["src_count"] == 0 or x["tgt_count"] == 0))
                groups_info.append({
                    "name": gn,
                    "oid": goid,
                    "suppressed": gsup,
                    "state": _txt(_safe(ch, "ObjectState", u"")),
                    "tolerance_type": _txt(_safe(ch, "ToleranceType", u"")),
                    "tolerance_mm": tol_mm,
                    "oversized_tol": (not gsup) and (tol_mm > 5.0),
                    "face_face": _txt(_safe(ch, "FaceFace", u"")),
                    "face_edge": _txt(_safe(ch, "FaceEdge", u"")),
                    "edge_edge": _txt(_safe(ch, "EdgeEdge", u"")),
                    "priority": _txt(_safe(ch, "Priority", u"")),
                    "group_by": _txt(_safe(ch, "GroupBy", u"")),
                    "total": len(sub_items),
                    "active": act_n,
                    "suppressed_count": sup_n,
                    "broken": brk_n,
                })
            elif u"ContactRegion" in cat:
                _collect_contact_region(ch, grp_name, grp_oid, grp_sup)
            elif u"roupingFolder" in cat:
                _walk_conn_node(ch, grp_name, grp_oid, grp_sup or bool(_safe(ch, "Suppressed", False)))
            elif any(k in cat for k in (u"Joint", u"Beam", u"Spring", u"SpotWeld", u"Bearing")):
                if not bool(_safe(ch, "Suppressed", False)):
                    other_conn_counts[cat] = other_conn_counts.get(cat, 0) + 1
                    try:
                        rl = _safe(ch, "ReferenceLocation", None)
                        ml = _safe(ch, "MobileLocation", None)
                        _, _, rb, _, _ = _resolve_loc(rl, u"")
                        _, _, mb, _, _ = _resolve_loc(ml, u"")
                        for a in rb:
                            for b in mb:
                                if a != b:
                                    other_conn_edges.append((a, b))
                    except Exception:
                        pass

    _walk_conn_node(conns)

    _progress(u"analyze_contacts", u"诊断误接触（重复/隔空/问号/宽选）与体连通图…")
    # 3. 逐条诊断现有接触的「不应接触/异常」+ 构建体连通图
    seen_pairs = {}
    pair_total_cnt = {}
    duplicate_oids = []
    broken_oids = []
    large_gap_oids = []
    self_oids = []
    wide_scope_oids = []
    heavy_oids = []
    shell_no_thick_oids = []

    adj = dict((bn, set()) for bn in active_bodies.keys())
    same_part_pairs = set()
    for p_oid, members in part_members.items():
        if len(members) > 1:
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    a, b = members[i], members[j]
                    adj[a].add(b)
                    adj[b].add(a)
                    same_part_pairs.add((a, b) if a < b else (b, a))
    for (a, b) in other_conn_edges:
        if a in adj and b in adj:
            adj[a].add(b)
            adj[b].add(a)

    active_count = 0
    suppressed_count = 0
    for c in all_contacts:
        if c["suppressed"]:
            suppressed_count += 1
            continue
        active_count += 1
        iss = c["issues"]
        cb = c["contact_bodies"]
        tb = c["target_bodies"]
        st = c["state"]

        is_broken = (u"UnderDefined" in st) or (u"Invalid" in st) or (c["src_count"] == 0) or (c["tgt_count"] == 0) or (not cb) or (not tb)
        if is_broken:
            iss.append("broken")
            if c["oid"] is not None:
                broken_oids.append(c["oid"])

        if cb and tb and (set(cb) == set(tb)) and len(cb) == 1:
            iss.append("self_contact")
            if c["oid"] is not None:
                self_oids.append(c["oid"])

        is_nonlinear_gap = c["contact_type"] in (u"Frictionless", u"Frictional", u"Rough")

        if not is_broken and cb and tb:
            k1 = u"|".join(sorted(cb))
            k2 = u"|".join(sorted(tb))
            pkey = (k1, k2) if k1 <= k2 else (k2, k1)
            s_cur = set(c.get("src_sample_ids") or [])
            t_cur = set(c.get("tgt_sample_ids") or [])
            prev_list = seen_pairs.get(pkey)
            dup_match = None
            if prev_list:
                for prev_c in prev_list:
                    s_p = set(prev_c.get("src_sample_ids") or [])
                    t_p = set(prev_c.get("tgt_sample_ids") or [])
                    # 仅当接触面/边实体存在真实重叠（或双方均无面ID可比）时才判重复；
                    # 避免同一储罐不同侧面/方向的多条 Frictionless/Frictional 膨胀挡位接触被误报为重复
                    if s_cur and t_cur and s_p and t_p:
                        if ((s_cur & s_p) and (t_cur & t_p)) or ((s_cur & t_p) and (t_cur & s_p)):
                            dup_match = prev_c
                            break
                    elif prev_c.get("contact_type") == c.get("contact_type"):
                        dup_match = prev_c
                        break
            if dup_match is not None:
                pair_total_cnt[pkey] = pair_total_cnt.get(pkey, 1) + 1
                iss.append("duplicate")
                c["dup_of"] = u"%s / %s" % (dup_match["group"], dup_match["name"])
                if c["oid"] is not None:
                    duplicate_oids.append(c["oid"])
            else:
                pair_total_cnt.setdefault(pkey, 1)
                seen_pairs.setdefault(pkey, []).append(c)

            for a in cb:
                for b in tb:
                    if a != b and (a in adj) and (b in adj):
                        adj[a].add(b)
                        adj[b].add(a)

        # 非线性接触（Frictionless/Frictional/Rough）带初始间隙属于预留膨胀/挡位闭合接触，绝不判为隔空误粘连或建议删除
        if (not is_broken) and (c["gap_mm"] is not None) and (c["gap_mm"] > gap_tol_mm):
            if is_nonlinear_gap:
                iss.append("expansion_gap")
            else:
                iss.append("large_gap")
                if c["oid"] is not None:
                    large_gap_oids.append(c["oid"])

        if (not is_broken) and (not is_nonlinear_gap) and (c["gap_mm"] is not None) and (c["gap_mm"] <= gap_tol_mm) and (c["max_face_gap_mm"] is not None) and (c["max_face_gap_mm"] > max(gap_tol_mm * 3.0, 15.0)):
            iss.append("wide_scope")
            if c["oid"] is not None:
                wide_scope_oids.append(c["oid"])

        if (not is_broken) and (c["src_count"] >= 25 or c["tgt_count"] >= 25):
            iss.append("heavy_faces")
            if c["oid"] is not None:
                heavy_oids.append(c["oid"])

        if (not is_broken) and c["has_shell"] and (not c["shell_thickness"]):
            iss.append("shell_no_thick")
            if c["oid"] is not None:
                shell_no_thick_oids.append(c["oid"])

        if (not is_broken) and c["contact_type"] == u"Frictional" and c["friction"] <= 0.0:
            iss.append("zero_friction")

    # 4. 懒加载各体面的全局包围盒与精确三角面片（仅对通过 AABB 粗筛的候选面提取三角面片，既极快又 100% 真实几何测距）
    body_faces_cache = {}  # body_name -> list of (face_id, bb_mm, face_obj)
    face_tris_cache = {}   # face_id -> list of ((x,y,z),(x,y,z),(x,y,z))

    def _get_face_tris(fid, fobj):
        if fid in face_tris_cache:
            return face_tris_cache[fid]
        ts = _extract_face_tris_mm(fobj)
        face_tris_cache[fid] = ts
        return ts

    def _get_body_faces(bn):
        if bn in body_faces_cache:
            return body_faces_cache[bn]
        res_f = []
        bobj = body_objs.get(bn)
        if bobj is not None:
            try:
                gb = bobj.GetGeoBody()
                if gb is not None:
                    fs = gb.Faces
                    for fi in range(fs.Count):
                        f = fs[fi]
                        fid = int(f.Id)
                        bb = _global_bb_mm(f)
                        if bb is not None:
                            res_f.append((fid, bb, f))
            except Exception:
                pass
        body_faces_cache[bn] = res_f
        return res_f

    # 5. 【核心新增①】中面壳体（波纹板等）逐边接触体检（检查每一条外边界边是否漏接触）
    _progress(u"analyze_contacts", u"逐边体检中面壳体（波纹板等）边界接触…")
    shell_edge_gaps = []
    shell_names = sorted([bn for bn, bi in active_bodies.items() if bi.get("is_shell")])
    for sname in shell_names:
        sbi = active_bodies[sname]
        sbb = sbi.get("bb")
        bobj = body_objs.get(sname)
        if not sbb or bobj is None:
            continue
        thick = sbi.get("thickness_mm") or 0.0
        eff_tol = max(shell_edge_tol_mm, 0.5 * thick + 4.0)
        wide_tol = max(eff_tol * 2.0, 18.0)

        # 筛选可能相邻的候选体（包围盒在 wide_tol 内且非同 Part）
        sbb_exp = _bb_expand(sbb, wide_tol)
        cand_neighbors = []
        for nb_name, nbi in active_bodies.items():
            if nb_name == sname:
                continue
            pk = (sname, nb_name) if sname < nb_name else (nb_name, sname)
            if pk in same_part_pairs:
                continue
            nbb = nbi.get("bb")
            if nbb and _bb_overlap(sbb_exp, nbb):
                cand_neighbors.append(nb_name)

        if not cand_neighbors:
            continue

        # 仅保留邻体在壳体扩展盒范围内的面，极速过滤
        nb_local_faces = {}
        for nb_name in cand_neighbors:
            lfs = [item for item in _get_body_faces(nb_name) if _bb_overlap(sbb_exp, item[1])]
            if lfs:
                nb_local_faces[nb_name] = lfs

        if not nb_local_faces:
            continue

        # 提取壳体的所有外边界边（Faces.Count == 1，自动排除内部波纹折痕边！）
        try:
            gb = bobj.GetGeoBody()
            edges = gb.Edges if gb is not None else []
            ecnt = edges.Count if hasattr(edges, "Count") else 0
        except Exception:
            edges = []
            ecnt = 0

        # 先按相邻体收集全部漏连外边界边，再按「共享同一目标面 或 边端点首尾相连(<=1.5mm)」连通聚合，绝不把相连边或同面边拆成多条接触！
        raw_misses_by_nb = {}  # nb_name -> [edge_item, ...]
        for ei in range(ecnt):
            try:
                e = edges[ei]
                efaces = _safe(e, "Faces", None)
                if efaces is None or efaces.Count != 1:
                    continue  # 非外边界边（内部折痕边有 2 个面）
                elen_mm = round(float(_safe(e, "Length", 0.0) or 0.0) * 1000.0, 1)
                if elen_mm < 1.0:
                    continue
                eid = int(e.Id)
                fid = int(efaces[0].Id)
                ebb = _global_bb_mm(e)
                if ebb is None:
                    continue

                # 判断这条外边界边是否已被任意有效接触直接覆盖：
                # 1) 该边 ID 本身已挂在任意有效 ContactRegion 上 -> 已连接，绝不误报！
                if contact_ent_partners.get((sname, eid)):
                    continue
                # 2) 先用精确 Points-AABB 粗筛，再用真实 3D 点到三角形最短距离精算（要求沿边贴合，不误收角点擦边或管内壁背面）
                e_pts = _edge_sample_pts_mm(e)
                if not e_pts:
                    continue
                best_nb = None
                best_gap = None
                cand_hits = []  # (true_dist_mm, nb_name, nfid, nfbb)
                ebb_exp = _bb_expand(ebb, eff_tol)
                for nb_name, lfs in nb_local_faces.items():
                    for nfid, nfbb, nfobj in lfs:
                        if not _bb_overlap(ebb_exp, nfbb):
                            continue
                        g_bb = _bb_gap_mm(ebb, nfbb)
                        if g_bb is None or g_bb > eff_tol:
                            continue
                        ftris = _get_face_tris(nfid, nfobj)
                        d_true, close_n = _edge_to_face_contact_dist(e_pts, elen_mm, ftris, eff_tol)
                        if d_true is None:
                            continue
                        cand_hits.append((d_true, nb_name, nfid, nfbb))
                        if best_gap is None or d_true < best_gap:
                            best_gap = d_true
                            best_nb = nb_name

                if best_nb is None or best_gap is None:
                    continue

                # 仅收录属于 best_nb 且真实最短距离在 best_gap + 0.5 mm 内的真正贴合面（不误收空心管内壁或背面）
                best_nb_fids = []
                best_nb_bb = None
                for (d_true, nb_name, nfid, nfbb) in cand_hits:
                    if nb_name == best_nb and d_true <= (best_gap + 0.5):
                        if nfid not in best_nb_fids:
                            best_nb_fids.append(nfid)
                            best_nb_bb = _union_bb([best_nb_bb, nfbb]) if best_nb_bb else nfbb

                # 3) 仅当该边所属壳面与 best_nb 贴合面本身为平行共面贴合（|n1·n2| >= 0.7）且已建面-面接触时，才视为已覆盖；
                #    若只是 90° T 型垂直面-面接触（如隔板垂直顶在侧封板上），绝不吞掉边界边，确保整排折线边全部被完整选中！
                covered = False
                if best_nb in contact_ent_partners.get((sname, fid), ()):
                    sf_obj = efaces[0]
                    sf_tris = _get_face_tris(fid, sf_obj)
                    n_shell = _tris_avg_normal(sf_tris)
                    for (d_true, nb_name, nfid, nfbb) in cand_hits:
                        if nb_name != best_nb or d_true > (best_gap + 0.5):
                            continue
                        nf_tris = face_tris_cache.get(nfid)
                        n_nb = _tris_avg_normal(nf_tris) if nf_tris else None
                        if n_shell is not None and n_nb is not None:
                            dot_v = abs(n_shell[0] * n_nb[0] + n_shell[1] * n_nb[1] + n_shell[2] * n_nb[2])
                            if dot_v >= 0.7:
                                covered = True
                                break

                if covered:
                    continue

                # 区分：紧邻漏接触 (<= eff_tol) vs 中面偏置/间隙偏大未连 (eff_tol < gap <= wide_tol)
                if best_gap > eff_tol and best_nb in adj.get(sname, ()):
                    continue  # 两体已有其他接触且此处超过常规贴边容差，避免误报

                side_lbl = _side_label_for_edge(ebb, sbb)
                endpts = []
                seg_v = None
                try:
                    epts = e.Points
                    if epts is not None and len(epts) >= 6:
                        p0 = (float(epts[0]) * 1000.0, float(epts[1]) * 1000.0, float(epts[2]) * 1000.0)
                        p1 = (float(epts[-3]) * 1000.0, float(epts[-2]) * 1000.0, float(epts[-1]) * 1000.0)
                        endpts = [p0, p1]
                        seg_v = [round(p0[0], 1), round(p0[1], 1), round(p0[2], 1),
                                 round(p1[0], 1), round(p1[1], 1), round(p1[2], 1)]
                except Exception:
                    pass
                raw_misses_by_nb.setdefault(best_nb, []).append({
                    "eid": eid,
                    "side": side_lbl,
                    "gap": best_gap,
                    "elen": elen_mm,
                    "ebb": ebb,
                    "fids": best_nb_fids,
                    "fset": set(best_nb_fids),
                    "nbb": best_nb_bb,
                    "endpts": endpts,
                    "seg": seg_v,
                })
            except Exception:
                continue

        def _edges_connected(it_a, it_b):
            if it_a["fset"] & it_b["fset"]:
                return True
            eps_a = it_a["endpts"]
            eps_b = it_b["endpts"]
            if not eps_a or not eps_b:
                return False
            # 先快速包围盒筛查（> 2mm 必不相连）
            g_e = _bb_gap_mm(it_a["ebb"], it_b["ebb"])
            if g_e is not None and g_e > 2.0:
                return False
            for pa in eps_a:
                for pb in eps_b:
                    dx = pa[0] - pb[0]
                    dy = pa[1] - pb[1]
                    dz = pa[2] - pb[2]
                    if (dx * dx + dy * dy + dz * dz) <= 2.25:  # <= 1.5 mm
                        return True
            return False

        for best_nb, items_nb in raw_misses_by_nb.items():
            n_m = len(items_nb)
            vis_m = [False] * n_m
            for idx_0 in range(n_m):
                if vis_m[idx_0]:
                    continue
                comp_idx = []
                q_m = [idx_0]
                vis_m[idx_0] = True
                while q_m:
                    cur_i = q_m.pop()
                    comp_idx.append(cur_i)
                    cur_it = items_nb[cur_i]
                    for j_i in range(n_m):
                        if (not vis_m[j_i]) and _edges_connected(cur_it, items_nb[j_i]):
                            vis_m[j_i] = True
                            q_m.append(j_i)
                rec = {
                    "shell_name": sname,
                    "shell_oid": sbi.get("oid"),
                    "shell_thickness_mm": thick,
                    "side": items_nb[comp_idx[0]]["side"],
                    "sides_seen": [],
                    "neighbor_body": best_nb,
                    "neighbor_oid": (active_bodies.get(best_nb) or {}).get("oid"),
                    "edge_ids": [],
                    "neighbor_face_ids": [],
                    "edge_count": 0,
                    "total_length_mm": 0.0,
                    "min_gap_mm": items_nb[comp_idx[0]]["gap"],
                    "max_gap_mm": items_nb[comp_idx[0]]["gap"],
                    "edge_bb": None,
                    "neighbor_bb": None,
                    "edge_segs": [],
                    "has_other_contact": (best_nb in adj.get(sname, ())),
                    "gap_tier": "tight" if items_nb[comp_idx[0]]["gap"] <= eff_tol else "wide_gap_miss",
                }
                for ci_m in comp_idx:
                    it_m = items_nb[ci_m]
                    if it_m["side"] not in rec["sides_seen"]:
                        rec["sides_seen"].append(it_m["side"])
                    rec["edge_ids"].append(it_m["eid"])
                    for nfid in it_m["fids"]:
                        if nfid not in rec["neighbor_face_ids"] and len(rec["neighbor_face_ids"]) < 40:
                            rec["neighbor_face_ids"].append(nfid)
                    rec["edge_count"] += 1
                    rec["total_length_mm"] = round(rec["total_length_mm"] + it_m["elen"], 1)
                    if it_m["gap"] < rec["min_gap_mm"]:
                        rec["min_gap_mm"] = it_m["gap"]
                        if it_m["gap"] <= eff_tol:
                            rec["gap_tier"] = "tight"
                    if it_m["gap"] > rec["max_gap_mm"]:
                        rec["max_gap_mm"] = it_m["gap"]
                    rec["edge_bb"] = _union_bb([rec["edge_bb"], it_m["ebb"]]) if rec["edge_bb"] else it_m["ebb"]
                    if it_m["nbb"] is not None:
                        rec["neighbor_bb"] = _union_bb([rec["neighbor_bb"], it_m["nbb"]]) if rec["neighbor_bb"] else it_m["nbb"]
                    if it_m["seg"] is not None:
                        rec["edge_segs"].append(it_m["seg"])
                rec["side"] = u"/".join(rec["sides_seen"][:2])
                rec.pop("sides_seen", None)
                rec["edge_bb"] = [round(x, 1) for x in rec["edge_bb"]] if rec["edge_bb"] else None
                rec["neighbor_bb"] = [round(x, 1) for x in rec["neighbor_bb"]] if rec["neighbor_bb"] else None
                segs = rec["edge_segs"]
                if len(segs) > 120:
                    step_s = max(1, len(segs) // 120)
                    rec["edge_segs"] = [segs[idx_s] for idx_s in range(0, len(segs), step_s)][:120]
                if rec["gap_tier"] == "tight":
                    rec["reason"] = u"中面壳体 %s 紧邻 %s（仅距 %.1f mm，共 %d 段边 / %.0f mm）但未建接触（常见原因：Contact Group 未开 Face-Edge）" % (
                        rec["side"], rec["neighbor_body"], rec["min_gap_mm"], rec["edge_count"], rec["total_length_mm"])
                else:
                    rec["reason"] = u"中面壳体 %s 距 %s 约 %.1f mm（可能因抽中面半厚退让导致超出自动容差而漏建接触）" % (
                        rec["side"], rec["neighbor_body"], rec["min_gap_mm"])
                shell_edge_gaps.append(rec)

    shell_edge_gaps.sort(key=lambda x: (0 if x["gap_tier"] == "tight" else 1, x["min_gap_mm"], -x["total_length_mm"]))

    # 5b. 【新增自动归集错误连接】识别两类隐蔽错误接触并标记为建议删除：
    #     (1) t_joint_face：壳体参与的 90° T 型垂直面-面接触（如隔板垂直面与侧封板建面-面，应改用边-面）；
    #     (2) partial_shell_edge：残缺壳体边接触（同壳体同侧已建了少量边，但该侧仍有紧邻未选中的漏连边，建议删掉后全边重补）。
    t_joint_oids = []
    partial_edge_oids = []
    # 构建 (shell_name, neighbor_body) -> 漏连边信息映射
    sg_by_pair = {}
    for sg in shell_edge_gaps:
        if sg.get("gap_tier") == "tight":
            sg_by_pair.setdefault((sg["shell_name"], sg["neighbor_body"]), []).append(sg)

    for c in all_contacts:
        if c["suppressed"] or ("broken" in c["issues"]):
            continue
        cb = c["contact_bodies"]
        tb = c["target_bodies"]
        if len(cb) != 1 or len(tb) != 1:
            continue
        ba_n, bb_n = cb[0], tb[0]
        ba_sh = bool((active_bodies.get(ba_n) or {}).get("is_shell"))
        bb_sh = bool((active_bodies.get(bb_n) or {}).get("is_shell"))
        if not (ba_sh or bb_sh):
            continue

        # (1) 残缺壳体边接触检测（某侧已建边接触，但同壳体同侧对同一邻体还漏了 >= 2 条紧邻边）
        if c.get("src_is_edge") or c.get("tgt_is_edge"):
            sh_n = ba_n if (c.get("src_is_edge") and ba_sh) else (bb_n if (c.get("tgt_is_edge") and bb_sh) else None)
            nb_n = bb_n if sh_n == ba_n else ba_n
            ed_cnt = c["src_count"] if sh_n == ba_n else c["tgt_count"]
            ed_bb = c["src_bb"] if sh_n == ba_n else c["tgt_bb"]
            if sh_n and (sh_n, nb_n) in sg_by_pair and ed_bb:
                sh_bb = (active_bodies.get(sh_n) or {}).get("bb")
                c_side = _side_label_for_edge(ed_bb, sh_bb)
                for sg in sg_by_pair[(sh_n, nb_n)]:
                    same_side = (sg["side"] == c_side) or (_bb_gap_mm(ed_bb, sg.get("edge_bb")) is not None and _bb_gap_mm(ed_bb, sg.get("edge_bb")) <= 80.0)
                    if same_side and sg["edge_count"] >= 2:
                        if "partial_shell_edge" not in c["issues"]:
                            c["issues"].append("partial_shell_edge")
                            c["delete_reason"] = u"残缺边接触（仅选了 %d/%d 条边，同侧还漏 %d 条边；建议删除后用全边一键重补）" % (
                                ed_cnt, ed_cnt + sg["edge_count"], sg["edge_count"])
                            if c["oid"] is not None:
                                partial_edge_oids.append(c["oid"])
                        break

        # (2) 壳体非共面/T 型面-面误连检测（仅针对 Bonded/不分离 绑定接触；Frictionless/Frictional 属于正常膨胀挡位接触）
        elif (not c.get("src_is_edge")) and (not c.get("tgt_is_edge")) and (c.get("contact_type") not in (u"Frictionless", u"Frictional", u"Rough")) and gd is not None:
            s_ids = c.get("src_sample_ids") or []
            t_ids = c.get("tgt_sample_ids") or []
            if s_ids and t_ids and len(s_ids) <= 8 and len(t_ids) <= 8:
                try:
                    n_s_list = []
                    for sid in s_ids[:6]:
                        fe = gd.GeoEntityById(sid)
                        if fe is not None:
                            ns = _tris_avg_normal(_get_face_tris(sid, fe))
                            if ns: n_s_list.append(ns)
                    n_t_list = []
                    for tid in t_ids[:6]:
                        fe = gd.GeoEntityById(tid)
                        if fe is not None:
                            nt = _tris_avg_normal(_get_face_tris(tid, fe))
                            if nt: n_t_list.append(nt)
                    if n_s_list and n_t_list:
                        max_dot = max(abs(a[0]*b[0] + a[1]*b[1] + a[2]*b[2]) for a in n_s_list for b in n_t_list)
                        if max_dot < 0.80:
                            if "t_joint_face" not in c["issues"]:
                                c["issues"].append("t_joint_face")
                                c["delete_reason"] = u"壳面-面非共面/T型误连（两面法向不平行 |n1·n2|=%.2f，可能是垂直面或倒圆角擦边；建议删除，若确需连接请用壳体边界边-面接触）" % max_dot
                                if c["oid"] is not None:
                                    t_joint_oids.append(c["oid"])
                except Exception:
                    pass

    # 6. 【核心新增②】全局实体/零件漏接触检测（两体面距 <= missing_tol_mm 但无任何有效接触）
    _progress(u"analyze_contacts", u"排查全局应接触但未建接触的零件对…")
    missing_contacts = []
    bnames_sorted = sorted(active_bodies.keys())
    n_b = len(bnames_sorted)
    shell_gap_pairs = set()
    for sg in shell_edge_gaps:
        a, b = sg["shell_name"], sg["neighbor_body"]
        shell_gap_pairs.add((a, b) if a < b else (b, a))

    for i in range(n_b):
        na = bnames_sorted[i]
        ba = active_bodies[na]
        bba = ba.get("bb")
        if not bba:
            continue
        for j in range(i + 1, n_b):
            nb = bnames_sorted[j]
            if nb in adj.get(na, ()):
                continue  # 已有接触/运动副/共享拓扑
            if (na, nb) in same_part_pairs:
                continue
            if (na, nb) in shell_gap_pairs:
                continue  # 已在中面壳体逐边清单中详细报出，不重复
            bb_obj = active_bodies[nb]
            bbb = bb_obj.get("bb")
            if not bbb:
                continue
            eff_m_tol = missing_tol_mm
            if ba.get("is_shell") or bb_obj.get("is_shell"):
                th = max(ba.get("thickness_mm") or 0.0, bb_obj.get("thickness_mm") or 0.0)
                eff_m_tol = max(missing_tol_mm, 0.5 * th + 2.0)
            g_body = _bb_gap_mm(bba, bbb)
            if g_body is None or g_body > eff_m_tol:
                continue

            # 精确面级复核：只比较落在两体扩展交叠区内的面，过滤 L 型包围盒空交叠误报
            zone = _bb_intersect(_bb_expand(bba, eff_m_tol), _bb_expand(bbb, eff_m_tol))
            if zone is None:
                continue
            fas = [x for x in _get_body_faces(na) if _bb_overlap(zone, x[1])]
            fbs = [x for x in _get_body_faces(nb) if _bb_overlap(zone, x[1])]
            if not fas or not fbs:
                continue

            best_fg = None
            hit_pairs = []  # (true_fg, fa_id, fa_bb, fb_id, fb_bb)
            for fa_id, fa_bb, fa_obj in fas[:120]:
                fa_exp = _bb_expand(fa_bb, eff_m_tol)
                for fb_id, fb_bb, fb_obj in fbs[:120]:
                    if not _bb_overlap(fa_exp, fb_bb):
                        continue
                    fg_bb = _bb_gap_mm(fa_bb, fb_bb)
                    if fg_bb is None or fg_bb > eff_m_tol:
                        continue
                    ta = _get_face_tris(fa_id, fa_obj)
                    tb = _get_face_tris(fb_id, fb_obj)
                    is_both_solid = (not ba.get("is_shell")) and (not bb_obj.get("is_shell"))
                    fg_true = _face_to_face_contact_dist(ta, tb, eff_m_tol, require_opposing=is_both_solid)
                    if fg_true is None:
                        continue
                    hit_pairs.append((fg_true, fa_id, fa_bb, fb_id, fb_bb))
                    if best_fg is None or fg_true < best_fg:
                        best_fg = fg_true
            if best_fg is not None and best_fg <= eff_m_tol:
                hit_fa = []
                hit_fb = []
                hit_bba = None
                hit_bbb = None
                for (fg_true, fa_id, fa_bb, fb_id, fb_bb) in hit_pairs:
                    if fg_true <= (best_fg + 0.5):
                        if fa_id not in hit_fa and len(hit_fa) < 30:
                            hit_fa.append(fa_id)
                            hit_bba = _union_bb([hit_bba, fa_bb]) if hit_bba else fa_bb
                        if fb_id not in hit_fb and len(hit_fb) < 30:
                            hit_fb.append(fb_id)
                            hit_bbb = _union_bb([hit_bbb, fb_bb]) if hit_bbb else fb_bb
                is_sh_pair = bool(ba.get("is_shell") or bb_obj.get("is_shell"))
                missing_contacts.append({
                    "body_a": na,
                    "body_b": nb,
                    "oid_a": ba.get("oid"),
                    "oid_b": bb_obj.get("oid"),
                    "is_shell_a": ba.get("is_shell", False),
                    "is_shell_b": bb_obj.get("is_shell", False),
                    "gap_mm": round(best_fg, 2),
                    "face_ids_a": hit_fa,
                    "face_ids_b": hit_fb,
                    "bb_a": [round(x, 1) for x in hit_bba] if hit_bba else None,
                    "bb_b": [round(x, 1) for x in hit_bbb] if hit_bbb else None,
                    "kind": "shell_missing" if is_sh_pair else "solid_missing",
                    "reason": (u"两零件贴合/紧邻（面距 %.2f mm，共 %d/%d 个邻近面）但未建立任何接触" % (best_fg, len(hit_fa), len(hit_fb))),
                })
    missing_contacts.sort(key=lambda x: (0 if x["kind"] == "shell_missing" else 1, x["gap_mm"]))

    # 7. 计算体连通分量 + 孤立/脱离主装配体的零件及最近邻距离
    visited = set()
    components = []
    for bn in active_bodies.keys():
        if bn in visited:
            continue
        comp = []
        stk = [bn]
        visited.add(bn)
        while stk:
            cur = stk.pop()
            comp.append(cur)
            for nb in adj.get(cur, ()):
                if nb not in visited:
                    visited.add(nb)
                    stk.append(nb)
        components.append(sorted(comp))
    components.sort(key=lambda x: -len(x))

    main_comp = set(components[0]) if components else set()
    isolated_list = []
    if len(active_bodies) > 1:
        for idx, comp in enumerate(components):
            if idx == 0:
                continue
            for bn in comp:
                bi = active_bodies[bn]
                best_nb = u""
                best_gap = None
                for cand_n in (main_comp if main_comp else active_bodies.keys()):
                    if cand_n == bn:
                        continue
                    g = _bb_gap_mm(bi.get("bb"), active_bodies[cand_n].get("bb"))
                    if g is not None and (best_gap is None or g < best_gap):
                        best_gap = g
                        best_nb = cand_n
                isolated_list.append({
                    "name": bn,
                    "oid": bi.get("oid"),
                    "dims_mm": bi.get("dims_mm") or [],
                    "is_shell": bi.get("is_shell", False),
                    "degree": len(adj.get(bn, ())),
                    "component_idx": idx + 1,
                    "component_size": len(comp),
                    "nearest_body": best_nb,
                    "nearest_gap_mm": best_gap,
                    "body_bb": [round(x, 1) for x in bi["bb"]] if bi.get("bb") else None,
                    "nearest_bb": [round(x, 1) for x in active_bodies[best_nb]["bb"]] if (best_nb in active_bodies and active_bodies[best_nb].get("bb")) else None,
                })
        isolated_list.sort(key=lambda x: (x["degree"], x["nearest_gap_mm"] if x["nearest_gap_mm"] is not None else 99999.0))

    dup_pairs = sum(1 for k, v in pair_total_cnt.items() if v > 1)
    connected_bodies_cnt = sum(1 for bn, nbs in adj.items() if len(nbs) > 0)

    # 汇总「可合并的同面拆分接触」：同一对体 + 同接触类型 + 同实体类型（边-面/面-面）+ 共享同一目标面
    merge_buckets = {}
    for c in all_contacts:
        if c["suppressed"] or ("broken" in c["issues"]):
            continue
        cb = c["contact_bodies"]
        tb = c["target_bodies"]
        if len(cb) != 1 or len(tb) != 1 or cb[0] == tb[0]:
            continue
        s_t = "E" if c.get("src_is_edge") else "F"
        t_t = "E" if c.get("tgt_is_edge") else "F"
        pair_k = (cb[0], tb[0], s_t, t_t, c.get("contact_type") or u"Bonded")
        merge_buckets.setdefault(pair_k, []).append(c)

    mergeable_groups = []
    for pair_k, clist in merge_buckets.items():
        if len(clist) < 2:
            continue
        # 仅当目标面有交集（确实贴在同一目标面）时才归为可合并拆分接触
        clusters = []
        for c in clist:
            tset = set(c.get("tgt_sample_ids") or [])
            placed = False
            for cl in clusters:
                if tset and (cl["tset"] & tset):
                    cl["items"].append(c)
                    cl["tset"].update(tset)
                    placed = True
                    break
            if not placed:
                clusters.append({"items": [c], "tset": set(tset)})
        for cl in clusters:
            if len(cl["items"]) >= 2:
                mergeable_groups.append({
                    "body_a": pair_k[0],
                    "body_b": pair_k[1],
                    "contact_type": pair_k[4],
                    "oids": [x["oid"] for x in cl["items"] if x.get("oid") is not None],
                    "names": [x["name"] for x in cl["items"]],
                    "counts": [x["src_count"] for x in cl["items"]],
                })

    # 汇总「建议删除」清单（自动归集所有应删除的错误接触）
    delete_suggest_keys = ("broken", "self_contact", "large_gap", "duplicate", "partial_shell_edge", "t_joint_face")
    delete_suggest_oids = []
    for c in all_contacts:
        if c["suppressed"]:
            continue
        iss = c["issues"]
        if any(k in iss for k in delete_suggest_keys):
            if c["oid"] is not None:
                delete_suggest_oids.append(c["oid"])
            if not c.get("delete_reason"):
                if "broken" in iss:
                    c["delete_reason"] = u"失效问号接触（空作用域或对象异常）"
                elif "self_contact" in iss:
                    c["delete_reason"] = u"同体自接触（同一零件内部误连）"
                elif "large_gap" in iss:
                    c["delete_reason"] = u"隔空误粘连（面间距 %.1f mm > %.1f mm）" % (c.get("gap_mm") or 0.0, gap_tol_mm)
                elif "duplicate" in iss:
                    c["delete_reason"] = u"重复接触（重复于 %s）" % (c.get("dup_of") or u"已有接触")
        # 清理内部临时字段，减小 JSON 体积
        c.pop("src_sample_ids", None)
        c.pop("tgt_sample_ids", None)

    false_contacts_total = len(set(delete_suggest_oids + wide_scope_oids))
    missing_total = len(shell_edge_gaps) + len(missing_contacts) + len(isolated_list)

    # 8. 生成可读的工程诊断结论（按「应接触未接触」与「不应接触却接触」两大维度清晰归类）
    findings = []
    if shell_edge_gaps:
        tight_n = sum(1 for x in shell_edge_gaps if x["gap_tier"] == "tight")
        sh_cnt = len(set(x["shell_name"] for x in shell_edge_gaps))
        fe_off = any((not g.get("suppressed")) and (u"no" in (g.get("face_edge") or u"").lower() or u"false" in (g.get("face_edge") or u"").lower()) for g in groups_info)
        findings.append({
            "level": "error",
            "title": u"【漏接触·波纹板/中面壳体】检测到 %d 块壳体共有 %d 处外边界边未建立接触（其中 %d 处紧邻 ≤%g mm）" % (sh_cnt, len(shell_edge_gaps), tight_n, shell_edge_tol_mm),
            "detail": (u"抽中面后的波纹板/薄板靠四周边线与梁柱连接；当前接触组中 Face-Edge（面-边检测）处于关闭状态，导致壳体边缘大面积漏连！" if fe_off else u"部分中面壳体的外边界边紧邻相邻梁/柱/板但未生成接触，求解时该边将处于自由悬空状态。"),
            "action": u"切换到「应接触未接触」标签页，点击每条壳体边界即可在 3D 模型亮红查看漏连边，并可直接点「+ 补建接触」或在 Mechanical 开启 Face-Edge 检测。",
        })
    if missing_contacts:
        findings.append({
            "level": "error",
            "title": u"【漏接触·实体零件】发现 %d 对零件紧贴（面距 ≤ %g mm）却未建立任何接触" % (len(missing_contacts), missing_tol_mm),
            "detail": u"这些零件几何上彼此接触或处于焊接间隙内，但当前 Connections 中没有任何有效接触或运动副，会导致传力中断或局部刚体位移。",
            "action": u"在「应接触未接触」标签页点击任意行查看 3D 位置，确认需连接后点「+ 补建接触」。",
        })
    if len(isolated_list) > 0:
        zero_deg = sum(1 for x in isolated_list if x["degree"] == 0)
        findings.append({
            "level": "error",
            "title": u"【漏接触·孤立悬空体】存在 %d 个未连入主装配体的零件（其中 %d 个 0 接触）" % (len(isolated_list), zero_deg),
            "detail": u"主装配体连通 %d 个体，其余零件未与主体建立任何连接，静力学求解必然报刚体位移（Pivot Error）。" % len(main_comp),
            "action": u"点击下方孤立体列表在 3D 中查看最近邻主体与实际间距。",
        })
    if len(broken_oids) > 0:
        findings.append({
            "level": "error",
            "title": u"【误接触·失效问号】发现 %d 条失效/问号接触（UnderDefined 或空作用域）" % len(broken_oids),
            "detail": u"缺少有效几何面或引用的体已被修改/抑制，划网求解前必须清理。",
            "action": u"点上方「抑制问号」一键屏蔽。",
        })
    if len(partial_edge_oids) > 0:
        findings.append({
            "level": "error",
            "title": u"【建议删除·残缺边接触】检测到 %d 条不完整的壳体边接触（同侧仍有漏选边）" % len(partial_edge_oids),
            "detail": u"这些接触只选中了该波纹板/隔板一侧的部分边，同侧还残留未选中的紧邻边；已自动归入「建议删除」清单。",
            "action": u"切换到「🗑 建议删除」先删掉残缺项，再回「应接触未接触」一键用完整全边重补。",
        })
    if len(t_joint_oids) > 0:
        findings.append({
            "level": "warn",
            "title": u"【建议删除·T型壳面-面误连】检测到 %d 条壳体与目标面近似 90° 垂直的面-面接触" % len(t_joint_oids),
            "detail": u"中面壳体垂直顶在壁板/梁上时应使用边-面（Edge-Face）接触，垂直面-面接触易导致约束失真；已自动归入「建议删除」清单。",
            "action": u"在「🗑 建议删除」中复核后删除，或点「归入 Mechanical 待删组」在树中统一查看。",
        })
    if len(large_gap_oids) > 0:
        findings.append({
            "level": "warn",
            "title": u"【误接触·隔空粘连】发现 %d 条不应接触的跨间隙接触（面间距 > %g mm）" % (len(large_gap_oids), gap_tol_mm),
            "detail": u"自动检测容差过大导致不相邻的零件被隔空粘连在一起，会严重扭曲刚度与传力路径。",
            "action": u"切换到「不应接触（误接触）」→ 筛「隔空粘连」，点击每行 3D 查看间隙并抑制误连，或一键「抑制隔空误连」。",
        })
    if len(mergeable_groups) > 0:
        mg_desc = u"、".join(u"%s↔%s(%s)" % (g["body_a"], g["body_b"], u"+".join(str(x) for x in g["counts"])) for g in mergeable_groups[:4])
        findings.append({
            "level": "warn",
            "title": u"【可合并·同面拆分接触】检测到 %d 组同一零件接触同一目标面但被拆成多条的连接：%s" % (len(mergeable_groups), mg_desc),
            "detail": u"同一零件相连边/面贴合同一目标零件的同一个面时，合并为 1 条接触更规范且避免重复约束。",
            "action": u"直接点击顶部工具栏「🔗 合并同面拆分」一键合入 1 条连接并清理多余拆分项。",
        })
    if len(duplicate_oids) > 0:
        findings.append({
            "level": "warn",
            "title": u"【误接触·重复约束】存在 %d 条重复接触（涉及 %d 对体，跨组或同组重复建对）" % (len(duplicate_oids), dup_pairs),
            "detail": u"当前共 %d 条有效接触，实际仅覆盖 %d 对唯一体；建议先检查接触组表，直接「抑制整组」多余接触组，或点「抑制重复」（新版已支持整组秒级折叠）。" % (active_count, len(seen_pairs)),
            "action": u"点「全部接触与接触组」可 0.1 秒整组抑制冗余组，或点上方「抑制重复」。",
        })
    if len(wide_scope_oids) > 0:
        findings.append({
            "level": "warn",
            "title": u"【误接触·宽选远处面】有 %d 条接触同时包含了贴合面与远距非贴合面（> 15 mm）" % len(wide_scope_oids),
            "detail": u"单条接触虽然局部贴合，但也误选了同一零件上相距较远的其他面，建议在 Mechanical 中重新限定接触面。",
            "action": u"在「不应接触」标签页筛「宽选远处面」定位复核。",
        })
    oversized_grps = [g for g in groups_info if g.get("oversized_tol")]
    if oversized_grps:
        gtxt = u"、".join(u"%s(%.1fmm)" % (g["name"], g["tolerance_mm"]) for g in oversized_grps[:5])
        findings.append({
            "level": "warn",
            "title": u"%d 个接触组的自动检测容差偏大（> 5 mm）：%s" % (len(oversized_grps), gtxt),
            "detail": u"默认 Slider 容差在大尺寸装配体下达 20~40 mm，是隔空误接触的主要根源；建议设为 Manual 1~3 mm。",
            "action": u"在「全部接触与接触组」中直接调小容差。",
        })
    if not findings:
        findings.append({
            "level": "ok",
            "title": u"接触关系体检通过（未发现漏接触或误接触）",
            "detail": u"全部 %d 个体连通良好，%d 块中面壳体外边界与相邻件均有接触，%d 条有效接触无隔空误连、重复或问号。" % (len(active_bodies), len(shell_names), active_count),
            "action": u"可直接进入下一步网格划分。",
        })

    sev_weight = {
        "broken": 100, "self_contact": 95, "partial_shell_edge": 92,
        "large_gap": 88, "t_joint_face": 82, "wide_scope": 70,
        "duplicate": 65, "zero_friction": 50, "heavy_faces": 35, "shell_no_thick": 20, "expansion_gap": 0,
    }

    def _row_sort_key(c):
        if c["suppressed"]:
            return (2, 0, 0.0, c["oid"] or 0)
        sc = max([sev_weight.get(x, 10) for x in c["issues"]] + [0])
        g = -(c["gap_mm"] or 0.0)
        return (0 if sc > 0 else 1, -sc, g, c["oid"] or 0)

    all_contacts.sort(key=_row_sort_key)
    truncated = len(all_contacts) > max_rows
    out_rows = all_contacts[:max_rows]

    comp_summary = [
        {"idx": i + 1, "size": len(cp), "sample": cp[:5]}
        for i, cp in enumerate(components[:15])
    ]

    return {
        "ok": True,
        "has_connections": True,
        "summary": {
            "total_contacts": len(all_contacts),
            "active_contacts": active_count,
            "suppressed_contacts": suppressed_count,
            "unique_pairs": len(seen_pairs),
            "duplicate_contacts": len(duplicate_oids),
            "duplicate_pairs": dup_pairs,
            "broken_contacts": len(broken_oids),
            "large_gap_contacts": len(large_gap_oids),
            "self_contacts": len(self_oids),
            "wide_scope_contacts": len(wide_scope_oids),
            "partial_edge_contacts": len(partial_edge_oids),
            "t_joint_contacts": len(t_joint_oids),
            "delete_suggest_total": len(delete_suggest_oids),
            "mergeable_groups_total": len(mergeable_groups),
            "heavy_contacts": len(heavy_oids),
            "shell_no_thick_contacts": len(shell_no_thick_oids),
            "false_contacts_total": false_contacts_total,
            "missing_contacts_total": missing_total,
            "shell_edge_gaps_total": len(shell_edge_gaps),
            "solid_missing_total": len(missing_contacts),
            "total_bodies": len(active_bodies),
            "shell_bodies": len(shell_names),
            "connected_bodies": connected_bodies_cnt,
            "main_component_bodies": len(main_comp),
            "isolated_bodies": len(isolated_list),
            "component_count": len(components),
            "other_connections": other_conn_counts,
            "gap_tol_mm": gap_tol_mm,
            "missing_tol_mm": missing_tol_mm,
            "shell_edge_tol_mm": shell_edge_tol_mm,
            "elapsed_s": round(time.time() - t0, 2),
        },
        "groups": groups_info,
        "findings": findings,
        "components": comp_summary,
        "isolated": isolated_list[:200],
        "shell_edge_gaps": shell_edge_gaps[:200],
        "missing_contacts": missing_contacts[:200],
        "contacts": out_rows,
        "contacts_total": len(all_contacts),
        "contacts_truncated": truncated,
        "duplicate_oids": duplicate_oids,
        "broken_oids": broken_oids,
        "large_gap_oids": large_gap_oids,
        "delete_suggest_oids": delete_suggest_oids,
        "partial_edge_oids": partial_edge_oids,
        "t_joint_oids": t_joint_oids,
        "mergeable_groups": mergeable_groups,
    }


def op_focus_contact(payload):
    """在 Mechanical 模型树和 3D 视口中选中并缩放高亮指定 ContactRegion / ConnectionGroup / 孤立几何体 / 漏连边面 ID"""
    payload = payload or {}
    ext = _extapi()
    oid = payload.get("oid")
    body_oid = payload.get("body_oid")
    body_name = payload.get("body_name") or u""
    entity_ids = payload.get("entity_ids") or []

    # 直接按几何实体 ID（如中面壳体漏连的边 ID 或邻接面 ID）在 Mechanical 3D 视口选中并缩放！
    if entity_ids:
        clean = [int(x) for x in entity_ids if x is not None][:2000]
        if clean:
            try:
                sel = ext.SelectionManager.CreateSelectionInfo(_sel_enum())
                try:
                    from System.Collections.Generic import List as _NetList
                    nl = _NetList[int]()
                    for x in clean:
                        nl.Add(x)
                    sel.Ids = nl
                except Exception:
                    sel.Ids = clean
                ext.SelectionManager.NewSelection(sel)
                try:
                    ext.Graphics.Camera.SetFit()
                except Exception:
                    pass
                return {"ok": True, "name": payload.get("label") or (u"%d 个几何实体" % len(clean)), "count": len(clean)}
            except Exception as e:
                return {"ok": False, "error": u"选中几何实体失败: %s" % _txt(e)[:200]}

    target = None
    if oid is not None:
        try:
            target = ext.DataModel.GetObjectById(int(oid))
        except Exception:
            target = None
    elif body_oid is not None:
        try:
            target = ext.DataModel.GetObjectById(int(body_oid))
        except Exception:
            target = None
    elif body_name:
        for b in _bodies():
            if _txt(_safe(b, "Name", u"")) == body_name:
                target = b
                break

    if target is None:
        return {"ok": False, "error": u"在 Mechanical 中未找到目标对象（可能已删除或刷新）"}

    cat = _txt(_safe(target, "DataModelObjectCategory", u""))
    # 如果是体，同步在 3D 视口选中其 GeoBody
    if u"Body" in cat:
        try:
            gb = target.GetGeoBody()
            if gb is not None:
                sel = ext.SelectionManager.CreateSelectionInfo(_sel_enum())
                try:
                    from System.Collections.Generic import List as _NetList
                    nl = _NetList[int]()
                    nl.Add(int(gb.Id))
                    sel.Ids = nl
                except Exception:
                    sel.Ids = [int(gb.Id)]
                ext.SelectionManager.NewSelection(sel)
        except Exception:
            pass

    try:
        target.Activate()
    except Exception as e:
        return {"ok": False, "error": u"激活对象失败: %s" % _txt(e)[:200]}

    try:
        ext.Graphics.Camera.SetFit()
    except Exception:
        pass

    return {"ok": True, "name": _txt(_safe(target, "Name", u"")), "cat": cat, "oid": _safe(target, "ObjectId", None)}


def op_modify_contacts(payload):
    """对接触区域或接触组执行安全修改：整组抑制/恢复、Transaction 事务批处理抑制/删除/翻转/改类型/按定义重命名/改容差（支持实时进度与随时取消）"""
    payload = payload or {}
    action = (payload.get("action") or u"").strip().lower()
    oids = payload.get("oids") or []
    if payload.get("oid") is not None and not oids:
        oids = [payload.get("oid")]
    ext = _extapi()
    model = _model()

    def _begin_tx():
        tx_cls = globals().get("Transaction")
        if tx_cls is None:
            try:
                tx_cls = getattr(ext.DataModel, "Transaction", None)
            except Exception:
                tx_cls = None
        if tx_cls is not None:
            try:
                return tx_cls()
            except Exception:
                return None
        return None

    def _end_tx(tx):
        if tx is not None:
            try:
                tx.Dispose()
            except Exception:
                pass

    if action == "group_for_delete":
        # 将指定的错误/建议删除接触按所在接触组分别归入名为「MeshKit_待删除」的子文件夹，方便用户在 Mechanical 树里集中复核后一键右键删！
        if not oids:
            return {"ok": False, "error": u"没有待归组的接触 ID"}
        folder_name = payload.get("folder_name") or u"MeshKit_待删除"
        tree = _safe(ext.DataModel, "Tree", None)
        if tree is None or not hasattr(tree, "Group"):
            return {"ok": False, "error": u"当前 Mechanical 不支持 Tree.Group"}
        by_parent = {}
        for x in oids:
            try:
                obj = ext.DataModel.GetObjectById(int(x))
                if obj is None:
                    continue
                par = _safe(obj, "Parent", None)
                poid = _safe(par, "ObjectId", None) if par is not None else None
                # 已在 MeshKit_待删除 文件夹内的跳过
                if par is not None and _txt(_safe(par, "Name", u"")) == folder_name:
                    continue
                if poid is not None:
                    by_parent.setdefault(int(poid), []).append(obj)
            except Exception:
                pass
        grouped_cnt = 0
        folders_made = []
        errs_g = []
        for poid, objs in by_parent.items():
            try:
                fld = tree.Group(objs)
                try:
                    fld.Name = folder_name
                except Exception:
                    pass
                grouped_cnt += len(objs)
                par_obj = ext.DataModel.GetObjectById(poid)
                folders_made.append(u"%s/%s(%d条)" % (_txt(_safe(par_obj, "Name", u"")), folder_name, len(objs)))
            except Exception as eg:
                errs_g.append(_txt(eg)[:120])
        return {"ok": (grouped_cnt > 0 or not errs_g), "action": action, "done": grouped_cnt, "folders": folders_made, "errors": errs_g}

    def _make_sel_ids(ids_list):
        s = ext.SelectionManager.CreateSelectionInfo(_sel_enum())
        clean_ids = []
        seen_s = set()
        for v in ids_list:
            iv = int(v)
            if iv not in seen_s:
                seen_s.add(iv)
                clean_ids.append(iv)
        try:
            from System.Collections.Generic import List as _NetList
            nl = _NetList[int]()
            for v in clean_ids:
                nl.Add(v)
            s.Ids = nl
        except Exception:
            s.Ids = clean_ids
        return s, clean_ids

    def _ent_sig(ids_list):
        """返回 (entity_type_tag 'E'/'F', set(body_ids))"""
        gd_loc = _safe(ext.DataModel, "GeoData", None)
        etype = "F"
        bids = set()
        if gd_loc is None or not ids_list:
            return etype, bids
        for idx_i, eid in enumerate(ids_list[:12]):
            try:
                ent = gd_loc.GeoEntityById(int(eid))
                if ent is None:
                    continue
                if idx_i == 0 and (u"Edge" in _txt(_safe(ent, "Type", u""))):
                    etype = "E"
                bs = _safe(ent, "Bodies", None)
                if bs:
                    for gb in bs:
                        bids.add(int(gb.Id))
                else:
                    gb = _safe(ent, "Body", None)
                    if gb is not None:
                        bids.add(int(gb.Id))
            except Exception:
                pass
        return etype, bids

    def _iter_active_crs(conns_node):
        out_crs = []
        def _w(nd):
            for ch in list(_safe(nd, "Children", []) or []):
                cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
                if u"ConnectionGroup" in cat or u"roupingFolder" in cat:
                    if not _safe(ch, "Suppressed", False):
                        _w(ch)
                elif u"ContactRegion" in cat:
                    if not _safe(ch, "Suppressed", False):
                        out_crs.append(ch)
        _w(conns_node)
        return out_crs

    def _create_or_merge_one(conns_node, default_grp, src_ids, tgt_ids, ctype):
        """若已存在「同两体 + 同实体类型 + 同一目标面」的有效接触，直接合并追加进原接触；否则新建 1 条接触"""
        import System
        s_type, s_bids = _ent_sig(src_ids)
        t_type, t_bids = _ent_sig(tgt_ids)
        new_s_set = set(int(x) for x in src_ids)
        new_t_set = set(int(x) for x in tgt_ids)

        # 查找可合并的已有接触（优先同向：源同体同型 & 目标共享同一目标面；也兼容反向）
        for cr in _iter_active_crs(conns_node):
            try:
                if _txt(_safe(cr, "ContactType", u"")) != ctype:
                    continue
                sloc = _safe(cr, "SourceLocation", None)
                tloc = _safe(cr, "TargetLocation", None)
                if sloc is None or tloc is None:
                    continue
                ex_s = [int(x) for x in list(sloc.Ids)]
                ex_t = [int(x) for x in list(tloc.Ids)]
                if not ex_s or not ex_t:
                    continue
                ex_st, ex_sb = _ent_sig(ex_s)
                ex_tt, ex_tb = _ent_sig(ex_t)
                # 同向匹配：源体被已有接触涵盖(含多体已有接触) + 同实体类型 + 同一目标体且共享目标面
                if ex_st == s_type and ex_tt == t_type and s_bids and s_bids.issubset(ex_sb) and ex_tb == t_bids and (set(ex_t) & new_t_set):
                    sel_s, merged_s = _make_sel_ids(ex_s + list(src_ids))
                    sel_t, merged_t = _make_sel_ids(ex_t + list(tgt_ids))
                    cr.SourceLocation = sel_s
                    cr.TargetLocation = sel_t
                    try:
                        cr.RenameBasedOnDefinition()
                    except Exception:
                        pass
                    return cr, True, len(merged_s), len(merged_t)
                # 反向匹配：原接触的 Target 涵盖本次 Source，原 Source 与本次 Target 共享目标面
                if ex_st == t_type and ex_tt == s_type and ex_sb == t_bids and s_bids and s_bids.issubset(ex_tb) and (set(ex_s) & new_t_set):
                    sel_s, merged_s = _make_sel_ids(ex_s + list(tgt_ids))
                    sel_t, merged_t = _make_sel_ids(ex_t + list(src_ids))
                    cr.SourceLocation = sel_s
                    cr.TargetLocation = sel_t
                    try:
                        cr.RenameBasedOnDefinition()
                    except Exception:
                        pass
                    return cr, True, len(merged_t), len(merged_s)
            except Exception:
                continue

        # 未找到同面已有接触 -> 新建 1 条
        cr = default_grp.AddContactRegion()
        sel_s, clean_s = _make_sel_ids(src_ids)
        sel_t, clean_t = _make_sel_ids(tgt_ids)
        cr.SourceLocation = sel_s
        cr.TargetLocation = sel_t
        try:
            cr.ContactType = System.Enum.Parse(type(cr.ContactType), ctype)
        except Exception:
            pass
        try:
            cr.RenameBasedOnDefinition()
        except Exception:
            pass
        return cr, False, len(clean_s), len(clean_t)

    def _all_body_geo_ids():
        """返回模型中全部几何体的 GeoEntity Id 列表"""
        bids = []
        seen_b = set()
        try:
            gd_loc = _safe(ext.DataModel, "GeoData", None)
            if gd_loc is not None:
                for asm in list(_safe(gd_loc, "Assemblies", []) or []):
                    for part in list(_safe(asm, "Parts", []) or []):
                        for b in list(_safe(part, "Bodies", []) or []):
                            iv = int(b.Id)
                            if iv not in seen_b:
                                seen_b.add(iv)
                                bids.append(iv)
        except Exception:
            pass
        return bids

    def _ensure_group_all_geometry(grp_obj):
        """确保补建接触组（ConnectionGroup）的 Scope 为全体 Geometry（All Bodies 或全部体），防止继承视口残留边/面选区导致 UnderDefined 报错"""
        if grp_obj is None or u"ConnectionGroup" not in _txt(_safe(grp_obj, "DataModelObjectCategory", u"")):
            return
        try:
            st = _txt(_safe(grp_obj, "ObjectState", u""))
            loc = _safe(grp_obj, "Location", None)
            cur_ids = [int(x) for x in list(_safe(loc, "Ids", []) or [])] if loc is not None else []
            all_bids = _all_body_geo_ids()
            is_default_all_bodies = (len(cur_ids) == 0 and st == u"FullyDefined")
            is_full_bodies = (len(all_bids) > 0 and st == u"FullyDefined" and set(cur_ids) == set(all_bids))
            if (not is_default_all_bodies) and (not is_full_bodies) and all_bids:
                sel_all, _ = _make_sel_ids(all_bids)
                grp_obj.Location = sel_all
        except Exception:
            pass

    def _get_or_create_repair_group(conns_node):
        """获取或新建 MeshKit_补建接触 组：新建前先清空选区以默认绑定 All Bodies，并强制校验 Scope 为全体 Geometry"""
        grp_obj = None
        for ch in list(_safe(conns_node, "Children", []) or []):
            if u"ConnectionGroup" in _txt(_safe(ch, "DataModelObjectCategory", u"")) and _txt(_safe(ch, "Name", u"")) == u"MeshKit_补建接触":
                grp_obj = ch
                break
        if grp_obj is None:
            try:
                try:
                    ext.SelectionManager.ClearSelection()
                except Exception:
                    pass
                grp_obj = conns_node.AddConnectionGroup()
                grp_obj.Name = u"MeshKit_补建接触"
            except Exception:
                grp_obj = conns_node
        _ensure_group_all_geometry(grp_obj)
        return grp_obj

    if action == "merge_split_contacts":
        # 一键合并多组同体同面的拆分接触：每组保留第 1 条（合并全部源/目标边面 ID），直接删掉多余拆分项
        groups_to_merge = payload.get("groups") or []
        if not groups_to_merge:
            return {"ok": False, "error": u"没有可合并的拆分接触组"}
        merged_cnt = 0
        deleted_oids = []
        errs_m = []
        for g_oids in groups_to_merge:
            if not g_oids or len(g_oids) < 2:
                continue
            objs = []
            for x in g_oids:
                o = ext.DataModel.GetObjectById(int(x))
                if o is not None:
                    objs.append(o)
            if len(objs) < 2:
                continue
            keeper = objs[0]
            all_s = []
            all_t = []
            for o in objs:
                try:
                    if o.SourceLocation: all_s.extend([int(i) for i in list(o.SourceLocation.Ids)])
                    if o.TargetLocation: all_t.extend([int(i) for i in list(o.TargetLocation.Ids)])
                except Exception:
                    pass
            try:
                sel_s, _ = _make_sel_ids(all_s)
                sel_t, _ = _make_sel_ids(all_t)
                keeper.SourceLocation = sel_s
                keeper.TargetLocation = sel_t
                try:
                    keeper.RenameBasedOnDefinition()
                except Exception:
                    pass
                for extra_o in objs[1:]:
                    try:
                        eoid = _safe(extra_o, "ObjectId", None)
                        extra_o.Delete()
                        deleted_oids.append(eoid)
                    except Exception as e_del:
                        errs_m.append(_txt(e_del)[:100])
                merged_cnt += 1
            except Exception as e_mg:
                errs_m.append(_txt(e_mg)[:120])
        return {"ok": (merged_cnt > 0 or not errs_m), "action": action, "merged_groups": merged_cnt, "deleted_count": len(deleted_oids), "errors": errs_m}

    if action == "batch_create_contacts":
        items = payload.get("items") or []
        if not items:
            return {"ok": False, "error": u"未提供待补建接触列表"}
        conns = _safe(model, "Connections", None)
        if conns is None:
            return {"ok": False, "error": u"模型中没有 Connections 节点"}
        grp = _get_or_create_repair_group(conns)
        total_b = len(items)
        done_b = 0
        merged_b = 0
        errs_b = []
        cancelled_b = False
        g_susp = False
        try:
            if total_b >= 2 and hasattr(ext.Graphics, "Suspend"):
                ext.Graphics.Suspend()
                g_susp = True
        except Exception:
            g_susp = False
        try:
            for idx_b, it in enumerate(items):
                if _cancelled():
                    cancelled_b = True
                    break
                sids = [int(x) for x in (it.get("src_ids") or []) if x is not None]
                tids = [int(x) for x in (it.get("tgt_ids") or []) if x is not None]
                ctype = str(it.get("contact_type") or "Bonded")
                lbl = it.get("label") or (u"第 %d 项" % (idx_b + 1))
                _progress(u"modify_contacts", u"正在补建/合并接触 %d/%d：%s…" % (idx_b + 1, total_b, lbl), done=done_b, total=total_b)
                if not sids or not tids:
                    errs_b.append(u"%s: 缺少几何 ID" % lbl)
                    continue
                try:
                    _, was_merged, _, _ = _create_or_merge_one(conns, grp, sids, tids, ctype)
                    done_b += 1
                    if was_merged:
                        merged_b += 1
                except Exception as e_bc:
                    if len(errs_b) < 8:
                        errs_b.append(u"%s: %s" % (lbl, _txt(e_bc)[:120]))
        finally:
            if g_susp:
                try:
                    ext.Graphics.ForceResume()
                except Exception:
                    pass
        return {"ok": (done_b > 0 or not errs_b), "action": action, "done": done_b, "merged": merged_b, "total": total_b, "cancelled": cancelled_b, "errors": errs_b}

    if action == "create_contact":
        src_ids = [int(x) for x in (payload.get("src_ids") or []) if x is not None]
        tgt_ids = [int(x) for x in (payload.get("tgt_ids") or []) if x is not None]
        ctype = str(payload.get("contact_type") or "Bonded")
        if not src_ids or not tgt_ids:
            return {"ok": False, "error": u"缺少补建接触的源/目标几何实体 ID"}
        conns = _safe(model, "Connections", None)
        if conns is None:
            return {"ok": False, "error": u"模型中没有 Connections 节点"}
        grp = _get_or_create_repair_group(conns)
        try:
            cr, was_merged, scnt, tcnt = _create_or_merge_one(conns, grp, src_ids, tgt_ids, ctype)
            try:
                cr.Activate()
                ext.Graphics.Camera.SetFit()
            except Exception:
                pass
            return {
                "ok": True,
                "action": "create_contact",
                "merged": was_merged,
                "src_count": scnt,
                "tgt_count": tcnt,
                "oid": _safe(cr, "ObjectId", None),
                "name": _txt(_safe(cr, "Name", u"")),
                "state": _txt(_safe(cr, "ObjectState", u"")),
            }
        except Exception as e:
            return {"ok": False, "error": u"补建接触失败: %s" % _txt(e)[:220]}

    if action in ("suppress_group", "unsuppress_group", "delete_group"):
        goid = payload.get("group_oid") or (oids[0] if oids else None)
        if goid is None:
            return {"ok": False, "error": u"缺少 group_oid"}
        grp = ext.DataModel.GetObjectById(int(goid))
        if grp is None:
            return {"ok": False, "error": u"未找到接触组"}
        try:
            gn = _txt(_safe(grp, "Name", u""))
            if action == "delete_group":
                grp.Delete()
            else:
                grp.Suppressed = (action == "suppress_group")
            return {"ok": True, "action": action, "name": gn, "done": 1, "total": 1}
        except Exception as e:
            return {"ok": False, "error": u"修改接触组失败: %s" % _txt(e)[:200]}

    if action == "set_group_tol":
        goid = payload.get("group_oid") or (oids[0] if oids else None)
        tol_mm = float(payload.get("tolerance_mm") or 2.0)
        regen = bool(payload.get("regenerate"))
        if goid is None:
            return {"ok": False, "error": u"缺少 group_oid"}
        grp = ext.DataModel.GetObjectById(int(goid))
        if grp is None:
            return {"ok": False, "error": u"未找到接触组"}
        try:
            import System
            from Ansys.Core.Units import Quantity as _Qty
            tt = _safe(grp, "ToleranceType", None)
            if tt is not None:
                grp.ToleranceType = System.Enum.Parse(type(tt), "Value")
            grp.ToleranceValue = _Qty(u"%g [mm]" % tol_mm)
            res = {"ok": True, "action": action, "name": _txt(_safe(grp, "Name", u"")), "tolerance_mm": tol_mm}
            if regen:
                _progress(u"modify_contacts", u"正在按 %.2f mm 容差清空并重检接触…" % tol_mm)
                old_ch = list(_safe(grp, "Children", []) or [])
                tx = _begin_tx()
                try:
                    for ch in old_ch:
                        try:
                            ch.Delete()
                        except Exception:
                            pass
                finally:
                    _end_tx(tx)
                grp.CreateAutomaticConnections()
                new_ch = list(_safe(grp, "Children", []) or [])
                res["regenerated"] = True
                res["old_count"] = len(old_ch)
                res["new_count"] = len(new_ch)
            return res
        except Exception as e:
            return {"ok": False, "error": u"修改容差失败: %s" % _txt(e)[:200]}

    if action == "rename_by_def":
        targets = []
        if oids:
            for x in oids:
                obj = ext.DataModel.GetObjectById(int(x))
                if obj is not None:
                    targets.append(obj)
        else:
            conns = _safe(model, "Connections", None)
            if conns is not None:
                for ch in list(_safe(conns, "Children", []) or []):
                    if u"ConnectionGroup" in _txt(_safe(ch, "DataModelObjectCategory", u"")) and not _safe(ch, "Suppressed", False):
                        for cr in list(_safe(ch, "Children", []) or []):
                            if u"ContactRegion" in _txt(_safe(cr, "DataModelObjectCategory", u"")) and not _safe(cr, "Suppressed", False):
                                targets.append(cr)
        done = 0
        total = len(targets)
        errs = []
        cancelled = False
        _progress(u"modify_contacts", u"正在按定义重命名 0/%d…" % total, done=0, total=total)
        # 分批事务提交，每批 50 条汇报进度并检查取消
        for start in range(0, total, 50):
            if _cancelled():
                cancelled = True
                break
            chunk = targets[start:start + 50]
            tx = _begin_tx()
            try:
                for cr in chunk:
                    if _cancelled():
                        cancelled = True
                        break
                    try:
                        cr.RenameBasedOnDefinition()
                        done += 1
                    except Exception as e:
                        if len(errs) < 5:
                            errs.append(_txt(e)[:100])
            finally:
                _end_tx(tx)
            _progress(u"modify_contacts", u"正在按定义重命名 %d/%d…" % (done, total), done=done, total=total)
        return {"ok": True, "action": action, "done": done, "total": total, "cancelled": cancelled, "errors": errs}

    if not oids:
        return {"ok": False, "error": u"未提供目标接触 ID"}

    total = len(oids)
    done = 0
    folded_groups = []
    errs = []
    cancelled = False
    remaining = [int(x) for x in oids]

    # 优化 1：批量删除/抑制时的「整组秒处理」：
    #   (1a) 若整组 100% 都在待删/待抑列表里 -> 1 次整组 Delete/Suppress；
    #   (1b) 批量删除时，若某接触组内 >=70% 都是待删项，且需要保留的独有项 <= 60 条 ->
    #        先把那少数独有接触完整复制到主保留组（避免丢失任何有效接触），再 1 次 grp.Delete() 秒删整组！
    if action in ("suppress", "delete") and total >= 10:
        oid_set = set(remaining)
        conns = _safe(model, "Connections", None)
        if conns is not None:
            all_grps = []
            for ch in list(_safe(conns, "Children", []) or []):
                if u"ConnectionGroup" in _txt(_safe(ch, "DataModelObjectCategory", u"")):
                    all_grps.append(ch)

            # 找出最佳主保留组（保留项最多的组，通常是第 1 个主组如「接触」）
            primary_grp = None
            best_keep_cnt = -1
            grp_meta = []
            for ch in all_grps:
                if action == "suppress" and _safe(ch, "Suppressed", False):
                    continue
                kids_all = []
                kids_del = []
                kids_keep = []
                for cr in list(_safe(ch, "Children", []) or []):
                    if u"ContactRegion" in _txt(_safe(cr, "DataModelObjectCategory", u"")):
                        coid = _safe(cr, "ObjectId", None)
                        if coid is None:
                            continue
                        coid_i = int(coid)
                        kids_all.append((coid_i, cr))
                        if coid_i in oid_set:
                            kids_del.append((coid_i, cr))
                        elif action == "delete" or (not _safe(cr, "Suppressed", False)):
                            kids_keep.append((coid_i, cr))
                grp_meta.append((ch, kids_all, kids_del, kids_keep))
                if len(kids_keep) > best_keep_cnt:
                    best_keep_cnt = len(kids_keep)
                    primary_grp = ch

            def _clone_contact_to_group(src_cr, dst_grp):
                """把少量需要保留的独有接触完整克隆到主保留组，保留几何选区与接触设置"""
                ncr = dst_grp.AddContactRegion()
                sl = _safe(src_cr, "SourceLocation", None)
                tl = _safe(src_cr, "TargetLocation", None)
                if sl is not None:
                    ncr.SourceLocation = sl
                if tl is not None:
                    ncr.TargetLocation = tl
                for attr in ("ContactType", "ContactFormulation", "Behavior",
                             "ShellThicknessEffect", "FrictionCoefficient",
                             "InterfaceTreatment", "PinballRegion", "TrimContact"):
                    try:
                        val = getattr(src_cr, attr, None)
                        if val is not None:
                            setattr(ncr, attr, val)
                    except Exception:
                        pass
                try:
                    ncr.Name = _txt(_safe(src_cr, "Name", u""))
                except Exception:
                    pass
                return ncr

            for (ch, kids_all, kids_del, kids_keep) in grp_meta:
                if _cancelled():
                    cancelled = True
                    break
                if not kids_del:
                    continue
                gn = _txt(_safe(ch, "Name", u""))
                # 情况 A：整组 100% 待处理 -> 1 次整组删除/抑制
                if len(kids_keep) == 0 and len(kids_del) > 0:
                    try:
                        if action == "delete":
                            ch.Delete()
                        else:
                            ch.Suppressed = True
                        folded_groups.append(u"%s(%d条)" % (gn, len(kids_del)))
                        done += len(kids_del)
                        for (coid_i, _) in kids_del:
                            oid_set.discard(coid_i)
                        act_zh = u"整组秒删" if action == "delete" else u"整组抑制"
                        _progress(u"modify_contacts", u"已%s %s，进度 %d/%d…" % (act_zh, gn, done, total), done=done, total=total)
                    except Exception as e:
                        if len(errs) < 8:
                            errs.append(u"整组操作失败(%s): %s" % (gn, _txt(e)[:120]))
                    continue

                # 情况 B：批量删除 + 高重复冗余组（待删占比 >= 70%、需救出的独有项 <= 60 条、且不是主保留组）
                # -> 先把那少量独有接触克隆到主保留组，再 1 次 ch.Delete() 秒删整组！
                if (action == "delete" and primary_grp is not None and (ch is not primary_grp)
                        and len(kids_del) >= 30 and len(kids_keep) <= 60
                        and (float(len(kids_del)) / max(1, len(kids_all))) >= 0.70):
                    _progress(u"modify_contacts", u"正在将「%s」中 %d 条独有接触移入主组，随后整组秒删 %d 条重复…" % (gn, len(kids_keep), len(kids_del)), done=done, total=total)
                    rescue_ok = True
                    for (_, keep_cr) in kids_keep:
                        try:
                            _clone_contact_to_group(keep_cr, primary_grp)
                        except Exception as e_cl:
                            rescue_ok = False
                            if len(errs) < 8:
                                errs.append(u"救出独有接触失败(%s): %s" % (gn, _txt(e_cl)[:120]))
                            break
                    if rescue_ok:
                        try:
                            ch.Delete()
                            folded_groups.append(u"%s(救出%d条+整组删%d条)" % (gn, len(kids_keep), len(kids_del)))
                            done += len(kids_del)
                            for (coid_i, _) in kids_del:
                                oid_set.discard(coid_i)
                            _progress(u"modify_contacts", u"已整组秒删「%s」（救出 %d 条独有项），进度 %d/%d…" % (gn, len(kids_keep), done, total), done=done, total=total)
                        except Exception as e_dg:
                            if len(errs) < 8:
                                errs.append(u"整组秒删失败(%s): %s" % (gn, _txt(e_dg)[:120]))

            remaining = [x for x in remaining if x in oid_set]

    # 优化 2：剩余待删项按同父组每 80 条打包成 TreeGroupingFolder 后调用 DeleteTreeGroupAndChildren()（实测比逐条 Delete 快 ~27 倍！）
    if action == "delete" and len(remaining) >= 5 and (not cancelled):
        tree = _safe(ext.DataModel, "Tree", None)
        if tree is not None and hasattr(tree, "Group"):
            by_parent = {}
            unresolved = []
            for x in remaining:
                try:
                    obj = ext.DataModel.GetObjectById(int(x))
                    if obj is None:
                        continue
                    par = _safe(obj, "Parent", None)
                    poid = _safe(par, "ObjectId", None) if par is not None else None
                    if poid is not None:
                        by_parent.setdefault(int(poid), []).append((int(x), obj))
                    else:
                        unresolved.append(int(x))
                except Exception:
                    unresolved.append(int(x))
            still_left = list(unresolved)
            for poid, pairs in by_parent.items():
                if _cancelled():
                    cancelled = True
                    break
                for st_i in range(0, len(pairs), 80):
                    if _cancelled():
                        cancelled = True
                        break
                    chunk = pairs[st_i:st_i + 80]
                    if len(chunk) < 3:
                        for (cid, _) in chunk:
                            still_left.append(cid)
                        continue
                    try:
                        # 注意：切勿在 tree.Suspend() 内调用 DeleteTreeGroupAndChildren()，外部直接调用最快且零卡死
                        fld = tree.Group([o for (_, o) in chunk])
                        fld.DeleteTreeGroupAndChildren()
                        done += len(chunk)
                        _progress(u"modify_contacts", u"打包批量删除中（%d/%d）…" % (done, total), done=done, total=total)
                    except Exception as e_grp:
                        if len(errs) < 8:
                            errs.append(u"打包删除回退: %s" % _txt(e_grp)[:100])
                        for (cid, _) in chunk:
                            still_left.append(cid)
            remaining = still_left

    # 优化 2：剩余单项使用 Transaction() 分批（每批 40 条）+ Graphics.Suspend() 避免逐条重绘，并实时汇报进度与响应取消
    new_type = payload.get("contact_type") or u""
    friction = payload.get("friction")
    import System
    _progress(u"modify_contacts", u"正在执行 %s（%d/%d）…" % (action, done, total), done=done, total=total)
    g_susp = False
    try:
        if len(remaining) >= 5 and hasattr(ext.Graphics, "Suspend"):
            ext.Graphics.Suspend()
            g_susp = True
    except Exception:
        g_susp = False

    try:
        chunk_sz = 40
        for start in range(0, len(remaining), chunk_sz):
            if _cancelled():
                cancelled = True
                break
            chunk = remaining[start:start + chunk_sz]
            tx = _begin_tx()
            try:
                for x in chunk:
                    if _cancelled():
                        cancelled = True
                        break
                    try:
                        obj = ext.DataModel.GetObjectById(int(x))
                        if obj is None:
                            continue
                        if action == "suppress":
                            obj.Suppressed = True
                        elif action == "unsuppress":
                            obj.Suppressed = False
                        elif action == "delete":
                            obj.Delete()
                        elif action == "flip":
                            obj.FlipContactTarget()
                        elif action == "set_type":
                            if not new_type:
                                raise ValueError("missing contact_type")
                            cur_ct = obj.ContactType
                            obj.ContactType = System.Enum.Parse(type(cur_ct), str(new_type))
                            if str(new_type) == "Frictional" and friction is not None:
                                obj.FrictionCoefficient = float(friction)
                        else:
                            return {"ok": False, "error": u"未知动作: %s" % action}
                        done += 1
                    except Exception as e:
                        if len(errs) < 8:
                            errs.append(u"ID %s: %s" % (x, _txt(e)[:120]))
            finally:
                _end_tx(tx)
            _progress(u"modify_contacts", u"正在执行 %s（%d/%d）…" % (action, done, total), done=done, total=total)
    finally:
        if g_susp:
            try:
                ext.Graphics.ForceResume()
            except Exception:
                pass

    return {
        "ok": (done > 0 or not errs),
        "action": action,
        "done": done,
        "total": total,
        "folded_groups": folded_groups,
        "cancelled": cancelled,
        "errors": errs,
    }


def op_export_mech_3d(payload):
    """直接从 Mechanical GeoData 导出全部活跃几何体的高清三角面片与 B-Rep 特征边到二进制文件（MK3D 格式，单位 mm）"""
    import array as _arr
    import struct as _struct
    t0 = time.time()
    payload = payload or {}
    out_path = payload.get("out_path") or os.path.join(IPC_DIR, "mech_3d_%d.bin" % AGENT_PID)

    _progress(u"export_mech_3d", u"提取 Mechanical 3D 几何面片与特征边…")
    pos_arr = _arr.array("f")
    nrm_arr = _arr.array("f")
    tri_arr = _arr.array("I")
    edge_arr = _arr.array("f")

    bodies_meta = []
    ov_min = [1e18, 1e18, 1e18]
    ov_max = [-1e18, -1e18, -1e18]
    vert_cursor = 0
    tri_cursor = 0
    edge_seg_cursor = 0

    for b in _bodies():
        if _safe(b, "Suppressed", False):
            continue
        nm = _txt(_safe(b, "Name", u""))
        oid = _safe(b, "ObjectId", None)
        try:
            gb = b.GetGeoBody()
        except Exception:
            gb = None
        if gb is None:
            continue

        is_shell = (u"Sheet" in _txt(_safe(gb, "BodyType", u"")))
        b_tri_start = tri_cursor
        b_edge_start = edge_seg_cursor
        bx0 = by0 = bz0 = 1e18
        bx1 = by1 = bz1 = -1e18

        # 1. 遍历所有 GeoFace：解析 Points / Normals / Indices（多边形流 [n, i0, i1, ...]）
        try:
            faces = gb.Faces
            fcnt = faces.Count
        except Exception:
            faces = []
            fcnt = 0
        for fi in range(fcnt):
            try:
                f = faces[fi]
                pts = f.Points
                inds = f.Indices
                if pts is None or inds is None:
                    continue
                plen = len(pts)
                n_v = plen // 3
                if n_v < 3:
                    continue
                nrms = f.Normals
                has_n = (nrms is not None and len(nrms) == plen)
                base_v = vert_cursor
                for k in range(0, plen, 3):
                    vx = float(pts[k]) * 1000.0
                    vy = float(pts[k + 1]) * 1000.0
                    vz = float(pts[k + 2]) * 1000.0
                    pos_arr.append(vx)
                    pos_arr.append(vy)
                    pos_arr.append(vz)
                    if vx < bx0: bx0 = vx
                    if vx > bx1: bx1 = vx
                    if vy < by0: by0 = vy
                    if vy > by1: by1 = vy
                    if vz < bz0: bz0 = vz
                    if vz > bz1: bz1 = vz
                    if has_n:
                        nrm_arr.append(float(nrms[k]))
                        nrm_arr.append(float(nrms[k + 1]))
                        nrm_arr.append(float(nrms[k + 2]))
                    else:
                        nrm_arr.append(0.0)
                        nrm_arr.append(0.0)
                        nrm_arr.append(1.0)
                vert_cursor += n_v

                ilen = len(inds)
                p = 0
                while p < ilen:
                    nv_poly = int(inds[p])
                    p += 1
                    if nv_poly < 3 or (p + nv_poly) > ilen:
                        break
                    i0 = int(inds[p])
                    # 扇形三角化：兼容三角形(3)、四边形(4)及多边形
                    for m in range(1, nv_poly - 1):
                        i1 = int(inds[p + m])
                        i2 = int(inds[p + m + 1])
                        if i0 < n_v and i1 < n_v and i2 < n_v:
                            tri_arr.append(base_v + i0)
                            tri_arr.append(base_v + i1)
                            tri_arr.append(base_v + i2)
                            tri_cursor += 1
                    p += nv_poly
            except Exception:
                continue

        # 2. 遍历所有 GeoEdge：解析 B-Rep 特征边折线点
        try:
            edges = gb.Edges
            ecnt = edges.Count
        except Exception:
            edges = []
            ecnt = 0
        for ei in range(ecnt):
            try:
                e = edges[ei]
                epts = e.Points
                if epts is None:
                    continue
                elen = len(epts)
                if elen < 6:
                    continue
                for k in range(0, elen - 3, 3):
                    edge_arr.append(float(epts[k]) * 1000.0)
                    edge_arr.append(float(epts[k + 1]) * 1000.0)
                    edge_arr.append(float(epts[k + 2]) * 1000.0)
                    edge_arr.append(float(epts[k + 3]) * 1000.0)
                    edge_arr.append(float(epts[k + 4]) * 1000.0)
                    edge_arr.append(float(epts[k + 5]) * 1000.0)
                    edge_seg_cursor += 1
            except Exception:
                continue

        b_tri_cnt = tri_cursor - b_tri_start
        b_edge_cnt = edge_seg_cursor - b_edge_start
        if b_tri_cnt == 0 and b_edge_cnt == 0:
            continue
        if bx0 < ov_min[0]: ov_min[0] = bx0
        if by0 < ov_min[1]: ov_min[1] = by0
        if bz0 < ov_min[2]: ov_min[2] = bz0
        if bx1 > ov_max[0]: ov_max[0] = bx1
        if by1 > ov_max[1]: ov_max[1] = by1
        if bz1 > ov_max[2]: ov_max[2] = bz1

        bodies_meta.append({
            "name": nm,
            "oid": oid,
            "is_shell": is_shell,
            "tri_start": b_tri_start,
            "tri_count": b_tri_cnt,
            "edge_start": b_edge_start,
            "edge_count": b_edge_cnt,
            "bbox": [round(bx0, 1), round(by0, 1), round(bz0, 1), round(bx1, 1), round(by1, 1), round(bz1, 1)] if bx0 < bx1 else None,
        })

    if ov_min[0] > ov_max[0]:
        ov_min = [0.0, 0.0, 0.0]
        ov_max = [1000.0, 1000.0, 1000.0]

    header = {
        "format": "MK3D",
        "version": 1,
        "units": "mm",
        "overall_bbox": {"min": [round(x, 1) for x in ov_min], "max": [round(x, 1) for x in ov_max]},
        "vert_count": vert_cursor,
        "tri_count": tri_cursor,
        "edge_seg_count": edge_seg_cursor,
        "body_count": len(bodies_meta),
        "bodies": bodies_meta,
    }
    hdr_bytes = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad = (4 - (len(hdr_bytes) % 4)) % 4
    if pad:
        hdr_bytes = hdr_bytes + (" " * pad)

    tmp_p = out_path + ".tmp"
    fp = open(tmp_p, "wb")
    try:
        fp.write("MK3D")
        fp.write(_struct.pack("<I", len(hdr_bytes)))
        fp.write(hdr_bytes)
        pos_arr.tofile(fp)
        nrm_arr.tofile(fp)
        tri_arr.tofile(fp)
        edge_arr.tofile(fp)
    finally:
        fp.close()
    if os.path.isfile(out_path):
        os.remove(out_path)
    os.rename(tmp_p, out_path)

    return {
        "ok": True,
        "path": out_path,
        "bytes": os.path.getsize(out_path),
        "body_count": len(bodies_meta),
        "vert_count": vert_cursor,
        "tri_count": tri_cursor,
        "edge_seg_count": edge_seg_cursor,
        "elapsed_s": round(time.time() - t0, 2),
    }


# ============================================================================
#  第 5 步：求解前体检/修复、参数与体积守恒静液压力、特定面域后处理提取
# ============================================================================
def _q_float(val, default=None):
    """把 Mechanical Quantity / 字符串解析成 float（取首段数值）"""
    if val is None:
        return default
    try:
        if isinstance(val, (int, float)):
            return float(val)
    except Exception:
        pass
    try:
        v = getattr(val, "Value", None)
        if v is not None:
            return float(v)
    except Exception:
        pass
    s = _txt(val).strip()
    if not s:
        return default
    try:
        tok = s.split()[0]
        return float(tok)
    except Exception:
        return default


def _get_analysis(payload=None):
    model = _model()
    ans = list(_safe(model, "Analyses", []) or [])
    if not ans:
        return None
    idx = 0
    try:
        idx = int((payload or {}).get("analysis_idx") or 0)
    except Exception:
        idx = 0
    if idx < 0 or idx >= len(ans):
        idx = 0
    return ans[idx]


def _make_geo_sel(ext, ids_list):
    s = ext.SelectionManager.CreateSelectionInfo(_sel_enum())
    clean = []
    seen = set()
    for v in (ids_list or []):
        iv = int(v)
        if iv not in seen:
            seen.add(iv)
            clean.append(iv)
    try:
        from System.Collections.Generic import List as _NetList
        nl = _NetList[int]()
        for v in clean:
            nl.Add(v)
        s.Ids = nl
    except Exception:
        s.Ids = clean
    return s, clean


def _face_normal_unit(face):
    try:
        n = face.NormalAtParam(0.5, 0.5)
        nx, ny, nz = float(n[0]), float(n[1]), float(n[2])
        ln = (nx * nx + ny * ny + nz * nz) ** 0.5
        if ln > 1e-12:
            return (nx / ln, ny / ln, nz / ln)
    except Exception:
        pass
    return None


def _ids_bbox_mm(gd, ids_list):
    """计算一组 GeoEntity Id 的总包围盒（mm）"""
    x0 = y0 = z0 = 1e30
    x1 = y1 = z1 = -1e30
    ok = False
    for eid in (ids_list or []):
        try:
            ent = gd.GeoEntityById(int(eid))
            if ent is None:
                continue
            bb = ent.GetBoundingBox()
            if bb and len(bb) >= 6:
                bx0, by0, bz0 = float(bb[0]) * 1000.0, float(bb[1]) * 1000.0, float(bb[2]) * 1000.0
                bx1, by1, bz1 = float(bb[3]) * 1000.0, float(bb[4]) * 1000.0, float(bb[5]) * 1000.0
                if bx0 < x0: x0 = bx0
                if by0 < y0: y0 = by0
                if bz0 < z0: z0 = bz0
                if bx1 > x1: x1 = bx1
                if by1 > y1: y1 = by1
                if bz1 > z1: z1 = bz1
                ok = True
        except Exception:
            continue
    if not ok:
        return None
    return [round(x0, 2), round(y0, 2), round(z0, 2), round(x1, 2), round(y1, 2), round(z1, 2)]


def _read_load_comp_mm_s2(comp_obj):
    """读取 Acceleration / HydrostaticPressure 分量（统一转 mm/s^2）"""
    if comp_obj is None:
        return 0.0
    try:
        out = getattr(comp_obj, "Output", None)
        if out is not None:
            cnt = int(getattr(out, "DiscreteValueCount", 0) or 0)
            if cnt > 0:
                q = out.GetDiscreteValue(cnt - 1)
                val = _q_float(q, 0.0)
                qs = _txt(q).lower()
                if u"[m " in qs or (u"[m/" in qs and u"[mm" not in qs):
                    val = val * 1000.0
                return round(val, 4)
    except Exception:
        pass
    return round(_q_float(comp_obj, 0.0) or 0.0, 4)


def _write_load_comp_mm_s2(comp_obj, val_mm_s2):
    """写入 Acceleration / HydrostaticPressure 分量（恒定斜坡表只改末行 cnt-1）"""
    out = getattr(comp_obj, "Output", None)
    if out is None:
        raise Exception(u"无法访问载荷分量 Output 表")
    cnt = int(getattr(out, "DiscreteValueCount", 0) or 0)
    idx = (cnt - 1) if cnt > 0 else 0
    # 检测原单位（mm s^-2 或 m s^-2）
    unit = u"mm s^-2"
    v_write = float(val_mm_s2)
    try:
        if cnt > 0:
            q0 = _txt(out.GetDiscreteValue(idx)).lower()
            if (u"[m " in q0 or u"[m/" in q0) and u"mm" not in q0:
                unit = u"m s^-2"
                v_write = float(val_mm_s2) / 1000.0
    except Exception:
        pass
    out.SetDiscreteValue(idx, Quantity(u"%g [%s]" % (v_write, unit)))


def _all_unique_bodies(model):
    """遍历 Geometry 获取去重后的 Body 对象列表（按 ObjectId 去重）"""
    out = []
    seen = set()
    geom = _safe(model, "Geometry", None)
    if geom is None:
        return out

    def _walk(nd, folder=u""):
        for ch in list(_safe(nd, "Children", []) or []):
            cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
            if cat == u"Body":
                oid = int(_safe(ch, "ObjectId", 0) or 0)
                if oid and oid not in seen:
                    seen.add(oid)
                    out.append((ch, folder))
            else:
                nm = _txt(_safe(ch, "Name", u""))
                sub_f = nm if (u"Folder" in cat or u"Part" in cat) else folder
                _walk(ch, sub_f)

    _walk(geom, u"")
    return out


def _project_name_from_wdir(wdir):
    if not wdir:
        return u""
    try:
        parts = wdir.replace(u"/", u"\\").split(u"\\")
        for p in parts:
            if p.endswith(u"_files"):
                return p[:-6]
    except Exception:
        pass
    return u""


def _compute_volume_conserving_surface(bbox_mm, h_static_mm, ax, ay, az):
    """
    体积守恒自由液面计算（严格遵循 ANSYS 2022 R1 ACEL 符号铁律）：
      - 重力向下(-Z) -> az > 0
      - 惯性力推向 +X -> ax < 0 (空气聚在 -X 上角 Xmin)
      - 惯性力推向 -X -> ax > 0 (空气聚在 +X 上角 Xmax)
      - 惯性力推向 +Y -> ay < 0 (空气聚在 -Y 上角 Ymin)
      - 惯性力推向 -Y -> ay > 0 (空气聚在 +Y 上角 Ymax)
    返回 (x0, y0, z0, info_dict)
    """
    xmin, ymin, zmin, xmax, ymax, zmax = [float(x) for x in bbox_mm]
    H = max(zmax - zmin, 1.0)
    Lx = max(xmax - xmin, 1.0)
    Ly = max(ymax - ymin, 1.0)
    cx = 0.5 * (xmin + xmax)
    cy = 0.5 * (ymin + ymax)
    h_st = max(0.01 * H, min(H, float(h_static_mm)))
    h_air = max(0.0, H - h_st)

    ax_f, ay_f, az_f = float(ax), float(ay), float(az)
    ah_x, ah_y = abs(ax_f), abs(ay_f)
    if (ah_x < 1e-3 and ah_y < 1e-3) or abs(az_f) < 1e-3:
        z0 = zmin + h_st
        return (round(cx, 2), round(cy, 2), round(z0, 2), {
            "branch": u"vertical_flat",
            "H_mm": round(H, 2), "h_static_mm": round(h_st, 2), "h_air_mm": round(h_air, 2),
            "Lx_mm": round(Lx, 2), "Ly_mm": round(Ly, 2),
        })

    # 选择主导水平方向（支持单向水平及双轴倾斜近似）
    az_pos = abs(az_f)
    use_x = (ah_x >= ah_y)
    a_dom = ax_f if use_x else ay_f
    ah = ah_x if use_x else ah_y
    L = Lx if use_x else Ly
    c_min = xmin if use_x else ymin
    c_max = xmax if use_x else ymax
    c_mid = 0.5 * (c_min + c_max)
    k = ah / az_pos  # tan(theta) = a_h / a_z
    # 惯性力方向符号：a_dom < 0 表示惯性力推向 +axis -> 气隙在 c_min 上角 (+1)
    # a_dom > 0 表示惯性力推向 -axis -> 气隙在 c_max 上角 (-1)
    push_pos = (a_dom < 0.0)
    A_air = h_air * L
    A_liq = h_st * L

    branch = u"corner_triangle"
    w_air_top = (2.0 * A_air / k) ** 0.5 if (k > 1e-9 and A_air > 0.0) else 0.0
    h_drop = k * w_air_top

    if h_air <= 1e-6:
        # 满罐无气隙
        coord0 = c_min if push_pos else c_max
        z0 = zmax
        branch = u"full_tank"
    elif w_air_top <= L and h_drop <= H:
        # 情形 1：后上角直角三角形气隙（最常见高充装海运工况）
        coord0 = (c_min + w_air_top) if push_pos else (c_max - w_air_top)
        z0 = zmax
        branch = u"corner_triangle"
    elif w_air_top > L and (k * L) <= H and (h_st + 0.5 * k * L) <= H and (h_st - 0.5 * k * L) >= 0.0:
        # 情形 2：斜液面横贯前后壁，不触顶也不触底 -> 必过中点 (c_mid, zmin + h_st)
        coord0 = c_mid
        z0 = zmin + h_st
        branch = u"mid_trapezoid"
    elif A_liq >= 0.5 * H * H / k:
        # 情形 3：斜液面同时切过顶面与底面（全高梯形）
        w_air_roof = (A_air / H) + 0.5 * H / k
        w_air_roof = max(0.0, min(L, w_air_roof))
        coord0 = (c_min + w_air_roof) if push_pos else (c_max - w_air_roof)
        z0 = zmax
        branch = u"full_height_trapezoid"
    else:
        # 情形 4：低充装小液体三角形聚在前下角
        w_liq_bot = (2.0 * A_liq / k) ** 0.5
        w_liq_bot = max(0.0, min(L, w_liq_bot))
        coord0 = (c_max - w_liq_bot) if push_pos else (c_min + w_liq_bot)
        z0 = zmin
        branch = u"bottom_triangle"

    x0 = coord0 if use_x else cx
    y0 = cy if use_x else coord0
    return (round(x0, 2), round(y0, 2), round(z0, 2), {
        "branch": branch,
        "axis": u"X" if use_x else u"Y",
        "slope_k": round(k, 4),
        "w_air_mm": round(w_air_top, 2),
        "H_mm": round(H, 2), "h_static_mm": round(h_st, 2), "h_air_mm": round(h_air, 2),
        "Lx_mm": round(Lx, 2), "Ly_mm": round(Ly, 2),
    })


def op_solve_audit(payload):
    """第 5 步：求解前全面体检（分析设置/载荷/非线性接触双面与阻尼/底板多面/UnderDefined/材料与反力）"""
    t0 = time.time()
    ext = _extapi()
    model = _model()
    gd = _safe(ext.DataModel, "GeoData", None)
    an = _get_analysis(payload)
    if an is None:
        return {"ok": False, "error": u"当前模型中没有 Static Structural 分析节点"}

    wdir = _txt(_safe(an, "WorkingDir", u""))
    proj_name = _project_name_from_wdir(wdir)

    # 1. Analysis Settings + Solution Information
    aset = _safe(an, "AnalysisSettings", None)
    sol = _safe(an, "Solution", None)
    sol_info = _safe(sol, "SolutionInformation", None) if sol is not None else None
    settings = {}
    if aset is not None:
        settings["solver_type"] = _txt(_safe(aset, "SolverType", u""))
        settings["large_deflection"] = bool(_safe(aset, "LargeDeflection", False))
        settings["define_by"] = _txt(_safe(aset, "DefineBy", u""))
        settings["weak_springs"] = _txt(_safe(aset, "WeakSprings", u""))
        settings["number_of_steps"] = int(_safe(aset, "NumberOfSteps", 1) or 1)
        try:
            settings["auto_time_stepping"] = _txt(aset.GetAutomaticTimeStepping(1))
        except Exception:
            settings["auto_time_stepping"] = _txt(_safe(aset, "AutomaticTimeStepping", u""))
        for key, fn_nm, prop_nm in (
            ("initial_substeps", "GetInitialSubsteps", "InitialSubsteps"),
            ("min_substeps", "GetMinimumSubsteps", "MinimumSubsteps"),
            ("max_substeps", "GetMaximumSubsteps", "MaximumSubsteps"),
        ):
            val = None
            try:
                val = int(getattr(aset, fn_nm)(1))
            except Exception:
                try:
                    val = int(_safe(aset, prop_nm, 0) or 0)
                except Exception:
                    val = 0
            settings[key] = val
    nr_res = 0
    if sol_info is not None:
        try:
            nr_res = int(_safe(sol_info, "NewtonRaphsonResiduals", 0) or 0)
        except Exception:
            nr_res = 0
    settings["nr_residuals"] = nr_res

    # 2. Loads (Acceleration / EarthGravity / HydrostaticPressure / FixedSupport)
    loads = []
    for ch in list(_safe(an, "Children", []) or []):
        cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
        if cat in (u"Acceleration", u"HydrostaticPressure", u"FixedSupport") or (u"Gravity" in cat):
            ld = {
                "oid": int(_safe(ch, "ObjectId", 0) or 0),
                "name": _txt(_safe(ch, "Name", u"")),
                "cat": cat,
                "suppressed": bool(_safe(ch, "Suppressed", False)),
                "state": _txt(_safe(ch, "ObjectState", u"")),
            }
            if cat == u"Acceleration":
                ld["define_by"] = _txt(_safe(ch, "DefineBy", u""))
                ld["ax"] = _read_load_comp_mm_s2(_safe(ch, "XComponent", None))
                ld["ay"] = _read_load_comp_mm_s2(_safe(ch, "YComponent", None))
                ld["az"] = _read_load_comp_mm_s2(_safe(ch, "ZComponent", None))
            elif u"Gravity" in cat:
                ld["direction"] = _txt(_safe(ch, "Direction", u""))
            elif cat == u"HydrostaticPressure":
                rho_raw = _q_float(_safe(ch, "FluidDensity", None), 0.0) or 0.0
                rho_s = _txt(_safe(ch, "FluidDensity", u"")).lower()
                if u"mm" in rho_s and rho_raw < 0.01:
                    rho_kg_m3 = round(rho_raw * 1e9, 2)
                else:
                    rho_kg_m3 = round(rho_raw, 2)
                ld["rho_kg_m3"] = rho_kg_m3
                ld["x0"] = round(_mm_value(_safe(ch, "XCoordinate", u"0 [mm]")), 2)
                ld["y0"] = round(_mm_value(_safe(ch, "YCoordinate", u"0 [mm]")), 2)
                ld["z0"] = round(_mm_value(_safe(ch, "ZCoordinate", u"0 [mm]")), 2)
                ld["ax"] = _read_load_comp_mm_s2(_safe(ch, "XComponent", None))
                ld["ay"] = _read_load_comp_mm_s2(_safe(ch, "YComponent", None))
                ld["az"] = _read_load_comp_mm_s2(_safe(ch, "ZComponent", None))
                loc = _safe(ch, "Location", None)
                lids = [int(x) for x in list(_safe(loc, "Ids", []) or [])] if loc is not None else []
                ld["face_count"] = len(lids)
                ld["cavity_bbox"] = _ids_bbox_mm(gd, lids) if (gd is not None and lids) else None
            loads.append(ld)

    # 3. Contacts Audit: light=True 时仅采集接触名映射（用于 file.cnd 显示中文名），跳过耗时法向扫描
    light_mode = bool((payload or {}).get("light", False))
    contacts2 = []
    bonded_checks = []
    contact_name_map = {}
    conns = _safe(model, "Connections", None)

    def _side_normals(ids_list):
        ns = []
        horiz = 0
        non_horiz = 0
        if gd is None:
            return ns, horiz, non_horiz
        for eid in ids_list:
            try:
                ent = gd.GeoEntityById(int(eid))
                if ent is None:
                    continue
                n = _face_normal_unit(ent)
                if n is not None:
                    ns.append(n)
                    if abs(n[2]) >= 0.9:
                        horiz += 1
                    else:
                        non_horiz += 1
            except Exception:
                continue
        return ns, horiz, non_horiz

    def _min_pair_dot(ns):
        if len(ns) < 2:
            return 1.0
        # 限制采样上限防止超大面数耗时
        sample = ns[:80]
        md = 1.0
        m = len(sample)
        for i in range(m):
            a = sample[i]
            for j in range(i + 1, m):
                b = sample[j]
                d = a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
                if d < md:
                    md = d
                    if md < -0.98:
                        return md
        return md

    def _walk_conns(nd, grp_name=u""):
        for ch in list(_safe(nd, "Children", []) or []):
            cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
            if u"ConnectionGroup" in cat or u"roupingFolder" in cat:
                if _safe(ch, "Suppressed", False):
                    continue
                gn = _txt(_safe(ch, "Name", u"")) if u"ConnectionGroup" in cat else grp_name
                _walk_conns(ch, gn)
            elif u"ContactRegion" in cat:
                oid = int(_safe(ch, "ObjectId", 0) or 0)
                nm = _txt(_safe(ch, "Name", u""))
                ct = _txt(_safe(ch, "ContactType", u""))
                sup = bool(_safe(ch, "Suppressed", False))
                contact_name_map[str(oid)] = {"name": nm, "group": grp_name, "type": ct, "suppressed": sup}
                if sup or light_mode:
                    continue
                sloc = _safe(ch, "SourceLocation", None)
                tloc = _safe(ch, "TargetLocation", None)
                sids = [int(x) for x in list(_safe(sloc, "Ids", []) or [])] if sloc is not None else []
                tids = [int(x) for x in list(_safe(tloc, "Ids", []) or [])] if tloc is not None else []

                if ct in (u"Frictionless", u"Frictional", u"Rough"):
                    sns, _, _ = _side_normals(sids)
                    tns, _, _ = _side_normals(tids)
                    md_s = round(_min_pair_dot(sns), 3)
                    md_t = round(_min_pair_dot(tns), 3)
                    ds_s = (md_s < -0.9)
                    ds_t = (md_t < -0.9)
                    damp = _q_float(_safe(ch, "StabilizationDampingFactor", 0.0), 0.0) or 0.0
                    pin_mm = round(_mm_value(_safe(ch, "PinballRadius", u"0 [mm]")), 2)
                    issues = []
                    if ds_s or ds_t:
                        issues.append(u"double_sided")
                    if damp > 1e-9:
                        issues.append(u"damping")
                    contacts2.append({
                        "oid": oid, "name": nm, "group": grp_name, "type": ct,
                        "src_cnt": len(sids), "tgt_cnt": len(tids),
                        "pinball_mm": pin_mm, "damping": round(damp, 4),
                        "double_sided_src": ds_s, "double_sided_tgt": ds_t,
                        "double_sided": (ds_s or ds_t),
                        "min_dot_src": md_s, "min_dot_tgt": md_t,
                        "has_damping": (damp > 1e-9),
                        "issues": issues,
                    })
                elif ct == u"Bonded":
                    # 仅对多面 Bonded 或含底板/钢壳关键词的重点承力接触做水平/非水平残留检查
                    is_key = (len(sids) >= 4 or len(tids) >= 4 or u"底板" in nm or u"SteelJacket" in nm)
                    if is_key and (len(sids) + len(tids) >= 2):
                        _, sh, snh = _side_normals(sids)
                        _, th, tnh = _side_normals(tids)
                        has_mix_s = (sh > 0 and snh > 0)
                        has_mix_t = (th > 0 and tnh > 0)
                        if has_mix_s or has_mix_t or (u"底板" in nm and u"SteelJacket" in nm):
                            bonded_checks.append({
                                "oid": oid, "name": nm, "group": grp_name,
                                "src_cnt": len(sids), "tgt_cnt": len(tids),
                                "src_horiz": sh, "src_non_horiz": snh,
                                "tgt_horiz": th, "tgt_non_horiz": tnh,
                                "non_horiz_total": (snh if has_mix_s else 0) + (tnh if has_mix_t else 0),
                                "has_mixed_side": (has_mix_s or has_mix_t),
                                "is_bottom_tank": (u"底板" in nm and u"SteelJacket" in nm),
                            })

    if conns is not None:
        _walk_conns(conns, u"")
    bonded_checks.sort(key=lambda x: (not x["is_bottom_tank"], -x["non_horiz_total"], x["oid"]))

    # 4. UnderDefined full-tree scan
    under_defined = []

    def _walk_ud(obj, path=u""):
        try:
            if _safe(obj, "Suppressed", False):
                return
            st = _txt(_safe(obj, "ObjectState", u""))
            nm = _txt(_safe(obj, "Name", u""))
            cur = (path + u"/" + nm) if path else nm
            if u"UnderDefined" in st:
                under_defined.append({
                    "oid": int(_safe(obj, "ObjectId", 0) or 0),
                    "name": nm, "path": cur, "state": st,
                    "cat": _txt(_safe(obj, "DataModelObjectCategory", u"")),
                })
            for ch in list(_safe(obj, "Children", []) or []):
                _walk_ud(ch, cur)
        except Exception:
            pass

    _walk_ud(model, u"")

    # 5. Materials & Body Mass Summary + Group-Material quick map
    mat_map = {}
    grp_map = {}
    bodies_list = []
    total_mass_kg = 0.0
    for b, folder in _all_unique_bodies(model):
        if _safe(b, "Suppressed", False):
            continue
        boid = int(_safe(b, "ObjectId", 0) or 0)
        bnm = _txt(_safe(b, "Name", u""))
        mat = _txt(_safe(b, "Material", u"")) or u"未指定"
        m_val = _q_float(_safe(b, "Mass", 0.0), 0.0) or 0.0
        ms = _txt(_safe(b, "Mass", u"")).lower()
        if u"[t]" in ms or u"tonne" in ms:
            m_val = m_val * 1000.0
        elif u"[g]" in ms and u"kg" not in ms:
            m_val = m_val / 1000.0
        total_mass_kg += m_val
        rec = mat_map.get(mat)
        if rec is None:
            rec = {"material": mat, "count": 0, "mass_kg": 0.0}
            mat_map[mat] = rec
        rec["count"] += 1
        rec["mass_kg"] += m_val

        gkey = folder or u"(未分组)"
        grec = grp_map.get(gkey)
        if grec is None:
            grec = {"group": gkey, "count": 0, "mass_kg": 0.0, "materials": {}, "body_oids": []}
            grp_map[gkey] = grec
        grec["count"] += 1
        grec["mass_kg"] += m_val
        grec["materials"][mat] = grec["materials"].get(mat, 0) + 1
        grec["body_oids"].append(boid)
        bodies_list.append({"oid": boid, "name": bnm, "group": gkey, "material": mat, "mass_kg": round(m_val, 2)})

    materials_summary = []
    for rec in sorted(mat_map.values(), key=lambda x: -x["mass_kg"]):
        rec["mass_kg"] = round(rec["mass_kg"], 2)
        materials_summary.append(rec)

    groups_materials = []
    for grec in sorted(grp_map.values(), key=lambda x: -x["mass_kg"]):
        grec["mass_kg"] = round(grec["mass_kg"], 2)
        groups_materials.append(grec)

    avail_mats = []
    try:
        mats_nd = _safe(model, "Materials", None)
        if mats_nd is not None:
            for mc in list(_safe(mats_nd, "Children", []) or []):
                mn = _txt(_safe(mc, "Name", u""))
                if mn:
                    avail_mats.append(mn)
    except Exception:
        pass

    # 6. Solution state + Force Reactions + Existing Results
    sol_state = _txt(_safe(sol, "ObjectState", u"")) if sol is not None else u""
    sol_status = _txt(_safe(sol, "Status", u"")) if sol is not None else u""
    force_reactions = []
    results_list = []
    if sol is not None:
        for sc in list(_safe(sol, "Children", []) or []):
            cat = _txt(_safe(sc, "DataModelObjectCategory", u""))
            soid = int(_safe(sc, "ObjectId", 0) or 0)
            snm = _txt(_safe(sc, "Name", u""))
            sst = _txt(_safe(sc, "ObjectState", u""))
            if cat == u"ForceReaction":
                force_reactions.append({
                    "oid": soid, "name": snm, "state": sst,
                    "fx_N": round(_q_float(_safe(sc, "XAxis", 0.0), 0.0) or 0.0, 2),
                    "fy_N": round(_q_float(_safe(sc, "YAxis", 0.0), 0.0) or 0.0, 2),
                    "fz_N": round(_q_float(_safe(sc, "ZAxis", 0.0), 0.0) or 0.0, 2),
                    "total_N": round(_q_float(_safe(sc, "Total", 0.0), 0.0) or 0.0, 2),
                })
            elif cat in (u"EquivalentStress", u"TotalDeformation", u"DirectionalDeformation"):
                loc = _safe(sc, "Location", None)
                lcnt = len(list(_safe(loc, "Ids", []) or [])) if loc is not None else 0
                results_list.append({
                    "oid": soid, "name": snm, "cat": cat, "state": sst,
                    "max_str": _txt(_safe(sc, "Maximum", u"")),
                    "min_str": _txt(_safe(sc, "Minimum", u"")),
                    "max_val": _q_float(_safe(sc, "Maximum", None), None),
                    "min_val": _q_float(_safe(sc, "Minimum", None), None),
                    "scope_cnt": lcnt,
                })

    return {
        "ok": True,
        "pid": AGENT_PID,
        "working_dir": wdir,
        "project_name": proj_name,
        "analysis_name": _txt(_safe(an, "Name", u"")),
        "analysis_oid": int(_safe(an, "ObjectId", 0) or 0),
        "sol_state": sol_state,
        "sol_status": sol_status,
        "analysis_settings": settings,
        "loads": loads,
        "contacts2": contacts2,
        "bonded_checks": bonded_checks,
        "under_defined": under_defined,
        "total_mass_kg": round(total_mass_kg, 2),
        "total_weight_N": round(total_mass_kg * 9.80665, 2),
        "materials_summary": materials_summary,
        "groups_materials": groups_materials,
        "available_materials": avail_mats,
        "bodies": bodies_list,
        "force_reactions": force_reactions,
        "results": results_list,
        "contact_name_map": contact_name_map,
        "elapsed_s": round(time.time() - t0, 2),
    }


def op_solve_fix_contacts(payload):
    """第 5 步：一键修复非线性接触双面、清零阻尼、清理 Bonded 非水平侧面"""
    payload = payload or {}
    action = str(payload.get("action") or "")
    oids = [int(x) for x in (payload.get("oids") or []) if x is not None]
    ext = _extapi()
    model = _model()
    gd = _safe(ext.DataModel, "GeoData", None)

    def _iter_all_crs():
        out = []
        conns = _safe(model, "Connections", None)
        if conns is None:
            return out
        def _w(nd):
            for ch in list(_safe(nd, "Children", []) or []):
                cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
                if u"ConnectionGroup" in cat or u"roupingFolder" in cat:
                    if not _safe(ch, "Suppressed", False):
                        _w(ch)
                elif u"ContactRegion" in cat and not _safe(ch, "Suppressed", False):
                    out.append(ch)
        _w(conns)
        return out

    targets = []
    if oids:
        for x in oids:
            obj = ext.DataModel.GetObjectById(int(x))
            if obj is not None:
                targets.append(obj)
    else:
        targets = _iter_all_crs()

    fixed = []
    skipped = []
    errors = []

    if action == "zero_damping":
        for cr in targets:
            try:
                ct = _txt(_safe(cr, "ContactType", u""))
                if not oids and ct not in (u"Frictionless", u"Frictional", u"Rough"):
                    continue
                d = _q_float(_safe(cr, "StabilizationDampingFactor", 0.0), 0.0) or 0.0
                if d > 1e-9 or oids:
                    cr.StabilizationDampingFactor = 0.0
                    fixed.append({"oid": int(cr.ObjectId), "name": _txt(cr.Name), "old_damping": round(d, 4), "new_damping": 0.0})
            except Exception as e:
                errors.append(u"%s: %s" % (_txt(_safe(cr, "Name", u"")), _txt(e)[:120]))
        return {"ok": True, "action": action, "fixed_count": len(fixed), "fixed": fixed, "errors": errors}

    if action == "fix_double_sided":
        if gd is None:
            return {"ok": False, "error": u"无法访问 GeoData"}
        for cr in targets:
            try:
                ct = _txt(_safe(cr, "ContactType", u""))
                if not oids and ct not in (u"Frictionless", u"Frictional", u"Rough"):
                    continue
                sloc = _safe(cr, "SourceLocation", None)
                tloc = _safe(cr, "TargetLocation", None)
                sids = [int(x) for x in list(_safe(sloc, "Ids", []) or [])] if sloc is not None else []
                tids = [int(x) for x in list(_safe(tloc, "Ids", []) or [])] if tloc is not None else []
                if not sids or not tids:
                    continue
                # 计算 Source 面积加权平均法向 s_n
                sx = sy = sz = 0.0
                for eid in sids:
                    ent = gd.GeoEntityById(eid)
                    n = _face_normal_unit(ent) if ent is not None else None
                    if n is not None:
                        w = float(_safe(ent, "Area", 1.0) or 1.0)
                        sx += n[0] * w; sy += n[1] * w; sz += n[2] * w
                sn_len = (sx * sx + sy * sy + sz * sz) ** 0.5
                if sn_len < 1e-12:
                    skipped.append({"oid": int(cr.ObjectId), "name": _txt(cr.Name), "reason": u"Source 平均法向退化（可能 Source 自身双面抵消），跳过"})
                    continue
                sn = (sx / sn_len, sy / sn_len, sz / sn_len)
                # 检查 Target 是否存在双面（点积 < -0.9）
                tns = []
                keep_tids = []
                for eid in tids:
                    ent = gd.GeoEntityById(eid)
                    n = _face_normal_unit(ent) if ent is not None else None
                    if n is not None:
                        tns.append(n)
                        dot_v = sn[0] * n[0] + sn[1] * n[1] + sn[2] * n[2]
                        if dot_v < -0.5:
                            keep_tids.append(eid)
                has_ds = False
                for i in range(min(len(tns), 80)):
                    for j in range(i + 1, min(len(tns), 80)):
                        if (tns[i][0] * tns[j][0] + tns[i][1] * tns[j][1] + tns[i][2] * tns[j][2]) < -0.9:
                            has_ds = True
                            break
                    if has_ds:
                        break
                if not has_ds and not oids:
                    continue
                if not keep_tids:
                    skipped.append({"oid": int(cr.ObjectId), "name": _txt(cr.Name), "reason": u"过滤后目标面为 0（安全跳过，避免清空接触）"})
                    continue
                if len(keep_tids) == len(tids):
                    skipped.append({"oid": int(cr.ObjectId), "name": _txt(cr.Name), "reason": u"所有目标面均满足迎向条件，无需修改"})
                    continue
                sel_new, clean_t = _make_geo_sel(ext, keep_tids)
                cr.TargetLocation = sel_new
                fixed.append({
                    "oid": int(cr.ObjectId), "name": _txt(cr.Name),
                    "old_tgt": len(tids), "new_tgt": len(clean_t),
                })
            except Exception as e:
                errors.append(u"%s: %s" % (_txt(_safe(cr, "Name", u"")), _txt(e)[:120]))
        return {"ok": True, "action": action, "fixed_count": len(fixed), "fixed": fixed, "skipped": skipped, "errors": errors}

    if action == "clean_bonded_non_horiz":
        if gd is None:
            return {"ok": False, "error": u"无法访问 GeoData"}
        if not oids:
            return {"ok": False, "error": u"请指定要清理的 Bonded 接触 OID"}
        nz_tol = float(payload.get("nz_tol") or 0.9)
        for cr in targets:
            try:
                sloc = _safe(cr, "SourceLocation", None)
                tloc = _safe(cr, "TargetLocation", None)
                sids = [int(x) for x in list(_safe(sloc, "Ids", []) or [])] if sloc is not None else []
                tids = [int(x) for x in list(_safe(tloc, "Ids", []) or [])] if tloc is not None else []
                s_keep = []
                for eid in sids:
                    ent = gd.GeoEntityById(eid)
                    n = _face_normal_unit(ent) if ent is not None else None
                    if n is not None and abs(n[2]) >= nz_tol:
                        s_keep.append(eid)
                t_keep = []
                for eid in tids:
                    ent = gd.GeoEntityById(eid)
                    n = _face_normal_unit(ent) if ent is not None else None
                    if n is not None and abs(n[2]) >= nz_tol:
                        t_keep.append(eid)
                changed = False
                if s_keep and len(s_keep) < len(sids):
                    sel_s, _ = _make_geo_sel(ext, s_keep)
                    cr.SourceLocation = sel_s
                    changed = True
                if t_keep and len(t_keep) < len(tids):
                    sel_t, _ = _make_geo_sel(ext, t_keep)
                    cr.TargetLocation = sel_t
                    changed = True
                if changed:
                    fixed.append({
                        "oid": int(cr.ObjectId), "name": _txt(cr.Name),
                        "old_src": len(sids), "new_src": len(s_keep) if (s_keep and len(s_keep) < len(sids)) else len(sids),
                        "old_tgt": len(tids), "new_tgt": len(t_keep) if (t_keep and len(t_keep) < len(tids)) else len(tids),
                    })
                else:
                    skipped.append({"oid": int(cr.ObjectId), "name": _txt(cr.Name), "reason": u"无需清理或保留水平面为空"})
            except Exception as e:
                errors.append(u"%s: %s" % (_txt(_safe(cr, "Name", u"")), _txt(e)[:120]))
        return {"ok": True, "action": action, "fixed_count": len(fixed), "fixed": fixed, "skipped": skipped, "errors": errors}

    return {"ok": False, "error": u"不支持的修复动作: %s" % action}


def op_solve_set_params(payload):
    """第 5 步：修改 AnalysisSettings、Acceleration 与体积守恒 HydrostaticPressure"""
    payload = payload or {}
    ext = _extapi()
    gd = _safe(ext.DataModel, "GeoData", None)
    an = _get_analysis(payload)
    if an is None:
        return {"ok": False, "error": u"未找到 Static Structural 分析节点"}

    import System
    applied = []
    errors = []

    # 1. Analysis Settings
    aset_in = payload.get("analysis_settings")
    if isinstance(aset_in, dict) and aset_in:
        aset = _safe(an, "AnalysisSettings", None)
        sol = _safe(an, "Solution", None)
        if aset is not None:
            if "solver_type" in aset_in and aset_in["solver_type"]:
                try:
                    cur = _safe(aset, "SolverType", None)
                    aset.SolverType = System.Enum.Parse(type(cur), str(aset_in["solver_type"]))
                    applied.append(u"SolverType=%s" % aset_in["solver_type"])
                except Exception as e:
                    errors.append(u"SolverType: %s" % _txt(e)[:100])
            if "large_deflection" in aset_in and aset_in["large_deflection"] is not None:
                try:
                    aset.LargeDeflection = bool(aset_in["large_deflection"])
                    applied.append(u"LargeDeflection=%s" % bool(aset_in["large_deflection"]))
                except Exception as e:
                    errors.append(u"LargeDeflection: %s" % _txt(e)[:100])
            if "weak_springs" in aset_in and aset_in["weak_springs"]:
                try:
                    cur = _safe(aset, "WeakSprings", None)
                    aset.WeakSprings = System.Enum.Parse(type(cur), str(aset_in["weak_springs"]))
                    applied.append(u"WeakSprings=%s" % aset_in["weak_springs"])
                except Exception as e:
                    errors.append(u"WeakSprings: %s" % _txt(e)[:100])
            if "auto_time_stepping" in aset_in and aset_in["auto_time_stepping"]:
                try:
                    cur = aset.GetAutomaticTimeStepping(1)
                    ev = System.Enum.Parse(type(cur), str(aset_in["auto_time_stepping"]))
                    try:
                        aset.SetAutomaticTimeStepping(1, ev)
                    except Exception:
                        aset.AutomaticTimeStepping = ev
                    applied.append(u"AutoTimeStepping=%s" % aset_in["auto_time_stepping"])
                except Exception as e:
                    errors.append(u"AutoTimeStepping: %s" % _txt(e)[:100])
            for k, fn_set, prop_nm in (
                ("initial_substeps", "SetInitialSubsteps", "InitialSubsteps"),
                ("min_substeps", "SetMinimumSubsteps", "MinimumSubsteps"),
                ("max_substeps", "SetMaximumSubsteps", "MaximumSubsteps"),
            ):
                if k in aset_in and aset_in[k] is not None and str(aset_in[k]).strip() != "":
                    try:
                        iv = int(aset_in[k])
                        try:
                            getattr(aset, fn_set)(1, iv)
                        except Exception:
                            setattr(aset, prop_nm, iv)
                        applied.append(u"%s=%d" % (prop_nm, iv))
                    except Exception as e:
                        errors.append(u"%s: %s" % (prop_nm, _txt(e)[:100]))
        if "nr_residuals" in aset_in and aset_in["nr_residuals"] is not None and sol is not None:
            try:
                si = _safe(sol, "SolutionInformation", None)
                if si is not None:
                    si.NewtonRaphsonResiduals = int(aset_in["nr_residuals"])
                    applied.append(u"NewtonRaphsonResiduals=%d" % int(aset_in["nr_residuals"]))
            except Exception as e:
                errors.append(u"NRResiduals: %s" % _txt(e)[:100])

    # 2. Acceleration (ACEL convention!)
    acc_in = payload.get("acceleration")
    acc_updated = []
    if isinstance(acc_in, dict) and acc_in:
        ax = float(acc_in.get("ax", 0.0))
        ay = float(acc_in.get("ay", 0.0))
        az = float(acc_in.get("az", 0.0))
        target_oid = acc_in.get("oid")
        accs = []
        for ch in list(_safe(an, "Children", []) or []):
            if _txt(_safe(ch, "DataModelObjectCategory", u"")) == u"Acceleration":
                if target_oid and int(_safe(ch, "ObjectId", 0)) != int(target_oid):
                    continue
                if not _safe(ch, "Suppressed", False):
                    accs.append(ch)
        if not accs and acc_in.get("create_if_missing", True):
            try:
                accs.append(an.AddAcceleration())
            except Exception as e:
                errors.append(u"AddAcceleration: %s" % _txt(e)[:100])
        for ac in accs:
            try:
                db = _safe(ac, "DefineBy", None)
                if db is not None:
                    ac.DefineBy = System.Enum.Parse(type(db), "Components")
                _write_load_comp_mm_s2(ac.XComponent, ax)
                _write_load_comp_mm_s2(ac.YComponent, ay)
                _write_load_comp_mm_s2(ac.ZComponent, az)
                if acc_in.get("name"):
                    ac.Name = _txt(acc_in["name"])
                acc_updated.append({"oid": int(ac.ObjectId), "name": _txt(ac.Name), "ax": ax, "ay": ay, "az": az})
                applied.append(u"Acceleration(%s)=(%.2f, %.2f, %.2f)" % (_txt(ac.Name), ax, ay, az))
            except Exception as e:
                errors.append(u"Acceleration %s: %s" % (_txt(_safe(ac, "Name", u"")), _txt(e)[:120]))

    # 3. Hydrostatic Pressure (with automatic volume-conserving free surface)
    hp_in = payload.get("hydrostatic")
    hp_updated = []
    if isinstance(hp_in, dict) and hp_in:
        rho = float(hp_in.get("rho_kg_m3", 1350.0))
        ax_h = float(hp_in.get("ax", 0.0))
        ay_h = float(hp_in.get("ay", 0.0))
        az_h = float(hp_in.get("az", 9806.65))
        h_static_in = hp_in.get("h_static_mm")
        fill_ratio_in = hp_in.get("fill_ratio")
        case_suffix = _txt(hp_in.get("case_suffix") or u"")
        rename_hp = bool(hp_in.get("rename", False))
        dry_run = bool(hp_in.get("dry_run", False))

        hps = []
        for ch in list(_safe(an, "Children", []) or []):
            if _txt(_safe(ch, "DataModelObjectCategory", u"")) == u"HydrostaticPressure" and not _safe(ch, "Suppressed", False):
                hps.append(ch)
        for hp in hps:
            try:
                loc = _safe(hp, "Location", None)
                lids = [int(x) for x in list(_safe(loc, "Ids", []) or [])] if loc is not None else []
                bb = _ids_bbox_mm(gd, lids) if (gd is not None and lids) else None
                if bb is None:
                    errors.append(u"Hydrostatic %s 无法读取作用域包围盒" % _txt(hp.Name))
                    continue
                H = max(bb[5] - bb[2], 1.0)
                if h_static_in is not None and str(h_static_in).strip() != "":
                    h_st = float(h_static_in)
                elif fill_ratio_in is not None and str(fill_ratio_in).strip() != "":
                    h_st = float(fill_ratio_in) * H
                else:
                    h_st = 0.9 * H
                x0, y0, z0, surf_info = _compute_volume_conserving_surface(bb, h_st, ax_h, ay_h, az_h)
                new_name = _txt(hp.Name)
                if rename_hp and case_suffix:
                    base_nm = new_name.split(u"_")[0] + u"_" + new_name.split(u"_")[1] if len(new_name.split(u"_")) >= 2 else new_name
                    new_name = u"%s_%d液位_%s" % (base_nm, int(round(h_st)), case_suffix)
                if not dry_run:
                    db = _safe(hp, "DefineBy", None)
                    if db is not None:
                        hp.DefineBy = System.Enum.Parse(type(db), "Components")
                    hp.FluidDensity = Quantity(u"%g [kg mm^-3]" % (rho * 1e-9))
                    hp.XCoordinate = Quantity(u"%g [mm]" % x0)
                    hp.YCoordinate = Quantity(u"%g [mm]" % y0)
                    hp.ZCoordinate = Quantity(u"%g [mm]" % z0)
                    _write_load_comp_mm_s2(hp.XComponent, ax_h)
                    _write_load_comp_mm_s2(hp.YComponent, ay_h)
                    _write_load_comp_mm_s2(hp.ZComponent, az_h)
                    if rename_hp and case_suffix:
                        hp.Name = new_name
                rec = {
                    "oid": int(hp.ObjectId), "name": new_name,
                    "rho_kg_m3": rho, "cavity_bbox": bb,
                    "x0": x0, "y0": y0, "z0": z0,
                    "ax": ax_h, "ay": ay_h, "az": az_h,
                    "surface": surf_info,
                }
                hp_updated.append(rec)
                if not dry_run:
                    applied.append(u"Hydrostatic(%s) FreeSurf=(%.1f, %.1f, %.1f)" % (new_name, x0, y0, z0))
            except Exception as e:
                errors.append(u"Hydrostatic %s: %s" % (_txt(_safe(hp, "Name", u"")), _txt(e)[:140]))

    return {
        "ok": (len(errors) == 0),
        "applied": applied,
        "acceleration": acc_updated,
        "hydrostatic": hp_updated,
        "errors": errors,
    }


def _auto_shell_envelope_mm(faces, tol_mm=1.5):
    """通过三轴主平面面积直方图自动识别薄壁壳体外包络（剔除外部凸起钢筋/耳板）"""
    ax_hist = {"X": {}, "Y": {}, "Z": {}}
    raw = [1e30, 1e30, 1e30, -1e30, -1e30, -1e30]
    for f in faces:
        try:
            fb = f.GetBoundingBox()
            bx0, by0, bz0 = float(fb[0]) * 1000.0, float(fb[1]) * 1000.0, float(fb[2]) * 1000.0
            bx1, by1, bz1 = float(fb[3]) * 1000.0, float(fb[4]) * 1000.0, float(fb[5]) * 1000.0
            if bx0 < raw[0]: raw[0] = bx0
            if by0 < raw[1]: raw[1] = by0
            if bz0 < raw[2]: raw[2] = bz0
            if bx1 > raw[3]: raw[3] = bx1
            if by1 > raw[4]: raw[4] = by1
            if bz1 > raw[5]: raw[5] = bz1
            n = _face_normal_unit(f)
            if n is None:
                continue
            area = float(_safe(f, "Area", 0.0) or 0.0) * 1e6
            if abs(n[0]) > 0.95:
                k = round(0.5 * (bx0 + bx1), 0)
                ax_hist["X"][k] = ax_hist["X"].get(k, 0.0) + area
            elif abs(n[1]) > 0.95:
                k = round(0.5 * (by0 + by1), 0)
                ax_hist["Y"][k] = ax_hist["Y"].get(k, 0.0) + area
            elif abs(n[2]) > 0.95:
                k = round(0.5 * (bz0 + bz1), 0)
                ax_hist["Z"][k] = ax_hist["Z"].get(k, 0.0) + area
        except Exception:
            continue
    env = [raw[0] - 0.5, raw[1] - 0.5, raw[2] - 0.5, raw[3] + 0.5, raw[4] + 0.5, raw[5] + 0.5]
    for idx_a, axis in ((0, "X"), (1, "Y"), (2, "Z")):
        h = ax_hist[axis]
        if h:
            max_a = max(h.values())
            majors = [float(k) for k, v in h.items() if v >= 0.25 * max_a]
            if len(majors) >= 2:
                env[idx_a] = max(raw[idx_a] - 0.5, min(majors) - float(tol_mm))
                env[idx_a + 3] = min(raw[idx_a + 3] + 0.5, max(majors) + float(tol_mm))
    return [round(x, 2) for x in raw], [round(x, 2) for x in env]


def _filter_faces_core(payload):
    ext = _extapi()
    model = _model()
    gd = _safe(ext.DataModel, "GeoData", None)
    if gd is None:
        return {"ok": False, "error": u"无法访问 GeoData"}

    rule = str(payload.get("rule") or "envelope")
    invert = bool(payload.get("invert", False))
    use_cur = bool(payload.get("use_current_selection", False))

    # 解析目标体
    body_oids = [int(x) for x in (payload.get("body_oids") or []) if x is not None]
    body_names = set(_txt(x) for x in (payload.get("body_names") or []) if x)
    all_b = _all_unique_bodies(model)
    oid_to_body = dict((int(_safe(b, "ObjectId", 0) or 0), b) for b, _ in all_b)

    selected_bodies = []
    if use_cur:
        try:
            cur = ext.SelectionManager.CurrentSelection
            cids = [int(x) for x in list(_safe(cur, "Ids", []) or [])] if cur is not None else []
            geo_bid_set = set()
            for eid in cids:
                ent = gd.GeoEntityById(eid)
                if ent is None:
                    continue
                et = _txt(_safe(ent, "Type", u""))
                if u"Body" in et:
                    geo_bid_set.add(int(ent.Id))
                else:
                    gb = _safe(ent, "Body", None)
                    if gb is not None:
                        geo_bid_set.add(int(gb.Id))
            for b, _ in all_b:
                try:
                    gb = b.GetGeoBody()
                    if gb is not None and int(gb.Id) in geo_bid_set:
                        selected_bodies.append(b)
                except Exception:
                    pass
        except Exception:
            pass
    else:
        for boid in body_oids:
            if boid in oid_to_body:
                selected_bodies.append(oid_to_body[boid])
        if body_names and not selected_bodies:
            for b, _ in all_b:
                if _txt(_safe(b, "Name", u"")) in body_names:
                    selected_bodies.append(b)

    # 规则 D：直接读取/反选 Mechanical 当前选中面
    if rule == "current_selection":
        cur = ext.SelectionManager.CurrentSelection
        cids = [int(x) for x in list(_safe(cur, "Ids", []) or [])] if cur is not None else []
        cur_faces = []
        for eid in cids:
            ent = gd.GeoEntityById(eid)
            if ent is not None and u"Face" in _txt(_safe(ent, "Type", u"")):
                cur_faces.append(eid)
        if not invert:
            return {
                "ok": True, "face_ids": cur_faces,
                "matched_count": len(cur_faces), "excluded_count": 0, "total_faces": len(cur_faces),
                "per_body": [], "rule": rule,
            }
        # 反选需要目标体集合
        cur_set = set(cur_faces)
        all_fids = []
        per_body = []
        for b in selected_bodies:
            gb = b.GetGeoBody()
            fs = list(gb.Faces) if gb is not None else []
            f_m = [int(f.Id) for f in fs if int(f.Id) not in cur_set]
            all_fids.extend(f_m)
            per_body.append({"oid": int(b.ObjectId), "name": _txt(b.Name), "total": len(fs), "matched": len(f_m), "excluded": len(fs) - len(f_m)})
        return {
            "ok": True, "face_ids": all_fids,
            "matched_count": len(all_fids), "excluded_count": sum(x["excluded"] for x in per_body),
            "total_faces": sum(x["total"] for x in per_body),
            "per_body": per_body, "rule": rule,
        }

    if not selected_bodies:
        return {"ok": False, "error": u"请先选择至少一个目标几何体（或在 Mechanical 中选中体）"}

    # 规则 C：预先收集接触关联面 ID 集合
    contact_face_set = set()
    if rule == "contact":
        partner_q = _txt(payload.get("partner_pattern") or u"").strip().lower()
        conns = _safe(model, "Connections", None)
        def _wc(nd):
            for ch in list(_safe(nd, "Children", []) or []):
                cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
                if u"ConnectionGroup" in cat or u"roupingFolder" in cat:
                    if not _safe(ch, "Suppressed", False):
                        _wc(ch)
                elif u"ContactRegion" in cat and not _safe(ch, "Suppressed", False):
                    nm = _txt(_safe(ch, "Name", u"")).lower()
                    if partner_q and (partner_q not in nm):
                        continue
                    for attr in ("SourceLocation", "TargetLocation"):
                        loc = _safe(ch, attr, None)
                        if loc is not None:
                            for eid in list(_safe(loc, "Ids", []) or []):
                                contact_face_set.add(int(eid))
        if conns is not None:
            _wc(conns)

    tol_mm = float(payload.get("tol_mm") if payload.get("tol_mm") is not None else 1.5)
    custom_env = payload.get("custom_envelope")  # 可选：[xlo, ylo, zlo, xhi, yhi, zhi]
    normal_preset = str(payload.get("normal_preset") or "")
    coord_range = payload.get("coord_range") or {}  # {xmin, xmax, ymin, ymax, zmin, zmax}

    matched_all = []
    per_body = []
    total_all = 0
    for b in selected_bodies:
        gb = b.GetGeoBody()
        if gb is None:
            continue
        faces = list(gb.Faces)
        total_all += len(faces)
        raw_bb, auto_env = _auto_shell_envelope_mm(faces, tol_mm=tol_mm)
        used_env = auto_env
        if rule == "envelope" and isinstance(custom_env, (list, tuple)) and len(custom_env) == 6:
            used_env = [float(x) if x is not None else auto_env[i] for i, x in enumerate(custom_env)]

        b_matched = []
        for f in faces:
            fid = int(f.Id)
            keep = False
            if rule == "envelope":
                fb = f.GetBoundingBox()
                fx0, fy0, fz0 = float(fb[0]) * 1000.0, float(fb[1]) * 1000.0, float(fb[2]) * 1000.0
                fx1, fy1, fz1 = float(fb[3]) * 1000.0, float(fb[4]) * 1000.0, float(fb[5]) * 1000.0
                in_env = (fx0 >= used_env[0] - 0.05 and fx1 <= used_env[3] + 0.05 and
                          fy0 >= used_env[1] - 0.05 and fy1 <= used_env[4] + 0.05 and
                          fz0 >= used_env[2] - 0.05 and fz1 <= used_env[5] + 0.05)
                keep = in_env
                # 规范三项并集：保留 45° 斜角壁板面 + 底/中/顶大面积水平主壳板面 (>3000 cm² = 0.30 m²)
                if (not keep) and payload.get("keep_chamfers", True):
                    n = _face_normal_unit(f)
                    if n is not None and abs(n[0]) > 0.2 and abs(n[1]) > 0.2 and abs(n[2]) < 0.2:
                        keep = True
                if (not keep) and payload.get("keep_big_plates", True):
                    n = _face_normal_unit(f)
                    area_m2 = float(_safe(f, "Area", 0.0) or 0.0)
                    if n is not None and abs(n[2]) > 0.95 and area_m2 > 0.30:
                        keep = True
            elif rule == "normal_coord":
                keep = True
                n = _face_normal_unit(f)
                if normal_preset and n is not None:
                    if normal_preset == "top": keep = (n[2] > 0.9)
                    elif normal_preset == "bottom": keep = (n[2] < -0.9)
                    elif normal_preset == "x_plus": keep = (n[0] > 0.9)
                    elif normal_preset == "x_minus": keep = (n[0] < -0.9)
                    elif normal_preset == "y_plus": keep = (n[1] > 0.9)
                    elif normal_preset == "y_minus": keep = (n[1] < -0.9)
                    elif normal_preset == "vertical": keep = (abs(n[2]) < 0.15)
                if keep and coord_range:
                    fb = f.GetBoundingBox()
                    cx_f = 0.5 * (float(fb[0]) + float(fb[3])) * 1000.0
                    cy_f = 0.5 * (float(fb[1]) + float(fb[4])) * 1000.0
                    cz_f = 0.5 * (float(fb[2]) + float(fb[5])) * 1000.0
                    for key_c, val_c, is_min in (
                        ("xmin", cx_f, True), ("xmax", cx_f, False),
                        ("ymin", cy_f, True), ("ymax", cy_f, False),
                        ("zmin", cz_f, True), ("zmax", cz_f, False),
                    ):
                        lim = coord_range.get(key_c)
                        if lim is not None and str(lim).strip() != "":
                            lf = float(lim)
                            if (is_min and val_c < lf) or ((not is_min) and val_c > lf):
                                keep = False
                                break
            elif rule == "contact":
                keep = (fid in contact_face_set)
            if invert:
                keep = not keep
            if keep:
                b_matched.append(fid)

        matched_all.extend(b_matched)
        per_body.append({
            "oid": int(b.ObjectId), "name": _txt(b.Name),
            "total": len(faces), "matched": len(b_matched), "excluded": len(faces) - len(b_matched),
            "raw_bbox": raw_bb, "auto_envelope": auto_env, "used_envelope": used_env,
        })

    return {
        "ok": True,
        "rule": rule,
        "face_ids": matched_all,
        "matched_count": len(matched_all),
        "excluded_count": total_all - len(matched_all),
        "total_faces": total_all,
        "per_body": per_body,
    }


def op_result_preview_faces(payload):
    """第 5 步：按规则筛面并在 Mechanical 中高亮选中预览"""
    payload = payload or {}
    res = _filter_faces_core(payload)
    if not res.get("ok"):
        return res
    fids = res.get("face_ids") or []
    ext = _extapi()
    if fids and payload.get("highlight", True):
        try:
            sel, clean = _make_geo_sel(ext, fids)
            ext.SelectionManager.NewSelection(sel)
            if payload.get("fit_camera", False):
                ext.Graphics.Camera.SetFit()
            res["highlighted"] = len(clean)
        except Exception as e:
            res["highlight_error"] = _txt(e)[:120]
    return res


def op_result_extract_faces(payload):
    """第 5 步：用筛出的面 ID 创建/覆盖后处理结果并自动 EvaluateAllResults 返回 Max/Min 与整体对比"""
    payload = payload or {}
    ext = _extapi()
    an = _get_analysis(payload)
    if an is None:
        return {"ok": False, "error": u"未找到 Static Structural 分析节点"}
    sol = _safe(an, "Solution", None)
    if sol is None:
        return {"ok": False, "error": u"未找到 Solution 节点"}

    fids = [int(x) for x in (payload.get("face_ids") or []) if x is not None]
    preview_info = None
    if not fids:
        preview_info = _filter_faces_core(payload)
        if not preview_info.get("ok"):
            return preview_info
        fids = preview_info.get("face_ids") or []
    if not fids:
        return {"ok": False, "error": u"筛出的面数为 0，无法创建结果对象"}

    rtype = str(payload.get("result_type") or "EquivalentStress")
    axis = str(payload.get("axis") or "XAxis")
    custom_name = _txt(payload.get("name") or u"").strip()
    overwrite = bool(payload.get("overwrite", True))

    import System
    res_obj = None
    if overwrite and custom_name:
        for ch in list(_safe(sol, "Children", []) or []):
            if _txt(_safe(ch, "Name", u"")) == custom_name and _txt(_safe(ch, "DataModelObjectCategory", u"")) == _txt(rtype):
                res_obj = ch
                break

    if res_obj is None:
        if rtype == "EquivalentStress":
            res_obj = sol.AddEquivalentStress()
        elif rtype == "TotalDeformation":
            res_obj = sol.AddTotalDeformation()
        elif rtype == "DirectionalDeformation":
            res_obj = sol.AddDirectionalDeformation()
        else:
            return {"ok": False, "error": u"不支持的结果类型: %s" % rtype}
        if custom_name:
            res_obj.Name = custom_name

    if rtype == "DirectionalDeformation":
        try:
            cur_ax = _safe(res_obj, "NormalOrientation", None)
            if cur_ax is not None:
                res_obj.NormalOrientation = System.Enum.Parse(type(cur_ax), axis)
        except Exception:
            pass

    sel, clean_fids = _make_geo_sel(ext, fids)
    res_obj.Location = sel

    try:
        sol.EvaluateAllResults()
    except Exception as e:
        try:
            res_obj.EvaluateAllResults()
        except Exception as e2:
            return {"ok": False, "error": u"结果计算失败（请先确保该分析已求解完成）: %s" % _txt(e2)[:160]}

    try:
        res_obj.Activate()
    except Exception:
        pass

    max_s = _txt(_safe(res_obj, "Maximum", u""))
    min_s = _txt(_safe(res_obj, "Minimum", u""))
    max_v = _q_float(_safe(res_obj, "Maximum", None), None)
    min_v = _q_float(_safe(res_obj, "Minimum", None), None)

    # 收集同类型已有结果用于对比（例如整体含钢筋结果 vs 纯钢壳结果）
    comparisons = []
    for ch in list(_safe(sol, "Children", []) or []):
        if _txt(_safe(ch, "DataModelObjectCategory", u"")) == _txt(rtype):
            loc = _safe(ch, "Location", None)
            lcnt = len(list(_safe(loc, "Ids", []) or [])) if loc is not None else 0
            comparisons.append({
                "oid": int(_safe(ch, "ObjectId", 0) or 0),
                "name": _txt(_safe(ch, "Name", u"")),
                "max_str": _txt(_safe(ch, "Maximum", u"")),
                "min_str": _txt(_safe(ch, "Minimum", u"")),
                "max_val": _q_float(_safe(ch, "Maximum", None), None),
                "scope_cnt": lcnt,
                "is_current": (int(_safe(ch, "ObjectId", 0) or 0) == int(res_obj.ObjectId)),
            })

    return {
        "ok": True,
        "oid": int(res_obj.ObjectId),
        "name": _txt(res_obj.Name),
        "result_type": rtype,
        "state": _txt(_safe(res_obj, "ObjectState", u"")),
        "face_count": len(clean_fids),
        "max_str": max_s,
        "min_str": min_s,
        "max_val": max_v,
        "min_val": min_v,
        "comparisons": comparisons,
        "per_body": preview_info.get("per_body") if preview_info else None,
    }


# ============================================================================
#  第 7 步：标准化截云图、红区 3D NMS 自动取点与多工况汇总提取
#  严格遵循 docs/REPORT_AND_SCREENSHOT_RULES.md 规范
# ============================================================================
def _get_model_bbox_m(model, body_filter=None):
    """获取模型（或指定几何体）在世界坐标系下的精确包围盒 [xmin, ymin, zmin, xmax, ymax, zmax] (单位: m)"""
    bb = [1e30, 1e30, 1e30, -1e30, -1e30, -1e30]
    found = False
    try:
        geo = _safe(model, "Geometry", None)
        if geo is not None:
            for b in list(_safe(geo, "GetChildren", lambda *a: [])(DataModelObjectCategory.Body, True) or []):
                if _safe(b, "Suppressed", False):
                    continue
                if body_filter and (not body_filter(_txt(_safe(b, "Name", u"")))):
                    continue
                gb = b.GetGeoBody()
                if gb is None:
                    continue
                try:
                    b0 = gb.GetBoundingBox()
                    vals = [float(b0[i]) for i in range(6)]
                    # 若数值很大（mm），转为 m
                    if max(abs(x) for x in vals) > 50.0:
                        vals = [x / 1000.0 for x in vals]
                    if vals[0] < bb[0]: bb[0] = vals[0]
                    if vals[1] < bb[1]: bb[1] = vals[1]
                    if vals[2] < bb[2]: bb[2] = vals[2]
                    if vals[3] > bb[3]: bb[3] = vals[3]
                    if vals[4] > bb[4]: bb[4] = vals[4]
                    if vals[5] > bb[5]: bb[5] = vals[5]
                    found = True
                except Exception:
                    pass
    except Exception:
        pass
    if not found:
        return [-1.5, -1.2, 0.0, 1.5, 1.2, 2.4]
    return bb


def _scan_active_loads_universal(an):
    """通用扫描当前分析中的全部启用载荷与边界条件（支持加速度/静液压力/力/压强/热/约束等任意类型）"""
    loads = []
    if an is None:
        return loads
    skip_cats = (u"AnalysisSettings", u"Solution", u"InitialConditions", u"PreStress")
    for ch in list(_safe(an, "Children", []) or []):
        if _safe(ch, "Suppressed", False):
            continue
        cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
        if any(sk in cat for sk in skip_cats):
            continue
        nm = _txt(_safe(ch, "Name", u""))
        # 简明摘要（按载荷类型提取关键参数）
        summary = cat
        if u"Acceleration" in cat:
            vals = []
            for attr, ax_lbl in (("XComponent", "X"), ("YComponent", "Y"), ("ZComponent", "Z")):
                try:
                    c = getattr(ch, attr)
                    v = _q_float(c.Output.DiscreteValues[c.Output.DiscreteValueCount - 1], 0.0)
                    if abs(v) > 1e-6:
                        vals.append("%s=%.3g" % (ax_lbl, v))
                except Exception:
                    pass
            summary = u"加速度(%s)" % (u", ".join(vals) if vals else u"已启用")
        elif u"StandardEarthGravity" in cat:
            summary = u"地球重力(%s)" % _txt(_safe(ch, "Direction", u"-Z"))
        elif u"HydrostaticPressure" in cat:
            summary = u"静液压力(ρ=%s)" % _txt(_safe(ch, "FluidDensity", u""))
        elif u"Pressure" in cat:
            try:
                mag = _safe(ch, "Magnitude", None)
                v = mag.Output.DiscreteValues[mag.Output.DiscreteValueCount - 1] if mag is not None else None
                summary = u"面压力(%s)" % _txt(v)
            except Exception:
                summary = u"面压力"
        elif u"Force" in cat or u"Moment" in cat or u"BearingLoad" in cat:
            try:
                mag = _safe(ch, "Magnitude", None)
                if mag is not None and mag.Output.DiscreteValueCount > 0:
                    summary = u"%s(%s)" % (cat, _txt(mag.Output.DiscreteValues[mag.Output.DiscreteValueCount - 1]))
            except Exception:
                pass
        elif u"FixedSupport" in cat:
            summary = u"固定约束(Fixed Support)"
        elif u"Displacement" in cat:
            summary = u"位移约束"
        elif u"Temperature" in cat or u"Thermal" in cat or u"Convection" in cat or u"HeatFlux" in cat:
            summary = u"热载荷(%s)" % cat
        loads.append({
            "oid": int(_safe(ch, "ObjectId", 0) or 0),
            "name": nm,
            "category": cat,
            "summary": summary,
        })
    return loads


def _detect_case_inertia_dir(an):
    """通用识别工况载荷主方向：有加速度时按加速度推惯性力，无加速度时按实际载荷（压力/力/重力/热等）生成清晰标签"""
    ax, ay, az = 0.0, 0.0, 0.0
    has_accel = False
    hydro_names = []
    active_loads = _scan_active_loads_universal(an)
    if an is not None:
        for ch in list(_safe(an, "Children", []) or []):
            if _safe(ch, "Suppressed", False):
                continue
            cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
            if u"Acceleration" in cat:
                has_accel = True
                for attr, idx in (("XComponent", 0), ("YComponent", 1), ("ZComponent", 2)):
                    try:
                        c = getattr(ch, attr)
                        cnt = c.Output.DiscreteValueCount
                        val = _q_float(c.Output.DiscreteValues[cnt - 1], 0.0)
                        if idx == 0: ax = val
                        elif idx == 1: ay = val
                        else: az = val
                    except Exception:
                        pass
            elif u"HydrostaticPressure" in cat:
                hydro_names.append(_txt(_safe(ch, "Name", u"")))

    if not has_accel:
        # 非加速度工况：根据真实载荷生成通用描述，绝不强行写“垂直 Z-0.75g”！
        cats = [x["category"] for x in active_loads]
        non_bc = [x["summary"] for x in active_loads if not (u"Support" in x["category"] or u"Displacement" in x["category"])]
        load_lbl = u" + ".join(non_bc[:3]) if non_bc else u"常规静力载荷"
        an_name = _txt(_safe(an, "Name", u"静力分析")) if an is not None else u"静力分析"
        return {
            "code": "ISO",
            "has_accel": False,
            "case_label": an_name,
            "inertia": "ISO",
            "inertia_label": load_lbl,
            "acel_ms2": [0.0, 0.0, 0.0],
            "hydro_names": hydro_names,
            "load_categories": cats,
        }

    # 单位归一化到 m/s^2（mm/s^2 时 > 200）
    scale = 0.001 if max(abs(ax), abs(ay), abs(az)) > 200.0 else 1.0
    ax_m, ay_m, az_m = ax * scale, ay * scale, az * scale
    g0 = 9.80665
    # 水平主惯性力 = -a_h
    h_max = max(abs(ax_m), abs(ay_m))
    if h_max >= 2.0:
        if abs(ay_m) >= abs(ax_m):
            if ay_m < 0:
                return {"code": "Y-", "has_accel": True, "case_label": u"水平 Y-%.2gg" % (abs(ay_m) / g0),
                        "inertia": "+Y", "inertia_label": u"+Y（叠加 1g 重力）",
                        "acel_ms2": [round(ax_m, 3), round(ay_m, 3), round(az_m, 3)],
                        "hydro_names": hydro_names}
            else:
                return {"code": "Y+", "has_accel": True, "case_label": u"水平 Y+%.2gg" % (abs(ay_m) / g0),
                        "inertia": "-Y", "inertia_label": u"-Y（叠加 1g 重力）",
                        "acel_ms2": [round(ax_m, 3), round(ay_m, 3), round(az_m, 3)],
                        "hydro_names": hydro_names}
        else:
            if ax_m < 0:
                return {"code": "X-", "has_accel": True, "case_label": u"水平 X-%.2gg" % (abs(ax_m) / g0),
                        "inertia": "+X", "inertia_label": u"+X（叠加 1g 重力）",
                        "acel_ms2": [round(ax_m, 3), round(ay_m, 3), round(az_m, 3)],
                        "hydro_names": hydro_names}
            else:
                return {"code": "X+", "has_accel": True, "case_label": u"水平 X+%.2gg" % (abs(ax_m) / g0),
                        "inertia": "-X", "inertia_label": u"-X（叠加 1g 重力）",
                        "acel_ms2": [round(ax_m, 3), round(ay_m, 3), round(az_m, 3)],
                        "hydro_names": hydro_names}
    else:
        zg = abs(az_m) / g0 if abs(az_m) > 0.5 else 0.75
        return {"code": "Z-", "has_accel": True, "case_label": u"垂直 Z-%.2gg" % zg,
                "inertia": "-Z", "inertia_label": u"-Z（合计 %.2gg）" % (zg + 1.0),
                "acel_ms2": [round(ax_m, 3), round(ay_m, 3), round(az_m, 3)],
                "hydro_names": hydro_names}


def _find_steel_shell_bodies(model):
    """自动识别储罐外层纯钢壳几何体（优先匹配 SteelJacket / 钢壳 / 包钢）"""
    geo = _safe(model, "Geometry", None)
    if geo is None:
        return []
    hits = []
    for b in list(_safe(geo, "GetChildren", lambda *a: [])(DataModelObjectCategory.Body, True) or []):
        if _safe(b, "Suppressed", False):
            continue
        nm = _txt(_safe(b, "Name", u""))
        low = nm.lower()
        if ("steeljacket" in low) or (u"钢壳" in nm) or (u"包钢" in nm) or ("tank" in low and "steel" in low):
            hits.append(b)
    return hits


def _find_or_create_pure_shell_stress(an, payload=None):
    """查找已有无钢筋纯钢壳等效应力结果；若无且允许自动创建，则用 578 面三项并集规则自动提取"""
    payload = payload or {}
    sol = _safe(an, "Solution", None)
    if sol is None:
        return None
    # 1. 先查显式指定的 oid 或 name
    req_oid = payload.get("result_oid")
    req_name = _txt(payload.get("result_name") or u"").strip()
    for ch in list(_safe(sol, "Children", []) or []):
        if req_oid and int(_safe(ch, "ObjectId", 0) or 0) == int(req_oid):
            return ch
        if req_name and _txt(_safe(ch, "Name", u"")) == req_name:
            return ch
    # 2. 按方案指定的 target_match 关键词或纯钢壳关键词查找
    target_match = _txt(payload.get("target_match") or u"").strip().lower()
    best = None
    first_stress = None
    for ch in list(_safe(sol, "Children", []) or []):
        cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
        if u"EquivalentStress" not in cat:
            continue
        if first_stress is None:
            first_stress = ch
        nm = _txt(_safe(ch, "Name", u""))
        low = nm.lower()
        if target_match and (target_match in low):
            best = ch
            break
        if (not target_match) and ((u"纯钢壳" in nm) or (u"无钢筋" in nm) or ("pure" in low and "shell" in low) or ("no_rebar" in low)):
            best = ch
            break
    if best is not None:
        return best
    # 3. 若未找到且允许自动创建，且模型存在储罐钢壳体，自动提取纯钢壳等效应力
    if payload.get("auto_extract_shell", True):
        model = _model()
        shell_bodies = _find_steel_shell_bodies(model)
        if shell_bodies:
            oids = [int(b.ObjectId) for b in shell_bodies]
            ext_res = op_result_extract_faces({
                "body_oids": oids,
                "rule": "envelope",
                "tol_mm": float(payload.get("tol_mm") or 1.5),
                "keep_chamfers": True,
                "keep_big_plates": True,
                "result_type": "EquivalentStress",
                "name": u"无钢筋纯钢壳等效应力",
                "overwrite": True,
            })
            if ext_res.get("ok") and ext_res.get("oid"):
                for ch in list(_safe(sol, "Children", []) or []):
                    if int(_safe(ch, "ObjectId", 0) or 0) == int(ext_res["oid"]):
                        return ch
    # 4. 通用模型兜底：直接返回首个等效应力结果（适用于吊装、压力容器、支架等任意非储罐模型）
    return first_stress


def _apply_legend_settings(allowable_mpa=None):
    """按规范统一图例卡尺：应力云图设许用应力上限标红均分，位移云图 Reset 自动量程"""
    try:
        import Ansys.Mechanical.Graphics
        from Ansys.Core.Units import Quantity
        ls = Ansys.Mechanical.Graphics.Tools.CurrentLegendSettings()
        ls.Reset()
        if allowable_mpa is not None and float(allowable_mpa) > 0:
            am = float(allowable_mpa)
            nb = int(ls.NumberOfBands)
            if nb >= 3:
                ls.SetUpperBound(nb - 2, Quantity("%.2f [MPa]" % am))
                for i in range(nb - 2):
                    v = am * float(i + 1) / float(nb - 1)
                    ls.SetUpperBound(i, Quantity("%.2f [MPa]" % v))
        return True
    except Exception:
        return False


def _set_camera_safe(ext, view_vec, up_vec=None, zoom=0.85, enforce_top_down=True):
    """安全设置 Mechanical 相机：严禁外部视角 Z < 0（底部仰视），自动 SetFit + Zoom(0.85)"""
    g = ext.Graphics
    cam = g.Camera
    vx, vy, vz = float(view_vec[0]), float(view_vec[1]), float(view_vec[2])
    if enforce_top_down and vz < 0.0:
        vz = max(0.22, abs(vz))
    ux, uy, uz = (0.0, 0.0, 1.0)
    if up_vec is not None and len(up_vec) == 3:
        ux, uy, uz = float(up_vec[0]), float(up_vec[1]), float(up_vec[2])
    # 防止 ViewVector 与 UpVector 共线（纯俯视 [0,0,1] 时 Up 自动取 [1,0,0]）
    if abs(vx) < 1e-4 and abs(vy) < 1e-4 and abs(vz) > 0.5:
        if abs(ux) < 1e-4 and abs(uy) < 1e-4:
            ux, uy, uz = (1.0, 0.0, 0.0)
    vec_cls = type(cam.ViewVector)
    try:
        cam.ViewVector = vec_cls(vx, vy, vz)
        cam.UpVector = vec_cls(ux, uy, uz)
    except Exception:
        try:
            cam.UpVector = vec_cls(ux, uy, uz)
            cam.ViewVector = vec_cls(vx, vy, vz)
        except Exception:
            cam.ViewVector = vec_cls(0.31, 0.73, 0.61)
            cam.UpVector = vec_cls(ux, uy, uz)
            cam.ViewVector = vec_cls(vx, vy, vz)
    cam.SetFit()
    if zoom and float(zoom) > 0:
        cam.Zoom(float(zoom))


def _export_viewport_png(ext, out_path, width=1600, height=900):
    """按铁律导出 1600x900 PNG（CurrentGraphicsDisplay = False）"""
    import Ansys.Mechanical.Graphics
    import Ansys.Mechanical.DataModel.Enums as Enums
    out_dir = os.path.dirname(out_path)
    if out_dir and not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    cfg = Ansys.Mechanical.Graphics.GraphicsImageExportSettings()
    cfg.CurrentGraphicsDisplay = False
    cfg.Width = int(width)
    cfg.Height = int(height)
    try:
        cfg.Resolution = Enums.GraphicsResolutionType.NormalResolution
    except Exception:
        pass
    ext.Graphics.ExportImage(out_path, Enums.GraphicsImageExportFormat.PNG, cfg)
    return os.path.isfile(out_path)


def _add_temp_section_plane(ext, center_m, direction):
    """创建临时 SectionPlane，返回对象供 finally 清理（兼容 2-arg Point([x,y,z],'m') 与 3-arg Point3D）"""
    import Ansys.Mechanical.Graphics
    sp = Ansys.Mechanical.Graphics.SectionPlane()
    sp.Name = "MeshKitTempSection"
    cam = ext.Graphics.Camera
    pt_cls = type(sp.Center) if sp.Center is not None else type(cam.FocalPoint)
    dir_cls = type(sp.Direction) if sp.Direction is not None else type(cam.ViewVector)
    cx, cy, cz = float(center_m[0]), float(center_m[1]), float(center_m[2])
    try:
        sp.Center = pt_cls([cx, cy, cz], "m")
    except Exception:
        sp.Center = pt_cls(cx, cy, cz)
    sp.Direction = dir_cls(float(direction[0]), float(direction[1]), float(direction[2]))
    sp.Active = True
    ext.Graphics.SectionPlanes.Add(sp)
    return sp


def _cleanup_section_planes(ext, planes):
    for sp in (planes or []):
        try:
            sp.Active = False
        except Exception:
            pass
        try:
            ext.Graphics.SectionPlanes.Remove(sp)
        except Exception:
            pass


def _cleanup_labels(ext, labels):
    if not labels:
        return
    try:
        ext.Graphics.LabelManager.DeleteLabels(labels)
        return
    except Exception:
        pass
    for lb in labels:
        try:
            ext.Graphics.LabelManager.DeleteLabel(lb)
        except Exception:
            try:
                lb.Delete()
            except Exception:
                pass


def _collect_case_metrics_core(an):
    """汇总当前实例的工程名、网格数、加速度工况、各结果极值，供报告和截图共用"""
    model = _model()
    wdir = _txt(_safe(an, "WorkingDir", u"")) if an is not None else u""
    proj = _project_name_from_wdir(wdir)
    case_dir = _detect_case_inertia_dir(an)

    # 网格数
    nodes_cnt, elems_cnt = 0, 0
    try:
        msh = _safe(model, "Mesh", None)
        if msh is not None:
            nodes_cnt = int(_safe(msh, "Nodes", 0) or 0)
            elems_cnt = int(_safe(msh, "Elements", 0) or 0)
    except Exception:
        pass

    # 汇总 Solution 结果列表
    sol = _safe(an, "Solution", None) if an is not None else None
    results = []
    overall_stress = None
    overall_deform = None
    shell_stress = None
    shell_deform = None
    pe_stress = None
    if sol is not None:
        for ch in list(_safe(sol, "Children", []) or []):
            cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
            if not (u"Stress" in cat or u"Deformation" in cat or u"Strain" in cat):
                continue
            nm = _txt(_safe(ch, "Name", u""))
            low = nm.lower()
            loc = _safe(ch, "Location", None)
            lids = list(_safe(loc, "Ids", []) or []) if loc is not None else []
            max_v = _q_float(_safe(ch, "Maximum", None), None)
            min_v = _q_float(_safe(ch, "Minimum", None), None)
            item = {
                "oid": int(_safe(ch, "ObjectId", 0) or 0),
                "name": nm,
                "category": cat,
                "max_val": round(max_v, 3) if max_v is not None else None,
                "min_val": round(min_v, 3) if min_v is not None else None,
                "max_str": _txt(_safe(ch, "Maximum", u"")),
                "scope_cnt": len(lids),
                "state": _txt(_safe(ch, "ObjectState", u"")),
            }
            results.append(item)
            if u"EquivalentStress" in cat:
                if (u"纯钢壳" in nm) or (u"无钢筋" in nm) or ("pure" in low and "shell" in low):
                    if shell_stress is None or item["scope_cnt"] > shell_stress["scope_cnt"]:
                        shell_stress = item
                elif ("pe" in low) or (u"内胆" in nm):
                    if pe_stress is None:
                        pe_stress = item
                elif overall_stress is None and (u"钢壳" not in nm and "pe" not in low):
                    overall_stress = item
            elif u"TotalDeformation" in cat:
                if (u"钢壳" in nm) or ("steel" in low) or ("shell" in low) or ("tank" in low):
                    if shell_deform is None:
                        shell_deform = item
                elif overall_deform is None:
                    overall_deform = item

    # 兜底：若没分出整体结果，取第一个同名类别
    if overall_stress is None:
        for r in results:
            if u"EquivalentStress" in r["category"]:
                overall_stress = r
                break
    if overall_deform is None:
        for r in results:
            if u"TotalDeformation" in r["category"]:
                overall_deform = r
                break

    # 静液压力参数
    hydro_info = []
    if an is not None:
        for ch in list(_safe(an, "Children", []) or []):
            if _safe(ch, "Suppressed", False):
                continue
            if u"HydrostaticPressure" in _txt(_safe(ch, "DataModelObjectCategory", u"")):
                hydro_info.append({
                    "oid": int(_safe(ch, "ObjectId", 0) or 0),
                    "name": _txt(_safe(ch, "Name", u"")),
                    "density": _txt(_safe(ch, "FluidDensity", u"")),
                })

    # 自动读取储罐钢壳实际材料与屈服强度（动态推导许用应力 = 屈服强度 / 安全系数）
    shell_mat_name = u""
    shell_yield_mpa = None
    try:
        sh_bodies = _find_steel_shell_bodies(model)
        if sh_bodies:
            shell_mat_name = _txt(_safe(sh_bodies[0], "Material", u"")).strip()
        if not shell_mat_name:
            geo = _safe(model, "Geometry", None)
            if geo is not None:
                for b in list(_safe(geo, "GetChildren", lambda *a: [])(DataModelObjectCategory.Body, True) or []):
                    if not _safe(b, "Suppressed", False):
                        m0 = _txt(_safe(b, "Material", u"")).strip()
                        if m0:
                            shell_mat_name = m0
                            break
        # 优先从 Mechanical 材料库查真实屈服强度，查不到再按常见工程钢牌号兜底
        mat_low = shell_mat_name.lower()
        try:
            mats = _safe(model, "Materials", None)
            if mats is not None and shell_mat_name:
                for mc in list(_safe(mats, "Children", []) or []):
                    if _txt(_safe(mc, "Name", u"")).strip().lower() == mat_low:
                        try:
                            val_y = mc.GetMaterialPropertyByName("Tensile Yield Strength")
                            if val_y is not None:
                                yv = _q_float(val_y, None)
                                if yv is not None:
                                    shell_yield_mpa = round(yv * 1e-6 if yv > 1e5 else yv, 1)
                        except Exception:
                            pass
                        break
        except Exception:
            pass
        if shell_yield_mpa is None:
            for kw, y_def in (
                ("q355", 355.0), ("s355", 355.0), ("q345", 345.0), ("q235", 235.0),
                ("s235", 235.0), ("q460", 460.0), ("304", 205.0), ("316", 205.0),
                ("structural steel", 250.0), (u"结构钢", 250.0), ("6061", 276.0),
            ):
                if kw in mat_low:
                    shell_yield_mpa = y_def
                    break
    except Exception:
        pass
    if shell_yield_mpa is None:
        shell_yield_mpa = 235.0
    default_sf = 1.25
    default_allow = round(shell_yield_mpa / default_sf, 2)

    active_loads = _scan_active_loads_universal(an)
    analysis_type = _txt(_safe(an, "AnalysisType", u"StaticStructural")) if an is not None else u"StaticStructural"

    return {
        "pid": AGENT_PID,
        "project": proj,
        "working_dir": wdir,
        "analysis_type": analysis_type,
        "sol_state": _txt(_safe(sol, "ObjectState", u"")) if sol is not None else u"",
        "nodes": nodes_cnt,
        "elements": elems_cnt,
        "case_dir": case_dir,
        "active_loads": active_loads,
        "shell_material": {
            "name": shell_mat_name or u"Q235",
            "yield_mpa": shell_yield_mpa,
            "safety_factor": default_sf,
            "allowable_mpa": default_allow,
        },
        "overall_stress": overall_stress,
        "overall_deform": overall_deform,
        "shell_stress": shell_stress,
        "shell_deform": shell_deform,
        "pe_stress": pe_stress,
        "hydrostatic": hydro_info,
        "results": results,
    }


def op_collect_case_summary(payload):
    """读取当前 Mechanical 实例的工况摘要指标（用于多工况报告汇总表自动填充）"""
    an = _get_analysis(payload)
    if an is None:
        return {"ok": False, "error": u"未找到 Static Structural 分析节点"}
    data = _collect_case_metrics_core(an)
    data["ok"] = True
    return data


def _default_cameras_for_case(case_code, model_bb, tank_bb):
    """根据工况方向与真实模型/储罐包围盒，推导严格满足 Z>0 俯视铁律的标准相机与剖切参数"""
    mx = 0.5 * (model_bb[0] + model_bb[3])
    my = 0.5 * (model_bb[1] + model_bb[4])
    mz = 0.5 * (model_bb[2] + model_bb[5])
    tx = 0.5 * (tank_bb[0] + tank_bb[3])
    ty = 0.5 * (tank_bb[1] + tank_bb[4])
    tz_mid = 0.5 * (tank_bb[2] + tank_bb[5])
    t_h = max(0.2, tank_bb[5] - tank_bb[2])
    cut_z = tank_bb[2] + 0.60 * t_h  # 规范：内部水平剖切取储罐净高 60%

    code = (case_code or "Y-").upper()
    if code.startswith("Y"):
        y_sign = 1.0 if code == "Y-" else -1.0  # Y- 惯性力向 +Y；Y+ 惯性力向 -Y
        hydro_plane = {"center": [mx, my, tz_mid], "dir": [-1.0, 0.0, 0.0]}
        hydro_cam = {"view": [1.0, 0.0, 0.0], "up": [0.0, 0.0, 1.0], "enforce_top": False}
        ov_stress_cam = {"view": [0.22, y_sign * 1.0, 0.22], "up": [0.0, 0.0, 1.0]}
        ov_deform_cam = {"view": [0.22, y_sign * 1.0, 0.20], "up": [0.0, 0.0, 1.0]}
        sh_ext_cam = {"view": [0.60, y_sign * 0.92, 0.35], "up": [0.0, 0.0, 1.0]}
    elif code == "X-":
        hydro_plane = {"center": [tx, ty, tz_mid], "dir": [0.0, -1.0, 0.0]}
        hydro_cam = {"view": [0.0, 1.0, 0.0], "up": [0.0, 0.0, 1.0], "enforce_top": False}
        ov_stress_cam = {"view": [1.0, 0.22, 0.22], "up": [0.0, 0.0, 1.0]}
        ov_deform_cam = {"view": [1.0, 0.22, 0.20], "up": [0.0, 0.0, 1.0]}
        sh_ext_cam = {"view": [0.85, 0.72, 0.36], "up": [0.0, 0.0, 1.0]}
    elif code == "X+":
        hydro_plane = {"center": [tx, ty, tz_mid], "dir": [0.0, -1.0, 0.0]}
        hydro_cam = {"view": [0.0, 1.0, 0.0], "up": [0.0, 0.0, 1.0], "enforce_top": False}
        ov_stress_cam = {"view": [-1.0, 0.22, 0.22], "up": [0.0, 0.0, 1.0]}
        ov_deform_cam = {"view": [-1.0, 0.22, 0.20], "up": [0.0, 0.0, 1.0]}
        sh_ext_cam = {"view": [-0.85, 0.72, 0.36], "up": [0.0, 0.0, 1.0]}
    elif code == "ISO":
        hydro_plane = {"center": [mx, my, mz], "dir": [0.0, -1.0, 0.0]}
        hydro_cam = {"view": [0.78, 0.82, 0.42], "up": [0.0, 0.0, 1.0], "enforce_top": True}
        ov_stress_cam = {"view": [0.78, 0.82, 0.42], "up": [0.0, 0.0, 1.0]}
        ov_deform_cam = {"view": [0.78, 0.82, 0.42], "up": [0.0, 0.0, 1.0]}
        sh_ext_cam = {"view": [0.78, 0.82, 0.42], "up": [0.0, 0.0, 1.0]}
    else:  # Z-
        hydro_plane = {"center": [tx, ty, tz_mid], "dir": [0.0, -1.0, 0.0]}
        hydro_cam = {"view": [0.0, 1.0, 0.0], "up": [0.0, 0.0, 1.0], "enforce_top": False}
        ov_stress_cam = {"view": [0.22, 1.0, 0.22], "up": [0.0, 0.0, 1.0]}
        ov_deform_cam = {"view": [0.22, 1.0, 0.20], "up": [0.0, 0.0, 1.0]}
        sh_ext_cam = {"view": [0.55, 0.92, 0.36], "up": [0.0, 0.0, 1.0]}

    return {
        "iso": {"view": [0.78, 0.82, 0.42], "up": [0.0, 0.0, 1.0]},
        "hydro_plane": hydro_plane,
        "hydro_cam": hydro_cam,
        "ov_stress_cam": ov_stress_cam,
        "ov_deform_cam": ov_deform_cam,
        "sh_ext_cam": sh_ext_cam,
        "sh_int_plane": {"center": [tx, ty, cut_z], "dir": [0.0, 0.0, -1.0]},
        "sh_int_cam": {"view": [0.0, 0.0, 1.0], "up": [1.0, 0.0, 0.0]},
    }


def op_export_report_images(payload):
    """按 REPORT_AND_SCREENSHOT_RULES.md 批量导出 1600x900 高清标准云图，并在 finally 无污染清理"""
    import re
    payload = payload or {}
    ext = _extapi()
    model = _model()
    an = _get_analysis(payload)
    if an is None:
        return {"ok": False, "error": u"未找到 Static Structural 分析节点"}

    out_dir = _txt(payload.get("out_dir") or u"").strip()
    if not out_dir:
        out_dir = os.path.join(ROOT, "reports", "screenshots_" + time.strftime("%Y%m%d_%H%M%S"))
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)

    allow_mpa = float(payload.get("allowable_mpa") if payload.get("allowable_mpa") is not None else 188.0)
    show_max = bool(payload.get("show_max", True))
    width = int(payload.get("width") or 1600)
    height = int(payload.get("height") or 900)
    zoom = float(payload.get("zoom") if payload.get("zoom") is not None else 0.85)

    metrics = _collect_case_metrics_core(an)
    case_code = _txt(payload.get("case_code") or metrics["case_dir"]["code"] or u"Y-").strip()
    model_bb = _get_model_bbox_m(model)
    tank_bb = _get_model_bbox_m(model, body_filter=lambda nm: ("steeljacket" in nm.lower()) or (u"钢壳" in nm) or ("tank" in nm.lower()))
    cams = _default_cameras_for_case(case_code, model_bb, tank_bb)

    sol = _safe(an, "Solution", None)
    # 预先准备纯钢壳应力对象（若勾选了 shell_ext / shell_int）
    wanted_kinds = payload.get("kinds") or [
        "geometry", "mesh", "hydrostatic", "total_stress", "total_deform", "shell_ext", "shell_int"
    ]
    custom_tasks = payload.get("tasks")  # 若传自定义任务列表则按自定义任务跑

    def _find_obj_by_oid(oid):
        if not oid:
            return None
        try:
            return ext.DataModel.GetObjectById(int(oid))
        except Exception:
            return None

    hydro_obj = None
    for ch in list(_safe(an, "Children", []) or []):
        if (not _safe(ch, "Suppressed", False)) and (u"HydrostaticPressure" in _txt(_safe(ch, "DataModelObjectCategory", u""))):
            hydro_obj = ch
            break

    ov_stress_obj = _find_obj_by_oid(metrics["overall_stress"]["oid"]) if metrics.get("overall_stress") else None
    ov_deform_obj = _find_obj_by_oid(metrics["overall_deform"]["oid"]) if metrics.get("overall_deform") else None
    shell_obj = None
    if ("shell_ext" in wanted_kinds) or ("shell_int" in wanted_kinds):
        shell_obj = _find_or_create_pure_shell_stress(an, payload)
        if shell_obj is not None:
            # 刷新一次 metrics 以便拿到最新纯钢壳极值
            metrics = _collect_case_metrics_core(an)

    # 组装执行任务清单
    tasks = []
    if isinstance(custom_tasks, list) and custom_tasks:
        tasks = custom_tasks
    else:
        tag_c = re.sub(r'[^A-Za-z0-9_\-\+\.]', '_', _txt(payload.get("case_tag") or case_code))
        if "geometry" in wanted_kinds:
            tasks.append({
                "kind": "geometry", "filename": "01_简化后整体模型.png", "title": u"简化后模型",
                "target_obj": _safe(model, "Geometry", None), "view": cams["iso"]["view"], "up": cams["iso"]["up"],
                "legend": "none", "show_max": False,
            })
        if "mesh" in wanted_kinds:
            tasks.append({
                "kind": "mesh", "filename": "02_网格化模型.png", "title": u"网格化模型",
                "target_obj": _safe(model, "Mesh", None), "view": cams["iso"]["view"], "up": cams["iso"]["up"],
                "legend": "none", "show_max": False,
            })
        if "hydrostatic" in wanted_kinds and hydro_obj is not None:
            tasks.append({
                "kind": "hydrostatic", "filename": "03_静液压力_%s.png" % tag_c, "title": u"静液压力分布（%s）" % tag_c,
                "target_obj": hydro_obj, "view": cams["hydro_cam"]["view"], "up": cams["hydro_cam"]["up"],
                "enforce_top": False, "section": cams["hydro_plane"], "legend": "reset", "show_max": False,
            })
        if "loads" in wanted_kinds:
            # 通用载荷边界总览图：激活 Analysis 节点展示当前全部载荷与约束箭头
            tasks.append({
                "kind": "loads", "filename": "03_载荷与边界_%s.png" % tag_c, "title": u"载荷与边界条件（%s）" % tag_c,
                "target_obj": an, "view": cams["iso"]["view"], "up": cams["iso"]["up"],
                "legend": "none", "show_max": False,
            })
        if "total_stress" in wanted_kinds and ov_stress_obj is not None:
            tasks.append({
                "kind": "total_stress", "filename": "04_整体应力_%s.png" % tag_c, "title": u"%s 整体等效应力（上限 %.0f MPa）" % (tag_c, allow_mpa),
                "target_obj": ov_stress_obj, "view": cams["ov_stress_cam"]["view"], "up": cams["ov_stress_cam"]["up"],
                "legend": "allowable", "allowable_mpa": allow_mpa, "show_max": show_max,
            })
        if "total_deform" in wanted_kinds and ov_deform_obj is not None:
            tasks.append({
                "kind": "total_deform", "filename": "05_整体位移_%s.png" % tag_c, "title": u"%s 整体总位移" % tag_c,
                "target_obj": ov_deform_obj, "view": cams["ov_deform_cam"]["view"], "up": cams["ov_deform_cam"]["up"],
                "legend": "reset", "show_max": show_max,
            })
        if "shell_ext" in wanted_kinds and shell_obj is not None:
            tasks.append({
                "kind": "shell_ext", "filename": "06_纯钢壳外部应力_%s.png" % tag_c, "title": u"%s 无钢筋纯钢壳外部应力（上限 %.0f MPa）" % (tag_c, allow_mpa),
                "target_obj": shell_obj, "view": cams["sh_ext_cam"]["view"], "up": cams["sh_ext_cam"]["up"],
                "legend": "allowable", "allowable_mpa": allow_mpa, "show_max": show_max,
            })
        if "shell_int" in wanted_kinds and shell_obj is not None:
            tasks.append({
                "kind": "shell_int", "filename": "07_纯钢壳内部俯视应力_%s.png" % tag_c, "title": u"%s 无钢筋纯钢壳内部及底部俯视应力（上限 %.0f MPa）" % (tag_c, allow_mpa),
                "target_obj": shell_obj, "view": cams["sh_int_cam"]["view"], "up": cams["sh_int_cam"]["up"],
                "section": cams["sh_int_plane"], "legend": "allowable", "allowable_mpa": allow_mpa, "show_max": show_max,
            })
        # 追加方案记忆里用户自定义的任意树节点截图（按 oid 或名称关键词匹配 + 自定义视角/剖切）
        custom_shots = payload.get("custom_shots") or []
        for cidx, cs in enumerate(custom_shots):
            if not isinstance(cs, dict):
                continue
            tobj = None
            if cs.get("target_oid"):
                tobj = _find_obj_by_oid(cs.get("target_oid"))
            if tobj is None and cs.get("target_match"):
                kw = _txt(cs.get("target_match")).strip().lower()
                if sol is not None:
                    for ch in list(_safe(sol, "Children", []) or []):
                        if kw in _txt(_safe(ch, "Name", u"")).lower():
                            tobj = ch
                            break
                if tobj is None:
                    for ch in list(_safe(an, "Children", []) or []):
                        if kw in _txt(_safe(ch, "Name", u"")).lower():
                            tobj = ch
                            break
            if tobj is None:
                continue
            cs_title = _txt(cs.get("title") or _safe(tobj, "Name", u"自定义视图"))
            cs_fn = re.sub(r'[\\/:*?"<>|]+', '_', cs_title)[:48]
            sec_obj = None
            smode = str(cs.get("section_mode") or "none")
            if smode == "cut_z_60":
                sec_obj = cams["sh_int_plane"]
            elif smode == "cut_x":
                sec_obj = {"center": [0.5*(model_bb[0]+model_bb[3]), 0.5*(model_bb[1]+model_bb[4]), 0.5*(model_bb[2]+model_bb[5])], "dir": [-1.0, 0.0, 0.0]}
            elif smode == "cut_y":
                sec_obj = {"center": [0.5*(model_bb[0]+model_bb[3]), 0.5*(model_bb[1]+model_bb[4]), 0.5*(model_bb[2]+model_bb[5])], "dir": [0.0, -1.0, 0.0]}
            elif isinstance(cs.get("section"), dict):
                sec_obj = cs.get("section")
            tasks.append({
                "kind": "custom_%d" % (cidx + 1),
                "filename": "C%02d_%s_%s.png" % (cidx + 1, cs_fn, tag_c),
                "title": cs_title,
                "target_obj": tobj,
                "view": cs.get("view") or cams["iso"]["view"],
                "up": cs.get("up") or [0.0, 0.0, 1.0],
                "enforce_top": bool(cs.get("enforce_top", True)),
                "section": sec_obj,
                "legend": cs.get("legend") or ("allowable" if u"Stress" in _txt(_safe(tobj, "DataModelObjectCategory", u"")) else "reset"),
                "allowable_mpa": float(cs.get("allowable_mpa") or allow_mpa),
                "show_max": bool(cs.get("show_max", show_max)),
            })

    exported = []
    errors = []
    g = ext.Graphics
    prev_show_max = None
    prev_show_min = None
    try:
        prev_show_max = _safe(g.ViewOptions.ResultPreference, "ShowMaximum", None)
        prev_show_min = _safe(g.ViewOptions.ResultPreference, "ShowMinimum", None)
    except Exception:
        pass

    try:
        for t in tasks:
            temp_planes = []
            temp_labels = []
            try:
                tobj = t.get("target_obj")
                if tobj is None and t.get("target_oid"):
                    tobj = _find_obj_by_oid(t.get("target_oid"))
                if tobj is None:
                    errors.append({"kind": t.get("kind"), "error": u"未找到对应树节点对象"})
                    continue

                try:
                    tobj.Activate()
                except Exception:
                    pass

                # 结果 Max/Min 标注统一性
                try:
                    g.ViewOptions.ResultPreference.ShowMaximum = bool(t.get("show_max", show_max))
                    g.ViewOptions.ResultPreference.ShowMinimum = False
                except Exception:
                    pass

                # 图例卡尺
                lmode = t.get("legend") or "reset"
                if lmode == "allowable":
                    _apply_legend_settings(float(t.get("allowable_mpa") or allow_mpa))
                elif lmode == "reset":
                    _apply_legend_settings(None)

                # 临时剖切面
                sec = t.get("section")
                if isinstance(sec, dict) and sec.get("center") and sec.get("dir"):
                    sp = _add_temp_section_plane(ext, sec["center"], sec["dir"])
                    temp_planes.append(sp)

                # 临时 3D 标号标签
                lbl_specs = t.get("labels") or []
                if lbl_specs:
                    for ls_item in lbl_specs:
                        try:
                            lb = g.LabelManager.CreateLabel(tobj)
                            lb.Scoping.Node = int(ls_item["node_id"])
                            lb.Note = _txt(ls_item.get("note") or u"")
                            try:
                                lb.ShowAlways = True
                            except Exception:
                                pass
                            temp_labels.append(lb)
                        except Exception:
                            pass

                # 相机视角与适配缩放
                _set_camera_safe(
                    ext,
                    t.get("view") or [0.78, 0.82, 0.42],
                    t.get("up") or [0.0, 0.0, 1.0],
                    zoom=float(t.get("zoom") if t.get("zoom") is not None else zoom),
                    enforce_top_down=bool(t.get("enforce_top", True)),
                )

                fname = _txt(t.get("filename") or ("shot_%d.png" % (len(exported) + 1)))
                fpath = os.path.join(out_dir, fname)
                ok_img = _export_viewport_png(ext, fpath, width=width, height=height)
                if ok_img:
                    exported.append({
                        "kind": t.get("kind") or "custom",
                        "filename": fname,
                        "title": _txt(t.get("title") or fname),
                        "path": fpath,
                        "width": width,
                        "height": height,
                        "view": t.get("view"),
                        "sectioned": bool(temp_planes),
                        "label_count": len(temp_labels),
                    })
                else:
                    errors.append({"kind": t.get("kind"), "error": u"ExportImage 未生成文件"})
            except Exception as e_task:
                errors.append({"kind": t.get("kind"), "error": _txt(e_task)[:200]})
            finally:
                _cleanup_labels(ext, temp_labels)
                _cleanup_section_planes(ext, temp_planes)
    finally:
        # 恢复原始显示状态
        try:
            if prev_show_max is not None:
                g.ViewOptions.ResultPreference.ShowMaximum = prev_show_max
            if prev_show_min is not None:
                g.ViewOptions.ResultPreference.ShowMinimum = prev_show_min
        except Exception:
            pass

    return {
        "ok": True,
        "out_dir": out_dir,
        "case_code": case_code,
        "allowable_mpa": allow_mpa,
        "exported": exported,
        "errors": errors,
        "case_metrics": metrics,
    }


def _describe_red_zone_point(x_mm, y_mm, z_mm, bb_mm, is_internal):
    """根据相对包围盒坐标自动生成工程中文部位描述与所属罐"""
    x0, y0, z0, x1, y1, z1 = bb_mm
    xc = 0.5 * (x0 + x1)
    yc = 0.5 * (y0 + y1)
    dx = max(1.0, x1 - x0)
    dy = max(1.0, y1 - y0)
    dz = max(1.0, z1 - z0)
    rz = (z_mm - z0) / dz

    # 判断双罐归属（双罐通常沿 Y 或 X 分列；若 dy > 0.7 * dx 且两罐分居 Y 两侧，按 Y 分 TankN/TankP）
    tank = u"TankN（+Y侧罐）" if y_mm >= yc else u"TankP（-Y侧罐）"
    if dx > dy * 1.4:
        tank = u"TankN（+X侧罐）" if x_mm >= xc else u"TankP（-X侧罐）"

    sx = u"+X侧" if x_mm >= xc else u"-X侧"
    sy = u"+Y侧" if y_mm >= yc else u"-Y侧"

    if is_internal:
        near_edge = (abs(x_mm - x0) < 120 or abs(x_mm - x1) < 120 or abs(y_mm - y0) < 120 or abs(y_mm - y1) < 120)
        if near_edge:
            desc = u"内部底板%s底筋焊缝根部" % sy
        else:
            desc = u"内部底板%s/%s加强筋根部" % (sx, sy)
        return tank, desc

    # 外部区域高度分区
    if rz >= 0.75:
        h_lbl = u"上部"
    elif rz >= 0.35:
        h_lbl = u"中上部"
    else:
        h_lbl = u"中下部"

    # 是否在四角 45° 斜角附近
    rx_edge = min(abs(x_mm - x0), abs(x_mm - x1)) / dx
    ry_edge = min(abs(y_mm - y0), abs(y_mm - y1)) / dy
    if rx_edge < 0.14 and ry_edge < 0.14:
        desc = u"%s(%s,%s)45°斜角棱边" % (h_lbl, sx[:2], sy[:2])
    elif 0.55 <= rz <= 0.78:
        desc = u"上中阶梯夹角处（%s%s）" % (sx, sy)
    elif rx_edge < ry_edge:
        desc = u"%s%s外侧壁板局部" % (h_lbl, sx)
    else:
        desc = u"%s%s外侧壁板局部" % (h_lbl, sy)
    return tank, desc


def op_extract_red_zones(payload):
    """提取纯钢壳等效应力超许用红区，执行内外分区 3D NMS 聚类，并可选导出 3D 标号云图"""
    payload = payload or {}
    ext = _extapi()
    model = _model()
    an = _get_analysis(payload)
    if an is None:
        return {"ok": False, "error": u"未找到 Static Structural 分析节点"}

    res_obj = _find_or_create_pure_shell_stress(an, payload)
    if res_obj is None:
        return {"ok": False, "error": u"未找到无钢筋纯钢壳等效应力结果（可先在步骤 7 一键提取纯钢壳应力）"}

    allow_mpa = float(payload.get("allowable_mpa") if payload.get("allowable_mpa") is not None else 188.0)
    min_dist_mm = float(payload.get("min_dist_mm") if payload.get("min_dist_mm") is not None else 185.0)
    bottom_thresh_mm = float(payload.get("bottom_thresh_mm") if payload.get("bottom_thresh_mm") is not None else 130.0)
    max_ext = int(payload.get("max_ext") or 16)
    max_int = int(payload.get("max_int") or 12)

    try:
        res_obj.Activate()
    except Exception:
        pass
    pd = _safe(res_obj, "PlotData", None)
    if pd is None:
        return {"ok": False, "error": u"结果 PlotData 不可用，请先确保求解完成并 EvaluateAllResults"}

    mesh_data = ext.DataModel.MeshDataByName("Global")
    if mesh_data is None:
        return {"ok": False, "error": u"无法读取 Global MeshData 节点坐标"}

    node_ids = list(pd["Node"])
    vals = list(pd["Values"])
    if not node_ids or not vals:
        return {"ok": False, "error": u"PlotData 节点数组为空"}

    # 校验应力单位（确保统一为 MPa）
    ref_max = _q_float(_safe(res_obj, "Maximum", None), None)
    raw_max = max(float(v) for v in vals)
    stress_scale = 1.0
    if ref_max and ref_max > 0 and raw_max > ref_max * 100.0:
        stress_scale = 1e-6  # Pa -> MPa
    elif raw_max > 1e6:
        stress_scale = 1e-6

    # 探测节点坐标单位（m -> mm）并统计结果整体包围盒
    sample_n = mesh_data.NodeById(int(node_ids[0]))
    coord_scale = 1000.0
    if sample_n is not None and max(abs(float(sample_n.X)), abs(float(sample_n.Y)), abs(float(sample_n.Z))) > 25.0:
        coord_scale = 1.0

    bb_mm = [1e30, 1e30, 1e30, -1e30, -1e30, -1e30]
    # 采样 2000 点快速估包围盒 + 全量提取超限点
    step_s = max(1, len(node_ids) // 2000)
    for i in range(0, len(node_ids), step_s):
        nd = mesh_data.NodeById(int(node_ids[i]))
        if nd is None:
            continue
        x, y, z = float(nd.X) * coord_scale, float(nd.Y) * coord_scale, float(nd.Z) * coord_scale
        if x < bb_mm[0]: bb_mm[0] = x
        if y < bb_mm[1]: bb_mm[1] = y
        if z < bb_mm[2]: bb_mm[2] = z
        if x > bb_mm[3]: bb_mm[3] = x
        if y > bb_mm[4]: bb_mm[4] = y
        if z > bb_mm[5]: bb_mm[5] = z

    over_nodes = []
    for i in range(min(len(node_ids), len(vals))):
        sv = float(vals[i]) * stress_scale
        if sv >= allow_mpa:
            nid = int(node_ids[i])
            nd = mesh_data.NodeById(nid)
            if nd is None:
                continue
            x, y, z = float(nd.X) * coord_scale, float(nd.Y) * coord_scale, float(nd.Z) * coord_scale
            if z < bb_mm[2]: bb_mm[2] = z
            if z > bb_mm[5]: bb_mm[5] = z
            over_nodes.append((sv, nid, x, y, z))

    over_nodes.sort(key=lambda t: t[0], reverse=True)
    z_cut_mm = bb_mm[2] + bottom_thresh_mm

    ext_cands = [t for t in over_nodes if t[4] > z_cut_mm]
    int_cands = [t for t in over_nodes if t[4] <= z_cut_mm]

    def _nms_3d(cands, min_d, limit):
        picked = []
        d2_min = min_d * min_d
        for sv, nid, x, y, z in cands:
            too_close = False
            for _, _, px, py, pz in picked:
                dx = x - px; dy = y - py; dz = z - pz
                if dx * dx + dy * dy + dz * dz < d2_min:
                    too_close = True
                    break
            if not too_close:
                picked.append((sv, nid, x, y, z))
                if len(picked) >= limit:
                    break
        return picked

    picked_ext = _nms_3d(ext_cands, min_dist_mm, max_ext)
    picked_int = _nms_3d(int_cands, min_dist_mm, max_int)

    points = []
    idx_p = 1
    for zone_name, plist, is_int in (("external", picked_ext, False), ("internal", picked_int, True)):
        for sv, nid, x, y, z in plist:
            tank, desc = _describe_red_zone_point(x, y, z, bb_mm, is_int)
            pid_str = "P%d" % idx_p
            idx_p += 1
            points.append({
                "label": pid_str,
                "zone": zone_name,
                "zone_cn": u"内部/底板" if is_int else u"外部侧壁",
                "node_id": nid,
                "tank": tank,
                "desc": desc,
                "x_mm": round(x, 1),
                "y_mm": round(y, 1),
                "z_mm": round(z, 1),
                "stress_mpa": round(sv, 2),
                "ratio": round(sv / allow_mpa, 2),
                "note": "%s (%.0f)" % (pid_str, sv),
            })

    # 可选：直接导出带 P1~Pn 3D 标号的红区云图
    exported_imgs = []
    if payload.get("export_images", True) and points:
        out_dir = _txt(payload.get("out_dir") or u"").strip()
        if not out_dir:
            out_dir = os.path.join(ROOT, "reports", "red_zones_" + time.strftime("%Y%m%d_%H%M%S"))
        metrics = _collect_case_metrics_core(an)
        case_code = _txt(payload.get("case_code") or metrics["case_dir"]["code"] or u"Y-").strip()
        model_bb = _get_model_bbox_m(model)
        tank_bb = _get_model_bbox_m(model, body_filter=lambda nm: ("steeljacket" in nm.lower()) or (u"钢壳" in nm) or ("tank" in nm.lower()))
        cams = _default_cameras_for_case(case_code, model_bb, tank_bb)

        ext_pts = [p for p in points if p["zone"] == "external"]
        int_pts = [p for p in points if p["zone"] == "internal"]
        tasks = []

        # 若两罐外部红点均较多（各>=3），自动分罐出图防跨罐重叠
        ext_n = [p for p in ext_pts if "TankN" in p["tank"]]
        ext_p = [p for p in ext_pts if "TankP" in p["tank"]]
        if len(ext_n) >= 3 and len(ext_p) >= 3:
            v_ext = cams["sh_ext_cam"]["view"]
            tasks.append({
                "kind": "red_ext_tankn", "filename": "红区标注_01_TankN外部.png",
                "title": u"无钢筋纯钢壳红区标注 — TankN 外部（%d 点）" % len(ext_n),
                "target_obj": res_obj, "view": [v_ext[0], abs(v_ext[1]), max(0.35, v_ext[2])], "up": [0.0, 0.0, 1.0],
                "legend": "allowable", "allowable_mpa": allow_mpa, "show_max": True,
                "labels": [{"node_id": p["node_id"], "note": p["note"]} for p in ext_n],
                "point_labels": [p["label"] for p in ext_n],
            })
            tasks.append({
                "kind": "red_ext_tankp", "filename": "红区标注_02_TankP外部.png",
                "title": u"无钢筋纯钢壳红区标注 — TankP 外部（%d 点）" % len(ext_p),
                "target_obj": res_obj, "view": [v_ext[0], -abs(v_ext[1]), max(0.35, v_ext[2])], "up": [0.0, 0.0, 1.0],
                "legend": "allowable", "allowable_mpa": allow_mpa, "show_max": True,
                "labels": [{"node_id": p["node_id"], "note": p["note"]} for p in ext_p],
                "point_labels": [p["label"] for p in ext_p],
            })
        elif ext_pts:
            tasks.append({
                "kind": "red_ext_all", "filename": "红区标注_01_纯钢壳外部.png",
                "title": u"无钢筋纯钢壳红区标注 — 外部侧壁（%d 点）" % len(ext_pts),
                "target_obj": res_obj, "view": cams["sh_ext_cam"]["view"], "up": cams["sh_ext_cam"]["up"],
                "legend": "allowable", "allowable_mpa": allow_mpa, "show_max": True,
                "labels": [{"node_id": p["node_id"], "note": p["note"]} for p in ext_pts],
                "point_labels": [p["label"] for p in ext_pts],
            })

        if int_pts:
            tasks.append({
                "kind": "red_int", "filename": "红区标注_03_内部及底板俯视.png",
                "title": u"无钢筋纯钢壳红区标注 — 内部及底板俯视（%d 点）" % len(int_pts),
                "target_obj": res_obj, "view": cams["sh_int_cam"]["view"], "up": cams["sh_int_cam"]["up"],
                "section": cams["sh_int_plane"],
                "legend": "allowable", "allowable_mpa": allow_mpa, "show_max": True,
                "labels": [{"node_id": p["node_id"], "note": p["note"]} for p in int_pts],
                "point_labels": [p["label"] for p in int_pts],
            })

        if tasks:
            exp_res = op_export_report_images({
                "out_dir": out_dir,
                "allowable_mpa": allow_mpa,
                "show_max": True,
                "tasks": tasks,
            })
            # 关联每张图对应的点号列表，供图文对照 Word 紧跟对应子表
            pl_map = dict((t["filename"], t.get("point_labels") or []) for t in tasks)
            for item in (exp_res.get("exported") or []):
                item["point_labels"] = pl_map.get(item["filename"], [])
                exported_imgs.append(item)

    return {
        "ok": True,
        "result_oid": int(_safe(res_obj, "ObjectId", 0) or 0),
        "result_name": _txt(_safe(res_obj, "Name", u"")),
        "allowable_mpa": allow_mpa,
        "min_dist_mm": min_dist_mm,
        "bottom_thresh_mm": bottom_thresh_mm,
        "z_bottom_mm": round(bb_mm[2], 1),
        "total_over_nodes": len(over_nodes),
        "ext_count": len(picked_ext),
        "int_count": len(picked_int),
        "points": points,
        "exported_images": exported_imgs,
    }


OPS["mesh_error_forensics"] = op_mesh_error_forensics
OPS["highlight_faces"] = op_highlight_faces
OPS["rebind_controls"] = op_rebind_controls
OPS["refresh_geometry"] = op_refresh_geometry
OPS["reload_self"] = op_reload_self
OPS["analyze_contacts"] = op_analyze_contacts
OPS["focus_contact"] = op_focus_contact
OPS["modify_contacts"] = op_modify_contacts
OPS["export_mech_3d"] = op_export_mech_3d
OPS["solve_audit"] = op_solve_audit
OPS["solve_fix_contacts"] = op_solve_fix_contacts
OPS["solve_set_params"] = op_solve_set_params
OPS["result_preview_faces"] = op_result_preview_faces
OPS["result_extract_faces"] = op_result_extract_faces
def op_capture_current_camera(payload):
    """读取用户当前在 Mechanical 视口手动调好的视角 (ViewVector / UpVector) 与活动对象，方便直接存入方案记忆！"""
    ext = _extapi()
    cam = ext.Graphics.Camera
    vv = cam.ViewVector
    uv = cam.UpVector
    act_name, act_oid, act_cat = u"", 0, u""
    try:
        sel_objs = list(_safe(ext.DataModel.Tree, "ActiveObjects", []) or [])
        if sel_objs:
            o = sel_objs[0]
            act_name = _txt(_safe(o, "Name", u""))
            act_oid = int(_safe(o, "ObjectId", 0) or 0)
            act_cat = _txt(_safe(o, "DataModelObjectCategory", u""))
    except Exception:
        pass
    return {
        "ok": True,
        "view": [round(float(vv.X), 4), round(float(vv.Y), 4), round(float(vv.Z), 4)],
        "up": [round(float(uv.X), 4), round(float(uv.Y), 4), round(float(uv.Z), 4)],
        "active_object": {"oid": act_oid, "name": act_name, "category": act_cat},
    }


def _probe_result_peak_xyz_m(ext, res_obj):
    """读取指定结果对象最大值节点的真实 3D 坐标 [x, y, z] (单位: m)，供 AI 判断热点位于哪一侧/内部是否需要剖切"""
    try:
        pd = _safe(res_obj, "PlotData", None)
        if pd is None:
            return None
        nids = list(pd["Node"])
        vals = list(pd["Values"])
        if not nids or not vals:
            return None
        best_i = 0
        best_v = float(vals[0])
        for i in range(1, min(len(nids), len(vals))):
            v = float(vals[i])
            if v > best_v:
                best_v = v
                best_i = i
        mesh_data = ext.DataModel.MeshDataByName("Global")
        if mesh_data is None:
            return None
        nd = mesh_data.NodeById(int(nids[best_i]))
        if nd is None:
            return None
        x, y, z = float(nd.X), float(nd.Y), float(nd.Z)
        if max(abs(x), abs(y), abs(z)) > 25.0:
            x, y, z = x / 1000.0, y / 1000.0, z / 1000.0
        return [round(x, 3), round(y, 3), round(z, 3)]
    except Exception:
        return None


def op_collect_shot_context(payload):
    """采集完整空间几何+载荷+结果峰值 3D 位置，供 AI 智能规划最清晰的截图视角与剖切面"""
    ext = _extapi()
    model = _model()
    an = _get_analysis(payload)
    if an is None:
        return {"ok": False, "error": u"未找到 Static Structural 分析节点"}

    metrics = _collect_case_metrics_core(an)
    model_bb = _get_model_bbox_m(model)
    tank_bb = _get_model_bbox_m(model, body_filter=lambda nm: ("steeljacket" in nm.lower()) or (u"钢壳" in nm) or ("tank" in nm.lower()))
    sol = _safe(an, "Solution", None)
    geom_oid = int(_safe(_safe(model, "Geometry", None), "ObjectId", 0) or 0)
    mesh_oid = int(_safe(_safe(model, "Mesh", None), "ObjectId", 0) or 0)
    an_oid = int(_safe(an, "ObjectId", 0) or 0)

    # 采集关键结果（整体应力/位移、纯钢壳应力等）的最大值节点 3D 坐标
    key_oids = set()
    for k in ("overall_stress", "overall_deform", "shell_stress", "shell_deform", "pe_stress"):
        if metrics.get(k) and metrics[k].get("oid"):
            key_oids.add(int(metrics[k]["oid"]))
    peak_coords = {}
    if sol is not None and key_oids:
        for ch in list(_safe(sol, "Children", []) or []):
            oid = int(_safe(ch, "ObjectId", 0) or 0)
            if oid in key_oids:
                pt = _probe_result_peak_xyz_m(ext, ch)
                if pt is not None:
                    peak_coords[str(oid)] = pt

    return {
        "ok": True,
        "geometry_oid": geom_oid,
        "mesh_oid": mesh_oid,
        "analysis_oid": an_oid,
        "model_bbox_m": [round(x, 3) for x in model_bb],
        "focus_bbox_m": [round(x, 3) for x in tank_bb],
        "peak_coords_m": peak_coords,
        "case_metrics": metrics,
    }


def op_locate_solver_entities(payload):
    """按求解报错中的 Node ID / Element ID 反查真实中文零件名与 3D 坐标(mm)，并采集 Mechanical 界面 Messages"""
    payload = payload or {}
    ext = _extapi()
    req_nodes = []
    for x in (payload.get("node_ids") or [])[:25]:
        try:
            req_nodes.append(int(x))
        except Exception:
            pass
    req_elems = []
    for x in (payload.get("element_ids") or [])[:25]:
        try:
            req_elems.append(int(x))
        except Exception:
            pass

    md = None
    try:
        md = ext.DataModel.MeshDataByName("Global")
    except Exception:
        md = None

    # 判断 MeshData 坐标单位（m -> mm）
    coord_scale = 1000.0
    if md is not None:
        try:
            u_str = _txt(_safe(md, "Unit", u"")).lower()
            if u_str == u"mm" or u"millimeter" in u_str:
                coord_scale = 1.0
            elif u_str == u"m" or u"meter" in u_str:
                coord_scale = 1000.0
        except Exception:
            pass

    # 构建 GeoBody.Id -> {body_oid, body_name, material} 映射表
    body_by_gid = {}
    try:
        for b in _bodies():
            try:
                gb = b.GetGeoBody()
                if gb is not None:
                    body_by_gid[int(gb.Id)] = {
                        "body_oid": int(_safe(b, "ObjectId", 0) or 0),
                        "body_name": _txt(_safe(b, "Name", u"")),
                        "material": _txt(_safe(b, "Material", u"")),
                    }
            except Exception:
                continue
    except Exception:
        pass

    geo_data = None
    try:
        geo_data = ext.DataModel.GeoData
    except Exception:
        geo_data = None

    def _resolve_body_from_gids(gids):
        if not gids:
            return None
        for gid in gids:
            try:
                gi = int(gid)
            except Exception:
                continue
            if gi in body_by_gid:
                return body_by_gid[gi]
            if geo_data is not None:
                try:
                    ent = geo_data.GeoEntityById(gi)
                    if ent is not None:
                        bs = _safe(ent, "Bodies", None)
                        if bs:
                            for gb in bs:
                                gbi = int(gb.Id)
                                if gbi in body_by_gid:
                                    return body_by_gid[gbi]
                        b1 = _safe(ent, "Body", None)
                        if b1 is not None and int(b1.Id) in body_by_gid:
                            return body_by_gid[int(b1.Id)]
                except Exception:
                    continue
        return None

    def _extract_gids(obj):
        gids = []
        for attr in ("BodyIds", "GeoEntityIds"):
            try:
                v = getattr(obj, attr, None)
                if v:
                    for x in v:
                        xi = int(x)
                        if xi not in gids:
                            gids.append(xi)
            except Exception:
                pass
        return gids

    nodes_out = {}
    elems_out = {}
    if md is not None:
        for nid in req_nodes:
            try:
                nd = md.NodeById(nid)
                if nd is None:
                    nodes_out[str(nid)] = {"found": False, "note": u"未在主网格中找到（可能为求解器内部远程点/约束节点）"}
                    continue
                x, y, z = float(nd.X) * coord_scale, float(nd.Y) * coord_scale, float(nd.Z) * coord_scale
                binfo = _resolve_body_from_gids(_extract_gids(nd))
                if binfo is None:
                    # 回退：通过该节点连接的第一个单元反查所属体
                    try:
                        ceids = list(_safe(nd, "ConnectedElementIds", []) or [])
                        for ceid in ceids[:3]:
                            cel = md.ElementById(int(ceid))
                            if cel is not None:
                                binfo = _resolve_body_from_gids(_extract_gids(cel))
                                if binfo:
                                    break
                    except Exception:
                        pass
                rec = {
                    "found": True,
                    "node_id": nid,
                    "xyz_mm": [round(x, 1), round(y, 1), round(z, 1)],
                    "body_name": binfo["body_name"] if binfo else u"",
                    "body_oid": binfo["body_oid"] if binfo else None,
                    "material": binfo["material"] if binfo else u"",
                }
                nodes_out[str(nid)] = rec
            except Exception as e:
                nodes_out[str(nid)] = {"found": False, "note": _txt(e)[:120]}

        for eid in req_elems:
            try:
                el = md.ElementById(eid)
                if el is None:
                    elems_out[str(eid)] = {
                        "found": False,
                        "is_solver_aux": True,
                        "note": u"求解器内部生成的辅助单元（接触/目标/表面载荷单元，非主结构实体网格）",
                    }
                    continue
                et = _txt(_safe(el, "Type", u""))
                cnids = []
                try:
                    cnids = list(_safe(el, "CornerNodeIds", []) or _safe(el, "NodeIds", []) or [])
                except Exception:
                    cnids = []
                xs, ys, zs = [], [], []
                for cn in cnids[:8]:
                    try:
                        cnd = md.NodeById(int(cn))
                        if cnd is not None:
                            xs.append(float(cnd.X) * coord_scale)
                            ys.append(float(cnd.Y) * coord_scale)
                            zs.append(float(cnd.Z) * coord_scale)
                    except Exception:
                        pass
                xyz = [round(sum(xs) / len(xs), 1), round(sum(ys) / len(ys), 1), round(sum(zs) / len(zs), 1)] if xs else None
                binfo = _resolve_body_from_gids(_extract_gids(el))
                if binfo is None and cnids:
                    try:
                        cnd0 = md.NodeById(int(cnids[0]))
                        if cnd0 is not None:
                            binfo = _resolve_body_from_gids(_extract_gids(cnd0))
                    except Exception:
                        pass
                if (not xyz) and (not et) and (binfo is None):
                    elems_out[str(eid)] = {
                        "found": False,
                        "is_solver_aux": True,
                        "note": u"求解器内部辅助单元（接触/目标/表面载荷单元，非主结构实体网格）",
                    }
                else:
                    elems_out[str(eid)] = {
                        "found": True,
                        "element_id": eid,
                        "elem_type": et,
                        "xyz_mm": xyz,
                        "body_name": binfo["body_name"] if binfo else u"",
                        "body_oid": binfo["body_oid"] if binfo else None,
                        "material": binfo["material"] if binfo else u"",
                    }
            except Exception as e:
                elems_out[str(eid)] = {"found": False, "note": _txt(e)[:120]}

    # 同步采集 Mechanical 界面 Messages（捕获预求解错误、网格报错、载荷/接触失效等）
    mech_msgs = []
    if payload.get("include_messages", True):
        try:
            all_msgs = list(ext.Application.Messages)
            for m in reversed(all_msgs[-80:]):
                sev = _txt(_safe(m, "Severity", u""))
                sl = sev.lower()
                if (u"error" not in sl) and (u"warn" not in sl):
                    continue
                txt = _txt(_safe(m, "DisplayString", u""))
                if not txt:
                    continue
                sname = u""
                soid = None
                try:
                    src = _safe(m, "Source", None)
                    if src is not None:
                        sname = _txt(_safe(src, "Name", u""))
                        soid = _safe(src, "ObjectId", None)
                except Exception:
                    pass
                mech_msgs.append({
                    "severity": sev,
                    "text": txt[:500],
                    "source": sname,
                    "source_oid": int(soid) if soid is not None else None,
                    "time": _txt(_safe(m, "TimeStamp", u"")),
                })
                if len(mech_msgs) >= 35:
                    break
        except Exception:
            pass

    return {
        "ok": True,
        "nodes": nodes_out,
        "elements": elems_out,
        "mech_messages": mech_msgs,
        "mesh_available": (md is not None),
    }


def op_focus_solver_location(payload):
    """在 Mechanical 3D 视口中一键高亮定位报错对象（接触对 / 零件 / 网格节点或单元）"""
    payload = payload or {}
    ext = _extapi()
    contact_oid = payload.get("contact_oid")
    if contact_oid is not None:
        return op_focus_contact({"oid": contact_oid})

    node_ids = [int(x) for x in (payload.get("node_ids") or []) if x is not None][:200]
    elem_ids = [int(x) for x in (payload.get("element_ids") or []) if x is not None][:200]
    body_oid = payload.get("body_oid")
    body_name = payload.get("body_name") or u""

    # 1. 优先尝试在 3D 视口直接选中报错节点或单元（最精准！）
    if elem_ids or node_ids:
        try:
            from Ansys.ACT.Interfaces.Common import SelectionTypeEnum as _STE
            from System.Collections.Generic import List as _NetList
            if elem_ids and hasattr(_STE, "MeshElements"):
                sel = ext.SelectionManager.CreateSelectionInfo(_STE.MeshElements)
                nl = _NetList[int]()
                for x in elem_ids:
                    nl.Add(x)
                sel.Ids = nl
                ext.SelectionManager.NewSelection(sel)
                try:
                    ext.Graphics.Camera.SetFit()
                except Exception:
                    pass
                return {"ok": True, "mode": u"mesh_elements", "count": len(elem_ids), "label": u"单元 %s" % u", ".join(str(x) for x in elem_ids[:4])}
            if node_ids and hasattr(_STE, "MeshNodes"):
                sel = ext.SelectionManager.CreateSelectionInfo(_STE.MeshNodes)
                nl = _NetList[int]()
                for x in node_ids:
                    nl.Add(x)
                sel.Ids = nl
                ext.SelectionManager.NewSelection(sel)
                try:
                    ext.Graphics.Camera.SetFit()
                except Exception:
                    pass
                return {"ok": True, "mode": u"mesh_nodes", "count": len(node_ids), "label": u"节点 %s" % u", ".join(str(x) for x in node_ids[:4])}
        except Exception:
            pass

    # 2. 回退：选中报错所在的实体/壳体零件并缩放到视口中心
    if body_oid is not None or body_name:
        r = op_focus_contact({"body_oid": body_oid, "body_name": body_name})
        if r and r.get("ok"):
            r["mode"] = u"body"
            return r

    return {"ok": False, "error": u"未找到可在 Mechanical 中直接高亮的几何/网格实体（可能为求解器内部辅助单元）"}


def op_apply_solver_fixes(payload):
    """按 AI 诊断输出的结构化修复清单，在 Mechanical 中自动批量落地执行并返回逐项结果"""
    payload = payload or {}
    fixes = payload.get("fixes") or []
    if not isinstance(fixes, list) or not fixes:
        return {"ok": False, "error": u"没有待执行的修复项"}

    ext = _extapi()
    model = _model()
    mesh = _mesh()
    import System

    def _set_enum_smart(obj, prop_name, val_raw):
        cur = _safe(obj, prop_name, None)
        if cur is None:
            return False, u"对象不支持属性 %s" % prop_name
        et = type(cur)
        s = _txt(val_raw).strip()
        if not s:
            return False, u"空枚举值"
        # 1. 直接忽略大小写解析
        try:
            ev = System.Enum.Parse(et, s, True)
            setattr(obj, prop_name, ev)
            return True, _txt(ev)
        except Exception:
            pass
        # 2. 去掉空格/下划线/连字符后再匹配枚举名
        norm = s.lower().replace(u" ", u"").replace(u"_", u"").replace(u"-", u"")
        try:
            names = list(System.Enum.GetNames(et))
            for nm in names:
                nm_s = _txt(nm)
                if nm_s.lower().replace(u"_", u"") == norm:
                    ev = System.Enum.Parse(et, nm_s, True)
                    setattr(obj, prop_name, ev)
                    return True, nm_s
            for nm in names:
                nm_s = _txt(nm)
                if norm in nm_s.lower().replace(u"_", u""):
                    ev = System.Enum.Parse(et, nm_s, True)
                    setattr(obj, prop_name, ev)
                    return True, nm_s
        except Exception as e:
            return False, _txt(e)[:120]
        return False, u"枚举 %s 中未找到值 %s" % (prop_name, s)

    def _iter_active_contacts():
        out = []
        conns = _safe(model, "Connections", None)
        if conns is None:
            return out
        def _w(nd):
            for ch in list(_safe(nd, "Children", []) or []):
                cat = _txt(_safe(ch, "DataModelObjectCategory", u""))
                if u"ConnectionGroup" in cat or u"roupingFolder" in cat:
                    if not _safe(ch, "Suppressed", False):
                        _w(ch)
                elif u"ContactRegion" in cat and not _safe(ch, "Suppressed", False):
                    out.append(ch)
        _w(conns)
        return out

    def _resolve_bodies(params):
        picked = []
        seen = set()
        for boid in (params.get("body_oids") or []):
            try:
                obj = ext.DataModel.GetObjectById(int(boid))
                if obj is not None and int(obj.ObjectId) not in seen:
                    seen.add(int(obj.ObjectId))
                    picked.append(obj)
            except Exception:
                pass
        bnames = [_txt(x).strip().lower() for x in (params.get("body_names") or []) if _txt(x).strip()]
        if bnames:
            for b in _bodies():
                try:
                    bn = _txt(_safe(b, "Name", u"")).lower()
                    boid = int(_safe(b, "ObjectId", 0) or 0)
                    if boid in seen:
                        continue
                    if any((q == bn) or (q in bn) for q in bnames):
                        seen.add(boid)
                        picked.append(b)
                except Exception:
                    continue
        return picked

    results = []
    applied_cnt = 0
    failed_cnt = 0

    for idx, fx in enumerate(fixes):
        if not isinstance(fx, dict):
            continue
        fid = _txt(fx.get("id") or (u"fix_%d" % (idx + 1)))
        title = _txt(fx.get("title") or fid)
        action = _txt(fx.get("action") or u"").strip()
        params = fx.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        item_res = {"id": fid, "title": title, "action": action, "ok": False, "summary": u"", "details": [], "errors": []}

        try:
            if action == "set_analysis_settings":
                r = op_solve_set_params({"analysis_settings": params})
                item_res["ok"] = bool(r and r.get("ok"))
                item_res["details"] = list((r or {}).get("applied") or [])
                item_res["errors"] = list((r or {}).get("errors") or [])
                if not item_res["ok"] and (r or {}).get("error"):
                    item_res["errors"].append(_txt(r.get("error")))
                item_res["summary"] = (u"已更新求解设置：" + u", ".join(item_res["details"])) if item_res["details"] else u"未改动求解设置"

            elif action in ("zero_damping", "fix_double_sided", "clean_bonded_non_horiz"):
                req = {"action": action}
                if params.get("oids"):
                    req["oids"] = params["oids"]
                if params.get("nz_tol") is not None:
                    req["nz_tol"] = params["nz_tol"]
                r = op_solve_fix_contacts(req)
                item_res["ok"] = bool(r and r.get("ok"))
                fc = int((r or {}).get("fixed_count") or 0)
                item_res["details"] = [u"%s (WB %s)" % (_txt(x.get("name")), x.get("oid")) for x in ((r or {}).get("fixed") or [])[:12]]
                item_res["errors"] = list((r or {}).get("errors") or [])
                if not item_res["ok"] and (r or {}).get("error"):
                    item_res["errors"].append(_txt(r.get("error")))
                item_res["summary"] = u"已处理 %d 对接触" % fc

            elif action == "fix_contact_properties":
                oids = []
                for x in (params.get("oids") or []):
                    try:
                        oids.append(int(x))
                    except Exception:
                        pass
                targets = []
                if oids:
                    for oid_i in oids:
                        try:
                            obj = ext.DataModel.GetObjectById(oid_i)
                            if obj is not None:
                                targets.append(obj)
                        except Exception:
                            pass
                else:
                    scope = _txt(params.get("scope") or u"nonlinear").lower()
                    for cr in _iter_active_contacts():
                        ct = _txt(_safe(cr, "ContactType", u"")).lower()
                        if scope == u"all":
                            targets.append(cr)
                        elif scope == u"bonded" and u"bonded" in ct:
                            targets.append(cr)
                        elif scope == u"nonlinear" and (ct in (u"frictionless", u"frictional", u"rough")):
                            targets.append(cr)

                if not targets:
                    item_res["ok"] = False
                    item_res["errors"].append(u"未在 Mechanical 中找到匹配的目标接触对")
                    item_res["summary"] = u"未找到目标接触对"
                else:
                    changed_cnt = 0
                    for cr in targets[:60]:
                        cname = _txt(_safe(cr, "Name", u""))
                        coid = int(_safe(cr, "ObjectId", 0) or 0)
                        chgs = []
                        if params.get("suppress") is True:
                            try:
                                cr.Suppressed = True
                                chgs.append(u"Suppressed=True")
                            except Exception as e:
                                item_res["errors"].append(u"WB %d 抑制失败: %s" % (coid, _txt(e)[:80]))
                        if params.get("contact_type"):
                            ok_e, v_e = _set_enum_smart(cr, "ContactType", params["contact_type"])
                            if ok_e: chgs.append(u"Type=%s" % v_e)
                            else: item_res["errors"].append(u"WB %d ContactType: %s" % (coid, v_e))
                        if params.get("friction_coefficient") is not None:
                            try:
                                cr.FrictionCoefficient = float(params["friction_coefficient"])
                                chgs.append(u"μ=%.3g" % float(params["friction_coefficient"]))
                            except Exception as e:
                                item_res["errors"].append(u"WB %d μ: %s" % (coid, _txt(e)[:80]))
                        if params.get("formulation"):
                            ok_e, v_e = _set_enum_smart(cr, "ContactFormulation", params["formulation"])
                            if ok_e: chgs.append(u"Formulation=%s" % v_e)
                            else: item_res["errors"].append(u"WB %d Formulation: %s" % (coid, v_e))
                        if params.get("normal_stiffness_factor") is not None:
                            try:
                                fkn = float(params["normal_stiffness_factor"])
                                _set_enum_smart(cr, "NormalStiffnessValueType", "Manual")
                                cr.NormalStiffnessFactor = fkn
                                chgs.append(u"FKN=%.3g" % fkn)
                            except Exception as e:
                                item_res["errors"].append(u"WB %d FKN: %s" % (coid, _txt(e)[:80]))
                        if params.get("update_stiffness"):
                            ok_e, v_e = _set_enum_smart(cr, "UpdateStiffness", params["update_stiffness"])
                            if ok_e: chgs.append(u"UpdateStiffness=%s" % v_e)
                            else: item_res["errors"].append(u"WB %d UpdateStiffness: %s" % (coid, v_e))
                        if params.get("interface_treatment"):
                            ok_e, v_e = _set_enum_smart(cr, "InterfaceTreatment", params["interface_treatment"])
                            if ok_e: chgs.append(u"Interface=%s" % v_e)
                            else: item_res["errors"].append(u"WB %d Interface: %s" % (coid, v_e))
                        if params.get("pinball_mm") is not None:
                            try:
                                pmm = float(params["pinball_mm"])
                                _set_enum_smart(cr, "PinballRegion", "Radius")
                                from Ansys.Core.Units import Quantity
                                cr.PinballRadius = Quantity(pmm, "mm")
                                chgs.append(u"Pinball=%.1fmm" % pmm)
                            except Exception as e:
                                item_res["errors"].append(u"WB %d Pinball: %s" % (coid, _txt(e)[:80]))
                        if params.get("shell_thickness_effect") is not None:
                            try:
                                cr.ShellThicknessEffect = bool(params["shell_thickness_effect"])
                                chgs.append(u"ShellThick=%s" % bool(params["shell_thickness_effect"]))
                            except Exception as e:
                                item_res["errors"].append(u"WB %d ShellThick: %s" % (coid, _txt(e)[:80]))
                        if params.get("stabilization_damping") is not None:
                            try:
                                dv = float(params["stabilization_damping"])
                                cr.StabilizationDampingFactor = dv
                                chgs.append(u"Damp=%.3g" % dv)
                            except Exception as e:
                                item_res["errors"].append(u"WB %d Damping: %s" % (coid, _txt(e)[:80]))
                        if chgs:
                            changed_cnt += 1
                            item_res["details"].append(u"WB %d (%s): %s" % (coid, cname[:40], u", ".join(chgs)))
                    item_res["ok"] = (changed_cnt > 0)
                    item_res["summary"] = u"已更新 %d/%d 对接触属性" % (changed_cnt, len(targets))

            elif action == "refine_body_mesh":
                bods = _resolve_bodies(params)
                if not bods:
                    item_res["ok"] = False
                    item_res["errors"].append(u"未找到匹配的零件（请检查 body_names 或 body_oids）")
                    item_res["summary"] = u"未找到目标零件"
                else:
                    from Ansys.Core.Units import Quantity
                    done_b = 0
                    sz_mm = params.get("element_size_mm")
                    sw_divs = params.get("sweep_divisions")
                    for b in bods[:30]:
                        bn = _txt(_safe(b, "Name", u""))
                        gb = b.GetGeoBody()
                        if gb is None:
                            continue
                        gid = int(gb.Id)
                        b_chgs = []
                        if sz_mm is not None and float(sz_mm) > 0:
                            try:
                                cname = u"MeshKit_FixSize_" + bn[:28]
                                ctrl = None
                                for ch in list(_safe(mesh, "Children", []) or []):
                                    if _txt(_safe(ch, "Name", u"")) == cname:
                                        ctrl = ch; break
                                if ctrl is None:
                                    sel = ext.SelectionManager.CreateSelectionInfo(_sel_enum())
                                    sel.Ids = [gid]
                                    ctrl = mesh.AddSizing()
                                    ctrl.Name = cname
                                    ctrl.Location = sel
                                ctrl.ElementSize = Quantity(float(sz_mm), "mm")
                                b_chgs.append(u"局部尺寸=%.1fmm" % float(sz_mm))
                            except Exception as e:
                                item_res["errors"].append(u"%s 尺寸控制失败: %s" % (bn, _txt(e)[:90]))
                        if sw_divs is not None and int(sw_divs) >= 2:
                            try:
                                mname = u"MeshKit_FixSweep_" + bn[:28]
                                mctrl = None
                                for ch in list(_safe(mesh, "Children", []) or []):
                                    if _txt(_safe(ch, "Name", u"")) == mname:
                                        mctrl = ch; break
                                if mctrl is None:
                                    sel = ext.SelectionManager.CreateSelectionInfo(_sel_enum())
                                    sel.Ids = [gid]
                                    mctrl = mesh.AddAutomaticMethod()
                                    mctrl.Name = mname
                                    mctrl.Location = sel
                                from Ansys.Mechanical.DataModel.Enums import MethodType
                                mctrl.Method = MethodType.Sweep
                                try:
                                    _set_auto_thin(mctrl)
                                except Exception:
                                    pass
                                try:
                                    _set_enum_smart(mctrl, "SweepSizeBehavior", "SweepNumberOfDivisions")
                                except Exception:
                                    pass
                                try:
                                    mctrl.SweepNumDivs = int(sw_divs)
                                except Exception:
                                    pass
                                b_chgs.append(u"扫掠厚度层数=%d" % int(sw_divs))
                            except Exception as e:
                                item_res["errors"].append(u"%s 扫掠控制失败: %s" % (bn, _txt(e)[:90]))
                        if b_chgs:
                            done_b += 1
                            item_res["details"].append(u"%s: %s" % (bn, u", ".join(b_chgs)))
                    item_res["ok"] = (done_b > 0)
                    item_res["summary"] = u"已为 %d 个零件添加局部网格修复控制（需重新生成网格后生效）" % done_b

            elif action == "set_body_material":
                mat_name = _txt(params.get("material_name") or u"").strip()
                bods = _resolve_bodies(params)
                if not mat_name or not bods:
                    item_res["ok"] = False
                    item_res["errors"].append(u"缺少目标零件或材料名称")
                    item_res["summary"] = u"参数不完整"
                else:
                    done_m = 0
                    for b in bods[:40]:
                        bn = _txt(_safe(b, "Name", u""))
                        try:
                            b.Material = mat_name
                            done_m += 1
                            item_res["details"].append(u"%s -> 材料=%s" % (bn, mat_name))
                        except Exception as e:
                            item_res["errors"].append(u"%s 赋材料失败: %s" % (bn, _txt(e)[:90]))
                    item_res["ok"] = (done_m > 0)
                    item_res["summary"] = u"已为 %d 个零件赋材料 %s" % (done_m, mat_name)

            else:
                item_res["ok"] = False
                item_res["errors"].append(u"暂不支持的自动修复动作: %s" % action)
                item_res["summary"] = u"未知动作"
        except Exception as e:
            item_res["ok"] = False
            item_res["errors"].append(_txt(e)[:180])
            item_res["summary"] = u"执行异常"

        if item_res["ok"]:
            applied_cnt += 1
        else:
            failed_cnt += 1
        results.append(item_res)

    return {
        "ok": True,
        "total": len(results),
        "applied_count": applied_cnt,
        "failed_count": failed_cnt,
        "results": results,
    }


OPS["collect_case_summary"] = op_collect_case_summary
OPS["export_report_images"] = op_export_report_images
OPS["extract_red_zones"] = op_extract_red_zones
OPS["capture_current_camera"] = op_capture_current_camera
OPS["collect_shot_context"] = op_collect_shot_context
OPS["locate_solver_entities"] = op_locate_solver_entities
OPS["focus_solver_location"] = op_focus_solver_location
OPS["apply_solver_fixes"] = op_apply_solver_fixes


# ============================================================================
#  轮询
# ============================================================================
def _poll():
    # 心跳 + 磁盘变更自动热重载（节流 3 秒检查一次，改代码后 3 秒内自动生效，无需重启 Mechanical）
    try:
        now = time.time()
        if now - _hb[0] >= 3.0:
            _hb[0] = now
            try:
                _cur_mt = os.path.getmtime(_AGENT_FILE)
                if _cur_mt and _AGENT_MTIME and abs(_cur_mt - _AGENT_MTIME) > 0.5:
                    _ns = globals()
                    _ns["_AGENT_MTIME"] = _cur_mt
                    _exec_py_file(_AGENT_FILE, _ns)
                    _write_reg_now(_ns)
                    return
            except Exception:
                pass
            _ts = time.strftime("%Y-%m-%d %H:%M:%S")
            _auto_mm_tick()
            _write_json(STATE_PATH, {"msg": u"alive", "ts": _ts})
            # 注册本实例（供服务端列出多个 Mechanical，附带工作目录与求解状态避免盲打）
            try:
                _wdir_hb = u""
                _sol_st_hb = u""
                try:
                    _an0 = _get_analysis()
                    if _an0 is not None:
                        _wdir_hb = _txt(_safe(_an0, "WorkingDir", u""))
                        _sol0 = _safe(_an0, "Solution", None)
                        if _sol0 is not None:
                            _sol_st_hb = _txt(_safe(_sol0, "ObjectState", u""))
                except Exception:
                    pass
                _write_json(REG_PATH, {
                    "pid": AGENT_PID, "version": AGENT_VERSION,
                    "ts": _ts, "busy": bool(_busy),
                    "working_dir": _wdir_hb,
                    "project": _project_name_from_wdir(_wdir_hb),
                    "sol_state": _sol_st_hb,
                })
            except Exception:
                pass
    except Exception:
        pass

    cmd = _read_json(CMD_PATH)
    if not cmd:
        return
    try:
        os.remove(CMD_PATH)
    except Exception:
        pass

    op = (cmd.get("op") or u"").strip()
    seq = cmd.get("seq")
    fn = OPS.get(op)
    if fn is None:
        _write_json(RES_PATH, {"seq": seq, "ok": False, "error": u"未知命令: %s" % op})
        return
    # 每次新命令开始前清掉旧的取消标记
    _clear_cancel()
    _progress(op, u"开始")
    try:
        result = fn(cmd.get("payload") or {})
    except Exception:
        result = {"ok": False, "error": _tail(traceback.format_exc(), 2000)}
    if not isinstance(result, dict):
        result = {"ok": False, "error": u"命令返回格式异常"}
    _progress(op, u"已结束" if not result.get("cancelled") else u"已停止")
    result["seq"] = seq
    result["op"] = op
    result["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_json(RES_PATH, result)
    _write_json(STATE_PATH, {"last_op": op, "ts": result["ts"], "ok": result.get("ok")})


ERR_PATH = os.path.join(IPC_DIR, "bridge_error.txt")


def _log_err(stage, exc_text):
    try:
        if not os.path.isdir(IPC_DIR):
            os.makedirs(IPC_DIR)
        f = codecs.open(ERR_PATH, "w", encoding="utf-8")
        try:
            f.write(u"[%s] %s\n\n%s" % (stage, time.strftime("%Y-%m-%d %H:%M:%S"), exc_text))
        finally:
            f.close()
    except Exception:
        pass


def start():
    # 幂等：已经有计时器在跑就不重复启动
    if _keep:
        try:
            _write_json(STATE_PATH, {"msg": u"agent already running",
                                     "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
        except Exception:
            pass
        print(u"[bridge] 已在运行，跳过重复启动")
        return True

    # 先落一个"正在启动"标记，便于外部判断代理是否被调用
    try:
        if not os.path.isdir(IPC_DIR):
            os.makedirs(IPC_DIR)
        _write_json(STATE_PATH, {"msg": u"agent loading",
                                 "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
    except Exception:
        pass

    # 每次启动自动把单位切成 mm/kg/N
    try:
        _ok_u, _msg_u, _names_u = _set_units_mm()
        print(u"[bridge] 单位切换: %s" % _msg_u)
        if not _ok_u:
            print(u"[bridge] 可用单位枚举: %s" % (u", ".join(_names_u[:20])))
    except Exception:
        pass

    # ---------------- 方式一：System.Timers.Timer + Dispatcher 调度到 UI 线程
    try:
        import clr
        try:
            clr.AddReference("WindowsBase")
        except Exception:
            pass
        from System.Windows.Threading import Dispatcher
        from System.Timers import Timer as SysTimer
        from System import Action

        ui_dispatcher = Dispatcher.CurrentDispatcher

        def _run_on_ui():
            if _busy:
                return
            _busy.append(1)
            try:
                _poll()
            except Exception:
                pass
            finally:
                _busy.remove(1)

        action = Action(_run_on_ui)

        def on_elapsed(sender, args):
            try:
                ui_dispatcher.BeginInvoke(action)
            except Exception:
                pass

        timer = SysTimer()
        timer.Interval = 1000.0
        timer.AutoReset = True
        timer.Elapsed += on_elapsed
        timer.Start()
        _keep.append(timer)
        _write_json(STATE_PATH, {"msg": u"agent started (Timers+Dispatcher)",
                                 "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
        print(u"[bridge] 已启动（Timers + Dispatcher）：%s" % IPC_DIR)
        return True
    except Exception:
        _log_err(u"Timers+Dispatcher", traceback.format_exc())

    # ---------------- 方式二：WinForms Timer（也在 UI 线程回调）
    try:
        import clr
        try:
            clr.AddReference("System.Windows.Forms")
        except Exception:
            pass
        from System.Windows.Forms import Timer as WfTimer

        timer2 = WfTimer()
        timer2.Interval = 1000

        def on_tick2(sender, args):
            if _busy:
                return
            _busy.append(1)
            try:
                _poll()
            except Exception:
                pass
            finally:
                _busy.remove(1)

        timer2.Tick += on_tick2
        timer2.Start()
        _keep.append(timer2)
        _write_json(STATE_PATH, {"msg": u"agent started (WinForms.Timer)",
                                 "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
        print(u"[bridge] 已启动（WinForms Timer）：%s" % IPC_DIR)
        return True
    except Exception:
        _log_err(u"WinFormsTimer", traceback.format_exc())

    # ---------------- 方式三：System.Timers.Timer 直接回调（兜底，线程不安全）
    try:
        from System.Timers import Timer as SysTimer2

        def on_elapsed2(sender, args):
            if _busy:
                return
            _busy.append(1)
            try:
                _poll()
            except Exception:
                pass
            finally:
                _busy.remove(1)

        timer3 = SysTimer2()
        timer3.Interval = 1000.0
        timer3.AutoReset = True
        timer3.Elapsed += on_elapsed2
        timer3.Start()
        _keep.append(timer3)
        _write_json(STATE_PATH, {"msg": u"agent started (Timers direct)",
                                 "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
        print(u"[bridge] 已启动（Timers 直调，注意线程安全）：%s" % IPC_DIR)
        return True
    except Exception:
        _log_err(u"TimersDirect", traceback.format_exc())

    return False


# 跨命名空间单例协调 + 幂等启动：
# 无论从 ACT 扩展、顶部 User Button(MeshKit_Connect) 还是自动热重载触发，
# 永远只保留唯一一个运行中的调度器，并立刻刷新版本号注册文件。
try:
    import sys as _sys_mod
    _cur_ns = globals()
    if _cur_ns.get("_keep"):
        # 已在运行命名空间中原地热重载：注册自己并立刻刷版本号
        setattr(_sys_mod, "_meshkit_bridge_ns", _cur_ns)
        setattr(_sys_mod, "_meshkit_timers", _cur_ns.get("_keep"))
        _write_reg_now(_cur_ns)
    else:
        _prev_ns = getattr(_sys_mod, "_meshkit_bridge_ns", None)
        if isinstance(_prev_ns, dict) and (_prev_ns is not _cur_ns) and _prev_ns.get("_keep"):
            # 另一命名空间（如 ACT _BRIDGE_NS）已有活跃定时器 -> 直接向其原地热重载，绝不双开
            try:
                _prev_ns["_AGENT_MTIME"] = os.path.getmtime(_AGENT_FILE)
            except Exception:
                pass
            _exec_py_file(_AGENT_FILE, _prev_ns)
            _write_reg_now(_prev_ns)
            _cur_ns["AGENT_VERSION"] = _prev_ns.get("AGENT_VERSION", AGENT_VERSION)
        else:
            _old_timers = getattr(_sys_mod, "_meshkit_timers", None)
            if _old_timers:
                _stop_timers(_old_timers)
            start()
            setattr(_sys_mod, "_meshkit_bridge_ns", _cur_ns)
            setattr(_sys_mod, "_meshkit_timers", _cur_ns.get("_keep"))
            _write_reg_now(_cur_ns)
except Exception:
    pass
