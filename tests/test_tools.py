import copy
import hashlib
import sys
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP

from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.source_policy import disabled_sources
from hukuki_mcp.tools_v2 import (
    _trim_aym_response,
    _trim_bedesten_metadata,
    _trim_sayistay_payload,
    register,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "yargi-mcp"))


class EmptyIndex:
    def get(self, identity):
        return None

    def status(self):
        return {"ready": False, "complete": False}

    def search(self, *a, **kw):
        return {"results": [], "coverage": {"complete": False}}


class Live:
    states = None

    def __init__(self):
        self.calls = []

    async def search(self, *a, **kw):
        return {"results": []}

    async def call(self, name, args):
        self.calls.append((name, args))
        return {
            "markdown_content": "Gerçek karar metni",
            "source_url": "https://example.org/1",
        }


class StructuredLive(Live):
    def __init__(self, values):
        super().__init__()
        self.values = values

    async def call(self, name, args):
        self.calls.append((name, args))
        return self.values[name]


@pytest.mark.asyncio
async def test_incomplete_pdf_is_stored_locally_as_partial_document(tmp_path):
    """OCR sayfa sınırı aşıldıysa (pdf_incomplete) yerel kopya tam belge sanılmasın."""
    import json

    from hukuki_mcp.supplement import Supplement

    complete = {"markdown_content": "Tam metin", "total_pages": 1}
    cut = {"markdown_content": "Eksik okunan metin", "total_pages": 1, "pdf_incomplete": True}
    cache = IctihatCache(tmp_path / "cache.sqlite")
    app = FastMCP("test")
    register(app, cache, EmptyIndex(), StructuredLive({"get_gib_ozelge_document_markdown": cut}))
    async with Client(app) as client:
        await client.call_tool("kurum_karari_getir", {"kurum": "gib", "parametreler": {"ozelge_id": 1}})
    app2 = FastMCP("test2")
    register(app2, cache, EmptyIndex(), StructuredLive({"get_gib_ozelge_document_markdown": complete}))
    async with Client(app2) as client:
        await client.call_tool("kurum_karari_getir", {"kurum": "gib", "parametreler": {"ozelge_id": 2}})
    supplement = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))

    def stored(params):
        digest = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:24]
        return supplement.get(f"gib:cache:{digest}")

    assert stored({"ozelge_id": 1})["partial_document"] is True
    assert stored({"ozelge_id": 2})["partial_document"] is False


@pytest.mark.asyncio
async def test_mcp_empty_cache_fetches_then_reuses_text_and_refreshes(tmp_path):
    app = FastMCP("test")
    cache = IctihatCache(tmp_path / "cache.sqlite")
    live = Live()
    cache.put_ictihat("123", "", {"esasNo": "2010/1"})
    register(app, cache, EmptyIndex(), live)
    async with Client(app) as client:
        r = await client.call_tool("ictihat_getir", {"documentId": "yargitay:123"})
        assert r.data["text"] == "Gerçek karar metni" and len(live.calls) == 1
        r = await client.call_tool(
            "ictihat_getir", {"documentId": "yargitay:123", "kaynak": "yerel"}
        )
        assert r.data["origin"] == "onbellek" and len(live.calls) == 1
        await client.call_tool(
            "ictihat_getir", {"documentId": "yargitay:123", "kaynak": "canli"}
        )
        assert len(live.calls) == 2
        r = await client.call_tool(
            "ictihat_getir", {"documentId": "456", "kaynak": "yerel"}
        )
        assert r.data["error"] == "not_in_local_archive" and len(live.calls) == 2


@pytest.mark.asyncio
async def test_institution_routing_and_cache(tmp_path):
    app = FastMCP("test")
    live = Live()
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), live)
    async with Client(app) as client:
        await client.call_tool(
            "kurum_karari_ara", {"kurum": "gib", "query": "katma değer"}
        )
        assert live.calls[-1] == ("search_gib_ozelge", {"keywords": "katma değer"})
        await client.call_tool(
            "kurum_karari_ara",
            {
                "kurum": "sayistay",
                "query": "ihale",
                "filtreler": {"decision_type": "temyiz_kurulu"},
            },
        )
        assert live.calls[-1][1].get("temyiz_karar") == "ihale"
        args = {"kurum": "gib", "parametreler": {"ozelge_id": 123}}
        await client.call_tool("kurum_karari_getir", args)
        n = len(live.calls)
        r = await client.call_tool("kurum_karari_getir", args)
        assert r.data["origin"] == "onbellek" and len(live.calls) == n
        r = await client.call_tool(
            "kurum_karari_getir",
            {"kurum": "gib", "parametreler": {"ozelge_id": 456}, "kaynak": "yerel"},
        )
        assert r.data["error"] == "not_in_local_cache" and len(live.calls) == n


ALL_INSTITUTIONS = {
    "gib", "rekabet", "kvkk", "bddk", "btk", "kdk", "sigorta_tahkim", "sayistay", "uyusmazlik",
}
VENDOR_NAMES_TO_HIDE = (
    "search_kvkk_decisions",
    "get_kvkk_document_markdown",
    "search_bddk_decisions",
    "search_sigorta_tahkim_decisions",
    "get_sigorta_tahkim_document_markdown",
    "search_within_sigorta_tahkim_issue",
)


@pytest.mark.asyncio
async def test_by_default_no_institution_is_closed_and_vendor_paid_search_tools_stay_hidden(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("MVE_DISABLED_SOURCES", raising=False)
    app = FastMCP("test")
    for name in VENDOR_NAMES_TO_HIDE:
        app.tool(name=name)(lambda: "must not be called")
    live = Live()
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), live)
    async with Client(app) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert not names & set(VENDOR_NAMES_TO_HIDE)
        assert disabled_sources() == {}
        status = (await client.call_tool("kaynak_durumu", {})).data
        assert set(status["institutions"]) == ALL_INSTITUTIONS and status["disabled_institutions"] == {}
        assert not live.calls


@pytest.mark.asyncio
async def test_empty_value_opens_everything_and_unknown_name_is_a_startup_error(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MVE_DISABLED_SOURCES", "")  # bootstrap.sh / .env.example: boş değer
    assert disabled_sources() == {}
    monkeypatch.setenv("MVE_DISABLED_SOURCES", " , ,")
    assert disabled_sources() == {}
    monkeypatch.setenv("MVE_DISABLED_SOURCES", "yok_boyle_kurum")
    with pytest.raises(ValueError, match="Bilinmeyen"):
        disabled_sources()
    monkeypatch.setenv("MVE_DISABLED_SOURCES", "")
    app = FastMCP("test")
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), Live())
    async with Client(app) as client:
        status = (await client.call_tool("kaynak_durumu", {})).data
        assert set(status["institutions"]) == ALL_INSTITUTIONS


@pytest.mark.asyncio
async def test_disabled_sources_cannot_be_called_directly_or_through_shared_tools(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MVE_DISABLED_SOURCES", "sigorta_tahkim,gib")  # yönetici kapatırsa hâlâ çalışır
    app = FastMCP("test")
    for name in VENDOR_NAMES_TO_HIDE:
        app.tool(name=name)(lambda: "must not be called")
    live = Live()
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), live)
    async with Client(app) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert not names & set(VENDOR_NAMES_TO_HIDE)
        assert set(disabled_sources()) == {"sigorta_tahkim", "gib"}
        for kurum in disabled_sources():
            for tool, args in (
                ("kurum_karari_ara", {"query": "ihale"}),
                ("kurum_karari_getir", {"parametreler": {}}),
                ("search", {"query": "ihale"}),
                ("fetch", {}),
                ("kaynak_durumu", {}),
            ):
                result = await client.call_tool(tool, {"kurum": kurum, **args})
                assert result.data["error"] == "source_disabled"
        assert not live.calls
        status = (await client.call_tool("kaynak_durumu", {})).data
        assert set(status["institutions"]) == ALL_INSTITUTIONS - {"sigorta_tahkim", "gib"}


@pytest.mark.asyncio
async def test_aym_basvuru_no_alias_and_conflicts(tmp_path):
    app = FastMCP("test")
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), Live())
    async with Client(app) as client:
        r = await client.call_tool(
            "aym_ictihat_ara",
            {
                "decision_type": "bireysel_basvuru",
                "keywords": ["mülkiyet"],
                "kaynak": "yerel",
                "basvuru_no": "2021/30620",
            },
        )
        assert r.data["searched"] == ["yerel"]
        for args in (
            {
                "decision_type": "bireysel_basvuru",
                "keywords": ["mülkiyet"],
                "kaynak": "yerel",
                "esas_no": "2021/1",
                "basvuru_no": "2021/30620",
            },
            {
                "decision_type": "norm_denetimi",
                "keywords": ["iptal"],
                "kaynak": "yerel",
                "basvuru_no": "2021/30620",
            },
            {
                "decision_type": "bireysel_basvuru",
                "keywords": ["mülkiyet"],
                "kaynak": "yerel",
                "basvuru_no": "2021/30620",
                "karar_no": "2021/1",
            },
        ):
            with pytest.raises(Exception, match="basvuru_no|esas_no|karar_no"):
                await client.call_tool("aym_ictihat_ara", args)


@pytest.mark.asyncio
async def test_ictihat_getir_page_overflow_returns_error_dict(tmp_path):
    app = FastMCP("test")
    cache = IctihatCache(tmp_path / "cache.sqlite")
    cache.put_ictihat("123", "kısa metin", {"esasNo": "2010/1"})
    register(app, cache, EmptyIndex(), Live())
    async with Client(app) as client:
        r = await client.call_tool(
            "ictihat_getir",
            {"documentId": "yargitay:123", "kaynak": "yerel", "page": 99},
        )
        assert r.data["error"] == "page_not_found" and r.data["text"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "current_page", "total_pages"),
    [
        ("aym_bb", 1, 1),
        ("aym_bb", 1, 2),
        ("aym_bb", 2, 2),
        ("aym_norm", 1, 1),
        ("aym_norm", 1, 2),
        ("aym_norm", 2, 2),
    ],
)
async def test_aym_fetch_removes_only_matching_outward_text_copies(
    tmp_path, source, current_page, total_pages
):
    body = "AYM sayfa " + str(current_page) + " metni"
    raw = {
        "decision_type": "bireysel_basvuru" if source == "aym_bb" else "norm_denetimi",
        "source_url": "https://example.org/aym",
        "document_data": {
            "markdown_chunk": body,
            "current_page": current_page,
            "total_pages": total_pages,
        },
        "markdown_chunk": body,
        "current_page": current_page,
        "total_pages": total_pages,
        "is_paginated": total_pages > 1,
    }
    original = copy.deepcopy(raw)
    app = FastMCP("test")
    live = StructuredLive({"get_anayasa_document_unified": raw})
    register(
        app,
        IctihatCache(tmp_path / "cache.sqlite"),
        EmptyIndex(),
        live,
    )
    identity = source + ":00000000-0000-0000-0000-000000000001"
    async with Client(app) as client:
        result = (
            await client.call_tool(
                "ictihat_getir", {"documentId": identity, "page": current_page}
            )
        ).data

    from anayasa_mcp_module.api_client import build_document_url

    expected_type = "BireyselBasvuru" if source == "aym_bb" else "NormDenetimi"
    assert raw == original
    assert result["text"] == body
    assert "markdown_chunk" not in result
    assert "markdown_chunk" not in result["document_data"]
    assert result["id"] == identity
    assert result["source_url"] == raw["source_url"]
    assert result["current_page"] == current_page
    assert result["total_pages"] == total_pages
    assert result["has_more"] is (current_page < total_pages)
    assert live.calls == [
        (
            "get_anayasa_document_unified",
            {
                "document_url": build_document_url(expected_type, identity.split(":", 1)[1]),
                "page_number": current_page,
            },
        )
    ]


@pytest.mark.asyncio
async def test_aym_fetch_keeps_different_empty_and_error_payload_fields(tmp_path):
    cases = [
        (
            {
                "document_data": {"markdown_chunk": "farklı metin"},
                "markdown_chunk": "kanonik metin",
                "current_page": 1,
                "total_pages": 1,
            },
            "farklı metin",
        ),
        (
            {
                "document_data": {"markdown_chunk": ""},
                "markdown_chunk": "",
                "current_page": 1,
                "total_pages": 0,
            },
            "",
        ),
        (
            {
                "document_data": {"markdown_chunk": "kanonik metin"},
                "markdown_chunk": "kanonik metin",
                "error_message": "kaynak hatası",
                "current_page": 1,
                "total_pages": 1,
            },
            "kanonik metin",
        ),
        (
            {
                "document_data": {
                    "markdown_chunk": "kanonik metin",
                    "error_message": "iç kaynak hatası",
                },
                "markdown_chunk": "kanonik metin",
                "current_page": 1,
                "total_pages": 1,
            },
            "kanonik metin",
        ),
    ]
    for raw, expected_nested in cases:
        raw = {"source_url": "https://example.org/aym", **raw}
        original = copy.deepcopy(raw)
        app = FastMCP("test")
        register(
            app,
            IctihatCache(tmp_path / (str(len(expected_nested)) + ".sqlite")),
            EmptyIndex(),
            StructuredLive({"get_anayasa_document_unified": raw}),
        )
        async with Client(app) as client:
            result = (
                await client.call_tool(
                    "ictihat_getir",
                    {
                        "documentId": "aym_bb:00000000-0000-0000-0000-000000000001",
                        "kaynak": "canli",
                    },
                )
            ).data
        assert raw == original
        assert result["document_data"]["markdown_chunk"] == expected_nested
        if raw.get("error_message") or raw["document_data"].get("error_message"):
            assert result["markdown_chunk"] == raw["markdown_chunk"]
            if raw.get("error_message"):
                assert result["error_message"] == raw["error_message"]
        if not raw["markdown_chunk"]:
            assert result["error"] == "empty_or_failed_document"


class ArchiveWithText(EmptyIndex):
    def get(self, identity):
        return {"id": identity, "text": "arşiv metni", "origin": "yerel"}


async def _bedesten_response(tmp_path, *, kaynak="otomatik", page=1):
    body = "0123456789" * 250
    cache = IctihatCache(tmp_path / (kaynak + "-" + str(page) + ".sqlite"))
    metadata = {"markdown_content": body, "source_url": "https://example.org/bedesten"}
    cache.put_ictihat("999", body, metadata)
    app = FastMCP("test")
    register(app, cache, EmptyIndex(), Live())
    async with Client(app) as client:
        result = (
            await client.call_tool(
                "ictihat_getir",
                {
                    "documentId": "999",
                    "kaynak": kaynak,
                    "page": page,
                    "page_size": 1000,
                },
            )
        ).data
    return result, cache, body, metadata


@pytest.mark.asyncio
async def test_bedesten_fallback_cache_hides_only_equal_metadata_text(tmp_path):
    first, cache, body, metadata = await _bedesten_response(tmp_path, page=1)
    second, _, _, _ = await _bedesten_response(tmp_path, page=2)
    third, _, _, _ = await _bedesten_response(tmp_path, page=3)
    overflow, _, _, _ = await _bedesten_response(tmp_path, page=99)

    assert first["text"] + second["text"] + third["text"] == body
    assert first["start"] == 0 and second["start"] == 1000 and third["start"] == 2000
    assert (
        first["sha256"]
        == second["sha256"]
        == third["sha256"]
        == hashlib.sha256(body.encode()).hexdigest()
    )
    assert "markdown_content" not in first["metadata"]
    assert cache.get_ictihat("999")["metadata"] == metadata
    assert overflow["error"] == "page_not_found" and overflow["text"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata", "removed"),
    [
        ({"markdown_content": "aynı metin"}, True),
        ({"markdown_content": "farklı metin"}, False),
        ({"markdown_content": ""}, False),
        ({"source_url": "https://example.org"}, False),
        ({"markdown_content": "aynı metin", "error_message": "kaynak hatası"}, False),
    ],
)
async def test_bedesten_metadata_preserves_different_missing_empty_and_error_fields(
    tmp_path, metadata, removed
):
    body = "aynı metin"
    original = copy.deepcopy(metadata)
    cache = IctihatCache(tmp_path / "cache.sqlite")
    cache.put_ictihat("999", body, metadata)
    app = FastMCP("test")
    register(app, cache, EmptyIndex(), Live())
    async with Client(app) as client:
        result = (await client.call_tool("ictihat_getir", {"documentId": "999"})).data

    assert cache.get_ictihat("999")["metadata"] == original
    if removed:
        assert "markdown_content" not in result["metadata"]
    else:
        assert result["metadata"] == original
    assert _trim_bedesten_metadata(result["metadata"], body) == result["metadata"]


@pytest.mark.asyncio
async def test_bedesten_cache_keeps_source_preference_archive_priority_and_delegates(tmp_path):
    local, _, _, _ = await _bedesten_response(tmp_path, kaynak="yerel")
    assert local["origin"] == "onbellek" and "markdown_content" not in local["metadata"]

    body = "karar içi tahliye metni"
    cache = IctihatCache(tmp_path / "delegates.sqlite")
    cache.put_ictihat("999", body, {"markdown_content": body})
    app = FastMCP("test")
    register(app, cache, EmptyIndex(), Live())
    async with Client(app) as client:
        fetched = (await client.call_tool("fetch", {"id": "999"})).data
        quoted = (
            await client.call_tool(
                "ictihat_icinde_ara", {"documentId": "999", "query": "tahliye"}
            )
        ).data
    assert "markdown_content" not in fetched["metadata"]
    assert quoted["results"] and quoted["sha256"] == hashlib.sha256(body.encode()).hexdigest()

    archive_app = FastMCP("test")
    archive_cache = IctihatCache(tmp_path / "archive-priority.sqlite")
    archive_cache.put_ictihat("999", "cache metni", {"markdown_content": "cache metni"})
    register(archive_app, archive_cache, ArchiveWithText(), Live())
    async with Client(archive_app) as client:
        archive = (await client.call_tool("ictihat_getir", {"documentId": "999"})).data
    assert archive["text"] == "arşiv metni" and "metadata" not in archive


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("top", "nested", "removed"),
    [
        ("Sayıştay metni", "Sayıştay metni", True),
        ("Sayıştay metni", "farklı metin", False),
        ("", "", False),
    ],
)
async def test_sayistay_live_and_legacy_cache_trim_only_exact_duplicates(
    tmp_path, top, nested, removed
):
    raw = {
        "decision_id": "S-1",
        "decision_type": "daire",
        "source_url": "https://example.org/sayistay",
        "document_data": {"decision_id": "S-1", "markdown_content": nested},
        "markdown_content": top,
    }
    original = copy.deepcopy(raw)
    cache = IctihatCache(tmp_path / "cache.sqlite")
    app = FastMCP("test")
    live_client = StructuredLive({"get_sayistay_document_unified": raw})
    register(
        app,
        cache,
        EmptyIndex(),
        live_client,
    )
    args = {"kurum": "sayistay", "parametreler": {"decision_id": "S-1"}}
    async with Client(app) as client:
        live = (await client.call_tool("kurum_karari_getir", args)).data
        cached = (await client.call_tool("kurum_karari_getir", args)).data

    assert raw == original
    for result in (live, cached):
        assert result["data"]["markdown_content"] == top
        assert ("markdown_content" not in result["data"]["document_data"]) is removed
        if not removed:
            assert result["data"]["document_data"]["markdown_content"] == nested
    stored = cache.source_document(
        "sayistay-v2:get_sayistay_document_unified:" + __import__("json").dumps(
            args["parametreler"], sort_keys=True, ensure_ascii=False
        )
    )
    if top:
        assert stored["data"] == raw
        assert len(live_client.calls) == 1
        assert live["origin"] == "canli" and live["checked_live"]
        assert cached["origin"] == "onbellek" and not cached["checked_live"]
    else:
        assert stored is None
        assert len(live_client.calls) == 2


@pytest.mark.asyncio
async def test_sayistay_legacy_cache_is_read_locally_without_live_call(tmp_path):
    raw = {
        "decision_id": "S-legacy",
        "document_data": {"markdown_content": "Sayıştay metni"},
        "markdown_content": "Sayıştay metni",
    }
    original = copy.deepcopy(raw)
    cache = IctihatCache(tmp_path / "cache.sqlite")
    parameters = {"decision_id": "S-legacy"}
    key = "get_sayistay_document_unified:" + __import__("json").dumps(
        parameters, sort_keys=True, ensure_ascii=False
    )
    cache.source_document(key, raw)

    class FailOnLive(StructuredLive):
        async def call(self, name, args):
            raise AssertionError("legacy cache test must not call live source")

    app = FastMCP("test")
    register(app, cache, EmptyIndex(), FailOnLive({}))
    async with Client(app) as client:
        result = (
            await client.call_tool(
                "kurum_karari_getir",
                {"kurum": "sayistay", "parametreler": parameters, "kaynak": "yerel"},
            )
        ).data

    assert result["origin"] == "onbellek" and not result["checked_live"]
    assert result["data"]["markdown_content"] == raw["markdown_content"]
    assert "markdown_content" not in result["data"]["document_data"]
    assert cache.source_document(key)["data"] == original
    assert _trim_sayistay_payload(result["data"]) == result["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        {"markdown_content": "metin", "error_message": "kaynak hatası"},
        {
            "markdown_content": "metin",
            "document_data": {"markdown_content": "metin", "error": "iç hata"},
        },
        {"markdown_content": "metin", "document_data": {}},
    ],
)
async def test_sayistay_error_or_missing_payload_is_not_trimmed(tmp_path, raw):
    raw = {"decision_id": "S-1", **raw}
    original = copy.deepcopy(raw)
    app = FastMCP("test")
    register(
        app,
        IctihatCache(tmp_path / "cache.sqlite"),
        EmptyIndex(),
        StructuredLive({"get_sayistay_document_unified": raw}),
    )
    async with Client(app) as client:
        result = (
            await client.call_tool(
                "kurum_karari_getir", {"kurum": "sayistay", "parametreler": {"id": "S-1"}}
            )
        ).data

    assert raw == original and result["data"] == raw
    assert _trim_sayistay_payload(result["data"]) == result["data"]


@pytest.mark.asyncio
async def test_non_sayistay_institution_payload_is_unchanged(tmp_path):
    raw = {"markdown_content": "kurum metni", "document_data": {"markdown_content": "kurum metni"}}
    original = copy.deepcopy(raw)
    app = FastMCP("test")
    register(
        app,
        IctihatCache(tmp_path / "cache.sqlite"),
        EmptyIndex(),
        StructuredLive({"get_gib_ozelge_document_markdown": raw}),
    )
    async with Client(app) as client:
        result = (
            await client.call_tool(
                "kurum_karari_getir", {"kurum": "gib", "parametreler": {"ozelge_id": 1}}
            )
        ).data
    assert raw == original and result["data"] == raw


@pytest.mark.asyncio
async def test_retired_kik_gives_a_clear_message_and_old_settings_do_not_break_startup(tmp_path, monkeypatch):
    monkeypatch.setenv("MVE_DISABLED_SOURCES", "kik")
    assert disabled_sources() == {}
    monkeypatch.setenv("MVE_DISABLED_SOURCES", "")
    app = FastMCP("test")
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), Live())
    async with Client(app) as client:
        for tool, args in (("kurum_karari_ara", {"query": "ihale"}), ("kurum_karari_getir", {"parametreler": {}}),
                           ("kaynak_durumu", {})):
            with pytest.raises(Exception, match="ekapv2.kik.gov.tr"):
                await client.call_tool(tool, {"kurum": "kik", **args})
