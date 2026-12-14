# -*- coding: utf-8 -*-
"""售后 / 退款 / 取消订单工具。"""
import re
import uuid
from datetime import datetime, timedelta

from agentscope.message import Msg
from agentscope.state import AgentState

from ..auth import confirm_write, identity_from_state
from ..config import get_settings
from ..store.mock_store import now_cn, order_store, ticket_store

_PENDING_KEY = "pending_refund"
_LAST_KEY = "last_refund"
_PENDING_TTL = timedelta(minutes=10)
_CONFIRMATIONS = {"确认退款", "确认申请退款"}
_REFUND_REQUEST_RE = re.compile(
    r"(?:帮我|给我|我要|我想|把).*(?:退款|退货|退钱|退掉|退了|退吧|退$)"
    r"|^(?:请|现在)?(?:申请|办理)(?:退款|退货)"
    r"|(?:帮我退|退了吧|退吧)"
)
_NON_REQUEST_RE = re.compile(
    r"不要|不用|不需要|不想|不退款|别退|无需|无须|取消退款|撤销|暂缓|先不|暂不|不申请|不办理|停止"
    r"|能退|可以退|可退|行不行|条件|规则|支持退|进度|状态|什么时候|多久|怎么|如何|吗|么|[？?]"
    r"|想知道|想了解|想问|已申请|已经|之前"
)


def is_refund_confirmation(text: str) -> bool:
    return text.strip().strip("。！!~～ ") in _CONFIRMATIONS


def is_refund_request(text: str) -> bool:
    text = text.strip().rstrip("。！!~～ ")
    if _NON_REQUEST_RE.search(text):
        return False
    return text in {"退款", "退货", "退钱", "申请退款", "申请退货"} or bool(_REFUND_REQUEST_RE.search(text))


def _latest_user_message(state: AgentState) -> Msg | None:
    for msg in reversed(state.context):
        if msg.role == "user":
            return msg
    return None


_REFUNDABLE_STATUS = {"待发货", "已发货", "已签收"}
_UNREFUNDABLE_REASON = {
    "待付款": "订单尚未付款，可直接取消订单，无需退款",
    "已完成": "订单已完成超过售后时效，如有质量问题可创建工单由专员处理",
    "已取消": "订单已取消，无需退款",
    "退款中": "该订单退款处理中，请耐心等待",
    "已退款": "该订单已完成退款，请勿重复申请",
}


async def check_refund_policy(order_id: str, **injected: AgentState) -> dict:
    """检查指定订单是否满足退款 / 退货条件，并给出可操作的建议。发起退款前应先调用本工具确认资格。

    Args:
        order_id: 完整的订单号，例如 "SO20260810001"。
    """
    # FunctionTool omits **kwargs from the public schema; Toolkit supplies this key.
    _agent_state = injected["_agent_state"]
    source_message = _latest_user_message(_agent_state)
    if source_message and is_refund_confirmation(source_message.get_text_content() or ""):
        return {"refundable": False, "reason": "确认时请使用上一轮退款资格查询结果"}
    identity = identity_from_state(_agent_state)
    order = await order_store.find_by_id(order_id)
    if not order or order.get("user_id") != identity.user_id:
        _agent_state.middle_context.pop(_PENDING_KEY, None)
        return {"found": False, "message": f"未查询到订单 {order_id.strip().upper()}"}

    status = order.get("status", "")
    if status in _REFUNDABLE_STATUS:
        suggestion = (
            "订单未发货，可全额退款，预计 1-3 个工作日原路退回"
            if status == "待发货"
            else "可申请退货退款：商品完好且签收 7 天内支持七天无理由；商家签收退货并验收后 1-3 个工作日退款"
        )
        confirmation = {
            "order_id": order["order_id"],
            "amount": order.get("amount"),
            "operation_id": uuid.uuid4().hex,
            "order_status": status,
            "refund_type": "仅退款" if status == "待发货" else "退货退款",
            "session_id": _agent_state.session_id,
            "user_id": identity.user_id,
            "source_message_id": source_message.id if source_message else None,
            "expires_at": (datetime.now() + _PENDING_TTL).isoformat(),
        }
        await ticket_store.remember_refund(confirmation)
        _agent_state.middle_context[_PENDING_KEY] = confirmation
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


async def apply_refund(order_id: str, reason: str, **injected: AgentState) -> dict:
    """为订单发起退款 / 退货退款申请（写操作）。调用前必须由当前会话的资格检查生成有效确认快照。

    Args:
        order_id: 完整的订单号。
        reason: 用户说明的退款原因，例如 "拍错了" 或 "商品破损"。
    """
    _agent_state = injected["_agent_state"]
    user_messages = [msg for msg in _agent_state.context if msg.role == "user"]
    if not user_messages:
        return {"success": False, "message": "请明确回复「确认退款」后再提交申请"}
    current_message = user_messages[-1]
    text = current_message.get_text_content() or ""
    explicit_confirmation = is_refund_confirmation(text)
    if not (explicit_confirmation or is_refund_request(text)):
        return {"success": False, "message": "请明确回复「确认退款」后再提交申请"}

    identity = identity_from_state(_agent_state)
    order = await order_store.find_by_id(order_id)
    if not order or order.get("user_id") != identity.user_id:
        return {"success": False, "message": f"未查询到订单 {order_id.strip().upper()}"}

    pending = _agent_state.middle_context.get(_PENDING_KEY)
    if not pending:
        last = _agent_state.middle_context.get(_LAST_KEY)
        if (last and "result" in last and last["message_id"] == current_message.id
                and last["confirmation"]["order_id"] == order["order_id"]):
            return last["result"]
        return {"success": False, "message": "请先查询退款资格并明确确认，再提交申请"}
    source_matches = not explicit_confirmation and pending.get("source_message_id") == current_message.id
    # 连续确认可以重试同一快照，其他用户消息仍会使旧快照失效。
    previous_request = None
    if explicit_confirmation:
        previous_request = next((
            msg for msg in reversed(user_messages[:-1])
            if not is_refund_confirmation(msg.get_text_content() or "")
        ), None)
    next_turn_confirmation = previous_request is not None and pending["source_message_id"] == previous_request.id
    if (
        pending.get("session_id") != _agent_state.session_id
        or pending.get("user_id") != identity.user_id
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

    refund_type = pending["refund_type"]
    operation_id = str(pending["operation_id"])
    try:
        outcome = await ticket_store.apply_refund_atomically(
            user_id=identity.user_id,
            operation_id=operation_id,
            session_id=_agent_state.session_id,
            amount=pending["amount"],
            title=f"退款申请（{refund_type}）",
            detail=f"订单 {order['order_id']} 申请{refund_type}，原因：{reason}",
            order_id=order["order_id"],
            approval_required=get_settings().refund_approval_enabled,
        )
    except (ValueError, LookupError) as exc:
        _agent_state.middle_context.pop(_PENDING_KEY, None)
        return {"success": False, "message": str(exc)}
    return _record_refund_result(_agent_state, current_message, pending, outcome)


async def replay_refund(state: AgentState, message: Msg) -> str | None:
    """读取同一会话中连续重试的退款回执。"""
    pending = state.middle_context.get(_PENDING_KEY)
    last = state.middle_context.get(_LAST_KEY)
    if not pending and not last:
        return None

    text = message.get_text_content() or ""
    explicit = is_refund_confirmation(text)
    confirmation = None
    for previous in reversed(state.context):
        if previous.role != "user":
            continue
        previous_text = previous.get_text_content() or ""
        if explicit and is_refund_confirmation(previous_text):
            if last and previous.id == last["message_id"]:
                confirmation = last["confirmation"]
                break
            continue
        if not explicit and previous_text != text:
            break
        if not explicit and last and previous.id == last["message_id"]:
            confirmation = last["confirmation"]
        elif pending and previous.id == pending["source_message_id"]:
            # 事务可能已经提交，而中断的工具尚未更新会话状态。
            confirmation = pending
        break
    if confirmation is None:
        return None

    identity = identity_from_state(state)
    outcome = await ticket_store.refund_outcome(
        operation_id=confirmation["operation_id"],
        session_id=state.session_id,
        user_id=identity.user_id,
        order_id=confirmation["order_id"],
    )
    if outcome is None:
        return None
    return _record_refund_result(state, message, confirmation, outcome)["message"]


_APPROVAL_SUMMARY = {
    "pending": "退款申请已提交，等待管理员审批",
    "rejected": "退款申请未获批准",
    "expired": "退款审批已超时",
    "invalidated": "订单已变化，退款申请无法继续",
    "approved": "退款申请已获批准",
}
_PROGRESS_QUERY = re.compile(
    r"(?:请)?(?:查询|查看|查一下)?\s*(?:订单\s*)?(?:(SO\d{8,})\s*)?的?退款(?:审批)?(?:进度|状态)[？?。]?",
    re.IGNORECASE,
)


async def refund_progress(state, text: str) -> str | None:
    """只处理明确的进度查询，不经过模型或退款写入工具。"""
    match = _PROGRESS_QUERY.fullmatch(text.strip())
    if not match:
        return None
    identity = identity_from_state(state)
    approvals = await ticket_store.list_refund_approvals(user_id=identity.user_id)
    if match[1]:
        approvals = [a for a in approvals if a["order_id"] == match[1].upper()]
    if not approvals:
        return "当前账号未查到对应的退款审批记录。"
    lines = []
    for item in approvals[:3]:
        line = f"订单 {item['order_id']} · {_APPROVAL_SUMMARY[item['status']]}。"
        if item.get("ticket_id"):
            line += f"工单 {item['ticket_id']} 已创建，实际到账情况请以支付渠道为准。"
        lines.append(line)
    if len(approvals) > 3:
        lines.append("这里只展示最近 3 笔，展开聊天页的「退款审批」可查看全部记录。")
    return "\n".join(lines)


def _record_refund_result(state, message, confirmation, outcome):
    if state.middle_context.get(_PENDING_KEY) == confirmation:
        state.middle_context.pop(_PENDING_KEY)
    if "approval_id" in outcome:
        approval_id = outcome["approval_id"]
        status = outcome["status"]
        summary = _APPROVAL_SUMMARY[status]
        result = {
            "success": status in {"pending", "approved"},
            "approval_id": approval_id,
            "approval_status": status,
            "message": f"{summary}（审批编号 {approval_id}）。",
        }
        if "ticket_id" in outcome:
            result["ticket_id"] = outcome["ticket_id"]
            result["message"] += f"工单 {outcome['ticket_id']} 已创建。"
        if status in {"expired", "invalidated"}:
            result["message"] += f"如需重新申请，请先问「{outcome['order_id']} 可以退款吗？」，再回复「确认退款」。"
    else:
        refund_type = confirmation["refund_type"]
        result = {
            "success": True,
            "refund_type": refund_type,
            "amount": outcome["amount"],
            "ticket_id": outcome["ticket_id"],
            "message": (
                f"{refund_type}申请已提交（工单 {outcome['ticket_id']}），"
                f"金额 {outcome['amount']} 元。待商家审核后 1-3 个工作日原路退回"
            ),
        }

    state.middle_context[_LAST_KEY] = {
        "confirmation": confirmation, "message_id": message.id, "result": result,
    }
    return result


async def cancel_order(order_id: str, reason: str = "", **injected) -> dict:
    """取消未发货订单（写操作）。仅「待付款 / 待发货」状态可取消；已发货订单请改用退款流程。

    Args:
        order_id: 完整的订单号。
        reason: 取消原因，可为空。
    """
    identity = identity_from_state(injected["_agent_state"])
    order = await order_store.find_by_id(order_id)
    if not order or order.get("user_id") != identity.user_id:
        return {"found": False, "message": f"未查询到订单 {order_id.strip().upper()}"}

    status = order.get("status", "")
    if status not in {"待付款", "待发货"}:
        return {
            "success": False,
            "message": f"订单当前状态为「{status}」，无法直接取消，可走退款流程",
        }

    confirmation = confirm_write(injected["_agent_state"], f"取消订单 {order['order_id']}")
    if confirmation:
        return confirmation
    updated = await order_store.update(
        order_id,
        expected={"user_id": identity.user_id, "status": status},
        status="已取消",
        cancelled_at=now_cn(),
        cancel_reason=reason,
    )
    if updated is None:
        return {"success": False, "message": "订单状态已变化，请重新查询"}
    return {
        "success": True,
        "order_id": updated["order_id"],
        "message": (
            f"订单 {updated['order_id']} 已取消；"
            + ("实付金额将 1-3 个工作日原路退回" if status == "待发货" else "未付款无需退款")
        ),
    }
