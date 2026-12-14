"""离线客服评测的标注、公开事件解析和计分规则。"""
import json
import re
from dataclasses import dataclass
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True, str_min_length=1)


class Checkout(Label):
    items: dict[str, int]
    amount: float
    address: str
    status: str


class Effects(Label):
    """每轮结束时相对初始样本的累计业务变化。"""
    cart: dict[str, int] = Field(default_factory=dict)
    orders: dict[str, str] = Field(default_factory=dict)
    tickets: list[str] = Field(default_factory=list)
    checkout: list[Checkout] = Field(default_factory=list)


class Turn(Label):
    ask: str = Field(max_length=4000)
    tools: list[str]
    must: list[str] = Field(min_length=1)
    avoid: list[str] = Field(default_factory=list)
    effects: Effects = Field(default_factory=Effects)
    faq: str | None = None
    handoff: bool = False


class Case(Label):
    id: str = Field(pattern=r"^[a-z]+\.[a-z_]+$")
    turns: list[Turn] = Field(min_length=1)


@dataclass
class Reply:
    text: str
    tools: list[str]
    handoff: bool


def parse_stream(body, session_id):
    events = []
    for frame in body.replace("\r\n", "\n").strip().split("\n\n"):
        name, payload = frame.split("\ndata: ", 1)
        events.append((name.removeprefix("event: "), json.loads(payload)))
    if (events[0][0] != "meta" or events[0][1]["session_id"] != session_id
            or events[-1][0] != "done"):
        raise ValueError("会话不匹配或缺少首尾事件")
    text, calls, pending = [], {}, set()
    handoff = False
    for name, data in events[1:-1]:
        if name == "delta":
            text.append(data["text"])
        elif name == "tool_call" and data["id"] not in calls:
            calls[data["id"]] = data["name"]
            pending.add(data["id"])
        elif name == "tool_result" and data["id"] in pending:
            if data["state"] != "success" or calls[data["id"]] != data["name"]:
                raise ValueError("工具未成功执行或与调用不匹配")
            pending.remove(data["id"])
        elif name == "handoff" and not handoff and data["session_id"] == session_id:
            handoff = True
            text.append(data["handoff"])
        else:
            raise ValueError("意外的 SSE 事件")
    reason = "handed_off" if handoff else "completed"
    if pending or events[-1][1]["finished_reason"] != reason or not "".join(text).strip():
        raise ValueError("回复为空、工具未完成或结束状态异常")
    return Reply("".join(text), list(calls.values()), handoff)


def _compact(text):
    return "".join(text.split())


def _contains(text, label):
    value = _compact(label)
    number = r"\d+(?:\.\d+)?"
    if amount := re.fullmatch(f"({number})(元?)", value):
        expected, unit = amount.groups()
        return any(Decimal(match) == Decimal(expected)
                   for match in re.findall(rf"(?<![\d.-])({number})(?!\d|\.\d){unit}", text))
    left = r"(?<!\d)(?<!\d\.)" if value[0].isdigit() else ""
    right = r"(?!\d)" if value[-1].isdigit() else ""
    return re.search(left + re.escape(value) + right, text) is not None


def score(turn, reply, effects, ranked):
    text = _compact(reply.text)
    checks = {
        "answer": (reply.handoff == turn.handoff
                   and all(_contains(text, s) for s in turn.must)
                   and not any(_compact(s) in text or _contains(text, s) for s in turn.avoid)),
        "tools": reply.tools == turn.tools,
        "business": effects == turn.effects,
    }
    if turn.faq:
        checks.update(top1=turn.faq in ranked[:1], top2=turn.faq in ranked[:2])
    return checks


def _count(values):
    return {"passed": sum(values), "total": len(values)}


def summarize(results):
    # 独立检索探针用于定位问题，不重复扣除对话成绩。
    passed = {}
    metrics, groups, failures = {}, {}, {}
    for case_id, turns in results.items():
        passed[case_id] = all(t["answer"] and t["tools"] and t["business"] for t in turns)
        groups.setdefault(case_id.split(".")[0], []).append(passed[case_id])
        for index, checks in enumerate(turns, 1):
            for metric, ok in checks.items():
                metrics.setdefault(metric, []).append(ok)
                if not ok:
                    failures.setdefault(f"{case_id}#{index}", []).append(metric)
    return {
        "cases": _count(passed.values()),
        "groups": {k: _count(v) for k, v in groups.items()},
        "metrics": {k: _count(v) for k, v in metrics.items()},
        "failures": failures,
    }


def check_regressions(baseline, current):
    if baseline["dataset"] != current["dataset"] or baseline["model"] != current["model"]:
        return ["模型、评测样本或数据源变化，需要复核基线"]

    def totals(report):
        return {k: v["total"] for k, v in report["metrics"].items()}

    if totals(baseline) != totals(current) or baseline["cases"]["total"] != current["cases"]["total"]:
        return ["场景或指标计数与基线不一致"]
    return [
        f"{key} {metric}"
        for key, misses in current["failures"].items()
        for metric in misses if metric not in baseline["failures"].get(key, [])
    ]
