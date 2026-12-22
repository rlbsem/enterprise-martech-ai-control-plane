"""Trusted runner's independent Docker inspection; never emit credential values or raw inspect output."""
import json
import re
import subprocess
import sys
from pathlib import Path

from mcp_gateway.generate_credentials import KEYS, ROLES

NETWORKS = {
    "postgres": {"data"}, "migrate": {"data"}, "api": {"control_backend", "data"},
    "remote": {"receiver_backend", "data"}, "worker": {"receiver_backend", "data"},
    "control-mcp": {"control_frontend", "control_backend"},
    "evidence-mcp": {"evidence_frontend", "control_backend", "receiver_backend"},
    "fixture": {"control_backend", "receiver_backend", "data"},
    "host": {"control_frontend", "evidence_frontend"},
}
ROLE_HOLDERS = {"api", "fixture"}
HOLDERS = {
    "MCP_ADMIN_PASSWORD": {"postgres", "migrate"}, "MCP_APP_PASSWORD": {"migrate", "api", "worker"},
    "MCP_REMOTE_PASSWORD": {"migrate", "remote", "fixture"}, "MCP_EXECUTOR_TOKEN": {"remote", "worker"},
    "MCP_INJECTOR_TOKEN": {"remote", "fixture"},
}
RESTRICTED_MOUNTS = {
    "host": {"/host-config": False, "/evidence": True},
    "control-mcp": {"/config": False}, "evidence-mcp": {"/config": False},
}


def command(*args):
    return subprocess.check_output(["docker", *args], text=True, stderr=subprocess.DEVNULL)


def main():
    project, secret_file, output = sys.argv[1:4]
    ids = dict(pair.split("=", 1) for pair in sys.argv[4:])
    assert set(ids) == set(NETWORKS)
    values = {k: v[1:-1] for k, v in (line.split("=", 1) for line in Path(secret_file).read_text().splitlines())}
    roles = json.loads(values.pop("MCP_API_TOKENS"))
    assert set(values) == set(KEYS) and set(roles) == set(ROLES)
    all_secrets = [*values.values(), *roles.values()]
    assert all(re.fullmatch(r"[a-f0-9]{64}", s) for s in all_secrets)
    assert len(set(all_secrets)) == len(all_secrets)
    inspect = {name: json.loads(command("inspect", ident))[0] for name, ident in ids.items()}
    for name, info in inspect.items():
        env = "\n".join(info["Config"]["Env"])
        for key, secret in values.items():
            assert (secret in env) == (name in HOLDERS[key]), f"unexpected credential placement: {name}/{key}"
        for role, secret in roles.items():
            assert (secret in env) == (name in ROLE_HOLDERS), f"unexpected API-role placement: {name}/{role}"
        if info["State"]["Running"]:
            assert set(info["NetworkSettings"]["Networks"]) == {f"{project}_{n}" for n in NETWORKS[name]}, name
        assert not info["HostConfig"]["PortBindings"], f"published ports: {name}"
        assert not info["HostConfig"]["Privileged"], f"privileged container: {name}"
        assert all(m["Destination"] != "/var/run/docker.sock" for m in info["Mounts"])
    for net in set().union(*NETWORKS.values()):
        assert json.loads(command("network", "inspect", f"{project}_{net}"))[0]["Internal"], net
    for name, expected in RESTRICTED_MOUNTS.items():
        info = inspect[name]
        mounts = {m["Destination"]: m["RW"] for m in info["Mounts"] if m["Type"] != "tmpfs"}
        assert mounts == expected, f"unexpected mount layout: {name}"
        assert "ALL" in info["HostConfig"]["CapDrop"] and info["HostConfig"]["ReadonlyRootfs"]
        config_path = "/host-config/host.json" if name == "host" else "/config/server.json"
        # Capture only into trusted runner memory; never echo the document.
        config = command("exec", ids[name], "python", "-c",
                         f"from pathlib import Path; print(Path({config_path!r}).read_text())")
        assert not any(s in config for s in all_secrets), f"privileged credential in {name} configuration"
        parsed = json.loads(config)
        if name == "host":
            assert set(parsed) == {"customers", "tokens"}
            assert all(isinstance(v, str) and v.count(".") == 2 for v in parsed["tokens"].values())
            host_tokens = set(parsed["tokens"].values())
            host_config = config
        else:
            assert all("PRIVATE KEY" not in p for p in [parsed["public_key"]])
            assert not any(token in config for token in host_tokens)
            assert all(not secret or secret not in host_config for p in parsed["principals"]
                       for secret in (p["bridge_token"], p["receipt_token"]))
    # Test direct IP connections to every attached backend interface, not just DNS failure.
    ports = {"api": 8000, "remote": 8001, "postgres": 5432}
    targets = {name: {"port": port, "addresses": [v["IPAddress"] for v in
                       inspect[name]["NetworkSettings"]["Networks"].values() if v["IPAddress"]]}
               for name, port in ports.items()}
    subprocess.run(["docker", "exec", ids["host"], "python", "-m", "mcp_gateway.network_probe",
                    json.dumps(targets)], check=True)
    Path(output).write_text(json.dumps({
        "internal_network_membership_verified": {name: sorted(nets) for name, nets in NETWORKS.items()
                                                 if inspect[name]["State"]["Running"]},
        "all_networks_internal": True, "published_ports": 0,
        "generated_distinct_credentials": len(all_secrets), "credential_placement_verified": sorted(ids),
        "api_role_holders": sorted(ROLE_HOLDERS), "capability_secret_holders": {k: sorted(v) for k, v in HOLDERS.items()},
        "privileged_credentials_absent_from_host_and_gateways": True,
        "restricted_read_only_mounts_verified": sorted(RESTRICTED_MOUNTS),
    }, indent=2) + "\n")
    print(f"Docker inspection: {len(all_secrets)} distinct per-run privileged values, exact placement, "
          "five internal networks, no published port, no privileged material in host/gateway configs")


if __name__ == "__main__":
    main()
