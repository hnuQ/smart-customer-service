# -*- coding: utf-8 -*-
"""P0 回归：可信身份、资源归属、接口权限与返回字段最小化。"""
import asyncio
import json

import httpx
import pytest

from backend.agent_factory import build_customer_service_agent
from backend.auth import AuthContext
from backend.config import get_settings
from backend.mock_model import OfflineChatModel
from backend.service import build_history
from backend.tools import orders, refunds, shop, support


CUSTOMER_A = AuthContext("customer", "U10001", phone_tail="3721")
CUSTOMER_B = AuthContext("customer", "U10002", phone_tail="9084")
STAFF_A = AuthContext("staff", "agent_a", groups=("after_sales_a",))
STAFF_B = AuthContext("staff", "agent_b", groups=("after_sales_b",))
ADMIN = AuthContext("admin", "admin")
AUTH_HEADERS = {
    "customer_a": {"Authorization": "Bearer demo-customer-a"},
    "customer_b": {"Authorization": "Bearer demo-customer-b"},
    "staff_a": {"Authorization": "Bearer demo-staff-a"},
    "staff_b": {"Authorization": "Bearer demo-staff-b"},
    "admin": {"Authorization": "Bearer demo-admin"},
}


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    from backend.server import app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as http_client:
        yield http_client


def _state(identity=CUSTOMER_A, session_id="s1"):
    from agentscope.state import AgentState
    return AgentState(
        session_id=session_id,
        middle_context={"_identity": identity.as_dict()},
    )


@pytest.mark.parametrize("headers", [{}, AUTH_HEADERS["customer_a"]])
async def test_customer_admin_endpoints_reject_anonymous_and_customer(client, headers):
    for method, path, kwargs in [
        ("GET", "/web/admin.html", {}),
        ("GET", "/web/debug.html", {}),
        ("GET", "/api/admin/stats", {}),
        ("GET", "/api/admin/tickets", {}),
        ("POST", "/api/admin/faq", {
            "json": {"title": "x", "content": "x"},
        }),
        ("POST", "/api/admin/products", {
            "json": {"name": "x", "price": 1},
        }),
        ("GET", "/api/admin/orders", {}),
        ("GET", "/api/admin/users", {}),
    ]:
        response = await client.request(method, path, headers=headers, **kwargs)
        expected = 404 if path in {"/web/admin.html", "/web/debug.html"} else (
            401 if not headers else 403
        )
        assert response.status_code == expected


async def test_debug_endpoints_and_pages_require_admin(client):
    for path in ["/api/debug/summary", "/api/debug/traces", "/api/debug/flamegraph", "/debug"]:
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=AUTH_HEADERS["staff_a"])).status_code == 403
        assert (await client.get(path, headers=AUTH_HEADERS["customer_a"])).status_code == 403
    assert (await client.get("/debug", headers=AUTH_HEADERS["admin"])).status_code == 200
    assert (await client.get("/admin", headers=AUTH_HEADERS["customer_a"])).status_code == 403
    assert (await client.get("/admin", headers=AUTH_HEADERS["staff_a"])).status_code == 200


async def test_staff_cannot_write_global_faq_or_products(client):
    faq = await client.post(
        "/api/admin/faq",
        headers=AUTH_HEADERS["admin"],
        json={"title": "权限回归", "content": "仅管理员可维护"},
    )
    faq_id = faq.json()["entry"]["id"]
    try:
        for method, path, body in [
            ("POST", "/api/admin/faq", {"title": "x", "content": "x"}),
            ("PUT", f"/api/admin/faq/{faq_id}", {"title": "x", "content": "x"}),
            ("DELETE", f"/api/admin/faq/{faq_id}", None),
            ("POST", "/api/admin/products", {"name": "x", "price": 1}),
            ("PUT", "/api/admin/products/P1001", {"name": "x", "price": 1}),
            ("DELETE", "/api/admin/products/P1001", None),
        ]:
            response = await client.request(
                method,
                path,
                headers=AUTH_HEADERS["staff_a"],
                json=body,
            )
            assert response.status_code == 403
    finally:
        await client.delete(f"/api/admin/faq/{faq_id}", headers=AUTH_HEADERS["admin"])


async def test_sessions_are_isolated_between_two_customers(client):
    created_a = await client.post("/api/sessions", headers=AUTH_HEADERS["customer_a"])
    created_b = await client.post("/api/sessions", headers=AUTH_HEADERS["customer_b"])
    assert created_a.status_code == created_b.status_code == 200
    sid_a = created_a.json()["session_id"]
    sid_b = created_b.json()["session_id"]

    listed = (await client.get("/api/sessions", headers=AUTH_HEADERS["customer_a"])).json()["sessions"]
    listed_ids = {item["session_id"] for item in listed}
    assert sid_a in listed_ids
    assert sid_b not in listed_ids
    assert (await client.get(f"/api/sessions/{sid_b}/history", headers=AUTH_HEADERS["customer_a"])).status_code == 404

    denied = await client.post(
        "/api/chat",
        headers=AUTH_HEADERS["customer_a"],
        json={"session_id": sid_b, "message": "读取其他客户会话"},
    )
    assert denied.status_code == 404
    assert "会话不存在" in denied.text
    assert "event: meta" not in denied.text


async def test_order_and_logistics_ownership_uses_server_identity():
    assert (await orders.query_order("SO20260810001", _agent_state=_state(CUSTOMER_A)))["found"] is True
    assert (await orders.query_order("SO20260810001", _agent_state=_state(CUSTOMER_B)))["found"] is False
    assert (await orders.track_logistics("SO20260810001", _agent_state=_state(CUSTOMER_B)))["found"] is False
    assert (await orders.list_recent_orders("3721", _agent_state=_state(CUSTOMER_B)))["found"] is False


async def test_profile_and_cart_ignore_spoofed_phone_tail():
    assert (await support.query_user_profile("3721", _agent_state=_state(CUSTOMER_A)))["found"] is True
    assert (await support.query_user_profile("3721", _agent_state=_state(CUSTOMER_B)))["found"] is False
    assert (await shop.view_cart("3721", _agent_state=_state(CUSTOMER_B)))["found"] is False
    before = await shop.cart_store.get("9084")
    result = await shop.add_to_cart("3721", "P1001", _agent_state=_state(CUSTOMER_B))
    assert result["success"] is False
    assert await shop.cart_store.get("9084") == before


async def test_cancel_payment_and_refund_reject_cross_customer_order():
    assert (await refunds.cancel_order("SO20260812003", _agent_state=_state(CUSTOMER_B)))["found"] is False
    assert (await shop.pay_order("SO20260812003", _agent_state=_state(CUSTOMER_B)))["found"] is False
    assert (await refunds.check_refund_policy("SO20260812003", _agent_state=_state(CUSTOMER_B)))["found"] is False
    assert "pending_refund" not in _state(CUSTOMER_B).middle_context


async def test_created_ticket_records_customer_and_group(client, tmp_path, monkeypatch):
    from backend.store import mock_store
    monkeypatch.setattr(mock_store, "_DATA_DIR", tmp_path)
    (tmp_path / "tickets.json").write_text("[]", encoding="utf-8")
    ticket = await support.create_ticket(
        "标题", "详情", _agent_state=_state(CUSTOMER_B),
    )
    stored = await mock_store.ticket_store.find_by_id(ticket["ticket_id"])
    assert stored["user_id"] == "U10002"
    assert stored["group"] == "after_sales_a"
    path = f"/api/tickets/{stored['ticket_id']}"
    await mock_store.ticket_store.update(stored["ticket_id"], note="internal only")
    own = await client.get(path, headers=AUTH_HEADERS["customer_b"])
    assert own.json()["ticket"]["title"] == "标题"
    assert "internal only" not in own.text
    assert (await client.get(path, headers=AUTH_HEADERS["customer_a"])).status_code == 404


async def test_two_staff_groups_only_see_and_update_authorized_tickets(client, tmp_path, monkeypatch):
    from backend.store import mock_store
    monkeypatch.setattr(mock_store, "_DATA_DIR", tmp_path)
    (tmp_path / "tickets.json").write_text("[]", encoding="utf-8")
    ticket_a = await mock_store.ticket_store.create(
        "A组工单", "详情", category="other", user_id="U10001", group="after_sales_a",
    )
    ticket_b = await mock_store.ticket_store.create(
        "B组工单", "详情", category="other", user_id="U10002", group="after_sales_b",
    )
    for token, own_id, other_id in [
        (AUTH_HEADERS["staff_a"], ticket_a["ticket_id"], ticket_b["ticket_id"]),
        (AUTH_HEADERS["staff_b"], ticket_b["ticket_id"], ticket_a["ticket_id"]),
    ]:
        visible = (await client.get("/api/admin/tickets", headers=token)).json()["tickets"]
        assert {t["ticket_id"] for t in visible} == {own_id}
        assert (await client.patch(
            f"/api/admin/tickets/{other_id}", headers=token, json={"status": "处理中"},
        )).status_code == 403
        assert (await client.patch(
            f"/api/admin/tickets/{own_id}", headers=token, json={"status": "处理中"},
        )).status_code == 200
    visible_admin = (await client.get(
        "/api/admin/tickets", headers=AUTH_HEADERS["admin"],
    )).json()["tickets"]
    assert len(visible_admin) == 2


async def test_only_admin_can_route_an_imported_ungrouped_ticket(client):
    path = "/api/admin/tickets"
    admin, staff_a, staff_b = (AUTH_HEADERS[role] for role in ("admin", "staff_a", "staff_b"))
    listing = (await client.get(path, headers=admin)).json()
    legacy = next(ticket for ticket in listing["tickets"] if not ticket.get("group"))
    ticket_id = legacy["ticket_id"]
    detail = f"{path}/{ticket_id}"

    assert (await client.get(path, headers=staff_b)).json()["tickets"] == []
    assert (await client.patch(detail, headers=staff_b, json={"group": "after_sales_b"})).status_code == 403
    assert (await client.patch(detail, headers=admin, json={"group": "unknown"})).status_code == 400
    assert "after_sales_b" in listing["assignable_groups"]
    assigned = await client.patch(detail, headers=admin, json={"group": "after_sales_b"})
    assert assigned.status_code == 200
    assert assigned.json()["ticket"]["group"] == "after_sales_b"
    assert not assigned.json()["ticket"].get("user_id")

    visible = (await client.get(path, headers=staff_b)).json()
    assert "assignable_groups" not in visible
    assert {ticket["ticket_id"] for ticket in visible["tickets"]} == {ticket_id}
    assert (await client.get(path, headers=staff_a)).json()["tickets"] == []
    assert (await client.patch(detail, headers=staff_b, json={"status": "处理中"})).status_code == 200
    assert (await client.patch(detail, headers=staff_b, json={"group": "after_sales_a"})).status_code == 403
    assert (await client.patch(detail, headers=admin, json={"group": "after_sales_a"})).status_code == 409
    assert (await client.get(f"/api/tickets/{ticket_id}", headers=AUTH_HEADERS["customer_a"])).status_code == 404


async def test_account_only_routing(client, monkeypatch):
    monkeypatch.setenv("DEMO_AUTH_ENABLED", "false")
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("STAFF_TOKEN", "")
    monkeypatch.setenv("STAFF_ACCOUNTS", json.dumps({
        "alice": {"token": "test-staff", "groups": [" returns ", "returns", ""]},
        "inactive": {"token": "", "groups": ["inactive"]},
        "invalid": {"token": "invalid", "groups": "bad"},
    }))
    get_settings.cache_clear()
    path = "/api/admin/tickets"
    admin = {"Authorization": "Bearer test-admin"}
    staff = {"Authorization": "Bearer test-staff"}
    listing = (await client.get(path, headers=admin)).json()
    assert listing["assignable_groups"] == ["returns"]
    legacy = next(t["ticket_id"] for t in listing["tickets"] if not t.get("group"))
    assert (await client.patch(f"{path}/{legacy}", headers=admin, json={"group": "returns"})).status_code == 200
    ordinary = await support.create_ticket("test", "detail", _agent_state=_state())
    human = await support.transfer_to_human("test", _agent_state=_state())
    visible = (await client.get(path, headers=staff)).json()["tickets"]
    assert {t["ticket_id"] for t in visible} == {legacy, ordinary["ticket_id"], human["ticket_id"]}
    claim = await client.post(f"{path}/{human['ticket_id']}/handoff", headers=staff, json={"action": "claim"})
    assert claim.status_code == 200


def _configure_two_teams(monkeypatch, preference):
    monkeypatch.setenv("DEMO_AUTH_ENABLED", "false")
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("STAFF_TOKEN", "")
    monkeypatch.setenv("STAFF_GROUPS", preference)
    monkeypatch.setenv("STAFF_ACCOUNTS", json.dumps({
        name: {"token": name, "groups": [name]} for name in ["east", "west"]
    }))
    get_settings.cache_clear()


@pytest.mark.parametrize("preference, expected", [("after_sales_a", ""), ("west,east", "west")])
async def test_multiple_custom_groups(monkeypatch, preference, expected):
    from backend.store.mock_store import ticket_store

    _configure_two_teams(monkeypatch, preference)
    result = await support.create_ticket("test", "detail", _agent_state=_state())
    assert (await ticket_store.find_by_id(result["ticket_id"]))["group"] == expected


async def test_ambiguous_handoff_is_admin_only(client, monkeypatch):
    _configure_two_teams(monkeypatch, "after_sales_a")
    handoff = await support.transfer_to_human("test", _agent_state=_state())
    ticket_id = handoff["ticket_id"]
    path = "/api/admin/tickets"
    action = f"{path}/{ticket_id}/handoff"
    for team in ("east", "west"):
        staff = {"Authorization": f"Bearer {team}"}
        listing = await client.get(path, headers=staff)
        assert listing.status_code == 200
        assert ticket_id not in {t["ticket_id"] for t in listing.json()["tickets"]}
        denied = await client.post(action, headers=staff, json={"action": "claim"})
        assert denied.status_code == 404

    admin = {"Authorization": "Bearer test-admin"}
    listing = await client.get(path, headers=admin)
    assert ticket_id in {t["ticket_id"] for t in listing.json()["tickets"]}
    claimed = await client.post(action, headers=admin, json={"action": "claim"})
    assert claimed.status_code == 200
    assert claimed.json()["can_handle"] is True


async def test_tools_cannot_override_identity_through_arguments():
    from backend.tools import build_toolkit

    tools = [tool for group in build_toolkit().tool_groups for tool in group.tools]
    protected = {
        "query_order", "list_recent_orders", "track_logistics", "query_user_profile",
        "create_ticket", "cancel_order", "view_cart", "add_to_cart",
        "update_cart_item", "place_order", "pay_order", "check_refund_policy", "apply_refund",
    }
    for tool in tools:
        properties = tool.input_schema.get("properties", {})
        assert not ({"user_id", "_identity", "role", "groups", "_agent_state"} & set(properties))
        if tool.name in protected:
            assert tool.is_state_injected is True

    agent = build_customer_service_agent(
        get_settings(), "identity-state", model=OfflineChatModel(), identity=CUSTOMER_B,
    )
    result = await orders.query_order(
        "SO20260810001", user_id="U10001", _agent_state=agent.state,
    )
    assert result["found"] is False


async def test_sse_and_history_do_not_expose_internal_fields():
    from agentscope.event import (
        HintBlockEvent, ReplyEndEvent, TextBlockDeltaEvent, ThinkingBlockDeltaEvent,
        ToolCallDeltaEvent, ToolCallEndEvent, ToolCallStartEvent, ToolResultEndEvent,
        ToolResultTextDeltaEvent,
    )
    from backend.service import ChatStreamer

    streamer = ChatStreamer(get_settings(), "s1")
    sensitive = "内部推理秘密 SECRET_THINKING"
    args = json.dumps({"phone_tail": "3721", "address": "SECRET_ADDRESS"}, ensure_ascii=False)
    result = json.dumps({"message": "SECRET_RESULT"}, ensure_ascii=False)
    events = [
        ThinkingBlockDeltaEvent(reply_id="r1", block_id="b1", delta=sensitive),
        HintBlockEvent(reply_id="r1", block_id="b1", hint="SECRET_HINT"),
        ToolCallStartEvent(reply_id="r1", tool_call_id="t1", tool_call_name="query_order"),
        ToolCallDeltaEvent(reply_id="r1", tool_call_id="t1", delta=args),
        ToolCallEndEvent(reply_id="r1", tool_call_id="t1"),
        ToolResultTextDeltaEvent(reply_id="r1", tool_call_id="t1", delta=result),
        ToolResultEndEvent(reply_id="r1", tool_call_id="t1", state="success"),
        TextBlockDeltaEvent(reply_id="r1", block_id="b2", delta="您好"),
        ReplyEndEvent(reply_id="r1", session_id="s1", finished_reason="completed"),
    ]
    payload = "".join(chunk for event in events for chunk in streamer._translate(event))
    for marker in ["SECRET_THINKING", "SECRET_ADDRESS", "SECRET_RESULT", "SECRET_HINT", "tool_call_args", "event: thinking", "event: hint"]:
        assert marker not in payload
    sse_events = []
    for block in payload.split("\n\n"):
        data_line = next((line[6:] for line in block.splitlines() if line.startswith("data: ")), None)
        if data_line:
            sse_events.append(json.loads(data_line))
    assert {
        "id": "t1", "name": "query_order", "state": "success",
    } in sse_events

    from agentscope.message import Msg, TextBlock, ThinkingBlock, ToolCallBlock, ToolResultBlock

    agent = build_customer_service_agent(
        get_settings(), "history-state", model=OfflineChatModel(), identity=CUSTOMER_A,
    )
    agent.state.context = [
        Msg(name="用户", role="user", content=[TextBlock(text="用户问题")]),
        Msg(name="小云", role="assistant", content=[
            ThinkingBlock(thinking=sensitive),
            TextBlock(text="公开回复"),
            ToolCallBlock(id="t1", name="query_order", input=args),
            ToolResultBlock(id="t1", name="query_order", output=result),
        ]),
    ]
    runtime = type("Runtime", (), {"agent": agent})()
    history = build_history(runtime)
    assert history == [
        {"role": "user", "text": "用户问题", "tool_calls": []},
        {
            "role": "assistant",
            "text": "公开回复",
            "tool_calls": [{"id": "t1", "name": "query_order"}],
        },
    ]
    for marker in ["SECRET_THINKING", "SECRET_ADDRESS", "SECRET_RESULT", "SECRET_HINT"]:
        assert marker not in json.dumps(history, ensure_ascii=False)


async def test_debug_errors_and_sse_exceptions_are_redacted():
    from backend.tracing import TraceRecord, TraceStore, trace_store

    store = TraceStore()
    record = TraceRecord(
        id="trc_secret_error", session_id="s1",
        message_chars=15, error="PRIVATE_PATH C:\\secret.txt PRIVATE_TOKEN",
    )
    store._commit(type("Recorder", (), {"trace": record, "_committed": False, "finish": lambda self: None})())
    for payload in [record.summary(), record.detail(), store.span_tree(record)]:
        assert "PRIVATE_PATH" not in json.dumps(payload, ensure_ascii=False)
        assert "PRIVATE_TOKEN" not in json.dumps(payload, ensure_ascii=False)

    class BrokenAgent:
        async def reply_stream(self, message):
            raise RuntimeError("PRIVATE_EXCEPTION C:\\secret.txt")
            yield

    from backend.service import ChatStreamer

    payload = "".join([
        chunk async for chunk in ChatStreamer(get_settings(), "s1").run(BrokenAgent(), "你好")
    ])
    assert "event: error" in payload
    assert "PRIVATE_EXCEPTION" not in payload
    assert "C:\\secret.txt" not in payload
    assert "服务暂时不可用" in payload
    trace_store.clear()


async def test_public_assets_still_load_while_staff_pages_require_route_auth(client):
    for path in [
        "/web/app.js", "/web/style.css", "/web/home.html", "/web/vendor/mermaid.min.js",
        "/web/admin.js", "/web/debug.js", "/web/admin.css", "/web/debug.css",
    ]:
        assert (await client.get(path, headers=AUTH_HEADERS["staff_a"])).status_code == 200
    for path in ["/web/admin.html", "/web/debug.html", "/web/index.html"]:
        assert (await client.get(path, headers=AUTH_HEADERS["admin"])).status_code == 404


async def test_debug_exports_never_include_message_or_tool_payload(client):
    from backend.server import manager
    from backend.service import stream_chat
    from backend.tracing import trace_store

    trace_store.clear()
    identity = CUSTOMER_A
    runtime = await manager.create(identity)
    secret = "PRIVATE_PHONE 13800000000 PRIVATE_ADDRESS SECRET_EXPORT"
    chunks = [chunk async for chunk in stream_chat(
        runtime, get_settings(), f"帮我查一下订单 SO20260810001 的物流 {secret}",
    )]
    assert any("event: done" in chunk for chunk in chunks)
    headers = AUTH_HEADERS["admin"]
    responses = [
        await client.get("/api/debug/summary", headers=headers),
        await client.get("/api/debug/traces", headers=headers),
        await client.get("/api/debug/traces?limit=1", headers=headers),
        await client.get("/api/debug/latest", headers=headers),
        await client.get("/api/debug/flamegraph", headers=headers),
    ]
    traces = responses[1].json()["traces"]
    assert traces
    responses.extend([
        await client.get(f"/api/debug/traces/{traces[0]['id']}", headers=headers),
        await client.get(f"/api/debug/flamegraph?trace_id={traces[0]['id']}", headers=headers),
    ])
    for response in responses:
        assert response.status_code == 200
        assert "PRIVATE_PHONE" not in response.text
        assert "13800000000" not in response.text
        assert "PRIVATE_ADDRESS" not in response.text
        assert "SECRET_EXPORT" not in response.text
        assert '"message":' not in response.text
        assert '"args":' not in response.text
        assert '"result":' not in response.text
    trace_store.clear()


async def test_configured_customer_can_chat_without_demo_credentials(client, monkeypatch):
    from backend.config import get_settings
    monkeypatch.delenv("DEMO_AUTH_ENABLED", raising=False)
    monkeypatch.setenv("CUSTOMER_TOKENS", '{"U10002":"test-private"}')
    get_settings.cache_clear()
    assert not get_settings().demo_auth_enabled
    assert (await client.get("/debug", headers=AUTH_HEADERS["admin"])).status_code == 401
    assert (await client.get("/chat", auth=("U10002", "test-private"))).status_code == 200
    headers = {"Authorization": "Bearer test-private"}
    created = await client.post("/api/sessions", headers=headers)
    assert created.status_code == 200
    from backend.server import manager
    assert manager.get(created.json()["session_id"]).identity == CUSTOMER_B
    assert (await client.get("/api/admin/sessions", headers=headers)).status_code == 403


async def test_chat_survives_unavailable_trace_store(client, monkeypatch):
    from backend.tracing import trace_store
    def unavailable(*args):
        raise OSError("trace unavailable")
    monkeypatch.setattr(trace_store, "trace_begin", unavailable)
    reply = await client.post("/api/chat", headers=AUTH_HEADERS["customer_a"],
                              json={"message": "运费怎么算？"})
    assert "event: delta" in reply.text
    assert "event: done" in reply.text
    assert "event: error" not in reply.text


async def test_configured_customer_refund_runs_under_sdk_permissions(monkeypatch):
    from dataclasses import replace
    from backend.service import ChatStreamer
    settings = replace(get_settings(), demo_auth_enabled=False, model_provider="mock")
    agent = build_customer_service_agent(settings, "configured",
                                         model=OfflineChatModel(), identity=CUSTOMER_A)
    payload = "".join([chunk async for chunk in ChatStreamer(settings, "configured").run(
        agent, "我想把 SO20260812003 这个订单退了")])
    assert "event: error" not in payload
    assert (await refunds.order_store.find_by_id("SO20260812003"))["status"] == "退款中"


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("lost_before_reply", [True, False])
async def test_chat_refund_retry_returns_original_ticket(client, monkeypatch, explicit, lost_before_reply):
    customer = AUTH_HEADERS["customer_a"]
    created = await client.post("/api/sessions", headers=customer)
    session_id = created.json()["session_id"]

    async def chat(message, session=session_id, headers=customer):
        return await client.post("/api/chat", headers=headers, json={
            "session_id": session, "message": message,
        })

    message = "我想把 SO20260812003 这个订单退了"
    if explicit:
        policy = await chat("SO20260812003 订单可以退款吗？")
        assert "确认退款" in policy.text
        message = "确认退款"
    if lost_before_reply:
        # 事务已提交，模拟 SSE 在写入会话回执前中断。
        def interrupt_after_commit(*args):
            raise RuntimeError("reply interrupted")

        with monkeypatch.context() as interruption:
            interruption.setattr(refunds, "_record_refund_result", interrupt_after_commit)
            assert (await chat(message)).status_code == 200
    else:
        # 丢弃首次提交的 SSE 正文，再通过相同会话重发确认。
        assert (await chat(message)).status_code == 200
    admin = AUTH_HEADERS["admin"]

    async def refund_tickets():
        response = await client.get("/api/admin/tickets", headers=admin)
        return [ticket["ticket_id"] for ticket in response.json()["tickets"]
                if ticket.get("refund_operation_id")]

    [ticket_id] = await refund_tickets()
    for _ in range(2):
        retry = await chat(message)
        assert ticket_id in retry.text
        assert "event: done" in retry.text

    other_session = (await client.post("/api/sessions", headers=customer)).json()["session_id"]
    assert ticket_id not in (await chat("确认退款", session=other_session)).text
    assert (await chat(message, headers=AUTH_HEADERS["customer_b"])).status_code == 404
    await chat("你好")
    assert ticket_id not in (await chat(message)).text
    assert await refund_tickets() == [ticket_id]


async def test_chat_refund_confirmation_retries_after_rolled_back_write(client, monkeypatch):
    from backend.store import business_db

    customer = AUTH_HEADERS["customer_a"]
    session = (await client.post("/api/sessions", headers=customer)).json()["session_id"]
    payload = {"session_id": session, "message": "SO20260812003 订单可以退款吗？"}
    assert "确认退款" in (await client.post("/api/chat", headers=customer, json=payload)).text
    payload["message"] = "确认退款"

    save = business_db.save
    interrupted = []

    def fail_write(db, collection, key, record):
        if collection == "orders.json" and record["status"] == "退款中":
            interrupted.append(key)
            raise RuntimeError("order write interrupted")
        return save(db, collection, key, record)

    with monkeypatch.context() as interruption:
        interruption.setattr(business_db, "save", fail_write)
        assert (await client.post("/api/chat", headers=customer, json=payload)).status_code == 200
    assert interrupted == ["SO20260812003"]
    listing = await client.get("/api/admin/tickets", headers=AUTH_HEADERS["admin"])
    assert not any(ticket.get("refund_operation_id") for ticket in listing.json()["tickets"])

    reply = await client.post("/api/chat", headers=customer, json=payload)
    listing = await client.get("/api/admin/tickets", headers=AUTH_HEADERS["admin"])
    [ticket] = [ticket for ticket in listing.json()["tickets"] if ticket.get("refund_operation_id")]
    text = "".join(
        json.loads(event.split("\ndata: ", 1)[1])["text"]
        for event in reply.text.split("\n\n") if event.startswith("event: delta\n")
    )
    assert ticket["ticket_id"] in text


async def test_checkout_retries_after_lost_reply(client, monkeypatch):
    headers = AUTH_HEADERS["customer_a"]
    sid = (await client.post("/api/sessions", headers=headers)).json()["session_id"]
    payload = {"session_id": sid, "message": "手机号后四位 3721，按购物车下单，送到文三路 199 号"}
    before = await shop.order_store.all()

    def lose_reply(*args):
        raise RuntimeError("lost checkout reply")

    with monkeypatch.context() as patch:
        patch.setattr(shop, "_order_result", lose_reply)
        await client.post("/api/chat", headers=headers, json=payload)
    [order] = [row for row in await shop.order_store.all() if row not in before]
    for _ in range(2):
        retry = await client.post("/api/chat", headers=headers, json=payload)
        assert order["order_id"] in retry.text
        assert "event: done" in retry.text
    assert len(await shop.order_store.all()) == len(before) + 1
    assert not await shop.cart_store.get("U10001")


async def test_non_demo_cancel_requires_exact_customer_confirmation():
    from agentscope.message import UserMsg
    state = _state()
    oid = "SO20260812003"
    state.context = [UserMsg(name="用户", content="订单到哪了？")]
    denied = await refunds.cancel_order(oid, _agent_state=state)
    assert denied["success"] is False
    state.context = [UserMsg(name="用户", content=f"确认取消订单 {oid}")]
    assert (await refunds.cancel_order(oid, _agent_state=state))["success"] is True


@pytest.mark.parametrize("disconnect", [False, True])
async def test_partial_tool_trace_is_retained_without_private_content(disconnect):
    from agentscope.event import ToolCallStartEvent
    from backend.service import ChatStreamer
    from backend.tracing import trace_store

    class InterruptedAgent:
        async def reply_stream(self, message):
            yield ToolCallStartEvent(reply_id="r", tool_call_id="c", tool_call_name="query_order")
            if disconnect:
                raise asyncio.CancelledError
            raise RuntimeError("private-tool-error")

    stream = ChatStreamer(get_settings(), "partial").run(InterruptedAgent(), "private-input")
    if disconnect:
        with pytest.raises(asyncio.CancelledError):
            async for _ in stream:
                pass
    else:
        assert "event: error" in "".join([part async for part in stream])
    record = trace_store.latest_trace()
    assert record.status == "failed"
    assert record.tools == ["query_order"]
    assert record.message_chars == len("private-input")
    assert "private-" not in repr(record)
