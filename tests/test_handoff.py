# -*- coding: utf-8 -*-
"""转人工停机回归测试。"""
from types import SimpleNamespace

from backend.service import stream_chat


class RecordingAgent:
    def __init__(self, session_id):
        self.session_id = session_id
        self.calls = []
        self.state = SimpleNamespace(context=[])

    async def reply_stream(self, message):
        from agentscope.event import ReplyEndEvent, TextBlockDeltaEvent

        self.calls.append(message)
        yield TextBlockDeltaEvent(delta="自动回复")
        yield ReplyEndEvent(finished_reason="completed")


class StubStreamer:
    instances = []

    def __init__(self, settings, session_id):
        self.session_id = session_id
        self.handed_off = False
        self.instances.append(self)

    async def run(self, agent, message):
        agent.calls.append(message)
        if message == "转人工":
            self.handed_off = True
            yield "event: done\ndata: {}\n\n"
        else:
            yield "event: delta\ndata: {\"text\": \"自动回复\"}\n\n"


class StubManager:
    def __init__(self):
        self.runtimes = {}

    async def get_or_create(self, session_id):
        return self.runtimes.setdefault(session_id, SimpleNamespace(
            session_id=session_id,
            agent=RecordingAgent(session_id),
            lock=__import__("asyncio").Lock(),
            handed_off=False,
        ))

    def _update_preview(self, runtime):
        pass


def _settings():
    return SimpleNamespace(agent_name="小云", brand_name="云雀商城",
                           model_provider="mock", model_name="离线")


async def _collect(manager, session_id, message):
    return "".join([chunk async for chunk in stream_chat(manager, _settings(), session_id, message)])


async def test_successful_handoff_stops_later_agent_calls(monkeypatch):
    monkeypatch.setattr("backend.service.ChatStreamer", StubStreamer)
    manager = StubManager()
    await _collect(manager, "s1", "转人工")
    runtime = manager.runtimes["s1"]
    assert runtime.handed_off is True
    assert runtime.agent.calls == ["转人工"]

    events = await _collect(manager, "s1", "继续提问")
    assert "已转人工客服" in events
    assert '"handed_off": true' in events
    assert '"finished_reason": "handed_off"' in events
    assert runtime.agent.calls == ["转人工"]


async def test_new_session_still_calls_agent(monkeypatch):
    monkeypatch.setattr("backend.service.ChatStreamer", StubStreamer)
    manager = StubManager()
    await _collect(manager, "s1", "转人工")
    await _collect(manager, "s2", "普通问题")
    assert manager.runtimes["s2"].handed_off is False
    assert len(manager.runtimes["s2"].agent.calls) == 1


async def test_http_handoff_stops_follow_up_for_same_session(tmp_path):
    import httpx

    from backend.store.mock_store import ticket_store

    import shutil
    from pathlib import Path
    target = Path(__file__).resolve().parent.parent / "backend" / "data" / "tickets.json"
    backup = tmp_path / "tickets.json"
    shutil.copy(target, backup)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_import_test_app()),
            base_url="http://test",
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
            assert "智能客服已停止自动回复" in second.text
            assert '"finished_reason": "handed_off"' in second.text
            assert "transfer_to_human" not in second.text
            assert len(await ticket_store.all()) == before
    finally:
        shutil.copy(backup, target)


def _import_test_app():
    import os
    os.environ["MODEL_PROVIDER"] = "mock"
    import backend.server
    return backend.server.app


def test_real_streamer_marks_successful_transfer():
    import asyncio
    import json

    from agentscope.event import ToolCallStartEvent, ToolResultTextDeltaEvent, ToolResultEndEvent
    from backend.service import ChatStreamer

    async def run():
        streamer = ChatStreamer(_settings(), "s1")
        events = [
            ToolCallStartEvent(reply_id="reply1", tool_call_id="call1", tool_call_name="transfer_to_human"),
            ToolResultTextDeltaEvent(reply_id="reply1", tool_call_id="call1", delta=json.dumps({"success": True})),
            ToolResultEndEvent(reply_id="reply1", tool_call_id="call1", state="success"),
        ]
        for event in events:
            streamer._translate(event)
        assert streamer.handed_off is True

    asyncio.run(run())
