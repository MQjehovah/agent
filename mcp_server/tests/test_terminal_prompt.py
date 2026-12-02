# tests/test_terminal_prompt.py
#
# 2026-12-02 现场: terminal MCP 每条命令等满 timeout (echo 实测 2027/2129 ms, 默认 2.0s)。
# 根因之二 (配好 TERM_PASSWORD 之后仍会咬人):
#   1) ANSI 正则不认私有参数序列: \x1b[?2004h (bash>=5.1 每次出提示符后发的 bracketed-paste)
#      剥不掉 -> 清洗后尾巴是 "...$ [?2004h" -> 提示符判定失败;
#      OSC 标题序列也剥不干净 (只吃掉 \x1b]0;第1个字母, 剩下 "ser@host: ~")。
#   2) login:/Password: 不被当作提示符 -> _auto_login 三段 _receive_output(5.0) 各等满 5s
#      (实测一次连接 11.8 s)。
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import remote_terminal as rt  # noqa: E402


# ---------------------------------------------------------------- ANSI 剥离


class TestAnsiStrip:
    def test_bracketed_paste_is_stripped(self):
        # bash >= 5.1 (Ubuntu 22.04+) 每次出提示符后发
        assert rt.ANSIStripper.strip("\x1b[?2004h") == ""
        assert rt.ANSIStripper.strip("\x1b[?2004l") == ""

    def test_other_private_markers(self):
        for seq in ("\x1b[>0c", "\x1b[=15;1u", "\x1b[<0;1;2M", "\x1b[?25l"):
            assert rt.ANSIStripper.strip(seq) == "", repr(seq)

    def test_plain_csi_still_stripped(self):
        assert rt.ANSIStripper.strip("\x1b[0;32mhi\x1b[0m\x1b[K") == "hi"

    def test_osc_title_fully_stripped(self):
        # BEL 结尾 与 ST(ESC \) 结尾都要整条吃掉; 旧实现把 "ser@host: ~" 留在正文里
        assert rt.ANSIStripper.strip("\x1b]0;user@host: ~\x07$ ") == "$ "
        assert rt.ANSIStripper.strip("\x1b]0;title\x1b\\$ ") == "$ "

    def test_prompt_survives_bracketed_paste(self):
        assert rt.ANSIStripper.strip("xzrobot@xzrobot:~$ \x1b[?2004h") == "xzrobot@xzrobot:~$ "


# ---------------------------------------------------------------- 提示符判定


class TestEndsWithPrompt:
    def test_shell_prompt(self):
        assert rt.ends_with_prompt("hi\r\nxzrobot@xzrobot:~$ ")
        assert rt.ends_with_prompt("[root@host ~]# ")

    def test_login_prompts(self):
        assert rt.ends_with_prompt("xzrobot login: ")
        assert rt.ends_with_prompt("Password: ")
        assert rt.ends_with_prompt("passwd: ")

    def test_bracketed_paste_after_prompt(self):
        assert rt.ends_with_prompt("xzrobot@xzrobot:~$ \x1b[?2004h")

    def test_plain_output_is_not_prompt(self):
        assert not rt.ends_with_prompt("hi\r\n")
        assert not rt.ends_with_prompt("")
        assert not rt.ends_with_prompt("\r\n")


# ---------------------------------------------------------------- connect 诚实报告


class _FakeSession:
    def __init__(self, login_ok):
        self.sid = "fake"
        self.cols = 80
        self.rows = 24
        self.last_used = 0.0
        self.login_ok = login_ok


def _stub_connect(monkeypatch, login_ok):
    async def fake_connect(*args, **kwargs):
        return _FakeSession(login_ok)

    monkeypatch.setattr(rt, "_connect_ws", fake_connect)


def test_connect_reports_missing_password(monkeypatch):
    _stub_connect(monkeypatch, None)  # 没有密码 -> 跳过自动登录
    res = asyncio.run(rt.connect_terminal("14003TEST"))
    assert res["success"] is False
    assert "TERM_PASSWORD" in res["message"] or "TERM_PASSWORD" in res.get("error", "")


def test_connect_reports_failed_autologin(monkeypatch):
    _stub_connect(monkeypatch, False)  # 用户名/密码错
    res = asyncio.run(rt.connect_terminal("14003TEST"))
    assert res["success"] is False


def test_connect_reports_success(monkeypatch):
    _stub_connect(monkeypatch, True)
    res = asyncio.run(rt.connect_terminal("14003TEST"))
    assert res["success"] is True
