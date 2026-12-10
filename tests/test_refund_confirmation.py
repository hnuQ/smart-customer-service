# -*- coding: utf-8 -*-
"""退款确认必须绑定当前会话、订单和有效快照。"""
import shutil
from pathlib import Path

import pytest

_DATA = Path(__file__).resolve().parent.parent / "backend" / "data"


@pytest.fixture(autouse=True)
def _preserve_data(tmp_path):
    backup = tmp_path / "data_bak"
    backup.mkdir()
    for name in ("orders.json", "tickets.json"):
        shutil.copy(_DATA / name, backup / name)
    yield
    for name in ("orders.json", "tickets.json"):
        shutil.copy(backup / name, _DATA / name)


def _state(session_id="s1", user_text="请帮我退款"):
    from agentscope.message import Msg, TextBlock
    from agentscope.state import AgentState
    return AgentState(session_id=session_id, context=[Msg(name="用户", content=[TextBlock(text=user_text)], role="user")])


async def test_apply_refund_without_pending_is_rejected():
    from backend.tools.refunds import apply_refund

    result = await apply_refund("SO20260812003", "拍错了", _agent_state=_state())
    assert result["success"] is False
    assert "确认" in result["message"]


async def test_pending_is_bound_to_session_and_order():
    from backend.tools.refunds import apply_refund, check_refund_policy

    state = _state("s1")
    policy = await check_refund_policy("SO20260812003", _agent_state=state)
    assert policy["refundable"] is True

    other = await apply_refund("SO20260810001", "拍错了", _agent_state=state)
    assert other["success"] is False

    cross_session = await apply_refund("SO20260812003", "拍错了", _agent_state=_state("s2"))
    assert cross_session["success"] is False


async def test_expired_pending_is_rejected():
    from datetime import datetime, timedelta
    from backend.tools.refunds import apply_refund, check_refund_policy

    state = _state()
    await check_refund_policy("SO20260812003", _agent_state=state)
    pending = state.middle_context["pending_refund"]
    pending["expires_at"] = (datetime.now() - timedelta(seconds=1)).isoformat()

    result = await apply_refund("SO20260812003", "拍错了", _agent_state=state)
    assert result["success"] is False
    assert "过期" in result["message"]


async def test_changed_amount_invalidates_pending():
    from backend.tools.refunds import apply_refund, check_refund_policy

    state = _state()
    await check_refund_policy("SO20260812003", _agent_state=state)
    state.middle_context["pending_refund"]["amount"] = 1
    result = await apply_refund("SO20260812003", "拍错了", _agent_state=state)
    assert result["success"] is False
    assert "金额" in result["message"]


async def test_generic_ack_is_rejected_even_with_valid_pending():
    from backend.tools.refunds import apply_refund, check_refund_policy

    state = _state(user_text="好的")
    await check_refund_policy("SO20260812003", _agent_state=state)
    result = await apply_refund("SO20260812003", "拍错了", _agent_state=state)
    assert result["success"] is False
    assert "确认退款" in result["message"]


async def test_inquiry_after_pending_is_not_confirmation():
    from backend.tools.refunds import apply_refund, check_refund_policy

    state = _state(user_text="SO20260812003 能退吗？")
    await check_refund_policy("SO20260812003", _agent_state=state)
    result = await apply_refund("SO20260812003", "拍错了", _agent_state=state)
    assert result["success"] is False
    assert "确认退款" in result["message"]


async def test_tool_rejects_negated_refund_even_with_same_turn_snapshot():
    from backend.tools.refunds import apply_refund, check_refund_policy

    state = _state(user_text="这笔订单不要退款")
    await check_refund_policy("SO20260812003", _agent_state=state)
    result = await apply_refund("SO20260812003", "用户要求退款", _agent_state=state)
    assert result["success"] is False


async def test_successful_refund_consumes_pending_once():
    from backend.tools.refunds import apply_refund, check_refund_policy

    state = _state()
    await check_refund_policy("SO20260812003", _agent_state=state)
    first = await apply_refund("SO20260812003", "拍错了", _agent_state=state)
    second = await apply_refund("SO20260812003", "拍错了", _agent_state=state)
    assert first["success"] is True
    assert second["success"] is False
    assert "pending_refund" not in state.middle_context


def _make_agent(session_id):
    import os
    os.environ["MODEL_PROVIDER"] = "mock"
    from backend.agent_factory import build_customer_service_agent
    from backend.config import get_settings
    from backend.mock_model import OfflineChatModel
    return build_customer_service_agent(get_settings(), session_id, model=OfflineChatModel())


async def _collect(agent, message):
    from agentscope.event import TextBlockDeltaEvent, ToolCallStartEvent
    from agentscope.message import TextBlock, UserMsg
    text, tools = [], []
    async for event in agent.reply_stream(UserMsg(name="用户", content=[TextBlock(text=message)])):
        if isinstance(event, TextBlockDeltaEvent):
            text.append(event.delta)
        elif isinstance(event, ToolCallStartEvent):
            tools.append(event.tool_call_name)
    return tools, "".join(text)


async def test_generic_ack_cannot_reuse_stale_refund_prompt():
    agent = _make_agent("sess_ack_bound")
    tools, _ = await _collect(agent, "SO20260812003 能退吗？")
    assert "check_refund_policy" in tools

    # 中间插入无关问题，旧的退款提示不能被“好的”重新激活。
    await _collect(agent, "运费怎么算？")
    tools, _ = await _collect(agent, "好的")
    assert "apply_refund" not in tools


async def test_pending_expires_when_another_user_message_intervenes():
    from agentscope.message import Msg, TextBlock
    from backend.tools.refunds import apply_refund, check_refund_policy

    state = _state(user_text="SO20260812003 能退吗？")
    await check_refund_policy("SO20260812003", _agent_state=state)
    state.context = [
        Msg(name="用户", content=[TextBlock(text="运费怎么算？")], role="user"),
        Msg(name="用户", content=[TextBlock(text="确认退款")], role="user"),
    ]
    result = await apply_refund("SO20260812003", "拍错了", _agent_state=state)
    assert result["success"] is False
    assert "不匹配" in result["message"]


def test_state_argument_is_hidden_from_tool_schema():
    from backend.tools import build_toolkit

    tools = [tool for group in build_toolkit().tool_groups for tool in group.tools]
    for tool in tools:
        if tool.name in ("check_refund_policy", "apply_refund"):
            assert "_agent_state" not in tool.input_schema.get("properties", {})


async def test_explicit_confirmation_after_policy_applies_refund():
    agent = _make_agent("sess_explicit_confirm")
    await _collect(agent, "SO20260812003 能退吗？")
    tools, reply = await _collect(agent, "确认退款")
    assert "check_refund_policy" not in tools
    assert "apply_refund" in tools
    assert "提交" in reply


async def test_tool_cannot_refresh_snapshot_during_confirmation():
    from agentscope.message import Msg, TextBlock
    from backend.tools.refunds import check_refund_policy

    state = _state(user_text="SO20260812003 能退吗？")
    await check_refund_policy("SO20260812003", _agent_state=state)
    pending = state.middle_context["pending_refund"].copy()
    state.context = [*state.context, Msg(
        name="用户", role="user", content=[TextBlock(text="确认退款")],
    )]

    result = await check_refund_policy("SO20260810001", _agent_state=state)

    assert result["refundable"] is False
    assert state.middle_context["pending_refund"] == pending


@pytest.mark.parametrize("message", ["不要退款", "查询退款进度", "确认退款？", "我之前申请退款"])
async def test_non_request_does_not_apply_refund(message):
    from backend.store.mock_store import order_store, ticket_store

    agent = _make_agent("sess_no_refund")
    order_id = "SO20260812003"
    before = await order_store.find_by_id(order_id)
    tickets = len(await ticket_store.all())
    await _collect(agent, f"{order_id} 能退吗？")
    await _collect(agent, message)
    assert await order_store.find_by_id(order_id) == before
    assert len(await ticket_store.all()) == tickets


@pytest.mark.parametrize("change", ["missing", "intervening", "expired", "amount"])
async def test_confirmation_cannot_replace_invalid_snapshot(change):
    from datetime import datetime, timedelta
    from backend.store.mock_store import order_store, ticket_store

    agent = _make_agent("sess_invalid_refund")
    order_id = "SO20260812003"
    if change == "missing":
        await _collect(agent, f"查一下 {order_id} 的物流")
    else:
        await _collect(agent, f"{order_id} 能退吗？")
    if change == "intervening":
        await _collect(agent, "运费怎么算？")
    if change == "expired":
        agent.state.middle_context["pending_refund"]["expires_at"] = (
            datetime.now() - timedelta(seconds=1)
        ).isoformat()
    if change == "amount":
        await order_store.update(order_id, amount=1)
    before = await order_store.find_by_id(order_id)
    tickets = len(await ticket_store.all())
    tools, _ = await _collect(agent, "确认退款")
    assert "check_refund_policy" not in tools
    assert await order_store.find_by_id(order_id) == before
    assert len(await ticket_store.all()) == tickets


async def test_unrelated_refundable_check_does_not_authorize_generic_ack():
    agent = _make_agent("sess_other_check")
    await _collect(agent, "SO20260810001 能退吗？")
    # 查询另一笔订单的资格后，不能用泛化确认退款第一笔。
    await _collect(agent, "SO20260812003 能退吗？")
    tools, _ = await _collect(agent, "好的")
    assert "apply_refund" not in tools
