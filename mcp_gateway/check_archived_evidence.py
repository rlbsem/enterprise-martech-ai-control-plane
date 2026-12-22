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


if __name__ == "__main__":
    main()
