"""Role-separated API. Cloud tasks load scoped service credentials from Secrets Manager."""

import json
import os
import secrets
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from opentelemetry.trace import SpanKind

from . import db, observability, operations, service
from .contracts import Approval, Link, Proposal, Resolution, SourceEvent


def principal(authorization: str = Header(default="")):
    configured = json.loads(os.environ["API_TOKENS"])
    supplied = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
    for actor, token in configured.items():
        if token and secrets.compare_digest(supplied, token):
            return actor
    raise HTTPException(401, "authentication_required")


def require(*roles):
    def check(actor=Depends(principal)):
        if actor not in roles:
            raise HTTPException(403, "role_not_allowed")
        return actor
    return check


@asynccontextmanager
async def lifespan(app):
    tokens = json.loads(os.environ["API_TOKENS"])
    expected = {"crm", "consent", "scoring", "privacy", "agent", "approver", "operator"}
    if (set(tokens) != expected or any(not isinstance(v, str) or len(v) < 12 for v in tokens.values())
            or len(set(tokens.values())) != len(tokens)):
        raise RuntimeError("Configure distinct role credentials of at least 12 characters for every API role")
    yield


app = FastAPI(title="Enterprise customer control plane", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def observe_errors(request, call_next):
    parent_ctx = observability.extract_trace_context(request.headers)
    route_path = request.url.path
    with observability.traced(
        f"controlplane.api {request.method}",
        kind=SpanKind.SERVER,
        parent_context=parent_ctx,
        attributes={
            "cp.service": "api",
            "cp.http.method": request.method,
            "cp.http.route": route_path,
        },
        tracer_name="controlplane.api",
    ) as span:
        try:
            response = await call_next(request)
        except Exception:
            observability.set_safe_attributes(span, {"cp.http.status_code": 503, "cp.reason": "dependency_unavailable"})
            if os.environ.get("ENABLE_METRICS") == "1":
                operations.emit({"ApiError": 1}, "api", os.environ["ENVIRONMENT"])
            # Never send DSNs, SQL payloads or authentication material to runtime logs.
            return JSONResponse(status_code=503, content={"error": "dependency_unavailable"})
        observability.set_safe_attributes(span, {"cp.http.status_code": response.status_code})
        tp = observability.current_traceparent()
        if tp:
            response.headers["traceparent"] = tp
        if response.status_code >= 500 and os.environ.get("ENABLE_METRICS") == "1":
            operations.emit({"ApiError": 1}, "api", os.environ["ENVIRONMENT"])
        return response


@app.exception_handler(ValueError)
async def value_error(request, exc):
    return JSONResponse(status_code=409, content={"error": str(exc)})


@app.exception_handler(LookupError)
async def missing(request, exc):
    return JSONResponse(status_code=404, content={"error": str(exc)})


@app.exception_handler(RequestValidationError)
async def invalid(request: Request, exc):
    # Persist only locations/types, not arbitrary rejected input or authentication headers.
    try:
        actor = principal(request.headers.get("authorization", ""))
    except HTTPException:
        return JSONResponse(status_code=401, content={"error": "authentication_required"})
    errors = [{"loc": list(e["loc"]), "type": e["type"]} for e in exc.errors()]
    with db.connect() as c:
        eid = db.exception(c, "invalid_contract", request.url.path, {"errors": errors})
        db.audit(c, actor, "invalid_contract", request.url.path, {"exception_id": eid, "errors": errors})
    return JSONResponse(status_code=422, content={"error": "invalid_contract", "exception_id": eid})


@app.get("/health")
def health():
    with db.connect() as c:
        c.execute("SELECT 1 FROM cp.policies LIMIT 1")
    return {"status": "ready"}


@app.post("/events")
def ingest(event: SourceEvent, actor=Depends(require("crm", "consent", "scoring", "privacy"))):
    return service.ingest(actor, event)


@app.post("/identity-links")
def link(command: Link, actor=Depends(require("operator"))):
    return service.link(actor, command)


@app.get("/customers/{customer_id}")
def customer(customer_id: UUID, actor=Depends(require("agent", "operator", "approver"))):
    with db.connect() as c:
        return db.customer(c, customer_id, lock=False)


@app.post("/proposals")
def propose(command: Proposal, actor=Depends(require("agent"))):
    return service.propose(actor, command)


@app.post("/proposals/{proposal_id}/approve")
def approve(proposal_id: UUID, command: Approval, actor=Depends(require("approver"))):
    return service.approve(actor, proposal_id, command)


@app.get("/proposals/{proposal_id}")
def proposal(proposal_id: UUID, actor=Depends(require("agent", "operator", "approver"))):
    with db.connect() as c:
        p = c.execute("SELECT * FROM cp.proposals WHERE id=%s", (proposal_id,)).fetchone()
        if not p:
            raise LookupError("proposal_not_found")
        p["job"] = c.execute("SELECT * FROM cp.jobs WHERE id=%s", (proposal_id,)).fetchone()
        return p


@app.get("/exceptions")
def exceptions(after: int = 0, actor=Depends(require("operator"))):
    with db.connect() as c:
        return c.execute("SELECT * FROM cp.exceptions WHERE id>%s ORDER BY id LIMIT 100", (after,)).fetchall()


@app.post("/exceptions/{exception_id}/resolve")
def resolve(exception_id: int, command: Resolution, actor=Depends(require("operator"))):
    return service.resolve(actor, exception_id, command)


@app.get("/audit")
def audit(after: int = 0, actor=Depends(require("operator"))):
    with db.connect() as c:
        return c.execute("SELECT * FROM cp.audit WHERE id>%s ORDER BY id LIMIT 100", (after,)).fetchall()
