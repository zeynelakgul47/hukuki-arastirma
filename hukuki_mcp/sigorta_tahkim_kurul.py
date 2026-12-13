"""Sigorta Tahkim Komisyonu "Hakem Karar Dergisi": herkese açık dergi PDF'lerinden yerel karar indeksi.

Vendor'ın Sigorta Tahkim araçları ücretli bir arama servisine (Tavily) bağlıydı ve 401 veriyordu. Kurumun
herkese açık bir karar arama veritabanı yoktur (kararlar girişli ``sbm`` sisteminin arkasındadır). Herkese
açık tek derlem, üç ayda bir yayımlanan "Hakem Karar Dergisi" PDF'leridir: Komisyon'un TÜM kararları değil,
seçilmiş hakem ve itiraz hakem heyeti kararları. Bu modül o PDF'leri bir ziyaretçi gibi indirir (tarayıcı
taklidi yok, dürüst User-Agent, tek eşzamanlı istek, istekler arası en az 1 sn, TLS doğrulaması açık),
metne çevirir, kararlara böler ve yerel indekse (``Supplement``, ``source="sigorta_tahkim"``) yazar.

- Güncel sayı: ``/LinkBox/GetHomePageLinks`` ("Güncel Karar Dergisi" bağlantısı); ayrıca son bilinen sayıdan
  sonrakini en çok günde bir yoklar. Dosya adı ``karardrgs{N}.pdf``; 57-61 sayıları için düzeltilmiş
  (anonimleştirmesi tamamlanmış) ``revizekd{N}.pdf`` önce denenir; iki ad da 404 ise sayı ``unavailable`` (4. sayı).
- İndeks artımlıdır: her sayı bir kez ve tek işlemde (atomik) yazılır; arama en çok ``SOFT_BUDGET_S`` kadar
  indeksler ve ``incomplete`` döner, sonraki çağrı kaldığı yerden sürer. İndeks tamamsa arama ağa gitmez.
- Bölme: künye satırı ("15.06.2026 Tarih ve K-2026/343892 Sayılı Hakem Kararı" ve çeşitlemeleri). Parça
  metinlerinin toplamı sayı metnine eşittir (metin kaybı yok); künyesiz bölgeler ``dergi_ek`` olarak saklanır.
- Metin kısaltılmaz. Tek değişiklik: PDF'in satır sonu tire imi (U+FFFE, U+00AD) kaldırılır ("kurulu<U+FFFE>şuna"
  -> "kuruluşuna"); aksi halde sözcükler yarım kalır ve aranamaz.
- PDF metin önbelleği (vendor PDF_TEXT_CACHE) bu hat için kapalıdır: aynı metin yerel indekste zaten durur.
- Captcha/insan doğrulaması aşılmaz (``human_verification_required``); beklenmedik yapı için
  ``sigorta_tahkim_layout_changed``.
"""

from __future__ import annotations

import asyncio
import bisect
import contextvars
import hashlib
import json
import re
import shutil
import sqlite3
import ssl
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from .bddk_kurul import _is_cert_error
from .kvkk_kurul import _tr_date, date_window
from .query import compile_query, passages, tr_lower

BASE = "https://www.sigortatahkim.org"
HOME_LINKS_PATH = "/LinkBox/GetHomePageLinks"
HOME_LINKS_URL = BASE + HOME_LINKS_PATH
FILES_PATH = "/content/CmsFiles/"
ALLOWED_HOSTS = ("www.sigortatahkim.org", "sigortatahkim.org")
_PDF_NAME = re.compile(r"(karardrgs|revizekd)(\d{1,3})\.pdf")
USER_AGENT = (
    "MVE-hukuki-arastirma/0.4 (kisisel hukuk arastirmasi; herkese acik Sigorta Tahkim Hakem Karar Dergisi)"
)
SOURCE = "sigorta_tahkim"
ISSUE_SOURCE = "sigorta_tahkim_issue"  # sayı kayıtları (metinsiz); arama/getirme sonuçlarına karışmaz
COURT = "Sigorta Tahkim Komisyonu Hakem Karar Dergisi"
PAGE_CHARS = 12000
PAGE_SIZE = 10
MIN_INTERVAL_S = 1.0
SOFT_BUDGET_S = 90.0  # Upstream.call 120 sn'de keser; bu süreden sonra yeni sayı başlatılmaz (ilerleme saklıdır)
DISCOVERY_TTL_S = 24 * 3600  # yeni sayı yoklaması en çok günde bir
DISCOVERY_ERROR_TTL_S = 3600  # yoklama hatalıysa saatte bir yeniden dene (siteyi her çağrıda yormaz)
UNAVAILABLE_RECHECK_S = 7 * 24 * 3600  # 404 olan sayı (örn. 4) haftada bir yeniden yoklanır
FAILURE_RETRY_S = 24 * 3600  # PDF okunamayan sayı (OCR yok vb.) günde bir yeniden denenir
SEED_LATEST = 66  # keşif 11.10.2026: güncel sayı 66; GetHomePageLinks okunamazsa en az bu kadar sayı aranır
MAX_PROBE_AHEAD = 3
MAX_PDF_BYTES = 60 * 1024 * 1024
PARSER_VERSION = 2  # künye/içindekiler bölme mantığı sürümü; değişince eski sayılar "resplit gerekli" sayılır
REVISED_ISSUES = frozenset(range(57, 62))  # düzeltilmiş (anonimleştirmesi tamamlanmış) revizekd sürümü olan sayılar
SOURCE_NOTE = (
    "Hakem Karar Dergisi seçilmiş kararları içerir; Sigorta Tahkim Komisyonu'nun tüm kararları değildir. "
    "Metinler anonimleştirilmiştir (XXX)."
)
HUMAN_VERIFICATION_MESSAGE = (
    "Sigorta Tahkim sitesi insan doğrulaması (captcha) istiyor. Doğrulama otomatik aşılmaz; dergiyi "
    "resmi siteden tarayıcıyla açabilirsiniz: " + BASE
)
_CAPTCHA = re.compile(r"captcha|cf-challenge|just a moment|turnstile|robot olmad|insan doğrulama", re.IGNORECASE)

# Vendor PDF metin önbelleği bu indekslemede kullanılmaz (aynı metin yerel indekste zaten saklanır; ikinci kopya
# ~17 MB disk demektir). hukuki_mcp.server._PdfTextCache bu bayrağı okur; bayrak yalnız çağıran bağlamda geçerlidir.
NO_PDF_TEXT_CACHE: contextvars.ContextVar[bool] = contextvars.ContextVar("sigorta_tahkim_no_pdf_text_cache", default=False)


TLS_MESSAGE = "Sunucunun TLS sertifikası doğrulanamadı; doğrulama kapatılmaz. Site sertifikası değişmiş olabilir."


UNREADABLE_WARNING = "Bu bölümün bazı sayfalarında PDF metin katmanı yok (taranmış sayfa); o sayfaların metni eksiktir."
BUSY_MESSAGE = (
    "Başka bir süreç (ön ısıtma/yeniden bölme) Hakem Karar Dergisi indeksini güncelliyor; bu çağrıda indeksleme "
    "atlandı ve mevcut yerel indeks kullanıldı. Eksik sayılar varsa birkaç dakika sonra yineleyin."
)
BODY_UNREAD_WARNING = (
    "Bu bölümün bazı sayfalarında yalnız üst bilgi/başlık metni okunabildi; sayfa gövdesi görüntü olup okunamadı "
    "(OCR yok, başarısız ya da sayfa sınırı aşıldı). O sayfaların metni eksiktir; dergi PDF'ine bakın."
)


def _warning_for(unreadable: Any, body_unread: Any) -> str | None:
    texts = ([UNREADABLE_WARNING] if unreadable else []) + ([BODY_UNREAD_WARNING] if body_unread else [])
    return " ".join(texts) or None


def _ocr_limit() -> int | None:
    """Geçerli vendor OCR sayfa sınırı (ön ısıtma betiği yükseltir); alınamazsa None."""
    try:
        import bedesten_client

        return int(bedesten_client.OCR_MAX_PAGES)
    except Exception:  # noqa: BLE001
        return None


class SigortaTahkimError(Exception):
    def __init__(self, code: str, message: str = "", status: int | None = None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status


def pdf_name(issue: int, prefix: str = "karardrgs") -> str:
    return f"{prefix}{issue}.pdf"


def pdf_url(name: str) -> str:
    if not _PDF_NAME.fullmatch(name):
        raise ValueError("Geçersiz dergi dosya adı.")
    return BASE + FILES_PATH + name


def issue_candidates(issue: int) -> list[str]:
    """Denenecek dosya adları, sırayla.

    Düzeltilmiş (anonimleştirmesi tamamlanmış) sürümü olan 57-61. sayılarda YALNIZ revizekd denenir: orijinal
    karardrgs'te kişisel veri kaçakları (plaka, şirket adı, e-posta) vardır; revizekd yoksa sayı indekslenmez.
    """
    if issue in REVISED_ISSUES:
        return [pdf_name(issue, "revizekd")]
    return [pdf_name(issue, prefix) for prefix in ("karardrgs", "revizekd")]


async def guard_request(request: httpx.Request) -> None:
    """Her istek (yönlendirme adımları dahil) gönderilmeden önce: yalnız https, sigortatahkim.org ve izinli iki yol."""
    path = request.url.path
    allowed = path == HOME_LINKS_PATH or (
        path.startswith(FILES_PATH) and _PDF_NAME.fullmatch(path[len(FILES_PATH):]) is not None
    )
    if (
        request.url.scheme != "https"
        or request.url.host not in ALLOWED_HOSTS
        or request.method not in ("GET", "HEAD")
        or not allowed
    ):
        raise SigortaTahkimError("sigorta_tahkim_http_error", "İzin verilmeyen adrese istek engellendi.")


class _Fetched:
    """Okunmuş yanıt: durum, başlıklar, gövde (üst sınırlı)."""

    def __init__(self, status_code: int, headers: httpx.Headers, content: bytes, url: str):
        self.status_code, self.headers, self.content, self.url = status_code, headers, content, url

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


# -- keşif: GetHomePageLinks ------------------------------------------------------------------------------
def parse_home_links(body: str) -> dict[str, Any]:
    """GetHomePageLinks JSON'u -> {"latest": int, "dergi_url": ..., "bulten_url": ...}. Yapı bozuksa layout_changed."""
    try:
        data = json.loads(body.lstrip("﻿"))
    except ValueError:
        if _CAPTCHA.search(body):
            raise SigortaTahkimError("human_verification_required", HUMAN_VERIFICATION_MESSAGE) from None
        raise SigortaTahkimError(
            "sigorta_tahkim_layout_changed", "GetHomePageLinks JSON değil; site yapısı değişmiş olabilir."
        ) from None
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise SigortaTahkimError("sigorta_tahkim_layout_changed", "GetHomePageLinks beklenen liste biçiminde değil.")
    found: dict[str, Any] = {}
    for item in data:
        title, link = str(item.get("Title") or ""), str(item.get("Link") or "")
        if "karar dergisi" in tr_lower(title):
            match = re.fullmatch(re.escape(FILES_PATH) + r"(?:karardrgs|revizekd)(\d{1,3})\.pdf", link)
            if match:
                found["latest"] = max(found.get("latest", 0), int(match.group(1)))
                found["dergi_url"] = BASE + link
        elif "bülten" in tr_lower(title) and link.startswith(FILES_PATH):
            found["bulten_url"] = BASE + link
    if "latest" not in found:
        raise SigortaTahkimError(
            "sigorta_tahkim_layout_changed", "GetHomePageLinks içinde 'Güncel Karar Dergisi' bağlantısı bulunamadı."
        )
    return found


# -- metin hazırlama ve künye bölme (saf fonksiyonlar) ------------------------------------------------------
_W = r"[^\S\n]"
_BULLET = r"(?:(?:[xX•·*\-–—-]|\d{1,3}" + _W + r"*[.)])" + _W + r"*)?"
_DATE = r"(?P<d>\d{1,2})" + _W + r"*[./,]" + _W + r"*(?P<m>\d{1,2})" + _W + r"*[./,]?" + _W + r"*(?P<y>\d{4})"
_CONNECTOR = (  # "tarihveK-2012/425" gibi OCR bitişik yazımı da: ve, ardından K/rakam/ayraç geliyorsa bitişik olabilir
    _W + r"*(?:[Tt][Aa][Rr][İiIı][Hh](?:[Ll][İiIı])?" + _W + r"*)?(?:[Vv][Ee](?=[KkİI\d\s\-–—]))?" + _W + r"*[-–—]?" + _W + r"*"
)
_HAKEM = r"(?:HAKEM|[Hh]akem)k?(?:" + _W + r"*(?:HEYETİ|[Hh]eyeti)k?)?" + _W + r"*"  # OCR: bitişik yazım, fazladan k
_KARAR = r"(?:KARARI|[Kk]arar[ıi]?)"
# "Hakem Kararı", "Hakem Heyeti Kararı", "İtiraz Hakem Heyeti Kararı", "İtiraz Kararı" (en az biri: hakem ya da itiraz)
_TUR = (
    r"(?:(?:[İi]tiraz|İTİRAZ)" + _W + r"*(?:" + _HAKEM + r")?|(?:(?:UYUŞMAZLIK|Uyuşmazlık)" + _W + r"+)?" + _HAKEM + r")"
    + _KARAR
)
# Numara isteğe bağlıdır (bazı itiraz kararlarının künyesinde numara yok): önce numarasız dene (??), olmazsa numaralı.
_HEADING = re.compile(
    r"^" + _W + r"*" + _BULLET + _DATE + _CONNECTOR + r"(?:(?P<no>[^\n]{3,40}?)" + _W + r"*)??"
    r"(?:[Ss]s?ay[ıiIl]{1,3}" + _W + r"*)?(?:(?:KARAR|Karar)" + _W + r"+(?:NUMARALI|Numaralı)" + _W + r"+)?"
    + _TUR + r"(?![^\W\d_])(?P<rest>[^\n]*)$",
    re.M,
)
_PAGE_MARK = re.compile(r"^--- Sayfa (\d+)/(\d+) ---$", re.M)
_PAGE_HEAD = re.compile(r"^--- Sayfa \d+/\d+ ---\n(?:" + _W + r"*\d{1,3}" + _W + r"*\n+)?\s*\Z", re.M)
_PAGE_TOP = re.compile(r"^--- Sayfa \d+/\d+ ---\n(?:" + _W + r"*\d{1,3}" + _W + r"*\n+)?\s*\Z", re.M)  # satır sayfanın ilk öğesi
_TRAILING_PAGE = re.compile(r"\n--- Sayfa \d+/\d+ ---(?:\s*\n" + _W + r"*\d{1,3}" + _W + r"*)?\s*\Z")
_UNREADABLE = re.compile(r"\[Sayfa (\d+): metin okunamadı\]")
_SECTION = re.compile(_W + r"*[IVX]{1,4}" + _W + r"*\.")
_SOFT_HYPHEN = re.compile("\ufffe\r?\n?|\u00ad")  # pdfium satır sonu tire imi; sonrasındaki satır sonu da birleşir
_NO_NOISE = re.compile(r"(?i)\b(?:tarih(?:li)?|ve|say[ıi]l[ıi]|numaral[ıi]|karar|uyuşmazlık)\b")


def normalize_text(text: str) -> str:
    """PDF satır sonu tire imlerini (U+FFFE, U+00AD) kaldırır; başka hiçbir şeye dokunmaz."""
    return _SOFT_HYPHEN.sub("", text)


def normalize_karar_no(raw: str, *, itiraz: bool = False) -> str:
    """Künye numarasını karşılaştırılabilir biçime getirir: boşluksuz, tire tek tip, 'K.2011/259' -> 'K-2011/259'."""
    value = re.sub(r"\s+", "", raw or "").replace("–", "-").replace("—", "-").strip("-.:,;")
    value = re.sub(r"-{2,}", "-", value)  # OCR: "K—-2016/24901"
    value = re.sub(r"(?i)^k[.:]?(?=\d)", "K-", value)
    if not itiraz and re.fullmatch(r"\d{3,4}/\d+", value):
        value = "K-" + value  # "2024/131252 Hakem Kararı" -> "K-2024/131252" (aynı Komisyon karar numarası)
    return value


_DIGIT_LIKE = "OoIlSsBbZzGgi"  # OCR'ın rakam yerine okuduğu harfler


def _drop_remnant(match: re.Match) -> str:
    """Anonimleştirme artığı sözcük atılır; yalnız rakama benzeyen harflerden oluşan ek (OCR hatası olabilir) KORUNUR."""
    word = match.group(0)
    return " " if any(ch not in _DIGIT_LIKE for ch in word) else word


def _clean_no(raw: str) -> str | None:
    """Künye ortasındaki ham yazıdan karar numarasını çıkarır; numara gibi görünmüyorsa None (başlık/atıf değil)."""
    stripped = _NO_NOISE.sub(" ", raw)
    # Anonimleştirme artığı sözcükler ("K-2015/12578 mümine") numaradan ayıklanır; İHK/KIT öneki korunur.
    stripped = re.sub(r"(?<!\w)[^\W\d_]{5,}", _drop_remnant, stripped).strip(" -–—:,;.")
    stripped = re.sub(r"^(?i:ve)(?=[Kk\d])", "", stripped.strip())  # OCR: "veK-2012/425" -> "K-2012/425"
    if not re.search(r"\d{3,4}\s*[/\-.]\s*\w|İHK|KIT", stripped) or len(stripped) > 30:
        return None
    return re.sub(r"\s{2,}", " ", stripped)


_PLAUSIBLE_NO = re.compile(r"(?=.*\d{4})(?=.*[/\-.]\w)[\w.\-/İ]{5,30}|[\w.\-/İ]*(?:İHK|KIT)[\w.\-/İ]*")  # basıldığı gibi numara


def _toc_like(rest: str) -> bool:
    """İçindekiler satırı: nokta dizisi/leader ya da sonda sayfa numarası (OCR gürültüsüyle: "B4", "en. 37")."""
    if re.search(r"\.{3,}|…", rest):
        return True
    bare = re.sub(r"\([^)]*\)?", "", rest).strip(" .")
    return bool(bare) and bool(re.search(r"(?:^|\s)[A-Za-z]{0,3}\.?\s?\d{1,3}$", bare))


_TOC_TITLE = re.compile(r"^" + _W + r"*[İIiı]ç[İIiı]ndek[İIiı]ler" + _W + r"*$", re.M | re.I)
_TOC_GAP = 160  # ardışık iki künye adayı arası: içindekiler satırları birbirine bu kadar yakındır (gerçek karar >=2000)
_TOC_REGION = 4000
_TOC_REGION_GAP = 600


_SENTENCE_END = re.compile(r"(?:[.:;!?)\"”’'*]|\d{1,2}[./]\d{1,2}[./]\d{4})$")
_LONG_LINE = 60  # sayfa genişliğinde kırılmış satır: cümle bir sonraki satırda sürüyor demektir


def _is_citation(text: str, start: int, end: int) -> bool:
    """Cümle ortasındaki atıf satırı mı?

    Önceki satır cümle noktalamasıyla (ya da imza tarihiyle) bitmiyorsa ve (uzunsa -- satır sonunda kırılmış
    cümle -- ya da sonraki satır küçük harfle sürüyorsa) atıftır. Öncesinde boş satır varsa gerçek künyedir.
    """
    before = text[:start]
    stripped = before.rstrip()
    if before[len(stripped) :].count("\n") >= 2:
        return False  # boş satırdan sonra başlayan satır yeni bir bölümdür
    if stripped.endswith("---"):
        stripped = _PAGE_MARK.sub("", stripped).rstrip()
    prev_line = stripped[stripped.rfind("\n") + 1 :].strip()
    after = text[end:].lstrip()
    next_line = after.split("\n", 1)[0]
    prev_open = bool(prev_line) and not _SENTENCE_END.search(prev_line) and not prev_line.isdigit()
    if not prev_open or not any(ch.islower() for ch in prev_line):
        return False  # önceki satır büyük harfli bir başlıksa (bölüm başlığı, "KARAR VERİLDİ") künye gerçektir
    return len(prev_line) >= _LONG_LINE or (bool(next_line) and next_line[0].islower())


def find_headings(text: str) -> list[dict[str, Any]]:
    """Künye (karar başlığı) satırları: tarih + numara + 'Hakem [Heyeti] Kararı', satırın tamamı."""
    found = _drop_contents(_raw_headings(text), text)[0]
    # Sayfa üst bilgisinde tekrarlanan künye: numara DOLU, numara+tarih+tür bir öncekiyle aynı ve satır bir sayfa
    # işaretinin hemen ardında ise ikinci satır karar metninde kalır. Başka her durumda (numarasız künyeler,
    # yer tutucu numaralar, sayfa başında olmayan tekrar) ayrı karardır.
    merged: list[dict[str, Any]] = []
    for head in found:
        if (
            merged
            and head["karar_no"]
            and (merged[-1]["karar_no"], merged[-1]["karar_tarihi"], merged[-1]["karar_turu"])
            == (head["karar_no"], head["karar_tarihi"], head["karar_turu"])
            and _PAGE_TOP.search(text, max(0, head["line_start"] - 80), head["line_start"])
        ):
            continue
        merged.append(head)
    return merged


def _raw_headings(text: str) -> list[dict[str, Any]]:
    """Tüm künye adayları (içindekiler dahil; atıf satırları hariç)."""
    found: list[dict[str, Any]] = []
    for match in _HEADING.finditer(text):
        raw = match.group("no")
        no = "" if raw is None else _clean_no(raw)
        rest = match.group("rest").strip()
        if no is None or (rest and rest[0] not in "(."):
            continue
        if _is_citation(text, match.start(), match.end()):
            continue
        line = match.group(0)
        itiraz = bool(re.search(r"(?i)[İi]tiraz", line.replace("İ", "i"))) or "İHK" in no
        kind = "itiraz_hakem_heyeti_karari" if itiraz else (
            "hakem_heyeti_karari" if re.search(r"(?i)heyet", line.replace("İ", "i")) else "hakem_karari"
        )
        konu = ""
        if rest.startswith("("):  # "(Kasko)" ya da satır sonunda yarım kalmış "(Mali" + sonraki satırda "Sorumluluk)"
            tail = rest
            if ")" not in tail:
                nxt = text[match.end() + 1 : match.end() + 80].split("\n", 1)[0]
                if ")" in nxt:
                    tail += " " + nxt
            konu = re.sub(r"\s+", " ", tail).strip().strip("().").strip()
        found.append(
            {
                "line_start": match.start(),
                "line_end": match.end(),
                "kunye": re.sub(r"\s+", " ", text[match.start("d") : match.end()]).strip(),  # madde imi/numarası (x, •, 2.) hariç
                "karar_no": _final_no(no, itiraz),
                "karar_tarihi": _tr_date(match.group("d"), match.group("m"), match.group("y")),
                "karar_turu": kind,
                "konu": konu,
                "toc": _toc_like(rest),  # içindekiler satırı (leader/sayfa no): komşu analizine girer ama karar olmaz
            }
        )
    return found


_OCR_GLUE = re.compile(r"\d[Tt]arih|[Tt]arih(?:li)?ve|[Ss]ay[ıi]l+[ıi]?[Hh]akem|[Hh]akemk|[Hh]akem[Hh]eyeti|[Hh]eyetik")


def _drop_contents(found: list[dict[str, Any]], text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """İçindekiler satırlarını ayırır: (tutulan, atılan). Yakınlık kuralı (<160 karakter) YALNIZ şu durumlarda işler:
    (i) çiftten biri içindekiler satırı gibi (leader/sayfa no/OCR bitişik yazım), (ii) "İÇİNDEKİLER" başlığından sonraki
    4000 karakterlik bölgede, (iii) >=3 adaylık küme. Böylece gerçek künyenin hemen ardındaki alıntı künyesi gerçeği atmaz."""
    toc_at = [m.start() for m in _TOC_TITLE.finditer(text)]
    n = len(found)
    for head in found:
        head["glue"] = bool(_OCR_GLUE.search(head["kunye"]))
    in_region = [any(0 <= h["line_start"] - at < _TOC_REGION for at in toc_at) for h in found]
    gaps = [found[i + 1]["line_start"] - found[i]["line_end"] if i + 1 < n else None for i in range(n)]
    close = [g is not None and g < _TOC_GAP for g in gaps]
    drop = [False] * n
    for i, head in enumerate(found):
        if head["toc"]:
            drop[i] = True
        elif i + 1 < n:
            tocish = head["glue"] or found[i + 1]["toc"] or found[i + 1]["glue"]
            if close[i] and (tocish or in_region[i]):
                drop[i] = True
            elif gaps[i] < _TOC_REGION_GAP and in_region[i]:
                drop[i] = True
    i = 0
    while i < n:  # (iii) ardışık yakın künyeler: >=3 adaylık kümenin son üyesi dışındakiler
        j = i
        while j < n - 1 and close[j]:
            j += 1
        if j - i + 1 >= 3:
            for k in range(i, j):
                drop[k] = True
        i = j + 1
    return [h for h, d in zip(found, drop) if not d], [h for h, d in zip(found, drop) if d]


def unmatched_dropped(text: str) -> list[str]:
    """Atılan (içindekiler sanılan) künyelerden, gövdede karşılığı (aynı numaralı tutulan karar) OLMAYAN numaralar."""
    found = _raw_headings(text)
    kept, dropped = _drop_contents(found, text)
    have = {h["karar_no"] for h in kept if h["karar_no"]}
    return sorted({h["karar_no"] for h in dropped if h["karar_no"] and h["karar_no"] not in have})


def _final_no(no: str, itiraz: bool) -> str | None:
    """Normalleştirilmiş karar numarası; numara gibi görünmüyorsa None (yanlış numara uydurulmaz, ham künye saklanır)."""
    value = normalize_karar_no(no, itiraz=itiraz)
    # Anonimleştirme artığı ("K-2015/14785ural"): yalnız küçük harfli, >=3 harfli ve rakama benzemeyen harf içeren ek atılır.
    tail = re.fullmatch(r"(K-\d{4}/\d+)([^\W\d_]{3,})", value)
    if tail and tail.group(2).islower() and any(ch not in _DIGIT_LIKE for ch in tail.group(2)):
        value = tail.group(1)
    if re.search(rf"(?<=\d)[{_DIGIT_LIKE}]|[{_DIGIT_LIKE}](?=\d)", value):
        return None  # "K-2016/24lO", "K-2016/2I5": OCR rakam->harf hatası; yanlış ama düzgün numara uydurulmaz
    return value if value and _PLAUSIBLE_NO.fullmatch(value) else None


def _section_title(region: str) -> tuple[int, str] | None:
    """Bölge sonundaki büyük harfli bölüm başlığı ("I. KASKO POLİÇESİNDEN ... KARARLAR") -> (başlangıç, başlık)."""
    body = region.rstrip()
    body = _TRAILING_PAGE.sub("", body)  # başlık ile künye arasında yalnız sayfa işareti/numarası varsa başlık yine künyenindir
    lines = [(m.start(), m.group(0)) for m in re.finditer(r"[^\n]+", body) if m.group(0).strip()]
    for count in (1, 2, 3):  # başlık 1-3 satır olabilir (satırlar arasında boş satır da olur)
        chosen = lines[-count:]
        if len(chosen) < count:
            break
        title = " ".join(line.strip() for _, line in chosen)
        if _SECTION.match(chosen[0][1]) and not any(ch.islower() for ch in title) and "KARAR" in title:
            return chosen[0][0], re.sub(r"\s+", " ", title)
    return None


def split_issue(text: str) -> list[dict[str, Any]]:
    """Dergi metnini parçalara böler. Parçaların ``text`` toplamı girdiye BİREBİR eşittir (metin kaybı yok).

    Parça: ``kind`` "karar" (künyeli) ya da "dergi_ek" (künyesiz bölge: kapak, içindekiler, bölünemeyen sayı).
    Bölüm başlıkları (örn. "II. TRAFİK ... KARARLAR") önceki kararın sonunda kalmaz, kendi bölümünün ilk
    kararının başına alınır; ``bolum`` alanı o başlığı taşır.
    """
    heads = find_headings(text)
    if not heads:
        return [_part(text, 0, len(text), None, None, _pages(text))] if text else []
    starts: list[int] = []
    sections: list[str | None] = []
    floor = 0
    for head in heads:
        start = head["line_start"]
        title = _section_title(text[floor:start])
        if title is not None:
            start = floor + title[0]
        header = _PAGE_HEAD.search(text, floor, start)  # sayfanın ilk öğesiyse sayfa başlığı da yeni karara geçer
        if header is not None:
            start = header.start()
        starts.append(start)
        sections.append(title[1] if title else None)
        floor = head["line_end"]
    bounds = starts + [len(text)]
    marks = _pages(text)
    parts: list[dict[str, Any]] = []
    if text[: starts[0]].strip():
        parts.append(_part(text, 0, starts[0], None, None, marks))
    else:
        bounds[0] = 0  # baştaki boşluk ilk karara katılır
    section = None
    for index, head in enumerate(heads):
        section = sections[index] or section
        parts.append(_part(text, bounds[index], bounds[index + 1], head, section, marks))
    return parts


def _pages(text: str) -> tuple[list[int], list[int]]:
    marks = [(m.start(), int(m.group(1))) for m in _PAGE_MARK.finditer(text)]
    return [pos for pos, _ in marks], [page for _, page in marks]


def _part(text, start, end, head, section, marks) -> dict[str, Any]:
    positions, numbers = marks

    def page_at(pos: int) -> int:
        index = bisect.bisect_right(positions, pos) - 1
        return numbers[index] if index >= 0 else 1

    body = text[start:end]
    part: dict[str, Any] = {
        "kind": "karar" if head else "dergi_ek",
        "text": body,
        "start": start,
        "end": end,
        "pdf_sayfa_baslangic": page_at(start),
        "pdf_sayfa_bitis": page_at(max(start, end - 1)),
        "unreadable_pages": sorted({int(n) for n in _UNREADABLE.findall(body)}),
        "bolum": section,
    }
    if head:
        part.update({k: head[k] for k in ("kunye", "karar_no", "karar_tarihi", "karar_turu", "konu")})
    return part


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


def _ocr_page_numbers(data: bytes, text: str) -> set[int]:
    """OCR ile okunan sayfalar: metin katmanı bozuk olup yine de metin üretilenler (okunamayanlar hariç)."""
    import bedesten_client as vendor
    import pypdfium2 as pdfium

    unread = {int(n) for n in _UNREADABLE.findall(text)}
    pages: set[int] = set()
    with vendor._PDFIUM_LOCK:
        document = pdfium.PdfDocument(data)
        for index in range(len(document)):
            if index + 1 not in unread and not vendor._page_text_ok(document[index].get_textpage().get_text_range()):
                pages.add(index + 1)
        document.close()
    return pages


def _int_arg(value: Any, name: str) -> int | None:
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    if not text.isdigit() or not 1 <= int(text) <= 100000:
        raise ValueError(f"{name} pozitif tam sayı olmalı.")
    return int(text)


def _issue_arg(value: Any) -> int | None:
    number = _int_arg(value, "dergi_sayisi")
    if number is not None and number > 999:
        raise ValueError("dergi_sayisi 1-999 arasında olmalı.")
    return number


def read_issue_records(supplement) -> dict[Any, dict[str, Any]]:
    """Sayı kayıtları {sayı: payload}; meta kaydı ``"meta"`` anahtarıyla (ağsız, yalnız yerel okuma)."""
    with supplement.connect() as con:
        rows = con.execute(  # id aralığı: birincil anahtar dizinini kullanır
            "SELECT id,payload FROM documents WHERE id>=? AND id<?", (ISSUE_SOURCE + ":", ISSUE_SOURCE + ";")
        ).fetchall()
    records: dict[Any, dict[str, Any]] = {}
    for identity, payload in rows:
        key = identity.split(":", 1)[1]
        records["meta" if key == "meta" else int(key)] = json.loads(payload)
    return records


def local_index_status(supplement) -> dict[str, Any]:
    """Ağsız indeks durumu (kurum_karari_ara kaynak=yerel için): eksik/okunamayan sayılar."""
    records = read_issue_records(supplement)
    latest = int((records.get("meta") or {}).get("latest") or 0)
    return SigortaTahkimClient._status(records, latest, [])


# -- istemci -----------------------------------------------------------------------------------------------
class SigortaTahkimClient:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        supplement=None,
        cache=None,
        timeout: float = 60.0,
        min_interval: float = MIN_INTERVAL_S,
        clock: Callable[[], float] = time.time,
        pdf_to_text: Callable[[bytes], tuple[str, dict]] | None = None,
        pdf_fields: Callable[[Any], dict] | None = None,
    ):
        self._client = client or httpx.AsyncClient(
            verify=ssl.create_default_context(),
            headers={"User-Agent": USER_AGENT, "Accept-Language": "tr"},
            timeout=timeout,
            follow_redirects=True,
            event_hooks={"request": [guard_request]},  # yönlendirmenin her adımı denetlenir
        )
        if supplement is None:
            if cache is None:
                raise ValueError("supplement (yerel indeks) veya cache gerekli.")
            from .supplement import Supplement

            supplement = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))
        self._supplement = supplement
        self._min_interval = min_interval
        self._last = 0.0
        self._lock = asyncio.Lock()  # tek eşzamanlı HTTP isteği
        self._index_lock = asyncio.Lock()  # aynı süreçte tek indeksleyici
        self._lock_handle = None  # süreçler arası kilit (fcntl) ve onu tutan iş sayısı
        self._lock_users = 0
        self._clock = clock
        self._pdf_to_text = pdf_to_text
        self._pdf_fields = pdf_fields
        self._inflight: dict[int, asyncio.Future] = {}  # süren sayı işleri (iptal edilen çağrıdan sonra da)
        self._failures: dict[int, tuple[float, str]] = {}  # geçici (ağ) hatalar: saatte bir yeniden denenir

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- ağ ---------------------------------------------------------------------------------------------
    async def _request(self, method: str, url: str) -> _Fetched:
        async with self._lock:  # tek istek, istekler arası en az min_interval
            wait = self._min_interval - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                async with self._client.stream(method, url) as response:
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_PDF_BYTES:
                            raise SigortaTahkimError("pdf_too_large", "Yanıt beklenenden büyük; okunmadı.")
                        chunks.append(chunk)
                    fetched = _Fetched(response.status_code, response.headers, b"".join(chunks), str(response.url))
            except (httpx.TransportError, ssl.SSLError) as exc:
                if _is_cert_error(exc):  # httpx sertifika hatasını ConnectError olarak sarar
                    raise SigortaTahkimError("sigorta_tahkim_tls_error", TLS_MESSAGE) from exc
                raise
            finally:
                self._last = time.monotonic()
        final = urlparse(fetched.url)
        if final.scheme != "https" or final.hostname not in ALLOWED_HOSTS:
            raise SigortaTahkimError("sigorta_tahkim_http_error", "İstek başka bir adrese yönlendirildi; yanıt kullanılmadı.")
        if fetched.status_code >= 400:
            if fetched.status_code in (403, 429, 503) and "html" in fetched.headers.get("content-type", ""):
                if _CAPTCHA.search(fetched.text[:20000]):
                    raise SigortaTahkimError("human_verification_required", HUMAN_VERIFICATION_MESSAGE)
            raise SigortaTahkimError("sigorta_tahkim_http_error", f"HTTP {fetched.status_code}", fetched.status_code)
        return fetched

    # -- yerel indeks: kayıtlar ---------------------------------------------------------------------------
    def _records(self) -> dict[Any, dict[str, Any]]:
        """Sayı kayıtları {sayı: payload}; meta kaydı ``"meta"`` anahtarıyla."""
        return read_issue_records(self._supplement)

    def _write_meta(self, **values: Any) -> None:
        self._supplement.put(f"{ISSUE_SOURCE}:meta", {"source": ISSUE_SOURCE, **values})

    def _write_status(self, issue: int, status: str, **values: Any) -> None:
        self._supplement.put(
            f"{ISSUE_SOURCE}:{issue}",
            {"source": ISSUE_SOURCE, "dergi_sayisi": issue, "status": status, "checked_epoch": self._clock(), **values},
        )

    # -- güncel sayı keşfi --------------------------------------------------------------------------------
    async def _exists(self, issue: int) -> bool:
        for name in issue_candidates(issue):
            try:
                response = await self._request("HEAD", pdf_url(name))
            except SigortaTahkimError as exc:
                if exc.status != 404:
                    raise
                continue
            if "pdf" in response.headers.get("content-type", "").lower():
                return True  # 200 dönen hata/giriş sayfası yeni sayı sayılmaz
        return False

    async def _latest(self, records: dict[Any, dict[str, Any]], errors: list[dict[str, str]]) -> int:
        """Güncel sayı: GetHomePageLinks + sonraki sayıyı yoklama; sonuç günde bir (hatada saatte bir) yenilenir."""
        meta = records.get("meta") or {}
        known = int(meta.get("latest") or 0)
        ttl = DISCOVERY_ERROR_TTL_S if meta.get("error") else DISCOVERY_TTL_S
        if known and self._clock() - float(meta.get("checked_epoch") or 0) < ttl:
            if meta.get("error"):
                errors.append({"error": meta["error"], "error_message": meta.get("error_message", "")})
            return known
        latest, error = max(known, SEED_LATEST), None
        try:
            latest = max(latest, parse_home_links((await self._request("GET", HOME_LINKS_URL)).text)["latest"])
            for _ in range(MAX_PROBE_AHEAD):  # yedek: ilan edilenden sonraki sayı yayımlanmış mı?
                if not await self._exists(latest + 1):
                    break
                latest += 1
        except SigortaTahkimError as exc:
            error = {"error": exc.code, "error_message": exc.message}
        except (httpx.HTTPError, OSError) as exc:
            error = {"error": "sigorta_tahkim_unreachable", "error_message": type(exc).__name__}
        if error:
            errors.append(error)
        await asyncio.to_thread(
            self._write_meta,
            latest=latest,
            checked_epoch=self._clock(),
            checked_at=_iso_now(),
            **(error or {"error": None, "error_message": None}),
        )
        return latest

    # -- indeksleme ---------------------------------------------------------------------------------------
    def _convert(self, data: bytes) -> tuple[str, dict]:
        token = NO_PDF_TEXT_CACHE.set(True)  # aynı iş parçacığında: vendor önbelleği ikinci kopya yazmasın
        try:
            if self._pdf_to_text is not None:
                return self._pdf_to_text(data)
            import bedesten_client  # vendor/mevzuat-mcp (sys.path server.py'de ya da ön ısıtma betiğinde eklenir)

            return bedesten_client._pdf_to_text(data)
        finally:
            NO_PDF_TEXT_CACHE.reset(token)

    def _fields(self, info: dict) -> dict:
        if self._pdf_fields is not None:
            return self._pdf_fields(SimpleNamespace(**info))
        from .institution_meta import _pdf_fields  # OCR uyarı metni tek yerde

        return _pdf_fields(SimpleNamespace(**info))

    def _process(self, issue: int, name: str, url: str, data: bytes) -> dict[str, Any]:
        """PDF -> metin -> parçalar -> tek işlemde indeks. İş parçacığında çalışır; istek iptal edilse de biter."""
        try:
            text, info = self._convert(data)
        except ValueError as exc:  # PdfTextUnavailable: metin katmanı yok ve OCR kurulu değil
            raise SigortaTahkimError("pdf_text_unavailable", str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - bozuk PDF veri olarak bildirilir
            raise SigortaTahkimError("pdf_unreadable", f"PDF okunamadı: {type(exc).__name__}") from exc
        text = normalize_text(text)
        if not text.strip():
            raise SigortaTahkimError("empty_document", "Dergi metni boş döndü.")
        info = dict(info)
        limit = _ocr_limit()
        if limit is not None:
            info["ocr_page_limit"] = limit  # bu sayı hangi OCR sınırıyla okundu (daha yüksek sınırda bir kez yeniden denenir)
        ocr_pages: set[int] = set(info.get("ocr_page_numbers") or ())
        if info.get("ocr_pages") and not ocr_pages and self._pdf_to_text is None:
            ocr_pages = _ocr_page_numbers(data, text)
        return self._store_issue(
            issue, name, url, hashlib.sha256(data).hexdigest(), len(data), text, info, ocr_pages
        )

    def _store_issue(
        self, issue, name, url, pdf_sha256, pdf_bytes, text, info, ocr_pages, indexed_at=None, extra=None
    ) -> dict[str, Any]:
        """Metni parçalara böl, bütünlüğü doğrula, parçaları ve sayı kaydını tek işlemde yaz (indeksleme ve resplit)."""
        parts = split_issue(text)
        if "".join(part["text"] for part in parts) != text:  # asla olmamalı: metin kaybı varsa hiçbir şey yazılmaz
            raise SigortaTahkimError("split_integrity_error", "Bölme sonrası metin birleşimi özgün metne eşit değil.")
        now_iso = indexed_at or _iso_now()
        ocr_text = self._ocr_warning() if ocr_pages else None
        rows = []
        body_unread_all = sorted({int(n) for n in (info.get("body_unread_pages") or ())})
        for part in parts:  # gövdesi görüntü olup okunamayan sayfalar, kendi sayfa aralığına denk gelen parçaya yazılır
            part["body_unread_pages"] = [
                n for n in body_unread_all if part["pdf_sayfa_baslangic"] <= n <= part["pdf_sayfa_bitis"]
            ]
        for sira, part in enumerate(parts, 1):
            used_ocr = any(part["pdf_sayfa_baslangic"] <= n <= part["pdf_sayfa_bitis"] for n in ocr_pages)
            meta = {
                "source": SOURCE,
                "court": COURT,
                "document_id": f"{issue}:{sira}",
                "dergi_sayisi": issue,
                "sira": sira,
                "kind": part["kind"],
                "karar_no": part.get("karar_no"),
                "karar_no_anahtar": tr_lower(part["karar_no"]) if part.get("karar_no") else None,
                "karar_tarihi": part.get("karar_tarihi"),
                "karar_turu": part.get("karar_turu"),
                "kunye": part.get("kunye"),
                "konu": part.get("konu") or None,
                "bolum": part.get("bolum"),
                "dergi_metin_baslangic": part["start"],
                "pdf_sayfa_baslangic": part["pdf_sayfa_baslangic"],
                "pdf_sayfa_bitis": part["pdf_sayfa_bitis"],
                "unreadable_pages": part["unreadable_pages"] or None,
                "body_unread_pages": part["body_unread_pages"] or None,
                "partial_document": bool(part["unreadable_pages"] or part["body_unread_pages"]),
                "ocr": True if used_ocr else None,
                "ocr_warning": ocr_text if used_ocr else None,
                # Genel yollar (ictihat_getir, ictihat_icinde_ara, kaynak=yerel) ham yükü döndürür: uyarılar yükte olmalı.
                "source_note": SOURCE_NOTE,
                "warning": _warning_for(part["unreadable_pages"], part["body_unread_pages"]),
                "total_characters": len(part["text"]),
                "source_url": url,
                "fetched_at": now_iso,
            }
            rows.append((f"{SOURCE}:{issue}:{sira}", meta, part["text"]))
        decisions = [p for p in parts if p["kind"] == "karar"]
        counts: dict[str, int] = {}
        for p in decisions:
            if p.get("karar_no"):
                counts[p["karar_no"]] = counts.get(p["karar_no"], 0) + 1
        unreadable = sorted({n for p in parts for n in p["unreadable_pages"]})
        decision_unreadable = sorted({n for p in decisions for n in p["unreadable_pages"]})
        decision_body_unread = sorted({n for p in decisions for n in p["body_unread_pages"]})
        limit = info.get("ocr_page_limit")
        # OCR sayfa sınırının ötesinde kalan okunamayan/gövdesiz sayfa var mı: sınır yükselirse bir kez yeniden denenir
        limit_hit = bool(limit) and any(n > limit for n in (*unreadable, *body_unread_all))
        no_ocr = shutil.which("tesseract") is None
        record = {
            "source": ISSUE_SOURCE,
            "dergi_sayisi": issue,
            "status": "indexed",
            "checked_epoch": self._clock(),
            "indexed_at": now_iso,
            "parser_version": PARSER_VERSION,
            "ocr_page_numbers": sorted(ocr_pages),
            "pdf_file": name,
            "source_url": url,
            "pdf_sha256": pdf_sha256,
            "pdf_bytes": pdf_bytes,
            "text_sha256": _sha256(text),
            "text_characters": len(text),
            "parts": len(parts),
            "decisions": len(decisions),
            "dergi_ek_parts": len(parts) - len(decisions),
            "split_status": "split" if decisions else "unsplit",
            "suspicious_dropped": unmatched_dropped(text),  # içindekiler sanılıp atılan, gövdede karşılığı olmayan numaralar
            "duplicate_karar_no": sorted(k for k, n in counts.items() if n > 1),
            "unreadable_pages": unreadable,
            "decision_unreadable_pages": decision_unreadable,
            # Karar sayfaları okunamadıysa ya da sayı hiç bölünemediyse (okunamayan sayfalarla) kullanıcıya bildirilir;
            # yalnız kapak sayfalarının okunamaması (dergi_ek) eksiklik sayılmaz.
            "decision_body_unread_pages": decision_body_unread,
            "partial_text": bool(
                decision_unreadable or decision_body_unread or (not decisions and (unreadable or body_unread_all))
            ),
            "pdf_info": {k: v for k, v in info.items() if k != "ocr_page_numbers"},
            "ocr": bool(ocr_pages),
            # OCR kurulursa yeniden okunur (okunamayan ya da gövdesi görüntü olup okunamayan sayfa varsa)
            "ocr_retry": bool(unreadable or body_unread_all) and no_ocr,
            # OCR sınırı aşıldı: daha yüksek sınırla (ön ısıtma 120) EN FAZLA bir kez daha denenir; kayıt yeni sınırı taşır
            "ocr_page_limit_hit": limit if limit_hit else None,
            **(extra or {}),
        }
        rows.append((f"{ISSUE_SOURCE}:{issue}", record, ""))
        self._supplement.replace_group(f"{SOURCE}:{issue}:", rows)
        return record

    def resplit(self, force: bool = False) -> dict[str, Any]:
        """Ağsız, OCR'sız yeniden bölme: kayıtlı parçaların birleşiminden dergi metnini kurar, güncel mantıkla böler,
        her sayıyı tek işlemde yazar. Bütünlük: eski parçaların birleşimi kayıtlı metin özetine eşit olmalı, yeni
        parçaların birleşimi eski metne eşit olmalı; aksi halde o sayıya dokunulmaz. İkinci çalıştırma değişiklik yapmaz."""
        reason = self._lock_acquire()
        if reason:
            raise SigortaTahkimError("sigorta_tahkim_index_busy", reason)
        try:
            return self._resplit(force)
        finally:
            self._lock_release()

    def _resplit(self, force: bool) -> dict[str, Any]:
        records = self._records()
        out: dict[str, Any] = {"resplit": [], "unchanged": [], "skipped": [], "decisions_before": {}, "decisions_after": {}}
        for issue in sorted(n for n in records if n != "meta"):
            record = records[issue]
            if record.get("status") != "indexed":
                continue
            if not force and record.get("parser_version") == PARSER_VERSION:
                out["unchanged"].append(issue)
                continue
            rows = self._fetch_parts(None, issue, None)
            text = "".join(body for _, _, body in rows)
            if not rows:
                out["skipped"].append({"issue": issue, "reason": "kayıtlı parça yok"})
                continue
            if record.get("text_sha256"):
                verified = _sha256(text) == record["text_sha256"]
            elif record.get("text_characters") is not None:  # özet yoksa uzunluk (daha zayıf doğrulama)
                verified = len(text) == record["text_characters"]
            else:
                out["skipped"].append({"issue": issue, "reason": "özet yok (text_sha256/text_characters kayıtta yok); doğrulanamadı"})
                continue
            if not verified:
                out["skipped"].append({"issue": issue, "reason": "kayıtlı parçaların birleşimi metin özetiyle eşleşmiyor"})
                continue
            ocr_pages = set(record.get("ocr_page_numbers") or ())
            if not ocr_pages and record.get("ocr"):  # eski kayıt: OCR sayfaları eski OCR işaretli parçaların aralığından
                ocr_pages = {
                    n for _, p, _ in rows if p.get("ocr") for n in range(p["pdf_sayfa_baslangic"], p["pdf_sayfa_bitis"] + 1)
                }
                if not ocr_pages:  # OCR'lı ama hangi sayfa olduğu belli değil: ihtiyatlı, tüm sayfalar OCR'lı sayılır
                    ocr_pages = set(range(1, max(p.get("pdf_sayfa_bitis", 1) for _, p, _ in rows) + 1))
            try:
                new = self._store_issue(
                    issue, record.get("pdf_file"), record.get("source_url"), record.get("pdf_sha256"), record.get("pdf_bytes"),
                    text, record.get("pdf_info") or {}, ocr_pages, indexed_at=record.get("indexed_at"),
                    extra={"resplit_at": _iso_now()},
                )
            except SigortaTahkimError as exc:
                out["skipped"].append({"issue": issue, "reason": exc.message})
                continue
            out["resplit"].append(issue)
            out["decisions_before"][issue] = record.get("decisions")
            out["decisions_after"][issue] = new["decisions"]
        return out

    async def _index_issue(self, issue: int) -> str:
        """Sayı işi bağımsız bir görevdir: çağrı iptal edilse (Upstream 120 sn) bile sürer; sonraki çağrı atlar."""
        task = self._inflight.get(issue)
        if task is None or task.done():
            self._lock_acquire()  # ensure_index kilidi tutuyor: sayaç artar, iş bitene kadar kilit bırakılmaz
            task = asyncio.ensure_future(self._index_issue_work(issue))
            self._inflight[issue] = task

            def finished(done, number=issue):
                self._lock_release()
                if self._inflight.get(number) is done:
                    del self._inflight[number]
                if not done.cancelled():
                    done.exception()  # "never retrieved" uyarısı çıkmasın; hata bir sonraki çağrıda yeniden görülür

            task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def _index_issue_work(self, issue: int) -> str:
        data = name = url = None
        for candidate in issue_candidates(issue):
            url = pdf_url(candidate)
            try:
                response = await self._request("GET", url)
            except SigortaTahkimError as exc:
                if exc.status == 404:
                    continue
                raise
            content_type = response.headers.get("content-type", "").lower()
            if not response.content.startswith(b"%PDF") or "pdf" not in content_type:
                if "html" in content_type and _CAPTCHA.search(response.text[:20000]):
                    raise SigortaTahkimError("human_verification_required", HUMAN_VERIFICATION_MESSAGE)
                raise SigortaTahkimError(
                    "not_a_pdf", f"{candidate} PDF vermedi (içerik türü: {content_type or 'yok'}); site yapısı değişmiş olabilir."
                )
            data, name = response.content, candidate
            break
        if data is None:
            reason = (
                "revizekd yok; anonimleştirmesi tamamlanmamış karardrgs indekslenmedi (kişisel veri kaçağı riski)"
                if issue in REVISED_ISSUES
                else None
            )
            await asyncio.to_thread(self._write_status, issue, "unavailable", tried=issue_candidates(issue), reason=reason)
            return "unavailable"
        try:  # dönüştürme + yazma tek iş parçacığında: çağrı zaman aşımına uğrasa bile sayı eksiksiz yazılır
            await asyncio.to_thread(self._process, issue, name, url, data)
        except SigortaTahkimError as exc:
            if exc.code in ("pdf_text_unavailable", "pdf_unreadable", "empty_document", "split_integrity_error"):
                await asyncio.to_thread(
                    self._write_status,
                    issue,
                    "failed",
                    error=exc.code,
                    error_message=exc.message,
                    ocr_available=shutil.which("tesseract") is not None,
                )
            raise
        return "indexed"

    def _pending(self, records: dict[Any, dict[str, Any]], latest: int, first: list[int] | None) -> list[int]:
        now = self._clock()
        ocr_now = shutil.which("tesseract") is not None
        pending = []
        for issue in range(1, latest + 1):
            record = records.get(issue)
            status = record.get("status") if record else None
            age = now - float(record.get("checked_epoch") or 0) if record else 0.0
            if status == "indexed":
                due = bool(record.get("ocr_retry")) and ocr_now  # önceden okunamayan sayfalar için OCR artık var
                hit = record.get("ocr_page_limit_hit")
                info = record.get("pdf_info") or {}
                if not hit and not info.get("ocr_page_limit") and int(info.get("pdf_pages") or 0) > 50:
                    # 0.4.19 ve öncesi kayıt (sınır bilgisi yok): servisin 50 sayfa sınırının ötesinde okunamayan sayfa varsa
                    # sınır aşılmış sayılır; yeniden indekslenince kayıt sınırı taşır, döngü olmaz.
                    pages = [*(record.get("unreadable_pages") or ()), *(info.get("body_unread_pages") or ())]
                    if any(int(n) > 50 for n in pages):
                        hit = 50
                if hit and ocr_now and (_ocr_limit() or 0) > int(hit):
                    due = True  # sınırın ötesinde kalan sayfalar daha yüksek sınırla yeniden denenir (sınır artmadıkça sonsuz döngü yok)
            elif status == "unavailable":
                due = age >= UNAVAILABLE_RECHECK_S
            elif status == "failed":
                due = age >= FAILURE_RETRY_S or (ocr_now and not record.get("ocr_available"))
            else:
                due = True
            if due and not (issue in self._failures and now - self._failures[issue][0] < 3600):
                pending.append(issue)
        pending.sort(reverse=True)  # en yeni sayılar önce
        if first:
            pending = [n for n in first if n in pending] + [n for n in pending if n not in first]
        return pending

    def _lock_acquire(self) -> str | None:
        """Süreçler arası indeks kilidi (servis + ön ısıtma/resplit): beklemez. None = alındı, aksi halde neden.
        Sayaçlıdır: arka planda süren sayı işi (çağrı iptal edilse de) bitene kadar kilit bırakılmaz.
        fcntl yoksa (Windows yerel testleri) yalnız süreç içi kilit geçerlidir."""
        if self._lock_users:
            self._lock_users += 1
            return None
        try:
            import fcntl
        except ImportError:
            self._lock_users = 1
            return None
        path = self._supplement.path.with_name(self._supplement.path.name + ".sigorta-index.lock")
        try:
            handle = open(path, "a+b")
        except OSError as exc:
            return f"İndeks kilit dosyası açılamadı ({type(exc).__name__}: {path}); dosya başka kullanıcıya (root) ait olabilir."
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return BUSY_MESSAGE
        self._lock_handle, self._lock_users = handle, 1
        return None

    def _lock_release(self) -> None:
        self._lock_users -= 1
        if self._lock_users == 0 and self._lock_handle is not None:
            import fcntl

            handle, self._lock_handle = self._lock_handle, None
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                handle.close()

    async def ensure_index(self, first: list[int] | None = None, budget: float | None = None) -> dict[str, Any]:
        """Eksik sayıları ``budget`` (varsayılan SOFT_BUDGET_S) saniye içinde indeksler; durumu döndürür."""
        async with self._index_lock:
            reason = self._lock_acquire()
            if reason:
                # Başka süreç (ön ısıtma) indeksliyor: beklenmez, ağ yapılmaz; mevcut yerel indeksle eksik olarak dönülür.
                records = await asyncio.to_thread(self._records)
                latest = max(int((records.get("meta") or {}).get("latest") or 0), SEED_LATEST)
                errors = [{"error": "sigorta_tahkim_index_busy", "error_message": reason}]
                return {**self._status(records, latest, errors, aborted=True), "index_busy": reason}
            try:
                return await self._ensure_index_locked(first, budget)
            finally:
                self._lock_release()

    async def _ensure_index_locked(self, first: list[int] | None, budget: float | None) -> dict[str, Any]:
        budget = SOFT_BUDGET_S if budget is None else budget
        started = time.monotonic()
        errors: list[dict[str, str]] = []
        aborted = False
        records = await asyncio.to_thread(self._records)
        latest = await self._latest(records, errors)
        records = await asyncio.to_thread(self._records)
        for issue in self._pending(records, latest, first):
            if time.monotonic() - started > budget:
                break
            running = self._inflight.get(issue)
            if running is not None and not running.done():
                continue  # önceki (iptal edilmiş) çağrının işi sürüyor: yeniden başlatılmaz
            try:
                await self._index_issue(issue)
                self._failures.pop(issue, None)
            except SigortaTahkimError as exc:
                errors.append({"error": exc.code, "error_message": f"{issue}. sayı: {exc.message}"})
                if exc.code not in ("pdf_text_unavailable", "pdf_unreadable", "empty_document", "split_integrity_error"):
                    self._failures[issue] = (self._clock(), exc.code)
                if exc.code in ("human_verification_required", "sigorta_tahkim_layout_changed", "not_a_pdf", "sigorta_tahkim_http_error", "sigorta_tahkim_tls_error"):
                    aborted = True  # site engel/yapı sorunu bildiriyor: diğer sayılar için ısrar edilmez
                    break
            except (httpx.HTTPError, OSError, sqlite3.Error) as exc:
                errors.append({"error": "sigorta_tahkim_unreachable", "error_message": type(exc).__name__})
                self._failures[issue] = (self._clock(), "unreachable")
                aborted = True
                break
        records = await asyncio.to_thread(self._records)
        return self._status(records, latest, errors, aborted)

    @staticmethod
    def _status(records, latest: int, errors: list[dict[str, str]], aborted: bool = False) -> dict[str, Any]:
        numbered = {n: r for n, r in records.items() if n != "meta"}
        by_status = lambda s: sorted(n for n, r in numbered.items() if r.get("status") == s)  # noqa: E731
        indexed, unavailable, failed = by_status("indexed"), by_status("unavailable"), by_status("failed")
        missing = [n for n in range(1, latest + 1) if n not in numbered or numbered[n].get("status") not in ("indexed", "unavailable", "failed")]
        partial = sorted(n for n in indexed if numbered[n].get("partial_text"))
        stale = sorted(n for n in indexed if numbered[n].get("parser_version") != PARSER_VERSION)
        return {
            "latest_issue": latest,
            "indexed_issues": indexed,
            "missing_issues": missing,
            "unavailable_issues": unavailable,
            "failed_issues": failed,
            "partial_text_issues": partial,
            "resplit_needed_issues": stale,
            "complete": not missing and not aborted,
            "errors": errors,
        }

    # -- arama --------------------------------------------------------------------------------------------
    def _query(self, fts: str, start: str | None, end: str | None, issue: int | None, page: int) -> tuple[list, int]:
        where = ["d.id>=?", "d.id<?", "json_extract(d.payload,'$.source')=?", "d.text<>''"]
        params: list[Any] = [SOURCE + ":", SOURCE + ";", SOURCE]
        if fts:
            where.append("live_fts MATCH ?")
            params.append(fts)
        if start:
            where.append("json_extract(d.payload,'$.karar_tarihi')>=?")
            params.append(start)
        if end:
            where.append("json_extract(d.payload,'$.karar_tarihi')<=?")
            params.append(end)
        if issue is not None:
            where.append("json_extract(d.payload,'$.dergi_sayisi')=?")
            params.append(issue)
        join = "live_fts JOIN documents d ON d.id=live_fts.id" if fts else "documents d"
        order = (
            "live_fts.rank, d.id"
            if fts
            else "json_extract(d.payload,'$.karar_tarihi') DESC, json_extract(d.payload,'$.dergi_sayisi') DESC, "
            "json_extract(d.payload,'$.sira')"
        )
        sql = f"FROM {join} WHERE {' AND '.join(where)}"
        with self._supplement.connect() as con:
            total = con.execute(f"SELECT count(*) {sql}", params).fetchone()[0]
            rows = con.execute(
                f"SELECT d.id, d.payload, d.text {sql} ORDER BY {order} LIMIT ? OFFSET ?",
                [*params, PAGE_SIZE, (page - 1) * PAGE_SIZE],
            ).fetchall()
        return rows, total

    @staticmethod
    def _public(payload: dict[str, Any]) -> dict[str, Any]:
        keys = (
            "id", "dergi_sayisi", "sira", "kind", "karar_no", "karar_tarihi", "karar_turu", "kunye", "konu", "bolum",
            "pdf_sayfa_baslangic", "pdf_sayfa_bitis", "total_characters", "unreadable_pages", "body_unread_pages",
            "ocr", "source_url",
        )
        out = {k: payload[k] for k in keys if payload.get(k) not in (None, "", [])}
        if payload.get("unreadable_pages") or payload.get("body_unread_pages"):
            out["partial_document"] = True
            out["warning"] = _warning_for(payload.get("unreadable_pages"), payload.get("body_unread_pages"))
        return out

    def _ocr_warning(self) -> str:
        info = {"text_source": "ocr", "pdf_pages": 1, "pages_read": 1, "ocr_pages": 1}
        try:
            return self._fields(info).get("ocr_warning", "")
        except Exception:  # noqa: BLE001 - uyarı metni alınamazsa kısa genel uyarı
            return "Bazı sayfalar OCR ile okundu; rakam, tarih ve Türkçe karakterlerde okuma hatası olabilir."

    async def search(self, query: str = "", yil: Any = "", dergi_sayisi: Any = "", page: int = 1) -> dict[str, Any]:
        if page < 1:
            raise ValueError("page 1 veya üzeri olmalı.")
        query = re.sub(r"\s+", " ", (query or "").strip())
        fts = compile_query(query)  # geçersiz sorgu ValueError -> invalid_argument
        start, end = date_window(yil, "", "")
        issue = _issue_arg(dergi_sayisi)
        status = await self.ensure_index()
        if not status["indexed_issues"] and status["errors"]:
            first = status["errors"][0]
            raise SigortaTahkimError(first["error"], first["error_message"])
        rows, total = await asyncio.to_thread(self._query, fts, start, end, issue, page)
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > total_pages:
            raise SigortaTahkimError("page_not_found", f"Sayfa {page} yok; toplam {total} kayıt, {total_pages} sayfa.")
        results = []
        for _, payload, body in rows:
            item = self._public(json.loads(payload))
            hit = passages(body, query, width=700, limit=1) if query else []
            item["passage"] = (
                {k: hit[0][k] for k in ("text", "start", "end")}
                if hit
                else {"text": body[:700], "start": 0, "end": min(700, len(body))}
            )
            item["get_parameters"] = (
                {"karar_no": item["karar_no"], "dergi_sayisi": item["dergi_sayisi"], "sira": item["sira"]}
                if item.get("karar_no")
                else {"dergi_sayisi": item["dergi_sayisi"], "sira": item["sira"]}
            )
            results.append(item)
        out: dict[str, Any] = {
            "kurum": "sigorta_tahkim",
            "results": results,
            "total_records": total,
            "page": page,
            "page_size": PAGE_SIZE,
            "total_pages": total_pages,
            "has_more": page < total_pages,
            "latest_issue": status["latest_issue"],
            "indexed_issues": status["indexed_issues"],
            "missing_issues": status["missing_issues"],
            "unavailable_issues": status["unavailable_issues"],
            "source_url": BASE,
            "source_note": SOURCE_NOTE,
            "from_index": True,
        }
        notes = []
        if status.get("index_busy"):
            out["incomplete"] = True
            notes.append(status["index_busy"])
        elif not status["complete"]:
            out["incomplete"] = True
            notes.append(
                f"İndeks henüz tamam değil ({len(status['indexed_issues'])}/{status['latest_issue']} sayı); sonuçlar yalnız "
                "indekslenmiş sayıları kapsar. Aynı çağrıyı yineleyin; kalan sayılar kaldığı yerden indekslenir."
            )
        bad = sorted({*status["failed_issues"], *status["partial_text_issues"]})
        if bad:
            out["incomplete"] = True  # okunamayan sayfalı sayılar var: sonuç listesi eksik olabilir
            out["failed_issues"] = status["failed_issues"]
            out["partial_text_issues"] = status["partial_text_issues"]
            notes.append(
                "Bazı sayıların taranmış sayfaları okunamadı (OCR gerekir): " + ", ".join(map(str, bad))
                + ". Bu sayılardaki kararlar eksik veya hiç yok olabilir (çağrıyı yinelemek bunu gidermez; OCR gerekir)."
            )
        if status["resplit_needed_issues"]:
            out["resplit_needed_issues"] = status["resplit_needed_issues"]
            notes.append(
                "Bazı sayılar eski bölme sürümüyle indekslenmiş (içindekiler/künye hatası olabilir): "
                + ", ".join(map(str, status["resplit_needed_issues"])) + ". Yönetici: warm_sigorta_tahkim.py --resplit."
            )
        if start or end:
            notes.append("Tarihi okunamayan kayıtlar ve dergi_ek bölümleri yıl filtresinde yer almaz.")
        if not total:
            notes.append("Bu ölçütlerle kayıt bulunamadı (kaynak: Hakem Karar Dergisi, seçilmiş kararlar).")
        if status["errors"]:
            out["index_errors"] = status["errors"]
        if any(r.get("ocr") for r in results):
            out["ocr_warning"] = self._ocr_warning()
        if notes:
            out["note"] = " ".join(notes)
        return out

    # -- getirme ------------------------------------------------------------------------------------------
    def _fetch_parts(self, karar_no_key: str | None, issue: int | None, sira: int | None) -> list[tuple[str, dict[str, Any], str]]:
        where = ["id>=?", "id<?", "json_extract(payload,'$.source')=?", "text<>''"]
        params: list[Any] = [SOURCE + ":", SOURCE + ";", SOURCE]
        if karar_no_key:
            where.append("json_extract(payload,'$.karar_no_anahtar')=?")
            params.append(karar_no_key)
        if issue is not None:
            where.append("json_extract(payload,'$.dergi_sayisi')=?")
            params.append(issue)
        if sira is not None:
            where.append("json_extract(payload,'$.sira')=?")
            params.append(sira)
        with self._supplement.connect() as con:
            rows = con.execute(
                f"SELECT id,payload,text FROM documents WHERE {' AND '.join(where)} "
                "ORDER BY json_extract(payload,'$.dergi_sayisi'), json_extract(payload,'$.sira')",
                params,
            ).fetchall()
        return [(identity, json.loads(payload), body) for identity, payload, body in rows]

    async def get_document(
        self,
        karar_no: str = "",
        dergi_sayisi: Any = "",
        page_number: int = 1,
        sira: Any = "",
        yalniz_yerel: bool = False,
    ) -> dict[str, Any]:
        if page_number < 1:
            raise ValueError("page_number 1 veya üzeri olmalı.")
        karar_no = re.sub(r"\s+", "", str(karar_no or ""))
        issue = _issue_arg(dergi_sayisi)
        part_no = _int_arg(sira, "sira")
        if not karar_no and issue is None:
            raise ValueError("karar_no (örn. K-2026/343892) veya dergi_sayisi gerekli (arama sonucundaki get_parameters).")
        if karar_no and not re.fullmatch(r"[\w./\-–—:]{3,40}", karar_no):
            raise ValueError("karar_no biçimi geçersiz (örn. K-2026/343892).")
        status = None if yalniz_yerel else await self.ensure_index(first=[issue] if issue else None)
        records = await asyncio.to_thread(self._records)
        if karar_no:
            key = tr_lower(normalize_karar_no(karar_no, itiraz="İHK" in karar_no.upper() or "IHK" in karar_no.upper()))
            rows = await asyncio.to_thread(self._fetch_parts, key, issue, part_no)
            if not rows:
                note = ""
                if status is not None and status.get("index_busy"):
                    note = " " + status["index_busy"]
                elif status is not None and not status["complete"]:
                    note = f" İndeks tamam değil; eksik sayılar: {status['missing_issues']}."
                elif yalniz_yerel:
                    note = " Yalnız yerel indeks arandı (ağ kullanılmadı)."
                raise SigortaTahkimError(
                    "not_found",
                    f"{karar_no} künyeli karar Hakem Karar Dergisi indeksinde yok; dergi PDF'inde tahmin yürütülmez. "
                    "Derlem seçilmiş kararları içerir, Komisyon'un tüm kararlarını değil." + note,
                )
            return self._render_part(rows[0], rows[1:], page_number, records)
        rows = await asyncio.to_thread(self._fetch_parts, None, issue, part_no)  # dergi_sayisi (+ sira)
        if not rows:
            if (records.get(issue) or {}).get("status") == "unavailable":
                raise SigortaTahkimError("not_found", f"{issue}. sayı yayımlanmamış/erişilemiyor (HTTP 404).")
            raise SigortaTahkimError("not_found", f"{issue}. sayı indekste yok" + (f" (sira {part_no})." if part_no else "."))
        if part_no is not None:
            return self._render_part(rows[0], [], page_number, records)
        return self._render_issue(issue, rows, page_number, records)

    def _ocr_fields(self, payload: dict[str, Any] | None, record: dict[str, Any] | None, whole: bool = False) -> dict[str, Any]:
        used = bool((payload or {}).get("ocr")) if not whole else bool((record or {}).get("ocr"))
        return {"ocr": True, "ocr_warning": self._ocr_warning()} if used else {}

    def _render_part(self, row, others, page_number: int, records) -> dict[str, Any]:
        _, payload, body = row
        total = max(1, (len(body) + PAGE_CHARS - 1) // PAGE_CHARS)
        if page_number > total:
            raise SigortaTahkimError("page_not_found", f"Belge {total} sayfa; istenen sayfa yok.")
        start = (page_number - 1) * PAGE_CHARS
        out = {
            "kurum": "sigorta_tahkim",
            **self._public(payload),
            "markdown_content": body[start : start + PAGE_CHARS],
            "page_number": page_number,
            "total_pages": total,
            "is_paginated": total > 1,
            "total_characters": len(body),
            "sha256": _sha256(body),
            "dergi_pdf_sha256": (records.get(payload["dergi_sayisi"]) or {}).get("pdf_sha256"),
            "source_note": SOURCE_NOTE + " Metin dergi PDF'inden çıkarılmıştır; yalnız satır sonu tire imleri kaldırılmıştır.",
            **self._ocr_fields(payload, None),
        }
        if not payload.get("body_unread_pages"):
            # Eski kayıt (0.4.19 ve öncesi): parçada alan yok; sayı kaydındaki gövdesiz sayfalardan okuma anında türetilir.
            legacy = [
                n
                for n in ((records.get(payload["dergi_sayisi"]) or {}).get("pdf_info") or {}).get("body_unread_pages") or ()
                if payload.get("pdf_sayfa_baslangic", 0) <= n <= payload.get("pdf_sayfa_bitis", 0)
            ]
            if legacy:
                out["body_unread_pages"] = legacy
                out["partial_document"] = True
                out["warning"] = _warning_for(payload.get("unreadable_pages"), legacy)
        if others:
            out["ayni_karar_no_diger_kayitlar"] = [
                {"dergi_sayisi": p["dergi_sayisi"], "sira": p["sira"], "karar_tarihi": p.get("karar_tarihi")}
                for _, p, _ in others
            ]
            out["note"] = (
                "Bu karar numarası dergide birden çok kez geçiyor; ilk kayıt getirildi. Diğerleri için "
                "karar_no ile birlikte dergi_sayisi ve sira verin."
            )
        return out

    def _render_issue(self, issue: int, rows, page_number: int, records) -> dict[str, Any]:
        body = "".join(text for _, _, text in rows)
        record = records.get(issue) or {}
        total = max(1, (len(body) + PAGE_CHARS - 1) // PAGE_CHARS)
        if page_number > total:
            raise SigortaTahkimError("page_not_found", f"Belge {total} sayfa; istenen sayfa yok.")
        start = (page_number - 1) * PAGE_CHARS
        out = {
            "kurum": "sigorta_tahkim",
            "dergi_sayisi": issue,
            "kind": "dergi",
            "markdown_content": body[start : start + PAGE_CHARS],
            "page_number": page_number,
            "total_pages": total,
            "is_paginated": total > 1,
            "total_characters": len(body),
            "sha256": _sha256(body),
            "source_url": record.get("source_url") or rows[0][1].get("source_url"),
            "dergi_pdf_sha256": record.get("pdf_sha256"),
            "source_note": SOURCE_NOTE + " Tüm dergi metni (kapak, bölüm başlıkları ve kararlar) sırasıyla.",
            **self._ocr_fields(None, record, whole=True),
        }
        whole_body_unread = (record.get("pdf_info") or {}).get("body_unread_pages")
        if record.get("unreadable_pages") or whole_body_unread:
            if record.get("unreadable_pages"):
                out["unreadable_pages"] = record["unreadable_pages"]
            if whole_body_unread:
                out["body_unread_pages"] = whole_body_unread
            out["partial_document"] = True
            out["warning"] = _warning_for(record.get("unreadable_pages"), whole_body_unread)
        if page_number == 1:
            out["bolumler"] = [
                {k: p[k] for k in ("sira", "kind", "karar_no", "karar_tarihi", "pdf_sayfa_baslangic") if p.get(k) is not None}
                for _, p, _ in rows
            ]
        return out


def register_sigorta_tahkim(
    app,
    client_factory: Callable[[], SigortaTahkimClient] | None = None,
    cache=None,
    supplement=None,
) -> None:
    """Gizli iç araçlar: kurum_karari_ara/getir 'sigorta_tahkim' için bunları çağırır."""
    factory = client_factory or (lambda: SigortaTahkimClient(cache=cache, supplement=supplement))
    holder: dict[str, SigortaTahkimClient] = {}

    def client() -> SigortaTahkimClient:
        if "c" not in holder:
            holder["c"] = factory()
        return holder["c"]

    def failure(exc: Exception) -> dict[str, Any]:
        if isinstance(exc, SigortaTahkimError):
            return {"error": exc.code, "error_message": exc.message}
        if isinstance(exc, ValueError):
            return {"error": "invalid_argument", "error_message": str(exc)}
        if isinstance(exc, (httpx.HTTPError, OSError, ssl.SSLError, sqlite3.Error)):
            return {"error": "sigorta_tahkim_unreachable", "error_message": type(exc).__name__}
        raise exc

    @app.tool(
        name="search_sigorta_tahkim_kurul_decisions",
        description=(
            "Sigorta Tahkim Komisyonu Hakem Karar Dergisi'ndeki SEÇİLMİŞ hakem ve itiraz hakem heyeti kararlarında "
            "tam metin arama (Komisyon'un tüm kararları değildir). keywords: kısa terimler/öbekler (boşluk AND, "
            "tırnak öbek, OR/NOT); boşsa yeniden eskiye liste. yil karar tarihine, dergi_sayisi derginin sayısına "
            "göre süzer. İlk kullanımda dergiler indekslenir (incomplete/missing_issues'a bakın; aynı çağrıyı yineleyin)."
        ),
    )
    async def search_sigorta_tahkim_kurul_decisions(
        keywords: str = "",
        yil: int | str = "",
        dergi_sayisi: int | str = "",
        page: int = 1,
    ) -> dict:
        try:
            return await client().search(keywords, yil, dergi_sayisi, page)
        except (SigortaTahkimError, ValueError, httpx.HTTPError, OSError, sqlite3.Error) as exc:
            return failure(exc)

    @app.tool(
        name="get_sigorta_tahkim_kurul_document_markdown",
        description=(
            "Hakem Karar Dergisi kararının tam metni: karar_no (örn. K-2026/343892) verin; uzun metinde page_number "
            "artırın. dergi_sayisi (+ sira) ile tüm dergi ya da tek bölüm okunur. Kararlar anonimdir (XXX)."
        ),
    )
    async def get_sigorta_tahkim_kurul_document_markdown(
        karar_no: str = "",
        dergi_sayisi: int | str = "",
        page_number: int = 1,
        sira: int | str = "",
        yalniz_yerel: bool = False,
    ) -> dict:
        try:
            return await client().get_document(karar_no, dergi_sayisi, page_number, sira, yalniz_yerel)
        except (SigortaTahkimError, ValueError, httpx.HTTPError, OSError, sqlite3.Error) as exc:
            return failure(exc)
