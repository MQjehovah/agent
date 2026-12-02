"""公司 IM 通道适配器(与主 Web 同端口 8080)。

IM 侧 @机器人 时把提问推送到 ``POST /im/webhook``：本模块立即返回 202 受理，
在后台用现有 ``MessageRouter`` 跑一次 agent，再把最终回答回写到 IM 的
``reply.endpoint``。配置全部走环境变量(见 ``.env.example``)：

- ``IM_WEBHOOK_SECRET``  可选签名密钥(HMAC-SHA256，未配置则跳过校验，仅限内网)
- ``IM_INBOUND_KEY``     必填，IM 侧 App Key，用于回写鉴权(Bearer)
- ``IM_CHANNEL_ENABLED`` 默认在 ``IM_INBOUND_KEY`` 存在时启用；缺失则端点返回 503
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("web.im_channel")

IM_WEBHOOK_PATH = "/im/webhook"
SIGNATURE_TOLERANCE_SECONDS = 300
EMPTY_REPLY_TEXT = "我没能生成有效回答，请换个问法"
DEFAULT_TASK_TIMEOUT = 300.0
DEFAULT_REPLY_TIMEOUT = 30.0


@dataclass
class IMChannelConfig:
    """IM 通道运行配置(全部来自环境变量，不落 config/)。"""

    webhook_secret: str = ""
    inbound_key: str = ""
    enabled: bool = False
    max_concurrency: int = 3
    task_timeout: float = DEFAULT_TASK_TIMEOUT
    reply_timeout: float = DEFAULT_REPLY_TIMEOUT
    idem_ttl_seconds: float = 600.0
    idem_capacity: int = 2000

    @classmethod
    def from_env(cls) -> "IMChannelConfig":
        key = os.environ.get("IM_INBOUND_KEY", "").strip()
        enabled_env = os.environ.get("IM_CHANNEL_ENABLED", "").strip()
        enabled = bool(key) if not enabled_env else _env_bool(enabled_env, bool(key))
        return cls(
            webhook_secret=os.environ.get("IM_WEBHOOK_SECRET", "").strip(),
            inbound_key=key,
            enabled=enabled,
        )


def _env_bool(raw: str, default: bool) -> bool:
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return default


@dataclass
class IMConversation:
    id: str = ""
    type: str = "direct"
    name: str = ""


@dataclass
class IMRequester:
    user_id: str = ""
    name: str = ""
    sso_sub: str = ""


@dataclass
class IMMessage:
    id: str = ""
    seq: int = 0
    text: str = ""
    created_at: str = ""
    mentions: list[str] = field(default_factory=list)


@dataclass
class IMContextItem:
    sender_name: str = ""
    text: str = ""
    created_at: str = ""


@dataclass
class IMReplyTarget:
    endpoint: str = ""
    method: str = "POST"
    conversation_id: str = ""
    sender_bot_id: str = ""


@dataclass
class IMInboundEvent:
    bot_id: str = ""
    bot_name: str = ""
    conversation: IMConversation = field(default_factory=IMConversation)
    requester: IMRequester = field(default_factory=IMRequester)
    message: IMMessage = field(default_factory=IMMessage)
    context: list[IMContextItem] = field(default_factory=list)
    reply: IMReplyTarget = field(default_factory=IMReplyTarget)


def parse_event(data: Any) -> IMInboundEvent:
    """把 IM 侧请求体解析为内部事件；字段缺失/非法时抛 ValueError(→400)。"""
    if not isinstance(data, dict):
        raise ValueError("请求体必须是 JSON 对象")
    conv_raw = data.get("conversation") or {}
    req_raw = data.get("requester") or {}
    msg_raw = data.get("message") or {}
    reply_raw = data.get("reply") or {}
    if not isinstance(conv_raw, dict) or not isinstance(msg_raw, dict) or not isinstance(reply_raw, dict):
        raise ValueError("conversation/message/reply 必须是对象")

    text = str(msg_raw.get("text") or "").strip()
    if not text:
        raise ValueError("message.text 不能为空")

    mentions = [str(m) for m in (msg_raw.get("mentions") or []) if m]
    reply_body = reply_raw.get("body") if isinstance(reply_raw.get("body"), dict) else {}
    target = reply_body.get("target") if isinstance(reply_body.get("target"), dict) else {}
    endpoint = str(reply_raw.get("endpoint") or "").strip()
    if not endpoint:
        raise ValueError("reply.endpoint 不能为空")
    conversation_id = str(target.get("conversationId") or conv_raw.get("id") or "").strip()
    if not conversation_id:
        raise ValueError("conversation.id 不能为空")

    if not isinstance(req_raw, dict):
        req_raw = {}
    context: list[IMContextItem] = []
    for item in data.get("context") or []:
        if isinstance(item, dict):
            context.append(IMContextItem(
                sender_name=str(item.get("senderName") or ""),
                text=str(item.get("text") or ""),
                created_at=str(item.get("createdAt") or ""),
            ))

    return IMInboundEvent(
        bot_id=str(data.get("botId") or ""),
        bot_name=str(data.get("botName") or ""),
        conversation=IMConversation(
            id=conversation_id,
            type=str(conv_raw.get("type") or "direct"),
            name=str(conv_raw.get("name") or ""),
        ),
        requester=IMRequester(
            user_id=str(req_raw.get("userId") or ""),
            name=str(req_raw.get("name") or ""),
            sso_sub=str(req_raw.get("ssoSub") or ""),
        ),
        message=IMMessage(
            id=str(msg_raw.get("id") or ""),
            seq=int(msg_raw.get("seq") or 0),
            text=text,
            created_at=str(msg_raw.get("createdAt") or ""),
            mentions=mentions,
        ),
        context=context,
        reply=IMReplyTarget(
            endpoint=endpoint,
            method=str(reply_raw.get("method") or "POST").upper(),
            conversation_id=conversation_id,
            sender_bot_id=str(reply_body.get("senderBotId") or (mentions[0] if mentions else "")),
        ),
    )


def _format_time(raw: str) -> str:
    """ISO 时间 → ``YYYY-MM-DD HH:MM``；无法解析时原样返回。"""
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return raw


def build_prompt(event: IMInboundEvent) -> str:
    """把群聊上下文与当前提问拼成有边界感的中文 prompt(保持时间顺序)。"""
    lines = ["以下是公司 IM 里的群聊记录（按时间顺序）："]
    if event.context:
        for item in event.context:
            lines.append(f"[{item.sender_name or '未知'} {_format_time(item.created_at)}] {item.text}")
    else:
        lines.append("（无更早的历史记录）")
    lines.append("")
    lines.append(f"现在 {event.requester.name or '用户'} 问：{event.message.text}")
    return "\n".join(lines)


def compute_signature(secret: str, timestamp: str, body: bytes) -> str:
    """按 IM 侧约定计算 ``sha256=<HMAC-SHA256(timestamp + "." + body)>``。"""
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


def verify_signature(
    secret: str,
    timestamp: str,
    body: bytes,
    signature: str,
    *,
    now: float | None = None,
    tolerance: int = SIGNATURE_TOLERANCE_SECONDS,
) -> bool:
    """校验签名与时间戳窗口；时间戳与当前相差超过 tolerance 秒视为过期。"""
    if not secret or not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return False
    current = time.time() if now is None else now
    if abs(current - ts) > tolerance:
        return False
    expected = compute_signature(secret, timestamp, body)
    return hmac.compare_digest(expected, signature.strip())


class IMIdempotencyStore:
    """内存 LRU 幂等表：保留 10 分钟，容量上限 2000(超限淘汰最旧)。"""

    def __init__(self, ttl_seconds: float = 600.0, capacity: int = 2000):
        self.ttl_seconds = ttl_seconds
        self.capacity = max(1, capacity)
        self._items: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def get(self, key: str) -> str | None:
        if not key:
            return None
        self._prune()
        item = self._items.get(key)
        if item is None:
            return None
        self._items.move_to_end(key)
        return item[0]

    def put(self, key: str, task_id: str) -> None:
        if not key:
            return
        self._prune()
        self._items[key] = (task_id, time.monotonic())
        self._items.move_to_end(key)
        while len(self._items) > self.capacity:
            self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)

    def _prune(self) -> None:
        cutoff = time.monotonic() - self.ttl_seconds
        while self._items:
            _task_id, created_at = next(iter(self._items.values()))
            if created_at >= cutoff:
                break
            self._items.popitem(last=False)


class IMChannelRuntime:
    """注册期返回的运行句柄：受理、受限并发执行、回写均由它负责。"""

    def __init__(self, cfg: IMChannelConfig, agent_provider: Callable[[], Any]):
        self.cfg = cfg
        self._agent_provider = agent_provider
        self.idempotency = IMIdempotencyStore(cfg.idem_ttl_seconds, cfg.idem_capacity)
        self._semaphore = asyncio.Semaphore(max(1, cfg.max_concurrency))
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ #
    #  幂等 / 调度
    # ------------------------------------------------------------------ #

    def find_duplicate(self, key: str) -> str | None:
        return self.idempotency.get(key)

    def remember(self, key: str, task_id: str) -> None:
        self.idempotency.put(key, task_id)

    def spawn(self, event: IMInboundEvent, task_id: str) -> asyncio.Task:
        """后台起一个受限任务；任务集合强引用避免被 GC 提前回收。"""
        task = asyncio.create_task(self.process_event(event, task_id), name=f"im-task-{task_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain(self) -> None:
        """等待当前所有后台任务结束(测试/优雅停机用)。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ------------------------------------------------------------------ #
    #  执行与回写
    # ------------------------------------------------------------------ #

    async def process_event(self, event: IMInboundEvent, task_id: str) -> None:
        """跑一次 agent 并把最终回答写回 IM；失败只记 warning，不向 IM 发错误消息。"""
        logger.info(
            f"[im] 开始处理任务 {task_id}: conversation={event.conversation.id} "
            f"type={event.conversation.type} message={event.message.id}"
        )
        try:
            async with self._semaphore:
                answer = await asyncio.wait_for(self._run_agent(event), timeout=self.cfg.task_timeout)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            # 超时不回写错误消息，避免多群同时 @ 时刷屏
            logger.warning(f"[im] 任务 {task_id} 超时({self.cfg.task_timeout}s)，放弃回写: {event.message.id}")
            return
        except Exception as e:  # noqa: BLE001 — 渠道任务不向上抛，避免后台任务异常刷日志
            logger.warning(f"[im] 任务 {task_id} 执行失败，放弃回写: {e!r}")
            return

        text = (answer or "").strip() or EMPTY_REPLY_TEXT
        try:
            await self.send_reply(event, text)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[im] 任务 {task_id} 回写失败: {e!r}")

    async def _run_agent(self, event: IMInboundEvent) -> str:
        """走既有 MessageRouter/agent 生命周期与限流，不自行 new Agent。"""
        from channels import MessageRouter

        agent = self._agent_provider()
        if agent is None:
            raise RuntimeError("Agent 未初始化")
        router = MessageRouter(agent)
        requester_tag = event.requester.sso_sub or event.requester.user_id or "unknown"
        result = await router.route(
            build_prompt(event),
            channel="im",
            session_id=MessageRouter.format_session_id("im", event.conversation.id),
            user_id=f"im:{requester_tag}",
            user_name=event.requester.name or "IM 用户",
            group_context=event.conversation.type == "group",
        )
        return result if isinstance(result, str) else str(result)

    async def send_reply(self, event: IMInboundEvent, text: str) -> None:
        """POST 回写 IM；鉴权用 ``IM_INBOUND_KEY``，body 结构遵循 IM 侧契约。"""
        payload = {
            "target": {"conversationId": event.reply.conversation_id or event.conversation.id},
            "senderBotId": event.reply.sender_bot_id,
            "type": "text",
            "text": text,
        }
        headers = {
            "Authorization": f"Bearer {self.cfg.inbound_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=self.cfg.reply_timeout) as client:
            response = await client.post(event.reply.endpoint, json=payload, headers=headers)
        if response.status_code >= 400:
            raise RuntimeError(f"IM 回写返回 HTTP {response.status_code}")
        logger.info(
            f"[im] 已回写 conversation={payload['target']['conversationId']} "
            f"status={response.status_code}"
        )


def register_im_routes(
    app: FastAPI,
    agent_provider: Callable[[], Any],
    config: IMChannelConfig | None = None,
) -> IMChannelRuntime:
    """注册 ``POST /im/webhook``；跟随 ``register_webhook_routes`` 的注册方式。"""
    cfg = config or IMChannelConfig.from_env()
    runtime = IMChannelRuntime(cfg, agent_provider)

    @app.post(IM_WEBHOOK_PATH)
    async def im_webhook(request: Request) -> JSONResponse:
        if not cfg.enabled or not cfg.inbound_key:
            return JSONResponse({"error": "IM 通道未启用", "code": 503}, status_code=503)
        if request.headers.get("X-IM-Event", "") != "mention":
            return JSONResponse({"error": "不支持的 X-IM-Event", "code": 400}, status_code=400)

        raw = await request.body()
        if cfg.webhook_secret:
            timestamp = request.headers.get("X-IM-Timestamp", "")
            signature = request.headers.get("X-IM-Signature", "")
            if not verify_signature(cfg.webhook_secret, timestamp, raw, signature):
                logger.warning(f"[im] 签名校验失败: timestamp={timestamp!r}")
                return JSONResponse({"error": "Unauthorized", "code": 401}, status_code=401)
        else:
            logger.warning("[im] IM_WEBHOOK_SECRET 未配置，跳过签名校验(仅限内网部署)")

        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
            event = parse_event(data)
        except (UnicodeDecodeError, ValueError) as e:
            return JSONResponse({"error": f"Invalid payload: {e}", "code": 400}, status_code=400)

        idem_key = request.headers.get("Idempotency-Key", "").strip()
        if not idem_key:
            idem_key = f"{event.message.id}:{event.bot_id}"
        duplicate = runtime.find_duplicate(idem_key)
        if duplicate:
            logger.info(f"[im] 幂等命中，跳过重复任务: key={idem_key}")
            return JSONResponse(
                {"accepted": True, "taskId": duplicate, "duplicate": True}, status_code=200)

        task_id = str(uuid.uuid4())
        runtime.remember(idem_key, task_id)
        runtime.spawn(event, task_id)
        logger.info(f"[im] 已受理任务 {task_id}: conversation={event.conversation.id}")
        return JSONResponse({"accepted": True, "taskId": task_id}, status_code=202)

    if not cfg.inbound_key:
        logger.warning("[im] IM_INBOUND_KEY 未配置，/im/webhook 将返回 503")
    elif not cfg.enabled:
        logger.info("[im] IM_CHANNEL_ENABLED=false，端点已注册但返回 503")
    if cfg.enabled and not cfg.webhook_secret:
        logger.warning("[im] IM_WEBHOOK_SECRET 未配置，不校验签名(仅限内网部署)")
    logger.info(
        f"[im] IM 通道路由已注册: {IM_WEBHOOK_PATH} · 并发上限={cfg.max_concurrency} · "
        f"回写鉴权={'已配置' if cfg.inbound_key else '未配置'}"
    )
    return runtime
