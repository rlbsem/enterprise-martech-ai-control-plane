"""Resolve old workload source bindings without relabeling old runs as new code."""

import hashlib
import json


def historical_source(root, name):
    for folder in ("prior-runtime", "diagnostic-source-archive"):
        manifest = json.loads((root / "docs/evidence/cloud-recovery" / folder / "manifest.json").read_bytes())
        assert manifest["source_revision"] == "0f934d6b14f2cb23fc88f4c33a65ba3034133847"
        entry = manifest["files"].get(name)
        if entry:
            raw = (root / entry["path"]).read_bytes()
            assert hashlib.sha256(raw).hexdigest() == entry["sha256"], name
            return raw
    # The recorded arrival review used these exact pre-observability/pre-handoff
    # runtime files at b176cf3be3d8f606f0c6729bfc7e37878318a9a3. Keep shallow
    # checkouts verifiable without relabeling historical runs as current code.
    arrival_archives = {
        "src/controlplane/capacity.py": (
            "tests/fixtures/arrival-review/capacity.py",
            "cf863c9be399c0d5b3b5687fbd0dd5131800338fc6c35b68d80bfad702221f4f",
        ),
        "src/controlplane/api.py": (
            "tests/fixtures/arrival-review/api.py",
            "9bb26860a9b153107658742446609a90e3b0fc70d99d881e028805a774162467",
        ),
        "src/controlplane/mock.py": (
            "tests/fixtures/arrival-review/mock.py",
            "8afec61fff9028e2bc0fa230c423da81ce19c6a2531270e31f4b382d855f216c",
        ),
    }
    if name in arrival_archives:
        rel_path, expected_sha = arrival_archives[name]
        archive = (root / rel_path).read_bytes()
        assert hashlib.sha256(archive).hexdigest() == expected_sha, name
        return archive
    # The Ohio deployment configuration changes the live release manifest validator.
    # Historical dependency-isolation workloads must still resolve the exact
    # original release.py bytes captured at their source revision, not current
    # code. The stored SHA-256 comes from the preserved original run record.
    if name == "src/controlplane/release.py":
        archive = (root / "docs/evidence/dependency-isolation/arrival-review/source/release.py").read_bytes()
        assert hashlib.sha256(archive).hexdigest() == (
            "1dfd2b86c27e119c3a655c0286eeed43af0825f64c60eaf24690e0306c1a2e84"
        ), name
        return archive
    return (root / name).read_bytes()
