import { randomBytes } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, readdirSync, statSync, writeFileSync } from 'node:fs'
import { basename, extname, isAbsolute, join as pjoin2 } from 'node:path'
import { join } from 'node:path'
import { app, BrowserWindow, dialog, ipcMain, nativeImage, shell, type IpcMainInvokeEvent, type WebContents } from 'electron'
import { getConfig } from '../store'
import { getIdentity, ensureGatewayKey, freshAgentJwt, freshGatewayToken, freshMarketToken, freshOidcAccessToken, renewGatewayToken } from '../identity'
import {
  createSessionStore,
  parseModelIds,
  removeEphemeralSessions,
  resolveRunModel,
  type LocalSession,
  type SessionStore
} from './session'
import { createArchiveStore, normalizeArchiveKey, type ArchiveStore } from '../archive'
import { createTurnRegistry, type TurnClaim } from './turn-registry'
import {
  editAndResendLocalTurn,
  regenerateLocalTurn,
  startLocalTurn,
  type SessionActionDeps
} from './session-actions'
import {
  agentToExportSession,
  buildExportJson,
  buildExportMarkdown,
  localToExportSession,
  sanitizeExportFileName,
  type AgentHistoryMessage,
  type ExportSession
} from './export'
import { createPermissions, type PermissionGateway, type PermissionDecision, type PermissionRequest } from './permissions'
import {
  connectMcpServers,
  discoverMcpConfigs,
  readMcpConnectionFile,
  type McpConnection,
  type McpGatewayTarget,
  type McpServerConfig
} from './mcp'
import { createMarketClient, type MarketCapability, type MarketCapabilityType, type MarketClient, type MarketSecret, type MarketSecretStatus } from './market'
import { installCapability, uninstallCapability, shouldRefuseRemoteInstall, assertSafeCapabilityName, type InstallResult, type McpInstallMode } from './installer'
import { createMarketTool, createMarketToolInvoker } from './market-tools'
import { loadMarketToolsFile, saveMarketToolsFile, type MarketToolRecord } from './market-registry'
import { loadDisabled, setDisabled } from './mcp-prefs'
import {
  loadConnectorEnv,
  saveConnectorEnv,
  type ConnectorEnvSnapshot
} from './mcp-env'
import { buildUserProfileLine } from './user-profile'
import {
  addAlwaysAllowed,
  clearAlwaysAllowed,
  listAlwaysAllowed,
  loadAlwaysAllowed,
  removeAlwaysAllowed
} from './permission-memory'
import { createRegistry, type Registry } from './registry'
import {
  createSearchToolsTool,
  isRemoteTool,
  normalizeToolSearchMode,
  progressiveHint,
  shouldUseProgressive,
  type ToolSearchEntry
} from './tool-search'
import { createRagSearcher } from './rag'
import { createTaskTool, listTeamMembers, readMemberPrompt } from './subagent'
import { codingTools } from './coding-tools'
import { lspTool, lspDiagnostics, shutdownAllLsp } from './lsp'
import { builtinTools, kbSearchTool } from './tools'
import { importAttachments, parseAttachImportPayload } from './attachment-import'
import { uploadAttachmentsToAgent } from './attachment-upload'
import { ALLOWED_EXTS, MAX_ATTACHMENT_BYTES, sanitizeAttachmentName } from './attachments'
import { resolveWithin } from './pathsafe'
import {
  deleteAgentArtifact,
  deleteLocalArtifact,
  listAgentArtifacts,
  listLocalArtifacts,
  readAgentArtifact,
  readLocalArtifact,
  saveAgentArtifact,
  saveLocalArtifact,
  type ArtifactContent,
  type ArtifactItem
} from './artifacts'
import { artifactSaveName } from './artifact-download'
import {
  consumePickedPaths,
  prunePickedPaths,
  resolvePickedPaths,
  storePickedPaths,
  type PickedPathsStore
} from './attachment-tokens'
import { buildSystemPrompt, runAgentTurn } from './loop'
import { createSkillLoader, mergeSkillLoaders, type SkillLoader } from './skills'
import type { AgentEvent, ChatMessage, ToolDefinition } from './types'

/**
 * agent 内核与 Electron IPC 的装配层：
 *   渲染层 invoke('localagent:*') → 主进程内核（session/permissions/mcp/loop/skills）。
 *   进程级单例在此模块内创建：session store、skills、permissions、registry、MCP 连接缓存。
 *   流式事件以 streamId 为键经 'localagent:event' 通道推送，风格与 upstream.ts 一致。
 */

/** 基础系统提示词：<workspace> 在 chat 时以会话工作区替换 */
const BASE_SYSTEM_PROMPT =
  '你是运行在员工本机的本地智能体，当前工作目录是 <workspace>。' +
  '你可以使用工具读取和写入工作区内的文件、执行终端命令、检索代码来完成任务。' +
  '执行命令前先评估影响，谨慎对待删除、覆盖、格式化等破坏性操作，拿不准时先向用户确认。' +
  '回答使用中文，简洁直接，引用文件时给出路径。'

/** 传给 loop 的上下文预算与轮数上限 */
const MAX_CONTEXT_CHARS = 96_000
const MAX_ROUNDS = 100

/** 写后诊断模式：off(默认) / advisory / block；经 LSP 取诊断（无 LSP 不触发） */
const POST_EDIT_DIAGNOSTICS_MODE = (process.env.AGENT_POST_EDIT_DIAGNOSTICS || 'off').trim().toLowerCase()

/** registry 工具名前缀：MCP 工具（mcp.ts mcpToolName）与市场远程工具（market-tools.ts）的公共约定 */
const MCP_TOOL_PREFIX = 'mcp__'
const MARKET_TOOL_PREFIX = 'market:'

// ---- 进程级单例（registerKernelIpc 内初始化，handler 只在注册后被调用） ----

let store: SessionStore
let skills: SkillLoader
let permissions: PermissionGateway
let archiveStore: ArchiveStore

/**
 * 会话轮次登记（同会话并发守卫 + streams/senders 账本）。
 * claim 是同步的，编排层（session-actions）保证它在任何破坏性写之前调用；
 * 窗口销毁时的业务清理（结算未决权限）通过回调注入。
 */
const turns = createTurnRegistry({
  onSenderDestroyed: (sessionId) => {
    permissions?.cancel(sessionId, true)
    pendingPermissionBySession.delete(sessionId)
  }
})

/** sessionId → 未决权限请求列表（已发给 UI、等待 respond 的请求） */
const pendingPermissionBySession = new Map<string, PermissionRequest[]>()

/**
 * 选文件令牌 → 用户真实选中的绝对路径（主进程内存态，渲染层不可见）。
 * 渲染层只能回传 token，无法自行指定源路径，从源头关闭「任意文件读取」原语。
 */
const pickedAttachmentPaths: PickedPathsStore = new Map()

/** 工具注册表进程内只构建一次：builtinTools 注册 + MCP 注册在 connect 内 */
let registry: Registry | null = null
/** MCP 连接缓存：首次 chat 时连接，后续复用 */
let mcpPromise: Promise<McpConnection[]> | null = null
const mcpHandles: McpConnection[] = []

/** 构建或复用注册表（内置工具 + kb_search）；首次构建时把上次会话安装的市场远程 tool 从清单读回注册 */
function ensureRegistry(): Registry {
  if (!registry) {
    const reg = createRegistry()
    for (const tool of builtinTools) reg.register(tool)
    // 本地编码底座工具: patch / git / repo_map / rename_symbol / code_diagnostics / lsp
    for (const tool of codingTools) reg.register(tool)
    reg.register(lspTool)
    // kb_search 依赖注入：RAG 直连实现带 gateway 受众平台 token（语义同 upstream 的 authFor('rag')），
    // 由 rag.ts 的可注入工厂构造，fetch/token/地址都可测；tools.ts 保持不碰 identity/upstream 的纯度
    reg.register(
      kbSearchTool(
        createRagSearcher({
          ragUrl: getConfig().ragUrl,
          getToken: () => freshGatewayToken()
        })
      )
    )
    // 渐进披露入口：tool_search 检索已注册远程工具并把命中项激活进当前会话（ctx.sessionId），
    // 写入会话 meta（会话内粘住）；loop 每轮重组工具列表，下一轮即可直接调用
    reg.register(
      createSearchToolsTool({
        listRemote: () => remoteToolEntries(reg),
        activate: (names, sessionId) => {
          const next = store.addActiveRemoteTools(sessionId, names)
          console.log(`[kernel] 工具搜索激活远程工具: ${names.join(', ')}（会话 ${sessionId} 共 ${next.length} 个）`)
          return next
        }
      })
    )
    // market 远程 tool 跨重启持久化：进程内注册随重启消失，按本地安装清单重建（已存在同名跳过）
    for (const rec of loadMarketToolsFile(gatewayDataDir())) {
      if (reg.get(MARKET_TOOL_PREFIX + rec.name)) continue
      reg.register(createMarketTool({ name: rec.name, description: rec.description }, invokeMarketRemoteTool))
    }
    registry = reg
  }
  return registry
}

/** registry 中的远程工具条目（渐进披露检索源；禁用/卸载的连接器不在其中，天然不计入） */
function remoteToolEntries(reg: Registry): ToolSearchEntry[] {
  return reg
    .list()
    .filter((t) => isRemoteTool(t.name))
    .map((t) => ({ name: t.name, description: t.description }))
}

/**
 * 连接器禁用/卸载后，把失效的远程工具从全部本地会话的激活集剔除，
 * 避免渐进模式把已不存在的工具名继续组装进请求（成本低，随之实现）。
 */
function pruneActivatedRemoteTools(isStale: (toolName: string) => boolean): void {
  let removed = 0
  for (const s of store.listSessions()) {
    const active = store.getActiveRemoteTools(s.id)
    const next = active.filter((name) => !isStale(name))
    if (next.length === active.length) continue
    store.setActiveRemoteTools(s.id, next)
    removed += active.length - next.length
  }
  if (removed > 0) console.log(`[kernel] 已从会话激活集剔除 ${removed} 个失效远程工具`)
}

/** 首次 chat 时连接 MCP 服务端（工具注册进 registry），后续复用同一 Promise */
function ensureMcp(reg: Registry): Promise<McpConnection[]> {
  if (!mcpPromise) {
    const dataDir = process.env.GATEWAY_DATA_DIR!
    // 用户禁用的连接器跳过（偏好缺省=启用；安装时无需写入，用户显式禁用才落盘）
    const disabled = loadDisabled(dataDir)
    mcpPromise = connectMcpServers({
      registry: reg,
      configs: discoverMcpConfigs(join(dataDir, 'localagent', 'mcps')),
      resolveGateway: resolveMarketGateway,
      resolveVars: resolveMcpVar,
      isDisabled: (name) => disabled.has(name),
      onStatus: (msg) => console.log(`[kernel] ${msg}`)
    })
      .then((handles) => {
        mcpHandles.push(...handles)
        return handles
      })
      .catch((err) => {
        console.warn(`[kernel] MCP 连接失败(忽略): ${err instanceof Error ? err.message : String(err)}`)
        return [] as McpConnection[]
      })
  }
  return mcpPromise
}

/**
 * 关闭某个连接器的连接句柄（卸载前调用）：从 mcpHandles 摘出该 server 的句柄并逐个关闭，
 * 再等一小段时间让 stdio 子进程退出、释放 cwd/文件句柄（否则 Windows 删除其目录会 EPERM）。
 * 与 invalidateMcpConnections 同序：连接在途时先等其结算，避免句柄在摘除后才注册回来。
 */
async function closeMcpHandlesFor(name: string): Promise<void> {
  await mcpPromise?.catch(() => {})
  const closing = mcpHandles.filter((h) => h.server === name)
  if (!closing.length) return
  for (let i = mcpHandles.length - 1; i >= 0; i -= 1) {
    if (mcpHandles[i].server === name) mcpHandles.splice(i, 1)
  }
  for (const h of closing) await h.close().catch(() => {})
  await new Promise((resolve) => setTimeout(resolve, 300))
}

/** 失效并重建 MCP 连接缓存：清 memoized Promise + 关闭旧句柄 + 摘除已注册的 MCP 工具。
 * 安装/卸载 mcp 能力后调用：进程级缓存不清，新装的 server 要到下次重启 chat 才会连上（Task3 评审结论），
 * 这里重置后，下一次 ensureMcp 会基于最新 mcp.json 重新连接并把工具重新注册进 registry。
 *
 * 串行化消除重连竞态：若有旧 connectMcpServers 仍在途（首次 chat 慢连、上次重连未结算），
 * 先 await 它结算完再清 memo/摘工具/关句柄——否则旧连接会在摘除后把工具注册回 registry
 * （残留工具指向已关闭客户端），且下次 ensureMcp 因重名跳过、新客户端永不生效。
 */
export async function invalidateMcpConnections(): Promise<void> {
  const pending = mcpPromise
  if (pending) {
    // 等 in-flight 结算：其注册先完整落地，随后的统一摘除才能把它清干净（memo 已折叠失败为 []，catch 纯兜底）
    await pending.catch(() => {})
  }
  mcpPromise = null
  // 先摘除现有全部 mcp__ 工具：连接重建后 connectMcpServers 会按最新 mcp.json 重新注册，
  // 若不摘，旧工具会留着指向已关闭客户端（且重连时因重名被跳过、永不刷新）。
  if (registry) {
    for (const tool of registry.list()) {
      if (tool.name.startsWith(MCP_TOOL_PREFIX)) registry.unregister(tool.name)
    }
  }
  // 结算后旧句柄已推进 mcpHandles（见 ensureMcp 的 .then），就地关闭
  const stale = mcpHandles.splice(0, mcpHandles.length)
  for (const h of stale) void h.close().catch(() => {})
}

// ---- 专家(插件)会话作用域: 自带 MCP overlay + 技能, 组合成独立 registry 视图 ----

/** 专家名 → 自带 MCP 的 overlay registry(仅含该专家的 mcp__ 工具)，懒连接并缓存 */
const expertMcp = new Map<string, Promise<Registry>>()
/** 专家名 → 其 MCP 连接句柄(退出/卸载时按专家关闭) */
const expertMcpHandles = new Map<string, McpConnection[]>()

/**
 * 连接专家自带 MCP：读 agents/<expert>/mcps/<server>/connection.json，注册进独立 overlay registry。
 * 缺失/损坏/连接失败一律降级为空 overlay(不影响基座工具)；进程内按专家缓存，避免每轮重连。
 */
async function ensureExpertMcp(expert: string): Promise<Registry> {
  const cached = expertMcp.get(expert)
  if (cached) return cached
  const pending = (async () => {
    const reg = createRegistry()
    const configs = discoverMcpConfigs(join(localPluginsDir(), expert, 'mcps'))
    if (!configs.length) return reg
    try {
      const handles = await connectMcpServers({
        registry: reg,
        configs,
        resolveVars: resolveMcpVar,
        onStatus: (msg) => console.log(`[kernel] expert:${expert} ${msg}`)
      })
      expertMcpHandles.set(expert, handles)
    } catch (err) {
      console.warn(`[kernel] 专家 ${expert} MCP 连接失败(忽略): ${err instanceof Error ? err.message : String(err)}`)
    }
    return reg
  })()
  expertMcp.set(expert, pending)
  return pending
}

/** 失效专家 MCP overlay(插件重装/卸载后调用)：等结算→清缓存→关闭该专家句柄 */
async function invalidateExpertMcp(expert: string): Promise<void> {
  const pending = expertMcp.get(expert)
  if (pending) await pending.catch(() => {})
  expertMcp.delete(expert)
  const handles = expertMcpHandles.get(expert) ?? []
  expertMcpHandles.delete(expert)
  for (const h of handles) void h.close().catch(() => {})
}

/** base + overlay 合并工具列表(overlay=专家优先，同名去重) */
function composedTools(base: Registry, overlay: Registry): ToolDefinition[] {
  const out = base.list()
  const names = new Set(out.map((t) => t.name))
  for (const t of overlay.list()) if (!names.has(t.name)) out.push(t)
  return out
}

/** 组合成独立 registry 视图：get/list 合并 base 与 overlay，写入委托 overlay(连接期注册) */
function composeRegistry(base: Registry, overlay: Registry): Registry {
  return {
    register: (tool) => overlay.register(tool),
    unregister: (name) => overlay.unregister(name),
    get: (name) => overlay.get(name) ?? base.get(name),
    list: () => composedTools(base, overlay),
    toOpenAiTools: () =>
      composedTools(base, overlay).map((t) => ({
        type: 'function',
        function: { name: t.name, description: t.description, parameters: t.parameters }
      }))
  }
}

/** 会话技能视图：全局技能 + 专家 plugins/<expert>/skills(专家覆盖同名)；无专家时等同全局 */
function skillsForSession(session: LocalSession): SkillLoader {
  const expert = session.persona?.name
  if (!expert) return skills
  return mergeSkillLoaders([skills, createSkillLoader(join(localPluginsDir(), expert, 'skills'))])
}

// ---- 市场能力 IPC 支持：client 现读配置/身份、远程 tool 适配、本地清单与人设 ----

function gatewayDataDir(): string {
  return process.env.GATEWAY_DATA_DIR!
}

/** 专家目录:localagent/agents/<专家名>/xxx(根 plugin.json + skills/ + agents/ + mcps/) */
function localPluginsDir(): string {
  return join(gatewayDataDir(), 'localagent', 'agents')
}

/** 全部市场相关通道的身份闸：无 OIDC token 直接给中文提示，不发请求 */
function requireSsoLogin(): void {
  if (!getIdentity()?.oidc?.accessToken) throw new Error('请先完成企业 SSO 登录')
}

/**
 * market-gateway 连接参数解析：把能力名映射到平台 MCP 网关的 Streamable HTTP 端点。
 * 地址/身份每次现读（设置可运行期修改、token 会刷新）；无 SSO 登录时抛中文错误，
 * 由 connectMcpServers 捕获后跳过该条目（不影响其它 MCP server）。
 * 仅用于旧 kind:'market-gateway' 条目（读取兼容），新安装的平台桥接走占位符解析。
 */
async function resolveMarketGateway(name: string): Promise<McpGatewayTarget> {
  // market 资源轨受众已统一为 gateway：用平台受众 token（交换失败→抛可读错误，由 connectMcpServers 跳过该条目）
  const token = await freshGatewayToken()
  const base = getConfig().marketUrl.replace(/\/$/, '')
  return {
    url: `${base}/api/mcp-gateway/relay/${encodeURIComponent(name)}/stream`,
    headers: { Authorization: `Bearer ${token}` }
  }
}

/**
 * MCP 配置占位符变量解析（仅注册这两个主进程变量，绝不读取 process.env，
 * 防 mcp.json 借 ${VAR} 占位符偷环境变量）：
 * - MARKET_URL：当前设置的市场地址（去尾斜杠）
 * - MARKET_TOKEN：当前身份的 gateway 受众平台 token（id_token 经 RFC 8693 换取；
 *   未登录/交换失败时抛可读错误，连接器会跳过该 server 并透出原因）
 * 未注册变量返回 undefined。
 */
async function resolveMcpVar(name: string): Promise<string | undefined> {
  if (name === 'MARKET_URL') return getConfig().marketUrl.replace(/\/$/, '')
  if (name === 'MARKET_TOKEN') return freshGatewayToken()
  return undefined
}

/** market 客户端：地址每次现读 getConfig（设置可运行期修改），token 每次按需交换/刷新 */
function createMarketClientForIpc(): MarketClient {
  return createMarketClient({
    marketUrl: getConfig().marketUrl,
    getToken: () => freshGatewayToken()
  })
}

/** 远程 tool 真实调用：同样每次现读地址与按需取 token，注册时只记住名字不固化配置 */
async function invokeMarketRemoteTool(name: string, params: unknown): Promise<unknown> {
  const invoke = createMarketToolInvoker({
    marketUrl: getConfig().marketUrl,
    getToken: () => freshGatewayToken()
  })
  return invoke(name, params)
}

/** 注册/覆盖 market:<name> 远程 tool 到单例 registry；已存在同名先摘再注册（register 重名会抛错） */
function registerMarketRemoteTool(cap: MarketToolRecord): void {
  const reg = ensureRegistry()
  const full = MARKET_TOOL_PREFIX + cap.name
  reg.unregister(full)
  reg.register(createMarketTool({ name: cap.name, description: cap.description }, invokeMarketRemoteTool))
}

/** 从 registry 摘除 market:<name>；registry 尚未构建或工具不在时返回 false */
function unregisterMarketRemoteTool(name: string): boolean {
  return registry ? registry.unregister(MARKET_TOOL_PREFIX + name) : false
}

/** 安装清单中追加/覆盖一个市场远程 tool（先移除同名旧记录，避免重复），随后原子落盘 */
function persistMarketTool(dataDir: string, rec: MarketToolRecord): void {
  const next = loadMarketToolsFile(dataDir).filter((r) => r.name !== rec.name)
  next.push(rec)
  saveMarketToolsFile(dataDir, next)
}

interface LocalPersonaInfo {
  name: string
  description?: string
}

/** MCP 连接状态(给「+」菜单用): 配置了哪些、哪些已连上、哪些只能走远端、是否启用 */
interface McpStatusItem {
  name: string
  transport: 'stdio' | 'sse' | 'remote'
  status: 'connected' | 'idle'
  /** 本次进程是否已发起过连接尝试(false=尚未触发，首次对话时自动连接) */
  attempted: boolean
  /** 用户偏好：false=已禁用（记住），下一轮 chat 起跳过连接与工具注册 */
  enabled: boolean
}

function listMcpStatus(): McpStatusItem[] {
  const mcpsDir = join(gatewayDataDir(), 'localagent', 'mcps')
  const servers: McpServerConfig[] = discoverMcpConfigs(mcpsDir)
  const connected = new Set(mcpHandles.map((h) => h.server))
  const disabled = loadDisabled(gatewayDataDir())
  return servers.map((s) => {
    // 平台网关 = kind:'market-gateway'，或占位符形态（url 含 ${MARKET_URL}）；
    // market-remote 标记兜底（原始 connection.json 的 kind）
    const raw = readMcpConnectionFile(mcpsDir, s.name)
    const platformBridge =
      s.kind === 'market-gateway' || raw?.kind === 'market-remote' ||
      (typeof s.url === 'string' && s.url.includes('${MARKET_URL}'))
    return {
      name: s.name,
      transport: platformBridge ? 'remote' : s.url ? 'sse' : 'stdio',
      status: connected.has(s.name) ? 'connected' : 'idle',
      attempted: mcpPromise !== null,
      enabled: !disabled.has(s.name)
    }
  })
}

/**
 * 「+」菜单逐项启用/禁用连接器：写偏好（只记禁用名单，缺省=启用）→ 失效连接缓存，
 * 下一轮 chat 的 ensureMcp 按最新偏好跳过/重连；合法名校验与 installer 同一套（防逃逸）。
 */
async function handleMcpSetEnabled(
  _event: IpcMainInvokeEvent,
  payload?: { name?: string; enabled?: boolean }
): Promise<{ ok: true; name: string; enabled: boolean }> {
  const name = typeof payload?.name === 'string' ? payload.name.trim() : ''
  if (!name) throw new Error('缺少连接器名称 name')
  assertSafeCapabilityName(name)
  if (typeof payload?.enabled !== 'boolean') throw new Error('缺少 enabled 参数（true/false）')
  setDisabled(gatewayDataDir(), name, !payload.enabled)
  await invalidateMcpConnections()
  // 禁用后该连接器的 mcp__<name>__ 工具不再注册：同步从各会话激活集剔除，避免残留失效工具名
  if (!payload.enabled) {
    pruneActivatedRemoteTools((toolName) => toolName.startsWith(`${MCP_TOOL_PREFIX}${name}__`))
  }
  return { ok: true, name, enabled: payload.enabled }
}

/** 连接器 env 名称参数校验（防路径/控制字符；与安装/偏好同一套） */
function requireConnectorName(payload?: { name?: string }): string {
  const name = typeof payload?.name === 'string' ? payload.name.trim() : ''
  if (!name) throw new Error('缺少连接器名称 name')
  assertSafeCapabilityName(name)
  return name
}

/** 「+」菜单：读本机连接器当前 env（autoVars 为内核托管变量，UI 只读） */
function handleMcpEnvGet(
  _event: IpcMainInvokeEvent,
  payload?: { name?: string }
): ConnectorEnvSnapshot {
  const name = requireConnectorName(payload)
  return loadConnectorEnv(gatewayDataDir(), name)
}

/** 「+」菜单：写回本机连接器 env（保留 auto 原值；空串删除；非法键拒绝）→ 连接缓存失效，下次 chat 生效 */
async function handleMcpEnvSet(
  _event: IpcMainInvokeEvent,
  payload?: { name?: string; env?: unknown }
): Promise<{ ok: true; name: string }> {
  const name = requireConnectorName(payload)
  const raw = payload?.env
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) {
    throw new Error('缺少 env 参数（键值对象）')
  }
  const edited: Record<string, string> = {}
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    edited[key] = value === null || value === undefined ? '' : String(value)
  }
  saveConnectorEnv(gatewayDataDir(), name, edited)
  await invalidateMcpConnections()
  return { ok: true, name }
}

/** 扫 localagent/plugins 下各专家插件列人设；根 plugin.json 存在则容错读 description，损坏/缺失不阻塞 */
function listLocalPersonas(): LocalPersonaInfo[] {
  const dir = localPluginsDir()
  if (!existsSync(dir)) return []
  const out: LocalPersonaInfo[] = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue
    const item: LocalPersonaInfo = { name: entry.name }
    const manifest = join(dir, entry.name, 'plugin.json')
    if (existsSync(manifest)) {
      try {
        const parsed: unknown = JSON.parse(readFileSync(manifest, 'utf8'))
        const desc =
          typeof parsed === 'object' && parsed !== null
            ? (parsed as Record<string, unknown>).description
            : undefined
        if (typeof desc === 'string' && desc.trim()) item.description = desc.trim()
      } catch {
        // plugin.json 损坏仅该条描述缺失，仍保留名字
      }
    }
    out.push(item)
  }
  return out.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))
}

/** 人设名会拼进文件路径，先做与能力名一致的防逃逸校验 */
function assertSafePersonaName(name: string): void {
  if (typeof name !== 'string' || name.length === 0 || name.length > 128 || name === '.' || name === '..') {
    throw new Error('非法人设名称')
  }
  if (/[\\/:*?"<>|\u0000-\u001f\u007f]/.test(name)) {
    throw new Error('非法人设名称（不能含路径分隔符、控制字符或 Windows 非法字符）')
  }
}

/** 去掉 markdown front-matter(开头 `---` 围栏到闭合 `---`),其余原样返回并 trim */
function stripFrontMatter(text: string): string {
  const lines = text.replace(/^\uFEFF/, '').split(/\r?\n/)
  if (lines[0]?.trim() !== '---') return text.trim()
  for (let i = 1; i < lines.length; i++) {
    if (lines[i].trim() === '---') return lines.slice(i + 1).join('\n').trim()
  }
  return text.trim()
}

/**
 * 读专家提示词（新建本地会话选用市场专家时用）:优先 agents/<name>.md 正文，
 * 兼容插件内首个 agents/*.md，再退 PROMPT.md；缺失给清晰中文错误。
 */
function readPersona(name: string): { name: string; prompt: string } {
  assertSafePersonaName(name)
  const dir = join(localPluginsDir(), name)
  let raw: string | null = null
  for (const file of [join(dir, 'agents', `${name}.md`), join(dir, 'PROMPT.md')]) {
    try {
      raw = readFileSync(file, 'utf8')
      break
    } catch {
      // 尝试下一个候选
    }
  }
  if (raw === null) {
    const agentsDir = join(dir, 'agents')
    if (existsSync(agentsDir)) {
      const first = readdirSync(agentsDir).find((f) => f.toLowerCase().endsWith('.md'))
      if (first) {
        try {
          raw = readFileSync(join(agentsDir, first), 'utf8')
        } catch {
          // 忽略，落到下方未安装错误
        }
      }
    }
  }
  if (raw === null) {
    throw new Error(`本地未安装专家「${name}」，请先在能力市场安装对应的 agent 能力`)
  }
  const prompt = stripFrontMatter(raw)
  if (!prompt) throw new Error(`专家「${name}」的提示词为空`)
  return { name, prompt }
}

function isMarketCapabilityType(v: unknown): v is MarketCapabilityType {
  return v === 'skill' || v === 'agent' || v === 'tool' || v === 'mcp'
}

/** 已安装清单条目：本地落盘（skill/agent/mcp）+ 注册表远程 tool */
interface InstalledCapabilityItem {
  type: MarketCapabilityType
  name: string
  version?: string
  description?: string
  /** mcp 条目当前模式：platform=平台桥接、local=本地安装；其它类型/无法判定时不带 */
  mode?: 'platform' | 'local'
}

/** 本地已安装能力清单：skill/agent 扫目录、mcp 扫 mcps/<name>/connection.json、tool 以本地安装清单为准 */
function handleMarketListInstalled(): InstalledCapabilityItem[] {
  const dataDir = gatewayDataDir()
  const items: InstalledCapabilityItem[] = []
  // skill：与 skills loader 同一目录，复用其解析（list 每次重扫，安装即生效）
  for (const s of skills.listSkills()) {
    items.push({ type: 'skill', name: s.name, description: s.description })
  }
  // agent：agents 目录（即人设）
  for (const p of listLocalPersonas()) {
    const item: InstalledCapabilityItem = { type: 'agent', name: p.name }
    if (p.description) item.description = p.description
    items.push(item)
  }
  // mcp：mcps/<name>/connection.json，source 形如 `capability: <name>@<version>`
  const mcpsDir = join(dataDir, 'localagent', 'mcps')
  if (existsSync(mcpsDir)) {
    for (const entry of readdirSync(mcpsDir, { withFileTypes: true })) {
      if (!entry.isDirectory()) continue
      const raw = readMcpConnectionFile(mcpsDir, entry.name)
      if (!raw) continue
      const item: InstalledCapabilityItem = { type: 'mcp', name: entry.name }
      const source = typeof raw.source === 'string' ? raw.source : ''
      const at = source.lastIndexOf('@')
      const version = at > 0 ? source.slice(at + 1).trim() : ''
      if (version) item.version = version
      const url = typeof raw.url === 'string' ? raw.url : ''
      if (raw.kind === 'market-gateway' || url.includes('${MARKET_URL}')) item.mode = 'platform'
      else if (typeof raw.command === 'string' || url) item.mode = 'local'
      items.push(item)
    }
  }
  // tool：以本地安装清单为准（重启后 registry 尚未构建也能列全），
  // 再并入 registry 里多出的 market: 工具（旧会话内存态 / 清单缺失的兜底），按名去重
  const seenTool = new Set<string>()
  for (const rec of loadMarketToolsFile(dataDir)) {
    const item: InstalledCapabilityItem = { type: 'tool', name: rec.name }
    if (rec.version) item.version = rec.version
    if (rec.description) item.description = rec.description
    items.push(item)
    seenTool.add(rec.name)
  }
  for (const t of registry?.list() ?? []) {
    if (!t.name.startsWith(MARKET_TOOL_PREFIX)) continue
    const name = t.name.slice(MARKET_TOOL_PREFIX.length)
    if (seenTool.has(name)) continue
    items.push({ type: 'tool', name, description: t.description })
  }
  return items
}

// ---- 市场能力 IPC handlers ----

function handleMarketListMy(): Promise<MarketCapability[]> {
  requireSsoLogin()
  return createMarketClientForIpc().listMy('added')
}

async function handleMarketIcon(
  _event: IpcMainInvokeEvent,
  payload?: { id?: string }
): Promise<string> {
  requireSsoLogin()
  const id = typeof payload?.id === 'string' ? payload.id.trim() : ''
  if (!id) return ''
  return createMarketClientForIpc().icon(id)
}

async function handleMarketSubscribe(
  _event: IpcMainInvokeEvent,
  payload?: { capabilityId?: string }
): Promise<{ ok: boolean; output: string }> {
  requireSsoLogin()
  const capabilityId = typeof payload?.capabilityId === 'string' ? payload.capabilityId.trim() : ''
  if (!capabilityId) throw new Error('缺少能力 id (capabilityId)')
  await createMarketClientForIpc().subscribe(capabilityId)
  return { ok: true, output: '已加入我的能力' }
}

async function handleMarketUnsubscribe(
  _event: IpcMainInvokeEvent,
  payload?: { capabilityId?: string }
): Promise<{ ok: boolean; output: string }> {
  requireSsoLogin()
  const capabilityId = typeof payload?.capabilityId === 'string' ? payload.capabilityId.trim() : ''
  if (!capabilityId) throw new Error('缺少能力 id (capabilityId)')
  await createMarketClientForIpc().unsubscribe(capabilityId)
  return { ok: true, output: '已从我的能力移除' }
}

async function handleMarketSecretsList(
  _event: IpcMainInvokeEvent,
  payload?: { scope?: string }
): Promise<MarketSecret[]> {
  requireSsoLogin()
  const scope = typeof payload?.scope === 'string' ? payload.scope.trim() : ''
  return createMarketClientForIpc().listSecrets(scope)
}

async function handleMarketSecretsStatus(
  _event: IpcMainInvokeEvent,
  payload?: { capabilityId?: string }
): Promise<MarketSecretStatus> {
  requireSsoLogin()
  const capabilityId = typeof payload?.capabilityId === 'string' ? payload.capabilityId.trim() : ''
  if (!capabilityId) throw new Error('缺少能力 id (capabilityId)')
  return createMarketClientForIpc().secretsStatus(capabilityId)
}

async function handleMarketSecretsUpsert(
  _event: IpcMainInvokeEvent,
  payload?: { secrets?: Record<string, unknown>; scope?: string }
): Promise<MarketSecret[]> {
  requireSsoLogin()
  const scope = typeof payload?.scope === 'string' ? payload.scope.trim() : ''
  if (!scope) throw new Error('缺少能力 id (scope)')
  const raw = payload?.secrets
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) throw new Error('secrets 需为对象')
  const secrets: Record<string, string> = {}
  for (const [k, v] of Object.entries(raw)) if (typeof v === 'string' && v.trim()) secrets[k] = v
  if (!Object.keys(secrets).length) throw new Error('请先填写至少一项凭据')
  return createMarketClientForIpc().upsertSecrets(secrets, scope)
}

async function handleMarketSecretsDelete(
  _event: IpcMainInvokeEvent,
  payload?: { id?: string }
): Promise<{ ok: boolean }> {
  requireSsoLogin()
  const id = typeof payload?.id === 'string' ? payload.id.trim() : ''
  if (!id) throw new Error('缺少凭据 id')
  await createMarketClientForIpc().deleteSecret(id)
  return { ok: true }
}

/**
 * 安装：确保 added（subscribe 幂等）→ 按 type 落地。
 *   skill/agent/mcp：下载能力包 → installer 解包落盘；mcp 成功后失效 MCP 缓存，下次 chat 连新 server。
 *   tool：不下载代码，注册 market:<name> 远程适配工具（云端 runtime 执行）并把记录写入本地安装清单，重启后恢复。
 *   mcp 的 payload.mode 指定安装模式（platform=平台桥接 / local=本地安装），未传保持自动判定。
 */
async function handleMarketInstall(
  _event: IpcMainInvokeEvent,
  payload?: { name?: string; version?: string; mode?: string; confirmed?: boolean }
): Promise<InstallResult> {
  requireSsoLogin()
  const name = typeof payload?.name === 'string' ? payload.name.trim() : ''
  if (!name) throw new Error('缺少能力名称 name')
  const version =
    typeof payload?.version === 'string' && payload.version.trim() ? payload.version.trim() : undefined
  const modeRaw = payload?.mode
  if (modeRaw !== undefined && modeRaw !== 'platform' && modeRaw !== 'local') {
    throw new Error(`不支持的安装模式: ${String(modeRaw)}`)
  }
  const mode = modeRaw as McpInstallMode | undefined
  const client = createMarketClientForIpc()
  // 安装对象限定在「我的能力」内（含我创建的）：先按名定位，拿到 id/type/description/当前版本。
  // 未订阅的新能力拿不到 id，无法 subscribe——引导先订阅再安装，符合订阅鉴权的权限模型。
  const mine = await client.listMy('all')
  const cap = mine.find((c) => c.name === name)
  if (!cap) throw new Error(`市场「我的能力」中未找到 ${name}，请先在市场加入后再安装`)
  // remote 云端能力订阅即用：技能/助手拒绝本地安装；MCP 仅平台桥接（mode 缺省同 local）
  const refusal = shouldRefuseRemoteInstall(cap, mode)
  if (refusal) return { ok: false, output: refusal }
  // 确保 added：后端对已加入幂等返回 200；其余失败忽略，交给下载/安装步骤暴露真实问题
  await client.subscribe(cap.id).catch(() => {})

  if (cap.type === 'tool') {
    const rec: MarketToolRecord = { name: cap.name, version: cap.version, description: cap.description }
    registerMarketRemoteTool(rec)
    persistMarketTool(gatewayDataDir(), rec)
    return { ok: true, output: `市场工具 ${cap.name} 已注册为远程工具 ${MARKET_TOOL_PREFIX}${cap.name}（云端执行，重启后自动恢复）` }
  }

  const artifact = await client.download(name, version)
  const res = await installCapability({
    dataDir: gatewayDataDir(),
    type: cap.type,
    name,
    version: version ?? cap.version,
    artifact,
    description: cap.description,
    mode: cap.type === 'mcp' ? mode : undefined,
    confirmed: payload?.confirmed === true
  })
  if (!res.ok) {
    // 本地执行命令需确认: 原样返回命令预览, 由渲染层确认后带 confirmed 重试(未写配置)
    if (res.consent) return res
    throw new Error(res.output)
  }
  if (cap.type === 'mcp') await invalidateMcpConnections()
  // 专家插件(重)安装后，失效其 MCP overlay，下一轮 chat 按新包重连
  if (cap.type === 'agent') await invalidateExpertMcp(name)
  return res
}

/** 卸载：tool 摘 registry 的 market: 工具；skill/agent/mcp 走 installer；mcp 卸载后失效 MCP 缓存 */
async function handleMarketUninstall(
  _event: IpcMainInvokeEvent,
  payload?: { type?: string; name?: string }
): Promise<InstallResult> {
  requireSsoLogin()
  const type = payload?.type
  if (!isMarketCapabilityType(type)) throw new Error(`不支持的能力类型: ${String(type)}`)
  const name = typeof payload?.name === 'string' ? payload.name.trim() : ''
  if (!name) throw new Error('缺少能力名称 name')
  if (type === 'tool') {
    const removed = unregisterMarketRemoteTool(name)
    // 无论 registry 是否已构建，都从本地安装清单移除，保证重启后不再恢复
    const list = loadMarketToolsFile(gatewayDataDir())
    const next = list.filter((r) => r.name !== name)
    const fromManifest = next.length !== list.length
    if (fromManifest) saveMarketToolsFile(gatewayDataDir(), next)
    // 同步从各会话激活集剔除该远程工具（渐进披露）
    pruneActivatedRemoteTools((toolName) => toolName === MARKET_TOOL_PREFIX + name)
    return {
      ok: true,
      output: removed || fromManifest ? `已卸载市场工具 ${name}` : `未发现已安装的市场工具 ${name}`
    }
  }
  if (type === 'mcp') {
    // 先断开该连接并等子进程退出（stdio cwd 指向包目录，占用会让删除报 EPERM）
    await closeMcpHandlesFor(name)
  }
  const res = await uninstallCapability({ dataDir: gatewayDataDir(), type, name })
  if (type === 'mcp' && !res.ok) {
    // 目录已关连接但卸载未完成（如配置不可写）：仍需失效连接缓存，避免残留指向已关闭客户端的句柄
    await invalidateMcpConnections()
  }
  if (!res.ok) throw new Error(res.output)
  if (type === 'mcp') {
    // 顺带清理禁用记录：重新安装按「安装默认启用」语义生效
    setDisabled(gatewayDataDir(), name, false)
    await invalidateMcpConnections()
    // 卸载后该连接器的工具不再注册：同步从各会话激活集剔除
    pruneActivatedRemoteTools((toolName) => toolName.startsWith(`${MCP_TOOL_PREFIX}${name}__`))
  }
  // 卸载专家：关闭其自带 MCP 连接
  if (type === 'agent') await invalidateExpertMcp(name)
  return res
}

// ---- IPC handlers ----

async function handleWorkspacePick(event: IpcMainInvokeEvent): Promise<{ canceled: boolean; path?: string }> {
  const win = BrowserWindow.fromWebContents(event.sender)
  const options = { properties: ['openDirectory', 'createDirectory'] as Array<'openDirectory' | 'createDirectory'> }
  const result = win ? await dialog.showOpenDialog(win, options) : await dialog.showOpenDialog(options)
  if (result.canceled || result.filePaths.length === 0) return { canceled: true }
  return { canceled: false, path: result.filePaths[0] }
}

/**
 * 选文件（多选）：主进程登记选中路径并只回传一次性 token，绝不把绝对路径交给渲染层。
 * 文件安全校验在 attach:import 内按 token 解析出的路径做。
 */
async function handleFilePick(event: IpcMainInvokeEvent): Promise<{ canceled: boolean; token?: string }> {
  const win = BrowserWindow.fromWebContents(event.sender)
  const options = { properties: ['openFile', 'multiSelections'] as Array<'openFile' | 'multiSelections'> }
  const result = win ? await dialog.showOpenDialog(win, options) : await dialog.showOpenDialog(options)
  if (result.canceled || result.filePaths.length === 0) return { canceled: true }
  prunePickedPaths(pickedAttachmentPaths)
  const token = randomBytes(16).toString('hex')
  storePickedPaths(pickedAttachmentPaths, token, result.filePaths)
  return { canceled: false, token }
}

/** 图片附件缩略图(96px data URL): 仅常见图片且 4MB 内, 失败返回 undefined */
const THUMB_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp'])
const THUMB_MAX_BYTES = 4 * 1024 * 1024

async function thumbForFile(filePath: string): Promise<string | undefined> {
  try {
    if (!THUMB_EXTS.has(extname(filePath).toLowerCase())) return undefined
    if (statSync(filePath).size > THUMB_MAX_BYTES) return undefined
    const img = await nativeImage.createThumbnailFromPath(filePath, { width: 96, height: 96 })
    return img.isEmpty() ? undefined : img.toDataURL()
  } catch {
    return undefined
  }
}

/**
 * 粘贴板图片落盘：把渲染层从剪贴板拿到的图片字节写成临时文件并发放令牌，
 * 后续走与"选择文件"完全相同的导入/上传流程(渲染层始终拿不到任意路径)。
 */async function handleFilePaste(
  _event: IpcMainInvokeEvent,
  payload?: { name?: string; bytes?: Uint8Array | ArrayBuffer }
): Promise<{ token: string; name: string }> {
  const raw = payload?.bytes
  if (!raw) throw new Error('剪贴板里没有图片内容')
  const buf = Buffer.from(raw instanceof ArrayBuffer ? new Uint8Array(raw) : raw)
  if (buf.byteLength === 0) throw new Error('剪贴板图片为空')
  if (buf.byteLength > MAX_ATTACHMENT_BYTES) throw new Error('图片超过 20MB 上限')

  const requested = sanitizeAttachmentName(String(payload?.name ?? 'pasted.png'))
  const ext = (requested.match(/\.[a-z0-9]+$/i) ?? [''])[0].toLowerCase()
  const name = ALLOWED_EXTS.has(ext) ? requested : `pasted-${Date.now()}.png`

  const dir = join(app.getPath('temp'), 'dashboard-paste')
  mkdirSync(dir, { recursive: true })
  const file = join(dir, `${Date.now()}-${name}`)
  writeFileSync(file, buf)

  prunePickedPaths(pickedAttachmentPaths)
  const token = randomBytes(16).toString('hex')
  storePickedPaths(pickedAttachmentPaths, token, [file])
  return { token, name }
}

/**
 * 把选中的文件复制进会话工作区 `.attachments/`。
 *
 * 安全边界：
 *   - 入参只认 `{ sessionId, token }`，渲染层传来的 paths 一律忽略；
 *   - 源路径由主进程令牌解析，渲染层无法凭空指定要复制的文件；
 *   - 工作区一律由主进程按 sessionId 读会话 meta 得到，绝不信任渲染层传来的路径；
 *   - 目标名经 attachmentTargetName 清洗与控制字符剥离，再用 resolveWithin 二次兜底，
 *     保证任何文件名都无法逃出 `<workspace>/.attachments/`；
 *   - 单个文件失败只记入 skipped，不中断整批。
 */
/** 图片附件压缩：长边>1536px 或体积>500KB 时用 nativeImage 缩放并转 JPEG（顺带清元数据）；否则不动 */
function compressAttachmentImage(absPath: string): { path: string } | null {
  const ext = extname(absPath).toLowerCase()
  if (!['.png', '.jpg', '.jpeg', '.webp', '.bmp'].includes(ext)) return null
  try {
    const size = statSync(absPath).size
    const img = nativeImage.createFromPath(absPath)
    if (img.isEmpty()) return null
    const { width, height } = img.getSize()
    const long = Math.max(width, height)
    if (long <= 1536 && size <= 500 * 1024) return null
    const scale = long > 1536 ? 1536 / long : 1
    const resized =
      scale < 1
        ? img.resize({
            width: Math.max(1, Math.round(width * scale)),
            height: Math.max(1, Math.round(height * scale)),
            quality: 'good'
          })
        : img
    const jpeg = resized.toJPEG(82)
    if (!jpeg || jpeg.length === 0) return null
    if (jpeg.length >= size && scale >= 1) return null
    const out = absPath.replace(/\.[^.]+$/, '') + '.jpg'
    writeFileSync(out, jpeg)
    return { path: out }
  } catch (err) {
    console.warn('[kernel] 附件压缩失败(保留原图):', (err as Error).message)
    return null
  }
}

async function handleAttachImport(
  _event: IpcMainInvokeEvent,
  payload?: unknown
): Promise<{ imported: { relPath: string; name: string; thumb?: string }[]; skipped: { path: string; reason: string }[] }> {
  const { sessionId, token } = parseAttachImportPayload(payload)
  const session = store.getSession(sessionId)
  if (!session) throw new Error('会话不存在')
  const workspace = session.workspace
  if (typeof workspace !== 'string' || !isAbsolute(workspace)) throw new Error('会话工作区无效')

  const paths = resolvePickedPaths(pickedAttachmentPaths, token)
  const attachmentsDir = join(workspace, '.attachments')
  const res = importAttachments(attachmentsDir, paths, Date.now(), compressAttachmentImage)
  // 图片附件带 96px 缩略图(data URL), 便于待发 chip 预览
  const imported = await Promise.all(
    res.imported.map(async (item) => ({
      ...item,
      thumb: await thumbForFile(join(attachmentsDir, item.relPath))
    }))
  )
  // 导入成功即消费令牌：同一个 token 不能二次导入
  consumePickedPaths(pickedAttachmentPaths, token)
  return { imported, skipped: res.skipped }
}

/**
 * 在线(agent)附件上传：把已授权路径 POST 到 agent `/api/workspace/upload`，
 * 落到「我的工作区」uploads/，返回的 relPath 由 agent 的 file 工具读取。
 */
async function handleAgentAttachUpload(
  _event: IpcMainInvokeEvent,
  payload?: unknown
): Promise<{ imported: { relPath: string; name: string; thumb?: string }[]; skipped: { path: string; reason: string }[] }> {
  const token = typeof (payload as { token?: unknown } | undefined)?.token === 'string'
    ? String((payload as { token?: string }).token).trim()
    : ''
  if (!token) throw new Error('缺少附件令牌，请重新选择文件')
  const identity = getIdentity()
  if (!identity?.agentJwt) throw new Error('请先完成企业 SSO 登录')

  const paths = resolvePickedPaths(pickedAttachmentPaths, token)
  const thumbs = new Map<string, string>()
  for (const p of paths) {
    const thumb = await thumbForFile(p)
    if (thumb) thumbs.set(basename(p), thumb)
  }
  const res = await uploadAttachmentsToAgent(paths, {
    baseUrl: getConfig().agentUrl,
    token: identity.agentJwt
  })
  consumePickedPaths(pickedAttachmentPaths, token)
  return {
    imported: res.imported.map((item) => ({ ...item, thumb: thumbs.get(item.name) })),
    skipped: res.skipped
  }
}

/** 产物面板: 本地会话工作区(离线)
 *
 * 在线产物在服务端(agent「我的工作区」), 只能预览不能在本机定位/打开;
 * 离线产物在本地工作区, 可定位/用系统程序打开。
 */
// ---- 工作空间清单(本地模式: 搜索/新建/最近使用) ----

interface WorkspaceItem {
  path: string
  name: string
  lastUsedAt: number
}

const WORKSPACE_KEEP = 50
const WORKSPACE_ROOT_NAME = 'AI 工作空间'

function workspacesFilePath(): string {
  return pjoin2(gatewayDataDir(), 'localagent', 'workspaces.json')
}

function loadWorkspaces(): WorkspaceItem[] {
  try {
    const raw = JSON.parse(readFileSync(workspacesFilePath(), 'utf8')) as unknown
    if (!Array.isArray(raw)) return []
    return (raw as Array<Record<string, unknown>>)
      .filter((it) => typeof it?.path === 'string' && it.path)
      .map((it) => ({
        path: String(it.path),
        name: typeof it.name === 'string' && it.name ? it.name : basename(String(it.path)),
        lastUsedAt: Number(it.lastUsedAt) || 0
      }))
      .sort((a, b) => b.lastUsedAt - a.lastUsedAt)
  } catch {
    return []
  }
}

function saveWorkspaces(items: WorkspaceItem[]): void {
  try {
    mkdirSync(pjoin2(gatewayDataDir(), 'localagent'), { recursive: true })
    writeFileSync(workspacesFilePath(), `${JSON.stringify(items.slice(0, WORKSPACE_KEEP), null, 2)}\n`, 'utf8')
  } catch (err) {
    console.warn('[kernel] 工作空间清单写入失败:', (err as Error).message)
  }
}

/** 记录一次使用(去重, 最近使用在前) */
function touchWorkspace(workspace: string): void {
  const trimmed = workspace.trim()
  if (!trimmed) return
  const key = process.platform === 'win32' ? trimmed.toLowerCase() : trimmed
  const items = loadWorkspaces().filter(
    (it) => (process.platform === 'win32' ? it.path.toLowerCase() : it.path) !== key
  )
  items.unshift({ path: trimmed, name: basename(trimmed) || trimmed, lastUsedAt: Date.now() })
  saveWorkspaces(items)
}

/** 在用户目录下新建工作空间: <home>/AI 工作空间/<名字> */
function createWorkspace(name: string): WorkspaceItem {
  const cleaned = String(name || '')
    .replace(/[\\/:*?"<>|\u0000-\u001f\u007f]/g, '')
    .replace(/\.\./g, '')
    .trim()
  const safe = cleaned.slice(0, 60) || `工作空间-${Date.now()}`
  const dir = pjoin2(app.getPath('home'), WORKSPACE_ROOT_NAME, safe)
  mkdirSync(dir, { recursive: true })
  touchWorkspace(dir)
  return { path: dir, name: basename(dir), lastUsedAt: Date.now() }
}

function localWorkspaceFor(sessionId: string): string {
  const session = store.getSession(sessionId)
  const workspace = session?.workspace
  if (typeof workspace !== 'string' || !isAbsolute(workspace)) throw new Error('会话工作区无效')
  return workspace
}

async function handleArtifactList(
  _event: IpcMainInvokeEvent,
  payload?: { mode?: string; sessionId?: string }
): Promise<ArtifactItem[]> {
  if (payload?.mode === 'local') {
    return listLocalArtifacts(localWorkspaceFor(String(payload?.sessionId ?? '')))
  }
  return listAgentArtifacts()
}

async function handleArtifactRead(
  _event: IpcMainInvokeEvent,
  payload?: { mode?: string; sessionId?: string; relPath?: string }
): Promise<ArtifactContent> {
  const relPath = String(payload?.relPath ?? '')
  if (!relPath) throw new Error('缺少文件路径')
  if (payload?.mode === 'local') {
    return readLocalArtifact(localWorkspaceFor(String(payload?.sessionId ?? '')), relPath)
  }
  return readAgentArtifact(relPath)
}

/** 在系统文件管理器中定位产物(仅离线) */
function handleArtifactReveal(
  _event: IpcMainInvokeEvent,
  payload?: { sessionId?: string; relPath?: string }
): void {
  const workspace = localWorkspaceFor(String(payload?.sessionId ?? ''))
  shell.showItemInFolder(resolveWithin(workspace, String(payload?.relPath ?? '')))
}

/** 用系统默认程序打开产物(仅离线) */
async function handleArtifactOpen(
  _event: IpcMainInvokeEvent,
  payload?: { sessionId?: string; relPath?: string }
): Promise<string> {
  const workspace = localWorkspaceFor(String(payload?.sessionId ?? ''))
  return shell.openPath(resolveWithin(workspace, String(payload?.relPath ?? '')))
}

/** 下载产物: 系统保存对话框 → 写文件; 取消返回 canceled */
async function handleArtifactDownload(
  event: IpcMainInvokeEvent,
  payload?: { mode?: string; sessionId?: string; relPath?: string }
): Promise<{ canceled: boolean; path?: string }> {
  const relPath = String(payload?.relPath ?? '')
  if (!relPath) throw new Error('缺少文件路径')
  if (payload?.mode === 'local') localWorkspaceFor(String(payload?.sessionId ?? ''))
  const win = BrowserWindow.fromWebContents(event.sender)
  const options = {
    defaultPath: join(app.getPath('downloads'), artifactSaveName(relPath))
  }
  const result = win ? await dialog.showSaveDialog(win, options) : await dialog.showSaveDialog(options)
  if (result.canceled || !result.filePath) return { canceled: true }
  try {
    if (payload?.mode === 'local') {
      await saveLocalArtifact(localWorkspaceFor(String(payload?.sessionId ?? '')), relPath, result.filePath)
    } else {
      await saveAgentArtifact(relPath, result.filePath)
    }
  } catch (err) {
    throw new Error(`下载失败: ${(err as Error).message}`)
  }
  return { canceled: false, path: result.filePath }
}

/** 删除产物(在线: 服务端「我的工作区」; 离线: 本地会话工作区) */
async function handleArtifactDelete(
  _event: IpcMainInvokeEvent,
  payload?: { mode?: string; sessionId?: string; relPath?: string }
): Promise<void> {
  const relPath = String(payload?.relPath ?? '')
  if (!relPath) throw new Error('缺少文件路径')
  if (payload?.mode === 'local') {
    await deleteLocalArtifact(localWorkspaceFor(String(payload?.sessionId ?? '')), relPath)
    return
  }
  await deleteAgentArtifact(relPath)
}

function handleSessionCreate(
  _event: IpcMainInvokeEvent,
  payload?: {
    model?: string
    workspace?: string
    title?: string
    systemPrompt?: string
    personaName?: string
    /** 临时会话(仅本地): 退出/启动时清理, UI 有「临时」徽标 */
    ephemeral?: boolean
  }
): unknown {
  const workspace = payload?.workspace
  if (typeof workspace !== 'string' || !isAbsolute(workspace)) {
    throw new Error('workspace 必须是绝对路径')
  }
  // 默认工作区可能尚未存在,创建会话时自动落目录
  try {
    mkdirSync(workspace, { recursive: true })
  } catch (err) {
    throw new Error(`创建工作目录失败: ${(err as Error).message}`)
  }
  touchWorkspace(workspace)
  const model =
    typeof payload?.model === 'string' && payload.model.trim() ? payload.model.trim() : getConfig().localModel
  // 可选专家：personaName 指向本地 plugins/<name>，读 agents/<name>.md 正文组装；不带则行为与旧版一致
  const personaName = typeof payload?.personaName === 'string' ? payload.personaName.trim() : ''
  const persona = personaName ? readPersona(personaName) : undefined
  return store.createSession({
    model,
    workspace,
    title: payload?.title,
    systemPrompt: payload?.systemPrompt,
    persona,
    ephemeral: payload?.ephemeral === true
  })
}

/** 网关模型清单缓存: 5 分钟内复用; 拉取失败不写缓存(下次重试) */
let modelListCache: { at: number; models: string[] } | null = null

/**
 * 拉取网关可用模型清单(供输入区「模型」下拉)。
 * 失败时回退为已知模型(含默认模型)并带 error 说明, 不阻断会话;
 * 凭据经 ensureGatewayKey 自愈(缺失时用 SSO 凭据重换)。
 */
async function handleModelsList(): Promise<{ models: string[]; defaultModel: string; error?: string }> {
  const cfg = getConfig()
  const defaultModel = String(cfg.localModel ?? '').trim()
  const now = Date.now()
  if (modelListCache && now - modelListCache.at < 5 * 60_000) {
    return { models: modelListCache.models, defaultModel }
  }
  try {
    const key = await ensureGatewayKey()
    const base = cfg.gatewayUrl.replace(/\/+$/, '')
    const res = await fetch(`${base}/v1/models`, { headers: { authorization: `Bearer ${key}` } })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const models = parseModelIds(await res.json())
    if (!models.length) throw new Error('网关未返回可用模型')
    modelListCache = { at: now, models }
    return { models, defaultModel }
  } catch (err) {
    const cached = modelListCache?.models ?? []
    const models = !defaultModel || cached.includes(defaultModel) ? cached : [defaultModel, ...cached]
    return { models, defaultModel, error: (err as Error).message }
  }
}

/**
 * 本地会话单轮流式执行（claim 已由编排层在破坏性写之前同步取得）：
 *   身份与 gateway key 准备 → 系统提示词 → loop 事件流；抛错时由编排层 release claim。
 */
async function executeLocalTurn(
  claim: TurnClaim,
  session: LocalSession,
  userMessage: string,
  options: { history: ChatMessage[]; skipPersistUserMessage?: boolean }
): Promise<{ streamId: string }> {
  const { sender, streamId, controller, onSenderDestroyed } = claim
  const identity = getIdentity()
  if (!identity) throw new Error('请先完成企业 SSO 登录')
  // key 缺失时用已存 SSO 凭据自动重试交换(自愈),仍失败才报错(编排层负责 release claim)
  const gatewayKey = await ensureGatewayKey()

  const base = ensureRegistry()
  // MCP 工具注册进 registry 后再开跑（首次 chat 时才真正连接）
  // 连接前先续期 SSO access_token(仅剩 <60s 才真刷新);令牌轮换则失效旧连接,
  // 避免平台桥接拿着过期 MARKET_TOKEN 收到 401「登录状态无效或已过期」;
  // 重连前强换 gateway 受众平台 token,确保新 session 拿到新 token(而非复用旧缓存)
  const tokenBefore = getIdentity()?.oidc?.accessToken ?? ''
  await freshOidcAccessToken()
  const tokenAfter = getIdentity()?.oidc?.accessToken ?? ''
  if (tokenBefore && tokenAfter && tokenBefore !== tokenAfter) {
    await invalidateMcpConnections()
    try {
      await renewGatewayToken()
    } catch (err) {
      console.warn('[kernel] gateway token 强换失败(重连时按需自愈):', (err as Error).message)
    }
  }
  await ensureMcp(base)

  // 会话级专家：独立 registry 视图 = 全局基座 + 专家自带 MCP(懒连接、按专家缓存)
  const expert = session.persona?.name
  const sessionSkills = skillsForSession(session)

  const emit = (e: AgentEvent): void => {
    if (!sender.isDestroyed()) {
      sender.send('localagent:event', { streamId, ...e })
    }
  }

  const expertReg = expert ? composeRegistry(base, await ensureExpertMcp(expert)) : base
  const runModel = resolveRunModel(session.model, getConfig().localModel)
  // 团队专家(TEAM.md)：注入 task 工具，模型可把子任务派给成员子代理(递归 runAgentTurn)
  let reg = expertReg
  const pluginDir = expert ? join(localPluginsDir(), expert) : ''
  if (expert && existsSync(join(pluginDir, 'TEAM.md'))) {
    const members = listTeamMembers(pluginDir, expert)
    if (members.length) {
      // 团队共享上下文（blackboard）：前序成员结果摘要注入后序成员，形成"工业级"接力
      const board: Array<{ member: string; output: string }> = []
      const clip = (s: string, n: number): string => (s.length > n ? s.slice(0, n) + '…' : s)
      const runTeamMember = async (member: string, task: string): Promise<{ ok: boolean; output: string }> => {
        const memberPrompt = readMemberPrompt(pluginDir, member)
        emit({ type: 'subagent_start', name: member })
        const MAX_ATTEMPTS = 2
        let lastError = ''
        for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt += 1) {
          if (attempt > 1) {
            emit({
              type: 'subagent_token',
              name: member,
              text: `\n[重试 ${attempt - 1}/${MAX_ATTEMPTS - 1}] 上一轮失败：${lastError}\n`
            })
          }
          const boardContext = board.length
            ? '\n\n## 团队共享上下文（前序成员结果摘要）\n' +
              board
                .slice(-4)
                .map((b) => `### ${b.member}\n${clip(b.output, 1500)}`)
                .join('\n\n')
            : ''
          let acc = ''
          let subError = ''
          const nestedEmit = (e: AgentEvent): void => {
            if (e.type === 'token') {
              acc += e.text
              emit({ type: 'subagent_token', name: member, text: e.text })
            } else if (e.type === 'tool_call') {
              emit({ type: 'subagent_tool_call', name: member, tool: e.name, args: e.args })
            } else if (e.type === 'tool_result') {
              emit({ type: 'subagent_tool_result', name: member, tool: e.name, output: e.output, ok: e.ok })
            } else if (e.type === 'error') {
              subError = e.message
            }
          }
          try {
            await runAgentTurn(
              {
                apiKey: gatewayKey,
                baseUrl: getConfig().gatewayUrl.replace(/\/+$/, ''),
                registry: expertReg,
                permissions,
                systemPrompt: memberPrompt + boardContext,
                maxRounds: 40,
                resolveSkill: (name) => sessionSkills.getSkillBody(name),
                persist: () => {}
              },
              {
                // 成员复用父会话 sessionId：权限请求经父 sender 派发，UI 才能弹确认
                sessionId: session.id,
                workspace: session.workspace,
                model: runModel,
                history: [],
                userMessage: task,
                emit: nestedEmit,
                signal: controller.signal
              }
            )
          } catch (err) {
            subError = err instanceof Error ? err.message : String(err)
          }
          if (!subError && acc.trim()) {
            board.push({ member, output: acc })
            emit({ type: 'subagent_end', name: member, output: acc })
            return { ok: true, output: acc }
          }
          lastError = subError || '(空输出)'
        }
        const out = `成员 ${member} 执行失败（已重试 ${MAX_ATTEMPTS - 1} 次）：${lastError}`
        emit({ type: 'subagent_end', name: member, output: out })
        return { ok: false, output: out }
      }
      const turnOverlay = createRegistry()
      turnOverlay.register(createTaskTool({ members, run: runTeamMember }))
      reg = composeRegistry(expertReg, turnOverlay)
    }
  }

  // 系统提示词拼装：persona.prompt 优先作前缀 → 基础本地智能体提示 → 会话自定义 systemPrompt（如存在），
  // 最后由 buildSystemPrompt 接技能清单 addendum。不带 persona/systemPrompt 时与旧行为一致。
  const systemParts: string[] = []
  if (session.persona?.prompt) systemParts.push(session.persona.prompt)
  systemParts.push(BASE_SYSTEM_PROMPT.replace('<workspace>', session.workspace))
  if (session.systemPrompt?.trim()) systemParts.push(session.systemPrompt)
  // 渐进披露：每轮由 loop 现算是否只发内置 + 已激活远程工具；开启时在系统提示追加「先搜索再调用」说明
  const toolSearch = {
    // 专家会话不分发渐进披露：专家自带 MCP 工具直接全量可见（tool_search 仅索引基座远程工具）
    progressive: () =>
      !expert &&
      shouldUseProgressive(
        normalizeToolSearchMode(getConfig().localAgentToolSearch),
        remoteToolEntries(base).length
      ),
    activeNames: () => store.getActiveRemoteTools(session.id)
  }
  if (toolSearch.progressive()) systemParts.push(progressiveHint(toolSearch.activeNames()))
  // 当前用户画像放最前：persona/BASE 之前可见；无身份信息则不改动既有拼装
  const userProfileLine = buildUserProfileLine(identity.user)
  if (userProfileLine) systemParts.unshift(userProfileLine)
  const systemPrompt = buildSystemPrompt(systemParts.join('\n\n'), sessionSkills.systemPromptAddendum())

  // fire and forget：loop 内部已把一切异常折叠为 error 事件，这里 .catch 兜底
  void runAgentTurn(
    {
      apiKey: gatewayKey,
      baseUrl: getConfig().gatewayUrl.replace(/\/+$/, ''),
      registry: reg,
      permissions,
      systemPrompt,
      toolSearch,
      maxRounds: MAX_ROUNDS,
      resolveSkill: (name) => sessionSkills.getSkillBody(name),
      postEditDiagnostics: POST_EDIT_DIAGNOSTICS_MODE === 'off' ? undefined : lspDiagnostics,
      postEditDiagnosticsMode: POST_EDIT_DIAGNOSTICS_MODE === 'block' ? 'block' : 'advisory',
      persist: (msg) => store.appendMessage(session.id, msg)
    },
    {
      sessionId: session.id,
      workspace: session.workspace,
      // 模型: 会话级优先(用户可在输入区切换), 缺省回退系统设置的默认模型
      model: runModel,
      history: options.history,
      userMessage,
      skipPersistUserMessage: options.skipPersistUserMessage,
      emit,
      signal: controller.signal
    }
  )
    .catch((err) => {
      emit({ type: 'error', message: `agent 循环异常: ${err instanceof Error ? err.message : String(err)}` })
    })
    .finally(() => {
      // sender 已销毁时监听器随对象消亡，无需也无法移除；正常结束则摘除以免累积
      if (!sender.isDestroyed()) sender.removeListener('destroyed', onSenderDestroyed)
      // 流结束结算: 删流; 会话无活跃流时清 sender 与未决权限(与窗口销毁清理同约定)
      turns.settle(streamId, session.id, (sid) => pendingPermissionBySession.delete(sid))
    })

  return { streamId }
}

/** 编排层依赖: 借当前窗口的 sender 完成同步 claim, 破坏性写前置守卫 */
function actionDeps(sender: WebContents): SessionActionDeps<TurnClaim> {
  return {
    store,
    claim: (sessionId) => turns.claim(sessionId, sender),
    execute: executeLocalTurn,
    maxContextChars: MAX_CONTEXT_CHARS
  }
}

async function handleChat(
  event: IpcMainInvokeEvent,
  payload: { sessionId?: string; message?: string }
): Promise<{ streamId: string }> {
  // 守卫(claim)在编排层内先于 loop 落盘用户消息执行
  return startLocalTurn(actionDeps(event.sender), payload?.sessionId ?? '', payload?.message ?? '')
}

/**
 * 本地会话上下文用量(E): 与 buildContext 完全同口径估算, 供输入区徽标与 tooltip。
 * 模型名同 resolveRunModel(会话级 > 系统默认), 只读展示。
 */
function handleContextUsage(
  _event: IpcMainInvokeEvent,
  payload?: { sessionId?: string }
): { used: number; budget: number; messages: number; total: number; model: string } {
  const session = store.getSession(String(payload?.sessionId ?? ''))
  if (!session) throw new Error('会话不存在')
  const est = store.estimateContext(session.id, MAX_CONTEXT_CHARS)
  return {
    used: est.used,
    budget: MAX_CONTEXT_CHARS,
    messages: est.kept,
    total: est.total,
    model: resolveRunModel(session.model, getConfig().localModel)
  }
}

/** 重新生成(C2, 仅本地): 守卫 → 截断到最后一条用户消息(含) → 复用该消息重跑 */
async function handleRegenerate(
  event: IpcMainInvokeEvent,
  payload?: { sessionId?: string }
): Promise<{ streamId: string }> {
  return regenerateLocalTurn(actionDeps(event.sender), String(payload?.sessionId ?? ''))
}

/** 编辑并重发(C3, 仅本地): index 是「第几条用户消息」(不能用 UI 数组下标, 存储里夹着 tool 消息) */
async function handleEditAndResend(
  event: IpcMainInvokeEvent,
  payload?: { sessionId?: string; index?: number; text?: string }
): Promise<{ streamId: string }> {
  return editAndResendLocalTurn(
    actionDeps(event.sender),
    String(payload?.sessionId ?? ''),
    payload?.index,
    String(payload?.text ?? '')
  )
}

// ---- 会话归档(D1)与会话导出(D2) ----

/** Market 会话接口 GET(带用户平台 token), 错误解析出可读原因 */
async function marketApiGet<T>(path: string): Promise<T> {
  const token = await freshMarketToken()
  if (!token) throw new Error('请先完成企业 SSO 登录')
  const base = getConfig().marketUrl.replace(/\/+$/, '')
  const res = await fetch(`${base}${path}`, { headers: { authorization: `Bearer ${token}` } })
  if (!res.ok) {
    const text = await res.text().catch(() => '')
    let reason = `Market 接口失败(HTTP ${res.status})`
    try {
      const parsed = JSON.parse(text) as { error?: string; detail?: string; message?: string }
      const detail = parsed?.detail ?? parsed?.error ?? parsed?.message
      if (detail) reason = String(detail)
    } catch {
      // 非 JSON 响应保留默认原因
    }
    throw new Error(reason)
  }
  return (await res.json()) as T
}

/**
 * 在线(零号员工)会话导出数据: 从 Market Agent Runtime 读取会话列表与消息。
 * 标题优先取远端会话标题, 缺失回退渲染层传入的已知标题, 再回退「会话 <id>」。
 */
async function fetchAgentExportSession(sessionId: string, titleHint: string): Promise<ExportSession> {
  const agent = encodeURIComponent('zero-employee')
  const conversations = await marketApiGet<Array<Record<string, unknown>>>(
    `/api/runtime/agents/${agent}/conversations`
  )
  const hit = conversations.find((c) => String(c.id) === sessionId)
  const detail = await marketApiGet<{
    conversation?: Record<string, unknown>
    messages?: Array<{ role?: string; content?: string; created_at?: string }>
  }>(`/api/runtime/conversations/${encodeURIComponent(sessionId)}/messages`)
  const title = String(hit?.title ?? detail.conversation?.title ?? '').trim() || titleHint
  const history: AgentHistoryMessage[] = (detail.messages ?? []).map((m) => ({
    role: m.role ?? '',
    content: m.content ?? ''
  }))
  return agentToExportSession(
    {
      id: sessionId,
      title,
      first_accessed: hit?.created_at ?? detail.conversation?.created_at,
      last_accessed: hit?.updated_at ?? detail.conversation?.updated_at,
      created_at: hit?.created_at ?? detail.conversation?.created_at
    },
    history
  )
}

/** 解析会话键: `local:<id>` / `agent:<sessionId>`(归档与导出共用同一编码) */
function parseSessionKey(key: unknown): { mode: string; id: string } {
  const normalized = normalizeArchiveKey(key)
  if (!normalized) throw new Error('会话标识无效')
  const sep = normalized.indexOf(':')
  return { mode: normalized.slice(0, sep), id: normalized.slice(sep + 1) }
}

/** 读导出数据源: 本地会话直接读存储(临时会话拒绝), 在线会话拉 Market 接口 */
async function loadExportSession(key: unknown, titleHint: string): Promise<ExportSession> {
  const { mode, id } = parseSessionKey(key)
  if (mode === 'local') {
    const meta = store.getSession(id)
    if (!meta) throw new Error('本地会话不存在')
    if (meta.ephemeral) throw new Error('临时会话不支持导出')
    return localToExportSession(meta, store.getMessages(id))
  }
  if (mode === 'agent') return fetchAgentExportSession(id, titleHint)
  throw new Error(`不支持的会话类型: ${mode}`)
}

/** 会话导出: 组装内容 → 系统保存对话框 → 写文件; 取消返回 canceled */
async function handleSessionExport(
  event: IpcMainInvokeEvent,
  payload?: { key?: string; format?: string; title?: string }
): Promise<{ canceled: boolean; path?: string }> {
  const format = payload?.format === 'md' || payload?.format === 'json' ? payload.format : null
  if (!format) throw new Error('导出格式仅支持 md / json')
  // 渲染层已知标题: 在线列表未命中(200 条上限外)时兜底, 避免文件名/标题回退成 id
  const titleHint = String(payload?.title ?? '').trim().slice(0, 200)
  const session = await loadExportSession(payload?.key, titleHint)
  const content = format === 'md' ? buildExportMarkdown(session) : buildExportJson(session)
  const win = BrowserWindow.fromWebContents(event.sender)
  const options = {
    defaultPath: join(app.getPath('documents'), `${sanitizeExportFileName(session.title)}.${format}`),
    filters:
      format === 'md'
        ? [{ name: 'Markdown', extensions: ['md'] }]
        : [{ name: 'JSON', extensions: ['json'] }]
  }
  const result = win ? await dialog.showSaveDialog(win, options) : await dialog.showSaveDialog(options)
  if (result.canceled || !result.filePath) return { canceled: true }
  try {
    writeFileSync(result.filePath, content, 'utf-8')
  } catch (err) {
    throw new Error(`写入失败: ${(err as Error).message}`)
  }
  return { canceled: false, path: result.filePath }
}

/** 归档/取消归档: 校验键与本地会话存在性; 临时会话拒绝归档; 返回最新归档集合 */
function handleArchiveSet(
  _event: IpcMainInvokeEvent,
  payload?: { key?: string; archived?: boolean }
): string[] {
  const key = normalizeArchiveKey(payload?.key)
  if (!key) throw new Error('归档键无效')
  const { mode, id } = parseSessionKey(key)
  if (mode !== 'local' && mode !== 'agent') throw new Error(`不支持的会话类型: ${mode}`)
  if (mode === 'local') {
    const meta = store.getSession(id)
    if (!meta) throw new Error('本地会话不存在')
    if (meta.ephemeral) throw new Error('临时会话不支持归档')
  }
  return archiveStore.set(key, payload?.archived === true)
}

/** 注册全部 localagent:* 通道与退出清理；在 app.whenReady 且 GATEWAY_DATA_DIR 就绪后调用 */
export function registerKernelIpc(): void {
  const dataDir = process.env.GATEWAY_DATA_DIR
  if (!dataDir) throw new Error('GATEWAY_DATA_DIR 未设置，无法初始化本地 agent 内核')

  // session store 内部自拼 localagent/sessions 子路径，这里只传数据目录
  store = createSessionStore(dataDir)
  // 归档集合与本地会话同在网关数据目录: <dataDir>/archived.json
  archiveStore = createArchiveStore(join(dataDir, 'archived.json'))
  skills = createSkillLoader(join(dataDir, 'localagent', 'skills'))

  // 启动清理: 上次退出/崩溃遗留的临时会话(仅本地)在此删除, 不进入历史
  const staleEphemeral = removeEphemeralSessions(store)
  if (staleEphemeral.length) console.log(`[kernel] 已清理 ${staleEphemeral.length} 个遗留临时会话`)

  // 权限网关：ask 同步调 notify，这里把请求转给该会话的活跃 sender；
  // 负载对齐 AgentEvent.permission_request 契约：sessionId 必带，能拿到活跃流时附 streamId
  permissions = createPermissions(
    (req) => {
      const list = pendingPermissionBySession.get(req.sessionId) ?? []
      list.push(req)
      pendingPermissionBySession.set(req.sessionId, list)
      const streamId = turns.streamIdOf(req.sessionId)
      turns.senderOf(req.sessionId)?.send('localagent:event', {
        type: 'permission_request',
        ...req,
        ...(streamId ? { streamId } : {})
      })
    },
    // 权限记忆绑当前数据目录：has 现读盘（respond(allow_always) 落盘后立即可见），add 原子落盘
    {
      has: (tool) => loadAlwaysAllowed(gatewayDataDir()).has(tool),
      add: (tool) => addAlwaysAllowed(gatewayDataDir(), tool)
    }
  )

  ipcMain.handle('localagent:sessions:list', () => store.listSessions())
  ipcMain.handle('localagent:sessions:create', handleSessionCreate)
  ipcMain.handle('localagent:sessions:delete', (_e, id: string) => store.deleteSession(id))
  ipcMain.handle('localagent:sessions:rename', (_e, payload?: { id?: string; title?: string }) =>
    store.renameSession(String(payload?.id ?? ''), String(payload?.title ?? ''))
  )
  ipcMain.handle('localagent:sessions:setModel', (_e, payload?: { id?: string; model?: string }) =>
    store.setModel(String(payload?.id ?? ''), String(payload?.model ?? ''))
  )
  ipcMain.handle('localagent:models:list', () => handleModelsList())
  ipcMain.handle('localagent:messages', (_e, id: string) => store.getMessages(id))
  ipcMain.handle('localagent:context:usage', handleContextUsage)
  ipcMain.handle('localagent:workspace:pick', handleWorkspacePick)
  ipcMain.handle('localagent:workspace:list', () => {
    requireSsoLogin()
    return { items: loadWorkspaces() }
  })
  ipcMain.handle('localagent:workspace:create', (_e, payload?: { name?: string }) => {
    requireSsoLogin()
    return createWorkspace(String(payload?.name ?? ''))
  })
  ipcMain.handle('localagent:file:pick', handleFilePick)
  ipcMain.handle('localagent:file:paste', handleFilePaste)
  ipcMain.handle('agent:attach:upload', handleAgentAttachUpload)
  ipcMain.handle('artifact:list', handleArtifactList)
  ipcMain.handle('artifact:read', handleArtifactRead)
  ipcMain.handle('artifact:reveal', handleArtifactReveal)
  ipcMain.handle('artifact:open', handleArtifactOpen)
  ipcMain.handle('artifact:download', handleArtifactDownload)
  ipcMain.handle('artifact:delete', handleArtifactDelete)
  ipcMain.handle('localagent:attach:import', handleAttachImport)
  ipcMain.handle('localagent:chat', handleChat)
  // 消息级操作(仅本地会话): 重新生成 / 编辑重发, 复用 chat 的流式事件机制
  ipcMain.handle('localagent:regenerate', handleRegenerate)
  ipcMain.handle('localagent:editAndResend', handleEditAndResend)
  // 会话组织: 归档集合(本地维护, 两种模式通用)与导出(MD/JSON, 系统保存对话框)
  ipcMain.handle('sessions:archive:list', () => archiveStore.list())
  ipcMain.handle('sessions:archive:set', handleArchiveSet)
  ipcMain.handle('sessions:export', handleSessionExport)
  ipcMain.handle('localagent:stop', (_e, streamId: string) => {
    const entry = turns.streams.get(streamId)
    if (!entry) return
    entry.controller.abort()
    // 结算该会话全部未决权限（false），避免 loop 协程挂在 ask 上
    permissions.cancel(entry.sessionId, true)
    pendingPermissionBySession.delete(entry.sessionId)
  })
  ipcMain.handle('localagent:permissions-respond', (_e, payload: { requestId?: string; decision?: PermissionDecision }) => {
    const requestId = payload?.requestId
    const decision = payload?.decision
    if (!requestId || !decision) return
    permissions.respond(requestId, decision)
    // 从未决清单移除（respond 对未知 id 是 no-op，这里只维护自己的记录）
    for (const [sessionId, list] of pendingPermissionBySession) {
      const next = list.filter((r) => r.requestId !== requestId)
      if (next.length === list.length) continue
      if (next.length === 0) pendingPermissionBySession.delete(sessionId)
      else pendingPermissionBySession.set(sessionId, next)
    }
  })
  // 权限记忆为纯本地状态（同 mcp-prefs，不加 SSO 闸）：设置页查看/忘记/清空
  ipcMain.handle('localagent:permissions:list-remembered', () => ({ tools: listAlwaysAllowed(gatewayDataDir()) }))
  ipcMain.handle('localagent:permissions:forget', (_e, payload?: { tool?: string }) => {
    const tool = typeof payload?.tool === 'string' ? payload.tool.trim() : ''
    if (!tool) throw new Error('缺少工具名 tool')
    removeAlwaysAllowed(gatewayDataDir(), tool)
    return { ok: true }
  })
  ipcMain.handle('localagent:permissions:clear-remembered', () => {
    const count = listAlwaysAllowed(gatewayDataDir()).length
    clearAlwaysAllowed(gatewayDataDir())
    return { ok: true, count }
  })
  ipcMain.handle('localagent:skills:list', () => skills.listSkills())

  // 市场能力：订阅/安装/卸载/清单（全部走 SSO 身份校验）；人设列表读本地 agents 目录
  ipcMain.handle('localagent:market:listMy', () => handleMarketListMy())
  ipcMain.handle('localagent:market:subscribe', handleMarketSubscribe)
  ipcMain.handle('localagent:market:unsubscribe', handleMarketUnsubscribe)
  ipcMain.handle('localagent:market:install', handleMarketInstall)
  ipcMain.handle('localagent:market:uninstall', handleMarketUninstall)
  // 已安装清单与人设列表属市场侧本地视图，同样走 SSO 身份闸（与市场通道一致的登录前置）
  ipcMain.handle('localagent:market:listInstalled', () => {
    requireSsoLogin()
    return handleMarketListInstalled()
  })
  ipcMain.handle('localagent:market:icon', handleMarketIcon)
  ipcMain.handle('localagent:market:secrets:list', handleMarketSecretsList)
  ipcMain.handle('localagent:market:secrets:status', handleMarketSecretsStatus)
  ipcMain.handle('localagent:market:secrets:upsert', handleMarketSecretsUpsert)
  ipcMain.handle('localagent:market:secrets:delete', handleMarketSecretsDelete)
  ipcMain.handle('localagent:personas:list', () => {
    requireSsoLogin()
    return listLocalPersonas()
  })
  ipcMain.handle('localagent:permission:mode', (_e, payload?: { mode?: string }) => {
    const mode = String(payload?.mode ?? '')
    if (mode === 'default' || mode === 'smart' || mode === 'auto') permissions.setMode(mode)
    return { mode: permissions.getMode() }
  })
  ipcMain.handle('localagent:mcp:status', () => {
    requireSsoLogin()
    return listMcpStatus()
  })
  // 连接器启用偏好为纯本地状态, 不加 SSO 闸（未登录也可先禁用/启用, 下一轮 chat 生效）
  ipcMain.handle('localagent:mcp:set-enabled', handleMcpSetEnabled)
  ipcMain.handle('localagent:mcp:env:get', handleMcpEnvGet)
  ipcMain.handle('localagent:mcp:env:set', handleMcpEnvSet)

  // MCP 连接句柄在退出时统一关闭；once 自包含在本模块，index.ts 无需关心
  app.once('will-quit', () => {
    const expertHandles = [...expertMcpHandles.values()].flat()
    void Promise.allSettled([...mcpHandles, ...expertHandles].map((h) => h.close()))
    shutdownAllLsp()
  })

  // 退出删除临时会话(仅本地): 本次运行内可回看, 退出即删; 崩溃时由下次启动清理兜底
  app.on('before-quit', () => {
    try {
      removeEphemeralSessions(store)
    } catch (err) {
      console.warn(`[kernel] 临时会话清理失败: ${(err as Error).message}`)
    }
  })
}
