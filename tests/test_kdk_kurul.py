"""KDK (Kamu Denetçiliği Kurumu) istemcisi: sitenin gerçek bir arama yanıtı (fixture) ve üretilmiş PDF'lerle, ağsız."""

import json
import ssl
import sys
from pathlib import Path

import httpx
import pytest
from fastmcp import Client, FastMCP

import hukuki_mcp.server  # noqa: F401 - vendor yolunu ekler
from hukuki_mcp import kdk_kurul as kk
from hukuki_mcp.kdk_kurul import KdkError, KdkKurulClient, register_kdk

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "mevzuat-mcp"))
import bedesten_client  # noqa: E402
from test_pdf_legislation import text_pdf  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "kdk"
LONG_TEXT = "KDK karar metni deneme: basvurunun konusu, idarenin cevabi, degerlendirme ve sonuc bolumleri bu metinde yer almaktadir"
CERT_SHA = "8C54C334B66BA4E426772AF4A3F9136C19A1AEC729FDB28C535C07A5A4EF22E0"


@pytest.fixture(autouse=True)
def no_pdf_cache(monkeypatch):
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", None)


def fixture_payload() -> dict:
    return json.loads((FIX / "search_emlak.json").read_text(encoding="utf-8"))


class Site:
    """kararlar.ombudsman.gov.tr'yi taklit eder: arama ucu + PDF indirme ucu."""

    def __init__(self, payload=None):
        self.payload = payload if payload is not None else fixture_payload()
        self.forms: list[dict] = []
        self.downloads: list[dict] = []
        self.requests: list[str] = []
        self.pdf = text_pdf(LONG_TEXT)
        self.download_type = "application/pdf"
        self.status = 200
        self.html_body = ""

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        if request.url.host != "kararlar.ombudsman.gov.tr":
            return httpx.Response(200, content=b"%PDF-1.4 evil", headers={"content-type": "application/pdf"})
        if self.status != 200:
            return httpx.Response(self.status, text=self.html_body, headers={"content-type": "text/html"})
        if request.url.path == "/Arama/IndexPaging":
            self.forms.append(dict(httpx.QueryParams(request.content.decode())))
            payload = self.payload
            if callable(payload):
                payload = payload(self.forms[-1])
            if isinstance(payload, str):
                return httpx.Response(200, text=payload, headers={"content-type": "text/html"})
            return httpx.Response(200, json=payload)
        if request.url.path == "/Arama/Download":
            self.downloads.append(dict(request.url.params))
            return httpx.Response(200, content=self.pdf, headers={"content-type": self.download_type})
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "https://evil.example/x.pdf"})
        return httpx.Response(404, text="yok")

    def client(self, **kwargs) -> KdkKurulClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler), follow_redirects=True)
        kwargs.setdefault("min_interval", 0)
        return KdkKurulClient(client=http, **kwargs)


# --- TLS: ara sertifika, doğrulama açık -------------------------------------------------------------------
def test_intermediate_certificate_is_pinned_and_context_keeps_verification():
    assert kk.CERT_FILE.is_file() and kk.CERT_SHA256 == CERT_SHA
    assert kk.cert_fingerprint(kk.CERT_FILE) == CERT_SHA
    context = kk.kdk_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    names = " ".join(str(c["subject"]) for c in context.get_ca_certs())
    assert "Sectigo Public Server Authentication CA DV R36" in names
    source = Path(kk.__file__).read_text(encoding="utf-8")
    for forbidden in ("verify=False", "CERT_NONE", "check_hostname = False", "OP_LEGACY"):
        assert forbidden not in source


def test_tampered_or_missing_certificate_is_rejected(tmp_path):
    body = kk.CERT_FILE.read_text(encoding="ascii").splitlines()
    body[3] = body[3][:-1] + ("A" if not body[3].endswith("A") else "B")
    fake = tmp_path / "fake.pem"
    fake.write_text("\n".join(body) + "\n", encoding="ascii")
    with pytest.raises(KdkError) as exc:
        kk.kdk_ssl_context(fake)
    assert exc.value.code in ("kdk_cert_invalid", "kdk_cert_missing")
    with pytest.raises(KdkError) as exc:
        kk.kdk_ssl_context(tmp_path / "yok.pem")
    assert exc.value.code == "kdk_cert_missing"


def test_default_client_uses_honest_identity():
    client = KdkKurulClient()
    agent = client._client.headers["user-agent"]
    assert agent.startswith("MVE-hukuki-arastirma") and "Mozilla" not in agent


# --- ayrıştırma -------------------------------------------------------------------------------------------
def test_parse_search_and_row_mapping_from_real_response():
    rows, total = kk.parse_search(fixture_payload())
    assert total == 60 and len(rows) == 2
    row = kk._row(rows[0])
    assert row["basvuru_no"] == "2026/10433" and row["karar_no"] == "2026/18302"
    assert row["karar_tarihi"] == "2026-09-14" and row["karar_turu"] == "Ret Kararı"
    assert row["sikayet_edilen_idare"] == "ÇANKAYA BELEDİYE BAŞKANLIĞI"
    assert "emlak vergisi" in row["konu"].lower()
    # İç alanlar (indirme adresi, tarih damgası, özet sütunu) dış çıktıya taşınmaz.
    assert not ({"karaR_YAYIN_URL", "kbB_OZET", "evraK_ID", "yayin_url"} & set(row))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"data": "x", "recordsFiltered": 1},
        {"data": []},
        {"data": [], "recordsFiltered": True},
        {"data": [{"sikayeT_NO": "2026/1"}], "recordsFiltered": 1},  # yayın adresi yok
    ],
)
def test_parse_search_rejects_unexpected_layout(bad):
    with pytest.raises(KdkError) as exc:
        kk.parse_search(bad)
    assert exc.value.code == "kdk_layout_changed"


def test_parse_basvuru_no():
    assert kk.parse_basvuru_no("2025/23936") == ("2025", "23936")
    assert kk.parse_basvuru_no(" 2025 / 007 ") == ("2025", "7")
    for bad in ("", "abc", "2025", "25/1", "2025/1/2"):
        with pytest.raises(ValueError):
            kk.parse_basvuru_no(bad)


# --- arama ------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_search_sends_site_filters_and_returns_clean_results():
    site = Site()
    client = site.client()
    out = await client.search(
        "emlak vergisi", idare="belediye", konu="mahalli idarelerce yürütülen hizmetler",
        karar_turu="ret kararı", baslangic_tarihi="2026-01-01", bitis_tarihi="2026-09-30", page=2,
    )
    form = site.forms[0]
    assert form["ortakalankelimeleri"] == "emlak vergisi" and form["konuidarekelimeleri"] == "belediye"
    assert form["sikayetkonu"] == "Mahalli idarelerce yürütülen hizmetler"
    assert form["kararTuru"] == "Ret Kararı"
    assert form["karbas"] == "01/01/2026" and form["karbit"] == "30/09/2026"  # sitenin gün/ay/yıl biçimi
    assert form["start"] == str(kk.PAGE_SIZE) and form["length"] == str(kk.PAGE_SIZE)
    assert out["kurum"] == "kdk" and out["total_records"] == 60 and out["total_pages"] == 6 and out["has_more"]
    assert len(out["results"]) == 2 and "TAM METNİNDE değil" in out["source_note"]
    await client.aclose()


@pytest.mark.asyncio
async def test_turkish_capital_i_in_filters_is_tolerated():
    site = Site()
    client = site.client()
    await client.search(konu="insan hakları", karar_turu="KISMI RET KARARI")
    assert site.forms[0]["sikayetkonu"] == "İnsan hakları" and site.forms[0]["kararTuru"] == "Kısmi Ret Kararı"
    await client.aclose()


@pytest.mark.asyncio
async def test_empty_filters_are_not_sent_and_year_filters_decision_date():
    site = Site()
    client = site.client()
    await client.search(yil=2025)
    form = site.forms[0]
    assert form["karbas"] == "01/01/2025" and form["karbit"] == "31/12/2025"
    assert not ({"ortakalankelimeleri", "konuidarekelimeleri", "sikayetkonu", "kararTuru", "basnoyil"} & set(form))
    await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"karar_turu": "Yok Kararı"},
        {"konu": "uydurma konu"},
        {"basvuru_no": "abc"},
        {"yil": 1999},
        {"baslangic_tarihi": "2026-05-01", "bitis_tarihi": "2026-01-01"},
        {"page": 0},
    ],
)
async def test_invalid_arguments_fail_before_any_request(kwargs):
    site = Site()
    client = site.client()
    with pytest.raises(ValueError):
        await client.search(**kwargs)
    assert site.requests == []
    await client.aclose()


@pytest.mark.asyncio
async def test_empty_result_gets_note_and_page_out_of_range_is_error():
    site = Site({"data": [], "recordsFiltered": 0, "recordsTotal": 100, "draw": "1"})
    client = site.client()
    out = await client.search("olmayan")
    assert out["results"] == [] and out["total_records"] == 0 and "bulunamadı" in out["note"]
    with pytest.raises(KdkError) as exc:
        await client.search("olmayan", page=3)
    assert exc.value.code == "page_not_found"
    await client.aclose()


@pytest.mark.asyncio
async def test_non_json_search_response_is_layout_error_and_captcha_is_never_bypassed():
    site = Site("<html>başka bir sayfa</html>")
    client = site.client()
    with pytest.raises(KdkError) as exc:
        await client.search("x")
    assert exc.value.code == "kdk_layout_changed"
    site.payload = "<html>Please complete the captcha</html>"
    with pytest.raises(KdkError) as exc:
        await client.search("x")
    assert exc.value.code == "human_verification_required"
    site.status, site.html_body = 403, "<html>Just a moment... turnstile</html>"
    with pytest.raises(KdkError) as exc:
        await client.search("x")
    assert exc.value.code == "human_verification_required"
    await client.aclose()


@pytest.mark.asyncio
async def test_http_error_and_foreign_redirect_are_reported():
    site = Site()
    site.status = 500
    client = site.client()
    with pytest.raises(KdkError) as exc:
        await client.search("x")
    assert exc.value.code == "kdk_http_error"
    # Başka alan adına yönlendirme: istek atılmadan engellenir.
    with pytest.raises(KdkError) as exc:
        await client._request("GET", "https://kararlar.ombudsman.gov.tr/redirect")
    assert exc.value.code == "kdk_http_error"
    assert not any(r.startswith("https://evil.example") for r in site.requests)  # istek hiç atılmadı
    await client.aclose()


# --- belge ------------------------------------------------------------------------------------------------
def one_record(payload, **changes):
    raw = dict(payload["data"][0])
    raw.update(changes)
    return {"data": [raw], "recordsFiltered": 1, "recordsTotal": 100, "draw": "1"}


@pytest.mark.asyncio
async def test_get_document_resolves_record_on_site_and_reads_real_pdf_pipeline():
    site = Site()
    site.payload = one_record(fixture_payload())
    client = site.client()
    out = await client.get_document("2026/10433")
    # Yayın adresi ve tarih kullanıcıdan değil, sitenin kendi kaydından geldi.
    assert site.downloads == [
        {"url": "20260421\\300163\\Yayin\\Karar-2026-10433.pdf", "tarih": fixture_payload()["data"][0]["karaR_TARIH"]}
    ]
    assert site.forms[0]["basnoyil"] == "2026" and site.forms[0]["basnosayi"] == "10433"
    assert "KDK karar metni deneme" in out["markdown_content"]
    assert out["kurum"] == "kdk" and out["basvuru_no"] == "2026/10433" and out["karar_turu"] == "Ret Kararı"
    assert out["page_number"] == 1 and out["total_pages"] == 1 and len(out["sha256"]) == 64
    assert len(out["pdf_sha256"]) == 64 and out["pdf"]["pages"] == 1 and "ocr" not in out
    assert "TAM METNİNDE değil" in out["source_note"]
    await client.aclose()


@pytest.mark.asyncio
async def test_long_text_is_paged_and_crlf_normalized():
    site = Site()
    site.payload = one_record(fixture_payload())
    long_text = ("Karar gerekçesi satırı.\r\n" * 2000)
    client = site.client(pdf_to_text=lambda data: (long_text, {"text_source": "text", "pdf_pages": 3, "pages_read": 3, "ocr_pages": 0}))
    first = await client.get_document("2026/10433")
    second = await client.get_document("2026/10433", page_number=2)
    assert first["is_paginated"] and first["total_pages"] >= 2 and "\r" not in first["markdown_content"]
    assert second["page_number"] == 2 and second["markdown_content"]
    assert len(site.downloads) == 1  # ikinci sayfa PDF'i yeniden indirmez
    with pytest.raises(KdkError) as exc:
        await client.get_document("2026/10433", page_number=99)
    assert exc.value.code == "page_not_found"
    await client.aclose()


@pytest.mark.asyncio
async def test_get_document_errors_are_explicit():
    site = Site()
    client = site.client()
    site.payload = {"data": [], "recordsFiltered": 0}
    with pytest.raises(KdkError) as exc:
        await client.get_document("2025/1")
    assert exc.value.code == "not_found"
    # Sitenin ön ek eşleşmesi gibi başka başvuru numarası dönerse o kayıt kullanılmaz.
    site.payload = one_record(fixture_payload())
    with pytest.raises(KdkError) as exc:
        await client.get_document("2026/1043")
    assert exc.value.code == "not_found" and site.downloads == []
    for bad in ("", "abc"):
        with pytest.raises(ValueError):
            await client.get_document(bad)
    with pytest.raises(ValueError):
        await client.get_document("2026/10433", page_number=0)
    await client.aclose()


@pytest.mark.asyncio
async def test_multiple_decisions_for_one_application_require_karar_no():
    base = fixture_payload()["data"][0]
    second = {**base, "karaR_NO": "2026/99999"}
    site = Site({"data": [base, second], "recordsFiltered": 2, "recordsTotal": 100, "draw": "1"})
    client = site.client()
    with pytest.raises(KdkError) as exc:
        await client.get_document("2026/10433")
    assert exc.value.code == "birden_cok_karar" and "2026/18302" in exc.value.message and "2026/99999" in exc.value.message
    out = await client.get_document("2026/10433", karar_no="2026/99999")
    assert out["karar_no"] == "2026/99999"
    await client.aclose()


@pytest.mark.asyncio
async def test_download_must_be_pdf_and_record_url_shape_is_checked_before_download():
    site = Site()
    site.payload = one_record(fixture_payload())
    client = site.client()
    site.download_type = "text/html"
    with pytest.raises(KdkError) as exc:
        await client.get_document("2026/10433")
    assert exc.value.code == "not_a_pdf"
    site.download_type = "application/pdf"
    site.pdf = b"<html>pdf degil</html>"
    with pytest.raises(KdkError) as exc:
        await client.get_document("2026/10433")
    assert exc.value.code == "not_a_pdf"
    # Kayıttaki yayın adresi beklenen kalıpta değilse (örn. başka bir adres/yol gezintisi) indirme yapılmaz.
    site.downloads.clear()
    for evil in ("..\\..\\x.pdf", "https://evil.example/x.pdf", "20260421\\1\\Yayin\\Karar-2026-1.pdf&x=1"):
        site.payload = one_record(fixture_payload(), karaR_YAYIN_URL=evil)
        client._docs.clear()
        with pytest.raises(KdkError) as exc:
            await client.get_document("2026/10433")
        assert exc.value.code == "kdk_layout_changed"
    assert site.downloads == []
    await client.aclose()


@pytest.mark.asyncio
async def test_unreadable_or_empty_pdf_is_reported_not_hidden():
    site = Site()
    site.payload = one_record(fixture_payload())
    client = site.client(pdf_to_text=lambda data: ("   ", {}))
    with pytest.raises(KdkError) as exc:
        await client.get_document("2026/10433")
    assert exc.value.code == "empty_document"

    def boom(data):
        raise ValueError("metin katmanı yok")

    client._pdf_to_text = boom
    client._docs.clear()
    with pytest.raises(KdkError) as exc:
        await client.get_document("2026/10433")
    assert exc.value.code == "pdf_text_unavailable"
    await client.aclose()


@pytest.mark.asyncio
async def test_ocr_fields_are_carried_to_output():
    site = Site()
    site.payload = one_record(fixture_payload())
    info = {"text_source": "ocr", "pdf_pages": 2, "pages_read": 2, "ocr_pages": 2}
    client = site.client(pdf_to_text=lambda data: ("OCR metni", info))
    out = await client.get_document("2026/10433")
    assert out["ocr"] is True and out["ocr_warning"]
    await client.aclose()


# --- MCP araçları -----------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_registered_tools_return_errors_as_data():
    site = Site()
    app = FastMCP("test")
    register_kdk(app, client_factory=lambda: site.client())
    async with Client(app) as mcp:
        ok = await mcp.call_tool("search_kdk_kararlari", {"keywords": "emlak vergisi"})
        assert ok.data["kurum"] == "kdk" and len(ok.data["results"]) == 2
        bad = await mcp.call_tool("search_kdk_kararlari", {"karar_turu": "uydurma"})
        assert bad.data["error"] == "invalid_argument"
        miss = await mcp.call_tool("get_kdk_karari_markdown", {"basvuru_no": "xyz"})
        assert miss.data["error"] == "invalid_argument"
        site.status = 503
        down = await mcp.call_tool("search_kdk_kararlari", {"keywords": "x"})
        assert down.data["error"] == "kdk_http_error"


# --- kontrolcü bulguları (0.4.31) -------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_search_terms_are_sent_in_both_i_spellings():
    # Sitenin özet alanı büyük harfli adlarda ı'yı i'ye çeviriyor ("başkanliği"), cümle içi konuda ı kalıyor.
    site = Site()
    client = site.client()
    await client.search("başkanlığı", idare="Kırıkkale Belediyesi")
    form = site.forms[0]
    assert form["ortakalankelimeleri"] == "başkanlığı,başkanliği"
    assert form["konuidarekelimeleri"] == "Kırıkkale Belediyesi,Kirikkale Belediyesi"
    await client.aclose()


def test_variants_keep_user_commas_and_skip_duplicates():
    assert kk._variants("") == ""
    assert kk._variants("emlak vergisi") == "emlak vergisi"  # ı yok: tek biçim
    assert kk._variants("kira, ıslah") == "kira,ıslah,islah"
    assert kk._variants("a,a") == "a"


def test_karar_no_normalization():
    assert kk._norm_karar_no("2026/018302") == "2026/18302"
    assert kk._norm_karar_no(" 2026 / 18302 ") == "2026/18302"
    assert kk._norm_karar_no("") == ""


@pytest.mark.asyncio
async def test_exact_match_beyond_first_page_is_found_and_incomplete_search_is_not_a_not_found():
    base = fixture_payload()["data"][0]
    filler = [{**base, "sikayeT_NO": f"2026/{1000 + i}", "karaR_NO": f"2026/{i}"} for i in range(1, 12)]
    wanted = {**base, "karaR_NO": "2026/18302"}
    site = Site({"data": filler + [wanted], "recordsFiltered": 12, "recordsTotal": 100, "draw": "1"})
    client = site.client()
    out = await client.get_document("2026/10433", karar_no="2026 / 018302")  # 12. sırada, biçimi bozuk karar_no
    assert out["karar_no"] == "2026/18302" and site.forms[0]["length"] == "100"
    # Site eşleşenden fazla kayıt bildirir ama gönderilenlerde tam eşleşme yoksa "yok" denmez.
    site.payload = {"data": filler, "recordsFiltered": 250, "recordsTotal": 300, "draw": "1"}
    with pytest.raises(KdkError) as exc:
        await client.get_document("2026/10433")
    assert exc.value.code == "eksik_arama"
    site.payload = {"data": filler, "recordsFiltered": len(filler), "recordsTotal": 300, "draw": "1"}
    with pytest.raises(KdkError) as exc:
        await client.get_document("2026/10433")
    assert exc.value.code == "not_found"
    await client.aclose()


def test_kdk_can_be_disabled_and_is_a_known_institution(monkeypatch):
    from hukuki_mcp.source_policy import disabled_result, disabled_sources

    monkeypatch.setenv("MVE_DISABLED_SOURCES", "kdk")
    assert set(disabled_sources()) == {"kdk"}
    assert disabled_result("kdk")["error"] == "source_disabled"
