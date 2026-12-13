import base64
import hashlib
import re
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastmcp import FastMCP

from hukuki_mcp.remote_app import bounded_positive_env, create_remote_app
from hukuki_mcp.remote_auth import OwnerOAuth

BASE = "https://mve.example.com"
KEY = "test-only-owner-key-not-for-real-use"
REDIRECT = "https://chatgpt.com/connector/oauth/test-mve"
LM_STUDIO_REDIRECT = "http://127.0.0.1:33389/mcp-oauth-callback"


@asynccontextmanager
async def service(client_store=None):
    mcp = FastMCP("MVE")

    @mcp.tool()
    def ping() -> str:
        return "ok"

    app = create_remote_app(mcp, BASE, KEY, client_store=client_store)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client,
    ):
        yield client, mcp.auth


async def begin(client, redirect=REDIRECT):
    registration = await client.post(
        "/register",
        json={
            "redirect_uris": [redirect],
            "client_name": "MVE OAuth test",
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "mve:read",
        },
    )
    assert registration.status_code == 201, registration.text
    client_id = registration.json()["client_id"]
    verifier = "test-verifier-" + "x" * 40
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .decode()
        .rstrip("=")
    )
    auth = await client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "mve:read",
            "state": "original-state",
            "resource": BASE + "/mcp",
        },
    )
    assert auth.status_code == 302, auth.text
    login = await client.get(auth.headers["location"])
    assert login.status_code == 200
    assert login.headers["referrer-policy"] == "same-origin"
    form_targets = next(
        rule.strip().split()[1:]
        for rule in login.headers["content-security-policy"].split(";")
        if rule.strip().startswith("form-action ")
    )
    assert {
        "'self'",
        "https://chatgpt.com",
        "https://chat.openai.com",
        "https://claude.ai",
        "https://claude.com",
        "https://claude.ai/api/mcp/auth_callback",
        "https://grok.com/connectors-oauth-exchange-code/",
        LM_STUDIO_REDIRECT,
        "http://localhost:*",
        "http://127.0.0.1:*",
    } <= set(form_targets), form_targets
    fields = dict(re.findall(r'name="(request|csrf)" value="([^"]+)"', login.text))
    return client_id, verifier, fields


async def authorize(client, redirect=REDIRECT):
    client_id, verifier, fields = await begin(client, redirect)
    response = await client.post(
        "/login", data={**fields, "key": KEY}, headers={"Origin": BASE}
    )
    assert response.status_code == 303, response.text
    params = parse_qs(urlparse(response.headers["location"]).query)
    assert params["state"] == ["original-state"]
    return {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": params["code"][0],
        "code_verifier": verifier,
        "redirect_uri": redirect,
        "resource": BASE + "/mcp",
    }


@pytest.mark.asyncio
async def test_remote_oauth_discovery_pkce_rotation_and_real_mcp():
    async with service() as (client, provider):
        unauth = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert (
            unauth.status_code == 401
            and "resource_metadata" in unauth.headers["www-authenticate"]
        )
        metadata = await client.get("/.well-known/oauth-authorization-server")
        assert metadata.json()["issuer"].rstrip("/") == BASE
        prm = await client.get("/.well-known/oauth-protected-resource/mcp")
        assert prm.json()["resource"] == BASE + "/mcp"
        form = await authorize(client)
        wrong = await client.post("/token", data={**form, "code_verifier": "wrong"})
        assert wrong.status_code == 400
        token = await client.post("/token", data=form)
        assert token.status_code == 200, token.text
        replay = await client.post("/token", data=form)
        assert replay.status_code == 400
        access = token.json()["access_token"]
        headers = {
            "Authorization": "Bearer " + access,
            "Accept": "application/json, text/event-stream",
        }
        init = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert init.status_code == 200, init.text
        assert init.json()["result"]["serverInfo"]["name"] == "MVE"
        tools = await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert tools.json()["result"]["tools"][0]["name"] == "ping"
        refresh_form = {
            "grant_type": "refresh_token",
            "client_id": form["client_id"],
            "refresh_token": token.json()["refresh_token"],
            "resource": BASE + "/mcp",
        }
        refreshed = await client.post("/token", data=refresh_form)
        assert refreshed.status_code == 200
        assert (await client.post("/token", data=refresh_form)).status_code == 400
        await provider.revoke_token(await provider.load_access_token(access))
        assert await provider.load_access_token(access) is None


@pytest.mark.asyncio
async def test_remote_rate_limit_is_configurable(monkeypatch):
    monkeypatch.setenv("MVE_MAX_REQUESTS_PER_MINUTE", "3")
    async with service() as (client, _):
        for _ in range(3):
            assert (await client.get("/health")).status_code == 200
        limited = await client.get("/health")
    assert limited.status_code == 429
    assert 1 <= int(limited.headers["retry-after"]) <= 60


@pytest.mark.asyncio
async def test_only_tool_calls_wait_for_the_concurrency_slot(monkeypatch):
    import asyncio

    monkeypatch.setenv("MVE_MAX_CONCURRENCY", "1")
    release = asyncio.Event()
    mcp = FastMCP("MVE")

    @mcp.tool()
    async def slow() -> str:
        await release.wait()
        return "done"

    app = create_remote_app(mcp, BASE, KEY)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client,
    ):
        token = (await client.post("/token", data=await authorize(client))).json()
        headers = {
            "Authorization": "Bearer " + token["access_token"],
            "Accept": "application/json, text/event-stream",
        }
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "slow", "arguments": {}}}
        running = asyncio.create_task(client.post("/mcp", headers=headers, json=call))
        await asyncio.sleep(0.2)
        # The slot is taken: another tool call is refused, everything else works.
        assert (await client.post("/mcp", headers=headers, json=call)).status_code == 429
        assert (await client.get("/health")).status_code == 200
        listed = await client.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        assert listed.status_code == 200
        refresh = await client.post("/token", data={
            "grant_type": "refresh_token", "client_id": (await authorize(client))["client_id"],
            "refresh_token": "invalid", "resource": BASE + "/mcp",
        })
        assert refresh.status_code != 429
        release.set()
        assert (await running).status_code == 200


def test_remote_rate_settings_use_safe_defaults(monkeypatch):
    monkeypatch.setenv("MVE_MAX_REQUESTS_PER_MINUTE", "not-a-number")
    assert bounded_positive_env("MVE_MAX_REQUESTS_PER_MINUTE", 180, maximum=1000) == 180
    monkeypatch.setenv("MVE_MAX_REQUESTS_PER_MINUTE", "100000")
    assert bounded_positive_env("MVE_MAX_REQUESTS_PER_MINUTE", 180, maximum=1000) == 1000


@pytest.mark.asyncio
async def test_remote_accepts_only_documented_and_loopback_callbacks():
    async with service() as (client, _):
        form = await authorize(client, LM_STUDIO_REDIRECT)
        token = await client.post("/token", data=form)
        assert token.status_code == 200, token.text

        # RFC 8252 native clients pick their own loopback port for /callback.
        for redirect in (
            "http://localhost:33389/mcp-oauth-callback",
            "http://127.0.0.1:33390/mcp-oauth-callback",
            "http://127.0.0.1:57661/callback",
        ):
            response = await client.post(
                "/register",
                json={
                    "redirect_uris": [redirect],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                },
            )
            assert response.status_code == 201, redirect

        for redirect in (
            "http://127.0.0.1:33389/other",
            "http://192.168.1.5:33389/mcp-oauth-callback",
            LM_STUDIO_REDIRECT + "?next=https://attacker.example",
            "http://127.0.0.1:33389/mcp-oauth-callback#fragment",
            "https://evil.example/connector/oauth/test",
        ):
            response = await client.post(
                "/register",
                json={
                    "redirect_uris": [redirect],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                },
            )
            assert response.status_code == 400, redirect


@pytest.mark.asyncio
async def test_remote_login_requires_owner_key_and_browser_csrf():
    async with service() as (client, _):
        _, _, fields = await begin(client)
        assert (
            await client.post("/login", data={**fields, "key": "wrong"})
        ).status_code == 401
        assert (
            await client.post("/login", data={**fields, "csrf": "wrong", "key": KEY})
        ).status_code == 403
        assert (
            await client.post("/login", data={**fields, "key": KEY})
        ).status_code == 303
        assert (
            await client.post("/login", data={**fields, "key": KEY})
        ).status_code == 400


@pytest.mark.asyncio
async def test_remote_rejects_untrusted_redirect_origin_resource_and_large_body():
    async with service() as (client, _):
        bad = await client.post(
            "/register",
            json={
                "redirect_uris": ["https://attacker.example/steal"],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
            },
        )
        assert bad.status_code == 400
        # A foreign Origin must not stop the OAuth protocol endpoints: browsers
        # of MCP clients call them cross-origin, and no cookie-based auth is used
        # there. The login form itself keeps the Origin check.
        assert (
            await client.post(
                "/mcp",
                headers={"Origin": "https://attacker.example"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
        ).status_code == 401
        assert (
            await client.get(
                "/authorize", headers={"Origin": "https://attacker.example"}
            )
        ).status_code in (400, 422)
        assert (
            await client.post("/login", headers={"Origin": "null"})
        ).status_code == 403
        assert (
            await client.get("/health", headers={"Origin": "https://attacker.example"})
        ).status_code == 200
        assert (
            await client.get("/health", headers={"Host": "attacker.example"})
        ).status_code == 400
        assert (await client.post("/mcp", content="x" * 65537)).status_code == 413
        form = await authorize(client)
        assert (
            await client.post(
                "/token", data={**form, "resource": "https://other.example/mcp"}
            )
        ).status_code == 400
        assert (await client.post("/token", data=form)).status_code == 200


@pytest.mark.asyncio
async def test_oauth_client_survives_restart_without_plaintext_secrets(tmp_path):
    async with service() as (client, provider):
        client_id, _, _ = await begin(client)
        provider.client_store = tmp_path / "clients.enc"
        provider.save_clients()
        saved = provider.client_store.read_bytes()
        assert client_id.encode() not in saved and KEY.encode() not in saved
        restarted = OwnerOAuth(BASE, KEY, client_store=provider.client_store)
        assert await restarted.get_client(client_id) == await provider.get_client(
            client_id
        )
        other_origin = OwnerOAuth(
            "https://other.example.com", KEY, client_store=provider.client_store
        )
        assert await other_origin.get_client(client_id) is None


@pytest.mark.asyncio
async def test_oauth_update_preserves_pending_codes_tokens_and_revocation(tmp_path):
    store = tmp_path / "oauth.enc"
    async with service(store) as (client, _):
        client_id, verifier, fields = await begin(client)
        cookies = dict(client.cookies)
    async with service(store) as (client, _):
        client.cookies.update(cookies)
        granted = await client.post(
            "/login", data={**fields, "key": KEY}, headers={"Origin": BASE}
        )
        assert granted.status_code == 303
        code = parse_qs(urlparse(granted.headers["location"]).query)["code"][0]
    async with service(store) as (client, _):
        form = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": REDIRECT,
            "resource": BASE + "/mcp",
        }
        token = (await client.post("/token", data=form)).json()
        assert token["access_token"]
        assert token["access_token"].encode() not in store.read_bytes()
    async with service(store) as (client, provider):
        assert (await client.post("/token", data=form)).status_code == 400
        assert await provider.load_access_token(token["access_token"])
        refresh = {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": token["refresh_token"],
        }
        fresh = (await client.post("/token", data=refresh)).json()
        assert fresh["access_token"]
    async with service(store) as (client, provider):
        assert (await client.post("/token", data=refresh)).status_code == 400
        await provider.revoke_token(
            await provider.load_access_token(fresh["access_token"])
        )
    async with service(store) as (_, provider):
        assert await provider.load_access_token(fresh["access_token"]) is None
        assert (
            await provider.load_refresh_token(
                await provider.get_client(client_id), fresh["refresh_token"]
            )
            is None
        )


def test_oauth_refresh_session_is_rolling_thirty_days():
    provider = OwnerOAuth(BASE, KEY)
    issued_at = __import__("time").time()
    token = provider.mint("test-client", ["mve:read"])

    assert token.expires_in == OwnerOAuth.ACCESS_TOKEN_TTL_SECONDS
    assert provider.refresh[token.refresh_token].expires_at >= (
        issued_at + OwnerOAuth.REFRESH_TOKEN_TTL_SECONDS - 1
    )
