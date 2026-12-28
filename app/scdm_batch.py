# -*- coding: utf-8 -*-
"""SpaceClaim 后台体检脚本（IronPython 2.7，命令行 /RunScript 调用）

    SpaceClaim.exe "<模型>" /RunScript="<安装目录>/app/scdm_batch.py"
        /Headless=True /ExitAfterScript=True /Splash=False

读取 %TEMP%/meshkit_scdm_job.json：
    {"op": "all|parts|symmetry|gaps|interference",
     "result": "<结果 json 路径>", "tol_mm": 1.0, "max_gap_mm": 3.0,
     "whitelist": ["其他"]}

只读；单位统一换算为 mm（SpaceClaim 内部单位是米）。
"""

import os
import re
import sys
import json
import time
import traceback

TEMP_DIR = os.environ.get("TEMP") or os.environ.get("TMP") or r"C:\Temp"
JOB_PATH = os.path.join(TEMP_DIR, "meshkit_scdm_job.json")
TRACE_PATH = os.path.join(TEMP_DIR, "meshkit_scdm_trace.log")
MM = 1000.0          # 米 -> 毫米
MM3 = 1e9            # 立方米 -> 立方毫米


def _trace(msg):
    try:
        f = open(TRACE_PATH, "a")
        f.write(u"%s %s\n" % (time.strftime("%H:%M:%S"), msg))
        f.close()
    except Exception:
        pass


def _read(path):
    try:
        import codecs
        f = codecs.open(path, "r", "utf-8")
        try:
            return json.load(f)
        finally:
            f.close()
    except Exception:
        try:
            f = open(path, "r")
            try:
                return json.load(f)
            finally:
                f.close()
        except Exception:
            return None


def _json_escape(s):
    out = [u'"']
    for ch in s:
        o = ord(ch)
        if ch == u'"':
            out.append(u'\\"')
        elif ch == u'\\':
            out.append(u'\\\\')
        elif ch == u'\b':
            out.append(u'\\b')
        elif ch == u'\f':
            out.append(u'\\f')
        elif ch == u'\n':
            out.append(u'\\n')
        elif ch == u'\r':
            out.append(u'\\r')
        elif ch == u'\t':
            out.append(u'\\t')
        elif o < 0x20 or o > 0x7E:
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
        return u"%d" % obj
    if isinstance(obj, float):
        if obj != obj or obj == float("inf") or obj == float("-inf"):
            return u"null"
        return u"%r" % obj
    if isinstance(obj, basestring):
        return _json_escape(u"%s" % obj)
    if isinstance(obj, (list, tuple)):
        return u"[" + u", ".join(_json_dumps_safe(x) for x in obj) + u"]"
    if isinstance(obj, dict):
        items = []
        for k, v in obj.items():
            items.append(_json_escape(u"%s" % k) + u": " + _json_dumps_safe(v))
        return u"{" + u", ".join(items) + u"}"
    return _json_escape(u"%s" % obj)


def _write(path, obj):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        try:
            os.makedirs(d)
        except Exception:
            pass
    data = _json_dumps_safe(obj).encode("ascii", "replace")
    tmp = path + ".tmp"
    f = open(tmp, "wb")
    try:
        f.write(data)
    finally:
        f.close()
    try:
        if os.path.isfile(path):
            os.remove(path)
    except Exception:
        pass
    os.rename(tmp, path)


def load_api():
    import clr
    from Microsoft.Win32 import Registry
    key = Registry.ClassesRoot.OpenSubKey("SpaceClaim.AnsysSCDM.221")
    ver = key.GetValue("Version") if key is not None else None
    root = (os.environ.get("AWP_ROOT221") or os.environ.get("AWP_ROOT")
            or r"D:\Program Files\ANSYS Inc\v221")
    scdm = os.path.join(root, "scdm")
    if scdm not in sys.path:
        sys.path.append(scdm)
    full = ("spaceclaim.api.v22, Version=22.1.%s.0, Culture=neutral, "
            "PublicKeyToken=7210645d4d5e3a39" % ver)
    try:
        clr.LoadAssemblyByName(full)
    except Exception:
        pass
    clr.AddReference(full)
    try:
        clr.LoadAssemblyFromFile("SpaceClaim.Api.V22.Scripting")
    except Exception:
        pass
    clr.AddReference("SpaceClaim.Api.V22.Scripting")
    from SpaceClaim.Api.V22 import Window, Document, DesignBody, WriteBlock
    from SpaceClaim.Api.V22.Geometry import (Matrix, Direction, Collision, Vector,
                                             Plane, Frame, Point, PointUV, RectangleProfile)
    from SpaceClaim.Api.V22.Modeler import Body as ModelerBody
    from SpaceClaim.Api.V22.Scripting.Selection import BodySelection, FaceSelection
    from SpaceClaim.Api.V22.Scripting.Commands import Combine, Move, ExtrudeFaces, DocumentOpen
    from SpaceClaim.Api.V22.Scripting.Commands.CommandOptions import MoveOptions, ExtrudeFaceOptions
    from SpaceClaim.Api.V22.Scripting.Helpers import ViewHelper, DocumentHelper
    from System import Array
    return {"Window": Window, "Document": Document, "DesignBody": DesignBody,
            "WriteBlock": WriteBlock, "Matrix": Matrix, "Vector": Vector,
            "Direction": Direction, "Collision": Collision,
            "Plane": Plane, "Frame": Frame, "Point": Point, "PointUV": PointUV,
            "RectangleProfile": RectangleProfile, "ModelerBody": ModelerBody,
            "BodySelection": BodySelection, "FaceSelection": FaceSelection,
            "Combine": Combine, "Move": Move, "MoveOptions": MoveOptions,
            "ExtrudeFaces": ExtrudeFaces, "ExtrudeFaceOptions": ExtrudeFaceOptions,
            "DocumentOpen": DocumentOpen, "DocumentHelper": DocumentHelper,
            "ViewHelper": ViewHelper, "Array": Array}


# ---------------------------------------------------------------- 遍历
def collect_bodies(part):
    out = []

    def _comp_name(c):
        try:
            v = c.GetName()
            if v:
                return u"%s" % v
        except Exception:
            pass
        try:
            v = c.Name
            if v:
                return u"%s" % v
        except Exception:
            pass
        try:
            if c.Content is not None:
                v = c.Content.Name
                if v:
                    return u"%s" % v
        except Exception:
            pass
        return u""

    def walk(p, path_parts, depth):
        if depth > 12:
            return
        try:
            comps = list(p.Components or [])
        except Exception:
            comps = []
        for c in comps:
            nm = _comp_name(c)
            if nm and (not path_parts or path_parts[-1] != nm):
                nxt = path_parts + [nm]
            else:
                nxt = path_parts
            try:
                walk(c.Content, nxt, depth + 1)
            except Exception:
                pass
        try:
            bs = list(p.Bodies or [])
        except Exception:
            bs = []
        pstr = u"/".join(path_parts)
        for b in bs:
            out.append((pstr, b))

    walk(part, [], 0)
    return out


def _body_is_suppressed(b):
    """以 SpaceClaim 界面真实的实例级 IsSuppressed 为准（避免已取消抑制但 Master.IsSuppressed 残留 True 导致误判）"""
    if hasattr(b, "IsSuppressed"):
        try:
            if bool(b.IsSuppressed):
                return True
        except Exception:
            pass
    else:
        try:
            m = getattr(b, "Master", None)
            if m is not None and hasattr(m, "IsSuppressed") and bool(m.IsSuppressed):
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
            if hasattr(p, "IsSuppressed") and bool(p.IsSuppressed):
                return True
        except Exception:
            pass
        cur = p
    return False


def body_info(path, b, api, idx=0, skip_suppressed=False):
    info = {"index": idx, "name": u"%s" % (b.Name or u""), "path": path}
    sup = _body_is_suppressed(b)
    info["suppressed"] = sup
    if sup and skip_suppressed:
        info["volume_mm3"] = None
        info["face_count"] = None
        info["dims"] = None
        info["center"] = None
        info["bbox"] = None
        return info
    try:
        info["volume_mm3"] = round(float(b.Shape.Volume) * MM3, 1)
    except Exception:
        info["volume_mm3"] = None
    try:
        info["face_count"] = len(list(b.Faces or []))
    except Exception:
        info["face_count"] = None
    bb = None
    err = None
    try:
        mat_id = api["Matrix"].Identity
        dir_cls = api["Direction"]
        mb = b.Master if hasattr(b, "Master") else b
        tr_m = b.TransformToMaster if hasattr(b, "TransformToMaster") else mat_id
        tr_w = tr_m.Inverse if tr_m != mat_id else mat_id
        is_axis = True
        if tr_w != mat_id:
            for d0 in (dir_cls.DirX, dir_cls.DirY, dir_cls.DirZ):
                dv = tr_w * d0
                if max(abs(float(dv.X)), abs(float(dv.Y)), abs(float(dv.Z))) < 0.9999:
                    is_axis = False
                    break
        if is_axis:
            box = mb.Shape.GetBoundingBox(tr_w)
        else:
            shp_w = mb.Shape.Copy()
            shp_w.Transform(tr_w)
            box = shp_w.GetBoundingBox(mat_id)
        corners = list(box.Corners)
        xs = [float(p.X) for p in corners]
        ys = [float(p.Y) for p in corners]
        zs = [float(p.Z) for p in corners]
        bb = {"min": [min(xs) * MM, min(ys) * MM, min(zs) * MM],
              "max": [max(xs) * MM, max(ys) * MM, max(zs) * MM]}
    except Exception:
        err = (u"%s" % traceback.format_exc())[-200:]
    if bb:
        def _nz(v):
            r = round(float(v), 2)
            return 0.0 if r == 0.0 else r
        info["dims"] = [_nz(bb["max"][i] - bb["min"][i]) for i in range(3)]
        info["center"] = [_nz((bb["max"][i] + bb["min"][i]) / 2.0) for i in range(3)]
        info["bbox"] = {"min": [_nz(v) for v in bb["min"]],
                        "max": [_nz(v) for v in bb["max"]]}
    else:
        info["dims"] = None
        info["center"] = None
        info["bbox"] = None
        info["bbox_error"] = err
    return info


def _suggest_group_action(dims, vol_mm3, avg_faces, sample_names):
    """按集装箱静力学受力原则给规格组打初步简化建议标签"""
    names_u = u" ".join(sample_names or []).upper()
    if u"CASTING" in names_u:
        return u"保留", u"角件（核心吊装/约束部位）"
    d = sorted(dims or [0.0, 0.0, 0.0])
    v = float(vol_mm3 or 0.0)
    f = float(avg_faces or 0.0)
    # 细圆棒/拉杆（直径 <= 8mm 且体积小）
    if d[0] <= 8.5 and d[1] <= 8.5 and v <= 50000.0:
        return u"建议抑制", u"细圆棒/销钉（非主承力）"
    # 紧固件、垫片、小薄片、小卡座/铰链座
    if d[2] <= 100.0 and v <= 40000.0:
        return u"建议抑制", u"小紧固件/垫片/小卡座"
    # 超大超高面数内部设备模块（>=500面且体积>=1e8 mm³）
    if f >= 500.0 and v >= 1e8:
        return u"待确认", u"超高面数大型模块（可用集中质量替代）"
    # 中小型附件/小板/小导轨
    if d[2] <= 350.0 and v <= 150000.0:
        return u"待确认", u"中小尺寸附件/小筋板（需确认是否传力）"
    return u"保留", u"主框架/承力梁柱或箱体板壳"


def _bbox_touch(a, b, tol=5.0):
    if not a or not b:
        return False
    for k in range(3):
        if max(a["min"][k] - b["max"][k], b["min"][k] - a["max"][k]) > tol:
            return False
    return True


def _classify_suppressed_part(it, overall_bbox):
    """对已抑制的体按几何特征细分归类，便于追溯与选择性恢复"""
    dims = it.get("dims")
    cen = it.get("center")
    if not dims or not cen or not overall_bbox:
        return u"已抑制 · 其他非承力附件"
    sd = sorted(dims)
    vol = float(it.get("volume_mm3") or 0.0)
    fc = int(it.get("face_count") or 0)
    ymin = overall_bbox["min"][1]
    ymax = overall_bbox["max"][1]
    y_rel = (cen[1] - ymin) / max(ymax - ymin, 1.0)

    # 1. 细圆棒 / 拉杆
    if sd[0] <= 8.5 and sd[1] <= 8.5 and sd[2] >= 200.0:
        return u"已抑制 · 细圆棒/拉杆"
    # 2. 紧固件（螺栓/螺母/垫片/销钉/小压片）
    if sd[2] <= 65.0 and vol <= 10000.0:
        return u"已抑制 · 紧固件(螺栓/螺母/垫片/销钉)"
    # 3. 小角码 / 铰链座 / 卡座
    if sd[2] <= 75.0 and vol <= 40000.0:
        return u"已抑制 · 小角码/铰链座/卡座"
    # 4. 顶部轻型外圈与转角（Y≈顶部的 20x40 细框 + 40x263x263 转角）
    if y_rel >= 0.90 and ((sd[0] <= 22.0 and sd[1] <= 42.0 and sd[2] >= 1500.0) or (
            35.0 <= sd[0] <= 45.0 and 240.0 <= sd[1] <= 280.0 and 240.0 <= sd[2] <= 280.0)):
        return u"已抑制 · 顶部轻型外圈与转角"
    # 5. 百叶窗 / 小窗内部件（叶片、内框、薄盖板/防尘网、防雨罩）
    if y_rel >= 0.78 and (
            (20.0 <= sd[0] <= 25.0 and 35.0 <= sd[1] <= 40.0 and 280.0 <= sd[2] <= 310.0) or
            (32.0 <= sd[0] <= 42.0 and 45.0 <= sd[1] <= 55.0 and 350.0 <= sd[2] <= 390.0) or
            (sd[0] <= 3.5 and sd[1] >= 220.0 and sd[2] >= 220.0) or
            (80.0 <= sd[0] <= 95.0 and 85.0 <= sd[1] <= 100.0 and 180.0 <= sd[2] <= 210.0) or
            (12.0 <= sd[0] <= 18.0 and 25.0 <= sd[1] <= 35.0 and 180.0 <= sd[2] <= 210.0)):
        return u"已抑制 · 百叶窗/小窗内部件"
    # 6. 轻型带孔槽轨 / 辅助托架（30x45 带孔槽轨、50x50 带孔长条、顶部辅助走道托架）
    if (sd[0] <= 55.0 and sd[1] <= 55.0 and sd[2] >= 800.0 and fc >= 25) or (
            sd[2] >= 500.0 and sd[0] <= 55.0 and y_rel >= 0.75):
        return u"已抑制 · 轻型带孔槽轨/辅助托架"
    # 7. 箱壁外挂附件 / 复杂小座 / 标牌
    return u"已抑制 · 箱壁外挂附件/小支架/标牌"


def _classify_container_part(it, overall_bbox, main_beams, tanks, panels, top_beam_y=None):
    """纯几何 + 空间位置 + 接触拓扑识别集装箱零件类别（不看体名）"""
    if it.get("suppressed"):
        return _classify_suppressed_part(it, overall_bbox)
    dims = it.get("dims")
    cen = it.get("center")
    bb = it.get("bbox")
    if not dims or not cen or not overall_bbox:
        return u"其他结构件"

    dx, dy, dz = dims[0], dims[1], dims[2]
    sd = sorted(dims)
    vol = float(it.get("volume_mm3") or 0.0)
    fc = int(it.get("face_count") or 0)
    ymin = overall_bbox["min"][1]
    ymax = overall_bbox["max"][1]
    xmin = overall_bbox["min"][0]
    xmax = overall_bbox["max"][0]
    zmin = overall_bbox["min"][2]
    zmax = overall_bbox["max"][2]
    h_span = max(ymax - ymin, 1.0)
    y_rel = (cen[1] - ymin) / h_span

    # 0. 紧固件与小五金（螺栓、螺母、垫片、销钉、卡箍、细拉杆 —— 优先分出，方便一键抑制）
    if (sd[0] <= 15.0 and sd[1] <= 15.0) or (sd[0] <= 5.0 and sd[2] <= 100.0):
        return u"紧固件与小五金（建议抑制）"
    if sd[2] <= 105.0 and sd[1] <= 65.0 and vol < 2.5e5:
        return u"紧固件与小五金（建议抑制）"

    # 1. 底板（超大薄平板位于底架附近，优先于储罐判断）
    if sd[0] <= 15.0 and sd[1] >= 1500.0 and sd[2] >= 5000.0 and y_rel <= 0.25:
        return u"底架 · 承重底板"

    # 2. 核心载荷 · 储罐（超大体积且非薄板，或直接紧贴储罐的未合并小块）
    if vol >= 1e8 and sd[0] >= 500.0 and sd[1] >= 1500.0 and sd[2] >= 2000.0:
        return u"核心载荷 · 储罐"
    if tanks and sd[2] <= 250.0 and fc <= 8 and vol >= 5e5:
        for tk in tanks:
            if _bbox_touch(bb, tk.get("bbox"), tol=5.0):
                return u"核心载荷 · 储罐附带件(待合并)"

    # 3. 主框架 · 8个角件（位于箱体8角附近、厚实铸件）
    near_x_end = (cen[0] - xmin) <= 450.0 or (xmax - cen[0]) <= 450.0
    near_y_end = (cen[1] - ymin) <= 350.0 or (ymax - cen[1]) <= 350.0
    near_z_end = (cen[2] - zmin) <= 350.0 or (zmax - cen[2]) <= 350.0
    if near_x_end and near_y_end and near_z_end and 100.0 <= sd[0] <= 150.0 and 150.0 <= sd[2] <= 260.0 and vol >= 1e6:
        return u"主框架 · 角件"

    # 4. 主框架 · 主纵梁（沿 X 超长主梁）
    if dx >= 6000.0 and sd[0] >= 60.0:
        return u"主框架 · 底/顶主纵梁"

    # 4b. 顶主纵梁以上附属结构（以顶主纵梁顶面为边界，其上方的框架、顶板、顶盖、上覆横梁与小件基本不需要）
    if top_beam_y is not None and bb["min"][1] >= (top_beam_y[1] - 5.0):
        return u"顶主纵梁以上 · 上覆框架/板/横梁（建议抑制）"

    # 5. 箱体板壳 · 波纹侧板 / 波纹端板 / 内部波纹隔板 / 竖向壁板 / 水平隔板（波纹板永远独立分组，横/竖壁板严格分开）
    bbox_vol = max(dx * dy * dz, 1.0)
    fill_ratio = vol / bbox_vol
    dist_x_wall = min(cen[0] - xmin, xmax - cen[0])
    dist_z_wall = min(cen[2] - zmin, zmax - cen[2])
    # 5a. 波纹侧板（左右 Z 外壁、波纹折弯深度 18~65mm、高面数与低包围盒填充率）
    if (dy >= 1500.0 and 18.0 <= dz <= 65.0 and dx >= 250.0
            and dist_z_wall <= 300.0 and fc >= 28 and 0.02 <= fill_ratio <= 0.25):
        return u"箱体板壳 · 波纹侧板"
    # 5b. 波纹端板（前后 X 端壁、波纹折弯深度 18~65mm、含端角窄波纹条）
    if (dy >= 1500.0 and 18.0 <= dx <= 65.0 and dz >= 250.0
            and dist_x_wall <= 300.0 and fc >= 28 and 0.02 <= fill_ratio <= 0.25):
        return u"箱体板壳 · 波纹端板"
    # 5c. 内部波纹隔板（箱内任意竖向波纹板：折弯波纹深度 18~65mm、高面数 >=28、低填充率 0.02~0.25）
    if (sd[0] <= 65.0 and sd[1] >= 500.0 and sd[2] >= 900.0
            and dy > 65.0 and 18.0 <= min(dx, dz) <= 65.0
            and fc >= 28 and 0.02 <= fill_ratio <= 0.25):
        return u"箱体板壳 · 内部波纹隔板"
    # 5d. 水平隔板/顶板/平台板（横放板件：厚度在 Y 向 dy <= 65mm，不与竖向壁板混放）
    if sd[0] <= 65.0 and sd[1] >= 500.0 and sd[2] >= 900.0 and dy <= 65.0:
        if y_rel >= 0.88:
            return u"箱体板壳 · 顶板/顶盖"
        return u"箱体板壳 · 水平隔板/平台板"
    # 5e. 竖向壁板/隔板（竖放平板壁板、中隔板、非波纹端板）
    if sd[0] <= 65.0 and sd[1] >= 500.0 and sd[2] >= 900.0:
        return u"箱体板壳 · 竖向壁板/隔板"

    # 6. 主框架 · 角柱 / 立柱（沿 Y 竖向长柱：紧贴箱体最外四角的为角柱，其余为立柱）
    if dy >= 1800.0 and sd[0] >= 100.0 and sd[1] >= 100.0:
        at_x_corner = (bb["min"][0] - xmin) <= 60.0 or (xmax - bb["max"][0]) <= 60.0
        at_z_corner = (bb["min"][2] - zmin) <= 60.0 or (zmax - bb["max"][2]) <= 60.0
        if at_x_corner and at_z_corner:
            return u"主框架 · 角柱"
        return u"主框架 · 立柱"

    # 6b. 侧墙 · 侧封板/竖筋（贴近左右外墙的竖向长条加强筋）
    if dy >= 1500.0 and sd[0] <= 80.0 and sd[1] <= 300.0 and near_z_end:
        return u"侧墙 · 侧封板/竖筋"

    # 7. 底架 · 底部垫板（紧贴最底面、规则小板）
    if (cen[1] - ymin) <= 50.0 and sd[0] <= 15.0 and sd[2] <= 300.0:
        return u"底架 · 底部垫板"

    # 8. 底架 · 底横梁（位于底部高度、沿 Z 横向梁）
    if y_rel <= 0.18 and dz >= 1200.0:
        return u"底架 · 底横梁"

    # 9. 主框架 · 端横梁 / 顶架 · 顶主纵梁间横梁 / 顶主纵梁下夹层横梁 / 次框架 · 次梁与撑杆
    if dz >= 1800.0 and near_x_end and sd[0] >= 60.0:
        return u"主框架 · 端横梁"
    if top_beam_y is not None:
        if dz >= 1200.0 and sd[0] >= 25.0 and bb["max"][1] >= (top_beam_y[0] + 10.0) and bb["min"][1] < (top_beam_y[1] - 5.0):
            return u"顶架 · 顶主纵梁间横梁"
        if y_rel >= 0.80 and dz >= 1200.0 and sd[0] >= 35.0 and bb["max"][1] < (top_beam_y[0] + 10.0):
            return u"顶架 · 顶主纵梁下夹层横梁"
    elif y_rel >= 0.82 and dz >= 1200.0 and sd[0] >= 35.0:
        return u"顶架 · 顶主纵梁间横梁"
    if sd[2] >= 600.0 and sd[0] >= 20.0 and sd[1] <= 160.0:
        return u"次框架 · 次梁/方管撑杆"

    # 10. 开孔外框 · 百叶窗/小窗外框（位于箱壁上部、仅贴波纹板且组成方框的条）
    if y_rel >= 0.72 and 180.0 <= sd[2] <= 450.0 and 40.0 <= sd[0] <= 60.0 and 80.0 <= sd[1] <= 110.0:
        return u"开孔外框 · 百叶窗/小窗外框"

    # 11. 节点加强与连接件（中大尺寸结构角板/三角肋，贴合主梁或位于顶/底角节点）
    touch_beams = 0
    for mb in main_beams:
        if mb is not it and _bbox_touch(bb, mb.get("bbox"), tol=5.0):
            touch_beams += 1
    if touch_beams >= 1 or (y_rel >= 0.85 and sd[2] <= 350.0):
        return u"连接与加强 · 节点角板/三角肋"

    return u"其他结构件"


def _is_corrugated_sheet(it):
    """判断单个实体是否为波纹板（折弯波纹深度 18~65mm、高面数 >=28、低包围盒填充率 0.02~0.25）"""
    dims = it.get("dims")
    if not dims:
        return False
    dx, dy, dz = dims[0], dims[1], dims[2]
    sd = sorted(dims)
    vol = float(it.get("volume_mm3") or 0.0)
    fc = int(it.get("face_count") or 0)
    fill_ratio = vol / max(dx * dy * dz, 1.0)
    if dy <= 65.0:
        return False
    if not (18.0 <= min(dx, dz) <= 65.0 and fc >= 28 and 0.02 <= fill_ratio <= 0.25):
        return False
    return (sd[1] >= 500.0 and sd[2] >= 900.0) or (dy >= 1500.0 and max(dx, dz) >= 250.0)


def _is_small_hardware(it, expanded=False):
    """紧固件与小五金判定（螺栓/螺母/垫片/销钉/细拉杆/小卡座/小连接码）"""
    dims = it.get("dims")
    if not dims:
        return False
    sd = sorted(dims)
    vol = float(it.get("volume_mm3") or 0.0)
    if (sd[0] <= 15.0 and sd[1] <= 15.0) or (sd[0] <= 5.0 and sd[2] <= 100.0):
        return True
    if sd[2] <= 105.0 and sd[1] <= 65.0 and vol < 2.5e5:
        return True
    if expanded and sd[2] <= 150.0 and sd[1] <= 80.0 and vol <= 2.5e5:
        return True
    return False


def _classify_rebar_tank_container_part(it):
    """针对「内部强化钢筋储罐 + 10尺集装箱结构位移分析」的精细14类结构分类（按真实装配路径与几何尺寸）"""
    pstr = it.get("path") or u""
    if not pstr:
        return None
    segs = [s for s in pstr.split(u"/") if s]
    if not segs:
        return None
    top = segs[0]
    l2 = segs[1] if len(segs) > 1 else u""
    l3 = segs[2] if len(segs) > 2 else u""
    leaf = segs[-1]
    dims = it.get("dims")
    has_dims = bool(dims and len(dims) == 3)
    sd = sorted([float(x) for x in (dims or [0.0, 0.0, 0.0])])
    maxL = sd[2]
    vol_cm3 = float(it.get("volume_mm3") or 0.0) / 1000.0

    # 分支 2（前置判定）：10 ft frame higher.STEP.STEP 无论位于顶层还是嵌套在总装/集装箱子组件下均可命中
    if u"10 ft frame higher.STEP.STEP" in segs:
        fidx = segs.index(u"10 ft frame higher.STEP.STEP")
        sub_segs = segs[fidx:]
        fl2 = sub_segs[1] if len(sub_segs) > 1 else u""
        fleaf = sub_segs[-1]

        if (u"密封垫" in fl2) or (u"packing" in fl2.lower()) or (u"密封垫" in fleaf) or (u"packing" in fleaf.lower()):
            return u"10_密封垫与橡胶垫（建议抑制）"

        if fl2 in (u"罐固定板1", u"镜向罐固定板1", u"罐限位", u"限位底座", u"密封板安装搭板", u"镜向密封板安装搭板"):
            if has_dims and (u"密封板安装搭板" in fl2) and maxL <= 25.0 and vol_cm3 <= 5.0:
                return u"09_门五金紧固件与销钉（建议抑制）"
            return u"02_必留 · 储罐限位与承托件"

        if fl2 in (u"电堆支架支撑件", u"电堆支架连接支架", u"镜向电堆支架连接支架", u"镜向镜向电堆支架连接支架"):
            return u"04_可选 · 上部电堆主支撑架"

        if fl2 in (u"百叶窗01", u"百叶窗02", u"XBC24010-K08-01_Fan plate", u"线束罩", u"线束出口盖板"):
            return u"08_风机百叶窗与外罩（建议抑制）"

        if fl2 in (u"Pin", u"Wiring support", u"门限位开关安装板组件", u"LS-73接地板",
                   u"顶盖-40GP-A_RKPC-R3_ASM_1_ASM_02_ToRKP_9-11-173.27_1_8",
                   u"支撑支架", u"支撑支架2"):
            return u"09_门五金紧固件与销钉（建议抑制）"

        if (fl2 in (u"Bottom plate.STEP", u"Lower plate", u"CORNER CASTING BL.STEP.STEP", u"CORNER CASTING BR.STEP.STEP",
                    u"门楣", u"H-100 x 100 x 2673mm.STEP", u"H-100 x 100 x 2114mm.STEP",
                    u"H-100 x 100 x 2228mm", u"矩形管100x100x6", u"100x50x5", u"70X50X5-1419")
            or fl2.startswith(u"_X2_65b97ba1_X0_")):
            if has_dims and (((u"2646mm立柱3" in fl2) and maxL <= 35.0 and vol_cm3 <= 5.0) or ((u"2819mm 腰梁" in fl2) and maxL <= 90.0 and vol_cm3 <= 30.0)):
                return u"09_门五金紧固件与销钉（建议抑制）"
            return u"03A_必留 · 集装箱主骨架梁柱"

        if fl2 == u"40GP-TR-01Q":
            return u"03D_必留 · 顶板框"

        if fl2 == u"EP-ZH-40GP-TR1A-ASM":
            if fleaf == u"顶板":
                return u"03C_必留 · 顶板"
            if fleaf == u"EP-ZH-40GP-R-01":
                # 前后 2 块 3mm 厚平顶盖板 (2260x375x3) 归入「顶板」，其余 8 根围框/转角归入「顶板框」
                if has_dims and sd[0] <= 6.0 and sd[1] >= 200.0:
                    return u"03C_必留 · 顶板"
                return u"03D_必留 · 顶板框"
            return u"09_门五金紧固件与销钉（建议抑制）"

        if fl2 in (u"侧端盖1", u"侧端盖2", u"侧端盖4", u"侧盖板1", u"侧盖板2", u"侧盖板2-2", u"侧盖板3",
                   u"侧盖板门框", u"百叶门框", u"F1", u"F2", u"风机口封板"):
            if has_dims and ((maxL < 50.0 and vol_cm3 < 15.0) or (fl2 == u"侧盖板3" and maxL <= 95.0 and vol_cm3 <= 25.0)):
                return u"09_门五金紧固件与销钉（建议抑制）"
            return u"03B_必留 · 集装箱侧壁板"

        if fl2 in (u"1000C4-V2Tpwer7UP2-DR2A-ASM", u"1000C4-V2Tpwer7UP2-DR2A-01-ASM",
                   u"门1总成", u"镜向门1总成", u"门2总成", u"门2镜像总成"):
            door_keys = (u"门7UP2-D-02B", u"门7UP2-D-01", u"门7UP2-D-03", u"小检修门门框",
                         u"门1板", u"镜向门1板", u"门2板", u"镜向门2板",
                         u"门1框", u"镜向门1框", u"门2框", u"镜向门2框")
            if any(k in fleaf for k in door_keys) and ((not has_dims) or maxL >= 120.0):
                return u"05B_可选 · 大门与侧门板框"
            return u"09_门五金紧固件与销钉（建议抑制）"

        return None

    # 分支 1：General_Assembly-20261123（储罐、管路、电气、风机及新版内部支架）
    if top == u"General_Assembly-20261123":
        if l2 == u"Pipeline_General_Assembly":
            if l3 in (u"Tank-P_Module", u"Tank-N_Module"):
                bname = (it.get("name") or u"")
                if u"PE" in bname:
                    return u"01A_必留 · 储罐内层PE壳体"
                if u"SteelJacket" in bname:
                    return u"01D_必留 · 储罐外层包钢壳体"
                if has_dims and maxL <= 30.0 and vol_cm3 <= 5.0:
                    return u"09_门五金紧固件与销钉（建议抑制）"
                if has_dims and sd[0] <= 20.0 and sd[1] <= 30.0 and sd[2] >= 200.0:
                    return u"01B_必留 · 储罐强化钢筋"
                if has_dims and vol_cm3 > 250.0 and vol_cm3 < 50000.0:
                    return u"01C_储罐接管与人孔接口（建议抑制）"
                return u"01D_必留 · 储罐外层包钢壳体"
            if l3 == u"Manhole cover":
                return u"01C_储罐接管与人孔接口（建议抑制）"
            if l3 in (u"接液盘-正极", u"接液盘-负极"):
                return u"02_必留 · 储罐限位与承托件"
            if l3 == u"Manhole Packing":
                return u"10_密封垫与橡胶垫（建议抑制）"
            return u"06_UPVC管路阀门与空壳设备（建议抑制）"

        if l2 == u"电气总装配":
            return u"07_电气柜端子与螺栓（建议抑制）"

        if l2 == u"Fan module":
            return u"08_风机百叶窗与外罩（建议抑制）"

        if l2 in (u"橡胶隔震垫", u"ZXBC24010_CEL spacer"):
            return u"10_密封垫与橡胶垫（建议抑制）"

        if l2 == u"软管接头" or (u"Saddle Band" in l2):
            return u"06_UPVC管路阀门与空壳设备（建议抑制）"

        if l2 == u"集装箱＋金属加工件":
            if l3 in (u"罐体侧限位支架", u"镜向罐体侧限位支架", u"罐上限位板1", u"密封板"):
                return u"02_必留 · 储罐限位与承托件"
            if l3 in (u"电堆支架1", u"电堆支架2", u"电堆固定件3", u"电堆固定件4", u"电堆固定件5"):
                return u"04_可选 · 上部电堆主支撑架"
            if l3 in (u"上部支撑件1", u"上部支撑件2", u"上部支撑件3", u"上部支撑件4", u"上部支撑件5", u"上部支撑件6",
                      u"支撑件01", u"支撑件02", u"支撑件03"):
                return u"05A_可选 · 顶部横撑"
            if l3 in (u"风扇装配1_1", u"XBC24010_Fan 02.STEP__X2_98108a2d_X0_"):
                return u"08_风机百叶窗与外罩（建议抑制）"
            return u"11_次级管卡与小支架（建议抑制）"

        return None

    return None


CAT_ELEC = u"电气与控制组件（建议抑制）"
CAT_PIPE = u"管路阀门与接口附件（建议抑制）"
CAT_FAN = u"风机百叶窗与门锁附件（建议抑制）"
CAT_GASK = u"密封垫与隔震胶垫（建议抑制）"
CAT_FAST = u"紧固件螺栓与小五金（建议抑制）"
CAT_SUB = u"次级小支架与非承力杂件（建议抑制）"
# 储罐接管法兰与人孔接口统一并入「管路阀门与接口附件」，避免同一处法兰接头（储罐侧法兰+垫片+管路法兰）拆成两组
CAT_TNOZ = CAT_PIPE

CAT_CORNER = u"核心边界 · 集装箱角件"
CAT_FRAME = u"主承力框架 · 梁柱与底板"
CAT_TANK = u"核心载荷 · 储罐本体与包钢壳"
CAT_SUPP = u"承力支架 · 储罐限位与电堆支撑"
CAT_WALL = u"箱体围护 · 侧壁板与门框"
CAT_ROOF = u"顶盖结构 · 顶板与顶板框（可选抑制）"
CAT_OTHER = u"其他待确认组件"

_GENERIC_PART_NAMES = set([
    u"", u"实体", u"固体", u"体", u"壳", u"块", u"面", u"中面",
    u"solid", u"body", u"part", u"surface", u"midsurface", u"曲面", u"表面",
    u"component", u"组件", u"零件", u"装配体", u"assembly", u"root",
    u"default", u"imported", u"object", u"mesh", u"sheet", u"shell",
])

_GENERIC_ROOT_RE = re.compile(
    r"(?i)^(实体|固体|体|壳体|曲面|表面|中面|零件|组件|装配体|solid|body|part|surface|midsurface|shell|sheet|component|imported|object|mesh)[\s_\-#]*\d*$"
)

_STEEL_PROFILE_KWS = (
    u"6728", u"706-", u"707-", u"11263", u"方管", u"矩形管", u"槽钢", u"角钢", u"工字钢", u"h型钢",
)


def _is_nonsemantic_name(tok):
    """判断清理后的名称是否为无语义通用名（固体1/Solid112）或中文STEP乱码名（___/____-___/____1/N）"""
    s = (tok or u"").strip()
    if not s:
        return True
    sl = s.lower()
    if sl in _GENERIC_PART_NAMES or _GENERIC_ROOT_RE.match(sl):
        return True
    # 剥离下划线、连字符、斜杠、括号、空白与数字后，若剩余有效字母/汉字不足 2 个，视为乱码/无语义名
    meaningful = re.sub(r"[\s_\-/\\\(\)\[\]\{\}<>0-9\.\,\+#\*×:]+", u"", s)
    if len(meaningful) < 2:
        return True
    return False


def _clean_family_token(raw):
    """标准化单个零件/组件名称，去除实例编号、镜像/阵列副本后缀与扩展名"""
    s = (raw or u"").strip()
    if not s:
        return u""
    # 去掉常见 CAD 扩展名与 SpaceClaim 自动后缀 __X2_xxxx_X0_
    s = re.sub(r"__X\d+_[0-9a-fA-F]+_X\d+_?", u"", s)
    s = re.sub(r"(?i)\.(step|stp|igs|iges|sldprt|sldasm|prt|asm|scdoc|x_t|sat)\b", u"", s)
    # 去掉前缀「镜向/镜像/Mirror」以使对称件归入同一家族
    s = re.sub(r"(?i)^(镜向|镜像|mirror[\s_\-]*)", u"", s)
    # 循环剥离尾部的实例序号：(1)、[2]、_01、-3、#4、空格+纯数字、Copy/副本
    for _ in range(4):
        ns = re.sub(r"(?i)(\s*[\(\[（【]\s*\d+\s*[\)\]）】]|\s*[_\-#]\s*\d+|\s+\d+|[\s_\-]*(copy|副本|实例|instance)\d*)$", u"", s).strip()
        if ns == s:
            break
        s = ns
    # 仅保留简短规范小写
    s = re.sub(r"\s+", u" ", s).strip()
    return s


def _norm_part_family(it):
    """提取稳定家族键：同家族零件必归同一组；无名纯「实体/固体」或STEP乱码名按几何三向尺寸归组，绝不混并无关实体"""
    path = (it.get("path") or u"").replace(u"\\", u"/")
    segs = [x.strip() for x in path.split(u"/") if x.strip()]
    top_seg = u""
    if len(segs) >= 2:
        # 若顶层是项目总装目录（如 钢筋储罐_xxx / General_Assembly），取第二层作为功能分区上下文
        s0 = segs[0]
        if len(segs) >= 3 and (u"总装" in s0 or u"assembly" in s0.lower() or u"储罐_" in s0 or u"集装箱" in s0):
            top_seg = segs[1]
        else:
            top_seg = s0
    elif len(segs) == 1:
        s0 = segs[0]
        if not (u"总装" in s0 or u"assembly" in s0.lower() or _is_nonsemantic_name(s0)):
            top_seg = s0

    raw_name = (it.get("name") or u"").strip()
    cand = _clean_family_token(raw_name)
    if _is_nonsemantic_name(cand):
        # 往父级路径回溯查找有意义的组件名
        cand = u""
        for seg in reversed(segs[:-1] if segs else []):
            t = _clean_family_token(seg)
            if not _is_nonsemantic_name(t):
                cand = t
                break

    dims = it.get("dims")
    if cand and not _is_nonsemantic_name(cand):
        cl = cand.lower()
        # 国标/通用型钢（方管/槽钢/工字钢）常被截成 13m 主纵梁与 100mm 短支耳，按长度档位分族避免跨尺度硬并
        if dims and len(dims) == 3 and _match_any_kw(cl, _STEEL_PROFILE_KWS):
            max_d = max([float(x) for x in dims])
            tier = u"L" if max_d >= 1500.0 else (u"M" if max_d >= 550.0 else u"S")
            return (top_seg.lower(), cl, tier)
        return (top_seg.lower(), cl)

    # 无名/乱码几何体：按 2mm 量化排序尺寸形成几何同族键（同尺寸必归同一组，绝不把 13m 梁与 20mm 卡子混为一族）
    if dims and len(dims) == 3:
        sd = sorted([float(x) for x in dims])
        q = tuple([int(round(v / 2.0) * 2) for v in sd])
        return (u"__dim__", q)
    return (u"__anon__", id(it))


def _match_any_kw(txt, kws):
    for kw in kws:
        if kw in txt:
            return True
    return False


_CORNER_CASTING_KWS = (
    u"角件", u"角块", u"顶角件", u"底角件", u"上角件", u"下角件",
    u"corner casting", u"corner fitting", u"corner block", u"iso corner", u"iso1161", u"iso 1161",
    u"casting_lb", u"casting_rb", u"casting_lt", u"casting_rt", u"casting_l", u"casting_r", u"_casting",
)


def _is_corner_casting_name(it):
    """强规则：只要零件名或最末两级组件名含角件/角块/Corner Casting，无论位于哪个目录都必须单独成组"""
    name_l = (it.get("name") or u"").strip().lower()
    path_raw = (it.get("path") or u"").replace(u"\\", u"/")
    segs = [s.strip().lower() for s in path_raw.split(u"/") if s.strip()]
    leaf_l = u"/".join(segs[-2:] + [name_l])
    return _match_any_kw(leaf_l, _CORNER_CASTING_KWS)


def _cluster_coords_1d(vals, tol=80.0):
    if not vals:
        return []
    sv = sorted(vals)
    clusters = [[sv[0]]]
    for v in sv[1:]:
        if abs(v - clusters[-1][-1]) <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / float(len(c)) for c in clusters]


def _detect_corner_casting_ids(infos):
    """无论角件藏在哪个装配目录、甚至完全无名纯「实体」，通过「语义 + 4/8角矩形点阵几何」双通道 100% 单独识别角件"""
    corner_ids = set()
    # 1) 语义通道：最高优先级，无视所在目录
    for it in infos:
        if _is_corner_casting_name(it):
            corner_ids.add(id(it))

    # 2) 几何通道：识别标准/非标集装箱角件块（约 118~178mm 铸钢块，4角或8角呈大跨度矩形角点分布，不受外挂风罩/空调影响）
    buckets = {}
    for it in infos:
        if id(it) in corner_ids:
            continue
        dims = it.get("dims")
        cen = it.get("center")
        if not dims or not cen:
            continue
        sd = sorted([float(x) for x in dims])
        vol = float(it.get("volume_mm3") or 0.0)
        bbv = max(sd[0] * sd[1] * sd[2], 1.0)
        fill = vol / bbv
        if 90.0 <= sd[0] <= 175.0 and 135.0 <= sd[1] <= 220.0 and 155.0 <= sd[2] <= 280.0 and vol >= 7.5e5 and 0.20 <= fill <= 0.92:
            q = (int(round(sd[0] / 6.0)), int(round(sd[1] / 6.0)), int(round(sd[2] / 6.0)))
            if q not in buckets:
                buckets[q] = []
            buckets[q].append(it)

    for q, cands in buckets.items():
        if len(cands) < 4 or len(cands) > 16:
            continue
        cx = _cluster_coords_1d([it["center"][0] for it in cands], tol=90.0)
        cy = _cluster_coords_1d([it["center"][1] for it in cands], tol=90.0)
        cz = _cluster_coords_1d([it["center"][2] for it in cands], tol=90.0)
        # 角件应集中在至多 2 层 X、2 层 Y、2 层 Z 的箱体角点上，且至少两向跨度 >= 1400mm
        if len(cx) <= 2 and len(cy) <= 2 and len(cz) <= 2:
            spans_c = [
                (cx[-1] - cx[0]) if len(cx) == 2 else 0.0,
                (cy[-1] - cy[0]) if len(cy) == 2 else 0.0,
                (cz[-1] - cz[0]) if len(cz) == 2 else 0.0,
            ]
            large_axes = sum(1 for sp in spans_c if sp >= 1400.0)
            if large_axes >= 2:
                for it in cands:
                    corner_ids.add(id(it))

    return corner_ids


def _semantic_classify_part(it):
    """第一层：基于装配路径与零件名称的工程语义分类（返回 (category, priority) 或 (None, 0)）"""
    if _is_corner_casting_name(it):
        return (CAT_CORNER, 110)
    name_raw = (it.get("name") or u"").strip()
    path_raw = (it.get("path") or u"").replace(u"\\", u"/")
    name_l = name_raw.lower()
    path_l = path_raw.lower()
    segs = [s.strip() for s in path_raw.split(u"/") if s.strip()]
    segs_l = [s.lower() for s in segs]

    # ---------- A0. 强零件语义直判（优先于非承力旧目录前缀，避免「触摸屏法兰板」「接线盒门板」「Manhole cover」被旧目录带偏） ----------
    _strong_elec_leaf = (
        u"触摸屏", u"触控屏", u"接线盒", u"控制柜", u"配电柜", u"配电箱", u"汇流箱",
        u"monitor", u"plc", u"hmi",
    )
    if _match_any_kw(name_l, _strong_elec_leaf):
        return (CAT_ELEC, 105)
    if _match_any_kw(name_l, (u"人孔", u"manhole")):
        return (CAT_TNOZ, 105)

    # ---------- A. 强语义：已知整理过的功能目录（严格前缀/明确目录名匹配，绝不误伤零件号子串） ----------
    _leaf_gask_kws = (
        u"密封垫", u"橡胶", u"隔震", u"减震", u"胶垫", u"垫圈", u"密封条", u"密封圈",
        u"gasket", u"rubber", u"spacer", u"o-ring", u"oring", u"damper", u"isolator", u"sealing",
    )
    for seg, sl in zip(segs, segs_l):
        if sl.startswith(u"01a_") or sl.startswith(u"01d_") or sl.startswith(u"01b_") or u"储罐内层" in sl or u"储罐外层" in sl or u"包钢壳体" in sl or u"强化钢筋" in sl:
            return (CAT_TANK, 100)
        if sl.startswith(u"01c_") or u"储罐接管" in sl or u"人孔接口" in sl:
            return (CAT_TNOZ, 100)
        if sl.startswith(u"02_") or u"储罐限位" in sl or u"承托件" in sl or (sl.startswith(u"04_") and (u"电堆" in sl or u"支撑" in sl)):
            return (CAT_SUPP, 100)
        if sl.startswith(u"03a_") or u"主骨架" in sl or u"主框架" in sl:
            return (CAT_FRAME, 100)
        if sl.startswith(u"03b_") or u"侧壁板" in sl or sl.startswith(u"05b_") or u"大门与侧门" in sl or u"门框与承力罩" in sl:
            return (CAT_WALL, 100)
        if sl.startswith(u"03c_") or sl.startswith(u"03d_") or sl.startswith(u"05a_") or u"顶板框" in sl or u"顶部横撑" in sl:
            return (CAT_ROOF, 100)
        if sl.startswith(u"06_") or u"管路阀门" in sl or u"泵阀" in sl:
            return (CAT_PIPE, 100)
        if sl.startswith(u"07_") or u"电气柜" in sl or u"电气总装" in sl or u"控制盒" in sl:
            return (CAT_ELEC, 100)
        if sl.startswith(u"08_") or u"风机百叶" in sl or u"门板门锁" in sl or u"fan module" in sl:
            return (CAT_FAN, 100)
        if sl.startswith(u"09_") or u"紧固件螺栓" in sl or u"紧固件与销钉" in sl or u"门五金" in sl:
            return (CAT_FAST, 100)
        if sl.startswith(u"10_") or u"次级支架密封垫" in sl:
            # 10_ 目录同时包含次级支架与橡胶隔震垫，按零件名精细拆分
            if _match_any_kw(name_l, _leaf_gask_kws):
                return (CAT_GASK, 100)
            return (CAT_SUB, 100)
        if sl.startswith(u"11_") or u"次级管卡" in sl or u"次级小支架" in sl or u"非承力杂件" in sl:
            return (CAT_SUB, 100)

    # ---------- B. 旧版 10ft 集装箱特定节点兼容 ----------
    if u"10 ft frame higher" in path_l:
        if any(k in path_l for k in (u"corner casting", u"corner fitting", u"角件")):
            return (CAT_CORNER, 110)
        if any(k in path_l for k in (u"corner post", u"bottom side rail", u"top side rail",
                                     u"bottom cross", u"floor", u"front bottom", u"rear sill", u"header",
                                     u"主纵梁", u"角柱", u"底横梁", u"底板")):
            return (CAT_FRAME, 95)
        if any(k in path_l for k in (u"roof", u"顶板")):
            return (CAT_ROOF, 95)
        if any(k in path_l for k in (u"hinge", u"lock", u"cam", u"handle", u"retainer", u"keeper", u"gasket",
                                     u"门锁", u"铰链", u"锁杆", u"密封")):
            return (CAT_FAN, 95)
        if any(k in path_l for k in (u"side panel", u"front panel", u"door", u"wall", u"侧板", u"门板", u"端板")):
            return (CAT_WALL, 95)

    # ---------- C. 通用跨模型工程语义关键词（先细颗粒特征，再泛化特征） ----------
    # 去掉总装顶层文件名噪音（例如模型名含「储罐」「集装箱」导致所有子零件误命中储罐/箱体）
    local_segs = segs[1:] if len(segs) >= 2 else segs
    local_l = (u"/".join(local_segs) + u"/" + name_raw).lower()
    # 仅取最末两级（组件名 + 体名）做最精准语义判别
    leaf_l = (u"/".join(segs[-2:]) + u"/" + name_raw).lower()

    # 1) 紧固件（高置信度，仅匹配明确紧固件词/紧固件国标号，绝不把 GB/T 6728 方管或 GB/T 707 槽钢误判为紧固件！）
    fast_kws = (
        u"螺栓", u"螺母", u"螺钉", u"螺丝", u"垫片", u"平垫", u"弹垫", u"销钉", u"铆钉", u"卡簧",
        u"紧固件", u"螺柱", u"牙条", u"抱箍螺丝", u"自攻",
        u"bolt", u"screw", u"washer", u"stud", u"rivet", u"fastener", u"circlip", u"dowel",
        u"gb/t 578", u"gb/t578", u"gb578", u"gb_578", u"gb/t 70", u"gb/t70", u"gb70",
        u"gb/t 617", u"gb/t617", u"gb617", u"gb/t 93", u"gb/t 95", u"gb/t 97",
        u"gb/t 818", u"gb/t 819", u"gb/t 898", u"gb/t 119",
        u"din9", u"din125", u"din127", u"iso4014", u"iso4017", u"iso4032", u"iso7089",
    )
    if _match_any_kw(leaf_l, fast_kws) or re.search(r"(^|[\s_\-/])(nut|pin|m[3-9]|m1[0-9]|m2[0-4])([\s_\-/x×]|$)", leaf_l):
        return (CAT_FAST, 90)

    # 2) 密封垫与隔震胶垫
    gask_kws = (
        u"密封垫", u"橡胶垫", u"隔震垫", u"减震垫", u"胶垫", u"硅胶垫", u"四氟垫", u"垫圈",
        u"o型圈", u"密封圈", u"密封条", u"隔热垫", u"绝缘垫",
        u"gasket", u"rubber", u"spacer", u"o-ring", u"oring", u"damper", u"isolator", u"sealing",
    )
    if _match_any_kw(leaf_l, gask_kws):
        return (CAT_GASK, 88)

    # 3) 储罐接管与人孔附件（先于泛管路）
    tnoz_kws = (
        u"人孔", u"接管", u"视镜", u"液位口", u"排空口", u"进液口", u"出液口", u"溢流口", u"呼吸阀口",
        u"manhole", u"nozzle", u"sight glass",
    )
    if _match_any_kw(local_l, tnoz_kws):
        return (CAT_TNOZ, 88)

    # 4) 次级小支架/管卡（先于管路和主支架，防止「U型管支架」「管夹」误进管路或承力主支架）
    sub_kws = (
        u"u型管支架", u"管卡", u"管夹", u"管箍", u"抱箍", u"线槽", u"桥架", u"扎带", u"卡扣", u"卡座",
        u"铭牌", u"标牌", u"指示牌", u"警示", u"护套", u"端盖", u"封头小", u"装饰", u"小支架", u"仪表架",
        u"saddle band", u"pipe clamp", u"u-bolt", u"cable tray", u"clip", u"nameplate", u"label",
    )
    if _match_any_kw(local_l, sub_kws):
        return (CAT_SUB, 86)

    # 5) 电气与控制组件（注意：绝不把集装箱型号代码 1000C4 / 40GP / 10FT 误判为电气！）
    elec_kws = (
        u"电气", u"电控", u"控制柜", u"配电柜", u"配电箱", u"接线盒", u"控制盒", u"汇流箱", u"端子",
        u"断路器", u"接触器", u"继电器", u"空开", u"开关", u"按钮", u"急停", u"指示灯", u"报警",
        u"传感器", u"变送器", u"液位计", u"压力表", u"流量计", u"温度计", u"仪表", u"显示器", u"触摸屏",
        u"电缆", u"线束", u"导轨", u"母排", u"铜排", u"逆变器", u"pcs", u"bms", u"ems", u"plc", u"hmi",
        u"ups", u"电源", u"变压器", u"电抗器", u"电容", u"电阻", u"熔断器", u"照明", u"灯具", u"插座",
        u"消防", u"烟感", u"温感", u"摄像头", u"监控", u"空调", u"冷水机", u"换热器控制",
        u"electrical", u"cabinet", u"enclosure", u"junction", u"terminal", u"breaker", u"relay",
        u"sensor", u"meter", u"gauge", u"monitor", u"screen", u"display", u"cable", u"wire", u"harness",
        u"busbar", u"inverter", u"converter", u"transformer", u"switch", u"lamp", u"light", u"alarm",
        u"detector", u"control box", u"din rail",
    )
    if _match_any_kw(local_l, elec_kws):
        return (CAT_ELEC, 86)

    # 6) 风机、百叶窗与门锁附件
    fan_kws = (
        u"风机", u"风扇", u"排风扇", u"百叶", u"风口", u"风阀", u"风罩", u"防雨罩", u"过滤网", u"防尘网",
        u"门锁", u"锁杆", u"锁具", u"锁座", u"铰链", u"合页", u"门把手", u"拉手", u"门挡", u"闭门器",
        u"fan", u"blower", u"louver", u"louvre", u"grille", u"vent", u"hood", u"shutter",
        u"hinge", u"latch", u"cam lock", u"lock rod", u"handle", u"door stop",
    )
    if _match_any_kw(local_l, fan_kws):
        return (CAT_FAN, 86)

    # 7) 管路、阀门与泵阀设备
    pipe_kws = (
        u"upvc", u"pvc", u"pph", u"pvdf", u"u型管", u"管路", u"管道", u"水管", u"气管", u"液管",
        u"弯头", u"三通", u"四通", u"大小头", u"异径", u"法兰", u"活接", u"由壬", u"接头", u"软管",
        u"波纹管", u"阀门", u"球阀", u"蝶阀", u"止回阀", u"闸阀", u"截止阀", u"电磁阀", u"安全阀",
        u"隔膜阀", u"排污阀", u"放空阀", u"循环泵", u"磁力泵", u"隔膜泵", u"水泵", u"泵体", u"泵组",
        u"过滤器", u"换热器", u"板换", u"集液管", u"分液管", u"管件",
        u"pipe", u"tube", u"elbow", u"tee", u"flange", u"valve", u"pump", u"hose", u"manifold",
        u"coupling", u"union", u"reducer", u"fitting", u"nipple", u"strainer", u"filter", u"exchanger",
    )
    if _match_any_kw(local_l, pipe_kws):
        return (CAT_PIPE, 85)

    # 8) 核心承力：储罐本体与包钢壳
    tank_kws = (
        u"储罐体", u"罐体", u"电解液罐", u"pe壳", u"包钢壳", u"储罐内", u"储罐外", u"主储罐", u"强化钢筋",
        u"tank shell", u"tank body", u"main tank", u"vessel", u"rebar",
    )
    if _match_any_kw(leaf_l, tank_kws):
        return (CAT_TANK, 85)

    # 9) 承力支架：储罐限位与电堆支撑
    supp_kws = (
        u"罐限位", u"限位支架", u"限位板", u"限位块", u"电堆支架", u"电堆固定", u"电堆架", u"电堆底座",
        u"主支撑", u"承重架", u"承托", u"鞍座", u"储罐座", u"支撑架", u"设备支架", u"电池架", u"机架",
        u"stack frame", u"stack support", u"tank support", u"cradle", u"saddle", u"pedestal",
        u"battery rack", u"equipment rack",
    )
    if _match_any_kw(local_l, supp_kws):
        return (CAT_SUPP, 84)

    # 10) 主承力框架：梁柱与底板（角件已单独成组）
    frame_kws = (
        u"主骨架", u"主框架", u"主梁", u"纵梁", u"底横梁", u"端横梁", u"角柱", u"立柱",
        u"承重底板", u"底架", u"底座框架", u"底梁", u"门槛梁", u"门眉", u"工字钢", u"槽钢", u"h型钢",
        u"corner post", u"side rail", u"cross member", u"bottom beam", u"floor plate",
        u"main frame", u"base frame", u"column", u"i-beam", u"h-beam",
    )
    if _match_any_kw(local_l, frame_kws):
        return (CAT_FRAME, 84)

    # 11) 顶盖结构：顶板与顶板框（可选抑制）
    roof_kws = (
        u"顶板", u"顶盖", u"顶框", u"顶部横撑", u"顶横梁", u"上顶",
        u"roof", u"top panel", u"ceiling",
    )
    if _match_any_kw(local_l, roof_kws):
        return (CAT_ROOF, 82)

    # 12) 箱体围护：侧壁板与门框
    wall_kws = (
        u"侧壁板", u"侧板", u"端板", u"波纹板", u"大门", u"侧门", u"门板", u"门框", u"围板", u"隔断板",
        u"side panel", u"end wall", u"corrugated", u"door frame", u"door panel", u"wall panel",
    )
    if _match_any_kw(local_l, wall_kws):
        return (CAT_WALL, 82)

    return (None, 0)


def _geometry_classify_container_part(it, overall_bbox, up_axis, long_axis, short_axis):
    """第二层：无明确名称时的纯几何工程兜底分类（同时兼容 Y-up / Z-up 任意集装箱坐标系）"""
    dims = it.get("dims")
    cen = it.get("center")
    bb = it.get("bbox")
    if not dims or not cen or not bb:
        return CAT_OTHER

    sd = sorted([float(x) for x in dims])
    vol = float(it.get("volume_mm3") or 0.0)
    bmin = overall_bbox["min"]
    bmax = overall_bbox["max"]
    span_u = max(bmax[up_axis] - bmin[up_axis], 1.0)
    span_l = max(bmax[long_axis] - bmin[long_axis], 1.0)
    span_s = max(bmax[short_axis] - bmin[short_axis], 1.0)
    max_span = max(span_u, span_l, span_s, 1.0)

    # 1) 紧固件与微小五金
    if _is_small_hardware(it, expanded=True):
        return CAT_FAST

    # 2) 大型储罐/核心重载本体
    if vol >= 8e7 and sd[0] >= 450.0 and sd[1] >= 1200.0 and sd[2] >= 1500.0:
        return CAT_TANK

    # 3) 八角角件（位于整箱八个外角附近、100~280mm 厚实铸钢方体 -> 单独成组）
    near_u_end = (cen[up_axis] - bmin[up_axis]) <= 360.0 or (bmax[up_axis] - cen[up_axis]) <= 360.0
    near_l_end = (cen[long_axis] - bmin[long_axis]) <= 460.0 or (bmax[long_axis] - cen[long_axis]) <= 460.0
    near_s_end = (cen[short_axis] - bmin[short_axis]) <= 460.0 or (bmax[short_axis] - cen[short_axis]) <= 460.0
    if near_u_end and near_l_end and near_s_end and 95.0 <= sd[0] <= 180.0 and 140.0 <= sd[2] <= 290.0 and vol >= 8e5:
        return CAT_CORNER

    # 4) 波纹板、中面壳体或大面积箱体围护板/顶板/底板
    is_shell_mid = (vol <= 1.0 and sd[2] >= 500.0 and sd[1] >= 250.0)
    near_top = (bmax[up_axis] - bb["max"][up_axis]) <= 280.0 and dims[up_axis] <= 280.0
    near_bot = (bb["min"][up_axis] - bmin[up_axis]) <= 280.0 and dims[up_axis] <= 280.0
    near_side = (
        ((bb["min"][short_axis] - bmin[short_axis]) <= 260.0 or (bmax[short_axis] - bb["max"][short_axis]) <= 260.0)
        and dims[short_axis] <= 260.0
    )
    near_end = (
        ((bb["min"][long_axis] - bmin[long_axis]) <= 260.0 or (bmax[long_axis] - bb["max"][long_axis]) <= 260.0)
        and dims[long_axis] <= 260.0
    )

    # 底板/承重钢板（含实心钢板与零体积中面）
    if near_bot and sd[0] <= 120.0 and sd[1] >= 0.40 * span_s and sd[2] >= 0.35 * span_l:
        return CAT_FRAME
    # 顶板/顶盖板
    if near_top and sd[0] <= 140.0 and sd[1] >= 0.35 * span_s and sd[2] >= 0.35 * span_l:
        return CAT_ROOF
    # 波纹侧壁/端壁板与隔断波纹中面（兼容 96~130mm 深波纹板与零体积 Midsurface 壳体）
    if is_shell_mid:
        if near_top:
            return CAT_ROOF
        if near_bot:
            return CAT_FRAME
        return CAT_WALL
    if (_is_corrugated_sheet(it) or (sd[0] <= 130.0 and sd[1] >= 750.0 and sd[2] >= 1300.0)) and (near_side or near_end):
        return CAT_WALL

    # 5) 主承力梁柱（长纵梁、外角柱、门框/主立柱、底横梁与端横梁）
    is_long_beam = (sd[2] >= max(1600.0, 0.45 * max_span) and sd[0] >= 24.0 and sd[1] <= 420.0)
    is_struct_col = (dims[up_axis] >= 0.60 * span_u and sd[0] >= 35.0 and sd[1] <= 320.0)
    is_bottom_cross = (near_bot and sd[2] >= 0.60 * span_s and sd[0] >= 24.0 and sd[1] <= 320.0)
    is_end_cross = (near_end and sd[2] >= 0.65 * span_s and sd[0] >= 35.0 and sd[1] <= 320.0)
    if is_long_beam or is_struct_col or is_bottom_cross or is_end_cross:
        return CAT_FRAME

    # 6) 顶部横撑/顶框架梁
    if near_top and sd[2] >= 0.45 * span_s and sd[0] >= 20.0 and sd[1] <= 260.0:
        return CAT_ROOF

    # 7) 内部中型以上承力支架/槽钢/方管/大托板/中大型板件
    if (sd[2] >= 550.0 and sd[1] >= 40.0 and vol >= 4e5) or (sd[2] >= 1200.0 and sd[1] >= 40.0 and vol >= 2e5):
        return CAT_SUPP

    # 8) 细长圆管/管件特征（圆截面、低填充率或中小尺寸）
    fc = int(it.get("face_count") or 0)
    if sd[2] >= 2.2 * max(sd[1], 1.0) and abs(sd[0] - sd[1]) <= max(8.0, 0.14 * sd[1]) and sd[1] <= 220.0 and fc <= 24:
        return CAT_PIPE

    # 9) 其余中小非承力附件统一归入次级小支架与杂件
    if sd[2] < 550.0 or vol < 4e5:
        return CAT_SUB

    return CAT_OTHER


def _classify_universal_container_parts(infos, overall_bbox):
    """三层通用集装箱分类器：语义规则 + 轴无关几何承力兜底 + 同家族零拆分一致性统一"""
    bmin = overall_bbox["min"]
    bmax = overall_bbox["max"]
    spans = [max(bmax[0] - bmin[0], 1.0), max(bmax[1] - bmin[1], 1.0), max(bmax[2] - bmin[2], 1.0)]
    # 自动识别长轴（最长边）；高度轴默认在剩余两轴里优先 Y（若 Z 明显接近集装箱标准高 ~2400~3000 且 Y 接近标准宽则选 Z）
    order_axes = sorted([0, 1, 2], key=lambda a: spans[a], reverse=True)
    long_axis = order_axes[0]
    rem = [a for a in (0, 1, 2) if a != long_axis]
    # 多数 SpaceClaim / SolidWorks 集装箱为 Y-up，少数为 Z-up；若 Z 比 Y 更接近 2500~3200 或高差明显则用更高者
    if 1 in rem and 2 in rem:
        up_axis = 2 if (spans[2] > spans[1] * 1.05 and spans[2] >= 2000.0) else 1
    else:
        up_axis = rem[0] if spans[rem[0]] >= spans[rem[1]] else rem[1]
    short_axis = [a for a in (0, 1, 2) if a != long_axis and a != up_axis][0]

    # Step 0: 角件最高优先级全局直抽（无论在哪个目录/是否命名，角件始终单独成组）
    corner_ids = _detect_corner_casting_ids(infos)

    # Step 1 & 2: 逐件初分类（角件优先 -> 语义优先 -> 几何兜底）
    raw_votes = []
    for it in infos:
        if id(it) in corner_ids:
            raw_votes.append((it, CAT_CORNER, 110))
            continue
        cat, prio = _semantic_classify_part(it)
        if not cat:
            cat = _geometry_classify_container_part(it, overall_bbox, up_axis, long_axis, short_axis)
            prio = 20
        raw_votes.append((it, cat, prio))

    # Step 2b: 拓扑承力增强 —— 纯几何无名钢板/三角筋板/端连接片若同时接触 >=2 个主框架/角件/顶框构件，升级为「主承力框架」
    # （自动识别 1000C4/2000C4 及新集装箱中焊在横梁两端连接纵梁的端连接片 8x60x200 与角柱三角加强筋板 25x235x235）
    _frame_boxes = [
        it["bbox"] for (it, cat, _) in raw_votes
        if cat in (CAT_FRAME, CAT_CORNER, CAT_ROOF) and it.get("bbox")
    ]
    if _frame_boxes:
        for idx, (it, cat, prio) in enumerate(raw_votes):
            if cat != CAT_SUB or prio >= 80:
                continue
            dims = it.get("dims")
            bb = it.get("bbox")
            if not dims or not bb:
                continue
            sd = sorted([float(x) for x in dims])
            fc = int(it.get("face_count") or 0)
            if not (3.0 <= sd[0] <= 32.0 and 45.0 <= sd[1] <= 280.0 and 65.0 <= sd[2] <= 380.0 and fc <= 36):
                continue
            touch_cnt = 0
            for fbb in _frame_boxes:
                if _bbox_touch(bb, fbb, tol=12.0):
                    touch_cnt += 1
                    if touch_cnt >= 2:
                        break
            if touch_cnt >= 2:
                raw_votes[idx] = (it, CAT_FRAME, 35)

    # Step 3: 同家族零拆分一致性统一（同组件/同型号零件绝不被拆散；但角件锁定独立，绝不被其他类别覆盖或拉偏无关体）
    family_map = {}
    for idx, (it, cat, prio) in enumerate(raw_votes):
        if cat == CAT_CORNER:
            it["category"] = CAT_CORNER
            continue
        fkey = _norm_part_family(it)
        if fkey not in family_map:
            family_map[fkey] = []
        family_map[fkey].append((idx, it, cat, prio))

    # 类别优先级（角件与核心承力结构优先级最高，避免个别杂件拖偏整组）
    _cat_tie_rank = {
        CAT_CORNER: 13,
        CAT_TANK: 12,
        CAT_FRAME: 11,
        CAT_SUPP: 10,
        CAT_WALL: 9,
        CAT_ROOF: 8,
        CAT_ELEC: 7,
        CAT_PIPE: 6,
        CAT_FAN: 5,
        CAT_GASK: 3,
        CAT_FAST: 2,
        CAT_SUB: 1,
        CAT_OTHER: 0,
    }

    for fkey, members in family_map.items():
        if len(members) == 1:
            members[0][1]["category"] = members[0][2]
            continue
        # 统计该家族各候选类别的加权票数（高置信语义票权重远高于几何兜底票）
        scores = {}
        for _, it, cat, prio in members:
            w = 100.0 if prio >= 95 else (20.0 if prio >= 80 else 1.0)
            scores[cat] = scores.get(cat, 0.0) + w
        best_cat = sorted(
            scores.keys(),
            key=lambda c: (-scores[c], -_cat_tie_rank.get(c, 0))
        )[0]
        for _, it, _, _ in members:
            it["category"] = best_cat


def _classify_all_parts(infos, overall_bbox):
    """集装箱/储罐工程智能分组：先判单独储罐模型，其余集装箱/机电撬块统一走「三层通用工程分类器（同家族零拆分）」"""
    if not overall_bbox:
        for it in infos:
            it["category"] = _classify_suppressed_part(it, overall_bbox) if it.get("suppressed") else CAT_OTHER
        return

    xmin, ymin, zmin = overall_bbox["min"][0], overall_bbox["min"][1], overall_bbox["min"][2]
    xmax, ymax, zmax = overall_bbox["max"][0], overall_bbox["max"][1], overall_bbox["max"][2]
    x_span = max(xmax - xmin, 1.0)
    h_span = max(ymax - ymin, 1.0)
    z_span = max(zmax - zmin, 1.0)

    tanks = []
    for it in infos:
        if not it.get("dims"):
            continue
        sd = sorted(it["dims"])
        v = float(it.get("volume_mm3") or 0.0)
        if v >= 1e8 and sd[0] >= 500.0 and sd[1] >= 1500.0 and sd[2] >= 2000.0:
            tanks.append(it)

    # ---------- 自动识别「单独储罐」模型（无集装箱角柱/角件/波纹墙/超长主纵梁），保留专属储罐分类 ----------
    has_container_sig = False
    _n_c_cast = 0
    _n_c_corr = 0
    _n_c_lbeam = 0
    for it in infos:
        dims = it.get("dims")
        cen = it.get("center")
        bb = it.get("bbox")
        if not dims or not cen or not bb:
            continue
        dx, dy, dz = dims[0], dims[1], dims[2]
        sd = sorted(dims)
        vol = float(it.get("volume_mm3") or 0.0)
        near_x_end = (cen[0] - xmin) <= 450.0 or (xmax - cen[0]) <= 450.0
        near_y_end = (cen[1] - ymin) <= 350.0 or (ymax - cen[1]) <= 350.0
        near_z_end = (cen[2] - zmin) <= 450.0 or (zmax - cen[2]) <= 450.0
        if near_x_end and near_y_end and near_z_end and 100.0 <= sd[0] <= 180.0 and 150.0 <= sd[2] <= 290.0 and vol >= 8e5:
            _n_c_cast += 1
        if _is_corrugated_sheet(it) and max(dx, dy, dz) >= 1500.0:
            _n_c_corr += 1
        if sd[2] >= 2800.0 and sd[0] >= 50.0 and sd[1] <= 420.0:
            _n_c_lbeam += 1
    if _n_c_cast >= 4 or _n_c_corr >= 1 or _n_c_lbeam >= 2 or len(infos) > 150:
        has_container_sig = True

    is_standalone_tank = (not has_container_sig) and (bool(tanks) or (max(x_span, h_span, z_span) < 5500.0 and len(infos) <= 150))
    if not is_standalone_tank:
        _classify_universal_container_parts(infos, overall_bbox)
        return

    y_mid = (ymin + ymax) / 2.0
    if is_standalone_tank:
        max_span = max(x_span, h_span, z_span, 1.0)
        by_bbv = [it for it in infos if it.get("dims")]
        top_bbv = max([it["dims"][0] * it["dims"][1] * it["dims"][2] for it in by_bbv] or [1.0])
        main_shell = None
        for it in infos:
            dims = it.get("dims")
            if not dims:
                continue
            sd = sorted(dims)
            vol = float(it.get("volume_mm3") or 0.0)
            bbv = dims[0] * dims[1] * dims[2]
            if (bbv >= 0.35 * top_bbv and sd[2] >= 0.45 * max_span) or (vol >= 1e8 and sd[0] >= 500.0):
                it["category"] = u"储罐 · 罐体主体"
                if main_shell is None or bbv > (main_shell["dims"][0] * main_shell["dims"][1] * main_shell["dims"][2]):
                    main_shell = it

        ms_bb = main_shell["bbox"] if main_shell else {"min": [xmin, ymin, zmin], "max": [xmax, ymax, zmax]}
        ms_xmid = 0.5 * (ms_bb["min"][0] + ms_bb["max"][0])
        distrib_pipes = []
        vert_pipes = []

        # 第一轮识别：紧固件、布液管（罐内底部大面积低填充率管网）、内部直管
        for it in infos:
            if it.get("category") == u"储罐 · 罐体主体":
                continue
            dims = it.get("dims")
            cen = it.get("center")
            bb = it.get("bbox")
            if not dims or not cen or not bb:
                it["category"] = u"储罐 · 其他附件"
                continue
            dx, dy, dz = dims[0], dims[1], dims[2]
            sd = sorted(dims)
            vol = float(it.get("volume_mm3") or 0.0)
            fc = int(it.get("face_count") or 0)
            fill = vol / max(dx * dy * dz, 1.0)
            inside_bottom = (
                bb["min"][1] >= ms_bb["min"][1] - 30.0
                and bb["max"][1] <= ms_bb["min"][1] + max(250.0, 0.20 * h_span)
            )
            if _is_small_hardware(it, expanded=False):
                it["category"] = u"储罐 · 紧固件与小五金（建议抑制）"
            elif inside_bottom and sd[0] <= 180.0 and sd[1] >= 0.35 * max_span and sd[2] >= 0.45 * max_span and fill <= 0.12:
                it["category"] = u"储罐 · 内部布液管"
                distrib_pipes.append(it)
            elif fc <= 10 and sd[2] >= 1.5 * sd[1] and abs(sd[0] - sd[1]) <= max(10.0, 0.15 * sd[1]):
                it["category"] = u"储罐 · 内部连接管路"
                vert_pipes.append(it)

        # 第二轮识别：底部三通连接管（位于罐底且接触布液管/立管）、法兰口组件（同侧多口及配对法兰盘）、罐间连通口（对侧单孔）
        unclassified = [it for it in infos if not it.get("category")]
        flange_side_votes = {0: 0, 1: 0}
        for it in unclassified:
            dims = it.get("dims")
            cen = it.get("center")
            bb = it.get("bbox")
            if not dims or not cen or not bb:
                continue
            sd = sorted(dims)
            fc = int(it.get("face_count") or 0)
            # 识别底部三通连接管
            near_bot = bb["min"][1] <= ms_bb["min"][1] + max(250.0, 0.18 * h_span)
            touch_pipe = any(_bbox_touch(bb, p["bbox"], tol=40.0) for p in (distrib_pipes + vert_pipes))
            if near_bot and touch_pipe and 80.0 <= sd[2] <= 400.0:
                it["category"] = u"储罐 · 底部三通连接管"
                continue
            if abs(sd[1] - sd[2]) <= max(15.0, 0.15 * sd[2]) or fc >= 12:
                side = 0 if cen[0] < ms_xmid else 1
                flange_side_votes[side] += 1

        major_flange_side = 0 if flange_side_votes[0] >= flange_side_votes[1] else 1
        for it in unclassified:
            if it.get("category"):
                continue
            dims = it.get("dims")
            cen = it.get("center")
            bb = it.get("bbox")
            if not dims or not cen or not bb:
                it["category"] = u"储罐 · 其他附件"
                continue
            sd = sorted(dims)
            side = 0 if cen[0] < ms_xmid else 1
            if side != major_flange_side and flange_side_votes[side] <= 2 and sd[2] <= 300.0:
                it["category"] = u"储罐 · 罐间连通口"
            elif abs(sd[1] - sd[2]) <= max(15.0, 0.15 * sd[2]) or (int(it.get("face_count") or 0) >= 12 and sd[2] <= 600.0):
                it["category"] = u"储罐 · 法兰口组件"
            elif sd[0] <= 45.0 and sd[2] >= 150.0:
                it["category"] = u"储罐 · 加强筋/板件"
            else:
                it["category"] = u"储罐 · 其他附件"

        # 跳过集装箱 Pass 1/2/3，直接进入分组汇总
        top_beams = []
        bot_beams = []
        corner_cols = []
        inner_cols = []
        outer_corrs = []
        floor_plates = []
        remaining = []
    else:
        # ---------- Pass 1: 核心框架 / 波纹外壁 / 侧封板 / 底架主件（无论是否已抑制，始终按同一几何与接触拓扑规则分类，保证抑制前后组名与成员不变） ----------
        top_beams = []
        bot_beams = []
        corner_cols = []
        inner_cols = []
        outer_corrs = []
        floor_plates = []
        remaining = []

    for it in ([] if is_standalone_tank else infos):
        dims = it.get("dims")
        cen = it.get("center")
        bb = it.get("bbox")
        if not dims or not cen or not bb:
            it["category"] = u"其他结构件"
            continue

        dx, dy, dz = dims[0], dims[1], dims[2]
        sd = sorted(dims)
        vol = float(it.get("volume_mm3") or 0.0)
        fc = int(it.get("face_count") or 0)
        y_rel = (cen[1] - ymin) / h_span
        near_x_end = (cen[0] - xmin) <= 450.0 or (xmax - cen[0]) <= 450.0
        near_y_end = (cen[1] - ymin) <= 350.0 or (ymax - cen[1]) <= 350.0
        near_z_end = (cen[2] - zmin) <= 450.0 or (zmax - cen[2]) <= 450.0
        dist_x_wall = min(cen[0] - xmin, xmax - cen[0])
        dist_z_wall = min(cen[2] - zmin, zmax - cen[2])

        if _is_small_hardware(it, expanded=False):
            it["category"] = u"紧固件与小五金（建议抑制）"
            continue

        if sd[0] <= 15.0 and sd[1] >= 1500.0 and sd[2] >= 5000.0 and y_rel <= 0.25:
            it["category"] = u"底架 · 承重底板"
            floor_plates.append(it)
            continue

        if vol >= 1e8 and sd[0] >= 500.0 and sd[1] >= 1500.0 and sd[2] >= 2000.0:
            it["category"] = u"核心载荷 · 储罐"
            continue
        if tanks and sd[2] <= 250.0 and fc <= 8 and vol >= 5e5:
            if any(_bbox_touch(bb, tk.get("bbox"), tol=5.0) for tk in tanks):
                it["category"] = u"核心载荷 · 储罐附带件(待合并)"
                continue

        if near_x_end and near_y_end and near_z_end and 100.0 <= sd[0] <= 150.0 and 150.0 <= sd[2] <= 260.0 and vol >= 1e6:
            it["category"] = u"主框架 · 角件"
            continue

        if (dx >= 6000.0 or (x_span > 2000.0 and dx >= 0.6 * x_span)) and sd[0] >= 60.0:
            it["category"] = u"主框架 · 底/顶主纵梁"
            if cen[1] > y_mid:
                top_beams.append(it)
            else:
                bot_beams.append(it)
            continue

        if _is_corrugated_sheet(it):
            if dy >= 1500.0 and 18.0 <= dz <= 65.0 and dx >= 250.0 and dist_z_wall <= 300.0:
                it["category"] = u"箱体板壳 · 波纹侧板"
                outer_corrs.append(it)
                continue
            if dy >= 1500.0 and 18.0 <= dx <= 65.0 and dz >= 250.0 and dist_x_wall <= 300.0:
                it["category"] = u"箱体板壳 · 波纹端板"
                outer_corrs.append(it)
                continue

        if dy >= 1800.0 and sd[0] >= 100.0 and sd[1] >= 100.0:
            at_x_corner = (bb["min"][0] - xmin) <= 60.0 or (xmax - bb["max"][0]) <= 60.0
            at_z_corner = (bb["min"][2] - zmin) <= 60.0 or (zmax - bb["max"][2]) <= 60.0
            if at_x_corner and at_z_corner:
                it["category"] = u"主框架 · 角柱"
                corner_cols.append(it)
            else:
                it["category"] = u"主框架 · 立柱"
                inner_cols.append(it)
            continue

        if dy >= 1500.0 and sd[0] <= 80.0 and sd[1] <= 300.0 and near_z_end:
            it["category"] = u"侧墙 · 侧封板/竖筋"
            continue

        # 主框架 · 端横梁（顶/底两端主横梁，优先于底横梁判断）
        if dz >= 1800.0 and near_x_end and sd[0] >= 60.0 and not _is_corrugated_sheet(it):
            it["category"] = u"主框架 · 端横梁"
            continue

        # 底架 · 底部垫板
        if (cen[1] - ymin) <= 50.0 and sd[0] <= 15.0 and sd[2] <= 300.0:
            it["category"] = u"底架 · 底部垫板"
            continue

        remaining.append(it)

    # 上/中/下三区边界（上部：上主纵梁底面以上；下部：承重底板底面以下或下主纵梁顶面以下）
    tb_ymin = min(b["bbox"]["min"][1] for b in top_beams) if top_beams else (ymax - 0.12 * h_span)
    tb_ymax = max(b["bbox"]["max"][1] for b in top_beams) if top_beams else ymax
    tb_zmin = min(b["bbox"]["min"][2] for b in top_beams) if top_beams else zmin
    tb_zmax = max(b["bbox"]["max"][2] for b in top_beams) if top_beams else zmax
    bb_ymax = max(b["bbox"]["max"][1] for b in bot_beams) if bot_beams else (ymin + 0.12 * h_span)
    floor_ymin = min(b["bbox"]["min"][1] for b in floor_plates) if floor_plates else bb_ymax

    # ---------- Pass 1b: 底架 · 底横梁（严格位于承重底板下方、非波纹板、沿 Z 横向布置；若存在成批统一规格主力底横梁，仅保留主力规格，隔断下方异形梁释放给接触聚类） ----------
    bot_cands = []
    rem_after_bot = []
    for it in remaining:
        bb = it["bbox"]
        dm = it["dims"]
        if (dm[2] >= 1200.0 and dm[1] <= 220.0
                and bb["max"][1] <= (floor_ymin + 5.0)
                and not _is_corrugated_sheet(it)):
            bot_cands.append(it)
        else:
            rem_after_bot.append(it)

    bot_spec_groups = {}
    for b in bot_cands:
        sk = tuple([round(v, 0) for v in sorted(b["dims"])])
        if sk not in bot_spec_groups:
            bot_spec_groups[sk] = []
        bot_spec_groups[sk].append(b)
    max_bot_cnt = max([len(v) for v in bot_spec_groups.values()] or [0])
    for sk, blist in bot_spec_groups.items():
        if max_bot_cnt >= 6 and len(blist) < 6:
            rem_after_bot.extend(blist)
        else:
            for b in blist:
                b["category"] = u"底架 · 底横梁"
    remaining = rem_after_bot

    # ---------- Pass 2: 主框架 · 角柱/立柱三角板（紧贴角柱或立柱的节点三角加强板及同规格对称件单独成组；排除顶主纵梁顶面以上的上覆转角） ----------
    all_cols = corner_cols + inner_cols
    gusset_specs = set()
    gusset_ids = set()
    for it in remaining:
        dm = it["dims"]
        sd = sorted(dm)
        bb = it["bbox"]
        if bb["min"][1] >= (tb_ymax - 5.0):
            continue
        # 水平三角加强板特征：厚度 10~45mm，长宽近似等腰（|dx-dz|<=30mm），边长 140~450mm
        is_tri_gusset = (10.0 <= dm[1] <= 45.0 and abs(dm[0] - dm[2]) <= 30.0 and 140.0 <= max(dm[0], dm[2]) <= 450.0)
        if corner_cols and sd[2] <= 500.0 and any(_bbox_touch(bb, cc["bbox"], tol=8.0) for cc in corner_cols):
            gusset_ids.add(id(it))
            gusset_specs.add(tuple([round(v, 0) for v in sd]))
        elif is_tri_gusset and all_cols and any(_bbox_touch(bb, c["bbox"], tol=12.0) for c in all_cols):
            gusset_ids.add(id(it))
            gusset_specs.add(tuple([round(v, 0) for v in sd]))

    rem2 = []
    for it in remaining:
        dm = it["dims"]
        sd = sorted(dm)
        bb = it["bbox"]
        sk = tuple([round(v, 0) for v in sd])
        is_tri_gusset = (10.0 <= dm[1] <= 45.0 and abs(dm[0] - dm[2]) <= 30.0 and 140.0 <= max(dm[0], dm[2]) <= 450.0)
        if bb["min"][1] < (tb_ymax - 5.0) and (id(it) in gusset_ids or (is_tri_gusset and sk in gusset_specs)):
            it["category"] = u"主框架 · 角柱/立柱三角板"
        else:
            rem2.append(it)

    # ---------- Pass 3: 按上/中/下三区分流 ----------
    upper_pool = []
    lower_pool = []
    mid_pool = []
    lower_cut_y = (floor_ymin - 5.0) if floor_plates else (bb_ymax + 10.0)
    for it in rem2:
        bb = it["bbox"]
        if bb["min"][1] >= (tb_ymin - 15.0):
            upper_pool.append(it)
        elif bb["max"][1] <= lower_cut_y:
            lower_pool.append(it)
        else:
            mid_pool.append(it)

    # ---------- Pass 3a: 上部（上主纵梁底面以上） ----------
    # 先把顶主纵梁顶面以上的上覆件、以及挂在顶主纵梁 Z 外侧的槽轨分出
    upper_inner = []
    for it in upper_pool:
        bb = it["bbox"]
        cen = it["center"]
        if bb["min"][1] >= (tb_ymax - 5.0) or cen[2] < (tb_zmin - 5.0) or cen[2] > (tb_zmax + 5.0):
            it["category"] = u"上部 · 上覆框架/顶板/外挂轨（建议抑制）"
        else:
            upper_inner.append(it)

    cand_cross = []
    cand_other = []
    for it in upper_inner:
        dm = it["dims"]
        sd = sorted(dm)
        if dm[2] >= 1200.0 and sd[0] >= 25.0:
            cand_cross.append(it)
        else:
            cand_other.append(it)

    # 识别同时桥接「候选顶横梁」与「顶主纵梁」的薄端连接片，并按尺寸规格找出重复出现的标准连接片规格
    z_mid_tb = (tb_zmin + tb_zmax) / 2.0
    bridge_tabs = []
    for it in cand_other:
        sd = sorted(it["dims"])
        bb = it["bbox"]
        if sd[0] <= 25.0 and sd[2] <= 260.0:
            if any(_bbox_touch(bb, tb["bbox"], tol=12.0) for tb in top_beams) and any(
                _bbox_touch(bb, tc["bbox"], tol=12.0) for tc in cand_cross
            ):
                bridge_tabs.append(it)

    tab_spec_groups = {}
    for t in bridge_tabs:
        sk = tuple([round(v, 0) for v in sorted(t["dims"])])
        if sk not in tab_spec_groups:
            tab_spec_groups[sk] = []
        tab_spec_groups[sk].append(t)

    # 若存在成组重复的标准连接片规格（>=4 片，即至少 2 根横梁两端），则只保留两端都带该标准连接片的横梁
    std_tabs = []
    for sk, tlist in tab_spec_groups.items():
        if len(tlist) >= 4:
            std_tabs.extend(tlist)

    kept_cross = set()
    kept_tabs = set()
    if std_tabs:
        for tc in cand_cross:
            t_min_z = [t for t in std_tabs if t["center"][2] < z_mid_tb and _bbox_touch(tc["bbox"], t["bbox"], tol=12.0)]
            t_max_z = [t for t in std_tabs if t["center"][2] >= z_mid_tb and _bbox_touch(tc["bbox"], t["bbox"], tol=12.0)]
            if t_min_z and t_max_z:
                kept_cross.add(id(tc))
                for t in t_min_z + t_max_z:
                    kept_tabs.add(id(t))
    else:
        # 兼容无独立端连接片、直接焊在顶主纵梁上的车型
        for tc in cand_cross:
            kept_cross.add(id(tc))

    kept_cross_list = [tc for tc in cand_cross if id(tc) in kept_cross]
    kept_coplanar_long = set()
    kept_coplanar_list = []
    if kept_cross_list:
        ky0 = min(tc["bbox"]["min"][1] for tc in kept_cross_list)
        ky1 = max(tc["bbox"]["max"][1] for tc in kept_cross_list)
        # 候选薄连接片（用于判断纵向梁是否通过端连接片连在保留顶横梁上）
        small_plates = [
            p for p in cand_other
            if id(p) not in kept_tabs and sorted(p["dims"])[0] <= 25.0 and sorted(p["dims"])[2] <= 260.0
        ]
        for it in cand_other:
            if id(it) in kept_tabs:
                continue
            dm = it["dims"]
            sd = sorted(dm)
            bb = it["bbox"]
            # 与保留顶横梁近似同水平面（ΔY <= 15mm）的纵向连接梁：
            # 1) 两端桥接在 >=2 根保留顶横梁之间；或
            # 2) 长度 >= 600mm 且通过薄端连接片连接在保留顶横梁上
            if (dm[0] > dm[2] and dm[0] >= 250.0 and sd[0] >= 25.0
                    and abs(bb["min"][1] - ky0) <= 15.0 and abs(bb["max"][1] - ky1) <= 15.0):
                hit_cnt = sum(1 for tc in kept_cross_list if _bbox_touch(bb, tc["bbox"], tol=15.0))
                has_tab_to_cross = dm[0] >= 600.0 and any(
                    _bbox_touch(bb, sp["bbox"], tol=10.0)
                    and any(_bbox_touch(sp["bbox"], tc["bbox"], tol=10.0) for tc in kept_cross_list)
                    for sp in small_plates
                )
                if hit_cnt >= 2 or has_tab_to_cross:
                    kept_coplanar_long.add(id(it))
                    kept_coplanar_list.append(it)
        # 同步吸收紧贴保留纵向连接梁两端的所有薄端连接片
        if kept_coplanar_list:
            for it in small_plates:
                if id(it) in kept_tabs or id(it) in kept_coplanar_long:
                    continue
                bb = it["bbox"]
                if any(_bbox_touch(bb, lb["bbox"], tol=10.0) for lb in kept_coplanar_list):
                    kept_tabs.add(id(it))

    upper_unassigned = []
    for it in cand_cross:
        if id(it) in kept_cross:
            it["category"] = u"上部 · 顶主纵梁间连接横梁及端连接片（保留）"
        else:
            upper_unassigned.append(it)

    for it in cand_other:
        if id(it) in kept_tabs or id(it) in kept_coplanar_long:
            it["category"] = u"上部 · 顶主纵梁间连接横梁及端连接片（保留）"
        elif _is_small_hardware(it, expanded=True):
            it["category"] = u"紧固件与小五金（建议抑制）"
        else:
            upper_unassigned.append(it)

    # ---------- Pass 3b: 下部（下主纵梁顶面以下剩余件） ----------
    for it in lower_pool:
        if _is_small_hardware(it, expanded=True):
            it["category"] = u"紧固件与小五金（建议抑制）"
        else:
            it["category"] = u"下部 · 其他底架件"

    # ---------- Pass 4: 中部 —— 侧壁间承力横梁及端连接片 + 扩展小五金 + 四面波纹板壁面上 vs 箱体内部 ----------
    # 先识别跨越左右波纹侧壁、且两端都带有薄端连接片桥接外壁波纹板的承力横梁（优先于小五金与吊顶聚类）
    z_mid_overall = (zmin + zmax) / 2.0
    mid_wall_beams = [it for it in mid_pool if it["dims"][2] >= 2000.0 and sorted(it["dims"])[0] >= 25.0]
    mid_wall_tabs = [
        it for it in mid_pool
        if sorted(it["dims"])[0] <= 25.0 and sorted(it["dims"])[2] <= 260.0
        and any(_bbox_touch(it["bbox"], w["bbox"], tol=15.0) for w in outer_corrs)
    ]
    kept_mid_wall_ids = set()
    kept_mid_wall_list = []
    for mb in mid_wall_beams:
        t_min_z = [t for t in mid_wall_tabs if t["center"][2] < z_mid_overall and _bbox_touch(mb["bbox"], t["bbox"], tol=12.0)]
        t_max_z = [t for t in mid_wall_tabs if t["center"][2] >= z_mid_overall and _bbox_touch(mb["bbox"], t["bbox"], tol=12.0)]
        if t_min_z and t_max_z:
            kept_mid_wall_ids.add(id(mb))
            kept_mid_wall_list.append(mb)
            for t in t_min_z + t_max_z:
                kept_mid_wall_ids.add(id(t))
                kept_mid_wall_list.append(t)
    # 同步吸收垫在端连接片背后、同时接触「保留侧壁横梁/连接片」与「外壁波纹板」的波纹槽背衬连接块
    if kept_mid_wall_list:
        for it in mid_pool:
            if id(it) in kept_mid_wall_ids:
                continue
            sd = sorted(it["dims"])
            bb = it["bbox"]
            if sd[2] <= 300.0 and any(_bbox_touch(bb, k["bbox"], tol=12.0) for k in kept_mid_wall_list) and any(
                _bbox_touch(bb, w["bbox"], tol=12.0) for w in outer_corrs
            ):
                kept_mid_wall_ids.add(id(it))

    # 上部未归入保留横梁组的辅助梁直接并入内侧接触聚类，避免跨层框架在 tb_ymin 处被拦腰切断
    mid_interior = list(upper_unassigned)
    wall_skin_cands = []
    for it in mid_pool:
        if id(it) in kept_mid_wall_ids:
            it["category"] = u"中部内侧 · 侧壁间承力横梁及端连接片（保留）"
            continue
        if _is_small_hardware(it, expanded=True):
            it["category"] = u"紧固件与小五金（建议抑制）"
            continue
        bb = it["bbox"]
        dx, dy, dz = it["dims"][0], it["dims"][1], it["dims"][2]
        near_z_skin = ((bb["max"][2] - zmin) <= 260.0 or (zmax - bb["min"][2]) <= 260.0) and dz <= 220.0
        near_x_skin = ((bb["max"][0] - xmin) <= 260.0 or (xmax - bb["min"][0]) <= 260.0) and dx <= 220.0
        if near_z_skin or near_x_skin:
            wall_skin_cands.append(it)
        else:
            mid_interior.append(it)

    # 在壁面候选区中：先识别直接贴合波纹外壁的开孔边框，再仅把与波纹外壁或开孔边框连通的零件判为壁面杂件；
    # 未接触外壁/边框的近壁内侧框件（如吊架立腿/底杆）全部放回 mid_interior 参与完整框架聚类
    # 计算四面外壁波纹板的内表面边界，只有真正嵌入/跨越波纹板厚度的才算壁面开孔边框；
    # 严格位于波纹板内表面以内的内侧支撑/立柱全部放回 mid_interior 参与接触聚类
    z_corrs = [w for w in outer_corrs if w.get("category") == u"箱体板壳 · 波纹侧板"]
    x_corrs = [w for w in outer_corrs if w.get("category") == u"箱体板壳 · 波纹端板"]
    z_left_inner = max([w["bbox"]["max"][2] for w in z_corrs if w["center"][2] < z_mid_overall] or [zmin])
    z_right_inner = min([w["bbox"]["min"][2] for w in z_corrs if w["center"][2] >= z_mid_overall] or [zmax])
    x_mid_overall = (xmin + xmax) / 2.0
    x_front_inner = max([w["bbox"]["max"][0] for w in x_corrs if w["center"][0] < x_mid_overall] or [xmin])
    x_back_inner = min([w["bbox"]["min"][0] for w in x_corrs if w["center"][0] >= x_mid_overall] or [xmax])

    wall_frames = []
    wall_misc_cands = []
    for it in wall_skin_cands:
        bb = it["bbox"]
        sd = sorted(it["dims"])
        strictly_inside_cavity = (
            sd[0] >= 15.0
            and bb["min"][2] >= (z_left_inner - 2.0) and bb["max"][2] <= (z_right_inner + 2.0)
            and bb["min"][0] >= (x_front_inner - 2.0) and bb["max"][0] <= (x_back_inner + 2.0)
        )
        if strictly_inside_cavity:
            mid_interior.append(it)
            continue
        touches_wall = any(_bbox_touch(bb, w["bbox"], tol=10.0) for w in outer_corrs)
        is_opening_frame = (
            touches_wall
            and 35.0 <= sd[0] <= 70.0
            and 55.0 <= sd[1] <= 120.0
            and 180.0 <= sd[2] <= 1200.0
        )
        if is_opening_frame:
            it["category"] = u"中部壁面 · 开孔边框（保留）"
            wall_frames.append(it)
        else:
            wall_misc_cands.append(it)

    n_wm = len(wall_misc_cands)
    wm_attached = [False] * n_wm
    for i in range(n_wm):
        bi = wall_misc_cands[i]["bbox"]
        if any(_bbox_touch(bi, w["bbox"], tol=10.0) for w in outer_corrs) or any(
            _bbox_touch(bi, f["bbox"], tol=10.0) for f in wall_frames
        ):
            wm_attached[i] = True
    changed = True
    while changed:
        changed = False
        for i in range(n_wm):
            if wm_attached[i]:
                continue
            bi = wall_misc_cands[i]["bbox"]
            for j in range(n_wm):
                if wm_attached[j] and _bbox_touch(bi, wall_misc_cands[j]["bbox"], tol=10.0):
                    wm_attached[i] = True
                    changed = True
                    break

    for i in range(n_wm):
        if wm_attached[i]:
            wall_misc_cands[i]["category"] = u"中部壁面 · 开孔内件/盖板/外挂杂件（建议抑制）"
        else:
            mid_interior.append(wall_misc_cands[i])

    # ---------- Pass 5: 内侧与跨层框架 —— 按 3D 接触拓扑聚合成完整装配件 ----------
    n_int = len(mid_interior)
    parent = list(range(n_int))

    def _uf_find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n_int):
        bi = mid_interior[i]["bbox"]
        for j in range(i + 1, n_int):
            if _bbox_touch(bi, mid_interior[j]["bbox"], tol=10.0):
                ra = _uf_find(i)
                rb = _uf_find(j)
                if ra != rb:
                    parent[ra] = rb

    comps = {}
    for i in range(n_int):
        r_idx = _uf_find(i)
        if r_idx not in comps:
            comps[r_idx] = []
        comps[r_idx].append(mid_interior[i])

    for comp in comps.values():
        corr_sheets = [b for b in comp if _is_corrugated_sheet(b)]
        has_vert_flat = any(
            (sorted(b["dims"])[0] <= 15.0 and sorted(b["dims"])[1] >= 500.0
             and sorted(b["dims"])[2] >= 900.0 and b["dims"][1] > 500.0)
            for b in comp
        )
        min_cy = min(b["center"][1] for b in comp)
        min_by = min(b["bbox"]["min"][1] for b in comp)
        if corr_sheets:
            # 同一波纹隔断连通体内，按是否落在波纹隔断薄平面内拆分为「隔断挡板本体」与「穿墙方框架/风道组件」
            wall_xs = [c["center"][0] for c in corr_sheets]
            wall_x_avg = sum(wall_xs) / float(len(wall_xs))
            for b in comp:
                bx_dim = b["dims"][0]
                if bx_dim <= 80.0 and abs(b["center"][0] - wall_x_avg) <= 35.0:
                    b["category"] = u"中部内侧 · 内部波纹隔断挡板"
                else:
                    b["category"] = u"中部内侧 · 隔断穿墙方框架/风道组件"
            continue
        elif has_vert_flat:
            cat_name = u"中部内侧 · 内部平板隔断组件"
        elif min_by >= (tb_ymin - 15.0) and len(comp) >= 3:
            cat_name = u"上部 · 端侧独立辅助框组件"
        elif min_cy >= (tb_ymin - 450.0) and len(comp) >= 3:
            cat_name = u"中部内侧 · 上层吊顶/夹层框架组件"
        elif len(comp) >= 3:
            cat_name = u"中部内侧 · 其他装配组件"
        elif any(any(_bbox_touch(b["bbox"], w["bbox"], tol=15.0) for w in outer_corrs) for b in comp):
            cat_name = u"中部壁面 · 开孔内件/盖板/外挂杂件（建议抑制）"
        elif min_cy >= (tb_ymin - 450.0) and max(sorted(b["dims"])[2] for b in comp) <= 350.0:
            cat_name = u"中部内侧 · 上层吊顶/夹层框架组件"
        else:
            cat_name = u"其他结构件"
        for b in comp:
            b["category"] = cat_name


def build_scan_summary(infos):
    """汇总整机扫描概览：整体包围盒、结构类别分组、同尺寸规格分组"""
    total_vol = 0.0
    sup_total = 0
    gmin = None
    gmax = None
    comp_set = {}
    for it in infos:
        p = it.get("path") or u"(根)"
        comp_set[p] = comp_set.get(p, 0) + 1
        if it.get("suppressed"):
            sup_total += 1
        v = it.get("volume_mm3")
        if v is not None:
            total_vol += float(v)
        bb = it.get("bbox")
        if bb:
            if gmin is None:
                gmin = list(bb["min"])
                gmax = list(bb["max"])
            else:
                for k in range(3):
                    if bb["min"][k] < gmin[k]:
                        gmin[k] = bb["min"][k]
                    if bb["max"][k] > gmax[k]:
                        gmax[k] = bb["max"][k]

    overall_dims = None
    overall_bbox = None
    if gmin is not None and gmax is not None:
        overall_dims = [round(gmax[k] - gmin[k], 2) for k in range(3)]
        overall_bbox = {"min": [round(v, 2) for v in gmin],
                        "max": [round(v, 2) for v in gmax]}

    # 全模型多阶段分类（上/中/下分区 + 壁面/内侧接触拓扑整装成组）
    _classify_all_parts(infos, overall_bbox)

    # 按结构类别汇总
    cat_map = {}
    for it in infos:
        cat = it.get("category") or u"其他结构件"
        cobj = cat_map.get(cat)
        if cobj is None:
            cobj = {
                "category": cat,
                "count": 0,
                "active_count": 0,
                "suppressed_count": 0,
                "total_volume_mm3": 0.0,
                "dims_set": [],
            }
            cat_map[cat] = cobj
        cobj["count"] += 1
        if it.get("suppressed"):
            cobj["suppressed_count"] += 1
        else:
            cobj["active_count"] += 1
        cobj["total_volume_mm3"] += float(it.get("volume_mm3") or 0.0)
        dims = it.get("dims")
        if dims:
            sd = [round(x, 1) for x in sorted(dims)]
            if not any(all(abs(sd[k] - u[k]) <= 0.5 for k in range(3)) for u in cobj["dims_set"]):
                cobj["dims_set"].append(sd)

    _cat_order = {
        CAT_ELEC: 1,
        CAT_PIPE: 2,
        CAT_FAN: 3,
        CAT_GASK: 4,
        CAT_FAST: 5,
        CAT_SUB: 6,
        CAT_CORNER: 1,
        CAT_FRAME: 2,
        CAT_TANK: 3,
        CAT_SUPP: 4,
        CAT_WALL: 5,
        CAT_ROOF: 6,
        CAT_OTHER: 19,
        u"01A_必留 · 储罐内层PE壳体": 1,
        u"01D_必留 · 储罐外层包钢壳体": 2,
        u"01B_必留 · 储罐强化钢筋": 3,
        u"01C_储罐接管与人孔接口（建议抑制）": 11,
        u"02_必留 · 储罐限位与承托件": 4,
        u"03A_必留 · 集装箱主骨架梁柱": 5,
        u"03B_必留 · 集装箱侧壁板": 6,
        u"03C_必留 · 顶板": 7,
        u"03D_必留 · 顶板框": 8,
        u"04_可选 · 上部电堆主支撑架": 9,
        u"05A_可选 · 顶部横撑": 10,
        u"05B_可选 · 大门与侧门板框": 11,
        u"06_UPVC管路阀门与空壳设备（建议抑制）": 12,
        u"07_电气柜端子与螺栓（建议抑制）": 13,
        u"08_风机百叶窗与外罩（建议抑制）": 14,
        u"09_门五金紧固件与销钉（建议抑制）": 15,
        u"10_密封垫与橡胶垫（建议抑制）": 16,
        u"11_次级管卡与小支架（建议抑制）": 17,
        u"储罐 · 罐体主体": 1,
        u"储罐 · 内部布液管": 2,
        u"储罐 · 底部三通连接管": 3,
        u"储罐 · 内部连接管路": 4,
        u"储罐 · 法兰口组件": 5,
        u"储罐 · 罐间连通口": 6,
        u"储罐 · 加强筋/板件": 7,
        u"储罐 · 其他附件": 8,
        u"储罐 · 紧固件与小五金（建议抑制）": 9,
        u"核心载荷 · 储罐": 1,
        u"核心载荷 · 储罐附带件(待合并)": 2,
        u"主框架 · 底/顶主纵梁": 3,
        u"主框架 · 角柱": 4,
        u"主框架 · 角柱/立柱三角板": 5,
        u"主框架 · 立柱": 6,
        u"主框架 · 角件": 7,
        u"主框架 · 端横梁": 8,
        u"箱体板壳 · 波纹侧板": 9,
        u"箱体板壳 · 波纹端板": 10,
        u"侧墙 · 侧封板/竖筋": 11,
        u"底架 · 承重底板": 12,
        u"底架 · 底横梁": 13,
        u"底架 · 底部垫板": 14,
        u"下部 · 其他底架件": 15,
        u"上部 · 顶主纵梁间连接横梁及端连接片（保留）": 16,
        u"上部 · 端侧独立辅助框组件": 17,
        u"上部 · 上覆框架/顶板/外挂轨（建议抑制）": 18,
        u"中部壁面 · 开孔边框（保留）": 19,
        u"中部壁面 · 开孔内件/盖板/外挂杂件（建议抑制）": 20,
        u"中部内侧 · 侧壁间承力横梁及端连接片（保留）": 21,
        u"中部内侧 · 内部波纹隔断挡板": 22,
        u"中部内侧 · 隔断穿墙方框架/风道组件": 23,
        u"中部内侧 · 内部平板隔断组件": 24,
        u"中部内侧 · 上层吊顶/夹层框架组件": 25,
        u"中部内侧 · 其他装配组件": 26,
        u"中部内侧 · 零散结构件": 27,
        u"紧固件与小五金（建议抑制）": 28,
        u"其他结构件": 29,
        u"已抑制 · 紧固件(螺栓/螺母/垫片/销钉)": 91,
        u"已抑制 · 小角码/铰链座/卡座": 92,
        u"已抑制 · 细圆棒/拉杆": 93,
        u"已抑制 · 百叶窗/小窗内部件": 94,
        u"已抑制 · 顶部轻型外圈与转角": 95,
        u"已抑制 · 轻型带孔槽轨/辅助托架": 96,
        u"已抑制 · 箱壁外挂附件/小支架/标牌": 97,
        u"已抑制 · 其他非承力附件": 99,
    }
    category_groups = []
    for cat, obj in cat_map.items():
        category_groups.append({
            "category": cat,
            "count": obj["count"],
            "active_count": obj["active_count"],
            "suppressed_count": obj["suppressed_count"],
            "total_volume_mm3": round(obj["total_volume_mm3"], 1),
            "spec_count": len(obj["dims_set"]),
            "dims_list": obj["dims_set"],
        })
    def _cat_sort_key(x):
        cat_name = x.get("category") or u""
        is_sup_only = (x.get("active_count", 0) == 0 and x.get("suppressed_count", 0) > 0)
        is_sug_sup = (not is_sup_only) and (u"建议抑制" in cat_name)
        tier = 0 if is_sug_sup else (2 if is_sup_only else 1)
        if tier == 0:
            return (0, -x.get("active_count", 0), _cat_order.get(cat_name, 50))
        return (tier, _cat_order.get(cat_name, 50), -x.get("active_count", 0))

    category_groups.sort(key=_cat_sort_key)

    groups = []
    for it in infos:
        dims = it.get("dims")
        if not dims:
            continue
        key = sorted(dims)
        hit = None
        for g in groups:
            if all(abs(key[k] - g["key"][k]) <= 0.5 for k in range(3)):
                hit = g
                break
        fc = it.get("face_count") or 0
        is_sup = 1 if it.get("suppressed") else 0
        if hit is None:
            groups.append({
                "key": key,
                "dims": [round(x, 1) for x in key],
                "count": 1,
                "suppressed_count": is_sup,
                "face_sum": fc,
                "category": it.get("category") or u"",
                "names": [it["name"]],
                "paths": [it.get("path") or u""],
                "volume_mm3": it.get("volume_mm3"),
            })
        else:
            hit["count"] += 1
            hit["suppressed_count"] += is_sup
            hit["face_sum"] += fc
            if (not hit.get("category") or hit["category"].startswith(u"已抑制")) and not is_sup:
                hit["category"] = it.get("category") or u""
            if len(hit["names"]) < 20:
                hit["names"].append(it["name"])
            if len(hit["paths"]) < 10 and (it.get("path") or u"") not in hit["paths"]:
                hit["paths"].append(it.get("path") or u"")
    groups.sort(key=lambda x: (-x["count"], -(x.get("volume_mm3") or 0.0)))
    size_groups = []
    for idx, g in enumerate(groups, 1):
        avg_f = round(float(g["face_sum"]) / float(g["count"]), 1) if g["count"] else 0.0
        cat_txt = g.get("category") or u""
        if u"建议抑制" in cat_txt:
            sug, reason = u"建议抑制", cat_txt
        elif u"可选抑制" in cat_txt or u"_可选" in cat_txt:
            sug, reason = u"待确认", cat_txt
        elif (u"_必留" in cat_txt or u"核心边界" in cat_txt or u"主承力框架" in cat_txt or u"核心载荷" in cat_txt
              or u"承力支架" in cat_txt or u"箱体围护" in cat_txt):
            sug, reason = u"保留", cat_txt
        else:
            sug, reason = _suggest_group_action(g["dims"], g["volume_mm3"], avg_f, g["names"])
        size_groups.append({
            "group_id": idx,
            "dims": g["dims"],
            "count": g["count"],
            "suppressed_count": g["suppressed_count"],
            "active_count": g["count"] - g["suppressed_count"],
            "avg_faces": avg_f,
            "volume_mm3": g["volume_mm3"],
            "category": g.get("category") or u"",
            "suggest": sug,
            "suggest_reason": reason,
            "sample_names": g["names"],
            "sample_paths": [x for x in g["paths"] if x][:5],
        })

    def _sg_sort_key(x):
        is_sup_only = (x.get("active_count", 0) == 0 and x.get("suppressed_count", 0) > 0)
        sug_txt = x.get("suggest") or u""
        cat_txt = x.get("category") or u""
        if is_sup_only:
            tier = 3
        elif sug_txt == u"建议抑制" or (u"建议抑制" in cat_txt):
            tier = 0
        elif sug_txt == u"待确认":
            tier = 1
        else:
            tier = 2
        return (tier, -x.get("active_count", 0), -x.get("count", 0), -(x.get("volume_mm3") or 0.0))

    size_groups.sort(key=_sg_sort_key)
    for new_idx, sg in enumerate(size_groups, 1):
        sg["group_id"] = new_idx

    return {
        "body_count": len(infos),
        "suppressed_count": sup_total,
        "active_count": len(infos) - sup_total,
        "component_count": len(comp_set),
        "category_count": len([c for c in category_groups if c["active_count"] > 0]),
        "size_group_count": len(size_groups),
        "total_volume_mm3": round(total_vol, 1),
        "overall_dims": overall_dims,
        "overall_bbox": overall_bbox,
        "category_groups": category_groups,
        "size_groups": size_groups,
    }


def _set_physics_suppress(body_list, suppress_val, api):
    """调用官方 ViewHelper.SetSuppressForPhysics 真正设置「针对物理场抑制」"""
    if not body_list:
        return False
    vh = api.get("ViewHelper")
    bsel = api.get("BodySelection")
    if vh is not None and bsel is not None:
        try:
            sel = bsel.Create(body_list)
            vh.SetSuppressForPhysics(sel, bool(suppress_val))
            return True
        except Exception:
            _trace(u"SetSuppressForPhysics err: %s" % (u"%s" % traceback.format_exc())[-200:])
    return False


def trim_column_top_overlaps(doc, bodies, infos, api, save=True):
    """自动识别立柱顶面向上插入水平角板/盖板的重叠量（0.2~50mm），将立柱顶面向下缩齐至角板底面 0.00mm 贴合"""
    Direction = api["Direction"]
    Matrix = api["Matrix"]
    FaceSelection = api["FaceSelection"]
    Move = api["Move"]
    MoveOptions = api["MoveOptions"]
    wb = api.get("WriteBlock")

    def _axis_gaps(b1, b2):
        return [max(b1["min"][k] - b2["max"][k], b2["min"][k] - b1["max"][k]) for k in range(3)]

    def _face_y_range_mm(face):
        box = face.Shape.GetBoundingBox(Matrix.Identity)
        ys = [float(pt.Y) * MM for pt in box.Corners]
        return min(ys), max(ys)

    def _body_ymax_mm(b):
        box = b.Shape.GetBoundingBox(Matrix.Identity)
        return max(float(pt.Y) * MM for pt in box.Corners)

    # 1. 找出所有活跃立柱（沿 Y >= 1800, 截面 100~400）与水平角板/盖板（Y厚 <= 50, X/Z >= 120）
    col_idxs = []
    plate_idxs = []
    for i, it in enumerate(infos):
        if it.get("suppressed") or not it.get("dims") or not it.get("bbox"):
            continue
        dx, dy, dz = it["dims"]
        if dy >= 1800.0 and 100.0 <= dx <= 400.0 and 100.0 <= dz <= 400.0:
            col_idxs.append(i)
        elif 5.0 <= dy <= 50.0 and dx >= 120.0 and dz >= 120.0 and max(dx, dz) <= 600.0:
            plate_idxs.append(i)

    # 2. 匹配每根立柱顶面是否插入正上方的水平角板（0.2 < col_ymax - plate_ymin <= 50mm）
    results = []
    trimmed_masters = set()
    for ci in col_idxs:
        cit = infos[ci]
        cb = cit["bbox"]
        col_ymax = cb["max"][1]
        best_pi = None
        best_ov = None
        for pi in plate_idxs:
            pb = infos[pi]["bbox"]
            g = _axis_gaps(cb, pb)
            # X 和 Z 必须高度重合（角板盖在立柱正上方）
            if g[0] > -80.0 or g[2] > -80.0:
                continue
            ov_y = col_ymax - pb["min"][1]
            # 顶面确实伸入该水平板内（且不超过板厚+25mm，排除中段贯穿板）
            if 0.2 < ov_y <= 50.0 and col_ymax <= pb["max"][1] + 5.0:
                if best_ov is None or ov_y > best_ov:
                    best_ov = ov_y
                    best_pi = pi
        if best_pi is None:
            continue

        c_body = bodies[ci][1]
        p_body = bodies[best_pi][1]
        pb = infos[best_pi]["bbox"]
        target_y = pb["min"][1]
        ov_mm = round(best_ov, 3)
        rec = {
            "col_idx": cit["index"],
            "col_name": cit.get("name") or u"",
            "plate_idx": infos[best_pi]["index"],
            "before_ymax": round(col_ymax, 2),
            "target_y": round(target_y, 2),
            "trim_mm": ov_mm,
            "after_ymax": None,
            "sep_after_mm": None,
            "status": u"",
        }
        try:
            # 防止共享 Master 的对称立柱被重复截短两次
            m_obj = getattr(c_body, "Master", None)
            m_key = m_obj.GetHashCode() if m_obj is not None else None
            cur_ymax = _body_ymax_mm(c_body)
            if m_key is not None and m_key in trimmed_masters and abs(cur_ymax - target_y) <= 0.2:
                rec["after_ymax"] = round(cur_ymax, 2)
                try:
                    cm = _copy_modeler_body_world(c_body, api)
                    pm = _copy_modeler_body_world(p_body, api)
                    rec["sep_after_mm"] = round(float(cm.GetClosestSeparation(pm).Distance) * MM, 3)
                except Exception:
                    pass
                rec["status"] = u"已随共享模板同步缩齐(-%.2fmm)" % ov_mm
                results.append(rec)
                continue

            top_faces = []
            for f in list(c_body.Faces or []):
                try:
                    f0, f1 = _face_y_range_mm(f)
                    if abs(f0 - cur_ymax) <= 1.2 and abs(f1 - cur_ymax) <= 1.2:
                        top_faces.append(f)
                except Exception:
                    pass
            rec["top_faces"] = len(top_faces)
            if top_faces:
                actual_trim = round(cur_ymax - target_y, 3)
                if actual_trim > 0.1:
                    Move.Translate(FaceSelection.Create(top_faces),
                                   Direction.Create(0.0, -1.0, 0.0),
                                   actual_trim / MM, MoveOptions(), None)
                    if m_key is not None:
                        trimmed_masters.add(m_key)
                rec["after_ymax"] = round(_body_ymax_mm(c_body), 2)
                try:
                    cm = _copy_modeler_body_world(c_body, api)
                    pm = _copy_modeler_body_world(p_body, api)
                    rec["sep_after_mm"] = round(float(cm.GetClosestSeparation(pm).Distance) * MM, 3)
                except Exception:
                    pass
                rec["status"] = u"已缩齐(-%.2fmm)" % actual_trim
            else:
                rec["status"] = u"未找到立柱顶面"
        except Exception:
            rec["status"] = u"异常: " + (u"%s" % traceback.format_exc())[-200:]
        _trace(u"trim_col idx=%d (%s) %.2f->%s sep=%s (%s)" % (
            rec["col_idx"], rec["col_name"], rec["before_ymax"], rec["after_ymax"],
            rec["sep_after_mm"], rec["status"]))
        results.append(rec)

    saved = False
    ok_cnt = sum(1 for x in results if u"缩齐" in x["status"])
    if save and ok_cnt > 0:
        def _sv():
            doc.Save()
        if wb is not None:
            wb.ExecuteTask(u"MeshKit Save Trim Columns", _sv)
        else:
            _sv()
        saved = True

    return {
        "ok": True,
        "trimmed_count": ok_cnt,
        "total_planned": len(results),
        "columns": results,
        "saved": saved,
    }


def align_corner_inner_columns(doc, bodies, infos, api, save=True):
    """自动识别四角内立柱相对主纵梁内侧面与端梁内侧面的偏移/穿透，并平移对齐到 0.00mm 贴合位置"""
    Matrix = api["Matrix"]
    Vector = api["Vector"]
    DesignBody = api["DesignBody"]
    BodySelection = api["BodySelection"]
    Move = api["Move"]
    MoveOptions = api["MoveOptions"]
    wb = api.get("WriteBlock")

    # 1. 计算整箱活跃体包围盒
    gmin, gmax = None, None
    for it in infos:
        if it.get("suppressed") or not it.get("bbox"):
            continue
        bb = it["bbox"]
        if gmin is None:
            gmin = list(bb["min"])
            gmax = list(bb["max"])
        else:
            for k in range(3):
                if bb["min"][k] < gmin[k]:
                    gmin[k] = bb["min"][k]
                if bb["max"][k] > gmax[k]:
                    gmax[k] = bb["max"][k]
    if gmin is None:
        return {"ok": False, "error": u"no active bodies"}

    # 2. 统计 Master 共享次数（用 .NET GetHashCode() 识别共享 Part，避免 Python 包装对象 id() 误判）
    master_counts = {}
    for _, b in bodies:
        try:
            m = getattr(b, "Master", None)
            if m is not None:
                k = m.GetHashCode()
                master_counts[k] = master_counts.get(k, 0) + 1
        except Exception:
            pass

    # 3. 找出左右主纵梁内侧 Z 基准面、前后主端梁内侧 X 基准面
    left_z_inner = None
    right_z_inner = None
    front_x_inner = None
    back_x_inner = None
    for it in infos:
        if it.get("suppressed") or not it.get("dims") or not it.get("bbox"):
            continue
        dx, dy, dz = it["dims"]
        bb = it["bbox"]
        # 主纵梁（沿 X >= 6000mm，厚实梁）
        if dx >= 6000.0 and dy >= 80.0 and dz >= 60.0:
            if (bb["min"][2] - gmin[2]) <= 200.0:
                if left_z_inner is None or bb["max"][2] > left_z_inner:
                    left_z_inner = bb["max"][2]
            elif (gmax[2] - bb["max"][2]) <= 200.0:
                if right_z_inner is None or bb["min"][2] < right_z_inner:
                    right_z_inner = bb["min"][2]
        # 主端梁（沿 Z >= 1500mm，截面 dx <= 200mm，dy >= 100mm，位于前后端）
        if dz >= 1500.0 and 60.0 <= dx <= 200.0 and dy >= 100.0:
            if (bb["min"][0] - gmin[0]) <= 200.0:
                if front_x_inner is None or bb["max"][0] > front_x_inner:
                    front_x_inner = bb["max"][0]
            elif (gmax[0] - bb["max"][0]) <= 200.0:
                if back_x_inner is None or bb["min"][0] < back_x_inner:
                    back_x_inner = bb["min"][0]

    # 4. 找出四角内立柱（沿 Y >= 1800, 截面 >= 100x100，非最外角柱但靠近箱体四角 <= 500mm）
    aligned = []
    replaced_old = []
    for i, it in enumerate(infos):
        if it.get("suppressed") or not it.get("dims") or not it.get("bbox"):
            continue
        dx, dy, dz = it["dims"]
        sd = sorted(it["dims"])
        bb = it["bbox"]
        if not (dy >= 1800.0 and 100.0 <= dx <= 400.0 and 100.0 <= dz <= 400.0):
            continue
        # 排除最外 4 根角柱
        at_x_outer = (bb["min"][0] - gmin[0]) <= 60.0 or (gmax[0] - bb["max"][0]) <= 60.0
        at_z_outer = (bb["min"][2] - gmin[2]) <= 60.0 or (gmax[2] - bb["max"][2]) <= 60.0
        if at_x_outer and at_z_outer:
            continue
        # 仅处理靠近箱体四角区域的内立柱
        near_front = (bb["min"][0] - gmin[0]) <= 500.0
        near_back = (gmax[0] - bb["max"][0]) <= 500.0
        near_left = (bb["min"][2] - gmin[2]) <= 500.0
        near_right = (gmax[2] - bb["max"][2]) <= 500.0
        if not ((near_front or near_back) and (near_left or near_right)):
            continue

        move_x = 0.0
        move_z = 0.0
        if near_front and front_x_inner is not None:
            move_x = round(front_x_inner - bb["min"][0], 3)
        elif near_back and back_x_inner is not None:
            move_x = round(back_x_inner - bb["max"][0], 3)
        if near_left and left_z_inner is not None:
            move_z = round(left_z_inner - bb["min"][2], 3)
        elif near_right and right_z_inner is not None:
            move_z = round(right_z_inner - bb["max"][2], 3)

        pos_label = (u"前端" if near_front else u"后端") + (u"左侧" if near_left else u"右侧")
        rec = {
            "index": it["index"],
            "pos": pos_label,
            "dx_mm": move_x,
            "dz_mm": move_z,
            "before_x": [bb["min"][0], bb["max"][0]],
            "before_z": [bb["min"][2], bb["max"][2]],
            "status": u"",
        }
        if abs(move_x) <= 0.05 and abs(move_z) <= 0.05:
            rec["status"] = u"已对齐无需移动"
            aligned.append(rec)
            continue
        if abs(move_x) > 30.0 or abs(move_z) > 30.0:
            rec["status"] = u"偏移过大(超出30mm安全阈值)，跳过"
            aligned.append(rec)
            continue

        c_body = bodies[i][1]
        try:
            vec = Vector.Create(move_x / MM, 0.0, move_z / MM)
            m_obj = getattr(c_body, "Master", None)
            m_cnt = master_counts.get(m_obj.GetHashCode(), 1) if m_obj is not None else 1
            if m_cnt <= 1:
                Move.Translate(BodySelection.Create(c_body), vec, MoveOptions(), None)
                rec["after_x"] = [round(bb["min"][0] + move_x, 2), round(bb["max"][0] + move_x, 2)]
                rec["after_z"] = [round(bb["min"][2] + move_z, 2), round(bb["max"][2] + move_z, 2)]
                rec["status"] = u"已平移对齐(dX=%+.2f, dZ=%+.2f mm)" % (move_x, move_z)
            else:
                ccopy = _copy_modeler_body_world(c_body, api)
                ccopy.Transform(Matrix.CreateTranslation(vec))
                def _mk():
                    DesignBody.Create(doc.MainPart, u"内立柱_%s" % pos_label, ccopy)
                if wb is not None:
                    wb.ExecuteTask(u"Create Aligned Column", _mk)
                else:
                    _mk()
                replaced_old.append(c_body)
                rec["after_x"] = [round(bb["min"][0] + move_x, 2), round(bb["max"][0] + move_x, 2)]
                rec["after_z"] = [round(bb["min"][2] + move_z, 2), round(bb["max"][2] + move_z, 2)]
                rec["status"] = u"已独立重建并对齐(dX=%+.2f, dZ=%+.2f mm)" % (move_x, move_z)
        except Exception:
            rec["status"] = u"异常: " + (u"%s" % traceback.format_exc())[-200:]
        _trace(u"align_col %s idx=%d dX=%+.2f dZ=%+.2f -> %s" % (
            pos_label, it["index"], move_x, move_z, rec["status"]))
        aligned.append(rec)

    if replaced_old:
        def _hide():
            for b in replaced_old:
                try:
                    m_obj = getattr(b, "Master", None)
                    m_cnt = master_counts.get(m_obj.GetHashCode(), 1) if m_obj is not None else 1
                    if m_cnt <= 1 and m_obj is not None:
                        m_obj.IsSuppressed = True
                except Exception:
                    pass
                try:
                    b.SetVisibility(None, False)
                except Exception:
                    pass
        if wb is not None:
            wb.ExecuteTask(u"Hide Old Columns", _hide)
        else:
            _hide()
        _set_physics_suppress(replaced_old, True, api)

    saved = False
    moved_n = sum(1 for x in aligned if u"对齐(" in x["status"])
    if save and moved_n > 0:
        def _sv():
            doc.Save()
        if wb is not None:
            wb.ExecuteTask(u"MeshKit Save Align Columns", _sv)
        else:
            _sv()
        saved = True

    return {
        "ok": True,
        "refs": {"left_z_inner": left_z_inner, "right_z_inner": right_z_inner,
                 "front_x_inner": front_x_inner, "back_x_inner": back_x_inner},
        "moved_count": moved_n,
        "columns": aligned,
        "saved": saved,
    }


def fix_top_plate_gaps(doc, bodies, infos, api, save=True):
    """自动识别顶部端头连接板与上纵梁/主横梁之间的小间隙，执行「连接板平移贴合 + 所属梁端面延长」"""
    Direction = api["Direction"]
    Matrix = api["Matrix"]
    Vector = api["Vector"]
    DesignBody = api["DesignBody"]
    BodySelection = api["BodySelection"]
    FaceSelection = api["FaceSelection"]
    Move = api["Move"]
    MoveOptions = api["MoveOptions"]
    ExtrudeFaces = api["ExtrudeFaces"]
    ExtrudeFaceOptions = api["ExtrudeFaceOptions"]
    wb = api.get("WriteBlock")

    # 1. 计算整箱活跃体包围盒
    gmin, gmax = None, None
    for it in infos:
        if it.get("suppressed") or not it.get("bbox"):
            continue
        bb = it["bbox"]
        if gmin is None:
            gmin = list(bb["min"])
            gmax = list(bb["max"])
        else:
            for k in range(3):
                if bb["min"][k] < gmin[k]:
                    gmin[k] = bb["min"][k]
                if bb["max"][k] > gmax[k]:
                    gmax[k] = bb["max"][k]
    if gmin is None:
        return {"ok": False, "error": u"no active bodies"}

    # 2. 统计每个 Master 的共享次数（避免误移共享件的其他实例）
    master_counts = {}
    for _, b in bodies:
        try:
            m = getattr(b, "Master", None)
            if m is not None:
                k = id(m)
                master_counts[k] = master_counts.get(k, 0) + 1
        except Exception:
            pass

    def _axis_gaps(b1, b2):
        return [max(b1["min"][k] - b2["max"][k], b2["min"][k] - b1["max"][k]) for k in range(3)]

    def _face_axis_range_mm(face, ax):
        box = face.Shape.GetBoundingBox(Matrix.Identity)
        vals = []
        for pt in box.Corners:
            vals.append(float(pt.X if ax == 0 else (pt.Y if ax == 1 else pt.Z)) * MM)
        return min(vals), max(vals)

    # 3. 找出顶部薄端头连接板（位于顶部区域、水平法向薄板：厚<=12mm, 宽30~200, 长60~300）
    plate_idxs = []
    for i, it in enumerate(infos):
        if it.get("suppressed") or not it.get("dims") or not it.get("bbox"):
            continue
        bb = it["bbox"]
        dims = it["dims"]
        sd = sorted(dims)
        if not (sd[0] <= 12.0 and 30.0 <= sd[1] <= 200.0 and 60.0 <= sd[2] <= 300.0):
            continue
        if not (bb["min"][1] >= gmax[1] - 350.0 and bb["max"][1] <= gmax[1] - 50.0):
            continue
        if not ((dims[0] <= 12.0 or dims[2] <= 12.0) and dims[1] > 20.0):
            continue
        plate_idxs.append(i)

    # 4. 为每块连接板识别所属梁（0mm贴合侧）与目标支撑梁（0.2~15mm间隙侧）
    plan = []
    already_ok = []
    for pi in plate_idxs:
        pit = infos[pi]
        pb = pit["bbox"]
        pdims = pit["dims"]
        ax = 0 if pdims[0] <= 12.0 else 2
        oth = 2 - ax

        owner_idx = None
        owner_side = 0
        target_idx = None
        target_gap = None
        target_side = 0
        overlap_cands = []

        for oi, oit in enumerate(infos):
            if oi == pi or oit.get("suppressed") or not oit.get("dims") or not oit.get("bbox"):
                continue
            # 只与梁/柱/结构件配对（排除其他薄小连接板）
            if max(oit["dims"]) < 200.0:
                continue
            ob = oit["bbox"]
            g = _axis_gaps(pb, ob)
            # 在 Y 和另一个水平方向上必须有明显投影重叠
            if g[1] >= -5.0 or g[oth] >= -5.0:
                continue
            # 检查沿法向 ax 的位置关系
            if abs(g[ax]) <= 0.5:
                # 紧贴：判断在 +ax 侧还是 -ax 侧
                side = 1 if ob["min"][ax] >= pb["max"][ax] - 1.0 else (-1 if ob["max"][ax] <= pb["min"][ax] + 1.0 else 0)
                if side != 0:
                    owner_idx = oi
                    owner_side = side
            elif 0.2 < g[ax] <= 15.0:
                side = 1 if ob["min"][ax] >= pb["max"][ax] else -1
                if target_gap is None or g[ax] < target_gap:
                    target_gap = g[ax]
                    target_idx = oi
                    target_side = side
            elif g[ax] < -0.5:
                overlap_cands.append(oi)

        if owner_idx is None:
            already_ok.append({"plate_idx": pit["index"], "status": u"未找到贴合所属梁，跳过"})
            continue

        # 目标梁必须在所属梁的对侧
        if target_idx is not None and target_side == -owner_side:
            touch_coord = pb["max"][ax] if owner_side == 1 else pb["min"][ax]
            plan.append({
                "pi": pi, "owner_i": owner_idx, "target_i": target_idx,
                "ax": ax, "dir_sign": target_side, "gap_mm": round(target_gap, 3),
                "touch_coord": touch_coord,
            })
        else:
            # 检查对侧是否有包围盒重叠的槽钢/工字钢（如 idx=847 对 idx=882），实测 3D 最小距离
            best_sep = None
            best_oi = None
            try:
                pm = _copy_modeler_body_world(bodies[pi][1], api)
                for oi in overlap_cands:
                    om = _copy_modeler_body_world(bodies[oi][1], api)
                    sep = pm.GetClosestSeparation(om)
                    dmm = round(float(sep.Distance) * MM, 3)
                    if best_sep is None or dmm < best_sep:
                        best_sep = dmm
                        best_oi = oi
            except Exception:
                pass
            if best_sep is not None and 0.2 < best_sep <= 15.0:
                touch_coord = pb["max"][ax] if owner_side == 1 else pb["min"][ax]
                plan.append({
                    "pi": pi, "owner_i": owner_idx, "target_i": best_oi,
                    "ax": ax, "dir_sign": -owner_side, "gap_mm": best_sep,
                    "touch_coord": touch_coord,
                })
            else:
                already_ok.append({
                    "plate_idx": pit["index"],
                    "owner_idx": infos[owner_idx]["index"],
                    "sep_mm": best_sep if best_sep is not None else 0.0,
                    "status": u"已贴合无需移动",
                })

    # 5. 逐处执行「连接板平移 + 所属梁端面延长」，并实测 3D 最小间距闭环验证
    fixed = []
    replaced_old = []
    for item in plan:
        pi = item["pi"]
        oi = item["owner_i"]
        ti = item["target_i"]
        ax = item["ax"]
        sign = item["dir_sign"]
        gap_mm = item["gap_mm"]
        touch_coord = item["touch_coord"]
        dist_m = gap_mm / MM
        d_vec = Direction.Create(float(sign), 0.0, 0.0) if ax == 0 else Direction.Create(0.0, 0.0, float(sign))
        ax_name = (u"+X" if sign > 0 else u"-X") if ax == 0 else (u"+Z" if sign > 0 else u"-Z")

        p_body = bodies[pi][1]
        o_body = bodies[oi][1]
        t_body = bodies[ti][1]

        rec = {
            "plate_idx": infos[pi]["index"],
            "owner_idx": infos[oi]["index"],
            "target_idx": infos[ti]["index"],
            "dir": ax_name,
            "gap_before_mm": gap_mm,
            "plate_moved": False,
            "beam_extended": False,
            "end_faces": 0,
            "sep_target_after_mm": None,
            "sep_owner_after_mm": None,
            "status": u"",
        }

        try:
            # Step 1: 平移连接板
            pm_cnt = master_counts.get(id(getattr(p_body, "Master", None)), 1)
            new_p_body = p_body
            if pm_cnt <= 1:
                Move.Translate(BodySelection.Create(p_body), d_vec, dist_m, MoveOptions(), None)
                rec["plate_moved"] = True
            else:
                pcopy = _copy_modeler_body_world(p_body, api)
                vx = (sign * dist_m) if ax == 0 else 0.0
                vz = (sign * dist_m) if ax == 2 else 0.0
                pcopy.Transform(Matrix.CreateTranslation(Vector.Create(vx, 0.0, vz)))
                created = [None]
                def _mk_p():
                    created[0] = DesignBody.Create(doc.MainPart, u"顶部连接板_%d" % infos[pi]["index"], pcopy)
                if wb is not None:
                    wb.ExecuteTask(u"Create Moved Plate", _mk_p)
                else:
                    _mk_p()
                new_p_body = created[0]
                replaced_old.append(p_body)
                rec["plate_moved"] = True

            # Step 2: 找出所属梁贴合端面并用 Move.Translate 沿同一方向延长 gap_mm（严禁用 ExtrudeFaces 避免自动合并吞掉连接板）
            end_faces = []
            for f in list(o_body.Faces or []):
                try:
                    f0, f1 = _face_axis_range_mm(f, ax)
                    if abs(f0 - touch_coord) <= 1.2 and abs(f1 - touch_coord) <= 1.2:
                        end_faces.append(f)
                except Exception:
                    pass
            rec["end_faces"] = len(end_faces)
            if end_faces:
                fsel = FaceSelection.Create(end_faces)
                Move.Translate(fsel, d_vec, dist_m, MoveOptions(), None)
                rec["beam_extended"] = True

            # Step 3: 实测修复后连接板两侧的真实 3D 最小距离
            try:
                pm_after = _copy_modeler_body_world(new_p_body, api)
                tm_after = _copy_modeler_body_world(t_body, api)
                om_after = _copy_modeler_body_world(o_body, api)
                rec["sep_target_after_mm"] = round(float(pm_after.GetClosestSeparation(tm_after).Distance) * MM, 3)
                rec["sep_owner_after_mm"] = round(float(pm_after.GetClosestSeparation(om_after).Distance) * MM, 3)
            except Exception:
                pass

            if rec["plate_moved"] and rec["beam_extended"]:
                rec["status"] = u"已修复(平移+延长 %.2fmm)" % gap_mm
            elif rec["plate_moved"]:
                rec["status"] = u"已平移连接板，但未找到梁端面"
        except Exception:
            rec["status"] = u"异常: " + (u"%s" % traceback.format_exc())[-200:]
        _trace(u"fix_plate idx=%d owner=%d target=%d dir=%s gap=%.2f -> %s (t=%s o=%s)" % (
            rec["plate_idx"], rec["owner_idx"], rec["target_idx"], ax_name, gap_mm,
            rec["status"], rec["sep_target_after_mm"], rec["sep_owner_after_mm"]))
        fixed.append(rec)

    if replaced_old:
        def _hide_old():
            for b in replaced_old:
                try:
                    m = getattr(b, "Master", None)
                    if m is not None:
                        m.IsSuppressed = True
                    else:
                        b.IsSuppressed = True
                except Exception:
                    pass
                try:
                    b.SetVisibility(None, False)
                except Exception:
                    pass
            _set_physics_suppress(replaced_old, True, api)
        if wb is not None:
            wb.ExecuteTask(u"Suppress Old Plates", _hide_old)
        else:
            _hide_old()

    # 6. Case B：检查顶部已合并端板的横梁/次纵梁两端，若端面与相邻主梁仍有 0.2~15mm 间隙，
    #    将端头 6mm 端板区域的所有面整体沿间隙方向 Move.Translate（保持端板 6mm 厚度不变、同时自动延长梁身）
    beam_end_fixed = []
    for bi, bit in enumerate(infos):
        if bit.get("suppressed") or not bit.get("dims") or not bit.get("bbox"):
            continue
        bb = bit["bbox"]
        dims = bit["dims"]
        # 顶部水平梁（主长度 >= 400mm，高度 <= 180mm，位于顶部区域）
        if not (bb["min"][1] >= gmax[1] - 350.0 and bb["max"][1] <= gmax[1] - 50.0):
            continue
        if dims[1] > 180.0:
            continue
        if dims[0] >= 400.0 and dims[0] > dims[2] * 2.0 and dims[0] < 5000.0:
            ax = 0
        elif dims[2] >= 400.0 and dims[2] > dims[0] * 2.0 and dims[2] < 5000.0:
            ax = 2
        else:
            continue
        oth = 2 - ax
        b_body = bodies[bi][1]

        for sign in (-1, 1):
            end_coord = bb["min"][ax] if sign < 0 else bb["max"][ax]
            best_ti = None
            best_gap = None
            for ti, tit in enumerate(infos):
                if ti == bi or tit.get("suppressed") or not tit.get("dims") or not tit.get("bbox"):
                    continue
                if max(tit["dims"]) < 500.0:
                    continue
                tb = tit["bbox"]
                g = _axis_gaps(bb, tb)
                if g[1] >= -5.0 or g[oth] >= -5.0:
                    continue
                if sign < 0:
                    gap_ax = bb["min"][ax] - tb["max"][ax]
                else:
                    gap_ax = tb["min"][ax] - bb["max"][ax]
                if 0.2 < gap_ax <= 15.0:
                    if best_gap is None or gap_ax < best_gap:
                        best_gap = gap_ax
                        best_ti = ti
            if best_ti is None:
                # 若目标梁带端板导致包围盒在 ax 方向重叠（如 890 对带端板的 885），用 3D GetClosestSeparation 精确测端面实距
                try:
                    bm_chk = _copy_modeler_body_world(b_body, api)
                    for ti, tit in enumerate(infos):
                        if ti == bi or tit.get("suppressed") or not tit.get("dims") or not tit.get("bbox"):
                            continue
                        if max(tit["dims"]) < 500.0:
                            continue
                        tb = tit["bbox"]
                        g = _axis_gaps(bb, tb)
                        if g[1] >= -5.0 or g[oth] >= -5.0:
                            continue
                        if g[ax] <= 0.2:
                            tm_chk = _copy_modeler_body_world(bodies[ti][1], api)
                            sep = bm_chk.GetClosestSeparation(tm_chk)
                            dmm = float(sep.Distance) * MM
                            pa = sep.PointA
                            pa_ax = float(pa.X if ax == 0 else pa.Z) * MM
                            if 0.2 < dmm <= 15.0 and abs(pa_ax - end_coord) <= 2.0:
                                if best_gap is None or dmm < best_gap:
                                    best_gap = dmm
                                    best_ti = ti
                except Exception:
                    pass
            if best_ti is None:
                continue
            gap_mm = round(best_gap, 3)
            dist_m = gap_mm / MM
            d_vec = Direction.Create(float(sign), 0.0, 0.0) if ax == 0 else Direction.Create(0.0, 0.0, float(sign))
            ax_name = (u"+X" if sign > 0 else u"-X") if ax == 0 else (u"+Z" if sign > 0 else u"-Z")
            rec = {
                "beam_idx": bit["index"],
                "target_idx": infos[best_ti]["index"],
                "dir": ax_name,
                "gap_before_mm": gap_mm,
                "moved_faces": 0,
                "sep_target_after_mm": None,
                "status": u"",
            }
            try:
                # 选中端头 6mm 端板区域内的所有面（保持端板厚度与孔位完整平移，同时自动拉长梁身）
                lo = (end_coord - 0.5) if sign < 0 else (end_coord - 6.5)
                hi = (end_coord + 6.5) if sign < 0 else (end_coord + 0.5)
                end_faces = []
                for f in list(b_body.Faces or []):
                    try:
                        f0, f1 = _face_axis_range_mm(f, ax)
                        if f0 >= lo and f1 <= hi:
                            end_faces.append(f)
                    except Exception:
                        pass
                rec["moved_faces"] = len(end_faces)
                if end_faces:
                    Move.Translate(FaceSelection.Create(end_faces), d_vec, dist_m, MoveOptions(), None)
                    try:
                        bm_after = _copy_modeler_body_world(b_body, api)
                        tm_after = _copy_modeler_body_world(bodies[best_ti][1], api)
                        rec["sep_target_after_mm"] = round(float(bm_after.GetClosestSeparation(tm_after).Distance) * MM, 3)
                    except Exception:
                        pass
                    rec["status"] = u"已修复(端板整体平移+梁延长 %.2fmm)" % gap_mm
                else:
                    rec["status"] = u"未找到端头面"
            except Exception:
                rec["status"] = u"异常: " + (u"%s" % traceback.format_exc())[-200:]
            _trace(u"fix_beam_end idx=%d target=%d dir=%s gap=%.2f faces=%d -> %s (sep=%s)" % (
                rec["beam_idx"], rec["target_idx"], ax_name, gap_mm, rec["moved_faces"],
                rec["status"], rec["sep_target_after_mm"]))
            beam_end_fixed.append(rec)

    saved = False
    if save and (fixed or beam_end_fixed):
        def _sv():
            doc.Save()
        if wb is not None:
            wb.ExecuteTask(u"MeshKit Save Top Plate Fix", _sv)
        else:
            _sv()
        saved = True

    return {
        "ok": True,
        "fixed_count": sum(1 for x in fixed if x["plate_moved"] and x["beam_extended"]) + sum(1 for x in beam_end_fixed if x["moved_faces"] > 0 and u"已修复" in x["status"]),
        "total_planned": len(plan) + len(beam_end_fixed),
        "fixed": fixed,
        "beam_end_fixed": beam_end_fixed,
        "already_ok": already_ok,
        "saved": saved,
    }


def cut_wall_frame_openings(doc, bodies, infos, api, save=True):
    """自动识别侧壁上的百叶窗/小窗外框闭合矩形，将框内波纹板布尔切除掏空"""
    build_scan_summary(infos)
    Array = api["Array"]
    DesignBody = api["DesignBody"]
    Plane = api["Plane"]
    Frame = api["Frame"]
    Point = api["Point"]
    PointUV = api["PointUV"]
    Direction = api["Direction"]
    RectangleProfile = api["RectangleProfile"]
    ModelerBody = api["ModelerBody"]
    wb = api.get("WriteBlock")

    # 1. 找出所有未抑制的长侧壁波纹板（沿 X 长、Z 薄）
    wall_idxs = []
    for i, it in enumerate(infos):
        if it.get("suppressed") or not it.get("dims") or not it.get("bbox"):
            continue
        dx, dy, dz = it["dims"]
        if dx >= 5000.0 and dy >= 1800.0 and dz <= 80.0:
            wall_idxs.append(i)

    # 2. 找出所有未抑制的开孔外框条，并按空间邻接聚合成闭合矩形框
    frame_idxs = [i for i, it in enumerate(infos)
                  if (not it.get("suppressed")) and it.get("category") == u"开孔外框 · 百叶窗/小窗外框"]
    visited = set()
    clusters = []
    for i in frame_idxs:
        if i in visited:
            continue
        comp = [i]
        visited.add(i)
        q = [i]
        while q:
            cur = q.pop(0)
            for j in frame_idxs:
                if j in visited:
                    continue
                if _bbox_touch(infos[cur].get("bbox"), infos[j].get("bbox"), tol=15.0):
                    visited.add(j)
                    comp.append(j)
                    q.append(j)
        clusters.append(comp)

    # 3. 为每个矩形框计算外边框包络矩形 (X, Y) 并归属到最近的侧壁波纹板
    #    工程接触逻辑：波纹板应沿窗口外框的外边缘开孔（外框嵌入开孔并与波纹板边缘贴合接触），
    #    不能只切内孔，否则外框型材与波纹板会产生实体重叠干涉。
    wall_openings = {}
    for comp in clusters:
        bars = [infos[k] for k in comp]
        hbars = sorted([b for b in bars if b["dims"][0] > b["dims"][1]], key=lambda x: x["center"][1])
        vbars = sorted([b for b in bars if b["dims"][1] > b["dims"][0]], key=lambda x: x["center"][0])
        if len(hbars) < 2 or len(vbars) < 2:
            continue
        ox0 = min(b["bbox"]["min"][0] for b in bars)
        ox1 = max(b["bbox"]["max"][0] for b in bars)
        oy0 = min(b["bbox"]["min"][1] for b in bars)
        oy1 = max(b["bbox"]["max"][1] for b in bars)
        if ox1 - ox0 <= 10.0 or oy1 - oy0 <= 10.0:
            continue
        z_avg = sum(b["center"][2] for b in bars) / float(len(bars))
        best_wi = None
        best_dz = None
        for wi in wall_idxs:
            wz = infos[wi]["center"][2]
            dd = abs(wz - z_avg)
            if best_dz is None or dd < best_dz:
                best_dz = dd
                best_wi = wi
        if best_wi is not None and best_dz <= 150.0:
            wbb_t = infos[best_wi]["bbox"]
            # 若框体顶/底边与波纹板边界齐平（<=2mm），切刀略微外延 5mm 避免共面布尔残留薄片
            cut_y0 = oy0 - 5.0 if abs(oy0 - wbb_t["min"][1]) <= 2.0 else oy0
            cut_y1 = oy1 + 5.0 if abs(oy1 - wbb_t["max"][1]) <= 2.0 else oy1
            wall_openings.setdefault(best_wi, []).append({
                "x0": ox0, "x1": ox1, "y0": cut_y0, "y1": cut_y1,
                "w_mm": round(ox1 - ox0, 1), "h_mm": round(oy1 - oy0, 1),
            })

    summary = []
    new_walls = []
    old_walls = []
    for wi in sorted(wall_openings.keys()):
        ops = wall_openings[wi]
        w_info = infos[wi]
        w_body = bodies[wi][1]
        wname = w_info.get("name") or (u"波纹板_%d" % wi)
        wbb = w_info["bbox"]
        z0_m = (wbb["min"][2] - 50.0) / MM
        depth_m = ((wbb["max"][2] - wbb["min"][2]) + 100.0) / MM
        vol_before = float(w_info.get("volume_mm3") or 0.0)
        rec = {"wall": wname, "openings": len(ops),
               "sizes": [u"%.0fx%.0f" % (o["w_mm"], o["h_mm"]) for o in ops],
               "vol_before_mm3": round(vol_before, 1), "vol_after_mm3": None, "status": u""}
        try:
            wcopy = _copy_modeler_body_world(w_body, api)
            cutters = []
            for o in ops:
                cx_m = ((o["x0"] + o["x1"]) * 0.5) / MM
                cy_m = ((o["y0"] + o["y1"]) * 0.5) / MM
                w_m = (o["x1"] - o["x0"]) / MM
                h_m = (o["y1"] - o["y0"]) / MM
                pl = Plane.Create(Frame.Create(Point.Create(cx_m, cy_m, z0_m), Direction.DirX, Direction.DirY))
                prof = RectangleProfile(pl, w_m, h_m, PointUV.Origin, 0.0)
                cutters.append(ModelerBody.ExtrudeProfile(prof, depth_m))
            wcopy.Subtract(Array[type(cutters[0])](cutters))
            vol_after = round(float(wcopy.Volume) * MM3, 1)
            rec["vol_after_mm3"] = vol_after
            rec["vol_removed_mm3"] = round(vol_before - vol_after, 1)
            if vol_before - vol_after > 100.0:
                rec["status"] = u"已成功开孔 %d 处" % len(ops)
                new_walls.append((wname, wcopy))
                old_walls.append(w_body)
            else:
                rec["status"] = u"框内已为空，无需切除"
        except Exception:
            rec["status"] = u"Subtract 异常: " + (u"%s" % traceback.format_exc())[-220:]
        _trace(u"cut_wall %s openings=%d vol=%.1f->%s" % (wname, len(ops), vol_before, rec["vol_after_mm3"]))
        summary.append(rec)

    saved = False
    if new_walls:
        def _apply():
            for wname, wcopy in new_walls:
                DesignBody.Create(doc.MainPart, wname, wcopy)
            for b in old_walls:
                try:
                    m = getattr(b, "Master", None)
                    if m is not None:
                        m.IsSuppressed = True
                    else:
                        b.IsSuppressed = True
                except Exception:
                    pass
                try:
                    b.SetVisibility(None, False)
                except Exception:
                    pass
            _set_physics_suppress(old_walls, True, api)
            if save:
                doc.Save()

        try:
            if wb is not None:
                wb.ExecuteTask(u"MeshKit Cut Wall Openings", _apply)
            else:
                _apply()
            saved = bool(save)
            _trace(u"cut wall openings saved=%s" % saved)
        except Exception:
            err_txt = (u"%s" % traceback.format_exc())[-300:]
            _trace(u"cut_wall apply failed: %s" % err_txt)
            return {"ok": False, "walls": summary, "saved": False, "error": err_txt}
    return {"ok": True, "walls": summary, "saved": saved}


def merge_tanks_with_attachments(doc, bodies, infos, api, save=True):
    """将储罐附带件（如未合并的法兰/块）与相邻储罐布尔合并为整体"""
    Array = api["Array"]
    DesignBody = api["DesignBody"]
    wb = api.get("WriteBlock")

    # 先跑一次分类，拿到精确的储罐与储罐附带件列表
    build_scan_summary(infos)
    tank_idxs = [i for i, it in enumerate(infos)
                 if (not it.get("suppressed")) and it.get("category") == u"核心载荷 · 储罐"]
    att_idxs = [i for i, it in enumerate(infos)
                if (not it.get("suppressed")) and it.get("category") == u"核心载荷 · 储罐附带件(待合并)"]
    if not tank_idxs or not att_idxs:
        return {"ok": True, "merged_tanks": [], "saved": False,
                "note": u"未发现待合并的储罐附带件"}

    # 将每个附带件分配给紧贴它的储罐
    tank_atts = {}
    for ai in att_idxs:
        abb = infos[ai].get("bbox")
        best_ti = None
        for ti in tank_idxs:
            if _bbox_touch(infos[ti].get("bbox"), abb, tol=8.0):
                best_ti = ti
                break
        if best_ti is not None:
            tank_atts.setdefault(best_ti, []).append(ai)

    summary = []
    new_tanks = []
    old_to_hide = []
    t_no = 0
    for ti in sorted(tank_atts.keys()):
        t_no += 1
        ais = tank_atts[ti]
        tname = u"储罐_合并%d" % t_no
        bs = [bodies[ti][1]] + [bodies[ai][1] for ai in ais]
        vol_before = round(sum(float(infos[k].get("volume_mm3") or 0.0) for k in ([ti] + ais)), 1)
        rec = {"tank": tname, "before_bodies": len(bs), "attachments": len(ais),
               "vol_before_mm3": vol_before, "vol_after_mm3": None, "status": u""}
        try:
            merged = _copy_modeler_body_world(bodies[ti][1], api)
            merged_att_bodies = []
            att_notes = []
            Matrix = api["Matrix"]
            Vector = api["Vector"]
            Collision = api["Collision"]
            for ai in ais:
                ab = bodies[ai][1]
                acopy = _copy_modeler_body_world(ab, api)
                gap_mm = 0.0
                pushed = False
                try:
                    col = merged.GetCollision(acopy)
                    is_inter = bool(col & Collision.Intersect)
                except Exception:
                    is_inter = False
                if not is_inter:
                    try:
                        sep = merged.GetClosestSeparation(acopy)
                        gap_mm = float(sep.Distance) * MM
                        if gap_mm <= 80.0:
                            pa, pb = sep.PointA, sep.PointB
                            vx = float(pa.X) - float(pb.X)
                            vy = float(pa.Y) - float(pb.Y)
                            vz = float(pa.Z) - float(pb.Z)
                            vlen = (vx * vx + vy * vy + vz * vz) ** 0.5
                            if vlen > 1e-9:
                                # 沿最近点连线贴合后再向储罐内部微推 2mm 确保布尔合并无缝单连通
                                push = (vlen + 0.002) / vlen
                                tr = Matrix.CreateTranslation(Vector.Create(vx * push, vy * push, vz * push))
                                acopy.Transform(tr)
                                pushed = True
                    except Exception:
                        pass
                # 逐个尝试 Unite，确保单个异常不拖垮整组
                cand = merged.Copy()
                cand.Unite(Array[type(acopy)]([acopy]))
                pcs = []
                try:
                    pcs = list(cand.SeparatePieces() or [])
                except Exception:
                    pcs = [cand]
                if len(pcs) <= 1:
                    merged = cand
                    merged_att_bodies.append(ab)
                    if pushed:
                        att_notes.append(u"idx%d(自动消除%.2fmm间隙后合并)" % (infos[ai]["index"], gap_mm))
                    else:
                        att_notes.append(u"idx%d(直接合并)" % infos[ai]["index"])
                else:
                    att_notes.append(u"idx%d(未连通gap=%.2fmm,pieces=%d)" % (infos[ai]["index"], gap_mm, len(pcs)))

            rec["pieces"] = 1 if merged_att_bodies else len(ais) + 1
            rec["vol_after_mm3"] = round(float(merged.Volume) * MM3, 1)
            rec["details"] = att_notes
            if merged_att_bodies:
                rec["status"] = u"已合并 %d/%d 个附带件为 1 个整体" % (len(merged_att_bodies), len(ais))
                new_tanks.append((tname, merged, [bodies[ti][1]] + merged_att_bodies))
                old_to_hide.append(bodies[ti][1])
                old_to_hide.extend(merged_att_bodies)
            else:
                rec["status"] = u"无附带件可单连通合并"
        except Exception:
            rec["status"] = u"Unite 异常: " + (u"%s" % traceback.format_exc())[-220:]
        _trace(u"merge_tank %s before=%d merged_atts=%s vol=%.1f->%s" % (
            tname, len(bs), len(old_to_hide), vol_before, rec["vol_after_mm3"]))
        summary.append(rec)

    saved = False
    if new_tanks:
        def _apply():
            for tname, merged, bs in new_tanks:
                DesignBody.Create(doc.MainPart, tname, merged)
            for b in old_to_hide:
                try:
                    m = getattr(b, "Master", None)
                    if m is not None:
                        m.IsSuppressed = True
                    else:
                        b.IsSuppressed = True
                except Exception:
                    pass
                try:
                    b.SetVisibility(None, False)
                except Exception:
                    pass
            if old_to_hide:
                _set_physics_suppress(old_to_hide, True, api)
            if save:
                doc.Save()

        try:
            if wb is not None:
                wb.ExecuteTask(u"MeshKit Merge Tanks", _apply)
            else:
                _apply()
            saved = bool(save)
            _trace(u"merged tanks created and saved=%s" % saved)
        except Exception:
            err_txt = (u"%s" % traceback.format_exc())[-300:]
            _trace(u"merge_tanks apply failed: %s" % err_txt)
            return {"ok": False, "merged_tanks": summary, "saved": False, "error": err_txt}
    return {"ok": True, "merged_tanks": summary, "saved": saved}


def merge_corrugated_walls(doc, bodies, infos, api, save=True):
    """将集装箱四周每个单面的多块拼接波纹板分别合并为 1 个整体（左/右/前/后）"""
    # 先算出整箱包围盒
    gmin, gmax = None, None
    for it in infos:
        bb = it.get("bbox")
        if not bb:
            continue
        if gmin is None:
            gmin = list(bb["min"])
            gmax = list(bb["max"])
        else:
            for k in range(3):
                if bb["min"][k] < gmin[k]:
                    gmin[k] = bb["min"][k]
                if bb["max"][k] > gmax[k]:
                    gmax[k] = bb["max"][k]
    if gmin is None:
        return {"ok": False, "error": u"no bbox"}

    # 按位置将四周外波纹板分为 4 个单面组（要求未抑制、薄波纹大板：厚<=65mm，高>=1800mm，宽>=400mm）
    wall_groups = {
        u"左侧波纹板": [],
        u"右侧波纹板": [],
        u"前端波纹板": [],
        u"后端波纹板": [],
    }
    for i, it in enumerate(infos):
        if it.get("suppressed") or not it.get("dims") or not it.get("center"):
            continue
        dx, dy, dz = it["dims"]
        cx, cy, cz = it["center"]
        sd = sorted(it["dims"])
        if not (sd[0] <= 65.0 and dy >= 1800.0 and sd[1] >= 400.0):
            continue
        # 左右侧壁：dz <= 65mm，贴近 Z_min 或 Z_max
        if dz <= 65.0 and dx >= 400.0:
            if (cz - gmin[2]) <= 300.0:
                wall_groups[u"左侧波纹板"].append((i, bodies[i][1]))
            elif (gmax[2] - cz) <= 300.0:
                wall_groups[u"右侧波纹板"].append((i, bodies[i][1]))
        # 前后端壁：dx <= 65mm，贴近 X_min 或 X_max
        elif dx <= 65.0 and dz >= 400.0:
            if (cx - gmin[0]) <= 300.0:
                wall_groups[u"前端波纹板"].append((i, bodies[i][1]))
            elif (gmax[0] - cx) <= 300.0:
                wall_groups[u"后端波纹板"].append((i, bodies[i][1]))

    Array = api["Array"]
    DesignBody = api["DesignBody"]
    wb = api.get("WriteBlock")
    summary = []
    old_bodies_to_hide = []
    new_walls = []

    # 第一步：先在内存中对 4 个单面分别拷贝到世界坐标并做 Modeler.Body.Unite（避免共享组件实例无法 Combine.Merge 的限制）
    for wname in (u"左侧波纹板", u"右侧波纹板", u"前端波纹板", u"后端波纹板"):
        items = wall_groups[wname]
        if len(items) < 2:
            summary.append({"wall": wname, "before": len(items), "after": len(items), "status": u"无需合并"})
            continue
        bs = [b for _, b in items]
        rec = {"wall": wname, "before": len(bs), "after": None, "status": u""}
        try:
            copies = [_copy_modeler_body_world(b, api) for b in bs]
            merged = copies[0]
            if len(copies) > 1:
                tools = Array[type(merged)](copies[1:])
                merged.Unite(tools)
            new_walls.append((wname, merged, bs, rec))
            old_bodies_to_hide.extend(bs)
            rec["after"] = 1
            rec["status"] = u"已合并为 1 个整体"
        except Exception:
            rec["status"] = u"Unite 异常: " + (u"%s" % traceback.format_exc())[-220:]
        _trace(u"unite_wall %s before=%d after=%s" % (wname, rec["before"], rec["after"]))
        summary.append(rec)

    # 第二步：统一在 WriteBlock 内创建 4 个新合并整体，并抑制隐藏原来的多块旧波纹板
    saved = False
    if new_walls:
        def _apply_merge():
            for wname, merged, bs, rec in new_walls:
                DesignBody.Create(doc.MainPart, wname, merged)
            for b in old_bodies_to_hide:
                try:
                    m = getattr(b, "Master", None)
                    if m is not None:
                        m.IsSuppressed = True
                    else:
                        b.IsSuppressed = True
                except Exception:
                    pass
                try:
                    b.SetVisibility(None, False)
                except Exception:
                    pass
            if old_bodies_to_hide:
                _set_physics_suppress(old_bodies_to_hide, True, api)
            if save:
                doc.Save()

        try:
            if wb is not None:
                wb.ExecuteTask(u"MeshKit Merge Corrugated Walls", _apply_merge)
            else:
                _apply_merge()
            saved = bool(save)
            _trace(u"merged walls created and saved=%s" % saved)
        except Exception:
            _trace(u"apply_merge failed: %s" % (u"%s" % traceback.format_exc())[-260:])
            return {"ok": False, "walls": summary, "saved": False,
                    "error": (u"%s" % traceback.format_exc())[-300:]}
    return {"ok": True, "walls": summary, "saved": saved}


def apply_suppress(doc, bodies, infos, api, dims_list, suppress_val=True,
                   tol_mm=0.6, hide=True, save=True):
    """按尺寸规格列表批量抑制/取消抑制实体并保存（全自动 headless 写回）"""
    targets = [sorted([float(v) for v in d]) for d in (dims_list or []) if len(d) == 3]
    matched_idx = []
    for i, it in enumerate(infos):
        dims = it.get("dims")
        if not dims:
            continue
        s = sorted(dims)
        for t in targets:
            if all(abs(s[k] - t[k]) <= tol_mm for k in range(3)):
                matched_idx.append(i)
                break

    stats = {"matched": len(matched_idx), "changed": 0, "hidden": 0, "errors": 0, "saved": False}

    def _do():
        target_bs = [bodies[i][1] for i in matched_idx]
        if target_bs:
            _set_physics_suppress(target_bs, suppress_val, api)
        for i in matched_idx:
            b = bodies[i][1]
            try:
                m = getattr(b, "Master", None)
                if m is not None:
                    m.IsSuppressed = bool(suppress_val)
                else:
                    b.IsSuppressed = bool(suppress_val)
                infos[i]["suppressed"] = bool(suppress_val)
                stats["changed"] += 1
            except Exception:
                stats["errors"] += 1
            if hide:
                try:
                    b.SetVisibility(None, not bool(suppress_val))
                    stats["hidden"] += 1
                except Exception:
                    pass
        if save and stats["changed"] > 0:
            doc.Save()
            stats["saved"] = True

    wb = api.get("WriteBlock")
    if wb is not None:
        wb.ExecuteTask(u"MeshKit Batch Suppress", _do)
    else:
        _do()
    _trace(u"apply_suppress val=%s matched=%d changed=%d saved=%s" % (
        suppress_val, stats["matched"], stats["changed"], stats["saved"]))
    return stats


# ---------------------------------------------------------------- 对称
def check_symmetry(infos, tol=1.0, whitelist=None):
    white = whitelist or []
    items = []
    skipped = 0
    for it in infos:
        if it.get("suppressed") or not it.get("dims"):
            skipped += 1
            continue
        if any(x and x in it["name"] for x in white):
            skipped += 1
            continue
        items.append(it)

    used = [False] * len(items)
    groups = []
    for i in range(len(items)):
        if used[i]:
            continue
        base = sorted(items[i]["dims"])
        grp = [i]
        used[i] = True
        for j in range(i + 1, len(items)):
            if used[j]:
                continue
            d = sorted(items[j]["dims"])
            if all(abs(d[k] - base[k]) <= 0.5 for k in range(3)):
                grp.append(j)
                used[j] = True
        if len(grp) >= 2:
            groups.append(grp)

    issues = []
    checked = 0
    for grp in groups:
        for axis in (0, 1, 2):
            vals = sorted(items[i]["center"][axis] for i in grp)
            mid = (vals[0] + vals[-1]) / 2.0
            taken = {}
            for ii in grp:
                if ii in taken:
                    continue
                ca = items[ii]["center"][axis]
                expect = 2 * mid - ca
                best, bd = None, None
                for jj in grp:
                    if jj == ii or jj in taken:
                        continue
                    dd = abs(items[jj]["center"][axis] - expect)
                    if bd is None or dd < bd:
                        best, bd = jj, dd
                if best is None:
                    continue
                taken[ii] = 1
                taken[best] = 1
                checked += 1
                if bd > tol:
                    issues.append({
                        "type": "asymmetry", "axis": "XYZ"[axis],
                        "a": items[ii]["name"], "b": items[best]["name"],
                        "expected": round(expect, 2),
                        "actual": round(items[best]["center"][axis], 2),
                        "deviation": round(bd, 2),
                        "suggest_shift": round(expect - items[best]["center"][axis], 2),
                    })
    return {"groups": len(groups), "checked": checked,
            "skipped": skipped, "issues": issues}


# ---------------------------------------------------------------- 距离/干涉
def _bbox_gap(a, b):
    out = []
    for k in range(3):
        out.append(max(a["min"][k] - b["max"][k], b["min"][k] - a["max"][k]))
    return out


def _pt_mm(pt):
    return [round(float(pt.X) * MM, 2),
            round(float(pt.Y) * MM, 2),
            round(float(pt.Z) * MM, 2)]


def _pt_dist_m(p1, p2):
    dx = float(p1.X) - float(p2.X)
    dy = float(p1.Y) - float(p2.Y)
    dz = float(p1.Z) - float(p2.Z)
    return (dx * dx + dy * dy + dz * dz) ** 0.5


def _shape_bbox_mm(shape, mat_id):
    box = shape.GetBoundingBox(mat_id)
    corners = list(box.Corners)
    xs = [float(p.X) for p in corners]
    ys = [float(p.Y) for p in corners]
    zs = [float(p.Z) for p in corners]
    mn = [min(xs) * MM, min(ys) * MM, min(zs) * MM]
    mx = [max(xs) * MM, max(ys) * MM, max(zs) * MM]
    center = [round((mn[k] + mx[k]) / 2.0, 2) for k in range(3)]
    dims = [round(mx[k] - mn[k], 2) for k in range(3)]
    return {"min": mn, "max": mx, "center": center, "dims": dims}


def _face_info(body_name, idx, df, mat_id):
    info = {
        "id": u"%s#F%d" % (body_name, idx),
        "body": body_name,
        "index": idx,
        "center": None,
        "area_mm2": None,
    }
    try:
        info["area_mm2"] = round(float(df.Area) * 1e6, 2)
    except Exception:
        try:
            info["area_mm2"] = round(float(df.Shape.Area) * 1e6, 2)
        except Exception:
            pass
    try:
        fb = _shape_bbox_mm(df.Shape, mat_id)
        info["center"] = fb["center"]
    except Exception:
        pass
    return info


def _candidate_faces_near_point(design_body, pt, mat_id, tol_m=5e-4, limit=6):
    """找出 DesignBody 上距离给定 Point 最近的若干候选 DesignFace（含序号）"""
    try:
        faces = list(design_body.Faces or [])
    except Exception:
        return []
    if not faces:
        return []
    scored = []
    px, py, pz = float(pt.X) * MM, float(pt.Y) * MM, float(pt.Z) * MM
    for idx, df in enumerate(faces):
        fshape = None
        try:
            fshape = df.Shape
        except Exception:
            continue
        if fshape is None:
            continue
        # 先用面 ContainsPoint 或 ProjectPoint 快速判定
        d_m = None
        try:
            if fshape.ContainsPoint(pt):
                d_m = 0.0
        except Exception:
            pass
        if d_m is None:
            try:
                ev = fshape.ProjectPoint(pt)
                if ev is not None and ev.Point is not None:
                    d_m = _pt_dist_m(ev.Point, pt)
            except Exception:
                pass
        if d_m is None:
            # 退化到包围盒距离
            try:
                fb = _shape_bbox_mm(fshape, mat_id)
                dx = max(fb["min"][0] - px, 0.0, px - fb["max"][0])
                dy = max(fb["min"][1] - py, 0.0, py - fb["max"][1])
                dz = max(fb["min"][2] - pz, 0.0, pz - fb["max"][2])
                d_m = ((dx * dx + dy * dy + dz * dz) ** 0.5) / MM
            except Exception:
                continue
        scored.append((d_m, idx, df))
    if not scored:
        return []
    scored.sort(key=lambda x: x[0])
    near = [x for x in scored if x[0] <= tol_m]
    if not near:
        near = scored[:limit]
    elif len(near) > limit:
        near = near[:limit]
    return near


def _find_closest_faces(body_a, name_a, pt_a, body_b, name_b, pt_b, mat_id):
    """在两个 DesignBody 中找出距离最近的一对 DesignFace"""
    cands_a = _candidate_faces_near_point(body_a, pt_a, mat_id)
    cands_b = _candidate_faces_near_point(body_b, pt_b, mat_id)
    if not cands_a or not cands_b:
        return None, None, None
    best_pair = None
    best_dist = None
    best_area_sum = -1.0
    for _, idx_a, dfa in cands_a:
        try:
            fa_s = dfa.Shape
            area_a = float(dfa.Area)
        except Exception:
            continue
        for _, idx_b, dfb in cands_b:
            try:
                fb_s = dfb.Shape
                area_b = float(dfb.Area)
                fsep = fa_s.GetClosestSeparation(fb_s)
                fd = float(fsep.Distance) * MM
            except Exception:
                continue
            area_sum = area_a + area_b
            # 距离更小优先；距离几乎相等（棱边共享面）时优先面积更大的贴合面
            if (best_dist is None or fd < best_dist - 1e-4 or
                    (abs(fd - best_dist) <= 1e-4 and area_sum > best_area_sum)):
                best_dist = fd
                best_area_sum = area_sum
                best_pair = (idx_a, dfa, idx_b, dfb)
    if best_pair is None:
        idx_a, dfa = cands_a[0][1], cands_a[0][2]
        idx_b, dfb = cands_b[0][1], cands_b[0][2]
        return (_face_info(name_a, idx_a, dfa, mat_id),
                _face_info(name_b, idx_b, dfb, mat_id), None)
    idx_a, dfa, idx_b, dfb = best_pair
    return (_face_info(name_a, idx_a, dfa, mat_id),
            _face_info(name_b, idx_b, dfb, mat_id),
            round(best_dist, 3))


def _classify_interference(vol_mm3, dims_mm, min_body_vol_mm3):
    """按干涉体积、穿透深度与占比给出初步分级"""
    min_dim = min(dims_mm) if dims_mm else 0.0
    ratio_pct = 0.0
    if min_body_vol_mm3 and min_body_vol_mm3 > 0:
        ratio_pct = (vol_mm3 / float(min_body_vol_mm3)) * 100.0
    if vol_mm3 <= 0.001:
        return (u"疑似建模误差", ratio_pct,
                u"布尔求交体积≈0（疑似贴合/面重合或容差问题）")
    if vol_mm3 < 1.0 or (min_dim <= 0.2 and ratio_pct < 1.0):
        return (u"疑似建模误差", ratio_pct,
                u"干涉体积 %.3f mm³，最小穿透 %.2f mm，占小体 %.2f%%" % (
                    vol_mm3, min_dim, ratio_pct))
    if (min_dim <= 1.5 and vol_mm3 <= 500.0 and ratio_pct < 5.0) or (
            min_dim <= 0.5 and ratio_pct < 10.0):
        return (u"疑似过盈配合", ratio_pct,
                u"薄层/浅穿透 %.2f mm，干涉体积 %.2f mm³，占小体 %.2f%%" % (
                    min_dim, vol_mm3, ratio_pct))
    return (u"真干涉", ratio_pct,
            u"干涉体积 %.2f mm³，穿透深度 %.2f mm，占小体 %.2f%%" % (
                vol_mm3, min_dim, ratio_pct))


def _copy_modeler_body_world(design_body, api):
    """获取 DesignBody / IDesignBody 在世界坐标系下的 Modeler.Body 独立副本（不修改原体）"""
    mat_id = api["Matrix"].Identity
    s = design_body.Shape
    if hasattr(s, "Copy"):
        return s.Copy()
    master = getattr(design_body, "Master", None)
    if master is not None and hasattr(master.Shape, "Copy"):
        orig_c = None
        try:
            orig_c = _shape_bbox_mm(s, mat_id)["center"]
        except Exception:
            pass
        tr = getattr(design_body, "TransformToMaster", None)
        c1 = master.Shape.Copy()
        if tr is None:
            return c1
        try:
            c1.Transform(tr.Inverse)
            if orig_c is not None:
                c1_c = _shape_bbox_mm(c1, mat_id)["center"]
                d1 = sum(abs(c1_c[k] - orig_c[k]) for k in range(3))
                if d1 > 1.0:
                    c2 = master.Shape.Copy()
                    c2.Transform(tr)
                    c2_c = _shape_bbox_mm(c2, mat_id)["center"]
                    d2 = sum(abs(c2_c[k] - orig_c[k]) for k in range(3))
                    if d2 < d1:
                        return c2
            return c1
        except Exception:
            return master.Shape.Copy()
    raise RuntimeError(u"cannot copy body shape: %s" % type(s))


def _boolean_intersect_copy(ba, bb, api, tmp_part=None):
    """在临时副本/临时文档中做布尔求交，不修改原模型。
    返回 (volume_mm3, center_mm, dims_mm, err_msg)
    """
    mat_id = api["Matrix"].Identity
    Array = api["Array"]
    try:
        ca = _copy_modeler_body_world(ba, api)
        cb = _copy_modeler_body_world(bb, api)
        arr = Array[type(cb)]([cb])
        ca.Intersect(arr)
        # 若提供了临时文档的 MainPart，把求交副本挂载校验后再删除，确保不触碰原文档
        tmp_db = None
        if tmp_part is not None:
            try:
                tmp_db = api["DesignBody"].Create(tmp_part, u"tmp_inter", ca)
                shape_res = tmp_db.Shape
            except Exception:
                shape_res = ca
        else:
            shape_res = ca
        vol_mm3 = 0.0
        try:
            vol_mm3 = round(float(shape_res.Volume) * MM3, 3)
        except Exception:
            vol_mm3 = 0.0
        center = None
        dims = None
        try:
            ib = _shape_bbox_mm(shape_res, mat_id)
            center = ib["center"]
            dims = ib["dims"]
        except Exception:
            pass
        if tmp_db is not None:
            try:
                tmp_db.Delete()
            except Exception:
                pass
        return vol_mm3, center, dims, None
    except Exception:
        return None, None, None, (u"%s" % traceback.format_exc())[-300:]


def check_pairs(bodies, infos, api, max_gap=3.0):
    gaps, interf, errs = [], [], []
    mat_id = api["Matrix"].Identity
    n = len(infos)
    interf_cands = []
    for i in range(n):
        if infos[i].get("suppressed") or not infos[i].get("bbox"):
            continue
        for j in range(i + 1, n):
            a, b = infos[i], infos[j]
            if b.get("suppressed") or not b.get("bbox"):
                continue
            g = _bbox_gap(a["bbox"], b["bbox"])
            if max(g) > max_gap:
                continue
            ba = bodies[i][1]
            bb = bodies[j][1]
            sa = ba.Shape
            sb = bb.Shape
            try:
                col = sa.GetCollision(sb)
                if bool(col & api["Collision"].Intersect):
                    interf_cands.append((i, j, g))
                    continue
            except Exception:
                errs.append(u"collision %s/%s" % (a["name"], b["name"]))
            try:
                sep = sa.GetClosestSeparation(sb)
                dist = float(sep.Distance) * MM
                if dist <= max_gap:
                    pa, pb = sep.PointA, sep.PointB
                    face_a, face_b, face_dist = _find_closest_faces(
                        ba, a["name"], pa, bb, b["name"], pb, mat_id)
                    gaps.append({
                        "a": a["name"], "b": b["name"],
                        "distance_mm": round(dist, 3),
                        "point_a": _pt_mm(pa),
                        "point_b": _pt_mm(pb),
                        "face_a": face_a,
                        "face_b": face_b,
                        "face_distance_mm": face_dist,
                    })
            except Exception:
                errs.append(u"sep %s/%s" % (a["name"], b["name"]))

    # 对判定相交的体对，在临时文档中对副本做布尔求交并分级
    tmp_doc = None
    tmp_part = None
    if interf_cands:
        try:
            tmp_doc = api["Document"].Create()
            tmp_part = tmp_doc.MainPart
            _trace(u"tmp_doc created for %d interference pairs" % len(interf_cands))
        except Exception:
            tmp_doc = None
            tmp_part = None
            _trace(u"tmp_doc create skipped, using in-memory copies")

    level_counts = {u"真干涉": 0, u"疑似过盈配合": 0, u"疑似建模误差": 0}
    for i, j, g in interf_cands:
        a, b = infos[i], infos[j]
        ba = bodies[i][1]
        bb = bodies[j][1]
        vol_mm3, center, dims, berr = _boolean_intersect_copy(
            ba, bb, api, tmp_part=tmp_part)
        va = a.get("volume_mm3") or 0.0
        vb = b.get("volume_mm3") or 0.0
        min_bv = min(va, vb) if (va > 0 and vb > 0) else max(va, vb)
        if vol_mm3 is not None:
            level, ratio_pct, reason = _classify_interference(
                vol_mm3, dims, min_bv)
        else:
            # 布尔求交异常时按包围盒重叠兜底估算
            ov = [max(0.0, -x) for x in g]
            dims = [round(x, 2) for x in ov]
            est_vol = round(ov[0] * ov[1] * ov[2], 3)
            level, ratio_pct, reason = _classify_interference(
                est_vol, dims, min_bv)
            reason = u"布尔求交失败(包围盒估算): " + reason
            errs.append(u"bool %s/%s: %s" % (a["name"], b["name"], (berr or u"")[-80:]))
        level_counts[level] = level_counts.get(level, 0) + 1
        item = {
            "a": a["name"], "b": b["name"],
            "bbox_overlap_mm": [round(-x, 2) for x in g],
            "volume_mm3": vol_mm3,
            "center": center,
            "dims_mm": dims,
            "ratio_pct": round(ratio_pct, 3),
            "level": level,
            "reason": reason,
        }
        if berr:
            item["bool_error"] = berr
        interf.append(item)

    # 按严重程度排序：真干涉 -> 疑似过盈配合 -> 疑似建模误差，同类按体积降序
    _order = {u"真干涉": 0, u"疑似过盈配合": 1, u"疑似建模误差": 2}
    interf.sort(key=lambda x: (_order.get(x.get("level"), 9),
                               -(x.get("volume_mm3") or 0.0)))
    gaps.sort(key=lambda x: x.get("distance_mm") or 0.0)
    return {"gaps": gaps, "interference": interf,
            "interference_summary": level_counts,
            "pair_errors": errs[:10]}


# ---------------------------------------------------------------- 主流程
def main():
    _trace(u"==== start ====")
    res = {"ok": False, "agent": "scdm_batch", "version": u"2026-11-26.6"}
    job = _read(JOB_PATH) or {}
    out_path = job.get("result") or os.path.join(TEMP_DIR, "meshkit_scdm_result.json")
    op = job.get("op") or "all"
    try:
        api = load_api()
        _trace(u"api loaded")
        restore_from = job.get("restore_from") or ""
        restore_to = job.get("restore_to") or ""
        if restore_from and restore_to and os.path.isfile(restore_from):
            import shutil as _sh
            _trace(u"restoring from %s" % restore_from)
            try:
                api["DocumentHelper"].CloseDocument()
            except Exception:
                pass
            _sh.copy2(restore_from, restore_to)
            api["DocumentOpen"].Execute(restore_to)
            _trace(u"reopened %s" % restore_to)
        win = api["Window"].ActiveWindow
        doc = win.Document if win is not None else None
        if doc is None:
            raise RuntimeError(u"no active document")
        for attr in ("Name", "Title", "FilePath", "Path"):
            try:
                v = getattr(doc, attr)
                if v:
                    res["doc"] = u"%s" % v
                    break
            except Exception:
                continue
        bodies = collect_bodies(doc.MainPart)
        res["body_count"] = len(bodies)
        _trace(u"bodies=%d op=%s" % (len(bodies), op))
        fast_op = (op in ("trim_column_tops", "align_corner_columns", "fix_top_plates", "cut_openings"))
        infos = [body_info(p, b, api, idx=i + 1, skip_suppressed=fast_op) for i, (p, b) in enumerate(bodies)]
        _trace(u"infos done")
        if op == "trim_column_tops":
            res["trim_result"] = trim_column_top_overlaps(
                doc, bodies, infos, api, save=bool(job.get("save", True)))
        if op == "align_corner_columns":
            if job.get("undo_moves"):
                Move = api["Move"]
                MoveOptions = api["MoveOptions"]
                BodySelection = api["BodySelection"]
                Vector = api["Vector"]
                wb = api.get("WriteBlock")
                undone = []
                for um in job["undo_moves"]:
                    idx_u = int(um["index"])
                    if 1 <= idx_u <= len(bodies):
                        vec = Vector.Create(float(um["dx"]) / MM, float(um.get("dy", 0.0)) / MM, float(um["dz"]) / MM)
                        Move.Translate(BodySelection.Create(bodies[idx_u - 1][1]), vec, MoveOptions(), None)
                        undone.append(idx_u)
                if job.get("then_align"):
                    infos = [body_info(p, b, api, idx=i + 1, skip_suppressed=True) for i, (p, b) in enumerate(bodies)]
                    res["align_result"] = align_corner_inner_columns(
                        doc, bodies, infos, api, save=bool(job.get("save", True)))
                else:
                    if wb is not None:
                        wb.ExecuteTask(u"Save Undo Tank Move", lambda: doc.Save())
                    else:
                        doc.Save()
                res["undone"] = undone
            else:
                res["align_result"] = align_corner_inner_columns(
                    doc, bodies, infos, api, save=bool(job.get("save", True)))
        if op == "fix_top_plates":
            res["fix_result"] = fix_top_plate_gaps(
                doc, bodies, infos, api, save=bool(job.get("save", True)))
        if op == "cut_openings":
            res["cut_result"] = cut_wall_frame_openings(
                doc, bodies, infos, api, save=bool(job.get("save", True)))
            bodies = collect_bodies(doc.MainPart)
            res["body_count"] = len(bodies)
            infos = [body_info(p, b, api, idx=i + 1) for i, (p, b) in enumerate(bodies)]
            res["parts"] = infos
            res["scan_summary"] = build_scan_summary(infos)
        if op == "sync_suppress_physics":
            sup_bs = [bodies[i][1] for i, it in enumerate(infos) if it.get("suppressed")]
            ok_phys = _set_physics_suppress(sup_bs, True, api)
            wb = api.get("WriteBlock")
            def _sv():
                doc.Save()
            if wb is not None:
                wb.ExecuteTask(u"Save Suppress Physics", _sv)
            else:
                _sv()
            res["sync_physics"] = {"count": len(sup_bs), "ok": ok_phys, "saved": True}
            res["parts"] = infos
            res["scan_summary"] = build_scan_summary(infos)
        if op == "merge_tanks":
            res["merge_result"] = merge_tanks_with_attachments(
                doc, bodies, infos, api, save=bool(job.get("save", True)))
            bodies = collect_bodies(doc.MainPart)
            res["body_count"] = len(bodies)
            infos = [body_info(p, b, api, idx=i + 1) for i, (p, b) in enumerate(bodies)]
            res["parts"] = infos
            res["scan_summary"] = build_scan_summary(infos)
        if op == "merge_walls":
            res["merge_result"] = merge_corrugated_walls(
                doc, bodies, infos, api, save=bool(job.get("save", True)))
            # 合并后重新遍历一次最新实体与分类汇总
            bodies = collect_bodies(doc.MainPart)
            res["body_count"] = len(bodies)
            infos = [body_info(p, b, api, idx=i + 1) for i, (p, b) in enumerate(bodies)]
            res["parts"] = infos
            res["scan_summary"] = build_scan_summary(infos)
        if op in ("suppress", "unsuppress"):
            res["suppress_result"] = apply_suppress(
                doc, bodies, infos, api,
                dims_list=job.get("dims_list") or [],
                suppress_val=(op == "suppress"),
                tol_mm=float(job.get("tol_mm") or 0.6),
                hide=bool(job.get("hide", True)),
                save=bool(job.get("save", True)))
            res["parts"] = infos
            res["scan_summary"] = build_scan_summary(infos)
        if op in ("all", "parts", "scan", "probe"):
            res["parts"] = infos
            res["scan_summary"] = build_scan_summary(infos)
        if op in ("all", "symmetry"):
            res["symmetry"] = check_symmetry(
                infos, tol=float(job.get("tol_mm") or 1.0),
                whitelist=job.get("whitelist") or [])
        if op in ("all", "gaps", "interference"):
            res["pairs"] = check_pairs(bodies, infos, api,
                                       max_gap=float(job.get("max_gap_mm") or 3.0))
        res["ok"] = True
    except Exception:
        res["error"] = (u"%s" % traceback.format_exc())[-1500:]
    res["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        _write(out_path, res)
        _trace(u"written %s" % out_path)
    except Exception:
        _trace(u"write failed: %s" % (u"%s" % traceback.format_exc())[-300:])
    _trace(u"==== end ok=%s ====" % res.get("ok"))


try:
    main()
except Exception:
    _trace(u"top-level error %s" % (u"%s" % traceback.format_exc())[-300:])
