import importlib.metadata
import json
import os
import re
import signal
import socket
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

SERVICE = os.environ.get("SERVICE", "order-api")
ENVIRONMENT = os.environ.get("DEMO_ENVIRONMENT", "demo-dev-a")
WORKER_URL = os.environ.get("WORKER_URL", "").rstrip("/")
CID_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,80}")
LOGGER_NAME = "gore.demo.telemetry"
TELEMETRY = None
EMIT_LOCK = threading.Lock()
REQUEST_TIMEOUT_SECONDS = 3
SHUTDOWN_DRAIN_SECONDS = 10


def dependency_attributes(endpoint, cid):
    parsed = urlsplit(endpoint)
    host = parsed.hostname or "unconfigured"
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    authority = "[" + host + "]" if ":" in host else host
    if parsed.port is not None:
        authority += ":" + str(parsed.port)
    path = parsed.path or "/validate"
    safe_url = parsed.scheme + "://" + authority + path
    return {"http.request.method": "POST", "http.method": "POST",
            "url.scheme": parsed.scheme, "http.scheme": parsed.scheme,
            "server.address": host, "server.port": port,
            "net.peer.name": host, "net.peer.port": port, "http.host": authority,
            "url.path": path, "url.full": safe_url, "http.url": safe_url, "business.correlation_id": cid}


class Telemetry:
    def __init__(self, local_processors=None):
        self.trace = self.tracer = self.propagator = self.provider = None
        flag = os.environ.get("ENABLE_OTEL", "auto").lower()
        if flag not in ("auto", "true", "false"):
            raise RuntimeError("ENABLE_OTEL must be auto, true, or false")
        connection_configured = bool(os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING"))
        if local_processors is None and (flag == "false" or (flag == "auto" and not connection_configured)):
            return
        if local_processors is None and not connection_configured:
            raise RuntimeError("ENABLE_OTEL=true requires an Application Insights connection string")
        # This demo owns its providers: do not combine SDK and managed OTLP pipelines.
        if any(k.startswith("OTEL_EXPORTER_OTLP") for k in os.environ):
            raise RuntimeError("Remove OTLP exporter settings before enabling this SDK pipeline")
        try:
            from microsoft.opentelemetry import use_microsoft_opentelemetry
            from opentelemetry import trace
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.trace import SpanKind, Status, StatusCode
            from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        except ImportError as exc:
            raise RuntimeError("Telemetry was enabled but its pinned SDK is unavailable") from exc
        if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            raise RuntimeError("A trace provider already exists; do not combine instrumentation pipelines")
        self.trace, self.SpanKind = trace, SpanKind
        self.Status, self.StatusCode = Status, StatusCode
        self.propagator = TraceContextTextMapPropagator()
        options = {ep.name: {"enabled": False} for ep in
                   importlib.metadata.entry_points(group="opentelemetry_instrumentor")}
        options.update({name: {"enabled": False} for name in ("urllib", "urllib3", "requests")})
        use_microsoft_opentelemetry(
            enable_azure_monitor=local_processors is None, logger_name=LOGGER_NAME,
            resource=Resource({"service.name": SERVICE,
                               "deployment.environment.name": ENVIRONMENT}),
            instrumentation_options=options, disable_metrics=True, disable_logging=True,
            enable_console=False, azure_monitor_enable_live_metrics=False,
            azure_monitor_enable_performance_counters=False,
            azure_monitor_exporter_disable_offline_storage=True,
            span_processors=local_processors or [],
        )
        self.provider = trace.get_tracer_provider()
        self.tracer = trace.get_tracer("gore.demo", "2.0.0")

    def current(self):
        return self.trace.get_current_span() if self.trace else None

    def correlation(self, cid):
        if self.trace:
            self.current().set_attribute("business.correlation_id", cid)

    def ids(self):
        if self.trace:
            context = self.current().get_span_context()
            if context.is_valid:
                return {"traceId": format(context.trace_id, "032x"),
                        "spanId": format(context.span_id, "016x")}
        return {}

    @contextmanager
    def server(self, method, raw_path, headers):
        if not self.trace:
            yield
            return
        path = raw_path.split("?", 1)[0].split("#", 1)[0]
        safe_path = path if path in ("/health", "/demo", "/validate") else "/other"
        context = self.propagator.extract({k.lower(): v for k, v in headers.items()})
        with self.tracer.start_as_current_span(
            method + " " + safe_path, context=context, kind=self.SpanKind.SERVER,
            attributes={"http.request.method": method, "http.method": method,
                        "url.path": safe_path}, record_exception=False,
            set_status_on_exception=False,
        ):
            try:
                yield
            except Exception as exc:
                self.technical_failure(exc)
                raise

    @contextmanager
    def client(self, cid):
        if not self.trace:
            yield
            return
        with self.tracer.start_as_current_span(
            "POST /validate", kind=self.SpanKind.CLIENT,
            attributes=dependency_attributes(WORKER_URL + "/validate", cid),
            record_exception=False, set_status_on_exception=False,
        ):
            yield

    def inject(self, headers):
        if self.trace:
            self.propagator.inject(headers)

    def response(self, status, outcome=None, client=False):
        if not self.trace:
            return
        span = self.current()
        span.set_attribute("http.response.status_code", status)
        span.set_attribute("http.status_code", status)
        if outcome:
            span.set_attribute("business.outcome", outcome)
        if status >= 500 or (client and status >= 400):
            span.set_status(self.Status(self.StatusCode.ERROR))

    def technical_failure(self, exc):
        if not self.trace:
            return
        # Never export the original exception text/traceback (URLs may contain secrets).
        span = self.current()
        span.set_attribute("business.outcome", "unknown")
        span.set_attribute("error.type", type(exc).__name__)
        span.record_exception(RuntimeError("Synthetic worker call failed; details redacted"))
        span.set_status(self.Status(self.StatusCode.ERROR))

    def close(self):
        if self.provider:
            try:
                self.provider.force_flush(timeout_millis=5000)
            finally:
                self.provider.shutdown()


def emit(level, event, cid, stage, outcome, message):
    record = dict(service=SERVICE, environment=ENVIRONMENT, level=level,
                  event=event, correlationId=cid, stage=stage,
                  outcome=outcome, message=message,
                  timestamp=datetime.now(timezone.utc).isoformat())
    record.update(TELEMETRY.ids())
    with EMIT_LOCK:
        print(json.dumps(record, separators=(",", ":")), flush=True)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, *args):
        self.active, self.condition = set(), threading.Condition()
        super().__init__(*args)

    def get_request(self):
        request, address = super().get_request()
        with self.condition:
            self.active.add(request)
        return request, address

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            with self.condition:
                self.active.discard(request)
                self.condition.notify_all()

    def drain(self):
        with self.condition:
            self.condition.wait_for(lambda: not self.active, timeout=SHUTDOWN_DRAIN_SECONDS)
            remaining = tuple(self.active)
        for connection in remaining:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        with self.condition:
            self.condition.wait_for(lambda: not self.active, timeout=1)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(REQUEST_TIMEOUT_SECONDS)
        super().setup()

    def log_message(self, *args):
        pass

    def reply(self, status, body):
        outcome = body.get("outcome")
        if "valid" in body:
            outcome = "validated" if body["valid"] else "failed"
        TELEMETRY.response(status, outcome)
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        with TELEMETRY.server("GET", self.path, self.headers):
            if self.path == "/health":
                self.reply(200, {"status": "ready", "service": SERVICE})
            else:
                self.reply(404, {"error": "not found"})

    def do_POST(self):
        with TELEMETRY.server("POST", self.path, self.headers):
            self.post()

    def post(self):
        cid = self.headers.get("X-Correlation-Id") or uuid.uuid4().hex
        if not CID_PATTERN.fullmatch(cid):
            self.reply(400, {"error": "invalid correlation ID"})
            return
        TELEMETRY.correlation(cid)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024:
                raise ValueError("body size")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("object required")
        except (ValueError, json.JSONDecodeError):
            self.reply(400, {"error": "small JSON object required"})
            return
        except (TimeoutError, OSError):
            self.close_connection = True
            self.reply(408, {"error": "request timed out"})
            return
        if SERVICE == "validation-worker" and self.path == "/validate":
            emit("Information", "ValidationStarted", cid,
                 "validation", "pending", "Synthetic validation started")
            failed = body.get("forceFailure") is True
            event = "ValidationFailed" if failed else "ValidationPassed"
            stage = "terminal" if failed else "validation"
            outcome = "failed" if failed else "validated"
            emit("Error" if failed else "Information", event, cid,
                 stage, outcome, "Synthetic validation result")
            self.reply(422 if failed else 200,
                       {"correlationId": cid, "valid": not failed})
            return
        if SERVICE != "order-api" or self.path != "/demo":
            self.reply(404, {"error": "not found"})
            return
        mode = body.get("mode")
        if mode not in ("success", "failure"):
            self.reply(400, {"error": "mode must be success or failure"})
            return
        emit("Information", "OrderReceived", cid,
             "api", "pending", "Synthetic order received")
        # urllib auto-instrumentation is disabled: exactly one manual CLIENT span.
        with TELEMETRY.client(cid):
            headers = {"Content-Type": "application/json", "X-Correlation-Id": cid}
            TELEMETRY.inject(headers)
            request = Request(WORKER_URL + "/validate",
                              data=json.dumps({"forceFailure": mode == "failure"}).encode(),
                              headers=headers, method="POST")
            try:
                with urlopen(request, timeout=8) as response:
                    TELEMETRY.response(response.status, client=True)
                    result = json.load(response)
                    if (not isinstance(result, dict) or result.get("correlationId") != cid
                            or result.get("valid") is not True):
                        raise ValueError("unexpected worker response")
                    TELEMETRY.response(response.status, "validated", client=True)
                status, outcome = 200, "succeeded"
            except HTTPError as exc:
                TELEMETRY.response(exc.code, "failed" if exc.code == 422 else "unknown",
                                   client=True)
                status, outcome = (422, "failed") if exc.code == 422 else (502, "unknown")
                if exc.code != 422:
                    TELEMETRY.technical_failure(exc)
                exc.close()
            except (URLError, TimeoutError, ValueError, OSError) as exc:
                TELEMETRY.technical_failure(exc)
                status, outcome = 502, "unknown"
        if status == 200:
            emit("Information", "OrderCompleted", cid,
                 "terminal", "succeeded", "Synthetic order completed")
        elif status == 422:
            emit("Warning", "OrderRejected", cid,
                 "api", "failed", "Synthetic order rejected after validation")
        else:
            # Also mark the incoming API request; no fabricated dependency HTTP status.
            TELEMETRY.technical_failure(RuntimeError("worker dependency unavailable"))
            emit("Error", "DependencyUnavailable", cid,
                 "api", "unknown", "Synthetic worker call failed")
        self.reply(status, {"correlationId": cid, "outcome": outcome})


def main(telemetry=None):
    global TELEMETRY
    if SERVICE not in ("order-api", "validation-worker"):
        raise SystemExit("SERVICE must be order-api or validation-worker")
    if SERVICE == "order-api" and not WORKER_URL:
        raise SystemExit("WORKER_URL is required for order-api")
    TELEMETRY = telemetry if telemetry is not None else Telemetry()
    server = Server((os.environ.get("HOST", "0.0.0.0"), int(os.environ.get("PORT", "8080"))), Handler)
    stopping = threading.Event()

    def stop(*_):
        if not stopping.is_set():
            stopping.set()
            # shutdown() must not run on the serve_forever thread (it would deadlock).
            threading.Thread(target=server.shutdown, name="shutdown").start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close()
        server.drain()
        TELEMETRY.close()


if __name__ == "__main__":
    main()
