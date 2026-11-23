import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from web import sso_auth  # noqa: E402


def test_build_authorize_url_uses_public_authorize_base(monkeypatch):
    """浏览器授权页走公网别名(避免 Chrome LNA 拦截私网跳转), issuer 仍用于验签。"""
    monkeypatch.setattr(sso_auth, "sso_issuer", lambda: "https://auth.xzrobot.com")
    monkeypatch.setattr(sso_auth, "sso_client_id", lambda: "agent")
    monkeypatch.setattr(
        sso_auth, "sso_redirect_uri",
        lambda: "https://ai.rosiwit.com/agent/api/auth/sso/callback",
    )
    monkeypatch.setenv("SSO_AUTHORIZE_BASE", "https://ai.rosiwit.com")

    url = sso_auth.build_authorize_url("state-1")
    assert url.startswith("https://ai.rosiwit.com/authorize?")
    assert "redirect_uri=https%3A%2F%2Fai.rosiwit.com%2Fagent%2Fapi%2Fauth%2Fsso%2Fcallback" in url
