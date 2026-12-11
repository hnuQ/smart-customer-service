"""OpenTelemetry spans and their local Fire Trace representation for chat requests."""
import logging
import os
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, StatusCode

from .tracing import SpanRecord, TraceRecorder, trace_store


def create_provider():
    provider = TracerProvider(resource=Resource({"service.name": "customer-service"}))
    if os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        except Exception:
            logging.getLogger(__name__).warning("OTLP 导出初始化失败，保留本地追踪")
    return provider


provider = create_provider()


@dataclass
class Layer:
    span: trace.Span
    recorder: TraceRecorder | None
    record: SpanRecord | None
    root: "Layer | None" = None

    def fail(self):
        self.span.set_status(StatusCode.ERROR)
        if self.record:
            self.record.status = "error"


current = ContextVar("customer_service_span", default=None)


@contextmanager
def operation(name, kind, *, server=False):
    parent = current.get()
    if parent is None and kind != "root":
        yield None
        return

    context = trace.set_span_in_context(parent.span, Context()) if parent else Context()
    sdk_kind = SpanKind.SERVER if server else SpanKind.INTERNAL
    try:
        span = provider.get_tracer("customer_service").start_span(name, context=context, kind=sdk_kind)
    except Exception:
        logging.getLogger(__name__).warning("Span 创建失败，保留本地追踪")
        span = trace.INVALID_SPAN
    ids = span.get_span_context()
    recorder = parent.recorder if parent else None
    record = None
    try:
        if not parent:
            recorder = trace_store.trace_begin("", "", trace_id=format(ids.trace_id, "032x") if ids.is_valid else None)
        if recorder:
            # Standard spans close in their own execution context, including worker threads.
            record = SpanRecord(
                id=format(ids.span_id, "016x") if ids.is_valid else uuid.uuid4().hex[:16],
                trace_id=recorder.trace_id, name=name, kind=kind,
                parent=parent.record.id if parent and parent.record else None,
                start_ms=recorder.now(),
            )
            recorder.trace.spans.append(record)
            if not parent:
                recorder.root_id = record.id
    except Exception:
        logging.getLogger(__name__).warning("Fire Trace 记录不可用")
    layer = Layer(span, recorder, record)
    layer.root = (parent.root or parent) if parent else None
    token = current.set(layer)
    try:
        with trace.use_span(span, record_exception=False, set_status_on_exception=False):
            yield layer
    except BaseException:
        layer.fail()
        raise
    finally:
        current.reset(token)
        if record:
            record.end_ms = recorder.now()
            record.open = False
        if recorder and not parent:
            try:
                if record and record.status == "error":
                    recorder.fail("请求未完成")
                trace_store.trace_finish(recorder)
            except Exception:
                logging.getLogger(__name__).warning("Fire Trace 保存失败")
        try:
            span.end()
        except Exception:
            logging.getLogger(__name__).warning("Span 导出失败")


def traced_tool(fn):
    @wraps(fn)
    async def call(*args, **kwargs):
        with operation("tool." + fn.__name__, "tool") as layer:
            result = await fn(*args, **kwargs)
            if layer and isinstance(result, dict) and result.get("success") is False:
                layer.fail()
            return result
    return call


class ChatTraceMiddleware:
    """Keep the request span open through the final SSE body or disconnect."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"], scope.get("method"), scope.get("path")) != ("http", "POST", "/api/chat"):
            return await self.app(scope, receive, send)
        with operation("POST /api/chat", "root", server=True) as root:
            body_complete = False

            async def traced_send(message):
                nonlocal body_complete
                if message["type"] == "http.response.start":
                    status = message["status"]
                    root.span.set_attribute("http.response.status_code", status)
                    if status >= 400:
                        root.fail()
                await send(message)
                if message["type"] == "http.response.body" and not message.get("more_body"):
                    body_complete = True

            async def traced_receive():
                message = await receive()
                if message["type"] == "http.disconnect" and not body_complete:
                    root.fail()
                return message

            await self.app(scope, traced_receive, traced_send)
