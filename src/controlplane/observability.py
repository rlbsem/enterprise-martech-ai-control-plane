"""OpenTelemetry distributed tracing, metrics, W3C propagation, and strict PII exclusion.

All exported span attributes and metric dimensions are allowlisted and scanned fail-closed
so credentials, DSNs, customer emails, phone numbers, and raw payloads never enter telemetry.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, Status, StatusCode

# Explicit allowlist of safe operational telemetry attributes (no customer PII or credentials).
ALLOWED_ATTRIBUTE_KEYS: frozenset[str] = frozenset({
    "cp.service",
    "cp.environment",
    "cp.actor_role",
    "cp.proposal_id",
    "cp.intent_id",
    "cp.attempt",
    "cp.destination",
    "cp.action",
    "cp.decision",
    "cp.status",
    "cp.reason",
    "cp.receipt_id",
    "cp.uncertain",
    "cp.recovered",
    "cp.fault_mode",
    "cp.http.method",
    "cp.http.route",
    "cp.http.status_code",
    "cp.queue.backlog",
    "cp.queue.uncertain",
    "cp.queue.dead",
    "cp.queue.eligible_age_s",
    "cp.queue.wait_ms",
    "cp.dispatch_latency_ms",
    "cp.recovery_latency_ms",
    "cp.e2e_latency_ms",
    "cp.mcp.tool",
    "cp.mcp.mode",
    "cp.correlation.origin_trace_id",
})

FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "email",
    "phone",
    "token",
    "secret",
    "password",
    "authorization",
    "cookie",
    "dsn",
    "payload",
    "body",
    "credential",
    "api_key",
    "private_key",
    "customer_state",
    "mutation",
)

SENSITIVE_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE),
    re.compile(r"postgres(?:ql)?://\S+", re.IGNORECASE),
    re.compile(r"(?:AKIA|ASIA)[A-Z0-9]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {
    "configured": False,
    "tracer_provider": None,
    "meter_provider": None,
    "memory_exporter": None,
    "metric_reader": None,
    "instruments": {},
}


def contains_sensitive_value(value: Any) -> bool:
    """Return True if a value appears to contain PII, tokens, DSNs, or key material."""
    if value is None:
        return False
    text = str(value)
    return any(pattern.search(text) for pattern in SENSITIVE_VALUE_PATTERNS)


def is_allowed_attribute(key: str, value: Any) -> bool:
    """Fail-closed check: attribute key must be explicitly allowlisted and value non-sensitive."""
    low = key.lower()
    if any(bad in low for bad in FORBIDDEN_KEY_SUBSTRINGS):
        return False
    if key not in ALLOWED_ATTRIBUTE_KEYS:
        return False
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return False
    if contains_sensitive_value(value):
        return False
    return True


def sanitize_attributes(attrs: dict[str, Any] | None) -> dict[str, str | int | float | bool]:
    """Filter attributes strictly through the operational allowlist and sensitive-value scanner."""
    if not attrs:
        return {}
    clean: dict[str, str | int | float | bool] = {}
    for key, value in attrs.items():
        if not is_allowed_attribute(key, value):
            continue
        if isinstance(value, bool):
            clean[key] = value
        elif isinstance(value, (int, float)):
            clean[key] = value
        else:
            clean[key] = str(value)[:200]
    return clean


def span_to_record(span: ReadableSpan) -> dict[str, Any]:
    """Serialize a ReadableSpan to a sanitized JSON-safe dictionary."""
    ctx = span.get_span_context()
    parent_id = f"{span.parent.span_id:016x}" if span.parent else None
    start_ns = span.start_time or 0
    end_ns = span.end_time or start_ns
    duration_ms = round(max(0, end_ns - start_ns) / 1_000_000.0, 3)
    raw_attrs = dict(span.attributes or {})
    clean_attrs = sanitize_attributes(raw_attrs)
    events = [
        {
            "name": ev.name,
            "timestamp_ns": ev.timestamp,
            "attributes": sanitize_attributes(dict(ev.attributes or {})),
        }
        for ev in (span.events or ())
    ]
    return {
        "name": span.name,
        "trace_id": f"{ctx.trace_id:032x}",
        "span_id": f"{ctx.span_id:016x}",
        "parent_span_id": parent_id,
        "kind": span.kind.name,
        "status": span.status.status_code.name,
        "start_time_ns": start_ns,
        "end_time_ns": end_ns,
        "duration_ms": duration_ms,
        "service": str((span.resource.attributes or {}).get("service.name", "controlplane")),
        "attributes": clean_attrs,
        "events": events,
    }


class JsonlSpanExporter(SpanExporter):
    """Append sanitized span records to a local JSONL file for offline trace inspection."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def export(self, spans) -> SpanExportResult:
        lines = [json.dumps(span_to_record(s), sort_keys=True) + "\n" for s in spans]
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.writelines(lines)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None


def _build_instruments(meter) -> dict[str, Any]:
    return {
        "proposals": meter.create_counter("cp.proposals.total", unit="1"),
        "dispatches": meter.create_counter("cp.dispatches.total", unit="1"),
        "recoveries": meter.create_counter("cp.recoveries.total", unit="1"),
        "dest_errors": meter.create_counter("cp.destination.errors.total", unit="1"),
        "dispatch_latency": meter.create_histogram("cp.dispatch.latency_ms", unit="ms"),
        "recovery_latency": meter.create_histogram("cp.recovery.latency_ms", unit="ms"),
        "queue_wait": meter.create_histogram("cp.queue.wait_ms", unit="ms"),
    }


def configure_telemetry(
    service_name: str = "controlplane",
    *,
    environment: str | None = None,
    in_memory: bool = False,
    jsonl_path: str | Path | None = None,
    otlp_endpoint: str | None = None,
) -> dict[str, Any]:
    """Configure OpenTelemetry TracerProvider and MeterProvider deterministically.

    Returns handles (including `memory_exporter` when `in_memory=True`) for verification.
    """
    env_name = environment or os.environ.get("ENVIRONMENT", "local")
    endpoint = otlp_endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    jsonl = jsonl_path or os.environ.get("OTEL_JSONL_PATH", "").strip()
    resource = Resource.create({
        "service.name": service_name,
        "deployment.environment": env_name,
    })

    tracer_provider = TracerProvider(resource=resource)
    mem_exporter: InMemorySpanExporter | None = None
    if in_memory:
        mem_exporter = InMemorySpanExporter()
        tracer_provider.add_span_processor(SimpleSpanProcessor(mem_exporter))
    if jsonl:
        tracer_provider.add_span_processor(SimpleSpanProcessor(JsonlSpanExporter(jsonl)))
    if endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        traces_url = endpoint.rstrip("/") + "/v1/traces" if not endpoint.endswith("/v1/traces") else endpoint
        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_url)))

    metric_reader = InMemoryMetricReader()
    readers = [metric_reader]
    if endpoint:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        metrics_url = endpoint.rstrip("/") + "/v1/metrics" if not endpoint.endswith("/v1/metrics") else endpoint
        readers.append(PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=metrics_url), export_interval_millis=5000))
    meter_provider = MeterProvider(resource=resource, metric_readers=readers)

    with _LOCK:
        _STATE["configured"] = True
        _STATE["tracer_provider"] = tracer_provider
        _STATE["meter_provider"] = meter_provider
        _STATE["memory_exporter"] = mem_exporter
        _STATE["metric_reader"] = metric_reader
        _STATE["instruments"] = _build_instruments(meter_provider.get_meter("controlplane.observability"))

    return {
        "tracer_provider": tracer_provider,
        "meter_provider": meter_provider,
        "memory_exporter": mem_exporter,
        "metric_reader": metric_reader,
    }


def _ensure_env_configured() -> None:
    if _STATE["configured"]:
        return
    if os.environ.get("OTEL_ENABLED") == "1" or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_JSONL_PATH"):
        configure_telemetry(
            service_name=os.environ.get("OTEL_SERVICE_NAME", "controlplane"),
            in_memory=os.environ.get("OTEL_IN_MEMORY") == "1",
        )


def reset_telemetry() -> None:
    """Shut down active providers and clear in-memory test state."""
    with _LOCK:
        tp = _STATE.get("tracer_provider")
        mp = _STATE.get("meter_provider")
        if tp is not None:
            tp.shutdown()
        if mp is not None:
            mp.shutdown()
        _STATE.update({
            "configured": False,
            "tracer_provider": None,
            "meter_provider": None,
            "memory_exporter": None,
            "metric_reader": None,
            "instruments": {},
        })


def get_tracer(name: str = "controlplane"):
    _ensure_env_configured()
    tp = _STATE.get("tracer_provider")
    if tp is not None:
        return tp.get_tracer(name)
    return trace.get_tracer(name)


def get_finished_spans() -> list[dict[str, Any]]:
    mem = _STATE.get("memory_exporter")
    if mem is None:
        return []
    return [span_to_record(s) for s in mem.get_finished_spans()]


def clear_finished_spans() -> None:
    mem = _STATE.get("memory_exporter")
    if mem is not None:
        mem.clear()


def inject_trace_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    """Inject W3C traceparent/tracestate headers from the active span context."""
    carrier = dict(headers or {})
    propagate.inject(carrier)
    return carrier


def extract_trace_context(headers: dict[str, str] | Any):
    """Extract W3C trace context from incoming HTTP headers (case-insensitive)."""
    carrier = {str(k).lower(): str(v) for k, v in dict(headers).items()}
    return propagate.extract(carrier)


def current_traceparent() -> str | None:
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier.get("traceparent")


def context_from_traceparent(traceparent: str | None, tracestate: str | None = None):
    if not traceparent:
        return None
    carrier = {"traceparent": traceparent}
    if tracestate:
        carrier["tracestate"] = tracestate
    return propagate.extract(carrier)


@contextmanager
def traced(
    span_name: str,
    *,
    kind: SpanKind = SpanKind.INTERNAL,
    parent_context=None,
    attributes: dict[str, Any] | None = None,
    tracer_name: str = "controlplane",
):
    """Start a sanitized span and propagate exceptions cleanly without leaking secrets."""
    tracer = get_tracer(tracer_name)
    clean_attrs = sanitize_attributes(attributes)
    with tracer.start_as_current_span(span_name, context=parent_context, kind=kind, attributes=clean_attrs) as span:
        try:
            yield span
        except Exception as exc:
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            span.set_attribute("cp.reason", type(exc).__name__)
            raise


def set_safe_attributes(span, attrs: dict[str, Any]) -> None:
    for k, v in sanitize_attributes(attrs).items():
        span.set_attribute(k, v)


def record_metric(name: str, value: int | float, attributes: dict[str, Any] | None = None) -> None:
    _ensure_env_configured()
    inst = _STATE.get("instruments", {}).get(name)
    if inst is None:
        return
    clean = sanitize_attributes(attributes)
    if hasattr(inst, "add"):
        inst.add(value, clean)
    elif hasattr(inst, "record"):
        inst.record(value, clean)


def store_job_trace(conn, proposal_id, destination: str | None = None) -> str | None:
    """Persist current W3C traceparent alongside a proposal/job if migration 4 is present."""
    tp = current_traceparent()
    if not tp:
        return None
    try:
        conn.execute("SAVEPOINT obs_trace")
        conn.execute(
            """INSERT INTO cp.job_trace_context(id, traceparent, destination)
               VALUES (%s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET traceparent=excluded.traceparent,
               destination=coalesce(excluded.destination, cp.job_trace_context.destination)""",
            (proposal_id, tp, destination),
        )
        conn.execute("RELEASE SAVEPOINT obs_trace")
        return tp
    except Exception:
        try:
            conn.execute("ROLLBACK TO SAVEPOINT obs_trace")
            conn.execute("RELEASE SAVEPOINT obs_trace")
        except Exception:
            pass
        return None


def load_job_trace(conn, job_id) -> dict[str, Any] | None:
    """Load persisted traceparent and timestamps for a queued/retried job."""
    try:
        conn.execute("SAVEPOINT obs_load")
        row = conn.execute(
            "SELECT traceparent, tracestate, destination, created_at, first_uncertain_at, recovered_at FROM cp.job_trace_context WHERE id=%s",
            (job_id,),
        ).fetchone()
        conn.execute("RELEASE SAVEPOINT obs_load")
        return row
    except Exception:
        try:
            conn.execute("ROLLBACK TO SAVEPOINT obs_load")
            conn.execute("RELEASE SAVEPOINT obs_load")
        except Exception:
            pass
        return None


def mark_job_uncertain(conn, job_id) -> None:
    try:
        conn.execute("SAVEPOINT obs_unc")
        conn.execute(
            "UPDATE cp.job_trace_context SET first_uncertain_at=coalesce(first_uncertain_at, clock_timestamp()) WHERE id=%s",
            (job_id,),
        )
        conn.execute("RELEASE SAVEPOINT obs_unc")
    except Exception:
        try:
            conn.execute("ROLLBACK TO SAVEPOINT obs_unc")
            conn.execute("RELEASE SAVEPOINT obs_unc")
        except Exception:
            pass


def mark_job_recovered(conn, job_id) -> float | None:
    """Stamp recovered_at and return measured recovery latency in milliseconds."""
    try:
        conn.execute("SAVEPOINT obs_rec")
        row = conn.execute(
            """UPDATE cp.job_trace_context
               SET recovered_at=clock_timestamp()
               WHERE id=%s
               RETURNING extract(epoch FROM (clock_timestamp() - coalesce(first_uncertain_at, created_at))) * 1000.0 AS recovery_ms""",
            (job_id,),
        ).fetchone()
        conn.execute("RELEASE SAVEPOINT obs_rec")
        if row and row["recovery_ms"] is not None:
            return round(max(0.0, float(row["recovery_ms"])), 3)
        return None
    except Exception:
        try:
            conn.execute("ROLLBACK TO SAVEPOINT obs_rec")
            conn.execute("RELEASE SAVEPOINT obs_rec")
        except Exception:
            pass
        return None


def audit_spans_for_sensitive_data(spans: list[dict[str, Any]]) -> dict[str, Any]:
    """Scan serialized span records and prove zero sensitive fields/values leaked."""
    findings: list[dict[str, str]] = []
    for sp in spans:
        for k, v in (sp.get("attributes") or {}).items():
            low = k.lower()
            if any(bad in low for bad in FORBIDDEN_KEY_SUBSTRINGS) or k not in ALLOWED_ATTRIBUTE_KEYS:
                findings.append({"span": sp["name"], "key": k, "reason": "disallowed_attribute_key"})
            elif contains_sensitive_value(v):
                findings.append({"span": sp["name"], "key": k, "reason": "sensitive_attribute_value"})
        for ev in (sp.get("events") or []):
            for k, v in (ev.get("attributes") or {}).items():
                if contains_sensitive_value(v):
                    findings.append({"span": sp["name"], "key": f"event:{ev['name']}.{k}", "reason": "sensitive_event_value"})
    return {
        "spans_audited": len(spans),
        "sensitive_leaks": len(findings),
        "clean": len(findings) == 0,
        "findings": findings,
    }


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def elapsed_ms(start_monotonic: float) -> float:
    return round(max(0.0, (time.monotonic() - start_monotonic) * 1000.0), 3)
