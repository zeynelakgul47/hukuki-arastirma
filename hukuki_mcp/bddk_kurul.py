"""BDDK Kurul Kararları: bddk.org.tr'nin herkese açık karar listeleri ve PDF belgeleri.

Vendor'ın BDDK aracı ücretli bir arama servisine (Tavily) bağlıydı ve 401 veriyordu. Burada resmi
sitenin herkese açık sayfalarını bir ziyaretçi gibi okuruz: tarayıcı taklidi yok, dürüst
User-Agent, tek eşzamanlı istek ve istekler arası en az 1 sn.

- Liste: ``/Mevzuat/Liste/55`` (Resmi Gazete'de yayımlanan) ve ``/56`` (yayımlanmayan) kurul
  kararları; her biri tek sayfa. Başlık biçimi "(18.09.2026 - 11572) Başlık ... Kurul Kararı":
  karar tarihi ve karar sayısı parantez içindedir. Liste 24 saat önbelleklenir.
- Belge: ``/Mevzuat/DokumanGetir/{id}`` bir PDF'tir; metne çevirme hattı 0.4.6'daki mevcut hattır
  (pdfium metin katmanı, yoksa Tesseract OCR, ``ocr``/``ocr_warning``, source_documents önbelleği).
- TLS: sunucu ara sertifikayı göndermez (GlobalSign RSA OV SSL CA 2018). Sertifika doğrulaması
  KAPATILMAZ; yalnız bu istemcinin bağlamına, parmak izi doğrulanmış o ara sertifika eklenir.
  Zincir yine doğrulanamazsa (ör. yaprak yenilenip başka ara sertifika gelirse) ``bddk_tls_chain_error``.
- Başlık hatası: site (25.10.2026'dan beri) ``Content-Security-Policy :`` başlığını iki nokta öncesi boşlukla
  gönderiyor; h11 bunu reddediyor (``RemoteProtocolError``). Yalnız bu istemcinin bağlantısında yalnız bu başlık
  adındaki boşluk silinir (``bddk_transport``); gövde ve diğer başlıklar değişmez.
- Captcha/insan doğrulaması çıkarsa aşılmaz: ``human_verification_required``.
- Sayfa yapısı beklenenden farklıysa ``bddk_layout_changed`` döner; yanlış sonuç uydurulmaz.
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
import httpcore
import httpx
from bs4 import BeautifulSoup

from .kvkk_kurul import KvkkKurulClient, _tr_date, date_window
from .query import tr_lower

BASE = "https://www.bddk.org.tr"
LIST_URLS = {
    "resmi_gazete": f"{BASE}/Mevzuat/Liste/55",
    "yayimlanmayan": f"{BASE}/Mevzuat/Liste/56",
}
DOC_URL = BASE + "/Mevzuat/DokumanGetir/{id}"
USER_AGENT = "MVE-hukuki-arastirma/0.4 (kisisel hukuk arastirmasi; herkese acik BDDK kurul kararlari)"
PAGE_CHARS = 12000
PAGE_SIZE = 10
MIN_INTERVAL_S = 1.0
CACHE_TTL_S = 24 * 3600
MEMORY_CACHE_MAX = 200
MAX_PDF_BYTES = 40 * 1024 * 1024
CERT_DIR = Path(__file__).resolve().parent / "certs"
CERT_FILE = CERT_DIR / "globalsign-rsa-ov-ssl-ca-2018.pem"
# DER'in SHA-256'sı; dosya bununla birebir eşleşmezse bağlam kurulmaz.
CERT_SHA256 = "B676FFA3179E8812093A1B5EAFEE876AE7A6AAF231078DAD1BFB21CD2893764A"
PINNED_CERTS = {CERT_FILE.name: CERT_SHA256}  # certs/ altındaki dosya adı -> beklenen DER SHA-256
SOURCE_NOTE = (
    "Sonuçlar BDDK'nın kendi karar listelerindeki başlıklardır; kararın metni için "
    "get_bddk_kurul_document_markdown ile belge getirilip okunmalıdır."
)
TLS_MESSAGE = (
    "Sunucunun sertifika zinciri doğrulanamadı; ara sertifika değişmiş olabilir "
    "(hukuki_mcp/certs klasörüne bakın). Doğrulama kapatılmaz."
)
HUMAN_VERIFICATION_MESSAGE = (
    "BDDK sitesi insan doğrulaması (captcha) istiyor. Doğrulama otomatik aşılmaz; "
    "kararları resmi sayfadan tarayıcıyla açabilirsiniz: " + LIST_URLS["resmi_gazete"]
)
_CAPTCHA = re.compile(r"captcha|cf-challenge|just a moment|turnstile|robot olmad|insan doğrulama", re.IGNORECASE)
_KUNYE = re.compile(
    r"^\s*\(\s*(\d{1,2})[./](\d{1,2})[./](\d{4})\s*[-–—]\s*([^()]*?)\s*\)\s*(.*)$", re.DOTALL
)
_FOLD = str.maketrans("ığüşöçâîû", "igusocaiu")


class BddkError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


ALLOWED_HOSTS = ("www.bddk.org.tr", "bddk.org.tr")
REFRESH_MIN_S = 600.0  # listede olmayan kimlik her çağrıda siteyi yenilemesin


async def guard_request(request: httpx.Request) -> None:
    """Her istek (yönlendirme adımları dahil) gönderilmeden önce: yalnız https ve bddk.org.tr."""
    if request.url.scheme != "https" or request.url.host not in ALLOWED_HOSTS:
        raise BddkError("bddk_http_error", "BDDK dışı veya şifresiz (http) adrese istek engellendi.")


# -- Hatalı yanıt başlığı: yalnız bilinen başlık adındaki "ad :" boşluğu silinir ----------------------------------
_BAD_HEADER = re.compile(rb"(\r\nContent-Security-Policy)[ \t]+:", re.IGNORECASE)


class _HeaderFixStream(httpcore.AsyncNetworkStream):
    def __init__(self, stream: httpcore.AsyncNetworkStream):
        self._stream = stream
        self._tail = b""  # önceki okumanın sonu: satır başı ya da başlık adı iki okumaya bölünebilir
        # Bağlantı başına tek yanıt (havuzda keep-alive yok): başlıklar bitince gövdeye hiç dokunulmaz.
        self._headers_done = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        data = await self._stream.read(max_bytes, timeout)
        if self._headers_done:
            return data
        joined, offset = self._tail + data, len(self._tail)
        header_end = joined.find(b"\r\n\r\n")
        if header_end >= 0:
            self._headers_done = True
        parts, pos = [], offset
        for match in _BAD_HEADER.finditer(joined):
            gap_start, gap_end = match.end(1), match.end() - 1  # silinecek boşluk
            if gap_start < offset:  # boşluk önceki okumada zaten iletildi; dokunulmaz
                continue
            if 0 <= header_end < gap_start:  # gövde
                break
            parts.append(joined[pos:gap_start])
            pos = gap_end
        parts.append(joined[pos:])
        self._tail = joined[-64:]
        return b"".join(parts)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        await self._stream.write(buffer, timeout)

    async def aclose(self) -> None:
        await self._stream.aclose()

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return _HeaderFixStream(await self._stream.start_tls(ssl_context, server_hostname, timeout))

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _HeaderFixBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, backend: httpcore.AsyncNetworkBackend | None = None):
        self._backend = backend or httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        return _HeaderFixStream(await self._backend.connect_tcp(host, port, timeout, local_address, socket_options))

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        return _HeaderFixStream(await self._backend.connect_unix_socket(path, timeout, socket_options))

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


def bddk_transport(ssl_context: ssl.SSLContext, backend: httpcore.AsyncNetworkBackend | None = None):
    """httpx taşıyıcısı; bağlantı havuzu başlık düzelten ağ katmanını kullanır (TLS bağlamı aynen geçer).

    Keep-alive kapalı: her istek kendi bağlantısında tek yanıt alır, böylece düzeltme yalnız başlık bölümüne uygulanır
    (BDDK istekleri zaten en az 1 sn aralıklı; ek TLS el sıkışması önemsiz).
    """
    transport = httpx.AsyncHTTPTransport(verify=ssl_context)
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=ssl_context,
        max_connections=10,
        max_keepalive_connections=0,
        keepalive_expiry=0.0,
        http1=True,
        http2=False,
        retries=0,
        network_backend=_HeaderFixBackend(backend),
    )
    return transport


# -- TLS: yalnız bu istemciye özel, doğrulaması açık bağlam ------------------------------------------
def cert_fingerprint(path: Path = CERT_FILE) -> str:
    """PEM dosyasındaki sertifikanın DER SHA-256'sı (büyük harf onaltılık)."""
    der = ssl.PEM_cert_to_DER_cert(Path(path).read_text(encoding="ascii"))
    return hashlib.sha256(der).hexdigest().upper()


def bddk_ssl_context(cert_file: Path | None = None) -> ssl.SSLContext:
    """certifi güven kümesi + parmak izi doğrulanmış ara sertifika(lar). CERT_REQUIRED ve host adı denetimi açık kalır.

    Yeni bir ara sertifika (sunucu sertifikası yenilenince) eklemek: PEM'i certs/ altına koyup PINNED_CERTS'e
    DER SHA-256'sıyla yazmak. Parmak izi tutmayan dosya yüklenmez.
    """
    pins = {Path(cert_file): CERT_SHA256} if cert_file else {CERT_DIR / name: sha for name, sha in PINNED_CERTS.items()}
    context = ssl.create_default_context(cafile=certifi.where())
    for path, expected in pins.items():
        try:
            fingerprint = cert_fingerprint(path)
        except (OSError, ValueError) as exc:
            raise BddkError("bddk_cert_missing", f"Ara sertifika dosyası okunamadı: {Path(path).name}") from exc
        if fingerprint != expected:
            raise BddkError("bddk_cert_invalid", "Ara sertifika dosyasının SHA-256 parmak izi beklenenle eşleşmiyor.")
        context.load_verify_locations(cafile=str(path))
    return context


def _is_cert_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, ssl.SSLCertVerificationError):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


# -- ayrıştırma ------------------------------------------------------------------------------------
def _text(node) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip() if node else ""


def title_kunye(text: str) -> tuple[str, str | None, str | None]:
    """"(18.09.2026 - 11572) Başlık" -> (başlık, ISO tarih, karar sayısı); biçim bozuksa başlık aynen, alanlar boş."""
    match = _KUNYE.match(text)
    if not match:
        return text.strip(), None, None
    day, month, year, number, rest = match.groups()
    tarih = _tr_date(day, month, year)
    if tarih is None or not rest.strip():  # geçersiz tarih uydurulmaz; başlık künyesiyle birlikte aynen kalır
        return text.strip(), None, (number.strip() or None)
    return rest.strip(), tarih, (number.strip() or None)


def parse_listing(html: str, kategori: str) -> list[dict[str, Any]]:
    """Liste sayfası -> kimliğe göre tekilleştirilmiş kayıtlar. Yapı yoksa ``bddk_layout_changed``."""
    soup = BeautifulSoup(html, "html.parser")
    anchors = soup.select("div.accordionBody a.mevzuatBaslik")
    if not anchors:
        if _CAPTCHA.search(html):
            raise BddkError("human_verification_required", HUMAN_VERIFICATION_MESSAGE)
        raise BddkError("bddk_layout_changed", "Karar listesi (accordionBody / mevzuatBaslik) bulunamadı.")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for anchor in anchors:
        match = re.fullmatch(
            r"(?:https://www\.bddk\.org\.tr)?/Mevzuat/(DokumanGetir|Detay)/(\d+)", (anchor.get("href") or "").strip()
        )
        if match is None:
            raise BddkError("bddk_layout_changed", "Liste bağlantısı beklenen biçimde değil.")
        # Çoğu karar doğrudan PDF'tir (DokumanGetir). Birkaç kayıt bir "Detay" sayfasına bağlıdır; PDF'i o
        # sayfanın "Ekler" listesindedir. Kimlik "d" önekiyle ayrılır ve listeden düşürülmez.
        doc_id = match.group(2) if match.group(1) == "DokumanGetir" else "d" + match.group(2)
        if doc_id in seen:
            continue
        seen.add(doc_id)
        title, tarih, sayi = title_kunye(_text(anchor))
        items.append(
            {
                "id": doc_id,
                "baslik": title,
                "karar_tarihi": tarih,
                "karar_sayisi": sayi,
                "kategori": kategori,
                "url": _url_of(doc_id),
            }
        )
    return items


def _url_of(doc_id: str) -> str:
    return f"{BASE}/Mevzuat/Detay/{doc_id[1:]}" if doc_id.startswith("d") else DOC_URL.format(id=doc_id)


def _attachment_links(html: str, number: str) -> list[str]:
    """Detay sayfasının "Ekler" listesinden yalnız /Mevzuat/EkGetir/{aynı kimlik}?ekId=N bağlantıları."""
    soup = BeautifulSoup(html, "html.parser")
    wanted = re.compile(rf"/Mevzuat/EkGetir/{number}\?ekId=\d+")
    links = [a["href"].strip() for a in soup.select("ul.ekList a[href]") if wanted.fullmatch(a["href"].strip())]
    return list(dict.fromkeys(links))


def normalize_target(url: str = "", doc_id: Any = "") -> tuple[str, str]:
    """(adres, kimlik): yalnız bddk.org.tr/Mevzuat/DokumanGetir/{rakam} veya /Mevzuat/Detay/{rakam}; adres yeniden kurulur."""
    url, wanted = (url or "").strip(), str(doc_id or "").strip()
    if not url and not wanted:
        raise ValueError("id veya url gerekli (arama sonucundaki değerler).")
    if url:
        parsed = urlparse(url)
        match = re.fullmatch(r"/Mevzuat/(DokumanGetir|Detay)/(\d{1,9})", parsed.path)
        if parsed.scheme != "https" or parsed.hostname not in ("www.bddk.org.tr", "bddk.org.tr") or not match:
            raise ValueError("url https://www.bddk.org.tr/Mevzuat/DokumanGetir/{id} biçiminde olmalı.")
        wanted = match.group(2) if match.group(1) == "DokumanGetir" else "d" + match.group(2)
    elif not re.fullmatch(r"d?\d{1,9}", wanted):
        raise ValueError("id rakamlardan (Detay sayfalı kayıtlarda başında d) oluşmalı.")
    return _url_of(wanted), wanted


def _fold(value: str) -> str:
    return tr_lower(value).translate(_FOLD)


def _terms(query: str) -> list[str]:
    return [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', query)]


def _matches(item: dict[str, Any], terms: list[str]) -> bool:
    """Her terim başlıkta/künyede geçmeli. Önce Türkçe küçük harf; olmazsa aksansız eşleşme (kredi/KREDI, kart/kartı)."""
    hay = " ".join(filter(None, [item["baslik"], item["karar_sayisi"]]))
    if item["karar_tarihi"]:
        year, month, day = item["karar_tarihi"].split("-")
        hay += f" {day}.{month}.{year}"
    strict, folded = tr_lower(hay), _fold(hay)
    return all(tr_lower(t) in strict or _fold(t) in folded for t in terms)


def _sort_key(item: dict[str, Any]):
    return (item["karar_tarihi"] or "", int(item["id"].lstrip("d")))


class BddkKurulClient:
    # Önbellek mantığı KVKK istemcisiyle aynıdır (bellek + SQLite source_documents, 24 saat).
    _cache_get = KvkkKurulClient._cache_get
    _cache_put = KvkkKurulClient._cache_put

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        cache=None,
        timeout: float = 45.0,
        min_interval: float = MIN_INTERVAL_S,
        clock: Callable[[], float] = time.time,
        pdf_to_text: Callable[[bytes], tuple[str, dict]] | None = None,
        pdf_fields: Callable[[Any], dict] | None = None,
    ):
        self._client = client or httpx.AsyncClient(
            transport=bddk_transport(bddk_ssl_context()),
            headers={"User-Agent": USER_AGENT, "Accept-Language": "tr"},
            timeout=timeout,
            follow_redirects=True,
            # Yönlendirmenin her adımı istek atılmadan önce denetlenir (yalnız https ve bddk.org.tr).
            event_hooks={"request": [guard_request]},
        )
        self._last_refresh = float("-inf")
        self._cache = cache
        self._memory: dict[str, tuple[float, dict]] = {}
        self._docs: dict[str, tuple[float, dict]] = {}
        self._min_interval = min_interval
        self._last = 0.0
        self._lock = asyncio.Lock()
        self._clock = clock
        self._pdf_to_text = pdf_to_text
        self._pdf_fields = pdf_fields

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, url: str) -> httpx.Response:
        async with self._lock:  # tek istek, istekler arası en az min_interval
            wait = self._min_interval - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                response = await self._client.get(url)
            except (httpx.TransportError, ssl.SSLError) as exc:
                if _is_cert_error(exc):
                    raise BddkError("bddk_tls_chain_error", TLS_MESSAGE) from exc
                raise
            finally:
                self._last = time.monotonic()
        final = urlparse(str(response.url))
        if final.scheme != "https" or final.hostname not in ALLOWED_HOSTS:
            raise BddkError("bddk_http_error", "İstek başka bir adrese yönlendirildi; yanıt kullanılmadı.")
        if response.status_code >= 400:
            if response.status_code in (403, 429, 503) and "html" in response.headers.get("content-type", ""):
                if _CAPTCHA.search(response.text):
                    raise BddkError("human_verification_required", HUMAN_VERIFICATION_MESSAGE)
            raise BddkError("bddk_http_error", f"HTTP {response.status_code}")
        return response

    async def _category(self, kategori: str, refresh: bool = False) -> dict[str, Any]:
        key = f"bddk:list:v1:{kategori}"  # ayrıştırma mantığı değişirse sürümü artırın (eski önbellek atlanır)
        cached = None if refresh else await self._cache_get(key)
        if cached:
            return {**cached[0], "from_cache": True}
        response = await self._request(LIST_URLS[kategori])
        items = await asyncio.to_thread(parse_listing, response.text, kategori)
        value = {"items": items, "fetched_at": datetime.now(UTC).isoformat()}
        await self._cache_put(key, value)  # boş/yapı bozuk liste yukarıda hata verdiği için buraya gelmez
        return {**value, "from_cache": False}

    async def _all(self, kategori: str = "", refresh: bool = False) -> dict[str, Any]:
        wanted = [kategori] if kategori else list(LIST_URLS)
        items: list[dict[str, Any]] = []
        from_cache, fetched = True, []
        for name in wanted:
            part = await self._category(name, refresh)
            items.extend(part["items"])
            from_cache = from_cache and part["from_cache"]
            fetched.append(part["fetched_at"])
        items.sort(key=_sort_key, reverse=True)
        return {"items": items, "from_cache": from_cache, "fetched_at": min(fetched)}

    async def search(
        self,
        query: str = "",
        yil: Any = "",
        baslangic_tarihi: Any = "",
        bitis_tarihi: Any = "",
        kategori: str = "",
        page: int = 1,
    ) -> dict[str, Any]:
        if page < 1:
            raise ValueError("page 1 veya üzeri olmalı.")
        kategori = (kategori or "").strip().lower()
        if kategori and kategori not in LIST_URLS:
            raise ValueError("kategori 'resmi_gazete' veya 'yayimlanmayan' olmalı (boş: ikisi de).")
        query = re.sub(r"\s+", " ", (query or "").strip())
        start, end = date_window(yil, baslangic_tarihi, bitis_tarihi)
        collected = await self._all(kategori)
        items = collected["items"]
        listed = len(items)
        terms = _terms(query)
        if terms:
            items = [i for i in items if _matches(i, terms)]
        undated = 0
        if start or end:
            kept = []
            for item in items:
                day = item["karar_tarihi"]
                if not day:
                    undated += 1
                elif (not start or day >= start) and (not end or day <= end):
                    kept.append(item)
            items = kept
        total = len(items)
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > total_pages:
            raise BddkError("page_not_found", f"Sayfa {page} yok; toplam {total} kayıt, {total_pages} sayfa.")
        notes = []
        if not total:
            notes.append("Bu ölçütlerle kayıt bulunamadı (kaynak: bddk.org.tr Kurul Kararları listeleri).")
        if undated:
            notes.append(
                f"{undated} kaydın başlığında karar tarihi yok; tarih/yıl filtresi bunları dışarıda bıraktı. "
                "Filtresiz aramada görünürler."
            )
        out = {
            "kurum": "bddk",
            "results": items[(page - 1) * PAGE_SIZE : page * PAGE_SIZE],
            "total_records": total,
            "listed_records": listed,
            "page": page,
            "page_size": PAGE_SIZE,
            "total_pages": total_pages,
            "has_more": page < total_pages,
            "source_url": LIST_URLS[kategori] if kategori else LIST_URLS["resmi_gazete"],
            "from_cache": collected["from_cache"],
            "fetched_at": collected["fetched_at"],
            "source_note": SOURCE_NOTE,
        }
        if not kategori:
            out["source_urls"] = list(LIST_URLS.values())
        if notes:
            out["note"] = " ".join(notes)
        return out

    def _convert(self, data: bytes) -> tuple[str, dict]:
        if self._pdf_to_text is not None:
            return self._pdf_to_text(data)
        import bedesten_client  # vendor/mevzuat-mcp (sys.path server.py'de eklenir)

        return bedesten_client._pdf_to_text(data)

    def _fields(self, info: dict) -> dict:
        if self._pdf_fields is not None:
            return self._pdf_fields(SimpleNamespace(**info))
        from .institution_meta import _pdf_fields  # 0.4.6 hattının ocr/ocr_warning/pdf_incomplete alanları

        return _pdf_fields(SimpleNamespace(**info))

    async def _pdf_text(self, url: str, doc_id: str, ek: int = 1) -> dict[str, Any]:
        # Sayfa 2, 3... istekleri PDF'i yeniden indirmesin: kısa ömürlü bellek önbelleği. Kalıcı önbellek
        # vendor PDF_TEXT_CACHE'tir (source_documents, PDF'in kendi sha256'sıyla); burada ikinci kopya yazılmaz.
        memo = f"{doc_id}#{ek}"
        hit = self._docs.get(memo)
        if hit and self._clock() - hit[0] < CACHE_TTL_S:
            return hit[1]
        extra, attachments = None, None
        if doc_id.startswith("d"):  # Detay sayfası: PDF "Ekler" listesinde
            page = await self._request(url)
            number = doc_id[1:]
            links = await asyncio.to_thread(_attachment_links, page.text, number)
            if not links:
                raise BddkError("bddk_layout_changed", f"Detay sayfasında ek (PDF) bağlantısı bulunamadı ({doc_id}).")
            if ek > len(links):
                raise BddkError("page_not_found", f"Detay sayfasında {len(links)} ek var; istenen ek {ek} yok.")
            attachments = [BASE + link for link in links]
            url = attachments[ek - 1]
            if len(links) > 1:
                extra = (
                    f"Detay sayfasında {len(links)} ek var; {ek}. ek okundu. Kurul kararı başka bir ekte olabilir: "
                    "diğerleri için ek=2, 3... verin (ekler listesi çıktıda)."
                )
        elif ek != 1:
            raise ValueError("ek yalnız Detay sayfalı (d önekli) kayıtlarda kullanılır.")
        response = await self._request(url)
        data = response.content
        content_type = response.headers.get("content-type", "").lower()
        if "application/pdf" not in content_type or not data.startswith(b"%PDF"):
            raise BddkError(
                "not_a_pdf",
                f"{doc_id} kimlikli adres PDF vermedi (içerik türü: {content_type or 'yok'}); belge yok veya yanlış kimlik olabilir.",
            )
        if len(data) > MAX_PDF_BYTES:
            raise BddkError("pdf_too_large", "PDF beklenenden büyük; okunmadı.")
        try:
            text, info = await asyncio.to_thread(self._convert, data)  # önbellek: vendor PDF_TEXT_CACHE (source_documents)
        except ValueError as exc:  # PdfTextUnavailable: metin katmanı yok ve OCR kurulu değil
            raise BddkError("pdf_text_unavailable", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - bozuk PDF (pdfium) veri olarak bildirilir
            raise BddkError("pdf_unreadable", f"PDF okunamadı: {type(exc).__name__}") from exc
        if not text.strip():
            raise BddkError("empty_document", "Karar metni boş döndü.")
        # BDDK PDF'lerinin yazı tipi eşlemesi "İ"yi "Đ" (U+0110) olarak verir; Türkçede Đ geçmez.
        text = text.replace("\u0110", "İ")
        value = {
            "text": text,
            "info": info,
            "pdf_sha256": hashlib.sha256(data).hexdigest(),
            "pdf_url": url,
            "extra": extra,
            "attachments": attachments,
        }
        if len(self._docs) >= 20:
            self._docs.pop(next(iter(self._docs)))
        self._docs[memo] = (self._clock(), value)
        return value

    async def _lookup(self, doc_id: str) -> dict[str, Any]:
        """Kimlik BDDK'nın Kurul Kararları listelerinde olmalı (DokumanGetir başka mevzuat PDF'lerini de verir)."""
        for refresh in (False, True):  # önbellekte yoksa yeni yayımlanmış olabilir: bir kez canlı yenile
            if refresh:
                if self._clock() - self._last_refresh < REFRESH_MIN_S:
                    break  # yakın zamanda yenilendi: yanlış kimlikle tekrar tekrar site yorulmaz
                self._last_refresh = self._clock()
            collected = await self._all(refresh=refresh)
            found = next((i for i in collected["items"] if i["id"] == doc_id), None)
            if found or not collected["from_cache"]:
                break
        if found is None:
            raise BddkError(
                "not_a_kurul_karari",
                f"{doc_id} kimlikli belge BDDK Kurul Kararları listelerinde yok; başka bir mevzuat belgesi olabilir, "
                "bu araç yalnız Kurul Kararlarını getirir.",
            )
        return found

    async def get_document(
        self, url: str = "", doc_id: Any = "", page_number: int = 1, ek: int = 1
    ) -> dict[str, Any]:
        if page_number < 1:
            raise ValueError("page_number 1 veya üzeri olmalı.")
        if ek < 1:
            raise ValueError("ek 1 veya üzeri olmalı.")
        url, wanted = normalize_target(url, doc_id)
        meta = await self._lookup(wanted)  # yanlış belge koruması: PDF'i indirmeden önce
        doc = await self._pdf_text(url, wanted, ek)
        head = f"# {meta['baslik']}\n\n"
        markdown = (head + doc["text"]).strip()
        total = max(1, (len(markdown) + PAGE_CHARS - 1) // PAGE_CHARS)
        if page_number > total:
            raise BddkError("page_not_found", f"Belge {total} sayfa; istenen sayfa yok.")
        start = (page_number - 1) * PAGE_CHARS
        out = {
            "kurum": "bddk",
            "id": wanted,
            **{k: meta[k] for k in ("baslik", "karar_tarihi", "karar_sayisi", "kategori") if meta.get(k)},
            "markdown_content": markdown[start : start + PAGE_CHARS],
            "page_number": page_number,
            "total_pages": total,
            "is_paginated": total > 1,
            "total_characters": len(markdown),
            "sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            "pdf_sha256": doc["pdf_sha256"],
            "source_url": doc["pdf_url"],
            "source_note": "bddk.org.tr Kurul Kararı PDF belgesi; metin PDF'ten çıkarılmıştır.",
            **self._fields(doc["info"]),
        }
        if doc.get("attachments"):
            out["ek"] = ek
            out["ekler"] = doc["attachments"]
        if doc.get("extra"):
            out["note"] = doc["extra"]
            out["incomplete"] = True  # birden çok ekten yalnız biri okundu
        return out


def register_bddk(app, client_factory: Callable[[], BddkKurulClient] | None = None, cache=None) -> None:
    """Gizli iç araçlar: kurum_karari_ara/getir 'bddk' için bunları çağırır."""
    factory = client_factory or (lambda: BddkKurulClient(cache=cache))
    holder: dict[str, BddkKurulClient] = {}

    def client() -> BddkKurulClient:
        if "c" not in holder:
            holder["c"] = factory()
        return holder["c"]

    def failure(exc: Exception) -> dict[str, Any]:
        if isinstance(exc, BddkError):
            return {"error": exc.code, "error_message": exc.message}
        if isinstance(exc, ValueError):
            return {"error": "invalid_argument", "error_message": str(exc)}
        if _is_cert_error(exc):
            return {"error": "bddk_tls_chain_error", "error_message": TLS_MESSAGE}
        if isinstance(exc, (httpx.HTTPError, OSError, ssl.SSLError)):
            return {"error": "bddk_unreachable", "error_message": type(exc).__name__}
        raise exc

    @app.tool(
        name="search_bddk_kurul_decisions",
        description=(
            "BDDK Kurul Kararları (bddk.org.tr): kararların başlık/künye listesi. keywords başlıkta aranır "
            "(boşsa liste yeniden eskiye döner). yil veya baslangic_tarihi/bitis_tarihi karar tarihine göre süzer; "
            "kategori: resmi_gazete | yayimlanmayan. Metin için get aracını kullanın."
        ),
    )
    async def search_bddk_kurul_decisions(
        keywords: str = "",
        yil: int | str = "",
        baslangic_tarihi: str = "",
        bitis_tarihi: str = "",
        kategori: str = "",
        page: int = 1,
    ) -> dict:
        try:
            return await client().search(keywords, yil, baslangic_tarihi, bitis_tarihi, kategori, page)
        except (BddkError, ValueError, httpx.HTTPError, OSError) as exc:
            return failure(exc)

    @app.tool(
        name="get_bddk_kurul_document_markdown",
        description=(
            "BDDK Kurul Kararı PDF'inin tam metni. Arama sonucundaki id veya url verin; uzun metinde "
            "page_number artırın. Taranmış sayfalarda OCR kullanılır (ocr_warning'i okuyun)."
        ),
    )
    async def get_bddk_kurul_document_markdown(
        id: int | str = "", url: str = "", page_number: int = 1, ek: int = 1
    ) -> dict:
        try:
            return await client().get_document(url, id, page_number, ek)
        except (BddkError, ValueError, httpx.HTTPError, OSError) as exc:
            return failure(exc)
