"""公司 IM 通道适配器测试。

覆盖: 请求体解析/ prompt 顺序、HMAC 签名与时间戳窗口、未配置 secret 放行并告警、
幂等去重、回写 URL/鉴权/body、agent 失败静默(不回错误消息)、受限并发。
不调用真实 LLM/网络(httpx 与执行入口均 mock)。
"""
import asyncio
import json
import logging
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from web import im_channel  # noqa: E402


class _FakeAgent:
    def __init__(self, answer: str = "回答内容"):
        self.answer = answer
        self.client = SimpleNamespace(model="test-model")
        self.calls: list[dict] = []

    async def run(self, content, **kwargs):
        self.calls.append({"content": content, **kwargs})
        return SimpleNamespace(result=self.answer)


class _FailingAgent:
    def __init__(self):
        self.client = SimpleNamespace(model="test-model")

    async def run(self, content, **kwargs):
        raise RuntimeError("LLM 调用失败")


class _FakeResponse:
    status_code = 200


class _FakeAsyncClient:
    """httpx.AsyncClient 替身：记录 URL/headers/body。"""

    instances: list["_FakeAsyncClient"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.posts: list[dict] = []
        _FakeAsyncClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        self.posts.append({"url": url, **kwargs})
        return _FakeResponse()


def _cfg(**overrides) -> im_channel.IMChannelConfig:
    cfg = im_channel.IMChannelConfig(inbound_key="app-key", enabled=True)
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _payload(
    text: str = "上周这个群讨论了什么",
    conversation_type: str = "group",
    context: list[dict] | None = None,
) -> dict:
    if context is None:
        context = [
            {"senderName": "李四", "text": "先对齐需求", "createdAt": "2026-12-01T14:32:00+08:00"},
            {"senderName": "张三", "text": "下周一发版", "createdAt": "2026-12-01T14:35:00+08:00"},
        ]
    return {
        "type": "mention",
        "botId": "bot-uuid",
        "botName": "小助手",
        "conversation": {"id": "conv-1", "type": conversation_type, "name": "研发群"},
        "requester": {"userId": "user-uuid", "name": "张三", "ssoSub": "202202100024"},
        "message": {
            "id": "msg-1", "seq": 12, "text": text,
            "createdAt": "2026-12-01T14:36:00+08:00", "mentions": ["bot-user-1"],
        },
        "context": context,
        "reply": {
            "endpoint": "https://ai.xzrobot.com/im/api/inbound/messages",
            "method": "POST",
            "body": {
                "target": {"conversationId": "conv-1"},
                "senderBotId": "bot-user-1",
            },
        },
    }


def _headers(body: bytes, secret: str = "", idem_key: str = "msg-1:bot-uuid", timestamp: int | None = None) -> dict:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    headers = {
        "Content-Type": "application/json",
        "X-IM-Event": "mention",
        "X-IM-Timestamp": ts,
        "Idempotency-Key": idem_key,
    }
    if secret:
        headers["X-IM-Signature"] = im_channel.compute_signature(secret, ts, body)
    return headers


def _make_app(cfg: im_channel.IMChannelConfig | None = None, agent=None):
    app = FastAPI()
    runtime = im_channel.register_im_routes(app, lambda: agent or _FakeAgent(), config=cfg or _cfg())
    return app, runtime


def test_im_parse_event_and_prompt_keep_context_order():
    """context 顺序保留，message.text 作为当前提问进入 prompt。"""
    event = im_channel.parse_event(_payload())
    prompt = im_channel.build_prompt(event)

    assert prompt.index("[李四 2026-12-01 14:32] 先对齐需求") < prompt.index("[张三 2026-12-01 14:35] 下周一发版")
    assert "现在 张三 问：上周这个群讨论了什么" in prompt
    assert event.requester.sso_sub == "202202100024"
    assert event.reply.sender_bot_id == "bot-user-1"


def test_im_signature_accepts_valid_and_rejects_bad_or_expired():
    body = b'{"a":1}'
    ts = str(int(time.time()))
    signature = im_channel.compute_signature("secret", ts, body)

    assert im_channel.verify_signature("secret", ts, body, signature)
    assert not im_channel.verify_signature("secret", ts, body, "sha256=deadbeef")
    assert not im_channel.verify_signature("secret", ts, b'{"a":2}', signature)
    # 超过 300 秒 → 过期
    assert not im_channel.verify_signature("secret", str(int(time.time()) - 301), body, signature)
    assert not im_channel.verify_signature("secret", "not-a-number", body, signature)


def test_im_webhook_accepts_valid_signature_and_returns_202(monkeypatch):
    app, runtime = _make_app(_cfg(webhook_secret="secret"))
    runtime.spawn = MagicMock()
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")

    resp = client.post("/im/webhook", content=body, headers=_headers(body, secret="secret"))

    assert resp.status_code == 202
    data = resp.json()
    assert data["accepted"] is True
    assert data["taskId"]
    assert runtime.spawn.call_count == 1


def test_im_webhook_rejects_bad_and_expired_signature():
    app, runtime = _make_app(_cfg(webhook_secret="secret"))
    runtime.spawn = MagicMock()
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")

    bad_headers = _headers(body)
    bad_headers["X-IM-Signature"] = "sha256=deadbeef"
    assert client.post("/im/webhook", content=body, headers=bad_headers).status_code == 401

    old_ts = int(time.time()) - 301
    assert client.post(
        "/im/webhook", content=body, headers=_headers(body, secret="secret", timestamp=old_ts),
    ).status_code == 401

    # 无时间戳
    missing_ts = _headers(body, secret="secret")
    missing_ts.pop("X-IM-Timestamp")
    assert client.post("/im/webhook", content=body, headers=missing_ts).status_code == 401
    assert runtime.spawn.call_count == 0


def test_im_webhook_allows_without_secret_but_logs_warning(caplog):
    app, runtime = _make_app(_cfg())
    runtime.spawn = MagicMock()
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")

    with caplog.at_level(logging.WARNING, logger="web.im_channel"):
        resp = client.post("/im/webhook", content=body, headers=_headers(body))

    assert resp.status_code == 202
    assert "IM_WEBHOOK_SECRET" in caplog.text


def test_im_webhook_idempotency_executes_once():
    app, runtime = _make_app()
    runtime.spawn = MagicMock()
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")
    headers = _headers(body)

    first = client.post("/im/webhook", content=body, headers=headers)
    second = client.post("/im/webhook", content=body, headers=headers)

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["taskId"] == first.json()["taskId"]
    assert runtime.spawn.call_count == 1


def test_im_webhook_returns_503_when_not_configured():
    app, _runtime = _make_app(im_channel.IMChannelConfig(enabled=False))
    client = TestClient(app)
    body = json.dumps(_payload()).encode("utf-8")

    resp = client.post("/im/webhook", content=body, headers=_headers(body))
    assert resp.status_code == 503


async def test_im_reply_posts_to_reply_endpoint_with_auth_and_body(monkeypatch):
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(im_channel.httpx, "AsyncClient", _FakeAsyncClient)
    runtime = im_channel.IMChannelRuntime(_cfg(inbound_key="app-key"), lambda: _FakeAgent("最终回答"))
    event = im_channel.parse_event(_payload())

    await runtime.process_event(event, "task-1")

    assert len(_FakeAsyncClient.instances) == 1
    posts = _FakeAsyncClient.instances[0].posts
    assert len(posts) == 1
    call = posts[0]
    assert call["url"] == "https://ai.xzrobot.com/im/api/inbound/messages"
    assert call["headers"]["Authorization"] == "Bearer app-key"
    assert call["json"] == {
        "target": {"conversationId": "conv-1"},
        "senderBotId": "bot-user-1",
        "type": "text",
        "text": "最终回答",
    }


async def test_im_empty_answer_sends_fallback_text(monkeypatch):
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(im_channel.httpx, "AsyncClient", _FakeAsyncClient)
    runtime = im_channel.IMChannelRuntime(_cfg(), lambda: _FakeAgent("   "))
    event = im_channel.parse_event(_payload())

    await runtime.process_event(event, "task-empty")

    assert _FakeAsyncClient.instances[0].posts[0]["json"]["text"] == im_channel.EMPTY_REPLY_TEXT


async def test_im_agent_failure_sends_nothing_and_logs_warning(monkeypatch, caplog):
    _FakeAsyncClient.instances = []
    monkeypatch.setattr(im_channel.httpx, "AsyncClient", _FakeAsyncClient)
    runtime = im_channel.IMChannelRuntime(_cfg(), lambda: _FailingAgent())
    event = im_channel.parse_event(_payload())

    with caplog.at_level(logging.WARNING, logger="web.im_channel"):
        await runtime.process_event(event, "task-fail")

    # 失败不再向 IM 发错误消息，避免刷屏
    assert _FakeAsyncClient.instances == []
    assert "执行失败" in caplog.text


async def test_im_processing_limits_agent_concurrency_to_three():
    active = 0
    peak = 0

    class _SlowAgent:
        def __init__(self):
            self.client = SimpleNamespace(model="test-model")

        async def run(self, content, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return SimpleNamespace(result="ok")

    runtime = im_channel.IMChannelRuntime(_cfg(max_concurrency=3), lambda: _SlowAgent())
    runtime.send_reply = AsyncMock()
    events = []
    for idx in range(7):
        payload = _payload()
        payload["conversation"]["id"] = f"conv-{idx}"
        payload["message"]["id"] = f"msg-{idx}"
        events.append(im_channel.parse_event(payload))

    await asyncio.gather(*(runtime.process_event(ev, f"t-{i}") for i, ev in enumerate(events)))

    assert peak == 3
    assert runtime.send_reply.await_count == 7
