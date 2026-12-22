"""Adversarial *test-double* backend over real loopback HTTP, actual SDK MCP servers and client.

No access to the acceptance database, networks, or privileged credentials. Each response
is otherwise schema-valid and differs from the original correlation identifiers.
"""
import asyncio
import json
import os
import secrets
import tempfile
import time
from contextlib import asynccontextmanager, AsyncExitStack
from pathlib import Path
from uuid import uuid4

import jwt
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from controlplane.mcp_contracts import scoped_proposal_id
from mcp_gateway.client import connected, call, write
from mcp_gateway.server import build_app

BACKEND = "http://127.0.0.1:8800"
CONTROL = "http://127.0.0.1:8802/mcp"
EVIDENCE = "http://127.0.0.1:8803/mcp"
ISSUER = "https://correlation.example.test"


@asynccontextmanager
async def running(app, port):
    service = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, access_log=False,
                                           log_level="warning"))
    task = asyncio.create_task(service.serve())
    try:
        for _ in range(100):
            if service.started:
                break
            assert not task.done(), "loopback service exited"
            await asyncio.sleep(.05)
        else:
            raise AssertionError("loopback service never started")
        yield
    finally:
        service.should_exit = True
        await asyncio.wait_for(task, 10)


async def main():
    cid, rid, other, receipt_id = (uuid4() for _ in range(4))
    company, subject, actor = "company-test", "alice", "mcp:company-test:alice"
    pid = str(scoped_proposal_id(company, subject, cid, rid))
    common = {"company": company, "customer_id": str(cid)}
    proposal = {**common, "request_id": str(rid), "proposal_id": pid, "revision": 3, "policy_hash": "p",
                "decision": "approval", "reason": "approval_required", "actor": actor}
    control = {**common, "proposal_id": pid, "revision": 3, "policy_hash": "p", "proposal_hash": "q",
               "decision": "approval", "reason": "approval_required", "actor": actor, "approved": True,
               "approved_until": None, "job_status": "succeeded", "job_reason": "committed", "attempts": 1,
               "uncertain": False, "mutation_hash": "body-hash", "local_receipt": str(receipt_id),
               "local_receipt_hash": "body-hash"}
    receipt = {**common, "proposal_id": pid, "revision": 3, "receipt": str(receipt_id), "mutation_hash": "body-hash",
               "committed_at": "2026-01-01T00:00:00Z", "body_hash_valid": True,
               "source": "independent_synthetic_receiver"}
    context = {**common, "revision": 3, "policy_hash": "p", "source": "canonical_customer",
               "lifecycle": "Opportunity", "consent": True, "suppressed": False, "has_email": True,
               "score": None, "untrusted_owner": None, "content_trust": "source_data_not_instructions",
               "provenance": {}}
    responses = {"proposal": proposal, "control": control, "receipt": receipt, "context": context}
    state = {"target": None, "override": {}, "served": []}
    credentials = {name: secrets.token_hex(32) for name in ("control", "evidence", "receipt")}

    async def stub(request):
        path = request.url.path
        kind = ("receipt" if "/mcp-receipts/" in path else "proposal" if request.method == "POST"
                else "control" if "/proposals/" in path else "context")
        expected = {"receipt": "receipt", "control": "evidence", "proposal": "control", "context": "control"}[kind]
        assert request.headers["authorization"] == "Bearer " + credentials[expected]
        state["served"].append(kind)
        override = state["override"] if kind == state["target"] else {}
        return JSONResponse({**responses[kind], **override})

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key().public_bytes(serialization.Encoding.PEM,
                                               serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    def setup(kind, endpoint, scopes, directory):
        cfg = {"service": kind, "issuer": ISSUER, "audience": endpoint, "allowed_host": endpoint.split("/")[2],
               "api_url": BACKEND, "receiver_url": BACKEND if kind == "evidence" else None, "public_key": public,
               "principals": [{"subject": subject, "company": company, "client_id": "test-host",
                               "customers": [str(cid)], "scopes": scopes, "bridge_token": credentials[kind],
                               "receipt_token": credentials["receipt"] if kind == "evidence" else None}]}
        file = Path(directory) / (kind + ".json")
        file.write_text(json.dumps(cfg))
        os.environ["MCP_SERVER_CONFIG"] = str(file)
        app = build_app()
        now = int(time.time())
        token = jwt.encode({"iss": ISSUER, "sub": subject, "company": company, "aud": endpoint,
                            "scope": " ".join(scopes), "client_id": "test-host", "iat": now, "nbf": now,
                            "exp": now + 600, "jti": str(uuid4())}, private, algorithm="RS256")
        return app, token

    with tempfile.TemporaryDirectory() as directory:
        control_app, ct = setup("control", CONTROL, ["mcp:connect", "customer:read", "proposal:submit"], directory)
        evidence_app, et = setup("evidence", EVIDENCE, ["mcp:connect", "evidence:read"], directory)
        backend = Starlette(routes=[Route("/{path:path}", stub, methods=["GET", "POST"])])
        async with AsyncExitStack() as stack:
            for app, port in ((backend, 8800), (control_app, 8802), (evidence_app, 8803)):
                await stack.enter_async_context(running(app, port))
            client, _ = await stack.enter_async_context(connected(
                CONTROL, ct, ["get_customer_context", "propose_customer_engagement"]))
            ev, _ = await stack.enter_async_context(connected(EVIDENCE, et, ["get_proposal_evidence"]))
            customer_args = {"customer_id": str(cid)}
            proposal_args = {**customer_args, "request_id": str(rid), "expected_revision": 3,
                             "action": "send_marketing", "template": "welcome", "reason_code": "customer_engagement"}
            evidence_args = {**customer_args, "proposal_id": pid, "expected_revision": 3, "expected_actor": actor}
            assert (await call(client, "get_customer_context", customer_args))["customer_id"] == str(cid)
            assert (await call(client, "propose_customer_engagement", proposal_args))["proposal_id"] == pid
            assert (await call(ev, "get_proposal_evidence", evidence_args))["verification"] == "verified"
            checks = {}
            for name, tool_client, tool, args, target, override in (
                ("context_wrong_company", client, "get_customer_context", customer_args, "context", {"company": "other"}),
                ("context_wrong_customer", client, "get_customer_context", customer_args, "context", {"customer_id": str(other)}),
                ("submission_wrong_request", client, "propose_customer_engagement", proposal_args, "proposal", {"request_id": str(other)}),
                ("submission_wrong_proposal", client, "propose_customer_engagement", proposal_args, "proposal", {"proposal_id": str(other)}),
                ("submission_wrong_revision", client, "propose_customer_engagement", proposal_args, "proposal", {"revision": 4}),
                ("submission_wrong_actor", client, "propose_customer_engagement", proposal_args, "proposal", {"actor": "mcp:company-test:bob"}),
                ("submission_wrong_company", client, "propose_customer_engagement", proposal_args, "proposal", {"company": "other"}),
                ("submission_wrong_customer", client, "propose_customer_engagement", proposal_args, "proposal", {"customer_id": str(other)}),
                ("submission_missing_proposal", client, "propose_customer_engagement", proposal_args, "proposal", {"proposal_id": None}),
                ("conflict_with_proposal", client, "propose_customer_engagement", proposal_args, "proposal", {"decision": "conflict"}),
                ("status_wrong_proposal", ev, "get_proposal_evidence", evidence_args, "control", {"proposal_id": str(other)}),
                ("status_wrong_revision", ev, "get_proposal_evidence", evidence_args, "control", {"revision": 4}),
                ("status_wrong_actor", ev, "get_proposal_evidence", evidence_args, "control", {"actor": "mcp:company-test:bob"}),
                ("status_wrong_customer", ev, "get_proposal_evidence", evidence_args, "control", {"customer_id": str(other)}),
                ("status_wrong_company", ev, "get_proposal_evidence", evidence_args, "control", {"company": "other"}),
                ("receipt_wrong_proposal", ev, "get_proposal_evidence", evidence_args, "receipt", {"proposal_id": str(other)}),
                ("receipt_wrong_revision", ev, "get_proposal_evidence", evidence_args, "receipt", {"revision": 4}),
                ("receipt_wrong_customer", ev, "get_proposal_evidence", evidence_args, "receipt", {"customer_id": str(other)}),
                ("receipt_wrong_company", ev, "get_proposal_evidence", evidence_args, "receipt", {"company": "other"}),
            ):
                state.update(target=target, override=override, served=[])
                checks[name] = await call(tool_client, tool, args, "backend_correlation_failed")
                assert target in state["served"], f"fault not actually served: {name}"
                if target == "control":
                    assert "receipt" not in state["served"], "correlation failure must stop before receipt fetch"
            state.update(target=None, override={}, served=[])
            assert (await call(ev, "get_proposal_evidence", evidence_args))["verification"] == "verified"
            write("response-correlation.json", {"transport": "real MCP and real loopback HTTP; adversarial test-double backend",
                                                 "baseline_and_recovery_verified": True, "rejected": checks})
            print(f"Response correlation: {len(checks)} schema-valid inconsistent backend responses rejected; baseline and recovery verified")


if __name__ == "__main__":
    asyncio.run(main())
