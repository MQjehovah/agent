"""web OBO fail-closed 入口(sso_tokens.require_user_token)与工具公共解析单测。

覆盖:
- 无托管 token → 抛 UserTokenUnavailable, 文案为统一引导(USER_TOKEN_HINT);
- 有托管 token(mock get_downstream_token) → 原样返回;
- tools.user_token.resolve_user_token_or_hint: uid 解析 + audience 恒为 gateway,
  无托管/意外异常一律 fail-closed 返回引导文案。
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

import pytest  # noqa: E402

from agent.core import RunContext, _current_run  # noqa: E402
from tools import user_token  # noqa: E402
from web import sso_auth, sso_tokens  # noqa: E402


class _FakeStorage:
    def __init__(self):
        self.rows: dict[int, dict] = {}

    def save_sso_tokens(self, uid, id_token, refresh_token, id_expires_at, client_id="agent"):
        self.rows[uid] = {"user_id": uid, "id_token": id_token, "refresh_token": refresh_token,
                          "id_expires_at": id_expires_at, "client_id": client_id}

    def get_sso_tokens(self, uid):
        return self.rows.get(uid)

    def delete_sso_tokens(self, uid):
        self.rows.pop(uid, None)


@pytest.fixture(autouse=True)
def _fakes(monkeypatch):
    store = _FakeStorage()
    monkeypatch.setattr(sso_tokens, "_storage", lambda: store)
    monkeypatch.setattr(sso_tokens, "_cache", {})
    monkeypatch.setattr(sso_auth, "sso_downstream_audience", lambda: "gateway")
    return store


def test_require_user_token_raises_with_login_hint_when_unhosted(_fakes):
    with pytest.raises(sso_tokens.UserTokenUnavailable) as ei:
        sso_tokens.require_user_token(7)
    assert str(ei.value) == sso_tokens.USER_TOKEN_HINT


def test_require_user_token_returns_hosted_token(monkeypatch):
    calls: list[tuple[int, str]] = []
    monkeypatch.setattr(sso_tokens, "get_downstream_token",
                        lambda uid, audience="": calls.append((uid, audience)) or "tok-1")
    assert sso_tokens.require_user_token(7, "gateway") == "tok-1"
    assert calls == [(7, "gateway")]


# ---- tools.user_token.resolve_user_token_or_hint(工具侧公共解析) ----


def _in_run_ctx(user_id: str, func):
    rc = RunContext(user_id=user_id, role="default")
    token = _current_run.set(rc)
    try:
        return func()
    finally:
        _current_run.reset(token)


def test_resolve_user_token_parses_uid_and_keeps_gateway_audience(monkeypatch):
    """防回归: 必须按 tag 数字 uid 调用, 默认 audience 为 gateway。"""
    calls: list[tuple[int, str]] = []

    def fake_require(uid, audience=""):
        calls.append((uid, audience))
        return "tok-7"

    monkeypatch.setattr(sso_tokens, "require_user_token", fake_require)
    assert _in_run_ctx("web:7", user_token.resolve_user_token_or_hint) == ("tok-7", None)
    assert calls == [(7, "gateway")]


def test_resolve_user_token_market_audience(monkeypatch):
    """市场工具显式传 audience=market, 由市场换成自己的身份。"""
    calls: list[tuple[int, str]] = []

    def fake_require(uid, audience=""):
        calls.append((uid, audience))
        return "tok-m"

    monkeypatch.setattr(sso_tokens, "require_user_token", fake_require)
    assert _in_run_ctx(
        "web:7", lambda: user_token.resolve_user_token_or_hint(audience="market")
    ) == ("tok-m", None)
    assert calls == [(7, "market")]


def test_is_system_run_only_for_system_channels():
    assert _in_run_ctx("", user_token.is_system_run) is False
    assert _in_run_ctx("cli:admin", user_token.is_system_run) is True
    assert _in_run_ctx("scheduler:admin", user_token.is_system_run) is True
    assert _in_run_ctx("web:7", user_token.is_system_run) is False
    assert _in_run_ctx("scheduler:7", user_token.is_system_run) is False
    assert _in_run_ctx("web:abc", user_token.is_system_run) is False


def test_resolve_user_token_fail_closed_on_unavailable_token(monkeypatch):
    def fake_require(uid, audience=""):
        raise sso_tokens.UserTokenUnavailable(sso_tokens.USER_TOKEN_HINT)

    monkeypatch.setattr(sso_tokens, "require_user_token", fake_require)
    assert _in_run_ctx("web:7", user_token.resolve_user_token_or_hint) == ("", sso_tokens.USER_TOKEN_HINT)


def test_resolve_user_token_fail_closed_on_empty_token(monkeypatch):
    """防回归: require 返回空串(异常路径)同样 fail-closed, 不把空 Bearer 透传给下游。"""
    monkeypatch.setattr(sso_tokens, "require_user_token", lambda uid, audience="": "")
    assert _in_run_ctx("web:7", user_token.resolve_user_token_or_hint) == ("", sso_tokens.USER_TOKEN_HINT)


def test_resolve_user_token_force_uses_forced_exchange(monkeypatch):
    """force=True 走强换通道(get_downstream_token force=True), 不经 require_user_token。"""
    monkeypatch.setattr(sso_tokens, "require_user_token",
                        lambda uid, audience="": pytest.fail("force 通道不应调用 require_user_token"))
    calls: list[tuple] = []
    monkeypatch.setattr(sso_tokens, "get_downstream_token",
                        lambda uid, audience="", *, force=False: calls.append((uid, audience, force)) or "tok-f")
    assert _in_run_ctx("web:7", lambda: user_token.resolve_user_token_or_hint(force=True)) == ("tok-f", None)
    assert calls == [(7, "gateway", True)]


def test_resolve_user_token_fail_closed_on_unexpected_error(monkeypatch):
    """意外异常(刷新/交换/DB 等) 同样 fail-closed 并返回引导文案, 不外漏原生异常。"""
    def fake_require(uid, audience=""):
        raise RuntimeError("boom")

    monkeypatch.setattr(sso_tokens, "require_user_token", fake_require)
    assert _in_run_ctx("web:7", user_token.resolve_user_token_or_hint) == ("", sso_tokens.USER_TOKEN_HINT)


def test_resolve_user_token_fail_closed_on_unparsable_uid(monkeypatch):
    monkeypatch.setattr(sso_tokens, "require_user_token",
                        lambda uid, audience="": pytest.fail("uid 不可解析时不应调用 require_user_token"))
    for user_id in ("", "web:朱尚荣"):
        assert _in_run_ctx(user_id, user_token.resolve_user_token_or_hint) == ("", sso_tokens.USER_TOKEN_HINT)


# ---- 自动续约: 提前刷新 / 瞬时错误保留托管 / invalid_grant 才清空 ----

def _seed(store, uid=7, ttl=300, client_id="agent"):
    store.save_sso_tokens(uid, "old-id-token", "rt-1", time.time() + ttl, client_id)


def test_refresh_happens_early_and_saves_rotated_token(monkeypatch, _fakes):
    """剩余 300s(<10 分钟余量)即刷新, 并回存轮换后的 refresh_token。"""
    _seed(_fakes)
    calls = []

    def fake_refresh(refresh_token, *, client_id=None, client_secret=None):
        calls.append(refresh_token)
        return {"id_token": "new-id-token", "refresh_token": "rt-2"}

    monkeypatch.setattr(sso_auth, "refresh_token_grant", fake_refresh)
    monkeypatch.setattr(sso_auth, "token_exp", lambda token: time.time() + 3600)
    monkeypatch.setattr(sso_auth, "exchange_token", lambda *a, **k: "downstream-token")

    assert sso_tokens.get_downstream_token(7, "gateway") == "downstream-token"
    assert calls == ["rt-1"]
    row = _fakes.get_sso_tokens(7)
    assert row["id_token"] == "new-id-token"
    assert row["refresh_token"] == "rt-2"


def test_transient_refresh_error_keeps_hosted_token_and_retries(monkeypatch, _fakes):
    """5xx/网络错误只重试, 不清空托管, 避免一次抖动就要求用户重新登录。"""
    _seed(_fakes)
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        raise sso_auth.SsoAuthError("HTTP 503", status=503)

    monkeypatch.setattr(sso_auth, "refresh_token_grant", flaky)
    monkeypatch.setattr(sso_tokens.time, "sleep", lambda _s: None)

    assert sso_tokens.get_downstream_token(7, "gateway") == ""
    assert len(calls) == 2
    assert _fakes.get_sso_tokens(7) is not None


def test_invalid_grant_clears_hosted_token(monkeypatch, _fakes):
    """refresh_token 真失效(invalid_grant)才清空托管, 由渠道提示重新登录。"""
    _seed(_fakes)

    def invalid(*args, **kwargs):
        raise sso_auth.SsoAuthError("HTTP 400 invalid_grant", status=400, error="invalid_grant")

    monkeypatch.setattr(sso_auth, "refresh_token_grant", invalid)
    assert sso_tokens.get_downstream_token(7, "gateway") == ""
    assert _fakes.get_sso_tokens(7) is None
