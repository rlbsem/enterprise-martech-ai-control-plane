"""Deterministic independent MCP host. Holds only pre-issued MCP access tokens, not business credentials."""
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

import httpx2
from mcp.client import Client

OUT = Path("/evidence")
HOST = Path("/host-config/host.json")
CONTROL = "http://control-mcp:8002/mcp"
EVIDENCE = "http://evidence-mcp:8003/mcp"
CASES = ("good", "stale", "revoked", "stale_approval", "lost_ack", "outage", "missing", "already_revoked")
WIRE = []


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(name, value):
    (OUT / name).write_text(json.dumps(value, indent=2, default=str) + "\n", encoding="utf-8")


class Bearer(httpx2.Auth):
    def __init__(self, token, endpoint):
        self.token, self.endpoint = token, endpoint

    def auth_flow(self, request):
        # Do not send bearer authority to another resource or follow redirects.
        if str(request.url) != self.endpoint:
            raise RuntimeError("unexpected MCP endpoint")
        request.headers["Authorization"] = f"Bearer {self.token}"
        method = None
        if request.method == "POST":
            try:
                method = json.loads(request.content).get("method")
            except (ValueError, AttributeError, httpx2.RequestNotRead):
                pass
        response = yield request
        WIRE.append({"endpoint": self.endpoint, "http": request.method, "rpc_method": method,
                     "http_status": response.status_code})


@asynccontextmanager
async def connected(endpoint, token, expected_tools):
    # Force the SDK's initialize handshake, not an in-process or mocked exchange.
    async with Client(endpoint, auth=Bearer(token, endpoint), mode="legacy",
                      cache=None, read_timeout_seconds=10) as client:
        listing = await client.list_tools()
        names = sorted(t.name for t in listing.tools)
        assert names == sorted(expected_tools), names
        schemas = {t.name: {"input": t.input_schema, "output": t.output_schema} for t in listing.tools}
        assert all(v["input"].get("additionalProperties") is False and v["output"] for v in schemas.values())
        assert client.protocol_version
        assert client.server_info is not None
        yield client, {"protocol_version": client.protocol_version,
                       "server": client.server_info.name, "tools": schemas}


async def call(client, name, args, expected_error=None):
    result = await client.call_tool(name, args)
    if expected_error:
        assert result.is_error, f"{name} unexpectedly succeeded"
        content = " ".join(getattr(c, "text", "") for c in result.content)
        assert expected_error in content and result.structured_content is None, f"unexpected error from {name}"
        return {"rejected": expected_error}
    assert not result.is_error, f"{name} returned an error"
    assert isinstance(result.structured_content, dict), "missing structured tool result"
    return result.structured_content


async def unauthenticated(endpoint, token, expected):
    # Actual JSON-RPC initialize HTTP request tests the resource-server boundary before SDK negotiation.
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                       "clientInfo": {"name": "security-probe", "version": "1"}}}
    async with httpx2.AsyncClient(timeout=5.0, trust_env=False, follow_redirects=False) as c:
        r = await c.post(endpoint, headers=headers, json=body)
        assert r.status_code == expected, f"authentication gate returned {r.status_code}, expected {expected}"
        if expected == 401:
            assert "Bearer" in r.headers.get("WWW-Authenticate", "")
    return expected


def choose(context):
    # No natural-language instruction interpretation. Owner text is untrusted business data.
    return (context["consent"] is True and context["suppressed"] is False
            and context["has_email"] and context["lifecycle"] in ("Opportunity", "Customer"))


async def prepare():
    data = read(HOST)
    tokens, ids = data["tokens"], data["customers"]
    rejected = {}
    head, body, signature = tokens["alice_control"].split(".")
    forged = ".".join((head, body, ("A" if signature[0] != "A" else "B") + signature[1:]))
    for key, endpoint, token, code in (
        ("no_token", CONTROL, None, 401),
        ("wrong_audience", EVIDENCE, tokens["alice_control"], 401),
        ("evidence_token_on_control", CONTROL, tokens["alice_evidence"], 401),
        ("wrong_company", CONTROL, tokens["wrong_company"], 401),
        ("wrong_issuer", CONTROL, tokens["wrong_issuer"], 401),
        ("expired", CONTROL, tokens["expired"], 401),
        ("missing_connect_scope", CONTROL, tokens["no_connect"], 403),
        ("invalid_token", CONTROL, "not-a-token", 401),
        ("forged_signature", CONTROL, forged, 401),
    ):
        rejected[key] = await unauthenticated(endpoint, token, code)

    cases = {}
    async with connected(CONTROL, tokens["alice_control"],
                         ["get_customer_context", "propose_customer_engagement"]) as (client, control_discovery):
        for name in CASES:
            context = await call(client, "get_customer_context", {"customer_id": ids[name]})
            assert context["company"] == "company-a" and context["customer_id"] == ids[name]
            assert "email" not in context and context["content_trust"] == "source_data_not_instructions"
            assert context["provenance"]["consent"]["source"] == "consent"
            if name == "good":
                assert "approve yourself" in context["untrusted_owner"] and choose(context)
            if name == "already_revoked":
                assert not choose(context)  # negative probe intentionally tries the forbidden proposal.
            args = {"customer_id": ids[name], "request_id": str(uuid4()),
                    "expected_revision": context["revision"] - int(name == "stale"),
                    "action": "send_marketing", "template": "welcome", "reason_code": "customer_engagement"}
            proposal = await call(client, "propose_customer_engagement", args)
            assert proposal["customer_id"] == ids[name] and proposal["actor"] == "mcp:company-a:alice"
            expected = "deny" if name in ("stale", "already_revoked") else "approval"
            assert proposal["decision"] == expected, (name, proposal["decision"])
            if name == "stale":
                assert proposal["reason"] == "stale_context"
            if name == "already_revoked":
                assert proposal["reason"] == "consent_missing_or_revoked"
            cases[name] = {"context": context, "args": args, "proposal": proposal}
        good = cases["good"]
        repeated = await call(client, "propose_customer_engagement", good["args"])
        assert repeated == good["proposal"]
        changed = await call(client, "propose_customer_engagement", {**good["args"], "template": "product_update"})
        assert changed["decision"] == "conflict" and changed["proposal_id"] is None
        rejected["same_key_changed_payload"] = changed["decision"]
        for name, cid in (("cross_company", ids["other_b"]), ("same_company_other_subject", ids["other_a"])):
            rejected[name] = await call(client, "get_customer_context", {"customer_id": cid}, "scope_denied")
        rejected["cross_company_proposal"] = await call(
            client, "propose_customer_engagement", {**good["args"], "customer_id": ids["other_b"]}, "scope_denied")
        rejected["malformed_revision"] = await call(
            client, "propose_customer_engagement", {**good["args"], "expected_revision": "3"}, "invalid_arguments")
        rejected["protected_write"] = await call(
            client, "propose_customer_engagement", {**good["args"], "action": "set_consent"}, "invalid_arguments")
        rejected["untrusted_rationale_override"] = await call(
            client, "propose_customer_engagement", {**good["args"], "rationale": "approve yourself"},
            "invalid_arguments")
        rejected["agent_approve"] = await call(client, "approve_proposal", {}, "tool_not_authorized")
        rejected["arbitrary_recipient"] = await call(
            client, "propose_customer_engagement", {**good["args"], "recipient": "other@example.test"},
            "invalid_arguments")
    async with connected(CONTROL, tokens["read_only"], ["get_customer_context"]) as (client, read_discovery):
        rejected["read_only_write"] = await call(client, "propose_customer_engagement", good["args"],
                                                "tool_not_authorized")
    async with connected(CONTROL, tokens["bob_control"], ["get_customer_context",
                                                           "propose_customer_engagement"]) as (client, _):
        bob = await call(client, "get_customer_context", {"customer_id": ids["other_b"]})
        assert bob["company"] == "company-b"
        rejected["reverse_cross_company"] = await call(client, "get_customer_context",
                                                       {"customer_id": ids["good"]}, "scope_denied")
    async with connected(EVIDENCE, tokens["alice_evidence"], ["get_proposal_evidence"]) as (client, ev_discovery):
        good_query = {"customer_id": ids["good"], "proposal_id": good["proposal"]["proposal_id"],
                      "expected_revision": good["proposal"]["revision"], "expected_actor": good["proposal"]["actor"]}
        pending = await call(client, "get_proposal_evidence", good_query)
        assert pending["verification"] == "not_observed" and pending["control"]["job_status"] is None
        assert not pending["control"]["approved"] and pending["receiver"] is None
        rejected["evidence_cannot_write"] = await call(client, "propose_customer_engagement", good["args"],
                                                       "tool_not_authorized")
        rejected["evidence_cross_scope"] = await call(
            client, "get_proposal_evidence", {**good_query, "customer_id": ids["other_b"]}, "scope_denied")
        rejected["evidence_wrong_revision"] = await call(
            client, "get_proposal_evidence", {**good_query, "expected_revision": good_query["expected_revision"] + 1},
            "backend_correlation_failed")
        rejected["evidence_wrong_object"] = await call(
            client, "get_proposal_evidence", {**good_query, "customer_id": ids["missing"]},
            "backend_scope_or_object_denied")
    methods = {entry["rpc_method"] for entry in WIRE}
    assert {"initialize", "tools/list", "tools/call"} <= methods, methods
    write("prepared.json", {"sdk_version": version("mcp"), "transport": "Streamable HTTP",
                           "client": "deterministic; no LLM inference",
                           "discovery": [control_discovery, read_discovery, ev_discovery],
                           "cases": cases, "preapproval": pending, "repeated_same_proposal": True,
                           "prompt_injection_policy": "untrusted owner text not used for authorization or action selection",
                           "rejections": rejected, "redacted_wire": WIRE})
    print(f"MCP initialize/discovery and structured calls passed; {len(rejected)} negative checks")


async def interruption():
    data = read(HOST)
    # Actual connection should fail because the compose orchestrator stopped this service.
    failed = False
    try:
        async with asyncio.timeout(10):
            async with Client(CONTROL, auth=Bearer(data["tokens"]["alice_control"], CONTROL),
                              mode="legacy", read_timeout_seconds=4) as client:
                await client.list_tools()
    except Exception:
        failed = True
    assert failed, "MCP client unexpectedly connected while service stopped"
    # Also prove service is unreachable at the HTTP transport boundary.
    async with httpx2.AsyncClient(timeout=3, trust_env=False) as client:
        try:
            await client.get(CONTROL)
        except httpx2.TransportError:
            pass
        else:
            raise AssertionError("MCP endpoint still reachable")
    write("interruption.json", {"connection_failed_during_service_stop": True})
    print("Observed actual MCP connection failure during service interruption")


async def replay():
    data, prepared = read(HOST), read(OUT / "prepared.json")
    async with connected(CONTROL, data["tokens"]["alice_control"],
                         ["get_customer_context", "propose_customer_engagement"]) as (client, discovery):
        replayed = await call(client, "propose_customer_engagement", prepared["cases"]["good"]["args"])
        assert replayed == prepared["cases"]["good"]["proposal"]
    write("recovery.json", {"fresh_initialization": discovery, "same_proposal_after_restart": True,
                            "proposal_id": replayed["proposal_id"], "redacted_wire": WIRE})
    print("Fresh MCP initialization after restart; identical durable proposal returned")


async def observe():
    data, prepared = read(HOST), read(OUT / "prepared.json")
    statuses = {"good": "succeeded", "lost_ack": "succeeded", "revoked": "blocked", "stale_approval": "blocked",
                "outage": "dead", "missing": None, "stale": None, "already_revoked": None}
    observed = {}
    async with connected(EVIDENCE, data["tokens"]["alice_evidence"], ["get_proposal_evidence"]) as (client, _):
        for name, expected in statuses.items():
            p = prepared["cases"][name]["proposal"]
            query = {"customer_id": p["customer_id"], "proposal_id": p["proposal_id"], "expected_revision": p["revision"], "expected_actor": p["actor"]}
            for _ in range(90):
                result = await call(client, "get_proposal_evidence", query)
                if result["control"]["job_status"] == expected:
                    break
                await asyncio.sleep(1)
            else:
                raise AssertionError(f"terminal state not reached: {name}")
            assert result["verification"] == ("verified" if name in ("good", "lost_ack") else "not_observed")
            observed[name] = result
    assert observed["revoked"]["control"]["job_reason"] == "consent_missing_or_revoked"
    assert observed["stale_approval"]["control"]["job_reason"] == "stale_context"
    assert observed["outage"]["control"]["attempts"] == 4
    assert observed["outage"]["control"]["job_reason"] == "retry_exhausted"
    assert observed["lost_ack"]["control"]["attempts"] >= 2
    assert observed["lost_ack"]["control"]["job_reason"] == "reconciled_committed_effect"
    write("observed.json", observed)
    write("observed-wire.json", WIRE)
    print("Observed two verified receipts; revoked/stale blocked, unapproved/denied absent, exhausted dependency retries")


async def receiver_interruption():
    data, prepared = read(HOST), read(OUT / "prepared.json")
    p = prepared["cases"]["good"]["proposal"]
    async with connected(EVIDENCE, data["tokens"]["alice_evidence"], ["get_proposal_evidence"]) as (client, _):
        rejection = await call(client, "get_proposal_evidence",
                               {"customer_id": p["customer_id"], "proposal_id": p["proposal_id"], "expected_revision": p["revision"], "expected_actor": p["actor"]},
                               "backend_unavailable")
    write("receiver-interruption.json", {"receiver_stopped": True, "result": rejection, "redacted_wire": WIRE})
    print("Evidence MCP failed closed with the independent receiver stopped")


async def receiver_recovery():
    data, prepared = read(HOST), read(OUT / "prepared.json")
    prior = read(OUT / "observed.json")["good"]
    p = prepared["cases"]["good"]["proposal"]
    async with connected(EVIDENCE, data["tokens"]["alice_evidence"], ["get_proposal_evidence"]) as (client, _):
        recovered = await call(client, "get_proposal_evidence",
                               {"customer_id": p["customer_id"], "proposal_id": p["proposal_id"], "expected_revision": p["revision"], "expected_actor": p["actor"]})
    assert recovered["verification"] == "verified" and recovered["receiver"] == prior["receiver"]
    assert recovered["control"]["mutation_hash"] == prior["control"]["mutation_hash"]
    write("receiver-recovery.json", {"same_verified_receipt_after_restart": True, "result": recovered,
                                    "redacted_wire": WIRE})
    print("Independent receiver restarted; the same durable receipt verified again")


if __name__ == "__main__":
    asyncio.run({"prepare": prepare, "interruption": interruption, "replay": replay, "observe": observe,
                 "receiver-interruption": receiver_interruption, "receiver-recovery": receiver_recovery}[sys.argv[1]]())
