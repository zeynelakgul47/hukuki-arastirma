"""0.4.20 OCR/PDF doğruluk düzeltmeleri: önbellek/geçici hata ayrımı, üst bilgi kalıpları, Sigorta Tahkim sayfa bilgisi."""

import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "mevzuat-mcp"))
sys.path.insert(0, str(Path(__file__).parent))

import bedesten_client  # noqa: E402
from hukuki_mcp import sigorta_tahkim_kurul as st  # noqa: E402
from test_acil_0414 import header_pdf  # noqa: E402
from test_pdf_legislation import blank_pdf, text_pdf  # noqa: E402
from test_sigorta_tahkim_kurul import COVER, Site, fake_convert, full_index, pages_text, supplement  # noqa: E402,F401


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(st, "SEED_LATEST", 0)
    monkeypatch.setattr(st, "_TOC_GAP", 10)
    monkeypatch.setattr(st, "_TOC_REGION_GAP", 10)
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", None)


def _cache(monkeypatch):
    store = {}
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", SimpleNamespace(get=store.get, put=store.__setitem__))
    return store


def _mixed_pdf() -> bytes:
    """Sayfa 1 metin katmanlı, sayfa 2 metinsiz."""
    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_page(pypdf.PdfReader(io.BytesIO(text_pdf("Destekleme ve Fiyat Istikrar Fonu hakkinda karar metni"))).pages[0])
    writer.add_page(pypdf.PdfReader(io.BytesIO(blank_pdf(1))).pages[0])
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


# --- 7+8: OCR hatası / boş çıktı / OCR yok -------------------------------------------------------------------------
def test_error_free_empty_ocr_page_is_cached_and_not_re_ocred(monkeypatch):
    store = _cache(monkeypatch)
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    outputs = iter(["Birinci sayfanın OCR ile okunan uzun ve gerçek metni burada yer alıyor.", ""])
    calls = []
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda *a: calls.append(1) or next(outputs))
    data = header_pdf([], pages=2)
    text, info = bedesten_client._pdf_to_text(data)
    assert len(store) == 1  # hatasız boş sayfa kalıcıdır: önbelleğe yazılır
    assert info["unreadable_pages"] == [2] and info["pages_read"] == 1 and info["pdf_pages"] == 2
    assert "[Sayfa 2: metin okunamadı]" in text
    again_text, again_info = bedesten_client._pdf_to_text(data)
    assert len(calls) == 2 and again_text == text and again_info == info  # ikinci çağrıda OCR çalışmadı, uyarı bilgisi korundu


def test_ocr_error_is_transient_and_not_cached(monkeypatch):
    store = _cache(monkeypatch)
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    counter = iter(range(10))

    def ocr(png, tesseract):
        if next(counter) == 1:
            raise TimeoutError("tesseract zaman aşımı")
        return "Birinci sayfanın OCR ile okunan uzun ve gerçek metni burada yer alıyor."

    monkeypatch.setattr(bedesten_client, "_ocr_png", ocr)
    _, info = bedesten_client._pdf_to_text(header_pdf([], pages=2))
    assert info["unreadable_pages"] == [2] and store == {}


def test_without_ocr_engine_partial_pdf_is_not_cached(monkeypatch):
    store = _cache(monkeypatch)
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: None)
    _, info = bedesten_client._pdf_to_text(_mixed_pdf())
    assert info["unreadable_pages"] == [2] and info["pages_read"] == 1
    assert store == {}  # Tesseract sonradan kurulursa yeniden denenebilsin


def test_all_pages_empty_message_distinguishes_ocr_installed_from_missing(monkeypatch):
    data = header_pdf([], pages=1)
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda *a: "")
    with pytest.raises(bedesten_client.PdfTextUnavailable) as installed:
        bedesten_client._pdf_to_text(data)
    assert "OCR kurulu ama metin üretemedi" in str(installed.value) and "kurulu değil" not in str(installed.value)
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: None)
    with pytest.raises(bedesten_client.PdfTextUnavailable) as missing:
        bedesten_client._pdf_to_text(data)
    assert "OCR kurulu değil" in str(missing.value)


# --- 17: üst bilgi kalıpları satır başına sabit --------------------------------------------------------------------
def test_gazette_header_lines_are_still_stripped():
    for line in (
        "Sayfa : 3 RESMÎ GAZETE 2 Ağustos 2018 – Sayı : 30497",
        "2 Ağustos 2018 PERŞEMBE Resmî Gazete Sayı : 30497",
        "RESMÎ GAZETE",
        "Sayı : 30497",
    ):
        assert bedesten_client._body_chars(line) == 0, line


def test_sentence_mentioning_resmi_gazete_is_not_stripped():
    sentence = "Resmî Gazete'de yayımlanan bu karar yayımı tarihinde yürürlüğe girer ve ilgili kurumlarca uygulanır."
    assert bedesten_client._body_chars(sentence) == len(sentence)
    inner = "Karar metni uzundur ve Sayı : 30497 numaralı Resmî Gazete ile birlikte yayımlanmıştır diye devam eder."
    assert bedesten_client._body_chars(inner) == len(inner)


# --- 5 + 4: Sigorta Tahkim ----------------------------------------------------------------------------------------
KARAR_A = "05.02.2024 Tarih ve K-2024/1111 Sayılı Hakem Kararı\nKasko A metni.\n"
KARAR_B = "06.02.2024 Tarih ve K-2024/2222 Sayılı Hakem Kararı\nKasko B metni.\n"


@pytest.mark.asyncio
async def test_body_unread_page_marks_only_the_decision_covering_it(supplement):
    def convert(data):
        text, info = fake_convert(data)
        return text, {**info, "body_unread_pages": [3]}

    site = Site(texts={1: pages_text([*COVER, KARAR_A, KARAR_B])})
    client, status = await full_index(site, supplement, pdf_to_text=convert)
    by_no = {r["karar_no"]: r for r in (await client.search("kasko"))["results"]}
    a, b = by_no["K-2024/1111"], by_no["K-2024/2222"]
    assert a["partial_document"] is True and a["body_unread_pages"] == [3] and "gövdesi görüntü" in a["warning"]
    assert "partial_document" not in b and "body_unread_pages" not in b and "warning" not in b
    doc = await client.get_document("K-2024/1111")
    assert doc["partial_document"] is True and doc["body_unread_pages"] == [3]
    assert status["partial_text_issues"] == [1]
    await client.aclose()


@pytest.mark.asyncio
async def test_unreadable_page_3_marks_only_covering_decision(supplement):
    site = Site(texts={1: pages_text([*COVER, KARAR_A + "[Sayfa 3: metin okunamadı]\n", KARAR_B])})
    client, _ = await full_index(site, supplement)
    by_no = {r["karar_no"]: r for r in (await client.search("kasko"))["results"]}
    assert by_no["K-2024/1111"]["partial_document"] is True and by_no["K-2024/1111"]["unreadable_pages"] == [3]
    assert "partial_document" not in by_no["K-2024/2222"]
    await client.aclose()


@pytest.mark.asyncio
async def test_ocr_limit_hit_is_retried_once_when_limit_is_raised(supplement, monkeypatch):
    monkeypatch.setattr(bedesten_client, "OCR_MAX_PAGES", 2)
    monkeypatch.setattr(st.shutil, "which", lambda _: "/usr/bin/tesseract")
    site = Site(texts={1: pages_text([*COVER, KARAR_A + "[Sayfa 3: metin okunamadı]\n"])})
    client, _ = await full_index(site, supplement)
    record = client._records()[1]
    assert record["ocr_page_limit_hit"] == 2 and record["ocr_retry"] is False
    assert client._pending(client._records(), 1, None) == []  # sınır aynı: sonsuz yeniden deneme yok
    monkeypatch.setattr(bedesten_client, "OCR_MAX_PAGES", 120)  # ön ısıtma betiği
    assert client._pending(client._records(), 1, None) == [1]
    await client.ensure_index(budget=600)  # yeniden indeksleme: kayıt yeni sınırı taşır, sayfa 3 < 120
    assert client._records()[1].get("ocr_page_limit_hit") is None
    assert client._pending(client._records(), 1, None) == []
    await client.aclose()


# --- Kontrolcü düzeltmeleri -----------------------------------------------------------------------------------------
def _fake_run(returncode, stdout=b""):
    return lambda *a, **k: SimpleNamespace(returncode=returncode, stdout=stdout, stderr=b"hata ayrintisi")


def test_tesseract_nonzero_returncode_is_transient_error_not_empty_page(monkeypatch):
    store = _cache(monkeypatch)
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    monkeypatch.setattr(bedesten_client.subprocess, "run", _fake_run(1))
    _, info = bedesten_client._pdf_to_text(_mixed_pdf())
    assert info["unreadable_pages"] == [2] and store == {}  # çökme geçici: önbelleğe yazılmaz


def test_tesseract_zero_returncode_empty_stdout_is_cached(monkeypatch):
    store = _cache(monkeypatch)
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    monkeypatch.setattr(bedesten_client.subprocess, "run", _fake_run(0))
    _, info = bedesten_client._pdf_to_text(_mixed_pdf())
    assert info["unreadable_pages"] == [2] and len(store) == 1


def test_real_gazette_header_forms_and_broken_lines_are_stripped():
    for line in (
        "2 Ağustos 2018 – Sayı : 30497 RESMÎ GAZETE Sayfa : 5",
        "2 Ağustos 2018 – Sayı : 30497",
        "– Sayı : 30497",
        "RESMÎ GAZETE Sayfa : 5",
        "Sayfa : 5",
    ):
        assert bedesten_client._body_chars(line) == 0, line


@pytest.mark.asyncio
async def test_legacy_record_without_limit_marker_is_retried_and_part_warns(supplement, monkeypatch):
    monkeypatch.setattr(bedesten_client, "OCR_MAX_PAGES", 120)
    monkeypatch.setattr(st.shutil, "which", lambda _: "/usr/bin/tesseract")
    site = Site(texts={1: pages_text([*COVER, KARAR_A, KARAR_B])})
    client, _ = await full_index(site, supplement)
    # 0.4.19 biçimine getir: sınır işareti ve parça alanları yok; sayfa 60 okunamamış, 70 gövdesiz.
    record = dict(client._records()[1])
    for key in ("ocr_page_limit_hit",):
        record.pop(key, None)
    record["pdf_info"] = {"pdf_pages": 80, "body_unread_pages": [3], "unreadable_pages": []}
    record["unreadable_pages"] = [60]
    client._supplement.put(f"{st.ISSUE_SOURCE}:1", record)
    assert client._pending(client._records(), 1, None) == [1]  # 50'nin ötesinde okunamayan sayfa: bir kez yeniden denenir
    # yeniden indeksleme (fake_convert sınırı yazar) sonrası döngü yok
    await client.ensure_index(budget=600)
    assert client._pending(client._records(), 1, None) == []
    # eski karar parçasında body_unread_pages yok: tekil getirmede kayıttan türetilir
    rec = dict(client._records()[1])
    rec["pdf_info"] = {"body_unread_pages": [3]}
    client._supplement.put(f"{st.ISSUE_SOURCE}:1", rec)
    doc = await client.get_document("K-2024/1111", yalniz_yerel=True)
    assert doc["partial_document"] is True and doc["body_unread_pages"] == [3] and "gövdesi görüntü" in doc["warning"]
    await client.aclose()
