# -*- coding: utf-8 -*-
r"""install_mech_addin.py —— 一键安装 Mechanical 原生自动桥接 ACT 扩展（MeshKitBridge）

安装标准 ANSYS ACT 目录结构：
  %APPDATA%\Ansys\v221\ACT\extensions\
    ├── MeshKitBridge.xml          （扩展清单，与同名目录同级）
    └── MeshKitBridge\
          ├── main.py              （IronPython 2.7 启动回调脚本，UTF-8 with BOM）
          └── meshkit_root.txt     （记录当前 MeshKit 安装根目录，不写死路径）

同时将 MeshKitBridge 写入 ACT preferences 的 <loadByDefaultExtensions>，
并确保 ACTPreferences.xml 包含该扩展目录。
"""
import codecs
import os
import shutil
import xml.etree.ElementTree as ET

EXT_NAME = "MeshKitBridge"


def _here():
    return os.path.dirname(os.path.abspath(__file__))


def _default_root():
    env = os.environ.get("MESHKIT_ROOT")
    if env and os.path.isfile(os.path.join(env, "app", "bridge_agent.py")):
        return env
    cand = os.path.dirname(os.path.dirname(_here()))
    if os.path.isfile(os.path.join(cand, "app", "bridge_agent.py")):
        return cand
    return cand


def _act_base(ver="v221"):
    appdata = os.environ.get("APPDATA") or ""
    return os.path.join(appdata, "Ansys", ver, "ACT")


def status(ver="v221"):
    base = _act_base(ver)
    ext_dir = os.path.join(base, "extensions")
    xml_path = os.path.join(ext_dir, EXT_NAME + ".xml")
    main_path = os.path.join(ext_dir, EXT_NAME, "main.py")
    root_txt = os.path.join(ext_dir, EXT_NAME, "meshkit_root.txt")
    installed = os.path.isfile(xml_path) and os.path.isfile(main_path)
    root_val = ""
    if os.path.isfile(root_txt):
        try:
            with open(root_txt, "r", encoding="utf-8-sig") as f:
                root_val = f.read().strip()
        except Exception:
            pass
    log_path = os.path.join(os.environ.get("TEMP") or os.environ.get("TMP") or "", "meshkit_mech_addin.log")
    log_tail = []
    if log_path and os.path.isfile(log_path):
        try:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                log_tail = [ln.rstrip() for ln in f.readlines()[-10:]]
        except Exception:
            pass
    return {
        "ok": True,
        "installed": installed,
        "name": EXT_NAME,
        "xml_path": xml_path,
        "main_path": main_path,
        "root": root_val,
        "log_tail": log_tail,
    }


def _register_default_load(base):
    """把 MeshKitBridge 写入 AppLauncher.xml 的 <loadByDefaultExtensions>（不存在时自动创建）"""
    pref_dir = os.path.join(base, "preferences")
    os.makedirs(pref_dir, exist_ok=True)
    pref = os.path.join(pref_dir, "AppLauncher.xml")
    try:
        if os.path.isfile(pref):
            tree = ET.parse(pref)
            root = tree.getroot()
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
        if EXT_NAME not in existing:
            sub = ET.SubElement(node, "extension")
            sub.text = EXT_NAME
        tree.write(pref, encoding="utf-8", xml_declaration=True)
        return True
    except Exception:
        return False


def install(root_dir=None, ver="v221"):
    src_dir = _here()
    src_xml = os.path.join(src_dir, EXT_NAME + ".xml")
    src_py = os.path.join(src_dir, "main.py")
    if not (os.path.isfile(src_xml) and os.path.isfile(src_py)):
        return {"ok": False, "error": "缺少扩展源文件（MeshKitBridge.xml / main.py）"}

    root_dir = os.path.abspath(root_dir or _default_root())
    base = _act_base(ver)
    ext_dir = os.path.join(base, "extensions")
    dst_folder = os.path.join(ext_dir, EXT_NAME)
    dst_xml = os.path.join(ext_dir, EXT_NAME + ".xml")
    dst_py = os.path.join(dst_folder, "main.py")
    dst_root = os.path.join(dst_folder, "meshkit_root.txt")

    os.makedirs(dst_folder, exist_ok=True)
    shutil.copy2(src_xml, dst_xml)
    # 确保 main.py 以 UTF-8 with BOM 保存（IronPython 2.7 规范）
    raw = open(src_py, "rb").read()
    if not raw.startswith(codecs.BOM_UTF8):
        raw = codecs.BOM_UTF8 + raw
    with open(dst_py, "wb") as f:
        f.write(raw)
    with open(dst_root, "w", encoding="utf-8") as f:
        f.write(root_dir + "\n")

    reg_ok = _register_default_load(base)
    return {
        "ok": True,
        "installed": True,
        "name": EXT_NAME,
        "xml_path": dst_xml,
        "main_path": dst_py,
        "root": root_dir,
        "registered_default": reg_ok,
        "message": (
            "已安装 Mechanical 自动连接插件（MeshKitBridge）。"
            "首次启用请在 Workbench 菜单 Extensions → Manage Extensions "
            "勾选 MeshKitBridge 并勾上 Load as default，之后每次打开 Mechanical 会自动连接。"
        ),
    }


if __name__ == "__main__":
    import json
    print(json.dumps(install(), ensure_ascii=False, indent=2))
