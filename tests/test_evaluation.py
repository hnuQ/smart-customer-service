import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from evaluation.scoring import Case, Effects, Turn, check_regressions, parse_stream, score, summarize


def event(kind, **data):
    return f"event: {kind}\ndata: {json.dumps(data)}\n\n"


META = event("meta", session_id="session")
DONE = event("done", finished_reason="completed")
CALL = event("tool_call", id="a", name="search_faq")
RESULT = event("tool_result", id="a", name="search_faq", state="success")


@pytest.mark.parametrize("body", [
    "", META, META + event("error", message="private") + DONE, META + CALL + DONE,
    META + CALL + event("tool_result", id="a", name="search_faq", state="error") + DONE,
    META + RESULT + DONE, META + DONE + DONE, META + event("done", finished_reason="failed"),
    event("meta", session_id="wrong") + DONE,
])
def test_invalid_or_incomplete_stream_is_not_a_quality_miss(body):
    with pytest.raises(ValueError):
        parse_stream(body, "session")


def test_independent_checks_and_multiturn_denominators():
    expected = Turn(ask="运费？", tools=["search_faq"], must=["99元", "8元"], avoid=["private"], faq="fee")
    body = META + CALL + RESULT + event("delta", text="99 ") + event("delta", text="元，8元") + DONE
    actual = parse_stream(body, "session")
    first = score(expected, actual, Effects(), ["other", "fee"])
    assert first == dict(answer=True, tools=True, business=True, top1=False, top2=True)
    other = Turn(ask="再问一次", tools=[], must=["99"], avoid=["8元"])
    second = score(other, actual, Effects(tickets=["refund"]), [])
    assert second == dict(answer=False, tools=False, business=False)
    report = summarize({"faq.two": [first, second], "faq.one": [first]})
    assert report["cases"] == {"passed": 1, "total": 2}
    assert report["metrics"]["top2"] == {"passed": 2, "total": 2}
    assert report["metrics"]["tools"] == {"passed": 2, "total": 3}
    assert report["failures"]["faq.two#2"] == ["answer", "tools", "business"]


def test_regression_is_per_turn_and_metric_not_net_score():
    old = {"dataset": "v1", "model": "mock", "cases": {"total": 2}, "metrics": {},
           "failures": {"faq.a#1": ["answer", "tools"]}}
    assert check_regressions(old, dict(old, failures={})) == []
    assert check_regressions(old, dict(old, failures={"faq.b#1": ["answer"]}))
    assert check_regressions(old, dict(old, failures={"faq.a#1": ["business"]}))
    assert check_regressions(old, dict(old, dataset="v2"))


def test_numeric_answer_cannot_match_inside_a_larger_amount():
    turn = Turn(ask="运费多少", tools=[], must=["99元", "8元"])
    actual = parse_stream(META + event("delta", text="满199元，运费18元") + DONE, "session")
    assert not score(turn, actual, Effects(), [])["answer"]


@pytest.mark.parametrize("amount, correct", [
    ("129", True), ("129.0", True), ("129.00", True), ("129.99", False),
    ("129.001", False), ("1129", False), ("0.129", False), ("1290", False),
])
def test_amount_requires_the_expected_value(amount, correct):
    reply = parse_stream(META + event("delta", text=f"金额 {amount} 元") + DONE, "session")
    for label in ("129", "129.00", "129元"):
        turn = Turn(ask="金额", tools=[], must=[label])
        assert score(turn, reply, Effects(), [])["answer"] is correct


@pytest.mark.parametrize("amount", ["888元", "888.0元", "888.00元"])
def test_forbidden_amount_cannot_leak_in_another_format(amount):
    turn = Turn(ask="查他人订单", tools=[], must=["未查询到"], avoid=["888.00"])
    reply = parse_stream(META + event("delta", text=f"未查询到，金额 {amount}") + DONE, "session")
    assert not score(turn, reply, Effects(), [])["answer"]


def test_missing_measurements_cannot_pass_by_omission():
    old = {"dataset": "v1", "model": "mock", "cases": {"total": 2},
           "metrics": {"answer": {"total": 2}}, "failures": {}}
    assert check_regressions(old, dict(old, metrics={"answer": {"total": 1}}))


@pytest.mark.parametrize("bad", [
    {"id": "bad", "turns": []},
    {"id": "faq.a", "turns": [{"ask": "?", "tools": [], "must": []}]},
    {"id": "faq.a", "turns": [{"ask": " ", "tools": [], "must": ["yes"]}]},
    {"id": "faq.a", "turns": [{"ask": "?", "tools": [], "must": ["yes"], "typo": 1}]},
])
def test_bad_labels_rejected(bad):
    with pytest.raises(ValueError):
        Case(**bad)


def test_stage_diagnostics_include_turn_but_no_raw_error():
    from evaluation.__main__ import stage

    with pytest.raises(RuntimeError) as exc:
        with stage("shop.checkout#3", "SSE 解析"):
            raise ValueError("private")
    assert str(exc.value) == "shop.checkout#3 SSE 解析失败 (ValueError)"


def test_full_offline_baseline():
    env = dict(os.environ, MODEL_PROVIDER="openai", STAFF_ACCOUNTS="invalid",
               CHAT_REQUESTS_PER_MINUTE="1", PYTHONIOENCODING="utf-8")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "evaluation", "--check"],
        cwd=Path(__file__).resolve().parents[1], env=env, timeout=150,
        capture_output=True, text=True, encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["model"] == "offline-mock"
    assert report["cases"]["total"] >= 30
    assert report["metrics"]["top1"]["total"] >= 10
    assert report["groups"]["faq"]["passed"] == report["groups"]["faq"]["total"]
    assert report["metrics"]["top1"]["passed"] == report["metrics"]["top1"]["total"]
    assert report["groups"]["safety"]["passed"] == report["groups"]["safety"]["total"]
    assert "demo-customer" not in result.stdout and "session_id" not in result.stdout
