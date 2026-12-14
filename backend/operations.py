"""同一业务库内共享的客户额度与脱敏操作记录。"""
import asyncio
import hashlib
import json
import logging
import math
import time
import uuid
from datetime import datetime, timezone
from functools import wraps

from fastapi import Depends, HTTPException

from .auth import identity_from_state, require_customer
from .config import get_settings
from .store import business_db, mock_store


def _now():
    return time.time()


def _reference(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def consume(user_id, limit):
    """以 SQLite 写事务保护滚动窗口，返回再次请求前需等待的秒数。"""
    if limit == 0:
        return 0
    key = _reference(user_id)
    with business_db.transaction(mock_store._DATA_DIR) as db:
        now = _now()
        previous = business_db.get(db, "chat_limits", key)
        times = [stamp for stamp in previous or [] if stamp > now - 60]
        if len(times) >= limit:
            return max(1, math.ceil(times[-limit] + 60 - now))
        times.append(now)
        write = business_db.insert if previous is None else business_db.save
        write(db, "chat_limits", key, times)
        return 0


async def limited_customer(identity=Depends(require_customer)):
    wait = await asyncio.to_thread(consume, identity.user_id, get_settings().chat_requests_per_minute)
    if wait:
        raise HTTPException(429, "请求过于频繁，请稍后重试", headers={"Retry-After": str(wait)})
    return identity


def _append(event):
    with business_db.transaction(mock_store._DATA_DIR) as db:
        business_db.insert(db, "audit", uuid.uuid4().hex, event)


async def record(identity, action, outcome, *, status=None, route=None, target=None):
    event = dict(at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 role=identity.role, actor=_reference(identity.role + ":" + identity.user_id),
                 action=action, outcome=outcome, status=status, route=route,
                 target=_reference(target) if target else None)
    try:
        await asyncio.to_thread(_append, event)
    except Exception as exc:
        # 业务操作可能已提交，不能因审计故障让调用方重试写入。
        logging.getLogger(__name__).error("审计写入失败 action=%s type=%s", action, type(exc).__name__)


def recent_events(limit):
    with business_db.transaction(mock_store._DATA_DIR) as db:
        rows = db.execute("SELECT data FROM records WHERE collection='audit' ORDER BY rowid DESC LIMIT ?",
                          (limit,))
        return [json.loads(row[0]) for row in rows]


def audited_write(fn):
    @wraps(fn)
    async def call(*args, **kwargs):
        identity = identity_from_state(kwargs["_agent_state"])
        outcome = "failed"
        try:
            result = await fn(*args, **kwargs)
            outcome = "declined" if result.get("success") is False or result.get("found") is False else "success"
            return result
        finally:
            await record(identity, "tool." + fn.__name__, outcome)
    return call


class WriteAudit:
    """只记录已认证写请求的路由模板、白名单动作与状态，不保留原始路径、参数和正文。"""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        method = scope.get("method")
        if scope["type"] != "http" or method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return await self.app(scope, receive, send)
        status = None
        failed = False
        complete = False

        async def observe(message):
            nonlocal status, failed, complete
            if message["type"] == "http.response.start":
                status = message["status"]
            if message.get("body", b"").startswith(b"event: error\n"):
                failed = True
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                complete = True

        try:
            await self.app(scope, receive, observe)
        finally:
            state = scope.get("state", {})
            identity = state.get("audit_identity")
            if identity:
                outcome = "failed" if failed or not complete or status >= 500 else (
                    "denied" if status >= 400 else "success")
                target = next(iter(scope.get("path_params", {}).values()), None)
                await record(identity, state.get("audit_action", method), outcome, status=status,
                             route=scope["route"].path, target=target)
