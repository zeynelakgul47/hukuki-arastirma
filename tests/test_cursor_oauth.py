"""Cursor MCP connection: only the exact observed callback is allowlisted."""

import pytest
from test_clients_and_mirror import service

from hukuki_mcp.remote_app import form_action_sources
from hukuki_mcp.remote_auth import allowed_redirect_uri

CURSOR_REDIRECT = "https://www.cursor.com/agents/mcp/oauth/callback"


def test_only_the_exact_cursor_callback_is_allowed():
    assert allowed_redirect_uri(CURSOR_REDIRECT)
    for uri in (
        "https://www.cursor.com/evil",
        "https://www.cursor.com/agents/mcp/oauth/callback/x",
        "https://www.cursor.com/agents/mcp/oauth/callback?next=https://evil.example",
        "http://www.cursor.com/agents/mcp/oauth/callback",
        "https://www.cursor.com.evil.example/agents/mcp/oauth/callback",
        "https://cursor.com/agents/mcp/oauth/callback",
    ):
        assert not allowed_redirect_uri(uri), uri


def test_login_redirect_to_cursor_is_allowed_by_csp():
    sources = form_action_sources().split()
    assert CURSOR_REDIRECT in sources
    # www.cursor.com 308-redirects the callback to the apex host; Chrome blocks
    # that hop unless form-action names it (seen live on 2026-10-29).
    assert "https://cursor.com/agents/mcp/oauth/callback" in sources
    # The hop is CSP-only, never a registrable redirect URI.
    assert not allowed_redirect_uri("https://cursor.com/agents/mcp/oauth/callback")


@pytest.mark.asyncio
async def test_cursor_registration_as_observed_in_live_log(tmp_path):
    async with service(tmp_path) as (client, _):
        response = await client.post(
            "/register",
            headers={"User-Agent": "Cursor/1.0.0"},
            json={
                "redirect_uris": [CURSOR_REDIRECT, "http://localhost:8787/callback"],
                "client_name": "Cursor",
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
    assert response.status_code == 201, response.text
