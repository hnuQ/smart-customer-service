# -*- coding: utf-8 -*-
"""FastAPI 服务入口：REST + SSE 聊天接口 + 静态前端。

toC 智能客服的 HTTP 层，基于 AgentScope 2.0 的 Agent / 事件流构建，
前端通过 SSE 实时接收公开回复增量与脱敏后的工具调用状态。
"""
import asyncio
from contextlib import aclosing, asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse

from .auth import can_access_ticket, require_admin, require_customer, require_staff
from .config import get_settings, ROOT_DIR
from .operations import WriteAudit, limited_customer
from .session_manager import SessionManager
from .store import handoff
from .telemetry import ChatTraceMiddleware, current
from .schemas import ChatRequest, ConfigResponse

WEB_DIR = ROOT_DIR / "web"

settings = get_settings()


def _agent_factory(session_id: str, *, identity):
    from .agent_factory import build_customer_service_agent

    return build_customer_service_agent(settings, session_id, identity=identity)


manager = SessionManager(settings=settings, agent_factory=_agent_factory)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await manager.start()
    yield
    await manager.stop()


app = FastAPI(title="云雀商城智能客服 API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.allowed_origins),
    allow_credentials=bool(settings.allowed_origins),
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
    expose_headers=["Retry-After"],
)


app.add_middleware(ChatTraceMiddleware)
app.add_middleware(WriteAudit)

from .admin import create_admin_router

app.include_router(create_admin_router(manager, require_staff=require_staff))

from .debug import create_debug_router

app.include_router(create_debug_router(manager, require_staff=require_admin))


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok", "provider": settings.model_provider, "model": settings.model_name}


@app.get("/api/config")
async def config() -> ConfigResponse:
    from .prompts import QUICK_PROMPTS

    return ConfigResponse(
        agent_name=settings.agent_name,
        brand_name=settings.brand_name,
        model_provider=settings.model_provider,
        model_name=settings.model_name,
        quick_prompts=QUICK_PROMPTS,
    )


@app.post("/api/sessions")
async def create_session(identity=Depends(limited_customer)) -> dict:
    runtime = await manager.create(identity)
    return {"session_id": runtime.session_id}


@app.get("/api/sessions")
async def list_sessions(identity=Depends(require_customer)) -> dict:
    return {"sessions": await manager.summaries(identity)}


@app.get("/api/sessions/{session_id}/history")
async def session_history(session_id: str, identity=Depends(require_customer)) -> dict:
    session = await asyncio.to_thread(handoff.customer, session_id, identity.user_id)
    if session:
        return handoff.public(session)
    messages = await manager.history(session_id, identity)
    if messages is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return {"messages": messages}


@app.get("/api/sessions/{session_id}/events")
async def handoff_stream(session_id: str, after: int = 0, identity=Depends(require_customer)):
    from .service import _sse

    first = await asyncio.to_thread(handoff.customer, session_id, identity.user_id)
    if not first:
        raise HTTPException(status_code=404, detail="人工会话不存在")

    async def events():
        current, revision = first, after
        idle = 0
        while True:
            if current["revision"] != revision:
                yield _sse({"event": "handoff", "data": handoff.public(current)})
                revision = current["revision"]
            if current["handoff"] == handoff.CLOSED:
                return
            await asyncio.sleep(1)
            change = await asyncio.to_thread(handoff.changed, session_id, identity.user_id, revision)
            if change:
                current = change
                idle = 0
            else:
                idle += 1
                if idle % 15 == 0:
                    yield ": heartbeat\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/tickets/{ticket_id}")
async def customer_ticket(ticket_id: str, identity=Depends(require_customer)) -> dict:
    from .store.mock_store import ticket_store

    ticket = await ticket_store.find_by_id(ticket_id)
    if not ticket or not can_access_ticket(identity, ticket):
        raise HTTPException(status_code=404, detail="工单不存在")
    fields = ("ticket_id", "title", "category", "status", "created_at", "reply", "replied_at")
    return {"ticket": {k: ticket[k] for k in fields if k in ticket}}


def _customer_approval(approval: dict) -> dict:
    fields = ("approval_id", "order_id", "amount", "status", "created_at", "expires_at", "decided_at", "ticket_id")
    return {field: approval[field] for field in fields if field in approval}


@app.get("/api/refund-approvals")
async def customer_refund_approvals(response: Response, identity=Depends(require_customer)) -> dict:
    from .store.mock_store import ticket_store

    response.headers["Cache-Control"] = "no-store"
    approvals = await ticket_store.list_refund_approvals(user_id=identity.user_id)
    return {"approvals": [_customer_approval(item) for item in approvals]}


@app.get("/api/refund-approvals/{approval_id}")
async def customer_refund_approval(approval_id: str, response: Response, identity=Depends(require_customer)) -> dict:
    from .store.mock_store import ticket_store

    approval = await ticket_store.refund_approval(approval_id, identity.user_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="退款审批不存在")
    response.headers["Cache-Control"] = "no-store"
    return {"approval": _customer_approval(approval)}


class ChatResponse(StreamingResponse):
    async def stream_response(self, send):
        # 发送中断时在当前任务内关闭 Agent 生成器和 Span。
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


@app.post("/api/chat")
async def chat(req: ChatRequest, identity=Depends(limited_customer)) -> StreamingResponse:
    from .service import handoff_events, stream_chat

    if req.session_id and manager.get(req.session_id) is None:
        session = await asyncio.to_thread(handoff.customer, req.session_id, identity.user_id, req.message)
        if session:
            layer = current.get()
            if layer and layer.recorder:
                layer.recorder.trace.session_id = session["session_id"]
                layer.recorder.trace.message_chars = len(req.message)
            return StreamingResponse(handoff_events(session), media_type="text/event-stream")

    try:
        runtime = await manager.get_or_create(req.session_id, identity)
    except LookupError:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    layer = current.get()
    if layer and layer.recorder:
        layer.recorder.trace.session_id = runtime.session_id
        layer.recorder.trace.message_chars = len(req.message)
    return ChatResponse(
        stream_chat(runtime, settings, req.message),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "home.html")


@app.get("/chat")
async def chat_page(identity=Depends(require_customer)) -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/admin")
async def admin(identity=Depends(require_staff)) -> FileResponse:
    return FileResponse(WEB_DIR / "admin.html")


@app.get("/debug")
async def debug_platform(identity=Depends(require_admin)) -> FileResponse:
    return FileResponse(WEB_DIR / "debug.html")


@app.get("/web/{filename:path}")
async def public_asset(filename: str) -> Response:
    """只开放聊天页所需资源，后台HTML必须走带鉴权的页面路由。"""
    if filename not in {
        "app.js", "style.css", "admin.js", "debug.js", "admin.css", "debug.css",
        "home.html", "vendor/mermaid.min.js",
    }:
        raise HTTPException(status_code=404, detail="资源不存在")
    path = (WEB_DIR / filename).resolve()
    if WEB_DIR.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="资源不存在")
    if path.suffix == ".html":
        return FileResponse(path)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=3600"})
