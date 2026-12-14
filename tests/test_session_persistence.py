import asyncio
import json
import threading
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from multiprocessing import get_context

import httpx
import pytest

from backend.auth import AuthContext
from backend.config import get_settings
from backend.service import stream_chat
from backend.session_manager import SessionManager
from backend.store import conversations, mock_store


OWNER = AuthContext("customer", "U10001", phone_tail="3721")
A = {"Authorization": "Bearer demo-customer-a"}
B = {"Authorization": "Bearer demo-customer-b"}
ADMIN = {"Authorization": "Bearer demo-admin"}


def new_manager():
    from backend.server import _agent_factory
    return SessionManager(get_settings(), _agent_factory)


async def chat(manager, sid, message):
    runtime = await manager.get_or_create(sid, OWNER)
    return "".join([part async for part in stream_chat(runtime, get_settings(), message)])


async def test_history_and_followup_survive_restart(monkeypatch):
    from backend import server

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                 base_url="http://test", headers=A) as api:
        sid = (await api.post("/api/sessions")).json()["session_id"]
        path = f"/api/sessions/{sid}/history"
        payload = {"session_id": sid, "message": "查询订单 SO20260810001"}
        assert "query_order" in (await api.post("/api/chat", json=payload)).text
        original = (await api.get(path)).json()
        assert any(row["tool_calls"] for row in original["messages"])
        server.manager.remove(sid)
        monkeypatch.setattr(server, "manager", new_manager())
        assert (await api.get(path)).json() == original
        assert (await api.get("/api/admin" + path[4:], headers=ADMIN)).json() == original
        assert (await api.get(path, headers=B)).status_code == 404
        assert (await api.post("/api/chat", headers=B, json=payload)).status_code == 404
        assert sid not in (await api.get("/api/sessions", headers=B)).text
        assert sid in (await api.get("/api/sessions")).text
        payload["message"] = "那物流呢？"
        response = await api.post("/api/chat", json=payload)
        assert "track_logistics" in response.text
        history = (await api.get(path)).json()["messages"]
        assert history[:len(original["messages"])] == original["messages"]
        assert [row["text"] for row in history if row["role"] == "user"] == [
            "查询订单 SO20260810001", "那物流呢？"]
        assert all(set(row) == {"role", "text", "tool_calls"} for row in history)
        assert (await api.get("/api/admin/stats", headers=ADMIN)).json()["sessions"] == 1


async def test_eviction_does_not_forget_refund_confirmation():
    manager = new_manager()
    manager._settings = replace(manager._settings, max_sessions=1)
    sid = (await manager.create(OWNER)).session_id
    await chat(manager, sid, "SO20260812003 可以退款吗？")
    await manager.create(OWNER)
    assert manager.get(sid) is None
    assert len(await manager.summaries(OWNER)) == 2
    await chat(manager, sid, "确认退款")
    assert "result" not in conversations.load(sid, OWNER.user_id)["resume"]["last_refund"]
    retry = await chat(new_manager(), sid, "确认退款")
    [ticket] = [t for t in await mock_store.ticket_store.all() if t.get("refund_operation_id")]
    assert ticket["ticket_id"] in retry


def _worker(args):
    directory, sid, question = args
    mock_store._DATA_DIR = directory
    return asyncio.run(chat(new_manager(), sid, question))


async def test_process_writers_and_stale_agent_share_latest_turn():
    manager = new_manager()
    sid = (await manager.create(OWNER)).session_id
    await chat(manager, sid, "运费怎么算？")
    questions = ["发票怎么开？", "退货规则是什么？"]
    with ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn")) as workers:
        results = list(workers.map(_worker, [(mock_store._DATA_DIR, sid, q) for q in questions]))
    assert all("event: done" in result for result in results)
    await chat(manager, sid, "你好")
    history = await new_manager().history(sid, OWNER)
    users = [row["text"] for row in history if row["role"] == "user"]
    assert users[0] == "运费怎么算？" and users[-1] == "你好"
    assert sorted(users[1:-1]) == sorted(questions)
    [summary] = await manager.summaries(OWNER)
    assert summary["preview"] == "你好" and summary["message_count"] == len(history)


async def test_same_session_managers_serialize_turns():
    first, second = new_manager(), new_manager()
    sid = (await first.create(OWNER)).session_id
    await asyncio.gather(chat(first, sid, "查订单 SO20260810001"), chat(second, sid, "运费怎么算？"))
    history = await first.history(sid, OWNER)
    assert len([row for row in history if row["role"] == "user"]) == 2
    assert len([row for row in history if row["role"] == "assistant" and row["text"]]) == 2
    assert "_identity" not in json.dumps(history)


async def test_checkout_survives_restart_without_persisting_tool_payloads():
    from backend.agent_factory import build_customer_service_agent
    from tests.test_checkout_contracts import confirmation

    settings = replace(get_settings(), demo_auth_enabled=False)

    def factory(sid, identity):
        return build_customer_service_agent(settings, sid, identity=identity)

    manager = SessionManager(settings, factory)
    sid = (await manager.create(OWNER)).session_id
    await chat(manager, sid, "手机号后四位 3721，按购物车下单，地址用为民路 1234 号")
    history = await manager.history(sid, OWNER)
    exact = confirmation(history[-1]["text"])
    snapshot = conversations.load(sid, OWNER.user_id)
    assert snapshot["resume"].keys() == {"checkout_source"}
    assert all(set(row) == {"role", "id", "text", "tool_calls"} for row in snapshot["messages"])
    assert all(set(call) == {"name", "id"} for row in snapshot["messages"] for call in row["tool_calls"])
    before = await mock_store.order_store.all()
    await chat(SessionManager(settings, factory), sid, exact)
    await chat(SessionManager(settings, factory), sid, exact)
    [order] = [row for row in await mock_store.order_store.all() if row not in before]
    assert order["address"] == "为民路 1234 号"


async def test_save_failure_does_not_ack_or_keep_unsaved_history(monkeypatch):
    manager = new_manager()
    sid = (await manager.create(OWNER)).session_id

    def fail(*args):
        raise OSError("private failure")

    with monkeypatch.context() as patch:
        patch.setattr(conversations, "save", fail)
        response = await chat(manager, sid, "运费怎么算？")
    assert "event: error" in response and "event: done" not in response
    assert "private failure" not in response
    assert await manager.history(sid, OWNER) == []
    assert "event: done" in await chat(manager, sid, "你好")
    assert [m["text"] for m in await manager.history(sid, OWNER) if m["role"] == "user"] == ["你好"]


async def test_store_rejects_stale_version_and_wrong_owner():
    sid = (await new_manager().create(OWNER)).session_id
    conversations.save(sid, OWNER.user_id, 0, [], {}, "first")
    for owner, revision in [(OWNER.user_id, 0), ("U10002", 1)]:
        with pytest.raises(RuntimeError):
            conversations.save(sid, owner, revision, [], {}, "conflict")
    assert conversations.load(sid, OWNER.user_id)["preview"] == "first"


async def test_disconnect_releases_turn_lock_and_preserves_completed_turn():
    manager = new_manager()
    runtime = await manager.create(OWNER)
    sid = runtime.session_id
    await chat(manager, sid, "运费怎么算？")
    before = await manager.history(sid, OWNER)
    stream = stream_chat(runtime, get_settings(), "你好")
    assert "event: meta" in await anext(stream)
    await stream.aclose()
    assert await manager.history(sid, OWNER) == before
    result = await asyncio.wait_for(chat(new_manager(), sid, "发票怎么开？"), timeout=10)
    assert "event: done" in result


@pytest.mark.parametrize("restart", [False, True])
async def test_cart_followup_matches_across_instances(restart):
    manager = new_manager()
    sid = (await manager.create(OWNER)).session_id
    added = await chat(manager, sid, "手机号后四位 3721，把 P1001 加到购物车")
    assert "add_to_cart" in added
    before = await mock_store.cart_store.get(OWNER.user_id)
    if restart:
        manager = new_manager()
    for _ in range(2):
        response = await chat(manager, sid, "查看购物车")
        assert "view_cart" in response and "add_to_cart" not in response
    assert await mock_store.cart_store.get(OWNER.user_id) == before


@pytest.mark.parametrize("suffix, expected", [("", ""), ("，尾号 3721", "3721")])
def test_cart_sku_does_not_supply_phone_tail(suffix, expected):
    from backend.mock_model import _extract

    fields = _extract("把 P1001 加到购物车" + suffix)
    assert fields["sku"] == "P1001"
    assert fields["phone_tail"] == expected


@pytest.mark.parametrize("restart", [False, True])
async def test_pending_add_survives_tail_followup(restart):
    manager = new_manager()
    sid = (await manager.create(OWNER)).session_id
    await mock_store.cart_store.clear(OWNER.user_id)
    await chat(manager, sid, "推荐耳机")
    prompt = await chat(manager, sid, "把它加到购物车")
    assert "add_to_cart" not in prompt
    if restart:
        manager = new_manager()
    assert "add_to_cart" in await chat(manager, sid, "3721")
    assert "view_cart" in await chat(manager, sid, "查看购物车")
    assert await mock_store.cart_store.get(OWNER.user_id) == [{"sku": "P1001", "qty": 1}]


async def test_cancel_during_save_holds_lock_until_commit(monkeypatch):
    manager = new_manager()
    sid = (await manager.create(OWNER)).session_id
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    save = conversations.save

    def paused_save(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10)
        return save(*args)

    monkeypatch.setattr(conversations, "save", paused_save)
    writer = asyncio.create_task(chat(manager, sid, "运费怎么算？"))
    try:
        await asyncio.wait_for(entered.wait(), 8)
        writer.cancel()
        await asyncio.sleep(0.1)
        assert not writer.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await writer
    assert "event: done" in await chat(new_manager(), sid, "你好")
    assert [m["text"] for m in await manager.history(sid, OWNER) if m["role"] == "user"] == [
        "运费怎么算？", "你好"]
