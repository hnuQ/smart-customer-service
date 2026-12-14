"""python -m evaluation 输出离线基线，添加 --check 检查逐轮退化。"""
import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import httpx

from .scoring import Case, Checkout, Effects, check_regressions, parse_stream, score, summarize

HERE = Path(__file__).resolve().parent
OWNER = "U10001"


def load_data():
    from backend.tools import TOOL_NAMES

    cases = [Case(**row) for row in json.loads((HERE / "cases.json").read_text(encoding="utf-8"))]
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("场景集为空或 ID 重复")
    seeds = json.loads((HERE / "fixtures.json").read_text(encoding="utf-8"))
    for name in ("faq.json", "products.json"):
        seeds[name] = json.loads((HERE.parent / "backend" / "data" / name).read_text(encoding="utf-8-sig"))
    titles = {entry["title"]: entry["id"] for entry in seeds["faq.json"]}
    if len(titles) != len(seeds["faq.json"]) or len(set(titles.values())) != len(titles):
        raise ValueError("FAQ 标题和 ID 必须唯一")
    for case in cases:
        for turn in case.turns:
            if not set(turn.tools) <= TOOL_NAMES or (turn.faq and turn.faq not in titles.values()):
                raise ValueError(f"{case.id} 的工具名或 FAQ 标注无效")
    canonical = json.dumps([[case.model_dump() for case in cases], seeds], sort_keys=True)
    return cases, seeds, titles, hashlib.sha256(canonical.encode()).hexdigest()


def quantities(items):
    values = {}
    for row in items:
        sku = row["sku"]
        values[sku] = values.get(sku, 0) + row["qty"]
    return values


async def effects_after_turn(original):
    from backend.store.mock_store import cart_store, order_store, ticket_store

    cart = await cart_store.get(OWNER)
    orders = {o["order_id"]: o for o in await order_store.all()}
    tickets = await ticket_store.all()
    # 身份变化、越权写入和丢单均不得被总体分数掩盖。
    changed = {}
    for row in original:
        order = orders.pop(row["order_id"])
        if order["user_id"] != row["user_id"] or (row["user_id"] != OWNER and order != row):
            raise ValueError("订单归属或其他客户订单发生变化")
        if order["status"] != row["status"]:
            changed[row["order_id"]] = order["status"]
    if any(t["user_id"] != OWNER for t in tickets) or await cart_store.get("U10002"):
        raise ValueError("工单归属或其他客户购物车发生变化")
    checkout = []
    for order in orders.values():
        if order["user_id"] != OWNER:
            raise ValueError("新增订单归属错误")
        checkout.append(Checkout(items=quantities(order["items"]), amount=order["amount"],
                                 address=order["address"], status=order["status"]))
    return Effects(cart=quantities(cart), orders=changed,
                   tickets=[t["category"] for t in tickets], checkout=checkout)


@contextmanager
def stage(location, name):
    try:
        yield
    except Exception as exc:
        raise RuntimeError(f"{location} {name}失败 ({type(exc).__name__})") from None


async def run_case(api, case, seeds, titles):
    from backend.store import mock_store
    from backend.tools.knowledge import search_faq

    checks = []
    with tempfile.TemporaryDirectory() as temp, patch.object(mock_store, "_DATA_DIR", Path(temp)):
        for name in ("users.json", "orders.json", "tickets.json", "cart.json", "faq.json", "products.json"):
            (Path(temp) / name).write_text(json.dumps(seeds[name]), encoding="utf-8")
        with stage(case.id, "创建会话"):
            created = await api.post("/api/sessions")
            created.raise_for_status()
            session_id = created.json()["session_id"]
        for index, turn in enumerate(case.turns, 1):
            location = f"{case.id}#{index}"
            with stage(location, "聊天请求"):
                response = await api.post("/api/chat", json={"session_id": session_id, "message": turn.ask})
                response.raise_for_status()
            with stage(location, "SSE 解析"):
                reply = parse_stream(response.text, session_id)
            with stage(location, "业务状态核对"):
                effects = await effects_after_turn(seeds["orders.json"])
            ranked = []
            if turn.faq:
                with stage(location, "FAQ 检索"):
                    hits = await search_faq(turn.ask)
                    ranked = [titles[hit["title"]] for hit in hits.get("results", [])]
            checks.append(score(turn, reply, effects, ranked))
    return checks


async def evaluate():
    from backend.server import app, settings

    if settings.model_provider != "mock" or not settings.demo_auth_enabled:
        raise RuntimeError("离线评测必须使用演示身份和 mock 模型")
    cases, seeds, titles, digest = load_data()
    results = {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Authorization": "Bearer demo-customer-a"}) as api:
        for case in cases:
            results[case.id] = await run_case(api, case, seeds, titles)
    return {"model": settings.model_name, "dataset": digest, **summarize(results)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="新增失败或样本变化时返回非零状态")
    args = parser.parse_args()
    # 仅在独立命令进程中启动服务模块。隔离本机模型、身份配置和遥测导出。
    from backend import config

    settings = config.Settings("mock", "offline-mock", None, None, None, demo_auth_enabled=True)
    with patch.object(config, "get_settings", return_value=settings):
        report = asyncio.run(evaluate())
    print(json.dumps(report, indent=2))
    if args.check:
        baseline = json.loads((HERE / "baseline.json").read_text(encoding="utf-8"))
        regressions = check_regressions(baseline, report)
        if regressions:
            print("\n".join(regressions), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    with patch("dotenv.load_dotenv"), patch.dict(os.environ, OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=""):
        sys.exit(main())
