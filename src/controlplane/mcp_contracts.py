"""Closed contracts shared by the scoped bridge and MCP transport."""
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CustomerQuery(Closed):
    customer_id: UUID


class ProposalQuery(CustomerQuery):
    proposal_id: UUID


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
    revision: int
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
    revision: int
    policy_hash: str
    decision: Literal["approval", "deny", "conflict"]
    reason: str
    actor: str


class ControlStatus(Closed):
    company: str
    customer_id: UUID
    proposal_id: UUID
    revision: int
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
