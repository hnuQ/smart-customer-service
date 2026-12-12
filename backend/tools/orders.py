# -*- coding: utf-8 -*-
"""订单与物流查询工具。"""
from ..auth import identity_from_state
from ..store.mock_store import order_store


def _brief(order: dict) -> dict:
    """将订单精简为适合大模型阅读的字段。"""
    return {
        "order_id": order.get("order_id"),
        "items": order.get("items"),
        "amount": order.get("amount"),
        "status": order.get("status"),
        "created_at": order.get("created_at"),
        "signed_at": order.get("signed_at"),
        "address": order.get("address"),
    }


async def _owned_order(order_id: str, identity) -> dict:
    order = await order_store.find_by_id(order_id)
    if not order or order.get("user_id") != identity.user_id:
        return {"found": False, "message": f"未查询到订单 {order_id.strip().upper()}"}
    return {"found": True, "order": order}


async def query_order(order_id: str, **injected) -> dict:
    """按订单号查询订单详情（商品、金额、状态、收货地址）。订单号形如 SO20260810001，可从用户消息中获取；若没有订单号，请先用 list_recent_orders 找到对应订单。

    Args:
        order_id: 完整的订单号，例如 "SO20260810001"。
    """
    result = await _owned_order(order_id, identity_from_state(injected["_agent_state"]))
    if not result["found"]:
        return {
            "found": False,
            "message": f"未查询到订单 {order_id.strip().upper()}，请核对订单号后重试",
        }
    return {"found": True, "order": _brief(result["order"])}


async def list_recent_orders(phone_tail: str, **injected) -> dict:
    """按收货手机号后四位列出该用户最近的订单（最多 5 条），用于在用户提供手机号后定位订单。

    Args:
        phone_tail: 收货手机号后四位数字，例如 "3721"。
    """
    identity = identity_from_state(injected["_agent_state"])
    orders = await order_store.find_by_user(identity.user_id)
    if phone_tail.strip()[-4:] != identity.phone_tail:
        return {"found": False, "message": "手机号后四位与当前登录账号不一致"}
    orders = sorted(orders, key=lambda o: o.get("created_at", ""), reverse=True)
    if not orders:
        return {
            "found": False,
            "message": f"未找到手机号后四位为 {phone_tail} 的订单，请确认后重试",
        }
    return {
        "found": True,
        "count": len(orders),
        "orders": [_brief(o) for o in orders[:5]],
    }


async def track_logistics(order_id: str, **injected) -> dict:
    """查询订单的物流信息与轨迹（承运公司、运单号、最新物流节点）。仅已发货订单有物流信息。

    Args:
        order_id: 完整的订单号，例如 "SO20260810001"。
    """
    result = await _owned_order(order_id, identity_from_state(injected["_agent_state"]))
    if not result["found"]:
        return {"found": False, "message": f"未查询到订单 {order_id.strip().upper()}"}
    order = result["order"]

    logistics = order.get("logistics")
    if not logistics:
        return {
            "found": True,
            "has_logistics": False,
            "order_status": order.get("status"),
            "message": f"订单当前状态为「{order.get('status')}」，暂无物流信息",
        }

    timeline = logistics.get("timeline") or []
    return {
        "found": True,
        "has_logistics": True,
        "order_status": order.get("status"),
        "company": logistics.get("company"),
        "tracking_no": logistics.get("tracking_no"),
        "latest": timeline[-1] if timeline else None,
        "timeline": timeline[-5:],
    }