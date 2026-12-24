import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createPinia, setActivePinia } from 'pinia'
import { useChatStore } from '../../src/stores/chat'
import { marketAgentApi } from '../../src/api/marketAgent'
import type { ChatStreamEvent } from '../../src/api/types'

/**
 * 渲染层 store 测试(tsconfig.web 下检查,带 DOM 类型;tsconfig.node 排除本目录)。
 * 启动期竞态回归:快速提问在 Market 创建会话的 await 窗口内,
 * autoOpenLatestSession/loadHistory 可能写入旧会话;forceNewSession 必须
 * 清空旧消息并换用新会话 ID,绝不把消息追加进旧会话。
 */
test('chat.send(forceNewSession)：并发 loadHistory 不会让消息进错会话', async () => {
  setActivePinia(createPinia())
  const chat = useChatStore()
  const captured: Array<{ conversationId: string; message: string }> = []
  let created = 0

  marketAgentApi.createConversation = async () => {
    // 模拟 await 窗口内自动打开最近会话(写入旧 sessionId 与旧消息)
    chat.loadHistory('web:42:old', [{ role: 'user', content: '旧消息' }])
    created += 1
    return { id: `market-conv-${created}` }
  }
  marketAgentApi.streamMessage = async (
    conversationId: string,
    message: string,
    onEvent: (event: ChatStreamEvent) => void
  ): Promise<{ aborted: boolean }> => {
    captured.push({ conversationId, message })
    onEvent({ type: 'done', content: '' })
    return { aborted: false }
  }

  chat.sessionId = 'web:42:old'
  chat.sessionMode = 'agent'
  chat.messages = []
  await chat.send('新问题', { forceNewSession: true })

  assert.equal(captured.length, 1)
  assert.notEqual(captured[0].conversationId, 'web:42:old')
  assert.equal(captured[0].conversationId, 'market-conv-1')
  assert.equal(chat.sessionId, 'market-conv-1')
  // 只有本轮一问一答,旧会话消息已被清空
  assert.equal(chat.messages.length, 2)
  assert.equal(chat.messages[0].content, '新问题')
  assert.equal(chat.messages[1].role, 'assistant')
})

test('chat.send()：不强制新建时沿用当前会话', async () => {
  setActivePinia(createPinia())
  const chat = useChatStore()
  const captured: Array<{ conversationId: string; message: string }> = []
  let created = 0

  marketAgentApi.createConversation = async () => {
    created += 1
    return { id: `market-conv-${created}` }
  }
  marketAgentApi.streamMessage = async (
    conversationId: string,
    message: string,
    onEvent: (event: ChatStreamEvent) => void
  ): Promise<{ aborted: boolean }> => {
    captured.push({ conversationId, message })
    onEvent({ type: 'done', content: '' })
    return { aborted: false }
  }

  chat.sessionId = 'web:42:keep'
  chat.sessionMode = 'agent'
  chat.messages = []
  await chat.send('继续追问')

  assert.equal(created, 0)
  assert.equal(captured[0].conversationId, 'web:42:keep')
  assert.equal(chat.sessionId, 'web:42:keep')
})
