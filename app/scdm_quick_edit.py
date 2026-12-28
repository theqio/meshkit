# -*- coding: utf-8 -*-
"""SpaceClaim 实时参数化几何修改脚本（IronPython 2.7，由 MeshKitScdmBridge run_script 在打开窗口内原子执行）

读取 %TEMP%/meshkit_scdm_qedit_job.json，写出 %TEMP%/meshkit_scdm_qedit_res.json。
支持 4 种参数化几何操作（全部包裹在 WriteBlock.ExecuteTask 事务内，支持在 SpaceClaim 中直接 Ctrl+Z 撤销）：
  - action = "delete"       : 物理删除指定体（默认安全上限 max_delete=50，除非 force=True）
  - action = "cut_box"      : 在指定板件/壁板上按 3D 包围盒（或 center_mm + size_mm）布尔减去开矩形孔
  - action = "cut_cylinder" : 在指定板件/壁板/储罐上按 center_mm + axis(X/Y/Z) + diameter_mm + depth_mm 开圆孔
  - action = "move"         : 将指定体沿 [dx_mm, dy_mm, dz_mm] 精确平移
"""

import os
import sys
import json
import math
import traceback

import clr
clr.AddReference("System")
from System import Array
from System.Collections.Generic import List as NetList

try:
    from SpaceClaim.Api.V22 import Window, WriteBlock, DesignBody, IDocObject, Application
    from SpaceClaim.Api.V22.Geometry import (
        Matrix, Vector, Point, Direction, Frame, Plane, PointUV, RectangleProfile, CircleProfile
    )
    from SpaceClaim.Api.V22.Modeler import Body as MBody
except Exception:
    # 兜底加载 SpaceClaim.Api.V22 程序集
    _scdm_dir = os.path.join(
        os.environ.get("AWP_ROOT221") or os.environ.get("AWP_ROOT") or r"D:\Program Files\ANSYS Inc\v221",
        "scdm"
    )
    if _scdm_dir not in sys.path:
        sys.path.append(_scdm_dir)
    try:
        from Microsoft.Win32 import Registry
        _k = Registry.ClassesRoot.OpenSubKey("SpaceClaim.AnsysSCDM.221")
        _ver = _k.GetValue("Version") if _k is not None else None
        if _ver:
            clr.AddReference("spaceclaim.api.v22, Version=22.1.%s.0, Culture=neutral, PublicKeyToken=7210645d4d5e3a39" % _ver)
    except Exception:
        pass
    from SpaceClaim.Api.V22 import Window, WriteBlock, DesignBody, IDocObject, Application
    from SpaceClaim.Api.V22.Geometry import (
        Matrix, Vector, Point, Direction, Frame, Plane, PointUV, RectangleProfile, CircleProfile
    )
    from SpaceClaim.Api.V22.Modeler import Body as MBody

MM = 1000.0
TEMP_DIR = os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Temp"
JOB_PATH = os.path.join(TEMP_DIR, "meshkit_scdm_qedit_job.json")
RES_PATH = os.path.join(TEMP_DIR, "meshkit_scdm_qedit_res.json")


def _read_json(path):
    try:
        import codecs
        f = codecs.open(path, "r", "utf-8")
        try:
            return json.load(f)
        finally:
            f.close()
    except Exception:
        return None


def _write_json(path, obj):
    import codecs
    f = codecs.open(path, "w", "utf-8")
    try:
        f.write(json.dumps(obj, ensure_ascii=False, indent=1))
    finally:
        f.close()


def _body_is_suppressed(b):
    try:
        if bool(getattr(b, "IsSuppressed", False)):
            return True
    except Exception:
        pass
    try:
        p = b.Parent
        depth = 0
        while p is not None and depth < 12:
            if bool(getattr(p, "IsSuppressed", False)):
                return True
            p = getattr(p, "Parent", None)
            depth += 1
    except Exception:
        pass
    return False


def _collect_bodies(doc):
    out = []
    if doc is None or doc.MainPart is None:
        return out
    def walk(part, d):
        if part is None or d > 12:
            return
        try:
            for c in list(part.Components or []):
                if c is not None and c.Content is not None:
                    walk(c.Content, d + 1)
        except Exception:
            pass
        try:
            for b in list(part.Bodies or []):
                if b is not None:
                    out.append(b)
        except Exception:
            pass
    walk(doc.MainPart, 0)
    return out


def _bbox_mm(b):
    """与 scdm_batch.py 完全同源的世界坐标系精确包围盒（确保实例/旋转件 100% 匹配）"""
    try:
        mb = getattr(b, "Master", None) or b
        tr_m = Matrix.Identity
        try:
            tr_m = b.TransformToMaster
        except Exception:
            tr_m = Matrix.Identity
        if tr_m != Matrix.Identity:
            tr_w = tr_m.Inverse
            is_axis = True
            for d0 in (Direction.DirX, Direction.DirY, Direction.DirZ):
                dv = tr_w * d0
                if max(abs(float(dv.X)), abs(float(dv.Y)), abs(float(dv.Z))) < 0.9999:
                    is_axis = False
                    break
            if is_axis:
                bb = mb.Shape.GetBoundingBox(tr_w)
            else:
                shp = mb.Shape.Copy()
                shp.Transform(tr_w)
                bb = shp.GetBoundingBox(Matrix.Identity)
        else:
            bb = mb.Shape.GetBoundingBox(Matrix.Identity)
        corners = list(bb.Corners)
        xs = [float(p.X) * MM for p in corners]
        ys = [float(p.Y) * MM for p in corners]
        zs = [float(p.Z) * MM for p in corners]
        return [min(xs), min(ys), min(zs), max(xs), max(ys), max(zs)]
    except Exception:
        return None


def _bb_match(a, b, tol=3.0):
    if not a or not b or len(a) != 6 or len(b) != 6:
        return False
    for k in range(6):
        if abs(float(a[k]) - float(b[k])) > tol:
            return False
    return True


def _bb_overlap(a, b, tol=0.5):
    if not a or not b:
        return False
    return (
        a[0] <= b[3] + tol and a[3] >= b[0] - tol and
        a[1] <= b[4] + tol and a[4] >= b[1] - tol and
        a[2] <= b[5] + tol and a[5] >= b[2] - tol
    )


def _match_targets(all_bodies, bboxes, body_names, include_suppressed=False, tol_mm=3.0):
    matched = []
    used = set()
    name_set = set([unicode(n).strip().lower() for n in (body_names or []) if n])
    for b in all_bodies:
        if (not include_suppressed) and _body_is_suppressed(b):
            continue
        bb = _bbox_mm(b)
        if bb is None:
            continue
        hit = False
        if bboxes:
            for tbb in bboxes:
                if _bb_match(bb, tbb, tol=tol_mm):
                    hit = True
                    break
        if (not hit) and name_set:
            nm = (getattr(b, "Name", None) or u"").strip().lower()
            if nm in name_set:
                hit = True
        if hit and id(b) not in used:
            used.add(id(b))
            matched.append((b, bb))
    return matched


def _world_shape_copy(b):
    m = b.Master
    shp = m.Shape.Copy()
    tr_to_master = Matrix.Identity
    tr_to_world = Matrix.Identity
    try:
        tr_to_master = b.TransformToMaster
        tr_to_world = tr_to_master.Inverse
    except Exception:
        pass
    if tr_to_world != Matrix.Identity:
        shp.Transform(tr_to_world)
    return shp, tr_to_master


def _make_box_cutter(x0, y0, z0, x1, y1, z1):
    x0, x1 = min(x0, x1) / MM, max(x0, x1) / MM
    y0, y1 = min(y0, y1) / MM, max(y0, y1) / MM
    z0, z1 = min(z0, z1) / MM, max(z0, z1) / MM
    if (x1 - x0) <= 1e-6 or (y1 - y0) <= 1e-6 or (z1 - z0) <= 1e-6:
        raise ValueError(u"矩形开孔尺寸三向均须大于 0")
    fr = Frame.Create(Point.Create(0.5 * (x0 + x1), y0, 0.5 * (z0 + z1)), Direction.DirZ, Direction.DirX)
    pl = Plane.Create(fr)
    prof = RectangleProfile(pl, z1 - z0, x1 - x0, PointUV.Origin, 0.0)
    return MBody.ExtrudeProfile(prof, y1 - y0)


def _make_cyl_cutter(cx, cy, cz, axis_str, diameter_mm, depth_mm):
    r = float(diameter_mm) * 0.5 / MM
    h = float(depth_mm) / MM
    if r <= 1e-6 or h <= 1e-6:
        raise ValueError(u"圆孔直径与深度均须大于 0")
    ax = (axis_str or u"X").strip().upper()
    cx_m, cy_m, cz_m = float(cx) / MM, float(cy) / MM, float(cz) / MM
    if ax == u"X":
        fr = Frame.Create(Point.Create(cx_m - 0.5 * h, cy_m, cz_m), Direction.DirY, Direction.DirZ)
    elif ax == u"Y":
        fr = Frame.Create(Point.Create(cx_m, cy_m - 0.5 * h, cz_m), Direction.DirZ, Direction.DirX)
    else:
        fr = Frame.Create(Point.Create(cx_m, cy_m, cz_m - 0.5 * h), Direction.DirX, Direction.DirY)
    pl = Plane.Create(fr)
    prof = CircleProfile(pl, r, PointUV.Origin, 0.0)
    return MBody.ExtrudeProfile(prof, h)


def _replace_body_with_world_shape(b, new_world_shp, tr_to_master):
    m_body = b.Master
    parent_part = m_body.Parent
    nm = m_body.Name
    orig_col = None
    try:
        orig_col = m_body.GetColor(None)
    except Exception:
        pass
    pcs = []
    try:
        pcs = [p for p in (new_world_shp.SeparatePieces() or []) if float(p.Volume) * 1e9 > 50.0]
    except Exception:
        pcs = [new_world_shp]
    if not pcs:
        pcs = [new_world_shp]
    pcs.sort(key=lambda p: -float(p.Volume))
    created_cnt = 0
    for idx_p, pshp in enumerate(pcs):
        ps = pshp.Copy()
        if tr_to_master != Matrix.Identity:
            ps.Transform(tr_to_master)
        nm_p = nm if idx_p == 0 else (u"%s_Part%d" % (nm, idx_p + 1))
        nb = DesignBody.Create(parent_part, nm_p, ps)
        if orig_col is not None:
            try:
                nb.SetColor(None, orig_col)
            except Exception:
                pass
        created_cnt += 1
    m_body.Delete()
    return created_cnt


def main():
    job = _read_json(JOB_PATH) or {}
    action = (job.get("action") or u"").strip().lower()
    if not action:
        _write_json(RES_PATH, {"ok": False, "error": u"缺少 action 参数"})
        return

    win = Window.ActiveWindow
    if win is None or win.Document is None:
        _write_json(RES_PATH, {"ok": False, "error": u"SpaceClaim 当前没有打开的文档"})
        return
    doc = win.Document

    # 一键撤销 / 重做（无需目标零件，直接调用 SpaceClaim 原生 Application.Undo / Redo）
    if action in (u"undo", u"redo"):
        req_steps = max(1, min(int(job.get("steps") or 1), 20))
        try:
            stack = list((Application.UndoSteps if action == u"undo" else Application.RedoSteps) or [])
            avail = len(stack)
            if avail <= 0:
                _write_json(RES_PATH, {
                    "ok": False,
                    "action": action,
                    "error": u"SpaceClaim 当前%s栈为空，没有可%s的操作" % (
                        u"撤销" if action == u"undo" else u"重做",
                        u"撤销" if action == u"undo" else u"重做",
                    ),
                })
                return
            n = min(req_steps, avail)
            step_names = [u"%s" % s for s in stack[:n]]
            if action == u"undo":
                Application.Undo(int(n))
            else:
                Application.Redo(int(n))
            rem_undo = len(list(Application.UndoSteps or []))
            rem_redo = len(list(Application.RedoSteps or []))
            _write_json(RES_PATH, {
                "ok": True,
                "action": action,
                "steps_executed": n,
                "steps_names": step_names,
                "remaining_undo": rem_undo,
                "remaining_redo": rem_redo,
            })
        except Exception as ex_u:
            _write_json(RES_PATH, {
                "ok": False,
                "action": action,
                "error": u"SpaceClaim %s失败: %s" % (action, str(ex_u)[:240]),
                "trace": traceback.format_exc()[-300:],
            })
        return

    all_bodies = _collect_bodies(doc)
    bboxes = job.get("bboxes") or []
    body_names = job.get("body_names") or []
    tol_mm = float(job.get("tol_mm") or 3.0)
    include_sup = bool(job.get("include_suppressed", False))
    matched = _match_targets(all_bodies, bboxes, body_names, include_suppressed=include_sup, tol_mm=tol_mm)

    # 若开孔操作未显式传目标体，自动按开孔包围盒相交匹配所有被穿透的活跃实体！
    if not matched and action in (u"cut_box", u"cut_cylinder"):
        c_bb = None
        if action == u"cut_box":
            bmin = job.get("box_min_mm")
            bmax = job.get("box_max_mm")
            if bmin and bmax and len(bmin) == 3 and len(bmax) == 3:
                c_bb = [min(bmin[0], bmax[0]), min(bmin[1], bmax[1]), min(bmin[2], bmax[2]),
                        max(bmin[0], bmax[0]), max(bmin[1], bmax[1]), max(bmin[2], bmax[2])]
            elif job.get("center_mm") and job.get("size_mm"):
                c = job["center_mm"]
                s = job["size_mm"]
                c_bb = [c[0] - 0.5 * s[0], c[1] - 0.5 * s[1], c[2] - 0.5 * s[2],
                        c[0] + 0.5 * s[0], c[1] + 0.5 * s[1], c[2] + 0.5 * s[2]]
        elif action == u"cut_cylinder" and job.get("center_mm"):
            c = job["center_mm"]
            rad = 0.5 * float(job.get("diameter_mm") or 100.0)
            dep = 0.5 * float(job.get("depth_mm") or 200.0)
            ax = (job.get("axis") or u"X").strip().upper()
            rx = dep if ax == u"X" else rad
            ry = dep if ax == u"Y" else rad
            rz = dep if ax == u"Z" else rad
            c_bb = [c[0] - rx, c[1] - ry, c[2] - rz, c[0] + rx, c[1] + ry, c[2] + rz]
        if c_bb:
            for b in all_bodies:
                if _body_is_suppressed(b):
                    continue
                bb = _bbox_mm(b)
                if bb and _bb_overlap(bb, c_bb, tol=1.0):
                    matched.append((b, bb))

    if not matched:
        _write_json(RES_PATH, {"ok": False, "error": u"未匹配到任何目标实体，请先用 scdm_find_parts 获取准确零件名或包围盒"})
        return

    # 纯只读高亮（无需开写事务，直接选中所有命中体，彻底绕开旧版 DLL 的 Master.IsSuppressed 漏选）
    if action == u"highlight":
        try:
            sel = NetList[IDocObject]() if NetList is not None else []
            for b, _ in matched:
                sel.Add(b) if hasattr(sel, "Add") else sel.append(b)
            win.ActiveContext.Selection = NetList[IDocObject]() if NetList is not None else []
            win.ActiveContext.Selection = sel
            _write_json(RES_PATH, {
                "ok": True,
                "action": u"highlight",
                "matched": len(matched),
                "total": len(all_bodies),
                "via_script": True,
            })
        except Exception as ex_hl:
            _write_json(RES_PATH, {"ok": False, "action": u"highlight", "error": u"高亮选中失败: %s" % str(ex_hl)[:240]})
        return

    res_box = {"ok": False, "action": action, "matched": len(matched), "changed": 0, "details": []}

    def _run_tx():
        if action == u"delete":
            max_del = int(job.get("max_delete") or 50)
            force = bool(job.get("force", False))
            if (not force) and len(matched) > max_del:
                res_box["error"] = u"单次物理删除命中 %d 件，超过安全上限 %d 件（如确需批量删除请传 force=true 或改用 scdm_suppress_parts 软抑制）" % (len(matched), max_del)
                return
            deleted = 0
            for b, _ in matched:
                nm = getattr(b, "Name", u"")
                try:
                    b.Delete()
                    deleted += 1
                    if len(res_box["details"]) < 20:
                        res_box["details"].append(u"已删除: %s" % nm)
                except Exception as ex:
                    try:
                        b.Master.Delete()
                        deleted += 1
                        if len(res_box["details"]) < 20:
                            res_box["details"].append(u"已删除(Master): %s" % nm)
                    except Exception as ex2:
                        res_box["details"].append(u"删除失败 %s: %s" % (nm, str(ex2)[:80]))
            res_box["changed"] = deleted
            res_box["ok"] = deleted > 0
            res_box["undo_hint"] = u"已在 SpaceClaim 事务中执行，如需撤销可直接在 SpaceClaim 按 Ctrl+Z"

        elif action == u"move":
            delta = job.get("delta_mm") or [0, 0, 0]
            if len(delta) != 3:
                res_box["error"] = u"delta_mm 必须为 [dx_mm, dy_mm, dz_mm]"
                return
            dx, dy, dz = float(delta[0]), float(delta[1]), float(delta[2])
            mat = Matrix.CreateTranslation(Vector.Create(dx / MM, dy / MM, dz / MM))
            moved = 0
            for b, _ in matched:
                nm = getattr(b, "Name", u"")
                try:
                    shp, tr_to_master = _world_shape_copy(b)
                    shp.Transform(mat)
                    _replace_body_with_world_shape(b, shp, tr_to_master)
                    moved += 1
                    if len(res_box["details"]) < 20:
                        res_box["details"].append(u"已平移 %s: [%.1f, %.1f, %.1f] mm" % (nm, dx, dy, dz))
                except Exception as ex:
                    res_box["details"].append(u"平移失败 %s: %s" % (nm, str(ex)[:120]))
            res_box["changed"] = moved
            res_box["ok"] = moved > 0
            res_box["undo_hint"] = u"已在 SpaceClaim 事务中执行，如需撤销可直接在 SpaceClaim 按 Ctrl+Z"

        elif action in (u"cut_box", u"cut_cylinder"):
            if MBody is None:
                res_box["error"] = u"当前 SpaceClaim API 未暴露 Modeler.Body"
                return
            if action == u"cut_box":
                bmin = job.get("box_min_mm")
                bmax = job.get("box_max_mm")
                if bmin and bmax and len(bmin) == 3 and len(bmax) == 3:
                    x0, y0, z0 = float(bmin[0]), float(bmin[1]), float(bmin[2])
                    x1, y1, z1 = float(bmax[0]), float(bmax[1]), float(bmax[2])
                elif job.get("center_mm") and job.get("size_mm"):
                    c = job["center_mm"]
                    s = job["size_mm"]
                    x0, x1 = float(c[0]) - 0.5 * float(s[0]), float(c[0]) + 0.5 * float(s[0])
                    y0, y1 = float(c[1]) - 0.5 * float(s[1]), float(c[1]) + 0.5 * float(s[1])
                    z0, z1 = float(c[2]) - 0.5 * float(s[2]), float(c[2]) + 0.5 * float(s[2])
                else:
                    res_box["error"] = u"cut_box 必须提供 box_min_mm + box_max_mm，或 center_mm + size_mm"
                    return
                cutter = _make_box_cutter(x0, y0, z0, x1, y1, z1)
            else:
                c = job.get("center_mm")
                if not c or len(c) != 3:
                    res_box["error"] = u"cut_cylinder 必须提供 center_mm=[x,y,z]"
                    return
                diam = float(job.get("diameter_mm") or 0.0)
                depth = float(job.get("depth_mm") or 300.0)
                axis = (job.get("axis") or u"X").strip().upper()
                cutter = _make_cyl_cutter(c[0], c[1], c[2], axis, diam, depth)

            cut_cnt = 0
            for b, _ in matched:
                nm = getattr(b, "Name", u"")
                try:
                    shp, tr_to_master = _world_shape_copy(b)
                    vol_before = float(shp.Volume) * 1e9
                    shp.Subtract(Array[MBody]([cutter.Copy()]))
                    vol_after = float(shp.Volume) * 1e9
                    if abs(vol_before - vol_after) <= 1.0 and vol_before > 10.0:
                        res_box["details"].append(u"未切到实体（开孔区域未与 %s 相交）" % nm)
                        continue
                    pieces = _replace_body_with_world_shape(b, shp, tr_to_master)
                    cut_cnt += 1
                    res_box["details"].append(u"开孔成功 %s: 切除 %.1f cm³（保留 %d 块）" % (
                        nm, max(vol_before - vol_after, 0.0) / 1000.0, pieces
                    ))
                except Exception as ex:
                    res_box["details"].append(u"开孔失败 %s: %s" % (nm, str(ex)[:120]))
            res_box["changed"] = cut_cnt
            res_box["ok"] = cut_cnt > 0
            if cut_cnt == 0 and not res_box.get("error"):
                res_box["error"] = u"开孔区域与目标实体未产生有效切除，请核对坐标与开孔深度"
            res_box["undo_hint"] = u"已在 SpaceClaim 事务中执行，如需撤销可直接在 SpaceClaim 按 Ctrl+Z"
        else:
            res_box["error"] = u"不支持的操作 action=%s" % action

    try:
        WriteBlock.ExecuteTask(u"MeshKit AI 几何修改 (%s)" % action, _run_tx)
    except Exception as ex:
        res_box["ok"] = False
        res_box["error"] = u"SpaceClaim 事务异常: %s" % str(ex)[:260]
        res_box["trace"] = traceback.format_exc()[-400:]

    _write_json(RES_PATH, res_box)


if __name__ == "__main__" or True:
    try:
        main()
    except Exception as e_top:
        _write_json(RES_PATH, {"ok": False, "error": str(e_top)[:260], "trace": traceback.format_exc()[-400:]})
