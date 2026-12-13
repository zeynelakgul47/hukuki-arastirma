"""0.4.30: kurum kararlarında kural tabanlı `baglayicilik` (sabit açıklama) ve `sonuc` (hüküm pasajı) alanları.

Fixture'lar gerçek kurum metinleridir (tests/fixtures/kurum_sonuc/, 07.11.2026'da alındı). Ölçüt: yanlış pasaj
vermektense pasaj vermemek; verilen pasaj her zaman okunan metnin birebir alt dizgisidir."""

import sys
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))

from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.institution_meta import BINDING_NOTE, binding_effect, result_passage  # noqa: E402
from hukuki_mcp.tools_v2 import INSTITUTIONS, register  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "kurum_sonuc"


def fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def chunk(kurum, text, **extra):
    key = "markdown_chunk" if kurum in ("btk", "rekabet", "gib") else "markdown_content"
    return {key: text, "current_page": 1, "total_pages": 1, **extra}


def passage(kurum, name, **extra):
    value = chunk(kurum, fx(name), **extra)
    result = result_passage(kurum, value)
    if result["sonuc"]:
        assert result["sonuc"]["metin"] in fx(name), "pasaj okunan metnin birebir alt dizgisi olmalı"
        assert result["sonuc"]["uyari"]
    return result


# --- sonuc: gerçek metinlerde doğru pasaj ----------------------------------------------------------------------
def test_bddk_single_sentence_decision_starts_after_premise():
    s = passage("bddk", "bddk_1347.txt")["sonuc"]
    assert s["metin"].startswith("Bank Mellat") and s["metin"].endswith("karar verilmiştir.")
    assert "Bakanlık" not in s["metin"] and "Karar Sayısı" not in s["metin"]  # künye/ön bilgi pasaja girmez


def test_bddk_bulleted_decision_keeps_every_item():
    s = passage("bddk", "bddk_1349.txt")["sonuc"]
    assert s["metin"].startswith("- Banka Kartları") and "Kuruluş Birliklerine" in s["metin"]
    assert s["metin"].endswith("karar verilmiştir.")


def test_btk_decision_and_multi_paragraph_list():
    s = passage("btk", "btk_2023_tarsim.txt")["sonuc"]
    assert s["metin"].startswith("5809 sayılı") and "172" in s["metin"] and s["metin"].endswith("karar\nverilmiştir.")
    # "...hususlarına karar verilmiştir." tek başına anlamsızdır: maddeler önceki paragraflarla birlikte gelir
    s = passage("btk", "btk_liste_maddeli.txt")["sonuc"]
    assert "1/B maddesine" in s["metin"] and "hususlarına karar verilmiştir." in s["metin"]
    assert len(s["metin"]) > 200


def test_kvkk_summary_takes_whole_bullet_list_after_premise():
    s = passage("kvkk", "kvkk_2024_592_tail.txt")["sonuc"]
    assert s["metin"].count("hatırlatılmasına") == 2 and "talimatlandırılmasına" in s["metin"]
    assert "hareketle" not in s["metin"] and s["metin"].endswith("karar verilmiştir.")


def test_uyusmazlik_heading_stops_before_signatures():
    s = passage("uyusmazlik", "uyusmazlik_2026_366_tail.txt")["sonuc"]
    assert s["yontem"] == "baslik" and s["metin"].startswith("HÜKÜM") and s["metin"].endswith("karar verildi.")
    assert "Başkan" not in s["metin"]


def test_uyusmazlik_quoted_aym_hukum_is_not_taken_as_own_hukum():
    # 2026/306 (13.12.2026 Yargı PRO karşılaştırması): gerekçede alıntılanan AYM kararının "V. HÜKÜM"ü (iptal)
    # kararın kendi "VI. HÜKÜM"ünden önce geliyor; kararın kendi hükmü alınmalı.
    s = passage("uyusmazlik", "uyusmazlik_2026_306_alinti_hukum.txt")["sonuc"]
    assert s["yontem"] == "baslik" and s["metin"].startswith("HÜKÜM")
    assert "ADLİ YARGININ GÖREVLİ OLDUĞUNA" in s["metin"]
    assert "2942" not in s["metin"] and "İPTALİNE" not in s["metin"]


@pytest.mark.xfail(reason="Bilinen sınır (0.4.34.5 kontrolcü): alıntılanan karar kendi karşı oyunu içeriyorsa "
                   "gövdedeki ilk karşı oy alıntıya düşer; yine alıntının HÜKÜM'ü seçilir.", strict=True)
def test_uyusmazlik_quoted_hukum_followed_by_quoted_dissent_known_limit():
    text = (
        "IV. GEREKÇE\nAnayasa Mahkemesinin kararı şöyledir:\nV. HÜKÜM\nKuralın İPTALİNE oy çokluğuyla karar verildi.\n"
        "KARŞIOY GEREKÇESİ\nKatılmıyorum.\nBu nedenle adli yargı görevlidir.\n\n"
        "VI. HÜKÜM\nAçıklanan gerekçelerle; Davanın çözümünde ADLİ YARGININ GÖREVLİ OLDUĞUNA oy birliği ile karar verildi.\n"
    )
    s = result_passage("uyusmazlik", chunk("uyusmazlik", text))["sonuc"]
    assert "ADLİ YARGININ GÖREVLİ OLDUĞUNA" in s["metin"]


def test_rekabet_last_page_with_result_heading_and_with_dissent_only():
    s = passage("rekabet", "rekabet_ba76_son_sayfa.txt", total_pages=3, current_page=3)["sonuc"]
    assert s["metin"].startswith("SONUÇ") and "OYBİRLİĞİ ile karar verilmiştir." in s["metin"]
    # Son sayfa yalnız karşı oy gerekçesi: yanlış pasaj verilmez, açıklayıcı not döner
    r = passage("rekabet", "rekabet_88f3_son_sayfa_karsi_oy.txt", total_pages=36, current_page=36)
    assert r["sonuc"] is None and "karşı oy" in r["sonuc_notu"]


# --- Sayıştay: türe göre -------------------------------------------------------------------------------------------
def test_sayistay_genel_kurul_heading_ignores_earlier_and_later_minority_sections():
    value = {"decision_type": "genel_kurul", "markdown_content": fx("sayistay_genelkurul_excerpt.txt")}
    s = result_passage("sayistay", value)["sonuc"]
    assert s["yontem"] == "baslik" and s["metin"].startswith("SONUÇ")
    assert s["metin"].endswith("16.10.2017 tarihinde çoğunlukla karar verildi.") and "AZINLIK" not in s["metin"]


def test_sayistay_daire_uses_final_sentence_but_temyiz_is_disabled():
    daire = {"decision_type": "daire", "markdown_content": fx("sayistay_daire_38315_tail.txt")}
    s = result_passage("sayistay", daire)["sonuc"]
    assert s["metin"].endswith("oy birliğiyle karar verildi.") and "ilişilecek husus bulunmadığına" in s["metin"]
    # Temyiz Kurulu: hüküm başta/ortada büyük harfli bentlerde, sonda gerekçe var → yanlış pasaj üretmemeli
    temyiz = {"decision_type": "temyiz_kurulu", "markdown_content": fx("sayistay_temyiz_31752_excerpt.txt")}
    r = result_passage("sayistay", temyiz)
    assert r["sonuc"] is None and "Temyiz Kurulu" in r["sonuc_notu"]


def test_sayistay_unknown_type_without_heading_gives_nothing():
    # Başlıksız metinde son "karar verildi" cümlesi gerekçedeki atıf olabilir: yalnız Daire'de güvenilir
    value = {"markdown_content": fx("sayistay_daire_38315_tail.txt")}
    assert result_passage("sayistay", value)["sonuc"] is None


# --- sonuc: güvenlik kapıları ----------------------------------------------------------------------------------------
def test_not_last_page_points_to_last_page_without_extra_request():
    r = result_passage("bddk", chunk("bddk", fx("bddk_1347.txt"), total_pages=4, current_page=2))
    assert r["sonuc"] is None and "page_number=4" in r["sonuc_notu"] and "2/4" in r["sonuc_notu"]


def test_disabled_institutions_say_so():
    for kurum in ("gib", "sigorta_tahkim"):
        r = result_passage(kurum, chunk(kurum, "Bu itibarla karar verildi."))
        assert r["sonuc"] is None and "otomatik ayıklanmaz" in r["sonuc_notu"]


def test_incomplete_error_and_empty_bodies_never_yield_a_passage():
    assert "eksik" in result_passage("btk", chunk("btk", fx("btk_2023_tarsim.txt"), pdf_incomplete=True))["sonuc_notu"]
    assert result_passage("btk", chunk("btk", "x karar verilmiştir.", error_message="boom")) == {"sonuc": None, "sonuc_notu": None}
    assert result_passage("btk", chunk("btk", "  ")) == {"sonuc": None, "sonuc_notu": None}
    assert result_passage("btk", None) == {"sonuc": None, "sonuc_notu": None}


def test_conditional_sentences_are_not_decisions():
    # GİB/gerekçe dilinde "karar verilmesi halinde" hüküm değildir
    text = "Sermayenin tamamlanmasına karar verilmesi halinde her ortak payı oranında katılır.\n\nSonuç olarak durum budur."
    assert result_passage("btk", chunk("btk", text))["sonuc"] is None


def test_ocr_adds_warning_and_long_passage_is_flagged_not_cut_midway():
    value = chunk("btk", "başlangıç " + "kelime " * 600 + "hususuna karar verilmiştir.", ocr=True)
    s = result_passage("btk", value)["sonuc"]
    assert s["kesildi"] is True and s["metin"].endswith("karar verilmiştir.") and len(s["metin"]) <= 1500
    assert "OCR" in s["uyari"]


# --- baglayicilik --------------------------------------------------------------------------------------------------------
def test_binding_text_exists_for_every_active_institution_and_sayistay_by_type():
    for kurum in INSTITUTIONS:
        text = binding_effect(kurum)
        assert text and text.endswith(BINDING_NOTE), kurum
    daire = binding_effect("sayistay", {"decision_type": "daire"})
    temyiz = binding_effect("sayistay", {"document_data": {"decision_type": "temyiz_kurulu"}})
    assert "temyize açıktır" in daire and "olağanüstü yollar" in temyiz and daire != temyiz
    assert "sonuncudur" not in temyiz and "sonuncudur" not in binding_effect("sayistay")
    assert binding_effect("yok") is None
    assert "ÖZETİDİR" in binding_effect("kvkk") and "SEÇİLMİŞ" in binding_effect("sigorta_tahkim")


# --- araç düzeyi -----------------------------------------------------------------------------------------------------------
class EmptyIndex:
    def get(self, identity):
        return None

    def status(self):
        return {"ready": False, "complete": False}

    def search(self, *a, **kw):
        return {"results": [], "coverage": {"complete": False}}


class Live:
    states = None

    def __init__(self, values):
        self.values = values
        self.calls = 0

    async def search(self, *a, **kw):
        return {"results": []}

    async def call(self, name, args):
        self.calls += 1
        return self.values[name]


def make_app(tmp_path, values):
    cache = IctihatCache(tmp_path / "ictihat.sqlite")
    app = FastMCP("test")
    register(app, cache, EmptyIndex(), Live(values))
    return app


@pytest.mark.asyncio
async def test_getir_adds_fields_live_and_cached_but_not_on_errors(tmp_path):
    bddk = {
        "kurum": "bddk", "id": "1347", "markdown_content": fx("bddk_1347.txt"),
        "page_number": 1, "total_pages": 1, "source_note": "x",
    }
    values = {"get_bddk_kurul_document_markdown": bddk, "search_bddk_kurul_decisions": {"results": []}}
    app = make_app(tmp_path, values)
    async with Client(app) as client:
        params = {"kurum": "bddk", "parametreler": {"id": "1347"}}
        live = (await client.call_tool("kurum_karari_getir", params)).data
        cached = (await client.call_tool("kurum_karari_getir", params)).data
        assert live["origin"] == "canli" and cached["origin"] == "onbellek"
        for got in (live, cached):
            assert got["sonuc"]["metin"].endswith("karar verilmiştir.") and "idari işlemdir" in got["baglayicilik"]
            assert got["data"]["markdown_content"] == fx("bddk_1347.txt")  # karar metni değişmez
        # arama zarfında bağlayıcılık tek kez, sonuç satırlarında yok
        found = (await client.call_tool("kurum_karari_ara", {"kurum": "bddk", "query": "faaliyet"})).data
        assert "idari işlemdir" in found["baglayicilik"] and "baglayicilik" not in found["data"]


@pytest.mark.asyncio
async def test_getir_sayistay_computes_result_on_full_text_whatever_the_page(tmp_path):
    body = "Gerekçe satırı. " * 2600 + "\n\nSONUÇ\n\nİlişilecek husus bulunmadığına oy birliğiyle karar verildi."
    assert len(body) > 40000  # 3 sayfa (20 bin karakter)
    sayistay = {"decision_type": "daire", "decision_id": "7", "markdown_content": body, "source_url": "https://x"}
    app = make_app(tmp_path, {INSTITUTIONS["sayistay"][2]: sayistay})
    async with Client(app) as client:
        got = (await client.call_tool(
            "kurum_karari_getir", {"kurum": "sayistay", "parametreler": {"decision_id": "7", "decision_type": "daire", "page_number": 1}}
        )).data
        assert got["data"]["page_number"] == 1 and got["data"]["total_pages"] >= 3
        assert got["sonuc"]["metin"].endswith("oy birliğiyle karar verildi.") and "temyize açıktır" in got["baglayicilik"]
        missing = (await client.call_tool(
            "kurum_karari_getir", {"kurum": "sayistay", "parametreler": {"decision_id": "7", "decision_type": "daire", "page_number": 99}}
        )).data
        assert missing["error"] == "page_not_found" and "sonuc" not in missing


@pytest.mark.asyncio
async def test_paged_institution_page_one_points_to_last_page_and_error_has_no_fields(tmp_path):
    page1 = {
        "karar_id": "k1", "markdown_chunk": "ilk sayfa metni", "current_page": 1, "total_pages": 5, "is_paginated": True,
    }
    err = {"karar_id": "k2", "markdown_chunk": "", "error_message": "HTTP 404"}
    app = make_app(tmp_path, {INSTITUTIONS["rekabet"][2]: page1})
    async with Client(app) as client:
        got = (await client.call_tool("kurum_karari_getir", {"kurum": "rekabet", "parametreler": {"karar_id": "k1"}})).data
        assert "sonuc" not in got and "page_number=5" in got["sonuc_notu"] and got["baglayicilik"]
    (tmp_path / "e").mkdir()
    app = make_app(tmp_path / "e", {INSTITUTIONS["rekabet"][2]: err})
    async with Client(app) as client:
        got = (await client.call_tool("kurum_karari_getir", {"kurum": "rekabet", "parametreler": {"karar_id": "k2"}})).data
        assert got["error"] == "empty_or_failed_document" and "sonuc" not in got and "sonuc_notu" not in got


# --- kontrolcü bulguları (0.4.30 1. tur) -------------------------------------------------------------------------
def test_dissent_headings_in_any_case_cut_the_passage_and_block_final_sentence_fallback():
    # Başlık yöntemi: karşı oy gerekçesi (küçük harfli, numarasız) hüküm sayılmaz
    text = (
        "G. SONUÇ\n\nİşleme izin verilmesine OYÇOKLUĞU ile karar verilmiştir.\n\n"
        "Karşı oy gerekçesi: Çoğunluk görüşüne katılmıyoruz; işlemin yasaklanmasına karar verilmesi gerekirdi, "
        "başka bir yaklaşımla karar verilmiştir."
    )
    s = result_passage("rekabet", chunk("rekabet", text))["sonuc"]
    assert s["metin"].endswith("OYÇOKLUĞU ile karar verilmiştir.") and "Karşı oy" not in s["metin"]
    # Son cümle yöntemi: sonda farklı gerekçe/karşı oy bölümü varsa pasaj verilmez
    for tail in ("FARKLI GEREKÇE", "Karşı Oy Gerekçesi", "IV. AZINLIK GÖRÜŞÜ", "Ek gerekçe:"):
        text = f"İşleme izin verilmesine karar verilmiştir.\n\n{tail}\n\nBen farklı düşünüyorum, ret kararı verilmiştir."
        assert result_passage("btk", chunk("btk", text))["sonuc"] is None, tail
    # Hüküm cümlesi içindeki "karşı oy çokluğuyla" bir bölüm başlığı değildir
    inline = "Başvurunun kabulüne, azınlık görüşlerine karşı oy çokluğuyla karar verilmiştir."
    assert result_passage("btk", chunk("btk", inline))["sonuc"]["metin"] == inline


def test_uppercase_word_that_is_not_a_heading_is_ignored():
    # "HÜKÜM UYUŞMAZLIĞI" / "SONUÇ OLARAK" başlık değil; sonraki anlatım cümlesi hüküm sayılmamalı
    text = (
        "HÜKÜM UYUŞMAZLIĞI konusunda tarafların iddiaları özetlenmiştir. Davacının davasının reddine karar verilmiştir "
        "diye anlatılan ilk derece kararı temyiz edilmiştir. SONUÇ OLARAK dosya incelenmektedir."
    )
    assert result_passage("uyusmazlik", chunk("uyusmazlik", text))["sonuc"] is None
    # Gerçek başlık ("V. HÜKÜM Açıklanan...") hâlâ çalışır
    real = "gerekçe metni.\n\nV. HÜKÜM Açıklanan gerekçelerle; başvurunun kabulüne, 01/01/2026 tarihinde karar verildi."
    assert result_passage("uyusmazlik", chunk("uyusmazlik", real))["sonuc"]["metin"].startswith("HÜKÜM")


def test_binding_not_stored_on_local_records_only_in_envelope(tmp_path):
    import asyncio

    app = make_app(tmp_path, {"get_bddk_kurul_document_markdown": {
        "kurum": "bddk", "id": "9", "markdown_content": fx("bddk_1347.txt"), "page_number": 1, "total_pages": 1}})

    async def run():
        async with Client(app) as client:
            await client.call_tool("kurum_karari_getir", {"kurum": "bddk", "parametreler": {"id": "9"}})
            return (await client.call_tool("kurum_karari_ara", {"kurum": "bddk", "query": "Mellat", "kaynak": "yerel"})).data

    local = asyncio.run(run())
    assert all("baglayicilik" not in row for row in local.get("results", []))


# --- kontrolcü bulguları (0.4.30 2. tur) -------------------------------------------------------------------------
def test_table_of_contents_heading_is_not_a_result_heading():
    toc = "İÇİNDEKİLER\nIII. SONUÇ ..... 5\nHÜKÜM .... 7\n\nGiriş: davacının talebinin reddine karar verilmiştir.\n\n"
    real = "V. HÜKÜM Açıklanan gerekçelerle; başvurunun kabulüne karar verildi."
    s = result_passage("uyusmazlik", chunk("uyusmazlik", toc + real))["sonuc"]
    assert s["metin"] == "HÜKÜM Açıklanan gerekçelerle; başvurunun kabulüne karar verildi."
    # Gerçek başlık yoksa içindekiler satırı tek başına pasaj üretmez
    assert result_passage("uyusmazlik", chunk("uyusmazlik", toc))["sonuc"] is None


@pytest.mark.parametrize("marker", ["KARŞIOY YAZISI", "Karşıoy", "AZINLIK OYU", "Azınlık oyu", "Karşı oy yazısı"])
def test_more_dissent_spellings_end_the_result_passage(marker):
    text = f"SONUÇ\n\nBaşvurunun kabulüne karar verildi.\n\n{marker}\n\nBen katılmıyorum, reddine karar verildi."
    s = result_passage("sayistay", {"decision_type": "daire", "markdown_content": text})["sonuc"]
    assert s["metin"].endswith("kabulüne karar verildi.") and "katılmıyorum" not in s["metin"]
    one_line = f"HÜKÜM Kabulüne karar verildi. {marker.upper()} Reddine karar verildi."
    s = result_passage("uyusmazlik", chunk("uyusmazlik", one_line))["sonuc"]
    assert "Reddine" not in s["metin"]


def test_sayistay_daire_binding_does_not_claim_unappealed_awards_are_unfinal():
    daire = binding_effect("sayistay", {"decision_type": "daire"})
    assert "temyiz süresi dolmamışsa" in daire and "temyiz edilmemişse" not in daire
