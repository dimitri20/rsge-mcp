"""Single-user OAuth for the remote connector: the MCP client registers itself
(dynamic client registration, redirect URIs on the allowed hosts only), sends
the owner to a consent page here, and they approve with a passphrase that only
this machine knows (stored as an scrypt hash). Tokens are random, stored only
as SHA-256 hashes; access tokens last an hour, refresh tokens 30 days with
rotation.

Behind the reverse proxy every request comes from loopback with
X-Forwarded-For set to the public client; wrong passphrases lock that client
out, and too many from everyone close the consent page for a while."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from . import settings as config

log = logging.getLogger(__name__)
SUBJECT = "owner"

# ---------------------------------------------------------------------------
# Passphrase
# ---------------------------------------------------------------------------
_N, _R, _P = 2**15, 8, 1


def hash_passphrase(passphrase: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(
        passphrase.encode(), salt=salt, n=_N, r=_R, p=_P, maxmem=64 << 20, dklen=32
    )
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_N}${_R}${_P}${b64(salt)}${b64(digest)}"


def check_passphrase(passphrase: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.strip().split("$")
        if kind != "scrypt":
            return False
        got = hashlib.scrypt(
            passphrase.encode(),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=64 << 20,
            dklen=32,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, base64.b64decode(digest))


def write_private(path: Path, text: str) -> None:
    """Writes a 0600 file atomically; the directory is 0700."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Who is asking, and how often they got the passphrase wrong
# ---------------------------------------------------------------------------
def client_address(peer: str | None, forwarded: str | None) -> str:
    """The public client behind the reverse proxy, else the TCP peer. Only the last
    X-Forwarded-For entry is trusted, and only from a loopback peer."""
    peer = peer or "unknown"
    if peer not in config.TRUSTED_PROXIES or not forwarded:
        return peer
    last = forwarded.split(",")[-1].strip()
    try:
        address = ipaddress.ip_address(last)
    except ValueError:
        return "forwarded:invalid"
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ipaddress.ip_network(f"{address}/64", strict=False))  # one network is one client


class Guard:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._clients: OrderedDict[str, dict] = OrderedDict()
        self._fails: deque[float] = deque()
        self._lock = threading.Lock()

    def _entry(self, client: str) -> dict:
        entry = self._clients.pop(client, None) or {"fails": deque(), "until": 0.0}
        self._clients[client] = entry
        while len(self._clients) > 4096:
            self._clients.popitem(last=False)
        return entry

    def blocked(self, client: str) -> bool:
        with self._lock:
            now = self._clock()
            while self._fails and now - self._fails[0] > config.GLOBAL_WINDOW_S:
                self._fails.popleft()
            return now < self._entry(client)["until"] or len(self._fails) >= config.GLOBAL_FAILS

    def fail(self, client: str) -> None:
        with self._lock:
            now = self._clock()
            self._fails.append(now)
            entry = self._entry(client)
            entry["fails"].append(now)
            while entry["fails"] and now - entry["fails"][0] > config.LOCK_WINDOW_S:
                entry["fails"].popleft()
            if len(entry["fails"]) >= config.LOCK_FAILS:
                entry["until"] = now + config.LOCK_SECONDS
                entry["fails"].clear()
                log.warning(
                    "a client is locked out of the consent page for %d s", config.LOCK_SECONDS
                )


def _of_client(client_id: str) -> Callable[[dict], bool]:
    return lambda rec: bool(rec["client_id"] == client_id)


# ---------------------------------------------------------------------------
# The provider
# ---------------------------------------------------------------------------
class Provider:
    """OAuthAuthorizationServerProvider for one user. Clients and token hashes
    persist in a 0600 JSON file so a restart does not sign Claude out."""

    def __init__(
        self,
        public_url: str,
        redirect_hosts: tuple[str, ...],
        state_path: Path,
        passphrase_path: Path,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.public_url = public_url
        self.redirect_hosts = tuple(h.lower() for h in redirect_hosts)
        self.state_path, self.passphrase_path, self.clock = state_path, passphrase_path, clock
        self.pending: OrderedDict[str, dict] = OrderedDict()
        self.codes: dict[str, AuthorizationCode] = {}
        self._lock = threading.Lock()
        self.state = self._load()

    # -- persistence ---------------------------------------------------------
    def _load(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return {
            "clients": data.get("clients", {}),
            "access": data.get("access", {}),
            "refresh": data.get("refresh", {}),
        }

    def _save(self) -> None:
        now = self.clock()
        for kind in ("access", "refresh"):
            self.state[kind] = {
                k: v
                for k, v in self.state[kind].items()
                if v.get("expires_at") is None or v["expires_at"] > now
            }
        write_private(self.state_path, json.dumps(self.state, indent=1))

    # -- clients -------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.state["clients"].get(client_id)
        return None if raw is None else OAuthClientInformationFull.model_validate(raw)

    def _redirect_ok(self, uri: str) -> bool:
        parts = urlsplit(uri)
        return (
            parts.scheme == "https"
            and (parts.hostname or "").lower() in self.redirect_hosts
            and not parts.username
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or not all(self._redirect_ok(u) for u in uris):
            raise RegistrationError(
                "invalid_redirect_uri",
                "redirect URIs must be https on " + ", ".join(self.redirect_hosts),
            )
        with self._lock:
            clients = self.state["clients"]
            clients[client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
            while len(clients) > config.MAX_CLIENTS:
                oldest = next(iter(clients))
                del clients[oldest]
                self._drop_tokens(_of_client(oldest))
            self._save()
        log.info("registered an OAuth client")

    # -- authorization -------------------------------------------------------
    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if not self._redirect_ok(str(params.redirect_uri)):
            raise AuthorizeError("invalid_request", "redirect URI not allowed")
        request_id = secrets.token_urlsafe(24)
        with self._lock:
            self.pending[request_id] = {
                "client_id": client.client_id,
                "params": params,
                "client_name": client.client_name or "an MCP client",
                "expires_at": self.clock() + config.PENDING_TTL_S,
            }
            while len(self.pending) > config.MAX_PENDING:
                self.pending.popitem(last=False)
        return f"{self.public_url}/consent?req={request_id}"

    def pending_request(self, request_id: str, decided: bool = False) -> dict | None:
        """The waiting consent request. One already answered is returned only
        when `decided` is set, so the same answer can be repeated."""
        item = self.pending.get(request_id or "")
        if item is None or item["expires_at"] < self.clock():
            return None
        if item.get("decision") and not decided:
            return None
        return item

    def _decide(self, request_id: str, decision: str, redirect: Callable[[dict], str]) -> str:
        """Answers a request once and keeps the redirect until the request
        expires: a browser that did not follow it (a second tap on Allow)
        gets the same redirect again, not a new code or "expired"."""
        with self._lock:
            item = self.pending[request_id]
            if not item.get("decision"):
                item["redirect"] = redirect(item)
                item["decision"] = decision
            return str(item["redirect"])

    def approve(self, request_id: str) -> str:
        """Turns an approved consent into a redirect carrying a fresh code."""
        return self._decide(request_id, "allow", self._approved)

    def _approved(self, item: dict) -> str:
        params: AuthorizationParams = item["params"]
        code = secrets.token_urlsafe(32)
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=[config.SCOPE],
            expires_at=self.clock() + config.AUTH_CODE_TTL_S,
            client_id=item["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=SUBJECT,
        )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    def deny(self, request_id: str) -> str:
        return self._decide(request_id, "deny", self._denied)

    @staticmethod
    def _denied(item: dict) -> str:
        params: AuthorizationParams = item["params"]
        return construct_redirect_uri(
            str(params.redirect_uri), error="access_denied", state=params.state
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        code = self.codes.get(authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at < self.clock():
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id or "", authorization_code.resource)

    # -- tokens --------------------------------------------------------------
    def _issue(self, client_id: str, resource: str | None) -> OAuthToken:
        now = int(self.clock())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self._lock:
            self.state["access"][_sha(access)] = {
                "client_id": client_id,
                "expires_at": now + config.ACCESS_TOKEN_TTL_S,
                "resource": resource,
                "refresh": _sha(refresh),
            }
            self.state["refresh"][_sha(refresh)] = {
                "client_id": client_id,
                "expires_at": now + config.REFRESH_TOKEN_TTL_S,
                "resource": resource,
                "access": _sha(access),
            }
            self._save()
        return OAuthToken(
            access_token=access,
            expires_in=config.ACCESS_TOKEN_TTL_S,
            scope=config.SCOPE,
            refresh_token=refresh,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        rec = self.state["refresh"].get(_sha(refresh_token))
        if rec is None or rec["client_id"] != client.client_id or rec["expires_at"] < self.clock():
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=rec["client_id"],
            scopes=[config.SCOPE],
            expires_at=rec["expires_at"],
            resource=rec.get("resource"),
            subject=SUBJECT,
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self._lock:
            rec = self.state["refresh"].pop(_sha(refresh_token.token), None)
            if rec is None:
                raise TokenError("invalid_grant", "refresh token already used")
            self.state["access"].pop(rec.get("access", ""), None)
        return self._issue(client.client_id or "", rec.get("resource"))

    async def load_access_token(self, token: str) -> AccessToken | None:
        rec = self.state["access"].get(_sha(token))
        if (
            rec is None
            or rec["expires_at"] < self.clock()
            or rec["client_id"] not in self.state["clients"]
        ):
            return None
        return AccessToken(
            token=token,
            client_id=rec["client_id"],
            scopes=[config.SCOPE],
            expires_at=rec["expires_at"],
            resource=rec.get("resource"),
            subject=SUBJECT,
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        digest = _sha(token.token)
        with self._lock:
            pair = self.state["access"].get(digest) or self.state["refresh"].get(digest) or {}
            linked = {digest, pair.get("access"), pair.get("refresh")}
            for kind in ("access", "refresh"):
                for key in [k for k in self.state[kind] if k in linked]:
                    del self.state[kind][key]
            self._save()

    def _drop_tokens(self, match: Callable[[dict], bool]) -> None:
        for kind in ("access", "refresh"):
            self.state[kind] = {k: v for k, v in self.state[kind].items() if not match(v)}

    def revoke_all(self) -> None:
        with self._lock:
            self.state = {"clients": {}, "access": {}, "refresh": {}}
            self._save()


# ---------------------------------------------------------------------------
# The consent page
# ---------------------------------------------------------------------------
def _headers(redirect_hosts: tuple[str, ...] = ()) -> dict[str, str]:
    """Browsers apply form-action to the redirect that answers the form too,
    so the hosts Claude is sent back to must be listed beside 'self'."""
    targets = " ".join(["'self'", *(f"https://{host}" for host in redirect_hosts)])
    return {
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
        f"form-action {targets}; "
        "frame-ancestors 'none'",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }


def _page(body: str, status: int = 200, redirect_hosts: tuple[str, ...] = ()) -> HTMLResponse:
    doc = (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' "
        "content='width=device-width,initial-scale=1'><title>rs.ge connector</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:28rem;margin:3rem auto;"
        "padding:0 1rem}"
        "input,button{font-size:1rem;padding:.5rem;margin:.25rem 0;width:100%}</style></head><body>"
        f"{body}</body></html>"
    )
    return HTMLResponse(doc, status_code=status, headers=_headers(redirect_hosts))


class Consent:
    def __init__(self, provider: Provider, guard: Guard | None = None) -> None:
        self.provider = provider
        self.guard = guard or Guard()

    def _client(self, request: Request) -> str:
        peer = request.client.host if request.client else None
        return client_address(peer, request.headers.get("x-forwarded-for"))

    async def get(self, request: Request) -> Response:
        request_id = request.query_params.get("req", "")
        item = self.provider.pending_request(request_id)
        if item is None:
            return _page(
                "<p>This sign-in link has expired. Start again from Claude's settings.</p>", 400
            )
        redirect_host = urlsplit(str(item["params"].redirect_uri)).hostname
        return _page(
            "<h1>Allow access to your rs.ge account?</h1>"
            f"<p><b>{html.escape(item['client_name'])}</b> "
            f"(returning to {html.escape(redirect_host or '')}) "
            "asks for read-only access to your Revenue Service data: invoices, waybills, "
            "declarations, employees and taxpayer lookups.</p>"
            f"<form method='post' action='{html.escape(self.provider.public_url)}/consent'>"
            f"<input type='hidden' name='req' value='{html.escape(request_id)}'>"
            "<input type='password' name='passphrase' autocomplete='current-password' "
            "placeholder='Consent passphrase' autofocus>"
            "<button name='action' value='allow'>Allow</button>"
            "<button name='action' value='deny'>Deny</button></form>",
            redirect_hosts=self.provider.redirect_hosts,
        )

    async def post(self, request: Request) -> Response:
        client = self._client(request)
        if self.guard.blocked(client):
            return _page("<p>Too many wrong passphrases. Try again later.</p>", 429)
        form = await request.form()
        request_id = str(form.get("req", ""))
        action = "deny" if form.get("action") == "deny" else "allow"
        item = self.provider.pending_request(request_id, decided=True)
        if item is None or item.get("decision") not in (
            None,
            action,
        ):  # an answer given cannot be flipped
            return _page(
                "<p>This sign-in link has expired. Start again from Claude's settings.</p>", 400
            )
        headers = _headers(self.provider.redirect_hosts)
        if action == "deny":
            return RedirectResponse(
                self.provider.deny(request_id), status_code=303, headers=headers
            )
        try:
            stored = self.provider.passphrase_path.read_text(encoding="utf-8")
        except OSError:
            return _page(
                "<p>No passphrase is set on the server yet "
                "(<code>python -m rsge_mcp.remote passphrase</code>).</p>",
                503,
            )
        if not check_passphrase(str(form.get("passphrase", "")), stored):
            self.guard.fail(client)
            again = f"{html.escape(self.provider.public_url)}/consent?req={html.escape(request_id)}"
            return _page(f"<p>Wrong passphrase.</p><p><a href='{again}'>Try again</a></p>", 401)
        if not item.get("decision"):
            log.info("consent approved")
        return RedirectResponse(self.provider.approve(request_id), status_code=303, headers=headers)
