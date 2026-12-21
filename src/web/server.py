import asyncio
import contextlib
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
import uuid
from datetime import datetime
from typing import Any

import httpx
import jwt
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

from utils.env_guard import is_production, require_secret
from web import sso_auth, sso_proxy

logger = logging.getLogger("agent.web")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

# 桌面端自动更新源目录(公开静态文件: latest.yml + 安装包, 容器内 /app/updates/desktop)
UPDATES_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "updates", "desktop")

# ---- JWT Secret（持久化，重启不失效）----
_jwt_secret: str = ""
def _load_jwt_secret() -> str:
    global _jwt_secret
    if _jwt_secret:
        return _jwt_secret
    s = require_secret("JWT_SECRET", os.environ.get("JWT_SECRET", "")) or ""
    if s:
        _jwt_secret = s
        return s
    # fallback：读 config/jwt_secret，不存在则生成
    import secrets as _secrets
    f = os.path.join(os.path.dirname(__file__), "..", "..", "config", "jwt_secret")
    try:
        with open(f, encoding="utf-8") as fh:
            _jwt_secret = fh.read().strip()
        if _jwt_secret:
            return _jwt_secret
    except FileNotFoundError:
        pass
    _jwt_secret = _secrets.token_hex(32)
    with open(f, "w", encoding="utf-8") as fh:
        fh.write(_jwt_secret)
    return _jwt_secret


def _initial_admin_password() -> str:
    """首次初始化 admin 的口令:生产必须显式配置;开发缺省时随机生成并仅打印一次。"""
    configured = os.environ.get("AGENT_ADMIN_PASSWORD", "")
    if configured:
        return require_secret("AGENT_ADMIN_PASSWORD", configured) or ""
    if is_production():
        raise RuntimeError("环境变量 AGENT_ADMIN_PASSWORD 未配置,生产环境拒绝创建默认管理员")
    generated = secrets.token_urlsafe(12)
    logger.warning(
        "未配置 AGENT_ADMIN_PASSWORD,已生成一次性 admin 口令: %s (仅本次打印,请设置 AGENT_ADMIN_PASSWORD)",
        generated,
    )
    return generated


def _session_ttl_seconds() -> int:
    """本地会话有效期(秒),默认 12 小时;SSO access token 的寿命另由 SSO 侧控制。"""
    try:
        seconds = int(os.environ.get("AGENT_SESSION_TTL_SECONDS", "43200"))
    except ValueError:
        return 43200
    return seconds if seconds > 0 else 43200


def create_jwt(user: dict, expires_seconds: int | None = None) -> str:
    if expires_seconds is None:
        expires_seconds = _session_ttl_seconds()
    import time
    payload = {"uid": user["id"], "name": user["name"], "role": user["role"],
               "work_id": user.get("work_id") or "",
               "exp": int(time.time()) + expires_seconds}
    return jwt.encode(payload, _load_jwt_secret(), algorithm="HS256")


def decode_jwt(token: str) -> dict:
    return jwt.decode(token, _load_jwt_secret(), algorithms=["HS256"])


def _verify_cred(cred: str) -> bool:
    """校验凭证是否为有效 agent JWT 或 SSO(RS256) token。"""
    try:
        decode_jwt(cred)
        return True
    except Exception:
        pass
    try:
        sso_auth.verify_sso_token(cred)
        return True
    except Exception:
        return False


def deliver_ask_answer(fut, value) -> bool:
    """跨事件循环安全地完成 future: 用 loop.call_soon_threadsafe 唤醒目标循环。

    ask_user 经工具线程池在独立事件循环里创建 future 并等待(见 tools.ask_user /
    tools.ToolRegistry._execute_in_worker)，而 /api/chat/answer 运行在主事件循环；
    直接 fut.set_result() 只把回调排进目标循环的 ready 队列、不唤醒其 selector，
    回答会一直不被处理直到工具超时(线上 ask 卡死)。call_soon_threadsafe 会写入
    self-pipe 唤醒目标循环，保证回答及时投递。
    返回 False 表示 future 不存在/已完成/所属循环已关闭，调用方按“已过期”处理。
    """
    if fut is None or fut.done():
        return False
    loop = fut.get_loop()
    if loop.is_closed():
        return False

    def _set_if_pending():
        # 调度与执行之间存在竞态(bridge 可能刚好超时取消 future), 执行侧再查一次
        if not fut.done():
            fut.set_result(value)

    try:
        loop.call_soon_threadsafe(_set_if_pending)
        return True
    except RuntimeError:
        return False


class _BodyLimitMiddleware:
    """纯 ASGI 请求体上限(2MB)。替代 BaseHTTPMiddleware, 规避并发 cancel-scope 崩溃。"""

    def __init__(self, app, max_body: int = 2 * 1024 * 1024):
        self.app = app
        self.max_body = max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] in ("POST", "PUT", "PATCH"):
            for name, value in scope["headers"]:
                if name == b"content-length":
                    try:
                        if int(value) > self.max_body:
                            body = json.dumps({"error": "Payload too large"}).encode()
                            await send({
                                "type": "http.response.start",
                                "status": 413,
                                "headers": [(b"content-type", b"application/json")],
                            })
                            await send({"type": "http.response.body", "body": body})
                            return
                    except ValueError:
                        pass
                    break
        await self.app(scope, receive, send)


class _AuthMiddleware:
    """纯 ASGI 鉴权: /api/* (非 /api/auth/*) 需有效 Bearer(agent JWT 或 SSO token)。

    GET SSE(/api/logs/stream) 例外: EventSource 无法携带 Authorization 头,
    前端按旧版约定把 token 放查询参数 ?token=..., 故该路径额外放行 query token。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope["method"]
        path = scope["path"]
        if method == "OPTIONS" or os.environ.get("WEBUI_DISABLE_AUTH") == "1":
            await self.app(scope, receive, send)
            return
        if path.startswith("/api/") and not path.startswith("/api/auth/"):

            svc = os.environ.get("AGENT_SERVICE_TOKEN", "")
            headers = dict((k.decode("latin1").lower(), v.decode("latin1")) for k, v in scope["headers"])
            if svc and headers.get("x-service-token") == svc:
                await self.app(scope, receive, send)
                return
            h = headers.get("authorization", "")
            ok = h.startswith("Bearer ") and _verify_cred(h[7:])
            if not ok and method == "GET" and path == "/api/logs/stream":
                # EventSource SSE: 读取 ?token= 查询参数作为 Bearer 兜底(仅此 GET 端点)
                qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode("latin1"))
                t = qs.get("token")
                if t and _verify_cred(t[0]):
                    ok = True
            if not ok:
                err = json.dumps({"error": "Invalid or expired token"}).encode()
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json")],
                })
                await send({"type": "http.response.body", "body": err})
                return
        await self.app(scope, receive, send)


def _sso_claim_email(claims: dict) -> str:
    """SSO claims 里的邮箱(LDAP mail),归一化为小写;缺失/非法返回空串。"""
    v = claims.get("email")
    return str(v).strip().lower() if isinstance(v, str) and v.strip() else ""


_SSO_USER_COLS = "id, name, work_id, department, role, status, email, phone, dingtalk_id"


def _sso_claim_mobile(claims: dict) -> str:
    """SSO claims 里的手机号(mobile); 缺失/非法返回空串。"""
    v = claims.get("mobile")
    return str(v).strip() if isinstance(v, str) and v.strip() else ""


def _sso_user_payload(row) -> dict:
    """把 rbac_users 行转成鉴权 payload。name=姓名(展示), work_id=工号(身份/市场用户名)。"""
    keys = row.keys()
    return {"id": row["id"], "name": row["name"], "work_id": row["work_id"] or "",
            "department": row["department"],
            "role": row["role"], "status": row["status"],
            # sqlite3.Row 的 in 判断的是值而非键, 必须用 row.keys()
            "email": (row["email"] or "") if "email" in keys else "",
            "phone": (row["phone"] or "") if "phone" in keys else "",
            "dingtalk_id": (row["dingtalk_id"] or "") if "dingtalk_id" in keys else ""}


def _user_name_for_uid(uid) -> str:
    """按 uid 查姓名(rbac_users.name, 即展示名); 查不到/为空返回空串。"""
    try:
        from storage.storage import get_storage
        storage = get_storage()
        if not storage or str(uid) in ("", "0", "None") or not str(uid).isdigit():
            return ""
        with storage.get_connection() as conn:
            row = conn.execute(
                "SELECT name FROM rbac_users WHERE id = ?", (int(uid),)
            ).fetchone()
        return (row["name"] or "") if row else ""
    except Exception:
        return ""


def _user_identity_for_uid(uid) -> dict:
    """按 uid 查 {name(姓名), work_id(工号)}; 查不到/非数字返回空字段。"""
    try:
        from storage.storage import get_storage
        storage = get_storage()
        if not storage or str(uid) in ("", "0", "None") or not str(uid).isdigit():
            return {"name": "", "work_id": ""}
        with storage.get_connection() as conn:
            row = conn.execute(
                "SELECT name, work_id FROM rbac_users WHERE id = ?", (int(uid),)
            ).fetchone()
        return {"name": (row["name"] or ""), "work_id": (row["work_id"] or "")} if row \
            else {"name": "", "work_id": ""}
    except Exception:
        return {"name": "", "work_id": ""}


def _sso_claim_name(claims: dict) -> str:
    """从 SSO claims 取中文名(name); 非空才返回。"""
    return str(claims.get("name") or "").strip()


def _sso_bind_dingtalk(storage, uid: int, claims: dict):
    """登录成功后按 claims.dingtalk 自动绑钉钉身份(幂等, 已绑/异常静默)。

    identities 行为身份权威源, 同时把 rbac_users.dingtalk_id 冗余列双写(供免联表读取)。
    """
    dt = claims.get("dingtalk")
    if dt is None:
        return
    dt = str(dt).strip()
    if not dt:
        return
    try:
        from security.rbac import RBACManager
        RBACManager(storage).bind_identity(uid, "dingtalk", dt)
        with storage.get_connection() as conn:
            conn.execute(
                "UPDATE rbac_users SET dingtalk_id=?, updated_at=datetime('now') WHERE id=?",
                (dt, uid),
            )
            conn.commit()
        logger.info(f"[sso] 已自动绑定钉钉身份(uid={uid}, dingtalk={dt})")
    except Exception as e:
        logger.warning(f"[sso] 自动绑定钉钉失败(uid={uid}, dingtalk={dt}): {e}")


def _sso_ensure_department_registered(storage, dept: str):
    """部门注册表(rbac_departments)兜底建档: SSO 登录带来的部门缺失时自动创建(幂等)。

    已存在则保留原描述/主管(INSERT OR IGNORE); 建档失败仅告警, 不影响登录。
    """
    if not dept:
        return
    try:
        from security.rbac import RBACManager
        RBACManager(storage).create_department(dept)
    except Exception as e:
        logger.warning(f"[sso] 部门注册表建档失败(dept={dept}): {e}")


def _sso_sync_department(storage, uid: int, row, claims: dict):
    """SSO 为部门权威源: claims.dept 非空且与当前不同则回写(与 market 侧登录同语义)。

    非空 dept 同时确保部门注册表存在(缺失自动建档, 幂等);
    空/缺 dept 一律保留管理员手工填写的值; 返回回写后的 rbac_users 行(无变化原样返回)。
    """
    dept = sso_auth.sso_user_department(claims)
    if not dept:
        return row
    _sso_ensure_department_registered(storage, dept)
    if (row["department"] or "") == dept:
        return row
    with storage.get_connection() as conn:
        conn.execute(
            "UPDATE rbac_users SET department=?, updated_at=datetime('now') WHERE id=?",
            (dept, uid),
        )
        conn.commit()
        return conn.execute(
            f"SELECT {_SSO_USER_COLS} FROM rbac_users WHERE id = ?", (uid,)
        ).fetchone()


def _sso_sync_name(storage, uid: int, row, claims: dict):
    """SSO 为姓名权威源: claims.name 非空且与当前 name(=姓名) 不同则回写。

    空/缺 name 一律保留现有姓名; 返回回写后的 rbac_users 行(无变化原样返回)。
    """
    claim_name = _sso_claim_name(claims)
    if not claim_name or claim_name == (row["name"] or ""):
        return row
    with storage.get_connection() as conn:
        conn.execute(
            "UPDATE rbac_users SET name=?, updated_at=datetime('now') WHERE id=?",
            (claim_name, uid),
        )
        conn.commit()
        return conn.execute(
            f"SELECT {_SSO_USER_COLS} FROM rbac_users WHERE id = ?", (uid,)
        ).fetchone()


def _sso_sync_email(storage, uid: int, row, claims: dict):
    """SSO 为邮箱权威源: claims.email 非空且与当前不同则回写 rbac_users.email。

    空/缺 email 一律保留现有值; 写入前归一化为小写(与邮箱优先匹配同口径)。
    返回回写后的 rbac_users 行(无变化原样返回)。
    """
    claim_email = _sso_claim_email(claims)
    if not claim_email or claim_email == (row["email"] or "").lower():
        return row
    with storage.get_connection() as conn:
        conn.execute(
            "UPDATE rbac_users SET email=?, updated_at=datetime('now') WHERE id=?",
            (claim_email, uid),
        )
        conn.commit()
        return conn.execute(
            f"SELECT {_SSO_USER_COLS} FROM rbac_users WHERE id = ?", (uid,)
        ).fetchone()


def _sso_sync_phone(storage, uid: int, row, claims: dict):
    """SSO 为手机号权威源: claims.mobile 非空且与当前不同则回写 rbac_users.phone。

    空/缺 mobile 一律保留现有值(管理员手工填写不覆盖); 返回回写后的 rbac_users 行。
    """
    claim_mobile = _sso_claim_mobile(claims)
    if not claim_mobile or claim_mobile == (row["phone"] or ""):
        return row
    with storage.get_connection() as conn:
        conn.execute(
            "UPDATE rbac_users SET phone=?, updated_at=datetime('now') WHERE id=?",
            (claim_mobile, uid),
        )
        conn.commit()
        return conn.execute(
            f"SELECT {_SSO_USER_COLS} FROM rbac_users WHERE id = ?", (uid,)
        ).fetchone()


def _sso_lookup_user(sub: str) -> dict | None:
    """按 SSO sub(工号) 查 rbac_users(work_id=sub), 返回 auth 形状; 不存在/禁用返回 None。"""
    from storage.storage import get_storage

    storage = get_storage()
    if not storage:
        return None
    with storage.get_connection() as conn:
        row = conn.execute(
            f"SELECT {_SSO_USER_COLS} FROM rbac_users WHERE work_id = ?",
            (sub,),
        ).fetchone()
    if not row or row["status"] != "active":
        return None
    return _sso_user_payload(row)


def _sso_ensure_user(sub: str, claims: dict) -> dict:
    """SSO 登录: 保证 work_id=sub(工号) 的用户存在并返回(name=姓名)。

    1. 按 work_id=sub 命中 → 直接返回(姓名/邮箱/部门按 SSO 权威源回写);
    2. 未命中: 邮箱优先(系统自建账号的 name 未必是工号, 邮箱/LDAP mail 是最可靠对齐键)
       → 命中即补 work_id=sub, 与"姓名合并"同语义, 避免同一人两份账号;
       再按 name=claims.name(老账号姓名) 找历史账号 → 补 work_id=sub(保留 role/dept/
       status/钉钉绑定/历史);
    3. 都未命中 → 新建 name=claims.name / work_id=sub 用户。
    命中已有账号时以 SSO 为权威源: claims.name/claims.email/claims.dept 非空且不同则回写
    (空值保留手工值); 非空 dept 在部门注册表缺失时自动建档。老账号(命中但)被禁用一律抛
    403; 登录成功且 claims 含 dingtalk 时自动绑钉钉。
    """
    from security.rbac import RBACManager
    from storage.storage import get_storage

    storage = get_storage()
    if not storage:
        raise HTTPException(status_code=500, detail="storage unavailable")
    claim_name = _sso_claim_name(claims)

    def _row_by(conn, col: str, value: str):
        return conn.execute(
            f"SELECT {_SSO_USER_COLS} FROM rbac_users WHERE {col} = ?", (value,)
        ).fetchone()

    def _refresh(conn, uid: int):
        return conn.execute(
            f"SELECT {_SSO_USER_COLS} FROM rbac_users WHERE id = ?", (uid,)
        ).fetchone()

    def _sync_all(uid: int, row):
        row = _sso_sync_name(storage, uid, row, claims)
        row = _sso_sync_email(storage, uid, row, claims)
        row = _sso_sync_phone(storage, uid, row, claims)
        row = _sso_sync_department(storage, uid, row, claims)
        # 钉钉绑定 + dingtalk_id 双写后重取行, 保证返回 payload 含最新映射
        _sso_bind_dingtalk(storage, uid, claims)
        with storage.get_connection() as conn:
            return _refresh(conn, uid)

    # 1) 按工号(work_id)查(常规路径)
    with storage.get_connection() as conn:
        row = _row_by(conn, "work_id", sub)
    if row:
        if row["status"] != "active":
            raise HTTPException(status_code=403, detail="账号已被禁用")
        uid = row["id"]
        return _sso_user_payload(_sync_all(uid, row))

    # 2) 邮箱优先: 命中即补 work_id=sub, 避免同一人两份账号
    claim_email = _sso_claim_email(claims)
    if claim_email:
        with storage.get_connection() as conn:
            email_row = conn.execute(
                f"SELECT {_SSO_USER_COLS} FROM rbac_users WHERE lower(email) = ?", (claim_email,)
            ).fetchone()
        if email_row:
            if email_row["status"] != "active":
                raise HTTPException(status_code=403, detail="账号已被禁用")
            uid = email_row["id"]
            with storage.get_connection() as conn:
                if (email_row["work_id"] or "") != sub:
                    conn.execute(
                        "UPDATE rbac_users SET work_id=?, updated_at=datetime('now') WHERE id=?",
                        (sub, uid),
                    )
                if not email_row["email"]:
                    conn.execute(
                        "UPDATE rbac_users SET email=?, updated_at=datetime('now') WHERE id=?",
                        (claim_email, uid),
                    )
                conn.commit()
                email_row = _refresh(conn, uid)
            return _sso_user_payload(_sync_all(uid, email_row))

    # 3) 未命中: 按姓名找老账号 → 补工号(双账号合并, 保留其余列)
    if claim_name:
        with storage.get_connection() as conn:
            old_row = _row_by(conn, "name", claim_name)
        if old_row:
            if old_row["status"] != "active":
                raise HTTPException(status_code=403, detail="账号已被禁用")
            uid = old_row["id"]
            with storage.get_connection() as conn:
                if (old_row["work_id"] or "") != sub:
                    conn.execute(
                        "UPDATE rbac_users SET work_id=?, updated_at=datetime('now') WHERE id=?",
                        (sub, uid),
                    )
                conn.commit()
                merged = _refresh(conn, uid)
            return _sso_user_payload(_sync_all(uid, merged))

    # 4) 都未命中: 新建 name=姓名, work_id=工号
    dept = sso_auth.sso_user_department(claims)
    role = sso_auth.sso_user_role(claims)
    rbac = RBACManager(storage)
    uid = rbac.create_user(name=claim_name or sub, work_id=sub, department=dept, role=role,
                           phone=_sso_claim_mobile(claims))
    _sso_ensure_department_registered(storage, dept)
    # 随机不可登录密码(SSO 用户不走密码登录)
    import secrets as _secrets
    storage.set_user_password(uid, _secrets.token_urlsafe(24))
    if claim_email:
        with storage.get_connection() as conn:
            conn.execute("UPDATE rbac_users SET email=? WHERE id=?", (claim_email, uid))
            conn.commit()
    _sso_bind_dingtalk(storage, uid, claims)
    with storage.get_connection() as conn:
        return _sso_user_payload(_refresh(conn, uid))


def _sse(payload: dict) -> str:
    """格式化一条 SSE 事件"""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


class LogStreamHandler(logging.Handler):
    """把日志记录广播给所有 SSE 订阅者。

    日志可能来自任意线程（主事件循环 / 存储写线程 / 钉钉 stream 等），
    故用 loop.call_soon_threadsafe 把投递动作调度回事件循环线程，
    确保 asyncio.Queue 的操作线程安全。
    """

    def __init__(self, loop: asyncio.AbstractEventLoop | None = None):
        super().__init__()
        self._subscribers: set[asyncio.Queue] = set()
        self._loop = loop
        self._lock = threading.Lock()

    def set_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        with self._lock:
            self._subscribers.discard(q)

    def emit(self, record: logging.LogRecord):
        try:
            line = self.format(record)
            loop = self._loop
            with self._lock:
                subs = list(self._subscribers)
            if not loop or not subs:
                return
            for q in subs:
                loop.call_soon_threadsafe(self._safe_put, q, line)
        except Exception:
            pass

    def _safe_put(self, q: asyncio.Queue, line: str):
        with contextlib.suppress(asyncio.QueueFull):
            q.put_nowait(line)  # 订阅者消费过慢则丢弃，防止积压撑爆内存


class ChatSession:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.created_at = datetime.now().isoformat()
        self.is_streaming = False
        self.stream_started_at: str | None = None
        # 当前执行阶段（工具/子代理等，供「运行中」接口展示；非流式/未命中则空串）
        self.stage: str = ""
        self.messages: list[dict[str, Any]] = []
        # 保护 messages 列表：并发请求下 append/读取会竞态（迭代时被修改报错）
        self._lock = threading.Lock()

    def add_message(self, role: str, content: str):
        with self._lock:
            self.messages.append({"role": role, "content": content, "time": datetime.now().isoformat()})

    def set_stage(self, stage: str):
        with self._lock:
            self.stage = stage or ""

    def start_stream(self):
        with self._lock:
            self.is_streaming = True
            self.stream_started_at = datetime.now().isoformat()
            self.stage = ""

    def stop_stream(self):
        with self._lock:
            self.is_streaming = False
            self.stream_started_at = None
            self.stage = ""

    def message_count(self) -> int:
        with self._lock:
            return len(self.messages)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.messages)


class WebServer:
    """FastAPI Web 服务。

    与旧 Flask 版本的关键差异：整个服务运行在 agent 的 asyncio 事件循环内，
    路由为 async，可直接 `await agent.run(...)`，彻底消除了原先
    独立线程 + asyncio.run_coroutine_threadsafe 跨线程调用的复杂度与隐患。
    """

    MAX_WEB_SESSIONS = 500

    def __init__(self, host: str = "0.0.0.0", port: int = 8080, loop: asyncio.AbstractEventLoop = None):
        self.host = host
        self.port = port
        self.agent = None
        self._kanban = None
        self.loop: asyncio.AbstractEventLoop | None = loop
        self._app: FastAPI = FastAPI(title="Agent Web UI", docs_url="/api/docs")
        self._server: uvicorn.Server | None = None
        self._sessions: dict[str, ChatSession] = {}
        self._session_owners: dict[str, str] = {}  # session_id -> 归属 tag(web:{uid})
        self._session_owner_names: dict[str, str] = {}  # session_id -> 归属人姓名
        self._session_lock = threading.Lock()
        self._started_at = datetime.now().isoformat()
        self._pool = None  # 可选: 多用户 Worker 池(AGENT_WEB_POOL_SIZE>0 启用)
        self._webhook_runtime = None  # webhook 任务续跑句柄(register 时设置)
        # SSE 双向追问: ask_id -> {"future", "tag", "question"}
        self._pending_asks: dict[str, dict] = {}
        # 对话级限流: tag -> 近一分钟消息时间戳
        self._msg_windows: dict[str, list[float]] = {}
        # 日志流 handler：把 agent 日志广播给 /api/logs/stream 订阅者
        self._log_handler = LogStreamHandler()
        self._log_handler.setFormatter(
            logging.Formatter("[%(name)s] %(levelname)s %(message)s")
        )
        self._setup_routes()

    def set_agent(self, agent):
        self.agent = agent
        # 多用户隔离 worker 池：AGENT_WEB_POOL_SIZE>0 时每个用户独立 Agent/workspace。
        # 优先级: env AGENT_WEB_POOL_SIZE > config.json web.pool_size > 0(关闭)
        try:
            _size_env = os.environ.get("AGENT_WEB_POOL_SIZE", "")
            if _size_env == "":
                try:
                    from settings import get_settings
                    _size = int(get_settings().get("web.pool_size", 0) or 0)
                except Exception:
                    _size = 0
            else:
                _size = int(_size_env)
        except (TypeError, ValueError):
            _size = 0
        if agent is not None and _size > 0:
            try:
                from web.worker_pool import WebUserWorkerPool
                _ov_env = os.environ.get("AGENT_WEB_POOL_OVERFLOW", "").strip()
                _overflow = int(_ov_env) if _ov_env else None  # None=默认翻倍
                _timeout = float(os.environ.get("AGENT_WEB_POOL_ACQUIRE_TIMEOUT", "20") or "20")
                self._pool = WebUserWorkerPool(
                    agent, max_workers=_size, overflow=_overflow, acquire_timeout=_timeout)
                logger.info(f"Web 多用户 Worker 池启用: 容量={_size}，"
                            f"overflow={self._pool.overflow}，按用户隔离 workspace/上下文")
            except Exception as e:
                logger.error(f"Web Worker 池初始化失败，回退单实例: {e}")
                self._pool = None
        else:
            self._pool = None

    async def _agent_for_web(self, auth: dict, scope: str = ""):
        """按入口选择执行 agent。

        scope='company' → root(零号员工, 企业单例); 其它 → 池启用时按用户分配 worker(员工助手)。
        返回 (执行 agent, 释放tag)。
        """
        if (scope or "").strip().lower() == "company":
            return self.agent, ""
        pool = getattr(self, "_pool", None)
        if pool is not None and pool.enabled:
            uid = str(auth.get("uid", "anon"))
            tag = WebServer._owner_tag(uid)
            try:
                agent = await pool.acquire(tag, uid,
                                           auth.get("name", ""))
                return agent, tag
            except Exception as e:
                if type(e).__name__ == "PoolBusyError":
                    raise
                logger.error(f"Web Worker 分配失败({tag}): {e}")
                return self.agent, ""
        return self.agent, ""

    def _release_web_agent(self, tag: str):
        pool = getattr(self, "_pool", None)
        if pool is not None and tag:
            try:
                pool.release(tag)
            except Exception as e:
                logger.warning(f"Web Worker 释放失败({tag}): {e}")

    async def refresh_user_platform(self, uid) -> bool:
        """P4: 安装/启停/卸载后立即刷新该用户 worker 的平台工具集。

        只刷新「已存在」的 worker(不新建; worker 不存在则下次会话自然生效)。
        池关闭/无平台轨时返回 False, 异常仅告警。
        """
        pool = getattr(self, "_pool", None)
        getter = getattr(pool, "get_existing_agent", None)
        if not callable(getter):
            return False
        tag = WebServer._owner_tag(str(uid))
        agent = getter(tag)
        if agent is None:
            return False
        try:
            okay = bool(await agent.refresh_platform_installations())
            logger.info(f"用户平台安装刷新({tag}): success={okay}")
            return okay
        except Exception as e:
            logger.warning(f"用户平台安装刷新失败({tag}): {e}")
            return False

    def _pool_run_started(self, rel_tag: str, session_id: str, started_at: str = ""):
        """运行开始：把会话登记到其用户 worker（池模式「运行中」主数据源）。"""
        pool = getattr(self, "_pool", None)
        if pool is None or not pool.enabled or not rel_tag:
            return
        try:
            pool.register_run(rel_tag, session_id,
                              started_at=started_at, model=self._exec_model())
        except Exception as e:
            logger.warning(f"Pool run 登记失败({rel_tag}/{session_id}): {e}")

    def _pool_run_finished(self, rel_tag: str, session_id: str):
        """运行结束：注销 worker 运行登记（幂等）。"""
        pool = getattr(self, "_pool", None)
        if pool is None or not pool.enabled or not rel_tag:
            return
        try:
            pool.unregister_run(rel_tag, session_id)
        except Exception as e:
            logger.warning(f"Pool run 注销失败({rel_tag}/{session_id}): {e}")

    def _exec_model(self) -> str:
        """当前执行模型（web 会话共享 root/worker 的同一 LLM client）。"""
        try:
            return getattr(getattr(self.agent, "client", None), "model", "") or ""
        except Exception:
            return ""

    def set_panel(self, panel):
        self._kanban = panel

    def set_kanban(self, kanban_board):
        self._kanban = kanban_board

    # ------------------------------------------------------------------ #
    #  会话所有权辅助（web 命名空间 + 审计归属）
    # ------------------------------------------------------------------ #

    @staticmethod
    def _owner_tag(uid) -> str:
        """web 渠道会话归属 tag（与 messages.user_id 一致）: web:{uid}"""
        return f"web:{uid}"

    @staticmethod
    def _tag_uid(tag: str) -> str:
        """从归属 tag（``{channel}:{uid}``）解析 agent 用户 uid；兼容裸 uid 形态。"""
        tag = str(tag or "")
        return tag.split(":", 1)[1] if ":" in tag else tag

    @staticmethod
    def _same_owner(a: str, b: str) -> bool:
        """判断两个归属标识是否为同一 agent 用户（跨渠道等价）。

        归属 tag 形如 ``{channel}:{uid}``（web:3 / dingtalk:3，uid 均为
        rbac_users.id）。比较时忽略渠道前缀，使同一 agent 用户在 web/钉钉等
        渠道的会话互相可见；也兼容历史裸 uid 形态（3 vs web:3）。
        """
        def _agent_id(x: str) -> str:
            x = str(x)
            return x.split(":", 1)[1] if ":" in x else x
        return bool(a) and bool(b) and _agent_id(a) == _agent_id(b)

    @staticmethod
    def _owner_name_for(uid: str, name: str = "") -> str:
        return name or uid

    def _ask_timeout_seconds(self) -> float:
        """解析 AGENT_WEB_ASK_TIMEOUT(秒); 非法/非正回退 300 并告警。"""
        raw = os.environ.get("AGENT_WEB_ASK_TIMEOUT", "300") or "300"
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 0.0
        if value <= 0:
            logger.warning(f"AGENT_WEB_ASK_TIMEOUT={raw!r} 非法, 回退 300s")
            return 300.0
        return value

    def _make_ask_bridge(self, q: asyncio.Queue, owner_tag: str):
        """构造 SSE 双向追问桥: agent 调 ask_user 时暂停并等前端回答。

        q 属于构造 bridge 的事件循环(main loop), 而 bridge 实际可能在工具线程池
        的独立事件循环里被调用(见 tools.ToolRegistry._execute_in_worker): 跨循环
        直接 await q.put 只会 append、不唤醒 q 所属循环的 selector, 提问会被 SSE
        读取侧的 15s q.get 兜底拖住才到前端。故投递统一走所属循环的
        call_soon_threadsafe(q.put_nowait, ...)(同循环调用同样安全且立即唤醒
        selector); 所属循环已关闭/调度失败时记 warning 并回退 await q.put,
        保证不丢消息。正常回答/超时/取消三条路径都有日志; 取消必须向上传播
        (re-raise), 不能吞掉 CancelledError。
        """
        _timeout = self._ask_timeout_seconds()
        try:
            owner_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            owner_loop = None  # 非事件循环上下文构造(理论不存在): 回退直接入队

        def _schedule_ask(item) -> bool:
            """把 ask 事件调度回 q 所属事件循环; 不可调度返回 False。"""
            if owner_loop is None or owner_loop.is_closed():
                return False
            try:
                owner_loop.call_soon_threadsafe(q.put_nowait, item)
                return True
            except RuntimeError as e:
                logger.warning(f"ask 事件跨循环投递失败({e}), 回退直接入队")
                return False

        async def bridge(question: str, options: list, default: str):
            ask_id = uuid.uuid4().hex
            fut = asyncio.get_event_loop().create_future()
            self._pending_asks[ask_id] = {
                "future": fut, "tag": owner_tag,
                "question": str(question)[:200],
            }
            try:
                item = ("sse", ("ask", {
                    "ask_id": ask_id, "question": question,
                    "options": list(options or []), "default": default or "",
                }))
                if not _schedule_ask(item):
                    await q.put(item)
                try:
                    answer = await asyncio.wait_for(fut, timeout=_timeout)
                    logger.info(f"ask {ask_id[:8]} 已收到回答: {str(answer)[:40]!r}")
                    return answer
                except asyncio.TimeoutError:
                    logger.warning(f"ask {ask_id[:8]} 等待回答超时，使用默认值")
                    return default or ""
                except asyncio.CancelledError:
                    logger.warning(f"ask {ask_id[:8]} 被取消(前端断开或任务取消)")
                    raise
            finally:
                self._pending_asks.pop(ask_id, None)

        return bridge

    def _record_owner(self, session_id: str, tag: str, name: str = ""):
        with self._session_lock:
            if self._session_owners.get(session_id) is None:
                self._session_owners[session_id] = tag
            if session_id not in self._session_owner_names:
                self._session_owner_names[session_id] = name or tag

    def _session_access(self, session_id: str, tag: str, admin: bool) -> str:
        """返回该会话对当前用户的访问级别: allow / deny（admin 恒 allow 只读语义由调用方掌握）。

        钉钉群共享根（dingtalk_group:...）历史为参与者 + admin 可见：凡根下 messages
        出现过 user_id='dingtalk:{uid}' 的成员(经 web/钉钉等 tag 归到同一 agent uid)
        均可只读查看；非参与者 deny。单聊等其它会话沿用原单属主判定。
        """
        sid = str(session_id or "")
        if sid.startswith("dingtalk_group:"):
            if admin:
                return "allow"
            uid = WebServer._tag_uid(tag)
            if not uid or not str(uid).isdigit():
                return "deny"
            try:
                from storage.storage import get_storage as _gs
                _storage = _gs()
                if _storage and _storage.is_dingtalk_group_participant(sid, int(uid)):
                    return "allow"
            except Exception:
                pass
            return "deny"
        with self._session_lock:
            mem_owner = self._session_owners.get(session_id)
        if mem_owner is not None:
            if admin or WebServer._same_owner(mem_owner, tag):
                return "allow"
            return "deny"
        try:
            from storage.storage import get_storage
            storage = get_storage()
            db_owner = storage.get_message_owner(session_id) if storage else ""
        except Exception:
            db_owner = ""
        if db_owner:
            return "allow" if (admin or WebServer._same_owner(db_owner, tag)) else "deny"
        # 无任何归属记录：允许当前用户认领（会话尚为新建或纯旧数据）
        return "allow"

    def _owner_display(self, session_id: str, tag: str) -> dict:
        """解析会话归属展示信息 {uid, name, work_id, tag}。

        tag 形如 {channel}:{uid}; name 为姓名(内存记录 > DB name > uid),
        work_id 为工号(DB), 供前端展示与识别。
        """
        uid = WebServer._tag_uid(tag)
        mem = self._session_owner_names.get(session_id, "")
        db_name, db_work_id = "", ""
        try:
            from storage.storage import get_storage
            storage = get_storage()
            if storage and uid.isdigit():
                with storage.get_connection() as conn:
                    row = conn.execute(
                        "SELECT name, work_id FROM rbac_users WHERE id = ?",
                        (int(uid),)).fetchone()
                if row:
                    db_name, db_work_id = row["name"] or "", row["work_id"] or ""
        except Exception:
            db_name = db_work_id = ""
        name = db_name or mem or uid
        return {"uid": uid, "tag": tag, "name": name, "work_id": db_work_id}

    def _user_display_name(self, tag: str) -> str:
        """按归属 tag 查询用户姓名(rbac_users.name); 查不到回退 tag, 用于管理端展示。"""
        uid = WebServer._tag_uid(tag)
        try:
            from storage.storage import get_storage
            storage = get_storage()
            if storage and str(uid).isdigit():
                with storage.get_connection() as conn:
                    row = conn.execute(
                        "SELECT name FROM rbac_users WHERE id = ?",
                        (int(uid),)).fetchone()
                if row and row["name"]:
                    return row["name"]
        except Exception:
            pass
        return tag

    def _cfg_int(self, key: str, env_key: str, default: int) -> int:
        try:
            from settings import get_settings
            val = int(get_settings().get(key, default) or default)
        except Exception:
            val = default
        _ev = os.environ.get(env_key, "").strip()
        if _ev:
            with contextlib.suppress(TypeError, ValueError):
                val = int(_ev)
        return max(1, val)

    def _user_rate_ok(self, tag: str) -> bool:
        """每用户每分钟消息数限流；放行则记录本次。"""
        limit = self._cfg_int("web.user_ratelimit_per_min", "AGENT_WEB_RATELIMIT_PER_MIN", 20)
        now = time.time()
        lst = self._msg_windows.setdefault(tag, [])
        lst[:] = [t for t in lst if now - t < 60]
        if len(lst) >= limit:
            return False
        lst.append(now)
        return True

    def _user_stream_capacity_ok(self, tag: str) -> bool:
        """每用户并发运行(正在流式/处理)的会话数上限。"""
        cap = self._cfg_int("web.user_max_concurrent_streams",
                            "AGENT_WEB_MAX_CONCURRENT_STREAMS", 2)
        with self._session_lock:
            cnt = sum(1 for sid, s in self._sessions.items()
                      if s.is_streaming
                      and WebServer._same_owner(self._session_owners.get(sid, ""), tag))
        return cnt < cap

    def live_sessions_snapshot(self) -> list[dict]:
        """内存态 Web 会话快照(含运行时长/归属)，供管理端实时观测。"""
        now = datetime.now()
        out = []
        with self._session_lock:
            items = list(self._sessions.items())
        for sid, cs in items:
            owner_tag = self._session_owners.get(sid, "")
            dur = 0
            if cs.is_streaming and cs.stream_started_at:
                try:
                    dur = int((now - datetime.fromisoformat(cs.stream_started_at)).total_seconds())
                except Exception:
                    dur = 0
            info = self._owner_display(sid, owner_tag)
            out.append({
                "id": sid, "is_streaming": cs.is_streaming,
                "created_at": cs.created_at, "duration_s": dur,
                "message_count": cs.message_count(),
                "uid": info["uid"], "owner": info["name"],
                "name": info["name"], "work_id": info["work_id"], "tag": info["tag"],
            })
        out.sort(key=lambda x: x["created_at"], reverse=True)
        return out

    def running_sessions_snapshot(self, admin: bool = False, tag: str = "") -> list[dict]:
        """「运行中」会话快照（正在执行 = 占用 Agent worker 的活跃会话）。

        判定口径：一次执行对应一次 start_stream()→stop_stream() 生命周期；
        worker 池启用时还会在 acquire 到的 worker 上登记 session_id：
        - 池模式：数据源 = 池登记 pool.running_sessions()（真实占着 worker 的
          会话，不受内存会话上限淘汰影响），与 metrics agent_running_streams 同源；
        - 单实例(池关闭)：数据源 = 内存 ChatSession.is_streaming（同 metrics）。
        - 跨渠道：钉钉/飞书/webhook/定时等经 MessageRouter.route 触发的执行另有
          进程级登记（channels.run_registry），无内存 ChatSession 也能被统计。
        三种来源按 session_id 去重合并；「worker」仅对真实占用池 worker 的会话为真。
        admin=True 返回全部；否则仅本人（同 agent 用户）。
        """
        if not admin and not tag:
            return []
        model = self._exec_model()
        pool_runs: dict[str, dict] = {}
        pool = getattr(self, "_pool", None)
        if pool is not None and pool.enabled:
            try:
                pool_runs = {r["session_id"]: r for r in pool.running_sessions()}
            except Exception as e:
                logger.warning(f"读取 pool 运行登记失败: {e}")
        router_runs: dict[str, dict] = {}
        try:
            from channels.run_registry import running_sessions as _router_runs
            router_runs = {r["session_id"]: r for r in _router_runs()}
        except Exception as e:
            logger.warning(f"读取渠道运行登记失败: {e}")
        now = datetime.now()
        with self._session_lock:
            mem_items = list(self._sessions.items())

        def _visible(owner_tag: str) -> bool:
            return admin or bool(owner_tag) and WebServer._same_owner(owner_tag, tag)

        def _source_tag(sid: str, mem_owner: str) -> str:
            """按 内存归属 > 池登记 > 渠道登记 的优先级取归属 tag。"""
            return (mem_owner
                    or pool_runs.get(sid, {}).get("tag", "")
                    or router_runs.get(sid, {}).get("tag", ""))

        def _source_started_at(sid: str, mem_started: str) -> str:
            return (mem_started
                    or pool_runs.get(sid, {}).get("started_at", "")
                    or router_runs.get(sid, {}).get("started_at", ""))

        out: list[dict] = []
        seen: set[str] = set()
        for sid, cs in mem_items:
            if (not cs.is_streaming and sid not in pool_runs and sid not in router_runs):
                continue  # 既非流式中也未占 worker/渠道执行 → 不算运行中
            owner_tag = _source_tag(sid, self._session_owners.get(sid, ""))
            if not _visible(owner_tag):
                continue
            started_at = _source_started_at(sid, cs.stream_started_at or "")
            stage = cs.stage if cs.is_streaming else ""
            out.append(self._running_item(sid, owner_tag, started_at, stage, model, now,
                                          on_worker=sid in pool_runs))
            seen.add(sid)
        # 池登记里已被内存淘汰的会话（极少见）：补全以免「正在执行」漏报
        for sid, r in pool_runs.items():
            if sid in seen:
                continue
            owner_tag = r.get("tag", "")
            if not _visible(owner_tag):
                continue
            out.append(self._running_item(sid, owner_tag, r.get("started_at", ""), "",
                                          r.get("model") or model, now, on_worker=True))
            seen.add(sid)
        # 渠道登记里无内存 ChatSession 的执行（钉钉/飞书/webhook 等，非池 worker）
        for sid, r in router_runs.items():
            if sid in seen:
                continue
            owner_tag = r.get("tag", "")
            if not _visible(owner_tag):
                continue
            out.append(self._running_item(sid, owner_tag, r.get("started_at", ""), "",
                                          r.get("model") or model, now, on_worker=False))
        out.sort(key=lambda x: x["started_at"], reverse=True)
        return out

    def _running_item(self, sid: str, owner_tag: str, started_at: str, stage: str,
                      model: str, now: datetime, on_worker: bool = False) -> dict:
        """组装单条「运行中」记录（稳定 JSON 字段，前端直接消费）。"""
        dur = 0
        if started_at:
            try:
                dur = int((now - datetime.fromisoformat(started_at)).total_seconds())
            except Exception:
                dur = 0
        info = self._owner_display(sid, owner_tag)
        channel = sid.split(":", 1)[0] if ":" in sid else "web"
        return {
            "id": sid,
            "conversation_id": sid,
            "channel": channel,
            "user": {"uid": info["uid"], "name": info["name"],
                     "work_id": info["work_id"]},
            "tag": info["tag"],
            "started_at": started_at,
            "duration_s": dur,
            "stage": stage,
            "model": model,
            "is_streaming": True,
            "worker": bool(on_worker),
        }

    def _get_or_create_session(self, session_id: str) -> ChatSession:
        """获取或创建 Web 会话，带线程安全与上限淘汰（防止内存无限增长）。"""
        with self._session_lock:
            if session_id not in self._sessions:
                if len(self._sessions) >= self.MAX_WEB_SESSIONS:
                    oldest = min(self._sessions.values(), key=lambda s: s.created_at)
                    self._sessions.pop(oldest.session_id, None)
                self._sessions[session_id] = ChatSession(session_id)
            return self._sessions[session_id]

    def start(self):
        """在当前 asyncio 事件循环内启动 uvicorn（非阻塞后台 task）。"""
        loop = self.loop or asyncio.get_event_loop()
        config = uvicorn.Config(
            self._app, host=self.host, port=self.port,
            log_level="warning", loop="asyncio", access_log=False,
        )
        self._server = uvicorn.Server(config)
        # 嵌入式运行：禁用 uvicorn 自带的信号处理，统一由 main.py 控制
        self._server.install_signal_handlers = lambda: None
        # 绑定事件循环并把日志流 handler 挂到 root logger:
        # 只挂 "agent" 会漏掉 agent 树之外的运行时日志(plugin.dingtalk/webhook/scheduler
        # 等均以 plugin.* / web.webhook 命名), 挂 root 才能收到本进程全部实际运行日志;
        # 子 logger 无独立 handler 时默认 propagate 到 root, 不会重复。
        self._log_handler.set_loop(loop)
        logging.getLogger().addHandler(self._log_handler)
        self._ensure_admin_user()
        if self._pool is not None and self._pool.enabled:
            try:
                loop.create_task(self._pool.start())
            except Exception as e:
                logger.warning(f"Web Worker 池启动失败: {e}")
        if self._webhook_runtime is not None:
            try:
                loop.create_task(self._webhook_runtime.resume_pending())
            except Exception as e:
                logger.warning(f"Webhook 任务续跑启动失败: {e}")
        loop.create_task(self._server.serve())
        logger.info(f"Web UI (FastAPI/uvicorn) started at http://{self.host}:{self.port}")

    def stop(self):
        if self._pool is not None and self._pool.enabled:
            with contextlib.suppress(Exception):
                asyncio.get_event_loop().create_task(self._pool.stop())
        if self._server is not None:
            self._server.should_exit = True
        logger.info("WebServer stopped")

    def _ensure_admin_user(self):
        """首次启动时创建默认 admin 用户，若无密码用户则初始化"""
        from storage.storage import get_storage
        storage = get_storage()
        if not storage:
            return
        with storage.get_connection() as conn:
            row = conn.execute(
                "SELECT count(*) FROM rbac_users WHERE role = 'admin' AND password_hash != ''"
            ).fetchone()
            if row and row[0] > 0:
                return  # 已有带密码的 admin，跳过
            # 创建或确保 admin 用户存在
            cur = conn.execute(
                "INSERT OR IGNORE INTO rbac_users (name, department, role, status, created_at) "
                "VALUES ('admin', '', 'admin', 'active', datetime('now'))"
            )
            user_id = cur.lastrowid
            if not user_id:
                user_id = conn.execute(
                    "SELECT id FROM rbac_users WHERE name = 'admin' AND role = 'admin'"
                ).fetchone()[0]
            conn.commit()
        storage.set_user_password(user_id, _initial_admin_password())
        logger.info("已创建默认 admin 用户 (admin)，请尽快设置/修改密码")

    # ------------------------------------------------------------------ #
    #  路由
    # ------------------------------------------------------------------ #

    def _setup_routes(self):
        from storage.storage import get_storage

        # ===== Webhook 接入(原独立 8081 插件的承接,与主服务同端口) =====
        from web.webhook_api import register_webhook_routes

        self._webhook_runtime = register_webhook_routes(self._app, lambda: self.agent)

        # ===== 通用外部通道(webhook 回调 / SSE 流式); 配置走环境变量 =====
        from web.channel_api import register_channel_routes

        self._channel_runtime = register_channel_routes(self._app, lambda: self.agent)

        # ===== Auth 中间件：所有 /api/* 需有效 token（auth 端点、OPTIONS、或 DISABLE_AUTH 除外） =====
        # ===== Auth / BodyLimit 纯 ASGI 中间件(替代 BaseHTTPMiddleware,规避并发 cancel-scope 崩溃) =====
        max_body = 2 * 1024 * 1024  # 2MB(JSON API 足够)
        self._app.add_middleware(_BodyLimitMiddleware, max_body=max_body)
        self._app.add_middleware(_AuthMiddleware)

        # ===== Auth 依赖（路由内精细控制用） =====
        async def _get_auth(request: Request) -> dict[str, Any]:
            if os.environ.get("WEBUI_DISABLE_AUTH") == "1":
                return {"uid": 1, "name": "test", "role": "admin"}
            h = request.headers.get("Authorization", "")
            if not h.startswith("Bearer "):
                raise HTTPException(status_code=401, detail="Unauthorized")
            cred = h[7:]
            # 主轨: HS256 agent JWT
            try:
                return decode_jwt(cred)
            except Exception:
                pass
            # 兜底: SSO(RS256) access_token/id_token → 转工号 → 查用户(与现有同形状)
            try:
                claims = sso_auth.verify_sso_token(cred)
            except Exception:
                raise HTTPException(status_code=401, detail="Unauthorized") from None
            sub = str(claims.get("sub", "")).strip()
            # 自助开户: 首次以 SSO 身份访问时按 claims 建档/对齐(仅限令牌持有者本人;
            # 命中被禁用账号时 _sso_ensure_user 抛 403, 不静默放行)
            user = _sso_lookup_user(sub) or _sso_ensure_user(sub, claims)
            return {"uid": user["id"], "name": user["name"], "role": user["role"],
                    "work_id": user.get("work_id") or ""}

        _service_token = os.environ.get("AGENT_SERVICE_TOKEN", "")

        def _is_service_request(request: Request) -> bool:
            """服务间专用凭证(X-Service-Token):仅用于网关等可信服务的自动开号,不替代用户登录。"""
            return bool(_service_token) and request.headers.get("X-Service-Token") == _service_token

        # ===== 细粒度权限 / 数据范围（角色 + 部门） =====
        from web.security import _resolve_role as _resolve_role_perm
        from web.security import has_permission as _has_perm
        from web.security import scope_department as _scope_dept

        async def _get_authz(request: Request) -> dict[str, Any]:
            """身份 + 角色权限 + 数据范围 + 部门（SSO/JWT 均适用）。

            服务间凭证(X-Service-Token)按 ``service`` RBAC 角色处理(最小权限 admin.users):
            网关/工作台等可信服务经此访问开号/改密等端点; 不再隐式 admin。
            """
            if _is_service_request(request):
                u = {"uid": 0, "name": "service", "role": "service"}
            else:
                u = dict(await _get_auth(request))
            try:
                from web.security import _resolve_role
                perms, scope, dept = _resolve_role(u.get("role", ""), u.get("uid"))
            except Exception:
                perms, scope, dept = [], "self", ""
            u["permissions"] = perms
            u["data_scope"] = scope
            u["department"] = dept
            return u

        async def _require_perm(request: Request, perm: str) -> dict[str, Any]:
            u = await _get_authz(request)
            if not _has_perm(u, perm):
                raise HTTPException(403, "权限不足")
            return u

        def _dept_visible(actor: dict[str, Any], target_department: str) -> bool:
            """部门数据范围校验: 全站/admin 恒可见；department 范围仅本部门。"""
            dept = _scope_dept(actor)
            if dept is None:
                return True
            return (target_department or "") == dept

        def _dept_uids(actor: dict[str, Any]) -> set | None:
            """部门范围下可见的 rbac_users.id 集合；None=全站不限。"""
            dept = _scope_dept(actor)
            if dept is None:
                return None
            rbac = _get_rbac()
            if not rbac or not dept:
                return set()
            return {str(i) for i in rbac.list_user_ids_by_department(dept)}

        def _filter_tags_by_dept(actor: dict[str, Any], rows: list, tag_key: str) -> list:
            """按部门范围过滤带归属 tag({channel}:{uid}) 的行；None 范围不过滤。"""
            uids = _dept_uids(actor)
            if uids is None:
                return rows
            out = []
            for r in rows:
                uid = WebServer._tag_uid(r.get(tag_key) or "")
                if uid and uid in uids:
                    out.append(r)
            return out

        # ===== Auth API =====
        _login_attempts: dict[str, list[float]] = {}

        @self._app.post("/api/auth/login")
        async def auth_login(request: Request):
            # 每 IP 登录限流:10 次/分钟(防爆破)
            ip = request.client.host if request.client else "unknown"
            import time as _time
            now = _time.time()
            window = [t for t in _login_attempts.get(ip, []) if now - t < 60]
            if len(window) >= 10:
                return JSONResponse({"error": "尝试过于频繁,请 1 分钟后再试"}, status_code=429)
            window.append(now)
            _login_attempts[ip] = window
            data = await request.json()
            username = (data.get("username") or "").strip()
            password = data.get("password", "")
            if not username or not password:
                return JSONResponse({"error": "Missing credentials"}, status_code=400)
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=500)
            user = storage.verify_user_password(username, password)
            if not user:
                return JSONResponse({"error": "Invalid username or password"}, status_code=401)
            token = create_jwt(user)
            from security.rbac import RBACManager
            _rbac = RBACManager(storage)
            return {"token": token, "user": {"id": user["id"], "name": user["name"],
                     "role": user["role"], "department": user.get("department", ""),
                     "work_id": user.get("work_id") or "",
                     "permissions": _rbac.get_permissions(user["role"]),
                     "data_scope": _rbac.get_data_scope(user["role"])}}

        @self._app.get("/api/auth/me")
        async def auth_me(request: Request):
            u = await _get_authz(request)
            # 以 DB 为姓名/工号权威源(旧 JWT 可能携带旧格式 name=工号)
            ident = _user_identity_for_uid(u.get("uid", ""))
            name = ident["name"] or u.get("name", "")
            work_id = ident["work_id"] or (u.get("work_id") or "")
            return {"id": u["uid"], "name": name, "role": u["role"],
                    "work_id": work_id,
                    "department": u.get("department", ""),
                    "permissions": u.get("permissions", []),
                    "data_scope": u.get("data_scope", "self")}

        # ===== SSO OIDC 登录 =====
        @self._app.get("/api/auth/sso/start")
        async def sso_start(request: Request):
            """生成一次性 state 并 302 跳转到 SSO authorize 页。"""
            if not sso_auth.is_configured():
                return JSONResponse({"error": "SSO not enabled"}, status_code=404)
            state = sso_auth.new_state()
            try:
                url = sso_auth.build_authorize_url(state)
            except sso_auth.SsoAuthError as e:
                return JSONResponse({"error": str(e)}, status_code=500)
            return RedirectResponse(url, status_code=302)

        def _sso_login_redirect(error: str = "") -> RedirectResponse:
            """SSO 出错时回到前端登录页并带 error 文案,不把 JSON 错误丢给浏览器。

            与成功路径同样把参数拼在 redirect_target 之后(hash 路由时落在 #/login 的
            query 里),前端 LoginView 读 route.query.error 展示。
            """
            target = sso_auth.sso_redirect_target() or "/#/login"
            if error:
                sep = "&" if "?" in target else "?"
                target = f"{target}{sep}error={urllib.parse.quote(error)}"
            return RedirectResponse(target, status_code=302)

        @self._app.get("/api/auth/sso/callback")
        async def sso_callback(request: Request, code: str = "", state: str = ""):
            """SSO 回调: code→id_token→校验→查/建用户→签 agent JWT→302 回前端。"""
            if not sso_auth.is_configured():
                return _sso_login_redirect("SSO 登录未启用")
            if not code or not state:
                return _sso_login_redirect("SSO 回调参数缺失")
            if not sso_auth.validate_state(state):
                return _sso_login_redirect("SSO 登录状态已失效,请重试")
            try:
                tokens = sso_auth.exchange_code(code)
                claims = sso_auth.verify_sso_token(str(tokens.get("id_token") or ""))
            except sso_auth.SsoAuthError as e:
                return _sso_login_redirect(f"SSO 登录失败: {e}")
            sub = (claims.get("sub") or "").strip()
            if not sub:
                return _sso_login_redirect("SSO 身份缺少工号")
            try:
                user = _sso_ensure_user(sub, claims)
            except HTTPException as e:
                return _sso_login_redirect(str(e.detail))
            # web OBO: 托管用户 SSO token(id/refresh), 供下游按用户身份交换; 失败不阻断登录
            try:
                from web.sso_tokens import save_user_tokens
                save_user_tokens(int(user.get("id") or 0), tokens)
            except Exception:  # noqa: BLE001
                pass
            token = create_jwt(user)
            target = sso_auth.sso_redirect_target()
            sep = "&" if "?" in target else "?"
            return RedirectResponse(
                f"{target}{sep}sso_token={urllib.parse.quote(token)}", status_code=302)

        @self._app.post("/api/auth/sso-tokens")
        async def sso_tokens_host(request: Request):
            """桌面端 SSO token 托管: 登录/续期后提交 id_token/refresh_token 供 OBO 交换。

            仅允许写登录态本人(uid 取自鉴权, 不信 body); 幂等覆盖。
            id_token 强制验签 + iss(桌面 aud/TTL 与 agent 不同故跳过 aud/exp),
            并要求 sub 与登录态 work_id 一致, 防止托管他人 token。
            可选 client_id(白名单=本部署 SSO_CLIENT_ID + dashboard-gateway, 缺省取本部署 client)
            记录来源客户端, 供 OBO 按来源刷新/交换; id_token.aud 须包含该 client。
            """
            u = await _get_authz(request)
            uid = int(u.get("uid") or 0)
            if uid <= 0:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            try:
                data = await request.json()
            except Exception:  # noqa: BLE001
                return JSONResponse({"error": "invalid json"}, status_code=400)
            if not isinstance(data, dict):
                return JSONResponse({"error": "invalid json"}, status_code=400)
            raw_id_token = data.get("id_token")
            if not isinstance(raw_id_token, str) or not raw_id_token.strip():
                return JSONResponse({"error": "id_token required"}, status_code=400)
            raw_refresh = data.get("refresh_token")
            if raw_refresh is not None and not isinstance(raw_refresh, str):
                return JSONResponse({"error": "refresh_token must be a string"}, status_code=400)
            raw_client = data.get("client_id")
            if raw_client is None:
                # 缺省取本部署 client(自定义 SSO_CLIENT_ID 时写读一致)
                client_id = sso_auth.sso_client_id()
            elif not isinstance(raw_client, str) or raw_client.strip() not in {
                sso_auth.sso_client_id(), "dashboard-gateway"
            }:
                return JSONResponse({"error": "unsupported client_id"}, status_code=400)
            else:
                client_id = raw_client.strip()
            id_token = raw_id_token.strip()
            refresh_token = (raw_refresh or "").strip()
            try:
                claims = sso_auth.verify_sso_token(id_token, verify_audience=False, verify_expiry=False)
            except sso_auth.SsoAuthError:
                return JSONResponse({"error": "invalid id_token"}, status_code=400)
            work_id = str(u.get("work_id") or "").strip() or _user_identity_for_uid(uid)["work_id"]
            if not work_id or str(claims.get("sub") or "").strip() != work_id:
                logger.warning(f"SSO token 托管 sub 不匹配: uid={uid}")
                return JSONResponse({"error": "id_token subject mismatch"}, status_code=403)
            aud_claim = claims.get("aud")
            aud_list = aud_claim if isinstance(aud_claim, list) else [aud_claim]
            if client_id not in {str(a).strip() for a in aud_list if a}:
                logger.warning(f"SSO token 托管 aud 与 client_id 不匹配: uid={uid} client_id={client_id}")
                return JSONResponse({"error": "id_token audience mismatch"}, status_code=400)
            from web.sso_tokens import save_user_tokens
            if not save_user_tokens(uid, {"id_token": id_token, "refresh_token": refresh_token,
                                          "client_id": client_id}):
                return JSONResponse({"error": "保存 SSO token 失败"}, status_code=500)
            logger.info(f"SSO token 托管成功: uid={uid} client_id={client_id}")
            return {"ok": True}

        @self._app.post("/api/auth/change-password")
        async def auth_change_password(request: Request):
            u = await _get_auth(request)
            data = await request.json()
            old_pw = data.get("old_password", "")
            new_pw = (data.get("new_password") or "").strip()
            if not new_pw or len(new_pw) < 4:
                return JSONResponse({"error": "New password too short (min 4)"}, status_code=400)
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=500)
            # 验证旧密码
            with storage.get_connection() as conn:
                row = conn.execute(
                    "SELECT password_hash FROM rbac_users WHERE id = ?", (u["uid"],)
                ).fetchone()
            if row:
                import base64
                import hashlib
                try:
                    raw = base64.b64decode(row["password_hash"])
                    salt, stored = raw[:16], raw[16:]
                    if hashlib.pbkdf2_hmac("sha256", old_pw.encode(), salt, 200000) != stored:
                        return JSONResponse({"error": "Old password incorrect"}, status_code=403)
                except Exception:
                    return JSONResponse({"error": "Old password incorrect"}, status_code=403)
            storage.set_user_password(u["uid"], new_pw)
            return {"success": True}

        @self._app.post("/api/auth/set-password")
        async def auth_set_password(request: Request):
            """为用户设置/重置密码(需 admin.users 权限; 服务身份按 RBAC 角色授权)"""
            await _require_perm(request, "admin.users")
            data = await request.json()
            uid = data.get("user_id")
            new_pw = (data.get("password") or "").strip()
            if not uid or len(new_pw) < 4:
                return JSONResponse({"error": "Invalid params"}, status_code=400)
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=500)
            storage.set_user_password(uid, new_pw)
            return {"success": True}

        # 静态资源
        if os.path.isdir(STATIC_DIR):
            self._app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

            logger.info("Web UI:Vue3 SPA(static_vue)")
        else:
            logger.info("Web UI:旧版单页(static)- 未发现 Vue 构建产物")

        # 桌面端自动更新源(公开, 不鉴权): electron-updater 拉取 latest.yml/安装包
        if os.path.isdir(UPDATES_DIR):
            self._app.mount("/updates/desktop", StaticFiles(directory=UPDATES_DIR), name="desktop-updates")
            logger.info("桌面端更新源:/updates/desktop")

        # ===== 旧版单页(回退用)=====
        _index_cache: dict = {}

        @self._app.get("/legacy")
        async def legacy_index():
            idx = os.path.join(STATIC_DIR, "index.html")
            if not os.path.isfile(idx):
                raise HTTPException(404, "index.html not found")
            key = int(os.path.getmtime(idx))
            cached = _index_cache.get(key)
            if cached is not None:
                return HTMLResponse(cached)
            with open(idx, encoding="utf-8") as f:
                html = f.read()
            for name in ("app.js", "style.css"):
                p = os.path.join(STATIC_DIR, name)
                if os.path.isfile(p):
                    mt = int(os.path.getmtime(p))
                    html = html.replace(f"/static/{name}", f"/static/{name}?v={mt}")
            _index_cache.clear()
            _index_cache[key] = html
            return HTMLResponse(html)

        @self._app.get("/api/agent/status")
        async def agent_status():
            if not self.agent:
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)
            task_mgr = self.agent.task_manager
            tasks = task_mgr.list_tasks() if task_mgr else []
            status_counts = {"pending": 0, "running": 0, "completed": 0, "failed": 0, "cancelled": 0}
            for t in tasks:
                s = t.get("status", "pending")
                if s in status_counts:
                    status_counts[s] += 1
            usage = self.agent.client.usage_tracker.get_summary() if self.agent.client else {}

            subagents = []
            if self.agent.subagent_manager:
                for name in self.agent.subagent_manager.list_templates():
                    tmpl = self.agent.subagent_manager.get_template(name)
                    desc = (tmpl.get("description", "") or "")[:80] if tmpl else ""
                    subagents.append({"name": name, "description": desc})

            panel_stats = {}
            if self._kanban:
                panel_stats = self._kanban.get_stats()

            return {
                "name": self.agent.name or "Agent",
                "description": self.agent.description or "",
                "status": self.agent.status,
                "model": self.agent.client.model if self.agent.client else "",
                "tasks": status_counts,
                "usage": usage,
                "tools": self.agent.tool_registry.list_tools() if self.agent.tool_registry else [],
                "subagents": subagents,
                "panel": panel_stats,
            }

        @self._app.post("/api/attachments")
        async def upload_attachment(request: Request):
            """上传图片(web): 入对象存储, 返回引用; 消息里只带引用, 不带字节。"""
            try:
                await _get_authz(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            import base64

            from agent import attachments

            data = await request.json()
            durl = (data or {}).get("data_url") or (data or {}).get("dataUrl") or ""
            if not isinstance(durl, str) or not durl.startswith("data:image/"):
                return JSONResponse({"error": "需要 data:image/... 的 data_url"}, status_code=400)
            try:
                raw = base64.b64decode(durl.split(",", 1)[1])
            except Exception:
                return JSONResponse({"error": "图片解码失败"}, status_code=400)
            ws = getattr(self.agent, "workspace", "") or ""
            meta = attachments.save_bytes(raw, str((data or {}).get("name") or "upload.png"), ws)
            return JSONResponse(meta)

        @self._app.get("/api/attachments/{ref:path}")
        async def get_attachment(ref: str, request: Request):
            """读取附件字节(鉴权), 供前端预览/历史渲染。"""
            try:
                await _get_authz(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            from fastapi.responses import Response

            from agent import attachments

            ws = getattr(self.agent, "workspace", "") or ""
            blob = attachments.load_bytes(ref, ws)
            if not blob:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return Response(content=blob, media_type=attachments.mime_for(ref))

        @self._app.post("/api/chat")
        async def chat(request: Request):
            if not self.agent:
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)
            try:
                auth = await _get_authz(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            # 服务身份由 RBAC 的 service 角色表达(无工具权限, 见 storage 种子),
            # _get_authz 已解析其权限, 此处无需再特判。
            data = await request.json()
            if not data or (not data.get("message") and not data.get("attachments")):
                return JSONResponse({"error": "Missing message"}, status_code=400)

            message = (data.get("message") or "").strip()
            if not message and not data.get("attachments"):
                return JSONResponse({"error": "Empty message"}, status_code=400)

            from channels import MessageRouter

            uid = str(auth.get("uid", "anon"))
            tag = WebServer._owner_tag(uid)
            is_admin = _has_perm(auth, "*")
            if not is_admin:
                if not self._user_rate_ok(tag):
                    return JSONResponse({"error": "请求太频繁，请稍后再试"}, status_code=429)
                if not self._user_stream_capacity_ok(tag):
                    return JSONResponse({"error": "同时进行的会话过多，请等待完成后再试"}, status_code=429)
            req_sid = (data.get("session_id") or "").strip()
            if req_sid:
                if self._session_access(req_sid, tag, is_admin) == "deny":
                    return JSONResponse({"error": "Session not found"}, status_code=404)
                # 续聊写回仅允许 web 前缀会话；钉钉等外部渠道的历史会话只读，
                # 由对应渠道插件续聊（钉钉插件自身发消息不经过 /api/chat）。
                if not req_sid.startswith("web:"):
                    return JSONResponse(
                        {"error": "该会话来自钉钉等外部渠道，仅支持查看历史，请回到对应渠道继续对话"},
                        status_code=400,
                    )
                session_id = req_sid
            else:
                session_id = MessageRouter.format_session_id("web", uid, uuid.uuid4().hex[:8])
            chat_session = self._get_or_create_session(session_id)
            if chat_session.is_streaming:
                return JSONResponse({"error": "会话正在处理中,请稍后再试"}, status_code=409)
            chat_session.add_message("user", message)
            chat_session.start_stream()
            auth_display = auth.get("name", "") or uid
            self._record_owner(session_id, tag, auth_display)

            web_user_id = tag
            web_user_name = auth_display
            scope = str(data.get("scope") or "").strip().lower()

            # 非流式：后台执行，立即返回 session_id
            async def _web_auto_run():
                try:
                    agent, rel_tag = await self._agent_for_web(auth, scope)
                except Exception as e:
                    logger.warning(f"非流式任务 worker 分配失败: {e}")
                    chat_session.stop_stream()
                    return
                try:
                    self._pool_run_started(rel_tag, session_id,
                                           chat_session.stream_started_at or "")
                    router = MessageRouter(agent)
                    from agent.multimodal import build_user_content
                    task = build_user_content(
                        message,
                        workspace=getattr(agent, "workspace", "") or "",
                        refs=data.get("attachments"),
                    )
                    await router.route(task, channel="web", session_id=session_id,
                                       role=auth.get("role", "default"),
                                       user_role=auth.get("role", ""),
                                       user_department=auth.get("department", ""),
                                       user_id=web_user_id, user_name=web_user_name)
                finally:
                    self._pool_run_finished(rel_tag, session_id)
                    self._release_web_agent(rel_tag)
                    chat_session.stop_stream()
            asyncio.create_task(_web_auto_run())
            return {"session_id": session_id, "status": "processing"}

        @self._app.post("/api/chat/stream")
        async def chat_stream(request: Request):
            if not self.agent:
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)
            try:
                auth = await _get_authz(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            # 服务身份由 RBAC 的 service 角色表达(同 /api/chat)。
            data = await request.json()
            if not data or (not data.get("message") and not data.get("attachments")):
                return JSONResponse({"error": "Missing message"}, status_code=400)

            message = (data.get("message") or "").strip()
            from channels import MessageRouter

            uid = str(auth.get("uid", "anon"))
            tag = WebServer._owner_tag(uid)
            is_admin = _has_perm(auth, "*")
            if not is_admin:
                if not self._user_rate_ok(tag):
                    return JSONResponse({"error": "请求太频繁，请稍后再试"}, status_code=429)
                if not self._user_stream_capacity_ok(tag):
                    return JSONResponse({"error": "同时进行的会话过多，请等待完成后再试"}, status_code=429)
            req_sid = (data.get("session_id") or "").strip()
            if req_sid:
                if self._session_access(req_sid, tag, is_admin) == "deny":
                    return JSONResponse({"error": "Session not found"}, status_code=404)
                # 续聊写回仅允许 web 前缀会话；钉钉等外部渠道的历史会话只读，
                # 由对应渠道插件续聊（钉钉插件自身发消息不经过 /api/chat）。
                if not req_sid.startswith("web:"):
                    return JSONResponse(
                        {"error": "该会话来自钉钉等外部渠道，仅支持查看历史，请回到对应渠道继续对话"},
                        status_code=400,
                    )
                session_id = req_sid
            else:
                session_id = MessageRouter.format_session_id("web", uid, uuid.uuid4().hex[:8])
            chat_session = self._get_or_create_session(session_id)
            if chat_session.is_streaming:
                return JSONResponse({"error": "会话正在处理中,请稍后再试"}, status_code=409)
            chat_session.add_message("user", message)
            chat_session.start_stream()
            auth_display = auth.get("name", "") or uid
            self._record_owner(session_id, tag, auth_display)

            web_user_id = tag
            web_user_name = auth_display
            scope = str(data.get("scope") or "").strip().lower()

            # 本次流式请求的唯一 run_id，把流式事件限定在本请求内，杜绝并发串流
            stream_run_id = uuid.uuid4().hex
            # 执行 agent：scope=company→root(零号员工); 否则池启用时按用户分配独立 worker
            try:
                agent_ref, rel_tag = await self._agent_for_web(auth, scope)
            except Exception as e:
                chat_session.stop_stream()
                return JSONResponse({"error": f"系统繁忙，请稍后重试（{type(e).__name__}）"},
                                    status_code=503)
            if agent_ref is None:
                chat_session.stop_stream()
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)
            self._pool_run_started(rel_tag, session_id, chat_session.stream_started_at or "")

            # 多模态：把消息里的图片引用(路径/data URL)内联成 content 数组，供视觉模型理解
            from agent.multimodal import build_user_content
            task = build_user_content(
                message,
                workspace=getattr(agent_ref, "workspace", "") or "",
                refs=data.get("attachments"),
            )

            async def event_stream():
                from hooks import HookEvent
                # 首帧回传会话 ID: 前端首条消息不带 session_id 时靠它续聊(否则每轮都新建会话→无上下文)
                yield _sse({"type": "session", "session_id": session_id})
                q: asyncio.Queue = asyncio.Queue()
                full_response: list[str] = []
                agent_task: asyncio.Task | None = None

                async def chat_handler(ctx):
                    if ctx.content:
                        # 思考过程（reasoning token）：仅推送 SSE 供前端显示"正在思考"，
                        # 不追加到最终答案
                        await q.put(("reasoning", ctx.content))
                    elif ctx.token:
                        full_response.append(ctx.token)
                        await q.put(("token", ctx.token))

                def _stage_text(ctx) -> str:
                    """把关键 hook 事件转成「当前执行阶段」文案（供运行中接口展示）。"""
                    if ctx.event == HookEvent.TOOL_START:
                        return f"执行工具 {ctx.tool_name}" if ctx.tool_name else "执行工具"
                    if ctx.event == HookEvent.SUBAGENT_START:
                        return f"子代理 {ctx.agent_name} 处理中" if ctx.agent_name else "子代理处理中"
                    if ctx.event == HookEvent.SUBAGENT_TOOL_START:
                        name = ctx.agent_name or ""
                        tool = ctx.tool_name or ""
                        return f"子代理 {name} 执行工具 {tool}".strip()
                    if ctx.event == HookEvent.ROUND_START:
                        return "推理回合"
                    return ""

                # 后端事件 → 前端 SSE type 映射(统一、可读)
                _ui_types = {
                    HookEvent.TOOL_START: "tool_start",
                    HookEvent.TOOL_RESULT: "tool_result",
                    HookEvent.ROUND_START: "round_start",
                    HookEvent.SUBAGENT_START: "subagent_start",
                    HookEvent.SUBAGENT_RESULT: "subagent_result",
                    HookEvent.SUBAGENT_CHAT_EVENT: "subagent_token",
                    HookEvent.SUBAGENT_TOOL_START: "subagent_tool_start",
                    HookEvent.SUBAGENT_TOOL_RESULT: "subagent_tool_result",
                    HookEvent.SUBAGENT_ROUND_START: "subagent_round",
                }

                async def event_handler(ctx):
                    etype = _ui_types.get(ctx.event, ctx.event.value)
                    d: dict[str, Any] = {}
                    if ctx.event in (HookEvent.TOOL_START, HookEvent.SUBAGENT_START,
                                     HookEvent.SUBAGENT_TOOL_START, HookEvent.ROUND_START):
                        chat_session.set_stage(_stage_text(ctx))
                    if ctx.token:
                        d["content"] = ctx.token
                    elif ctx.content:
                        d["content"] = ctx.content
                    if ctx.tool_name:
                        d["name"] = ctx.tool_name
                    if ctx.arguments:
                        a = str(ctx.arguments)
                        d["arguments"] = a[:300] + ("…" if len(a) > 300 else "")
                    if ctx.result:
                        r = str(ctx.result)
                        d["result"] = r[:500] + ("…" if len(r) > 500 else "")
                    if ctx.agent_name:
                        d["agent_name"] = ctx.agent_name
                    if ctx.agent_type:
                        d["agent_type"] = ctx.agent_type
                    if ctx.metadata:
                        d.update({k: v for k, v in ctx.metadata.items()
                                  if isinstance(v, (str, int, float, bool))})
                    await q.put(("sse", (etype, d)))

                hook_events = [
                    HookEvent.CHAT_EVENT,
                    HookEvent.TOOL_START,
                    HookEvent.TOOL_RESULT,
                    HookEvent.ROUND_START,
                    HookEvent.SUBAGENT_START,
                    HookEvent.SUBAGENT_RESULT,
                    HookEvent.SUBAGENT_CHAT_EVENT,
                    HookEvent.SUBAGENT_TOOL_START,
                    HookEvent.SUBAGENT_TOOL_RESULT,
                    HookEvent.SUBAGENT_ROUND_START,
                ]
                for evt in hook_events:
                    agent_ref.hooks.register(
                        evt,
                        chat_handler if evt == HookEvent.CHAT_EVENT else event_handler,
                        run_id=stream_run_id,
                    )

                # SSE 双向追问：agent 调 ask_user 时暂停并等前端回答
                async def run_agent():
                    from tools.ask_user import reset_ask_bridge, set_ask_bridge
                    _ask = self._make_ask_bridge(q, web_user_id)
                    _bt = set_ask_bridge(_ask)
                    _old_mode = None
                    _old_confirm = None
                    try:
                        # 会话级权限模式: default(每次询问)/smart(必要时询问)/auto(完全访问)/plan(只读)
                        # 未指定时沿用 AGENT_WEB_CONFIRM 审批联动(非 admin 强制 default)
                        _mode_aliases = {"default": "default", "ask": "default",
                                         "smart": "smart", "necessary": "smart",
                                         "auto": "auto", "full": "auto", "plan": "plan"}
                        _confirm_guard = os.environ.get("AGENT_WEB_CONFIRM", "") == "1"
                        _is_admin = _has_perm(auth, "*")
                        _want = _mode_aliases.get(str(data.get("permission_mode") or "").strip().lower(), "")
                        if _want == "auto" and _confirm_guard and not _is_admin:
                            _want = "smart"  # 非 admin 不允许完全访问, 降级为必要时询问
                        _effective = _want or ("default" if (_confirm_guard and not _is_admin) else "")
                        if _effective:
                            try:
                                _pc = agent_ref._permission_config
                                if _pc is not None:
                                    from security.permissions import PermissionMode
                                    _old_mode = _pc.mode
                                    _pc.mode = PermissionMode(_effective)
                            except Exception:
                                _old_mode = None
                        if _effective in ("default", "smart"):
                            _old_confirm = getattr(agent_ref, "on_confirm", None)

                            async def _confirm_cb(name, args):
                                try:
                                    ans = await _ask(
                                        f"是否允许执行操作：{name}？",
                                        ["允许", "拒绝"], "拒绝")
                                except Exception:
                                    return False
                                return ans == "允许"

                            agent_ref.on_confirm = _confirm_cb

                        router = MessageRouter(agent_ref)
                        result = await router.route(
                            task, channel="web",
                            session_id=session_id, run_id=stream_run_id,
                            user_id=web_user_id, user_name=web_user_name,
                            role=auth.get("role", "default"),
                            user_role=auth.get("role", ""),
                            user_department=auth.get("department", ""),
                        )
                        # router.route 对非 cli 渠道返回字符串（result.result），
                        # 对 cli 渠道返回 AgentResult —— 两种情况都要兜住
                        if isinstance(result, str):
                            resp_text = result
                        elif result and hasattr(result, "result"):
                            resp_text = result.result
                        else:
                            resp_text = ""
                        if full_response:
                            resp_text = "".join(full_response)
                        await q.put(("done", resp_text))
                    except Exception as e:
                        await q.put(("error", str(e)))
                    finally:
                        if _old_mode is not None:
                            with contextlib.suppress(Exception):
                                agent_ref._permission_config.mode = _old_mode
                        if getattr(agent_ref, "on_confirm", None) is not None \
                                or _old_confirm is not None:
                            agent_ref.on_confirm = _old_confirm
                        reset_ask_bridge(_bt)
                        for evt in hook_events:
                            agent_ref.hooks.unregister(
                                evt,
                                chat_handler if evt == HookEvent.CHAT_EVENT else event_handler,
                            )
                        chat_session.stop_stream()

                try:
                    agent_task = asyncio.create_task(run_agent())
                    while True:
                        try:
                            event_type, content = await asyncio.wait_for(q.get(), timeout=15.0)
                        except asyncio.TimeoutError:
                            if agent_task.done():
                                exc = agent_task.exception()
                                if exc:
                                    yield _sse({"type": "error", "content": str(exc)})
                                break
                            yield _sse({"type": "heartbeat"})
                            continue

                        if event_type == "token":
                            yield _sse({"type": "token", "content": content})
                        elif event_type == "reasoning":
                            yield _sse({"type": "reasoning", "content": content})
                        elif event_type == "sse":
                            et, payload = content
                            yield _sse({"type": et, "data": payload})
                        elif event_type == "done":
                            chat_session.add_message("assistant", content)
                            yield _sse({"type": "done", "content": content, "session_id": session_id})
                            break
                        elif event_type == "error":
                            chat_session.add_message("assistant", f"Error: {content}")
                            yield _sse({"type": "error", "content": content})
                            break
                finally:
                    if agent_task is not None and not agent_task.done():
                        logger.info(f"[sse] 前端断开, 取消运行任务 session={session_id}")
                        agent_task.cancel()
                    chat_session.stop_stream()
                    self._pool_run_finished(rel_tag, session_id)
                    self._release_web_agent(rel_tag)

            return StreamingResponse(
                event_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
            )

        @self._app.post("/api/chat/answer")
        async def chat_answer(request: Request):
            """回复运行中的追问(ask)：把答案交回被挂起的 run 继续执行。"""
            try:
                u = await _get_auth(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            data = await request.json()
            ask_id = (data.get("ask_id") or "").strip()
            answer = data.get("answer")
            uid = u.get("uid")
            if not ask_id:
                logger.warning(f"answer 缺少 ask_id (uid={uid})")
                return JSONResponse({"error": "该问题已过期或不存在"}, status_code=404)
            info = self._pending_asks.get(ask_id)
            if not info:
                logger.warning(f"answer {ask_id[:8]} 已过期或不存在 (uid={uid})")
                return JSONResponse({"error": "该问题已过期或不存在"}, status_code=404)
            tag = WebServer._owner_tag(str(uid))
            if not _has_perm(u, "*") and not WebServer._same_owner(info.get("tag", ""), tag):
                logger.warning(
                    f"answer {ask_id[:8]} 越权回答被拒: uid={uid} owner={info.get('tag', '')}")
                return JSONResponse({"error": "无权回答该问题"}, status_code=403)
            fut = info.get("future")
            answer_value = "" if answer is None else str(answer)
            # 本端点与 bridge 同在主事件循环; 投递经 call_soon_threadsafe 异步生效,
            # 用 info 标记保证同一 ask 只受理一次(否则快速重复提交会双投递)。
            if info.get("delivering"):
                logger.warning(f"answer {ask_id[:8]} 投递失败: 重复回答(已受理) uid={uid}")
                return JSONResponse({"error": "该问题已过期或不存在"}, status_code=410)
            info["delivering"] = True
            if not deliver_ask_answer(fut, answer_value):
                info.pop("delivering", None)
                state = ("重复回答(该问题已完成)" if (fut is not None and fut.done())
                         else "future 不可用(所属循环已关闭)")
                logger.warning(f"answer {ask_id[:8]} 投递失败: {state} uid={uid}")
                return JSONResponse({"error": "该问题已过期或不存在"}, status_code=410)
            logger.info(f"answer {ask_id[:8]} by uid={uid}")
            return {"success": True}

        @self._app.get("/api/tasks")
        async def list_tasks():
            if not self.agent or not self.agent.task_manager:
                return {"tasks": [], "count": 0}
            tasks = self.agent.task_manager.list_tasks()
            return {"tasks": tasks, "count": len(tasks)}

        @self._app.get("/api/tasks/{task_id}")
        async def get_task(task_id: str):
            if not self.agent or not self.agent.task_manager:
                raise HTTPException(404, "Not found")
            task = self.agent.task_manager.get_task(task_id)
            if not task:
                raise HTTPException(404, "Task not found")
            return {
                "id": task.id, "description": task.description,
                "status": task.status, "created_at": task.created_at,
                "result": task.result, "error": task.error,
            }

        @self._app.post("/api/tasks/{task_id}/cancel")
        async def cancel_task(task_id: str):
            if not self.agent or not self.agent.task_manager:
                raise HTTPException(404, "Not found")
            success = await self.agent.task_manager.cancel_task(task_id)
            return {"success": success, "task_id": task_id}

        # ===== 会话域 Router（Wave B：从 server.py 拆出）=====
        from web.routers.sessions import build_sessions_router
        self._app.include_router(build_sessions_router(self))

        # ===== 看板 API =====
        @self._app.get("/api/kanban")
        async def kanban_list(request: Request):
            if not self._kanban:
                return JSONResponse({"error": "Kanban not available", "code": 503}, status_code=503)
            try:
                auth = await _get_auth(request)
                admin = _has_perm(auth, "*")
                uid = str(auth.get("uid"))
                stats = self._kanban.get_stats()
                tasks = self._kanban.list_tasks(user_id=None if admin else uid)
                return {"stats": stats, "tasks": [t.to_dict() for t in tasks]}
            except Exception as e:
                logger.exception("Kanban API error")
                return JSONResponse({"error": str(e), "code": 500}, status_code=500)

        @self._app.post("/api/kanban")
        async def kanban_add(request: Request):
            if not self._kanban:
                return JSONResponse({"error": "Kanban not available"}, status_code=503)
            auth = await _get_auth(request)
            data = await request.json()
            if not data or "title" not in data:
                return JSONResponse({"error": "Missing title"}, status_code=400)
            task = self._kanban.add_task(
                title=data["title"],
                description=data.get("description", ""),
                priority=data.get("priority", 3),
                column=data.get("column", "backlog"),
                source="user",
                tags=data.get("tags"),
                interval=data.get("interval"),
                user_id=str(auth.get("uid")),
            )
            return {"task": task.to_dict()}

        @self._app.patch("/api/kanban/{task_id}")
        async def kanban_update(task_id: str, request: Request):
            if not self._kanban:
                return JSONResponse({"error": "Kanban not available"}, status_code=503)
            auth = await _get_auth(request)
            admin = _has_perm(auth, "*")
            uid = str(auth.get("uid"))
            owner = None if admin else uid
            data = await request.json()
            if not data:
                return JSONResponse({"error": "Missing body"}, status_code=400)
            if "column" in data:
                self._kanban.move_task(task_id, data["column"], data.get("assignee"), user_id=owner)
            if "assignee" in data and "column" not in data:
                task = self._kanban.get_task(task_id, user_id=owner)
                if task:
                    self._kanban.move_task(task_id, task.column, assignee=data["assignee"], user_id=owner)
            return {"success": True}

        @self._app.delete("/api/kanban/{task_id}")
        async def kanban_remove(task_id: str, request: Request):
            if not self._kanban:
                return JSONResponse({"error": "Kanban not available"}, status_code=503)
            auth = await _get_auth(request)
            owner = None if _has_perm(auth, "*") else str(auth.get("uid"))
            if self._kanban.remove_task(task_id, user_id=owner):
                return {"success": True}
            return JSONResponse({"error": "Task not found"}, status_code=404)

        @self._app.post("/api/kanban/{task_id}/move")
        async def kanban_move(task_id: str, request: Request):
            if not self._kanban:
                return JSONResponse({"error": "Kanban not available"}, status_code=503)
            auth = await _get_auth(request)
            data = await request.json()
            if not data or "column" not in data:
                return JSONResponse({"error": "Missing column"}, status_code=400)
            owner = None if _has_perm(auth, "*") else str(auth.get("uid"))
            ok = self._kanban.move_task(task_id, data["column"], user_id=owner)
            return {"success": ok}

        # ===== Scheduler API（定时任务管理） =====
        def _scheduler_plugin():
            if not self.agent or not self.agent.plugin_manager:
                return None
            return self.agent.plugin_manager.get_plugin("scheduler")

        @self._app.get("/api/scheduler/tasks")
        async def scheduler_tasks(request: Request, scope: str = Query("mine")):
            """定时任务列表。

            scope=mine（默认）：无论角色都只看「本人创建」的 DB 定时任务，
            （排除 static 系统级配置与他人任务），供「个人空间 · 定时任务」页；
            仅当 admin 显式传 scope=all 时返回全量（static 配置文件任务 +
            全部用户的 DB 任务），供「运行监控 · 定时任务」运维入口使用。
            """
            sp = _scheduler_plugin()
            if not sp:
                return JSONResponse({"error": "Scheduler not available", "code": 503}, status_code=503)
            try:
                auth = await _get_authz(request)
                can_all = _has_perm(auth, "admin.scheduler")
                dept = _scope_dept(auth)
                want_all = can_all and scope == "all"

                static = sp.schedules if (want_all and dept is None) else []
                # 个人口径：同一 agent 用户跨渠道(web/dingtalk…)全部任务
                db_tasks = sp.list_db_tasks() if want_all else sp.list_db_tasks(user_uid=str(auth["uid"]))
                if want_all and dept is not None:
                    db_tasks = _filter_tags_by_dept(auth, db_tasks, "user_id")

                def _row(t: dict, is_static: bool) -> dict:
                    return {
                        "id": t.get("id", ""), "name": t.get("name", ""),
                        "cron": t.get("cron", ""), "task": t.get("task", ""),
                        "enabled": bool(t.get("enabled", True)), "static": is_static,
                        "user_id": t.get("user_id", ""), "user_name": t.get("user_name", ""),
                        "last_run_at": t.get("last_run_at"), "last_result": t.get("last_result"),
                        "last_error": t.get("last_error"), "run_count": t.get("run_count", 0),
                        "created_at": t.get("created_at"), "updated_at": t.get("updated_at"),
                    }

                visible = [_row(t, True) for t in static] + [_row(t, False) for t in db_tasks]
                if want_all:
                    # 运维全量：补全归属人姓名（user_name 缺失时按 user_id 渠道 tag 反查）
                    for it in visible:
                        if not it.get("user_name") and it.get("user_id"):
                            it["user_name"] = self._user_display_name(it["user_id"])
                return {"tasks": visible}
            except Exception as e:
                logger.exception("Scheduler list error")
                return JSONResponse({"error": str(e), "code": 500}, status_code=500)

        @self._app.post("/api/scheduler/tasks")
        async def scheduler_create(request: Request):
            sp = _scheduler_plugin()
            if not sp:
                return JSONResponse({"error": "Scheduler not available"}, status_code=503)
            try:
                auth = await _get_auth(request)
                data = await request.json()
                if not data or not data.get("cron") or not data.get("task"):
                    return JSONResponse({"error": "Missing cron/task"}, status_code=400)
                rec = await sp.execute_tool("scheduler_create", {
                    "name": data.get("name", "未命名"),
                    "cron": data["cron"],
                    "task": data["task"],
                    "_local_user_id": f"web:{auth['uid']}",
                })
                d = json.loads(rec)
                if not d.get("success"):
                    return JSONResponse({"error": d.get("error", "创建失败")}, status_code=400)
                return d
            except Exception as e:
                logger.exception("Scheduler create error")
                return JSONResponse({"error": str(e), "code": 500}, status_code=500)

        @self._app.patch("/api/scheduler/tasks/{task_id}")
        async def scheduler_update(task_id: str, request: Request):
            sp = _scheduler_plugin()
            if not sp:
                return JSONResponse({"error": "Scheduler not available"}, status_code=503)
            try:
                auth = await _get_auth(request)
                data = await request.json()
                payload = {"_local_user_id": f"web:{auth['uid']}", "task_id": task_id}
                if "name" in data:
                    payload["name"] = data["name"]
                if "cron" in data:
                    payload["cron"] = data["cron"]
                if "task" in data:
                    payload["task"] = data["task"]
                if "enabled" in data:
                    payload["enabled"] = bool(data["enabled"])
                rec = await sp.execute_tool("scheduler_update", payload)
                d = json.loads(rec)
                if not d.get("success"):
                    return JSONResponse({"error": d.get("error", "更新失败")}, status_code=404)
                return d
            except Exception as e:
                logger.exception("Scheduler update error")
                return JSONResponse({"error": str(e), "code": 500}, status_code=500)

        @self._app.delete("/api/scheduler/tasks/{task_id}")
        async def scheduler_delete(task_id: str, request: Request):
            sp = _scheduler_plugin()
            if not sp:
                return JSONResponse({"error": "Scheduler not available"}, status_code=503)
            try:
                auth = await _get_auth(request)
                rec = await sp.execute_tool("scheduler_delete", {
                    "_local_user_id": f"web:{auth['uid']}", "task_id": task_id})
                d = json.loads(rec)
                if not d.get("success"):
                    return JSONResponse({"error": "删除失败"}, status_code=404)
                return d
            except Exception as e:
                logger.exception("Scheduler delete error")
                return JSONResponse({"error": str(e), "code": 500}, status_code=500)

        # 兼容旧 API
        @self._app.get("/api/panel")
        async def panel_list_compat():
            if not self._kanban:
                return JSONResponse({"error": "Panel not available", "code": 503}, status_code=503)
            try:
                stats = self._kanban.get_stats()
                tasks = self._kanban.list_tasks()
                status_map = {"backlog": "pending", "todo": "pending", "in_progress": "active", "done": "completed"}
                compat_tasks = []
                for t in tasks:
                    d = t.to_dict()
                    d["status"] = status_map.get(d["column"], "pending")
                    compat_tasks.append(d)
                return {"stats": stats, "tasks": compat_tasks}
            except Exception as e:
                return JSONResponse({"error": str(e)}, status_code=500)

        # Todo API
        @self._app.get("/api/todos")
        async def todo_list(status: str = Query("active")):
            if not self.agent or not self.agent.tool_registry:
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)

            main_todos = []
            sub_todos = []
            seen_ids = set()

            todo_tool = self.agent.tool_registry.get_tool("todowrite")
            if todo_tool:
                for t in todo_tool.get_todos("all"):
                    if status == "active" and t.get("status") in ("completed", "cancelled"):
                        continue
                    t["agent_id"] = self.agent.name or "main"
                    tid = t.get("id")
                    if tid and tid not in seen_ids:
                        seen_ids.add(tid)
                        main_todos.append(t)

            if self.agent.subagent_manager:
                try:
                    for inst in list(self.agent.subagent_manager._active_subagents.values()):
                        sub_agent = inst.agent
                        if sub_agent and sub_agent.tool_registry:
                            sub_todo = sub_agent.tool_registry.get_tool("todowrite")
                            if sub_todo:
                                agent_name = sub_agent.name or sub_agent.agent_id or inst.template or "sub"
                                for t in sub_todo.get_todos("all"):
                                    if status == "active" and t.get("status") in ("completed", "cancelled"):
                                        continue
                                    t["agent_id"] = agent_name
                                    tid = t.get("id")
                                    if tid and tid not in seen_ids:
                                        seen_ids.add(tid)
                                        sub_todos.append(t)
                except Exception as e:
                    logger.warning(f"[Todos API] 遍历子代理todo失败: {e}")

            all_todos = sub_todos + main_todos
            return {"todos": all_todos, "count": len(all_todos)}

        # Agent Sessions API (in-memory)
        @self._app.get("/api/agent/sessions")
        async def agent_sessions_list(request: Request):
            if not self.agent or not self.agent.session_manager:
                return JSONResponse({"error": "Session manager not initialized"}, status_code=503)
            tag, admin = "", False
            try:
                u = await _get_auth(request)
                admin = _has_perm(u, "*")
                tag = WebServer._owner_tag(str(u.get("uid")))
            except Exception:
                admin = True  # DISABLE_AUTH 场景视为 admin

            def _own(sess) -> bool:
                if admin:
                    return True
                uid = getattr(sess, "user_id", "") or ""
                sid = getattr(sess, "session_id", "") or ""
                return WebServer._same_owner(uid, tag) or sid.startswith(tag + ":")

            sessions = []
            try:
                # 对话优先: 仅列出“对话根”(main agent 会话; 子代理内部 thread 归其对话)
                for sid, sess in list(self.agent.session_manager.sessions.items()):
                    if "#" in sid:
                        continue  # 子代理内部线程,不单独呈现
                    if not _own(sess):
                        continue
                    sessions.append({
                        "id": sid,
                        "agent_id": self.agent.name or "main",
                        "messages": len(sess.messages),
                        "last_accessed": sess.last_accessed.isoformat(),
                    })
            except Exception as e:
                logger.warning(f"[Sessions API] 读取主agent sessions失败: {e}")

            return {"total": len(sessions), "sessions": sessions}

        @self._app.get("/api/agent/sessions/agents")
        async def agent_sessions_agents():
            """所有 agent 列表（供 Sessions 按 agent 筛选下拉）"""
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            return {"agents": storage.list_session_agents()}

        @self._app.get("/api/agent/sessions/history")
        async def agent_sessions_history(limit: int = Query(20), agent_id: str = Query(""),
                                         scope: str = Query("mine"),
                                         request: Request = None):
            """对话优先：最近 N 个“对话根”（主会话，不含子代理内部 thread）。

            默认个人口径：无论角色只看自己（该 agent 用户跨 web/钉钉等全部渠道）的对话，
            供「个人空间」对话/会话入口使用（admin 亦只看自己）；
            仅当 admin 显式传 scope=all 时才返回全站（运维「会话管理」用）。
            每条带 channel（web/dingtalk/other，供前端徽标）。"""
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            tag, can_all, actor = "", False, None
            if request is not None:
                try:
                    actor = await _get_authz(request)
                    can_all = _has_perm(actor, "admin.monitor")
                    tag = WebServer._owner_tag(str(actor.get("uid")))
                except Exception:
                    can_all = True
            if not can_all and not tag:
                return {"total": 0, "sessions": []}
            cap = min(max(limit, 1), 200)
            if can_all and scope == "all":
                # 管理端运维视图：全站会话（admin 不限；部门管理员仅本部门成员）
                rows = storage.list_conversations(cap)
                if actor is not None:
                    rows = _filter_tags_by_dept(actor, rows, "user_id")
            else:
                # 我的会话（含 admin 个人视角）：同一 agent 用户跨渠道合并
                # （web + 钉钉 + 其它 tag:{uid} 渠道）
                rows = storage.list_conversations_for_agent_user(actor.get("uid"), cap)
            if agent_id:
                rows = [r for r in rows if (r.get("agent_id") or "") == agent_id]
            sessions = [{
                "id": r["conversation_id"],
                "agent_id": r.get("agent_id") or "",
                "user_id": r.get("user_id") or "",
                "channel": r.get("channel") or "other",
                "channel_kind": r.get("channel_kind") or "other",
                "messages": r["msg_count"],
                "thread_count": r.get("thread_count") or 0,
                "last_accessed": r["last_at"],
                "first_accessed": r["first_at"],
                "title": r.get("title") or "",
                "pinned": int(r.get("pinned") or 0),
            } for r in rows]
            return {"total": len(sessions), "sessions": sessions}

        @self._app.get("/api/agent/sessions/search")
        async def agent_sessions_search(q: str = Query(""), limit: int = Query(30), request: Request = None):
            """在我的会话消息里做内容检索(个人跨渠道口径; admin 走全站)"""
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            keyword = str(q or "").strip()
            if len(keyword) < 1:
                return {"total": 0, "results": []}
            admin, uid = False, None
            if request is not None:
                try:
                    actor = await _get_authz(request)
                    admin = _has_perm(actor, "admin.monitor")
                    uid = actor.get("uid")
                except Exception:
                    return JSONResponse({"error": "Unauthorized"}, status_code=401)
            results = storage.search_conversation_messages(keyword, uid, limit, admin=admin)
            return {"total": len(results), "results": results}

        @self._app.patch("/api/agent/sessions")
        async def agent_session_update(request: Request = None, session_id: str = Query(...)):
            """重命名/置顶会话(仅归属人或 admin)"""
            sid = str(session_id or "").strip()
            if not sid:
                return JSONResponse({"error": "Missing session_id"}, status_code=400)
            try:
                u = await _get_auth(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            admin = _has_perm(u, "*")
            tag = WebServer._owner_tag(str(u.get("uid")))
            if self._session_access(sid, tag, admin) == "deny":
                return JSONResponse({"error": "Session not found"}, status_code=404)
            try:
                body = await request.json()
            except Exception:
                return JSONResponse({"error": "请求体需为 JSON"}, status_code=400)
            title = body.get("title") if "title" in body else None
            pinned = body.get("pinned") if "pinned" in body else None
            if title is not None and not isinstance(title, str):
                return JSONResponse({"error": "title 需为字符串"}, status_code=400)
            if pinned is not None and not isinstance(pinned, bool):
                return JSONResponse({"error": "pinned 需为布尔值"}, status_code=400)
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            flags = storage.set_conversation_flags(sid, title=title, pinned=pinned)
            return {"success": True, "session_id": sid, **flags}

        @self._app.delete("/api/agent/sessions")
        async def agent_session_delete(session_id: str = Query(...), request: Request = None):
            """逻辑删除在线会话(对话根): 列表不再显示, 消息数据保留供审计/分析。

            仅会话所属人(或 admin)可删; 群会话(多人共享)与子代理内部线程不允许直接删除,
            正在执行中的会话返回 409 提示先停止。钉钉等外部渠道的**单聊**与 web 一样
            按归属人逻辑删除(可由管理员经 /api/agent/sessions/restore 恢复)。
            """
            sid = str(session_id or "").strip()
            if not sid:
                return JSONResponse({"error": "Missing session_id"}, status_code=400)
            try:
                u = await _get_auth(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            admin = _has_perm(u, "*")
            tag = WebServer._owner_tag(str(u.get("uid")))
            if self._session_access(sid, tag, admin) == "deny":
                return JSONResponse({"error": "Session not found"}, status_code=404)
            if sid.startswith("dingtalk_group:"):
                return JSONResponse({"error": "群会话不支持删除"}, status_code=400)
            if "#" in sid:
                return JSONResponse({"error": "子代理内部线程不支持删除"}, status_code=400)

            if self.agent and self.agent.session_manager:
                sess = self.agent.session_manager.sessions.get(sid)
                if sess is not None and getattr(sess, "is_streaming", False):
                    return JSONResponse({"error": "会话正在执行，请先停止后再删除"}, status_code=409)
                targets = [
                    k for k in list(self.agent.session_manager.sessions.keys())
                    if k == sid or k.startswith(sid + "#")
                ]
                for key in targets:
                    self.agent.session_manager.sessions.pop(key, None)

            storage = get_storage()
            stats = storage.soft_delete_conversation(sid, deleted_by=tag) if storage else {}
            with self._session_lock:
                self._session_owners.pop(sid, None)
                self._session_owner_names.pop(sid, None)
            logger.info(f"[Sessions API] 逻辑删除会话 {sid} 归属={tag}: {stats}")
            return {"success": True, "session_id": sid, "soft": True, **stats}

        @self._app.post("/api/agent/sessions/restore")
        async def agent_session_restore(session_id: str = Query(...), request: Request = None):
            """恢复被逻辑删除的会话(会话归属人或 admin)"""
            sid = str(session_id or "").strip()
            if not sid:
                return JSONResponse({"error": "Missing session_id"}, status_code=400)
            try:
                u = await _get_auth(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            admin = _has_perm(u, "*")
            tag = WebServer._owner_tag(str(u.get("uid")))
            # 消息数据仍在, 归属判定照旧可用(admin 恒 allow)
            if self._session_access(sid, tag, admin) == "deny":
                return JSONResponse({"error": "Session not found"}, status_code=404)
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            if not storage.restore_conversation(sid):
                return JSONResponse({"error": "该会话未被删除"}, status_code=404)
            logger.info(f"[Sessions API] 恢复会话 {sid} 归属={tag}")
            return {"success": True, "session_id": sid}

        @self._app.get("/api/agent/sessions/running")
        async def agent_sessions_running(request: Request = None):
            """「运行中」会话（本人）：正在执行、占用 Agent worker 的活跃会话。

            判定口径见 running_sessions_snapshot()：worker 池启用时以池登记为准，
            关闭时即内存流式中会话（与 metrics agent_running_streams 同源）。
            普通用户仅见自己（跨渠道同 agent 用户），admin 见全部。
            """
            tag, admin, actor = "", False, None
            if request is not None:
                try:
                    actor = await _get_authz(request)
                    admin = _has_perm(actor, "admin.monitor")
                    tag = WebServer._owner_tag(str(actor.get("uid")))
                except Exception:
                    admin = True  # DISABLE_AUTH / 鉴权缺失场景视为 admin
            if not admin and not tag:
                return {"total": 0, "sessions": []}
            sessions = self.running_sessions_snapshot(admin=admin, tag=tag)
            # 部门范围管理员(admin 视图)按部门过滤；个人视图已按 tag 限定，不再二次过滤
            if admin and actor is not None and _scope_dept(actor) is not None:
                sessions = _filter_tags_by_dept(actor, sessions, "tag")
            return {"total": len(sessions), "sessions": sessions}

        @self._app.get("/api/my/overview")
        async def my_overview(request: Request = None):
            """个人工作台聚合：当前登录用户本人跨渠道数据（与角色无关，admin 亦只看自己）。

            返回 {user, sessions:{total,running}, memory:{mine,global}}，供 Dashboard「总览」
            卡片使用；不依赖会随角色切为全局口径的 /api/sessions、/api/agent/sessions/history。
            """
            u: dict[str, Any] = {}
            if request is not None:
                try:
                    u = await _get_auth(request)
                except Exception:
                    u = {}
            uid = str(u.get("uid", "")) or ""
            tag = WebServer._owner_tag(uid) if uid and uid not in ("anon", "0", "None") else ""
            storage = get_storage()
            ident = _user_identity_for_uid(uid)
            name = ident["name"] or u.get("name", "") or uid
            work_id = ident["work_id"] or (u.get("work_id") or "")
            sessions_total, running = 0, []
            if tag and storage:
                try:
                    sessions_total = len(storage.list_conversations_for_agent_user(uid, 500))
                except Exception as e:
                    logger.warning(f"[my/overview] 会话统计失败: {e}")
                try:
                    running = self.running_sessions_snapshot(admin=False, tag=tag)
                except Exception as e:
                    logger.warning(f"[my/overview] 运行中统计失败: {e}")
            mem_mine = mem_global = 0
            if storage:
                try:
                    mem_mine = storage.count_memories(scope="user", owner_id=tag) if tag else 0
                    mem_global = storage.count_memories(scope="global")
                except Exception as e:
                    logger.warning(f"[my/overview] 记忆统计失败: {e}")
            return {
                "user": {"uid": uid, "name": name,
                         "work_id": work_id,
                         "role": u.get("role", "")},
                "sessions": {"total": sessions_total, "running": len(running)},
                "memory": {"mine": mem_mine, "global": mem_global},
            }

        @self._app.get("/api/my/dingtalk/private-rounds")
        async def my_dingtalk_private_rounds(request: Request = None,
                                              conversation_id: str = ""):
            """钉钉群敏感轮私有落库(触发人本人)：当前用户在群共享根触发的敏感轮内容。

            敏感工具产出 + 含敏感结果的最终回复按产品要求不落群根(他人不可见、上下文
            不含敏感轮)，改存 dingtalk_private_messages(按 dingtalk:{uid} 关联)。
            本接口个人口径：uid 取自登录态, admin 亦只看自己; conversation_id 传群根
            session_id 可只看某群。返回各轮摘要 + 消息明细, 供前端「我的会话/群历史」
            按需展示给触发人本人。
            """
            u: dict[str, Any] = {}
            if request is not None:
                try:
                    u = await _get_auth(request)
                except Exception:
                    u = {}
            uid = str(u.get("uid", "")) or ""
            if not uid or uid in ("anon", "0", "None"):
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            storage = get_storage()
            if not storage:
                return {"rounds": []}
            owner_tag = f"dingtalk:{uid}"
            try:
                rounds = storage.list_dingtalk_private_rounds(
                    owner_tag, source_conversation=conversation_id or "")
                out = []
                for r in rounds:
                    msgs = storage.list_dingtalk_private_messages(
                        owner_tag, source_conversation=r["source_conversation"],
                        round_id=r["round_id"])
                    out.append({
                        "conversation_id": r["source_conversation"],
                        "round_id": r["round_id"],
                        "msg_count": r["msg_count"],
                        "created_at": r["last_at"],
                        "messages": msgs,
                    })
                return {"rounds": out}
            except Exception as e:
                logger.warning(f"[my/dingtalk/private-rounds] 查询失败: {e}")
                return {"rounds": []}

        @self._app.get("/api/agent/sessions/messages")
        async def agent_session_messages(session_id: str = Query(...), request: Request = None):
            if not self.agent or not self.agent.session_manager:
                return JSONResponse({"error": "Session manager not initialized"}, status_code=503)
            tag, admin = "", False
            if request is not None:
                try:
                    u = await _get_auth(request)
                    admin = _has_perm(u, "*")
                    tag = WebServer._owner_tag(str(u.get("uid")))
                except Exception:
                    admin = True
            # 访问控制：非 admin 仅限本人会话（内存归属或 DB 归属均校验）
            if not admin and self._session_access(session_id, tag, admin) == "deny":
                return JSONResponse({"error": "Session not found"}, status_code=404)

            session = self.agent.session_manager.sessions.get(session_id)
            agent_name = self.agent.name or "main"

            if not session and self.agent.subagent_manager:
                try:
                    for inst in list(self.agent.subagent_manager._active_subagents.values()):
                        sub_agent = inst.agent
                        if sub_agent and sub_agent.session_manager:
                            sess = sub_agent.session_manager.sessions.get(session_id)
                            if sess:
                                session = sess
                                agent_name = sub_agent.name or sub_agent.agent_id or inst.template or "sub"
                                break
                except Exception as e:
                    logger.warning(f"[Sessions API] 查找子代理session失败: {e}")

            if not session:
                # 内存未命中：从数据库恢复历史会话消息
                storage = get_storage()
                if storage:
                    db_msgs = storage.get_messages(session_id)
                    if db_msgs:
                        return {
                            "session_id": session_id,
                            "agent_id": "(history)",
                            "messages": db_msgs,
                            "count": len(db_msgs),
                        }
                return JSONResponse({"error": "Session not found"}, status_code=404)

            msgs = []
            for m in session.messages:
                if isinstance(m, dict):
                    msg = {"role": m.get("role", ""), "content": m.get("content") or ""}
                    if m.get("tool_calls"):
                        msg["tool_calls"] = m["tool_calls"]
                    if m.get("tool_call_id"):
                        msg["tool_call_id"] = m["tool_call_id"]
                    if m.get("name"):
                        msg["name"] = m["name"]
                    msgs.append(msg)
            return {"session_id": session_id, "agent_id": agent_name, "messages": msgs, "count": len(msgs)}

        @self._app.get("/api/agents")
        async def list_agents():
            config_dir = self.agent.config_dir if self.agent else ""
            agents_dir = os.path.join(config_dir, "agents") if config_dir else ""
            if not agents_dir or not os.path.isdir(agents_dir):
                return []
            result = []
            for dir_name in os.listdir(agents_dir):
                agent_path = os.path.join(agents_dir, dir_name)
                if not os.path.isdir(agent_path):
                    continue
                prompt_file = os.path.join(agent_path, "PROMPT.md")
                if not os.path.exists(prompt_file):
                    continue
                skills = []
                skills_dir = os.path.join(agent_path, "skills")
                if os.path.isdir(skills_dir):
                    for sdir in os.listdir(skills_dir):
                        if os.path.isfile(os.path.join(skills_dir, sdir, "SKILL.md")):
                            skills.append(sdir)
                result.append({"name": dir_name, "dir": dir_name, "skills": skills})
            return result

        def _agent_prompt_file(name: str) -> str | None:
            config_dir = self.agent.config_dir if self.agent else ""
            if not config_dir:
                return None
            p = os.path.join(config_dir, "agents", name, "PROMPT.md")
            return p if os.path.isfile(p) else None

        @self._app.get("/api/agents/{name}/prompt")
        async def get_agent_prompt(name: str):
            prompt_file = _agent_prompt_file(name)
            if not prompt_file:
                raise HTTPException(404, "Not found")
            with open(prompt_file, encoding="utf-8") as f:
                return {"content": f.read()}

        @self._app.put("/api/agents/{name}/prompt")
        async def update_agent_prompt(name: str, request: Request):
            prompt_file = _agent_prompt_file(name)
            if not prompt_file:
                raise HTTPException(404, "Not found")
            data = await request.json()
            if not data or "content" not in data:
                return JSONResponse({"error": "Missing content"}, status_code=400)
            with open(prompt_file, "w", encoding="utf-8") as f:
                f.write(data["content"])
            if self.agent and self.agent.subagent_manager:
                self.agent.subagent_manager.reload_template(name)
            return {"success": True}

        def _skills_dir_for(name: str) -> str | None:
            config_dir = self.agent.config_dir if self.agent else ""
            if not config_dir:
                return None
            d = os.path.join(config_dir, "agents", name, "skills")
            return d if os.path.isdir(d) else None

        @self._app.get("/api/agents/{name}/skills")
        async def list_agent_skills(name: str):
            skills_dir = _skills_dir_for(name)
            if not skills_dir:
                return []
            result = []
            for sdir in os.listdir(skills_dir):
                if os.path.isfile(os.path.join(skills_dir, sdir, "SKILL.md")):
                    result.append(sdir)
            return result

        @self._app.get("/api/agents/{name}/skills/{skill_name}")
        async def get_agent_skill(name: str, skill_name: str):
            skills_dir = _skills_dir_for(name)
            if not skills_dir:
                raise HTTPException(404, "Not found")
            skill_file = os.path.join(skills_dir, skill_name, "SKILL.md")
            if not os.path.isfile(skill_file):
                raise HTTPException(404, "Not found")
            with open(skill_file, encoding="utf-8") as f:
                return {"content": f.read()}

        @self._app.put("/api/agents/{name}/skills/{skill_name}")
        async def update_agent_skill(name: str, skill_name: str, request: Request):
            skills_dir = _skills_dir_for(name)
            if not skills_dir:
                raise HTTPException(404, "Not found")
            skill_file = os.path.join(skills_dir, skill_name, "SKILL.md")
            if not os.path.isfile(skill_file):
                raise HTTPException(404, "Not found")
            data = await request.json()
            if not data or "content" not in data:
                return JSONResponse({"error": "Missing content"}, status_code=400)
            with open(skill_file, "w", encoding="utf-8") as f:
                f.write(data["content"])
            return {"success": True}

        @self._app.post("/api/agents/{name}/skills")
        async def create_agent_skill(name: str, request: Request):
            skills_dir = _skills_dir_for(name)
            if not skills_dir:
                return JSONResponse({"error": "Agent not found"}, status_code=404)
            data = await request.json()
            if not data or "name" not in data:
                return JSONResponse({"error": "Missing name"}, status_code=400)
            skill_dir = os.path.join(skills_dir, data["name"])
            if os.path.exists(skill_dir):
                return JSONResponse({"error": "Skill already exists"}, status_code=409)
            os.makedirs(skill_dir, exist_ok=True)
            with open(os.path.join(skill_dir, "SKILL.md"), "w", encoding="utf-8") as f:
                f.write(data.get("content", ""))
            return {"success": True}

        @self._app.delete("/api/agents/{name}/skills/{skill_name}")
        async def delete_agent_skill(name: str, skill_name: str):
            import shutil
            skills_dir = _skills_dir_for(name)
            if not skills_dir:
                raise HTTPException(404, "Not found")
            skill_dir = os.path.join(skills_dir, skill_name)
            if not os.path.isdir(skill_dir):
                raise HTTPException(404, "Not found")
            shutil.rmtree(skill_dir)
            return {"success": True}

        # ===== RBAC API（角色 / 用户 / 部门；细粒度权限 + 部门数据隔离） =====
        def _get_rbac():
            from security.rbac import RBACManager
            st = get_storage()
            if st is not None:
                return RBACManager(st)
            if self.agent and getattr(self.agent, "rbac", None):
                return self.agent.rbac
            return None

        def _require_rbac():
            rbac = _get_rbac()
            if not rbac:
                raise HTTPException(503, "RBAC not initialized")
            return rbac

        def _guard_user_target(actor: dict, rbac, user_id: int) -> dict:
            """取目标用户并校验部门范围；部门管理员不得操作管理员账号。"""
            target = rbac.get_user(user_id)
            if not target:
                raise HTTPException(404, "User not found")
            if not _dept_visible(actor, target.get("department") or ""):
                raise HTTPException(403, "无权访问其他部门用户")
            if _scope_dept(actor) is not None and target.get("role") == "admin":
                raise HTTPException(403, "无权操作管理员账号")
            return target

        def _guard_role_assign(actor: dict, rbac, role: str):
            """部门范围管理员不得分配超管/全站范围角色(防越权)。"""
            if _scope_dept(actor) is None or not role:
                return
            r = rbac.get_role(role)
            perms = (r or {}).get("permissions") or []
            if role == "admin" or "*" in perms or (r or {}).get("data_scope") == "all":
                raise HTTPException(403, "无权分配该角色")

        @self._app.get("/api/rbac/permissions")
        async def rbac_permission_catalog(request: Request):
            await _require_perm(request, "admin.roles")
            return _require_rbac().permission_catalog()

        @self._app.get("/api/rbac/roles")
        async def rbac_list_roles(request: Request):
            await _require_perm(request, "admin.roles")
            return {"roles": _require_rbac().list_roles()}

        @self._app.post("/api/rbac/roles")
        async def rbac_create_role(request: Request):
            await _require_perm(request, "admin.roles")
            rbac = _require_rbac()
            data = await request.json()
            name = (data or {}).get("name", "").strip() if isinstance(data, dict) else ""
            if not name:
                return JSONResponse({"error": "Missing name"}, status_code=400)
            if name in ("admin", "default"):
                return JSONResponse({"error": "内置角色不可重建"}, status_code=400)
            rbac.create_role(
                name=name,
                description=data.get("description", ""),
                allowed_tools=data.get("allowed_tools", []),
                allowed_agents=data.get("allowed_agents", []),
                permissions=data.get("permissions", []),
                data_scope=data.get("data_scope", "self"),
            )
            return {"success": True, "name": name}

        @self._app.get("/api/rbac/roles/options")
        async def rbac_role_options(request: Request):
            """角色下拉选项（用户管理需要分配角色，故 admin.users 亦可读取，仅返回名字/范围）。"""
            await _require_perm(request, "admin.users")
            roles = _require_rbac().list_roles()
            return {"roles": [{"name": r["name"], "description": r.get("description", ""),
                               "data_scope": r.get("data_scope"), "builtin": r.get("builtin")}
                              for r in roles]}

        @self._app.get("/api/rbac/roles/{name}")
        async def rbac_get_role(name: str, request: Request):
            await _require_perm(request, "admin.roles")
            role = _require_rbac().get_role(name)
            if not role:
                raise HTTPException(404, "Role not found")
            return role

        @self._app.put("/api/rbac/roles/{name}")
        async def rbac_update_role(name: str, request: Request):
            await _require_perm(request, "admin.roles")
            rbac = _require_rbac()
            if name in ("admin", "default"):
                return JSONResponse({"error": "内置角色不可修改"}, status_code=400)
            data = await request.json()
            if not data:
                return JSONResponse({"error": "Missing body"}, status_code=400)
            rbac.update_role(
                name=name,
                description=data.get("description"),
                allowed_tools=data.get("allowed_tools"),
                allowed_agents=data.get("allowed_agents"),
                permissions=data.get("permissions"),
                data_scope=data.get("data_scope"),
            )
            return {"success": True}

        @self._app.delete("/api/rbac/roles/{name}")
        async def rbac_delete_role(name: str, request: Request):
            await _require_perm(request, "admin.roles")
            if name in ("admin", "default") or not _require_rbac().delete_role(name):
                return JSONResponse({"error": "Cannot delete built-in role"}, status_code=400)
            return {"success": True}

        @self._app.get("/api/rbac/users")
        async def rbac_list_users(request: Request):
            actor = await _require_perm(request, "admin.users")
            rbac = _require_rbac()
            users = rbac.list_users_with_password_flag()
            dept = _scope_dept(actor)
            if dept is not None:
                users = [u for u in users if (u.get("department") or "") == dept]
            for u in users:
                u["identities"] = rbac.list_user_identities(u["id"])
            return {"users": users, "scope_department": dept}

        @self._app.post("/api/rbac/users")
        async def rbac_create_user(request: Request):
            actor = await _require_perm(request, "admin.users")
            rbac = _require_rbac()
            data = await request.json()
            if not data or not (data.get("name") or "").strip():
                return JSONResponse({"error": "Missing name"}, status_code=400)
            dept = _scope_dept(actor)
            department = data.get("department", "")
            if dept is not None:
                department = dept  # 部门管理员只能创建本部门成员
            _guard_role_assign(actor, rbac, data.get("role", "default"))
            user_id = rbac.create_user(
                name=data["name"].strip(),
                department=department,
                role=data.get("role", "default"),
                work_id=(data.get("work_id") or "").strip(),
            )
            pw = (data.get("password") or "").strip()
            if pw:
                get_storage().set_user_password(user_id, pw)
            for ident in data.get("identities", []):
                if ident.get("platform") and ident.get("platform_uid"):
                    rbac.bind_identity(user_id, ident["platform"], ident["platform_uid"])
            user = rbac.get_user(user_id)
            user["identities"] = rbac.list_user_identities(user_id)
            return {"success": True, "user": user}

        @self._app.get("/api/rbac/users/{user_id}")
        async def rbac_get_user(user_id: int, request: Request):
            actor = await _require_perm(request, "admin.users")
            rbac = _require_rbac()
            _guard_user_target(actor, rbac, user_id)
            user = rbac.get_user_with_password_flag(user_id)
            if not user:
                raise HTTPException(404, "User not found")
            user["identities"] = rbac.list_user_identities(user_id)
            return user

        @self._app.put("/api/rbac/users/{user_id}")
        async def rbac_update_user(user_id: int, request: Request):
            actor = await _require_perm(request, "admin.users")
            rbac = _require_rbac()
            _guard_user_target(actor, rbac, user_id)
            data = await request.json()
            if not data:
                return JSONResponse({"error": "Missing body"}, status_code=400)
            dept = _scope_dept(actor)
            new_dept = data.get("department")
            if dept is not None:
                # 部门管理员不得把成员迁出本部门
                if new_dept is not None and (new_dept or "") != dept:
                    raise HTTPException(403, "无权调整成员部门")
                new_dept = dept
            if data.get("role") is not None:
                _guard_role_assign(actor, rbac, data.get("role"))
            rbac.update_user(
                user_id=user_id,
                name=data.get("name"),
                department=new_dept,
                role=data.get("role"),
                work_id=data.get("work_id"),
            )
            pw = (data.get("password") or "").strip()
            if pw:
                get_storage().set_user_password(user_id, pw)
            return {"success": True}

        @self._app.delete("/api/rbac/users/{user_id}")
        async def rbac_delete_user(user_id: int, request: Request):
            actor = await _require_perm(request, "admin.users")
            rbac = _require_rbac()
            _guard_user_target(actor, rbac, user_id)
            if actor.get("uid") == user_id:
                return JSONResponse({"error": "不能删除当前登录账号"}, status_code=400)
            rbac.delete_user(user_id)
            return {"success": True}

        @self._app.post("/api/rbac/users/{user_id}/toggle")
        async def rbac_toggle_user(user_id: int, request: Request):
            actor = await _require_perm(request, "admin.users")
            rbac = _require_rbac()
            _guard_user_target(actor, rbac, user_id)
            if actor.get("uid") == user_id:
                return JSONResponse({"error": "不能禁用当前登录账号"}, status_code=400)
            user = rbac.get_user(user_id)
            if user["status"] == "active":
                rbac.disable_user(user_id)
            else:
                rbac.enable_user(user_id)
            user = rbac.get_user(user_id)
            return {"success": True, "status": user["status"]}

        @self._app.post("/api/rbac/users/{user_id}/identities")
        async def rbac_bind_identity(user_id: int, request: Request):
            actor = await _require_perm(request, "admin.users")
            rbac = _require_rbac()
            _guard_user_target(actor, rbac, user_id)
            data = await request.json()
            if not data or "platform" not in data or "platform_uid" not in data:
                return JSONResponse({"error": "Missing platform or platform_uid"}, status_code=400)
            rbac.bind_identity(user_id, data["platform"], data["platform_uid"])
            return {"success": True}

        @self._app.delete("/api/rbac/identities/{identity_id}")
        async def rbac_unbind_identity(identity_id: int, request: Request):
            actor = await _require_perm(request, "admin.users")
            rbac = _require_rbac()
            with get_storage().get_connection() as conn:
                row = conn.execute(
                    "SELECT user_id FROM rbac_user_identities WHERE id=?", (identity_id,)
                ).fetchone()
            if row:
                _guard_user_target(actor, rbac, row[0])
            rbac.unbind_identity(identity_id)
            return {"success": True}

        # ===== 部门管理（数据隔离的归属维度） =====
        @self._app.get("/api/rbac/departments")
        async def rbac_list_departments(request: Request):
            await _require_perm(request, "admin.departments")
            return {"departments": _require_rbac().list_departments()}

        @self._app.post("/api/rbac/departments")
        async def rbac_create_department(request: Request):
            await _require_perm(request, "admin.departments")
            data = await request.json()
            name = (data.get("name") or "").strip()
            if not name:
                return JSONResponse({"error": "Missing name"}, status_code=400)
            _require_rbac().create_department(
                name=name, description=data.get("description", ""),
                manager_id=data.get("manager_id"))
            return {"success": True, "name": name}

        @self._app.put("/api/rbac/departments/{name}")
        async def rbac_update_department(name: str, request: Request):
            await _require_perm(request, "admin.departments")
            data = await request.json()
            _require_rbac().update_department(
                name=name, description=data.get("description"),
                manager_id=data.get("manager_id"),
                new_name=(data.get("name") or "").strip() or None)
            return {"success": True}

        @self._app.delete("/api/rbac/departments/{name}")
        async def rbac_delete_department(name: str, request: Request):
            await _require_perm(request, "admin.departments")
            ok, reason = _require_rbac().delete_department(name)
            if not ok:
                return JSONResponse({"error": reason}, status_code=400)
            return {"success": True}

        # ===== Memory 管理 API（WebUI 后台；列表为个人口径，增删改按归属校验） =====
        def _mem_tag(u: dict) -> str:
            """当前登录用户的记忆归属 tag；无有效身份(anon/0/None)时为空。"""
            raw = str(u.get("uid", ""))
            return WebServer._owner_tag(raw) if raw and raw not in ("anon", "0", "None") else ""

        @self._app.get("/api/memories")
        async def list_memories(scope: str = Query(""), category: str = Query(""),
                                owner_id: str = Query(""), q: str = Query(""),
                                limit: int = Query(100), offset: int = Query(0),
                                view: str = Query("mine"), request: Request = None):
            """记忆列表（个人口径，消除越权）。

            view=mine（默认）：无论普通用户还是 admin，都只返回「本人私有
            (scope=user, owner=本人)」的记忆，不含 global 公共记忆，
            供「个人空间 · 记忆管理」页使用；
            view=all（仅 admin）：跨用户全量列表（含 global 公共 + 全部人私有），
            保留运维/管理能力（scope/owner_id/category/q 筛选仍可在可见集内叠加）。
            """
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            u = await _get_authz(request) if request is not None else {}
            visible_to = _mem_tag(u)
            if view == "all":
                if not _has_perm(u, "admin.memories"):
                    view = "mine"  # 无全站权限忽略全量请求，强制个人口径
                else:
                    visible_to = ""
            rows = storage.list_memories(scope=scope, owner_id=owner_id,
                                         category=category, keyword=q,
                                         limit=min(max(limit, 1), 500),
                                         offset=max(offset, 0),
                                         visible_to=visible_to)
            total = storage.count_memories(scope=scope, owner_id=owner_id,
                                           category=category, keyword=q,
                                           visible_to=visible_to)
            return {"memories": rows, "total": total}

        def _mem_write_allowed(u: dict, row: dict) -> bool:
            """判断当前用户能否写这条记忆：admin/全站记忆权限可；否则仅本人私有记忆的属主可。"""
            if _has_perm(u, "admin.memories"):
                return True
            return bool(row and row.get("scope") == "user"
                        and row.get("owner_id") == _mem_tag(u))

        @self._app.post("/api/memories")
        async def create_memory(request: Request):
            await _require_perm(request, "admin.memories")
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            data = await request.json()
            if not data or not (data.get("content") or "").strip():
                return JSONResponse({"error": "Missing content"}, status_code=400)
            mid = storage.save_memory(
                scope=data.get("scope", "global"),
                owner_id=data.get("owner_id", ""),
                category=data.get("category", "knowledge"),
                content=data.get("content", ""),
                agent_id=data.get("agent_id", ""),
                source=data.get("source", "admin"),
                importance=data.get("importance", 3),
            )
            return {"id": mid, "success": True}

        @self._app.put("/api/memories/{memory_id}")
        async def update_memory(memory_id: int, request: Request):
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            u = await _get_authz(request)
            row = storage.get_memory(memory_id)
            if not row:
                return JSONResponse({"error": "Memory not found"}, status_code=404)
            if not _mem_write_allowed(u, row):
                return JSONResponse({"error": "Permission denied"}, status_code=403)
            data = await request.json()
            if not data:
                return JSONResponse({"error": "Missing body"}, status_code=400)
            if not _has_perm(u, "admin.memories"):
                # 无全站记忆权限仅能编辑自己私有记忆的内容字段，不得改归属/公开范围
                data.pop("scope", None)
                data.pop("owner_id", None)
            ok = storage.update_memory(
                memory_id,
                content=data.get("content"),
                importance=data.get("importance"),
                category=data.get("category"),
                scope=data.get("scope"),
                owner_id=data.get("owner_id"),
            )
            return {"success": ok}

        @self._app.delete("/api/memories/{memory_id}")
        async def delete_memory(memory_id: int, request: Request):
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            u = await _get_authz(request)
            row = storage.get_memory(memory_id)
            if not row:
                return JSONResponse({"error": "Memory not found"}, status_code=404)
            if not _mem_write_allowed(u, row):
                return JSONResponse({"error": "Permission denied"}, status_code=403)
            ok = storage.delete_memory(memory_id)
            if not ok:
                return JSONResponse({"error": "Memory not found"}, status_code=404)
            return {"success": True}

        # ===== Memory Proposals API（全站记忆权限，运维审批） =====
        @self._app.get("/api/memory/proposals")
        async def memory_list_proposals(status: str = Query("pending"),
                                        request: Request = None):
            await _require_perm(request, "admin.memories")
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=500)
            return {"proposals": storage.list_proposals(status)}

        @self._app.post("/api/memory/proposals/{pid}/approve")
        async def memory_approve(pid: int, request: Request):
            await _require_perm(request, "admin.memories")
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=500)
            p = storage.get_proposal(pid)
            if not p or p["status"] != "pending":
                return JSONResponse({"error": "invalid proposal"}, status_code=400)
            storage.save_memory(
                scope="global", owner_id="", category="knowledge",
                content=p["content"], source="admin",
            )
            storage.update_proposal_status(pid, "approved", "admin")
            return {"success": True}

        @self._app.post("/api/memory/proposals/{pid}/reject")
        async def memory_reject(pid: int, request: Request):
            await _require_perm(request, "admin.memories")
            storage = get_storage()
            if not storage:
                return JSONResponse({"error": "storage unavailable"}, status_code=500)
            storage.update_proposal_status(pid, "rejected", "admin")
            return {"success": True}

        # ===== 管理/用量域 Router（Wave B：从 server.py 拆出）=====
        from web.routers.admin import build_admin_router
        self._app.include_router(build_admin_router(self))

        # ===== 能力市场 + 云端托管安装 Router（P4）=====
        from web.routers.market import build_market_router
        self._app.include_router(build_market_router(self))

        # ===== 知识库(RAG)只读代理 Router（员工端经 agent 访问 wiki/search）=====
        from web.routers.knowledge import build_knowledge_router
        self._app.include_router(build_knowledge_router(self))

        # ===== 算力网关用量代理 Router（个人中心读本人算力用量, 用户 OBO）=====
        from web.routers.gateway_usage import build_gateway_usage_router
        self._app.include_router(build_gateway_usage_router(self))

        # ===== 工作区文件列表（服务端共享目录，需工作区权限）=====
        @self._app.get("/api/workspace/files")
        async def workspace_files(request: Request):
            await _require_perm(request, "admin.workspace")
            if not self.agent:
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)
            ws = self.agent.workspace
            if not os.path.isdir(ws):
                return {"files": []}
            entries = []
            for fname in os.listdir(ws):
                fpath = os.path.join(ws, fname)
                if os.path.isfile(fpath):
                    stat = os.stat(fpath)
                    entries.append({
                        "name": fname,
                        "size": stat.st_size,
                        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    })
            entries.sort(key=lambda e: e["modified"], reverse=True)
            return {"files": entries}

        # ===== 对话附件上传(在线模式): 写入「我的工作区」uploads/ =====
        max_upload_bytes = 20 * 1024 * 1024
        allowed_upload_exts = {
            ".txt", ".md", ".json", ".csv", ".py", ".ts", ".js", ".go", ".java", ".sh",
            ".yaml", ".yml", ".log", ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp",
            ".docx", ".xlsx", ".pptx",
        }

        def _user_workspace_dir(uid: str) -> str:
            """调用方自己的工作区(与 worker 池布局一致: <root workspace>/users/u_{uid})"""
            try:
                from web.worker_pool import WebUserWorkerPool
                safe = WebUserWorkerPool._safe_dir(str(uid))
            except Exception:
                safe = "".join(c for c in str(uid) if c.isalnum() or c in ("-", "_")) or "anon"
            return os.path.join(self.agent.workspace, "users", f"u_{safe}")

        @self._app.get("/api/workspace/my/files")
        async def my_workspace_files(limit: int = Query(200), request: Request = None):
            """列出「我的工作区」文件(对话产物), 供员工端产物面板预览"""
            if not self.agent:
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)
            try:
                auth = await _get_auth(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            root = _user_workspace_dir(str(auth.get("uid", "anon")))
            if not os.path.isdir(root):
                return {"files": []}
            entries = []
            for dirpath, _dirs, files in os.walk(root):
                for fn in files:
                    fp = os.path.join(dirpath, fn)
                    try:
                        st = os.stat(fp)
                    except OSError:
                        continue
                    entries.append({
                        "relPath": os.path.relpath(fp, root).replace(os.sep, "/"),
                        "name": fn,
                        "size": st.st_size,
                        "modified": datetime.fromtimestamp(st.st_mtime).isoformat(),
                    })
            entries.sort(key=lambda e: e["modified"], reverse=True)
            return {"files": entries[: max(1, min(int(limit), 500))]}

        @self._app.get("/api/workspace/my/file")
        async def my_workspace_file(path: str = Query(...), request: Request = None):
            """读取「我的工作区」里的文件(产物预览/下载); 路径必须落在自己的工作区内"""
            if not self.agent:
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)
            try:
                auth = await _get_auth(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            root = os.path.realpath(_user_workspace_dir(str(auth.get("uid", "anon"))))
            target = os.path.realpath(os.path.join(root, str(path or "")))
            if not (target == root or target.startswith(root + os.sep)):
                return JSONResponse({"error": "路径越界"}, status_code=400)
            if not os.path.isfile(target):
                return JSONResponse({"error": "文件不存在"}, status_code=404)
            return FileResponse(target)

        @self._app.delete("/api/workspace/my/file")
        async def delete_my_workspace_file(path: str = Query(...), request: Request = None):
            """删除「我的工作区」里的文件(产物面板); 路径必须落在自己的工作区内"""
            if not self.agent:
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)
            try:
                auth = await _get_auth(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            root = os.path.realpath(_user_workspace_dir(str(auth.get("uid", "anon"))))
            target = os.path.realpath(os.path.join(root, str(path or "")))
            if target == root or not target.startswith(root + os.sep):
                return JSONResponse({"error": "路径越界"}, status_code=400)
            if not os.path.isfile(target):
                return JSONResponse({"error": "文件不存在"}, status_code=404)
            try:
                os.remove(target)
            except OSError as e:
                return JSONResponse({"error": f"删除失败: {e}"}, status_code=500)
            # 顺带清理空目录(不越出 root)
            parent = os.path.dirname(target)
            while parent != root and parent.startswith(root + os.sep):
                try:
                    os.rmdir(parent)
                except OSError:
                    break
                parent = os.path.dirname(parent)
            return {"ok": True, "relPath": str(path)}

        @self._app.post("/api/workspace/upload")
        async def workspace_upload(request: Request):
            """上传对话附件, 返回 file 工具可直接读取的相对路径(uploads/xxx)"""
            if not self.agent:
                return JSONResponse({"error": "Agent not initialized"}, status_code=503)
            try:
                auth = await _get_auth(request)
            except Exception:
                return JSONResponse({"error": "Unauthorized"}, status_code=401)
            cl = request.headers.get("content-length", "")
            if cl.isdigit() and int(cl) > max_upload_bytes + 16 * 1024:
                return JSONResponse({"error": "文件超过 20MB 上限"}, status_code=413)
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                return JSONResponse({"error": "缺少 file 字段"}, status_code=400)
            raw_name = os.path.basename(str(getattr(upload, "filename", "") or "file.bin").replace("\\", "/"))
            name = raw_name.replace("..", "").strip() or "file.bin"
            ext = os.path.splitext(name)[1].lower()
            if ext not in allowed_upload_exts:
                return JSONResponse({"error": f"不支持的文件类型: {ext or '(无扩展名)'}"}, status_code=400)
            data = await upload.read()
            if len(data) > max_upload_bytes:
                return JSONResponse({"error": "文件超过 20MB 上限"}, status_code=400)
            dest_dir = os.path.join(_user_workspace_dir(str(auth.get("uid", "anon"))), "uploads")
            os.makedirs(dest_dir, exist_ok=True)
            target_name = f"{int(time.time() * 1000)}-{name}"
            with open(os.path.join(dest_dir, target_name), "wb") as f:
                f.write(data)
            return {"name": name, "relPath": f"uploads/{target_name}", "size": len(data)}

        # ===== 日志流（SSE） =====
        @self._app.get("/api/logs/stream")
        async def log_stream(request: Request):
            """实时推送 agent 日志给前端 Logs 标签页（需 admin.logs 权限）。"""
            allowed = os.environ.get("WEBUI_DISABLE_AUTH") == "1"
            if not allowed:
                h = request.headers.get("Authorization", "")
                cred = h[7:] if h.startswith("Bearer ") else (request.query_params.get("token") or "")
                try:
                    payload = decode_jwt(cred)
                    perms, _, _ = _resolve_role_perm(payload.get("role", ""), payload.get("uid"))
                    allowed = payload.get("role") == "admin" or "*" in perms or "admin.logs" in perms
                except Exception:
                    allowed = False
            if not allowed:
                raise HTTPException(403, "权限不足")
            q = self._log_handler.subscribe()

            async def gen():
                try:
                    while True:
                        try:
                            line = await asyncio.wait_for(q.get(), timeout=5)
                            yield _sse({"line": line})
                        except asyncio.TimeoutError:
                            yield _sse({"type": "heartbeat"})
                finally:
                    self._log_handler.unsubscribe(q)

            return StreamingResponse(
                gen(), media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
            )

        # ===== Wave D: 健康检查 / 指标（供 LB 与监控抓取，不鉴权、内网使用）=====

        @self._app.get("/api/admin/mcp")
        async def admin_mcp(request: Request):
            """MCP 运行状态(需 admin.monitor 权限): 每 server 状态/失败清单/超时并发配置。"""
            await _require_perm(request, "admin.monitor")
            from mcps import MCPManager
            return MCPManager.status_all()

        @self._app.get("/api/admin/mcp/calls")
        async def admin_mcp_calls(limit: int = Query(100), server: str = Query(""),
                                  tool: str = Query(""), request: Request = None):
            """MCP 调用审计(需 admin.monitor 权限): 倒序返回调用记录, limit 夹紧 ≤1000。

            数据范围: admin/all 全站; department 范围仅返回本部门成员的记录
            (mcp_calls.user_id 为 {channel}:{uid} 归属 tag, 经 _filter_tags_by_dept
            与 sessions/usage 端点同口径解析过滤; 无归属的系统调用不返回)。
            """
            actor = await _require_perm(request, "admin.monitor")
            from storage.storage import get_storage
            storage = get_storage()
            if storage is None:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            calls = storage.query_mcp_calls(
                limit=limit, server=server or None, tool=tool or None)
            calls = _filter_tags_by_dept(actor, calls, "user_id")
            return {"calls": calls, "count": len(calls)}

        @self._app.get("/api/admin/obo/calls")
        async def admin_obo_calls(limit: int = Query(100), target: str = Query(""),
                                  user_id: str = Query(""), request: Request = None):
            """OBO 全链路审计(需 admin.monitor): Agent→RAG 等下游代调, limit ≤1000。

            数据范围与 mcp/calls 同口径: department 范围按 user_id tag 过滤。
            """
            actor = await _require_perm(request, "admin.monitor")
            from storage.storage import get_storage
            storage = get_storage()
            if storage is None:
                return JSONResponse({"error": "storage unavailable"}, status_code=503)
            calls = storage.query_obo_calls(
                limit=limit, target=target or None, user_id=user_id or None)
            calls = _filter_tags_by_dept(actor, calls, "user_id")
            return {"calls": calls, "count": len(calls)}

        @self._app.get("/healthz")
        async def healthz():
            db_ok = False
            try:
                from storage.storage import get_storage
                storage = get_storage()
                if storage is not None:
                    with storage.get_connection() as conn:
                        db_ok = conn.execute("SELECT 1").fetchone() is not None
            except Exception:
                db_ok = False
            pool = self._pool.stats() if (self._pool is not None and self._pool.enabled) else None
            mcp: dict[str, Any] = {"summary": {"connected": 0, "failed": 0, "total": 0}, "failed": []}
            try:
                from mcps import MCPManager
                mcp_status = MCPManager.status_all()
                mcp = {
                    "summary": mcp_status["summary"],
                    "failed": [s["name"] for s in mcp_status["servers"] if s["enabled"] and not s["connected"]],
                }
                # 平台 MCP 轨(市场能力): 汇总块, 与本地 server 分开; 未启用时省略
                platform_status = mcp_status.get("platform")
                if platform_status:
                    mcp["platform"] = {
                        "summary": platform_status["summary"],
                        "failed": [s["name"] for s in platform_status.get("servers", [])
                                   if s.get("enabled", True) and not s["connected"]],
                    }
            except Exception:
                pass
            return {
                "status": "ok" if db_ok else "degraded",
                "now": datetime.now().isoformat(),
                "uptime_s": int((datetime.now() - datetime.fromisoformat(self._started_at)).total_seconds())
                if self._started_at else 0,
                "db": db_ok,
                "pool": pool,
                "mcp": mcp,
            }

        @self._app.get("/metrics")
        async def metrics():
            from storage.storage import get_storage
            storage = get_storage()
            live = self.live_sessions_snapshot()
            running = sum(1 for s in live if s["is_streaming"])
            pool = self._pool.stats() if (self._pool is not None and self._pool.enabled) else {}
            usage = storage.usage_totals(days=1) if storage else {}
            lines = [
                "# HELP agent_up 1 if agent responding",
                "# TYPE agent_up gauge",
                "agent_up 1",
                "# HELP agent_active_sessions 活跃 web 会话数",
                "# TYPE agent_active_sessions gauge",
                f"agent_active_sessions {len(live)}",
                "# HELP agent_running_streams 运行中流式会话",
                "# TYPE agent_running_streams gauge",
                f"agent_running_streams {running}",
                "# HELP agent_online_users 最近在线用户数",
                "# TYPE agent_online_users gauge",
                "agent_online_users 0",
                "# HELP agent_pool_active worker 池活跃 worker 数",
                "# TYPE agent_pool_active gauge",
                f"agent_pool_active {pool.get('active', 0)}",
                "# HELP agent_pool_busy worker 池忙碌 worker 数",
                "# TYPE agent_pool_busy gauge",
                f"agent_pool_busy {pool.get('busy', 0)}",
                "# HELP agent_usage_today_calls 今日 LLM 调用",
                "# TYPE agent_usage_today_calls gauge",
                f"agent_usage_today_calls {usage.get('calls', 0)}",
                "# HELP agent_usage_today_tokens 今日 tokens",
                "# TYPE agent_usage_today_tokens gauge",
                f"agent_usage_today_tokens {usage.get('total_tokens', 0)}",
                "# HELP agent_usage_today_cost_cny 今日成本",
                "# TYPE agent_usage_today_cost_cny gauge",
                f"agent_usage_today_cost_cny {usage.get('cost', 0)}",
                "# HELP agent_uptime_seconds 运行秒数",
                "# TYPE agent_uptime_seconds gauge",
                f"agent_uptime_seconds {int((datetime.now() - datetime.fromisoformat(self._started_at)).total_seconds())}",
            ]
            return Response(content="\n".join(lines) + "\n",
                            media_type="text/plain; version=0.0.4")

        # ===== Vue3 SPA(static_vue,由 frontend/ 构建产出)优先;旧版单页回退 =====
        vue_dir = os.path.join(os.path.dirname(STATIC_DIR), "static_vue")
        vue_index = os.path.join(vue_dir, "index.html")

        if os.path.isfile(vue_index):
            self._app.mount("/assets", StaticFiles(directory=os.path.join(vue_dir, "assets")), name="vue-assets")

            @self._app.get("/favicon.svg", include_in_schema=False)
            async def favicon_svg():
                path = os.path.join(vue_dir, "favicon.svg")
                if os.path.isfile(path):
                    return FileResponse(path)
                raise HTTPException(404, "not found")

            # SSO 公网 facade: /sso/* -> 私网 SSO(浏览器停留在公网 ai.rosiwit.com,
            # 避免 Chrome LNA 把 auth.xzrobot.com 判定为私网目标而拦截)
            @self._app.api_route(
                "/sso/{path:path}", methods=["GET", "POST"], include_in_schema=False)
            async def sso_public_facade(path: str, request: Request):
                if not sso_proxy.allowed_path(path):
                    raise HTTPException(404, "Not Found")
                upstream_base = os.environ.get(
                    "SSO_PROXY_UPSTREAM", "http://192.168.31.45:8091")
                url = sso_proxy.upstream_url(
                    upstream_base, path, request.url.query or "")
                headers = {
                    name: request.headers[name]
                    for name in ("cookie", "content-type", "accept", "user-agent", "origin", "referer")
                    if name in request.headers
                }
                headers["host"] = "ai.rosiwit.com"
                body = await request.body()
                async with httpx.AsyncClient(follow_redirects=False, timeout=20) as client:
                    upstream = await client.request(
                        request.method, url, headers=headers, content=body)
                response_headers: dict[str, str] = {}
                for name in ("content-type", "cache-control", "www-authenticate"):
                    value = upstream.headers.get(name)
                    if value:
                        response_headers[name] = value
                location = upstream.headers.get("location")
                if location:
                    response_headers["location"] = sso_proxy.rewrite_location(location)
                content = upstream.content
                if "text/html" in (upstream.headers.get("content-type") or ""):
                    content = sso_proxy.rewrite_html(
                        content.decode("utf-8", "replace")).encode("utf-8")
                response = Response(
                    content=content, status_code=upstream.status_code,
                    headers=response_headers, media_type=None)
                for cookie in upstream.headers.get_list("set-cookie"):
                    response.raw_headers.append(
                        (b"set-cookie", cookie.encode("latin-1", "replace")))
                return response

            # SPA 首页 + 前端路由回退(除 /api、/webhook、/static、/assets 外全部回 index)
            @self._app.get("/{full_path:path}", include_in_schema=False)
            async def spa(full_path: str):
                if full_path.startswith(("api/", "webhook", "static/", "assets/", "docs")):
                    raise HTTPException(404, "Not Found")
                candidate = os.path.join(vue_dir, full_path)
                if full_path and os.path.isfile(candidate):
                    return FileResponse(candidate)
                return FileResponse(vue_index, headers={"Cache-Control": "no-cache"})
