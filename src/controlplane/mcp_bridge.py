"""Opt-in scoped REST bridge used only as the MCP services' downstream client.

The legacy single-tenant routes are unchanged. This bridge has its own credential
registry, no approval/operation endpoints, and checks scope before accessing data.
"""
import hashlib
import hmac
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import Field

from . import db, service
from .contracts import Proposal
from .mcp_contracts import Closed, ControlStatus, CustomerContext, MarketingProposal, ProposalResult, ReceiverReceipt, scoped_proposal_id
from .policy import POLICY_HASH, digest

logger = logging.getLogger("controlplane.mcp_bridge")
api_router = APIRouter(prefix="/mcp-bridge")
receipt_router = APIRouter(prefix="/mcp-receipts")


class Grant(Closed):
    subject: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    company: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    customers: list[UUID] = Field(min_length=1, max_length=128)
    capability: Literal["control", "evidence", "receipt"]
    token_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def actor(self):
        return f"mcp:{self.company}:{self.subject}"


def security_event(kind, grant=None):
    # Never record the token, URL, request body, customer key, or arbitrary input.
    logger.warning(json.dumps({"event": kind, "principal": grant.actor if grant else None}))


def authenticate(authorization, capability, customer_id):
    filename = os.environ.get("MCP_BRIDGE_GRANTS_FILE")
    if not filename or not authorization.startswith("Bearer ") or len(authorization) > 512:
        security_event("bridge_authentication_rejected")
        raise HTTPException(401, "authentication_required")
    try:
        grants = [Grant.model_validate(item) for item in json.loads(Path(filename).read_text())]
        owners = {}
        hashes = set()
        for grant in grants:
            if grant.token_sha256 in hashes:
                raise ValueError("duplicate credential")
            hashes.add(grant.token_sha256)
            for cid in grant.customers:
                if owners.setdefault(cid, grant.company) != grant.company:
                    raise ValueError("conflicting company membership")
    except (OSError, ValueError, TypeError):
        security_event("bridge_configuration_unavailable")
        raise HTTPException(503, "scope_registry_unavailable") from None
    supplied = hashlib.sha256(authorization[7:].encode()).hexdigest()
    grant = next((g for g in grants if hmac.compare_digest(g.token_sha256, supplied)), None)
    if grant is None:
        security_event("bridge_authentication_rejected")
        raise HTTPException(401, "authentication_required")
    if grant.capability != capability or customer_id not in grant.customers:
        security_event("bridge_scope_rejected", grant)
        raise HTTPException(403, "scope_denied")
    return grant


@api_router.get("/customers/{customer_id}", response_model=CustomerContext)
def context(customer_id: UUID, authorization: str = Header(default="")):
    grant = authenticate(authorization, "control", customer_id)
    with db.connect() as c:
        row = db.customer(c, customer_id, lock=False)
        state = row["state"]
        db.audit(c, grant.actor, "mcp_context_read", customer_id, {"revision": row["revision"]})
        return CustomerContext(
            company=grant.company, customer_id=row["id"], revision=row["revision"], policy_hash=POLICY_HASH,
            source="canonical_customer", lifecycle=state["lifecycle"], consent=state.get("consent"),
            suppressed=state.get("suppressed"), has_email=bool(state.get("email")), score=state.get("score"),
            untrusted_owner=state.get("owner"), content_trust="source_data_not_instructions",
            provenance=row["provenance"],
        )


@api_router.post("/proposals", response_model=ProposalResult)
def submit(command: MarketingProposal, authorization: str = Header(default="")):
    grant = authenticate(authorization, "control", command.customer_id)
    # Caller request IDs are scoped to principal, company and canonical customer.
    key = scoped_proposal_id(grant.company, grant.subject, command.customer_id, command.request_id)
    proposal = Proposal(
        request_id=key, customer_id=command.customer_id, expected_revision=command.expected_revision,
        action=command.action, template=command.template,
        rationale="Governed MCP customer engagement proposal; independent approval required",
    )
    result = service.propose(grant.actor, proposal)
    decision = result.get("decision", "conflict")
    return ProposalResult(
        company=grant.company, customer_id=command.customer_id, request_id=command.request_id,
        proposal_id=result.get("id"), revision=command.expected_revision, policy_hash=POLICY_HASH,
        decision=decision, reason=result.get("reason", "idempotency_conflict"), actor=grant.actor,
    )


@api_router.get("/customers/{customer_id}/proposals/{proposal_id}", response_model=ControlStatus)
def status(customer_id: UUID, proposal_id: UUID, authorization: str = Header(default="")):
    grant = authenticate(authorization, "evidence", customer_id)
    with db.connect() as c:
        p = c.execute("SELECT * FROM cp.proposals WHERE id=%s AND customer_id=%s",
                      (proposal_id, customer_id)).fetchone()
        if not p:
            raise HTTPException(404, "not_found")
        j = c.execute("SELECT * FROM cp.jobs WHERE id=%s", (proposal_id,)).fetchone() or {}
        result = j.get("remote_result") or {}
        # Read projection avoids rationale, payload, raw audit and arbitrary downstream content.
        return ControlStatus(
            company=grant.company, customer_id=p["customer_id"], proposal_id=p["id"],
            revision=p["revision"], policy_hash=p["policy_hash"], proposal_hash=p["hash"],
            decision=p["decision"], reason=p["reason"], actor=p["actor"],
            approved=bool(p["approved_by"] and p["approved_until"] > datetime.now(UTC)),
            approved_until=p["approved_until"].isoformat() if p["approved_until"] else None,
            job_status=j.get("status"), job_reason=j.get("reason"), attempts=j.get("attempts", 0),
            uncertain=j.get("uncertain", False), mutation_hash=digest(j["mutation"]) if j.get("mutation") else None,
            local_receipt=result.get("receipt"), local_receipt_hash=result.get("hash"),
        )


@receipt_router.get("/customers/{customer_id}/effects/{proposal_id}", response_model=ReceiverReceipt)
def independent_receipt(customer_id: UUID, proposal_id: UUID, authorization: str = Header(default="")):
    grant = authenticate(authorization, "receipt", customer_id)
    with db.connect(os.environ["REMOTE_DSN"]) as c:
        c.execute("SET TRANSACTION READ ONLY")
        row = c.execute("SELECT * FROM remote.effects WHERE key=%s AND body->>'customer_id'=%s",
                        (proposal_id, str(customer_id))).fetchone()
        if not row:
            raise HTTPException(404, "not_found")
        return ReceiverReceipt(
            company=grant.company, customer_id=UUID(row["body"]["customer_id"]), proposal_id=row["key"],
            revision=row["body"]["revision"], receipt=row["receipt"], mutation_hash=row["hash"], committed_at=row["committed_at"].isoformat(),
            body_hash_valid=digest(row["body"]) == row["hash"], source="independent_synthetic_receiver",
        )
