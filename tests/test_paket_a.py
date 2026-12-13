"""Paket A (0.4.18 adayı): güvenli token tasarrufu. Hukuki içerik/uyarı alanları değişmeden kalır."""

import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP

from hukuki_mcp.archive_sync import STATE_SCHEMA
from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.compact import HIDDEN_TOOLS, CompactResponses
from hukuki_mcp.supplement import Supplement
from hukuki_mcp.tools_v2 import _local_karar_tarihi, _trim_bedesten_metadata, _without_live_duplicates, register


class EmptyIndex:
    def get(self, identity):
        return None

    def status(self):
        return {"ready": False, "complete": False}

    def search(self, *a, **kw):
        return {"results": [], "coverage": {"complete": False}}


class Live:
    states = None

    def __init__(self, search=None, call=None):
        self.calls = []
        self._search = search or {"results": []}
        self._call = call or {}

    async def search(self, *a, **kw):
        return json.loads(json.dumps(self._search))

    async def call(self, name, args):
        self.calls.append((name, args))
        return self._call


@pytest.fixture
def full_tool_results(monkeypatch):
    """Araçların tam sonucu (test_legislation ile aynı yöntem); sıkıştırma ara katmanı test_compact'ta sınanır."""
    from hukuki_mcp import server

    monkeypatch.setattr(
        server.app, "middleware", [m for m in server.app.middleware if not isinstance(m, CompactResponses)]
    )


class _Node:
    def __init__(self, madde_id, madde_no, baslik, children=None):
        self._dump = {"madde_id": madde_id, "madde_no": madde_no, "title": None, "description": None,
                      "madde_baslik": baslik, "gerekce_id": None, "children": children or []}

    def model_dump(self, by_alias=False):
        return dict(self._dump, children=list(self._dump["children"]))


# --- 1. mevzuat_outline sayfalama ---------------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.usefixtures("full_tool_results")
async def test_outline_pages_without_silent_truncation_and_filter_keeps_sira(monkeypatch, tmp_path):
    from hukuki_mcp import server

    tree = [_Node(f"m{i}", i, f"Madde {i}") for i in range(1, 451)]  # 450 satır

    class Source:
        async def get_article_tree(self, identity):
            return tree, None

    monkeypatch.setattr(server, "CACHE", IctihatCache(tmp_path / "cache.sqlite"))
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        first = (await client.call_tool("mevzuat_outline", {"mevzuat_id": "x"})).data
        assert len(first["outline"]) == 200 and first["total"] == 450
        assert first["has_more"] is True and first["partial"] is True and first["next_baslangic"] == 200
        assert "baslangic=200" in first["note"] and first["has_outline"] is True
        assert set(first["outline"][0]) == {"madde_id", "madde_no", "baslik", "depth"}  # sira yok
        last = (await client.call_tool("mevzuat_outline", {"mevzuat_id": "x", "baslangic": 400})).data
        assert len(last["outline"]) == 50 and last["has_more"] is False and "partial" not in last
        assert last["outline"][0]["madde_id"] == "m401" and last["baslangic"] == 400
        beyond = (await client.call_tool("mevzuat_outline", {"mevzuat_id": "x", "baslangic": 900})).data
        assert beyond["outline"] == [] and beyond["has_more"] is False and "aşıyor" in beyond["note"]
        # madde_no verilince önceki davranış: aday listesi, sira alanı ve eşleşme alanları aynen
        filtered = (await client.call_tool("mevzuat_outline", {"mevzuat_id": "x", "madde_no": "420"})).data
        assert filtered["candidate_count"] == 1 and filtered["candidates"][0]["madde_id"] == "m420"
        assert filtered["candidates"][0]["sira"] == 420
        assert {"match_status", "scan_complete", "scan_reasons", "candidates"} <= set(filtered)
        assert "outline" not in filtered and "has_more" not in filtered
        # boş dize = filtre yok; yalnız boşluk hâlâ tanınmayan biçim
        assert "outline" in (await client.call_tool("mevzuat_outline", {"mevzuat_id": "x", "madde_no": ""})).data
        odd = (await client.call_tool("mevzuat_outline", {"mevzuat_id": "x", "madde_no": "  "})).data
        assert odd["match_status"] == "unrecognized_filter_format"


# --- 2/3/7. canlı arama alanları, quality_note/sha256, kurum araması --------------------------------------------------
@pytest.mark.asyncio
async def test_live_results_carry_note_and_checked_at_once_and_source_stays_stored(tmp_path):
    hits = [
        {"id": f"yargitay:{i}", "document_id": str(i), "source": "yargitay", "court": "9. Hukuk Dairesi",
         "esas_no": "2020/1", "karar_no": "2021/2", "karar_tarihi": "2021-01-0" + str(i), "origin": "canli",
         "checked_at": "2026-10-14T10:00:00+00:00", "source_url": f"https://mevzuat.adalet.gov.tr/ictihat/{i}",
         "snippet": None, "note": "Künye sonucu; ilgili pasaj için ictihat_getir kullanın."}
        for i in (1, 2)
    ]
    cache = IctihatCache(tmp_path / "cache.sqlite")
    app = FastMCP("t")
    register(app, cache, EmptyIndex(), Live(search={"results": hits, "has_more": False}))
    async with Client(app) as client:
        out = (await client.call_tool("ictihat_ara", {"query": "kira", "kaynak": "canli"})).data
    for row in out["results"]:
        assert not {"note", "checked_at", "source"} & set(row)
        # künye ve köken korunur
        assert row["court"] == "9. Hukuk Dairesi" and row["esas_no"] == "2020/1" and row["karar_no"] == "2021/2"
        assert row["origin"] == "canli" and row["source_url"].startswith("https://mevzuat.adalet.gov.tr/")
    assert out["result_note"] == "Künye sonucu; ilgili pasaj için ictihat_getir kullanın."
    assert out["live_details"]["checked_at"] == "2026-10-14T10:00:00+00:00"
    assert out["freshness"]["status"] == "checked" and out["freshness"]["checked_at"]
    # yerel ek indekse yazılan kayıtta kaynak alanı kalır (kaynağa göre arama için gerekli)
    stored = Supplement(cache.db_path.with_name("canli-ek-index.sqlite")).get("yargitay:1", include_empty=True)
    assert stored["source"] == "yargitay"


def test_archive_and_supplement_lists_drop_internal_fields(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from hukuki_mcp.index import ArchiveIndex

    root = tmp_path / "input" / "yargitay"
    root.mkdir(parents=True)
    rows = [{"id": "yargitay:0", "source": "yargitay", "document_id": "0", "court": "9. Hukuk Dairesi",
             "esas_no": "2010/1", "karar_no": "2010/2", "karar_tarihi": "2010-01-01",
             "text": "ISLAH zamanaşımı eski karar", "mevzuat_atif": ["6098/352"]}]
    pq.write_table(pa.Table.from_pylist(rows), root / "train.parquet")
    idx = ArchiveIndex(tmp_path / "idx.sqlite")
    idx.build(root.parent, progress=lambda _: None)
    with sqlite3.connect(idx.path) as con:
        con.execute("UPDATE docs SET quality_note='bedesten_sync:run-1'")
    row = idx.search("ıslah")["results"][0]
    assert "quality_note" not in row and row["mevzuat_atif"] == ["6098/352"] and row["karar_tarihi"] == "2010-01-01"
    assert "quality_note" in idx.get(row["id"])  # getir yolu değişmedi


@pytest.mark.asyncio
async def test_kurum_karari_ara_hides_internal_tool_and_dedupes_local_results(tmp_path):
    cache = IctihatCache(tmp_path / "cache.sqlite")
    sup = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))
    sup.put("gib:1", {"source": "gib", "source_url": "https://x/ozelge/1"}, "vergi özelgesi bir")
    sup.put("gib:2", {"source": "gib", "source_url": "https://x/ozelge/2"}, "vergi özelgesi iki")
    live = Live(call={"decisions": [{"url": "https://x/ozelge/1", "baslik": "A"}]})
    app = FastMCP("t")
    register(app, cache, EmptyIndex(), live)
    async with Client(app) as client:
        out = (await client.call_tool("kurum_karari_ara", {"kurum": "gib", "query": "vergi"})).data
    assert "get_tool" not in out
    assert [r["id"] for r in out["local_results"]] == ["gib:2"]  # canlıda zaten olan gib:1 tekrarlanmadı
    assert out["data"]["decisions"][0]["url"] == "https://x/ozelge/1"
    assert {"origin", "checked_at", "partial", "local_error", "error"} <= set(out)


def test_live_duplicate_helper_matches_on_url_or_id_only():
    live = {"items": [{"url": "https://s/d/77", "n": 5}]}
    rows = [{"id": "kvkk:cache:77", "source_url": "https://s/d/77"}, {"id": "kvkk:cache:78", "source_url": "u"},
            {"id": "z", "document_id": 5}]
    # kurum kayıtlarında kimlik/document_id eşleşmesi yoktur (kimlik hep <kurum>:cache:<özet>): yalnız URL/get_parameters
    assert [r["id"] for r in _without_live_duplicates(rows, live)] == ["kvkk:cache:78", "z"]
    assert _without_live_duplicates([], live) == []


# --- 4. önbellek künyesi ----------------------------------------------------------------------------------------------
def test_cached_metadata_keeps_local_date_and_drops_redundant_fields():
    meta = {
        "birimAdi": "9. Hukuk Dairesi", "esasNo": "2014/1", "kararNo": "2015/2", "kararTarihiStr": "12.02.2015",
        "kararTarihi": "2015-02-11T22:00:00Z", "esasNoYil": 2014, "esasNoSira": 1, "kararNoYil": 2015,
        "kararNoSira": 2, "itemType": {"name": "YARGITAYKARARI", "description": "Yargıtay"},
        "source_url": "https://mevzuat.adalet.gov.tr/ictihat/1", "markdown_content": "metin",
    }
    out = _trim_bedesten_metadata(meta, "metin")
    assert out == {"birimAdi": "9. Hukuk Dairesi", "esasNo": "2014/1", "kararNo": "2015/2",
                   "kararTarihiStr": "12.02.2015", "source_url": "https://mevzuat.adalet.gov.tr/ictihat/1"}
    assert meta["kararTarihi"] == "2015-02-11T22:00:00Z"  # kaynak kopya değişmez
    # kararTarihiStr yoksa UTC'den doğru yerel gün türetilir (22:00Z kışın, 21:00Z yazın ertesi gündür)
    assert _trim_bedesten_metadata({"kararTarihi": "2015-02-11T22:00:00Z"}, "")["kararTarihiStr"] == "12.02.2015"
    assert _local_karar_tarihi("2020-07-14T21:00:00Z") == "15.07.2020"
    assert _local_karar_tarihi("bozuk") is None
    # hata yanıtı olduğu gibi döner
    err = {"error": "x", "kararTarihi": "2015-02-11T22:00:00Z"}
    assert _trim_bedesten_metadata(err, "m") == err


@pytest.mark.asyncio
async def test_cached_ictihat_getir_text_and_paging_fields_unchanged_metadata_trimmed(tmp_path):
    cache = IctihatCache(tmp_path / "cache.sqlite")
    body = "Gerçek karar metni. " * 30
    cache.put_ictihat("77", body, metadata={
        "birimAdi": "9. Hukuk Dairesi", "esasNo": "2014/1", "kararNo": "2015/2", "kararTarihiStr": "12.02.2015",
        "kararTarihi": "2015-02-11T22:00:00Z", "esasNoYil": 2014, "itemType": {"name": "YARGITAYKARARI"},
        "source_url": "https://mevzuat.adalet.gov.tr/ictihat/77"})
    app = FastMCP("t")
    register(app, cache, EmptyIndex(), Live())
    async with Client(app) as client:
        out = (await client.call_tool("ictihat_getir", {"documentId": "yargitay:77", "kaynak": "yerel"})).data
    assert out["text"] == body and out["has_more"] is False and out["page"] == 1 and out["total_pages"] == 1
    assert out["start"] == 0 and out["end"] == len(body) and out["total_characters"] == len(body) and len(out["sha256"]) == 64
    assert out["origin"] == "onbellek" and out["checked_live"] is False
    assert out["metadata"]["kararTarihiStr"] == "12.02.2015" and out["metadata"]["birimAdi"] == "9. Hukuk Dairesi"
    assert not {"kararTarihi", "itemType", "esasNoYil"} & set(out["metadata"])


# --- 5. mevzuat_icinde_ara pencere birleştirme --------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.usefixtures("full_tool_results")
async def test_mevzuat_icinde_ara_merges_overlapping_windows_and_keeps_positions(monkeypatch, tmp_path):
    from hukuki_mcp import server

    body = "Başlangıç. " + "kira bedeli kira artışı kira süresi " + "x" * 2000 + " Sonda tek kira geçer."

    class Source:
        async def get_document_content(self, identity):
            return SimpleNamespace(content=body, mime_type="text/plain", error_message=None)

    monkeypatch.setattr(server, "CACHE", IctihatCache(tmp_path / "cache.sqlite"))
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        r = (await client.call_tool("mevzuat_icinde_ara", {"mevzuat_id": "1", "keyword": "kira"})).data
    assert len(r["hits"]) == 2  # 3 bitişik terim tek pencerede, uzaktaki ikinci pencere ayrı
    first, second = r["hits"]
    assert len(first["match_starts"]) == 3 and len(second["match_starts"]) == 1
    assert first["text"].count("kira bedeli") == 1  # aynı metin yinelenmez
    for hit in r["hits"]:
        assert body[hit["start"]:hit["end"]] == hit["text"]
        assert all(hit["start"] <= p < hit["end"] and body[p:p + 4] == "kira" for p in hit["match_starts"])
    assert sum(len(h["match_starts"]) for h in r["hits"]) == body.count("kira")
    assert r["live"] is True and r["limit"] == 25 and r["error_message"] is None


# --- 6. araç listesi ------------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_visible_tool_schemas_are_lean_and_keep_names_and_read_only_hint():
    from hukuki_mcp.server import app

    async with Client(app) as client:
        tools = {t.name: t for t in await client.list_tools()}
    assert len(tools) == 19 and "ictihat_cache_liste" not in tools and "ictihat_cache_liste" in HIDDEN_TOOLS
    assert "ictihat_cache_liste" in await app.get_tools()  # iç kullanım sürer
    for name, tool in tools.items():
        assert tool.annotations.readOnlyHint is True, name
        assert tool.annotations.destructiveHint is None and tool.annotations.idempotentHint is None, name
        assert '"null"' not in json.dumps(tool.inputSchema), name  # anyOf null yok
    # ChatGPT uyumu: ad ve parametre adları aynen
    assert set(tools["search"].inputSchema["properties"]) == {"query", "kaynak", "sources", "kurum", "filtreler"}
    assert set(tools["fetch"].inputSchema["properties"]) == {"id", "kurum", "parametreler", "kaynak", "page"}
    assert len(tools["search"].description) < 200 and len(tools["fetch"].description) < 220
    assert "madde_no" in tools["mevzuat_outline"].inputSchema["properties"]
    assert "baslangic" in tools["mevzuat_outline"].inputSchema["properties"]
    emsal = tools["search_emsal_detailed_decisions"]
    assert "UYAP" in emsal.description and "Use this" not in emsal.description
    assert emsal.inputSchema["properties"]["start_date"]["description"].startswith("Karar tarihi")
    assert "Keyword to search" not in json.dumps(emsal.inputSchema)
    assert tools["get_emsal_document_markdown"].inputSchema["properties"]["id"]["description"]


@pytest.mark.asyncio
async def test_empty_defaults_behave_like_omitted_filters(tmp_path):
    cache = IctihatCache(tmp_path / "cache.sqlite")
    app = FastMCP("t")
    live = Live()
    register(app, cache, EmptyIndex(), live)
    async with Client(app) as client:
        a = (await client.call_tool("ictihat_ara", {"query": "kira", "kaynak": "yerel"})).data
        b = (await client.call_tool("ictihat_ara", {"query": "kira", "kaynak": "yerel", "sources": [], "alternatif_sorgular": []})).data
        assert a == b
        c = (await client.call_tool("search", {"query": "kira", "kaynak": "yerel", "sources": [], "filtreler": {}})).data
        assert c["searched"] == ["yerel"]
        with pytest.raises(Exception, match="tarih/künye"):
            await client.call_tool("search", {"query": "kira", "filtreler": {"x": 1}})
        r = (await client.call_tool("fetch", {"kurum": "gib", "parametreler": {}, "kaynak": "canli"})).data
        assert r["kurum"] == "gib"


@pytest.mark.asyncio
async def test_hidden_tool_still_blocked_for_clients_but_listed_without_it():
    app = FastMCP("t")

    @app.tool()
    def ictihat_cache_liste() -> dict:
        return {"daireler": []}

    app.add_middleware(CompactResponses())
    async with Client(app) as client:
        assert [t.name for t in await client.list_tools()] == []
        with pytest.raises(Exception):
            await client.call_tool("ictihat_cache_liste", {})


# --- 8. kaynak_durumu özet / ayrıntı ---------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_kaynak_durumu_summary_keeps_progress_and_problems_detail_is_full(tmp_path, monkeypatch):
    from hukuki_mcp import __version__

    state_path = tmp_path / "archive-sync.sqlite"
    with sqlite3.connect(state_path) as con:
        con.executescript(STATE_SCHEMA)
        con.execute("INSERT INTO runs VALUES(?,?,?,?)", ("run-1", "2026-09-06T00:00:00+00:00", "staging", "n"))
        con.execute("INSERT INTO source_sync VALUES(?,?,?,?,?)",
                    ("yargitay", "2026-05-06", "run-1", "2026-05-07", "2026-09-06T00:00:00+00:00"))
        con.execute("INSERT INTO gap_days VALUES(?,?,?,?,?,?,?)",
                    ("yargitay", "2026-03-01", 120, 20, None, "queued", "2026-10-01T00:00:00+00:00"))
    (tmp_path / "live-checks.json").write_text(
        json.dumps({"yargitay": {"status": "ok", "checked_at": "t", "payload": "x" * 500},
                    "kvkk": {"status": "failed", "error": "Timeout", "checked_at": "t"}}), encoding="utf-8")
    monkeypatch.setattr("hukuki_mcp.config.DATA", tmp_path)
    monkeypatch.setattr("hukuki_mcp.tools_v2.ROOT", tmp_path)

    class L(Live):
        states = {"bedesten": {"checked_at": "t", "ok": True}, "anayasa": {"checked_at": "t", "ok": False, "error": "Timeout"},
                  "get_x": {"checked_at": "t", "ok": True}}

    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "ictihat.sqlite"), EmptyIndex(), L())
    async with Client(app) as client:
        brief = (await client.call_tool("kaynak_durumu", {})).data
        full = (await client.call_tool("kaynak_durumu", {"ayrinti": True})).data
    # özet: ilerleme, kaynaklar, uyarılar ve sayı korunur
    gap = brief["sync"]["archive_sync"]["gap_sync"][0]
    assert gap["source"] == "yargitay" and gap["pending_days"] == 1 and gap["missing_estimate"] == 100
    assert "Bedesten" in brief["sync"]["archive_sync"]["note"] and isinstance(brief["tool_count"], int)
    assert brief["sync"]["archive_sync"]["sources"] == [
        {"source": "yargitay", "last_completed_day": "2026-05-06", "unresolved_candidates": 0,
         "state_updated_at": "2026-09-06T00:00:00+00:00",
         "active_run": {"status": "staging", "started_at": "2026-09-06T00:00:00+00:00"}}]
    assert brief["live_checks_this_process"] == {"ok_count": 2, "problems": {"anayasa": L.states["anayasa"]}}
    assert brief["last_installation_probe"]["by_status"] == {"ok": 1, "failed": 1}
    assert brief["last_installation_probe"]["problems"] == {"kvkk": {"status": "failed", "error": "Timeout", "checked_at": "t"}}
    assert brief["guide"]["version"] == __version__ and brief["institutions"] and "ayrinti=true" in brief["note"]
    assert brief["build"]["metadata_status"] == "missing" and "integrity_note" not in brief["build"]
    # ayrıntı: önceki tam biçim
    assert full["live_checks_this_process"] == L.states
    assert full["sync"]["archive_sync"]["sources"][0]["active_run"]["status"] == "staging"
    assert set(full["last_installation_probe"]) == {"yargitay", "kvkk"} and "integrity_note" in full["build"]
    assert len(json.dumps(brief)) < len(json.dumps(full))


@pytest.mark.asyncio
async def test_institution_schema_still_publishes_real_filters():
    from hukuki_mcp.server import app

    async with Client(app) as client:
        state = json.loads((await client.call_tool_mcp("kaynak_durumu", {"kurum": "sayistay"})).content[0].text)
    props = state["search_parameters"]["properties"]
    assert {"decision_type", "kamu_idaresi_turu", "karar_tarih_baslangic"} <= set(props)
    assert "ALL" in props["kamu_idaresi_turu"]["enum"]  # gerçek filtre değerleri korunur
    assert state["search_tool"] == "iç araç" and state["get_parameters"]["properties"]


@pytest.mark.asyncio
async def test_guide_description_uses_current_version():
    from hukuki_mcp import __version__
    from hukuki_mcp.server import app

    async with Client(app) as client:
        tool = next(t for t in await client.list_tools() if t.name == "legal_research_guide")
    assert f"Hukuki MCP {__version__} " in tool.description and "MCP 0.4 " not in tool.description


# --- Kontrolcü düzeltmeleri -----------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_shared_form_url_and_totals_never_hide_local_results(tmp_path):
    FORM_URL = "https://www.kvkk.gov.tr/ortak-form"

    cache = IctihatCache(tmp_path / "cache.sqlite")
    sup = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))
    sup.put("kvkk:cache:aaaa1111", {"source": "kvkk", "source_url": FORM_URL, "karar_no": "2024/UH.I-1"}, "ihale itirazen şikayet bir")
    sup.put("kvkk:cache:bbbb2222", {"source": "kvkk", "source_url": FORM_URL, "karar_no": "2024/UH.I-2"}, "ihale itirazen şikayet iki")
    # canlı: sonuç yok ama üst düzey sayı/sayfa/URL var (4 haneli sayı yerel kimlikle çakışabilir)
    zero = Live(call={"kurum": "kvkk", "results": [], "total_records": 1111, "page": 1111, "source_url": FORM_URL})
    # canlı: farklı bir karar (aynı paylaşılan URL) yerelleri gizlememeli
    other = Live(call={"kurum": "kvkk", "results": [{"tur": "uyusmazlik", "karar_no": "2023/UH.I-9"}],
                       "total_records": 1, "page": 1, "source_url": FORM_URL})
    for live in (zero, other):
        app = FastMCP("t")
        register(app, cache, EmptyIndex(), live)
        async with Client(app) as client:
            out = (await client.call_tool("kurum_karari_ara", {"kurum": "kvkk", "query": "ihale"})).data
        assert sorted(r["id"] for r in out["local_results"]) == ["kvkk:cache:aaaa1111", "kvkk:cache:bbbb2222"]
    # gerçek kimlik eşleşmesi hâlâ tekrarı eler
    rows = [{"id": "kvkk:cache:aaaa1111", "source_url": FORM_URL, "get_parameters": {"karar_id": "kvkk:cache:aaaa1111"}},
            {"id": "kvkk:cache:bbbb2222", "source_url": FORM_URL, "get_parameters": {"karar_id": "kvkk:cache:bbbb2222"}}]
    live_value = {"results": [{"karar_id": "kvkk:cache:aaaa1111"}], "total_records": 2222, "source_url": FORM_URL}
    assert [r["id"] for r in _without_live_duplicates(rows, live_value)] == ["kvkk:cache:bbbb2222"]
    # benzersiz belge URL'si de eşleşir; üst düzey sayı/URL eşleşmez
    one = [{"id": "x:1", "source_url": "https://s/doc/5"}]
    assert _without_live_duplicates(one, {"decisions": [{"url": "https://s/doc/5"}]}) == []
    assert _without_live_duplicates(one, {"source_url": "https://s/doc/5", "total": 5}) == one


def test_quality_note_keeps_data_quality_warnings_and_drops_only_sync_ids(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from hukuki_mcp.index import ArchiveIndex

    root = tmp_path / "input" / "yargitay"
    root.mkdir(parents=True)
    rows = [{"id": f"yargitay:{i}", "source": "yargitay", "document_id": str(i), "court": "9. Hukuk Dairesi",
             "esas_no": "1/1", "karar_no": "2010/2", "karar_tarihi": "2010-01-01", "text": "ıslah davası",
             "mevzuat_atif": []} for i in range(3)]
    pq.write_table(pa.Table.from_pylist(rows), root / "train.parquet")
    idx = ArchiveIndex(tmp_path / "idx.sqlite")
    idx.build(root.parent, progress=lambda _: None)
    notes = {"yargitay:0": "karar_tarihi_dogrulanmali,bedesten_sync:run-1", "yargitay:1": "bedesten_sync:run-1",
             "yargitay:2": "karar_yili_uyusmazligi"}
    with sqlite3.connect(idx.path) as con:
        for key, note in notes.items():
            con.execute("UPDATE docs SET quality_note=? WHERE id=?", (note, key))
    got = {r["id"]: r.get("quality_note") for r in idx.search("ıslah")["results"]}
    assert got == {"yargitay:0": "karar_tarihi_dogrulanmali", "yargitay:1": None, "yargitay:2": "karar_yili_uyusmazligi"}


def test_unparseable_karar_tarihi_is_kept_when_no_local_date_resolves():
    assert _trim_bedesten_metadata({"kararTarihi": "11.02.2015"}, "") == {"kararTarihi": "11.02.2015"}
    out = _trim_bedesten_metadata({"kararTarihi": "bozuk", "kararTarihiStr": ""}, "")
    assert out == {"kararTarihi": "bozuk", "kararTarihiStr": ""}
    assert _trim_bedesten_metadata({"kararTarihi": "2015-02-11T22:00:00Z", "kararTarihiStr": "12.02.2015"}, "") == {
        "kararTarihiStr": "12.02.2015"}


@pytest.mark.asyncio
async def test_explicit_null_for_optional_parameters_is_accepted(monkeypatch, tmp_path):
    from hukuki_mcp import server

    class Src:
        async def search_documents(self, **kw):
            assert not kw["mevzuat_no"] and not kw["mevzuat_tur_list"]
            return SimpleNamespace(documents=[], total_results=0, error_message=None)

        async def get_article_tree(self, identity):
            return [_Node("m1", 1, "Bir")], None

    monkeypatch.setattr(server, "CACHE", IctihatCache(tmp_path / "cache.sqlite"))
    monkeypatch.setattr(server, "_mevzuat_client", Src())
    cache = IctihatCache(tmp_path / "c2.sqlite")
    app = FastMCP("t")
    register(app, cache, EmptyIndex(), Live(call={"kurum": "gib", "decisions": []}))
    calls = [
        (server.app, "mevzuat_ara", {"phrase": "kira", "mevzuat_no": None, "mevzuat_tur": None}),
        (server.app, "mevzuat_outline", {"mevzuat_id": "x", "madde_no": None}),
        (app, "ictihat_ara", {"query": "kira", "kaynak": "yerel", "sources": None, "alternatif_sorgular": None}),
        (app, "search", {"query": "kira", "kaynak": "yerel", "sources": None, "filtreler": None}),
        (app, "kurum_karari_ara", {"kurum": "gib", "query": "vergi", "filtreler": None}),
        (app, "fetch", {"kurum": "gib", "parametreler": None, "kaynak": "canli"}),
    ]
    for target, name, args in calls:
        async with Client(target) as client:
            result = await client.call_tool_mcp(name, args)
        assert not result.isError, (name, result.content[0].text)


@pytest.mark.asyncio
@pytest.mark.usefixtures("full_tool_results")
async def test_dense_keyword_matches_cap_window_and_report_truncation(monkeypatch, tmp_path):
    from hukuki_mcp import server

    body = "kira " * 30000  # her 5 karakterde bir eşleşme
    many = "x" * 600 + ("kira" + "y" * 700) * 40  # 40 ayrı pencere

    class Source:
        content = body

        async def get_document_content(self, identity):
            return SimpleNamespace(content=self.content, mime_type="text/plain", error_message=None)

    monkeypatch.setattr(server, "CACHE", IctihatCache(tmp_path / "cache.sqlite"))
    src = Source()
    monkeypatch.setattr(server, "_mevzuat_client", src)
    async with Client(server.app) as client:
        r = (await client.call_tool("mevzuat_icinde_ara", {"mevzuat_id": "1", "keyword": "kira"})).data
        assert r["match_count"] == 30000 and r["truncated"] is True and len(r["hits"]) == 25
        assert all(len(h["text"]) <= 2000 + 600 for h in r["hits"])  # tek pencere tüm kanunu kapsamaz
        assert all(body[h["start"]:h["end"]] == h["text"] for h in r["hits"])
        src.content = many
        r = (await client.call_tool("mevzuat_icinde_ara", {"mevzuat_id": "1", "keyword": "kira"})).data
        assert r["match_count"] == 40 and r["truncated"] is True and len(r["hits"]) == 25
        src.content = "tek kira geçer"
        r = (await client.call_tool("mevzuat_icinde_ara", {"mevzuat_id": "1", "keyword": "kira"})).data
        assert r["match_count"] == 1 and "truncated" not in r


@pytest.mark.asyncio
async def test_stale_checked_at_and_notes_do_not_survive_merge_and_freshness_stays(tmp_path):
    cache = IctihatCache(tmp_path / "cache.sqlite")
    sup = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))
    sup.put("yargitay:1", {"source": "yargitay", "court": "9. Hukuk Dairesi", "esas_no": "2020/1", "karar_tarihi": "2021-01-01",
                           "checked_at": "2020-01-01T00:00:00+00:00", "note": "Künye sonucu; eski."}, "kira bedeli tahliye")
    hit = {"id": "yargitay:1", "document_id": "1", "source": "yargitay", "court": "9. Hukuk Dairesi", "esas_no": "2020/1",
           "karar_tarihi": "2021-01-01", "origin": "canli", "checked_at": "2026-10-14T10:00:00+00:00",
           "source_url": "https://mevzuat.adalet.gov.tr/ictihat/1", "note": "Künye sonucu; ilgili pasaj için ictihat_getir kullanın."}
    app = FastMCP("t")
    register(app, cache, EmptyIndex(), Live(search={"results": [hit]}))
    async with Client(app) as client:
        out = (await client.call_tool("ictihat_ara", {"query": "kira", "kaynak": "birlesik"})).data
        local_only = (await client.call_tool("ictihat_ara", {"query": "kira", "kaynak": "yerel"})).data
    for resp in (out, local_only):
        for row in resp["results"]:
            assert not {"note", "checked_at"} & set(row)  # bayat zaman damgası/not kalmadı
    assert out["freshness"]["checked_at"] and out["live_details"]["checked_at"] == "2026-10-14T10:00:00+00:00"
    assert out["result_note"]
    assert out["results"][0]["source_url"] == "https://mevzuat.adalet.gov.tr/ictihat/1"  # canlı URL birleşimde yenilendi


def test_turkey_day_for_utc_instants_and_live_search_uses_it():
    import inspect

    from hukuki_mcp import upstream
    from hukuki_mcp.query import turkey_day

    assert turkey_day("2015-02-11T22:00:00Z", "") == "2015-02-12"
    assert turkey_day("2020-07-14T21:00:00Z", None) == "2020-07-15"
    assert turkey_day("2015-02-11T22:00:00Z", "12.02.2015") == "2015-02-12"
    assert turkey_day("2015-02-11T10:00:00Z", "") == "2015-02-11"
    assert turkey_day("2015-02-11", "") == "2015-02-11" and turkey_day("bozuk", "") == "bozuk"
    assert "turkey_day(" in inspect.getsource(upstream)
