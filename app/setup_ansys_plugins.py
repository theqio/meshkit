# -*- coding: utf-8 -*-
"""
setup_ansys_plugins.py —— MeshKit AI 安装/卸载自动配置 ANSYS 三端插件
在 MeshKit_AI_Setup.exe 安装时自动检测目标电脑上已安装的 ANSYS 版本（支持多盘符、多版本 v202~v262），
免管理员权限、一键自动部署并注册：
  1. SpaceClaim 插件 (MeshKitScdmBridge)：
     - 自动定位 SpaceClaim 安装目录与 API 版本（SpaceClaim.Api.V22/V23/V24...）
     - 静默编译 MeshKitScdmBridge.cs（若目标机无编译环境且版本匹配 V22，自动回退预编译 DLL）
     - 同时部署 MeshKitScdmBridge.dll + MeshKitScdmBridge.xml 到 %APPDATA%\\SpaceClaim\\AddIns\\MeshKitScdmBridge\\（免管理员）
  2. Mechanical ACT 扩展 (MeshKitBridge)：
     - 自动部署 MeshKitBridge.xml + main.py (UTF-8 BOM) + meshkit_root.txt 到所有检测到的 %APPDATA%\\Ansys\\v*\\ACT\\extensions\\
     - 自动写入/新建 ACT\\preferences\\AppLauncher.xml 的 <loadByDefaultExtensions> 默认加载项
  3. Fluent 自动桥接 (fluent_bridge.scm + ~/.fluent)：
     - 自动把安装目录内的 app/fluent_bridge.scm 路径重写为本机实际安装目录（告别硬编码）
     - 自动在 %USERPROFILE%\\.fluent 写入受保护的条件加载块，每次启动 Fluent 自动连接 MeshKit
支持 `--uninstall` 参数在卸载 MeshKit 时干净移除上述三端注册（保留用户其他已有配置）。
"""
import argparse
import codecs
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

SCDM_XML_CONTENT = """<?xml version="1.0" encoding="utf-8" ?>
<AddIns>
  <AddIn name="MeshKit SCDM Bridge"
         description="MeshKit live highlight and simplification bridge."
         assembly="MeshKitScdmBridge.dll"
         typename="MeshKit.ScdmBridgeAddIn"
         host="sameappdomain"
         allowEmbedded="false"/>
</AddIns>
"""

FLUENT_MARK_BEGIN = ";;; MeshKit AI - ANSYS Fluent Auto-Bridge Startup (BEGIN)"
FLUENT_MARK_END = ";;; MeshKit AI - ANSYS Fluent Auto-Bridge Startup (END)"


def _backup_once(path):
    if os.path.isfile(path):
        bak = path + ".meshkit.bak"
        if not os.path.isfile(bak):
            try:
                shutil.copy2(path, bak)
            except Exception:
                pass


def detect_ansys_installs():
    """扫描环境变量 AWP_ROOT*、常见盘符与 %APPDATA%\\Ansys\\v*，返回已检测到的 ANSYS 版本及路径。"""
    ver_roots = {}
    # 1. AWP_ROOT221 / AWP_ROOT231 / AWP_ROOT241 / AWP_ROOT251 ...
    for k, v in os.environ.items():
        m = re.match(r"^AWP_ROOT(\d{3})$", k, re.IGNORECASE)
        if m and v and os.path.isdir(v):
            ver_roots["v" + m.group(1)] = os.path.normpath(v)

    # 1.5 读取 Windows 注册表中的系统环境变量与 ANSYS 安装记录（覆盖自定义盘符/安装路径）
    try:
        import winreg
        for hive, sub in (
            (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
            (winreg.HKEY_CURRENT_USER, r"Environment"),
        ):
            try:
                with winreg.OpenKey(hive, sub) as rk:
                    i = 0
                    while True:
                        try:
                            nm, val, _ = winreg.EnumValue(rk, i)
                            i += 1
                            m = re.match(r"^AWP_ROOT(\d{3})$", str(nm), re.IGNORECASE)
                            if m and val and os.path.isdir(str(val)):
                                ver_roots.setdefault("v" + m.group(1), os.path.normpath(str(val)))
                        except OSError:
                            break
            except Exception:
                pass
    except Exception:
        pass

    # 2. C~H 常见安装路径（支持 Program Files\ANSYS Inc、ANSYS Inc、ANSYS）
    for drv in ("C:", "D:", "E:", "F:", "G:", "H:"):
        for sub_base in (
            os.path.join(drv + os.sep, "Program Files", "ANSYS Inc"),
            os.path.join(drv + os.sep, "ANSYS Inc"),
            os.path.join(drv + os.sep, "ANSYS"),
        ):
            if not os.path.isdir(sub_base):
                continue
            for p in sorted(glob.glob(os.path.join(sub_base, "v[0-9][0-9][0-9]"))):
                if os.path.isdir(p):
                    ver = os.path.basename(p).lower()
                    ver_roots.setdefault(ver, os.path.normpath(p))

    # 3. %APPDATA%\Ansys\v*
    appdata = os.environ.get("APPDATA") or ""
    appdata_ansys = os.path.join(appdata, "Ansys")
    appdata_vers = []
    if os.path.isdir(appdata_ansys):
        for p in sorted(glob.glob(os.path.join(appdata_ansys, "v[0-9][0-9][0-9]"))):
            if os.path.isdir(p):
                appdata_vers.append(os.path.basename(p).lower())

    all_vers = sorted(set(list(ver_roots.keys()) + appdata_vers), reverse=True)
    return {"versions": all_vers, "install_roots": ver_roots}


def _find_spaceclaim_dirs(ansys_info):
    dirs = []
    for ver in ansys_info["versions"]:
        root = ansys_info["install_roots"].get(ver)
        if not root:
            continue
        scdm = os.path.join(root, "scdm")
        if os.path.isfile(os.path.join(scdm, "SpaceClaim.exe")):
            dirs.append((ver, scdm))
    return dirs


def _detect_scdm_api_ver(scdm_dir):
    hits = sorted(glob.glob(os.path.join(scdm_dir, "SpaceClaim.Api.V*")), reverse=True)
    for h in hits:
        if os.path.isdir(h):
            base = os.path.basename(h)
            m = re.match(r"^SpaceClaim\.Api\.(V\d+)$", base, re.IGNORECASE)
            if m:
                return m.group(1).upper()
    return "V22"


def setup_spaceclaim(app_dir, ansys_info, force=True):
    """自动编译并部署 MeshKitScdmBridge.dll + MeshKitScdmBridge.xml 到免管理员用户目录。"""
    src_dir = os.path.join(app_dir, "scdm_addin")
    src_cs = os.path.join(src_dir, "MeshKitScdmBridge.cs")
    prebuilt_dll = os.path.join(src_dir, "MeshKitScdmBridge.dll")
    src_xml = os.path.join(src_dir, "MeshKitScdmBridge.xml")

    appdata = os.environ.get("APPDATA") or ""
    user_target = os.path.join(appdata, "SpaceClaim", "AddIns", "MeshKitScdmBridge")
    if (not force) and os.path.isfile(src_cs):
        udll = os.path.join(user_target, "MeshKitScdmBridge.dll")
        uxml = os.path.join(user_target, "MeshKitScdmBridge.xml")
        if os.path.isfile(udll) and os.path.isfile(uxml):
            try:
                if os.path.getmtime(udll) >= os.path.getmtime(src_cs) - 1.0:
                    return {"status": "configured", "detail": f"SpaceClaim 插件已是最新 ({user_target})"}
            except Exception:
                pass

    scdm_dirs = _find_spaceclaim_dirs(ansys_info)
    if not scdm_dirs and not os.path.isfile(prebuilt_dll):
        return {"status": "skipped", "reason": "未检测到 SpaceClaim 安装目录"}

    csc = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    built_dll = ""
    api_ver = "V22"
    compile_note = ""

    if scdm_dirs and os.path.isfile(src_cs) and os.path.isfile(csc):
        ver, scdm_dir = scdm_dirs[0]
        api_ver = _detect_scdm_api_ver(scdm_dir)
        refs = [
            os.path.join(scdm_dir, f"SpaceClaim.Api.{api_ver}", f"SpaceClaim.Api.{api_ver}.dll"),
            os.path.join(scdm_dir, f"SpaceClaim.Api.{api_ver}.Scripting.dll"),
            os.path.join(scdm_dir, "SpaceClaim.Foundation.dll"),
            os.path.join(scdm_dir, "Commands.dll"),
            os.path.join(scdm_dir, "TypeDerivationContracts.dll"),
        ]
        if all(os.path.isfile(r) for r in refs):
            try:
                tmp_dir = tempfile.mkdtemp(prefix="meshkit_scdm_build_")
                compile_cs = os.path.join(tmp_dir, "MeshKitScdmBridge.cs")
                with open(src_cs, "r", encoding="utf-8-sig") as f:
                    code = f.read()
                if api_ver != "V22":
                    code = code.replace("SpaceClaim.Api.V22", f"SpaceClaim.Api.{api_ver}")
                with open(compile_cs, "w", encoding="utf-8") as f:
                    f.write(code)
                out_dll = os.path.join(tmp_dir, "MeshKitScdmBridge.dll")
                cmd = [csc, "/nologo", "/target:library", "/optimize+", "/out:" + out_dll]
                for r in refs:
                    cmd.append("/r:" + r)
                cmd += ["/r:System.Windows.Forms.dll", "/r:System.Web.Extensions.dll", compile_cs]
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0
                p = subprocess.run(
                    cmd, capture_output=True, timeout=30,
                    creationflags=0x08000000, startupinfo=si,
                )
                if p.returncode == 0 and os.path.isfile(out_dll):
                    built_dll = out_dll
                    compile_note = f"已针对本机 SpaceClaim {api_ver} ({ver}) 编译"
                else:
                    compile_note = "本机编译未通过，尝试回退预编译 DLL"
            except Exception as exc:
                compile_note = f"编译异常: {str(exc)[:80]}"

    dll_to_deploy = built_dll if (built_dll and os.path.isfile(built_dll)) else (
        prebuilt_dll if os.path.isfile(prebuilt_dll) else ""
    )
    if not dll_to_deploy:
        return {"status": "skipped", "reason": compile_note or "未找到可用的 SpaceClaim DLL"}

    appdata = os.environ.get("APPDATA") or ""
    user_target = os.path.join(appdata, "SpaceClaim", "AddIns", "MeshKitScdmBridge")
    targets = [user_target]
    # 若有写入权限也顺便同步 ProgramData（无管理员权限时静默跳过，完全不影响用户目录生效）
    progdata = os.environ.get("ProgramData") or r"C:\ProgramData"
    targets.append(os.path.join(progdata, "SpaceClaim", "AddIns", "MeshKitScdmBridge"))

    deployed = []
    locked = False
    for idx, tdir in enumerate(targets):
        try:
            os.makedirs(tdir, exist_ok=True)
            dst_dll = os.path.join(tdir, "MeshKitScdmBridge.dll")
            dst_xml = os.path.join(tdir, "MeshKitScdmBridge.xml")
            try:
                shutil.copy2(dll_to_deploy, dst_dll)
            except PermissionError:
                if idx == 0 and os.path.isfile(dst_dll):
                    locked = True
                else:
                    continue
            if os.path.isfile(src_xml):
                shutil.copy2(src_xml, dst_xml)
            else:
                with open(dst_xml, "w", encoding="utf-8", newline="\n") as f:
                    f.write(SCDM_XML_CONTENT)
            deployed.append(tdir)
        except Exception:
            pass

    if built_dll:
        try:
            shutil.rmtree(os.path.dirname(built_dll), ignore_errors=True)
        except Exception:
            pass

    if not deployed:
        return {"status": "error", "reason": "SpaceClaim 插件目录写入失败"}

    detail = f"已部署到 {deployed[0]}" + ("（SpaceClaim 运行中，DLL 保留当前版本，清单已更新）" if locked else "")
    if compile_note:
        detail = f"{compile_note}；{detail}"
    return {
        "status": "configured",
        "detail": detail,
        "api_version": api_ver,
        "deployed_dirs": deployed,
    }


def uninstall_spaceclaim():
    removed = []
    appdata = os.environ.get("APPDATA") or ""
    progdata = os.environ.get("ProgramData") or r"C:\ProgramData"
    for d in (
        os.path.join(appdata, "SpaceClaim", "AddIns", "MeshKitScdmBridge"),
        os.path.join(progdata, "SpaceClaim", "AddIns", "MeshKitScdmBridge"),
    ):
        if os.path.isdir(d):
            try:
                shutil.rmtree(d, ignore_errors=True)
                removed.append(d)
            except Exception:
                pass
    return {"status": "removed" if removed else "skipped", "removed": removed}


def _register_act_default(act_base, ext_name="MeshKitBridge"):
    pref_dir = os.path.join(act_base, "preferences")
    os.makedirs(pref_dir, exist_ok=True)
    pref = os.path.join(pref_dir, "AppLauncher.xml")
    if os.path.isfile(pref):
        _backup_once(pref)
        try:
            tree = ET.parse(pref)
            root = tree.getroot()
        except Exception:
            root = ET.Element("preferences")
            tree = ET.ElementTree(root)
    else:
        root = ET.Element("preferences")
        ET.SubElement(root, "additionalFolders")
        ET.SubElement(root, "loadByDefaultExtensions")
        dbg = ET.SubElement(root, "debugMode")
        dbg.text = "false"
        tree = ET.ElementTree(root)

    node = root.find("loadByDefaultExtensions")
    if node is None:
        node = ET.SubElement(root, "loadByDefaultExtensions")
    existing = [e.text.strip() for e in node.findall("extension") if e.text]
    if ext_name not in existing:
        sub = ET.SubElement(node, "extension")
        sub.text = ext_name
    tree.write(pref, encoding="utf-8", xml_declaration=True)
    return True


def _remove_bak(path):
    bak = path + ".meshkit.bak"
    if os.path.isfile(bak):
        try:
            os.remove(bak)
            return True
        except Exception:
            pass
    return False


def _unregister_act_default(act_base, ext_name="MeshKitBridge"):
    pref = os.path.join(act_base, "preferences", "AppLauncher.xml")
    did = _remove_bak(pref)
    if not os.path.isfile(pref):
        return did
    try:
        tree = ET.parse(pref)
        root = tree.getroot()
        node = root.find("loadByDefaultExtensions")
        if node is not None:
            changed = False
            for el in list(node.findall("extension")):
                if (el.text or "").strip() == ext_name:
                    node.remove(el)
                    changed = True
            if changed:
                tree.write(pref, encoding="utf-8", xml_declaration=True)
                return True
    except Exception:
        pass
    return did


def setup_mechanical(root_dir, app_dir, ansys_info):
    """为所有检测到的 ANSYS 版本安装 Mechanical ACT 扩展 MeshKitBridge 并写入默认加载。"""
    src_dir = os.path.join(app_dir, "mech_addin")
    src_xml = os.path.join(src_dir, "MeshKitBridge.xml")
    src_py = os.path.join(src_dir, "main.py")
    if not (os.path.isfile(src_xml) and os.path.isfile(src_py)):
        return {"status": "error", "reason": "缺少 Mechanical 插件源文件"}

    versions = list(ansys_info["versions"])
    if not versions:
        return {"status": "skipped", "reason": "未检测到 ANSYS 安装目录"}

    appdata = os.environ.get("APPDATA") or ""
    raw_py = open(src_py, "rb").read()
    if not raw_py.startswith(codecs.BOM_UTF8):
        raw_py = codecs.BOM_UTF8 + raw_py

    installed_vers = []
    for ver in versions:
        try:
            act_base = os.path.join(appdata, "Ansys", ver, "ACT")
            ext_dir = os.path.join(act_base, "extensions")
            dst_folder = os.path.join(ext_dir, "MeshKitBridge")
            os.makedirs(dst_folder, exist_ok=True)
            shutil.copy2(src_xml, os.path.join(ext_dir, "MeshKitBridge.xml"))
            with open(os.path.join(dst_folder, "main.py"), "wb") as f:
                f.write(raw_py)
            with open(os.path.join(dst_folder, "meshkit_root.txt"), "w", encoding="utf-8") as f:
                f.write(os.path.abspath(root_dir) + "\n")
            _register_act_default(act_base, "MeshKitBridge")
            installed_vers.append(ver)
        except Exception:
            pass

    if not installed_vers:
        return {"status": "error", "reason": "Mechanical ACT 扩展安装失败"}

    return {
        "status": "configured",
        "detail": f"已为 {', '.join(installed_vers)} 自动安装 MeshKitBridge 并设为默认加载",
        "versions": installed_vers,
        "root": os.path.abspath(root_dir),
    }


def uninstall_mechanical():
    appdata = os.environ.get("APPDATA") or ""
    ansys_dir = os.path.join(appdata, "Ansys")
    removed = []
    if os.path.isdir(ansys_dir):
        for p in glob.glob(os.path.join(ansys_dir, "v[0-9][0-9][0-9]")):
            act_base = os.path.join(p, "ACT")
            ext_dir = os.path.join(act_base, "extensions")
            xml_p = os.path.join(ext_dir, "MeshKitBridge.xml")
            fld_p = os.path.join(ext_dir, "MeshKitBridge")
            did = False
            if os.path.isfile(xml_p):
                try:
                    os.remove(xml_p)
                    did = True
                except Exception:
                    pass
            if os.path.isdir(fld_p):
                shutil.rmtree(fld_p, ignore_errors=True)
                did = True
            if _unregister_act_default(act_base, "MeshKitBridge"):
                did = True
            if did:
                removed.append(os.path.basename(p))
    return {"status": "removed" if removed else "skipped", "versions": removed}


def _patch_fluent_bridge_paths(root_dir, app_dir):
    """将安装目录下的 app/fluent_bridge.scm 路径常量更新为本机真实安装目录（消除硬编码）。"""
    scm_path = os.path.join(app_dir, "fluent_bridge.scm")
    if not os.path.isfile(scm_path):
        return False, ""
    fwd_root = os.path.abspath(root_dir).replace("\\", "/").rstrip("/")
    with open(scm_path, "r", encoding="utf-8-sig", errors="replace") as f:
        txt = f.read()

    replacements = {
        "*meshkit-fl-root*": fwd_root,
        "*meshkit-fl-self*": f"{fwd_root}/app/fluent_bridge.scm",
        "*meshkit-fl-ipc*": f"{fwd_root}/app/ipc",
        "*meshkit-fl-state*": f"{fwd_root}/app/ipc/fluent_state.json",
        "*meshkit-fl-cmd*": f"{fwd_root}/app/ipc/fluent_cmd.scm",
        "*meshkit-fl-res*": f"{fwd_root}/app/ipc/fluent_res.json",
    }
    new_txt = txt
    for var, val in replacements.items():
        pat = re.compile(r'(\(define\s+' + re.escape(var) + r'\s+)"[^"]*"(\))')
        new_txt = pat.sub(r'\1"' + val + r'"\2', new_txt, count=1)

    if new_txt != txt:
        with open(scm_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_txt)
    return True, f"{fwd_root}/app/fluent_bridge.scm"


def setup_fluent(root_dir, app_dir, ansys_info):
    """更新 fluent_bridge.scm 路径并在 %USERPROFILE%\\.fluent 写入受保护的自动加载块。"""
    ok, scm_fwd = _patch_fluent_bridge_paths(root_dir, app_dir)
    if not ok:
        return {"status": "skipped", "reason": "未找到 app/fluent_bridge.scm"}

    if not ansys_info["versions"]:
        return {"status": "skipped", "reason": "未检测到 ANSYS Fluent 安装目录（已修正本地脚本路径）"}

    dot_fluent = os.path.join(os.path.expanduser("~"), ".fluent")
    existing = ""
    if os.path.isfile(dot_fluent):
        _backup_once(dot_fluent)
        with open(dot_fluent, "r", encoding="utf-8-sig", errors="replace") as f:
            existing = f.read()

    block = (
        f"{FLUENT_MARK_BEGIN}\n"
        f'(if (file-exists? "{scm_fwd}")\n'
        f'  (load "{scm_fwd}"))\n'
        f"{FLUENT_MARK_END}\n"
    )

    # 先清理已有新格式块或旧格式块
    pat_new = re.compile(
        re.escape(FLUENT_MARK_BEGIN) + r".*?" + re.escape(FLUENT_MARK_END) + r"\r?\n?",
        re.DOTALL,
    )
    pat_legacy = re.compile(
        r";;; MeshKit AI - ANSYS Fluent[^\n]*\r?\n(?:;;;[^\n]*\r?\n)*\(if \(file-exists\? \"[^\"]*fluent_bridge\.scm\"\)\r?\n\s*\(load \"[^\"]*fluent_bridge\.scm\"\)\)\r?\n?",
        re.DOTALL,
    )
    cleaned = pat_new.sub("", existing)
    cleaned = pat_legacy.sub("", cleaned)

    sep = "\n" if cleaned.strip() else ""
    new_txt = (cleaned.rstrip() + sep + ("\n" if sep else "") + block)
    with open(dot_fluent, "w", encoding="utf-8", newline="\n") as f:
        f.write(new_txt)

    return {
        "status": "configured",
        "detail": f"已修正脚本路径并写入 {dot_fluent} 自动启动加载",
        "dot_fluent": dot_fluent,
        "scm_path": scm_fwd,
    }


def uninstall_fluent():
    dot_fluent = os.path.join(os.path.expanduser("~"), ".fluent")
    did_bak = _remove_bak(dot_fluent)
    if not os.path.isfile(dot_fluent):
        return {"status": "removed" if did_bak else "skipped"}
    try:
        with open(dot_fluent, "r", encoding="utf-8-sig", errors="replace") as f:
            existing = f.read()
        pat_new = re.compile(
            r"\r?\n?" + re.escape(FLUENT_MARK_BEGIN) + r".*?" + re.escape(FLUENT_MARK_END) + r"\r?\n?",
            re.DOTALL,
        )
        pat_legacy = re.compile(
            r"\r?\n?;;; MeshKit AI - ANSYS Fluent[^\n]*\r?\n(?:;;;[^\n]*\r?\n)*\(if \(file-exists\? \"[^\"]*fluent_bridge\.scm\"\)\r?\n\s*\(load \"[^\"]*fluent_bridge\.scm\"\)\)\r?\n?",
            re.DOTALL,
        )
        cleaned = pat_legacy.sub("", pat_new.sub("", existing))
        if cleaned != existing:
            if cleaned.strip():
                with open(dot_fluent, "w", encoding="utf-8", newline="\n") as f:
                    f.write(cleaned.strip() + "\n")
            else:
                os.remove(dot_fluent)
            return {"status": "removed"}
    except Exception:
        pass
    return {"status": "removed" if did_bak else "skipped"}


def diagnose_mechanical(root_dir, app_dir=None):
    """诊断本机 Mechanical 自动连接失败的原因（版本、ACT 注册、中文路径、启动日志）并生成手动连接兜底命令"""
    root_dir = os.path.abspath(root_dir)
    app_dir = os.path.abspath(app_dir or os.path.join(root_dir, "app"))
    ansys_info = detect_ansys_installs()
    appdata = os.environ.get("APPDATA") or ""

    ver_checks = []
    for ver in ansys_info["versions"]:
        act_base = os.path.join(appdata, "Ansys", ver, "ACT")
        ext_xml = os.path.join(act_base, "extensions", "MeshKitBridge.xml")
        ext_py = os.path.join(act_base, "extensions", "MeshKitBridge", "main.py")
        root_txt = os.path.join(act_base, "extensions", "MeshKitBridge", "meshkit_root.txt")
        pref = os.path.join(act_base, "preferences", "AppLauncher.xml")
        in_default = False
        if os.path.isfile(pref):
            try:
                in_default = "MeshKitBridge" in open(pref, "r", encoding="utf-8", errors="replace").read()
            except Exception:
                pass
        root_val = ""
        if os.path.isfile(root_txt):
            try:
                root_val = open(root_txt, "r", encoding="utf-8-sig", errors="replace").read().strip()
            except Exception:
                pass
        ver_checks.append({
            "version": ver,
            "install_root": ansys_info["install_roots"].get(ver, ""),
            "xml_ok": os.path.isfile(ext_xml),
            "main_py_ok": os.path.isfile(ext_py),
            "in_default_load": in_default,
            "meshkit_root_txt": root_val,
            "root_matches": (os.path.normcase(root_val) == os.path.normcase(root_dir)) if root_val else False,
        })

    log_path = os.path.join(tempfile.gettempdir(), "meshkit_mech_addin.log")
    log_tail = []
    if os.path.isfile(log_path):
        try:
            log_tail = open(log_path, "r", encoding="utf-8", errors="replace").read().splitlines()[-15:]
        except Exception:
            pass

    agent_fwd = os.path.join(app_dir, "bridge_agent.py").replace("\\", "/")
    root_fwd = root_dir.replace("\\", "/")
    # 兼容 IronPython 2.7、CPython 3 与中文路径的一行手动连接命令
    manual_cmd = (
        f'import codecs; _ns = globals(); _ns["MESHKIT_ROOT_OVERRIDE"] = r"{root_fwd}"; '
        f'_b = open(r"{agent_fwd}", "rb").read(); '
        f'_b = _b[3:] if _b.startswith(codecs.BOM_UTF8) else _b; '
        f'exec(compile(_b, "bridge_agent.py", "exec"), _ns)'
    )

    hints = []
    if not ver_checks:
        hints.append("未检测到任何 ANSYS 安装版本（请确认已安装 ANSYS 且路径/环境变量 AWP_ROOT* 有效）。")
    else:
        if not any(v["xml_ok"] and v["main_py_ok"] and v["in_default_load"] for v in ver_checks):
            hints.append("检测到 ANSYS 版本，但 MeshKitBridge ACT 扩展未完整注册或未设为默认加载，点击「重新自动安装 ANSYS 插件」后重启 Mechanical 即可。")
        if any(v["meshkit_root_txt"] and not v["root_matches"] for v in ver_checks):
            hints.append("ACT 插件里的 meshkit_root.txt 指向了旧目录，点击「重新自动安装 ANSYS 插件」更新为当前目录后重启 Mechanical。")
    if any("Traceback" in ln or "ERROR" in ln or "UnicodeEncodeError" in ln for ln in log_tail):
        hints.append("meshkit_mech_addin.log 中存在启动报错（常见于旧版中文路径编码问题），已在新版修复；重装插件并重启 Mechanical 即可恢复。")
    if not log_tail:
        hints.append("尚未生成 meshkit_mech_addin.log，说明 Mechanical 尚未加载 MeshKitBridge 扩展：请在 Workbench「扩展 → 管理扩展」勾选 MeshKitBridge（设为默认加载）后重启 Mechanical，或在 Mechanical 的 Automation → Scripting 直接粘贴下方一行手动连接命令运行。")

    return {
        "ok": True,
        "root_dir": root_dir,
        "has_non_ascii_path": any(ord(ch) > 127 for ch in root_dir),
        "ansys_versions": ansys_info["versions"],
        "version_checks": ver_checks,
        "addin_log_path": log_path,
        "addin_log_tail": log_tail,
        "manual_connect_cmd": manual_cmd,
        "hints": hints,
    }


def run_all(root_dir, app_dir=None, uninstall=False):
    root_dir = os.path.abspath(root_dir)
    app_dir = os.path.abspath(app_dir or os.path.join(root_dir, "app"))

    if uninstall:
        return {
            "ok": True,
            "action": "uninstall",
            "timestamp": time.time(),
            "spaceclaim": uninstall_spaceclaim(),
            "mechanical": uninstall_mechanical(),
            "fluent": uninstall_fluent(),
        }

    ansys_info = detect_ansys_installs()
    scdm = setup_spaceclaim(app_dir, ansys_info)
    mech = setup_mechanical(root_dir, app_dir, ansys_info)
    fl = setup_fluent(root_dir, app_dir, ansys_info)

    configured = []
    if scdm.get("status") == "configured":
        configured.append("SpaceClaim 插件")
    if mech.get("status") == "configured":
        configured.append("Mechanical 插件")
    if fl.get("status") == "configured":
        configured.append("Fluent 自动桥接")

    summary = (
        ("ANSYS 已自动配置：" + "、".join(configured))
        if configured
        else "未检测到本机 ANSYS（装完 ANSYS 后可在 MeshKit 网页一键补装插件）"
    )
    res = {
        "ok": True,
        "action": "install",
        "timestamp": time.time(),
        "ansys_versions": ansys_info["versions"],
        "summary": summary,
        "configured": configured,
        "spaceclaim": scdm,
        "mechanical": mech,
        "fluent": fl,
    }
    try:
        ipc_dir = os.path.join(app_dir, "ipc")
        os.makedirs(ipc_dir, exist_ok=True)
        with open(os.path.join(ipc_dir, "ansys_setup_report.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return res


def main():
    parser = argparse.ArgumentParser(description="MeshKit AI 安装/卸载自动配置 ANSYS 三端插件")
    default_app = os.path.dirname(os.path.abspath(__file__))
    default_root = os.path.dirname(default_app)
    parser.add_argument("--root-dir", default=default_root)
    parser.add_argument("--app-dir", default=default_app)
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()

    res = run_all(args.root_dir, app_dir=args.app_dir, uninstall=args.uninstall)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
