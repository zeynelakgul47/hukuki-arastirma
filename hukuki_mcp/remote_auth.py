"""Single-owner OAuth for remote MCP, using the MCP SDK protocol handlers."""

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from fastmcp.server.auth import OAuthProvider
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
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route


CHATGPT_REDIRECT_HOSTS = ("chatgpt.com", "chat.openai.com")
LM_STUDIO_REDIRECT_URI = "http://127.0.0.1:33389/mcp-oauth-callback"
# Claude's hosted surfaces (Claude.ai web, Desktop, mobile, Cowork) register this
# exact redirect URI; Claude Code uses an RFC 8252 loopback redirect instead.
CLAUDE_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)
# Grok/xAI custom MCP connectors. The callback below was observed in the live
# request log (POST /register, user agent "Grok"); sibling paths on the same
# vendor hosts stay allowed and rejected URIs are recorded for the operator.
GROK_REDIRECT_URIS = (
    "https://grok.com/connectors-oauth-exchange-code/",
    "https://grok.com/connectors-oauth-exchange-code",
    "https://x.ai/connectors-oauth-exchange-code/",
)
GROK_REDIRECT_HOSTS = ("grok.com", "x.ai", "accounts.x.ai")
# Notion custom MCP connections (user agent "Notion-MCP-Client/1.0"). Exact
# callback observed in the live /register log on 2026-10-24; no host wildcard.
NOTION_REDIRECT_URIS = ("https://app.notion.com/workflows/mcp/oauth/callback",)
NOTION_ORIGINS = ("https://app.notion.com",)
# Cursor (user agent "Cursor/1.0.0"). Exact callback observed in the live
# /register log on 2026-10-28; its loopback alternative is already covered.
CURSOR_REDIRECT_URIS = ("https://www.cursor.com/agents/mcp/oauth/callback",)
CURSOR_ORIGINS = ("https://www.cursor.com",)
# www.cursor.com answers that callback with a 308 to the apex host. Chrome checks
# form-action on every hop after the login POST, so the CSP must name this hop
# too (CSP only: it is never accepted as a registered redirect URI).
CURSOR_FORM_ACTION_HOPS = ("https://cursor.com/agents/mcp/oauth/callback",)
# Perplexity custom MCP connectors (user agent "Perplexity-MCP/1.0", public client, auth method "none").
# One POST /register sends all six callbacks below (observed in the live log on 2026-11-07) and every
# listed URI must be allowed, so the production hosts and the vendor's staging hosts are exact matches.
# No host or prefix wildcard.
PERPLEXITY_REDIRECT_URIS = tuple(
    f"https://{sub}.perplexity.{tld}/rest/connections/oauth_callback"
    for sub in ("www", "enterprise", "staging")
    for tld in ("ai", "com")
)
# Google Gemini custom MCP connectors (user agent "OpenAuth", auth method client_secret_post).
# Observed in the live /register log on 2026-11-16: three Google redirect hosts, each with
# /r/ and /a/ paths ending in a per-user id ("user_bound_custom-mcp-<hex>"). Exact hosts,
# strict path shape; no other Google host or path is accepted.
GOOGLE_REDIRECT_HOSTS = (
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
)
GOOGLE_REDIRECT_ORIGINS = tuple(f"https://{host}" for host in GOOGLE_REDIRECT_HOSTS)
# Google's redirect service may forward the callback to another Google host after the login POST;
# Chrome applies form-action to every hop, so the CSP (only the CSP, never a registered redirect
# URI) allows Google's own domains.
GOOGLE_FORM_ACTION_HOPS = ("https://*.google.com", "https://*.googleusercontent.com")
GOOGLE_REDIRECT_PATH = re.compile(r"/[ra]/user_bound_custom-mcp-[0-9a-f]{8,64}")
GROK_REDIRECT_PREFIXES = (
    "/api/",
    "/oauth/",
    "/connector",
    "/connectors-",
    "/mcp/",
    "/callback",
)
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
LOOPBACK_CALLBACK_PATHS = ("/callback", "/mcp-oauth-callback", "/oauth/callback")
log = logging.getLogger("mve.oauth")


def extra_redirect_uris() -> set[str]:
    """Exact redirect URIs added by the operator without a code change."""
    return {
        item.strip()
        for item in os.getenv("MVE_EXTRA_REDIRECT_URIS", "").split(",")
        if item.strip()
    }


def allowed_redirect_uri(uri: str) -> bool:
    """Allow known MCP client callbacks; never accept arbitrary URLs."""
    if uri in extra_redirect_uris():
        return True
    if (
        uri in CLAUDE_REDIRECT_URIS
        or uri in NOTION_REDIRECT_URIS
        or uri in CURSOR_REDIRECT_URIS
        or uri in GROK_REDIRECT_URIS
        or uri in PERPLEXITY_REDIRECT_URIS
        or uri == LM_STUDIO_REDIRECT_URI
    ):
        return True
    parsed = urlparse(uri)
    if (
        parsed.scheme == "https"
        and parsed.hostname in GOOGLE_REDIRECT_HOSTS
        and parsed.port in (None, 443)
        and GOOGLE_REDIRECT_PATH.fullmatch(parsed.path)
        and not parsed.params
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
        and not parsed.query
    ):
        return True
    if (
        parsed.scheme == "https"
        and parsed.hostname in GROK_REDIRECT_HOSTS
        and parsed.port in (None, 443)
        and parsed.path.startswith(GROK_REDIRECT_PREFIXES)
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
        and not parsed.query
    ):
        return True
    if (
        parsed.scheme in ("http", "https")
        and parsed.hostname in LOOPBACK_HOSTS
        and parsed.path in LOOPBACK_CALLBACK_PATHS
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
        and not parsed.query
    ):
        # RFC 8252 native-app loopback redirect: the port is chosen by the client.
        return True
    return (
        parsed.scheme == "https"
        and parsed.hostname in CHATGPT_REDIRECT_HOSTS
        and parsed.port in (None, 443)
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
        and not parsed.query
        and parsed.path.startswith(("/connector/oauth/", "/aip/"))
    )


class OwnerOAuth(OAuthProvider):
    # ChatGPT refreshes access credentials when it needs to use the connector.
    # The refresh session must outlive short-lived access tokens and routine MVE
    # deployments, otherwise a healthy remote server looks disconnected to the user.
    ACCESS_TOKEN_TTL_SECONDS = 60 * 60
    REFRESH_TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30
    # Advertised so public clients (Claude, Grok, Inspector) that register with
    # token_endpoint_auth_method="none" are not rejected by the SDK metadata.
    # client_secret_basic (Notion) is translated by remote_app.OAuthCompat: the
    # SDK itself only knows "none"/"client_secret_post".
    TOKEN_ENDPOINT_AUTH_METHODS = ["none", "client_secret_post", "client_secret_basic"]
    STORED_AUTH_METHODS = ("none", "client_secret_post")

    def __init__(
        self,
        base_url,
        owner_key,
        client_store=None,
        static_token_file=None,
        reject_log=None,
    ):
        if not base_url.startswith("https://") or len(owner_key) < 24:
            raise ValueError(
                "HTTPS adresi ve en az 24 karakterlik rastgele giriş anahtarı gerekli."
            )
        self.public_url = base_url.rstrip("/")
        self.resource = self.public_url + "/mcp"
        self.key_hash = hashlib.sha256(owner_key.encode()).digest()
        self.clients, self.pending, self.codes = {}, {}, {}
        self.access, self.refresh = {}, {}
        self.failures = []
        self.client_store = client_store
        self.reject_log = Path(reject_log) if reject_log else None
        self.store_error = None
        # Optional long-lived bearer token for clients that can send a static
        # Authorization header but cannot complete an interactive OAuth flow.
        self.static_token_hash = None
        if static_token_file is not None:
            token_path = Path(static_token_file)
            if token_path.is_file():
                static_token = token_path.read_text(encoding="utf-8").strip()
                if len(static_token) < 24:
                    raise ValueError("Statik erişim anahtarı en az 24 karakter olmalı.")
                self.static_token_hash = hashlib.sha256(
                    static_token.encode()
                ).digest()
        self.client_cipher = Fernet(
            base64.urlsafe_b64encode(
                hashlib.sha256(b"MVE OAuth clients\0" + owner_key.encode()).digest()
            )
        )
        if client_store is not None and client_store.exists():
            saved = self._load_saved_store()
            if saved and saved.get("public_url") == self.public_url:
                self.clients = {
                    k: OAuthClientInformationFull.model_validate(v)
                    for k, v in saved["clients"].items()
                }
                self.codes = {
                    k: AuthorizationCode.model_validate(v)
                    for k, v in saved.get("codes", {}).items()
                }
                self.access = {
                    k: AccessToken.model_validate(v)
                    for k, v in saved.get("access", {}).items()
                }
                self.refresh = {
                    k: RefreshToken.model_validate(v)
                    for k, v in saved.get("refresh", {}).items()
                }
                self.pending = {
                    k: {
                        **v,
                        "client": self.clients[v["client_id"]],
                        "params": AuthorizationParams.model_validate(v["params"]),
                    }
                    for k, v in saved.get("pending", {}).items()
                    if v["client_id"] in self.clients
                }
                self.failures = saved.get("failures", [])
                self.clean()
        super().__init__(
            base_url=self.public_url,
            required_scopes=["mve:read"],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=["mve:read"], default_scopes=["mve:read"]
            ),
            revocation_options=RevocationOptions(enabled=True),
        )

    def _load_saved_store(self):
        """Read the encrypted client store; a damaged or key-mismatched file must
        never stop the service from starting (that would leave it unreachable)."""
        try:
            return json.loads(self.client_cipher.decrypt(self.client_store.read_bytes()))
        except Exception as exc:  # noqa: BLE001 - any failure means "start empty"
            self.store_error = type(exc).__name__
            return None

    async def load_access_token(self, token):
        if self.static_token_hash is not None and hmac.compare_digest(
            hashlib.sha256(token.encode()).digest(), self.static_token_hash
        ):
            return AccessToken(
                token=token,
                client_id="static-owner",
                scopes=["mve:read"],
                expires_at=int(time.time()) + 10 * 365 * 24 * 60 * 60,
                resource=self.resource,
            )
        access = self.access.get(token)
        return (
            access
            if access
            and access.expires_at > time.time()
            and access.resource == self.resource
            else None
        )

    def clean(self):
        current = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v["expires"] > current}
        self.codes = {k: v for k, v in self.codes.items() if v.expires_at > current}
        self.access = {k: v for k, v in self.access.items() if v.expires_at > current}
        self.refresh = {k: v for k, v in self.refresh.items() if v.expires_at > current}

    async def get_client(self, client_id):
        return self.clients.get(client_id)

    def save_clients(self):
        if self.client_store is None:
            return
        self.client_store.parent.mkdir(parents=True, exist_ok=True)
        saved = {
            "version": 2,
            "public_url": self.public_url,
            "clients": {k: v.model_dump(mode="json") for k, v in self.clients.items()},
            "pending": {
                k: {
                    "client_id": v["client"].client_id,
                    "params": v["params"].model_dump(mode="json"),
                    "expires": v["expires"],
                    "csrf": v.get("csrf", ""),
                }
                for k, v in self.pending.items()
            },
            "codes": {k: v.model_dump(mode="json") for k, v in self.codes.items()},
            "access": {k: v.model_dump(mode="json") for k, v in self.access.items()},
            "refresh": {k: v.model_dump(mode="json") for k, v in self.refresh.items()},
            "failures": self.failures,
        }
        temporary = self.client_store.with_suffix(".tmp")
        temporary.write_bytes(self.client_cipher.encrypt(json.dumps(saved).encode()))
        temporary.replace(self.client_store)

    async def register_client(self, client_info):
        # Every rejection is logged once, with its reason, by
        # remote_app.OAuthCompat (it also sees the SDK's own validation errors).
        if len(self.clients) >= 100:
            raise RegistrationError(
                "invalid_client_metadata",
                "Kayıtlı istemci sınırı (100) doldu; eski bağlantıları kaldırın.",
            )
        if not client_info.redirect_uris:
            raise RegistrationError(
                "invalid_redirect_uri", "redirect_uris boş; en az bir dönüş adresi gerekli."
            )
        for uri in client_info.redirect_uris:
            if not allowed_redirect_uri(str(uri)):
                raise RegistrationError(
                    "invalid_redirect_uri",
                    "İzin listesinde olmayan OAuth dönüş adresi: " + str(uri)[:200],
                )
        if client_info.token_endpoint_auth_method not in self.STORED_AUTH_METHODS:
            raise RegistrationError(
                "invalid_client_metadata",
                "Desteklenmeyen token_endpoint_auth_method: "
                + str(client_info.token_endpoint_auth_method)
                + " (desteklenenler: " + ", ".join(self.TOKEN_ENDPOINT_AUTH_METHODS) + ")",
            )
        self.clients[client_info.client_id] = client_info
        self.save_clients()

    def note_registration_rejection(self, text: str) -> None:
        """Record why a /register request was refused, for the operator.

        Goes to the service journal (logger ``mve.oauth``) and to a small
        bounded file (``oauth-rejected.log``) so an unknown client's callback
        or metadata can be allowlisted later.
        """
        # Any non-printable character (also \x85,   ... which splitlines()
        # treats as line breaks) becomes a space: one rejection = one log line.
        text = "".join(c if c.isprintable() else " " for c in str(text)[:900])
        log.warning("MVE /register reddedildi: %s", text)
        if self.reject_log is None:
            return
        try:
            previous = (
                self.reject_log.read_text(encoding="utf-8").splitlines()
                if self.reject_log.exists()
                else []
            )
            previous.append(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + text)
            self.reject_log.write_text("\n".join(previous[-50:]) + "\n", encoding="utf-8")
        except OSError:
            pass

    async def authorize(self, client, params):
        self.clean()
        if params.resource and params.resource.rstrip("/") != self.resource:
            raise AuthorizeError("invalid_request", "Yanlış resource.")
        if len(self.pending) >= 100:
            raise AuthorizeError("temporarily_unavailable", "Giriş talebi sınırı.")
        params.resource = self.resource
        request_id = secrets.token_urlsafe(32)
        self.pending[request_id] = {
            "client": client,
            "params": params,
            "expires": time.time() + 600,
        }
        self.save_clients()
        return self.public_url + "/login?request=" + request_id

    async def login(self, request):
        self.clean()
        form = (
            await request.form() if request.method == "POST" else request.query_params
        )
        request_id = str(form.get("request", ""))
        pending = self.pending.get(request_id)
        if not pending:
            return HTMLResponse(
                "Bağlantı isteği sona erdi ya da zaten kullanıldı. "
                "Bağlandığınız uygulamadan (Claude, ChatGPT, Cursor…) yeniden bağlanın.",
                status_code=400,
            )
        if request.method == "POST":
            csrf = str(form.get("csrf", ""))
            if (
                not csrf
                or not hmac.compare_digest(csrf, request.cookies.get("mve_login", ""))
                or not hmac.compare_digest(csrf, pending.get("csrf", ""))
            ):
                return HTMLResponse(
                    "Giriş doğrulaması başarısız. Yeniden bağlanın.", status_code=403
                )
            self.failures = [t for t in self.failures if t > time.time() - 60]
            if len(self.failures) >= 8:
                return HTMLResponse(
                    "Bir dakika sonra yeniden deneyin.",
                    status_code=429,
                    headers={"Retry-After": "60"},
                )
            supplied = hashlib.sha256(str(form.get("key", "")).encode()).digest()
            if not hmac.compare_digest(supplied, self.key_hash):
                self.failures.append(time.time())
                self.save_clients()
                return HTMLResponse(
                    "MVE giriş anahtarı yanlış. Geri dönüp yeniden deneyin.",
                    status_code=401,
                )
            # No await between consuming the request and issuing its one-time code.
            self.pending.pop(request_id)
            params, client = pending["params"], pending["client"]
            code = secrets.token_urlsafe(32)
            self.codes[code] = AuthorizationCode(
                code=code,
                expires_at=time.time() + 120,
                client_id=client.client_id,
                scopes=params.scopes or ["mve:read"],
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=self.resource,
            )
            self.save_clients()
            response = RedirectResponse(
                construct_redirect_uri(
                    str(params.redirect_uri), code=code, state=params.state
                ),
                status_code=303,
            )
            response.delete_cookie(
                "mve_login", secure=True, httponly=True, samesite="lax"
            )
            return response
        csrf = secrets.token_urlsafe(32)
        pending["csrf"] = csrf
        self.save_clients()
        client_name = html.escape(pending["client"].client_name or "ChatGPT")
        destination = html.escape(str(pending["params"].redirect_uri))
        response = HTMLResponse(f"""<!doctype html><html lang="tr"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>MVE bağlantısı</title>
<body style="font:17px system-ui;max-width:480px;margin:60px auto;padding:24px">
<h1>MVE</h1><p>Kişisel hukuk araştırma sunucunuza bağlanın.</p>
<p>Bağlantı mahkeme, kurum ve mevzuat aramalarını kullanabilir.</p>
<p>İstemci: <strong>{client_name}</strong><br><small>Dönüş adresi: {destination}</small></p>
<form method="post" action="/login"><input type="hidden" name="request" value="{request_id}">
<input type="hidden" name="csrf" value="{csrf}"><label>MVE giriş anahtarı<br>
<input name="key" type="password" required autocomplete="current-password" style="width:100%;padding:12px;box-sizing:border-box;margin:12px 0"></label>
<button type="submit" style="padding:12px 24px">MVE'ye bağlan</button></form>
<p><small>İstemci parolanızı değil, MVE için oluşturulan kişisel anahtarı girin.</small></p></body></html>""")
        response.set_cookie(
            "mve_login", csrf, max_age=600, secure=True, httponly=True, samesite="lax"
        )
        return response

    async def load_authorization_code(self, client, authorization_code):
        code = self.codes.get(authorization_code)
        return (
            code
            if code
            and code.client_id == client.client_id
            and code.expires_at > time.time()
            else None
        )

    def mint(self, client_id, scopes):
        self.clean()
        if len(self.refresh) >= 100:
            self.save_clients()
            raise TokenError(
                "invalid_grant",
                "Oturum sınırı doldu; eski bağlantıları iptal edin veya sürelerinin dolmasını bekleyin.",
            )
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.access[access] = AccessToken(
            token=access,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(time.time()) + self.ACCESS_TOKEN_TTL_SECONDS,
            resource=self.resource,
        )
        self.refresh[refresh] = RefreshToken(
            token=refresh,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(time.time()) + self.REFRESH_TOKEN_TTL_SECONDS,
        )
        self.save_clients()
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=self.ACCESS_TOKEN_TTL_SECONDS,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def exchange_authorization_code(self, client, authorization_code):
        code = self.codes.pop(authorization_code.code, None)
        if (
            not code
            or code.client_id != client.client_id
            or code.expires_at <= time.time()
        ):
            raise TokenError("invalid_grant", "Kod kullanılmış veya süresi dolmuş.")
        return self.mint(client.client_id, code.scopes)

    async def load_refresh_token(self, client, refresh_token):
        token = self.refresh.get(refresh_token)
        return (
            token
            if token
            and token.client_id == client.client_id
            and token.expires_at > time.time()
            else None
        )

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        token = self.refresh.get(refresh_token.token)
        if (
            not token
            or token.expires_at <= time.time()
            or token.client_id != client.client_id
            or not set(scopes) <= set(token.scopes)
        ):
            raise TokenError("invalid_grant", "Geçersiz yenileme anahtarı.")
        self.refresh.pop(refresh_token.token)
        return self.mint(client.client_id, scopes)

    async def revoke_token(self, token):
        self.access = {
            k: v for k, v in self.access.items() if v.client_id != token.client_id
        }
        self.refresh = {
            k: v for k, v in self.refresh.items() if v.client_id != token.client_id
        }
        self.save_clients()

    def get_routes(self, mcp_path=None):
        """OAuth routes with one correction: the SDK only advertises
        ``token_endpoint_auth_methods_supported=["client_secret_post"]``, which
        makes public clients (Claude, Grok, Inspector) that register with PKCE
        and ``none`` refuse to continue. Serve the same metadata with both."""
        routes = super().get_routes(mcp_path)
        login = Route("/login", self.login, methods=["GET", "POST"])
        try:
            from mcp.server.auth.routes import build_metadata

            metadata = build_metadata(
                self.base_url,
                self.service_documentation_url,
                self.client_registration_options,
                self.revocation_options,
            ).model_copy(
                update={
                    "token_endpoint_auth_methods_supported": list(
                        self.TOKEN_ENDPOINT_AUTH_METHODS
                    )
                }
            )
        except Exception:  # noqa: BLE001 - keep the stock route if internals move
            return [*routes, login]

        kept = [
            route
            for route in routes
            if getattr(route, "path", None)
            != "/.well-known/oauth-authorization-server"
        ]

        async def metadata_endpoint(_request):
            return JSONResponse(
                metadata.model_dump(exclude_none=True, mode="json"),
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, OPTIONS",
                    "Access-Control-Allow-Headers": "*",
                },
            )

        return [
            Route(
                "/.well-known/oauth-authorization-server",
                endpoint=metadata_endpoint,
                methods=["GET", "OPTIONS"],
            ),
            # Clients differ in how they derive the metadata URL: some append
            # the MCP path, others probe the OIDC document. Serve the same
            # document on every variant so discovery never 404s.
            Route(
                "/.well-known/oauth-authorization-server/mcp",
                endpoint=metadata_endpoint,
                methods=["GET", "OPTIONS"],
            ),
            Route(
                "/.well-known/openid-configuration",
                endpoint=metadata_endpoint,
                methods=["GET", "OPTIONS"],
            ),
            *kept,
            login,
        ]
