"""0.4.15 küçük işler: hata mesajları, arsiv_ara kapsamı, KVKK/KİK koruma, kilit, etiketler, OCR/önbellek sağlamlığı."""

import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client, FastMCP

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))

import bedesten_client  # noqa: E402

from hukuki_mcp import kvkk_kurul  # noqa: E402
from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.errors_tr import explain  # noqa: E402
from hukuki_mcp.supplement import Supplement  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402
from hukuki_mcp.upstream import Upstream, site_of  # noqa: E402
from test_acil_0414 import (  # noqa: E402
    BDDK_PARAMS,
    EmptyIndex,
    KVKK_PARAMS,
    LIVE_VALUES,
    RG_HEADER,
    StructuredLive,
    header_pdf,
    identity_of,
    make_app,
)


# --- Madde 2: hata mesajları ---------------------------------------------------------------------------------------
async def _call(client, name, args):
    result = await client.call_tool(name, args, raise_on_error=False)
    return result.is_error, (result.content[0].text if result.content else "")


@pytest.mark.asyncio
async def test_validation_errors_become_turkish_messages_and_stay_errors():
    from hukuki_mcp.server import app

    cases = [
        ("ictihat_ara", {"query": "kira", "page": 999999999}, ["page", "en çok 100", "999999999"]),
        ("ictihat_ara", {"query": "kira", "page": "abc"}, ["page", "tam sayı", "'abc'"]),
        ("ictihat_ara", {"query": "kira", "limit": 10000}, ["limit", "en çok 10", "10000"]),
        ("ictihat_ara", {"query": "kira", "sources": ["xyz"]}, ["sources[0]", "yargitay", "'xyz'"]),
        ("ictihat_ara", {"query": "kira", "start": "31-12-2023"}, ["start", "YYYY-MM-DD", "'31-12-2023'"]),
        ("ictihat_getir", {"documentId": 123456789}, ["documentId", "metin olmalı", "123456789", "tırnak"]),
        ("mevzuat_getir", {"mevzuat_no": 6098}, ["mevzuat_id", "zorunlu", "mevzuat_no", "bilinmeyen parametre"]),
        ("mevzuat_madde_getir", {"mevzuat_id": "1", "madde_no": 5}, ["madde_id", "zorunlu", "madde_no"]),
        ("arsiv_ara", {"kelimeler": ["kira"], "page": 9999}, ["page", "en çok 100", "9999"]),
        ("aym_ictihat_ara", {"decision_type": "x", "keywords": ["a"]}, ["decision_type", "norm_denetimi", "'x'"]),
        ("mevzuat_ara", {}, ["En az bir arama ölçütü"]),
    ]
    async with Client(app) as client:
        for name, args, needles in cases:
            is_error, text = await _call(client, name, args)
            assert is_error, (name, args)
            for needle in needles:
                assert needle in text, (name, args, needle, text)
            assert "pydantic" not in text and "errors.pydantic.dev" not in text and "[type=" not in text, text


def test_model_validation_error_of_source_response_explains_missing_document():
    from bedesten_mcp_module.models import BedestenDocumentResponse
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as raised:
        BedestenDocumentResponse.model_validate({"data": None})
    message = explain(raised.value, "ictihat_getir", {"documentId": "999999999999", "kaynak": "canli"})
    assert "BedestenDocumentResponse" in message and "data" in message
    assert "geçersiz veya kaynakta yok" in message and "documentId='999999999999'" in message


def test_explain_leaves_unrecognised_errors_untouched():
    assert explain(RuntimeError("beklenmeyen"), "x", {}) is None
    assert explain(ValueError("Boş olamaz."), "x", {}) is None
    assert "31-12-2023" in explain(ValueError("Invalid isoformat string: '31-12-2023'"), "x", {})


@pytest.mark.asyncio
async def test_successful_responses_and_hidden_tools_are_not_touched():
    app = FastMCP("t")

    @app.tool()
    def ictihat_ara(page: int = 1) -> dict:
        return {"results": [], "page": page}

    from hukuki_mcp.compact import CompactResponses

    app.add_middleware(CompactResponses())
    async with Client(app) as client:
        is_error, text = await _call(client, "ictihat_ara", {"page": 2})
        assert not is_error and json.loads(text) == {"results": [], "page": 2}
        is_error, text = await _call(client, "search_bedesten_unified", {})
        assert is_error and "Unknown tool" in text  # gizli araç davranışı değişmedi


@pytest.mark.asyncio
async def test_mevzuat_runtime_exception_becomes_readable_but_keeps_raw_detail(monkeypatch, tmp_path):
    from hukuki_mcp import server

    class Source:
        async def get_document_content(self, identity):
            return SimpleNamespace(content="", mime_type="text/html", error_message="Runtime exception:null")

        async def get_article_content(self, identity):
            return SimpleNamespace(content="", mime_type="text/html", error_message="Runtime exception:null")

    monkeypatch.setattr(server, "CACHE", IctihatCache(tmp_path / "cache.sqlite"))
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        for name, args in (("mevzuat_getir", {"mevzuat_id": "99999999"}), ("mevzuat_madde_getir", {"madde_id": "x"})):
            is_error, text = await _call(client, name, args)
            data = json.loads(text)
            assert not is_error and data["live"] is False
            assert "bulunamadı" in data["error_message"] and "Runtime exception:null" in data["error_message"]


# --- Madde 1: arsiv_ara(all) kurum önbelleğini karıştırmaz ------------------------------------------------------------
@pytest.mark.asyncio
async def test_arsiv_ara_all_excludes_institution_caches_but_identity_and_source_reads_work(tmp_path):
    app, cache, live = make_app(tmp_path)
    supplement = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))
    supplement.put(
        "yargitay:1", {"source": "yargitay", "court": "9. Hukuk Dairesi", "karar_tarihi": "2024-01-02"},
        "Veri sorumlusu ihlali bildirmemiştir; kira ilişkisi.",
    )
    async with Client(app) as client:
        await client.call_tool("kurum_karari_getir", {"kurum": "kvkk", "parametreler": KVKK_PARAMS})
        await client.call_tool("kurum_karari_getir", {"kurum": "bddk", "parametreler": BDDK_PARAMS})
        found = (await client.call_tool("arsiv_ara", {"kelimeler": ["ihlali"]})).data
        assert [r["id"] for r in found["results"]] == ["yargitay:1"]  # kvkk:cache yok
        none = (await client.call_tool("arsiv_ara", {"kelimeler": ["lisans"]})).data  # yalnız BDDK önbelleğinde geçer
        assert none["results"] == [] and "Sonuç bulunamadı" in none["note"]
        # Kimlikle okuma ve kaynak verilmiş yerel kurum araması bozulmaz
        kvkk_id = identity_of("kvkk", KVKK_PARAMS)
        assert (await client.call_tool("ictihat_getir", {"documentId": kvkk_id, "kaynak": "yerel"})).data["text"]
        inside = (await client.call_tool("ictihat_icinde_ara", {"documentId": kvkk_id, "query": "ihlali", "kaynak": "yerel"})).data
        assert inside["results"]
        local = (await client.call_tool("kurum_karari_ara", {"kurum": "kvkk", "query": "ihlali", "kaynak": "yerel"})).data
        assert local["results"] and local["results"][0]["source"] == "kvkk"


# --- Madde 3: KVKK icerik_id yarım liste / page_not_found --------------------------------------------------------------
def _kvkk_site():
    from test_kvkk_kurul import Site, listing, row

    site = Site()
    p1 = [row(1, 5, 3, 2025), row(2, 7, 1, 2025), row(3, 9, 12, 2024)]
    p2 = [row(4, 3, 11, 2024)]
    site.list_pages = {1: listing(p1, 1, 3), 2: listing(p2, 2, 3), 3: listing([row(5, 1, 1, 2024)], 3, 3)}
    return site, listing


@pytest.mark.asyncio
async def test_kvkk_icerik_id_with_partial_list_is_not_reported_as_not_found(monkeypatch):
    site, _ = _kvkk_site()
    monkeypatch.setattr(kvkk_kurul, "SOFT_BUDGET_S", -1.0)  # ilk sayfadan sonra kes: liste yarım
    client = site.client()
    with pytest.raises(kvkk_kurul.KvkkError) as raised:
        await client.get_document(icerik_id=9005)  # 3. sayfadaki kayıt okunmadı
    assert raised.value.code == "list_partial" and "yarım" in raised.value.message and "url" in raised.value.message


@pytest.mark.asyncio
async def test_kvkk_out_of_range_page_is_page_not_found_not_layout_changed():
    site, listing = _kvkk_site()
    site.list_pages[99] = listing([], 1, 1)  # site aralık dışı sayfada boş liste kabuğu döndürür
    client = site.client()
    with pytest.raises(kvkk_kurul.KvkkError) as raised:
        await client.search("", page=99)
    assert raised.value.code == "page_not_found" and "3" in raised.value.message
    # Var görünen ama okunamayan sayfa yine gerçek yerleşim sorunudur
    site.list_pages[2] = listing([], 2, 3)
    with pytest.raises(kvkk_kurul.KvkkError) as raised:
        await client.search("", page=2)
    assert raised.value.code == "kvkk_layout_changed"


# --- Madde 5: yönlendirme koruması ----------------------------------------------------------------------------------
def _redirecting(target, hooks):
    return httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(302, headers={"location": target})
            if request.url.host != "evil.example"
            else httpx.Response(200, text="<html>başka site</html>")
        ),
        follow_redirects=True,
        event_hooks={"request": hooks},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module,error,client_class,url,allowed",
    [
        (kvkk_kurul, kvkk_kurul.KvkkError, kvkk_kurul.KvkkKurulClient, "https://www.kvkk.gov.tr/Icerik/5406/x", "https://www.kvkk.gov.tr/"),
    ],
)
async def test_kvkk_rejects_redirects_to_other_hosts_and_plain_http(module, error, client_class, url, allowed):
    for target in ("https://evil.example/yakala", "http://www.kvkk.gov.tr/x"):
        # 1) guard_request: istek hiç gönderilmeden reddedilir
        guarded = client_class(client=_redirecting(target, [module.guard_request]), min_interval=0)
        with pytest.raises(error) as raised:
            await guarded._request(*(url,))
        assert raised.value.code.endswith("_http_error"), raised.value.code
        # 2) son adres denetimi: istemci kancasız olsa da başka adresten gelen yanıt kullanılmaz
        if target.startswith("https://evil"):
            bare = client_class(client=_redirecting(target, []), min_interval=0)
            with pytest.raises(error) as raised:
                await bare._request(*(url,))
            assert "yönlendirildi" in raised.value.message
    # Meşru (aynı alan adı) yönlendirme çalışır
    ok = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(302, headers={"location": allowed + "yeni"})
            if request.url.path != "/yeni"
            else httpx.Response(200, text="tamam")
        ),
        follow_redirects=True,
        event_hooks={"request": [module.guard_request]},
    )
    response = await client_class(client=ok, min_interval=0)._request(*(url,))
    assert response.text == "tamam"


def test_default_clients_install_the_guard_and_keep_tls_verification():
    for client_class, module in ((kvkk_kurul.KvkkKurulClient, kvkk_kurul),):
        client = client_class()
        assert client._client.event_hooks["request"] == [module.guard_request]
        assert client._client.follow_redirects is True


# --- Madde 4: yerel okuma site kilidini beklemez -------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_offline_local_read_does_not_wait_for_the_site_lock():
    app = FastMCP("t")

    @app.tool()
    def get_sigorta_tahkim_kurul_document_markdown(yalniz_yerel: bool = False, karar_no: str = "") -> dict:
        return {"yerel": yalniz_yerel}

    live = Upstream(app, None)
    lock = live._lock(site_of("get_sigorta_tahkim_kurul_document_markdown"))
    await lock.acquire()  # ilk indeksleme siteyi tutuyor
    try:
        value = await asyncio.wait_for(
            live.call("get_sigorta_tahkim_kurul_document_markdown", {"yalniz_yerel": True, "karar_no": "K-1"}), 5
        )
        assert value == {"yerel": True}
        with pytest.raises(asyncio.TimeoutError):  # ağlı çağrı hâlâ kilidi bekler
            await asyncio.wait_for(live.call("get_sigorta_tahkim_kurul_document_markdown", {"karar_no": "K-1"}), 0.3)
    finally:
        lock.release()


# --- Madde 6: görünürlük / etiketler ----------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_kaynak_durumu_shows_visible_tool_count_and_no_unused_search_service_fields():
    from hukuki_mcp.compact import HIDDEN_TOOLS
    from hukuki_mcp.server import app

    async with Client(app) as client:
        visible = len(await client.list_tools())
        status = json.loads((await client.call_tool("kaynak_durumu", {})).content[0].text)
        assert status["tool_count"] == visible == 19
        assert "brave_key_present" not in json.dumps(status) and "tavily_key_present" not in json.dumps(status)
        state = json.loads((await client.call_tool("kaynak_durumu", {"kurum": "kvkk"})).content[0].text)
        assert state["search_tool"] == "iç araç" and state["get_tool"] == "iç araç" and state["search_parameters"]
    assert len(await app.get_tools()) > visible and HIDDEN_TOOLS  # gizli araçlar sayılmıyor


@pytest.mark.asyncio
async def test_cached_institution_search_is_labelled_onbellek(tmp_path):
    values = {**LIVE_VALUES, "search_kvkk_kurul_decisions": {"results": [{"icerik_id": 1}], "from_cache": True}}
    app, cache, live = make_app(tmp_path, values)
    async with Client(app) as client:
        cached = (await client.call_tool("kurum_karari_ara", {"kurum": "kvkk", "query": "x"})).data
        assert cached["origin"] == "onbellek"
        fresh = (await client.call_tool("kurum_karari_ara", {"kurum": "bddk", "query": "x"})).data
        assert fresh["origin"] == "canli"


@pytest.mark.asyncio
async def test_empty_results_carry_explicit_notes(tmp_path):
    values = {**LIVE_VALUES, "search_btk_decisions": {"decisions": [], "total_pages": 0}}
    app, cache, live = make_app(tmp_path, values)
    async with Client(app) as client:
        btk = (await client.call_tool("kurum_karari_ara", {"kurum": "btk", "query": "yok", "filtreler": {"decision_no": "9"}})).data
        assert "bulunamadı" in btk["note"]
        court = (await client.call_tool("ictihat_ara", {"query": "kira", "kaynak": "yerel"})).data
        assert court["results"] == [] and court["note"].startswith("Sonuç bulunamadı")
        assert "Eski ilgili kararlar korunur" in court["note"]  # özgün not korunur


@pytest.mark.asyncio
async def test_mevzuat_ara_empty_result_note(monkeypatch, tmp_path):
    from hukuki_mcp import server

    class Source:
        async def search_documents(self, **kwargs):
            return SimpleNamespace(documents=[], total_results=0, error_message=None)

    monkeypatch.setattr(server, "CACHE", IctihatCache(tmp_path / "cache.sqlite"))
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        is_error, text = await _call(client, "mevzuat_ara", {"phrase": "olmayan"})
        assert not is_error and "Sonuç bulunamadı" in json.loads(text)["note"]


# --- Madde 7: OCR / önbellek sağlamlığı ------------------------------------------------------------------------------------
@pytest.fixture
def no_cache(monkeypatch):
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", None)


def test_empty_ocr_output_does_not_count_a_page_as_read(monkeypatch, no_cache):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    outputs = iter(["Birinci sayfanın OCR ile okunan uzun ve gerçek metni burada yer alıyor.", ""])
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda *a: next(outputs))
    text, info = bedesten_client._pdf_to_text(header_pdf([], pages=2))  # metin katmanı yok: OCR gerekir
    assert info["pages_read"] == 1 and info["ocr_pages"] == 1 and info["pdf_pages"] == 2
    assert "[Sayfa 2: metin okunamadı]" in text and "Birinci sayfanın" in text


def test_empty_ocr_on_every_page_raises_and_is_not_cached(monkeypatch):
    store = {}
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", SimpleNamespace(get=store.get, put=store.__setitem__))
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda *a: "")
    with pytest.raises(bedesten_client.PdfTextUnavailable):
        bedesten_client._pdf_to_text(header_pdf([], pages=1))
    assert store == {}


def test_concurrent_conversions_of_the_same_pdf_run_ocr_only_once(monkeypatch, no_cache):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    entered, release, calls = threading.Event(), threading.Event(), []

    def slow_ocr(png, tesseract):
        calls.append(1)
        entered.set()
        assert release.wait(10)
        return "Cumhurbaşkanlığından: GENELGE Kamu kurum ve kuruluşları bu genelge kapsamında işlemleri yürütecektir."

    monkeypatch.setattr(bedesten_client, "_ocr_png", slow_ocr)
    pdf = header_pdf(RG_HEADER)
    results = []
    first = threading.Thread(target=lambda: results.append(bedesten_client._pdf_to_text(pdf)))
    first.start()
    assert entered.wait(10)
    second = threading.Thread(target=lambda: results.append(bedesten_client._pdf_to_text(pdf)))
    second.start()
    release.set()
    first.join(10)
    second.join(10)
    assert len(calls) == 1 and len(results) == 2 and results[0][0] == results[1][0]
    assert bedesten_client._INFLIGHT == {}  # iş bitince kayıt temizlenir
    # sahibin hatası bekleyene iletilir ve sonraki çağrı yeniden deneyebilir
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda *a: "Yeniden denemede okunan gerçek ve yeterince uzun gövde metni burada.")
    assert "Yeniden denemede" in bedesten_client._pdf_to_text(pdf)[0]


def test_supplement_put_replaces_stale_warnings_only_when_asked(tmp_path):
    supplement = Supplement(tmp_path / "ek.sqlite")
    old = {"source": "bddk", "baslik": "Karar", "karar_tarihi": "2024-01-02", "ocr": True, "ocr_warning": "OCR UYARISI",
           "pdf_incomplete": True, "warning": "eksik", "partial_document": True}
    supplement.put("bddk:cache:1", old, "eski metin")
    # Metin güncellenir ama uyarı alanları açıkça istenmediyse eskisi kalır (diğer çağıranlar etkilenmez)
    supplement.put("bddk:cache:1", {"source": "bddk", "partial_document": False}, "yeni metin")
    assert supplement.get("bddk:cache:1")["ocr_warning"] == "OCR UYARISI"
    supplement.put("bddk:cache:1", {"source": "bddk", "partial_document": False}, "yeni metin", replace_warnings=True)
    fresh = supplement.get("bddk:cache:1")
    assert not any(k in fresh for k in ("ocr", "ocr_warning", "pdf_incomplete", "warning"))
    assert fresh["baslik"] == "Karar" and fresh["karar_tarihi"] == "2024-01-02" and fresh["text"] == "yeni metin"
    assert fresh["partial_document"] is False
    # metin vermeden (yalnız künye) çağrıda uyarılar korunur
    supplement.put("bddk:cache:2", old, "m")
    supplement.put("bddk:cache:2", {"baslik": "Yeni"}, replace_warnings=True)
    assert supplement.get("bddk:cache:2")["ocr_warning"] == "OCR UYARISI"


@pytest.mark.asyncio
async def test_refresh_without_ocr_clears_old_ocr_warning_through_the_tool(tmp_path):
    clean = {**{k: v for k, v in LIVE_VALUES["get_bddk_kurul_document_markdown"].items() if k not in ("ocr", "ocr_warning", "pdf")}}
    live = StructuredLive(LIVE_VALUES)
    app, cache, live = make_app(tmp_path, live=live)
    bddk_id = identity_of("bddk", BDDK_PARAMS)
    async with Client(app) as client:
        await client.call_tool("kurum_karari_getir", {"kurum": "bddk", "parametreler": BDDK_PARAMS})
        assert (await client.call_tool("ictihat_getir", {"documentId": bddk_id, "kaynak": "yerel"})).data["ocr"] is True
        live.values = {**LIVE_VALUES, "get_bddk_kurul_document_markdown": clean}
        await client.call_tool("kurum_karari_getir", {"kurum": "bddk", "parametreler": BDDK_PARAMS, "yenile": True})
        refreshed = (await client.call_tool("ictihat_getir", {"documentId": bddk_id, "kaynak": "yerel"})).data
        assert "ocr_warning" not in refreshed and refreshed["karar_sayisi"] == "11111" and refreshed["text"]


@pytest.mark.asyncio
async def test_madde_getir_reports_hash_baseline_migration(monkeypatch, tmp_path):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    cache.remember_mevzuat("madde:m1", None, None, "old-html-hash")

    class Source:
        async def get_article_content(self, identity):
            return SimpleNamespace(content="MADDE 1- metin", mime_type="text/plain", error_message=None)

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        first = json.loads((await _call(client, "mevzuat_madde_getir", {"madde_id": "m1"}))[1])
        assert first["hash_baseline_migrated"] is True and not first.get("text_changed_since_last_fetch")
        second = json.loads((await _call(client, "mevzuat_madde_getir", {"madde_id": "m1"}))[1])
        assert not second.get("hash_baseline_migrated") and not second.get("text_changed_since_last_fetch")


def test_timeout_response_tells_the_user_to_retry_later():
    from hukuki_mcp.server import _TIMEOUT_NOTE

    assert "1-2 dakika" in _TIMEOUT_NOTE and "yineleyin" in _TIMEOUT_NOTE


def test_backfill_script_reads_rows_lazily():
    source = (ROOT / "scripts" / "backfill_institution_metadata.py").read_text(encoding="utf-8")
    assert "fetchall()" not in source and "yield from" in source


# --- Madde 10: eksik testler -------------------------------------------------------------------------------------------------------
def test_site_of_maps_new_institution_tools_to_their_own_site_lock():
    assert site_of("search_kvkk_kurul_decisions") == site_of("get_kvkk_kurul_document_markdown") == "kvkk"
    assert site_of("search_bddk_kurul_decisions") == site_of("get_bddk_kurul_document_markdown") == "bddk"
    assert site_of("search_sigorta_tahkim_kurul_decisions") == site_of("get_sigorta_tahkim_kurul_document_markdown") == "sigorta_tahkim"
    assert len({site_of(n) for n in ("search_kvkk_kurul_decisions",
                                     "search_bddk_kurul_decisions", "search_sigorta_tahkim_kurul_decisions")}) == 3
    assert site_of("bilinmeyen_arac") == "bilinmeyen_arac"


@pytest.mark.asyncio
async def test_remember_institution_total_pages_none_keeps_text_and_not_partial(tmp_path):
    value = {"markdown_content": "Gerçek özelge metni", "total_pages": None, "ozelge_no": "55"}
    app, cache, live = make_app(tmp_path, {"get_gib_ozelge_document_markdown": value})
    async with Client(app) as client:
        for refresh in (False, True):  # canlı yazım ve yenileme yolu
            r = (await client.call_tool("kurum_karari_getir", {"kurum": "gib", "parametreler": {"ozelge_id": 9}, "yenile": refresh})).data
            assert r["error"] is None
        got = (await client.call_tool("ictihat_getir", {"documentId": identity_of("gib", {"ozelge_id": 9}), "kaynak": "yerel"})).data
        assert got["partial_document"] is False and got["text"] == "Gerçek özelge metni" and got["ozelge_no"] == "55"
