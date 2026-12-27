/* ============================================================================
 * MeshKit AI — Unified Minimalist Linear SVG Icon System (SF Symbols / Lucide)
 * Replaces inconsistent colorful emojis across all 5 pages & dynamic UI with
 * crisp, monochrome, currentColor 1.8px-stroke vector icons.
 * ============================================================================ */
(function () {
  if (window.__MK_ICONS_INIT__) return;
  window.__MK_ICONS_INIT__ = true;

  const ICONS = {
    search:   '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    refresh:  '<path d="M21 12a9 9 0 0 0-15.5-6.3L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 15.5 6.3L21 16"/><path d="M16 16h5v5"/>',
    solid:    '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><path d="m3.3 7 8.7 5 8.7-5"/><path d="M12 22V12"/>',
    layers:   '<path d="m12 2 9 5-9 5-9-5 9-5z"/><path d="m3 12 9 5 9-5"/><path d="m3 17 9 5 9-5"/>',
    wire:     '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18"/><path d="M3 15h18"/><path d="M9 3v18"/><path d="M15 3v18"/>',
    target:   '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3"/><path d="M12 2v3"/><path d="M12 19v3"/><path d="M2 12h3"/><path d="M19 12h3"/>',
    trash:    '<path d="M3 6h18"/><path d="M8 6V4a1.5 1.5 0 0 1 1.5-1.5h5A1.5 1.5 0 0 1 16 4v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/>',
    link:     '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
    alert:    '<path d="m10.29 3.86-8.4 14.5A2 2 0 0 0 3.6 21h16.8a2 2 0 0 0 1.71-2.64l-8.4-14.5a2 2 0 0 0-3.42 0z"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
    ban:      '<circle cx="12" cy="12" r="9"/><path d="m5.6 5.6 12.8 12.8"/>',
    errDot:   '<circle cx="12" cy="12" r="9"/><path d="M12 8v4"/><path d="M12 16h.01"/>',
    shell:    '<path d="M2 7c2-2 4-2 6 0s4 2 6 0 4-2 6 0"/><path d="M2 12c2-2 4-2 6 0s4 2 6 0 4-2 6 0"/><path d="M2 17c2-2 4-2 6 0s4 2 6 0 4-2 6 0"/>',
    list:     '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8"/><path d="M8 12h8"/><path d="M8 16h5"/>',
    tag:      '<path d="M12 2H4a2 2 0 0 0-2 2v8l9.29 9.29a2 2 0 0 0 2.83 0l6.17-6.17a2 2 0 0 0 0-2.83L12 2z"/><circle cx="7.5" cy="7.5" r="1.2"/>',
    zap:      '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    clock:    '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    inbox:    '<path d="M4 4h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z"/><path d="m22 6-10 7L2 6"/>',
    download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m7 10 5 5 5-5"/><path d="M12 15V3"/>',
    bulb:     '<path d="M9 18h6"/><path d="M10 22h4"/><path d="M12 2a7 7 0 0 0-4 12.7V16a1 1 0 0 0 1 1h6a1 1 0 0 0 1-1v-1.3A7 7 0 0 0 12 2z"/>',
    lock:     '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    unlock:   '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 7.6-1.7"/>',
    launch:   '<path d="M5 12h14"/><path d="m13 5 7 7-7 7"/>',
    sparkle:  '<path d="M12 3l1.8 4.6L18.5 9l-4.7 1.4L12 15l-1.8-4.6L5.5 9l4.7-1.4L12 3z"/><path d="M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9L19 15z"/>',
    edit:     '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4 12.5-12.5z"/>',
    cylinder: '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.66 3.58 3 8 3s8-1.34 8-3V5"/><path d="M4 12c0 1.66 3.58 3 8 3s8-1.34 8-3"/>',
    flask:    '<path d="M9 3h6"/><path d="M10 3v6.5L4.8 18.4A2 2 0 0 0 6.5 21h11a2 2 0 0 0 1.7-2.6L14 9.5V3"/><path d="M7.5 15h9"/>',
    folder:   '<path d="M3 6a2 2 0 0 1 2-2h4.5l2 2H19a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6z"/>',
    pause:    '<rect x="6" y="4" width="4" height="16" rx="1"/><rect x="14" y="4" width="4" height="16" rx="1"/>',
    play:     '<polygon points="6 4 20 12 6 20 6 4"/>',
    wrench:   '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>',
    clean:    '<path d="M12 3v4"/><path d="m16.2 7.8 2.8-2.8"/><path d="M3 20h18"/><path d="M5 20l4-9h6l4 9"/>',
    globe:    '<circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><path d="M12 3a14 14 0 0 1 0 18"/><path d="M12 3a14 14 0 0 0 0 18"/>',
    save:     '<path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><path d="M17 21v-8H7v8"/><path d="M7 3v5h8"/>',
    check:    '<polyline points="20 6 9 17 4 12"/>',
    checkCir: '<circle cx="12" cy="12" r="9"/><path d="m8.5 12.5 2.5 2.5 4.5-5.5"/>',
    x:        '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    star:     '<polygon points="12 2 15.1 8.3 22 9.3 17 14.1 18.2 21 12 17.7 5.8 21 7 14.1 2 9.3 8.9 8.3 12 2"/>',
    camera:   '<path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/>',
    chart:    '<path d="M3 3v18h18"/><path d="M8 17v-5"/><path d="M13 17V9"/><path d="M18 17v-8"/>',
    scale:    '<path d="M12 3v18"/><path d="M5 7h14"/><path d="m3 14 2-7 2 7a3 3 0 0 1-4 0z"/><path d="m17 14 2-7 2 7a3 3 0 0 1-4 0z"/><path d="M8 21h8"/>',
    plus:     '<path d="M12 5v14"/><path d="M5 12h14"/>',
    chat:     '<path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/>',
    doc:      '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><path d="M8 13h8"/><path d="M8 17h6"/>',
    docs:     '<rect x="5" y="4" width="14" height="16" rx="2"/><path d="M9 8h6"/><path d="M9 12h6"/><path d="M9 16h4"/>',
    bricks:   '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18"/><path d="M3 16h18"/><path d="M12 4v6"/><path d="M8 10v6"/><path d="M16 10v6"/><path d="M12 16v4"/>',
    magnet:   '<path d="M6 15v-5a6 6 0 1 1 12 0v5"/><path d="M6 15v3a2 2 0 0 0 4 0v-3"/><path d="M14 15v3a2 2 0 0 0 4 0v-3"/><path d="M6 13h4"/><path d="M14 13h4"/>',
    plug:     '<path d="M12 22v-5"/><path d="M9 8V2"/><path d="M15 8V2"/><path d="M18 8v4a6 6 0 0 1-12 0V8z"/>',
    eye:      '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7z"/><circle cx="12" cy="12" r="3"/>',
    flame:    '<path d="M12 22c4.5 0 7-3.2 7-7.2 0-3.2-2-5.8-4.2-7.8-.2 2-1.3 3.2-2.8 3.6.5-2.7-.3-5.6-2.5-7.6-.2 2.9-2 4.9-3.4 6.8C5.4 11 5 12.8 5 14.8 5 18.8 7.5 22 12 22z"/>',
    statusOn: '<circle cx="12" cy="12" r="5" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="9"/>',
    statusOff:'<circle cx="12" cy="12" r="8"/>',
  };

  // Exact mapping for every audited emoji & pictograph
  const MAP = {
    '\uD83D\uDD0D': 'search',   // 🔍
    '\uD83D\uDD04': 'refresh',  // 🔄
    '\uD83D\uDC8E': 'solid',    // 💎
    '\uD83D\uDC7B': 'layers',   // 👻
    '\uD83D\uDD32': 'wire',     // 🔲
    '\uD83C\uDFAF': 'target',   // 🎯
    '\uD83D\uDDD1': 'trash',    // 🗑
    '\uD83D\uDD17': 'link',     // 🔗
    '\u26A0':       'alert',    // ⚠
    '\uD83D\uDEAB': 'ban',      // 🚫
    '\u26D4':       'ban',      // ⛔
    '\uD83D\uDD34': 'errDot',   // 🔴
    '\uD83C\uDF0A': 'shell',    // 🌊
    '\uD83D\uDCE6': 'solid',    // 📦
    '\uD83D\uDCCB': 'list',     // 📋
    '\uD83C\uDFF7': 'tag',      // 🏷
    '\u26A1':       'zap',      // ⚡
    '\u23F3':       'clock',    // ⏳
    '\uD83D\uDCE9': 'inbox',    // 📩
    '\uD83D\uDCE5': 'download', // 📥
    '\uD83D\uDCA1': 'bulb',     // 💡
    '\uD83D\uDD12': 'lock',     // 🔒
    '\uD83D\uDD13': 'unlock',   // 🔓
    '\uD83D\uDE80': 'launch',   // 🚀
    '\uD83E\uDDE0': 'sparkle',  // 🧠
    '\uD83E\uDD16': 'sparkle',  // 🤖
    '\u2728':       'sparkle',  // ✨
    '\u270E':       'edit',     // ✎
    '\uD83D\uDCDD': 'edit',     // 📝
    '\uD83D\uDEE2': 'cylinder', // 🛢
    '\uD83D\uDD2C': 'flask',    // 🔬
    '\uD83E\uDDEA': 'flask',    // 🧪
    '\uD83D\uDCC1': 'folder',   // 📁
    '\u23F8':       'pause',    // ⏸
    '\u25B6':       'play',     // ▶
    '\uD83D\uDD27': 'wrench',   // 🔧
    '\uD83E\uDDF9': 'clean',    // 🧹
    '\uD83C\uDF10': 'globe',    // 🌐
    '\uD83D\uDCBE': 'save',     // 💾
    '\u2705':       'checkCir', // ✅
    '\u2713':       'check',    // ✓
    '\u2714':       'check',    // ✔
    '\u2717':       'x',        // ✗
    '\u2716':       'x',        // ✖
    '\u2715':       'x',        // ✕
    '\u2605':       'star',     // ★
    '\uD83D\uDCF8': 'camera',   // 📸
    '\uD83D\uDCF7': 'camera',   // 📷
    '\uD83D\uDCCA': 'chart',    // 📊
    '\u2696':       'scale',    // ⚖
    '\u2795':       'plus',     // ➕
    '\uD83D\uDCAC': 'chat',     // 💬
    '\uD83D\uDCC4': 'doc',      // 📄
    '\uD83D\uDCD1': 'docs',     // 📑
    '\uD83E\uDDF1': 'bricks',   // 🧱
    '\uD83E\uDDF2': 'magnet',   // 🧲
    '\uD83D\uDD0C': 'plug',     // 🔌
    '\uD83D\uDC41': 'eye',      // 👁
    '\uD83D\uDD25': 'flame',    // 🔥
    '\uD83D\uDFE2': 'statusOn', // 🟢
    '\u26AA':       'statusOff',// ⚪
    '\uD83C\uDF89': 'checkCir', // 🎉
  };

  // Build single compiled regex (longest keys first, optional variation selector U+FE0F)
  const keys = Object.keys(MAP).sort((a, b) => b.length - a.length);
  const RE = new RegExp('(' + keys.map(k => k.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|') + ')\uFE0F?', 'g');

  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'TEXTAREA', 'INPUT', 'OPTION', 'SELECT', 'PRE', 'CODE', 'SVG', 'NOSCRIPT']);

  function injectStyle() {
    if (document.getElementById('mkIconsCss')) return;
    const st = document.createElement('style');
    st.id = 'mkIconsCss';
    st.textContent = `
      .mk-ico{display:inline-flex;align-items:center;justify-content:center;
        width:1em;height:1em;vertical-align:-0.14em;flex-shrink:0;line-height:1;
        margin-right:0.32em;color:currentColor}
      .mk-ico svg{width:1.05em;height:1.05em;display:block;stroke:currentColor;
        fill:none;stroke-width:1.85;stroke-linecap:round;stroke-linejoin:round}
      button > .mk-ico:only-child{margin-right:0}
    `;
    document.head.appendChild(st);
  }

  function makeIconByName(name) {
    const body = ICONS[name];
    if (!body) return null;
    const sp = document.createElement('span');
    sp.className = 'mk-ico';
    sp.setAttribute('aria-hidden', 'true');
    sp.innerHTML = `<svg viewBox="0 0 24 24">${body}</svg>`;
    return sp;
  }

  function makeIconEl(key) {
    return makeIconByName(MAP[key]);
  }

  window.mkIcon = function (name) {
    const body = ICONS[name];
    if (!body) return '';
    return `<span class="mk-ico" aria-hidden="true"><svg viewBox="0 0 24 24">${body}</svg></span>`;
  };

  function hydrateDeclarative(root) {
    if (!root || root.nodeType !== 1) return;
    const targets = [];
    if (root.hasAttribute && root.hasAttribute('data-ico')) targets.push(root);
    if (root.querySelectorAll) {
      root.querySelectorAll('[data-ico]').forEach(el => targets.push(el));
    }
    for (let i = 0; i < targets.length; i++) {
      const el = targets[i];
      if (el.dataset.icoDone) continue;
      const body = ICONS[el.getAttribute('data-ico')];
      if (!body) continue;
      el.classList.add('mk-ico');
      el.setAttribute('aria-hidden', 'true');
      el.innerHTML = `<svg viewBox="0 0 24 24">${body}</svg>`;
      el.dataset.icoDone = '1';
    }
  }

  function processTextNode(tn) {
    const val = tn.nodeValue;
    if (!val || !RE.test(val)) return;
    RE.lastIndex = 0;
    const frag = document.createDocumentFragment();
    let last = 0, m;
    while ((m = RE.exec(val)) !== null) {
      if (m.index > last) frag.appendChild(document.createTextNode(val.slice(last, m.index)));
      const el = makeIconEl(m[1]);
      if (el) frag.appendChild(el);
      else frag.appendChild(document.createTextNode(m[0]));
      last = RE.lastIndex;
      // Swallow single trailing space right after icon since .mk-ico already has subtle margin
      if (val[last] === ' ') last++;
    }
    if (last < val.length) frag.appendChild(document.createTextNode(val.slice(last)));
    if (tn.parentNode) tn.parentNode.replaceChild(frag, tn);
  }

  function walk(root) {
    if (!root) return;
    if (root.nodeType === 3) {
      const p = root.parentElement;
      if (p && !SKIP_TAGS.has(p.tagName) && !p.closest('.mk-ico')) processTextNode(root);
      return;
    }
    if (root.nodeType !== 1) return;
    if (SKIP_TAGS.has(root.tagName) || root.classList.contains('mk-ico')) return;
    hydrateDeclarative(root);
    // Collect text nodes first so replacement does not mutate live walker
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(n) {
        const p = n.parentElement;
        if (!p || SKIP_TAGS.has(p.tagName) || p.closest('.mk-ico')) return NodeFilter.FILTER_REJECT;
        RE.lastIndex = 0;
        return RE.test(n.nodeValue || '') ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
      }
    });
    const list = [];
    let cur;
    while ((cur = w.nextNode())) list.push(cur);
    for (let i = 0; i < list.length; i++) processTextNode(list[i]);
  }

  let _queued = new Set();
  let _raf = null;
  function schedule(node) {
    _queued.add(node);
    if (_raf) return;
    _raf = requestAnimationFrame(() => {
      _raf = null;
      const items = Array.from(_queued);
      _queued.clear();
      for (const nd of items) {
        if (nd && nd.isConnected) walk(nd);
      }
    });
  }

  function initSmoothNav() {
    const prefetched = new Set();
    let bar = document.getElementById('mkNavProgress');
    if (!bar) {
      bar = document.createElement('div');
      bar.id = 'mkNavProgress';
      document.body.appendChild(bar);
    }
    const navLinks = document.querySelectorAll('.mk-nav a, a[href^="/"]');
    navLinks.forEach(a => {
      const href = a.getAttribute('href');
      if (!href || !href.startsWith('/') || href.startsWith('/api/') || a.target === '_blank') return;
      const warm = () => {
        if (prefetched.has(href) || href === location.pathname) return;
        prefetched.add(href);
        const lk = document.createElement('link');
        lk.rel = 'prefetch';
        lk.href = href;
        document.head.appendChild(lk);
      };
      a.addEventListener('mouseenter', warm, { passive: true });
      a.addEventListener('focus', warm, { passive: true });
      a.addEventListener('click', (e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
        if (href === location.pathname) return;
        // Optimistic active pill feedback + hairline progress bar for instant feel
        if (a.closest('.mk-nav')) {
          document.querySelectorAll('.mk-nav a').forEach(x => x.classList.toggle('active', x === a));
        }
        bar.classList.add('run');
      });
    });
  }

  function start() {
    injectStyle();
    initSmoothNav();
    walk(document.body);
    const mo = new MutationObserver(muts => {
      for (const m of muts) {
        if (m.type === 'characterData' && m.target) {
          schedule(m.target);
        } else if (m.addedNodes && m.addedNodes.length) {
          for (const nd of m.addedNodes) {
            if (nd.nodeType === 1 && nd.classList && nd.classList.contains('mk-ico')) continue;
            schedule(nd);
          }
        }
      }
    });
    mo.observe(document.body, { childList: true, subtree: true, characterData: true });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
