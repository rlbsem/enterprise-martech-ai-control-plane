# Recorded MCP protocol acceptance

The [first passing MCP protocol CI run](https://github.com/rlbsem/enterprise-martech-ai-control-plane/actions/runs/50970511465) executed the official MCP SDK 2.4.0 against disposable Docker services and PostgreSQL. These are the original ten downloaded artifact files, not reconstructed examples.

- Source commit: [`dad1bab177fbb2b758a3c4a2ba64ee07bc63e005`](https://github.com/rlbsem/enterprise-martech-ai-control-plane/commit/dad1bab177fbb2b758a3c4a2ba64ee07bc63e005)
- Original [GitHub Actions artifact](https://github.com/rlbsem/enterprise-martech-ai-control-plane/actions/runs/50970511465/artifacts/17510274468), ZIP SHA-256: `1c4e29de60d84a0f91bf1c7d0ca312d2116934d25c0bdb7ec643e5d95803fffa`
- [Manifest with source and artifact SHA-256 bindings](first-protocol-acceptance/manifest.json)
- [Protocol initialization, discovery, typed results and 22 negative checks](first-protocol-acceptance/prepared.json)
- [Seven independent backend credential and scope probes](first-protocol-acceptance/backend-security.json)
- [Actual MCP container interruption](first-protocol-acceptance/interruption.json) and [fresh initialization with the original proposal](first-protocol-acceptance/recovery.json)
- [Separate reviewer decisions and fault injection](first-protocol-acceptance/review.json)
- [Evidence MCP result for all eight scenario cases](first-protocol-acceptance/observed.json) and [redacted wire method/status trace](first-protocol-acceptance/observed-wire.json)
- [Independent PostgreSQL verification](first-protocol-acceptance/independent-verification.json) and [redacted security records](first-protocol-acceptance/security-events.jsonl)

The receiver committed exactly two expected mutations (ordinary approval and lost-acknowledgment reconciliation), once each, with matching hashes and receipts. Six other cases had no effects. The host was deterministic, the receiver synthetic and the protocol and PostgreSQL effects real. The results are bound to the specific historical source revision above, not to later code. The subsequent opt-in entry-point change preserves the original runtime bytes required by the repository's historical preservation tests. Fresh CI runs execute and bind evidence for each subsequent source revision, including the added receiver stop/start check.

Verify the retained record without Docker:

```bash
python mcp_gateway/check_archived_evidence.py
```

Requires the original commit in Git history (full checkout). The verifier checks the archived manifest, every artifact hash and historical source hash rather than relabeling the evidence as a newer execution.
