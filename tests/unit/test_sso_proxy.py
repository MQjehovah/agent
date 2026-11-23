import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from web import sso_proxy  # noqa: E402


def test_rewrite_html_prefixes_root_links():
    html = (
        '<a href="/login?tx=1">登录</a>'
        '<form action="/login/password"></form>'
        '<iframe src="/dingtalk/start?tx=1"></iframe>'
        '<a href="/">首页</a>'
    )
    out = sso_proxy.rewrite_html(html, "/agent/sso/")
    assert 'href="/agent/sso/login?tx=1"' in out
    assert 'action="/agent/sso/login/password"' in out
    assert 'src="/agent/sso/dingtalk/start?tx=1"' in out
    assert 'href="/agent/sso/"' in out


def test_rewrite_location_only_relative():
    assert sso_proxy.rewrite_location("/login?tx=1", "/agent/sso/") == "/agent/sso/login?tx=1"
    assert sso_proxy.rewrite_location(
        "https://auth.xzrobot.com/login", "/agent/sso/") == "https://auth.xzrobot.com/login"


def test_allowed_path_whitelist():
    for path in ("authorize", "login/password", "dingtalk/start", "token", ".well-known/openid-configuration"):
        assert sso_proxy.allowed_path(path) is True
    for path in ("admin", "metrics", "authorize/../../etc", "token/extra"):
        assert sso_proxy.allowed_path(path) is False


def test_upstream_url_keeps_query():
    assert sso_proxy.upstream_url(
        "http://192.168.31.45:8091/", "login", "tx=1") == "http://192.168.31.45:8091/login?tx=1"
