import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from plugins.dingtalk import AgentChatbotHandler, DingTalkPlugin, reauth_login_url  # noqa: E402
from web import sso_tokens  # noqa: E402


def _handler():
    plugin = DingTalkPlugin(config_path="/nonexistent/dingtalk.json")
    handler = AgentChatbotHandler(plugin)
    sent = []
    handler.reply_text = lambda content, message, msgtype="markdown": sent.append(content)
    return handler, sent


def test_dingtalk_reauth_prompt_once_with_login_link(monkeypatch):
    handler, sent = _handler()
    monkeypatch.setattr(sso_tokens, "get_downstream_token", lambda uid, audience="": "")

    asyncio.run(handler._maybe_notify_reauth(7, object()))
    asyncio.run(handler._maybe_notify_reauth(7, object()))

    assert len(sent) == 1
    assert "重新登录" in sent[0]
    assert "/agent/api/auth/sso/start" in sent[0]


def test_dingtalk_reauth_prompt_skipped_when_token_ok(monkeypatch):
    handler, sent = _handler()
    monkeypatch.setattr(sso_tokens, "get_downstream_token", lambda uid, audience="": "tok")
    asyncio.run(handler._maybe_notify_reauth(7, object()))
    assert sent == []


def test_reauth_login_url_follows_sso_redirect_origin(monkeypatch):
    monkeypatch.delenv("DINGTALK_REAUTH_URL", raising=False)
    monkeypatch.setenv(
        "SSO_REDIRECT_URI", "https://ai.rosiwit.com/agent/api/auth/sso/callback")
    assert reauth_login_url() == "https://ai.rosiwit.com/agent/api/auth/sso/start"
