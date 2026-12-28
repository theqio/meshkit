# -*- coding: utf-8 -*-
"""
setup_ai_integrations.py —— MeshKit AI 安装/卸载自动配置脚本
在安装 MeshKit_AI_Setup.exe 时（或通过 API 手动触发）自动检测目标电脑已安装的 AI 客户端，
按需、幂等、无损地自动配置双向直连与 MCP 接入：
  1. DeepSeek Harness：自动安装原生 Cordis 插件 dsh-plugin-meshkit-relay 到 ~/.dsh/profiles/desktop
  2. Antigravity：自动写入全局 MCP 配置 ~/.gemini/config/mcp_config.json (meshkit-ai -> http://127.0.0.1:8765/mcp)
  3. Codex（CLI / Desktop / VS Code 扩展）：若检测到已安装，自动写入 ~/.codex/config.toml 的 [mcp_servers.meshkit-ai]
支持 `--uninstall` 参数在卸载 MeshKit 时干净移除上述配置项（保留用户其他已有配置）。
"""
import argparse
import glob
import json
import os
import re
import shutil
import sys
import time


MCP_URL_DEFAULT = "http://127.0.0.1:8765/mcp"

OPERATOR_SKILL_MD = """---
name: meshkit-ai-operator
description: DeepSeek-optimized direct operator manual for MeshKit AI (http://127.0.0.1:8765) covering all 40 APIs across 3D Viewer, SpaceClaim, Materials/Rename/Group, Contacts, Mesh, Solve/Auto-Fix, Fluent, Report, and Mechanical connection troubleshooting.
---

# MeshKit AI 全流程操作速查手册（DeepSeek 精准调优版）

当你收到用户关于 ANSYS SpaceClaim、Mechanical、Fluent、接触、网格、求解报错、截云图或生成 Word 报告的指令时，直接调用精确工具名执行，严禁让用户手动执行 `curl` 或手写脚本，严禁编造任何未从工具返回的数据。

## 1. 调用方式（任选其一）
- **MCP / DeepSeek Harness 原生工具**：直接按精确工具名调用（共 40 个已预注册工具），不确定时先调用 `meshkit_playbook`。
- **DeepSeek Harness 通用执行器**：调用 `meshkit_exec(tool="<精确工具名>", args={...})`（内置别名自动纠偏与参数容错）。
- **HTTP REST 直调**：`POST http://127.0.0.1:8765/api/v1/tools/<工具名>`（JSON Body 为参数字典）。

## 2. 按步骤路由（全部 47 个精确工具名）
- **0. 状态、3D 视口与连接排查**：`meshkit_playbook`、`meshkit_status`、`mech_diagnose_connection`、`meshkit_set_mode`、`meshkit_open_3d_viewer`、`meshkit_3d_set_aside`、`meshkit_ai_inbox`、`meshkit_ai_reply`
- **1. SpaceClaim 认结构 / 查方位 / 高亮 / 删除 / 开孔 / 改模**：`scdm_spatial_map`、`scdm_find_parts`、`scdm_highlight_parts`、`scdm_suppress_parts`、`scdm_diagnose_geometry`、`scdm_modify_geometry`、`scdm_edit_body`、`scdm_get_status`、`scdm_get_memory`、`scdm_get_feedback`
- **2. 材料库与重命名分组**：`mech_list_bodies`、`mech_auto_scan_groups`、`mech_apply_rename_group`、`mech_move_body_group`、`mech_list_materials`、`mech_set_body_materials`
- **3. 接触关系分析与补建**：`mech_analyze_contacts`、`mech_modify_contacts`、`mech_focus_entity`
- **4. 网格化与质量检查**：`mech_refresh_geometry`、`mech_get_mesh_status`、`mech_apply_mesh_settings`、`mech_generate_mesh`、`mech_analyze_mesh_errors`、`mech_tank_fluid_quality`
- **5. 求解监控、排错与自动修复**：`solve_list_instances`、`solve_monitor`、`solve_locate_errors`、`solve_focus_location`、`solve_apply_fixes`
- **6. Fluent 流体配置与指标**：`fluent_get_config`、`fluent_apply_step`、`fluent_get_metrics`
- **7. 截图分析与 Word 报告**：`report_list_schemes`、`report_collect_case_summary`、`report_extract_pure_steel_shell`、`report_export_images`、`report_extract_red_zones`、`report_generate_word`

## 3. 高频调用样例（可直接套用）
- 批量改材料：`mech_set_body_materials({"material":"Q355","bodies":["底纵梁_1","底纵梁_2"]})`
- 删除重复接触：`mech_modify_contacts({"action":"delete","oids":[1024,1025]})`
- 求解排错与修复：`solve_locate_errors({"pid":12345})` → `solve_apply_fixes({"pid":12345,"fixes":[{"type":"weak_springs","value":"On"}]})`
- 动态许用应力出报告：`report_extract_red_zones({"material_name":"Q355","yield_mpa":355,"safety_factor":1.25})` → `report_generate_word({"solver_type":"mechanical","material_name":"Q355","yield_mpa":355,"safety_factor":1.25})`

## 4. 工程与安全铁律
1. **Mechanical 识别不到时**：先调用 `mech_diagnose_connection`，读取检测到的 ANSYS 版本、ACT 插件状态与应急连接命令。
2. **多 Mechanical 窗口安全**：先调 `solve_list_instances`，绝不向 `is_solving=true` 的正在求解窗口下发写操作（仅允许 `solve_monitor`）。
3. **动态许用应力**：`allowable_mpa = yield_mpa / safety_factor`（如 Q235/1.25=188，Q355/1.25=284），严禁写死 188。
4. **集装箱简化原则**：角件无论在哪必须单独成组保留；优先抑制电气/管路/风机门锁/紧固件/胶垫/次级小支架。
5. **先查后改 + 报错自纠**：删除接触/改材料/修复求解前先查真实 ID；工具返回 `expected_schema` 时按 schema 修正参数重试。
"""


def _write_operator_skill(skill_root):
    """在指定 AI 客户端的 skills 目录写入 meshkit-ai-operator/SKILL.md。"""
    try:
        target_dir = os.path.join(skill_root, "meshkit-ai-operator")
        os.makedirs(target_dir, exist_ok=True)
        with open(os.path.join(target_dir, "SKILL.md"), "w", encoding="utf-8", newline="\n") as f:
            f.write(OPERATOR_SKILL_MD)
        return os.path.join(target_dir, "SKILL.md")
    except Exception:
        return ""


def _remove_operator_skill(skill_root):
    target_dir = os.path.join(skill_root, "meshkit-ai-operator")
    if os.path.isdir(target_dir):
        shutil.rmtree(target_dir, ignore_errors=True)
        return True
    return False


def _backup_once(path):
    if os.path.isfile(path):
        bak = path + ".meshkit.bak"
        if not os.path.isfile(bak):
            try:
                shutil.copy2(path, bak)
            except Exception:
                pass


def find_codex_binary():
    """在 Windows 常见位置与 IDE 扩展目录中查找 codex CLI / 内置可执行文件。"""
    for name in ("codex", "codex.cmd", "codex.exe"):
        p = shutil.which(name)
        if p and os.path.isfile(p):
            return p
    home = os.path.expanduser("~")
    appdata = os.environ.get("APPDATA") or ""
    local = os.environ.get("LOCALAPPDATA") or ""
    cands = [
        os.path.join(appdata, "npm", "codex.cmd"),
        os.path.join(appdata, "npm", "codex.exe"),
        os.path.join(local, "pnpm", "codex.cmd"),
        os.path.join(local, "pnpm", "codex.exe"),
        os.path.join(home, "Programs", "nodejs", "codex.cmd"),
        os.path.join(home, ".codex", "bin", "codex.exe"),
        os.path.join(home, ".local", "bin", "codex.exe"),
        os.path.join(home, "scoop", "shims", "codex.exe"),
        os.path.join(home, ".cargo", "bin", "codex.exe"),
    ]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    # 检测 VS Code / Antigravity / Cursor / Windsurf 的 OpenAI Codex 扩展内置二进制
    for ext_root in (
        os.path.join(home, ".vscode", "extensions"),
        os.path.join(home, ".antigravity", "extensions"),
        os.path.join(home, ".cursor", "extensions"),
        os.path.join(home, ".windsurf", "extensions"),
    ):
        if os.path.isdir(ext_root):
            for pat in (
                os.path.join(ext_root, "openai.chatgpt-*", "bin", "windows-*", "codex.exe"),
                os.path.join(ext_root, "openai.codex-*", "bin", "windows-*", "codex.exe"),
            ):
                hits = sorted(glob.glob(pat), reverse=True)
                for h in hits:
                    if os.path.isfile(h):
                        return h
    return ""


def setup_deepseek_harness(app_dir):
    """自动安装 dsh-plugin-meshkit-relay 到 DeepSeek Harness desktop profile，
    并写入 package.json（dependencies + dsh.profile.bundles）使其直接显示在 DSH 插件管理页并支持热开关。"""
    home = os.path.expanduser("~")
    prof_dir = os.path.join(home, ".dsh", "profiles", "desktop")
    if not os.path.isdir(prof_dir):
        return {"status": "skipped", "reason": "未检测到 DeepSeek Harness (~/.dsh/profiles/desktop)"}

    src_dir = os.path.join(app_dir, "dsh_plugin")
    if not os.path.isfile(os.path.join(src_dir, "index.mjs")):
        return {"status": "error", "reason": f"缺少插件源文件: {src_dir}"}

    # 1. 部署到 local-plugins/ 与 node_modules/（含 skill/SKILL.md，支持离线本地依赖且 pnpm 后续装其他插件不报错）
    local_dir = os.path.join(prof_dir, "local-plugins", "dsh-plugin-meshkit-relay")
    nm_dir = os.path.join(prof_dir, "node_modules", "dsh-plugin-meshkit-relay")
    for target_dir in (local_dir, nm_dir):
        os.makedirs(target_dir, exist_ok=True)
        for fname in ("package.json", "cordis.patch.yml", "index.mjs"):
            sp = os.path.join(src_dir, fname)
            if os.path.isfile(sp):
                shutil.copy2(sp, os.path.join(target_dir, fname))
        src_skill_dir = os.path.join(src_dir, "skill")
        if os.path.isdir(src_skill_dir):
            dst_skill_dir = os.path.join(target_dir, "skill")
            os.makedirs(dst_skill_dir, exist_ok=True)
            for sf in os.listdir(src_skill_dir):
                sp = os.path.join(src_skill_dir, sf)
                if os.path.isfile(sp):
                    shutil.copy2(sp, os.path.join(dst_skill_dir, sf))

    # 2. 注册到 ~/.dsh/profiles/desktop/package.json（DSH 插件页据此渲染卡片与启停开关）
    pkg_path = os.path.join(prof_dir, "package.json")
    pkg_updated = False
    if os.path.isfile(pkg_path):
        _backup_once(pkg_path)
        try:
            with open(pkg_path, "r", encoding="utf-8-sig") as f:
                pkg = json.load(f)
            if isinstance(pkg, dict):
                deps = pkg.get("dependencies")
                if not isinstance(deps, dict):
                    deps = {}
                    pkg["dependencies"] = deps
                deps["dsh-plugin-meshkit-relay"] = "file:./local-plugins/dsh-plugin-meshkit-relay"

                dsh_obj = pkg.get("dsh")
                if not isinstance(dsh_obj, dict):
                    dsh_obj = {}
                    pkg["dsh"] = dsh_obj
                prof_obj = dsh_obj.get("profile")
                if not isinstance(prof_obj, dict):
                    prof_obj = {}
                    dsh_obj["profile"] = prof_obj
                bundles = prof_obj.get("bundles")
                if not isinstance(bundles, list):
                    bundles = []
                    prof_obj["bundles"] = bundles
                if "dsh-plugin-meshkit-relay" not in bundles:
                    bundles.append("dsh-plugin-meshkit-relay")

                tmp = pkg_path + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    json.dump(pkg, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp, pkg_path)
                pkg_updated = True
        except Exception:
            pkg_updated = False

    # 3. 若已注册到 package.json bundles，清理旧版写入用户 cordis.patch.yml 的 - insert 块，
    #    改由插件自身 cordis.patch.yml 挂载，确保插件页的禁用/启用开关直接生效
    patch_path = os.path.join(prof_dir, "cordis.patch.yml")
    if pkg_updated and os.path.isfile(patch_path):
        try:
            with open(patch_path, "r", encoding="utf-8", errors="replace") as f:
                existing = f.read()
            cleaned = re.sub(
                r'\r?\n?- insert:\r?\n\s+- id:\s*meshkit-relay\r?\n\s+name:\s*["\']?dsh-plugin-meshkit-relay["\']?\r?\n?',
                "\n",
                existing,
            )
            if cleaned != existing:
                with open(patch_path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(cleaned.rstrip("\r\n") + "\n")
        except Exception:
            pass
    elif not pkg_updated:
        # 兜底：若目标机无 package.json，仍按旧方式写入 cordis.patch.yml
        existing = ""
        if os.path.isfile(patch_path):
            _backup_once(patch_path)
            with open(patch_path, "r", encoding="utf-8", errors="replace") as f:
                existing = f.read()
        if "dsh-plugin-meshkit-relay" not in existing:
            block = (
                '\n- insert:\n'
                '    - id: meshkit-relay\n'
                '      name: "dsh-plugin-meshkit-relay"\n'
            )
            new_txt = (existing.rstrip("\r\n") + block) if existing.strip() else block.lstrip("\n")
            with open(patch_path, "w", encoding="utf-8", newline="\n") as f:
                f.write(new_txt)

    skill_path = _write_operator_skill(os.path.join(prof_dir, "skills"))

    return {
        "status": "configured",
        "detail": "已自动安装 dsh-plugin-meshkit-relay v2.2.0 标准插件（含 SpaceClaim 空间识图/删除/开孔/改模 + DeepSeek 专属技能包 + 47 工具别名自纠）",
        "plugin_dir": nm_dir,
        "local_dir": local_dir,
        "package_json": pkg_path if pkg_updated else "",
        "patch_path": patch_path,
        "skill_path": skill_path,
    }


def _remove_bak(path):
    bak = path + ".meshkit.bak"
    if os.path.isfile(bak):
        try:
            os.remove(bak)
            return True
        except Exception:
            pass
    return False


def uninstall_deepseek_harness():
    home = os.path.expanduser("~")
    prof_dir = os.path.join(home, ".dsh", "profiles", "desktop")
    if not os.path.isdir(prof_dir):
        return {"status": "skipped"}

    # 1. 从 package.json 移除 dependencies 与 dsh.profile.bundles 注册
    pkg_path = os.path.join(prof_dir, "package.json")
    _remove_bak(pkg_path)
    if os.path.isfile(pkg_path):
        try:
            with open(pkg_path, "r", encoding="utf-8-sig") as f:
                pkg = json.load(f)
            changed = False
            if isinstance(pkg, dict):
                deps = pkg.get("dependencies")
                if isinstance(deps, dict) and "dsh-plugin-meshkit-relay" in deps:
                    del deps["dsh-plugin-meshkit-relay"]
                    changed = True
                bundles = (pkg.get("dsh") or {}).get("profile", {}).get("bundles")
                if isinstance(bundles, list) and "dsh-plugin-meshkit-relay" in bundles:
                    bundles[:] = [b for b in bundles if b != "dsh-plugin-meshkit-relay"]
                    changed = True
            if changed:
                tmp = pkg_path + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    json.dump(pkg, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp, pkg_path)
        except Exception:
            pass

    # 2. 清理 cordis.patch.yml 中可能残留的 insert 或 disabled 开关项
    patch_path = os.path.join(prof_dir, "cordis.patch.yml")
    _remove_bak(patch_path)
    if os.path.isfile(patch_path):
        try:
            with open(patch_path, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read()
            cleaned = re.sub(
                r'\r?\n?- insert:\r?\n\s+- id:\s*meshkit-relay\r?\n\s+name:\s*["\']?dsh-plugin-meshkit-relay["\']?\r?\n?',
                "\n",
                txt,
            )
            cleaned = re.sub(
                r'\r?\n?- id:\s*meshkit-relay\r?\n(?:\s+[^\r\n]+\r?\n?)*',
                "\n",
                cleaned,
            )
            if cleaned != txt:
                if cleaned.strip():
                    with open(patch_path, "w", encoding="utf-8", newline="\n") as f:
                        f.write(cleaned.lstrip("\n"))
                else:
                    os.remove(patch_path)
        except Exception:
            pass

    for d in (
        os.path.join(prof_dir, "node_modules", "dsh-plugin-meshkit-relay"),
        os.path.join(prof_dir, "local-plugins", "dsh-plugin-meshkit-relay"),
    ):
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
    _remove_operator_skill(os.path.join(prof_dir, "skills"))
    return {"status": "removed"}


def setup_antigravity(app_dir=None, mcp_url=MCP_URL_DEFAULT):
    """自动安装 Antigravity 官方标准插件 ~/.gemini/config/plugins/meshkit-ai/
    （内含 plugin.json、mcp_config.json、skills、rules、logo），支持在 Antigravity 插件管理页一键查看与启停。"""
    home = os.path.expanduser("~")
    agy_root = os.path.join(home, ".gemini", "antigravity")
    agy_exe = os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs", "antigravity")
    if not (os.path.isdir(agy_root) or os.path.isdir(agy_exe)):
        return {"status": "skipped", "reason": "未检测到 Antigravity"}

    plugin_dir = os.path.join(home, ".gemini", "config", "plugins", "meshkit-ai")
    src_plugin = os.path.join(app_dir, "agy_plugin") if app_dir else ""
    if src_plugin and os.path.isdir(src_plugin):
        if os.path.isdir(plugin_dir):
            shutil.rmtree(plugin_dir, ignore_errors=True)
        shutil.copytree(src_plugin, plugin_dir)
    else:
        os.makedirs(plugin_dir, exist_ok=True)
        with open(os.path.join(plugin_dir, "plugin.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump({
                "name": "meshkit-ai",
                "displayName": "MeshKit AI",
                "version": "2.0.0",
                "description": "ANSYS SpaceClaim / Mechanical / Fluent 全流程 CAE 自动化工作台插件，内置 38 个本地 MCP 工程工具与 7 步速查技能。",
                "author": "MeshKit AI",
            }, f, ensure_ascii=False, indent=2)
            f.write("\n")
        _write_operator_skill(os.path.join(plugin_dir, "skills"))

    # 写入插件专属 mcp_config.json（关闭插件即自动停用 MCP）
    mcp_path = os.path.join(plugin_dir, "mcp_config.json")
    with open(mcp_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"mcpServers": {"meshkit-ai": {"url": mcp_url}}}, f, ensure_ascii=False, indent=2)
        f.write("\n")

    # 清理旧版散落在全局 mcp_config.json 与全局 skills 中的重复项，确保插件开关拥有唯一控制权
    loose_mcp = os.path.join(home, ".gemini", "config", "mcp_config.json")
    if os.path.isfile(loose_mcp):
        try:
            with open(loose_mcp, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict) and "meshkit-ai" in data["mcpServers"]:
                _backup_once(loose_mcp)
                del data["mcpServers"]["meshkit-ai"]
                tmp = loose_mcp + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp, loose_mcp)
        except Exception:
            pass
    _remove_operator_skill(os.path.join(home, ".gemini", "antigravity", "skills"))

    return {
        "status": "configured",
        "detail": f"已安装 Antigravity 标准插件 meshkit-ai（MCP {mcp_url} + 技能 + 规则，可在插件页一键启停）",
        "plugin_dir": plugin_dir,
        "mcp_config": mcp_path,
    }


def uninstall_antigravity():
    home = os.path.expanduser("~")
    did_any = False
    plugin_dir = os.path.join(home, ".gemini", "config", "plugins", "meshkit-ai")
    if os.path.isdir(plugin_dir):
        shutil.rmtree(plugin_dir, ignore_errors=True)
        did_any = True
    cfg_path = os.path.join(home, ".gemini", "config", "mcp_config.json")
    did_bak = _remove_bak(cfg_path)
    did_skill = _remove_operator_skill(os.path.join(home, ".gemini", "antigravity", "skills"))
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("mcpServers"), dict) and "meshkit-ai" in data["mcpServers"]:
                del data["mcpServers"]["meshkit-ai"]
                tmp = cfg_path + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp, cfg_path)
                did_any = True
        except Exception:
            pass
    return {"status": "removed" if (did_any or did_bak or did_skill) else "skipped"}


def setup_codex(mcp_url=MCP_URL_DEFAULT):
    """若目标电脑已安装 Codex，自动写入 ~/.codex/config.toml 的 [mcp_servers.meshkit-ai]。"""
    home = os.path.expanduser("~")
    codex_dir = os.path.join(home, ".codex")
    codex_bin = find_codex_binary()
    if not (codex_bin or os.path.isdir(codex_dir)):
        return {"status": "skipped", "reason": "未检测到 Codex（后续安装 Codex CLI 后可自动识别直连）"}

    os.makedirs(codex_dir, exist_ok=True)
    cfg_path = os.path.join(codex_dir, "config.toml")
    existing = ""
    if os.path.isfile(cfg_path):
        _backup_once(cfg_path)
        with open(cfg_path, "r", encoding="utf-8-sig", errors="replace") as f:
            existing = f.read()

    section = f'[mcp_servers.meshkit-ai]\nurl = "{mcp_url}"\n'
    pat = re.compile(r'(?ms)^\[mcp_servers\.["\']?meshkit-ai["\']?\]\s*\n.*?(?=^\[|\Z)')
    if pat.search(existing):
        new_txt = pat.sub(section + "\n", existing)
    else:
        sep = "\n\n" if existing.strip() else ""
        new_txt = existing.rstrip() + sep + section

    with open(cfg_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(new_txt)
    skill_path = _write_operator_skill(os.path.join(codex_dir, "skills"))

    return {
        "status": "configured",
        "detail": f"已自动配置 Codex MCP ({mcp_url})" + (f" · CLI: {codex_bin}" if codex_bin else ""),
        "codex_bin": codex_bin,
        "config_path": cfg_path,
        "skill_path": skill_path,
    }


def uninstall_codex():
    codex_dir = os.path.join(os.path.expanduser("~"), ".codex")
    cfg_path = os.path.join(codex_dir, "config.toml")
    did_bak = _remove_bak(cfg_path)
    did_skill = _remove_operator_skill(os.path.join(codex_dir, "skills"))
    if not os.path.isfile(cfg_path):
        return {"status": "removed" if (did_bak or did_skill) else "skipped"}
    try:
        with open(cfg_path, "r", encoding="utf-8-sig", errors="replace") as f:
            existing = f.read()
        pat = re.compile(r'(?ms)\r?\n?^\[mcp_servers\.["\']?meshkit-ai["\']?\]\s*\n.*?(?=^\[|\Z)')
        cleaned = pat.sub("", existing)
        if cleaned != existing:
            if cleaned.strip():
                with open(cfg_path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(cleaned.strip() + "\n")
            else:
                os.remove(cfg_path)
            return {"status": "removed"}
    except Exception:
        pass
    return {"status": "removed" if did_bak else "skipped"}


def run_all(app_dir, mcp_url=MCP_URL_DEFAULT, uninstall=False):
    if uninstall:
        res = {
            "ok": True,
            "action": "uninstall",
            "timestamp": time.time(),
            "deepseek_harness": uninstall_deepseek_harness(),
            "antigravity": uninstall_antigravity(),
            "codex": uninstall_codex(),
        }
        return res

    dsh = setup_deepseek_harness(app_dir)
    agy = setup_antigravity(app_dir=app_dir, mcp_url=mcp_url)
    cdx = setup_codex(mcp_url=mcp_url)

    configured = []
    if agy.get("status") == "configured":
        configured.append("Antigravity 插件")
    if dsh.get("status") == "configured":
        configured.append("DeepSeek Harness 插件")
    if cdx.get("status") == "configured":
        configured.append("Codex MCP")

    summary = (
        ("已自动配置：" + "、".join(configured))
        if configured
        else "未检测到本地 AI 客户端（后续安装后可在悬浮窗一键配置）"
    )
    res = {
        "ok": True,
        "action": "install",
        "timestamp": time.time(),
        "summary": summary,
        "configured": configured,
        "antigravity": agy,
        "deepseek_harness": dsh,
        "codex": cdx,
    }

    try:
        ipc_dir = os.path.join(app_dir, "ipc")
        os.makedirs(ipc_dir, exist_ok=True)
        with open(os.path.join(ipc_dir, "ai_setup_report.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return res


def main():
    parser = argparse.ArgumentParser(description="MeshKit AI 安装/卸载自动配置三端 AI 互通")
    parser.add_argument("--app-dir", default=os.path.dirname(os.path.abspath(__file__)))
    parser.add_argument("--mcp-url", default=MCP_URL_DEFAULT)
    parser.add_argument("--uninstall", action="store_true")
    args = parser.parse_args()

    res = run_all(args.app_dir, mcp_url=args.mcp_url, uninstall=args.uninstall)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
