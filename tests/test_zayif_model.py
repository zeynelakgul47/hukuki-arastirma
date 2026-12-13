"""Diğer modellerin (ChatGPT, Notion vb.) sık yaptığı hatalar: yanlış parametre adı, metin-liste, adla mevzuat arama."""

import json
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP

from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.compact import CompactResponses, _repair_arguments


def test_repair_renames_single_unambiguous_synonym_and_splits_lists():
    props = {"kelimeler": {"type": "array"}, "limit": {"type": "integer"}}
    assert _repair_arguments({"query": "kira tespit"}, props) == (
        {"kelimeler": ["kira", "tespit"]}, ["query → kelimeler", "kelimeler: metin → liste ['kira', 'tespit']"]
    )
    props = {"query": {"type": "string"}, "sources": {"type": "array"}}
    fixed, notes = _repair_arguments({"phrase": "kira", "sources": "yargitay, danistay"}, props)
    assert fixed == {"query": "kira", "sources": ["yargitay", "danistay"]} and len(notes) == 2
    fixed, _ = _repair_arguments({"sources": "yargitay"}, props)
    assert fixed["sources"] == ["yargitay"]  # virgülsüz, kelimeler dışı: tek öğe (bölünmez)


def test_repair_does_not_guess_when_ambiguous_or_target_given():
    props = {"query": {"type": "string"}}
    assert _repair_arguments({"phrase": "a", "sorgu": "b"}, props) == ({"phrase": "a", "sorgu": "b"}, [])
    assert _repair_arguments({"query": "a", "phrase": "b"}, props) == ({"query": "a", "phrase": "b"}, [])
    assert _repair_arguments({"istenmeyen": "x"}, props) == ({"istenmeyen": "x"}, [])


@pytest.mark.asyncio
async def test_middleware_repairs_and_reports_then_validation_still_guards():
    app = FastMCP("t")
    app.add_middleware(CompactResponses())

    @app.tool
    def bul(documentId: str, kelimeler: list[str], page: int = 1) -> dict:
        return {"documentId": documentId, "kelimeler": kelimeler}

    @app.tool
    def calis(arama: str = "") -> dict:
        return {"arama": arama}

    async with Client(app) as client:
        out = json.loads((await client.call_tool("bul", {"id": "yargitay:1", "query": "kira tespit"})).content[0].text)
        assert out["documentId"] == "yargitay:1" and out["kelimeler"] == ["kira", "tespit"]
        assert out["parametre_duzeltme"] == ["query → kelimeler", "id → documentId", "kelimeler: metin → liste ['kira', 'tespit']"]
        clean = json.loads((await client.call_tool("bul", {"documentId": "y:1", "kelimeler": ["a"]})).content[0].text)
        assert "parametre_duzeltme" not in clean
        with pytest.raises(Exception) as exc:  # düzeltilemeyen hata yine Türkçe doğrulama hatası
            await client.call_tool("bul", {"documentId": "y:1", "kelimeler": ["a"], "sayfa": 2})
        assert "sayfa" in str(exc.value)


@pytest.mark.asyncio
async def test_mevzuat_ara_puts_title_match_first(monkeypatch, tmp_path):
    from hukuki_mcp import server

    def doc(i, name):
        return SimpleNamespace(model_dump=lambda by_alias=False: {"mevzuat_id": i, "mevzuat_no": None, "mevzuat_adi": name})

    class Source:
        calls = []

        async def search_documents(self, phrase, mevzuat_adi, mevzuat_no, mevzuat_tur_list, page, page_size):
            self.calls.append((phrase, mevzuat_adi, page))
            if mevzuat_adi:
                return SimpleNamespace(documents=[doc("1", "TÜRK BORÇLAR KANUNU")], total_results=1, error_message=None)
            return SimpleNamespace(
                documents=[doc("9", "BİR YÖNETMELİK"), doc("1", "TÜRK BORÇLAR KANUNU")], total_results=73, error_message=None
            )

    monkeypatch.setattr(server, "CACHE", IctihatCache(tmp_path / "c.sqlite"))
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        out = json.loads((await client.call_tool("mevzuat_ara", {"phrase": "Türk Borçlar Kanunu"})).content[0].text)
        assert [d["mevzuat_id"] for d in out["documents"]] == ["1", "9"] and out["title_matches"] == 1
        assert out["total_results"] == 73
        second = json.loads((await client.call_tool("mevzuat_ara", {"phrase": "Türk Borçlar Kanunu", "page": 2})).content[0].text)
        assert "title_matches" not in second  # yalnız ilk sayfada
    assert Source.calls[0][:2] == ("Türk Borçlar Kanunu", "") and Source.calls[1][:2] == ("", "Türk Borçlar Kanunu")


def test_repair_leaves_boolean_or_quoted_words_and_parses_json_text_lists():
    props = {"kelimeler": {"type": "array"}, "keywords": {"type": "array"}}
    for value in ("kira AND tespit", "kira OR tahliye", 'kira "tespit davası"'):
        assert _repair_arguments({"kelimeler": value}, props) == ({"kelimeler": value}, [])  # bölünmez: hata döner
    fixed, notes = _repair_arguments({"kelimeler": '["kira", "tespit"]', "keywords": '["hak ihlali"]'}, props)
    assert fixed == {"kelimeler": ["kira", "tespit"], "keywords": ["hak ihlali"]} and len(notes) == 2
    assert _repair_arguments({"kelimeler": "[kira"}, props) == ({"kelimeler": "[kira"}, [])


@pytest.mark.asyncio
async def test_failed_call_after_repair_mentions_the_repair():
    app = FastMCP("t")
    app.add_middleware(CompactResponses())

    @app.tool
    def bul(documentId: str, page: int = 1) -> dict:
        return {"documentId": documentId}

    async with Client(app) as client:
        with pytest.raises(Exception) as exc:
            await client.call_tool("bul", {"id": "y:1", "page": "iki"})
    assert "id → documentId" in str(exc.value)


@pytest.mark.asyncio
async def test_mevzuat_ara_does_not_mix_title_hits_into_failed_content_search(monkeypatch, tmp_path):
    from hukuki_mcp import server

    class Source:
        async def search_documents(self, phrase, mevzuat_adi, mevzuat_no, mevzuat_tur_list, page, page_size):
            if mevzuat_adi:
                assert mevzuat_tur_list == ["KANUN"]  # tür filtresi başlık aramasına da geçer
                doc = SimpleNamespace(model_dump=lambda by_alias=False: {"mevzuat_id": "1", "mevzuat_adi": "TÜRK BORÇLAR KANUNU"})
                return SimpleNamespace(documents=[doc], total_results=1, error_message=None)
            return SimpleNamespace(documents=[], total_results=0, error_message="upstream 429")

    monkeypatch.setattr(server, "CACHE", IctihatCache(tmp_path / "c.sqlite"))
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        out = json.loads((await client.call_tool("mevzuat_ara", {"phrase": "Türk Borçlar Kanunu", "mevzuat_tur": "KANUN"})).content[0].text)
    assert out["documents"] == [] and out["error_message"] == "upstream 429" and "title_matches" not in out
