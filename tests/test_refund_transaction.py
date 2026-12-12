# -*- coding: utf-8 -*-
"""退款申请回归：跨客户拒绝、操作ID幂等、金额冲突与故障回滚。"""
import asyncio
import json

import pytest

from backend.store import mock_store
from backend.store.mock_store import IdempotencyConflict


@pytest.fixture
async def isolated_store(tmp_path, monkeypatch):
    """把数据仓库指向独立目录，并准备两份基础数据。"""
    monkeypatch.setattr(mock_store, "_DATA_DIR", tmp_path)
    orders = [
        {
            "order_id": "SO_OWNED",
            "user_id": "U10001",
            "amount": 99.5,
            "status": "待发货",
        },
        {
            "order_id": "SO_OTHER",
            "user_id": "U10002",
            "amount": 20,
            "status": "待发货",
        },
    ]
    (tmp_path / "orders.json").write_text(
        json.dumps(orders, ensure_ascii=False), encoding="utf-8",
    )
    (tmp_path / "tickets.json").write_text("[]", encoding="utf-8")
    from datetime import datetime, timedelta
    await mock_store.ticket_store.remember_refund({
        "operation_id": "op_1", "session_id": "s1", "user_id": "U10001",
        "order_id": "SO_OWNED", "amount": 99.5, "order_status": "待发货",
        "expires_at": (datetime.now() + timedelta(minutes=10)).isoformat(),
    })
    return tmp_path


async def _apply(operation_id="op_1", *, user_id="U10001", amount=99.5, order_id="SO_OWNED"):
    return await mock_store.ticket_store.apply_refund_atomically(
        user_id=user_id,
        operation_id=operation_id, session_id="s1",
        amount=amount,
        title="退款申请",
        detail="回归测试",
        order_id=order_id,
    )


async def _snapshot(directory):
    return await mock_store.ticket_store.all(), await mock_store.order_store.all()


async def test_refund_rejects_order_owned_by_another_customer(isolated_store):
    before = await _snapshot(isolated_store)
    with pytest.raises(LookupError):
        await _apply(order_id="SO_OTHER")
    assert await _snapshot(isolated_store) == before


async def test_same_operation_id_and_amount_returns_same_ticket(isolated_store):
    first = await _apply()
    after_first = await _snapshot(isolated_store)
    second = await _apply()
    assert second == first
    assert await _snapshot(isolated_store) == after_first


async def test_concurrent_retries_create_only_one_ticket(isolated_store):
    results = await asyncio.gather(*[_apply() for _ in range(12)])
    assert len({ticket["ticket_id"] for ticket in results}) == 1
    tickets, orders = await _snapshot(isolated_store)
    assert len(tickets) == 1
    assert orders[0]["status"] == "退款中"


async def test_same_operation_id_rejects_amount_change(isolated_store):
    await _apply()
    before = await _snapshot(isolated_store)
    with pytest.raises(IdempotencyConflict):
        await _apply(amount=100)
    assert await _snapshot(isolated_store) == before


async def test_same_operation_id_rejects_order_change(isolated_store):
    await _apply()
    before = await _snapshot(isolated_store)
    await mock_store.order_store.update("SO_OTHER", user_id="U10001")
    with pytest.raises(IdempotencyConflict):
        await _apply(order_id="SO_OTHER", amount=20)
    assert (await _snapshot(isolated_store))[0] == before[0]


async def test_order_write_failure_rolls_back_ticket_and_order(isolated_store, monkeypatch):
    before = await _snapshot(isolated_store)
    original_write = mock_store.business_db.save
    failed = False

    def fail_order_write(db, name, key, data):
        nonlocal failed
        if name == "orders.json" and not failed:
            failed = True
            raise OSError("注入的订单写入失败")
        return original_write(db, name, key, data)

    monkeypatch.setattr(mock_store.business_db, "save", fail_order_write)
    with pytest.raises(OSError, match="注入的订单写入失败"):
        await _apply()
    assert failed is True
    assert await _snapshot(isolated_store) == before


async def test_retry_after_rollback_succeeds_without_duplicate(isolated_store, monkeypatch):
    before = await _snapshot(isolated_store)
    original_write = mock_store.business_db.save

    def fail_order_once(db, name, key, data):
        if name == "orders.json" and data["status"] == "退款中":
            raise OSError("一次失败")
        return original_write(db, name, key, data)

    monkeypatch.setattr(mock_store.business_db, "save", fail_order_once)
    with pytest.raises(OSError):
        await _apply()
    assert await _snapshot(isolated_store) == before

    monkeypatch.setattr(mock_store.business_db, "save", original_write)
    first = await _apply()
    second = await _apply()
    assert first["ticket_id"] == second["ticket_id"]
    tickets, orders = await _snapshot(isolated_store)
    assert len(tickets) == 1
    assert orders[0]["status"] == "退款中"


async def test_refund_routes_to_configured_team(isolated_store, monkeypatch):
    from backend.config import get_settings

    monkeypatch.setenv("DEMO_AUTH_ENABLED", "false")
    monkeypatch.setenv("STAFF_TOKEN", "")
    monkeypatch.setenv("STAFF_ACCOUNTS", '{"alice":{"token":"test","groups":["returns"]}}')
    get_settings.cache_clear()
    assert (await _apply())["group"] == "returns"


async def test_refund_persists_operation_id_and_owner(isolated_store):
    ticket = await _apply()
    tickets, _ = await _snapshot(isolated_store)
    assert tickets == [ticket]
    assert ticket["refund_operation_id"] == "op_1"
    assert ticket["user_id"] == "U10001"
    assert ticket["amount"] == 99.5


def _process_retry(directory):
    mock_store._DATA_DIR = directory
    return asyncio.run(_apply())["ticket_id"]


async def test_processes_share_refund_receipt(isolated_store):
    from concurrent.futures import ProcessPoolExecutor
    with ProcessPoolExecutor(max_workers=3) as pool:
        tickets = list(pool.map(_process_retry, [isolated_store] * 6))
    assert len(set(tickets)) == 1
    assert len(await mock_store.ticket_store.all()) == 1
