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
secret_dir="$(mktemp -d)"
secret_file="$secret_dir/run.env"
probe="$project-host-probe"
seed="$project-fixture-seed"
compose=(docker compose --env-file "$secret_file" -p "$project" -f compose.mcp.yaml --profile acceptance)
cleanup() {
    local status=$?
    set +e
    docker rm -f "$probe" "$seed" >/dev/null 2>&1 || true
    if [[ -f "$secret_file" ]]; then
        "${compose[@]}" down --volumes --remove-orphans || status=1
        rm -f -- "$secret_file" || status=1
    fi
    rmdir -- "$secret_dir" || status=1
    return "$status"
}
trap cleanup EXIT
# No shell environment override, command-line secret, or checkout secret file.
unset MCP_ADMIN_PASSWORD MCP_APP_PASSWORD MCP_REMOTE_PASSWORD MCP_EXECUTOR_TOKEN MCP_INJECTOR_TOKEN MCP_API_TOKENS
python -m mcp_gateway.generate_credentials "$secret_file"
"${compose[@]}" build api control-mcp
# Initialize named volume ownership from the non-root fixture image before any backend mounts them.
"${compose[@]}" run --rm --no-deps --entrypoint python fixture -c 'from pathlib import Path; assert all(Path(p).is_dir() for p in ["/api-config","/remote-config","/control-config","/evidence-config","/host-config"])'
"${compose[@]}" up --no-build -d --wait api remote
"${compose[@]}" run --name "$seed" --no-deps fixture seed
"${compose[@]}" up --no-build -d --wait control-mcp evidence-mcp
"${compose[@]}" run --rm --no-deps host prepare
"${compose[@]}" stop control-mcp
"${compose[@]}" run --rm --no-deps host interruption
"${compose[@]}" up --no-build -d --wait control-mcp
"${compose[@]}" run --rm --no-deps host replay
"${compose[@]}" run --rm --no-deps fixture review
"${compose[@]}" up --no-build -d worker
# Inspect actual containers, not merely the Compose specification. Probe from a real host
# container sharing exactly the same frontend networks and mounts as the SDK client.
"${compose[@]}" run --name "$probe" --no-deps -d --entrypoint python host -c 'import time; time.sleep(600)'
ids=()
for service in postgres migrate api remote worker control-mcp evidence-mcp; do
    ids+=("$service=$("${compose[@]}" ps -aq "$service")")
done
python -m mcp_gateway.inspect_boundaries "$project" "$secret_file" "$out/credential-isolation.json" \
    "${ids[@]}" "fixture=$seed" "host=$probe"
docker rm -f "$probe" >/dev/null
"${compose[@]}" run --rm --no-deps correlation
"${compose[@]}" run --rm --no-deps host observe
"${compose[@]}" stop remote
"${compose[@]}" run --rm --no-deps host receiver-interruption
"${compose[@]}" up --no-build -d --wait remote
"${compose[@]}" run --rm --no-deps host receiver-recovery
"${compose[@]}" run --rm --no-deps fixture verify
# Security diagnostics are deliberately restricted to fixed-category JSON logs.
"${compose[@]}" logs --no-color --no-log-prefix control-mcp evidence-mcp api remote |     grep -E '^.*\{"event": "(token_rejected|tool_rejected|invalid_arguments|customer_scope_rejected|backend_denied|backend_correlation_rejected|backend_unavailable|tool_completed|bridge_authentication_rejected|bridge_scope_rejected|bridge_configuration_unavailable)"'     > "$out/security-events.jsonl"
python mcp_gateway/bind_evidence.py
