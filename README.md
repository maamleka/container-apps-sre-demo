# container-apps-sre-demo

Python source for the private Azure Container Apps SRE demo. The same `app.py` runs as `order-api` or `validation-worker`, with structured JSON logs, correlation IDs, and optional Microsoft OpenTelemetry tracing.

## Files

- `app.py`: preserved application source, not a replacement sample.
- `Dockerfile`: Python 3.12 container runtime using a non-root user.
- `requirements.txt`: pinned `microsoft-opentelemetry==1.4.0` dependency.
- `local_test.py`: loopback-only integration and in-memory tracing checks.
- `.gitignore`: excludes local results, environment files, and caches.

## Local validation

From the repository root (Python 3.12 recommended):

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python local_test.py
```

Without installing the tracing SDK, run only the unconfigured/disabled telemetry suites:

```sh
python local_test.py --baseline-only
```

Tests use loopback traffic and never an Azure exporter. Results are written to ignored `.local-test-results/` and `verification.json`; those files are not repository evidence or historical deployment proof.

## Run locally

In separate terminals, start the worker and API with telemetry disabled:

```sh
SERVICE=validation-worker HOST=127.0.0.1 PORT=8081 ENABLE_OTEL=false python app.py
```

```sh
SERVICE=order-api HOST=127.0.0.1 PORT=8080 WORKER_URL=http://127.0.0.1:8081 ENABLE_OTEL=false python app.py
```

`GET /health` reports readiness. Send `POST /demo` to the API with JSON `{"mode":"success"}` or `{"mode":"failure"}`; optionally set `X-Correlation-Id`. Synthetic failures return HTTP 422; dependency failures return HTTP 502.

## Scope and provenance

This commit imports previously prepared source into GitHub; it is not the historical image-build commit and does not deploy or change the running Azure environment. The preserved `app.py` SHA-256 is `7341e62bf460db09bad660dd0c4f88e727df99183f515621eff591d8909ed6b8`.

No deployment automation, hosted CI workflow, pull request, or SRE Code Access connection is configured by this source-only publication. Do not commit credentials or connection strings.
