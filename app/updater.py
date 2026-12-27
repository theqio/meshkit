# -*- coding: utf-8 -*-
"""
updater.py —— MeshKit AI 自动检查更新与一键静默升级引擎（纯 Python 标准库）

支持两种更新源（零配置开箱即用）：
1. GitHub Releases（默认公开仓库：theqio/meshkit，免 Token）
   - 自动拉取 https://api.github.com/repos/<owner>/<repo>/releases/latest
   - 若 Release 附带 latest.json，读取精确 sha256 与更新说明；否则直接解析 tag_name / body / MeshKit_AI_Setup.exe 附件
   - 下载阶段内置国内网络兜底加速镜像，下载完毕强制校验 SHA-256（若提供）
2. 自定义 URL 或公司局域网共享路径（如 \\\\192.168.1.10\\Share\\MeshKit\\latest.json）
   - 在 config.json 的 updater.custom_url 中配置即可优先使用
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_GITHUB_REPO = "theqio/meshkit"
DEFAULT_ASSET_NAME = "MeshKit_AI_Setup.exe"
GITHUB_MIRRORS = [
    "",
    "https://ghfast.top/",
    "https://gh-proxy.com/",
]

_CHECK_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_STATE_LOCK = threading.Lock()
_UPDATE_STATE: Dict[str, Any] = {
    "status": "idle",       # idle | downloading | verifying | installing | done | error
    "progress": 0,
    "message": "",
    "error": "",
    "target_version": "",
    "started_at": 0.0,
}


def read_local_version(app_dir: str) -> Dict[str, Any]:
    vp = os.path.join(app_dir, "version.json")
    data: Dict[str, Any] = {
        "version": "2.2.0",
        "build_date": "",
        "github_repo": DEFAULT_GITHUB_REPO,
        "changelog": "",
    }
    if os.path.isfile(vp):
        try:
            with open(vp, "r", encoding="utf-8-sig") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data.update({k: v for k, v in loaded.items() if v is not None})
        except Exception:
            pass
    return data


def parse_semver(ver: str) -> Tuple[int, ...]:
    s = str(ver or "").strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", s)[:4]]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def is_newer_version(latest: str, current: str) -> bool:
    if not latest:
        return False
    return parse_semver(latest) > parse_semver(current)


def _http_get_json(url: str, timeout: float = 8.0, token: str = "") -> Dict[str, Any]:
    headers = {
        "User-Agent": "MeshKit-AI-Updater/2.2",
        "Accept": "application/vnd.github+json, application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def _read_manifest_from_custom(source: str, timeout: float = 6.0, token: str = "") -> Dict[str, Any]:
    src = source.strip()
    if src.lower().startswith(("http://", "https://")):
        return _http_get_json(src, timeout=timeout, token=token)
    # Local / LAN UNC path (e.g. \\192.168.1.10\Share\MeshKit\latest.json or directory)
    manifest_path = os.path.join(src, "latest.json") if os.path.isdir(src) else src
    with open(manifest_path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    if isinstance(data, dict) and data.get("download_url") and not str(data["download_url"]).lower().startswith(("http://", "https://")):
        if not os.path.isabs(str(data["download_url"])):
            data["download_url"] = os.path.join(os.path.dirname(manifest_path), str(data["download_url"]))
    return data


def check_for_update(
    app_dir: str,
    updater_cfg: Optional[Dict[str, Any]] = None,
    force: bool = False,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    """检查 GitHub Releases 或自定义更新源是否有新版本（默认内存缓存 10 分钟）。"""
    now = time.time()
    if not force and _CHECK_CACHE["data"] and (now - _CHECK_CACHE["ts"] < 600.0):
        return dict(_CHECK_CACHE["data"], cached=True)

    local_info = read_local_version(app_dir)
    cur_ver = str(local_info.get("version") or "2.2.0").strip()
    cfg = updater_cfg if isinstance(updater_cfg, dict) else {}
    custom_url = str(cfg.get("custom_url") or "").strip()
    repo = str(cfg.get("github_repo") or local_info.get("github_repo") or DEFAULT_GITHUB_REPO).strip().strip("/")
    token = str(cfg.get("github_token") or "").strip()

    try:
        if custom_url:
            mf = _read_manifest_from_custom(custom_url, timeout=timeout, token=token)
            latest_ver = str(mf.get("version") or "").strip().lstrip("vV")
            dl_url = str(mf.get("download_url") or "").strip()
            sha256 = str(mf.get("sha256") or "").strip().lower()
            changelog = str(mf.get("changelog") or "").strip()
            pub_at = str(mf.get("build_date") or mf.get("published_at") or "").strip()
            res = {
                "ok": True,
                "source": "custom",
                "source_label": custom_url,
                "current_version": cur_ver,
                "latest_version": latest_ver or cur_ver,
                "has_update": is_newer_version(latest_ver, cur_ver) and bool(dl_url),
                "release_name": str(mf.get("name") or f"v{latest_ver}"),
                "changelog": changelog,
                "download_url": dl_url,
                "sha256": sha256,
                "size_bytes": int(mf.get("size_bytes") or 0),
                "published_at": pub_at,
                "html_url": str(mf.get("html_url") or ""),
                "github_repo": repo,
                "custom_url": custom_url,
            }
            _CHECK_CACHE["ts"] = now
            _CHECK_CACHE["data"] = res
            return res

        api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        try:
            rel = _http_get_json(api_url, timeout=timeout, token=token)
        except urllib.error.HTTPError as he:
            if he.code == 404:
                res = {
                    "ok": True,
                    "source": "github",
                    "source_label": f"https://github.com/{repo}",
                    "current_version": cur_ver,
                    "latest_version": cur_ver,
                    "has_update": False,
                    "release_name": "",
                    "changelog": "仓库暂未发布 GitHub Release（首次发布后将自动检测更新）",
                    "download_url": "",
                    "sha256": "",
                    "size_bytes": 0,
                    "published_at": "",
                    "html_url": f"https://github.com/{repo}/releases",
                    "github_repo": repo,
                    "custom_url": "",
                }
                _CHECK_CACHE["ts"] = now
                _CHECK_CACHE["data"] = res
                return res
            raise

        tag = str(rel.get("tag_name") or "").strip()
        latest_ver = tag.lstrip("vV")
        assets = rel.get("assets") if isinstance(rel.get("assets"), list) else []
        exe_asset = None
        mf_asset = None
        for a in assets:
            nm = str(a.get("name") or "")
            if nm.lower() == DEFAULT_ASSET_NAME.lower() or nm.lower().endswith(".exe"):
                if exe_asset is None or nm.lower() == DEFAULT_ASSET_NAME.lower():
                    exe_asset = a
            elif nm.lower() == "latest.json":
                mf_asset = a

        dl_url = str((exe_asset or {}).get("browser_download_url") or "").strip()
        size_bytes = int((exe_asset or {}).get("size") or 0)
        sha256 = ""
        changelog = str(rel.get("body") or "").strip()

        # If Release also attaches latest.json, extract exact sha256 & structured metadata
        if mf_asset and mf_asset.get("browser_download_url"):
            try:
                mf = _http_get_json(str(mf_asset["browser_download_url"]), timeout=min(timeout, 6.0), token=token)
                if mf.get("sha256"):
                    sha256 = str(mf["sha256"]).strip().lower()
                if mf.get("version"):
                    latest_ver = str(mf["version"]).strip().lstrip("vV")
                if mf.get("changelog") and not changelog:
                    changelog = str(mf["changelog"]).strip()
            except Exception:
                pass

        # Fallback: parse `SHA256: <64-hex>` from release body if present
        if not sha256 and changelog:
            m = re.search(r"sha256\s*[:：]\s*([0-9a-fA-F]{64})", changelog, re.IGNORECASE)
            if m:
                sha256 = m.group(1).lower()

        res = {
            "ok": True,
            "source": "github",
            "source_label": f"https://github.com/{repo}",
            "current_version": cur_ver,
            "latest_version": latest_ver or cur_ver,
            "has_update": is_newer_version(latest_ver, cur_ver) and bool(dl_url),
            "release_name": str(rel.get("name") or tag or f"v{latest_ver}"),
            "changelog": changelog,
            "download_url": dl_url,
            "sha256": sha256,
            "size_bytes": size_bytes,
            "published_at": str(rel.get("published_at") or "")[:19].replace("T", " "),
            "html_url": str(rel.get("html_url") or f"https://github.com/{repo}/releases"),
            "github_repo": repo,
            "custom_url": "",
        }
        _CHECK_CACHE["ts"] = now
        _CHECK_CACHE["data"] = res
        return res
    except Exception as exc:
        return {
            "ok": False,
            "error": f"检查更新失败：{str(exc)[:220]}",
            "current_version": cur_ver,
            "latest_version": cur_ver,
            "has_update": False,
            "github_repo": repo,
            "custom_url": custom_url,
        }


def get_update_status() -> Dict[str, Any]:
    with _STATE_LOCK:
        return dict(_UPDATE_STATE)


def _set_state(**kwargs: Any) -> None:
    with _STATE_LOCK:
        _UPDATE_STATE.update(kwargs)


def _download_with_progress(url: str, dest_path: str, token: str = "") -> str:
    """支持本地/UNC 复制或 HTTPS 下载（GitHub 失败时自动切换国内加速镜像）。"""
    if not url.lower().startswith(("http://", "https://")):
        if not os.path.isfile(url):
            raise FileNotFoundError(f"找不到安装包文件：{url}")
        _set_state(status="downloading", progress=25, message="正在从共享目录复制新版安装包…")
        shutil.copy2(url, dest_path)
        _set_state(progress=90, message="安装包复制完成，正在校验完整性…")
        return url

    urls_to_try: List[str] = [url]
    if "github.com/" in url.lower() and not token:
        for pfx in GITHUB_MIRRORS:
            if pfx:
                urls_to_try.append(pfx + url)

    last_err: Optional[Exception] = None
    for idx, cand in enumerate(urls_to_try):
        try:
            label = "GitHub 官方源" if idx == 0 else f"加速镜像 #{idx}"
            _set_state(status="downloading", progress=2, message=f"正在从 {label} 下载新版安装包…")
            headers = {"User-Agent": "MeshKit-AI-Updater/2.2"}
            if token and idx == 0:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(cand, headers=headers)
            with urllib.request.urlopen(req, timeout=25) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                with open(dest_path, "wb") as out:
                    while True:
                        chunk = resp.read(131072)
                        if not chunk:
                            break
                        out.write(chunk)
                        done += len(chunk)
                        if total > 0:
                            pct = min(90, max(3, int(done * 90 / total)))
                            _set_state(
                                progress=pct,
                                message=f"正在下载（{label}）：{done / 1048576:.1f} / {total / 1048576:.1f} MB ({pct}%)",
                            )
                        else:
                            _set_state(
                                progress=45,
                                message=f"正在下载（{label}）：{done / 1048576:.1f} MB…",
                            )
            if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 100_000:
                return cand
            raise RuntimeError("下载文件体积异常偏小")
        except Exception as exc:
            last_err = exc
            try:
                if os.path.isfile(dest_path):
                    os.remove(dest_path)
            except Exception:
                pass
    raise RuntimeError(f"所有下载线路均失败：{last_err}")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(262144), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def start_update(
    app_dir: str,
    root_dir: str,
    updater_cfg: Optional[Dict[str, Any]] = None,
    download_url: str = "",
    expected_sha256: str = "",
    target_version: str = "",
) -> Dict[str, Any]:
    with _STATE_LOCK:
        if _UPDATE_STATE["status"] in ("downloading", "verifying", "installing"):
            return {"ok": True, "already_running": True, "state": dict(_UPDATE_STATE)}
        _UPDATE_STATE.update({
            "status": "downloading",
            "progress": 1,
            "message": "正在准备更新…",
            "error": "",
            "target_version": target_version,
            "started_at": time.time(),
        })

    def _worker() -> None:
        try:
            dl = download_url
            sha = (expected_sha256 or "").strip().lower()
            ver = target_version
            cfg = updater_cfg if isinstance(updater_cfg, dict) else {}
            token = str(cfg.get("github_token") or "").strip()

            if not dl:
                chk = check_for_update(app_dir, updater_cfg=cfg, force=True)
                if not chk.get("ok") or not chk.get("download_url"):
                    raise RuntimeError(chk.get("error") or "未找到可用的新版安装包下载地址")
                dl = chk["download_url"]
                sha = sha or str(chk.get("sha256") or "").lower()
                ver = ver or str(chk.get("latest_version") or "")
                _set_state(target_version=ver)

            tmp_exe = os.path.join(tempfile.gettempdir(), f"MeshKit_AI_Setup_update_{int(time.time())}.exe")
            _download_with_progress(dl, tmp_exe, token=token)

            _set_state(status="verifying", progress=93, message="正在校验安装包 SHA-256 完整性…")
            actual_sha = _sha256_file(tmp_exe)
            if sha and actual_sha != sha:
                try:
                    os.remove(tmp_exe)
                except Exception:
                    pass
                raise RuntimeError(f"安装包 SHA-256 校验不匹配（期望 {sha[:12]}… 实际 {actual_sha[:12]}…），已中止升级")

            _set_state(status="installing", progress=97, message="校验通过，正在启动静默无损升级并重启服务…")

            # Spawn detached PowerShell helper in %TEMP% so the current server can exit cleanly
            cur_pid = os.getpid()
            target_root = os.path.abspath(root_dir)
            ps_path = os.path.join(tempfile.gettempdir(), f"meshkit_apply_update_{int(time.time())}.ps1")
            ps_script = (
                "$ErrorActionPreference = 'SilentlyContinue'\n"
                f"Start-Sleep -Milliseconds 900\n"
                f"try {{ Stop-Process -Id {cur_pid} -Force }} catch {{}}\n"
                "Start-Sleep -Milliseconds 600\n"
                f"$exe = '{tmp_exe.replace(chr(39), chr(39)*2)}'\n"
                f"$dst = '{target_root.replace(chr(39), chr(39)*2)}'\n"
                "$p = Start-Process -FilePath $exe -ArgumentList ('/S /D=\"' + $dst + '\"') -Wait -PassThru\n"
                "$launcher = Join-Path $dst 'MeshKit_Launcher.exe'\n"
                "if (Test-Path $launcher) {\n"
                "  Start-Process -FilePath $launcher -WorkingDirectory $dst\n"
                "} else {\n"
                "  $py = Join-Path $dst 'python\\pythonw.exe'\n"
                "  if (-not (Test-Path $py)) { $py = Join-Path $dst 'python\\python.exe' }\n"
                "  $srv = Join-Path $dst 'app\\server.py'\n"
                "  if ((Test-Path $py) -and (Test-Path $srv)) {\n"
                "    Start-Process -FilePath $py -ArgumentList ('-u \"' + $srv + '\"') -WorkingDirectory (Join-Path $dst 'app') -WindowStyle Hidden\n"
                "  }\n"
                "}\n"
                "Remove-Item $exe -Force -ErrorAction SilentlyContinue\n"
                "Remove-Item $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue\n"
            )
            with open(ps_path, "w", encoding="utf-8-sig") as f:
                f.write(ps_script)

            creationflags = 0x08000000 | 0x00000008  # CREATE_NO_WINDOW | DETACHED_PROCESS
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", ps_path],
                cwd=tempfile.gettempdir(),
                creationflags=creationflags,
                close_fds=True,
            )
            _set_state(status="done", progress=100, message="正在静默覆盖安装并重启服务，约 5~10 秒后自动恢复，请稍候刷新页面…")
        except Exception as exc:
            _set_state(status="error", error=str(exc)[:300], message=f"更新失败：{str(exc)[:220]}")

    threading.Thread(target=_worker, daemon=True, name="meshkit-updater").start()
    return {"ok": True, "started": True, "state": get_update_status()}
