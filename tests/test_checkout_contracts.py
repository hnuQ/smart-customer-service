import re

import pytest

from backend.config import get_settings
from backend.prompts import QUICK_PROMPTS
from backend.store.mock_store import cart_store, order_store
from backend.tools import build_toolkit
from tests.test_flow import _collect_reply, _make_agent


@pytest.fixture
def customer(monkeypatch):
    monkeypatch.setenv("DEMO_AUTH_ENABLED", "false")
    get_settings.cache_clear()
    agent = _make_agent("checkout")
    assert agent.state.middle_context["_demo"] is False
    return agent


def confirmation(reply):
    match = re.search("「(确认[^」]+)」", reply)
    assert match, reply
    return match.group(1)


@pytest.mark.parametrize("request_text, address", [
    (next(q for q in QUICK_PROMPTS if "下单" in q), "文三路 199 号"),
    ("手机号后四位 3721，下单，送到西湖区文一路 88 号 2 单元", "西湖区文一路 88 号 2 单元"),
    ("手机号后四位 3721，下单，地址：文一路 1234 号", "文一路 1234 号"),
    ("手机号后四位 3721，下单，地址用为民路 16 号", "为民路 16 号"),
])
async def test_checkout_requires_current_details(customer, request_text, address):
    await cart_store.clear("U10001")
    await cart_store.add("U10001", "P1001")
    before = await order_store.all()
    _, reply = await _collect_reply(customer, request_text)
    original = confirmation(reply)
    assert original.endswith("地址 " + address)
    assert await order_store.all() == before
    await cart_store.add("U10001", "P1001")
    _, changed = await _collect_reply(customer, original)
    updated = confirmation(changed)
    assert updated != original
    assert await order_store.all() == before
    await _collect_reply(customer, updated)
    [created] = [o for o in await order_store.all() if o not in before]
    assert created["address"] == address
    assert created["items"][0]["qty"] == 2
    assert created["status"] == "待付款"
    assert await cart_store.get("U10001") == []


@pytest.mark.parametrize("suffix", [
    "", "，地址：", "，地址用手机号", "，地址用，", "，地址是默认地址",
    "，地址还没填", "，地址还没想好", "，地址用手机号后四位 3721", "，地址：待补充",
])
async def test_no_invented_address(suffix):
    agent = _make_agent()
    await cart_store.add("U10001", "P1001")
    before = await order_store.all()
    _, reply = await _collect_reply(agent, "手机号后四位 3721，按购物车下单" + suffix)
    assert "地址" in reply
    assert await order_store.all() == before
    assert await cart_store.get("U10001")


@pytest.mark.parametrize("action, status", [("支付", "待发货"), ("取消", "已取消")])
async def test_quick_order_requires_confirmation(customer, action, status):
    prompt = next(q for q in QUICK_PROMPTS if q.startswith(action + "订单"))
    oid = prompt.split()[-1]
    order = await order_store.find_by_id(oid)
    assert order["user_id"] == "U10001" and order["status"] == "待付款"
    _, reply = await _collect_reply(customer, prompt)
    exact = confirmation(reply)
    assert oid in exact
    await _collect_reply(customer, exact + "？")
    assert await order_store.find_by_id(oid) == order
    await _collect_reply(customer, exact)
    assert (await order_store.find_by_id(oid))["status"] == status


def test_tool_contracts():
    # Required fields and optional defaults exposed to the model.
    writes = {
        "check_refund_policy": (["order_id"], {}),
        "apply_refund": (["order_id", "reason"], {}),
        "cancel_order": (["order_id"], {"reason": ""}),
        "create_ticket": (["title", "detail"], {"category": "other", "contact": ""}),
        "transfer_to_human": (["reason"], {}),
        "add_to_cart": (["phone_tail", "sku"], {"qty": 1}),
        "update_cart_item": (["phone_tail", "sku", "qty"], {}),
        "place_order": (["phone_tail", "address"], {"items": None, "use_coupon": False}),
        "pay_order": (["order_id"], {"method": "模拟支付"}),
    }
    reads = {"query_order", "list_recent_orders", "track_logistics", "query_user_profile",
             "search_faq", "list_products", "query_product", "view_cart"}
    tools = {t.name: t for g in build_toolkit().tool_groups for t in g.tools}
    assert tools.keys() == reads | writes.keys()
    assert {name for name, t in tools.items() if t.is_read_only} == reads
    for name, (required, defaults) in writes.items():
        assert tools[name].is_state_injected
        schema = tools[name].input_schema
        fields = schema["properties"]
        assert set(schema["required"]) == set(required)
        assert fields.keys() == set(required) | defaults.keys()
        assert {k: v["default"] for k, v in fields.items() if "default" in v} == defaults
        for key, field in fields.items():
            if key == "items":
                assert {v["type"] for v in field["anyOf"]} == {"array", "null"}
            else:
                assert field["type"] == {"qty": "integer", "use_coupon": "boolean"}.get(key, "string")
