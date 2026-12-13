"""Client compatibility (Claude, Grok, static token) and archive mirroring."""

import base64
import hashlib
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastmcp import FastMCP

from hukuki_mcp.archive_sync import ArchiveSync, DecisionCandidate
from hukuki_mcp.index import SCHEMA
from hukuki_mcp.mirror import (
    apply_export,
    archive_digest,
    export_synced,
    import_state,
    synced_digest,
)
from hukuki_mcp.remote_app import create_remote_app
from hukuki_mcp.remote_auth import OwnerOAuth, allowed_redirect_uri

BASE = "https://mve.example.com"
KEY = "test-only-owner-key-not-for-real-use"
CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
STATIC_TOKEN = "static-token-for-header-only-clients"
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _empty_archive(path: Path) -> Path:
    """Create an index file with the production schema and no documents."""
    with sqlite3.connect(path) as con:
        con.executescript(SCHEMA)
    return path


def test_redirect_allowlist_covers_supported_clients():
    assert allowed_redirect_uri(CLAUDE_REDIRECT)
    assert allowed_redirect_uri("https://claude.com/api/mcp/auth_callback")
    assert allowed_redirect_uri("https://grok.com/api/mcp/auth_callback")
    # Observed in the live Grok connector request log.
    assert allowed_redirect_uri("https://grok.com/connectors-oauth-exchange-code/")
    assert allowed_redirect_uri("https://x.ai/connectors-oauth-exchange-code/")
    assert allowed_redirect_uri("https://x.ai/oauth/callback")
    assert allowed_redirect_uri("https://accounts.x.ai/connector/oauth/cb")
    assert allowed_redirect_uri("http://localhost:3118/callback")
    assert allowed_redirect_uri("http://127.0.0.1:57661/callback")
    assert allowed_redirect_uri("http://127.0.0.1:33389/mcp-oauth-callback")
    assert allowed_redirect_uri("https://chatgpt.com/connector/oauth/abc")
    # Unknown hosts, plain http and query/fragment smuggling stay rejected.
    assert not allowed_redirect_uri("https://evil.example/callback")
    assert not allowed_redirect_uri("http://claude.ai/api/mcp/auth_callback")
    assert not allowed_redirect_uri("http://127.0.0.1:33389/other-path")
    assert not allowed_redirect_uri("https://chatgpt.com/connector/oauth/abc?x=1")
    assert not allowed_redirect_uri("https://grok.com/evil")
    assert not allowed_redirect_uri("http://grok.com/api/mcp/auth_callback")
    assert not allowed_redirect_uri("https://grok.com.evil.example/api/mcp/cb")


def test_extra_redirect_uri_can_be_added_without_code_change(monkeypatch):
    monkeypatch.setenv("MVE_EXTRA_REDIRECT_URIS", "https://grok.example/oauth/cb")
    assert allowed_redirect_uri("https://grok.example/oauth/cb")
    assert not allowed_redirect_uri("https://grok.example/oauth/other")


@asynccontextmanager
async def service(tmp_path, static_token_file=None, reject_log=None):
    mcp = FastMCP("MVE")

    @mcp.tool()
    def ping() -> str:
        return "ok"

    app = create_remote_app(
        mcp,
        BASE,
        KEY,
        client_store=tmp_path / "oauth-clients.enc",
        static_token_file=static_token_file,
        reject_log=reject_log,
        audit_log=tmp_path / "mve-access.log",
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client,
    ):
        yield client, mcp.auth


@pytest.mark.asyncio
async def test_requests_are_audited_without_leaking_query_strings(tmp_path, monkeypatch):
    async with service(tmp_path) as (client, _):
        await client.get("/.well-known/oauth-authorization-server")
        await client.get("/authorize", params={"client_id": "x", "state": "gizli-durum"})
        await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
    audit = (tmp_path / "mve-access.log").read_text(encoding="utf-8")
    assert "/.well-known/oauth-authorization-server -> 200" in audit
    assert "/authorize -> " in audit
    assert "/mcp -> 401" in audit
    # The audit must show the client's own Accept header, not the normalized one.
    assert "accept=application/json, text/event-stream" in audit
    # Query strings can carry codes and challenges; they must never be recorded.
    assert "gizli-durum" not in audit
    assert "client_id" not in audit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "accept",
    [
        None,
        "text/event-stream",
        "application/json",
        "application/json, text/event-stream",
    ],
)
async def test_mcp_accepts_every_client_accept_header(tmp_path, accept):
    """A missing or single-type Accept header must not produce a 406."""
    token_file = tmp_path / "mve-api-token.txt"
    token_file.write_text(STATIC_TOKEN, encoding="utf-8")
    headers = {
        "Authorization": "Bearer " + STATIC_TOKEN,
        "Content-Type": "application/json",
    }
    if accept:
        headers["Accept"] = accept
    async with service(tmp_path, static_token_file=token_file) as (client, _):
        response = await client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    assert response.status_code == 200, (accept, response.text)
    assert "ping" in response.text


@pytest.mark.asyncio
async def test_metadata_advertises_public_client_auth_method(tmp_path):
    async with service(tmp_path) as (client, _):
        metadata = (await client.get("/.well-known/oauth-authorization-server")).json()
        assert metadata["token_endpoint_auth_methods_supported"] == [
            "none",
            "client_secret_post",
            "client_secret_basic",
        ]
        assert metadata["code_challenge_methods_supported"] == ["S256"]
        assert metadata["registration_endpoint"] == BASE + "/register"


@pytest.mark.asyncio
async def test_root_and_bare_well_known_help_client_setup(tmp_path):
    """URL probes must not fail with 404: connectors validate the address first."""
    async with service(tmp_path) as (client, _):
        root = await client.get("/")
        assert root.status_code == 200
        assert root.json()["mcp_endpoint"] == BASE + "/mcp"
        resource = await client.get("/.well-known/oauth-protected-resource")
        assert resource.status_code == 200
        assert resource.json()["resource"] == BASE + "/mcp"
        assert resource.json()["authorization_servers"] == [BASE + "/"]
        assert (
            await client.get("/.well-known/oauth-protected-resource/")
        ).status_code == 200
        for path in (
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/openid-configuration",
        ):
            variant = await client.get(path)
            assert variant.status_code == 200, path
            assert variant.json()["token_endpoint_auth_methods_supported"] == [
                "none",
                "client_secret_post",
                "client_secret_basic",
            ]
        assert (await client.get("/health")).json()["ok"] is True


@pytest.mark.asyncio
async def test_rejected_redirect_uri_is_logged(tmp_path, caplog):
    reject_log = tmp_path / "oauth-rejected.log"
    async with service(tmp_path, reject_log=reject_log) as (client, _):
        with caplog.at_level("WARNING", logger="mve.oauth"):
            response = await client.post(
                "/register",
                json={
                    "redirect_uris": ["https://bilinmeyen.example/oauth/cb"],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                },
            )
    assert response.status_code == 400
    assert "https://bilinmeyen.example/oauth/cb" in caplog.text
    # The operator needs the exact URI even when application logging is muted.
    logged = reject_log.read_text(encoding="utf-8")
    assert "https://bilinmeyen.example/oauth/cb" in logged
    assert "error=invalid_redirect_uri" in logged
    # RFC 7591 3.2.2: JSON body with error and error_description.
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"] == "invalid_redirect_uri"
    assert "https://bilinmeyen.example/oauth/cb" in response.json()["error_description"]


@pytest.mark.asyncio
async def test_claude_public_client_registers_and_calls_tool(tmp_path):
    async with service(tmp_path) as (client, _):
        registration = await client.post(
            "/register",
            json={
                "redirect_uris": [CLAUDE_REDIRECT],
                "client_name": "Claude",
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "scope": "mve:read",
            },
        )
        assert registration.status_code == 201, registration.text
        client_id = registration.json()["client_id"]
        verifier = "verifier-" + "y" * 40
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        auth = await client.get(
            "/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": CLAUDE_REDIRECT,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "mve:read",
                "state": "claude-state",
                "resource": BASE + "/mcp",
            },
        )
        assert auth.status_code == 302, auth.text
        login = await client.get(auth.headers["location"])
        import re

        fields = dict(re.findall(r'name="(request|csrf)" value="([^"]+)"', login.text))
        response = await client.post(
            "/login", data={**fields, "key": KEY}, headers={"Origin": BASE}
        )
        assert response.status_code == 303, response.text
        code = httpx.URL(response.headers["location"]).params["code"]
        token = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": CLAUDE_REDIRECT,
                "resource": BASE + "/mcp",
            },
        )
        assert token.status_code == 200, token.text
        access = token.json()["access_token"]
        call = await client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": "Bearer " + access},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ping", "arguments": {}}},
        )
        assert call.status_code == 200, call.text
        assert "ok" in call.text


@pytest.mark.asyncio
async def test_static_token_is_accepted_without_oauth(tmp_path):
    token_file = tmp_path / "mve-api-token.txt"
    token_file.write_text(STATIC_TOKEN, encoding="utf-8")
    async with service(tmp_path, static_token_file=token_file) as (client, provider):
        accepted = await client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": "Bearer " + STATIC_TOKEN},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                  "params": {"name": "ping", "arguments": {}}},
        )
        assert accepted.status_code == 200, accepted.text
        # A short/damaged token file must not be silently accepted.
        assert await provider.load_access_token(STATIC_TOKEN) is not None
        assert await provider.load_access_token(STATIC_TOKEN + "x") is None


@pytest.mark.asyncio
async def test_corrupt_client_store_does_not_stop_startup(tmp_path):
    store = tmp_path / "oauth-clients.enc"
    store.write_bytes(b"not-a-fernet-payload")
    provider = OwnerOAuth(BASE, KEY, client_store=store)
    assert provider.clients == {}
    assert provider.store_error is not None


def _seeded_remote_state(tmp_path: Path) -> Path:
    """Build a VPS-like state database with one applied document."""
    _empty_archive(tmp_path / "remote-archive.sqlite")
    archive = ArchiveSync(tmp_path / "remote-archive.sqlite", tmp_path / "remote-state.sqlite")
    run_id = archive.start_run("incremental:yargitay:2026-05-07")
    candidate = DecisionCandidate(
        source="yargitay",
        document_id="1223792600",
        court="9. Hukuk Dairesi",
        esas_no="2025/1234",
        karar_no="2026/5678",
        karar_tarihi="2026-05-06",
        text="Tahliye taahhüdüne dayalı tahliye istemi incelenmiştir.",
    )
    archive.stage(run_id, [candidate])
    archive.apply(run_id)
    return archive.state_path


def test_mirror_import_mirrors_bookkeeping_without_inserting_documents(tmp_path):
    remote_state = _seeded_remote_state(tmp_path)
    local_archive = _empty_archive(tmp_path / "local-archive.sqlite")
    local_state = tmp_path / "local-state.sqlite"
    first = import_state(remote_state, archive=local_archive, state=local_state)
    assert first["applied_in_remote_archive"] == 1
    # Documents only arrive through apply_export, never through import_state.
    with sqlite3.connect(local_archive) as con:
        assert con.execute("SELECT count(*) FROM docs").fetchone()[0] == 0
    with sqlite3.connect(local_state) as con:
        assert con.execute("SELECT status FROM candidates").fetchone()[0] == "applied"
    second = import_state(remote_state, archive=local_archive, state=local_state)
    assert second["applied_in_remote_archive"] == 1


def test_staged_but_unapplied_remote_candidates_stay_unapplied(tmp_path):
    """A run the VPS merely staged must not add documents to the local archive."""
    _empty_archive(tmp_path / "remote-archive.sqlite")
    remote = ArchiveSync(tmp_path / "remote-archive.sqlite", tmp_path / "remote-state.sqlite")
    run_id = remote.start_run("incremental:emsal:2026-06-10")
    remote.stage(
        run_id,
        [
            DecisionCandidate(
                source="emsal",
                document_id="999",
                court="İstanbul Bölge Adliye Mahkemesi",
                karar_tarihi="2026-06-10",
                text="Yalnız hazırlanmış, uygulanmamış metin.",
            )
        ],
    )
    local_archive = _empty_archive(tmp_path / "local-archive.sqlite")
    local_state = tmp_path / "local-state.sqlite"
    import_state(remote.state_path, archive=local_archive, state=local_state)
    with sqlite3.connect(local_archive) as con:
        assert con.execute("SELECT count(*) FROM docs").fetchone()[0] == 0
    with sqlite3.connect(local_state) as con:
        assert con.execute("SELECT status FROM candidates").fetchone()[0] == "new"


def test_mirror_dry_run_writes_nothing(tmp_path):
    remote_state = _seeded_remote_state(tmp_path)
    local_archive = _empty_archive(tmp_path / "local-archive.sqlite")
    local_state = tmp_path / "local-state.sqlite"
    ArchiveSync(local_archive, local_state)
    report = import_state(
        remote_state, archive=local_archive, state=local_state, dry_run=True
    )
    assert report["dry_run"] is True
    with sqlite3.connect(local_archive) as con:
        assert con.execute("SELECT count(*) FROM docs").fetchone()[0] == 0
    with sqlite3.connect(local_state) as con:
        assert con.execute("SELECT count(*) FROM candidates").fetchone()[0] == 0


def test_archive_digest_tracks_content_changes(tmp_path):
    _empty_archive(tmp_path / "digest-archive.sqlite")
    archive = ArchiveSync(tmp_path / "digest-archive.sqlite", tmp_path / "digest-state.sqlite")
    run_id = archive.start_run("test")
    archive.stage(
        run_id,
        [
            DecisionCandidate(
                source="danistay",
                document_id="77",
                court="10. Daire",
                karar_tarihi="2026-01-01",
                text="Birinci metin.",
            )
        ],
    )
    archive.apply(run_id)
    before = archive_digest(archive.archive_path)
    run_id2 = archive.start_run("test2")
    archive.stage(
        run_id2,
        [
            DecisionCandidate(
                source="danistay",
                document_id="78",
                court="10. Daire",
                karar_tarihi="2026-01-02",
                text="İkinci metin.",
            )
        ],
    )
    archive.apply(run_id2)
    after = archive_digest(archive.archive_path)
    assert after["documents"] == before["documents"] + 1
    assert after["digest"] != before["digest"]
    # Repeating the digest on unchanged content must return the same value.
    assert after["digest"] == archive_digest(archive.archive_path)["digest"]


def test_bounded_digest_ignores_rows_appended_after_the_export(tmp_path):
    _empty_archive(tmp_path / "remote.sqlite")
    remote = ArchiveSync(tmp_path / "remote.sqlite", tmp_path / "remote-state.sqlite")

    def add(doc_id):
        run_id = remote.start_run()
        remote.stage(run_id, [DecisionCandidate(source="danistay", document_id=doc_id,
                                                court="10. Daire", karar_tarihi="2026-01-01",
                                                text="Metin " + doc_id)])
        remote.apply(run_id)

    add("1")
    export = tmp_path / "export.jsonl"
    with export.open("w", encoding="utf-8") as handle:
        export_synced(remote.archive_path, handle)
    local_archive = _empty_archive(tmp_path / "local.sqlite")
    applied = apply_export(export, archive=local_archive, state=tmp_path / "local-state.sqlite")
    add("2")  # the VPS keeps writing after the export
    bound = applied["max_remote_rowid"]
    assert archive_digest(local_archive)["digest"] == archive_digest(
        remote.archive_path, max_rowid=bound
    )["digest"]
    assert synced_digest(local_archive) == synced_digest(remote.archive_path, max_rowid=bound)
    assert archive_digest(local_archive)["digest"] != archive_digest(remote.archive_path)["digest"]


def test_export_then_apply_gives_identical_documents(tmp_path):
    remote_state = _seeded_remote_state(tmp_path)
    remote_archive = tmp_path / "remote-archive.sqlite"
    assert sqlite3.connect(remote_state)  # state DB exists as well
    export_path = tmp_path / "synced-docs.jsonl"
    with export_path.open("w", encoding="utf-8") as handle:
        assert export_synced(remote_archive, handle) == 1

    local_archive = _empty_archive(tmp_path / "local-archive.sqlite")
    local_state = tmp_path / "local-state.sqlite"
    first = apply_export(export_path, archive=local_archive, state=local_state)
    assert {k: first[k] for k in ("scanned", "inserted", "skipped")} == {
        "scanned": 1, "inserted": 1, "skipped": 0,
    }
    assert first["max_remote_rowid"] > 0
    # An incremental export after that rowid carries nothing new.
    later = tmp_path / "later.jsonl"
    with later.open("w", encoding="utf-8") as handle:
        assert export_synced(remote_archive, handle, after_rowid=first["max_remote_rowid"]) == 0
    assert synced_digest(local_archive) == synced_digest(remote_archive)
    assert (
        archive_digest(local_archive)["digest"] == archive_digest(remote_archive)["digest"]
    )
    # Repeating the import must not duplicate anything.
    second = apply_export(export_path, archive=local_archive, state=local_state)
    assert {k: second[k] for k in ("scanned", "inserted", "skipped")} == {
        "scanned": 1, "inserted": 0, "skipped": 1,
    }
    with sqlite3.connect(local_archive) as con:
        note = con.execute("SELECT quality_note FROM docs").fetchone()[0]
        run_id = con.execute("SELECT run_id FROM sync_documents").fetchone()[0]
    assert note.startswith("bedesten_sync:")
    assert run_id == note.split("bedesten_sync:", 1)[1]
    # status() must expose corpus and sync-added documents separately.
    from hukuki_mcp.index import ArchiveIndex

    status = ArchiveIndex(local_archive).status()
    assert status["documents"] == 1
    assert status["synced_documents"] == 1
