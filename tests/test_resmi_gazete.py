"""Resmî Gazete fihristi: ayrıştırma, değişiklik eşleştirme, metne işlenmiş mi, kapsam uyarıları."""

from datetime import date
from pathlib import Path

import httpx
import pytest

from hukuki_mcp.resmi_gazete import RgStore, check, parse_index, update

FIXTURE = Path(__file__).parent / "fixtures" / "resmi_gazete_20261028.htm"
URL = "https://www.resmigazete.gov.tr/eskiler/2026/10/20261028.htm"


def test_real_index_page_is_parsed():
    parsed = parse_index(FIXTURE.read_bytes().decode("cp1254"), URL)
    assert parsed["sayi"] == "33414"
    titles = [i["title"] for i in parsed["items"]]
    assert "Binalar ile Yerleşmeler İçin Yeşil Sertifika Yönetmeliğinde Değişiklik Yapılmasına Dair Yönetmelik" in titles
    first = parsed["items"][0]
    assert first["section"] == "YÖNETMELİKLER"
    assert first["url"] == "https://www.resmigazete.gov.tr/eskiler/2026/10/20261028-1.htm"
    # İlan bölümü (main.aspx bağlantıları) fihriste girmez.
    assert not any("İlân" in t for t in titles)


def store_with(tmp_path, pages):
    store = RgStore(tmp_path / "rg.sqlite")
    for day, part, sayi, items in pages:
        store.save(day, part, "ok", {"sayi": sayi, "items": items, "mukerrer": []})
    return store


def item(title, section="YÖNETMELİKLER", kanun_no=None):
    return {"section": section, "title": title, "url": "https://www.resmigazete.gov.tr/x.htm", "kanun_no": kanun_no}


def test_amendment_is_found_by_title_with_turkish_suffixes(tmp_path):
    store = store_with(tmp_path, [
        ("2026-10-20", "", "33406", [item("Türk Borçlar Kanunu ile Bazı Kanunlarda Değişiklik Yapılmasına Dair Kanun",
                                          "KANUNLAR", "7560")]),
        ("2026-10-21", "", "33407", [item("Kişisel Verilerin Korunması Kanunu Uygulama Yönetmeliği")]),  # yeni, değişiklik değil
        ("2026-10-22", "", "33408", [item("Elektronik Tebliğde Değişiklik Yapılmasına Dair Tebliğ", "TEBLİĞLER")]),
    ])
    hit = check("TÜRK BORÇLAR KANUNU", store=store, today=date(2026, 10, 29))
    assert hit["durum"] == "degisiklik_var" and hit["degistiren_duzenlemeler"][0]["rg_sayi"] == "33406"
    assert "doğrulayın" in hit["uyari"]
    assert check("Elektronik Tebliği", store=store, today=date(2026, 10, 29))["durum"] == "degisiklik_var"
    none = check("Kişisel Verilerin Korunması Kanunu", store=store, today=date(2026, 10, 29))
    assert none["durum"] == "degisiklik_bulunmadi"


def test_reflected_amendment_is_marked_from_footnotes(tmp_path):
    store = store_with(tmp_path, [
        ("2026-10-20", "", "33406", [item("Gümrük Yönetmeliğinde Değişiklik Yapılmasına Dair Yönetmelik")]),
    ])
    done = check("Gümrük Yönetmeliği", body="... (Değişik:RG-20/10/2026-33406) ...", store=store, today=date(2026, 10, 29))
    assert done["degistiren_duzenlemeler"][0]["metinde_izi_var"] is True
    todo = check("Gümrük Yönetmeliği", body="eski metin", store=store, today=date(2026, 10, 29))
    assert todo["degistiren_duzenlemeler"][0]["metinde_izi_var"] is False
    assert "dipnotlarında görünmüyor" in todo["uyari"]


def test_omnibus_laws_are_listed_only_as_possible_for_laws(tmp_path):
    store = store_with(tmp_path, [
        ("2026-10-10", "", "33396", [item("Vergi Kanunları ile Bazı Kanunlarda Değişiklik Yapılmasına Dair Kanun",
                                          "KANUNLAR", "7555")]),
    ])
    law = check("İCRA VE İFLAS KANUNU", store=store, today=date(2026, 10, 29))
    assert law["durum"] == "degisiklik_bulunmadi" and law["olasi_torba_kanunlar"]
    assert "olasi_torba_kanunlar" not in check("Gümrük Yönetmeliği", store=store, today=date(2026, 10, 29))


def test_missing_or_stale_index_is_reported_not_hidden(tmp_path):
    empty = check("Türk Borçlar Kanunu", store=RgStore(tmp_path / "yok.sqlite"), today=date(2026, 10, 29))
    assert empty["durum"] == "fihrist_yok"
    store = store_with(tmp_path, [("2026-10-01", "", "33380", [])])
    stale = check("Türk Borçlar Kanunu", store=store, today=date(2026, 10, 29))
    assert "kontrol edilmedi" in stale["kapsam_uyari"]
    assert check(None, store=store, today=date(2026, 10, 29))["durum"] == "baslik_bilinmiyor"


@pytest.mark.asyncio
async def test_update_reads_mukerrer_and_skips_known_days(tmp_path):
    html = FIXTURE.read_bytes()
    mukerrer = ('<p>28 Ekim 2026 Tarihli ve 33414 (1. Mükerrer) Sayılı Resmî Gazete</p><b>KANUNLAR</b>'
                '<a href="20261028M1-1.htm">–– Türk Ticaret Kanununda Değişiklik Yapılmasına Dair Kanun</a>').encode("cp1254")
    main = html.replace(b"</body>", b'<a href="http://www.resmigazete.gov.tr/eskiler/2026/10/20261028M1.htm">M</a></body>')
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path.endswith("20261028.htm"):
            return httpx.Response(200, content=main)
        if request.url.path.endswith("20261028M1.htm"):
            return httpx.Response(200, content=mukerrer)
        return httpx.Response(404)

    store = RgStore(tmp_path / "rg.sqlite")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await update(store, days=3, today=date(2026, 10, 29), client=client)
    assert report["fetched"] == 2
    assert store.page("2026-10-28", "M1")["sayi"] == "33414"
    hit = check("TÜRK TİCARET KANUNU", store=store, today=date(2026, 10, 29))
    assert hit["degistiren_duzenlemeler"][0]["mukerrer"] == "M1"


def test_name_inside_another_title_is_not_a_match(tmp_path):
    store = store_with(tmp_path, [
        ("2026-10-20", "", "33406", [item("Serbest Bölgeler Gümrük Yönetmeliğinde Değişiklik Yapılmasına Dair Yönetmelik")]),
        ("2026-10-21", "", "33407", [item("Vergi Usul Kanunu ile Gelir Vergisi Kanununda Değişiklik Yapılmasına Dair Kanun",
                                          "KANUNLAR", "7561")]),
    ])
    assert check("Gümrük Yönetmeliği", store=store, today=date(2026, 10, 29))["durum"] == "degisiklik_bulunmadi"
    assert check("GELİR VERGİSİ KANUNU", store=store, today=date(2026, 10, 29))["durum"] == "degisiklik_var"


def test_circumflex_spelling_differences_still_match(tmp_path):
    store = store_with(tmp_path, [
        ("2026-10-20", "", "33406", [item("Hakimler ve Savcılar Kanununda Değişiklik Yapılmasına Dair Kanun", "KANUNLAR")]),
        ("2026-10-21", "", "33407", [item("Millî Eğitim Bakanlığı Ortaöğretim Kurumları Yönetmeliğinde Değişiklik Yapılmasına Dair Yönetmelik")]),
    ])
    assert check("HÂKİMLER VE SAVCILAR KANUNU", store=store, today=date(2026, 10, 29))["durum"] == "degisiklik_var"
    assert check("Milli Eğitim Bakanlığı Ortaöğretim Kurumları Yönetmeliği", store=store,
                 today=date(2026, 10, 29))["durum"] == "degisiklik_var"


def test_not_found_always_says_it_is_not_proof(tmp_path):
    store = store_with(tmp_path, [("2026-10-28", "", "33414", [])])
    result = check("Türk Borçlar Kanunu", store=store, today=date(2026, 10, 29))
    assert result["durum"] == "degisiklik_bulunmadi" and "kanıtlamaz" in result["not"]


@pytest.mark.asyncio
async def test_broken_page_and_failed_mukerrer_are_retried_not_marked_ok(tmp_path):
    html = FIXTURE.read_bytes()
    main = html.replace(b"</body>", b'<a href="http://www.resmigazete.gov.tr/eskiler/2026/10/20261028M1.htm">M</a></body>')
    state = {"m1": 503}

    def handler(request):
        path = request.url.path
        if path.endswith("20261027.htm"):
            return httpx.Response(200, content=b"<html>Bakim calismasi</html>")
        if path.endswith("20261028.htm"):
            return httpx.Response(200, content=main)
        if path.endswith("20261029.htm"):
            return httpx.Response(200, content=html)
        if path.endswith("20261028M1.htm"):
            return httpx.Response(state["m1"], content=FIXTURE.read_bytes().replace(b"20261028-", b"20261028M1-"))
        return httpx.Response(404)

    store = RgStore(tmp_path / "rg.sqlite")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await update(store, days=5, today=date(2026, 10, 31), client=client)
        assert store.page("2026-10-27")["status"] == "bos_sayfa"
        assert store.page("2026-10-28")["status"] == "mukerrer_eksik"
        cov = store.coverage()
        assert cov["gun"] == 1 and cov["eksik_gun"] == 2
        assert "alınamadı" in check("Türk Borçlar Kanunu", store=store, today=date(2026, 10, 31))["kapsam_uyari"]
        state["m1"] = 200
        await update(store, days=5, today=date(2026, 10, 31), client=client)
    assert store.page("2026-10-28")["status"] == "ok" and store.page("2026-10-28", "M1")["status"] == "ok"
