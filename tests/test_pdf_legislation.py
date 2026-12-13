"""PDF legislation: text layer, OCR fallback, honest failure, hash migration."""

import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "mevzuat-mcp"))

import bedesten_client  # noqa: E402


def text_pdf(text: str) -> bytes:
    """Smallest valid one-page PDF with a Helvetica text layer."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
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


def blank_pdf(pages=2) -> bytes:
    import pypdf

    writer = pypdf.PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def no_cache(monkeypatch):
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", None)


def test_page_text_check_rejects_glyph_numbers():
    assert bedesten_client._page_text_ok("CUMHURBAŞKANI KARARI Karar Sayısı: 11641 yürürlüğe konulmuştur")
    assert not bedesten_client._page_text_ok("(cid:22)(cid:7)(cid:23)(cid:17)(cid:18)(cid:19)(cid:20)")
    assert not bedesten_client._page_text_ok("\t\x19\r\x0c\x19#\x08\"\x15\x1e\"\x18\x17!\x1e\"#\"#\x17\n\x1e \x1c")


def test_text_layer_pdf_is_read_without_ocr(monkeypatch):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: None)
    text, info = bedesten_client._pdf_to_text(text_pdf("Destekleme ve Fiyat Istikrar Fonu hakkinda karar metni"))
    assert "Destekleme ve Fiyat" in text
    assert info == {"text_source": "pdf_text", "pdf_pages": 1, "ocr_pages": 0, "pages_read": 1}


def test_unreadable_pages_use_ocr_and_are_labelled(monkeypatch):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    calls = []

    def fake_ocr(png, tesseract):
        calls.append(len(png))
        return "MADDE 1- OCR ile okunan metin"

    monkeypatch.setattr(bedesten_client, "_ocr_png", fake_ocr)
    text, info = bedesten_client._pdf_to_text(blank_pdf(2))
    assert len(calls) == 2 and "--- Sayfa 2/2 ---" in text and "OCR ile okunan" in text
    assert info["text_source"] == "ocr" and info["ocr_pages"] == 2 and info["pages_read"] == 2


def test_without_ocr_an_unreadable_pdf_is_an_error_not_garbage(monkeypatch):
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: None)
    with pytest.raises(bedesten_client.PdfTextUnavailable):
        bedesten_client._pdf_to_text(blank_pdf(1))


def test_converted_text_is_cached_by_pdf_hash(monkeypatch):
    store = {}
    monkeypatch.setattr(
        bedesten_client,
        "PDF_TEXT_CACHE",
        SimpleNamespace(get=store.get, put=store.__setitem__),
    )
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    calls = []
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda png, t: calls.append(1) or "OCR metni burada yazıyor")
    data = blank_pdf(1)
    first = bedesten_client._pdf_to_text(data)
    second = bedesten_client._pdf_to_text(data)
    assert first == second and len(calls) == 1 and len(store) == 1


def test_old_garbage_hash_is_a_baseline_migration_not_a_law_change():
    from hukuki_mcp.server import _same_scheme, _text_hash

    ocr_doc = SimpleNamespace(text_source="ocr")
    html_doc = SimpleNamespace(text_source=None)
    current = _text_hash(ocr_doc, "abc")
    assert current == "pdf-ocr-v2:abc" and _text_hash(html_doc, "abc") == "plain-v1:abc"
    assert not _same_scheme("plain-v1:garbage", current)  # migrated, not "changed"
    assert not _same_scheme("pdf-ocr-v1:old", current)  # 0.4.14: sınıflandırma değişti, v1 hash'i başlangıç değeri
    assert _same_scheme("pdf-ocr-v2:old", current)
