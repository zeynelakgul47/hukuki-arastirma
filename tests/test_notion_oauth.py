"""Notion custom MCP connection: allowlisted callback, client_secret_basic,
and RFC 7591 rejections that are logged with their reason."""

import base64
import hashlib
import re
from urllib.parse import quote

import httpx
import pytest
from test_clients_and_mirror import BASE, CLAUDE_REDIRECT, KEY, MCP_HEADERS, service

from hukuki_mcp.remote_app import form_action_sources
from hukuki_mcp.remote_auth import allowed_redirect_uri

NOTION_REDIRECT = "https://app.notion.com/workflows/mcp/oauth/callback"
NOTION_UA = {"User-Agent": "Notion-MCP-Client/1.0"}


def test_only_the_exact_notion_callback_is_allowed():
    assert allowed_redirect_uri(NOTION_REDIRECT)
    assert allowed_redirect_uri(CLAUDE_REDIRECT)  # existing Claude.ai connection
    for uri in (
        "https://app.notion.com/evil",
        "https://app.notion.com/workflows/mcp/oauth/callback/x",
        "https://app.notion.com/workflows/mcp/oauth/callback?next=https://evil.example",
        "http://app.notion.com/workflows/mcp/oauth/callback",
        "https://app.notion.com.evil.example/workflows/mcp/oauth/callback",
        "https://www.notion.so/workflows/mcp/oauth/callback",
        "https://evil.notion.site/workflows/mcp/oauth/callback",
    ):
        assert not allowed_redirect_uri(uri), uri


def test_login_redirect_to_notion_is_allowed_by_csp():
    sources = form_action_sources().split()
    assert NOTION_REDIRECT in sources
    assert CLAUDE_REDIRECT in sources


async def _register_basic(client):
    response = await client.post(
        "/register",
        headers=NOTION_UA,
        json={
            "redirect_uris": [NOTION_REDIRECT],
            "client_name": "Notion",
            "token_endpoint_auth_method": "client_secret_basic",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "mve:read",
        },
    )
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["token_endpoint_auth_method"] == "client_secret_basic"
    assert data["client_secret"]
    return data["client_id"], data["client_secret"]


async def _authorization_code(client, client_id):
    verifier = "notion-verifier-" + "z" * 40
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    auth = await client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": NOTION_REDIRECT,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "mve:read",
            "state": "notion-state",
            "resource": BASE + "/mcp",
        },
    )
    assert auth.status_code == 302, auth.text
    login = await client.get(auth.headers["location"])
    fields = dict(re.findall(r'name="(request|csrf)" value="([^"]+)"', login.text))
    response = await client.post("/login", data={**fields, "key": KEY}, headers={"Origin": BASE})
    assert response.status_code == 303, response.text
    location = httpx.URL(response.headers["location"])
    assert str(location).startswith(NOTION_REDIRECT)
    assert location.params["state"] == "notion-state"
    return location.params["code"], verifier


def _basic(client_id, secret):
    raw = f"{quote(client_id, safe='')}:{quote(secret, safe='')}".encode()
    return "Basic " + base64.b64encode(raw).decode()


@pytest.mark.asyncio
async def test_notion_registers_with_client_secret_basic_and_uses_the_tool(tmp_path):
    async with service(tmp_path) as (client, _):
        client_id, secret = await _register_basic(client)
        code, verifier = await _authorization_code(client, client_id)
        token = await client.post(
            "/token",
            headers={"Authorization": _basic(client_id, secret)},
            data={
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": NOTION_REDIRECT,
                "resource": BASE + "/mcp",
            },
        )
        assert token.status_code == 200, token.text
        tokens = token.json()
        call = await client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": "Bearer " + tokens["access_token"]},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "ping", "arguments": {}}},
        )
        assert call.status_code == 200 and "ok" in call.text
        # Refresh with Basic as well (Notion keeps the same method).
        refreshed = await client.post(
            "/token",
            headers={"Authorization": _basic(client_id, secret)},
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                  "resource": BASE + "/mcp"},
        )
        assert refreshed.status_code == 200, refreshed.text


@pytest.mark.asyncio
async def test_basic_credentials_are_checked(tmp_path):
    async with service(tmp_path) as (client, _):
        client_id, secret = await _register_basic(client)
        code, verifier = await _authorization_code(client, client_id)
        form = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                "redirect_uri": NOTION_REDIRECT, "resource": BASE + "/mcp"}
        wrong = await client.post("/token", headers={"Authorization": _basic(client_id, "yanlis")}, data=form)
        assert wrong.status_code == 401 and wrong.json()["error"] == "invalid_client"
        mismatch = await client.post(
            "/token", headers={"Authorization": _basic(client_id, secret)},
            data={**form, "client_id": "baska-istemci"},
        )
        assert mismatch.status_code == 401 and mismatch.json()["error"] == "invalid_client"
        both = await client.post(
            "/token", headers={"Authorization": _basic(client_id, secret)},
            data={**form, "client_secret": secret},
        )
        assert both.status_code == 400 and both.json()["error"] == "invalid_request"
        broken = await client.post("/token", headers={"Authorization": "Basic %%%"}, data=form)
        assert broken.status_code == 401 and "www-authenticate" in broken.headers


@pytest.mark.asyncio
async def test_client_secret_post_still_works_unchanged(tmp_path):
    async with service(tmp_path) as (client, _):
        registration = await client.post(
            "/register",
            json={"redirect_uris": [NOTION_REDIRECT], "client_name": "Notion-post",
                  "token_endpoint_auth_method": "client_secret_post",
                  "grant_types": ["authorization_code", "refresh_token"],
                  "response_types": ["code"], "scope": "mve:read"},
        )
        assert registration.status_code == 201, registration.text
        data = registration.json()
        assert data["token_endpoint_auth_method"] == "client_secret_post"
        code, verifier = await _authorization_code(client, data["client_id"])
        token = await client.post(
            "/token",
            data={"grant_type": "authorization_code", "client_id": data["client_id"],
                  "client_secret": data["client_secret"], "code": code,
                  "code_verifier": verifier, "redirect_uri": NOTION_REDIRECT,
                  "resource": BASE + "/mcp"},
        )
        assert token.status_code == 200, token.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata, error, reason_part",
    [
        ({"redirect_uris": ["https://evil.example/cb"]}, "invalid_redirect_uri", "https://evil.example/cb"),
        ({"redirect_uris": [NOTION_REDIRECT], "token_endpoint_auth_method": "private_key_jwt"},
         "invalid_client_metadata", "private_key_jwt"),
        ({"redirect_uris": ["bu-bir-adres-degil"]}, "invalid_client_metadata", "redirect_uris"),
        ({"redirect_uris": [NOTION_REDIRECT], "grant_types": ["client_credentials"]},
         "invalid_client_metadata", "grant_types"),
    ],
)
async def test_every_registration_rejection_is_rfc7591_and_logged(
    tmp_path, caplog, metadata, error, reason_part
):
    reject_log = tmp_path / "oauth-rejected.log"
    async with service(tmp_path, reject_log=reject_log) as (client, _):
        with caplog.at_level("WARNING", logger="mve.oauth"):
            response = await client.post(
                "/register", headers=NOTION_UA,
                json={"client_name": "Notion", "token_endpoint_auth_method": "client_secret_basic",
                      "grant_types": ["authorization_code", "refresh_token"],
                      "response_types": ["code"], **metadata},
            )
    assert response.status_code == 400, response.text
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body) == {"error", "error_description"}
    assert body["error"] == error and body["error_description"]
    logged = reject_log.read_text(encoding="utf-8")
    for text in (logged, caplog.text):
        assert "error=" + error in text
        assert reason_part in text
        assert "Notion-MCP-Client/1.0" in text


@pytest.mark.asyncio
async def test_claude_registration_answer_is_untouched(tmp_path):
    async with service(tmp_path) as (client, _):
        response = await client.post(
            "/register",
            json={"redirect_uris": [CLAUDE_REDIRECT], "client_name": "Claude",
                  "token_endpoint_auth_method": "none",
                  "grant_types": ["authorization_code", "refresh_token"],
                  "response_types": ["code"], "scope": "mve:read"},
        )
    assert response.status_code == 201
    data = response.json()
    assert data["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in data or not data["client_secret"]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [b"{bozuk", b"", b"[1, 2]", "ÿ".encode("latin-1")])
async def test_unparseable_registration_body_is_logged_rfc7591_not_500(tmp_path, raw):
    reject_log = tmp_path / "oauth-rejected.log"
    async with service(tmp_path, reject_log=reject_log) as (client, _):
        response = await client.post(
            "/register", content=raw,
            headers={**NOTION_UA, "Content-Type": "application/json"},
        )
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_client_metadata"
    assert "JSON" in response.json()["error_description"]
    assert "error=invalid_client_metadata" in reject_log.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_basic_registration_states_secret_expiry(tmp_path):
    async with service(tmp_path) as (client, _):
        response = await client.post(
            "/register",
            json={"redirect_uris": [NOTION_REDIRECT], "client_name": "Notion",
                  "token_endpoint_auth_method": "client_secret_basic",
                  "grant_types": ["authorization_code", "refresh_token"],
                  "response_types": ["code"]},
        )
    assert response.status_code == 201
    assert response.json()["client_secret_expires_at"] == 0  # RFC 7591 3.2.1


@pytest.mark.asyncio
async def test_rejection_log_cannot_be_split_into_fake_lines(tmp_path):
    reject_log = tmp_path / "oauth-rejected.log"
    async with service(tmp_path, reject_log=reject_log) as (client, _):
        for name in ("a SAHTE SATIR", "b\x85SAHTE", "c\x0bSAHTE\x1eX"):
            await client.post(
                "/register",
                json={"redirect_uris": ["https://evil.example/cb"], "client_name": name},
            )
    lines = reject_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert all(line[:4].isdigit() for line in lines)


@pytest.mark.asyncio
async def test_revoke_accepts_basic_credentials(tmp_path):
    async with service(tmp_path) as (client, provider):
        client_id, secret = await _register_basic(client)
        code, verifier = await _authorization_code(client, client_id)
        token = await client.post(
            "/token",
            headers={"Authorization": _basic(client_id, secret)},
            data={"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                  "redirect_uri": NOTION_REDIRECT, "resource": BASE + "/mcp"},
        )
        access = token.json()["access_token"]
        assert await provider.load_access_token(access) is not None
        wrong = await client.post(
            "/revoke", headers={"Authorization": _basic(client_id, "yanlis")}, data={"token": access}
        )
        assert wrong.status_code == 401 and wrong.json()["error"] == "invalid_client"
        revoked = await client.post(
            "/revoke", headers={"Authorization": _basic(client_id, secret)}, data={"token": access}
        )
        assert revoked.status_code == 200, revoked.text
        assert await provider.load_access_token(access) is None
