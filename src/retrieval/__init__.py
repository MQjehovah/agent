"""知识库检索工具，优先以用户身份通过 Market 访问知识库。

所有渠道的知识检索都逐请求解析当前 run 提问者(RunContext.user_id tag)的数字 uid, 经
用户受众为 market，独立直连 RAG 时用 gateway。RAG 按用户视角过滤可见性。
无托管 token / uid 不可解析一律 fail-closed 返回统一引导文案(USER_TOKEN_HINT), 不再使用
服务账号(RAG_USERNAME/RAG_PASSWORD)登录。下游 401 时经 force 通道强换一次重试, 仍 401 才
引导重新登录(与 web 知识代理一致)。

tokens 解析含同步阻塞(SSO 刷新/交换 + SQLite), 经 ``asyncio.to_thread`` 执行, 不卡事件循环。
每次调用落 OBO 审计(obo_calls)。
"""

import asyncio
import json
import logging
import time
from typing import Any

import httpx

from tools import BuiltinTool
from tools.user_token import resolve_user_token_or_hint

logger = logging.getLogger("agent.tools.retrieval")


def _record(*, via_market: bool, **kwargs) -> None:
    try:
        from web.obo_audit import record_obo_call

        target = "market:/api/runtime/knowledge/search" if via_market else "rag:/api/search"
        record_obo_call(target=target, audience="market" if via_market else "gateway", **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.debug("OBO 审计跳过: %s", exc)


class RetrievalTool(BuiltinTool):
    def __init__(self):
        self._base_url = ""
        self._via_market = False

    def configure(self, base_url: str, *, via_market: bool = False):
        self._base_url = (base_url or "").rstrip("/")
        self._via_market = via_market

    @property
    def name(self) -> str:
        return "knowledge_search"

    @property
    def description(self) -> str:
        return (
            "从知识库中检索与查询相关的文档片段。"
            "当需要查找任何类型的知识、文档、资料时使用。"
            "返回结果包含匹配章节/段落原文片段、标题和相关度分数，可直接据此回答。"
            "如果片段不足以回答，最多换一个更具体的关键词重试一次；仍不足就如实说明知识库未找到，"
            "不要用 shell/file 读取知识库内部接口或数据库。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "检索查询内容，用自然语言描述你想查找的信息"
                },
                "top_k": {
                    "type": "integer",
                    "description": "返回结果数量，默认5",
                    "default": 5
                }
            },
            "required": ["query"]
        }

    async def execute(self, **kwargs) -> str:
        query = kwargs.get("query", "")
        top_k = kwargs.get("top_k", 5)
        started = time.monotonic()
        audience = "market" if self._via_market else "gateway"
        path = "/search" if self._via_market else "/api/search"

        def _audit(**fields):
            _record(via_market=self._via_market, **fields)

        if not query:
            return json.dumps({"success": False, "error": "缺少 query 参数"}, ensure_ascii=False)

        if not self._base_url:
            _audit(
                query=query, ok=False, status_code=0,
                duration_ms=int((time.monotonic() - started) * 1000),
                token_source="none", error="知识库未配置",
            )
            return json.dumps({"success": False, "error": "知识库未配置 (MARKET_BASE_URL 或 RAG_BASE_URL)"}, ensure_ascii=False)

        # 用户身份调用: 无托管 token 一律 fail-closed(不得回退服务账号), 并引导登录;
        # token 解析含同步阻塞(SSO 刷新/交换 + SQLite), 经线程池执行避免卡事件循环
        user_token, hint = await asyncio.to_thread(resolve_user_token_or_hint, audience=audience)
        if hint:
            _audit(
                query=query, ok=False, status_code=0,
                duration_ms=int((time.monotonic() - started) * 1000),
                token_source="none", error=hint,
            )
            return json.dumps({"success": False, "error": hint}, ensure_ascii=False)

        # mode=fast：跳 rewrite/实体/图扩展，降低知识检索延迟
        payload = {"query": query, "top_k": top_k, "mode": "fast"}
        force_retry = False
        token_source = "user_exchange"

        logger.info(f"[知识库检索] query={query[:80]}, top_k={top_k}")

        async def _post(token: str):
            async with httpx.AsyncClient(timeout=30) as client:
                return await client.post(
                    f"{self._base_url}{path}", json=payload,
                    headers={"Content-Type": "application/json",
                             "Authorization": f"Bearer {token}"},
                )

        try:
            resp = await _post(user_token)
            if resp.status_code == 401:
                # 与 web 代理一致: 下游 401 → 强换一次(force)后重试; 仍失败才引导登录
                force_retry = True
                logger.info("[知识库检索] 用户 token 被 RAG 拒绝(401), 强换重试一次")
                fresh, hint = await asyncio.to_thread(resolve_user_token_or_hint, force=True, audience=audience)
                if hint:
                    _audit(
                        query=query, ok=False, status_code=401,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        force_retry=True, token_source=token_source, error=hint,
                    )
                    return json.dumps({"success": False, "error": hint}, ensure_ascii=False)
                token_source = "user_exchange_force"
                resp = await _post(fresh)
        except httpx.TimeoutException:
            logger.error("[知识库检索] 请求超时")
            _audit(
                query=query, ok=False, status_code=0,
                duration_ms=int((time.monotonic() - started) * 1000),
                force_retry=force_retry, token_source=token_source,
                error="知识库检索超时",
            )
            return json.dumps({"success": False, "error": "知识库检索超时"}, ensure_ascii=False)
        except httpx.HTTPError as e:
            logger.error(f"[知识库检索] 连接失败: {e}")
            _audit(
                query=query, ok=False, status_code=0,
                duration_ms=int((time.monotonic() - started) * 1000),
                force_retry=force_retry, token_source=token_source,
                error=f"无法连接知识库服务: {self._base_url}",
            )
            return json.dumps({"success": False, "error": f"无法连接知识库服务: {self._base_url}"}, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[知识库检索] 异常: {e}")
            _audit(
                query=query, ok=False, status_code=0,
                duration_ms=int((time.monotonic() - started) * 1000),
                force_retry=force_retry, token_source=token_source,
                error=f"检索失败: {e}",
            )
            return json.dumps({"success": False, "error": f"检索失败: {e}"}, ensure_ascii=False)

        duration_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code == 401:
            from web.sso_tokens import USER_TOKEN_HINT

            logger.info("[知识库检索] 强换后仍 401, 引导重新登录授权")
            _audit(
                query=query, ok=False, status_code=401, duration_ms=duration_ms,
                force_retry=force_retry, token_source=token_source, error=USER_TOKEN_HINT,
            )
            return json.dumps({"success": False, "error": USER_TOKEN_HINT}, ensure_ascii=False)
        if resp.status_code >= 400:
            logger.error(f"[知识库检索] HTTP 错误: {resp.status_code}")
            _audit(
                query=query, ok=False, status_code=resp.status_code,
                duration_ms=duration_ms, force_retry=force_retry,
                token_source=token_source,
                error=f"知识库返回错误: {resp.status_code}",
            )
            return json.dumps(
                {"success": False, "error": f"知识库返回错误: {resp.status_code}"},
                ensure_ascii=False,
            )
        try:
            data = resp.json()
        except Exception as e:  # noqa: BLE001
            logger.error(f"[知识库检索] 响应非 JSON: {e}")
            _audit(
                query=query, ok=False, status_code=resp.status_code,
                duration_ms=duration_ms, force_retry=force_retry,
                token_source=token_source, error="知识库返回非 JSON 响应",
            )
            return json.dumps({"success": False, "error": "知识库返回非 JSON 响应"}, ensure_ascii=False)

        results = data.get("results", [])
        graph_expanded = data.get("graph_expanded", 0)
        _audit(
            query=query, ok=True, status_code=resp.status_code,
            duration_ms=duration_ms, hit_count=len(results) if isinstance(results, list) else 0,
            force_retry=force_retry, token_source=token_source,
        )

        if not results:
            return json.dumps({
                "success": True,
                "query": query,
                "count": 0,
                "message": "未找到相关文档",
            }, ensure_ascii=False)

        formatted = []
        for item in results:
            if isinstance(item, dict):
                base = str(item.get("content") or "").strip()
                parts = [base] if base else []
                seen = {base} if base else set()
                chunks = item.get("chunks") or []
                if isinstance(chunks, list):
                    for chunk in chunks[:3]:
                        if not isinstance(chunk, dict):
                            continue
                        text = str(chunk.get("content") or "").strip()
                        if not text or text in seen:
                            continue
                        seen.add(text)
                        ctx = str(chunk.get("context") or "").strip()
                        parts.append(f"【{ctx}】\n{text}" if ctx else text)
                formatted.append({
                    "title": item.get("title", ""),
                    "content": "\n\n".join(parts)[:2400],
                    "score": item.get("score", 0),
                    "source": item.get("source", ""),
                })

        logger.info(f"[知识库检索] 返回 {len(formatted)} 条结果 (图谱扩展: {graph_expanded})")

        return json.dumps({
            "success": True,
            "query": query,
            "count": len(formatted),
            "graph_expanded": graph_expanded,
            "results": formatted,
        }, ensure_ascii=False)
