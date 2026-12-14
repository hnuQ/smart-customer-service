# -*- coding: utf-8 -*-
"""多会话管理：会话 <-> 客服 Agent 实例的映射，含闲置回收。

toC 场景特点：并发用户多、单会话生命周期短、需要按用户隔离上下文。
每个会话持有独立的 Agent（其 AgentState.context 即该用户的对话历史）。
"""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agentscope.agent import Agent
from agentscope.message import Msg, TextBlock

from .auth import AuthContext
from .config import Settings
from .store import conversations, handoff
from .tools.support import HANDOFF_TICKET_KEY


@dataclass
class SessionRuntime:
    """一个运行中的客服会话。"""

    session_id: str
    agent: Agent
    identity: AuthContext
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    last_active_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    preview: str = ""
    revision: int = 0

    def restore(self, record):
        # 每轮从同一份可见历史开始，避免热缓存独有的工具结果改变后续意图。
        state = self.agent.state
        state.context = [
            Msg(id=row["id"], role=row["role"],
                name="用户" if row["role"] == "user" else self.agent.name,
                metadata={"checkout_tail": self.identity.phone_tail}
                if row["id"] == record["resume"].get("checkout_source") else {},
                content=[TextBlock(text=row["text"])])
            for row in record["messages"] if row["text"]
        ]
        # 身份、演示标记和工具权限始终来自当前请求及服务端配置。
        for key in conversations.RESUME_KEYS:
            state.middle_context.pop(key, None)
            if key in record["resume"]:
                state.middle_context[key] = record["resume"][key]
        self.preview = record["preview"]
        self.revision = record["revision"]

    @property
    def handed_off(self) -> bool:
        return HANDOFF_TICKET_KEY in self.agent.state.middle_context


    def update_preview(self) -> None:
        history = self.agent.state.context
        for msg in reversed(history):
            if msg.role == "user":
                preview = msg.get_text_content() or ""
                self.preview = preview[:32] if preview else ""
                return


class SessionManager:
    """SQLite 保存普通会话，内存仅缓存活动的 Agent。"""

    def __init__(self, settings: Settings, agent_factory: Any) -> None:
        self._settings = settings
        self._agent_factory = agent_factory  # 可延后 import，避免循环引用
        self._sessions: dict[str, SessionRuntime] = {}
        self._gc_task: asyncio.Task | None = None

    async def start(self) -> None:
        self._gc_task = asyncio.create_task(self._gc_loop())

    async def stop(self) -> None:
        if self._gc_task:
            self._gc_task.cancel()
            try:
                await self._gc_task
            except asyncio.CancelledError:
                pass

    def _cache(self, runtime):
        # 内存上限淘汰（LRU：按 last_active_at 排序剔除最久未活动的会话）
        if len(self._sessions) >= self._settings.max_sessions:
            stale = sorted(
                self._sessions.values(),
                key=lambda s: s.last_active_at,
            )
            for old in stale[: max(1, len(stale) - self._settings.max_sessions + 1)]:
                self._sessions.pop(old.session_id, None)

        self._sessions[runtime.session_id] = runtime

    async def create(self, identity: AuthContext) -> SessionRuntime:
        import uuid

        session_id = "sess_" + uuid.uuid4().hex[:12]
        runtime = SessionRuntime(
            session_id=session_id,
            agent=self._agent_factory(session_id, identity=identity),
            identity=identity,
        )
        await asyncio.to_thread(conversations.create, session_id, identity.user_id, runtime.created_at)
        self._cache(runtime)
        return runtime

    async def get_or_create(
        self, session_id: str | None, identity: AuthContext,
    ) -> SessionRuntime:
        if session_id is not None:
            created_at = await asyncio.to_thread(conversations.created_at, session_id, identity.user_id)
            if created_at is None:
                raise LookupError("会话不存在")
            runtime = self.get(session_id)
            if runtime is None or runtime.identity != identity:
                runtime = SessionRuntime(session_id, self._agent_factory(session_id, identity=identity),
                                         identity, created_at=created_at)
                self._cache(runtime)
            runtime.last_active_at = datetime.now().isoformat(timespec="seconds")
            return runtime
        return await self.create(identity)

    def get(self, session_id: str) -> SessionRuntime | None:
        return self._sessions.get(session_id)

    def list(self, identity: AuthContext | None = None) -> list[SessionRuntime]:
        return [
            runtime for runtime in self._sessions.values()
            if identity is None or runtime.identity == identity
        ]

    async def summaries(self, identity=None):
        user_id = identity.user_id if identity else None
        ordinary = await asyncio.to_thread(conversations.summaries, user_id)
        transferred = await asyncio.to_thread(handoff.summaries, user_id)
        items = {s["session_id"]: s for s in ordinary + transferred}
        return sorted(items.values(), key=lambda item: item["last_active_at"], reverse=True)

    async def history(self, session_id, identity=None):
        record = await asyncio.to_thread(conversations.load, session_id, identity.user_id if identity else None)
        if record is None:
            return None
        return conversations.public_history(record["messages"])

    def remove(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    async def _gc_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            ttl = self._settings.session_ttl_minutes * 60
            now = datetime.now().timestamp()
            expired = [
                sid
                for sid, s in self._sessions.items()
                if now - datetime.fromisoformat(s.last_active_at).timestamp() > ttl
            ]
            for sid in expired:
                self._sessions.pop(sid, None)
