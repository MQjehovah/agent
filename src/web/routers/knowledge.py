"""知识库(RAG)代理 Router。

优先经 Market 访问，未配置 Market 的独立部署可直连 RAG。逐请求按当前用户做 SSO token
交换(RFC 8693, Market 受众为 market, 直连时使用默认受众), 无 SSO 会话
(本地密码登录/服务身份)一律 fail-closed 503 + 统一引导登录文案, 不再回退服务账号。

- GET /api/knowledge/status          —— RAG 是否已配置
- GET /api/knowledge/spaces          —— 空间列表(卡片入口)
- GET /api/knowledge/wiki?space_id=  —— 知识库目录(Wiki 索引; space_id 空=全部, default=默认空间)
- GET /api/knowledge/wiki/{page_id}  —— 单页(Wiki 页面 + 正文 + 来源)
- GET /api/knowledge/search?q=&top_k= —— 混合检索(穿透 RAG /api/search)

仅登录用户可访问(get_authz);未配置 RAG 时返回 503。每次下游代调落 OBO 审计。
"""

import logging
import time

import requests
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from web.security import get_authz
from web.sso_tokens import USER_TOKEN_HINT

logger = logging.getLogger("agent.web.knowledge")


def _direct_request(method: str, url: str, token: str, *, params=None, json_body=None):
    """Call the configured knowledge provider as the current user."""
    try:
        return requests.request(
            method, url,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            params=params, json=json_body, timeout=30,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("[知识库代理] 用户轨请求失败 %s %s: %s", method, url, exc)
        return None


class _RagConfig:
    """RAG 连接配置(base_url): 懒加载; 不再保存服务账号凭据(用户 token 轨)。"""

    def __init__(self) -> None:
        self._base = ""
        self.via_market = False
        self._loaded = False

    def configure(self) -> str:
        from tools.market_common import knowledge_endpoint

        self._base, self.via_market = knowledge_endpoint()
        self._loaded = True
        return self._base

    def enabled(self) -> bool:
        if not self._loaded:
            self.configure()
        return bool(self._base)


def build_knowledge_router(server) -> APIRouter:  # noqa: ARG001 (与其它 router 签名一致)
    router = APIRouter()
    client = _RagConfig()

    def _authz(request: Request):
        """取当前用户鉴权信息(请求内缓存, 避免重复 DB 解析)。"""
        cached = getattr(request.state, "kb_authz", None)
        if cached is None:
            cached = get_authz(request)
            request.state.kb_authz = cached
        return cached

    def _guard(request: Request):
        """未登录返回 401 响应, 否则返回 None。"""
        try:
            _authz(request)
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return None

    def _audit(request: Request, *, target: str, method: str, query: str = "",
               ok: bool, status_code: int, duration_ms: int, force_retry: bool = False,
               token_source: str = "", error: str = "", hit_count: int = 0):
        try:
            from web.obo_audit import record_obo_call, run_fields_from_authz

            fields = run_fields_from_authz(_authz(request))
            record_obo_call(
                target=target,
                method=method,
                audience="market" if target.startswith("market:") else "gateway",
                auth_kind="sso",
                token_source=token_source,
                ok=ok,
                status_code=status_code,
                duration_ms=duration_ms,
                hit_count=hit_count,
                force_retry=force_retry,
                query=query,
                error=error,
                source="agent-web",
                **fields,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("OBO 审计跳过: %s", exc)

    def _rag_call(request: Request, method: str, path: str, *, params=None, json_body=None):
        """以当前用户的 SSO 交换 token 调用知识服务，401 强制重换重试一次。

        无用户 token(无 SSO 会话/交换失败)一律 fail-closed: 返回 (None, 引导文案, 503),
        不回退服务账号。返回 (response, error, status_code)。
        """
        started = time.monotonic()
        base = client.configure()
        via_market = client.via_market
        suffix = path.removeprefix("/api") if via_market else path
        target = f"market:/api/runtime/knowledge{suffix}" if via_market else f"rag:{path}"
        query_preview = ""
        if isinstance(json_body, dict):
            query_preview = str(json_body.get("query") or "")
        elif params and isinstance(params, dict):
            query_preview = str(params.get("q") or params.get("space_id") or "")
        try:
            uid = int((_authz(request) or {}).get("uid") or 0)
        except Exception:  # noqa: BLE001
            uid = 0
        if not (uid and base):
            _audit(
                request, target=target, method=method, query=query_preview,
                ok=False, status_code=503,
                duration_ms=int((time.monotonic() - started) * 1000),
                token_source="none", error=USER_TOKEN_HINT,
            )
            return None, USER_TOKEN_HINT, 503
        from web.sso_tokens import get_downstream_token

        force_retry = False
        token_source = "user_exchange"
        for attempt in (0, 1):
            token = get_downstream_token(uid, "market" if via_market else "", force=bool(attempt))
            if not token:
                _audit(
                    request, target=target, method=method, query=query_preview,
                    ok=False, status_code=503,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    force_retry=force_retry, token_source="none", error=USER_TOKEN_HINT,
                )
                return None, USER_TOKEN_HINT, 503
            if attempt:
                force_retry = True
                token_source = "user_exchange_force"
            resp = _direct_request(
                method, f"{base}{suffix}", token, params=params, json_body=json_body
            )
            if resp is not None and resp.status_code != 401:
                hit_count = 0
                if path == "/api/search" and resp.status_code < 400:
                    try:
                        data = resp.json()
                        results = data.get("results") if isinstance(data, dict) else None
                        if isinstance(results, list):
                            hit_count = len(results)
                    except Exception:  # noqa: BLE001
                        pass
                _audit(
                    request, target=target, method=method, query=query_preview,
                    ok=resp.status_code < 400, status_code=resp.status_code,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    force_retry=force_retry, token_source=token_source,
                    hit_count=hit_count,
                    error="" if resp.status_code < 400 else f"RAG HTTP {resp.status_code}",
                )
                return resp, None, 200
            if resp is None:
                _audit(
                    request, target=target, method=method, query=query_preview,
                    ok=False, status_code=502,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    force_retry=force_retry, token_source=token_source,
                    error=f"无法连接知识库服务: {base}",
                )
                return None, f"无法连接知识库服务: {base}", 502
            logger.info("[知识库代理] 用户 %s 下游令牌失效(401), 重换重试", uid)
        _audit(
            request, target=target, method=method, query=query_preview,
            ok=False, status_code=503,
            duration_ms=int((time.monotonic() - started) * 1000),
            force_retry=True, token_source=token_source, error=USER_TOKEN_HINT,
        )
        return None, USER_TOKEN_HINT, 503

    def _unavailable():
        return JSONResponse({"error": "知识库未配置 (MARKET_BASE_URL 或 RAG_BASE_URL)"}, status_code=503)

    @router.get("/api/knowledge/status")
    async def knowledge_status(request: Request):
        if (bad := _guard(request)) is not None:
            return bad
        return {"enabled": client.enabled()}

    @router.get("/api/knowledge/spaces")
    async def knowledge_spaces(request: Request):
        if (bad := _guard(request)) is not None:
            return bad
        if not client.enabled():
            return _unavailable()
        resp, err, code = _rag_call(request, "GET", "/api/wiki/spaces")
        if resp is None:
            return JSONResponse({"error": err}, status_code=code)
        return JSONResponse(resp.json(), status_code=resp.status_code)

    @router.get("/api/knowledge/wiki")
    async def knowledge_wiki(request: Request, space_id: str | None = Query(None)):
        if (bad := _guard(request)) is not None:
            return bad
        if not client.enabled():
            return _unavailable()
        params = {"space_id": space_id} if space_id else None
        resp, err, code = _rag_call(request, "GET", "/api/wiki", params=params)
        if resp is None:
            return JSONResponse({"error": err}, status_code=code)
        return JSONResponse(resp.json(), status_code=resp.status_code)

    @router.get("/api/knowledge/wiki/{page_id}")
    async def knowledge_wiki_page(request: Request, page_id: str):
        if (bad := _guard(request)) is not None:
            return bad
        if not client.enabled():
            return _unavailable()
        resp, err, code = _rag_call(request, "GET", f"/api/wiki/{page_id}")
        if resp is None:
            return JSONResponse({"error": err}, status_code=code)
        return JSONResponse(resp.json(), status_code=resp.status_code)

    @router.get("/api/knowledge/search")
    async def knowledge_search(request: Request, q: str = Query(""), top_k: int = Query(5)):
        if (bad := _guard(request)) is not None:
            return bad
        if not client.enabled():
            return _unavailable()
        query = (q or "").strip()
        if not query:
            return JSONResponse({"results": [], "total": 0}, status_code=200)
        resp, err, code = _rag_call(
            request, "POST", "/api/search",
            json_body={"query": query, "top_k": max(1, min(int(top_k or 5), 20)), "mode": "fast"},
        )
        if resp is None:
            return JSONResponse({"error": err}, status_code=code)
        return JSONResponse(resp.json(), status_code=resp.status_code)

    return router
