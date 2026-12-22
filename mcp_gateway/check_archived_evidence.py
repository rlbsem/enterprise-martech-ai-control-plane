"""Verify the committed, unmodified first protocol acceptance against its exact historical source."""
import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs/evidence/mcp/first-protocol-acceptance"
COMMIT = "dad1bab177fbb2b758a3c4a2ba64ee07bc63e005"
MANIFEST_SHA = "c5ec42d1264b7642c6cae6588530845c0b08039d86d6038fe22a7feeafc3405d"


def sha(data):
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def main():
    manifest = (ARCHIVE / "manifest.json").read_bytes()
    assert sha(manifest) == MANIFEST_SHA
    recorded = json.loads(manifest)
    assert recorded["commit"] == COMMIT and recorded["github_run_id"] == "50970511465"
    assert recorded["independent_effects"] == 2 and recorded["rejected_protocol_checks"] == 22
    assert recorded["service_restart_replay"] and len(recorded["zero_effect_cases"]) == 6
    assert set(p.name for p in ARCHIVE.iterdir()) == {"manifest.json", *recorded["artifact_sha256"]}
    for name, expected in recorded["artifact_sha256"].items():
        assert sha((ARCHIVE / name).read_bytes()) == expected, name
    for path, expected in recorded["source_sha256"].items():
        original = subprocess.check_output(["git", "show", f"{COMMIT}:{path}"], cwd=ROOT)
        assert sha(original) == expected, path
    print(f"Verified archived MCP evidence: {len(recorded['artifact_sha256'])} artifact hashes, "
          f"{len(recorded['source_sha256'])} historical source hashes")


def verify_receiver_restart_archive():
    archive = ROOT / "docs/evidence/mcp/receiver-restart-acceptance"
    commit = "55ddeb3f70dabeae9c366d3d652dbddd456f5b40"
    manifest = (archive / "manifest.json").read_bytes()
    assert hashlib.sha256(manifest).hexdigest() == "9b3a01a1fc5ee4210fe34a7e3fe222623949bcdbaeda6b26331220e812c6ff6b"
    record = json.loads(manifest)
    assert record["commit"] == commit and record["github_run_id"] == "50971696289"
    assert record["independent_effects"] == 2 and record["rejected_protocol_checks"] == 23
    assert record["service_restart_replay"] and record["receiver_outage_failed_closed_and_recovered"]
    assert len(record["zero_effect_cases"]) == 6
    assert set(p.name for p in archive.iterdir()) == {"manifest.json", *record["artifact_sha256"]}
    for name, expected in record["artifact_sha256"].items():
        assert hashlib.sha256((archive / name).read_bytes()).hexdigest() == expected, name
    for path, expected in record["source_sha256"].items():
        assert sha(subprocess.check_output(["git", "show", f"{commit}:{path}"], cwd=ROOT)) == expected, path
    assert json.loads((archive / "receiver-interruption.json").read_text())["result"]["rejected"] == "backend_unavailable"
    assert json.loads((archive / "receiver-recovery.json").read_text())["same_verified_receipt_after_restart"]
    print(f"Verified receiver-restart archive: {len(record['artifact_sha256'])} exact artifact hashes, "
          f"{len(record['source_sha256'])} historical source hashes")


if __name__ == "__main__":
    main()
    verify_receiver_restart_archive()
