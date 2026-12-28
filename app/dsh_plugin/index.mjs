// DeepSeek Harness (dsh) native plugin: dsh-plugin-meshkit-relay v2.1.0
// Zero external dependencies (Node.js ESM builtins only).
// DeepSeek-optimized bidirectional bridge between DeepSeek Harness and MeshKit AI (http://127.0.0.1:8765):
//   1. Registers embedded runtime Skill (`meshkit-ai-operator`) via DSH official `ctx.skills` + `agent/created`
//      seam so EVERY direct DeepSeek Harness conversation immediately knows the verified 40 MeshKit tools,
//      few-shot JSON call recipes, and ANSYS CAE engineering iron rules.
//   2. Registers 4 core tools + dynamically syncs ALL MeshKit tools from /api/v1/tools natively in DSH.
//   3. Built-in DeepSeek Guardrail Layer:
//      - Tool Alias Resolver (auto-maps common hallucinated names like mech_set_material -> mech_set_body_materials)
//      - Parameter Synonym Normalizer & JSON-string unwrapper
//      - Auto Schema Hint on tool error so DeepSeek self-corrects on the very next round
//      - Smart Output Compaction (keeps stats + top records so 50KB arrays never flood DeepSeek context)
//      - Multi-turn autonomous tool loop (up to 8 rounds), anti-repeat-call guard, <think> cleanup
//      - Fixed playbook_markdown parsing + task-aware model preference (prefers stronger chat model when available)

import { appendFileSync, readFileSync, statSync, truncateSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'meshkit-relay'
export const VERSION = '2.3.0'

const __dirname = dirname(fileURLToPath(import.meta.url))
const SKILL_DIR = join(__dirname, 'skill')
const SKILL_PATH = join(SKILL_DIR, 'SKILL.md')

const DEFAULT_BASE_URL = 'http://127.0.0.1:8765'
const HEARTBEAT_MS = 5000
const POLL_MS = 1200
const STREAM_PROGRESS_THROTTLE_MS = 700
const PLAYBOOK_CACHE_TTL_MS = 5 * 60 * 1000
const MAX_TOOL_ROUNDS = 8
const LOG_PATH = join(homedir(), '.dsh', 'profiles', 'desktop', 'meshkit-relay.log')

const LONG_RUNNING_TOOL_RE =
  /(contacts|mesh|solve|fluent|report|screenshot|rename|auto_scan|modify|fix|generate|export|capture|refresh|extract|diagnose|suppress|edit_body|spatial_map|call_api)/i

const COMPLEX_TASK_RE =
  /(报错|错误|不收敛|诊断|修复|接触|网格|报告|截图|云图|红区|应力|分组|重命名|材料|简化|求解|fluent|优化|分析|开孔|删除|平移|修改|方位|结构|壁板|角件)/i

// DeepSeek common hallucinated / legacy tool name aliases -> exact MeshKit tool names
const TOOL_ALIASES = {
  mech_set_material: 'mech_set_body_materials',
  mech_assign_material: 'mech_set_body_materials',
  mech_change_material: 'mech_set_body_materials',
  mech_get_materials: 'mech_list_materials',
  mech_get_bodies: 'mech_list_bodies',
  mech_scan_groups: 'mech_auto_scan_groups',
  mech_rename_group: 'mech_apply_rename_group',
  mech_apply_mesh_config: 'mech_apply_mesh_settings',
  mech_mesh_status: 'mech_get_mesh_status',
  mech_mesh_errors: 'mech_analyze_mesh_errors',
  mech_create_contact: 'mech_modify_contacts',
  mech_delete_contact: 'mech_modify_contacts',
  mech_delete_contacts: 'mech_modify_contacts',
  mech_contacts_analyze: 'mech_analyze_contacts',
  solve_get_status: 'solve_monitor',
  solve_status: 'solve_monitor',
  solve_diagnose_errors: 'solve_locate_errors',
  solve_diagnose: 'solve_locate_errors',
  solve_errors: 'solve_locate_errors',
  solve_fix: 'solve_apply_fixes',
  report_capture_screenshot: 'report_export_images',
  report_screenshot: 'report_export_images',
  report_screenshots: 'report_export_images',
  report_word: 'report_generate_word',
  scdm_status: 'scdm_get_status',
  scdm_selection: 'scdm_get_selection',
  scdm_current_selection: 'scdm_get_selection',
  scdm_memory: 'scdm_get_memory',
  scdm_feedback: 'scdm_get_feedback',
  scdm_structure_map: 'scdm_spatial_map',
  scdm_get_structure: 'scdm_spatial_map',
  scdm_scan: 'scdm_spatial_map',
  scdm_list_parts: 'scdm_find_parts',
  scdm_get_parts: 'scdm_find_parts',
  scdm_locate_parts: 'scdm_find_parts',
  scdm_search_parts: 'scdm_find_parts',
  scdm_highlight: 'scdm_highlight_parts',
  scdm_focus_parts: 'scdm_highlight_parts',
  scdm_suppress: 'scdm_suppress_parts',
  scdm_toggle_suppress: 'scdm_suppress_parts',
  scdm_delete_parts: 'scdm_edit_body',
  scdm_cut_opening: 'scdm_edit_body',
  scdm_cut_hole: 'scdm_edit_body',
  scdm_move_parts: 'scdm_edit_body',
  scdm_undo: 'scdm_edit_body',
  scdm_redo: 'scdm_edit_body',
  scdm_restore: 'scdm_edit_body',
  scdm_cut_openings: 'scdm_modify_geometry',
  scdm_merge_walls: 'scdm_modify_geometry',
  scdm_merge_tanks: 'scdm_modify_geometry',
  scdm_diagnose: 'scdm_diagnose_geometry',
  open_3d_viewer: 'meshkit_open_3d_viewer',
  viewer3d: 'meshkit_open_3d_viewer',
  status: 'meshkit_status',
  playbook: 'meshkit_playbook',
  discover_api: 'meshkit_discover_api',
  find_api: 'meshkit_discover_api',
  search_api: 'meshkit_discover_api',
  list_apis: 'meshkit_discover_api',
  list_routes: 'meshkit_discover_api',
  call_api: 'meshkit_call_api',
  invoke_api: 'meshkit_call_api',
  http_api: 'meshkit_call_api',
}

// Keep live tool schemas in memory so error responses can always include exact parameter hints
const TOOL_SCHEMA_MAP = new Map()

function loadSkillMarkdown() {
  try {
    return readFileSync(SKILL_PATH, 'utf8')
  } catch {
    return [
      '# MeshKit AI 专家操作手册（DeepSeek 精准版）',
      '直接调用已注册的 MeshKit 原生工具操作 SpaceClaim / Mechanical / Fluent / 求解 / 报告，禁止让用户手动跑 curl。',
      '常用精确工具名：meshkit_status, mech_diagnose_connection, scdm_get_status, scdm_get_memory, scdm_get_feedback,',
      'mech_list_bodies, mech_auto_scan_groups, mech_apply_rename_group, mech_move_body_group, mech_list_materials, mech_set_body_materials,',
      'mech_analyze_contacts, mech_modify_contacts, mech_focus_entity, mech_refresh_geometry, mech_get_mesh_status, mech_apply_mesh_settings,',
      'mech_generate_mesh, mech_analyze_mesh_errors, mech_tank_fluid_quality, solve_list_instances, solve_monitor, solve_locate_errors,',
      'solve_focus_location, solve_apply_fixes, fluent_get_config, fluent_apply_step, fluent_get_metrics, report_collect_case_summary,',
      'report_extract_pure_steel_shell, report_export_images, report_extract_red_zones, report_list_schemes, report_generate_word,',
      'meshkit_open_3d_viewer, meshkit_3d_set_aside。',
    ].join('\n')
  }
}

// Ensure every tool return value is strictly lossless JSON for DSH validator (no -0, NaN, Infinity, undefined)
function sanitizeLosslessJson(val) {
  if (typeof val === 'number') {
    if (!Number.isFinite(val)) return null
    return Object.is(val, -0) ? 0 : val
  }
  if (val === null || typeof val !== 'object') return val
  if (Array.isArray(val)) return val.map((item) => sanitizeLosslessJson(item))
  const out = {}
  for (const [k, v] of Object.entries(val)) {
    if (v === undefined) continue
    out[k] = sanitizeLosslessJson(v)
  }
  return out
}

function logLine(msg) {
  try {
    try {
      const st = statSync(LOG_PATH)
      if (st.size > 96 * 1024) truncateSync(LOG_PATH, 0)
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

let loggedModelsOnce = false

async function pickProviderAndModel(llm, config = {}, preferStrong = false) {
  const preferredProvider = config.provider || 'deepseek-account'
  const explicitModel = config.model || ''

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
    return { provider: preferredProvider, model: explicitModel || 'deepseek-chat', providers }
  }

  for (const prov of orderedProviders) {
    if (typeof llm.listModels !== 'function') {
      return { provider: prov, model: explicitModel || 'deepseek-chat', providers: realProviders }
    }
    try {
      const models = await llm.listModels(prov)
      const ids = (Array.isArray(models) ? models : [])
        .map((m) => (typeof m === 'string' ? m : m?.id))
        .filter((id) => typeof id === 'string' && id.length > 0)
      if (!ids.length) continue
      if (!loggedModelsOnce) {
        loggedModelsOnce = true
        logLine(`discovered models on ${prov}: [${ids.join(', ')}]`)
      }
      if (explicitModel && ids.includes(explicitModel)) {
        return { provider: prov, model: explicitModel, providers: realProviders }
      }
      // For complex CAE tasks prefer stronger DeepSeek v4-pro/pro/v3/chat/reasoner if available; fallback seamlessly to flash
      const pickOrder = preferStrong
        ? [/deepseek-v4-pro/i, /deepseek-.*pro/i, /deepseek-v3/i, /deepseek-chat/i, /deepseek-reasoner/i, /deepseek-r1/i, /deepseek-flash/i, /deepseek/i]
        : [/deepseek-v4-pro/i, /deepseek-chat/i, /deepseek-v3/i, /deepseek-flash/i, /deepseek/i]
      for (const re of pickOrder) {
        const hit = ids.find((id) => re.test(id))
        if (hit) return { provider: prov, model: hit, providers: realProviders }
      }
      return { provider: prov, model: ids[0], providers: realProviders }
    } catch (e) {
      logLine(`listModels(${prov}) error: ${e}`)
    }
  }

  return { provider: orderedProviders[0], model: explicitModel || 'deepseek-flash', providers: realProviders }
}

let cachedCreateUserMessage = undefined
async function buildRoleMessage(role, text) {
  if (role === 'user') {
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
        return cachedCreateUserMessage({ content: [{ type: 'text', text }] })
      } catch {}
    }
  }
  return {
    role,
    content: [{ type: 'text', text }],
  }
}

// Resolve common DeepSeek tool-name drifts & normalize parameter synonyms before hitting MeshKit
function resolveAndNormalizeCall(rawTool, rawArgs) {
  const originalName = String(rawTool || '').trim()
  const lower = originalName.toLowerCase()
  const resolvedTool = TOOL_ALIASES[lower] || originalName

  let args = rawArgs
  if (typeof args === 'string') {
    try {
      args = JSON.parse(args)
    } catch {
      args = {}
    }
  }
  if (!args || typeof args !== 'object' || Array.isArray(args)) {
    args = {}
  } else {
    args = { ...args }
  }

  // Action inference for legacy aliases mapped to mech_modify_contacts / scdm_edit_body / scdm_modify_geometry
  if (lower === 'mech_create_contact' && !args.action) args.action = 'create'
  if ((lower === 'mech_delete_contact' || lower === 'mech_delete_contacts') && !args.action) args.action = 'delete'
  if (lower === 'scdm_delete_parts' && !args.action) args.action = 'delete'
  if ((lower === 'scdm_cut_opening' || lower === 'scdm_cut_hole') && !args.action) {
    args.action = args.diameter_mm ? 'cut_cylinder' : 'cut_box'
  }
  if (lower === 'scdm_move_parts' && !args.action) args.action = 'move'
  if ((lower === 'scdm_undo' || lower === 'scdm_restore') && !args.action) args.action = 'undo'
  if (lower === 'scdm_redo' && !args.action) args.action = 'redo'
  if (lower === 'scdm_cut_openings' && !args.action) args.action = 'cut_openings'
  if (lower === 'scdm_merge_walls' && !args.action) args.action = 'merge_walls'
  if (lower === 'scdm_merge_tanks' && !args.action) args.action = 'merge_tanks'

  // Parameter synonym normalization tailored for DeepSeek quirks
  if (resolvedTool === 'mech_set_body_materials') {
    if (!args.material && (args.mat || args.material_name)) {
      args.material = args.mat || args.material_name
      delete args.mat
      delete args.material_name
    }
    if (!args.bodies && (args.body_names || args.body || args.names)) {
      const v = args.body_names || args.body || args.names
      args.bodies = Array.isArray(v) ? v : [v]
      delete args.body_names
      delete args.body
      delete args.names
    }
  } else if (resolvedTool === 'mech_move_body_group') {
    if (!args.body && (args.body_name || args.name)) {
      args.body = args.body_name || args.name
      delete args.body_name
      delete args.name
    }
    if (!args.to && (args.group || args.target_group || args.category)) {
      args.to = args.group || args.target_group || args.category
      delete args.group
      delete args.target_group
      delete args.category
    }
  } else if (resolvedTool === 'mech_focus_entity') {
    if (!args.body_name && args.name) {
      args.body_name = args.name
      delete args.name
    }
  } else if (resolvedTool === 'mech_modify_contacts') {
    if (args.oid != null && !args.oids) {
      args.oids = [args.oid]
      delete args.oid
    }
  } else if (resolvedTool === 'meshkit_3d_set_aside') {
    if (!args.action) args.action = 'aside'
    if (typeof args.body_names === 'string') args.body_names = [args.body_names]
    if (typeof args.keywords === 'string') args.keywords = [args.keywords]
  } else if (resolvedTool === 'solve_apply_fixes') {
    if (args.fix && !args.fixes) {
      args.fixes = Array.isArray(args.fix) ? args.fix : [args.fix]
      delete args.fix
    }
  }

  return { tool: resolvedTool, args, aliasedFrom: resolvedTool !== originalName ? originalName : null }
}

// Compact oversized tool JSON responses so DeepSeek focuses on actionable facts instead of drowning in 50KB arrays
function compactToolResult(res, maxChars = 4800) {
  if (!res || typeof res !== 'object') return String(res ?? '')
  const clone = { ...res }
  delete clone.bin_gz_b64
  for (const listKey of ['bodies', 'parts', 'contacts', 'errors', 'items', 'size_groups', 'red_zones']) {
    if (Array.isArray(clone[listKey]) && clone[listKey].length > 35) {
      const total = clone[listKey].length
      clone[listKey] = clone[listKey].slice(0, 35)
      clone[`${listKey}_truncated_note`] = `仅展示前 35 / ${total} 条（其余已省略以节省上下文）`
    }
  }
  const s = JSON.stringify(clone, null, 2)
  return s.length > maxChars ? `${s.slice(0, maxChars)}\n…(已截断，总长 ${s.length} 字符)` : s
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
    // FIX v2.1: backend returns `playbook_markdown` (and now also `playbook` alias)
    const pb = r?.data?.playbook_markdown || r?.data?.playbook || ''
    if (pb) {
      playbookCache = { ts: now, text: pb.slice(0, 6200), count: r?.data?.tool_count || 0 }
      return playbookCache.text
    }
  } catch {}
  return loadSkillMarkdown().slice(0, 6000)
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
    '你是通过 DeepSeek Harness 原生插件（v2.1 · DeepSeek 调优版）直连 MeshKit AI 工程工作台的 ANSYS CAE/CFD 专家助手。',
    '核心行为规范：',
    '1. 结论先行、简洁可执行，使用专业中文，禁止输出冗余寒暄或编造未实测的数据；',
    '2. 许用应力必须动态计算（材料屈服强度 / 安全系数，例如 Q235/1.25=188 MPa，Q355/1.25=284 MPa），严禁写死 188；',
    '3. 多 Mechanical 窗口操作前先调 solve_list_instances，绝不向 is_solving=true 的求解窗口下发写操作；',
    '4. 集装箱简化中「角件」无论在哪都必须单独成组保留，优先抑制电气/管路/风机门锁/紧固件/胶垫/次级小支架。',
  ]

  if (allowToolCalling) {
    sysLines.push(
      '',
      '【本地软件直连调用协议（重要）】',
      '当用户要求查询实时 ANSYS 数据或执行任何软件操作时，直接输出如下格式的调用块（不要让用户手动跑 curl 或脚本）：',
      '<<<MESHKIT_CALL',
      '{"tool":"精确工具名","args":{}}',
      '>>>',
      '调用要点：',
      '1. 必须严格使用下方手册中的精确工具名与参数名；不知道 ID 时先调只读查询工具；',
      '2. 若工具返回 ok=false 与 expected_schema，请立刻按 schema 修正参数重试，不要原样重复调用；',
      '3. 纯概念问答无需调接口时直接回答，不要输出调用块。',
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

function tryParseJsonLoose(raw) {
  const cleaned = String(raw || '')
    .trim()
    .replace(/^```(?:json)?\s*/i, '')
    .replace(/\s*```$/, '')
    .replace(/,\s*([}\]])/g, '$1')
  try {
    return JSON.parse(cleaned)
  } catch {
    return null
  }
}

function parseMeshkitCalls(text) {
  const calls = []
  const src = String(text || '')
  // Primary: <<<MESHKIT_CALL ... >>> (also tolerates unclosed trailing block at end of output)
  const re = /<<<MESHKIT_CALL\s*([\s\S]*?)(?:>>>|$)/g
  let m
  while ((m = re.exec(src)) !== null) {
    const body = m[1].trim()
    if (!body) continue
    const parsed = tryParseJsonLoose(body)
    if (Array.isArray(parsed)) {
      for (const item of parsed) {
        if (item && typeof item.tool === 'string' && item.tool.trim()) {
          calls.push({ tool: item.tool.trim(), args: item.args && typeof item.args === 'object' ? item.args : {} })
        }
      }
    } else if (parsed && typeof parsed.tool === 'string' && parsed.tool.trim()) {
      calls.push({ tool: parsed.tool.trim(), args: parsed.args && typeof parsed.args === 'object' ? parsed.args : {} })
    } else {
      // Fallback: multiple JSON objects separated by newlines inside one block
      for (const line of body.split('\n')) {
        const obj = tryParseJsonLoose(line)
        if (obj && typeof obj.tool === 'string' && obj.tool.trim()) {
          calls.push({ tool: obj.tool.trim(), args: obj.args && typeof obj.args === 'object' ? obj.args : {} })
        }
      }
    }
  }
  return calls
}

function stripCallMarkers(text) {
  return String(text || '')
    .replace(/<think>[\s\S]*?<\/think>/gi, '')
    .replace(/<<<MESHKIT_CALL[\s\S]*?(?:>>>|$)/g, '')
    .trim()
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

async function runLlmStream(llm, provider, model, systemPrompt, messagesList, signal, onProgress) {
  const optionVariants = [
    {
      provider,
      model,
      system: systemPrompt,
      systemPrompt,
      messages: messagesList,
      signal,
    },
    {
      provider,
      model,
      messages: [{ role: 'system', content: [{ type: 'text', text: systemPrompt }] }, ...messagesList],
      signal,
    },
    {
      provider,
      model,
      messages: messagesList,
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

      const rawBest = (textAcc || snapshotText || '').trim()
      const finalAnswer = (rawBest || reasoningAcc || '').trim()
      logLine(
        `stream ok (variant=${i}, provider=${provider}, model=${model}, chunks=${chunkCount}, types=[${sampleTypes.join('|')}], textLen=${rawBest.length}, reasonLen=${reasoningAcc.length})`,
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

async function execMeshkitTool(baseUrl, rawToolName, rawArgs = {}, signal) {
  const { tool, args, aliasedFrom } = resolveAndNormalizeCall(rawToolName, rawArgs)
  if (aliasedFrom) {
    logLine(`alias resolved: ${aliasedFrom} -> ${tool}`)
  }
  const timeoutMs = LONG_RUNNING_TOOL_RE.test(tool) ? 240000 : 25000
  const r = await httpJson(`${baseUrl}/api/v1/tools/${encodeURIComponent(tool)}`, {
    method: 'POST',
    timeoutMs,
    body: args,
    signal,
  })
  const out = r.data && typeof r.data === 'object' ? { ...r.data } : { ok: r.ok, status: r.status, text: r.text || '' }
  if (aliasedFrom) out._resolved_tool = tool
  // Self-correction hint for DeepSeek: attach exact schema when a tool fails
  if (out.ok === false) {
    const schema = TOOL_SCHEMA_MAP.get(tool)
    if (schema && !out.expected_schema) {
      out.expected_schema = schema
      out.deepseek_hint = `请核对工具 ${tool} 的必填参数与字段名后修正重试；如缺少对象 ID，请先调用对应只读查询工具。`
    }
  }
  return sanitizeLosslessJson(out)
}

// Register embedded DeepSeek-optimized CAE skill via official DSH Cordis `ctx.skills` seam
function registerMeshkitSkill(ctx) {
  try {
    const skills = typeof ctx?.get === 'function' ? ctx.get('skills') : ctx?.skills
    if (!skills || typeof skills.register !== 'function') return () => {}
    const content = loadSkillMarkdown()
    return skills.register({
      name: 'meshkit-ai-operator',
      description:
        'MeshKit AI ANSYS CAE/CFD 专家操作手册（DeepSeek 精准版）：包含全部 40 个 SpaceClaim/Mechanical/Fluent/接触/网格/求解修复/报告工具的精确调用示例、动态许用应力公式、多窗口 PID 安全与集装箱角件独立分组铁律。操作任何 ANSYS/MeshKit 任务前务必加载。',
      content,
      source: 'bundled',
      resourceBase: {
        kind: 'directory',
        path: SKILL_DIR,
      },
    })
  } catch (e) {
    logLine(`registerMeshkitSkill skipped: ${e}`)
    return () => {}
  }
}

function armAgentScopedMeshkitSkill(ctx) {
  const registrations = new Map()
  let active = true
  const registerForAgent = (agent) => {
    if (!active || !agent || registrations.has(agent)) return
    const unreg = registerMeshkitSkill(agent.ctx)
    registrations.set(agent, unreg)
  }
  let stopCreated = () => {}
  let stopDisposed = () => {}
  if (typeof ctx?.on === 'function') {
    stopCreated = ctx.on('agent/created', ({ agent }) => registerForAgent(agent))
    stopDisposed = ctx.on('agent/disposed', ({ agent }) => registrations.delete(agent))
  }
  try {
    const agents = typeof ctx?.get === 'function' ? ctx.get('agents') : null
    if (agents && typeof agents.list === 'function') {
      for (const agent of agents.list()) registerForAgent(agent)
    }
  } catch {}
  return () => {
    if (!active) return
    active = false
    try { stopDisposed() } catch {}
    try { stopCreated() } catch {}
    for (const unreg of [...registrations.values()].reverse()) {
      try { unreg() } catch {}
    }
    registrations.clear()
  }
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
          '获取 MeshKit AI 全部 7 步 40 个工具的精确名称、必填参数与 Few-Shot 调用样例（SpaceClaim、材料/分组、接触、网格、求解排错、Fluent、报告）。不确定调哪个工具或参数名时先调此工具。',
        parameters: { type: 'object', properties: {} },
        output: {
          schema: { type: 'object', additionalProperties: true },
          render: (_args, value) => [
            { type: 'text', text: value?.playbook_markdown || value?.playbook || JSON.stringify(value, null, 2) },
          ],
        },
        timeoutMs: 10000,
        isConcurrencySafe: () => true,
        async execute() {
          const r = await httpJson(`${baseUrl}/api/ai/playbook`, { timeoutMs: 8000 })
          return sanitizeLosslessJson(r.data || { ok: r.ok, status: r.status })
        },
      },
      {
        name: 'meshkit_status',
        description:
          '读取本机 MeshKit AI 工作台实时在线状态（SpaceClaim、Mechanical、Fluent、求解监控与 AI 互通，端口 8765）。',
        parameters: { type: 'object', properties: {} },
        output: {
          schema: { type: 'object', additionalProperties: true },
          render: (_args, value) => [{ type: 'text', text: compactToolResult(value, 6000) }],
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
          '万能执行器（带别名自动纠偏与参数容错）：可执行任意 MeshKit AI 工具。优先直接调用已注册的精确原生工具名，或在不确定时通过本工具传入 tool 和 args。',
        parameters: {
          type: 'object',
          properties: {
            tool: {
              type: 'string',
              description:
                '精确 MeshKit 工具名（如 mech_list_bodies, mech_set_body_materials, mech_analyze_contacts, mech_modify_contacts, mech_generate_mesh, solve_list_instances, solve_locate_errors, solve_apply_fixes, report_generate_word, mech_diagnose_connection）',
            },
            args: {
              type: 'object',
              description: '目标工具的 JSON 参数对象（可省略或传 {}）',
              additionalProperties: true,
            },
          },
          required: ['tool'],
        },
        output: {
          schema: { type: 'object', additionalProperties: true },
          render: (_args, value) => [{ type: 'text', text: compactToolResult(value, 8000) }],
        },
        timeoutMs: 240000,
        isConcurrencySafe: () => false,
        async execute(args) {
          const toolName = String(args?.tool || args?.name || '').trim()
          if (!toolName) return { ok: false, error: 'Missing required parameter: tool' }
          // Tolerate DeepSeek putting tool parameters flat alongside `tool` instead of inside `args`
          let toolArgs = args?.args
          if (!toolArgs || typeof toolArgs !== 'object') {
            const rest = { ...args }
            delete rest.tool
            delete rest.name
            delete rest.args
            toolArgs = rest
          }
          return execMeshkitTool(baseUrl, toolName, toolArgs)
        },
      },
      {
        name: 'meshkit_ai_reply',
        description: '将分析结果直接回传显示在浏览器中 MeshKit AI 悬浮助手抽屉里。',
        parameters: {
          type: 'object',
          properties: {
            msg_id: { type: 'string', description: '可选：MeshKit 来信消息号（如 m_xxxxxxxx，留空自动匹配最近待回复）' },
            reply: { type: 'string', description: '回传给用户的中文回复正文' },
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
          return sanitizeLosslessJson(r.data || { ok: r.ok, status: r.status })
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
        if (!tname) continue
        const schema =
          spec.inputSchema && typeof spec.inputSchema === 'object'
            ? spec.inputSchema
            : { type: 'object', properties: {} }
        TOOL_SCHEMA_MAP.set(tname, schema)
        if (registered.has(tname)) continue

        const cat = spec.category ? `[${spec.category}] ` : ''
        const rw = spec.read_only ? '(只读) ' : '(写操作) '
        const reqList = Array.isArray(schema.required) && schema.required.length ? ` 必填:[${schema.required.join(',')}]` : ''
        const def = {
          name: tname,
          description: `${cat}${rw}${spec.description || tname}${reqList}`,
          parameters: schema,
          output: {
            schema: { type: 'object', additionalProperties: true },
            render: (_args, value) => [{ type: 'text', text: compactToolResult(value, 8000) }],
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
  const stopGlobalSkill = registerMeshkitSkill(ctx)
  const stopAgentSkills = armAgentScopedMeshkitSkill(ctx)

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
      model: config.model || 'deepseek-chat',
      providers: [],
    }

    const sendHeartbeat = async () => {
      if (disposed) return
      try {
        lastPicked = await pickProviderAndModel(llm, config, false)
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
        const userPreview = String(msg?.user_message || '')
        const isComplex = COMPLEX_TASK_RE.test(userPreview)
        const picked = await pickProviderAndModel(llm, config, isComplex)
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

        const messagesList = [await buildRoleMessage('user', promptText)]
        let finalAnswer = ''
        const executedLog = []
        let lastCallSig = ''

        for (let round = 0; round < MAX_TOOL_ROUNDS; round++) {
          const rawReply = await runLlmStream(
            llm,
            picked.provider,
            picked.model,
            systemPrompt,
            messagesList,
            ac.signal,
            (partial) => pushProgress(msgId, partial),
          )

          if (!allowTools) {
            finalAnswer = stripCallMarkers(rawReply) || rawReply
            break
          }

          const calls = parseMeshkitCalls(rawReply)
          if (!calls.length) {
            finalAnswer = stripCallMarkers(rawReply) || rawReply
            break
          }

          // Anti-repeat-call guard (prevents DeepSeek from looping on the exact same failed/identical call)
          const callSig = JSON.stringify(calls.slice(0, 6))
          if (callSig === lastCallSig) {
            messagesList.push(await buildRoleMessage('assistant', rawReply))
            messagesList.push(
              await buildRoleMessage(
                'user',
                '检测到你重复调用了完全相同的工具与参数，请勿重复调用；请直接根据前文已经返回的数据向用户汇报结果，或更换其他排查工具。',
              ),
            )
            continue
          }
          lastCallSig = callSig

          const toolResults = []
          for (const call of calls.slice(0, 6)) {
            const norm = resolveAndNormalizeCall(call.tool, call.args)
            pushProgress(msgId, `DeepSeek 正在自动执行 MeshKit 接口：${norm.tool}…`)
            logLine(
              `autonomous tool call [round ${round + 1}] ${norm.tool}(${JSON.stringify(norm.args).slice(0, 240)})`,
            )
            let res
            try {
              res = await execMeshkitTool(baseUrl, norm.tool, norm.args, ac.signal)
            } catch (te) {
              res = { ok: false, error: String(te?.message || te) }
            }
            const clipped = compactToolResult(res, 4600)
            executedLog.push({ tool: norm.tool, ok: Boolean(res?.ok) })
            toolResults.push(`### 工具 \`${norm.tool}\` 返回结果：\n\`\`\`json\n${clipped}\n\`\`\``)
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

          // True multi-turn conversation keeps DeepSeek grounded and avoids prompt drift
          messagesList.push(await buildRoleMessage('assistant', rawReply))
          messagesList.push(
            await buildRoleMessage(
              'user',
              [
                `--- 第 ${round + 1} 轮真实接口返回 ---`,
                ...toolResults,
                '请基于以上真实结果继续：若需下一步操作则输出 <<<MESHKIT_CALL ... >>>；若已完成或只需汇报，请直接用简洁清晰的中文给出结论与关键数值（勿编造未返回的数据）。',
              ].join('\n\n'),
            ),
          )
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

    logLine(`relay loop v${VERSION} started inside llm scope`)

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
    return () => {
      try { stopAgentSkills() } catch {}
      try { stopGlobalSkill() } catch {}
    }
  } else {
    registry.registerCoreStaticTools(ctx)
    registry.syncDynamicTools().catch(() => {})
    const stopLlm = startRelayOnLlm(ctx)
    return () => {
      if (typeof stopLlm === 'function') stopLlm()
      registry.disposeTools()
      try { stopAgentSkills() } catch {}
      try { stopGlobalSkill() } catch {}
    }
  }
}
