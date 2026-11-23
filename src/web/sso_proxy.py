"""SSO 浏览器 facade: 把私网 SSO 页面代理到 Agent 的公网路径下。

内网 DNS 会把 auth.xzrobot.com / ai.xzrobot.com 解析到 192.168.x.x,
钉钉等公网页面直接跳转会被 Chrome LNA 拦截。Agent 在公网 ai.rosiwit.com
的 /agent/sso/ 下反向代理 SSO, 浏览器全程停留在公网域名。
"""


ROOT_PATHS = ("login", "authorize", "dingtalk", "reset", "profile", "logout")
ALLOWED_EXACT = {"authorize", "login", "profile", "reset", "token", "userinfo", "logout"}
ALLOWED_PREFIXES = (
    "authorize/",
    "login/",
    "dingtalk/",
    "profile/",
    "reset/",
    ".well-known/",
)


def allowed_path(path: str) -> bool:
    """仅放行 SSO 已知端点, 拒绝目录穿越/任意代理。"""
    if not path or path.startswith("/") or "\\" in path:
        return False
    if ".." in path.split("/"):
        return False
    if path in ALLOWED_EXACT:
        return True
    return any(path.startswith(prefix) for prefix in ALLOWED_PREFIXES)


def rewrite_html(text: str, prefix: str = "/agent/sso/") -> str:
    """把 SSO 页面里的根绝对链接/表单/iframe 改到 facade 前缀下。"""
    out = text
    for path in ROOT_PATHS:
        out = out.replace(f'href="/{path}', f'href="{prefix}{path}')
        out = out.replace(f'action="/{path}', f'action="{prefix}{path}')
        out = out.replace(f'src="/{path}', f'src="{prefix}{path}')
    out = out.replace('href="/"', f'href="{prefix}"')
    return out


def rewrite_location(location: str, prefix: str = "/agent/sso/") -> str:
    """相对 Location 加 facade 前缀; 绝对 URL 原样返回。"""
    if not location:
        return location
    if location.startswith("/"):
        return prefix.rstrip("/") + location
    return location


def upstream_url(base_url: str, path: str, query: str = "") -> str:
    url = base_url.rstrip("/") + "/" + path.lstrip("/")
    if query:
        url += "?" + query
    return url
