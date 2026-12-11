import asyncio
import json

import httpx
import pytest

from backend.auth import AuthContext
from backend.store import handoff

CUSTOMER = {"Authorization": "Bearer demo-customer-a"}
OTHER = {"Authorization": "Bearer demo-customer-b"}
STAFF = {"Authorization": "Bearer demo-staff-a"}
OTHER_GROUP = {"Authorization": "Bearer demo-staff-b"}


async def test_simultaneous_claims_have_one_owner():
    session = handoff.begin("s1", "u1", "转人工", [])
    tid = session["ticket_id"]
    agents = [AuthContext("staff", name, groups=("after_sales_a",)) for name in ("alice", "bob")]
    results = await asyncio.gather(*(asyncio.to_thread(handoff.staff, tid, a, "claim")
                                     for a in agents), return_exceptions=True)
    assert sum(isinstance(r, handoff.Conflict) for r in results) == 1
    owner = next(a for a, r in zip(agents, results) if isinstance(r, dict))
    other = next(a for a in agents if a != owner)
    with pytest.raises(handoff.Conflict):
        handoff.staff(tid, other, "reply", "无权回复")
    handoff.staff(tid, owner, "close")
    with pytest.raises(handoff.Conflict):
        handoff.staff(tid, owner, "reply", "已结束")


async def test_customer_reconnects_to_persisted_handoff(monkeypatch):
    from backend import server
    from backend.session_manager import SessionManager

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                 base_url="http://test", headers=CUSTOMER) as client:
        sid = (await client.post("/api/sessions")).json()["session_id"]
        async def chat(text):
            return await client.post("/api/chat", json={"session_id": sid, "message": text})
        opened = await chat("请转人工客服")
        assert "event: handoff" in opened.text
        history = f"/api/sessions/{sid}/history"
        waiting = (await client.get(history)).json()
        assert waiting["handoff"] == handoff.WAITING
        assert any(m["text"] == "请转人工客服" for m in waiting["messages"])
        tid = waiting["ticket_id"]
        path = f"/api/admin/tickets/{tid}/handoff"
        def no_agent(*args, **kwargs):
            pytest.fail("接管期间不应创建机器人")
        monkeypatch.setattr(server, "manager", SessionManager(server.settings, no_agent))
        assert sid in [s["session_id"] for s in (await client.get("/api/sessions")).json()["sessions"]]
        assert (await client.get(history, headers=OTHER)).status_code == 404
        assert (await client.get(history.replace("history", "events"), headers=OTHER)).status_code == 404
        assert (await client.post(path, headers=OTHER_GROUP, json={"action": "claim"})).status_code == 404
        assert (await client.post(path, headers=STAFF, json={"action": "claim"})).status_code == 200
        assert (await client.patch(f"/api/admin/tickets/{tid}", headers=STAFF,
                                   json={"assignee": "other"})).status_code == 409
        assert "event: delta" not in (await chat("请查收补充信息")).text
        stream = await server.handoff_stream(sid, 0, AuthContext("customer", "U10001"))
        async def receive():
            frame = await asyncio.wait_for(anext(stream.body_iterator), 3)
            return json.loads(frame.split("data: ", 1)[1])
        try:
            assert (await receive())["messages"][-1]["text"] == "请查收补充信息"
            await client.post(path, headers=STAFF, json={"action": "reply", "text": "人工已收到"})
            assert (await receive())["messages"][-1]["role"] == "staff"
            await client.post(path, headers=STAFF, json={"action": "close"})
            assert (await receive())["handoff"] == handoff.CLOSED
        finally:
            await stream.body_iterator.aclose()
        restored = (await client.get(history)).json()
        assert restored["messages"][-1]["text"] == "人工已收到"
        await chat("结束之后")
        assert (await client.get(history)).json() == restored


async def test_individually_configured_staff_share_a_queue(monkeypatch):
    from backend.config import get_settings
    from backend.server import app
    monkeypatch.setenv("STAFF_ACCOUNTS", json.dumps({
        "alice": {"token": "test-alice", "groups": ["after_sales_a"]},
        "bob": {"token": "test-bob", "groups": ["after_sales_a"]},
    }))
    get_settings.cache_clear()
    ticket = handoff.begin("two-staff", "u1", "求助", [])
    path = "/api/admin/tickets/" + ticket["ticket_id"] + "/handoff"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        alice = {"Authorization": "Bearer test-alice"}
        bob = {"Authorization": "Bearer test-bob"}
        claim = await client.post(path, json={"action": "claim"}, headers=alice)
        assert claim.json()["can_handle"]
        view = await client.post(path, json={"action": "view"}, headers=bob)
        assert view.status_code == 200 and not view.json()["can_handle"]
        assert (await client.post(path, json={"action": "close"}, headers=bob)).status_code == 409
