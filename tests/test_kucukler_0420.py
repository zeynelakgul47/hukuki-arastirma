"""0.4.20 küçük düzeltmeler: hata sınıflaması, filtre hatası, null girdiler, rehber, kaynak notları, tekrar elemesi,
esas no sıralaması, ortak turkey_day, çeviri hatasında özgün hata."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastmcp import Client, FastMCP
from pydantic import BaseModel, ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))

from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.errors_tr import explain  # noqa: E402
from hukuki_mcp.index import ArchiveIndex  # noqa: E402
from hukuki_mcp.institution_meta import INSTITUTION_NOTES  # noqa: E402
from hukuki_mcp.query import turkey_day  # noqa: E402
from hukuki_mcp.tools_v2 import _without_live_duplicates, register  # noqa: E402
from hukuki_mcp.upstream import UnsupportedFilterError, Upstream  # noqa: E402
from test_acil_0414 import EmptyIndex, StructuredLive  # noqa: E402


# --- 10: hata sınıflaması ---------------------------------------------------------------------------------------------
def _validation_error(model_name, field="x"):
    model = type(model_name, (BaseModel,), {"__annotations__": {field: int}})
    with pytest.raises(ValidationError) as raised:
        model.model_validate({field: "abc"})
    return raised.value


def test_user_input_validation_error_is_not_reported_as_source_response_problem():
    message = explain(_validation_error("GibDocumentRequest", "ozelge_id"), "kurum_karari_getir",
                      {"kurum": "gib", "parametreler": {"ozelge_id": "abc"}})
    assert message.startswith("Geçersiz girdi (kurum_karari_getir)") and "ozelge_id" in message
    assert "Kaynak yanıtı" not in message and "kimlik geçersiz" not in message
    # Adı Response ile bitmeyen ve alanı argümanlarla eşleşmeyen model: ne girdi ne kaynak diye iddia edilmez
    vague = explain(_validation_error("BedDocumentContent", "markdown"), "ictihat_getir", {"documentId": "1"})
    assert vague.startswith("Doğrulama hatası") and "Geçersiz girdi" not in vague and "kimlik geçersiz" not in vague
    source = explain(_validation_error("BedestenDocumentResponse"), "ictihat_getir", {"documentId": "1"})
    assert source.startswith("Kaynak yanıtı beklenen biçimde okunamadı")


def test_isoformat_error_blames_user_only_when_value_came_from_an_argument():
    mine = explain(ValueError("Invalid isoformat string: '31-12-2023'"), "ictihat_ara", {"start": "31-12-2023"})
    assert "YYYY-MM-DD" in mine and "31-12-2023" in mine
    nested = explain(ValueError("Invalid isoformat string: '31.12.2023'"), "kurum_karari_ara",
                     {"kurum": "gib", "filtreler": {"karar_tarihi_baslangic": "31.12.2023"}})
    assert "YYYY-MM-DD" in nested and "Kaynak yanıtındaki" not in nested
    theirs = explain(ValueError("Invalid isoformat string: 'bozuk'"), "ictihat_ara", {"start": "2023-01-01"})
    assert "Kaynak yanıtındaki" in theirs and "girdi" not in theirs.lower() and "'bozuk'" in theirs


# --- 14: bilinmeyen filtre --------------------------------------------------------------------------------------------
class _App:
    async def get_tools(self):
        class Tool:
            parameters = {"properties": {"keywords": {}}}

        return {"search_x": Tool()}


@pytest.mark.asyncio
async def test_unknown_filter_error_is_meaningful_and_names_the_filter(tmp_path):
    with pytest.raises(UnsupportedFilterError) as raised:
        await Upstream(_App(), None).call("search_x", {"keywords": "a", "uydurma_filtre": 1})
    assert isinstance(raised.value, ValueError) and "uydurma_filtre" in str(raised.value)

    class Live(StructuredLive):
        async def call(self, name, args):
            raise UnsupportedFilterError("Desteklenmeyen filtreler: uydurma_filtre")

    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "c.sqlite"), EmptyIndex(), Live({}))
    async with Client(app) as client:
        out = (await client.call_tool("kurum_karari_ara", {"kurum": "gib", "query": "x", "filtreler": {"uydurma_filtre": 1}})).data
    assert out["error"] == "desteklenmeyen_filtre" and "uydurma_filtre" in out["error_message"]
    assert "ValueError" not in out["error_message"] and out["partial"] is True


# --- 22: null girdiler ------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_null_query_and_id_are_accepted_without_null_in_schema(tmp_path):
    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "c.sqlite"), EmptyIndex(), StructuredLive({"search_gib_ozelge": {"results": []}}))
    async with Client(app) as client:
        for name, args in (
            ("search", {"query": None, "kurum": "gib"}),
            ("kurum_karari_ara", {"kurum": "gib", "query": None}),
        ):
            result = await client.call_tool_mcp(name, args)
            assert not result.isError, (name, result.content[0].text)
        result = await client.call_tool_mcp("fetch", {"id": None})
        assert "Belge kimliği boş" in result.content[0].text  # şema hatası değil, olağan boş-kimlik denetimi
        tools = {t.name: t for t in await client.list_tools()}
    for name in ("search", "fetch", "kurum_karari_ara"):
        assert '"null"' not in json.dumps(tools[name].inputSchema), name
    assert {"query", "kaynak", "sources", "kurum", "filtreler"} <= set(tools["search"].inputSchema["properties"])
    assert {"id", "kurum", "parametreler", "kaynak", "page"} <= set(tools["fetch"].inputSchema["properties"])


# --- 11 / 23: rehber ve araç açıklaması ----------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_guide_and_tool_description_are_accurate():
    guide = (ROOT / "hukuki_mcp" / "guides" / "research.md").read_text(encoding="utf-8")
    assert "kurum sayfaları ek yerel indekste aranır" not in guide
    assert "arsiv_ara(all)" in guide and "match_count" in guide and "truncated" in guide
    from hukuki_mcp import server

    tool = (await server.app.get_tools())["mevzuat_icinde_ara"]
    assert "match_count" in tool.description and "truncated" in tool.description


# --- 13: kaynak notları ---------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_institution_source_notes(tmp_path):
    for kurum in ("gib", "rekabet", "sayistay", "uyusmazlik", "btk"):
        assert INSTITUTION_NOTES[kurum]
    for kurum in ("gib", "rekabet", "sayistay", "uyusmazlik"):
        assert "kanıtlamaz" in INSTITUTION_NOTES[kurum]
    assert not {"kvkk", "bddk", "kik", "sigorta_tahkim"} & set(INSTITUTION_NOTES)  # bunların notu kendi modüllerinde
    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "c.sqlite"), EmptyIndex(), StructuredLive({"search_gib_ozelge": {"results": []}}))
    async with Client(app) as client:
        out = (await client.call_tool("kurum_karari_ara", {"kurum": "gib", "query": "x"})).data
    assert out["source_note"] == INSTITUTION_NOTES["gib"]


# --- 21+26: tekrar elemesi ------------------------------------------------------------------------------------------------
def test_bddk_local_copy_matches_live_item_by_parameters_not_by_pdf_url():
    live = {"decisions": [
        {"id": "d123", "baslik": "A", "url": "https://www.bddk.org.tr/Mevzuat/Detay/123"},
        {"id": "456", "baslik": "B", "url": "https://www.bddk.org.tr/Mevzuat/DokumanGetir/456"},
    ]}

    def row(identity, params, url):
        return {"id": f"bddk:cache:{identity}", "source": "bddk", "get_parameters": params, "source_url": url}

    pdf = "https://www.bddk.org.tr/Mevzuat/EkGetir/123?ekId=1"
    rows = [
        row("a", {"id": "d123"}, pdf),  # aynı karar (Detay): elenir
        row("b", {"url": "https://www.bddk.org.tr/Mevzuat/Detay/123", "page_number": 2}, pdf + "&x"),  # url ile alınmış: elenir
        row("c", {"id": "d124"}, pdf + "&y"),  # farklı karar: kalır
        row("d", {"id": "123"}, pdf + "&z"),  # d'siz 123 başka belge: kalır
        row("e", {"id": 456, "ek": 1}, "https://www.bddk.org.tr/Mevzuat/DokumanGetir/456"),  # PDF'li karar: elenir
        row("f", {"id": "d123", "baska": "x"}, pdf + "&w"),  # bilinmeyen alan: belirsiz, kalır
        {"id": "bddk:cache:g", "source": "bddk", "source_url": None},  # parametresiz: kalır
    ]
    kept = [r["id"].split(":")[-1] for r in _without_live_duplicates(rows, live)]
    assert kept == ["c", "d", "f", "g"]


@pytest.mark.asyncio
async def test_same_bddk_decision_live_and_local_shows_once(tmp_path):
    from hukuki_mcp.supplement import Supplement

    cache = IctihatCache(tmp_path / "c.sqlite")
    supplement = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))
    for key, params in (("bddk:cache:aa", {"id": "d123"}), ("bddk:cache:bb", {"id": "d999"})):
        supplement.put(
            key,
            {"source": "bddk", "get_parameters": params, "source_url": "https://www.bddk.org.tr/Mevzuat/EkGetir/" + key},
            "Faaliyet izni kurul karari metni",
        )
    live = StructuredLive({"search_bddk_kurul_decisions": {"decisions": [
        {"id": "d123", "baslik": "Faaliyet izni", "url": "https://www.bddk.org.tr/Mevzuat/Detay/123"}]}})
    app = FastMCP("t")
    register(app, cache, EmptyIndex(), live)
    async with Client(app) as client:
        out = (await client.call_tool("kurum_karari_ara", {"kurum": "bddk", "query": "faaliyet"})).data
    assert [r["id"] for r in out["local_results"]] == ["bddk:cache:bb"]
    assert out["data"]["decisions"][0]["id"] == "d123"


# --- 20: arsiv_ara esas/karar no -------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_arsiv_ara_puts_exact_docket_match_first(tmp_path):
    root = tmp_path / "input" / "yargitay"
    root.mkdir(parents=True)
    rows = [
        {"id": "yargitay:target", "source": "yargitay", "document_id": "900", "court": "9. Hukuk Dairesi",
         "esas_no": "2026/33", "karar_no": "2026/77", "karar_tarihi": "2026-03-01",
         "text": "kira alacağı davası", "mevzuat_atif": []},
    ] + [
        {"id": f"yargitay:n{i}", "source": "yargitay", "document_id": str(i), "court": "9. Hukuk Dairesi",
         "esas_no": f"2025/{i}", "karar_no": f"2025/{i + 100}", "karar_tarihi": "2025-03-01",
         "text": "ilamda 2026/33 sayılı dosya " * 20, "mevzuat_atif": []}
        for i in range(8)
    ]
    pq.write_table(pa.Table.from_pylist(rows), root / "train.parquet")
    idx = ArchiveIndex(tmp_path / "idx.sqlite")
    idx.build(root.parent, progress=lambda _: None)
    cache = IctihatCache(tmp_path / "c.sqlite")
    app = FastMCP("t")
    register(app, cache, idx, StructuredLive({}))
    assert idx.search('"2026/33"')["results"][0]["id"] != "yargitay:target"  # FTS tek başına hedefi öne almıyor
    async with Client(app) as client:
        for words in (["2026/33"], ["E. 2026/33"], ["e.2026/33"], ["kira", "2026/33"]):
            out = (await client.call_tool("arsiv_ara", {"kelimeler": words, "limit": 5})).data
            assert out["results"][0]["id"] == "yargitay:target", words
            assert out["docket_exact_matches"] == 1
        karar = (await client.call_tool("arsiv_ara", {"kelimeler": ["K. 2026/77"], "limit": 5})).data
        assert karar["results"][0]["id"] == "yargitay:target"
        plain = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira"], "limit": 5})).data
        assert "docket_exact_matches" not in plain  # esas no kalıbı yoksa davranış değişmez


# --- 25: ortak turkey_day -------------------------------------------------------------------------------------------------
def test_turkey_day_modes_keep_each_callers_behaviour():
    assert turkey_day("2020-07-14T21:00:00Z", "") == "2020-07-15"
    assert turkey_day("2020-07-14T21:00:00Z", "14.07.2020") == "2020-07-14"
    naive = "2020-07-14T22:30:00"
    assert turkey_day(naive, "") == "2020-07-15"  # tz yok: UTC sayılır (canlı arama/künye)
    assert turkey_day(naive, "", naive_as_is=True) == "2020-07-14"  # senkron: damganın kendi günü
    assert turkey_day("bozuk-tarih-x", "") == "bozuk-tari"
    assert turkey_day("bozuk", "", unparsable="none") is None
    with pytest.raises(ValueError):
        turkey_day("bozuk-tarih-x", "", unparsable="strict")
    from hukuki_mcp.bedesten_sync import _turkey_day

    assert _turkey_day(SimpleNamespace(kararTarihi="2024-05-05T00:00:00", kararTarihiStr="")) == "2024-05-05"
    assert _turkey_day(SimpleNamespace(kararTarihi="2024-05-05T21:00:00Z", kararTarihiStr="")) == "2024-05-06"
    with pytest.raises(ValueError):
        _turkey_day(SimpleNamespace(kararTarihi="zzzzzzzzzz", kararTarihiStr=""))


# --- 9: çeviri hatası özgün hatayı kaybettirmez ---------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_explain_failure_keeps_original_error(monkeypatch):
    from hukuki_mcp.compact import CompactResponses

    async def broken(context, exc):
        raise RuntimeError("çeviri bozuldu")

    monkeypatch.setattr(CompactResponses, "_explain", staticmethod(broken))
    app = FastMCP("t")

    @app.tool()
    def ictihat_ara() -> dict:
        raise ValueError("özgün hata ayrıntısı")

    app.add_middleware(CompactResponses())
    async with Client(app) as client:
        result = await client.call_tool("ictihat_ara", {}, raise_on_error=False)
    assert result.is_error and "özgün hata ayrıntısı" in result.content[0].text
    assert "çeviri bozuldu" not in result.content[0].text


# --- 6: sayısal exc.code --------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_numeric_exception_code_does_not_become_error_code(tmp_path):
    class HTTPError(Exception):
        code = 404

    class Live(StructuredLive):
        async def call(self, name, args):
            raise HTTPError("yok")

    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "c.sqlite"), EmptyIndex(), Live({}))
    async with Client(app) as client:
        out = (await client.call_tool("kurum_karari_ara", {"kurum": "gib", "query": "x"})).data
    assert out["error"] == "HTTPError" and isinstance(out["error"], str)


# --- 20 (düzeltme): tam eşleşme FTS'siz, sayfa kaybı yok, FTS hatasında da gelir ----------------------------------------------
def _docket_index(tmp_path, extra=0):
    root = tmp_path / "input" / "yargitay"
    root.mkdir(parents=True)
    rows = [
        {"id": "yargitay:t1", "source": "yargitay", "document_id": "900", "court": "9. Hukuk Dairesi",
         "esas_no": "2023/1234", "karar_no": "2023/5", "karar_tarihi": "2023-03-01",
         "text": "kira alacağı davası", "mevzuat_atif": []},
        {"id": "yargitay:t2", "source": "yargitay", "document_id": "901", "court": "3. Hukuk Dairesi",
         "esas_no": "2023/1234", "karar_no": "2023/6", "karar_tarihi": "2023-04-01",
         "text": "tazminat davası", "mevzuat_atif": []},
    ] + [
        {"id": f"yargitay:n{i}", "source": "yargitay", "document_id": str(i), "court": "9. Hukuk Dairesi",
         "esas_no": f"2022/{i}", "karar_no": f"2022/{i + 100}", "karar_tarihi": "2022-03-01",
         "text": "kira sözleşmesi tahliye 2023/1234 sayılı " * 5, "mevzuat_atif": []}
        for i in range(12 + extra)
    ]
    pq.write_table(pa.Table.from_pylist(rows), root / "train.parquet")
    idx = ArchiveIndex(tmp_path / "idx.sqlite")
    idx.build(root.parent, progress=lambda _: None)
    return idx


@pytest.mark.asyncio
async def test_arsiv_ara_exact_docket_with_extra_words_uses_no_fts_and_filters_in_python(tmp_path, monkeypatch):
    idx = _docket_index(tmp_path)
    calls = []
    original = idx.search

    def spy(query="", **kw):
        calls.append((query, kw))
        return original(query, **kw)

    monkeypatch.setattr(idx, "search", spy)
    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "c.sqlite"), idx, StructuredLive({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["2023/1234", "kira"], "limit": 5})).data
        assert [r["id"] for r in out["results"]][:1] == ["yargitay:t1"] and out["docket_exact_matches"] == 1
        both = (await client.call_tool("arsiv_ara", {"kelimeler": ["2023/1234"], "limit": 5})).data
        assert {r["id"] for r in both["results"][:2]} == {"yargitay:t1", "yargitay:t2"}  # kalansız: iki daire de gelir
        dairesiz = (await client.call_tool("arsiv_ara", {"kelimeler": ["E.2023/1234"], "daire": "3. Hukuk Dairesi"})).data
        assert [r["id"] for r in dairesiz["results"]] == ["yargitay:t2"]
    # tam eşleşme aramaları FTS sorgusu içermez (ilk argüman boş); esas_no yolu docs_docket ile
    exact_calls = [(q, kw) for q, kw in calls if "esas_no" in kw or "karar_no" in kw]
    assert exact_calls and all(q == "" for q, _ in exact_calls)


@pytest.mark.asyncio
async def test_arsiv_ara_page_two_loses_no_results_and_fts_error_keeps_exact(tmp_path, monkeypatch):
    idx = _docket_index(tmp_path)
    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "c.sqlite"), idx, StructuredLive({}))
    async with Client(app) as client:
        seen = []
        for page in (1, 2, 3):
            out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira"], "limit": 4, "page": page})).data
            seen += [r["id"] for r in out["results"]]
        direct = [r["id"] for p in (1, 2, 3) for r in idx.search('"kira"', limit=4, page=p)["results"]]
        assert seen == direct  # kalıp yokken davranış aynı
        direct = [r["id"] for p in (1, 2, 3) for r in idx.search('"2023/1234" AND "kira"', limit=4, page=p)["results"]]
        assert len(direct) == 12
        pages = []
        for page in (1, 2, 3):
            out = (await client.call_tool("arsiv_ara", {"kelimeler": ["2023/1234", "kira"], "limit": 4, "page": page})).data
            pages += [r["id"] for r in out["results"]]
        assert set(direct) <= set(pages)  # FTS sonuçlarının hiçbiri kesilmedi
        assert pages[0] == "yargitay:t1"

        original = idx.search

        def failing(query="", **kw):
            if query:
                return {"results": [], "error": "query_timeout", "searched": True}
            return original(query, **kw)

        monkeypatch.setattr(idx, "search", failing)
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["2023/1234", "kira"], "limit": 4})).data
    assert [r["id"] for r in out["results"]] == ["yargitay:t1"] and out["error"] == "query_timeout" and out["partial"] is True


def test_keep_rows_with_words_folds_dotless_i_like_fts():
    from hukuki_mcp import tools_v2

    class Index:
        docs = {"a": {"text": "KİRA bedelinin ICRA yoluyla tahsili"}, "b": {"text": "başka bir konu"}}

        def get(self, rid):
            return self.docs.get(rid)

    rows = [{"id": "a"}, {"id": "b"}]
    assert [r["id"] for r in tools_v2._keep_rows_with_words(Index(), rows, ["KIRA", "icra"])] == ["a"]
    assert [r["id"] for r in tools_v2._keep_rows_with_words(Index(), rows, ["kıra"])] == ["a"]
    assert tools_v2._keep_rows_with_words(Index(), rows, ["olmayan"]) == []


def test_guide_has_source_policy_and_query_writing():
    from hukuki_mcp.guide import read_guide

    text = read_guide()
    for needle in ("## Kaynak ilkesi", "Web araması yalnız kullanıcı açıkça isterse", "## Sorgu yazımı",
                   "alternatif_sorgular", "phrase_sent", "`search`/`fetch`", "query_timeout", "Güncellik sınırı"):
        assert needle in text, needle


@pytest.mark.asyncio
async def test_server_instructions_carry_source_policy():
    from hukuki_mcp import server

    assert "araç çıktısına dayandırın" in server.app.instructions
    assert "web araması yalnız kullanıcı açıkça isterse" in server.app.instructions


# --- 25.10.2026: zorunlu/izinli filtre ve yerel çift kayıt ---------------------------------------------------------------
class _SayistayApp:
    async def get_tools(self):
        class Tool:
            parameters = {"properties": {"keywords": {}, "decision_type": {"enum": ["genel_kurul", "temyiz_kurulu", "daire"],
                                                                         "type": "string"}},
                          "required": ["decision_type"]}

        return {"search_sayistay_unified": Tool()}


@pytest.mark.asyncio
async def test_missing_or_invalid_required_filter_is_named_with_allowed_values():
    up = Upstream(_SayistayApp(), None)
    with pytest.raises(UnsupportedFilterError) as missing:
        await up.call("search_sayistay_unified", {"keywords": "harcırah"})
    assert "decision_type zorunlu" in str(missing.value) and "temyiz_kurulu" in str(missing.value)
    with pytest.raises(UnsupportedFilterError) as wrong:
        await up.call("search_sayistay_unified", {"keywords": "x", "decision_type": "temyiz"})
    assert "'temyiz' geçersiz" in str(wrong.value)


def test_same_institution_document_cached_twice_is_listed_once():
    from hukuki_mcp.tools_v2 import _dedupe_local

    url = "https://www.kvkk.gov.tr/Icerik/8887/2026-1183"
    rows = [{"id": "kvkk:cache:a", "source_url": url, "karar_no": "2026/1183", "get_parameters": {"icerik_id": 8887}},
            {"id": "kvkk:cache:b", "source_url": url, "karar_no": "2026/1183", "get_parameters": {"url": url}},
            {"id": "kik:cache:c", "source_url": "https://ekap/form", "baslik": "A kararı"},
            {"id": "kik:cache:d", "source_url": "https://ekap/form", "baslik": "B kararı"},
            {"id": "x:cache:e", "source_url": url}, {"id": "x:cache:f", "source_url": url}]
    assert [r["id"] for r in _dedupe_local(rows)] == ["kvkk:cache:a", "kik:cache:c", "kik:cache:d", "x:cache:e",
                                                      "x:cache:f"]


# --- 25.10.2026: Sayıştay gövde ayıklama + sayfalama, BDDK "Đ" --------------------------------------------------------
def test_sayistay_document_keeps_only_decision_body():
    import sayistay_mcp_module.client as sayistay

    cls = next(v for v in vars(sayistay).values() if isinstance(v, type) and hasattr(v, "_decision_body_html"))
    page = ('<html><body><header><nav>Hakkımızda Tarihçe Kurumsal</nav></header>'
            '<div class="main" role="main"><nav class="breadcrumb">Ana Sayfa</nav><a href="/KararlarDaire">Listeye Dön</a>'
            '<a href="#">Yazdır</a><div><b>Karar No</b> 98</div><div><b>KARAR</b></div><div>Kamu zararı oluştuğu.</div></div>'
            '<footer>İnönü Bulvarı (+90) 312 295 30 00</footer></body></html>')
    md = cls._convert_html_to_markdown(None, cls._decision_body_html(page))
    assert "Karar No" in md and "Kamu zararı oluştuğu" in md and "<div" not in md
    for shell in ("Hakkımızda", "İnönü", "Listeye Dön", "Yazdır", "Ana Sayfa"):
        assert shell not in md
    assert cls._decision_body_html("<p>gövde yok</p>") == "<p>gövde yok</p>"  # bulunamazsa metin kaybı olmaz


@pytest.mark.asyncio
async def test_long_sayistay_decision_is_paged_and_served_from_cache_per_page(tmp_path):
    body = "A" * 20000 + "B" * 20000 + "C" * 5000
    value = {"decision_id": "42156", "decision_type": "genel_kurul", "markdown_content": body,
             "source_url": "https://www.sayistay.gov.tr/KararlarGenelKurul/Detay/42156/"}
    live = StructuredLive({"get_sayistay_document_unified": value})
    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "c.sqlite"), EmptyIndex(), live)
    params = {"decision_id": "42156", "decision_type": "genel_kurul"}
    async with Client(app) as client:
        first = (await client.call_tool("kurum_karari_getir", {"kurum": "sayistay", "parametreler": params})).data
        third = (await client.call_tool("kurum_karari_getir", {"kurum": "sayistay",
                                                              "parametreler": {**params, "page_number": 3}})).data
        beyond = (await client.call_tool("kurum_karari_getir", {"kurum": "sayistay",
                                                               "parametreler": {**params, "page_number": 4}})).data
    assert first["data"]["markdown_content"] == "A" * 20000 and first["data"]["total_pages"] == 3
    assert first["data"]["has_more"] is True and first["origin"] == "canli"
    assert third["origin"] == "onbellek" and third["data"]["markdown_content"] == "C" * 5000
    assert third["data"]["has_more"] is False and beyond["data"]["error"] == "page_not_found"
    assert beyond["error"] == "page_not_found" and beyond["data"]["total_pages"] == 3
    assert beyond["data"]["source_url"].endswith("/42156/")
    assert [args for _, args in live.calls] == [params]  # vendor'a page_number gitmez; tek canlı istek


def test_old_cached_bddk_text_gets_turkish_capital_i():
    from hukuki_mcp.tools_v2 import _fix_bddk_letters

    assert _fix_bddk_letters({"text": "BANKACILIK DÜZENLEME VE DENETĐM KURULU", "n": 1, "l": ["ĐLGĐLĐ"]}) == {
        "text": "BANKACILIK DÜZENLEME VE DENETİM KURULU", "n": 1, "l": ["İLGİLİ"]}


@pytest.mark.asyncio
async def test_old_cached_bddk_document_is_rewritten_with_capital_i_for_local_search(tmp_path):
    cache = IctihatCache(tmp_path / "c.sqlite")
    params = {"doc_id": "9"}
    cache.source_document("get_bddk_kurul_document_markdown:" + json.dumps(params, sort_keys=True, ensure_ascii=False),
                          {"text": "BANKACILIK DÜZENLEME VE DENETĐM KURULU KARARI", "info": {}})
    app = FastMCP("t")
    register(app, cache, EmptyIndex(), StructuredLive({}))
    async with Client(app) as client:
        out = (await client.call_tool("kurum_karari_getir", {"kurum": "bddk", "parametreler": params})).data
        found = (await client.call_tool("kurum_karari_ara", {"kurum": "bddk", "query": "DENETİM", "kaynak": "yerel"})).data
    assert "DENETİM" in out["data"]["text"] and out["origin"] == "onbellek"
    assert found["results"] and "Đ" not in json.dumps(found["results"], ensure_ascii=False)



def test_btk_pdf_date_is_read_from_pdf_header_not_listing():
    from hukuki_mcp.tools_v2 import _btk_pdf_date

    header = ("BİLGİ TEKNOLOJİLERİ VE İLETİŞİM KURULU\nKARARI\n\nKarar Tarihi\nKarar No\nGündem Konusu\n\n"
              ": 14.12.2012\n: 2012/DK-08/621\n\nKARAR\n08/06/2011 tarihli karar")
    assert _btk_pdf_date({"markdown_chunk": header, "current_page": 1})["pdf_karar_tarihi"] == "2012-12-14"
    first = ": 20.09.2017\n: 2017/DK-YED/271\n: Numara Taşıma\n\nKarar Tarihi\nKarar No"
    assert _btk_pdf_date({"markdown_chunk": first, "current_page": 1})["pdf_karar_tarihi"] == "2017-09-20"
    assert "pdf_karar_tarihi" not in _btk_pdf_date({"markdown_chunk": header, "current_page": 2})
    assert "pdf_karar_tarihi" not in _btk_pdf_date({"markdown_chunk": "Metin : 31.02.2012 Karar Tarihi", "current_page": 1})
    assert "pdf_karar_tarihi" not in _btk_pdf_date({"markdown_chunk": "başlıksız : 14.12.2012", "current_page": 1})


def test_btk_listing_year_mismatch_is_flagged_without_changing_date():
    from hukuki_mcp.tools_v2 import _btk_date_warnings

    out = _btk_date_warnings({"decisions": [
        {"decision_no": "2012/DK-08/621", "decision_date": "2013-12-14"},
        {"decision_no": "2017/DK-YED/271", "decision_date": "2017-09-20"},
        {"decision_no": None, "decision_date": None},
    ]})
    first, second, third = out["decisions"]
    assert first["decision_date"] == "2013-12-14" and "2012" in first["tarih_uyarisi"]
    assert "tarih_uyarisi" not in second and "tarih_uyarisi" not in third


@pytest.mark.asyncio
async def test_btk_getir_adds_pdf_date_and_stores_it_locally(tmp_path):
    from hukuki_mcp.institution_meta import institution_metadata

    chunk = "KARARI\n\nKarar Tarihi\nKarar No\n\n: 14.12.2012\n: 2012/DK-08/621\n\nKARAR metni"
    live = StructuredLive({"get_btk_document_markdown": {"source_url": "https://www.btk.gov.tr/x.pdf",
                                                         "markdown_chunk": chunk, "current_page": 1, "total_pages": 1}})
    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "c.sqlite"), EmptyIndex(), live)
    async with Client(app) as client:
        out = (await client.call_tool("kurum_karari_getir", {"kurum": "btk", "parametreler": {"pdf_url": "https://www.btk.gov.tr/x.pdf"}})).data
    assert out["data"]["pdf_karar_tarihi"] == "2012-12-14"
    assert institution_metadata(out["data"])["pdf_karar_tarihi"] == "2012-12-14"



def test_btk_pdf_date_prefers_labeled_value_and_refuses_ambiguous_headers():
    from hukuki_mcp.tools_v2 import _btk_pdf_date

    labeled = "KARARI\nToplantı No : 12\nKarar Tarihi : 14.12.2012\nKarar No : 2012/DK-08/621"
    assert _btk_pdf_date({"markdown_chunk": labeled, "current_page": 1})["pdf_karar_tarihi"] == "2012-12-14"
    meeting = "KARARI\nToplantı Tarihi\nKarar Tarihi\nKarar No\n\n: 10.12.2012\n: 14.12.2012\n: 2012/DK-08/621"
    out = _btk_pdf_date({"markdown_chunk": meeting, "current_page": 1})
    assert "pdf_karar_tarihi" not in out and out["pdf_karar_tarihi_uyarisi"]
    mismatch = "KARARI\nKarar Tarihi\nKarar No\n\n: 08.06.2011\n: 2012/DK-08/621"
    out = _btk_pdf_date({"markdown_chunk": mismatch, "current_page": 1})
    assert "pdf_karar_tarihi" not in out and "2012" in out["pdf_karar_tarihi_uyarisi"]
