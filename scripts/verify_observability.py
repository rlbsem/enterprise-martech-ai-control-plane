"""Reproducible offline distributed tracing, failure-injection, and SLO acceptance verification.

Exercises real OpenTelemetry SDK spans, W3C traceparent propagation across control-plane and
independent destination-receiver boundaries, retry/rejection/lost-acknowledgment reconciliation,
per-destination SLI/SLO error-budget evaluation, and fail-closed PII exclusion without cloud spend.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import time
from uuid import uuid4

from opentelemetry.trace import SpanKind, Status, StatusCode

from controlplane import observability
from controlplane.slo import SloConfig, evaluate_spans


def _simulate_receiver_call(
    *,
    intent_id: str,
    destination: str,
    headers: dict[str, str],
    method: str,
    route: str,
    fault_mode: str,
    receipt_id: str | None = None,
) -> tuple[int, dict[str, str]]:
    """Simulate the independent HTTP receiver extracting W3C traceparent from incoming headers."""
    parent_ctx = observability.extract_trace_context(headers)
    span_name = "remote.receiver.get_effect" if method == "GET" else "remote.receiver.mutate"
    with observability.traced(
        span_name,
        kind=SpanKind.SERVER,
        parent_context=parent_ctx,
        attributes={
            "cp.service": "remote",
            "cp.intent_id": intent_id,
            "cp.destination": destination,
            "cp.http.method": method,
            "cp.http.route": route,
            "cp.fault_mode": fault_mode,
            # Deliberately attempt to inject sensitive keys/values to prove fail-closed sanitizer drops them:
            "email": "sensitive.customer@example.com",
            "authorization": "Bearer super-secret-executor-token",
            "control_dsn": "postgresql://control_app:secret@127.0.0.1:5432/control_demo",
        },
        tracer_name="controlplane.remote",
    ) as span:
        if fault_mode == "500":
            observability.set_safe_attributes(span, {"cp.http.status_code": 500, "cp.reason": "injected_fault"})
            span.set_status(Status(StatusCode.ERROR, "injected_500"))
            return 500, {"error": "injected"}
        if fault_mode == "429":
            observability.set_safe_attributes(span, {"cp.http.status_code": 429, "cp.reason": "rate_limited"})
            span.set_status(Status(StatusCode.ERROR, "injected_429"))
            return 429, {"error": "rate_limited"}
        if fault_mode == "422":
            observability.set_safe_attributes(span, {"cp.http.status_code": 422, "cp.reason": "remote_rejected"})
            return 422, {"error": "validation_rejected"}
        if fault_mode == "timeout_after":
            # Receiver committed the effect durably, but response times out on the wire.
            rec = receipt_id or str(uuid4())
            observability.set_safe_attributes(span, {"cp.http.status_code": 201, "cp.receipt_id": rec})
            return 0, {"receipt": rec}  # 0 signals client-side transport timeout after remote commit
        rec = receipt_id or str(uuid4())
        code = 200 if method == "GET" else 201
        observability.set_safe_attributes(span, {"cp.http.status_code": code, "cp.receipt_id": rec})
        return code, {"receipt": rec}


def run_scenario(output_dir: Path | None = None, config: SloConfig | None = None) -> dict:
    """Execute a multi-destination synthetic failure-injection suite with full W3C trace propagation."""
    observability.reset_telemetry()
    jsonl_path = (output_dir / "traces.jsonl") if output_dir else None
    if jsonl_path and jsonl_path.exists():
        jsonl_path.unlink()
    observability.configure_telemetry(
        service_name="controlplane-observability-demo",
        environment="local-synthetic",
        in_memory=True,
        jsonl_path=jsonl_path,
    )

    try:
        # 1. Healthy destination: 12 clean proposal -> approval -> outbox -> dispatch -> receipt traces
        for idx in range(12):
            pid = str(uuid4())
            with observability.traced(
                "controlplane.api POST",
                kind=SpanKind.SERVER,
                attributes={"cp.service": "api", "cp.http.method": "POST", "cp.http.route": "/proposals"},
            ):
                with observability.traced(
                    "cp.proposal.evaluate",
                    attributes={
                        "cp.service": "api",
                        "cp.actor_role": "agent",
                        "cp.proposal_id": pid,
                        "cp.action": "update_crm",
                        "cp.decision": "allow",
                        "cp.reason": "policy_allow",
                        "cp.destination": "crm-healthy",
                        "customer_email": "blocked-pii@example.com",
                    },
                ):
                    persisted_tp = observability.current_traceparent()

            # Async worker resumes the exact same trace from outbox traceparent
            w_ctx = observability.context_from_traceparent(persisted_tp)
            with observability.traced(
                "cp.worker.execute",
                parent_context=w_ctx,
                attributes={"cp.service": "worker", "cp.intent_id": pid, "cp.destination": "crm-healthy", "cp.attempt": 1},
            ):
                with observability.traced(
                    "cp.worker.claim",
                    attributes={"cp.service": "worker", "cp.intent_id": pid, "cp.destination": "crm-healthy", "cp.queue.wait_ms": 14.0 + idx},
                ):
                    pass
                t0 = time.monotonic()
                with observability.traced(
                    "cp.worker.dispatch",
                    kind=SpanKind.CLIENT,
                    attributes={"cp.service": "worker", "cp.intent_id": pid, "cp.destination": "crm-healthy", "cp.attempt": 1, "cp.http.method": "POST", "cp.http.route": "/effects"},
                ) as dspan:
                    code, body = _simulate_receiver_call(
                        intent_id=pid,
                        destination="crm-healthy",
                        headers=observability.inject_trace_headers(),
                        method="POST",
                        route="/effects",
                        fault_mode="ok",
                    )
                    observability.set_safe_attributes(dspan, {"cp.http.status_code": code, "cp.dispatch_latency_ms": observability.elapsed_ms(t0)})
                with observability.traced(
                    "cp.worker.finish",
                    attributes={"cp.service": "worker", "cp.intent_id": pid, "cp.destination": "crm-healthy", "cp.status": "succeeded", "cp.reason": "remote_committed", "cp.receipt_id": body["receipt"]},
                ):
                    pass

        # 2. Degraded destination: 500 retry -> success, 429 rate-limit -> success, 422 rejection, and lost-ack reconciliation
        degraded_cases = [
            ("500_then_ok", ["500", "ok"]),
            ("429_then_ok", ["429", "ok"]),
            ("422_rejected", ["422"]),
            ("lost_ack_reconciled", ["timeout_after", "reconcile"]),
            ("lost_ack_reconciled_2", ["timeout_after", "reconcile"]),
        ]
        for label, steps in degraded_cases:
            pid = str(uuid4())
            committed_receipt = str(uuid4())
            with observability.traced(
                "controlplane.api POST",
                kind=SpanKind.SERVER,
                attributes={"cp.service": "api", "cp.http.method": "POST", "cp.http.route": "/proposals"},
            ):
                with observability.traced(
                    "cp.proposal.evaluate",
                    attributes={
                        "cp.service": "api",
                        "cp.actor_role": "agent",
                        "cp.proposal_id": pid,
                        "cp.action": "send_marketing",
                        "cp.decision": "approval",
                        "cp.reason": "requires_human_approval",
                        "cp.destination": "esp-degraded",
                    },
                ):
                    persisted_tp = observability.current_traceparent()

            # Approval step joins same trace
            a_ctx = observability.context_from_traceparent(persisted_tp)
            with observability.traced(
                "cp.proposal.approve",
                parent_context=a_ctx,
                attributes={"cp.service": "api", "cp.actor_role": "approver", "cp.proposal_id": pid, "cp.destination": "esp-degraded", "cp.decision": "allow", "cp.reason": "approved"},
            ):
                pass

            uncertain_started: float | None = None
            for attempt, mode in enumerate(steps, start=1):
                w_ctx = observability.context_from_traceparent(persisted_tp)
                with observability.traced(
                    "cp.worker.execute",
                    parent_context=w_ctx,
                    attributes={"cp.service": "worker", "cp.intent_id": pid, "cp.destination": "esp-degraded", "cp.attempt": attempt, "cp.uncertain": mode == "reconcile"},
                ):
                    with observability.traced(
                        "cp.worker.claim",
                        attributes={"cp.service": "worker", "cp.intent_id": pid, "cp.destination": "esp-degraded", "cp.queue.wait_ms": 28.0 * attempt, "cp.recovered": mode == "reconcile"},
                    ):
                        pass
                    if mode == "reconcile":
                        time.sleep(0.03)  # Measurable positive recovery latency
                        t0 = time.monotonic()
                        with observability.traced(
                            "cp.worker.reconcile",
                            kind=SpanKind.CLIENT,
                            attributes={"cp.service": "worker", "cp.intent_id": pid, "cp.destination": "esp-degraded", "cp.http.method": "GET", "cp.http.route": "/effects/{id}"},
                        ) as rspan:
                            code, body = _simulate_receiver_call(
                                intent_id=pid,
                                destination="esp-degraded",
                                headers=observability.inject_trace_headers(),
                                method="GET",
                                route="/effects/{key}",
                                fault_mode="ok",
                                receipt_id=committed_receipt,
                            )
                            observability.set_safe_attributes(rspan, {"cp.http.status_code": code, "cp.dispatch_latency_ms": observability.elapsed_ms(t0)})
                        rec_ms = observability.elapsed_ms(uncertain_started or t0)
                        with observability.traced(
                            "cp.worker.finish",
                            attributes={
                                "cp.service": "worker",
                                "cp.intent_id": pid,
                                "cp.destination": "esp-degraded",
                                "cp.status": "succeeded",
                                "cp.reason": "reconciled_committed_effect",
                                "cp.receipt_id": body["receipt"],
                                "cp.recovery_latency_ms": rec_ms,
                                "cp.uncertain": False,
                            },
                        ):
                            pass
                    else:
                        t0 = time.monotonic()
                        with observability.traced(
                            "cp.worker.dispatch",
                            kind=SpanKind.CLIENT,
                            attributes={"cp.service": "worker", "cp.intent_id": pid, "cp.destination": "esp-degraded", "cp.attempt": attempt, "cp.http.method": "POST", "cp.http.route": "/effects"},
                        ) as dspan:
                            code, body = _simulate_receiver_call(
                                intent_id=pid,
                                destination="esp-degraded",
                                headers=observability.inject_trace_headers(),
                                method="POST",
                                route="/effects",
                                fault_mode=mode,
                                receipt_id=committed_receipt,
                            )
                            lat = observability.elapsed_ms(t0)
                            if code == 0:
                                uncertain_started = t0
                                observability.set_safe_attributes(dspan, {"cp.reason": "remote_outcome_unknown", "cp.dispatch_latency_ms": lat})
                                dspan.set_status(Status(StatusCode.ERROR, "transport_timeout"))
                            else:
                                observability.set_safe_attributes(dspan, {"cp.http.status_code": code, "cp.dispatch_latency_ms": lat})
                                if code in (429, 500):
                                    dspan.set_status(Status(StatusCode.ERROR, f"http_{code}"))
                        if code == 201:
                            fin = ("succeeded", "remote_committed", body["receipt"], False)
                        elif code == 422:
                            fin = ("dead", "remote_rejected", None, False)
                        elif code == 429:
                            fin = ("retry", "rate_limited", None, False)
                        elif code == 500:
                            fin = ("retry", "remote_server_error", None, False)
                        else:
                            fin = ("retry", "remote_outcome_unknown", None, True)
                        with observability.traced(
                            "cp.worker.finish",
                            attributes={
                                "cp.service": "worker",
                                "cp.intent_id": pid,
                                "cp.destination": "esp-degraded",
                                "cp.status": fin[0],
                                "cp.reason": fin[1],
                                "cp.receipt_id": fin[2],
                                "cp.uncertain": fin[3],
                            },
                        ):
                            pass

        spans = observability.get_finished_spans()
        queue_snap = {"Backlog": 0, "Uncertain": 0, "Dead": 1, "EligibleAgeSeconds": 0.0}
        report = evaluate_spans(spans, queue_snapshot=queue_snap, config=config or SloConfig())
        if output_dir:
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "slo-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
        return report
    finally:
        observability.reset_telemetry()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("work/observability-demo"))
    args = parser.parse_args()
    report = run_scenario(args.output)
    assert report["pii_audit"]["clean"], f"PII leak detected: {report['pii_audit']}"
    assert report["trace_correlation"]["control_to_remote_correlated_traces"] == 17
    assert report["trace_correlation"]["traces_with_reconciled_recovery"] == 2
    assert report["destinations"]["crm-healthy"]["slo_status"] == "passing"
    assert report["destinations"]["esp-degraded"]["slo_status"] == "breached"
    print(json.dumps({
        "status": "passed",
        "total_spans": report["trace_correlation"]["total_spans"],
        "correlated_traces": report["trace_correlation"]["control_to_remote_correlated_traces"],
        "reconciled_traces": report["trace_correlation"]["traces_with_reconciled_recovery"],
        "crm_healthy_slo": report["destinations"]["crm-healthy"]["slo_status"],
        "esp_degraded_slo": report["destinations"]["esp-degraded"]["slo_status"],
        "esp_degraded_burn_rate": report["destinations"]["esp-degraded"]["error_budget"]["burn_rate"],
        "p95_recovery_ms": report["overall"]["recovery_latency"]["p95_ms"],
        "pii_leaks": report["pii_audit"]["sensitive_leaks"],
        "output": str(args.output),
    }))


if __name__ == "__main__":
    main()
