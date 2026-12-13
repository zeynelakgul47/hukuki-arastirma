import asyncio

import pytest
from fastmcp import Client, FastMCP
from test_tools import EmptyIndex, Live

from hukuki_mcp import mevzuat_degisiklik as md
from hukuki_mcp import tools_v2
from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.mevzuat_degisiklik import amendment_traces, decision_check
from hukuki_mcp.tools_v2 import register

# Gerçek madde metinlerinden (mevzuat.gov.tr, 04.11.2026) kısaltılmış alıntılar.
IS_K_18 = (
    "Madde 18 - Otuz veya daha fazla işçi çalıştıran işyerlerinde ... geçerli bir sebebe dayanmak zorundadır. "
    "(Ek cümle: 10/9/2014-6552/2 md.) Yer altı işlerinde çalışan işçilerde kıdem şartı aranmaz. ... "
    "[6] 18/2/2009 tarihli ve 5838 sayılı Kanunun 32 nci maddesiyle; bu bentte yer alan ibare eklenmiştir."
)
TCK_53 = (
    "Madde 53- (1) Kişi ... yoksun bırakılır.[15] ... [16](4) ... "
    "[15] Anayasa Mahkemesi’nin 8/10/2015 tarihli ve E.: 2014/140, K.: 2015/85 sayılı Kararı ile; ... iptal edilmiştir."
    "[16] 14/4/2020 tarihli ve 7242 sayılı Kanunun 10 uncu maddesiyle, bu fıkranın birinci cümlesine ... eklenmiştir."
)
TBK_344 = (
    "MADDE 344 - ... Sözleşmede kira bedeli yabancı para olarak kararlaştırılmışsa 20/2/1930 tarihli ve 1567 sayılı "
    "Türk Parasının Kıymetini Koruma Hakkında Kanun hükümleri saklı kalmak şartıyla ..."
)
DMK_125 = "l) (Ek: 3/10/2016 – KHK-676/75 md.; Aynen kabul: 1/2/2018-7070/61 md.) Terör örgütleriyle eylem birliği"


def test_traces_from_real_formats_and_body_references_are_ignored():
    assert [(t["tarih"], t["tur"]) for t in amendment_traces(IS_K_18)] == [("2009-02-18", "dipnot"), ("2014-09-10", "not")]
    assert [(t["tarih"], t["tur"]) for t in amendment_traces(TCK_53)] == [("2015-10-08", "aym"), ("2020-04-14", "dipnot")]
    assert amendment_traces(TBK_344) == []  # gövdedeki 1930 tarihli kanun atfı değişiklik değildir
    inline = amendment_traces("(Değişik birinci fıkra: 22/1/2004-5070/27 md.) ve (Mülga: 2/7/2018-KHK-703/57 md.)")
    assert [t["tarih"] for t in inline] == ["2004-01-22", "2018-07-02"]
    assert amendment_traces("(İptal: Anayasa Mahkemesinin 3/3/2017 tarihli ve E.: 2016/1 sayılı Kararı ile.)")[0]["tur"] == "aym"
    assert amendment_traces("(Değişik: 31/2/2020-1/1 md.)") == []  # geçersiz tarih
    assert [(t["tarih"], t["tur"]) for t in amendment_traces(DMK_125)] == [("2016-10-03", "not"), ("2018-02-01", "aynen_kabul")]
    assert amendment_traces("(Bakınız: 2/7/1941 tarihli ve 4081 sayılı Kanun)") == []  # anahtar kelimesiz parantez
    # Gövdede dipnot işaretinden hemen sonra gelen kanun atfı değişiklik kaydı değildir.
    assert amendment_traces("hükümleri[15] 5/12/1995 tarihli ve 4140 sayılı Kanun uyarınca uygulanır.") == []
    aym = amendment_traces("[9] Bu fıkra, Anayasa Mahkemesinin 2/2/2022 tarihli ve E.: 2021/1 sayılı Kararı ile iptal edilmiştir.")
    assert [(t["tarih"], t["tur"]) for t in aym] == [("2022-02-02", "aym")]


def law(no, name, tur="KANUN"):
    return {"mevzuat_id": f"{tur}-{no}-{name}", "mevzuat_no": int(no), "mevzuat_adi": name, "mevzuat_tur": {"name": tur}}


class FakeMevzuat:
    """Gerçek Bedesten yanıt biçimi: TCK/İİK gibi kanunlarda ek 'yürürlükten kaldırılmış hükümleri' MULGA kaydı da döner."""

    def __init__(self, texts, docs=None):
        self.texts, self.calls = texts, []
        self.docs = docs or {}

    async def __call__(self, name, args):
        self.calls.append(name)
        if name == "mevzuat_ara":
            no = args["mevzuat_no"]
            if no in self.docs:
                return {"documents": self.docs[no]}
            if no in self.texts:
                return {"documents": [law(no, "K" + no), law(no, "K" + no + " yürürlükten kaldırılmış hükümleri", "MULGA")]}
            return {"documents": []}
        if name == "mevzuat_outline":
            no = args["mevzuat_id"].split("-")[1]
            if args["madde_no"] not in self.texts.get(no, {}):
                return {"source_status": "available", "match_status": "not_found", "scan_complete": True, "candidates": []}
            return {"source_status": "available", "match_status": "incomplete_scan", "scan_complete": False, "candidates": [
                {"madde_id": f"{no}-{args['madde_no']}", "madde_type": "normal", "match_confidence": "exact_source_number"}]}
        no, article = args["madde_id"].split("-")
        return {"text": self.texts[no][article], "has_more": False}


@pytest.fixture(autouse=True)
def fresh_cache():
    md._cache.clear()
    md._laws.clear()


@pytest.mark.asyncio
async def test_decision_check_flags_only_changes_after_the_decision():
    fake = FakeMevzuat(
        {"4857": {"18": IS_K_18}, "5237": {"53": TCK_53}, "6098": {"344": TBK_344}},
        docs={"1086": [law("1086", "HUMK", "MULGA")],
              "657": [law("657", "Devlet Memurları Kanunu"), law("657", "Harita Genel Müdürlüğü Kanunu")]},
    )
    out = await decision_check(fake, ["4857/18", "5237/53", "6098/344", "1086/438", "657/125", "4857/18"], "2016-01-01")
    rows = {r["atif"]: r for r in out["maddeler"]}
    assert out["durum"] == "uyari" and len(out["maddeler"]) == 5  # tekrar eden atıf bir kez
    assert rows["4857/18"]["durum"] == "karar_sonrasi_iz_bulunamadi" and rows["4857/18"]["onceki_iz_sayisi"] == 2
    assert rows["5237/53"]["durum"] == "karar_sonrasi_degisiklik_izi"  # KANUN + MULGA kaydı: yürürlükteki seçilir
    assert [t["tarih"] for t in rows["5237/53"]["karar_sonrasi"]] == ["2020-04-14"]
    assert rows["6098/344"]["durum"] == "karar_sonrasi_iz_bulunamadi"
    assert rows["1086/438"]["durum"] == "kanun_mulga"
    assert rows["657/125"]["durum"] == "kanun_belirsiz" and len(rows["657/125"]["adaylar"]) == 2
    assert out["partial"] is True and out["okunamayan_atif"] == ["657/125"]
    # Karar metninde kanunun adı geçiyorsa aynı numaralı adaylardan o seçilir.
    fake.texts["657"] = {"125": DMK_125}
    fake.docs["657"] = [law("657", "DEVLET MEMURLARI KANUNU"), law("657", "HARİTA GENEL MÜDÜRLÜĞÜ KANUNU")]
    md._laws.pop("657")
    named = await decision_check(fake, ["657/125"], "2016-01-01", "657 sayılı Devlet Memurları Kanunu'nun 125. maddesi")
    assert named["maddeler"][0]["durum"] == "karar_sonrasi_degisiklik_izi"
    assert named["maddeler"][0]["kanun"] == "DEVLET MEMURLARI KANUNU"
    assert "kanıtlamaz" in out["not"]
    calls = len(fake.calls)
    await decision_check(fake, ["4857/18"], "2016-01-01")
    assert len(fake.calls) == calls  # aynı madde önbellekten


@pytest.mark.asyncio
async def test_citing_only_a_repealed_law_is_a_warning():
    fake = FakeMevzuat({}, docs={"1086": [law("1086", "HUMK", "MULGA")]})
    out = await decision_check(fake, ["1086/438"], "2010-01-01")
    assert out["durum"] == "uyari" and out["maddeler"][0]["durum"] == "kanun_mulga"
    assert "yürürlükten kalkmış" in out["maddeler"][0]["not"]


def test_footnote_with_kanunla_wording_is_a_trace():
    traces = amendment_traces("[3] 6/12/2006 tarihli ve 5560 sayılı Kanunla bu fıkra değiştirilmiştir.")
    assert [(t["tarih"], t["tur"]) for t in traces] == [("2006-12-06", "dipnot")]


@pytest.mark.asyncio
async def test_aynen_kabul_is_not_a_change_and_decision_day_counts():
    fake = FakeMevzuat({"657": {"125": DMK_125}})
    row = (await decision_check(fake, ["657/125"], "2017-01-01"))["maddeler"][0]
    assert row["durum"] == "karar_sonrasi_iz_bulunamadi"  # yalnız "Aynen kabul" tarihi sonra
    same_day = (await decision_check(fake, ["657/125"], "2016-10-03"))["maddeler"][0]
    assert same_day["durum"] == "karar_sonrasi_degisiklik_izi"


@pytest.mark.asyncio
async def test_transient_errors_and_incomplete_scans_are_not_cached_or_called_not_found():
    async def rate_limited(name, args):
        return {"documents": [], "error_message": "429 Too Many Requests"}

    out = await decision_check(rate_limited, ["2004/68"], "2020-01-01")
    assert out["durum"] == "kontrol_edilemedi" and out["partial"] and md._cache == {}

    class Incomplete(FakeMevzuat):
        async def __call__(self, name, args):
            if name == "mevzuat_outline":
                return {"source_status": "available", "match_status": "incomplete_scan", "scan_complete": False,
                        "candidates": []}
            return await super().__call__(name, args)

    out = await decision_check(Incomplete({"2004": {}}), ["2004/68"], "2020-01-01")
    assert out["maddeler"][0]["durum"] == "kontrol_edilemedi" and md._cache == {}
    found = await decision_check(FakeMevzuat({"2004": {}}), ["2004/999"], "2020-01-01")  # tam tarama, yok
    assert found["maddeler"][0]["durum"] == "madde_bulunamadi" and found["durum"] == "kontrol_edilemedi"


@pytest.mark.asyncio
async def test_decision_check_limits_requests_and_never_reports_clean_when_nothing_was_read():
    async def broken(name, args):
        raise RuntimeError("bedesten 429")

    out = await decision_check(broken, [f"4857/{n}" for n in range(1, 9)], "2020-01-01")
    assert len(out["maddeler"]) == md.MAX_ARTICLES and len(out["denetlenmeyen_atif"]) == 3
    assert {r["durum"] for r in out["maddeler"]} == {"kontrol_edilemedi"} and out["durum"] == "kontrol_edilemedi"
    assert md._cache == {}  # geçici hata önbelleğe yazılmaz
    assert (await decision_check(broken, [], "2020-01-01"))["neden"] == "atif_listesi_yok"
    assert (await decision_check(broken, ["4857/18"], ""))["neden"] == "karar_tarihi_yok"
    assert (await decision_check(broken, ["4857/18"], "02.01.2020"))["neden"] == "karar_tarihi_yok"


class ArchiveDoc(EmptyIndex):
    def get(self, identity):
        if identity != "yargitay:7":
            return None
        return {"id": identity, "source": "yargitay", "text": "Karar metni", "karar_tarihi": "2016-01-01",
                "mevzuat_atif": ["5237/53"], "origin": "yerel"}


def app_with(fake, tmp_path, delay=0.0):
    app = FastMCP("test")

    @app.tool(name="mevzuat_ara")
    async def mevzuat_ara(mevzuat_no: str = "", mevzuat_tur: str = "", page_size: int = 20) -> dict:
        await asyncio.sleep(delay)
        return await fake("mevzuat_ara", {"mevzuat_no": mevzuat_no})

    @app.tool(name="mevzuat_outline")
    async def mevzuat_outline(mevzuat_id: str, madde_no: str = "") -> dict:
        return await fake("mevzuat_outline", {"mevzuat_id": mevzuat_id, "madde_no": madde_no})

    @app.tool(name="mevzuat_madde_getir")
    async def mevzuat_madde_getir(madde_id: str, page_size: int = 12000) -> dict:
        return await fake("mevzuat_madde_getir", {"madde_id": madde_id})

    register(app, IctihatCache(tmp_path / "cache.sqlite"), ArchiveDoc(), Live())
    return app


@pytest.mark.asyncio
async def test_ictihat_getir_adds_the_check_only_when_asked(tmp_path):
    fake = FakeMevzuat({"5237": {"53": TCK_53}})
    async with Client(app_with(fake, tmp_path)) as client:
        plain = (await client.call_tool("ictihat_getir", {"documentId": "yargitay:7"})).structured_content
        assert "mevzuat_kontrolu" not in plain and plain["text"] == "Karar metni" and not fake.calls
        got = (await client.call_tool("ictihat_getir", {"documentId": "yargitay:7", "mevzuat_kontrolu": True})).structured_content
        assert got["text"] == "Karar metni" and got["mevzuat_kontrolu"]["durum"] == "uyari"
        assert got["mevzuat_kontrolu"]["maddeler"][0]["karar_sonrasi"][0]["tarih"] == "2020-04-14"
        local = (await client.call_tool("ictihat_getir", {"documentId": "yargitay:7", "kaynak": "yerel",
                                                         "mevzuat_kontrolu": True})).structured_content
        assert local["mevzuat_kontrolu"]["neden"] == "kaynak_yerel"


@pytest.mark.asyncio
async def test_slow_mevzuat_source_does_not_hold_the_decision_text(tmp_path, monkeypatch):
    monkeypatch.setattr(tools_v2, "MEVZUAT_CHECK_TIMEOUT_S", 0.05)
    async with Client(app_with(FakeMevzuat({"5237": {"53": TCK_53}}), tmp_path, delay=1.0)) as client:
        got = (await client.call_tool("ictihat_getir", {"documentId": "yargitay:7", "mevzuat_kontrolu": True})).structured_content
        assert got["text"] == "Karar metni" and got["mevzuat_kontrolu"]["neden"] == "zaman_asimi"
