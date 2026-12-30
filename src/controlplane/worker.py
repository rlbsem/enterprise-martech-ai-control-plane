"""Leased PostgreSQL outbox, stable remote idempotency, and uncertain-outcome reconciliation."""

from contextlib import ExitStack
import os
import random
import time
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb

from opentelemetry.trace import SpanKind, Status, StatusCode

from . import capacity, db, observability, operations
from .policy import POLICY, digest
from .service import valid_proposal


def claim(lease_seconds=30):
    with db.connect() as c:
        if not db.execution_open(c):
            return None
        job = c.execute("""SELECT j.* FROM cp.jobs j LEFT JOIN cp.job_routes route USING(id)
          LEFT JOIN cp.capacity_state cap ON cap.destination=route.destination WHERE (
          (status IN ('ready','retry') AND available_at<=clock_timestamp()) OR
          (status='leased' AND lease_until<=clock_timestamp())
           ) AND (cap.next_probe IS NULL OR cap.next_probe<=clock_timestamp())
          ORDER BY cap.last_served NULLS FIRST,available_at,j.id FOR UPDATE OF j SKIP LOCKED LIMIT 1""").fetchone()
        if not job:
            return None
        token = uuid4()
        row = c.execute("""UPDATE cp.jobs SET status='leased',lease_token=%s,
            lease_until=clock_timestamp()+%s * interval '1 second',attempts=attempts+1
            WHERE id=%s RETURNING *""", (token, lease_seconds, job["id"])).fetchone()
        db.audit(c, "executor", "claim", job["id"], {"attempt": row["attempts"], "recovered": job["status"] == "leased"})
        return row


def finish(job, status, reason, remote_result=None, uncertain=None, delay=None, destination="default"):
    recovery_ms = None
    with db.connect() as c:
        current = c.execute("SELECT * FROM cp.jobs WHERE id=%s FOR UPDATE", (job["id"],)).fetchone()
        if current["lease_token"] != job["lease_token"] or current["status"] != "leased":
            return False  # Fenced-out workers cannot overwrite the newer worker's result.
        if status == "retry" and current["attempts"] >= POLICY["max_attempts"]:
            status, reason = "dead", "retry_exhausted"
        backoff = delay if delay is not None else min(60, 2 ** current["attempts"]) + random.uniform(0, 1)
        c.execute("""UPDATE cp.jobs SET status=%s,reason=%s,remote_result=%s,lease_token=NULL,lease_until=NULL,
          uncertain=%s,available_at=clock_timestamp()+%s * interval '1 second' WHERE id=%s""",
                  (status, reason, Jsonb(remote_result) if remote_result else None,
                   current["uncertain"] if uncertain is None else uncertain, backoff, job["id"]))
        if status in ("dead", "blocked"):
            category = reason if reason in ("retry_exhausted", "remote_rejected") else "execution_blocked"
            db.exception(c, category, job["id"], {"reason": reason, "uncertain": current["uncertain"]})
        if reason == "reconciled_committed_effect":
            recovery_ms = observability.mark_job_recovered(c, job["id"])
        db.audit(c, "executor", "execution_result", job["id"],
                 {"status": status, "reason": reason, "attempt": current["attempts"], "remote": remote_result})
    attrs = {
        "cp.service": "worker",
        "cp.intent_id": str(job["id"]),
        "cp.destination": destination,
        "cp.status": status,
        "cp.reason": reason,
        "cp.attempt": current["attempts"],
        "cp.uncertain": bool(current["uncertain"] if uncertain is None else uncertain),
        "cp.receipt_id": str((remote_result or {}).get("receipt")) if (remote_result or {}).get("receipt") else None,
        "cp.recovery_latency_ms": recovery_ms,
    }
    with observability.traced("cp.worker.finish", attributes=attrs, tracer_name="controlplane.worker"):
        if reason == "reconciled_committed_effect":
            observability.record_metric("recoveries", 1, {"cp.destination": destination, "cp.reason": reason})
            if recovery_ms is not None:
                observability.record_metric("recovery_latency", recovery_ms, {"cp.destination": destination})
    if os.environ.get("ENABLE_METRICS") == "1":
        metrics = {"Retry": int(status == "retry"),
                   "DependencyFailure": int(reason in ("remote_rejected", "remote_server_error",
                                                       "reconciliation_unavailable", "remote_outcome_unknown")),
                   "Reconciled": int(reason == "reconciled_committed_effect")}
        operations.emit(metrics, "worker", os.environ["ENVIRONMENT"])
    return True


def prepare(job):
    with db.connect() as c:
        if not db.execution_open(c):
            return None, "recovery_closed"
        p = c.execute("SELECT * FROM cp.proposals WHERE id=%s", (job["id"],)).fetchone()
        row = db.customer(c, p["customer_id"])
        current = c.execute("SELECT * FROM cp.jobs WHERE id=%s FOR UPDATE", (job["id"],)).fetchone()
        if current["lease_token"] != job["lease_token"] or current["status"] != "leased":
            return None, "lease_lost"
        reason = valid_proposal(p, row)
        if reason:
            return None, reason
        action = p["body"]["action"]
        payload = ({"email": row["state"]["email"], "template": p["body"]["template"]}
                   if action == "send_marketing" else
                   {k: v for k, v in row["state"].items() if k in ("email", "phone", "owner", "lifecycle", "score")})
        mutation = {"customer_id": str(row["id"]), "action": action, "revision": row["revision"], "payload": payload}
        if current["mutation"] and current["mutation"] != mutation:
            return None, "mutation_changed"
        # Commit intent BEFORE networking. A killed worker leaves a reconcilable record.
        c.execute("UPDATE cp.jobs SET mutation=%s,uncertain=true WHERE id=%s", (Jsonb(mutation), job["id"]))
        observability.mark_job_uncertain(c, job["id"])
        db.audit(c, "executor", "dispatch_authorized", job["id"],
                 {"revision": row["revision"], "mutation_hash": digest(mutation), "attempt": current["attempts"]})
        return mutation, None


def execute(job):
    try:
        route = capacity.destination(job)
    except ValueError as exc:
        finish(job, 'blocked', str(exc))
        return
    dest_name = route["id"] if route else "default"
    with db.connect() as c:
        trace_row = observability.load_job_trace(c, job["id"])
    parent_ctx = (
        observability.context_from_traceparent(trace_row["traceparent"], trace_row.get("tracestate"))
        if trace_row else None
    )
    url = (route["url"] if route else os.environ["DOWNSTREAM_URL"]).rstrip("/")
    token = os.environ[route["credential_env"] if route else "EXECUTOR_TOKEN"]
    timeout = float(os.environ.get("REMOTE_TIMEOUT", "2"))
    if route and not 0 < timeout <= 5:
        raise ValueError("capacity_requires_bounded_timeout")
    with observability.traced(
        "cp.worker.execute",
        parent_context=parent_ctx,
        attributes={
            "cp.service": "worker",
            "cp.intent_id": str(job["id"]),
            "cp.destination": dest_name,
            "cp.attempt": job["attempts"],
            "cp.uncertain": bool(job["uncertain"]),
        },
        tracer_name="controlplane.worker",
    ):
        with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout,
                          trust_env=False) as client, ExitStack() as cleanup:
            if route:
                client = capacity.Client(client, route)
                cleanup.callback(client.close)
            try:
                if job["uncertain"]:
                    t0 = time.monotonic()
                    with observability.traced(
                        "cp.worker.reconcile",
                        kind=SpanKind.CLIENT,
                        attributes={
                            "cp.service": "worker",
                            "cp.intent_id": str(job["id"]),
                            "cp.destination": dest_name,
                            "cp.http.method": "GET",
                            "cp.http.route": "/effects/{id}",
                        },
                        tracer_name="controlplane.worker",
                    ) as rspan:
                        response = client.get(f"/effects/{job['id']}", headers=observability.inject_trace_headers())
                        observability.set_safe_attributes(rspan, {
                            "cp.http.status_code": response.status_code,
                            "cp.dispatch_latency_ms": observability.elapsed_ms(t0),
                        })
                        if response.status_code >= 500:
                            rspan.set_status(Status(StatusCode.ERROR, "reconciliation_unavailable"))
                    if response.status_code == 200:
                        result = response.json()
                        if not job["mutation"] or result.get("hash") != digest(job["mutation"]):
                            finish(job, "dead", "remote_identity_conflict", destination=dest_name)
                        else:
                            # This reports an existing fact, not permission for a new action.
                            finish(job, "succeeded", "reconciled_committed_effect", result, uncertain=False, destination=dest_name)
                        return
                    if response.status_code != 404:
                        finish(job, "retry", "reconciliation_unavailable", destination=dest_name)
                        return
                with observability.traced(
                    "cp.worker.prepare",
                    attributes={"cp.service": "worker", "cp.intent_id": str(job["id"]), "cp.destination": dest_name},
                    tracer_name="controlplane.worker",
                ):
                    mutation, reason = prepare(job)
                if reason:
                    if reason == "recovery_closed":
                        finish(job, "retry", reason, delay=1, destination=dest_name)
                    elif reason != "lease_lost":
                        finish(job, "blocked", reason, destination=dest_name)
                    return
                t0 = time.monotonic()
                with observability.traced(
                    "cp.worker.dispatch",
                    kind=SpanKind.CLIENT,
                    attributes={
                        "cp.service": "worker",
                        "cp.intent_id": str(job["id"]),
                        "cp.destination": dest_name,
                        "cp.attempt": job["attempts"],
                        "cp.http.method": "POST",
                        "cp.http.route": "/effects",
                    },
                    tracer_name="controlplane.worker",
                ) as dspan:
                    req_headers = observability.inject_trace_headers({"Idempotency-Key": str(job["id"])})
                    response = client.post("/effects", headers=req_headers, json=mutation)
                    lat_ms = observability.elapsed_ms(t0)
                    observability.set_safe_attributes(dspan, {
                        "cp.http.status_code": response.status_code,
                        "cp.dispatch_latency_ms": lat_ms,
                    })
                    observability.record_metric("dispatches", 1, {"cp.destination": dest_name})
                    observability.record_metric("dispatch_latency", lat_ms, {"cp.destination": dest_name})
                    if response.status_code == 429 or response.status_code >= 500:
                        dspan.set_status(Status(StatusCode.ERROR, f"http_{response.status_code}"))
                        observability.record_metric("dest_errors", 1, {"cp.destination": dest_name})
                if response.status_code in (200, 201):
                    result = response.json()
                    if result.get("hash") != digest(mutation):
                        finish(job, "dead", "remote_identity_conflict", destination=dest_name)
                    else:
                        finish(job, "succeeded", "remote_committed", result, uncertain=False, destination=dest_name)
                elif response.status_code == 429:
                    try:
                        delay = max(1, min(300, int(response.headers.get("Retry-After", "5"))))
                    except ValueError:
                        delay = 5
                    finish(job, "retry", "rate_limited", uncertain=False, delay=delay, destination=dest_name)
                elif response.status_code in (400, 401, 403, 404, 409, 422):
                    finish(job, "dead", "remote_rejected", uncertain=False, destination=dest_name)
                else:
                    finish(job, "retry", "remote_server_error", destination=dest_name)
            except (httpx.TransportError, ValueError, KeyError):
                # Do not persist raw exceptions: URLs, proxy configuration and headers can contain credentials.
                observability.record_metric("dest_errors", 1, {"cp.destination": dest_name})
                finish(job, "retry", "remote_outcome_unknown", destination=dest_name)


def once():
    job = claim()
    if job:
        try:
            execute(job)
        except capacity.Deferred:
            capacity.defer(job, False)
    return job is not None


def run():
    last_heartbeat = 0
    with db.connect() as c:
        isolated = bool(c.execute('SELECT 1 FROM cp.destinations LIMIT 1').fetchone())
    # Feature configuration is fixed before workers start. Keep legacy polling unchanged.
    idle_seconds = 0.05 if isolated else 0.5
    while True:
        if os.environ.get("ENABLE_METRICS") == "1" and time.monotonic() - last_heartbeat >= 30:
            operations.emit({"WorkerPoll": 1}, "worker", os.environ["ENVIRONMENT"])
            last_heartbeat = time.monotonic()
        if not once():
            time.sleep(idle_seconds)
