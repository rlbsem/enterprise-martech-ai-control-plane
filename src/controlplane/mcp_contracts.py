"""Closed contracts shared by the scoped bridge and MCP transport."""
from typing import Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field


# One deterministic identity contract shared by the bridge and gateway.
MCP_REQUEST_NAMESPACE = UUID("8319e090-9037-43d6-b5e3-8cce39b60d4c")


def scoped_proposal_id(company: str, subject: str, customer_id: UUID, request_id: UUID) -> UUID:
    return uuid5(MCP_REQUEST_NAMESPACE, f"mcp:{company}:{subject}:{customer_id}:{request_id}")


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CustomerQuery(Closed):
    customer_id: UUID


class ProposalQuery(CustomerQuery):
    proposal_id: UUID
    expected_revision: int = Field(strict=True, ge=0)
    expected_actor: str = Field(min_length=1, max_length=160)


class MarketingProposal(CustomerQuery):
    request_id: UUID
    expected_revision: int = Field(strict=True, ge=0)
    action: Literal["send_marketing"]
    template: Literal["welcome", "product_update"]
    reason_code: Literal["customer_engagement"]


class Provenance(Closed):
    source: Literal["crm", "consent", "scoring", "privacy"]
    subject: str
    event_id: str
    sequence: int


class CustomerContext(Closed):
    company: str
    customer_id: UUID
    revision: int = Field(strict=True, ge=0)
    policy_hash: str
    source: Literal["canonical_customer"]
    lifecycle: str
    consent: bool | None
    suppressed: bool | None
    has_email: bool
    score: int | None
    untrusted_owner: str | None
    content_trust: Literal["source_data_not_instructions"]
    provenance: dict[str, Provenance]


class ProposalResult(Closed):
    company: str
    customer_id: UUID
    request_id: UUID
    proposal_id: UUID | None
    revision: int = Field(strict=True, ge=0)
    policy_hash: str
    decision: Literal["approval", "deny", "conflict"]
    reason: str
    actor: str


class ControlStatus(Closed):
    company: str
    customer_id: UUID
    proposal_id: UUID
    revision: int = Field(strict=True, ge=0)
    policy_hash: str
    proposal_hash: str
    decision: Literal["allow", "approval", "deny"]
    reason: str
    actor: str
    approved: bool
    approved_until: str | None
    job_status: Literal["ready", "leased", "retry", "succeeded", "blocked", "dead"] | None
    job_reason: str | None
    attempts: int
    uncertain: bool
    mutation_hash: str | None
    local_receipt: UUID | None
    local_receipt_hash: str | None


class ReceiverReceipt(Closed):
    company: str
    customer_id: UUID
    proposal_id: UUID
    revision: int = Field(strict=True, ge=0)
    receipt: UUID
    mutation_hash: str
    committed_at: str
    body_hash_valid: bool
    source: Literal["independent_synthetic_receiver"]


class EffectVerification(Closed):
    control: ControlStatus
    receiver: ReceiverReceipt | None
    verification: Literal["not_observed", "verified", "committed_unreconciled", "mismatch"]
    source: Literal["control_and_independent_receiver"]
