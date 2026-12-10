# -*- coding: utf-8 -*-
"""Trace 查询回归测试。"""
from backend.tracing import TraceStore


def _finished_trace(store: TraceStore, session_id: str, message: str, model: str = ""):
    recorder = store.trace_begin(session_id, message, model_name=model)
    recorder.set_tools(["query_order"])
    store.trace_finish(recorder)
    return recorder.trace


def test_search_applies_before_limit():
    store = TraceStore()
    old = _finished_trace(store, "s1", "needle 查询订单")
    _finished_trace(store, "s2", "其他问题")

    assert store.list_recent(limit=1, search="needle") == [old]


def test_session_filter_applies_before_limit():
    store = TraceStore()
    old = _finished_trace(store, "s1", "第一条")
    _finished_trace(store, "s2", "第二条")

    assert store.list_recent(limit=1, session_id="s1") == [old]


def test_search_matches_tool_and_model_case_insensitively():
    store = TraceStore()
    record = _finished_trace(store, "s1", "普通问题", model="DashScope-Qwen")

    assert store.list_recent(search="QUERY_ORDER") == [record]
    assert store.list_recent(search="dashscope") == [record]


def test_no_filter_returns_newest_first_with_limit():
    store = TraceStore()
    old = _finished_trace(store, "s1", "旧消息")
    new = _finished_trace(store, "s1", "新消息")

    assert store.list_recent() == [new, old]
    assert store.list_recent(limit=1) == [new]


def test_zero_limit_returns_empty():
    store = TraceStore()
    _finished_trace(store, "s1", "消息")

    assert store.list_recent(limit=0) == []
