"""Usage log: tool names and outcomes are recorded, query text never is."""

import asyncio
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP

from hukuki_mcp.compact import CompactResponses
from hukuki_mcp.usage import UsageLog, UsageStore, format_summary, summary

ROOT = Path(__file__).resolve().parent.parent


def make_app(path):
    app = FastMCP("t")

    @app.tool()
    def ictihat_ara(query: str = "", kaynak: str = "otomatik") -> dict:
        return {"results": [{"id": "yargitay:1"}] if query != "bos" else [], "partial": False}

    @app.tool()
    def kurum_karari_ara(kurum: str, query: str = "") -> dict:
        return {"kurum": kurum, "error": "source_disabled", "results": []}

    @app.tool()
    def sizdiran() -> dict:
        return {"error": "HTTP 500 https://x.example/ara?q=Ahmet+Yilmaz", "results": []}

    @app.tool()
    def kodlu_hata() -> dict:
        return {"error": "upstream_unavailable", "results": []}

    @app.tool()
    def bozuk() -> dict:
        raise ValueError("boom")

    @app.tool()
    def search_bedesten_unified() -> dict:
        return {"x": 1}

    middleware = UsageLog(path)
    app.add_middleware(middleware)
    app.add_middleware(CompactResponses())
    return app, middleware


@pytest.mark.asyncio
async def test_records_calls_without_query_text(tmp_path):
    db = tmp_path / "usage.sqlite"
    app, usage = make_app(db)
    async with Client(app) as client:
        await client.call_tool("ictihat_ara", {"query": "müvekkil Ahmet Yılmaz kira", "kaynak": "yerel"})
        await client.call_tool("ictihat_ara", {"query": "bos"})
        await client.call_tool("kurum_karari_ara", {"kurum": "gib", "query": "ihale"})
        with pytest.raises(Exception):
            await client.call_tool("bozuk", {})
        with pytest.raises(Exception):
            await client.call_tool("search_bedesten_unified", {})
    usage.store.flush()

    con = sqlite3.connect(db)
    one = "SELECT count(*) FROM calls WHERE "
    assert con.execute(one + "tool='ictihat_ara' AND kaynak='yerel'").fetchone()[0] == 1
    assert con.execute(one + "tool='ictihat_ara' AND results=0").fetchone()[0] == 1
    assert con.execute(one + "tool='kurum_karari_ara' AND outcome='source_disabled' AND kurum='gib'"
                       ).fetchone()[0] == 1
    assert con.execute(one + "tool='bozuk' AND outcome LIKE 'error:%'").fetchone()[0] == 1
    assert con.execute(one + "tool='search_bedesten_unified' AND outcome LIKE 'error:%'").fetchone()[0] == 1
    # No column holds any of the query words.
    dump = " ".join(str(v) for row in con.execute("SELECT * FROM calls") for v in row)
    assert "Ahmet" not in dump and "ihale" not in dump and "kira" not in dump
    assert con.execute("SELECT query_len FROM calls WHERE kaynak='yerel'").fetchone()[0] == len(
        "müvekkil Ahmet Yılmaz kira")


@pytest.mark.asyncio
async def test_free_text_errors_are_not_stored(tmp_path):
    db = tmp_path / "usage.sqlite"
    app, usage = make_app(db)
    async with Client(app) as client:
        await client.call_tool("sizdiran", {})
        await client.call_tool("kodlu_hata", {})
    usage.store.flush()
    outcomes = {r[0] for r in sqlite3.connect(db).execute("SELECT outcome FROM calls")}
    assert outcomes == {"error:other", "error:upstream_unavailable"}


@pytest.mark.asyncio
async def test_cancellation_is_recorded_and_propagates(tmp_path):
    """Drive the middleware directly: a cancelled tool re-raises and is still logged."""
    from types import SimpleNamespace

    db = tmp_path / "usage.sqlite"
    middleware = UsageLog(db)
    context = SimpleNamespace(message=SimpleNamespace(name="iptal", arguments={}),
                              fastmcp_context=None)

    async def cancelled(_context):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await middleware.on_call_tool(context, cancelled)
    middleware.store.flush()
    rows = sqlite3.connect(db).execute("SELECT outcome FROM calls WHERE tool='iptal'").fetchall()
    assert rows == [("error:CancelledError",)]

@pytest.mark.asyncio
async def test_concurrent_calls_all_recorded(tmp_path):
    db = tmp_path / "usage.sqlite"
    app, usage = make_app(db)
    async with Client(app) as client:
        await asyncio.gather(*[client.call_tool("ictihat_ara", {"query": "x"}) for _ in range(50)])
    usage.store.flush()
    assert sqlite3.connect(db).execute("SELECT count(*) FROM calls").fetchone()[0] == 50


@pytest.mark.asyncio
async def test_logging_failure_never_breaks_the_tool(tmp_path, monkeypatch):
    app, usage = make_app(tmp_path / "usage.sqlite")

    def fail(self, **kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(UsageStore, "record", fail)
    async with Client(app) as client:
        result = await client.call_tool("ictihat_ara", {"query": "x"})
    usage.store.flush()
    assert "yargitay:1" in result.content[0].text


def test_unwritable_location_disables_logging_quietly(tmp_path):
    middleware = UsageLog(tmp_path / "yok" / "usage.sqlite")
    assert middleware.store is None


@pytest.mark.asyncio
async def test_summary_report(tmp_path):
    db = tmp_path / "usage.sqlite"
    app, usage = make_app(db)
    async with Client(app) as client:
        await client.call_tool("ictihat_ara", {"query": "bos"})
        await client.call_tool("kurum_karari_ara", {"kurum": "gib"})
    usage.store.flush()
    data = summary(db, days=30)
    tools = {r["tool"]: r for r in data["per_tool"]}
    assert tools["ictihat_ara"]["zero_results"] == 1
    assert tools["kurum_karari_ara"]["disabled"] == 1
    assert data["per_kurum"][0]["kurum"] == "gib"
    text = format_summary(data)
    assert "Toplam çağrı: 2" in text and "ictihat_ara" in text


def test_summary_works_on_database_without_wal_files(tmp_path):
    """manage.py opens the file read-only; a cleanly closed WAL database has no sidecars."""
    db = tmp_path / "usage.sqlite"
    UsageStore(db)
    con = sqlite3.connect(db)
    con.execute("INSERT INTO calls(ts,tool,outcome,ms) VALUES(datetime('now'),'x','ok',5)")
    con.commit()
    con.close()  # last connection closed: -wal/-shm are removed
    assert not Path(str(db) + "-wal").exists()
    assert summary(db, days=1)["per_tool"][0]["tool"] == "x"


def test_old_rows_are_pruned(tmp_path):
    db = tmp_path / "usage.sqlite"
    UsageStore(db)
    con = sqlite3.connect(db)
    con.execute("INSERT INTO calls(ts,tool,outcome,ms) VALUES('2020-01-01T00:00:00+00:00','x','ok',1)")
    con.commit()
    con.close()
    UsageStore(db)  # re-open prunes
    assert sqlite3.connect(db).execute("SELECT count(*) FROM calls").fetchone()[0] == 0


def test_user_agent_is_reduced_to_a_coarse_label():
    from hukuki_mcp.usage import _ua_label

    assert _ua_label("Claude-User") == "claude"
    assert _ua_label("codex-mcp-client/0.9.1") == "openai"
    assert _ua_label("openai-connectors-oauth/1.0") == "openai"
    assert _ua_label("curl/8.5.0") == "diger"
    assert _ua_label("") == ""


def test_client_name_falls_back_to_user_agent_and_never_stores_it(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from hukuki_mcp import usage

    context = SimpleNamespace(message=SimpleNamespace(name="t", arguments={}), fastmcp_context=None)
    assert usage._client_name(context) == ""  # başlık yok (HTTP isteği değil): eski davranış
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers",
                        lambda: {"user-agent": "Claude-User Ahmet/1.2"})
    assert usage._client_name(context) == "claude"
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda: {"user-agent": "Foo/1"})
    assert usage._client_name(context) == "diger"

    def broken():
        raise RuntimeError("no request")

    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", broken)
    assert usage._client_name(context) == ""
    # MCP clientInfo varsa o öncelikli
    named = SimpleNamespace(message=context.message, fastmcp_context=SimpleNamespace(
        session=SimpleNamespace(client_params=SimpleNamespace(clientInfo=SimpleNamespace(name="mcp-x")))))
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda: {"user-agent": "Claude-User"})
    assert usage._client_name(named) == "mcp-x"


@pytest.mark.asyncio
async def test_row_stores_label_not_raw_user_agent(tmp_path, monkeypatch):
    from types import SimpleNamespace

    db = tmp_path / "usage.sqlite"
    middleware = UsageLog(db)
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers",
                        lambda: {"user-agent": "codex-mcp-client/9.9 gizli-surum"})
    context = SimpleNamespace(message=SimpleNamespace(name="ictihat_ara", arguments={}), fastmcp_context=None)

    async def ok(_context):
        return SimpleNamespace(content=[SimpleNamespace(text='{"results": []}')])

    await middleware.on_call_tool(context, ok)
    middleware.store.flush()
    con = sqlite3.connect(db)
    assert con.execute("SELECT client FROM calls").fetchone()[0] == "openai"
    dump = " ".join(str(v) for r in con.execute("SELECT * FROM calls") for v in r)
    assert "gizli-surum" not in dump and "codex" not in dump


def _server_middleware(tmp_path, switch):
    code = (
        "from hukuki_mcp.server import app\n"
        "print([type(m).__name__ for m in app.middleware])\n"
    )
    env = {**os.environ, "HUKUKI_DATA_DIR": str(tmp_path), "MVE_USAGE_LOG": switch}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True,
                         text=True, timeout=120)
    return out.stdout.strip().splitlines()[-1]


def test_server_wires_usage_log_outside_compaction(tmp_path):
    on = _server_middleware(tmp_path, "on")
    assert "UsageLog" in on and on.index("UsageLog") < on.index("CompactResponses")
    assert (tmp_path / "tool-usage.sqlite").exists()
    assert "UsageLog" not in _server_middleware(tmp_path / "x", "off")


def test_arsiv_ara_is_labelled_by_requested_method_without_text(tmp_path):
    db = tmp_path / "u.sqlite"
    store = UsageStore(db)
    for args in ({"kelimeler": ["kira"]}, {"soru": "kiracı çıkmıyor"}, {"soru": "x", "kelimeler": ["kira"]},
                 {"soru": "x", "yontem": "kelime", "kelimeler": ["a"]}, {"kelimeler": ["a"], "yontem": "anlamsal"}):
        store.record(tool="arsiv_ara", client="claude", outcome="ok", results=1, ms=5, arguments=args)
    with sqlite3.connect(db) as con:
        tools = [r[0] for r in con.execute("SELECT tool FROM calls ORDER BY rowid")]
        assert not con.execute("SELECT 1 FROM calls WHERE kaynak LIKE '%kira%' OR court LIKE '%kira%'").fetchone()
    assert tools == ["arsiv_ara[kelime]", "arsiv_ara[anlamsal]", "arsiv_ara[karma]", "arsiv_ara[kelime]",
                     "arsiv_ara[anlamsal]"]
