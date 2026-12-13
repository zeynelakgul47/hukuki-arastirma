"""0.4.14 acil düzeltmeler: kurum belgesi yerel yolda uyarı kaybı, görüntü gövdeli PDF sayfaları, Sayıştay daire,
Sigorta/KİK/BTK/usage/semantik araç küçük düzeltmeleri."""

import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))

import bedesten_client  # noqa: E402

from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.institution_meta import institution_metadata, is_partial  # noqa: E402
from hukuki_mcp.supplement import Supplement  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402


class EmptyIndex:
    def get(self, identity):
        return None

    def status(self):
        return {"ready": False, "complete": False}

    def search(self, *a, **kw):
        return {"results": [], "coverage": {"complete": False}}


class StructuredLive:
    states = None

    def __init__(self, values):
        self.values = values
        self.calls = []

    async def search(self, *a, **kw):
        return {"results": []}

    async def call(self, name, args):
        self.calls.append((name, args))
        value = self.values[name]
        if isinstance(value, Exception):
            raise value
        return value


def identity_of(kurum, params):
    return kurum + ":cache:" + hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:24]


BDDK_PARAMS = {"doc_id": "1347"}
BDDK_VALUE = {
    "kurum": "bddk",
    "id": "1347",
    "baslik": "Faaliyet izni hakkında Kurul Kararı",
    "karar_tarihi": "2024-01-02",
    "karar_sayisi": "11111",
    "kategori": "Kurul Kararları",
    "markdown_content": "# Faaliyet izni\n\nBankanın lisans başvurusu hakkında karar metni burada yazıyor.",
    "page_number": 1,
    "total_pages": 1,
    "source_url": "https://www.bddk.org.tr/Mevzuat/DokumanGetir/1347",
    "source_note": "bddk.org.tr Kurul Kararı PDF belgesi; metin PDF'ten çıkarılmıştır.",
    "pdf": {"pages": 1, "pages_read": 1, "ocr_pages": 1},
    "ocr": True,
    "ocr_warning": "OCR UYARISI: rakam ve tarihleri doğrulayın",
}
KVKK_PARAMS = {"icerik_id": 7288}
KVKK_VALUE = {
    "kurum": "kvkk",
    "icerik_id": 7288,
    "baslik": "Veri ihlali bildirimi hakkında karar özeti",
    "karar_tarihi": "2023-05-04",
    "markdown_content": "# Karar özeti\n\nVeri sorumlusu ihlali bildirmemiştir; idari para cezası verilmiştir.",
    "page_number": 1,
    "total_pages": 1,
    "source_url": "https://www.kvkk.gov.tr/Icerik/7288/x",
    "source_note": "kvkk.gov.tr Kurul Karar Özeti sayfası; resmi karar metninin özetidir, karar tamamı değildir.",
}
LIVE_VALUES = {
    "get_bddk_kurul_document_markdown": BDDK_VALUE,
    "get_kvkk_kurul_document_markdown": KVKK_VALUE,
    "search_bddk_kurul_decisions": {"results": []},
    "search_kvkk_kurul_decisions": {"results": []},
}


def make_app(tmp_path, values=None, live=None):
    cache = IctihatCache(tmp_path / "ictihat.sqlite")
    app = FastMCP("test")
    live = live or StructuredLive(values or LIVE_VALUES)
    register(app, cache, EmptyIndex(), live)
    return app, cache, live


# --- A: kurum belgesi yerel yolda uyarı/künye kaybı --------------------------------------------------------------
@pytest.mark.asyncio
async def test_institution_warnings_and_kunye_survive_every_local_path(tmp_path):
    app, cache, live = make_app(tmp_path)
    async with Client(app) as client:
        await client.call_tool("kurum_karari_getir", {"kurum": "bddk", "parametreler": BDDK_PARAMS})
        await client.call_tool("kurum_karari_getir", {"kurum": "kvkk", "parametreler": KVKK_PARAMS})
        n = len(live.calls)
        bddk_id, kvkk_id = identity_of("bddk", BDDK_PARAMS), identity_of("kvkk", KVKK_PARAMS)

        got = (await client.call_tool("ictihat_getir", {"documentId": bddk_id, "kaynak": "yerel"})).data
        assert got["ocr"] is True and "OCR UYARISI" in got["ocr_warning"] and got["baslik"].startswith("Faaliyet")
        assert got["karar_tarihi"] == "2024-01-02" and got["karar_sayisi"] == "11111" and got["checked_live"] is False
        kv = (await client.call_tool("ictihat_getir", {"documentId": kvkk_id, "kaynak": "yerel"})).data
        assert "karar tamamı değildir" in kv["source_note"]

        inside = (await client.call_tool("ictihat_icinde_ara", {"documentId": bddk_id, "query": "lisans", "kaynak": "yerel"})).data
        assert inside["results"] and "OCR UYARISI" in inside["ocr_warning"] and inside["ocr"] is True
        inside_kv = (await client.call_tool("ictihat_icinde_ara", {"documentId": kvkk_id, "query": "ihlali", "kaynak": "yerel"})).data
        assert "karar tamamı değildir" in inside_kv["source_note"]

        local = (await client.call_tool("kurum_karari_ara", {"kurum": "bddk", "query": "lisans", "kaynak": "yerel"})).data
        assert local["results"][0]["ocr_warning"] and local["results"][0]["karar_sayisi"] == "11111"
        local_kv = (await client.call_tool("kurum_karari_ara", {"kurum": "kvkk", "query": "ihlali", "kaynak": "yerel"})).data
        assert "karar tamamı değildir" in local_kv["results"][0]["source_note"]

        auto = (await client.call_tool("kurum_karari_ara", {"kurum": "bddk", "query": "lisans"})).data
        assert auto["local_results"] and auto["local_results"][0]["ocr_warning"] and auto["local_results"][0]["ocr"] is True
        assert len(live.calls) == n + 1  # yalnız canlı arama; yerel yollar ağsız

    stored = Supplement(cache.db_path.with_name("canli-ek-index.sqlite")).get(bddk_id)
    assert stored["text"] == BDDK_VALUE["markdown_content"]  # tek metin kopyası
    assert not any(k in stored for k in ("markdown_content", "markdown_chunk", "content"))


def test_metadata_helper_copies_flat_and_nested_fields_but_never_text():
    nested = {
        "decision_type": "daire",
        "document_data": {"karar_no": "5", "markdown_content": "ikinci kopya olmamalı", "ilam_no": "77"},
        "markdown_content": "metin",
    }
    meta = institution_metadata(nested)
    assert meta == {"decision_type": "daire", "karar_no": "5", "ilam_no": "77"}
    assert institution_metadata("yok") == {} and institution_metadata({"ocr": False, "warning": ""}) == {"ocr": False}


def test_partial_check_is_safe_when_total_pages_is_none():
    assert is_partial({"total_pages": None}, {}) is False
    assert is_partial({"total_pages": None, "pdf_incomplete": True}, {}) is True
    assert is_partial({"total_pages": "3"}, {}) is True and is_partial({"total_pages": 1}, {"page_number": 2}) is True


@pytest.mark.asyncio
async def test_remember_institution_survives_total_pages_none(tmp_path):
    value = {"markdown_content": "Gerçek karar metni", "total_pages": None, "ozelge_no": "123"}
    app, cache, live = make_app(tmp_path, {"get_gib_ozelge_document_markdown": value})
    async with Client(app) as client:
        r = (await client.call_tool("kurum_karari_getir", {"kurum": "gib", "parametreler": {"ozelge_id": 5}})).data
        assert r["error"] is None
        got = (await client.call_tool("ictihat_getir", {"documentId": identity_of("gib", {"ozelge_id": 5}), "kaynak": "yerel"})).data
        assert got["partial_document"] is False and got["ozelge_no"] == "123"


SCRIPT = ROOT / "scripts" / "backfill_institution_metadata.py"


def run_backfill(*args):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPT), *args], capture_output=True, encoding="utf-8", timeout=120
    )


def test_backfill_script_fills_old_records_idempotently_and_requires_data_dir(tmp_path):
    cache = IctihatCache(tmp_path / "ictihat.sqlite")
    supplement = Supplement(tmp_path / "canli-ek-index.sqlite")
    key = "get_bddk_kurul_document_markdown:" + json.dumps(BDDK_PARAMS, sort_keys=True, ensure_ascii=False)
    cache.source_document(key, BDDK_VALUE)
    identity = identity_of("bddk", BDDK_PARAMS)
    # 0.4.13 biçimi: yalnız beş alan
    supplement.put(
        identity,
        {"source": "bddk", "get_parameters": BDDK_PARAMS, "fetched_at": "2026-10-01T00:00:00+00:00",
         "source_url": BDDK_VALUE["source_url"], "partial_document": False},
        BDDK_VALUE["markdown_content"],
    )
    before = supplement.get(identity)
    assert "ocr_warning" not in before

    dry = run_backfill("--data-dir", str(tmp_path), "--dry-run")
    assert dry.returncode == 0 and "güncellenen=1" in dry.stdout and "ocr_warning" not in supplement.get(identity)
    first = run_backfill("--data-dir", str(tmp_path))
    assert first.returncode == 0 and "güncellenen=1" in first.stdout, first.stdout + first.stderr
    after = supplement.get(identity)
    assert "OCR UYARISI" in after["ocr_warning"] and after["ocr"] is True and after["karar_sayisi"] == "11111"
    assert after["text"] == before["text"] and after["fetched_at"] == before["fetched_at"]  # metin ve zaman değişmez
    second = run_backfill("--data-dir", str(tmp_path))
    assert second.returncode == 0 and "güncellenen=0" in second.stdout and supplement.get(identity) == after

    missing = run_backfill()
    assert missing.returncode != 0 and "--data-dir" in missing.stderr  # varsayılan gerçek data/ yok


# --- B: görüntü gövdeli (yalnız üst bilgi metin katmanlı) PDF sayfaları -----------------------------------------
def header_pdf(lines, image=True, pages=1):
    """Metin katmanı yalnız ``lines`` olan; isteğe bağlı sayfa büyüklüğünde bir resim nesnesi taşıyan PDF."""
    ops = "BT /F1 10 Tf 72 760 Td 12 TL " + " ".join(f"({line}) Tj T*" for line in lines) + " ET"
    if image:
        ops += " q 450 0 0 500 80 120 cm /Im1 Do Q"
    stream = ops.encode()
    pixels = bytes([0x80]) * 64
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{7 + i} 0 R" for i in range(pages))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode())
    objects.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    objects.append(
        b"<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /ColorSpace /DeviceGray /BitsPerComponent 8 /Length 64 >>\nstream\n"
        + pixels + b"\nendstream"
    )
    objects.append(b"<< >>")  # 6: yer tutucu
    for _ in range(pages):
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 3 0 R /Resources << /Font << /F1 4 0 R >> "
            b"/XObject << /Im1 5 0 R >> >> >>"
        )
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return out.getvalue()


RG_HEADER = ["Sayfa : 3 RESMI GAZETE 2 Agustos 2018 - Sayi : 30497", "GENELGE", "2018/3"]
LONG_BODY = ["Bu satir gercek govde metnidir ve yeterince uzun bir cumle olarak sayfada yer almaktadir " + str(i) for i in range(6)]


@pytest.fixture
def no_cache(monkeypatch):
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", None)


def test_page_classifier_strips_gazette_furniture_titles_and_page_numbers():
    furniture = "Sayfa : 3 RESMÎ GAZETE 2 Ağustos 2018 – Sayı : 30497\r\nCumhurbaşkanlığından:\r\nGENELGE\r\n2018/3\r\n1 Ağustos 2018\r\n12"
    assert bedesten_client._body_chars(furniture) == 0
    assert bedesten_client._body_chars("CUMHURBAŞKANI KARARI\nKarar Sayısı: 11606\n12 Ağustos 2026\nRecep Tayyip ERDOĞAN\nCUMHURBAŞKANI") == 0
    assert bedesten_client._body_chars("Konu: AB'den Sağlanacak Katılım Öncesi Fonların Yönetimi") > 40


def test_header_only_text_layer_with_big_image_goes_to_ocr(monkeypatch, no_cache):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    calls = []

    def fake_ocr(png, tesseract):
        calls.append(len(png))
        return "Cumhurbaşkanlığından: GENELGE 2018/3 Kamu kurum ve kuruluşları bu genelge kapsamında şu işlemleri yürütecektir; bütçe ödenekleri ayrıca bildirilecektir."

    monkeypatch.setattr(bedesten_client, "_ocr_png", fake_ocr)
    text, info = bedesten_client._pdf_to_text(header_pdf(RG_HEADER))
    assert len(calls) == 1 and "kapsamında şu işlemleri" in text and "RESMI GAZETE" in text  # başlık + OCR gövdesi, kayıp yok
    assert info["text_source"] == "ocr" and info["ocr_pages"] == 1 and info["ocr_page_numbers"] == [1]
    assert "body_unread_pages" not in info and info["pages_read"] == 1


def test_short_real_page_without_image_is_not_ocrd(monkeypatch, no_cache):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda *a: pytest.fail("OCR çağrılmamalı"))
    text, info = bedesten_client._pdf_to_text(header_pdf(RG_HEADER + ["Imza sayfasi"], image=False))
    assert "Imza sayfasi" in text
    assert info == {"text_source": "pdf_text", "pdf_pages": 1, "ocr_pages": 0, "pages_read": 1}


def test_full_text_page_with_a_logo_sized_image_is_not_ocrd(monkeypatch, no_cache):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda *a: pytest.fail("OCR çağrılmamalı"))
    text, info = bedesten_client._pdf_to_text(header_pdf(RG_HEADER + LONG_BODY, image=True))
    assert info["ocr_pages"] == 0 and "body_unread_pages" not in info and "gercek govde" in text


def test_without_tesseract_header_only_page_is_reported_not_silent(monkeypatch, no_cache):
    from hukuki_mcp.server import _pdf_fields

    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: None)
    text, info = bedesten_client._pdf_to_text(header_pdf(RG_HEADER, pages=2))
    assert "RESMI GAZETE" in text and info["body_unread_pages"] == [1, 2] and info["ocr_pages"] == 0
    fields = _pdf_fields(SimpleNamespace(**info))
    assert fields["pdf_incomplete"] is True and "2 sayfada gövde metni okunamadı" in fields["warning"]
    assert fields["body_unread_pages"] == [1, 2]


def test_failed_or_empty_ocr_is_reported_not_silent(monkeypatch, no_cache):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")

    def boom(png, tesseract):
        raise TimeoutError("OCR zaman aşımı")

    monkeypatch.setattr(bedesten_client, "_ocr_png", boom)
    _, info = bedesten_client._pdf_to_text(header_pdf(RG_HEADER))
    assert info["body_unread_pages"] == [1] and info["ocr_pages"] == 0
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda *a: "")
    _, info = bedesten_client._pdf_to_text(header_pdf(RG_HEADER))
    assert info["body_unread_pages"] == [1]


def test_pdf_text_cache_key_is_v2_so_old_incomplete_entries_are_skipped(monkeypatch):
    pdf = header_pdf(RG_HEADER + LONG_BODY, image=False)
    old_key = "pdf-text-v1:" + hashlib.sha256(pdf).hexdigest()
    store = {old_key: {"text": "ESKİ EKSİK METİN", "info": {"text_source": "pdf_text", "pdf_pages": 1, "ocr_pages": 0, "pages_read": 1}}}
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", SimpleNamespace(get=store.get, put=store.__setitem__))
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: None)
    text, _ = bedesten_client._pdf_to_text(pdf)
    assert "ESKİ EKSİK" not in text and "gercek govde" in text
    assert old_key in store and any(k.startswith("pdf-text-v2:") for k in store)


# --- C: Sayıştay daire (null alanlar) ---------------------------------------------------------------------------
SAYISTAY_DAIRE_FIXTURE = {
    "recordsTotal": 727,
    "recordsFiltered": 727,
    "draw": 1,
    "data": [
        {
            "Id": 10655, "YARGILAMADAIRESI": 5, "KARARTRH": "02.12.2014", "KARARNO": "98        ", "ILAMNO": "77",
            "MADDENO": 7, "KAMUIDARESITURU": "Belediyeler ve Bağlı İdareler", "HESAPYILI": 2013,
            "WEBKARARKONUSU": "Harcırah Mevzuatı ile İlgili Kararlar",
            "WEBKARARMETNI": "...ulunan................ 'na, 6245 sayılı Harcırah Kanunu gereğince Geçici göre",
        },
        {
            "Id": 17892, "YARGILAMADAIRESI": 7, "KARARTRH": "07.04.2016", "KARARNO": "97        ", "ILAMNO": None,
            "MADDENO": 3, "KAMUIDARESITURU": "Belediyeler ve Bağlı İdareler", "HESAPYILI": 2014,
            "WEBKARARKONUSU": "Harcırah Mevzuatı ile İlgili Kararlar",
            "WEBKARARMETNI": "...arına neden olunmuştur.\r\nA- 6245 sayılı Harcırah Kanunu&#8217;na göre geçici ",
        },
    ],
}


@pytest.mark.asyncio
async def test_sayistay_daire_search_survives_null_ilam_no_and_keeps_kunye():
    from sayistay_mcp_module.client import SayistayApiClient
    from sayistay_mcp_module.models import DaireSearchRequest

    client = SayistayApiClient()
    client.csrf_tokens["daire"] = "t"

    async def fake_post(url, data=None, headers=None):
        return SimpleNamespace(
            status_code=200, text="{}", request=SimpleNamespace(url=url), raise_for_status=lambda: None,
            json=lambda: json.loads(json.dumps(SAYISTAY_DAIRE_FIXTURE)),
        )

    client.http_client.post = fake_post
    result = await client.search_daire_decisions(DaireSearchRequest(web_karar_metni="harcırah"))
    await client.http_client.aclose()
    assert result.total_records == 727 and [d.id for d in result.decisions] == [10655, 17892]
    first, second = result.decisions
    assert (first.karar_no, first.karar_tarih, first.yargilama_dairesi, first.ilam_no) == ("98", "02.12.2014", 5, "77")
    assert second.ilam_no == "" and second.karar_no == "97" and second.hesap_yili == 2014 and second.madde_no == 3


@pytest.mark.asyncio
async def test_institution_search_exception_gives_readable_error_message(tmp_path):
    from pydantic import ValidationError
    from sayistay_mcp_module.models import DaireDecision

    try:
        DaireDecision(id=None, ilam_no=5)
    except ValidationError as exc:
        validation = exc
    app, _, _ = make_app(tmp_path, {"search_sayistay_unified": validation})
    async with Client(app) as client:
        r = (
            await client.call_tool(
                "kurum_karari_ara",
                {"kurum": "sayistay", "query": "harcırah", "filtreler": {"decision_type": "daire"}},
            )
        ).data
    assert r["data"]["error"] == "ValidationError" and "doğrulama" in r["data"]["error_message"]
    assert "id" in r["data"]["error_message"] and r["partial"] is True
    boom = StructuredLive({"search_gib_ozelge": RuntimeError("kaynak site yanıt vermedi")})
    app2, _, _ = make_app(tmp_path / "b", live=boom)
    async with Client(app2) as client:
        r = (await client.call_tool("kurum_karari_ara", {"kurum": "gib", "query": "x"})).data
    assert "kaynak site yanıt vermedi" in r["data"]["error_message"]


# --- D: küçük partial / gizlilik düzeltmeleri ------------------------------------------------------------------
def test_usage_records_only_known_institution_names():
    from hukuki_mcp.usage import _describe

    assert _describe({"kurum": "gib", "query": "x"})["kurum"] == "gib"
    assert _describe({"kurum": "müvekkil Ahmet Yılmaz kira alacağı"})["kurum"] == "diger"
    assert _describe({"kurum": ["gib"]})["kurum"] == "diger" and _describe({})["kurum"] == ""


@pytest.mark.asyncio
async def test_semantic_vendor_tool_is_removed_and_hidden(tmp_path):
    from hukuki_mcp.compact import HIDDEN_TOOLS

    app = FastMCP("test")
    app.tool(name="search_bedesten_semantic")(lambda: "dış servise gider")
    register(app, IctihatCache(tmp_path / "ictihat.sqlite"), EmptyIndex(), StructuredLive({}))
    async with Client(app) as client:
        names = {t.name for t in await client.list_tools()}
    assert "search_bedesten_semantic" not in names and "search_bedesten_semantic" in HIDDEN_TOOLS


@pytest.mark.asyncio
async def test_btk_results_carry_a_date_note_other_institutions_do_not(tmp_path):
    values = {
        "search_btk_decisions": {"results": []},
        "get_btk_document_markdown": {"markdown_chunk": "Karar metni", "total_pages": 1},
        "search_gib_ozelge": {"results": []},
    }
    app, _, _ = make_app(tmp_path, values)
    async with Client(app) as client:
        btk = (await client.call_tool("kurum_karari_ara", {"kurum": "btk", "query": "numara"})).data
        gib = (await client.call_tool("kurum_karari_ara", {"kurum": "gib", "query": "x"})).data
        got = (await client.call_tool("kurum_karari_getir", {"kurum": "btk", "parametreler": {"pdf_url": "https://www.btk.gov.tr/a.pdf"}})).data
        again = (await client.call_tool("kurum_karari_getir", {"kurum": "btk", "parametreler": {"pdf_url": "https://www.btk.gov.tr/a.pdf"}})).data
    for item in (btk, got, again):
        assert "yayın tarihi olabilir" in item["source_note"] and "PDF" in item["source_note"]
    assert "yayın tarihi olabilir" not in gib.get("source_note", "")  # GİB'in kendi (BTK'ya özgü olmayan) notu var


def seed_sigorta_index(supplement, latest=3, failed=(2,)):
    supplement.put("sigorta_tahkim_issue:meta", {"source": "sigorta_tahkim_issue", "latest": latest})
    for n in range(1, latest + 1):
        if n in failed:
            supplement.put(f"sigorta_tahkim_issue:{n}", {"source": "sigorta_tahkim_issue", "dergi_sayisi": n, "status": "failed"})
        elif n < latest:
            supplement.put(f"sigorta_tahkim_issue:{n}", {"source": "sigorta_tahkim_issue", "dergi_sayisi": n, "status": "indexed"})
    supplement.put(
        "sigorta_tahkim:1:1",
        {"source": "sigorta_tahkim", "dergi_sayisi": 1, "sira": 1, "karar_no": "K-2024/1"},
        "Kasko hırsızlık teminatı reddedilmiştir.",
    )


@pytest.mark.asyncio
async def test_sigorta_local_search_reports_missing_and_unreadable_issues_and_yenile_is_noted(tmp_path):
    values = {"get_sigorta_tahkim_kurul_document_markdown": {"karar_no": "K-2024/1", "markdown_content": "metin"}}
    app, cache, live = make_app(tmp_path, values)
    seed_sigorta_index(Supplement(cache.db_path.with_name("canli-ek-index.sqlite")))
    async with Client(app) as client:
        local = (await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko", "kaynak": "yerel"})).data
        assert local["results"] and local["incomplete"] is True
        assert local["missing_issues"] == [3] and local["failed_issues"] == [2] and "tamam değil" in local["note"]
        refreshed = (
            await client.call_tool(
                "kurum_karari_getir",
                {"kurum": "sigorta_tahkim", "parametreler": {"karar_no": "K-2024/1"}, "yenile": True},
            )
        ).data
        assert "yenile=true bu kurumda uygulanmaz" in refreshed["note"] and refreshed["checked_live"] is False
        plain = (await client.call_tool("kurum_karari_getir", {"kurum": "sigorta_tahkim", "parametreler": {"karar_no": "K-2024/1"}})).data
        assert "note" not in plain


@pytest.mark.asyncio
async def test_sigorta_local_search_with_complete_index_is_not_incomplete(tmp_path):
    app, cache, live = make_app(tmp_path)
    supplement = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))
    seed_sigorta_index(supplement, latest=2, failed=())
    supplement.put("sigorta_tahkim_issue:2", {"source": "sigorta_tahkim_issue", "dergi_sayisi": 2, "status": "indexed"})
    async with Client(app) as client:
        local = (await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko", "kaynak": "yerel"})).data
    assert local["results"] and not local.get("incomplete")


# --- kontrolcü düzeltmeleri ---------------------------------------------------------------------------------------
def test_classification_error_on_a_broken_page_does_not_crash_conversion(monkeypatch, no_cache):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: None)

    def broken(page):
        raise RuntimeError("get_objects bozuk")

    monkeypatch.setattr(bedesten_client, "_image_fraction", broken)
    text, info = bedesten_client._pdf_to_text(header_pdf(RG_HEADER))
    assert "RESMI GAZETE" in text and info["classify_errors"] == 1 and "body_unread_pages" not in info


def test_transient_ocr_failure_is_not_cached_but_page_limit_gap_is(monkeypatch):
    store = {}
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", SimpleNamespace(get=store.get, put=store.__setitem__))
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    calls = []

    def boom(png, tesseract):
        calls.append(1)
        raise TimeoutError("zaman aşımı")

    monkeypatch.setattr(bedesten_client, "_ocr_png", boom)
    pdf = header_pdf(RG_HEADER)
    _, info = bedesten_client._pdf_to_text(pdf)
    assert info["body_unread_pages"] == [1] and not store
    bedesten_client._pdf_to_text(pdf)
    assert len(calls) == 2  # ikinci çağrı OCR'ı yeniden dener
    # Tesseract yokluğu da geçici: yazılmaz
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: None)
    bedesten_client._pdf_to_text(pdf)
    assert not store
    # OCR sayfa sınırı aşımı deterministik: yazılır, uyarı korunur
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    monkeypatch.setattr(bedesten_client, "OCR_MAX_PAGES", 0)
    _, info = bedesten_client._pdf_to_text(pdf)
    assert info["body_unread_pages"] == [1] and len(store) == 1


@pytest.mark.asyncio
async def test_btk_note_and_unread_pages_survive_local_paths(tmp_path):
    value = {
        "markdown_chunk": "Numara tahsisi hakkında Kurul kararı metni", "total_pages": 1,
        "body_unread_pages": [2], "note": "Kurum notu: sayfa 2 okunamadı",
    }
    params = {"pdf_url": "https://www.btk.gov.tr/a.pdf"}
    app, cache, live = make_app(tmp_path, {"get_btk_document_markdown": value, "search_btk_decisions": {"results": []}})
    async with Client(app) as client:
        await client.call_tool("kurum_karari_getir", {"kurum": "btk", "parametreler": params})
        ident = identity_of("btk", params)
        got = (await client.call_tool("ictihat_getir", {"documentId": ident, "kaynak": "yerel"})).data
        assert "yayın tarihi olabilir" in got["source_note"]
        inside = (await client.call_tool("ictihat_icinde_ara", {"documentId": ident, "query": "numara", "kaynak": "yerel"})).data
        assert "yayın tarihi olabilir" in inside["source_note"] and inside["body_unread_pages"] == [2]
        assert "sayfa 2 okunamadı" in inside["note"] and "Alıntılar" in inside["note"]
        local = (await client.call_tool("kurum_karari_ara", {"kurum": "btk", "query": "numara", "kaynak": "yerel"})).data
        assert "yayın tarihi olabilir" in local["source_note"] and "yayın tarihi olabilir" in local["results"][0]["source_note"]