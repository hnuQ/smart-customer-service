"""普通会话快照。推理期间只持有进程间文件锁，不占用业务库写事务。"""
import asyncio
import errno
import hashlib
import os
from contextlib import asynccontextmanager
from datetime import datetime

from . import business_db, mock_store

SESSIONS = "chat_sessions"
RESUME_KEYS = ("pending_refund", "last_refund", "checkout_source", "checkout_attempt")


@asynccontextmanager
async def turn_lock(session_id):
    # 固定数量的锁槽，文件句柄关闭或进程退出自动释放。不同会话碰撞时仅串行等待。
    slot = hashlib.sha256(session_id.encode()).hexdigest()[:3]
    path = mock_store._DATA_DIR / f"business.sqlite3.{slot}.lock"
    with path.open("a+b") as handle:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                await asyncio.sleep(0.05)
        yield


def create(session_id, user_id, created_at):
    with business_db.transaction(mock_store._DATA_DIR) as db:
        business_db.insert(db, SESSIONS, session_id, dict(
            user_id=user_id, created_at=created_at, last_active_at=created_at,
            revision=0, preview="", messages=[], resume={},
        ))


def created_at(session_id, user_id):
    """进入 SSE 前校验归属，完整历史等拿到会话锁再读。"""
    with business_db.transaction(mock_store._DATA_DIR) as db:
        row = db.execute("SELECT json_extract(data,'$.created_at') FROM records "
                         "WHERE collection=? AND id=? AND json_extract(data,'$.user_id')=?",
                         (SESSIONS, session_id, user_id)).fetchone()
        return row[0] if row else None


def load(session_id, user_id=None):
    with business_db.transaction(mock_store._DATA_DIR) as db:
        record = business_db.get(db, SESSIONS, session_id)
        if record and (user_id is None or record["user_id"] == user_id):
            return record
    return None


def save(session_id, user_id, revision, messages, resume, preview):
    with business_db.transaction(mock_store._DATA_DIR) as db:
        record = business_db.get(db, SESSIONS, session_id)
        if not record or record["user_id"] != user_id or record["revision"] != revision:
            raise RuntimeError("会话版本已变化，无法保存本轮回复")
        record["messages"].extend(messages)
        record.update(resume=resume, preview=preview, revision=revision + 1,
                      last_active_at=datetime.now().isoformat(timespec="microseconds"))
        business_db.save(db, SESSIONS, session_id, record)
        return record["last_active_at"]


def public_history(messages):
    return [{key: row[key] for key in ("role", "text", "tool_calls")} for row in messages]


def summaries(user_id=None):
    sql = """SELECT id, json_extract(data,'$.created_at'), json_extract(data,'$.last_active_at'),
                    json_extract(data,'$.preview'), json_array_length(data,'$.messages')
             FROM records WHERE collection=?"""
    params = [SESSIONS]
    if user_id is not None:
        sql += " AND json_extract(data,'$.user_id')=?"
        params.append(user_id)
    with business_db.transaction(mock_store._DATA_DIR) as db:
        return [dict(session_id=sid, created_at=created, last_active_at=updated,
                     preview=preview, handed_off=False, message_count=count)
                for sid, created, updated, preview, count in db.execute(sql, params)]
