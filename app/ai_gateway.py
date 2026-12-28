# -*- coding: utf-8 -*-
"""
ai_gateway.py —— MeshKit AI 统一 AI 外部对接网关（仅 Python 标准库）

提供两大能力：
1. 对外暴露标准 AI 工具接口（供 Cursor / Claude / Windsurf / Cherry Studio / Antigravity / Dify / Coze / n8n 等接入）：
   - 标准 MCP 协议（HTTP JSON-RPC 2.0: POST /mcp，以及配套 Stdio 适配器 app/meshkit_mcp_stdio.py）
   - 标准 OpenAPI 3.1 规范（GET /openapi.json）与统一 REST 工具入口（POST /api/v1/tools/<name>）
   - 全流程 17 个结构化工具，覆盖 SpaceClaim 模型体检、Geometry 重命名分组、接触关系体检、网格划分、Fluent 设置
2. 对内统一多平台大模型接口（OpenAI 兼容协议）：
   - 预设 DeepSeek / 通义千问 Qwen / 智谱 GLM / Kimi / 硅基流动 / OpenAI / Gemini / 本地 Ollama / 自定义
   - 提供实时连通性测试 test_llm_connection()
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional


MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "meshkit-ai"
SERVER_VERSION = "2.1.0"

VIEWER3D_APP_URI = "ui://meshkit/viewer3d.html"
VIEWER3D_RESOURCE_META: Dict[str, Any] = {
    "ui": {
        "prefersBorder": False,
        "csp": {
            "connectDomains": ["http://127.0.0.1:8765", "http://localhost:8765"],
        },
    }
}
VIEWER3D_TOOL_META: Dict[str, Any] = {
    "ui": {
        "resourceUri": VIEWER3D_APP_URI,
    },
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "MeshKit 3D 视口", "hideFloatingComposer": True},
            {"type": "global", "title": "MeshKit 3D 视口"},
        ]
    },
}


VIEWER3D_APP_ONLY_META: Dict[str, Any] = {
    "ui": {
        "visibility": ["app"],
    }
}


def _read_viewer3d_html() -> str:
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "mcp_viewer3d.html")
    if os.path.isfile(html_path):
        with open(html_path, "r", encoding="utf-8-sig") as f:
            return f.read()
    return "<!doctype html><html><body><h3>MeshKit 3D 视口资源缺失（app/static/mcp_viewer3d.html）</h3></body></html>"


# ============================================================================
# 1. 多平台大模型预设（统一 OpenAI Chat Completions 兼容协议）
# ============================================================================
LLM_PROVIDERS: List[Dict[str, Any]] = [
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "need_key": True,
        "note": "性价比高，中文工程诊断稳定",
    },
    {
        "id": "qwen",
        "name": "通义千问 (阿里云 DashScope)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
        "models": ["qwen-plus", "qwen-max", "qwen-turbo", "qwen3-coder-plus"],
        "need_key": True,
        "note": "国内直连，OpenAI 兼容端点",
    },
    {
        "id": "glm",
        "name": "智谱清言 (GLM)",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_model": "glm-4-plus",
        "models": ["glm-4-plus", "glm-4-flash", "glm-4.5"],
        "need_key": True,
        "note": "国内直连，支持免费 flash 档",
    },
    {
        "id": "moonshot",
        "name": "Kimi (Moonshot)",
        "base_url": "https://api.moonshot.cn/v1",
        "default_model": "moonshot-v1-32k",
        "models": ["moonshot-v1-32k", "moonshot-v1-128k", "kimi-k2-0711-preview"],
        "need_key": True,
        "note": "长上下文支持良好",
    },
    {
        "id": "siliconflow",
        "name": "硅基流动 (SiliconFlow)",
        "base_url": "https://api.siliconflow.cn/v1",
        "default_model": "deepseek-ai/DeepSeek-V3",
        "models": ["deepseek-ai/DeepSeek-V3", "deepseek-ai/DeepSeek-R1", "Qwen/Qwen2.5-72B-Instruct"],
        "need_key": True,
        "note": "一站式聚合开源大模型",
    },
    {
        "id": "openai",
        "name": "OpenAI (GPT)",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "models": ["gpt-4o-mini", "gpt-4o", "o3-mini"],
        "need_key": True,
        "note": "标准 OpenAI API 或中转地址",
    },
    {
        "id": "gemini",
        "name": "Google Gemini (OpenAI 兼容)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "need_key": True,
        "note": "Google 官方 OpenAI 兼容接口",
    },
    {
        "id": "ollama",
        "name": "本地 Ollama（离线私有部署）",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5:14b",
        "models": ["qwen2.5:14b", "qwen2.5:7b", "deepseek-r1:14b", "llama3.1:8b"],
        "need_key": False,
        "note": "完全离线运行，密钥填 ollama 即可",
    },
    {
        "id": "custom",
        "name": "自定义 OpenAI 兼容接口",
        "base_url": "",
        "default_model": "",
        "models": [],
        "need_key": True,
        "note": "支持任意兼容 /v1/chat/completions 的私有网关/vLLM/OneAPI/NewAPI",
    },
]


def _normalize_completions_url(base_url: str) -> str:
    u = (base_url or "https://api.deepseek.com/v1").strip().rstrip("/")
    if u.endswith("/chat/completions"):
        return u
    return u + "/chat/completions"


def test_llm_connection(base_url: str, api_key: str, model: str, timeout: int = 25) -> Dict[str, Any]:
    """实时测试任意 OpenAI 兼容接口连通性"""
    url = _normalize_completions_url(base_url)
    model = (model or "").strip()
    if not model:
        return {"ok": False, "error": "请填写模型名称（model）"}
    key = (api_key or "").strip()
    if not key:
        if "127.0.0.1" in url or "localhost" in url:
            key = "ollama"
        else:
            return {"ok": False, "error": "请填写 API Key（本地 Ollama 可留空或填 ollama）"}
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "请回复 OK"}],
        "max_tokens": 16,
        "temperature": 0.0,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        dt_ms = int((time.time() - t0) * 1000)
        reply = ""
        try:
            reply = raw["choices"][0]["message"]["content"].strip()
        except Exception:
            reply = str(raw)[:120]
        return {
            "ok": True,
            "latency_ms": dt_ms,
            "url": url,
            "model": raw.get("model") or model,
            "reply": reply[:120],
        }
    except urllib.error.HTTPError as e:
        dt_ms = int((time.time() - t0) * 1000)
        try:
            detail = e.read().decode("utf-8", errors="replace")[:260]
        except Exception:
            detail = str(e)
        return {"ok": False, "latency_ms": dt_ms, "url": url, "error": f"HTTP {e.code}: {detail}"}
    except Exception as e:
        dt_ms = int((time.time() - t0) * 1000)
        return {"ok": False, "latency_ms": dt_ms, "url": url, "error": str(e)[:260]}


# ============================================================================
# 2. 对外暴露的标准 CAE 工具目录（供 MCP 与 OpenAPI 共用）
# ============================================================================
TOOLS: List[Dict[str, Any]] = [
    {
        "name": "meshkit_open_3d_viewer",
        "title": "MeshKit 3D 视口",
        "category": "3D 视口",
        "read_only": True,
        "description": "打开交互式实时 3D 模型渲染视口（支持 SpaceClaim 与 Mechanical 一键切换、实体/透视/线框模式、鼠标旋转缩放、点选零件高亮并同步定位到 ANSYS，以及将选中零件附加到 AI 对话）。所有参数均可省略，默认自动检测当前在线的 ANSYS 模型。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "enum": ["auto", "scdm", "mech"],
                    "description": "模型来源：auto（自动检测，默认）、scdm（SpaceClaim）、mech（Mechanical）",
                },
                "focus_body": {
                    "type": "string",
                    "description": "可选：打开后自动选中并聚焦的零件名称",
                },
                "mode": {
                    "type": "string",
                    "enum": ["solid", "xray", "wire"],
                    "description": "可选初始渲染模式：solid（实体，默认）、xray（透视）、wire（线框）",
                },
                "refresh": {
                    "type": "boolean",
                    "description": "可选：是否强制从 ANSYS 重新提取最新 3D 几何（默认 false）",
                },
            },
            "additionalProperties": False,
        },
        "_meta": VIEWER3D_TOOL_META,
    },
    {
        "name": "meshkit_3d_set_aside",
        "category": "3D 视口",
        "read_only": False,
        "description": "在 MeshKit 实时 3D 视口中将指定零件移到模型旁边暂存（不删除、不修改 ANSYS 原始模型，仅在 3D 观察视口中移开方便看内部结构），或放回原位/全部归位/查看已移旁列表。支持精确零件名 body_names 或关键词 keywords 批量匹配，执行后用户当前打开的 3D 视口会在 1~2 秒内自动实时同步。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["move_aside", "restore", "restore_all", "list"],
                    "description": "操作类型：move_aside（移到旁边）、restore（将指定零件放回原位）、restore_all（全部归位）、list（列出已移旁零件及可选模型零件名）",
                },
                "body_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：精确零件名列表",
                },
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：按名称关键词模糊批量匹配（如 ['波纹板', '顶板', '门']）",
                },
                "side": {
                    "type": "string",
                    "enum": ["right", "left", "top", "front", "back"],
                    "description": "移放方位：right（右侧，默认）、left（左侧）、top（上方）、front（前方）、back（后方）",
                },
                "source": {
                    "type": "string",
                    "enum": ["auto", "scdm", "mech"],
                    "description": "目标模型来源：auto（跟随当前视口，默认）、scdm、mech",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "meshkit_viewer3d_data",
        "category": "3D 视口",
        "read_only": True,
        "app_only": True,
        "description": "App-only backend bridge for MeshKit 3D Viewer (status, gzip-compressed binary mesh transfer for SpaceClaim/Mechanical, live ANSYS focus, and set-aside state).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "mesh", "focus", "save_prefs", "parked", "set_aside"]},
                "source": {"type": "string", "enum": ["auto", "scdm", "mech"]},
                "target_pid": {"type": "integer"},
                "mode": {"type": "string", "enum": ["solid", "xray", "wire"]},
                "force": {"type": "boolean"},
                "body_name": {"type": "string"},
                "body_names": {"type": "array", "items": {"type": "string"}},
                "keywords": {"type": "array", "items": {"type": "string"}},
                "sub_action": {"type": "string", "enum": ["move_aside", "restore", "restore_all", "list"]},
                "side": {"type": "string", "enum": ["right", "left", "top", "front", "back"]},
                "bbox": {"type": "array", "items": {"type": "number"}},
            },
            "required": ["action"],
        },
        "_meta": VIEWER3D_APP_ONLY_META,
    },
    {
        "name": "meshkit_status",
        "category": "系统",
        "read_only": True,
        "description": "查询 MeshKit AI 实时总状态：工作模式（container/tank）、所有 Mechanical 实例 PID/工程名/是否求解中、SpaceClaim 与 Fluent 桥接在线状态。任何操作前建议先调用此工具确认在线状态与 PID。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "meshkit_playbook",
        "category": "系统",
        "read_only": True,
        "description": "获取 MeshKit AI 完整 7 步操作接口速查手册（用户意图→工具名→参数示例），帮助接入的 AI 一秒上手直接操作软件。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "meshkit_set_mode",
        "category": "系统",
        "read_only": False,
        "description": "切换 MeshKit AI 工作模式：'container'（集装箱结构/10尺双层包钢储罐）或 'tank'（单储罐流体域）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["container", "tank"], "description": "工作模式"}
            },
            "required": ["mode"],
        },
    },
    {
        "name": "mech_diagnose_connection",
        "category": "系统",
        "read_only": True,
        "description": "诊断本机 Mechanical 识别不到/未连接的原因（检查已安装的 ANSYS 版本、ACT 扩展注册状态、中文路径、meshkit_mech_addin.log 报错），并返回可直接在 Mechanical Scripting 粘贴的一行手动连接命令。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "scdm_get_status",
        "category": "1 模型体检",
        "read_only": True,
        "description": "读取 SpaceClaim 实时连接状态与最近一次几何体检结果摘要。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "scdm_get_selection",
        "category": "1 模型体检",
        "read_only": True,
        "description": "读取用户在当前 SpaceClaim 3D 窗口中鼠标当前选中的零件/面（返回精确零件名、三维尺寸、中心坐标与 bbox）。当用户说「把我刚选中的这块板删掉/开孔/平移」时，第一时间调用本工具！",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_pid": {"type": "integer", "description": "可选：目标 SpaceClaim 窗口 PID（留空自动选中已打开模型的窗口）"},
            },
        },
    },
    {
        "name": "scdm_get_feedback",
        "category": "1 模型体检",
        "read_only": True,
        "description": "读取从 Mechanical 网格报错分析推送到 SpaceClaim 的改模建议队列（含缺陷类型、坐标、状态）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "scdm_get_memory",
        "category": "1 模型体检",
        "read_only": True,
        "description": "读取 MeshKit 已沉淀的 SpaceClaim 简化/干涉/太电10尺钢筋储罐规则与工艺参数记忆，便于按既有工程规范处理新模型。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "scdm_spatial_map",
        "category": "1 模型体检",
        "read_only": True,
        "description": "【认结构/认方位首选工具】读取当前 SpaceClaim 模型的三维结构全景图：自动标明坐标系（Z-up/Y-up、长/宽/高轴与总尺寸 mm）、13 类工程结构分组（建议抑制区 vs 核心承力架构，角件单独置顶）以及各空间方位（顶部/底部/左侧壁/右侧壁/前端/后端/箱内）的零件分布与样例。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh": {"type": "boolean", "description": "可选：是否重新扫描 SpaceClaim（默认 false 秒读最新缓存）"},
                "target_pid": {"type": "integer", "description": "可选：多 SpaceClaim 窗口时指定目标 PID"},
            },
        },
    },
    {
        "name": "scdm_find_parts",
        "category": "1 模型体检",
        "read_only": True,
        "description": "按结构类别、零件关键词、空间方位（顶部/底部/左侧壁/右侧壁/前端/后端/箱内/外壳）精准查询 SpaceClaim 零件列表，返回每个零件的名称、类别、尺寸 mm、中文方位标签与精确 3D 包围盒 bbox（可直接用于高亮、抑制删除、开孔或平移）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "可选：按结构类别模糊筛选（如 '角件'、'电气'、'管路'、'顶盖'、'主承力框架'、'风机'）"},
                "keyword": {"type": "string", "description": "可选：按零件名或装配路径模糊筛选（如 '风罩'、'底板'、'法兰'、'方管'）"},
                "zone": {"type": "string", "description": "可选：按空间方位筛选（如 '顶部'、'底部'、'左侧'、'右侧'、'前端'、'后端'、'箱内'、'外壳'）"},
                "include_suppressed": {"type": "boolean", "description": "可选：是否包含已抑制零件（默认 false，仅查有效件）"},
                "limit": {"type": "integer", "description": "可选：最多返回件数（默认 40，上限 120）"},
            },
        },
    },
    {
        "name": "scdm_highlight_parts",
        "category": "1 模型体检",
        "read_only": True,
        "description": "在当前打开的 SpaceClaim 3D 窗口中实时高亮指定零件（支持按类别、关键词、空间方位、零件名或 bbox 定位，也支持 clear=true 清空高亮）。删除或修改前建议先高亮确认位置。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "可选：高亮指定结构类别"},
                "keyword": {"type": "string", "description": "可选：高亮名称/路径包含该关键词的零件"},
                "zone": {"type": "string", "description": "可选：结合空间方位筛选（如 '右侧壁'、'顶部'）"},
                "body_names": {"type": "array", "items": {"type": "string"}, "description": "可选：精确零件名列表"},
                "bboxes": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}, "description": "可选：6元包围盒列表 [[x0,y0,z0,x1,y1,z1], ...]"},
                "clear": {"type": "boolean", "description": "可选：true 表示清空 SpaceClaim 当前高亮"},
                "target_pid": {"type": "integer", "description": "可选：目标 SpaceClaim 窗口 PID"},
            },
        },
    },
    {
        "name": "scdm_suppress_parts",
        "category": "1 模型体检",
        "read_only": False,
        "description": "在 SpaceClaim 中按类别、关键词、空间方位或零件名批量抑制（物理场软删除，最推荐的集装箱简化方式）或取消抑制恢复零件。内置安全护栏：默认禁止误删集装箱角件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "suppress": {"type": "boolean", "description": "true=抑制（软删除，默认），false=取消抑制恢复"},
                "category": {"type": "string", "description": "可选：按结构类别批量操作（如 '电气与控制组件'、'紧固件'、'管路阀门'，多个可用逗号分隔）"},
                "keyword": {"type": "string", "description": "可选：按零件名/路径关键词筛选"},
                "zone": {"type": "string", "description": "可选：按空间方位筛选（如 '顶部'、'右侧壁'）"},
                "body_names": {"type": "array", "items": {"type": "string"}, "description": "可选：精确零件名列表"},
                "bboxes": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}, "description": "可选：精确 6 元包围盒列表"},
                "dry_run": {"type": "boolean", "description": "可选：true=只预览将命中的零件清单不改动模型（默认 false）"},
                "allow_core_delete": {"type": "boolean", "description": "可选：是否允许抑制角件等核心边界（默认 false）"},
                "target_pid": {"type": "integer", "description": "可选：目标 SpaceClaim 窗口 PID"},
            },
        },
    },
    {
        "name": "scdm_diagnose_geometry",
        "category": "1 模型体检",
        "read_only": True,
        "description": "对当前 SpaceClaim 模型执行全自动几何体检诊断：识别短梁、梁柱干涉、角柱偏位、波纹板未合并、壁板未开孔、储罐未落底、顶部连接板错位等几何缺陷，并返回可直接传入 scdm_modify_geometry 的 step_ids 清单。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {"type": "string", "description": "可选：模型文件路径（留空自动使用当前打开的 SpaceClaim 文档）"},
                "model_type": {"type": "string", "enum": ["auto", "container", "zup_10ft_rebar", "tank"], "description": "可选：模型类型（默认 auto）"},
                "target_pid": {"type": "integer", "description": "可选：目标 SpaceClaim 窗口 PID"},
            },
        },
    },
    {
        "name": "scdm_modify_geometry",
        "category": "1 模型体检",
        "read_only": False,
        "description": "执行 SpaceClaim 一键工程几何修改（自动备份，可回滚）：支持按诊断结果自动修复（fix_steps）、波纹板自动开孔（cut_openings）、合并单面波纹板（merge_walls）、合并储罐（merge_tanks）、立柱缩高除干涉（trim_column_tops）、角柱对齐（align_corner_columns）、修复顶板（fix_top_plates）及还原备份（restore_backup）。",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["fix_steps", "cut_openings", "merge_walls", "merge_tanks", "trim_column_tops", "align_corner_columns", "fix_top_plates", "restore_backup"],
                    "description": "要执行的几何修改动作",
                },
                "step_ids": {"type": "array", "items": {"type": "string"}, "description": "当 action='fix_steps' 时必填：来自 scdm_diagnose_geometry 的修复步骤 ID 列表"},
                "model": {"type": "string", "description": "可选：模型路径（留空自动取当前打开模型）"},
                "model_type": {"type": "string", "description": "可选：模型类型（默认 auto）"},
                "target_pid": {"type": "integer", "description": "可选：目标 SpaceClaim 窗口 PID"},
            },
        },
    },
    {
        "name": "scdm_edit_body",
        "category": "1 模型体检",
        "read_only": False,
        "description": "【实时参数化 CAD 修改与一键撤销/复原】对 SpaceClaim 当前模型直接执行：1) delete 物理删除体；2) cut_box 开矩形孔；3) cut_cylinder 开圆孔；4) move 按 [dx,dy,dz] mm 精确平移；5) undo 一键撤销最近 N 步修改/复原开孔删除；6) redo 重做。严禁自己手写 SpaceClaim 临时脚本！",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["delete", "cut_box", "cut_cylinder", "move", "undo", "redo"],
                    "description": "delete=物理删除体；cut_box=开矩形孔；cut_cylinder=开圆孔；move=平移；undo=一键撤销复原；redo=重做",
                },
                "steps": {"type": "integer", "description": "undo / redo 时可选：撤销或重做的步数（默认 1，上限 20）"},
                "category": {"type": "string", "description": "可选：按类别匹配目标零件"},
                "keyword": {"type": "string", "description": "可选：按名称/路径关键词匹配目标零件"},
                "zone": {"type": "string", "description": "可选：按空间方位限定目标（如 '右侧壁'、'顶部'）"},
                "body_names": {"type": "array", "items": {"type": "string"}, "description": "可选：精确零件名列表"},
                "bboxes": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}, "description": "可选：目标零件 6 元包围盒列表"},
                "center_mm": {"type": "array", "items": {"type": "number"}, "description": "cut_box / cut_cylinder 必填：开孔中心坐标 [x, y, z]（mm）"},
                "size_mm": {"type": "array", "items": {"type": "number"}, "description": "cut_box 可选：矩形开孔三向尺寸 [dx, dy, dz]（mm，穿透方向设大于板厚如 300）"},
                "box_min_mm": {"type": "array", "items": {"type": "number"}, "description": "cut_box 可选：与 box_max_mm 配合直接指定矩形开孔最小角 [x0, y0, z0]（mm）"},
                "box_max_mm": {"type": "array", "items": {"type": "number"}, "description": "cut_box 可选：矩形开孔最大角 [x1, y1, z1]（mm）"},
                "axis": {"type": "string", "enum": ["X", "Y", "Z"], "description": "cut_cylinder 必填：圆孔穿透轴向（X / Y / Z）"},
                "diameter_mm": {"type": "number", "description": "cut_cylinder 必填：圆孔直径（mm）"},
                "depth_mm": {"type": "number", "description": "cut_cylinder 可选：圆孔穿透深度（mm，默认 300）"},
                "delta_mm": {"type": "array", "items": {"type": "number"}, "description": "move 必填：平移向量 [dx, dy, dz]（mm）"},
                "allow_core_delete": {"type": "boolean", "description": "可选：delete 时是否允许删除角件（默认 false）"},
                "force": {"type": "boolean", "description": "可选：delete 命中超过 50 件时是否强制删除（默认 false）"},
                "target_pid": {"type": "integer", "description": "可选：目标 SpaceClaim 窗口 PID"},
            },
        },
    },
    {
        "name": "mech_list_bodies",
        "category": "2 重命名分组",
        "read_only": True,
        "description": "列出当前 ANSYS Mechanical 模型中全部未抑制几何体（体名、ID、材料、是否中面壳体、三维尺寸等）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical 实例 PID（单实例时可省略自动识别）"}
            },
        },
    },
    {
        "name": "mech_auto_scan_groups",
        "category": "2 重命名分组",
        "read_only": True,
        "description": "按几何特征与预置模型记忆（40尺集装箱 / 10尺太电钢筋储罐15组 / 单体储罐）自动扫描全部零部件，返回建议分组清单（不修改模型）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mech_apply_rename_group",
        "category": "2 重命名分组",
        "read_only": False,
        "description": "将当前识别分组写入 Mechanical Geometry 树：批量重命名体（组名_01...）并建立对应分组文件夹。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "rename": {"type": "boolean", "default": True, "description": "是否按分组重命名几何体"},
                "geom_group": {"type": "boolean", "default": True, "description": "是否在 Geometry 树中建分组文件夹"},
            },
        },
    },
    {
        "name": "mech_move_body_group",
        "category": "2 重命名分组",
        "read_only": False,
        "description": "将指定几何体移动到另一个分组（会持久化记住，后续扫描自动生效）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "body": {"type": "string", "description": "几何体名称"},
                "to": {"type": "string", "description": "目标分组名称"},
            },
            "required": ["body", "to"],
        },
    },
    {
        "name": "mech_list_materials",
        "category": "2 重命名分组",
        "read_only": True,
        "description": "列出 Mechanical 当前工程已有材料及 MeshKit 预置材料库（含 Q235、Q355、PE 等屈服强度与弹性模量参数）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mech_set_body_materials",
        "category": "2 重命名分组",
        "read_only": False,
        "description": "批量为 Mechanical 中指定零件或分组指派材料（如 Q235、Q355、PE、Structural Steel）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical 实例 PID"},
                "material": {"type": "string", "description": "材料名称（如 Q235 / Q355 / PE）"},
                "bodies": {"type": "array", "items": {"type": "string"}, "description": "目标零件名列表（支持精确或前缀匹配）"},
            },
            "required": ["material", "bodies"],
        },
    },
    {
        "name": "mech_analyze_contacts",
        "category": "3 接触关系",
        "read_only": True,
        "description": "对 ANSYS Mechanical 全部接触关系执行双向体检：识别中面壳体漏连边、平行面漏接触、孤立体、隔空误粘连、重复接触、失效问号、T型壳面-面误连、可合并同面拆分接触。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "gap_tol_mm": {"type": "number", "default": 3.0, "description": "隔空误粘连判定阈值 (mm)"},
                "missing_tol_mm": {"type": "number", "default": 3.0, "description": "平行面漏接触阈值 (mm)"},
                "shell_edge_tol_mm": {"type": "number", "default": 8.0, "description": "中面壳体边界漏连阈值 (mm)"},
            },
        },
    },
    {
        "name": "mech_modify_contacts",
        "category": "3 接触关系",
        "read_only": False,
        "description": "在 Mechanical 中安全修改接触：支持 delete（高速批量删除）、suppress、unsuppress、flip、set_type、create_contact、batch_create_contacts、merge_split_contacts、group_for_delete、rename_by_def、set_group_tol。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "delete", "suppress", "unsuppress", "flip", "set_type",
                        "create_contact", "batch_create_contacts", "merge_split_contacts",
                        "group_for_delete", "rename_by_def", "set_group_tol",
                        "suppress_group", "unsuppress_group", "delete_group",
                    ],
                    "description": "操作类型",
                },
                "oids": {"type": "array", "items": {"type": "integer"}, "description": "目标 ContactRegion ObjectId 列表"},
                "groups": {"type": "array", "description": "merge_split_contacts 用的 OID 分组列表"},
                "src_ids": {"type": "array", "items": {"type": "integer"}, "description": "create_contact 源几何实体 ID"},
                "tgt_ids": {"type": "array", "items": {"type": "integer"}, "description": "create_contact 目标几何实体 ID"},
                "items": {"type": "array", "description": "batch_create_contacts 批量创建项列表"},
                "contact_type": {"type": "string", "description": "接触类型（Bonded/NoSeparation/Frictionless/Rough/Frictional）"},
                "friction": {"type": "number", "description": "Frictional 摩擦系数"},
                "group_oid": {"type": "integer", "description": "接触组 ObjectId"},
                "tolerance_mm": {"type": "number", "description": "接触组容差 (mm)"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "mech_focus_entity",
        "category": "3 接触关系",
        "read_only": True,
        "description": "在 Mechanical 模型树和 3D 视口中高亮选中并缩放定位指定接触（oid）、几何体（body_name）或几何面/边 ID（entity_ids）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "oid": {"type": "integer", "description": "ContactRegion 或 Body ObjectId"},
                "body_name": {"type": "string", "description": "几何体名称"},
                "entity_ids": {"type": "array", "items": {"type": "integer"}, "description": "GeoFace / GeoEdge ID 列表"},
            },
        },
    },
    {
        "name": "mech_refresh_geometry",
        "category": "4 网格划分",
        "read_only": False,
        "description": "在 Mechanical 中从源 CAD/SpaceClaim 更新几何模型（Update Geometry from Source），刷新后自动保持 mm 单位。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mech_get_mesh_status",
        "category": "4 网格划分",
        "read_only": True,
        "description": "读取当前 Mechanical 网格状态（单元数、节点数、失败体数、单位系统、全局参数、已配置控制项与类别尺寸）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mech_apply_mesh_settings",
        "category": "4 网格划分",
        "read_only": False,
        "description": "将全局网格参数（ElementSize/MinimumSize 等）和各分组局部尺寸/扫掠方法批量写入 Mechanical Mesh 树（可传自定义 sizes/methods 或留空套用已保存的最佳预设）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sizes": {"type": "object", "description": "可选：类别名 -> 网格尺寸(mm) 字典"},
                "methods": {"type": "object", "description": "可选：类别名 -> 划分方法(Automatic/Sweep) 字典"},
                "settings": {"type": "object", "description": "可选：全局参数字典（如 ElementSize / MinimumSize）"},
            },
        },
    },
    {
        "name": "mech_generate_mesh",
        "category": "4 网格划分",
        "read_only": False,
        "description": "在 Mechanical 中执行生成网格（Generate Mesh），返回生成后的总单元数、节点数与失败体清单。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mech_analyze_mesh_errors",
        "category": "4 网格划分",
        "read_only": True,
        "description": "深度分析 Mechanical 网格报错与异常密分面/零间隙重合面/细条面，返回根因列表与 SpaceClaim 修改建议。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "mech_tank_fluid_quality",
        "category": "4 网格划分",
        "read_only": True,
        "description": "执行单储罐流体域网格质量验收（倾斜率 < 0.97、正交性 > 0.01、长宽比 < 100）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "force": {"type": "boolean", "default": False, "description": "是否忽略缓存重新计算"}
            },
        },
    },
    {
        "name": "solve_list_instances",
        "category": "5 求解监控与排错",
        "read_only": True,
        "description": "列出本机全部存活的 Mechanical 实例（PID、工程名、工作目录、是否直连、是否正在求解）与 ANSYS.exe 求解器核数/内存。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "solve_monitor",
        "category": "5 求解监控与排错",
        "read_only": True,
        "description": "纯磁盘只读监控指定 PID（可省略自动匹配）的求解收敛曲线、file0.stat 分解进度、file.cnd 接触力剧变 Top 5，以及 12 大类求解报错/警告自动诊断与解决方案（绝不阻塞正在求解的窗口）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical PID（省略自动选在线/求解中实例）"}
            },
        },
    },
    {
        "name": "solve_locate_errors",
        "category": "5 求解监控与排错",
        "read_only": True,
        "description": "将求解报错中的节点号/单元号在 Mechanical 中反查为真实中文零件名、材料、单元类型与 3D 坐标(mm)，并同步抓取 Mechanical 界面的预求解 Messages 报错。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical PID（省略自动匹配空闲实例）"},
                "node_ids": {"type": "array", "items": {"type": "integer"}, "description": "可选：额外指定要反查的节点号列表"},
                "element_ids": {"type": "array", "items": {"type": "integer"}, "description": "可选：额外指定要反查的单元号列表"},
            },
        },
    },
    {
        "name": "solve_focus_location",
        "category": "5 求解监控与排错",
        "read_only": True,
        "description": "在 Mechanical 3D 视口中一键高亮缩放定位报错位置（支持传 contact_oid 接触号、body_oid/body_name 零件、node_ids 或 element_ids）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical PID"},
                "contact_oid": {"type": "integer", "description": "接触对 WB ID / ObjectId"},
                "body_oid": {"type": "integer", "description": "零件 ObjectId"},
                "body_name": {"type": "string", "description": "零件名称"},
                "node_ids": {"type": "array", "items": {"type": "integer"}, "description": "报错节点号列表"},
                "element_ids": {"type": "array", "items": {"type": "integer"}, "description": "报错单元号列表"},
            },
        },
    },
    {
        "name": "solve_apply_fixes",
        "category": "5 求解监控与排错",
        "read_only": False,
        "description": "按诊断方案在 Mechanical 中自动落地修复！支持 7 类 action：set_analysis_settings（大变形/弱弹簧/求解器/子步/nr_residuals）、fix_contact_properties（oids/formulation/normal_stiffness_factor/update_stiffness/interface_treatment/pinball_mm/stabilization_damping）、zero_damping、fix_double_sided、clean_bonded_non_horiz、refine_body_mesh（body_names/element_size_mm/sweep_divisions）、set_body_material。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical PID"},
                "fixes": {
                    "type": "array",
                    "description": "待执行的修复动作列表，每项含 {title, action, params}",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "action": {
                                "type": "string",
                                "enum": [
                                    "set_analysis_settings", "fix_contact_properties",
                                    "zero_damping", "fix_double_sided",
                                    "clean_bonded_non_horiz", "refine_body_mesh", "set_body_material",
                                ],
                            },
                            "params": {"type": "object"},
                        },
                        "required": ["action", "params"],
                    },
                },
            },
            "required": ["fixes"],
        },
    },
    {
        "name": "fluent_get_config",
        "category": "6 Fluent 设置",
        "read_only": True,
        "description": "读取当前 Fluent 储罐流体域配置（求解器、重力、V5+/V4+ 组分材料、湍流模型、边界条件、监测点/线/截面）及 Fluent 实时桥接状态。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "fluent_apply_step",
        "category": "6 Fluent 设置",
        "read_only": False,
        "description": "向当前桥接的 ANSYS Fluent 下发并执行指定步骤配置（all / general / materials / models / bc / monitors / solve），或同步边界区名（sync_zones）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "step": {
                    "type": "string",
                    "enum": ["all", "general", "materials", "models", "bc", "monitors", "solve", "sync_zones"],
                    "default": "all",
                    "description": "要执行的 Fluent 设置步骤",
                }
            },
        },
    },
    {
        "name": "fluent_get_metrics",
        "category": "6 Fluent 设置",
        "read_only": True,
        "description": "查询在线 Fluent 求解结果核心指标（进出口压降 Pa、最大流速 m/s、出口组分占比/温度、可用截面列表）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "inlet_zone": {"type": "string", "default": "inlet", "description": "进口边界区名称"},
                "species_field": {"type": "string", "default": "v5", "description": "组分变量名（如 v5）"},
            },
        },
    },
    {
        "name": "report_collect_case_summary",
        "category": "7 截图分析与报告",
        "read_only": True,
        "description": "采集 Mechanical 当前工况的实测载荷、节点/单元数、纯钢壳材料与屈服强度（动态算许用应力）、整体/纯钢壳/PE 最大应力与最大位移。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical PID"}
            },
        },
    },
    {
        "name": "report_extract_pure_steel_shell",
        "category": "7 截图分析与报告",
        "read_only": False,
        "description": "一键从包钢储罐体（SteelJacket）剔除外部钢筋，按三路并集规则提取 578 面无钢筋纯钢壳等效应力结果对象。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical PID"},
                "body_pattern": {"type": "string", "default": "SteelJacket", "description": "目标钢壳体名匹配关键字"},
            },
        },
    },
    {
        "name": "report_export_images",
        "category": "7 截图分析与报告",
        "read_only": False,
        "description": "在 Mechanical 中按指定视角、动态许用应力色标与可选剖切面导出 1600×900 高清 PNG 云图。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical PID"},
                "allowable_mpa": {"type": "number", "default": 188.0, "description": "动态许用应力阈值（MPa = 屈服/安全系数）"},
                "case_tag": {"type": "string", "default": "ai_shots", "description": "输出子文件夹标签"},
                "tasks": {"type": "array", "description": "截图任务列表（每项含 kind/filename/title/view/up/section_plane/legend 等）"},
            },
            "required": ["tasks"],
        },
    },
    {
        "name": "report_extract_red_zones",
        "category": "7 截图分析与报告",
        "read_only": False,
        "description": "对超过当前动态许用应力的红区执行 3D NMS 聚类取点、自动中文部位描述、导出 P1~Pn 3D 标号图与独立图文对照 Word + CSV 复核包。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "可选：目标 Mechanical PID"},
                "material_name": {"type": "string", "default": "Q235", "description": "材料名"},
                "yield_mpa": {"type": "number", "default": 235.0, "description": "屈服强度 (MPa)"},
                "safety_factor": {"type": "number", "default": 1.25, "description": "安全系数"},
                "allowable_mpa": {"type": "number", "description": "可选：直接指定许用应力 (MPa)"},
                "min_dist_mm": {"type": "number", "default": 185.0, "description": "3D NMS 最小点距 (mm)"},
            },
        },
    },
    {
        "name": "report_list_schemes",
        "category": "7 截图分析与报告",
        "read_only": True,
        "description": "列出所有已保存的 Mechanical 与 Fluent 报告方案记忆（含每章默认标题、内容与截图描述）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "report_generate_word",
        "category": "7 截图分析与报告",
        "read_only": False,
        "description": "一键生成通过 4 项排版质检的精简版 Word 报告（.docx），支持默认四章模板或 custom_chapters 自定义章节大纲与每章附图。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "solver_type": {"type": "string", "enum": ["mechanical", "fluent"], "default": "mechanical"},
                "project_name": {"type": "string", "default": "结构仿真模型"},
                "material_name": {"type": "string", "default": "Q235"},
                "yield_mpa": {"type": "number", "default": 235.0},
                "safety_factor": {"type": "number", "default": 1.25},
                "allowable_mpa": {"type": "number", "default": 188.0},
                "use_custom_chapters": {"type": "boolean", "default": True},
                "custom_chapters": {"type": "array", "description": "自定义章节列表 [{title, content, attach, images}]"},
                "cases": {"type": "array", "description": "参与汇总对比表的工况指标列表"},
            },
        },
    },
    {
        "name": "meshkit_ai_inbox",
        "category": "跨端 AI 互通",
        "read_only": True,
        "description": "读取用户在 MeshKit 悬浮 AI 对话框里发送给 Antigravity / Codex / DeepSeek Harness 的待回复消息（含当前步骤实时工程上下文与 msg_id）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "enum": ["all", "antigravity", "codex", "deepseek_harness"],
                    "default": "all",
                    "description": "按目标 AI 过滤（默认 all）",
                },
                "status": {
                    "type": "string",
                    "enum": ["pending_relay", "running", "done", "all"],
                    "default": "pending_relay",
                    "description": "消息状态过滤（默认 pending_relay）",
                },
            },
        },
    },
    {
        "name": "meshkit_ai_reply",
        "category": "跨端 AI 互通",
        "read_only": False,
        "description": "将 Antigravity / Codex / DeepSeek Harness 的分析回答直接回传到用户浏览器中的 MeshKit 悬浮 AI 对话框里。",
        "inputSchema": {
            "type": "object",
            "required": ["reply"],
            "properties": {
                "msg_id": {
                    "type": "string",
                    "description": "对应来信的消息号（如 m_1234abcd；留空自动匹配最近一条待回复消息）",
                },
                "reply": {
                    "type": "string",
                    "description": "要展示在 MeshKit 悬浮 AI 对话框中的完整回复正文",
                },
                "agent": {
                    "type": "string",
                    "default": "deepseek_harness",
                    "description": "回复方 AI 名称（antigravity / codex / deepseek_harness）",
                },
            },
        },
    },
]

TOOLS_BY_NAME: Dict[str, Dict[str, Any]] = {t["name"]: t for t in TOOLS}

# 兼容 DeepSeek 等外部 AI 常见的别名漂移（自动纠偏，避免一次调用失败）
TOOL_ALIASES: Dict[str, str] = {
    "mech_set_material": "mech_set_body_materials",
    "mech_assign_material": "mech_set_body_materials",
    "mech_change_material": "mech_set_body_materials",
    "mech_get_materials": "mech_list_materials",
    "mech_get_bodies": "mech_list_bodies",
    "mech_scan_groups": "mech_auto_scan_groups",
    "mech_rename_group": "mech_apply_rename_group",
    "mech_apply_mesh_config": "mech_apply_mesh_settings",
    "mech_mesh_status": "mech_get_mesh_status",
    "mech_mesh_errors": "mech_analyze_mesh_errors",
    "mech_create_contact": "mech_modify_contacts",
    "mech_delete_contact": "mech_modify_contacts",
    "mech_delete_contacts": "mech_modify_contacts",
    "solve_get_status": "solve_monitor",
    "solve_status": "solve_monitor",
    "solve_diagnose_errors": "solve_locate_errors",
    "solve_diagnose": "solve_locate_errors",
    "solve_fix": "solve_apply_fixes",
    "report_capture_screenshot": "report_export_images",
    "report_screenshot": "report_export_images",
    "report_word": "report_generate_word",
    "scdm_status": "scdm_get_status",
    "scdm_selection": "scdm_get_selection",
    "scdm_current_selection": "scdm_get_selection",
    "scdm_memory": "scdm_get_memory",
    "scdm_feedback": "scdm_get_feedback",
    "scdm_structure_map": "scdm_spatial_map",
    "scdm_get_structure": "scdm_spatial_map",
    "scdm_scan": "scdm_spatial_map",
    "scdm_list_parts": "scdm_find_parts",
    "scdm_get_parts": "scdm_find_parts",
    "scdm_locate_parts": "scdm_find_parts",
    "scdm_search_parts": "scdm_find_parts",
    "scdm_highlight": "scdm_highlight_parts",
    "scdm_focus_parts": "scdm_highlight_parts",
    "scdm_suppress": "scdm_suppress_parts",
    "scdm_toggle_suppress": "scdm_suppress_parts",
    "scdm_delete_parts": "scdm_edit_body",
    "scdm_cut_opening": "scdm_edit_body",
    "scdm_cut_hole": "scdm_edit_body",
    "scdm_move_parts": "scdm_edit_body",
    "scdm_undo": "scdm_edit_body",
    "scdm_redo": "scdm_edit_body",
    "scdm_restore": "scdm_edit_body",
    "scdm_cut_openings": "scdm_modify_geometry",
    "scdm_merge_walls": "scdm_modify_geometry",
    "scdm_merge_tanks": "scdm_modify_geometry",
    "scdm_diagnose": "scdm_diagnose_geometry",
    "open_3d_viewer": "meshkit_open_3d_viewer",
}


def dispatch_tool(name: str, args: Optional[Dict[str, Any]], ctx: Dict[str, Callable]) -> Dict[str, Any]:
    """统一分发 AI 工具调用到底层 MeshKit server 函数（含别名自动纠偏 + 失败附带精确参数 Schema）"""
    raw_name = str(name or "").strip()
    lower_name = raw_name.lower()
    resolved = TOOL_ALIASES.get(lower_name, raw_name)
    args = dict(args) if isinstance(args, dict) else {}

    if lower_name == "mech_create_contact" and "action" not in args:
        args["action"] = "create"
    elif lower_name in ("mech_delete_contact", "mech_delete_contacts") and "action" not in args:
        args["action"] = "delete"
    elif lower_name == "scdm_delete_parts" and "action" not in args:
        args["action"] = "delete"
    elif lower_name in ("scdm_cut_opening", "scdm_cut_hole") and "action" not in args:
        args["action"] = "cut_cylinder" if args.get("diameter_mm") else "cut_box"
    elif lower_name == "scdm_move_parts" and "action" not in args:
        args["action"] = "move"
    elif lower_name in ("scdm_undo", "scdm_restore") and "action" not in args:
        args["action"] = "undo"
    elif lower_name == "scdm_redo" and "action" not in args:
        args["action"] = "redo"
    elif lower_name == "scdm_cut_openings" and "action" not in args:
        args["action"] = "cut_openings"
    elif lower_name == "scdm_merge_walls" and "action" not in args:
        args["action"] = "merge_walls"
    elif lower_name == "scdm_merge_tanks" and "action" not in args:
        args["action"] = "merge_tanks"

    if resolved not in TOOLS_BY_NAME:
        close = [t["name"] for t in TOOLS if any(tok in t["name"] for tok in lower_name.split("_") if len(tok) >= 3)][:6]
        return {
            "ok": False,
            "error": f"未知工具: {raw_name}",
            "suggested_tools": close,
            "hint": "请先调用 meshkit_playbook 获取全部 40 个精确工具名与参数样例。",
        }
    fn = ctx.get(resolved)
    if not callable(fn):
        return {"ok": False, "error": f"工具 {resolved} 未绑定实现"}
    try:
        res = fn(args)
        if isinstance(res, dict):
            if resolved != raw_name:
                res.setdefault("_resolved_tool", resolved)
            if res.get("ok") is False and "expected_schema" not in res:
                spec = TOOLS_BY_NAME.get(resolved) or {}
                if spec.get("inputSchema"):
                    res["expected_schema"] = spec["inputSchema"]
            return res
        return {"ok": True, "result": res}
    except Exception as e:
        spec = TOOLS_BY_NAME.get(resolved) or {}
        return {
            "ok": False,
            "error": f"执行 {resolved} 异常: {str(e)[:300]}",
            "expected_schema": spec.get("inputSchema"),
        }


# ============================================================================
# 3. MCP (Model Context Protocol) JSON-RPC 2.0 处理器
# ============================================================================
def build_ai_playbook(base_url: str = "http://127.0.0.1:8765", live_status: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """生成给外部 AI（DeepSeek Harness / Antigravity / Codex / Cursor）一秒上手的完整 7 步接口速查手册"""
    base = base_url.rstrip("/")
    by_cat: Dict[str, List[Dict[str, Any]]] = {}
    visible_tools = [t for t in TOOLS if not t.get("app_only")]
    for t in visible_tools:
        by_cat.setdefault(t["category"], []).append({
            "name": t["name"],
            "rest": f"POST {base}/api/v1/tools/{t['name']}",
            "read_only": bool(t.get("read_only")),
            "description": t["description"],
            "required": (t.get("inputSchema") or {}).get("required") or [],
            "params": list(((t.get("inputSchema") or {}).get("properties") or {}).keys()),
        })

    quick_routes = [
        {"intent": "查看连接状态 / Mechanical 识别不到排查", "tools": ["meshkit_status", "mech_diagnose_connection", "solve_list_instances"]},
        {"intent": "1 SpaceClaim 认结构/读当前选中/查方位/高亮/抑制删除/开孔/几何修改", "tools": ["scdm_spatial_map", "scdm_get_selection", "scdm_find_parts", "scdm_highlight_parts", "scdm_suppress_parts", "scdm_diagnose_geometry", "scdm_modify_geometry", "scdm_edit_body", "scdm_get_status", "scdm_get_memory"]},
        {"intent": "2 重命名分组与改材料（Q235/Q355/PE）", "tools": ["mech_list_bodies", "mech_auto_scan_groups", "mech_apply_rename_group", "mech_move_body_group", "mech_list_materials", "mech_set_body_materials"]},
        {"intent": "3 接触关系体检、删除重复、补建与 3D 定位", "tools": ["mech_analyze_contacts", "mech_modify_contacts", "mech_focus_entity"]},
        {"intent": "4 网格划分、更新几何、报错取证与流体网格验收", "tools": ["mech_refresh_geometry", "mech_get_mesh_status", "mech_apply_mesh_settings", "mech_generate_mesh", "mech_analyze_mesh_errors", "mech_tank_fluid_quality"]},
        {"intent": "5 求解监控、收敛/报错定位、3D 高亮与自动修复", "tools": ["solve_list_instances", "solve_monitor", "solve_locate_errors", "solve_focus_location", "solve_apply_fixes"]},
        {"intent": "6 Fluent 流体设置、同步区名与查询压降/流速/组分", "tools": ["fluent_get_config", "fluent_apply_step", "fluent_get_metrics"]},
        {"intent": "7 截高清云图、纯钢壳578面提取、红区3D取点与出Word报告", "tools": ["report_collect_case_summary", "report_extract_pure_steel_shell", "report_export_images", "report_extract_red_zones", "report_list_schemes", "report_generate_word"]},
    ]

    md_lines = [
        "# MeshKit AI 全量操作接口速查手册（v2.1 · 共 %d 个工具）" % len(visible_tools),
        "",
        "调用方式（二选一）：",
        f"- MCP 工具直接调用：`POST {base}/mcp`（或在已注册原生工具中直接调用下列工具名）",
        f"- 统一 REST 调用：`POST {base}/api/v1/tools/<工具名>`，请求体为 JSON（空参数传 `{{}}`）",
        "",
        "## 按用户命令快速路由：",
    ]
    for r in quick_routes:
        md_lines.append(f"- **{r['intent']}** → `{', '.join(r['tools'])}`")
    md_lines.append("")
    md_lines.append("## 重要操作规则：")
    md_lines.append("1. 收到用户操作指令时，**直接调用对应工具执行并返回真实结果**，不要只口头指导用户去点网页或让用户跑 curl。")
    md_lines.append("2. 多 Mechanical 窗口时先调 `solve_list_instances` 拿到 PID；仅 1 个空闲窗口时可省略 `pid` 由后端自动选中。")
    md_lines.append("3. 正在求解中的实例（`is_solving=true`）只能调纯只读的 `solve_monitor`，绝不下发写操作。")
    md_lines.append("4. 许用应力必须按材料屈服强度/安全系数动态计算（如 Q235/1.25=188 MPa，Q355/1.25=284 MPa），严禁写死 188。")
    md_lines.append("5. 集装箱角件无论在哪都必须单独成组保留；补建接触 Group 一律覆盖全体 Geometry。")
    md_lines.append("")
    md_lines.append("## 高频调用参数样例（照此格式一次成功）：")
    md_lines.append('- 认模型结构与方位：`scdm_spatial_map({})` → 查某位置零件：`scdm_find_parts({"zone":"右侧壁","keyword":"风"})` → 先高亮确认：`scdm_highlight_parts({"zone":"右侧壁","keyword":"风"})`')
    md_lines.append('- SpaceClaim 抑制/删除：`scdm_suppress_parts({"category":"电气与控制组件","suppress":true})` 或物理删除：`scdm_edit_body({"action":"delete","body_names":["某零件名"]})`')
    md_lines.append('- SpaceClaim 开孔、平移与一键撤销复原：自动波纹板开孔 `scdm_modify_geometry({"action":"cut_openings"})`；开方孔 `scdm_edit_body({"action":"cut_box","zone":"右侧壁","center_mm":[1160,-860,1300],"size_mm":[300,500,400]})`；开圆孔 `scdm_edit_body({"action":"cut_cylinder","zone":"右侧壁","center_mm":[1160,-860,1300],"axis":"X","diameter_mm":200,"depth_mm":300})`；平移 `scdm_edit_body({"action":"move","body_names":["某件"],"delta_mm":[0,0,50]})`；**撤销复原 `scdm_edit_body({"action":"undo","steps":1})`**')
    md_lines.append('- 查状态与多窗口：`meshkit_status({})`、`solve_list_instances({})`、`mech_diagnose_connection({})`')
    md_lines.append('- 改材料：`mech_set_body_materials({"material":"Q355","bodies":["底纵梁_1","底纵梁_2"]})`')
    md_lines.append('- 接触体检/删重复：`mech_analyze_contacts({"gap_tol_mm":1.0,"missing_tol_mm":3.0})` → `mech_modify_contacts({"action":"delete","oids":[1024,1025]})`')
    md_lines.append('- 网格加密与生成：`mech_apply_mesh_settings({"sizes":{"角件":20,"主梁":35}})` → `mech_generate_mesh({})`')
    md_lines.append('- 求解排错与修复：`solve_locate_errors({"pid":12345})` → `solve_apply_fixes({"pid":12345,"fixes":[{"type":"weak_springs","value":"On"}]})`')
    md_lines.append('- 动态许用应力出报告：`report_extract_red_zones({"material_name":"Q355","yield_mpa":355,"safety_factor":1.25})` → `report_generate_word({"solver_type":"mechanical","material_name":"Q355","yield_mpa":355,"safety_factor":1.25})`')
    md_lines.append('- 3D 视口与移开遮挡件：`meshkit_open_3d_viewer({"source":"auto","mode":"solid"})`、`meshkit_3d_set_aside({"action":"aside","keywords":["顶板"],"side":"right"})`')

    playbook_md = "\n".join(md_lines)
    return {
        "ok": True,
        "version": SERVER_VERSION,
        "tool_count": len(visible_tools),
        "base_url": base,
        "quick_routes": quick_routes,
        "tools_by_category": by_cat,
        "playbook": playbook_md,
        "playbook_markdown": playbook_md,
        "live_status": live_status,
    }


def handle_mcp_rpc(body: Any, ctx: Dict[str, Callable]) -> Dict[str, Any]:
    """处理标准 MCP JSON-RPC 2.0 请求（支持单条请求或 batch 数组）"""
    if isinstance(body, list):
        out = [handle_mcp_rpc(item, ctx) for item in body]
        return out  # type: ignore

    if not isinstance(body, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}

    req_id = body.get("id")
    method = body.get("method") or ""
    params = body.get("params") or {}

    if method == "initialize":
        client_ver = params.get("protocolVersion") or MCP_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME,
                    "version": SERVER_VERSION,
                },
                "instructions": (
                    "MeshKit AI (v2.0, 38 tools) is a local ANSYS CAE automation server at http://127.0.0.1:8765 covering ALL 7 stages: "
                    "0) System/Diagnose: meshkit_status, meshkit_playbook, mech_diagnose_connection; "
                    "1) SpaceClaim: scdm_get_status, scdm_get_memory, scdm_get_feedback; "
                    "2) Mechanical Organize & Materials: mech_list_bodies, mech_auto_scan_groups, mech_apply_rename_group, mech_move_body_group, mech_list_materials, mech_set_body_materials; "
                    "3) Contacts: mech_analyze_contacts, mech_modify_contacts, mech_focus_entity; "
                    "4) Meshing: mech_refresh_geometry, mech_get_mesh_status, mech_apply_mesh_settings, mech_generate_mesh, mech_analyze_mesh_errors, mech_tank_fluid_quality; "
                    "5) Solve Monitor, Error Location & Auto-Fix: solve_list_instances, solve_monitor, solve_locate_errors, solve_focus_location, solve_apply_fixes; "
                    "6) Fluent: fluent_get_config, fluent_apply_step, fluent_get_metrics; "
                    "7) Screenshots, Red Zones & Word Report: report_collect_case_summary, report_extract_pure_steel_shell, report_export_images, report_extract_red_zones, report_list_schemes, report_generate_word. "
                    "Always execute user commands directly via these tools (single Mechanical PID is auto-resolved when omitted; never write to a solving Mechanical window)."
                ),
            },
        }

    if method in ("notifications/initialized", "notifications/cancelled"):
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "resources": [
                    {
                        "uri": VIEWER3D_APP_URI,
                        "name": "MeshKit 3D 视口",
                        "description": "SpaceClaim 与 Mechanical 实时 3D 渲染视口（WebGL 实体/透视/线框、点选零件、同步 ANSYS、附加 AI 上下文）",
                        "mimeType": "text/html;profile=mcp-app",
                        "_meta": VIEWER3D_RESOURCE_META,
                    }
                ]
            },
        }

    if method == "resources/read":
        uri = str(params.get("uri") or "").strip()
        if uri == VIEWER3D_APP_URI:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": VIEWER3D_APP_URI,
                            "mimeType": "text/html;profile=mcp-app",
                            "text": _read_viewer3d_html(),
                            "_meta": VIEWER3D_RESOURCE_META,
                        }
                    ]
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
        }

    if method == "tools/list":
        mcp_tools = []
        for t in TOOLS:
            item: Dict[str, Any] = {
                "name": t["name"],
                "description": f"[{t['category']}] {t['description']}",
                "inputSchema": t["inputSchema"],
            }
            if t.get("title"):
                item["title"] = t["title"]
            if t.get("_meta"):
                item["_meta"] = t["_meta"]
            mcp_tools.append(item)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": mcp_tools},
        }

    if method == "tools/call":
        tname = params.get("name") or ""
        targs = params.get("arguments") or {}
        res = dispatch_tool(tname, targs, ctx)
        is_err = not bool(res.get("ok", True))
        if tname == "meshkit_viewer3d_data":
            # Never duplicate multi-MB base64 inside content[0].text; keep full payload ONLY in structuredContent
            slim = {k: v for k, v in res.items() if k != "bin_gz_b64"}
            txt = json.dumps(slim, ensure_ascii=False, separators=(",", ":"), default=str)
        else:
            txt = json.dumps(res, ensure_ascii=False, indent=2, default=str)
            if len(txt) > 60000:
                compact = dict(res)
                if isinstance(compact.get("contacts"), list) and len(compact["contacts"]) > 60:
                    compact["contacts"] = compact["contacts"][:60]
                    compact["contacts_note"] = f"已截断至前 60/{len(res['contacts'])} 条问题置顶项，完整数据请查看网页或传筛选参数"
                txt = json.dumps(compact, ensure_ascii=False, indent=2, default=str)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": txt}],
                "structuredContent": res,
                "isError": is_err,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


# ============================================================================
# 4. OpenAPI 3.1.0 规范自动生成（供 Dify / Coze / GPT Actions / n8n 导入）
# ============================================================================
def build_openapi_spec(base_url: str = "http://127.0.0.1:8765") -> Dict[str, Any]:
    paths: Dict[str, Any] = {
        "/api/v1/tools": {
            "get": {
                "operationId": "listMeshKitTools",
                "summary": "列出 MeshKit AI 全部可调用工具与参数 Schema",
                "responses": {"200": {"description": "工具目录列表"}},
            }
        }
    }
    for t in TOOLS:
        if t.get("app_only"):
            continue
        op_path = f"/api/v1/tools/{t['name']}"
        paths[op_path] = {
            "post": {
                "operationId": t["name"],
                "summary": f"[{t['category']}] {t['description'][:72]}",
                "description": t["description"],
                "tags": [t["category"]],
                "requestBody": {
                    "required": False,
                    "content": {
                        "application/json": {
                            "schema": t["inputSchema"],
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "JSON 执行结果（ok=true 表示成功）",
                        "content": {
                            "application/json": {
                                "schema": {"type": "object"}
                            }
                        },
                    }
                },
            }
        }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "MeshKit AI — ANSYS CAE Automation API",
            "version": SERVER_VERSION,
            "description": (
                "统一对外 AI 对接接口，支持外部 AI 软件（Cursor / Claude / Windsurf / Cherry Studio / "
                "Dify / Coze / n8n / 自定义 Agent）直接调用 ANSYS SpaceClaim、Mechanical 与 Fluent 自动化能力。"
                "同时提供标准 MCP 协议端点 POST /mcp。"
            ),
        },
        "servers": [{"url": base_url.rstrip("/"), "description": "MeshKit AI Local Server"}],
        "paths": paths,
    }


def build_integration_snippets(base_url: str, root_dir: str, python_exe: str) -> Dict[str, Any]:
    """生成各大主流 AI 软件即拷即用的接入配置片段"""
    base = base_url.rstrip("/")
    stdio_script = os.path.join(root_dir, "app", "meshkit_mcp_stdio.py")
    return {
        "mcp_http_url": f"{base}/mcp",
        "openapi_url": f"{base}/openapi.json",
        "tools_list_url": f"{base}/api/v1/tools",
        "stdio_script": stdio_script,
        "python_exe": python_exe,
        "configs": {
            "mcp_http": {
                "label": "MCP HTTP（Cursor / Windsurf / Cherry Studio / Antigravity / Dify）",
                "json": json.dumps({
                    "mcpServers": {
                        "meshkit-ai": {
                            "url": f"{base}/mcp"
                        }
                    }
                }, ensure_ascii=False, indent=2),
            },
            "mcp_stdio": {
                "label": "MCP Stdio（Claude Desktop / Claude Code / Codex / 通用客户端）",
                "json": json.dumps({
                    "mcpServers": {
                        "meshkit-ai": {
                            "command": python_exe,
                            "args": [stdio_script]
                        }
                    }
                }, ensure_ascii=False, indent=2),
            },
            "rest_curl": {
                "label": "通用 REST / OpenAPI（Dify / Coze / n8n / Python 脚本）",
                "json": (
                    f"# 1. OpenAPI 自动导入地址（Dify / Coze / GPT Actions 直接粘贴）：\n"
                    f"{base}/openapi.json\n\n"
                    f"# 2. 直接调用任意工具示例（POST /api/v1/tools/<工具名>）：\n"
                    f"curl -X POST {base}/api/v1/tools/meshkit_status -H \"Content-Type: application/json\" -d \"{{}}\"\n"
                    f"curl -X POST {base}/api/v1/tools/mech_analyze_contacts -H \"Content-Type: application/json\" -d '{{\"gap_tol_mm\": 3.0}}'"
                ),
            },
        },
    }
