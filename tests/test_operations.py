import asyncio
import json
import sys
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from backend.config import get_settings
from backend.store import conversations, handoff, mock_store
from tests.test_refund_approval import ADMIN, CUSTOMER, OTHER_CUSTOMER, STAFF, client


async def test_quota_shared_by_chat_and_create_before_any_side_effect(monkeypatch):
    monkeypatch.setenv("CHAT_REQUESTS_PER_MINUTE", "2")
    get_settings.cache_clear()
    async with client() as api:
        assert (await api.post("/api/sessions")).status_code == 401
        sid = (await api.post("/api/sessions", headers=CUSTOMER)).json()["session_id"]
        payload = {"session_id": sid, "message": "运费怎么算？"}
        assert (await api.post("/api/chat", headers=CUSTOMER, json=payload)).status_code == 200
        payload["message"] = "请转人工客服"
        denied = await api.post("/api/chat", headers=CUSTOMER, json=payload)
        assert denied.status_code == 429 and 1 <= int(denied.headers["retry-after"]) <= 60
        assert "event: meta" not in denied.text
        assert handoff.customer(sid, "U10001") is None
        assert (await api.post("/api/sessions", headers=CUSTOMER)).status_code == 429
        assert (await api.post("/api/sessions", headers=OTHER_CUSTOMER)).status_code == 200
        assert (await api.get("/api/sessions", headers=CUSTOMER)).status_code == 200
        assert (await api.get("/api/refund-approvals", headers=CUSTOMER)).status_code == 200


async def test_quota_concurrent_window_and_reset(monkeypatch):
    from backend import operations

    assert get_settings().chat_requests_per_minute == 30
    monkeypatch.setattr(operations, "_now", lambda: 101.5)
    counts = await asyncio.gather(*(asyncio.to_thread(operations.consume, "customer", 3) for _ in range(9)))
    assert counts.count(0) == 3 and counts.count(60) == 6
    monkeypatch.setattr(operations, "_now", lambda: 161.1)
    assert operations.consume("customer", 3) == 1
    monkeypatch.setattr(operations, "_now", lambda: 161.5)
    assert operations.consume("customer", 3) == 0
    assert operations.consume("customer", 0) == 0


async def test_audit_is_admin_only_and_redacted():
    path = "/api/admin/audit"
    async with client() as api:
        assert (await api.get(path)).status_code == 401
        for headers in (CUSTOMER, STAFF):
            assert (await api.get(path, headers=headers)).status_code == 403
        await api.post("/api/chat", headers=CUSTOMER, json={"message": "手机号后四位 3721，把 P1001 加到购物车 PRIVATE"})
        await api.post("/api/admin/refund-approvals/PRIVATE", headers=ADMIN, json={"action": "approve"})
        await api.post("/api/debug/clear", headers=STAFF)
        response = await api.get(path, headers=ADMIN)
        assert response.headers["cache-control"] == "no-store"
        events = response.json()["events"]
        assert any(e["action"] == "tool.add_to_cart" and e["outcome"] == "success" for e in events)
        assert any(e["action"] == "approve" and e["status"] == 404 for e in events)
        assert any(e["role"] == "staff" and e["status"] == 403 for e in events)
        assert all(e["actor"] and e["at"] for e in events)
        for marker in ("PRIVATE", "U10001", "手机号后四位", "P1001", "demo-", "agent_a", "Bearer"):
            assert marker not in response.text
        assert len((await api.get(path + "?limit=1", headers=ADMIN)).json()["events"]) == 1
        assert (await api.get(path + "?limit=201", headers=ADMIN)).status_code == 422


async def test_audit_failure_preserves_write_and_redacts_exception(monkeypatch, caplog):
    from backend import operations

    def fail(event):
        raise RuntimeError("PRIVATE")

    monkeypatch.setattr(operations, "_append", fail)
    async with client() as api:
        response = await api.post("/api/sessions", headers=CUSTOMER)
        assert response.status_code == 200
        assert conversations.load(response.json()["session_id"])
    assert "审计写入失败" in caplog.text and "PRIVATE" not in caplog.text


async def test_retention_preview_active_and_handoff_protection(monkeypatch):
    from backend import maintenance
    from backend.maintenance import prune

    old = (datetime.now() - timedelta(days=40)).isoformat()
    for sid in ("idle", "human", "active"):
        conversations.create(sid, "U10001", old)
    conversations.create("new", "U10001", datetime.now().isoformat())
    handoff.begin("human", "U10001", "test", [])
    orders = await mock_store.order_store.all()
    assert await prune(0, apply=True) == 0
    assert await prune(30, apply=False) == 2
    assert conversations.load("idle")
    loop = asyncio.get_running_loop()
    selected = asyncio.Event()
    candidates = maintenance._candidates

    def signal_selection(params):
        ids = candidates(params)
        assert "active" in ids
        loop.call_soon_threadsafe(selected.set)
        return ids

    async with conversations.turn_lock("active"):
        with monkeypatch.context() as patch:
            patch.setattr(maintenance, "_candidates", signal_selection)
            job = asyncio.create_task(prune(30, apply=True))
            await asyncio.wait_for(selected.wait(), 5)
            conversations.save("active", "U10001", 0, [], {}, "updated")
    assert await asyncio.wait_for(job, 5) == 1
    assert not conversations.load("idle")
    assert all(conversations.load(sid) for sid in ("active", "human", "new"))
    assert await mock_store.order_store.all() == orders
    assert await prune(30, apply=True) == 0


def test_deployment_checks_reject_unsafe_settings_without_values():
    from backend.maintenance import deployment_errors

    base = replace(get_settings(), demo_auth_enabled=False, model_provider="openai",
                   openai_api_key="fake-key", customer_tokens={"U10001": "fake-user"},
                   staff_accounts={"alice": {"token": "fake-staff", "groups": ["team"]}},
                   staff_token=None, admin_token="fake-admin", allowed_origins=("https://shop.example.org",))
    assert deployment_errors(base) == []
    assert not deployment_errors(replace(base, staff_token="fake-legacy", staff_id="bob", staff_groups=("team",)))
    for changes in ({"demo_auth_enabled": True}, {"model_provider": "mock"},
                    {"staff_token": "fake-legacy", "staff_id": "alice"},
                    {"staff_token": "fake-legacy", "staff_id": "admin"},
                    {"staff_accounts": {"admin": base.staff_accounts["alice"]}},
                    {"staff_accounts": {" alice": base.staff_accounts["alice"]}},
                    {"openai_api_key": "sk-xxxx"},
                    {"openai_api_key": None}, {"admin_token": "fake-user"},
                    {"staff_accounts": {}}, {"allowed_origins": ("*",)},
                    {"allowed_origins": ("https://example.org/path",)},
                    {"chat_requests_per_minute": 0}, {"customer_tokens": {}}):
        errors = deployment_errors(replace(base, **changes))
        assert errors and "fake-" not in json.dumps(errors)


@pytest.mark.parametrize("key", ["STAFF_ACCOUNTS", "PORT", "CHAT_HISTORY_DAYS", "MODEL_PROVIDER"])
def test_check_reports_invalid_field_without_value(monkeypatch, capsys, key):
    import run

    monkeypatch.setattr(sys, "argv", ["run.py", "--check"])
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "")
    monkeypatch.setenv(key, "PRIVATE")
    with pytest.raises(SystemExit) as exc:
        run.main()
    captured = capsys.readouterr()
    output = captured.err + captured.out
    diagnostics = captured.out if key == "MODEL_PROVIDER" else captured.err.splitlines()[-1]
    assert exc.value.code and key in diagnostics and "PRIVATE" not in output


def test_retention_off_by_default(monkeypatch, capsys):
    import run

    monkeypatch.setattr(sys, "argv", ["run.py", "--retention", "preview"])
    run.main()
    assert "CHAT_HISTORY_DAYS=0" in capsys.readouterr().out


@pytest.mark.parametrize("key", ["CHAT_REQUESTS_PER_MINUTE", "CHAT_HISTORY_DAYS"])
def test_negative_settings_rejected(monkeypatch, key):
    monkeypatch.setenv(key, "-1")
    get_settings.cache_clear()
    with pytest.raises(ValueError, match=key):
        get_settings()
