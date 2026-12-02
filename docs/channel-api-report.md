# 通用外部通道接口实现报告

日期：2026-12-02 · 仓库：`agent/`（独立 git repo）

## 1. 目标与结论

上一轮的 `POST /im/webhook` 是 IM 专属适配器（字段 `botId/conversation/requester/message`、
回写固定 Bearer `IM_INBOUND_KEY`）。本轮按需求方要求改为**通用外部通道**：

- 删除 `src/web/im_channel.py` 及注册，新增 `src/web/channel_api.py`，路由挂在 `/channels`；
- 任何外部系统（公司 IM、钉钉、Slack、业务系统）共用一套信封；
- 提供 `POST /channels/webhook`（异步回调）与 `POST /channels/stream`（同步 SSE）；
- 保留上一轮已验证的机制：202 立即受理、后台执行、并发上限 3、幂等 LRU、
  HMAC + 时间戳校验、失败静默（不向调用方发错误消息）。

## 2. 事件信封

```json
{
  "channel": "im",
  "event": "mention",
  "text": "上周这个群讨论了什么",
  "context": [
    {"role": "user", "name": "李四", "content": "…", "timestamp": "2026-12-01T14:32:00+08:00"}
  ],
  "identity": {"userId": "uuid", "name": "张三"},
  "reply": {
    "mode": "callback",
    "url": "https://ai.xzrobot.com/im/api/inbound/messages",
    "method": "POST",
    "headers": {"Authorization": "Bearer <调用方自己填>"},
    "bodyTemplate": {
      "target": {"conversationId": "uuid"},
      "senderBotId": "uuid",
      "type": "text",
      "text": "{{answer}}"
    }
  },
  "metadata": {"任意调用方自定义字段": "原样不解析"}
}
```

- `text` 必填（去空白后 ≥1 字）；`context` 可选且最多 100 条，按数组顺序进入 prompt；
- `identity.userId` 用作会话隔离键，`identity.name` 进入 prompt；
- `metadata` 原样保留，不解析、不参与业务分支；
- `reply.mode` 取值 `callback | none`，缺省 `none`。

## 3. 两种模式

### 3.1 `POST /channels/webhook`（异步）

1. 校验签名/时间戳/信封，写幂等表；
2. 立即 `202 {"accepted": true, "taskId": "..."}`；
3. 后台 `MessageRouter` 执行 agent（`asyncio.Semaphore(3)`，单任务超时 300s）；
4. 成功后按 `reply` 回调；`mode=none` 只执行不回调；
5. 失败/超时/回调失败只打 WARNING，**不向调用方发任何错误消息**。

同一 `Idempotency-Key` 10 分钟内只执行一次，重复请求返回
`200 {"accepted": true, "taskId": "<首次>", "duplicate": true}`；无该头则不去重。

### 3.2 `POST /channels/stream`（同步 SSE）

复用 agent 现有 hooks 流式机制（与 `server.py` 的 `/api/chat/stream` 同一套
`HookEvent.CHAT_EVENT` + `run_id` 作用域），不另造流式引擎：

```
event: start   data: {"taskId":"..."}
event: delta   data: {"text":"片段"}
event: done    data: {"text":"完整回答"}
event: error   data: {"message":"中文错误"}
```

- `done.text` = 所有 `delta.text` 拼接结果；
- 每轮检查 `request.is_disconnected()`，断开即 `task.cancel()` 取消 run；
- `reply` 完全忽略（解析时 `validate_reply=False`），因为调用方就在线上等待；
- 流式并发交由 agent 自身的最大并发流限制。

## 4. 为什么信封不带 channel 特定字段

平台差异（IM 的 `conversationId`/`senderBotId`、钉钉的 `msgtype`、Slack 的 `channel`）
全部收敛到调用方自己的 `reply.bodyTemplate`：

- Agent 只认识 `reply.url/method/headers/bodyTemplate` 四个通用字段；
- `bodyTemplate` 中 `{{answer}}` 是唯一占位符，在**序列化后的 JSON 文本**上替换，
  并用 `json.dumps(answer)` 的转义片段，保证引号/换行/反斜杠/中文不破坏 JSON；
- 模板其它字段原样透传；
- 新增平台只需改模板，Agent 代码零改动。

## 5. 安全 / 回调白名单

- `X-Channel-Signature: sha256=<HMAC-SHA256(timestamp + "." + body, CHANNEL_WEBHOOK_SECRET)>`；
- `X-Channel-Timestamp` 与当前相差 >300 秒 → `401`；签名错误 → `401`；
- `CHANNEL_WEBHOOK_SECRET` 未配置：跳过校验并打 WARNING（启动 + 每次请求）；
- `CHANNEL_CALLBACK_ALLOWED_HOSTS` 逗号分隔 `host:port`：
  - 空 → 回调功能关闭，`reply.mode=callback` 直接 `400`；
  - 不匹配 → 请求仍执行 agent，但不回调，只打 WARNING；
- 回写鉴权不再由 Agent 硬编码：调用方在 `reply.headers` 自带（如 Bearer Token）。

## 6. 配置变更

| 变量 | 默认 | 说明 |
|---|---|---|
| `CHANNEL_WEBHOOK_SECRET` | 空 | 可选签名密钥 |
| `CHANNEL_CALLBACK_ALLOWED_HOSTS` | 空 | 可选回调白名单，空=禁止回调 |
| `CHANNELS_ENABLED` | `true` | `false/0` 时不注册 `/channels/*`（404） |

已从 `.env.example` 删除 `IM_INBOUND_KEY` / `IM_WEBHOOK_SECRET` / `IM_CHANNEL_ENABLED`。

## 7. 文件变更

| 文件 | 变更 |
|---|---|
| `src/web/channel_api.py` | 新增：信封、两种端点、签名、幂等、白名单、SSE |
| `src/web/im_channel.py` | 删除 |
| `src/web/server.py` | 注册改为 `register_channel_routes` |
| `tests/unit/test_channel_api.py` | 新增 17 个用例（替代旧 11 条） |
| `tests/unit/test_im_channel.py` | 删除 |
| `docs/channel-api.md` | 新增通用接口契约 |
| `docs/im-channel-report.md` | 删除（已被本报告替代） |
| `README.md`、`.env.example` | 更新入口与配置说明 |

## 8. 测试结果

命令与结果（Python 3.12.0，`D:\Python\Python312\python.exe`）：

```
ruff check src/web/channel_api.py src/web/server.py tests/unit/test_channel_api.py
→ All checks passed!

pytest tests/unit/test_channel_api.py -v
→ 17 passed

pytest tests/ -v
→ 1409 passed, 13 skipped, 2 failed in 255.68s
```

两个失败均在 `tests/unit/test_mcp_servers_v2.py`，且与本功能无关（单独运行同样失败，
`mcp_server/src/remote_terminal.py` 在工作树中未改动）：

- `test_server_lists_expected_tools[remote_terminal]`：工具数 16 vs 期望 15（任务已注明的既有失败）；
- `test_remote_terminal_connect_and_disconnect`：`connect_terminal` 返回 success=False，
  属同一 terminal MCP 既有问题（最近一次 terminal 提交遗留），本次未触碰该模块。

新增用例覆盖：

- 信封解析：`context` 顺序、`metadata` 原样、`text` 进 prompt、空 text/超 100 条/非法 mode → 400；
- `bodyTemplate` 渲染：`{{answer}}` 替换，回答含引号/换行/反斜杠/中文仍为合法 JSON，其它字段透传；
- 白名单：空 → 400；不匹配 → 202 执行但不回调 + WARNING；
- 签名与时间戳：正确通过、错误/过期/缺时间戳 → 401、未配置放行 + WARNING；
- 幂等：同 key 两次只执行一次；
- 失败：agent 异常 → 不回调、WARNING、任务结束；
- 并发：7 个任务峰值并发 = 3；
- SSE：`start → delta(≥1) → done`，`done.text` 等于拼接结果；error 为中文；
- SSE 断开：`is_disconnected` 命中后 run task 被取消。
