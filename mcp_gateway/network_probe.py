"""Run inside the actual frontend-only MCP host. Probe names AND every known backend IP."""
import json
import socket
import sys

from mcp_gateway.client import write


def reaches(host, port):
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def main():
    targets = json.loads(sys.argv[1])
    positives = {"control-mcp": 8002, "evidence-mcp": 8003}
    for name, port in positives.items():
        assert reaches(name, port), f"authorized MCP endpoint not reachable: {name}"
    results = {}
    for name, target in targets.items():
        port = target["port"]
        try:
            socket.getaddrinfo(name, port)
        except socket.gaierror:
            dns_denied = True
        else:
            dns_denied = False
        assert dns_denied, f"backend DNS unexpectedly visible: {name}"
        assert target["addresses"], "no private IPs supplied to probe"
        assert not reaches(name, port), f"backend DNS connection succeeded: {name}"
        for address in target["addresses"]:
            assert not reaches(address, port), f"backend IP connection succeeded: {name}"
        results[name] = {"dns_denied": True, "direct_ip_connections_denied": len(target["addresses"])}
    write("network-security.json", {"authorized_mcp_tcp": list(positives), "backend_denials": results})
    print(f"Frontend host: both MCP services reachable, {len(results)} backend names and "
          f"{sum(r['direct_ip_connections_denied'] for r in results.values())} direct IP connections denied")


if __name__ == "__main__":
    main()
