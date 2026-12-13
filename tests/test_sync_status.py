import sqlite3

import pytest
from fastmcp import Client, FastMCP

from hukuki_mcp.archive_sync import STATE_SCHEMA, read_sync_status
from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.supplement import Supplement
from hukuki_mcp.tools_v2 import register


def test_sync_status_is_read_only_and_reports_active_work(tmp_path):
    state_path = tmp_path / "archive-sync.sqlite"
    with sqlite3.connect(state_path) as con:
        con.executescript(STATE_SCHEMA)
        con.execute(
            "INSERT INTO runs VALUES(?,?,?,?)",
            ("run-1", "2026-09-06T00:00:00+00:00", "staging", "incremental:yargitay"),
        )
        con.execute(
            "INSERT INTO source_sync VALUES(?,?,?,?,?)",
            ("yargitay", "2026-05-06", "run-1", "2026-05-07", "2026-09-06T00:00:00+00:00"),
        )
        con.execute(
            "INSERT INTO candidates VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("run-1", "yargitay:1", "yargitay", "1", "", "", "", "2026-05-07", "", "[]", "", "needs_content", "full_text_not_fetched", None, "2026-09-06T00:00:00+00:00"),
        )
    before = state_path.read_bytes()
    result = read_sync_status(state_path)
    assert state_path.read_bytes() == before
    assert result["store_status"] == "available"
    source = result["sources"][0]
    assert source["last_completed_day"] == "2026-05-06"
    assert source["active_day"] == "2026-05-07"
    assert source["active_run"]["status"] == "staging"
    assert source["active_candidate_counts"] == {"needs_content": 1}
    assert source["unresolved_candidates"] == 1


def test_sync_status_handles_missing_and_legacy_stores_without_initializing_them(tmp_path):
    missing = tmp_path / "missing.sqlite"
    assert read_sync_status(missing)["store_status"] == "missing"
    assert not missing.exists()
    legacy = tmp_path / "legacy.sqlite"
    with sqlite3.connect(legacy) as con:
        con.execute("CREATE TABLE runs(run_id TEXT)")
    result = read_sync_status(legacy)
    assert result["store_status"] == "legacy_schema"
    assert set(result["missing_tables"]) == {"candidates", "source_sync"}


def test_supplement_status_distinguishes_metadata_full_and_partial_text(tmp_path):
    store = Supplement(tmp_path / "canli-ek-index.sqlite")
    store.put("yargitay:metadata", {"source": "yargitay"})
    store.put("yargitay:full", {"source": "yargitay"}, "tam metin")
    store.put(
        "aym_bb:page", {"source": "aym_bb", "partial_document": True}, "sayfa metni"
    )
    status = store.status()
    assert status["store_status"] == "available"
    assert status["documents"] == {
        "total": 3,
        "with_text": 2,
        "metadata_only": 1,
        "full_text": 1,
        "partial_text": 1,
    }


class EmptyIndex:
    def status(self):
        return {"ready": False, "complete": False}

    def get(self, identity):
        return None

    def search(self, *args, **kwargs):
        return {"results": [], "coverage": {"complete": False}}


class Live:
    states = {}


@pytest.mark.asyncio
async def test_kaynak_durumu_adds_read_only_sync_status(tmp_path, monkeypatch):
    monkeypatch.setattr("hukuki_mcp.config.DATA", tmp_path)
    app = FastMCP("test")
    register(app, IctihatCache(tmp_path / "ictihat.sqlite"), EmptyIndex(), Live())
    async with Client(app) as client:
        status = (await client.call_tool("kaynak_durumu", {})).data
    assert status["sync"]["archive_sync"]["store_status"] == "missing"
    assert status["sync"]["incremental_index"]["documents"]["total"] == 0
