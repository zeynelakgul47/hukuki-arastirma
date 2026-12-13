from hukuki_mcp.remote_app import form_action_sources
from hukuki_mcp.remote_auth import allowed_redirect_uri

ID = "12e0d4a6f2f8760a9f8d61a9"


def test_google_gemini_redirects_allowed():
    for host in ("oauth-redirect", "oauth-redirect-sandbox", "oauth-redirect-test"):
        for kind in ("r", "a"):
            uri = f"https://{host}.googleusercontent.com/{kind}/user_bound_custom-mcp-{ID}"
            assert allowed_redirect_uri(uri), uri


def test_google_lookalikes_rejected():
    for uri in (
        f"http://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-{ID}",
        f"https://oauth-redirect.googleusercontent.com.evil.example/r/user_bound_custom-mcp-{ID}",
        f"https://evil.googleusercontent.com/r/user_bound_custom-mcp-{ID}",
        "https://oauth-redirect.googleusercontent.com/r/other-path",
        "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-",
        f"https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-{ID}?x=1",
        f"https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-{ID}/extra",
        f"https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-{ID};p",
        f"https://u@oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-{ID}",
    ):
        assert not allowed_redirect_uri(uri), uri


def test_google_origins_in_form_action():
    sources = form_action_sources().split()
    assert "https://oauth-redirect.googleusercontent.com" in sources
    assert "https://oauth-redirect-sandbox.googleusercontent.com" in sources


def test_google_hops_only_in_csp_not_redirect_allowlist():
    sources = form_action_sources().split()
    assert "https://*.google.com" in sources
    assert not allowed_redirect_uri("https://accounts.google.com/o/oauth2/auth")
    assert not allowed_redirect_uri("https://gemini.google.com/callback")
