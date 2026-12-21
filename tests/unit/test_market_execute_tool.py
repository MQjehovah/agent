"""市场执行工具(用户身份)单测。

覆盖:
- 逐请求携带 market 受众用户 token(Bearer, aud=market)调用 /api/runtime/*;
- tool/mcp/skill/agent 四类端点与请求体（agent 即委派专家）;
- 真实用户无托管 token 时 fail-closed；仅无数字 uid 的系统 run 用服务令牌。
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

import pytest  # noqa: E402

from agent.core import RunContext, _current_run  # noqa: E402
from tools import market_execute as me  # noqa: E402
from tools.market_execute import MarketExecuteTool  # noqa: E402
from web.sso_tokens import USER_TOKEN_HINT as _HINT  # noqa: E402


class _FakeResp:
    def __init__(self, status: int, payload: dict, headers: dict | None = None):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers = headers or {}

    def json(self):
        return self._payload


class _FakeStreamResp:
    """模拟 httpx stream 响应（SSE 或整包 JSON）。"""

    def __init__(self, status: int, *, sse_events: list | None = None,
                 payload: dict | None = None, headers: dict | None = None):
        self.status_code = status
        self.headers = headers or {}
        self._sse_events = sse_events
        self._payload = payload or {}
        self.text = ""
        if sse_events is not None:
            self.headers.setdefault("content-type", "text/event-stream")
            parts = []
            for ev in sse_events:
                parts.append(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n")
            self._body = "".join(parts)
            self.text = self._body
        else:
            self.headers.setdefault("content-type", "application/json")
            self._body = json.dumps(self._payload, ensure_ascii=False)
            self.text = self._body

    async def aiter_text(self):
        yield self._body

    async def aread(self):
        return self._body.encode("utf-8")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeClient:
    captured: dict = {}
    calls: list = []
    scripted: list = []  # [(status, payload, headers), ...] 第 N 次调用返回；不足回落 200
    # agent 流式：[(status, sse_events|None, payload|None, headers), ...]
    stream_scripted: list = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None, **kwargs):
        entry = {"url": url, "headers": headers, "json": json, "mode": "post"}
        _FakeClient.calls.append(entry)
        _FakeClient.captured = entry
        idx = len([c for c in _FakeClient.calls if c.get("mode") == "post"]) - 1
        if idx < len(_FakeClient.scripted):
            status, payload, hdrs = _FakeClient.scripted[idx]
            return _FakeResp(status, payload, hdrs)
        return _FakeResp(200, {"tool": "t", "status": "ok"})

    def stream(self, method, url, headers=None, json=None, **kwargs):
        entry = {"url": url, "headers": headers, "json": json, "mode": "stream"}
        _FakeClient.calls.append(entry)
        _FakeClient.captured = entry
        idx = len([c for c in _FakeClient.calls if c.get("mode") == "stream"]) - 1
        if idx < len(_FakeClient.stream_scripted):
            status, sse_events, payload, hdrs = _FakeClient.stream_scripted[idx]
            return _FakeStreamResp(
                status, sse_events=sse_events, payload=payload, headers=hdrs
            )
        # 默认：最小成功流
        return _FakeStreamResp(
            200,
            sse_events=[
                {"type": "start", "task_id": "t1", "agent": "某专家", "version": "1"},
                {"type": "round_start", "round": 1},
                {"type": "done", "result": {
                    "task_id": "t1", "agent": "某专家", "version": "1",
                    "mode": "llm", "output": "默认流式回答", "tool_calls": 0,
                }},
            ],
        )

@pytest.fixture(autouse=True)
def _market_env(monkeypatch):
    monkeypatch.setenv("MARKET_BASE_URL", "http://market.local")
    monkeypatch.setenv("MARKET_SERVICE_TOKEN", "svc-token")
    _FakeClient.captured = {}
    _FakeClient.calls = []
    _FakeClient.scripted = []
    _FakeClient.stream_scripted = []
    yield


_TOKEN_CALLS: list[tuple[int, str]] = []


@pytest.fixture
def hosted_token(monkeypatch):
    """托管用户 token(按 uid 派生), 记录 audience 供断言。"""
    from web import sso_tokens

    _TOKEN_CALLS.clear()

    def _fake(uid, audience="", **kwargs):
        _TOKEN_CALLS.append((uid, audience))
        return f"user-tok-{uid}"

    monkeypatch.setattr(sso_tokens, "get_downstream_token", _fake)
    return "user-tok-7"


def test_market_execute_tool_schema_is_object():
    """回归: 工具 parameters 必须是完整 JSON Schema(type=object/properties/required)。

    曾因只返回字段字典导致 LLM 报 `type: null`。
    """
    tool = MarketExecuteTool()
    params = tool.parameters
    assert params.get("type") == "object"
    assert isinstance(params.get("properties"), dict)
    assert "capability" in params["properties"]
    assert params.get("required") == ["capability"]
    definition = tool.get_definition()
    assert definition["function"]["parameters"] == params
    assert tool.name == "market_execute"


async def _run_with(user_id: str, coro_factory, role: str = "default"):
    rc = RunContext(user_id=user_id, role=role)
    token = _current_run.set(rc)
    try:
        return await coro_factory()
    finally:
        _current_run.reset(token)


async def test_market_execute_tool_sends_user_token(monkeypatch, hosted_token):
    from urllib.parse import quote

    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    tool = MarketExecuteTool()
    out = await _run_with(
        "web:7",
        lambda: tool.execute(capability="某工具", kind="tool", tool="t", params={"a": 1}),
    )
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["success"] is True

    cap = _FakeClient.captured
    enc = quote("某工具", safe="")
    assert cap["url"] == f"http://market.local/api/runtime/tools/{enc}/invoke"
    assert cap["headers"]["Authorization"] == "Bearer user-tok-7"
    assert "X-Act-As-Sub" not in cap["headers"]
    assert cap["json"] == {"tool": "t", "params": {"a": 1}}
    assert _TOKEN_CALLS[-1] == (7, "market")


async def test_market_execute_tool_admin_uses_user_token_no_retry(monkeypatch, hosted_token):
    """管理员也是真实用户：始终用自己的 market token；市场 403 不触发 agent 重试。"""
    _FakeClient.scripted = [
        (
            403,
            {"detail": "该能力按你的身份执行，缺少必需凭据：ERP_PASSWORD"},
            {"X-Market-Error-Code": "user_credentials_missing"},
        ),
    ]
    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    tool = MarketExecuteTool()
    out = await _run_with(
        "web:7",
        lambda: tool.execute(capability="某连接器", kind="mcp", tool="t", params={"x": 1}),
        role="admin",
    )
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["status_code"] == 403
    assert len(_FakeClient.calls) == 1
    assert _FakeClient.calls[0]["headers"]["Authorization"] == "Bearer user-tok-7"


async def test_market_execute_tool_real_user_without_token_fails_closed(monkeypatch):
    """真实用户（即使 role=admin）无 token：fail-closed，不回退服务令牌。"""
    from web import sso_tokens

    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(sso_tokens, "get_downstream_token",
                        lambda uid, audience="", **kwargs: "")
    tool = MarketExecuteTool()
    out = await _run_with(
        "web:7",
        lambda: tool.execute(capability="某连接器", kind="mcp", tool="t"),
        role="admin",
    )
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error"] == _HINT
    assert len(_FakeClient.calls) == 0


async def test_market_execute_tool_system_without_token_uses_service_token(monkeypatch):
    """无数字 uid 的系统 run：允许服务令牌（平台身份）执行。"""
    from web import sso_tokens

    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(sso_tokens, "get_downstream_token",
                        lambda uid, audience="", **kwargs: "")
    tool = MarketExecuteTool()
    out = await _run_with(
        "scheduler:admin",
        lambda: tool.execute(capability="某连接器", kind="mcp", tool="t"),
        role="admin",
    )
    payload = json.loads(out)
    assert payload["ok"] is True
    assert len(_FakeClient.calls) == 1
    assert _FakeClient.calls[0]["headers"]["Authorization"] == "Bearer svc-token"


async def test_market_execute_tool_agent_mode(monkeypatch, hosted_token):
    from urllib.parse import quote

    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    tool = MarketExecuteTool()
    out = await _run_with(
        "web:7",
        lambda: tool.execute(capability="某专家", kind="agent", task="帮我看看"),
    )
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["output"] == "默认流式回答"
    cap = _FakeClient.captured
    enc = quote("某专家", safe="")
    assert cap["url"] == f"http://market.local/api/runtime/agents/{enc}/tasks?stream=true"
    assert cap["json"] == {"task": "帮我看看"}
    assert cap["mode"] == "stream"


async def test_market_execute_agent_stream_maps_hooks(monkeypatch, hosted_token):
    """流式帧映射为子代理 hook，最终 output 顶层可见。"""
    from agent.core import _current_agent
    from hooks.types import HookEvent

    fired: list[tuple] = []

    class _Hooks:
        async def fire(self, event, **kwargs):
            fired.append((event, kwargs))

    class _Agent:
        hooks = _Hooks()

    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    _FakeClient.stream_scripted = [
        (
            200,
            [
                {"type": "start", "task_id": "t1", "agent": "数字中台", "version": "1"},
                {"type": "status", "phase": "connecting_mcp", "detail": "erp"},
                {"type": "round_start", "round": 1},
                {"type": "reasoning", "content": "想一下"},
                {"type": "tool_start", "name": "lookup", "arguments": "{}"},
                {"type": "tool_result", "name": "lookup", "result": "ok"},
                {"type": "token", "content": "共"},
                {"type": "token", "content": "28台"},
                {"type": "done", "result": {
                    "task_id": "t1", "agent": "数字中台", "version": "1",
                    "mode": "llm", "output": "共28台", "tool_calls": 1,
                }},
            ],
            None,
            {"content-type": "text/event-stream"},
        )
    ]
    agent_tok = _current_agent.set(_Agent())
    try:
        tool = MarketExecuteTool()
        out = await _run_with(
            "web:7",
            lambda: tool.execute(capability="数字中台", kind="agent", task="查销量"),
        )
    finally:
        _current_agent.reset(agent_tok)

    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["output"] == "共28台"
    types = [e.value if hasattr(e, "value") else e for e, _ in fired]
    assert HookEvent.SUBAGENT_START.value in types
    assert HookEvent.SUBAGENT_PROGRESS.value in types
    assert HookEvent.SUBAGENT_ROUND_START.value in types
    assert HookEvent.SUBAGENT_CHAT_EVENT.value in types
    assert HookEvent.SUBAGENT_TOOL_START.value in types
    assert HookEvent.SUBAGENT_TOOL_RESULT.value in types
    assert HookEvent.SUBAGENT_RESULT.value in types


async def test_market_execute_agent_stream_fallback_sync(monkeypatch, hosted_token):
    """流式抛错时回退同步 POST。"""
    from urllib.parse import quote

    import httpx

    class _BoomClient(_FakeClient):
        def stream(self, *a, **k):
            raise httpx.ReadError("boom")

        async def post(self, url, headers=None, json=None, **kwargs):
            entry = {"url": url, "headers": headers, "json": json, "mode": "post"}
            _FakeClient.calls.append(entry)
            _FakeClient.captured = entry
            return _FakeResp(
                200,
                {
                    "ok": True,
                    "result": {
                        "task_id": "t1",
                        "agent": "某专家",
                        "mode": "llm",
                        "output": "同步回退回答",
                        "tool_calls": 0,
                    },
                },
            )

    monkeypatch.setattr(me.httpx, "AsyncClient", _BoomClient)
    tool = MarketExecuteTool()
    out = await _run_with(
        "web:7",
        lambda: tool.execute(capability="某专家", kind="agent", task="帮我看看"),
    )
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["output"] == "同步回退回答"
    enc = quote("某专家", safe="")
    assert any(
        c.get("mode") == "post" and c["url"].endswith(f"/agents/{enc}/tasks")
        for c in _FakeClient.calls
    )


async def test_market_execute_tool_mcp_mode(monkeypatch, hosted_token):
    from urllib.parse import quote

    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    tool = MarketExecuteTool()
    await _run_with(
        "web:7",
        lambda: tool.execute(capability="某连接器", kind="mcp", tool="t", params={"x": 2}),
    )
    cap = _FakeClient.captured
    enc = quote("某连接器", safe="")
    assert cap["url"] == f"http://market.local/api/runtime/mcp/{enc}/call"
    assert cap["json"] == {"tool": "t", "params": {"x": 2}}


async def test_market_execute_tool_skill_mode(monkeypatch, hosted_token):
    from urllib.parse import quote

    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    tool = MarketExecuteTool()
    await _run_with(
        "web:7",
        lambda: tool.execute(capability="某技能", kind="skill", task="写周报"),
    )
    cap = _FakeClient.captured
    enc = quote("某技能", safe="")
    assert cap["url"] == f"http://market.local/api/runtime/skills/{enc}/activate"
    assert cap["json"] == {"context": "写周报"}


async def test_market_execute_tool_requires_numeric_uid(monkeypatch):
    """uid 解析失败(空/中文旧账号名) → fail-closed 统一引导登录, 不发请求。"""
    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    tool = MarketExecuteTool()
    for user_id in ("", "web:朱尚荣", "web:0"):
        out = await _run_with(
            user_id, lambda: tool.execute(capability="某工具", kind="tool", tool="t")
        )
        payload = json.loads(out)
        assert payload["ok"] is False
        assert payload["error"] == _HINT
    assert _FakeClient.captured == {}


async def test_market_execute_tool_requires_hosted_token(monkeypatch):
    from web import sso_tokens

    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(sso_tokens, "get_downstream_token",
                        lambda uid, audience="", **kwargs: "")
    tool = MarketExecuteTool()
    out = await _run_with(
        "web:7", lambda: tool.execute(capability="某工具", kind="tool", tool="t")
    )
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error"] == _HINT
    assert _FakeClient.captured == {}


async def test_market_execute_tool_disabled_without_config(monkeypatch):
    monkeypatch.delenv("MARKET_BASE_URL", raising=False)
    monkeypatch.delenv("MARKET_SERVICE_TOKEN", raising=False)
    tool = MarketExecuteTool()
    out = await _run_with(
        "web:7",
        lambda: tool.execute(capability="某工具", kind="tool", tool="t"),
    )
    payload = json.loads(out)
    assert payload["ok"] is False
    assert "未配置" in payload["error"]
    assert _FakeClient.captured == {}


async def test_market_execute_agent_exposes_top_level_output(monkeypatch, hosted_token):
    """kind=agent 成功时把专家 output 提到顶层，供压缩器/模型直接消费。"""
    monkeypatch.setattr(me.httpx, "AsyncClient", _FakeClient)
    _FakeClient.stream_scripted = [
        (
            200,
            [
                {"type": "start", "task_id": "t1", "agent": "数字中台", "version": "1.0.0"},
                {"type": "done", "result": {
                    "task_id": "t1",
                    "agent": "数字中台",
                    "version": "1.0.0",
                    "mode": "llm",
                    "output": "Titan 810 本周共 28 台",
                    "tool_calls": 2,
                }},
            ],
            None,
            {"content-type": "text/event-stream"},
        )
    ]
    tool = MarketExecuteTool()
    out = await _run_with(
        "web:7",
        lambda: tool.execute(capability="数字中台", kind="agent", task="查销量"),
    )
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["output"] == "Titan 810 本周共 28 台"
    assert payload["summary"] == "Titan 810 本周共 28 台"
    assert payload["result"]["agent"] == "数字中台"


def test_compress_market_execute_keeps_output_not_ellipsis():
    """超预算嵌套 result 压缩后仍含业务 output，且无裸 result: \"...\"。"""
    from tool_result_compressor import compress_tool_result

    huge_steps = [{"kind": "call", "name": f"t{i}", "arguments": "z" * 500} for i in range(40)]
    raw = json.dumps(
        {
            "success": True,
            "ok": True,
            "status_code": 200,
            "output": "Titan 810 本周共 28 台",
            "summary": "Titan 810 本周共 28 台",
            "result": {
                "task_id": "t1",
                "agent": "数字中台",
                "version": "1.0.0",
                "mode": "llm",
                "output": "Titan 810 本周共 28 台",
                "tool_calls": 3,
                "steps": huge_steps,
                "runtime": {"tools": [{"name": "erp"}] * 20, "blob": "b" * 3000},
            },
        },
        ensure_ascii=False,
    )
    assert len(raw) > 4000
    compressed = compress_tool_result("market_execute", raw, budget=1500)
    assert "Titan 810 本周共 28 台" in compressed
    assert '"result": "..."' not in compressed
    assert '"result":"..."' not in compressed
    parsed = json.loads(compressed)
    assert parsed.get("output") == "Titan 810 本周共 28 台" or "28 台" in str(parsed.get("output", ""))
