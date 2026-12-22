"""Bind only successfully executed public synthetic evidence to the exact source checkout."""
import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "work/mcp-evidence"


def sha(path):
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def main():
    prepared = json.loads((OUT / "prepared.json").read_text())
    proof = json.loads((OUT / "independent-verification.json").read_text())
    recovered = json.loads((OUT / "recovery.json").read_text())
    assert proof["verified"] and recovered["same_proposal_after_restart"]
    assert json.loads((OUT / "receiver-interruption.json").read_text())["result"]["rejected"] == "backend_unavailable"
    assert json.loads((OUT / "receiver-recovery.json").read_text())["same_verified_receipt_after_restart"]
    correlation = json.loads((OUT / "response-correlation.json").read_text())
    isolation = json.loads((OUT / "credential-isolation.json").read_text())
    network = json.loads((OUT / "network-security.json").read_text())
    assert correlation["baseline_and_recovery_verified"] and len(correlation["rejected"]) == 19
    assert isolation["privileged_credentials_absent_from_host_and_gateways"] and isolation["generated_distinct_credentials"] == 12
    assert len(network["authorized_mcp_tcp"]) == 2 and len(network["backend_denials"]) == 3
    assert all(v["dns_denied"] and v["direct_ip_connections_denied"] for v in network["backend_denials"].values())
    files = [
        ROOT / path for path in subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True).splitlines()
        if path.startswith(("mcp_gateway/", "src/controlplane/")) or
        path in ("compose.mcp.yaml", "Dockerfile", "requirements.lock", ".github/workflows/mcp.yml")
    ]
    assert subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT).strip() == b"", \
        "Source checkout must be clean for source-bound acceptance"
    artifact_names = ["backend-security.json", "prepared.json", "interruption.json", "recovery.json", "review.json",
                      "observed.json", "observed-wire.json", "independent-verification.json", "security-events.jsonl",
                      "receiver-interruption.json", "receiver-recovery.json", "response-correlation.json",
                      "credential-isolation.json", "network-security.json"]
    record = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "github_run_id": os.getenv("GITHUB_RUN_ID"), "executed_at": datetime.now(UTC).isoformat(),
        "sdk": prepared["sdk_version"], "transport": prepared["transport"], "client": prepared["client"],
        "rejected_protocol_checks": len(prepared["rejections"]), "independent_effects": len(proof["effects"]),
        "zero_effect_cases": proof["zero_effect_cases"], "service_restart_replay": True,
        "receiver_outage_failed_closed_and_recovered": True,
        "response_correlation_rejections": len(correlation["rejected"]),
        "generated_distinct_credentials": isolation["generated_distinct_credentials"],
        "backend_direct_ip_denials": sum(v["direct_ip_connections_denied"] for v in network["backend_denials"].values()),
        "source_sha256": {p.relative_to(ROOT).as_posix(): sha(p) for p in sorted(files)},
        "artifact_sha256": {name: sha(OUT / name) for name in artifact_names},
    }
    (OUT / "manifest.json").write_text(json.dumps(record, indent=2) + "\n")
    print(json.dumps({k: v for k, v in record.items() if not k.endswith("sha256")}, indent=2))


if __name__ == "__main__":
    main()
