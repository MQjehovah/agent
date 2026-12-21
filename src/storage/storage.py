import contextlib
import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from queue import Queue
from typing import Any, Optional

logger = logging.getLogger("agent.storage")

_storage_instance: Optional["Storage"] = None

# MCP 调用审计: 错误摘要最大长度 / 查询 limit 硬上限
MCP_CALL_ERROR_MAX_LEN = 300
MCP_CALL_QUERY_MAX_LIMIT = 1000
OBO_CALL_ERROR_MAX_LEN = 300
OBO_CALL_QUERY_MAX_LIMIT = 1000
OBO_CALL_QUERY_PREVIEW_MAX = 200


def get_storage() -> Optional["Storage"]:
    return _storage_instance


def init_storage(workspace: str, config_dir: str = "") -> "Storage":
    global _storage_instance
    _storage_instance = Storage(workspace, config_dir=config_dir)
    return _storage_instance


def channel_of_conversation(conversation_id: str, user_id: str = "") -> str:
    """从会话标识推断渠道名称（用于前端徽标）。

    带命名空间的对话根形如 ``{channel}:{uid}:{rand}``（web:7:abc / dingtalk:7:abc），
    渠道即第一段；老数据无 ':' 前缀时回退到 user_id 的渠道前缀，仍无则归为 other。
    钉钉群共享根使用复合前缀 ``dingtalk_group:{cid_safe}:{hash}:{rand}``，仍归属
    dingtalk 渠道（前端徽标/归属合并不受影响）。
    """
    cid = str(conversation_id or "")
    if cid.startswith("dingtalk_group:"):
        return "dingtalk"
    if ":" in cid:
        return cid.split(":", 1)[0]
    tag = str(user_id or "")
    if ":" in tag:
        return tag.split(":", 1)[0]
    return "other"


def conversation_kind(conversation_id: str, user_id: str = "") -> str:
    """会话「渠道细类」(供前端区分): web / dingtalk / dingtalk_group / other。

    与 channel_of_conversation 的区别: 钉钉群共享根细分为 ``dingtalk_group``,
    供前端区分「钉钉私聊」与「钉钉群」; ``channel`` 字段保持历史语义(群仍归 dingtalk)。
    """
    cid = str(conversation_id or "")
    if cid.startswith("dingtalk_group:"):
        return "dingtalk_group"
    if cid.startswith("dingtalk:"):
        return "dingtalk"
    if cid.startswith("web:"):
        return "web"
    return channel_of_conversation(conversation_id, user_id)


def _session_channel(session_id: str) -> str:
    """落库用会话默认渠道：取 session 前缀；钉钉群共享根归一为 dingtalk。"""
    sid = str(session_id or "")
    if sid.startswith("dingtalk_group:"):
        return "dingtalk"
    return sid.split(":", 1)[0] if ":" in sid else ""


def _encode_content(content) -> str:
    """消息 content 落库编码：多模态列表/dict → JSON 字符串；文本原样。

    多模态用户消息的 content 为 [{type:text}, {type:image_url}]，sqlite 只能存 TEXT，
    故在此统一序列化；读取侧 _decode_content 还原。
    """
    if isinstance(content, (list, dict)):
        return json.dumps(content, ensure_ascii=False)
    return content or ""


def _decode_content(content):
    """读取侧还原：以 '[' 开头且能解析为 list 的 JSON 视为多模态 content。"""
    if isinstance(content, str) and content[:1] == "[":
        try:
            val = json.loads(content)
            if isinstance(val, list):
                return val
        except (ValueError, TypeError):
            return content
    return content


class Storage:
    """SQLite 存储管理器，使用连接池和批量写入"""

    def __init__(self, workspace: str, pool_size: int = 5, config_dir: str = ""):
        self.workspace = workspace
        self.config_dir = config_dir
        self.db_path = self._resolve_db_path(workspace, config_dir)
        self.pool_size = pool_size
        self._connection_pool: list[sqlite3.Connection] = []
        self._pool_lock = threading.Lock()
        self._write_lock = threading.RLock()
        self._write_queue: Queue = Queue()
        self._write_thread: threading.Thread | None = None
        self._running = True
        self._init_db()
        self._rename_legacy_memory_files()
        self._init_pool()
        self._start_write_thread()
        if config_dir:
            self._migrate_legacy_dbs(config_dir)

    @staticmethod
    def _resolve_db_path(workspace: str, config_dir: str = "") -> Path:
        if config_dir:
            db_path = Path(config_dir) / "data.db"
            try:
                db_path.parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(str(db_path)) as conn:
                    conn.execute("CREATE TABLE IF NOT EXISTS _probe (id INTEGER)")
                    conn.execute("DROP TABLE IF EXISTS _probe")
                    conn.commit()
                return db_path
            except sqlite3.OperationalError:
                pass
            fallback = Path("/tmp/agent_storage") / Path(config_dir).name / "data.db"
            fallback.parent.mkdir(parents=True, exist_ok=True)
            logger.warning(f"SQLite 在 {db_path} 不可用，回退到 {fallback}")
            return fallback

        """选择合适的数据库路径：优先 workspace 本地，WSL 跨分区时回退到 /tmp"""
        db_path = Path(workspace) / "data.db"
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS _probe (id INTEGER)")
                conn.execute("DROP TABLE IF EXISTS _probe")
                conn.commit()
            return db_path
        except sqlite3.OperationalError:
            pass
        # WSL /mnt 路径不可用，回退到 /tmp
        fallback = Path("/tmp/agent_storage") / Path(workspace).name / "data.db"
        fallback.parent.mkdir(parents=True, exist_ok=True)
        logger.warning(f"SQLite 在 {db_path} 不可用，回退到 {fallback}")
        return fallback

    def _init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        with sqlite3.connect(self.db_path) as conn:
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT,
                    agent_id TEXT,
                    role TEXT,
                    content TEXT,
                    tool_calls TEXT,
                    tool_call_id TEXT,
                    name TEXT,
                    reasoning_content TEXT,
                    user_id TEXT DEFAULT '',
                    channel TEXT DEFAULT '',
                    conversation_id TEXT DEFAULT '',
                    round_id TEXT DEFAULT '',
                    created_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);
                CREATE INDEX IF NOT EXISTS idx_messages_agent ON messages(agent_id);
                CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at);

                CREATE TABLE IF NOT EXISTS dingtalk_private_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_tag TEXT NOT NULL DEFAULT '',
                    source_conversation TEXT NOT NULL DEFAULT '',
                    round_id TEXT NOT NULL DEFAULT '',
                    agent_id TEXT DEFAULT '',
                    session_id TEXT DEFAULT '',
                    role TEXT,
                    content TEXT,
                    tool_calls TEXT,
                    tool_call_id TEXT,
                    name TEXT,
                    reasoning_content TEXT,
                    user_id TEXT DEFAULT '',
                    created_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_dtalk_priv_owner ON dingtalk_private_messages(owner_tag, source_conversation, round_id);

                CREATE TABLE IF NOT EXISTS eventbus_events (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    source TEXT DEFAULT '',
                    payload TEXT DEFAULT '{}',
                    priority INTEGER DEFAULT 3,
                    created_at REAL,
                    consumed INTEGER DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_eventbus_consumed ON eventbus_events(consumed, priority);

                CREATE TABLE IF NOT EXISTS autonomous_goals (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    source TEXT DEFAULT 'user',
                    status TEXT DEFAULT 'pending',
                    priority INTEGER DEFAULT 3,
                    plan_json TEXT,
                    retry_count INTEGER DEFAULT 0,
                    max_retries INTEGER DEFAULT 3,
                    created_at TEXT,
                    updated_at TEXT,
                    completed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_goals_status ON autonomous_goals(status);
                CREATE INDEX IF NOT EXISTS idx_goals_priority ON autonomous_goals(priority DESC);

                CREATE TABLE IF NOT EXISTS kanban_tasks (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    priority INTEGER DEFAULT 3,
                    column TEXT DEFAULT 'backlog',
                    assignee TEXT,
                    source TEXT DEFAULT 'user',
                    tags TEXT DEFAULT '[]',
                    parent_id TEXT,
                    interval INTEGER,
                    last_run REAL,
                    result TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_kanban_column ON kanban_tasks(column, priority, created_at);

                CREATE TABLE IF NOT EXISTS scheduled_tasks (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    cron TEXT NOT NULL,
                    task TEXT NOT NULL,
                    user_id TEXT DEFAULT '',
                    user_name TEXT DEFAULT '',
                    session_id TEXT DEFAULT '',
                    enabled INTEGER DEFAULT 1,
                    last_run_at TEXT,
                    last_result TEXT,
                    last_error TEXT,
                    run_count INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_scheduled_user ON scheduled_tasks(user_id, enabled);

                CREATE TABLE IF NOT EXISTS rbac_roles (
                    name TEXT PRIMARY KEY,
                    description TEXT DEFAULT '',
                    allowed_tools TEXT DEFAULT '[]',
                    allowed_agents TEXT DEFAULT '[]',
                    permissions TEXT DEFAULT '[]',
                    data_scope TEXT DEFAULT 'self',
                    created_at TEXT
                );

                CREATE TABLE IF NOT EXISTS rbac_departments (
                    name TEXT PRIMARY KEY,
                    description TEXT DEFAULT '',
                    manager_id INTEGER,
                    created_at TEXT,
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS rbac_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    work_id TEXT DEFAULT '',
                    department TEXT DEFAULT '',
                    role TEXT NOT NULL DEFAULT 'default',
                    status TEXT DEFAULT 'active',
                    created_at TEXT,
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS rbac_user_identities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    platform TEXT NOT NULL,
                    platform_uid TEXT NOT NULL,
                    created_at TEXT,
                    FOREIGN KEY (user_id) REFERENCES rbac_users(id),
                    UNIQUE(platform, platform_uid)
                );

                CREATE INDEX IF NOT EXISTS idx_rbac_identities ON rbac_user_identities(platform, platform_uid);

                CREATE TABLE IF NOT EXISTS memories (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope       TEXT NOT NULL,
                    owner_id    TEXT NOT NULL DEFAULT '',
                    agent_id    TEXT DEFAULT '',
                    category    TEXT NOT NULL,
                    content     TEXT NOT NULL,
                    source      TEXT DEFAULT '',
                    importance  INTEGER DEFAULT 3,
                    created_at  TEXT,
                    updated_at  TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_memories_scope_owner ON memories(scope, owner_id);
                CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(category);

                CREATE TABLE IF NOT EXISTS memory_proposals (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    content       TEXT NOT NULL,
                    source_users  TEXT DEFAULT '[]',
                    reason        TEXT DEFAULT '',
                    status        TEXT DEFAULT 'pending',
                    created_at    TEXT,
                    reviewed_at   TEXT,
                    reviewer      TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_proposals_status ON memory_proposals(status);

                CREATE TABLE IF NOT EXISTS web_tokens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token TEXT NOT NULL UNIQUE,
                    user_id INTEGER NOT NULL,
                    description TEXT DEFAULT '',
                    created_at TEXT,
                    last_used_at TEXT,
                    FOREIGN KEY (user_id) REFERENCES rbac_users(id)
                );
                CREATE INDEX IF NOT EXISTS idx_web_tokens_token ON web_tokens(token);

                -- 用户级「云端托管安装」(P3): 市场授权管加入/移出, 各端本地各记安装/启停
                CREATE TABLE IF NOT EXISTS capability_installations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    capability_id TEXT NOT NULL,
                    capability_name TEXT NOT NULL DEFAULT '',
                    kind TEXT DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    installed_at TEXT,
                    updated_at TEXT,
                    UNIQUE(user_id, capability_id)
                );
                CREATE INDEX IF NOT EXISTS idx_cap_install_user_enabled
                    ON capability_installations(user_id, enabled);

                -- 用户 SSO token 托管(web OBO 代换): id_token(约10分钟)+refresh_token, 按需刷新/交换
                -- client_id 记录 token 来源客户端(web=agent / 桌面=dashboard-gateway), 刷新/交换按它执行
                CREATE TABLE IF NOT EXISTS sso_tokens (
                    user_id INTEGER PRIMARY KEY,
                    id_token TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT '',
                    id_expires_at REAL NOT NULL DEFAULT 0,
                    client_id TEXT NOT NULL DEFAULT 'agent',
                    updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS usage_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL DEFAULT 'system',
                    session_id TEXT DEFAULT '',
                    agent_id TEXT DEFAULT '',
                    model TEXT NOT NULL,
                    prompt_tokens INTEGER DEFAULT 0,
                    completion_tokens INTEGER DEFAULT 0,
                    cost REAL DEFAULT 0,
                    is_stream INTEGER DEFAULT 0,
                    duration_ms REAL DEFAULT 0,
                    cache_hit_tokens INTEGER DEFAULT 0,
                    cache_miss_tokens INTEGER DEFAULT 0,
                    created_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_usage_user ON usage_records(user_id);
                CREATE INDEX IF NOT EXISTS idx_usage_created ON usage_records(created_at);
                CREATE INDEX IF NOT EXISTS idx_usage_session ON usage_records(session_id);
                CREATE INDEX IF NOT EXISTS idx_usage_model ON usage_records(model);

                CREATE TABLE IF NOT EXISTS session_meta (
                    session_id TEXT PRIMARY KEY,
                    last_summary TEXT DEFAULT '',
                    summary_at TEXT,
                    context_stats TEXT DEFAULT '',
                    updated_at TEXT,
                    title TEXT DEFAULT '',
                    pinned INTEGER DEFAULT 0,
                    active_tools TEXT DEFAULT '[]'
                );

                -- 逻辑删除的对话: 只登记标记, 消息数据保留(会话数据对审计/分析有价值)
                CREATE TABLE IF NOT EXISTS deleted_conversations (
                    conversation_id TEXT PRIMARY KEY,
                    deleted_at TEXT,
                    deleted_by TEXT DEFAULT '',
                    reason TEXT DEFAULT '',
                    message_count INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS dingtalk_scopes (
                    scope_kind TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    root_session_id TEXT NOT NULL,
                    updated_at TEXT,
                    PRIMARY KEY (scope_kind, scope_key)
                );

                -- MCP 工具调用审计(成功/失败都落库, admin 可查)
                CREATE TABLE IF NOT EXISTS mcp_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    server TEXT DEFAULT '',
                    tool TEXT DEFAULT '',
                    exposed TEXT DEFAULT '',
                    ok INTEGER DEFAULT 1,
                    duration_ms INTEGER DEFAULT 0,
                    result_chars INTEGER DEFAULT 0,
                    error TEXT DEFAULT '',
                    conversation_id TEXT DEFAULT '',
                    user_id TEXT DEFAULT '',
                    channel TEXT DEFAULT '',
                    agent_name TEXT DEFAULT '',
                    actor_id TEXT DEFAULT '',
                    subject_id TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_mcp_calls_ts ON mcp_calls(ts);
                CREATE INDEX IF NOT EXISTS idx_mcp_calls_server ON mcp_calls(server);
                CREATE INDEX IF NOT EXISTS idx_mcp_calls_tool ON mcp_calls(tool);

                -- OBO 全链路审计(Agent→RAG 等下游代调; 不存 token)
                CREATE TABLE IF NOT EXISTS obo_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    source TEXT DEFAULT 'agent',
                    target TEXT DEFAULT '',
                    method TEXT DEFAULT 'POST',
                    audience TEXT DEFAULT '',
                    auth_kind TEXT DEFAULT '',
                    token_source TEXT DEFAULT '',
                    ok INTEGER DEFAULT 0,
                    status_code INTEGER DEFAULT 0,
                    duration_ms INTEGER DEFAULT 0,
                    hit_count INTEGER DEFAULT 0,
                    force_retry INTEGER DEFAULT 0,
                    query_preview TEXT DEFAULT '',
                    error TEXT DEFAULT '',
                    conversation_id TEXT DEFAULT '',
                    user_id TEXT DEFAULT '',
                    channel TEXT DEFAULT '',
                    actor_id TEXT DEFAULT '',
                    subject_id TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_obo_calls_ts ON obo_calls(ts);
                CREATE INDEX IF NOT EXISTS idx_obo_calls_target ON obo_calls(target);
                CREATE INDEX IF NOT EXISTS idx_obo_calls_user ON obo_calls(user_id);
            """)
            # migration: add columns 若缺失则补上（新库已在 CREATE TABLE 定义）
            def _add_col(table: str, col_def: str):
                with suppress(sqlite3.OperationalError):
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")

            # 老库升级: rbac_roles 新列须在建种子之前补齐(种子 INSERT 引用了这些列)
            _add_col("rbac_roles", "permissions TEXT DEFAULT '[]'")
            _add_col("rbac_roles", "data_scope TEXT DEFAULT 'self'")
            # 老库升级: rbac_users 增加 email(SSO 识别/建号用)
            _add_col("rbac_users", "email TEXT")
            # 老库升级: mcp_calls 增加代授权审计列(actor=执行者服务身份, subject=真实提问者)
            _add_col("mcp_calls", "actor_id TEXT DEFAULT ''")
            _add_col("mcp_calls", "subject_id TEXT DEFAULT ''")

            conn.execute("""
                INSERT OR IGNORE INTO rbac_roles (name, description, allowed_tools, allowed_agents, permissions, data_scope, created_at)
                VALUES ('default', '默认角色-只能对话', '[]', '[]', '[]', 'self', datetime('now'))
            """)
            conn.execute("""
                INSERT OR IGNORE INTO rbac_roles (name, description, allowed_tools, allowed_agents, permissions, data_scope, created_at)
                VALUES ('admin', '管理员-全部权限', '["*"]', '["*"]', '["*"]', 'all', datetime('now'))
            """)
            # 零号员工代授权执行者角色(actor): 能力超集, 有效权限由 subject 求交收敛;
            # 不授予 Web 管理权限(permissions=[]), data_scope=self(数据过滤以 subject 为准)。
            # 见 docs/零号员工与个人Agent演进方案.md
            conn.execute("""
                INSERT OR IGNORE INTO rbac_roles (name, description, allowed_tools, allowed_agents, permissions, data_scope, created_at)
                VALUES ('supreme', '零号员工-代授权执行者(能力超集, 权限由 subject 求交)', '["*"]', '["*"]', '[]', 'self', datetime('now'))
            """)
            # 服务身份(X-Service-Token)角色: 统一用 RBAC 表达, 不再硬编码 admin 旁路。
            # 最小权限: 仅 admin.users(供网关/工作台开号与改密); 可在角色管理中按需调整。
            conn.execute("""
                INSERT OR IGNORE INTO rbac_roles (name, description, allowed_tools, allowed_agents, permissions, data_scope, created_at)
                VALUES ('service', '服务身份-可信服务间调用(X-Service-Token)', '[]', '[]', '["admin.users"]', 'all', datetime('now'))
            """)
            # 老库升级: 未定制过的 service 角色(仍为上一版默认 ['*'])收窄为最小权限;
            # 已被管理员修改过(非 ['*'])则保留其定制, 不覆盖。
            with suppress(sqlite3.OperationalError):
                conn.execute(
                    "UPDATE rbac_roles SET permissions = '[\"admin.users\"]' "
                    "WHERE name = 'service' AND permissions = '[\"*\"]'"
                )
            conn.commit()

            _add_col("messages", "reasoning_content TEXT")
            _add_col("messages", "user_id TEXT DEFAULT ''")
            _add_col("messages", "channel TEXT DEFAULT ''")
            _add_col("messages", "conversation_id TEXT DEFAULT ''")
            _add_col("messages", "round_id TEXT DEFAULT ''")
            # 老库升级: session_meta 增加会话自定义标题与置顶标记
            _add_col("session_meta", "title TEXT DEFAULT ''")
            _add_col("session_meta", "pinned INTEGER DEFAULT 0")
            # 老库升级: 渐进披露(工具搜索)的会话激活集(JSON 数组)
            _add_col("session_meta", "active_tools TEXT DEFAULT '[]'")
            _add_col("rbac_users", "password_hash TEXT DEFAULT ''")
            # 历史列(已废弃): 仅老库迁移回填 work_id/name 时读取, 新代码不再读写
            _add_col("rbac_users", "display_name TEXT DEFAULT ''")
            # 姓名/工号分离: name=姓名, work_id=工号/登录账号(独立列, 市场代授权用它)
            _add_col("rbac_users", "work_id TEXT DEFAULT ''")
            # 用户字段扩展: phone(手机号, SSO claims.mobile 回写), dingtalk_id(钉钉 userId 冗余映射)
            _add_col("rbac_users", "phone TEXT DEFAULT ''")
            _add_col("rbac_users", "dingtalk_id TEXT DEFAULT ''")
            # 老库升级: sso_tokens 增加 client_id(token 来源客户端; 老行缺省 agent)
            _add_col("sso_tokens", "client_id TEXT DEFAULT 'agent'")
            with suppress(sqlite3.OperationalError):
                # 一次性回填(幂等, 仅 dingtalk_id 为空的行): 从 identities 取钉钉 platform_uid
                conn.execute("""
                    UPDATE rbac_users SET dingtalk_id = (
                        SELECT i.platform_uid FROM rbac_user_identities i
                        WHERE i.user_id = rbac_users.id AND i.platform='dingtalk' LIMIT 1
                    ) WHERE (dingtalk_id IS NULL OR dingtalk_id = '')
                      AND EXISTS (SELECT 1 FROM rbac_user_identities i
                                  WHERE i.user_id = rbac_users.id AND i.platform='dingtalk')
                """)
                conn.commit()
            with suppress(sqlite3.OperationalError):
                # 一次性回填(幂等, 仅 work_id 为空的行):
                #   name=工号 + display_name=姓名 → work_id=工号, name=姓名;
                #   name 已是姓名(中文/含空白) → work_id 保持空;
                #   name 为纯 ASCII 账号(无空白, 如 admin/工号) → work_id=name。
                for _r in conn.execute(
                    "SELECT id, name, display_name FROM rbac_users "
                    "WHERE work_id IS NULL OR work_id = ''"
                ).fetchall():
                    _rid, _nm_raw, _disp_raw = _r[0], _r[1], _r[2]
                    _nm = str(_nm_raw or "").strip()
                    _disp = str(_disp_raw or "").strip()
                    if _disp and _disp != _nm:
                        _wid, _new_name = _nm, _disp
                    elif _nm and (not _disp) and _nm.isascii() and not any(c.isspace() for c in _nm):
                        _wid, _new_name = _nm, _nm
                    else:
                        _wid, _new_name = "", _nm
                    if _wid or _new_name != _nm:
                        conn.execute("UPDATE rbac_users SET work_id=?, name=? WHERE id=?",
                                     (_wid, _new_name, _rid))
                conn.execute("CREATE INDEX IF NOT EXISTS idx_rbac_users_work_id ON rbac_users(work_id)")
                conn.commit()
            # 老库升级: 内置角色的 Web 权限/数据范围回填(仅当仍为默认空值时, 幂等)
            with suppress(sqlite3.OperationalError):
                conn.execute(
                    "UPDATE rbac_roles SET permissions = '[\"*\"]', data_scope = 'all' "
                    "WHERE name = 'admin' AND (permissions IS NULL OR permissions IN ('', '[]'))"
                )
                conn.execute(
                    "UPDATE rbac_roles SET permissions = '[]', data_scope = 'self' "
                    "WHERE name = 'default' AND permissions IS NULL"
                )
                conn.commit()
            for _col in ("duration_ms REAL DEFAULT 0",
                         "cache_hit_tokens INTEGER DEFAULT 0",
                         "cache_miss_tokens INTEGER DEFAULT 0"):
                _add_col("usage_records", _col)
            with suppress(sqlite3.OperationalError):
                conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_user ON messages(user_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id)")
            # 回填历史消息的 channel / user_id（web 命名空间前缀形如 web:{uid}:{rand}）
            with suppress(sqlite3.OperationalError):
                conn.execute("""
                    UPDATE messages SET channel = substr(session_id, 1, instr(session_id, ':') - 1)
                    WHERE channel = '' AND instr(session_id, ':') > 0
                """)
                # 老迁移从第 6 位取 uid 会截掉首字符(web:12:... 回填成 web:2);
                # 此处按会话第二段(web:{uid}:{rand})正确重算, 并兜底补齐空值(幂等自愈)。
                conn.execute("""
                    UPDATE messages SET user_id = 'web:' ||
                        substr(session_id, 5, instr(substr(session_id, 5), ':') - 1)
                    WHERE session_id LIKE 'web:%:%'
                      AND user_id <> 'web:' ||
                          substr(session_id, 5, instr(substr(session_id, 5), ':') - 1)
                """)
                # 老数据无对话归属：以自身 session 为对话根
                conn.execute("""
                    UPDATE messages SET conversation_id = session_id
                    WHERE conversation_id = '' AND session_id IS NOT NULL AND session_id != ''
                """)
                # 钉钉群共享根(dingtalk_group:...)的渠道列统一归一为 dingtalk(幂等自愈)
                with suppress(sqlite3.OperationalError):
                    conn.execute("UPDATE messages SET channel = 'dingtalk' WHERE channel = 'dingtalk_group'")
                conn.commit()

    def _new_connection(self) -> sqlite3.Connection:
        """创建一个设置了并发保护参数的 SQLite 连接

        - timeout / busy_timeout：写锁冲突时内部等待，而非立即抛 database is locked
        - WAL：读写并发，读不阻塞写
        - synchronous=NORMAL：WAL 下安全且更快
        """
        conn = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.OperationalError:
            pass
        return conn

    def _init_pool(self):
        """初始化连接池"""
        for _ in range(self.pool_size):
            self._connection_pool.append(self._new_connection())
        logger.debug(f"数据库连接池初始化完成，大小: {self.pool_size}")

    @contextmanager
    def _get_connection(self):
        """从连接池获取连接"""
        with self._pool_lock:
            # 连接池耗尽时创建临时连接
            conn = self._connection_pool.pop() if self._connection_pool else self._new_connection()

        try:
            yield conn
        finally:
            with self._pool_lock:
                if len(self._connection_pool) < self.pool_size:
                    self._connection_pool.append(conn)
                else:
                    # 连接池已满，关闭临时连接
                    conn.close()

    @contextmanager
    def get_connection(self):
        with self._get_connection() as conn:
            yield conn

    def _migrate_legacy_dbs(self, config_dir: str):
        config_path = Path(config_dir)
        migrations = [
            ("autonomous.db", ["eventbus_events", "autonomous_goals"]),
            ("kanban.db", ["kanban_tasks"]),
        ]
        for db_name, tables in migrations:
            legacy_path = config_path / db_name
            if not legacy_path.exists():
                continue
            try:
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute("ATTACH DATABASE ? AS legacy_db", (str(legacy_path),))
                    for table in tables:
                        try:
                            count = conn.execute(
                                f"SELECT count(*) FROM legacy_db.{table}"
                            ).fetchone()[0]
                            conn.execute(
                                f"INSERT OR IGNORE INTO {table} SELECT * FROM legacy_db.{table}"
                            )
                            logger.info(f"迁移 {db_name}.{table}: {count} 条记录")
                        except sqlite3.OperationalError as e:
                            logger.warning(f"迁移 {db_name}.{table} 跳过: {e}")
                    conn.execute("DETACH DATABASE legacy_db")
                    conn.commit()
                bak_path = legacy_path.rename(legacy_path.with_suffix(".db.bak"))
                logger.info(f"已将 {legacy_path} 重命名为 {bak_path}")
            except Exception as e:
                logger.error(f"迁移 {db_name} 失败: {e}")

    def _start_write_thread(self):
        """启动批量写入线程"""
        self._write_thread = threading.Thread(target=self._write_worker, daemon=True)
        self._write_thread.start()
        logger.debug("批量写入线程已启动")

    def _write_worker(self):
        """批量写入工作线程

        注意：原实现用单个 `except Exception` 同时吞掉 queue.Empty 和 flush 异常，
        且 flush 失败不记日志、不重试，导致静默丢消息。现已分离处理。
        """
        batch = []
        batch_size = 10
        flush_interval = 1.0  # 秒
        last_flush = time.time()

        while self._running:
            try:
                item = self._write_queue.get(timeout=0.1)
                # flush 屏障哨兵：先把当前批次落库再置位，保证该时刻之前入队的消息已可见
                if isinstance(item, dict) and item.get("__flush__"):
                    if batch:
                        self._safe_flush(batch)
                        batch = []
                        last_flush = time.time()
                    item["__flush__"].set()
                    continue
                batch.append(item)
            except Exception:
                # queue.Empty 超时：检查是否需要按时间刷新
                if batch and (time.time() - last_flush) >= flush_interval:
                    self._safe_flush(batch)
                    batch = []
                    last_flush = time.time()
                continue

            if len(batch) >= batch_size or (time.time() - last_flush) >= flush_interval:
                self._safe_flush(batch)
                batch = []
                last_flush = time.time()

        # 线程停止时，写入剩余消息
        if batch:
            self._safe_flush(batch)

    def _safe_flush(self, batch: list[dict]):
        """刷新写入批次；失败时记录日志并把消息重新入队等待重试，绝不静默丢弃"""
        try:
            self._flush_batch(batch)
        except Exception as e:
            logger.error(f"批量写入失败（{len(batch)} 条），已重新入队等待重试: {e}", exc_info=True)
            time.sleep(1.0)
            for item in batch:
                self._write_queue.put(item)

    def _flush_batch(self, batch: list[dict]):
        """执行批量写入"""
        if not batch:
            return

        with self._write_lock, self._get_connection() as conn:
            conn.executemany("""
                INSERT INTO messages (agent_id, session_id, role, content, tool_calls, tool_call_id, name, reasoning_content, user_id, channel, conversation_id, round_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [
                (
                    item['agent_id'],
                    item['session_id'],
                    item['role'],
                    _encode_content(item['content']),
                    json.dumps(item['tool_calls']) if item.get('tool_calls') else None,
                    item.get('tool_call_id', ''),
                    item.get('name', ''),
                    item.get('reasoning_content', ''),
                    item.get('user_id', ''),
                    item.get('channel', ''),
                    item.get('conversation_id') or item['session_id'],
                    item.get('round_id', ''),
                    item['created_at']
                )
                for item in batch
            ])
            conn.commit()

        logger.debug(f"批量写入 {len(batch)} 条消息")

    def save_message(self, agent_id: str, session_id: str, role: str, content: str,
                     tool_calls: list | None = None,
                     tool_call_id: str = "", name: str = "", reasoning_content: str = "",
                     user_id: str = "", channel: str = "", conversation_id: str = "",
                     round_id: str = ""):
        """保存消息到写入队列（异步写入）

        round_id: 群共享根上一整轮(一次 agent.run)的标记，供敏感轮落库改道定位。
        """
        self._write_queue.put({
            'agent_id': agent_id,
            'session_id': session_id,
            'role': role,
            'content': content or "",
            'tool_calls': tool_calls,
            'tool_call_id': tool_call_id,
            'name': name,
            'reasoning_content': reasoning_content or "",
            'user_id': user_id or "",
            'channel': channel or _session_channel(session_id),
            'conversation_id': conversation_id or session_id,
            'round_id': round_id or "",
            'created_at': datetime.now().isoformat()
        })

    def save_message_sync(self, agent_id: str, session_id: str, role: str, content: str,
                          tool_calls: list | None = None,
                          tool_call_id: str = "", name: str = "", reasoning_content: str = "",
                          user_id: str = "", channel: str = "", conversation_id: str = "",
                          round_id: str = ""):
        """同步保存消息（立即写入）"""
        with self._write_lock, self._get_connection() as conn:
            conn.execute("""
                INSERT INTO messages (agent_id, session_id, role, content, tool_calls, tool_call_id, name, reasoning_content, user_id, channel, conversation_id, round_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                agent_id, session_id, role, _encode_content(content),
                json.dumps(tool_calls) if tool_calls else None,
                tool_call_id, name, reasoning_content or "",
                user_id or "", channel or _session_channel(session_id),
                conversation_id or session_id, round_id or "",
                datetime.now().isoformat()
            ))
            conn.commit()

    def flush_messages(self, timeout: float = 10.0) -> bool:
        """阻塞直到写入队列已全部落库(屏障)。

        批量写入线程可能把消息暂存在队列/批次中，敏感轮「落库改道」前必须先 flush，
        保证本轮所有行都已提交，才能整体搬到触发人私有侧(不残留、不漏搬)。
        返回 True 表示屏障已通过。
        """
        if not self._write_thread or not self._write_thread.is_alive():
            return True
        ev = threading.Event()
        self._write_queue.put({"__flush__": ev})
        return ev.wait(timeout)

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT role, content, tool_calls, tool_call_id, name, reasoning_content
                FROM messages WHERE session_id = ? ORDER BY id
            """, (session_id,)).fetchall()

        messages = []
        for row in rows:
            msg = {"role": row["role"], "content": _decode_content(row["content"])}
            if row["tool_calls"]:
                msg["tool_calls"] = json.loads(row["tool_calls"])
            if row["tool_call_id"]:
                msg["tool_call_id"] = row["tool_call_id"]
            if row["name"]:
                msg["name"] = row["name"]
            if row["reasoning_content"]:
                msg["reasoning_content"] = row["reasoning_content"]
            messages.append(msg)
        return messages

    def get_messages_with_meta(self, session_id: str, limit: int = 0) -> list[dict[str, Any]]:
        """带审计元数据的消息明细（user_id / channel / created_at），供管理端审计浏览。"""
        sql = ("SELECT id, session_id, agent_id, role, content, tool_calls, tool_call_id, "
               "name, reasoning_content, user_id, channel, created_at "
               "FROM messages WHERE session_id = ? ORDER BY id")
        args: list[Any] = [session_id]
        if limit > 0:
            sql += " DESC LIMIT ?"
            args.append(limit)
            with self._get_connection() as conn:
                rows = conn.execute(sql, args).fetchall()
            rows = list(reversed(rows))
        else:
            with self._get_connection() as conn:
                rows = conn.execute(sql, args).fetchall()
        out = []
        for row in rows:
            m = dict(row)
            m["content"] = _decode_content(m.get("content"))
            if m.get("tool_calls"):
                try:
                    m["tool_calls"] = json.loads(m["tool_calls"])
                except (json.JSONDecodeError, TypeError):
                    m["tool_calls"] = []
            out.append(m)
        return out

    def get_message_owner(self, session_id: str) -> str:
        """返回该会话最近归属的 user_id（空串表示无归属，如 cli/system 或旧数据）。"""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT MAX(user_id) AS owner FROM messages WHERE session_id = ? AND user_id != ''",
                (session_id,)).fetchone()
        return (row["owner"] or "") if row else ""

    def list_user_sessions(self, user_id: str, limit: int = 50, channel: str = "") -> list[dict[str, Any]]:
        """某用户（归属 tag 如 "web:3"，或 channel 前缀）拥有的历史会话，按最后活跃倒序。"""
        sql = ("SELECT session_id, MAX(agent_id) AS agent_id, COUNT(*) AS msg_count, "
               "MAX(user_id) AS user_id, MIN(created_at) AS first_at, MAX(created_at) AS last_at "
               "FROM messages "
               "WHERE session_id IS NOT NULL AND session_id != '' AND session_id != 'temp'")
        args: list[Any] = []
        if channel:
            sql += " AND session_id LIKE ?"
            args.append(channel + ":%:%")
        elif user_id:
            sql += " AND (user_id = ? OR session_id LIKE ?)"
            args += [user_id, user_id + ":%"]
        sql += " GROUP BY session_id ORDER BY MAX(created_at) DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def list_conversations(self, limit: int = 50, user_id: str = "", channel: str = "") -> list[dict[str, Any]]:
        """对话优先视图：按 conversation_id 聚合“对话根”，排除子代理内部 thread。

        返回每个对话: {conversation_id, agent_id, user_id, msg_count(主对话条数),
        thread_count(内部子会话数), first_at, last_at}。user_id/channel 过滤用于普通用户自见。
        """
        sql = (
            "SELECT m.conversation_id AS conversation_id, MAX(m.agent_id) AS agent_id, "
            "MAX(m.user_id) AS user_id, COUNT(*) AS msg_count, "
            "(SELECT COUNT(DISTINCT x.session_id) FROM messages x "
            "  WHERE x.conversation_id = m.conversation_id "
            "    AND x.session_id != m.conversation_id) AS thread_count, "
            "MIN(m.created_at) AS first_at, MAX(m.created_at) AS last_at, "
            "MAX(COALESCE(sm.title, '')) AS title, MAX(COALESCE(sm.pinned, 0)) AS pinned "
                "FROM messages m "
                "LEFT JOIN session_meta sm ON sm.session_id = m.conversation_id "
                "WHERE m.conversation_id IS NOT NULL AND m.conversation_id != '' "
                "  AND m.session_id = m.conversation_id "
                "  AND NOT EXISTS (SELECT 1 FROM deleted_conversations d "
                "                  WHERE d.conversation_id = m.conversation_id)"
            )
        args: list[Any] = []
        if channel:
            sql += " AND m.session_id LIKE ?"
            args.append(channel + ":%")
        elif user_id:
            sql += " AND (m.user_id = ? OR m.session_id LIKE ?)"
            args += [user_id, user_id + ":%"]
        sql += " GROUP BY m.conversation_id ORDER BY MAX(m.created_at) DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["thread_count"] = item.get("thread_count") or 0
            item["channel"] = channel_of_conversation(
                item["conversation_id"], item.get("user_id") or "")
            item["channel_kind"] = conversation_kind(
                item["conversation_id"], item.get("user_id") or "")
            out.append(item)
        return out

    def list_conversations_for_agent_user(self, agent_user_id: int | str,
                                          limit: int = 50) -> list[dict[str, Any]]:
        """跨渠道「我的会话」：按 agent 用户 id 聚合其名下全部渠道的对话根。

        归属约定: messages.user_id 存渠道 tag ``{channel}:{agent_user.id}``
        （web 为 web:{uid}、钉钉改造后为 dingtalk:{uid}，uid 均指 rbac_users.id），
        对话根 session_id 形如 ``{channel}:{agent_user.id}:{rand}``。此方法按
        user_id 的渠道前缀 + 数字 uid 后缀匹配该用户在所有渠道的对话；并额外要求
        对话根 session_id 以 ``user_id + ':'`` 开头，从而把 Task1 改造前的旧格式
        钉钉会话（dingtalk:{staff_id}、无前缀等）排除在普通用户可见范围外。
        另兜底 ``session_id LIKE 'web:{uid}:%'`` 以兼容老迁移 user_id 缺省/截断的
        web 历史会话（老数据仍须可见）。

        钉钉群共享根（``dingtalk_group:...``）不以某个人 user_id 前缀命名，按
        参与者判定：凡根下 messages 出现过 ``user_id='dingtalk:{uid}'`` 的成员
        均可见该群根（只读）。此判定不把群根泄漏给非参与者，也不与单聊根混淆。

        返回每条: {conversation_id, agent_id, user_id, msg_count, thread_count,
        first_at, last_at, channel}，与 list_conversations 同构。
        """
        uid = str(agent_user_id)
        # 注意: 群参与者判定必须用非相关 ``IN (SELECT ...)``，让 SQLite 只物化一次候选
        # 群根集合。若写成 ``EXISTS (... gp.conversation_id = m.conversation_id ...)``，
        # 会对 messages 每一行都执行一次相关子查询，大表下退化为平方级扫描并卡死事件循环。
        sql = (
            "SELECT m.conversation_id AS conversation_id, MAX(m.agent_id) AS agent_id, "
            "MAX(m.user_id) AS user_id, COUNT(*) AS msg_count, "
            "(SELECT COUNT(DISTINCT x.session_id) FROM messages x "
            "  WHERE x.conversation_id = m.conversation_id "
            "    AND x.session_id != m.conversation_id) AS thread_count, "
            "MIN(m.created_at) AS first_at, MAX(m.created_at) AS last_at, "
            "MAX(COALESCE(sm.title, '')) AS title, MAX(COALESCE(sm.pinned, 0)) AS pinned "
            "FROM messages m "
            "LEFT JOIN session_meta sm ON sm.session_id = m.conversation_id "
            "WHERE m.conversation_id IS NOT NULL AND m.conversation_id != '' "
            "  AND m.session_id = m.conversation_id "
            "  AND ("
            "    (m.user_id != '' AND instr(m.user_id, ':') > 0 "
            "     AND substr(m.user_id, instr(m.user_id, ':') + 1) = ? "
            "     AND m.session_id LIKE (m.user_id || ':%')) "
            "    OR m.session_id LIKE 'web:' || ? || ':%' "
            "    OR (m.session_id LIKE 'dingtalk_group:%' AND m.conversation_id IN ("
            "        SELECT gp.conversation_id FROM messages gp "
            "        WHERE gp.user_id = 'dingtalk:' || ?)) "
            "  ) "
            "  AND NOT EXISTS (SELECT 1 FROM deleted_conversations d "
            "                  WHERE d.conversation_id = m.conversation_id) "
            "GROUP BY m.conversation_id ORDER BY MAX(m.created_at) DESC LIMIT ?"
        )
        with self._get_connection() as conn:
            rows = conn.execute(
                sql, (uid, uid, uid, max(1, min(int(limit), 500)))).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["thread_count"] = item.get("thread_count") or 0
            item["channel"] = channel_of_conversation(
                item["conversation_id"], item.get("user_id") or "")
            item["channel_kind"] = conversation_kind(
                item["conversation_id"], item.get("user_id") or "")
            out.append(item)
        return out

    # ---------------- 钉钉会话 scope→根 持久指针 & 群参与者判定 ----------------

    def get_dingtalk_scope_root(self, scope_kind: str, scope_key: str) -> str | None:
        """取 scope(单聊 s:agent_uid / 群聊 g:cid 规范前缀) 当前活跃根 session_id。

        群根 rand 不可推导，须靠指针跨重启续根；单聊亦登记指针以让 /new 跨重启生效。
        """
        if not scope_kind or not scope_key:
            return None
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT root_session_id FROM dingtalk_scopes "
                "WHERE scope_kind = ? AND scope_key = ?",
                (scope_kind, scope_key)).fetchone()
        return row["root_session_id"] if row else None

    def upsert_dingtalk_scope_root(self, scope_kind: str, scope_key: str,
                                   root_session_id: str) -> None:
        """登记/覆写 scope 的当前根（/new 与新建根时 upsert）。"""
        if not scope_kind or not scope_key or not root_session_id:
            return
        now = datetime.now().isoformat()
        with self._write_lock, self._get_connection() as conn:
            conn.execute(
                "INSERT INTO dingtalk_scopes (scope_kind, scope_key, root_session_id, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(scope_kind, scope_key) "
                "DO UPDATE SET root_session_id = excluded.root_session_id, "
                "updated_at = excluded.updated_at",
                (scope_kind, scope_key, root_session_id, now))
            conn.commit()

    def is_dingtalk_group_participant(self, session_id: str, agent_uid: int | str) -> bool:
        """群根参与者判定：该根(messages.conversation_id)下是否出现过 dingtalk:{uid} 触发。

        供 Web 侧群根历史只读可见性（参与者 + admin）使用；非 dingtalk_group: 根恒 False。
        """
        if not str(session_id or "").startswith("dingtalk_group:"):
            return False
        tag = f"dingtalk:{agent_uid}"
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM messages WHERE conversation_id = ? AND user_id = ? LIMIT 1",
                (session_id, tag)).fetchone()
        return row is not None

    # ---------------- 钉钉群敏感轮：私有旁路落库（触发人本人可见） ----------------

    def relocate_round_to_dingtalk_private(self, conversation_id: str, round_id: str,
                                           owner_tag: str) -> int:
        """把群共享根中某整轮(round_id)消息从 messages 搬到触发人私有旁路表。

        仅当该轮命中敏感工具时调用：敏感工具产出 + 含敏感结果的最终回复不留在
        群共享历史(他人不可读、上下文恢复不含该轮)，改存 dingtalk_private_messages
        按 owner_tag(dingtalk:{uid}) 关联，供触发人本人查询。非敏感轮不调用此方法。
        返回搬移条数；调用方须先 flush_messages() 保证本轮行已全部提交。
        """
        if not conversation_id or not round_id or not owner_tag:
            return 0
        count = 0
        with self._write_lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT agent_id, session_id, role, content, tool_calls, tool_call_id, "
                "name, reasoning_content, user_id, created_at "
                "FROM messages WHERE conversation_id = ? AND round_id = ? ORDER BY id",
                (conversation_id, round_id)).fetchall()
            if rows:
                now = datetime.now().isoformat()
                conn.executemany(
                    "INSERT INTO dingtalk_private_messages "
                    "(owner_tag, source_conversation, round_id, agent_id, session_id, role, "
                    " content, tool_calls, tool_call_id, name, reasoning_content, user_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(
                        owner_tag, conversation_id, round_id,
                        r["agent_id"] or "", r["session_id"] or "", r["role"] or "",
                        r["content"] or "", r["tool_calls"], r["tool_call_id"] or "",
                        r["name"] or "", r["reasoning_content"] or "",
                        r["user_id"] or "", r["created_at"] or now,
                    ) for r in rows])
                conn.execute(
                    "DELETE FROM messages WHERE conversation_id = ? AND round_id = ?",
                    (conversation_id, round_id))
                count = len(rows)
            conn.commit()
        if count:
            logger.info(f"敏感轮落库改道: 群 {conversation_id[:20]}… 的 round={round_id[:8]} "
                        f"{count} 条消息移至私有旁路(owner={owner_tag})")
        return count

    def list_dingtalk_private_rounds(self, owner_tag: str,
                                     source_conversation: str = "",
                                     limit: int = 50) -> list[dict[str, Any]]:
        """列出触发人私有敏感轮次摘要（本人可查；他人无 owner_tag 恒查不到）。"""
        sql = ("SELECT source_conversation, round_id, COUNT(*) AS msg_count, "
               "MIN(created_at) AS first_at, MAX(created_at) AS last_at "
               "FROM dingtalk_private_messages WHERE owner_tag = ?")
        args: list[Any] = [owner_tag]
        if source_conversation:
            sql += " AND source_conversation = ?"
            args.append(source_conversation)
        sql += " GROUP BY source_conversation, round_id ORDER BY last_at DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def list_dingtalk_private_messages(self, owner_tag: str,
                                       source_conversation: str = "",
                                       round_id: str = "") -> list[dict[str, Any]]:
        """触发人私有敏感轮消息明细（含 role/content/工具输出），按写入序返回。"""
        sql = ("SELECT round_id, agent_id, session_id, role, content, tool_calls, "
               "tool_call_id, name, user_id, created_at "
               "FROM dingtalk_private_messages WHERE owner_tag = ?")
        args: list[Any] = [owner_tag]
        if source_conversation:
            sql += " AND source_conversation = ?"
            args.append(source_conversation)
        if round_id:
            sql += " AND round_id = ?"
            args.append(round_id)
        sql += " ORDER BY id"
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            m = dict(r)
            if m.get("tool_calls"):
                try:
                    m["tool_calls"] = json.loads(m["tool_calls"])
                except (json.JSONDecodeError, TypeError):
                    m["tool_calls"] = []
            out.append(m)
        return out

    def conversation_threads(self, conversation_id: str) -> list[dict[str, Any]]:
        """某对话内部的子代理 thread（session != conversation）及条数，供审计下钻。"""
        sql = ("SELECT session_id AS session_id, MAX(agent_id) AS agent_id, "
               "COUNT(*) AS msg_count, MAX(created_at) AS last_at "
               "FROM messages WHERE conversation_id = ? AND session_id != conversation_id "
               "GROUP BY session_id ORDER BY MAX(created_at)")
        with self._get_connection() as conn:
            rows = conn.execute(sql, (conversation_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_messages_by_date(self, date_str: str, agent_id: str | None = None) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            if agent_id:
                rows = conn.execute("""
                    SELECT session_id, role, content, tool_calls, tool_call_id, name, reasoning_content
                    FROM messages
                    WHERE DATE(created_at) = ? AND agent_id = ?
                    ORDER BY session_id, id
                """, (date_str, agent_id)).fetchall()
            else:
                rows = conn.execute("""
                    SELECT session_id, role, content, tool_calls, tool_call_id, name, reasoning_content
                    FROM messages
                    WHERE DATE(created_at) = ?
                    ORDER BY session_id, id
                """, (date_str,)).fetchall()

        messages = []
        for row in rows:
            msg = {"session_id": row["session_id"], "role": row["role"], "content": row["content"] or ""}
            if row["tool_calls"]:
                msg["tool_calls"] = json.loads(row["tool_calls"])
            if row["tool_call_id"]:
                msg["tool_call_id"] = row["tool_call_id"]
            if row["name"]:
                msg["name"] = row["name"]
            if row["reasoning_content"]:
                msg["reasoning_content"] = row["reasoning_content"]
            messages.append(msg)
        return messages

    def get_all_agent_ids(self) -> list[str]:
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT DISTINCT agent_id FROM messages WHERE agent_id != ''
            """).fetchall()
        return [row[0] for row in rows]

    def list_recent_sessions(self, limit: int = 20, agent_id: str = "", user_id: str = "") -> list[dict[str, Any]]:
        """从 messages 表聚合最近 N 个会话（按最后活跃时间倒序）。

        内存中的 session_manager 仅保留活跃会话，重启即丢失；此方法基于
        持久化的 messages 表，可展示全部历史会话。agent_id 非空时仅返回该 agent 的会话。
        user_id 非空时仅返回该用户拥有（messages.user_id 或 web:{uid}: 前缀）的会话。
        """
        sql = ("SELECT session_id, MAX(agent_id) AS agent_id, COUNT(*) AS msg_count, "
               "MAX(user_id) AS user_id, "
               "MIN(created_at) AS first_at, MAX(created_at) AS last_at "
               "FROM messages "
               "WHERE session_id IS NOT NULL AND session_id != '' AND session_id != 'temp'")
        args: list[Any] = []
        if agent_id:
            sql += " AND agent_id = ?"
            args.append(agent_id)
        if user_id:
            sql += " AND (user_id = ? OR session_id LIKE ?)"
            args += [user_id, user_id + ":%"]
        sql += " GROUP BY session_id ORDER BY MAX(created_at) DESC LIMIT ?"
        args.append(limit)
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def list_session_agents(self) -> list[dict[str, Any]]:
        """所有出现过的 agent_id 及其会话数（供 Sessions 按 agent 筛选下拉使用）"""
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT agent_id, COUNT(DISTINCT session_id) AS sessions, MAX(created_at) AS last_at
                FROM messages
                WHERE session_id IS NOT NULL AND session_id != '' AND session_id != 'temp'
                  AND agent_id != ''
                GROUP BY agent_id
                ORDER BY MAX(created_at) DESC
            """).fetchall()
        return [dict(r) for r in rows]

    def save_memory(self, scope: str, owner_id: str, category: str, content: str,
                    agent_id: str = "", source: str = "", importance: int = 3,
                    created_at: str = None) -> int:
        """写入一条记忆，返回 id"""
        now = created_at or datetime.now().isoformat()
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute(
                """INSERT INTO memories (scope, owner_id, agent_id, category, content, source, importance, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (scope, owner_id, agent_id, category, content, source, importance, now, now),
            )
            conn.commit()
            return cur.lastrowid

    def query_memories(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """查询某用户可见记忆：自身 user 私有 + global 公共"""
        with self._get_connection() as conn:
            rows = conn.execute(
                """SELECT id, scope, owner_id, category, content, source, importance, created_at
                   FROM memories
                   WHERE (scope='user' AND owner_id = ?) OR scope = 'global'
                   ORDER BY scope DESC, importance DESC, updated_at DESC
                   LIMIT ?""",
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------------- 用量统计（仅记账，不做拦截）----------------

    def save_usage_batch(self, records: list[dict[str, Any]]) -> int:
        """批量写入用量记录，返回写入条数。

        records 元素字段：user_id, session_id, agent_id, model, prompt_tokens,
        completion_tokens, cost, is_stream, duration_ms, cache_hit_tokens,
        cache_miss_tokens, ts(ISO 字符串)。
        走写锁 + 连接池直写（镜像 save_memory 模式，不经消息批量队列）。
        """
        if not records:
            return 0
        rows = [(
            r.get("user_id", "system"), r.get("session_id", ""), r.get("agent_id", ""),
            r["model"], r.get("prompt_tokens", 0), r.get("completion_tokens", 0),
            r.get("cost", 0.0), 1 if r.get("is_stream") else 0,
            r.get("duration_ms", 0.0) or 0.0,
            r.get("cache_hit_tokens", 0) or 0,
            r.get("cache_miss_tokens", 0) or 0,
            r.get("ts"),
        ) for r in records]
        with self._write_lock, self._get_connection() as conn:
            conn.executemany("""
                INSERT INTO usage_records (user_id, session_id, agent_id, model,
                    prompt_tokens, completion_tokens, cost, is_stream,
                    duration_ms, cache_hit_tokens, cache_miss_tokens, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, rows)
            conn.commit()
        return len(rows)

    @staticmethod
    def _uid_scope_clause(uids) -> tuple[str, list]:
        """按 rbac uid 集合过滤归属标签(web:{uid}/dingtalk:{uid}/裸 uid)。"""
        uids = [str(u) for u in (uids or []) if str(u)]
        if not uids:
            return "", []
        ph = ",".join("?" * len(uids))
        clause = (f"(user_id IN ({ph}) OR (instr(user_id, ':') > 0 "
                  f"AND substr(user_id, instr(user_id, ':') + 1) IN ({ph})))")
        return clause, list(uids) * 2

    def query_usage(self, user_id: str = "", limit: int = 100,
                    uids: list = None) -> list[dict[str, Any]]:
        """查询用量记录（按 id 倒序）；user_id 为空时查全部；uids 限制归属用户集合。"""
        sql = ("SELECT user_id, session_id, agent_id, model, prompt_tokens, "
               "completion_tokens, cost, is_stream, duration_ms, "
               "cache_hit_tokens, cache_miss_tokens, created_at FROM usage_records")
        where: list[str] = []
        args: list[Any] = []
        if user_id:
            where.append("user_id = ?")
            args.append(user_id)
        if uids is not None:
            clause, cargs = self._uid_scope_clause(uids)
            where.append(clause or "0=1")
            args += cargs
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def summarize_usage(
        self,
        group_by: str = "day",
        days: int = 7,
        user_id: str = "",
        model: str = "",
        limit: int = 30,
        uids: list = None,
    ) -> list[dict[str, Any]]:
        """用量聚合，供管理端大盘/图表使用。

        group_by: day | user | model | session
        返回每个分组: {key, calls, prompt_tokens, completion_tokens, total_tokens,
        cache_hit_tokens, cost, avg_duration_ms, max_duration_ms}
        """
        group_by = group_by if group_by in ("day", "user", "model", "session") else "day"
        select_key = {
            "day": "DATE(created_at)",
            "user": "user_id",
            "model": "model",
            "session": "session_id",
        }[group_by]
        sql = (
            f"SELECT {select_key} AS key, COUNT(*) AS calls, "
            "SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens, "
            "SUM(prompt_tokens + completion_tokens) AS total_tokens, "
            "SUM(cache_hit_tokens) AS cache_hit_tokens, SUM(cost) AS cost, "
            "AVG(duration_ms) AS avg_duration_ms, MAX(duration_ms) AS max_duration_ms "
            "FROM usage_records WHERE 1=1"
        )
        args: list[Any] = []
        if days and days > 0:
            sql += " AND created_at >= datetime('now', ?)"
            args.append(f"-{int(days)} days")
        if user_id:
            sql += " AND user_id = ?"
            args.append(user_id)
        if model:
            sql += " AND model = ?"
            args.append(model)
        if uids is not None:
            clause, cargs = self._uid_scope_clause(uids)
            sql += " AND (" + (clause or "0=1") + ")"
            args += cargs
        sql += f" GROUP BY {select_key} ORDER BY calls DESC, key DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def usage_totals(self, days: int = 7, user_id: str = "", model: str = "",
                     uids: list = None) -> dict[str, Any]:
        """聚合总量（含今日）与常用性能分位统计；uids 限制归属用户集合。"""
        sql = ("SELECT COUNT(*) AS calls, SUM(prompt_tokens) AS prompt_tokens, "
               "SUM(completion_tokens) AS completion_tokens, "
               "SUM(prompt_tokens + completion_tokens) AS total_tokens, "
               "SUM(cache_hit_tokens) AS cache_hit_tokens, SUM(cost) AS cost, "
               "AVG(duration_ms) AS avg_duration_ms, MAX(duration_ms) AS max_duration_ms "
               "FROM usage_records WHERE 1=1")
        args: list[Any] = []
        if days and days > 0:
            sql += " AND created_at >= datetime('now', ?)"
            args.append(f"-{int(days)} days")
        if user_id:
            sql += " AND user_id = ?"
            args.append(user_id)
        if model:
            sql += " AND model = ?"
            args.append(model)
        if uids is not None:
            clause, cargs = self._uid_scope_clause(uids)
            sql += " AND (" + (clause or "0=1") + ")"
            args += cargs
        with self._get_connection() as conn:
            row = conn.execute(sql, args).fetchone()
        result = dict(row) if row else {}
        # P50 / P95 延迟分位
        pct_sql = ("SELECT duration_ms FROM usage_records "
                   "WHERE duration_ms > 0 AND created_at >= datetime('now', ?)")
        pct_args: list[Any] = [f"-{int(days)} days"] if days and days > 0 else []
        if days and days > 0:
            if user_id:
                pct_sql += " AND user_id = ?"
                pct_args.append(user_id)
            if model:
                pct_sql += " AND model = ?"
                pct_args.append(model)
            if uids is not None:
                clause, cargs = self._uid_scope_clause(uids)
                pct_sql += " AND (" + (clause or "0=1") + ")"
                pct_args += cargs
        with self._get_connection() as conn:
            dur_rows = conn.execute(pct_sql, pct_args).fetchall()
        durations = sorted(float(r["duration_ms"]) for r in dur_rows)
        if durations:
            n = len(durations)
            result["p50_duration_ms"] = durations[int(n * 0.50)]
            result["p95_duration_ms"] = durations[int(n * 0.95)]
            result["min_duration_ms"] = durations[0]
            result["samples_duration"] = n
        else:
            result["p50_duration_ms"] = 0
            result["p95_duration_ms"] = 0
            result["min_duration_ms"] = 0
            result["samples_duration"] = 0
        for k in ("calls", "prompt_tokens", "completion_tokens", "total_tokens",
                  "cache_hit_tokens"):
            result[k] = result.get(k) or 0
        result["cost"] = round(result.get("cost") or 0, 4)
        result["avg_duration_ms"] = round(result.get("avg_duration_ms") or 0, 1)
        result["max_duration_ms"] = round(result.get("max_duration_ms") or 0, 1)
        return result

    # ---------------- MCP 调用审计 ----------------

    def record_mcp_call(
        self,
        *,
        server: str = "",
        tool: str = "",
        exposed: str = "",
        ok: bool = True,
        duration_ms: int = 0,
        result_chars: int = 0,
        error: str = "",
        conversation_id: str = "",
        user_id: str = "",
        channel: str = "",
        agent_name: str = "",
        actor_id: str = "",
        subject_id: str = "",
        ts: str = "",
    ) -> int:
        """记录一次 MCP 工具调用(成功/失败都落库), 返回行 id; error 截断 ≤300 字。

        actor_id=代授权执行者服务身份(零号员工, 空=用户直连), subject_id=真实提问者。
        """
        row = (
            ts or datetime.now().isoformat(),
            server or "", tool or "", exposed or "",
            1 if ok else 0,
            max(0, int(duration_ms or 0)),
            max(0, int(result_chars or 0)),
            (error or "")[:MCP_CALL_ERROR_MAX_LEN],
            conversation_id or "", user_id or "", channel or "", agent_name or "",
            actor_id or "", subject_id or "",
        )
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute("""
                INSERT INTO mcp_calls (ts, server, tool, exposed, ok, duration_ms,
                    result_chars, error, conversation_id, user_id, channel, agent_name,
                    actor_id, subject_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, row)
            conn.commit()
            return cur.lastrowid

    def query_mcp_calls(self, limit: int = 100, server: str | None = None,
                        tool: str | None = None, since: str | None = None) -> list[dict[str, Any]]:
        """查询 MCP 调用审计(按 id 倒序); limit 上限 1000, since 为 ISO 时间下界。"""
        sql = ("SELECT id, ts, server, tool, exposed, ok, duration_ms, result_chars, "
               "error, conversation_id, user_id, channel, agent_name, actor_id, subject_id "
               "FROM mcp_calls")
        where: list[str] = []
        args: list[Any] = []
        if server:
            where.append("server = ?")
            args.append(server)
        if tool:
            where.append("tool = ?")
            args.append(tool)
        if since:
            where.append("ts >= ?")
            args.append(since)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(int(limit), MCP_CALL_QUERY_MAX_LIMIT)))
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def prune_mcp_calls(self, keep_days: int = 30) -> int:
        """删除超过 keep_days 天的 MCP 调用审计, 返回删除行数(幂等)。

        keep_days<=0 视为不清理直接返回 0; ts 为 ISO 时间字符串, 按字典序比较
        即可(与落库格式一致)。供启动时调用一次做容量收敛。
        """
        if keep_days <= 0:
            return 0
        cutoff = (datetime.now() - timedelta(days=keep_days)).isoformat()
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute("DELETE FROM mcp_calls WHERE ts < ?", (cutoff,))
            conn.commit()
            return max(0, cur.rowcount)

    # ---------------- OBO 全链路审计 ----------------

    def record_obo_call(
        self,
        *,
        source: str = "agent",
        target: str = "",
        method: str = "POST",
        audience: str = "",
        auth_kind: str = "",
        token_source: str = "",
        ok: bool = False,
        status_code: int = 0,
        duration_ms: int = 0,
        hit_count: int = 0,
        force_retry: bool = False,
        query: str = "",
        error: str = "",
        conversation_id: str = "",
        user_id: str = "",
        channel: str = "",
        actor_id: str = "",
        subject_id: str = "",
        ts: str = "",
    ) -> int:
        """记录一次 OBO 下游代调(成功/失败都落库), 返回行 id; 不存 token。"""
        preview = (query or "").replace("\n", " ").strip()[:OBO_CALL_QUERY_PREVIEW_MAX]
        row = (
            ts or datetime.now().isoformat(),
            (source or "agent")[:32],
            (target or "")[:128],
            (method or "POST")[:16],
            (audience or "")[:64],
            (auth_kind or "")[:32],
            (token_source or "")[:32],
            1 if ok else 0,
            int(status_code or 0),
            max(0, int(duration_ms or 0)),
            max(0, int(hit_count or 0)),
            1 if force_retry else 0,
            preview,
            (error or "")[:OBO_CALL_ERROR_MAX_LEN],
            conversation_id or "",
            user_id or "",
            channel or "",
            actor_id or "",
            subject_id or "",
        )
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute("""
                INSERT INTO obo_calls (
                    ts, source, target, method, audience, auth_kind, token_source,
                    ok, status_code, duration_ms, hit_count, force_retry,
                    query_preview, error, conversation_id, user_id, channel,
                    actor_id, subject_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, row)
            conn.commit()
            return cur.lastrowid

    def query_obo_calls(
        self,
        limit: int = 100,
        target: str | None = None,
        user_id: str | None = None,
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        """查询 OBO 审计(按 id 倒序); limit 上限 1000。"""
        sql = (
            "SELECT id, ts, source, target, method, audience, auth_kind, token_source, "
            "ok, status_code, duration_ms, hit_count, force_retry, query_preview, error, "
            "conversation_id, user_id, channel, actor_id, subject_id FROM obo_calls"
        )
        where: list[str] = []
        args: list[Any] = []
        if target:
            where.append("target = ?")
            args.append(target)
        if user_id:
            where.append("user_id = ?")
            args.append(user_id)
        if since:
            where.append("ts >= ?")
            args.append(since)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, min(int(limit), OBO_CALL_QUERY_MAX_LIMIT)))
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def prune_obo_calls(self, keep_days: int = 30) -> int:
        """删除超过 keep_days 天的 OBO 审计, 返回删除行数(幂等)。"""
        if keep_days <= 0:
            return 0
        cutoff = (datetime.now() - timedelta(days=keep_days)).isoformat()
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute("DELETE FROM obo_calls WHERE ts < ?", (cutoff,))
            conn.commit()
            return max(0, cur.rowcount)

    # ---------------- 会话元状态（P4c：压缩摘要持久化与重建）----------------

    def save_session_meta(self, session_id: str, summary: str, context_stats: str = "") -> None:
        """持久化会话压缩摘要，供重启后无损恢复（按 session_id UPSERT）。

        仅更新摘要字段, 保留同行的 title/pinned/active_tools 等其他列
        （旧实现 INSERT OR REPLACE 会整行覆盖, 丢掉渐进披露的激活集）。
        """
        now = datetime.now().isoformat()
        with self._write_lock, self._get_connection() as conn:
            conn.execute("""
                INSERT INTO session_meta
                (session_id, last_summary, summary_at, context_stats, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    last_summary = excluded.last_summary,
                    summary_at = excluded.summary_at,
                    context_stats = excluded.context_stats,
                    updated_at = excluded.updated_at
            """, (session_id, summary, now, context_stats, now))
            conn.commit()

    def get_session_meta(self, session_id: str) -> dict[str, Any] | None:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT session_id, last_summary, summary_at, context_stats, updated_at "
                "FROM session_meta WHERE session_id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    # ---------------- 渐进披露(工具搜索): 会话激活集 ----------------

    def get_active_tools(self, session_id: str) -> list[str]:
        """读取该会话已激活的远程工具名列表(JSON 数组); 缺失/损坏一律返回空列表。"""
        sid = str(session_id or "").strip()
        if not sid:
            return []
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT active_tools FROM session_meta WHERE session_id = ?", (sid,)).fetchone()
        if not row or not row[0]:
            return []
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError):
            logger.warning(f"session_meta.active_tools 损坏(按空处理): {sid[:24]}")
            return []
        if not isinstance(data, list):
            logger.warning(f"session_meta.active_tools 非数组(按空处理): {sid[:24]}")
            return []
        return [str(name) for name in data if str(name).strip()]

    def set_active_tools(self, session_id: str, names: list[str]) -> None:
        """覆盖写入该会话的激活集(JSON 数组); 会话行不存在时按需插入。"""
        sid = str(session_id or "").strip()
        if not sid:
            return
        payload = json.dumps([str(name) for name in (names or []) if str(name).strip()],
                             ensure_ascii=False)
        now = datetime.now().isoformat()
        with self._write_lock, self._get_connection() as conn:
            conn.execute(
                "INSERT INTO session_meta (session_id, last_summary, context_stats, updated_at, active_tools) "
                "VALUES (?, '', '', ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET active_tools = excluded.active_tools, "
                "updated_at = excluded.updated_at",
                (sid, now, payload),
            )
            conn.commit()

    def delete_active_tools(self, session_id: str) -> bool:
        """清空该会话的激活集(保留 session_meta 其他字段); 无变化返回 False。"""
        sid = str(session_id or "").strip()
        if not sid:
            return False
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE session_meta SET active_tools = '[]', updated_at = ? "
                "WHERE session_id = ? AND COALESCE(active_tools, '') NOT IN ('', '[]')",
                (datetime.now().isoformat(), sid),
            )
            conn.commit()
            return cur.rowcount > 0

    # ---------------- 记忆管理（WebUI 后台用）----------------

    def list_memories(self, scope: str = "", owner_id: str = "",
                      category: str = "", keyword: str = "",
                      limit: int = 100, offset: int = 0,
                      visible_to: str = "") -> list[dict[str, Any]]:
        """带筛选的记忆列表（按更新时间倒序）。

        ``visible_to`` 传入归属 tag 时按“个人口径”过滤：仅返回该用户私有
        (scope=user, owner=visible_to) 的记忆——不含 global 公共记忆，
        供「个人空间 · 记忆管理」页与 admin 个人视角使用；global 与跨用户
        全量仅能经运维入口（/api/memories?view=all，不传 visible_to）获得。
        """
        sql = ("SELECT id, scope, owner_id, agent_id, category, content, source, "
               "importance, created_at, updated_at FROM memories WHERE 1=1")
        args: list[Any] = []
        if visible_to:
            sql += " AND scope = 'user' AND owner_id = ?"
            args.append(visible_to)
        if scope:
            sql += " AND scope = ?"
            args.append(scope)
        if owner_id:
            sql += " AND owner_id = ?"
            args.append(owner_id)
        if category:
            sql += " AND category = ?"
            args.append(category)
        if keyword:
            sql += " AND content LIKE ?"
            args.append(f"%{keyword}%")
        sql += " ORDER BY updated_at DESC LIMIT ? OFFSET ?"
        args.extend([limit, offset])
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def count_memories(self, scope: str = "", owner_id: str = "",
                       category: str = "", keyword: str = "",
                       visible_to: str = "") -> int:
        sql = "SELECT COUNT(*) FROM memories WHERE 1=1"
        args: list[Any] = []
        if visible_to:
            sql += " AND scope = 'user' AND owner_id = ?"
            args.append(visible_to)
        if scope:
            sql += " AND scope = ?"
            args.append(scope)
        if owner_id:
            sql += " AND owner_id = ?"
            args.append(owner_id)
        if category:
            sql += " AND category = ?"
            args.append(category)
        if keyword:
            sql += " AND content LIKE ?"
            args.append(f"%{keyword}%")
        with self._get_connection() as conn:
            return conn.execute(sql, args).fetchone()[0]

    def get_memory(self, memory_id: int) -> dict[str, Any] | None:
        with self._get_connection() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return dict(row) if row else None

    def update_memory(self, memory_id: int, content: str = None,
                      importance: int = None, category: str = None,
                      scope: str = None, owner_id: str = None) -> bool:
        sets, args = [], []
        if content is not None:
            sets.append("content = ?")
            args.append(content)
        if importance is not None:
            sets.append("importance = ?")
            args.append(int(importance))
        if category is not None:
            sets.append("category = ?")
            args.append(category)
        if scope is not None:
            sets.append("scope = ?")
            args.append(scope)
        if owner_id is not None:
            sets.append("owner_id = ?")
            args.append(owner_id)
        if not sets:
            return False
        sets.append("updated_at = ?")
        args.append(datetime.now().isoformat())
        args.append(memory_id)
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute(f"UPDATE memories SET {', '.join(sets)} WHERE id = ?", args)
            conn.commit()
            return cur.rowcount > 0

    def delete_memory(self, memory_id: int) -> bool:
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            conn.commit()
            return cur.rowcount > 0

    def set_conversation_flags(self, conversation_id: str, title: str | None = None,
                               pinned: bool | None = None) -> dict:
        """设置会话自定义标题/置顶(只动 session_meta, 不影响摘要等其他字段)。

        返回当前生效值; 会话不存在于 session_meta 时按需插入一行。
        """
        cid = str(conversation_id or "").strip()
        if not cid:
            return {"title": "", "pinned": 0}
        sets: list[str] = []
        args: list[Any] = []
        if title is not None:
            sets.append("title = ?")
            args.append(str(title).strip()[:80])
        if pinned is not None:
            sets.append("pinned = ?")
            args.append(1 if pinned else 0)
        with self._write_lock, self._get_connection() as conn:
            row = conn.execute("SELECT session_id FROM session_meta WHERE session_id = ?", (cid,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO session_meta (session_id, last_summary, context_stats, updated_at, title, pinned) "
                    "VALUES (?, '', '', ?, ?, ?)",
                    (cid, datetime.now().isoformat(),
                     str(title).strip()[:80] if title is not None else "",
                     1 if pinned else 0),
                )
            elif sets:
                conn.execute(
                    f"UPDATE session_meta SET {', '.join(sets)}, updated_at = ? WHERE session_id = ?",
                    (*args, datetime.now().isoformat(), cid),
                )
            conn.commit()
            cur = conn.execute("SELECT title, pinned FROM session_meta WHERE session_id = ?", (cid,)).fetchone()
        return {"title": (cur[0] if cur else "") or "", "pinned": int((cur[1] if cur else 0) or 0)}

    def search_conversation_messages(self, query: str, agent_user_id: int | str | None = None,
                                     limit: int = 30, admin: bool = False) -> list[dict[str, Any]]:
        """在对话消息里做内容检索(个人口径: 仅本人跨渠道会话; admin 可全站)。

        返回每个命中的对话: {conversation_id, title, pinned, snippet, hits, last_at}。
        """
        q = str(query or "").strip()
        if not q:
            return []
        like = f"%{q}%"
        cap = max(1, min(int(limit), 100))
        sql = (
            "SELECT m.conversation_id AS conversation_id, "
            "COUNT(*) AS hits, MAX(m.created_at) AS last_at, "
            "(SELECT x.content FROM messages x "
            "  WHERE x.conversation_id = m.conversation_id "
            "    AND x.content LIKE ? AND x.role IN ('user', 'assistant') "
            "  ORDER BY x.id DESC LIMIT 1) AS snippet, "
            "MAX(COALESCE(sm.title, '')) AS title, MAX(COALESCE(sm.pinned, 0)) AS pinned "
            "FROM messages m "
            "LEFT JOIN session_meta sm ON sm.session_id = m.conversation_id "
            "WHERE m.conversation_id IS NOT NULL AND m.conversation_id != '' "
            "  AND m.role IN ('user', 'assistant') AND m.content LIKE ? "
            "  AND NOT EXISTS (SELECT 1 FROM deleted_conversations d "
            "                  WHERE d.conversation_id = m.conversation_id) "
        )
        args: list[Any] = [like, like]
        if not admin and agent_user_id is not None:
            uid = str(agent_user_id)
            sql += (
                "  AND ("
                "    (m.user_id != '' AND instr(m.user_id, ':') > 0 "
                "     AND substr(m.user_id, instr(m.user_id, ':') + 1) = ? "
                "     AND m.session_id LIKE (m.user_id || ':%')) "
                "    OR m.session_id LIKE 'web:' || ? || ':%' "
                "  ) "
            )
            args += [uid, uid]
        sql += "GROUP BY m.conversation_id ORDER BY pinned DESC, last_at DESC LIMIT ?"
        args.append(cap)
        with self._get_connection() as conn:
            rows = conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            snippet = str(item.get("snippet") or "")
            idx = snippet.find(q)
            if idx < 0:
                snippet = snippet[:120]
            else:
                start = max(0, idx - 40)
                snippet = ("…" if start > 0 else "") + snippet[start:start + 160]
            item["snippet"] = snippet.replace("\n", " ")
            item["pinned"] = int(item.get("pinned") or 0)
            item["channel"] = channel_of_conversation(
                item["conversation_id"], "")
            item["channel_kind"] = conversation_kind(
                item["conversation_id"], "")
            out.append(item)
        return out

    def soft_delete_conversation(self, conversation_id: str, deleted_by: str = "", reason: str = "") -> dict:
        """逻辑删除对话: 只登记删除标记, 消息/元数据全部保留(供审计与分析)。

        列表与历史查询会排除已删除对话; 需要查看时可经 list_deleted_conversations
        或 restore_conversation 恢复。重复删除幂等(刷新标记)。
        """
        cid = str(conversation_id or "").strip()
        if not cid:
            return {"deleted": 0, "messages": 0}
        with self._write_lock, self._get_connection() as conn:
            row = conn.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = ?", (cid,)).fetchone()
            msg_count = int(row[0]) if row else 0
            conn.execute(
                "INSERT INTO deleted_conversations "
                "(conversation_id, deleted_at, deleted_by, reason, message_count) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(conversation_id) DO UPDATE SET "
                "deleted_at = excluded.deleted_at, deleted_by = excluded.deleted_by, "
                "reason = excluded.reason, message_count = excluded.message_count",
                (cid, datetime.now().isoformat(), str(deleted_by or ""), str(reason or ""), msg_count),
            )
            conn.commit()
        return {"deleted": 1, "messages": msg_count}

    def restore_conversation(self, conversation_id: str) -> bool:
        """恢复被逻辑删除的对话(删掉删除标记, 数据本就还在)"""
        cid = str(conversation_id or "").strip()
        if not cid:
            return False
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute("DELETE FROM deleted_conversations WHERE conversation_id = ?", (cid,))
            conn.commit()
            return cur.rowcount > 0

    def is_conversation_deleted(self, conversation_id: str) -> bool:
        cid = str(conversation_id or "").strip()
        if not cid:
            return False
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM deleted_conversations WHERE conversation_id = ? LIMIT 1", (cid,)
            ).fetchone()
        return row is not None

    def list_deleted_conversations(self, limit: int = 100) -> list[dict[str, Any]]:
        """已逻辑删除的对话清单(运维/审计用)"""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT conversation_id, deleted_at, deleted_by, reason, message_count "
                "FROM deleted_conversations ORDER BY deleted_at DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        return [dict(r) for r in rows]


    def save_proposal(self, content: str, source_users: str = "[]", reason: str = "") -> int:
        now = datetime.now().isoformat()
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute(
                """INSERT INTO memory_proposals (content, source_users, reason, status, created_at)
                   VALUES (?, ?, ?, 'pending', ?)""",
                (content, source_users, reason, now),
            )
            conn.commit()
            return cur.lastrowid

    def list_proposals(self, status: str = "pending") -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_proposals WHERE status = ? ORDER BY id DESC", (status,)
            ).fetchall()
        return [dict(r) for r in rows]

    def update_proposal_status(self, proposal_id: int, status: str, reviewer: str) -> None:
        now = datetime.now().isoformat()
        with self._write_lock, self._get_connection() as conn:
            conn.execute(
                "UPDATE memory_proposals SET status = ?, reviewer = ?, reviewed_at = ? WHERE id = ?",
                (status, reviewer, now, proposal_id),
            )
            conn.commit()

    def get_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM memory_proposals WHERE id = ?", (proposal_id,)
            ).fetchone()
        return dict(row) if row else None

    def _rename_legacy_memory_files(self):
        """将旧文件记忆重命名为 .legacy.bak（不读入系统，方案B丢弃旧数据）"""
        import os as _os
        roots = []
        if self.config_dir:
            roots.append(_os.path.join(self.config_dir, "memory"))
        roots.append(_os.path.join(self.workspace, "memory"))
        for memory_dir in roots:
            if not _os.path.isdir(memory_dir):
                continue
            for name in _os.listdir(memory_dir):
                if name.endswith(".legacy.bak"):
                    continue
                path = _os.path.join(memory_dir, name)
                try:
                    _os.rename(path, path + ".legacy.bak")
                    logger.info(f"旧记忆文件已归档: {name}")
                except Exception as e:
                    logger.debug(f"归档旧记忆文件失败 {name}: {e}")

    # ---------------- WebUI Token & 密码 鉴权 ----------------

    def create_token(self, token: str, user_id: int, description: str = "") -> int:
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute(
                "INSERT INTO web_tokens (token, user_id, description, created_at) VALUES (?,?,?,?)",
                (token, user_id, description, datetime.now().isoformat()),
            )
            conn.commit()
            return cur.lastrowid

    def get_user_by_token(self, token: str) -> dict[str, Any] | None:
        with self._get_connection() as conn:
            row = conn.execute("""
                SELECT u.id, u.name, u.work_id, u.department, u.role, u.status, t.id AS token_id
                FROM web_tokens t JOIN rbac_users u ON t.user_id = u.id WHERE t.token = ?
            """, (token,)).fetchone()
        if row:
            with self._write_lock, self._get_connection() as conn:
                conn.execute("UPDATE web_tokens SET last_used_at = ? WHERE token = ?",
                             (datetime.now().isoformat(), token))
                conn.commit()
            return dict(row)
        return None

    def list_tokens(self) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute("""
                SELECT t.id, substring(t.token,1,8)||'...' AS token_preview, t.user_id,
                       u.name AS user_name, u.work_id, t.description, t.created_at, t.last_used_at
                FROM web_tokens t JOIN rbac_users u ON t.user_id = u.id ORDER BY t.id DESC
            """).fetchall()
        return [dict(r) for r in rows]

    def delete_token(self, token_id: int) -> bool:
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute("DELETE FROM web_tokens WHERE id = ?", (token_id,))
            conn.commit()
            return cur.rowcount > 0

    # ---------------- 用户级云端托管安装(P3) ----------------

    def upsert_installation(self, user_id: int, capability_id: str,
                            capability_name: str = "", kind: str = "") -> None:
        """安装(幂等): 已存在则更新名称/类型/updated_at, 保留 enabled 现状。"""
        now = datetime.now().isoformat()
        with self._write_lock, self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO capability_installations
                    (user_id, capability_id, capability_name, kind, enabled, installed_at, updated_at)
                VALUES (?,?,?,?,1,?,?)
                ON CONFLICT(user_id, capability_id) DO UPDATE SET
                    capability_name = excluded.capability_name,
                    kind = excluded.kind,
                    updated_at = excluded.updated_at
                """,
                (user_id, capability_id, capability_name, kind, now, now),
            )
            conn.commit()

    def set_installation_enabled(self, user_id: int, capability_id: str, enabled: bool) -> bool:
        """启停已安装能力; 未安装返回 False。"""
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute(
                "UPDATE capability_installations SET enabled=?, updated_at=? "
                "WHERE user_id=? AND capability_id=?",
                (1 if enabled else 0, datetime.now().isoformat(), user_id, capability_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def remove_installation(self, user_id: int, capability_id: str) -> bool:
        with self._write_lock, self._get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM capability_installations WHERE user_id=? AND capability_id=?",
                (user_id, capability_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def list_installations(self, user_id: int, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = ("SELECT id, user_id, capability_id, capability_name, kind, enabled, "
               "installed_at, updated_at FROM capability_installations WHERE user_id=?")
        if enabled_only:
            sql += " AND enabled=1"
        sql += " ORDER BY id"
        with self._get_connection() as conn:
            rows = conn.execute(sql, (user_id,)).fetchall()
        result = [dict(r) for r in rows]
        for item in result:
            item["enabled"] = bool(item["enabled"])
        return result

    def installed_capability_names(self, user_id: int, enabled_only: bool = True) -> set[str]:
        """已安装能力名集合(空名过滤); 供平台轨按用户过滤工具出账。"""
        sql = ("SELECT capability_name FROM capability_installations "
               "WHERE user_id=? AND capability_name != ''")
        if enabled_only:
            sql += " AND enabled=1"
        with self._get_connection() as conn:
            rows = conn.execute(sql, (user_id,)).fetchall()
        return {str(r[0]).strip() for r in rows if str(r[0]).strip()}

    def save_sso_tokens(self, user_id: int, id_token: str, refresh_token: str, id_expires_at: float,
                        client_id: str = "agent") -> None:
        """保存/覆盖用户 SSO token 托管(登录或刷新后回存); client_id 记录来源客户端。"""
        cid = str(client_id or "agent").strip() or "agent"
        with self._write_lock, self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO sso_tokens (user_id, id_token, refresh_token, id_expires_at, client_id, updated_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    id_token = excluded.id_token,
                    refresh_token = excluded.refresh_token,
                    id_expires_at = excluded.id_expires_at,
                    client_id = excluded.client_id,
                    updated_at = excluded.updated_at
                """,
                (user_id, id_token, refresh_token, float(id_expires_at), cid, datetime.now().isoformat()),
            )
            conn.commit()

    def get_sso_tokens(self, user_id: int) -> dict[str, Any] | None:
        """读取用户 SSO token 托管; 不存在返回 None(client_id 缺省回退 'agent')。"""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT user_id, id_token, refresh_token, id_expires_at, client_id, updated_at "
                "FROM sso_tokens WHERE user_id=?",
                (user_id,),
            ).fetchone()
        if not row:
            return None
        out = dict(row)
        out["client_id"] = str(out.get("client_id") or "agent")
        return out

    def delete_sso_tokens(self, user_id: int) -> None:
        with self._write_lock, self._get_connection() as conn:
            conn.execute("DELETE FROM sso_tokens WHERE user_id=?", (user_id,))
            conn.commit()

    def set_user_password(self, user_id: int, password: str):
        import base64
        import hashlib
        import secrets
        salt = secrets.token_bytes(16)
        key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200000)
        ph = base64.b64encode(salt + key).decode()
        with self._write_lock, self._get_connection() as conn:
            conn.execute("UPDATE rbac_users SET password_hash = ? WHERE id = ?", (ph, user_id))
            conn.commit()

    def verify_user_password(self, username: str, password: str) -> dict[str, Any] | None:
        import base64
        import hashlib
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT id, name, work_id, department, role, status, password_hash FROM rbac_users "
                "WHERE (name = ? OR work_id = ?) AND status = 'active' ORDER BY id LIMIT 1",
                (username, username),
            ).fetchone()
        if not row or not row["password_hash"]:
            return None
        try:
            raw = base64.b64decode(row["password_hash"])
            salt, stored = raw[:16], raw[16:]
            key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200000)
            if key != stored:
                return None
        except Exception:
            return None
        return {"id": row["id"], "name": row["name"], "work_id": row["work_id"] or "",
                "department": row["department"], "role": row["role"], "status": row["status"]}

    def close(self):
        """关闭存储管理器"""
        self._running = False
        if self._write_thread:
            self._write_thread.join(timeout=2.0)

        with self._pool_lock:
            for conn in self._connection_pool:
                conn.close()
            self._connection_pool.clear()

        logger.info("数据库存储管理器已关闭")
