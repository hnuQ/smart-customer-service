# -*- coding: utf-8 -*-
"""演示业务仓库。订单、购物车与工单使用 SQLite，其他数据沿用 JSON。"""
import asyncio
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from ..auth import default_ticket_group
from ..telemetry import operation
from . import business_db

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_TZ_CN = timezone(timedelta(hours=8))
_REFUND_APPROVALS = "refund_approvals"
_REFUND_APPROVAL_WINDOW = timedelta(hours=24)

# 文件级互斥锁（进程内）
_locks: dict[str, asyncio.Lock] = {}


class IdempotencyConflict(ValueError):
    """同一操作 ID 的请求内容与首次记录不一致。"""


def _approval_now():
    return datetime.now(timezone.utc)


def _expire_refund_approval(db, approval, now):
    if approval["status"] == "pending" and datetime.fromisoformat(approval["expires_at"]) <= now:
        approval.update(status="expired", decided_at=now.isoformat())
        business_db.save(db, _REFUND_APPROVALS, approval["approval_id"], approval)
    return approval


def _check_refund_order(order, snapshot):
    if not order or order.get("user_id") != snapshot["user_id"]:
        raise LookupError("未查询到该订单")
    if order["amount"] != snapshot["amount"]:
        raise IdempotencyConflict("退款金额已变化，请重新确认")
    if order["status"] != snapshot["order_status"]:
        raise ValueError("订单状态已变化，请重新确认")
    if order["status"] not in {"待发货", "已发货", "已签收"}:
        raise ValueError("订单当前状态不支持退款")


def _replace_json_atomically(path: Path, payload: str) -> None:
    """同目录临时文件 + 原子替换，避免半份 JSON 落盘。"""
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _lock_for(name: str) -> asyncio.Lock:
    if name not in _locks:
        _locks[name] = asyncio.Lock()
    return _locks[name]


def now_cn() -> str:
    """当前北京时间，精确到分钟。"""
    return datetime.now(_TZ_CN).strftime("%Y-%m-%d %H:%M")


async def _read_json(name: str) -> Any:
    path = _DATA_DIR / name
    with operation("json.read", "storage"):
        text = await asyncio.to_thread(path.read_text, encoding="utf-8-sig")
        return json.loads(text)


async def _write_json(name: str, data: Any) -> None:
    path = _DATA_DIR / name
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    with operation("json.write", "storage"):
        await asyncio.to_thread(_replace_json_atomically, path, payload)


class OrderStore:
    """订单数据访问。"""

    def __init__(self, filename: str = "orders.json") -> None:
        self._filename = filename

    async def all(self) -> list[dict]:
        return await asyncio.to_thread(business_db.all_records, _DATA_DIR, self._filename, "order_id")

    async def find_by_id(self, order_id: str) -> dict | None:
        order_id = order_id.strip().upper()
        for order in await self.all():
            if str(order.get("order_id", "")).upper() == order_id:
                return order
        return None

    async def find_by_user(self, user_id: str) -> list[dict]:
        return [
            order
            for order in await self.all()
            if order.get("user_id") == user_id
        ]

    async def find_by_phone_tail(self, phone_tail: str) -> list[dict]:
        phone_tail = phone_tail.strip()[-4:]
        return [
            order
            for order in await self.all()
            if str(order.get("phone_tail", "")) == phone_tail
        ]

    async def checkout_receipt(self, operation_id: str, user_id: str):
        def read():
            with business_db.transaction(_DATA_DIR) as db:
                receipt = business_db.get(db, "checkouts", operation_id)
                if receipt and receipt["user_id"] == user_id:
                    return receipt

        return await asyncio.to_thread(read)

    async def create(
        self, *, user_id: str, phone_tail: str, items: list[dict], amount: float,
        address: str, operation_id: str, cart_revision: str | None,
        coupon=None, request_key: str = "",
    ) -> dict:
        """一个操作只创建一笔订单。指定商品下单不消费购物车。"""
        if not operation_id:
            raise ValueError("缺少下单操作编号")
        details = dict(user_id=user_id, phone_tail=phone_tail, items=items,
                       amount=round(amount, 2), address=address)
        intent = dict(details=details, revision=cart_revision, coupon=coupon, request_key=request_key)

        def create_order():
            with business_db.transaction(_DATA_DIR, (self._filename, "order_id")) as db:
                previous = business_db.get(db, "checkouts", operation_id)
                if previous:
                    if previous["intent"] != intent:
                        raise IdempotencyConflict("下单内容与原操作不一致，请重新确认")
                    return previous["order"]

                if cart_revision is not None:
                    cart = cart_store.load(db, user_id)
                    expected = [{"sku": item["sku"], "qty": item["qty"]} for item in items]
                    if not expected or cart["revision"] != cart_revision or cart["items"] != expected:
                        raise IdempotencyConflict("购物车已变化，请重新核对后下单")

                prefix = "SO" + datetime.now(_TZ_CN).strftime("%Y%m%d")
                rows = db.execute("SELECT id FROM records WHERE collection=? AND id LIKE ?",
                                  (self._filename, prefix + "%"))
                suffixes = (key[len(prefix):] for (key,) in rows)
                seq = 1 + max((int(s) for s in suffixes if s.isdigit()), default=0)
                order = dict(details, order_id=f"{prefix}{seq:03d}", status="待付款",
                             created_at=now_cn(), logistics=None)
                business_db.insert(db, self._filename, order["order_id"], order)
                if cart_revision is not None:
                    cart_store.save(db, user_id, [])
                business_db.insert(db, "checkouts", operation_id,
                                   dict(user_id=user_id, intent=intent, order=order))
                return order

        return await asyncio.to_thread(create_order)

    async def update(self, order_id: str, *, expected=None, **fields: Any) -> dict | None:
        return await asyncio.to_thread(business_db.update, _DATA_DIR, self._filename,
                                       "order_id", order_id.strip().upper(), fields, expected or {})


class ProductStore:
    """商品目录访问（products.json）。"""

    def __init__(self, filename: str = "products.json") -> None:
        self._filename = filename

    async def all(self) -> list[dict]:
        return await _read_json(self._filename)

    async def find_by_sku(self, sku: str) -> dict | None:
        sku = sku.strip().upper()
        for p in await self.all():
            if str(p.get("sku", "")).upper() == sku:
                return p
        return None

    async def search(self, keyword: str = "", category: str = "") -> list[dict]:
        keyword = (keyword or "").strip().lower()
        category = (category or "").strip()
        hits = []
        for p in await self.all():
            if category and p.get("category", "") != category:
                continue
            if keyword:
                hay = (p.get("name", "") + " " + p.get("desc", "") + " " + p.get("category", "")).lower()
                if keyword not in hay:
                    continue
            hits.append(p)
        return hits

    async def create(self, name: str, price: float, category: str = "", stock: int = 0, spec: str = "", desc: str = "") -> dict:
        p = {
            "sku": "P" + uuid.uuid4().hex[:4].upper(),
            "name": name,
            "category": category,
            "price": round(float(price), 2),
            "stock": int(stock),
            "spec": spec or "",
            "desc": desc or "",
        }
        async with _lock_for(self._filename):
            items = await _read_json(self._filename)
            items.append(p)
            await _write_json(self._filename, items)
        return p

    async def update(self, sku: str, **fields) -> dict | None:
        sku = sku.strip().upper()
        async with _lock_for(self._filename):
            items = await _read_json(self._filename)
            for p in items:
                if str(p.get("sku", "")).upper() == sku:
                    p.update(fields)
                    await _write_json(self._filename, items)
                    return p
        return None

    async def delete(self, sku: str) -> bool:
        sku = sku.strip().upper()
        async with _lock_for(self._filename):
            items = await _read_json(self._filename)
            kept = [p for p in items if str(p.get("sku", "")).upper() != sku]
            if len(kept) == len(items):
                return False
            await _write_json(self._filename, kept)
        return True


class CartStore:
    """首次按归属导入 JSON，此后所有读写与下单共享 SQLite。"""

    def __init__(self, filename: str = "cart.json") -> None:
        self._filename = filename

    def load(self, db, user_id):
        name = self._filename
        if not db.execute("SELECT 1 FROM imported WHERE collection=?", (name,)).fetchone():
            data = json.loads((_DATA_DIR / name).read_text(encoding="utf-8-sig")) or {}
            users = json.loads((_DATA_DIR / user_store._filename).read_text(encoding="utf-8-sig"))
            for tail in list(data):
                if len(tail) == 4 and tail.isdigit():
                    rows = data.pop(tail)
                    owners = [u["user_id"] for u in users if u.get("phone_tail") == tail]
                    if len(owners) == 1:
                        data.setdefault(owners[0], rows)
            for owner, rows in data.items():
                for row in rows:
                    row["sku"] = row["sku"].strip().upper()
                business_db.insert(db, name, owner, dict(items=rows, revision=uuid.uuid4().hex))
            db.execute("INSERT INTO imported VALUES (?)", (name,))
        cart = business_db.get(db, name, user_id)
        if cart is None:
            cart = dict(items=[], revision=uuid.uuid4().hex)
            business_db.insert(db, name, user_id, cart)
        return cart

    def save(self, db, user_id, rows):
        business_db.save(db, self._filename, user_id, dict(items=rows, revision=uuid.uuid4().hex))

    async def snapshot(self, user_id: str) -> dict:
        def read():
            with business_db.transaction(_DATA_DIR) as db:
                return self.load(db, user_id)
        return await asyncio.to_thread(read)

    async def get(self, user_id: str) -> list[dict]:
        return (await self.snapshot(user_id))["items"]

    async def _change(self, user_id, sku, qty, *, increment=False):
        def write():
            with business_db.transaction(_DATA_DIR) as db:
                rows = self.load(db, user_id)["items"]
                if sku is None:
                    rows.clear()
                else:
                    found = next((row for row in rows if row["sku"].upper() == sku), None)
                    if increment and not found:
                        rows.append({"sku": sku, "qty": qty})
                    elif found and qty <= 0:
                        rows.remove(found)
                    elif found:
                        found["qty"] = found["qty"] + qty if increment else qty
                self.save(db, user_id, rows)
                return rows
        return await asyncio.to_thread(write)

    async def add(self, user_id: str, sku: str, qty: int = 1) -> list[dict]:
        return await self._change(user_id, sku.strip().upper(), max(1, int(qty)), increment=True)

    async def update(self, user_id: str, sku: str, qty: int) -> list[dict]:
        return await self._change(user_id, sku.strip().upper(), int(qty))

    async def remove(self, user_id: str, sku: str) -> list[dict]:
        return await self.update(user_id, sku, 0)

    async def clear(self, user_id: str) -> None:
        await self._change(user_id, None, 0)


class UserStore:
    """用户数据访问。"""

    def __init__(self, filename: str = "users.json") -> None:
        self._filename = filename

    async def all(self) -> list[dict]:
        return await _read_json(self._filename)

    async def find_by_id(self, user_id: str) -> dict | None:
        for user in await self.all():
            if user.get("user_id") == user_id:
                return user
        return None


class FaqStore:
    """FAQ 知识库访问。"""

    def __init__(self, filename: str = "faq.json") -> None:
        self._filename = filename

    async def all(self) -> list[dict]:
        return await _read_json(self._filename)

    async def find_by_id(self, faq_id: str) -> dict | None:
        faq_id = faq_id.strip()
        for entry in await self.all():
            if entry.get("id") == faq_id:
                return entry
        return None

    async def create(self, title: str, keywords: list[str], content: str) -> dict:
        entry = {
            "id": "faq_" + uuid.uuid4().hex[:8],
            "title": title,
            "keywords": keywords or [],
            "content": content,
        }
        async with _lock_for(self._filename):
            entries = await _read_json(self._filename)
            entries.append(entry)
            await _write_json(self._filename, entries)
        return entry

    async def update(self, faq_id: str, **fields) -> dict | None:
        async with _lock_for(self._filename):
            entries = await _read_json(self._filename)
            for entry in entries:
                if entry.get("id") == faq_id:
                    entry.update(fields)
                    await _write_json(self._filename, entries)
                    return entry
        return None

    async def delete(self, faq_id: str) -> bool:
        async with _lock_for(self._filename):
            entries = await _read_json(self._filename)
            kept = [e for e in entries if e.get("id") != faq_id]
            if len(kept) == len(entries):
                return False
            await _write_json(self._filename, kept)
        return True


class TicketStore:
    """售后 / 投诉工单存储。"""

    def __init__(self, filename: str = "tickets.json") -> None:
        self._filename = filename

    async def all(self) -> list[dict]:
        return await asyncio.to_thread(business_db.all_records, _DATA_DIR, self._filename, "ticket_id")

    async def create(
        self,
        title: str,
        detail: str,
        *,
        category: str,
        contact: str = "",
        order_id: str = "",
        priority: str = "normal",
        user_id: str = "",
        group: str | None = None,
    ) -> dict:
        ticket = {
            "ticket_id": "TK" + uuid.uuid4().hex[:10].upper(),
            "title": title,
            "detail": detail,
            "category": category,
            "contact": contact,
            "order_id": order_id,
            "priority": priority,
            "user_id": user_id,
            "group": default_ticket_group() if group is None else group,
            "status": "待处理",
            "created_at": now_cn(),
        }
        await asyncio.to_thread(business_db.add_record, _DATA_DIR, self._filename, "ticket_id", ticket)
        return ticket

    async def remember_refund(self, confirmation):
        def remember():
            with business_db.transaction(_DATA_DIR) as db:
                db.execute("DELETE FROM records WHERE collection='refund_confirmations' "
                           "AND json_extract(data, '$.expires_at') < ?", (datetime.now().isoformat(),))
                business_db.insert(db, "refund_confirmations", confirmation["operation_id"], confirmation)
        await asyncio.to_thread(remember)

    async def apply_refund_atomically(
        self,
        *,
        user_id: str,
        operation_id: str,
        session_id: str,
        amount: float,
        title: str,
        detail: str,
        order_id: str,
        approval_required: bool = False,
    ) -> dict:
        """消费确认并登记审批，或原子提交工单、订单状态与回执。"""
        def submit():
            orders = order_store._filename
            with business_db.transaction(_DATA_DIR, (orders, "order_id"),
                                         (self._filename, "ticket_id")) as db:
                key = order_id.strip().upper()
                order = business_db.get(db, orders, key)
                if not order or order.get("user_id") != user_id:
                    raise LookupError("未查询到该订单")
                approval = business_db.get(db, _REFUND_APPROVALS, operation_id)
                if approval:
                    scope = (approval["user_id"], approval["order_id"], approval["session_id"], approval["amount"])
                    if scope != (user_id, key, session_id, amount):
                        raise IdempotencyConflict("退款审批与当前会话、订单或金额不匹配")
                    return _expire_refund_approval(db, approval, _approval_now())
                receipt = business_db.get(db, "refund_operations", operation_id)
                if receipt:
                    if receipt["session_id"] != session_id:
                        raise IdempotencyConflict("退款确认与当前会话不匹配")
                    receipt = receipt["ticket"]
                    if (receipt["user_id"], receipt["order_id"], receipt["amount"]) != (user_id, key, amount):
                        raise IdempotencyConflict("同一退款操作的金额或订单已变化，请重新申请")
                    return receipt
                confirmation = business_db.get(db, "refund_confirmations", operation_id)
                if not confirmation or (confirmation["user_id"], confirmation["order_id"], confirmation["session_id"]) != (user_id, key, session_id):
                    raise ValueError("退款确认与当前会话或订单不匹配")
                if datetime.fromisoformat(confirmation["expires_at"]) <= datetime.now():
                    raise ValueError("退款确认已过期")
                if confirmation["amount"] != amount:
                    raise IdempotencyConflict("退款金额已变化，请重新确认")
                _check_refund_order(order, confirmation)
                db.execute("DELETE FROM records WHERE collection=? AND id=?",
                           ("refund_confirmations", operation_id))
                if approval_required:
                    now = _approval_now()
                    approval = {
                        "approval_id": operation_id, "session_id": session_id, "user_id": user_id,
                        "order_id": key, "amount": amount, "order_status": order["status"],
                        "title": title, "detail": detail, "status": "pending", "created_at": now.isoformat(),
                        "expires_at": (now + _REFUND_APPROVAL_WINDOW).isoformat(),
                    }
                    business_db.insert(db, _REFUND_APPROVALS, operation_id, approval)
                    return approval
                return self._commit_refund(db, orders, order, operation_id, session_id, title, detail)

        return await asyncio.to_thread(submit)

    def _commit_refund(self, db, orders, order, operation_id, session_id, title, detail):
        ticket = {
            "ticket_id": "TK" + uuid.uuid4().hex[:10].upper(), "title": title,
            "detail": detail, "category": "refund", "contact": "", "order_id": order["order_id"],
            "priority": "high", "user_id": order["user_id"], "group": default_ticket_group(),
            "refund_operation_id": operation_id, "amount": order["amount"],
            "status": "待处理", "created_at": now_cn(),
        }
        business_db.insert(db, self._filename, ticket["ticket_id"], ticket)
        order["status"] = "退款中"
        business_db.save(db, orders, order["order_id"], order)
        business_db.insert(db, "refund_operations", operation_id, {"session_id": session_id, "ticket": ticket})
        return ticket

    async def list_refund_approvals(self, *, user_id: str | None = None) -> list[dict]:
        """按提交时间倒序读取。仅管理员列表省略客户范围。"""
        def read():
            with business_db.transaction(_DATA_DIR) as db:
                now = _approval_now()
                query = "SELECT data FROM records WHERE collection=?"
                params = [_REFUND_APPROVALS]
                if user_id is not None:
                    query += " AND json_extract(data, '$.user_id')=?"
                    params.append(user_id)
                rows = db.execute(query + " ORDER BY rowid DESC", params).fetchall()
                return [_expire_refund_approval(db, json.loads(row[0]), now) for row in rows]

        return await asyncio.to_thread(read)

    async def refund_approval(self, approval_id: str, user_id: str) -> dict | None:
        def read():
            with business_db.transaction(_DATA_DIR) as db:
                approval = business_db.get(db, _REFUND_APPROVALS, approval_id)
                if approval and approval["user_id"] == user_id:
                    return _expire_refund_approval(db, approval, _approval_now())

        return await asyncio.to_thread(read)

    async def decide_refund_approval(self, approval_id: str, action: str, actor_id: str) -> dict:
        if action not in ("approve", "reject"):
            raise ValueError("无效的退款审批动作")

        def decide():
            orders = order_store._filename
            with business_db.transaction(_DATA_DIR, (orders, "order_id"), (self._filename, "ticket_id")) as db:
                approval = business_db.get(db, _REFUND_APPROVALS, approval_id)
                if approval is None:
                    raise LookupError("退款审批不存在")
                now = _approval_now()
                _expire_refund_approval(db, approval, now)
                if approval["status"] == "expired" or approval.get("decision") == action:
                    return approval
                if approval["status"] != "pending":
                    raise IdempotencyConflict("退款审批已经处理")

                approval.update(decision=action, decided_at=now.isoformat(), decided_by=actor_id)
                if action == "reject":
                    approval["status"] = "rejected"
                else:
                    order = business_db.get(db, orders, approval["order_id"])
                    try:
                        _check_refund_order(order, approval)
                    except (ValueError, LookupError) as exc:
                        approval.update(status="invalidated", failure=str(exc))
                    else:
                        ticket = self._commit_refund(
                            db, orders, order, approval_id, approval["session_id"], approval["title"], approval["detail"],
                        )
                        approval.update(status="approved", ticket_id=ticket["ticket_id"])
                business_db.save(db, _REFUND_APPROVALS, approval_id, approval)
                return approval

        return await asyncio.to_thread(decide)

    async def refund_outcome(
        self, *, operation_id: str, session_id: str, user_id: str, order_id: str,
    ) -> dict | None:
        def read():
            with business_db.transaction(_DATA_DIR) as db:
                approval = business_db.get(db, _REFUND_APPROVALS, operation_id)
                if approval:
                    scope = (approval["session_id"], approval["user_id"], approval["order_id"])
                    if scope == (session_id, user_id, order_id):
                        return _expire_refund_approval(db, approval, _approval_now())
                    return None
                receipt = business_db.get(db, "refund_operations", operation_id)
                if receipt and receipt["session_id"] == session_id:
                    ticket = receipt["ticket"]
                    if (ticket["user_id"], ticket["order_id"]) == (user_id, order_id):
                        return ticket

        return await asyncio.to_thread(read)

    async def find_by_id(self, ticket_id: str) -> dict | None:
        ticket_id = ticket_id.strip().upper()
        for t in await self.all():
            if str(t.get("ticket_id", "")).upper() == ticket_id:
                return t
        return None

    async def update(self, ticket_id: str, *, expected=None, **fields) -> dict | None:
        return await asyncio.to_thread(business_db.update, _DATA_DIR, self._filename, "ticket_id",
                                       ticket_id.strip().upper(), fields, expected or {})


order_store = OrderStore()
user_store = UserStore()
faq_store = FaqStore()
ticket_store = TicketStore()
product_store = ProductStore()
cart_store = CartStore()
