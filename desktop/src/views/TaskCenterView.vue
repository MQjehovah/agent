<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { request } from '../api/client'

function get<T>(path: string) {
  return request<T>('market', '/api/runtime' + path)
}
function post(path: string, body?: unknown) {
  return request<{ run_id: string }>('market', '/api/runtime' + path, { method: 'POST', body })
}

interface Task {
  run_id: string
  input: string
  status: string
  channel: string
  agent_name: string
  created_at: string
}
interface Detail extends Task {
  output: string
  error: string
  model_ms: number | null
  model_calls: number
  tokens: number | null
  cost: number | null
  retry_id: string | null
  retry_of: string | null
  can_retry: boolean
  tools: { tool_name: string; status: string; duration_ms: number }[]
  approvals: { id: string; tool_name: string; arguments: unknown; status: string }[]
}

const labels: Record<string, string> = {
  running: '运行中', waiting_approval: '待审批', completed: '已完成', failed: '失败', canceled: '已取消'
}
const events: Record<string, string> = {
  pending: '待审批', approved: '已同意', rejected: '已拒绝', expired: '已失效',
  ok: '成功', error: '失败', denied: '策略阻止', unknown: '结果待确认'
}
const sources: Record<string, string> = { desktop: '桌面端', web: '网页端', im: 'IM' }
const filter = ref('')
const offset = ref(0)
const more = ref(false)
const items = ref<Task[]>([])
const selected = ref('')
const detail = ref<Detail | null>(null)
const error = ref('')
const busy = ref(false)
const loading = ref(true)
const active = computed(() => ['running', 'waiting_approval'].includes(detail.value?.status ?? ''))
let version = 0
let disposed = false
let timer: number | undefined

async function refresh() {
  if (disposed) return
  const ticket = ++version
  window.clearTimeout(timer)
  try {
    const params = new URLSearchParams({ limit: '20', offset: String(offset.value) })
    if (filter.value) params.set('status', filter.value)
    const page = await get<{ items: Task[]; has_more: boolean }>('/runs?' + params)
    if (ticket !== version) return
    items.value = page.items
    more.value = page.has_more
    if (!selected.value) selected.value = page.items[0]?.run_id ?? ''
    if (selected.value) {
      const row = await get<Detail>('/runs/' + encodeURIComponent(selected.value))
      if (ticket !== version) return
      detail.value = row
    }
    error.value = ''
  } catch (e) {
    if (ticket === version) error.value = (e as Error).message
  } finally {
    if (ticket === version) {
      loading.value = false
      timer = window.setTimeout(() => void refresh(), active.value ? 2000 : 12000)
    }
  }
}

function open(id = '', start = offset.value) {
  offset.value = start
  selected.value = id
  detail.value = null
  loading.value = true
  void refresh()
}

async function act(action: 'cancel' | 'retry' | 'decide', approvalId = '', approved = false) {
  const row = detail.value
  if (!row || busy.value) return
  if (action === 'cancel' && !window.confirm('取消后将停止后续步骤，已发出的工具请求无法撤回。确定取消？')) return
  busy.value = true
  try {
    if (action === 'decide') {
      await post('/approvals/' + encodeURIComponent(approvalId) + '/decide', { approved })
    } else {
      const next = await post('/runs/' + encodeURIComponent(row.run_id) + '/' + action)
      if (action === 'retry' && selected.value === row.run_id) {
        filter.value = ''
        offset.value = 0
        selected.value = next.run_id
        detail.value = null
      }
    }
    await refresh()
  } catch (e) {
    await refresh()
    error.value = (e as Error).message
  } finally {
    busy.value = false
  }
}

onMounted(refresh)
onUnmounted(() => {
  disposed = true
  version++
  window.clearTimeout(timer)
})
</script>

<template>
  <main class="tasks">
    <header>
      <h1>任务中心</h1>
      <select v-model="filter" aria-label="按状态筛选" @change="open('', 0)">
        <option value="">全部状态</option>
        <option v-for="(name, value) in labels" :key="value" :value="value">{{ name }}</option>
      </select>
      <button @click="refresh">刷新</button>
    </header>
    <p v-if="error" role="alert">{{ error }}</p>
    <div class="columns">
      <section aria-label="我的在线任务">
        <button v-for="item in items" :key="item.run_id" class="row"
                :aria-pressed="item.run_id === selected" @click="open(item.run_id)">
          <span class="line"><b :class="item.status">{{ labels[item.status] }}</b>
            <small>{{ sources[item.channel] || item.channel }} · {{ new Date(item.created_at).toLocaleString() }}</small>
          </span>
          <span class="title">{{ item.input }}</span>
        </button>
        <p v-if="!items.length">{{ loading ? '正在加载…' : '当前没有任务' }}</p>
        <footer>
          <button :disabled="!offset" @click="open('', offset - 20)">上一页</button>
          <small>第 {{ offset / 20 + 1 }} 页</small>
          <button :disabled="!more" @click="open('', offset + 20)">下一页</button>
        </footer>
      </section>
      <article v-if="detail">
        <div class="line">
          <b :class="detail.status">{{ labels[detail.status] }}</b>
          <small>{{ detail.agent_name }}</small>
          <button v-if="active" :disabled="busy" @click="act('cancel')">取消任务</button>
          <button v-if="detail.can_retry" :disabled="busy" @click="act('retry')">重试</button>
          <button v-if="detail.retry_id" @click="open(detail.retry_id)">查看重试任务</button>
          <button v-if="detail.retry_of" @click="open(detail.retry_of)">查看原任务</button>
        </div>
        <h2>{{ detail.input }}</h2>
        <small>运行编号 {{ detail.run_id }}</small>
        <div class="stats">
          <span>模型调用 {{ detail.model_calls }} 次</span>
          <span>模型耗时 {{ detail.model_ms == null ? '—' : detail.model_ms + ' ms' }}</span>
          <span>Token {{ detail.tokens ?? '—' }}</span>
          <span>费用 {{ detail.cost == null ? '未提供' : '$' + detail.cost.toFixed(8) }}</span>
        </div>
        <div v-for="a in detail.approvals" :key="a.id" class="approval">
          <strong>{{ a.tool_name }} · {{ events[a.status] }}</strong>
          <template v-if="a.status === 'pending'">
            <pre>{{ JSON.stringify(a.arguments, null, 2) }}</pre>
            <button :disabled="busy" @click="act('decide', a.id, false)">拒绝</button>
            <button class="primary" :disabled="busy" @click="act('decide', a.id, true)">同意执行</button>
          </template>
        </div>
        <h3 v-if="detail.tools.length">工具执行记录</h3>
        <div v-for="(tool, i) in detail.tools" :key="i" class="line step">
          <span>{{ i + 1 }} · {{ tool.tool_name }}</span>
          <small>{{ events[tool.status] || tool.status }} · {{ tool.duration_ms }} ms</small>
        </div>
        <p v-if="detail.status === 'running'" role="status">正在执行，进度自动更新…</p>
        <p v-if="detail.error" role="alert">{{ detail.error }}</p>
        <p v-if="detail.status === 'failed' && detail.tools.length">已有工具调用，请先核对执行结果，避免重复操作。</p>
        <template v-if="detail.output">
          <h3>执行结果</h3>
          <pre>{{ detail.output }}</pre>
        </template>
      </article>
      <article v-else>{{ loading ? '正在加载…' : '从列表中选择任务，查看审批与执行记录。' }}</article>
    </div>
  </main>
</template>

<style scoped>
.tasks { --edge: #dfe5ef; max-width: 1220px; margin: 0 auto; width: 100%; height: 100%; overflow: auto; padding: 24px; box-sizing: border-box; color: #22314a; font-size: 14px; }
header, footer, .line, .stats { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
header { margin-bottom: 18px; }
h1 { font-size: 23px; margin: 0 auto 0 0; color: var(--el-text-color-primary, var(--text, #22314a)); }
h2 { font-size: 17px; white-space: pre-wrap; margin: 18px 0 8px; }
h3 { font-size: 14px; margin: 22px 0 8px; }
button, select { color: #334868; background: white; border: 1px solid var(--edge); border-radius: 8px; font: inherit; padding: 7px 12px; cursor: pointer; }
button:hover:not(:disabled), button[aria-pressed=true] { background: #eef5ff; border-color: #77a8f7; }
button:disabled { opacity: .5; cursor: default; }
.columns { display: grid; grid-template-columns: minmax(270px, 34%) minmax(0, 1fr); align-items: start; gap: 18px; }
article, section { background: white; border: 1px solid var(--edge); border-radius: 14px; overflow-wrap: anywhere; }
article { padding: 22px; }
section { padding: 8px; max-height: 74vh; overflow: auto; }
.row { display: block; width: 100%; padding: 12px; border-color: transparent; text-align: left; }
.title { display: block; text-overflow: ellipsis; overflow: hidden; white-space: nowrap; margin-top: 7px; }
footer { justify-content: center; padding: 12px 0 6px; }
.line { justify-content: space-between; }
small, b { font-size: 12px; color: #64748b; }
.stats { background: #f5f8fc; padding: 12px; margin: 16px 0; border-radius: 8px; color: #475569; font-size: 13px; }
.step { padding: 9px 0; border-bottom: 1px solid var(--edge); }
.approval { background: #fffaec; padding: 14px; margin-top: 12px; border-radius: 9px; }
.primary { background: #2159cc; color: white; margin-left: 10px; }
.primary:hover:not(:disabled) { background: #1746ab; }
.running { color: #2159cc; }
.completed { color: #047857; }
.failed, [role=alert] { color: #b42318; }
.waiting_approval { color: #a65a02; }
pre { font: inherit; white-space: pre-wrap; line-height: 1.7; overflow-wrap: anywhere; }
@media (max-width: 760px) {
  .tasks { padding: 12px; }
  .columns { grid-template-columns: minmax(0, 1fr); }
  section { max-height: 32vh; }
}
</style>
