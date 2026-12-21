"""能力市场执行工具(market 身份): 按当前提问者的 market 受众 token 调用市场能力。

`kind` 支持四类能力:
- ``tool``  : 调用市场工具能力（``/api/runtime/tools/{capability}/invoke``）
- ``mcp``   : 调用连接器能力暴露的工具（``/api/runtime/mcp/{capability}/call``）
- ``skill`` : 激活技能（``/api/runtime/skills/{capability}/activate``）
- ``agent`` : 向某专家(agent)下发任务（``/api/runtime/agents/{capability}/tasks``）——
  默认 ``?stream=true`` 消费 SSE，把专家思考/工具进度映射为子代理 hook 透传到聊天；
  流失败时回退同步 JSON。

与平台 MCP 轨(mcps/platform.py)的区别:
- 平台 MCP 轨是**持久会话**连接, 适合服务面/全局能力;
- 本工具走市场 ``/api/runtime/*`` **逐请求** HTTP, 携带当前提问者的**market 受众
  token**(Bearer, audience=market), 由市场解析成自己的用户后执行; 适合"零号员工"
  等全局单例为不同提问者执行**用户级**能力。个人凭据优先、market 管理员平台兜底
  均由市场侧判断；agent 不再按自身角色重试服务令牌。
- 只有没有数字 uid 的系统 run（``cli:admin`` / ``scheduler:admin``）在取不到用户
  token 时才使用 ``MARKET_SERVICE_TOKEN``（平台身份）。

仅当市场配置齐备(MARKET_BASE_URL + MARKET_SERVICE_TOKEN)时保留, 见 Agent._init_market_tools。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any
from urllib.parse import quote

import httpx

from . import BuiltinTool
from .market_common import market_config
from .user_token import is_system_run, resolve_user_token_or_hint

logger = logging.getLogger("agent.tools")

# 市场运行时端点(与 market/backend/app/routers/runtime.py 对齐)
_TOOL_INVOKE_PATH = "/api/runtime/tools/{capability}/invoke"
_AGENT_TASK_PATH = "/api/runtime/agents/{capability}/tasks"
_MCP_CALL_PATH = "/api/runtime/mcp/{capability}/call"
_SKILL_ACTIVATE_PATH = "/api/runtime/skills/{capability}/activate"

_DEFAULT_AGENT_TIMEOUT = 600.0


def _agent_call_timeout(platform_timeout: float) -> float:
    raw = (os.environ.get("MARKET_AGENT_TIMEOUT") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return max(float(platform_timeout or 0), _DEFAULT_AGENT_TIMEOUT)


def _cap_path(template: str, capability: str) -> str:
    return template.format(capability=quote(capability, safe=""))


async def _fire_subagent(event_name: str, **kwargs: Any) -> None:
    """把市场专家进度映射为子代理 hook；无当前 agent 时静默跳过。"""
    try:
        from agent.core import current_agent
        from hooks.types import HookEvent
    except Exception:  # noqa: BLE001
        return
    agent = current_agent()
    if agent is None or not getattr(agent, "hooks", None):
        return
    try:
        event = HookEvent[event_name] if event_name in HookEvent.__members__ else HookEvent(event_name)
    except Exception:  # noqa: BLE001
        try:
            event = HookEvent(event_name)
        except Exception:  # noqa: BLE001
            return
    try:
        await agent.hooks.fire(event, **kwargs)
    except Exception:  # noqa: BLE001
        logger.debug("market_execute hook fire failed: %s", event_name, exc_info=True)


def _agent_result_out(status_code: int, inner: Any) -> dict[str, Any]:
    ok = 200 <= status_code < 300
    out: dict[str, Any] = {
        "success": ok,
        "ok": ok,
        "status_code": status_code,
        "result": inner,
    }
    if isinstance(inner, dict):
        agent_out = inner.get("output")
        if isinstance(agent_out, str) and agent_out:
            out["output"] = agent_out
            out["summary"] = agent_out if len(agent_out) <= 800 else agent_out[:800]
        err = inner.get("error")
        if not ok and isinstance(err, str) and err and "error" not in out:
            out["error"] = err
    return out


async def _dispatch_market_event(agent_name: str, ev: dict[str, Any]) -> dict[str, Any] | None:
    """处理一帧 SSE。返回非 None 表示流结束（done/error 的最终结果字典）。"""
    etype = (ev or {}).get("type")
    if not etype:
        return None
    if etype == "start":
        name = str(ev.get("agent") or agent_name)
        await _fire_subagent(
            "SUBAGENT_START",
            agent_name=name,
            metadata={"name": name, "source": "market"},
        )
        return None
    if etype == "status":
        phase = str(ev.get("phase") or "")
        detail = str(ev.get("detail") or "")
        await _fire_subagent(
            "SUBAGENT_PROGRESS",
            agent_name=agent_name,
            metadata={
                "name": agent_name,
                "phase": phase,
                "detail": detail,
                "info": f"{phase}:{detail}" if detail else phase,
                "source": "market",
            },
        )
        return None
    if etype == "round_start":
        await _fire_subagent(
            "SUBAGENT_ROUND_START",
            agent_name=agent_name,
            metadata={"name": agent_name, "round": ev.get("round"), "source": "market"},
        )
        return None
    if etype == "reasoning":
        content = ev.get("content") or ""
        if content:
            await _fire_subagent(
                "SUBAGENT_CHAT_EVENT",
                agent_name=agent_name,
                content=str(content),
                metadata={"name": agent_name, "source": "market"},
            )
        return None
    if etype == "token":
        piece = ev.get("content") or ""
        if piece:
            await _fire_subagent(
                "SUBAGENT_CHAT_EVENT",
                agent_name=agent_name,
                token=str(piece),
                metadata={"name": agent_name, "source": "market"},
            )
        return None
    if etype == "tool_start":
        tool_name = str(ev.get("name") or "")
        args = ev.get("arguments") or ""
        await _fire_subagent(
            "SUBAGENT_TOOL_START",
            agent_name=agent_name,
            tool_name=tool_name,
            arguments={"raw": args} if not isinstance(args, dict) else args,
            metadata={"name": agent_name, "source": "market"},
        )
        return None
    if etype == "tool_result":
        tool_name = str(ev.get("name") or "")
        result = ev.get("result") or ""
        await _fire_subagent(
            "SUBAGENT_TOOL_RESULT",
            agent_name=agent_name,
            tool_name=tool_name,
            result=result,
            metadata={"name": agent_name, "source": "market"},
        )
        return None
    if etype == "done":
        inner = ev.get("result") if isinstance(ev.get("result"), dict) else ev
        preview = ""
        if isinstance(inner, dict):
            preview = str(inner.get("output") or "")[:3000]
        await _fire_subagent(
            "SUBAGENT_RESULT",
            agent_name=agent_name,
            metadata={
                "name": agent_name,
                "status": "completed",
                "result": preview,
                "source": "market",
            },
        )
        return _agent_result_out(200, inner)
    if etype == "error":
        err = str(ev.get("error") or "市场专家执行失败")
        await _fire_subagent(
            "SUBAGENT_RESULT",
            agent_name=agent_name,
            metadata={
                "name": agent_name,
                "status": "failed",
                "result": err[:3000],
                "source": "market",
            },
        )
        return {
            "success": False,
            "ok": False,
            "status_code": 502,
            "error": err,
            "result": {"error": err},
        }
    return None


async def _iter_sse_events(resp: httpx.Response):
    """从流式响应按 \\n\\n 切帧，yield 解析后的 JSON dict。"""
    buf = ""
    async for chunk in resp.aiter_text():
        buf += chunk
        while "\n\n" in buf:
            block, buf = buf.split("\n\n", 1)
            for raw_line in block.splitlines():
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    yield json.loads(payload)
                except json.JSONDecodeError:
                    continue


async def _run_agent_stream(
    *,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
    agent_name: str,
) -> dict[str, Any]:
    """POST ?stream=true 并消费 SSE；失败抛异常供调用方回退同步。"""
    stream_url = url + ("&" if "?" in url else "?") + "stream=true"
    final: dict[str, Any] | None = None
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            "POST",
            stream_url,
            headers={**headers, "Accept": "text/event-stream"},
            json=body,
        ) as resp:
            ctype = (resp.headers.get("content-type") or "").lower()
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")[:2000]
                try:
                    payload = json.loads(raw)
                except Exception:  # noqa: BLE001
                    payload = {"raw": raw}
                detail = payload.get("detail") if isinstance(payload, dict) else None
                err = detail if isinstance(detail, str) else raw or f"HTTP {resp.status_code}"
                return {
                    "success": False,
                    "ok": False,
                    "status_code": resp.status_code,
                    "error": err,
                    "result": payload,
                }
            if "text/event-stream" not in ctype:
                # 旧网关未开 SSE：读完整 JSON 当同步结果
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                try:
                    payload = json.loads(raw) if raw else {}
                except Exception:  # noqa: BLE001
                    payload = {"raw": raw[:2000]}
                inner = payload.get("result") if isinstance(payload, dict) else None
                if inner is None:
                    inner = payload
                return _agent_result_out(resp.status_code, inner)

            async for ev in _iter_sse_events(resp):
                if not isinstance(ev, dict):
                    continue
                ended = await _dispatch_market_event(agent_name, ev)
                if ended is not None:
                    final = ended
                    break

    if final is None:
        raise RuntimeError("市场专家流式结束但未收到 done/error")
    return final


async def _run_agent_sync(
    *,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, headers=headers, json=body)
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        payload = {"raw": (resp.text or "")[:2000]}
    inner = payload.get("result") if isinstance(payload, dict) else None
    if inner is None:
        inner = payload
    return _agent_result_out(resp.status_code, inner)


class MarketExecuteTool(BuiltinTool):
    """按用户身份执行市场能力(工具 / 连接器 / 技能 / Agent 专家)。"""

    run_on_main_loop = True

    @property
    def name(self) -> str:
        return "market_execute"

    @property
    def description(self) -> str:
        return (
            "逐请求以当前提问者的用户 token 执行能力市场的云端能力: "
            "kind=tool 调用工具能力(params 为参数对象); kind=mcp 调用连接器能力暴露的工具"
            "(tool 指定工具名, params 为参数对象); kind=skill 激活技能(返回技能说明文本, task 为使用场景); "
            "kind=agent 把任务下发给市场专家(agent): capability=专家名, task=任务描述(即委派专家)。"
            "仅能使用提问者本人有权访问的能力, 不会越权。"
        )

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "capability": {
                    "type": "string",
                    "description": "能力名称(市场中的 name): 工具/连接器/技能/专家(agent)名",
                },
                "kind": {
                    "type": "string",
                    "enum": ["tool", "mcp", "skill", "agent"],
                    "description": "能力类型: tool=工具(默认), mcp=连接器, skill=技能, agent=委派专家",
                },
                "tool": {
                    "type": "string",
                    "description": "kind=tool/mcp 时的工具名(该能力暴露的具体工具)",
                },
                "params": {
                    "type": "object",
                    "description": "kind=tool 时传给工具的参数对象",
                },
                "task": {
                    "type": "string",
                    "description": "kind=agent 时交给专家的任务描述; kind=skill 时的使用场景(可选)",
                },
            },
            "required": ["capability"],
        }

    async def execute(self, capability: str = "", kind: str = "tool",
                      tool: str = "", params: dict | None = None,
                      task: str = "", **kwargs) -> str:
        capability = (capability or "").strip()
        kind = (kind or "tool").strip().lower()
        if not capability:
            return json.dumps({"success": False, "ok": False, "error": "缺少 capability"},
                              ensure_ascii=False)

        base, token, timeout = market_config()
        if not (base and token):
            return json.dumps({"success": False, "ok": False, "error": "能力市场未配置"},
                              ensure_ascii=False)

        # 身份与凭据：
        # - 真实用户逐请求携带 market 受众 token，市场解析成自己的用户后执行；
        #   个人凭据优先、market 管理员平台兜底全部由市场判断；
        # - 只有无数字 uid 的系统 run 才允许以服务令牌（平台身份）执行；
        # - 真实用户无 token / 凭据缺失一律 fail-closed，不得以服务身份越权执行。
        # token 解析含同步阻塞(SSO 刷新/交换 + SQLite), 经线程池执行避免卡事件循环
        user_token, hint = await asyncio.to_thread(
            resolve_user_token_or_hint, audience="market"
        )
        if hint:
            if not is_system_run():
                return json.dumps(
                    {"success": False, "ok": False, "error": hint}, ensure_ascii=False
                )
            user_token = token  # 无真实用户的系统 run：平台身份

        headers = {
            "Authorization": f"Bearer {user_token}",
            "Content-Type": "application/json",
        }

        if kind == "agent":
            path = _cap_path(_AGENT_TASK_PATH, capability)
            body = {"task": task or ""}
            url = f"{base}{path}"
            call_timeout = _agent_call_timeout(timeout)
            try:
                out = await _run_agent_stream(
                    url=url,
                    headers=headers,
                    body=body,
                    timeout=call_timeout,
                    agent_name=capability,
                )
                return json.dumps(out, ensure_ascii=False)
            except Exception as e:  # noqa: BLE001
                logger.warning("市场专家流式失败，回退同步: %s", e)
                try:
                    out = await _run_agent_sync(
                        url=url, headers=headers, body=body, timeout=call_timeout
                    )
                    return json.dumps(out, ensure_ascii=False)
                except httpx.HTTPError as e2:
                    logger.warning("市场执行调用失败: %s", e2)
                    return json.dumps(
                        {
                            "success": False,
                            "ok": False,
                            "error": f"市场请求失败: {type(e2).__name__}: {e2}",
                        },
                        ensure_ascii=False,
                    )

        if kind == "mcp":
            path = _cap_path(_MCP_CALL_PATH, capability)
            body = {"tool": tool or "", "params": params or {}}
        elif kind == "skill":
            path = _cap_path(_SKILL_ACTIVATE_PATH, capability)
            body = {"context": task or ""}
        else:
            path = _cap_path(_TOOL_INVOKE_PATH, capability)
            body = {"tool": tool or "", "params": params or {}}

        url = f"{base}{path}"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, headers=headers, json=body)
        except httpx.HTTPError as e:
            logger.warning(f"市场执行调用失败: {e}")
            return json.dumps({"success": False, "ok": False, "error": f"市场请求失败: {type(e).__name__}: {e}"},
                              ensure_ascii=False)

        try:
            payload = resp.json()
        except Exception:
            payload = {"raw": (resp.text or "")[:2000]}
        # 市场 runtime 统一信封 {ok, action, capability, message, result}: 取内层 result，
        # 使 tool/mcp/skill/agent 四类对模型呈现一致；无 result 键则原样返回(兼容)。
        inner = payload.get("result") if isinstance(payload, dict) else None
        if inner is None:
            inner = payload
        ok = 200 <= resp.status_code < 300
        out = {
            "success": ok,
            "ok": ok,
            "status_code": resp.status_code,
            "result": inner,
        }
        return json.dumps(out, ensure_ascii=False)
