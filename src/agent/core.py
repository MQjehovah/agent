import asyncio
import contextvars
import logging
import os
import platform
import re
import subprocess
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from agent import tool_search
from agent.session import sanitize_tool_message_pairs
from agent.subagent import SubagentManager
from learning import Learner
from prompt import PromptBuilder
from utils.frontmatter import extract_frontmatter

if TYPE_CHECKING:
    from plugins import PluginManager

logger = logging.getLogger("agent.agent")


@dataclass
class AgentResult:
    agent_id: str
    status: str
    result: str
    completed_at: str = field(
        default_factory=lambda: datetime.now().isoformat())
    # 本轮 run 是否命中敏感工具(清单见 agent.sensitive)：
    # 嵌套 run(子代理调用链)的命中会汇聚到顶层, 渠道层据此改道敏感结果出口。
    sensitive_hit: bool = False


MAX_TOOL_OUTPUT_CHARS = int(os.environ.get("MAX_TOOL_OUTPUT_CHARS", 3000))


@dataclass
class RunContext:
    """单次 agent.run() 的执行上下文。

    通过 contextvars.ContextVar 绑定到当前 asyncio Task，因此多个并发 run()
    （Web 多请求 / webhook / scheduler / 子代理）各自拥有独立上下文，彻底消除原先
    把用户身份、会话、错误计数等写入 self 实例属性导致的竞态：
      - 用户身份串号（RBAC 越权 / 记忆隔离失效）
      - _consecutive_errors / _retry_context 跨请求互相干扰
      - self.status / self.result 返回错误结果
    """

    user_id: str = ""
    user_name: str = ""
    # 权限判定用角色(会话/工具权限等): 无渠道身份时回落 "default" 哨兵, 仅权限语义;
    # 技能可见性身份只看 user_role。
    role: str = "default"
    # 渠道显式提供的 rbac 角色名(web/钉钉/定时等): 技能可见性唯一角色身份;
    # 空=渠道未提供(fail-closed, 受限技能不可见)。
    user_role: str = ""
    # RBAC 部门名(SSO 登录回写 rbac_users.department); 空=未知。技能等按部门过滤时
    # fail-closed: 受限资源对空部门不可见; 非 web 渠道暂不解析(传空)。
    user_department: str = ""
    # 群聊共享上下文信号：钉钉群共享根运行时置 True，子代理/团队继承；
    # 命中后本轮不注入触发人私有记忆（防串隐私），行级审计仍记触发人。
    group_context: bool = False
    # 代授权(on-behalf-of)执行者身份: 零号员工等超级代理以服务身份代为执行时,
    # 真实提问者放 user_id/role/user_role/user_department(subject), 自身服务身份放
    # actor_id/actor_role; 有效权限 = actor ∩ subject, 由 executor 双重 check_tool 求交,
    # 审计同时记录 actor_id 与 subject_id(user_id)。个人 Agent 直连用户时留空(actor 即 subject)。
    actor_id: str = ""
    actor_role: str = ""
    # 本轮 run 是否命中敏感工具(保守: 调过敏感清单工具即 True)：
    # 由工具执行层按清单置位；嵌套 run(子代理)结束时汇聚到父级 run 上下文，
    # 顶层 run 结束时写入 AgentResult.sensitive_hit 供渠道层改道。
    sensitive_hit: bool = False
    # 群共享根「整轮标记」：顶层群 run 置为自己的 run_id，嵌套 run(子代理/团队)
    # 继承父级值；本轮所有落库消息带同一 round_token，敏感轮据此整轮搬到触发人私有旁路。
    round_token: str = ""
    session: Any = None
    task: str = ""
    consecutive_errors: int = 0
    retry_context: str = ""
    status: str = "pending"
    result: str = ""
    # 本次 run 的唯一标识，配合 HookManager 做流式事件作用域过滤
    run_id: str = ""
    # 本次 run 的分层 prompt 构建器与最终系统提示（局部化，避免并发 run 互相覆盖，
    # 也避免记忆上下文按 user_id 串号）
    system_prompt: str = ""
    prompt_builder: Any = None
    # 本次 run 的 agent_id（用于用量统计归因）
    agent_id: str = ""
    # P3: prompt cache 拆分——static 可缓存前缀，dynamic 每轮变化的尾缀
    system_static: str = ""
    system_dynamic: str = ""
    # 本次任务的过程文件目录（顶层 run 建立，子代理继承）；临时文件写这里，交付物写 workspace
    task_dir: str = ""
    # 逻辑对话 id：顶层 run 建立(=session_id)，子代理/团队成员运行继承同一对话归属
    conversation_id: str = ""
    # 会话对象（复用 session_id 时保留历史消息）
    session: Any = None
    # 渐进披露: 最近一次工具注入的签名(去重 INFO 日志, 每次注入变化打一条)
    tool_injection_sig: str = ""


# 模块级 ContextVar：run() 内 set()，协程任意位置 get() 取回“当前 run”的上下文。
# asyncio Task 会拷贝上下文，故每个并发 run 天然隔离。
# 注意：default 用 None 而非共享的可变 RunContext 实例（见 ruff B039）。
_current_run: contextvars.ContextVar[RunContext | None] = contextvars.ContextVar(
    "agent_current_run", default=None
)
# run() 之外读取时返回的只读空上下文（仅用于读取字段，不应被修改）
_EMPTY_RUN = RunContext()


def current_run() -> RunContext:
    """获取当前 run() 的执行上下文（并发安全）。run() 之外调用返回空上下文（只读）。"""
    return _current_run.get() or _EMPTY_RUN


# 当前 run 所属 Agent 实例(供工具在运行期取回当前 agent, 如市场专家委派)。
_current_agent: contextvars.ContextVar["Agent | None"] = contextvars.ContextVar(
    "agent_current_agent", default=None
)


def current_agent() -> "Agent | None":
    """获取当前 run() 所属的 Agent 实例（并发安全）；run() 之外返回 None。"""
    return _current_agent.get()


# 本地专家/技能取舍(收口到市场): market(默认) / both / local
_LOCAL_EXPERTS_KEEP = {"Coding(开发)"}


def _local_experts_mode() -> str:
    v = (os.environ.get("AGENT_LOCAL_EXPERTS_MODE", "market") or "market").strip().lower()
    return v if v in ("market", "both", "local") else "market"


class Agent:
    def __init__(
        self,
        workspace: str,
        client,
        parent_agent: "Agent" = None,
        permission_mode: str = "auto",
        config_dir: str = "",
        mcp_servers: list = None,
        capabilities=None,
    ):
        self.workspace = workspace
        self.client = client
        self.parent_agent = parent_agent
        self.config_dir = config_dir or workspace

        # 按 agent 能力作用域（显式传入优先于 PROMPT.md frontmatter）
        from agent.capabilities import Capabilities
        self._explicit_capabilities = capabilities
        self.capabilities = Capabilities()

        self.agent_id = ""
        self.name = ""
        self.description = ""
        self.system_prompt = ""
        self.system_prompt_raw = ""
        # P3: prompt cache 拆分（实例级初始值；run 内由 RunContext 持有）
        self.system_static = ""
        self.system_dynamic = ""
        self.max_iterations = 200
        self.tool_denylist: set[str] = set()
        # 渐进披露(工具搜索)模式/阈值: 启动时解析 env(非法值告警回退默认)
        self._tool_search_mode = tool_search.tool_search_mode_from_env()
        self._tool_search_threshold = tool_search.tool_search_threshold_from_env()

        # Prompt 分层拼装器
        self._prompt_builder: PromptBuilder | None = None

        # 压缩后状态恢复：最近读取的文件
        self._recent_files: OrderedDict[str, str] = OrderedDict()
        self._max_recent_files = 5

        self.tool_registry = None
        self.mcp = None
        # 平台 MCP 轨(市场能力)标记: 顶层运行 agent(root)默认开放; 子代理关闭避免重复建连;
        # worker 池的用户 worker 建好后显式置 True(Web 用户同样可用市场连接器)
        self.platform_mcp_enabled = parent_agent is None
        # 平台轨连接身份 token provider(同步函数, 运行时注入, initialize 前设置):
        # 默认 None=服务令牌身份(root/群共享); worker 池平台轨启用时为每个
        # 用户 worker 注入其用户 token provider(sync/relay 以用户 token 鉴权)
        self.platform_token_provider = None
        # 归属身份(worker 池在 initialize 前注入): root 保持空/0, 用于用户级
        # 「云端托管安装」过滤(平台轨只为该用户出已安装且启用的能力)
        self.owner_tag: str = ""
        self.owner_uid: int = 0
        # 子代理专属 MCP 配置（运行时传入，方案B；主代理始终为空）
        self._subagent_mcp_configs = list(mcp_servers) if mcp_servers else []
        self.skill_manager = None
        self.subagent_manager = None
        self.session_manager = None
        self.storage = None
        self.plugin_manager: PluginManager | None = None
        self.memory = None
        self.learner: Learner | None = None
        self._background_tasks: set = set()

        self.status = "pending"
        self.result: str | None = None

        # 临时工作目录（系统 temp 下，按 session 隔离，cleanup 时自动删除）
        self.temp_dir: str = "tmp"

        # 沙箱系统
        self.sandbox = None

        # 权限系统(risk_resolver 延迟解析当前 MCP manager: MCP 连接晚于 checker 创建)
        from security.permissions import PermissionChecker, PermissionConfig, PermissionMode
        self._permission_config = PermissionConfig(
            mode=PermissionMode(permission_mode)
        )
        self.permission = PermissionChecker(
            self._permission_config,
            risk_resolver=lambda name: self.mcp.tool_risk(name) if self.mcp else None,
        )

        # 钩子系统
        from hooks import HookEvent, HookManager
        self.hooks = HookManager()
        self._hook_event = HookEvent
        # 内部 typed 事件流(P0: 内核产生 AgentEvent, hooks 作为消费者之一)
        from agent.events import EventEmitter
        self.events = EventEmitter(hooks=self.hooks)

        # 调用链路追踪
        from llm.tracing import Tracer
        self.tracer = Tracer()

        # 后台任务管理器
        from tools.task import TaskManager
        self.task_manager = TaskManager()

        # 用户确认回调（外部注入，如交互模式中的 input()）
        self.on_confirm = None

        self._env_context_cache: str = ""
        self._env_context_time: float = 0.0

        self.rbac = None

        from settings import get_settings
        self._learning_enabled = get_settings().get("learning.enabled", False)
        self._learning_per_round = get_settings().get("learning.per_round", False)
        self._learning_auto_create = get_settings().get("learning.auto_create", False)
        self._is_team = False
        self._team_config: dict = {}
        self._team_members: dict = {}

        # ── v2.0: Plan Mode（默认关闭；由 CLI `/plan on` 或显式开启）──
        self._plan_mode = None
        self._enable_plan_mode = False
        self._plan_mode_config = {
            "auto_plan": True,               # 自动判断是否进入 Plan Mode
            "require_approval": True,         # 是否需要用户审批
        }

        # ── 循环控制（外部注入，如 TUI 的取消信号）──
        self._shutdown_event = None
        self._cancel_flag = None

        # ── Agent 循环模式: "react"(标准ReAct) / "reflective"(计划→执行→评估→调整) ──
        self.loop_mode = "react"

        # ── v2.0: Agent 连接池（团队模式下使用） ──
        self._agent_pool = None

        # ── v2.0: 并行的 TeamOrchestrator ──
        self._enable_parallel = True
        self._max_parallel = 4

    async def initialize(self, session_id: str = None):
        self._load_system_prompt()
        self._load_capabilities()
        await self._load_team_config()
        self._init_sandbox()
        self._create_temp_dir()
        self._init_tools()
        self.tool_registry.temp_dir = self.temp_dir
        self._init_skills()
        await self._load_mcp_servers()
        if getattr(self, "owner_uid", 0):
            try:
                from tools.market_mcp import mount_user_mcp_tools

                await mount_user_mcp_tools(self)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"市场用户级 MCP 工具挂载失败(忽略): {e}")

        from agent.session import AgentSessionManager
        from storage.storage import init_storage
        self.session_manager = AgentSessionManager()
        await self.session_manager.start_cleanup_task()

        if self.parent_agent and self.parent_agent.storage:
            self.storage = self.parent_agent.storage
        else:
            self.storage = init_storage(self.workspace, config_dir=self.config_dir)
            # MCP / OBO 调用审计保留策略: 启动时清理一次过期记录(幂等, 失败仅告警)
            try:
                removed = self.storage.prune_mcp_calls(keep_days=30)
                if removed:
                    logger.info(f"MCP 调用审计保留 30 天: 已清理 {removed} 条历史记录")
            except Exception as e:
                logger.warning(f"MCP 调用审计清理失败(忽略): {e}")
            try:
                removed_obo = self.storage.prune_obo_calls(keep_days=30)
                if removed_obo:
                    logger.info(f"OBO 调用审计保留 30 天: 已清理 {removed_obo} 条历史记录")
            except Exception as e:
                logger.warning(f"OBO 调用审计清理失败(忽略): {e}")

        from security.rbac import RBACManager
        self.rbac = RBACManager(self.storage)

        self._init_subagents()
        self._init_memory()

        # 将 memory_manager 注入已注册的 MemoryTool
        memory_tool = self.tool_registry.get_tool("memory")
        if memory_tool and self.memory:
            memory_tool.set_memory_manager(self.memory)

        # 构建分层 prompt（必须在所有初始化完成后）
        self._build_prompt()

    def _load_system_prompt(self):
        prompt_file = os.path.join(self.config_dir, "PROMPT.md")

        if not os.path.exists(prompt_file):
            logger.warning(f"No PROMPT.md found in {self.config_dir}")
            self.agent_id = self.name = ""
            return

        with open(prompt_file, encoding="utf-8") as f:
            content = f.read()

        frontmatter, body = extract_frontmatter(content)

        if frontmatter:
            self.agent_id = self.name = frontmatter.get("name", "")
            self.description = frontmatter.get("description", "")
            if isinstance(self.description, str):
                self.description = self.description.strip()

        self.system_prompt = self._expand_env_vars(body.strip()) if body else ""
        self.system_prompt_raw = self.system_prompt

    def _load_capabilities(self):
        """加载按 agent 的能力作用域：显式传入优先，其次 PROMPT.md frontmatter，缺省全量。"""
        from agent.capabilities import Capabilities
        from utils.frontmatter import extract_frontmatter

        if self._explicit_capabilities is not None:
            self.capabilities = Capabilities.coerce(self._explicit_capabilities)
        else:
            self.capabilities = Capabilities()
            prompt_file = os.path.join(self.config_dir, "PROMPT.md")
            if os.path.exists(prompt_file):
                try:
                    with open(prompt_file, encoding="utf-8") as f:
                        content = f.read()
                    fm, _ = extract_frontmatter(content)
                    self.capabilities = Capabilities.from_frontmatter(fm)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"加载 agent 能力 frontmatter 失败(按全量处理): {e}")

        self._apply_capability_permission_mode()
        if not self.capabilities.is_empty:
            mcp_scope = self.capabilities.mcp_servers
            logger.info(
                f"Agent [{self.name or self.config_dir}] 能力作用域: "
                f"tools_allow={self.capabilities.tools or 'all'} "
                f"tools_deny={self.capabilities.disallowed_tools or '[]'} "
                f"mcp={mcp_scope if mcp_scope is not None else 'inherit'} "
                f"skills={self.capabilities.skills or 'all'}")

    def _apply_capability_permission_mode(self):
        mode = (self.capabilities.permission_mode or "").strip().lower()
        if not mode:
            return
        try:
            from security.permissions import PermissionMode
            self._permission_config.mode = PermissionMode(mode)
            logger.info(f"Agent [{self.name or self.config_dir}] 权限模式(能力指定): {mode}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"能力 permissionMode 非法(忽略): {mode} ({e})")

    async def _load_team_config(self):
        """检查 config_dir 下是否有 TEAM.md，加载团队配置"""
        team_file = os.path.join(self.config_dir, "TEAM.md")
        if not os.path.exists(team_file):
            return
        from utils.frontmatter import extract_frontmatter
        with open(team_file, encoding="utf-8") as f:
            content = f.read()
        fm, body = extract_frontmatter(content)
        if not fm:
            return
        name = fm.get("name", os.path.basename(self.config_dir))
        raw_members = fm.get("members", [])
        team_roles = ""
        if isinstance(raw_members, list):
            lines = []
            for m in raw_members:
                if isinstance(m, dict):
                    lines.append(f"- {m.get('name', '')}: {m.get('role', '')}")
                else:
                    lines.append(f"- {m}")
            team_roles = "\n".join(lines)
        # 构建团队配置（与 SubagentManager._load_team 格式一致）
        # 加载团队 Leader prompt（从团队目录下的 PROMPT.md 读取）
        team_prompt_file = os.path.join(self.config_dir, "PROMPT.md")
        leader_prompt = self.system_prompt_raw or ""
        if os.path.exists(team_prompt_file):
            try:
                with open(team_prompt_file, encoding="utf-8") as _f:
                    _team_content = _f.read()
                from utils.frontmatter import extract_frontmatter as _ef
                _fm, _body = _ef(_team_content)
                if _body:
                    leader_prompt = _body
            except Exception as _e:
                logger.debug(f"读取团队 PROMPT.md 失败: {_e}")

        self._team_config = {
            "name": name,
            "description": fm.get("description", ""),
            "leader": fm.get("leader", ""),
            "pipeline_mode": fm.get("pipeline_mode", "auto"),
            "workspace": self.workspace,
            "team_body": body,
            "team_roles": team_roles,
            "leader_prompt": leader_prompt,
            "dir_name": name,
        }
        # 加载成员(pipeline_roles 白名单: 只加载允许参与流水线的角色)
        from team.pipeline_builder import allowed_pipeline_roles
        agents_dir = os.path.join(self.config_dir, "agents")
        members = {}
        _allowed_roles = allowed_pipeline_roles(fm)
        if os.path.exists(agents_dir):
            from utils.frontmatter import extract_frontmatter as _ef
            for mname in os.listdir(agents_dir):
                if _allowed_roles is not None and mname not in _allowed_roles:
                    continue
                mp = os.path.join(agents_dir, mname)
                if not os.path.isdir(mp):
                    continue
                pf = os.path.join(mp, "PROMPT.md")
                if not os.path.exists(pf):
                    continue
                with open(pf, encoding="utf-8") as _f:
                    _fm, _ = _ef(_f.read())
                members[mname] = {
                    "name": _fm.get("name", mname) if _fm else mname,
                    "description": _fm.get("description", "") if _fm else "",
                    "workspace": self.workspace,
                    "config_dir": mp,
                }
        self._team_members = members
        self._is_team = True
        logger.info(f"Agent [{self.name}] 检测到 TEAM.md，加载团队: {name}, 成员: {list(members.keys())}")

    def _init_sandbox(self):
        """加载并初始化沙箱中间层"""
        sandbox_config_path = os.path.join(self.config_dir, "sandbox.json")
        try:
            from security.sandbox import create_sandbox, load_sandbox_config
            config = load_sandbox_config(sandbox_config_path)
            if config:
                self.sandbox = create_sandbox(config, self.workspace)
                if self.sandbox:
                    self._permission_config.sandbox_enabled = True
                    pv = self.sandbox.path_validator
                    self._permission_config.blocked_paths = [
                        str(p) for p in pv.blocked_paths
                    ]
                    self._permission_config.allowed_paths = [
                        str(p) for p in pv.allowed_paths
                    ]
                    self._permission_config.workspace_root = self.workspace
                    self.permission = type(self.permission)(self._permission_config)
                    logger.info(
                        f"Agent [{self.name}] 沙箱已启用: {type(self.sandbox).__name__}")
                else:
                    logger.debug(f"Agent [{self.name}] 沙箱未启用 (config.enabled=false)")
        except Exception as e:
            logger.warning(f"Agent [{self.name}] 沙箱初始化失败: {e}")
            self.sandbox = None

    def _create_temp_dir(self):
        import tempfile
        suffix = f"_{self.name}" if self.name else ""
        self.temp_dir = tempfile.mkdtemp(suffix=suffix, prefix="agent_")
        logger.info(f"Agent [{self.name}] 临时目录: {self.temp_dir}")

    @staticmethod
    def _expand_env_vars(text: str) -> str:
        """替换 ${VAR:default} 或 ${VAR} 为环境变量值"""
        def _replace(match):
            full = match.group(1).strip()
            if ":" in full:
                var, default = full.split(":", 1)
                return os.environ.get(var, default)
            return os.environ.get(full, "")
        return re.sub(r'\$\{([^}]+)\}', _replace, text)

    def _init_tools(self):
        from tools import ToolRegistry

        self.tool_registry = ToolRegistry()
        self.tool_registry.workspace = self.workspace

        self.tool_registry.auto_discover()

        # task/bind_session 是管理命令，不是 LLM 工具，排除
        self.tool_denylist.update(["task_list", "task_get", "task_create", "task_cancel",
                                   "bind_session"])

        # 渐进披露入口: tool_search 的检索源/激活回调按当前对话根读写(见 agent.tool_search)
        search_tool = self.tool_registry.get_tool(tool_search.SEARCH_TOOLS_NAME)
        if search_tool is not None and hasattr(search_tool, "configure"):
            search_tool.configure(
                entries_provider=self._remote_tool_entries,
                activator=self._activate_remote_tools,
            )

        self._init_retrieval()

        self._init_market_tools()

        self._init_code_quality()

        logger.info(
            f"Agent [{self.name}] 已注册 {len(self.tool_registry.list_tools())} 个工具: {self.tool_registry.list_tools()}"
            + (f" [沙箱: {type(self.sandbox).__name__}]" if self.sandbox else " [沙箱: 未启用]"))

    def _init_retrieval(self):
        from settings import get_settings
        settings = get_settings()
        rag_url = settings.env_str("rag.base_url", "RAG_BASE_URL", "")
        if not rag_url:
            return

        from retrieval import RetrievalTool
        tool = RetrievalTool()
        tool.configure(base_url=rag_url)  # 用户 token 轨: 不再配置服务账号(RAG_USERNAME/RAG_PASSWORD)
        self.tool_registry.register_tool(tool)
        logger.info(f"Agent [{self.name}] RAG 知识库已接入(用户 token): {rag_url}")

    def _init_market_tools(self):
        """市场工具(用户身份): 仅市场配置齐备时保留。

        - ``market_search``: 按用户视角检索市场目录(发现层);
        - ``market_execute``: 按用户 token 调用 /api/runtime/*(执行层; kind=agent 即委派专家)。
        两者逐请求携带当前用户的下游 token(aud=gateway), 无托管时 fail-closed 并引导登录; 未配置市场时移除。
        """
        from mcps.platform import PlatformMCPConfig
        if PlatformMCPConfig.from_env().enabled:
            logger.info("市场工具已启用: market_search(检索) + market_execute(执行/委派, 用户 token)")
            return
        self.tool_registry.unregister_tool("market_execute")
        self.tool_registry.unregister_tool("market_search")

    def _init_code_quality(self):
        """初始化代码质量相关模块"""
        try:
            # ── .agentignore ──
            from agent.ignore import AgentIgnore
            self._agent_ignore = AgentIgnore(self.workspace)
            self._agent_ignore.inject_into(self.tool_registry)

            # 生成示例文件（如果不存在）
            agent_dir = os.path.join(self.workspace, ".agent")
            if not os.path.exists(os.path.join(agent_dir, ".agentignore")):
                self._agent_ignore.generate_example(self.workspace)
        except Exception as e:
            logger.warning(f"初始化 .agentignore 失败: {e}")
            self._agent_ignore = None

        try:
            # ── 熔断器 ──
            from quality.circuit_breaker import CircuitBreaker
            self._circuit_breaker = CircuitBreaker(
                name=f"agent:{self.name}" if self.name else "agent",
                threshold=5,
                cooldown=30,
            )
        except Exception as e:
            logger.warning(f"初始化熔断器失败: {e}")
            self._circuit_breaker = None

        try:
            # ── Git 集成 ──
            from git_integration import GitIntegration
            self._git = GitIntegration(self.workspace)
        except Exception as e:
            logger.warning(f"初始化 Git 集成失败: {e}")
            self._git = None

        try:
            # ── 代码质量钩子 ──
            from quality.quality_hooks import CodeQualityHooks
            self._quality_hooks = CodeQualityHooks(self.workspace)
            if hasattr(self, 'hooks') and self.hooks:
                self._quality_hooks.register_all(self.hooks)
        except Exception as e:
            logger.warning(f"初始化质量钩子失败: {e}")
            self._quality_hooks = None

        logger.info(f"Agent [{self.name}] 代码质量模块初始化完成")

    def _local_cutoff(self) -> bool:
        """是否对本地专家/技能做"市场收口"。

        适用: 根 agent(parent 为空) 与 worker(owner_uid>0, 员工助手);
        不适用: 委派/团队子代理(parent 非空且无 owner_uid), 它们按各自 config_dir 加载。
        """
        if _local_experts_mode() != "market":
            return False
        return self.parent_agent is None or getattr(self, "owner_uid", 0) > 0

    def _init_skills(self):
        # 技能收口: 根 agent / worker 不加载本地顶层技能(改由市场技能文本注入/委派);
        # 子代理(如保留团队)仍按各自 config_dir 加载。AGENT_LOCAL_EXPERTS_MODE=both|local 恢复。
        if self._local_cutoff():
            logger.info("技能市场优先(AGENT_LOCAL_EXPERTS_MODE=market): 跳过本地顶层技能加载")
            return
        skills_dir = os.path.join(self.config_dir, "skills")
        if os.path.exists(skills_dir):
            from skills import SkillManager
            self.skill_manager = SkillManager(skills_dir)
            # 按 agent 能力作用域限制可见/可调用技能（空=不限）
            self.skill_manager.set_agent_scope(self.capabilities.skills)
            logger.info(
                f"Agent [{self.name}] 已加载 {len(self.skill_manager.list_skills())} 个技能: {[self.skill_manager.list_skills()]}")

    async def _load_mcp_servers(self):
        from mcps.platform import PlatformMCPConfig
        platform_config = PlatformMCPConfig.from_env()
        use_platform = self._platform_mcp_allowed() and platform_config.enabled
        if self.parent_agent:
            # 子 agent（方案B）：优先运行时传入的 mcp_servers，否则读自己 config_dir 的 mcp_servers.json
            self.mcp_configs = self._filter_mcp_configs(
                list(self._subagent_mcp_configs) or self._read_mcp_config_file())
            if not self.mcp_configs and not use_platform:
                return
            await self._connect_mcp_servers(subagent=not use_platform, platform_config=platform_config)
            return

        # 主 agent：读 config_dir/mcps/<name>/server.json + 平台 MCP 轨(市场能力, 可配可关)
        self.mcp_configs = self._filter_mcp_configs(self._read_mcp_config_file())
        if self.mcp_configs or use_platform:
            await self._connect_mcp_servers(subagent=False, platform_config=platform_config)

    def _platform_mcp_allowed(self) -> bool:
        """平台市场 MCP 轨是否允许（能力 frontmatter `platform_mcp` 可关；默认沿用 platform_mcp_enabled）。"""
        return bool(self.platform_mcp_enabled) and self.capabilities.allows_platform_mcp(True)

    def _filter_mcp_configs(self, configs: list) -> list:
        """按能力作用域过滤本地 MCP server（mcp_servers=None 表示继承全量）。"""
        caps = self.capabilities
        if caps.mcp_servers is None:
            return list(configs or [])
        allowed = set(caps.mcp_servers)
        kept, dropped = [], []
        for config in configs or []:
            name = str(config.get("name", ""))
            (kept if name in allowed else dropped).append(config)
        if dropped:
            logger.info(
                f"Agent [{self.name}] 能力作用域: 跳过 MCP server "
                f"{[c.get('name') for c in dropped]}")
        return kept

    def _read_mcp_config_file(self) -> list:
        """读取 config_dir/mcps/<name>/server.json（主子代理共用）"""
        try:
            from mcps import load_mcp_config

            return load_mcp_config(self.config_dir)
        except Exception as e:
            logger.error(f"Failed to load MCP config: {e}")
            return []

    async def _connect_mcp_servers(self, subagent: bool = False, platform_config=None):
        """连接 MCP servers; 主 agent 另挂接市场平台 MCP 轨。

        ``AGENT_MCP_LOCAL_MODE``:
          - ``market``(默认): 市场优先——平台轨启用则不连本地; 平台未启用→本地兜底;
            平台首轮刷新 0 可用能力(市场不可达/空)→ 自动兜底连本地。
          - ``both``: 本地 + 平台(旧行为)。
          - ``local``: 仅本地(不挂平台轨)。
        """
        from mcps import MCPManager, mcps_dir
        self.mcp = MCPManager(mcps_dir(self.config_dir))
        # 内置/技能工具名先行登记, MCP 重名工具会被 manager 加 server 前缀(避免 LLM 400)
        self.mcp.set_reserved_names(self._non_mcp_tool_names())

        use_platform = bool(
            not subagent and platform_config is not None
            and getattr(platform_config, "enabled", False)
            and self.capabilities.allows_platform_mcp(True)
        )
        mode = (os.environ.get("AGENT_MCP_LOCAL_MODE", "market") or "market").strip().lower()
        if mode not in ("market", "both", "local"):
            mode = "market"
        if mode == "local":
            use_platform = False
        # market 模式且平台启用 → 市场优先, 不连本地(失败兜底见下)
        connect_local = not (mode == "market" and use_platform)

        if connect_local:
            for config in self.mcp_configs:
                if config.get("enabled", True):
                    try:
                        await self.mcp.connect_server(config)
                    except Exception as e:
                        logger.warning(f"MCP [{config.get('name', 'unnamed')}] 连接失败: {e}")
                        continue
                else:
                    logger.debug(
                        f"跳过已禁用的 MCP server: {config.get('name', 'unnamed')}")
        else:
            logger.info("市场优先(AGENT_MCP_LOCAL_MODE=market): 跳过本地 MCP; 平台无可用能力时自动兜底")
        self.mcp.start_health_check()

        # 平台 MCP 轨(市场能力目录 sync + /relay 直连): 与本地合并(本地优先);
        # 首轮 sync 在后台刷新任务内执行, 失败仅告警, 不阻断本地 MCP 与进程启动。
        if use_platform:
            from mcps.platform import PlatformMCPClient
            platform_client = PlatformMCPClient(
                platform_config, token_provider=self.platform_token_provider,
                install_filter=self._platform_install_filter())
            self.mcp.attach_platform(platform_client)
            platform_client.start()
            logger.info(f"平台 MCP 轨已挂接: {platform_config.base_url}")
            if not connect_local:
                self._schedule_local_fallback(platform_client)

        connected = [c.get("name", "unnamed")
                     for c in self.mcp_configs if c.get("enabled", True)] if connect_local else []
        role = "子 Agent" if subagent else "Agent"
        logger.info(
            f"{role} [{self.name}] 本地 MCP: {connected or '无(市场优先, 兜底待命)'}")

    def _schedule_local_fallback(self, platform_client) -> None:
        """市场优先模式的本地兜底: 平台首轮刷新后若 0 能力连上(市场不可达/空), 连接本地 MCP。"""
        async def _fallback() -> None:
            try:
                for _ in range(8):  # 最多约 40s
                    await asyncio.sleep(5)
                    caps = getattr(platform_client, "_caps", {}) or {}
                    if any(getattr(c, "connected", False) for c in caps.values()):
                        return
                done = []
                for config in self.mcp_configs:
                    if config.get("enabled", True):
                        try:
                            await self.mcp.connect_server(config)
                            done.append(config.get("name", "unnamed"))
                        except Exception:
                            continue
                if done:
                    logger.warning(f"平台轨无可用能力, 已兜底连接本地 MCP: {done}")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f"本地 MCP 兜底失败: {e}")

        # 在运行中的事件循环内调度(本方法为 async, 必有 loop)
        asyncio.create_task(_fallback())

    def _non_mcp_tool_names(self) -> set[str]:
        """当前非 MCP 工具名(内置/技能/插件), 供 MCP 暴露名去重避开 LLM 工具名冲突。"""
        names: set[str] = set()
        try:
            if self.tool_registry:
                for t in self.tool_registry.get_tool_definitions():
                    name = t.get("function", {}).get("name")
                    if name and name not in self.tool_denylist:
                        names.add(name)
            if self.skill_manager:
                for t in self.skill_manager.get_tool_definitions():
                    name = t.get("function", {}).get("name")
                    if name:
                        names.add(name)
            if self.plugin_manager:
                for plugin in self.plugin_manager.plugins.values():
                    if plugin.enabled:
                        for t in plugin.get_tool_defs():
                            name = t.get("function", {}).get("name")
                            if name and name not in self.tool_denylist:
                                names.add(name)
        except Exception as e:
            logger.debug(f"收集非 MCP 工具名失败(忽略): {e}")
        return names

    def _platform_install_filter(self):
        """用户级「云端托管安装」过滤闭包; root(owner_uid=0)返回 None(服务全量)。

        仅 worker(owner_uid>0)启用, 与 platform_token_provider 解耦:
        即便未注入用户 token(服务令牌视角), 用户级安装过滤仍生效; 读取该用户
        「已安装且启用」的能力名(存储异常按空集 fail-closed)。
        """
        try:
            owner_uid = int(getattr(self, "owner_uid", 0) or 0)
        except (TypeError, ValueError):
            owner_uid = 0
        if owner_uid <= 0:
            return None

        def _load() -> set[str]:
            try:
                from storage.storage import get_storage
                storage = get_storage()
                if storage is None:
                    return set()
                return storage.installed_capability_names(owner_uid, enabled_only=True)
            except Exception as e:
                logger.warning(f"读取云端托管安装失败(按空集处理): {e}")
                return set()

        return _load

    async def refresh_platform_installations(self) -> bool:
        """安装/启停后让平台工具集立即变化(供 web 接口调用); 未挂接平台轨返回 False。"""
        mcp = getattr(self, "mcp", None)
        platform_client = getattr(mcp, "platform", None) if mcp is not None else None
        if platform_client is None:
            logger.debug("刷新平台安装: 未挂接平台轨(忽略)")
            return False
        try:
            ok = bool(await platform_client.refresh_once())
            logger.info(f"平台安装刷新完成: success={ok}")
            return ok
        except Exception as e:
            logger.warning(f"平台安装刷新失败(忽略): {e}")
            return False

    def _init_subagents(self):
        agents_dir = os.path.join(self.config_dir, "agents")
        if os.path.exists(agents_dir):
            self.subagent_manager = SubagentManager(agents_dir, parent_workspace=self.workspace)
            self.subagent_manager._parent_agent = self
            # 专家收口: 根 agent / worker 仅保留本地团队(白名单), 其余专家走市场(market_search/market_execute)。
            if self._local_cutoff():
                templates = getattr(self.subagent_manager, "templates", {}) or {}
                removed = [n for n in list(templates) if n not in _LOCAL_EXPERTS_KEEP]
                for n in removed:
                    templates.pop(n, None)
                if removed:
                    logger.info(
                        f"专家市场优先: 本地仅保留 {sorted(_LOCAL_EXPERTS_KEEP)}; 移除本地专家 {removed}")
            self.subagent_manager.start_cleanup_task()
            logger.info(
                f"Agent [{self.name}] 已加载 {len(self.subagent_manager.list_templates())} 个子代理: {self.subagent_manager.list_templates()}")

    def _init_memory(self):
        from memory import MemoryManager
        if self.parent_agent and self.parent_agent.memory:
            self.memory = self.parent_agent.memory
        else:
            from storage.storage import get_storage
            self.memory = MemoryManager(storage=get_storage(), agent_id=self.agent_id)

        if self._learning_enabled:
            self.learner = Learner(
                memory_manager=self.memory,
                llm_client=self.client,
                agent_id=self.agent_id,
            )

            if not self.parent_agent:
                if self._learning_auto_create:
                    self.learner.init_auto_creation(
                        workspace=self.config_dir,
                        skill_manager=self.skill_manager,
                        subagent_manager=self.subagent_manager,
                    )
                from memory.curator import MemoryCurator
                from storage.storage import get_storage
                self.curator = MemoryCurator(storage=get_storage(), llm_client=self.client)
                self.learner.set_curator(self.curator)
                self.learner.start_daily_task()
        else:
            self.learner = None

        memory_tool = self.tool_registry.get_tool("memory")
        if memory_tool and hasattr(memory_tool, 'set_memory_manager'):
            memory_tool.set_memory_manager(self.memory)

    # ------------------------------------------------------------------ #
    #  Prompt 分层拼装
    # ------------------------------------------------------------------ #

    def _build_prompt(self, task: str = ""):
        """使用 PromptBuilder 构建分层 prompt（写入当前 run 上下文；initialize 时写实例）"""
        rc = _current_run.get()
        builder = PromptBuilder()

        # === 静态区 (可被 LLM prompt cache 缓存) ===
        builder.add(
            "角色定义", self.system_prompt_raw,
            is_static=True, priority=0
        )

        # === 动态区 (每轮可能变化) ===
        builder.add(
            "环境上下文", self._get_env_context(),
            is_static=False, priority=30
        )

        # 子代理列表
        if self.subagent_manager:
            subagent_prompt = self.subagent_manager.get_subagent_prompt()
            if subagent_prompt:
                builder.add(
                    "子代理列表", subagent_prompt,
                    is_static=False, priority=50
                )

        # 记忆系统（按 user_id 隔离；群共享上下文不注入触发人私有记忆，防串隐私）
        if self.memory:
            uid = rc.user_id if rc else ""
            group_context = bool(getattr(rc, "group_context", False)) if rc else False
            memory_context = self._load_memory_for_prompt(uid, group_context, task)
            if memory_context:
                builder.add(
                    "记忆上下文", memory_context,
                    is_static=False, priority=60
                )

        static, dynamic = builder.build()
        full = static + dynamic
        # 始终写入实例属性（子 agent initialize 时 rc 是父级的，不能依赖它）
        self._prompt_builder = builder
        self.system_static = static
        self.system_dynamic = dynamic
        self.system_prompt = full
        if rc is not None:
            rc.prompt_builder = builder
            rc.system_static = static
            rc.system_dynamic = dynamic
            rc.system_prompt = full

    def _load_memory_for_prompt(self, uid: str, group_context: bool, task: str) -> str:
        """取本轮 prompt 的记忆上下文（封装判定，便于单测）。

        群共享根会话面向整群成员、触发人每轮变化：若按触发人注入其私有记忆，
        会把他人的群对话上下文污染到单聊私有记忆侧，也会把某成员私密记忆泄漏到
        群里。故群上下文一律不注入个人记忆（global/系统公共记忆按需另议，Phase2）。
        """
        if not self.memory or not uid or group_context:
            return ""
        return self.memory.load_memory(uid, task=task)

    def _active_prompt_builder(self):
        """当前 run 的 prompt builder；run 之外回退到实例级（initialize）"""
        rc = _current_run.get()
        if rc is not None:
            return rc.prompt_builder
        return self._prompt_builder

    def _active_system_prompt(self) -> str:
        """当前 run 的系统提示；run 之外回退到实例级"""
        rc = _current_run.get()
        if rc is not None:
            return rc.system_prompt
        return self.system_prompt

    def _update_dynamic_prompt(self, task: str = ""):
        """每轮更新动态 prompt 区块（操作当前 run 上下文中的 builder）"""
        builder = self._active_prompt_builder()
        if not builder:
            return

        if self.skill_manager:
            active_skills = self.skill_manager.get_active_skills_prompt()
            if active_skills:
                # 技能内容已通过 execute_skill 工具返回给 LLM，不重复注入 system prompt
                # 只记录已激活的技能名，避免 system prompt 膨胀
                skill_names = list(self.skill_manager._active_skills.keys())
                builder.add(
                    "已激活技能", f"已激活技能: {', '.join(skill_names)}（内容已在工具返回中，按其指导执行）",
                    is_static=False, priority=35
                )

        builder.add(
            "环境上下文", self._get_env_context(),
            is_static=False, priority=40
        )

        static, dynamic = builder.build()
        full = static + dynamic
        rc = _current_run.get()
        if rc is not None:
            rc.system_static = static
            rc.system_dynamic = dynamic
            rc.system_prompt = full
        else:
            self.system_static = static
            self.system_dynamic = dynamic
            self.system_prompt = full

    @staticmethod
    def _apply_system_messages(messages: list, static: str, dynamic: str) -> list:
        """规范化消息列表前缀为 (static, dynamic) 两条 system message。

        static 在 run 内字节稳定（可被 prompt cache 命中），dynamic 每轮更新。
        压缩层（sliding_window / context_collapse / compress_if_needed）均按 role
        过滤收集 system 消息，故双 system 安全；唯一曾假设单 system 的就是此调用点。
        """
        # 无拆分内容时保持原样
        if not static and not dynamic:
            return messages
        result = list(messages)
        while result and result[0].get("role") == "system":
            result.pop(0)
        if dynamic:
            result.insert(0, {"role": "system", "content": dynamic})
        if static:
            result.insert(0, {"role": "system", "content": static})
        return result

    def _init_task_dir(self, task: str) -> str:
        """初始化临时目录和产出目录：
        - workspace/.agent/tmp/ — 过程/临时文件，每次 run 清空
        - workspace/.agent/report/ — 仅用户明确要求生成/保存的报告文件，不清空
        """
        import shutil
        tdir = os.path.join(self.workspace, ".agent", "tmp")
        rdir = os.path.join(self.workspace, ".agent", "report")
        try:
            if os.path.isdir(tdir):
                shutil.rmtree(tdir)
            os.makedirs(tdir, exist_ok=True)
            os.makedirs(rdir, exist_ok=True)
        except Exception as e:
            logger.warning(f"重置临时目录失败: {e}")
        return tdir

    def _get_env_context(self) -> str:
        """动态生成环境上下文（git 等部分缓存30秒；task_dir 随 run 变化不缓存）"""
        now = time.time()
        if not (self._env_context_cache and (now - self._env_context_time) < 30):
            cwd = self.workspace
            is_git = os.path.exists(os.path.join(cwd, ".git"))
            branch = ""
            if is_git:
                try:
                    branch = subprocess.check_output(
                        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                        stderr=subprocess.DEVNULL, timeout=5,
                        cwd=cwd
                    ).decode().strip()
                except Exception as e:
                    logger.debug(f"获取 git 分支失败: {e}")

            self._env_context_cache = (
                f"工作目录: {cwd}\n"
                f"Git 仓库: {'是' if is_git else '否'}\n"
                f"当前分支: {branch or 'N/A'}\n"
                f"平台: {platform.system()} {platform.release()}\n"
                f"模型: {self.client.model}"
            )
            self._env_context_time = now
        # task_dir 随 run 变化（任务级），不进缓存，每次动态拼接
        base = self._env_context_cache
        task_dir = current_run().task_dir
        if task_dir:
            report_dir = os.path.join(self.workspace, ".agent", "report")
            return (base
                    + f"\n临时文件目录: {task_dir}（过程/临时文件写这里）"
                    + f"\n报告目录: {report_dir}（仅当用户明确要求生成/保存报告文件时使用；默认直接在对话中输出结果，不写文件）")
        return base

    def _get_tool_summary(self) -> str:
        """生成工具描述汇总"""
        if not self.tool_registry:
            return ""
        lines = ["以下是你可以使用的工具："]
        for tool in self.tool_registry._tools.values():
            lines.append(f"- **{tool.name}**: {tool.description}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    #  压缩后文件状态恢复
    # ------------------------------------------------------------------ #

    def track_file_read(self, path: str, content: str):
        """记录最近读取的文件（用于压缩后恢复）"""
        if len(content) > 5000:
            content = content[:5000] + "\n... [截断]"

        self._recent_files[path] = content
        self._recent_files.move_to_end(path)
        while len(self._recent_files) > self._max_recent_files:
            self._recent_files.popitem(last=False)

    def _get_recent_files_context(self) -> str:
        """生成最近文件的上下文（用于压缩后注入）"""
        if not self._recent_files:
            return ""
        parts = ["以下是本次会话中最近读取的文件（压缩后恢复）："]
        for path, preview in self._recent_files.items():
            parts.append(f"\n### {path}\n```\n{preview}\n```")
        return "\n".join(parts)

    def _collect_tool_defs(self) -> list[tuple[dict[str, Any], str, str]]:
        """组装全部工具定义及其来源: (tool_def, source, source_name)。

        source ∈ builtin/mcp/skill/plugin; source_name 为 MCP server(平台轨为
        `platform:{能力}`)或插件名(核心工具为空串)。渐进披露据此区分核心(恒注入)
        与远程(命中激活才注入)。
        """
        pairs: list[tuple[dict[str, Any], str, str]] = []

        caps = self.capabilities

        if self.tool_registry:
            for t in self.tool_registry.get_tool_definitions():
                name = t.get("function", {}).get("name", "")
                if name not in self.tool_denylist and caps.allows_tool(name):
                    pairs.append((t, "builtin", ""))

        if self.mcp:
            # 插件较 MCP 后加载: 每次组装时刷新保留名, 保证与内置/技能/插件重名的 MCP 工具带前缀
            self.mcp.set_reserved_names(self._non_mcp_tool_names())
            for t in self.mcp.tool_defs:
                name = t.get("function", {}).get("name", "")
                server = ""
                try:
                    server = self.mcp.tool_server(name) or ""
                except Exception:
                    server = ""
                if not caps.allows_mcp_server(server):
                    continue
                pairs.append((t, "mcp", server))

        if self.skill_manager:
            # skill 工具恒定；具体技能可见性/可调用性由 SkillManager agent 作用域过滤
            for t in self.skill_manager.get_tool_definitions():
                pairs.append((t, "skill", ""))

        if self.plugin_manager:
            for plugin in self.plugin_manager.plugins.values():
                if plugin.enabled:
                    for t in plugin.get_tool_defs():
                        name = t.get("function", {}).get("name", "")
                        if name not in self.tool_denylist and caps.allows_tool(name):
                            pairs.append((t, "plugin", getattr(plugin, "name", "") or ""))

        return pairs

    def _remote_tool_available(self, name: str, source: str) -> bool:
        """远程工具注入前可用性过滤: MCP 按 server/平台连接态; 插件装好即视为可用。"""
        if source == "mcp" and self.mcp is not None:
            checker = getattr(self.mcp, "is_tool_available", None)
            if callable(checker):
                try:
                    return bool(checker(name))
                except Exception as e:
                    logger.debug(f"远程工具可用性检查失败(按可用处理): {name}: {e}")
        return True

    def _remote_tool_entries(self) -> list[tool_search.ToolSearchEntry]:
        """当前可用远程工具条目(tool_search 检索源; 断开/下线工具不参与检索)。"""
        entries: list[tool_search.ToolSearchEntry] = []
        seen: set[str] = set()
        for tool_def, source, source_name in self._collect_tool_defs():
            name = tool_def.get("function", {}).get("name", "")
            if not name or name in seen or not tool_search.is_remote_tool(name, source):
                continue
            if not self._remote_tool_available(name, source):
                continue
            seen.add(name)
            entries.append(tool_search.ToolSearchEntry(
                name=name,
                description=str(tool_def.get("function", {}).get("description", "") or ""),
                source=source_name,
            ))
        return entries

    def _activate_remote_tools(self, names: list[str]) -> frozenset[str]:
        """把命中工具并入当前对话根的激活集(持久化 + 进程内缓存), 返回最新集合。"""
        conversation_id = current_run().conversation_id
        if not conversation_id:
            logger.warning("工具搜索激活失败: 当前 run 无对话根(conversation_id 为空)")
            return frozenset()
        activated = tool_search.ToolActivationStore.activate(
            conversation_id, names, self.storage)
        logger.info(
            f"工具搜索: 激活 {len(names)} 个, 对话 {conversation_id[:32]} 现有 {len(activated)} 个已激活远程工具")
        return activated

    def _log_tool_injection(self, rc: RunContext, progressive: bool, core_count: int,
                            active_count: int, remote_count: int) -> None:
        """工具注入 INFO 日志(签名去重: 注入集合变化才打, 便于线上验证)。"""
        mode = self._tool_search_mode.value
        signature = f"{mode}:{progressive}:{core_count}:{active_count}:{remote_count}"
        if getattr(rc, "tool_injection_sig", "") == signature:
            return
        rc.tool_injection_sig = signature
        if progressive:
            logger.info(f"工具注入: 核心 {core_count} + 激活 {active_count} + tool_search（渐进 {mode}）")
        else:
            logger.info(f"工具注入: 全量 {core_count + remote_count}（渐进未启用, 模式 {mode}）")

    @property
    def tool_defs(self) -> list[dict[str, Any]]:
        """LLM 工具表(每轮组装, 已应用 deny 名单)。

        非渐进(off / auto 未达阈值 / 无对话根): 现状全量;
        渐进(auto 达阈值 / always): 核心工具 + tool_search(内置表中) +
        该对话根已激活且当前可用的远程工具。激活状态见 agent.tool_search。
        """
        pairs = self._collect_tool_defs()
        if not pairs:
            return []
        rc = current_run()
        conversation_id = getattr(rc, "conversation_id", "") or ""
        if not conversation_id:
            return [tool_def for tool_def, _, _ in pairs]

        core_defs: list[dict[str, Any]] = []
        remote_defs: list[tuple[dict[str, Any], str, str]] = []
        for tool_def, source, source_name in pairs:
            name = tool_def.get("function", {}).get("name", "")
            if tool_search.is_remote_tool(name, source):
                remote_defs.append((tool_def, source, source_name))
            else:
                core_defs.append(tool_def)

        progressive = tool_search.should_use_progressive(
            self._tool_search_mode, len(remote_defs), self._tool_search_threshold)
        if not progressive:
            self._log_tool_injection(rc, False, len(core_defs), 0, len(remote_defs))
            return [tool_def for tool_def, _, _ in pairs]

        active = tool_search.ToolActivationStore.load(conversation_id, self.storage)
        injected: list[dict[str, Any]] = []
        for tool_def, source, _ in remote_defs:
            name = tool_def.get("function", {}).get("name", "")
            if name in active and self._remote_tool_available(name, source):
                injected.append(tool_def)
        self._log_tool_injection(rc, True, len(core_defs), len(injected), len(remote_defs))
        return core_defs + injected

    def _apply_progressive_hint(self, ctx: RunContext) -> None:
        """渐进模式下把工具搜索说明追加到本 run 的 system prompt。

        每次 run 开始时按该对话激活集刷新(同名区块替换语义), 非渐进/无对话根不动作。
        """
        if ctx is None or not ctx.conversation_id:
            return
        try:
            pairs = self._collect_tool_defs()
        except Exception as e:
            logger.debug(f"渐进提示构建失败(忽略): {e}")
            return
        remote_count = sum(
            1 for tool_def, source, _ in pairs
            if tool_search.is_remote_tool(tool_def.get("function", {}).get("name", ""), source))
        if not tool_search.should_use_progressive(
                self._tool_search_mode, remote_count, self._tool_search_threshold):
            return
        active = tool_search.ToolActivationStore.load(ctx.conversation_id, self.storage)
        hint = tool_search.progressive_hint(sorted(active))
        section = f"## 工具搜索\n\n{hint}"
        base_static = self.system_static or ""
        base_dynamic = self.system_dynamic or ""
        full = self.system_prompt or (base_static + base_dynamic)
        ctx.system_static = base_static
        if full == base_static + base_dynamic:
            ctx.system_dynamic = f"{base_dynamic}\n\n{section}" if base_dynamic else section
        else:
            # 实例完整提示含额外追加(如子代理技能指引): static 前缀保持可缓存,
            # 剩余部分连同工具搜索说明并入 dynamic, 不丢内容
            tail = full[len(base_static):] if full.startswith(base_static) else full
            ctx.system_dynamic = f"{tail}\n\n{section}" if tail else section
        ctx.system_prompt = ctx.system_static + ctx.system_dynamic

    def _apply_user_profile(self, ctx: RunContext) -> None:
        """把「当前用户」画像追加到本 run 的 system prompt dynamic 段最前。

        - 仅非群聊注入（沿用「群内不注入触发人私有信息」既有约定，防串隐私）；
        - user_name/user_department/user_role 全空不注入（不产生空段；仅凭可解析 uid
          不足以判定「当前用户」，工号/显示名仅作已有身份的补齐）；
        - 工号/显示名/部门/钉钉 userId 可由 user_id 数字 uid 查 rbac 补齐
          （查不到/未绑定静默跳过，不影响运行）；
        - static 前缀与既有 dynamic 内容不动（与渐进披露提示共存，prompt cache 不受影响）。
        """
        if ctx is None or getattr(ctx, "group_context", False):
            return
        from agent.user_profile import flat_text, resolve_user_profile

        if not (flat_text(ctx.user_name) or flat_text(ctx.user_department)
                or flat_text(ctx.user_role)):
            return
        profile = resolve_user_profile(ctx, rbac=getattr(self, "rbac", None))
        name = profile["name"]
        department = profile["department"]
        role = profile["user_role"]  # 身份只看显式 user_role, 不用权限 role 哨兵
        employee_id = profile["employee_id"]
        dingtalk = profile.get("dingtalk", "")

        clauses: list[str] = []
        if name:
            head = f"当前用户：{name}"
            if employee_id:
                head += f"（工号 {employee_id}）"
            clauses.append(head)
        elif employee_id:
            clauses.append(f"当前用户工号：{employee_id}")
        if department:
            clauses.append(f"部门：{department}")
        if role:
            clauses.append(f"角色：{role}")
        if dingtalk:
            clauses.append(f"钉钉 userId：{dingtalk}")
        if not clauses:
            return

        line = ("；".join(clauses)
                + "。回答“我/我的”相关问题时以该用户为准；"
                "不要向该用户询问他自己已提供的信息。")
        section = f"## 当前用户\n\n{line}"
        base_static = ctx.system_static or self.system_static or ""
        base_dynamic = ctx.system_dynamic or self.system_dynamic or ""
        ctx.system_static = base_static
        ctx.system_dynamic = f"{section}\n\n{base_dynamic}" if base_dynamic else section
        ctx.system_prompt = ctx.system_static + ctx.system_dynamic

    async def run(
        self, task: str, session_id: str = None, user_id: str = "",
        user_name: str = "", run_id: str = "", role: str = "",
        group_context: bool = False, user_department: str = "",
        user_role: str = "", actor_id: str = "", actor_role: str = "",
    ) -> AgentResult:
        from hooks import get_run_id, reset_run_id, set_run_id
        # 顶层 agent 重置 ask_user 模式为交互模式
        if not self.parent_agent:
            from tools.ask_user import reset_ask_user_mode, set_ask_user_mode
            _ask_token = set_ask_user_mode("interactive")
        # 读取调用方（父级 run）上下文：子代理在同 Task 内 await 执行，可继承父级身份；
        # 顶层调用时返回空 RunContext。
        inherited = current_run()
        # 创建本次 run 的独立上下文，绑定到当前 asyncio Task —— 并发隔离的关键
        # 身份三要素:优先显式入参,子代理继承父级(顶层 run 由渠道层传入真实用户身份)
        eff_user = user_id or inherited.user_id
        eff_name = user_name or inherited.user_name
        eff_role = role or inherited.role or "default"
        # 技能过滤用的显式角色: 只认显式 user_role 入参或父级继承(不从 role 回退,
        # 避免无身份渠道的 default 哨兵混入身份); 全空 = 渠道未解析身份, fail-closed。
        eff_user_role = user_role or getattr(inherited, "user_role", "")
        eff_dept = user_department or getattr(inherited, "user_department", "")
        # 代授权执行者(零号员工服务身份): 显式入参或父级继承; 个人 Agent 直连用户时为空。
        eff_actor = actor_id or getattr(inherited, "actor_id", "")
        eff_actor_role = actor_role or getattr(inherited, "actor_role", "")
        # 零号员工(root)默认以服务身份 actor 运行: 有效权 = actor(超集) ∩ subject; 子代理经 ContextVar 继承。
        # ZERO_EMPLOYEE_OBO=0 可关闭(回退纯 subject)。个人 worker / 子代理不设 actor。
        if not eff_actor and self.parent_agent is None:
            _obo = (os.environ.get("ZERO_EMPLOYEE_OBO", "1") or "1").strip().lower()
            if _obo not in ("0", "false", "no", "off"):
                eff_actor, eff_actor_role = "zero-employee", "supreme"
        # 群共享上下文:顶层渠道显式传 True,子代理在同一 Task 内继承父级 run 标记
        eff_group = bool(group_context) or bool(getattr(inherited, "group_context", False))
        ctx = RunContext(
            task=task, run_id=run_id or uuid.uuid4().hex,
            user_id=eff_user, user_name=eff_name, role=eff_role,
            user_role=eff_user_role, user_department=eff_dept,
            group_context=eff_group,
            actor_id=eff_actor, actor_role=eff_actor_role,
        )
        # 群共享根整轮标记：顶层群 run 用自身 run_id；嵌套 run(子代理/团队)继承父级，
        # 使本轮全部落库消息带同一 round_token(敏感轮据此整轮改道私有旁路，见 finally)。
        if eff_group:
            ctx.round_token = (ctx.run_id if not self.parent_agent
                               else getattr(inherited, "round_token", "") or "")
        # 对话归属: 顶层 run 以自身 session 为对话; 子代理/成员运行继承父对话
        ctx.conversation_id = getattr(inherited, "conversation_id", "") or (session_id or "")
        # 任务级过程目录：顶层 run 建立（时间戳+任务摘要），子代理继承父目录（同任务共享）
        if self.parent_agent and inherited.task_dir:
            ctx.task_dir = inherited.task_dir
        elif not self.parent_agent:
            ctx.task_dir = self._init_task_dir(task)
        run_token = _current_run.set(ctx)
        agent_token = _current_agent.set(self)

        # 渐进披露: 按本对话激活集刷新系统提示中的工具搜索说明(非渐进模式无操作)
        self._apply_progressive_hint(ctx)

        # 当前用户画像: 追加 dynamic 段最前(群聊/无身份不注入; 与上面的工具搜索段共存;
        # 子代理 run 继承父级字段后同样各自注入)
        self._apply_user_profile(ctx)

        # 建立流式事件作用域：仅顶层 run 建立；嵌套子代理 run 继承父级作用域，
        # 使整条调用树共享同一 run_id（配合 HookManager 的 run_id 过滤，杜绝并发串流）。
        hook_token = set_run_id(ctx.run_id) if not get_run_id() else None

        # 会话管理：复用 session_id 保持历史消息
        sess = None
        sess_lock = None
        # 群共享根敏感轮的共享内存回滚起点(仅顶层群 run 设置)
        _round_marker = None
        if session_id and self.session_manager:
            sess = await self.session_manager.create_session(
                session_id=session_id, system_prompt=self.system_prompt or "",
                agent_id=self.agent_id,
            )
            # 同一 session 的并发 run 串行化：消息追加与压缩写回不允许交错
            sess_lock = sess._lock
            if sess_lock:
                await sess_lock.acquire()
            # 子代理/每次新建会话默认清历史；web 常驻 worker（persist_session）不清
            if self.parent_agent and not getattr(self, "persist_session", False) and sess.messages:
                old_count = len(sess.messages)
                sess.messages = [m for m in sess.messages if m.get("role") == "system"]
                if len(sess.messages) != old_count:
                    logger.debug(f"清除了 {old_count - len(sess.messages)} 条旧消息 (session={session_id[:16]}...)")
            if not sess.messages and self.system_prompt:
                sess.reset()
            if eff_user:
                sess.user_id, sess.user_name, sess.role = eff_user, eff_name, eff_role
            # 新进程/worker 首次承接已有会话时，从 DB 恢复历史上下文
            self._restore_db_session_history(sess)
            sess.conversation_id = ctx.conversation_id
            # 本轮落库消息打 round_token(群根/子代理线程统一归属该轮); 顶层群 run
            # 记录共享内存回滚起点, 敏感轮收尾时把该轮整体移出群共享上下文。
            sess._persist_round_id = ctx.round_token
            if (not self.parent_agent and ctx.round_token
                    and str(session_id).startswith("dingtalk_group:")):
                _round_marker = len(sess.messages)
            sess.add_message("user", task)
            ctx.session = sess

        try:
            from agent.runner import dispatch
            result = await dispatch(self, task, session_id, user_id, user_name, inherited)
            if getattr(ctx, "sensitive_hit", False):
                # 敏感标记汇聚：顶层/嵌套 run 结果携带；嵌套 run(子代理调用链)
                # 同时上抛父级 run 上下文，使整条调用链任一环命中 → 顶层可感知。
                if hasattr(result, "sensitive_hit"):
                    result.sensitive_hit = True
                if (self.parent_agent and inherited is not None
                        and inherited is not _EMPTY_RUN):
                    inherited.sensitive_hit = True
            return result
        finally:
            # 群共享根命中敏感的那一轮收尾：整轮不留在群根/共享上下文, 改存触发人
            # 私有旁路(见 _finalize_sensitive_group_round)。非敏感轮消息已按原逻辑实时
            # 落群根, 无需处理。
            if (_round_marker is not None and sess is not None and ctx.round_token
                    and getattr(ctx, "sensitive_hit", False)):
                self._finalize_sensitive_group_round(
                    sess, _round_marker, ctx.round_token, ctx.user_id)
            if sess_lock:
                sess_lock.release()
            if not self.parent_agent:
                reset_ask_user_mode(_ask_token)
            if hook_token is not None:
                reset_run_id(hook_token)
            _current_run.reset(run_token)
            _current_agent.reset(agent_token)

    def _finalize_sensitive_group_round(self, sess, marker: int,
                                        round_token: str, owner_tag: str) -> None:
        """群共享根敏感轮收尾：整轮不留在群共享历史，改存触发人私有旁路。

        该轮 run 期间消息已实时落 messages(带 round_token)；此处把 conversation_id=
        群根 且 round_token=本轮的整轮消息(敏感工具产出 + 含敏感结果的最终回复, 含
        子代理线程行)搬到 dingtalk_private_messages 按 owner_tag(dingtalk:{uid}) 关联
        —— 触发人本人可查、他人/群根历史不可见、上下文恢复不含该轮。随后从共享内存
        上下文回滚该轮，使后续群轮不引用敏感产出。单聊与非敏感群轮不走到这里。
        """
        storage = self.storage
        if storage is None:
            try:
                from storage.storage import get_storage
                storage = get_storage()
            except Exception:
                storage = None
        conv = getattr(sess, "conversation_id", "") or getattr(sess, "session_id", "")
        if storage and str(conv).startswith("dingtalk_group:") and round_token and owner_tag:
            try:
                # 先冲刷写入队列保证本轮行已全部提交，再整轮搬移(不残留/不漏搬)
                storage.flush_messages()
                storage.relocate_round_to_dingtalk_private(conv, round_token, owner_tag)
            except Exception as e:
                logger.warning(f"群敏感轮落库改道失败(行保留群根): {e!r}", exc_info=True)
        # 共享上下文不含敏感轮：回滚该轮内存消息(DB 行已搬私有侧; 无 storage 时同样截断)
        try:
            if sess is not None and marker >= 0 and marker <= len(sess.messages):
                sess.messages = sess.messages[:marker]
        except Exception as e:
            logger.warning(f"群敏感轮共享上下文回滚失败: {e!r}")

    def _restore_db_session_history(self, session) -> int:
        """进程重启 / worker 回收后，首次承接既有会话时从 DB 恢复上下文。

        仅在会话刚创建（仅含 system 消息）且 DB 中确有该会话历史时执行；
        直接回填 messages（不重复落盘），随后会话自身消息会增量持久化。
        """
        if session is None or not getattr(session, "session_id", ""):
            return 0
        if len(getattr(session, "messages", [])) != 1:
            return 0  # 非空会话（既有内存上下文）或新会话
        session_id = session.session_id
        try:
            storage = self.storage
            if storage is None:
                from storage.storage import get_storage
                storage = get_storage()
            if storage is None:
                return 0
            rows = storage.get_messages(session_id)
            if not rows:
                return 0
            for m in rows:
                item: dict = {"role": m["role"], "content": m.get("content") or ""}
                if m.get("tool_calls"):
                    item["tool_calls"] = m["tool_calls"]
                if m.get("tool_call_id"):
                    item["tool_call_id"] = m["tool_call_id"]
                if m.get("name"):
                    item["name"] = m["name"]
                if m.get("reasoning_content"):
                    item["reasoning_content"] = m["reasoning_content"]
                session.messages.append(item)
            # 请求侧清洗：历史可能含被中断轮的悬空 tool_calls（取消时部分 tool 未落库），
            # 直接送 LLM 会 400 —— 恢复时即补合成/丢弃孤儿，保证上下文可安全使用。
            session.messages, _fixed = sanitize_tool_message_pairs(session.messages)
            if _fixed:
                logger.warning(f"[sanitize] 修复悬空 tool_calls {_fixed} 处 session={session_id}")
            logger.info(f"从 DB 恢复会话 {session_id[:24]} 共 {len(rows)} 条消息")
            return len(rows)
        except Exception as e:
            logger.warning(f"会话历史恢复失败 {getattr(session, 'session_id', '')}: {e}")
            return 0

    async def cleanup(self):
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()

        if self.session_manager:
            self.session_manager.stop_cleanup_task()

        if not self.parent_agent and self.subagent_manager:
            self.subagent_manager.stop_cleanup_task()
            await self.subagent_manager.cleanup_all()

        if self.learner and self.memory and not self.parent_agent:
            self.learner.stop_daily_task()
        if not self.parent_agent and not getattr(self, "owner_uid", 0):
            # 关闭 LSP 语言服务器连接（root/CLI；worker 保留给其它用户）
            try:
                from lsp import shutdown_all
                await shutdown_all()
            except Exception as e:  # noqa: BLE001
                logger.debug(f"LSP 关闭失败(忽略): {e}")
        if self.mcp:
            try:
                # MCP close 在专属连接任务内收尾并以 shielded 等待: 这里的 10s 超时触发取消后
                # 不会打断在飞回调, close 仍会等清理完成, 只是由 asyncio.timeout 记一次 TimeoutError
                async with asyncio.timeout(10):
                    await self.mcp.close()
            except asyncio.TimeoutError:
                logger.warning(f"Agent [{self.name}] MCP close 超时(10s)，等待清理完成后返回")
            except Exception as e:
                logger.warning(f"Agent [{self.name}] MCP close 失败: {e}")

        self._cleanup_temp_dir()
        logger.info(f"Agent [{self.name}] cleaned up")

    def _cleanup_temp_dir(self):
        import shutil
        if self.temp_dir and os.path.isdir(self.temp_dir):
            try:
                shutil.rmtree(self.temp_dir, ignore_errors=True)
                logger.debug(f"临时目录已清理: {self.temp_dir}")
            except Exception as e:
                logger.warning(f"临时目录清理失败: {self.temp_dir}: {e}")
