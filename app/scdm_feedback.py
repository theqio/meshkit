# -*- coding: utf-8 -*-
"""
MeshKit Mechanical -> SpaceClaim Mesh Error Feedback Receiver
==============================================================
Receives mesh failure / quality analysis reports from ANSYS Mechanical
(web UI, Python bridge, or external AI assistants), parses 3D defect
coordinates and repair recommendations, persists them in an inbox queue,
and bridges directly to SpaceClaim 3D highlighting, auto-repair, and AI handoff.
"""
import os
import re
import json
import time
import uuid
import tempfile
import threading

_LOCK = threading.RLock()


def _inbox_path(app_dir: str) -> str:
    ipc_dir = os.path.join(app_dir, "ipc")
    os.makedirs(ipc_dir, exist_ok=True)
    return os.path.join(ipc_dir, "mesh_feedback_inbox.json")


def _mirror_path() -> str:
    return os.path.join(tempfile.gettempdir(), "meshkit_mesh_feedback.json")


def _load(app_dir: str) -> list:
    p = _inbox_path(app_dir)
    if not os.path.isfile(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return list(data.get("items") or [])
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def _save(app_dir: str, items: list):
    # Keep most recent 50 items
    items = items[:50]
    p = _inbox_path(app_dir)
    payload = {
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pending_count": sum(1 for x in items if x.get("status") == "pending"),
        "items": items,
    }
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    try:
        mp = _mirror_path()
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


_RE_XYZ_LABELED = re.compile(
    r"X\s*[:=]\s*(-?\d+(?:\.\d+)?)\s*(?:mm)?\s*[,，;；\s]+\s*"
    r"Y\s*[:=]\s*(-?\d+(?:\.\d+)?)\s*(?:mm)?\s*[,，;；\s]+\s*"
    r"Z\s*[:=]\s*(-?\d+(?:\.\d+)?)\s*(?:mm)?",
    re.I,
)
_RE_XYZ_TUPLE = re.compile(
    r"[（(]\s*(-?\d+(?:\.\d+)?)\s*[,，]\s*(-?\d+(?:\.\d+)?)\s*[,，]\s*(-?\d+(?:\.\d+)?)\s*[）)]\s*(?:mm|MM)?"
)


def _extract_coords_from_text(text: str) -> list:
    coords = []
    if not text:
        return coords

    def _add(x, y, z, ctx_line=""):
        pt = [round(float(x), 2), round(float(y), 2), round(float(z), 2)]
        # Deduplicate coordinates within 3 mm
        for c in coords:
            o = c["coord"]
            if abs(o[0] - pt[0]) <= 3.0 and abs(o[1] - pt[1]) <= 3.0 and abs(o[2] - pt[2]) <= 3.0:
                return
        coords.append({"coord": pt, "context": ctx_line.strip()[:140]})

    for line in text.splitlines():
        found_in_line = False
        for m in _RE_XYZ_LABELED.finditer(line):
            _add(m.group(1), m.group(2), m.group(3), line)
            found_in_line = True
        if not found_in_line:
            for m in _RE_XYZ_TUPLE.finditer(line):
                # Require at least one coordinate > 10 or 'mm' / '坐标' / '位置' in line to avoid matching version numbers
                vals = [abs(float(m.group(1))), abs(float(m.group(2))), abs(float(m.group(3)))]
                if max(vals) >= 10.0 or ("mm" in line.lower()) or ("坐标" in line) or ("位置" in line):
                    _add(m.group(1), m.group(2), m.group(3), line)
    return coords


def _coord_to_bbox(coord, half_mm=45.0):
    x, y, z = float(coord[0]), float(coord[1]), float(coord[2])
    return [
        round(x - half_mm, 2), round(y - half_mm, 2), round(z - half_mm, 2),
        round(x + half_mm, 2), round(y + half_mm, 2), round(z + half_mm, 2),
    ]


def _extract_summary_fields(raw_text: str) -> dict:
    """Parse common Markdown/text Mechanical error analysis into structured fields."""
    out = {"title": "", "model": "", "error_message": "", "defects": []}
    if not raw_text:
        return out
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if lines:
        first = lines[0].lstrip("#").strip()
        out["title"] = first[:80]
    m_mod = re.search(r"(?:模型|Model|Body)[：:\s]+([^\s）)\n]+)", raw_text, re.I)
    if m_mod:
        out["model"] = m_mod.group(1).strip()
    m_err = re.search(r"(?:报错|错误|Error)[：:\s]*\n?\s*`?([^`\n]{8,240})`?", raw_text, re.I)
    if m_err:
        out["error_message"] = m_err.group(1).strip()
    elif "intersecting" in raw_text.lower():
        for ln in lines:
            if "intersecting" in ln.lower():
                out["error_message"] = ln.strip("` ")[:220]
                break

    # Extract section-level or coordinate-level defects
    coords = _extract_coords_from_text(raw_text)
    for idx, c in enumerate(coords):
        ctx = c["context"]
        sev = "critical" if any(k in ctx for k in ("必改", "元凶", "自交", "零厚度", "夹缝", "失败", "intersect")) else "warn"
        out["defects"].append({
            "title": "缺陷位置 #%d" % (idx + 1),
            "severity": sev,
            "coord": c["coord"],
            "bbox": _coord_to_bbox(c["coord"], 50.0),
            "description": re.sub(r"^[-*#\d.\s]+", "", ctx)[:160],
            "fix_advice": "",
        })
    return out


def list_feedback(app_dir: str) -> dict:
    with _LOCK:
        items = _load(app_dir)
    pending = sum(1 for x in items if x.get("status") == "pending")
    return {
        "ok": True,
        "pending_count": pending,
        "total_count": len(items),
        "endpoint": "http://127.0.0.1:8765/api/scdm/mesh_feedback",
        "items": items,
    }


def submit_feedback(app_dir: str, payload: dict) -> dict:
    if not isinstance(payload, dict):
        payload = {"markdown": str(payload or "")}

    raw_md = (
        payload.get("raw_markdown")
        or payload.get("markdown")
        or payload.get("analysis")
        or payload.get("text")
        or payload.get("content")
        or ""
    ).strip()

    parsed = _extract_summary_fields(raw_md)
    title = (payload.get("title") or "").strip() or parsed["title"] or "Mechanical 划网错误修改建议"
    model = (payload.get("model") or "").strip() or parsed["model"] or ""
    error_msg = (payload.get("error_message") or payload.get("error") or "").strip() or parsed["error_message"] or ""
    advice = (payload.get("advice") or payload.get("suggestion") or "").strip()
    source = (payload.get("source") or "mechanical").strip()
    failed_bodies = payload.get("failed_bodies") or []

    # Merge explicit defects + auto-extracted coordinate defects
    defects = []
    for d in (payload.get("defects") or []):
        if not isinstance(d, dict):
            continue
        item = {
            "title": str(d.get("title") or "几何缺陷").strip()[:100],
            "severity": str(d.get("severity") or "critical").strip().lower(),
            "coord": d.get("coord") if (isinstance(d.get("coord"), list) and len(d.get("coord")) == 3) else None,
            "bbox": d.get("bbox") if (isinstance(d.get("bbox"), list) and len(d.get("bbox")) == 6) else None,
            "description": str(d.get("description") or d.get("detail") or "").strip()[:300],
            "fix_advice": str(d.get("fix_advice") or d.get("advice") or "").strip()[:300],
        }
        if item["coord"] and not item["bbox"]:
            item["bbox"] = _coord_to_bbox(item["coord"], 50.0)
        defects.append(item)

    if not defects and parsed["defects"]:
        defects = parsed["defects"]

    # Collect all 3D highlight_bboxes
    hl_bboxes = []
    for b in (payload.get("highlight_bboxes") or []):
        if isinstance(b, list) and len(b) == 6:
            hl_bboxes.append([round(float(v), 2) for v in b])
    for d in defects:
        if d.get("bbox") and d["bbox"] not in hl_bboxes:
            hl_bboxes.append(d["bbox"])

    full_blob = "\n".join([title, error_msg, advice, raw_md] + [
        (d.get("title", "") + " " + d.get("description", "") + " " + d.get("fix_advice", ""))
        for d in defects
    ]).lower()

    can_heal_slivers = any(k in full_blob for k in (
        "sliver", "极窄", "细条", "小面", "small face", "extra edge", "skewness", "aspect ratio", "锥面", "碎面"
    ))
    can_reextract_tank = any(k in full_blob for k in (
        "零厚度", "零间隙", "夹缝", "弯头", "fluid_domain", "volume extract", "intersecting", "自交", "储罐"
    ))

    if not raw_md and (error_msg or advice or defects or failed_bodies):
        parts = [f"### {title}"]
        if model:
            parts.append(f"- 模型：`{model}`")
        if error_msg:
            parts.append(f"- Mechanical 报错：`{error_msg}`")
        if failed_bodies:
            parts.append(f"- 失败体（{len(failed_bodies)} 个）：" + "、".join([str(x) for x in failed_bodies[:20]]))
        if advice:
            parts.append(f"- 修改意见：{advice}")
        for idx, d in enumerate(defects, 1):
            c_str = f" 坐标 {d['coord']} mm" if d.get("coord") else ""
            parts.append(f"{idx}. **{d['title']}**{c_str}：{d['description']} {d['fix_advice']}".strip())
        raw_md = "\n".join(parts)

    rec = {
        "id": "mfb_" + uuid.uuid4().hex[:8],
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "status": "pending",
        "source": source,
        "title": title,
        "model": model,
        "error_message": error_msg,
        "advice": advice,
        "failed_bodies": [str(x) for x in failed_bodies[:40]],
        "defects": defects,
        "highlight_bboxes": hl_bboxes,
        "raw_markdown": raw_md[:12000],
        "can_heal_slivers": bool(can_heal_slivers),
        "can_reextract_tank": bool(can_reextract_tank),
        "resolution_note": "",
        "resolved_at": "",
    }

    with _LOCK:
        items = _load(app_dir)
        # Deduplicate if an identical pending item is already at the top
        if items and items[0].get("status") == "pending" and items[0].get("raw_markdown") == rec["raw_markdown"]:
            items[0]["created_at"] = rec["created_at"]
            items[0]["source"] = rec["source"]
            rec = items[0]
            _save(app_dir, items)
            pending = sum(1 for x in items if x.get("status") == "pending")
            return {
                "ok": True,
                "id": rec["id"],
                "item": rec,
                "deduplicated": True,
                "pending_count": pending,
                "message": "已刷新 SpaceClaim 网页端收件箱中的同内容待修复反馈",
            }
        items.insert(0, rec)
        _save(app_dir, items)
        pending = sum(1 for x in items if x.get("status") == "pending")

    return {
        "ok": True,
        "id": rec["id"],
        "item": rec,
        "pending_count": pending,
        "message": "已成功投递到 SpaceClaim 网页端改模收件箱",
    }


def update_feedback(app_dir: str, fid: str, status: str, note: str = "") -> dict:
    with _LOCK:
        items = _load(app_dir)
        target = None
        for x in items:
            if x.get("id") == fid:
                x["status"] = status
                if note:
                    x["resolution_note"] = note[:500]
                if status in ("fixed", "dismissed"):
                    x["resolved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                else:
                    x["resolved_at"] = ""
                target = x
                break
        if target is None:
            return {"ok": False, "error": "未找到该条反馈记录"}
        _save(app_dir, items)
        pending = sum(1 for x in items if x.get("status") == "pending")
    return {"ok": True, "item": target, "pending_count": pending}


def delete_feedback(app_dir: str, fid: str) -> dict:
    with _LOCK:
        items = _load(app_dir)
        new_items = [x for x in items if x.get("id") != fid]
        _save(app_dir, new_items)
        pending = sum(1 for x in new_items if x.get("status") == "pending")
    return {"ok": True, "pending_count": pending, "total_count": len(new_items)}


def clear_feedback(app_dir: str, only_resolved: bool = False) -> dict:
    with _LOCK:
        items = _load(app_dir)
        if only_resolved:
            new_items = [x for x in items if x.get("status") == "pending"]
        else:
            new_items = []
        _save(app_dir, new_items)
        pending = sum(1 for x in new_items if x.get("status") == "pending")
    return {"ok": True, "pending_count": pending, "total_count": len(new_items)}


def build_feedback_handoff(app_dir: str, fid: str, model_path: str = "", scdm_selection=None) -> dict:
    with _LOCK:
        items = _load(app_dir)
        item = next((x for x in items if x.get("id") == fid), None)
    if not item:
        return {"ok": False, "error": "未找到该条反馈记录"}

    handoff_path = os.path.join(tempfile.gettempdir(), "meshkit_ai_handoff.json")
    payload = {
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "kind": "mechanical_mesh_feedback",
        "feedback_id": fid,
        "scdm_model_path": model_path or "",
        "feedback": item,
        "scdm_selection": scdm_selection or [],
        "workspace_dir": app_dir,
    }
    with open(handoff_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    lines = [
        "【来自 MeshKit Mechanical 划网反馈端口的 SpaceClaim 改模任务】",
        f"- 反馈标题：{item.get('title') or ''}",
        f"- 当前 SpaceClaim 文档：{model_path or item.get('model') or '（当前打开文档）'}",
        f"- 交接文件：{handoff_path}",
    ]
    if item.get("error_message"):
        lines.append(f"- Mechanical 报错：{item['error_message']}")
    if item.get("defects"):
        lines.append("- 解析到的缺陷坐标与说明：")
        for idx, d in enumerate(item["defects"], 1):
            c = f" ({d['coord'][0]}, {d['coord'][1]}, {d['coord'][2]}) mm" if d.get("coord") else ""
            lines.append(f"  {idx}. {d.get('title','')}{c}：{d.get('description','')} {d.get('fix_advice','')}".strip())
    if item.get("raw_markdown"):
        lines.append("\n--- 完整分析意见 ---\n" + item["raw_markdown"][:3500])
    lines.append("\n请在当前打开的 SpaceClaim 模型中按上述坐标完成几何修复、保存，并在需要时同步更新 scdm_process.py。")

    return {
        "ok": True,
        "handoff_path": handoff_path,
        "prompt_text": "\n".join(lines),
    }
