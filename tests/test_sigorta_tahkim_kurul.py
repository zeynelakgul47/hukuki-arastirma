"""Sigorta Tahkim Hakem Karar Dergisi istemcisi: sentetik dergi metinleri/PDF'leri ve sahte site ile, ağ çağrısı olmadan."""

import asyncio
import hashlib
import io
import json
import ssl
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client, FastMCP

import hukuki_mcp.server  # noqa: F401 - vendor yolunu ekler ve gerçek PDF hattını bağlar
from hukuki_mcp import sigorta_tahkim_kurul as st
from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.sigorta_tahkim_kurul import (
    SigortaTahkimClient,
    SigortaTahkimError,
    find_headings,
    normalize_karar_no,
    normalize_text,
    parse_home_links,
    register_sigorta_tahkim,
    split_issue,
)
from hukuki_mcp.supplement import Supplement

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "mevzuat-mcp"))
import bedesten_client  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "sigorta_tahkim"
FAKE = b"%PDF-fake\n"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", None)
    monkeypatch.setattr(st, "SEED_LATEST", 0)  # test sitelerinde yalnız ilan edilen sayı aranır
    # Sentetik karar gövdeleri kısa: içindekiler yakınlık eşiği testlerde kapalı; içindekiler testleri gerçek eşiği açıkça kurar.
    monkeypatch.setattr(st, "_TOC_GAP", 10)
    monkeypatch.setattr(st, "_TOC_REGION_GAP", 10)


def pages_text(pages):
    total = len(pages)
    return "\n\n".join(f"--- Sayfa {i}/{total} ---\n{body}" for i, body in enumerate(pages, 1))


COVER = ["[Sayfa 1: metin okunamadı]", "[Sayfa 2: metin okunamadı]"]
LONG_TAIL = "Değer kaybı hesaplanmıştır. " * 1000  # ~28.000 karakter: 3 sayfa


def issue5() -> str:
    """Güncel sayı: 3 karar, bölüm başlıkları, atıf satırı, sayfa sınırında bölüm başlığı."""
    return pages_text(
        [
            *COVER,
            "3 \nI. KASKO POLİÇESİNDEN DOĞAN UYUŞMAZLIKLARA İLİŞKİN\n\nKARARLAR\n"
            "15.06.2026 Tarih ve K-2026/343892 Sayılı Hakem Kararı\n1. BAŞVURU KONUSU\n"
            "Kasko poliçesi pert total rayiç değer uyuşmazlığı. Komisyon'un\n"
            "10.05.2020 Tarih ve K-2020/999 Sayılı Hakem Kararı\nile verdiği karar atıf yapılır "
            "(Yargıtay 17. HD 29.05.2017 Tarih ve E 2016/14573 sayılı kararı).\n",
            "4\nBaşvuru sahibi avans faizi talep etmiştir. Kasko bedeli ödenmelidir.\n",
            "5\nII. KARAYOLLARI MOTORLU ARAÇLAR ZORUNLU MALİ SORUMLULUK (TRAFİK) SİGORTASI POLİÇESİNDEN DOĞAN "
            "UYUŞMAZLIKLARA İLİŞKİN KARARLAR\n16/06/2026 Tarih ve K-2026/342369 Sayılı Hakem Kararı (Trafik)\n"
            "ZMSS değer kaybı talebi. " + LONG_TAIL + "\n",
            "6\nIV. SİGORTA POLİÇELERİNDEN DOĞAN UYUŞMAZLIKLAR İLE İLGİLİ\nVERİLEN İTİRAZ KARARLARI\n"
            "19.06.2026 Tarihli ve 2026/İHK-51336 Sayılı İtiraz Hakem Heyeti Kararı (Kasko)\n"
            "İtiraz hakem heyeti kasko pert değer kaybı itirazını reddetmiştir.\n",
        ]
    )


def issue3() -> str:
    """2025: eski biçim künyeler (K.2025/ 22222, Heyeti), sayfa üst bilgisinde tekrar eden künye, aynı numara iki kez."""
    return pages_text(
        [
            *COVER,
            "I. KASKO POLİÇESİNDEN DOĞAN UYUŞMAZLIKLARA İLİŞKİN KARARLAR\n"
            "12.03.2025 Tarih ve K-2025/11111 Sayılı Hakem Kararı\nSigorta kasko hırsızlık teminatı değerlendirilmiştir.\n",
            "13.03.2025 tarih ve K.2025/ 22222 sayılı Hakem Heyeti Kararı.\nTrafik sigortası tazminatı.\n",
            "13.03.2025 tarih ve K.2025/ 22222 sayılı Hakem Heyeti Kararı.\nKarar gerekçesi devam eder: maluliyet.\n",
            "20.03.2025 Tarih - K-2025/11111 Sayılı Hakem Kararı\nAynı numaralı ikinci kayıt: nakliyat sigortası.\n",
        ]
    )


def issue1() -> str:
    return pages_text(
        [
            *COVER,
            "I. KASKO POLİÇESİNDEN DOĞAN UYUŞMAZLIKLARA İLİŞKİN KARARLAR\n"
            "05.02.2024 Tarih ve K-2024/1111 Sayılı Hakem Kararı\nKasko hırsızlık teminatı reddedilmiştir.\n"
            "06/02/2024 Tarih ve K-2024/2222 Sayılı Hakem Kararı\nDestekten yoksun kalma tazminatı hesaplanmıştır.\n",
        ]
    )


def issue2_unsplit() -> str:
    return pages_text([*COVER, "Künyesiz bir derleme: yalnızca açıklama metni, hakem kararı künyesi yok. Kasko genel şartları."])


def issues(extra=None):
    out = {1: issue1(), 2: issue2_unsplit(), 3: issue3(), 5: issue5()}
    out.update(extra or {})
    return out


def fake_convert(data: bytes):
    text = data[len(FAKE):].decode("utf-8")
    pages = text.count("--- Sayfa ")
    unread = text.count("metin okunamadı")
    return text, {"text_source": "pdf_text", "pdf_pages": pages, "ocr_pages": 0, "pages_read": pages - unread}


def fake_fields(doc):
    return {"ocr": True, "ocr_warning": "OCR uyarısı"} if doc.text_source == "ocr" else {}


def home_json(latest=5) -> str:
    return (FIX / "home_links.json").read_text(encoding="utf-8").replace("karardrgs66", f"karardrgs{latest}")


class Site:
    """www.sigortatahkim.org'u taklit eder: GetHomePageLinks + /content/CmsFiles/*.pdf."""

    def __init__(self, latest=5, texts=None):
        self.requests: list[tuple[str, str]] = []
        self.home = home_json(latest)
        self.home_status = 200
        self.files = {f"karardrgs{n}.pdf": FAKE + t.encode("utf-8") for n, t in (texts or issues()).items()}
        self.forced: dict[str, httpx.Response] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if request.url.host != "www.sigortatahkim.org":
            return httpx.Response(200, content=b"%PDF-1.4 evil", headers={"content-type": "application/pdf"})
        if path in self.forced:
            return self.forced[path]
        if path == "/LinkBox/GetHomePageLinks":
            return httpx.Response(self.home_status, text=self.home, headers={"content-type": "application/json; charset=utf-8"})
        name = path.rsplit("/", 1)[-1]
        if path.startswith("/content/CmsFiles/") and name in self.files:
            return httpx.Response(200, content=self.files[name], headers={"content-type": "application/pdf"})
        return httpx.Response(404, text="Not Found")

    def count(self, method, name=None):
        return sum(1 for m, p in self.requests if m == method and (name is None or p.endswith(name)))

    def client(self, supplement, **kwargs) -> SigortaTahkimClient:
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler),
            follow_redirects=True,
            event_hooks={"request": [st.guard_request]},
        )
        kwargs.setdefault("min_interval", 0)
        kwargs.setdefault("pdf_to_text", fake_convert)
        kwargs.setdefault("pdf_fields", fake_fields)
        return SigortaTahkimClient(client=http, supplement=supplement, **kwargs)


@pytest.fixture
def supplement(tmp_path):
    return Supplement(tmp_path / "canli-ek-index.sqlite")


async def full_index(site, supplement, **kwargs):
    client = site.client(supplement, **kwargs)
    status = await client.ensure_index(budget=600)
    return client, status


# --- künye bölme (saf) ----------------------------------------------------------------------------------
HEADING_LINES = [
    ("15.06.2026 Tarih ve K-2026/343892 Sayılı Hakem Kararı", "K-2026/343892", "2026-06-15", "hakem_karari"),
    ("13/02/2024 Tarihli – K-2024/73378 Hakem Kararı", "K-2024/73378", "2024-02-13", "hakem_karari"),
    ("13,02,2024 Tarihli – K-2024/73378 Hakem Kararı", "K-2024/73378", "2024-02-13", "hakem_karari"),
    ("19.03.2022 Tarihli ve K-2022/1296 Sayılı Hakem Kararı", "K-2022/1296", "2022-03-19", "hakem_karari"),
    ("07.12.2022 Tarih - K-2022/321503 Sayılı Hakem Kararı", "K-2022/321503", "2022-12-07", "hakem_karari"),
    ("28/06/2021Tarih ve K-2021/86719Sayılı Hakem Kararı", "K-2021/86719", "2021-06-28", "hakem_karari"),
    ("14.11.2016 Tarih ve K–2016/32498 sayılı Hakem Kararı", "K-2016/32498", "2016-11-14", "hakem_karari"),
    ("17.03.2014 tarih ve K- 2014/3765 sayılı Hakem Kararı.", "K-2014/3765", "2014-03-17", "hakem_karari"),
    ("22.07.2013 tarih ve K.2013/1416 sayılı Hakem Kararı.", "K-2013/1416", "2013-07-22", "hakem_karari"),
    ("18/03/2024 Tarihli 2024/131252 Hakem Kararı", "K-2024/131252", "2024-03-18", "hakem_karari"),
    ("12/03/2024 TARİH VE 2024/125565 KARAR NUMARALI UYUŞMAZLIK HAKEM KARARI", "K-2024/125565", "2024-03-12", "hakem_karari"),
    ("04.04.2011 tarih ve K-2011/268 sayılı Hakem Heyeti Kararı", "K-2011/268", "2011-04-04", "hakem_heyeti_karari"),
    ("x 14.01.2011 Tarih ve K-2011/30 Sayılı Hakem Heyeti Kararı", "K-2011/30", "2011-01-14", "hakem_heyeti_karari"),
    ("3. 12.01.2022 Tarih ve K-2022/5134 Sayılı Hakem Kararı", "K-2022/5134", "2022-01-12", "hakem_karari"),
    ("20/12/2018 Tarih ve 2018/İHK-11290 sayılı İtiraz Hakem Heyeti Kararı(Kasko)", "2018/İHK-11290", "2018-12-20", "itiraz_hakem_heyeti_karari"),
    ("21.12.2016 Tarih ve 2016/İHK- 3472 Sayılı İtiraz Hakem Heyeti Kararı.", "2016/İHK-3472", "2016-12-21", "itiraz_hakem_heyeti_karari"),
    ("23.09.2014 Tarih ve İHK/615 Sayılı İtiraz Hakem Heyeti Kararı", "İHK/615", "2014-09-23", "itiraz_hakem_heyeti_karari"),
    ("29.12.2015 Tarih ve İHK.2015/İ-1557 sayılı İtiraz Hakem Heyeti Kararı", "İHK.2015/İ-1557", "2015-12-29", "itiraz_hakem_heyeti_karari"),
    ("04.11.2014 - 2014/İHK-688 Sayılı İtiraz hakem Heyeti Kararı", "2014/İHK-688", "2014-11-04", "itiraz_hakem_heyeti_karari"),
    ("13.04.2018 tarih ve K-2018/İHK-2548 Sayılı İtiraz Kararı (Hırsızlık)", "K-2018/İHK-2548", "2018-04-13", "itiraz_hakem_heyeti_karari"),
    ("18.05.2017 tarih ve 2017/İHK-1638 sayılı itiraz kararı", "2017/İHK-1638", "2017-05-18", "itiraz_hakem_heyeti_karari"),
    ("22.12.2025 Tarihli KIT/2025-3049 Sayılı İtiraz Hakem Heyeti Kararı", "KIT/2025-3049", "2025-12-22", "itiraz_hakem_heyeti_karari"),
    ("18/11/2015 tarih ve K-2015/12578 mümine Sayılı Hakem Kararı", "K-2015/12578", "2015-11-18", "hakem_karari"),
]


@pytest.mark.parametrize("line,no,tarih,tur", HEADING_LINES)
def test_kunye_variants_are_split_into_number_date_and_type(line, no, tarih, tur):
    text = f"Önceki kararın son cümlesi.\n{line}\nBaşlık sonrası metin.\n"
    heads = find_headings(text)
    assert len(heads) == 1, line
    assert (heads[0]["karar_no"], heads[0]["karar_tarihi"], heads[0]["karar_turu"]) == (no, tarih, tur)
    parts = split_issue(text)
    assert "".join(p["text"] for p in parts) == text
    assert [p["kind"] for p in parts] == ["dergi_ek", "karar"] and parts[1]["text"].startswith(line)


def test_kunye_field_drops_list_markers_but_text_keeps_every_character():
    text = "Önceki metin.\n2. 30.06.2011 tarih ve K-2011/542 sayılı Hakem Heyeti Kararı\nBaşvuruda Belirtilen Talep\n"
    head = find_headings(text)[0]
    assert head["kunye"] == "30.06.2011 tarih ve K-2011/542 sayılı Hakem Heyeti Kararı"
    assert split_issue(text)[1]["text"].startswith("2. 30.06.2011")  # madde numarası karar metninden atılmaz


def test_heading_without_number_is_kept_and_subject_in_parentheses_is_read():
    text = "Metin.\n23.06.2014 tarihli İtiraz Hakem Heyeti Kararı\nUyuşmazlık Konusu Olay\n"
    head = find_headings(text)[0]
    assert head["karar_no"] is None and head["karar_tarihi"] == "2014-06-23" and head["karar_turu"] == "itiraz_hakem_heyeti_karari"
    wrapped = "Metin.\n26.08.2019 Tarih ve 2019/İHK-10524 Sayılı İtiraz Hakem Heyeti Kararı (Mali\nSorumluluk)\nBaşlık sonu.\n"
    assert find_headings(wrapped)[0]["konu"] == "Mali Sorumluluk"
    assert find_headings("Metin.\n25.01.2024 Tarih ve K-2024/16937 Sayılı Hakem Kararı (Kasko İMM)\nx\n")[0]["konu"] == "Kasko İMM"


def test_citations_inside_the_text_are_not_headings():
    text = (
        "Gerekçe: Komisyon'un 28.09.2018 Tarih ve XXX Sayılı Hakem Kararı doğrultusunda,\n"
        "Yargıtay 17.HD 29.05.2017 Tarih ve E 2016/14573, K. 2017/6035 sayılı Kararı gereğince\n"
        "14.05.2015 Tarih ve 2015/K.4014 sayılı Hakem Heyeti Kararına karşı yapılan itirazların\n"
        "24.07.2019 tarih, 2019/E, 2019/K61842 sayılı Hakem Kararı’nın kaldırılmasına ve\n"
        "11/07/2024 Tarih ve K-2024/333216 Sayılı Hakem Kararı ile\n"
    )
    assert find_headings(text) == []
    # Cümle ortasında satırın tamamını kaplayan atıf: önceki satır noktasız, sonraki küçük harfle sürer.
    standalone = "Dosyada Komisyon'un\n11/07/2024 Tarih ve K-2024/333216 Sayılı Hakem Kararı\nile verilen karar vardır.\n"
    assert find_headings(standalone) == []


def test_split_is_lossless_and_keeps_headless_regions_as_dergi_ek():
    text = normalize_text(issue5())
    parts = split_issue(text)
    assert "".join(p["text"] for p in parts) == text  # metin kaybı yok
    assert [p["kind"] for p in parts] == ["dergi_ek", "karar", "karar", "karar"]
    cover, d1, d2, d3 = parts
    assert "metin okunamadı" in cover["text"] and cover["unreadable_pages"] == [1, 2] and "karar_no" not in cover
    assert (d1["karar_no"], d1["karar_tarihi"]) == ("K-2026/343892", "2026-06-15")
    assert (d2["karar_no"], d2["konu"]) == ("K-2026/342369", "Trafik")
    assert (d3["karar_no"], d3["karar_turu"]) == ("2026/İHK-51336", "itiraz_hakem_heyeti_karari")
    # atıf satırı karar metninin içinde kaldı
    assert "K-2020/999" in d1["text"] and "K-2020/999" not in [p.get("karar_no") for p in parts]
    # bölüm başlıkları önceki kararın sonunda kalmaz, kendi bölümünün ilk kararının başına alınır
    assert "I. KASKO" in d1["text"][:60] and "II. KARAYOLLARI" in d2["text"][:60] and "IV. SİGORTA" in d3["text"][:60]
    assert d2["text"].startswith("--- Sayfa 5/6 ---") and d3["text"].startswith("--- Sayfa 6/6 ---")  # sayfa başlığı yeni karara geçer
    assert not d1["text"].rstrip().endswith("KARARLAR") and d1["bolum"].startswith("I. KASKO")
    assert d2["bolum"].startswith("II. KARAYOLLARI") and d3["bolum"].endswith("İTİRAZ KARARLARI")
    # sayfa aralıkları dergi sayfalarından
    assert (d1["pdf_sayfa_baslangic"], d1["pdf_sayfa_bitis"]) == (3, 4) and d3["pdf_sayfa_baslangic"] == 6


def test_unsplittable_issue_is_kept_whole_as_dergi_ek():
    text = issue2_unsplit()
    parts = split_issue(text)
    assert len(parts) == 1 and parts[0]["kind"] == "dergi_ek" and parts[0]["text"] == text
    assert split_issue("") == []


def test_repeated_page_header_does_not_split_but_second_distinct_duplicate_does():
    text = normalize_text(issue3())
    parts = split_issue(text)
    assert "".join(p["text"] for p in parts) == text
    numbers = [p.get("karar_no") for p in parts if p["kind"] == "karar"]
    assert numbers == ["K-2025/11111", "K-2025/22222", "K-2025/11111"]  # üst bilgi tekrarı birleşti; aynı numaralı ikinci kayıt ayrı
    assert parts[2]["text"].count("K.2025/ 22222") == 2  # tekrar eden satır karar metninde duruyor


def test_normalization_only_removes_soft_hyphen_marks():
    assert normalize_text("kurulu\ufffeşuna ve ya\u00adzılı") == "kuruluşuna ve yazılı"
    assert normalize_text("Hepsi aynı kalır: 1.234,50 TL ‘XXX’") == "Hepsi aynı kalır: 1.234,50 TL ‘XXX’"
    assert normalize_karar_no("K - 2014 / 2114 sayılı".replace(" sayılı", "")) == "K-2014/2114"
    assert normalize_karar_no("2024/131252") == "K-2024/131252"
    assert normalize_karar_no("2024/İHK- 5", itiraz=True) == "2024/İHK-5"


# --- GetHomePageLinks ------------------------------------------------------------------------------------
def test_home_links_fixture_gives_latest_issue_and_ignores_other_links():
    found = parse_home_links(home_json(66))
    assert found["latest"] == 66 and found["dergi_url"].endswith("/content/CmsFiles/karardrgs66.pdf")
    assert found["bulten_url"].endswith("Bulten66.pdf")  # bülten okunmaz, yalnız bilgi
    assert parse_home_links("﻿" + home_json(70))["latest"] == 70  # BOM'lu gövde
    revised = home_json(66).replace("karardrgs66", "revizekd66")
    assert parse_home_links(revised)["latest"] == 66


@pytest.mark.parametrize(
    "body,code",
    [
        ("<html>Bakımdayız</html>", "sigorta_tahkim_layout_changed"),
        ('{"a": 1}', "sigorta_tahkim_layout_changed"),
        ("[1, 2]", "sigorta_tahkim_layout_changed"),
        ('[{"Title": "Duyurular", "Link": "/x"}]', "sigorta_tahkim_layout_changed"),
        ('[{"Title": "Güncel Karar Dergisi", "Link": "https://evil.example/karardrgs66.pdf"}]', "sigorta_tahkim_layout_changed"),
        ("<html><div class='g-recaptcha'>captcha</div></html>", "human_verification_required"),
    ],
)
def test_home_links_layout_change_and_captcha_are_explicit(body, code):
    with pytest.raises(SigortaTahkimError) as exc:
        parse_home_links(body)
    assert exc.value.code == code


def test_issue_file_names_prefer_revised_version_for_corrected_issues():
    assert st.issue_candidates(57) == ["revizekd57.pdf"]  # revize yoksa orijinale dönülmez (kişisel veri kaçağı)
    assert st.issue_candidates(61)[0] == "revizekd61.pdf" and st.issue_candidates(60)[0] == "revizekd60.pdf"
    assert st.issue_candidates(56) == ["karardrgs56.pdf", "revizekd56.pdf"]
    assert st.issue_candidates(66)[0] == "karardrgs66.pdf"
    with pytest.raises(ValueError):
        st.pdf_url("../etc/passwd")
    assert st.pdf_url("karardrgs4.pdf") == "https://www.sigortatahkim.org/content/CmsFiles/karardrgs4.pdf"


# --- indeksleme ---------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_full_index_reports_counts_unavailable_issue_and_unsplit_issue(supplement):
    site = Site()
    client, status = await full_index(site, supplement)
    assert status["latest_issue"] == 5 and status["indexed_issues"] == [1, 2, 3, 5]
    assert status["unavailable_issues"] == [4] and status["missing_issues"] == [] and status["complete"]
    records = client._records()
    assert records[5]["decisions"] == 3 and records[5]["dergi_ek_parts"] == 1 and records[5]["split_status"] == "split"
    assert records[2]["split_status"] == "unsplit" and records[2]["decisions"] == 0 and records[2]["parts"] == 1
    assert records[3]["duplicate_karar_no"] == ["K-2025/11111"]
    assert records[4]["status"] == "unavailable" and records[5]["pdf_file"] == "karardrgs5.pdf"
    # metin kaybı yok: kayıtlı parçaların birleşimi sayı metnidir ve özetle eşleşir
    parts = client._fetch_parts(None, 5, None)
    assert [p[1]["sira"] for p in parts] == [1, 2, 3, 4]
    whole = "".join(body for _, _, body in parts)
    assert hashlib.sha256(whole.encode()).hexdigest() == records[5]["text_sha256"] == hashlib.sha256(normalize_text(issue5()).encode()).hexdigest()
    # yalnız indirilen dosya adlarına istek gitti; 4. sayı için iki ad denendi
    assert site.count("GET", "karardrgs4.pdf") == 1 and site.count("GET", "revizekd4.pdf") == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_revised_file_is_preferred_and_used_as_fallback(supplement, monkeypatch):
    monkeypatch.setattr(st, "REVISED_ISSUES", frozenset({3}))
    site = Site()
    site.files["revizekd3.pdf"] = FAKE + issue1().encode()  # düzeltilmiş 3. sayı farklı içerik: bu kullanılmalı
    site.files["revizekd5.pdf"] = site.files.pop("karardrgs5.pdf")  # yalnız revizekd adıyla var: yedek ad
    client, status = await full_index(site, supplement)
    records = client._records()
    assert records[3]["pdf_file"] == "revizekd3.pdf" and records[3]["decisions"] == 2
    assert site.count("GET", "karardrgs3.pdf") == 0
    assert records[5]["pdf_file"] == "revizekd5.pdf" and status["indexed_issues"] == [1, 2, 3, 5]
    await client.aclose()


@pytest.mark.asyncio
async def test_second_run_makes_no_network_requests_when_index_is_complete(supplement):
    site = Site()
    client, _ = await full_index(site, supplement)
    before = len(site.requests)
    second = await client.search("kasko")
    # 0.4.14: okunamayan sayfalı sayı (partial_text) varsa incomplete True; ama indeks tam (missing_issues boş), ağ yok
    assert second["total_records"] >= 1 and not second["missing_issues"] and len(site.requests) == before
    fresh = site.client(supplement)  # yeni süreç/istemci: indeks ve günlük yoklama kaydı diskten gelir
    await fresh.search("kasko")
    assert len(site.requests) == before
    await client.aclose()
    await fresh.aclose()


@pytest.mark.asyncio
async def test_soft_budget_indexes_incrementally_and_resumes(supplement, monkeypatch):
    # Gerçek saat yerine sahte saat: her PDF dönüşümü 1 sn "sürer", bütçe 0.5 sn (yükte kararsızlaşmaz).
    fake_now = [0.0]

    def slow(data):
        fake_now[0] += 1.0
        return fake_convert(data)

    monkeypatch.setattr(st, "time", SimpleNamespace(time=time.time, monotonic=lambda: fake_now[0]))
    monkeypatch.setattr(st, "SOFT_BUDGET_S", 0.5)
    site = Site()
    client = site.client(supplement, pdf_to_text=slow)
    seen = []
    for _ in range(8):
        result = await client.search("kasko")
        seen.append(list(result["indexed_issues"]))
        if not result["missing_issues"]:
            break
        assert result["incomplete"] and "kaldığı yerden" in result["note"]
    assert not result["missing_issues"] and result["indexed_issues"] == [1, 2, 3, 5]
    assert len(seen) >= 3 and seen[0] == [5]  # önce en yeni sayı; her çağrı ilerler
    assert all(set(a) <= set(b) for a, b in zip(seen, seen[1:]))
    for name in ("karardrgs1.pdf", "karardrgs2.pdf", "karardrgs3.pdf", "karardrgs5.pdf"):
        assert site.count("GET", name) == 1  # hiçbir sayı iki kez indirilmedi
    await client.aclose()


@pytest.mark.asyncio
async def test_concurrent_calls_index_each_issue_once(supplement):
    site = Site()
    client = site.client(supplement)
    first, second = await asyncio.gather(client.search("kasko"), client.search("zmss"))
    assert first["indexed_issues"] == [1, 2, 3, 5] and second["indexed_issues"] == [1, 2, 3, 5]
    assert all(site.count("GET", f"karardrgs{n}.pdf") == 1 for n in (1, 2, 3, 5))
    await client.aclose()


@pytest.mark.asyncio
async def test_new_issue_is_found_once_a_day_via_home_links_and_probe(supplement):
    now = [1_000_000.0]
    site = Site(latest=5, texts=issues({6: issue1()}))
    client = site.client(supplement, clock=lambda: now[0])
    result = await client.search("kasko")
    assert result["latest_issue"] == 6 and 6 in result["indexed_issues"]  # ilan 5 diyor, 6. dosya var: yoklamayla bulundu
    assert site.count("GET", "GetHomePageLinks") == 1
    assert site.count("HEAD", "karardrgs6.pdf") == 1 and site.count("HEAD", "karardrgs7.pdf") == 1
    n = len(site.requests)
    now[0] += 3600  # aynı gün: yoklama yok
    await client.search("kasko")
    assert len(site.requests) == n
    now[0] += 24 * 3600  # bir gün sonra: bir kez daha ilan + yoklama
    site.files["karardrgs7.pdf"] = FAKE + issue1().encode()
    again = await client.search("kasko")
    assert again["latest_issue"] == 7 and 7 in again["indexed_issues"]
    assert site.count("GET", "GetHomePageLinks") == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_seed_latest_is_searched_when_home_links_are_unreadable(supplement, monkeypatch):
    monkeypatch.setattr(st, "SEED_LATEST", 3)
    site = Site(latest=5)
    site.home = "<html>Bakımdayız</html>"
    client = site.client(supplement)
    result = await client.search("kasko")
    assert result["latest_issue"] == 3 and result["indexed_issues"] == [1, 2, 3]  # yapı değişse de bilinen sayılar indekslenir
    assert result["index_errors"][0]["error"] == "sigorta_tahkim_layout_changed"
    n = len(site.requests)
    await client.search("kasko")
    assert len(site.requests) == n  # hata da saatte bir yoklanır, her çağrıda siteyi yormaz
    await client.aclose()


@pytest.mark.asyncio
async def test_reindexing_an_issue_replaces_old_parts_atomically(supplement):
    site = Site()
    client, _ = await full_index(site, supplement)
    assert len(client._fetch_parts(None, 5, None)) == 4
    site.files["karardrgs5.pdf"] = FAKE + issue1().encode()  # sayı yeniden yayımlandı: daha az karar
    await asyncio.to_thread(client._process, 5, "karardrgs5.pdf", st.pdf_url("karardrgs5.pdf"), site.files["karardrgs5.pdf"])
    assert [p[1].get("karar_no") for p in client._fetch_parts(None, 5, None)] == [None, "K-2024/1111", "K-2024/2222"]
    hits = (await client.search("zmss"))["results"]
    assert not [h for h in hits if h["dergi_sayisi"] == 5]  # eski parçalar FTS'te de kalmadı
    await client.aclose()


# --- arama ----------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_search_returns_kunye_passages_with_offsets_and_filters(supplement):
    site = Site()
    client, _ = await full_index(site, supplement)
    result = await client.search("kasko")
    assert result["kurum"] == "sigorta_tahkim" and result["from_index"] and "seçilmiş" in result["source_note"].lower()
    assert "tüm kararları değildir" in result["source_note"]
    ids = {r["id"] for r in result["results"]}
    assert "sigorta_tahkim:5:2" in ids  # 15.06.2026 K-2026/343892
    hit = next(r for r in result["results"] if r["id"] == "sigorta_tahkim:5:2")
    assert (hit["karar_no"], hit["karar_tarihi"], hit["dergi_sayisi"], hit["kind"]) == ("K-2026/343892", "2026-06-15", 5, "karar")
    assert hit["kunye"] == "15.06.2026 Tarih ve K-2026/343892 Sayılı Hakem Kararı"
    assert hit["get_parameters"] == {"karar_no": "K-2026/343892", "dergi_sayisi": 5, "sira": 2}
    # pasaj ofsetleri karar metninde gerçek dilimi gösterir
    body = client._fetch_parts("k-2026/343892", None, None)[0][2]
    passage = hit["passage"]
    assert body[passage["start"] : passage["end"]] == passage["text"] and "kasko" in passage["text"].lower()
    assert result["total_pages"] == 1 and result["page_size"] == 10 and not result["has_more"]


@pytest.mark.asyncio
async def test_year_issue_and_phrase_filters(supplement):
    site = Site()
    client, _ = await full_index(site, supplement)
    y2025 = await client.search("", yil=2025)
    assert {r["dergi_sayisi"] for r in y2025["results"]} == {3} and y2025["total_records"] == 3
    assert "yıl filtresinde" in y2025["note"]  # tarihsiz/dergi_ek bölümler filtre dışı
    y2026 = await client.search("itiraz", yil="2026")
    assert [r["karar_no"] for r in y2026["results"]] == ["2026/İHK-51336"]
    issue3_hits = await client.search("kasko", dergi_sayisi=3)
    assert {r["dergi_sayisi"] for r in issue3_hits["results"]} == {3}
    phrase = await client.search('"değer kaybı hesaplanmıştır"')
    assert [r["karar_no"] for r in phrase["results"]] == ["K-2026/342369"]
    both = await client.search("kasko OR zmss")
    assert both["total_records"] >= 3
    none = await client.search("olmayankelimexyz")
    assert none["total_records"] == 0 and none["results"] == [] and "bulunamadı" in none["note"]
    listing = await client.search("")  # anahtar kelimesiz: yeniden eskiye
    dates = [r["karar_tarihi"] for r in listing["results"] if r.get("karar_tarihi")]
    assert dates == sorted(dates, reverse=True) and listing["total_records"] == 12  # 8 karar + 4 dergi_ek
    # tarihsiz dergi_ek bölümleri de anahtar kelimeyle bulunur ve türü belirtilir
    ek = await client.search("künyesiz")
    assert ek["results"][0]["kind"] == "dergi_ek" and ek["results"][0]["get_parameters"] == {"dergi_sayisi": 2, "sira": 1}
    await client.aclose()


@pytest.mark.asyncio
async def test_pagination_and_invalid_arguments(supplement):
    site = Site()
    client, _ = await full_index(site, supplement)
    first = await client.search("", page=1)
    assert len(first["results"]) == 10 and first["has_more"] and first["total_pages"] >= 2
    second = await client.search("", page=2)
    assert not {r["id"] for r in first["results"]} & {r["id"] for r in second["results"]}
    with pytest.raises(SigortaTahkimError) as exc:
        await client.search("", page=99)
    assert exc.value.code == "page_not_found"
    for bad in ({"page": 0}, {"yil": 1900}, {"dergi_sayisi": "x"}, {"dergi_sayisi": 99999}, {"query": "a*b"}, {"query": 'unclosed "quote'}, {"query": "NOT x"}):
        with pytest.raises(ValueError):
            await client.search(**bad)
    await client.aclose()


@pytest.mark.asyncio
async def test_failed_issue_is_reported_not_hidden_and_not_retried_every_call(supplement):
    def convert(data):
        if "Kasko hırsızlık teminatı reddedilmiştir".encode() in data:  # 1. sayı
            raise ValueError("pdf_text_unavailable: PDF'in metin katmanı yok ve bu sunucuda OCR kurulu değil.")
        return fake_convert(data)

    site = Site()
    client = site.client(supplement, pdf_to_text=convert)
    result = await client.search("kasko")
    assert result["failed_issues"] == [1] and "OCR gerekir" in result["note"] and result["incomplete"] is True  # 0.4.14: okunamayan sayı = eksik sonuç
    assert result["index_errors"][0]["error"] == "pdf_text_unavailable"
    n = site.count("GET", "karardrgs1.pdf")
    again = await client.search("kasko")
    assert again["failed_issues"] == [1] and site.count("GET", "karardrgs1.pdf") == n  # günde bir yeniden denenir
    await client.aclose()


@pytest.mark.asyncio
async def test_unreadable_pages_inside_a_decision_are_flagged_as_partial(supplement):
    scanned = pages_text(
        [
            *COVER,
            "05.02.2024 Tarih ve K-2024/1111 Sayılı Hakem Kararı\nKasko metni başlar.\n",
            "[Sayfa 4: metin okunamadı]",
            "Karar sonu: kasko.\n",
        ]
    )
    site = Site(texts={1: scanned})
    client, status = await full_index(site, supplement)
    assert status["partial_text_issues"] == [1]
    result = await client.search("kasko")
    hit = result["results"][0]
    assert hit["partial_document"] is True and hit["unreadable_pages"] == [4] and "taranmış" in hit["warning"]
    assert "OCR gerekir" in result["note"]
    # sayı hiç bölünemiyorsa ve okunamayan sayfa içeriyorsa da eksik sayılır (kapak dışında bilgi olabilir)
    mostly_scanned = pages_text([*COVER, "Künyesiz metin, taranmış sayfalar var.", "[Sayfa 4: metin okunamadı]"])
    site2 = Site(texts={1: mostly_scanned})
    other, status2 = await full_index(site2, Supplement(supplement.path.with_name("b.sqlite")))
    assert status2["partial_text_issues"] == [1] and other._records()[1]["split_status"] == "unsplit"
    await other.aclose()
    doc = await client.get_document("K-2024/1111")
    assert doc["partial_document"] and "[Sayfa 4: metin okunamadı]" in doc["markdown_content"]
    await client.aclose()


@pytest.mark.asyncio
async def test_ocr_pages_label_only_the_parts_that_contain_them(supplement):
    def convert(data):
        text, info = fake_convert(data)
        return text, {**info, "text_source": "ocr", "ocr_pages": 1, "ocr_page_numbers": [3]}

    site = Site(texts={1: pages_text([*COVER, "05.02.2024 Tarih ve K-2024/1111 Sayılı Hakem Kararı\nKasko A.\n", "06.02.2024 Tarih ve K-2024/2222 Sayılı Hakem Kararı\nKasko B.\n"])})
    client, _ = await full_index(site, supplement, pdf_to_text=convert)
    result = await client.search("kasko")
    by_no = {r["karar_no"]: r for r in result["results"]}
    assert by_no["K-2024/1111"].get("ocr") is True and "ocr" not in by_no["K-2024/2222"]
    assert result["ocr_warning"] == "OCR uyarısı"
    assert (await client.get_document("K-2024/1111"))["ocr_warning"] == "OCR uyarısı"
    assert "ocr_warning" not in await client.get_document("K-2024/2222")
    await client.aclose()


# --- getirme ------------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_get_by_karar_no_returns_full_text_pages_and_hash(supplement):
    site = Site()
    client, _ = await full_index(site, supplement)
    full = client._fetch_parts("k-2026/342369", None, None)[0][2]
    assert len(full) > 25000
    pages, collected = [], ""
    first = await client.get_document("K-2026/342369")
    for number in range(1, first["total_pages"] + 1):
        doc = await client.get_document("K-2026/342369", page_number=number)
        pages.append(doc)
        collected += doc["markdown_content"]
        assert len(doc["markdown_content"]) <= 12000 and doc["sha256"] == hashlib.sha256(full.encode()).hexdigest()
    assert collected == full  # metin kısaltılmadı, sayfalar birleşince tam metin
    assert first["total_pages"] == 3 and first["is_paginated"] and first["total_characters"] == len(full)
    assert (first["karar_no"], first["karar_tarihi"], first["dergi_sayisi"], first["konu"]) == ("K-2026/342369", "2026-06-16", 5, "Trafik")
    assert first["source_url"] == "https://www.sigortatahkim.org/content/CmsFiles/karardrgs5.pdf"
    assert first["dergi_pdf_sha256"] and "tüm kararları değildir" in first["source_note"]
    with pytest.raises(SigortaTahkimError) as exc:
        await client.get_document("K-2026/342369", page_number=4)
    assert exc.value.code == "page_not_found"
    # numaranın biçimi esnek: boşluk, küçük harf, K- eksik
    for variant in ("k-2026/342369", " K-2026 / 342369 ", "2026/342369"):
        assert (await client.get_document(variant))["karar_no"] == "K-2026/342369"
    itiraz = await client.get_document("2026/ihk-51336")
    assert itiraz["karar_turu"] == "itiraz_hakem_heyeti_karari"
    await client.aclose()


@pytest.mark.asyncio
async def test_unknown_karar_no_is_not_found_and_never_guesses_in_the_pdf(supplement):
    site = Site()
    client, _ = await full_index(site, supplement)
    n = len(site.requests)
    with pytest.raises(SigortaTahkimError) as exc:
        await client.get_document("K-2026/999999")
    assert exc.value.code == "not_found" and "tahmin yürütülmez" in exc.value.message and "tüm kararlarını değil" in exc.value.message
    assert len(site.requests) == n  # indeks tamam: PDF'e/siteye gidilmedi
    # atıf yapılan numara (K-2020/999) karar değildir: yalnız atıf olarak geçer
    with pytest.raises(SigortaTahkimError):
        await client.get_document("K-2020/999")
    await client.aclose()


@pytest.mark.asyncio
async def test_duplicate_karar_no_lists_other_records_and_sira_disambiguates(supplement):
    site = Site()
    client, _ = await full_index(site, supplement)
    doc = await client.get_document("K-2025/11111")
    assert doc["dergi_sayisi"] == 3 and doc["ayni_karar_no_diger_kayitlar"] == [{"dergi_sayisi": 3, "sira": 4, "karar_tarihi": "2025-03-20"}]
    assert "birden çok" in doc["note"] and "hırsızlık" in doc["markdown_content"]
    other = await client.get_document("K-2025/11111", dergi_sayisi=3, sira=4)
    assert "nakliyat" in other["markdown_content"] and "ayni_karar_no_diger_kayitlar" not in other
    await client.aclose()


@pytest.mark.asyncio
async def test_get_whole_issue_equals_pdf_text_and_single_part_by_sira(supplement):
    site = Site()
    client, _ = await full_index(site, supplement)
    original = normalize_text(issue5())
    first = await client.get_document(dergi_sayisi=5)
    assert first["kind"] == "dergi" and first["sha256"] == hashlib.sha256(original.encode()).hexdigest()
    text = "".join([(await client.get_document(dergi_sayisi=5, page_number=n))["markdown_content"] for n in range(1, first["total_pages"] + 1)])
    assert text == original and first["total_characters"] == len(original)  # kapak/bölüm başlıkları dahil: hiçbir şey atılmadı
    assert [b["sira"] for b in first["bolumler"]] == [1, 2, 3, 4] and first["bolumler"][0]["kind"] == "dergi_ek"
    assert first["unreadable_pages"] == [1, 2]
    cover = await client.get_document(dergi_sayisi=5, sira=1)
    assert cover["kind"] == "dergi_ek" and "metin okunamadı" in cover["markdown_content"]
    with pytest.raises(SigortaTahkimError) as exc:
        await client.get_document(dergi_sayisi=4)
    assert exc.value.code == "not_found" and "404" in exc.value.message
    for bad in ({}, {"karar_no": "K-1/2", "page_number": 0}, {"karar_no": "K-1/2;DROP"}, {"dergi_sayisi": "abc"}, {"dergi_sayisi": 5, "sira": "x"}):
        with pytest.raises(ValueError):
            await client.get_document(**bad)
    await client.aclose()


@pytest.mark.asyncio
async def test_local_only_flag_never_touches_the_network(supplement):
    site = Site()
    client = site.client(supplement)
    with pytest.raises(SigortaTahkimError) as exc:
        await client.get_document("K-2026/343892", yalniz_yerel=True)
    assert exc.value.code == "not_found" and "ağ kullanılmadı" in exc.value.message and not site.requests
    await client.ensure_index(budget=600)
    assert (await client.get_document("K-2026/343892", yalniz_yerel=True))["karar_no"] == "K-2026/343892"
    await client.aclose()


@pytest.mark.asyncio
async def test_unknown_karar_no_on_partial_index_says_index_is_incomplete(supplement, monkeypatch):
    monkeypatch.setattr(st, "SOFT_BUDGET_S", -1)  # hiçbir sayı indekslenmez
    site = Site()
    client = site.client(supplement)
    with pytest.raises(SigortaTahkimError) as exc:
        await client.get_document("K-2026/343892")
    assert exc.value.code == "not_found" and "İndeks tamam değil" in exc.value.message
    await client.aclose()


# --- güvenlik/etik: kimlik, TLS, SSRF, hız --------------------------------------------------------------------
def test_default_client_uses_honest_identity_and_verified_tls(supplement):
    client = SigortaTahkimClient(supplement=supplement)
    agent = client._client.headers["user-agent"]
    assert agent.startswith("MVE-hukuki-arastirma/0.4") and "Mozilla" not in agent
    context = client._client._transport._pool._ssl_context
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    source = Path(st.__file__).read_text(encoding="utf-8")
    for forbidden in ("verify=False", "CERT_NONE", "check_hostname = False", "OP_LEGACY", "Mozilla"):
        assert forbidden not in source
    for paid_host in ("api.tavily.com", "api.search.brave.com", "serpapi", "TAVILY_API_KEY", "BRAVE_API_TOKEN"):
        assert paid_host not in source  # ücretli arama servisi yok
    assert st.MIN_INTERVAL_S >= 1.0 and st.SOURCE_NOTE.startswith("Hakem Karar Dergisi seçilmiş")


@pytest.mark.asyncio
async def test_guard_allows_only_https_sigortatahkim_two_paths_get_head():
    allowed = ["https://www.sigortatahkim.org/LinkBox/GetHomePageLinks", "https://sigortatahkim.org/content/CmsFiles/karardrgs66.pdf",
               "https://www.sigortatahkim.org/content/CmsFiles/revizekd60.pdf"]
    for url in allowed:
        await st.guard_request(httpx.Request("GET", url))
        await st.guard_request(httpx.Request("HEAD", url))
    blocked = [
        "http://www.sigortatahkim.org/LinkBox/GetHomePageLinks",
        "https://www.sigortatahkim.org.evil.com/LinkBox/GetHomePageLinks",
        "https://evil.example/content/CmsFiles/karardrgs66.pdf",
        "https://www.sigortatahkim.org/content/CmsFiles/../secure/login",
        "https://www.sigortatahkim.org/content/CmsFiles/Bulten66.pdf",
        "https://www.sigortatahkim.org/content/CmsFiles/karardrgs66.pdf.exe",
        "https://www.sigortatahkim.org/secure/login",
        "https://www.sigortatahkim.org/",
    ]
    for url in blocked:
        with pytest.raises(SigortaTahkimError):
            await st.guard_request(httpx.Request("GET", url))
    with pytest.raises(SigortaTahkimError):
        await st.guard_request(httpx.Request("POST", allowed[0]))


@pytest.mark.asyncio
async def test_redirect_to_another_host_is_not_used(supplement):
    site = Site()
    site.forced["/content/CmsFiles/karardrgs5.pdf"] = httpx.Response(302, headers={"location": "https://evil.example/x.pdf"})
    client = site.client(supplement)
    status = await client.ensure_index(budget=600)
    assert 5 not in status["indexed_issues"]
    assert any("http_error" in e["error"] for e in status["errors"])
    assert not [r for r in site.requests if r[1] == "/x.pdf"]  # yönlendirilen adrese istek hiç gitmedi
    await client.aclose()


@pytest.mark.asyncio
async def test_request_pacing_is_at_least_min_interval():
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="[]")))
    client = SigortaTahkimClient(client=http, supplement=_NullSupplement(), min_interval=0.3)
    start = time.monotonic()
    await client._request("GET", st.HOME_LINKS_URL)
    await client._request("GET", st.HOME_LINKS_URL)
    assert time.monotonic() - start >= 0.2  # Windows saat çözünürlüğüne pay
    await client.aclose()


class _NullSupplement:
    def connect(self):
        raise AssertionError("kullanılmamalı")


# --- hatalar veri olarak --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_registered_tools_return_errors_as_data(supplement):
    site = Site()
    app = FastMCP("t")
    register_sigorta_tahkim(app, client_factory=lambda: site.client(supplement))
    async with Client(app) as mcp:
        tools = {t.name for t in await mcp.list_tools()}
        assert {"search_sigorta_tahkim_kurul_decisions", "get_sigorta_tahkim_kurul_document_markdown"} <= tools
        ok = (await mcp.call_tool("search_sigorta_tahkim_kurul_decisions", {"keywords": "kasko", "yil": 2026})).data
        assert ok["total_records"] >= 2 and ok["results"][0]["karar_no"]
        assert (await mcp.call_tool("search_sigorta_tahkim_kurul_decisions", {"yil": "1900"})).data["error"] == "invalid_argument"
        assert (await mcp.call_tool("search_sigorta_tahkim_kurul_decisions", {"keywords": "a*b"})).data["error"] == "invalid_argument"
        assert (await mcp.call_tool("search_sigorta_tahkim_kurul_decisions", {"page": 50})).data["error"] == "page_not_found"
        with pytest.raises(Exception):  # "query" takma adı yok: tek yol keywords
            await mcp.call_tool("search_sigorta_tahkim_kurul_decisions", {"query": "kasko"})
        doc = (await mcp.call_tool("get_sigorta_tahkim_kurul_document_markdown", {"karar_no": "K-2026/343892"})).data
        assert doc["karar_no"] == "K-2026/343892" and "pert total" in doc["markdown_content"]
        assert (await mcp.call_tool("get_sigorta_tahkim_kurul_document_markdown", {})).data["error"] == "invalid_argument"
        assert (await mcp.call_tool("get_sigorta_tahkim_kurul_document_markdown", {"karar_no": "K-1999/1"})).data["error"] == "not_found"
        by_issue = (await mcp.call_tool("get_sigorta_tahkim_kurul_document_markdown", {"dergi_sayisi": 5, "page_number": 2})).data
        assert by_issue["kind"] == "dergi" and by_issue["page_number"] == 2


@pytest.mark.asyncio
async def test_captcha_layout_change_and_unreachable_are_errors_as_data(supplement, tmp_path):
    async def call(site_or_handler, sup):
        if isinstance(site_or_handler, Site):
            factory = lambda: site_or_handler.client(sup)  # noqa: E731
        else:
            http = httpx.AsyncClient(transport=httpx.MockTransport(site_or_handler))
            factory = lambda: SigortaTahkimClient(client=http, supplement=sup, min_interval=0, pdf_to_text=fake_convert, pdf_fields=fake_fields)  # noqa: E731
        app = FastMCP("t")
        register_sigorta_tahkim(app, client_factory=factory)
        async with Client(app) as mcp:
            return (await mcp.call_tool("search_sigorta_tahkim_kurul_decisions", {"keywords": "kasko"})).data

    captcha = Site()
    captcha.home = "<html><body><div class='g-recaptcha'>captcha</div></body></html>"
    captcha.forced.update({f"/content/CmsFiles/karardrgs{n}.pdf": httpx.Response(403, text="<html>captcha required</html>", headers={"content-type": "text/html"}) for n in range(1, 8)})
    assert (await call(captcha, Supplement(tmp_path / "a.sqlite")))["error"] == "human_verification_required"
    assert not [r for r in captcha.requests if r[0] == "POST"]  # doğrulama aşılmaya çalışılmadı

    layout = Site()
    layout.home = json.dumps({"yapi": "degisti"})
    html_pdfs = {f"/content/CmsFiles/karardrgs{n}.pdf": httpx.Response(200, text="<html>Yeni site</html>", headers={"content-type": "text/html"}) for n in range(1, 8)}
    layout.forced.update(html_pdfs)
    data = await call(layout, Supplement(tmp_path / "b.sqlite"))
    assert data["error"] == "sigorta_tahkim_layout_changed"

    def down(request):
        raise httpx.ConnectError("down")

    assert (await call(down, Supplement(tmp_path / "c.sqlite")))["error"] == "sigorta_tahkim_unreachable"

    server_error = Site()
    server_error.home_status = 500
    server_error.forced.update({f"/content/CmsFiles/karardrgs{n}.pdf": httpx.Response(500, text="x") for n in range(1, 8)})
    assert (await call(server_error, Supplement(tmp_path / "d.sqlite")))["error"] == "sigorta_tahkim_http_error"


@pytest.mark.asyncio
async def test_html_instead_of_pdf_is_not_a_pdf_error_and_stops_the_run(supplement):
    site = Site()
    site.forced["/content/CmsFiles/karardrgs5.pdf"] = httpx.Response(200, text="<html>Giriş yapın</html>", headers={"content-type": "text/html"})
    client = site.client(supplement)
    status = await client.ensure_index(budget=600)
    assert status["indexed_issues"] == [] and not status["complete"]
    assert status["errors"][0]["error"] == "not_a_pdf" and site.count("GET", "karardrgs3.pdf") == 0  # ısrar edilmedi
    await client.aclose()


# --- gerçek PDF hattı: pdfium metin katmanı, önbellek ikinci kopya yazmaz ---------------------------------------
def lines_pdf(pages):
    """Her sayfada birden çok satır metin katmanı olan çok sayfalı en küçük PDF (ASCII, Helvetica)."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", None]
    kids = []
    for lines in pages:
        page_number = len(objects) + 1
        kids.append(f"{page_number} 0 R")
        stream = "BT /F1 12 Tf 72 720 Td 16 TL " + " T* ".join(f"({line}) Tj" for line in lines) + " ET"
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {page_number + 1} 0 R "
            f"/Resources << /Font << /F1 {len(pages) * 2 + 3} 0 R >> >> >>".encode()
        )
        objects.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream.encode() + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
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


def synthetic_journal_pdf() -> bytes:
    return lines_pdf(
        [
            ["I. KASKO POLICESINDEN DOGAN UYUSMAZLIKLARA ILISKIN KARARLAR",
             "15.06.2026 Tarih ve K-2026/343892 Sayili Hakem Karari",
             "Kasko policesi pert total raic deger uyusmazligi hakkinda gerekceli karar metni."],
            ["Ikinci sayfada karar metni devam eder ve basvuru sahibinin talebi degerlendirilir.",
             "16.06.2026 Tarih ve K-2026/342369 Sayili Hakem Karari",
             "Trafik zorunlu sorumluluk sigortasinda deger kaybi talebi incelenmistir."],
        ]
    )


@pytest.mark.asyncio
async def test_real_pdf_pipeline_text_layer_split_search_and_get(supplement):
    pdf = synthetic_journal_pdf()
    site = Site(latest=1, texts={})
    site.files["karardrgs1.pdf"] = pdf
    client = site.client(supplement, pdf_to_text=None, pdf_fields=None)
    status = await client.ensure_index(budget=600)
    assert status["indexed_issues"] == [1] and status["complete"]
    record = client._records()[1]
    assert record["decisions"] == 2 and record["pdf_info"]["text_source"] == "pdf_text" and record["pdf_info"]["pdf_pages"] == 2
    assert record["pdf_sha256"] == hashlib.sha256(pdf).hexdigest() and not record["ocr"]
    result = await client.search("deger kaybi")
    assert [r["karar_no"] for r in result["results"]] == ["K-2026/342369"]
    doc = await client.get_document("K-2026/343892")
    assert "pert total" in doc["markdown_content"] and doc["pdf_sayfa_baslangic"] == 1 and "ocr" not in doc
    await client.aclose()


@pytest.mark.asyncio
async def test_real_pipeline_ocr_pages_label_only_decisions_that_contain_them(supplement, monkeypatch):
    """Tesseract'lı sunucuda (VPS) kapak sayfaları da OCR'lanır; yalnız OCR sayfası içeren karar OCR uyarısı taşır."""
    monkeypatch.setattr(bedesten_client.shutil, "which", lambda _: "/usr/bin/tesseract")
    monkeypatch.setattr(bedesten_client, "_ocr_png", lambda png, tesseract: "OCR ile okunan kapak ve ek sayfa metni burada")
    pdf = lines_pdf(
        [
            [],  # taranmış kapak
            ["15.06.2026 Tarih ve K-2026/343892 Sayili Hakem Karari", "Kasko policesi pert total karar metni ilk sayfada tamamlanir."],
            ["16.06.2026 Tarih ve K-2026/342369 Sayili Hakem Karari", "Trafik sigortasi deger kaybi karar metni burada baslar ve devam eder."],
            [],  # taranmış son sayfa: ikinci kararın devamı
        ]
    )
    site = Site(latest=1, texts={})
    site.files["karardrgs1.pdf"] = pdf
    client = site.client(supplement, pdf_to_text=None, pdf_fields=None)
    status = await client.ensure_index(budget=600)
    assert status["indexed_issues"] == [1] and status["partial_text_issues"] == []  # OCR sayfaları okundu
    record = client._records()[1]
    assert record["ocr"] is True and record["pdf_info"]["text_source"] == "ocr" and record["pdf_info"]["ocr_pages"] == 2
    first = await client.get_document("K-2026/343892")
    second = await client.get_document("K-2026/342369")
    assert "ocr" not in first and "ocr_warning" not in first
    assert second["ocr"] is True and "OCR" in second["ocr_warning"]
    assert "OCR ile okunan" in second["markdown_content"]
    result = await client.search("kasko deger")
    assert "ocr_warning" not in result or any(r.get("ocr") for r in result["results"])
    await client.aclose()


@pytest.mark.asyncio
async def test_pdf_text_cache_gets_no_second_copy_of_journal_text(supplement, tmp_path, monkeypatch):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "ictihat.sqlite")
    monkeypatch.setattr(server, "CACHE", cache)  # gerçek data/ önbelleğine yazılmasın
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", server._PdfTextCache())
    pdf = synthetic_journal_pdf()
    site = Site(latest=1, texts={})
    site.files["karardrgs1.pdf"] = pdf
    client = site.client(supplement, pdf_to_text=None, pdf_fields=None)
    await client.ensure_index(budget=600)
    key = "pdf-text-v2:" + hashlib.sha256(pdf).hexdigest()
    assert cache.source_document(key) is None  # dergi metni yalnız yerel indekste; önbellekte ikinci kopya yok
    bedesten_client._pdf_to_text(pdf)  # başka bir hat (BDDK/mevzuat) aynı PDF'i okursa önbelleğe yazılır: bayrak bağlama özgüdür
    assert cache.source_document(key) is not None
    await client.aclose()


# --- sunucu bağlama ----------------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_real_server_registers_hidden_sigorta_tools_and_keeps_tool_count(monkeypatch):
    monkeypatch.delenv("MVE_DISABLED_SOURCES", raising=False)
    from hukuki_mcp.compact import HIDDEN_TOOLS
    from hukuki_mcp.server import app
    from hukuki_mcp.source_policy import disabled_sources
    from hukuki_mcp.tools_v2 import INSTITUTIONS

    assert not disabled_sources()
    search, key, get = INSTITUTIONS["sigorta_tahkim"]
    assert (search, key, get) == (
        "search_sigorta_tahkim_kurul_decisions", "keywords", "get_sigorta_tahkim_kurul_document_markdown"
    )
    tools = await app.get_tools()
    assert search in tools and get in tools and search in HIDDEN_TOOLS and get in HIDDEN_TOOLS
    for vendor in ("search_sigorta_tahkim_decisions", "get_sigorta_tahkim_document_markdown", "search_within_sigorta_tahkim_issue"):
        assert vendor not in tools  # ücretli arama servisine bağlı vendor araçları kaldırıldı
    assert set(tools[search].parameters["properties"]) == {"keywords", "yil", "dergi_sayisi", "page"}
    assert set(tools[get].parameters["properties"]) == {"karar_no", "dergi_sayisi", "page_number", "sira", "yalniz_yerel"}
    async with Client(app) as client:
        names = {t.name for t in await client.list_tools()}
    assert search not in names and get not in names and len(names) == 19
    assert "kurum_karari_ara" in names and "kaynak_durumu" in names


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """tools_v2.register: gerçek araç yolu, ağ yerine sahte site."""
    from hukuki_mcp import tools_v2
    from hukuki_mcp.upstream import Upstream

    monkeypatch.delenv("MVE_DISABLED_SOURCES", raising=False)
    site = Site()
    original = tools_v2.register_sigorta_tahkim

    def patched(app, client_factory=None, cache=None, supplement=None):
        return original(app, client_factory=lambda: site.client(supplement), cache=cache, supplement=supplement)

    monkeypatch.setattr(tools_v2, "register_sigorta_tahkim", patched)
    cache = IctihatCache(tmp_path / "cache.sqlite")
    app = FastMCP("test")

    class EmptyIndex:
        def get(self, identity):
            return None

        def status(self):
            return {"ready": False, "complete": False}

        def search(self, *a, **kw):
            return {"results": [], "coverage": {"complete": False}}

    tools_v2.register(app, cache, EmptyIndex(), Upstream(app, cache))
    return app, site, cache


@pytest.mark.asyncio
async def test_kurum_karari_ara_does_not_duplicate_local_results_and_getir_does_not_copy_text(wired):
    app, site, cache = wired
    async with Client(app) as client:
        first = (await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko"})).data
        assert first["error"] is None and first["data"]["total_records"] >= 3 and first["local_results"] == []  # çifte sonuç yok
        ids = [r["id"] for r in first["data"]["results"]]
        assert len(ids) == len(set(ids)) and "get_tool" not in first  # gizli vendor araç adı yanıtta yok
        n = len(site.requests)
        filtered = (await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko", "filtreler": {"yil": 2025}})).data
        assert {r["dergi_sayisi"] for r in filtered["data"]["results"]} == {3} and len(site.requests) == n  # ağ yok
        with pytest.raises(Exception, match="yalnız query"):
            await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "x", "filtreler": {"keywords": "y"}})
        got = (await client.call_tool("kurum_karari_getir", {"kurum": "sigorta_tahkim", "parametreler": {"karar_no": "K-2026/343892"}})).data
        assert got["error"] is None and got["data"]["karar_no"] == "K-2026/343892" and got["origin"] == "yerel_indeks"
        # metin ikinci kez saklanmadı: ne source_documents önbelleğinde ne yerel indekste "sigorta_tahkim:cache:*" satırı
        assert cache.source_document("get_sigorta_tahkim_kurul_document_markdown:" + json.dumps({"karar_no": "K-2026/343892"}, sort_keys=True, ensure_ascii=False)) is None
        supplement = Supplement(cache.db_path.with_name("canli-ek-index.sqlite"))
        with supplement.connect() as con:
            assert con.execute("SELECT count(*) FROM documents WHERE id LIKE 'sigorta_tahkim:cache:%'").fetchone()[0] == 0
        local = (await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko", "kaynak": "yerel"})).data
        assert local["results"] and all(r["source"] == "sigorta_tahkim" for r in local["results"])  # yerel yol: aynı indeks, ağsız
        n = len(site.requests)
        offline = (await client.call_tool("kurum_karari_getir", {"kurum": "sigorta_tahkim", "parametreler": {"karar_no": "K-9999/1"}, "kaynak": "yerel"})).data
        assert offline["error"] == "not_found" and len(site.requests) == n
        state = (await client.call_tool("kaynak_durumu", {"kurum": "sigorta_tahkim"})).data
        assert state["search_tool"] == "iç araç" and "dergi_sayisi" in json.dumps(state["search_parameters"])
        status = (await client.call_tool("kaynak_durumu", {})).data
        assert "sigorta_tahkim" in status["institutions"] and status["disabled_institutions"] == {}
        assert status["sync"]["incremental_index"]["sources"][0]["source"] in ("sigorta_tahkim", "sigorta_tahkim_issue")


@pytest.mark.asyncio
async def test_journal_decisions_do_not_leak_into_court_search(wired):
    app, site, cache = wired
    async with Client(app) as client:
        await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko"})
        court = (await client.call_tool("ictihat_ara", {"query": "kasko", "kaynak": "yerel"})).data
        assert not [r for r in court["results"] if str(r.get("id", "")).startswith("sigorta_tahkim")]
        archive = (await client.call_tool("arsiv_ara", {"kelimeler": ["kasko"]})).data
        assert not [r for r in archive["results"] if str(r.get("id", "")).startswith("sigorta_tahkim")]
        fetched = (await client.call_tool("ictihat_getir", {"documentId": "sigorta_tahkim:5:2", "kaynak": "yerel"})).data
        assert "pert total" in fetched["text"]  # kimlikle yerel okuma yine çalışır


# --- kontrolcu düzeltmeleri ----------------------------------------------------------------------------------------
def test_long_unterminated_line_before_a_heading_shaped_line_is_a_citation_but_real_headings_survive():
    cited = (
        "Heyetimiz, Yargıtay içtihatları ve Sigorta Tahkim Komisyonu uygulamasında benimsenen ilke uyarınca verilen\n"
        "12.03.2019 tarih ve K-2019/1234 sayılı Hakem Kararı.\n"
        "Bu karara karşı itiraz edilmemiştir.\n"
    )
    assert find_headings(cited) == []  # önceki satır uzun ve noktasız: cümle sürüyor, künye değil
    # gerçek künyeler bozulmaz: kısa imza satırı, boş satır, imza tarihi, *** ve büyük harfli bölüm başlığı sonrası
    for before in (
        "Hakem Ali Veli",
        "KARAR VERİLDİ.",
        "***",
        "Yukarıdaki gerekçelerle başvurunun kabulüne, oy birliği ile karar verildi. 14.06.2018",
        "II. KARAYOLLARI MOTORLU ARAÇLAR ZORUNLU MALİ SORUMLULUK (TRAFİK) SİGORTASI POLİÇESİNDEN DOĞAN KARARLAR",
    ):
        text = f"{before}\n12.03.2019 tarih ve K-2019/1234 sayılı Hakem Kararı.\nBu karara ilişkin gerekçe.\n"
        assert [h["karar_no"] for h in find_headings(text)] == ["K-2019/1234"], before
    long_but_blank_line = (
        "Heyetimiz, Yargıtay içtihatları ve Sigorta Tahkim Komisyonu uygulamasında benimsenen ilke uyarınca verilen\n\n"
        "12.03.2019 tarih ve K-2019/1234 sayılı Hakem Kararı.\nBu karara ilişkin gerekçe.\n"
    )
    assert len(find_headings(long_but_blank_line)) == 1  # boş satırdan sonra başlayan satır gerçek künyedir


def test_consecutive_equal_headings_merge_only_for_numbered_page_header_repeats():
    page_repeat = "A.\n13.03.2025 tarih ve K.2025/ 22222 sayılı Hakem Kararı.\nmetin\n--- Sayfa 5/9 ---\n5\n13.03.2025 tarih ve K.2025/ 22222 sayılı Hakem Kararı.\ndevam\n"
    assert len(find_headings(page_repeat)) == 1  # sayfa üst bilgisi tekrarı
    same_page = "A.\n13.03.2025 tarih ve K-2025/22222 sayılı Hakem Kararı.\nmetin ve gerekçe satırı burada devam eder, uzundur.\n\n13.03.2025 tarih ve K-2025/22222 sayılı Hakem Kararı.\ndevam\n"
    assert len(find_headings(same_page)) == 2  # sayfa başında değil: ayrı karar
    numberless = "A.\n23.06.2014 tarihli İtiraz Hakem Heyeti Kararı\nbir.\n--- Sayfa 7/9 ---\n23.06.2014 tarihli İtiraz Hakem Heyeti Kararı\niki.\n"
    assert len(find_headings(numberless)) == 2  # numarasız künyeler hiç birleşmez
    placeholder = "A.\n01.01.2020 Tarih ve 2020/İHK-11111 Sayılı İtiraz Hakem Heyeti Kararı (Hırsızlık)\nbir uzun gövde satırı, sayfa genişliğinde devam eden metin burada.\n01.01.2020 Tarih ve 2020/İHK-11111 Sayılı İtiraz Hakem Heyeti Kararı (Makine)\niki.\n"
    parts = [p for p in split_issue(placeholder) if p["kind"] == "karar"]
    assert [p["konu"] for p in parts] == ["Hırsızlık", "Makine"]


def test_section_title_at_page_end_goes_with_the_next_decision_across_the_page_marker():
    text = (
        "--- Sayfa 3/6 ---\n3\n12.03.2025 Tarih ve K-2025/1 Sayılı Hakem Kararı\nBirinci karar. Karar verildi.\n"
        "III. DİĞER SİGORTA POLİÇELERİNDEN DOĞAN UYUŞMAZLIKLAR HAKKINDAKİ KARARLAR\n"
        "--- Sayfa 4/6 ---\n4\n13.03.2025 Tarih ve K-2025/2 Sayılı Hakem Kararı\nİkinci karar.\n"
    )
    parts = split_issue(text)
    assert "".join(p["text"] for p in parts) == text
    first, second = [p for p in parts if p["kind"] == "karar"]
    assert "III. DİĞER" not in first["text"] and "III. DİĞER" in second["text"]
    assert second["bolum"].startswith("III. DİĞER") and not (first["bolum"] or "").startswith("III.")


def test_soft_hyphen_cleanup_also_joins_a_following_line_break():
    assert normalize_text("kurulu\ufffe\r\nşuna ve ya\u00adzılı") == "kuruluşuna ve yazılı"
    assert normalize_text("a\r\nb") == "a\r\nb"  # satır sonları başka yerde korunur


@pytest.mark.asyncio
async def test_head_probe_needs_a_pdf_content_type_not_just_a_200(supplement):
    site = Site(latest=5, texts=issues())
    site.forced["/content/CmsFiles/karardrgs6.pdf"] = httpx.Response(200, text="<html>Giriş</html>", headers={"content-type": "text/html"})
    client = site.client(supplement)
    result = await client.search("kasko")
    assert result["latest_issue"] == 5 and 6 not in result["indexed_issues"]
    assert site.count("GET", "karardrgs6.pdf") == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_revised_issue_without_revizekd_is_not_indexed_from_the_leaky_original(supplement, monkeypatch):
    monkeypatch.setattr(st, "REVISED_ISSUES", frozenset({3}))
    site = Site()  # karardrgs3.pdf var, revizekd3.pdf yok
    client, status = await full_index(site, supplement)
    assert 3 in status["unavailable_issues"] and 3 not in status["indexed_issues"]
    assert site.count("GET", "karardrgs3.pdf") == 0
    assert "kişisel veri" in client._records()[3]["reason"]
    with pytest.raises(SigortaTahkimError) as exc:
        await client.get_document(dergi_sayisi=3)
    assert exc.value.code == "not_found"
    await client.aclose()


@pytest.mark.asyncio
async def test_certificate_failure_is_reported_as_tls_error_and_run_stops(supplement):
    def boom(request):
        raise httpx.ConnectError("verify failed") from ssl.SSLCertVerificationError(1, "certificate verify failed")

    http = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    client = SigortaTahkimClient(client=http, supplement=supplement, min_interval=0, pdf_to_text=fake_convert)
    with pytest.raises(SigortaTahkimError) as exc:
        await client.search("kasko")
    assert exc.value.code == "sigorta_tahkim_tls_error" and "kapatılmaz" in exc.value.message
    app = FastMCP("t")
    register_sigorta_tahkim(app, client_factory=lambda: client)
    async with Client(app) as mcp:
        assert (await mcp.call_tool("search_sigorta_tahkim_kurul_decisions", {})).data["error"] == "sigorta_tahkim_tls_error"


@pytest.mark.asyncio
async def test_cancelled_call_does_not_restart_the_running_issue(supplement):
    def slow(data):
        time.sleep(0.3)
        return fake_convert(data)

    site = Site()
    client = site.client(supplement, pdf_to_text=slow)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(client.ensure_index(budget=600), 0.5)  # Upstream.call zaman aşımının benzeri
    for _ in range(40):  # iptal edilen çağrıdan kalan iş sürer; sonraki çağrılar onu yeniden başlatmaz
        status = await client.ensure_index(budget=600)
        if status["complete"]:
            break
        await asyncio.sleep(0.2)
    assert status["complete"] and status["indexed_issues"] == [1, 2, 3, 5]
    for n in (1, 2, 3, 5):
        assert site.count("GET", f"karardrgs{n}.pdf") == 1, n  # hiçbir sayı iki kez işlenmedi
    await client.aclose()


@pytest.mark.asyncio
async def test_parts_carry_source_note_and_warnings_in_payload_for_generic_paths(supplement):
    scanned = pages_text([*COVER, "05.02.2024 Tarih ve K-2024/1111 Sayılı Hakem Kararı\nKasko metni başlar.\n", "[Sayfa 4: metin okunamadı]", "Karar sonu: kasko.\n"])

    def convert(data):
        text, info = fake_convert(data)
        return text, {**info, "text_source": "ocr", "ocr_pages": 1, "ocr_page_numbers": [3]}

    site = Site(texts={1: scanned})
    client, _ = await full_index(site, supplement, pdf_to_text=convert)
    payload = supplement.get("sigorta_tahkim:1:2")
    assert "tüm kararları değildir" in payload["source_note"]
    assert payload["unreadable_pages"] == [4] and "taranmış" in payload["warning"]
    assert payload["ocr"] is True and payload["ocr_warning"] == "OCR uyarısı"
    issue = await client.get_document(dergi_sayisi=1)
    assert issue["partial_document"] is True and "taranmış" in issue["warning"] and issue["unreadable_pages"] == [1, 2, 4]
    await client.aclose()


@pytest.mark.asyncio
async def test_generic_tools_keep_source_note_and_partial_flag(wired, monkeypatch):
    app, site, cache = wired
    async with Client(app) as client:
        await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko"})
        got = (await client.call_tool("ictihat_getir", {"documentId": "sigorta_tahkim:5:2", "kaynak": "yerel"})).data
        assert "tüm kararları değildir" in got["source_note"]
        inside = (await client.call_tool("ictihat_icinde_ara", {"documentId": "sigorta_tahkim:5:2", "query": "kasko", "kaynak": "yerel"})).data
        assert "tüm kararları değildir" in inside["source_note"] and inside["results"]
        local = (await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko", "kaynak": "yerel"})).data
        assert local["results"] and all("tüm kararları değildir" in r["source_note"] for r in local["results"])


@pytest.mark.asyncio
async def test_kurum_karari_ara_partial_is_true_when_index_is_incomplete_and_unchanged_elsewhere(wired, monkeypatch):
    app, site, cache = wired
    monkeypatch.setattr(st, "SOFT_BUDGET_S", -1)  # indeks yarım kalır
    async with Client(app) as client:
        half = (await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko"})).data
        assert half["data"]["incomplete"] is True and half["partial"] is True
    monkeypatch.setattr(st, "SOFT_BUDGET_S", 90.0)
    async with Client(app) as client:
        done = (await client.call_tool("kurum_karari_ara", {"kurum": "sigorta_tahkim", "query": "kasko"})).data
        assert not done["data"]["missing_issues"]  # indeks tam; okunamayan sayfalı sayı varsa incomplete/partial 0.4.14'te True kalır
        assert done["partial"] is bool(done["data"].get("incomplete"))
        # diğer kurumlar: yalnız hata/yerel hata partial yapar
        from hukuki_mcp import tools_v2

        class Live:
            states = None

            def __init__(self, value):
                self.value = value

            async def call(self, name, args):
                return self.value

            async def search(self, *a, **k):
                return {"results": []}

        for value, expected in (({"results": []}, False), ({"error": "x"}, True), ({"results": [], "incomplete": True}, True)):
            other = FastMCP("o")
            class _E:
                def get(self, i): return None
                def status(self): return {}
                def search(self, *a, **k): return {"results": []}
            tools_v2.register(other, cache, _E(), Live(value))
            async with Client(other) as c2:
                r = (await c2.call_tool("kurum_karari_ara", {"kurum": "gib", "query": "x"})).data
                assert r["partial"] is expected, value


def test_warm_script_requires_data_dir_and_raises_ocr_page_limit_only_in_the_script(monkeypatch, capsys):
    import importlib.util

    spec = importlib.util.spec_from_file_location("warm_sigorta", Path(__file__).resolve().parents[1] / "scripts" / "warm_sigorta_tahkim.py")
    warm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(warm)
    before = bedesten_client.OCR_MAX_PAGES
    assert before == 50  # içe aktarmak canlı hattı değiştirmez
    monkeypatch.delenv("HUKUKI_DATA_DIR", raising=False)
    monkeypatch.setattr(sys, "argv", ["warm_sigorta_tahkim.py"])
    with pytest.raises(SystemExit) as exc:
        warm.main()
    assert exc.value.code != 0 and "--data-dir" in capsys.readouterr().err  # sessizce data/'ya yazmaz
    monkeypatch.setattr(bedesten_client, "OCR_MAX_PAGES", before)
    warm.raise_ocr_limit()
    assert bedesten_client.OCR_MAX_PAGES == warm.WARM_OCR_MAX_PAGES >= 120
    source = Path(warm.__file__).read_text(encoding="utf-8")
    assert ". /etc/mve/mve.env" not in source and "sudo -u mve" in source and "--data-dir /var/lib/mve" in source


# --- OCR'lı içindekiler (VPS'te Tesseract ile okunan gerçek dergi alıntısı) ---------------------------------------
def toc_text() -> str:
    return (FIX / "ocr_icindekiler_excerpt.txt").read_text(encoding="utf-8")


@pytest.fixture
def real_toc_gaps(monkeypatch):
    monkeypatch.setattr(st, "_TOC_GAP", 160)
    monkeypatch.setattr(st, "_TOC_REGION_GAP", 600)


def test_ocr_table_of_contents_produces_no_fake_decisions(real_toc_gaps):
    text = normalize_text(toc_text())
    assert "tarihveK-2012/417" in text and "B4" in text and "........" in text  # gerçek OCR gürültüsü alıntıda
    parts = split_issue(text)
    assert "".join(p["text"] for p in parts) == text  # metin kaybı yok
    assert [p["kind"] for p in parts] == ["dergi_ek", "karar", "karar"]
    cover = parts[0]
    assert "İÇİNDEKİLER" in cover["text"] and "karar_no" not in cover  # içindekiler dergi_ek'te, numara taşımaz
    assert [p["karar_no"] for p in parts[1:]] == ["K-2012/614", "K-2012/637"]  # içindekiler sonrası gerçek başlıklar
    assert len(parts[1]["text"]) > 2000 and parts[1]["pdf_sayfa_baslangic"] == 3


@pytest.mark.parametrize(
    "line",
    [
        "05.04.2010 Tarih ve K-2010/92 Sayılı Hakem Kararı... 3",
        "06/01/2026 Tarih ve K-2025/574132 Sayılı Hakem Kararı................................. 12",
        "16.04.2012tarihveK-2012/425 sayılı Hakem Kararı........................................ B4",
        "23.05.2012 tarih ve K-2012/575 sayılı HakemkKararı....................................en. 37",
        "17/03/2026 Tarihli ve 2026/İHK-22659 Sayılı İtirazHakemHeyetikKararı..................... 65",
        "04/02/2026 Tarih ve K-2026/71452SayılıHakem Kararı 57",
    ],
)
def test_contents_style_lines_are_never_headings_even_alone(line):
    assert find_headings(f"Önceki satır.\n{line}\nSonraki satır.\n") == []


@pytest.mark.parametrize(
    "line,no",
    [
        ("13.04.2012 tarih veK-2012/420sayılıHakemkKararı", "K-2012/420"),
        ("16.04.2012tarihveK-2012/425 sayılı Hakem Kararı", "K-2012/425"),
        ("15.06.2015 tarih ve K—-2016/24901 sayılı Hakem Kararı", "K-2016/24901"),
        ("28.04.2011 tarih ve K-2011-346 sayılı Hakem Heyeti Kararı (Sağlık Sigortası)", "K-2011-346"),
        ("16.09.2016 tarih ve 2016/İHK- 2373 sayılı İtiraz HakemHeyetiKararı", "2016/İHK-2373"),
        ("17/12/2015 tarih ve K-2015/14785 orhan uralSayılı Hakem Kararı", "K-2015/14785"),
    ],
)
def test_ocr_noise_in_real_heading_gives_a_clean_number_never_a_broken_one(line, no):
    heads = find_headings(f"Karar verildi.\n\n{line}\nGövde metni.\n")
    assert len(heads) == 1 and heads[0]["karar_no"] == no
    assert not str(heads[0]["karar_no"]).lower().startswith("ve")


def test_unrecognisable_number_is_left_empty_and_raw_kunye_kept():
    heads = find_headings("Karar verildi.\n\n12/12/2025 – 2025.E.719158 Sayılı Hakem Kararı\nGövde.\n")
    assert len(heads) == 1 and heads[0]["kunye"].startswith("12/12/2025") and heads[0]["karar_no"] == "2025.E.719158"
    bogus = find_headings("Karar verildi.\n\n12/12/2025 – veXX/ Sayılı Hakem Kararı\nGövde.\n")
    assert bogus == []  # numara yok: künye sayılmaz, uydurma numara üretilmez


@pytest.mark.asyncio
async def test_get_returns_the_real_decision_not_the_contents_draft(supplement, real_toc_gaps):
    site = Site(latest=1, texts={1: toc_text()})
    client, status = await full_index(site, supplement)
    record = client._records()[1]
    assert record["decisions"] == 2 and record["dergi_ek_parts"] == 1 and record["parser_version"] == st.PARSER_VERSION
    doc = await client.get_document("K-2012/614")
    assert doc["kind"] == "karar" and doc["total_characters"] > 2000 and "ayni_karar_no_diger_kayitlar" not in doc
    assert "İÇİNDEKİLER" not in doc["markdown_content"] and "........" not in doc["markdown_content"]
    result = await client.search("K-2012/614")
    assert [r["kind"] for r in result["results"]] == ["karar", "dergi_ek"] or all(r["kind"] != "karar" or r["karar_no"] for r in result["results"])
    assert [r["karar_no"] for r in result["results"] if r["kind"] == "karar"] == ["K-2012/614"]
    await client.aclose()


# --- resplit ------------------------------------------------------------------------------------------------------
def naive_split(text):
    """Eski sürümün hatalı bölmesini taklit eder: her şey tek dergi_ek."""
    return [st._part(text, 0, len(text), None, None, st._pages(text))] if text else []


async def old_index(site, supplement, monkeypatch):
    monkeypatch.setattr(st, "PARSER_VERSION", 1)
    monkeypatch.setattr(st, "split_issue", naive_split)
    client, _ = await full_index(site, supplement)
    monkeypatch.undo()  # güncel mantığa dön (autouse ayarları da geri alınır, gerekirse yeniden kurulur)
    monkeypatch.setattr(bedesten_client, "PDF_TEXT_CACHE", None)
    monkeypatch.setattr(st, "SEED_LATEST", 0)
    monkeypatch.setattr(st, "_TOC_GAP", 10)
    monkeypatch.setattr(st, "_TOC_REGION_GAP", 10)
    return client


@pytest.mark.asyncio
async def test_resplit_rebuilds_decisions_offline_atomically_and_idempotently(supplement, monkeypatch):
    site = Site()
    client = await old_index(site, supplement, monkeypatch)
    before_requests = len(site.requests)
    assert all(client._records()[n]["decisions"] == 0 for n in (1, 3, 5))
    status = client._status(client._records(), 5, [])
    assert status["resplit_needed_issues"] == [1, 2, 3, 5]
    old_text = {n: "".join(b for _, _, b in client._fetch_parts(None, n, None)) for n in (1, 2, 3, 5)}
    result = client.resplit()
    assert result["resplit"] == [1, 2, 3, 5] and result["skipped"] == [] and len(site.requests) == before_requests  # ağsız
    assert result["decisions_after"] == {1: 2, 2: 0, 3: 3, 5: 3}
    for n in (1, 2, 3, 5):  # metin kaybı yok: yeni parçaların birleşimi eski dergi metni
        assert "".join(b for _, _, b in client._fetch_parts(None, n, None)) == old_text[n]
        assert client._records()[n]["parser_version"] == st.PARSER_VERSION
        assert client._records()[n]["text_sha256"] == _sha(old_text[n])
    assert (await client.get_document("K-2026/343892"))["karar_no"] == "K-2026/343892"
    again = client.resplit()  # idempotent
    assert again["resplit"] == [] and again["unchanged"] == [1, 2, 3, 5]
    snapshot = [(i, p, b) for n in (1, 2, 3, 5) for i, p, b in client._fetch_parts(None, n, None)]
    client.resplit()
    assert snapshot == [(i, p, b) for n in (1, 2, 3, 5) for i, p, b in client._fetch_parts(None, n, None)]
    assert client._status(client._records(), 5, [])["resplit_needed_issues"] == []
    await client.aclose()


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.mark.asyncio
async def test_resplit_is_atomic_and_refuses_tampered_text(supplement, monkeypatch):
    site = Site()
    client = await old_index(site, supplement, monkeypatch)
    before = [(i, b) for n in (1, 3) for i, _, b in client._fetch_parts(None, n, None)]
    original = supplement.replace_group
    calls = []

    def failing(prefix, rows):
        calls.append(prefix)
        if prefix.endswith(":3:"):
            raise RuntimeError("disk dolu")
        return original(prefix, rows)

    monkeypatch.setattr(supplement, "replace_group", failing)
    with pytest.raises(RuntimeError):
        client.resplit()
    # 3. sayı yazımı yarıda kesildi: eski parçalar bozulmadan duruyor; 1. sayı (önce yazılan) yeni
    assert [(i, b) for i, _, b in client._fetch_parts(None, 3, None)] == [x for x in before if x[0].startswith("sigorta_tahkim:3:")]
    assert client._records()[3]["parser_version"] == 1 and client._records()[1]["parser_version"] == st.PARSER_VERSION
    monkeypatch.setattr(supplement, "replace_group", original)
    with supplement.connect() as con:  # eski parça metni kurcalanır: özet tutmaz
        con.execute("UPDATE documents SET text=text||'x' WHERE id='sigorta_tahkim:3:1'")
    result = client.resplit()
    assert result["skipped"] and result["skipped"][0]["issue"] == 3 and 3 not in result["resplit"]
    await client.aclose()


@pytest.mark.asyncio
async def test_warm_script_resplit_runs_without_network(supplement, monkeypatch, tmp_path, capsys):
    import importlib.util

    site = Site()
    client = await old_index(site, supplement, monkeypatch)
    await client.aclose()
    spec = importlib.util.spec_from_file_location("warm_sigorta2", Path(__file__).resolve().parents[1] / "scripts" / "warm_sigorta_tahkim.py")
    warm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(warm)
    from hukuki_mcp import config

    monkeypatch.setattr(config, "CACHE_PATH", supplement.path.with_name("ictihat.sqlite"))  # gerçek data/ değil
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ağ kullanılmamalı")))
    code = await warm.run_resplit()
    out = capsys.readouterr().out
    assert code == 0 and "yeniden bölünen sayı: 4" in out and "içindekiler/dergi_ek parça sayısı" in out and "ŞÜPHELİ PARÇALAR" in out
    assert "resplit gerekli: []" in out


@pytest.mark.asyncio
async def test_search_reports_issues_that_need_resplit(supplement, monkeypatch):
    site = Site()
    client = await old_index(site, supplement, monkeypatch)
    result = await client.search("kasko")
    assert result["resplit_needed_issues"] == [1, 2, 3, 5] and "resplit" in result["note"]
    client.resplit()
    assert "resplit_needed_issues" not in await client.search("kasko")
    await client.aclose()

# --- OCR rakam/harf hatası: yanlış ama düzgün numara uydurulmaz ----------------------------------------------------
@pytest.mark.parametrize("line", [
    "13.04.2012 tarih ve K-2016/24lO sayılı Hakem Kararı",
    "13.04.2012 tarih ve K-2016/24OO sayılı Hakem Kararı",
    "13.04.2012 tarih ve K-2016/2I5 sayılı Hakem Kararı",
    "13.04.2012 tarih ve K-2016/24lOlOS sayılı Hakem Kararı",
])
def test_ocr_digit_letter_confusion_leaves_number_empty_but_keeps_raw_kunye(line):
    heads = find_headings(f"Karar verildi.\n\n{line}\nGövde metni.\n")
    assert len(heads) == 1 and heads[0]["karar_no"] is None  # yanlış ama düzgün görünen "K-2016/24" üretilmez
    assert heads[0]["kunye"] == line


def test_only_real_anonymisation_remnants_are_dropped_from_the_number():
    assert find_headings("A.\n\n17/12/2015 tarih ve K-2015/14785ural Sayılı Hakem Kararı\nx\n")[0]["karar_no"] == "K-2015/14785"
    assert find_headings("A.\n\n17/12/2015 tarih ve K-2015/14785 orhan ural Sayılı Hakem Kararı\nx\n")[0]["karar_no"] == "K-2015/14785"


# --- GERÇEK eşiklerle (160/600/4000) içindekiler testleri ----------------------------------------------------------
BODY = "Başvuru konusu uyuşmazlık ve yargılama usulüne ilişkin açıklamalar burada uzun uzun devam eder. " * 14


def real_fixture(name):
    return normalize_text((FIX / name).read_text(encoding="utf-8"))


def test_real_thresholds_contents_without_page_numbers_issue49_excerpt(real_toc_gaps):
    text = real_fixture("ocr_icindekiler_sayfa_no_kayip.txt")
    assert "YoksunKalma)......" in text and "202 1/İHK-43709" in text  # sayfa numarası kaybolmuş, OCR boşlukları
    parts = split_issue(text)
    assert "".join(p["text"] for p in parts) == text
    assert [p["kind"] for p in parts] == ["dergi_ek", "karar"] and parts[1]["karar_no"] == "K-2022/69012"
    assert "İHK-9552" in parts[0]["text"] and parts[0].get("karar_no") is None
    # içindekilerde numarası olup gövdede karşılığı bulunmayanlar şüpheli olarak bildirilir (alıntıda gövde yok)
    assert "2022/İHK-9552" in st.unmatched_dropped(text)


def test_real_thresholds_toc_directly_followed_by_first_real_decision_and_unmatched_report(real_toc_gaps):
    toc = (
        "İÇİNDEKİLER\n"
        "05.04.2010 Tarih ve K-2010/92 Sayılı Hakem Kararı........ 3\n"
        "06.04.2010 Tarih ve K-2010/93 Sayılı Hakem Kararı........ 9\n"
    )
    first = f"05.04.2010 Tarih ve K-2010/92 Sayılı Hakem Kararı\n{BODY}\n***\n\n"
    second = f"06.04.2010 Tarih ve K-2010/93 Sayılı Hakem Kararı\n{BODY}\n"
    text = toc + "2\n" + first + second  # sayfa işareti yok: içindekiler hemen karara bitişir
    parts = split_issue(text)
    assert [p.get("karar_no") for p in parts] == [None, "K-2010/92", "K-2010/93"]
    assert st.unmatched_dropped(text) == []  # her içindekiler numarasının gövdede karşılığı var
    assert st.unmatched_dropped(toc + "2\n" + first) == ["K-2010/93"]  # ikinci karar gövdede yok: şüpheli


def test_real_thresholds_heading_right_after_section_title_is_kept(real_toc_gaps):
    text = (
        f"11.01.2020 Tarih ve K-2020/1 Sayılı Hakem Kararı\n{BODY}\nKarar verildi. 20.01.2020\n"
        "II. KARAYOLLARI MOTORLU ARAÇLAR ZORUNLU MALİ SORUMLULUK (TRAFİK) SİGORTASI POLİÇESİNDEN DOĞAN KARARLAR\n"
        f"12.01.2020 Tarih ve K-2020/2 Sayılı Hakem Kararı\n{BODY}\n"
    )
    assert [h["karar_no"] for h in find_headings(text)] == ["K-2020/1", "K-2020/2"]


def test_real_thresholds_quoted_heading_two_lines_after_a_real_one_is_not_a_contents_line(real_toc_gaps):
    """Belgelenmiş davranış: gerçek künyenin hemen ardında, öncesinde boş satır olan tarihli künye benzeri satır
    içindekiler sayılmaz (gerçek künye atılmaz). Alıntı ayrı bir (kısa) parça olur; warm özetinde 'kısa parça' olarak görünür."""
    text = (
        "15.06.2026 Tarih ve K-2026/1 Sayılı Hakem Kararı\nBaşvuru konusu.\n\n"
        "12.03.2019 tarih ve K-2019/1234 sayılı Hakem Kararı.\nBu karara karşı itiraz edilmemiştir.\n"
    )
    heads = find_headings(text)
    assert [h["karar_no"] for h in heads] == ["K-2026/1", "K-2019/1234"]  # gerçek künye korundu
    parts = [p for p in split_issue(text) if p["kind"] == "karar"]
    assert parts[0]["karar_no"] == "K-2026/1" and len(parts[0]["text"]) < 1500 and len(parts[1]["text"]) < 1500  # warm: kısa parça


def test_real_thresholds_three_close_candidates_form_a_cluster_even_without_leaders(real_toc_gaps):
    lines = "\n".join(f"{10 + i}.01.2020 Tarih ve K-2020/{i + 1} Sayılı Hakem Kararı (Kasko)" for i in range(4))
    text = f"Giriş.\n\n{lines}\n\n--- Sayfa 3/9 ---\n11.02.2020 Tarih ve K-2020/99 Sayılı Hakem Kararı\n{BODY}\n"
    assert [h["karar_no"] for h in find_headings(text)] == ["K-2020/99"]


# --- resplit: kayıt eksikleri --------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_resplit_skips_issue_without_any_digest_and_uses_length_as_weaker_check(supplement, monkeypatch):
    site = Site()
    client = await old_index(site, supplement, monkeypatch)
    with supplement.connect() as con:
        for n, drop in ((1, ("text_sha256",)), (3, ("text_sha256", "text_characters"))):
            payload = json.loads(con.execute("SELECT payload FROM documents WHERE id=?", (f"sigorta_tahkim_issue:{n}",)).fetchone()[0])
            for key in drop:
                payload.pop(key, None)
            con.execute("UPDATE documents SET payload=? WHERE id=?", (json.dumps(payload), f"sigorta_tahkim_issue:{n}"))
    result = client.resplit()
    assert 1 in result["resplit"]  # uzunlukla doğrulandı
    assert 3 not in result["resplit"] and "özet yok" in [s for s in result["skipped"] if s["issue"] == 3][0]["reason"]
    await client.aclose()


@pytest.mark.asyncio
async def test_resplit_marks_all_parts_ocr_when_record_says_ocr_but_no_part_is_flagged(supplement, monkeypatch):
    site = Site()
    client = await old_index(site, supplement, monkeypatch)
    with supplement.connect() as con:
        payload = json.loads(con.execute("SELECT payload FROM documents WHERE id='sigorta_tahkim_issue:5'").fetchone()[0])
        payload["ocr"] = True
        payload.pop("ocr_page_numbers", None)
        con.execute("UPDATE documents SET payload=? WHERE id='sigorta_tahkim_issue:5'", (json.dumps(payload),))
    assert all(not p.get("ocr") for _, p, _ in client._fetch_parts(None, 5, None))
    client.resplit()
    parts = client._fetch_parts(None, 5, None)
    assert len(parts) == 4 and all(p.get("ocr") is True and p.get("ocr_warning") for _, p, _ in parts)  # fazla uyarı, eksik değil
    await client.aclose()


@pytest.mark.asyncio
async def test_other_process_indexing_is_not_waited_for_and_reported(supplement, monkeypatch):
    site = Site(texts={5: issue5()})
    client, _ = await full_index(site, supplement)
    before = len(site.requests)
    monkeypatch.setattr(client, "_lock_acquire", lambda: st.BUSY_MESSAGE)
    status = await client.ensure_index(budget=600)
    assert len(site.requests) == before and status["complete"] is False and status["index_busy"] == st.BUSY_MESSAGE
    assert status["errors"][0]["error"] == "sigorta_tahkim_index_busy"
    found = await client.search("kasko")
    assert found["incomplete"] is True and st.BUSY_MESSAGE in found["note"] and "henüz tamam değil" not in found["note"]
    with pytest.raises(st.SigortaTahkimError) as exc:
        client.resplit()
    assert exc.value.code == "sigorta_tahkim_index_busy"
    await client.aclose()


@pytest.mark.asyncio
async def test_lock_is_held_until_background_issue_work_finishes_after_cancel(supplement):
    import threading

    gate = threading.Event()

    def slow_convert(data):
        gate.wait(10)
        return fake_convert(data)

    site = Site(texts={5: issue5()})
    client = site.client(supplement, pdf_to_text=slow_convert)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(client.ensure_index(budget=600), 0.5)  # Upstream süre sınırı gibi
    assert client._lock_users == 1 and client._inflight  # çağrı bitti, sayı işi sürüyor: kilit hâlâ tutuluyor
    gate.set()
    await asyncio.gather(*client._inflight.values(), return_exceptions=True)
    await asyncio.sleep(0)
    assert client._lock_users == 0
    await client.aclose()


def test_pdf_fields_live_in_light_module_and_server_reexports_them():
    import hukuki_mcp.institution_meta as meta
    from hukuki_mcp import server

    assert server._pdf_fields is meta._pdf_fields and server.OCR_WARNING == meta.OCR_WARNING


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl yalnız Linux'ta (VPS)")
def test_real_file_lock_blocks_a_second_client_until_released(supplement):
    first, second = SigortaTahkimClient(supplement=supplement), SigortaTahkimClient(supplement=supplement)
    assert first._lock_acquire() is None
    assert second._lock_acquire() == st.BUSY_MESSAGE
    first._lock_release()
    assert second._lock_acquire() is None
    second._lock_release()
