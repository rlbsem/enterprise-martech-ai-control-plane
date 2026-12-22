"""Scoped bridge security contracts; full protocol acceptance is a separate Docker lane."""
import hashlib
import json
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from controlplane.mcp_bridge import authenticate
from controlplane.mcp_contracts import MarketingProposal


def test_closed_proposal_contract():
    data = {"customer_id": str(uuid4()), "request_id": str(uuid4()), "expected_revision": 3,
            "action": "send_marketing", "template": "welcome", "reason_code": "customer_engagement"}
    assert MarketingProposal.model_validate(data).expected_revision == 3
    for bad in ({"expected_revision": "3"}, {"action": "set_consent"}, {"approved": True},
                {"recipient": "override@example.test"}, {"company": "override"}):
        with pytest.raises(ValidationError):
            MarketingProposal.model_validate({**data, **bad})


def test_scope_registry_fail_closed(tmp_path, monkeypatch):
    token = "synthetic-unit-bridge-token"
    cid, other = uuid4(), uuid4()
    grant = {"token_sha256": hashlib.sha256(token.encode()).hexdigest(), "subject": "alice",
             "company": "company-a", "customers": [str(cid)], "capability": "control"}
    target = tmp_path / "grants.json"
    target.write_text(json.dumps([grant]))
    monkeypatch.setenv("MCP_BRIDGE_GRANTS_FILE", str(target))
    assert authenticate("Bearer " + token, "control", cid).actor == "mcp:company-a:alice"
    for supplied, capability, customer, code in (
        ("Bearer " + token, "control", other, 403),
        ("Bearer " + token, "evidence", cid, 403),
        ("Bearer bad-token", "control", cid, 401),
    ):
        with pytest.raises(HTTPException) as exc:
            authenticate(supplied, capability, customer)
        assert exc.value.status_code == code
    target.write_text(json.dumps([grant, {**grant, "company": "company-b", "token_sha256": "a" * 64}]))
    with pytest.raises(HTTPException) as exc:
        authenticate("Bearer " + token, "control", cid)
    assert exc.value.status_code == 503
    monkeypatch.delenv("MCP_BRIDGE_GRANTS_FILE")
    with pytest.raises(HTTPException) as exc:
        authenticate("Bearer " + token, "control", cid)
    assert exc.value.status_code == 401


def test_proposal_identity_compatible_with_original_scope_and_distinct_subjects():
    from uuid import UUID, uuid5
    from controlplane.mcp_contracts import scoped_proposal_id

    customer, request = uuid4(), uuid4()
    expected = uuid5(UUID("8319e090-9037-43d6-b5e3-8cce39b60d4c"),
                     f"mcp:company-a:alice:{customer}:{request}")
    assert scoped_proposal_id("company-a", "alice", customer, request) == expected
    assert scoped_proposal_id("company-a", "bob", customer, request) != expected
    assert scoped_proposal_id("company-b", "alice", customer, request) != expected
    assert scoped_proposal_id("company-a", "alice", uuid4(), request) != expected


def test_evidence_query_requires_origin_revision_and_actor():
    from controlplane.mcp_contracts import ProposalQuery

    data = {"customer_id": str(uuid4()), "proposal_id": str(uuid4()),
            "expected_revision": 3, "expected_actor": "mcp:company-a:alice"}
    assert ProposalQuery.model_validate(data).expected_revision == 3
    for field in ("expected_revision", "expected_actor"):
        with pytest.raises(ValidationError):
            ProposalQuery.model_validate({k: v for k, v in data.items() if k != field})
    for invalid in ("3", -1, True):
        with pytest.raises(ValidationError):
            ProposalQuery.model_validate({**data, "expected_revision": invalid})
