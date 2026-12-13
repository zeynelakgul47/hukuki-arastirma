"""Kamu Denetçiliği Kurumu (KDK, Ombudsmanlık) karar bilgi bankası: kararlar.ombudsman.gov.tr.

Kurumun herkese açık "Kararlar Bilgi Bankası" sayfasını bir ziyaretçi gibi okuruz: dürüst User-Agent, tek
eşzamanlı istek, istekler arası en az 1 sn, captcha/insan doğrulaması çıkarsa aşılmaz.

- Arama: ``POST /Arama/IndexPaging`` (sayfanın kendi DataTables uç noktası, JSON). ÖNEMLİ SINIR: sitenin kelime
  alanları kararın TAM METNİNDE değil, karar özetinde (karar türü + şikayet edilen idare + konu cümlesi + şikayet
  konusu) arar. Kararın gerekçesindeki bir ifadeyle aranamaz; gerekçe için belge getirilip okunmalıdır.
- Belge: ``GET /Arama/Download?url=...&tarih=...`` elektronik imzalı, metin katmanlı PDF verir. ``url`` ve ``tarih``
  değerlerini istemci KULLANICIDAN almaz: başvuru numarasıyla arama yapıp sitenin kendi kaydından okur.
- TLS: sunucu ara sertifikayı göndermez (Sectigo Public Server Authentication CA DV R36). Doğrulama KAPATILMAZ;
  yalnız bu istemcinin bağlamına, parmak izi doğrulanmış o ara sertifika eklenir. Zincir yine doğrulanamazsa
  ``kdk_tls_chain_error``.
- Yayımlanan kararlar kurumun verdiği kararların yalnız küçük bir kısmıdır (2022 yıllık raporuna göre ~%8);
  bulunamaması kararın olmadığını göstermez (``source_note``).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import ssl
import time
from datetime import datetime, UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urlparse

import certifi
import httpx

from .bddk_kurul import _is_cert_error, cert_fingerprint
from .kvkk_kurul import date_window
from .query import tr_lower

BASE = "https://kararlar.ombudsman.gov.tr"
SEARCH_URL = BASE + "/Arama/IndexPaging"
DOWNLOAD_URL = BASE + "/Arama/Download"
PAGE_URL = BASE + "/Arama/Index"
ALLOWED_HOSTS = ("kararlar.ombudsman.gov.tr",)
USER_AGENT = "MVE-hukuki-arastirma/0.4 (kisisel hukuk arastirmasi; herkese acik KDK kararlari)"
PAGE_CHARS = 12000
PAGE_SIZE = 10
MIN_INTERVAL_S = 1.0
MAX_PDF_BYTES = 40 * 1024 * 1024
CERT_DIR = Path(__file__).resolve().parent / "certs"
CERT_FILE = CERT_DIR / "sectigo-dv-r36.pem"
# DER'in SHA-256'sı; dosya bununla birebir eşleşmezse bağlam kurulmaz.
CERT_SHA256 = "8C54C334B66BA4E426772AF4A3F9136C19A1AEC729FDB28C535C07A5A4EF22E0"
PINNED_CERTS = {CERT_FILE.name: CERT_SHA256}
KARAR_TURLERI = (
    "Tavsiye Kararı",
    "Ret Kararı",
    "Kısmi Tavsiye Kararı",
    "Kısmi Ret Kararı",
    "Kısmen Tavsiye Kısmen Ret Kararı",
)
# Sitenin "başvuru konusu" listesi (select seçenekleri); büyük/küçük harf farkı tolere edilir.
KONULAR = (
    "İnsan hakları", "Kadın Hakları", "Çocuk Hakları", "Engelli hakları", "Ailenin korunması", "Sosyal hizmetler",
    "Eğitim-öğretim, gençlik ve spor", "Bilim, sanat, kültür ve turizm", "Adalet, milli savunma ve güvenlik",
    "Sağlık", "Nüfus, vatandaşlık, mülteci ve sığınmacı hakları", "Kamu personel rejimi", "Mülkiyet hakkı",
    "Ekonomi, maliye ve vergi", "Enerji, sanayi, gümrük ve ticaret", "Çalışma ve sosyal güvenlik",
    "Orman, su, çevre ve şehircilik", "Ulaştırma, basın ve iletişim", "Gıda, tarım ve hayvancılık",
    "Mahalli idarelerce yürütülen hizmetler",
)
SOURCE_NOTE = (
    "Kaynak: Kamu Denetçiliği Kurumu Kararlar Bilgi Bankası (kararlar.ombudsman.gov.tr). Arama kararın TAM METNİNDE "
    "değil, karar özetinde (karar türü, şikayet edilen idare, konu cümlesi, şikayet konusu) yapılır; gerekçedeki bir "
    "ifadeyle bulunamaz. Yayımlanan kararlar KDK'nın verdiği kararların yalnız küçük bir kısmıdır; bulunamaması "
    "kararın olmadığını göstermez. Gerekçe ve sonuç için belge getirilip okunmalıdır."
)
TLS_MESSAGE = (
    "Sunucunun sertifika zinciri doğrulanamadı; ara sertifika değişmiş olabilir "
    "(hukuki_mcp/certs klasörüne bakın). Doğrulama kapatılmaz."
)
HUMAN_VERIFICATION_MESSAGE = (
    "KDK sitesi insan doğrulaması (captcha) istiyor. Doğrulama otomatik aşılmaz; "
    "kararlara tarayıcıyla bakabilirsiniz: " + PAGE_URL
)
_CAPTCHA = re.compile(r"captcha|cf-challenge|just a moment|turnstile|robot olmad|insan doğrulama", re.IGNORECASE)
_BASVURU_NO = re.compile(r"(\d{4})\s*/\s*(\d{1,7})")
_YAYIN_URL = re.compile(r"\d{8}\\\d+\\Yayin\\Karar-\d{4}-\d+\.pdf")
_ISO_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


class KdkError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


async def guard_request(request: httpx.Request) -> None:
    """Her istek (yönlendirme adımları dahil) gönderilmeden önce: yalnız https ve kararlar.ombudsman.gov.tr."""
    if request.url.scheme != "https" or request.url.host not in ALLOWED_HOSTS:
        raise KdkError("kdk_http_error", "KDK dışı veya şifresiz (http) adrese istek engellendi.")


def kdk_ssl_context(cert_file: Path | None = None) -> ssl.SSLContext:
    """certifi güven kümesi + parmak izi doğrulanmış ara sertifika. CERT_REQUIRED ve host adı denetimi açık kalır."""
    pins = {Path(cert_file): CERT_SHA256} if cert_file else {CERT_DIR / name: sha for name, sha in PINNED_CERTS.items()}
    context = ssl.create_default_context(cafile=certifi.where())
    for path, expected in pins.items():
        try:
            fingerprint = cert_fingerprint(path)
        except (OSError, ValueError) as exc:
            raise KdkError("kdk_cert_missing", f"Ara sertifika dosyası okunamadı: {Path(path).name}") from exc
        if fingerprint != expected:
            raise KdkError("kdk_cert_invalid", "Ara sertifika dosyasının SHA-256 parmak izi beklenenle eşleşmiyor.")
        context.load_verify_locations(cafile=str(path))
    return context


# -- ayrıştırma ------------------------------------------------------------------------------------
def _day(value: Any) -> str | None:
    match = _ISO_DATE.match(str(value or ""))
    return "-".join(match.groups()) if match else None


def _dmy(iso: str | None) -> str:
    return "/".join(reversed(iso.split("-"))) if iso else ""


def _norm_karar_no(value: Any) -> str:
    """"2026 / 018302" -> "2026/18302"; biçim tanınmazsa boşluksuz özgün metin."""
    text = str(value or "").strip()
    match = _BASVURU_NO.fullmatch(text)
    return f"{match.group(1)}/{int(match.group(2))}" if match else re.sub(r"\s+", "", text)


def parse_basvuru_no(value: Any) -> tuple[str, str]:
    """"2025/23936" -> ("2025", "23936"); biçim bozuksa ValueError."""
    match = _BASVURU_NO.fullmatch(str(value or "").strip())
    if not match:
        raise ValueError("basvuru_no 'YYYY/N' biçiminde olmalı (örn. 2025/23936; arama sonucundaki değer).")
    return match.group(1), str(int(match.group(2)))


def _row(raw: dict[str, Any]) -> dict[str, Any]:
    """Sitenin kaydı -> yalın alanlar. Eksik alan uydurulmaz; yayın adresi/tarihi dış çıktıya verilmez."""
    out = {
        "basvuru_no": raw.get("sikayeT_NO"),
        "karar_no": raw.get("karaR_NO"),
        "karar_tarihi": _day(raw.get("karaR_TARIH")),
        "karar_turu": raw.get("karaR_TURU"),
        "konu": (raw.get("evraK_KONU") or "").strip() or None,
        "sikayet_edilen_idare": raw.get("sikayeT_EDILEN_KURUM"),
        "sikayet_konusu": raw.get("sikayeT_KONU"),
        "alt_konu": raw.get("sikayeT_ALT_KONU"),
        "basvuru_tarihi": _day(raw.get("sikayeT_TARIH")),
        "yayin_tarihi": _day(raw.get("karaR_YAYINLAMA_TARIHI")),
    }
    return {k: v for k, v in out.items() if v not in (None, "")}


def parse_search(payload: Any) -> tuple[list[dict[str, Any]], int]:
    """JSON -> (kayıtlar, toplam). Beklenen yapı yoksa ``kdk_layout_changed``."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise KdkError("kdk_layout_changed", "Arama yanıtı beklenen biçimde değil (data listesi yok).")
    total = payload.get("recordsFiltered")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise KdkError("kdk_layout_changed", "Arama yanıtında toplam kayıt sayısı yok.")
    rows = []
    for raw in payload["data"]:
        if not isinstance(raw, dict) or not raw.get("sikayeT_NO") or not raw.get("karaR_YAYIN_URL"):
            raise KdkError("kdk_layout_changed", "Arama kaydında başvuru numarası veya yayın adresi yok.")
        rows.append(raw)
    return rows, total


_FOLD = str.maketrans("ığüşöçâîû", "igusocaiu")


def _fold(value: str) -> str:
    """Türkçe küçük harf + aksansız: "KISMI"/"Kısmi"/"KISMİ" aynı seçeneğe gider."""
    return tr_lower(value).translate(_FOLD)


def _enum(value: str, allowed: tuple[str, ...], name: str) -> str:
    value = re.sub(r"\s+", " ", (value or "").strip())
    if not value:
        return ""
    folded = {_fold(item): item for item in allowed}
    if _fold(value) not in folded:
        raise ValueError(f"{name} şunlardan biri olmalı: " + "; ".join(allowed))
    return folded[_fold(value)]


def _words(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip())


def _variants(value: str) -> str:
    """Sitenin özet alanında büyük harfli idare adları noktasız ı'yı i'ye çevirerek küçültülmüş ("BAŞKANLIĞI" ->
    "başkanliği"), cümle içi konu ise ı ile kalıyor; tek biçimle arama karar kaçırır. Her terim için iki biçim
    (özgün ve ı→i) virgülle (herhangi biri) gönderilir. Kullanıcının kendi virgülleri korunur."""
    terms: list[str] = []
    for term in (value or "").split(","):
        term = _words(term)
        for form in (term, term.replace("ı", "i").replace("I", "i")):
            if form and form not in terms:
                terms.append(form)
    return ",".join(terms)


class KdkKurulClient:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 45.0,
        min_interval: float = MIN_INTERVAL_S,
        clock: Callable[[], float] = time.time,
        pdf_to_text: Callable[[bytes], tuple[str, dict]] | None = None,
        pdf_fields: Callable[[Any], dict] | None = None,
    ):
        self._client = client or httpx.AsyncClient(
            verify=kdk_ssl_context(),
            headers={"User-Agent": USER_AGENT, "Accept-Language": "tr"},
            timeout=timeout,
            follow_redirects=True,
            # Yönlendirmenin her adımı istek atılmadan önce denetlenir (yalnız https ve kararlar.ombudsman.gov.tr).
            event_hooks={"request": [guard_request]},
        )
        self._min_interval = min_interval
        self._last = 0.0
        self._lock = asyncio.Lock()
        self._clock = clock
        self._pdf_to_text = pdf_to_text
        self._pdf_fields = pdf_fields
        self._docs: dict[str, tuple[float, dict]] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        async with self._lock:  # tek istek, istekler arası en az min_interval
            wait = self._min_interval - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                response = await self._client.request(method, url, **kwargs)
            except (httpx.TransportError, ssl.SSLError) as exc:
                if _is_cert_error(exc):
                    raise KdkError("kdk_tls_chain_error", TLS_MESSAGE) from exc
                raise
            finally:
                self._last = time.monotonic()
        final = urlparse(str(response.url))
        if final.scheme != "https" or final.hostname not in ALLOWED_HOSTS:
            raise KdkError("kdk_http_error", "İstek başka bir adrese yönlendirildi; yanıt kullanılmadı.")
        if response.status_code >= 400:
            if response.status_code in (403, 429, 503) and "html" in response.headers.get("content-type", ""):
                if _CAPTCHA.search(response.text):
                    raise KdkError("human_verification_required", HUMAN_VERIFICATION_MESSAGE)
            raise KdkError("kdk_http_error", f"HTTP {response.status_code}")
        return response

    async def _query(self, form: dict[str, str], start: int, length: int) -> tuple[list[dict[str, Any]], int]:
        data = {"draw": "1", "start": str(start), "length": str(length), **{k: v for k, v in form.items() if v}}
        response = await self._request("POST", SEARCH_URL, data=data)
        try:
            payload = response.json()
        except ValueError:
            if _CAPTCHA.search(response.text):
                raise KdkError("human_verification_required", HUMAN_VERIFICATION_MESSAGE) from None
            raise KdkError("kdk_layout_changed", "Arama yanıtı JSON değil.") from None
        return parse_search(payload)

    async def search(
        self,
        query: str = "",
        idare: str = "",
        konu: str = "",
        karar_turu: str = "",
        basvuru_no: str = "",
        yil: Any = "",
        baslangic_tarihi: Any = "",
        bitis_tarihi: Any = "",
        page: int = 1,
    ) -> dict[str, Any]:
        if page < 1:
            raise ValueError("page 1 veya üzeri olmalı.")
        form: dict[str, str] = {
            "ortakalankelimeleri": _variants(query),
            "konuidarekelimeleri": _variants(idare),
            "sikayetkonu": _enum(konu, KONULAR, "konu"),
            "kararTuru": _enum(karar_turu, KARAR_TURLERI, "karar_turu"),
        }
        if basvuru_no:
            form["basnoyil"], form["basnosayi"] = parse_basvuru_no(basvuru_no)
        start, end = date_window(yil, baslangic_tarihi, bitis_tarihi)  # karar tarihine göre
        form["karbas"], form["karbit"] = _dmy(start), _dmy(end)
        raw_rows, total = await self._query(form, (page - 1) * PAGE_SIZE, PAGE_SIZE)
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > total_pages:
            raise KdkError("page_not_found", f"Sayfa {page} yok; toplam {total} kayıt, {total_pages} sayfa.")
        out: dict[str, Any] = {
            "kurum": "kdk",
            "results": [_row(r) for r in raw_rows],
            "total_records": total,
            "page": page,
            "page_size": PAGE_SIZE,
            "total_pages": total_pages,
            "has_more": page < total_pages,
            "source_url": PAGE_URL,
            "source_note": SOURCE_NOTE,
        }
        if not total:
            out["note"] = (
                "Bu ölçütlerle yayımlanmış KDK kararı bulunamadı. Arama karar özetinde yapılır (tam metinde değil); "
                "kelimeyi kısaltın veya idare/konu ile daraltın."
            )
        return out

    def _convert(self, data: bytes) -> tuple[str, dict]:
        if self._pdf_to_text is not None:
            return self._pdf_to_text(data)
        import bedesten_client  # vendor/mevzuat-mcp (sys.path server.py'de eklenir)

        return bedesten_client._pdf_to_text(data)

    def _fields(self, info: dict) -> dict:
        if self._pdf_fields is not None:
            return self._pdf_fields(SimpleNamespace(**info))
        from .institution_meta import _pdf_fields  # ocr/ocr_warning/pdf_incomplete alanları

        return _pdf_fields(SimpleNamespace(**info))

    async def _find(self, basvuru_no: str, karar_no: str) -> dict[str, Any]:
        """Başvuru numarasıyla sitenin KENDİ kaydını bulur (yayın adresi/tarihi buradan; kullanıcıdan alınmaz)."""
        year, number = parse_basvuru_no(basvuru_no)
        fetched, total = await self._query({"basnoyil": year, "basnosayi": number}, 0, 100)
        rows = [r for r in fetched if r.get("sikayeT_NO") == f"{year}/{number}"]
        wanted = _norm_karar_no(karar_no)
        if wanted:
            rows = [r for r in rows if _norm_karar_no(r.get("karaR_NO")) == wanted]
        if not rows and total > len(fetched):
            raise KdkError(
                "eksik_arama",
                f"{year}/{number} için site {total} kayıt bildirdi, ilk {len(fetched)} içinde tam eşleşme yok; "
                "'bulunamadı' sonucu çıkarılamaz.",
            )
        if not rows:
            raise KdkError(
                "not_found",
                f"{year}/{number} başvuru numaralı yayımlanmış KDK kararı bulunamadı (arama sonucundaki değeri verin).",
            )
        if len(rows) > 1:
            numbers = ", ".join(str(r.get("karaR_NO")) for r in rows)
            raise KdkError("birden_cok_karar", f"Bu başvuruda birden çok karar var; karar_no verin: {numbers}")
        return rows[0]

    async def _pdf(self, raw: dict[str, Any]) -> dict[str, Any]:
        memo = f"{raw['sikayeT_NO']}#{raw['karaR_NO']}"
        hit = self._docs.get(memo)
        if hit and self._clock() - hit[0] < 24 * 3600:
            return hit[1]
        yayin = str(raw["karaR_YAYIN_URL"])
        if not _YAYIN_URL.fullmatch(yayin):
            raise KdkError("kdk_layout_changed", "Kaydın yayın adresi beklenen biçimde değil; indirilmedi.")
        response = await self._request(
            "GET", DOWNLOAD_URL, params={"url": yayin, "tarih": str(raw.get("karaR_TARIH") or "")}
        )
        data = response.content
        content_type = response.headers.get("content-type", "").lower()
        if "application/pdf" not in content_type or not data.startswith(b"%PDF"):
            raise KdkError(
                "not_a_pdf",
                f"Karar adresi PDF vermedi (içerik türü: {content_type or 'yok'}); karar henüz hazır olmayabilir.",
            )
        if len(data) > MAX_PDF_BYTES:
            raise KdkError("pdf_too_large", "PDF beklenenden büyük; okunmadı.")
        try:
            text, info = await asyncio.to_thread(self._convert, data)  # önbellek: vendor PDF_TEXT_CACHE
        except ValueError as exc:  # PdfTextUnavailable: metin katmanı yok ve OCR kurulu değil
            raise KdkError("pdf_text_unavailable", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - bozuk PDF (pdfium) veri olarak bildirilir
            raise KdkError("pdf_unreadable", f"PDF okunamadı: {type(exc).__name__}") from exc
        if not text.strip():
            raise KdkError("empty_document", "Karar metni boş döndü.")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        value = {"text": text, "info": info, "pdf_sha256": hashlib.sha256(data).hexdigest()}
        if len(self._docs) >= 20:
            self._docs.pop(next(iter(self._docs)))
        self._docs[memo] = (self._clock(), value)
        return value

    async def get_document(self, basvuru_no: Any = "", karar_no: Any = "", page_number: int = 1) -> dict[str, Any]:
        if page_number < 1:
            raise ValueError("page_number 1 veya üzeri olmalı.")
        raw = await self._find(str(basvuru_no or ""), str(karar_no or ""))
        meta = _row(raw)
        doc = await self._pdf(raw)
        markdown = doc["text"].strip()
        total = max(1, (len(markdown) + PAGE_CHARS - 1) // PAGE_CHARS)
        if page_number > total:
            raise KdkError("page_not_found", f"Belge {total} sayfa; istenen sayfa yok.")
        start = (page_number - 1) * PAGE_CHARS
        return {
            "kurum": "kdk",
            **meta,
            "markdown_content": markdown[start : start + PAGE_CHARS],
            "page_number": page_number,
            "total_pages": total,
            "is_paginated": total > 1,
            "total_characters": len(markdown),
            "sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            "pdf_sha256": doc["pdf_sha256"],
            "source_url": PAGE_URL,
            "source_note": "KDK karar PDF'i (kararlar.ombudsman.gov.tr); metin PDF'ten çıkarılmıştır. " + SOURCE_NOTE,
            **self._fields(doc["info"]),
        }


def register_kdk(app, client_factory: Callable[[], KdkKurulClient] | None = None, cache=None) -> None:
    """Gizli iç araçlar: kurum_karari_ara/getir 'kdk' için bunları çağırır."""
    factory = client_factory or (lambda: KdkKurulClient())
    holder: dict[str, KdkKurulClient] = {}

    def client() -> KdkKurulClient:
        if "c" not in holder:
            holder["c"] = factory()
        return holder["c"]

    def failure(exc: Exception) -> dict[str, Any]:
        if isinstance(exc, KdkError):
            return {"error": exc.code, "error_message": exc.message}
        if isinstance(exc, ValueError):
            return {"error": "invalid_argument", "error_message": str(exc)}
        if _is_cert_error(exc):
            return {"error": "kdk_tls_chain_error", "error_message": TLS_MESSAGE}
        if isinstance(exc, (httpx.HTTPError, OSError, ssl.SSLError)):
            return {"error": "kdk_unreachable", "error_message": type(exc).__name__}
        raise exc

    @app.tool(
        name="search_kdk_kararlari",
        description=(
            "Kamu Denetçiliği Kurumu (Ombudsman) yayımlanmış kararları. keywords karar ÖZETİNDE aranır (tam metinde "
            "değil): boşlukla yazılan ifade birlikte, virgülle ayrılanlar herhangi biri. idare şikayet edilen idare "
            "adında; konu başvuru konusu listesinden; karar_turu Tavsiye/Ret...; basvuru_no 'YYYY/N'; yil veya "
            "baslangic_tarihi/bitis_tarihi karar tarihine göre."
        ),
    )
    async def search_kdk_kararlari(
        keywords: str = "",
        idare: str = "",
        konu: str = "",
        karar_turu: str = "",
        basvuru_no: str = "",
        yil: int | str = "",
        baslangic_tarihi: str = "",
        bitis_tarihi: str = "",
        page: int = 1,
    ) -> dict:
        try:
            return await client().search(
                keywords, idare, konu, karar_turu, basvuru_no, yil, baslangic_tarihi, bitis_tarihi, page
            )
        except (KdkError, ValueError, httpx.HTTPError, OSError) as exc:
            return failure(exc)

    @app.tool(
        name="get_kdk_karari_markdown",
        description=(
            "KDK karar PDF'inin tam metni. Arama sonucundaki basvuru_no (gerekirse karar_no) verin; uzun metinde "
            "page_number artırın. Taranmış sayfalarda OCR kullanılır (ocr_warning'i okuyun)."
        ),
    )
    async def get_kdk_karari_markdown(basvuru_no: str = "", karar_no: str = "", page_number: int = 1) -> dict:
        try:
            return await client().get_document(basvuru_no, karar_no, page_number)
        except (KdkError, ValueError, httpx.HTTPError, OSError) as exc:
            return failure(exc)
