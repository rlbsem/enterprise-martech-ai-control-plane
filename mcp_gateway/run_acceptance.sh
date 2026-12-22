#!/usr/bin/env bash
# Run only disposable local Docker services. No cloud credentials or live systems.
set -euo pipefail
cd "$(dirname "$0")/.."
out=work/mcp-evidence
if [[ -e "$out" ]]; then
    echo "Move the previous work/mcp-evidence directory before running a fresh acceptance." >&2
    exit 1
fi
mkdir -p "$out"
# Only this new, disposable evidence directory is writable by the non-root containers.
chmod a+rwx "$out"
project="mcp-acceptance-${GITHUB_RUN_ID:-$(date +%s)}-${GITHUB_RUN_ATTEMPT:-1}-$$"
compose=(docker compose -p "$project" -f compose.mcp.yaml --profile acceptance)
cleanup() { "${compose[@]}" down --volumes --remove-orphans; }
trap cleanup EXIT
"${compose[@]}" build api control-mcp
# Initialize named volume ownership from the non-root fixture image before any backend mounts them.
"${compose[@]}" run --rm --no-deps --entrypoint python fixture -c 'from pathlib import Path; assert all(Path(p).is_dir() for p in ["/api-config","/remote-config","/control-config","/evidence-config","/host-config"])'
"${compose[@]}" up --no-build -d --wait api remote
"${compose[@]}" run --rm --no-deps fixture seed
"${compose[@]}" up --no-build -d --wait control-mcp evidence-mcp
"${compose[@]}" run --rm --no-deps host prepare
"${compose[@]}" stop control-mcp
"${compose[@]}" run --rm --no-deps host interruption
"${compose[@]}" up --no-build -d --wait control-mcp
"${compose[@]}" run --rm --no-deps host replay
"${compose[@]}" run --rm --no-deps fixture review
"${compose[@]}" up --no-build -d worker
"${compose[@]}" run --rm --no-deps host observe
"${compose[@]}" stop remote
"${compose[@]}" run --rm --no-deps host receiver-interruption
"${compose[@]}" up --no-build -d --wait remote
"${compose[@]}" run --rm --no-deps host receiver-recovery
"${compose[@]}" run --rm --no-deps fixture verify
# Security diagnostics are deliberately restricted to fixed-category JSON logs.
"${compose[@]}" logs --no-color --no-log-prefix control-mcp evidence-mcp api remote |     grep -E '^.*\{"event": "(token_rejected|tool_rejected|invalid_arguments|customer_scope_rejected|backend_denied|backend_unavailable|tool_completed|bridge_authentication_rejected|bridge_scope_rejected|bridge_configuration_unavailable)"'     > "$out/security-events.jsonl"
python mcp_gateway/bind_evidence.py
