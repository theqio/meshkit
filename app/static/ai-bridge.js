/* ============================================================================
 * MeshKit AI — Unified AI Integration Hub (MCP + OpenAPI + Multi-LLM Config)
 * Automatically injects a clean "🔗 AI 对接" trigger in the header of all 5 pages.
 * ============================================================================ */
(function () {
  if (window.__MK_AI_BRIDGE_INIT__) return;
  window.__MK_AI_BRIDGE_INIT__ = true;

  let BRIDGE_INFO = null;
  let ACTIVE_TAB = 'external';

  function _esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function _toast(msg) {
    if (typeof window.toast === 'function') { window.toast(msg); return; }
    let t = document.getElementById('mkBridgeToast');
    if (!t) {
      t = document.createElement('div');
      t.id = 'mkBridgeToast';
      t.style.cssText = 'position:fixed;right:20px;bottom:20px;z-index:10050;padding:9px 15px;border-radius:10px;background:rgba(255,255,255,.95);border:1px solid rgba(15,23,42,.12);color:#0f172a;font-size:13px;box-shadow:0 16px 40px -10px rgba(15,23,42,.20);backdrop-filter:blur(14px);transition:opacity .2s';
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.style.opacity = '1';
    clearTimeout(t._tm);
    t._tm = setTimeout(() => { t.style.opacity = '0'; }, 2800);
  }

  function _copyText(txt, label) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(() => _toast('已复制：' + label)).catch(() => _fallbackCopy(txt, label));
    } else {
      _fallbackCopy(txt, label);
    }
  }
  function _fallbackCopy(txt, label) {
    const ta = document.createElement('textarea');
    ta.value = txt;
    ta.style.cssText = 'position:fixed;left:-9999px;top:-9999px';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); _toast('已复制：' + label); } catch (e) { _toast('复制失败，请手动选中复制'); }
    document.body.removeChild(ta);
  }

  function _injectStyle() {
    if (document.getElementById('mkAiBridgeCss')) return;
    const st = document.createElement('style');
    st.id = 'mkAiBridgeCss';
    st.textContent = `
      #mkAiBridgeOverlay{position:fixed;inset:0;z-index:9990;background:rgba(15,23,42,.36);
        backdrop-filter:blur(10px);display:flex;align-items:center;justify-content:center;padding:18px;
        opacity:0;pointer-events:none;transition:opacity 180ms cubic-bezier(.22,1,.36,1)}
      #mkAiBridgeOverlay.open{opacity:1;pointer-events:auto}
      #mkAiBridgeCard{width:860px;max-width:96vw;max-height:90vh;display:flex;flex-direction:column;
        background:#ffffff;border:1px solid rgba(15,23,42,.10);border-radius:14px;
        box-shadow:0 24px 64px -12px rgba(15,23,42,.24),0 2px 10px rgba(15,23,42,.08);overflow:hidden;color:#1e293b;
        transform:scale(.965) translateY(8px);transition:transform 210ms cubic-bezier(.22,1,.36,1)}
      #mkAiBridgeOverlay.open #mkAiBridgeCard{transform:scale(1) translateY(0)}
      .mkb-hd{display:flex;align-items:center;justify-content:space-between;gap:10px;
        padding:14px 18px;border-bottom:1px solid rgba(15,23,42,.08);background:#f8fafc}
      .mkb-hd h3{margin:0;font-size:15px;font-weight:700;color:#0f172a;display:flex;align-items:center;gap:8px}
      .mkb-tabs{display:flex;gap:6px;padding:0 18px;border-bottom:1px solid rgba(15,23,42,.08);background:#ffffff}
      .mkb-tab{background:transparent;border:none;border-bottom:2px solid transparent;color:#64748b;
        padding:10px 14px;font-size:13px;font-weight:500;cursor:pointer;margin-bottom:-1px}
      .mkb-tab:hover{color:#0f172a}
      .mkb-tab.active{color:#007aff;border-bottom-color:#007aff;font-weight:600}
      .mkb-body{padding:16px 18px;overflow:auto;flex:1;background:#f5f6f9}
      .mkb-box{background:#ffffff;border:1px solid rgba(15,23,42,.08);border-radius:11px;padding:13px 15px;margin-bottom:12px;
        box-shadow:0 1px 2px rgba(15,23,42,.04)}
      .mkb-box-hd{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;flex-wrap:wrap}
      .mkb-box-title{font-size:13px;font-weight:600;color:#0f172a}
      .mkb-code{margin:0;background:#f4f6fa;border:1px solid rgba(15,23,42,.08);border-radius:8px;
        padding:10px 12px;font:12px/1.5 "SF Mono","JetBrains Mono",Consolas,monospace;color:#1e293b;
        overflow:auto;max-height:175px;white-space:pre}
      .mkb-ep-row{display:flex;align-items:center;gap:8px;background:#f4f6fa;border:1px solid rgba(15,23,42,.08);
        border-radius:8px;padding:7px 10px;margin-bottom:8px;font-family:"SF Mono","JetBrains Mono",Consolas,monospace;font-size:12px;color:#0f172a}
      .mkb-ep-tag{padding:2px 7px;border-radius:999px;font-size:11px;font-weight:600;
        background:#eff6ff;color:#0066d6;border:1px solid #bfdbfe}
      .mkb-grid2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
      @media (max-width:680px){.mkb-grid2{grid-template-columns:1fr}}
      .mkb-field{display:flex;flex-direction:column;gap:5px;margin-bottom:10px}
      .mkb-field label{font-size:12px;color:#475569;font-weight:500}
      .mkb-field input,.mkb-field select{width:100%;padding:7px 10px;background:#f4f6fa;
        border:1px solid rgba(15,23,42,.12);border-radius:8px;color:#0f172a;font-size:13px}
      .mkb-chips{display:flex;gap:5px;flex-wrap:wrap;margin-top:4px}
      .mkb-chip{padding:2px 8px;border-radius:999px;font-size:11.5px;cursor:pointer;
        background:#f1f5f9;border:1px solid rgba(15,23,42,.10);color:#0066d6;font-family:"SF Mono","JetBrains Mono",Consolas,monospace}
      .mkb-chip:hover{border-color:#007aff;background:#eff6ff}
      .mkb-res{margin-top:10px;padding:9px 11px;border-radius:8px;font-size:12px;line-height:1.5;
        background:#f4f6fa;border:1px solid rgba(15,23,42,.09);color:#1e293b;font-family:"SF Mono","JetBrains Mono",Consolas,monospace;
        max-height:180px;overflow:auto;white-space:pre-wrap}
      .mkb-res.ok{background:#ecfdf5;border-color:#a7f3d0;color:#047857}
      .mkb-res.err{background:#fef2f2;border-color:#fecaca;color:#b91c1c}
    `;
    document.head.appendChild(st);
  }

  function _injectHeaderButton() {
    const hd = document.querySelector('header');
    if (!hd || document.getElementById('btnOpenAiBridge')) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'btnOpenAiBridge';
    btn.className = 'btn sm';
    btn.title = '对外暴露 MCP / OpenAPI 接口（供其他 AI 软件对接）与内置大模型切换';
    btn.style.cssText = 'border-color:rgba(0,122,255,.32);color:#0066d6;background:#f0f7ff;padding:4px 11px;font-size:12px;font-weight:600';
    btn.innerHTML = '<span data-ico="link"></span>AI 对接';
    btn.onclick = openModal;
    const ver = hd.querySelector('#verTag, #appVer');
    if (ver) hd.insertBefore(btn, ver);
    else hd.appendChild(btn);
  }

  function _ensureModal() {
    if (document.getElementById('mkAiBridgeOverlay')) return;
    const ov = document.createElement('div');
    ov.id = 'mkAiBridgeOverlay';
    ov.innerHTML = `
      <div id="mkAiBridgeCard" role="dialog" aria-modal="true">
        <div class="mkb-hd">
          <h3><span data-ico="link"></span>MeshKit AI 统一对接中心 <span class="tag info">MCP v2 + OpenAPI 3.1 + 全量工具</span></h3>
          <button type="button" class="btn xs" id="mkbCloseBtn">关闭</button>
        </div>
        <div class="mkb-tabs">
          <button type="button" class="mkb-tab active" data-t="external">外部 AI 软件接入（MCP / OpenAPI）</button>
          <button type="button" class="mkb-tab" data-t="tools">已开放工具清单 (<span id="mkbToolCnt">40</span>)</button>
          <button type="button" class="mkb-tab" data-t="mechdiag">Mechanical 连接诊断</button>
          <button type="button" class="mkb-tab" data-t="updater">软件更新</button>
          <button type="button" class="mkb-tab" data-t="llm">内置大模型配置（多平台切换）</button>
        </div>
        <div class="mkb-body" id="mkbBody"><div class="muted">正在加载接口信息…</div></div>
      </div>`;
    ov.addEventListener('click', (e) => { if (e.target === ov) closeModal(); });
    document.body.appendChild(ov);
    document.getElementById('mkbCloseBtn').onclick = closeModal;
    ov.querySelectorAll('.mkb-tab').forEach(b => {
      b.onclick = () => {
        ACTIVE_TAB = b.getAttribute('data-t');
        ov.querySelectorAll('.mkb-tab').forEach(x => x.classList.toggle('active', x === b));
        renderBody();
      };
    });
  }

  async function openModal() {
    _injectStyle();
    _ensureModal();
    const ov = document.getElementById('mkAiBridgeOverlay');
    ov.classList.add('open');
    const body = document.getElementById('mkbBody');
    body.innerHTML = '<div class="muted">正在读取接口地址与可用工具…</div>';
    try {
      const r = await fetch('/api/ai/bridge_info').then(x => x.json());
      if (r && r.ok) {
        BRIDGE_INFO = r;
        const cntEl = document.getElementById('mkbToolCnt');
        if (cntEl) cntEl.textContent = (r.tools || []).length;
        renderBody();
      } else {
        body.innerHTML = '<div class="mkb-res err">读取接口信息失败，请刷新或重启本地服务。</div>';
      }
    } catch (e) {
      body.innerHTML = '<div class="mkb-res err">请求失败：' + _esc(e) + '</div>';
    }
  }

  function closeModal() {
    const ov = document.getElementById('mkAiBridgeOverlay');
    if (ov) ov.classList.remove('open');
  }

  function renderBody() {
    const body = document.getElementById('mkbBody');
    if (!body || !BRIDGE_INFO) return;
    if (ACTIVE_TAB === 'external') renderExternalTab(body);
    else if (ACTIVE_TAB === 'tools') renderToolsTab(body);
    else if (ACTIVE_TAB === 'mechdiag') renderMechDiagTab(body);
    else if (ACTIVE_TAB === 'updater') renderUpdaterTab(body, false);
    else renderLlmTab(body);
    if (window.MK && typeof window.MK.hydrateIcons === 'function') window.MK.hydrateIcons(body);
  }

  async function renderUpdaterTab(body, forceCheck) {
    body.innerHTML = '<div class="muted">正在检查 GitHub / 更新源最新版本…</div>';
    try {
      const r = await fetch('/api/update/check' + (forceCheck ? '?force=1' : '')).then(x => x.json());
      const curVer = (r && r.current_version) || '2.2.0';
      const latVer = (r && r.latest_version) || curVer;
      const hasUpd = Boolean(r && r.ok && r.has_update);
      const repo = (r && r.github_repo) || 'theqio/meshkit';
      const cust = (r && r.custom_url) || '';
      const sizeMb = (r && r.size_bytes) ? ((r.size_bytes / 1048576).toFixed(1) + ' MB') : '';
      body.innerHTML = `
        <div class="mkb-box">
          <div class="mkb-box-hd">
            <span class="mkb-box-title">版本状态与自动更新</span>
            <button type="button" class="btn xs" id="mkbRecheckUpdBtn">立即检查更新</button>
          </div>
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px;font-size:13px">
            <span>当前版本：<b>v${_esc(curVer)}</b></span>
            <span>最新远端：<b>v${_esc(latVer)}</b></span>
            ${hasUpd
              ? '<span class="tag ok">发现新版本可一键升级</span>'
              : (r && r.ok ? '<span class="tag info">已是最新版本</span>' : '<span class="tag err">检查失败</span>')}
            ${sizeMb ? `<span class="muted" style="font-size:12px">安装包 ${sizeMb}</span>` : ''}
          </div>
          ${r && r.changelog ? `<pre class="mkb-code" style="margin-bottom:10px;white-space:pre-wrap">${_esc(r.changelog)}</pre>` : ''}
          ${r && !r.ok ? `<div class="mkb-res err" style="margin-bottom:10px">${_esc(r.error || '无法连接更新源')}</div>` : ''}
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
            ${hasUpd ? '<button type="button" class="btn primary" id="mkbApplyUpdBtn">一键下载并静默升级</button>' : ''}
            ${r && r.html_url ? `<a class="btn xs" href="${_esc(r.html_url)}" target="_blank">打开 GitHub Releases</a>` : ''}
          </div>
          <div id="mkbUpdProgOut"></div>
        </div>
        <div class="mkb-box">
          <div class="mkb-box-hd">
            <span class="mkb-box-title">更新源设置（默认 GitHub 公开仓库免配置，也支持公司内网共享盘路径）</span>
          </div>
          <div class="mkb-grid2">
            <div class="mkb-field">
              <label>GitHub 仓库（owner/repo）</label>
              <input type="text" id="mkbUpdRepo" value="${_esc(repo)}" placeholder="theqio/meshkit">
            </div>
            <div class="mkb-field">
              <label>自定义更新源（可选：留空则用 GitHub；可填局域网 \\\\服务器\\共享\\latest.json）</label>
              <input type="text" id="mkbUpdCustom" value="${_esc(cust)}" placeholder="留空默认使用 GitHub Releases">
            </div>
          </div>
          <button type="button" class="btn xs" id="mkbSaveUpdCfgBtn">保存更新源配置</button>
          <div id="mkbUpdCfgOut"></div>
        </div>
      `;
      const reBtn = document.getElementById('mkbRecheckUpdBtn');
      if (reBtn) reBtn.onclick = () => renderUpdaterTab(body, true);

      const saveBtn = document.getElementById('mkbSaveUpdCfgBtn');
      if (saveBtn) {
        saveBtn.onclick = async () => {
          const out = document.getElementById('mkbUpdCfgOut');
          const sr = await fetch('/api/update/config', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              github_repo: (document.getElementById('mkbUpdRepo').value || '').trim(),
              custom_url: (document.getElementById('mkbUpdCustom').value || '').trim(),
            }),
          }).then(x => x.json());
          out.innerHTML = sr && sr.ok
            ? '<div class="mkb-res ok">更新源已保存，正在重新检查…</div>'
            : '<div class="mkb-res err">保存失败</div>';
          if (sr && sr.ok) setTimeout(() => renderUpdaterTab(body, true), 500);
        };
      }

      const applyBtn = document.getElementById('mkbApplyUpdBtn');
      if (applyBtn) {
        applyBtn.onclick = async () => {
          applyBtn.disabled = true;
          const out = document.getElementById('mkbUpdProgOut');
          out.innerHTML = '<div class="mkb-res">正在启动下载与静默无损升级…</div>';
          try {
            const ar = await fetch('/api/update/apply', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                download_url: r.download_url || '',
                sha256: r.sha256 || '',
                target_version: latVer,
              }),
            }).then(x => x.json());
            if (!ar || !ar.ok) {
              out.innerHTML = `<div class="mkb-res err">${_esc((ar && ar.error) || '启动升级失败')}</div>`;
              applyBtn.disabled = false;
              return;
            }
            const poll = setInterval(async () => {
              try {
                const st = await fetch('/api/update/status').then(x => x.json());
                out.innerHTML = `<div class="mkb-res ${st.status === 'error' ? 'err' : 'ok'}">[${st.progress || 0}%] ${_esc(st.message || st.status)}</div>`;
                if (st.status === 'error') {
                  clearInterval(poll);
                  applyBtn.disabled = false;
                } else if (st.status === 'done') {
                  clearInterval(poll);
                  setTimeout(() => location.reload(), 6500);
                }
              } catch {
                out.innerHTML = '<div class="mkb-res ok">服务正在重启以应用新版本，稍后自动刷新页面…</div>';
                clearInterval(poll);
                setTimeout(() => location.reload(), 5000);
              }
            }, 900);
          } catch (e) {
            out.innerHTML = `<div class="mkb-res err">升级请求异常：${_esc(e)}</div>`;
            applyBtn.disabled = false;
          }
        };
      }
    } catch (e) {
      body.innerHTML = '<div class="mkb-res err">检查更新请求失败：' + _esc(e) + '</div>';
    }
  }

  function _silentCheckUpdateBadge() {
    setTimeout(async () => {
      try {
        const r = await fetch('/api/update/check').then(x => x.json());
        if (!r || !r.ok || !r.has_update) return;
        const hd = document.querySelector('header');
        const refBtn = document.getElementById('btnOpenAiBridge');
        if (!hd || document.getElementById('btnMeshkitUpdateBadge')) return;
        const b = document.createElement('button');
        b.type = 'button';
        b.id = 'btnMeshkitUpdateBadge';
        b.className = 'btn sm';
        b.style.cssText = 'border-color:rgba(16,185,129,.45);color:#047857;background:#ecfdf5;padding:4px 10px;font-size:12px;font-weight:600';
        b.textContent = '有新版 v' + r.latest_version;
        b.title = '检测到 MeshKit AI 新版本 v' + r.latest_version + '，点击一键升级';
        b.onclick = () => {
          ACTIVE_TAB = 'updater';
          openModal().then(() => {
            const ov = document.getElementById('mkAiBridgeOverlay');
            if (ov) {
              ov.querySelectorAll('.mkb-tab').forEach(x => x.classList.toggle('active', x.getAttribute('data-t') === 'updater'));
            }
          });
        };
        if (refBtn) hd.insertBefore(b, refBtn);
        else hd.appendChild(b);
      } catch {}
    }, 2500);
  }

  async function renderMechDiagTab(body) {
    body.innerHTML = '<div class="muted">正在扫描本机 ANSYS 安装目录、ACT 插件状态与 Mechanical 日志…</div>';
    try {
      const r = await fetch('/api/mech/diagnose').then(x => x.json());
      if (!r || !r.ok) {
        body.innerHTML = '<div class="mkb-res err">诊断接口返回异常：' + _esc((r && r.error) || '未知错误') + '</div>';
        return;
      }
      const checks = r.version_checks || [];
      const hints = r.hints || [];
      const logLines = Array.isArray(r.addin_log_tail) ? r.addin_log_tail : [];
      const logTail = logLines.join('\n');
      const liveInsts = (r.live_instances && Array.isArray(r.live_instances.instances)) ? r.live_instances.instances : [];
      const cmd = r.manual_connect_cmd || '';
      body.innerHTML = `
        <div class="mkb-box">
          <div class="mkb-box-hd">
            <span class="mkb-box-title">本机 ANSYS 与 MeshKitBridge ACT 插件检查（与中文/英文版 ANSYS 无关）</span>
            <div style="display:flex;gap:6px">
              <button type="button" class="btn primary xs" id="mkbReinstallAnsysBtn">重新自动安装 ANSYS 插件</button>
              <button type="button" class="btn xs" id="mkbReDiagBtn">重新诊断</button>
            </div>
          </div>
          <div class="muted" style="font-size:12px;margin-bottom:8px">
            安装路径：<code>${_esc(r.root_dir || '')}</code> ${r.has_non_ascii_path ? '<span class="tag warn">含中文/非ASCII路径（已启用 Unicode 安全加载）</span>' : '<span class="tag ok">纯 ASCII 路径</span>'}
            ｜ 已连接 Mechanical 窗口：<b>${liveInsts.length}</b>
          </div>
          ${checks.length ? `
            <div class="tbl-wrap" style="max-height:175px;overflow:auto">
              <table>
                <thead><tr><th>ANSYS 版本</th><th>ACT 文件</th><th>默认加载</th><th>目录匹配</th><th>安装路径</th></tr></thead>
                <tbody>
                  ${checks.map(v => `
                    <tr>
                      <td><b>${_esc(v.version)}</b></td>
                      <td>${(v.xml_ok && v.main_py_ok) ? '<span class="tag ok">已部署</span>' : '<span class="tag err">缺失</span>'}</td>
                      <td>${v.in_default_load ? '<span class="tag ok">已开启</span>' : '<span class="tag warn">未写入</span>'}</td>
                      <td>${v.root_matches ? '<span class="tag ok">一致</span>' : '<span class="tag warn">指向旧目录</span>'}</td>
                      <td style="font-size:11.5px;color:#475569">${_esc(v.install_root || '（通过 %APPDATA% 发现）')}</td>
                    </tr>`).join('')}
                </tbody>
              </table>
            </div>` : '<div class="mkb-res err">未检测到任何本机 ANSYS 安装目录（已扫描环境变量 AWP_ROOT*、注册表与 C~H 盘）。</div>'}
          <div id="mkbReinstallOut"></div>
        </div>
        ${hints.length ? `
          <div class="mkb-box">
            <div class="mkb-box-title" style="margin-bottom:6px">排查与修复建议</div>
            <ul style="margin:0;padding-left:18px;font-size:12.5px;line-height:1.65;color:#334155">
              ${hints.map(h => `<li>${_esc(h)}</li>`).join('')}
            </ul>
          </div>` : ''}
        <div class="mkb-box">
          <div class="mkb-box-hd">
            <span class="mkb-box-title">应急单行手动连接命令（复制到 Mechanical「自动化 → 脚本 / Automation → Scripting」运行即可立连）</span>
            <button type="button" class="btn primary xs" id="mkbCopyManualCmdBtn">复制命令</button>
          </div>
          <pre class="mkb-code">${_esc(cmd)}</pre>
        </div>
        <div class="mkb-box">
          <div class="mkb-box-title" style="margin-bottom:6px">最近加载日志（${_esc(r.addin_log_path || '%TEMP%\\meshkit_mech_addin.log')}）</div>
          <pre class="mkb-code">${_esc(logTail || '（暂无日志：说明 Mechanical 尚未加载过 MeshKitBridge 插件，请在中文 Workbench 中打开 扩展 → 管理扩展 勾选 MeshKitBridge 后重启 Mechanical）')}</pre>
        </div>
      `;
      const reBtn = document.getElementById('mkbReDiagBtn');
      if (reBtn) reBtn.onclick = () => renderMechDiagTab(body);
      const insBtn = document.getElementById('mkbReinstallAnsysBtn');
      if (insBtn) {
        insBtn.onclick = async () => {
          const out = document.getElementById('mkbReinstallOut');
          out.innerHTML = '<div class="mkb-res">正在为所有检测到的 ANSYS 版本重新写入 MeshKitBridge 插件…</div>';
          try {
            const sr = await fetch('/api/ansys/auto_setup', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }).then(x => x.json());
            out.innerHTML = `<div class="mkb-res ${sr.ok ? 'ok' : 'err'}">${_esc(sr.summary || JSON.stringify(sr))}（完成后请重启 Mechanical 生效）</div>`;
            setTimeout(() => renderMechDiagTab(body), 900);
          } catch (e) {
            out.innerHTML = '<div class="mkb-res err">重装请求失败：' + _esc(e) + '</div>';
          }
        };
      }
      const cpBtn = document.getElementById('mkbCopyManualCmdBtn');
      if (cpBtn) cpBtn.onclick = () => _copyText(cmd, 'Mechanical 手动连接命令');
    } catch (e) {
      body.innerHTML = '<div class="mkb-res err">诊断请求失败：' + _esc(e) + '</div>';
    }
  }

  function renderExternalTab(body) {
    const cfgs = BRIDGE_INFO.configs || {};
    body.innerHTML = `
      <div class="mkb-box">
        <div class="mkb-box-hd">
          <span class="mkb-box-title">统一对外端点（支持跨域 CORS，任意外部 AI 软件即连即用）</span>
          <button type="button" class="btn primary xs" id="mkbTestMcpBtn">测试 MCP 协议连通</button>
        </div>
        <div class="mkb-ep-row">
          <span class="mkb-ep-tag">MCP HTTP</span>
          <span style="flex:1;overflow:hidden;text-overflow:ellipsis">${_esc(BRIDGE_INFO.mcp_http_url)}</span>
          <button type="button" class="btn xs" data-copy-raw="mcp_http_url">复制地址</button>
        </div>
        <div class="mkb-ep-row">
          <span class="mkb-ep-tag">AI 速查手册</span>
          <span style="flex:1;overflow:hidden;text-overflow:ellipsis">${_esc((BRIDGE_INFO.base_url || 'http://127.0.0.1:8765') + '/api/ai/playbook')}</span>
          <a class="btn xs" href="/api/ai/playbook" target="_blank">查看手册</a>
        </div>
        <div class="mkb-ep-row">
          <span class="mkb-ep-tag">OpenAPI 3.1</span>
          <span style="flex:1;overflow:hidden;text-overflow:ellipsis">${_esc(BRIDGE_INFO.openapi_url)}</span>
          <button type="button" class="btn xs" data-copy-raw="openapi_url">复制地址</button>
          <a class="btn xs" href="/openapi.json" target="_blank">查看 Schema</a>
        </div>
        <div id="mkbMcpTestOut"></div>
      </div>

      ${['mcp_http', 'mcp_stdio', 'rest_curl'].map(k => {
        const it = cfgs[k];
        if (!it) return '';
        return `
          <div class="mkb-box">
            <div class="mkb-box-hd">
              <span class="mkb-box-title">${_esc(it.label)}</span>
              <button type="button" class="btn xs" data-copy-cfg="${k}">一键复制配置</button>
            </div>
            <pre class="mkb-code">${_esc(it.json)}</pre>
          </div>`;
      }).join('')}
    `;

    body.querySelectorAll('[data-copy-raw]').forEach(b => {
      b.onclick = () => {
        const k = b.getAttribute('data-copy-raw');
        _copyText(BRIDGE_INFO[k] || '', k);
      };
    });
    body.querySelectorAll('[data-copy-cfg]').forEach(b => {
      b.onclick = () => {
        const k = b.getAttribute('data-copy-cfg');
        const it = (BRIDGE_INFO.configs || {})[k];
        if (it) _copyText(it.json, it.label);
      };
    });
    const tbtn = document.getElementById('mkbTestMcpBtn');
    if (tbtn) {
      tbtn.onclick = async () => {
        const out = document.getElementById('mkbMcpTestOut');
        out.innerHTML = '<div class="mkb-res">正在发送标准 MCP initialize + tools/list 握手测试…</div>';
        const t0 = performance.now();
        try {
          const r1 = await fetch('/mcp', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2024-11-05', clientInfo: { name: 'meshkit-ui', version: '1.0' } } })
          }).then(x => x.json());
          const r2 = await fetch('/mcp', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} })
          }).then(x => x.json());
          const dt = Math.round(performance.now() - t0);
          const tools = (r2 && r2.result && r2.result.tools) || [];
          const sv = (r1 && r1.result && r1.result.serverInfo) || {};
          out.innerHTML = `<div class="mkb-res ok">✓ MCP 协议握手成功（${dt} ms）\n服务：${_esc(sv.name || 'meshkit-ai')} v${_esc(sv.version || '1.0')} ｜ 已注册 ${tools.length} 个标准工具，可直接在其他 AI 软件中调用！</div>`;
        } catch (e) {
          out.innerHTML = `<div class="mkb-res err">✗ MCP 测试失败：${_esc(e)}</div>`;
        }
      };
    }
  }

  function renderToolsTab(body) {
    const tools = BRIDGE_INFO.tools || [];
    body.innerHTML = `
      <div class="muted" style="margin-bottom:8px">外部 AI 通过 MCP（<code>tools/call</code>）或 REST（<code>POST /api/v1/tools/&lt;工具名&gt;</code>）均可直接调用以下全流程能力：</div>
      <div class="tbl-wrap" style="max-height:360px;overflow:auto">
        <table>
          <thead><tr><th>模块</th><th>工具名</th><th>说明</th><th>属性</th><th>试跑</th></tr></thead>
          <tbody>
            ${tools.map(t => `
              <tr>
                <td style="white-space:nowrap"><span class="tag info">${_esc(t.category)}</span></td>
                <td style="font-family:var(--font-mono,Consolas,monospace);font-size:12px;color:#0066d6;font-weight:600;white-space:nowrap">${_esc(t.name)}</td>
                <td style="font-size:12px;color:#334155">${_esc(t.description)}</td>
                <td style="white-space:nowrap">${t.read_only ? '<span class="tag ok">只读</span>' : '<span class="tag warn">写操作</span>'}</td>
                <td style="white-space:nowrap">${t.read_only ? `<button type="button" class="btn xs" data-try-tool="${_esc(t.name)}">▶ 试跑</button>` : '<span class="muted">—</span>'}</td>
              </tr>`).join('')}
          </tbody>
        </table>
      </div>
      <div id="mkbTryOut"></div>
    `;
    body.querySelectorAll('[data-try-tool]').forEach(b => {
      b.onclick = async () => {
        const tn = b.getAttribute('data-try-tool');
        const out = document.getElementById('mkbTryOut');
        out.innerHTML = `<div class="mkb-res">正在通过 POST /api/v1/tools/${_esc(tn)} 试跑…</div>`;
        try {
          const r = await fetch('/api/v1/tools/' + encodeURIComponent(tn), {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
          }).then(x => x.json());
          const txt = JSON.stringify(r, null, 2);
          out.innerHTML = `<div class="mkb-res ${r.ok ? 'ok' : 'err'}">${_esc(txt.length > 3500 ? txt.slice(0, 3500) + '\n…（已截断）' : txt)}</div>`;
        } catch (e) {
          out.innerHTML = `<div class="mkb-res err">试跑异常：${_esc(e)}</div>`;
        }
      };
    });
  }

  function renderLlmTab(body) {
    const providers = BRIDGE_INFO.providers || [];
    const cur = BRIDGE_INFO.llm || {};
    const curUrl = (cur.base_url || '').toLowerCase();
    let matchedId = 'custom';
    for (const p of providers) {
      if (p.base_url && curUrl.indexOf(p.base_url.replace(/^https?:\/\//, '').split('/')[0].toLowerCase()) >= 0) {
        matchedId = p.id; break;
      }
    }
    body.innerHTML = `
      <div class="mkb-box">
        <div class="muted" style="margin-bottom:10px">
          配置 MeshKit AI 内置 AI 诊断与 SpaceClaim 助手所调用的大模型，兼容任意 <b>OpenAI Chat Completions</b> 协议接口（云端 / 中转 / 本地 Ollama）。
        </div>
        <div class="mkb-field">
          <label>选择 AI 平台预设（自动填充 Base URL 与常用模型）</label>
          <select id="mkbProvSel">
            ${providers.map(p => `<option value="${_esc(p.id)}" ${p.id === matchedId ? 'selected' : ''}>${_esc(p.name)} — ${_esc(p.note)}</option>`).join('')}
          </select>
        </div>
        <div class="mkb-grid2">
          <div class="mkb-field">
            <label>接口地址 (Base URL)</label>
            <input type="text" id="mkbBaseUrl" value="${_esc(cur.base_url || 'https://api.deepseek.com/v1')}" placeholder="https://api.openai.com/v1">
          </div>
          <div class="mkb-field">
            <label>模型名称 (Model)</label>
            <input type="text" id="mkbModel" value="${_esc(cur.model || 'deepseek-chat')}" placeholder="deepseek-chat / qwen-plus / gpt-4o-mini">
            <div class="mkb-chips" id="mkbModelChips"></div>
          </div>
        </div>
        <div class="mkb-field">
          <label>API Key ${cur.has_key ? `<span class="tag ok" style="margin-left:6px">当前已保存：${_esc(cur.api_key_masked)}</span>` : '<span class="tag muted" style="margin-left:6px">未配置（仅使用内置规则引擎）</span>'}</label>
          <input type="password" id="mkbApiKey" placeholder="${cur.has_key ? '留空表示沿用已保存的密钥，输入新密钥则覆盖' : '请输入 API Key（本地 Ollama 可填 ollama）'}">
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <button type="button" class="btn primary" id="mkbSaveLlmBtn">保存模型配置</button>
          <button type="button" class="btn" id="mkbTestLlmBtn">测试连通性</button>
        </div>
        <div id="mkbLlmOut"></div>
      </div>
    `;

    const sel = document.getElementById('mkbProvSel');
    const urlInp = document.getElementById('mkbBaseUrl');
    const mdlInp = document.getElementById('mkbModel');
    const keyInp = document.getElementById('mkbApiKey');
    const chipsBox = document.getElementById('mkbModelChips');

    function renderChips(pid) {
      const p = providers.find(x => x.id === pid);
      const ms = (p && p.models) || [];
      chipsBox.innerHTML = ms.map(m => `<span class="mkb-chip" data-m="${_esc(m)}">${_esc(m)}</span>`).join('');
      chipsBox.querySelectorAll('.mkb-chip').forEach(c => {
        c.onclick = () => { mdlInp.value = c.getAttribute('data-m'); };
      });
    }
    renderChips(matchedId);

    sel.onchange = () => {
      const p = providers.find(x => x.id === sel.value);
      if (p) {
        if (p.base_url) urlInp.value = p.base_url;
        if (p.default_model) mdlInp.value = p.default_model;
        if (!p.need_key && !keyInp.value) keyInp.value = 'ollama';
      }
      renderChips(sel.value);
    };

    document.getElementById('mkbSaveLlmBtn').onclick = async () => {
      const payload = {
        base_url: urlInp.value.trim(),
        model: mdlInp.value.trim(),
      };
      if (keyInp.value.trim()) payload.api_key = keyInp.value.trim();
      const out = document.getElementById('mkbLlmOut');
      const r = await fetch('/api/config', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ llm: payload })
      }).then(x => x.json());
      if (r && r.ok) {
        _toast('大模型配置已保存（全站生效）');
        out.innerHTML = `<div class="mkb-res ok">✓ 已保存：${_esc(payload.base_url)} ｜ 模型 ${_esc(payload.model)}</div>`;
        // Refresh cached info
        const info = await fetch('/api/ai/bridge_info').then(x => x.json());
        if (info && info.ok) BRIDGE_INFO = info;
      } else {
        out.innerHTML = `<div class="mkb-res err">保存失败：${_esc((r && r.error) || '')}</div>`;
      }
    };

    document.getElementById('mkbTestLlmBtn').onclick = async () => {
      const out = document.getElementById('mkbLlmOut');
      out.innerHTML = '<div class="mkb-res">正在测试大模型接口连通性…</div>';
      const r = await fetch('/api/ai/llm_test', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          base_url: urlInp.value.trim(),
          model: mdlInp.value.trim(),
          api_key: keyInp.value.trim(),
        })
      }).then(x => x.json());
      if (r && r.ok) {
        out.innerHTML = `<div class="mkb-res ok">✓ 连接成功（${r.latency_ms} ms）\n接口：${_esc(r.url)}\n模型：${_esc(r.model)}\n回复：${_esc(r.reply)}</div>`;
      } else {
        out.innerHTML = `<div class="mkb-res err">✗ 连接失败：${_esc((r && r.error) || '未知错误')}</div>`;
      }
    };
  }

  function _init() {
    _injectStyle();
    _injectHeaderButton();
    _silentCheckUpdateBadge();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', _init);
  else _init();
})();
