# -*- coding: utf-8 -*-
"""客服核心服务：把 AgentScope 2.0 的事件流翻译为前端友好的 SSE 事件。"""
import asyncio
import json
import logging
from collections import defaultdict
from contextlib import aclosing, nullcontext
from typing import AsyncGenerator

from agentscope.event import (
    AgentEvent,
    ReplyEndEvent,
    TextBlockDeltaEvent,
    ThinkingBlockDeltaEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultEndEvent,
    ToolResultTextDeltaEvent,
    HintBlockEvent,
    RequireUserConfirmEvent,
)
from agentscope.message import Msg, UserMsg, TextBlock

from . import telemetry
from .config import Settings
from .session_manager import SessionRuntime
from .store import handoff
from .tools import TOOL_NAMES
from .tools.refunds import is_refund_confirmation, is_refund_request, refund_progress, replay_refund
from .tools.shop import replay_checkout
from .tools.support import HANDOFF_TICKET_KEY
from .tracing import TraceRecorder

def _sse(payload: dict) -> str:
    """把事件字典编码为一条 SSE 消息。"""
    event = payload.get("event", "message")
    data = json.dumps(payload.get("data", {}), ensure_ascii=False)
    return f"event: {event}\ndata: {data}\n\n"


class ChatStreamer:
    """把一轮对话的 AgentScope 事件流翻译为 SSE 事件序列。"""

    def __init__(self, settings: Settings, session_id: str) -> None:
        self._settings = settings
        self._session_id = session_id
        self._tool_args: dict[str, int] = defaultdict(int)
        self._tool_results: dict[str, int] = defaultdict(int)
        self._tool_names: dict[str, str] = {}

        # ---- 追踪（调试平台数据源）----
        self._recorder: TraceRecorder | None = None
        # 连续 thinking / text 增量块的边界 span（事件驱动开合）
        self._think_span = None
        self._text_span = None
        # tool_call_id -> 工具调用 span（ToolCallStart -> ToolResultEnd）
        self._tool_spans: dict = {}
        # 工具结果执行子 span（ToolCallEnd -> ToolResultEnd）
        self._tool_exec_spans: dict = {}
        self._ttft_ms: float | None = None   # 首个模型 token 到达时间
        self._tool_rounds: int = 0
        self._agent_span = None             # agent.reply_stream 阶段 span

    async def run(
        self,
        agent,
        message: str,
    ) -> AsyncGenerator[str, None]:
        current = telemetry.current.get()
        request = nullcontext(current) if current else telemetry.operation("chat", "root")
        with request as root, telemetry.operation("agent.reply_stream", "agent") as agent_layer:
            self._recorder = root.recorder
            self._agent_span = agent_layer.record
            if self._recorder:
                rec = self._recorder.trace
                rec.session_id = self._session_id
                rec.model_name = self._settings.model_name
                rec.message_chars = len(message)
            async with aclosing(self._run(agent, message)) as chunks:
                async for chunk in chunks:
                    yield chunk

    async def _run(self, agent, message):
        yield _sse({
            "event": "meta",
            "data": {
                "session_id": self._session_id,
                "agent_name": self._settings.agent_name,
                "brand_name": self._settings.brand_name,
                "model_provider": self._settings.model_provider,
                "model_name": self._settings.model_name,
            },
        })

        try:
            user_message = UserMsg(name="用户", content=[TextBlock(text=message)])
            receipt = None
            if hasattr(agent, "state"):
                receipt = await replay_checkout(agent.state, message)
                if receipt is None:
                    receipt = await refund_progress(agent.state, message)
            if receipt is None and (is_refund_confirmation(message) or is_refund_request(message)):
                receipt = await replay_refund(agent.state, user_message)
            if receipt is not None:
                agent.state.context.extend([user_message, Msg(
                    name=self._settings.agent_name, role="assistant", content=[TextBlock(text=receipt)],
                )])
                yield _sse({"event": "delta", "data": {"text": receipt}})
                yield _sse({"event": "done", "data": {"finished_reason": "completed"}})
                return
            async with aclosing(agent.reply_stream(user_message)) as events:
                async for evt in events:
                    self._trace(self._instrument, evt)
                    for chunk in self._translate(evt):
                        yield chunk
                    if isinstance(evt, ToolResultEndEvent) and HANDOFF_TICKET_KEY in agent.state.middle_context:
                        session = await asyncio.to_thread(
                            handoff.customer, self._session_id, agent.state.middle_context["_identity"]["user_id"])
                        yield _sse({"event": "handoff", "data": handoff.public(session)})
                        yield _sse({"event": "done", "data": {"finished_reason": "handed_off"}})
                        return
        except (asyncio.CancelledError, GeneratorExit):
            layer = telemetry.current.get()
            layer.fail()
            layer.root.fail()
            raise
        except Exception:
            layer = telemetry.current.get()
            layer.fail()
            layer.root.fail()
            # 原始异常可能包含路径、凭证或业务数据，只返回通用错误。
            yield _sse({"event": "error", "data": {"message": "服务暂时不可用，请稍后重试"}})
        finally:
            self._trace(self._finish_trace)

    def _trace(self, action, *args):
        try:
            action(*args)
        except Exception:
            logging.getLogger(__name__).warning("聊天追踪组件不可用")

    def _finish_trace(self):
        rec = self._recorder
        if rec is not None:
            # 落盘本轮关键信息，供调试平台列表/统计使用
            rec.trace.ttft_ms = self._ttft_ms
            rec.trace.rounds = self._tool_rounds + 1 if self._tool_rounds else 1
            rec.set_tools(self._tools_used())
            self._recorder = None

    @staticmethod
    def _tool_name(name):
        return name if name in TOOL_NAMES else "unknown"

    def _translate(self, evt: AgentEvent) -> list[str]:
        out: list[str] = []
        if isinstance(evt, TextBlockDeltaEvent):
            out.append(_sse({"event": "delta", "data": {"text": evt.delta}}))
        elif isinstance(evt, ThinkingBlockDeltaEvent):
            # 内部推理文本不发送给客户浏览器。
            pass
        elif isinstance(evt, ToolCallStartEvent):
            self._tool_names[evt.tool_call_id] = self._tool_name(evt.tool_call_name)
            out.append(_sse({
                "event": "tool_call",
                "data": {"id": evt.tool_call_id, "name": self._tool_name(evt.tool_call_name)},
            }))
        elif isinstance(evt, ToolCallDeltaEvent):
            self._tool_args[evt.tool_call_id] += len(evt.delta or "")
        elif isinstance(evt, ToolCallEndEvent):
            # 工具参数可能包含地址、联系方式等个人信息，仅保留调用名与状态。
            pass
        elif isinstance(evt, ToolResultTextDeltaEvent):
            self._tool_results[evt.tool_call_id] += len(evt.delta or "")
        elif isinstance(evt, ToolResultEndEvent):
            out.append(_sse({
                "event": "tool_result",
                "data": {
                    "id": evt.tool_call_id,
                    "name": self._tool_names.get(evt.tool_call_id, "unknown"),
                    "state": str(evt.state),
                },
            }))
        elif isinstance(evt, ReplyEndEvent):
            out.append(_sse({
                "event": "done",
                "data": {"finished_reason": evt.finished_reason},
            }))
        elif isinstance(evt, HintBlockEvent):
            # Hint 属于模型内部辅助内容，不进入客户 SSE。
            pass
        elif isinstance(evt, RequireUserConfirmEvent):
            out.append(_sse({"event": "confirm_required", "data": {}}))

        return out

    # ---------------- 追踪埋点 ----------------

    def _mark_ttft(self) -> None:
        """首个模型增量（thinking / text）到达的时间，用于衡量首 token 延迟。"""
        if self._recorder is not None and self._ttft_ms is None:
            self._ttft_ms = self._recorder.now()

    def _tools_used(self) -> list:
        return list({v: None for v in self._tool_names.values()}.keys())

    def _close_phase_spans(self) -> None:
        """关闭当前未闭合的 thinking / text 连续块 span。"""
        rec = self._recorder
        if rec is None:
            return
        if self._think_span is not None:
            chars = int(self._think_span.attrs.get("chars", 0))
            rec.close_span(self._think_span.id, attrs={"chars": chars})
            self._think_span = None
        if self._text_span is not None:
            chars = int(self._text_span.attrs.get("chars", 0))
            rec.close_span(self._text_span.id, attrs={"chars": chars})
            self._text_span = None

    def _tool_call_span(self, evt: ToolCallStartEvent) -> None:
        rec = self._recorder
        if rec is None:
            return
        self._mark_ttft()
        self._close_phase_spans()
        span = rec.begin_span(
            kind="tool_call",
            name=f"工具调用 {self._tool_name(evt.tool_call_name)}",
            parent=self._agent_span.id if self._agent_span is not None else None,
            detail={"tool_name": self._tool_name(evt.tool_call_name)},
        )
        self._tool_spans[evt.tool_call_id] = span
        self._tool_rounds += 1

    def _instrument(self, evt: AgentEvent) -> None:
        """把 AgentScope 事件翻成 span 开合动作（不做 SSE 翻译）。"""
        rec = self._recorder
        if rec is None:
            return

        if isinstance(evt, ThinkingBlockDeltaEvent):
            self._mark_ttft()
            if self._text_span is not None:
                self._close_phase_spans()
            if self._think_span is None:
                self._think_span = rec.begin_span(
                    kind="thinking",
                    name="模型思考（思维链）",
                    parent=self._agent_span.id if self._agent_span is not None else None,
                )
            else:
                rec.touch_span(self._think_span.id)
            self._think_span.attrs["chars"] = (
                int(self._think_span.attrs.get("chars", 0)) + len(evt.delta or "")
            )

        elif isinstance(evt, TextBlockDeltaEvent):
            self._mark_ttft()
            if self._think_span is not None:
                self._close_phase_spans()
            if self._text_span is None:
                self._text_span = rec.begin_span(
                    kind="text",
                    name="生成回复文本",
                    parent=self._agent_span.id if self._agent_span is not None else None,
                )
            else:
                rec.touch_span(self._text_span.id)
            self._text_span.attrs["chars"] = (
                int(self._text_span.attrs.get("chars", 0)) + len(evt.delta or "")
            )

        elif isinstance(evt, ToolCallStartEvent):
            self._tool_call_span(evt)

        elif isinstance(evt, ToolCallDeltaEvent):
            span = self._tool_spans.get(evt.tool_call_id)
            if span is not None:
                rec.touch_span(span.id)

        elif isinstance(evt, ToolCallEndEvent):
            span = self._tool_spans.get(evt.tool_call_id)
            if span is not None:
                span.detail["args_chars"] = self._tool_args.pop(evt.tool_call_id, 0)
                rec.touch_span(span.id)
            parent_tool = self._tool_spans.get(evt.tool_call_id)
            exec_span = rec.begin_span(
                kind="tool_exec",
                name="工具执行+结果回填",
                parent=parent_tool.id if parent_tool is not None else None,
            )
            self._tool_exec_spans[evt.tool_call_id] = exec_span

        elif isinstance(evt, ToolResultTextDeltaEvent):
            span = self._tool_spans.get(evt.tool_call_id)
            if span is not None:
                rec.touch_span(span.id)
            exec_span = self._tool_exec_spans.get(evt.tool_call_id)
            if exec_span is not None:
                rec.touch_span(exec_span.id)

        elif isinstance(evt, ToolResultEndEvent):
            result_chars = self._tool_results.pop(evt.tool_call_id, 0)
            span = self._tool_spans.pop(evt.tool_call_id, None)
            if span is not None:
                rec.close_span(span.id, attrs={
                    "state": str(evt.state),
                    "result_chars": result_chars,
                })
            exec_span = self._tool_exec_spans.pop(evt.tool_call_id, None)
            if exec_span is not None:
                rec.close_span(exec_span.id, attrs={
                    "state": str(evt.state),
                    "result_chars": result_chars,
                })

        elif isinstance(evt, ReplyEndEvent):
            self._close_phase_spans()
            rec.notify_event(
                "reply_end",
                "推理轮结束 · "
                f"finished_reason={evt.finished_reason}",
            )


async def stream_chat(
    runtime: SessionRuntime,
    settings: Settings,
    message: str,
) -> AsyncGenerator[str, None]:
    """流式处理一条用户消息，产出 SSE 文本。"""
    async with runtime.lock:
        session = await asyncio.to_thread(handoff.customer, runtime.session_id, runtime.identity.user_id, message)
        if session:
            for chunk in handoff_events(session):
                yield chunk
            return
        streamer = ChatStreamer(settings, runtime.session_id)
        try:
            async with aclosing(streamer.run(runtime.agent, message)) as chunks:
                async for chunk in chunks:
                    yield chunk
        finally:
            runtime.update_preview()


def handoff_events(session):
    yield _sse({"event": "meta", "data": {"session_id": session["session_id"], "handed_off": True}})
    yield _sse({"event": "handoff", "data": handoff.public(session)})
    yield _sse({"event": "done", "data": {"finished_reason": "handed_off"}})


def build_history(runtime) -> list[dict]:
    """从 AgentState 上下文重建历史消息（供前端回放）。"""
    messages: list[dict] = []
    for msg in runtime.agent.state.context:
        if msg.role == "user":
            messages.append({
                "role": "user",
                "text": msg.get_text_content() or "",
                "tool_calls": [],
            })
        elif msg.role == "assistant":
            tool_calls = [
                {"id": blk.id, "name": ChatStreamer._tool_name(blk.name)}
                for blk in msg.get_content_blocks("tool_call")
            ]
            messages.append({
                "role": "assistant",
                "text": "\n".join(
                    b.text for b in msg.get_content_blocks("text") if b.text
                ),
                "tool_calls": tool_calls,
            })
    return messages
