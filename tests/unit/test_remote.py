"""The remote connector: the whole OAuth sign-in against the real HTTP app, and the
read-only tool surface."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from rsge_mcp.config import Settings
from rsge_mcp.errors import RsgeConfigError
from rsge_mcp.remote import settings as remote
from rsge_mcp.remote.__main__ import main
from rsge_mcp.remote.app import build, is_write_tool
from rsge_mcp.remote.auth import Guard, Provider, check_passphrase, client_address, hash_passphrase

pytestmark = pytest.mark.unit

ORIGIN = "https://box.example.ts.net"
PUBLIC = ORIGIN + "/rsge"  # the proxy strips /rsge, so the app itself serves at the root
PASS = "correct-horse-battery"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
WRITE_NAMES = set(
    re.findall(r't\["(rsge_\w+)"\]', (Path(__file__).parent / "test_write_guard.py").read_text())
)


@pytest.fixture
def provider(tmp_path: Path) -> Provider:
    (tmp_path / "p").write_text(hash_passphrase(PASS))
    return Provider(PUBLIC, remote.DEFAULT_REDIRECT_HOSTS, tmp_path / "oauth.json", tmp_path / "p")


@pytest.fixture
def parts(settings: Settings, provider: Provider):
    rem = remote.from_env({"RSGE_REMOTE_PUBLIC_URL": PUBLIC})
    return build(settings, rem, provider, Guard())  # conftest settings have allow_writes=True


def client(app) -> TestClient:
    return TestClient(app, base_url=ORIGIN, follow_redirects=False)


def start(c: TestClient) -> tuple[str, str, str]:
    reg = c.post(
        "/register",
        json={
            "redirect_uris": [REDIRECT],
            "client_name": "Claude",
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    r = c.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge.decode(),
            "code_challenge_method": "S256",
            "state": "st8",
            "scope": remote.SCOPE,
            "resource": PUBLIC + "/mcp",
        },
    )
    assert r.status_code in (302, 303, 307), r.text
    consent = r.headers["location"]
    assert consent.startswith(PUBLIC + "/consent?req=")  # public prefix, for the proxy
    return client_id, verifier, parse_qs(urlsplit(consent).query)["req"][0]


def sign_in(c: TestClient) -> dict:
    client_id, verifier, req = start(c)
    r = c.post("/consent", data={"req": req, "passphrase": PASS, "action": "allow"})
    assert r.status_code == 303
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert r.headers["location"].startswith(REDIRECT) and q["state"] == ["st8"]
    tok = c.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200, tok.text
    return dict(tok.json(), client_id=client_id)


def rpc(
    c: TestClient, token: str, method: str, params: dict | None = None, session: str | None = None
):
    headers = dict(MCP_HEADERS, Authorization=f"Bearer {token}")
    if session:
        headers["Mcp-Session-Id"] = session
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return c.post("/mcp", headers=headers, content=json.dumps(body))


def payload(response) -> dict:
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[5:] for line in response.text.splitlines() if line.startswith("data:")]
        return json.loads(data[-1])
    return response.json()


def test_only_read_tools_are_served(parts) -> None:
    server, _ = parts
    names = {t.name for t in server._tool_manager.list_tools()}
    assert len(WRITE_NAMES) == 72
    assert not names & WRITE_NAMES
    assert len(names) == 75
    assert {"rsge_list_invoices", "rsge_get_waybills", "rsge_taxpayer_public_info"} <= names


def test_unreadable_tool_counts_as_write() -> None:
    assert is_write_tool(len) is True  # a builtin has no source: fail closed


def test_metadata_carries_the_public_prefix(parts) -> None:
    _, app = parts
    with client(app) as c:
        meta = c.get("/.well-known/oauth-authorization-server").json()
        assert meta["issuer"].rstrip("/") == PUBLIC
        assert meta["authorization_endpoint"] == PUBLIC + "/authorize"
        assert meta["token_endpoint"] == PUBLIC + "/token"
        assert meta["registration_endpoint"] == PUBLIC + "/register"
        res = c.get("/.well-known/oauth-protected-resource/rsge/mcp").json()
        assert res["resource"] == PUBLIC + "/mcp"
        assert c.get("/healthz").json() == {"ok": True}


def test_mcp_needs_a_token(parts) -> None:
    _, app = parts
    with client(app) as c:
        r = c.post("/mcp", headers=MCP_HEADERS, content="{}")
        assert r.status_code == 401
        assert "/.well-known/oauth-protected-resource/rsge/mcp" in r.headers["www-authenticate"]


def test_register_refuses_other_redirect_hosts(parts) -> None:
    _, app = parts
    with client(app) as c:
        r = c.post(
            "/register",
            json={
                "redirect_uris": ["https://evil.example/cb"],
                "client_name": "x",
                "token_endpoint_auth_method": "none",
            },
        )
        assert r.status_code == 400


def test_sign_in_then_list_tools(parts) -> None:
    _, app = parts
    with client(app) as c:
        _, _, req = start(c)
        page = c.get("/consent", params={"req": req})
        assert "returning to claude.ai" in page.text
        assert f"action='{PUBLIC}/consent'" in page.text
        assert "https://claude.ai" in page.headers["content-security-policy"]
        tokens = sign_in(c)
        init = rpc(
            c,
            tokens["access_token"],
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        )
        assert init.status_code == 200, init.text
        session = init.headers.get("mcp-session-id")
        c.post(
            "/mcp",
            headers=dict(
                MCP_HEADERS,
                Authorization=f"Bearer {tokens['access_token']}",
                **({"Mcp-Session-Id": session} if session else {}),
            ),
            content=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        )
        listed = payload(rpc(c, tokens["access_token"], "tools/list", session=session))
        names = {t["name"] for t in listed["result"]["tools"]}
        assert len(names) == 75 and not names & WRITE_NAMES


def test_refresh_rotates_and_revoke_all_signs_out(parts, provider: Provider) -> None:
    _, app = parts
    with client(app) as c:
        tokens = sign_in(c)
        data = {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": tokens["client_id"],
        }
        fresh = c.post("/token", data=data)
        assert fresh.status_code == 200
        assert c.post("/token", data=data).status_code == 400  # the old one is used up
        provider.revoke_all()
        assert rpc(c, fresh.json()["access_token"], "tools/list").status_code == 401


def test_allow_twice_repeats_and_cannot_flip(parts) -> None:
    _, app = parts
    with client(app) as c:
        _, _, req = start(c)
        allow = {"req": req, "passphrase": PASS, "action": "allow"}
        first, again = c.post("/consent", data=allow), c.post("/consent", data=allow)
        assert first.status_code == again.status_code == 303
        assert first.headers["location"] == again.headers["location"]
        assert c.post("/consent", data={"req": req, "action": "deny"}).status_code == 400
        assert c.get("/consent", params={"req": req}).status_code == 400


def test_deny_and_lockout(parts) -> None:
    _, app = parts
    with client(app) as c:
        _, _, req = start(c)
        r = c.post("/consent", data={"req": req, "action": "deny"})
        assert "error=access_denied" in r.headers["location"]
        _, _, req = start(c)
        for _ in range(remote.LOCK_FAILS):
            bad = c.post("/consent", data={"req": req, "passphrase": "nope", "action": "allow"})
            assert bad.status_code == 401
        locked = c.post("/consent", data={"req": req, "passphrase": PASS, "action": "allow"})
        assert locked.status_code == 429


def test_unknown_host_is_refused(parts) -> None:
    _, app = parts
    with TestClient(app, base_url="https://evil.example", follow_redirects=False) as c:
        assert c.post(
            "/mcp", headers=dict(MCP_HEADERS, Authorization="Bearer x"), content="{}"
        ).status_code in (401, 403, 421)


def test_passphrase_hash_and_client_address() -> None:
    stored = hash_passphrase("a b c")
    assert check_passphrase("a b c", stored) and not check_passphrase("a b d", stored)
    assert not check_passphrase("x", "garbage")
    assert client_address("127.0.0.1", "1.2.3.4, 5.6.7.8") == "5.6.7.8"
    assert client_address("9.9.9.9", "5.6.7.8") == "9.9.9.9"  # not from the proxy: ignored
    assert client_address("127.0.0.1", "nonsense") == "forwarded:invalid"
    assert client_address("::1", "2001:db8::1") == "2001:db8::/64"


def test_settings_validation() -> None:
    with pytest.raises(RsgeConfigError):
        remote.from_env({})
    with pytest.raises(RsgeConfigError):
        remote.from_env({"RSGE_REMOTE_PUBLIC_URL": "http://plain.example"})
    with pytest.raises(RsgeConfigError):
        remote.from_env({"RSGE_REMOTE_PUBLIC_URL": PUBLIC, "RSGE_REMOTE_PORT": "x"})
    rem = remote.from_env(
        {"RSGE_REMOTE_PUBLIC_URL": PUBLIC + "/", "RSGE_REMOTE_REDIRECT_HOSTS": "A.example"}
    )
    assert rem.public_url == PUBLIC and rem.redirect_hosts == ("a.example",)
    assert rem.public_origin == ORIGIN and rem.resource_url == PUBLIC + "/mcp"


def test_cli_passphrase_status_revoke(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("RSGE_REMOTE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("RSGE_REMOTE_PUBLIC_URL", PUBLIC)
    monkeypatch.setenv("RSGE_ENV", "test")
    monkeypatch.chdir(tmp_path)
    assert main(["passphrase"]) == 0
    shown = capsys.readouterr().out.strip()
    stored = (tmp_path / "state" / "passphrase.hash").read_text()
    assert check_passphrase(shown, stored) and shown not in stored
    assert (tmp_path / "state" / "passphrase.hash").stat().st_mode & 0o777 == 0o600
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "passphrase: set" in out and PUBLIC + "/mcp" in out and shown not in out
    assert main(["revoke-all"]) == 0
