import hashlib
import json
import re

import pytest
from fastmcp import Client, FastMCP
from jsonschema import validate
from test_tools import EmptyIndex, Live

from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.guide import read_guide
from hukuki_mcp.query import passages
from hukuki_mcp.supplement import LocalLibrary, Supplement
from hukuki_mcp.tools_v2 import register


def test_passages_prefer_joint_context_and_keep_original_offsets():
    body = (
        "İHTİYAÇ iddiası.\n"
        + "Başka konu. " * 200
        + "\nİhtiyaç sebebiyle tahliye için gereksinimin samimi olması değerlendirilmiştir.\n"
    )
    found = passages(body, "ihtiyaç tahliye samimi", width=200)
    assert len(found[0]["matched_terms"]) == 3
    for row in found:
        assert body[row["start"] : row["end"]] == row["text"]
    assert passages(body, "bulunmayan") == []


def test_supplement_updates_without_duplicates_and_filters_metadata(tmp_path):
    store = Supplement(tmp_path / "extra.sqlite")
    store.put(
        "yargitay:1",
        {
            "source": "yargitay",
            "karar_tarihi": "2026-01-02",
            "court": "9. Hukuk",
            "esas_no": "2025/1",
        },
        "ISLAH ve kira",
    )
    assert store.search("ıslah", start="2025-01-01", sources=["yargitay"])["results"]
    assert not store.search("ıslah", end="2025-01-01")["results"]
    assert not store.search("ıslah", sources=["danistay"])["results"]
    store.put("yargitay:1", {"checked_at": "new"})
    assert store.get("yargitay:1")["text"] == "ISLAH ve kira"
    store.put("yargitay:1", text="Tahliye metni")
    assert not store.search("ıslah")["results"]
    assert len(store.search("tahliye")["results"]) == 1
    assert store.search("tahliye", esas_no="2025/1")["results"]


def test_changed_live_revision_does_not_return_stale_archive_snippet(tmp_path):
    store = Supplement(tmp_path / "extra.sqlite")
    store.put("yargitay:1", {"source": "yargitay"}, "Yeni kira metni")

    class Archive(EmptyIndex):
        def search(self, *a, **kw):
            return {
                "results": [
                    {"id": "yargitay:1", "snippet": {"text": "Eski ıslah metni"}}
                ]
            }

    library = LocalLibrary(Archive(), store)
    assert library.search("ıslah")["results"] == []
    assert library.get("yargitay:1")["text"] == "Yeni kira metni"


def test_cached_live_text_without_docket_fields_does_not_hide_archive_hit(tmp_path):
    # 26.10.2026 nöbetçi: canlıdan getirilip önbelleğe yalnız metinle yazılan karar, esas no/daire filtreli arşiv
    # aramasında hem arşivden (önbellekte var diye) hem önbellekten (künye alanı yok diye) düşüyordu.
    store = Supplement(tmp_path / "extra.sqlite")
    store.put("yargitay:1", {"source": "yargitay"}, "2023/715 E. sayılı kira kararı")

    class Archive(EmptyIndex):
        def search(self, *a, **kw):
            return {"results": [{"id": "yargitay:1", "esas_no": "2023/715", "court": "3. Hukuk Dairesi",
                                 "snippet": {"text": "eski"}}]}

    library = LocalLibrary(Archive(), store)
    for query in ("", '"2023/715"', "kira"):
        rows = library.search(query, esas_no="2023/715", court="3. Hukuk Dairesi")["results"]
        assert [r["id"] for r in rows] == ["yargitay:1"], query
        assert rows[0]["esas_no"] == "2023/715"
        assert "kira kararı" in rows[0]["snippet"]["text"]  # alıntı güncel metinden
        assert rows[0]["snippet_origin"] == "onbellek"
    assert library.search("ıslah", esas_no="2023/715")["results"] == []  # güncel metin sorguya uymuyor


def test_cached_hit_on_another_cache_page_is_not_repeated_from_archive(tmp_path):
    store = Supplement(tmp_path / "extra.sqlite")
    for n in (1, 2):
        store.put(f"yargitay:{n}", {"source": "yargitay", "court": "3. Hukuk Dairesi", "esas_no": f"2023/{n}",
                                    "karar_tarihi": f"2023-01-0{n}"}, "kira tahliye")

    class Archive(EmptyIndex):
        def search(self, *a, page=1, **kw):  # arşiv her sayfada ikisini de bulur
            return {"results": [{"id": "yargitay:1"}, {"id": "yargitay:2"}] if page == 1 else []}

    library = LocalLibrary(Archive(), store)
    pages = [{r["id"] for r in library.search("kira", limit=1, page=p, order="tarih")["results"]} for p in (1, 2)]
    assert pages == [{"yargitay:2"}, {"yargitay:1"}]  # önbellek sırası; arşiv ikisini 1. sayfada tekrar etmez


@pytest.mark.asyncio
async def test_live_text_becomes_searchable_without_network(tmp_path):
    app, live = FastMCP("test"), Live()
    cache = IctihatCache(tmp_path / "cache.sqlite")
    cache.put_ictihat("123", "", {"kararTarihiStr": "02.01.2026", "esasNo": "2025/1"})
    register(app, cache, EmptyIndex(), live)
    async with Client(app) as client:
        await client.call_tool(
            "ictihat_getir", {"documentId": "yargitay:123", "kaynak": "canli"}
        )
        calls = len(live.calls)
        found = (
            await client.call_tool(
                "ictihat_ara",
                {
                    "query": "gerçek",
                    "sources": ["yargitay"],
                    "kaynak": "yerel",
                    "start": "2026-01-01",
                },
            )
        ).data
        assert found["results"][0]["id"] == "yargitay:123" and len(live.calls) == calls
        quotes = (
            await client.call_tool(
                "ictihat_icinde_ara",
                {"documentId": "yargitay:123", "query": "karar", "kaynak": "yerel"},
            )
        ).data
        assert (
            quotes["sha256"]
            == hashlib.sha256("Gerçek karar metni".encode()).hexdigest()
        )
        assert not quotes["partial_document"] and len(live.calls) == calls


@pytest.mark.asyncio
async def test_institution_pages_searchable_and_fetch_parameters_preserved(tmp_path):
    app, live = FastMCP("test"), Live()
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), live)
    async with Client(app) as client:
        args = {"kurum": "gib", "parametreler": {"ozelge_id": 123, "page_number": 2}}
        await client.call_tool("kurum_karari_getir", args)
        calls = len(live.calls)
        found = (
            await client.call_tool(
                "kurum_karari_ara",
                {"kurum": "gib", "query": "karar", "kaynak": "yerel"},
            )
        ).data
        row = found["results"][0]
        assert row["get_parameters"] == args["parametreler"] and row["partial_document"]
        quote = (
            await client.call_tool(
                "ictihat_icinde_ara",
                {"documentId": row["id"], "query": "karar", "kaynak": "yerel"},
            )
        ).data
        assert quote["partial_document"] and len(live.calls) == calls


@pytest.mark.asyncio
async def test_institution_failure_preserves_saved_results(tmp_path):
    app, live = FastMCP("test"), Live()
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), live)
    async with Client(app) as client:
        await client.call_tool(
            "kurum_karari_getir", {"kurum": "gib", "parametreler": {"ozelge_id": 123}}
        )

        async def fail(*args):
            raise TimeoutError()

        live.call = fail
        r = (
            await client.call_tool(
                "kurum_karari_ara", {"kurum": "gib", "query": "karar"}
            )
        ).data
        assert r["partial"] and r["error"] == "TimeoutError" and r["local_results"]


@pytest.mark.asyncio
async def test_guide_tool_resource_prompt_and_examples_match_actual_schema(tmp_path):
    app = FastMCP("test")
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), Live())
    assert "legal_research_guide" in app.instructions
    async with Client(app) as client:
        guide = (await client.call_tool("legal_research_guide", {})).data
        from hukuki_mcp import __version__

        assert guide["version"] == __version__ and guide["text"] == read_guide()
        resource = await client.read_resource("hukuki://research-guide")
        assert resource[0].text == read_guide()
        prompt = await client.get_prompt("hukuki_arastirma_rehberi", {})
        assert prompt.messages[0].content.text == read_guide()
    schemas = await app.get_tools()
    for example in re.findall(r"```json\n(.*?)\n```", read_guide(), re.DOTALL):
        args = json.loads(example)
        name = "kurum_karari_ara" if "kurum" in args else "ictihat_ara"
        validate(args, schemas[name].parameters)
    assert "**❗ Deneme sürümü" not in read_guide()


def test_fill_docket_prefers_archive_then_header_and_never_guesses_date():
    from hukuki_mcp.supplement import fill_docket

    base = {"source": "yargitay", "court": None, "esas_no": None, "karar_no": None, "karar_tarihi": None}
    header = "**3. Hukuk Dairesi \xa0\xa0\xa0\xa02023/715 E. \xa0, \xa02023/2249 K.**\n\n**\"İçtihat Metni\"**"
    archive = {"court": "3. Hukuk Dairesi", "esas_no": "2023/715", "karar_no": "2023/2249", "karar_tarihi": "2023-09-18"}
    assert fill_docket(base, archive, header, "yargitay") == {**base, **archive}
    from_header = fill_docket(base, None, header, "yargitay")
    assert (from_header["court"], from_header["esas_no"], from_header["karar_no"]) == ("3. Hukuk Dairesi", "2023/715", "2023/2249")
    assert from_header["karar_tarihi"] is None  # tarih başlıktan tahmin edilmez
    danistay = "**Danıştay 6. Daire Başkanlığı \xa0\xa02024/3149 E. \xa0, \xa02025/7224 K.**"
    filled = fill_docket({**base, "source": "danistay"}, None, danistay, "danistay")
    assert (filled["esas_no"], filled["karar_no"], filled["court"]) == ("2024/3149", "2025/7224", None)  # daire biçimi farklı
    assert fill_docket({**base, "esas_no": "2020/1"}, None, header, "yargitay")["esas_no"] == "2020/1"  # dolu alana dokunmaz
    assert fill_docket(base, None, "T.C. İSTANBUL BÖLGE ADLİYE MAHKEMESİ", "emsal") == base


@pytest.mark.asyncio
async def test_live_fetch_caches_docket_from_archive_so_filtered_local_search_finds_it(tmp_path):
    class Archive(EmptyIndex):
        def get(self, identity):
            return {"id": identity, "court": "3. Hukuk Dairesi", "esas_no": "2023/715", "karar_no": "2023/2249",
                    "karar_tarihi": "2023-09-18"} if identity == "yargitay:123" else None

    app, live = FastMCP("test"), Live()
    cache = IctihatCache(tmp_path / "cache.sqlite")
    register(app, cache, Archive(), live)
    async with Client(app) as client:
        await client.call_tool("ictihat_getir", {"documentId": "yargitay:123", "kaynak": "canli"})
    saved = Supplement(tmp_path / "canli-ek-index.sqlite").get("yargitay:123")
    assert (saved["court"], saved["esas_no"], saved["karar_tarihi"]) == ("3. Hukuk Dairesi", "2023/715", "2023-09-18")


def test_fill_docket_ignores_quoted_or_second_line_dockets_and_header_when_archive_has_row():
    from hukuki_mcp.supplement import fill_docket

    base = {"source": "yargitay", "court": None, "esas_no": None, "karar_no": None, "karar_tarihi": None}
    quoted = "Davacı vekili, ilk derece mahkemesinin 2019/45 E., 2020/12 K. sayılı kararına itiraz etmiştir."
    assert fill_docket(base, None, quoted, "yargitay") == base
    second = "İçtihat Metni\n3. Hukuk Dairesi 2023/715 E. , 2023/2249 K."
    assert fill_docket(base, None, second, "yargitay") == base
    header = "**3. Hukuk Dairesi 2023/715 E. , 2023/2249 K.**"
    assert fill_docket({**base, "source": "emsal"}, None, header, "emsal")["esas_no"] is None  # emsal'de başlık okunmaz
    archive = {"court": "", "esas_no": "2023/715", "karar_no": "2023/2249", "karar_tarihi": "2023-09-18"}
    filled = fill_docket(base, archive, "**5. Hukuk Dairesi 2099/1 E. , 2099/2 K.**", "yargitay")
    assert (filled["esas_no"], filled["court"]) == ("2023/715", None)  # arşiv varken başlık hiç kullanılmaz
