"""Strict localhost integration checks. No Azure exporter/connection string is used."""
import argparse
import concurrent.futures
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
OLD_FIELDS = {"service", "environment", "level", "event", "correlationId", "stage",
              "outcome", "message", "timestamp"}
EXTERNAL_TRACE = "1234567890abcdef1234567890abcdef"
EXTERNAL_PARENT = "1234567890abcdef"


def deny_external_connections():
    original = socket.socket.connect

    def connect(sock, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError("Local tests forbid non-loopback connections")
        return original(sock, address)

    socket.socket.connect = connect


def child(args):
    deny_external_connections()
    import app
    if args.flavor == "sdk":
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from contextlib import redirect_stdout
        import io
        if importlib.metadata.version("microsoft-opentelemetry") != "1.4.0":
            raise AssertionError("Strict validation requires the exact requirements.txt SDK version")
        exporter = InMemorySpanExporter()
        # The distro auto-enables console without another destination, even when False.
        with redirect_stdout(io.StringIO()):
            telemetry = app.Telemetry(local_processors=[SimpleSpanProcessor(exporter)])
        from urllib.error import URLError
        with telemetry.tracer.start_as_current_span("local exception redaction"):
            telemetry.technical_failure(URLError("http://127.0.0.1/?token=redacted-exception-marker"))
        app.main(telemetry)
        spans = []
        for span in exporter.get_finished_spans():
            spans.append({"traceId": f"{span.context.trace_id:032x}",
                          "spanId": f"{span.context.span_id:016x}",
                          "parentId": f"{span.parent.span_id:016x}" if span.parent else None,
                          "kind": span.kind.name, "name": span.name,
                          "status": span.status.status_code.name,
                          "attributes": dict(span.attributes),
                          "resource": dict(span.resource.attributes),
                          "events": [{"name": e.name, "attributes": dict(e.attributes)}
                                     for e in span.events]})
        Path(args.capture).write_text(json.dumps(spans, indent=2))
    else:
        app.main()
        Path(args.capture).write_text("[]")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(port, path="/health", body=None, cid=None, raw=None, traceparent=None):
    headers = {}
    if cid is not None:
        headers["X-Correlation-Id"] = cid
    if traceparent:
        headers["traceparent"] = traceparent
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = Request(f"http://127.0.0.1:{port}" + path, data=data, headers=headers)
    try:
        with urlopen(req, timeout=10) as response:
            return response.status, json.load(response)
    except HTTPError as exc:
        try:
            return exc.code, json.load(exc)
        finally:
            exc.close()


class Service:
    def __init__(self, folder, role, flavor, worker_port=None, worker_url=None):
        self.port = free_port()
        self.capture = folder / (role + "-" + str(self.port) + ".json")
        self.out = folder / (role + "-" + str(self.port) + ".stdout")
        self.err = folder / (role + "-" + str(self.port) + ".stderr")
        self.outputs = [self.out.open("w"), self.err.open("w")]
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONUNBUFFERED": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "SERVICE": role,
               "DEMO_ENVIRONMENT": "local-only", "HOST": "127.0.0.1", "PORT": str(self.port),
               "OTEL_TRACES_SAMPLER": "parentbased_always_on",
               "APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL": "true",
               "ENABLE_OTEL": "false" if flavor == "disabled" else "auto"}
        if os.environ.get("PYTHONPATH"):
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        if worker_url is not None:
            env["WORKER_URL"] = worker_url
        elif worker_port:
            env["WORKER_URL"] = f"http://127.0.0.1:{worker_port}"
        self.proc = subprocess.Popen([sys.executable, str(ROOT / "local_test.py"), "--child",
                                      "--flavor", flavor, "--capture", str(self.capture)],
                                     env=env, stdout=self.outputs[0], stderr=self.outputs[1], cwd=ROOT)
        for _ in range(100):
            if self.proc.poll() is not None:
                self.stop()
                raise AssertionError("Service failed startup: " + self.err.read_text()[-3000:])
            try:
                assert request(self.port)[0] == 200
                break
            except (OSError, AssertionError):
                time.sleep(0.05)
        else:
            self.stop()
            raise AssertionError("Local service did not become responsive")

    def stop(self, timeout=15):
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
                raise AssertionError("Graceful shutdown timed out")
        for handle in self.outputs:
            handle.close()
        if self.proc.returncode != 0:
            raise AssertionError("Service did not exit cleanly: " + self.err.read_text()[-3000:])

    def logs(self):
        rows = []
        for line in self.out.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and OLD_FIELDS <= row.keys():
                rows.append(row)
        return rows


class Integration(unittest.TestCase):
    flavor = "sdk"

    def test_configuration_guards(self):
        import builtins
        from unittest.mock import patch
        import app
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(app.Telemetry().trace)
        with patch.dict(os.environ, {"ENABLE_OTEL": "false",
                                     "APPLICATIONINSIGHTS_CONNECTION_STRING": "not-a-real-string"}, clear=True):
            self.assertIsNone(app.Telemetry().trace)
        with patch.dict(os.environ, {"ENABLE_OTEL": "true"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "requires"):
                app.Telemetry()
        with patch.dict(os.environ, {"ENABLE_OTEL": "invalid"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "must be"):
                app.Telemetry()
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "Remove OTLP"):
                app.Telemetry(local_processors=[])
        original_import = builtins.__import__

        def absent_sdk(name, *args, **kwargs):
            if name == "microsoft.opentelemetry":
                raise ImportError("SDK intentionally absent in negative test")
            return original_import(name, *args, **kwargs)

        with patch.dict(os.environ, {}, clear=True), patch("builtins.__import__", absent_sdk):
            with self.assertRaisesRegex(RuntimeError, "pinned SDK is unavailable"):
                app.Telemetry(local_processors=[])

    def test_dependency_metadata_redaction(self):
        import app
        for endpoint, expected_url, host, port in (
            ("http://user:password@127.0.0.1:8765/approved/validate?token=remove#fragment",
             "http://127.0.0.1:8765/approved/validate", "127.0.0.1", 8765),
            ("https://user:password@worker.invalid/approved/validate?token=remove#fragment",
             "https://worker.invalid/approved/validate", "worker.invalid", 443),
            ("http://user:password@[::1]:8765/approved/validate?token=remove#fragment",
             "http://[::1]:8765/approved/validate", "::1", 8765),
        ):
            attrs = app.dependency_attributes(endpoint, "local-metadata")
            self.assertEqual(attrs["url.full"], expected_url)
            self.assertEqual(attrs["http.url"], expected_url)
            self.assertEqual(attrs["url.scheme"], endpoint.split(":", 1)[0])
            self.assertEqual(attrs["http.scheme"], attrs["url.scheme"])
            self.assertEqual(attrs["url.path"], "/approved/validate")
            self.assertEqual((attrs["server.address"], attrs["server.port"]), (host, port))
            self.assertEqual((attrs["net.peer.name"], attrs["net.peer.port"]), (host, port))
            self.assertNotRegex(json.dumps(attrs), "password|token=|fragment|user@")
        folder = ROOT / ".local-test-results" / self.flavor
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "metadata-summary.json").write_text(json.dumps({
            "sanitized_dependency_metadata_unit_cases": 3,
            "dependency_metadata_covers_scheme_port_path_prefix": True,
            "sdk_exporter_target_data_mapping_verified": False}, indent=2))

    def test_invalid_http200_worker_contract(self):
        folder = ROOT / ".local-test-results" / self.flavor
        folder.mkdir(parents=True, exist_ok=True)
        received = []

        class FakeWorker(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                received.append(self.path)
                case = self.path.split("/")[2]
                result = {"correlationId": self.headers["X-Correlation-Id"], "valid": True}
                if case == "wrong-cid":
                    result["correlationId"] = "wrong-cid"
                if case == "valid-false":
                    result["valid"] = False
                data = b"{" if case == "bad-json" else json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeWorker)
        thread = threading.Thread(target=fake.serve_forever, daemon=True)
        thread.start()
        try:
            for case in ("bad-json", "wrong-cid", "valid-false"):
                cid = "local-contract-" + case
                base = f"http://127.0.0.1:{fake.server_port}/approved/{case}"
                api = Service(folder, "order-api", self.flavor, worker_url=base)
                try:
                    self.assertEqual(request(api.port, "/demo", {"mode": "success"}, cid),
                                     (502, {"correlationId": cid, "outcome": "unknown"}))
                finally:
                    api.stop()
                self.assertEqual(received[-1], f"/approved/{case}/validate")
                self.assertEqual([r["event"] for r in api.logs()], ["OrderReceived", "DependencyUnavailable"])
                self.assertEqual(api.logs()[-1]["outcome"], "unknown")
                if self.flavor == "sdk":
                    chain = [s for s in json.loads(api.capture.read_text())
                             if s["attributes"].get("business.correlation_id") == cid]
                    self.assertEqual(len(chain), 2)
                    client = next(s for s in chain if s["kind"] == "CLIENT")
                    server = next(s for s in chain if s["kind"] == "SERVER")
                    self.assertEqual(client["attributes"]["http.response.status_code"], 200)
                    self.assertEqual(server["attributes"]["http.response.status_code"], 502)
                    self.assertEqual(client["attributes"]["url.full"], base + "/validate")
                    self.assertEqual(client["attributes"]["http.url"], base + "/validate")
                    self.assertEqual(client["attributes"]["server.port"], fake.server_port)
                    for span in chain:
                        self.assertEqual(span["status"], "ERROR")
                        self.assertEqual(span["attributes"]["business.outcome"], "unknown")
                        self.assertTrue(any(e["name"] == "exception" for e in span["events"]))
        finally:
            fake.shutdown()
            fake.server_close()
            thread.join(timeout=2)
        (folder / "contract-summary.json").write_text(json.dumps({"invalid_worker_http200_cases": 3,
            "invalid_worker_api_http": 502, "invalid_worker_console_outcome": "unknown",
            "worker_path_prefix_and_nondefault_port_exercised": True}, indent=2))

    def test_bounded_shutdown_and_completed_spans(self):
        import app
        folder = ROOT / ".local-test-results" / self.flavor
        folder.mkdir(parents=True, exist_ok=True)
        worker = Service(folder, "validation-worker", self.flavor)
        sockets, halted, thread = [], threading.Event(), None
        cid = "local-shutdown-completed"
        try:
            self.assertEqual(request(worker.port, "/validate", {"forceFailure": False}, cid)[0], 200)
            idle = socket.create_connection(("127.0.0.1", worker.port), timeout=1)
            sockets.append(idle)
            idle.sendall(b"POST /validate HTTP/1.1\r\nHost: localhost\r\nX-Correlation-Id: local-partial-body\r\nContent-Length: 100\r\n\r\n{")
            drip = socket.create_connection(("127.0.0.1", worker.port), timeout=1)
            sockets.append(drip)
            drip.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\nX-Incomplete: ")

            def keep_incomplete_header_active():
                while not halted.wait(0.1):
                    try:
                        drip.sendall(b"a")
                    except OSError:
                        break

            thread = threading.Thread(target=keep_incomplete_header_active, daemon=True)
            thread.start()
            time.sleep(0.2)
            start = time.monotonic()
            worker.stop(timeout=13)
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 13)
            self.assertGreaterEqual(elapsed, app.SHUTDOWN_DRAIN_SECONDS - 0.5)
            self.assertIn(b"408", idle.recv(4096))
        finally:
            halted.set()
            for connection in sockets:
                connection.close()
            if thread:
                thread.join(timeout=2)
            worker.stop()
        self.assertEqual([r["event"] for r in worker.logs()], ["ValidationStarted", "ValidationPassed"])
        if self.flavor == "sdk":
            spans = json.loads(worker.capture.read_text())
            completed = [s for s in spans if s["attributes"].get("business.correlation_id") == cid]
            self.assertEqual(len(completed), 1)
            self.assertEqual(completed[0]["attributes"]["http.response.status_code"], 200)
            for row in worker.logs():
                self.assertEqual((row["traceId"], row["spanId"]),
                                 (completed[0]["traceId"], completed[0]["spanId"]))
            partial = [s for s in spans if s["attributes"].get("business.correlation_id") == "local-partial-body"]
            self.assertEqual(len(partial), 1)
            self.assertEqual(partial[0]["attributes"]["http.response.status_code"], 408)
        (folder / "shutdown-summary.json").write_text(json.dumps({
            "idle_body_timeout_http": 408, "active_drip_header_cancelled_at_drain_deadline": True,
            "sigterm_exit_seconds": round(elapsed, 3), "sigterm_target_seconds": 13,
            "completed_business_events_preserved": True,
            "completed_spans_preserved": True if self.flavor == "sdk" else None}, indent=2))

    def test_two_real_services(self):
        folder = ROOT / ".local-test-results" / self.flavor
        folder.mkdir(parents=True, exist_ok=True)
        worker = Service(folder, "validation-worker", self.flavor)
        api = missing = None
        try:
            api = Service(folder, "order-api", self.flavor, worker.port)
            missing = Service(folder, "order-api", self.flavor, free_port())
            self.assertEqual(worker.logs(), [])
            self.assertEqual(api.logs(), [])
            outcomes = {}
            for mode, expected in (("success", 200), ("failure", 422)):
                cid = "local-" + mode
                code, body = request(api.port, "/demo", {"mode": mode}, cid)
                self.assertEqual(code, expected)
                self.assertEqual(body, {"correlationId": cid,
                                       "outcome": "succeeded" if mode == "success" else "failed"})
                outcomes[cid] = mode
            code, body = request(missing.port, "/demo", {"mode": "success"}, "local-unavailable")
            self.assertEqual((code, body), (502, {"correlationId": "local-unavailable", "outcome": "unknown"}))
            self.assertEqual(request(api.port, "/demo", raw=b"{")[0], 400)
            self.assertEqual(request(api.port, "/demo", {"mode": "invalid"})[0], 400)
            self.assertEqual(request(api.port, "/demo", [], "local-not-object")[0], 400)
            self.assertEqual(request(api.port, "/demo", {"mode": "success"}, "invalid cid?marker")[0], 400)
            self.assertEqual(request(api.port, "/other?token=never-export-this")[0], 404)
            self.assertEqual(request(api.port, "/health")[0], 200)
            self.assertEqual(request(worker.port, "/health")[0], 200)
            code, generated = request(api.port, "/demo", {"mode": "success"})
            self.assertEqual(code, 200)
            self.assertRegex(generated["correlationId"], r"^[0-9a-f]{32}$")
            outcomes[generated["correlationId"]] = "success"
            self.assertEqual(request(api.port, "/demo", {"mode": "success"}, "local-parent",
                                     traceparent=f"00-{EXTERNAL_TRACE}-{EXTERNAL_PARENT}-01")[0], 200)
            outcomes["local-parent"] = "success"
            self.assertEqual(request(api.port, "/demo", {"mode": "success"}, "local-invalid-parent",
                                     traceparent="invalid")[0], 200)
            outcomes["local-invalid-parent"] = "success"

            def concurrent_call(i):
                mode = "success" if i % 2 == 0 else "failure"
                cid = "local-concurrent-" + str(i)
                self.assertEqual(request(api.port, "/demo", {"mode": mode}, cid)[0],
                                 200 if mode == "success" else 422)
                return cid, mode

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                outcomes.update(pool.map(concurrent_call, range(6)))
        finally:
            for service in (missing, api, worker):
                if service:
                    service.stop()
        logs = api.logs() + worker.logs() + missing.logs()
        self.assertEqual(len(logs), len(outcomes) * 4 + 2)
        expected_events = {"success": {"OrderReceived", "OrderCompleted", "ValidationStarted", "ValidationPassed"},
                           "failure": {"OrderReceived", "OrderRejected", "ValidationStarted", "ValidationFailed"}}
        for cid, mode in outcomes.items():
            rows = [row for row in logs if row["correlationId"] == cid]
            self.assertEqual(len(rows), 4)
            self.assertEqual({row["event"] for row in rows}, expected_events[mode])
            terminals = [row for row in rows if row["stage"] == "terminal"]
            self.assertEqual(len(terminals), 1)
            self.assertEqual(terminals[0]["event"], "OrderCompleted" if mode == "success" else "ValidationFailed")
            for row in rows:
                self.assertEqual(row["environment"], "local-only")
                self.assertIn(row["service"], ("order-api", "validation-worker"))
                self.assertEqual((row["level"], row["stage"], row["outcome"]), {
                    "OrderReceived": ("Information", "api", "pending"),
                    "OrderCompleted": ("Information", "terminal", "succeeded"),
                    "OrderRejected": ("Warning", "api", "failed"),
                    "ValidationStarted": ("Information", "validation", "pending"),
                    "ValidationPassed": ("Information", "validation", "validated"),
                    "ValidationFailed": ("Error", "terminal", "failed"),
                }[row["event"]])
                self.assertEqual(row["message"], {
                    "OrderReceived": "Synthetic order received", "OrderCompleted": "Synthetic order completed",
                    "OrderRejected": "Synthetic order rejected after validation",
                    "ValidationStarted": "Synthetic validation started",
                    "ValidationPassed": "Synthetic validation result", "ValidationFailed": "Synthetic validation result",
                }[row["event"]])
                datetime_pattern = r"^\d{4}-\d{2}-\d{2}T.*\+00:00$"
                self.assertRegex(row["timestamp"], datetime_pattern)
        unavailable = [row for row in logs if row["correlationId"] == "local-unavailable"]
        self.assertEqual([row["event"] for row in unavailable], ["OrderReceived", "DependencyUnavailable"])
        self.assertEqual((unavailable[-1]["stage"], unavailable[-1]["outcome"]), ("api", "unknown"))
        self.assertFalse(any(row["event"].lower().startswith("health") for row in logs))
        summary = {"business_transactions": len(outcomes), "business_logs": len(logs),
                   "health_business_logs": 0, "success_http": 200, "expected_failure_http": 422,
                   "unavailable_dependency_http": 502, "concurrent_transactions": 6,
                   "graceful_sigterm_verified": True}
        if self.flavor != "sdk":
            for row in logs:
                self.assertEqual(set(row), OLD_FIELDS)
            (folder / "validated-summary.json").write_text(json.dumps(summary, indent=2))
            return
        spans = sum((json.loads(service.capture.read_text()) for service in (api, worker, missing)), [])
        traceids = set()
        for cid, mode in outcomes.items():
            chain = [s for s in spans if s["attributes"].get("business.correlation_id") == cid]
            self.assertEqual(len(chain), 3, "Exactly API SERVER, CLIENT, worker SERVER; no duplicate urllib span")
            api_server = next(s for s in chain if s["kind"] == "SERVER" and s["resource"]["service.name"] == "order-api")
            worker_server = next(s for s in chain if s["kind"] == "SERVER" and s["resource"]["service.name"] == "validation-worker")
            client = next(s for s in chain if s["kind"] == "CLIENT")
            self.assertEqual(client["parentId"], api_server["spanId"])
            self.assertEqual(worker_server["parentId"], client["spanId"])
            self.assertEqual(client["attributes"]["url.full"], f"http://127.0.0.1:{worker.port}/validate")
            self.assertEqual(client["attributes"]["http.url"], client["attributes"]["url.full"])
            self.assertEqual(client["attributes"]["server.port"], worker.port)
            self.assertEqual(len({s["spanId"] for s in chain}), 3)
            self.assertEqual({s["traceId"] for s in chain}, {api_server["traceId"]})
            self.assertNotIn(api_server["traceId"], traceids)
            traceids.add(api_server["traceId"])
            if cid == "local-parent":
                self.assertEqual(api_server["traceId"], EXTERNAL_TRACE)
                self.assertEqual(api_server["parentId"], EXTERNAL_PARENT)
            else:
                self.assertIsNone(api_server["parentId"])
            for span in chain:
                self.assertRegex(span["traceId"], r"^[0-9a-f]{32}$")
                self.assertRegex(span["spanId"], r"^[0-9a-f]{16}$")
                self.assertEqual(span["attributes"]["http.response.status_code"], 200 if mode == "success" else 422)
                expected_outcome = "failed" if mode == "failure" else ("succeeded" if span is api_server else "validated")
                self.assertEqual(span["attributes"]["business.outcome"], expected_outcome)
                self.assertEqual(span["status"], "ERROR" if mode == "failure" and span is client else "UNSET")
            for row in [r for r in logs if r["correlationId"] == cid]:
                server = api_server if row["service"] == "order-api" else worker_server
                self.assertEqual((row["traceId"], row["spanId"]), (server["traceId"], server["spanId"]))
        faults = [s for s in spans if s["attributes"].get("business.correlation_id") == "local-unavailable"]
        self.assertEqual(len(faults), 2)
        for span in faults:
            self.assertEqual(span["status"], "ERROR")
            self.assertTrue(any(e["name"] == "exception" for e in span["events"]))
        server_fault = next(s for s in faults if s["kind"] == "SERVER")
        self.assertEqual(server_fault["attributes"]["http.response.status_code"], 502)
        self.assertNotIn("http.response.status_code", next(s for s in faults if s["kind"] == "CLIENT")["attributes"])
        health = [s for s in spans if s["name"] == "GET /health"]
        self.assertTrue({s["resource"]["service.name"] for s in health} >= {"order-api", "validation-worker"})
        for span in health:
            self.assertEqual(span["attributes"]["http.response.status_code"], 200)
            self.assertNotIn("business.correlation_id", span["attributes"])
        serialized = json.dumps(spans) + json.dumps(logs)
        for forbidden in ("never-export-this", "invalid cid?marker", "token=", "forceFailure", "small JSON",
                          "redacted-exception-marker"):
            self.assertNotIn(forbidden, serialized)
        (folder / "validated-summary.json").write_text(json.dumps({**summary,
            "exported_spans": len(spans), "health_spans": len(health)}, indent=2))


def run(args):
    verification_path = ROOT / "verification.json"
    report = {"scope": "local-only; no Azure deployment, traffic, ingestion, or SRE connection",
              "checked_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "sdk_requirement": "microsoft-opentelemetry==1.4.0",
              "sdk_suite_requested": not args.baseline_only,
              "cloud_ingestion_tested": False, "deployment_ready": False,
              "sdk_exporter_target_data_mapping_verified": False}
    flavors = ("auto", "disabled") if args.baseline_only else ("auto", "disabled", "sdk")
    results = {}
    for flavor in flavors:
        Integration.flavor = flavor
        result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Integration))
        results[flavor] = {"tests": result.testsRun, "passed": result.wasSuccessful(),
                           "errors": len(result.errors), "failures": len(result.failures)}
        if result.wasSuccessful():
            folder = ROOT / ".local-test-results" / flavor
            for summary_path in sorted(folder.glob("*summary.json")):
                results[flavor].update(json.loads(summary_path.read_text()))
    report["local_test_results"] = results
    try:
        report["sdk_installed_version"] = importlib.metadata.version("microsoft-opentelemetry")
    except importlib.metadata.PackageNotFoundError:
        report["sdk_installed_version"] = None
    report["sdk_local_chain_verified"] = results.get("sdk", {}).get("passed", False)
    report["sdk_pin_actually_installed_and_tested"] = (report["sdk_local_chain_verified"] and
                                                        report["sdk_installed_version"] == "1.4.0")
    if args.baseline_only:
        report["sdk_validation_status"] = "not run: --baseline-only selects auto-unconfigured and disabled suites only"
    elif not report["sdk_pin_actually_installed_and_tested"]:
        report["sdk_validation_status"] = "not verified; inspect actual SDK suite results and installed version"
    else:
        report["sdk_validation_status"] = "exact pinned SDK and in-memory span chain passed locally"
    report["source_files_sha256"] = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                                      for name in ("app.py", "local_test.py", "Dockerfile", "requirements.txt")}
    report["selected_suites_passed"] = all(r["passed"] for r in results.values())
    verification_path.write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["selected_suites_passed"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child", action="store_true")
    parser.add_argument("--flavor", choices=("sdk", "auto", "disabled"))
    parser.add_argument("--capture")
    parser.add_argument("--baseline-only", action="store_true")
    args = parser.parse_args()
    if args.child:
        child(args)
    else:
        deny_external_connections()
        sys.exit(run(args))
