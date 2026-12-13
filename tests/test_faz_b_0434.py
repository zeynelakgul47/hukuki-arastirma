"""0.4.34 Faz B: emsal_niteligi, metni alınamayan kararlar (kaynakta_var_metin_yok), mevzuat_icinde_ara ek toleransı."""

import sqlite3

import pytest
from test_dogrulama_0428 import FakeArchive

from hukuki_mcp.archive_sync import failed_documents, read_sync_status
from hukuki_mcp.emsal import NOTLAR, annotate, label
from hukuki_mcp.query import tolerant_phrase_pattern
from hukuki_mcp.research import Research


def test_emsal_labels():
    assert label("Hukuk Genel Kurulu") == "genel_kurul"
    assert label("Yargıtay Ceza Genel Kurulu") == "genel_kurul"
    assert label("Büyük Genel Kurulu") == "buyuk_genel_kurul"
    assert label("Büyük Gen.Kur.") == "buyuk_genel_kurul"
    assert label("İçtihatları Birleştirme Kurulu") == "ictihat_birlestirme"
    assert label("Yargıtay İçtihadı Birleştirme Büyük Genel Kurulu") == "ictihat_birlestirme"
    assert label("İdare Dava Daireleri Kurulu") == "danistay_ust_kurul"
    assert label("Vergi Dava Daireleri Kurulu") == "danistay_ust_kurul"
    assert label("Hukuk Daireleri Başkanlar Kurulu") == "baskanlar_kurulu"
    assert label("12. Hukuk Dairesi") == "daire"
    assert label("19. Ceza Dairesi") == "daire"
    assert label("6. Daire") == "daire"
    assert label("İstanbul Bölge Adliye Mahkemesi 14. Hukuk Dairesi") == "bam"  # numaralı daire ama istinaf
    assert label("İstanbul 7. Asliye Ticaret Mahkemesi") == "ilk_derece"
    assert label("Tanınmayan Kurum") is None and label("") is None and label(None) is None
    assert label("", "aym_bb:abc") == "aym"
    assert set(NOTLAR) >= {label(c) for c in ("Hukuk Genel Kurulu", "6. Daire")}


def test_annotate_rows_and_getir_and_note_once():
    out = annotate({"results": [{"id": "yargitay:1", "court": "Hukuk Genel Kurulu"},
                                {"id": "yargitay:2", "court": "Hukuk Genel Kurulu"},
                                {"id": "x:3", "court": "Bilinmeyen"}]})
    assert [r.get("emsal_niteligi") for r in out["results"]] == ["genel_kurul", "genel_kurul", None]
    assert list(out["emsal_niteligi_notu"]) == ["genel_kurul"]
    got = annotate({"id": "yargitay:9", "court": "9. Hukuk Dairesi", "text": "…"})
    assert got["emsal_niteligi"] == "daire" and "daire" in got["emsal_niteligi_notu"]
    assert "emsal_niteligi_notu" not in annotate({"results": [{"court": "?"}]})
    assert annotate([1]) == [1]


def _state(tmp_path):
    path = tmp_path / "archive-sync.sqlite"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE candidates(run_id,id,source,document_id,court,esas_no,karar_no,karar_tarihi,text,"
        "mevzuat_atif,content_sha256,status,reason,existing_id,staged_at,retry_rounds)"
    )
    for i, (status, esas, karar) in enumerate([("failed", "2025/9476", "2026/4333"), ("applied", "2025/1", "2026/1")]):
        con.execute("INSERT INTO candidates VALUES('r',?,?,?,?,?,?,?,?,?,?,?,?,NULL,'t',0)",
                    (f"yargitay:{i}", "yargitay", str(i), "10. Ceza Dairesi", esas, karar, "2026-04-07", "", "", "",
                     status, "fetch_error:3:HTTPStatusError"))
    con.commit()
    con.close()
    return path


def test_failed_documents_lookup(tmp_path):
    path = _state(tmp_path)
    got = failed_documents(path, "2025/ 9476", "2026/4333")
    assert got == [{"source": "yargitay", "court": "10. Ceza Dairesi", "esas_no": "2025/9476",
                    "karar_no": "2026/4333", "karar_tarihi": "2026-04-07"}]
    assert failed_documents(path, "2025/1", "2026/1") == []  # applied: metni var
    assert failed_documents(tmp_path / "yok.sqlite", "2025/1", "2026/1") == []


@pytest.mark.asyncio
async def test_kunye_durumu_kaynakta_var_metin_yok(tmp_path):
    path = _state(tmp_path)

    async def live(query, **kw):
        return {"results": []}

    lookup = lambda e, k: failed_documents(path, e, k)  # noqa: E731
    research = Research(FakeArchive(), live, failed_lookup=lookup)
    out = await research.search("", kaynak="yerel", esas_no="2025/9476", karar_no="2026/4333")
    status = out["kunye_durumu"]
    assert status["durum"] == "kaynakta_var_metin_yok" and status["metni_alinamayan"][0]["court"] == "10. Ceza Dairesi"
    assert "uydurma sayılmaz" in status["not"]
    none = await research.search("", kaynak="yerel", esas_no="2000/1", karar_no="2000/2")
    assert none["kunye_durumu"]["durum"] == "bulunamadi"

    def boom(e, k):
        raise RuntimeError("db")

    safe = await Research(FakeArchive(), live, failed_lookup=boom).search("", kaynak="yerel", esas_no="2025/9476", karar_no="2026/4333")
    assert safe["kunye_durumu"]["durum"] == "bulunamadi"


def test_sync_status_reports_failed_counts(tmp_path):
    path = _state(tmp_path)
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE runs(run_id,started_at,status,note);"
        "CREATE TABLE source_sync(source,completed_through,active_run_id,active_day,updated_at);"
    )
    con.commit()
    con.close()
    got = read_sync_status(path)
    assert got["metni_alinamayan_karar"]["toplam"] == 1 and got["metni_alinamayan_karar"]["kaynaga_gore"] == {"yargitay": 1}


def test_tolerant_phrase_pattern():
    pat = tolerant_phrase_pattern("izninin iptali")
    assert pat.search("ruhsat izninin iptaline karar verilir") is not None
    assert pat.search("iznin iptal edilmesi") is not None
    assert pat.search("iptali izninin") is None  # sıra korunur
    assert tolerant_phrase_pattern("kira") is None  # kısalan sözcük yok: tolerans anlamsız
    assert tolerant_phrase_pattern("madde 4)") is None  # harf dışı: tahmin edilmez


def test_failed_documents_ignores_later_success(tmp_path):
    path = _state(tmp_path)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO candidates VALUES('r2','yargitay:0','yargitay','0','10. Ceza Dairesi','2025/9476','2026/4333',"
                "'2026-04-07','','','','applied','',NULL,'t',0)")
    con.commit()
    con.close()
    assert failed_documents(path, "2025/9476", "2026/4333") == []


@pytest.mark.asyncio
async def test_kunye_failed_respects_filters(tmp_path):
    path = _state(tmp_path)

    async def live(query, **kw):
        return {"results": []}

    research = Research(FakeArchive(), live, failed_lookup=lambda e, k: failed_documents(path, e, k))
    base = {"kaynak": "yerel", "esas_no": "2025/9476", "karar_no": "2026/4333"}
    ok = await research.search("", court="10. Ceza Dairesi", **base)
    assert ok["kunye_durumu"]["durum"] == "kaynakta_var_metin_yok"
    for extra in ({"court": "3. Hukuk Dairesi"}, {"sources": ["danistay"]}, {"start": "2026-05-01"}, {"end": "2026-01-01"}):
        got = await research.search("", **base, **extra)
        assert got["kunye_durumu"]["durum"] == "bulunamadi", extra


def test_emsal_extra_rules():
    assert label("Uyuşmazlık Mahkemesi") is None and label("Anayasa Mahkemesi") is None
    assert label("Askeri Yüksek İdare Mahkemesi") is None
    out = annotate({"results": [{"court": "x", "emsal_niteligi": "daire"}]})
    assert "daire" in out["emsal_niteligi_notu"]


@pytest.mark.asyncio
async def test_kunye_eslesti_ama_metin_alinamiyor_isaretlenir(tmp_path):
    """Canlı listeden gelen, arşivde metni hiç alınamamış karar satırı: `metin_alinamiyor` + uyarı; durum eslesti kalır."""
    path = _state(tmp_path)
    row = {"id": "yargitay:0", "source": "yargitay", "court": "10. Ceza Dairesi", "esas_no": "2025/9476",
           "karar_no": "2026/4333", "karar_tarihi": "2026-04-07"}
    other = {**row, "id": "yargitay:9", "court": "3. Hukuk Dairesi"}

    async def live(query, **kw):
        return {"results": [row, other]}

    research = Research(FakeArchive(), live, failed_lookup=lambda e, k: failed_documents(path, e, k))
    out = await research.search("", kaynak="canli", esas_no="2025/9476", karar_no="2026/4333")
    marked = {r["id"]: r.get("metin_alinamiyor") for r in out["results"]}
    assert marked.get("yargitay:0") is True and not marked.get("yargitay:9")
    assert any("metin_alinamiyor" in w for w in out["warnings"])
    assert out["kunye_durumu"]["durum"] in ("eslesti", "eslesti_liste_eksik", "birden_cok_aday")
