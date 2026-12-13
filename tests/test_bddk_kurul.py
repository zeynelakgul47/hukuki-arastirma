"""BDDK Kurul Kararları istemcisi: kayıtlı gerçek liste satırları ve üretilmiş PDF'lerle, ağ çağrısı olmadan."""

import hashlib
import ssl
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastmcp import Client, FastMCP

import hukuki_mcp.server  # noqa: F401 - vendor yolunu ekler ve gerçek PDF hattını bağlar
from hukuki_mcp import bddk_kurul as bk
from hukuki_mcp.bddk_kurul import BddkError, BddkKurulClient, register_bddk
from hukuki_mcp.cache import IctihatCache

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "mevzuat-mcp"))
import bedesten_client  # noqa: E402
from test_pdf_legislation import blank_pdf, text_pdf  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "bddk"
CERT_SHA = "B676FFA3179E8812093A1B5EAFEE876AE7A6AAF231078DAD1BFB21CD2893764A"
RG_IDS = ["1347", "1345", "1338", "d1177", "74"]
YM_IDS = ["1349", "1348", "1346", "1344", "1343"]


@pytest.fixture(autouse=True)
def no_pdf_cache(monkeypatch):
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", None)


def page(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def rows_page(*rows: str) -> str:
    body = "".join(f'<tr><td><a class="mevzuatBaslik" href="{h}">{t}</a></td></tr>' for h, t in rows)
    return f'<html><body><div class="accordionBody"><table>{body}</table></div></body></html>'


DETAY_PAGE = (
    '<html><body><div class="listContainer"><ul class="ekList row"><li><a href="/Mevzuat/EkGetir/1177?ekId=107">'
    "(04.05.2023 - 10594) SLM</a></li></ul></div></body></html>"
)


class Site:
    """www.bddk.org.tr'yi taklit eder: iki liste, PDF belgeleri, Detay sayfası."""

    def __init__(self):
        self.requests: list[str] = []
        self.lists = {"/Mevzuat/Liste/55": page("liste55_kucuk.html"), "/Mevzuat/Liste/56": page("liste56_kucuk.html")}
        self.pdfs: dict[str, bytes] = {}
        self.html: dict[str, str] = {"/Mevzuat/Detay/1177": DETAY_PAGE}
        self.status = 200
        self.body_override: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        path = request.url.path
        if request.url.host != "www.bddk.org.tr":
            return httpx.Response(200, content=b"%PDF-1.4 evil", headers={"content-type": "application/pdf"})
        if self.status != 200:
            return httpx.Response(self.status, text=self.body_override or "")
        if self.body_override is not None:
            return httpx.Response(200, text=self.body_override)
        full = path + (("?" + request.url.query.decode()) if request.url.query else "")
        if path in self.lists:
            return httpx.Response(200, text=self.lists[path])
        if full in self.pdfs or path in self.pdfs:
            return httpx.Response(
                200, content=self.pdfs.get(full) or self.pdfs[path], headers={"content-type": "application/pdf"}
            )
        if path in self.html:
            return httpx.Response(200, text=self.html[path], headers={"content-type": "text/html"})
        if path.startswith("/redirect"):
            return httpx.Response(302, headers={"location": "https://evil.example/x.pdf"})
        return httpx.Response(200, text="<html>Belge yok</html>", headers={"content-type": "text/html"})

    def client(self, **kwargs) -> BddkKurulClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler), follow_redirects=True)
        kwargs.setdefault("min_interval", 0)
        return BddkKurulClient(client=http, **kwargs)


# --- TLS: ara sertifika, doğrulama açık, yalnız bu istemci ----------------------------------------------
def test_intermediate_certificate_is_pinned_and_context_keeps_verification():
    assert bk.CERT_FILE.is_file() and bk.CERT_SHA256 == CERT_SHA
    assert bk.cert_fingerprint() == CERT_SHA  # DER'in SHA-256'sı dosyadakiyle birebir
    context = bk.bddk_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    names = " ".join(str(c["subject"]) for c in context.get_ca_certs())
    assert "GlobalSign RSA OV SSL CA 2018" in names
    assert len(context.get_ca_certs()) > 50  # certifi kökleri de duruyor (aynı güven kümesi)
    source = Path(bk.__file__).read_text(encoding="utf-8")
    for forbidden in ("verify=False", "CERT_NONE", "check_hostname = False", "OP_LEGACY"):
        assert forbidden not in source


def test_tampered_or_missing_certificate_is_rejected(tmp_path):
    pem = bk.CERT_FILE.read_text(encoding="ascii")
    fake = tmp_path / "fake.pem"
    body = pem.splitlines()
    body[3] = body[3][:-1] + ("A" if not body[3].endswith("A") else "B")  # tek karakter değişikliği
    fake.write_text("\n".join(body) + "\n", encoding="ascii")
    with pytest.raises(BddkError) as exc:
        bk.bddk_ssl_context(fake)
    assert exc.value.code in ("bddk_cert_invalid", "bddk_cert_missing")
    with pytest.raises(BddkError) as exc:
        bk.bddk_ssl_context(tmp_path / "yok.pem")
    assert exc.value.code == "bddk_cert_missing"


def test_default_client_uses_honest_identity():
    client = BddkKurulClient()
    assert client._client.headers["user-agent"].startswith("MVE-hukuki-arastirma") and "Mozilla" not in client._client.headers["user-agent"]


@pytest.mark.asyncio
async def test_tls_chain_failure_is_explicit():
    def boom(request):
        raise httpx.ConnectError("verify failed") from ssl.SSLCertVerificationError(
            1, "unable to get local issuer certificate"
        )

    client = BddkKurulClient(client=httpx.AsyncClient(transport=httpx.MockTransport(boom)), min_interval=0)
    with pytest.raises(BddkError) as exc:
        await client.search("kredi")
    assert exc.value.code == "bddk_tls_chain_error" and "ara sertifika" in exc.value.message
    app = FastMCP("t")
    register_bddk(app, client_factory=lambda: client)
    async with Client(app) as mcp:
        data = (await mcp.call_tool("search_bddk_kurul_decisions", {"keywords": "x"})).data
    assert data["error"] == "bddk_tls_chain_error"


# --- ayrıştırma ----------------------------------------------------------------------------------------
def test_parse_real_rows_extracts_kunye_and_both_link_kinds():
    rg = bk.parse_listing(page("liste55_kucuk.html"), "resmi_gazete")
    assert [i["id"] for i in rg] == RG_IDS
    first = rg[0]
    assert first["karar_tarihi"] == "2026-09-18" and first["karar_sayisi"] == "11572"
    assert first["baslik"].startswith("Bank Mellat") and not first["baslik"].startswith("(")
    assert first["url"] == "https://www.bddk.org.tr/Mevzuat/DokumanGetir/1347" and first["kategori"] == "resmi_gazete"
    detay = rg[3]
    assert detay["id"] == "d1177" and detay["url"] == "https://www.bddk.org.tr/Mevzuat/Detay/1177"
    assert detay["karar_tarihi"] == "2023-05-04" and detay["karar_sayisi"] == "10594"
    ym = bk.parse_listing(page("liste56_kucuk.html"), "yayimlanmayan")
    assert [i["id"] for i in ym] == YM_IDS
    # Gerçek sitedeki biçim farkları: boşluksuz ve eksik boşluklu ayraç
    by_id = {i["id"]: i for i in ym}
    assert (by_id["1346"]["karar_tarihi"], by_id["1346"]["karar_sayisi"]) == ("2026-09-17", "11571")
    assert (by_id["1344"]["karar_tarihi"], by_id["1344"]["karar_sayisi"]) == ("2026-07-30", "11537")


def test_duplicate_links_are_collapsed_by_id():
    html = rows_page(
        ("/Mevzuat/DokumanGetir/5", "(01.02.2025 - 9) Birinci Kurul Kararı"),
        ("/Mevzuat/DokumanGetir/5", "(01.02.2025 - 9) Birinci Kurul Kararı"),
        ("/Mevzuat/DokumanGetir/6", "(02.02.2025 - 10) İkinci"),
    )
    assert [i["id"] for i in bk.parse_listing(html, "resmi_gazete")] == ["5", "6"]


def test_title_without_or_with_broken_kunye_keeps_title_verbatim():
    assert bk.title_kunye("Künyesiz bir karar başlığı") == ("Künyesiz bir karar başlığı", None, None)
    assert bk.title_kunye("(18.09.2026 - 11572) Başlık Kurul Kararı") == ("Başlık Kurul Kararı", "2026-09-18", "11572")
    # geçersiz tarih uydurulmaz: başlık künyesiyle birlikte aynen kalır
    assert bk.title_kunye("(31.02.2026 - 5) Başlık") == ("(31.02.2026 - 5) Başlık", None, "5")
    assert bk.title_kunye("(tarihsiz) Başlık") == ("(tarihsiz) Başlık", None, None)
    items = bk.parse_listing(rows_page(("/Mevzuat/DokumanGetir/7", "Künyesiz karar")), "yayimlanmayan")
    assert items[0]["baslik"] == "Künyesiz karar" and items[0]["karar_tarihi"] is None and items[0]["karar_sayisi"] is None


CAPTCHA = '<html><body><div class="g-recaptcha"></div><p>Robot olmadığınızı doğrulayın</p></body></html>'


def test_layout_changes_and_captcha_are_explicit():
    for html in (
        page("liste55_kucuk.html").replace("accordionBody", "govde"),
        '<html><body><div class="accordionBody"><table></table></div></body></html>',
    ):
        with pytest.raises(BddkError) as exc:
            bk.parse_listing(html, "resmi_gazete")
        assert exc.value.code == "bddk_layout_changed"
    with pytest.raises(BddkError) as exc:  # bilinmeyen bağlantı türü sessizce atlanmaz
        bk.parse_listing(rows_page(("/Mevzuat/Baska/1", "(01.01.2025 - 1) X")), "resmi_gazete")
    assert exc.value.code == "bddk_layout_changed"
    with pytest.raises(BddkError) as exc:
        bk.parse_listing(CAPTCHA, "resmi_gazete")
    assert exc.value.code == "human_verification_required" and "tarayıcıyla" in exc.value.message


# --- arama ----------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_search_lists_both_categories_newest_first_and_filters():
    site = Site()
    client = site.client()
    everything = await client.search("")
    assert everything["total_records"] == 10 and everything["total_pages"] == 1 and everything["has_more"] is False
    dates = [r["karar_tarihi"] for r in everything["results"]]
    assert dates == sorted(dates, reverse=True) and everything["results"][0]["id"] == "1349"
    assert "get_bddk_kurul_document_markdown" in everything["source_note"]
    assert everything["source_urls"] == list(bk.LIST_URLS.values())
    only = await client.search("", kategori="yayimlanmayan")
    assert [r["id"] for r in only["results"]] == ["1349", "1348", "1346", "1344", "1343"]
    assert only["source_url"].endswith("/Liste/56") and "source_urls" not in only
    y2002 = await client.search("", yil=2002)
    assert [r["id"] for r in y2002["results"]] == ["74"]
    window = await client.search("", baslangic_tarihi="2026-07-30", bitis_tarihi="17.09.2026")
    assert [r["id"] for r in window["results"]] == ["1346", "1345", "1344", "1343"]
    both = await client.search("", yil="2026", baslangic_tarihi="2026-10-01")
    assert [r["id"] for r in both["results"]] == ["1349", "1348"]
    none = await client.search("", yil=2010)
    assert none["results"] == [] and none["total_records"] == 0 and "bulunamadı" in none["note"]
    for kwargs in ({"kategori": "baska"}, {"yil": "1999"}, {"baslangic_tarihi": "yarin"}, {"page": 0},
                   {"baslangic_tarihi": "2026-02-01", "bitis_tarihi": "2026-01-01"}):
        with pytest.raises(ValueError):
            await client.search("x", **kwargs)
    await client.aclose()


@pytest.mark.asyncio
async def test_keyword_matching_is_turkish_aware_and_matches_number_and_phrase():
    client = Site().client()

    async def ids(query, **kw):
        return [r["id"] for r in (await client.search(query, **kw))["results"]]

    assert await ids("faaliyet izni") == ["1347", "1345"]  # her terim başlıkta (izni -> izninin)
    assert await ids("TÜRKİYE") == ["1347"] and await ids("türkiye") == ["1347"]  # İ/i
    assert await ids("BANKASI") == ["1338", "d1177"] and await ids("bankası") == ["1338", "d1177"]  # I/ı
    assert await ids("KREDI KARTI") == ["1349"]  # ASCII yazım yedeği (kredi/kartı)
    assert await ids("kredi") == ["1349", "1348", "1343"]
    assert await ids('"asgari ödeme"') == ["1349"] and await ids('"ödeme asgari"') == []
    assert await ids("11572") == ["1347"] and await ids("18.09.2026") == ["1347"]  # künye alanları da aranır
    assert await ids("kredi", yil=2026, kategori="yayimlanmayan") == ["1349", "1348", "1343"]
    assert await ids("zzzqqq") == []


@pytest.mark.asyncio
async def test_pagination_and_undated_note(monkeypatch):
    site = Site()
    site.lists["/Mevzuat/Liste/56"] = rows_page(
        ("/Mevzuat/DokumanGetir/900", "Künyesiz karar"), ("/Mevzuat/DokumanGetir/901", "(01.02.2025 - 9) Tarihli")
    )
    client = site.client()
    monkeypatch.setattr(bk, "PAGE_SIZE", 3)
    first = await client.search("")
    assert first["total_records"] == 7 and first["total_pages"] == 3 and first["has_more"] and len(first["results"]) == 3
    last = await client.search("", page=3)
    assert len(last["results"]) == 1 and last["has_more"] is False
    with pytest.raises(BddkError) as exc:
        await client.search("", page=4)
    assert exc.value.code == "page_not_found"
    dated = await client.search("", yil=2025)
    assert [r["id"] for r in dated["results"]] == ["901"] and "1 kaydın başlığında karar tarihi yok" in dated["note"]
    assert any(r["id"] == "900" for r in (await client.search("künyesiz"))["results"])


# --- önbellek -------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_second_search_makes_no_requests_and_cache_survives_new_client(tmp_path):
    cache = IctihatCache(tmp_path / "cache.sqlite")
    site = Site()
    client = site.client(cache=cache)
    first = await client.search("kredi")
    assert first["from_cache"] is False and len(site.requests) == 2  # iki liste sayfası
    second = await client.search("faaliyet")
    assert second["from_cache"] is True and len(site.requests) == 2
    again = await site.client(cache=cache).search("kredi")  # yeni istemci, aynı veritabanı
    assert again["from_cache"] is True and len(site.requests) == 2


@pytest.mark.asyncio
async def test_cache_expires_after_a_day():
    now = [1000.0]
    site = Site()
    client = site.client(clock=lambda: now[0])
    await client.search("")
    now[0] += bk.CACHE_TTL_S - 60
    await client.search("")
    assert len(site.requests) == 2
    now[0] += 120
    refreshed = await client.search("")
    assert refreshed["from_cache"] is False and len(site.requests) == 4


@pytest.mark.asyncio
async def test_http_errors_and_captcha_status():
    site = Site()
    site.status, site.body_override = 500, "hata"
    with pytest.raises(BddkError) as exc:
        await site.client().search("x")
    assert exc.value.code == "bddk_http_error" and "500" in exc.value.message
    site.status, site.body_override = 200, CAPTCHA
    with pytest.raises(BddkError) as exc:
        await site.client().search("x")
    assert exc.value.code == "human_verification_required"
    site.body_override = "<html><body>Bakımdayız</body></html>"
    with pytest.raises(BddkError) as exc:
        await site.client().search("x")
    assert exc.value.code == "bddk_layout_changed"


# --- belge getirme --------------------------------------------------------------------------------------
LONG_TEXT = "Karar Sayisi: 11572 Bank Mellat Merkezi Tahran Istanbul Merkez Subesinin faaliyet izninin kaldirilmasi"


@pytest.mark.asyncio
async def test_get_document_text_layer_pdf_returns_kunye_hash_and_full_text(monkeypatch):
    site = Site()
    site.pdfs["/Mevzuat/DokumanGetir/1347"] = text_pdf(LONG_TEXT)
    client = site.client()
    doc = await client.get_document(doc_id="1347")
    assert doc["id"] == "1347" and doc["karar_sayisi"] == "11572" and doc["karar_tarihi"] == "2026-09-18"
    assert doc["kategori"] == "resmi_gazete" and doc["baslik"].startswith("Bank Mellat")
    assert doc["markdown_content"].startswith("# Bank Mellat") and LONG_TEXT in doc["markdown_content"]
    assert doc["page_number"] == 1 and doc["total_pages"] == 1 and not doc["is_paginated"]
    assert doc["total_characters"] == len(doc["markdown_content"])
    assert doc["sha256"] == hashlib.sha256(doc["markdown_content"].encode("utf-8")).hexdigest()
    assert doc["pdf_sha256"] == hashlib.sha256(site.pdfs["/Mevzuat/DokumanGetir/1347"]).hexdigest()
    assert doc["source_url"] == "https://www.bddk.org.tr/Mevzuat/DokumanGetir/1347"
    assert doc["pdf"] == {"pages": 1, "pages_read": 1, "ocr_pages": 0} and "ocr" not in doc
    # url ile de aynı belge
    same = await client.get_document(url="https://www.bddk.org.tr/Mevzuat/DokumanGetir/1347")
    assert same["sha256"] == doc["sha256"]


@pytest.mark.asyncio
async def test_get_document_pages_join_to_full_text_without_redownloading(monkeypatch):
    site = Site()
    site.pdfs["/Mevzuat/DokumanGetir/1347"] = text_pdf(LONG_TEXT)
    client = site.client()
    full = await client.get_document(doc_id="1347")
    monkeypatch.setattr(bk, "PAGE_CHARS", 60)
    before = len(site.requests)
    first = await client.get_document(doc_id="1347")
    assert first["is_paginated"] and first["total_pages"] >= 3
    parts = [first["markdown_content"]]
    for number in range(2, first["total_pages"] + 1):
        part = await client.get_document(doc_id="1347", page_number=number)
        assert part["sha256"] == first["sha256"] and part["total_pages"] == first["total_pages"]
        parts.append(part["markdown_content"])
    assert "".join(parts) == full["markdown_content"]  # metin kısaltılmadı
    assert len(site.requests) == before  # sayfa 2, 3... PDF'i yeniden indirmedi
    with pytest.raises(BddkError) as exc:
        await client.get_document(doc_id="1347", page_number=99)
    assert exc.value.code == "page_not_found"
    with pytest.raises(ValueError):
        await client.get_document(doc_id="1347", page_number=0)


@pytest.mark.asyncio
async def test_scanned_pdf_uses_existing_ocr_path_and_is_labelled(monkeypatch):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda png, tesseract: "MADDE 1- OCR ile okunan metin")
    site = Site()
    site.pdfs["/Mevzuat/DokumanGetir/1345"] = blank_pdf(1)
    doc = await site.client().get_document(doc_id="1345")
    assert doc["ocr"] is True and "OCR ile okundu" in doc["ocr_warning"]
    assert doc["pdf"]["ocr_pages"] == 1 and "OCR ile okunan metin" in doc["markdown_content"]


@pytest.mark.asyncio
async def test_unreadable_pdf_without_ocr_is_an_error_not_empty_text(monkeypatch):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: None)
    site = Site()
    site.pdfs["/Mevzuat/DokumanGetir/1345"] = blank_pdf(1)
    with pytest.raises(BddkError) as exc:
        await site.client().get_document(doc_id="1345")
    assert exc.value.code == "pdf_text_unavailable"
    site.pdfs["/Mevzuat/DokumanGetir/1338"] = b"%PDF-1.4\nbozuk"
    with pytest.raises(BddkError) as exc:
        await site.client().get_document(doc_id="1338")
    assert exc.value.code in ("pdf_unreadable", "pdf_text_unavailable")


@pytest.mark.asyncio
async def test_non_pdf_response_is_rejected_as_wrong_document():
    site = Site()  # 1347 için PDF tanımlı değil: site HTML döndürüyor
    with pytest.raises(BddkError) as exc:
        await site.client().get_document(doc_id="1347")
    assert exc.value.code == "not_a_pdf"

    def liar(request):
        if request.url.path.startswith("/Mevzuat/Liste"):
            return httpx.Response(200, text=site.lists[request.url.path])
        return httpx.Response(200, content=b"<html>hata</html>", headers={"content-type": "application/pdf"})

    client = BddkKurulClient(client=httpx.AsyncClient(transport=httpx.MockTransport(liar)), min_interval=0)
    with pytest.raises(BddkError) as exc:  # içerik türü pdf diyor ama %PDF ile başlamıyor
        await client.get_document(doc_id="1347")
    assert exc.value.code == "not_a_pdf"


@pytest.mark.asyncio
async def test_id_outside_kurul_listesi_is_refused_after_one_refresh():
    site = Site()
    site.pdfs["/Mevzuat/DokumanGetir/1000"] = text_pdf("Baska bir mevzuat belgesi metni burada yer almaktadir")
    client = site.client()
    await client.search("")  # listeler önbellekte
    n = len(site.requests)
    with pytest.raises(BddkError) as exc:
        await client.get_document(doc_id="1000")
    assert exc.value.code == "not_a_kurul_karari"
    assert len(site.requests) == n + 2 and not any("DokumanGetir/1000" in r for r in site.requests)  # PDF indirilmedi


@pytest.mark.asyncio
async def test_repeated_unknown_id_does_not_hammer_the_site():
    now = [10_000.0]
    site = Site()
    client = site.client(clock=lambda: now[0])
    await client.search("")
    for _ in range(2):
        with pytest.raises(BddkError):
            await client.get_document(doc_id="1000")
    first_round = len(site.requests)
    for _ in range(3):  # 10 dakika dolmadan yeniden indirme yok
        with pytest.raises(BddkError):
            await client.get_document(doc_id="1000")
    assert len(site.requests) == first_round
    now[0] += bk.REFRESH_MIN_S + 1  # süre dolunca bir kez daha yenilenir
    with pytest.raises(BddkError):
        await client.get_document(doc_id="1000")
    assert len(site.requests) == first_round + 2


@pytest.mark.asyncio
async def test_redirect_to_other_host_or_http_is_blocked_before_the_request_is_sent():
    site = Site()
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(site.handler), follow_redirects=True, event_hooks={"request": [bk.guard_request]}
    )
    client = BddkKurulClient(client=http, min_interval=0)
    with pytest.raises(BddkError) as exc:
        await client._request("https://www.bddk.org.tr/redirect")
    assert exc.value.code == "bddk_http_error"
    assert not any("evil.example" in r for r in site.requests)  # istek hiç gitmedi
    with pytest.raises(BddkError):
        await client._request("http://www.bddk.org.tr/Mevzuat/Liste/55")  # şifresiz adres
    await client.aclose()


@pytest.mark.asyncio
async def test_newly_published_decision_is_found_after_list_refresh():
    site = Site()
    client = site.client()
    await client.search("")
    site.lists["/Mevzuat/Liste/56"] = rows_page(
        ("/Mevzuat/DokumanGetir/1400", "(05.10.2026 - 11600) Yeni Karar Kurul Kararı")
    )
    site.pdfs["/Mevzuat/DokumanGetir/1400"] = text_pdf("Yeni karar metni burada yer almaktadir ve okunur")
    doc = await client.get_document(doc_id="1400")
    assert doc["karar_sayisi"] == "11600" and "Yeni karar metni" in doc["markdown_content"]


@pytest.mark.asyncio
async def test_detay_page_entries_are_read_through_their_attachment():
    site = Site()
    site.pdfs["/Mevzuat/EkGetir/1177?ekId=107"] = text_pdf("SLM Yatirim Bankasi kurulmasina izin verilmesi karar metni")
    client = site.client()
    doc = await client.get_document(doc_id="d1177")
    assert doc["karar_sayisi"] == "10594" and "SLM Yatirim" in doc["markdown_content"]
    assert doc["source_url"] == "https://www.bddk.org.tr/Mevzuat/EkGetir/1177?ekId=107"
    via_url = await client.get_document(url="https://www.bddk.org.tr/Mevzuat/Detay/1177")
    assert via_url["sha256"] == doc["sha256"]
    site.html["/Mevzuat/Detay/1177"] = DETAY_PAGE.replace(
        "</ul>", '<li><a href="/Mevzuat/EkGetir/1177?ekId=108">ek 2</a></li><li><a href="https://evil.example/x.pdf">x</a></li></ul>'
    )
    site.pdfs["/Mevzuat/EkGetir/1177?ekId=108"] = text_pdf("Ikinci ek: asil kurul karari metni burada yer almaktadir")
    two = await site.client().get_document(doc_id="d1177")
    assert "2 ek var" in two["note"] and two["incomplete"] is True and two["ek"] == 1
    assert two["ekler"] == [
        "https://www.bddk.org.tr/Mevzuat/EkGetir/1177?ekId=107", "https://www.bddk.org.tr/Mevzuat/EkGetir/1177?ekId=108"
    ]
    second = await site.client().get_document(doc_id="d1177", ek=2)  # kurul kararı ikinci ekteyse seçilebilir
    assert "asil kurul karari" in second["markdown_content"] and second["ek"] == 2
    assert second["source_url"].endswith("ekId=108")
    with pytest.raises(BddkError) as exc:
        await site.client().get_document(doc_id="d1177", ek=3)
    assert exc.value.code == "page_not_found"
    with pytest.raises(ValueError):  # ek yalnız Detay sayfalı kayıtlarda anlamlı
        await site.client().get_document(doc_id="1347", ek=2)
    site.html["/Mevzuat/Detay/1177"] = "<html><body>ek yok</body></html>"
    with pytest.raises(BddkError) as exc:
        await site.client().get_document(doc_id="d1177")
    assert exc.value.code == "bddk_layout_changed"


@pytest.mark.asyncio
async def test_only_bddk_document_addresses_are_accepted():
    client = Site().client()
    for bad in (
        "https://example.com/Mevzuat/DokumanGetir/1347",
        "http://www.bddk.org.tr/Mevzuat/DokumanGetir/1347",
        "https://www.bddk.org.tr.evil.com/Mevzuat/DokumanGetir/1347",
        "https://www.bddk.org.tr/Mevzuat/DokumanGetir/abc",
        "https://www.bddk.org.tr/Mevzuat/DokumanGetir/1347/../../x",
        "https://www.bddk.org.tr/Mevzuat/Liste/55",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            await client.get_document(url=bad)
    for bad_id in ("abc", "13 47", "1347/x", "../1347", "d", "-5"):
        with pytest.raises(ValueError):
            await client.get_document(doc_id=bad_id)
    with pytest.raises(ValueError):
        await client.get_document()


@pytest.mark.asyncio
async def test_redirect_to_another_host_is_not_used():
    site = Site()
    site.lists["/Mevzuat/Liste/55"] = rows_page(("/Mevzuat/DokumanGetir/1347", "(18.09.2026 - 11572) Başlık"))
    site.lists["/Mevzuat/Liste/56"] = rows_page(("/Mevzuat/DokumanGetir/1349", "(01.10.2026 - 11581) Başlık"))
    site.pdfs.clear()
    original = site.handler

    def redirecting(request):
        if request.url.path == "/Mevzuat/DokumanGetir/1347":
            return httpx.Response(302, headers={"location": "https://evil.example/x.pdf"})
        return original(request)

    client = BddkKurulClient(
        client=httpx.AsyncClient(transport=httpx.MockTransport(redirecting), follow_redirects=True), min_interval=0
    )
    with pytest.raises(BddkError) as exc:
        await client.get_document(doc_id="1347")
    assert exc.value.code == "bddk_http_error" and "yönlendirildi" in exc.value.message


# --- istemci davranışı ----------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_request_pacing_and_honest_identity():
    seen = []

    def handler(request):
        seen.append(request.headers.get("user-agent"))
        return httpx.Response(200, text=page("liste55_kucuk.html"))

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={"User-Agent": bk.USER_AGENT})
    client = BddkKurulClient(client=http, min_interval=0.3)
    start = time.monotonic()
    await client._request(bk.LIST_URLS["resmi_gazete"])
    await client._request(bk.LIST_URLS["resmi_gazete"])
    assert time.monotonic() - start >= 0.2  # Windows saat çözünürlüğüne pay
    assert seen[0].startswith("MVE-hukuki-arastirma") and "Mozilla" not in seen[0]
    assert bk.MIN_INTERVAL_S >= 1.0
    await client.aclose()


# --- araçlar ve sunucu ----------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_registered_tools_return_errors_as_data():
    site = Site()
    site.pdfs["/Mevzuat/DokumanGetir/1347"] = text_pdf(LONG_TEXT)
    app = FastMCP("t")
    register_bddk(app, client_factory=lambda: site.client())
    async with Client(app) as client:
        ok = (await client.call_tool("search_bddk_kurul_decisions", {"keywords": "faaliyet izni"})).data
        assert ok["total_records"] == 2 and ok["results"][0]["karar_sayisi"] == "11572"
        yearly = (await client.call_tool("search_bddk_kurul_decisions", {"yil": 2026, "kategori": "yayimlanmayan"})).data
        assert yearly["total_records"] == 5
        with pytest.raises(Exception):  # "query" takma adı yok: tek yol keywords
            await client.call_tool("search_bddk_kurul_decisions", {"query": "kredi"})
        assert (await client.call_tool("search_bddk_kurul_decisions", {"yil": "1900"})).data["error"] == "invalid_argument"
        assert (await client.call_tool("search_bddk_kurul_decisions", {"kategori": "x"})).data["error"] == "invalid_argument"
        doc = (await client.call_tool("get_bddk_kurul_document_markdown", {"id": "1347"})).data
        assert doc["karar_sayisi"] == "11572" and LONG_TEXT in doc["markdown_content"]
        by_int = (await client.call_tool("get_bddk_kurul_document_markdown", {"id": 1347})).data
        assert by_int["sha256"] == doc["sha256"]
        assert (await client.call_tool("get_bddk_kurul_document_markdown", {})).data["error"] == "invalid_argument"
        wrong = (await client.call_tool("get_bddk_kurul_document_markdown", {"id": "1000"})).data
        assert wrong["error"] == "not_a_kurul_karari"
        assert (await client.call_tool("get_bddk_kurul_document_markdown", {"id": "1345"})).data["error"] == "not_a_pdf"

    def down(request):
        raise httpx.ConnectError("down")

    dead = BddkKurulClient(client=httpx.AsyncClient(transport=httpx.MockTransport(down)), min_interval=0)
    app2 = FastMCP("t2")
    register_bddk(app2, client_factory=lambda: dead)
    async with Client(app2) as client:
        assert (await client.call_tool("search_bddk_kurul_decisions", {})).data["error"] == "bddk_unreachable"
    broken = Site()
    broken.body_override = "<html><body>Bakımdayız</body></html>"
    app3 = FastMCP("t3")
    register_bddk(app3, client_factory=lambda: broken.client())
    async with Client(app3) as client:
        assert (await client.call_tool("search_bddk_kurul_decisions", {})).data["error"] == "bddk_layout_changed"


@pytest.mark.asyncio
async def test_real_server_routes_bddk_to_hidden_tools_and_keeps_tool_count(monkeypatch):
    monkeypatch.delenv("MVE_DISABLED_SOURCES", raising=False)  # yerel .env'e bağlı kalmasın
    from hukuki_mcp.compact import HIDDEN_TOOLS
    from hukuki_mcp.server import app
    from hukuki_mcp.source_policy import disabled_sources
    from hukuki_mcp.tools_v2 import INSTITUTIONS

    assert "bddk" not in disabled_sources() and not disabled_sources()
    search, key, get = INSTITUTIONS["bddk"]
    assert (search, key, get) == ("search_bddk_kurul_decisions", "keywords", "get_bddk_kurul_document_markdown")
    tools = await app.get_tools()
    assert search in tools and get in tools and search in HIDDEN_TOOLS and get in HIDDEN_TOOLS
    assert "search_bddk_decisions" not in tools and "get_bddk_document_markdown" not in tools
    assert set(tools[search].parameters["properties"]) == {
        "keywords", "yil", "baslangic_tarihi", "bitis_tarihi", "kategori", "page"
    }
    assert set(tools[get].parameters["properties"]) == {"id", "url", "page_number", "ek"}
    async with Client(app) as client:
        names = {t.name for t in await client.list_tools()}
    assert search not in names and get not in names and len(names) == 19
