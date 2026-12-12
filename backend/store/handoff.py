"""人工会话和关联工单在同一 SQLite 事务内更新。"""
import json
import sqlite3
from contextlib import closing
import uuid

from ..telemetry import operation
from ..auth import can_access_ticket, default_ticket_group
from . import business_db, mock_store

TICKETS = ("tickets.json", "ticket_id")
SESSIONS = "handoff_sessions"
WAITING, ACTIVE, CLOSED = "待人工", "人工处理中", "已结束"


class Conflict(ValueError):
    pass


def begin(session_id, user_id, reason, messages):
    with business_db.transaction(mock_store._DATA_DIR, TICKETS) as db:
        existing = business_db.get(db, SESSIONS, session_id)
        if existing:
            if existing["user_id"] != user_id:
                raise LookupError("会话不存在")
            return existing
        now = mock_store.now_cn()
        tid = "TK" + uuid.uuid4().hex[:10].upper()
        session = dict(session_id=session_id, user_id=user_id, ticket_id=tid, handoff=WAITING,
                       messages=messages, created_at=now, updated_at=now, revision=1)
        ticket = dict(ticket_id=tid, session_id=session_id, user_id=user_id, group=default_ticket_group(),
                      title="转人工客服请求", detail=reason, category="other", priority="high",
                      status="待处理", assignee="", created_at=now, handoff=WAITING)
        business_db.insert(db, TICKETS[0], tid, ticket)
        business_db.insert(db, SESSIONS, session_id, session)
        return session


def customer(session_id, user_id, message=None):
    with business_db.transaction(mock_store._DATA_DIR) as db:
        session = business_db.get(db, SESSIONS, session_id)
        if not session or session["user_id"] != user_id:
            return None
        if message is not None and session["handoff"] != CLOSED:
            session["messages"].append({"role": "user", "text": message})
            _save(db, session)
        return session


def changed(session_id, user_id, revision):
    # 订阅只在转人工事务提交后启动。空闲连接轮询时无需争用 SQLite 写锁。
    path = mock_store._DATA_DIR / "business.sqlite3"
    with operation("sqlite.read", "storage"), closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT data FROM records WHERE collection=? AND id=? "
                         "AND json_extract(data,'$.user_id')=? AND json_extract(data,'$.revision')!=?",
                         (SESSIONS, session_id, user_id, revision)).fetchone()
    return json.loads(row[0]) if row else None


def summaries(user_id=None):
    sql = """SELECT id, json_extract(data,'$.created_at'), json_extract(data,'$.updated_at'),
                    json_extract(data,'$.handoff'), json_array_length(data,'$.messages')
             FROM records WHERE collection=?"""
    params = [SESSIONS]
    if user_id is not None:
        sql += " AND json_extract(data,'$.user_id')=?"
        params.append(user_id)
    with business_db.transaction(mock_store._DATA_DIR) as db:
        return [dict(session_id=sid, created_at=created, last_active_at=updated,
                     preview=status, handed_off=True, message_count=count)
                for sid, created, updated, status, count in db.execute(sql, params)]


def admin_history(session_id):
    with business_db.transaction(mock_store._DATA_DIR) as db:
        session = business_db.get(db, SESSIONS, session_id)
        return public(session) if session else None


def staff(ticket_id, identity, action, text=""):
    with business_db.transaction(mock_store._DATA_DIR, TICKETS) as db:
        ticket = business_db.get(db, TICKETS[0], ticket_id)
        if not ticket or not ticket.get("handoff") or not can_access_ticket(identity, ticket):
            raise LookupError("人工工单不存在")
        session = business_db.get(db, SESSIONS, ticket["session_id"])
        if action == "view":
            return dict(public(session), can_handle=ticket["assignee"] == identity.user_id)
        now = mock_store.now_cn()
        if action == "claim":
            if session["handoff"] != WAITING:
                raise Conflict("工单已被认领或结束，请刷新")
            ticket.update(assignee=identity.user_id, status="处理中", handoff=ACTIVE, claimed_at=now)
        elif session["handoff"] != ACTIVE or ticket["assignee"] != identity.user_id:
            raise Conflict("仅当前接管人可处理进行中的会话")
        elif action == "reply" and text.strip():
            session["messages"].append(dict(role="staff", text=text.strip(), time=now))
        elif action == "close":
            ticket.update(handoff=CLOSED, status="已完成", closed_at=now)
        else:
            raise ValueError("请输入回复内容")
        session["handoff"] = ticket["handoff"]
        business_db.save(db, TICKETS[0], ticket_id, ticket)
        _save(db, session)
        return dict(public(session), can_handle=ticket["assignee"] == identity.user_id)


def _save(db, session):
    session["revision"] += 1
    session["updated_at"] = mock_store.now_cn()
    business_db.save(db, SESSIONS, session["session_id"], session)


def public(session):
    return {key: session[key] for key in ("session_id", "ticket_id", "handoff", "messages", "revision")}
