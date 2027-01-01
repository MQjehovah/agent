import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import { useChatStore } from '../../src/stores/chat'
import { marketAgentApi, marketMessagesToHistory } from '../../src/api/marketAgent'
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
  assert.equal(chat.error, '')
  assert.ok(!chat.messages.at(-1)?.interrupted)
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

test('其他端审批后关闭弹窗，断线恢复并切回原会话时仅回填一次', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  setActivePinia(createPinia())
  const chat = useChatStore()
  t.after(() => chat.$dispose())
  stubDesktopBridge()
  marketAgentApi.createConversation = async () => ({ id: 'conv-a' })
  marketAgentApi.streamMessage = async (_id, _message, emit) => {
    emit({
      type: 'approval_required',
      run_id: 'run-a',
      approvals: [{ id: 'a', run_id: 'run-a', tool_name: 'calendar', status: 'pending' }]
    })
    return { aborted: false }
  }
  let polls = 0
  marketAgentApi.runDetail = async runId => {
    assert.equal(runId, 'run-a')
    polls++
    if (polls === 1) throw new Error('模拟离线')
    const done = polls >= 3
    return {
      conversation_id: 'conv-a', run_id: runId, status: done ? 'completed' : 'running',
      output: done ? '已完成日程查询' : '', approvals: []
    }
  }
  async function tick() {
    await nextTick()
    t.mock.timers.tick(2000)
    await Promise.resolve()
    await nextTick()
  }
  await chat.send('查日程')
  await tick()
  assert.equal(chat.pendingPermission?.requestId, 'a')
  await tick()
  assert.equal(chat.pendingPermission, null)
  assert.equal(chat.marketBusy, true)
  assert.match(chat.messages.at(-1)?.content ?? '', /执行/)
  await chat.send('不应重复发送')
  assert.equal(chat.messages.length, 2)
  chat.loadHistory('conv-b', [{ role: 'user', content: '其他对话' }])
  await tick()
  assert.equal(polls, 2)
  assert.equal(chat.messages[0].content, '其他对话')
  chat.loadHistory('conv-a', [])
  await tick()
  assert.equal(chat.marketBusy, false)
  assert.equal(chat.messages.length, 2)
  assert.equal(chat.messages.at(-1)?.content, '已完成日程查询')
  await tick()
  assert.equal(polls, 3)
})

test('桌面首次打开 IM 发起的任务，按历史运行编号恢复审批与结果', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  setActivePinia(createPinia())
  const chat = useChatStore()
  t.after(() => chat.$dispose())
  const approval = { id: 'approve-im', run_id: 'im-run', tool_name: 'calendar', status: 'pending' }
  marketAgentApi.runDetail = async runId => ({
    run_id: runId, conversation_id: 'im-conv', status: 'waiting_approval', approvals: [approval]
  })
  marketAgentApi.decideApproval = async () => ({
    approval: { ...approval, status: 'approved' }, pending_count: 0,
    run: { run_id: 'im-run', conversation_id: 'im-conv', status: 'completed', output: '已汇总' }
  })
  chat.loadHistory('im-conv', marketMessagesToHistory([
    { id: 'question', role: 'user', content: '汇总日程', run_id: 'im-run' }
  ]), { channelKind: 'desktop' })
  await nextTick()
  t.mock.timers.tick(2000)
  await Promise.resolve()
  assert.equal(chat.pendingPermission?.requestId, 'approve-im')
  await chat.respondPermission('允许')
  assert.equal(chat.marketBusy, false)
  assert.deepEqual(chat.messages.map(m => m.content), ['汇总日程', '已汇总'])
})
