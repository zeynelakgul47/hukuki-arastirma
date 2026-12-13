"""
API client for bedesten.adalet.gov.tr/mevzuat REST API.
Pure httpx - no authentication or Playwright needed.

All endpoints use the wrapper format:
  {"data": {...}, "applicationName": "UyapMevzuat"}

Responses use:
  {"data": ..., "metadata": {"FMTY": "SUCCESS"|"ERROR", ...}}
"""
import asyncio
import base64
import hashlib
import io
import shutil
import subprocess
import threading
from datetime import datetime, timedelta
import html
import logging
import re
import time
from typing import Dict, List, Optional, Any

import httpx

from bedesten_models import (
    MevzuatTurEnum,
    BedMevzuatDocument,
    BedSearchResult,
    BedMaddeNode,
    BedDocumentContent,
    BedGerekceContent,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://bedesten.adalet.gov.tr/mevzuat"
HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "AdaletApplicationName": "UyapMevzuat",
    "Origin": "https://mevzuat.adalet.gov.tr",
    "Referer": "https://mevzuat.adalet.gov.tr/",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36",
}

APP_NAME = "UyapMevzuat"


def _wrap(data: dict) -> dict:
    """Wrap payload in the required format."""
    return {"data": data, "applicationName": APP_NAME}


def _wrap_paging(data: dict) -> dict:
    """Wrap payload with paging flag."""
    return {"data": data, "applicationName": APP_NAME, "paging": True}


class _Cache:
    """Simple in-memory cache with TTL."""

    def __init__(self, ttl: int = 3600):
        self.ttl = ttl
        self._store: Dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Optional[Any]:
        if key in self._store:
            ts, val = self._store[key]
            if time.time() - ts < self.ttl:
                return val
            del self._store[key]
        return None

    def put(self, key: str, value: Any):
        self._store[key] = (time.time(), value)


def _strip_html(html_text: str) -> str:
    """Remove HTML tags and decode entities, returning plain text."""
    text = re.sub(r'<br\s*/?>', '\n', html_text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = html.unescape(text)
    lines = text.split('\n')
    lines = [line.strip() for line in lines]
    return '\n'.join(line for line in lines if line)


def _decode_base64(raw: str) -> str:
    """Decode base64 content to UTF-8 string."""
    try:
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    except Exception:
        return raw


# --- MVE: PDF legislation ---------------------------------------------------
# Cumhurbaşkanı Kararları and many Genelgeler are served as PDF. Since 2023
# their fonts carry no character map, so every text extractor returns glyph
# numbers; those pages are read with Tesseract OCR (when installed) and the
# result is labelled as OCR. Text-layer pages are used as they are.

OCR_MAX_PAGES = 50
# MVE sets this to an object with get(key) -> dict | None and put(key, dict),
# so each PDF is converted once (keyed by the PDF's own sha256).
PDF_TEXT_CACHE = None
_PDFIUM_LOCK = threading.Lock()  # pdfium is not thread-safe


class PdfTextUnavailable(ValueError):
    """No page of the PDF could be read (no text layer and no OCR)."""


def _page_text_ok(text: str) -> bool:
    body = text.strip()
    if len(body) < 30 or "(cid:" in body:
        return False
    control = sum(1 for ch in body if ch < " " and ch not in "\n\r\t")
    letters = sum(ch.isalpha() for ch in body)
    return control == 0 and letters / len(body) > 0.45


def _ocr_png(png: bytes, tesseract: str) -> str:
    result = subprocess.run(
        [tesseract, "stdin", "stdout", "-l", "tur", "--psm", "6"],
        input=png,
        capture_output=True,
        timeout=90,
    )
    if result.returncode != 0:  # çökme/dil verisi yok/OOM: "hatasız boş sayfa" değil, geçici hata (önbelleğe yazılmaz)
        raise RuntimeError("tesseract returncode=%s: %s" % (result.returncode, result.stderr.decode("utf-8", errors="replace")[:200]))
    return result.stdout.decode("utf-8", errors="replace").strip()


# --- MVE 0.4.14: "yalnız üst bilgi/başlık metin katmanı + görüntü gövde" sayfaları -------------------------
# Resmî Gazete PDF'lerinde (CB Genelgesi/Kararı) sayfa gövdesi çoğu kez görüntüdür; metin katmanında yalnız
# "Sayfa : 3 RESMÎ GAZETE 2 Ağustos 2018 – Sayı : 30497" gibi üst bilgi ve başlık satırları bulunur. Eski
# ``_page_text_ok`` bunu (>=30 karakter) "metin var" sayıp OCR'a göndermiyor, gövde sessizce kayboluyordu.
# Gerçek PDF'lerle (CB Genelge/Kararları, BDDK, Sigorta Tahkim) kalibre edildi: eksik gövdeli sayfalarda
# üst bilgi/başlık ayıklanınca <=~110 karakter kalıyor, tam metin sayfalarında yüzlerce karakter.
BODY_MIN_CHARS = 150       # üst bilgi/başlık ayıklandıktan sonra bunun altı "gövde metni yok"
IMAGE_MIN_FRACTION = 0.03  # sayfa alanının bu kadarını kaplayan resim nesneleri "gövde görüntüde olabilir"
_MONTHS = "ocak|şubat|mart|nisan|mayıs|haziran|temmuz|ağustos|eylül|ekim|kasım|aralık"
# MVE 0.4.20: "Resmî Gazete"/"Sayı :" üst bilgisi yalnız SATIR BAŞINDA (isteğe bağlı "Sayfa : 3" ve tarih/gün öneki
# ardından) ve kısa satırda sayılır; gövde cümlesinde geçen "Resmî Gazete'de yayımlanan ..." ayıklanmaz.
_HEADER_PREFIX = (
    r"(?:sayfa\s*:?\s*\d+\s*|[–—-]\s*|\d{1,2}\s+(?:" + _MONTHS + r")\s+\d{4}\s*"
    r"(?:pazartesi|salı|çarşamba|perşembe|cuma|cumartesi|pazar)?\s*)*"
)
_RG_HEADER = re.compile(
    "^" + _HEADER_PREFIX + r"(?:resm[iîıi]\s*gazete(?![\w'’])|say[ıi]\s*:\s*\d{4,6})"
)
_RG_HEADER_MAX_CHARS = 100
_FURNITURE = re.compile(
    r"^sayfa\s*:?\s*\d+$"
    r"|^\W*\d{1,4}\W*$"
    r"|^(cumhurbaşkanı kararı|cumhurbaşkanı|cumhurbaşkanlığından:?|cumhurbaşkanlığı genelgesi|genelge|karar)$"
    r"|^karar sayısı\s*:?\s*\d*$"
    r"|^(genelge\s*(no|sayısı)?\s*:?\s*)?\d{4}\s*/\s*\d{1,4}$"
    r"|^recep tayyip erdoğan$"
    r"|^\d{1,2}\s+(" + _MONTHS + r")\s+\d{4}(\s+\S+)?$"
)


def _lower_tr(value: str) -> str:
    return value.replace("İ", "i").replace("I", "ı").lower()


def _body_chars(text: str) -> int:
    """Üst bilgi/alt bilgi, sayfa numarası ve tek tek başlık/imza kalıpları ayıklandıktan sonra kalan karakter sayısı."""
    kept = []
    for line in text.replace("\r", "\n").split("\n"):
        line = " ".join(line.split())
        lowered = _lower_tr(line) if line else ""
        is_header = len(lowered) <= _RG_HEADER_MAX_CHARS and _RG_HEADER.match(lowered) is not None
        if line and not is_header and not _FURNITURE.search(lowered):
            kept.append(line)
    return len(" ".join(kept))


def _image_fraction(page) -> float:
    """Sayfadaki resim nesnelerinin toplam sınırlayıcı kutu alanının sayfa alanına oranı (0 = resim yok)."""
    import pypdfium2.raw as pdfium_raw

    width, height = page.get_size()
    area = (width * height) or 1.0
    total = 0.0
    for obj in page.get_objects(filter=[pdfium_raw.FPDF_PAGEOBJ_IMAGE], max_depth=15):
        left, bottom, right, top = (getattr(obj, "get_bounds", None) or obj.get_pos)()
        total += max(0.0, right - left) * max(0.0, top - bottom)
    return total / area


def _page_body_missing(page, text: str) -> bool:
    """Metin katmanı "tamam" görünüyor ama gövde yok: üst bilgi/başlık ötesi metin az VE sayfada anlamlı resim var.

    Resim yoksa (gerçekten kısa sayfa, imza sayfası) False: OCR'lanmaz.
    """
    if _body_chars(text) >= BODY_MIN_CHARS:
        return False
    return _image_fraction(page) >= IMAGE_MIN_FRACTION


# MVE 0.4.15: aynı PDF için (sha256) süren dönüşüm varsa yeni çağrı onu bekler, ikinci OCR başlatmaz. Zaman aşımına
# uğrayan istemci arka planda biten işi bir sonraki denemede önbellekten/aynı sonuçtan alır; CPU art arda dolmaz.
_INFLIGHT: dict[str, "concurrent.futures.Future"] = {}
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_WAIT_S = 600.0


def _pdf_to_text(data: bytes) -> tuple[str, dict]:
    import concurrent.futures

    digest = hashlib.sha256(data).hexdigest()
    with _INFLIGHT_LOCK:
        running = _INFLIGHT.get(digest)
        owner = running is None
        if owner:
            running = _INFLIGHT[digest] = concurrent.futures.Future()
    if not owner:
        text, info = running.result(timeout=_INFLIGHT_WAIT_S)  # sahibin hatası aynen iletilir
        return text, dict(info)
    try:
        result = _pdf_to_text_once(data)
    except BaseException as exc:
        running.set_exception(exc)
        raise
    else:
        running.set_result(result)
        return result
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(digest, None)


def _pdf_to_text_once(data: bytes) -> tuple[str, dict]:
    # v2 (0.4.14): sayfa sınıflandırması değişti; eski (gövdesi eksik) v1 kayıtları atlanır.
    key = "pdf-text-v2:" + hashlib.sha256(data).hexdigest()
    if PDF_TEXT_CACHE is not None:
        try:
            cached = PDF_TEXT_CACHE.get(key)
        except Exception:
            cached = None
        if cached:
            return cached["text"], cached["info"]
    import pypdfium2 as pdfium

    tesseract = shutil.which("tesseract")
    classify_errors = 0
    with _PDFIUM_LOCK:
        document = pdfium.PdfDocument(data)
        try:
            total = len(document)
            pages = []
            for index in range(total):
                page = document[index]
                text = page.get_textpage().get_text_range()
                ok = _page_text_ok(text)
                # MVE 0.4.14: metin katmanı var ama gövde görüntüde (yalnız üst bilgi/başlık) -> OCR adayı
                suspect = False
                if ok:
                    try:
                        suspect = _page_body_missing(page, text)
                    except Exception:  # noqa: BLE001 - bozuk sayfa nesnesi: eski davranış (metin katmanına güven)
                        logger.exception("page body classification failed for page %s", index + 1)
                        classify_errors += 1
                png = None
                if (not ok or suspect) and tesseract and index < OCR_MAX_PAGES:
                    image = page.render(scale=300 / 72, grayscale=True).to_pil()
                    buffer = io.BytesIO()
                    image.save(buffer, format="PNG")
                    png = buffer.getvalue()
                pages.append((text, png, ok, suspect))
        finally:
            document.close()
    parts, ocr_pages, unreadable = [], 0, 0
    ocr_numbers, body_unread = [], []
    unreadable_numbers = []
    # Geçici nedenle (OCR hatası/zaman aşımı, Tesseract kurulu değil) okunamayan sayfa: kalıcı önbelleğe yazılmaz.
    # Hatasız ama boş OCR çıktısı (gerçekten boş/arka yüz sayfa) kalıcıdır: önbelleğe yazılır, uyarılar korunur.
    transient = False
    for index, (text, png, ok, suspect) in enumerate(pages, 1):
        if ok and not suspect:
            body = text.strip()
        elif png is not None:
            ocr_failed = False
            try:
                ocr = _ocr_png(png, tesseract)
            except Exception:  # noqa: BLE001 - zaman aşımı/çalıştırma hatası: sayfa okunamadı sayılır
                logger.exception("OCR failed for page %s", index)
                ocr, ocr_failed = "", True
            if ocr_failed:
                transient = True  # OCR hata verdi: sonraki çağrıda yeniden denensin
            if not ok and not ocr.strip():
                # Boş OCR çıktısı sayfayı "okundu" saymaz (okunamayan sayfa). Hata değilse sonuç kalıcıdır.
                body, unreadable = f"[Sayfa {index}: metin okunamadı]", unreadable + 1
                unreadable_numbers.append(index)
            elif not ok:
                body = ocr
                ocr_pages += 1
                ocr_numbers.append(index)
            elif _body_chars(ocr) > _body_chars(text):
                # Yerel metin korunur (başlık/künye doğru); OCR gövdesi eklenir (başlık tekrarı sorun değil).
                body = text.strip() + "\n\n" + ocr
                ocr_pages += 1
                ocr_numbers.append(index)
            else:
                body = text.strip()
                body_unread.append(index)  # OCR gövde üretemedi: sessiz kalınmaz (hata değilse boş çıktı kalıcıdır)
        elif ok:
            body = text.strip()
            body_unread.append(index)  # Tesseract yok / OCR sayfa sınırı aşıldı: gövde görüntüde kalmış olabilir
            if not tesseract:
                transient = True  # sınır aşımı deterministiktir; Tesseract yokluğu sonradan düzelebilir
        else:
            body, unreadable = f"[Sayfa {index}: metin okunamadı]", unreadable + 1
            unreadable_numbers.append(index)
            if not tesseract:
                transient = True  # Tesseract sonradan kurulabilir: eksik sonuç kalıcı önbelleğe yazılmaz
        parts.append(body if total == 1 else f"--- Sayfa {index}/{total} ---\n{body}")
    if unreadable == total:
        if tesseract:
            raise PdfTextUnavailable(
                "pdf_text_unavailable: PDF'in metin katmanı yok; OCR kurulu ama metin üretemedi "
                "(sayfalar boş/okunamadı veya OCR sayfa sınırı aşıldı)."
            )
        raise PdfTextUnavailable(
            "pdf_text_unavailable: PDF'in metin katmanı yok ve bu sunucuda OCR kurulu değil."
        )
    info = {
        "text_source": "ocr" if ocr_pages else "pdf_text",
        "pdf_pages": total,
        "ocr_pages": ocr_pages,
        "pages_read": total - unreadable,
    }
    if ocr_numbers:
        info["ocr_page_numbers"] = ocr_numbers
    if unreadable_numbers:
        info["unreadable_pages"] = unreadable_numbers  # hiç okunamayan sayfalar (metin katmanı yok, OCR boş/yok)
    if body_unread:
        info["body_unread_pages"] = body_unread  # metin katmanında yalnız üst bilgi/başlık var, gövde okunamadı
    if classify_errors:
        info["classify_errors"] = classify_errors  # sayfa sınıflandırması hata verdi; o sayfalarda eski davranış
    text = "\n\n".join(parts)
    if PDF_TEXT_CACHE is not None and not transient:
        try:
            PDF_TEXT_CACHE.put(key, {"text": text, "info": info})
        except Exception:
            logger.exception("PDF text cache write failed")
    return text, info


async def _decode_content(raw: str, mime: Optional[str]) -> tuple[str, dict]:
    """Decode a base64 document; PDFs are converted to text off the event loop."""
    try:
        data = base64.b64decode(raw)
    except Exception:
        return raw, {}
    if "pdf" in (mime or "").lower() or data[:5] == b"%PDF-":
        return await asyncio.to_thread(_pdf_to_text, data)
    return data.decode("utf-8", errors="replace"), {}


class BedestenClient:
    """Client for bedesten.adalet.gov.tr/mevzuat API."""

    def __init__(self, cache_ttl: int = 3600, enable_cache: bool = True):
        self._cache = _Cache(ttl=cache_ttl) if enable_cache else None
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            headers=HEADERS,
            timeout=30.0,
        )

    async def close(self):
        await self._client.aclose()

    def _get_cached(self, key: str) -> Optional[Any]:
        return self._cache.get(key) if self._cache else None

    def _put_cached(self, key: str, value: Any):
        if self._cache:
            self._cache.put(key, value)

    # ------------------------------------------------------------------
    # 1. Search / list documents
    # ------------------------------------------------------------------
    @staticmethod
    def _to_iso8601_start(date_str: str) -> str:
        """Convert DD/MM/YYYY to ISO 8601 UTC for range start.

        Midnight of the given date in Turkey (UTC+3) = previous day 21:00 UTC.
        E.g. 18/03/2026 → 2026-03-17T21:00:00.000Z
        """
        dt = datetime.strptime(date_str.strip(), "%d/%m/%Y")
        prev = dt - timedelta(days=1)
        return prev.strftime("%Y-%m-%dT21:00:00.000Z")

    @staticmethod
    def _to_iso8601_end(date_str: str) -> str:
        """Convert DD/MM/YYYY to ISO 8601 UTC for range end.

        Midnight of the day AFTER the given date in Turkey (UTC+3) = given day 21:00 UTC.
        This ensures the entire end date is included in the range.
        E.g. 18/03/2026 → 2026-03-18T21:00:00.000Z
        """
        dt = datetime.strptime(date_str.strip(), "%d/%m/%Y")
        return dt.strftime("%Y-%m-%dT21:00:00.000Z")

    async def search_documents(
        self,
        phrase: str = "",
        mevzuat_adi: str = "",
        mevzuat_no: Optional[str] = None,
        mevzuat_tur_list: Optional[List[str]] = None,
        basliktaAra: bool = True,
        tamCumle: bool = False,
        resmi_gazete_tarihi_start: Optional[str] = None,
        resmi_gazete_tarihi_end: Optional[str] = None,
        resmi_gazete_sayisi: Optional[str] = None,
        page: int = 1,
        page_size: int = 25,
        sort_field: str = "RESMI_GAZETE_TARIHI",
        sort_direction: str = "desc",
    ) -> BedSearchResult:
        """
        Search or list legislation documents.

        Args:
            phrase: Full-text search (Solr syntax). Searches in document content.
            mevzuat_adi: Title/keyword search. Searches in legislation name.
            mevzuat_no: Legislation number filter.
            mevzuat_tur_list: Filter by types, e.g. ["KANUN", "KHK"]
            basliktaAra: Search in title only (default True).
            tamCumle: Exact phrase match (default False).
            resmi_gazete_tarihi_start: Start date filter (DD/MM/YYYY). Converted to ISO 8601 for API.
            resmi_gazete_tarihi_end: End date filter (DD/MM/YYYY). Converted to ISO 8601 for API.
            resmi_gazete_sayisi: Official Gazette number filter.
            page: Page number (1-based)
            page_size: Results per page
            sort_field: RESMI_GAZETE_TARIHI, MEVZUAT_ADI, MEVZUAT_NO, etc.
            sort_direction: asc or desc
        """
        inner: Dict[str, Any] = {
            "pageSize": page_size,
            "pageNumber": page,
            "sortFields": [sort_field],
            "sortDirection": sort_direction,
        }
        if phrase:
            inner["phrase"] = phrase
        if mevzuat_adi:
            inner["mevzuatAdi"] = mevzuat_adi
        if mevzuat_no:
            inner["mevzuatNo"] = mevzuat_no
        if mevzuat_tur_list:
            inner["mevzuatTurList"] = mevzuat_tur_list
        if not basliktaAra:
            inner["basliktaAra"] = False
        if tamCumle:
            inner["tamCumle"] = True
        if resmi_gazete_tarihi_start:
            inner["resmiGazeteTarihiStart"] = self._to_iso8601_start(resmi_gazete_tarihi_start)
        if resmi_gazete_tarihi_end:
            inner["resmiGazeteTarihiEnd"] = self._to_iso8601_end(resmi_gazete_tarihi_end)
        if resmi_gazete_sayisi:
            inner["resmiGazeteSayisi"] = resmi_gazete_sayisi

        try:
            resp = await self._client.post("/searchDocuments", json=_wrap_paging(inner))
            resp.raise_for_status()
            body = resp.json()

            meta = body.get("metadata", {})
            if meta.get("FMTY") != "SUCCESS":
                return BedSearchResult(
                    error_message=meta.get("FMTE", "Unknown error"),
                    query_used=phrase,
                )

            data = body.get("data") or {}
            documents = []
            for doc in data.get("mevzuatList", []):
                documents.append(BedMevzuatDocument.model_validate(doc))

            return BedSearchResult(
                documents=documents,
                total_results=data.get("total", 0),
                start=data.get("start", 0),
                query_used=phrase,
            )
        except Exception as e:
            logger.exception("bedesten search error")
            return BedSearchResult(error_message=str(e), query_used=phrase)

    # ------------------------------------------------------------------
    # 2. Get full document content (base64 HTML/PDF)
    # ------------------------------------------------------------------
    async def get_document_content(
        self,
        mevzuat_id: str,
    ) -> BedDocumentContent:
        """Fetch full document content (decoded from base64)."""
        cache_key = f"doc_{mevzuat_id}"
        cached = self._get_cached(cache_key)
        if cached:
            return cached

        inner = {"documentType": "MEVZUAT", "id": mevzuat_id}
        try:
            resp = await self._client.post("/getDocumentContent", json=_wrap(inner))
            resp.raise_for_status()
            body = resp.json()

            meta = body.get("metadata", {})
            if meta.get("FMTY") != "SUCCESS":
                return BedDocumentContent(error_message=meta.get("FMTE", "Unknown error"))

            data = body.get("data") or {}
            raw = data.get("content", "")
            mime = data.get("mimeType", "text/html")
            decoded, info = await _decode_content(raw, mime)

            result = BedDocumentContent(content=decoded, mime_type=mime, **info)
            self._put_cached(cache_key, result)
            return result
        except Exception as e:
            logger.exception("bedesten get_document_content error")
            return BedDocumentContent(error_message=str(e))

    # ------------------------------------------------------------------
    # 3. Get single article content
    # ------------------------------------------------------------------
    async def get_article_content(
        self,
        madde_id: str,
    ) -> BedDocumentContent:
        """Fetch a single article's content by maddeId."""
        inner = {"documentType": "MADDE", "id": madde_id}
        try:
            resp = await self._client.post("/getDocumentContent", json=_wrap(inner))
            resp.raise_for_status()
            body = resp.json()

            meta = body.get("metadata", {})
            if meta.get("FMTY") != "SUCCESS":
                return BedDocumentContent(error_message=meta.get("FMTE", "Unknown error"))

            data = body.get("data") or {}
            mime = data.get("mimeType", "text/html")
            decoded, info = await _decode_content(data.get("content", ""), mime)
            return BedDocumentContent(
                **info,
                content=decoded,
                mime_type=data.get("mimeType", "text/html"),
            )
        except Exception as e:
            logger.exception("bedesten get_article_content error")
            return BedDocumentContent(error_message=str(e))

    # ------------------------------------------------------------------
    # 4. Get article tree (table of contents)
    # ------------------------------------------------------------------
    async def get_article_tree(
        self,
        mevzuat_id: str,
    ) -> tuple[List[BedMaddeNode], Optional[str]]:
        """
        Get the article tree (madde ağacı / table of contents).
        Returns (nodes, error_message).
        """
        cache_key = f"tree_{mevzuat_id}"
        cached = self._get_cached(cache_key)
        if cached:
            return cached, None

        inner = {"mevzuatId": mevzuat_id}
        try:
            resp = await self._client.post("/mevzuatMaddeTree", json=_wrap(inner))
            resp.raise_for_status()
            body = resp.json()

            meta = body.get("metadata", {})
            if meta.get("FMTY") != "SUCCESS":
                return [], meta.get("FMTE", "Unknown error")

            data = body.get("data") or {}
            # Tree response is {"children": [...]} at top level
            children_list = data.get("children", []) if isinstance(data, dict) else data
            nodes = [BedMaddeNode.model_validate(n) for n in children_list]
            self._put_cached(cache_key, nodes)
            return nodes, None
        except Exception as e:
            logger.exception("bedesten get_article_tree error")
            return [], str(e)

    # ------------------------------------------------------------------
    # 5. Get gerekçe (law rationale)
    # ------------------------------------------------------------------
    async def get_gerekce_content(
        self,
        gerekce_id: str,
    ) -> BedGerekceContent:
        """Fetch law rationale content."""
        cache_key = f"gerekce_{gerekce_id}"
        cached = self._get_cached(cache_key)
        if cached:
            return cached

        inner = {"gerekceId": gerekce_id}
        try:
            resp = await self._client.post("/getGerekceContent", json=_wrap(inner))
            resp.raise_for_status()
            body = resp.json()

            meta = body.get("metadata", {})
            if meta.get("FMTY") != "SUCCESS":
                return BedGerekceContent(error_message=meta.get("FMTE", "Unknown error"))

            data = body.get("data") or {}
            raw = data.get("content", "")
            mime = data.get("mimetype", data.get("mimeType", "text/html"))
            decoded, _info = await _decode_content(raw, mime)

            result = BedGerekceContent(
                gerekce_id=data.get("gerekceId"),
                mevzuat_id=data.get("mevzuatId"),
                content=decoded,
                mime_type=mime,
            )
            self._put_cached(cache_key, result)
            return result
        except Exception as e:
            logger.exception("bedesten get_gerekce_content error")
            return BedGerekceContent(error_message=str(e))

    # ------------------------------------------------------------------
    # 6. Get mevzuat types
    # ------------------------------------------------------------------
    async def get_mevzuat_types(self) -> List[dict]:
        """Get all available legislation types with counts."""
        cache_key = "mevzuat_types"
        cached = self._get_cached(cache_key)
        if cached:
            return cached

        try:
            resp = await self._client.post("/mevzuatTypes", json=_wrap({}))
            resp.raise_for_status()
            body = resp.json()

            meta = body.get("metadata", {})
            if meta.get("FMTY") != "SUCCESS":
                return []

            types = body.get("data") or []
            self._put_cached(cache_key, types)
            return types
        except Exception as e:
            logger.exception("bedesten get_mevzuat_types error")
            return []

    # ------------------------------------------------------------------
    # 7. Get full document as plain text (for search_within)
    # ------------------------------------------------------------------
    async def get_document_plain_text(
        self,
        mevzuat_id: str,
    ) -> str:
        """Fetch full document, decode base64 HTML, strip tags to plain text."""
        cache_key = f"plain_{mevzuat_id}"
        cached = self._get_cached(cache_key)
        if cached:
            return cached

        doc = await self.get_document_content(mevzuat_id)
        if doc.error_message:
            return ""
        if not doc.content:
            return ""

        plain = _strip_html(doc.content)
        self._put_cached(cache_key, plain)
        return plain
