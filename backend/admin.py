# -*- coding: utf-8 -*-
"""客服管理后台 API 路由。

面向运营 / 人工客服的管理端：会话监控、工单处理、FAQ 知识库管理、
订单与用户概览。数据复用 backend/store 的 JSON 仓库。
"""
import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from .auth import assignable_ticket_groups, can_access_ticket, require_admin
from .config import get_settings
from .operations import recent_events
from .store import handoff
from .store.knowledge import active_entries
from .store.mock_store import (
    IdempotencyConflict,
    cart_store,
    faq_store,
    order_store,
    product_store,
    ticket_store,
    user_store,
)

_CATEGORY_CN = {
    "complaint": "投诉",
    "suggestion": "建议",
    "quality": "质量问题",
    "logistics": "物流异常",
    "other": "其他",
}
_TICKET_STATUS = {"待处理", "处理中", "已完成", "已转人工"}


def create_admin_router(manager, require_staff) -> APIRouter:
    """构造后台路由。manager 为 SessionManager 实例（会话监控用）。"""
    router = APIRouter(
        prefix="/api/admin",
        tags=["admin"],
        dependencies=[Depends(require_staff)],
    )

    # ------------------------------------------------------------------
    # 概览
    # ------------------------------------------------------------------
    @router.get("/audit", dependencies=[Depends(require_admin)])
    async def audit(response: Response, limit: int = Query(50, ge=1, le=200)) -> dict:
        response.headers["Cache-Control"] = "no-store"
        return {"events": await asyncio.to_thread(recent_events, limit)}

    @router.get("/stats")
    async def stats(identity=Depends(require_staff)) -> dict:
        tickets = await ticket_store.all()
        visible_tickets = [t for t in tickets if can_access_ticket(identity, t)]
        session_ids = {s["session_id"] for s in await manager.summaries()} if identity.role == "admin" else set()
        session_ids.update(t["session_id"] for t in visible_tickets if t.get("handoff"))
        return {
            "sessions": len(session_ids),
            "handed_off": sum(t.get("handoff") in (handoff.WAITING, handoff.ACTIVE) for t in visible_tickets),
            "orders": len(await order_store.all()) if identity.role == "admin" else 0,
            "users": len(await user_store.all()) if identity.role == "admin" else 0,
            "tickets": len(visible_tickets),
            "tickets_pending": sum(1 for t in visible_tickets if t.get("status") == "待处理"),
            "tickets_done": sum(1 for t in visible_tickets if t.get("status") == "已完成"),
            "products": len(await product_store.all()),
        }

    # ------------------------------------------------------------------
    # 会话监控
    # ------------------------------------------------------------------
    @router.get("/sessions", dependencies=[Depends(require_admin)])
    async def sessions() -> dict:
        return {"sessions": await manager.summaries()}

    @router.get("/sessions/{session_id}/history", dependencies=[Depends(require_admin)])
    async def session_history(session_id: str) -> dict:
        durable = await asyncio.to_thread(handoff.admin_history, session_id)
        if durable:
            return durable
        messages = await manager.history(session_id)
        if messages is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        return {"messages": messages}

    # ------------------------------------------------------------------
    # 工单处理
    # ------------------------------------------------------------------
    @router.get("/tickets")
    async def tickets(identity=Depends(require_staff)) -> dict:
        items = [t for t in await ticket_store.all() if can_access_ticket(identity, t)]
        for t in items:
            t["category_cn"] = _CATEGORY_CN.get(t.get("category"), t.get("category"))
        items.sort(key=lambda t: t.get("created_at", ""), reverse=True)
        result = {"tickets": items}
        if identity.role == "admin":
            result["assignable_groups"] = assignable_ticket_groups()
            approvals = await ticket_store.list_refund_approvals()
            if approvals or get_settings().refund_approval_enabled:
                result["refund_approvals"] = approvals
        return result

    class RefundApprovalDecision(BaseModel):
        action: Literal["approve", "reject"]

    @router.post("/refund-approvals/{approval_id}")
    async def decide_refund(approval_id: str, body: RefundApprovalDecision, request: Request,
                            identity=Depends(require_admin)) -> dict:
        request.state.audit_action = body.action
        try:
            approval = await ticket_store.decide_refund_approval(approval_id, body.action, identity.user_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except IdempotencyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"approval": approval}

    class TicketUpdate(BaseModel):
        status: str | None = Field(default=None, description="状态：待处理/处理中/已完成/已转人工")
        assignee: str | None = None
        reply: str | None = None
        note: str | None = None
        group: str | None = None

    @router.patch("/tickets/{ticket_id}")
    async def update_ticket(ticket_id: str, body: TicketUpdate, identity=Depends(require_staff)) -> dict:
        existing = await ticket_store.find_by_id(ticket_id)
        if not existing:
            raise HTTPException(status_code=404, detail="工单不存在")
        if not can_access_ticket(identity, existing):
            raise HTTPException(status_code=403, detail="无权处理该工单")
        if existing.get("handoff"):
            raise HTTPException(status_code=409, detail="请使用人工会话操作")
        updates: dict = {}
        expected: dict = {}
        if body.group is not None:
            if identity.role != "admin":
                raise HTTPException(status_code=403, detail="仅管理员可为历史工单分组")
            if body.group not in assignable_ticket_groups():
                raise HTTPException(status_code=400, detail="请选择已配置的客服组")
            current_group = existing.get("group")
            if current_group and current_group != body.group:
                raise HTTPException(status_code=409, detail="工单已分组")
            if not current_group:
                updates["group"] = body.group
                expected["group"] = current_group
        if body.status is not None:
            if body.status not in _TICKET_STATUS:
                raise HTTPException(status_code=400, detail="非法状态")
            updates["status"] = body.status
        if body.assignee is not None:
            updates["assignee"] = body.assignee
        if body.note is not None:
            updates["note"] = body.note
        if body.reply is not None:
            updates["reply"] = body.reply
            updates["replied_at"] = now_cn_reply()
        ticket = await ticket_store.update(ticket_id, expected=expected, **updates) if updates else existing
        if not ticket:
            if expected:
                raise HTTPException(status_code=409, detail="工单分组已变化，请刷新")
            raise HTTPException(status_code=404, detail="工单不存在")
        ticket["category_cn"] = _CATEGORY_CN.get(ticket.get("category"), ticket.get("category"))
        return {"ticket": ticket}

    # ------------------------------------------------------------------
    # FAQ 知识库管理
    # ------------------------------------------------------------------
    class HandoffAction(BaseModel):
        action: Literal["view", "claim", "reply", "close"]
        text: str = Field(default="", max_length=4000)

    @router.post("/tickets/{ticket_id}/handoff")
    async def handle_handoff(ticket_id: str, body: HandoffAction, request: Request, identity=Depends(require_staff)):
        request.state.audit_action = body.action
        try:
            session = await asyncio.to_thread(handoff.staff, ticket_id, identity, body.action, body.text)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except handoff.Conflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return session

    @router.get("/faq")
    async def faq() -> dict:
        try:
            return {"entries": await active_entries(), "read_only": bool(get_settings().faq_path)}
        except (OSError, ValueError):
            raise HTTPException(status_code=503, detail="当前知识库不可用，请检查配置") from None

    def require_editable_faq(identity=Depends(require_admin)):
        if get_settings().faq_path:
            raise HTTPException(status_code=403, detail="配置的外部知识库只读")

    class FaqCreate(BaseModel):
        title: str = Field(min_length=1)
        keywords: list[str] = Field(default_factory=list)
        content: str = Field(min_length=1)

    @router.post("/faq", dependencies=[Depends(require_editable_faq)])
    async def create_faq(body: FaqCreate) -> dict:
        entry = await faq_store.create(body.title, body.keywords, body.content)
        return {"entry": entry}

    @router.put("/faq/{faq_id}", dependencies=[Depends(require_editable_faq)])
    async def update_faq(faq_id: str, body: FaqCreate) -> dict:
        entry = await faq_store.update(
            faq_id,
            title=body.title,
            keywords=body.keywords,
            content=body.content,
        )
        if not entry:
            raise HTTPException(status_code=404, detail="FAQ 不存在")
        return {"entry": entry}

    @router.delete("/faq/{faq_id}", dependencies=[Depends(require_editable_faq)])
    async def delete_faq(faq_id: str) -> dict:
        ok = await faq_store.delete(faq_id)
        if not ok:
            raise HTTPException(status_code=404, detail="FAQ 不存在")
        return {"ok": True}


    # ------------------------------------------------------------------
    # 商品管理
    # ------------------------------------------------------------------
    @router.get("/products")
    async def products(keyword: str = "") -> dict:
        items = await product_store.search(keyword=keyword)
        return {"products": items}

    class ProductCreate(BaseModel):
        name: str = Field(min_length=1)
        price: float = Field(gt=0)
        category: str = ""
        stock: int = Field(default=0, ge=0)
        spec: str = ""
        desc: str = ""

    @router.post("/products", dependencies=[Depends(require_admin)])
    async def create_product(body: ProductCreate) -> dict:
        p = await product_store.create(
            name=body.name,
            price=body.price,
            category=body.category,
            stock=body.stock,
            spec=body.spec,
            desc=body.desc,
        )
        return {"product": p}

    @router.put("/products/{sku}", dependencies=[Depends(require_admin)])
    async def update_product(sku: str, body: ProductCreate) -> dict:
        p = await product_store.update(
            sku,
            name=body.name,
            price=body.price,
            category=body.category,
            stock=body.stock,
            spec=body.spec,
            desc=body.desc,
        )
        if not p:
            raise HTTPException(status_code=404, detail="商品不存在")
        return {"product": p}

    @router.delete("/products/{sku}", dependencies=[Depends(require_admin)])
    async def delete_product(sku: str) -> dict:
        ok = await product_store.delete(sku)
        if not ok:
            raise HTTPException(status_code=404, detail="商品不存在")
        return {"ok": True}

    # ------------------------------------------------------------------
    # 订单 / 用户概览
    # ------------------------------------------------------------------
    @router.get("/orders")
    async def orders(identity=Depends(require_staff)) -> dict:
        if identity.role != "admin":
            raise HTTPException(status_code=403, detail="仅管理员可查看全部订单")
        items = await order_store.all()
        items.sort(key=lambda o: o.get("created_at", ""), reverse=True)
        return {"orders": items}

    @router.get("/users")
    async def users(identity=Depends(require_staff)) -> dict:
        if identity.role != "admin":
            raise HTTPException(status_code=403, detail="仅管理员可查看全部用户")
        return {"users": await user_store.all()}

    return router


def now_cn_reply() -> str:
    from .store.mock_store import now_cn

    return now_cn()
