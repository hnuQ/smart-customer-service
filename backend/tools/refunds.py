# -*- coding: utf-8 -*-
"""售后 / 退款 / 取消订单工具。"""
import re
from datetime import datetime, timedelta

from agentscope.message import Msg
from agentscope.state import AgentState

from ..store.mock_store import now_cn, order_store, ticket_store

_PENDING_KEY = "pending_refund"
_PENDING_TTL = timedelta(minutes=10)
_REFUND_REQUEST_RE = re.compile(r"(退款|退货|退钱|退掉|退了吧|退了|退吧|帮我退|想退|申请退)")
_INQUIRY_RE = re.compile(r"(能退|可以退|可退|行不行|什么条件|规则|支持退|吗|么)")


def _latest_user_message(state: AgentState) -> Msg | None:
    for msg in reversed(state.context):
        if msg.role == "user":
            return msg
    return None


def _has_explicit_refund_confirmation(state: AgentState) -> bool:
    """以当前用户原文为准，防止模型把泛化回复误解释成退款确认。"""
    message = _latest_user_message(state)
    text = (message.get_text_content() if message else "").strip().strip("。！!？?~～ ")
    if text in ("确认退款", "确认申请退款"):
        return True
    return bool(_REFUND_REQUEST_RE.search(text) and not _INQUIRY_RE.search(text))


_REFUNDABLE_STATUS = {"待发货", "已发货", "已签收"}
_UNREFUNDABLE_REASON = {
    "待付款": "订单尚未付款，可直接取消订单，无需退款",
    "已完成": "订单已完成超过售后时效，如有质量问题可创建工单由专员处理",
    "已取消": "订单已取消，无需退款",
    "退款中": "该订单退款处理中，请耐心等待",
    "已退款": "该订单已完成退款，请勿重复申请",
}


async def check_refund_policy(order_id: str, _agent_state: AgentState) -> dict:
    """检查指定订单是否满足退款 / 退货条件，并给出可操作的建议。发起退款前应先调用本工具确认资格。

    Args:
        order_id: 完整的订单号，例如 "SO20260810001"。
    """
    order = await order_store.find_by_id(order_id)
    if not order:
        _agent_state.middle_context.pop(_PENDING_KEY, None)
        return {"found": False, "message": f"未查询到订单 {order_id.strip().upper()}"}

    status = order.get("status", "")
    if status in _REFUNDABLE_STATUS:
        suggestion = (
            "订单未发货，可全额退款，预计 1-3 个工作日原路退回"
            if status == "待发货"
            else "可申请退货退款：商品完好且签收 7 天内支持七天无理由；商家签收退货并验收后 1-3 个工作日退款"
        )
        source_message = _latest_user_message(_agent_state)
        _agent_state.middle_context[_PENDING_KEY] = {
            "order_id": order["order_id"],
            "amount": order.get("amount"),
            "session_id": _agent_state.session_id,
            "source_message_id": source_message.id if source_message else None,
            "expires_at": (datetime.now() + _PENDING_TTL).isoformat(),
        }
        return {
            "found": True,
            "refundable": True,
            "order_id": order["order_id"],
            "order_status": status,
            "amount": order.get("amount"),
            "rule": suggestion,
        }
    _agent_state.middle_context.pop(_PENDING_KEY, None)
    return {
        "found": True,
        "refundable": False,
        "order_status": status,
        "reason": _UNREFUNDABLE_REASON.get(status, "当前状态不支持退款"),
    }


async def apply_refund(order_id: str, reason: str, _agent_state: AgentState) -> dict:
    """为订单发起退款 / 退货退款申请（写操作）。调用前必须由当前会话的资格检查生成有效确认快照。

    Args:
        order_id: 完整的订单号。
        reason: 用户说明的退款原因，例如 "拍错了" 或 "商品破损"。
    """
    if not _has_explicit_refund_confirmation(_agent_state):
        return {"success": False, "message": "请明确回复「确认退款」后再提交申请"}

    order = await order_store.find_by_id(order_id)
    if not order:
        return {"success": False, "message": f"未查询到订单 {order_id.strip().upper()}"}

    pending = _agent_state.middle_context.get(_PENDING_KEY)
    if not pending:
        return {"success": False, "message": "请先查询退款资格并明确确认，再提交申请"}
    user_messages = [msg for msg in _agent_state.context if msg.role == "user"]
    current_message = user_messages[-1] if user_messages else None
    source_matches = bool(current_message and pending.get("source_message_id") == current_message.id)
    # 允许紧接政策提示后的明确确认；中间插入其他用户消息后，旧快照失效。
    next_turn_confirmation = (
        len(user_messages) >= 2
        and pending.get("source_message_id") == user_messages[-2].id
        and current_message is not None
        and (current_message.get_text_content() or "").strip().strip("。！!？?~～ ")
        in ("确认退款", "确认申请退款")
    )
    if (
        pending.get("session_id") != _agent_state.session_id
        or pending.get("order_id") != order["order_id"]
        or not (source_matches or next_turn_confirmation)
    ):
        return {"success": False, "message": "退款确认与当前会话或订单不匹配，请重新查询资格并确认"}
    try:
        expired = datetime.fromisoformat(pending["expires_at"]) < datetime.now()
    except (KeyError, TypeError, ValueError):
        expired = True
    if expired:
        _agent_state.middle_context.pop(_PENDING_KEY, None)
        return {"success": False, "message": "退款确认已过期，请重新查询资格并确认"}
    if pending.get("amount") != order.get("amount"):
        _agent_state.middle_context.pop(_PENDING_KEY, None)
        return {"success": False, "message": "退款金额已变化，请重新查询资格并确认"}

    status = order.get("status", "")
    if status not in _REFUNDABLE_STATUS:
        _agent_state.middle_context.pop(_PENDING_KEY, None)
        return {
            "success": False,
            "message": _UNREFUNDABLE_REASON.get(status, "当前状态不支持退款"),
        }

    refund_type = "仅退款" if status == "待发货" else "退货退款"
    ticket = await ticket_store.create(
        title=f"退款申请（{refund_type}）",
        detail=f"订单 {order['order_id']} 申请{refund_type}，原因：{reason}",
        category="refund",
        order_id=order["order_id"],
        priority="high",
    )
    await order_store.update(order_id, status="退款中")
    _agent_state.middle_context.pop(_PENDING_KEY, None)
    return {
        "success": True,
        "refund_type": refund_type,
        "amount": order.get("amount"),
        "ticket_id": ticket["ticket_id"],
        "message": (
            f"{refund_type}申请已提交（工单 {ticket['ticket_id']}），"
            f"金额 {order.get('amount')} 元。待商家审核后 1-3 个工作日原路退回"
        ),
    }


async def cancel_order(order_id: str, reason: str = "") -> dict:
    """取消未发货订单（写操作）。仅「待付款 / 待发货」状态可取消；已发货订单请改用退款流程。

    Args:
        order_id: 完整的订单号。
        reason: 取消原因，可为空。
    """
    order = await order_store.find_by_id(order_id)
    if not order:
        return {"found": False, "message": f"未查询到订单 {order_id.strip().upper()}"}

    status = order.get("status", "")
    if status not in {"待付款", "待发货"}:
        return {
            "success": False,
            "message": f"订单当前状态为「{status}」，无法直接取消，可走退款流程",
        }

    updated = await order_store.update(
        order_id,
        status="已取消",
        cancelled_at=now_cn(),
        cancel_reason=reason,
    )
    return {
        "success": True,
        "order_id": updated["order_id"],
        "message": (
            f"订单 {updated['order_id']} 已取消；"
            + ("实付金额将 1-3 个工作日原路退回" if status == "待发货" else "未付款无需退款")
        ),
    }