"""Regression and failure-injection tests for OpenTelemetry distributed observability & SLOs."""

from pathlib import Path
import sys
from uuid import uuid4

from opentelemetry.trace import SpanKind

from controlplane import observability
from controlplane.slo import SloConfig, evaluate_spans

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from verify_observability import run_scenario  # noqa: E402


def test_sanitizer_drops_pii_tokens_dsns_and_unlisted_keys():
    raw = {
        "cp.proposal_id": str(uuid4()),
        "cp.destination": "crm-us",
        "cp.attempt": 2,
        "cp.reason": "remote_committed",
        # Disallowed keys
        "email": "alice@example.com",
        "customer_phone": "+1-555-0100",
        "authorization": "Bearer abcdef1234567890",
        "control_dsn": "postgresql://user:pass@host:5432/db",
        "payload": {"email": "alice@example.com"},
        "custom_unlisted": "should-be-dropped",
        # Allowed key carrying sensitive value (must STILL be blocked fail-closed)
        "cp.receipt_id": "alice@example.com",
    }
    clean = observability.sanitize_attributes(raw)
    assert set(clean.keys()) == {"cp.proposal_id", "cp.destination", "cp.attempt", "cp.reason"}
    assert "email" not in clean
    assert "authorization" not in clean
    assert "cp.receipt_id" not in clean


def test_w3c_traceparent_propagates_across_outbox_and_http_boundaries():
    observability.reset_telemetry()
    observability.configure_telemetry(service_name="test-cp", in_memory=True)
    try:
        with observability.traced("cp.proposal.evaluate", attributes={"cp.proposal_id": "p-1"}) as root:
            origin_trace_id = f"{root.get_span_context().trace_id:032x}"
            tp = observability.current_traceparent()
            assert tp and origin_trace_id in tp

        # Simulate asynchronous worker resuming from persisted outbox traceparent
        worker_ctx = observability.context_from_traceparent(tp)
        with observability.traced("cp.worker.dispatch", kind=SpanKind.CLIENT, parent_context=worker_ctx):
            wire_headers = observability.inject_trace_headers({"Idempotency-Key": "p-1"})
            assert "traceparent" in wire_headers

            # Simulate independent HTTP receiver extracting traceparent
            remote_ctx = observability.extract_trace_context(wire_headers)
            with observability.traced("remote.receiver.mutate", kind=SpanKind.SERVER, parent_context=remote_ctx):
                pass

        spans = observability.get_finished_spans()
        assert len(spans) == 3
        assert {s["trace_id"] for s in spans} == {origin_trace_id}
        by_name = {s["name"]: s for s in spans}
        assert by_name["remote.receiver.mutate"]["parent_span_id"] == by_name["cp.worker.dispatch"]["span_id"]
        assert by_name["cp.worker.dispatch"]["parent_span_id"] == by_name["cp.proposal.evaluate"]["span_id"]
    finally:
        observability.reset_telemetry()


def test_failure_injection_slo_error_budget_and_pii_exclusion(tmp_path):
    report = run_scenario(output_dir=tmp_path / "obs", config=SloConfig(availability_target=0.99))

    # End-to-end trace correlation verified across all 17 traces
    corr = report["trace_correlation"]
    assert corr["unique_traces"] == 17
    assert corr["control_to_remote_correlated_traces"] == 17
    assert corr["proposal_to_receipt_correlated_traces"] == 16  # 16 committed/reconciled, 1 rejected (422)
    assert corr["traces_with_retries"] == 4  # 500, 429, and two lost-ack timeouts
    assert corr["traces_with_reconciled_recovery"] == 2

    # Per-destination SLO isolation: healthy destination stays passing while faulted destination breaches
    healthy = report["destinations"]["crm-healthy"]
    degraded = report["destinations"]["esp-degraded"]
    assert healthy["availability_sli"] == 1.0
    assert healthy["error_budget"]["exhausted"] is False
    assert healthy["slo_status"] == "passing"

    assert degraded["total_remote_calls"] == 9  # 500+ok, 429+ok, 422, 2x(timeout+reconcile)
    assert degraded["error_calls"] == 4  # 500, 429, 2x timeout_after
    assert degraded["rejected_calls"] == 1  # 422 client validation rejection tracked separately
    assert degraded["rate_limited_calls"] == 1
    assert degraded["availability_sli"] < 0.60
    assert degraded["error_budget"]["exhausted"] is True
    assert degraded["error_budget"]["burn_rate"] > 40.0
    assert degraded["slo_status"] == "breached"
    assert degraded["recovery_latency"]["count"] == 2
    assert degraded["recovery_latency"]["p95_ms"] >= 20.0

    # Operational insight proves isolation
    assert any("Destination isolation confirmed" in line for line in report["operational_insights"])
    assert any("independent receipt reconciliation" in line for line in report["operational_insights"])

    # Strict zero-PII audit across every exported span and JSONL output file
    assert report["pii_audit"]["clean"] is True
    assert report["pii_audit"]["sensitive_leaks"] == 0
    jsonl_text = (tmp_path / "obs/traces.jsonl").read_text(encoding="utf-8")
    for forbidden in ("example.com", "super-secret-executor-token", "postgresql://", "blocked-pii"):
        assert forbidden not in jsonl_text


def test_configurable_slo_thresholds_and_queue_breach_detection():
    report = evaluate_spans(
        [],
        queue_snapshot={"Backlog": 75, "Uncertain": 4, "Dead": 2, "EligibleAgeSeconds": 18.5},
        config=SloConfig(max_queue_backlog=50, max_eligible_age_seconds=10.0),
    )
    assert len(report["queue_breaches"]) == 2
    assert any("queue_backlog=75" in b for b in report["queue_breaches"])
    assert any("eligible_age_seconds=18.5" in b for b in report["queue_breaches"])
