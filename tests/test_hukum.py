"""Ek 3: hüküm fıkrası kuralları (hukuki_mcp/hukum.py) — gerçek karar sonlarından alınmış örneklerle."""

from hukuki_mcp.hukum import hukum

FILL = "Gerekçe metni. " * 40


def _doc(tail: str) -> str:
    return FILL + tail


def test_danistay_onama_gerekce_kalibi_bozma_sayilmaz():
    out = hukum(_doc(
        "kararın bozulmasını gerektirecek nitelikte görülmemiştir.\n\nKARAR SONUCU:\nAçıklanan nedenlerle;\n"
        "1. Davacının temyiz isteminin reddine,\n2. Davanın reddine ilişkin ... İdare Mahkemesinin ... sayılı kararının "
        "yukarıda belirtilen gerekçe ile ONANMASINA,\n3. Temyiz giderlerinin istemde bulunan üzerinde bırakılmasına,\n"
        "4. 2577 sayılı Kanun uyarınca 22/12/2021 tarihinde oybirliğiyle karar verildi."), court="5. Daire", source="danistay")
    assert out["sinif"] == "onama" and out["oy"] == "oybirligi"
    assert out["pasaj"].startswith("KARAR SONUCU") and "bozulmasını" not in out["pasaj"]
    s, e = out["konum"]
    assert s < e


def test_bozma_ve_karma_ve_turkce_katlama():
    bozma = hukum(_doc("V. KARAR\nAçıklanan sebeplerle; hükmün oy birliğiyle BOZULMASINA,\n27.05.2024 tarihinde karar verildi."), court="3. Ceza Dairesi")
    assert bozma["sinif"] == "bozma"
    duz = hukum(_doc("SONUÇ: Hükmün DÜZELTİLEREK ONANMASINA, 22/02/2021 tarihinde oy birliğiyle karar verildi."), court="2. Ceza Dairesi")
    assert duz["sinif"] == "duzelterek_onama"
    kismen = hukum(_doc("SONUÇ: Temyiz itirazlarının REDDİNE, hükmün ise BOZULMASINA, ayrıca kararın ONANMASINA, 23/05/2022 tarihinde oy birliği ile karar verildi."))
    assert kismen["sinif"] == "kismen_bozma"
    karma = hukum(_doc("SONUÇ: Temyiz isteminin REDDİNE, hükmün BOZULMASINA, 23/05/2022 tarihinde oy birliği ile karar verildi."))
    assert karma["sinif"] == "karma"  # hem ret hem bozma: tahmin yok


def test_karsi_oy_hukum_sayilmaz_ve_oycoklugu():
    out = hukum(_doc(
        "SONUÇ: Direnme kararının BOZULMASINA, 26/11/2020 tarihinde, kesin olarak, oyçokluğu ile karar verildi.\nKARŞI OY\n"
        "Temyiz isteminin reddi ile kararın onanması gerektiği oyuyla, karara katılmıyoruz."), court="Hukuk Genel Kurulu")
    assert out["sinif"] == "direnme_bozma" and out["oy"] == "oycoklugu" and out["karsi_oy_var"] is True
    assert "katılmıyoruz" not in out["pasaj"]


def test_aym_ve_gonderme():
    out = hukum(_doc("HÜKÜM\nAçıklanan gerekçelerle;\nA. Yaşam hakkının İHLAL EDİLMEDİĞİNE,\nB. Giderlerin BIRAKILMASINA 2/10/2024 tarihinde OYBİRLİĞİYLE karar verildi."), court="Birinci Bölüm")
    assert out["sinif"] == "ihlal_yok"
    g = hukum(_doc("KARAR Açıklanan sebeple; Dosyanın YARGITAY (9). HUKUK DAİRESİNE GÖNDERİLMESİNE, 21.03.2025 tarihinde oy birliğiyle karar verildi."))
    assert g["sinif"] == "gonderme"
    # küçük harfli "gönderilmesine" tek başına sınıf değildir
    assert hukum(_doc("SONUÇ: dosyanın gönderilmesine, 21.03.2025 tarihinde oy birliğiyle karar verildi.")) is None


def test_hukum_yoksa_alan_yok():
    assert hukum(None) is None and hukum("kısa") is None
    assert hukum(_doc("Gerekçe devam ediyor ve karar metni bitiyor, hüküm cümlesi yok.")) is None  # bitiş ifadesi yok
    assert hukum(_doc("SONUÇ: Giderlerin bırakılmasına, 21.03.2025 tarihinde oy birliğiyle karar verildi.")) is None  # açık fiil yok
