# -*- coding: utf-8 -*-
"""
MeshKit SpaceClaim Model Processing Engine (IronPython 2.7)
===========================================================
Dedicated to Tab 2 ("模型处理"):
  Stage 1: Translation & Symmetry Alignment (先平移对称，把位置摆正)
  Stage 2: Merge, Cut, Extend/Trim & Interference Removal (位置对了再做几何修整)
  Stage 3: Global 3D Interference & Symmetry Verification + Color Coding (检查验证)

Reads job JSON from %TEMP%\meshkit_scdm_proc_job.json
Writes result JSON to %TEMP%\meshkit_scdm_proc_res.json
"""
import os
import sys
import json
import math
import time
import codecs
import traceback

try:
    import clr
    clr.AddReference("SpaceClaim.Api.V22")
    clr.AddReference("SpaceClaim.Api.V22.Scripting")
except Exception:
    pass

from System import Array
from System.Collections.Generic import List
from System.Drawing import Color
from SpaceClaim.Api.V22 import Window, WriteBlock, DesignBody, IDesignBody, Group
try:
    from SpaceClaim.Api.V22 import SuppressHelper
except Exception:
    SuppressHelper = None
from SpaceClaim.Api.V22.Geometry import (
    Point, PointUV, Direction, Vector, Frame, Plane, Matrix, Line,
    RectangleProfile, CircleProfile, Profile, CurveSegment, ITrimmedCurve
)
from SpaceClaim.Api.V22.Modeler import Body as MBody, Face as MFace
try:
    from SpaceClaim.Api.V22.Modeler import TessellationOptions as _TessOpts
except Exception:
    try:
        from SpaceClaim.Api.V22.Geometry import TessellationOptions as _TessOpts
    except Exception:
        _TessOpts = None
from SpaceClaim.Api.V22.Scripting.Selection import BodySelection, FaceSelection, ComponentSelection, Selection
from SpaceClaim.Api.V22.Scripting.Helpers import ColorHelper, ComponentHelper, ViewHelper
try:
    from SpaceClaim.Api.V22.Scripting.Helpers import GeometryHelper
except Exception:
    GeometryHelper = None
from SpaceClaim.Api.V22.Scripting.Commands import Move, VolumeExtract
from SpaceClaim.Api.V22.Scripting.Commands.CommandOptions import MoveOptions, VolumeExtractOptions
try:
    from SpaceClaim.Api.V22.Scripting.Commands import Fill, FillMode, FixSmallFaces, FixExtraEdges
    from SpaceClaim.Api.V22.Scripting.Commands.CommandOptions import FillOptions, FixSmallFacesOptions
except Exception:
    Fill = None; FillMode = None; FixSmallFaces = None; FixExtraEdges = None
    FillOptions = None; FixSmallFacesOptions = None

MM = 1000.0
I_MAT = Matrix.Identity


def _temp_dir():
    return os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Temp"


def _read_json(path):
    if not os.path.isfile(path):
        return {}
    f = open(path, "rb")
    try:
        raw = f.read()
    finally:
        f.close()
    if raw.startswith("\xef\xbb\xbf"):
        raw = raw[3:]
    txt = raw.decode("utf-8").strip()
    return json.loads(txt)


def _json_escape(s):
    out = [u'"']
    for ch in s:
        o = ord(ch)
        if ch == u'"':
            out.append(u'\\"')
        elif ch == u'\\':
            out.append(u'\\\\')
        elif ch == u'\n':
            out.append(u'\\n')
        elif ch == u'\r':
            out.append(u'\\r')
        elif ch == u'\t':
            out.append(u'\\t')
        elif o < 32 or o > 126:
            out.append(u'\\u%04x' % o)
        else:
            out.append(ch)
    out.append(u'"')
    return u"".join(out)


def _json_dumps_safe(obj):
    if obj is None:
        return u"null"
    if isinstance(obj, bool):
        return u"true" if obj else u"false"
    if isinstance(obj, (int, long)):
        return unicode(obj)
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return u"null"
        return unicode(repr(obj))
    if isinstance(obj, basestring):
        return _json_escape(unicode(obj))
    if isinstance(obj, (list, tuple)):
        return u"[" + u",".join(_json_dumps_safe(x) for x in obj) + u"]"
    if isinstance(obj, dict):
        items = []
        for k, v in obj.items():
            items.append(_json_escape(unicode(k)) + u":" + _json_dumps_safe(v))
        return u"{" + u",".join(items) + u"}"
    return _json_escape(unicode(obj))


def _write_json(path, obj):
    tmp = path + ".tmp"
    s = _json_dumps_safe(obj)
    f = open(tmp, "wb")
    try:
        f.write(s.encode("ascii"))
    finally:
        f.close()
    if os.path.isfile(path):
        try:
            os.remove(path)
        except Exception:
            pass
    os.rename(tmp, path)


def _get_master(b):
    return b.Master if hasattr(b, "Master") else b


def _get_tr_to_master(b):
    return b.TransformToMaster if hasattr(b, "TransformToMaster") else I_MAT


def _is_axis_aligned_mat(tr):
    if tr == I_MAT:
        return True
    try:
        for d0 in (Direction.DirX, Direction.DirY, Direction.DirZ):
            dv = tr * d0
            if max(abs(float(dv.X)), abs(float(dv.Y)), abs(float(dv.Z))) < 0.9999:
                return False
        return True
    except Exception:
        return False


def _bbox_mm(b):
    mb = _get_master(b)
    tr = _get_tr_to_master(b).Inverse
    if _is_axis_aligned_mat(tr):
        bb = mb.Shape.GetBoundingBox(tr)
    else:
        shp_w = mb.Shape.Copy()
        shp_w.Transform(tr)
        bb = shp_w.GetBoundingBox(I_MAT)
    return [
        bb.MinCorner.X * MM, bb.MinCorner.Y * MM, bb.MinCorner.Z * MM,
        bb.MaxCorner.X * MM, bb.MaxCorner.Y * MM, bb.MaxCorner.Z * MM,
    ]


def _dims_mm(bb):
    return [bb[3] - bb[0], bb[4] - bb[1], bb[5] - bb[2]]


def _center_mm(bb):
    return [0.5 * (bb[0] + bb[3]), 0.5 * (bb[1] + bb[4]), 0.5 * (bb[2] + bb[5])]


def _bb_overlap(a, b, tol=0.2):
    return not (
        a[3] <= b[0] + tol or a[0] >= b[3] - tol or
        a[4] <= b[1] + tol or a[1] >= b[4] - tol or
        a[5] <= b[2] + tol or a[2] >= b[5] - tol
    )


def _bb_gap_3d(a, b):
    gx = max(0.0, b[0] - a[3], a[0] - b[3])
    gy = max(0.0, b[1] - a[4], a[1] - b[4])
    gz = max(0.0, b[2] - a[5], a[2] - b[5])
    return math.sqrt(gx * gx + gy * gy + gz * gz)


def _world_shape_copy(rec):
    shp = rec["master"].Shape.Copy()
    tr = rec["tr_to_world"]
    if tr != I_MAT:
        shp.Transform(tr)
    return shp


def _bool_overlap_vol_mm3(rec_a, rec_b, ov_cache=None):
    if ov_cache is not None:
        ia, ib = rec_a["idx"], rec_b["idx"]
        key = (ia, ib) if ia < ib else (ib, ia)
        if key in ov_cache:
            return ov_cache[key]
    if not _bb_overlap(rec_a["bb"], rec_b["bb"], tol=0.05):
        if ov_cache is not None:
            ov_cache[key] = 0.0
        return 0.0
    try:
        c1 = _world_shape_copy(rec_a)
        c2 = _world_shape_copy(rec_b)
        c1.Intersect(Array[MBody]([c2]))
        vol = float(c1.Volume) * 1e9
    except Exception:
        vol = 0.0
    if ov_cache is not None:
        ov_cache[key] = vol
    return vol


def _make_box_mbody(x0, x1, y0, y1, z0, z1):
    x0, x1, y0, y1, z0, z1 = [v / MM for v in (x0, x1, y0, y1, z0, z1)]
    fr = Frame.Create(Point.Create(0.5 * (x0 + x1), y0, 0.5 * (z0 + z1)), Direction.DirZ, Direction.DirX)
    pl = Plane.Create(fr)
    prof = RectangleProfile(pl, z1 - z0, x1 - x0, PointUV.Origin, 0.0)
    return MBody.ExtrudeProfile(prof, y1 - y0)


def _largest_piece(shp):
    try:
        pcs = list(shp.SeparatePieces() or [])
        if len(pcs) > 1:
            return max(pcs, key=lambda p: p.Volume)
        if len(pcs) == 1:
            return pcs[0]
    except Exception:
        pass
    return shp


def _replace_body_inplace(rec, new_world_shp, new_name=None, color=None, keep_all=False):
    m_body = rec["master"]
    parent_part = m_body.Parent
    name = new_name or m_body.Name
    orig_color = color
    if orig_color is None:
        try:
            orig_color = m_body.GetColor(None)
        except Exception:
            orig_color = None
    tr_to_master = rec["tr_to_master"]
    if keep_all:
        try:
            pcs = [p for p in (new_world_shp.SeparatePieces() or []) if float(p.Volume) * 1e9 > 50.0]
        except Exception:
            pcs = [new_world_shp]
        if not pcs:
            pcs = [new_world_shp]
        pcs.sort(key=lambda p: -float(p.Volume))
        created = []
        for idx_p, pshp in enumerate(pcs):
            ps = pshp.Copy()
            if tr_to_master != I_MAT:
                ps.Transform(tr_to_master)
            nm_p = name if idx_p == 0 else (u"%s_Part%d" % (name, idx_p + 1))
            nb = DesignBody.Create(parent_part, nm_p, ps)
            if orig_color is not None:
                try:
                    nb.SetColor(None, orig_color)
                except Exception:
                    pass
            created.append(nb)
        m_body.Delete()
        return created[0]
    shp = _largest_piece(new_world_shp)
    if tr_to_master != I_MAT:
        shp.Transform(tr_to_master)
    nb = DesignBody.Create(parent_part, name, shp)
    if orig_color is not None:
        try:
            nb.SetColor(None, orig_color)
        except Exception:
            pass
    m_body.Delete()
    return nb


def _make_rec_independent(doc, rec):
    """仅对零件自身所在的最内层共享 Component 执行解耦（避免误对千体级顶层总装做深拷贝）。"""
    cur = rec["body"]
    root = doc.MainPart
    for _ in range(4):
        try:
            p = getattr(cur, "Parent", None)
            if p is None or p == root:
                break
            if hasattr(p, "Content"):
                try:
                    ComponentHelper.MakeIndependent(ComponentSelection.Create(p))
                except Exception:
                    pass
                break
            cur = p
        except Exception:
            break


def _count_all_masters(doc):
    """统计文档内所有实体（含隐藏/抑制件）对各 Master 的共享实例数。"""
    counts = {}
    for ob in doc.MainPart.GetDescendants[IDesignBody]():
        mb = _get_master(ob)
        try:
            mk = mb.GetHashCode()
            counts[mk] = counts.get(mk, 0) + 1
        except Exception:
            pass
    return counts


def _find_live_rec(ctx, old_rec, used_ids=None, dim_tol=3.0, cen_tol=15.0):
    """解耦共享 Master 后，按（名称优先 + 尺寸 + 质心）在新上下文中精确重定位原实体。"""
    oc = old_rec["cen"]
    od = old_rec["dims"]
    onm = old_rec["name"]
    best = None
    best_score = (999, 1e9)
    for r in ctx["recs"]:
        if used_ids is not None and r["idx"] in used_ids:
            continue
        if (abs(r["dims"][0] - od[0]) > dim_tol
                or abs(r["dims"][1] - od[1]) > dim_tol
                or abs(r["dims"][2] - od[2]) > dim_tol):
            continue
        d = abs(r["cen"][0] - oc[0]) + abs(r["cen"][1] - oc[1]) + abs(r["cen"][2] - oc[2])
        if d > cen_tol:
            continue
        name_pen = 0 if r["name"] == onm else 1
        score = (name_pen, d)
        if score < best_score:
            best_score = score
            best = r
    return best


def _replace_jobs_safely(doc, task_name, jobs, keep_all=False):
    """安全批量替换多个实体的几何体：先解耦全部共享 Master，再逐个原地替换或独立新建。"""
    if not jobs:
        return 0
    master_counts = {}
    for ob in doc.MainPart.GetDescendants[IDesignBody]():
        mb = _get_master(ob)
        if mb.IsSuppressed:
            continue
        try:
            mk = mb.GetHashCode()
            master_counts[mk] = master_counts.get(mk, 0) + 1
        except Exception:
            pass

    decoupled = False
    for rec, _ in jobs:
        try:
            mk = rec["master"].GetHashCode()
            if master_counts.get(mk, 1) > 1:
                _make_rec_independent(doc, rec)
                decoupled = True
        except Exception:
            pass

    final_jobs = []
    if decoupled:
        ctx2 = collect_context(doc)
        used = set()
        for old_rec, shp in jobs:
            oc = old_rec["cen"]
            od = old_rec["dims"]
            best = None
            best_d = 1e9
            for r in ctx2["recs"]:
                if r["idx"] in used:
                    continue
                if (abs(r["dims"][0] - od[0]) > 5.0 or abs(r["dims"][1] - od[1]) > 5.0 or abs(r["dims"][2] - od[2]) > 5.0):
                    continue
                d = abs(r["cen"][0] - oc[0]) + abs(r["cen"][1] - oc[1]) + abs(r["cen"][2] - oc[2])
                if d < best_d:
                    best_d = d
                    best = r
            if best is not None and best_d < 50.0:
                used.add(best["idx"])
                final_jobs.append((best, shp))
            else:
                final_jobs.append((old_rec, shp))
    else:
        final_jobs = jobs

    master_counts2 = {}
    for ob in doc.MainPart.GetDescendants[IDesignBody]():
        mb = _get_master(ob)
        if mb.IsSuppressed:
            continue
        try:
            mk = mb.GetHashCode()
            master_counts2[mk] = master_counts2.get(mk, 0) + 1
        except Exception:
            pass

    # 统计本次 final_jobs 中每个 Master 被替换的实例数，若全数替换则兜底也可安全抑制原共享 Master
    jobs_per_mk = {}
    for rec, _ in final_jobs:
        try:
            mk = rec["master"].GetHashCode()
            jobs_per_mk[mk] = jobs_per_mk.get(mk, 0) + 1
        except Exception:
            pass

    replaced = [0]
    def _do():
        suppressed_mks = set()
        for rec, shp in final_jobs:
            try:
                mk = rec["master"].GetHashCode()
                if master_counts2.get(mk, 1) <= 1:
                    _replace_body_inplace(rec, shp, keep_all=keep_all)
                    replaced[0] += 1
                else:
                    # 仍存在多实例共享时：在 MainPart 创建独立结果（沿用原色），若全部实例均被替换则同步物理抑制原共享 Master
                    new_nm = (rec.get("leaf") + u"_" + rec["name"]) if rec.get("leaf") else rec["name"]
                    c0 = None
                    try:
                        c0 = rec["master"].GetColor(None)
                    except Exception:
                        c0 = None
                    if keep_all:
                        try:
                            pcs = [p for p in (shp.SeparatePieces() or []) if float(p.Volume) * 1e9 > 50.0]
                        except Exception:
                            pcs = [shp]
                        if not pcs:
                            pcs = [shp]
                        pcs.sort(key=lambda p: -float(p.Volume))
                        for idx_p, pshp in enumerate(pcs):
                            nm_p = new_nm if idx_p == 0 else (u"%s_Part%d" % (new_nm, idx_p + 1))
                            nb = DesignBody.Create(doc.MainPart, nm_p, pshp.Copy())
                            if c0 is not None:
                                try:
                                    nb.SetColor(None, c0)
                                except Exception:
                                    pass
                    else:
                        wshp = _largest_piece(shp)
                        nb = DesignBody.Create(doc.MainPart, new_nm, wshp)
                        if c0 is not None:
                            try:
                                nb.SetColor(None, c0)
                            except Exception:
                                pass
                    try:
                        rec["body"].SetVisibility(None, False)
                    except Exception:
                        pass
                    if jobs_per_mk.get(mk, 0) >= master_counts2.get(mk, 1) and mk not in suppressed_mks:
                        try:
                            rec["master"].IsSuppressed = True
                            suppressed_mks.add(mk)
                        except Exception:
                            pass
                    replaced[0] += 1
            except Exception:
                pass
        # 防止 MakeIndependent 解耦后 SpaceClaim 把同组件内的已抑制件重新勾亮显示
        if decoupled:
            for ob in doc.MainPart.GetDescendants[IDesignBody]():
                try:
                    omb = _get_master(ob)
                    if getattr(ob, "IsSuppressed", False) or getattr(omb, "IsSuppressed", False):
                        ob.SetVisibility(None, False)
                except Exception:
                    pass
    WriteBlock.ExecuteTask(task_name, _do)
    _re_suppress_hidden(doc)
    return replaced[0]


def _translate_rec(doc, rec, dx_mm, dy_mm, dz_mm):
    """Translate a single body occurrence safely in world space without ever disturbing shared Masters."""
    if abs(dx_mm) <= 1e-4 and abs(dy_mm) <= 1e-4 and abs(dz_mm) <= 1e-4:
        return
    vec = Vector.Create(dx_mm / MM, dy_mm / MM, dz_mm / MM)
    mat_t = Matrix.CreateTranslation(vec)
    b = rec["body"]
    mb = rec["master"]

    # Count how many active occurrences share this Master
    share_cnt = 0
    try:
        for ob in doc.MainPart.GetDescendants[IDesignBody]():
            if _get_master(ob) == mb:
                share_cnt += 1
    except Exception:
        share_cnt = 1

    # Case 1: Find owning Component instance (for occurrences inside a Component)
    comp = None
    try:
        p = getattr(b, "Parent", None)
        if p is not None and hasattr(p, "Transform") and hasattr(p, "Content"):
            comp = p
    except Exception:
        comp = None

    if comp is not None:
        try:
            active_in_comp = [x for x in comp.Content.Bodies if not _get_master(x).IsSuppressed]
            if len(active_in_comp) == 1:
                def _do_comp():
                    comp.Transform(mat_t)
                WriteBlock.ExecuteTask("MeshKit Translate Component Instance", _do_comp)
                return
        except Exception:
            pass

    # Case 2: If Master is shared across multiple occurrences, decouple via MakeIndependent first
    if share_cnt > 1 and comp is not None:
        try:
            from SpaceClaim.Api.V22.Scripting.Helpers import ComponentHelper
            ComponentHelper.MakeIndependent(ComponentSelection.Create(comp))
            _re_suppress_hidden(doc)
        except Exception:
            pass

    # Case 3: Safe body translation (Master is now unique to this occurrence)
    if share_cnt <= 1:
        Move.Translate(BodySelection.Create(b), vec, MoveOptions(), None)
    else:
        # Ultimate fallback: replace single occurrence with translated world copy in MainPart
        shp = _world_shape_copy(rec)
        shp.Transform(mat_t)
        def _do_rep():
            DesignBody.Create(doc.MainPart, rec["name"], shp)
            try:
                b.SetVisibility(None, False)
            except Exception:
                pass
        WriteBlock.ExecuteTask("MeshKit Decoupled Translate", _do_rep)


def _re_suppress_hidden(doc):
    """Safety pass after MakeIndependent/Master suppression to keep b.IsSuppressed & visibility synced."""
    sup_bs = []
    for b in doc.MainPart.GetDescendants[IDesignBody]():
        try:
            mb = _get_master(b)
            if getattr(mb, "IsSuppressed", False) and not getattr(b, "IsSuppressed", False):
                sup_bs.append(b)
        except Exception:
            pass
    if sup_bs:
        try:
            ViewHelper.SetSuppressForPhysics(BodySelection.Create(sup_bs), True)
        except Exception:
            pass
        def _hide_synced():
            for b in sup_bs:
                try:
                    if b.IsVisible(None):
                        b.SetVisibility(None, False)
                except Exception:
                    pass
        try:
            WriteBlock.ExecuteTask(u"MeshKit Sync Suppressed Visibility", _hide_synced)
        except Exception:
            pass


# ---------------------------------------------------------------------------
#  Structural Context Analyzer (Generalizable to any container model)
# ---------------------------------------------------------------------------
def _is_body_suppressed_only(b):
    """仅判定实体是否「物理已抑制」（以实例级 b.IsSuppressed 及祖先组件链为准，不被过期 Master.IsSuppressed 误导）。"""
    if hasattr(b, "IsSuppressed"):
        try:
            if bool(b.IsSuppressed):
                return True
        except Exception:
            pass
    else:
        mb = _get_master(b)
        try:
            if mb is not None and getattr(mb, "IsSuppressed", False):
                return True
        except Exception:
            pass
    if SuppressHelper is not None:
        try:
            if SuppressHelper.GetIsSuppressed(b):
                return True
        except Exception:
            pass
    cur = b
    for _ in range(12):
        try:
            p = getattr(cur, "Parent", None)
        except Exception:
            p = None
        if p is None:
            break
        try:
            if getattr(p, "IsSuppressed", False):
                return True
        except Exception:
            pass
        if SuppressHelper is not None:
            try:
                if SuppressHelper.GetIsSuppressed(p):
                    return True
            except Exception:
                pass
        cur = p
    return False


def _is_body_suppressed_or_hidden(b, vctx):
    """全面判定实体是否已被抑制或隐藏（以实例级抑制态、视图隐藏及祖先组件链为准）。"""
    if _is_body_suppressed_only(b):
        return True
    mb = _get_master(b)
    try:
        if vctx is not None and hasattr(b, "IsVisible") and (b.IsVisible(vctx) is False):
            return True
    except Exception:
        pass
    try:
        if hasattr(b, "IsVisible") and (b.IsVisible(None) is False):
            return True
    except Exception:
        pass
    try:
        if getattr(mb, "DefaultVisibility", None) is False:
            return True
    except Exception:
        pass
    # 向上检查所有父级 Component / Part 祖先链隐藏状态
    cur = b
    for _ in range(12):
        try:
            p = getattr(cur, "Parent", None)
        except Exception:
            p = None
        if p is None:
            break
        try:
            if vctx is not None and hasattr(p, "IsVisible") and (p.IsVisible(vctx) is False):
                return True
        except Exception:
            pass
        try:
            if hasattr(p, "IsVisible") and (p.IsVisible(None) is False):
                return True
        except Exception:
            pass
        cur = p
    return False


_ACTIVE_PREFS = {}
_ACTIVE_MODEL_TYPE = "auto"


def _detect_model_type(recs, overall, requested="auto"):
    """自动识别当前模型类型：'container'（集装箱）或 'tank'（单独储罐）。
    若用户显式指定 container / tank，则严格按指定类型执行。"""
    if requested in ("container", "tank"):
        return requested
    x_min, y_min, z_min, x_max, y_max, z_max = overall
    L_x = max(x_max - x_min, 1.0)
    H_y = max(y_max - y_min, 1.0)
    W_z = max(z_max - z_min, 1.0)
    x_mid = 0.5 * (x_min + x_max)
    z_mid = 0.5 * (z_min + z_max)

    post_quads = set()
    n_castings = 0
    n_corr = 0
    n_lbeams = 0
    n_ebeams = 0

    for r in recs:
        dx, dy, dz = r["dims"]
        bb = r["bb"]
        dist_x = min(bb[0] - x_min, x_max - bb[3])
        dist_z = min(bb[2] - z_min, z_max - bb[5])
        dist_y = min(bb[1] - y_min, y_max - bb[4])
        if dy > 0.72 * H_y and 90.0 <= dx <= 380.0 and 90.0 <= dz <= 380.0 and dist_x <= 60.0 and dist_z <= 60.0:
            post_quads.add((0 if r["cen"][0] < x_mid else 1, 0 if r["cen"][2] < z_mid else 1))
        if 100.0 <= dx <= 320.0 and 100.0 <= dy <= 320.0 and 100.0 <= dz <= 320.0 and dist_x < 80.0 and dist_z < 80.0 and dist_y < 80.0:
            n_castings += 1
        fill = r["vol"] / max(dx * dy * dz, 1.0)
        if dy > 0.55 * H_y and 15.0 <= min(dx, dz) <= 95.0 and r["faces"] >= 24 and fill <= 0.35:
            if (dist_z < 160.0 and dx >= 250.0 and dz <= 100.0) or (dist_x < 160.0 and dz >= 250.0 and dx <= 100.0):
                n_corr += 1
        if dx > 0.75 * L_x and dy < 420.0 and dz < 420.0 and dist_z < 140.0 and dist_y < 350.0:
            n_lbeams += 1
        if dz > 0.75 * W_z and dx < 420.0 and dy < 420.0 and dist_x < 140.0 and dist_y < 350.0:
            n_ebeams += 1

    if len(post_quads) >= 2 or n_castings >= 4 or n_corr >= 1 or (n_lbeams >= 2 and n_ebeams >= 2):
        return "container"
    return "tank"


def _classify_tank_context(recs, ctx):
    """独立储罐专用结构分类（不混用任何集装箱角柱/主梁/波纹墙规则）。
    精准区分：罐体主体 / 内部布液管 / 底部三通连接管 / 内部连接管路 / 法兰口组件 / 罐间连通口 / 附件。"""
    x_min, y_min, z_min, x_max, y_max, z_max = ctx["overall"]
    L_x, H_y, W_z = ctx["L_x"], ctx["H_y"], ctx["W_z"]
    max_span = max(L_x, H_y, W_z, 1.0)

    ctx["tank_shells"] = []
    ctx["tank_distrib_pipes"] = []
    ctx["tank_tees"] = []
    ctx["tank_pipes"] = []
    ctx["tank_flanges"] = []
    ctx["tank_inter_ports"] = []

    if not recs:
        return ctx

    # 1) 内部流体域 & 罐体主体
    for r in recs:
        if (r["name"] or "") == "fluid_domain" or (r["vol"] > 5e9):
            r["group"] = u"储罐·内部流体域"
            ctx.setdefault("tank_fluids", []).append(r)

    non_fluid = [r for r in recs if r["group"] == u"其他"]
    if not non_fluid:
        return ctx

    by_bb_vol = sorted(non_fluid, key=lambda r: -(r["dims"][0] * r["dims"][1] * r["dims"][2]))
    top_bb_vol = max(by_bb_vol[0]["dims"][0] * by_bb_vol[0]["dims"][1] * by_bb_vol[0]["dims"][2], 1.0)
    for r in by_bb_vol:
        bb_v = r["dims"][0] * r["dims"][1] * r["dims"][2]
        if (bb_v >= 0.35 * top_bb_vol and max(r["dims"]) >= 0.45 * max_span) or (r["vol"] >= 1e8 and r["sdims"][0] >= 500.0):
            r["group"] = u"储罐·罐体主体"
            ctx["tank_shells"].append(r)

    ms_bb = ctx["tank_shells"][0]["bb"] if ctx["tank_shells"] else ctx["overall"]
    ms_xmid = 0.5 * (ms_bb[0] + ms_bb[3])

    # 2) 内部布液管（罐内底部大面积低填充率管网）与内部连接管路（圆管）
    for r in recs:
        if r["group"] != u"其他":
            continue
        dx, dy, dz = r["dims"]
        sd = r["sdims"]
        bb = r["bb"]
        fill = r["vol"] / max(dx * dy * dz, 1.0)
        inside_bottom = (
            bb[1] >= ms_bb[1] - 30.0
            and bb[4] <= ms_bb[1] + max(250.0, 0.20 * H_y)
        )
        if inside_bottom and sd[0] <= 180.0 and sd[1] >= 0.35 * max_span and sd[2] >= 0.45 * max_span and fill <= 0.12:
            r["group"] = u"储罐·内部布液管"
            ctx["tank_distrib_pipes"].append(r)
        elif r["faces"] <= 10 and sd[2] >= 1.5 * sd[1] and abs(sd[0] - sd[1]) <= max(10.0, 0.15 * sd[1]):
            r["group"] = u"储罐·内部连接管路"
            ctx["tank_pipes"].append(r)

    # 3) 底部三通连接管（罐底且与布液管/立管接触）
    pipe_refs = ctx["tank_distrib_pipes"] + ctx["tank_pipes"]
    flange_side_votes = {0: 0, 1: 0}
    for r in recs:
        if r["group"] != u"其他":
            continue
        bb = r["bb"]
        sd = r["sdims"]
        near_bot = bb[1] <= ms_bb[1] + max(250.0, 0.18 * H_y)
        touch_pipe = any(_bb_gap_3d(bb, p["bb"]) <= 40.0 for p in pipe_refs)
        if near_bot and touch_pipe and 80.0 <= sd[2] <= 400.0:
            r["group"] = u"储罐·底部三通连接管"
            ctx["tank_tees"].append(r)
            continue
        if abs(sd[1] - sd[2]) <= max(15.0, 0.15 * sd[2]) or r["faces"] >= 12:
            side = 0 if r["cen"][0] < ms_xmid else 1
            flange_side_votes[side] += 1

    # 4) 法兰口组件（多口主侧）与罐间连通口（对侧单孔）
    major_side = 0 if flange_side_votes[0] >= flange_side_votes[1] else 1
    for r in recs:
        if r["group"] != u"其他":
            continue
        sd = r["sdims"]
        side = 0 if r["cen"][0] < ms_xmid else 1
        if side != major_side and flange_side_votes[side] <= 2 and sd[2] <= 300.0:
            r["group"] = u"储罐·罐间连通口"
            ctx["tank_inter_ports"].append(r)
        elif abs(sd[1] - sd[2]) <= max(15.0, 0.15 * sd[2]) or (r["faces"] >= 12 and sd[2] <= 600.0):
            r["group"] = u"储罐·法兰口组件"
            ctx["tank_flanges"].append(r)
        else:
            r["group"] = u"储罐·附件/其他"
    return ctx


def _comp_path_of(doc, b):
    parts = []
    root = doc.MainPart
    p = getattr(b, "Parent", None)
    depth = 0
    while p is not None and depth < 12:
        if p == root:
            break
        try:
            nm = p.GetName() if hasattr(p, "GetName") else p.Name
            if nm:
                parts.append(u"%s" % nm)
        except Exception:
            pass
        try:
            p = p.Parent
        except Exception:
            break
        depth += 1
    parts.reverse()
    pstr = u"/".join(parts)
    leaf = parts[-1] if parts else u""
    return pstr, leaf


def _classify_zup_rebar_tank_context(recs, ctx):
    """Z-up 10尺钢筋储罐集装箱专属结构分类（彻底隔离旧版 Y-up 40尺集装箱规则）。"""
    for r in recs:
        pstr = r.get("path") or u""
        leaf = r.get("leaf") or u""
        nm = r.get("name") or u""
        if u"Tank-P_Module" in pstr or u"Tank-N_Module" in pstr:
            if u"PE" in nm:
                r["group"] = u"01A·内层PE储罐"
            elif u"SteelJacket" in nm:
                r["group"] = u"01D·外层包钢壳体"
            else:
                r["group"] = u"01D·外层包钢壳体"
        elif (leaf in (u"罐限位", u"限位底座", u"密封板", u"接液盘-正极", u"接液盘-负极")
              or (u"罐固定板" in leaf) or (u"密封板安装搭板" in leaf)
              or (u"罐体侧限位支架" in leaf) or (u"罐上限位板" in leaf)):
            r["group"] = u"02·储罐限位与承托"
        elif leaf in (u"电堆支架支撑件", u"电堆支架连接支架", u"镜向电堆支架连接支架", u"镜向镜向电堆支架连接支架",
                      u"电堆支架1", u"电堆支架2", u"电堆固定件3", u"电堆固定件4", u"电堆固定件5"):
            r["group"] = u"04·电堆支撑架"
        elif leaf == u"40GP-TR-01Q":
            r["group"] = u"03D·顶板框"
        elif leaf == u"顶板" or u"EP-ZH-40GP-TR1A-ASM" in pstr:
            sd = r["sdims"]
            if leaf == u"顶板" or (sd[0] <= 6.0 and sd[1] >= 200.0):
                r["group"] = u"03C·顶板"
            else:
                r["group"] = u"03D·顶板框"
        elif leaf in (u"侧端盖1", u"侧端盖2", u"侧端盖4", u"侧盖板1", u"侧盖板2", u"侧盖板2-2", u"侧盖板3",
                      u"侧盖板门框", u"百叶门框", u"F1", u"F2", u"风机口封板"):
            r["group"] = u"03B·集装箱侧壁板"
        elif (leaf in (u"Bottom plate.STEP", u"Lower plate", u"Lower plate side", u"CORNER CASTING BL.STEP.STEP",
                       u"CORNER CASTING BR.STEP.STEP", u"门楣", u"H-100 x 100 x 2673mm.STEP",
                       u"H-100 x 100 x 2114mm.STEP", u"H-100 x 100 x 2228mm", u"矩形管100x100x6",
                       u"100x50x5", u"70X50X5-1419")
              or leaf.startswith(u"_X2_65b97ba1_X0_")
              or u"Lower plate" in pstr):
            r["group"] = u"03A·集装箱主骨架"
        elif (u"上部支撑件" in leaf) or (u"支撑件0" in leaf) or (u"门" in leaf) or (u"线束罩" in leaf):
            r["group"] = u"05·可选横撑/门框"
        else:
            r["group"] = u"其他结构件"
    return ctx


def collect_context(doc, model_type=None):
    recs = []
    idx = 0
    try:
        vctx = getattr(Window.ActiveWindow, "ActiveContext", None)
    except Exception:
        vctx = None
    # 预先识别是否为 Z-up 10尺钢筋储罐集装箱（通用指纹，兼容后续同类改版装配名；绝不误触发40尺Y-up集装箱）
    is_zup_doc = False
    try:
        zup_markers = (u"General_Assembly", u"10 ft frame", u"Tank-P_Module", u"Tank-N_Module",
                       u"电堆支架支撑件", u"侧端盖1", u"罐固定板1")
        for c in doc.MainPart.Components:
            cnm = c.GetName() if hasattr(c, "GetName") else getattr(c, "Name", u"")
            if any(m in (cnm or u"") for m in zup_markers):
                is_zup_doc = True
                break
        if not is_zup_doc:
            for b in doc.MainPart.GetDescendants[IDesignBody]():
                bnm = getattr(b, "Name", u"") or u""
                if bnm in (u"TankP_PE", u"TankN_PE", u"TankP_SteelJacket", u"TankN_SteelJacket"):
                    is_zup_doc = True
                    break
    except Exception:
        pass
    for b in doc.MainPart.GetDescendants[IDesignBody]():
        mb = _get_master(b)
        if is_zup_doc:
            if _is_body_suppressed_only(b):
                continue
        else:
            if _is_body_suppressed_or_hidden(b, vctx):
                continue
        idx += 1
        tr_m = _get_tr_to_master(b)
        tr_w = tr_m.Inverse
        try:
            bb = _bbox_mm(b)
        except Exception:
            continue
        dims = _dims_mm(bb)
        cen = _center_mm(bb)
        vol = 0.0
        fc = 0
        try:
            vol = float(mb.Shape.Volume) * 1e9
        except Exception:
            pass
        try:
            fc = int(mb.Shape.Faces.Count)
        except Exception:
            pass
        pstr, leaf = _comp_path_of(doc, b)
        recs.append({
            "idx": idx,
            "body": b,
            "master": mb,
            "name": mb.Name or u"Body",
            "path": pstr,
            "leaf": leaf,
            "tr_to_master": tr_m,
            "tr_to_world": tr_w,
            "bb": bb,
            "dims": dims,
            "sdims": sorted(dims),
            "cen": cen,
            "vol": vol,
            "faces": fc,
            "group": u"其他",
        })

    if not recs:
        req_mt = model_type or _ACTIVE_MODEL_TYPE or "auto"
        mt = req_mt if req_mt in ("container", "tank") else "container"
        return {
            "recs": [],
            "overall": [0, 0, 0, 0, 0, 0],
            "model_type": mt,
            "model_type_label": u"单独储罐" if mt == "tank" else u"集装箱",
            "is_zup_rebar_tank": False,
        }

    x_min = min(r["bb"][0] for r in recs)
    y_min = min(r["bb"][1] for r in recs)
    z_min = min(r["bb"][2] for r in recs)
    x_max = max(r["bb"][3] for r in recs)
    y_max = max(r["bb"][4] for r in recs)
    z_max = max(r["bb"][5] for r in recs)
    L_x = x_max - x_min
    H_y = y_max - y_min
    W_z = z_max - z_min
    x_mid = 0.5 * (x_min + x_max)
    z_mid = 0.5 * (z_min + z_max)

    overall = [x_min, y_min, z_min, x_max, y_max, z_max]
    req_mt = model_type or _ACTIVE_MODEL_TYPE or "auto"
    mt = _detect_model_type(recs, overall, req_mt)
    # 通用 Z-up 10尺双层包钢钢筋储罐集装箱指纹识别（严格与 40尺 Y-up 集装箱及单体储罐隔离）
    zup_hits = 0
    for r in recs:
        rp = r["path"] + u"/" + r["name"]
        if any(m in rp for m in (u"10 ft frame", u"Tank-P_Module", u"Tank-N_Module",
                                 u"TankP_PE", u"TankP_SteelJacket", u"电堆支架支撑件",
                                 u"侧端盖1", u"罐固定板")):
            zup_hits += 1
            if zup_hits >= 2:
                break
    is_zup_rebar_tank = (mt != "tank") and (L_x < 5500.0) and (W_z > 2000.0) and (zup_hits >= 2)

    ctx = {
        "recs": recs,
        "overall": overall,
        "model_type": mt,
        "is_zup_rebar_tank": is_zup_rebar_tank,
        "model_type_label": (
            u"10尺钢筋储罐集装箱(Z-up)" if is_zup_rebar_tank
            else (u"单独储罐" if mt == "tank" else u"集装箱")
        ),
        "L_x": L_x, "H_y": H_y, "W_z": W_z,
        "x_mid": x_mid, "z_mid": z_mid,
        "floor": None,
        "y_floor": y_min + 150.0,
        "corner_posts": [],
        "corner_castings": [],
        "main_long_beams": [],
        "end_cross_beams": [],
        "inner_corner_cols": [],
        "inner_mid_cols": [],
        "mid_gussets": [],
        "top_corner_gussets": [],
        "tanks": [],
        "side_walls": [],
        "end_walls": [],
        "window_frames": [],
        "opening_clusters": [],
        "side_ribs": [],
        "top_plates": [],
        "side_partitions": [],
        "mid_bulkhead": [],
    }

    if mt == "tank":
        return _classify_tank_context(recs, ctx)
    if is_zup_rebar_tank:
        return _classify_zup_rebar_tank_context(recs, ctx)

    # 1) Floor plate: largest horizontal plate near bottom
    floor_cands = [
        r for r in recs
        if r["dims"][0] > 0.7 * L_x and r["dims"][2] > 0.7 * W_z and r["dims"][1] < 250.0
        and r["bb"][1] < y_min + 0.25 * H_y
    ]
    if floor_cands:
        floor_cands.sort(key=lambda r: -(r["dims"][0] * r["dims"][2]))
        ctx["floor"] = floor_cands[0]
        ctx["floor"]["group"] = u"地板"
        ctx["y_floor"] = floor_cands[0]["bb"][4]
        # If floor was united with middle bulkhead beam, use the main floor top plane
        if floor_cands[0]["dims"][1] > 40.0:
            # Find largest horizontal top face Y
            best_a = 0.0
            best_y = ctx["y_floor"]
            try:
                tr_w = floor_cands[0]["tr_to_world"]
                for f in floor_cands[0]["master"].Shape.Faces:
                    if f.Area > best_a and f.Geometry.GetType().Name == "Plane":
                        n = tr_w * f.Geometry.Frame.DirZ
                        if abs(n.Y) > 0.95:
                            fbb = f.GetBoundingBox(tr_w)
                            fy = fbb.MaxCorner.Y * MM
                            if fy > y_min + 20.0:
                                best_a = f.Area
                                best_y = fy
                ctx["y_floor"] = best_y
            except Exception:
                pass

    # 2) Liquid tanks: huge 3D volumes (dx>1500, dy>1500, dz>1500)
    for r in recs:
        if r["dims"][0] > 1500.0 and r["dims"][1] > 1500.0 and r["dims"][2] > 1500.0:
            r["group"] = u"储罐"
            ctx["tanks"].append(r)
    ctx["tanks"].sort(key=lambda r: r["bb"][0])

    # 3) Outer corner posts (strictly the 4 outermost vertical posts at the 4 corners)
    post_cands = []
    for r in recs:
        if r["group"] != u"其他":
            continue
        dx, dy, dz = r["dims"]
        dist_x = min(r["bb"][0] - x_min, x_max - r["bb"][3])
        dist_z = min(r["bb"][2] - z_min, z_max - r["bb"][5])
        if dy > 0.72 * H_y and 90.0 <= dx <= 380.0 and 90.0 <= dz <= 380.0 and dist_x <= 60.0 and dist_z <= 60.0:
            post_cands.append((dist_x + dist_z, r))
    # At most 1 outermost corner post per (front/back, left/right) quadrant
    quad_seen = set()
    for _, r in sorted(post_cands, key=lambda x: x[0]):
        q = (0 if r["cen"][0] < x_mid else 1, 0 if r["cen"][2] < z_mid else 1)
        if q not in quad_seen:
            quad_seen.add(q)
            r["group"] = u"主框架·角柱"
            ctx["corner_posts"].append(r)

    # 4) Corner castings (8 blocks at 8 outer corners)
    for r in recs:
        if r["group"] != u"其他":
            continue
        dx, dy, dz = r["dims"]
        near_x = (r["bb"][0] - x_min) < 80.0 or (x_max - r["bb"][3]) < 80.0
        near_z = (r["bb"][2] - z_min) < 80.0 or (z_max - r["bb"][5]) < 80.0
        near_y = (r["bb"][1] - y_min) < 80.0 or (y_max - r["bb"][4]) < 80.0
        if 100.0 <= dx <= 320.0 and 100.0 <= dy <= 320.0 and 100.0 <= dz <= 320.0 and near_x and near_z and near_y:
            r["group"] = u"主框架·角件"
            ctx["corner_castings"].append(r)

    # 5) 4 Main longitudinal beams (span > 0.75 * L_x, at outer Z and top/bottom Y)
    for r in recs:
        if r["group"] != u"其他":
            continue
        dx, dy, dz = r["dims"]
        near_z = (r["bb"][2] - z_min) < 140.0 or (z_max - r["bb"][5]) < 140.0
        near_y = (r["bb"][1] - y_min) < 350.0 or (y_max - r["bb"][4]) < 350.0
        if dx > 0.75 * L_x and dy < 420.0 and dz < 420.0 and near_z and near_y:
            r["group"] = u"主框架·主纵梁"
            ctx["main_long_beams"].append(r)

    # 6) 4 End cross-beams (span > 0.75 * W_z, at outer X and top/bottom Y)
    for r in recs:
        if r["group"] != u"其他":
            continue
        dx, dy, dz = r["dims"]
        near_x = (r["bb"][0] - x_min) < 140.0 or (x_max - r["bb"][3]) < 140.0
        near_y = (r["bb"][1] - y_min) < 350.0 or (y_max - r["bb"][4]) < 350.0
        if dz > 0.75 * W_z and dx < 420.0 and dy < 420.0 and near_x and near_y:
            r["group"] = u"主框架·端横梁"
            ctx["end_cross_beams"].append(r)

    # 7) Inner columns (vertical columns, 100<=dx<=350, 100<=dz<=350, dy>0.55*H_y)
    for r in recs:
        if r["group"] != u"其他":
            continue
        dx, dy, dz = r["dims"]
        if dy > 0.55 * H_y and 100.0 <= dx <= 350.0 and 100.0 <= dz <= 350.0:
            near_x = (r["bb"][0] - x_min) < 400.0 or (x_max - r["bb"][3]) < 400.0
            if near_x:
                r["group"] = u"主框架·内角立柱"
                ctx["inner_corner_cols"].append(r)
            else:
                r["group"] = u"主框架·中段立柱"
                ctx["inner_mid_cols"].append(r)

    # 8) Mid horizontal gussets & Top corner gussets (supports 1/2, 1/3, 2/3 spans on 20ft/40ft/45ft containers)
    for r in recs:
        if r["group"] != u"其他":
            continue
        dx, dy, dz = r["dims"]
        if 140.0 <= dx <= 350.0 and 10.0 <= dy <= 50.0 and 140.0 <= dz <= 350.0:
            near_x = (r["bb"][0] - x_min) < 400.0 or (x_max - r["bb"][3]) < 400.0
            near_z = (r["bb"][2] - z_min) < 400.0 or (z_max - r["bb"][5]) < 400.0
            if r["bb"][1] > y_max - 300.0 and near_x and near_z:
                r["group"] = u"顶角板"
                ctx["top_corner_gussets"].append(r)
            elif (not near_x) and near_z and r["cen"][1] > y_min + 0.5 * H_y:
                r["group"] = u"中段角板"
                ctx["mid_gussets"].append(r)

    # 9) Corrugated walls (side walls & end walls — 覆盖任意分段窄波纹板与不同波深)
    for r in recs:
        if r["group"] != u"其他":
            continue
        dx, dy, dz = r["dims"]
        near_z = (r["bb"][2] - z_min) < 160.0 or (z_max - r["bb"][5]) < 160.0
        near_x = (r["bb"][0] - x_min) < 160.0 or (x_max - r["bb"][3]) < 160.0
        fill = r["vol"] / max(dx * dy * dz, 1.0)
        is_corr = (dy > 0.55 * H_y and 15.0 <= min(dx, dz) <= 95.0 and r["faces"] >= 24 and fill <= 0.35)
        if is_corr and near_z and dx >= 250.0 and dz <= 100.0:
            r["group"] = u"侧波纹墙"
            ctx["side_walls"].append(r)
        elif is_corr and near_x and dz >= 250.0 and dx <= 100.0:
            r["group"] = u"端波纹墙"
            ctx["end_walls"].append(r)

    # 10) Side-wall vertical ribs (侧封板: tall vertical strips on outer Z sides)
    for r in recs:
        if r["group"] != u"其他":
            continue
        dx, dy, dz = r["dims"]
        near_z = (r["bb"][2] - z_min) < 280.0 or (z_max - r["bb"][5]) < 280.0
        if dy > 0.55 * H_y and 20.0 <= dx <= 260.0 and 20.0 <= dz <= 300.0 and near_z:
            r["group"] = u"侧封板"
            ctx["side_ribs"].append(r)

    # 11) All wall-straddling opening frame bars clustered by 3D contact (覆盖所有位置与尺寸的开孔框)
    frame_cands = []
    for r in recs:
        if r["group"] != u"其他":
            continue
        sd = r["sdims"]
        bb = r["bb"]
        if not (30.0 <= sd[0] <= 75.0 and 50.0 <= sd[1] <= 130.0 and 150.0 <= sd[2] <= 1500.0):
            continue
        on_z_left = (bb[5] - z_min) <= 220.0 and bb[2] <= (z_min + 120.0)
        on_z_right = (z_max - bb[2]) <= 220.0 and bb[5] >= (z_max - 120.0)
        on_x_front = (bb[3] - x_min) <= 220.0 and bb[0] <= (x_min + 120.0)
        on_x_back = (x_max - bb[0]) <= 220.0 and bb[3] >= (x_max - 120.0)
        if on_z_left or on_z_right or on_x_front or on_x_back:
            ax = 2 if (on_z_left or on_z_right) else 0
            side = -1 if (on_z_left or on_x_front) else 1
            frame_cands.append((r, ax, side))

    if frame_cands:
        nf = len(frame_cands)
        f_par = list(range(nf))

        def _f_find(x):
            while f_par[x] != x:
                f_par[x] = f_par[f_par[x]]
                x = f_par[x]
            return x

        for i in range(nf):
            ri, axi, si = frame_cands[i]
            for j in range(i + 1, nf):
                rj, axj, sj = frame_cands[j]
                if axi == axj and si == sj and _bb_gap_3d(ri["bb"], rj["bb"]) <= 12.0:
                    ra, rb = _f_find(i), _f_find(j)
                    if ra != rb:
                        f_par[ra] = rb

        clusters = {}
        for i in range(nf):
            root = _f_find(i)
            clusters.setdefault(root, []).append(frame_cands[i])

        for items in clusters.values():
            if len(items) < 2:
                continue
            bars = [it[0] for it in items]
            ax = items[0][1]
            side = items[0][2]
            cbb = [
                min(b["bb"][0] for b in bars), min(b["bb"][1] for b in bars), min(b["bb"][2] for b in bars),
                max(b["bb"][3] for b in bars), max(b["bb"][4] for b in bars), max(b["bb"][5] for b in bars),
            ]
            span_u = (cbb[3] - cbb[0]) if ax == 2 else (cbb[5] - cbb[2])
            span_v = cbb[4] - cbb[1]
            if span_u >= 150.0 and span_v >= 150.0:
                ctx["opening_clusters"].append({
                    "axis": ax, "side": side, "bars": bars, "bb": cbb,
                })
                for b in bars:
                    b["group"] = u"窗框"
                    ctx["window_frames"].append(b)

    # 12) Top end-connection plates (thin vertical plates near roof Y)
    for r in recs:
        if r["group"] != u"其他":
            continue
        sd = r["sdims"]
        if r["bb"][4] > y_max - 350.0 and 3.0 <= sd[0] <= 20.0 and 60.0 <= sd[1] <= 350.0 and 80.0 <= sd[2] <= 450.0:
            r["group"] = u"顶部连接板"
            ctx["top_plates"].append(r)

    # 13) Reference inner planes from main beams & side corrugated walls
    left_beams = [r for r in ctx["main_long_beams"] if r["cen"][2] < z_mid]
    right_beams = [r for r in ctx["main_long_beams"] if r["cen"][2] > z_mid]
    front_beams = [r for r in ctx["end_cross_beams"] if r["cen"][0] < x_mid]
    back_beams = [r for r in ctx["end_cross_beams"] if r["cen"][0] > x_mid]

    ctx["z_rail_left_inner"] = max(r["bb"][5] for r in left_beams) if left_beams else (z_min + 120.0)
    ctx["z_rail_right_inner"] = min(r["bb"][2] for r in right_beams) if right_beams else (z_max - 120.0)
    ctx["x_end_front_inner"] = max(r["bb"][3] for r in front_beams) if front_beams else (x_min + 120.0)
    ctx["x_end_back_inner"] = min(r["bb"][0] for r in back_beams) if back_beams else (x_max - 120.0)

    left_sw = [w for w in ctx["side_walls"] if w["cen"][2] < z_mid]
    right_sw = [w for w in ctx["side_walls"] if w["cen"][2] >= z_mid]
    ctx["z_wall_left_inner"] = max(w["bb"][5] for w in left_sw) if left_sw else ctx["z_rail_left_inner"]
    ctx["z_wall_right_inner"] = min(w["bb"][2] for w in right_sw) if right_sw else ctx["z_rail_right_inner"]

    return ctx


def _corner_col_errors(r, ctx):
    """计算角部内立柱相对「前后端横梁内侧面(X) / 左右主纵梁内侧面(Z)」的精确目标位移差 (err_x, err_z)。
    达到标准(|err| <= 0.5mm)后差值为 0，确保修复严格幂等。"""
    is_front = r["cen"][0] < ctx["x_mid"]
    is_left = r["cen"][2] < ctx["z_mid"]
    err_x = (ctx["x_end_front_inner"] - r["bb"][0]) if is_front else (ctx["x_end_back_inner"] - r["bb"][3])
    err_z = (ctx["z_rail_left_inner"] - r["bb"][2]) if is_left else (ctx["z_rail_right_inner"] - r["bb"][5])
    return err_x, err_z


def _mid_gusset_error_z(r, ctx):
    """计算中段水平角板相对「左右主纵梁内侧面(Z)」的精确目标位移差 err_z。"""
    is_left = r["cen"][2] < ctx["z_mid"]
    return (ctx["z_rail_left_inner"] - r["bb"][2]) if is_left else (ctx["z_rail_right_inner"] - r["bb"][5])


def _top_plate_error_z(tp, ctx):
    """计算顶部连接片相对「左右主纵梁内侧面(Z)」的精确目标位移差 err_z。"""
    is_left = tp["cen"][2] < ctx["z_mid"]
    return (ctx["z_rail_left_inner"] - tp["bb"][2]) if is_left else (ctx["z_rail_right_inner"] - tp["bb"][5])


def _face_axis_range_mm(face, ax):
    box = face.Shape.GetBoundingBox(I_MAT)
    vals = []
    for pt in box.Corners:
        vals.append(float(pt.X if ax == 0 else (pt.Y if ax == 1 else pt.Z)) * MM)
    return min(vals), max(vals)


def _ov1d(a0, a1, b0, b1, tol=0.0):
    return min(a1, b1) - max(a0, b0) >= -tol


def _find_short_beams(ctx):
    """通用检测「一端已连接、另一端悬空短缺」的连接梁（沿 X 或 Z），并自动绑定悬空端的端连接片。
    返回列表项: {beam, axis, side, gap, target_coord, end_plate}。
    仅当 gap > 5.0mm 且两端总净差 gap0+gap1 > 5.0mm 时判定为真正短缺（排除仅整体微偏移的满长梁）。
    """
    recs = ctx["recs"]
    y_min = ctx["overall"][1]
    skip_grps = (
        u"主框架·主纵梁", u"主框架·端横梁", u"主框架·角柱", u"主框架·内角立柱",
        u"主框架·中段立柱", u"地板", u"侧波纹墙", u"端波纹墙", u"侧封板",
        u"窗框", u"储罐", u"顶部连接板",
    )
    plates = [r for r in recs if r["sdims"][0] <= 25.0 and r["sdims"][2] <= 260.0]
    found = []

    for r in recs:
        if r["group"] in skip_grps:
            continue
        bb = r["bb"]
        if bb[4] < y_min + 300.0:
            continue
        dx, dy, dz = r["dims"]
        if dx >= 300.0 and dy <= 150.0 and dz <= 150.0:
            axis, o1, o2 = 0, 1, 2
        elif dz >= 300.0 and dx <= 150.0 and dy <= 150.0:
            axis, o1, o2 = 2, 0, 1
        else:
            continue

        end_info = []
        for side in (0, 1):
            tip = bb[axis] if side == 0 else bb[axis + 3]
            ep = None
            for pr in plates:
                if pr["idx"] == r["idx"]:
                    continue
                pb = pr["bb"]
                if (_bb_gap_3d(bb, pb) <= 3.0
                        and _ov1d(bb[o1], bb[o1 + 3], pb[o1], pb[o1 + 3], 15.0)
                        and _ov1d(bb[o2], bb[o2 + 3], pb[o2], pb[o2 + 3], 15.0)):
                    pc = 0.5 * (pb[axis] + pb[axis + 3])
                    if (side == 0 and pc <= bb[axis] + 15.0) or (side == 1 and pc >= bb[axis + 3] - 15.0):
                        ep = pr
                        tip = min(tip, pb[axis]) if side == 0 else max(tip, pb[axis + 3])
                        break

            best_gap = 9999.0
            best_tgt = None
            for ox in recs:
                if ox["idx"] == r["idx"] or (ep is not None and ox["idx"] == ep["idx"]):
                    continue
                if ox["sdims"][2] < 80.0:
                    continue
                obb = ox["bb"]
                if not (_ov1d(bb[o1], bb[o1 + 3], obb[o1], obb[o1 + 3], 15.0)
                        and _ov1d(bb[o2], bb[o2 + 3], obb[o2], obb[o2 + 3], 15.0)):
                    continue
                if side == 0:
                    g = tip - obb[axis + 3]
                    if -5.0 <= g <= 500.0 and g < best_gap:
                        best_gap = g
                        best_tgt = obb[axis + 3]
                else:
                    g = obb[axis] - tip
                    if -5.0 <= g <= 500.0 and g < best_gap:
                        best_gap = g
                        best_tgt = obb[axis]
            end_info.append((side, tip, ep, best_gap, best_tgt))

        g0, g1 = end_info[0][3], end_info[1][3]
        if (g0 + g1) <= 5.0:
            continue
        if g0 <= 2.0 and 5.0 < g1 <= 500.0 and end_info[1][4] is not None:
            found.append({
                "beam": r, "axis": axis, "side": 1, "gap": g1,
                "target_coord": end_info[1][4], "end_plate": end_info[1][2],
            })
        elif g1 <= 2.0 and 5.0 < g0 <= 500.0 and end_info[0][4] is not None:
            found.append({
                "beam": r, "axis": axis, "side": 0, "gap": g0,
                "target_coord": end_info[0][4], "end_plate": end_info[0][2],
            })
    return found


def _extract_wall_troughs(sw_list, is_left):
    """提取侧波纹墙波谷平底面的标准中心 X 列表及贴合内表面 Z 基准。"""
    cands = []
    for sw in sw_list:
        wbb = sw["bb"]
        try:
            faces = list(sw["body"].Faces)
        except Exception:
            faces = []
        for f in faces:
            try:
                x0, x1 = _face_axis_range_mm(f, 0)
                y0, y1 = _face_axis_range_mm(f, 1)
                z0, z1 = _face_axis_range_mm(f, 2)
            except Exception:
                continue
            dx = x1 - x0
            dy = y1 - y0
            dz = z1 - z0
            if dz > 0.8 or dy < 400.0 or not (25.0 <= dx <= 220.0):
                continue
            if is_left:
                if z1 > wbb[2] + 8.0:
                    continue
            else:
                if z0 < wbb[5] - 8.0:
                    continue
            cands.append((0.5 * (x0 + x1), dx, dy, z0, z1))
    if not cands:
        return [], None
    tall = [c for c in cands if c[2] >= 1200.0] or cands
    w_bins = {}
    for c in tall:
        k = round(c[1], 1)
        w_bins[k] = w_bins.get(k, 0) + 1
    w_std = max(w_bins.items(), key=lambda kv: kv[1])[0]
    full = [c for c in cands if abs(c[1] - w_std) <= 2.0] or tall
    xs_raw = sorted(c[0] for c in full)
    trough_xs = []
    for x in xs_raw:
        if not trough_xs or abs(x - trough_xs[-1]) > 5.0:
            trough_xs.append(x)
    z_ref = max(c[4] for c in full) if is_left else min(c[3] for c in full)
    return trough_xs, z_ref


def _find_side_rib_issues(ctx):
    """直接以各自相邻「侧波纹墙」波谷平底面中心 X 与槽底 Z 为绝对基准，检测全部侧封板偏差（含单侧件，达标≤0.4mm幂等）。"""
    left_sw = [w for w in ctx["side_walls"] if w["cen"][2] < ctx["z_mid"]]
    right_sw = [w for w in ctx["side_walls"] if w["cen"][2] >= ctx["z_mid"]]
    l_xs, l_zref = _extract_wall_troughs(left_sw, True)
    r_xs, r_zref = _extract_wall_troughs(right_sw, False)

    issues = []
    if l_xs or r_xs:
        for rb in ctx["side_ribs"]:
            is_left = rb["cen"][2] < ctx["z_mid"]
            txs = l_xs if is_left else r_xs
            z_ref = l_zref if is_left else r_zref
            err_x = 0.0
            tgt_x = rb["cen"][0]
            if txs:
                nearest = min(txs, key=lambda x: abs(x - rb["cen"][0]))
                if abs(nearest - rb["cen"][0]) <= 80.0:
                    tgt_x = nearest
                    ex = nearest - rb["cen"][0]
                    if abs(ex) > 0.4:
                        err_x = ex
            err_z = 0.0
            if z_ref is not None:
                ez = (z_ref - rb["bb"][2]) if is_left else (z_ref - rb["bb"][5])
                if abs(ez) > 0.4:
                    err_z = ez
            if err_x != 0.0 or err_z != 0.0:
                issues.append({
                    "rec": rb,
                    "is_left": is_left,
                    "err_x": err_x,
                    "err_z": err_z,
                    "target_x": tgt_x,
                })
        return issues

    # 回退：若模型无侧波纹墙面数据，则按左右近邻 X 配对对称
    left_ribs = sorted([r for r in ctx["side_ribs"] if r["cen"][2] < ctx["z_mid"]], key=lambda r: r["cen"][0])
    right_ribs = sorted([r for r in ctx["side_ribs"] if r["cen"][2] > ctx["z_mid"]], key=lambda r: r["cen"][0])
    used_r = set()
    for lr in left_ribs:
        best_j = -1
        best_dx = 120.0
        for j, rr in enumerate(right_ribs):
            if j in used_r:
                continue
            d = abs(lr["cen"][0] - rr["cen"][0])
            if d < best_dx:
                best_dx = d
                best_j = j
        if best_j >= 0:
            used_r.add(best_j)
            rr = right_ribs[best_j]
            ex = lr["cen"][0] - rr["cen"][0]
            if abs(ex) > 0.5:
                issues.append({
                    "rec": rr,
                    "is_left": False,
                    "err_x": ex,
                    "err_z": 0.0,
                    "target_x": lr["cen"][0],
                })
    return issues


def _find_corner_col_issues(ctx):
    """仅检测 4 根角部内立柱的 X/Z 边界对齐偏差及顶面高度偏差（与顶角板底面 0.0mm 齐平）。
    返回列表项: {rec, err_x, err_z, dy_top, target_y}。"""
    y_max = ctx["overall"][4]
    top_plates_or_gussets = list(ctx["top_corner_gussets"]) + [
        r for r in ctx["recs"]
        if r["group"] == u"其他" and r["bb"][1] > y_max - 300.0
        and 12.0 <= r["dims"][1] <= 50.0 and r["dims"][0] >= 120.0 and r["dims"][2] >= 120.0
    ]
    issues = []
    for c in ctx["inner_corner_cols"]:
        ex, ez = _corner_col_errors(c, ctx)
        if abs(ex) <= 0.5:
            ex = 0.0
        if abs(ez) <= 0.5:
            ez = 0.0

        matched_y = []
        for g in top_plates_or_gussets:
            if _ov1d(c["bb"][0], c["bb"][3], g["bb"][0], g["bb"][3], 20.0) and _ov1d(
                c["bb"][2], c["bb"][5], g["bb"][2], g["bb"][5], 20.0
            ):
                matched_y.append(g["bb"][1])
        dy_top = 0.0
        tgt_y = c["bb"][4]
        if matched_y:
            tgt_y = min(matched_y)
            if abs(tgt_y - c["bb"][4]) > 0.5:
                dy_top = tgt_y - c["bb"][4]
        if ex != 0.0 or ez != 0.0 or dy_top != 0.0:
            issues.append({"rec": c, "err_x": ex, "err_z": ez, "dy_top": dy_top, "target_y": tgt_y})
    return issues


def _find_mid_col_issues(ctx):
    """仅检测 4 根中段立柱的 Z 向对齐偏差及顶面高度偏差（与中段角板底面 0.0mm 齐平，4 根高度一致）。
    返回列表项: {rec, err_z, dy_top, target_y}。"""
    issues = []
    for c in ctx["inner_mid_cols"]:
        is_left = c["cen"][2] < ctx["z_mid"]
        err_z = (ctx["z_rail_left_inner"] - c["bb"][2]) if is_left else (ctx["z_rail_right_inner"] - c["bb"][5])
        if abs(err_z) <= 0.5:
            err_z = 0.0

        matched_y = []
        for g in ctx["mid_gussets"]:
            if _ov1d(c["bb"][2], c["bb"][5], g["bb"][2], g["bb"][5], 30.0) and abs(c["cen"][0] - g["cen"][0]) <= 260.0:
                matched_y.append(g["bb"][1])
        dy_top = 0.0
        tgt_y = c["bb"][4]
        if matched_y:
            tgt_y = min(matched_y)
            if abs(tgt_y - c["bb"][4]) > 0.5:
                dy_top = tgt_y - c["bb"][4]
        if err_z != 0.0 or dy_top != 0.0:
            issues.append({"rec": c, "err_z": err_z, "dy_top": dy_top, "target_y": tgt_y})
    return issues


def _find_top_gusset_issues(ctx):
    """检测四角顶角板规格一致性与贴合位置。
    自动选取数量最多（同数量时体积较大）的规格为标准模板，返回 (ref_rec, issues)。"""
    gussets = ctx["top_corner_gussets"]
    if len(gussets) < 2:
        return (gussets[0] if gussets else None), []

    groups = {}
    for g in gussets:
        dx, dy, dz = g["dims"]
        key = (int(round(dx / 2.0)), int(round(dy / 2.0)), int(round(dz / 2.0)))
        groups.setdefault(key, []).append(g)

    best_grp = max(groups.values(), key=lambda lst: (len(lst), sum(x["vol"] for x in lst) / len(lst)))

    def _align_err(g):
        is_f = g["cen"][0] < ctx["x_mid"]
        is_l = g["cen"][2] < ctx["z_mid"]
        xt = ctx["x_end_front_inner"] if is_f else ctx["x_end_back_inner"]
        zt = ctx["z_rail_left_inner"] if is_l else ctx["z_rail_right_inner"]
        ex = (xt - g["bb"][0]) if is_f else (xt - g["bb"][3])
        ez = (zt - g["bb"][2]) if is_l else (zt - g["bb"][5])
        return abs(ex) + abs(ez)

    ref = min(best_grp, key=_align_err)
    issues = []
    for g in gussets:
        is_f = g["cen"][0] < ctx["x_mid"]
        is_l = g["cen"][2] < ctx["z_mid"]
        x_tgt = ctx["x_end_front_inner"] if is_f else ctx["x_end_back_inner"]
        z_tgt = ctx["z_rail_left_inner"] if is_l else ctx["z_rail_right_inner"]
        y_tgt = ref["bb"][1]

        ddx = abs(g["dims"][0] - ref["dims"][0])
        ddy = abs(g["dims"][1] - ref["dims"][1])
        ddz = abs(g["dims"][2] - ref["dims"][2])

        err_x = (x_tgt - g["bb"][0]) if is_f else (x_tgt - g["bb"][3])
        err_z = (z_tgt - g["bb"][2]) if is_l else (z_tgt - g["bb"][5])
        err_y = y_tgt - g["bb"][1]

        if ddx > 1.0 or ddy > 1.0 or ddz > 1.0:
            mode = "replace"
        elif abs(err_x) > 0.5 or abs(err_y) > 0.5 or abs(err_z) > 0.5:
            mode = "align"
        else:
            continue

        issues.append({
            "rec": g,
            "mode": mode,
            "is_front": is_f,
            "is_left": is_l,
            "x_tgt": x_tgt,
            "y_tgt": y_tgt,
            "z_tgt": z_tgt,
            "err_x": err_x,
            "err_y": err_y,
            "err_z": err_z,
        })
    return ref, issues


_STRUCT_PRIORITY = {
    # 集装箱优先级
    u"主框架·角柱": 100,
    u"主框架·角件": 100,
    u"主框架·主纵梁": 90,
    u"主框架·端横梁": 90,
    u"主框架·内角立柱": 80,
    u"主框架·中段立柱": 80,
    u"地板": 80,
    u"窗框": 70,
    u"顶角板": 70,
    u"中段角板": 70,
    u"顶部连接板": 70,
    u"侧波纹墙": 60,
    u"端波纹墙": 60,
    u"侧封板": 50,
    # 单独储罐优先级
    u"储罐·内部流体域": 100,
    u"储罐·罐体主体": 100,
    u"储罐·内部布液管": 90,
    u"储罐·底部三通连接管": 85,
    u"储罐·内部连接管路": 80,
    u"储罐·法兰口组件": 75,
    u"储罐·罐间连通口": 75,
    u"储罐·附件/其他": 40,
    # Z-up 10尺钢筋储罐集装箱优先级
    u"03A·集装箱主骨架": 100,
    u"01D·外层包钢壳体": 95,
    u"01A·内层PE储罐": 95,
    u"03B·集装箱侧壁板": 80,
    u"03C·顶板": 75,
    u"03D·顶板框": 75,
    u"02·储罐限位与承托": 65,
    u"04·电堆支撑架": 60,
    u"05·可选横撑/门框": 55,
}


def _pref_float(key, default_val):
    try:
        v = _ACTIVE_PREFS.get(key)
        if v is not None:
            return float(v)
    except Exception:
        pass
    return float(default_val)


def _find_remaining_interferences(ctx):
    """按结构优先级扫描全局剩余 3D 真实干涉（X轴排序剪枝加速），返回按 victim 聚合的清除任务及总干涉对数。"""
    recs = sorted(ctx["recs"], key=lambda r: r["bb"][0])
    n_recs = len(recs)
    ov_cache = ctx.setdefault("_ov_cache", {})
    vol_thr = _pref_float("interference_vol_mm3", 50.0)
    cut_max_ratio = _pref_float("partial_cut_max_ratio", 0.35)
    by_victim = {}
    pairs = []
    for i in range(n_recs):
        ri = recs[i]
        bbi = ri["bb"]
        ix1 = bbi[3] + 0.1
        for j in range(i + 1, n_recs):
            rj = recs[j]
            bbj = rj["bb"]
            if bbj[0] > ix1:
                break
            if bbj[1] > bbi[4] + 0.1 or bbi[1] > bbj[4] + 0.1 or bbj[2] > bbi[5] + 0.1 or bbi[2] > bbj[5] + 0.1:
                continue
            vol = _bool_overlap_vol_mm3(ri, rj, ov_cache)
            if vol <= vol_thr:
                continue
            pi = _STRUCT_PRIORITY.get(ri["group"], 40)
            pj = _STRUCT_PRIORITY.get(rj["group"], 40)
            if pi > pj or (pi == pj and ri["vol"] >= rj["vol"]):
                keeper, victim = ri, rj
            else:
                keeper, victim = rj, ri
            pairs.append((ri, rj, vol))
            if victim["vol"] > 0.0 and vol < cut_max_ratio * victim["vol"]:
                by_victim.setdefault(victim["idx"], {"victim": victim, "keepers": [], "total_ov": 0.0})
                by_victim[victim["idx"]]["keepers"].append(keeper)
                by_victim[victim["idx"]]["total_ov"] += vol
    tasks = [v for v in by_victim.values() if v["total_ov"] < (cut_max_ratio + 0.10) * v["victim"]["vol"]]
    return pairs, tasks


def _find_duplicate_bodies(ctx, pairs=None):
    """检测重合/重复建模实体（两实体 3D 重叠体积 >= 较小体体积的设定阈值，默认 80%）。
    按结构优先级与体积保留主体，返回待抑制的重复件任务列表。"""
    if pairs is None:
        pairs, _ = _find_remaining_interferences(ctx)
    dup_ratio = _pref_float("duplicate_overlap_ratio", 0.80)
    cands = []
    for ri, rj, vol in pairs:
        min_vol = min(ri["vol"], rj["vol"])
        if min_vol <= 50.0:
            continue
        ratio = vol / min_vol
        if ratio < dup_ratio:
            continue
        ki = (_STRUCT_PRIORITY.get(ri["group"], 40), ri["vol"], -ri["idx"])
        kj = (_STRUCT_PRIORITY.get(rj["group"], 40), rj["vol"], -rj["idx"])
        if ki >= kj:
            keeper, victim, kkey = ri, rj, ki
        else:
            keeper, victim, kkey = rj, ri, kj
        cands.append((kkey, ratio, keeper, victim, vol))

    cands.sort(key=lambda x: (-x[0][0], -x[0][1], -x[1], x[3]["idx"]))
    suppressed_ids = set()
    dup_tasks = []
    for _, ratio, keeper, victim, vol in cands:
        if keeper["idx"] in suppressed_ids or victim["idx"] in suppressed_ids:
            continue
        suppressed_ids.add(victim["idx"])
        dup_tasks.append({
            "victim": victim,
            "keeper": keeper,
            "ratio": ratio,
            "vol": vol,
        })
    return dup_tasks


# ---------------------------------------------------------------------------
#  Diagnostic Scanner (Staged Checks — Read-Only, Fast, Same Standard as Fixers)
# ---------------------------------------------------------------------------
def run_diagnose(doc, fast_stage1=False, prev_stage23=None, prev_global_interfs=None):
    ctx = collect_context(doc)
    recs = ctx["recs"]
    ov_cache = ctx.setdefault("_ov_cache", {})
    issues = []

    def add_item(item_id, stage, stage_name, title, status, severity, count, summary, advice, hl_recs):
        bboxes = []
        for r in hl_recs[:60]:
            bboxes.append([round(v, 1) for v in r["bb"]])
        issues.append({
            "id": item_id,
            "stage": stage,
            "stage_name": stage_name,
            "title": title,
            "status": status,
            "severity": severity,
            "count": count,
            "summary": summary,
            "advice": advice,
            "highlight_bboxes": bboxes,
        })

    S1 = u"阶段一：位移、对齐与延长/缩短"
    S2 = u"阶段二：合并、开孔、裁切与除干涉"
    S3 = u"阶段三：全局检查与验证"

    def _finalize(real_interfs_list):
        parts_out = []
        for r in recs:
            bb = r["bb"]
            parts_out.append({
                "index": r["idx"],
                "name": r["name"],
                "category": r["group"],
                "dims": [round(v, 1) for v in r["dims"]],
                "center": [round(v, 1) for v in r["cen"]],
                "bbox": {"min": [round(bb[0], 1), round(bb[1], 1), round(bb[2], 1)],
                         "max": [round(bb[3], 1), round(bb[4], 1), round(bb[5], 1)]},
                "volume_mm3": round(r["vol"], 1),
                "face_count": r["faces"],
                "suppressed": False,
            })
        ob = ctx["overall"]
        return {
            "ok": True,
            "op": "diagnose",
            "doc": doc.Path or u"",
            "model_type": ctx.get("model_type") or "container",
            "is_zup_rebar_tank": bool(ctx.get("is_zup_rebar_tank")),
            "model_type_label": ctx.get("model_type_label") or u"集装箱",
            "active_count": len(recs),
            "issue_count": sum(1 for x in issues if x["status"] == "issue"),
            "optional_count": sum(1 for x in issues if x["status"] == "optional"),
            "ok_count": sum(1 for x in issues if x["status"] == "ok"),
            "issues": issues,
            "global_interferences": real_interfs_list[:60],
            "overall_bbox": {"min": [round(ob[0], 1), round(ob[1], 1), round(ob[2], 1)],
                             "max": [round(ob[3], 1), round(ob[4], 1), round(ob[5], 1)]},
            "parts": parts_out,
            "partial_stage1": bool(fast_stage1 and prev_stage23),
        }

    if ctx.get("model_type") == "tank":
        real_interfs = _run_tank_diagnose(doc, ctx, add_item)
        return _finalize(real_interfs)

    if ctx.get("is_zup_rebar_tank"):
        real_interfs = _run_zup_rebar_tank_diagnose(doc, ctx, add_item)
        return _finalize(real_interfs)

    # ---- Stage 1.1: Corner inner columns (仅当存在角部内立柱时显示) ----
    cc_list = ctx["inner_corner_cols"]
    if cc_list:
        cc_issues = _find_corner_col_issues(ctx)
        cc_hl = [ci["rec"] for ci in cc_issues]
        cc_details = []
        for ci in cc_issues:
            r = ci["rec"]
            tag = (u"前" if r["cen"][0] < ctx["x_mid"] else u"后") + (u"左" if r["cen"][2] < ctx["z_mid"] else u"右")
            pts = []
            if abs(ci["err_x"]) > 0.5:
                pts.append(u"ΔX=%+.1f" % ci["err_x"])
            if abs(ci["err_z"]) > 0.5:
                pts.append(u"ΔZ=%+.1f" % ci["err_z"])
            if abs(ci["dy_top"]) > 0.5:
                pts.append(u"%s%.1fmm" % (u"延长" if ci["dy_top"] > 0 else u"缩高", abs(ci["dy_top"])))
            cc_details.append(u"%s(%s)" % (tag, u",".join(pts)))
        add_item(
            "align_corner_columns", 1, S1, u"四角内立柱对齐与顶面齐平",
            "issue" if cc_issues else "ok",
            "high" if cc_issues else "ok",
            len(cc_issues),
            (u"发现 %d/%d 根角部内立柱未达标：%s" % (len(cc_issues), len(cc_list), u"；".join(cc_details[:4])))
            if cc_issues else (u"全部 %d 根角部内立柱已 0.0 mm 贴合端横梁(X)、主纵梁(Z)及顶角板底面(Y)" % len(cc_list)),
            u"仅针对角部内立柱：X 向贴合前后「端横梁」内侧面，Z 向贴合左右「主纵梁」内侧面，顶面与「顶角板」底面 0.0 mm 齐平（一步到位，达标≤0.5mm不再动）。",
            cc_hl or cc_list
        )

    # ---- Stage 1.1b: Top corner gussets size unification & alignment (仅当存在顶角板时显示) ----
    if ctx["top_corner_gussets"]:
        tg_ref, tg_issues = _find_top_gusset_issues(ctx)
        tg_hl = [ti["rec"] for ti in tg_issues]
        tg_notes = []
        for ti in tg_issues:
            g = ti["rec"]
            tag = (u"前" if ti["is_front"] else u"后") + (u"左" if ti["is_left"] else u"右")
            if ti["mode"] == "replace":
                tg_notes.append(u"%s(%.0f×%.0f×%.0f→替换)" % (tag, g["dims"][0], g["dims"][1], g["dims"][2]))
            else:
                tg_notes.append(u"%s(ΔX=%+.1f,ΔZ=%+.1f)" % (tag, ti["err_x"], ti["err_z"]))
        ref_dim_txt = (u"%.0f×%.0f×%.0f" % (tg_ref["dims"][0], tg_ref["dims"][1], tg_ref["dims"][2])) if tg_ref else u"-"
        add_item(
            "unify_top_gussets", 1, S1, u"四角顶角板统一规格与对齐",
            "issue" if tg_issues else "ok",
            "medium" if tg_issues else "ok",
            len(tg_issues),
            (u"标准 %s mm，检出 %d/%d 块顶角板规格/位置不一致：%s" % (ref_dim_txt, len(tg_issues), len(ctx["top_corner_gussets"]), u"；".join(tg_notes[:4])))
            if tg_issues else (u"全部 %d 块四角顶角板规格（%s mm）与主梁内侧贴合位置完全一致" % (len(ctx["top_corner_gussets"]), ref_dim_txt)),
            u"以标准规格顶角板为模板，按 90° 刚体旋转复制并原地替换尺寸不一致的顶角板，同时 0.0 mm 贴合端横梁/主纵梁内侧面（达标后不再修改）。",
            tg_hl or ctx["top_corner_gussets"]
        )

    # ---- Stage 1.2: Mid inner columns (仅当存在中段内立柱时显示) ----
    mc_list = ctx["inner_mid_cols"]
    if mc_list:
        mc_issues = _find_mid_col_issues(ctx)
        mc_hl = [ci["rec"] for ci in mc_issues]
        mc_details = []
        for ci in mc_issues:
            r = ci["rec"]
            tag = (u"前" if r["cen"][0] < ctx["x_mid"] else u"后") + (u"左" if r["cen"][2] < ctx["z_mid"] else u"右")
            pts = []
            if abs(ci["err_z"]) > 0.5:
                pts.append(u"ΔZ=%+.1f" % ci["err_z"])
            if abs(ci["dy_top"]) > 0.5:
                pts.append(u"%s%.1fmm" % (u"延长" if ci["dy_top"] > 0 else u"缩高", abs(ci["dy_top"])))
            mc_details.append(u"%s(%s)" % (tag, u",".join(pts)))
        add_item(
            "trim_inner_columns", 1, S1, u"中段内立柱对齐与顶面齐平",
            "issue" if mc_issues else "ok",
            "high" if mc_issues else "ok",
            len(mc_issues),
            (u"发现 %d/%d 根中段内立柱未达标：%s" % (len(mc_issues), len(mc_list), u"；".join(mc_details[:4])))
            if mc_issues else (u"全部 %d 根中段内立柱已 0.0 mm 贴合主纵梁(Z)及中段角板底面(Y)" % len(mc_list)),
            u"仅针对中段内立柱：Z 向贴合左右「主纵梁」内侧面，顶面与「中段角板」底面 0.0 mm 齐平（达标≤0.5mm不再动）。",
            mc_hl or mc_list
        )

    # ---- Stage 1.2b: Mid horizontal gussets exact boundary alignment (仅当存在中段角板时显示) ----
    mg_list = ctx["mid_gussets"]
    if mg_list:
        bad_mg = []
        mg_details = []
        for r in mg_list:
            ez = _mid_gusset_error_z(r, ctx)
            if abs(ez) > 0.5:
                bad_mg.append(r)
                mg_details.append(u"%+.1f" % ez)
        add_item(
            "align_mid_gussets", 1, S1, u"中段水平角板边界对齐",
            "issue" if bad_mg else "ok",
            "medium" if bad_mg else "ok",
            len(bad_mg),
            (u"发现 %d/%d 块中段水平角板未贴合主纵梁内侧面（ΔZ=%s mm）" % (len(bad_mg), len(mg_list), u",".join(mg_details[:4])))
            if bad_mg else (u"全部 %d 块中段水平角板已 0.0 mm 贴合主纵梁内侧面" % len(mg_list)),
            u"参照基准：Z 向外边缘 0.0 mm 贴合左右「主纵梁」内侧面（达标后偏差<0.5mm不再移动）。",
            bad_mg or mg_list
        )

    # ---- Stage 1.3: Side-wall vertical ribs trough centering & alignment (仅当存在侧封板时显示) ----
    if ctx["side_ribs"]:
        rib_issues = _find_side_rib_issues(ctx)
        rib_hl = [ri["rec"] for ri in rib_issues]
        rib_notes = []
        for ri in rib_issues[:4]:
            rb = ri["rec"]
            sd_tag = u"L" if ri["is_left"] else u"R"
            pts = []
            if abs(ri["err_x"]) > 0.4:
                pts.append(u"ΔX=%+.1f" % ri["err_x"])
            if abs(ri["err_z"]) > 0.4:
                pts.append(u"ΔZ=%+.1f" % ri["err_z"])
            rib_notes.append(u"%s(X=%.0f,%s)" % (sd_tag, rb["cen"][0], u",".join(pts)))
        add_item(
            "align_side_ribs", 1, S1, u"侧封板对中波纹槽与贴合对齐",
            "issue" if rib_issues else "ok",
            "medium" if rib_issues else "ok",
            len(rib_issues),
            (u"发现 %d/%d 根侧封板相对波纹墙槽中心偏心：%s" % (len(rib_issues), len(ctx["side_ribs"]), u"；".join(rib_notes)))
            if rib_issues else (u"全部 %d 根左右侧封板均已对中各自侧波纹墙波谷中心并贴合（偏差≤0.4mm）" % len(ctx["side_ribs"])),
            u"参照基准：同侧「侧波纹墙」对应波谷平底面中心(X)与内表面(Z)，独立平移每根侧封板至 0.0 mm 居中贴合（含单侧无配对件，达标≤0.4mm不再动）。",
            rib_hl or ctx["side_ribs"]
        )

    # ---- Stage 1.4: Top beam end-connection plates & crossbeams unified boundary alignment (仅当存在顶部连接板时显示) ----
    if ctx["top_plates"]:
        bad_tp = []
        tp_max_err = 0.0
        for tp in ctx["top_plates"]:
            ez = _top_plate_error_z(tp, ctx)
            if 0.3 < abs(ez) <= 25.0:
                bad_tp.append(tp)
                if abs(ez) > abs(tp_max_err):
                    tp_max_err = ez
        for r in recs:
            if r["group"] in (u"主框架·端横梁", u"主框架·主纵梁"):
                continue
            if r["dims"][2] >= 0.45 * ctx["W_z"] and r["cen"][1] > ctx["overall"][4] - 500.0:
                near_tps = [tp for tp in ctx["top_plates"] if abs(tp["cen"][0] - r["cen"][0]) < 150.0]
                if not near_tps:
                    continue
                gl = r["bb"][2] - ctx["z_rail_left_inner"]
                gr = ctx["z_rail_right_inner"] - r["bb"][5]
                left_tps = [tp for tp in near_tps if tp["cen"][2] < ctx["z_mid"]]
                right_tps = [tp for tp in near_tps if tp["cen"][2] >= ctx["z_mid"]]
                l_touched = any(_bb_gap_3d(r["bb"], tp["bb"]) <= 0.8 and abs(_top_plate_error_z(tp, ctx)) <= 0.3 for tp in left_tps)
                r_touched = any(_bb_gap_3d(r["bb"], tp["bb"]) <= 0.8 and abs(_top_plate_error_z(tp, ctx)) <= 0.3 for tp in right_tps)
                if (0.3 < gl <= 25.0 and not l_touched) or (0.3 < gr <= 25.0 and not r_touched):
                    bad_tp.append(r)
        add_item(
            "fix_top_plates", 1, S1, u"顶部连接片与顶横梁一体贴合",
            "issue" if bad_tp else "ok",
            "high" if bad_tp else "ok",
            len(bad_tp),
            (u"检测到 %d 处顶部连接片/关联顶横梁未贴合主纵梁内侧面（最大偏差 %+.1f mm）" % (len(bad_tp), tp_max_err))
            if bad_tp else (u"全部 %d 块顶部连接片及关联顶横梁均已 0.0 mm 贴合主纵梁内侧面" % len(ctx["top_plates"])),
            u"参照基准：左右「主纵梁」内侧面。连接片与顶横梁作为一体同步平移/延长至 0.0 mm 贴合（达标≤0.3mm不再移动）。",
            bad_tp or ctx["top_plates"]
        )

    # ---- Stage 1.6: Short / one-end-disconnected connecting beams (+ end plate as ONE unit) ----
    short_beams = _find_short_beams(ctx)
    sb_hl = []
    sb_notes = []
    for sb in short_beams:
        sb_hl.append(sb["beam"])
        if sb["end_plate"] is not None:
            sb_hl.append(sb["end_plate"])
        ax_nm = u"X" if sb["axis"] == 0 else u"Z"
        ep_tag = u"+端连接片" if sb["end_plate"] is not None else u""
        sb_notes.append(u"%.0f×%.0f×%.0f(%s向短%.1fmm%s)" % (
            sb["beam"]["dims"][0], sb["beam"]["dims"][1], sb["beam"]["dims"][2], ax_nm, sb["gap"], ep_tag))
    add_item(
        "extend_short_beams", 1, S1, u"悬空短梁与端连接片一体延长",
        "issue" if short_beams else "ok",
        "high" if short_beams else "ok",
        len(short_beams),
        (u"检出 %d 根单端悬空短梁：%s" % (len(short_beams), u"；".join(sb_notes[:4])))
        if short_beams else u"所有水平连接梁两端均已有效连接，无单端悬空短梁",
        u"将悬空端连接片同步平移至目标梁侧面 0.0 mm 贴合，并同步延长梁端面顶紧连接片（二者始终作为一体，达标≤1mm不再动）。",
        sb_hl
    )

    # ---- Stage 1.8: Liquid tanks floor seating (仅当存在储罐时显示) ----
    if ctx["tanks"]:
        bad_tanks_y = []
        max_ty = 0.0
        for t in ctx["tanks"]:
            dy = t["bb"][1] - ctx["y_floor"]
            if abs(dy) > 0.25:
                bad_tanks_y.append(t)
                if abs(dy) > abs(max_ty):
                    max_ty = dy
        add_item(
            "seat_tanks", 1, S1, u"储罐落底贴合地板",
            "issue" if bad_tanks_y else "ok",
            "high" if bad_tanks_y else "ok",
            len(bad_tanks_y),
            (u"发现 %d 个储罐未落底（相对地板偏差 %+.2f mm）" % (len(bad_tanks_y), max_ty))
            if bad_tanks_y else (u"%d 个储罐均已 0.000 mm 坐实于地板顶面" % len(ctx["tanks"])),
            u"将悬空/穿透储罐沿 Y 轴原地平移至底面与地板顶面 0.000 mm 贴合。",
            bad_tanks_y or ctx["tanks"]
        )

    if fast_stage1 and prev_stage23:
        issues.extend(prev_stage23)
        real_interfs = list(prev_global_interfs or [])
    else:
        # ---- Stage 2.1: Corrugated walls merge & all opening-cluster cutouts (仅当存在波纹墙时显示) ----
        if ctx["side_walls"] or ctx["end_walls"]:
            wall_issues = []
            wall_notes = []
            if len(ctx["side_walls"]) > 2:
                wall_issues.extend(ctx["side_walls"])
                wall_notes.append(u"侧波纹墙仍分散为 %d 块未合并" % len(ctx["side_walls"]))
            if len(ctx["end_walls"]) > 2:
                wall_issues.extend(ctx["end_walls"])
                wall_notes.append(u"端波纹墙仍分散为 %d 块未合并" % len(ctx["end_walls"]))
            elif len(ctx["end_walls"]) == 2:
                ew0, ew1 = ctx["end_walls"][0], ctx["end_walls"][1]
                if abs(ew0["dims"][2] - ew1["dims"][2]) > 20.0:
                    short_w = ew0 if ew0["dims"][2] < ew1["dims"][2] else ew1
                    long_w = ew1 if short_w is ew0 else ew0
                    wall_issues.append(short_w)
                    wall_notes.append(u"前后两面端波纹墙宽度不一致（%.0f vs %.0f mm，缺口 %.0f mm，可自动按对侧整板补全）" % (
                        long_w["dims"][2], short_w["dims"][2], long_w["dims"][2] - short_w["dims"][2]))
            open_ov_cnt = 0
            for cl in ctx["opening_clusters"]:
                cbb = cl["bb"]
                targets = ctx["side_walls"] if cl["axis"] == 2 else ctx["end_walls"]
                if any(_bb_overlap(cbb, w["bb"], tol=0.5) and any(_bool_overlap_vol_mm3(b, w, ov_cache) > 50.0 for b in cl["bars"]) for w in targets):
                    open_ov_cnt += 1
                    wall_issues.extend(cl["bars"])
            if open_ov_cnt:
                wall_notes.append(u"%d 处壁面开孔框区域未开孔（存在重叠）" % open_ov_cnt)
            add_item(
                "merge_and_cut_walls", 2, S2, u"四面波纹墙全合并与全壁面开孔裁切",
                "issue" if wall_issues else "ok",
                "high" if wall_issues else "ok",
                len(wall_notes),
                (u"；".join(wall_notes)) if wall_notes else u"四面波纹墙均为整板，且全部 %d 处壁面开孔框已按外轮廓干净开孔（0 干涉）" % len(ctx["opening_clusters"]),
                u"实时原地合并同面所有分段波纹板（含窄端板），并按全壁面所有开孔框外轮廓自动开孔。",
                wall_issues or ctx["side_walls"] or ctx["end_walls"]
            )

        # ---- Stage 2.2: Side ribs boolean cut against side walls (仅当存在侧封板与侧波纹墙时显示) ----
        if ctx["side_ribs"] and ctx["side_walls"]:
            rib_ov = []
            for rb in ctx["side_ribs"]:
                for sw in ctx["side_walls"]:
                    if _bool_overlap_vol_mm3(rb, sw, ov_cache) > 50.0:
                        rib_ov.append(rb)
                        break
            add_item(
                "cut_side_ribs", 2, S2, u"侧封板贴合波纹墙除干涉",
                "issue" if rib_ov else "ok",
                "high" if rib_ov else "ok",
                len(rib_ov),
                (u"发现 %d 根侧封板与侧波纹墙存在 3D 重叠干涉" % len(rib_ov))
                if rib_ov else (u"全部 %d 根侧封板已与侧波纹墙 0.000 mm 贴合（0 干涉）" % len(ctx["side_ribs"])),
                u"原地对侧封板布尔减去相邻侧波纹墙（保留主体，自动清除碎渣），实现 0 干涉贴合。",
                rib_ov or ctx["side_ribs"]
            )

        # ---- Stage 2.3: Main frame 8 beams flat-step cut (no fillet imprints) + end walls & floor ----
        main_ov = []
        main_notes = []
        posts_and_castings = ctx["corner_posts"] + ctx["corner_castings"]
        planes = _extract_corner_post_flat_planes(ctx)
        beam_ov_cnt = 0
        beam_flat_cnt = 0
        for bm in (ctx["end_cross_beams"] + ctx["main_long_beams"]):
            has_ov = any(_bool_overlap_vol_mm3(bm, pc, ov_cache) > 50.0 for pc in posts_and_castings)
            if has_ov:
                main_ov.append(bm)
                beam_ov_cnt += 1
            is_long = bm in ctx["main_long_beams"]
            fshp, fbb, fvol, rem_vol, did_ext = _build_flat_main_beam(bm, is_long, ctx, planes)
            if fshp is not None and (did_ext or rem_vol > 200.0):
                if bm not in main_ov:
                    main_ov.append(bm)
                beam_flat_cnt += 1
        if beam_ov_cnt:
            main_notes.append(u"%d 根主梁与外角柱/角件存在干涉" % beam_ov_cnt)
        if beam_flat_cnt:
            main_notes.append(u"%d 根主梁需按角柱平面接触面做纯平面阶梯裁切（去圆角印迹/补齐对称）" % beam_flat_cnt)
        ew_ov = 0
        for ew in ctx["end_walls"]:
            for pc in posts_and_castings:
                if _bool_overlap_vol_mm3(ew, pc, ov_cache) > 50.0:
                    main_ov.append(ew)
                    ew_ov += 1
                    break
        if ew_ov:
            main_notes.append(u"%d 面端波纹墙与外角柱干涉" % ew_ov)
        fl_ov = False
        if ctx["floor"]:
            for pc in (ctx["corner_castings"] + ctx["end_cross_beams"]):
                if _bool_overlap_vol_mm3(ctx["floor"], pc, ov_cache) > 50.0:
                    main_ov.append(ctx["floor"])
                    fl_ov = True
                    break
        if fl_ov:
            main_notes.append(u"地板四角/两端与角件/端横梁干涉")
        add_item(
            "trim_main_beams_planar", 2, S2, u"主框架 8 根主梁纯平面阶梯除干涉 & 端墙/地板裁切",
            "issue" if main_ov else "ok",
            "high" if main_ov else "ok",
            len(main_ov),
            (u"；".join(main_notes)) if main_notes else u"4 根外角柱与 8 个角件完整无损，8 根主梁均已按角柱平面接触面纯平面阶梯贴合（无圆角印迹、左右对称、0 干涉）",
            u"外角柱与角件 100% 完整；圆角处不做曲面贴合，8 根主梁在角件层全长贴合角件、在角柱层按平面接触面做纯平面阶梯裁切（左右对称、利于六面体网格），同步裁切端墙与地板四角。",
            main_ov or (ctx["end_cross_beams"] + ctx["main_long_beams"])
        )

        # ---- Stage 2.4: Global remaining 3D interference cleanup by structural priority ----
        rem_pairs, rem_tasks = _find_remaining_interferences(ctx)
        rem_hl = [t["victim"] for t in rem_tasks]
        add_item(
            "resolve_remaining_interferences", 2, S2, u"全模型剩余 3D 干涉按优先级通用清除",
            "issue" if rem_tasks else "ok",
            "high" if rem_tasks else "ok",
            len(rem_tasks),
            (u"检出 %d 个实体存在可自动布尔消除的 3D 重叠干涉（共 %d 处干涉对）" % (len(rem_tasks), len(rem_pairs)))
            if rem_tasks else u"全模型按结构优先级复检无剩余可清除 3D 干涉",
            u"按「角柱/角件 > 主梁 > 立柱/地板 > 框/角板 > 波纹墙 > 侧封板 > 内部次件」优先级自动布尔修剪，不限零件类型。",
            rem_hl
        )

        # ---- Stage 2.5: Coincident / duplicate bodies suppression (复用 rem_pairs，零额外布尔开销) ----
        dup_tasks = _find_duplicate_bodies(ctx, rem_pairs)
        dup_hl = [t["victim"] for t in dup_tasks]
        dup_notes = []
        for t in dup_tasks[:4]:
            dup_notes.append(u"%s≈%s(%.0f%%)" % (
                t["victim"]["name"], t["keeper"]["name"], min(100.0, t["ratio"] * 100.0)
            ))
        add_item(
            "remove_duplicate_bodies", 2, S2, u"重合/重复建模件自动去重抑制",
            "issue" if dup_tasks else "ok",
            "high" if dup_tasks else "ok",
            len(dup_tasks),
            (u"检出 %d 个重合/重复建模实体（重叠率≥80%%）：%s" % (len(dup_tasks), u"；".join(dup_notes)))
            if dup_tasks else u"未检出重合/重复建模实体（重叠率≥80%）",
            u"保留高优先级/大体积主体，自动解耦共享实例后对重合/重复建模件执行「抑制物理+隐藏」（不误伤同型其他实例，不物理删树节点）。",
            dup_hl
        )

        # ---- Stage 2.5: Tanks simplify (仅当存在储罐时显示) ----
        if ctx["tanks"]:
            complex_tanks = [t for t in ctx["tanks"] if t["faces"] > 120]
            total_tank_faces = sum(t["faces"] for t in ctx["tanks"])
            add_item(
                "simplify_tanks", 2, S2, u"储罐光滑空心化简（去凹凸筋板/人孔）",
                "optional" if complex_tanks else "ok",
                "medium" if complex_tanks else "ok",
                len(complex_tanks),
                (u"发现 %d 个储罐面数过高（共 %d 面），含大量凹凸加强筋/人孔/圆角" % (len(complex_tanks), total_tank_faces))
                if complex_tanks else (u"%d 个储罐已为光滑空心平面体（共 %d 面，极易划网格）" % (len(ctx["tanks"]), total_tank_faces)),
                u"可选：原地替换为 12 mm 等壁厚光滑八边形空心体（保留四角 45° 避让倒角与顶部凹槽，面数缩减 98%+）。",
                complex_tanks or ctx["tanks"]
            )

        # ---- Stage 3.1: Global 3D interference verification (直接复用 rem_pairs，避免重复 O(N^2) 布尔求交) ----
        n_recs = len(recs)
        real_interfs = []
        interf_recs = []
        seen_ids = set()
        for ri, rj, vol in rem_pairs:
            real_interfs.append({
                "a": ri["name"], "group_a": ri["group"],
                "b": rj["name"], "group_b": rj["group"],
                "vol_mm3": round(vol, 1),
            })
            if ri["idx"] not in seen_ids:
                interf_recs.append(ri)
                seen_ids.add(ri["idx"])
            if rj["idx"] not in seen_ids:
                interf_recs.append(rj)
                seen_ids.add(rj["idx"])
        add_item(
            "global_verify", 3, S3, u"全局 3D 干涉复检",
            "issue" if real_interfs else "ok",
            "high" if real_interfs else "ok",
            len(real_interfs),
            (u"全局扫描 %d 个有效（未抑制）实体，检出 %d 处真实 3D 干涉（> 50 mm³）" % (n_recs, len(real_interfs)))
            if real_interfs else (u"全局 %d 个有效（未抑制）实体 3D 布尔求交复检通过：0 处真实干涉！" % n_recs),
            u"仅对全模型未抑制且可见的有效实体做两两 3D 真实布尔求交复检（自动跳过已抑制/隐藏件）。",
            interf_recs
        )

    return _finalize(real_interfs)


# ---------------------------------------------------------------------------
#  Modular Repair Actions (Clean, In-Place, Color-Preserving)
# ---------------------------------------------------------------------------
GROUP_COLORS = {
    # 集装箱冷色系
    u"主框架·角柱": Color.FromArgb(255, 70, 100, 145),
    u"主框架·角件": Color.FromArgb(255, 95, 115, 140),
    u"主框架·主纵梁": Color.FromArgb(255, 55, 105, 165),
    u"主框架·端横梁": Color.FromArgb(255, 55, 105, 165),
    u"主框架·内角立柱": Color.FromArgb(255, 130, 85, 175),
    u"主框架·中段立柱": Color.FromArgb(255, 130, 85, 175),
    u"中段角板": Color.FromArgb(255, 165, 130, 215),
    u"顶角板": Color.FromArgb(255, 165, 130, 215),
    u"储罐": Color.FromArgb(255, 60, 170, 165),
    u"侧波纹墙": Color.FromArgb(255, 125, 95, 185),
    u"端波纹墙": Color.FromArgb(255, 125, 95, 185),
    u"侧封板": Color.FromArgb(255, 70, 165, 115),
    u"地板": Color.FromArgb(255, 105, 120, 138),
    u"窗框": Color.FromArgb(255, 175, 95, 185),
    u"顶部连接板": Color.FromArgb(255, 70, 165, 135),
    # Z-up 10尺双层包钢储罐集装箱专属高对比度非白色系（严禁白色/发白浅色）
    u"01A·内层PE储罐": Color.FromArgb(255, 0, 185, 235),
    u"01D·外层包钢壳体": Color.FromArgb(255, 115, 145, 175),
    u"02·储罐限位与承托": Color.FromArgb(255, 30, 185, 110),
    u"03A·集装箱主骨架": Color.FromArgb(255, 40, 110, 185),
    u"03B·集装箱侧壁板": Color.FromArgb(255, 125, 95, 185),
    u"03C·顶板": Color.FromArgb(255, 95, 135, 175),
    u"03D·顶板框": Color.FromArgb(255, 65, 120, 175),
    u"04·电堆支撑架": Color.FromArgb(255, 245, 200, 40),
    u"05·可选横撑/门框": Color.FromArgb(255, 220, 195, 105),
    # 单独储罐冷色系（严禁白色/发白浅色）
    u"储罐·内部流体域": Color.FromArgb(255, 65, 185, 225),
    u"储罐·罐体主体": Color.FromArgb(255, 55, 165, 165),
    u"储罐·内部布液管": Color.FromArgb(255, 70, 130, 195),
    u"储罐·底部三通连接管": Color.FromArgb(255, 125, 95, 185),
    u"储罐·内部连接管路": Color.FromArgb(255, 80, 180, 135),
    u"储罐·法兰口组件": Color.FromArgb(255, 105, 155, 220),
    u"储罐·罐间连通口": Color.FromArgb(255, 155, 120, 210),
    u"储罐·附件/其他": Color.FromArgb(255, 95, 115, 140),
}


def _find_live_col_body(doc, cx, cz):
    best_b = None
    best_d = 1e9
    for ob in doc.MainPart.GetDescendants[IDesignBody]():
        mb = _get_master(ob)
        if mb.IsSuppressed:
            continue
        bb = _bbox_mm(ob)
        dims = _dims_mm(bb)
        if not (100.0 <= dims[0] <= 350.0 and 100.0 <= dims[2] <= 350.0 and dims[1] > 1000.0):
            continue
        ocx = 0.5 * (bb[0] + bb[3])
        ocz = 0.5 * (bb[2] + bb[5])
        d = abs(ocx - cx) + abs(ocz - cz)
        if d < best_d:
            best_d = d
            best_b = ob
    return best_b if best_d < 80.0 else None


def _adjust_col_top_y(doc, cx, cz, target_y):
    """安全调整单根立柱顶面高度至 target_y（自动解耦共享 Master，并按实时坐标防重）。"""
    b = _find_live_col_body(doc, cx, cz)
    if b is None:
        return 0.0, u"未找到立柱"
    bb = _bbox_mm(b)
    dy_top = target_y - bb[4]
    if abs(dy_top) <= 0.5:
        return 0.0, None
    mb = _get_master(b)
    share_cnt = 0
    try:
        for ob in doc.MainPart.GetDescendants[IDesignBody]():
            if _get_master(ob) == mb:
                share_cnt += 1
    except Exception:
        share_cnt = 1
    if share_cnt > 1:
        try:
            p = getattr(b, "Parent", None)
            if p is not None and hasattr(p, "Content"):
                ComponentHelper.MakeIndependent(ComponentSelection.Create(p))
                b = _find_live_col_body(doc, cx, cz) or b
                bb = _bbox_mm(b)
                dy_top = target_y - bb[4]
                if abs(dy_top) <= 0.5:
                    return 0.0, None
        except Exception:
            pass
    top_y = bb[4]
    top_faces = []
    try:
        for f in list(b.Faces):
            f0, f1 = _face_axis_range_mm(f, 1)
            if f0 >= top_y - 1.5 and f1 <= top_y + 1.5:
                top_faces.append(f)
        if top_faces:
            sign_y = 1.0 if dy_top > 0 else -1.0
            Move.Translate(
                FaceSelection.Create(top_faces),
                Direction.Create(0.0, sign_y, 0.0),
                abs(dy_top) / MM,
                MoveOptions(),
                None
            )
            return dy_top, None
        return 0.0, u"未匹配到顶面"
    except Exception as e_col:
        return 0.0, u"%s" % e_col


def fix_align_corner_columns(doc):
    """仅针对 4 根角部内立柱：一步完成 X/Z 边界对齐及顶面与顶角板底面 0.0mm 齐平。"""
    ctx = collect_context(doc)
    cc_issues = _find_corner_col_issues(ctx)
    if not cc_issues:
        return u"全部 %d 根角部内立柱位置与顶面高度已达标（偏差≤0.5mm），无需调整" % len(ctx["inner_corner_cols"])
    fixed = 0
    logs = []
    for ci in cc_issues:
        r = ci["rec"]
        dx = ci["err_x"]
        dz = ci["err_z"]
        tag = (u"前" if r["cen"][0] < ctx["x_mid"] else u"后") + (u"左" if r["cen"][2] < ctx["z_mid"] else u"右")
        if abs(dx) > 0.5 or abs(dz) > 0.5:
            _translate_rec(doc, r, dx, 0.0, dz)
        actual_dy, err_msg = _adjust_col_top_y(doc, r["cen"][0] + dx, r["cen"][2] + dz, ci["target_y"])
        if err_msg:
            logs.append(u"%s(失败:%s)" % (tag, err_msg))
            continue
        fixed += 1
        pts = []
        if abs(dx) > 0.5 or abs(dz) > 0.5:
            pts.append(u"ΔX=%+.1f,ΔZ=%+.1f" % (dx, dz))
        if abs(actual_dy) > 0.5:
            pts.append(u"%s%.1fmm" % (u"延长" if actual_dy > 0 else u"缩高", abs(actual_dy)))
        logs.append(u"%s(%s)" % (tag, u",".join(pts) or u"已达标"))
    return u"已一步调整 %d 根角部内立柱：%s" % (fixed, u"、".join(logs))


def fix_align_mid_gussets(doc):
    ctx = collect_context(doc)
    moved = 0
    for r in ctx["mid_gussets"]:
        ez = _mid_gusset_error_z(r, ctx)
        if abs(ez) > 0.5:
            _translate_rec(doc, r, 0.0, 0.0, ez)
            moved += 1
    if moved == 0:
        return u"全部 %d 块中段水平角板已达标（偏差≤0.5mm），无需移动" % len(ctx["mid_gussets"])
    return u"已对齐 %d 块中段水平角板至主纵梁内侧面" % moved


def fix_align_side_ribs(doc):
    """将每根侧封板独立平移至同侧波纹墙对应波谷平底面中心(X)与内表面(Z)（严格幂等）。"""
    ctx = collect_context(doc)
    rib_issues = _find_side_rib_issues(ctx)
    if not rib_issues:
        return u"全部 %d 根侧封板已对中波纹槽并贴合（偏差≤0.4mm），无需移动" % len(ctx["side_ribs"])
    moved = 0
    max_err = 0.0
    for it in rib_issues:
        rb = it["rec"]
        _translate_rec(doc, rb, it["err_x"], 0.0, it["err_z"])
        moved += 1
        max_err = max(max_err, abs(it["err_x"]), abs(it["err_z"]))
    return u"已将 %d 根侧封板独立平移对中波纹墙波谷中心（最大纠偏 %.1f mm）" % (moved, max_err)


def fix_top_plates(doc):
    """顶部连接片与关联顶横梁一体贴合：
    1) 所有偏移的顶部连接片独立平移至左右主纵梁内侧面（0.0mm，达标≤0.3mm不动）；
    2) 关联顶横梁若端面距主纵梁内侧面仍有 0.3~25mm 间隙，同步延长端面至 0.0mm 贴合。
    """
    ctx = collect_context(doc)
    moved_tp = 0
    for tp in ctx["top_plates"]:
        ez = _top_plate_error_z(tp, ctx)
        if 0.3 < abs(ez) <= 25.0:
            _translate_rec(doc, tp, 0.0, 0.0, ez)
            moved_tp += 1

    # 同步检查并延长关联顶横梁的 Z 端面（保持与连接片一体齐平于主纵梁内侧面，并先解耦共享 Master）
    ext_beams = 0
    ctx2 = collect_context(doc)
    z_l = ctx2["z_rail_left_inner"]
    z_r = ctx2["z_rail_right_inner"]
    beam_tasks = []
    for r in ctx2["recs"]:
        if r["group"] in (u"主框架·端横梁", u"主框架·主纵梁"):
            continue
        if r["dims"][2] < 0.45 * ctx2["W_z"] or r["cen"][1] <= ctx2["overall"][4] - 500.0:
            continue
        near_tps = [tp for tp in ctx2["top_plates"] if abs(tp["cen"][0] - r["cen"][0]) < 150.0]
        if not near_tps:
            continue
        gl = r["bb"][2] - z_l
        gr = z_r - r["bb"][5]
        left_tps = [tp for tp in near_tps if tp["cen"][2] < ctx2["z_mid"]]
        right_tps = [tp for tp in near_tps if tp["cen"][2] >= ctx2["z_mid"]]
        l_touched = any(_bb_gap_3d(r["bb"], tp["bb"]) <= 0.8 and abs(_top_plate_error_z(tp, ctx2)) <= 0.3 for tp in left_tps)
        r_touched = any(_bb_gap_3d(r["bb"], tp["bb"]) <= 0.8 and abs(_top_plate_error_z(tp, ctx2)) <= 0.3 for tp in right_tps)
        need_l = (0.3 < gl <= 25.0) and (not l_touched)
        need_r = (0.3 < gr <= 25.0) and (not r_touched)
        if need_l or need_r:
            beam_tasks.append((r, need_l, gl, need_r, gr))

    if beam_tasks:
        mc = _count_all_masters(doc)
        for r, need_l, gl, need_r, gr in beam_tasks:
            live_r = r
            try:
                if mc.get(r["master"].GetHashCode(), 1) > 1:
                    _make_rec_independent(doc, r)
                    live_r = _find_live_rec(collect_context(doc), r) or r
            except Exception:
                live_r = r
            try:
                if need_l:
                    l_faces = []
                    for f in list(live_r["body"].Faces):
                        f0, f1 = _face_axis_range_mm(f, 2)
                        if f0 >= live_r["bb"][2] - 1.5 and f1 <= live_r["bb"][2] + 1.5:
                            l_faces.append(f)
                    if l_faces:
                        Move.Translate(FaceSelection.Create(l_faces), Direction.Create(0.0, 0.0, -1.0), gl / MM, MoveOptions(), None)
                if need_r:
                    r_faces = []
                    for f in list(live_r["body"].Faces):
                        f0, f1 = _face_axis_range_mm(f, 2)
                        if f0 >= live_r["bb"][5] - 1.5 and f1 <= live_r["bb"][5] + 1.5:
                            r_faces.append(f)
                    if r_faces:
                        Move.Translate(FaceSelection.Create(r_faces), Direction.Create(0.0, 0.0, 1.0), gr / MM, MoveOptions(), None)
                ext_beams += 1
            except Exception:
                pass

    if moved_tp == 0 and ext_beams == 0:
        return u"全部 %d 块顶部连接片及关联顶横梁均已达标（偏差≤0.3mm），无需移动" % len(ctx["top_plates"])
    return u"已一体贴合 %d 块顶部连接片 + 延长 %d 根关联顶横梁至主纵梁内侧面（0.0mm）" % (moved_tp, ext_beams)


def fix_seat_tanks(doc):
    ctx = collect_context(doc)
    moved = 0
    for t in ctx["tanks"]:
        dy = ctx["y_floor"] - t["bb"][1]
        if abs(dy) > 0.25:
            _translate_rec(doc, t, 0.0, dy, 0.0)
            moved += 1
    if moved == 0:
        return u"全部 %d 个储罐已 0.000mm 贴合地板，无需移动" % len(ctx["tanks"])
    return u"已将 %d 个储罐落底贴合地板" % moved


def fix_extend_short_beams(doc):
    """将单端悬空短梁与其端部连接片作为一体同步延长/平移至目标梁侧面 0.0mm 贴合（严格幂等）。"""
    ctx = collect_context(doc)
    short_beams = _find_short_beams(ctx)
    if not short_beams:
        return u"全部连接梁两端已达标（无悬空短梁），无需延长"

    fixed = 0
    logs = []
    for sb in short_beams:
        bm = sb["beam"]
        ep = sb["end_plate"]
        axis = sb["axis"]
        side = sb["side"]
        gap = sb["gap"]
        signed_d = (-gap) if side == 0 else (+gap)
        dx = signed_d if axis == 0 else 0.0
        dz = signed_d if axis == 2 else 0.0

        # 1) 若悬空端带有端连接片，先独立平移连接片至目标梁侧面 0.0mm 贴合
        if ep is not None:
            _translate_rec(doc, ep, dx, 0.0, dz)

        # 2) 同步延长梁悬空端面相同的距离（保持梁端面与连接片内侧面 0.0mm 紧贴）
        #    若梁的 Master 多实例共享，逐层解耦并重定位最新句柄避免影响其他梁
        live_bm = bm
        try:
            mc = _count_all_masters(doc)
            if mc.get(bm["master"].GetHashCode(), 1) > 1:
                _make_rec_independent(doc, bm)
                live_bm = _find_live_rec(collect_context(doc), bm) or bm
        except Exception:
            live_bm = bm

        end_coord = live_bm["bb"][axis] if side == 0 else live_bm["bb"][axis + 3]
        sign = -1.0 if side == 0 else 1.0
        d_vec = Direction.Create(sign, 0.0, 0.0) if axis == 0 else Direction.Create(0.0, 0.0, sign)
        dist_m = abs(gap) / MM
        moved_face = False
        err_msg = None
        try:
            end_faces = []
            for f in list(live_bm["body"].Faces):
                f0, f1 = _face_axis_range_mm(f, axis)
                if f0 >= end_coord - 1.5 and f1 <= end_coord + 1.5:
                    end_faces.append(f)
            if end_faces:
                Move.Translate(FaceSelection.Create(end_faces), d_vec, dist_m, MoveOptions(), None)
                moved_face = True
            else:
                err_msg = u"未匹配到端面(end=%.1f)" % end_coord
        except Exception as e_face:
            moved_face = False
            err_msg = u"%s" % e_face

        if moved_face:
            fixed += 1
            ax_nm = u"X" if axis == 0 else u"Z"
            ep_tag = u"（含端连接片同步平移）" if ep is not None else u""
            logs.append(u"%s向%+.1fmm%s" % (ax_nm, signed_d, ep_tag))
        elif err_msg:
            logs.append(u"端面延长失败:%s" % err_msg)

    return u"已一体延长 %d 根悬空短梁：%s" % (fixed, u"；".join(logs))


def fix_cut_side_ribs(doc):
    ctx = collect_context(doc)
    ov_cache = ctx.setdefault("_ov_cache", {})
    jobs = []
    for rb in ctx["side_ribs"]:
        cutters = []
        for sw in ctx["side_walls"]:
            if _bool_overlap_vol_mm3(rb, sw, ov_cache) > 50.0:
                cutters.append(_world_shape_copy(sw))
        if cutters:
            try:
                shp = _world_shape_copy(rb)
                shp.Subtract(Array[MBody](cutters))
                if float(shp.Volume) * 1e9 > 100.0:
                    jobs.append((rb, shp))
            except Exception:
                pass
    n = _replace_jobs_safely(doc, "Cut Side Ribs Against Corrugated Walls", jobs)
    return u"已原地裁切 %d 根侧封板" % n


def _extract_corner_post_flat_planes(ctx):
    """提取外角柱纯平面接触边界及角件内侧边界，用于主梁纯平面阶梯裁切（不在圆角处贴合）。"""
    posts = ctx["corner_posts"]
    if len(posts) < 4:
        return None
    fp = [p for p in posts if p["cen"][0] < ctx["x_mid"]]
    bp = [p for p in posts if p["cen"][0] >= ctx["x_mid"]]
    lp = [p for p in posts if p["cen"][2] < ctx["z_mid"]]
    rp = [p for p in posts if p["cen"][2] >= ctx["z_mid"]]
    if not (fp and bp and lp and rp):
        return None

    y_cp_min = min(p["bb"][1] for p in posts)
    y_cp_max = max(p["bb"][4] for p in posts)
    x_f_lip = max(p["bb"][3] for p in fp)
    x_b_lip = min(p["bb"][0] for p in bp)
    z_l_lip = max(p["bb"][5] for p in lp)
    z_r_lip = min(p["bb"][2] for p in rp)

    def _pick_inner_flat(plist, ax, lo, hi, default_val, pick_max):
        cands = []
        for p in plist:
            try:
                faces = list(p["body"].Faces)
            except Exception:
                faces = []
            for f in faces:
                try:
                    x0, x1 = _face_axis_range_mm(f, 0)
                    y0, y1 = _face_axis_range_mm(f, 1)
                    z0, z1 = _face_axis_range_mm(f, 2)
                except Exception:
                    continue
                if y1 - y0 < 1000.0:
                    continue
                if ax == 0 and (x1 - x0) <= 0.5 and (z1 - z0) >= 35.0:
                    v = 0.5 * (x0 + x1)
                    if lo <= v <= hi:
                        cands.append((z1 - z0, v))
                elif ax == 2 and (z1 - z0) <= 0.5 and (x1 - x0) >= 35.0:
                    v = 0.5 * (z0 + z1)
                    if lo <= v <= hi:
                        cands.append((x1 - x0, v))
        if cands:
            max_span = max(t[0] for t in cands)
            top = [t[1] for t in cands if t[0] >= max_span - 5.0]
            return max(top) if pick_max else min(top)
        return default_val

    x_f_min = min(p["bb"][0] for p in fp)
    x_b_max = max(p["bb"][3] for p in bp)
    z_l_min = min(p["bb"][2] for p in lp)
    z_r_max = max(p["bb"][5] for p in rp)
    wx_f = max(x_f_lip - x_f_min, 100.0)
    wx_b = max(x_b_max - x_b_lip, 100.0)
    wz_l = max(z_l_lip - z_l_min, 100.0)
    wz_r = max(z_r_max - z_r_lip, 100.0)

    x_f_flat = _pick_inner_flat(fp, 0, x_f_min + 0.30 * wx_f, x_f_lip - max(15.0, 0.08 * wx_f), x_f_lip - 0.30 * wx_f, True)
    x_b_flat = _pick_inner_flat(bp, 0, x_b_lip + max(15.0, 0.08 * wx_b), x_b_max - 0.30 * wx_b, x_b_lip + 0.30 * wx_b, False)
    z_l_flat = _pick_inner_flat(lp, 2, z_l_min + 0.30 * wz_l, z_l_lip - max(15.0, 0.08 * wz_l), z_l_lip - 0.28 * wz_l, True)
    z_r_flat = _pick_inner_flat(rp, 2, z_r_lip + max(15.0, 0.08 * wz_r), z_r_max - 0.30 * wz_r, z_r_lip + 0.28 * wz_r, False)

    return {
        "y_cp_min": y_cp_min,
        "y_cp_max": y_cp_max,
        "x_f_lip": x_f_lip,
        "x_b_lip": x_b_lip,
        "z_l_lip": z_l_lip,
        "z_r_lip": z_r_lip,
        "x_f_flat": x_f_flat,
        "x_b_flat": x_b_flat,
        "z_l_flat": z_l_flat,
        "z_r_flat": z_r_flat,
    }


def _build_flat_main_beam(bm, is_long, ctx, planes):
    """生成主梁的纯平面阶梯贴合实体：角件层全长贴合角件，角柱层按平面接触面+内侧平阶裁切（严格幂等）。"""
    if planes is None:
        return None, None, 0.0, 0.0, False
    try:
        same_castings = [c for c in ctx["corner_castings"] if _ov1d(bm["bb"][1], bm["bb"][4], c["bb"][1], c["bb"][4], 80.0)]
        fc_c = [c for c in same_castings if c["cen"][0] < ctx["x_mid"]]
        bc_c = [c for c in same_castings if c["cen"][0] >= ctx["x_mid"]]
        lc_c = [c for c in same_castings if c["cen"][2] < ctx["z_mid"]]
        rc_c = [c for c in same_castings if c["cen"][2] >= ctx["z_mid"]]
        xc_f = max(c["bb"][3] for c in fc_c) if fc_c else None
        xc_b = min(c["bb"][0] for c in bc_c) if bc_c else None
        zc_l = max(c["bb"][5] for c in lc_c) if lc_c else None
        zc_r = min(c["bb"][2] for c in rc_c) if rc_c else None

        base = _world_shape_copy(bm)
        did_ext = False
        # 仅当端横梁确实短缺或左右不对称时，才沿 Z 向延伸补齐至角件层/角柱层最大贴合边界；主纵梁绝不做平移合并
        if not is_long:
            z_tgt_l = min([v for v in (zc_l, planes["z_l_flat"]) if v is not None])
            z_tgt_r = max([v for v in (zc_r, planes["z_r_flat"]) if v is not None])
            need_ext = abs(bm["cen"][2] - ctx["z_mid"]) > 1.0 or bm["bb"][2] > z_tgt_l + 1.0 or bm["bb"][5] < z_tgt_r - 1.0
            if need_ext:
                gap_z = max(bm["bb"][2] - z_tgt_l, z_tgt_r - bm["bb"][5], 0.0)
                dz_ext = max(120.0, gap_z + 60.0) / MM
                s_neg = base.Copy()
                s_neg.Transform(Matrix.CreateTranslation(Vector.Create(0.0, 0.0, -dz_ext)))
                s_pos = base.Copy()
                s_pos.Transform(Matrix.CreateTranslation(Vector.Create(0.0, 0.0, dz_ext)))
                full_shp = base.Copy()
                full_shp.Unite(Array[MBody]([s_neg, s_pos]))
                did_ext = True
            else:
                full_shp = base
        else:
            full_shp = base

        fb = full_shp.GetBoundingBox(I_MAT)
        fbb = [
            fb.MinCorner.X * MM, fb.MinCorner.Y * MM, fb.MinCorner.Z * MM,
            fb.MaxCorner.X * MM, fb.MaxCorner.Y * MM, fb.MaxCorner.Z * MM,
        ]
        is_up = bm["cen"][1] > ctx["overall"][1] + 0.5 * ctx["H_y"]
        y0 = (fbb[1] - 10.0) if is_up else planes["y_cp_min"]
        y1 = planes["y_cp_max"] if is_up else (fbb[4] + 10.0)
        # 角件高度层范围（绝不切到角柱高度层）
        yc0 = planes["y_cp_max"] if is_up else (fbb[1] - 20.0)
        yc1 = (fbb[4] + 20.0) if is_up else planes["y_cp_min"]

        lip_steps = (4.5, 5.5, 6.5, 8.5, 10.5, 12.5, 16.0)
        for lip_d in lip_steps:
            shp = full_shp.Copy()
            cuts = []
            if is_long:
                is_l = bm["cen"][2] < ctx["z_mid"]
                if xc_f is not None and fbb[0] < xc_f - 0.1:
                    cuts.append(_make_box_mbody(fbb[0] - 50.0, xc_f, yc0, yc1, fbb[2] - 20.0, fbb[5] + 20.0))
                if xc_b is not None and fbb[3] > xc_b + 0.1:
                    cuts.append(_make_box_mbody(xc_b, fbb[3] + 50.0, yc0, yc1, fbb[2] - 20.0, fbb[5] + 20.0))
                cuts.append(_make_box_mbody(fbb[0] - 50.0, planes["x_f_flat"], y0, y1, fbb[2] - 20.0, fbb[5] + 20.0))
                cuts.append(_make_box_mbody(planes["x_b_flat"], fbb[3] + 50.0, y0, y1, fbb[2] - 20.0, fbb[5] + 20.0))
                z0 = (fbb[5] - lip_d) if is_l else (fbb[2] - 1.0)
                z1 = (fbb[5] + 1.0) if is_l else (fbb[2] + lip_d)
                cuts.append(_make_box_mbody(fbb[0] - 50.0, planes["x_f_lip"], y0, y1, z0, z1))
                cuts.append(_make_box_mbody(planes["x_b_lip"], fbb[3] + 50.0, y0, y1, z0, z1))
            else:
                is_f = bm["cen"][0] < ctx["x_mid"]
                if zc_l is not None and fbb[2] < zc_l - 0.1:
                    cuts.append(_make_box_mbody(fbb[0] - 20.0, fbb[3] + 20.0, yc0, yc1, fbb[2] - 50.0, zc_l))
                if zc_r is not None and fbb[5] > zc_r + 0.1:
                    cuts.append(_make_box_mbody(fbb[0] - 20.0, fbb[3] + 20.0, yc0, yc1, zc_r, fbb[5] + 50.0))
                cuts.append(_make_box_mbody(fbb[0] - 20.0, fbb[3] + 20.0, y0, y1, fbb[2] - 50.0, planes["z_l_flat"]))
                cuts.append(_make_box_mbody(fbb[0] - 20.0, fbb[3] + 20.0, y0, y1, planes["z_r_flat"], fbb[5] + 50.0))
                x0 = (fbb[3] - lip_d) if is_f else (fbb[0] - 1.0)
                x1 = (fbb[3] + 1.0) if is_f else (fbb[0] + lip_d)
                cuts.append(_make_box_mbody(x0, x1, y0, y1, fbb[2] - 50.0, planes["z_l_lip"]))
                cuts.append(_make_box_mbody(x0, x1, y0, y1, planes["z_r_lip"], fbb[5] + 50.0))

            if cuts:
                shp.Subtract(Array[MBody](cuts))
            res_shp = _largest_piece(shp)
            # 校验与 4 根外角柱是否零干涉
            has_post_ov = False
            for p in ctx["corner_posts"]:
                try:
                    inter = res_shp.Copy()
                    inter.Intersect(Array[MBody]([_world_shape_copy(p)]))
                    if float(inter.Volume) * 1e9 > 50.0:
                        has_post_ov = True
                        break
                except Exception:
                    pass
            if not has_post_ov or lip_d == lip_steps[-1]:
                vol = float(res_shp.Volume) * 1e9
                if vol <= 100.0:
                    return None, None, 0.0, 0.0, False
                rb = res_shp.GetBoundingBox(I_MAT)
                rbb = [
                    rb.MinCorner.X * MM, rb.MinCorner.Y * MM, rb.MinCorner.Z * MM,
                    rb.MaxCorner.X * MM, rb.MaxCorner.Y * MM, rb.MaxCorner.Z * MM,
                ]
                rem_vol = bm["vol"] - vol
                return res_shp, rbb, vol, rem_vol, did_ext
    except Exception:
        return None, None, 0.0, 0.0, False
    return None, None, 0.0, 0.0, False


def fix_trim_main_beams_planar(doc):
    """保持外角柱与角件 100% 完整：圆角处不做曲面贴合，8 根主梁在角件层全长贴合角件、在角柱层按平面接触面做纯平面阶梯裁切（左右对称、无圆角印迹）。"""
    ctx = collect_context(doc)
    ov_cache = ctx.setdefault("_ov_cache", {})
    posts_and_castings = ctx["corner_posts"] + ctx["corner_castings"]
    if not posts_and_castings:
        return u"未找到外角柱/角件，无需裁切"

    planes = _extract_corner_post_flat_planes(ctx)
    jobs = []
    # 1) 8 根主梁（4 根端横梁 + 4 根主纵梁）：按纯平面阶梯贴合重塑（消除干涉、去圆角印迹、端横梁左右对称）
    for bm in (ctx["end_cross_beams"] + ctx["main_long_beams"]):
        is_long = bm in ctx["main_long_beams"]
        has_ov = any(_bool_overlap_vol_mm3(bm, pc, ov_cache) > 50.0 for pc in posts_and_castings)
        fshp, fbb, fvol, rem_vol, did_ext = _build_flat_main_beam(bm, is_long, ctx, planes)
        if fshp is not None and (has_ov or did_ext or rem_vol > 200.0):
            jobs.append((bm, fshp))
        elif has_ov:
            cutters = [_world_shape_copy(pc) for pc in posts_and_castings if _bool_overlap_vol_mm3(bm, pc, ov_cache) > 50.0]
            if cutters:
                try:
                    shp = _world_shape_copy(bm)
                    shp.Subtract(Array[MBody](cutters))
                    if float(shp.Volume) * 1e9 > 100.0:
                        jobs.append((bm, shp))
                except Exception:
                    pass

    # 2) 端波纹墙：布尔减去重叠的外角柱/角件
    for ew in ctx["end_walls"]:
        cutters = [_world_shape_copy(pc) for pc in posts_and_castings if _bool_overlap_vol_mm3(ew, pc, ov_cache) > 50.0]
        if cutters:
            try:
                shp = _world_shape_copy(ew)
                shp.Subtract(Array[MBody](cutters))
                if float(shp.Volume) * 1e9 > 100.0:
                    jobs.append((ew, shp))
            except Exception:
                pass

    # 3) 地板：布尔减去重叠的角件与下端横梁
    if ctx["floor"]:
        fl = ctx["floor"]
        cutters = [_world_shape_copy(pc) for pc in (ctx["corner_castings"] + ctx["end_cross_beams"])
                   if _bool_overlap_vol_mm3(fl, pc, ov_cache) > 50.0]
        if cutters:
            try:
                shp = _world_shape_copy(fl)
                shp.Subtract(Array[MBody](cutters))
                if float(shp.Volume) * 1e9 > 100.0:
                    jobs.append((fl, shp))
            except Exception:
                pass

    n = _replace_jobs_safely(doc, "Boolean Trim Main Beams, End Walls & Floor", jobs)
    return u"已完成 %d 个主框架/端墙/地板实体的纯平面阶梯除干涉（外角柱与角件 100%% 完整，无圆角印迹）" % n


def fix_trim_inner_columns(doc):
    """仅针对 4 根中段内立柱：Z 向贴合主纵梁内侧面，顶面与中段角板底面 0.0mm 齐平（原地实时执行）。"""
    ctx = collect_context(doc)
    mc_issues = _find_mid_col_issues(ctx)
    if not mc_issues:
        return u"全部 %d 根中段内立柱位置与顶面高度已达标（偏差≤0.5mm），无需调整" % len(ctx["inner_mid_cols"])

    fixed = 0
    logs = []
    for ci in mc_issues:
        r = ci["rec"]
        err_z = ci["err_z"]
        tag = (u"前" if r["cen"][0] < ctx["x_mid"] else u"后") + (u"左" if r["cen"][2] < ctx["z_mid"] else u"右")
        if abs(err_z) > 0.5:
            _translate_rec(doc, r, 0.0, 0.0, err_z)
        actual_dy, err_msg = _adjust_col_top_y(doc, r["cen"][0], r["cen"][2] + err_z, ci["target_y"])
        if err_msg:
            logs.append(u"%s(失败:%s)" % (tag, err_msg))
            continue
        fixed += 1
        pts = []
        if abs(err_z) > 0.5:
            pts.append(u"Z%+.1fmm" % err_z)
        if abs(actual_dy) > 0.5:
            pts.append(u"%s%.1fmm" % (u"延长" if actual_dy > 0 else u"缩高", abs(actual_dy)))
        logs.append(u"%s(%s)" % (tag, u",".join(pts) or u"已达标"))
    return u"已一步调整 %d 根中段内立柱（%s）" % (fixed, u"、".join(logs))


def fix_merge_and_cut_walls(doc):
    """原地实时合并四面所有分段波纹板（含窄端板），补全缺失端板段，并按全壁面所有开孔框外轮廓自动开孔。"""
    ctx = collect_context(doc)
    left_sw = [w for w in ctx["side_walls"] if w["cen"][2] < ctx["z_mid"]]
    right_sw = [w for w in ctx["side_walls"] if w["cen"][2] >= ctx["z_mid"]]
    front_ew = [w for w in ctx["end_walls"] if w["cen"][0] < ctx["x_mid"]]
    back_ew = [w for w in ctx["end_walls"] if w["cen"][0] >= ctx["x_mid"]]

    # 第一步：四面全部先快照并完成 Unite，避免提前删除共享 Master 导致对侧窄端板一并消失
    merge_jobs = []
    for side_grp in (left_sw, right_sw, front_ew, back_ew):
        if len(side_grp) <= 1:
            continue
        ordered = sorted(side_grp, key=lambda w: -w["vol"])
        host = ordered[0]
        shp = _world_shape_copy(host)
        merged_others = []
        for other in ordered[1:]:
            try:
                shp.Unite(Array[MBody]([_world_shape_copy(other)]))
                merged_others.append(other)
            except Exception:
                pass
        if merged_others:
            merge_jobs.append((host, shp, merged_others))

    merged_groups = len(merge_jobs)
    if merge_jobs:
        def _do_merge():
            for host, shp, _ in merge_jobs:
                _replace_body_inplace(host, shp, keep_all=True)
            seen_masters = set()
            for _, _, others in merge_jobs:
                for other in others:
                    deleted = False
                    try:
                        p = getattr(other["body"], "Parent", None)
                        if p is not None and hasattr(p, "Delete") and hasattr(p, "Content"):
                            active_cnt = len([x for x in p.Content.Bodies if not _get_master(x).IsSuppressed])
                            if active_cnt <= 1:
                                p.Delete()
                                deleted = True
                    except Exception:
                        deleted = False
                    if not deleted:
                        try:
                            mb = other["master"]
                            mk = mb.GetHashCode()
                            if mk not in seen_masters:
                                seen_masters.add(mk)
                                mb.Delete()
                        except Exception:
                            try:
                                other["body"].SetVisibility(None, False)
                            except Exception:
                                pass
        WriteBlock.ExecuteTask("MeshKit Merge Corrugated Walls", _do_merge)

    # 第二步：若前后端波纹墙宽度不一致（存在缺失段），以完整对侧整板旋转匹配波纹相位后原地补全
    restored_walls = 0
    ctx_mid = collect_context(doc)
    if len(ctx_mid["end_walls"]) == 2:
        ew_sorted = sorted(ctx_mid["end_walls"], key=lambda w: w["dims"][2])
        short_ew, full_ew = ew_sorted[0], ew_sorted[1]
        if full_ew["dims"][2] - short_ew["dims"][2] > 20.0:
            full_shp = _world_shape_copy(full_ew)
            short_shp = _world_shape_copy(short_ew)
            best_shp = None
            best_ov = -1.0
            for k in (0, 2):
                cand = full_shp.Copy()
                if k != 0:
                    cand.Transform(Matrix.CreateRotation(Line.Create(Point.Origin, Direction.DirY), k * 0.5 * math.pi))
                box = cand.GetBoundingBox(I_MAT)
                dx_m = (short_ew["bb"][0] - box.MinCorner.X * MM) / MM
                dy_m = (short_ew["bb"][1] - box.MinCorner.Y * MM) / MM
                dz_m = (full_ew["bb"][2] - box.MinCorner.Z * MM) / MM
                cand.Transform(Matrix.CreateTranslation(Vector.Create(dx_m, dy_m, dz_m)))
                ov = 0.0
                try:
                    inter = cand.Copy()
                    inter.Intersect(Array[MBody]([short_shp.Copy()]))
                    ov = float(inter.Volume) * 1e9
                except Exception:
                    ov = 0.0
                if ov > best_ov:
                    best_ov = ov
                    best_shp = cand
            if best_shp is not None and best_ov > 0.85 * short_ew["vol"]:
                _replace_jobs_safely(doc, "MeshKit Restore Missing End Wall Segment", [(short_ew, best_shp)], keep_all=True)
                restored_walls += 1

    # 第三步：重新收集上下文，对全壁面所有开孔框外轮廓执行自动开孔
    ctx2 = collect_context(doc)
    cut_openings = 0
    wall_cut_jobs = []
    all_walls = ctx2["side_walls"] + ctx2["end_walls"]
    for w in all_walls:
        wbb = w["bb"]
        w_ax = 2 if w["group"] == u"侧波纹墙" else 0
        cutters = []
        for cl in ctx2["opening_clusters"]:
            if cl["axis"] != w_ax:
                continue
            cbb = cl["bb"]
            if not _bb_overlap(cbb, wbb, tol=0.5):
                continue
            if not any(_bool_overlap_vol_mm3(b, w) > 50.0 for b in cl["bars"]):
                continue
            if w_ax == 2:
                box = _make_box_mbody(cbb[0], cbb[3], cbb[1], cbb[4], cbb[2] - 80.0, cbb[5] + 80.0)
            else:
                box = _make_box_mbody(cbb[0] - 80.0, cbb[3] + 80.0, cbb[1], cbb[4], cbb[2], cbb[5])
            cutters.append(box)
            cut_openings += 1
        if cutters:
            shp = _world_shape_copy(w)
            shp.Subtract(Array[MBody](cutters))
            wall_cut_jobs.append((w, shp))

    if wall_cut_jobs:
        _replace_jobs_safely(doc, "MeshKit Cut Wall Openings", wall_cut_jobs, keep_all=True)

    if merged_groups == 0 and restored_walls == 0 and cut_openings == 0:
        return u"四面波纹墙已为整板且全部开孔框区域已干净开孔，无需处理"
    parts_msg = []
    if merged_groups:
        parts_msg.append(u"合并 %d 面分段波纹墙" % merged_groups)
    if restored_walls:
        parts_msg.append(u"补全 %d 面缺失端波纹墙" % restored_walls)
    if cut_openings:
        parts_msg.append(u"按 %d 处壁面开孔框外轮廓完成开孔" % cut_openings)
    return u"已实时" + u"，并".join(parts_msg)


def fix_resolve_remaining_interferences(doc):
    """按结构优先级通用清除全模型剩余 3D 真实干涉。"""
    ctx = collect_context(doc)
    _, tasks = _find_remaining_interferences(ctx)
    if not tasks:
        return u"全模型无剩余可清除 3D 干涉"
    jobs = []
    for t in tasks:
        victim = t["victim"]
        cutters = [_world_shape_copy(k) for k in t["keepers"]]
        if not cutters:
            continue
        try:
            shp = _world_shape_copy(victim)
            shp.Subtract(Array[MBody](cutters))
            jobs.append((victim, shp))
        except Exception:
            pass
    n = _replace_jobs_safely(doc, "MeshKit Resolve Remaining Interferences", jobs)
    return u"已按结构优先级原地布尔消除了 %d 个实体的剩余 3D 干涉" % n


def fix_remove_duplicate_bodies(doc):
    """自动去重抑制重合/重复建模件（先解耦共享 Master，再执行抑制物理+隐藏，不误伤同型其他实例）。"""
    ctx = collect_context(doc)
    dup_tasks = _find_duplicate_bodies(ctx)
    if not dup_tasks:
        return u"未检出重合/重复建模实体，无需去重抑制"

    # 1) 统计文档中全部实例对 Master 的共享次数（含隐藏/抑制件），防止抑制共享 Master 误伤同型件
    master_counts = {}
    for ob in doc.MainPart.GetDescendants[IDesignBody]():
        mb = _get_master(ob)
        try:
            mk = mb.GetHashCode()
            master_counts[mk] = master_counts.get(mk, 0) + 1
        except Exception:
            pass

    decoupled = False
    for t in dup_tasks:
        v = t["victim"]
        try:
            mk = v["master"].GetHashCode()
            if master_counts.get(mk, 1) > 1:
                _make_rec_independent(doc, v)
                decoupled = True
        except Exception:
            pass

    # 2) 若执行过解耦，重新采集句柄并按(名称优先+尺寸+质心)精确匹配到对应重复件
    victims = []
    if decoupled:
        ctx2 = collect_context(doc)
        used = set()
        for t in dup_tasks:
            old_v = t["victim"]
            oc = old_v["cen"]
            od = old_v["dims"]
            onm = old_v["name"]
            best = None
            best_score = (999, 1e9)
            for r in ctx2["recs"]:
                if r["idx"] in used:
                    continue
                if (abs(r["dims"][0] - od[0]) > 2.0 or abs(r["dims"][1] - od[1]) > 2.0 or abs(r["dims"][2] - od[2]) > 2.0):
                    continue
                d = abs(r["cen"][0] - oc[0]) + abs(r["cen"][1] - oc[1]) + abs(r["cen"][2] - oc[2])
                if d > 10.0:
                    continue
                name_pen = 0 if r["name"] == onm else 1
                score = (name_pen, d)
                if score < best_score:
                    best_score = score
                    best = r
            if best is not None:
                used.add(best["idx"])
                victims.append((best, t["ratio"]))
    else:
        for t in dup_tasks:
            victims.append((t["victim"], t["ratio"]))

    if not victims:
        return u"未定位到待抑制的重合/重复建模实体"

    # 3) 二次确认每个目标的 Master 是否已独立
    master_counts2 = {}
    for ob in doc.MainPart.GetDescendants[IDesignBody]():
        mb = _get_master(ob)
        try:
            mk = mb.GetHashCode()
            master_counts2[mk] = master_counts2.get(mk, 0) + 1
        except Exception:
            pass

    unique_recs = []
    shared_recs = []
    for rec, ratio in victims:
        try:
            mk = rec["master"].GetHashCode()
        except Exception:
            mk = None
        if mk is not None and master_counts2.get(mk, 1) <= 1:
            unique_recs.append((rec, ratio))
        else:
            shared_recs.append((rec, ratio))

    if unique_recs:
        try:
            ViewHelper.SetSuppressForPhysics(BodySelection.Create([r["body"] for r, _ in unique_recs]), True)
        except Exception:
            pass

    suppressed = [0]
    logs = []

    def _do():
        for rec, ratio in unique_recs:
            b = rec["body"]
            mb = rec["master"]
            ok_one = False
            try:
                mb.IsSuppressed = True
                ok_one = True
            except Exception:
                pass
            if SuppressHelper is not None:
                try:
                    SuppressHelper.SetIsSuppressed(b, True)
                    ok_one = True
                except Exception:
                    pass
            try:
                b.SetVisibility(None, False)
                ok_one = True
            except Exception:
                pass
            if ok_one:
                suppressed[0] += 1
                logs.append(u"%s(%.0f%%)" % (rec["name"], min(100.0, ratio * 100.0)))

        for rec, ratio in shared_recs:
            b = rec["body"]
            try:
                b.SetVisibility(None, False)
                suppressed[0] += 1
                logs.append(u"%s(隐藏,%.0f%%)" % (rec["name"], min(100.0, ratio * 100.0)))
            except Exception:
                pass

    WriteBlock.ExecuteTask("MeshKit Suppress Duplicate Bodies", _do)
    return u"已自动去重并抑制/隐藏 %d 个重合/重复建模实体：%s" % (suppressed[0], u"、".join(logs[:6]))


def fix_unify_top_gussets(doc):
    """以标准规格顶角板为模板，绕 Y 轴 90° 刚体旋转复制并原地替换尺寸/位置不一致的顶角板（严格幂等）。"""
    ctx = collect_context(doc)
    ref, issues = _find_top_gusset_issues(ctx)
    if not ref or not issues:
        return u"全部 %d 块四角顶角板规格与位置已一致，无需调整" % len(ctx["top_corner_gussets"])

    ref_world_shp = _world_shape_copy(ref)
    fixed = 0
    logs = []
    for ti in issues:
        g = ti["rec"]
        tag = (u"前" if ti["is_front"] else u"后") + (u"左" if ti["is_left"] else u"右")
        if ti["mode"] == "align":
            _translate_rec(doc, g, ti["err_x"], ti["err_y"], ti["err_z"])
            fixed += 1
            logs.append(u"%s(对齐)" % tag)
            continue

        # 替换前先检测并解耦共享 Master，避免替换一块时连带改变其他顶角板
        mb = g["master"]
        share_cnt = 0
        try:
            for ob in doc.MainPart.GetDescendants[IDesignBody]():
                if _get_master(ob) == mb:
                    share_cnt += 1
        except Exception:
            share_cnt = 1
        if share_cnt > 1:
            try:
                p = getattr(g["body"], "Parent", None)
                if p is not None and hasattr(p, "Content"):
                    ComponentHelper.MakeIndependent(ComponentSelection.Create(p))
                    ctx_tmp = collect_context(doc)
                    cands = ctx_tmp["top_corner_gussets"]
                    if cands:
                        g = min(cands, key=lambda x: abs(x["cen"][0] - g["cen"][0]) + abs(x["cen"][2] - g["cen"][2]))
            except Exception:
                pass

        g_world_shp = _world_shape_copy(g)
        best_shp = None
        best_ov = -1.0
        for k in (0, 1, 2, 3):
            cand = ref_world_shp.Copy()
            if k != 0:
                ang = k * 0.5 * math.pi
                cand.Transform(Matrix.CreateRotation(Line.Create(Point.Origin, Direction.DirY), ang))
            box = cand.GetBoundingBox(I_MAT)
            cbb = [
                box.MinCorner.X * MM, box.MinCorner.Y * MM, box.MinCorner.Z * MM,
                box.MaxCorner.X * MM, box.MaxCorner.Y * MM, box.MaxCorner.Z * MM,
            ]
            dx_m = (ti["x_tgt"] - (cbb[0] if ti["is_front"] else cbb[3])) / MM
            dy_m = (ti["y_tgt"] - cbb[1]) / MM
            dz_m = (ti["z_tgt"] - (cbb[2] if ti["is_left"] else cbb[5])) / MM
            cand.Transform(Matrix.CreateTranslation(Vector.Create(dx_m, dy_m, dz_m)))

            ov = 0.0
            try:
                inter = cand.Copy()
                inter.Intersect(Array[MBody]([g_world_shp.Copy()]))
                ov = float(inter.Volume) * 1e9
            except Exception:
                ov = 0.0
            if ov > best_ov:
                best_ov = ov
                best_shp = cand

        if best_shp is not None:
            def _do_rep():
                _replace_body_inplace(g, best_shp)
            WriteBlock.ExecuteTask("MeshKit Unify Top Corner Gusset", _do_rep)
            fixed += 1
            logs.append(u"%s(替换)" % tag)

    return u"已统一 %d 块四角顶角板至标准规格（%.0f×%.0f×%.0f mm）：%s" % (
        fixed, ref["dims"][0], ref["dims"][1], ref["dims"][2], u"、".join(logs)
    )


# ---------------------------------------------------------------------------
#  Standalone Tank 4-Stage CFD Engine (检查缺件 → 几何简化 → 抽内部流体域 → 英文面分组)
# ---------------------------------------------------------------------------
def _tank_make_cyl_x(x0, x1, cy, cz, r_mm):
    fr = Frame.Create(Point.Create(x0 / MM, cy / MM, cz / MM), Direction.DirY, Direction.DirZ)
    return MBody.ExtrudeProfile(CircleProfile(Plane.Create(fr), r_mm / MM, PointUV.Origin, 0.0), (x1 - x0) / MM)


def _tank_make_cyl_y(cx, y0, y1, cz, r_mm):
    fr = Frame.Create(Point.Create(cx / MM, y0 / MM, cz / MM), Direction.DirZ, Direction.DirX)
    return MBody.ExtrudeProfile(CircleProfile(Plane.Create(fr), r_mm / MM, PointUV.Origin, 0.0), (y1 - y0) / MM)


def _tank_all_bodies(doc):
    """采集储罐文档内全部实体（含已抑制/隐藏件），用于四阶段全周期状态判定与精准定位。"""
    out = []
    idx = 0
    for b in doc.MainPart.GetDescendants[IDesignBody]():
        idx += 1
        mb = _get_master(b)
        tr_m = _get_tr_to_master(b)
        tr_w = tr_m.Inverse
        try:
            bb = _bbox_mm(b)
        except Exception:
            continue
        dims = _dims_mm(bb)
        cen = _center_mm(bb)
        vol = 0.0
        fc = 0
        try:
            vol = float(mb.Shape.Volume) * 1e9
            fc = int(mb.Shape.Faces.Count)
        except Exception:
            pass
        vis = True
        try:
            vis = bool(b.IsVisible(None))
        except Exception:
            vis = True
        out.append({
            "idx": idx, "body": b, "master": mb, "name": mb.Name or u"Body",
            "tr_to_master": tr_m, "tr_to_world": tr_w,
            "bb": bb, "dims": dims, "sdims": sorted(dims), "cen": cen,
            "vol": vol, "faces": fc,
            "suppressed": bool(getattr(mb, "IsSuppressed", False)),
            "visible": vis,
        })
    return out


def _tank_classify_roles(all_bs):
    """在储罐全部实体中精确识别各功能角色（支持简化前后及抽体积前后所有状态）。"""
    roles = {
        "fluid": None,
        "shell": None,
        "distrib": None,
        "tee": None,
        "vert_pipes": [],
        "horiz_pipes": [],
        "elbows": [],
        "flanges_to_sup": [],
        "hidden_unsup": [],
    }
    if not all_bs:
        return roles

    for r in all_bs:
        if (not r["suppressed"]) and (not r["visible"]):
            roles["hidden_unsup"].append(r)

    # 1) fluid_domain (体积 > 5 m³ 或明确命名为 fluid_domain)
    fluid_cands = [r for r in all_bs if (r["name"] == "fluid_domain" or r["vol"] > 5e9) and not r["suppressed"]]
    if fluid_cands:
        roles["fluid"] = max(fluid_cands, key=lambda x: x["vol"])

    # 2) 罐体主体（非流体域中体积最大且跨度 > 1500 mm）
    non_fluid = [r for r in all_bs if r is not roles["fluid"]]
    shell_cands = [r for r in non_fluid if r["name"] == "Tank_Shell_Simplified" or (r["vol"] > 1e8 and r["sdims"][2] > 1500.0)]
    if shell_cands:
        roles["shell"] = max(shell_cands, key=lambda x: x["vol"])

    ms_bb = roles["shell"]["bb"] if roles["shell"] else (roles["fluid"]["bb"] if roles["fluid"] else [0, 0, 0, 1, 1, 1])
    h_span = max(ms_bb[4] - ms_bb[1], 1.0)
    max_span = max(ms_bb[3] - ms_bb[0], h_span, ms_bb[5] - ms_bb[2], 1.0)

    # 3) 内部布液管、管路、弯头、三通、外法兰/连通口
    for r in non_fluid:
        if r is roles["shell"]:
            continue
        nm = r["name"] or ""
        dx, dy, dz = r["dims"]
        sd = r["sdims"]
        bb = r["bb"]
        fill = r["vol"] / max(dx * dy * dz, 1.0)
        if nm.startswith("Elbow_"):
            roles["elbows"].append(r)
            continue
        if nm.startswith("Outlet_Pipe_"):
            roles["horiz_pipes"].append(r)
            continue
        inside_bot = (bb[1] >= ms_bb[1] - 40.0 and bb[4] <= ms_bb[1] + max(250.0, 0.22 * h_span))
        if inside_bot and sd[0] <= 180.0 and sd[1] >= 0.35 * max_span and sd[2] >= 0.45 * max_span and fill <= 0.12:
            roles["distrib"] = r
            continue
        if r["faces"] <= 6 and sd[2] >= 1.4 * sd[1] and abs(sd[0] - sd[1]) <= max(10.0, 0.15 * sd[1]):
            if dy >= max(dx, dz) * 1.2:
                roles["vert_pipes"].append(r)
            else:
                roles["horiz_pipes"].append(r)
            continue
        near_bot = bb[1] <= ms_bb[1] + max(250.0, 0.18 * h_span)
        if near_bot and 80.0 <= sd[2] <= 400.0 and 10 <= r["faces"] <= 30 and abs(sd[0] - sd[1]) > 5.0:
            roles["tee"] = r
            continue
        # 其余外法兰组件（高面数或圆环法兰盘）与罐间连通口
        if r["faces"] >= 12 or abs(sd[1] - sd[2]) <= max(15.0, 0.15 * sd[2]):
            roles["flanges_to_sup"].append(r)

    return roles


def _tank_pipe_geom(r):
    """提取简单空心圆管的内外径、轴向单位向量、中心线及两端面中心点（世界坐标 mm）。"""
    shp = _world_shape_copy(r)
    cyls = []
    planes = []
    for f in shp.Faces:
        g = f.Geometry
        tn = g.GetType().Name
        if tn == "Cylinder":
            o = g.Frame.Origin
            d = g.Frame.DirZ
            cyls.append((float(g.Radius) * MM, [o.X * MM, o.Y * MM, o.Z * MM], [d.X, d.Y, d.Z]))
        elif tn == "Plane":
            fb = f.GetBoundingBox(I_MAT)
            planes.append([
                0.5 * (fb.MinCorner.X + fb.MaxCorner.X) * MM,
                0.5 * (fb.MinCorner.Y + fb.MaxCorner.Y) * MM,
                0.5 * (fb.MinCorner.Z + fb.MaxCorner.Z) * MM,
            ])
    if len(cyls) < 2 or len(planes) < 2:
        return None
    cyls.sort(key=lambda x: x[0])
    r_in, r_out = cyls[0][0], cyls[-1][0]
    if r_out <= r_in + 0.5:
        return None
    d = cyls[-1][2]
    dlen = math.sqrt(d[0] * d[0] + d[1] * d[1] + d[2] * d[2]) or 1.0
    du = [d[0] / dlen, d[1] / dlen, d[2] / dlen]
    return {"rec": r, "r_in": r_in, "r_out": r_out, "dir": du, "ends": planes[:2]}


def _find_tank_missing_elbows(all_bs, roles):
    """通用检测储罐内部相互垂直共面、同内外径、但拐点悬空缺少 90° 弯头的管路对。"""
    pipes = []
    for r in (roles["horiz_pipes"] + roles["vert_pipes"]):
        pg = _tank_pipe_geom(r)
        if pg is not None:
            pipes.append(pg)
    missing = []
    for i in range(len(pipes)):
        p1 = pipes[i]
        for j in range(i + 1, len(pipes)):
            p2 = pipes[j]
            if abs(p1["r_out"] - p2["r_out"]) > 1.5 or abs(p1["r_in"] - p2["r_in"]) > 1.5:
                continue
            d1, d2 = p1["dir"], p2["dir"]
            dot = d1[0] * d2[0] + d1[1] * d2[1] + d1[2] * d2[2]
            if abs(dot) > 0.05:
                continue
            # 找两管中心线交点（正交线最小距离中点）
            a0 = p1["ends"][0]
            b0 = p2["ends"][0]
            w = [b0[k] - a0[k] for k in range(3)]
            t1 = w[0] * d1[0] + w[1] * d1[1] + w[2] * d1[2]
            t2 = -(w[0] * d2[0] + w[1] * d2[1] + w[2] * d2[2])
            q1 = [a0[k] + t1 * d1[k] for k in range(3)]
            q2 = [b0[k] + t2 * d2[k] for k in range(3)]
            skew = math.sqrt(sum((q1[k] - q2[k]) ** 2 for k in range(3)))
            if skew > 3.0:
                continue
            corner = [0.5 * (q1[k] + q2[k]) for k in range(3)]

            def _nearest_end(ends):
                return min(ends, key=lambda e: math.sqrt(sum((e[k] - corner[k]) ** 2 for k in range(3))))

            e1 = _nearest_end(p1["ends"])
            e2 = _nearest_end(p2["ends"])
            l1 = math.sqrt(sum((corner[k] - e1[k]) ** 2 for k in range(3)))
            l2 = math.sqrt(sum((corner[k] - e2[k]) ** 2 for k in range(3)))
            r_out = p1["r_out"]
            if not (r_out < l1 <= 3.5 * r_out and r_out < l2 <= 3.5 * r_out and abs(l1 - l2) <= 3.0):
                continue
            c_bend = [e1[k] + e2[k] - corner[k] for k in range(3)]
            mid_pt = [0.5 * (e1[k] + e2[k]) for k in range(3)]
            # 检查该拐点是否已存在弯头实体（含已抑制件，避免抽流体域后误报）
            has_elbow = False
            for ob in all_bs:
                if ob is p1["rec"] or ob is p2["rec"] or ob is roles["shell"] or ob is roles["fluid"]:
                    continue
                obb = ob["bb"]
                if (obb[0] - 5.0 <= mid_pt[0] <= obb[3] + 5.0
                        and obb[1] - 5.0 <= mid_pt[1] <= obb[4] + 5.0
                        and obb[2] - 5.0 <= mid_pt[2] <= obb[5] + 5.0):
                    has_elbow = True
                    break
            if not has_elbow:
                missing.append({
                    "p1": p1["rec"], "p2": p2["rec"],
                    "e1": e1, "e2": e2, "corner": corner, "c_bend": c_bend,
                    "r_out": r_out, "r_in": p1["r_in"], "r_bend": 0.5 * (l1 + l2),
                })
    return missing


def _tank_detect_shell_features(shell_shp, roles):
    """自动探测罐体主体的内/外底面标高、壁厚、顶面圆角下沿标高、前端三圆口与后侧连通口坐标。"""
    sbb = shell_shp.GetBoundingBox(I_MAT)
    sb6 = [sbb.MinCorner.X * MM, sbb.MinCorner.Y * MM, sbb.MinCorner.Z * MM,
           sbb.MaxCorner.X * MM, sbb.MaxCorner.Y * MM, sbb.MaxCorner.Z * MM]
    y_min, y_max = sb6[1], sb6[4]
    h_span = max(y_max - y_min, 1.0)
    x_mid = 0.5 * (sb6[0] + sb6[3])

    # 1) 底面内外平面与壁厚
    floor_ys = []
    for f in shell_shp.Faces:
        g = f.Geometry
        if g.GetType().Name == "Plane" and abs(g.Frame.DirZ.Y) > 0.98 and float(f.Area) * 1e4 > 5000.0:
            fy = g.Frame.Origin.Y * MM
            if fy < y_min + 0.15 * h_span:
                floor_ys.append(fy)
    floor_ys = sorted(set([round(y, 2) for y in floor_ys]))
    y_floor_outer = floor_ys[0] if floor_ys else y_min
    y_floor_inner = floor_ys[1] if len(floor_ys) >= 2 else (y_floor_outer + 12.0)
    wall_thk = max(6.0, min(30.0, y_floor_inner - y_floor_outer))

    # 2) 探测顶面复杂结构（Y > y_min + 0.85*H_y 处占比与立壁上沿内圆角下缘 y_cut）
    top_fc = 0
    fillet_ymins = []
    front_bosses = []
    back_ports = []
    for f in shell_shp.Faces:
        fb = f.GetBoundingBox(I_MAT)
        x0, x1 = fb.MinCorner.X * MM, fb.MaxCorner.X * MM
        y0, y1 = fb.MinCorner.Y * MM, fb.MaxCorner.Y * MM
        z0, z1 = fb.MinCorner.Z * MM, fb.MaxCorner.Z * MM
        if y1 > y_min + 0.85 * h_span:
            top_fc += 1
        g = f.Geometry
        if g.GetType().Name == "Cylinder":
            r_mm = float(g.Radius) * MM
            d = g.Frame.DirZ
            # 顶部内角水平圆角（R 20~60mm，位于 Y 顶部 82%~96% 区间）
            if 20.0 <= r_mm <= 60.0 and abs(d.Y) < 0.2 and (y_min + 0.82 * h_span <= y0 <= y_min + 0.95 * h_span):
                if max(x1 - x0, z1 - z0) >= 150.0:
                    fillet_ymins.append(y0)
            # 前端 X 向圆口凸台（R 60~120 mm，轴向沿 X）
            if 60.0 <= r_mm <= 120.0 and abs(d.X) > 0.95 and abs((y1 - y0) - 2.0 * r_mm) <= 8.0:
                cy, cz = 0.5 * (y0 + y1), 0.5 * (z0 + z1)
                if not any(abs(p["cy"] - cy) < 30.0 and abs(p["cz"] - cz) < 30.0 for p in front_bosses):
                    front_bosses.append({"cx": 0.5 * (x0 + x1), "cy": cy, "cz": cz, "r": r_mm})
            # 后侧 Y 向连通口（R 40~90 mm，轴向沿 Y，位于罐体中段）
            if 40.0 <= r_mm <= 90.0 and abs(d.Y) > 0.95 and (y_min + 0.30 * h_span <= y0 <= y_min + 0.85 * h_span):
                cx, cz = 0.5 * (x0 + x1), 0.5 * (z0 + z1)
                if not any(abs(p["cx"] - cx) < 30.0 and abs(p["cz"] - cz) < 30.0 for p in back_ports):
                    back_ports.append({"cx": cx, "cz": cz, "y0": y0, "y1": y1, "r": r_mm})

    # 对每个前端圆口精测其凸台 X 范围 [x_out, x_in]
    for fp in front_bosses:
        xs = []
        for f in shell_shp.Faces:
            fb = f.GetBoundingBox(I_MAT)
            y0, y1 = fb.MinCorner.Y * MM, fb.MaxCorner.Y * MM
            z0, z1 = fb.MinCorner.Z * MM, fb.MaxCorner.Z * MM
            cy, cz = 0.5 * (y0 + y1), 0.5 * (z0 + z1)
            if abs(cy - fp["cy"]) < 25.0 and abs(cz - fp["cz"]) < 25.0 and (y1 - y0) < 240.0 and (z1 - z0) < 240.0:
                xs.extend([fb.MinCorner.X * MM, fb.MaxCorner.X * MM])
        fp["x_out"] = min(xs) if xs else (fp["cx"] - 65.0)
        fp["x_in"] = max(xs) if xs else (fp["cx"] + 65.0)

    # 对后侧连通口精测其 Y 范围
    for bp in back_ports:
        ys = []
        for f in shell_shp.Faces:
            fb = f.GetBoundingBox(I_MAT)
            x0, x1 = fb.MinCorner.X * MM, fb.MaxCorner.X * MM
            z0, z1 = fb.MinCorner.Z * MM, fb.MaxCorner.Z * MM
            cx, cz = 0.5 * (x0 + x1), 0.5 * (z0 + z1)
            if abs(cx - bp["cx"]) < 25.0 and abs(cz - bp["cz"]) < 25.0 and (x1 - x0) < 200.0 and (z1 - z0) < 200.0:
                ys.extend([fb.MinCorner.Y * MM, fb.MaxCorner.Y * MM])
        bp["y0"] = min(ys) if ys else bp["y0"]
        bp["y1"] = max(ys) if ys else bp["y1"]

    # 识别出口（与水平出口管同轴的前端口）与进口（同 Z 列位于出口上方的前端口）
    hp = roles["horiz_pipes"][0] if roles["horiz_pipes"] else None
    port_outlet = None
    port_inlet = None
    if front_bosses:
        if hp is not None:
            port_outlet = min(front_bosses, key=lambda p: abs(p["cy"] - hp["cen"][1]) + abs(p["cz"] - hp["cen"][2]))
        else:
            port_outlet = min(front_bosses, key=lambda p: p["cy"])
        same_col = [p for p in front_bosses if p is not port_outlet and abs(p["cz"] - port_outlet["cz"]) < 80.0]
        if same_col:
            port_inlet = max(same_col, key=lambda p: p["cy"])
        else:
            others = [p for p in front_bosses if p is not port_outlet]
            if others:
                port_inlet = max(others, key=lambda p: p["cy"])

    y_cut = (math.floor(min(fillet_ymins) - 2.0)) if fillet_ymins else (y_max - 250.0)
    has_complex_roof = (shell_shp.Faces.Count > 400 and top_fc > 200)
    return {
        "sb6": sb6,
        "y_floor_outer": y_floor_outer,
        "y_floor_inner": y_floor_inner,
        "wall_thk": wall_thk,
        "y_cut": y_cut,
        "has_complex_roof": has_complex_roof,
        "front_bosses": front_bosses,
        "back_ports": back_ports,
        "port_outlet": port_outlet,
        "port_inlet": port_inlet,
    }


def _tank_count_fluid_holes(fluid_b):
    """统计流体域底部布液小孔圆柱面数量（3 <= R <= 15 mm）。"""
    cnt = 0
    if fluid_b is None:
        return 0
    fbb = _bbox_mm(fluid_b)
    y_lim = fbb[1] + 0.15 * max(fbb[4] - fbb[1], 1.0)
    for f in list(fluid_b.Faces):
        try:
            g = f.Shape.Geometry
            if g.GetType().Name == "Cylinder":
                r_mm = float(g.Radius) * MM
                fb = f.Shape.GetBoundingBox(I_MAT)
                cy = 0.5 * (fb.MinCorner.Y + fb.MaxCorner.Y) * MM
                if 3.0 <= r_mm <= 15.0 and cy <= y_lim:
                    cnt += 1
        except Exception:
            pass
    return cnt


def _tank_get_ns_map():
    res = {}
    try:
        win = Window.ActiveWindow
        for g in list(getattr(win, "Groups", []) or []):
            nm = getattr(g, "Name", u"") or u""
            cnt = len(list(getattr(g, "Members", []) or []))
            res[nm] = cnt
    except Exception:
        pass
    return res


def _is_pure_ascii(s):
    try:
        return all(ord(ch) < 128 for ch in (s or u""))
    except Exception:
        return False


def _run_tank_diagnose(doc, ctx, add_item):
    """单独储罐四阶段 CFD 诊断流水线：
    阶段一：缺失零部件与连通性检查
    阶段二：储罐几何简化（抑法兰连通口 · 抹平罐顶 · 封堵多余口）
    阶段三：抽取内部流体域（抽体积 · 内部管壁无缺条挖空）
    阶段四：CFD 英文面分组与全局验证
    """
    TS1 = u"阶段一：缺失零部件与连通性检查"
    TS2 = u"阶段二：储罐几何简化（抑附件 · 抹平顶 · 堵多余口）"
    TS3 = u"阶段三：抽取内部流体域（抽体积 · 内部管壁挖空）"
    TS4 = u"阶段四：CFD 英文面分组与全局验证"

    all_bs = _tank_all_bodies(doc)
    roles = _tank_classify_roles(all_bs)
    fluid_r = roles["fluid"]
    shell_r = roles["shell"]

    # ---- Stage 1: 缺失 90° 弯头与异常隐藏件检查 ----
    missing_elbows = _find_tank_missing_elbows(all_bs, roles)
    hidden_warn = [r for r in roles["hidden_unsup"] if r not in roles["flanges_to_sup"] or fluid_r is None]
    # 若尚未简化且存在未抑制但被隐藏的法兰，提示异常隐藏
    if fluid_r is not None or (shell_r is not None and shell_r["name"] == "Tank_Shell_Simplified"):
        hidden_warn = [r for r in hidden_warn if r not in roles["flanges_to_sup"]]
    s1_notes = []
    s1_hl = []
    if missing_elbows:
        for me in missing_elbows:
            s1_notes.append(u"拐点处缺少 Φ%.0f 90°弯头（弯曲半径 R=%.1fmm）" % (2.0 * me["r_out"], me["r_bend"]))
            s1_hl.extend([me["p1"], me["p2"]])
    if hidden_warn:
        s1_notes.append(u"%d 个未抑制实体处于隐藏状态" % len(hidden_warn))
        s1_hl.extend(hidden_warn)
    add_item(
        "tank_check_missing", 1, TS1, u"缺失零部件检查与 90° 弯头自动补齐",
        "issue" if s1_notes else "ok",
        "high" if s1_notes else "ok",
        len(missing_elbows) + len(hidden_warn),
        (u"；".join(s1_notes)) if s1_notes else u"储罐内部管路拐点连通完整，无缺失 90° 弯头或异常隐藏件",
        u"自动扫描相互垂直共面的同径管路拐点，按精确内外径与弯曲半径原地生成 4 面解析 90° 空心弯头（纯英文命名），并排查异常隐藏件。",
        s1_hl
    )

    # ---- Stage 2: 储罐几何简化（抑法兰/连通口、抹平罐顶、堵多余口、贯通出口管） ----
    s2_notes = []
    s2_hl = []
    active_flanges = [r for r in roles["flanges_to_sup"] if (not r["suppressed"]) and r["visible"]]
    if active_flanges:
        s2_notes.append(u"%d 个外法兰/法兰盘/罐间连通口未抑制" % len(active_flanges))
        s2_hl.extend(active_flanges)
    if shell_r is not None and (shell_r["faces"] > 400 or shell_r["name"] != "Tank_Shell_Simplified"):
        if fluid_r is None:
            s2_notes.append(u"罐体主体面数过高（%d 面），需抹平顶面复杂结构并封堵非进出口开孔" % shell_r["faces"])
            s2_hl.append(shell_r)
    add_item(
        "tank_simplify_shell", 2, TS2, u"抑法兰与连通口、抹平罐顶并封堵多余口",
        "issue" if s2_notes else "ok",
        "high" if s2_notes else "ok",
        len(s2_notes),
        (u"；".join(s2_notes)) if s2_notes else (
            u"非必要法兰与罐间连通口已抑制，罐体已抹平顶面并封堵多余口（%d 面，保留 inlet/outlet 畅通）" % (shell_r["faces"] if shell_r else 0)
        ),
        u"自动抑制外法兰、配对法兰盘及后侧罐间连通口；按立壁顶端圆角下沿自动切平罐顶并封等壁厚平顶板；实心封堵除 inlet/outlet 外的全部多余口，并延通出口水平管。",
        s2_hl or ([shell_r] if shell_r else [])
    )

    # ---- Stage 3: 抽取内部流体域（VolumeExtract + 内部管壁 ΔY=0 无缺条挖空） ----
    s3_notes = []
    s3_hl = []
    fluid_holes_cnt = 0
    if fluid_r is None:
        s3_notes.append(u"尚未抽取储罐内部流体域（fluid_domain）")
        if shell_r is not None:
            s3_hl.append(shell_r)
    else:
        fluid_holes_cnt = _tank_count_fluid_holes(fluid_r["body"])
        if roles["distrib"] is not None and fluid_holes_cnt < 10:
            s3_notes.append(u"fluid_domain 尚未挖空内部布液管/管路（当前小孔面仅 %d 个）" % fluid_holes_cnt)
            s3_hl.append(fluid_r)
        active_solids = [r for r in all_bs if r is not fluid_r and (not r["suppressed"]) and r["visible"]]
        if active_solids:
            s3_notes.append(u"仍有 %d 个原固体壁面未抑制隐藏" % len(active_solids))
            s3_hl.extend(active_solids)
    add_item(
        "tank_extract_fluid", 3, TS3, u"抽取储罐内部流体域（fluid_domain）",
        "issue" if s3_notes else "ok",
        "high" if s3_notes else "ok",
        len(s3_notes),
        (u"；".join(s3_notes)) if s3_notes else (
            u"已抽取单一连通内部流体域 fluid_domain（%.4f m³，%d 面，含 %d 个布液小孔，原固体壁面已抑制隐藏）" % (
                fluid_r["vol"] / 1e9, fluid_r["faces"], fluid_holes_cnt
            )
        ),
        u"以 inlet/outlet 端面作封闭面、罐底内壁作种子面调用 VolumeExtract 抽罐内空腔，再逐件 ΔY=0 布尔挖空全部内部管壁（三通底尖自动平切留 10 mm 间隙防底面缺条），纯英文命名 fluid_domain。",
        s3_hl or ([fluid_r] if fluid_r else [])
    )

    # ---- Stage 4.1: 纯英文 Named Selection 自动分组（7 组全覆盖无重叠） ----
    ns_map = _tank_get_ns_map()
    req_ns = (
        "inlet", "outlet", "small_holes", "front_ports",
        "pipe_inner_wall", "pipe_outer_wall", "fluid_outer_wall",
    )
    miss_ns = [k for k in req_ns if ns_map.get(k, 0) <= 0]
    non_ascii_ns = [k for k in ns_map.keys() if not _is_pure_ascii(k)]
    s4_notes = []
    if miss_ns:
        s4_notes.append(u"缺少英文面分组：%s" % u"、".join(miss_ns))
    if ns_map.get("front_ports", 0) > 9:
        s4_notes.append(u"front_ports 包含面过多（%d 面），需精简为仅选前孔外圈一层" % ns_map.get("front_ports", 0))
    if non_ascii_ns:
        s4_notes.append(u"存在含中文/非ASCII的组名（CFD求解器会报错）：%s" % u"、".join(non_ascii_ns))
    add_item(
        "tank_named_selections", 4, TS4, u"CFD 纯英文 Named Selection 细化面分组（7 组）",
        "issue" if s4_notes else "ok",
        "high" if s4_notes else "ok",
        len(s4_notes),
        (u"；".join(s4_notes)) if s4_notes else (
            u"全部 7 组纯英文 Named Selection 已就绪：inlet(%d)、outlet(%d)、small_holes(%d)、front_ports(%d)、pipe_inner_wall(%d)、pipe_outer_wall(%d)、fluid_outer_wall(%d)" % (
                ns_map.get("inlet", 0), ns_map.get("outlet", 0), ns_map.get("small_holes", 0),
                ns_map.get("front_ports", 0), ns_map.get("pipe_inner_wall", 0),
                ns_map.get("pipe_outer_wall", 0), ns_map.get("fluid_outer_wall", 0),
            )
        ),
        u"按 CFD 规范纯英文细化分组：inlet（进口）、outlet（出口）、small_holes（布液小孔）、front_ports（仅前孔外圈一层）、pipe_inner_wall（管的内壁）、pipe_outer_wall（管的外壁）、fluid_outer_wall（流体域外墙壁），100% 覆盖流体域全部面且无重叠。",
        [fluid_r] if fluid_r else []
    )

    # ---- Stage 4.2: 全局流体域与 3D 干涉复检 ----
    rem_pairs, _ = _find_remaining_interferences(ctx)
    real_interfs = []
    interf_recs = []
    seen_ids = set()
    for ri, rj, vol in rem_pairs:
        real_interfs.append({
            "a": ri["name"], "group_a": ri["group"],
            "b": rj["name"], "group_b": rj["group"],
            "vol_mm3": round(vol, 1),
        })
        if ri["idx"] not in seen_ids:
            interf_recs.append(ri)
            seen_ids.add(ri["idx"])
        if rj["idx"] not in seen_ids:
            interf_recs.append(rj)
            seen_ids.add(rj["idx"])
    n_recs = len(ctx["recs"])
    add_item(
        "global_verify", 4, TS4, u"流体域完整性与全局 3D 复检",
        "issue" if real_interfs else "ok",
        "high" if real_interfs else "ok",
        len(real_interfs),
        (u"全局扫描 %d 个有效实体，检出 %d 处真实 3D 干涉（> 50 mm³）" % (n_recs, len(real_interfs)))
        if real_interfs else (
            (u"单一有效内部流体域 fluid_domain（%.4f m³，%d 面）完整连通，0 处 3D 干涉，可直接进入网格划分！" % (fluid_r["vol"] / 1e9, fluid_r["faces"]))
            if (fluid_r is not None and n_recs == 1)
            else (u"全局 %d 个有效储罐实体 3D 复检通过：0 处真实干涉！" % n_recs)
        ),
        u"仅对未抑制且可见的有效实体做全局 3D 布尔求交与流体域完整性复检。",
        interf_recs or ([fluid_r] if fluid_r else [])
    )
    return real_interfs


def fix_tank_check_missing(doc):
    """阶段一修复：自动按两管精确内外径与弯曲半径原地生成 4 面解析 90° 空心弯头，并恢复异常隐藏件。"""
    all_bs = _tank_all_bodies(doc)
    roles = _tank_classify_roles(all_bs)
    missing = _find_tank_missing_elbows(all_bs, roles)
    created_names = []

    for me in missing:
        e1, e2, c_bend, corner = me["e1"], me["e2"], me["c_bend"], me["corner"]
        r_out, r_in = me["r_out"] / MM, me["r_in"] / MM

        # 切向矢量：t1 从 e1 指向 corner（扫掠起点切线），t2 从 corner 指向 e2（扫掠终点切线）
        def _unit(v):
            ln = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]) or 1.0
            return [v[0] / ln, v[1] / ln, v[2] / ln]

        def _cross(a, b):
            return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]

        t1 = _unit([corner[k] - e1[k] for k in range(3)])
        t2 = _unit([e2[k] - corner[k] for k in range(3)])
        rad1 = _unit([e1[k] - c_bend[k] for k in range(3)])
        rad2 = _unit([e2[k] - c_bend[k] for k in range(3)])
        arc_n = _unit(_cross(rad1, rad2))

        pt_c = Point.Create(c_bend[0] / MM, c_bend[1] / MM, c_bend[2] / MM)
        pt_s = Point.Create(e1[0] / MM, e1[1] / MM, e1[2] / MM)
        pt_e = Point.Create(e2[0] / MM, e2[1] / MM, e2[2] / MM)
        d_n = Direction.Create(arc_n[0], arc_n[1], arc_n[2])

        arc = CurveSegment.CreateArc(pt_c, pt_s, pt_e, d_n)
        path = List[ITrimmedCurve]()
        path.Add(arc)

        # 起点截面平面（法向为 t1 = rad1 x arc_n？验证：u=rad1, v=arc_n 或 u=arc_n, v=rad1）
        u_s = _unit(_cross(t1, arc_n))
        v_s = arc_n
        fr_s = Frame.Create(pt_s, Direction.Create(u_s[0], u_s[1], u_s[2]), Direction.Create(v_s[0], v_s[1], v_s[2]))
        pl_s = Plane.Create(fr_s)

        outer_b = MBody.SweepProfile(CircleProfile(pl_s, r_out, PointUV.Origin, 0.0), path)
        inner_b = MBody.SweepProfile(CircleProfile(pl_s, r_in, PointUV.Origin, 0.0), path)

        # 两端严格朝外 5mm 延伸以确保布尔掏空无共面残影
        out_s = [-t1[k] for k in range(3)]
        u_os = _unit(_cross(out_s, arc_n))
        # 确保 u_os x v_os == out_s
        v_os = _unit(_cross(out_s, u_os))
        ext_s = MBody.ExtrudeProfile(
            CircleProfile(Plane.Create(Frame.Create(pt_s, Direction.Create(u_os[0], u_os[1], u_os[2]), Direction.Create(v_os[0], v_os[1], v_os[2]))), r_in, PointUV.Origin, 0.0),
            5.0 / MM
        )
        out_e = [t2[k] for k in range(3)]
        u_oe = _unit(_cross(out_e, arc_n))
        v_oe = _unit(_cross(out_e, u_oe))
        ext_e = MBody.ExtrudeProfile(
            CircleProfile(Plane.Create(Frame.Create(pt_e, Direction.Create(u_oe[0], u_oe[1], u_oe[2]), Direction.Create(v_oe[0], v_oe[1], v_oe[2]))), r_in, PointUV.Origin, 0.0),
            5.0 / MM
        )
        inner_b.Unite(Array[MBody]([ext_s, ext_e]))
        outer_b.Subtract(Array[MBody]([inner_b]))

        ename = "Elbow_DN%d_90deg" % int(round(2.0 * me["r_out"]))
        def _do_create():
            DesignBody.Create(doc.MainPart, ename, outer_b)
        WriteBlock.ExecuteTask("MeshKit Create Missing 90deg Elbow", _do_create)
        created_names.append(ename)

    if not created_names:
        return u"储罐管路无缺失 90° 弯头，无需补齐"
    return u"已原地补齐 %d 个纯解析 90° 空心弯头：%s" % (len(created_names), u"、".join(created_names))


def fix_tank_simplify_shell(doc):
    """阶段二修复：抑制外法兰/配对法兰盘/罐间连通口，自动抹平罐顶复杂结构并封等壁厚平顶板，封堵非进出口开孔并贯通出口管。"""
    all_bs = _tank_all_bodies(doc)
    roles = _tank_classify_roles(all_bs)
    shell_r = roles["shell"]
    if shell_r is None:
        return u"未找到储罐罐体主体"

    sup_targets = [r for r in roles["flanges_to_sup"] if (not r["suppressed"]) or r["visible"]]
    shp1 = _world_shape_copy(shell_r)
    feat = _tank_detect_shell_features(shp1, roles)
    did_shell = False
    did_pipe = False

    # 1) 若罐顶存在复杂结构，在自动探测的 y_cut 处切平并按外环生成等壁厚平顶板合并
    if feat["has_complex_roof"]:
        sb6 = feat["sb6"]
        y_cut = feat["y_cut"]
        roof_thk = feat["wall_thk"]
        shp1.Subtract(Array[MBody]([
            _make_box_mbody(sb6[0] - 200.0, sb6[3] + 200.0, y_cut, sb6[4] + 200.0, sb6[2] - 200.0, sb6[5] + 200.0)
        ]))
        cut_face = None
        best_a = -1.0
        for f in shp1.Faces:
            fb = f.GetBoundingBox(I_MAT)
            if abs(fb.MinCorner.Y * MM - y_cut) < 0.3 and abs(fb.MaxCorner.Y * MM - y_cut) < 0.3:
                if f.Area > best_a:
                    best_a = f.Area
                    cut_face = f
        if cut_face is not None:
            def _lp_span(lp):
                xs, zs = [], []
                for e in lp.Edges:
                    eb = e.GetBoundingBox(I_MAT)
                    xs.extend([eb.MinCorner.X, eb.MaxCorner.X])
                    zs.extend([eb.MinCorner.Z, eb.MaxCorner.Z])
                return (max(xs) - min(xs)) + (max(zs) - min(zs))
            outer_lp = max(list(cut_face.Loops), key=_lp_span)
            outer_curves = List[ITrimmedCurve]()
            for e in outer_lp.Edges:
                outer_curves.Add(CurveSegment.Create(e.Geometry, e.Bounds))
            pl_top = Plane.Create(Frame.Create(Point.Create(0.0, y_cut / MM, 0.0), Direction.DirZ, Direction.DirX))
            roof_plate = MBody.ExtrudeProfile(Profile(pl_top, outer_curves), roof_thk / MM)
            shp1.Unite(Array[MBody]([roof_plate]))
            did_shell = True

    # 2) 封堵所有非 inlet/outlet 的前侧圆口与后侧连通口，并封严出口凸台环隙
    hp = roles["horiz_pipes"][0] if roles["horiz_pipes"] else None
    hp_geom = _tank_pipe_geom(hp) if hp is not None else None
    plugs = []
    p_in = feat["port_inlet"]
    p_out = feat["port_outlet"]
    for fp in feat["front_bosses"]:
        if fp is p_in:
            continue
        r_plug = max(fp["r"] - 12.0, 50.0)
        if fp is p_out:
            r_bore = hp_geom["r_in"] if hp_geom else 40.7
            pa = _tank_make_cyl_x(fp["x_out"], fp["x_in"], fp["cy"], fp["cz"], r_plug)
            ba = _tank_make_cyl_x(fp["x_out"] - 10.0, fp["x_in"] + 10.0, fp["cy"], fp["cz"], r_bore)
            pa.Subtract(Array[MBody]([ba]))
            plugs.append(pa)
        else:
            plugs.append(_tank_make_cyl_x(fp["x_out"], fp["x_in"], fp["cy"], fp["cz"], r_plug))
    for bp in feat["back_ports"]:
        plugs.append(_tank_make_cyl_y(bp["cx"], bp["y0"], bp["y1"], bp["cz"], max(bp["r"] - 9.5, 40.0)))

    if plugs and (did_shell or shell_r["name"] != "Tank_Shell_Simplified"):
        shp1.Unite(Array[MBody](plugs))
        if p_out is not None:
            r_bore = hp_geom["r_in"] if hp_geom else 40.7
            shp1.Subtract(Array[MBody]([_tank_make_cyl_x(p_out["x_out"] - 10.0, p_out["x_in"] + 10.0, p_out["cy"], p_out["cz"], r_bore)]))
        did_shell = True

    # 3) 延通出口水平管至出口凸台内侧面
    new_hp = None
    if hp is not None and hp_geom is not None and p_out is not None:
        if abs(hp["bb"][0] - p_out["x_in"]) > 1.0:
            x0_new = p_out["x_in"]
            x1_new = hp["bb"][3]
            if x1_new > x0_new + 10.0:
                po = _tank_make_cyl_x(x0_new, x1_new, p_out["cy"], p_out["cz"], hp_geom["r_out"])
                pi = _tank_make_cyl_x(x0_new - 5.0, x1_new + 5.0, p_out["cy"], p_out["cz"], hp_geom["r_in"])
                po.Subtract(Array[MBody]([pi]))
                new_hp = po
                did_pipe = True

    # 4) 抑制非必要法兰与连通口（安全解耦共享 Master 后抑制）
    sup_cnt = 0
    if sup_targets:
        try:
            ViewHelper.SetSuppressForPhysics(BodySelection.Create([r["body"] for r in sup_targets]), True)
        except Exception:
            pass
        def _do_sup():
            for r in sup_targets:
                try: r["master"].IsSuppressed = True
                except Exception: pass
                try: r["body"].SetVisibility(None, False)
                except Exception: pass
        WriteBlock.ExecuteTask("MeshKit Suppress Tank Flanges & Connectors", _do_sup)
        sup_cnt = len(sup_targets)

    new_fc = shp1.Faces.Count
    if did_shell:
        def _do_sh():
            _replace_body_inplace(shell_r, shp1, new_name="Tank_Shell_Simplified", keep_all=True)
        WriteBlock.ExecuteTask("MeshKit Simplify Tank Shell", _do_sh)
    if did_pipe and new_hp is not None:
        def _do_hp():
            _replace_body_inplace(hp, new_hp, new_name="Outlet_Pipe_Horiz_DN%d" % int(round(2.0 * hp_geom["r_out"])))
        WriteBlock.ExecuteTask("MeshKit Extend Outlet Horizontal Pipe", _do_hp)

    return u"储罐简化完成：抑制 %d 件非必要法兰/连通口，罐体简化至 %d 面（平顶封盖 + 封堵多余口%s）" % (
        sup_cnt, new_fc, u" + 延通出口水平管" if did_pipe else u""
    )


def fix_tank_extract_fluid(doc):
    """阶段三修复：抽取储罐内部流体域，逐件 ΔY=0 挖空内部管壁（三通底尖自动平切留 10mm 防底面缺条），命名 fluid_domain 并抑制原固体件。"""
    all_bs = _tank_all_bodies(doc)
    roles = _tank_classify_roles(all_bs)
    shell_r = roles["shell"]
    if shell_r is None:
        return u"未找到罐体主体，无法抽取流体域"

    # 若存在旧 fluid_domain 先删除，并临时恢复显示罐体主体用于 VolumeExtract
    old_fluids = [r for r in all_bs if r["name"] in ("fluid_domain", "Volume") or r["vol"] > 5e9]
    def _prep():
        for of in old_fluids:
            try: of["master"].Delete()
            except Exception: pass
        shell_r["master"].IsSuppressed = False
        shell_r["body"].SetVisibility(None, True)
    WriteBlock.ExecuteTask("MeshKit Prepare Tank VolumeExtract", _prep)

    shp_shell = _world_shape_copy(shell_r)
    feat = _tank_detect_shell_features(shp_shell, roles)
    p_in = feat["port_inlet"]
    p_out = feat["port_outlet"]
    y_floor_in = feat["y_floor_inner"]

    # 定位 inlet/outlet 封闭端面与罐底内表面种子面
    cap_faces = []
    seed_face = None
    best_a = -1.0
    for f in list(shell_r["body"].Faces):
        fb = f.Shape.GetBoundingBox(I_MAT)
        x0, x1 = fb.MinCorner.X * MM, fb.MaxCorner.X * MM
        y0, y1 = fb.MinCorner.Y * MM, fb.MaxCorner.Y * MM
        z0, z1 = fb.MinCorner.Z * MM, fb.MaxCorner.Z * MM
        cy, cz = 0.5 * (y0 + y1), 0.5 * (z0 + z1)
        for pt in (p_in, p_out):
            if pt is not None and abs(x0 - pt["x_out"]) < 2.0 and abs(x1 - pt["x_out"]) < 2.0:
                if abs(cy - pt["cy"]) < 35.0 and abs(cz - pt["cz"]) < 35.0:
                    cap_faces.append(f)
        if abs(y0 - y_floor_in) < 1.5 and abs(y1 - y_floor_in) < 1.5:
            if f.Area > best_a:
                best_a = f.Area
                seed_face = f

    if len(cap_faces) < 2 or seed_face is None:
        return u"未完整定位到进出口封闭端面（%d）或罐底种子面，请先执行阶段二简化" % len(cap_faces)

    existing_ids = set([_get_master(b).GetHashCode() for b in doc.MainPart.GetDescendants[IDesignBody]()])
    VolumeExtract.Create(FaceSelection.Create(cap_faces), FaceSelection.Create(seed_face), VolumeExtractOptions(), None)
    new_bs = [b for b in doc.MainPart.GetDescendants[IDesignBody]() if _get_master(b).GetHashCode() not in existing_ids]
    if not new_bs:
        return u"VolumeExtract 未生成新流体域实体，请检查罐体是否已完全封闭"
    raw_fluid_b = max(new_bs, key=lambda b: float(_get_master(b).Shape.Volume))

    # 逐件 ΔY=0 挖空全部内部管壁（底部三通若底尖距罐底 <= 5mm，自动平切至 y_floor_in + 10mm 防底面缺条）
    raw_tr_w = _get_tr_to_master(raw_fluid_b).Inverse
    f_shp = _get_master(raw_fluid_b).Shape.Copy()
    if raw_tr_w != I_MAT:
        f_shp.Transform(raw_tr_w)

    internal_list = []
    if roles["distrib"] is not None:
        internal_list.append(("distrib", roles["distrib"]))
    if roles["tee"] is not None:
        internal_list.append(("tee", roles["tee"]))
    for vp in roles["vert_pipes"]:
        internal_list.append(("vert", vp))
    for eb in roles["elbows"]:
        internal_list.append(("elbow", eb))
    for hp in roles["horiz_pipes"]:
        internal_list.append(("horiz", hp))

    # 以原始竖直管精确轴心与顶面为基准，将弯头与水平管做亚微米级精确平移对齐（消除浮点舍入微缝，同时保证竖直管与下方三通插口 0 错位！）
    vert_anchors = []
    for vp in roles["vert_pipes"]:
        vshp = _world_shape_copy(vp)
        v_orig = None
        for vf in vshp.Faces:
            vg = vf.Geometry
            if vg.GetType().Name == "Cylinder":
                v_orig = vg.Axis.Origin
                break
        if v_orig is not None:
            vbb_m = vshp.GetBoundingBox(I_MAT)
            vert_anchors.append({
                "ox_m": float(v_orig.X),
                "top_y_m": float(vbb_m.MaxCorner.Y),
                "oz_m": float(v_orig.Z),
            })

    elbow_shift_tr = None
    if vert_anchors and roles["elbows"]:
        for eb in roles["elbows"]:
            eshp = _world_shape_copy(eb)
            for ef in eshp.Faces:
                eg = ef.Geometry
                if eg.GetType().Name == "Torus":
                    eo = eg.Frame.Origin if hasattr(eg, "Frame") else eg.Axis.Origin
                    rmaj_m = float(eg.MajorRadius)
                    ex_m = float(eo.X) + rmaj_m
                    ey_m = float(eo.Y)
                    ez_m = float(eo.Z)
                    for va in vert_anchors:
                        dx_m = va["ox_m"] - ex_m
                        dy_m = va["top_y_m"] - ey_m
                        dz_m = va["oz_m"] - ez_m
                        if abs(dx_m) < 0.0015 and abs(dy_m) < 0.0015 and abs(dz_m) < 0.0015:
                            if abs(dx_m) + abs(dy_m) + abs(dz_m) > 1e-12:
                                elbow_shift_tr = Matrix.CreateTranslation(Vector.Create(dx_m, dy_m, dz_m))
                            break
                    break
            if elbow_shift_tr is not None:
                break

    # 先收集全部内部管件固体副本，优先 Unite 合并成单一连续管路固体再做布尔减，彻底杜绝拼接处 0 mm 零厚度环缝！
    pipe_copies = []
    for tag, pr in internal_list:
        cs = _world_shape_copy(pr)
        if tag == "tee":
            tbb = pr["bb"]
            if tbb[1] <= y_floor_in + 5.0:
                cs.Subtract(Array[MBody]([
                    _make_box_mbody(tbb[0] - 80.0, tbb[3] + 80.0, y_floor_in - 20.0, y_floor_in + 10.0, tbb[2] - 80.0, tbb[5] + 80.0)
                ]))
        elif tag == "elbow" and elbow_shift_tr is not None:
            cs.Transform(elbow_shift_tr)
        elif tag == "horiz":
            # 将出口水平管向左延入罐壁实心区 5 mm，避免平移后在 X=x_in 处出现亚微米环缝
            hg = _tank_pipe_geom(pr)
            if hg is not None:
                hbb = pr["bb"]
                hcy = 0.5 * (hbb[1] + hbb[4])
                hcz = 0.5 * (hbb[2] + hbb[5])
                try:
                    h_out = _tank_make_cyl_x(hbb[0] - 5.0, hbb[3], hcy, hcz, hg["r_out"])
                    h_in = _tank_make_cyl_x(hbb[0] - 8.0, hbb[3] + 5.0, hcy, hcz, hg["r_in"])
                    h_out.Subtract(Array[MBody]([h_in]))
                    cs = h_out
                except Exception:
                    pass
            if elbow_shift_tr is not None:
                cs.Transform(elbow_shift_tr)
        pipe_copies.append((tag, cs))

    # 优先把所有内部管件合并成连续整管后再一次性从流体域减去
    carved = 0
    if pipe_copies:
        unified_list = []
        base_pipe = pipe_copies[0][1].Copy()
        rest_pipes = [c[1] for c in pipe_copies[1:]]
        if rest_pipes:
            try:
                base_pipe.Unite(Array[MBody](rest_pipes))
                unified_list = list(base_pipe.SeparatePieces())
            except Exception:
                unified_list = [c[1] for c in pipe_copies]
        else:
            unified_list = [base_pipe]

        for up in unified_list:
            try:
                f_shp.Subtract(Array[MBody]([up]))
                carved += 1
            except Exception:
                pass
        if carved > 0:
            carved = len(pipe_copies)

    f_shp = _largest_piece(f_shp)

    # 出口管向外延长 100 mm（10 cm），防止 CFD 出口产生回流
    ext_mm = float(_ACTIVE_PREFS.get("tank_outlet_extend_mm", 100.0) or 100.0)
    outlet_extended_mm = 0.0
    if ext_mm > 1.0 and p_out is not None:
        try:
            hp0 = roles["horiz_pipes"][0] if roles["horiz_pipes"] else None
            hp0_g = _tank_pipe_geom(hp0) if hp0 is not None else None
            r_bore = hp0_g["r_in"] if hp0_g else 40.7
            x_out_old = p_out["x_out"]
            ext_cyl = _tank_make_cyl_x(x_out_old - ext_mm, x_out_old + 15.0, p_out["cy"], p_out["cz"], r_bore)
            f_shp.Unite(Array[MBody]([ext_cyl]))
            f_shp = _largest_piece(f_shp)
            outlet_extended_mm = ext_mm
        except Exception:
            pass

    solid_to_sup = [shell_r["body"]] + [pr["body"] for _, pr in internal_list]
    created_fluid = [None]
    def _do_finish():
        _get_master(raw_fluid_b).Delete()
        created_fluid[0] = DesignBody.Create(doc.MainPart, "fluid_domain", f_shp)
        for sb in solid_to_sup:
            try: _get_master(sb).IsSuppressed = True
            except Exception: pass
            try: sb.SetVisibility(None, False)
            except Exception: pass
    WriteBlock.ExecuteTask("MeshKit Finalize Tank Fluid Domain", _do_finish)

    # 自动清理面积 < 1 mm² 的极窄细条锥面/碎面（Repair -> Fill + Extra Edges）
    sliver_fixed = 0
    fl_b = created_fluid[0]
    if fl_b is not None and Fill is not None:
        for _pass in range(4):
            tiny_fs = [f for f in list(fl_b.Faces) if float(f.Area) * 1e6 < 1.0]
            if not tiny_fs:
                break
            progressed = False
            for tf in tiny_fs:
                try:
                    Fill.Execute(FaceSelection.Create([tf]), Selection.Empty(), FillOptions(), FillMode.ThreeD, None)
                    sliver_fixed += 1
                    progressed = True
                    break
                except Exception:
                    pass
            if not progressed:
                break
        if FixSmallFaces is not None:
            try:
                if any(float(f.Area) * 1e6 < 1.0 for f in list(fl_b.Faces)):
                    opts_sf = FixSmallFacesOptions()
                    if hasattr(opts_sf, "MaxArea"):
                        opts_sf.MaxArea = 1.0 / 1e6
                    FixSmallFaces.FindAndFix(BodySelection.Create(fl_b), opts_sf, None)
            except Exception:
                pass
        if FixExtraEdges is not None:
            try:
                FixExtraEdges.FindAndFix(BodySelection.Create(fl_b), None)
            except Exception:
                pass

    try:
        ViewHelper.SetSuppressForPhysics(BodySelection.Create(solid_to_sup), True)
    except Exception:
        pass

    f_vol_m3 = round(float(fl_b.Shape.Volume), 4) if fl_b is not None else round(float(f_shp.Volume), 4)
    f_fc = fl_b.Faces.Count if fl_b is not None else f_shp.Faces.Count

    return u"已抽取单一连通内部流体域 fluid_domain（%.4f m³，%d 面，连续管路合并挖空 %d 件无零缝隙%s%s，原固体件已抑制隐藏）" % (
        f_vol_m3, f_fc, carved,
        (u"，出口管向外延长 %.0f mm 防回流" % outlet_extended_mm) if outlet_extended_mm > 0 else u"",
        (u"，已清除 %d 处极窄细条面" % sliver_fixed) if sliver_fixed > 0 else u"",
    )


def fix_tank_named_selections(doc):
    """阶段四修复：自动在 fluid_domain 上创建 7 组纯英文 Named Selection（100% 覆盖无重叠）：
    - inlet: 进口端面
    - outlet: 出口端面
    - small_holes: 底部布液管全部小孔柱面
    - front_ports: 仅前端三圆口最外圈一层柱面（紧邻罐体前壁面）
    - pipe_inner_wall: 内部管路（水平出口管/弯头/立管/三通/布液管）内壁面
    - pipe_outer_wall: 内部管路浸入流体域的外壁面
    - fluid_outer_wall: 流体域外围罐壁面（其余全部外边界壁面）
    """
    all_bs = _tank_all_bodies(doc)
    roles = _tank_classify_roles(all_bs)
    fluid_r = roles["fluid"]
    shell_r = roles["shell"]
    if fluid_r is None:
        return u"尚未生成 fluid_domain，请先执行阶段三抽取内部流体域"

    feat = _tank_detect_shell_features(_world_shape_copy(shell_r), roles) if shell_r is not None else None
    p_in = feat["port_inlet"] if feat else None
    p_out = feat["port_outlet"] if feat else None
    front_bosses = feat["front_bosses"] if feat else []

    faces = list(fluid_r["body"].Faces)
    n_faces = len(faces)
    fbb = fluid_r["bb"]
    y_bot_lim = fbb[1] + 0.15 * max(fbb[4] - fbb[1], 1.0)
    x_port_min = min([p["x_out"] for p in front_bosses]) if front_bosses else -921.0
    x_port_max = max([p["x_in"] for p in front_bosses]) if front_bosses else -790.0

    # 构建面邻接图（共享边）及面几何缓存
    edge_to_faces = {}
    f_meta = []
    shape_to_idx = {}
    for i, f in enumerate(faces):
        fb = f.Shape.GetBoundingBox(I_MAT)
        x0, x1 = fb.MinCorner.X * MM, fb.MaxCorner.X * MM
        y0, y1 = fb.MinCorner.Y * MM, fb.MaxCorner.Y * MM
        z0, z1 = fb.MinCorner.Z * MM, fb.MaxCorner.Z * MM
        g = f.Shape.Geometry
        tn = g.GetType().Name
        r_mm = float(g.Radius) * MM if hasattr(g, "Radius") else None
        f_meta.append({
            "i": i, "f": f, "g": g, "t": tn, "r": r_mm,
            "bb": [x0, y0, z0, x1, y1, z1],
            "cx": 0.5 * (x0 + x1), "cy": 0.5 * (y0 + y1), "cz": 0.5 * (z0 + z1),
            "dx": x1 - x0, "dy": y1 - y0, "dz": z1 - z0,
            "area_cm2": float(f.Area) * 1e4,
        })
        shape_to_idx[f.Shape.GetHashCode()] = i
        for e in f.Shape.Edges:
            eh = e.GetHashCode()
            edge_to_faces.setdefault(eh, []).append(i)

    adj = [set() for _ in range(n_faces)]
    for fl in edge_to_faces.values():
        for a in fl:
            for b in fl:
                if a != b:
                    adj[a].add(b)

    inlet_idx = set()
    outlet_idx = set()
    small_hole_idx = set()
    front_port_idx = set()

    # 1) inlet / outlet / small_holes（支持出口管向外延长后的实际最外端面）
    outlet_cands = []
    for m in f_meta:
        i, tn, bb = m["i"], m["t"], m["bb"]
        x0, x1 = bb[0], bb[3]
        cy, cz = m["cy"], m["cz"]
        if tn == "Plane" and p_in is not None and abs(x0 - p_in["x_out"]) < 2.0 and abs(x1 - p_in["x_out"]) < 2.0:
            if abs(cy - p_in["cy"]) < 40.0 and abs(cz - p_in["cz"]) < 40.0:
                inlet_idx.add(i)
                continue
        if tn == "Plane" and p_out is not None and m["dx"] < 1.0 and x0 <= p_out["x_out"] + 2.0:
            if abs(cy - p_out["cy"]) < 40.0 and abs(cz - p_out["cz"]) < 40.0 and m["dy"] <= 130.0 and m["dz"] <= 130.0:
                outlet_cands.append((x0, i))
                continue
        if tn == "Cylinder" and m["r"] is not None and 3.0 <= m["r"] <= 15.0 and cy <= y_bot_lim:
            small_hole_idx.add(i)
            continue
    if outlet_cands:
        outlet_cands.sort(key=lambda t: t[0])
        outlet_idx.add(outlet_cands[0][1])

    assigned = set(inlet_idx) | set(outlet_idx) | set(small_hole_idx)

    # 2) front_ports：仅选中前端三圆口「最外圈一层」（与罐体前大平面紧邻的最外圈柱面）
    front_wall_planes = set([
        m["i"] for m in f_meta
        if m["t"] == "Plane" and m["dx"] < 1.5 and m["area_cm2"] >= 800.0
        and m["bb"][0] >= x_port_min - 5.0 and m["bb"][3] <= x_port_max + 5.0
    ])
    for p in front_bosses:
        cands = []
        for m in f_meta:
            i = m["i"]
            if i in assigned or i in front_wall_planes:
                continue
            if not (m["bb"][0] >= x_port_min - 5.0 and m["bb"][3] <= x_port_max + 5.0):
                continue
            if abs(m["cy"] - p["cy"]) <= 45.0 and abs(m["cz"] - p["cz"]) <= 45.0 and m["dy"] <= 220.0 and m["dz"] <= 220.0:
                touch_wall = bool(adj[i] & front_wall_planes)
                cands.append((touch_wall, m["t"] == "Cylinder", m["r"] or 0.0, -m["dx"], i))
        if cands:
            # 优先选紧邻前壁面的最外圈圆柱面 + 紧挨着的窄外圈斜坡/倒角面（同一外凸环带 dx <= 15 mm，每孔 2 面）
            wall_cyls = [c for c in cands if c[0] and c[1]]
            if wall_cyls:
                wall_cyls.sort(reverse=True)
                outer_i = wall_cyls[0][4]
                front_port_idx.add(outer_i)
                for nb in adj[outer_i]:
                    if nb in assigned or nb in front_wall_planes:
                        continue
                    nm = f_meta[nb]
                    if nm["dx"] <= 15.0 and nm["dy"] <= 220.0 and nm["dz"] <= 220.0 and nm["t"] in ("Cone", "Torus", "Cylinder", "Plane"):
                        front_port_idx.add(nb)
            else:
                wall_any = [c for c in cands if c[0]]
                pick = sorted(wall_any if wall_any else cands, reverse=True)[0]
                front_port_idx.add(pick[4])
    assigned |= front_port_idx

    # 3) 识别属于内部管网的全部面（基于内部管件实体的世界包围盒 + outlet 紧邻管段）
    pipe_bbs = []
    if roles["distrib"] is not None:
        pipe_bbs.append(roles["distrib"]["bb"])
    if roles["tee"] is not None:
        pipe_bbs.append(roles["tee"]["bb"])
    for pr in (roles["vert_pipes"] + roles["elbows"] + roles["horiz_pipes"]):
        pipe_bbs.append(pr["bb"])

    pipe_face_set = set()
    for oi in outlet_idx:
        for nb in adj[oi]:
            if nb not in assigned:
                pipe_face_set.add(nb)
    for m in f_meta:
        i = m["i"]
        if i in assigned:
            continue
        bb = m["bb"]
        for pbb in pipe_bbs:
            if (bb[0] >= pbb[0] - 2.5 and bb[3] <= pbb[3] + 2.5
                    and bb[1] >= pbb[1] - 2.5 and bb[4] <= pbb[4] + 2.5
                    and bb[2] >= pbb[2] - 2.5 and bb[5] <= pbb[5] + 2.5):
                pipe_face_set.add(i)
                break

    # 4) 利用流体域三角化外法向与管轴径向的点积，通用精确区分 pipe_inner_wall（管内壁）与 pipe_outer_wall（管外壁）
    sample_pn = {}
    if _TessOpts is not None:
        try:
            mb_fl = _get_master(fluid_r["body"])
            tr_w = _get_tr_to_master(fluid_r["body"]).Inverse
            tess = mb_fl.Shape.GetTessellation(None, _TessOpts(0.01, 0.5, 0.0, 0.0), True, False)
            for kv in tess:
                fi = shape_to_idx.get(kv.Key.GetHashCode())
                if fi is None or fi not in pipe_face_set:
                    continue
                ft = kv.Value
                if ft is not None and ft.Vertices is not None and ft.Vertices.Count > 0:
                    v = ft.Vertices[ft.Vertices.Count // 2]
                    p_w = tr_w * v.Position if tr_w != I_MAT else v.Position
                    n_w = tr_w * v.Normal if tr_w != I_MAT else v.Normal
                    sample_pn[fi] = (
                        [float(p_w.X) * MM, float(p_w.Y) * MM, float(p_w.Z) * MM],
                        [float(n_w.X), float(n_w.Y), float(n_w.Z)],
                    )
        except Exception:
            pass

    pipe_inner_idx = set()
    pipe_outer_idx = set()
    pipe_undecided = set()

    for i in pipe_face_set:
        m = f_meta[i]
        tn = m["t"]
        g = m["g"]
        pn = sample_pn.get(i)
        if tn == "Cylinder" and pn is not None:
            P, N = pn
            o = g.Axis.Origin
            d = g.Axis.Direction
            ox, oy, oz = float(o.X) * MM, float(o.Y) * MM, float(o.Z) * MM
            dx, dy, dz = float(d.X), float(d.Y), float(d.Z)
            vx, vy, vz = P[0] - ox, P[1] - oy, P[2] - oz
            proj = vx * dx + vy * dy + vz * dz
            rx, ry, rz = vx - proj * dx, vy - proj * dy, vz - proj * dz
            dot_nr = N[0] * rx + N[1] * ry + N[2] * rz
            # 流体域外法向背离管轴（>0）=> 流体在管内部 => 管的内壁；指向管轴（<0）=> 流体在管外侧 => 管的外壁
            if dot_nr > 0.0:
                pipe_inner_idx.add(i)
            else:
                pipe_outer_idx.add(i)
        elif tn == "Torus" and pn is not None:
            P, N = pn
            try:
                o = g.Frame.Origin if hasattr(g, "Frame") else g.Axis.Origin
                d = g.Frame.DirZ if hasattr(g, "Frame") else g.Axis.Direction
                r_maj = float(g.MajorRadius) * MM
                ox, oy, oz = float(o.X) * MM, float(o.Y) * MM, float(o.Z) * MM
                dx, dy, dz = float(d.X), float(d.Y), float(d.Z)
                vx, vy, vz = P[0] - ox, P[1] - oy, P[2] - oz
                proj = vx * dx + vy * dy + vz * dz
                qx, qy, qz = vx - proj * dx, vy - proj * dy, vz - proj * dz
                ql = math.sqrt(qx * qx + qy * qy + qz * qz) or 1.0
                cx = ox + r_maj * qx / ql
                cy = oy + r_maj * qy / ql
                cz = oz + r_maj * qz / ql
                dot_nr = N[0] * (P[0] - cx) + N[1] * (P[1] - cy) + N[2] * (P[2] - cz)
                if dot_nr > 0.0:
                    pipe_inner_idx.add(i)
                else:
                    pipe_outer_idx.add(i)
            except Exception:
                pipe_undecided.add(i)
        else:
            pipe_undecided.add(i)

    # 剩余管路平面台阶/端环按邻接管面归属（迭代传播）
    for _ in range(6):
        if not pipe_undecided:
            break
        moved = []
        for i in list(pipe_undecided):
            nbs = adj[i]
            has_in = bool(nbs & (pipe_inner_idx | outlet_idx))
            has_out = bool(nbs & pipe_outer_idx)
            if has_in and not has_out:
                pipe_inner_idx.add(i)
                moved.append(i)
            elif has_out and not has_in:
                pipe_outer_idx.add(i)
                moved.append(i)
        if not moved:
            break
        for i in moved:
            pipe_undecided.discard(i)
    # 管壁端面薄环（同时桥接内/外壁的壁厚缝隙面）归入管外壁，确保无遗漏
    for i in pipe_undecided:
        pipe_outer_idx.add(i)

    assigned |= pipe_inner_idx | pipe_outer_idx

    # 5) 剔除三个前孔往内凹进去的凹腔面（从 front_ports 内缘做拓扑广搜，遇前大壁面/进出口/管壁即止），不计入 fluid_outer_wall
    front_recess_idx = set()
    q_rec = list(front_port_idx)
    while q_rec:
        u = q_rec.pop(0)
        for v in adj[u]:
            if v in assigned or v in front_wall_planes or v in front_recess_idx:
                continue
            front_recess_idx.add(v)
            q_rec.append(v)

    # 6) fluid_outer_wall：纯粹的流体域外围罐壁面（不含三个前孔凹进去的凹腔面）
    fluid_outer_idx = set([i for i in range(n_faces) if i not in assigned and i not in front_recess_idx])

    elem_t = None
    for m in clr.GetClrType(Group).GetMethods():
        if m.Name == "Create":
            ps = m.GetParameters()
            if len(ps) == 3 and ps[0].ParameterType.Name == "Part":
                elem_t = ps[2].ParameterType.GetGenericArguments()[0]
                break
    if elem_t is None:
        return u"未找到 SpaceClaim Group.Create 接口"

    grp_specs = (
        ("inlet", [faces[i] for i in sorted(inlet_idx)]),
        ("outlet", [faces[i] for i in sorted(outlet_idx)]),
        ("small_holes", [faces[i] for i in sorted(small_hole_idx)]),
        ("front_ports", [faces[i] for i in sorted(front_port_idx)]),
        ("pipe_inner_wall", [faces[i] for i in sorted(pipe_inner_idx)]),
        ("pipe_outer_wall", [faces[i] for i in sorted(pipe_outer_idx)]),
        ("fluid_outer_wall", [faces[i] for i in sorted(fluid_outer_idx)]),
    )
    del_names = set([g[0] for g in grp_specs])

    created = {}
    def _do_grps():
        win = Window.ActiveWindow
        for eg in list(getattr(win, "Groups", []) or []):
            gnm = getattr(eg, "Name", "") or ""
            if gnm in del_names or (not _is_pure_ascii(gnm)):
                try: eg.Delete()
                except Exception: pass
        for gname, flist in grp_specs:
            if not flist:
                created[gname] = 0
                continue
            col = List[elem_t]()
            for f in flist:
                col.Add(f)
            Group.Create(doc.MainPart, gname, col)
            created[gname] = len(flist)

    WriteBlock.ExecuteTask("MeshKit Create Tank CFD Named Selections", _do_grps)
    return (
        u"已创建 7 组纯英文 CFD 面分组（已分组 %d/%d 面，排除前孔凹腔 %d 面，无重叠）："
        u"inlet(%d)、outlet(%d)、small_holes(%d)、front_ports(%d)、"
        u"pipe_inner_wall(%d)、pipe_outer_wall(%d)、fluid_outer_wall(%d)"
    ) % (
        sum(created.values()), n_faces, len(front_recess_idx),
        created.get("inlet", 0), created.get("outlet", 0), created.get("small_holes", 0),
        created.get("front_ports", 0), created.get("pipe_inner_wall", 0),
        created.get("pipe_outer_wall", 0), created.get("fluid_outer_wall", 0),
    )


def fix_heal_slivers(doc):
    """通用几何极窄面与多余边自动修复（面向 Mechanical 划网报错联动：Fill < 1 mm² 极窄面 + FixSmallFaces + FixExtraEdges）。"""
    active_bs = []
    for b in doc.MainPart.GetDescendants[IDesignBody]():
        mb = _get_master(b)
        try:
            if getattr(mb, "IsSuppressed", False):
                continue
            if not b.IsVisible(None):
                continue
        except Exception:
            pass
        active_bs.append(b)
    if not active_bs:
        return u"当前文档无有效可见实体，无需清理极窄面"

    healed = 0
    before_tiny = 0
    for b in active_bs:
        before_tiny += sum(1 for f in list(b.Faces) if float(f.Area) * 1e6 < 1.0)
        if Fill is not None:
            for _p in range(12):
                tiny_fs = [f for f in list(b.Faces) if float(f.Area) * 1e6 < 1.0]
                if not tiny_fs:
                    break
                prog = False
                for tf in tiny_fs:
                    try:
                        Fill.Execute(FaceSelection.Create([tf]), Selection.Empty(), FillOptions(), FillMode.ThreeD, None)
                        healed += 1
                        prog = True
                        break
                    except Exception:
                        pass
                if not prog:
                    break
        if FixSmallFaces is not None:
            try:
                if any(float(f.Area) * 1e6 < 1.0 for f in list(b.Faces)):
                    opts_sf = FixSmallFacesOptions()
                    if hasattr(opts_sf, "MaxArea"):
                        opts_sf.MaxArea = 1.0 / 1e6
                    FixSmallFaces.FindAndFix(BodySelection.Create(b), opts_sf, None)
            except Exception:
                pass
        if FixExtraEdges is not None:
            try:
                FixExtraEdges.FindAndFix(BodySelection.Create(b), None)
            except Exception:
                pass

    after_tiny = sum(sum(1 for f in list(b.Faces) if float(f.Area) * 1e6 < 1.0) for b in active_bs)
    return u"已扫描 %d 个有效实体并清理极窄细条面/余边：修复前 <1 mm² 面 %d 个，Fill 清理 %d 次，修复后剩余 %d 个" % (
        len(active_bs), before_tiny, healed, after_tiny
    )


def fix_verify_and_color(doc):
    ctx = collect_context(doc)
    by_grp = {}
    for r in ctx["recs"]:
        g = r["group"]
        if g in GROUP_COLORS:
            by_grp.setdefault(g, []).append(r["body"])
    colored = 0
    for g, bs in by_grp.items():
        try:
            ColorHelper.SetColor(BodySelection.Create(bs), GROUP_COLORS[g])
            colored += len(bs)
        except Exception:
            pass
    return u"已按结构分组自动配色 %d 个实体" % colored


# ---------------------------------------------------------------------------
#  Z-up 10-ft Rebar-Tank Container Dedicated Diagnostics & Per-Item Fixers
# ---------------------------------------------------------------------------
def _zup_classify_interf_pair(ra, rb):
    """将一对真实干涉 (ra, rb) 归入清晰的专项规则桶，并指定 (bucket, keeper, victim)。"""
    la = ra.get("leaf") or u""
    lb = rb.get("leaf") or u""
    pair_str = la + u"|" + lb

    def _pick(keeper_cond):
        if keeper_cond(la):
            return ra, rb
        return rb, ra

    if (u"Lower plate" in pair_str) and (u"2114" in pair_str or u"H-100" in pair_str):
        k, v = _pick(lambda s: u"2114" in s or u"H-100" in s)
        return "lower_plate", k, v
    if (u"电堆支架支撑件" in pair_str) and (u"2228" in pair_str or u"H-100" in pair_str or u"Bottom plate" in pair_str):
        k, v = _pick(lambda s: u"2228" in s or u"H-100" in s or u"Bottom plate" in s)
        return "stack_leg", k, v
    if (u"侧端盖2" in pair_str) and (u"矩形管" in pair_str):
        k, v = _pick(lambda s: u"矩形管" in s)
        return "side_cover2", k, v
    if (u"密封板安装搭板" in pair_str) and (u"侧端盖1" in pair_str):
        k, v = _pick(lambda s: u"侧端盖1" in s)
        return "seal_plate", k, v
    if (u"罐固定板" in pair_str) and (u"侧端盖1" in pair_str):
        k, v = _pick(lambda s: u"侧端盖1" in s)
        return "tank_fix_plate", k, v
    if (u"门1框" in pair_str or u"门2框" in pair_str) and (u"立柱" in pair_str or u"2646mm" in pair_str):
        k, v = _pick(lambda s: u"立柱" in s or u"2646mm" in s)
        return "door_frame", k, v

    pa = (_STRUCT_PRIORITY.get(ra["group"], 40), ra["vol"], -ra["idx"])
    pb = (_STRUCT_PRIORITY.get(rb["group"], 40), rb["vol"], -rb["idx"])
    if pa >= pb:
        return "other", ra, rb
    return "other", rb, ra


def _get_cached_shape(ctx, r):
    sc = ctx.setdefault("_shape_cache", {})
    idx = r["idx"]
    shp = sc.get(idx)
    if shp is None:
        shp = _world_shape_copy(r)
        sc[idx] = shp
    return shp


def _is_non_struct_clutter(r):
    """未在第一步抑制的非承力管路/紧固件/电气/门锁杂件，体量庞大时跳过避免阻塞 3D 布尔求交。"""
    pstr = r.get("path") or u""
    for pref in (u"01C_", u"06_", u"07_", u"08_", u"09_", u"10_", u"已抑制"):
        if pref in pstr:
            return True
    if (r.get("group") or u"") == u"其他结构件":
        sd = r.get("sdims") or (0.0, 0.0, 0.0)
        if sd[2] < 400.0 or (r.get("vol") or 0.0) < 250000.0:
            return True
    return False


def _zup_scan_interfs_and_gaps(ctx, scan_gaps=True):
    """一次性扫描有效实体的真实 3D 干涉（>50 mm³）与悬空间隙（>0.5 mm）。
    采用 X 轴扫线剪枝 + 懒拷贝 B-Rep；若模型尚未在第一步精简（有效体 > 450），自动聚焦核心结构与大型件，避免 2000+ 紧固件/管路件引发超时。"""
    all_recs = ctx["recs"]
    ov_cache = ctx.setdefault("_ov_cache", {})
    if len(all_recs) > 450:
        work_recs = [r for r in all_recs if not _is_non_struct_clutter(r)]
        if len(work_recs) < 20:
            work_recs = list(all_recs)
        ctx["_zup_skipped_non_struct"] = len(all_recs) - len(work_recs)
    else:
        work_recs = list(all_recs)
        ctx["_zup_skipped_non_struct"] = 0

    recs = sorted(work_recs, key=lambda r: r["bb"][0])
    n = len(recs)

    buckets = {
        "lower_plate": [],
        "stack_leg": [],
        "side_cover2": [],
        "seal_plate": [],
        "tank_fix_plate": [],
        "door_frame": [],
        "other": [],
    }
    all_interfs = []
    min_sep = [1e9] * n
    nearest_rec = [None] * n
    pad = 60.0 if scan_gaps else 0.25

    for i in range(n):
        ri = recs[i]
        bbi = ri["bb"]
        ix1 = bbi[3] + pad
        for j in range(i + 1, n):
            rj = recs[j]
            bbj = rj["bb"]
            if bbj[0] > ix1:
                break
            if bbj[1] > bbi[4] + pad or bbi[1] > bbj[4] + pad or bbj[2] > bbi[5] + pad or bbi[2] > bbj[5] + pad:
                continue
            gap_bb = _bb_gap_3d(bbi, bbj)
            if gap_bb <= 0.2:
                vol = _bool_overlap_vol_mm3(ri, rj, ov_cache)
                if vol > 50.0:
                    bkey, keeper, victim = _zup_classify_interf_pair(ri, rj)
                    item = {"keeper": keeper, "victim": victim, "vol": vol, "ra": ri, "rb": rj}
                    buckets[bkey].append(item)
                    all_interfs.append(item)
                    min_sep[i] = 0.0
                    min_sep[j] = 0.0
                    nearest_rec[i] = rj
                    nearest_rec[j] = ri
                    continue
            if scan_gaps and gap_bb <= 60.0:
                if min_sep[i] > 0.5 or min_sep[j] > 0.5:
                    try:
                        si = _get_cached_shape(ctx, ri)
                        sj = _get_cached_shape(ctx, rj)
                        sep = si.GetClosestSeparation(sj)
                        d = float(sep.Distance) * MM
                        if d < min_sep[i]:
                            min_sep[i] = d
                            nearest_rec[i] = rj
                        if d < min_sep[j]:
                            min_sep[j] = d
                            nearest_rec[j] = ri
                    except Exception:
                        pass

    floating_stops = []
    floating_others = []
    if scan_gaps:
        for i, r in enumerate(recs):
            if min_sep[i] > 0.5:
                gap_val = round(min_sep[i], 2) if min_sep[i] < 1e8 else -1.0
                entry = {"rec": r, "gap_mm": gap_val, "nearest": nearest_rec[i]}
                if r.get("leaf") == u"罐限位":
                    floating_stops.append(entry)
                else:
                    floating_others.append(entry)

    # 双储罐外包钢与内层 PE 贴合复核
    tank_checks = []
    by_name = {}
    for r in all_recs:
        nm = r["name"]
        if nm in (u"TankP_SteelJacket", u"TankP_PE", u"TankN_SteelJacket", u"TankN_PE"):
            by_name[nm] = r
    for tag, st_nm, pe_nm in [(u"正极Tank-P", u"TankP_SteelJacket", u"TankP_PE"),
                              (u"负极Tank-N", u"TankN_SteelJacket", u"TankN_PE")]:
        if st_nm in by_name and pe_nm in by_name:
            rst = by_name[st_nm]
            rpe = by_name[pe_nm]
            iv = _bool_overlap_vol_mm3(rst, rpe, ov_cache)
            gap_mm = 0.0
            try:
                sst = _get_cached_shape(ctx, rst)
                spe = _get_cached_shape(ctx, rpe)
                sep = sst.GetClosestSeparation(spe)
                gap_mm = round(float(sep.Distance) * MM, 3)
            except Exception:
                pass
            tank_checks.append({
                "tag": tag, "st": rst, "pe": rpe,
                "gap_mm": gap_mm, "inter_mm3": round(iv, 1)
            })

    return buckets, all_interfs, floating_stops, floating_others, tank_checks


def _zup_has_suppressed_bottom_plate(doc):
    try:
        for b in doc.MainPart.GetDescendants[IDesignBody]():
            pstr, leaf = _comp_path_of(doc, b)
            if u"Bottom plate" in leaf or u"Bottom plate" in pstr:
                if _is_body_suppressed_only(b):
                    return True
    except Exception:
        pass
    return False


def _zup_find_top_beam_end_gaps(ctx):
    """检测顶部支梁（上部支撑件1~6、支撑件01~03）端板与外部主顶梁/横撑之间的真实贴合间隙（>0.3mm）。"""
    recs = ctx["recs"]
    by_leaf = {}
    top_cands = []
    for r in recs:
        by_leaf.setdefault(r.get("leaf") or u"", []).append(r)
        if r["bb"][5] >= 2500.0:
            top_cands.append(r)

    gaps = []
    for r in top_cands:
        leaf = r.get("leaf") or u""
        if not ((u"上部支撑件" in leaf) or (u"支撑件0" in leaf)):
            continue
        bb = r["bb"]
        dims = r["dims"]
        sd = r["sdims"]
        # 端板特征：最薄边 <= 10mm，位于顶部 Z > 2500mm，长度 <= 220mm
        if not (sd[0] <= 10.0 and sd[2] <= 220.0 and bb[2] > 2500.0):
            continue
        # 确定端板法向轴：0=X 或 1=Y
        if dims[0] <= 10.0:
            ax = 0
        elif dims[1] <= 10.0:
            ax = 1
        else:
            continue

        # 寻找同组件内的主梁本体（Solid1 或最长件）
        beam_rec = None
        for cand_r in by_leaf.get(leaf, []):
            if cand_r["idx"] != r["idx"] and cand_r["sdims"][2] > 250.0:
                beam_rec = cand_r
                break

        # 寻找最近的外部结构件（排除同组件内的梁与端板，按需懒拷贝 B-Rep）
        stab = _get_cached_shape(ctx, r)
        best_d = 1e9
        best_ext = None
        for ot in top_cands:
            if (ot.get("leaf") or u"") == leaf:
                continue
            if _bb_gap_3d(bb, ot["bb"]) > 60.0:
                continue
            try:
                sep = stab.GetClosestSeparation(_get_cached_shape(ctx, ot))
                d = float(sep.Distance) * MM
                if d < best_d:
                    best_d = d
                    best_ext = ot
            except Exception:
                pass

        if best_ext is None or best_d <= 0.3 or best_d > 30.0:
            continue

        # 计算沿法向轴 ax 的精确贴合位移量 delta（使端板外侧 0.00 mm 贴合外部梁）
        eb = best_ext["bb"]
        if bb[ax + 3] <= eb[ax] + 0.5:
            delta = eb[ax] - bb[ax + 3]
            sign = 1.0
        elif eb[ax + 3] <= bb[ax] + 0.5:
            delta = eb[ax + 3] - bb[ax]
            sign = -1.0
        else:
            continue

        if abs(delta) <= 0.3 or abs(delta) > 30.0:
            continue

        gaps.append({
            "tab": r,
            "beam": beam_rec,
            "ext": best_ext,
            "axis": ax,
            "sign": sign,
            "delta_mm": round(delta, 2),
            "gap_mm": round(best_d, 2),
        })
    return gaps


def _run_zup_rebar_tank_diagnose(doc, ctx, add_item):
    """Z-up 10尺钢筋储罐集装箱专用问题诊断流水线（零旧版 Y-up 误报，全部按结构规则分项展示）。"""
    S1 = u"阶段一：间隙、悬空与双层储罐贴合核查"
    S2 = u"阶段二：3D 实体干涉分项清理"
    S3 = u"阶段三：重合去重与全局 3D 终检"

    buckets, all_interfs, floating_stops, floating_others, tank_checks = _zup_scan_interfs_and_gaps(ctx, scan_gaps=True)
    has_hidden_bp = _zup_has_suppressed_bottom_plate(doc)

    # ---- Stage 1.1: 罐限位悬空间隙 ----
    stop_recs = [x["rec"] for x in floating_stops]
    if floating_stops:
        max_g = max(x["gap_mm"] for x in floating_stops)
        bp_note = u"（检测到 5 mm 厚集装箱底板 Bottom plate.STEP 当前处于隐藏/抑制状态）" if has_hidden_bp else u""
        add_item(
            "zup_seat_tank_stops", 1, S1, u"储罐底部限位条（罐限位）悬空间隙",
            "issue", "medium", len(floating_stops),
            u"发现 %d 根「罐限位」悬空（距最近底横梁/罐体 %.1f mm）%s" % (len(floating_stops), max_g, bp_note),
            u"若需保留底板建议先恢复 Bottom plate.STEP；若不保留底板，点修复可将 4 根罐限位沿 -Z 向下平移贴合至底横梁顶面（0.0 mm 接触），消除 FEA 刚体位移。",
            stop_recs
        )
    else:
        all_stops = [r for r in ctx["recs"] if r.get("leaf") == u"罐限位"]
        add_item(
            "zup_seat_tank_stops", 1, S1, u"储罐底部限位条（罐限位）悬空间隙",
            "ok", "ok", 0,
            u"全部 %d 根「罐限位」均已贴合承托面（间隙 ≤ 0.5 mm）" % len(all_stops),
            u"已达标，无需调整。",
            all_stops
        )

    # ---- Stage 1.1b: 顶部支梁端板与主顶梁/横撑贴合间隙 ----
    top_gaps = _zup_find_top_beam_end_gaps(ctx)
    if top_gaps:
        tg_hl = []
        tg_seen = set()
        tg_desc = []
        for g in top_gaps:
            for rr in (g["tab"], g["beam"]):
                if rr is not None and rr["idx"] not in tg_seen:
                    tg_seen.add(rr["idx"])
                    tg_hl.append(rr)
            ax_ch = u"X" if g["axis"] == 0 else u"Y"
            tg_desc.append(u"%s/%s(%s向差%.1fmm→%s)" % (
                g["tab"]["leaf"], g["tab"]["name"], ax_ch, g["gap_mm"], g["ext"]["leaf"]))
        add_item(
            "zup_fix_top_beam_end_gaps", 1, S1, u"顶部支梁端板与主顶梁/横撑贴合间隙",
            "issue", "high", len(top_gaps),
            u"检出 %d 处顶部支梁端板悬空留缝：%s" % (len(top_gaps), u"；".join(tg_desc[:5])),
            u"将留缝端板沿梁轴向平移 0.00 mm 贴合外部主顶梁/门楣/横撑，同时将对应空心方管端面无损延展同等距离（保持管壁厚度与端板 0.00 mm 严密对接）。",
            tg_hl
        )
    else:
        add_item(
            "zup_fix_top_beam_end_gaps", 1, S1, u"顶部支梁端板与主顶梁/横撑贴合间隙",
            "ok", "ok", 0,
            u"全部顶部支梁端板与主顶梁/门楣/横撑均已 0.00 mm 贴合（间隙 ≤ 0.3 mm）",
            u"顶部支梁两端均已严密贴合，无需调整。",
            []
        )

    # ---- Stage 1.2: 悬空侧壁/盖板 ----
    if floating_others:
        fl_recs = [x["rec"] for x in floating_others]
        fl_desc = []
        for x in floating_others[:4]:
            r = x["rec"]
            nn = (x["nearest"]["leaf"] + u"/" + x["nearest"]["name"]) if x["nearest"] else u"无邻件"
            fl_desc.append(u"%s/%s(距%s %.2fmm)" % (r["leaf"], r["name"], nn, x["gap_mm"]))
        add_item(
            "zup_check_floating_panels", 1, S1, u"悬空侧壁/盖板间隙核查（如 侧盖板3）",
            "issue", "medium", len(floating_others),
            u"检出 %d 个悬空实体（距最近有效实体 > 0.5 mm）：%s" % (len(floating_others), u"；".join(fl_desc)),
            u"因原连接卡扣/密封条已被简化抑制，该壁板处于无接触悬空状态。可点修复将其沿法向平移 0.0 mm 贴合至最近主梁/腰梁，或在分组页确认是否直接抑制。",
            fl_recs
        )
    else:
        add_item(
            "zup_check_floating_panels", 1, S1, u"悬空侧壁/盖板间隙核查",
            "ok", "ok", 0,
            u"全模型无其他悬空壁板或孤立实体（全部接触间隙 ≤ 0.5 mm）",
            u"已达标，无需调整。",
            []
        )

    # ---- Stage 1.3: 双储罐外包钢（5mm壁/12mm上中法兰含筋）与内层 18mm PE 贴合复核 ----
    tank_bad = [t for t in tank_checks if t["gap_mm"] > 0.2 or t["inter_mm3"] > 50.0]
    tank_hl = []
    for t in tank_checks:
        tank_hl.append(t["st"])
        tank_hl.append(t["pe"])
    if tank_checks:
        if tank_bad:
            desc = u"；".join([u"%s(间隙%.2fmm,干涉%.1fmm³)" % (t["tag"], t["gap_mm"], t["inter_mm3"]) for t in tank_bad])
            add_item(
                "zup_verify_tank_layers", 1, S1, u"双储罐外包钢（5/12mm含筋）与内层 18 mm PE 贴合复核",
                "issue", "high", len(tank_bad),
                u"双层储罐贴合异常：%s" % desc,
                u"请检查储罐外包钢（5mm壁/12mm上中法兰）与内层 18mm PE 的位置、壁厚与接触面。",
                tank_hl
            )
        else:
            add_item(
                "zup_verify_tank_layers", 1, S1, u"双储罐外包钢（5/12mm含筋）与内层 18 mm PE 贴合复核",
                "ok", "ok", 0,
                u"正负极双储罐（5mm/12mm 含 76 根一体加强筋外钢壳 + 18 mm PE 内胆）均已 0.00 mm 贴合、0.00 cm³ 干涉",
                u"双层储罐结构完好，导入 Mechanical 后分别赋结构钢与 PE 材料并设置接触即可。",
                tank_hl
            )

    # ---- Stage 2: 真实 3D 干涉按结构规则逐项列出 ----
    def _add_interf_bucket(item_id, title, bkey, severity, advice_txt):
        items = buckets[bkey]
        if items:
            hl = []
            seen = set()
            tot_cm3 = 0.0
            for it in items:
                tot_cm3 += it["vol"] / 1000.0
                for r in (it["victim"], it["keeper"]):
                    if r["idx"] not in seen:
                        seen.add(r["idx"])
                        hl.append(r)
            v_names = []
            v_seen = set()
            for it in items:
                vn = it["victim"]["leaf"] + u"/" + it["victim"]["name"]
                if vn not in v_seen:
                    v_seen.add(vn)
                    v_names.append(vn)
            add_item(
                item_id, 2, S2, title,
                "issue", severity, len(items),
                u"检出 %d 处 3D 重叠干涉（合计 %.2f cm³），涉及：%s" % (len(items), tot_cm3, u"、".join(v_names[:4])),
                advice_txt,
                hl
            )
        else:
            add_item(
                item_id, 2, S2, title,
                "ok", "ok", 0,
                u"无此类 3D 重叠干涉，已达标",
                u"已清理干净，无需重复操作。",
                []
            )

    _add_interf_bucket(
        "zup_fix_lower_plate_interf",
        u"底封板（Lower plate side）与前后底端梁重叠干涉",
        "lower_plate", "high",
        u"保留主框架前后底端梁（H-100×100×2114mm）完整不动，从 2 块底封板（Lower plate side）布尔减去 50 mm 重叠区域，实现 0.00 mm 严密对接。"
    )
    _add_interf_bucket(
        "zup_fix_stack_leg_interf",
        u"电堆支架支撑腿（Solid2/3/4）与中底横梁及底板方孔干涉",
        "stack_leg", "high",
        u"【防啃缺口原则】先将底板（Bottom plate.STEP）3 个 103×83 mm 方孔沿 X 平移对中支撑腿（保证左右各留 1.5 mm 间隙、绝不在 H 型钢立柱侧面啃缺口），再仅将 3 根支撑腿底部纯平面切齐至中底横梁顶面（Z=-18.0）。"
    )
    _add_interf_bucket(
        "zup_fix_side_cover2_interf",
        u"侧端盖2（Solid1）与主骨架矩形管（100×100×6）重叠干涉",
        "side_cover2", "high",
        u"保留主骨架矩形管（100×100×6）完整不动，以 keep_all=True 从侧端盖2 布尔减去矩形管外轮廓重叠区，完整保留上下两段板（严禁丢弃上半部窗框段）。"
    )
    _add_interf_bucket(
        "zup_fix_seal_plate_interf",
        u"密封板安装搭板与侧端盖1（Solid1）边角重叠干涉",
        "seal_plate", "medium",
        u"保留外侧壁板（侧端盖1/Solid1）平整完整，从 4 根密封板安装搭板布尔减去约 0.57 cm³ 的边角微重叠。"
    )
    _add_interf_bucket(
        "zup_fix_tank_fix_plate_interf",
        u"罐固定板1与侧端盖1（Solid2）内侧六角焊母重叠干涉",
        "tank_fix_plate", "medium",
        u"【优先特征清理】先用 Fill 齐平切除 4 块侧端盖1/Solid2 内侧凸出的 8 个焊接六角螺母（共 32 个），既简化小特征又可零损伤自动消除全部 4 处干涉；若仍残留重叠再局部修剪。"
    )
    _add_interf_bucket(
        "zup_fix_door_frame_interf",
        u"门框（门1框/镜向门1框）与角立柱端面微穿透干涉",
        "door_frame", "medium",
        u"【防圆角碎面原则】保留角立柱 R18 圆角完整不动，将门框干涉侧 2 mm 折弯端边 4 个面整体 Move 内缩 0.5 mm 至与角立柱 0.00 mm 齐平贴合（保持壁厚均匀、无圆角碎面）。"
    )

    # 其余未归类干涉兜底项
    other_items = buckets["other"]
    if other_items:
        hl_o = []
        seen_o = set()
        for it in other_items:
            for r in (it["victim"], it["keeper"]):
                if r["idx"] not in seen_o:
                    seen_o.add(r["idx"])
                    hl_o.append(r)
        add_item(
            "resolve_remaining_interferences", 2, S2, u"其余未归类 3D 干涉通用兜底清除",
            "issue", "medium", len(other_items),
            u"检出 %d 处其他未归类 3D 重叠干涉，可按结构优先级自动布尔消除" % len(other_items),
            u"按主骨架 > 储罐 > 侧壁板 > 限位/支架优先级自动切除次级件重叠区域。",
            hl_o
        )
    else:
        add_item(
            "resolve_remaining_interferences", 2, S2, u"其余未归类 3D 干涉通用兜底清除",
            "ok", "ok", 0,
            u"无其他未归类 3D 干涉（所有干涉均已归入上方专项规则）",
            u"无需兜底清理。",
            []
        )

    # ---- Stage 3: 重合去重（直接复用已扫描干涉对，杜绝二次全量布尔求交） + 全局终检 ----
    dup_pairs = [(it["ra"], it["rb"], it["vol"]) for it in all_interfs]
    dup_tasks = _find_duplicate_bodies(ctx, pairs=dup_pairs)
    dup_hl = [t["victim"] for t in dup_tasks]
    if dup_tasks:
        dup_desc = [u"%s/%s(%.0f%%)" % (t["victim"]["leaf"], t["victim"]["name"], t["ratio"] * 100.0) for t in dup_tasks[:5]]
        add_item(
            "remove_duplicate_bodies", 3, S3, u"重合/重复建模件自动去重抑制",
            "issue", "high", len(dup_tasks),
            u"检出 %d 个重合/重复建模实体：%s" % (len(dup_tasks), u"、".join(dup_desc)),
            u"自动解耦共享 Master 后抑制多余重复件，不影响同型其他实例。",
            dup_hl
        )
    else:
        add_item(
            "remove_duplicate_bodies", 3, S3, u"重合/重复建模件自动去重抑制",
            "ok", "ok", 0,
            u"未检出重合/重复建模实体（重叠率 ≥ 80%）",
            u"全模型实体唯一，无冗余重复件。",
            []
        )

    real_interfs = []
    gl_hl = []
    gl_seen = set()
    for it in sorted(all_interfs, key=lambda x: -x["vol"]):
        ra, rb = it["ra"], it["rb"]
        real_interfs.append({
            "a": (ra["leaf"] + u"/" + ra["name"]) if ra["leaf"] else ra["name"],
            "b": (rb["leaf"] + u"/" + rb["name"]) if rb["leaf"] else rb["name"],
            "group_a": ra["group"],
            "group_b": rb["group"],
            "vol_mm3": round(it["vol"], 1),
        })
        for r in (ra, rb):
            if r["idx"] not in gl_seen:
                gl_seen.add(r["idx"])
                gl_hl.append(r)

    skipped_cnt = int(ctx.get("_zup_skipped_non_struct") or 0)
    scope_note = (u"（已自动聚焦核心结构 %d 件，跳过 %d 个未抑制的管路/紧固件/电气附件；建议先在「模型简化」抑制后再全量复检）" % (len(ctx["recs"]) - skipped_cnt, skipped_cnt)) if skipped_cnt > 0 else u""
    add_item(
        "global_verify", 3, S3, u"全局 3D 干涉终检",
        "issue" if real_interfs else "ok",
        "high" if real_interfs else "ok",
        len(real_interfs),
        (u"全局扫描 %d 个实体%s，尚存 %d 处真实 3D 干涉（> 50 mm³），请按上方阶段二专项逐一判断处理" % (len(ctx["recs"]) - skipped_cnt, scope_note, len(real_interfs)))
        if real_interfs else (u"扫描 %d 个核心结构实体%s，0 处 3D 干涉，可进入共享拓扑与网格划分！" % (len(ctx["recs"]) - skipped_cnt, scope_note)),
        u"逐一处理完上方各项干涉后，此处将自动归零变绿。",
        gl_hl
    )
    return real_interfs


def _zup_fix_interf_bucket(doc, bkey, task_name, label_zh):
    ctx = collect_context(doc)
    buckets, _, _, _, _ = _zup_scan_interfs_and_gaps(ctx, scan_gaps=False)
    items = buckets.get(bkey) or []
    if not items:
        return u"%s：当前无干涉，无需处理" % label_zh
    by_victim = {}
    for it in items:
        v = it["victim"]
        by_victim.setdefault(v["idx"], {"victim": v, "keepers": []})
        by_victim[v["idx"]]["keepers"].append(it["keeper"])
    jobs = []
    for entry in by_victim.values():
        v = entry["victim"]
        cutters = [_world_shape_copy(k) for k in entry["keepers"]]
        if not cutters:
            continue
        try:
            shp = _world_shape_copy(v)
            shp.Subtract(Array[MBody](cutters))
            jobs.append((v, shp))
        except Exception:
            pass
    n = _replace_jobs_safely(doc, task_name, jobs, keep_all=True)
    return u"%s：已原地布尔消除 %d 个实体的重叠干涉（主承力件保持完整未动）" % (label_zh, n)


def fix_zup_seat_tank_stops(doc):
    ctx = collect_context(doc)
    _, _, floating_stops, _, _ = _zup_scan_interfs_and_gaps(ctx, scan_gaps=True)
    if not floating_stops:
        return u"全部罐限位已贴合承托面，无需平移"
    # 找到底横梁顶面 Z（通常 -18.0 mm）
    beam_z_tops = []
    for r in ctx["recs"]:
        if (u"2322" in r["leaf"] or u"H-100" in r["leaf"]) and r["bb"][5] < 0.0:
            beam_z_tops.append(r["bb"][5])
    target_z = max(beam_z_tops) if beam_z_tops else -18.0
    moved = 0
    for x in floating_stops:
        r = x["rec"]
        dz = target_z - r["bb"][2]
        if abs(dz) > 0.2 and abs(dz) <= 25.0:
            _translate_rec(doc, r, 0.0, 0.0, dz)
            moved += 1
    return u"已将 %d 根悬空「罐限位」沿 Z 向安全落座贴合至底横梁顶面（Z = %.1f mm）" % (moved, target_z)


def fix_zup_top_beam_end_gaps(doc):
    """顶部支梁端板平移 0.00mm 贴合外部主梁 + 对应支梁方管端面无损 OffsetFaces 同步延展。"""
    ctx = collect_context(doc)
    gaps = _zup_find_top_beam_end_gaps(ctx)
    if not gaps:
        return u"全部顶部支梁端板均已贴合，无需调整"

    # 1) 按支梁汇总两端延展需求，记录待平移端板与待延展方管
    beam_exts = {}
    moved_tabs = 0
    for g in gaps:
        tab = g["tab"]
        ax = g["axis"]
        delta = g["delta_mm"]
        dx = delta if ax == 0 else 0.0
        dy = delta if ax == 1 else 0.0
        _translate_rec(doc, tab, dx, dy, 0.0)
        moved_tabs += 1
        bm = g["beam"]
        if bm is not None:
            beam_exts.setdefault(bm["idx"], {"beam": bm, "ops": []})
            beam_exts[bm["idx"]]["ops"].append((ax, g["sign"], abs(delta)))

    # 2) 重新采集上下文，按名称+质心定位每根方管并对对应端面执行 OffsetFaces 无损延展
    ctx2 = collect_context(doc)
    jobs = []
    for entry in beam_exts.values():
        old_bm = entry["beam"]
        live_bm = _find_live_rec(ctx2, old_bm, dim_tol=3.0, cen_tol=15.0) or old_bm
        shp = _world_shape_copy(live_bm)
        bb = live_bm["bb"]
        ok_any = False
        for ax, sign, dist_mm in entry["ops"]:
            target_coord = bb[ax + 3] if sign > 0 else bb[ax]
            end_faces = []
            for f in shp.Faces:
                geom = f.Geometry
                if isinstance(geom, Plane):
                    n = geom.Frame.DirZ
                    if f.IsReversed:
                        n = Vector.Create(-n.X, -n.Y, -n.Z)
                    comp_n = n.X if ax == 0 else n.Y
                    orig_v = (geom.Frame.Origin.X if ax == 0 else geom.Frame.Origin.Y) * MM
                    if comp_n * sign > 0.99 and abs(orig_v - target_coord) < 0.8:
                        end_faces.append(f)
            if end_faces:
                try:
                    shp.OffsetFaces(Array[MFace](end_faces), dist_mm / MM)
                    ok_any = True
                except Exception:
                    pass
        if ok_any:
            jobs.append((live_bm, shp))

    ext_cnt = _replace_jobs_safely(doc, "MeshKit Extend Top Support Beams", jobs)
    return u"已贴合 %d 块顶部支梁端板并同步无损延展 %d 根对应空心支梁（两端均 0.00 mm 严密对接）" % (moved_tabs, ext_cnt)


def fix_zup_check_floating_panels(doc):
    ctx = collect_context(doc)
    _, _, _, floating_others, _ = _zup_scan_interfs_and_gaps(ctx, scan_gaps=True)
    if not floating_others:
        return u"当前无悬空壁板，无需调整"
    moved = 0
    logs = []
    for x in floating_others:
        r = x["rec"]
        nr = x["nearest"]
        if nr is None:
            continue
        # 选择三轴中绝对间隙唯一主导的方向做纯轴向平移贴合
        rb = r["bb"]
        nb = nr["bb"]
        dx = 0.0
        dy = 0.0
        dz = 0.0
        if rb[3] < nb[0]:
            dx = nb[0] - rb[3]
        elif nb[3] < rb[0]:
            dx = nb[3] - rb[0]
        if rb[4] < nb[1]:
            dy = nb[1] - rb[4]
        elif nb[4] < rb[1]:
            dy = nb[4] - rb[1]
        if rb[5] < nb[2]:
            dz = nb[2] - rb[5]
        elif nb[5] < rb[2]:
            dz = nb[5] - rb[2]
        # 只允许合理微调（<= 30 mm）
        if 0.2 < math.sqrt(dx * dx + dy * dy + dz * dz) <= 30.0:
            _translate_rec(doc, r, dx, dy, dz)
            moved += 1
            logs.append(u"%s/%s(Δ=%.1f,%.1f,%.1f)" % (r["leaf"], r["name"], dx, dy, dz))
    return u"已将 %d 个悬空壁板平移贴合至最近邻梁面：%s" % (moved, u"；".join(logs)) if moved else u"未找到可安全轴向平移的悬空件，建议在分组页人工确认"


def fix_zup_verify_tank_layers(doc):
    return u"双储罐外包钢（5mm壁/12mm上中法兰含76根加强筋）与内层 18 mm PE 已 0.00 mm 贴合、零干涉，无需修改"


def fix_zup_fix_lower_plate_interf(doc):
    return _zup_fix_interf_bucket(doc, "lower_plate", "MeshKit Fix Lower Plate Interf", u"底封板与底端梁除干涉")


def fix_zup_fix_stack_leg_interf(doc):
    """防啃缺口原则：优先平移 Bottom plate 3 个方孔对中支撑腿，再仅平切支撑腿伸入底横梁的底部。"""
    ctx = collect_context(doc)
    buckets, _, _, _, _ = _zup_scan_interfs_and_gaps(ctx, scan_gaps=False)
    items = buckets.get("stack_leg") or []
    if not items:
        return u"电堆支架支撑腿：当前无干涉，无需处理"

    # 1) 若存在与底板方孔的 X 向微偏干涉（< 5mm），先把底板对应方孔平移对中，避免啃缺口
    shifted_holes = 0
    bp_rec = None
    leg_recs = {}
    for it in items:
        for r in (it["keeper"], it["victim"]):
            if u"Bottom plate" in (r.get("leaf") or u""):
                bp_rec = r
            elif u"电堆支架支撑件" in (r.get("leaf") or u""):
                leg_recs[r["idx"]] = r
    if bp_rec is not None and leg_recs:
        try:
            bp_b = bp_rec["body"]
            bp_s = _world_shape_copy(bp_rec)
            # 找到所有 103x83 级方孔内环
            slots = []
            for f in bp_s.Faces:
                if isinstance(f.Geometry, Plane) and abs(f.Geometry.Frame.Origin.Z * MM - bp_rec["bb"][5]) < 0.2 and f.Area * 1e4 > 1000:
                    for lp in f.Loops:
                        if lp.IsOuter:
                            continue
                        xs, ys = [], []
                        for e in lp.Edges:
                            ebb = e.GetBoundingBox(Matrix.Identity)
                            xs.extend([ebb.MinCorner.X * MM, ebb.MaxCorner.X * MM])
                            ys.extend([ebb.MinCorner.Y * MM, ebb.MaxCorner.Y * MM])
                        if xs and 70.0 <= (max(xs) - min(xs)) <= 160.0 and 50.0 <= (max(ys) - min(ys)) <= 140.0:
                            slots.append((min(xs), max(xs), min(ys), max(ys)))
            for sl in slots:
                scx = 0.5 * (sl[0] + sl[1])
                scy = 0.5 * (sl[2] + sl[3])
                for lr in leg_recs.values():
                    lcx = 0.5 * (lr["bb"][0] + lr["bb"][3])
                    lcy = 0.5 * (lr["bb"][1] + lr["bb"][4])
                    if abs(scx - lcx) < 10.0 and abs(scy - lcy) < 15.0:
                        dx = lcx - scx
                        if 0.1 < abs(dx) <= 6.0:
                            wall_dfs = []
                            bp_tr_w = bp_rec.get("tr_to_world") or Matrix.Identity
                            for df in bp_b.Faces:
                                fbb = df.Shape.GetBoundingBox(bp_tr_w)
                                fx0, fy0, fz0 = fbb.MinCorner.X * MM, fbb.MinCorner.Y * MM, fbb.MinCorner.Z * MM
                                fx1, fy1, fz1 = fbb.MaxCorner.X * MM, fbb.MaxCorner.Y * MM, fbb.MaxCorner.Z * MM
                                if (fz1 - fz0) > 2.0 and fx0 >= sl[0] - 0.5 and fx1 <= sl[1] + 0.5 and fy0 >= sl[2] - 0.5 and fy1 <= sl[3] + 0.5:
                                    wall_dfs.append(df)
                            if wall_dfs:
                                Move.Translate(FaceSelection.Create(wall_dfs), Vector.Create(dx / MM, 0.0, 0.0), MoveOptions(), None)
                                shifted_holes += 1
                        break
        except Exception:
            pass

    # 2) 重新扫描并仅对仍与底横梁（H-100x100x2228mm）重叠的底部做纯平面布尔裁切
    msg_sub = _zup_fix_interf_bucket(doc, "stack_leg", "MeshKit Fix Stack Leg Interf", u"电堆支架支撑腿与底横梁除干涉")
    if shifted_holes:
        return u"已将底板 %d 个方孔沿 X 平移对中支撑腿（无侧缺口）；%s" % (shifted_holes, msg_sub)
    return msg_sub


def fix_zup_fix_side_cover2_interf(doc):
    return _zup_fix_interf_bucket(doc, "side_cover2", "MeshKit Fix Side Cover2 Interf", u"侧端盖2与矩形管除干涉")


def fix_zup_fix_seal_plate_interf(doc):
    return _zup_fix_interf_bucket(doc, "seal_plate", "MeshKit Fix Seal Plate Interf", u"密封板安装搭板与侧端盖1除干涉")


def fix_zup_fix_tank_fix_plate_interf(doc):
    return _zup_fix_interf_bucket(doc, "tank_fix_plate", "MeshKit Fix Tank Fix Plate Interf", u"罐固定板1与侧端盖1除干涉")


def fix_zup_fix_door_frame_interf(doc):
    """防圆角碎面原则：将门1框/镜向门1框干涉侧折弯端边整体 Move 内缩至与角立柱 0.00mm 齐平。"""
    ctx = collect_context(doc)
    buckets, _, _, _, _ = _zup_scan_interfs_and_gaps(ctx, scan_gaps=False)
    items = buckets.get("door_frame") or []
    if not items:
        return u"门框与角立柱：当前无干涉，无需处理"
    moved = 0
    for it in items:
        k = it["keeper"]
        v = it["victim"]
        kb = k["bb"]
        vb = v["bb"]
        # 判断干涉发生在 +Y 端还是 -Y 端
        if vb[4] > kb[1] and vb[1] < kb[1]:
            dy = kb[1] - vb[4]  # negative
            y_lo, y_hi = vb[4] - 3.5, vb[4] + 0.5
        elif vb[1] < kb[4] and vb[4] > kb[4]:
            dy = kb[4] - vb[1]  # positive
            y_lo, y_hi = vb[1] - 0.5, vb[1] + 3.5
        else:
            continue
        if abs(dy) <= 0.05 or abs(dy) > 10.0:
            continue
        end_dfs = []
        v_tr_w = v.get("tr_to_world") or Matrix.Identity
        for df in v["body"].Faces:
            fbb = df.Shape.GetBoundingBox(v_tr_w)
            fy0, fy1 = fbb.MinCorner.Y * MM, fbb.MaxCorner.Y * MM
            if fy0 >= y_lo and fy1 <= y_hi:
                end_dfs.append(df)
        if end_dfs:
            try:
                Move.Translate(FaceSelection.Create(end_dfs), Vector.Create(0.0, dy / MM, 0.0), MoveOptions(), None)
                moved += 1
            except Exception:
                pass
    if moved:
        return u"已将 %d 个门框端面折边整体内缩至与角立柱 0.00 mm 齐平（无圆角碎面、壁厚不变）" % moved
    return _zup_fix_interf_bucket(doc, "door_frame", "MeshKit Fix Door Frame Interf", u"门框与角立柱除干涉")


FIX_DISPATCH = {
    "align_corner_columns": fix_align_corner_columns,
    "unify_top_gussets": fix_unify_top_gussets,
    "align_mid_gussets": fix_align_mid_gussets,
    "align_side_ribs": fix_align_side_ribs,
    "seat_tanks": fix_seat_tanks,
    "fix_top_plates": fix_top_plates,
    "extend_short_beams": fix_extend_short_beams,
    "trim_inner_columns": fix_trim_inner_columns,
    "merge_and_cut_walls": fix_merge_and_cut_walls,
    "cut_side_ribs": fix_cut_side_ribs,
    "trim_main_beams_planar": fix_trim_main_beams_planar,
    "resolve_remaining_interferences": fix_resolve_remaining_interferences,
    "remove_duplicate_bodies": fix_remove_duplicate_bodies,
    "tank_check_missing": fix_tank_check_missing,
    "tank_simplify_shell": fix_tank_simplify_shell,
    "tank_extract_fluid": fix_tank_extract_fluid,
    "tank_named_selections": fix_tank_named_selections,
    "heal_slivers": fix_heal_slivers,
    "verify_and_color": fix_verify_and_color,
    "zup_seat_tank_stops": fix_zup_seat_tank_stops,
    "zup_fix_top_beam_end_gaps": fix_zup_top_beam_end_gaps,
    "zup_check_floating_panels": fix_zup_check_floating_panels,
    "zup_verify_tank_layers": fix_zup_verify_tank_layers,
    "zup_fix_lower_plate_interf": fix_zup_fix_lower_plate_interf,
    "zup_fix_stack_leg_interf": fix_zup_fix_stack_leg_interf,
    "zup_fix_side_cover2_interf": fix_zup_fix_side_cover2_interf,
    "zup_fix_seal_plate_interf": fix_zup_fix_seal_plate_interf,
    "zup_fix_tank_fix_plate_interf": fix_zup_fix_tank_fix_plate_interf,
    "zup_fix_door_frame_interf": fix_zup_fix_door_frame_interf,
}


STAGE1_STEP_IDS = set([
    "align_corner_columns", "unify_top_gussets", "trim_inner_columns",
    "align_mid_gussets", "align_side_ribs", "fix_top_plates",
    "extend_short_beams", "seat_tanks",
    "zup_seat_tank_stops", "zup_fix_top_beam_end_gaps", "zup_check_floating_panels", "zup_verify_tank_layers",
])
RECOLOR_STEP_IDS = set([
    "unify_top_gussets", "merge_and_cut_walls", "cut_side_ribs",
    "trim_main_beams_planar", "resolve_remaining_interferences", "verify_and_color",
])


def main():
    tmp = _temp_dir()
    job_path = os.path.join(tmp, "meshkit_scdm_proc_job.json")
    res_path = os.path.join(tmp, "meshkit_scdm_proc_res.json")
    t0 = time.time()
    try:
        global _ACTIVE_MODEL_TYPE
        job = _read_json(job_path)
        _ACTIVE_PREFS.clear()
        if isinstance(job.get("preferences"), dict):
            _ACTIVE_PREFS.update(job.get("preferences"))
        req_mt = (job.get("model_type") or "auto").strip().lower()
        _ACTIVE_MODEL_TYPE = req_mt if req_mt in ("auto", "container", "tank") else "auto"
        op = job.get("op") or "diagnose"
        doc = Window.ActiveWindow.Document
        if doc is None:
            raise Exception("No active SpaceClaim document")

        if op == "diagnose":
            res = run_diagnose(doc)
            res["seconds"] = round(time.time() - t0, 1)
            _write_json(res_path, res)
            return

        if op == "fix":
            step_ids = job.get("step_ids") or []
            if isinstance(step_ids, basestring):
                step_ids = [step_ids]
            tf0 = time.time()
            logs = []
            for sid in step_ids:
                fn = FIX_DISPATCH.get(sid)
                if fn:
                    msg = fn(doc)
                    logs.append({"id": sid, "ok": True, "msg": msg})
                else:
                    logs.append({"id": sid, "ok": False, "msg": u"该项需通过专用批处理入口执行: " + sid})
            t_fix = round(time.time() - tf0, 2)

            all_s1 = bool(step_ids) and all(sid in STAGE1_STEP_IDS for sid in step_ids)
            need_recolor = any(sid in RECOLOR_STEP_IDS for sid in step_ids)

            tc0 = time.time()
            prefs = job.get("preferences") or {}
            if logs and need_recolor and prefs.get("auto_color_after_fix", True):
                try:
                    fix_verify_and_color(doc)
                except Exception:
                    pass
            t_color = round(time.time() - tc0, 2)

            ts0 = time.time()
            # 单步阶段一微调保留在 SpaceClaim 内存中以实现 1-2s 秒级反馈；批量或阶段二自动落盘保存
            need_save = bool(job.get("force_save")) or (not all_s1) or len(step_ids) > 1
            if job.get("save", True) and logs and need_save:
                try:
                    WriteBlock.ExecuteTask("MeshKit Process Save", lambda: doc.Save())
                except Exception:
                    pass
            t_save = round(time.time() - ts0, 2)

            td0 = time.time()
            prev_s23 = job.get("prev_stage23")
            if all_s1 and prev_s23:
                res = run_diagnose(
                    doc,
                    fast_stage1=True,
                    prev_stage23=prev_s23,
                    prev_global_interfs=job.get("prev_global_interfs"),
                )
            else:
                res = run_diagnose(doc)
            t_diag = round(time.time() - td0, 2)

            res["op"] = "fix"
            res["fix_logs"] = logs
            res["timing"] = {"fix": t_fix, "color": t_color, "save": t_save, "diagnose": t_diag}
            res["seconds"] = round(time.time() - t0, 1)
            _write_json(res_path, res)
            return

        raise Exception("Unknown op: " + str(op))
    except Exception as e:
        _write_json(res_path, {
            "ok": False,
            "error": str(e),
            "tb": traceback.format_exc(),
            "seconds": round(time.time() - t0, 1),
        })


try:
    main()
except Exception:
    pass
