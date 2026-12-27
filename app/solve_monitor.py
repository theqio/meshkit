# -*- coding: utf-8 -*-
"""
solve_monitor.py —— MeshKit 第 5 步：多实例安全识别 & 求解日志实时解析引擎

职责（纯磁盘只读，绝不阻塞 Mechanical UI）：
1. 识别当前全部 AnsysWBU / AnsysFWW / ANSYS 进程，结合 bridge 心跳注册表给出精确 PID + WorkingDir + 工程名 + 是否求解中
2. 自动锁定 _ProjectScratch/Scr*/solve.out（求解中）或 <WorkingDir>/solve.out（求解结束）
3. 实时解析 solve.out 收敛曲线、file0.stat 矩阵分解进度、file0.err 报错与 file.cnd 接触力/穿透/阻尼诊断
"""
import glob
import json
import math
import os
import re
import subprocess
import time

# 缓存每个 PID 的接触 OID -> 名称/类型映射（由 solve_audit 刷新，供 file.cnd 显示中文接触名）
_CONTACT_NAME_CACHE = {}  # pid -> {str(oid): {name, group, type}}
_WDIR_CACHE = {}          # pid -> working_dir


def update_pid_cache(pid, working_dir=None, contact_name_map=None):
    try:
        pid = int(pid)
    except Exception:
        return
    if working_dir:
        _WDIR_CACHE[pid] = str(working_dir)
    if isinstance(contact_name_map, dict) and contact_name_map:
        _CONTACT_NAME_CACHE[pid] = dict(contact_name_map)


def get_cached_contact_map(pid):
    try:
        return _CONTACT_NAME_CACHE.get(int(pid)) or {}
    except Exception:
        return {}


def _run_ps_json(ps_cmd, timeout=12):
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True, timeout=timeout,
            creationflags=0x08000000, startupinfo=si,
        )
        txt = (r.stdout or b"").decode("utf-8", "replace").strip()
        if not txt:
            return None
        return json.loads(txt)
    except Exception:
        return None


def _project_name_from_wdir(wdir):
    if not wdir:
        return ""
    parts = str(wdir).replace("/", "\\").split("\\")
    for p in parts:
        if p.endswith("_files"):
            return p[:-6]
    return ""


def _infer_wdir_from_fww(title, cmdline):
    """当 Mechanical 正在求解无法响应心跳时，从父进程 AnsysFWW 窗口标题 + 命令行路径推断真实 WorkingDir"""
    proj_dir = None
    if cmdline:
        m = re.search(r'([A-Za-z]:[^"]*?\.wbpj)', cmdline, re.I)
        if m:
            wbpj = m.group(1).strip().strip('"')
            proj_dir = os.path.dirname(wbpj)
            fallback_name = os.path.splitext(os.path.basename(wbpj))[0]
        else:
            fallback_name = ""
    else:
        fallback_name = ""

    # 优先使用主窗口标题（兼容英文 " - Workbench" 与中文 " - ANSYS Workbench" / " - 工作台"）
    t_name = ""
    if title:
        t = title.strip()
        for suf in (" - ANSYS Workbench", " - Workbench", " - 工作台"):
            if t.endswith(suf):
                t_name = t[:-len(suf)].strip()
                break
            elif suf in t:
                t_name = t.split(suf, 1)[0].strip()
                break

    proj_name = t_name or fallback_name
    if proj_dir and proj_name:
        cand = os.path.join(proj_dir, proj_name + "_files", "dp0", "SYS", "MECH")
        if os.path.isdir(cand):
            return proj_name, cand + "\\"
        # 若有多个系统目录（SYS-1 等），取最新修改的 MECH 目录
        files_dir = os.path.join(proj_dir, proj_name + "_files")
        if os.path.isdir(files_dir):
            mechs = glob.glob(os.path.join(files_dir, "dp0", "*", "MECH"))
            if mechs:
                mechs.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                return proj_name, mechs[0] + "\\"
    return proj_name, ""


def _files_root_from_wdir(wdir):
    if not wdir:
        return ""
    cur = os.path.normpath(str(wdir))
    for _ in range(6):
        if os.path.basename(cur).endswith("_files"):
            return cur
        par = os.path.dirname(cur)
        if not par or par == cur:
            break
        cur = par
    return ""


def _read_agent_regs(ipc_dir):
    regs = {}
    adir = os.path.join(ipc_dir, "agents")
    if not os.path.isdir(adir):
        return regs
    now = time.time()
    for fn in os.listdir(adir):
        if not fn.endswith(".json"):
            continue
        p = os.path.join(adir, fn)
        try:
            mt = os.path.getmtime(p)
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                d = json.load(f)
            pid = int(d.get("pid") or fn[:-5])
            d["_mtime"] = mt
            d["_age_s"] = round(now - mt, 1)
            regs[pid] = d
        except Exception:
            continue
    return regs


def list_solve_instances(ipc_dir):
    """列出当前存活的全部 AnsysWBU 实例 + ANSYS 求解器进程状态（严格按 PID 区分）"""
    ps = (
        "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
        "$wbus=@(Get-CimInstance Win32_Process -Filter \"Name='AnsysWBU.exe'\" -ErrorAction SilentlyContinue | ForEach-Object {"
        "  $p=$_; $par=Get-CimInstance Win32_Process -Filter \"ProcessId=$($p.ParentProcessId)\" -ErrorAction SilentlyContinue;"
        "  $fp=Get-Process -Id $p.ParentProcessId -ErrorAction SilentlyContinue;"
        "  $wp=Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue;"
        "  @{pid=[int]$p.ProcessId; ram_gb=[math]::Round(([double]$p.WorkingSetSize)/1GB,2);"
        "    win_title=if($wp){[string]$wp.MainWindowTitle}else{''};"
        "    parent_pid=[int]$p.ParentProcessId;"
        "    parent_title=if($fp){[string]$fp.MainWindowTitle}else{''};"
        "    parent_cmd=if($par){[string]$par.CommandLine}else{''}}"
        "});"
        "$sols=@(Get-CimInstance Win32_Process -Filter \"Name='ANSYS.exe'\" -ErrorAction SilentlyContinue | ForEach-Object {"
        "  @{pid=[int]$_.ProcessId; ram_gb=[math]::Round(([double]$_.WorkingSetSize)/1GB,2); cmd=[string]$_.CommandLine}"
        "});"
        "@{wbus=$wbus; solvers=$sols} | ConvertTo-Json -Depth 4 -Compress"
    )
    info = _run_ps_json(ps, timeout=12) or {}
    wbus = info.get("wbus") or []
    if isinstance(wbus, dict):
        wbus = [wbus]
    solvers = info.get("solvers") or []
    if isinstance(solvers, dict):
        solvers = [solvers]

    regs = _read_agent_regs(ipc_dir)
    solver_ram = round(sum(float(s.get("ram_gb") or 0.0) for s in solvers), 2)
    solver_cmds = " ".join(str(s.get("cmd") or "") for s in solvers).lower()
    any_solver_alive = len(solvers) > 0

    instances = []
    for w in wbus:
        pid = int(w.get("pid") or 0)
        if not pid:
            continue
        reg = regs.get(pid) or {}
        connected = bool(reg and (reg.get("_age_s", 999) < 25.0))
        wdir = reg.get("working_dir") or _WDIR_CACHE.get(pid) or ""
        proj_inf, wdir_inf = _infer_wdir_from_fww(w.get("parent_title") or "", w.get("parent_cmd") or "")
        if not wdir and wdir_inf:
            wdir = wdir_inf
        proj_name = _project_name_from_wdir(wdir) or reg.get("project") or proj_inf or ("PID %d" % pid)
        if wdir:
            _WDIR_CACHE[pid] = wdir

        # 检查是否正在求解：看工程 _ProjectScratch\Scr* 下是否有最近更新且 ANSYS.exe 存活
        froot = _files_root_from_wdir(wdir)
        is_solving = False
        active_scr = ""
        if any_solver_alive and froot:
            scr_root = os.path.join(froot, "_ProjectScratch")
            if os.path.isdir(scr_root):
                cands = glob.glob(os.path.join(scr_root, "Scr*", "solve.out"))
                if cands:
                    cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                    if time.time() - os.path.getmtime(cands[0]) < 600:
                        is_solving = True
                        active_scr = os.path.dirname(cands[0])
            if not is_solving and froot.lower() in solver_cmds:
                is_solving = True

        sol_state = reg.get("sol_state") or ""
        if is_solving:
            sol_state = "Solving"
        elif not sol_state and wdir and os.path.isfile(os.path.join(wdir, "solve.out")):
            sol_state = "Solved (Log)"

        instances.append({
            "pid": pid,
            "project": proj_name,
            "working_dir": wdir,
            "parent_title": w.get("parent_title") or "",
            "ram_gb": float(w.get("ram_gb") or 0.0),
            "connected": connected,
            "version": reg.get("version") or "",
            "sol_state": sol_state,
            "is_solving": is_solving,
            "active_scratch": active_scr,
        })

    instances.sort(key=lambda x: (not x["connected"], x["is_solving"], x["pid"]))
    return {
        "ok": True,
        "instances": instances,
        "ansys_solver": {
            "count": len(solvers),
            "ram_gb": solver_ram,
            "pids": [int(s.get("pid") or 0) for s in solvers],
        },
        "ts": time.strftime("%H:%M:%S"),
    }


def locate_solve_logs(working_dir, ansys_running=False):
    """自动锁定日志目录：求解中优先 _ProjectScratch/Scr*，结束后无缝切回 <WorkingDir>"""
    res = {
        "source": "none",
        "log_dir": "",
        "solve_out": "",
        "file_stat": "",
        "file_err": "",
        "file_cnd": "",
        "mtime": 0.0,
    }
    if not working_dir:
        return res

    wdir = os.path.normpath(str(working_dir))
    froot = _files_root_from_wdir(wdir)

    # 1. 优先检查 _ProjectScratch/Scr*
    if froot:
        scr_dir = os.path.join(froot, "_ProjectScratch")
        if os.path.isdir(scr_dir):
            cands = glob.glob(os.path.join(scr_dir, "Scr*", "solve.out"))
            if cands:
                cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                latest_scr = os.path.dirname(cands[0])
                scr_mt = os.path.getmtime(cands[0])
                w_out = os.path.join(wdir, "solve.out")
                w_mt = os.path.getmtime(w_out) if os.path.isfile(w_out) else 0.0
                if ansys_running or (scr_mt > w_mt):
                    res["source"] = "scratch"
                    res["log_dir"] = latest_scr
                    res["mtime"] = scr_mt

    # 2. 否则回退到 <WorkingDir>
    if res["source"] == "none" and os.path.isdir(wdir):
        w_out = os.path.join(wdir, "solve.out")
        if os.path.isfile(w_out):
            res["source"] = "working_dir"
            res["log_dir"] = wdir
            res["mtime"] = os.path.getmtime(w_out)

    ld = res["log_dir"]
    res["all_err_files"] = []
    if ld:
        for key, fname in (
            ("solve_out", "solve.out"),
            ("file_stat", "file0.stat"),
            ("file_err", "file0.err"),
            ("file_cnd", "file.cnd"),
        ):
            fp = os.path.join(ld, fname)
            if os.path.isfile(fp):
                res[key] = fp
        if not res["file_err"]:
            fp_alt = os.path.join(ld, "file.err")
            if os.path.isfile(fp_alt):
                res["file_err"] = fp_alt
        # 收集分布式求解器所有分核错误文件（file0.err, file1.err, ..., file.err）
        err_cands = []
        for pat in ("file*.err", "*.err"):
            for fp in glob.glob(os.path.join(ld, pat)):
                if os.path.isfile(fp) and fp not in err_cands:
                    err_cands.append(fp)
        err_cands.sort(key=lambda p: (0 if os.path.basename(p).lower() in ("file0.err", "file.err") else 1, os.path.basename(p).lower()))
        res["all_err_files"] = err_cands[:16]
    return res


_RE_LS = re.compile(r'LOAD STEP NUMBER[\.\s]+(\d+)')
_RE_SUB_COMP = re.compile(r'LOAD STEP\s+(\d+)\s+SUBSTEP\s+(\d+)\s+COMPLETED\.\s+CUM ITER\s*=\s*(\d+)')
_RE_FORCE = re.compile(r'FORCE CONVERGENCE VALUE\s*=\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s+CRITERION\s*=\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)')
_RE_DISP = re.compile(r'DISP CONVERGENCE VALUE\s*=\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s+CRITERION\s*=\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)')
_RE_LS_PARAM = re.compile(r'LINE SEARCH PARAMETER\s*=\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)\s+SCALED MAX DOF INC\s*=\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)')
_RE_EQ_ITER = re.compile(r'EQUIL ITER\s+(\d+)\s+COMPLETED\..*?MAX DOF INC\s*=\s*([+-]?\d*\.?\d+(?:[Ee][+-]?\d+)?)')
_RE_WALL = re.compile(r'Elapsed Time\s*\(sec\)\s*=\s*([0-9.]+)|Elapsed Time spent.*?:\s*([0-9.]+)\s*sec|Total\s+Elapsed\s+Time.*?=\s*([0-9.]+)', re.I)


def parse_solve_out(path, ansys_running=False):
    out = {
        "exists": False,
        "status": "unknown",
        "load_step": 1,
        "substep": 1,
        "equil_iter": 0,
        "cum_iter": 0,
        "iterations": [],
        "alarms": [],
        "errors": [],
        "error_blocks": [],
        "warning_blocks": [],
        "bisections": 0,
        "abrupt_changes": 0,
        "solution_done": False,
        "elapsed_s": None,
        "tail_lines": [],
        "size_kb": 0.0,
    }
    if not path or not os.path.isfile(path):
        return out
    out["exists"] = True
    try:
        out["size_kb"] = round(os.path.getsize(path) / 1024.0, 1)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except Exception as e:
        out["errors"].append("读取 solve.out 失败: %s" % str(e)[:120])
        return out

    lines = txt.splitlines()
    out["tail_lines"] = lines[-35:]

    cur_ls = 1
    cur_sub = 1
    cum_idx = 0
    cur_rec = None
    iters = []
    alarms = []
    err_lines = []
    err_blocks = []
    warn_blocks = []
    bisects = 0
    abrupts = 0
    sol_done = False

    def _new_rec(eq_i):
        return {
            "idx": len(iters) + 1,
            "load_step": cur_ls,
            "substep": cur_sub,
            "equil_iter": eq_i,
            "force_val": None, "force_crit": None, "force_conv": False,
            "disp_val": None, "disp_crit": None, "disp_conv": False,
            "line_search": None, "max_dof": None,
        }

    # 注意 solve.out 打印顺序：
    #   FORCE CONVERGENCE (初始残差)
    #   DISP CONVERGENCE (Iter 1)
    #   EQUIL ITER 1 COMPLETED. MAX DOF INC=...
    #   DISP CONVERGENCE (Iter 2) -> LINE SEARCH -> FORCE CONVERGENCE -> EQUIL ITER 2 COMPLETED...
    #   最后收尾再打印一次 DISP / LINE SEARCH / FORCE CONVERGENCE -> >>> SOLUTION CONVERGED
    pending_f = None
    pending_d = None
    pending_ls = None
    max_eq_in_sub = 0

    for i, ln in enumerate(lines):
        if "LOAD STEP NUMBER" in ln:
            m = _RE_LS.search(ln)
            if m:
                cur_ls = int(m.group(1))
                cur_sub = 1
        elif "FORCE CONVERGENCE VALUE" in ln:
            m = _RE_FORCE.search(ln)
            if m:
                fv, fc = float(m.group(1)), float(m.group(2))
                fconv = ("<<< CONVERGED" in ln)
                if cur_rec is not None and cur_rec["force_val"] is None:
                    cur_rec["force_val"] = fv
                    cur_rec["force_crit"] = fc
                    cur_rec["force_conv"] = fconv
                else:
                    pending_f = (fv, fc, fconv)
        elif "DISP CONVERGENCE VALUE" in ln:
            m = _RE_DISP.search(ln)
            if m:
                dv, dc = float(m.group(1)), float(m.group(2))
                dconv = ("<<< CONVERGED" in ln)
                if cur_rec is not None and cur_rec["disp_val"] is None:
                    cur_rec["disp_val"] = dv
                    cur_rec["disp_crit"] = dc
                    cur_rec["disp_conv"] = dconv
                else:
                    pending_d = (dv, dc, dconv)
        elif "LINE SEARCH PARAMETER" in ln:
            m = _RE_LS_PARAM.search(ln)
            if m:
                lsv = float(m.group(1))
                if cur_rec is not None and cur_rec["line_search"] is None:
                    cur_rec["line_search"] = lsv
                else:
                    pending_ls = lsv
        elif "EQUIL ITER" in ln and "COMPLETED" in ln:
            m = _RE_EQ_ITER.search(ln)
            if m:
                eq_i = int(m.group(1))
                mdof = float(m.group(2))
                rec = _new_rec(eq_i)
                rec["max_dof"] = mdof
                if pending_f is not None:
                    rec["force_val"], rec["force_crit"], rec["force_conv"] = pending_f
                    pending_f = None
                if pending_d is not None:
                    rec["disp_val"], rec["disp_crit"], rec["disp_conv"] = pending_d
                    pending_d = None
                if pending_ls is not None:
                    rec["line_search"] = pending_ls
                    pending_ls = None
                iters.append(rec)
                cur_rec = rec
                cum_idx = len(iters)
                if eq_i > max_eq_in_sub:
                    max_eq_in_sub = eq_i
        elif "SOLUTION CONVERGED AFTER EQUILIBRIUM ITERATION" in ln:
            if pending_f is not None and cur_rec is not None:
                # 记录收敛最终一步
                rec = _new_rec((cur_rec["equil_iter"] or 0) + 1)
                rec["force_val"], rec["force_crit"], rec["force_conv"] = pending_f
                if pending_d is not None:
                    rec["disp_val"], rec["disp_crit"], rec["disp_conv"] = pending_d
                if pending_ls is not None:
                    rec["line_search"] = pending_ls
                rec["max_dof"] = cur_rec["max_dof"]
                iters.append(rec)
                cur_rec = rec
                pending_f = pending_d = pending_ls = None
        elif "COMPLETED." in ln and "CUM ITER" in ln:
            m = _RE_SUB_COMP.search(ln)
            if m:
                cur_ls = int(m.group(1))
                cur_sub = int(m.group(2)) + 1
                cum_idx = int(m.group(3))
                max_eq_in_sub = 0
                cur_rec = None
        elif "SOLUTION IS DONE" in ln or "DISTRIBUTED ANSYS RUN COMPLETED" in ln or "ANSYS RUN COMPLETED" in ln:
            sol_done = True
        elif "*** ERROR ***" in ln:
            blk_lines = [ln.strip()]
            for j in range(i + 1, min(len(lines), i + 10)):
                s = lines[j].strip()
                if not s:
                    if len(blk_lines) >= 2:
                        break
                    continue
                if s.startswith("*** ") or s.startswith("LOAD STEP") or s.startswith("FORCE CONVERGENCE") or s.startswith("DISP CONVERGENCE"):
                    break
                blk_lines.append(s)
            raw_blk = " ".join(blk_lines)
            err_lines.append(raw_blk[:260])
            err_blocks.append({
                "source": "solve.out",
                "level": "error",
                "line_no": i + 1,
                "load_step": cur_ls,
                "substep": cur_sub,
                "equil_iter": (cur_rec["equil_iter"] if cur_rec else max_eq_in_sub),
                "raw": raw_blk[:600],
            })
        elif "*** WARNING ***" in ln:
            blk_lines = [ln.strip()]
            for j in range(i + 1, min(len(lines), i + 8)):
                s = lines[j].strip()
                if not s:
                    if len(blk_lines) >= 2:
                        break
                    continue
                if s.startswith("*** ") or s.startswith("LOAD STEP") or s.startswith("FORCE CONVERGENCE") or s.startswith("DISP CONVERGENCE"):
                    break
                blk_lines.append(s)
            raw_blk = " ".join(blk_lines)
            if len(warn_blocks) < 60:
                warn_blocks.append({
                    "source": "solve.out",
                    "level": "warn",
                    "line_no": i + 1,
                    "load_step": cur_ls,
                    "substep": cur_sub,
                    "equil_iter": (cur_rec["equil_iter"] if cur_rec else max_eq_in_sub),
                    "raw": raw_blk[:500],
                })
        elif ("BISECT" in ln.upper() or "CUTBACK" in ln.upper()) and ("TIME" in ln.upper() or "STEP" in ln.upper() or "REDUCED" in ln.upper()):
            bisects += 1
        elif "status changes abruptly" in ln.lower():
            abrupts += 1

    # 如果末尾有尚未闭合的收敛值（实时求解中刚吐出的）
    if pending_f is not None and (not iters or iters[-1]["force_val"] != pending_f[0]):
        rec = _new_rec((iters[-1]["equil_iter"] + 1) if iters else 1)
        rec["force_val"], rec["force_crit"], rec["force_conv"] = pending_f
        if pending_d is not None:
            rec["disp_val"], rec["disp_crit"], rec["disp_conv"] = pending_d
        if pending_ls is not None:
            rec["line_search"] = pending_ls
        iters.append(rec)

    # 智能报警生成
    if err_lines:
        alarms.append({"level": "error", "code": "error", "msg": "求解器出现 %d 条 *** ERROR *** 致命错误" % len(err_lines)})
    if bisects > 0:
        alarms.append({"level": "warn", "code": "bisect", "msg": "发生 %d 次子步二分/回退（BISECT / CUTBACK）" % bisects})
    if abrupts > 0:
        alarms.append({"level": "warn", "code": "abrupt", "msg": "检测到 %d 次接触状态突变（status changes abruptly），建议排查接触对" % abrupts})

    low_ls = [it for it in iters if it["equil_iter"] >= 2 and it["line_search"] is not None and it["line_search"] < 0.15]
    if low_ls:
        alarms.append({
            "level": "warn", "code": "low_ls",
            "msg": "共 %d 次迭代出现 Line Search < 0.15（最低 %.4f，Iter %d）" % (
                len(low_ls), min(x["line_search"] for x in low_ls), low_ls[-1]["equil_iter"]
            ),
        })
    if iters and iters[-1]["equil_iter"] >= 9 and not sol_done:
        alarms.append({"level": "warn", "code": "high_iter", "msg": "当前子步已迭代 %d 轮（>= 9），请关注下方 file.cnd 接触诊断" % iters[-1]["equil_iter"]})
    if sol_done and not err_lines:
        alarms.append({"level": "ok", "code": "done", "msg": "SOLUTION IS DONE：求解已顺利收敛完成！"})

    if err_lines and not sol_done:
        status = "error"
    elif sol_done:
        status = "converged"
    elif ansys_running:
        status = "running"
    else:
        status = "stopped"

    # 解析耗时
    m_wall = None
    for ln in reversed(lines[-120:]):
        m_w = _RE_WALL.search(ln)
        if m_w:
            m_wall = float(m_w.group(1) or m_w.group(2) or m_w.group(3))
            break

    out.update({
        "status": status,
        "load_step": iters[-1]["load_step"] if iters else cur_ls,
        "substep": iters[-1]["substep"] if iters else cur_sub,
        "equil_iter": iters[-1]["equil_iter"] if iters else 0,
        "cum_iter": cum_idx or len(iters),
        "iterations": iters[-120:],
        "alarms": alarms,
        "errors": err_lines[-8:],
        "error_blocks": err_blocks[-30:],
        "warning_blocks": warn_blocks[-30:],
        "bisections": bisects,
        "abrupt_changes": abrupts,
        "solution_done": sol_done,
        "elapsed_s": m_wall,
    })
    return out


def parse_file_stat(path):
    """解析 file0.stat 中的实时矩阵分解进度 Factor Done % 与速率 GFlops"""
    out = {
        "exists": False,
        "factor_pct": None,
        "gflops": None,
        "load_step": None,
        "substep": None,
        "iter": None,
        "raw_tail": "",
    }
    if not path or not os.path.isfile(path):
        return out
    out["exists"] = True
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        lines = txt.splitlines()
        out["raw_tail"] = "\n".join(lines[-12:])
        for ln in reversed(lines):
            if out["factor_pct"] is None:
                m = re.search(r'Factor\s+Done\s*=\s*([0-9.]+)\s*%', ln, re.I)
                if m:
                    out["factor_pct"] = float(m.group(1))
            if out["gflops"] is None:
                m = re.search(r'Factor\s+Rate\s*=\s*([0-9.]+)\s*Gflops|([0-9.]+)\s*Gflops', ln, re.I)
                if m:
                    out["gflops"] = float(m.group(1) or m.group(2))
            if out["iter"] is None:
                m = re.search(r'Load\s+Step\s*=\s*(\d+).*?Substep\s*=\s*(\d+).*?Iter(?:ation)?\s*=\s*(\d+)', ln, re.I)
                if m:
                    out["load_step"] = int(m.group(1))
                    out["substep"] = int(m.group(2))
                    out["iter"] = int(m.group(3))
            if out["factor_pct"] is not None and out["gflops"] is not None and out["iter"] is not None:
                break
    except Exception:
        pass
    return out


def parse_file_err(path, all_err_files=None):
    out = {
        "exists": False,
        "error_count": 0,
        "warning_count": 0,
        "recent_errors": [],
        "error_blocks": [],
        "warning_blocks": [],
        "files_scanned": [],
    }
    files = list(all_err_files or [])
    if path and os.path.isfile(path) and path not in files:
        files.insert(0, path)
    if not files:
        return out
    out["exists"] = True

    blk_re = re.compile(r"\*\*\*\s*(ERROR|WARNING)\s*\*\*\*([^\r\n]*)(?:\r?\n([\s\S]*?))(?=\r?\n\s*\*\*\*\s*(?:ERROR|WARNING|NOTE)\s*\*\*\*|\Z)", re.I)
    for fp in files:
        if not os.path.isfile(fp):
            continue
        fname = os.path.basename(fp)
        out["files_scanned"].append(fname)
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read()
        except Exception:
            continue
        for m in blk_re.finditer(txt):
            kind = m.group(1).upper()
            hdr = (m.group(2) or "").strip()
            body_lines = [x.strip() for x in (m.group(3) or "").splitlines() if x.strip() and not x.strip().startswith("/COM")]
            raw = " ".join(body_lines[:8]).strip()
            if not raw:
                continue
            cp_m = re.search(r"CP\s*=\s*([0-9.]+)", hdr)
            tm_m = re.search(r"TIME\s*=\s*([0-9:]+)", hdr)
            rec = {
                "source": fname,
                "level": "error" if kind == "ERROR" else "warn",
                "cp_s": float(cp_m.group(1)) if cp_m else None,
                "time_str": tm_m.group(1) if tm_m else "",
                "raw": raw[:600],
            }
            if kind == "ERROR":
                out["error_count"] += 1
                if len(out["error_blocks"]) < 40:
                    out["error_blocks"].append(rec)
                if len(out["recent_errors"]) < 10:
                    out["recent_errors"].append(raw[:260])
            else:
                out["warning_count"] += 1
                if len(out["warning_blocks"]) < 40:
                    out["warning_blocks"].append(rec)
    return out


# ==================== ANSYS 求解报错精准定位 & 解决方案知识库 ====================
_RE_NODE_IDS = re.compile(r"\bnodes?\s*(?:#|number|id)?\s*[:=]?\s*(\d{1,10})\b", re.I)
_RE_ELEM_IDS = re.compile(r"\belem(?:ent)?s?\s*(?:#|number|id)?\s*[:=]?\s*(\d{1,10})\b", re.I)
_RE_MAT_IDS = re.compile(r"\bmaterial\s*(?:number|id|#)?\s*[:=]?\s*(\d{1,7})\b", re.I)
_RE_REAL_IDS = re.compile(r"\breal\s*(?:constant\s*)?(?:set\s*)?(?:number|id|#)?\s*[:=]?\s*(\d{1,7})\b", re.I)
_RE_DOFS = re.compile(r"\b(UX|UY|UZ|ROTX|ROTY|ROTZ|TEMP|PRES)\b")


def _extract_error_entities(raw_text):
    s = str(raw_text or "")
    def _uniq_ints(pat):
        out, seen = [], set()
        for m in pat.finditer(s):
            v = int(m.group(1))
            if v > 0 and v not in seen:
                seen.add(v)
                out.append(v)
                if len(out) >= 8:
                    break
        return out
    dofs = []
    for m in _RE_DOFS.finditer(s):
        d = m.group(1).upper()
        if d not in dofs:
            dofs.append(d)
    return {
        "node_ids": _uniq_ints(_RE_NODE_IDS),
        "element_ids": _uniq_ints(_RE_ELEM_IDS),
        "material_ids": _uniq_ints(_RE_MAT_IDS),
        "real_ids": _uniq_ints(_RE_REAL_IDS),
        "dofs": dofs[:6],
    }


_ERROR_RULES = [
    {
        "code": "pivot_rigid_body",
        "title": "约束不足 / 刚体位移（零主元或负主元）",
        "severity_override": None,
        "patterns": [
            r"small equation solver pivot", r"zero pivot", r"negative pivot",
            r"not sufficiently constrained", r"rigid body motion", r"unconstrained",
            r"dof limit", r"displacement limit", r"exceeds limit value", r"pivot.*warning",
            r"internal solution magnitude limit", r"highly unconverged",
        ],
        "root_cause": "模型局部或整体存在未受约束的自由度，零件之间缺少有效连接/接触初始张开，导致刚度矩阵奇异并产生极大刚体位移。",
        "solutions": [
            "点击右侧「定位报错位置」查看报错节点所属零件及报错自由度（UX/UY/UZ/ROT），核查该零件在该方向是否缺少约束或接触。",
            "进入「3 接触关系」检查孤立零件、漏连边面及初始间隙；对无摩擦/摩擦接触可设置 Interface Treatment = Adjust to Touch 或适当增大 Pinball 半径。",
            "在 Analysis Settings 中临时开启 Weak Springs = On 或运行一次模态分析，快速找出飞出/欠约束的零件。",
            "核查固定约束与载荷方向是否匹配，避免纯力载荷作用在可自由滑移的零部件上。",
        ],
        "quick_nav": {"label": "去 3 接触关系排查", "href": "/contacts"},
    },
    {
        "code": "element_distortion",
        "title": "单元高度畸变 / 负雅可比（网格翻转）",
        "severity_override": None,
        "patterns": [
            r"highly distorted", r"excessive distortion", r"excessive element distortion",
            r"negative jacobian", r"turned inside[- ]?out", r"element .* distorted",
            r"element shape.*error", r"jacobian ratio.*exceed",
        ],
        "root_cause": "局部网格质量过差、受载过大或单步加载步长过猛，导致局部单元发生严重变形甚至翻转（负雅可比），求解器无法继续积分。",
        "solutions": [
            "点击「定位报错位置」锁定畸变单元所属零件与 3D 坐标，优先检查该处是否存在尖角、狭长薄壁或接触边角应力奇异。",
            "进入「4 网格划分」对该零件或局部圆角/接触区加密网格（提高单元阶次或改用扫掠/六面体网格）。",
            "检查外载荷与材料弹性模量单位是否一致（严防 MPa 与 Pa 差 10^6 倍导致瞬间压溃）。",
            "在 Analysis Settings 开启 Large Deflection = On，并将 Initial Substeps 提高至 20~50、Max Substeps 提高至 200 缓慢加载。",
        ],
        "quick_nav": {"label": "去 4 网格划分加密", "href": "/"},
    },
    {
        "code": "convergence_failure",
        "title": "非线性迭代不收敛 / 子步二分耗尽",
        "severity_override": None,
        "patterns": [
            r"failed to converge", r"not converged", r"did not converge",
            r"minimum time step", r"bisection", r"too many attempts",
            r"unable to converge", r"convergence failure", r"solution not converged",
        ],
        "root_cause": "载荷步内接触状态剧烈跳变、局部塑性屈服或刚度突变导致牛顿-拉夫逊残差震荡，子步不断二分直至触及最小时间步长后中止。",
        "solutions": [
            "优先查看下方「file.cnd 接触力剧变 Top 5」，锁定 |ΔF| 最大或带异常标签的发散源接触对。",
            "增大子步细分：开启 Auto Time Stepping = On，建议 Initial Substeps = 15~30、Max Substeps = 150~300。",
            "调柔非线性接触：将关键接触对的法向刚度因子 FKN 调低至 0.1~0.5，算法改为 Augmented Lagrange，并启用 Update Stiffness = Each Iteration。",
            "在 Solution Information 中将 Newton-Raphson Residuals 设为 3~5，重算后直接看红区最大不平衡力云图精准修模。",
        ],
        "quick_nav": {"label": "去 3 接触关系调优", "href": "/contacts"},
    },
    {
        "code": "contact_issue",
        "title": "接触异常（初始张开 / 穿透过大 / 突变 / 虚假阻尼）",
        "severity_override": None,
        "patterns": [
            r"contact.*status changes abruptly", r"penetration.*exceed", r"no contact.*detected",
            r"initially open", r"contact pair", r"pinball", r"target element",
            r"stabilization damping", r"closed contact",
        ],
        "root_cause": "接触对之间存在较大几何间隙、穿透、壳体法向/厚度未对齐或人为阻尼过大，引起接触刚度剧烈跳变或虚假受力。",
        "solutions": [
            "进入「3 接触关系」复核对应接触对：核对几何间隙与穿透，中面壳体务必确认 Shell Thickness Effect = Yes。",
            "若是无摩擦/摩擦接触初始不闭合，将 Interface Treatment 设为 Adjust to Touch 或合理增大 Pinball 半径。",
            "若 file.cnd 报虚假阻尼（张开状态 dampE > 10），请将对应接触对的 Stabilization Damping Factor 归零。",
        ],
        "quick_nav": {"label": "去 3 接触关系修复", "href": "/contacts"},
    },
    {
        "code": "overconstraint_mpc",
        "title": "过约束 / MPC 接触与边界条件冲突",
        "severity_override": None,
        "patterns": [
            r"overconstrain", r"multipoint constraint", r"conflicting.*constraint",
            r"redundant constraint", r"mpc.*conflict", r"constraint equation",
        ],
        "root_cause": "同一条边、面或节点同时施加了多个刚性约束（如 Fixed Support 与 MPC 绑定接触/远程位移重叠），造成方程冗余冲突。",
        "solutions": [
            "定位报错节点或接触对，检查固定约束与绑定接触是否共用了同一条公共边或面。",
            "将冲突位置的 Bonded 接触公式从 MPC 改为 Pure Penalty 或 Augmented Lagrange。",
            "删除重复施加的位移约束或远程点连接。",
        ],
        "quick_nav": {"label": "去 3 接触关系调整公式", "href": "/contacts"},
    },
    {
        "code": "stiffness_ratio",
        "title": "刚度矩阵系数比偏大（Coefficient Ratio > 1e8）",
        "severity_override": "warn",
        "patterns": [r"coefficient ratio exceeds", r"ill-conditioned", r"stiffness ratio"],
        "root_cause": "模型中相邻零件或接触刚度差异悬殊（如钢材与极软材料/默认大接触刚度/极短刚性连接），导致整体刚度矩阵条件数偏高。",
        "solutions": [
            "若求解顺利收敛且整体位移/纯钢壳应力物理量级合理，此提醒通常可接受，重点复核关键部位结果即可。",
            "若伴随迭代困难或位移异常，建议将接触法向刚度因子 FKN 调低至 0.1，并检查是否误把软材料与钢材设为过硬接触。",
        ],
        "quick_nav": {"label": "去 2 重命名分组核对材料", "href": "/organize"},
    },
    {
        "code": "large_deflection",
        "title": "大变形效应显著（建议开启 Large Deflection）",
        "severity_override": None,
        "patterns": [r"large deflection", r"large deformation", r"large rotation", r"nlgeom"],
        "root_cause": "结构局部转角或挠度超出小变形线性假设范围，继续按小变形求解会高估刚度并产生应力误差。",
        "solutions": [
            "在 Analysis Settings 中将 Large Deflection 切换为 On 后重新求解。",
            "同步打开 Auto Time Stepping = On 并设置 Initial Substeps ≥ 10，避免一步加载过猛。",
        ],
        "quick_nav": None,
    },
    {
        "code": "material_missing",
        "title": "材料属性缺失或参数非法（无 MP/TB 定义）",
        "severity_override": None,
        "patterns": [
            r"material number .* should normally", r"material .* not defined",
            r"no mp or one tb", r"young'?s modulus", r"poisson", r"elastic modulus",
            r"isotropic material", r"ex is zero",
        ],
        "root_cause": "报错所指材料号缺少弹性模量/泊松比等 MP/TB 定义。若指向接触/表面效应/远程点单元且仅为 Warning，通常仅影响按材料统计能量；若为实体/壳体 Error 则必须补齐材料。",
        "solutions": [
            "先点击「定位报错位置」确认报错单元是真实实体/壳体零件，还是接触/表面载荷辅助单元（若为辅助单元的常规 Warning 可安全忽略）。",
            "若为真实零件缺失材料，进入「2 重命名分组」为该零件重新指派有效材料（如 Q235 / Q355 / PE）。",
            "在 Workbench Engineering Data 中核查材料密度、弹性模量 E > 0 且泊松比满足 -1 < ν < 0.5。",
        ],
        "quick_nav": {"label": "去 2 重命名分组核对材料", "href": "/organize"},
    },
    {
        "code": "memory_disk_ooc",
        "title": "内存不足 / Out-of-Core 磁盘换页或磁盘 I/O 报错",
        "severity_override": None,
        "patterns": [
            r"out-of-core memory mode", r"insufficient memory", r"not enough memory",
            r"unable to allocate", r"disk full", r"no space left", r"write error",
            r"i/o error", r"scratch space",
        ],
        "root_cause": "矩阵分解所需内存超过本机可用物理内存（触发 Out-of-Core 磁盘换页显著拖慢速度），或临时盘空间不足导致写入中断。",
        "solutions": [
            "若仅为 Out-of-Core Warning：求解仍可继续但速度较慢，建议关闭后台占用内存的大程序，或保证工程所在盘为高速 SSD 且剩余空间 ≥ 50 GB。",
            "若报内存/磁盘 Fatal Error：清理工程 _ProjectScratch 缓存，或在 Analysis Settings 中将 Solver Type 改用 Iterative（PCG，大型实体模型可省 60% 以上内存）。",
            "回到「4 网格划分」适度放宽非关键区域网格尺寸，控制总节点数在物理内存可承载范围内。",
        ],
        "quick_nav": {"label": "去 4 网格划分优化网格量", "href": "/"},
    },
    {
        "code": "shape_or_thickness",
        "title": "壳厚为零 / 网格形态校验提醒",
        "severity_override": None,
        "patterns": [
            r"zero thickness", r"thickness is zero", r"shpp,on",
            r"element shape checking is currently inactive", r"degenerate", r"warping",
        ],
        "root_cause": "模型存在未赋厚度的抽中面壳体、退化单元，或 Workbench 默认关闭了传统 APDL 形态检查（SHPP,OFF 为 Workbench 常规提醒）。",
        "solutions": [
            "若仅为 `Element shape checking is currently inactive` 警告：这是 ANSYS Mechanical 默认行为，无需处理。",
            "若报壳厚为零或退化单元：进入「2 重命名分组」检查对应壳体零件厚度，或在「1 模型体检」修复狭长碎面后重新划网。",
        ],
        "quick_nav": {"label": "去 1 模型体检检查几何", "href": "/scdm"},
    },
    {
        "code": "load_scoping",
        "title": "载荷/边界条件作用域为空或设置异常",
        "severity_override": None,
        "patterns": [
            r"no nodes", r"no elements", r"empty selection", r"scoping",
            r"cannot be applied", r"hydrostatic", r"surface load",
        ],
        "root_cause": "载荷或约束指向的几何面/体在几何刷新或简化后失效（作用域为空），或静液压力液面高度与重力方向配置矛盾。",
        "solutions": [
            "在 Mechanical 模型树中逐一检查带黄色问号或闪电图标的载荷/约束，重新选取有效 Geometry 作用域。",
            "若为静液压力载荷，核对流体密度、自由液面坐标点与加速度/重力矢量方向是否一致。",
        ],
        "quick_nav": None,
    },
    {
        "code": "license_or_abort",
        "title": "许可证异常或求解器进程意外终止",
        "severity_override": None,
        "patterns": [
            r"license", r"flexlm", r"terminated abnormally", r"aborted",
            r"segmentation", r"signal", r"unknown error", r"fatal",
        ],
        "root_cause": "ANSYS 许可证连接中断、求解器被外部进程/安全软件拦截，或出现未归类的底层求解异常。",
        "solutions": [
            "检查本机 ANSYS License Manager 状态与网络连接，确认许可未被其他窗口占满。",
            "确认杀毒/加密软件未锁定工程 `_ProjectScratch` 临时目录。",
            "点击右侧「AI 深度诊断报错」，将完整报错上下文与 solve.out 尾段交给直连 AI 做针对性排查。",
        ],
        "quick_nav": None,
    },
]


def _classify_error_block(blk):
    raw = str(blk.get("raw") or "")
    low = raw.lower()
    lvl = str(blk.get("level") or "warn").lower()
    ents = _extract_error_entities(raw)

    matched = None
    for rule in _ERROR_RULES:
        for pat in rule["patterns"]:
            if re.search(pat, low):
                matched = rule
                break
        if matched:
            break

    # 区分「无害常规提醒」与「真正需要处理的错误/高危警告」
    benign = False
    if lvl != "error":
        if ("element shape checking is currently inactive" in low) or ("out-of-core memory mode" in low):
            benign = True

    if matched:
        code = matched["code"]
        title = matched["title"]
        root_cause = matched["root_cause"]
        solutions = list(matched["solutions"])
        quick_nav = matched["quick_nav"]
        if lvl == "error":
            sev = "error"
        elif benign:
            sev = "info"
        else:
            sev = matched.get("severity_override") or "warn"
    else:
        code = "general_solver_msg"
        title = "求解器致命错误（需核查原始日志）" if lvl == "error" else "求解器警告信息"
        root_cause = "求解器输出了未归入常见模板的异常信息，建议结合报错位置与原始日志进一步确认。"
        solutions = [
            "核对下方原始报错内容及发生时的 Load Step / Substep / Iter。",
            "若包含节点/单元编号，点击「定位报错位置」查看所属零件与 3D 坐标。",
            "点击「AI 深度诊断报错」由本机直连 AI 结合全量日志给出定制修复步骤。",
        ]
        quick_nav = None
        sev = "error" if lvl == "error" else "warn"

    # 拼装结构化「出错位置」描述
    loc_parts = []
    if blk.get("load_step") is not None:
        loc_parts.append("Step %s / Sub %s / Iter %s" % (
            blk.get("load_step"), blk.get("substep", 1), blk.get("equil_iter", 0)
        ))
    if ents["node_ids"]:
        loc_parts.append("节点 Node " + ", ".join(str(x) for x in ents["node_ids"][:4]))
    if ents["element_ids"]:
        loc_parts.append("单元 Elem " + ", ".join(str(x) for x in ents["element_ids"][:4]))
    if ents["dofs"]:
        loc_parts.append("自由度 " + "/".join(ents["dofs"][:4]))
    if ents["material_ids"]:
        loc_parts.append("材料号 MAT " + ", ".join(str(x) for x in ents["material_ids"][:3]))
    if ents["real_ids"]:
        loc_parts.append("实常数/接触对 Real " + ", ".join(str(x) for x in ents["real_ids"][:3]))
    if blk.get("line_no"):
        loc_parts.append("%s 第 %d 行" % (blk.get("source") or "solve.out", blk["line_no"]))
    elif blk.get("source"):
        loc_parts.append(str(blk["source"]) + ((" @ " + blk["time_str"]) if blk.get("time_str") else ""))

    return {
        "code": code,
        "severity": sev,
        "benign": benign,
        "title": title,
        "source": blk.get("source") or "",
        "location_text": " · ".join(loc_parts) if loc_parts else (blk.get("source") or "求解日志"),
        "entities": ents,
        "root_cause": root_cause,
        "solutions": solutions,
        "quick_nav": quick_nav,
        "raw": raw,
    }


def analyze_solver_errors(sout, ferr, fcnd=None, mech_messages=None):
    """综合 solve.out + file*.err + file.cnd + Mechanical Messages 输出去重、按严重度排序的报错诊断与解决方案"""
    items = []
    seen_sig = set()

    def _add_block(blk):
        raw = str(blk.get("raw") or "").strip()
        if not raw:
            return
        # 去重签名：忽略 CP/TIME 时间差异与多余空白
        norm = re.sub(r"\s+", " ", raw.lower())
        norm = re.sub(r"cp\s*=\s*[0-9.]+|time\s*=\s*[0-9:]+", "", norm)[:180]
        sig = (str(blk.get("level") or ""), norm)
        if sig in seen_sig:
            return
        seen_sig.add(sig)
        items.append(_classify_error_block(blk))

    # 1. 先收 solve.out 与 file*.err 中的 ERROR，再收 WARNING
    for b in (sout or {}).get("error_blocks") or []:
        _add_block(b)
    for b in (ferr or {}).get("error_blocks") or []:
        _add_block(b)

    # 2. 若有 Mechanical 界面 Messages（如预求解报错/网格报错/约束报错），同步纳入
    for m in (mech_messages or []):
        sev_raw = str(m.get("severity") or "").lower()
        txt = str(m.get("text") or "").strip()
        if not txt:
            continue
        if ("error" in sev_raw) or ("warning" in sev_raw):
            src = "Mechanical" + ((" · " + str(m.get("source"))) if m.get("source") else "")
            _add_block({
                "source": src,
                "level": "error" if "error" in sev_raw else "warn",
                "raw": txt,
            })

    # 3. 结合 file.cnd 严重接触诊断（虚假阻尼 / 异常拉压发散）
    for d in ((fcnd or {}).get("diagnostics") or []):
        if d.get("level") != "error":
            continue
        wb_id = d.get("wb_id")
        cname = d.get("name") or ("WB #%s" % wb_id)
        tag = d.get("tag") or "接触异常"
        sig = ("cnd", wb_id, tag)
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        is_damp = ("阻尼" in tag)
        items.append({
            "code": "contact_cnd_" + ("damping" if is_damp else "pressure"),
            "severity": "error",
            "benign": False,
            "title": "file.cnd 接触诊断异常：%s" % tag,
            "source": "file.cnd",
            "location_text": "接触对 WB %s（%s）" % (wb_id, cname),
            "entities": {"node_ids": [], "element_ids": [], "material_ids": [], "real_ids": [], "dofs": [], "wb_ids": [wb_id] if wb_id else []},
            "root_cause": d.get("msg") or "",
            "solutions": (
                [
                    "在 Mechanical 中打开该接触对（WB %s：%s），将 Stabilization Damping Factor 设为 0。" % (wb_id, cname),
                    "核查该接触对是否存在过大初始间隙，必要时在「3 接触关系」中清理或调整接触行为。",
                ] if is_damp else [
                    "在 Mechanical 中定位该接触对（WB %s：%s），检查是否存在错误绑定、几何严重穿透或跨零件误连。" % (wb_id, cname),
                    "进入「3 接触关系」删除或重新修正该异常接触对后再重新求解。",
                ]
            ),
            "quick_nav": {"label": "去 3 接触关系排查", "href": "/contacts"},
            "raw": d.get("msg") or "",
            "focus_contact_oid": wb_id,
        })

    # 4. 若求解报错或二分很多但 solve.out 没明写 *** ERROR ***（比如强制终止 / 发散中断），补充综合收敛诊断
    st = (sout or {}).get("status") or "unknown"
    bisects = int((sout or {}).get("bisections") or 0)
    abrupts = int((sout or {}).get("abrupt_changes") or 0)
    if (st in ("error", "stopped") and not (sout or {}).get("solution_done")) and not any(x["severity"] == "error" for x in items):
        if bisects > 0 or abrupts > 0:
            items.append({
                "code": "convergence_failure",
                "severity": "error",
                "benign": False,
                "title": "求解未收敛即中止（子步二分 %d 次 / 接触突变 %d 次）" % (bisects, abrupts),
                "source": "solve.out",
                "location_text": "Step %s / Sub %s / Iter %s" % (
                    (sout or {}).get("load_step", 1), (sout or {}).get("substep", 1), (sout or {}).get("equil_iter", 0)
                ),
                "entities": {"node_ids": [], "element_ids": [], "material_ids": [], "real_ids": [], "dofs": []},
                "root_cause": "求解在完成前停止且伴随多次子步回退或接触状态突变，通常是局部接触不闭合、刚度过大或约束不足导致。",
                "solutions": list(_ERROR_RULES[2]["solutions"]),
                "quick_nav": {"label": "去 3 接触关系排查", "href": "/contacts"},
                "raw": "Bisections=%d, AbruptContactChanges=%d, Status=%s" % (bisects, abrupts, st),
            })

    # 5. 收录 WARNING（排在 ERROR 之后）
    for b in (sout or {}).get("warning_blocks") or []:
        _add_block(b)
    for b in (ferr or {}).get("warning_blocks") or []:
        _add_block(b)

    # 排序：error > warn > info
    order = {"error": 0, "warn": 1, "info": 2}
    items.sort(key=lambda x: (order.get(x.get("severity"), 3), 1 if x.get("benign") else 0))

    err_cnt = sum(1 for x in items if x["severity"] == "error")
    warn_cnt = sum(1 for x in items if x["severity"] == "warn")
    info_cnt = sum(1 for x in items if x["severity"] == "info")

    # 汇总所有可反查定位的实体 ID（供前端/Mechanical 批量反查零件名与 3D 坐标）
    all_nodes, all_elems, all_mats, all_reals = [], [], [], []
    for it in items[:20]:
        ent = it.get("entities") or {}
        for x in ent.get("node_ids") or []:
            if x not in all_nodes:
                all_nodes.append(x)
        for x in ent.get("element_ids") or []:
            if x not in all_elems:
                all_elems.append(x)
        for x in ent.get("material_ids") or []:
            if x not in all_mats:
                all_mats.append(x)
        for x in ent.get("real_ids") or []:
            if x not in all_reals:
                all_reals.append(x)

    if err_cnt > 0:
        headline = "检测到 %d 项求解致命错误、%d 项高危警告，请优先处理标红报错位置" % (err_cnt, warn_cnt)
        overall_level = "error"
    elif warn_cnt > 0:
        headline = "未发现致命报错，但存在 %d 项求解警告（含 %d 项常规提示），建议按需复核" % (warn_cnt, info_cnt)
        overall_level = "warn"
    elif (sout or {}).get("solution_done"):
        headline = "求解顺利收敛，零致命报错" + (("（含 %d 条常规系统提示）" % info_cnt) if info_cnt else "")
        overall_level = "ok"
    else:
        headline = "当前无报错记录" + (("（含 %d 条常规系统提示）" % info_cnt) if info_cnt else "")
        overall_level = "info"

    return {
        "overall_level": overall_level,
        "headline": headline,
        "error_count": err_cnt,
        "warning_count": warn_cnt,
        "info_count": info_cnt,
        "items": items[:25],
        "locatable": {
            "node_ids": all_nodes[:20],
            "element_ids": all_elems[:20],
            "material_ids": all_mats[:10],
            "real_ids": all_reals[:10],
        },
    }


def _parse_cnd_block(block_text):
    """把单个 <COLDATA>...</COLDATA> 块按 WB ObjectId (col 30 / idx 29) 聚合"""
    by_wb = {}
    for ln in block_text.splitlines():
        s = ln.strip()
        if not s or s.startswith("<"):
            continue
        toks = s.split()
        if len(toks) < 36:
            continue
        try:
            wb_id = int(float(toks[29]))
            n_in = int(float(toks[1]))
            chatter = int(float(toks[3]))
            pen = float(toks[4])
            pinball = float(toks[8])
            pmax = float(toks[13])
            damp_e = float(toks[28])
            fx = float(toks[30]) + float(toks[33])
            fy = float(toks[31]) + float(toks[34])
            fz = float(toks[32]) + float(toks[35])
        except Exception:
            continue
        if wb_id <= 0:
            continue
        rec = by_wb.get(wb_id)
        if rec is None:
            by_wb[wb_id] = {
                "wb_id": wb_id,
                "n_in": n_in,
                "chatter": chatter,
                "pen": pen,
                "pinball": pinball,
                "pMax": pmax,
                "dampE": damp_e,
                "fx": fx, "fy": fy, "fz": fz,
            }
        else:
            # 对称接触通常由 2 行组成（其中 1 行可能是 -2 未激活）：取更活跃行状态并累加力与阻尼能
            if n_in > rec["n_in"]:
                rec["n_in"] = n_in
                rec["pen"] = pen
                rec["pinball"] = pinball
            elif n_in >= 0 and rec["n_in"] >= 0:
                if abs(pen) > abs(rec["pen"]):
                    rec["pen"] = pen
            if chatter > rec["chatter"]:
                rec["chatter"] = chatter
            if abs(pmax) > abs(rec["pMax"]):
                rec["pMax"] = pmax
            rec["dampE"] += damp_e
            rec["fx"] += fx
            rec["fy"] += fy
            rec["fz"] += fz
    for rec in by_wb.values():
        rec["fMag"] = math.sqrt(rec["fx"] ** 2 + rec["fy"] ** 2 + rec["fz"] ** 2)
    return by_wb


def parse_file_cnd(path, contact_name_map=None):
    """高效解析 file.cnd：只提取 Block 0（初始）、Block -2（上一迭代）与 Block -1（最新迭代）"""
    out = {
        "exists": False,
        "block_count": 0,
        "total_pairs": 0,
        "top5_changes": [],
        "nonlinear_pairs": [],
        "diagnostics": [],
    }
    if not path or not os.path.isfile(path):
        return out
    out["exists"] = True
    cmap = contact_name_map or {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except Exception:
        return out

    # 快速定位所有 <COLDATA> 块起止偏移（13MB 文件仅 ~15ms）
    starts = [m.start() for m in re.finditer(r'<COLDATA\b', txt)]
    ends = [m.end() for m in re.finditer(r'</COLDATA>', txt)]
    n_blk = min(len(starts), len(ends))
    out["block_count"] = n_blk
    if n_blk == 0:
        return out

    b0_txt = txt[starts[0]:ends[0]]
    b_last_txt = txt[starts[n_blk - 1]:ends[n_blk - 1]]
    b_prev_txt = txt[starts[n_blk - 2]:ends[n_blk - 2]] if n_blk >= 2 else b0_txt

    b0 = _parse_cnd_block(b0_txt)
    bprev = _parse_cnd_block(b_prev_txt)
    blast = _parse_cnd_block(b_last_txt)
    out["total_pairs"] = len(blast)

    rows = []
    diags = []
    for wb_id, cur in blast.items():
        init = b0.get(wb_id) or {}
        prv = bprev.get(wb_id) or {}
        meta = cmap.get(str(wb_id)) or {}
        ctype = meta.get("type") or ""
        cname = meta.get("name") or ("WB #%d" % wb_id)
        cgroup = meta.get("group") or ""
        is_nl = (ctype in ("Frictionless", "Frictional", "Rough")) or (cgroup == "Contacts 2")

        dfx = cur["fx"] - float(prv.get("fx") or 0.0)
        dfy = cur["fy"] - float(prv.get("fy") or 0.0)
        dfz = cur["fz"] - float(prv.get("fz") or 0.0)
        delta_f = math.sqrt(dfx * dfx + dfy * dfy + dfz * dfz)
        prev_nin = int(prv.get("n_in") if "n_in" in prv else cur["n_in"])
        delta_nin = cur["n_in"] - prev_nin

        flags = []
        if cur["n_in"] <= 0 and cur["dampE"] > 10.0:
            flags.append("fake_damping")
            diags.append({
                "level": "error", "wb_id": wb_id, "name": cname,
                "tag": "虚假阻尼",
                "msg": "WB %d (%s) 张开状态(n_in=%d)下阻尼耗散能 dampE=%.1f > 10，建议关掉 Stabilization Damping" % (wb_id, cname, cur["n_in"], cur["dampE"]),
            })
        if (ctype == "Bonded" or not is_nl) and abs(cur["pMax"]) > 1000.0:
            flags.append("high_pressure")
            diags.append({
                "level": "error", "wb_id": wb_id, "name": cname,
                "tag": "异常拉压发散",
                "msg": "WB %d (%s) 出现异常接触压力 |pMax|=%.1f MPa > 1000 MPa，建议停止并清理该接触对" % (wb_id, cname, abs(cur["pMax"])),
            })
        if is_nl and abs(delta_nin) == 1 and cur["n_in"] >= 5 and cur["chatter"] > 0:
            flags.append("chatter")
            diags.append({
                "level": "info", "wb_id": wb_id, "name": cname,
                "tag": "单点微抖",
                "msg": "WB %d (%s) 闭合点数仅跳变 %d→%d（单点微抖），若残差已较小建议继续跑" % (wb_id, cname, prev_nin, cur["n_in"]),
            })

        rows.append({
            "wb_id": wb_id,
            "name": cname,
            "group": cgroup,
            "type": ctype,
            "is_nonlinear": is_nl,
            "initGap": round(float(init.get("pen") or 0.0), 4),
            "pen": round(cur["pen"], 4),
            "n_in": cur["n_in"],
            "prev_n_in": prev_nin,
            "delta_n_in": delta_nin,
            "chatter": cur["chatter"],
            "pMax": round(cur["pMax"], 2),
            "fx": round(cur["fx"], 1),
            "fy": round(cur["fy"], 1),
            "fz": round(cur["fz"], 1),
            "fMag": round(cur["fMag"], 1),
            "deltaF": round(delta_f, 1),
            "dampE": round(cur["dampE"], 3),
            "flags": flags,
        })

    # Top 5 剧变/异常排行（优先按 deltaF 降序，若 deltaF 全为 0 则按 fMag 降序）
    top5 = sorted(rows, key=lambda r: (-(1 if r["flags"] else 0), -r["deltaF"], -r["fMag"]))[:8]
    nl_rows = [r for r in rows if r["is_nonlinear"]]
    # 若尚未执行 solve_audit 拿到 contact_name_map，则按 fMag / dampE / chatter 挑出最活跃接触对展示
    if not nl_rows:
        nl_rows = sorted(rows, key=lambda r: (-r["deltaF"], -r["fMag"]))[:30]
    else:
        nl_rows.sort(key=lambda r: (-r["fMag"], -r["deltaF"], r["wb_id"]))

    out["top5_changes"] = top5[:5]
    out["nonlinear_pairs"] = nl_rows[:60]
    out["diagnostics"] = diags[:12]
    return out


def get_solve_monitor(ipc_dir, pid=None, working_dir=None):
    """汇总单个 PID 的完整实时监控数据"""
    inst_info = list_solve_instances(ipc_dir)
    inst = None
    if pid:
        try:
            pid_i = int(pid)
            for it in inst_info.get("instances") or []:
                if it["pid"] == pid_i:
                    inst = it
                    break
        except Exception:
            pass
    wdir = working_dir or (inst.get("working_dir") if inst else "") or (_WDIR_CACHE.get(int(pid)) if pid else "")
    ansys_running = bool((inst_info.get("ansys_solver") or {}).get("count", 0) > 0)
    logs = locate_solve_logs(wdir, ansys_running=ansys_running)
    sout = parse_solve_out(logs["solve_out"], ansys_running=(ansys_running and logs["source"] == "scratch"))
    fstat = parse_file_stat(logs["file_stat"])
    ferr = parse_file_err(logs["file_err"], all_err_files=logs.get("all_err_files"))
    cmap = get_cached_contact_map(pid) if pid else {}
    fcnd = parse_file_cnd(logs["file_cnd"], contact_name_map=cmap)
    err_diag = analyze_solver_errors(sout, ferr, fcnd)

    return {
        "ok": True,
        "pid": int(pid) if pid else None,
        "project": (inst.get("project") if inst else "") or _project_name_from_wdir(wdir),
        "working_dir": wdir,
        "instance": inst,
        "ansys_solver": inst_info.get("ansys_solver"),
        "logs": {
            "source": logs["source"],
            "log_dir": logs["log_dir"],
            "mtime_str": time.strftime("%H:%M:%S", time.localtime(logs["mtime"])) if logs["mtime"] else "",
        },
        "solve_out": sout,
        "file_stat": fstat,
        "file_err": ferr,
        "file_cnd": fcnd,
        "error_diagnosis": err_diag,
        "ts": time.strftime("%H:%M:%S"),
    }
