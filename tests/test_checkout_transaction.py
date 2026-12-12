import asyncio
import json
from concurrent.futures import ProcessPoolExecutor

import pytest
from agentscope.message import UserMsg

from backend.store import business_db, mock_store
from backend.store.mock_store import IdempotencyConflict, cart_store, order_store
from backend.tools.shop import place_order
from tests.test_checkout_contracts import confirmation
from tests.test_flow import _collect_reply, _make_agent
from tests.test_p0_security import _state


USER = "U10001"
ADDRESS = "为民路 16 号"


def checkout(revision, operation="op", **changes):
    fields = dict(user_id=USER, phone_tail="3721", amount=399.0, address=ADDRESS,
                  items=[dict(sku="P1001", name="耳机", qty=1, price=399.0)],
                  operation_id=operation, cart_revision=revision)
    return order_store.create(**{**fields, **changes})


@pytest.fixture
async def cart():
    await cart_store.clear(USER)
    await cart_store.add(USER, "P1001")
    return await cart_store.snapshot(USER)


def process_retry(args):
    mock_store._DATA_DIR, revision = args
    return asyncio.run(checkout(revision))["order_id"]


async def test_process_retries_share_one_order(cart):
    before = await order_store.all()
    with ProcessPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(process_retry, [(mock_store._DATA_DIR, cart["revision"])] * 4))
    assert len(set(ids)) == 1
    assert len(await order_store.all()) == len(before) + 1
    assert await cart_store.get(USER) == []
    await cart_store.add(USER, "P1002")
    assert (await checkout(cart["revision"]))["order_id"] == ids[0]
    assert await cart_store.get(USER) == [{"sku": "P1002", "qty": 1}]
    for change in ({"amount": 1}, {"user_id": "U10002"}, {"address": "别处"}, {"items": []}):
        with pytest.raises(IdempotencyConflict):
            await checkout(cart["revision"], **change)


async def test_competing_checkouts_only_consume_cart_once(cart):
    results = await asyncio.gather(*(checkout(cart["revision"], str(i)) for i in range(6)),
                                   return_exceptions=True)
    assert sum(isinstance(r, dict) for r in results) == 1
    assert sum(isinstance(r, IdempotencyConflict) for r in results) == 5


async def test_changed_cart_rejects_stale_checkout_even_after_restore(cart):
    before = await order_store.all()
    await asyncio.gather(*(cart_store.add(USER, "P1001") for _ in range(6)))
    assert (await cart_store.get(USER))[0]["qty"] == 7
    await cart_store.update(USER, "P1001", 1)
    with pytest.raises(IdempotencyConflict):
        await checkout(cart["revision"])
    assert await order_store.all() == before
    assert await cart_store.get(USER) == cart["items"]


async def test_failure_after_cart_write_rolls_back_and_can_retry(cart, monkeypatch):
    before = await order_store.all()
    save = business_db.save

    def fail_after_save(db, collection, key, data):
        save(db, collection, key, data)
        if collection == "cart.json":
            raise RuntimeError("cart write failed")

    with monkeypatch.context() as patch:
        patch.setattr(business_db, "save", fail_after_save)
        with pytest.raises(RuntimeError, match="cart write failed"):
            await checkout(cart["revision"])
    assert await order_store.all() == before
    assert await cart_store.snapshot(USER) == cart
    await checkout(cart["revision"])
    assert len(await order_store.all()) == len(before) + 1
    assert not await cart_store.get(USER)


async def test_direct_items_retry_keeps_cart_and_allows_new_purchase():
    state = _state()
    state.middle_context["_demo"] = True
    state.context = [UserMsg(name="用户", content="下单")]
    original = await cart_store.get(USER)
    assert original

    async def buy(address=ADDRESS):
        return await place_order("3721", address, [{"sku": "P1002"}], _agent_state=state)

    first, second = await asyncio.gather(buy(), buy())
    assert first["success"] and first == second
    assert not (await buy("文一路 99 号"))["success"]
    state.context.append(UserMsg(name="用户", content="再买一件"))
    assert (await buy())["order_id"] != first["order_id"]
    assert await cart_store.get(USER) == original


async def test_retry_during_commit_returns_original_order(cart, monkeypatch):
    state = _state()
    state.middle_context["_demo"] = True
    state.context = [UserMsg(name="用户", content="下单")]
    lookup = order_store.checkout_receipt
    read = asyncio.Event()
    resume = asyncio.Event()

    async def pause_first_lookup(*args):
        receipt = await lookup(*args)
        if not read.is_set():
            read.set()
            await resume.wait()
        return receipt

    monkeypatch.setattr(order_store, "checkout_receipt", pause_first_lookup)
    retry = asyncio.create_task(place_order("3721", ADDRESS, _agent_state=state))
    await asyncio.wait_for(read.wait(), timeout=5)
    try:
        first = await place_order("3721", ADDRESS, _agent_state=state)
        assert first["success"]
    finally:
        resume.set()
    assert await retry == first


async def test_legacy_lowercase_sku_can_check_out():
    seed = mock_store._DATA_DIR / "cart.json"
    seed.write_text('{"3721":[{"sku":"p1001","qty":1}]}', encoding="utf-8")
    snapshot = await cart_store.snapshot(USER)
    await checkout(snapshot["revision"])
    assert await cart_store.get(USER) == []


async def test_import_cart_once_without_ambiguous_owners():
    directory = mock_store._DATA_DIR
    rows = [{"sku": "P1002", "qty": 1}]
    (directory / "cart.json").write_text(json.dumps({"3721": rows, "U10002": rows}), encoding="utf-8")
    users = [{"user_id": uid, "phone_tail": "3721"} for uid in (USER, "U10003")]
    (directory / "users.json").write_text(json.dumps(users), encoding="utf-8")
    assert await cart_store.get(USER) == await cart_store.get("U10003") == []
    assert await cart_store.get("U10002") == rows
    await cart_store.clear("U10002")
    assert await mock_store.CartStore().get("U10002") == []


async def test_confirmed_order_replay_after_restock_and_session_restart(cart, monkeypatch):
    from backend.config import get_settings
    from backend.tools.shop import replay_checkout

    monkeypatch.setenv("DEMO_AUTH_ENABLED", "false")
    get_settings.cache_clear()
    agent = _make_agent()
    prompt = "手机号后四位 3721，按购物车下单，地址用为民路 16 号"
    _, reply = await _collect_reply(agent, prompt)
    exact = confirmation(reply)
    before = await order_store.all()
    await _collect_reply(agent, exact)
    [order] = [row for row in await order_store.all() if row not in before]
    await cart_store.add(USER, "P1001")
    assert order["order_id"] in await replay_checkout(_make_agent("new").state, exact)
    await _collect_reply(agent, exact)
    assert await cart_store.get(USER) == cart["items"]
    assert len(await order_store.all()) == len(before) + 1
    _, reply = await _collect_reply(agent, prompt)
    new_confirmation = confirmation(reply)
    assert new_confirmation != exact
    await _collect_reply(agent, new_confirmation)
    assert len(await order_store.all()) == len(before) + 2
