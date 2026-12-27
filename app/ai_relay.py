# -*- coding: utf-8 -*-
"""
ai_relay.py —— MeshKit 免 API Key 三端 AI 双向互通引擎
支持：
1. Antigravity：优先通过官方 ConversationService (CreateConversation + GetConversation) 直连发送，
   并自动从本地 brain/<id>/.system_generated/logs/transcript.jsonl 回传真实回复；
2. Codex：自动探测本机 codex CLI（免 Key 复用登录态 `codex exec` 直调），未装 CLI 时走 MCP 双向消息队列；
3. DeepSeek Harness：通过 MeshKit MCP 双向工具 (`meshkit_ai_inbox` / `meshkit_ai_reply`) 与 HTTP 回传接口实现双向互通，
   同时自动写入剪贴板触发指令，方便直接投递并把回答回传到悬浮窗。
"""
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid

_LOCK = threading.RLock()
_RELAY_FILE = "ai_relay.json"
_BRAIN_ROOT = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity", "brain")
_DSH_PLUGIN_HB = {
    "ts": 0.0,
    "version": "",
    "provider": "",
    "model": "",
    "providers": [],
    "pid": 0,
}


def record_dsh_heartbeat(data):
    with _LOCK:
        _DSH_PLUGIN_HB["ts"] = time.time()
        _DSH_PLUGIN_HB["version"] = str((data or {}).get("version") or "1.0.0")
        _DSH_PLUGIN_HB["provider"] = str((data or {}).get("provider") or "")
        _DSH_PLUGIN_HB["model"] = str((data or {}).get("model") or "")
        provs = (data or {}).get("providers")
        _DSH_PLUGIN_HB["providers"] = list(provs) if isinstance(provs, list) else []
        try:
            _DSH_PLUGIN_HB["pid"] = int((data or {}).get("pid") or 0)
        except Exception:
            _DSH_PLUGIN_HB["pid"] = 0
    return {"ok": True, "ts": _DSH_PLUGIN_HB["ts"]}


def _dsh_plugin_state():
    home = os.path.expanduser("~")
    prof_dir = os.path.join(home, ".dsh", "profiles", "desktop")
    plug_dir = os.path.join(prof_dir, "node_modules", "dsh-plugin-meshkit-relay")
    patch_path = os.path.join(prof_dir, "cordis.patch.yml")
    files_ok = os.path.isfile(os.path.join(plug_dir, "index.mjs")) and os.path.isfile(os.path.join(plug_dir, "package.json"))
    patch_ok = False
    if os.path.isfile(patch_path):
        try:
            with open(patch_path, "r", encoding="utf-8", errors="replace") as f:
                patch_ok = ("dsh-plugin-meshkit-relay" in f.read())
        except Exception:
            pass
    with _LOCK:
        hb = dict(_DSH_PLUGIN_HB)
    online = (time.time() - hb["ts"]) < 20.0
    return {
        "profile_exists": os.path.isdir(prof_dir),
        "installed": bool(files_ok and patch_ok),
        "files_ok": files_ok,
        "patch_ok": patch_ok,
        "online": online,
        "version": hb["version"],
        "provider": hb["provider"],
        "model": hb["model"],
        "hb_age_s": round(time.time() - hb["ts"], 1) if hb["ts"] > 0 else None,
        "plugin_dir": plug_dir,
        "patch_path": patch_path,
    }


def install_dsh_plugin(app_dir):
    """将 MeshKit 内置的 DeepSeek Harness 原生直连插件安装到 ~/.dsh/profiles/desktop。"""
    src_dir = os.path.join(app_dir, "dsh_plugin")
    if not os.path.isfile(os.path.join(src_dir, "index.mjs")):
        return {"ok": False, "error": f"插件源文件不存在: {src_dir}"}

    home = os.path.expanduser("~")
    prof_dir = os.path.join(home, ".dsh", "profiles", "desktop")
    if not os.path.isdir(prof_dir):
        return {"ok": False, "error": f"未检测到 DeepSeek Harness 桌面配置目录: {prof_dir}"}

    dest_dir = os.path.join(prof_dir, "node_modules", "dsh-plugin-meshkit-relay")
    os.makedirs(dest_dir, exist_ok=True)
    for fname in ("package.json", "cordis.patch.yml", "index.mjs"):
        sp = os.path.join(src_dir, fname)
        if os.path.isfile(sp):
            shutil.copy2(sp, os.path.join(dest_dir, fname))

    patch_path = os.path.join(prof_dir, "cordis.patch.yml")
    existing = ""
    if os.path.isfile(patch_path):
        with open(patch_path, "r", encoding="utf-8", errors="replace") as f:
            existing = f.read()
        bak_path = patch_path + ".bak"
        if not os.path.isfile(bak_path):
            try:
                shutil.copy2(patch_path, bak_path)
            except Exception:
                pass

    patch_added = False
    if "dsh-plugin-meshkit-relay" not in existing:
        block = (
            '\n- insert:\n'
            '    - id: meshkit-relay\n'
            '      name: "dsh-plugin-meshkit-relay"\n'
        )
        new_txt = (existing.rstrip("\r\n") + block) if existing.strip() else block.lstrip("\n")
        with open(patch_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_txt)
        patch_added = True

    st = _dsh_plugin_state()
    return {
        "ok": True,
        "installed": st["installed"],
        "patch_added": patch_added,
        "plugin_dir": dest_dir,
        "patch_path": patch_path,
        "online": st["online"],
        "message": (
            "DeepSeek Harness 原生直连插件已安装！请重启一次 DeepSeek Harness 即可自动上线并实现免 Key 双向直连。"
            if not st["online"] else
            "DeepSeek Harness 原生直连插件已更新并在线！"
        ),
    }


def claim_message(ipc_dir, msg_id, agent="deepseek_harness", progress="", progress_only=False):
    msg_id = (msg_id or "").strip()
    if not msg_id:
        return {"ok": False, "error": "缺少 msg_id"}
    with _LOCK:
        st = _load_store(ipc_dir)
        for m in st["messages"]:
            if m.get("id") == msg_id:
                cur = m.get("status")
                if progress_only:
                    if cur != "running":
                        return {"ok": False, "error": f"status_is_{cur}"}
                    if progress:
                        m["progress"] = str(progress)
                        m["updated_at"] = time.time()
                        _save_store(ipc_dir, st)
                    return {"ok": True, "message": dict(m)}
                if cur != "pending_relay":
                    return {"ok": False, "error": f"already_{cur}"}
                m["status"] = "running"
                m["mode"] = "dsh_plugin"
                if progress:
                    m["progress"] = str(progress)
                m["updated_at"] = time.time()
                _save_store(ipc_dir, st)
                return {"ok": True, "message": dict(m)}
    return {"ok": False, "error": "not_found"}


def _relay_path(ipc_dir):
    os.makedirs(ipc_dir, exist_ok=True)
    return os.path.join(ipc_dir, _RELAY_FILE)


def _load_store(ipc_dir):
    p = _relay_path(ipc_dir)
    if not os.path.isfile(p):
        return {"messages": []}
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("messages"), list):
            return d
    except Exception:
        pass
    return {"messages": []}


def _save_store(ipc_dir, data):
    p = _relay_path(ipc_dir)
    msgs = (data.get("messages") or [])[-80:]
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"messages": msgs, "updated_at": time.time()}, f, ensure_ascii=False, indent=2)
    try:
        os.replace(tmp, p)
    except Exception:
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"messages": msgs, "updated_at": time.time()}, f, ensure_ascii=False, indent=2)


def _update_msg(ipc_dir, msg_id, patch):
    with _LOCK:
        st = _load_store(ipc_dir)
        for m in st["messages"]:
            if m.get("id") == msg_id:
                m.update(patch)
                m["updated_at"] = time.time()
                _save_store(ipc_dir, st)
                return dict(m)
    return None


def _get_msg(ipc_dir, msg_id):
    with _LOCK:
        st = _load_store(ipc_dir)
        for m in st["messages"]:
            if m.get("id") == msg_id:
                return dict(m)
    return None


def _find_codex_bin():
    try:
        import setup_ai_integrations as _sai
        return _sai.find_codex_binary()
    except Exception:
        pass
    for name in ("codex", "codex.cmd", "codex.exe"):
        p = shutil.which(name)
        if p and os.path.isfile(p):
            return p
    appdata = os.environ.get("APPDATA") or ""
    home = os.path.expanduser("~")
    cands = [
        os.path.join(appdata, "npm", "codex.cmd"),
        os.path.join(appdata, "npm", "codex.exe"),
        os.path.join(home, "Programs", "nodejs", "codex.cmd"),
        os.path.join(home, ".codex", "bin", "codex.exe"),
    ]
    for c in cands:
        if os.path.isfile(c):
            return c
    return ""


def _dsh_status():
    exe = os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs", "DeepSeek Harness", "DeepSeek Harness.exe")
    installed = os.path.isfile(exe) or os.path.isdir(os.path.join(os.path.expanduser("~"), ".dsh"))
    running = False
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq DeepSeek Harness.exe", "/FO", "CSV", "/NH"],
            stderr=subprocess.DEVNULL, timeout=3,
            creationflags=0x08000000, startupinfo=si,
        ).decode("gbk", "replace")
        running = ("deepseek harness" in out.lower())
    except Exception:
        pass
    return {"installed": installed, "running": running}


def _agy_direct_available():
    addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    tok = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    return bool(addr and tok), addr, tok


def _agy_rpc(method, payload, timeout=12):
    ok, addr, tok = _agy_direct_available()
    if not ok:
        raise RuntimeError("未检测到 Antigravity ConversationService 环境变量")
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": tok,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _read_agy_transcript_reply(conv_id):
    """从 Antigravity 官方 transcript.jsonl 读取最新 PLANNER_RESPONSE 文本"""
    tp = os.path.join(_BRAIN_ROOT, conv_id, ".system_generated", "logs", "transcript.jsonl")
    if not os.path.isfile(tp):
        return "", 0
    replies = []
    steps = 0
    try:
        with open(tp, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                s = ln.strip()
                if not s:
                    continue
                steps += 1
                try:
                    d = json.loads(s)
                except Exception:
                    continue
                if d.get("type") == "PLANNER_RESPONSE" and d.get("content"):
                    txt = str(d.get("content")).strip()
                    if txt:
                        replies.append(txt)
    except Exception:
        pass
    if not replies:
        return "", steps
    # 如果最后一条是最终答复（一般较完整），返回最后一条；若有多条阶段汇报+总结，取最后一条
    return replies[-1], steps


def _poll_antigravity_worker(ipc_dir, msg_id, conv_id):
    deadline = time.time() + 240.0
    last_steps = 0
    last_partial = ""
    # 等 1.5 秒让对话启动
    time.sleep(1.5)
    while time.time() < deadline:
        try:
            info = _agy_rpc("GetConversation", {"conversationId": conv_id}, timeout=10)
            conv = info.get("conversation") or info
            st = ((conv.get("state") or {}).get("runState")) or ""
            reply_txt, steps = _read_agy_transcript_reply(conv_id)
            if reply_txt and reply_txt != last_partial:
                last_partial = reply_txt
            if steps != last_steps:
                last_steps = steps
                prog = f"Antigravity 正在处理（已完成 {steps} 步）…"
                if last_partial:
                    prog = last_partial[:120] + ("…" if len(last_partial) > 120 else "")
                _update_msg(ipc_dir, msg_id, {"progress": prog})
            if st == "RUN_STATE_IDLE" and (reply_txt or steps >= 2):
                final_txt = reply_txt or "Antigravity 已完成处理（未输出文本回复，可在 Antigravity 对话列表中查看详情）。"
                _update_msg(ipc_dir, msg_id, {
                    "status": "done",
                    "reply": final_txt,
                    "reply_agent": "Antigravity",
                    "progress": "已完成",
                })
                return
        except Exception as exc:
            _update_msg(ipc_dir, msg_id, {"progress": f"等待 Antigravity 响应中… ({str(exc)[:60]})"})
        time.sleep(1.5)

    # 超时但有部分回复也一并回传
    reply_txt, _ = _read_agy_transcript_reply(conv_id)
    if reply_txt:
        _update_msg(ipc_dir, msg_id, {
            "status": "done",
            "reply": reply_txt + "\n\n（注：Antigravity 后台任务仍在继续，可在 Antigravity 客户端查看后续进展）",
            "reply_agent": "Antigravity",
            "progress": "已回传最新进展",
        })
    else:
        _update_msg(ipc_dir, msg_id, {
            "status": "error",
            "reply": f"等待 Antigravity 回复超时，对话已在 Antigravity 客户端创建（ID: {conv_id}），可直接切换查看。",
            "reply_agent": "Antigravity",
            "progress": "超时",
        })


def _run_codex_worker(ipc_dir, msg_id, codex_bin, prompt_text, root_dir):
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        cmd = [codex_bin, "exec", "--skip-git-repo-check", prompt_text]
        r = subprocess.run(
            cmd, cwd=root_dir, capture_output=True, timeout=180,
            creationflags=0x08000000, startupinfo=si,
        )
        out = (r.stdout or b"").decode("utf-8", "replace").strip()
        err = (r.stderr or b"").decode("utf-8", "replace").strip()
        if r.returncode == 0 and out:
            _update_msg(ipc_dir, msg_id, {
                "status": "done", "reply": out, "reply_agent": "Codex", "progress": "已完成",
            })
        else:
            _update_msg(ipc_dir, msg_id, {
                "status": "error",
                "reply": f"Codex 执行返回错误 (code={r.returncode})：{(err or out)[:400]}",
                "reply_agent": "Codex", "progress": "失败",
            })
    except Exception as exc:
        _update_msg(ipc_dir, msg_id, {
            "status": "error", "reply": f"调用 Codex 失败：{str(exc)[:220]}",
            "reply_agent": "Codex", "progress": "失败",
        })


def _copy_clipboard_silent(text):
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        p = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "[Console]::InputEncoding=[System.Text.UTF8Encoding]::new($false); $s=[Console]::In.ReadToEnd(); Set-Clipboard -Value $s"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=0x08000000, startupinfo=si,
        )
        p.communicate(input=text.encode("utf-8"), timeout=8)
        return p.returncode == 0
    except Exception:
        return False


def get_agents_status(ipc_dir):
    agy_ok, agy_addr, _ = _agy_direct_available()
    codex_bin = _find_codex_bin()
    dsh = _dsh_status()
    dsh_plug = _dsh_plugin_state()

    if dsh_plug["online"]:
        dsh_direct = True
        dsh_mode = "dsh_plugin"
        dsh_badge = "插件直连 · 自动回传"
        dsh_detail = f"原生插件在线 ({dsh_plug['model'] or 'DeepSeek'} @ {dsh_plug['provider'] or 'deepseek-account'}) · 免 Key 自动接收与回传"
    elif dsh_plug["installed"]:
        dsh_direct = False
        dsh_mode = "dsh_plugin_wait_restart"
        dsh_badge = "插件已装 · 重启DSH生效" if dsh["running"] else "插件已装 · 启动DSH直连"
        dsh_detail = "dsh-plugin-meshkit-relay 已安装；重启一次 DeepSeek Harness 后即自动直连"
    else:
        dsh_direct = False
        dsh_mode = "mcp_relay"
        dsh_badge = "可一键装直连插件" if dsh["installed"] else "MCP 互通"
        dsh_detail = "点击安装 DeepSeek Harness 原生直连插件，实现免 Key 自动接收与回传"

    agents = [
        {
            "id": "antigravity",
            "label": "Antigravity",
            "direct": agy_ok,
            "mode": "direct" if agy_ok else "mcp_relay",
            "badge": "直连 · 自动回传" if agy_ok else "MCP 互通",
            "online": agy_ok,
            "detail": f"ConversationService ({agy_addr})" if agy_ok else "通过 MeshKit MCP 双向互通",
        },
        {
            "id": "deepseek_harness",
            "label": "DeepSeek Harness",
            "direct": dsh_direct,
            "mode": dsh_mode,
            "badge": dsh_badge,
            "online": bool(dsh_plug["online"] or dsh["running"]),
            "installed": dsh["installed"],
            "plugin_installed": dsh_plug["installed"],
            "plugin_online": dsh_plug["online"],
            "plugin_model": dsh_plug["model"],
            "detail": dsh_detail,
        },
        {
            "id": "codex",
            "label": "Codex",
            "direct": bool(codex_bin),
            "mode": "cli" if codex_bin else "mcp_relay",
            "badge": "CLI 直连 · 自动回传" if codex_bin else "MCP 互通",
            "online": bool(codex_bin),
            "detail": codex_bin if codex_bin else "通过 MeshKit MCP (meshkit_ai_inbox / meshkit_ai_reply) 双向回传",
        },
    ]
    default_agent = "antigravity" if agy_ok else ("deepseek_harness" if dsh_plug["online"] else ("codex" if codex_bin else "deepseek_harness"))
    return {"ok": True, "default_agent": default_agent, "agents": agents}


def _build_full_prompt(target, step_label, message, context, history, msg_id, need_mcp_reply=False):
    ctx_str = json.dumps(context or {}, ensure_ascii=False, indent=2)[:3600]
    hist_lines = []
    for h in (history or [])[-6:]:
        if isinstance(h, dict) and h.get("content"):
            r_lbl = "用户" if h.get("role") == "user" else "AI"
            hist_lines.append(f"{r_lbl}: {str(h['content'])[:400]}")
    parts = [
        f"【来自 MeshKit AI 悬浮窗 · {step_label} · 消息号 {msg_id}】",
        f"用户提问/指令：\n{message}",
    ]
    if hist_lines:
        parts.append("最近对话上下文：\n" + "\n".join(hist_lines))
    parts.append(f"当前页面实时工程上下文（JSON）：\n```json\n{ctx_str}\n```")
    if need_mcp_reply:
        parts.append(
            f"★ 双向回传要求：完成分析或操作后，请调用 MeshKit MCP 工具 "
            f"`meshkit_ai_reply(msg_id=\"{msg_id}\", reply=\"你的完整回答\", agent=\"{target}\")`"
            f"（或 POST http://127.0.0.1:8765/api/ai/relay/reply），"
            f"这样你的回答会自动显示在用户浏览器的 MeshKit 悬浮 AI 对话框里！"
        )
    else:
        parts.append("请直接用简洁专业的中文回复核心结论与可执行建议（如需核查本机 MeshKit 状态，可访问 http://127.0.0.1:8765）。")
    return "\n\n".join(parts)


def send_message(ipc_dir, root_dir, target, message, step="general", step_label="MeshKit", context=None, history=None):
    target = (target or "antigravity").strip().lower()
    if target not in ("antigravity", "codex", "deepseek_harness"):
        target = "antigravity"
    message = (message or "").strip()
    if not message:
        return {"ok": False, "error": "请输入消息内容"}

    msg_id = "m_" + uuid.uuid4().hex[:8]
    now = time.time()
    rec = {
        "id": msg_id,
        "target": target,
        "step": step,
        "step_label": step_label,
        "user_message": message,
        "context": context or {},
        "history": (history or [])[-6:],
        "status": "running",
        "mode": "mcp_relay",
        "conv_id": "",
        "progress": "",
        "reply": "",
        "reply_agent": "",
        "clipboard": False,
        "trigger_prompt": "",
        "created_at": now,
        "updated_at": now,
    }

    # 1. Antigravity 官方 ConversationService 免 Key 直连（自动发、自动拉回答案！）
    if target == "antigravity":
        agy_ok, _, _ = _agy_direct_available()
        if agy_ok:
            full_prompt = _build_full_prompt(target, step_label, message, context, history, msg_id, need_mcp_reply=False)
            try:
                resp = _agy_rpc("CreateConversation", {
                    "title": f"[MeshKit] {step_label} · {message[:22]}",
                    "model": "flash",
                    "tags": ["meshkit-float"],
                    "prompt": [{"text": full_prompt}],
                }, timeout=15)
                conv = resp.get("conversation") or resp
                conv_id = conv.get("id") or ""
                if conv_id:
                    rec["mode"] = "direct"
                    rec["conv_id"] = conv_id
                    rec["status"] = "running"
                    rec["progress"] = "已直连发送给 Antigravity，正在思考并自动回传…"
                    with _LOCK:
                        st = _load_store(ipc_dir)
                        st["messages"].append(rec)
                        _save_store(ipc_dir, st)
                    th = threading.Thread(target=_poll_antigravity_worker, args=(ipc_dir, msg_id, conv_id), daemon=True)
                    th.start()
                    return {"ok": True, "message": rec}
            except Exception as exc:
                rec["progress"] = f"Antigravity 直连失败({str(exc)[:60]})，已切换为 MCP 双向通道"

    # 2. Codex CLI 免 Key 直连（若本机已安装 codex CLI）
    if target == "codex":
        cbin = _find_codex_bin()
        if cbin:
            full_prompt = _build_full_prompt(target, step_label, message, context, history, msg_id, need_mcp_reply=False)
            rec["mode"] = "cli"
            rec["status"] = "running"
            rec["progress"] = "已调用本机 Codex CLI，正在生成回复…"
            with _LOCK:
                st = _load_store(ipc_dir)
                st["messages"].append(rec)
                _save_store(ipc_dir, st)
            th = threading.Thread(target=_run_codex_worker, args=(ipc_dir, msg_id, cbin, full_prompt, root_dir), daemon=True)
            th.start()
            return {"ok": True, "message": rec}

    # 2.5 DeepSeek Harness 原生 Cordis 插件免 Key 自动直连（插件在线时直接入队由插件秒级接单并回传！）
    if target == "deepseek_harness":
        dsh_plug = _dsh_plugin_state()
        if dsh_plug["online"]:
            rec["mode"] = "dsh_plugin"
            rec["status"] = "pending_relay"
            rec["clipboard"] = False
            rec["progress"] = (
                f"已直连投递给 DeepSeek Harness 插件（{dsh_plug['model'] or 'DeepSeek'}），等待自动接单思考…"
            )
            with _LOCK:
                st = _load_store(ipc_dir)
                st["messages"].append(rec)
                _save_store(ipc_dir, st)
            return {"ok": True, "message": rec}

    # 3. 通用 MCP 双向消息总线（未重启插件的 DeepSeek Harness / 未装 CLI 的 Codex / 独立启动的 Antigravity）
    trigger = _build_full_prompt(target, step_label, message, context, history, msg_id, need_mcp_reply=True)
    clip_ok = _copy_clipboard_silent(trigger)
    # 同时写一份最新交接文件便于外部 AI 直接读
    try:
        hdir = os.path.join(ipc_dir, "handoff")
        os.makedirs(hdir, exist_ok=True)
        with open(os.path.join(hdir, "handoff_latest.txt"), "w", encoding="utf-8") as f:
            f.write(trigger)
    except Exception:
        pass

    target_names = {"deepseek_harness": "DeepSeek Harness", "codex": "Codex", "antigravity": "Antigravity"}
    t_lbl = target_names.get(target, target)
    rec["mode"] = "mcp_relay"
    rec["status"] = "pending_relay"
    rec["clipboard"] = clip_ok
    rec["trigger_prompt"] = trigger
    if target == "deepseek_harness" and _dsh_plugin_state()["installed"]:
        rec["progress"] = (
            f"DeepSeek Harness 直连插件已安装但尚未加载（消息号 {msg_id}）。"
            f"请重启一次 DeepSeek Harness，启动后会自动接收并回传本条消息！"
        )
    else:
        rec["progress"] = (
            f"已投递到「{t_lbl}」双向通道（消息号 {msg_id}）"
            + ("，触发指令已复制到剪贴板；粘贴发送后，AI 回复将通过 MCP 自动回传到本窗口！" if clip_ok else "；等待 AI 通过 meshkit_ai_reply 回传！")
        )
    with _LOCK:
        st = _load_store(ipc_dir)
        st["messages"].append(rec)
        _save_store(ipc_dir, st)
    return {"ok": True, "message": rec}


def list_inbox(ipc_dir, agent="all", status="pending_relay"):
    agent = (agent or "all").strip().lower()
    status = (status or "pending_relay").strip().lower()
    with _LOCK:
        st = _load_store(ipc_dir)
        out = []
        for m in reversed(st["messages"]):
            if agent not in ("all", "") and m.get("target") != agent:
                continue
            if status not in ("all", "") and m.get("status") != status:
                continue
            out.append({
                "id": m.get("id"),
                "target": m.get("target"),
                "step": m.get("step"),
                "step_label": m.get("step_label"),
                "user_message": m.get("user_message"),
                "context": m.get("context"),
                "status": m.get("status"),
                "created_at": m.get("created_at"),
            })
            if len(out) >= 20:
                break
        return {"ok": True, "count": len(out), "messages": out}


def post_reply(ipc_dir, msg_id, reply, agent="external_ai"):
    msg_id = (msg_id or "").strip()
    reply = (reply or "").strip()
    if not reply:
        return {"ok": False, "error": "缺少 reply 内容"}
    if not msg_id:
        # 缺省自动回传给最近一条待回复消息
        with _LOCK:
            st = _load_store(ipc_dir)
            for m in reversed(st["messages"]):
                if m.get("status") in ("pending_relay", "running"):
                    msg_id = m.get("id")
                    break
    if not msg_id:
        return {"ok": False, "error": "未找到对应的待回复消息 msg_id"}
    label_map = {"antigravity": "Antigravity", "codex": "Codex", "deepseek_harness": "DeepSeek Harness"}
    a_lbl = label_map.get((agent or "").strip().lower(), agent or "外部 AI")
    updated = _update_msg(ipc_dir, msg_id, {
        "status": "done",
        "reply": reply,
        "reply_agent": a_lbl,
        "progress": "已收到回复",
    })
    if not updated:
        return {"ok": False, "error": f"找不到消息 {msg_id}"}
    return {"ok": True, "msg_id": msg_id, "reply_agent": a_lbl, "message": updated}


def poll_message(ipc_dir, msg_id=None):
    if msg_id:
        m = _get_msg(ipc_dir, msg_id)
        if not m:
            return {"ok": False, "error": "消息不存在"}
        return {"ok": True, "message": m}
    with _LOCK:
        st = _load_store(ipc_dir)
        return {"ok": True, "messages": st["messages"][-20:]}
