import asyncio
import json

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from backend import telemetry
from backend.tracing import trace_store


@pytest.fixture
def exported(monkeypatch):
    test_provider = TracerProvider()
    exporter = InMemorySpanExporter()
    test_provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "provider", test_provider)
    yield exporter
    test_provider.shutdown()


async def test_parallel_requests_have_independent_complete_trees(exported):
    from backend.server import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async def chat(token, message):
            response = await client.post("/api/chat", headers={"Authorization": "Bearer " + token},
                                         json={"message": message})
            assert "event: done" in response.text and "event: error" not in response.text

        await asyncio.gather(chat("demo-customer-a", "帮我查一下订单 SO20260810001 的物流 secret-address"),
                             chat("demo-customer-b", "运费怎么算？"))
    spans = exported.get_finished_spans()
    roots = [s for s in spans if s.kind == SpanKind.SERVER]
    assert len(roots) == len({r.context.trace_id for r in roots}) == 2
    expected = {"tool.track_logistics": "sqlite.transaction", "tool.search_faq": "json.read"}
    for root in roots:
        assert root.name == "POST /api/chat" and root.parent is None
        assert root.status.status_code != StatusCode.ERROR
        tree = [s for s in spans if s.context.trace_id == root.context.trace_id]
        agent, = [s for s in tree if s.name == "agent.reply_stream"]
        assert agent.parent.span_id == root.context.span_id
        tool, = [s for s in tree if s.name in expected]
        assert tool.parent.span_id == agent.context.span_id
        assert any(s.parent and s.parent.span_id == tool.context.span_id and s.name == expected[tool.name]
                   for s in tree)
        record = trace_store.get(format(root.context.trace_id, "032x"))
        fire = {s.id: s for s in record.spans}
        for span in tree:
            node = fire[format(span.context.span_id, "016x")]
            assert node.parent == (format(span.parent.span_id, "016x") if span.parent else None)
            assert node.name == span.name and not node.open
            assert node.status == "ok"
            assert "secret-address" not in span.to_json()
            assert "demo-customer" not in span.to_json()
        assert record.status == "done"


@pytest.mark.parametrize("disconnect", [False, True])
async def test_failure_or_disconnect_closes_spans_without_exception_payload(exported, disconnect):
    from backend.config import get_settings
    from backend.service import ChatStreamer

    @telemetry.traced_tool
    async def failing_tool():
        with telemetry.operation("sqlite.transaction", "storage"):
            if disconnect:
                raise asyncio.CancelledError
            raise ValueError("private-token")

    class Agent:
        async def reply_stream(self, message):
            await failing_tool()
            yield

    stream = ChatStreamer(get_settings(), "private-session").run(Agent(), "private-message")
    if disconnect:
        with pytest.raises(asyncio.CancelledError):
            async for _ in stream:
                pass
    else:
        assert "event: error" in "".join([chunk async for chunk in stream])
    spans = exported.get_finished_spans()
    assert {s.name for s in spans} == {"chat", "agent.reply_stream", "tool.failing_tool", "sqlite.transaction"}
    assert all(s.end_time and s.status.status_code == StatusCode.ERROR for s in spans)
    assert all("private-" not in s.to_json() for s in spans)
    assert telemetry.current.get() is None


async def test_batch_export_failure_does_not_interrupt_chat(monkeypatch):
    import threading
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.export import SpanExportResult
    from backend.server import app

    attempted = threading.Event()
    def unavailable(self, spans):
        attempted.set()
        return SpanExportResult.FAILURE
    monkeypatch.setattr(OTLPSpanExporter, "export", unavailable)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://127.0.0.1:4318/v1/traces")
    provider = telemetry.create_provider()
    monkeypatch.setattr(telemetry, "provider", provider)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            result = await client.post("/api/chat", headers={"Authorization": "Bearer demo-customer-a"},
                                       json={"message": "运费怎么算？"})
        assert "event: done" in result.text and "event: error" not in result.text
        provider.force_flush()
        assert attempted.is_set()
        assert trace_store.latest_trace().status == "done"
    finally:
        provider.shutdown()


async def test_sse_transport_disconnect_finishes_request_and_agent(exported):
    from starlette.requests import ClientDisconnect
    from backend.server import app
    payload = json.dumps({"message": "运费怎么算？"}).encode()
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
             "method": "POST", "path": "/api/chat", "root_path": "", "query_string": b"",
             "scheme": "http", "http_version": "1.1", "server": ("test", 80),
             "headers": [(b"authorization", b"Bearer demo-customer-a"),
                         (b"content-type", b"application/json")]}
    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}
    async def disconnect(message):
        if b"event: tool_result" in message.get("body", b""):
            raise OSError("private-network-detail")

    with pytest.raises(ClientDisconnect):
        await app(scope, receive, disconnect)
    spans = {s.name: s for s in exported.get_finished_spans()}
    assert spans["agent.reply_stream"].status.status_code == StatusCode.ERROR
    root = spans["POST /api/chat"]
    assert root.status.status_code == StatusCode.ERROR
    assert spans["tool.search_faq"].end_time <= root.end_time
    assert telemetry.current.get() is None
    assert trace_store.get(format(root.context.trace_id, "032x")).status == "failed"


async def test_otlp_http_receiver_gets_the_same_fire_trace(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    from backend.server import app

    batches = []
    class Collector(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/traces"
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            batches.append(ExportTraceServiceRequest.FromString(raw))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Collector) as receiver:
        worker = Thread(target=receiver.serve_forever, daemon=True)
        worker.start()
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
                           f"http://127.0.0.1:{receiver.server_port}/v1/traces")
        provider = telemetry.create_provider()
        monkeypatch.setattr(telemetry, "provider", provider)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post("/api/chat", headers={"Authorization": "Bearer demo-customer-a"},
                                             json={"message": "运费怎么算？ private-note"})
            assert "event: done" in response.text
            assert provider.force_flush(timeout_millis=5000)
        finally:
            provider.shutdown()
            receiver.shutdown()
            worker.join()
    spans = {s.name: s for batch in batches for resource in batch.resource_spans
             for scope in resource.scope_spans for s in scope.spans}
    root = spans["POST /api/chat"]
    assert root.trace_id.hex() == trace_store.latest_trace().id
    names = ["POST /api/chat", "agent.reply_stream", "tool.search_faq", "json.read"]
    for parent, child in zip(names, names[1:]):
        assert spans[child].parent_span_id == spans[parent].span_id
    assert "private-note" not in str(batches)
