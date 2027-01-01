import { request, streamRequest } from './client'
import type {
  ChatStreamEvent,
  MarketApprovalDecision,
  MarketChatResult,
  MarketConversation,
  MarketConversationDetail,
  MarketConversationMessage,
  MarketToolApproval,
  SessionInfo
} from './types'

/** Market 内置零号员工 Agent 名称（发布脚本 publish_zero_employee.py） */
export const ZERO_EMPLOYEE_AGENT = 'zero-employee'

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** Market SSE 帧 → 桌面端既有 ChatStreamEvent 形状 */
function mapMarketEvent(frame: unknown): ChatStreamEvent | null {
  if (!isRecord(frame)) return null
  const type = typeof frame.type === 'string' ? frame.type : ''
  const content = typeof frame.content === 'string' ? frame.content : ''
  switch (type) {
    case 'token':
      return { type: 'token', content }
    case 'reasoning':
      return { type: 'reasoning', content }
    case 'tool_start':
      return {
        type: 'tool_start',
        data: {
          name: typeof frame.name === 'string' ? frame.name : 'tool',
          arguments: frame.arguments
        }
      }
    case 'tool_result':
      return {
        type: 'tool_result',
        data: {
          name: typeof frame.name === 'string' ? frame.name : 'tool',
          result: frame.result
        }
      }
    case 'round_start':
      return { type: 'round_start' }
    case 'error':
      return {
        type: 'error',
        content:
          typeof frame.error === 'string'
            ? frame.error
            : typeof frame.message === 'string'
              ? frame.message
              : '未知错误'
      }
    case 'canceled':
      return { type: 'error', content: '运行已取消' }
    case 'done': {
      const result = isRecord(frame.result) ? frame.result : {}
      const status = typeof result.status === 'string' ? result.status : ''
      if (status === 'waiting_approval') {
        const approvals = Array.isArray(result.approvals)
          ? (result.approvals as MarketToolApproval[])
          : []
        return {
          type: 'approval_required',
          approvals,
          run_id: typeof result.run_id === 'string' ? result.run_id : '',
          status
        }
      }
      return {
        type: 'done',
        content: typeof result.output === 'string' ? result.output : ''
      }
    }
    default:
      // start/status/heartbeat/approval_required 等帧由最终 done/animation 结果承载
      return null
  }
}

function toHistoryMessage(m: MarketConversationMessage) {
  return { role: m.role, content: m.content ?? '', run_id: m.run_id }
}

export const marketAgentApi = {
  /** 零号员工会话列表（当前用户） */
  listConversations(): Promise<MarketConversation[]> {
    return request<MarketConversation[]>(
      'market',
      `/api/runtime/agents/${encodeURIComponent(ZERO_EMPLOYEE_AGENT)}/conversations`
    )
  },

  /** 新建零号员工会话（桌面端通道） */
  createConversation(
    options: { title?: string; channel?: string; context?: Record<string, unknown> } = {}
  ): Promise<MarketConversation> {
    return request<MarketConversation>(
      'market',
      `/api/runtime/agents/${encodeURIComponent(ZERO_EMPLOYEE_AGENT)}/conversations`,
      {
        method: 'POST',
        body: {
          title: options.title ?? '',
          channel: options.channel ?? 'desktop',
          context: options.context ?? { source: 'desktop' }
        }
      }
    )
  },

  /** 会话详情与历史消息 */
  conversationMessages(conversationId: string): Promise<MarketConversationDetail> {
    return request<MarketConversationDetail>(
      'market',
      `/api/runtime/conversations/${encodeURIComponent(conversationId)}/messages`
    )
  },

  /** 重命名会话 */
  updateConversation(
    conversationId: string,
    patch: { title?: string }
  ): Promise<MarketConversation> {
    return request<MarketConversation>(
      'market',
      `/api/runtime/conversations/${encodeURIComponent(conversationId)}`,
      { method: 'PATCH', body: patch }
    )
  },

  /** 删除会话 */
  deleteConversation(conversationId: string): Promise<unknown> {
    return request(
      'market',
      `/api/runtime/conversations/${encodeURIComponent(conversationId)}`,
      { method: 'DELETE' }
    )
  },

  /** 流式发送消息（Market SSE 事件映射为桌面 ChatStreamEvent） */
  streamMessage(
    conversationId: string,
    message: string,
    onEvent: (event: ChatStreamEvent) => void,
    signal?: AbortSignal
  ): Promise<{ aborted: boolean }> {
    return streamRequest<unknown>(
      'market',
      `/api/runtime/conversations/${encodeURIComponent(conversationId)}/messages?stream=true`,
      { message },
      (frame) => {
        const mapped = mapMarketEvent(frame)
        if (mapped) onEvent(mapped)
      },
      signal
    )
  },

  runDetail(runId: string): Promise<MarketChatResult> {
    return request<MarketChatResult>('market', `/api/runtime/runs/${encodeURIComponent(runId)}`)
  },

  /** 待处理工具审批列表 */
  listApprovals(): Promise<MarketToolApproval[]> {
    return request<MarketToolApproval[]>('market', '/api/runtime/approvals')
  },

  /** 审批决定；同一 run 全部决定后服务端自动恢复执行并返回 run 结果 */
  decideApproval(
    approvalId: string,
    approved: boolean,
    comment = ''
  ): Promise<MarketApprovalDecision> {
    return request<MarketApprovalDecision>(
      'market',
      `/api/runtime/approvals/${encodeURIComponent(approvalId)}/decide`,
      { method: 'POST', body: { approved, comment } }
    )
  }
}

/** 供会话列表直接映射为桌面 SessionInfo 形状 */
export function conversationsToSessions(list: MarketConversation[]): SessionInfo[] {
  return list.map((c) => ({
    id: c.id,
    title: c.title ?? '',
    channel: c.channel ?? 'desktop',
    channel_kind: 'desktop',
    first_accessed: c.created_at,
    last_accessed: c.updated_at,
    created_at: c.created_at
  }))
}

/** Market 消息 → 桌面在线历史消息（仅 user/assistant 可见） */
export function marketMessagesToHistory(
  messages: MarketConversationMessage[]
) {
  return messages.filter((m) => m.role === 'user' || m.role === 'assistant').map(toHistoryMessage)
}
