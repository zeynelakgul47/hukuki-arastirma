"""Kişisel Verileri Koruma Kurulu karar özetleri: kvkk.gov.tr'nin herkese açık sayfaları.

Vendor'ın KVKK aracı ücretli bir arama servisine (Brave) bağlıydı ve 401 veriyordu. Burada
resmi sitenin herkese açık sayfalarını bir ziyaretçi gibi okuruz: tarayıcı taklidi yok, dürüst
User-Agent, tek eşzamanlı istek ve istekler arası en az 1 sn. Sertifika doğrulaması açıktır.

- Anahtar kelimeli arama: sitenin kendi "Kararlarda Arama" sayfası (/search-decision, tam metin).
- Anahtar kelimesiz arama: "Kurul Karar Özetleri" liste sayfaları (/Icerik/5406/...?page=N).
- Liste/arama sonuçları 24 saat önbelleklenir; her arama siteyi yeniden gezmez.
- Karar sayfasında insan doğrulaması (captcha) çıkarsa aşılmaz: ``human_verification_required``.
- Sayfa yapısı beklenenden farklıysa yanlış sonuç uydurmak yerine ``kvkk_layout_changed`` döner;
  gerçek boş sonuç ("Toplam: 0 sonuç") ayrıdır.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
import sqlite3
import ssl
import time
from datetime import date, datetime, UTC
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urljoin, urlparse
from zoneinfo import ZoneInfo

import certifi
import httpx
from bs4 import BeautifulSoup

BASE = "https://www.kvkk.gov.tr"
SECTION_ID = 5406
LIST_URL = f"{BASE}/Icerik/{SECTION_ID}/kurul-karar-ozetleri"
SEARCH_URL = f"{BASE}/search-decision"
USER_AGENT = "MVE-hukuki-arastirma/0.4 (kisisel hukuk arastirmasi; herkese acik KVKK kurul karar ozetleri)"
PAGE_CHARS = 12000
PAGE_SIZE = 10
MIN_INTERVAL_S = 1.0
CACHE_TTL_S = 24 * 3600
MAX_SEARCH_PAGES = 25  # sitenin arama sayfası 8 sonuç verir: en çok ~200 sonuç
MAX_LIST_PAGES = 80  # liste yaklaşık 36 sayfa; sınırsız gezmeyi önler
MEMORY_CACHE_MAX = 200
# Upstream.call 120 sn'de keser; ilerleme kaybolmasın diye bu süreden sonra okunan kısım "partial" döner.
SOFT_BUDGET_S = 90.0
CERT_DIR = Path(__file__).resolve().parent / "certs"
# kvkk.gov.tr sunucusu ara sertifikayı göndermiyor (17.11.2026 yeni sertifikadan beri): parmak izi sabit ara sertifika.
CERT_FILE = CERT_DIR / "globalsign-gcc-r46-ov-tls-ca-2025.pem"
CERT_SHA256 = "D160E2DE4E56CB10B66C1CB0ADCB79CF93C78DCD9DB30C2018220262C04063F9"
PINNED_CERTS = {CERT_FILE.name: CERT_SHA256}
SOURCE_NOTE = "kvkk.gov.tr Kurul Karar Özeti sayfaları; resmi karar metninin özetleridir, kararın tamamı değildir."

HUMAN_VERIFICATION_MESSAGE = (
    "KVKK sitesi insan doğrulaması (captcha) istiyor. Doğrulama otomatik aşılmaz; "
    "kararları resmi sayfadan tarayıcıyla açabilirsiniz: " + LIST_URL
)
_CAPTCHA = re.compile(
    r"captcha|cf-challenge|just a moment|turnstile|robot olmad|insan doğrulama", re.IGNORECASE
)


class KvkkError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


ALLOWED_HOSTS = ("www.kvkk.gov.tr", "kvkk.gov.tr")


async def guard_request(request: httpx.Request) -> None:
    """Her istek (yönlendirme adımları dahil) gönderilmeden önce: yalnız https ve kvkk.gov.tr."""
    if request.url.scheme != "https" or request.url.host not in ALLOWED_HOSTS:
        raise KvkkError("kvkk_http_error", "KVKK dışı veya şifresiz (http) adrese istek engellendi.")


def _text(node) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip() if node else ""


def _to_markdown(fragment: str) -> str:
    from shared_markitdown import get_markitdown  # vendor/yargi-mcp (sys.path server.py'de eklenir)

    result = get_markitdown().convert_stream(io.BytesIO(fragment.encode("utf-8")), file_extension=".html")
    return (result.text_content or "").strip()


def _tr_date(day: str, month: str, year: str) -> str | None:
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def title_kunye(title: str) -> tuple[str | None, str | None]:
    """Başlıktaki "... Kurulunun 26/12/2024 tarihli ve 2024/2196 sayılı Karar Özeti" -> (ISO tarih, karar no)."""
    # Künye her zaman başlığın SONUNDA; konu kısmında başka tarih/numara geçebilir ("2016/679 sayılı ...").
    whens = re.findall(r"(\d{1,2})[/.](\d{1,2})[/.](\d{4})\s+tarih", title, re.IGNORECASE)
    numbers = re.findall(r"(\d{4}/\d+)\s+say[ıi]l[ıi]", title, re.IGNORECASE)
    return (_tr_date(*whens[-1]) if whens else None), (numbers[-1] if numbers else None)


def _page_number(href: str) -> int | None:
    match = re.search(r"[?&]page=(\d+)", href or "")
    return int(match.group(1)) if match else None


def check_captcha(html: str) -> None:
    if _CAPTCHA.search(html):
        raise KvkkError("human_verification_required", HUMAN_VERIFICATION_MESSAGE)


def parse_listing(html: str, *, search: bool) -> dict[str, Any]:
    """Liste veya arama sayfası -> {items, current_page, last_page, total}.

    Gerçek boş sonuç yalnız arama sayfasında ve "Toplam: 0" yazıyorsa kabul edilir; kalıp
    bulunamıyorsa veya toplam > 0 iken satır okunamıyorsa ``kvkk_layout_changed``.
    """
    soup = BeautifulSoup(html, "html.parser")
    section = soup.find("section", class_="members")
    if section is None:
        check_captcha(html)
        raise KvkkError("kvkk_layout_changed", "Karar listesi bölümü (members) bulunamadı.")
    total = None
    if search:
        header = soup.find(class_="search__title")
        match = re.search(r"Toplam:\s*(\d[\d.]*)", _text(header)) if header else None
        if match is None:
            raise KvkkError("kvkk_layout_changed", "Arama sonucu toplamı (Toplam: N) bulunamadı.")
        total = int(match.group(1).replace(".", ""))
    items: list[dict[str, Any]] = []
    for node in section.find_all("div", class_="members__item"):
        heading = node.find("h2")
        link = node.find("a", href=re.compile(r"/Icerik/\d+/"))
        if heading is None or link is None:
            raise KvkkError("kvkk_layout_changed", "Liste öğesinde başlık veya bağlantı bulunamadı.")
        url = urljoin(BASE + "/", link["href"].strip())
        title = _text(heading)
        tarih, no = title_kunye(title)
        items.append(
            {
                "icerik_id": int(re.search(r"/Icerik/(\d+)/", url).group(1)),
                "baslik": title,
                "karar_tarihi": tarih,
                "karar_no": no,
                "url": url,
            }
        )
    if not items and (total is None or total > 0):
        raise KvkkError("kvkk_layout_changed", "Liste öğeleri okunamadı.")
    current, last = 1, 1
    pagination = section.find("ul", class_="pagination")
    if pagination is not None:
        for entry in pagination.find_all("li", class_="page-item"):
            anchor = entry.find("a")
            number = _page_number(anchor.get("href", "")) if anchor else None
            if number:
                last = max(last, number)
            if "active" in entry.get("class", []) and _text(entry).isdigit():
                current = int(_text(entry))
    return {"items": items, "current_page": current, "last_page": last, "total": total}


def parse_decision(html: str, wanted_id: int) -> dict[str, Any]:
    """Karar sayfası -> künye alanları + gövde HTML'si. Captcha açık hata verir, aşılmaz."""
    soup = BeautifulSoup(html, "html.parser")
    article = soup.find(class_="news__detail-article")
    if article is None:
        check_captcha(html)
        raise KvkkError("kvkk_layout_changed", "Karar içerik alanı (news__detail-article) bulunamadı.")
    crumbs = soup.find("ol", class_="breadcrumb")
    if crumbs is None or crumbs.find("a", href=re.compile(rf"/Icerik/{SECTION_ID}/")) is None:
        raise KvkkError(
            "not_a_decision_summary",
            f"Bu sayfa 'Kurul Karar Özetleri' bölümünden değil (içerik {wanted_id}).",
        )
    for tag in article(["script", "style"]):
        tag.decompose()
    heading = article.find(class_="news__detail-article-title")
    title = _text(heading)
    if not title:
        raise KvkkError("kvkk_layout_changed", "Karar başlığı bulunamadı.")
    heading.decompose()
    published = ""
    label = soup.find("span", class_="title", string=re.compile("Yayınlanma Tarihi"))
    if label is not None and label.find_next_sibling("span") is not None:
        published = _text(label.find_next_sibling("span"))
    fields: dict[str, str] = {}
    table = article.find("table")
    if table is not None:
        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) >= 2:
                fields[_text(cells[0]).rstrip(":").strip()] = _text(cells[-1])
    karar_tarihi_metin = fields.get("Karar Tarihi", "")
    title_date, title_no = title_kunye(title)
    parsed = re.fullmatch(r"(\d{1,2})[/.](\d{1,2})[/.](\d{4})", karar_tarihi_metin)
    return {
        "baslik": title,
        "yayin_tarihi": published,
        "karar_tarihi": (_tr_date(*parsed.groups()) if parsed else None) or title_date,
        "karar_tarihi_metin": karar_tarihi_metin,
        "karar_no": fields.get("Karar No") or title_no or "",
        "konu_ozeti": fields.get("Konu Özeti", ""),
        "body_html": "".join(str(child) for child in article.contents),
    }


def _bound(value: Any, name: str) -> str | None:
    value = str(value or "").strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()  # noqa: DTZ007
        except ValueError:
            continue
    raise ValueError(f"{name} biçimi geçersiz: {value!r} (YYYY-AA-GG veya GG.AA.YYYY).")


def date_window(yil: Any, baslangic: Any, bitis: Any) -> tuple[str | None, str | None]:
    start, end = _bound(baslangic, "baslangic_tarihi"), _bound(bitis, "bitis_tarihi")
    year = str(yil if yil is not None else "").strip()
    if year:
        if not (year.isdigit() and 2000 <= int(year) <= datetime.now(ZoneInfo("Europe/Istanbul")).year):
            raise ValueError("yil 2000 ile bu yıl arasında olmalı.")
        start = max(filter(None, [start, f"{year}-01-01"]))
        end = min(filter(None, [end, f"{year}-12-31"]))
    if start and end and start > end:
        raise ValueError("baslangic_tarihi bitis_tarihinden sonra olamaz.")
    return start, end


def normalize_url(url: str) -> tuple[str, int]:
    """Karar sayfası adresini doğrular: yalnız https://www.kvkk.gov.tr/Icerik/{id}/{slug}."""
    parsed = urlparse((url or "").strip())
    match = re.fullmatch(r"/Icerik/(\d+)/[^/]+", parsed.path)
    if parsed.scheme != "https" or parsed.hostname not in ("www.kvkk.gov.tr", "kvkk.gov.tr") or not match:
        raise ValueError("url https://www.kvkk.gov.tr/Icerik/{id}/{ad} biçiminde olmalı.")
    return f"{BASE}{parsed.path}", int(match.group(1))


def kvkk_ssl_context(cert_file: Path | None = None) -> ssl.SSLContext:
    """Sistem + certifi güven kümesi + parmak izi doğrulanmış ara sertifika. CERT_REQUIRED ve host adı denetimi açık kalır.

    Parmak izi tutmayan dosya yüklenmez; dosya yoksa/bozuksa ara sertifikasız (eski) bağlama düşülmez, hata verilir.
    """
    pins = {Path(cert_file): CERT_SHA256} if cert_file else {CERT_DIR / name: sha for name, sha in PINNED_CERTS.items()}
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=certifi.where())
    for path, expected in pins.items():
        try:
            der = ssl.PEM_cert_to_DER_cert(Path(path).read_text(encoding="ascii"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"kvkk_cert_missing: ara sertifika okunamadı: {Path(path).name}") from exc
        if hashlib.sha256(der).hexdigest().upper() != expected:
            raise ValueError("kvkk_cert_invalid: ara sertifika parmak izi beklenenle eşleşmiyor.")
        context.load_verify_locations(cafile=str(path))
    return context


class KvkkKurulClient:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        cache=None,
        timeout: float = 30.0,
        min_interval: float = MIN_INTERVAL_S,
        to_markdown: Callable[[str], str] = _to_markdown,
        clock: Callable[[], float] = time.time,
    ):
        self._client = client or httpx.AsyncClient(
            verify=kvkk_ssl_context(),
            headers={"User-Agent": USER_AGENT, "Accept-Language": "tr"},
            timeout=timeout,
            follow_redirects=True,
            # Yönlendirmenin her adımı istek atılmadan önce denetlenir (yalnız https ve kvkk.gov.tr).
            event_hooks={"request": [guard_request]},
        )
        self._cache = cache  # source_document(key, value=None) sağlayan nesne (IctihatCache)
        self._memory: dict[str, tuple[float, dict]] = {}
        self._min_interval = min_interval
        self._last = 0.0
        self._lock = asyncio.Lock()
        self._to_markdown = to_markdown
        self._clock = clock

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        async with self._lock:  # tek istek, istekler arası en az min_interval
            wait = self._min_interval - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                response = await self._client.get(url, params=params)
            finally:
                self._last = time.monotonic()
        final_url = response.url
        if final_url.scheme != "https" or final_url.host not in ALLOWED_HOSTS:
            raise KvkkError("kvkk_http_error", "İstek başka bir adrese yönlendirildi; yanıt kullanılmadı.")
        if response.status_code >= 400:
            if response.status_code in (403, 429, 503):
                check_captcha(response.text)
            raise KvkkError("kvkk_http_error", f"HTTP {response.status_code}")
        return response

    # -- önbellek (24 saat): önce bellek, sonra mevcut SQLite source_documents ------------------
    async def _cache_get(self, key: str) -> tuple[dict, str] | None:
        hit = self._memory.get(key)
        if hit and self._clock() - hit[0] < CACHE_TTL_S:
            return hit[1], hit[1]["fetched_at"]
        self._memory.pop(key, None)  # süresi dolan kayıt bellekte birikmesin
        if self._cache is None:
            return None
        try:
            row = await asyncio.to_thread(self._cache.source_document, key)
        except (sqlite3.Error, OSError):
            return None
        if not row:
            return None
        try:
            age = (datetime.now(UTC) - datetime.fromisoformat(row["fetched_at"])).total_seconds()
        except ValueError:
            return None
        if age >= CACHE_TTL_S:
            return None
        self._memory[key] = (self._clock() - age, row["data"])
        return row["data"], row["fetched_at"]

    async def _cache_put(self, key: str, value: dict) -> None:
        if len(self._memory) >= MEMORY_CACHE_MAX:
            self._memory.pop(next(iter(self._memory)))  # en eski kaydı at
        self._memory[key] = (self._clock(), value)
        if self._cache is not None:
            try:
                await asyncio.to_thread(self._cache.source_document, key, value)
            except (sqlite3.Error, OSError):
                pass  # önbellek yazılamazsa sonuç yine de döner

    async def _listing_page(self, query: str, page: int) -> dict[str, Any]:
        # Her sayfa ayrı önbelleklenir: zaman aşımıyla kesilen gezme kaldığı yerden sürer.
        key = f"kvkk:lp:{hashlib.sha256(query.casefold().encode()).hexdigest()[:24]}:{page}"
        cached = await self._cache_get(key)
        if cached:
            return cached[0]
        if query:
            response = await self._request(SEARCH_URL, {"parent": SECTION_ID, "q": query, "page": page})
        else:
            response = await self._request(LIST_URL, {"page": page})
        try:
            parsed = await asyncio.to_thread(parse_listing, response.text, search=bool(query))
        except KvkkError as exc:
            if exc.code != "kvkk_layout_changed" or page == 1:
                raise
            # Aralık dışı sayfa site tarafında boş/bozuk görünebilir: 1. sayfa sağlamsa sayfa yoktur, düzen bozulmamıştır.
            first = await self._listing_page(query, 1)
            if page <= first["last_page"]:
                raise  # sayfa var görünüyor ama okunamıyor: gerçek yerleşim sorunu, gizlenmez
            raise KvkkError("page_not_found", f"Sayfa {page} yok; en son sayfa {first['last_page']}.") from exc
        if parsed["items"] and parsed["current_page"] != page:
            raise KvkkError("page_not_found", f"Sayfa {page} yok; en son sayfa {parsed['last_page']}.")
        if parsed["items"] or query:  # boş liste sayfası (yapı sorunu) önbelleğe yazılmaz
            await self._cache_put(key, {**parsed, "fetched_at": datetime.now(UTC).isoformat()})
        return parsed

    async def _collect(self, query: str) -> dict[str, Any]:
        """Aramanın (veya tüm listenin) bütün sonuç satırları; 24 saat önbellekli."""
        key = "kvkk:search:" + hashlib.sha256(query.casefold().encode()).hexdigest()[:24] if query else "kvkk:list:all"
        cached = await self._cache_get(key)
        if cached:
            return {**cached[0], "from_cache": True}
        started = time.monotonic()
        first = await self._listing_page(query, 1)
        cap = MAX_SEARCH_PAGES if query else MAX_LIST_PAGES
        items = list(first["items"])
        partial = False
        for number in range(2, min(first["last_page"], cap) + 1):
            if time.monotonic() - started > SOFT_BUDGET_S:
                partial = True  # sayfalar önbellekte; aynı çağrı kaldığı yerden sürer
                break
            items.extend((await self._listing_page(query, number))["items"])
        seen: set[int] = set()
        unique = [i for i in items if not (i["icerik_id"] in seen or seen.add(i["icerik_id"]))]
        value = {
            "items": unique,
            "site_total": first["total"],
            "truncated": first["last_page"] > cap,
            "cap": cap,
            "partial": partial,
            "fetched_at": datetime.now(UTC).isoformat(),
        }
        if not partial and (unique or query):  # eksik gezmeyi ve boş listeyi (yapı sorunu) toplu önbelleğe yazma
            await self._cache_put(key, value)
        return {**value, "from_cache": False}

    async def search(
        self,
        query: str = "",
        yil: Any = "",
        baslangic_tarihi: Any = "",
        bitis_tarihi: Any = "",
        page: int = 1,
    ) -> dict[str, Any]:
        if page < 1:
            raise ValueError("page 1 veya üzeri olmalı.")
        query = re.sub(r"\s+", " ", (query or "").strip())
        start, end = date_window(yil, baslangic_tarihi, bitis_tarihi)
        base = {"kurum": "kvkk", "source_url": SEARCH_URL if query else LIST_URL}
        if not query and not (start or end):
            # Süzgeçsiz liste: sitenin kendi sayfalaması (tek istek), 24 saat önbellekli.
            key = f"kvkk:listpage:{page}"
            cached = await self._cache_get(key)
            if cached:
                data, fetched = cached[0], cached[1]
            else:
                parsed = await self._listing_page("", page)
                data = {"items": parsed["items"], "last_page": parsed["last_page"]}
                fetched = datetime.now(UTC).isoformat()
                await self._cache_put(key, {**data, "fetched_at": fetched})
            return {
                **base,
                "results": data["items"],
                "page": page,
                "page_size": PAGE_SIZE,
                "total_pages": data["last_page"],
                "has_more": page < data["last_page"],
                "from_cache": bool(cached),
                "fetched_at": fetched,
                "source_note": SOURCE_NOTE,
                "note": "Anahtar kelime vermeden sitenin 'Kurul Karar Özetleri' listesi (yeniden eskiye) döner.",
            }
        collected = await self._collect(query)
        items = collected["items"]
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
            raise KvkkError("page_not_found", f"Sayfa {page} yok; toplam {total} kayıt, {total_pages} sayfa.")
        notes = []
        if not total:
            notes.append("Bu ölçütlerle kayıt bulunamadı (kaynak: kvkk.gov.tr Kurul Karar Özetleri).")
        if undated:
            notes.append(
                f"{undated} kaydın başlığında karar tarihi yok; tarih/yıl filtresi bunları dışarıda bıraktı. "
                "Filtresiz aramada görünürler."
            )
        if collected["truncated"]:
            notes.append(
                f"Site {collected.get('site_total')} sonuç bildirdi; yalnız ilk {collected.get('cap', MAX_SEARCH_PAGES)} "
                "sayfa okundu, liste eksik. Sorguyu daraltın."
            )
        if collected.get("partial"):
            notes.append(
                "Süre sınırı nedeniyle sonuçların yalnız bir bölümü okundu (liste eksik). Aynı çağrıyı yineleyin; "
                "okunan sayfalar önbellekte olduğundan kalan kısım okunur."
            )
        if query and len(query.split()) > 1 and not total:
            notes.append("Sitenin araması çok kelimede sıkı eşleştirir; tek veya daha kısa terim deneyin.")
        out = {
            **base,
            "results": items[(page - 1) * PAGE_SIZE : page * PAGE_SIZE],
            "total_records": total,
            "page": page,
            "page_size": PAGE_SIZE,
            "total_pages": total_pages,
            "has_more": page < total_pages,
            "from_cache": collected["from_cache"],
            "fetched_at": collected["fetched_at"],
            "source_note": SOURCE_NOTE,
        }
        if collected["truncated"] or collected.get("partial"):
            out["incomplete"] = True
            out["site_total"] = collected.get("site_total")
        if notes:
            out["note"] = " ".join(notes)
        return out

    async def get_document(self, url: str = "", icerik_id: Any = "", page_number: int = 1) -> dict[str, Any]:
        if page_number < 1:
            raise ValueError("page_number 1 veya üzeri olmalı.")
        url, wanted = (url or "").strip(), str(icerik_id or "").strip()
        if not url and not wanted:
            raise ValueError("url veya icerik_id gerekli (arama sonucundaki değerler).")
        if url:
            url, wanted_id = normalize_url(url)
        else:
            if not wanted.isdigit():
                raise ValueError("icerik_id sayısal olmalı.")
            wanted_id = int(wanted)
            # Site adresi için ad (slug) gerektirir; kimlikten adres liste önbelleğinden bulunur.
            collected = await self._collect("")
            row = next((i for i in collected["items"] if i["icerik_id"] == wanted_id), None)
            if row is None and (collected.get("partial") or collected.get("truncated")):
                # Liste süre/sayfa sınırıyla yarım okundu: "yok" demek doğru olmaz.
                raise KvkkError(
                    "list_partial",
                    f"{wanted_id} kimlikli karar özeti için karar listesi yarım okundu (süre/sayfa sınırı); "
                    "bu yüzden bulunamadı denemez. Aynı çağrıyı yineleyin (okunan sayfalar önbellekte) "
                    "veya arama sonucundaki url ile getirin.",
                )
            if row is None:
                raise KvkkError(
                    "not_found",
                    f"{wanted_id} kimlikli karar özeti (24 saatlik) listede bulunamadı; yeni yayımlandıysa "
                    "arama sonucundaki url ile deneyin.",
                )
            url = row["url"]
        response = await self._request(url)
        final = urlparse(str(response.url))
        if unquote(final.path).rstrip("/").lower() != unquote(urlparse(url).path).rstrip("/").lower():
            # Site, var olmayan/yanlış adresleri ana sayfaya yönlendirir; başka belge verilmez.
            raise KvkkError("not_found", f"{url} adresinde karar özeti yok (yönlendirildi: {final.path or '/'}).")
        info = await asyncio.to_thread(parse_decision, response.text, wanted_id)
        body = await asyncio.to_thread(self._to_markdown, info.pop("body_html"))
        if not body.strip():
            raise KvkkError("empty_document", "Karar metni boş döndü.")
        head = f"# {info['baslik']}"
        if info["yayin_tarihi"]:
            head += f"\n\nYayınlanma Tarihi: {info['yayin_tarihi']}"
        markdown = f"{head}\n\n{body}".strip()
        total = max(1, (len(markdown) + PAGE_CHARS - 1) // PAGE_CHARS)
        if page_number > total:
            raise KvkkError("page_not_found", f"Belge {total} sayfa; istenen sayfa yok.")
        start = (page_number - 1) * PAGE_CHARS
        return {
            "kurum": "kvkk",
            "icerik_id": wanted_id,
            **{k: v for k, v in info.items() if v},
            "markdown_content": markdown[start : start + PAGE_CHARS],
            "page_number": page_number,
            "total_pages": total,
            "is_paginated": total > 1,
            "total_characters": len(markdown),
            "sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            "source_url": url,
            "source_note": "kvkk.gov.tr Kurul Karar Özeti sayfası; resmi karar metninin özetidir, karar tamamı değildir.",
        }


def register_kvkk(app, client_factory: Callable[[], KvkkKurulClient] | None = None, cache=None) -> None:
    """Gizli iç araçlar: kurum_karari_ara/getir 'kvkk' için bunları çağırır."""
    factory = client_factory or (lambda: KvkkKurulClient(cache=cache))
    holder: dict[str, KvkkKurulClient] = {}

    def client() -> KvkkKurulClient:
        if "c" not in holder:
            holder["c"] = factory()
        return holder["c"]

    def failure(exc: Exception) -> dict[str, Any]:
        if isinstance(exc, KvkkError):
            return {"error": exc.code, "error_message": exc.message}
        if isinstance(exc, ValueError):
            return {"error": "invalid_argument", "error_message": str(exc)}
        if isinstance(exc, (httpx.HTTPError, OSError, ssl.SSLError)):
            return {"error": "kvkk_unreachable", "error_message": type(exc).__name__}
        raise exc

    @app.tool(
        name="search_kvkk_kurul_decisions",
        description=(
            "KVKK Kurul Karar Özetleri (kvkk.gov.tr). keywords: sitenin tam metin araması (kısa terimler); "
            "boşsa liste yeniden eskiye döner. yil veya baslangic_tarihi/bitis_tarihi başlıktaki karar tarihine göre süzer."
        ),
    )
    async def search_kvkk_kurul_decisions(
        keywords: str = "",
        yil: int | str = "",
        baslangic_tarihi: str = "",
        bitis_tarihi: str = "",
        page: int = 1,
    ) -> dict:
        try:
            return await client().search(keywords, yil, baslangic_tarihi, bitis_tarihi, page)
        except (KvkkError, ValueError, httpx.HTTPError, OSError) as exc:
            return failure(exc)

    @app.tool(
        name="get_kvkk_kurul_document_markdown",
        description="KVKK Kurul karar özetinin tam metni. Arama sonucundaki url veya icerik_id verin; uzun metinde page_number artırın.",
    )
    async def get_kvkk_kurul_document_markdown(
        url: str = "", icerik_id: int | str = "", page_number: int = 1
    ) -> dict:
        try:
            return await client().get_document(url, icerik_id, page_number)
        except (KvkkError, ValueError, httpx.HTTPError, OSError) as exc:
            return failure(exc)
