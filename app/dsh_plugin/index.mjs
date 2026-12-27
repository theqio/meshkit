// DeepSeek Harness (dsh) native plugin: dsh-plugin-meshkit-relay v2.0.0
// Zero external dependencies (Node.js ESM builtins only).
// Connects DeepSeek Harness's logged-in ctx.llm & ctx.tools services bidirectionally
// to MeshKit AI's local engineering workbench (http://127.0.0.1:8765):
//   1. Registers 4 instant core tools (meshkit_playbook, meshkit_status, meshkit_exec, meshkit_ai_reply)
//      AND dynamically syncs & registers ALL 38 MeshKit tools from /api/v1/tools natively in dsh.
//   2. Sends heartbeats so MeshKit shows "DeepSeek Harness · 插件直连 · 自动回传" and auto-syncs tools
//      even if MeshKit starts after DeepSeek Harness.
//   3. Polls pending messages addressed to deepseek_harness, claims them atomically, and injects the
//      live 7-step MeshKit API Playbook so DeepSeek knows every software operation immediately.
//   4. Supports an autonomous multi-round tool-calling loop inside the floating drawer so DeepSeek
//      can directly execute MeshKit APIs (SpaceClaim / Materials / Contacts / Mesh / Solve / Fluent / Report)
//      on user command and report verified real-time results.

import { appendFileSync, statSync, truncateSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

export const name = 'meshkit-relay'
export const VERSION = '2.0.1'

const DEFAULT_BASE_URL = 'http://127.0.0.1:8765'
const HEARTBEAT_MS = 5000
const POLL_MS = 1200
const STREAM_PROGRESS_THROTTLE_MS = 700
const PLAYBOOK_CACHE_TTL_MS = 5 * 60 * 1000
const MAX_TOOL_ROUNDS = 4
const LOG_PATH = join(homedir(), '.dsh', 'profiles', 'desktop', 'meshkit-relay.log')

const LONG_RUNNING_TOOL_RE = /(contacts|mesh|solve|fluent|report|screenshot|rename|auto_scan|modify|fix|generate|export|capture|refresh)/i

function logLine(msg) {
  try {
    try {
      const st = statSync(LOG_PATH)
      if (st.size > 64 * 1024) truncateSync(LOG_PATH, 0)
    } catch {}
    appendFileSync(LOG_PATH, `[${new Date().toISOString()}] ${msg}\n`, 'utf8')
  } catch {}
}

async function httpJson(url, opts = {}) {
  const ac = new AbortController()
  const timer = setTimeout(() => ac.abort(), opts.timeoutMs || 8000)
  try {
    const res = await fetch(url, {
      method: opts.method || 'GET',
      headers: opts.body ? { 'Content-Type': 'application/json' } : undefined,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      signal: opts.signal || ac.signal,
    })
    const txt = await res.text()
    try {
      return { ok: res.ok, status: res.status, data: JSON.parse(txt) }
    } catch {
      return { ok: res.ok, status: res.status, data: null, text: txt }
    }
  } finally {
    clearTimeout(timer)
  }
}

function isWrapperProvider(providerId) {
  const s = String(providerId || '').toLowerCase()
  return s.startsWith('modlens-') || s === 'deepseek-modlens'
}

async function pickProviderAndModel(llm, config = {}) {
  const preferredProvider = config.provider || 'deepseek-account'
  const preferredModel = config.model || 'deepseek-flash'

  let providers = []
  try {
    if (typeof llm.listProviders === 'function') {
      providers = (llm.listProviders() || [])
        .map((p) => (typeof p === 'string' ? p : p?.id))
        .filter((id) => typeof id === 'string' && id.length > 0)
    }
  } catch (e) {
    logLine(`listProviders error: ${e}`)
  }

  const realProviders = providers.filter((id) => !isWrapperProvider(id))
  const orderedProviders = []
  if (realProviders.includes(preferredProvider)) orderedProviders.push(preferredProvider)
  for (const p of ['deepseek-account', 'deepseek-official', 'deepseek']) {
    if (realProviders.includes(p) && !orderedProviders.includes(p)) orderedProviders.push(p)
  }
  for (const p of realProviders) {
    if (!orderedProviders.includes(p)) orderedProviders.push(p)
  }
  if (!orderedProviders.length) {
    return { provider: preferredProvider, model: preferredModel, providers }
  }

  for (const prov of orderedProviders) {
    if (typeof llm.listModels !== 'function') {
      return { provider: prov, model: preferredModel, providers: realProviders }
    }
    try {
      const models = await llm.listModels(prov)
      const ids = (Array.isArray(models) ? models : [])
        .map((m) => (typeof m === 'string' ? m : m?.id))
        .filter((id) => typeof id === 'string' && id.length > 0)
      if (!ids.length) continue
      if (ids.includes(preferredModel)) {
        return { provider: prov, model: preferredModel, providers: realProviders }
      }
      const chatLike =
        ids.find((id) => /deepseek-flash/i.test(id)) ||
        ids.find((id) => /deepseek-chat/i.test(id)) ||
        ids.find((id) => /deepseek/i.test(id)) ||
        ids[0]
      return { provider: prov, model: chatLike, providers: realProviders }
    } catch (e) {
      logLine(`listModels(${prov}) error: ${e}`)
    }
  }

  return { provider: orderedProviders[0], model: preferredModel, providers: realProviders }
}

let cachedCreateUserMessage = undefined
async function buildUserMessage(text) {
  if (cachedCreateUserMessage === undefined) {
    cachedCreateUserMessage = null
    try {
      const mod = await import('@deepseek-ai/dsh-llm')
      if (typeof mod?.createUserMessage === 'function') {
        cachedCreateUserMessage = mod.createUserMessage
      }
    } catch {}
  }
  if (typeof cachedCreateUserMessage === 'function') {
    try {
      return cachedCreateUserMessage({
        content: [{ type: 'text', text }],
      })
    } catch {}
  }
  return {
    role: 'user',
    content: [{ type: 'text', text }],
  }
}

// Playbook cache for floating-drawer prompt enrichment
let playbookCache = { ts: 0, text: '', count: 0 }

async function getCompactPlaybook(baseUrl) {
  const now = Date.now()
  if (playbookCache.text && now - playbookCache.ts < PLAYBOOK_CACHE_TTL_MS) {
    return playbookCache.text
  }
  try {
    const r = await httpJson(`${baseUrl}/api/ai/playbook`, { timeoutMs: 4000 })
    const pb = r?.data?.playbook || ''
    if (pb) {
      playbookCache = { ts: now, text: pb.slice(0, 4800), count: r?.data?.tool_count || 0 }
      return playbookCache.text
    }
  } catch {}
  return [
    'MeshKit AI 常用工具速查：',
    '- 全局/排查：meshkit_status, mech_diagnose_connection, meshkit_playbook',
    '- Step 1 SpaceClaim：scdm_get_status, scdm_get_feedback, scdm_save_step, scdm_toggle_suppress',
    '- Step 2 材料与重命名：mech_list_bodies, mech_list_materials, mech_add_material, mech_set_material, mech_auto_scan_groups, mech_apply_rename_group, mech_move_body_group, mech_refresh_geometry, mech_focus_entity',
    '- Step 3 接触：mech_analyze_contacts, mech_modify_contacts, mech_create_contact',
    '- Step 4 网格：mech_get_mesh_status, mech_analyze_mesh_errors, mech_apply_mesh_config, mech_generate_mesh, mech_tank_fluid_quality',
    '- Step 5 求解与自动修复：solve_list_instances, solve_get_status, solve_diagnose_errors, solve_apply_fixes',
    '- Step 6 Fluent：fluent_get_config, fluent_apply_step, fluent_run_all',
    '- Step 7 截图报告：report_list_schemes, report_capture_screenshot, report_export_images, report_generate_word',
  ].join('\n')
}

function isStructuredJsonWorkflow(msg) {
  const stepLabel = String(msg?.step_label || msg?.step || '')
  const userText = String(msg?.user_message || '')
  const combined = `${stepLabel}\n${userText.slice(0, 600)}`
  return /仅输出\s*JSON|只输出\s*JSON|严格.*JSON|纯\s*JSON|不要输出.*markdown|智能截云图|自动修复规划|报告正文生成|输出结构化\s*JSON/i.test(
    combined,
  )
}

function buildMessagesPayload(msg, playbookText, allowToolCalling) {
  const stepLabel = msg.step_label || msg.step || 'MeshKit'
  const userText = String(msg.user_message || '').trim()
  const ctxObj = msg.context && typeof msg.context === 'object' ? msg.context : {}
  const ctxJson = JSON.stringify(ctxObj, null, 2).slice(0, 4200)
  const hist = Array.isArray(msg.history) ? msg.history.slice(-6) : []

  const sysLines = [
    '你是通过 DeepSeek Harness 原生插件（v2.0）直接接入 MeshKit AI 工程工作台的 CAE/CFD 专家助手。',
    '请用清晰、简洁、可执行的专业中文回复用户问题；结合提供的实时工程上下文给出针对性结论与操作，不要输出多余寒暄。',
  ]

  if (allowToolCalling) {
    sysLines.push(
      '',
      '【重要：你可以直接调用 MeshKit AI 的全部本地软件接口来查询或操作 ANSYS SpaceClaim / Mechanical / Fluent / 求解器 / 报告！】',
      '当用户要求查询实时模型/接触/网格/求解信息，或要求执行任何软件操作（如查零件、加材料、改材料、重命名分组、分析/删除/补建接触、生成网格、诊断/修复求解错误、截云图、生成 Word 报告、排查 Mechanical 未连接）时：',
      '不要让用户手动去调 API，直接输出一个或多个如下格式的调用块，插件会自动替你执行并把真实 JSON 结果回传给你：',
      '<<<MESHKIT_CALL',
      '{"tool":"工具名","args":{}}',
      '>>>',
      '规则：',
      '1. 如果只需要先查询数据再决定操作，请先发只读工具调用块，拿到结果后再决定是否继续调用写操作工具；',
      '2. 输出 <<<MESHKIT_CALL ... >>> 块时，JSON 必须合法且严格使用下方工具清单中的精确工具名与参数名；',
      '3. 若只是普通概念问答或无需调接口，直接正常回答即可，不要输出调用块。',
      '',
      playbookText || '',
    )
  }

  const parts = [`【MeshKit AI · ${stepLabel}】`, `用户问题：\n${userText}`]
  if (hist.length) {
    const lines = hist
      .filter((h) => h && h.content)
      .map((h) => `${h.role === 'user' ? '用户' : 'AI'}：${String(h.content).slice(0, 400)}`)
    if (lines.length) parts.push(`最近对话：\n${lines.join('\n')}`)
  }
  if (ctxJson && ctxJson !== '{}') {
    parts.push(`当前页面实时工程上下文（JSON）：\n\`\`\`json\n${ctxJson}\n\`\`\``)
  }

  return {
    systemPrompt: sysLines.join('\n'),
    promptText: parts.join('\n\n'),
  }
}

function parseMeshkitCalls(text) {
  const calls = []
  const re = /<<<MESHKIT_CALL\s*([\s\S]*?)\s*>>>/g
  let m
  while ((m = re.exec(String(text || ''))) !== null) {
    const raw = m[1].trim().replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '')
    try {
      const obj = JSON.parse(raw)
      if (obj && typeof obj.tool === 'string' && obj.tool.trim()) {
        calls.push({
          tool: obj.tool.trim(),
          args: obj.args && typeof obj.args === 'object' ? obj.args : {},
        })
      }
    } catch (e) {
      logLine(`parseMeshkitCalls JSON error: ${e} raw=${raw.slice(0, 160)}`)
    }
  }
  return calls
}

function stripCallMarkers(text) {
  return String(text || '').replace(/<<<MESHKIT_CALL[\s\S]*?>>>/g, '').trim()
}

function extractTextFromBlocks(content) {
  if (typeof content === 'string') return content
  if (!Array.isArray(content)) return ''
  let out = ''
  for (const b of content) {
    if (!b) continue
    if (typeof b === 'string') out += b
    else if ((b.type === 'text' || b.type === 'output_text') && typeof b.text === 'string') {
      out += b.text
    }
  }
  return out
}

function extractChunkDelta(chunk) {
  if (!chunk) return { text: '', reasoning: '', fullText: '' }
  if (typeof chunk === 'string') return { text: chunk, reasoning: '', fullText: '' }

  const t = String(chunk.type || '').toLowerCase()

  if (t.includes('reason') || t.includes('think')) {
    const r =
      typeof chunk.delta === 'string'
        ? chunk.delta
        : typeof chunk.text === 'string'
          ? chunk.text
          : typeof chunk.delta?.text === 'string'
            ? chunk.delta.text
            : ''
    return { text: '', reasoning: r, fullText: '' }
  }

  if (
    t === 'text-delta' ||
    t === 'text_delta' ||
    t === 'content-delta' ||
    t === 'content_delta' ||
    t === 'output_text.delta' ||
    t === 'delta'
  ) {
    const d =
      typeof chunk.delta === 'string'
        ? chunk.delta
        : typeof chunk.text === 'string'
          ? chunk.text
          : typeof chunk.content === 'string'
            ? chunk.content
            : typeof chunk.delta?.text === 'string'
              ? chunk.delta.text
              : ''
    return { text: d, reasoning: '', fullText: '' }
  }

  if (t === 'content_block_delta') {
    const dt = String(chunk.delta?.type || '').toLowerCase()
    if (dt.includes('think') || dt.includes('reason')) {
      return { text: '', reasoning: String(chunk.delta?.thinking || chunk.delta?.text || ''), fullText: '' }
    }
    return { text: String(chunk.delta?.text || ''), reasoning: '', fullText: '' }
  }

  if (t === 'text' || t === 'text-part') {
    return { text: String(chunk.text ?? chunk.delta ?? ''), reasoning: '', fullText: '' }
  }

  if (t === 'message' || t === 'assistant' || t === 'response' || t === 'done' || t === 'finish' || t === 'complete') {
    const full =
      extractTextFromBlocks(chunk.message?.content) ||
      extractTextFromBlocks(chunk.content) ||
      (typeof chunk.text === 'string' ? chunk.text : '')
    return { text: '', reasoning: '', fullText: full }
  }

  if (Array.isArray(chunk.choices) && chunk.choices[0]) {
    const c0 = chunk.choices[0]
    const d = c0.delta?.content || ''
    const r = c0.delta?.reasoning_content || ''
    const full = c0.message?.content || ''
    return { text: String(d), reasoning: String(r), fullText: String(full) }
  }

  if (typeof chunk.delta === 'string') return { text: chunk.delta, reasoning: '', fullText: '' }
  if (typeof chunk.text === 'string' && !t.includes('tool')) return { text: chunk.text, reasoning: '', fullText: '' }

  return { text: '', reasoning: '', fullText: '' }
}

async function runLlmStream(llm, provider, model, systemPrompt, userMessage, signal, onProgress) {
  const optionVariants = [
    {
      provider,
      model,
      system: systemPrompt,
      systemPrompt,
      messages: [userMessage],
      signal,
    },
    {
      provider,
      model,
      messages: [
        { role: 'system', content: [{ type: 'text', text: systemPrompt }] },
        userMessage,
      ],
      signal,
    },
    {
      provider,
      model,
      messages: [userMessage],
      signal,
    },
  ]

  let lastErr = null
  for (let i = 0; i < optionVariants.length; i++) {
    try {
      const iter = llm.stream(optionVariants[i])
      let textAcc = ''
      let reasoningAcc = ''
      let snapshotText = ''
      let chunkCount = 0
      let sampleTypes = []
      let lastProgTs = 0

      for await (const chunk of iter) {
        chunkCount += 1
        if (chunkCount <= 8 && chunk && typeof chunk === 'object') {
          const k = chunk.type || Object.keys(chunk).slice(0, 3).join(',')
          if (!sampleTypes.includes(k)) sampleTypes.push(k)
        }
        if (chunk?.type === 'error') {
          throw new Error(chunk.error?.message || chunk.message || JSON.stringify(chunk).slice(0, 200))
        }
        const { text, reasoning, fullText } = extractChunkDelta(chunk)
        if (text) textAcc += text
        if (reasoning) reasoningAcc += reasoning
        if (fullText) snapshotText = fullText

        const now = Date.now()
        if (onProgress && now - lastProgTs >= STREAM_PROGRESS_THROTTLE_MS) {
          lastProgTs = now
          if (textAcc.trim()) {
            const clean = stripCallMarkers(textAcc)
            const preview = clean || 'DeepSeek 正在规划 MeshKit 接口调用…'
            onProgress(preview.length > 420 ? preview.slice(-420) : preview)
          } else if (reasoningAcc.trim()) {
            onProgress(`DeepSeek 正在深度思考…（已生成 ${reasoningAcc.length} 字推理）`)
          }
        }
      }

      const finalAnswer = (textAcc || snapshotText || reasoningAcc || '').trim()
      logLine(
        `stream ok (variant=${i}, provider=${provider}, model=${model}, chunks=${chunkCount}, types=[${sampleTypes.join('|')}], len=${finalAnswer.length})`,
      )
      if (!finalAnswer) {
        throw new Error(`模型返回空内容 (chunks=${chunkCount}, types=${sampleTypes.join('|')})`)
      }
      return finalAnswer
    } catch (err) {
      lastErr = err
      logLine(`stream variant ${i} error: ${err?.stack || err}`)
      if (signal?.aborted) throw err
    }
  }
  throw lastErr || new Error('DeepSeek Harness llm.stream 调用失败')
}

async function execMeshkitTool(baseUrl, toolName, args = {}, signal) {
  const timeoutMs = LONG_RUNNING_TOOL_RE.test(toolName) ? 240000 : 25000
  const r = await httpJson(`${baseUrl}/api/v1/tools/${encodeURIComponent(toolName)}`, {
    method: 'POST',
    timeoutMs,
    body: args && typeof args === 'object' ? args : {},
    signal,
  })
  return r.data || { ok: r.ok, status: r.status, text: r.text || '' }
}

function createToolRegistry(baseUrl) {
  const registered = new Set()
  const disposers = []
  let toolsScope = null
  let dynamicSynced = false
  let syncing = false
  let disposed = false

  function safeRegister(scope, toolDef) {
    if (disposed || !scope?.tools || typeof scope.tools.register !== 'function') return false
    if (!toolDef?.name || registered.has(toolDef.name)) return false
    try {
      const ret = scope.tools.register(toolDef)
      if (typeof ret === 'function') disposers.push(ret)
      else if (ret && typeof ret.dispose === 'function') disposers.push(() => ret.dispose())
      registered.add(toolDef.name)
      return true
    } catch (e) {
      logLine(`tool ${toolDef.name} skipped: ${e}`)
      return false
    }
  }

  function disposeTools() {
    disposed = true
    while (disposers.length) {
      const fn = disposers.pop()
      try {
        fn()
      } catch {}
    }
    registered.clear()
    toolsScope = null
    dynamicSynced = false
    logLine('all meshkit tools disposed')
  }

  function registerCoreStaticTools(scope) {
    toolsScope = scope
    const coreTools = [
      {
        name: 'meshkit_playbook',
        description:
          'Get the complete MeshKit AI 7-step software operation playbook & all 38 tool names/parameters (SpaceClaim, Materials, Rename/Group, Contacts, Mesh, Solve/Auto-Fix, Fluent, Report). Call this first if you are unsure which MeshKit tool to invoke.',
        parameters: { type: 'object', properties: {} },
        output: {
          schema: { type: 'object', additionalProperties: true },
          render: (_args, value) => [{ type: 'text', text: value?.playbook || JSON.stringify(value, null, 2) }],
        },
        timeoutMs: 10000,
        isConcurrencySafe: () => true,
        async execute() {
          const r = await httpJson(`${baseUrl}/api/ai/playbook`, { timeoutMs: 8000 })
          return r.data || { ok: r.ok, status: r.status }
        },
      },
      {
        name: 'meshkit_status',
        description:
          'Read live status from local MeshKit AI workbench (SpaceClaim, Mechanical, Fluent, Solve monitor & AI relay at http://127.0.0.1:8765).',
        parameters: { type: 'object', properties: {} },
        output: {
          schema: { type: 'object', additionalProperties: true },
          render: (_args, value) => [{ type: 'text', text: JSON.stringify(value, null, 2) }],
        },
        timeoutMs: 15000,
        isConcurrencySafe: () => true,
        async execute() {
          return execMeshkitTool(baseUrl, 'meshkit_status', {})
        },
      },
      {
        name: 'meshkit_exec',
        description:
          'Universal executor for ANY of the 38 MeshKit AI tools (Step 1 SpaceClaim, Step 2 Materials/Rename/Group, Step 3 Contacts, Step 4 Mesh, Step 5 Solve/Auto-Fix, Step 6 Fluent, Step 7 Screenshots/Word Report, Mechanical diagnostics). Pass exact tool name and args object.',
        parameters: {
          type: 'object',
          properties: {
            tool: {
              type: 'string',
              description:
                'Exact MeshKit tool name (e.g. mech_list_bodies, mech_analyze_contacts, mech_create_contact, mech_generate_mesh, solve_diagnose_errors, solve_apply_fixes, report_generate_word, mech_diagnose_connection). Call meshkit_playbook to list all 38 tools.',
            },
            args: {
              type: 'object',
              description: 'Arguments object for the target MeshKit tool',
              additionalProperties: true,
            },
          },
          required: ['tool'],
        },
        output: {
          schema: { type: 'object', additionalProperties: true },
          render: (_args, value) => [{ type: 'text', text: JSON.stringify(value, null, 2) }],
        },
        timeoutMs: 240000,
        isConcurrencySafe: () => false,
        async execute(args) {
          const toolName = String(args?.tool || '').trim()
          if (!toolName) return { ok: false, error: 'Missing required parameter: tool' }
          return execMeshkitTool(baseUrl, toolName, args?.args || {})
        },
      },
      {
        name: 'meshkit_ai_reply',
        description:
          'Send a reply back to the user in MeshKit AI floating assistant drawer for a specific msg_id (or the latest pending message).',
        parameters: {
          type: 'object',
          properties: {
            msg_id: { type: 'string', description: 'Optional MeshKit relay message id (e.g. m_xxxxxxxx)' },
            reply: { type: 'string', description: 'Reply text to show inside MeshKit AI floating drawer' },
          },
          required: ['reply'],
        },
        output: {
          schema: { type: 'object', additionalProperties: true },
          render: (_args, value) => [{ type: 'text', text: JSON.stringify(value, null, 2) }],
        },
        timeoutMs: 10000,
        isConcurrencySafe: () => true,
        async execute(args) {
          const r = await httpJson(`${baseUrl}/api/ai/relay/reply`, {
            method: 'POST',
            body: {
              msg_id: String(args?.msg_id || ''),
              reply: String(args?.reply || ''),
              agent: 'deepseek_harness',
            },
          })
          return r.data || { ok: r.ok, status: r.status }
        },
      },
    ]

    let added = 0
    for (const t of coreTools) {
      if (safeRegister(scope, t)) added += 1
    }
    logLine(`registered ${added} core static tools (total=${registered.size})`)
  }

  async function syncDynamicTools() {
    if (dynamicSynced || syncing || !toolsScope) return registered.size
    syncing = true
    try {
      const r = await httpJson(`${baseUrl}/api/v1/tools`, { timeoutMs: 4500 })
      const list = r?.data?.tools
      if (!Array.isArray(list) || !list.length) return registered.size

      let newlyAdded = 0
      for (const spec of list) {
        const tname = String(spec?.name || '').trim()
        if (!tname || registered.has(tname)) continue
        const schema =
          spec.inputSchema && typeof spec.inputSchema === 'object'
            ? spec.inputSchema
            : { type: 'object', properties: {} }
        const cat = spec.category ? `[${spec.category}] ` : ''
        const rw = spec.read_only ? '(只读) ' : '(操作) '
        const def = {
          name: tname,
          description: `${cat}${rw}${spec.description || tname}`,
          parameters: schema,
          output: {
            schema: { type: 'object', additionalProperties: true },
            render: (_args, value) => [{ type: 'text', text: JSON.stringify(value, null, 2) }],
          },
          timeoutMs: LONG_RUNNING_TOOL_RE.test(tname) ? 240000 : 25000,
          isConcurrencySafe: () => Boolean(spec.read_only),
          async execute(args) {
            return execMeshkitTool(baseUrl, tname, args || {})
          },
        }
        if (safeRegister(toolsScope, def)) newlyAdded += 1
      }
      dynamicSynced = true
      logLine(`dynamic sync completed: +${newlyAdded} native tools (total=${registered.size}/${list.length})`)
    } catch {
      // MeshKit server may still be starting; retry silently on next heartbeat
    } finally {
      syncing = false
    }
    return registered.size
  }

  return {
    registerCoreStaticTools,
    syncDynamicTools,
    disposeTools,
    getToolCount: () => registered.size,
  }
}

export function apply(ctx, config = {}) {
  const baseUrl = String(config.baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, '')
  logLine(`apply() loaded v${VERSION} -> ${baseUrl}`)

  const registry = createToolRegistry(baseUrl)

  const startRelayOnLlm = (scope) => {
    const llm = scope?.llm
    if (!llm || typeof llm.stream !== 'function') {
      logLine('llm service missing or has no stream()')
      return () => {}
    }

    let disposed = false
    const activeIds = new Set()
    const controllers = new Set()
    let lastPicked = {
      provider: config.provider || 'deepseek-account',
      model: config.model || 'deepseek-flash',
      providers: [],
    }

    const sendHeartbeat = async () => {
      if (disposed) return
      try {
        lastPicked = await pickProviderAndModel(llm, config)
        await registry.syncDynamicTools()
        await httpJson(`${baseUrl}/api/ai/relay/dsh_heartbeat`, {
          method: 'POST',
          timeoutMs: 3000,
          body: {
            version: VERSION,
            provider: lastPicked.provider,
            model: lastPicked.model,
            providers: lastPicked.providers,
            registered_tools: registry.getToolCount(),
            pid: process.pid,
          },
        })
      } catch {}
    }

    const pushProgress = (msgId, progress) => {
      if (disposed) return
      httpJson(`${baseUrl}/api/ai/relay/claim`, {
        method: 'POST',
        timeoutMs: 3000,
        body: {
          msg_id: msgId,
          agent: 'deepseek_harness',
          progress,
          progress_only: true,
        },
      }).catch(() => {})
    }

    const handleMessage = async (msg) => {
      const msgId = msg?.id
      if (!msgId || activeIds.has(msgId)) return
      activeIds.add(msgId)
      const ac = new AbortController()
      controllers.add(ac)

      try {
        const picked = await pickProviderAndModel(llm, config)
        lastPicked = picked
        const claimRes = await httpJson(`${baseUrl}/api/ai/relay/claim`, {
          method: 'POST',
          timeoutMs: 5000,
          body: {
            msg_id: msgId,
            agent: 'deepseek_harness',
            progress: `DeepSeek Harness v${VERSION} 已接单（${picked.model} · 已接入 ${registry.getToolCount()} 个工具），正在处理…`,
          },
        })
        if (!claimRes.ok || !claimRes.data?.ok) {
          return
        }

        const fullMsg = claimRes.data.message || msg
        const allowTools = !isStructuredJsonWorkflow(fullMsg)
        const playbookText = allowTools ? await getCompactPlaybook(baseUrl) : ''
        const { systemPrompt, promptText } = buildMessagesPayload(fullMsg, playbookText, allowTools)

        let rollingPrompt = promptText
        let finalAnswer = ''
        const executedLog = []

        for (let round = 0; round < MAX_TOOL_ROUNDS; round++) {
          const userMessage = await buildUserMessage(rollingPrompt)
          const rawReply = await runLlmStream(
            llm,
            picked.provider,
            picked.model,
            systemPrompt,
            userMessage,
            ac.signal,
            (partial) => pushProgress(msgId, partial),
          )

          if (!allowTools) {
            finalAnswer = rawReply
            break
          }

          const calls = parseMeshkitCalls(rawReply)
          if (!calls.length) {
            finalAnswer = stripCallMarkers(rawReply) || rawReply
            break
          }

          const toolResults = []
          for (const call of calls.slice(0, 6)) {
            pushProgress(msgId, `DeepSeek 正在自动执行 MeshKit 接口：${call.tool}…`)
            logLine(`autonomous tool call [round ${round + 1}] ${call.tool}(${JSON.stringify(call.args).slice(0, 240)})`)
            let res
            try {
              res = await execMeshkitTool(baseUrl, call.tool, call.args, ac.signal)
            } catch (te) {
              res = { ok: false, error: String(te?.message || te) }
            }
            const resStr = JSON.stringify(res, null, 2)
            const clipped = resStr.length > 5500 ? resStr.slice(0, 5500) + '\n…(已截断)' : resStr
            executedLog.push({ tool: call.tool, ok: Boolean(res?.ok) })
            toolResults.push(`### 工具 \`${call.tool}\` 返回结果：\n\`\`\`json\n${clipped}\n\`\`\``)
          }

          if (round === MAX_TOOL_ROUNDS - 1) {
            finalAnswer = [
              stripCallMarkers(rawReply),
              '已完成以下 MeshKit 接口调用：',
              ...toolResults,
            ]
              .filter(Boolean)
              .join('\n\n')
            break
          }

          rollingPrompt = [
            rollingPrompt,
            `\n\n--- 第 ${round + 1} 轮工具调用与真实返回 ---`,
            ...toolResults,
            '\n请根据以上真实接口返回继续完成用户指令：如果还需下一步操作，继续输出 <<<MESHKIT_CALL ... >>>；如果已完成，请直接用清晰简洁的中文向用户汇报执行结果与关键数据。',
          ].join('\n\n')
        }

        if (executedLog.length && finalAnswer) {
          const summaryTag = executedLog.map((x) => `${x.tool}(${x.ok ? '成功' : '失败'})`).join(' → ')
          if (!finalAnswer.includes(executedLog[0].tool)) {
            finalAnswer = `${finalAnswer}\n\n---\n已自动调用接口：${summaryTag}`
          }
        }

        await httpJson(`${baseUrl}/api/ai/relay/reply`, {
          method: 'POST',
          timeoutMs: 8000,
          body: {
            msg_id: msgId,
            agent: 'deepseek_harness',
            reply: finalAnswer,
          },
        })
      } catch (err) {
        logLine(`handleMessage(${msgId}) failed: ${err?.stack || err}`)
        if (!disposed) {
          await httpJson(`${baseUrl}/api/ai/relay/reply`, {
            method: 'POST',
            timeoutMs: 5000,
            body: {
              msg_id: msgId,
              agent: 'deepseek_harness',
              reply: `DeepSeek Harness 插件调用失败：${String(err?.message || err).slice(0, 300)}`,
            },
          }).catch(() => {})
        }
      } finally {
        controllers.delete(ac)
        activeIds.delete(msgId)
      }
    }

    let polling = false
    const pollInbox = async () => {
      if (disposed || polling) return
      polling = true
      try {
        const res = await httpJson(
          `${baseUrl}/api/ai/relay/inbox?agent=deepseek_harness&status=pending_relay`,
          { timeoutMs: 3500 },
        )
        const list = res?.data?.messages
        if (Array.isArray(list) && list.length > 0) {
          for (const msg of [...list].reverse()) {
            if (msg?.id && !activeIds.has(msg.id)) {
              handleMessage(msg)
            }
          }
        }
      } catch {
        // MeshKit server may be offline; retry silently
      } finally {
        polling = false
      }
    }

    sendHeartbeat()
    setTimeout(pollInbox, 500)

    const hbTimer = setInterval(sendHeartbeat, HEARTBEAT_MS)
    const pollTimer = setInterval(pollInbox, POLL_MS)
    if (typeof hbTimer.unref === 'function') hbTimer.unref()
    if (typeof pollTimer.unref === 'function') pollTimer.unref()

    logLine('relay loop v2.0 started inside llm scope')

    return () => {
      disposed = true
      clearInterval(hbTimer)
      clearInterval(pollTimer)
      for (const ac of controllers) {
        try {
          ac.abort()
        } catch {}
      }
      controllers.clear()
      logLine('relay loop disposed')
    }
  }

  if (typeof ctx.inject === 'function') {
    ctx.inject(['tools'], (scope) => {
      registry.registerCoreStaticTools(scope)
      registry.syncDynamicTools().catch(() => {})
      return () => registry.disposeTools()
    })
    ctx.inject(['llm'], (scope) => startRelayOnLlm(scope))
  } else {
    registry.registerCoreStaticTools(ctx)
    registry.syncDynamicTools().catch(() => {})
    const stopLlm = startRelayOnLlm(ctx)
    return () => {
      if (typeof stopLlm === 'function') stopLlm()
      registry.disposeTools()
    }
  }
}
