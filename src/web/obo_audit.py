"""OBO 全链路审计辅助：从当前 run / 显式字段写入 storage.obo_calls。

best-effort：落库失败只记日志；永不落 token。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("agent.obo_audit")


def record_obo_call(
    *,
    target: str,
    method: str = "POST",
    audience: str = "gateway",
    auth_kind: str = "sso",
    token_source: str = "",
    ok: bool = False,
    status_code: int = 0,
    duration_ms: int = 0,
    hit_count: int = 0,
    force_retry: bool = False,
    query: str = "",
    error: str = "",
    user_id: str = "",
    channel: str = "",
    conversation_id: str = "",
    actor_id: str = "",
    subject_id: str = "",
    source: str = "agent",
) -> int | None:
    """写入一条 OBO 审计；storage 不可用或异常时返回 None。"""
    try:
        from storage.storage import get_storage

        storage = get_storage()
        if storage is None:
            return None
        # 缺省从当前 run 补齐归属（工具路径）；web 代理可显式传入
        if not (user_id and conversation_id):
            try:
                from agent.core import current_run

                rc = current_run()
                user_id = user_id or str(getattr(rc, "user_id", "") or "")
                conversation_id = conversation_id or str(
                    getattr(rc, "conversation_id", "") or ""
                )
                actor_id = actor_id or str(getattr(rc, "actor_id", "") or "")
                if not subject_id:
                    subject_id = user_id
                if not channel and user_id and ":" in user_id:
                    channel = user_id.split(":", 1)[0]
            except Exception:  # noqa: BLE001
                pass
        return storage.record_obo_call(
            source=source,
            target=target,
            method=method,
            audience=audience,
            auth_kind=auth_kind,
            token_source=token_source,
            ok=ok,
            status_code=status_code,
            duration_ms=duration_ms,
            hit_count=hit_count,
            force_retry=force_retry,
            query=query,
            error=error,
            conversation_id=conversation_id,
            user_id=user_id,
            channel=channel,
            actor_id=actor_id,
            subject_id=subject_id or user_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("OBO 审计落盘失败(忽略): %s", exc)
        return None


def run_fields_from_authz(authz: dict[str, Any] | None) -> dict[str, str]:
    """从 web get_authz 结果拼 user_id/channel/subject。"""
    authz = authz or {}
    uid = authz.get("uid") or 0
    try:
        uid_i = int(uid)
    except (TypeError, ValueError):
        uid_i = 0
    tag = f"web:{uid_i}" if uid_i else ""
    return {
        "user_id": tag,
        "channel": "web" if uid_i else "",
        "subject_id": tag,
        "actor_id": "",
    }
