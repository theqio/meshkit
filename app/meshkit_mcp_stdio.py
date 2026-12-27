# -*- coding: utf-8 -*-
"""
meshkit_mcp_stdio.py —— MeshKit AI 标准 MCP Stdio 适配器（零第三方依赖）

用途：让仅支持 Stdio 方式的 AI 客户端（如 Claude Desktop、Claude Code、Codex 等）
通过标准输入/输出（JSON-RPC 2.0）无缝连接本地 MeshKit AI（http://127.0.0.1:8765/mcp）。
若本地 MeshKit 服务尚未启动，本脚本会自动尝试后台拉起 server.py 后再转发请求。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE_URL = os.environ.get("MESHKIT_URL", "http://127.0.0.1:8765").rstrip("/")
MCP_URL = BASE_URL + "/mcp"
APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _ensure_server():
    try:
        urllib.request.urlopen(BASE_URL + "/api/ping", timeout=1.5).read()
        return True
    except Exception:
        pass
    server_py = os.path.join(APP_DIR, "server.py")
    if not os.path.isfile(server_py):
        return False
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            [sys.executable, "-u", server_py],
            cwd=APP_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        for _ in range(25):
            time.sleep(0.25)
            try:
                urllib.request.urlopen(BASE_URL + "/api/ping", timeout=1.0).read()
                return True
            except Exception:
                continue
    except Exception:
        return False
    return False


def _forward(msg: dict) -> dict:
    data = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        MCP_URL,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.URLError:
        if _ensure_server():
            with urllib.request.urlopen(req, timeout=300) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        return {
            "jsonrpc": "2.0",
            "id": msg.get("id"),
            "error": {"code": -32000, "message": f"无法连接 MeshKit AI ({MCP_URL})，请先启动桌面上的 MeshKit AI"},
        }
    except Exception as e:
        return {
            "jsonrpc": "2.0",
            "id": msg.get("id"),
            "error": {"code": -32000, "message": str(e)[:240]},
        }


def main():
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        # Notification without id does not expect a response
        if isinstance(msg, dict) and "id" not in msg and str(msg.get("method", "")).startswith("notifications/"):
            try:
                _forward(msg)
            except Exception:
                pass
            continue
        resp = _forward(msg)
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
