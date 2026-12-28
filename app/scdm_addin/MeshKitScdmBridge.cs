using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using SpaceClaim.Api.V22;
using SpaceClaim.Api.V22.Extensibility;
using SpaceClaim.Api.V22.Geometry;
using SpaceClaim.Api.V22.Modeler;
using SpaceClaim.Api.V22.Scripting.Helpers;
using SpaceClaim.Api.V22.Scripting.Selection;

namespace MeshKit
{
    public class ScdmBridgeAddIn : AddIn, IExtensibility
    {
        private const string Version = "2026-12-28.1";
        private string _lastSigCheckKey = "";
        private string _cachedLiveSig = "";
        private const double MM = 1000.0;
        private int _myPid;
        private Timer _timer;
        private bool _busy;
        private DateTime _lastHb = DateTime.MinValue;
        private string _tempDir;
        private string _cmdPath;
        private string _resPath;
        private string _statePath;
        private string _pidStatePath;
        private string _logPath;

        public bool Connect()
        {
            try
            {
                _myPid = Process.GetCurrentProcess().Id;
                _tempDir = Environment.GetEnvironmentVariable("TEMP")
                    ?? Environment.GetEnvironmentVariable("TMP")
                    ?? @"C:\Temp";
                _cmdPath = Path.Combine(_tempDir, "meshkit_scdm_live_cmd.json");
                _resPath = Path.Combine(_tempDir, "meshkit_scdm_live_res.json");
                _statePath = Path.Combine(_tempDir, "meshkit_scdm_live_state.json");
                _pidStatePath = Path.Combine(_tempDir, "meshkit_scdm_live_state_" + _myPid + ".json");
                _logPath = Path.Combine(_tempDir, "meshkit_scdm_live.log");

                Log("AddIn Connect pid=" + _myPid);
                ExecuteWindowsFormsCode(delegate
                {
                    _timer = new Timer();
                    _timer.Interval = 350;
                    _timer.Tick += OnTick;
                    _timer.Start();
                    WriteState("addin online");
                    Log("AddIn WinForms Timer started");
                });
                return true;
            }
            catch (Exception ex)
            {
                Log("Connect error: " + ex.Message);
                return false;
            }
        }

        public void Disconnect()
        {
            try
            {
                if (_timer != null)
                {
                    _timer.Stop();
                    _timer.Dispose();
                    _timer = null;
                }
                Log("AddIn Disconnect");
            }
            catch { }
        }

        private void Log(string msg)
        {
            try
            {
                File.AppendAllText(
                    _logPath,
                    DateTime.Now.ToString("HH:mm:ss") + " [AddIn] " + msg + "\r\n",
                    Encoding.UTF8);
            }
            catch { }
        }

        private void WriteJsonAtomic(string path, object obj)
        {
            try
            {
                var js = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };
                string text = js.Serialize(obj);
                string tmp = path + ".tmp";
                File.WriteAllText(tmp, text, new UTF8Encoding(false));
                if (File.Exists(path)) File.Delete(path);
                File.Move(tmp, path);
            }
            catch { }
        }

        private string ComputeLiveSignature(Window w, out bool isModified, out int undoCount)
        {
            isModified = false;
            undoCount = 0;
            try
            {
                if (w == null || w.Document == null) return "";
                try { isModified = w.Document.IsModified; } catch { }
                string topUndo = "";
                try
                {
                    var usteps = SpaceClaim.Api.V22.Application.UndoSteps;
                    if (usteps != null)
                    {
                        undoCount = usteps.Count;
                        if (undoCount > 0 && usteps[0] != null)
                            topUndo = Convert.ToString(usteps[0]) ?? "";
                    }
                }
                catch { }

                // 文档未处于修改态且撤销栈为空：返回空指纹，确保跨 SpaceClaim/电脑重启直接命中磁盘持久缓存
                if (!isModified && undoCount == 0)
                {
                    _lastSigCheckKey = "clean";
                    _cachedLiveSig = "";
                    return "";
                }

                string docPath = "";
                try { docPath = w.Document.Path ?? ""; } catch { }
                string checkKey = docPath + "|" + (isModified ? "1" : "0") + "|" + undoCount + "|" + topUndo;
                if (checkKey == _lastSigCheckKey && !string.IsNullOrEmpty(_cachedLiveSig))
                    return _cachedLiveSig;

                // 仅在撤销栈/修改状态发生变化时做一次轻量化体数+有效体数+总面数统计（<5ms）
                int totalBodies = 0, activeBodies = 0, totalFaces = 0;
                try
                {
                    if (w.Document.MainPart != null)
                    {
                        var bodies = CollectBodies(w.Document.MainPart);
                        totalBodies = bodies.Count;
                        foreach (var b in bodies)
                        {
                            try
                            {
                                bool sup = false;
                                try { sup = b.IsSuppressed; } catch { }
                                if (!sup)
                                {
                                    activeBodies++;
                                    if (b.Faces != null) totalFaces += b.Faces.Count;
                                }
                            }
                            catch { }
                        }
                    }
                }
                catch { }

                _lastSigCheckKey = checkKey;
                _cachedLiveSig = "m:" + (isModified ? "1" : "0") + "|u:" + undoCount + ":" + topUndo
                    + "|b:" + totalBodies + ":" + activeBodies + ":" + totalFaces;
                return _cachedLiveSig;
            }
            catch { return ""; }
        }

        private void WriteState(string msg)
        {
            string docPath = "";
            bool isMod = false;
            int undoCnt = 0;
            string liveSig = "";
            try
            {
                var w = Window.ActiveWindow;
                if (w != null && w.Document != null)
                {
                    docPath = w.Document.Path ?? "";
                    liveSig = ComputeLiveSignature(w, out isMod, out undoCnt);
                }
            }
            catch { }
            var stateObj = new Dictionary<string, object>
            {
                { "ok", true },
                { "pid", _myPid },
                { "version", Version },
                { "mode", "addin" },
                { "doc", docPath },
                { "is_modified", isMod },
                { "undo_count", undoCnt },
                { "live_sig", liveSig },
                { "msg", msg },
                { "ts", DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") }
            };
            WriteJsonAtomic(_pidStatePath, stateObj);
            WriteJsonAtomic(_statePath, stateObj);
        }

        private void OnTick(object sender, EventArgs e)
        {
            if (_busy) return;
            try
            {
                var now = DateTime.Now;
                if ((now - _lastHb).TotalSeconds >= 2.0)
                {
                    _lastHb = now;
                    WriteState("online");
                }
                if (!File.Exists(_cmdPath)) return;

                string raw = "";
                try { raw = File.ReadAllText(_cmdPath, Encoding.UTF8); } catch { return; }
                if (string.IsNullOrWhiteSpace(raw)) return;

                var js = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };
                Dictionary<string, object> cmd = null;
                try { cmd = js.Deserialize<Dictionary<string, object>>(raw); } catch { return; }
                if (cmd == null) return;

                // Multi-window PID routing: if target_pid is specified and doesn't match us, leave file for target window!
                if (cmd.ContainsKey("target_pid") && cmd["target_pid"] != null)
                {
                    int tpid = 0;
                    try { tpid = Convert.ToInt32(cmd["target_pid"]); } catch { }
                    if (tpid > 0 && tpid != _myPid) return;
                }

                try { File.Delete(_cmdPath); } catch { return; }

                _busy = true;
                string op = cmd.ContainsKey("op") ? Convert.ToString(cmd["op"]) : "";
                string seq = cmd.ContainsKey("seq") ? Convert.ToString(cmd["seq"]) : "";
                var payload = cmd.ContainsKey("payload")
                    ? cmd["payload"] as Dictionary<string, object>
                    : null;

                Dictionary<string, object> res;
                try
                {
                    if (op == "ping")
                        res = OpPing();
                    else if (op == "highlight")
                        res = OpHighlight(payload);
                    else if (op == "suppress")
                        res = OpSuppress(payload, true);
                    else if (op == "unsuppress")
                        res = OpSuppress(payload, false);
                    else if (op == "get_selection")
                        res = OpGetSelection();
                    else if (op == "suppress_selection")
                        res = OpSuppressSelection(payload, true);
                    else if (op == "save")
                        res = OpSave();
                    else if (op == "run_script")
                        res = OpRunScript(payload);
                    else if (op == "reopen")
                        res = OpReopen(payload);
                    else
                        res = new Dictionary<string, object> { { "ok", false }, { "error", "unknown op: " + op } };
                }
                catch (Exception ex)
                {
                    res = new Dictionary<string, object> { { "ok", false }, { "error", ex.ToString() } };
                }
                res["seq"] = seq;
                res["op"] = op;
                res["ts"] = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss");
                WriteJsonAtomic(_resPath, res);
            }
            catch (Exception ex)
            {
                Log("OnTick error: " + ex.Message);
            }
            finally
            {
                _busy = false;
            }
        }

        private List<IDesignBody> CollectBodies(IPart root)
        {
            var outList = new List<IDesignBody>();
            WalkPart(root, 0, outList);
            return outList;
        }

        private void WalkPart(IPart p, int depth, List<IDesignBody> outList)
        {
            if (p == null || depth > 8) return;
            try
            {
                if (p.Bodies != null)
                {
                    foreach (var b in p.Bodies)
                        if (b != null) outList.Add(b);
                }
            }
            catch { }
            try
            {
                if (p.Components != null)
                {
                    foreach (var c in p.Components)
                    {
                        if (c != null && c.Content != null)
                            WalkPart(c.Content, depth + 1, outList);
                    }
                }
            }
            catch { }
        }

        private Box ExactWorldBox(IDesignBody b)
        {
            try
            {
                var mb = b.Master ?? b;
                var trM = b.TransformToMaster;
                if (trM != Matrix.Identity)
                {
                    var trW = trM.Inverse;
                    bool isAxis = true;
                    Direction[] dirs = new Direction[] { Direction.DirX, Direction.DirY, Direction.DirZ };
                    foreach (var d0 in dirs)
                    {
                        var dv = trW * d0;
                        double mx = Math.Max(Math.Abs(dv.X), Math.Max(Math.Abs(dv.Y), Math.Abs(dv.Z)));
                        if (mx < 0.9999) { isAxis = false; break; }
                    }
                    if (!isAxis)
                    {
                        var bodyShape = mb.Shape as Body;
                        if (bodyShape != null)
                        {
                            var shp = bodyShape.Copy();
                            shp.Transform(trW);
                            return shp.GetBoundingBox(Matrix.Identity);
                        }
                    }
                    return mb.Shape.GetBoundingBox(trW);
                }
            }
            catch { }
            return b.Shape.GetBoundingBox(Matrix.Identity);
        }

        private double[] BodySortedDimsMm(IDesignBody b)
        {
            var box = ExactWorldBox(b);
            double minX = double.MaxValue, minY = double.MaxValue, minZ = double.MaxValue;
            double maxX = double.MinValue, maxY = double.MinValue, maxZ = double.MinValue;
            foreach (var pt in box.Corners)
            {
                if (pt.X < minX) minX = pt.X;
                if (pt.Y < minY) minY = pt.Y;
                if (pt.Z < minZ) minZ = pt.Z;
                if (pt.X > maxX) maxX = pt.X;
                if (pt.Y > maxY) maxY = pt.Y;
                if (pt.Z > maxZ) maxZ = pt.Z;
            }
            double[] dims = new double[] { (maxX - minX) * MM, (maxY - minY) * MM, (maxZ - minZ) * MM };
            Array.Sort(dims);
            return dims;
        }

        private List<double[]> ParseDimsList(Dictionary<string, object> payload)
        {
            var targets = new List<double[]>();
            if (payload == null || !payload.ContainsKey("dims_list")) return targets;
            var rawList = payload["dims_list"] as IEnumerable;
            if (rawList == null) return targets;
            foreach (var item in rawList)
            {
                var arr = item as IEnumerable;
                if (arr == null) continue;
                var vals = new List<double>();
                foreach (var v in arr)
                    vals.Add(Convert.ToDouble(v));
                if (vals.Count == 3)
                {
                    double[] d = vals.ToArray();
                    Array.Sort(d);
                    targets.Add(d);
                }
            }
            return targets;
        }

        private bool MatchAny(double[] dims, List<double[]> targets, double tol)
        {
            foreach (var t in targets)
            {
                if (Math.Abs(dims[0] - t[0]) <= tol &&
                    Math.Abs(dims[1] - t[1]) <= tol &&
                    Math.Abs(dims[2] - t[2]) <= tol)
                    return true;
            }
            return false;
        }

        private Dictionary<string, object> OpPing()
        {
            var w = Window.ActiveWindow;
            int total = 0;
            if (w != null && w.Document != null && w.Document.MainPart != null)
                total = CollectBodies(w.Document.MainPart).Count;
            return new Dictionary<string, object>
            {
                { "ok", true }, { "version", Version },
                { "pid", Process.GetCurrentProcess().Id }, { "body_count", total }
            };
        }

        private Dictionary<string, object> OpHighlight(Dictionary<string, object> payload)
        {
            var w = Window.ActiveWindow;
            if (w == null || w.Document == null || w.Document.MainPart == null)
                return new Dictionary<string, object> { { "ok", false }, { "error", "no active document" } };

            string mode = (payload != null && payload.ContainsKey("mode"))
                ? Convert.ToString(payload["mode"]) : "";
            double tol = (payload != null && payload.ContainsKey("tol_mm"))
                ? Convert.ToDouble(payload["tol_mm"]) : 0.6;

            if (mode == "clear")
            {
                w.ActiveContext.Selection = new List<IDocObject>();
                return new Dictionary<string, object> { { "ok", true }, { "mode", "clear" }, { "matched", 0 } };
            }

            var targets = ParseDimsList(payload);
            var targetBoxes = new List<double[]>();
            if (payload != null && payload.ContainsKey("bboxes"))
            {
                var rawBoxes = payload["bboxes"] as IEnumerable;
                if (rawBoxes != null)
                {
                    foreach (var item in rawBoxes)
                    {
                        var arr = item as IEnumerable;
                        if (arr == null) continue;
                        var vals = new List<double>();
                        foreach (var v in arr) vals.Add(Convert.ToDouble(v));
                        if (vals.Count == 6) targetBoxes.Add(vals.ToArray());
                    }
                }
            }
            var bodies = CollectBodies(w.Document.MainPart);
            var matched = new List<IDocObject>();
            foreach (var b in bodies)
            {
                try
                {
                    if (b.IsSuppressed) continue;
                    bool hit = false;
                    if (targetBoxes.Count > 0)
                    {
                        var box = ExactWorldBox(b);
                        double minX = box.MinCorner.X * MM, minY = box.MinCorner.Y * MM, minZ = box.MinCorner.Z * MM;
                        double maxX = box.MaxCorner.X * MM, maxY = box.MaxCorner.Y * MM, maxZ = box.MaxCorner.Z * MM;
                        foreach (var tb in targetBoxes)
                        {
                            if (Math.Abs(minX - tb[0]) <= 3.0 && Math.Abs(minY - tb[1]) <= 3.0 && Math.Abs(minZ - tb[2]) <= 3.0 &&
                                Math.Abs(maxX - tb[3]) <= 3.0 && Math.Abs(maxY - tb[4]) <= 3.0 && Math.Abs(maxZ - tb[5]) <= 3.0)
                            {
                                hit = true;
                                break;
                            }
                        }
                    }
                    else if (targets.Count > 0 && MatchAny(BodySortedDimsMm(b), targets, tol))
                    {
                        hit = true;
                    }
                    if (hit) matched.Add(b);
                }
                catch { }
            }
            w.ActiveContext.Selection = new List<IDocObject>();
            w.ActiveContext.Selection = matched;
            Log("highlight matched=" + matched.Count + "/" + bodies.Count);
            return new Dictionary<string, object>
            {
                { "ok", true }, { "matched", matched.Count }, { "total", bodies.Count }
            };
        }

        private Dictionary<string, object> OpSuppress(Dictionary<string, object> payload, bool suppressVal)
        {
            var w = Window.ActiveWindow;
            if (w == null || w.Document == null || w.Document.MainPart == null)
                return new Dictionary<string, object> { { "ok", false }, { "error", "no active document" } };

            double tol = (payload != null && payload.ContainsKey("tol_mm"))
                ? Convert.ToDouble(payload["tol_mm"]) : 0.6;
            bool hide = (payload == null || !payload.ContainsKey("hide")) || Convert.ToBoolean(payload["hide"]);

            var targets = ParseDimsList(payload);
            var targetBoxes = new List<double[]>();
            if (payload != null && payload.ContainsKey("bboxes"))
            {
                var rawBoxes = payload["bboxes"] as IEnumerable;
                if (rawBoxes != null)
                {
                    foreach (var item in rawBoxes)
                    {
                        var arr = item as IEnumerable;
                        if (arr == null) continue;
                        var vals = new List<double>();
                        foreach (var v in arr) vals.Add(Convert.ToDouble(v));
                        if (vals.Count == 6) targetBoxes.Add(vals.ToArray());
                    }
                }
            }
            var bodies = CollectBodies(w.Document.MainPart);
            var matched = new List<IDesignBody>();
            foreach (var b in bodies)
            {
                try
                {
                    bool hit = false;
                    if (targetBoxes.Count > 0)
                    {
                        var box = ExactWorldBox(b);
                        double minX = box.MinCorner.X * MM, minY = box.MinCorner.Y * MM, minZ = box.MinCorner.Z * MM;
                        double maxX = box.MaxCorner.X * MM, maxY = box.MaxCorner.Y * MM, maxZ = box.MaxCorner.Z * MM;
                        foreach (var tb in targetBoxes)
                        {
                            if (Math.Abs(minX - tb[0]) <= 3.0 && Math.Abs(minY - tb[1]) <= 3.0 && Math.Abs(minZ - tb[2]) <= 3.0 &&
                                Math.Abs(maxX - tb[3]) <= 3.0 && Math.Abs(maxY - tb[4]) <= 3.0 && Math.Abs(maxZ - tb[5]) <= 3.0)
                            {
                                hit = true;
                                break;
                            }
                        }
                    }
                    else if (targets.Count > 0 && MatchAny(BodySortedDimsMm(b), targets, tol))
                    {
                        hit = true;
                    }
                    if (hit) matched.Add(b);
                }
                catch { }
            }

            int changed = 0;
            try
            {
                if (matched.Count > 0)
                    ViewHelper.SetSuppressForPhysics(BodySelection.Create(matched), suppressVal);
            }
            catch (Exception ex) { Log("SetSuppressForPhysics err: " + ex.Message); }
            WriteBlock.ExecuteTask(suppressVal ? "MeshKit Suppress" : "MeshKit Unsuppress", delegate
            {
                foreach (var b in matched)
                {
                    try
                    {
                        b.Master.IsSuppressed = suppressVal;
                        if (hide) b.SetVisibility(null, !suppressVal);
                        changed++;
                    }
                    catch { }
                }
            });
            Log("suppress=" + suppressVal + " changed=" + changed + "/" + matched.Count);
            return new Dictionary<string, object>
            {
                { "ok", true }, { "matched", matched.Count },
                { "changed", changed }, { "total", bodies.Count }
            };
        }

        private Dictionary<string, object> OpGetSelection()
        {
            var w = Window.ActiveWindow;
            if (w == null || w.ActiveContext == null)
                return new Dictionary<string, object> { { "ok", false }, { "error", "no active window" } };

            var items = new List<Dictionary<string, object>>();
            var sel = w.ActiveContext.Selection;
            if (sel != null)
            {
                foreach (var obj in sel)
                {
                    var db = obj as IDesignBody;
                    if (db == null)
                    {
                        var df = obj as IDesignFace;
                        if (df != null) db = df.Parent;
                    }
                    if (db == null) continue;
                    try
                    {
                        var box = ExactWorldBox(db);
                        double minX = double.MaxValue, minY = double.MaxValue, minZ = double.MaxValue;
                        double maxX = double.MinValue, maxY = double.MinValue, maxZ = double.MinValue;
                        foreach (var pt in box.Corners)
                        {
                            if (pt.X < minX) minX = pt.X; if (pt.Y < minY) minY = pt.Y; if (pt.Z < minZ) minZ = pt.Z;
                            if (pt.X > maxX) maxX = pt.X; if (pt.Y > maxY) maxY = pt.Y; if (pt.Z > maxZ) maxZ = pt.Z;
                        }
                        double[] dims = new double[] {
                            Math.Round((maxX - minX) * MM, 1),
                            Math.Round((maxY - minY) * MM, 1),
                            Math.Round((maxZ - minZ) * MM, 1)
                        };
                        Array.Sort(dims);
                        double[] center = new double[] {
                            Math.Round((minX + maxX) * 0.5 * MM, 1),
                            Math.Round((minY + maxY) * 0.5 * MM, 1),
                            Math.Round((minZ + maxZ) * 0.5 * MM, 1)
                        };
                        double vol = 0.0;
                        try { vol = Math.Round(db.Shape.Volume * 1e9, 1); } catch { }
                        int fc = 0;
                        try { fc = db.Faces.Count; } catch { }
                        items.Add(new Dictionary<string, object>
                        {
                            { "name", db.Name ?? "" },
                            { "dims", dims },
                            { "center", center },
                            { "volume_mm3", vol },
                            { "face_count", fc },
                            { "suppressed", db.IsSuppressed }
                        });
                    }
                    catch { }
                }
            }
            Log("get_selection count=" + items.Count);
            return new Dictionary<string, object>
            {
                { "ok", true }, { "count", items.Count }, { "items", items }
            };
        }

        private Dictionary<string, object> OpSuppressSelection(Dictionary<string, object> payload, bool suppressVal)
        {
            var w = Window.ActiveWindow;
            if (w == null || w.ActiveContext == null)
                return new Dictionary<string, object> { { "ok", false }, { "error", "no active window" } };
            bool hide = (payload == null || !payload.ContainsKey("hide")) || Convert.ToBoolean(payload["hide"]);
            var targets = new List<IDesignBody>();
            var sel = w.ActiveContext.Selection;
            if (sel != null)
            {
                foreach (var obj in sel)
                {
                    var db = obj as IDesignBody;
                    if (db == null)
                    {
                        var df = obj as IDesignFace;
                        if (df != null) db = df.Parent;
                    }
                    if (db != null && !targets.Contains(db)) targets.Add(db);
                }
            }
            int changed = 0;
            try
            {
                if (targets.Count > 0)
                    ViewHelper.SetSuppressForPhysics(BodySelection.Create(targets), suppressVal);
            }
            catch (Exception ex) { Log("SetSuppressForPhysics sel err: " + ex.Message); }
            WriteBlock.ExecuteTask("MeshKit Suppress Selection", delegate
            {
                foreach (var b in targets)
                {
                    try
                    {
                        b.Master.IsSuppressed = suppressVal;
                        if (hide) b.SetVisibility(null, !suppressVal);
                        changed++;
                    }
                    catch { }
                }
            });
            w.ActiveContext.Selection = new List<IDocObject>();
            Log("suppress_selection changed=" + changed);
            return new Dictionary<string, object> { { "ok", true }, { "changed", changed } };
        }

        private Dictionary<string, object> OpSave()
        {
            var w = Window.ActiveWindow;
            if (w == null || w.Document == null)
                return new Dictionary<string, object> { { "ok", false }, { "error", "no active document" } };
            WriteBlock.ExecuteTask("MeshKit Save", delegate { w.Document.Save(); });
            Log("document saved");
            return new Dictionary<string, object> { { "ok", true }, { "saved", true } };
        }

        private Dictionary<string, object> OpRunScript(Dictionary<string, object> payload)
        {
            var w = Window.ActiveWindow;
            if (w == null || w.Document == null)
                return new Dictionary<string, object> { { "ok", false }, { "error", "no active document" } };
            string scriptPath = (payload != null && payload.ContainsKey("script"))
                ? Convert.ToString(payload["script"]) : "";
            if (string.IsNullOrWhiteSpace(scriptPath) || !File.Exists(scriptPath))
                return new Dictionary<string, object> { { "ok", false }, { "error", "script not found: " + scriptPath } };
            Log("run_script start: " + scriptPath);
            bool ok = SpaceClaim.Api.V22.Application.RunScript(scriptPath);
            Log("run_script done ok=" + ok);
            return new Dictionary<string, object>
            {
                { "ok", ok },
                { "script", scriptPath },
                { "doc", w.Document.Path ?? "" }
            };
        }

        private Dictionary<string, object> OpReopen(Dictionary<string, object> payload)
        {
            string path = (payload != null && payload.ContainsKey("path"))
                ? Convert.ToString(payload["path"]) : "";
            var w = Window.ActiveWindow;
            if (string.IsNullOrWhiteSpace(path) && w != null && w.Document != null)
                path = w.Document.Path ?? "";
            if (string.IsNullOrWhiteSpace(path) || !File.Exists(path))
                return new Dictionary<string, object> { { "ok", false }, { "error", "file not found: " + path } };
            string backupSrc = (payload != null && payload.ContainsKey("copy_from"))
                ? Convert.ToString(payload["copy_from"]) : "";
            Log("reopen path=" + path + " copy_from=" + backupSrc);
            if (w != null)
            {
                try { w.Close(); } catch { }
            }
            if (!string.IsNullOrWhiteSpace(backupSrc) && File.Exists(backupSrc))
            {
                File.Copy(backupSrc, path, true);
            }
            Document.Open(path, null);
            var w2 = Window.ActiveWindow;
            return new Dictionary<string, object>
            {
                { "ok", true },
                { "reopened", true },
                { "doc", (w2 != null && w2.Document != null) ? (w2.Document.Path ?? path) : path }
            };
        }
    }
}
