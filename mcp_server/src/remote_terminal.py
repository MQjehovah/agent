"""
Terminal MCP Server - WebSocket Terminal
设备终端交互 MCP 服务 (rtty协议)

包含终端数据流解析器，支持：
- ANSI 转义序列过滤
- 命令回显分离
- 提示符识别
- 错误检测
"""
import os
import re
import json
import time
import logging
import asyncio
from typing import Optional, List, Dict, Any, Tuple
from dataclasses import dataclass, field
from enum import Enum
import websockets
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from rich.logging import RichHandler
from rich.console import Console

from env_guard import require_secret

console = Console(stderr=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler(console=console, rich_tracebacks=True, show_time=True, show_path=False)]
)

logger = logging.getLogger("terminal-mcp")

mcp = MCPServer("Terminal MCP Server")
_READ_ANNOTATIONS = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_SAFE_WRITE_ANNOTATIONS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
_WRITE_ANNOTATIONS = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

# ============================================================================
# 配置常量
# ============================================================================

WS_BASE_URL = os.getenv("WS_BASE_URL", "wss://dev.xzrobot.com:10000")
DEFAULT_USERNAME = os.getenv("TERM_USERNAME", "xzrobot")
# 设备登录口令由环境变量 TERM_PASSWORD 注入；改为**调用时**解析，保证缺密钥时服务仍可启动并列出工具，
# 真正连接设备时才报错（生产缺密钥/弱值仍在 require_secret 内拒绝）
def _default_password() -> str:
    return require_secret("TERM_PASSWORD", os.getenv("TERM_PASSWORD", "")) or ""

LoginErrorOffline = 0x01
LoginErrorBusy = 0x02


# ============================================================================
# 终端数据流解析器
# ============================================================================

class OutputType(Enum):
    """输出类型"""
    COMMAND_ECHO = "command_echo"      # 命令回显（用户输入）
    COMMAND_OUTPUT = "command_output"  # 命令输出
    PROMPT = "prompt"                  # 提示符
    CONTROL = "control"                # 控制序列
    ERROR = "error"                    # 错误信息
    UNKNOWN = "unknown"                # 未知


@dataclass
class ParsedOutput:
    """解析后的输出"""
    type: OutputType
    content: str
    raw: str = ""
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.type.value,
            "content": self.content,
            "raw": self.raw,
            "timestamp": self.timestamp
        }


@dataclass
class CommandResult:
    """命令执行结果"""
    command: str
    output: str
    success: bool = True
    error: str = ""
    raw_output: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "command": self.command,
            "output": self.output,
            "success": self.success,
            "error": self.error,
            "raw_output": self.raw_output
        }


class ANSIStripper:
    """ANSI 转义序列过滤器"""

    # ANSI 转义序列正则
    ANSI_PATTERN = re.compile(
        r'\x1B(?:'
        r'[\[(][0-9;:<=>?]*[ -/]*[@-~]'  # CSI: 参数可含 ? < = > 等私有标记, 末字节 0x40-0x7E
                                          # (原来只认 [0-9;]*[a-zA-Z], \x1b[?2004h 剥不掉)
        r'|\][^\x07\x1B]*(?:\x07|\x1B\\)'  # OSC: 整条到 BEL 或 ST(ESC \\) 为止
        r'|[()][AB012]'          # 字符集选择
        r'|[78]'                 # 保存/恢复光标
        r'|[DM]'                 # 删除行/移动光标
        r')|'
        r'\x07'                  # BEL
        r'|\x1B[=>]'             # 键盘模式
        r'|\r'                   # 回车
        r'|\x00'                 # 空字符
    )

    @classmethod
    def strip(cls, text: str) -> str:
        """移除 ANSI 转义序列"""
        return cls.ANSI_PATTERN.sub('', text)

    @classmethod
    def clean_for_display(cls, text: str) -> str:
        """清理文本用于显示"""
        # 移除 ANSI 序列
        text = cls.strip(text)
        # 移除控制字符
        text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', text)
        # 处理退格
        while '\x08' in text:
            text = text.replace('\x08', '')
        return text.strip()


# 提示符判定: 清洗后的文本是否以提示符结尾。
#   shell: $ # % >
#   登录流程: login: / Password: / passwd: —— 不认这三个, _auto_login 的三段
#   _receive_output(5.0) 会各等满 5 s (实测一次连接 11.8 s)。
_PROMPT_TAIL_RE = re.compile(r'(?:[@\$#%>]|login:|password:|passwd:)\s*$', re.IGNORECASE)


def ends_with_prompt(raw_text: str) -> bool:
    tail = ANSIStripper.clean_for_display(raw_text).rstrip()
    return bool(tail) and bool(_PROMPT_TAIL_RE.search(tail))


class TerminalParser:
    """终端数据流解析器"""

    # 常见提示符模式
    PROMPT_PATTERNS = [
        r'^\[[\w@\-]+\][\w\$#]\s*$',           # [user@host]$
        r'^[\w\-]+@[\w\-]+:~?[\/\w]*[\$#]\s*$', # user@host:~$
        r'^[\w\-]+[\$#]\s*$',                   # user$
        r'^root@[\w\-]+:.*[\$#]\s*$',           # root@host:#
        r'^\$\s*$',                              # $
        r'^#\s*$',                               # #
        r'^>\s*$',                               # >
        r'^.*[@\$#]\s*$',                        # 通用模式
        r'^.*(?:login|password|passwd):\s*$',    # 登录提示符 (2026-12-02)
    ]

    # 命令行编辑字符
    EDIT_CHARS = {'\x7f', '\x08', '\x1b'}  # DEL, BS, ESC

    def __init__(self, prompt_pattern: str = None):
        """
        初始化解析器

        Args:
            prompt_pattern: 自定义提示符正则模式
        """
        self.prompt_pattern = prompt_pattern
        self.buffer: List[str] = []
        self.last_command: str = ""
        self.pending_output: List[str] = []
        self._last_output_time: float = 0

    def _is_prompt(self, text: str) -> bool:
        """检查文本是否为提示符"""
        clean = ANSIStripper.clean_for_display(text).strip()

        if self.prompt_pattern:
            return bool(re.match(self.prompt_pattern, clean))

        for pattern in self.PROMPT_PATTERNS:
            if re.match(pattern, clean, re.MULTILINE):
                return True

        return False

    def _extract_command_echo(self, output: str, command: str) -> Tuple[str, str]:
        """
        从输出中分离命令回显

        Returns:
            (command_echo, remaining_output)
        """
        clean_output = ANSIStripper.clean_for_display(output)
        clean_command = command.strip()

        # 查找命令回显
        lines = clean_output.split('\n')
        echo_lines = []
        remaining_lines = []

        found_echo = False
        for line in lines:
            clean_line = line.strip()
            if not found_echo and clean_command in clean_line:
                # 检查是否是命令回显（通常命令在行首）
                if clean_line.startswith(clean_command) or clean_command in clean_line:
                    echo_lines.append(line)
                    found_echo = True
                    continue
            remaining_lines.append(line)

        return '\n'.join(echo_lines), '\n'.join(remaining_lines)

    def parse_chunk(self, chunk: str, expect_command: str = None) -> List[ParsedOutput]:
        """
        解析单个数据块

        Args:
            chunk: 原始数据块
            expect_command: 期望的命令（用于识别回显）

        Returns:
            解析后的输出列表
        """
        results = []

        # 处理控制消息
        if chunk.startswith('{') and chunk.endswith('}'):
            try:
                msg = json.loads(chunk)
                results.append(ParsedOutput(
                    type=OutputType.CONTROL,
                    content=json.dumps(msg),
                    raw=chunk
                ))
                return results
            except json.JSONDecodeError:
                pass

        # 清理 ANSI 序列用于分析
        clean = ANSIStripper.clean_for_display(chunk)

        # 按行分割
        lines = chunk.split('\n')

        for line in lines:
            if not line.strip():
                continue

            clean_line = ANSIStripper.clean_for_display(line)

            # 检查是否为提示符
            if self._is_prompt(clean_line):
                results.append(ParsedOutput(
                    type=OutputType.PROMPT,
                    content=clean_line.strip(),
                    raw=line
                ))
            # 检查是否为命令回显
            elif expect_command and expect_command.strip() in clean_line:
                results.append(ParsedOutput(
                    type=OutputType.COMMAND_ECHO,
                    content=clean_line.strip(),
                    raw=line
                ))
            # 检查是否为错误
            elif any(kw in clean_line.lower() for kw in ['error', 'failed', 'not found', 'permission denied', 'no such']):
                results.append(ParsedOutput(
                    type=OutputType.ERROR,
                    content=clean_line.strip(),
                    raw=line
                ))
            # 普通输出
            else:
                results.append(ParsedOutput(
                    type=OutputType.COMMAND_OUTPUT,
                    content=clean_line.strip(),
                    raw=line
                ))

        return results

    def parse_command_response(self, outputs: List[str], command: str) -> CommandResult:
        """
        解析完整的命令响应

        Args:
            outputs: 原始输出列表
            command: 执行的命令

        Returns:
            命令执行结果
        """
        # 合并所有输出
        full_output = ''.join(outputs)

        # 清理输出
        clean_output = ANSIStripper.clean_for_display(full_output)

        # 分行处理
        lines = clean_output.split('\n')

        # 过滤并分类
        result_lines = []
        prompt_found = False
        has_error = False
        error_msg = ""

        for line in lines:
            stripped = line.strip()

            # 跳过空行
            if not stripped:
                continue

            # 检查是否为提示符
            if self._is_prompt(stripped):
                prompt_found = True
                continue

            # 检查是否为命令回显
            if command.strip() in stripped and stripped.startswith(command.strip().split()[0]):
                continue

            # 检查错误
            if any(kw in stripped.lower() for kw in ['error:', 'failed:', 'not found', 'permission denied', 'no such file']):
                has_error = True
                error_msg = stripped

            result_lines.append(stripped)

        return CommandResult(
            command=command,
            output='\n'.join(result_lines),
            success=not has_error,
            error=error_msg,
            raw_output=outputs
        )


class InteractiveTerminalSession:
    """
    交互式终端会话管理器

    维护会话状态，支持命令-响应配对
    """

    def __init__(self, prompt_pattern: str = None):
        self.parser = TerminalParser(prompt_pattern)
        self.command_history: List[Dict[str, Any]] = []
        self.output_buffer: List[str] = []
        self._current_command: str = ""
        self._command_sent_time: float = 0

    def start_command(self, command: str):
        """
        记录开始执行命令

        Args:
            command: 要执行的命令
        """
        self._current_command = command
        self._command_sent_time = time.time()
        self.output_buffer = []

    def collect_output(self, output: str):
        """
        收集命令输出

        Args:
            output: 输出数据
        """
        self.output_buffer.append(output)

    def finish_command(self, timeout: float = 0.5) -> CommandResult:
        """
        完成命令执行，解析结果

        Args:
            timeout: 等待额外输出的超时时间

        Returns:
            命令执行结果
        """
        result = self.parser.parse_command_response(
            self.output_buffer,
            self._current_command
        )

        # 记录历史
        self.command_history.append({
            "command": self._current_command,
            "output": result.output,
            "success": result.success,
            "timestamp": self._command_sent_time
        })

        # 重置状态
        self._current_command = ""
        self.output_buffer = []

        return result

    def get_last_command_result(self) -> Optional[CommandResult]:
        """获取最后一条命令的结果"""
        if not self.command_history:
            return None

        last = self.command_history[-1]
        return CommandResult(
            command=last["command"],
            output=last["output"],
            success=last["success"]
        )

    def parse_streaming_output(self, chunk: str) -> List[ParsedOutput]:
        """
        解析流式输出

        Args:
            chunk: 数据块

        Returns:
            解析结果列表
        """
        return self.parser.parse_chunk(chunk, self._current_command)


def parse_terminal_output(
    outputs: List[str],
    command: str = None,
    strip_ansi: bool = True
) -> Dict[str, Any]:
    """
    便捷函数：解析终端输出

    Args:
        outputs: 原始输出列表
        command: 执行的命令（可选）
        strip_ansi: 是否移除 ANSI 序列

    Returns:
        解析结果字典
    """
    parser = TerminalParser()

    if command:
        result = parser.parse_command_response(outputs, command)
        return result.to_dict()

    # 没有命令信息，只做基本解析
    all_parsed = []
    for output in outputs:
        parsed = parser.parse_chunk(output)
        all_parsed.extend([p.to_dict() for p in parsed])

    return {
        "parsed": all_parsed,
        "raw": outputs
    }


# ============================================================================
# 终端会话管理
# ============================================================================

@dataclass
class TerminalSession:
    sn: str
    ws: Optional[websockets.WebSocketClientProtocol] = None
    sid: str = ""
    output_buffer: list = field(default_factory=list)
    is_connected: bool = False
    is_logged_in: bool = False      # 设备级 terminal 会话已建立 (websocket login 握手)
    login_ok: Optional[bool] = None  # OS 登录结果: True 成功 / False 失败 / None 未尝试(没配密码)
    cols: int = 80
    rows: int = 24
    unack: int = 0
    parser: TerminalParser = field(default_factory=TerminalParser)
    interactive: InteractiveTerminalSession = field(default_factory=InteractiveTerminalSession)

    # 并发安全: 用单一后台 reader 协程持续 recv 写入队列, 工具调用只从队列取,
    # 避免多个协程在同一 ws 上同时 recv 触发 websockets 的 "another coroutine is already running recv".
    rx_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    reader_task: Optional[asyncio.Task] = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # SESS_MGMT_V2: 会话生命周期与并发控制
    created_at: float = field(default_factory=time.time)   # 建连时间
    last_used: float = field(default_factory=time.time)    # 最近一次使用
    username: str = ""
    password: str = ""
    busy: bool = False                                     # 有命令在跑(空闲回收避开)
    cmd_lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # 同会话命令串行


sessions: dict[str, TerminalSession] = {}

# SESS_MGMT_V2: 空闲多久自动断开(秒); 0 = 不自动断开. 可用环境变量覆盖.
IDLE_CLOSE_SEC = float(os.environ.get("TERM_MCP_IDLE_SEC", "1800"))
JANITOR_INTERVAL = float(os.environ.get("TERM_MCP_JANITOR_SEC", "60"))
_janitor_task: Optional[asyncio.Task] = None


def _touch(session: TerminalSession) -> None:
    session.last_used = time.time()


async def _janitor_loop() -> None:
    """定期回收长时间未使用的会话, 释放 WebSocket 与后台 reader.

    跳过 busy / 持锁的会话, 避免把正在执行的命令掐断。
    """
    while True:
        try:
            await asyncio.sleep(JANITOR_INTERVAL)
        except asyncio.CancelledError:
            return
        if IDLE_CLOSE_SEC <= 0:
            continue
        now = time.time()
        for sn, s in list(sessions.items()):
            if s.busy or s.cmd_lock.locked():
                continue
            idle = now - s.last_used
            if idle <= IDLE_CLOSE_SEC:
                continue
            logger.info(f"空闲回收终端会话 {sn} (idle {idle:.0f}s > {IDLE_CLOSE_SEC:.0f}s)")
            try:
                await _disconnect_ws(sn)
            except Exception as e:
                logger.warning(f"空闲回收失败 {sn}: {e}")
            sessions.pop(sn, None)


def _ensure_janitor() -> None:
    global _janitor_task
    if IDLE_CLOSE_SEC <= 0:
        return
    if _janitor_task is None or _janitor_task.done():
        _janitor_task = asyncio.create_task(_janitor_loop())
        logger.info(f"会话空闲回收已启动: {IDLE_CLOSE_SEC:.0f}s / 每 {JANITOR_INTERVAL:.0f}s 扫一次")


# ============================================================================
# 内部函数
# ============================================================================

async def _reader_loop(session: TerminalSession):
    """单一后台 reader: 持续 recv, 把消息放入队列, 处理流控 ack.
    这是该 ws 连接上唯一的 recv 点, 彻底消除并发 recv 冲突."""
    try:
        while True:
            try:
                message = await session.ws.recv()
            except websockets.exceptions.ConnectionClosed:
                break
            except Exception:
                break

            if isinstance(message, str):
                await session.rx_queue.put(("control", message))
            else:
                session.unack += len(message)
                text = message.decode('utf-8', errors='replace')
                # LIVE_BUFFER: 缓冲区在这里就追加, 不再依赖 _receive_output 被调用,
                # 这样 wait_output:false + get_buffer 也能读到最新输出。
                session.output_buffer.append(text)
                if len(session.output_buffer) > 20000:
                    del session.output_buffer[:5000]
                await session.rx_queue.put(("output", text))
                if session.unack > 4 * 1024:
                    ack_msg = {"type": "ack", "ack": session.unack}
                    try:
                        async with session.write_lock:
                            await session.ws.send(json.dumps(ack_msg))
                        session.unack = 0
                    except Exception:
                        break
    except asyncio.CancelledError:
        pass
    finally:
        session.is_connected = False
        session.is_logged_in = False
        try:
            session.rx_queue.put_nowait(("error", "连接已断开"))
        except Exception:
            pass


async def _send_winsize(session: TerminalSession):
    msg = {"type": "winsize", "cols": session.cols, "rows": session.rows}
    async with session.write_lock:
        await session.ws.send(json.dumps(msg))
    logger.info(f"发送窗口大小: {session.cols}x{session.rows}")


async def _wait_login(session: TerminalSession, timeout: float = 10.0):
    try:
        kind, data = await asyncio.wait_for(session.rx_queue.get(), timeout=timeout)
        if kind == "control":
            msg = json.loads(data)
            if msg.get("type") == "login":
                if msg.get("err") == LoginErrorOffline:
                    session.is_connected = False
                    raise Exception("设备离线")
                elif msg.get("err") == LoginErrorBusy:
                    session.is_connected = False
                    raise Exception("会话已满")

                session.sid = msg.get("sid", "")
                session.is_logged_in = True
                logger.info(f"终端登录成功: {session.sn}, sid={session.sid}")

                await _send_winsize(session)
            else:
                raise Exception(f"未收到login消息: {msg}")
        else:
            raise Exception("未收到login消息（收到二进制数据）")
    except asyncio.TimeoutError:
        raise Exception("等待login超时")


async def _auto_login(session: TerminalSession, username: str, password: str, timeout: float = 5.0):
    logger.info(f"自动登录: {username}")

    outputs = await _receive_output(session.sn, timeout=timeout)

    login_prompt_found = False
    for o in outputs:
        if o["type"] == "output":
            text = o["data"].lower()
            if "login" in text or "username" in text or "user" in text:
                login_prompt_found = True
                break

    await _send_term_data(session, username + "\n")
    await asyncio.sleep(0.5)

    outputs = await _receive_output(session.sn, timeout=timeout)

    password_prompt_found = False
    for o in outputs:
        if o["type"] == "output":
            text = o["data"].lower()
            if "password" in text or "passwd" in text:
                password_prompt_found = True
                break

    await _send_term_data(session, password + "\n")
    await asyncio.sleep(1.0)

    outputs = await _receive_output(session.sn, timeout=timeout)

    login_success = False
    for o in outputs:
        if o["type"] == "output":
            text = o["data"]
            if "$" in text or "#" in text or "~" in text or "welcome" in text.lower():
                login_success = True
                break

    logger.info(f"登录结果: success={login_success}")
    return {"success": login_success, "outputs": outputs}


async def _connect_ws(sn: str, cols: int = 80, rows: int = 24, username: str = None, password: str = None) -> TerminalSession:
    if sn in sessions and sessions[sn].is_logged_in:
        s = sessions[sn]
        s.username = username or s.username
        s.password = password or s.password
        _touch(s)
        return s

    url = f"{WS_BASE_URL}/connect/{sn}"
    logger.info(f"连接终端: {url}")

    try:
        ws = await websockets.connect(
            url,
            ping_interval=20,
            ping_timeout=10,
            close_timeout=5
        )
        session = TerminalSession(sn=sn, ws=ws, is_connected=True, cols=cols, rows=rows,
                                  username=username or "", password=password or "")
        sessions[sn] = session

        # 启动后台 reader (登录前就绪, 后续所有 recv 都走队列)
        session.reader_task = asyncio.create_task(_reader_loop(session))

        await _wait_login(session)

        if not session.is_logged_in:
            raise Exception("登录失败")

        if username and password:
            result = await _auto_login(session, username, password)
            session.login_ok = bool(result.get("success"))

        return session
    except Exception as e:
        logger.error(f"终端连接失败: {e}")
        if sn in sessions:
            sessions[sn].is_connected = False
            if sessions[sn].reader_task and not sessions[sn].reader_task.done():
                sessions[sn].reader_task.cancel()
        raise


async def _disconnect_ws(sn: str):
    if sn in sessions:
        s = sessions[sn]
        # 先取消后台 reader, 避免其 recv 阻塞 close
        if s.reader_task and not s.reader_task.done():
            s.reader_task.cancel()
        if s.ws:
            try:
                await asyncio.wait_for(s.ws.close(), timeout=3)
            except Exception:
                pass
        s.is_connected = False
        s.is_logged_in = False
        s.ws = None
        logger.info(f"终端已断开: {sn}")


async def _send_term_data(session: TerminalSession, data: str):
    buf = bytearray([0]) + data.encode('utf-8')
    async with session.write_lock:
        await session.ws.send(bytes(buf))


async def _receive_output(sn: str, timeout: float = 2.0) -> list:
    if sn not in sessions or not sessions[sn].is_connected:
        return []

    session = sessions[sn]
    outputs = []
    acc_text = []          # PROMPT_EARLY_BREAK: 累积输出, 用于识别提示符

    while True:
        try:
            kind, data = await asyncio.wait_for(session.rx_queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            break

        if kind == "error":
            outputs.append({"type": "error", "data": data})
            break
        elif kind == "control":
            msg = json.loads(data)
            outputs.append({"type": "control", "data": msg})
            session.output_buffer.append(msg)

            if msg.get("type") == "sendfile":
                outputs.append({"type": "file_download", "name": msg.get("name")})
            elif msg.get("type") == "recvfile":
                outputs.append({"type": "file_upload_request"})
        elif kind == "output":
            outputs.append({"type": "output", "data": data})
            session.output_buffer.append(data)
            # PROMPT_EARLY_BREAK: 输出末尾出现提示符 (shell 或 login:/Password:) -> 立即返回,
            # 不再空等 timeout 秒静默期。
            acc_text.append(data)
            if len(acc_text) > 2:
                del acc_text[0]
            if ends_with_prompt("".join(acc_text)):
                break

    return outputs


# ============================================================================
# MCP 工具函数
# ============================================================================

@mcp.tool(annotations=_SAFE_WRITE_ANNOTATIONS)
async def connect_terminal(sn: str, cols: int = 80, rows: int = 24, username: str = DEFAULT_USERNAME, password: str = "", base_url: str = None):
    """连接设备终端并自动登录

    参数:
    - sn: 设备编码
    - cols: 终端列数（默认80）
    - rows: 终端行数（默认24）
    - username: 登录用户名（默认xzrobot）
    - password: 登录密码（默认取环境变量 TERM_PASSWORD）
    - base_url: WebSocket基础URL（可选，默认为 wss://dev.xzrobot.com:10000）
    """
    global WS_BASE_URL
    if base_url:
        WS_BASE_URL = base_url.rstrip("/")
    if not password:
        password = _default_password()

    _ensure_janitor()
    try:
        session = await _connect_ws(sn, cols, rows, username, password)
        _touch(session)
        base = {"sn": sn, "sid": session.sid, "cols": cols, "rows": rows, "username": username}
        if getattr(session, "login_ok", None) is False:
            # 2026-12-02: 不要再把"设备级会话建立"报成"登录成功" —— 命令会被打进登录框
            return dict(base, success=False,
                        error="自动登录失败（用户名或密码错误？）",
                        message="终端已连接，但自动登录失败")
        if getattr(session, "login_ok", None) is None:
            return dict(base, success=False,
                        error="未配置 TERM_PASSWORD",
                        message="终端已连接，但未配置 TERM_PASSWORD：未自动登录，设备停在登录提示符")
        return dict(base, success=True, message="终端连接并登录成功")
    except Exception as e:
        return {"success": False, "sn": sn, "error": str(e)}


@mcp.tool(annotations=_SAFE_WRITE_ANNOTATIONS)
async def disconnect_terminal(sn: str):
    """断开设备终端连接

    参数:
    - sn: 设备编码
    """
    if sn not in sessions:
        return {"success": True, "sn": sn, "message": "终端未连接"}

    await _disconnect_ws(sn)
    if sn in sessions:
        del sessions[sn]
    return {"success": True, "sn": sn, "message": "终端已断开"}


async def _send_command_inner(sn: str, command: str, wait_output: bool = True, timeout: float = 2.0, parse_output: bool = True):
    """发送命令到终端并解析响应

    参数:
    - sn: 设备编码
    - command: 要发送的命令（会自动添加换行符）
    - wait_output: 是否等待输出（默认True）
    - timeout: 等待输出的超时时间（秒，默认2.0）
    - parse_output: 是否解析输出结构（默认True）

    返回:
    - success: 是否成功
    - command: 发送的命令
    - output: 清理后的命令输出（已移除命令回显、提示符、ANSI序列）
    - raw_outputs: 原始输出列表
    - parsed: 解析后的结构化输出（当parse_output=True时）
    """
    if sn not in sessions or not sessions[sn].is_logged_in:
        return {"success": False, "error": "终端未连接，请先调用 connect_terminal"}

    try:
        session = sessions[sn]

        # 记录开始执行命令
        session.interactive.start_command(command)

        await _send_term_data(session, command + "\n")
        logger.info(f"发送命令: {command}")

        if wait_output:
            outputs = await _receive_output(sn, timeout)

            # 收集原始输出文本
            raw_texts = []
            for o in outputs:
                if o["type"] == "output":
                    raw_texts.append(o["data"])

            # 解析命令响应
            result = session.interactive.parser.parse_command_response(raw_texts, command)

            if parse_output:
                # 返回解析后的结构化输出
                return {
                    "success": True,
                    "sn": sn,
                    "command": command,
                    "output": result.output,
                    "command_success": result.success,
                    "error": result.error if not result.success else "",
                    "raw_outputs": raw_texts,
                    "parsed": {
                        "lines": result.output.split('\n') if result.output else [],
                        "line_count": len(result.output.split('\n')) if result.output else 0
                    }
                }
            else:
                # 返回简化输出
                return {
                    "success": True,
                    "sn": sn,
                    "command": command,
                    "output": result.output,
                    "raw_outputs": raw_texts
                }

        return {"success": True, "sn": sn, "command": command}
    except websockets.exceptions.ConnectionClosed:
        sessions[sn].is_connected = False
        sessions[sn].is_logged_in = False
        return {"success": False, "error": "连接已断开"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def send_raw(sn: str, data: str):
    """发送原始数据到终端（不添加换行符）

    参数:
    - sn: 设备编码
    - data: 原始数据字符串
    """
    if sn not in sessions or not sessions[sn].is_logged_in:
        return {"success": False, "error": "终端未连接"}

    try:
        session = sessions[sn]
        await _send_term_data(session, data)
        return {"success": True, "sn": sn, "data": data}
    except Exception as e:
        return {"success": False, "error": str(e)}


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def receive_output(sn: str, timeout: float = 2.0):
    """接收终端输出

    参数:
    - sn: 设备编码
    - timeout: 等待输出的超时时间（秒，默认2.0）
    """
    if sn not in sessions or not sessions[sn].is_connected:
        return {"success": False, "error": "终端未连接"}

    outputs = await _receive_output(sn, timeout)
    return {
        "success": True,
        "sn": sn,
        "outputs": outputs
    }


@mcp.tool(annotations=_SAFE_WRITE_ANNOTATIONS)
async def resize_terminal(sn: str, cols: int, rows: int):
    """调整终端窗口大小

    参数:
    - sn: 设备编码
    - cols: 列数
    - rows: 行数
    """
    if sn not in sessions or not sessions[sn].is_logged_in:
        return {"success": False, "error": "终端未连接"}

    session = sessions[sn]
    session.cols = cols
    session.rows = rows
    await _send_winsize(session)
    return {"success": True, "sn": sn, "cols": cols, "rows": rows}


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_session_status(sn: str = None):
    """获取终端会话状态

    参数:
    - sn: 设备编码（可选，不传则返回所有会话）
    """
    # sessions 由事件循环上的 reader/工具协程维护; 改 async 保证在 loop 线程读快照,
    # 避免 worker 线程遍历过程中与 loop 上的增删并发.
    if sn:
        if sn in sessions:
            session = sessions[sn]
            return {
                "sn": sn,
                "sid": session.sid,
                "is_connected": session.is_connected,
                "is_logged_in": session.is_logged_in,
                "cols": session.cols,
                "rows": session.rows,
                "buffer_size": len(session.output_buffer)
            }
        return {"sn": sn, "is_connected": False, "is_logged_in": False}

    all_sessions = []
    for ssn, session in sessions.items():
        all_sessions.append({
            "sn": ssn,
            "sid": session.sid,
            "is_connected": session.is_connected,
            "is_logged_in": session.is_logged_in,
            "cols": session.cols,
            "rows": session.rows,
            "buffer_size": len(session.output_buffer)
        })
    return {"sessions": all_sessions}


@mcp.tool(annotations=_SAFE_WRITE_ANNOTATIONS)
async def clear_buffer(sn: str):
    """清空终端输出缓冲区

    参数:
    - sn: 设备编码
    """
    # output_buffer/unack 会被 reader 协程写; 改 async 与 loop 串行化.
    if sn in sessions:
        sessions[sn].output_buffer = []
        sessions[sn].unack = 0
        return {"success": True, "sn": sn, "message": "缓冲区已清空"}
    return {"success": False, "error": "会话不存在"}


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_buffer(sn: str, lines: int = 100):
    """获取终端输出缓冲区内容

    参数:
    - sn: 设备编码
    - lines: 获取最后N行（默认100）
    """
    # output_buffer 会被 reader 协程追加; 改 async 保证读到的切片一致.
    if sn not in sessions:
        return {"success": False, "error": "会话不存在"}

    session = sessions[sn]
    buffer = session.output_buffer[-lines:] if lines > 0 else session.output_buffer

    return {
        "success": True,
        "sn": sn,
        "total_lines": len(session.output_buffer),
        "returned_lines": len(buffer),
        "buffer": buffer
    }


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def interactive_session(sn: str, commands: list, delay: float = 0.5, parse_outputs: bool = True):
    """交互式会话 - 发送多个命令并收集解析后的输出

    参数:
    - sn: 设备编码
    - commands: 命令列表
    - delay: 命令之间的延迟（秒，默认0.5）
    - parse_outputs: 是否解析输出结构（默认True）

    返回:
    - success: 整体是否成功
    - results: 每条命令的执行结果列表，包含:
        - command: 命令
        - output: 清理后的输出
        - success: 命令是否成功
        - error: 错误信息（如有）
    """
    if sn not in sessions or not sessions[sn].is_logged_in:
        return {"success": False, "error": "终端未连接，请先调用 connect_terminal"}

    results = []
    session = sessions[sn]

    for cmd in commands:
        try:
            session.interactive.start_command(cmd)
            await _send_term_data(session, cmd + "\n")
            logger.info(f"发送命令: {cmd}")
            await asyncio.sleep(delay)
            outputs = await _receive_output(sn, timeout=1.0)

            raw_texts = [o["data"] for o in outputs if o["type"] == "output"]

            if parse_outputs:
                result = session.interactive.parser.parse_command_response(raw_texts, cmd)
                results.append({
                    "command": cmd,
                    "output": result.output,
                    "success": result.success,
                    "error": result.error if not result.success else ""
                })
            else:
                results.append({
                    "command": cmd,
                    "output": '\n'.join(raw_texts),
                    "success": True
                })
        except Exception as e:
            results.append({
                "command": cmd,
                "output": "",
                "success": False,
                "error": str(e)
            })

    return {
        "success": True,
        "sn": sn,
        "total_commands": len(commands),
        "results": results
    }


@mcp.tool(annotations=_SAFE_WRITE_ANNOTATIONS)
async def set_ws_base_url(base_url: str):
    """设置WebSocket基础URL

    参数:
    - base_url: 基础URL，如 wss://dev.xzrobot.com:10000
    """
    # WS_BASE_URL 由 connect_terminal(loop 线程) 读取; 改 async 避免跨线程写全局.
    global WS_BASE_URL
    WS_BASE_URL = base_url.rstrip("/")
    logger.info(f"WebSocket基础URL已设置: {WS_BASE_URL}")
    return {"success": True, "base_url": WS_BASE_URL}


@mcp.tool(annotations=_READ_ANNOTATIONS)
def strip_ansi(text: str):
    """移除文本中的ANSI转义序列

    参数:
    - text: 包含ANSI序列的文本

    返回:
    - 清理后的纯文本
    """
    cleaned = ANSIStripper.clean_for_display(text)
    return {
        "success": True,
        "original_length": len(text),
        "cleaned_length": len(cleaned),
        "cleaned_text": cleaned
    }


@mcp.tool(annotations=_READ_ANNOTATIONS)
def parse_output(outputs: list, command: str = None):
    """解析终端输出列表

    参数:
    - outputs: 终端输出字符串列表
    - command: 相关命令（可选，用于分离命令回显）

    返回:
    - 解析后的结构化输出
    """
    result = parse_terminal_output(outputs, command)
    return {
        "success": True,
        "result": result
    }


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def execute_with_retry(sn: str, command: str, max_retries: int = 3, retry_delay: float = 1.0, timeout: float = 3.0):
    """执行命令并支持失败重试

    参数:
    - sn: 设备编码
    - command: 要执行的命令
    - max_retries: 最大重试次数（默认3）
    - retry_delay: 重试延迟（秒，默认1.0）
    - timeout: 每次执行的超时时间（秒，默认3.0）

    返回:
    - 命令执行结果
    """
    if sn not in sessions or not sessions[sn].is_logged_in:
        return {"success": False, "error": "终端未连接，请先调用 connect_terminal"}

    session = sessions[sn]
    last_error = None

    for attempt in range(max_retries):
        try:
            session.interactive.start_command(command)
            await _send_term_data(session, command + "\n")
            logger.info(f"发送命令 (尝试 {attempt + 1}/{max_retries}): {command}")

            await asyncio.sleep(0.5)
            outputs = await _receive_output(sn, timeout)

            raw_texts = [o["data"] for o in outputs if o["type"] == "output"]
            result = session.interactive.parser.parse_command_response(raw_texts, command)

            if result.success or attempt == max_retries - 1:
                return {
                    "success": True,
                    "sn": sn,
                    "command": command,
                    "output": result.output,
                    "command_success": result.success,
                    "error": result.error if not result.success else "",
                    "attempts": attempt + 1,
                    "raw_outputs": raw_texts
                }

            # 命令执行失败，准备重试
            logger.warning(f"命令执行失败，准备重试: {result.error}")
            await asyncio.sleep(retry_delay)

        except Exception as e:
            last_error = str(e)
            logger.error(f"命令执行异常 (尝试 {attempt + 1}): {e}")
            if attempt < max_retries - 1:
                await asyncio.sleep(retry_delay)

    return {
        "success": False,
        "sn": sn,
        "command": command,
        "error": last_error or "命令执行失败",
        "attempts": max_retries
    }


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def wait_for_prompt(sn: str, timeout: float = 5.0):
    """等待终端提示符出现

    参数:
    - sn: 设备编码
    - timeout: 超时时间（秒，默认5.0）

    返回:
    - 是否成功等到提示符
    """
    if sn not in sessions or not sessions[sn].is_connected:
        return {"success": False, "error": "终端未连接"}

    session = sessions[sn]
    start_time = time.time()

    while time.time() - start_time < timeout:
        try:
            outputs = await _receive_output(sn, timeout=1.0)
            for o in outputs:
                if o["type"] == "output":
                    clean = ANSIStripper.clean_for_display(o["data"])
                    if session.parser._is_prompt(clean):
                        return {
                            "success": True,
                            "sn": sn,
                            "prompt": clean.strip()
                        }
        except Exception as e:
            logger.error(f"等待提示符异常: {e}")

    return {"success": False, "error": "等待提示符超时"}


# ============================================================================
# SESS_MGMT_V2: 对外工具（串行化 + 会话列表）
# ============================================================================

@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def send_command(sn: str, command: str, wait_output: bool = True, timeout: float = 2.0, parse_output: bool = True):
    """发送命令到终端并解析响应

    参数:
    - sn: 设备编码
    - command: 要发送的命令（自动加换行）
    - wait_output: 是否等待输出（False = 发完立即返回, 用 get_buffer 读结果）
    - timeout: 等待输出的**上限**（秒）。输出尾部出现 shell 提示符会立即返回,
               不再等满 timeout
    - parse_output: 是否返回结构化输出

    说明: 同一设备的命令**串行执行**(每会话一把锁), 不会互相插队;
    若上一条命令还在跑, 本次调用会排在它后面。
    """
    s = sessions.get(sn)
    if s is None or not s.is_logged_in:
        return {"success": False, "error": "终端未连接，请先调用 connect_terminal"}
    _touch(s)
    s.busy = True
    try:
        async with s.cmd_lock:
            return await _send_command_inner(sn, command, wait_output, timeout, parse_output)
    except Exception as e:
        logger.error(f"send_command 异常: {e}")
        return {"success": False, "sn": sn, "error": f"send_command 异常: {e}"}
    finally:
        s.busy = False
        _touch(s)


@mcp.tool(annotations=_SAFE_WRITE_ANNOTATIONS)
async def list_sessions():
    """列出当前所有终端会话及其状态（用于排障/确认复用）"""
    now = time.time()
    out = []
    for sn, s in sessions.items():
        out.append({
            "sn": sn,
            "sid": s.sid,
            "connected": s.is_connected,
            "logged_in": s.is_logged_in,
            "cols": s.cols,
            "rows": s.rows,
            "uptime_s": round(now - s.created_at, 1),
            "idle_s": round(now - s.last_used, 1),
            "busy": s.busy,
            "buffer_lines": len(s.output_buffer),
            "idle_close_s": IDLE_CLOSE_SEC,
        })
    return {"success": True, "count": len(out), "sessions": out}


if __name__ == "__main__":
    logger.info("启动 Terminal MCP Server")
    mcp.run()