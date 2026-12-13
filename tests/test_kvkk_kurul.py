"""KVKK Kurul Karar Özetleri istemcisi: kayıtlı gerçek sayfalarla, ağ çağrısı olmadan."""

import re
import time
from pathlib import Path

import httpx
import pytest
from bs4 import BeautifulSoup
from fastmcp import Client, FastMCP

from hukuki_mcp import kvkk_kurul as kv
from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.kvkk_kurul import KvkkError, KvkkKurulClient, register_kvkk

FIX = Path(__file__).parent / "fixtures" / "kvkk"
ID_2196 = 8870
URL_2196 = "https://www.kvkk.gov.tr/Icerik/8870/2024-2196"
URL_OLD = (
    "https://www.kvkk.gov.tr/Icerik/5408/Ozel-Nitelikli-Kisisel-Verilerin-Kanuna-Aykiri-Sekilde-"
    "Internet-ve-Sosyal-Medya-Mecralarinda-Paylasilmasi"
)


def page(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def fake_markdown(fragment: str) -> str:
    return BeautifulSoup(fragment, "html.parser").get_text("\n", strip=True)


def listing(items, current=1, last=1, total=None):
    """Gerçek sayfanın işaretlemesiyle liste/arama sayfası üretir (sayfalama testleri için)."""
    rows = "".join(
        '<div class="members__item d-flex justify-content-between"><div class="members__item-meta w-100">'
        f'<h2>{title}</h2><a href="{url}" class="read-more">Devamını Gör</a></div></div>'
        for title, url in items
    )
    pager = "".join(
        f"<li class='page-item {'active' if n == current else ''}'><a class='page-link' "
        f"href=\"{kv.LIST_URL}?page={n}\" title=\"Sayfa {n}\"><span>{n}</span></a></li>"
        for n in range(1, last + 1)
    )
    head = f'<div class="search__title">Toplam:  {total} sonuç bulundu.</div>' if total is not None else ""
    return (
        f"<html><body><main>{head}<section class=\"members\"><div class=\"row\"><div class=\"col-lg-8\">{rows}"
        f'<nav><ul class="pagination">{pager}</ul></nav></div></div></section></main></body></html>'
    )


def row(n, day, month, year):
    title = (
        f"&quot;Konu {n}&quot; hakkında Kişisel Verileri Koruma Kurulunun {day:02d}/{month:02d}/{year} "
        f"tarihli ve {year}/{n} sayılı Karar Özeti"
    )
    return title, f"https://www.kvkk.gov.tr/Icerik/{9000 + n}/{year}-{n}"


class Site:
    """kvkk.gov.tr'yi taklit eder: liste, arama, karar sayfası, ana sayfaya yönlendirme."""

    def __init__(self):
        self.requests: list[str] = []
        self.list_pages: dict[int, str] = {}
        self.search_pages: dict[tuple[str, int], str] = {}
        self.details: dict[str, str] = {}
        self.status = 200
        self.body_override: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        if self.status != 200:
            return httpx.Response(self.status, text=self.body_override or "")
        path, params = request.url.path, dict(request.url.params)
        if path == "/search-decision":
            html = self.search_pages.get((params["q"], int(params.get("page", 1))))
            return httpx.Response(200, text=self.body_override or html or page("search_empty.html"))
        if path == "/Icerik/5406/kurul-karar-ozetleri":
            number = int(params.get("page", 1))
            html = self.list_pages.get(number) or (self.list_pages[max(self.list_pages)] if self.list_pages else "")
            return httpx.Response(200, text=self.body_override or html)
        if path in self.details:
            return httpx.Response(200, text=self.details[path])
        if path == "/":
            return httpx.Response(200, text=page("home.html"))
        return httpx.Response(302, headers={"location": "https://www.kvkk.gov.tr/"})

    def client(self, **kwargs) -> KvkkKurulClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler), follow_redirects=True)
        kwargs.setdefault("min_interval", 0)
        return KvkkKurulClient(client=http, to_markdown=fake_markdown, **kwargs)


def synthetic_site() -> Site:
    """3 sayfalık liste: 2024 ve 2025 kararları, bir tarihsiz eski özet."""
    site = Site()
    p1 = [row(1, 5, 3, 2025), row(2, 7, 1, 2025), row(3, 9, 12, 2024)]
    p2 = [row(4, 3, 11, 2024), row(5, 8, 8, 2024)]
    p3 = [row(6, 1, 2, 2023), ("Eski Konu Başlığı (tarihsiz)", "https://www.kvkk.gov.tr/Icerik/5408/eski")]
    site.list_pages = {1: listing(p1, 1, 3), 2: listing(p2, 2, 3), 3: listing(p3, 3, 3)}
    return site


# --- ayrıştırma (gerçek sayfalar) -----------------------------------------------------------------
def test_parse_real_list_page_reads_title_date_number_link_and_pager():
    parsed = kv.parse_listing(page("list_page1.html"), search=False)
    assert len(parsed["items"]) == 10 and parsed["current_page"] == 1 and parsed["last_page"] == 36
    first = parsed["items"][0]
    assert first["icerik_id"] == ID_2196 and first["url"] == URL_2196
    assert first["karar_no"] == "2024/2196" and first["karar_tarihi"] == "2024-12-26"
    assert first["baslik"].startswith("“") or first["baslik"].startswith('"')
    assert "Karar Özeti" in first["baslik"] and parsed["total"] is None
    # "tarih" ve "tarihli" yazımlarının ikisi de okunur
    assert all(i["karar_tarihi"] and i["karar_no"] for i in parsed["items"])


def test_parse_last_page_has_undated_legacy_summaries():
    parsed = kv.parse_listing(page("list_last.html"), search=False)
    assert parsed["current_page"] == 36 and parsed["last_page"] == 36 and len(parsed["items"]) == 9
    assert all(i["karar_tarihi"] is None and i["karar_no"] is None for i in parsed["items"])
    assert all(i["url"].startswith("https://www.kvkk.gov.tr/Icerik/") for i in parsed["items"])


def test_parse_real_search_pages_total_and_paging():
    one = kv.parse_listing(page("search_fidye_p1.html"), search=True)
    two = kv.parse_listing(page("search_fidye_p2.html"), search=True)
    assert one["total"] == 11 and len(one["items"]) == 8 and one["last_page"] == 2 and one["current_page"] == 1
    assert two["total"] == 11 and len(two["items"]) == 3 and two["current_page"] == 2


def test_parse_real_empty_search_is_a_genuine_empty_result():
    parsed = kv.parse_listing(page("search_empty.html"), search=True)
    assert parsed["items"] == [] and parsed["total"] == 0


def test_parse_decision_keeps_kunye_and_full_text():
    info = kv.parse_decision(page("detail_2024_2196.html"), ID_2196)
    assert info["karar_no"] == "2024/2196" and info["karar_tarihi"] == "2024-12-26"
    assert info["karar_tarihi_metin"] == "26/12/2024" and info["yayin_tarihi"].startswith("10 Ağustos 2026")
    assert info["konu_ozeti"].startswith("Plastik ev gereçleri")
    text = fake_markdown(info["body_html"])
    assert "250.000 TL idari para cezası" in text and "Karar No" in text and len(text) > 3000
    assert "Duyurular" not in text and "Etkinlikler" not in text  # menü/yan panel girmez


def test_parse_second_real_decision_keeps_kunye_and_closing_sentence():
    info = kv.parse_decision(page("detail_2024_592.html"), 0)
    assert info["karar_no"] == "2024/592" and info["karar_tarihi"] == "2024-04-18"
    assert info["karar_tarihi_metin"] == "18/04/2024"
    assert info["konu_ozeti"].startswith("Veri sorumlusu banka çalışanı")
    text = fake_markdown(info["body_html"])
    assert "Karar No" in text and "Konu Özeti" in text and len(text) > 2500
    assert text.rstrip().endswith("karar verilmiştir.")  # metin sonuna kadar eksiksiz
    assert "Duyurular" not in text


def test_parse_legacy_decision_without_kunye_table():
    info = kv.parse_decision(page("detail_old.html"), 5408)
    assert info["karar_no"] == "" and info["karar_tarihi"] is None and info["yayin_tarihi"].startswith("2 Ağustos 2018")
    assert "sağlık raporunun" in fake_markdown(info["body_html"])


def test_title_kunye_variants():
    assert kv.title_kunye("X hakkında Kurulun 08/08/2024 Tarihli ve 2024/1350 Sayılı Karar Özeti") == ("2024-08-08", "2024/1350")
    assert kv.title_kunye("X Kurulun 28/03/2025 tarih ve 2025/601 sayılı Karar Özeti") == ("2025-03-28", "2025/601")
    # Gerçek sayfada bazı başlıklar noktalı tarih kullanır (07.11.2024)
    assert kv.title_kunye("X Kurulunun 07.11.2024 tarih ve 2024/1898 sayılı Karar Özeti") == ("2024-11-07", "2024/1898")
    assert kv.title_kunye("Eski başlık") == (None, None)
    assert kv.title_kunye("31/02/2024 tarihli ve 2024/1 sayılı")[0] is None  # geçersiz tarih uydurulmaz
    # Konu kısmında başka tarih ve numara geçse de künye başlığın sonundaki karar künyesidir.
    decoy = (
        "“15/03/2023 tarihli ihlal bildirimi ve 2016/679 sayılı Tüzük kapsamında şikâyet” hakkında Kişisel Verileri "
        "Koruma Kurulunun 26/12/2024 tarihli ve 2024/2196 sayılı Karar Özeti"
    )
    assert kv.title_kunye(decoy) == ("2024-12-26", "2024/2196")


# --- yerleşim değişikliği / captcha / hata --------------------------------------------------------
def test_layout_changes_are_explicit_not_empty():
    renamed = page("list_page1.html").replace('class="members"', 'class="kararlar"')
    with pytest.raises(KvkkError) as exc:
        kv.parse_listing(renamed, search=False)
    assert exc.value.code == "kvkk_layout_changed"
    no_total = page("search_fidye_p1.html").replace("Toplam:", "Sayı:")
    with pytest.raises(KvkkError) as exc:
        kv.parse_listing(no_total, search=True)
    assert exc.value.code == "kvkk_layout_changed"
    unreadable = page("search_fidye_p1.html").replace("<h2>", "<h3>").replace("</h2>", "</h3>")
    with pytest.raises(KvkkError) as exc:  # toplam 11 diyor ama satır okunamıyor
        kv.parse_listing(unreadable, search=True)
    assert exc.value.code == "kvkk_layout_changed"
    empty_list = listing([], 1, 1)  # liste sayfası boş olamaz
    with pytest.raises(KvkkError) as exc:
        kv.parse_listing(empty_list, search=False)
    assert exc.value.code == "kvkk_layout_changed"
    with pytest.raises(KvkkError) as exc:
        kv.parse_decision(page("detail_2024_2196.html").replace("news__detail-article", "x"), ID_2196)
    assert exc.value.code == "kvkk_layout_changed"


CAPTCHA_PAGE = '<html><body><div class="g-recaptcha" data-sitekey="x"></div><p>Robot olmadığınızı doğrulayın</p></body></html>'


def test_captcha_is_reported_not_bypassed():
    for call in (
        lambda: kv.parse_listing(CAPTCHA_PAGE, search=True),
        lambda: kv.parse_decision(CAPTCHA_PAGE, 1),
    ):
        with pytest.raises(KvkkError) as exc:
            call()
        assert exc.value.code == "human_verification_required" and "tarayıcıyla" in exc.value.message


@pytest.mark.asyncio
async def test_captcha_and_challenge_status_through_client():
    site = Site()
    site.status, site.body_override = 403, "<html>Just a moment... cf-challenge</html>"
    with pytest.raises(KvkkError) as exc:
        await site.client().search("fidye")
    assert exc.value.code == "human_verification_required"
    site.status, site.body_override = 500, "hata"
    with pytest.raises(KvkkError) as exc:
        await site.client().search("fidye")
    assert exc.value.code == "kvkk_http_error" and "500" in exc.value.message
    site.status, site.body_override = 200, CAPTCHA_PAGE
    site.search_pages = {}
    with pytest.raises(KvkkError) as exc:
        await site.client().search("fidye")
    assert exc.value.code == "human_verification_required"


# --- arama ---------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_keyword_search_pages_cache_and_second_search_makes_no_requests():
    site = Site()
    site.search_pages = {("fidye", 1): page("search_fidye_p1.html"), ("fidye", 2): page("search_fidye_p2.html")}
    client = site.client()
    first = await client.search("fidye")
    assert first["total_records"] == 11 and len(first["results"]) == 10 and first["has_more"] and first["total_pages"] == 2
    assert first["from_cache"] is False and len(site.requests) == 2
    assert first["results"][0]["karar_no"] == "2025/601" and first["results"][0]["karar_tarihi"] == "2025-03-28"
    assert all(r["url"].startswith("https://www.kvkk.gov.tr/Icerik/") and r["baslik"] for r in first["results"])
    second = await client.search("  FIDYE ", page=2)
    assert len(second["results"]) == 1 and not second["has_more"] and second["from_cache"] is True
    assert len(site.requests) == 2  # ikinci arama ağa gitmedi
    assert "q=fidye" in site.requests[0] and "parent=5406" in site.requests[0]
    with pytest.raises(KvkkError) as exc:
        await client.search("fidye", page=3)
    assert exc.value.code == "page_not_found"
    await client.aclose()


@pytest.mark.asyncio
async def test_cache_survives_new_client_via_sqlite_and_expires_after_a_day(tmp_path):
    cache = IctihatCache(tmp_path / "cache.sqlite")
    site = Site()
    site.search_pages = {("fidye", 1): page("search_fidye_p1.html"), ("fidye", 2): page("search_fidye_p2.html")}
    await site.client(cache=cache).search("fidye")
    assert len(site.requests) == 2
    again = await site.client(cache=cache).search("fidye")  # yeni istemci, aynı veritabanı
    assert again["from_cache"] is True and len(site.requests) == 2
    # Bellek önbelleği: 24 saat geçince yeniden okunur.
    now = [1000.0]
    timed = Site()
    timed.search_pages = site.search_pages
    client = timed.client(clock=lambda: now[0])
    await client.search("fidye")
    now[0] += kv.CACHE_TTL_S - 60
    await client.search("fidye")
    assert len(timed.requests) == 2
    now[0] += 120
    refreshed = await client.search("fidye")
    assert refreshed["from_cache"] is False and len(timed.requests) == 4


@pytest.mark.asyncio
async def test_real_empty_result_says_so():
    site = Site()  # tanımsız sorgu: gerçek "Toplam: 0" sayfası
    result = await site.client().search("zzzqqqxx")
    assert result["results"] == [] and result["total_records"] == 0 and "bulunamadı" in result["note"]
    assert result["has_more"] is False


@pytest.mark.asyncio
async def test_plain_listing_uses_one_request_and_site_pagination():
    site = Site()
    site.list_pages = {1: page("list_page1.html"), 36: page("list_last.html")}
    client = site.client()
    result = await client.search("")
    assert len(result["results"]) == 10 and result["page"] == 1 and result["total_pages"] == 36 and result["has_more"]
    assert len(site.requests) == 1 and "page=1" in site.requests[0]
    await client.search("")
    assert len(site.requests) == 1  # önbellek
    last = await client.search("", page=36)
    assert last["has_more"] is False and len(last["results"]) == 9
    # Sitenin son sayfaya sıkıştırdığı (etkin sayfa yok) istek yanlış sayfa olarak reddedilir.
    site.list_pages[40] = page("list_last.html").replace("page-item active", "page-item")
    with pytest.raises(KvkkError) as exc:
        await client.search("", page=40)
    assert exc.value.code == "page_not_found"


@pytest.mark.asyncio
async def test_date_and_year_filters_walk_list_and_report_undated():
    site = synthetic_site()
    client = site.client()
    y2024 = await client.search("", yil=2024)
    assert [r["karar_no"] for r in y2024["results"]] == ["2024/3", "2024/4", "2024/5"]
    assert y2024["total_records"] == 3 and "1 kaydın başlığında karar tarihi yok" in y2024["note"]
    assert len(site.requests) == 3  # üç liste sayfası gezildi
    window = await client.search("", baslangic_tarihi="2024-11-01", bitis_tarihi="09.12.2024")
    assert [r["karar_no"] for r in window["results"]] == ["2024/3", "2024/4"] and window["from_cache"] is True
    assert len(site.requests) == 3
    both = await client.search("", yil="2025", baslangic_tarihi="2025-02-01")
    assert [r["karar_no"] for r in both["results"]] == ["2025/1"]
    none = await client.search("", yil=2022)
    assert none["results"] == [] and "bulunamadı" in none["note"]
    await client.aclose()


@pytest.mark.asyncio
async def test_filters_apply_to_keyword_search_too():
    site = Site()
    site.search_pages = {("veri", 1): listing([row(1, 5, 3, 2025), row(2, 7, 1, 2023)], 1, 1, total=2)}
    result = await site.client().search("veri", yil=2025)
    assert [r["karar_no"] for r in result["results"]] == ["2025/1"] and result["total_records"] == 1


@pytest.mark.asyncio
async def test_invalid_arguments_are_rejected():
    client = Site().client()
    for kwargs in (
        {"yil": "1999"}, {"yil": "abcd"}, {"baslangic_tarihi": "yarin"},
        {"baslangic_tarihi": "2025-01-02", "bitis_tarihi": "2025-01-01"}, {"page": 0},
    ):
        with pytest.raises(ValueError):
            await client.search("x", **kwargs)


# --- getirme -------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_get_document_returns_kunye_hash_pages_and_full_text(monkeypatch):
    site = Site()
    site.details["/Icerik/8870/2024-2196"] = page("detail_2024_2196.html")
    client = site.client()
    doc = await client.get_document(url=URL_2196)
    assert doc["karar_no"] == "2024/2196" and doc["karar_tarihi"] == "2024-12-26" and doc["icerik_id"] == ID_2196
    assert doc["source_url"] == URL_2196 and len(doc["sha256"]) == 64 and doc["page_number"] == 1
    assert doc["markdown_content"].startswith("# ") and "Yayınlanma Tarihi:" in doc["markdown_content"]
    assert "250.000 TL idari para cezası" in doc["markdown_content"]  # tek sayfada tam metin
    assert doc["total_characters"] == len(doc["markdown_content"]) and not doc["is_paginated"]
    # Çok sayfalı: parçalar birleşince tam metin, her sayfada aynı sha256.
    monkeypatch.setattr(kv, "PAGE_CHARS", 2500)
    first = await client.get_document(url=URL_2196)
    assert first["is_paginated"] and first["total_pages"] >= 3
    parts = [first["markdown_content"]]
    for number in range(2, first["total_pages"] + 1):
        part = await client.get_document(url=URL_2196, page_number=number)
        assert part["sha256"] == first["sha256"] and part["total_pages"] == first["total_pages"]
        parts.append(part["markdown_content"])
    assert "".join(parts) == doc["markdown_content"]
    with pytest.raises(KvkkError) as exc:
        await client.get_document(url=URL_2196, page_number=99)
    assert exc.value.code == "page_not_found"


@pytest.mark.asyncio
async def test_get_document_by_icerik_id_uses_listing_to_find_url():
    site = synthetic_site()
    site.details["/Icerik/9004/2024-4"] = page("detail_2024_2196.html")
    client = site.client()
    doc = await client.get_document(icerik_id=9004)
    assert doc["icerik_id"] == 9004 and doc["source_url"].endswith("/Icerik/9004/2024-4")
    with pytest.raises(KvkkError) as exc:
        await client.get_document(icerik_id="123456")
    assert exc.value.code == "not_found"
    with pytest.raises(ValueError):
        await client.get_document(icerik_id="abc")


@pytest.mark.asyncio
async def test_unknown_or_redirected_page_is_not_returned_as_a_decision():
    site = Site()
    with pytest.raises(KvkkError) as exc:  # site var olmayan içeriği ana sayfaya yönlendirir
        await site.client().get_document(url="https://www.kvkk.gov.tr/Icerik/99999999/yok")
    assert exc.value.code == "not_found"
    site.details["/Icerik/9046/duyuru"] = page("detail_2024_2196.html").replace("/Icerik/5406/", "/Icerik/2015/")
    with pytest.raises(KvkkError) as exc:  # kurul karar özeti bölümünden değil
        await site.client().get_document(url="https://www.kvkk.gov.tr/Icerik/9046/duyuru")
    assert exc.value.code == "not_a_decision_summary"
    for bad in ("https://example.com/Icerik/1/x", "http://www.kvkk.gov.tr/Icerik/1/x", "https://www.kvkk.gov.tr/Icerik/1"):
        with pytest.raises(ValueError):
            await site.client().get_document(url=bad)
    with pytest.raises(ValueError):
        await site.client().get_document()


@pytest.mark.asyncio
async def test_old_summary_without_table_still_returns_text():
    site = Site()
    site.details["/Icerik/5408/" + URL_OLD.rsplit("/", 1)[1]] = page("detail_old.html")
    doc = await site.client().get_document(url=URL_OLD)
    assert doc["icerik_id"] == 5408 and "karar_no" not in doc and "sağlık raporunun" in doc["markdown_content"]
    assert doc["yayin_tarihi"].startswith("2 Ağustos 2018")


# --- istemci davranışı ----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_request_pacing_honest_identity_and_tls_verification_stays_on():
    seen = []

    def handler(request):
        seen.append(request.headers.get("user-agent"))
        return httpx.Response(200, text=page("search_empty.html"))

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={"User-Agent": kv.USER_AGENT})
    client = KvkkKurulClient(client=http, min_interval=0.3, to_markdown=fake_markdown)
    start = time.monotonic()
    await client._request(kv.LIST_URL)
    await client._request(kv.LIST_URL)
    assert time.monotonic() - start >= 0.2  # Windows saat çözünürlüğüne pay
    assert seen[0].startswith("MVE-hukuki-arastirma") and "Mozilla" not in seen[0]
    source = (Path(kv.__file__)).read_text(encoding="utf-8")
    assert "verify=False" not in source and "CERT_NONE" not in source and "check_hostname = False" not in source
    await client.aclose()


@pytest.mark.asyncio
async def test_timeout_budget_returns_partial_and_resumes_from_cached_pages(monkeypatch):
    site = synthetic_site()
    client = site.client()
    monkeypatch.setattr(kv, "SOFT_BUDGET_S", -1.0)  # ilk sayfadan sonra süre dolmuş say
    cut = await client.search("", yil=2024)
    assert cut["incomplete"] is True and "Süre sınırı" in cut["note"] and len(site.requests) == 1
    monkeypatch.setattr(kv, "SOFT_BUDGET_S", 90.0)
    full = await client.search("", yil=2024)
    assert "incomplete" not in full and full["total_records"] == 3  # 2024: 3, 4 ve 5 numaralı özetler
    assert len(site.requests) == 3  # sayfa 1 önbellekteydi: yalnız 2 ve 3 istendi
    again = await client.search("", yil=2024)
    assert again["from_cache"] is True and len(site.requests) == 3
    await client.aclose()


@pytest.mark.asyncio
async def test_result_cap_is_flagged_with_site_total(monkeypatch):
    site = synthetic_site()
    monkeypatch.setattr(kv, "MAX_LIST_PAGES", 2)
    result = await site.client().search("", yil=2024)
    assert result["incomplete"] is True and "yalnız ilk 2 sayfa" in result["note"]
    assert result["site_total"] is None or isinstance(result["site_total"], int)


@pytest.mark.asyncio
async def test_expired_memory_entries_are_dropped_and_memory_is_bounded(monkeypatch):
    now = [1000.0]
    client = synthetic_site().client(clock=lambda: now[0])
    monkeypatch.setattr(kv, "MEMORY_CACHE_MAX", 3)
    for n in range(5):
        await client._cache_put(f"k{n}", {"fetched_at": "x"})
    assert len(client._memory) == 3 and "k0" not in client._memory
    now[0] += kv.CACHE_TTL_S + 1
    assert await client._cache_get("k4") is None and "k4" not in client._memory


# --- araçlar ve sunucu ----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_registered_tools_return_errors_as_data():
    site = Site()
    site.search_pages = {("fidye", 1): page("search_fidye_p1.html"), ("fidye", 2): page("search_fidye_p2.html")}
    site.details["/Icerik/8870/2024-2196"] = page("detail_2024_2196.html")
    app = FastMCP("t")
    register_kvkk(app, client_factory=lambda: site.client())
    async with Client(app) as client:
        ok = (await client.call_tool("search_kvkk_kurul_decisions", {"keywords": "fidye"})).data
        assert ok["total_records"] == 11 and ok["results"][0]["karar_no"] == "2025/601"
        yearly = (await client.call_tool("search_kvkk_kurul_decisions", {"keywords": "fidye", "yil": 2024})).data
        assert yearly["total_records"] == 5 and all(r["karar_tarihi"].startswith("2024") for r in yearly["results"])
        assert "özet" in ok["source_note"].lower()  # arama çıktısı da bunların ÖZET olduğunu söyler
        with pytest.raises(Exception):  # "query" takma adı kaldırıldı: tek yol keywords
            await client.call_tool("search_kvkk_kurul_decisions", {"query": "fidye"})
        bad = (await client.call_tool("search_kvkk_kurul_decisions", {"keywords": "x", "yil": "1900"})).data
        assert bad["error"] == "invalid_argument"
        doc = (await client.call_tool("get_kvkk_kurul_document_markdown", {"url": URL_2196})).data
        assert doc["karar_no"] == "2024/2196" and doc["markdown_content"]
        missing = (await client.call_tool("get_kvkk_kurul_document_markdown", {})).data
        assert missing["error"] == "invalid_argument"
        gone = (await client.call_tool("get_kvkk_kurul_document_markdown",
                                       {"url": "https://www.kvkk.gov.tr/Icerik/99999999/yok"})).data
        assert gone["error"] == "not_found"

    def boom(request):
        raise httpx.ConnectError("down")

    down = KvkkKurulClient(client=httpx.AsyncClient(transport=httpx.MockTransport(boom)), min_interval=0)
    broken = Site()
    broken.body_override = "<html><body>Bakımdayız</body></html>"
    app2 = FastMCP("t2")
    register_kvkk(app2, client_factory=lambda: down)
    async with Client(app2) as client:
        assert (await client.call_tool("search_kvkk_kurul_decisions", {"keywords": "x"})).data["error"] == "kvkk_unreachable"
    app3 = FastMCP("t3")
    register_kvkk(app3, client_factory=lambda: broken.client())
    async with Client(app3) as client:
        data = (await client.call_tool("search_kvkk_kurul_decisions", {"keywords": "x"})).data
        assert data["error"] == "kvkk_layout_changed"
        data = (await client.call_tool("search_kvkk_kurul_decisions", {})).data
        assert data["error"] == "kvkk_layout_changed"


@pytest.mark.asyncio
async def test_real_server_routes_kvkk_to_hidden_tools_and_keeps_tool_count(monkeypatch):
    monkeypatch.delenv("MVE_DISABLED_SOURCES", raising=False)  # yerel .env'e bağlı kalmasın
    from hukuki_mcp.compact import HIDDEN_TOOLS
    from hukuki_mcp.server import app
    from hukuki_mcp.source_policy import disabled_sources
    from hukuki_mcp.tools_v2 import INSTITUTIONS

    assert "kvkk" not in disabled_sources() and not disabled_sources()
    search, key, get = INSTITUTIONS["kvkk"]
    assert (search, key, get) == ("search_kvkk_kurul_decisions", "keywords", "get_kvkk_kurul_document_markdown")
    tools = await app.get_tools()
    assert search in tools and get in tools and search in HIDDEN_TOOLS and get in HIDDEN_TOOLS
    assert "search_kvkk_decisions" not in tools and "get_kvkk_document_markdown" not in tools
    assert set(tools[search].parameters["properties"]) >= {"keywords", "yil", "baslangic_tarihi", "bitis_tarihi", "page"}
    assert set(tools[get].parameters["properties"]) == {"url", "icerik_id", "page_number"}
    async with Client(app) as client:
        names = {t.name for t in await client.list_tools()}
    assert search not in names and get not in names and len(names) == 19


def test_kvkk_ssl_context_sabit_ara_sertifika():
    import ssl
    from hukuki_mcp import kvkk_kurul

    context = kvkk_kurul.kvkk_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_kvkk_ssl_context_parmak_izi_uyusmazsa_reddeder(tmp_path):
    import pytest
    from hukuki_mcp import kvkk_kurul

    bozuk = tmp_path / "x.pem"
    bozuk.write_text(kvkk_kurul.CERT_FILE.read_text(encoding="ascii"), encoding="ascii")
    pytest.importorskip("ssl")
    original = kvkk_kurul.CERT_SHA256
    kvkk_kurul.CERT_SHA256 = "0" * 64
    try:
        with pytest.raises(ValueError, match="kvkk_cert_invalid"):
            kvkk_kurul.kvkk_ssl_context(bozuk)
    finally:
        kvkk_kurul.CERT_SHA256 = original
