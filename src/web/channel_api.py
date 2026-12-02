"""通用外部通道接口(与主 Web 同端口 8080)。

任何外部系统(公司 IM、钉钉、Slack、业务系统等)都用同一套事件信封:

- ``POST /channels/webhook``  立即返回 202，后台跑 agent，再按 ``reply`` 回调调用方
- ``POST /channels/stream``  同步 SSE 流式返回(start/delta/done/error)

信封只包含通用字段(channel/event/text/context/identity/reply/metadata)，
不含任何某个 IM 的产品字段；差异全部由调用方通过 ``reply`` 与
``reply.bodyTemplate`` 表达。配置走环境变量(见 ``.env.example``):

- ``CHANNEL_WEBHOOK_SECRET``            可选签名密钥(HMAC-SHA256)
- ``CHANNEL_CALLBACK_ALLOWED_HOSTS``    可选回调白名单(逗号分隔 host:port，空=禁止回调)
- ``CHANNELS_ENABLED``                  默认 true；false 时不注册路由
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

logger = logging.getLogger("web.channel_api")

WEBHOOK_PATH = "/channels/webhook"
STREAM_PATH = "/channels/stream"
SIGNATURE_TOLERANCE_SECONDS = 300
MAX_CONTEXT_ITEMS = 100
ANSWER_PLACEHOLDER = "{{answer}}"
EMPTY_REPLY_TEXT = "我没能生成有效回答，请换个问法"
DEFAULT_TASK_TIMEOUT = 300.0
DEFAULT_REPLY_TIMEOUT = 30.0
_STREAM_POLL_SECONDS = 1.0


@dataclass
class ChannelConfig:
    """通用通道运行配置(全部来自环境变量，不落 config/)。"""

    webhook_secret: str = ""
    callback_allowed_hosts: list[str] = field(default_factory=list)
    enabled: bool = True
    max_concurrency: int = 3
    task_timeout: float = DEFAULT_TASK_TIMEOUT
    reply_timeout: float = DEFAULT_REPLY_TIMEOUT
    idem_ttl_seconds: float = 600.0
    idem_capacity: int = 2000

    @classmethod
    def from_env(cls) -> "ChannelConfig":
        return cls(
            webhook_secret=os.environ.get("CHANNEL_WEBHOOK_SECRET", "").strip(),
            callback_allowed_hosts=parse_allowed_hosts(
                os.environ.get("CHANNEL_CALLBACK_ALLOWED_HOSTS", "")
            ),
            enabled=_env_bool(os.environ.get("CHANNELS_ENABLED", ""), True),
        )


def _env_bool(raw: str, default: bool) -> bool:
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return default


def parse_allowed_hosts(raw: str) -> list[str]:
    """``host1:port1,host2:port2`` → 小写列表(空串=关闭回调)。"""
    return [item.strip().lower() for item in (raw or "").split(",") if item.strip()]


# ---------------------------------------------------------------------- #
#  事件信封
# ---------------------------------------------------------------------- #


@dataclass
class ChannelContextItem:
    role: str = ""
    name: str = ""
    content: str = ""
    timestamp: str = ""


@dataclass
class ChannelIdentity:
    user_id: str = ""
    name: str = ""


@dataclass
class ChannelReply:
    mode: str = "none"
    url: str = ""
    method: str = "POST"
    headers: dict[str, str] = field(default_factory=dict)
    body_template: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChannelEvent:
    channel: str = ""
    event: str = ""
    text: str = ""
    context: list[ChannelContextItem] = field(default_factory=list)
    identity: ChannelIdentity = field(default_factory=ChannelIdentity)
    reply: ChannelReply = field(default_factory=ChannelReply)
    metadata: Any = None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def parse_event(data: Any, *, validate_reply: bool = True) -> ChannelEvent:
    """把通用信封解析为内部事件；字段缺失/非法时抛 ValueError(→400)。

    ``validate_reply=False`` 用于流式接口：``reply`` 被忽略，不校验回调字段。
    """
    if not isinstance(data, dict):
        raise ValueError("请求体必须是 JSON 对象")

    text = str(data.get("text") or "").strip()
    if not text:
        raise ValueError("text 不能为空")

    raw_context = data.get("context")
    if raw_context is None:
        raw_context = []
    if not isinstance(raw_context, list):
        raise ValueError("context 必须是数组")
    if len(raw_context) > MAX_CONTEXT_ITEMS:
        raise ValueError(f"context 最多 {MAX_CONTEXT_ITEMS} 条")

    context: list[ChannelContextItem] = []
    for item in raw_context:
        if not isinstance(item, dict):
            raise ValueError("context 的每一项必须是对象")
        context.append(ChannelContextItem(
            role=str(item.get("role") or ""),
            name=str(item.get("name") or ""),
            content=str(item.get("content") or ""),
            timestamp=str(item.get("timestamp") or ""),
        ))

    identity_raw = _as_dict(data.get("identity"))
    reply = ChannelReply()
    if validate_reply:
        reply_raw = _as_dict(data.get("reply"))
        mode = str(reply_raw.get("mode") or "none").strip().lower()
        if mode not in ("callback", "none"):
            raise ValueError("reply.mode 只能是 callback 或 none")
        headers_raw = reply_raw.get("headers") or {}
        if not isinstance(headers_raw, dict):
            raise ValueError("reply.headers 必须是对象")
        body_template_raw = reply_raw.get("bodyTemplate") or {}
        if not isinstance(body_template_raw, dict):
            raise ValueError("reply.bodyTemplate 必须是对象")
        url = str(reply_raw.get("url") or "").strip()
        if mode == "callback" and not url:
            raise ValueError("reply.mode=callback 时 reply.url 不能为空")
        reply = ChannelReply(
            mode=mode,
            url=url,
            method=str(reply_raw.get("method") or "POST").upper(),
            headers={str(k): str(v) for k, v in headers_raw.items()},
            body_template=body_template_raw,
        )

    return ChannelEvent(
        channel=str(data.get("channel") or "").strip(),
        event=str(data.get("event") or "").strip(),
        text=text,
        context=context,
        identity=ChannelIdentity(
            user_id=str(identity_raw.get("userId") or ""),
            name=str(identity_raw.get("name") or ""),
        ),
        reply=reply,
        metadata=data.get("metadata"),
    )


def _format_time(raw: str) -> str:
    """ISO 时间 → ``YYYY-MM-DD HH:MM``；无法解析时原样返回。"""
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return raw


def build_prompt(event: ChannelEvent) -> str:
    """把通用上下文与当前提问拼成有边界感的中文 prompt(保持时间顺序)。"""
    channel = event.channel or "外部系统"
    lines = [f"以下是{channel}提供的上下文记录（按时间顺序）："]
    if event.context:
        for item in event.context:
            who = item.name or item.role or "未知"
            lines.append(f"[{who} {_format_time(item.timestamp)}] {item.content}")
    else:
        lines.append("（无更早的上下文记录）")
    lines.append("")
    lines.append(f"现在 {event.identity.name or '用户'} 问：{event.text}")
    return "\n".join(lines)


# ---------------------------------------------------------------------- #
#  签名 / 幂等 / 回调白名单
# ---------------------------------------------------------------------- #


def compute_signature(secret: str, timestamp: str, body: bytes) -> str:
    """``sha256=<HMAC-SHA256(timestamp + "." + body)>``。"""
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


class ChannelIdempotencyStore:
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


def host_allowed(url: str, allowed_hosts: list[str]) -> bool:
    """回调 URL 的 host:port 是否命中白名单(白名单空 = 一律不回调)。"""
    if not allowed_hosts or not url:
        return False
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        host = parts.hostname.lower()
        port = parts.port
    except ValueError:
        return False
    netloc = parts.netloc.lower()
    hostport = f"{host}:{port}" if port else host
    for allowed in allowed_hosts:
        entry = allowed.strip().lower()
        if not entry:
            continue
        if entry in (netloc, hostport):
            return True
        # 白名单只写 host 时允许任意端口
        if ":" not in entry and entry == host:
            return True
    return False


def render_body_template(template: dict[str, Any], answer: str) -> dict[str, Any]:
    """把 ``{{answer}}`` 渲染成 agent 的回答。

    在序列化后的 JSON 文本上做替换，并用 ``json.dumps(answer)`` 的转义片段，
    因此回答里带引号/换行/反斜杠/中文都不会破坏 JSON；其它字段原样透传。
    """
    raw = json.dumps(template, ensure_ascii=False)
    escaped = json.dumps(answer, ensure_ascii=False)[1:-1]
    return json.loads(raw.replace(ANSWER_PLACEHOLDER, escaped))


# ---------------------------------------------------------------------- #
#  SSE
# ---------------------------------------------------------------------- #


def format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------------- #
#  运行时
# ---------------------------------------------------------------------- #


class ChannelRuntime:
    """注册期返回的运行句柄：受理、受限并发执行、回调、流式均由它负责。"""

    def __init__(self, cfg: ChannelConfig, agent_provider: Callable[[], Any]):
        self.cfg = cfg
        self._agent_provider = agent_provider
        self.idempotency = ChannelIdempotencyStore(cfg.idem_ttl_seconds, cfg.idem_capacity)
        self._semaphore = asyncio.Semaphore(max(1, cfg.max_concurrency))
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ #
    #  幂等 / 调度
    # ------------------------------------------------------------------ #

    def find_duplicate(self, key: str) -> str | None:
        return self.idempotency.get(key)

    def remember(self, key: str, task_id: str) -> None:
        self.idempotency.put(key, task_id)

    def spawn(self, event: ChannelEvent, task_id: str) -> asyncio.Task:
        """后台起一个受限任务；任务集合强引用避免被 GC 提前回收。"""
        task = asyncio.create_task(self.process_event(event, task_id), name=f"channel-task-{task_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain(self) -> None:
        """等待当前所有后台任务结束(测试/优雅停机用)。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def callback_allowed(self, event: ChannelEvent) -> bool:
        return event.reply.mode == "callback" and host_allowed(
            event.reply.url, self.cfg.callback_allowed_hosts
        )

    # ------------------------------------------------------------------ #
    #  非流式：执行 + 回调
    # ------------------------------------------------------------------ #

    async def process_event(self, event: ChannelEvent, task_id: str) -> None:
        """跑一次 agent；失败只记 warning，不向调用方发任何错误消息。"""
        logger.info(
            f"[channels] 开始处理任务 {task_id}: channel={event.channel} "
            f"event={event.event} user={event.identity.user_id}"
        )
        try:
            async with self._semaphore:
                answer = await asyncio.wait_for(
                    self._run_agent(event), timeout=self.cfg.task_timeout
                )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logger.warning(
                f"[channels] 任务 {task_id} 超时({self.cfg.task_timeout}s)，放弃回调"
            )
            return
        except Exception as e:  # noqa: BLE001 — 渠道任务不向上抛，避免后台异常刷日志
            logger.warning(f"[channels] 任务 {task_id} 执行失败，放弃回调: {e!r}")
            return

        if event.reply.mode != "callback":
            logger.info(f"[channels] 任务 {task_id} 完成(reply.mode=none，无需回调)")
            return
        if not self.callback_allowed(event):
            logger.warning(
                f"[channels] 任务 {task_id} 回调地址不在白名单，跳过回调: {event.reply.url!r}"
            )
            return

        text = (answer or "").strip() or EMPTY_REPLY_TEXT
        try:
            await self.send_callback(event, text)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[channels] 任务 {task_id} 回调失败: {e!r}")

    async def _run_agent(self, event: ChannelEvent) -> str:
        """走既有 MessageRouter/agent 生命周期与限流，不自行 new Agent。"""
        from channels import MessageRouter

        agent = self._agent_provider()
        if agent is None:
            raise RuntimeError("Agent 未初始化")
        router = MessageRouter(agent)
        channel = event.channel or "channel"
        session_key = event.identity.user_id or "anonymous"
        result = await router.route(
            build_prompt(event),
            channel=channel,
            session_id=MessageRouter.format_session_id(channel, session_key),
            user_id=f"{channel}:{session_key}",
            user_name=event.identity.name or "外部用户",
            group_context=False,
        )
        return result if isinstance(result, str) else str(result)

    async def send_callback(self, event: ChannelEvent, text: str) -> None:
        """按 ``reply`` 渲染并 POST 回调；鉴权头由调用方在 ``reply.headers`` 给出。"""
        template = event.reply.body_template or {"text": ANSWER_PLACEHOLDER}
        payload = render_body_template(template, text)
        headers = dict(event.reply.headers)
        headers.setdefault("Content-Type", "application/json")
        async with httpx.AsyncClient(timeout=self.cfg.reply_timeout) as client:
            response = await client.request(
                event.reply.method or "POST",
                event.reply.url,
                json=payload,
                headers=headers,
            )
        if response.status_code >= 400:
            raise RuntimeError(f"回调返回 HTTP {response.status_code}")
        logger.info(f"[channels] 已回调 {event.reply.url} status={response.status_code}")

    # ------------------------------------------------------------------ #
    #  流式：SSE（复用 agent hooks 的增量事件，不另造流式引擎）
    # ------------------------------------------------------------------ #

    async def _stream_agent(
        self,
        event: ChannelEvent,
        run_id: str,
        emit: Callable[[str], Awaitable[None]],
    ) -> str:
        """跑一次 agent，并把 CHAT_EVENT 的 token 通过 ``emit`` 实时吐出。"""
        from channels import MessageRouter
        from hooks import HookEvent

        agent = self._agent_provider()
        if agent is None:
            raise RuntimeError("Agent 未初始化")
        hooks = getattr(agent, "hooks", None)
        chunks: list[str] = []

        async def chat_handler(ctx) -> None:
            # content 是思考过程(reasoning)，不计入回答；token 才是正文增量
            if ctx.content:
                return
            if ctx.token:
                chunks.append(ctx.token)
                await emit(ctx.token)

        if hooks is not None:
            hooks.register(HookEvent.CHAT_EVENT, chat_handler, run_id=run_id)
        try:
            router = MessageRouter(agent)
            channel = event.channel or "channel"
            session_key = event.identity.user_id or "anonymous"
            result = await router.route(
                build_prompt(event),
                channel=channel,
                session_id=MessageRouter.format_session_id(channel, session_key),
                user_id=f"{channel}:{session_key}",
                user_name=event.identity.name or "外部用户",
                group_context=False,
                run_id=run_id,
            )
            text = result if isinstance(result, str) else str(result)
            return "".join(chunks) or text
        finally:
            if hooks is not None:
                hooks.unregister(HookEvent.CHAT_EVENT, chat_handler)

    async def stream_events(
        self, request: Request, event: ChannelEvent, task_id: str
    ) -> AsyncIterator[str]:
        """SSE 事件序列：start → delta(≥0) → done | error；断开即取消 run。"""
        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        run_id = uuid.uuid4().hex
        chunks: list[str] = []

        async def emit(chunk: str) -> None:
            if chunk:
                chunks.append(chunk)
                await queue.put(("delta", chunk))

        async def runner() -> None:
            try:
                answer = await self._stream_agent(event, run_id, emit)
                await queue.put(("done", "".join(chunks) or (answer or "")))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                await queue.put(("error", str(e)))

        agent_task = asyncio.create_task(runner(), name=f"channel-stream-{task_id}")
        try:
            yield format_sse("start", {"taskId": task_id})
            while True:
                if await request.is_disconnected():
                    logger.info(f"[channels] 客户端断开，取消流式任务 {task_id}")
                    break
                try:
                    kind, payload = await asyncio.wait_for(
                        queue.get(), timeout=_STREAM_POLL_SECONDS
                    )
                except asyncio.TimeoutError:
                    continue
                if kind == "delta":
                    yield format_sse("delta", {"text": payload})
                elif kind == "done":
                    yield format_sse("done", {"text": payload})
                    break
                else:
                    yield format_sse("error", {"message": f"执行失败：{payload}"})
                    break
        finally:
            if not agent_task.done():
                agent_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await agent_task


# ---------------------------------------------------------------------- #
#  路由注册
# ---------------------------------------------------------------------- #


def register_channel_routes(
    app: FastAPI,
    agent_provider: Callable[[], Any],
    config: ChannelConfig | None = None,
) -> ChannelRuntime | None:
    """注册 ``POST /channels/webhook`` 与 ``POST /channels/stream``。

    ``CHANNELS_ENABLED=false`` 时不注册任何路由(请求 404)。签名与时间戳校验对
    两个端点一致；``reply`` 只在 webhook 后台模式使用，stream 模式忽略。
    """
    cfg = config or ChannelConfig.from_env()
    runtime = ChannelRuntime(cfg, agent_provider)
    if not cfg.enabled:
        logger.info("[channels] CHANNELS_ENABLED=false，跳过注册 /channels/*")
        return runtime

    async def _read_event(
        request: Request, *, allow_callback: bool
    ) -> tuple[ChannelEvent | None, JSONResponse | None]:
        raw = await request.body()
        if cfg.webhook_secret:
            timestamp = request.headers.get("X-Channel-Timestamp", "")
            signature = request.headers.get("X-Channel-Signature", "")
            if not verify_signature(cfg.webhook_secret, timestamp, raw, signature):
                logger.warning(f"[channels] 签名校验失败: timestamp={timestamp!r}")
                return None, JSONResponse({"error": "Unauthorized", "code": 401}, status_code=401)
        else:
            logger.warning(
                "[channels] CHANNEL_WEBHOOK_SECRET 未配置，跳过签名校验(仅限内网部署)"
            )

        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
            event = parse_event(data, validate_reply=allow_callback)
        except (UnicodeDecodeError, ValueError) as e:
            return None, JSONResponse(
                {"error": f"Invalid payload: {e}", "code": 400}, status_code=400
            )

        if allow_callback and event.reply.mode == "callback" and not cfg.callback_allowed_hosts:
            return None, JSONResponse(
                {"error": "回调功能未启用(CHANNEL_CALLBACK_ALLOWED_HOSTS 为空)", "code": 400},
                status_code=400,
            )
        return event, None

    @app.post(WEBHOOK_PATH)
    async def channel_webhook(request: Request) -> JSONResponse:
        event, error = await _read_event(request, allow_callback=True)
        if error is not None:
            return error
        assert event is not None

        idem_key = request.headers.get("Idempotency-Key", "").strip()
        duplicate = runtime.find_duplicate(idem_key)
        if duplicate:
            logger.info(f"[channels] 幂等命中，跳过重复任务: key={idem_key}")
            return JSONResponse(
                {"accepted": True, "taskId": duplicate, "duplicate": True}, status_code=200
            )

        task_id = str(uuid.uuid4())
        runtime.remember(idem_key, task_id)
        runtime.spawn(event, task_id)
        logger.info(f"[channels] 已受理任务 {task_id}: channel={event.channel}")
        return JSONResponse({"accepted": True, "taskId": task_id}, status_code=202)

    @app.post(STREAM_PATH)
    async def channel_stream(request: Request):
        event, error = await _read_event(request, allow_callback=False)
        if error is not None:
            return error
        assert event is not None
        task_id = str(uuid.uuid4())
        logger.info(f"[channels] 开始流式任务 {task_id}: channel={event.channel}")
        return StreamingResponse(
            runtime.stream_events(request, event, task_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    if not cfg.webhook_secret:
        logger.warning(
            "[channels] CHANNEL_WEBHOOK_SECRET 未配置，不校验签名(仅限内网部署)"
        )
    logger.info(
        f"[channels] 通道路由已注册: {WEBHOOK_PATH} / {STREAM_PATH} · "
        f"并发上限={cfg.max_concurrency} · "
        f"回调白名单={'已配置' if cfg.callback_allowed_hosts else '未配置(禁止回调)'}"
    )
    return runtime
