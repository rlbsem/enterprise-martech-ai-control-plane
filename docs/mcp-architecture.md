# Governed enterprise MCP architecture

This opt-in local architecture connects AI hosts to the existing authority, proposal, approval, outbox, worker and independent receipt mechanisms. It uses the official MCP Python SDK **2.4.0** (stable release, 2026-12-18; v2.4.1 was announced 2026-12-21 but its matching mcp-types wheel was unavailable in the initial CI build), pinned separately from the existing FastAPI runtime because the SDK uses newer HTTP/ASGI dependencies. See [official release](https://github.com/modelcontextprotocol/python-sdk/releases/tag/v2.4.0), [SDK authorization](https://github.com/modelcontextprotocol/python-sdk/blob/v2.4.0/docs/run/authorization.md), and [MCP specification](https://modelcontextprotocol.io/). No REST endpoint is presented as an MCP endpoint: the SDK servers and independent SDK client negotiate MCP over Streamable HTTP, while the scoped REST backend is an implementation detail.

## Architecture and authority

```mermaid
flowchart LR
  I[External issuer / synthetic signing fixture] -->|Separate audience-bound signed JWTs| H[Deterministic MCP host]
  H -->|Initialize / tools/list / tools/call| M[Control Plane MCP]
  H -->|Initialize / tools/list / tools/call| E[Evidence MCP - read only]
  M -->|Scoped control service credential| A[Existing FastAPI + scoped bridge]
  E -->|Distinct scoped read credential| A
  S[Authoritative source roles] --> A
  R[Independent human-review role] -->|Approval| A
  O[Operator role] -->|Identity and exceptions| A
  A --> P[(PostgreSQL canonical state / policy / durable proposals)]
  P --> W[Existing leased worker]
  W -->|Executor-only credential| D[Independent synthetic HTTP receiver]
  D --> Q[(Independent effects and receipts)]
  E -->|Separate receipt-read credential| D
```

```mermaid
sequenceDiagram
  participant H as MCP host
  participant M as Control MCP
  participant A as Control API
  participant P as PostgreSQL
  participant R as Independent reviewer
  participant W as Worker
  participant D as Receiver
  participant E as Evidence MCP
  H->>M: initialize, tools/list
  H->>M: get_customer_context
  M->>A: Scoped read
  A->>P: Read revision and field provenance
  H->>M: propose_customer_engagement
  M->>A: Typed proposal, scoped stable request key
  A->>P: Policy decision and immutable intent
  M-->>H: Approval required
  H->>E: Check proposal evidence
  E->>A: Read pending proposal
  E->>D: Read independent receipt
  E-->>H: No effect observed
  R->>A: Approve exact revision
  W->>P: Claim + current policy, revision, approval and consent
  W->>D: Stable idempotency key / persisted mutation
  D-->>W: Receipt (or lost acknowledgment)
  W->>D: Reconcile uncertain outcome before retry
  W->>P: Fenced completion
  H->>E: Retrieve verification
  E->>A: Read immutable intent + completion
  E->>D: Read independent receipt and recomputed body hash
  E-->>H: Verified only if hashes, key and receipts agree
```

The only admitted MCP mutation is a **proposal for marketing engagement** with a finite template and reason code. It cannot directly contact a customer, set consent, override an email, change source authority, approve itself, select a destination or requeue work. The existing policy evaluator, expiry checks, No-Regress Logic, source-event identity, transaction and worker logic are untouched.

### Scope

The original API is a trusted single-tenant interface, not a tenant-aware API. The MCP-only Compose stack uses separate opt-in composition entry points (`controlplane.mcp_api` and `controlplane.mcp_receiver`); the original API and receiver modules and their recorded runtime hashes are left byte-for-byte unchanged. This extension adds an **opt-in scoped ingress**, not general multi-tenant storage. A deployment-owned registry binds issuer subject, company and explicitly admitted canonical UUIDs. Each service checks that the requested customer is in the credential's allowlist. The API bridge independently repeats the check with a distinct, per-principal capability credential; the receiver independently checks the customer UUID as well as the effect key. The same customer UUID cannot map to different companies in a registry. The fixture admits disjoint customers in two companies and disjoint subjects within one company. There is no database RLS, company-aware source ingestion, company-aware identity resolution, or proof of cross-tenant isolation of the legacy routes. Run separate control-plane environments for tenants requiring hard isolation.

| Authority | Credential and location | Permitted capabilities |
|---|---|---|
| Agent host | Pre-issued short-lived RSA-signed access token for Control MCP | Scoped context and proposal |
| Read-only host | Separate token for Evidence MCP; read-only scope | Scoped evidence, never proposal |
| MCP services | Separate per-principal hashed registry credentials at each backend; only the exact service token stored in each server config | Context/proposal or status/receipt projection |
| Reviewer | Existing approver credential, only in isolated fixture | Independent decision on current revision |
| Operator/source | Existing API role credentials, outside MCP processes | Reviewed linking, authority and exception decisions |
| Executor | Existing worker executor credential and application SQL login | Governed dispatch, reconciliation |
| Migration | Dedicated local administrator, only bootstrap | Create schema and roles |

Each JWT verifies RS256, issuer, exact single resource audience, expiry, not-before, issued-at, subject, client and company assignment. Scope cannot exceed configured grants. SDK authentication gates HTTP requests and publishes Protected Resource Metadata. Origin and Host validation are enabled; body size is bounded. The deterministic issuer signs once in the seed process; only the public key is in service configuration. This is a synthetic, pre-issued-token resource-server acceptance, not an interactive OAuth authorization server, federation, SSO or externally exposed service. Real deployment requires enterprise OAuth/OIDC integration, HTTPS, revocation and secret rotation, secure network policies, rate limits, and tenant-specific scope lifecycle. The disposable Compose stack publishes no ports. Five internal networks separate the two MCP frontend interfaces, control backend, receiver backend, and database. The SDK host joins only the two frontend networks; the control gateway cannot directly reach the receiver or database. The trusted fixture joins backend networks but not the frontends. API role, admin, application, receiver, executor and injector credentials are generated per run using 256-bit random values, injected only into the containers that require them. The temporary dotenv file is created with mode 0600 outside the checkout and removed after teardown. Docker administrators can inspect container environments; these are disposable acceptance credentials, not a production secret-management solution.

```mermaid
flowchart LR
  H[SDK host] -->|Control frontend| C[Control MCP]
  H -->|Evidence frontend| E[Evidence MCP]
  C -->|Control backend| A[Scoped API]
  E -->|Control backend| A
  E -->|Receiver backend| D[Independent receiver]
  F[Trusted fixture] -->|Backend only| A
  F -->|Backend only| D
  A -->|Data network| P[(PostgreSQL)]
  D -->|Data network| P
  W[Worker] -->|Data network| P
  W -->|Receiver backend| D
```

Actual Docker inspection checks memberships, internal networks, published ports, restricted mounts and exact credential placement; a frontend-only probe verifies both MCP listeners are reachable and the API, receiver and PostgreSQL cannot be accessed by service name or any of their direct container IPs. This verifies the disposable Docker topology, not protection against a compromised Docker daemon, privileged host administrator or exploited gateway process. The backend API still uses role-separated endpoints; the gateways' backend credentials remain limited to their narrow capabilities.

### Evidence interpretation

The Evidence MCP server has no command, operator, approval, database or executor credential. It reads a narrow control-state projection and a separate receiver projection. The latter queries the independently committed receiver table, recomputes the body hash, and returns only its identity, revision, receipt, hash and commit time. `verified` requires the exact proposal/customer/revision, mutation hash, receipt identity, stored receipt hash, succeeded state and no unresolved uncertainty. `committed_unreconciled` distinguishes an independent effect from a locally unresolved outcome; `not_observed` is a point-in-time absence, not proof that a future effect cannot occur. The gateway recomputes the scoped proposal ID from the authenticated company/subject, canonical customer and originating request ID, and checks request ID, actor and expected revision in submission responses. Evidence queries include the originating proposal ID, expected actor and expected revision, which are correlation inputs, not additional authorization grants. Control status must match those inputs; the receiver's customer, effect key and committed body revision must also match. A mismatched identifier returns only a redacted `backend_correlation_failed` error without structured data; control mismatch stops before receipt retrieval. A receipt/hash inconsistency with matching identifiers remains explicitly `mismatch`. Mismatched data is never reported as verified. Dependency failure returns a tool error, not a success assertion. The fixture's separate SQL read compares the complete effect keyset and body against the deterministic expectations. The receiver is a synthetic contract with real PostgreSQL effects, not live CRM or messaging.

## Threat model

| Threat | Control | Acceptance / residual risk |
|---|---|---|
| Wrong audience, issuer, expired or forged bearer | SDK token verifier, strict JWT claim validation and scope map | Real HTTP rejection before initialization; no live IdP or token revocation endpoint |
| Host reaching privileged services | Separate frontend, backend and data networks; no published ports; runtime mount/credential inspection | Actual DNS and direct-IP denials from frontend; Docker administrator remains trusted |
| Inconsistent backend response | Deterministic scoped proposal key and explicit originating request, actor, customer, revision and receipt correlation | Actual SDK calls to a separately isolated adversarial HTTP test double reject 19 well-shaped inconsistent responses without structured data |
| Confused deputy / token passthrough | Separate opaque backend credentials, finite route mapping, fixed origin, no redirects | Backend credential cannot use legacy agent, approval, or executor routes |
| Cross-company or same-company subject disclosure | Two scope checks, customer+proposal lookup, receiver customer key constraint | Explicit admission registry, not RLS; trusted administrator can change scope |
| Unauthorized tool / malformed inputs | Scope-filtered discovery and invocation authorization; closed Pydantic schemas | Actual rejected tool calls; no generic resource, write, URL, script or free-form query |
| Prompt injection in source content | Owner explicitly marked as untrusted; no template/tool/permission selection from natural language; no arbitrary rationale or recipient | Deterministic host plus malicious CRM owner test. A production LLM host still needs separate prompt-injection evaluation and UI isolation. |
| Replay / changed payload | Stable principal/company/customer-scoped key and existing proposal hash comparison | Duplicate same input returns original; changed payload conflicts, no new effect |
| Stale customer or permission | Existing revision, immutable policy, consent, suppression and approval checks | Denials and worker blocks after revision or consent changes; documented in-flight authorization-to-effect gap remains |
| Lost acknowledgment / downstream failure | Existing durable intent, uncertain-result lookup, bounded retries and idempotent independent receiver | Injected HTTP timeout after commit and persistent 500s; separate real receiver stop/start forces Evidence MCP to fail closed and then verify the same receipt; exact SQL effect comparison |
| Service restart | Stateless Streamable HTTP; reinitialize; stable request key; durable state outside MCP | Real container stop/start and replay, no reliance on MCP memory |
| Credential/PII exposure | Redacted categories and scoped structured projections; no email/phone output; no bearer in records | Synthetic IDs and source identities are retained; business log protection and external issuer/secret lifecycle remain deployment concerns |

## Reproduce

From a clean checkout with Docker Compose v2 and Python 3.12 on the host:

```bash
bash mcp_gateway/run_acceptance.sh
```

The script builds both pinned images, provisions only disposable local containers, runs protocol and security checks, stops and restarts the Control MCP service, applies independent approvals and fault plans, runs the actual worker, then verifies effects via a separate SQL read. It writes source-bound JSON evidence to `work/mcp-evidence/` and tears down its uniquely named project and volumes. Existing output is never overwritten. Privileged credential material exists only in a private temporary dotenv file and necessary disposable container environments; scoped gateway credentials are in ephemeral named volumes. No credential values are emitted in artifacts. The first passing protocol, subsequent receiver-restart and final hardened runs are permanently archived with their original source and artifact hashes in [recorded MCP evidence](evidence/mcp/README.md); the archives are independently checked before each fresh run. The new [MCP CI workflow](../.github/workflows/mcp.yml) uploads the execution artifacts. The existing PostgreSQL governance, recovery, container and infrastructure workflows remain unchanged.

### Executable tools

- `get_customer_context`: revision, source identity, field-level provenance, consent, suppression, lifecycle and redacted customer context.
- `propose_customer_engagement`: bounded typed action, fixed rationale, stable scoped request ID and approval/denial decision.
- `get_proposal_evidence`: independent receiver verification and control state including policy/proposal/mutation hashes, approval and queue status. Requires customer, proposal ID, expected revision and expected originating actor.

The SDK owns HTTP protocol framing, initialization and tool listing. The acceptance client uses the real SDK's legacy-initialize mode (supported by stable v2), records HTTP status/method and JSON-RPC method names without headers or arbitrary bodies, validates structured results, and runs without model inference. Actual LLM behavior is not claimed. The response-correlation negative lane uses the real SDK against deliberately inconsistent schema-valid responses from a loopback-only HTTP test double in a network-disabled container; it is not a substitute for the independently verified real receiver execution.
