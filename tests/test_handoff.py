# -*- coding: utf-8 -*-
"""转人工停机回归测试。"""
import asyncio

import pytest

from backend.auth import AuthContext

from backend.service import stream_chat


async def test_disconnect_after_ticket_write_before_result(tmp_path, monkeypatch):
    from agentscope.event import ToolResultEndEvent
    from backend.service import ChatStreamer
    from backend.store import mock_store
    _import_test_app()
    from backend.server import manager
    monkeypatch.setattr(mock_store, "_DATA_DIR", tmp_path)
    (tmp_path / "tickets.json").write_text("[]", encoding="utf-8")
    instrument = ChatStreamer._instrument

    def disconnect_before_result(self, event):
        if isinstance(event, ToolResultEndEvent):
            raise asyncio.CancelledError
        instrument(self, event)

    runtime = await manager.create(AuthContext("customer", "U10001", phone_tail="3721"))
    with monkeypatch.context() as patch:
        patch.setattr(ChatStreamer, "_instrument", disconnect_before_result)
        with pytest.raises(asyncio.CancelledError):
            await _collect(manager, runtime.session_id, "我要转人工客服")

    assert len(await mock_store.ticket_store.all()) == 1
    assert runtime.handed_off is True
    events = await _collect(manager, runtime.session_id, "继续提问")
    assert '"finished_reason": "handed_off"' in events
    assert len(await mock_store.ticket_store.all()) == 1


async def _collect(manager, session_id, message):
    from backend.auth import AuthContext
    from backend.config import get_settings

    identity = AuthContext("customer", "U10001", phone_tail="3721")
    return "".join([
        chunk async for chunk in
        stream_chat(await manager.get_or_create(session_id, identity), get_settings(), message)
    ])


async def test_http_handoff_stops_follow_up_for_same_session(tmp_path):
    import httpx

    from backend.store.mock_store import ticket_store

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_import_test_app()),
        base_url="http://test",
        headers={"Authorization": "Bearer demo-customer-a"},
    ) as client:
        created = await client.post("/api/sessions")
        session_id = created.json()["session_id"]
        first = await client.post("/api/chat", json={"session_id": session_id, "message": "我要转人工客服"})
        assert first.status_code == 200
        assert "transfer_to_human" in first.text
        tickets = await ticket_store.all()
        assert any(t["title"] == "转人工客服请求" for t in tickets)

        before = len(tickets)
        second = await client.post("/api/chat", json={"session_id": session_id, "message": "继续提问"})
        assert second.status_code == 200
        assert '"handoff": "待人工"' in second.text
        assert "event: delta" not in second.text
        assert '"handed_off": true' in second.text
        assert '"finished_reason": "handed_off"' in second.text
        assert "transfer_to_human" not in second.text
        assert len(await ticket_store.all()) == before

        fresh = await client.post("/api/sessions")
        chat = await client.post("/api/chat", json={
            "session_id": fresh.json()["session_id"], "message": "运费怎么算？",
        })
        assert "search_faq" in chat.text


def _import_test_app():
    import os
    os.environ["MODEL_PROVIDER"] = "mock"
    import backend.server
    return backend.server.app
