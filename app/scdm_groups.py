# -*- coding: utf-8 -*-
r"""
MeshKit SpaceClaim Face-Level Groups (Named Selections) Engine (IronPython 2.7)
===============================================================================
Provides complete 100%-intact 3D export + face-level B-Rep picking + SpaceClaim
Groups (Named Selections) management for CFD / FEA boundary naming in SpaceClaim V22.

Key architecture (MeshKitFaceTessV2):
  - Master-level C# tessellation cache: each unique Master Body is tessellated
    ONLY ONCE, making 2,000+ body assemblies export in seconds.
  - ZERO missing bodies: ALL active visible bodies are ALWAYS exported!
    * When total active faces <= max_faces (typical CFD fluid domains, tanks,
      simplified models): 100% of bodies are exported at full face granularity.
    * When total active faces > max_faces (huge unsimplified assemblies):
      expanded/priority bodies (including user-expanded bodies, corner castings,
      tanks, main structure) are exported at full face granularity, and ALL
      remaining bodies are exported as complete body meshes (kind="body") so
      the 3D model is 100% visually complete with zero missing parts, and any
      merged body can be expanded into individual faces on demand!

Reads job JSON from:   %TEMP%\meshkit_scdm_groups_job.json
Writes result JSON to: %TEMP%\meshkit_scdm_groups_res.json
Writes binary mesh to: %TEMP%\meshkit_scdm_face_mesh.bin  (on op == "load")
"""
import os
import sys
import json
import math
import time
import struct
import array
import traceback

try:
    import clr
    clr.AddReference("SpaceClaim.Api.V22")
    clr.AddReference("SpaceClaim.Api.V22.Scripting")
except Exception:
    pass

from System.Collections.Generic import List
from SpaceClaim.Api.V22 import Window, WriteBlock, DesignBody, DesignFace, IDocObject, Group
try:
    from SpaceClaim.Api.V22 import IDesignBody
except Exception:
    IDesignBody = None
from SpaceClaim.Api.V22.Geometry import Point, Vector, Matrix

TessellationOptions = None
ModelerFace = None
for _mod_name in (
    "SpaceClaim.Api.V22.Modeler",
    "SpaceClaim.Api.V22.Geometry",
    "SpaceClaim.Api.V22",
):
    try:
        _m = __import__(_mod_name, fromlist=["TessellationOptions", "Face"])
        if TessellationOptions is None:
            TessellationOptions = getattr(_m, "TessellationOptions", None)
        if ModelerFace is None:
            ModelerFace = getattr(_m, "Face", None)
    except Exception:
        pass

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
    return json.loads(txt) if txt else {}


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
            return u"0"
        v = round(obj, 4)
        if v == 0.0:
            v = 0.0
        return unicode(v)
    if isinstance(obj, unicode):
        return _json_escape(obj)
    if isinstance(obj, str):
        try:
            return _json_escape(obj.decode("utf-8"))
        except Exception:
            return _json_escape(obj.decode("mbcs", "replace"))
    if isinstance(obj, (list, tuple)):
        return u"[" + u",".join([_json_dumps_safe(x) for x in obj]) + u"]"
    if isinstance(obj, dict):
        parts = []
        for k, v in obj.items():
            parts.append(_json_dumps_safe(unicode(k)) + u":" + _json_dumps_safe(v))
        return u"{" + u",".join(parts) + u"}"
    return _json_escape(unicode(obj))


def _write_json(path, obj):
    txt = _json_dumps_safe(obj).encode("utf-8")
    f = open(path, "wb")
    try:
        f.write(txt)
    finally:
        f.close()


def _safe_str(v):
    if v is None:
        return u""
    if isinstance(v, unicode):
        return v
    try:
        return unicode(v)
    except Exception:
        try:
            return str(v).decode("utf-8", "replace")
        except Exception:
            return u""


def _get_doc():
    try:
        rp = GetRootPart()
        if rp is not None and rp.Document is not None:
            return rp.Document
    except Exception:
        pass
    try:
        w = Window.ActiveWindow
        if w is not None and w.Document is not None:
            return w.Document
    except Exception:
        pass
    return None


def _get_master(b):
    return b.Master if hasattr(b, "Master") and b.Master is not None else b


def _get_tr_to_master(b):
    return b.TransformToMaster if hasattr(b, "TransformToMaster") and b.TransformToMaster is not None else I_MAT


def _is_suppressed(b):
    if hasattr(b, "IsSuppressed"):
        try:
            if bool(b.IsSuppressed):
                return True
        except Exception:
            pass
    else:
        try:
            mb = _get_master(b)
            if mb is not None and hasattr(mb, "IsSuppressed") and bool(mb.IsSuppressed):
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


def _is_visible(b):
    try:
        return bool(b.IsVisible(None))
    except Exception:
        return True


def _collect_all_bodies(doc):
    mp = doc.MainPart
    try:
        rp = GetRootPart()
        if rp is not None and hasattr(rp, "GetAllBodies"):
            res = list(rp.GetAllBodies())
            if res:
                return res
    except Exception:
        pass

    out = []
    def _walk(p, depth):
        if p is None or depth > 16:
            return
        try:
            comps = list(p.Components or [])
        except Exception:
            comps = []
        for c in comps:
            try:
                _walk(c.Content, depth + 1)
            except Exception:
                pass
        try:
            bs = list(p.Bodies or [])
        except Exception:
            bs = []
        for b in bs:
            out.append(b)

    try:
        _walk(mp, 0)
        if out:
            return out
    except Exception:
        pass

    try:
        res = list(mp.GetDescendants[DesignBody]())
        if res:
            return res
    except Exception:
        pass
    if IDesignBody is not None:
        try:
            return list(mp.GetDescendants[IDesignBody]())
        except Exception:
            pass
    return []


def _collect_active_bodies(doc, include_hidden=False):
    all_b = _collect_all_bodies(doc)
    out = []
    for b in all_b:
        if _is_suppressed(b):
            continue
        if (not include_hidden) and (not _is_visible(b)):
            continue
        out.append(b)
    return out


def _get_group_elem_type():
    for m in clr.GetClrType(Group).GetMethods():
        if m.Name == "Create":
            ps = m.GetParameters()
            if len(ps) == 3 and ps[0].ParameterType.Name == "Part":
                return ps[2].ParameterType.GetGenericArguments()[0]
    return IDocObject


def _build_face_lookup(active_bodies, only_indices=None):
    by_hash = {}
    body_faces = {}
    indices = only_indices if only_indices is not None else range(len(active_bodies))
    for bi in indices:
        b = active_bodies[bi]
        try:
            flist = list(b.Faces or [])
        except Exception:
            flist = []
        body_faces[bi] = flist
        for fi_local, df in enumerate(flist):
            try:
                h = df.GetHashCode()
            except Exception:
                h = 0
            lst = by_hash.get(h)
            if lst is None:
                lst = []
                by_hash[h] = lst
            lst.append((df, bi, fi_local))
    return body_faces, by_hash


def _has_any_face_groups_or_sel():
    """Fast O(G) check whether any SpaceClaim Group or live Selection contains a DesignFace."""
    win = Window.ActiveWindow
    if win is None:
        return False
    for g in list(getattr(win, "Groups", []) or []):
        for m in list(getattr(g, "Members", []) or []):
            if _is_design_face_obj(m):
                return True
    try:
        if win.ActiveContext is not None:
            for m in list(win.ActiveContext.Selection or []):
                if _is_design_face_obj(m):
                    return True
    except Exception:
        pass
    return False


def _build_body_lookup(active_bodies):
    by_hash = {}
    for bi, b in enumerate(active_bodies):
        try:
            h = b.GetHashCode()
        except Exception:
            h = 0
        lst = by_hash.get(h)
        if lst is None:
            lst = []
            by_hash[h] = lst
        lst.append((b, bi))
    return by_hash


def _match_design_face(m, by_hash):
    try:
        h = m.GetHashCode()
    except Exception:
        h = 0
    cand = by_hash.get(h)
    if cand:
        for df, bi, fi_local in cand:
            try:
                if m == df or m.Equals(df):
                    return (bi, fi_local)
            except Exception:
                pass
    try:
        m_par = getattr(m, "Parent", None)
        m_shp = getattr(m, "Shape", None)
        if m_par is not None and m_shp is not None:
            for lst in by_hash.values():
                for df, bi, fi_local in lst:
                    try:
                        if getattr(df, "Parent", None) == m_par and getattr(df, "Shape", None) == m_shp:
                            return (bi, fi_local)
                    except Exception:
                        pass
    except Exception:
        pass
    return None


def _match_design_body(m, body_by_hash):
    if not body_by_hash:
        return None
    try:
        h = m.GetHashCode()
    except Exception:
        h = 0
    cand = body_by_hash.get(h)
    if cand:
        for b, bi in cand:
            try:
                if m == b or m.Equals(b):
                    return bi
            except Exception:
                pass
    return None


def _is_design_face_obj(m):
    try:
        if isinstance(m, DesignFace):
            return True
    except Exception:
        pass
    try:
        tn = m.GetType().Name
        return "Face" in tn
    except Exception:
        return False


def _is_design_body_obj(m):
    try:
        if isinstance(m, DesignBody):
            return True
    except Exception:
        pass
    try:
        tn = m.GetType().Name
        return "Body" in tn
    except Exception:
        return False


def _read_all_groups(by_hash, body_by_hash=None):
    win = Window.ActiveWindow
    groups_out = []
    face_to_groups = {}  # (bi, fi_local) -> [gname, ...]
    if win is None:
        return groups_out, face_to_groups

    raw_groups = list(getattr(win, "Groups", []) or [])
    for idx, g in enumerate(raw_groups):
        try:
            gname = _safe_str(getattr(g, "Name", u""))
        except Exception:
            gname = u""
        try:
            members = list(getattr(g, "Members", []) or [])
        except Exception:
            members = []

        face_keys = []
        seen_k = set()
        body_indices = []
        seen_bi = set()
        face_cnt = 0
        body_cnt = 0
        other_cnt = 0
        for m in members:
            if _is_design_face_obj(m):
                face_cnt += 1
                k = _match_design_face(m, by_hash)
                if k is not None and k not in seen_k:
                    seen_k.add(k)
                    face_keys.append([k[0], k[1]])
                    gl = face_to_groups.get(k)
                    if gl is None:
                        gl = []
                        face_to_groups[k] = gl
                    gl.append(gname)
            elif _is_design_body_obj(m):
                body_cnt += 1
                bi_m = _match_design_body(m, body_by_hash)
                if bi_m is not None and bi_m not in seen_bi:
                    seen_bi.add(bi_m)
                    body_indices.append(bi_m)
            else:
                other_cnt += 1

        kind = "face" if (face_cnt > 0 and body_cnt == 0) else ("body" if (body_cnt > 0 and face_cnt == 0) else ("mixed" if (face_cnt > 0 and body_cnt > 0) else "other"))
        groups_out.append({
            "index": idx,
            "name": gname,
            "member_count": len(members),
            "face_count": face_cnt,
            "body_count": body_cnt,
            "other_count": other_cnt,
            "kind": kind,
            "face_keys": face_keys,
            "body_indices": body_indices,
        })
    return groups_out, face_to_groups


def _read_live_selection(by_hash):
    win = Window.ActiveWindow
    if win is None or win.ActiveContext is None:
        return [], 0, 0
    try:
        sel = list(win.ActiveContext.Selection or [])
    except Exception:
        sel = []
    face_keys = []
    seen = set()
    body_cnt = 0
    total_face = 0
    for m in sel:
        if _is_design_face_obj(m):
            total_face += 1
            k = _match_design_face(m, by_hash)
            if k is not None and k not in seen:
                seen.add(k)
                face_keys.append([k[0], k[1]])
        elif _is_design_body_obj(m):
            body_cnt += 1
    return face_keys, total_face, body_cnt


def _face_geom_info(df):
    area_mm2 = 0.0
    try:
        area_mm2 = float(df.Area) * 1e6
    except Exception:
        pass
    gtype = "freeform"
    rad_mm = None
    try:
        shp = df.Shape
        g = shp.Geometry if shp is not None else None
        if g is not None:
            tn = g.GetType().Name.lower()
            if "plane" in tn:
                gtype = "plane"
            elif "cylinder" in tn:
                gtype = "cylinder"
                try:
                    rad_mm = round(float(g.Radius) * MM, 3)
                except Exception:
                    pass
            elif "cone" in tn:
                gtype = "cone"
                try:
                    rad_mm = round(float(g.Radius) * MM, 3)
                except Exception:
                    pass
            elif "sphere" in tn:
                gtype = "sphere"
                try:
                    rad_mm = round(float(g.Radius) * MM, 3)
                except Exception:
                    pass
            elif "torus" in tn:
                gtype = "torus"
                try:
                    rad_mm = round(float(g.MajorRadius) * MM, 3)
                except Exception:
                    pass
            else:
                gtype = "freeform"
    except Exception:
        pass
    return gtype, rad_mm, area_mm2


def _extract_matrix_basis(tr_w):
    p0 = tr_w * Point.Create(0.0, 0.0, 0.0)
    ex = tr_w * Vector.Create(1.0, 0.0, 0.0)
    ey = tr_w * Vector.Create(0.0, 1.0, 0.0)
    ez = tr_w * Vector.Create(0.0, 0.0, 1.0)
    tx, ty, tz = float(p0.X), float(p0.Y), float(p0.Z)
    ax, ay, az = float(ex.X), float(ex.Y), float(ex.Z)
    bx, by, bz = float(ey.X), float(ey.Y), float(ey.Z)
    cx, cy, cz = float(ez.X), float(ez.Y), float(ez.Z)
    is_ident = (
        abs(tx) < 1e-12 and abs(ty) < 1e-12 and abs(tz) < 1e-12 and
        abs(ax - 1.0) < 1e-9 and abs(ay) < 1e-9 and abs(az) < 1e-9 and
        abs(bx) < 1e-9 and abs(by - 1.0) < 1e-9 and abs(bz) < 1e-9 and
        abs(cx) < 1e-9 and abs(cy) < 1e-9 and abs(cz - 1.0) < 1e-9
    )
    det = (ax * (by * cz - bz * cy)
           - ay * (bx * cz - bz * cx)
           + az * (bx * cy - by * cx))
    return (is_ident, det < 0.0, tx, ty, tz, ax, ay, az, bx, by, bz, cx, cy, cz)


_CS_FACE_TESS_V2_SRC = r"""
using System;
using System.Collections.Generic;
using System.IO;
using SpaceClaim.Api.V22.Modeler;

public static class MeshKitFaceTessV2 {
    public class FaceGeom {
        public float[] Pos;
        public float[] Nrm;
        public int[] Tris;
        public int[] Edges;
        public int VertexCount;
    }

    public class CachedMaster {
        public FaceGeom[] Faces;   // 1:1 aligned with orderedFaces (only populated when perFace=true)
        public float[] BodyPos;    // merged body arrays (always populated when perFace=false)
        public float[] BodyNrm;
        public int[] BodyTris;
        public int[] BodyEdges;
        public int BodyVertCount;
    }

    public static CachedMaster TessellateMasterFaces(Body shape, Face[] orderedFaces, double surfDev, double angleDev, bool extractEdges) {
        var opts = new TessellationOptions(surfDev, angleDev, 0.0, 0.0);
        var tess = shape.GetTessellation(null, opts, true, false);
        int nf = orderedFaces.Length;
        var cm = new CachedMaster();
        cm.Faces = new FaceGeom[nf];
        var edgeCnt = extractEdges ? new Dictionary<long, int>(256) : null;

        for (int fi = 0; fi < nf; fi++) {
            var f = orderedFaces[fi];
            FaceTessellation ft = null;
            if (f != null) tess.TryGetValue(f, out ft);
            if (ft == null || ft.Vertices == null || ft.Facets == null || ft.Vertices.Count == 0 || ft.Facets.Count == 0) {
                cm.Faces[fi] = null;
                continue;
            }
            var verts = ft.Vertices;
            var facets = ft.Facets;
            int nv = verts.Count;
            var lpos = new float[nv * 3];
            var lnrm = new float[nv * 3];
            for (int i = 0; i < nv; i++) {
                var v = verts[i];
                var p = v.Position;
                var n = v.Normal;
                int o = i * 3;
                lpos[o] = (float)p.X; lpos[o + 1] = (float)p.Y; lpos[o + 2] = (float)p.Z;
                lnrm[o] = (float)n.X; lnrm[o + 1] = (float)n.Y; lnrm[o + 2] = (float)n.Z;
            }
            var ltris = new List<int>(facets.Count * 3);
            var ledges = new List<int>(extractEdges ? facets.Count * 2 : 0);
            if (extractEdges) {
                edgeCnt.Clear();
                foreach (var fac in facets) {
                    int a = fac.Vertex0, b = fac.Vertex1, c = fac.Vertex2;
                    ltris.Add(a); ltris.Add(b); ltris.Add(c);
                    long e1 = a < b ? (((long)a << 32) | (uint)b) : (((long)b << 32) | (uint)a);
                    long e2 = b < c ? (((long)b << 32) | (uint)c) : (((long)c << 32) | (uint)b);
                    long e3 = c < a ? (((long)c << 32) | (uint)a) : (((long)a << 32) | (uint)c);
                    int cnt;
                    edgeCnt[e1] = edgeCnt.TryGetValue(e1, out cnt) ? cnt + 1 : 1;
                    edgeCnt[e2] = edgeCnt.TryGetValue(e2, out cnt) ? cnt + 1 : 1;
                    edgeCnt[e3] = edgeCnt.TryGetValue(e3, out cnt) ? cnt + 1 : 1;
                }
                foreach (var ekv in edgeCnt) {
                    if (ekv.Value == 1) {
                        ledges.Add((int)(ekv.Key >> 32));
                        ledges.Add((int)(ekv.Key & 0xFFFFFFFFL));
                    }
                }
            } else {
                foreach (var fac in facets) {
                    ltris.Add(fac.Vertex0); ltris.Add(fac.Vertex1); ltris.Add(fac.Vertex2);
                }
            }
            cm.Faces[fi] = new FaceGeom {
                Pos = lpos, Nrm = lnrm,
                Tris = ltris.ToArray(), Edges = ledges.ToArray(),
                VertexCount = nv
            };
        }
        return cm;
    }

    public static CachedMaster TessellateMasterBody(Body shape, double surfDev, double angleDev, bool extractEdges) {
        var opts = new TessellationOptions(surfDev, angleDev, 0.0, 0.0);
        var tess = shape.GetTessellation(null, opts, true, false);
        var lpos = new List<float>(1024);
        var lnrm = new List<float>(1024);
        var ltris = new List<int>(1024);
        var ledges = new List<int>(extractEdges ? 512 : 0);
        var edgeCnt = extractEdges ? new Dictionary<long, int>(256) : null;
        int vBase = 0;

        foreach (var kv in tess) {
            var ft = kv.Value;
            if (ft == null || ft.Vertices == null || ft.Facets == null) continue;
            var verts = ft.Vertices;
            var facets = ft.Facets;
            int nv = verts.Count;
            if (nv <= 0 || facets.Count <= 0) continue;
            for (int i = 0; i < nv; i++) {
                var v = verts[i];
                var p = v.Position;
                var n = v.Normal;
                lpos.Add((float)p.X); lpos.Add((float)p.Y); lpos.Add((float)p.Z);
                lnrm.Add((float)n.X); lnrm.Add((float)n.Y); lnrm.Add((float)n.Z);
            }
            if (extractEdges) {
                edgeCnt.Clear();
                foreach (var fac in facets) {
                    int a = fac.Vertex0, b = fac.Vertex1, c = fac.Vertex2;
                    ltris.Add(vBase + a); ltris.Add(vBase + b); ltris.Add(vBase + c);
                    long e1 = a < b ? (((long)a << 32) | (uint)b) : (((long)b << 32) | (uint)a);
                    long e2 = b < c ? (((long)b << 32) | (uint)c) : (((long)c << 32) | (uint)b);
                    long e3 = c < a ? (((long)c << 32) | (uint)a) : (((long)a << 32) | (uint)c);
                    int cnt;
                    edgeCnt[e1] = edgeCnt.TryGetValue(e1, out cnt) ? cnt + 1 : 1;
                    edgeCnt[e2] = edgeCnt.TryGetValue(e2, out cnt) ? cnt + 1 : 1;
                    edgeCnt[e3] = edgeCnt.TryGetValue(e3, out cnt) ? cnt + 1 : 1;
                }
                foreach (var ekv in edgeCnt) {
                    if (ekv.Value == 1) {
                        ledges.Add(vBase + (int)(ekv.Key >> 32));
                        ledges.Add(vBase + (int)(ekv.Key & 0xFFFFFFFFL));
                    }
                }
            } else {
                foreach (var fac in facets) {
                    ltris.Add(vBase + fac.Vertex0);
                    ltris.Add(vBase + fac.Vertex1);
                    ltris.Add(vBase + fac.Vertex2);
                }
            }
            vBase += nv;
        }
        return new CachedMaster {
            BodyPos = lpos.ToArray(), BodyNrm = lnrm.ToArray(),
            BodyTris = ltris.ToArray(), BodyEdges = ledges.ToArray(),
            BodyVertCount = vBase
        };
    }

    public static MeshBuffer CreateBuffer() {
        return new MeshBuffer();
    }

    public class MeshBuffer {
        private List<float> pos = new List<float>(131072);
        private List<float> nrm = new List<float>(131072);
        private List<uint> tris = new List<uint>(131072);
        private List<uint> edges = new List<uint>(65536);
        public int VertexCount = 0;
        public int TriCount = 0;
        public int EdgeCount = 0;

        private object[] AppendChunk(
            float[] lPos, float[] lNrm, int[] lTris, int[] lEdges, int nv,
            bool isIdent, bool isNeg,
            double tx, double ty, double tz,
            double ax, double ay, double az,
            double bx, double by, double bz,
            double cx, double cy, double cz
        ) {
            if (nv <= 0 || lTris == null || lTris.Length == 0) return null;
            uint vOff = (uint)VertexCount;
            int triStart = TriCount;
            int edgeStart = EdgeCount;
            double minx = 1e30, miny = 1e30, minz = 1e30;
            double maxx = -1e30, maxy = -1e30, maxz = -1e30;
            double sumx = 0.0, sumy = 0.0, sumz = 0.0;
            double sumnx = 0.0, sumny = 0.0, sumnz = 0.0;
            int n3 = nv * 3;
            if (isIdent) {
                for (int i = 0; i < n3; i += 3) {
                    double wx = lPos[i] * 1000.0, wy = lPos[i + 1] * 1000.0, wz = lPos[i + 2] * 1000.0;
                    double wnx = lNrm[i], wny = lNrm[i + 1], wnz = lNrm[i + 2];
                    pos.Add((float)wx); pos.Add((float)wy); pos.Add((float)wz);
                    nrm.Add((float)wnx); nrm.Add((float)wny); nrm.Add((float)wnz);
                    if (wx < minx) minx = wx; if (wy < miny) miny = wy; if (wz < minz) minz = wz;
                    if (wx > maxx) maxx = wx; if (wy > maxy) maxy = wy; if (wz > maxz) maxz = wz;
                    sumx += wx; sumy += wy; sumz += wz;
                    sumnx += wnx; sumny += wny; sumnz += wnz;
                }
            } else {
                double nsign = isNeg ? -1.0 : 1.0;
                double txm = tx * 1000.0, tym = ty * 1000.0, tzm = tz * 1000.0;
                double axm = ax * 1000.0, aym = ay * 1000.0, azm = az * 1000.0;
                double bxm = bx * 1000.0, bym = by * 1000.0, bzm = bz * 1000.0;
                double cxm = cx * 1000.0, cym = cy * 1000.0, czm = cz * 1000.0;
                double nax = ax * nsign, nay = ay * nsign, naz = az * nsign;
                double nbx = bx * nsign, nby = by * nsign, nbz = bz * nsign;
                double ncx = cx * nsign, ncy = cy * nsign, ncz = cz * nsign;
                for (int i = 0; i < n3; i += 3) {
                    double lx = lPos[i], ly = lPos[i + 1], lz = lPos[i + 2];
                    double wx = txm + axm * lx + bxm * ly + cxm * lz;
                    double wy = tym + aym * lx + bym * ly + cym * lz;
                    double wz = tzm + azm * lx + bzm * ly + czm * lz;
                    double nx = lNrm[i], ny = lNrm[i + 1], nz = lNrm[i + 2];
                    double wnx = nax * nx + nbx * ny + ncx * nz;
                    double wny = nay * nx + nby * ny + ncy * nz;
                    double wnz = naz * nx + nbz * ny + ncz * nz;
                    double nl = Math.Sqrt(wnx * wnx + wny * wny + wnz * wnz);
                    if (nl > 1e-12) { double inv = 1.0 / nl; wnx *= inv; wny *= inv; wnz *= inv; }
                    pos.Add((float)wx); pos.Add((float)wy); pos.Add((float)wz);
                    nrm.Add((float)wnx); nrm.Add((float)wny); nrm.Add((float)wnz);
                    if (wx < minx) minx = wx; if (wy < miny) miny = wy; if (wz < minz) minz = wz;
                    if (wx > maxx) maxx = wx; if (wy > maxy) maxy = wy; if (wz > maxz) maxz = wz;
                    sumx += wx; sumy += wy; sumz += wz;
                    sumnx += wnx; sumny += wny; sumnz += wnz;
                }
            }
            if (isNeg) {
                for (int i = 0; i < lTris.Length; i += 3) {
                    tris.Add(vOff + (uint)lTris[i]);
                    tris.Add(vOff + (uint)lTris[i + 2]);
                    tris.Add(vOff + (uint)lTris[i + 1]);
                }
            } else {
                for (int i = 0; i < lTris.Length; i++) {
                    tris.Add(vOff + (uint)lTris[i]);
                }
            }
            if (lEdges != null) {
                for (int i = 0; i < lEdges.Length; i++) {
                    edges.Add(vOff + (uint)lEdges[i]);
                }
            }
            VertexCount += nv;
            TriCount = tris.Count / 3;
            EdgeCount = edges.Count / 2;
            double invNv = 1.0 / nv;
            double fcx = sumx * invNv, fcy = sumy * invNv, fcz = sumz * invNv;
            double nl2 = Math.Sqrt(sumnx * sumnx + sumny * sumny + sumnz * sumnz);
            double fnx = 0.0, fny = 0.0, fnz = 1.0;
            if (nl2 > 1e-12) { fnx = sumnx / nl2; fny = sumny / nl2; fnz = sumnz / nl2; }
            return new object[] {
                triStart, TriCount - triStart,
                edgeStart, EdgeCount - edgeStart,
                minx, miny, minz, maxx, maxy, maxz,
                fcx, fcy, fcz, fnx, fny, fnz
            };
        }

        public object[][] AppendCachedFaces(
            CachedMaster cm, bool isIdent, bool isNeg,
            double tx, double ty, double tz,
            double ax, double ay, double az,
            double bx, double by, double bz,
            double cx, double cy, double cz
        ) {
            int nf = cm.Faces.Length;
            var res = new object[nf][];
            for (int fi = 0; fi < nf; fi++) {
                var fg = cm.Faces[fi];
                if (fg == null) { res[fi] = null; continue; }
                res[fi] = AppendChunk(fg.Pos, fg.Nrm, fg.Tris, fg.Edges, fg.VertexCount,
                    isIdent, isNeg, tx, ty, tz, ax, ay, az, bx, by, bz, cx, cy, cz);
            }
            return res;
        }

        public object[] AppendCachedBody(
            CachedMaster cm, bool isIdent, bool isNeg,
            double tx, double ty, double tz,
            double ax, double ay, double az,
            double bx, double by, double bz,
            double cx, double cy, double cz
        ) {
            return AppendChunk(cm.BodyPos, cm.BodyNrm, cm.BodyTris, cm.BodyEdges, cm.BodyVertCount,
                isIdent, isNeg, tx, ty, tz, ax, ay, az, bx, by, bz, cx, cy, cz);
        }

        public void WriteBinary(string binPath, byte[] hdrBytes) {
            int pad = (4 - (hdrBytes.Length % 4)) % 4;
            using (var fs = new FileStream(binPath, FileMode.Create, FileAccess.Write, FileShare.None, 262144))
            using (var bw = new BinaryWriter(fs)) {
                bw.Write((byte)'M'); bw.Write((byte)'K'); bw.Write((byte)'3'); bw.Write((byte)'D');
                bw.Write((uint)(hdrBytes.Length + pad));
                bw.Write(hdrBytes);
                for (int i = 0; i < pad; i++) bw.Write((byte)0x20);
                WriteFloatArray(fs, pos.ToArray());
                WriteFloatArray(fs, nrm.ToArray());
                WriteUIntArray(fs, tris.ToArray());
                WriteUIntArray(fs, edges.ToArray());
            }
        }

        private static void WriteFloatArray(FileStream fs, float[] arr) {
            if (arr.Length == 0) return;
            int totalBytes = arr.Length * 4;
            byte[] buf = new byte[Math.Min(totalBytes, 1048576)];
            int offset = 0;
            while (offset < totalBytes) {
                int chunk = Math.Min(buf.Length, totalBytes - offset);
                Buffer.BlockCopy(arr, offset, buf, 0, chunk);
                fs.Write(buf, 0, chunk);
                offset += chunk;
            }
        }

        private static void WriteUIntArray(FileStream fs, uint[] arr) {
            if (arr.Length == 0) return;
            int totalBytes = arr.Length * 4;
            byte[] buf = new byte[Math.Min(totalBytes, 1048576)];
            int offset = 0;
            while (offset < totalBytes) {
                int chunk = Math.Min(buf.Length, totalBytes - offset);
                Buffer.BlockCopy(arr, offset, buf, 0, chunk);
                fs.Write(buf, 0, chunk);
                offset += chunk;
            }
        }
    }
}
"""


def _get_face_tess_type():
    cached = getattr(sys, "_meshkit_face_tess_v2", None)
    if cached is not None:
        return cached
    try:
        from System import AppDomain
        for asm in AppDomain.CurrentDomain.GetAssemblies():
            try:
                t = asm.GetType("MeshKitFaceTessV2")
                if t is not None:
                    py_t = clr.GetPythonType(t)
                    setattr(sys, "_meshkit_face_tess_v2", py_t)
                    return py_t
            except Exception:
                pass
        from Microsoft.CSharp import CSharpCodeProvider
        from System.CodeDom.Compiler import CompilerParameters
        provider = CSharpCodeProvider()
        cp = CompilerParameters()
        cp.GenerateInMemory = True
        cp.GenerateExecutable = False
        cp.CompilerOptions = "/optimize+"
        added = set()
        for asm in AppDomain.CurrentDomain.GetAssemblies():
            try:
                if asm.IsDynamic:
                    continue
                loc = asm.Location
                if not loc or loc in added:
                    continue
                an = asm.GetName().Name
                if an in ("System", "System.Core") or (an and an.startswith("SpaceClaim.Api")):
                    cp.ReferencedAssemblies.Add(loc)
                    added.add(loc)
            except Exception:
                pass
        cr = provider.CompileAssemblyFromSource(cp, _CS_FACE_TESS_V2_SRC)
        if cr.Errors.HasErrors:
            return None
        t = cr.CompiledAssembly.GetType("MeshKitFaceTessV2")
        if t is not None:
            py_t = clr.GetPythonType(t)
            setattr(sys, "_meshkit_face_tess_v2", py_t)
            return py_t
        return None
    except Exception:
        return None


def _arr_to_bytes(arr):
    if hasattr(arr, "tobytes"):
        return arr.tobytes()
    return arr.tostring()


def _op_load(doc, job, bin_path):
    t0 = time.time()
    max_faces = int(job.get("max_faces") or 10000)
    req_bodies = job.get("body_indices")
    if isinstance(req_bodies, list) and len(req_bodies) > 0:
        req_body_set = set([int(x) for x in req_bodies])
    else:
        req_body_set = None

    exp_bodies_req = job.get("expand_bodies")
    if isinstance(exp_bodies_req, list) and len(exp_bodies_req) > 0:
        user_expand_set = set([int(x) for x in exp_bodies_req])
    else:
        user_expand_set = set()

    active_bodies = _collect_active_bodies(doc, include_hidden=False)
    body_by_hash = _build_body_lookup(active_bodies)

    # Fast master bbox span & face-count scan (O(1) Faces.Count, avoids materializing 85,000 DesignFace wrappers!)
    master_span_cache = {}
    body_infos = []
    total_faces_all = 0
    for bi, b in enumerate(active_bodies):
        try:
            fc = int(b.Faces.Count)
        except Exception:
            try:
                fc = len(list(b.Faces or []))
            except Exception:
                fc = 0
        total_faces_all += fc
        bname = _safe_str(getattr(b, "Name", u"")) or (u"Body_%d" % (bi + 1))
        span = 0.0
        mid_span = 0.0
        try:
            mb = _get_master(b)
            mh = mb.GetHashCode()
            cached_sp = master_span_cache.get(mh)
            if cached_sp is None:
                bb = mb.Shape.GetBoundingBox(I_MAT)
                mn = bb.MinCorner; mx = bb.MaxCorner
                ds = sorted([abs(float(mx.X - mn.X)) * MM, abs(float(mx.Y - mn.Y)) * MM, abs(float(mx.Z - mn.Z)) * MM])
                cached_sp = (ds[2], ds[1])
                master_span_cache[mh] = cached_sp
            span, mid_span = cached_sp
        except Exception:
            span = 0.0
            mid_span = 0.0
        body_infos.append({
            "body_idx": bi,
            "name": bname,
            "face_count": fc,
            "max_span_mm": round(span, 1),
            "mid_span_mm": round(mid_span, 1),
        })

    # Only build full face lookup if total faces <= 20000 OR there actually are face-level Groups/Selection
    need_full_face_lookup = (total_faces_all <= 20000) or _has_any_face_groups_or_sel()
    if need_full_face_lookup:
        body_faces, by_hash = _build_face_lookup(active_bodies)
    else:
        body_faces, by_hash = {}, {}

    groups_out, face_to_groups = _read_all_groups(by_hash, body_by_hash)
    live_sel_keys, live_sel_face_cnt, live_sel_body_cnt = _read_live_selection(by_hash)

    # Determine which bodies are rendered (ALL active bodies unless user explicitly isolated a subset!)
    if req_body_set is not None:
        render_indices = [bi for bi in range(len(active_bodies)) if bi in req_body_set]
    else:
        render_indices = list(range(len(active_bodies)))

    render_face_total = sum([body_infos[bi]["face_count"] for bi in render_indices])

    # Determine which rendered bodies are expanded to per-face pickable mode vs merged whole-body mode
    face_expand_set = set()
    if req_body_set is not None or render_face_total <= max_faces:
        face_expand_set = set(render_indices)
        hybrid_mode = False
    else:
        hybrid_mode = True
        acc = 0
        grouped_bis = set([k[0] for k in face_to_groups.keys()])
        p1 = sorted(list((user_expand_set | grouped_bis) & set(render_indices)))
        for bi in p1:
            fc = body_infos[bi]["face_count"]
            if fc <= 0:
                continue
            face_expand_set.add(bi)
            acc += fc
        # Priority 2: largest cross-section structural/fluid/tank/corner bodies first (avoid wasting face budget on thin rebars!)
        order = sorted(render_indices, key=lambda i: (-(body_infos[i]["mid_span_mm"] * 2.0 + body_infos[i]["max_span_mm"] * 0.35), -body_infos[i]["face_count"]))
        for bi in order:
            if bi in face_expand_set:
                continue
            fc = body_infos[bi]["face_count"]
            if fc <= 0:
                continue
            if acc + fc > max_faces and len(face_expand_set) > 0:
                continue
            face_expand_set.add(bi)
            acc += fc
            if acc >= max_faces:
                break

    # Populate DesignFace lists ONLY for expanded bodies if not already populated
    for bi in face_expand_set:
        if bi not in body_faces:
            try:
                body_faces[bi] = list(active_bodies[bi].Faces or [])
            except Exception:
                body_faces[bi] = []

    expanded_face_total = sum([body_infos[bi]["face_count"] for bi in face_expand_set])
    if expanded_face_total <= 800:
        face_tol = (0.00035, 0.11, True)
    elif expanded_face_total <= 3000:
        face_tol = (0.00090, 0.17, True)
    else:
        face_tol = (0.00320, 0.34, True)

    n_merged_bodies = len(render_indices) - len(face_expand_set)

    fast_t = _get_face_tess_type()
    cs_buf = fast_t.CreateBuffer() if (fast_t is not None and ModelerFace is not None) else None
    if cs_buf is None:
        return {"ok": False, "error": u"C# 面级网格加速引擎初始化失败"}

    from System import Array as ClrArray

    master_face_cache = {}   # (mh, surf, ang, edges) -> CachedMaster
    master_body_cache = {}   # (mh, surf, ang, edges) -> CachedMaster
    master_geom_cache = {}   # mh -> list of (gtype, rad_mm, area_mm2) per face

    ov_min = [1e30, 1e30, 1e30]
    ov_max = [-1e30, -1e30, -1e30]
    items_meta = []
    pickable_face_count = 0
    merged_body_count = 0

    for bi in render_indices:
        b = active_bodies[bi]
        fc_b = body_infos[bi]["face_count"]
        if fc_b <= 0:
            continue
        bname = body_infos[bi]["name"]
        bspan = body_infos[bi]["max_span_mm"]
        bmid = body_infos[bi].get("mid_span_mm", bspan)
        try:
            mb = _get_master(b)
            if mb is None or mb.Shape is None:
                continue
            mh = mb.GetHashCode()
        except Exception:
            continue
        try:
            tr_to_m = _get_tr_to_master(b)
            tr_w = tr_to_m.Inverse if tr_to_m is not None else I_MAT
        except Exception:
            tr_w = I_MAT
        is_ident, is_neg, tx, ty, tz, ax, ay, az, bx, by, bz, cx, cy, cz = _extract_matrix_basis(tr_w)

        if bi in face_expand_set:
            flist = body_faces.get(bi) or []
            if not flist:
                continue
            s_dev, a_dev, ex_e = face_tol
            m_key = (mh, s_dev, a_dev, ex_e)
            cm = master_face_cache.get(m_key)
            if cm is None:
                mfaces = []
                for df in flist:
                    mf = None
                    try:
                        mdf = df.Master if (hasattr(df, "Master") and df.Master is not None) else df
                        mf = mdf.Shape
                    except Exception:
                        try:
                            mf = df.Shape
                        except Exception:
                            mf = None
                    mfaces.append(mf)
                try:
                    f_arr = ClrArray.CreateInstance(ModelerFace, len(mfaces))
                    for k_i, mf in enumerate(mfaces):
                        f_arr[k_i] = mf
                    cm = fast_t.TessellateMasterFaces(mb.Shape, f_arr, float(s_dev), float(a_dev), bool(ex_e))
                except Exception:
                    cm = None
                master_face_cache[m_key] = cm
            if cm is None:
                continue

            # Cache per-face geom info on master level (huge speedup when masters repeat)
            glist = master_geom_cache.get(mh)
            if glist is None or len(glist) != len(flist):
                glist = [_face_geom_info(df) for df in flist]
                master_geom_cache[mh] = glist

            per_face_geom = cs_buf.AppendCachedFaces(
                cm, bool(is_ident), bool(is_neg),
                float(tx), float(ty), float(tz),
                float(ax), float(ay), float(az),
                float(bx), float(by), float(bz),
                float(cx), float(cy), float(cz),
            )
            for fi_local in range(len(flist)):
                rec = per_face_geom[fi_local]
                if rec is None:
                    continue
                t_start = int(rec[0]); t_cnt = int(rec[1])
                e_start = int(rec[2]); e_cnt = int(rec[3])
                if t_cnt <= 0:
                    continue
                bmin = [float(rec[4]), float(rec[5]), float(rec[6])]
                bmax = [float(rec[7]), float(rec[8]), float(rec[9])]
                ctr = [round(float(rec[10]), 2), round(float(rec[11]), 2), round(float(rec[12]), 2)]
                nrm = [round(float(rec[13]), 4), round(float(rec[14]), 4), round(float(rec[15]), 4)]
                for a_i in range(3):
                    if bmin[a_i] < ov_min[a_i]: ov_min[a_i] = bmin[a_i]
                    if bmax[a_i] > ov_max[a_i]: ov_max[a_i] = bmax[a_i]
                gtype, rad_mm, area_mm2 = glist[fi_local]
                grps = face_to_groups.get((bi, fi_local)) or []
                idx_g = len(items_meta)
                items_meta.append({
                    "i": idx_g,
                    "kind": "face",
                    "bi": bi,
                    "fi": fi_local,
                    "name": u"%s · 面#%d" % (bname, fi_local + 1),
                    "body_name": bname,
                    "face_count": len(flist),
                    "tri_start": t_start,
                    "tri_count": t_cnt,
                    "edge_start": e_start,
                    "edge_count": e_cnt,
                    "bbox": [round(bmin[0], 2), round(bmin[1], 2), round(bmin[2], 2),
                             round(bmax[0], 2), round(bmax[1], 2), round(bmax[2], 2)],
                    "center": ctr,
                    "normal": nrm,
                    "area_mm2": round(area_mm2, 2),
                    "geom_type": gtype,
                    "radius_mm": rad_mm,
                    "groups": list(grps),
                    "suppressed": False,
                    "visible": True,
                })
                pickable_face_count += 1
        else:
            # Merged whole-body mesh: 100% intact visual geometry with Master cache (fast & compact!)
            if n_merged_bodies > 500 and (bmid < 45.0 or fc_b > 120 or (bspan < 250.0 and fc_b > 40)):
                # Thin rods/bolts or complex multi-hundred-face vendor parts: fast coarse mesh, zero missing parts!
                b_tol = (0.0250, 1.15, False)
            elif n_merged_bodies > 500 and bspan < 250.0:
                # Corner castings & simple structural blocks: keep sharp B-Rep edges!
                b_tol = (0.0080, 0.60, True)
            elif n_merged_bodies > 500:
                b_tol = (0.0080, 0.60, True)
            else:
                b_tol = (0.0035, 0.35, True)
            m_key = (mh, b_tol[0], b_tol[1], b_tol[2])
            cm = master_body_cache.get(m_key)
            if cm is None:
                try:
                    cm = fast_t.TessellateMasterBody(mb.Shape, float(b_tol[0]), float(b_tol[1]), bool(b_tol[2]))
                except Exception:
                    cm = None
                master_body_cache[m_key] = cm
            if cm is None or cm.BodyVertCount <= 0:
                continue
            rec = cs_buf.AppendCachedBody(
                cm, bool(is_ident), bool(is_neg),
                float(tx), float(ty), float(tz),
                float(ax), float(ay), float(az),
                float(bx), float(by), float(bz),
                float(cx), float(cy), float(cz),
            )
            if rec is None:
                continue
            t_start = int(rec[0]); t_cnt = int(rec[1])
            e_start = int(rec[2]); e_cnt = int(rec[3])
            if t_cnt <= 0:
                continue
            bmin = [float(rec[4]), float(rec[5]), float(rec[6])]
            bmax = [float(rec[7]), float(rec[8]), float(rec[9])]
            ctr = [round(float(rec[10]), 2), round(float(rec[11]), 2), round(float(rec[12]), 2)]
            for a_i in range(3):
                if bmin[a_i] < ov_min[a_i]: ov_min[a_i] = bmin[a_i]
                if bmax[a_i] > ov_max[a_i]: ov_max[a_i] = bmax[a_i]
            idx_g = len(items_meta)
            items_meta.append({
                "i": idx_g,
                "kind": "body",
                "bi": bi,
                "fi": -1,
                "name": bname,
                "body_name": bname,
                "face_count": fc_b,
                "tri_start": t_start,
                "tri_count": t_cnt,
                "edge_start": e_start,
                "edge_count": e_cnt,
                "bbox": [round(bmin[0], 2), round(bmin[1], 2), round(bmin[2], 2),
                         round(bmax[0], 2), round(bmax[1], 2), round(bmax[2], 2)],
                "center": ctr,
                "normal": [0.0, 0.0, 1.0],
                "area_mm2": 0.0,
                "geom_type": "body",
                "radius_mm": None,
                "groups": [],
                "suppressed": False,
                "visible": True,
            })
            merged_body_count += 1

    if ov_min[0] > 1e20:
        ov_min = [0.0, 0.0, 0.0]
        ov_max = [100.0, 100.0, 100.0]

    v_cnt = cs_buf.VertexCount
    t_cnt = cs_buf.TriCount
    e_cnt = cs_buf.EdgeCount

    doc_path = u""
    try:
        doc_path = _safe_str(doc.Path)
    except Exception:
        pass

    hdr = {
        "version": 2,
        "kind": "faces_hybrid",
        "unit": "mm",
        "doc": doc_path,
        "vertex_count": v_cnt,
        "tri_count": t_cnt,
        "edge_count": e_cnt,
        "overall_bbox": {"min": [round(x, 2) for x in ov_min], "max": [round(x, 2) for x in ov_max]},
        "active_bbox": {"min": [round(x, 2) for x in ov_min], "max": [round(x, 2) for x in ov_max]},
        "bodies": items_meta,
    }
    hdr_bytes = _json_dumps_safe(hdr).encode("utf-8")

    from System import Array as _Arr, Byte as _Byte
    b_arr = _Arr.CreateInstance(_Byte, len(hdr_bytes))
    for k_b in range(len(hdr_bytes)):
        b_arr[k_b] = ord(hdr_bytes[k_b])
    cs_buf.WriteBinary(bin_path, b_arr)

    grouped_face_keys = set(face_to_groups.keys())
    return {
        "ok": True,
        "op": "load",
        "doc": doc_path,
        "total_bodies": len(active_bodies),
        "loaded_bodies": len(render_indices),
        "expanded_bodies": len(face_expand_set),
        "expanded_body_indices": sorted(list(face_expand_set)),
        "merged_bodies": merged_body_count,
        "hybrid_mode": hybrid_mode,
        "total_faces": total_faces_all,
        "loaded_faces": pickable_face_count,
        "grouped_faces": len(grouped_face_keys),
        "truncated": False,
        "max_faces": max_faces,
        "vertex_count": v_cnt,
        "tri_count": t_cnt,
        "edge_count": e_cnt,
        "bodies": body_infos,
        "groups": groups_out,
        "live_selection": {
            "face_keys": live_sel_keys,
            "face_count": live_sel_face_cnt,
            "body_count": live_sel_body_cnt,
        },
        "mesh_bin": bin_path,
        "elapsed_s": round(time.time() - t0, 2),
        "accel": "cs_v2",
    }


def _resolve_face_objects(face_keys, body_faces, use_scdm_selection=False):
    out = []
    seen = set()
    if use_scdm_selection:
        win = Window.ActiveWindow
        sel = list(getattr(win.ActiveContext, "Selection", []) or []) if (win and win.ActiveContext) else []
        for m in sel:
            if _is_design_face_obj(m):
                h = m.GetHashCode()
                if h not in seen:
                    seen.add(h)
                    out.append(m)
        return out

    for pair in (face_keys or []):
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            continue
        bi = int(pair[0]); fi = int(pair[1])
        fl = body_faces.get(bi) if isinstance(body_faces, dict) else (body_faces[bi] if 0 <= bi < len(body_faces) else None)
        if fl and 0 <= fi < len(fl):
            df = fl[fi]
            key = (bi, fi)
            if key not in seen:
                seen.add(key)
                out.append(df)
    return out


def _find_group_by_name(gname):
    win = Window.ActiveWindow
    if win is None:
        return None
    for g in list(getattr(win, "Groups", []) or []):
        if _safe_str(getattr(g, "Name", u"")) == gname:
            return g
    return None


def _op_get_selection(doc):
    active_bodies = _collect_active_bodies(doc, include_hidden=False)
    _, by_hash = _build_face_lookup(active_bodies)
    keys, fcnt, bcnt = _read_live_selection(by_hash)
    return {
        "ok": True,
        "op": "get_selection",
        "face_keys": keys,
        "face_count": fcnt,
        "body_count": bcnt,
    }


def _op_highlight_faces(doc, job):
    win = Window.ActiveWindow
    if win is None or win.ActiveContext is None:
        return {"ok": False, "error": u"SpaceClaim 活动窗口不可用"}
    gname = _safe_str(job.get("group_name") or u"").strip()
    targets = []
    if gname:
        g = _find_group_by_name(gname)
        if g is None:
            return {"ok": False, "error": u"未找到名为「%s」的分组" % gname}
        targets = list(getattr(g, "Members", []) or [])
    else:
        active_bodies = _collect_active_bodies(doc, include_hidden=False)
        body_faces, _ = _build_face_lookup(active_bodies)
        targets = _resolve_face_objects(job.get("face_keys") or [], body_faces, False)

    col = List[IDocObject]()
    for t in targets:
        try:
            col.Add(t)
        except Exception:
            pass
    try:
        win.ActiveContext.Selection = List[IDocObject]()
        if col.Count > 0:
            win.ActiveContext.Selection = col
    except Exception as e:
        return {"ok": False, "error": u"同步高亮失败: %s" % _safe_str(e)}
    return {"ok": True, "op": "highlight_faces", "highlighted": int(col.Count)}


def _op_create_group(doc, job):
    gname = _safe_str(job.get("name") or u"").strip()
    if not gname:
        return {"ok": False, "error": u"请输入分组名称"}
    replace = bool(job.get("replace", True))
    use_sel = bool(job.get("use_scdm_selection", False))

    active_bodies = _collect_active_bodies(doc, include_hidden=False)
    body_faces, by_hash = _build_face_lookup(active_bodies)
    flist = _resolve_face_objects(job.get("face_keys") or [], body_faces, use_sel)
    if not flist:
        return {"ok": False, "error": u"请先选择至少 1 个面" if not use_sel else u"SpaceClaim 中当前未选中任何面"}

    elem_t = _get_group_elem_type()
    err_holder = [None]

    def _do():
        try:
            existing = _find_group_by_name(gname)
            if existing is not None:
                if not replace:
                    err_holder[0] = u"已存在同名分组「%s」" % gname
                    return
                existing.Delete()
            col = List[elem_t]()
            for f in flist:
                col.Add(f)
            Group.Create(doc.MainPart, gname, col)
        except Exception as e:
            err_holder[0] = _safe_str(e)

    WriteBlock.ExecuteTask("MeshKit Create Group: " + gname, _do)
    if err_holder[0]:
        return {"ok": False, "error": err_holder[0]}

    groups_out, face_to_groups = _read_all_groups(by_hash, _build_body_lookup(active_bodies))
    return {
        "ok": True,
        "op": "create_group",
        "name": gname,
        "face_count": len(flist),
        "grouped_faces": len(face_to_groups),
        "groups": groups_out,
        "message": u"已创建分组「%s」（含 %d 个面）" % (gname, len(flist)),
    }


def _op_append_group(doc, job):
    gname = _safe_str(job.get("name") or u"").strip()
    if not gname:
        return {"ok": False, "error": u"未指定目标分组"}
    use_sel = bool(job.get("use_scdm_selection", False))
    active_bodies = _collect_active_bodies(doc, include_hidden=False)
    body_faces, by_hash = _build_face_lookup(active_bodies)
    add_faces = _resolve_face_objects(job.get("face_keys") or [], body_faces, use_sel)
    if not add_faces:
        return {"ok": False, "error": u"请先选择要追加的面"}

    g = _find_group_by_name(gname)
    if g is None:
        return {"ok": False, "error": u"未找到分组「%s」" % gname}

    existing_members = list(getattr(g, "Members", []) or [])
    merged = list(existing_members)
    added = 0
    for f in add_faces:
        dup = False
        for em in existing_members:
            try:
                if em == f or em.Equals(f):
                    dup = True
                    break
            except Exception:
                pass
        if not dup:
            merged.append(f)
            added += 1

    elem_t = _get_group_elem_type()
    err_holder = [None]

    def _do():
        try:
            g2 = _find_group_by_name(gname)
            if g2 is not None:
                g2.Delete()
            col = List[elem_t]()
            for m in merged:
                col.Add(m)
            Group.Create(doc.MainPart, gname, col)
        except Exception as e:
            err_holder[0] = _safe_str(e)

    WriteBlock.ExecuteTask("MeshKit Append Group: " + gname, _do)
    if err_holder[0]:
        return {"ok": False, "error": err_holder[0]}

    groups_out, face_to_groups = _read_all_groups(by_hash, _build_body_lookup(active_bodies))
    return {
        "ok": True,
        "op": "append_group",
        "name": gname,
        "added": added,
        "total": len(merged),
        "grouped_faces": len(face_to_groups),
        "groups": groups_out,
        "message": u"已向分组「%s」追加 %d 个新面（共 %d 个成员）" % (gname, added, len(merged)),
    }


def _op_remove_from_group(doc, job):
    gname = _safe_str(job.get("name") or u"").strip()
    if not gname:
        return {"ok": False, "error": u"未指定目标分组"}
    active_bodies = _collect_active_bodies(doc, include_hidden=False)
    body_faces, by_hash = _build_face_lookup(active_bodies)
    rem_faces = _resolve_face_objects(job.get("face_keys") or [], body_faces, False)
    if not rem_faces:
        return {"ok": False, "error": u"请先选择要移除的面"}

    g = _find_group_by_name(gname)
    if g is None:
        return {"ok": False, "error": u"未找到分组「%s」" % gname}

    existing_members = list(getattr(g, "Members", []) or [])
    kept = []
    removed = 0
    for em in existing_members:
        hit = False
        for rf in rem_faces:
            try:
                if em == rf or em.Equals(rf):
                    hit = True
                    break
            except Exception:
                pass
        if hit:
            removed += 1
        else:
            kept.append(em)

    elem_t = _get_group_elem_type()
    err_holder = [None]

    def _do():
        try:
            g2 = _find_group_by_name(gname)
            if g2 is not None:
                g2.Delete()
            if kept:
                col = List[elem_t]()
                for m in kept:
                    col.Add(m)
                Group.Create(doc.MainPart, gname, col)
        except Exception as e:
            err_holder[0] = _safe_str(e)

    WriteBlock.ExecuteTask("MeshKit Remove From Group: " + gname, _do)
    if err_holder[0]:
        return {"ok": False, "error": err_holder[0]}

    groups_out, face_to_groups = _read_all_groups(by_hash, _build_body_lookup(active_bodies))
    msg = (u"已从「%s」移除 %d 个面（剩余 %d 个）" % (gname, removed, len(kept))) if kept else (u"分组「%s」的成员已全部移除并自动清理该空组" % gname)
    return {
        "ok": True,
        "op": "remove_from_group",
        "name": gname,
        "removed": removed,
        "remaining": len(kept),
        "grouped_faces": len(face_to_groups),
        "groups": groups_out,
        "message": msg,
    }


def _op_rename_group(doc, job):
    old_name = _safe_str(job.get("old_name") or u"").strip()
    new_name = _safe_str(job.get("new_name") or u"").strip()
    if not old_name or not new_name:
        return {"ok": False, "error": u"原名称和新名称均不能为空"}
    if old_name == new_name:
        return {"ok": False, "error": u"新名称与原名称相同"}
    if _find_group_by_name(new_name) is not None:
        return {"ok": False, "error": u"已存在同名分组「%s」" % new_name}
    g = _find_group_by_name(old_name)
    if g is None:
        return {"ok": False, "error": u"未找到分组「%s」" % old_name}

    members = list(getattr(g, "Members", []) or [])
    elem_t = _get_group_elem_type()
    err_holder = [None]

    def _do():
        try:
            g2 = _find_group_by_name(old_name)
            if g2 is None:
                err_holder[0] = u"未找到分组「%s」" % old_name
                return
            renamed = False
            try:
                if hasattr(g2, "SetName"):
                    g2.SetName(new_name)
                    renamed = (_safe_str(getattr(g2, "Name", u"")) == new_name)
            except Exception:
                renamed = False
            if not renamed:
                g2.Delete()
                if members:
                    col = List[elem_t]()
                    for m in members:
                        col.Add(m)
                    Group.Create(doc.MainPart, new_name, col)
        except Exception as e:
            err_holder[0] = _safe_str(e)

    WriteBlock.ExecuteTask("MeshKit Rename Group: " + old_name + " -> " + new_name, _do)
    if err_holder[0]:
        return {"ok": False, "error": err_holder[0]}

    active_bodies = _collect_active_bodies(doc, include_hidden=False)
    _, by_hash = _build_face_lookup(active_bodies)
    groups_out, face_to_groups = _read_all_groups(by_hash, _build_body_lookup(active_bodies))
    return {
        "ok": True,
        "op": "rename_group",
        "old_name": old_name,
        "new_name": new_name,
        "grouped_faces": len(face_to_groups),
        "groups": groups_out,
        "message": u"已将分组「%s」重命名为「%s」" % (old_name, new_name),
    }


def _op_delete_group(doc, job):
    gname = _safe_str(job.get("name") or u"").strip()
    if not gname:
        return {"ok": False, "error": u"未指定要删除的分组名称"}
    g = _find_group_by_name(gname)
    if g is None:
        return {"ok": False, "error": u"未找到分组「%s」" % gname}

    err_holder = [None]

    def _do():
        try:
            g2 = _find_group_by_name(gname)
            if g2 is not None:
                g2.Delete()
        except Exception as e:
            err_holder[0] = _safe_str(e)

    WriteBlock.ExecuteTask("MeshKit Delete Group: " + gname, _do)
    if err_holder[0]:
        return {"ok": False, "error": err_holder[0]}

    active_bodies = _collect_active_bodies(doc, include_hidden=False)
    _, by_hash = _build_face_lookup(active_bodies)
    groups_out, face_to_groups = _read_all_groups(by_hash, _build_body_lookup(active_bodies))
    return {
        "ok": True,
        "op": "delete_group",
        "name": gname,
        "grouped_faces": len(face_to_groups),
        "groups": groups_out,
        "message": u"已删除分组「%s」" % gname,
    }


def main():
    tmp = _temp_dir()
    job_path = os.path.join(tmp, "meshkit_scdm_groups_job.json")
    res_path = os.path.join(tmp, "meshkit_scdm_groups_res.json")
    bin_path = os.path.join(tmp, "meshkit_scdm_face_mesh.bin")

    try:
        job = _read_json(job_path)
        op = (job.get("op") or "load").strip().lower()
        doc = _get_doc()
        if doc is None or doc.MainPart is None:
            _write_json(res_path, {"ok": False, "error": u"未找到当前打开的 SpaceClaim 文档"})
            return

        if op == "load":
            res = _op_load(doc, job, bin_path)
        elif op == "get_selection":
            res = _op_get_selection(doc)
        elif op == "highlight_faces":
            res = _op_highlight_faces(doc, job)
        elif op == "create_group":
            res = _op_create_group(doc, job)
        elif op == "append_group":
            res = _op_append_group(doc, job)
        elif op == "remove_from_group":
            res = _op_remove_from_group(doc, job)
        elif op == "rename_group":
            res = _op_rename_group(doc, job)
        elif op == "delete_group":
            res = _op_delete_group(doc, job)
        else:
            res = {"ok": False, "error": u"不支持的操作: %s" % op}

        _write_json(res_path, res)
    except Exception as e:
        _write_json(res_path, {
            "ok": False,
            "error": _safe_str(e),
            "trace": _safe_str(traceback.format_exc()),
        })


main()
