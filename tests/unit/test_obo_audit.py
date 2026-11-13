"""OBO 全链路审计: storage 落库/查询/清理 + knowledge_search 写入点。"""

import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

import pytest

from storage.storage import (
    OBO_CALL_ERROR_MAX_LEN,
    OBO_CALL_QUERY_MAX_LIMIT,
    Storage,
)


def test_record_and_query_obo_calls(tmp_path):
    s = Storage(str(tmp_path))
    try:
        rid1 = s.record_obo_call(
            target="rag:/api/search",
            method="POST",
            audience="gateway",
            auth_kind="sso",
            token_source="user_exchange",
            ok=True,
            status_code=200,
            duration_ms=15,
            hit_count=2,
            query="怎么报销",
            conversation_id="web:7:abc",
            user_id="web:7",
            channel="web",
            subject_id="web:7",
        )
        rid2 = s.record_obo_call(
            target="rag:/api/wiki/spaces",
            method="GET",
            ok=False,
            status_code=503,
            error="请先登录",
            user_id="web:9",
            ts="2026-01-01T00:00:00",
        )
        assert rid2 > rid1 > 0

        rows = s.query_obo_calls()
        assert [r["id"] for r in rows] == [rid2, rid1]
        assert rows[1]["hit_count"] == 2
        assert rows[1]["query_preview"] == "怎么报销"
        assert rows[0]["ok"] == 0 and rows[0]["error"] == "请先登录"

        assert [r["target"] for r in s.query_obo_calls(target="rag:/api/search")] == [
            "rag:/api/search"
        ]
        assert [r["user_id"] for r in s.query_obo_calls(user_id="web:9")] == ["web:9"]
    finally:
        s.close()


def test_record_obo_call_truncates_error_and_query(tmp_path):
    s = Storage(str(tmp_path))
    try:
        s.record_obo_call(
            target="rag:/api/search",
            error="错" * (OBO_CALL_ERROR_MAX_LEN + 50),
            query="问" * 500,
        )
        row = s.query_obo_calls(limit=1)[0]
        assert len(row["error"]) == OBO_CALL_ERROR_MAX_LEN
        assert len(row["query_preview"]) <= 200
    finally:
        s.close()


def test_query_obo_calls_limit_clamped(tmp_path):
    s = Storage(str(tmp_path))
    try:
        with s.get_connection() as conn:
            conn.executemany(
                "INSERT INTO obo_calls (ts, target) VALUES (?, 'rag:/api/search')",
                [
                    (f"2026-01-01T00:00:{i % 60:02d}",)
                    for i in range(OBO_CALL_QUERY_MAX_LIMIT + 5)
                ],
            )
            conn.commit()
        assert len(s.query_obo_calls(limit=10**6)) == OBO_CALL_QUERY_MAX_LIMIT
        assert len(s.query_obo_calls(limit=0)) == 1
    finally:
        s.close()


def test_prune_obo_calls_removes_old_rows(tmp_path):
    s = Storage(str(tmp_path))
    try:
        s.record_obo_call(target="rag:/api/search", ts="2020-01-01T00:00:00")
        s.record_obo_call(target="rag:/api/search")
        assert s.prune_obo_calls(keep_days=30) == 1
        assert len(s.query_obo_calls()) == 1
        assert s.prune_obo_calls(keep_days=0) == 0
    finally:
        s.close()


@pytest.mark.asyncio
async def test_knowledge_search_records_obo_audit(tmp_path, monkeypatch):
    from agent.core import RunContext, _current_run
    from retrieval import RetrievalTool
    from storage import storage as storage_mod

    storage = storage_mod.init_storage(str(tmp_path), config_dir=str(tmp_path / "cfg"))
    monkeypatch.setattr(
        "retrieval.resolve_user_token_or_hint",
        lambda force=False, audience="gateway": ("tok", None),
    )

    class _Resp:
        status_code = 200

        def json(self):
            return {"results": [{"title": "t", "content": "c", "score": 1}]}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr("httpx.AsyncClient", _Client)

    tool = RetrievalTool()
    tool.configure("http://rag.test")
    token = _current_run.set(
        RunContext(user_id="web:7", conversation_id="web:7:sess")
    )
    try:
        out = json.loads(await tool.execute(query="报销", top_k=3))
    finally:
        _current_run.reset(token)

    assert out["success"] is True
    rows = storage.query_obo_calls(limit=5)
    assert rows and rows[0]["ok"] == 1
    assert rows[0]["target"] == "rag:/api/search"
    assert rows[0]["hit_count"] == 1
    assert rows[0]["user_id"] == "web:7"
    assert rows[0]["conversation_id"] == "web:7:sess"
