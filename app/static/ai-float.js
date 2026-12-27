/* ============================================================================
 * MeshKit AI — Global Floating AI Assistant (Zero-Key 3-Way Bridge)
 * 悬浮在右下角，默认免 API Key 直接与本机绑定的 Antigravity / DeepSeek Harness / Codex
 * 双向互通：发送消息直达对应 AI，AI 的真实回答自动回传到本悬浮窗（跨 1~6 步骤持久保持）。
 * ============================================================================ */
(function () {
  if (window.__MK_AI_FLOAT_INIT__) return;
  window.__MK_AI_FLOAT_INIT__ = true;

  const STORAGE_HIST_KEY = 'mk_ai_float_history_v2';
  const STORAGE_OPEN_KEY = 'mk_ai_float_open_v1';
  const STORAGE_TARGET_KEY = 'mk_ai_float_target_v1';

  const STEP_META = {
    scdm: {
      label: '1 模型体检',
      welcome: '你好！已默认直连本机绑定的 Antigravity / DeepSeek Harness / Codex（免配置 API Key）。\n在「1 模型体检」里选好 SpaceClaim 零件后直接输入想法，发送后 AI 会自动处理并把回答回传到这里。',
      chips: [
        '分析当前选中零件应该保留还是抑制',
        '总结当前模型的简化优先级建议',
      ],
    },
    organize: {
      label: '2 重命名分组',
      welcome: '你好！当前在「2 重命名分组」。\n选中上方目标 AI 后直接发问，我会自动带入当前页面的分组与材料上下文，并把 AI 回答回传到悬浮窗。',
      chips: [
        '检查当前分组与材料分配是否合理',
        '哪些薄壁件适合单独分一组？',
      ],
    },
    contacts: {
      label: '3 接触关系',
      welcome: '你好！当前在「3 接触关系」。\n在 3D 图点选零件或接触后直接提问，我会自动附带该零件与接触统计发给所选 AI 并回传回答。',
      chips: [
        '分析当前选中零件的接触关系是否有遗漏或误连',
        '薄壁件设 Frictionless 接触需要注意什么？',
      ],
    },
    mesh: {
      label: '4 网格划分',
      welcome: '你好！当前在「4 网格划分」。\n直接发问即可把当前网格状态发给 Antigravity / DeepSeek Harness / Codex，并把回答回传到这里。',
      chips: [
        '针对当前模型推荐全局与局部网格尺寸',
        '出现网格失败体怎么快速定位修复？',
      ],
    },
    solve: {
      label: '5 求解监控',
      welcome: '你好！当前在「5 求解监控」。\n发消息时会自动附带当前实例的 solve.out 收敛曲线、报警和 file.cnd Top 5 数据，AI 分析完会自动把结论回传到这里。',
      chips: [
        '分析当前 solve.out 收敛状态和 file.cnd 接触数据',
        'Line Search 低于 0.15 该怎么排查？',
      ],
    },
    fluent: {
      label: '6 Fluent 设置',
      welcome: '你好！当前在「6 Fluent 设置」。\n免配置 API Key，选择上方任意已绑定 AI 即可双向对话，AI 回答会自动回传到本窗口。',
      chips: [
        '核对当前 Fluent 组分与边界设置是否合理',
        '如何判断储罐流体域已达到稳态平衡？',
      ],
    },
    report: {
      label: '7 截图报告',
      welcome: '你好！当前在「7 截图报告」。\n我会自动带入你当前选择的材料屈服强度、安全系数（动态许用应力）、多工况汇总指标和红区热点，帮你核对截云图与精简版 Word 报告结论。',
      chips: [
        '按当前材料与安全系数解读纯钢壳超许用红区分布',
        '帮我润色当前多工况对比结论（遵守四不做原则）',
      ],
    },
  };

  function _detectStep() {
    const p = (location.pathname || '/').toLowerCase();
    if (p.startsWith('/scdm')) return 'scdm';
    if (p.startsWith('/organize')) return 'organize';
    if (p.startsWith('/contacts')) return 'contacts';
    if (p.startsWith('/solve')) return 'solve';
    if (p.startsWith('/fluent')) return 'fluent';
    if (p.startsWith('/report')) return 'report';
    return 'mesh';
  }

  const CUR_STEP = _detectStep();
  const CUR_META = STEP_META[CUR_STEP] || STEP_META.mesh;

  let HISTORY = [];
  let IS_OPEN = false;
  let TARGET_AI = 'antigravity';
  let AGENTS = [
    { id: 'antigravity', label: 'Antigravity', direct: true, online: true, badge: '直连 · 自动回传' },
    { id: 'deepseek_harness', label: 'DeepSeek Harness', direct: false, online: false, badge: 'MCP 互通' },
    { id: 'codex', label: 'Codex', direct: false, online: false, badge: 'MCP 互通' },
  ];
  let _POLL_TIMER = null;

  function _loadState() {
    try {
      const raw = sessionStorage.getItem(STORAGE_HIST_KEY);
      if (raw) {
        const arr = JSON.parse(raw);
        if (Array.isArray(arr)) HISTORY = arr.slice(-40);
      }
      IS_OPEN = (sessionStorage.getItem(STORAGE_OPEN_KEY) === '1');
      const savedT = localStorage.getItem(STORAGE_TARGET_KEY);
      if (savedT && ['antigravity', 'deepseek_harness', 'codex'].includes(savedT)) {
        TARGET_AI = savedT;
      }
    } catch (e) {}
  }
  function _saveState() {
    try {
      sessionStorage.setItem(STORAGE_HIST_KEY, JSON.stringify(HISTORY.slice(-40)));
      sessionStorage.setItem(STORAGE_OPEN_KEY, IS_OPEN ? '1' : '0');
      localStorage.setItem(STORAGE_TARGET_KEY, TARGET_AI);
    } catch (e) {}
  }

  function _esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function _agentLabel(id) {
    const a = AGENTS.find(x => x.id === id);
    return a ? a.label : id;
  }

  function _collectPageContext() {
    const ctx = { step: CUR_STEP, step_label: CUR_META.label, url: location.pathname };
    try {
      if (CUR_STEP === 'scdm') {
        const h = window.__MK_SCDM_AI__ || {};
        if (typeof h.getModel === 'function') ctx.model = h.getModel();
        if (typeof h.getModelType === 'function') ctx.model_type = h.getModelType();
        if (typeof h.getIssue === 'function') ctx.selected_issue = h.getIssue();
        if (typeof h.getSelection === 'function') ctx.scdm_selection = h.getSelection();
        if (typeof h.getDiagnose === 'function') ctx.diagnose_summary = h.getDiagnose();
      } else if (CUR_STEP === 'solve') {
        if (window.ACTIVE_INST) {
          ctx.instance = {
            pid: window.ACTIVE_INST.pid,
            project: window.ACTIVE_INST.project,
            working_dir: window.ACTIVE_INST.working_dir,
            is_solving: window.ACTIVE_INST.is_solving,
          };
        }
        if (window.MONITOR_DATA) {
          const m = window.MONITOR_DATA;
          const so = m.solve_out || {};
          const cnd = m.file_cnd || {};
          ctx.monitor = {
            status: so.status,
            load_step: so.load_step,
            substep: so.substep,
            equil_iter: so.equil_iter,
            cum_iter: so.cum_iter,
            elapsed_s: so.elapsed_s,
            alarms: so.alarms || [],
            recent_iters: (so.iterations || []).slice(-6),
            cnd_top5: (cnd.top5_changes || []).slice(0, 5),
            cnd_diagnostics: (cnd.diagnostics || []).slice(0, 6),
          };
        }
      } else if (CUR_STEP === 'contacts') {
        if (window.BODY_FILTER) ctx.picked_body = window.BODY_FILTER;
        if (window.SELECTED) ctx.selected_kind = window.SELECTED.kind;
        if (window.CONN_DATA && window.CONN_DATA.summary) ctx.contacts_summary = window.CONN_DATA.summary;
      } else if (CUR_STEP === 'organize') {
        const txt = (document.getElementById('statBodies') || {}).textContent || '';
        if (txt) ctx.bodies_stat = txt;
      } else if (CUR_STEP === 'mesh') {
        const el = document.getElementById('mechTxt') || document.getElementById('statusText');
        if (el) ctx.status = el.textContent.trim();
      } else if (CUR_STEP === 'fluent') {
        const el = document.getElementById('flStatusTxt');
        if (el) ctx.fluent_status = el.textContent.trim();
      } else if (CUR_STEP === 'report') {
        if (window.ACTIVE_INST) {
          ctx.instance = { pid: window.ACTIVE_INST.pid, project: window.ACTIVE_INST.project };
        }
        if (window.REPORT_STATE) {
          ctx.report = {
            material_name: window.REPORT_STATE.material_name,
            yield_mpa: window.REPORT_STATE.yield_mpa,
            safety_factor: window.REPORT_STATE.safety_factor,
            allowable_mpa: window.REPORT_STATE.allowable_mpa,
            case_count: (window.REPORT_STATE.cases || []).length,
            cases: (window.REPORT_STATE.cases || []).map(c => ({
              case_name: c.case_name, overall_deform_mm: c.overall_deform_mm,
              shell_deform_mm: c.shell_deform_mm, shell_stress_mpa: c.shell_stress_mpa, pe_stress_mpa: c.pe_stress_mpa,
            })),
            red_zone_count: window.REPORT_STATE.last_red_zones ? (window.REPORT_STATE.last_red_zones.points || []).length : 0,
          };
        }
      }
    } catch (e) {}
    return ctx;
  }

  function _ctxSummaryLabel() {
    try {
      if (CUR_STEP === 'solve' && window.ACTIVE_INST) {
        const st = window.MONITOR_DATA && window.MONITOR_DATA.solve_out ? window.MONITOR_DATA.solve_out.status : '';
        return `${window.ACTIVE_INST.project} (PID ${window.ACTIVE_INST.pid})${st ? ' · ' + st : ''}`;
      }
      if (CUR_STEP === 'report') {
        const rs = window.REPORT_STATE || {};
        const instTxt = window.ACTIVE_INST ? `${window.ACTIVE_INST.project} · ` : '';
        return `${instTxt}${rs.material_name || 'Q235'} 许用 ${rs.allowable_mpa || 188} MPa · 篮子 ${(rs.cases || []).length} 工况`;
      }
      if (CUR_STEP === 'contacts' && window.BODY_FILTER) {
        return `已选零件：${window.BODY_FILTER.name}`;
      }
      if (CUR_STEP === 'scdm') {
        const h = window.__MK_SCDM_AI__ || {};
        const sel = (typeof h.getSelection === 'function') ? (h.getSelection() || []) : [];
        const iss = (typeof h.getIssue === 'function') ? h.getIssue() : null;
        if (sel.length) return `SpaceClaim 已选 ${sel.length} 件`;
        if (iss && iss.title) return `当前项：${iss.title}`;
      }
    } catch (e) {}
    return `自动附带「${CUR_META.label}」页面实时上下文`;
  }

  function _injectStyle() {
    if (document.getElementById('mkAiFloatCss')) return;
    const st = document.createElement('style');
    st.id = 'mkAiFloatCss';
    st.textContent = `
      #toast { bottom: 78px !important; }
      #mkAiFab {
        position: fixed; right: 22px; bottom: 20px; z-index: 9910;
        display: inline-flex; align-items: center; gap: 8px;
        padding: 10px 16px; border-radius: 999px; border: 1px solid rgba(255,255,255,0.28);
        background: linear-gradient(135deg, #007aff 0%, #2563eb 100%);
        color: #ffffff; font: 600 13px/1.2 "Segoe UI","Microsoft YaHei",system-ui,sans-serif;
        cursor: pointer; user-select: none;
        box-shadow: 0 10px 28px -6px rgba(0, 122, 255, 0.55), 0 2px 8px rgba(15, 23, 42, 0.14);
        transition: transform 160ms cubic-bezier(.22,1,.36,1), box-shadow 160ms ease;
      }
      #mkAiFab:hover {
        transform: translateY(-2px) scale(1.02);
        box-shadow: 0 14px 34px -6px rgba(0, 122, 255, 0.65), 0 4px 12px rgba(15, 23, 42, 0.16);
      }
      #mkAiFab:active { transform: scale(0.97); }
      #mkAiFab .fab-dot {
        width: 8px; height: 8px; border-radius: 50%; background: #86efac;
        box-shadow: 0 0 0 3px rgba(134, 239, 172, 0.28);
      }
      #mkAiFab .fab-step {
        font-size: 11px; font-weight: 500; padding: 2px 7px; border-radius: 999px;
        background: rgba(255,255,255,0.20); color: #eff6ff;
      }

      #mkAiDrawer {
        position: fixed; right: 22px; bottom: 72px; z-index: 9920;
        width: 445px; max-width: calc(100vw - 28px);
        height: 590px; max-height: calc(100vh - 96px);
        display: flex; flex-direction: column;
        background: rgba(255, 255, 255, 0.97);
        backdrop-filter: saturate(180%) blur(20px);
        -webkit-backdrop-filter: saturate(180%) blur(20px);
        border: 1px solid rgba(15, 23, 42, 0.12);
        border-radius: 16px;
        box-shadow: 0 24px 64px -12px rgba(15, 23, 42, 0.28), 0 4px 16px rgba(15, 23, 42, 0.08);
        color: #1e293b; overflow: hidden;
        opacity: 0; pointer-events: none;
        transform: translateY(14px) scale(0.96);
        transform-origin: bottom right;
        transition: opacity 180ms cubic-bezier(.22,1,.36,1), transform 200ms cubic-bezier(.22,1,.36,1);
      }
      #mkAiDrawer.open { opacity: 1; pointer-events: auto; transform: translateY(0) scale(1); }
      #mkAiDrawer.wide { width: 600px; height: 670px; }

      .mkf-hd {
        display: flex; align-items: center; gap: 7px; padding: 10px 13px;
        background: linear-gradient(180deg, #f8fafc 0%, #f1f5f9 100%);
        border-bottom: 1px solid rgba(15, 23, 42, 0.08); flex-shrink: 0;
      }
      .mkf-title { font-size: 13.5px; font-weight: 700; color: #0f172a; }
      .mkf-badge {
        font-size: 10.5px; font-weight: 600; padding: 2px 7px; border-radius: 999px;
        background: #eff6ff; color: #0066d6; border: 1px solid #bfdbfe; white-space: nowrap;
      }
      .mkf-icon-btn {
        background: transparent; border: 1px solid transparent; color: #475569;
        border-radius: 6px; padding: 3px 6px; font-size: 11.5px; cursor: pointer;
      }
      .mkf-icon-btn:hover { background: rgba(15,23,42,.06); color: #0f172a; }

      /* 三端 AI 互通切换栏 */
      .mkf-agents {
        display: flex; gap: 5px; padding: 7px 11px; background: #ffffff;
        border-bottom: 1px solid rgba(15, 23, 42, 0.07); flex-shrink: 0;
      }
      .mkf-ag {
        flex: 1; display: flex; flex-direction: column; align-items: center; gap: 1px;
        padding: 5px 6px; border-radius: 9px; border: 1px solid rgba(15, 23, 42, 0.10);
        background: #f8fafc; cursor: pointer; transition: all .14s ease; color: #334155;
      }
      .mkf-ag:hover { border-color: #93c5fd; background: #eff6ff; }
      .mkf-ag.active {
        background: #eff6ff; border: 1.5px solid #007aff; color: #0055c4;
        box-shadow: 0 2px 8px rgba(0, 122, 255, 0.14);
      }
      .mkf-ag-top { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; font-weight: 700; }
      .mkf-ag-dot { width: 7px; height: 7px; border-radius: 50%; background: #94a3b8; }
      .mkf-ag-dot.direct { background: #10b981; box-shadow: 0 0 6px #10b981; }
      .mkf-ag-dot.online { background: #3b82f6; box-shadow: 0 0 6px #3b82f6; }
      .mkf-ag-sub { font-size: 10px; color: #64748b; white-space: nowrap; }
      .mkf-ag.active .mkf-ag-sub { color: #1d4ed8; font-weight: 600; }

      .mkf-ctx {
        display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
        padding: 6px 12px; background: #fafcff;
        border-bottom: 1px solid rgba(15, 23, 42, 0.06);
        font-size: 11.5px; color: #475569; flex-shrink: 0;
      }
      .mkf-ctx-btn {
        padding: 2px 8px; border-radius: 6px; border: 1px solid #cbd5e1;
        background: #ffffff; color: #1e293b; font-size: 11.5px; cursor: pointer;
      }
      .mkf-ctx-btn:hover { border-color: #007aff; color: #0066d6; background: #eff6ff; }
      .mkf-ctx-txt { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #334155; }
      .mkf-dsh-bar {
        display: none; align-items: center; gap: 7px; padding: 6px 12px;
        background: #fffbeb; border-bottom: 1px solid #fde68a;
        font-size: 11.5px; color: #92400e; flex-shrink: 0;
      }
      .mkf-dsh-bar.show { display: flex; }
      .mkf-dsh-bar.ok { background: #ecfdf5; border-color: #a7f3d0; color: #065f46; }
      .mkf-dsh-bar .dsh-txt { flex: 1; line-height: 1.35; }
      .mkf-dsh-btn {
        padding: 3px 9px; border-radius: 6px; font-size: 11px; font-weight: 600;
        cursor: pointer; border: 1px solid #f59e0b; background: #ffffff; color: #b45309;
        white-space: nowrap;
      }
      .mkf-dsh-btn:hover { background: #fef3c7; }

      .mkf-msgs {
        flex: 1; overflow-y: auto; padding: 12px 13px;
        display: flex; flex-direction: column; gap: 9px; background: #f5f7fb;
      }
      .mkf-msg {
        max-width: 93%; padding: 9px 11px; border-radius: 11px;
        font-size: 12.5px; line-height: 1.55; white-space: pre-wrap; word-break: break-word;
      }
      .mkf-msg.user {
        align-self: flex-end; background: #007aff; color: #ffffff;
        border-bottom-right-radius: 4px; box-shadow: 0 2px 8px rgba(0, 122, 255, 0.25);
      }
      .mkf-msg.ai {
        align-self: flex-start; background: #ffffff; color: #1e293b;
        border: 1px solid rgba(15, 23, 42, 0.09); border-bottom-left-radius: 4px;
        box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
      }
      .mkf-msg.pending { background: #fffbeb; border-color: #fde68a; color: #78350f; }
      .mkf-msg-meta {
        font-size: 10.5px; opacity: .72; margin-bottom: 4px;
        display: flex; align-items: center; gap: 5px;
      }
      .mkf-spin {
        display: inline-block; width: 11px; height: 11px; border-radius: 50%;
        border: 2px solid rgba(0, 122, 255, 0.25); border-top-color: #007aff;
        animation: mkfsp .75s linear infinite;
      }
      @keyframes mkfsp { to { transform: rotate(360deg); } }
      .mkf-msg-act { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 7px; }
      .mkf-act-btn {
        padding: 3px 9px; border-radius: 7px; font-size: 11.5px; font-weight: 600;
        cursor: pointer; border: 1px solid #bfdbfe; background: #eff6ff; color: #0066d6;
      }
      .mkf-act-btn:hover { background: #dbeafe; }
      .mkf-act-btn.ok { background: #ecfdf5; border-color: #a7f3d0; color: #047857; }
      .mkf-act-btn.warn { background: #fffbeb; border-color: #fde68a; color: #b45309; }

      .mkf-chips {
        display: flex; gap: 5px; flex-wrap: wrap; padding: 6px 12px 4px;
        background: #ffffff; border-top: 1px solid rgba(15, 23, 42, 0.06); flex-shrink: 0;
      }
      .mkf-chip {
        padding: 3px 9px; border-radius: 999px; font-size: 11px; cursor: pointer;
        background: #f1f5f9; border: 1px solid rgba(15, 23, 42, 0.08); color: #334155;
      }
      .mkf-chip:hover { background: #eff6ff; border-color: #93c5fd; color: #0066d6; }

      .mkf-foot {
        padding: 8px 11px 10px; background: #ffffff;
        display: flex; flex-direction: column; gap: 6px; flex-shrink: 0;
      }
      .mkf-ta {
        width: 100%; resize: none; min-height: 52px; max-height: 120px;
        padding: 7px 10px; border-radius: 9px;
        border: 1px solid rgba(15, 23, 42, 0.14); background: #f8fafc;
        color: #0f172a; font: 12.5px/1.45 "Segoe UI","Microsoft YaHei",system-ui,sans-serif; outline: none;
      }
      .mkf-ta:focus { border-color: #007aff; background: #ffffff; }
      .mkf-foot-row { display: flex; align-items: center; gap: 6px; }
      .mkf-btn {
        padding: 5px 11px; border-radius: 7px; font-size: 12px; font-weight: 600;
        cursor: pointer; border: 1px solid #cbd5e1; background: #ffffff; color: #334155;
      }
      .mkf-btn:hover:not(:disabled) { background: #f1f5f9; border-color: #94a3b8; }
      .mkf-btn.primary { background: #007aff; border-color: #007aff; color: #ffffff; }
      .mkf-btn.primary:hover:not(:disabled) { background: #0066d6; }
      .mkf-btn.ok { background: #ecfdf5; border-color: #86efac; color: #047857; }
      .mkf-btn:disabled { opacity: .5; cursor: not-allowed; }
    `;
    document.head.appendChild(st);
  }

  function _renderAgentTabs() {
    const bar = document.getElementById('mkfAgentsBar');
    if (!bar) return;
    bar.innerHTML = AGENTS.map(a => {
      const act = (a.id === TARGET_AI) ? 'active' : '';
      const dotCls = a.direct ? 'direct' : (a.online ? 'online' : '');
      return `<button type="button" class="mkf-ag ${act}" data-ag="${_esc(a.id)}" title="${_esc(a.detail || a.badge)}">` +
        `<span class="mkf-ag-top"><i class="mkf-ag-dot ${dotCls}"></i>${_esc(a.label)}</span>` +
        `<span class="mkf-ag-sub">${_esc(a.badge || 'MCP 互通')}</span>` +
        `</button>`;
    }).join('');
    bar.querySelectorAll('.mkf-ag').forEach(btn => {
      btn.onclick = () => {
        TARGET_AI = btn.getAttribute('data-ag');
        _saveState();
        _renderAgentTabs();
        const sendBtn = document.getElementById('mkfBtnSend');
        if (sendBtn) sendBtn.textContent = '发给 ' + _agentLabel(TARGET_AI);
      };
    });
    const sendBtn = document.getElementById('mkfBtnSend');
    if (sendBtn) sendBtn.textContent = '发给 ' + _agentLabel(TARGET_AI);
    _renderDshPluginBar();
  }

  function _renderDshPluginBar() {
    const bar = document.getElementById('mkfDshBar');
    if (!bar) return;
    const dsh = AGENTS.find(x => x.id === 'deepseek_harness');
    if (TARGET_AI !== 'deepseek_harness' || !dsh || dsh.plugin_online) {
      bar.className = 'mkf-dsh-bar';
      bar.innerHTML = '';
      return;
    }
    bar.className = 'mkf-dsh-bar show';
    if (dsh.plugin_installed) {
      bar.innerHTML =
        `<span class="dsh-txt">🔌 直连插件已安装，重启一次 DeepSeek Harness 后即自动接收并回传</span>` +
        `<button type="button" class="mkf-dsh-btn" id="mkfBtnReinstallDsh">更新插件</button>`;
    } else {
      bar.innerHTML =
        `<span class="dsh-txt">尚未安装 DeepSeek Harness 原生直连插件</span>` +
        `<button type="button" class="mkf-dsh-btn" id="mkfBtnReinstallDsh">一键安装插件</button>`;
    }
    const btn = document.getElementById('mkfBtnReinstallDsh');
    if (btn) {
      btn.onclick = async () => {
        btn.disabled = true;
        btn.textContent = '安装中…';
        try {
          const r = await fetch('/api/ai/relay/install_dsh_plugin', { method: 'POST' }).then(x => x.json());
          if (r && r.ok) {
            HISTORY.push({
              role: 'assistant',
              agent_label: 'DeepSeek Harness 插件',
              step_label: CUR_META.label,
              status: 'done',
              content: r.message || '直连插件已安装，请重启一次 DeepSeek Harness 生效。',
            });
            _saveState();
            _renderAllMessages();
            await _loadAgentsStatus();
          } else {
            btn.disabled = false;
            btn.textContent = '重试安装';
            alert('安装失败：' + ((r && r.error) || '未知错误'));
          }
        } catch (e) {
          btn.disabled = false;
          btn.textContent = '重试安装';
        }
      };
    }
  }

  function _mountUI() {
    if (document.getElementById('mkAiFab')) return;
    const fab = document.createElement('button');
    fab.type = 'button';
    fab.id = 'mkAiFab';
    fab.title = '打开/收起悬浮 AI 助手（免 Key 直连 Antigravity / DeepSeek Harness / Codex）';
    fab.innerHTML = `<span class="fab-dot"></span><span>AI 助手</span><span class="fab-step">${_esc(CUR_META.label)}</span>`;
    fab.onclick = () => toggleDrawer();
    document.body.appendChild(fab);

    const dr = document.createElement('div');
    dr.id = 'mkAiDrawer';
    dr.setAttribute('role', 'dialog');
    dr.setAttribute('aria-label', 'MeshKit 悬浮 AI 助手');
    dr.innerHTML = `
      <div class="mkf-hd">
        <span class="mkf-title">AI 互通助手</span>
        <span class="mkf-badge">${_esc(CUR_META.label)}</span>
        <span style="flex:1"></span>
        <button type="button" class="mkf-icon-btn" id="mkfBtnSize" title="切换宽屏/标准窗口">⤢</button>
        <button type="button" class="mkf-icon-btn" id="mkfBtnClear" title="清空当前对话记录">清空</button>
        <button type="button" class="mkf-icon-btn" id="mkfBtnBridge" title="查看 MCP 绑定配置（Antigravity / Codex / DeepSeek Harness）">MCP</button>
        <button type="button" class="mkf-icon-btn" id="mkfBtnClose" title="收起悬浮窗">✕</button>
      </div>
      <div class="mkf-agents" id="mkfAgentsBar"></div>
      <div class="mkf-dsh-bar" id="mkfDshBar"></div>
      <div class="mkf-ctx" id="mkfCtxBar">
        ${CUR_STEP === 'scdm' ? `<button type="button" class="mkf-ctx-btn" id="mkfBtnGrabSel">🎯 读取 SpaceClaim 选中件</button>` : ''}
        <span class="mkf-ctx-txt" id="mkfCtxTxt">${_esc(_ctxSummaryLabel())}</span>
      </div>
      <div class="mkf-msgs" id="mkfMsgs"></div>
      <div class="mkf-chips" id="mkfChips">
        ${(CUR_META.chips || []).map(c => `<button type="button" class="mkf-chip" data-q="${_esc(c)}">${_esc(c)}</button>`).join('')}
      </div>
      <div class="mkf-foot">
        <textarea class="mkf-ta" id="mkfInput" rows="2" placeholder="直接输入问题或指令，免 Key 发给上方选中的 AI 并自动回传回答（Enter 发送，Shift+Enter 换行）…"></textarea>
        <div class="mkf-foot-row">
          ${CUR_STEP === 'scdm' ? `<button type="button" class="mkf-btn ok" id="mkfBtnSaveRule" title="把输入框内容沉淀为 SpaceClaim 长期工艺规则">🧠 记为规则</button>` : ''}
          <span style="flex:1;font-size:11px;color:#64748b" id="mkfHintTxt">免 API Key · 双向互通</span>
          <button type="button" class="mkf-btn primary" id="mkfBtnSend">发给 Antigravity</button>
        </div>
      </div>
    `;
    document.body.appendChild(dr);

    document.getElementById('mkfBtnClose').onclick = () => toggleDrawer(false);
    document.getElementById('mkfBtnSize').onclick = () => dr.classList.toggle('wide');
    document.getElementById('mkfBtnClear').onclick = () => {
      HISTORY = [];
      _saveState();
      _renderAllMessages();
    };
    document.getElementById('mkfBtnBridge').onclick = () => {
      const b = document.getElementById('btnOpenAiBridge');
      if (b) b.click();
    };
    document.getElementById('mkfBtnSend').onclick = () => sendChat();
    const btnRule = document.getElementById('mkfBtnSaveRule');
    if (btnRule) btnRule.onclick = () => saveScdmRule();
    const btnGrab = document.getElementById('mkfBtnGrabSel');
    if (btnGrab) btnGrab.onclick = async () => {
      const h = window.__MK_SCDM_AI__ || {};
      if (typeof h.grabSelection === 'function') {
        await h.grabSelection();
        _refreshCtxBar();
      }
    };
    const inp = document.getElementById('mkfInput');
    inp.addEventListener('keydown', e => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendChat();
      }
    });
    dr.querySelectorAll('.mkf-chip').forEach(ch => {
      ch.onclick = () => {
        inp.value = ch.getAttribute('data-q') || '';
        sendChat();
      };
    });

    _renderAgentTabs();
    _renderAllMessages();
    if (IS_OPEN) dr.classList.add('open');
  }

  function _refreshCtxBar() {
    const el = document.getElementById('mkfCtxTxt');
    if (el) el.textContent = _ctxSummaryLabel();
  }

  function toggleDrawer(force) {
    const dr = document.getElementById('mkAiDrawer');
    if (!dr) return;
    IS_OPEN = (typeof force === 'boolean') ? force : !IS_OPEN;
    dr.classList.toggle('open', IS_OPEN);
    _saveState();
    if (IS_OPEN) {
      _refreshCtxBar();
      const msgs = document.getElementById('mkfMsgs');
      if (msgs) msgs.scrollTop = msgs.scrollHeight;
      setTimeout(() => { const inp = document.getElementById('mkfInput'); if (inp) inp.focus(); }, 160);
    }
  }

  function _copyText(txt) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).catch(() => {});
    }
  }

  function _renderAllMessages() {
    const box = document.getElementById('mkfMsgs');
    if (!box) return;
    box.innerHTML = '';
    if (!HISTORY.length) {
      const div = document.createElement('div');
      div.className = 'mkf-msg ai';
      div.innerHTML = `<div class="mkf-msg-meta">${_esc(CUR_META.label)} · 免 Key 互通</div><div>${_esc(CUR_META.welcome)}</div>`;
      box.appendChild(div);
      return;
    }
    for (const item of HISTORY) {
      const div = document.createElement('div');
      const isPending = (item.status === 'running' || item.status === 'pending_relay');
      div.className = 'mkf-msg ' + (item.role === 'user' ? 'user' : ('ai' + (isPending ? ' pending' : '')));

      const meta = document.createElement('div');
      meta.className = 'mkf-msg-meta';
      if (isPending) {
        meta.innerHTML = `<span class="mkf-spin"></span><span>${_esc(item.step_label || '')} · ${_esc(item.agent_label || _agentLabel(item.target))} ${item.msg_id ? '(' + _esc(item.msg_id) + ')' : ''}</span>`;
      } else {
        meta.textContent = [item.step_label, item.agent_label].filter(Boolean).join(' · ');
      }
      div.appendChild(meta);

      const body = document.createElement('div');
      body.textContent = item.content || item.progress || '';
      div.appendChild(body);

      if (item.status === 'pending_relay' && item.msg_id && item.mode !== 'dsh_plugin') {
        const actBar = document.createElement('div');
        actBar.className = 'mkf-msg-act';
        if (item.trigger_prompt) {
          const b1 = document.createElement('button');
          b1.type = 'button';
          b1.className = 'mkf-act-btn warn';
          b1.textContent = '📋 重新复制给 ' + _agentLabel(item.target);
          b1.onclick = () => {
            _copyText(item.trigger_prompt);
            b1.textContent = '✓ 已复制，粘贴发送即可自动回传';
          };
          actBar.appendChild(b1);
        }
        const b2 = document.createElement('button');
        b2.type = 'button';
        b2.className = 'mkf-act-btn ok';
        b2.textContent = '📥 手动贴回回复';
        b2.onclick = async () => {
          const txt = prompt('可将外部 AI 的回答粘贴到这里，自动归档回本悬浮窗：');
          if (txt && txt.trim()) {
            await fetch('/api/ai/relay/reply', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ msg_id: item.msg_id, reply: txt.trim(), agent: item.target }),
            });
            await _pollPendingOnce();
          }
        };
        actBar.appendChild(b2);
        div.appendChild(actBar);
      }

      box.appendChild(div);
    }
    box.scrollTop = box.scrollHeight;
  }

  async function _loadAgentsStatus() {
    try {
      const r = await fetch('/api/ai/relay/status').then(x => x.json());
      if (r && r.ok && Array.isArray(r.agents)) {
        AGENTS = r.agents;
        if (!localStorage.getItem(STORAGE_TARGET_KEY) && r.default_agent) {
          TARGET_AI = r.default_agent;
        }
        _renderAgentTabs();
      }
    } catch (e) {}
  }

  async function sendChat() {
    const inp = document.getElementById('mkfInput');
    const txt = (inp && inp.value || '').trim();
    if (!txt) return;
    inp.value = '';
    _refreshCtxBar();

    const target = TARGET_AI;
    const agLbl = _agentLabel(target);

    // 历史对话（只传已完成的文本，避免循环）
    const cleanHist = HISTORY
      .filter(x => x.role === 'user' || (x.role === 'assistant' && x.status === 'done'))
      .slice(-6)
      .map(x => ({ role: x.role, content: x.content }));

    HISTORY.push({ role: 'user', content: txt, step_label: CUR_META.label, agent_label: '→ ' + agLbl, status: 'done' });
    const placeholder = {
      role: 'assistant',
      target,
      agent_label: agLbl,
      step_label: CUR_META.label,
      status: 'running',
      msg_id: '',
      content: `正在发送给 ${agLbl}…`,
    };
    HISTORY.push(placeholder);
    _saveState();
    _renderAllMessages();

    try {
      const r = await fetch('/api/ai/relay/send', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          target,
          message: txt,
          step: CUR_STEP,
          step_label: CUR_META.label,
          context: _collectPageContext(),
          history: cleanHist,
        }),
      }).then(x => x.json());

      if (r && r.ok && r.message) {
        const m = r.message;
        placeholder.msg_id = m.id;
        placeholder.mode = m.mode || '';
        placeholder.status = m.status;
        placeholder.content = m.reply || m.progress || `已发送给 ${agLbl}，等待回复…`;
        placeholder.trigger_prompt = m.trigger_prompt || '';
        _saveState();
        _renderAllMessages();
        _ensurePolling();
      } else {
        placeholder.status = 'error';
        placeholder.content = '发送失败：' + ((r && r.error) || '未知错误');
        _saveState();
        _renderAllMessages();
      }
    } catch (e) {
      placeholder.status = 'error';
      placeholder.content = '网络异常：' + e;
      _saveState();
      _renderAllMessages();
    }
  }

  async function _pollPendingOnce() {
    const pendings = HISTORY.filter(x => x.role === 'assistant' && x.msg_id && (x.status === 'running' || x.status === 'pending_relay'));
    if (!pendings.length) {
      if (_POLL_TIMER) { clearInterval(_POLL_TIMER); _POLL_TIMER = null; }
      return;
    }
    let changed = false;
    for (const item of pendings) {
      try {
        const r = await fetch('/api/ai/relay/poll?id=' + encodeURIComponent(item.msg_id)).then(x => x.json());
        if (r && r.ok && r.message) {
          const m = r.message;
          if (m.status !== item.status || (m.reply && m.reply !== item.content) || (m.progress && m.status === 'running' && m.progress !== item.content)) {
            item.status = m.status;
            if (m.reply_agent) item.agent_label = m.reply_agent;
            if (m.status === 'done' || m.status === 'error') {
              item.content = m.reply || m.progress || '已完成';
            } else {
              item.content = m.progress || item.content;
            }
            changed = true;
          }
        }
      } catch (e) {}
    }
    if (changed) {
      _saveState();
      _renderAllMessages();
    }
    const stillPending = HISTORY.some(x => x.role === 'assistant' && x.msg_id && (x.status === 'running' || x.status === 'pending_relay'));
    if (!stillPending && _POLL_TIMER) {
      clearInterval(_POLL_TIMER);
      _POLL_TIMER = null;
    }
  }

  function _ensurePolling() {
    const hasPending = HISTORY.some(x => x.role === 'assistant' && x.msg_id && (x.status === 'running' || x.status === 'pending_relay'));
    if (hasPending && !_POLL_TIMER) {
      _POLL_TIMER = setInterval(_pollPendingOnce, 1600);
    }
  }

  async function saveScdmRule() {
    const inp = document.getElementById('mkfInput');
    const txt = (inp && inp.value || '').trim();
    if (!txt) {
      HISTORY.push({ role: 'assistant', content: '请先在输入框中写下要记住的工艺规则，再点击「记为规则」。', step_label: CUR_META.label, agent_label: '工艺记忆库', status: 'done' });
      _renderAllMessages();
      return;
    }
    const h = window.__MK_SCDM_AI__ || {};
    if (typeof h.saveInputRule === 'function') {
      const msg = await h.saveInputRule(txt);
      if (msg) {
        inp.value = '';
        HISTORY.push({ role: 'assistant', content: msg, step_label: CUR_META.label, agent_label: '工艺记忆库', status: 'done' });
        _saveState();
        _renderAllMessages();
      }
    }
  }

  window.MeshKitAIFloat = {
    open: () => toggleDrawer(true),
    close: () => toggleDrawer(false),
    toggle: () => toggleDrawer(),
    refreshContext: _refreshCtxBar,
  };

  function _boot() {
    _loadState();
    _injectStyle();
    _mountUI();
    _loadAgentsStatus();
    _ensurePolling();
    setInterval(() => { if (IS_OPEN) _refreshCtxBar(); }, 2500);
    setInterval(() => { if (IS_OPEN) _loadAgentsStatus(); }, 6000);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', _boot);
  } else {
    _boot();
  }
})();
