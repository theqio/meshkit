# -*- coding: utf-8 -*-
r"""
MeshKit SpaceClaim High-Precision 3D Preview Mesh Exporter (IronPython 2.7)
===========================================================================
Exports real SpaceClaim B-Rep triangulated surface meshes (position + smooth
normal) and exact CAD B-Rep feature edges (boundary edges of each CAD face)
into a compact 4-byte-aligned binary buffer for the offline WebGL 3D viewer.

Reads job JSON from:  %TEMP%\meshkit_scdm_mesh_job.json
Writes binary to:     %TEMP%\meshkit_preview_mesh.bin
Writes status JSON:   %TEMP%\meshkit_scdm_mesh_res.json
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

from SpaceClaim.Api.V22 import Window, DesignBody
try:
    from SpaceClaim.Api.V22 import IDesignBody
except Exception:
    IDesignBody = None
from SpaceClaim.Api.V22.Geometry import Point, Vector, Matrix

TessellationOptions = None
for _mod_name in (
    "SpaceClaim.Api.V22.Modeler",
    "SpaceClaim.Api.V22.Geometry",
    "SpaceClaim.Api.V22",
):
    try:
        _m = __import__(_mod_name, fromlist=["TessellationOptions"])
        TessellationOptions = getattr(_m, "TessellationOptions", None)
        if TessellationOptions is not None:
            break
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
        return unicode(round(obj, 4))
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


def _arr_to_bytes(arr):
    if hasattr(arr, "tobytes"):
        return arr.tobytes()
    return arr.tostring()


def _get_master(b):
    return b.Master if hasattr(b, "Master") else b


def _get_tr_to_master(b):
    return b.TransformToMaster if hasattr(b, "TransformToMaster") else I_MAT


def _is_suppressed(b):
    """以 SpaceClaim 界面真实的实例级 IsSuppressed 为准（不被过期 Master.IsSuppressed 误导），并检查祖先组件链"""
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


def _body_color_rgb(b):
    try:
        c = b.GetColor(None)
        if c is not None:
            return [int(c.R), int(c.G), int(c.B)]
    except Exception:
        pass
    return None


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


def _collect_all_bodies(doc):
    """Reliably collect all DesignBody occurrences in both AddIn and Headless modes."""
    mp = doc.MainPart
    # 1) Prefer SpaceClaim Scripting GetRootPart().GetAllBodies() if available
    try:
        rp = GetRootPart()
        if rp is not None and hasattr(rp, "GetAllBodies"):
            res = list(rp.GetAllBodies())
            if res:
                return res
    except Exception:
        pass

    # 2) Recursive walk of Components/Bodies (matches scdm_batch.py, preserves occurrence TransformToMaster)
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

    # 3) Concrete DesignBody generic fallback (satisfies TDocObject constraint)
    try:
        res = list(mp.GetDescendants[DesignBody]())
        if res:
            return res
    except Exception:
        pass

    # 4) Legacy IDesignBody fallback
    if IDesignBody is not None:
        try:
            return list(mp.GetDescendants[IDesignBody]())
        except Exception:
            pass
    return []


def _master_max_dim_m(mb, span_cache):
    """Return cached max bbox dimension in meters for a Master body (used for small-feature refinement)."""
    h = mb.GetHashCode()
    v = span_cache.get(h)
    if v is not None:
        return v
    try:
        bb = mb.Shape.GetBoundingBox(I_MAT)
        mn = bb.MinCorner
        mx = bb.MaxCorner
        v = max(abs(float(mx.X - mn.X)), abs(float(mx.Y - mn.Y)), abs(float(mx.Z - mn.Z)))
    except Exception:
        v = 1.0
    span_cache[h] = v
    return v


_CS_ACCEL_SRC = r"""
using System;
using System.Collections.Generic;
using System.IO;
using SpaceClaim.Api.V22.Modeler;

public static class MeshKitFastTessV2 {
    public static object[] TessellateMaster(Body shape, double surfDev, double angleDev, bool extractEdges) {
        var opts = new TessellationOptions(surfDev, angleDev, 0.0, 0.0);
        var tess = shape.GetTessellation(null, opts, true, false);
        var pos = new List<float>(4096);
        var nrm = new List<float>(4096);
        var tris = new List<int>(4096);
        var edges = new List<int>(extractEdges ? 1024 : 0);
        int vBase = 0;
        double minx = 1e30, miny = 1e30, minz = 1e30;
        double maxx = -1e30, maxy = -1e30, maxz = -1e30;
        var edgeCnt = extractEdges ? new Dictionary<long, int>(1024) : null;

        foreach (var kv in tess) {
            var ft = kv.Value;
            if (ft == null) continue;
            var verts = ft.Vertices;
            var facets = ft.Facets;
            if (verts == null || facets == null) continue;
            int nv = verts.Count;
            if (nv <= 0) continue;
            foreach (var v in verts) {
                var p = v.Position;
                var n = v.Normal;
                float px = (float)p.X, py = (float)p.Y, pz = (float)p.Z;
                pos.Add(px); pos.Add(py); pos.Add(pz);
                nrm.Add((float)n.X); nrm.Add((float)n.Y); nrm.Add((float)n.Z);
                double mx = px * 1000.0, my = py * 1000.0, mz = pz * 1000.0;
                if (mx < minx) minx = mx; if (my < miny) miny = my; if (mz < minz) minz = mz;
                if (mx > maxx) maxx = mx; if (my > maxy) maxy = my; if (mz > maxz) maxz = mz;
            }
            if (extractEdges) {
                edgeCnt.Clear();
                foreach (var fac in facets) {
                    int a = fac.Vertex0, b = fac.Vertex1, c = fac.Vertex2;
                    tris.Add(vBase + a); tris.Add(vBase + b); tris.Add(vBase + c);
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
                        edges.Add(vBase + (int)(ekv.Key >> 32));
                        edges.Add(vBase + (int)(ekv.Key & 0xFFFFFFFFL));
                    }
                }
            } else {
                foreach (var fac in facets) {
                    tris.Add(vBase + fac.Vertex0);
                    tris.Add(vBase + fac.Vertex1);
                    tris.Add(vBase + fac.Vertex2);
                }
            }
            vBase += nv;
        }
        return new object[] {
            pos.ToArray(), nrm.ToArray(), tris.ToArray(), edges.ToArray(),
            vBase, new double[] { minx, miny, minz, maxx, maxy, maxz }
        };
    }

    public static MeshBuffer CreateBuffer() {
        return new MeshBuffer();
    }

    public class MeshBuffer {
        private List<float> pos = new List<float>(65536);
        private List<float> nrm = new List<float>(65536);
        private List<uint> tris = new List<uint>(65536);
        private List<uint> edges = new List<uint>(32768);
        public int VertexCount = 0;
        public int TriCount = 0;
        public int EdgeCount = 0;

        public double[] AppendInstance(
            object[] cached, bool isIdent, bool isNeg,
            double tx, double ty, double tz,
            double ax, double ay, double az,
            double bx, double by, double bz,
            double cx, double cy, double cz
        ) {
            float[] lPos = (float[])cached[0];
            float[] lNrm = (float[])cached[1];
            int[] lTris = (int[])cached[2];
            int[] lEdges = (int[])cached[3];
            int nv = (int)cached[4];
            double[] lbbox = (double[])cached[5];
            uint vOff = (uint)VertexCount;
            double bminx = 1e30, bminy = 1e30, bminz = 1e30;
            double bmaxx = -1e30, bmaxy = -1e30, bmaxz = -1e30;
            int n3 = nv * 3;
            if (isIdent) {
                for (int i = 0; i < n3; i++) {
                    pos.Add(lPos[i] * 1000.0f);
                    nrm.Add(lNrm[i]);
                }
                bminx = lbbox[0]; bminy = lbbox[1]; bminz = lbbox[2];
                bmaxx = lbbox[3]; bmaxy = lbbox[4]; bmaxz = lbbox[5];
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
                    pos.Add((float)wx); pos.Add((float)wy); pos.Add((float)wz);
                    if (wx < bminx) bminx = wx; if (wy < bminy) bminy = wy; if (wz < bminz) bminz = wz;
                    if (wx > bmaxx) bmaxx = wx; if (wy > bmaxy) bmaxy = wy; if (wz > bmaxz) bmaxz = wz;

                    double nx = lNrm[i], ny = lNrm[i + 1], nz = lNrm[i + 2];
                    double wnx = nax * nx + nbx * ny + ncx * nz;
                    double wny = nay * nx + nby * ny + ncy * nz;
                    double wnz = naz * nx + nbz * ny + ncz * nz;
                    double nl = Math.Sqrt(wnx * wnx + wny * wny + wnz * wnz);
                    if (nl > 1e-12) { double inv = 1.0 / nl; wnx *= inv; wny *= inv; wnz *= inv; }
                    nrm.Add((float)wnx); nrm.Add((float)wny); nrm.Add((float)wnz);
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
            for (int i = 0; i < lEdges.Length; i++) {
                edges.Add(vOff + (uint)lEdges[i]);
            }
            VertexCount += nv;
            TriCount += lTris.Length / 3;
            EdgeCount += lEdges.Length / 2;
            return new double[] { bminx, bminy, bminz, bmaxx, bmaxy, bmaxz };
        }

        public void WriteBinary(string binPath, byte[] hdrBytes) {
            using (var fs = new FileStream(binPath, FileMode.Create, FileAccess.Write, FileShare.None, 262144))
            using (var bw = new BinaryWriter(fs)) {
                bw.Write((uint)hdrBytes.Length);
                bw.Write(hdrBytes);
                WriteFloats(fs, pos.ToArray());
                WriteFloats(fs, nrm.ToArray());
                WriteUInts(fs, tris.ToArray());
                WriteUInts(fs, edges.ToArray());
            }
        }

        private static void WriteFloats(FileStream fs, float[] arr) {
            if (arr.Length == 0) return;
            int totalBytes = arr.Length * 4;
            byte[] buf = new byte[Math.Min(totalBytes, 1048576)];
            int off = 0;
            while (off < totalBytes) {
                int n = Math.Min(buf.Length, totalBytes - off);
                Buffer.BlockCopy(arr, off, buf, 0, n);
                fs.Write(buf, 0, n);
                off += n;
            }
        }

        private static void WriteUInts(FileStream fs, uint[] arr) {
            if (arr.Length == 0) return;
            int totalBytes = arr.Length * 4;
            byte[] buf = new byte[Math.Min(totalBytes, 1048576)];
            int off = 0;
            while (off < totalBytes) {
                int n = Math.Min(buf.Length, totalBytes - off);
                Buffer.BlockCopy(arr, off, buf, 0, n);
                fs.Write(buf, 0, n);
                off += n;
            }
        }
    }
}
"""


def _get_fast_tess_type():
    """Compile and cache in-process C# JIT mesh extractor once per SpaceClaim session."""
    cached = getattr(sys, "_meshkit_fast_tess_v3", None)
    if cached is not None:
        return cached
    try:
        import clr, System
        from Microsoft.CSharp import CSharpCodeProvider
        from System.CodeDom.Compiler import CompilerParameters
        provider = CSharpCodeProvider()
        cp = CompilerParameters()
        cp.GenerateInMemory = True
        cp.GenerateExecutable = False
        cp.CompilerOptions = "/optimize+"
        added = set()
        for asm in System.AppDomain.CurrentDomain.GetAssemblies():
            try:
                if asm.IsDynamic:
                    continue
                loc = asm.Location
                if not loc or loc in added:
                    continue
                aname = asm.GetName().Name
                if aname in ("System", "System.Core") or aname.startswith("SpaceClaim.Api"):
                    cp.ReferencedAssemblies.Add(loc)
                    added.add(loc)
            except Exception:
                pass
        res = provider.CompileAssemblyFromSource(cp, _CS_ACCEL_SRC)
        if res.Errors.HasErrors:
            return None
        t = res.CompiledAssembly.GetType("MeshKitFastTessV2")
        if t is not None:
            py_t = clr.GetPythonType(t)
            setattr(sys, "_meshkit_fast_tess_v3", py_t)
            return py_t
        return None
    except Exception:
        return None


def _tessellate_master(shape, surf_dev_m, angle_dev_rad, extract_edges=True):
    """Tessellate one Master Shape once, returning local verts(m & mm)/norms/tris/B-Rep edges/bbox."""
    opts = TessellationOptions(float(surf_dev_m), float(angle_dev_rad), 0.0, 0.0)
    tess = shape.GetTessellation(None, opts, True, False)

    l_pos = array.array("f")     # flat [x, y, z, ...] in meters
    l_pos_mm = array.array("f")  # flat [x, y, z, ...] in mm (fast-path extend for identity)
    l_nrm = array.array("f")     # flat [nx, ny, nz, ...]
    l_tris = []                  # flat [i0, i1, i2, ...]
    l_edges = []                 # flat [e0, e1, ...] exact B-Rep boundary edges of each face
    v_base = 0

    pos_app = l_pos.append
    pmm_app = l_pos_mm.append
    nrm_app = l_nrm.append
    tri_app = l_tris.append
    edg_app = l_edges.append
    mm = MM

    lminx = 1e30; lminy = 1e30; lminz = 1e30
    lmaxx = -1e30; lmaxy = -1e30; lmaxz = -1e30

    for kv in tess:
        ft = kv.Value
        if ft is None:
            continue
        verts = ft.Vertices
        facets = ft.Facets
        if verts is None or facets is None:
            continue
        nv = verts.Count
        if nv <= 0:
            continue
        for i in range(nv):
            v = verts[i]
            p = v.Position
            n = v.Normal
            px = float(p.X); py = float(p.Y); pz = float(p.Z)
            pos_app(px); pos_app(py); pos_app(pz)
            mx = px * mm; my = py * mm; mz = pz * mm
            pmm_app(mx); pmm_app(my); pmm_app(mz)
            if mx < lminx: lminx = mx
            if my < lminy: lminy = my
            if mz < lminz: lminz = mz
            if mx > lmaxx: lmaxx = mx
            if my > lmaxy: lmaxy = my
            if mz > lmaxz: lmaxz = mz
            nrm_app(float(n.X)); nrm_app(float(n.Y)); nrm_app(float(n.Z))

        vb = v_base
        if extract_edges:
            edge_cnt = {}
            ec_get = edge_cnt.get
            for fac in facets:
                a = int(fac.Vertex0)
                b = int(fac.Vertex1)
                c = int(fac.Vertex2)
                tri_app(vb + a); tri_app(vb + b); tri_app(vb + c)
                # Pack undirected vertex pair into one int key (much faster than tuples in IronPython)
                e1 = (a << 22) | b if a < b else (b << 22) | a
                e2 = (b << 22) | c if b < c else (c << 22) | b
                e3 = (c << 22) | a if c < a else (a << 22) | c
                edge_cnt[e1] = ec_get(e1, 0) + 1
                edge_cnt[e2] = ec_get(e2, 0) + 1
                edge_cnt[e3] = ec_get(e3, 0) + 1

            mask = (1 << 22) - 1
            for ek, cnt in edge_cnt.items():
                if cnt == 1:
                    edg_app(vb + (ek >> 22))
                    edg_app(vb + (ek & mask))
        else:
            for fac in facets:
                tri_app(vb + int(fac.Vertex0))
                tri_app(vb + int(fac.Vertex1))
                tri_app(vb + int(fac.Vertex2))

        v_base += nv

    lbbox = (lminx, lminy, lminz, lmaxx, lmaxy, lmaxz)
    return (l_pos, l_pos_mm, l_nrm, l_tris, l_edges, v_base, lbbox)


def _extract_matrix_basis(tr_w):
    """Extract origin & basis vectors once for fast scalar vertex transformation."""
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


def main():
    t0 = time.time()
    tmp = _temp_dir()
    job_path = os.path.join(tmp, "meshkit_scdm_mesh_job.json")
    res_path = os.path.join(tmp, "meshkit_scdm_mesh_res.json")
    bin_path = os.path.join(tmp, "meshkit_preview_mesh.bin")

    try:
        if TessellationOptions is None:
            _write_json(res_path, {"ok": False, "error": "SpaceClaim TessellationOptions API unavailable"})
            return

        job = _read_json(job_path)
        include_sup = bool(job.get("include_suppressed", True))
        quality = (job.get("quality") or "high").strip().lower()

        doc = _get_doc()
        if doc is None or doc.MainPart is None:
            _write_json(res_path, {"ok": False, "error": "未找到当前打开的 SpaceClaim 文档"})
            return

        doc_path = u""
        try:
            doc_path = unicode(doc.Path or u"")
        except Exception:
            doc_path = u""

        all_bodies = _collect_all_bodies(doc)
        # Count active vs suppressed to pick adaptive high-detail tolerances
        active_cnt = 0
        sup_cnt = 0
        body_flags = []
        for b in all_bodies:
            sup = _is_suppressed(b)
            vis = _is_visible(b)
            body_flags.append((b, sup, vis))
            if sup:
                sup_cnt += 1
            else:
                active_cnt += 1

        if quality == "ultra":
            if active_cnt <= 80:
                act_tol = (0.00018, 0.065)
                tiny_tol = (0.00018, 0.065)
            elif active_cnt <= 260:
                act_tol = (0.00050, 0.11)
                tiny_tol = (0.00100, 0.20)
            else:
                act_tol = (0.00090, 0.15)
                tiny_tol = (0.00200, 0.30)
        elif quality == "fast":
            # Lightweight 3D plugin viewport preset: keeps 2,000+ rebar assemblies compact & 60 FPS
            if active_cnt <= 120:
                act_tol = (0.00080, 0.16)
                tiny_tol = (0.00120, 0.24)
            elif active_cnt <= 500:
                act_tol = (0.00220, 0.28)
                tiny_tol = (0.00450, 0.50)
            else:
                act_tol = (0.00600, 0.55)
                tiny_tol = (0.01000, 0.78)
        else:
            # Default "high": smooth curved pipes/holes/fillets while staying fast on 1000-part assemblies
            if active_cnt <= 80:
                act_tol = (0.00040, 0.11)
                tiny_tol = (0.00040, 0.11)
            elif active_cnt <= 260:
                act_tol = (0.00100, 0.17)
                tiny_tol = (0.00220, 0.32)
            elif active_cnt <= 800:
                act_tol = (0.00180, 0.22)
                tiny_tol = (0.00400, 0.48)
            else:
                act_tol = (0.00450, 0.45)
                tiny_tol = (0.00850, 0.70)

        # Adaptive suppressed-body tessellation: keeps 2,000+ suppressed vendor valves/accessories
        # fast & compact while preserving 100% razor-sharp detail + B-Rep edges on active bodies
        if sup_cnt <= 200:
            sup_tol = (0.0050, 0.45)
            sup_extract_edges = True
        elif sup_cnt <= 600:
            sup_tol = (0.0120, 0.78)
            sup_extract_edges = False
        else:
            sup_tol = (0.0250, 1.05)
            sup_extract_edges = False

        fast_t = _get_fast_tess_type()
        cs_buf = fast_t.CreateBuffer() if fast_t is not None else None
        if cs_buf is None:
            pos_arr = array.array("f")
            nrm_arr = array.array("f")
            tri_arr = array.array("I")
            edge_arr = array.array("I")
            pos_app = pos_arr.append
            nrm_app = nrm_arr.append
            tri_app = tri_arr.append
            pos_ext = pos_arr.extend
            nrm_ext = nrm_arr.extend
            tri_ext = tri_arr.extend
            edg_ext = edge_arr.extend
        mm = MM

        master_cache = {}
        span_cache = {}
        bodies_meta = []
        g_vcount = 0
        g_tcount = 0
        g_ecount = 0

        ov_min = [1e30, 1e30, 1e30]
        ov_max = [-1e30, -1e30, -1e30]
        act_min = [1e30, 1e30, 1e30]
        act_max = [-1e30, -1e30, -1e30]

        for idx, (b, sup, vis) in enumerate(body_flags):
            if sup and not include_sup:
                continue
            try:
                mb = _get_master(b)
                if mb is None or mb.Shape is None:
                    continue
            except Exception:
                continue

            if sup:
                tol = sup_tol
                extract_edges = sup_extract_edges
            elif active_cnt > 80:
                # For large assemblies, keep structural/medium bodies super crisp while preventing tiny bolts/valves from exploding triangle & edge counts
                mdim = _master_max_dim_m(mb, span_cache)
                if active_cnt > 600 and quality != "ultra" and mdim < 0.25:
                    tol = (0.0150, 0.90)
                    extract_edges = False
                else:
                    tol = tiny_tol if mdim < 0.12 else act_tol
                    extract_edges = True
            else:
                tol = act_tol
                extract_edges = True
            m_key = (mb.GetHashCode(), tol[0], tol[1], extract_edges)
            cached = master_cache.get(m_key)
            if cached is None:
                try:
                    if cs_buf is not None:
                        cached = fast_t.TessellateMaster(mb.Shape, float(tol[0]), float(tol[1]), bool(extract_edges))
                    else:
                        cached = _tessellate_master(mb.Shape, tol[0], tol[1], extract_edges)
                except Exception:
                    continue
                master_cache[m_key] = cached

            if cs_buf is not None:
                nv = int(cached[4])
                l_tris_len = len(cached[2])
                l_edges_len = len(cached[3])
                if nv <= 0 or l_tris_len <= 0:
                    continue
            else:
                l_pos, l_pos_mm, l_nrm, l_tris, l_edges, nv, lbbox = cached
                if nv <= 0 or not l_tris:
                    continue

            try:
                tr_to_m = _get_tr_to_master(b)
                tr_w = tr_to_m.Inverse if tr_to_m is not None else I_MAT
            except Exception:
                tr_w = I_MAT

            (is_ident, is_neg, tx, ty, tz,
             ax, ay, az, bx, by, bz, cx, cy, cz) = _extract_matrix_basis(tr_w)

            v_off = g_vcount
            t_start = g_tcount
            e_start = g_ecount

            if cs_buf is not None:
                bb_res = cs_buf.AppendInstance(
                    cached, bool(is_ident), bool(is_neg),
                    float(tx), float(ty), float(tz),
                    float(ax), float(ay), float(az),
                    float(bx), float(by), float(bz),
                    float(cx), float(cy), float(cz),
                )
                bminx = float(bb_res[0]); bminy = float(bb_res[1]); bminz = float(bb_res[2])
                bmaxx = float(bb_res[3]); bmaxy = float(bb_res[4]); bmaxz = float(bb_res[5])
                ntri = l_tris_len // 3
                nedge = l_edges_len // 2
                g_vcount += nv
                g_tcount += ntri
                g_ecount += nedge
            else:
                if is_ident:
                    pos_ext(l_pos_mm)
                    nrm_ext(l_nrm)
                    bminx, bminy, bminz, bmaxx, bmaxy, bmaxz = lbbox
                else:
                    bminx = 1e30; bminy = 1e30; bminz = 1e30
                    bmaxx = -1e30; bmaxy = -1e30; bmaxz = -1e30
                    is_pure_trans = (
                        abs(ax - 1.0) < 1e-9 and abs(ay) < 1e-9 and abs(az) < 1e-9 and
                        abs(bx) < 1e-9 and abs(by - 1.0) < 1e-9 and abs(bz) < 1e-9 and
                        abs(cx) < 1e-9 and abs(cy) < 1e-9 and abs(cz - 1.0) < 1e-9
                    )
                    if is_pure_trans:
                        txm = tx * mm; tym = ty * mm; tzm = tz * mm
                        nrm_ext(l_nrm)
                        for i in range(0, nv * 3, 3):
                            pos_app(l_pos_mm[i] + txm)
                            pos_app(l_pos_mm[i + 1] + tym)
                            pos_app(l_pos_mm[i + 2] + tzm)
                        bminx = lbbox[0] + txm; bminy = lbbox[1] + tym; bminz = lbbox[2] + tzm
                        bmaxx = lbbox[3] + txm; bmaxy = lbbox[4] + tym; bmaxz = lbbox[5] + tzm
                    else:
                        nsign = -1.0 if is_neg else 1.0
                        txm = tx * mm; tym = ty * mm; tzm = tz * mm
                        axm = ax * mm; aym = ay * mm; azm = az * mm
                        bxm = bx * mm; bym = by * mm; bzm = bz * mm
                        cxm = cx * mm; cym = cy * mm; czm = cz * mm
                        nax = ax * nsign; nay = ay * nsign; naz = az * nsign
                        nbx = bx * nsign; nby = by * nsign; nbz = bz * nsign
                        ncx = cx * nsign; ncy = cy * nsign; ncz = cz * nsign
                        for i in range(0, nv * 3, 3):
                            lx = l_pos[i]; ly = l_pos[i + 1]; lz = l_pos[i + 2]
                            wx = txm + axm * lx + bxm * ly + cxm * lz
                            wy = tym + aym * lx + bym * ly + cym * lz
                            wz = tzm + azm * lx + bzm * ly + czm * lz
                            pos_app(wx); pos_app(wy); pos_app(wz)

                            nx = l_nrm[i]; ny = l_nrm[i + 1]; nz = l_nrm[i + 2]
                            nrm_app(nax * nx + nbx * ny + ncx * nz)
                            nrm_app(nay * nx + nby * ny + ncy * nz)
                            nrm_app(naz * nx + nbz * ny + ncz * nz)

                            if wx < bminx: bminx = wx
                            if wy < bminy: bminy = wy
                            if wz < bminz: bminz = wz
                            if wx > bmaxx: bmaxx = wx
                            if wy > bmaxy: bmaxy = wy
                            if wz > bmaxz: bmaxz = wz

                if is_neg:
                    for i in range(0, len(l_tris), 3):
                        tri_app(v_off + l_tris[i])
                        tri_app(v_off + l_tris[i + 2])
                        tri_app(v_off + l_tris[i + 1])
                elif v_off == 0:
                    tri_ext(l_tris)
                else:
                    tri_ext([v_off + idx_v for idx_v in l_tris])

                if v_off == 0:
                    edg_ext(l_edges)
                else:
                    edg_ext([v_off + idx_e for idx_e in l_edges])

                ntri = len(l_tris) // 3
                nedge = len(l_edges) // 2
                g_vcount += nv
                g_tcount += ntri
                g_ecount += nedge

            if bminx < ov_min[0]: ov_min[0] = bminx
            if bminy < ov_min[1]: ov_min[1] = bminy
            if bminz < ov_min[2]: ov_min[2] = bminz
            if bmaxx > ov_max[0]: ov_max[0] = bmaxx
            if bmaxy > ov_max[1]: ov_max[1] = bmaxy
            if bmaxz > ov_max[2]: ov_max[2] = bmaxz

            if not sup:
                if bminx < act_min[0]: act_min[0] = bminx
                if bminy < act_min[1]: act_min[1] = bminy
                if bminz < act_min[2]: act_min[2] = bminz
                if bmaxx > act_max[0]: act_max[0] = bmaxx
                if bmaxy > act_max[1]: act_max[1] = bmaxy
                if bmaxz > act_max[2]: act_max[2] = bmaxz

            bname = u""
            try:
                bname = unicode(b.Name or u"")
            except Exception:
                bname = u""
            dims = sorted([
                round(bmaxx - bminx, 2),
                round(bmaxy - bminy, 2),
                round(bmaxz - bminz, 2),
            ])
            bodies_meta.append({
                "index": idx,
                "name": bname,
                "suppressed": sup,
                "visible": vis,
                "color": _body_color_rgb(b),
                "bbox": {
                    "min": [round(bminx, 2), round(bminy, 2), round(bminz, 2)],
                    "max": [round(bmaxx, 2), round(bmaxy, 2), round(bmaxz, 2)],
                },
                "dims": dims,
                "tri_start": t_start,
                "tri_count": ntri,
                "edge_start": e_start,
                "edge_count": nedge,
            })

        use_min = act_min if act_min[0] < 1e20 else (ov_min if ov_min[0] < 1e20 else [0.0, 0.0, 0.0])
        use_max = act_max if act_max[0] > -1e20 else (ov_max if ov_max[0] > -1e20 else [1.0, 1.0, 1.0])
        elapsed = round(time.time() - t0, 2)

        header_obj = {
            "ok": True,
            "version": 1,
            "doc": doc_path,
            "quality": quality,
            "include_suppressed": include_sup,
            "body_count": len(bodies_meta),
            "active_count": active_cnt,
            "suppressed_count": sup_cnt,
            "vertex_count": g_vcount,
            "tri_count": g_tcount,
            "edge_count": g_ecount,
            "overall_bbox": {
                "min": [round(use_min[0], 2), round(use_min[1], 2), round(use_min[2], 2)],
                "max": [round(use_max[0], 2), round(use_max[1], 2), round(use_max[2], 2)],
            },
            "seconds": elapsed,
            "bodies": bodies_meta,
        }

        hdr_str = _json_dumps_safe(header_obj)
        hdr_bytes = hdr_str.encode("utf-8")
        # Pad header to 4-byte alignment so TypedArray views are zero-copy aligned
        pad = (4 - (len(hdr_bytes) % 4)) % 4
        if pad:
            hdr_str = hdr_str + (u" " * pad)
            hdr_bytes = hdr_bytes + (" " * pad)

        if cs_buf is not None:
            import System.Text
            net_hdr = System.Text.Encoding.UTF8.GetBytes(hdr_str)
            cs_buf.WriteBinary(bin_path, net_hdr)
        else:
            f = open(bin_path, "wb")
            try:
                f.write(struct.pack("<I", len(hdr_bytes)))
                f.write(hdr_bytes)
                f.write(_arr_to_bytes(pos_arr))
                f.write(_arr_to_bytes(nrm_arr))
                f.write(_arr_to_bytes(tri_arr))
                f.write(_arr_to_bytes(edge_arr))
            finally:
                f.close()

        _write_json(res_path, {
            "ok": True,
            "doc": doc_path,
            "quality": quality,
            "accel": "csharp_jit" if cs_buf is not None else "ironpython",
            "body_count": len(bodies_meta),
            "vertex_count": g_vcount,
            "tri_count": g_tcount,
            "edge_count": g_ecount,
            "bytes": os.path.getsize(bin_path),
            "seconds": elapsed,
        })
    except Exception:
        _write_json(res_path, {
            "ok": False,
            "error": traceback.format_exc(),
            "seconds": round(time.time() - t0, 2),
        })


main()
