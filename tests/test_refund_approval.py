import asyncio
import json
from concurrent.futures import ProcessPoolExecutor
from datetime import timedelta
from multiprocessing import get_context

import httpx
import pytest

from backend.store import mock_store


CUSTOMER = {"Authorization": "Bearer demo-customer-a"}
OTHER_CUSTOMER = {"Authorization": "Bearer demo-customer-b"}
STAFF = {"Authorization": "Bearer demo-staff-a"}
ADMIN = {"Authorization": "Bearer demo-admin"}
ORDER_ID = "SO20260812003"


def client():
    from backend.server import app

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _start_approval(api):
    session = (await api.post("/api/sessions", headers=CUSTOMER)).json()["session_id"]
    payload = {"session_id": session, "message": f"我想把 {ORDER_ID} 这个订单退了"}
    response = await api.post("/api/chat", headers=CUSTOMER, json=payload)
    listing = await api.get("/api/admin/tickets", headers=ADMIN)
    [approval] = listing.json()["refund_approvals"]
    assert approval["status"] == "pending"
    assert approval["order_id"] == ORDER_ID
    text = "".join(
        json.loads(event.split("\ndata: ", 1)[1])["text"]
        for event in response.text.split("\n\n") if event.startswith("event: delta\n")
    )
    assert approval["approval_id"] in text
    assert not [t for t in listing.json()["tickets"] if t.get("refund_operation_id")]
    return payload, approval["approval_id"]


async def _decide(api, approval_id, action="approve", headers=ADMIN):
    return await api.post(
        f"/api/admin/refund-approvals/{approval_id}", json={"action": action}, headers=headers,
    )


def _approve_in_new_process(directory, approval_id):
    mock_store._DATA_DIR = directory

    async def approve():
        async with client() as api:
            response = await _decide(api, approval_id)
            return response.status_code, response.json()

    return asyncio.run(approve())


@pytest.fixture
def enable_approval(monkeypatch):
    monkeypatch.setenv("REFUND_APPROVAL_ENABLED", "true")


async def test_customer_approval_list_survives_lost_session(enable_approval, monkeypatch):
    from backend.server import manager
    from backend.config import get_settings

    path = "/api/refund-approvals"
    async with client() as api:
        assert (await api.get(path)).status_code == 401
        for headers in (STAFF, ADMIN):
            assert (await api.get(path, headers=headers)).status_code == 403
        assert (await api.get(path, headers=CUSTOMER)).json() == {"approvals": []}
        payload, approval_id = await _start_approval(api)
        manager.remove(payload["session_id"])
        assert (await api.get(path + "?user_id=U10001", headers=OTHER_CUSTOMER)).json() == {"approvals": []}
        pending = await api.get(path, headers=CUSTOMER)
        assert "no-store" in pending.headers["cache-control"]
        [item] = pending.json()["approvals"]
        assert set(item) == {"approval_id", "order_id", "amount", "status", "created_at", "expires_at"}
        assert item["approval_id"] == approval_id and item["status"] == "pending"

        decision = (await _decide(api, approval_id)).json()["approval"]
        monkeypatch.setenv("REFUND_APPROVAL_ENABLED", "false")
        get_settings.cache_clear()
        [result] = (await api.get(path, headers=CUSTOMER)).json()["approvals"]
        detail = (await api.get(f"{path}/{approval_id}", headers=CUSTOMER)).json()["approval"]
        assert result == detail
        assert set(result) == set(item) | {"ticket_id", "decided_at"}
        assert result["ticket_id"] == decision["ticket_id"] and result["status"] == "approved"


async def test_customer_list_checks_expiry_and_displays_newest_first(enable_approval, monkeypatch):
    async with client() as api:
        payload, first_id = await _start_approval(api)
        payload["session_id"] = (await api.post("/api/sessions", headers=CUSTOMER)).json()["session_id"]
        await api.post("/api/chat", headers=CUSTOMER, json=payload)
        now = mock_store._approval_now()
        monkeypatch.setattr(mock_store, "_approval_now", lambda: now + timedelta(days=2))
        listing = (await api.get("/api/refund-approvals", headers=CUSTOMER)).json()["approvals"]
        assert [row["status"] for row in listing] == ["expired", "expired"]
        assert listing[1]["approval_id"] == first_id
        assert all(row["decided_at"] and "ticket_id" not in row for row in listing)
        assert (await _decide(api, first_id)).json()["approval"]["status"] == "expired"


async def test_approval_progress_chat_is_read_only_in_a_new_session(enable_approval):
    async with client() as api:
        _, approval_id = await _start_approval(api)

        async def query(headers, text):
            session = (await api.post("/api/sessions", headers=headers)).json()["session_id"]
            response = await api.post("/api/chat", headers=headers, json={"session_id": session, "message": text})
            assert "event: done" in response.text and "event: tool_call" not in response.text
            return response.text

        assert "等待管理员审批" in await query(CUSTOMER, "查询退款审批进度")
        assert ORDER_ID not in await query(OTHER_CUSTOMER, "查询退款审批进度")
        result = (await _decide(api, approval_id)).json()["approval"]
        reply = await query(CUSTOMER, f"查询订单 {ORDER_ID} 的退款进度")
        assert result["ticket_id"] in reply and "已获批准" in reply
        assert "退款已到账" not in reply
        assert result["ticket_id"] not in await query(CUSTOMER, "查询订单 SO20260810001 的退款进度")
        assert len(await mock_store.ticket_store.list_refund_approvals()) == 1


async def test_pending_refund_resumes_after_restart_and_returns_one_ticket(enable_approval):
    async with client() as api:
        order_before = await mock_store.order_store.find_by_id(ORDER_ID)
        payload, approval_id = await _start_approval(api)
        assert await mock_store.order_store.find_by_id(ORDER_ID) == order_before

        path = f"/api/refund-approvals/{approval_id}"
        own = await api.get(path, headers=CUSTOMER)
        assert own.json()["approval"]["status"] == "pending"
        assert not ({"user_id", "session_id", "detail", "decided_by"} & own.json()["approval"].keys())
        assert (await api.get(path, headers=OTHER_CUSTOMER)).status_code == 404
        assert (await _decide(api, approval_id, headers=STAFF)).status_code == 403
        assert (await _decide(api, approval_id, headers=CUSTOMER)).status_code == 403
        assert "refund_approvals" not in (await api.get("/api/admin/tickets", headers=STAFF)).json()
        duplicate = await api.post("/api/chat", headers=CUSTOMER, json=payload)
        assert approval_id in duplicate.text

        with ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn")) as workers:
            first = workers.submit(_approve_in_new_process, mock_store._DATA_DIR, approval_id)
            second = workers.submit(_approve_in_new_process, mock_store._DATA_DIR, approval_id)
            results = await asyncio.gather(asyncio.wrap_future(first), asyncio.wrap_future(second))

        assert results[0] == results[1]
        code, body = results[0]
        assert code == 200
        receipt = body["approval"]
        assert receipt["status"] == "approved"
        assert receipt["decided_by"] == "admin"
        assert receipt["decided_at"]
        assert (await _decide(api, approval_id, "reject")).status_code == 409
        assert (await api.get(path, headers=CUSTOMER)).json()["approval"]["ticket_id"] == receipt["ticket_id"]
        replay = await api.post("/api/chat", headers=CUSTOMER, json=payload)
        assert "退款申请已获批准" in replay.text
        assert approval_id in replay.text
        assert receipt["ticket_id"] in replay.text
        listing = (await api.get("/api/admin/tickets", headers=ADMIN)).json()
        assert [t["ticket_id"] for t in listing["tickets"] if t.get("refund_operation_id")] == [
            receipt["ticket_id"],
        ]
        assert (await mock_store.order_store.find_by_id(ORDER_ID))["status"] == "退款中"


@pytest.mark.parametrize(("action", "expected"), [
    ("reject", "rejected"), ("expire", "expired"), ("stale", "invalidated"), ("owner_changed", "invalidated"),
])
async def test_terminal_approval_without_a_refund_ticket(enable_approval, monkeypatch, action, expected):
    async with client() as api:
        payload, approval_id = await _start_approval(api)
        if action == "expire":
            # Advance the approval clock without expiring the customer's original confirmation.
            original = mock_store._approval_now
            monkeypatch.setattr(mock_store, "_approval_now", lambda: original() + timedelta(days=2))
        if action == "stale":
            await mock_store.order_store.update(ORDER_ID, amount=1)
        if action == "owner_changed":
            await mock_store.order_store.update(ORDER_ID, user_id="U10002")
        decision = "reject" if action == "reject" else "approve"
        response = await _decide(api, approval_id, decision)
        assert response.status_code == 200
        approval = response.json()["approval"]
        assert approval["status"] == expected
        [visible] = (await api.get("/api/refund-approvals", headers=CUSTOMER)).json()["approvals"]
        assert visible["status"] == expected
        assert not {"failure", "detail", "decision", "decided_by", "ticket_id"} & visible.keys()
        assert approval["decided_at"]
        assert approval.get("decided_by") == (None if action == "expire" else "admin")
        assert "ticket_id" not in approval
        replay = await _decide(api, approval_id, decision)
        assert replay.json()["approval"] == approval
        assert (await mock_store.order_store.find_by_id(ORDER_ID))["status"] != "退款中"
        listing = (await api.get("/api/admin/tickets", headers=ADMIN)).json()
        assert not [t for t in listing["tickets"] if t.get("refund_operation_id")]
        if action == "expire":
            old = await api.post("/api/chat", headers=CUSTOMER, json=payload)
            assert "退款审批已超时" in old.text
            assert f"{ORDER_ID} 可以退款吗" in old.text
            payload["message"] = f"{ORDER_ID} 可以退款吗？"
            assert "确认退款" in (await api.post("/api/chat", headers=CUSTOMER, json=payload)).text
            payload["message"] = "确认退款"
            await api.post("/api/chat", headers=CUSTOMER, json=payload)
            approvals = (await api.get("/api/admin/tickets", headers=ADMIN)).json()["refund_approvals"]
            assert [item["status"] for item in approvals] == ["pending", "expired"]
            assert approvals[0]["approval_id"] != approval_id


async def test_invalid_decision_cannot_change_a_pending_approval(enable_approval):
    async with client() as api:
        _, approval_id = await _start_approval(api)
        with pytest.raises(ValueError, match="无效的退款审批动作"):
            await mock_store.ticket_store.decide_refund_approval(approval_id, "unknown", "admin")
        listing = (await api.get("/api/admin/tickets", headers=ADMIN)).json()
        [approval] = listing["refund_approvals"]
        assert approval["status"] == "pending"
        assert "decision" not in approval
        assert not any(t.get("refund_operation_id") for t in listing["tickets"])


async def test_concurrent_approval_and_rejection_have_one_decision(enable_approval):
    async with client() as api:
        _, approval_id = await _start_approval(api)
        approved, rejected = await asyncio.gather(
            _decide(api, approval_id, "approve"), _decide(api, approval_id, "reject"),
        )
        assert sorted((approved.status_code, rejected.status_code)) == [200, 409]
        winner = approved if approved.status_code == 200 else rejected
        receipt = winner.json()["approval"]
        assert receipt["status"] == ("approved" if winner is approved else "rejected")
        assert (await _decide(api, approval_id, receipt["decision"])).json()["approval"] == receipt

        listing = (await api.get("/api/admin/tickets", headers=ADMIN)).json()
        assert listing["refund_approvals"] == [receipt]
        tickets = [t["ticket_id"] for t in listing["tickets"] if t.get("refund_operation_id")]
        assert tickets == ([receipt["ticket_id"]] if winner is approved else [])


async def test_two_sessions_approving_one_order_create_one_refund_ticket(enable_approval):
    async with client() as api:
        payload, first_id = await _start_approval(api)
        payload["session_id"] = (await api.post("/api/sessions", headers=CUSTOMER)).json()["session_id"]
        await api.post("/api/chat", headers=CUSTOMER, json=payload)
        listing = (await api.get("/api/admin/tickets", headers=ADMIN)).json()
        [second, first] = listing["refund_approvals"]
        assert first["approval_id"] == first_id
        responses = await asyncio.gather(_decide(api, first_id), _decide(api, second["approval_id"]))
        assert [response.status_code for response in responses] == [200, 200]
        approvals = {response.json()["approval"]["status"]: response.json()["approval"] for response in responses}
        assert set(approvals) == {"approved", "invalidated"}
        listing = (await api.get("/api/admin/tickets", headers=ADMIN)).json()
        assert [t["ticket_id"] for t in listing["tickets"] if t.get("refund_operation_id")] == [
            approvals["approved"]["ticket_id"],
        ]


async def test_failed_approval_write_keeps_pending_and_can_be_resumed(enable_approval, monkeypatch):
    from backend.store import business_db

    async with client() as api:
        _, approval_id = await _start_approval(api)
        save = business_db.save

        def interrupt(db, collection, key, record):
            if collection == "refund_approvals" and record["status"] == "approved":
                raise RuntimeError("approval write interrupted")
            return save(db, collection, key, record)

        with monkeypatch.context() as fault:
            fault.setattr(business_db, "save", interrupt)
            with pytest.raises(RuntimeError, match="approval write interrupted"):
                await _decide(api, approval_id)
        listing = (await api.get("/api/admin/tickets", headers=ADMIN)).json()
        assert listing["refund_approvals"][0]["status"] == "pending"
        assert not [t for t in listing["tickets"] if t.get("refund_operation_id")]
        assert (await mock_store.order_store.find_by_id(ORDER_ID))["status"] != "退款中"
        retried = await _decide(api, approval_id)
        assert retried.json()["approval"]["status"] == "approved"
