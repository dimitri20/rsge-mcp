"""Command line: python -m rsge_mcp.remote serve | passphrase | revoke-all | status

serve       run the read-only connector on 127.0.0.1 (RSGE_REMOTE_PORT, default 8792)
passphrase  make a new consent passphrase, print it once, store only its hash
revoke-all  sign every client out (the MCP client asks to connect again)
status      say what is set up, without printing any secret
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import sys

from ..config import load_env_file, load_settings
from ..errors import RsgeConfigError
from ..logging import setup_logging
from . import settings as remote
from .auth import Provider, hash_passphrase, write_private


def cmd_passphrase() -> int:
    words = "-".join(secrets.token_urlsafe(6) for _ in range(4))
    write_private(remote.passphrase_path(), hash_passphrase(words) + "\n")
    print(words)
    print(
        "Shown once. You type it on the consent page when the client connects; "
        "running this again replaces it.",
        file=sys.stderr,
    )
    return 0


def cmd_status() -> int:
    load_env_file()
    try:
        data = json.loads(remote.oauth_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    rs = load_settings()
    print(f"rs.ge environment: {rs.env}")
    print(
        f"eAPI login: {'set' if rs.has_eapi_creds else 'not set'}"
        f"{' (public test account)' if rs.is_test and rs.eapi_username == 'Tbilisi' else ''}"
    )
    print(f"SOAP service user: {'set' if rs.has_soap_creds else 'not set'}")
    print(f"passphrase: {'set' if remote.passphrase_path().exists() else 'not set'}")
    print(
        f"clients: {len(data.get('clients', {}))}, "
        f"live refresh tokens: {len(data.get('refresh', {}))}"
    )
    public = (os.environ.get("RSGE_REMOTE_PUBLIC_URL") or "").rstrip("/")
    print(
        "connector URL: "
        + (public + remote.MCP_PATH if public else "(RSGE_REMOTE_PUBLIC_URL not set)")
    )
    return 0


def cmd_revoke_all() -> int:
    Provider("https://unused", (), remote.oauth_state_path(), remote.passphrase_path()).revoke_all()
    print("All clients and tokens removed. Restart the service, then reconnect in the client.")
    return 0


def cmd_serve() -> int:
    import uvicorn

    from .app import build

    load_env_file()
    setup_logging()
    logging.getLogger("rsge_mcp").setLevel(logging.INFO)
    rem = remote.from_env()
    provider = Provider(
        rem.public_url, rem.redirect_hosts, remote.oauth_state_path(), remote.passphrase_path()
    )
    _, app = build(load_settings(), rem, provider)
    # No access log: request lines carry OAuth codes and state in their query strings.
    uvicorn.run(
        app,
        host=rem.host,
        port=rem.port,
        access_log=False,
        proxy_headers=False,
        server_header=False,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m rsge_mcp.remote",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("command", choices=("serve", "passphrase", "revoke-all", "status"))
    args = parser.parse_args(argv)
    commands = {
        "serve": cmd_serve,
        "passphrase": cmd_passphrase,
        "revoke-all": cmd_revoke_all,
        "status": cmd_status,
    }
    try:
        return commands[args.command]()
    except RsgeConfigError as exc:
        print(f"rsge-mcp: configuration error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
