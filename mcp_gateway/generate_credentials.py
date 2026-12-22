"""Generate disposable credentials without printing them or storing them in the checkout."""
import json
import os
import secrets
import sys
from pathlib import Path

ROLES = ("crm", "consent", "privacy", "scoring", "agent", "approver", "operator")
KEYS = ("MCP_ADMIN_PASSWORD", "MCP_APP_PASSWORD", "MCP_REMOTE_PASSWORD",
        "MCP_EXECUTOR_TOKEN", "MCP_INJECTOR_TOKEN")


def main():
    target = Path(sys.argv[1])
    values = {key: secrets.token_hex(32) for key in KEYS}
    values["MCP_API_TOKENS"] = json.dumps({role: secrets.token_hex(32) for role in ROLES}, separators=(",", ":"))
    # dotenv single quotes preserve the JSON literal. Hex values are safe in DSNs and dotenv.
    with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
        for key, value in values.items():
            out.write(f"{key}='{value}'\n")


if __name__ == "__main__":
    main()
