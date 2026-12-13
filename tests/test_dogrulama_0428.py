import pytest
from fastmcp import Client, FastMCP
from test_tools import EmptyIndex, Live

from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.query import verify_quote
from hukuki_mcp.research import Research, docket_status
from hukuki_mcp.tools_v2 import register

BODY = "Davacı vekili dava dilekçesinde,\nkira bedelinin  tespitini istemiştir. Hakkaniyet indirimi %10 yapılmalıdır."


def test_verify_quote_levels_and_offsets():
    exact = verify_quote(BODY, "Hakkaniyet indirimi %10 yapılmalıdır.")
    assert exact["durum"] == "birebir" and BODY[exact["start"] : exact["end"]] == exact["alinti"]
    spaced = verify_quote(BODY, "kira bedelinin tespitini istemiştir")
    assert spaced["durum"] == "bosluk_farki" and BODY[spaced["start"] : spaced["end"]] == spaced["alinti"]
    folded = verify_quote(BODY, "HAKKANİYET İNDİRİMİ %10")
    assert folded["durum"] == "buyuk_kucuk_harf_farki" and folded["alinti"] == "Hakkaniyet indirimi %10"
    quoted = "Mahkeme “kira bedeli” ve kiracı’nın durumunu – birlikte – değerlendirdi…"
    punct = verify_quote(quoted, 'mahkeme "kira bedeli" ve kiracı\'nın durumunu - birlikte - değerlendirdi...')
    assert punct["durum"] == "noktalama_farki" and punct["alinti"] == quoted and punct["end"] == len(quoted)
    missing = verify_quote(BODY, "Hakkaniyet indirimi %20 yapılmalıdır.")  # tek rakam farkı: bulunamaz
    assert missing["durum"] == "bulunamadi" and "start" not in missing
    with pytest.raises(ValueError):
        verify_quote(BODY, "kısa")


def test_docket_status_states():
    row = {"id": "yargitay:1", "court": "3. Hukuk Dairesi", "esas_no": "2025/572", "karar_no": "2025/3948",
           "karar_tarihi": "2025-09-10"}
    copy = {**row, "id": "emsal:9", "court": "Yargıtay 3. Hukuk Dairesi"}  # aynı karar, başka kaynakta
    assert docket_status([row, copy], "2025/572", "2025/3948", False)["durum"] == "eslesti"
    other = {**row, "id": "yargitay:2", "court": "12. Hukuk Dairesi", "karar_tarihi": "2025-03-01"}
    assert docket_status([row, other], "2025/572", "2025/3948", False)["durum"] == "birden_cok_aday"
    assert docket_status([], "2025/572", "2025/3948", False)["durum"] == "bulunamadi"
    assert docket_status([], "2025/572", "2025/3948", True)["durum"] == "bulunamadi_eksik_arama"
    # Kesik liste (limit) veya 2. sayfa kesin hüküm vermez.
    assert docket_status([row], "2025/572", "2025/3948", False, 1, True)["durum"] == "eslesti_liste_eksik"
    assert docket_status([row], "2025/572", "2025/3948", False, 2, False)["durum"] == "hesaplanmadi"


class FakeArchive(EmptyIndex):
    def __init__(self):
        self.seen = []

    def status(self):
        return {"ready": True, "complete": True, "indexed": 1, "expected": 1}

    def search(self, query, **kw):
        self.seen.append(kw)
        return {"results": [], "coverage": {"complete": True}}


@pytest.mark.asyncio
async def test_docket_status_is_computed_after_alternative_timeouts_and_spaces_are_removed(monkeypatch):
    archive = FakeArchive()

    async def live(query, **kw):
        return {"results": []}

    research = Research(archive, live)
    out = await research.search("", kaynak="yerel", esas_no="2025/ 572", karar_no=" 2025/3948")
    assert archive.seen[0]["esas_no"] == "2025/572" and archive.seen[0]["karar_no"] == "2025/3948"
    assert out["kunye_durumu"]["durum"] == "bulunamadi"

    original = Research.search

    async def search(self, query="", **kw):
        if query == "yavas":
            raise TimeoutError
        return await original(self, query, **kw)

    monkeypatch.setattr(Research, "search", search)
    out = await research.search("kira", kaynak="yerel", esas_no="2025/572", karar_no="2025/3948",
                                alternatif_sorgular=["yavas"])
    assert out["partial"] is True and out["kunye_durumu"]["durum"] == "bulunamadi_eksik_arama"


class OneDoc(EmptyIndex):
    def get(self, identity):
        return {"id": identity, "text": BODY, "origin": "yerel"} if identity == "yargitay:5" else None


@pytest.mark.asyncio
async def test_ictihat_icinde_ara_verifies_quotes(tmp_path):
    app = FastMCP("test")
    register(app, IctihatCache(tmp_path / "cache.sqlite"), OneDoc(), Live())
    async with Client(app) as client:
        got = (await client.call_tool("ictihat_icinde_ara", {"documentId": "yargitay:5", "kaynak": "yerel",
                                                            "alinti": "kira bedelinin tespitini istemiştir"})).data
        assert got["alinti_dogrulama"]["durum"] == "bosluk_farki" and got["results"] == []
        both = (await client.call_tool("ictihat_icinde_ara", {"documentId": "yargitay:5", "kaynak": "yerel",
                                                             "query": "hakkaniyet", "alinti": "yok olan bir cümle"})).data
        assert both["results"] and both["alinti_dogrulama"]["durum"] == "bulunamadi"
        plain = (await client.call_tool("ictihat_icinde_ara", {"documentId": "yargitay:5", "kaynak": "yerel",
                                                              "query": "hakkaniyet"})).data
        assert "alinti_dogrulama" not in plain
        with pytest.raises(Exception, match="query veya alinti"):
            await client.call_tool("ictihat_icinde_ara", {"documentId": "yargitay:5", "kaynak": "yerel"})
