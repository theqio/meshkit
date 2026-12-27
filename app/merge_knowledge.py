# -*- coding: utf-8 -*-
"""
merge_knowledge.py —— MeshKit AI 安装/升级时的经验与归类规则无损合并工具

作用：
1. 新机首次安装：直接保留安装包预置的全部经验库、零件归类规则、几何分类模型、工艺记忆、材料库与报告方案，开箱即用。
2. 旧机覆盖升级：将「安装包最新预置规则」与「本机用户此前新积累的规则」按 key/id/name 智能合并，
   既把作者最新沉淀的归类经验带给对方，也不覆盖对方本机新增的个性化规则。
"""
import argparse
import json
import os
import shutil

KNOWLEDGE_FILES = [
    "part_rules.json",
    "geo_model.json",
    "model_memory.json",
    "presets_kb.json",
    "experience.json",
    "scdm_memory.json",
    "model_config__default.json",
    "model_config__tank__default.json",
    "material_library.json",
    "fluent_tank_config.json",
    "report_schemes.json",
]


def _load_json(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return json.load(f)
    except Exception:
        return None


def _save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _merge_list_by_key(seed_list, user_list, key_fn):
    out = []
    seen = set()
    # 先保留用户自定义条目（如果有同 key，用户优先，再补充 seed 里新增的规则）
    for item in (user_list or []):
        k = key_fn(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    for item in (seed_list or []):
        k = key_fn(item)
        if k not in seen:
            seen.add(k)
            out.append(item)
    return out


def merge_single_file(fname, seed_data, user_data):
    """按每个知识文件的结构执行智能合并（返回合并后的数据对象）"""
    if user_data is None:
        return seed_data
    if seed_data is None:
        return user_data

    # 1. part_rules.json: {"rules": {cat_name: ...}} -> 合并类别字典，补全缺失类别
    if fname == "part_rules.json" and isinstance(seed_data, dict) and isinstance(user_data, dict):
        merged = dict(seed_data)
        s_rules = seed_data.get("rules") if isinstance(seed_data.get("rules"), dict) else {}
        u_rules = user_data.get("rules") if isinstance(user_data.get("rules"), dict) else {}
        m_rules = dict(s_rules)
        m_rules.update(u_rules)  # 保留用户改过的类别，同时补充 seed 新增的全部类别
        merged["rules"] = m_rules
        return merged

    # 2. scdm_memory.json: 合并 rules（按文本+scope去重）、preferences、overrides
    if fname == "scdm_memory.json" and isinstance(seed_data, dict) and isinstance(user_data, dict):
        merged = dict(seed_data)
        m_prefs = dict(seed_data.get("preferences") or {})
        m_prefs.update(user_data.get("preferences") or {})
        merged["preferences"] = m_prefs
        merged["rules"] = _merge_list_by_key(
            seed_data.get("rules"),
            user_data.get("rules"),
            lambda r: (str((r or {}).get("scope") or "common"), str((r or {}).get("text") or (r or {}).get("rule") or r).strip()),
        )
        m_ovr = dict(seed_data.get("overrides") or {})
        m_ovr.update(user_data.get("overrides") or {})
        merged["overrides"] = m_ovr
        merged["history"] = list(user_data.get("history") or seed_data.get("history") or [])
        return merged

    # 3. material_library.json: 按材料名合并 materials
    if fname == "material_library.json" and isinstance(seed_data, dict) and isinstance(user_data, dict):
        merged = dict(seed_data)
        merged["materials"] = _merge_list_by_key(
            seed_data.get("materials"),
            user_data.get("materials"),
            lambda m: str((m or {}).get("name") or "").strip().lower(),
        )
        return merged

    # 4. report_schemes.json: 内置方案取最新 seed，用户自建方案全保留
    if fname == "report_schemes.json" and isinstance(seed_data, dict) and isinstance(user_data, dict):
        merged = dict(seed_data)
        s_list = list(seed_data.get("schemes") or [])
        u_list = list(user_data.get("schemes") or [])
        out = []
        seen = set()
        # 内置/seed 方案优先用最新模板，用户新建的非内置方案全部保留
        for s in s_list:
            sid = str((s or {}).get("id") or "")
            if sid and sid not in seen:
                seen.add(sid)
                out.append(s)
        for u in u_list:
            sid = str((u or {}).get("id") or "")
            if sid and sid not in seen:
                seen.add(sid)
                out.append(u)
        merged["schemes"] = out
        return merged

    # 5. model_memory.json: 按 profile name 合并
    if fname == "model_memory.json" and isinstance(seed_data, dict) and isinstance(user_data, dict):
        merged = dict(seed_data)
        merged["profiles"] = _merge_list_by_key(
            seed_data.get("profiles"),
            user_data.get("profiles"),
            lambda p: str((p or {}).get("name") or (p or {}).get("id") or ""),
        )
        return merged

    # 6. experience.json: 合并成功案例列表
    if fname == "experience.json" and isinstance(seed_data, dict) and isinstance(user_data, dict):
        merged = dict(seed_data)
        merged["cases"] = _merge_list_by_key(
            seed_data.get("cases"),
            user_data.get("cases"),
            lambda c: json.dumps(c, ensure_ascii=False, sort_keys=True)[:180],
        )
        return merged

    # 7. geo_model.json: 取样本量更大的模型（通常是安装包最新训练的）
    if fname == "geo_model.json" and isinstance(seed_data, dict) and isinstance(user_data, dict):
        s_n = len(seed_data.get("samples") or [])
        u_n = len(user_data.get("samples") or [])
        return user_data if u_n > s_n else seed_data

    # 8. presets_kb.json / model_config__*.json / fluent_tank_config.json: 保留用户配置并补全 seed 新增键
    if isinstance(seed_data, dict) and isinstance(user_data, dict):
        merged = dict(seed_data)
        for k, v in user_data.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                sub = dict(merged[k])
                sub.update(v)
                merged[k] = sub
            else:
                merged[k] = v
        return merged

    return user_data


def run_merge(app_dir, seed_dir, backup_dir=None):
    merged_files = []
    seeded_files = []
    for fn in KNOWLEDGE_FILES:
        dst = os.path.join(app_dir, fn)
        src_seed = os.path.join(seed_dir, fn) if seed_dir else ""
        src_bak = os.path.join(backup_dir, fn) if backup_dir else ""

        seed_data = _load_json(src_seed) if (src_seed and os.path.isfile(src_seed)) else None
        user_data = _load_json(src_bak) if (src_bak and os.path.isfile(src_bak)) else None

        if user_data is not None and seed_data is not None:
            out = merge_single_file(fn, seed_data, user_data)
            _save_json(dst, out)
            merged_files.append(fn)
        elif seed_data is not None and not os.path.isfile(dst):
            shutil.copy2(src_seed, dst)
            seeded_files.append(fn)
        elif user_data is not None and not os.path.isfile(dst):
            shutil.copy2(src_bak, dst)
            merged_files.append(fn)

    summary = "已内置 %d 份模型经验与归类库" % len(KNOWLEDGE_FILES)
    if merged_files:
        summary += "（升级合并 %d 份本地记忆）" % len(merged_files)
    return {"ok": True, "merged": merged_files, "seeded": seeded_files, "summary": summary}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app-dir", required=True)
    ap.add_argument("--seed-dir", default="")
    ap.add_argument("--backup-dir", default="")
    args = ap.parse_args()
    res = run_merge(args.app_dir, args.seed_dir, args.backup_dir)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
