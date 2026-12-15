"""Settings for the remote connector, read once from the environment."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..errors import RsgeConfigError

HOST = "127.0.0.1"  # the reverse proxy (Tailscale Funnel) forwards here; never 0.0.0.0
DEFAULT_PORT = 8792
MCP_PATH = "/mcp"
SCOPE = "rsge.read"
TRUSTED_PROXIES = ("127.0.0.1", "::1")  # only these peers may say who the client is

ACCESS_TOKEN_TTL_S = 3600
REFRESH_TOKEN_TTL_S = 30 * 24 * 3600
AUTH_CODE_TTL_S = 300
PENDING_TTL_S = 600  # a consent page stays valid this long
MAX_CLIENTS = 20  # registered OAuth clients kept; the oldest goes first
MAX_PENDING = 50

LOCK_FAILS = 5  # wrong passphrases from one client within LOCK_WINDOW_S lock it out
LOCK_WINDOW_S = 600.0
LOCK_SECONDS = 1800.0
GLOBAL_FAILS = 20  # wrong passphrases from everyone within GLOBAL_WINDOW_S close the page
GLOBAL_WINDOW_S = 3600.0

DEFAULT_REDIRECT_HOSTS = ("claude.ai", "claude.com")


def state_dir() -> Path:
    home = Path(os.environ.get("HOME", str(Path.home())))
    return Path(
        os.environ.get("RSGE_REMOTE_STATE_DIR", str(home / ".local" / "state" / "rsge-mcp"))
    )


def passphrase_path() -> Path:
    return state_dir() / "passphrase.hash"


def oauth_state_path() -> Path:
    return state_dir() / "oauth.json"


@dataclass(frozen=True)
class RemoteSettings:
    public_url: str  # https://host[/prefix], no trailing slash; the proxy strips the prefix
    redirect_hosts: tuple[str, ...] = DEFAULT_REDIRECT_HOSTS
    host: str = HOST
    port: int = DEFAULT_PORT

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_url).netloc

    @property
    def public_hostname(self) -> str:
        return urlsplit(self.public_url).hostname or ""

    @property
    def public_origin(self) -> str:
        parts = urlsplit(self.public_url)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def resource_url(self) -> str:
        return self.public_url + MCP_PATH


def from_env(env: Mapping[str, str] | None = None) -> RemoteSettings:
    env = os.environ if env is None else env
    public = (env.get("RSGE_REMOTE_PUBLIC_URL") or "").strip().rstrip("/")
    if not public:
        raise RsgeConfigError("RSGE_REMOTE_PUBLIC_URL is not set (https://host[/prefix])")
    parts = urlsplit(public)
    if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
        raise RsgeConfigError("RSGE_REMOTE_PUBLIC_URL must be https://host[:port][/prefix]")
    hosts = tuple(
        h.strip().lower()
        for h in (env.get("RSGE_REMOTE_REDIRECT_HOSTS") or "").split(",")
        if h.strip()
    )
    port_raw = (env.get("RSGE_REMOTE_PORT") or str(DEFAULT_PORT)).strip()
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise RsgeConfigError(f"RSGE_REMOTE_PORT must be an integer, got {port_raw!r}") from exc
    return RemoteSettings(
        public_url=public, redirect_hosts=hosts or DEFAULT_REDIRECT_HOSTS, port=port
    )
