"""Configurable SLI/SLO evaluation and error-budget calculator from measured spans."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any

from .observability import audit_spans_for_sensitive_data, now_iso


@dataclass(frozen=True)
class SloConfig:
    """Configurable service-level objectives evaluated over measured execution telemetry."""

    availability_target: float = 0.99
    p95_dispatch_latency_ms: float = 500.0
    p95_recovery_latency_ms: float = 5000.0
    max_queue_backlog: int = 50
    max_eligible_age_seconds: float = 10.0

    def __post_init__(self):
        if not 0.0 < self.availability_target < 1.0:
            raise ValueError("availability_target must be strictly between 0 and 1")
        if self.p95_dispatch_latency_ms <= 0 or self.p95_recovery_latency_ms <= 0:
            raise ValueError("latency targets must be positive")
        if self.max_queue_backlog < 0 or self.max_eligible_age_seconds <= 0:
            raise ValueError("queue targets must be valid non-negative/positive thresholds")


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(float(ordered[idx]), 3)


def _latency_summary(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "p50_ms": None, "p95_ms": None, "p99_ms": None, "max_ms": None}
    return {
        "count": len(values),
        "p50_ms": percentile(values, 50),
        "p95_ms": percentile(values, 95),
        "p99_ms": percentile(values, 99),
        "max_ms": round(max(values), 3),
    }


def _evaluate_bucket(
    spans: list[dict[str, Any]],
    config: SloConfig,
) -> dict[str, Any]:
    dispatch_spans = [s for s in spans if s["name"] == "cp.worker.dispatch"]
    reconcile_spans = [s for s in spans if s["name"] == "cp.worker.reconcile"]
    finish_spans = [s for s in spans if s["name"] == "cp.worker.finish"]
    claim_spans = [s for s in spans if s["name"] == "cp.worker.claim"]

    dispatch_latencies = [
        float(s["attributes"].get("cp.dispatch_latency_ms", s["duration_ms"]))
        for s in dispatch_spans
    ]
    queue_waits = [
        float(s["attributes"]["cp.queue.wait_ms"])
        for s in claim_spans
        if "cp.queue.wait_ms" in s["attributes"]
    ]
    recovery_latencies = [
        float(s["attributes"]["cp.recovery_latency_ms"])
        for s in finish_spans
        if "cp.recovery_latency_ms" in s["attributes"]
    ]

    total_calls = len(dispatch_spans) + len(reconcile_spans)
    error_calls = 0
    rate_limited_calls = 0
    rejected_calls = 0
    for s in dispatch_spans + reconcile_spans:
        code = s["attributes"].get("cp.http.status_code")
        reason = s["attributes"].get("cp.reason", "")
        if code == 429 or reason == "rate_limited":
            rate_limited_calls += 1
            error_calls += 1
        elif s["status"] == "ERROR" or reason in ("remote_server_error", "remote_outcome_unknown", "reconciliation_unavailable"):
            error_calls += 1
        elif isinstance(code, int) and code >= 500:
            error_calls += 1
        elif isinstance(code, int) and 400 <= code < 500 and not (s["name"] == "cp.worker.reconcile" and code == 404):
            rejected_calls += 1

    outcomes: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for s in finish_spans:
        st = str(s["attributes"].get("cp.status", "unknown"))
        rs = str(s["attributes"].get("cp.reason", "unknown"))
        outcomes[st] = outcomes.get(st, 0) + 1
        reasons[rs] = reasons.get(rs, 0) + 1

    error_rate = round(error_calls / total_calls, 6) if total_calls else 0.0
    availability_sli = round(1.0 - error_rate, 6) if total_calls else 1.0
    error_budget_fraction = round(1.0 - config.availability_target, 6)
    allowed_errors = round(total_calls * error_budget_fraction, 4)
    burn_rate = round(error_rate / error_budget_fraction, 3) if error_budget_fraction > 0 else 0.0
    budget_burned_pct = round(min(999.9, (error_rate / error_budget_fraction) * 100.0), 2) if error_budget_fraction > 0 else 0.0
    budget_remaining_fraction = round(max(0.0, error_budget_fraction - error_rate), 6)

    dispatch_stats = _latency_summary(dispatch_latencies)
    recovery_stats = _latency_summary(recovery_latencies)
    queue_wait_stats = _latency_summary(queue_waits)

    breaches: list[str] = []
    if total_calls > 0 and availability_sli < config.availability_target:
        breaches.append(
            f"availability_sli={availability_sli:.4f} < target={config.availability_target:.4f} (burn_rate={burn_rate}x)"
        )
    if dispatch_stats["p95_ms"] is not None and dispatch_stats["p95_ms"] > config.p95_dispatch_latency_ms:
        breaches.append(
            f"p95_dispatch_latency_ms={dispatch_stats['p95_ms']} > target={config.p95_dispatch_latency_ms}"
        )
    if recovery_stats["p95_ms"] is not None and recovery_stats["p95_ms"] > config.p95_recovery_latency_ms:
        breaches.append(
            f"p95_recovery_latency_ms={recovery_stats['p95_ms']} > target={config.p95_recovery_latency_ms}"
        )

    return {
        "total_remote_calls": total_calls,
        "error_calls": error_calls,
        "rate_limited_calls": rate_limited_calls,
        "rejected_calls": rejected_calls,
        "availability_sli": availability_sli,
        "error_rate": error_rate,
        "error_budget": {
            "availability_target": config.availability_target,
            "allowed_error_rate": error_budget_fraction,
            "allowed_error_calls": allowed_errors,
            "observed_error_calls": error_calls,
            "remaining_error_rate": budget_remaining_fraction,
            "burned_percent": budget_burned_pct,
            "burn_rate": burn_rate,
            "exhausted": error_rate > error_budget_fraction,
        },
        "dispatch_latency": dispatch_stats,
        "recovery_latency": recovery_stats,
        "queue_wait_latency": queue_wait_stats,
        "outcomes": dict(sorted(outcomes.items())),
        "reasons": dict(sorted(reasons.items())),
        "slo_status": "breached" if breaches else "passing",
        "breaches": breaches,
    }


def evaluate_spans(
    spans: list[dict[str, Any]],
    *,
    queue_snapshot: dict[str, Any] | None = None,
    config: SloConfig | None = None,
) -> dict[str, Any]:
    """Compute distributed trace correlation, per-destination SLIs/SLOs, error budgets, and PII audit."""
    cfg = config or SloConfig()

    # Trace correlation analysis across service/process boundaries
    traces: dict[str, list[dict[str, Any]]] = {}
    for sp in spans:
        traces.setdefault(sp["trace_id"], []).append(sp)

    correlated_control_to_remote = 0
    traces_with_retries = 0
    traces_with_reconciliation = 0
    traces_with_proposal_to_receipt = 0
    for tid, tspans in traces.items():
        names = {s["name"] for s in tspans}
        has_control = any(n.startswith(("controlplane.", "cp.")) for n in names)
        has_remote = any(n.startswith("remote.") for n in names)
        if has_control and has_remote:
            correlated_control_to_remote += 1
        if sum(1 for s in tspans if s["name"] == "cp.worker.dispatch") > 1 or any(
            s["attributes"].get("cp.status") == "retry" for s in tspans
        ):
            traces_with_retries += 1
        if any(s["attributes"].get("cp.reason") == "reconciled_committed_effect" for s in tspans):
            traces_with_reconciliation += 1
        has_prop = any(n in ("cp.proposal.evaluate", "cp.proposal.approve") for n in names)
        has_receipt = any(bool(s["attributes"].get("cp.receipt_id")) for s in tspans)
        if has_prop and has_receipt:
            traces_with_proposal_to_receipt += 1

    # Per-destination bucketing
    by_dest: dict[str, list[dict[str, Any]]] = {}
    for sp in spans:
        dest = sp["attributes"].get("cp.destination")
        if dest:
            by_dest.setdefault(str(dest), []).append(sp)

    destinations = {
        dest: _evaluate_bucket(dspans, cfg)
        for dest, dspans in sorted(by_dest.items())
    }
    overall = _evaluate_bucket(spans, cfg)

    queue_breaches: list[str] = []
    if queue_snapshot:
        backlog = int(queue_snapshot.get("Backlog", 0))
        eligible_age = float(queue_snapshot.get("EligibleAgeSeconds", 0.0))
        if backlog > cfg.max_queue_backlog:
            queue_breaches.append(f"queue_backlog={backlog} > target={cfg.max_queue_backlog}")
        if eligible_age > cfg.max_eligible_age_seconds:
            queue_breaches.append(f"eligible_age_seconds={eligible_age} > target={cfg.max_eligible_age_seconds}")

    # Operational insight synthesis (strictly derived from observed metrics)
    insights: list[str] = []
    passing_dests = [d for d, r in destinations.items() if r["slo_status"] == "passing"]
    breaching_dests = [d for d, r in destinations.items() if r["slo_status"] == "breached"]
    if passing_dests and breaching_dests:
        insights.append(
            f"Destination isolation confirmed in telemetry: {', '.join(breaching_dests)} breached SLO error budget "
            f"while {', '.join(passing_dests)} remained within availability and latency targets."
        )
    if traces_with_reconciliation:
        insights.append(
            f"Observed {traces_with_reconciliation} correlated trace(s) recovering committed remote effects via independent "
            f"receipt reconciliation (p95 recovery latency: {overall['recovery_latency']['p95_ms']} ms)."
        )

    pii_audit = audit_spans_for_sensitive_data(spans)
    return {
        "evaluated_at": now_iso(),
        "synthetic": True,
        "slo_config": asdict(cfg),
        "trace_correlation": {
            "total_spans": len(spans),
            "unique_traces": len(traces),
            "control_to_remote_correlated_traces": correlated_control_to_remote,
            "proposal_to_receipt_correlated_traces": traces_with_proposal_to_receipt,
            "traces_with_retries": traces_with_retries,
            "traces_with_reconciled_recovery": traces_with_reconciliation,
        },
        "overall": overall,
        "destinations": destinations,
        "queue_snapshot": queue_snapshot or {},
        "queue_breaches": queue_breaches,
        "operational_insights": insights,
        "pii_audit": pii_audit,
    }
