# Distributed Observability and Service-Level Assurance

This additive extension instruments `enterprise-martech-ai-control-plane` with **OpenTelemetry distributed tracing, operational metrics, W3C trace-context propagation across asynchronous outbox and HTTP boundaries, strict sensitive-data exclusion, and configurable SLI/SLO error-budget evaluation**.

All existing governance controls, PostgreSQL migrations (`1`–`3`), MCP security boundaries, AWS recovery evidence, and regression tests remain preserved unchanged.

## Trace Correlation Architecture

A single W3C `trace_id` correlates every stage of a governed action across process and database boundaries:

```text
API Request (controlplane.api POST)
 └─ cp.proposal.evaluate  ──► persists traceparent in cp.job_trace_context (migration 4)
 └─ cp.proposal.approve   ──► joins same trace_id
     └─ [Asynchronous PostgreSQL Outbox Boundary]
         └─ cp.worker.execute (restores traceparent from cp.job_trace_context)
             ├─ cp.worker.claim      (records queue wait ms & attempt)
             ├─ cp.worker.prepare    (revalidates current policy & consent)
             ├─ cp.worker.dispatch   (injects W3C traceparent into outbound HTTP headers)
             │   └─ remote.receiver.mutate (independent HTTP service extracts traceparent)
             ├─ cp.worker.reconcile  (on lost-ack/timeout retry: GET /effects/{id})
             │   └─ remote.receiver.get_effect (same trace_id, returns receipt)
             └─ cp.worker.finish     (records status, reason, receipt_id & recovery_latency_ms)
```

## Operational Metrics, SLIs, SLOs and Error Budgets

`src/controlplane/slo.py` evaluates measured spans and queue snapshots against configurable `SloConfig` targets (default: `99.0%` availability, `p95` dispatch latency `<= 500 ms`, `p95` recovery latency `<= 5,000 ms`, backlog `<= 50`, eligible age `<= 10 s`):

- **Per-destination availability & error-budget burn:** Separates transient destination faults (`500`, `429`, transport timeouts) from deterministic policy/contract rejections (`422`), demonstrating that a degraded destination exhausts its own error budget while healthy destinations remain within SLO.
- **Recovery latency:** Measures elapsed milliseconds from `first_uncertain_at` (when durable intent is committed before an uncertain/timed-out network call) to `recovered_at` (when independent receipt reconciliation confirms the committed remote effect).
- **Queue depth & wait telemetry:** Tracks `Backlog`, `Uncertain`, `Dead`, `EligibleAgeSeconds`, and per-claim queue wait latency (`p50`/`p95`/`max`).

## Strict Sensitive-Data Exclusion

`src/controlplane/observability.py` enforces **fail-closed attribute allowlisting** (`ALLOWED_ATTRIBUTE_KEYS`) plus regex/key-denylist scanning across every span attribute, span event, and metric label. Customer emails, phone numbers, `Bearer` tokens, PostgreSQL DSNs, AWS keys, PEM material, and raw mutation payloads are dropped before export and audited by `audit_spans_for_sensitive_data()`.

## Local Reproducible Verification and Collector Environment

### Offline Trace, Failure-Injection and SLO Verification (No Docker or Cloud Spend)

```bash
python -m pytest tests/test_observability.py -q
python scripts/verify_observability.py --output work/observability-demo
```

This writes sanitized `work/observability-demo/traces.jsonl` and `work/observability-demo/slo-report.json` exercising 17 correlated traces across healthy, `500`-retried, `429`-rate-limited, `422`-rejected, and lost-acknowledgment reconciled flows.

### Local OpenTelemetry Collector, Jaeger and Prometheus (Loopback Only)

```bash
docker compose -f compose.yaml -f compose.observability.yaml --profile serve up --build
```

- Jaeger trace UI: `http://127.0.0.1:16686`
- Prometheus metrics UI: `http://127.0.0.1:9090`
- OTLP HTTP receiver: `http://127.0.0.1:4318`

These services bind strictly to loopback (`127.0.0.1`) for local inspection and incur zero cloud expenditure.
