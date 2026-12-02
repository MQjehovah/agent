# 通用外部通道接口（Channel API）

Agent 对外只暴露一套**通用**事件接口，任何外部系统（公司 IM、钉钉、Slack、业务系统）
都使用同一份信封。接口里没有任何 IM 专属字段：调用方通过 `reply` 与
`reply.bodyTemplate` 描述「回答怎么送回去」。

两个端点（与主 Web 同端口，默认 8080）：

| 端点 | 模式 | 用途 |
|---|---|---|
| `POST /channels/webhook` | 异步 | 立即 `202` 受理，后台执行并回调 |
| `POST /channels/stream` | 同步 SSE | 调用方在线等待增量输出 |

`CHANNELS_ENABLED=false` 时两个路由都不注册（请求 `404`）。

## 1. 事件信封

```json
{
  "channel": "im",
  "event": "mention",
  "text": "上周这个群讨论了什么",
  "context": [
    {
      "role": "user",
      "name": "李四",
      "content": "先对齐需求",
      "timestamp": "2026-12-01T14:32:00+08:00"
    }
  ],
  "identity": { "userId": "user-uuid", "name": "张三" },
  "reply": {
    "mode": "callback",
    "url": "https://ai.xzrobot.com/im/api/inbound/messages",
    "method": "POST",
    "headers": { "Authorization": "Bearer <调用方自己填>" },
    "bodyTemplate": {
      "target": { "conversationId": "conv-uuid" },
      "senderBotId": "bot-uuid",
      "type": "text",
      "text": "{{answer}}"
    }
  },
  "metadata": { "任意调用方自定义字段": "原样保存，不解析" }
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `channel` | 否 | 渠道标识（如 `im`/`dingtalk`/`slack`），用于会话隔离与日志；缺省 `channel` |
| `event` | 否 | 调用方事件名（如 `mention`），仅透传记录，不做业务分支 |
| `text` | **是** | 当前提问，去空白后长度 ≥ 1 |
| `context` | 否 | 历史上下文，最多 **100** 条，按数组顺序进入 prompt |
| `identity.userId` | 否 | 调用方用户标识，用作会话隔离键 |
| `identity.name` | 否 | 展示名，进入 prompt |
| `reply` | 否 | 回调描述；缺省等价 `{"mode":"none"}` |
| `metadata` | 否 | 任意 JSON，原样保留，不解析、不参与业务 |

`context` 每项字段：`role`、`name`、`content`、`timestamp`（ISO 时间，用于 prompt 中的
`YYYY-MM-DD HH:MM` 展示）。`text` 为空、`context` 超过 100 条、`reply.mode` 非法时
返回 `400`。

## 2. 两种模式

### 2.1 异步回调：`POST /channels/webhook`

1. 校验签名/时间戳/信封，写入幂等表；
2. 立即返回 `202 {"accepted": true, "taskId": "<uuid>"}`；
3. 后台用 `MessageRouter` 跑一次 agent（并发上限 3，单任务超时 300s）；
4. 成功后按 `reply` 回调；`reply.mode=none` 则只执行不回调；
5. **失败静默**：agent 异常/超时/回调失败只打 WARNING，不向调用方发送任何错误消息。

同一 `Idempotency-Key` 在 10 分钟内只执行一次，重复请求返回
`200 {"accepted": true, "taskId": "<首次 taskId>", "duplicate": true}`。
没有该请求头时不做去重。

### 2.2 同步流式：`POST /channels/stream`

同一个信封，但同步返回 `Content-Type: text/event-stream`：

```
event: start   data: {"taskId":"..."}
event: delta   data: {"text":"片段"}
event: done    data: {"text":"完整回答"}
event: error   data: {"message":"中文错误"}
```

- `done.text` 等于所有 `delta.text` 的拼接结果；
- 客户端断开连接（`request.is_disconnected()`）会**取消**本次 run；
- 该接口**忽略 `reply`**，因为调用方就在线上等结果；
- 流式并发由 agent 自身的最大并发流限制约束。

## 3. `reply` 与 `bodyTemplate`

`reply` 字段：

| 字段 | 说明 |
|---|---|
| `mode` | `callback` 或 `none`（默认 `none`） |
| `url` | 回调地址；`mode=callback` 时必填，且必须命中白名单 |
| `method` | HTTP 方法，默认 `POST` |
| `headers` | 回调时原样带上的请求头（**鉴权由调用方自己填**） |
| `bodyTemplate` | 回调 body 模板，JSON 对象 |

`bodyTemplate` 中 **`{{answer}}` 是唯一占位符**：

- 用 agent 的最终回答替换；
- 替换发生在序列化后的 JSON 文本上，回答按 JSON 规则转义，
  因此回答里的引号、换行、反斜杠、中文都不会破坏 JSON；
- 模板中的其它字段原样透传；
- 未提供 `bodyTemplate` 时默认 `{"text":"{{answer}}"}`。

示例（回答为 `他说的"重点"\n第二行`）：

```json
{
  "target": { "conversationId": "conv-uuid" },
  "type": "text",
  "text": "回答：{{answer}}"
}
```

实际回调 body：

```json
{
  "target": { "conversationId": "conv-uuid" },
  "type": "text",
  "text": "回答：他说的\"重点\"\n第二行"
}
```

## 4. 安全

### 签名与时间戳

| 请求头 | 说明 |
|---|---|
| `X-Channel-Signature` | `sha256=<HMAC-SHA256(timestamp + "." + body, CHANNEL_WEBHOOK_SECRET)>` |
| `X-Channel-Timestamp` | 秒级时间戳；与服务器相差 > 300 秒返回 `401` |
| `Idempotency-Key` | 可选；有值时按 key 去重 |

`CHANNEL_WEBHOOK_SECRET` 未配置时不校验签名，并在启动和每次请求打 WARNING
（仅限内网部署）。注意签名基于**原始请求体字节**计算。

### 回调白名单

`CHANNEL_CALLBACK_ALLOWED_HOSTS` 为逗号分隔的 `host:port`：

- **为空**：回写功能关闭，`mode=callback` 的请求直接 `400`；
- **不匹配**：请求仍受理并执行 agent，但**不回调**，只打 WARNING；
- 只写 `host` 时允许该 host 的任意端口；比较不区分大小写。

## 5. 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `CHANNELS_ENABLED` | `true` | `false/0/off` 时不注册 `/channels/*` |
| `CHANNEL_WEBHOOK_SECRET` | 空 | 可选签名密钥；空=不校验并 WARNING |
| `CHANNEL_CALLBACK_ALLOWED_HOSTS` | 空 | 可选回调白名单；空=禁止回调 |

不再有 `IM_INBOUND_KEY`：回写鉴权由调用方在 `reply.headers` 中自行提供。

## 6. 示例

### 6.1 异步回调（公司 IM）

```bash
BODY='{"channel":"im","event":"mention","text":"上周这个群讨论了什么","context":[{"role":"user","name":"李四","content":"先对齐需求","timestamp":"2026-12-01T14:32:00+08:00"}],"identity":{"userId":"user-uuid","name":"张三"},"reply":{"mode":"callback","url":"https://ai.xzrobot.com/im/api/inbound/messages","method":"POST","headers":{"Authorization":"Bearer caller-token"},"bodyTemplate":{"target":{"conversationId":"conv-uuid"},"senderBotId":"bot-uuid","type":"text","text":"{{answer}}"}},"metadata":{"messageId":"msg-1"}}'
TS=$(date +%s)
SIG="sha256=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$CHANNEL_WEBHOOK_SECRET" | awk '{print $2}')"

curl -X POST https://ai.xzrobot.com/channels/webhook \
  -H "Content-Type: application/json" \
  -H "X-Channel-Timestamp: $TS" \
  -H "X-Channel-Signature: $SIG" \
  -H "Idempotency-Key: msg-1" \
  -d "$BODY"
# → 202 {"accepted":true,"taskId":"..."}
```

### 6.2 同步流式

```bash
curl -N -X POST https://ai.xzrobot.com/channels/stream \
  -H "Content-Type: application/json" \
  -d '{"channel":"slack","event":"app_mention","text":"总结今天的发布","identity":{"userId":"u-1","name":"张三"}}'
# event: start   data: {"taskId":"..."}
# event: delta   data: {"text":"今天"}
# ...
# event: done    data: {"text":"今天发布了 ..."}
```

## 7. 接不同平台

接 IM / 钉钉 / Slack 都走同一个接口，差异只在 `reply` 和 `bodyTemplate`：

| 平台 | `channel` | `reply.url` / `bodyTemplate` 差异 |
|---|---|---|
| 公司 IM | `im` | 回写 IM 入站消息接口，body 带 `target.conversationId`/`senderBotId` |
| 钉钉 | `dingtalk` | 填钉钉机器人 send/reply 接口，body 用钉钉的 `msgtype`/`text` 结构 |
| Slack | `slack` | 填 `chat.postMessage`，body 用 `channel`/`text` 结构 |

平台专属字段只出现在调用方自己的 `reply.bodyTemplate` 里，Agent 侧不感知。
