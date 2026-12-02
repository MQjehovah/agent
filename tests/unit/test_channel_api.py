"""通用外部通道接口测试。

覆盖: 信封解析/context 顺序/metadata 原样、prompt 拼接、bodyTemplate 渲染
({{answer}} 的 JSON 转义)、回调白名单、HMAC 签名与时间戳、幂等、失败静默、
受限并发、SSE 事件序列与客户端断开取消。
不调用真实 LLM/网络(执行入口与 httpx 均 mock)。
"""
import asyncio
import json
import logging
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from web import channel_api  # noqa: E402


class _FakeAgent:
    def __init__(self, answer: str = "回答内容"):
        self.answer = answer
        self.client = SimpleNamespace(model="test-model")

    async def run(self, content, **kwargs):
        return SimpleNamespace(result=self.answer)


class _FailingAgent:
    def __init__(self):
        self.client = SimpleNamespace(model="test-model")

    async def run(self, content, **kwargs):
        raise RuntimeError("LLM 调用失败")


class _FakeResponse:
    status_code = 200


class _FakeAsyncClient:
    """httpx.AsyncClient 替身：记录 method/url/headers/body。"""

    instances: list["_FakeAsyncClient"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls: list[dict] = []
        _FakeAsyncClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return _FakeResponse()


class _FakeRequest:
    """request.is_disconnected() 替身；可传 bool 或按调用顺序返回的 bool 列表。"""

    def __init__(self, disconnected: bool | list[bool] = False):
        self.sequence = list(disconnected) if isinstance(disconnected, list) else None
        self.disconnected = bool(disconnected)

    async def is_disconnected(self) -> bool:
        if self.sequence is not None:
            return self.sequence.pop(0) if self.sequence else True
        return self.disconnected


def _cfg(**overrides) -> channel_api.ChannelConfig:
    cfg = channel_api.ChannelConfig(enabled=True)
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _payload(
    text: str = "上周这个群讨论了什么",
    context: list[dict] | None = None,
    reply: dict | None = None,
    metadata: dict | None = None,
) -> dict:
    if context is None:
        context = [
            {"role": "user", "name": "李四", "content": "先对齐需求",
             "timestamp": "2026-12-01T14:32:00+08:00"},
            {"role": "user", "name": "张三", "content": "下周一发版",
             "timestamp": "2026-12-01T14:35:00+08:00"},
        ]
    if reply is None:
        reply = {"mode": "none"}
    if metadata is None:
        metadata = {"tenant": "demo", "nested": {"seq": 12}}
    return {
        "channel": "im",
        "event": "mention",
        "text": text,
        "context": context,
        "identity": {"userId": "user-uuid", "name": "张三"},
        "reply": reply,
        "metadata": metadata,
    }


def _callback_reply(
    url: str = "https://ai.xzrobot.com/im/api/inbound/messages",
) -> dict:
    return {
        "mode": "callback",
        "url": url,
        "method": "POST",
        "headers": {"Authorization": "Bearer caller-token"},
        "bodyTemplate": {
            "target": {"conversationId": "conv-1"},
            "senderBotId": "bot-uuid",
            "type": "text",
            "text": "{{answer}}",
        },
    }


def _headers(
    body: bytes,
    secret: str = "",
    idem_key: str = "event-1",
    timestamp: int | None = None,
) -> dict:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    headers = {
        "Content-Type": "application/json",
        "X-Channel-Timestamp": ts,
        "Idempotency-Key": idem_key,
    }
    if secret:
        headers["X-Channel-Signature"] = channel_api.compute_signature(secret, ts, body)
    return headers


def _make_app(cfg: channel_api.ChannelConfig | None = None, agent=None):
    app = FastAPI()
    runtime = channel_api.register_channel_routes(
        app, lambda: agent or _FakeAgent(), config=cfg or _cfg()
    )
    return app, runtime


# ---------------------------------------------------------------------- #
#  信封解析
# ---------------------------------------------------------------------- #


def test_parse_event_keeps_context_order_and_metadata():
    metadata = {"tenant": "demo", "nested": {"seq": 12}}
    event = channel_api.parse_event(_payload(metadata=metadata))
    prompt = channel_api.build_prompt(event)

    assert prompt.index("[李四 2026-12-01 14:32] 先对齐需求") < \
        prompt.index("[张三 2026-12-01 14:35] 下周一发版")
    assert "现在 张三 问：上周这个群讨论了什么" in prompt
    assert event.context[0].content == "先对齐需求"
    assert event.identity.user_id == "user-uuid"
    # metadata 原样保留，不解析、不改写
    assert event.metadata == metadata


def test_parse_event_rejects_empty_text_and_too_many_context_items():
    with pytest.raises(ValueError, match="text"):
        channel_api.parse_event(_payload(text="   "))
    too_many = [{"content": "x"} for _ in range(channel_api.MAX_CONTEXT_ITEMS + 1)]
    with pytest.raises(ValueError, match="context"):
        channel_api.parse_event(_payload(context=too_many))
    with pytest.raises(ValueError, match="reply.mode"):
        channel_api.parse_event(_payload(reply={"mode": "other"}))
    # 流式接口忽略 reply：非法回调字段不影响解析
    stream_event = channel_api.parse_event(
        _payload(reply={"mode": "other", "url": ""}), validate_reply=False
    )
    assert stream_event.reply.mode == "none"


# ---------------------------------------------------------------------- #
#  bodyTemplate 渲染
# ---------------------------------------------------------------------- #


def test_render_body_template_replaces_answer_with_json_escaping():
    answer = '他说"你好"\n第二行\\路径'
    template = {
        "target": {"conversationId": "conv-1"},
        "senderBotId": "bot-uuid",
        "type": "text",
        "text": "回答：{{answer}}",
        "nested": {"keep": 1},
    }

    body = channel_api.render_body_template(template, answer)

    assert body["text"] == f"回答：{answer}"
    assert body["target"] == {"conversationId": "conv-1"}
    assert body["senderBotId"] == "bot-uuid"
    assert body["type"] == "text"
    assert body["nested"] == {"keep": 1}
    # 渲染结果必须是合法 JSON（引号/换行/中文都不能破坏结构）
    json.loads(json.dumps(body, ensure_ascii=False))


# ---------------------------------------------------------------------- #
#  回调白名单
# ---------------------------------------------------------------------- #


def test_callback_mode_gets_400_when_allowlist_empty():
    app, runtime = _make_app(_cfg(callback_allowed_hosts=[]))
    runtime.spawn = MagicMock()
    client = TestClient(app)
    body = json.dumps(_payload(reply=_callback_reply())).encode("utf-8")

    resp = client.post("/channels/webhook", content=body, headers=_headers(body))

    assert resp.status_code == 400
    assert runtime.spawn.call_count == 0


async def test_callback_host_not_allowed_skips_callback_and_warns(monkeypatch, caplog):
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(channel_api.httpx, "AsyncClient", _FakeAsyncClient)
    runtime = channel_api.ChannelRuntime(
        _cfg(callback_allowed_hosts=["other.example.com"]), lambda: _FakeAgent()
    )
    event = channel_api.parse_event(_payload(reply=_callback_reply()))

    with caplog.at_level(logging.WARNING, logger="web.channel_api"):
        await runtime.process_event(event, "task-host")

    assert _FakeAsyncClient.instances == []
    assert "不在白名单" in caplog.text


# ---------------------------------------------------------------------- #
#  签名与时间戳
# ---------------------------------------------------------------------- #


def test_webhook_accepts_valid_signature_and_returns_202():
    app, runtime = _make_app(_cfg(webhook_secret="secret"))
    runtime.spawn = MagicMock()
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")

    resp = client.post("/channels/webhook", content=body, headers=_headers(body, secret="secret"))

    assert resp.status_code == 202
    assert resp.json()["accepted"] is True
    assert resp.json()["taskId"]
    assert runtime.spawn.call_count == 1


def test_webhook_rejects_bad_and_expired_signature():
    app, runtime = _make_app(_cfg(webhook_secret="secret"))
    runtime.spawn = MagicMock()
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")

    bad = _headers(body, secret="secret")
    bad["X-Channel-Signature"] = "sha256=deadbeef"
    assert client.post("/channels/webhook", content=body, headers=bad).status_code == 401

    old_ts = int(time.time()) - 301
    expired = _headers(body, secret="secret", timestamp=old_ts)
    assert client.post("/channels/webhook", content=body, headers=expired).status_code == 401

    missing_ts = _headers(body, secret="secret")
    missing_ts.pop("X-Channel-Timestamp")
    assert client.post("/channels/webhook", content=body, headers=missing_ts).status_code == 401
    assert runtime.spawn.call_count == 0


def test_webhook_allows_without_secret_but_logs_warning(caplog):
    app, runtime = _make_app(_cfg())
    runtime.spawn = MagicMock()
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")

    with caplog.at_level(logging.WARNING, logger="web.channel_api"):
        resp = client.post("/channels/webhook", content=body, headers=_headers(body))

    assert resp.status_code == 202
    assert "CHANNEL_WEBHOOK_SECRET" in caplog.text


# ---------------------------------------------------------------------- #
#  幂等 / 注册开关
# ---------------------------------------------------------------------- #


def test_webhook_idempotency_executes_once():
    app, runtime = _make_app()
    runtime.spawn = MagicMock()
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")
    headers = _headers(body)

    first = client.post("/channels/webhook", content=body, headers=headers)
    second = client.post("/channels/webhook", content=body, headers=headers)

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["taskId"] == first.json()["taskId"]
    assert runtime.spawn.call_count == 1


def test_channels_disabled_registers_no_routes():
    app, _runtime = _make_app(_cfg(enabled=False))
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")

    assert client.post("/channels/webhook", content=body, headers=_headers(body)).status_code == 404
    assert client.post("/channels/stream", content=body, headers=_headers(body)).status_code == 404


# ---------------------------------------------------------------------- #
#  回调发送 / 失败策略 / 并发
# ---------------------------------------------------------------------- #


async def test_callback_posts_rendered_body_with_caller_headers(monkeypatch):
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(channel_api.httpx, "AsyncClient", _FakeAsyncClient)
    runtime = channel_api.ChannelRuntime(
        _cfg(callback_allowed_hosts=["ai.xzrobot.com"]),
        lambda: _FakeAgent('最终"回答"\n第二行'),
    )
    event = channel_api.parse_event(_payload(reply=_callback_reply()))

    await runtime.process_event(event, "task-reply")

    assert len(_FakeAsyncClient.instances) == 1
    call = _FakeAsyncClient.instances[0].calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://ai.xzrobot.com/im/api/inbound/messages"
    # 回写鉴权由调用方在 reply.headers 提供，Agent 不自行拼 Bearer
    assert call["headers"]["Authorization"] == "Bearer caller-token"
    assert call["json"] == {
        "target": {"conversationId": "conv-1"},
        "senderBotId": "bot-uuid",
        "type": "text",
        "text": '最终"回答"\n第二行',
    }


async def test_empty_answer_sends_fallback_text(monkeypatch):
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(channel_api.httpx, "AsyncClient", _FakeAsyncClient)
    runtime = channel_api.ChannelRuntime(
        _cfg(callback_allowed_hosts=["ai.xzrobot.com"]), lambda: _FakeAgent("   ")
    )
    event = channel_api.parse_event(_payload(reply=_callback_reply()))

    await runtime.process_event(event, "task-empty")

    assert _FakeAsyncClient.instances[0].calls[0]["json"]["text"] == \
        channel_api.EMPTY_REPLY_TEXT


async def test_agent_failure_sends_nothing_and_logs_warning(monkeypatch, caplog):
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(channel_api.httpx, "AsyncClient", _FakeAsyncClient)
    runtime = channel_api.ChannelRuntime(
        _cfg(callback_allowed_hosts=["ai.xzrobot.com"]), lambda: _FailingAgent()
    )
    event = channel_api.parse_event(_payload(reply=_callback_reply()))

    with caplog.at_level(logging.WARNING, logger="web.channel_api"):
        await runtime.process_event(event, "task-fail")

    # 失败不向调用方发任何消息，避免刷屏
    assert _FakeAsyncClient.instances == []
    assert "执行失败" in caplog.text


async def test_processing_limits_agent_concurrency_to_three():
    active = 0
    peak = 0

    runtime = channel_api.ChannelRuntime(_cfg(max_concurrency=3), lambda: _FakeAgent())
    runtime.send_callback = AsyncMock()

    async def _slow_run(event):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return "ok"

    runtime._run_agent = _slow_run
    events = [
        channel_api.parse_event(_payload(metadata={"seq": idx})) for idx in range(7)
    ]

    await asyncio.gather(*(runtime.process_event(ev, f"t-{i}") for i, ev in enumerate(events)))

    assert peak == 3


# ---------------------------------------------------------------------- #
#  SSE
# ---------------------------------------------------------------------- #


def _parse_sse(chunks: list[str]) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in chunks:
        name = ""
        data: dict = {}
        for line in block.strip().splitlines():
            if line.startswith("event: "):
                name = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        if name:
            events.append((name, data))
    return events


async def test_stream_emits_start_delta_done_with_concatenated_text():
    runtime = channel_api.ChannelRuntime(_cfg(), lambda: _FakeAgent())

    async def _fake_stream(event, run_id, emit):
        await emit("你")
        await emit("好")
        return "你好"

    runtime._stream_agent = _fake_stream
    event = channel_api.parse_event(_payload())

    chunks = [c async for c in runtime.stream_events(_FakeRequest(), event, "task-sse")]
    events = _parse_sse(chunks)

    assert [name for name, _ in events] == ["start", "delta", "delta", "done"]
    assert events[0][1]["taskId"] == "task-sse"
    deltas = "".join(data["text"] for name, data in events if name == "delta")
    assert deltas == "你好"
    assert events[-1][1]["text"] == deltas


async def test_stream_error_emits_chinese_error_event():
    runtime = channel_api.ChannelRuntime(_cfg(), lambda: _FakeAgent())

    async def _failing_stream(event, run_id, emit):
        raise RuntimeError("模型不可用")

    runtime._stream_agent = _failing_stream
    event = channel_api.parse_event(_payload())

    chunks = [c async for c in runtime.stream_events(_FakeRequest(), event, "task-err")]
    events = _parse_sse(chunks)

    assert [name for name, _ in events] == ["start", "error"]
    assert "执行失败" in events[-1][1]["message"]


async def test_stream_client_disconnect_cancels_run():
    runtime = channel_api.ChannelRuntime(_cfg(), lambda: _FakeAgent())
    cancelled = asyncio.Event()

    async def _long_stream(event, run_id, emit):
        try:
            await emit("处理中")
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return ""

    runtime._stream_agent = _long_stream
    event = channel_api.parse_event(_payload())
    # 首轮未断开(让 run 真正启动)，拿到 delta 后下一轮判定为断开
    request = _FakeRequest(disconnected=[False, True])
    gen = runtime.stream_events(request, event, "task-disconnect")

    first = await gen.__anext__()
    assert "event: start" in first
    second = await gen.__anext__()
    assert "event: delta" in second
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()

    assert cancelled.is_set()
