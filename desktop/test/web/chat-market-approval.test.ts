import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createPinia, setActivePinia } from 'pinia'
import { useChatStore } from '../../src/stores/chat'
import { marketAgentApi } from '../../src/api/marketAgent'
import type { ChatStreamEvent, MarketApprovalDecision } from '../../src/api/types'

/** Market 零号员工工具审批：暂停 → 用户允许 → 回填恢复后的最终输出 */

function stubDesktopBridge(): void {
  Object.assign(globalThis, {
    window: {
      desktop: {
        invoke: async () => null,
        onUpstreamEvent: () => () => {},
        onLocalAgentEvent: () => () => {}
      }
    }
  })
}

test('Market 工具审批：暂停弹窗 → 允许 → 回填最终回答', async () => {
  setActivePinia(createPinia())
  const chat = useChatStore()
  stubDesktopBridge()

  marketAgentApi.createConversation = async () => ({ id: 'conv-approval' })
  marketAgentApi.streamMessage = async (
    _conversationId: string,
    _message: string,
    onEvent: (event: ChatStreamEvent) => void
  ): Promise<{ aborted: boolean }> => {
    onEvent({
      type: 'approval_required',
      approvals: [
        {
          id: 'approval-1',
          run_id: 'run-1',
          conversation_id: 'conv-approval',
          tool_name: 'mcp__im_workspace__list_events',
          arguments: { date: '2026-12-24' },
          status: 'pending'
        }
      ],
      run_id: 'run-1',
      status: 'waiting_approval'
    })
    return { aborted: false }
  }
  let decided: { id: string; approved: boolean } | null = null
  marketAgentApi.decideApproval = async (
    approvalId: string,
    approved: boolean
  ): Promise<MarketApprovalDecision> => {
    decided = { id: approvalId, approved }
    return {
      approval: { id: approvalId, tool_name: 'mcp__im_workspace__list_events', status: 'approved' },
      run: {
        conversation_id: 'conv-approval',
        run_id: 'run-1',
        status: 'completed',
        output: '这是审批后恢复完成的最终回答',
        approvals: []
      },
      pending_count: 0
    }
  }

  await chat.send('帮我查今天的日程')
  assert.equal(chat.pendingPermission?.mode, 'market')
  assert.equal(chat.pendingPermission?.requestId, 'approval-1')
  assert.equal(chat.pendingPermission?.tool, 'mcp__im_workspace__list_events')
  assert.match(chat.messages.at(-1)?.content ?? '', /需要人工审批/)

  await chat.respondPermission('允许')
  assert.equal(decided !== null, true)
  assert.deepEqual(decided, { id: 'approval-1', approved: true })
  assert.equal(chat.pendingPermission, null)
  assert.equal(chat.messages.at(-1)?.content, '这是审批后恢复完成的最终回答')
})
