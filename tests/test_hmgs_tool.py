"""hmgs_calis: HMGS çıkmış soru bankası aracı (sentetik, kısa uydurma sorularla; gerçek kitap metni yok)."""

import json
import sqlite3

import pytest
from fastmcp import Client, FastMCP

from hukuki_mcp import hmgs
from hukuki_mcp.compact import CompactResponses
from hukuki_mcp.usage import UsageLog

DDL = """
CREATE TABLE soru(
  id TEXT PRIMARY KEY, ders TEXT, konu TEXT, no INTEGER, kaynak TEXT, yil_min INTEGER, yil_max INTEGER,
  govde TEXT, sik_a TEXT, sik_b TEXT, sik_c TEXT, sik_d TEXT, sik_e TEXT, cevap TEXT, cozum TEXT,
  maddeler TEXT, guncellenmis INTEGER, kalite TEXT, ocr_notu TEXT, kitap TEXT, sayfa INTEGER, baski TEXT);
CREATE VIRTUAL TABLE soru_fts USING fts5(govde, siklar, cozum, konu, tokenize='unicode61 remove_diacritics 0');
CREATE TABLE meta(anahtar TEXT PRIMARY KEY, deger TEXT);
"""
ICRA = "İcra ve İflas Hukuku"
BORC = "Borçlar Hukuku (Genel Hükümler)"
CEZA = "Ceza Özel Hükümler ve Ceza Muhakemesi Hukuku"
IYUK = "İdari Yargılama Hukuku (İYUK)"
SECRET_COZUM = "GIZLI-COZUM-METNI"
SECRET_OCR = "GIZLI-OCR-NOTU"
SECRET_MADDE = "İİK m. 9999"


def kaynak(*pairs):
    return json.dumps([{"sinav": s, "yil": y} for s, y in pairs], ensure_ascii=False)


# (id, ders, konu, kaynak, yil_min, yil_max, govde, siklar(A-E), cevap, kalite, guncellenmis)
ROWS = [
    ("icr-01-001", ICRA, "ICRA TAKIBI", kaynak(("HMGS", 2025), ("Adli Hakimlik", 2018)), 2018, 2025,
     "Uydurma icra sorusu birinci: haciz hangi aşamada olur?", ["a1", "b1", "c1", "d1", "e1"], "C", "tam", 0),
    ("icr-01-002", ICRA, "ICRA TAKIBI", kaynak(("KPSS", 2012)), 2012, 2012,
     "Uydurma icra sorusu ikinci: itiraz süresi kaç gündür?", ["a2", "b2", "c2", "d2", "e2"], "B", "tam", 1),
    ("icr-02-003", ICRA, "KONKORDATO", kaynak(("HMGS", 2024)), 2024, 2024,
     "Uydurma icra sorusu üçüncü: konkordato komiseri kimdir?", ["a3", "b3", "c3", "d3", ""], "D", "tam", 0),
    ("icr-02-004", ICRA, "KONKORDATO", kaynak(("HMGS", 2023)), 2023, 2023,
     "Uydurma OCR bozuk konkordato sorusu", ["a4", "b4", "c4", "d4", "e4"], "A", "incele", 0),
    ("bor-01-001", BORC, "TEMERRUT", kaynak(("HMGS", 2022)), 2022, 2022,
     "Uydurma temerrüt sorusu: faiz oranı nedir?", ["a5", "b5", "c5", "d5", "e5"], "E", "tam", 0),
    ("cez-01-001", CEZA, "TUTUKLAMA", kaynak(("Adli Hakimlik", 2019)), 2019, 2019,
     "Uydurma tutuklama sorusu", ["a6", "b6", "c6", "d6", "e6"], "A", "tam", 0),
    ("iyu-01-001", IYUK, "DAVA SURESI", kaynak(("HMGS", 2021)), 2021, 2021,
     "Uydurma iyuk sorusu", ["a7", "b7", "c7", "d7", "e7"], "B", "tam", 0),
]


def build_db(path, rows=ROWS):
    con = sqlite3.connect(path)
    con.executescript(DDL)
    for i, (rid, ders, konu, kay, ymin, ymax, govde, siklar, cevap, kalite, guncel) in enumerate(rows, 1):
        madde = json.dumps([SECRET_MADDE] if kalite == "tam" else [], ensure_ascii=False)
        cozum = f"{SECRET_COZUM} {rid}. " + ("Uzun açıklama. " * 120 if rid == "icr-01-001" else "Kısa.")
        ocr = SECRET_OCR if rid in ("icr-01-001", "icr-02-004") else None
        con.execute(
            "INSERT INTO soru VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, ders, konu, i, kay, ymin, ymax, govde, *siklar, cevap, cozum, madde, guncel, kalite, ocr,
             "kitap-x", 10 + i, "2026-03"),
        )
        rowid = con.execute("SELECT rowid FROM soru WHERE id=?", (rid,)).fetchone()[0]
        con.execute(
            "INSERT INTO soru_fts(rowid,govde,siklar,cozum,konu) VALUES(?,?,?,?,?)",
            (rowid, hmgs.tr_fold(govde), hmgs.tr_fold(" ".join(f"{k}) {v}" for k, v in zip("ABCDE", siklar) if v)),
             hmgs.tr_fold(cozum), hmgs.tr_fold(konu)),
        )
    kitaplar = {"icra": {"tam": 3, "incele": 1}, "borc": {"tam": 3, "incele": 0}}
    con.executemany("INSERT INTO meta VALUES(?,?)", [
        ("baski", "2026-03"), ("toplam_soru", str(len(rows))), ("kitaplar", json.dumps(kitaplar)),
    ])
    con.commit()
    con.close()


@pytest.fixture
def banka(tmp_path, monkeypatch):
    db = tmp_path / "hmgs-sorular.sqlite"
    build_db(db)
    monkeypatch.setenv("MVE_HMGS_DB", str(db))
    monkeypatch.setenv("HUKUKI_DATA_DIR", str(tmp_path))
    return tmp_path


def make_app(usage_path=None):
    app = FastMCP("t")
    hmgs.register_hmgs(app)
    middleware = None
    if usage_path is not None:
        middleware = UsageLog(usage_path)
        app.add_middleware(middleware)
    app.add_middleware(CompactResponses())
    return app, middleware


async def cagir(app, **args):
    async with Client(app) as client:
        return json.loads((await client.call_tool("hmgs_calis", args)).content[0].text)


def tum_metin(payload):
    return json.dumps(payload, ensure_ascii=False)


# ------------------------------------------------------------------------------------------------ yardımcılar
def test_tr_fold_matches_build_script_rule():
    assert hmgs.tr_fold("İCRA IŞIK Iİ") == "icra ışık ıi"
    assert hmgs.tr_fold("") == "" and hmgs.tr_fold(None) == ""


@pytest.mark.parametrize("metin", [
    'a" OR "b', "temerrüt AND NEAR(x y)", "kira*", "col:val", "(kira)", '"', "-kira +faiz ^x", "AND OR NOT", "a'b;--",
])
def test_fts_injection_attempts_do_not_error(banka, metin):
    out = hmgs.calis("konu", arama=metin)
    assert "error" not in out and ("uyari" in out or out.get("note"))
    assert hmgs.fts_sorgusu(metin).count('"') % 2 == 0  # her sözcük tırnaklı
    out = hmgs.calis("soru", arama=metin)
    assert "error" not in out


def test_fts_query_is_folded_prefixed_and_anded():
    assert hmgs.fts_sorgusu("İCRA Haciz!") == '"icra"* AND "haciz"*'
    assert hmgs.fts_sorgusu("  ...  ") == "" and hmgs.fts_sorgusu("") == ""


# ------------------------------------------------------------------------------------------------ konu
@pytest.mark.asyncio
async def test_konu_structure_and_abbreviation(banka):
    app, _ = make_app()
    out = await cagir(app, islem="konu", ders="icra")
    assert out["eslesen"] == 4 and out["tam"] == 3 and out["incele"] == 1
    assert out["konular"] == {"ICRA TAKIBI": 2, "KONKORDATO": 2}
    assert out["yillar"]["2018"] == 1 and out["yillar"]["2012"] == 1 and out["son_cikis_yili"] == 2025
    assert out["sik_atiflar"] == {SECRET_MADDE: 3}
    assert "mevzuat_madde_getir" in out["uyari"]
    ornekler = out["ornekler"]
    assert len(ornekler) == 4 and ornekler[0]["id"] == "icr-01-001"  # yeni yıldan eskiye
    ilk = ornekler[0]
    assert ilk["kaynak"] == ["HMGS 2025", "Adli Hakimlik 2018"] and ilk["cevap"] == "C"
    assert ilk["cozum_kisaltildi"] is True and ilk["cozum"].endswith("…") and len(ilk["cozum"]) <= 1201
    assert "ocr_notu" not in ilk and "kalite" not in ilk  # tam kayıtta ek alan yok
    bozuk = [o for o in ornekler if o["id"] == "icr-02-004"][0]
    assert bozuk["kalite"] == "incele" and bozuk["guvenilir"] is False and "OCR" in bozuk["uyari"]
    adet = await cagir(app, islem="konu", ders="icra", adet=2)
    assert len(adet["ornekler"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ders,onek", [
    ("İCRA", "icr"), ("icra", "icr"), ("ICRA ve iflas", "icr"), ("borçlar", "bor"), ("BORCLAR", "bor"),
    ("cmk", "cez"), ("ceza özel/cmk", "cez"), ("ceza", "cez"), ("iyuk", "iyu"), ("İYUK", "iyu"),
    ("idari yargılama", "iyu"),
])
async def test_ders_matching_folds_turkish_case_and_abbreviations(banka, ders, onek):
    app, _ = make_app()
    out = await cagir(app, islem="konu", ders=ders)
    assert out["eslesen"] >= 1 and {o["id"][:3] for o in out["ornekler"]} == {onek}


@pytest.mark.asyncio
async def test_konu_arama_filters_and_empty_result_notes(banka):
    app, _ = make_app()
    out = await cagir(app, islem="konu", arama="temerrüt")
    assert out["eslesen"] == 1 and out["ornekler"][0]["id"] == "bor-01-001"
    assert (await cagir(app, islem="konu", arama="TEMERRÜT faiz"))["eslesen"] == 1
    assert (await cagir(app, islem="konu", ders="icra", yil=2024))["eslesen"] == 2
    assert (await cagir(app, islem="konu", ders="icra", kaynak_sinav="kpss"))["eslesen"] == 1
    assert (await cagir(app, islem="konu", kaynak_sinav="Adli Hakimlik", ders="icra"))["eslesen"] == 1
    assert (await cagir(app, islem="konu", ders="icra", konu="konkordato"))["eslesen"] == 2
    bos = await cagir(app, islem="konu", arama="olmayankelimexyz")
    assert bos["eslesen"] == 0 and "kanıtlamaz" in bos["note"] and "ornekler" not in bos
    yok = await cagir(app, islem="konu", ders="uzay hukuku")
    assert yok["eslesen"] == 0 and "Mevcut dersler" in yok["note"]
    assert "note" not in await cagir(app, islem="konu", ders="icra")
    eksik = await cagir(app, islem="konu")
    assert eksik["error"] == "eksik_parametre" and "ders" in eksik["error_message"]
    bos_arama = await cagir(app, islem="konu", arama="!!! ???")
    assert bos_arama["eslesen"] == 0 and "sözcük" in bos_arama["note"]


# ------------------------------------------------------------------------------------------------ soru
@pytest.mark.asyncio
async def test_soru_never_leaks_answer_solution_or_notes(banka):
    app, _ = make_app()
    for _ in range(5):
        out = await cagir(app, islem="soru", ders="icra", adet=10)
        assert out["eslesen"] == 3  # incele kayıt sayılmaz
        ids = {s["id"] for s in out["sorular"]}
        assert ids == {"icr-01-001", "icr-01-002", "icr-02-003"}
        for s in out["sorular"]:
            assert set(s) <= {"id", "ders", "konu", "kaynak", "govde", "siklar"}
        metin = tum_metin(out)
        for yasak in (SECRET_COZUM, SECRET_OCR, SECRET_MADDE, "cevap\":", "cozum", "maddeler", "ocr_notu", "dogru_cevap",
                      "guncellenmis", "kalite"):
            assert yasak not in metin, yasak
    dort = [s for s in out["sorular"] if s["id"] == "icr-02-003"][0]
    assert set(dort["siklar"]) == {"A", "B", "C", "D"}  # boş E şıkkı yok
    assert (await cagir(app, islem="soru", ders="icra", adet=2))["sorular"].__len__() == 2


@pytest.mark.asyncio
async def test_incele_records_never_appear_in_soru(banka):
    app, _ = make_app()
    for _ in range(10):
        out = await cagir(app, islem="soru", konu="konkordato", adet=10)
        assert "icr-02-004" not in {s["id"] for s in out.get("sorular", [])}
    assert (await cagir(app, islem="soru", arama="OCR bozuk"))["eslesen"] == 0
    yok = await cagir(app, islem="soru", ders="medeni")
    assert yok["eslesen"] == 0 and "Ders bulunamadı" in yok["note"] and "sorular" not in yok


@pytest.mark.asyncio
async def test_soru_skips_correctly_answered_and_repeats_with_note(banka):
    app, _ = make_app()
    cevap = await cagir(app, islem="cevap", soru_id="icr-01-001", secilen="C")
    assert cevap["dogru"] is True and cevap["ilerleme_kaydedildi"] is True
    await cagir(app, islem="cevap", soru_id="icr-01-002", secilen="A")  # yanlış: yine sorulabilir
    for _ in range(8):
        ids = {s["id"] for s in (await cagir(app, islem="soru", ders="icra", adet=10))["sorular"]}
        assert "icr-01-001" not in ids and {"icr-01-002", "icr-02-003"} <= ids
    await cagir(app, islem="cevap", soru_id="icr-01-002", secilen="B")
    await cagir(app, islem="cevap", soru_id="icr-02-003", secilen="D")
    out = await cagir(app, islem="soru", ders="icra", adet=3)
    assert len(out["sorular"]) == 3 and "tekrar sunuluyor" in out["note"]


# ------------------------------------------------------------------------------------------------ cevap
@pytest.mark.asyncio
async def test_cevap_scores_records_progress_and_unscored_mode(banka):
    app, _ = make_app()
    dogru = await cagir(app, islem="cevap", soru_id="icr-01-001", secilen="c")
    assert dogru["dogru"] is True and dogru["dogru_cevap"] == "C" and dogru["secilen"] == "C"
    assert dogru["kaynak"][0] == {"sinav": "HMGS", "yil": 2025} and dogru["maddeler"] == [SECRET_MADDE]
    assert dogru["kitap"] == "kitap-x" and dogru["sayfa"] == 11 and dogru["baski"] == "2026-03"
    assert SECRET_COZUM in dogru["cozum"] and len(dogru["cozum"]) > 1200  # çözüm tam metin
    assert "mevzuat_madde_getir" in dogru["guncellik"] and "guncellenmis" not in dogru
    yanlis = await cagir(app, islem="cevap", soru_id="icr-01-002", secilen="A")
    assert yanlis["dogru"] is False and yanlis["dogru_cevap"] == "B"
    assert yanlis["guncellenmis"] is True and "güncellenmiştir" in yanlis["guncellik"]
    puansiz = await cagir(app, islem="cevap", soru_id="icr-02-003")
    assert puansiz["puanlanmadi"] is True and puansiz["dogru_cevap"] == "D" and "dogru" not in puansiz
    assert "ilerleme_kaydedildi" not in puansiz
    con = sqlite3.connect(banka / "hmgs-ilerleme.sqlite")
    satirlar = con.execute("SELECT soru_id, secilen, dogru FROM cevap_kaydi ORDER BY rowid").fetchall()
    assert satirlar == [("icr-01-001", "C", 1), ("icr-01-002", "A", 0)]  # puansız çağrı kayıt bırakmadı
    # 4 şıklı soruda E yok: puanlanmaz, kaydedilmez
    assert con.execute("SELECT count(*) FROM cevap_kaydi").fetchone()[0] == 2
    con.close()


@pytest.mark.asyncio
async def test_cevap_errors_and_incele_record_marked_unreliable(banka):
    app, _ = make_app()
    assert (await cagir(app, islem="cevap"))["error"] == "eksik_parametre"
    nf = await cagir(app, islem="cevap", soru_id="yok-99")
    assert nf["error"] == "not_found" and "soru_id" in nf["error_message"]
    inc = await cagir(app, islem="cevap", soru_id="icr-02-004", secilen="A")
    assert inc["guvenilir"] is False and inc["kalite"] == "incele" and "OCR" in inc["note"]
    assert inc["dogru_cevap"] == "A" and inc["puanlanmadi"] is True and "dogru" not in inc
    assert not (banka / "hmgs-ilerleme.sqlite").exists()  # kayıt yazılmadı


@pytest.mark.asyncio
async def test_progress_write_failure_does_not_break_tool(banka, monkeypatch):
    dosya = banka / "dosya"
    dosya.write_text("klasor degil")
    monkeypatch.setenv("HUKUKI_DATA_DIR", str(dosya / "alt"))  # ilerleme dosyası oluşturulamaz
    app, _ = make_app()
    out = await cagir(app, islem="cevap", soru_id="icr-01-001", secilen="C")
    assert out["dogru"] is True and out["ilerleme_kaydedildi"] is False and "yazılamadı" in out["note"]
    assert (await cagir(app, islem="zayif"))["toplam"] == 0
    assert len((await cagir(app, islem="soru", ders="icra"))["sorular"]) == 3


# ------------------------------------------------------------------------------------------------ zayif
@pytest.mark.asyncio
async def test_zayif_summary(banka):
    app, _ = make_app()
    bos = await cagir(app, islem="zayif")
    assert bos["toplam"] == 0 and "Henüz" in bos["note"]
    for sid, sec in [("icr-01-001", "A"), ("icr-01-002", "A"), ("icr-02-003", "D"), ("bor-01-001", "A"),
                     ("icr-01-001", "C"), ("icr-01-002", "B")]:
        await cagir(app, islem="cevap", soru_id=sid, secilen=sec)
    out = await cagir(app, islem="zayif")
    assert out["toplam"] == 6 and out["dogru"] == 3 and out["dogru_orani"] == 0.5
    assert out["dersler"][ICRA] == {"dogru": 3, "yanlis": 2} and out["dersler"][BORC] == {"dogru": 0, "yanlis": 1}
    assert out["en_cok_yanlis_konular"][0] == {"ders": ICRA, "konu": "ICRA TAKIBI", "yanlis": 2}
    assert out["son_yanlislar"] == ["bor-01-001", "icr-01-002", "icr-01-001"]  # en yeni yanlış önce, tekrarsız


# ------------------------------------------------------------------------------------------------ veri yok / null
@pytest.mark.asyncio
async def test_missing_database_returns_hmgs_veri_yok_for_every_operation(tmp_path, monkeypatch):
    monkeypatch.setenv("MVE_HMGS_DB", str(tmp_path / "yok.sqlite"))
    monkeypatch.setenv("HUKUKI_DATA_DIR", str(tmp_path))
    app, _ = make_app()
    for islem in ("konu", "soru", "cevap", "zayif"):
        out = await cagir(app, islem=islem, ders="icra", soru_id="x")
        assert out == {"error": "hmgs_veri_yok", "error_message": "HMGS soru bankası bu sunucuda yüklü değil."}
    assert hmgs.durum() == "yuklu degil"
    bozuk = tmp_path / "bozuk.sqlite"
    bozuk.write_bytes(b"bu bir sqlite dosyasi degil" * 10)
    monkeypatch.setenv("MVE_HMGS_DB", str(bozuk))
    assert (await cagir(app, islem="soru"))["error"] == "hmgs_veri_yok"


@pytest.mark.asyncio
async def test_null_and_empty_parameters_behave_like_defaults(banka):
    app, _ = make_app()
    async with Client(app) as client:
        r = await client.call_tool("hmgs_calis", {
            "islem": None, "ders": "icra", "konu": None, "arama": None, "soru_id": None, "secilen": None,
            "adet": None, "yil": None, "kaynak_sinav": None})
    out = json.loads(r.content[0].text)
    assert out["eslesen"] == 4 and len(out["ornekler"]) == 4  # islem null = konu; adet null = 5
    assert (await cagir(app, ders="icra"))["eslesen"] == 4  # islem verilmedi
    assert (await cagir(app, islem="soru", ders="icra", konu="", arama="", yil=0, kaynak_sinav="", adet=0))["eslesen"] == 3
    async with Client(app) as client:
        with pytest.raises(Exception):
            await client.call_tool("hmgs_calis", {"islem": "sil"})


# ------------------------------------------------------------------------------------------------ liste / şema / kullanım
@pytest.mark.asyncio
async def test_tool_list_has_19_tools_with_lean_readonly_hmgs_schema():
    from hukuki_mcp.server import app

    async with Client(app) as client:
        tools = {t.name: t for t in await client.list_tools()}
    assert len(tools) == 19 and "hmgs_calis" in tools
    t = tools["hmgs_calis"]
    assert t.annotations.readOnlyHint is True and t.annotations.openWorldHint is False
    assert '"null"' not in json.dumps(t.inputSchema) and "anyOf" not in json.dumps(t.inputSchema)
    assert set(t.inputSchema["properties"]) == {
        "islem", "ders", "konu", "arama", "soru_id", "secilen", "adet", "yil", "kaynak_sinav"}
    assert not t.inputSchema.get("required")
    assert len(t.description) <= 400
    boyut = len(t.description) + len(json.dumps(t.inputSchema, ensure_ascii=False, separators=(",", ":")))
    assert boyut <= 820, boyut
    assert "HMGS" in t.description and "%5" in t.description and "puanlamadan" in t.description
    assert "mevzuat_madde_getir" in t.description


@pytest.mark.asyncio
async def test_kaynak_durumu_reports_hmgs_row(banka, monkeypatch):
    assert hmgs.durum() == {"soru": 7, "tam": 6, "incele": 1, "baski": "2026-03"}
    monkeypatch.setenv("MVE_HMGS_DB", str(banka / "yok.sqlite"))
    assert hmgs.durum() == "yuklu degil"


@pytest.mark.asyncio
async def test_usage_log_records_tool_but_never_query_or_ids(banka, tmp_path):
    usage_db = tmp_path / "usage.sqlite"
    app, usage = make_app(usage_db)
    await cagir(app, islem="konu", ders="icra", arama="haciz aşamada")
    await cagir(app, islem="soru", ders="icra", adet=2)
    await cagir(app, islem="cevap", soru_id="icr-01-001", secilen="C")
    await cagir(app, islem="zayif")
    usage.store.flush()
    con = sqlite3.connect(usage_db)
    rows = con.execute("SELECT tool, kurum, kaynak, court, client, outcome, results, query_len FROM calls ORDER BY rowid").fetchall()
    assert [r[0] for r in rows] == ["hmgs_calis"] * 4 and {r[1] for r in rows} == {"hmgs"}
    assert rows[0][6] == 1 and rows[1][6] == 2 and rows[2][6] is None
    assert all(r[2] == "" and r[3] == "" and r[7] == 0 and r[5] == "ok" for r in rows)
    dump = " ".join(str(c) for r in con.execute("SELECT * FROM calls") for c in r)
    for yasak in ("haciz", "aşamada", "icr-01-001", "icra", "kpss"):
        assert yasak not in dump
    con.close()


@pytest.mark.asyncio
async def test_usage_log_records_missing_database_as_error_code(tmp_path, monkeypatch):
    monkeypatch.setenv("MVE_HMGS_DB", str(tmp_path / "yok.sqlite"))
    monkeypatch.setenv("HUKUKI_DATA_DIR", str(tmp_path))
    app, usage = make_app(tmp_path / "usage.sqlite")
    await cagir(app, islem="konu", ders="icra")
    usage.store.flush()
    con = sqlite3.connect(tmp_path / "usage.sqlite")
    assert con.execute("SELECT outcome FROM calls").fetchone()[0] == "error:hmgs_veri_yok"
    con.close()


# ------------------------------------------------------------------------------------------------ kontrolcü düzeltmeleri
@pytest.mark.asyncio
@pytest.mark.parametrize("giris,beklenen", [("A)", "A"), ("(b)", "B"), ("c.", "C"), (" d ", "D"), ("b", "B"), (" [A] ", "A")])
async def test_secilen_punctuation_case_and_spaces_are_normalised(banka, giris, beklenen):
    app, _ = make_app()
    out = await cagir(app, islem="cevap", soru_id="icr-01-002", secilen=giris)  # doğru cevap B
    assert out["secilen"] == beklenen and out["dogru"] is (beklenen == "B")


@pytest.mark.asyncio
@pytest.mark.parametrize("giris", ["E", "e", "(E)", "Z", "ç", "AB", "1", "A B", "?"])
async def test_invalid_choice_reveals_neither_answer_nor_solution_and_is_not_recorded(banka, giris):
    app, _ = make_app()
    out = await cagir(app, islem="cevap", soru_id="icr-02-003", secilen=giris)  # 4 şıklı soru (A-D)
    assert out["error"] == "gecersiz_secim" and "A–D" in out["error_message"]
    metin = tum_metin(out)
    assert SECRET_COZUM not in metin and "dogru_cevap" not in metin and "cozum" not in metin
    assert not (banka / "hmgs-ilerleme.sqlite").exists()
    bes = await cagir(app, islem="cevap", soru_id="icr-01-001", secilen=giris if giris != "E" and giris.lower() != "e" and giris != "(E)" else "F")
    assert bes["error"] == "gecersiz_secim" and "dogru_cevap" not in bes


@pytest.mark.asyncio
async def test_four_option_question_accepts_valid_letters_and_rejects_e(banka):
    app, _ = make_app()
    ok = await cagir(app, islem="cevap", soru_id="icr-02-003", secilen="d")
    assert ok["dogru"] is True
    assert (await cagir(app, islem="cevap", soru_id="icr-02-003", secilen=" e "))["error"] == "gecersiz_secim"
    incele = await cagir(app, islem="cevap", soru_id="icr-02-004", secilen="Z")
    assert incele["error"] == "gecersiz_secim" and "dogru_cevap" not in incele


@pytest.mark.asyncio
async def test_soru_search_does_not_match_solution_text(banka):
    app, _ = make_app()
    # "GIZLI-COZUM-METNI" yalnız çözümde geçer; soru yolunda eşleşme olmamalı, konu yolunda olabilir
    out = await cagir(app, islem="soru", arama="GIZLI COZUM METNI")
    assert out["eslesen"] == 0 and "sorular" not in out
    assert (await cagir(app, islem="soru", arama="Uydurma haciz"))["eslesen"] == 1  # gövdede geçer
    assert (await cagir(app, islem="soru", arama="konkordato"))["eslesen"] >= 1  # konu sütunu
    assert (await cagir(app, islem="konu", arama="GIZLI COZUM METNI"))["eslesen"] >= 1


@pytest.mark.asyncio
async def test_konu_examples_move_quality_and_topic_to_top_level(banka):
    app, _ = make_app()
    out = await cagir(app, islem="konu", ders="icra")
    tamlar = [o for o in out["ornekler"] if o["id"] != "icr-02-004"]
    assert all("kalite" not in o and "ocr_notu" not in o and "konu" not in o for o in tamlar)  # konu üst düzeyde var
    assert "kalite alanı yoksa" in out["uyari"]
    inc = [o for o in out["ornekler"] if o["id"] == "icr-02-004"][0]
    assert inc["kalite"] == "incele" and inc["ocr_notu"] == SECRET_OCR


@pytest.mark.asyncio
async def test_hmk_alias_finds_medeni_usul(tmp_path, monkeypatch):
    usul = ("mus-01-001", "Medeni Usul Hukuku", "DAVA", kaynak(("HMGS", 2025)), 2025, 2025,
            "Uydurma usul sorusu", ["a", "b", "c", "d", "e"], "A", "tam", 0)
    db = tmp_path / "hmgs-sorular.sqlite"
    build_db(db, ROWS + [usul])
    monkeypatch.setenv("MVE_HMGS_DB", str(db))
    monkeypatch.setenv("HUKUKI_DATA_DIR", str(tmp_path))
    out = await cagir(make_app()[0], islem="konu", ders="hmk")
    assert out["eslesen"] == 1 and out["ornekler"][0]["id"] == "mus-01-001"


@pytest.mark.asyncio
async def test_query_error_is_distinct_from_missing_data(tmp_path, monkeypatch):
    monkeypatch.setenv("HUKUKI_DATA_DIR", str(tmp_path))
    app, _ = make_app()
    bos = tmp_path / "bos.sqlite"
    con = sqlite3.connect(bos)
    con.execute("CREATE TABLE baska(x)")
    con.commit()
    con.close()
    monkeypatch.setenv("MVE_HMGS_DB", str(bos))  # geçerli SQLite ama soru tablosu yok
    out = await cagir(app, islem="soru")
    assert out["error"] == "hmgs_sorgu_hatasi" and "veri" in out["error_message"]
    assert out["error"] != "hmgs_veri_yok"
    monkeypatch.setenv("MVE_HMGS_DB", str(tmp_path / "yok.sqlite"))
    assert (await cagir(app, islem="soru"))["error"] == "hmgs_veri_yok"


def test_release_package_excludes_local_hmgs_files_but_keeps_server_code():
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root / "scripts"))
    try:
        import package_release as pr
        yollar = {p.relative_to(root).as_posix() for p in pr.release_files(root)}
    finally:
        sys.path.remove(str(root / "scripts"))
    for yerel in ("scripts/build_hmgs_bank.py", "scripts/hmgs_ocr.py", "scripts/hmgs_ocr.ps1", "tests/test_hmgs_parser.py"):
        assert yerel not in yollar, yerel
    assert not any(y.startswith("tests/fixtures/hmgs") for y in yollar)
    assert "hukuki_mcp/hmgs.py" in yollar and "tests/test_hmgs_tool.py" in yollar


def test_hmgs_source_filter_matches_real_book_wording_and_konu_works_with_it_alone(tmp_path, monkeypatch):
    # Kitapta "HMGS" yazmaz: "... Hukuk Mesleklerine Giriş Sınavı (Orijinal Soru)" (OCR çeşitlemeleriyle).
    rows = [
        ("icr-09-001", ICRA, "ICRA TAKIBI",
         kaynak(("2025 Eylül Hukuk Mesleklerine Giriş Sınavı (Orijinal Soru)", 2025)), 2025, 2025,
         "gerçek biçimli kaynak soru gövdesi", ["a1", "b1", "c1", "d1", "e1"], "A", "tam", 0),
        ("icr-09-002", ICRA, "ICRA TAKIBI", kaynak(("2010 Adli Hakimlik", 2010)), 2010, 2010,
         "başka sınav soru gövdesi", ["a2", "b2", "c2", "d2", "e2"], "B", "tam", 0),
    ]
    db = tmp_path / "hmgs.sqlite"
    build_db(db, rows)
    monkeypatch.setenv("MVE_HMGS_DB", str(db))
    monkeypatch.setenv("HUKUKI_DATA_DIR", str(tmp_path))
    r = hmgs.calis(islem="konu", kaynak_sinav="HMGS")
    assert r.get("error") is None and r["eslesen"] == 1
    r = hmgs.calis(islem="soru", kaynak_sinav="hmgs", adet=5)
    assert [x["id"] for x in r["sorular"]] == ["icr-09-001"]


def test_overlong_secilen_is_rejected_without_regex_or_leak(banka):
    sonuc = hmgs.calis(islem="cevap", soru_id="icr-01-001", secilen="a" + "!" * 50000 + "b")
    assert sonuc["error"] == "gecersiz_secim" and "cozum" not in sonuc and "dogru_cevap" not in sonuc
