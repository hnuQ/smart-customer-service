"""部署配置检查和普通会话保留策略，仅由本机命令调用。"""
import asyncio
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from .store import business_db, conversations, handoff, mock_store
from .store.knowledge import KnowledgeError, read_library


def _valid_origin(origin):
    try:
        parsed = urlsplit(origin)
        return (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                and parsed.port != 0 and not parsed.path and not parsed.query and not parsed.fragment
                and "*" not in origin and not any(c.isspace() for c in origin))
    except ValueError:
        return False


def _configured(value):
    return (isinstance(value, str) and value and value == value.strip()
            and value != "sk-xxxx" and not value.startswith(("<", "demo-")))


def deployment_errors(settings, *, requested_provider=""):
    """只输出字段名和整改建议，绝不打印配置对象或输入值。"""
    errors = []
    if settings.faq_path:
        try:
            read_library(settings.faq_path)
        except KnowledgeError as exc:
            errors.append(str(exc))
    if settings.demo_auth_enabled:
        errors.append("关闭 DEMO_AUTH_ENABLED")
    keys = {"openai": settings.openai_api_key, "dashscope": settings.dashscope_api_key}
    if (requested_provider.strip().lower() not in ("", settings.model_provider)
            or not _configured(keys.get(settings.model_provider))):
        errors.append("配置有效的 MODEL_PROVIDER 和对应的模型密钥")
    if not 1 <= settings.port <= 65535 or settings.max_sessions <= 0 or settings.session_ttl_minutes <= 0:
        errors.append("检查 PORT、MAX_SESSIONS 和 SESSION_TTL_MINUTES")
    if settings.chat_requests_per_minute <= 0:
        errors.append("启用 CHAT_REQUESTS_PER_MINUTE")
    if not all(_valid_origin(origin) for origin in settings.allowed_origins):
        errors.append("ALLOWED_ORIGINS 只允许明确的 HTTPS 来源，不含路径或通配符")

    tokens = [settings.admin_token]
    customers = settings.customer_tokens
    if not isinstance(customers, dict) or not customers or not all(k.strip() for k in customers):
        errors.append("配置 CUSTOMER_TOKENS 客户映射")
    else:
        tokens.extend(customers.values())
    accounts = settings.staff_accounts
    staff_ids = ["admin"]
    if not isinstance(accounts, dict) or not (accounts or settings.staff_token):
        errors.append("配置 STAFF_ACCOUNTS 或 STAFF_TOKEN")
    else:
        for name, account in accounts.items():
            staff_ids.append(name)
            groups = account.get("groups") if isinstance(account, dict) else None
            if (not name.strip() or not isinstance(groups, list) or not groups
                    or not all(isinstance(g, str) and g.strip() for g in groups)):
                errors.append("检查 STAFF_ACCOUNTS 的账号和组列表")
                break
            tokens.append(account.get("token"))
    if settings.staff_token:
        staff_ids.append(settings.staff_id)
        tokens.append(settings.staff_token)
        if not settings.staff_groups or not settings.staff_id.strip():
            errors.append("为 STAFF_TOKEN 配置 STAFF_ID 和 STAFF_GROUPS")
    if len(set(staff_ids)) != len(staff_ids) or any(name != name.strip() for name in staff_ids):
        errors.append("STAFF_ACCOUNTS 和 STAFF_ID 的账号须唯一，不得使用 admin 或带首尾空格")
    if not all(_configured(v) for v in tokens) or len(set(tokens)) != len(tokens):
        errors.append("管理员、客服和客户令牌应独立、非空且非演示值或占位符")
    directory = mock_store._DATA_DIR
    db = directory / "business.sqlite3"
    if not os.access(directory, os.W_OK) or (db.exists() and not os.access(db, os.R_OK | os.W_OK)):
        errors.append("检查业务数据目录及 SQLite 读写权限")
    return errors


_ELIGIBLE = """
    collection=? AND json_extract(data,'$.last_active_at') < ?
    AND NOT EXISTS (SELECT 1 FROM records human WHERE human.collection=? AND human.id=records.id)
"""


def _candidates(params):
    path = mock_store._DATA_DIR / "business.sqlite3"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return [row[0] for row in db.execute("SELECT id FROM records WHERE " + _ELIGIBLE, params)]


def _remove_idle(params, sid):
    with business_db.transaction(mock_store._DATA_DIR) as db:
        return db.execute("DELETE FROM records WHERE " + _ELIGIBLE + " AND id=?", (*params, sid)).rowcount


async def prune(days: int, *, apply: bool) -> int:
    if days <= 0:
        return 0
    now = datetime.now()
    if days >= now.toordinal():
        return 0
    cutoff = (now - timedelta(days=days)).isoformat()
    params = (conversations.SESSIONS, cutoff, handoff.SESSIONS)
    ids = await asyncio.to_thread(_candidates, params)
    if not apply:
        return len(ids)
    removed = 0
    for sid in ids:
        # 等待中的请求可能更新会话或转人工，锁内按同一截止时间重新判断。
        async with conversations.turn_lock(sid):
            removed += await asyncio.to_thread(_remove_idle, params, sid)
    return removed
