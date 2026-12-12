# -*- coding: utf-8 -*-
"""售前购买工具：商品浏览 / 购物车 / 下单 / 支付。"""
import hashlib
import json

from ..auth import confirm_write, identity_from_state
from ..store.mock_store import IdempotencyConflict, cart_store, order_store, product_store, user_store


def _product_brief(p: dict) -> dict:
    """商品精简字段。"""
    return {
        "sku": p.get("sku"),
        "name": p.get("name"),
        "category": p.get("category"),
        "price": p.get("price"),
        "stock": p.get("stock"),
        "spec": p.get("spec", ""),
    }


async def list_products(keyword: str = "", category: str = "") -> dict:
    """浏览 / 搜索在售商品列表。用户想买东西、问有没有某类商品时使用；可给出关键词或商品分类缩小范围。

    Args:
        keyword: 商品名称或描述中的关键词，例如 "耳机"、"保温杯"，可为空。
        category: 商品分类，如 "数码影音" / "女装" / "家居日用" / "美妆个护" / "家居家纺"，可为空。
    """
    products = await product_store.search(keyword=keyword, category=category)
    if not products:
        return {
            "found": False,
            "message": "抱歉，没有找到符合条件的商品，您可以换个关键词，或提供手机号后四位由客服为您推荐",
        }
    return {
        "found": True,
        "count": len(products),
        "products": [_product_brief(p) for p in products],
    }


async def query_product(sku: str) -> dict:
    """查询单个商品的详细信息（价格、库存、规格、介绍）。用户在选商品、问价格 / 库存时使用。

    Args:
        sku: 商品货号，例如 "P1001"，可从商品列表中获得。
    """
    p = await product_store.find_by_sku(sku)
    if not p:
        return {"found": False, "message": f"未找到货号 {sku.strip().upper()} 的商品，请核对后重试"}
    return {"found": True, "product": p}


def _check_phone(phone_tail: str, identity) -> bool:
    return phone_tail.strip()[-4:] == identity.phone_tail


async def view_cart(phone_tail: str, **injected) -> dict:
    """查看用户购物车：汇总商品、数量与总金额。购物车按收货手机号后四位定位，需先取得该信息。

    Args:
        phone_tail: 收货手机号后四位，例如 "3721"。
    """
    identity = identity_from_state(injected["_agent_state"])
    if not _check_phone(phone_tail, identity):
        return {"found": False, "message": "手机号后四位与当前登录账号不一致"}
    phone_tail = identity.phone_tail
    rows = await cart_store.get(identity.user_id)
    if not rows:
        return {"found": True, "empty": True, "message": "购物车还是空的呢，需要我先帮您挑几件商品吗？"}
    detail = []
    total = 0.0
    for row in rows:
        p = await product_store.find_by_sku(row["sku"])
        if not p:
            continue
        subtotal = p["price"] * row["qty"]
        total += subtotal
        detail.append({
            "sku": p["sku"],
            "name": p["name"],
            "price": p["price"],
            "qty": row["qty"],
            "subtotal": round(subtotal, 2),
        })
    return {
        "found": True,
        "empty": False,
        "total": round(total, 2),
        "items": detail,
    }


async def add_to_cart(phone_tail: str, sku: str, qty: int = 1, **injected) -> dict:
    """把商品加入购物车（写操作）。用户确认要购买某商品时使用，需商品货号与手机号后四位。

    Args:
        phone_tail: 收货手机号后四位。
        sku: 商品货号，例如 "P1001"。
        qty: 购买数量，默认 1。
    """
    identity = identity_from_state(injected["_agent_state"])
    if not _check_phone(phone_tail, identity):
        return {"success": False, "message": "手机号后四位与当前登录账号不一致"}
    phone_tail = identity.phone_tail
    p = await product_store.find_by_sku(sku)
    if not p:
        return {"found": False, "message": f"未找到货号 {sku.strip().upper()} 的商品"}
    qty = max(1, int(qty))
    if p.get("stock", 0) < qty:
        return {"success": False, "message": f"「{p['name']}」库存仅剩 {p['stock']} 件，请减少数量"}
    await cart_store.add(identity.user_id, sku, qty)
    return {
        "success": True,
        "sku": p["sku"],
        "name": p["name"],
        "qty": qty,
        "unit_price": p["price"],
        "message": f"已将「{p['name']}」x{qty} 加入购物车，需要的话我可以帮您结账下单",
    }


async def update_cart_item(phone_tail: str, sku: str, qty: int, **injected) -> dict:
    """修改购物车内某商品的数量；数量设为 0 则移除该商品（写操作）。

    Args:
        phone_tail: 收货手机号后四位。
        sku: 商品货号。
        qty: 新数量，0 表示移除。
    """
    identity = identity_from_state(injected["_agent_state"])
    if not _check_phone(phone_tail, identity):
        return {"success": False, "message": "手机号后四位与当前登录账号不一致"}
    phone_tail = identity.phone_tail
    await cart_store.update(identity.user_id, sku, qty)
    cart = await view_cart(phone_tail, _agent_state=injected["_agent_state"])
    return {"success": True, "cart": cart}


def _digest(*values):
    payload = json.dumps(values, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


async def replay_checkout(state, text):
    """在模型看到空购物车之前恢复已提交的回执。"""
    text = text.strip()
    attempt = state.middle_context.get("checkout_attempt")
    if text.startswith("确认下单 "):
        user_id = identity_from_state(state).user_id
        operation_id = _digest(user_id, text)
    elif attempt and attempt["text"] == text:
        user_id = identity_from_state(state).user_id
        operation_id = attempt["id"]
    else:
        state.middle_context.pop("checkout_attempt", None)
        return None
    receipt = await order_store.checkout_receipt(operation_id, user_id)
    if receipt:
        return _order_result(receipt["order"], receipt["intent"]["coupon"])["message"]


async def place_order(
    phone_tail: str,
    address: str,
    items: list[dict] | None = None,
    use_coupon: bool = False,
    **injected,
) -> dict:
    """提交订单（写操作）。把购物车（或指定商品）转为待付款订单并返回订单号。下单前应确认收货地址与商品明细、金额。

    Args:
        phone_tail: 收货手机号后四位，用于定位用户与购物车。
        address: 收货地址，下单必需。
        items: 若为空则使用当前购物车；也可传入 [{\"sku\": \"P1001\", \"qty\": 1}] 直接指定商品。
        use_coupon: 是否使用用户可用优惠券，默认 False。
    """
    identity = identity_from_state(injected["_agent_state"])
    if not _check_phone(phone_tail, identity):
        return {"success": False, "message": "手机号后四位与当前登录账号不一致"}
    phone_tail = identity.phone_tail
    address = address.strip()
    if (not any(char.isalpha() for char in address)
            or address.startswith(("手机号", "手机尾号", "电话", "还没", "暂未", "待补充"))
            or address in {"默认地址", "同上"}):
        return {"success": False, "message": "请提供完整的收货地址后再下单"}
    state = injected["_agent_state"]
    message = next((m for m in reversed(state.context) if m.role == "user"), None)
    if not message:
        return {"success": False, "message": "请先核对下单内容"}
    text = (message.get_text_content() or "").strip()
    demo = state.middle_context.get("_demo") is True
    operation_id = _digest(identity.user_id, message.id if demo else text)
    request_key = _digest(address, items or [], use_coupon)
    # 先取快照。若并发提交已清空购物车，随后必能读到同一事务的回执；
    # 若在查回执之后才提交，create 会在写事务内再次检查操作编号。
    cart = None if items else await cart_store.snapshot(identity.user_id)
    previous = await order_store.checkout_receipt(operation_id, identity.user_id)
    if previous:
        if previous["intent"]["request_key"] != request_key:
            return {"success": False, "message": "下单内容已变化，请重新确认"}
        return _order_result(previous["order"], previous["intent"]["coupon"])

    sku_rows = items or cart["items"]
    if not sku_rows:
        return {"success": False, "message": "购物车是空的，请先加入商品再下单"}

    detail, amount = [], 0.0
    for row in sku_rows:
        p = await product_store.find_by_sku(row["sku"])
        if not p:
            return {"success": False, "message": f"货号 {row['sku']} 的商品不存在，请移除后重试"}
        qty = max(1, int(row.get("qty", 1)))
        if p.get("stock", 0) < qty:
            return {"success": False, "message": f"「{p['name']}」库存不足"}
        subtotal = round(p["price"] * qty, 2)
        amount += subtotal
        detail.append({"sku": p["sku"], "name": p["name"], "qty": qty, "price": p["price"]})
    amount = round(amount, 2)

    coupon = None
    # 优惠券按可信用户ID查询，避免手机尾号碰撞导致串用其他用户权益。
    user = await user_store.find_by_id(identity.user_id)
    if use_coupon and user:
        for c in user.get("coupons", []):
            parsed = _parse_coupon(c.get("title", ""))
            if parsed and amount >= parsed["threshold"]:
                amount = round(amount - parsed["discount"], 2)
                coupon = {"title": c["title"], "discount": parsed["discount"]}
                break

    summary = "、".join(f"{line['name']}×{line['qty']}" for line in detail)
    revision = cart["revision"] if cart else None
    # 即使商品和总价相同，重新加购或新发起的指定商品订单也要重新确认。
    if not demo and not text.startswith("确认下单 "):
        state.middle_context["checkout_source"] = message.id
    source = state.middle_context.get("checkout_source", message.id)
    ref = _digest(source, revision, detail, request_key, coupon)[:16]
    confirmation = confirm_write(state, f"下单 [{ref}] {summary} 合计{amount}元 地址 {address}")
    if confirmation:
        state.middle_context["checkout_source"] = source
        return confirmation
    state.middle_context["checkout_attempt"] = {"id": operation_id, "text": text}
    try:
        order = await order_store.create(
            user_id=identity.user_id, phone_tail=phone_tail, items=detail, amount=amount,
            address=address, operation_id=operation_id, cart_revision=revision,
            coupon=coupon, request_key=request_key,
        )
    except IdempotencyConflict as exc:
        return {"success": False, "message": str(exc)}
    return _order_result(order, coupon)


def _order_result(order, coupon):
    return {
        "success": True,
        "order_id": order["order_id"],
        "amount": order["amount"],
        "status": order["status"],
        "coupon": coupon,
        "message": (
            f"订单 {order['order_id']} 已生成，应付 {order['amount']} 元，"
            "确认后我可以帮您完成支付"
            + (f"（已使用优惠券：{coupon['title']}）" if coupon else "")
        ),
    }


def _parse_coupon(title: str) -> dict | None:
    """解析 "满X减Y" 形式的优惠券标题。"""
    import re

    m = re.search(r"满\s*(\d+)\s*减\s*(\d+)", title or "")
    if not m:
        return None
    return {"threshold": float(m.group(1)), "discount": float(m.group(2))}


async def pay_order(order_id: str, method: str = "模拟支付", **injected) -> dict:
    """完成待付款订单的支付（写操作），将订单状态从待付款更新为待发货。

    Args:
        order_id: 订单号，例如 "SO20260810001"。
        method: 支付方式，默认模拟支付。
    """
    identity = identity_from_state(injected["_agent_state"])
    order = await order_store.find_by_id(order_id)
    if not order or order.get("user_id") != identity.user_id:
        return {"found": False, "message": f"未查询到订单 {order_id.strip().upper()}"}
    if order.get("status") != "待付款":
        return {
            "success": False,
            "message": f"订单当前状态为「{order.get('status')}」，无需或无法支付",
        }
    confirmation = confirm_write(injected["_agent_state"], f"支付 {order['order_id']} {order['amount']}元 {method}")
    if confirmation:
        return confirmation
    if not await order_store.update(order_id, expected={"user_id": identity.user_id, "status": "待付款"}, status="待发货"):
        return {"success": False, "message": "订单状态已变化，请重新查询"}
    return {
        "success": True,
        "order_id": order["order_id"],
        "amount": order.get("amount"),
        "pay_method": method,
        "message": (
            f"订单 {order['order_id']} 已支付成功（{method}），"
            f"支付 {order.get('amount')} 元，商家将尽快为您发货"
        ),
    }
