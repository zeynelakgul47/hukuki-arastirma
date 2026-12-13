"""OAuth-protected remote listener. Local STDIO/8765 remain independent."""

import asyncio
import base64
import json
import math
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, unquote_plus, urlencode, urlparse

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from .config import DATA
from .remote_auth import (
    CLAUDE_REDIRECT_URIS,
    CURSOR_FORM_ACTION_HOPS,
    CURSOR_ORIGINS,
    CURSOR_REDIRECT_URIS,
    GOOGLE_FORM_ACTION_HOPS,
    GOOGLE_REDIRECT_ORIGINS,
    GROK_REDIRECT_URIS,
    LM_STUDIO_REDIRECT_URI,
    NOTION_ORIGINS,
    NOTION_REDIRECT_URIS,
    OwnerOAuth,
    PERPLEXITY_REDIRECT_URIS,
    extra_redirect_uris,
)

# Browser origins allowed to call the OAuth endpoints cross-origin. Every one of
# these still needs the owner key (or a static bearer token) to get access.
CLIENT_ORIGINS = (
    "https://chatgpt.com",
    "https://chat.openai.com",
    "https://claude.ai",
    "https://claude.com",
    "https://grok.com",
    "https://x.ai",
    *NOTION_ORIGINS,
    *CURSOR_ORIGINS,
)
# Loopback callbacks of native clients (Claude Code, LM Studio, MCP Inspector).
LOOPBACK_FORM_ACTIONS = ("http://localhost:*", "http://127.0.0.1:*")
# The Origin header is a CSRF guard for the login form only. Blocking it on the
# OAuth protocol endpoints (register/authorize/token) breaks clients whose
# frontend calls them cross-origin, without adding any real protection.
SENSITIVE_ORIGIN_PATHS = ("/login",)


def bounded_positive_env(name: str, default: int, *, maximum: int) -> int:
    """Keep a malformed optional tuning value from preventing service startup."""
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return min(max(value, 1), maximum)


def extra_origins() -> set[str]:
    return {
        item.strip().rstrip("/")
        for item in os.getenv("MVE_EXTRA_ORIGINS", "").split(",")
        if item.strip()
    }


def form_action_sources() -> str:
    sources = [
        "'self'",
        *CLIENT_ORIGINS,
        *CLAUDE_REDIRECT_URIS,
        *NOTION_REDIRECT_URIS,
        *CURSOR_REDIRECT_URIS,
        *CURSOR_FORM_ACTION_HOPS,
        *GROK_REDIRECT_URIS,
        *PERPLEXITY_REDIRECT_URIS,
        *GOOGLE_REDIRECT_ORIGINS,
        *GOOGLE_FORM_ACTION_HOPS,
        LM_STUDIO_REDIRECT_URI,
        *LOOPBACK_FORM_ACTIONS,
        *sorted(extra_redirect_uris()),
        *sorted(extra_origins()),
    ]
    return " ".join(dict.fromkeys(sources))


class RemoteGuard(BaseHTTPMiddleware):
    def __init__(self, app, public_url):
        super().__init__(app)
        self.public_url = public_url
        self.allowed_origins = {public_url, *CLIENT_ORIGINS, *extra_origins()}
        self.requests = defaultdict(deque)
        self.active = asyncio.Semaphore(
            bounded_positive_env("MVE_MAX_CONCURRENCY", 2, maximum=16)
        )
        # MCP clients may request schemas and make several tool calls together.
        # This remains per-IP and rolling-minute bounded, but avoids rejecting a
        # normal connector bootstrap such as the Grok request burst observed in production.
        self.requests_per_minute = bounded_positive_env(
            "MVE_MAX_REQUESTS_PER_MINUTE", 180, maximum=1000
        )

    async def dispatch(self, request, call_next):
        origin = request.headers.get("origin")
        if (
            origin
            and origin.rstrip("/") not in self.allowed_origins
            and request.url.path in SENSITIVE_ORIGIN_PATHS
        ):
            return JSONResponse({"error": "invalid_origin"}, status_code=403)
        # Uvicorn only trusts the local reverse proxy. Caddy removes any
        # caller-supplied forwarding headers before forwarding the real IP.
        ip = request.client.host if request.client else "unknown"
        current = time.monotonic()
        self.requests = defaultdict(
            deque,
            {k: v for k, v in self.requests.items() if v and v[-1] > current - 60},
        )
        if ip not in self.requests and len(self.requests) >= 1000:
            return JSONResponse({"error": "busy"}, status_code=429)
        queue = self.requests[ip]
        while queue and queue[0] < current - 60:
            queue.popleft()
        if len(queue) >= self.requests_per_minute:
            retry_after = min(60, max(1, math.ceil(60 - (current - queue[0]))))
            return JSONResponse(
                {"error": "rate_limit"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        queue.append(current)
        if request.method == "POST":
            try:
                declared_size = int(request.headers.get("content-length", "0"))
            except ValueError:
                return JSONResponse({"error": "invalid_length"}, status_code=400)
            if declared_size > 65536:
                return JSONResponse({"error": "request_too_large"}, status_code=413)
            size = 0
            chunks = []
            async for chunk in request.stream():
                size += len(chunk)
                if size > 65536:
                    return JSONResponse({"error": "request_too_large"}, status_code=413)
                chunks.append(chunk)
            request._body = b"".join(
                chunks
            )  # Starlette cached request replays this to the SDK.
            if request.url.path == "/token":
                form = parse_qs(request._body.decode("utf-8", errors="replace"))
                if "resource" in form and form["resource"] != [
                    self.public_url + "/mcp"
                ]:
                    return JSONResponse({"error": "invalid_target"}, status_code=400)
        # Only tool executions can be long; token refresh, discovery, health,
        # tools/list and pings must never wait behind two slow searches.
        limited = request.method == "POST" and request.url.path.startswith("/mcp") and (
            b'"tools/call"' in request._body
        )
        if limited:
            try:
                await asyncio.wait_for(self.active.acquire(), 2)
            except TimeoutError:
                return JSONResponse(
                    {"error": "busy"}, status_code=429, headers={"Retry-After": "5"}
                )
        try:
            response = await call_next(request)
        finally:
            if limited:
                self.active.release()
        response.headers["Cache-Control"] = "no-store"
        # no-referrer makes native form POSTs send Origin: null. Keep the
        # login form same-origin without leaking its URL to other origins.
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        # Chrome applies form-action to the 303 OAuth callback as well.
        # Keep this list aligned with remote_auth.allowed_redirect_uri.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; "
            "form-action "
            + form_action_sources()
            + "; frame-ancestors 'none'; base-uri 'none'"
        )
        return response


class RequestAudit(BaseHTTPMiddleware):
    """Record OAuth/discovery traffic so an unknown client can be diagnosed.

    Only the path is written - never the query string, which can carry an
    authorization code or a code challenge.
    """

    PREFIXES = (
        "/register",
        "/authorize",
        "/token",
        "/revoke",
        "/login",
        "/.well-known",
        "/mcp",
        "/health",
    )
    MAX_BYTES = 262144
    KEEP_LINES = 300

    def __init__(self, app, path):
        super().__init__(app)
        self.path = Path(path)

    def _append(self, line: str) -> None:
        try:
            if self.path.exists() and self.path.stat().st_size > self.MAX_BYTES:
                kept = self.path.read_text(encoding="utf-8").splitlines()[-self.KEEP_LINES :]
                self.path.write_text("\n".join(kept) + "\n", encoding="utf-8")
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith(self.PREFIXES):
            self._append(
                "{ts} {method} {path} -> {status} origin={origin} accept={accept} ua={ua}".format(
                    ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    method=request.method,
                    path=path,
                    status=response.status_code,
                    origin=request.headers.get("origin", "-"),
                    accept=(request.headers.get("accept", "-") or "-")[:60],
                    ua=request.headers.get("user-agent", "-")[:70],
                )
            )
        return response


def _json_response_messages(status, payload, extra_headers=()):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
        (b"cache-control", b"no-store"),
        *extra_headers,
    ]
    return (
        {"type": "http.response.start", "status": status, "headers": headers},
        {"type": "http.response.body", "body": body},
    )


class OAuthCompat:
    """Bridge OAuth details the MCP SDK does not implement.

    * ``client_secret_basic`` (RFC 6749 2.3.1, used by Notion): the SDK only
      accepts "none"/"client_secret_post" at /register and reads client
      credentials from the form at /token. Registration is stored as
      ``client_secret_post`` (the same issued secret) and answered as
      ``client_secret_basic``; at /token an ``Authorization: Basic`` header is
      moved into the form fields the SDK reads.
    * Every refused /register is logged with its reason (journal and
      ``oauth-rejected.log``) and answered in RFC 7591 form
      (``{"error": ..., "error_description": ...}``, HTTP 400).

    Request bodies are small here: RemoteGuard (outside) caps them at 64 KB.
    """

    def __init__(self, app, auth):
        self.app = app
        self.auth = auth

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or scope.get("path") not in ("/register", "/token", "/revoke")
        ):
            await self.app(scope, receive, send)
            return
        chunks = []
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return  # client went away; never act on a partial body
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body"):
                break
        body = b"".join(chunks)
        if scope["path"] == "/register":
            await self._register(scope, body, receive, send)
        else:
            await self._client_auth(scope, body, receive, send)

    async def _call(self, scope, body, receive, send):
        headers = [(k, v) for k, v in scope.get("headers", []) if k != b"content-length"]
        headers.append((b"content-length", str(len(body)).encode()))
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()  # e.g. a real disconnect
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app({**scope, "headers": headers}, replay, send)

    @staticmethod
    def _header(scope, name):
        for key, value in scope.get("headers", []):
            if key == name:
                return value.decode("latin-1")
        return ""

    @staticmethod
    async def _capture(call):
        captured = []

        async def capture(message):
            captured.append(message)

        await call(capture)
        start = next((m for m in captured if m["type"] == "http.response.start"), None)
        payload = b"".join(m.get("body", b"") for m in captured if m["type"] == "http.response.body")
        try:
            parsed = json.loads(payload.decode("utf-8")) if payload else None
        except (UnicodeDecodeError, ValueError):
            parsed = None
        return captured, (start["status"] if start else 500), parsed

    async def _reject_registration(self, scope, send, metadata, wants_basic, status, error, description):
        """Log the reason, then answer in RFC 7591 3.2.2 form."""
        details = metadata if isinstance(metadata, dict) else {}
        self.auth.note_registration_rejection(
            "error={error}; neden={reason}; istemci={name}; redirect_uris={uris}; "
            "token_endpoint_auth_method={method}; ua={ua}".format(
                error=error,
                reason=description,
                name=str(details.get("client_name", "-"))[:80],
                uris=json.dumps(details.get("redirect_uris", "-"), ensure_ascii=False)[:400],
                method=(
                    "client_secret_basic"
                    if wants_basic
                    else str(details.get("token_endpoint_auth_method", "-"))[:40]
                ),
                ua=self._header(scope, b"user-agent")[:80] or "-",
            )
        )
        for message in _json_response_messages(status, {"error": error, "error_description": description}):
            await send(message)

    async def _register(self, scope, body, receive, send):
        try:
            metadata = json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, ValueError):
            metadata = None
        if not isinstance(metadata, dict):
            # The SDK would raise on this (HTTP 500, nothing logged).
            await self._reject_registration(
                scope, send, None, False, 400, "invalid_client_metadata",
                "İstek gövdesi geçerli bir JSON nesnesi değil.",
            )
            return
        wants_basic = metadata.get("token_endpoint_auth_method") == "client_secret_basic"
        if wants_basic:
            # Same issued secret; only where the client puts it differs.
            metadata = {**metadata, "token_endpoint_auth_method": "client_secret_post"}
            body = json.dumps(metadata).encode("utf-8")
        captured, status, parsed = await self._capture(
            lambda capture: self._call(scope, body, receive, capture)
        )
        if wants_basic and 200 <= status < 300 and isinstance(parsed, dict):
            parsed["token_endpoint_auth_method"] = "client_secret_basic"
            if parsed.get("client_secret"):
                # RFC 7591 3.2.1: required when a secret is issued; 0 = never expires.
                parsed.setdefault("client_secret_expires_at", 0)
            for message in _json_response_messages(status, parsed):
                await send(message)
            return
        if status < 400:
            # Unchanged SDK answer (Claude.ai and every other existing client).
            for message in captured:
                await send(message)
            return
        error = parsed.get("error") if isinstance(parsed, dict) else None
        description = parsed.get("error_description") if isinstance(parsed, dict) else None
        if status >= 500:
            error, description = "server_error", description or "Sunucu hatası (HTTP %d)." % status
        await self._reject_registration(
            scope, send, metadata, wants_basic, 400 if status < 500 else status,
            error or "invalid_client_metadata",
            description or "İstemci kaydı reddedildi (HTTP %d)." % status,
        )

    async def _client_auth(self, scope, body, receive, send):
        """/token and /revoke: accept client_secret_basic (RFC 6749 2.3.1)."""
        authorization = self._header(scope, b"authorization")
        if not authorization.lower().startswith("basic "):
            await self._call(scope, body, receive, send)
            return
        challenge = ((b"www-authenticate", b'Basic realm="MVE"'),)
        try:
            decoded = base64.b64decode(authorization[6:].strip(), validate=True).decode("utf-8")
            raw_id, raw_secret = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            for message in _json_response_messages(
                401,
                {"error": "invalid_client", "error_description": "Bozuk Basic kimlik bilgisi."},
                challenge,
            ):
                await send(message)
            return
        # RFC 6749 2.3.1: id and secret are form-urlencoded before Base64.
        client_id, client_secret = unquote_plus(raw_id), unquote_plus(raw_secret)
        form = parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True)
        fields = dict(form)
        if fields.get("client_secret"):
            for message in _json_response_messages(
                400,
                {
                    "error": "invalid_request",
                    "error_description": "İstemci kimliği hem Basic başlığında hem gövdede gönderilemez.",
                },
            ):
                await send(message)
            return
        if fields.get("client_id") and fields["client_id"] != client_id:
            for message in _json_response_messages(
                401,
                {"error": "invalid_client", "error_description": "client_id Basic başlığıyla uyuşmuyor."},
                challenge,
            ):
                await send(message)
            return
        form = [(k, v) for k, v in form if k not in ("client_id", "client_secret")]
        form += [("client_id", client_id), ("client_secret", client_secret)]
        captured, status, parsed = await self._capture(
            lambda capture: self._call(scope, urlencode(form).encode("utf-8"), receive, capture)
        )
        if (
            status in (400, 401)
            and isinstance(parsed, dict)
            and parsed.get("error") == "unauthorized_client"
        ):
            # RFC 6749 5.2: a failed Authorization-header authentication is
            # 401 invalid_client with a WWW-Authenticate challenge (the SDK
            # answers its form-based check with 400 unauthorized_client).
            for message in _json_response_messages(
                401,
                {
                    "error": "invalid_client",
                    "error_description": parsed.get("error_description")
                    or "İstemci kimlik doğrulaması başarısız.",
                },
                challenge,
            ):
                await send(message)
            return
        for message in captured:
            await send(message)


class AcceptNormalizer:
    """Always announce both MCP media types to the transport.

    The MCP transport rejects a request with 406 unless the Accept header lists
    the media type it is configured to answer with; clients that send only
    ``text/event-stream`` (or no Accept at all) would never reach the protocol.
    This middleware only relaxes that gate - it never changes the body format.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            raw = b""
            for key, value in scope.get("headers", []):
                if key == b"accept":
                    raw = value
                    break
            text = raw.decode("latin-1")
            lowered = text.lower()
            parts = [piece.strip() for piece in text.split(",") if piece.strip()]
            if "application/json" not in lowered:
                parts.append("application/json")
            if "text/event-stream" not in lowered:
                parts.append("text/event-stream")
            scope = {
                **scope,
                "headers": [
                    (key, value)
                    for key, value in scope.get("headers", [])
                    if key != b"accept"
                ]
                + [(b"accept", ", ".join(parts).encode("latin-1"))],
            }
        await self.app(scope, receive, send)


def create_remote_app(
    mcp,
    public_url,
    owner_key,
    client_store=None,
    static_token_file=None,
    reject_log=None,
    audit_log=None,
):
    parsed = urlparse(public_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username
    ):
        raise ValueError("Public URL, HTTPS kök adres olmalı.")
    public_url = public_url.rstrip("/")
    mcp.auth = OwnerOAuth(
        public_url,
        owner_key,
        client_store=client_store,
        static_token_file=static_token_file,
        reject_log=reject_log,
    )
    app = mcp.http_app(path="/mcp", json_response=True, stateless_http=True)

    async def root(_request):
        return JSONResponse(
            {
                "service": "MVE",
                "ok": True,
                "mcp_endpoint": public_url + "/mcp",
                "authentication": "OAuth 2.1",
                "note": "MCP istemcisine kök adresi değil, mcp_endpoint adresini girin.",
            }
        )

    async def health(_request):
        return JSONResponse(
            {"service": "MVE", "ok": True, "authentication": "OAuth 2.1"}
        )

    async def protected_resource(_request):
        # RFC 9728 allows the well-known suffix to be empty for the origin; some
        # clients probe this bare form before the /mcp form.
        return JSONResponse(
            {
                "resource": public_url + "/mcp",
                "authorization_servers": [public_url + "/"],
                "scopes_supported": ["mve:read"],
                "bearer_methods_supported": ["header"],
            }
        )

    app.routes.append(Route("/", root))
    app.routes.append(Route("/health", health))
    app.routes.append(
        Route("/.well-known/oauth-protected-resource", protected_resource)
    )
    app.routes.append(
        Route("/.well-known/oauth-protected-resource/", protected_resource)
    )
    # Middleware added first is the innermost layer. Accept normalization must
    # stay closest to the MCP routes so that RequestAudit still records exactly
    # what the client sent.
    app.add_middleware(AcceptNormalizer)
    # Inside RemoteGuard (size/rate limits apply first), outside the SDK routes.
    app.add_middleware(OAuthCompat, auth=mcp.auth)
    app.add_middleware(RemoteGuard, public_url=public_url)
    # Outermost of ours, so it also records requests RemoteGuard rejects.
    app.add_middleware(RequestAudit, path=audit_log or DATA / "mve-access.log")
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=[parsed.hostname, "127.0.0.1", "localhost"]
    )
    return app


def main():
    import uvicorn

    from .server import get_mcp_app

    public_url = os.getenv("MVE_PUBLIC_URL")
    if not public_url:
        public_url = json.loads(
            (DATA / "remote-config.json").read_text(encoding="utf-8")
        )["public_url"]
    key_file = Path(os.getenv("MVE_OWNER_KEY_FILE", str(DATA / "mve-owner-key.txt")))
    key = key_file.read_text(encoding="utf-8").strip()
    app = create_remote_app(
        get_mcp_app(),
        public_url,
        key,
        client_store=DATA / "oauth-clients.enc",
        static_token_file=os.getenv(
            "MVE_STATIC_TOKEN_FILE", str(DATA / "mve-api-token.txt")
        ),
        reject_log=DATA / "oauth-rejected.log",
    )
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(os.getenv("MVE_PORT", "8766")),
        access_log=False,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        timeout_graceful_shutdown=90,
    )


if __name__ == "__main__":
    main()
