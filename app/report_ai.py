# -*- coding: utf-8 -*-
"""
report_ai.py —— MeshKit AI 驱动的仿真报告生成编排引擎
流程：
  1. 汇总当前模型真实定量指标、实测载荷、材料与动态许用应力、红区热点、用户定制要求及章节大纲
  2. 通过免 API Key 的 ai_relay 通道自动发给在线直连 AI（DeepSeek Harness 插件 / Antigravity / Codex）
  3. 后台异步等待 AI 返回结构化 JSON 工程分析正文（实时推送进度给前端）
  4. 解析 AI 分析结果并自动调用 report_generator 排版生成带高清云图 + 6 列汇总表的精简 Word 报告 + 4 项排版质检
"""
import copy
import json
import os
import re
import threading
import time
import uuid
from urllib.parse import quote

import ai_relay as _ar
import report_generator as _rg

_LOCK = threading.RLock()
_JOBS = {}


def _resolve_img(rep_root, v):
    s = str(v or "").strip()
    if not s:
        return ""
    cand = os.path.abspath(s) if os.path.isabs(s) else os.path.abspath(os.path.join(rep_root, s))
    return cand if (cand.startswith(rep_root + os.sep) and os.path.isfile(cand)) else ""


def _pick_target_ai(ipc_dir, requested="auto"):
    req = str(requested or "auto").strip().lower()
    if req in ("deepseek_harness", "antigravity", "codex"):
        return req
    st = _ar.get_agents_status(ipc_dir)
    agents = {a["id"]: a for a in (st.get("agents") or [])}
    # 优先选响应最快且直连在线的 AI（DeepSeek Harness 原生插件约 4~8s，其次 Antigravity 直连，再次 Codex CLI）
    if agents.get("deepseek_harness", {}).get("direct"):
        return "deepseek_harness"
    if agents.get("antigravity", {}).get("direct"):
        return "antigravity"
    if agents.get("codex", {}).get("direct"):
        return "codex"
    return "deepseek_harness"


def _build_ai_report_prompt(payload, solver_type):
    use_custom = bool(payload.get("use_custom_chapters") and payload.get("custom_chapters"))
    is_fluent = (solver_type == "fluent")
    is_marine = (not is_fluent) and (str(payload.get("report_mode") or "universal").lower() == "marine_tank")

    # 精简送给 AI 的工程数据，去重图片路径避免浪费 token
    cases_clean = []
    for c in (payload.get("cases") or []):
        cc = {k: v for k, v in c.items() if not k.endswith("_image") and k != "custom_images"}
        cases_clean.append(cc)

    rz = payload.get("red_zones") or {}
    rz_brief = None
    if isinstance(rz, dict) and rz.get("points"):
        rz_brief = {
            "allowable_mpa": rz.get("allowable_mpa"),
            "total_over_nodes": rz.get("total_over_nodes"),
            "ext_count": rz.get("ext_count"),
            "int_count": rz.get("int_count"),
            "top_points": [
                {"label": p.get("label"), "zone": p.get("zone_cn"), "tank": p.get("tank"),
                 "desc": p.get("desc"), "stress_mpa": p.get("stress_mpa"), "ratio": p.get("ratio")}
                for p in (rz.get("points") or [])[:12]
            ],
        }

    eng_data = {
        "solver_type": solver_type,
        "report_mode": payload.get("report_mode") or ("fluent_cfd" if is_fluent else "universal"),
        "project_name": payload.get("project_name") or "",
        "material": {
            "name": payload.get("material_name") or "",
            "yield_mpa": payload.get("yield_mpa"),
            "safety_factor": payload.get("safety_factor"),
            "allowable_mpa": payload.get("allowable_mpa"),
        } if not is_fluent else None,
        "fluent_setup": {
            "turbulence": payload.get("turbulence") or "",
            "medium_desc": payload.get("medium_desc") or "",
            "inlet_zone": payload.get("inlet_zone") or "",
        } if is_fluent else None,
        "total_nodes": payload.get("total_nodes") or 0,
        "total_elements": payload.get("total_elements") or 0,
        "active_loads": (payload.get("active_loads") or [])[:10],
        "cases": cases_clean,
        "red_zones_summary": rz_brief,
        "user_requirements": payload.get("user_requirements") or "",
    }

    rules = [
        "你是资深 CAE/CFD 仿真工程师，请根据下方提供的真实仿真数据与用户要求，撰写直接用于领导审阅版 Word 报告的精炼专业中文分析正文。",
        "铁律（必须严格遵守）：",
        "1. 语言干练、客观、数据精确（严禁编造输入中不存在的数值）；",
        "2. 严守“四不做”：不要写支座反力表、不要写发散性结构优化建议大段文字、不要写收敛迭代细节、不要在无应变图时误写“应变”（应写“应力及位移”）；",
        "3. 必须严格输出一个合法的 ```json ... ``` 代码块，除该 JSON 块外不要输出其他废话，以便程序自动排版生成 Word 报告。",
    ]

    if use_custom:
        ch_specs = [
            {
                "index": i + 1,
                "title": c.get("title"),
                "attach": c.get("attach") or "none",
                "user_hint": c.get("content") or "",
                "shot_desc": c.get("shot_desc") or "",
                "attached_images": [img.get("title") or img.get("filename") for img in (c.get("images") or []) if isinstance(img, dict)],
            }
            for i, c in enumerate(payload.get("custom_chapters") or [])
        ]
        schema_hint = {
            "chapters": [
                {
                    "title": "严格保持用户指定的章节标题",
                    "paragraphs": [
                        "普通段落直接写文本（每段精炼 1~3 句）",
                        "- 需要排成项目符号的条目以 '- ' 开头"
                    ],
                }
            ],
            "case_analyses": [
                {
                    "case_name": "与输入 cases 中一致的工况名",
                    "overview_para": "该工况整体指标与核心特征 1 段精炼分析",
                    "key_analysis_para": "关键部位/许用应力对比或流场特征 1 段精炼分析",
                    "verdict": "简短结论(如 满足要求 / 局部超限 / 流场稳定)",
                }
            ],
        }
        prompt = (
            "\n".join(rules)
            + "\n\n【用户自定义章节大纲（请严格按此章数与每章标题撰写）】\n"
            + json.dumps(ch_specs, ensure_ascii=False, indent=2)
            + "\n\n【实测仿真工程数据】\n```json\n"
            + json.dumps(eng_data, ensure_ascii=False, indent=2)
            + "\n```\n\n【必须返回的 JSON 结构】\n```json\n"
            + json.dumps(schema_hint, ensure_ascii=False, indent=2)
            + "\n```"
        )
        return prompt

    if is_fluent:
        schema_hint = {
            "simplify_desc": "1 段流体域几何简化与边界划分说明",
            "target_desc": "1 段本次流体仿真目标说明",
            "model_bullets": ["求解器与湍流模型短句", "进出口与壁面边界短句", "介质与物理模型短句", "监测截面与分析重点短句"],
            "case_analyses": [
                {
                    "case_name": "对应输入工况名",
                    "analysis_para": "结合压降、流速、组分/温度与用户要求撰写 1 段精炼流场分析",
                    "verdict": "简短结论(如 流场均匀达平衡)",
                }
            ],
            "conclusions": ["精炼结论 1", "精炼结论 2", "精炼结论 3"],
        }
    else:
        schema_hint = {
            "simplify_desc": "1 段模型工程简化原则说明",
            "target_desc": "1 段本次仿真工况与目标说明",
            "mesh_bullets": ["网格短句 1", "网格短句 2", "网格短句 3", "网格短句 4"],
            "bc_bullets": ["接触/约束/载荷真实边界短句 1", "短句 2", "短句 3"],
            "case_analyses": [
                {
                    "case_name": "对应输入工况名",
                    "overview_para": "第 1 段：客观简述整体最大等效应力、整体最大位移、关键件位移/应力等核心指标",
                    "key_analysis_para": "第 2 段：严格按当前材料许用应力（非固定值）评估超限红区部位与主体安全情况",
                }
            ],
            "compare_bullets": ["横向对比要点 1（最不利工况）", "对比要点 2", "对比要点 3（共性高应力区）"],
            "conclusions": ["精炼结论 1", "精炼结论 2", "精炼结论 3", "精炼结论 4"],
        }
        if is_marine:
            rules.append("4. 当前为海运储罐多工况精简模板：每工况严格保留 2 段文字，突出无钢筋纯钢壳按当前许用应力评估结果。")

    prompt = (
        "\n".join(rules)
        + "\n\n【实测仿真工程数据】\n```json\n"
        + json.dumps(eng_data, ensure_ascii=False, indent=2)
        + "\n```\n\n【必须返回的 JSON 结构】\n```json\n"
        + json.dumps(schema_hint, ensure_ascii=False, indent=2)
        + "\n```"
    )
    return prompt


def _extract_json_from_ai_reply(text):
    s = str(text or "").strip()
    if not s:
        return None
    # 1. 优先匹配 ```json ... ``` 围栏块
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.DOTALL | re.IGNORECASE)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            pass
    # 2. 回退寻找最外层 { ... }
    i0 = s.find("{")
    i1 = s.rfind("}")
    if i0 >= 0 and i1 > i0:
        try:
            return json.loads(s[i0 : i1 + 1])
        except Exception:
            pass
    return None


def _merge_ai_into_report_payload(payload, ai_json, ai_raw_text, solver_type):
    merged = copy.deepcopy(payload)
    if not isinstance(ai_json, dict):
        # 若 AI 返回了纯文本而非 JSON，优雅附加为结论要点，确保不丢分析内容
        clean_lines = [ln.strip().lstrip("-•* ").strip() for ln in str(ai_raw_text or "").splitlines() if ln.strip()]
        if clean_lines:
            if merged.get("use_custom_chapters") and merged.get("custom_chapters"):
                last_ch = merged["custom_chapters"][-1]
                last_ch["content"] = ((last_ch.get("content") or "").strip() + "\n" + "\n".join("- " + x for x in clean_lines[:5])).strip()
            else:
                merged["conclusions"] = clean_lines[:4]
        return merged

    # 1. 合并顶层简述/列表字段
    for k in ("simplify_desc", "target_desc"):
        if isinstance(ai_json.get(k), str) and ai_json[k].strip():
            merged[k] = ai_json[k].strip()
    for lk in ("mesh_bullets", "bc_bullets", "model_bullets", "compare_bullets", "conclusions"):
        if isinstance(ai_json.get(lk), list) and [x for x in ai_json[lk] if str(x).strip()]:
            merged[lk] = [str(x).strip() for x in ai_json[lk] if str(x).strip()]

    # 2. 合并各工况 AI 撰写的分析段落
    ca_list = ai_json.get("case_analyses")
    if isinstance(ca_list, list) and ca_list:
        by_name = {str(x.get("case_name") or "").strip(): x for x in ca_list if isinstance(x, dict)}
        for idx, c in enumerate(merged.get("cases") or []):
            cname = str(c.get("case_name") or "").strip()
            hit = by_name.get(cname) or (ca_list[idx] if idx < len(ca_list) and isinstance(ca_list[idx], dict) else None)
            if not hit:
                continue
            if hit.get("overview_para"):
                c["ai_overview_para"] = str(hit["overview_para"]).strip()
            if hit.get("key_analysis_para"):
                c["ai_key_analysis_para"] = str(hit["key_analysis_para"]).strip()
            if hit.get("analysis_para"):
                c["ai_analysis_para"] = str(hit["analysis_para"]).strip()
            if hit.get("verdict") and not c.get("verdict"):
                c["verdict"] = str(hit["verdict"]).strip()

    # 3. 合并自定义章节大纲 AI 撰写的每章段落
    if merged.get("use_custom_chapters") and isinstance(merged.get("custom_chapters"), list):
        ai_chs = ai_json.get("chapters")
        if isinstance(ai_chs, list) and ai_chs:
            for i, ch in enumerate(merged["custom_chapters"]):
                if i < len(ai_chs) and isinstance(ai_chs[i], dict):
                    paras = ai_chs[i].get("paragraphs")
                    if isinstance(paras, list) and paras:
                        ch["content"] = "\n".join(str(p).strip() for p in paras if str(p).strip())
                    elif isinstance(ai_chs[i].get("content"), str) and ai_chs[i]["content"].strip():
                        ch["content"] = ai_chs[i]["content"].strip()

    return merged


def _worker_ai_generate(job_id, ipc_dir, app_dir, root_dir, payload, solver_type, target_ai, call_bridge_pid_fn=None):
    def _set(patch):
        with _LOCK:
            if job_id in _JOBS:
                _JOBS[job_id].update(patch)
                _JOBS[job_id]["updated_at"] = time.time()

    try:
        label_map = {"deepseek_harness": "DeepSeek Harness", "antigravity": "Antigravity", "codex": "Codex"}
        ag_lbl = label_map.get(target_ai, target_ai)
        rep_root = os.path.abspath(os.path.join(root_dir, "reports"))

        # 阶段 0（可选）：若启用了“按章自动先 AI 截云图”，对填写了 shot_desc 且尚未绑图的章节自动调 AI 截云图！
        if payload.get("auto_capture_missing_shots") and payload.get("use_custom_chapters") and isinstance(payload.get("custom_chapters"), list):
            chs_need = [
                (i, ch) for i, ch in enumerate(payload["custom_chapters"])
                if isinstance(ch, dict) and str(ch.get("shot_desc") or "").strip() and not (ch.get("images") or [])
            ]
            if chs_need and ((solver_type == "fluent") or (payload.get("pid") and call_bridge_pid_fn)):
                cap_map = {}
                for seq_i, (ch_idx, ch) in enumerate(chs_need, start=1):
                    _set({
                        "status": "ai_capturing",
                        "progress": f"第 {seq_i}/{len(chs_need)} 章正在由 {ag_lbl} 按需求自动截云图：{ch.get('title', '')}…",
                    })
                    shot_req = {
                        "solver_type": solver_type,
                        "pid": payload.get("pid"),
                        "target_ai": target_ai,
                        "case_tag": f"ch{ch_idx + 1}_{payload.get('project_name') or 'rep'}",
                        "allowable_mpa": payload.get("allowable_mpa") or 188.0,
                        "max_shots": int(ch.get("max_shots") or 2),
                        "user_requirements": f"本章标题：{ch.get('title', '')}；截图需求：{ch.get('shot_desc', '')}",
                        "surfaces": payload.get("surfaces") or "",
                        "view": payload.get("view") or "isometric",
                        "species_field": payload.get("species_field") or "",
                        "inlet_zone": payload.get("inlet_zone") or "",
                    }
                    sub_jid = "subshot_" + uuid.uuid4().hex[:6]
                    with _LOCK:
                        _JOBS[sub_jid] = {"ok": True, "job_id": sub_jid, "status": "queued", "progress": ""}
                    _worker_ai_shots(sub_jid, ipc_dir, app_dir, root_dir, shot_req, solver_type, target_ai, call_bridge_pid_fn)
                    sub_res = get_ai_report_job(sub_jid)
                    if sub_res.get("status") == "done" and sub_res.get("result"):
                        exps = (sub_res["result"].get("exported") or [])
                        ch["images"] = [
                            {"path": it.get("rel") or it.get("path"), "url": it.get("url") or "",
                             "title": it.get("title") or it.get("filename"), "filename": it.get("filename") or "",
                             "ai_reason": it.get("ai_reason") or "", "sectioned": bool(it.get("sectioned"))}
                            for it in exps
                        ]
                        cap_map[str(ch_idx)] = ch["images"]
                        _set({"captured_chapters": dict(cap_map)})

        prompt = _build_ai_report_prompt(payload, solver_type)
        step_lbl = "7 截图报告 · Fluent AI 分析" if solver_type == "fluent" else "7 截图报告 · Mechanical AI 分析"

        _set({"status": "ai_running", "progress": f"正在将实测数据与各章要求发给 {ag_lbl} 进行深度分析…"})
        sent = _ar.send_message(
            ipc_dir, root_dir,
            target=target_ai,
            message=prompt,
            step="report",
            step_label=step_lbl,
            context={"solver_type": solver_type, "project_name": payload.get("project_name")},
            history=[],
        )
        if not (sent and sent.get("ok") and sent.get("message")):
            raise RuntimeError((sent or {}).get("error") or "投递给 AI 失败")

        msg = sent["message"]
        msg_id = msg["id"]
        _set({
            "msg_id": msg_id,
            "relay_mode": msg.get("mode") or "",
            "progress": msg.get("progress") or f"已发给 {ag_lbl}，等待 AI 分析完成…",
        })

        # 轮询等待 AI 完成分析（最长 180s）
        deadline = time.time() + 180.0
        ai_reply = ""
        reply_agent = ag_lbl
        while time.time() < deadline:
            pr = _ar.poll_message(ipc_dir, msg_id=msg_id)
            m = (pr or {}).get("message") or {}
            st = m.get("status")
            if m.get("progress"):
                prog = str(m["progress"])
                if len(prog) > 120:
                    prog = prog[:120] + "…"
                _set({"progress": f"{ag_lbl}：{prog}"})
            if st == "done":
                ai_reply = m.get("reply") or ""
                reply_agent = m.get("reply_agent") or ag_lbl
                break
            if st == "error":
                raise RuntimeError(m.get("reply") or f"{ag_lbl} 分析返回错误")
            time.sleep(1.2)

        if not ai_reply.strip():
            raise RuntimeError(f"等待 {ag_lbl} 分析超时（180s），请确认对应 AI 在线或改用「仅本地模板速出」")

        _set({"status": "building_docx", "progress": f"{reply_agent} 分析完成，正在排版生成 Word 报告并执行 4 项质检…"})
        ai_json = _extract_json_from_ai_reply(ai_reply)
        merged = _merge_ai_into_report_payload(payload, ai_json, ai_reply, solver_type)

        # 解析图片路径（含每章绑定的 images）并调用 report_generator 生成 Word
        rep_root = os.path.abspath(os.path.join(root_dir, "reports"))
        os.makedirs(rep_root, exist_ok=True)
        for ch in (merged.get("custom_chapters") or []):
            if isinstance(ch, dict) and isinstance(ch.get("images"), list):
                for ci in ch["images"]:
                    if isinstance(ci, dict) and ci.get("path"):
                        ci["path"] = _resolve_img(rep_root, ci.get("path"))
        proj_clean = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff\-]+", "_", str(merged.get("project_name") or "仿真报告")).strip("_")

        if solver_type == "fluent":
            fname = f"{proj_clean}_AI分析Fluent报告_{time.strftime('%Y%m%d_%H%M%S')}.docx"
            out_path = os.path.join(rep_root, fname)
            merged["mesh_image"] = _resolve_img(rep_root, merged.get("mesh_image"))
            for c in (merged.get("cases") or []):
                for ik in ("velocity_image", "pressure_image", "species_image", "temperature_image", "vector_image", "pathlines_image"):
                    if ik in c:
                        c[ik] = _resolve_img(rep_root, c.get(ik))
                if isinstance(c.get("custom_images"), list):
                    for ci in c["custom_images"]:
                        if isinstance(ci, dict) and ci.get("path"):
                            ci["path"] = _resolve_img(rep_root, ci.get("path"))
            res = _rg.generate_fluent_report(out_path, merged)
        else:
            fname = f"{proj_clean}_AI分析仿真报告_{time.strftime('%Y%m%d_%H%M%S')}.docx"
            out_path = os.path.join(rep_root, fname)
            merged["geometry_image"] = _resolve_img(rep_root, merged.get("geometry_image"))
            merged["mesh_image"] = _resolve_img(rep_root, merged.get("mesh_image"))
            for c in (merged.get("cases") or []):
                for ik in ("hydro_image", "loads_image", "total_stress_image", "total_deform_image", "shell_ext_image", "shell_int_image"):
                    if ik in c:
                        c[ik] = _resolve_img(rep_root, c.get(ik))
                if isinstance(c.get("custom_images"), list):
                    for ci in c["custom_images"]:
                        if isinstance(ci, dict) and ci.get("path"):
                            ci["path"] = _resolve_img(rep_root, ci.get("path"))
            res = _rg.generate_executive_report(out_path, merged)

        rel = os.path.relpath(out_path, rep_root).replace("\\", "/")
        # 提取一份简短 AI 分析摘要供网页展示
        preview_lines = []
        if isinstance(ai_json, dict):
            if ai_json.get("chapters"):
                preview_lines = [f"【{ch.get('title','')}】 " + " ".join(ch.get("paragraphs") or [])[:120] for ch in ai_json["chapters"][:6]]
            elif ai_json.get("conclusions"):
                preview_lines = [str(x) for x in ai_json["conclusions"][:4]]
        if not preview_lines:
            preview_lines = [ai_reply[:400]]

        _set({
            "status": "done",
            "progress": f"已由 {reply_agent} 完成深度分析并生成 Word 报告",
            "ai_agent": reply_agent,
            "ai_parsed_json": bool(ai_json),
            "ai_preview": "\n".join(preview_lines),
            "result": {
                "ok": True,
                "filename": fname,
                "rel": rel,
                "docx_path": out_path,
                "download_url": "/api/reports/file?download=1&path=" + quote(rel),
                "figure_count": res.get("figure_count", 0),
                "case_count": res.get("case_count", 0),
                "chapter_count": res.get("chapter_count"),
                "audit": res.get("audit"),
            },
        })
    except Exception as exc:
        _set({
            "status": "error",
            "error": str(exc)[:300],
            "progress": f"AI 报告生成失败：{str(exc)[:180]}",
        })


def start_ai_report_job(ipc_dir, root_dir, payload, app_dir=None, call_bridge_pid_fn=None):
    payload = payload or {}
    solver_type = str(payload.get("solver_type") or "mechanical").strip().lower()
    if solver_type not in ("mechanical", "fluent"):
        solver_type = "mechanical"
    target_ai = _pick_target_ai(ipc_dir, payload.get("target_ai") or "auto")

    job_id = "rep_" + uuid.uuid4().hex[:8]
    now = time.time()
    rec = {
        "ok": True,
        "job_id": job_id,
        "solver_type": solver_type,
        "target_ai": target_ai,
        "status": "queued",
        "progress": "已提交给 AI 分析队列…",
        "msg_id": "",
        "ai_agent": "",
        "ai_preview": "",
        "captured_chapters": {},
        "result": None,
        "error": "",
        "created_at": now,
        "updated_at": now,
    }
    with _LOCK:
        # 仅保留最近 30 个任务记录防止内存增长
        if len(_JOBS) > 30:
            oldest = sorted(_JOBS.keys(), key=lambda k: _JOBS[k].get("created_at", 0))[:-25]
            for k in oldest:
                _JOBS.pop(k, None)
        _JOBS[job_id] = rec

    th = threading.Thread(
        target=_worker_ai_generate,
        args=(job_id, ipc_dir, app_dir or os.path.join(root_dir, "app"), root_dir, copy.deepcopy(payload), solver_type, target_ai, call_bridge_pid_fn),
        daemon=True,
    )
    th.start()
    return dict(rec)


def get_ai_report_job(job_id):
    jid = str(job_id or "").strip()
    with _LOCK:
        rec = _JOBS.get(jid)
        if not rec:
            return {"ok": False, "error": "任务不存在或已过期"}
        return dict(rec)


# ============================================================================
#  AI 智能规划并执行截云图（Mechanical & Fluent：自动选最重要的面 + 自动设剖切面）
# ============================================================================
def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _build_mech_shot_plan_prompt(shot_ctx, payload):
    m = shot_ctx.get("case_metrics") or {}
    bb = shot_ctx.get("model_bbox_m") or [-1.5, -1.2, 0.0, 1.5, 1.2, 2.4]
    fbb = shot_ctx.get("focus_bbox_m") or bb
    allow_mpa = float(payload.get("allowable_mpa") or (m.get("shell_material") or {}).get("allowable_mpa") or 188.0)
    max_shots = int(payload.get("max_shots") or 6)
    user_req = str(payload.get("user_requirements") or "").strip()

    slim_ctx = {
        "project": m.get("project"),
        "analysis_type": m.get("analysis_type"),
        "geometry_oid": shot_ctx.get("geometry_oid"),
        "mesh_oid": shot_ctx.get("mesh_oid"),
        "analysis_oid": shot_ctx.get("analysis_oid"),
        "model_bbox_m": bb,
        "focus_part_bbox_m": fbb,
        "material_allowable_mpa": allow_mpa,
        "case_direction": m.get("case_dir"),
        "active_loads": (m.get("active_loads") or [])[:8],
        "results": [
            {
                "oid": r.get("oid"),
                "name": r.get("name"),
                "category": r.get("category"),
                "max_val": r.get("max_val"),
                "scope_cnt": r.get("scope_cnt"),
                "peak_xyz_m": (shot_ctx.get("peak_coords_m") or {}).get(str(r.get("oid"))),
            }
            for r in (m.get("results") or [])[:14]
        ],
        "user_requirements": user_req or "请挑选最关键的结果与视角，确保最大应力、最大位移与内部结构清晰无遮挡。",
    }

    prompt = (
        "你是资深 ANSYS Mechanical 后处理专家。请根据下方真实模型的三维包围盒、启用的载荷、各结果极值及其峰值节点 3D 坐标（peak_xyz_m），"
        f"为用户规划 {max_shots} 张最清晰、最有工程汇报价值的 1600×900 截图方案（包含哪些最重要的结果/载荷、从哪个角度看最正对受载面/峰值点、哪些必须加 SectionPlane 剖切开看内部）。\n\n"
        "【硬性视觉规范（必须遵守）】\n"
        "1. 相机 view 为从模型指向相机的方向向量，严禁底部仰视：所有外部/等轴测视角必须保证 view[2] >= 0.20（推荐 0.22~0.42），up=[0,0,1]；\n"
        "2. 必须正对最大应力/位移或主要受载那一侧，严禁拍背风面/遮挡面（结合 peak_xyz_m 与 model_bbox_m 中心判断该放 +X/-X/+Y/-Y 哪侧）；\n"
        "3. 该做截面就果断做截面（section 字段传入 {\"center\":[cx,cy,cz], \"dir\":[dx,dy,dz]}，坐标单位为米且必须在包围盒内）：\n"
        "   - 若有 HydrostaticPressure 静液压力：必须纵切剖开（沿 X 中面 dir=[-1,0,0] 配 view=[1,0,0]，或沿 Y 中面 dir=[0,-1,0] 配 view=[0,1,0]）展示内部液面梯度；\n"
        "   - 若壳体/腔体内部底板存在关键应力（如双罐纯钢壳内部底筋或腔体内部）：必须水平剖切（center z 取壳体净高约 60%，dir=[0,0,-1]）并配纯俯视 view=[0,0,1], up=[1,0,0]，确保内部底板一览无余；\n"
        "4. 应力云图 legend 设为 \"allowable\"（按当前动态许用应力标红上限），位移与静液压力设为 \"reset\"，几何/网格/载荷总览设为 \"none\"；结果图统一 show_max=true。\n"
        "5. target_oid 必须严格取自下方 JSON 中真实存在的 geometry_oid / mesh_oid / analysis_oid / active_loads[].oid / results[].oid，严禁编造 oid！\n"
        "6. 请仅返回一个合法的 ```json ... ``` 代码块：\n"
        "```json\n"
        "{\n"
        "  \"plan_summary\": \"一句话说明本次 AI 选景与剖切策略\",\n"
        "  \"shots\": [\n"
        "    {\n"
        "      \"kind\": \"geometry|mesh|hydrostatic|loads|total_stress|total_deform|shell_ext|shell_int|custom\",\n"
        "      \"title\": \"清晰的中文图题\",\n"
        "      \"target_oid\": 8599,\n"
        "      \"view\": [0.60, 0.92, 0.35],\n"
        "      \"up\": [0, 0, 1],\n"
        "      \"enforce_top\": true,\n"
        "      \"section\": null,\n"
        "      \"legend\": \"allowable\",\n"
        "      \"show_max\": true,\n"
        "      \"zoom\": 0.85,\n"
        "      \"reason\": \"为什么选这个面/视角/剖切（1句简洁中文）\"\n"
        "    }\n"
        "  ]\n"
        "}\n"
        "```\n\n"
        "【当前模型实测空间与结果上下文】\n```json\n"
        + json.dumps(slim_ctx, ensure_ascii=False, indent=2)
        + "\n```"
    )
    return prompt


def _build_fluent_shot_plan_prompt(fl_status, payload):
    slim = {
        "species_on": fl_status.get("species_on"),
        "unsteady": fl_status.get("unsteady"),
        "gravity_on": fl_status.get("gravity_on"),
        "inlet_zones": fl_status.get("inlet_zones"),
        "outlet_zones": fl_status.get("outlet_zones"),
        "wall_zones": (fl_status.get("wall_zones") or [])[:10],
        "surfaces": (fl_status.get("surfaces") or [])[:20],
        "saved_config": fl_status.get("saved_config"),
        "user_requirements": str(payload.get("user_requirements") or "请挑选最能看清主流速度场、压降分布、低速死区和组分/温度特征的截面与物理场。"),
    }
    return (
        "你是资深 ANSYS Fluent CFD 后处理专家。请根据下方在线 Fluent 模型的边界区、已有截面与用户要求，"
        "规划 4~6 张最清晰、最有价值的 1600×900 流体后处理云图/矢量/流线方案。\n"
        "只能使用下方 surfaces / zones 中真实存在的名称，物理场 field 仅限 Fluent 标准名（velocity-magnitude / pressure / temperature / 实际组分名如 v5）。\n"
        "请仅返回一个合法的 ```json ... ``` 代码块：\n"
        "```json\n"
        "{\n"
        "  \"plan_summary\": \"一句话说明本次 Fluent 截面与云图选景策略\",\n"
        "  \"kinds\": [\"mesh\", \"velocity_contour\", \"pressure_contour\", \"pathlines\"],\n"
        "  \"surfaces\": [\"plane_xy_io\", \"plane_z_01\"],\n"
        "  \"view\": \"isometric\",\n"
        "  \"species_field\": \"v5\",\n"
        "  \"custom_views\": [\n"
        "    {\"title\": \"进出口中心截面速度云图\", \"field\": \"velocity-magnitude\", \"surfaces\": [\"plane_xy_io\"], \"view\": \"front\", \"reason\": \"正视纵切面最清晰展现主流道与死区\"}\n"
        "  ]\n"
        "}\n"
        "```\n\n"
        "【在线 Fluent 状态】\n```json\n"
        + json.dumps(slim, ensure_ascii=False, indent=2)
        + "\n```"
    )


def _worker_ai_shots(job_id, ipc_dir, app_dir, root_dir, payload, solver_type, target_ai, call_bridge_pid_fn):
    def _set(patch):
        with _LOCK:
            if job_id in _JOBS:
                _JOBS[job_id].update(patch)
                _JOBS[job_id]["updated_at"] = time.time()

    label_map = {"deepseek_harness": "DeepSeek Harness", "antigravity": "Antigravity", "codex": "Codex"}
    ag_lbl = label_map.get(target_ai, target_ai)
    rep_root = os.path.abspath(os.path.join(root_dir, "reports"))

    try:
        if solver_type == "fluent":
            import fluent_report as _fr
            _set({"status": "collecting", "progress": "正在读取在线 Fluent 截面、边界区与物理模型…"})
            fl_st = _fr.get_fluent_post_status(app_dir)
            if not fl_st.get("alive"):
                raise RuntimeError("Fluent 桥接代理未连接，请先打开 Fluent 确认直连在线")
            prompt = _build_fluent_shot_plan_prompt(fl_st, payload)
        else:
            pid_v = payload.get("pid")
            if not pid_v:
                raise RuntimeError("请先选择目标 Mechanical 实例 PID")
            _set({"status": "collecting", "progress": f"正在侦察 Mechanical (PID {pid_v}) 包围盒、载荷与峰值 3D 坐标…"})
            shot_ctx = call_bridge_pid_fn(int(pid_v), "collect_shot_context", {}, timeout=90)
            if not (shot_ctx and shot_ctx.get("ok")):
                raise RuntimeError((shot_ctx or {}).get("error") or "采集 Mechanical 空间上下文失败")
            prompt = _build_mech_shot_plan_prompt(shot_ctx, payload)

        _set({"status": "ai_planning", "progress": f"已把模型空间与峰值位置发给 {ag_lbl}，正在智能规划最佳视角与剖切面…"})
        sent = _ar.send_message(
            ipc_dir, root_dir,
            target=target_ai,
            message=prompt,
            step="report",
            step_label=f"7 截图报告 · AI 智能选景({solver_type})",
            context={"solver_type": solver_type},
            history=[],
        )
        if not (sent and sent.get("ok") and sent.get("message")):
            raise RuntimeError((sent or {}).get("error") or "投递给 AI 失败")

        msg_id = sent["message"]["id"]
        _set({"msg_id": msg_id, "progress": f"等待 {ag_lbl} 输出最佳截图与剖切方案…"})
        deadline = time.time() + 150.0
        ai_reply = ""
        reply_agent = ag_lbl
        while time.time() < deadline:
            pr = _ar.poll_message(ipc_dir, msg_id=msg_id)
            m = (pr or {}).get("message") or {}
            st = m.get("status")
            if m.get("progress"):
                _set({"progress": f"{ag_lbl}：{str(m['progress'])[:110]}"})
            if st == "done":
                ai_reply = m.get("reply") or ""
                reply_agent = m.get("reply_agent") or ag_lbl
                break
            if st == "error":
                raise RuntimeError(m.get("reply") or f"{ag_lbl} 规划失败")
            time.sleep(1.1)

        plan = _extract_json_from_ai_reply(ai_reply)
        if not isinstance(plan, dict):
            raise RuntimeError(f"{reply_agent} 未返回有效 JSON 截图方案，请重试或改用直接截云图")

        plan_summary = str(plan.get("plan_summary") or f"{reply_agent} 已完成最佳视角与剖切规划").strip()

        if solver_type == "fluent":
            import fluent_report as _fr
            _set({"status": "capturing", "plan_summary": plan_summary, "progress": f"{reply_agent} 规划完成，正在控制 Fluent 批量导出 1600×900 高清图…"})
            fl_payload = {
                "case_tag": payload.get("case_tag") or "ai_fluent",
                "kinds": plan.get("kinds") or ["mesh", "velocity_contour", "pressure_contour"],
                "surfaces": plan.get("surfaces") or payload.get("surfaces") or [],
                "view": plan.get("view") or payload.get("view") or "isometric",
                "species_field": plan.get("species_field") or payload.get("species_field") or "",
                "inlet_zone": payload.get("inlet_zone") or "",
                "custom_views": plan.get("custom_views") or [],
            }
            exp = _fr.export_fluent_images(app_dir, root_dir, fl_payload)
            if not (exp and exp.get("ok")):
                raise RuntimeError((exp or {}).get("error") or "Fluent 导出截图失败")
            reason_map = {str(cv.get("title") or ""): str(cv.get("reason") or "") for cv in (plan.get("custom_views") or []) if isinstance(cv, dict)}
            for it in (exp.get("exported") or []):
                it["ai_reason"] = reason_map.get(it.get("title"), plan_summary)
            _set({
                "status": "done",
                "ai_agent": reply_agent,
                "plan_summary": plan_summary,
                "planned_shots": plan,
                "result": exp,
                "progress": f"已由 {reply_agent} 规划并导出 {len(exp.get('exported') or [])} 张 Fluent 高清图",
            })
            return

        # Mechanical: 校验并安全归一化 AI 返回的每个 shot（强护栏：防 Z<0 仰视、防剖切坐标越界）
        bb = shot_ctx.get("model_bbox_m") or [-1.5, -1.2, 0.0, 1.5, 1.2, 2.4]
        allow_mpa = float(payload.get("allowable_mpa") or 188.0)
        raw_shots = plan.get("shots") or []
        if not isinstance(raw_shots, list) or not raw_shots:
            raise RuntimeError(f"{reply_agent} 返回的 shots 列表为空")

        tag = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff\-]+", "_", str(payload.get("case_tag") or f"ai_pid{payload.get('pid')}")).strip("_")
        out_dir = os.path.join(rep_root, f"ai_shots_{tag}_{time.strftime('%Y%m%d_%H%M%S')}")
        os.makedirs(out_dir, exist_ok=True)

        tasks = []
        reason_by_fn = {}
        saved_custom_shots = []
        for idx, s in enumerate(raw_shots[:10], start=1):
            if not isinstance(s, dict) or not s.get("target_oid"):
                continue
            title = str(s.get("title") or f"AI视图_{idx}").strip()
            fn_clean = re.sub(r'[\\/:*?"<>|]+', "_", title)[:44]
            fname = f"AI_{idx:02d}_{fn_clean}.png"
            view = s.get("view")
            if not (isinstance(view, list) and len(view) == 3):
                view = [0.78, 0.82, 0.42]
            else:
                view = [float(view[0]), float(view[1]), float(view[2])]
            up = s.get("up")
            if not (isinstance(up, list) and len(up) == 3):
                up = [0.0, 0.0, 1.0]
            else:
                up = [float(up[0]), float(up[1]), float(up[2])]

            sec = s.get("section")
            clean_sec = None
            if isinstance(sec, dict) and isinstance(sec.get("center"), list) and len(sec["center"]) == 3 and isinstance(sec.get("dir"), list) and len(sec["dir"]) == 3:
                cx = _clamp(float(sec["center"][0]), bb[0] - 0.1, bb[3] + 0.1)
                cy = _clamp(float(sec["center"][1]), bb[1] - 0.1, bb[4] + 0.1)
                cz = _clamp(float(sec["center"][2]), bb[2] - 0.1, bb[5] + 0.1)
                clean_sec = {"center": [round(cx, 3), round(cy, 3), round(cz, 3)],
                             "dir": [float(sec["dir"][0]), float(sec["dir"][1]), float(sec["dir"][2])]}

            # 纵切正视（如静液压力）允许水平正视，其余外部视角强制 Z>=0.20 绝不仰视
            enforce_top = bool(s.get("enforce_top", True))
            if clean_sec and abs(clean_sec["dir"][2]) < 0.2:
                enforce_top = False

            tasks.append({
                "kind": str(s.get("kind") or f"custom_{idx}"),
                "filename": fname,
                "title": title,
                "target_oid": int(s["target_oid"]),
                "view": view,
                "up": up,
                "enforce_top": enforce_top,
                "section": clean_sec,
                "legend": str(s.get("legend") or "reset"),
                "allowable_mpa": allow_mpa,
                "show_max": bool(s.get("show_max", True)),
                "zoom": float(s.get("zoom") or 0.85),
            })
            reason_by_fn[fname] = str(s.get("reason") or "").strip()
            saved_custom_shots.append({
                "target_oid": int(s["target_oid"]),
                "target_match": title,
                "title": title,
                "view": view,
                "up": up,
                "section": clean_sec,
                "section_mode": "custom" if clean_sec else "none",
                "legend": str(s.get("legend") or "reset"),
            })

        _set({
            "status": "capturing",
            "plan_summary": plan_summary,
            "progress": f"{reply_agent} 已规划 {len(tasks)} 张最佳视图（含 {sum(1 for t in tasks if t.get('section'))} 张剖切图），正在控制 Mechanical 渲染导出…",
        })
        exp = call_bridge_pid_fn(
            int(payload["pid"]),
            "export_report_images",
            {"out_dir": out_dir, "allowable_mpa": allow_mpa, "show_max": True, "tasks": tasks},
            timeout=240,
        )
        if not (exp and exp.get("ok")):
            raise RuntimeError((exp or {}).get("error") or "Mechanical 导图失败")

        for it in (exp.get("exported") or []):
            p0 = it.get("path") or ""
            if p0 and os.path.abspath(p0).startswith(rep_root + os.sep):
                rel = os.path.relpath(p0, rep_root).replace("\\", "/")
                it["rel"] = rel
                it["url"] = "/api/reports/file?path=" + quote(rel)
            it["ai_reason"] = reason_by_fn.get(it.get("filename"), "")

        _set({
            "status": "done",
            "ai_agent": reply_agent,
            "plan_summary": plan_summary,
            "reusable_custom_shots": saved_custom_shots,
            "result": exp,
            "progress": f"已由 {reply_agent} 智能规划并导出 {len(exp.get('exported') or [])} 张 1600×900 高清图",
        })
    except Exception as exc:
        _set({"status": "error", "error": str(exc)[:300], "progress": f"AI 智能截图失败：{str(exc)[:180]}"})


def start_ai_shot_job(ipc_dir, app_dir, root_dir, payload, call_bridge_pid_fn):
    payload = payload or {}
    solver_type = str(payload.get("solver_type") or "mechanical").strip().lower()
    if solver_type not in ("mechanical", "fluent"):
        solver_type = "mechanical"
    target_ai = _pick_target_ai(ipc_dir, payload.get("target_ai") or "auto")
    job_id = "shot_" + uuid.uuid4().hex[:8]
    now = time.time()
    rec = {
        "ok": True,
        "job_id": job_id,
        "solver_type": solver_type,
        "target_ai": target_ai,
        "status": "queued",
        "progress": "已提交 AI 智能选景与剖切任务…",
        "plan_summary": "",
        "ai_agent": "",
        "reusable_custom_shots": [],
        "result": None,
        "error": "",
        "created_at": now,
        "updated_at": now,
    }
    with _LOCK:
        _JOBS[job_id] = rec

    th = threading.Thread(
        target=_worker_ai_shots,
        args=(job_id, ipc_dir, app_dir, root_dir, copy.deepcopy(payload), solver_type, target_ai, call_bridge_pid_fn),
        daemon=True,
    )
    th.start()
    return dict(rec)
