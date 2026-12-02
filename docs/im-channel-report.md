# 公司 IM 通道适配器实现报告

日期：2026-12-02 · 仓库：`agent/`（独立 git repo）

## 1. 端点契约

**`POST /im/webhook`**（与主 Web 同端口 8080，注册于 `src/web/server.py:1221`，实现 `src/web/im_channel.py:393`）

请求头：

| 头 | 必填 | 说明 |
|---|---|---|
| `X-IM-Event: mention` | 是 | 只接受 @机器人 事件，其它值 400 |
| `X-IM-Timestamp` | 配置 secret 时必填 | 秒级时间戳，与当前相差 >300 秒 → 401 |
| `X-IM-Signature` | 配置 secret 时必填 | `sha256=<HMAC-SHA256(timestamp + "." + body, IM_WEBHOOK_SECRET)>` |
| `Idempotency-Key` | 建议 | `<messageId>:<botId>`；缺省时服务端按同值兜底 |

请求体字段以任务给定结构为准（`type/botId/botName/conversation/requester/message/context/reply`），
解析入口 `parse_event`（`src/web/im_channel.py`）。`conversation.id`、`message.text`、`reply.endpoint`
缺失/非法返回 400。

响应：

- 首次受理：`202 {"accepted": true, "taskId": "<uuid>"}`
- 幂等重复：`200 {"accepted": true, "taskId": "<首次 taskId>", "duplicate": true}`
- 通道未启用 / 缺 `IM_INBOUND_KEY`：`503`
- 签名/时间戳非法：`401`
- 请求体非法：`400`

后台处理：`context` 按原顺序与 `message.text` 拼成中文 prompt（`build_prompt`，
`src/web/im_channel.py:198`），交给现有 `MessageRouter.route` 跑一次 agent，
取完整最终文本（非流式增量），再回写 IM。

## 2. 鉴权

- 签名：HMAC-SHA256，密钥仅来自环境变量 `IM_WEBHOOK_SECRET`（不写 `config/`，
  不落日志）。未配置时跳过校验，并在启动和每次请求打 WARNING「仅限内网部署」。
- 时间戳：`|now - X-IM-Timestamp| > 300s` 拒绝（`verify_signature`，含 `hmac.compare_digest`）。
- 回写鉴权：`Authorization: Bearer $IM_INBOUND_KEY`。
- `IM_CHANNEL_ENABLED` 缺省时等价于 `bool(IM_INBOUND_KEY)`；显式 `false/0` 关闭，
  端点返回 503。三个变量均已写入 `.env.example`。

## 3. 幂等策略

`IMIdempotencyStore`（`src/web/im_channel.py:240`）：

- 内存 `OrderedDict` LRU，TTL 600 秒（10 分钟），容量上限 2000（超限淘汰最旧）。
- key 取 `Idempotency-Key`，缺省 `{message.id}:{botId}`。
- 命中直接 200 返回首次 `taskId`，**不再执行 agent**；首次受理即写入，避免并发重复。
- 进程重启后幂等表清空（与 webhook 内存语义一致，任务本身也不落库）。

## 4. 执行入口与回写

- **agent 执行入口**：`src/web/im_channel.py:342` `_run_agent()` →
  `src/channels/router.py:110` `MessageRouter.route()`（`channel="im"`，
  `session_id=im:{conversationId}`，群聊 `group_context=True`）。未自行 new Agent，
  沿用既有生命周期、限流、运行中登记与审计。
- **并发/超时**：`asyncio.Semaphore(3)` 将 agent 并发限制为 3；单任务执行超时 300s。
- **回写**：`send_reply()`（`src/web/im_channel.py:361`）用 `httpx.AsyncClient` POST
  `reply.endpoint`，body 为
  `{target:{conversationId}, senderBotId, type:"text", text}`。
  空答案回写固定文案「我没能生成有效回答，请换个问法」。
- **失败策略**：agent 异常/超时/回写失败仅 `log.warning`，**不向 IM 发错误消息**，
  避免多群同时 @ 时刷屏（已写进代码注释）。

## 5. 测试结果

新增 `tests/unit/test_im_channel.py`（11 个用例，全部通过）：

- 请求体解析 + `context` 顺序保留、`message.text` 进 prompt
- 签名正确通过 / 错误签名 / 过期时间戳 / 缺时间戳 → 401
- 未配置 secret → 放行并记录 WARNING
- 首个 202、同幂等键第二次 200 且 `spawn` 只调用一次
- 回写 URL=`reply.endpoint`、`Authorization: Bearer` 正确、body 含
  `conversationId/senderBotId/text`
- 空回答 → 固定兜底文案
- agent 失败 → 不发任何 IM 请求、记 WARNING
- 并发上限：7 个任务峰值并发 = 3

命令与结果（Python 3.12，`D:\Python\Python312\python.exe`）：

```
pytest tests/unit/test_im_channel.py -v   → 11 passed
pytest tests/ -q                          → 1404 passed, 13 skipped, 1 failed
ruff check src/web/im_channel.py src/web/server.py tests/unit/test_im_channel.py → All checks passed
```

说明：

- 全量唯一失败 `test_mcp_servers_v2.py::test_server_lists_expected_tools[remote_terminal]`
  是**既有问题**：`mcp_server/src/remote_terminal.py` 当前 16 个工具、测试期望 15，
  该文件与测试在工作树中均未改动（`git status` 干净），与本功能无关。
- 全仓 `ruff check src/ tests/` 有 **227 个既有错误**，全部在未改动文件中；
  本次新增/修改的 3 个文件 0 错误。

## 6. IM 侧需要配置

1. **webhookUrl**：`https://ai.xzrobot.com/<agent 部署前缀>/im/webhook`
   （与主 Web 同端口；无子路径时即 `https://ai.xzrobot.com/im/webhook`）。
2. **事件订阅**：仅 `mention`（@机器人）；请求头带 `X-IM-Event: mention`。
3. **签名**：与 Agent 侧共享 `IM_WEBHOOK_SECRET`，按
   `sha256(HMAC-SHA256(timestamp + "." + body))` 计算并放 `X-IM-Signature`，
   `X-IM-Timestamp` 用秒级时间；两侧时钟偏差需 <300 秒。
4. **幂等键**：发送 `Idempotency-Key: <messageId>:<botId>`（重试复用同一值）。
5. **回写地址**：在请求体 `reply.endpoint` 提供 IM 入站消息接口；Agent 侧凭
   `IM_INBOUND_KEY` 以 Bearer 调用。`reply.body.target.conversationId` 与
   `reply.body.senderBotId` 会原样带回。
6. **Agent 部署侧**：`IM_INBOUND_KEY` 必填；`IM_WEBHOOK_SECRET` 强烈建议配置
   （不配=不校验签名）；需要临时关闭时设 `IM_CHANNEL_ENABLED=false`。
