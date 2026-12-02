

## 技能

### 技能的使用遵循‌**渐进式披露**‌原则 ‌

1. ‌**发现阶段**‌：会话启动时，Agent 仅加载每个技能的 `name` 和 `description`（约 50–100 tokens），用于判断是否匹配当前任务。
2. ‌**激活阶段**‌：当用户输入触发技能（如关键词或指令），Agent 将完整的 `SKILL.md` 内容注入当前会话的系统提示（System Prompt）。
3. ‌**执行阶段**‌：若技能包含脚本或资源（如 `scripts/`, `references/`），则在执行过程中按需加载 ‌**5**。

### 技能的核心文件结构

一个标准技能必须包含以下内容：

```plaintext
<skill-name>/
├── SKILL.md          # 必需：含 YAML 元数据 + 执行指令
├── scripts/          # 可选：Shell/Python 脚本
├── references/       # 可选：参考文档（如 API 手册）
└── assets/           # 可选：模板、图标等静态资源
```

其中 `SKILL.md` 的 YAML 头信息示例：

```yaml
---
name: pdf-processing
description: Extracts text and tables from PDF files. Use when working with PDFs.
---
```


TODO:

* [ ] 完成记忆向量化/或者优化目前文件存储记忆的搜索方式，记忆直接塞入prompt会导致分散注意力
* [ ] 优化自学习模块，现在经验提取有限

## 对接公司 IM

IM 侧 @机器人 时推送 `POST /im/webhook`，服务立即返回 `202 {accepted, taskId}`，
后台用 `MessageRouter` 跑一次 agent，再把最终回答回写到请求里的 `reply.endpoint`
（`target.conversationId` / `senderBotId` 原样带回）。同一 `Idempotency-Key`
10 分钟内只执行一次；agent 并发上限 3（多群同时 @ 排队），失败只记日志、不向 IM 发错误消息。

**请求头**

| 头 | 说明 |
|---|---|
| `X-IM-Event: mention` | 必填，只接受 @机器人 事件 |
| `X-IM-Timestamp` | 秒级时间戳，与当前相差 >300 秒返回 401 |
| `X-IM-Signature` | `sha256=<HMAC-SHA256(timestamp + "." + body, IM_WEBHOOK_SECRET)>` |
| `Idempotency-Key` | 建议 `<messageId>:<botId>`，缺省时服务端按同值兜底 |

**配置（环境变量，见 `.env.example`）**

- `IM_INBOUND_KEY`：必填，IM 侧 App Key，回写时作为 `Authorization: Bearer`；缺失时端点返回 503。
- `IM_WEBHOOK_SECRET`：可选签名密钥；未配置则不校验并打 WARNING（仅限内网部署）。
- `IM_CHANNEL_ENABLED`：默认在 `IM_INBOUND_KEY` 存在时启用，显式 `false/0` 可关闭。

**IM 侧需要配置**

- `webhookUrl`：`https://ai.xzrobot.com/<agent 部署前缀>/im/webhook`（与主 Web 同端口，如无子路径即 `/im/webhook`）。
- 事件：仅订阅 @机器人（mention）；发送前按上述 HMAC 规则计算签名，并带上时间戳与幂等键。
- 回写地址：在请求体 `reply.endpoint` 中给出；Agent 侧用 `IM_INBOUND_KEY` 作为 Bearer 调用，无需额外配置。

