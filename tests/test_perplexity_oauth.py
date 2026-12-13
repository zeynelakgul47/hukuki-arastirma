"""Perplexity MCP connection: the six callbacks it registers in one request are allowlisted as exact matches."""

import pytest
from test_clients_and_mirror import service

from hukuki_mcp.remote_app import form_action_sources
from hukuki_mcp.remote_auth import allowed_redirect_uri

# Exactly as seen in the live /register log on 2026-11-07 (user agent "Perplexity-MCP/1.0").
PERPLEXITY_REDIRECTS = [
    "https://www.perplexity.ai/rest/connections/oauth_callback",
    "https://www.perplexity.com/rest/connections/oauth_callback",
    "https://enterprise.perplexity.ai/rest/connections/oauth_callback",
    "https://enterprise.perplexity.com/rest/connections/oauth_callback",
    "https://staging.perplexity.ai/rest/connections/oauth_callback",
    "https://staging.perplexity.com/rest/connections/oauth_callback",
]


def test_only_the_exact_perplexity_callbacks_are_allowed():
    for uri in PERPLEXITY_REDIRECTS:
        assert allowed_redirect_uri(uri), uri
    for uri in (
        "https://www.perplexity.ai/evil",
        "https://www.perplexity.ai/rest/connections/oauth_callback/x",
        "https://www.perplexity.ai/rest/connections/oauth_callback?next=https://evil.example",
        "http://www.perplexity.ai/rest/connections/oauth_callback",
        "https://www.perplexity.ai.evil.example/rest/connections/oauth_callback",
        "https://perplexity.ai/rest/connections/oauth_callback",
        "https://evil.perplexity.ai/rest/connections/oauth_callback",
        "https://www.perplexity.net/rest/connections/oauth_callback",
        "https://www.perplexity.ai:8443/rest/connections/oauth_callback",
    ):
        assert not allowed_redirect_uri(uri), uri


def test_login_redirect_to_perplexity_is_allowed_by_csp():
    sources = form_action_sources().split()
    for uri in PERPLEXITY_REDIRECTS:
        assert uri in sources, uri


@pytest.mark.asyncio
async def test_perplexity_registration_as_observed_in_live_log(tmp_path):
    async with service(tmp_path) as (client, _):
        response = await client.post(
            "/register",
            headers={"User-Agent": "Perplexity-MCP/1.0"},
            json={
                "redirect_uris": PERPLEXITY_REDIRECTS,
                "client_name": "Perplexity",
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        assert response.status_code == 201, response.text
        # One unknown callback among valid ones still rejects the whole registration.
        bad = await client.post(
            "/register",
            headers={"User-Agent": "Perplexity-MCP/1.0"},
            json={
                "redirect_uris": [*PERPLEXITY_REDIRECTS, "https://evil.example/cb"],
                "client_name": "Perplexity",
                "token_endpoint_auth_method": "none",
            },
        )
        assert bad.status_code == 400 and bad.json()["error"] == "invalid_redirect_uri", bad.text
