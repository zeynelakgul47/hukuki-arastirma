"""HMGS (Hukuk Mesleklerine Giriş Sınavı) çalışma aracı: çıkmış soru bankası, salt-okunur.

Kaynak sınavlar karışıktır: kayıtların yalnız ~%5'i HMGS; çoğu Adli/İdari Hakimlik, KPSS, Kaymakamlık, Sayıştay vb.

Veri `hmgs-sorular.sqlite` (kitap çözümleriyle birlikte 5.8k soru, FTS5) ayrı üretilir ve veri
dizinine konur; bu modül ona yalnız ``mode=ro`` ile bağlanır, her çağrıda kısa ömürlü bağlantı açar.
İlerleme (hangi soruya ne cevap verildi) ayrı dosyada tutulur: ``hmgs-ilerleme.sqlite``; yazma yalnız
``cevap`` işleminde (INSERT) olur ve hata verirse araç bozulmaz. Sorgu metni, soru kimliği ve seçilen
şık hiçbir günlüğe (kullanım ölçümü dahil) yazılmaz.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BeforeValidator

DB_ADI = "hmgs-sorular.sqlite"
ILERLEME_ADI = "hmgs-ilerleme.sqlite"
ORNEK_EN_COK = 8
COZUM_KONU_SINIRI = 1200
GOVDE_KONU_SINIRI = 220
SIKLAR = "ABCDE"
SORGU_HATASI = {
    "error": "hmgs_sorgu_hatasi",
    "error_message": "HMGS soru bankası okunurken hata oluştu (veri dosyası bozuk veya eksik olabilir).",
}
VERI_YOK = {"error": "hmgs_veri_yok", "error_message": "HMGS soru bankası bu sunucuda yüklü değil."}
UYARI_KONU = (
    "Kaynak: Müessir Hâkimlik Çıkmış Soru Bankası, 2026-03 baskısı; yalnız kitabın çözümleridir. "
    "Kuralı güncel mevzuattan mevzuat_madde_getir ile doğrulayın. Örneklerde kalite alanı yoksa kayıt yapısı "
    "doğrulanmıştır (tam); kalite=incele olanlar OCR kaynaklıdır."
)
GUNCELLIK = "Kitap 2026-03 baskısıdır; mevzuat değişmiş olabilir. Atıfları mevzuat_madde_getir ile doğrulayın."
OCR_UYARISI = "Bu kayıt OCR doğrulamasından geçmedi; çözüm/cevap hatalı olabilir."
# Kısaltma -> ders adında geçen sözcük (katlanmış, ASCII).
_TAKMA = {"cmk": "muhakemesi", "hmk": "usul"}
# Kaynak sınav takma adı: HMGS soruları kitapta "… Hukuk Mesleklerine Giriş Sınavı (Orijinal Soru)" yazar
# (OCR çeşitlemeleriyle); "HMGS" yazısı kitapta geçmez.
_KAYNAK_TAKMA = {"hmgs": "hukuk mesleklerine"}
_ASCII = str.maketrans("ışçğöüâîû", "iscgouaiu")


def tr_fold(value: str) -> str:
    """Türkçe katlama: İ->i, I->ı, sonra küçük harf (soru bankasının FTS metniyle aynı)."""
    return (value or "").replace("İ", "i").replace("I", "ı").lower()


def _ascii(value: str) -> str:
    return tr_fold(value).translate(_ASCII)


def _sozcukler(value: str) -> list[str]:
    return re.findall(r"[^\W_]+", _ascii(value))


def _veri_dizini() -> Path:
    env = os.getenv("HUKUKI_DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()
    from .config import DATA

    return DATA


def db_yolu() -> Path:
    env = os.getenv("MVE_HMGS_DB")
    return Path(env).expanduser() if env else _veri_dizini() / DB_ADI


def ilerleme_yolu() -> Path:
    return _veri_dizini() / ILERLEME_ADI


def _bank_ac() -> sqlite3.Connection | None:
    """Soru bankasına salt-okunur bağlantı; dosya yoksa/açılamazsa None."""
    yol = db_yolu()
    if not yol.is_file():
        return None
    try:
        con = sqlite3.connect(f"{yol.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def fts_sorgusu(metin: str) -> str:
    """Kullanıcı metnini katla; her sözcük tırnaklı + önekli, AND ile. Operatör/özel karakter etkisiz."""
    kelimeler = re.findall(r"[^\W_]+", tr_fold(metin or ""))[:12]
    return " AND ".join(f'"{k}"*' for k in kelimeler)


def _kaynak_kisa(ham: str | None) -> list[str]:
    try:
        liste = json.loads(ham or "[]")
    except ValueError:
        return []
    out = []
    for e in liste if isinstance(liste, list) else []:
        if not isinstance(e, dict) or not e.get("sinav"):
            continue
        out.append(f"{e['sinav']} {e['yil']}" if e.get("yil") else str(e["sinav"]))
    return out[:3] + ([f"+{len(out) - 3} kaynak daha"] if len(out) > 3 else [])


def _kisalt(metin: str, sinir: int) -> str:
    return metin if len(metin) <= sinir else metin[: sinir - 1].rstrip() + "…"


def _liste(ham: str | None) -> list:
    try:
        v = json.loads(ham or "[]")
    except ValueError:
        return []
    return v if isinstance(v, list) else []


def _kesilmis(metin: str | None, sinir: int) -> tuple[str, bool]:
    metin = metin or ""
    if len(metin) <= sinir:
        return metin, False
    return metin[:sinir].rstrip() + "…", True


# ------------------------------------------------------------------------------------ ilerleme (ayrı dosya)
def _ilerleme_okuma() -> sqlite3.Connection | None:
    yol = ilerleme_yolu()
    if not yol.is_file():
        return None
    try:
        return sqlite3.connect(f"{yol.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None


def _dogru_idler() -> set[str]:
    con = _ilerleme_okuma()
    if con is None:
        return set()
    try:
        with closing(con):
            return {r[0] for r in con.execute("SELECT DISTINCT soru_id FROM cevap_kaydi WHERE dogru=1")}
    except sqlite3.Error:
        return set()


def _kaydet(soru_id: str, secilen: str, dogru: bool) -> bool:
    try:
        yol = ilerleme_yolu()
        yol.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(yol, timeout=5)) as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS cevap_kaydi("
                "soru_id TEXT, ts TEXT, secilen TEXT, dogru INTEGER)"
            )
            con.execute(
                "INSERT INTO cevap_kaydi(soru_id, ts, secilen, dogru) VALUES(?,?,?,?)",
                (soru_id, datetime.now(UTC).isoformat(timespec="seconds"), secilen, int(dogru)),
            )
            con.commit()
        return True
    except (sqlite3.Error, OSError):
        return False


# ------------------------------------------------------------------------------------ süzme
def _ders_eslesenleri(con, ders: str) -> list[str]:
    adlar = [r[0] for r in con.execute("SELECT DISTINCT ders FROM soru")]
    belirteler = [_TAKMA.get(t, t) for t in _sozcukler(ders)]
    if not belirteler:
        return []
    kelimeler = {a: _sozcukler(a) for a in adlar}
    tam = [a for a, w in kelimeler.items() if all(t in w for t in belirteler)]
    if tam:
        return tam
    return [a for a, w in kelimeler.items() if all(any(x.startswith(t) for x in w) for t in belirteler)]


def _konu_eslesenleri(con, konu: str, dersler: list[str] | None) -> list[str]:
    belirteler = _sozcukler(konu)
    if not belirteler:
        return []
    sql = "SELECT DISTINCT COALESCE(konu,'') FROM soru"
    par: list = []
    if dersler is not None:
        sql += f" WHERE ders IN ({','.join('?' * len(dersler))})"
        par = list(dersler)
    out = []
    for (ad,) in con.execute(sql, par):
        metin = _ascii(ad)
        if all(t in metin for t in belirteler):
            out.append(ad)
    return out


def _adaylar(con, *, dersler, konular, arama, yil, kaynak_sinav, sadece_tam=False, kolonlar=None):
    """Süzgece uyan kayıtlar (hafif sütunlar); arama varsa FTS sırasıyla, yoksa yeni yıldan eskiye."""
    nerede, par = [], []
    sql = "SELECT s.id, s.ders, s.konu, s.yil_min, s.yil_max, s.kaynak, s.maddeler, s.kalite FROM "
    if arama:
        sql += "soru_fts JOIN soru s ON s.rowid = soru_fts.rowid"
        nerede.append("soru_fts MATCH ?")
        # `soru` yolunda çözüm sütunu aranmaz (eşleşme sayısı cevap ipucu olmasın).
        par.append(f"{{{' '.join(kolonlar)}}} : ({arama})" if kolonlar else arama)
        sira = "soru_fts.rank, s.id"
    else:
        sql += "soru s"
        sira = "s.yil_max IS NULL, s.yil_max DESC, s.id"
    if dersler is not None:
        nerede.append(f"s.ders IN ({','.join('?' * len(dersler))})")
        par += dersler
    if konular is not None:
        nerede.append(f"COALESCE(s.konu,'') IN ({','.join('?' * len(konular))})")
        par += konular
    if yil:
        nerede.append("s.yil_max >= ?")
        par.append(yil)
    if sadece_tam:
        nerede.append("s.kalite = 'tam'")
    if nerede:
        sql += " WHERE " + " AND ".join(nerede)
    sql += " ORDER BY " + sira
    satirlar = [dict(r) for r in con.execute(sql, par)]
    parca = tr_fold(kaynak_sinav or "").strip()
    parcalar = {parca, _KAYNAK_TAKMA.get(parca, parca)}
    if parca:
        satirlar = [
            r for r in satirlar
            if any(p in tr_fold(str(e.get("sinav", ""))) for e in _liste(r["kaynak"]) if isinstance(e, dict) for p in parcalar)
        ]
    return satirlar


def _suz(con, ders, konu, arama, yil, kaynak_sinav, sadece_tam=False):
    """(adaylar, not) döndürür; ders/konu/arama çözümlenemezse adaylar boş ve açıklayıcı not."""
    notlar = []
    dersler = konular = None
    if ders:
        dersler = _ders_eslesenleri(con, ders)
        if not dersler:
            adlar = sorted(r[0] for r in con.execute("SELECT DISTINCT ders FROM soru"))
            return [], "Ders bulunamadı. Mevcut dersler: " + "; ".join(adlar) + "."
    if konu:
        konular = _konu_eslesenleri(con, konu, dersler)
        if not konular:
            return [], "Bu konu başlığı parçasıyla eşleşen kayıt yok; konuyu daha kısa yazın veya arama kullanın."
    fts = ""
    if arama:
        fts = fts_sorgusu(arama)
        if not fts:
            return [], "Arama metninde aranabilir sözcük yok (harf/rakam girin)."
    try:
        adaylar = _adaylar(con, dersler=dersler, konular=konular, arama=fts, yil=yil,
                           kaynak_sinav=kaynak_sinav, sadece_tam=sadece_tam,
                           kolonlar=("govde", "siklar", "konu") if sadece_tam else None)
    except sqlite3.OperationalError as exc:
        if not (fts and ("fts5" in str(exc).lower() or "syntax" in str(exc).lower())):
            raise  # tablo yok/dosya bozuk: arama hatası değil, çağıran hmgs_sorgu_hatasi/hmgs_veri_yok ayırır
        return [], "Arama çalıştırılamadı; sözcükleri sadeleştirip yeniden deneyin."
    if not adaylar:
        notlar.append("Eşleşen kayıt yok; bu, konunun sınavda çıkmadığını kanıtlamaz (süzgeçleri gevşetin).")
    return adaylar, " ".join(notlar)


def _satirlar(con, idler: list[str]) -> dict[str, dict]:
    if not idler:
        return {}
    sql = f"SELECT * FROM soru WHERE id IN ({','.join('?' * len(idler))})"
    return {r["id"]: dict(r) for r in con.execute(sql, idler)}


def _cevap_harfi(satir) -> str | None:
    harf = (satir.get("cevap") or "").strip().upper()
    return harf if harf in tuple(SIKLAR) else None


# ------------------------------------------------------------------------------------ işlemler
def _konu(con, a):
    if not (a["ders"] or a["arama"] or a["konu"] or a["kaynak_sinav"]):
        return {"error": "eksik_parametre", "error_message": "konu işlemi için ders, konu, arama veya kaynak_sinav verin."}
    adaylar, nt = _suz(con, a["ders"], a["konu"], a["arama"], a["yil"], a["kaynak_sinav"])
    out: dict = {
        "eslesen": len(adaylar),
        "tam": sum(1 for r in adaylar if r["kalite"] == "tam"),
        "incele": sum(1 for r in adaylar if r["kalite"] != "tam"),
    }
    if nt:
        out["note"] = nt
    if adaylar:
        dersler = Counter(r["ders"] for r in adaylar)
        konular = Counter(_kisalt(r["konu"] or "(konusuz)", 90) for r in adaylar)
        if len(dersler) > 1:
            out["dersler"] = dict(dersler.most_common(8))
        out["konular"] = dict(konular.most_common(8))
        yillar = Counter(r["yil_min"] for r in adaylar if r["yil_min"])
        out["yillar"] = {str(y): n for y, n in sorted(yillar.items(), reverse=True)}
        son = [r["yil_max"] for r in adaylar if r["yil_max"]]
        if son:
            out["son_cikis_yili"] = max(son)
        atif = Counter(str(m) for r in adaylar for m in _liste(r["maddeler"]))
        out["sik_atiflar"] = dict(atif.most_common(10))
        ilk = [r["id"] for r in adaylar[: min(a["adet"], ORNEK_EN_COK)]]
        satirlar = _satirlar(con, ilk)
        ornekler = []
        for kimlik in ilk:
            s = satirlar[kimlik]
            govde, _ = _kesilmis(" ".join((s["govde"] or "").split()), GOVDE_KONU_SINIRI)
            cozum, kisaltildi = _kesilmis(s["cozum"], COZUM_KONU_SINIRI)
            guvenilir = s["kalite"] == "tam"
            ornek = {
                "id": s["id"], "kaynak": _kaynak_kisa(s["kaynak"]), "govde": govde,
                "cevap": _cevap_harfi(s), "cozum": cozum, "cozum_kisaltildi": kisaltildi or None,
                "maddeler": _liste(s["maddeler"]), "guncellenmis": bool(s["guncellenmis"]) or None,
            }
            if _kisalt(s["konu"] or "(konusuz)", 90) not in out["konular"]:
                ornek["konu"] = s["konu"]  # üst düzey konular listesinde yoksa göster
            if not guvenilir:
                ornek.update(kalite=s["kalite"], ocr_notu=s["ocr_notu"], guvenilir=False, uyari=OCR_UYARISI)
            ornekler.append(ornek)
        out["ornekler"] = ornekler
    out["uyari"] = UYARI_KONU
    return out


def _siklar(s) -> dict[str, str]:
    return {h: s[f"sik_{h.lower()}"] for h in SIKLAR if (s[f"sik_{h.lower()}"] or "").strip()}


def _soru(con, a):
    adaylar, nt = _suz(con, a["ders"], a["konu"], a["arama"], a["yil"], a["kaynak_sinav"], sadece_tam=True)
    out: dict = {"eslesen": len(adaylar)}
    notlar = [nt] if nt else []
    if adaylar:
        cozulen = _dogru_idler()
        havuz = [r for r in adaylar if r["id"] not in cozulen]
        if not havuz:
            havuz = adaylar
            if cozulen & {r["id"] for r in adaylar}:
                notlar.append("Bu süzgeçteki tüm sorular daha önce doğru cevaplanmış; tekrar sunuluyor.")
        secim = random.sample(havuz, min(a["adet"], len(havuz)))
        satirlar = _satirlar(con, [r["id"] for r in secim])
        out["sorular"] = [
            {"id": s["id"], "ders": s["ders"], "konu": s["konu"], "kaynak": _kaynak_kisa(s["kaynak"]),
             "govde": s["govde"], "siklar": _siklar(s)}
            for s in (satirlar[r["id"]] for r in secim)
        ]
        notlar.append("Cevap için islem=cevap, soru_id ve secilen kullanın.")
    out["note"] = " ".join(notlar)
    return out


def _cevap(con, a):
    kimlik = a["soru_id"].strip()
    if not kimlik:
        return {"error": "eksik_parametre", "error_message": "cevap işlemi için soru_id verin."}
    s = _satirlar(con, [kimlik]).get(kimlik)
    if s is None:
        return {"error": "not_found", "error_message": "Bu soru_id soru bankasında yok; id'yi soru çıktısından alın."}
    harf = _cevap_harfi(s)
    ham_secilen = a["secilen"].strip()
    # Uzun girdi regex'e hiç girmez (ikinci dereceden yavaşlama); geçerli seçim en çok "(A)." kadar kısadır.
    secilen = "?" if len(ham_secilen) > 6 else re.sub(r"^[\W_]+|[\W_]+$", "", ham_secilen).upper()  # "A)", "(b)", "c." -> A, B, C
    siklar = _siklar(s)
    if ham_secilen and (secilen not in siklar):
        # Geçersiz şıkta cevap/çözüm verilmez (deneme-yanılmayla cevap öğrenilemesin).
        harfler = [h for h in SIKLAR if h in siklar]
        aralik = f"{harfler[0]}–{harfler[-1]}" if harfler else "yok"
        return {
            "error": "gecersiz_secim",
            "error_message": f"Geçersiz şık; geçerli şıklar: {aralik}. Şıkkı düzeltip yeniden deneyin "
            "(yalnız secilen boşsa cevap puanlamadan gösterilir).",
        }
    guvenilir = s["kalite"] == "tam"
    out: dict = {
        "id": s["id"], "dogru_cevap": harf, "cozum": s["cozum"], "kaynak": _liste(s["kaynak"]),
        "maddeler": _liste(s["maddeler"]), "guncellenmis": bool(s["guncellenmis"]) or None,
        "kalite": s["kalite"], "ocr_notu": s["ocr_notu"], "kitap": s["kitap"], "sayfa": s["sayfa"],
        "baski": s["baski"], "guvenilir": None if guvenilir else False,
        "guncellik": GUNCELLIK + (
            " Bu soru kitapta mevzuat değişikliğine göre güncellenmiştir; yine de güncel metni doğrulayın."
            if s["guncellenmis"] else ""
        ),
    }
    notlar = [] if guvenilir else [OCR_UYARISI]
    if not secilen:
        out["puanlanmadi"] = True
    elif not guvenilir or harf is None:
        out["puanlanmadi"] = True
        out["secilen"] = secilen
        notlar.append("Cevap anahtarı güvenilir olmadığından puanlanmadı ve ilerlemeye yazılmadı.")
    else:
        dogru = secilen == harf
        out["dogru"] = dogru
        out["secilen"] = secilen
        out["ilerleme_kaydedildi"] = _kaydet(s["id"], secilen, dogru)
        if not out["ilerleme_kaydedildi"]:
            notlar.append("İlerleme kaydı yazılamadı (cevap yine değerlendirildi).")
    if notlar:
        out["note"] = " ".join(notlar)
    return out


def _zayif(con, a):
    ilerleme = _ilerleme_okuma()
    satirlar = []
    if ilerleme is not None:
        try:
            with closing(ilerleme):
                satirlar = ilerleme.execute(
                    "SELECT rowid, soru_id, dogru FROM cevap_kaydi ORDER BY rowid DESC").fetchall()
        except sqlite3.Error:
            satirlar = []
    if not satirlar:
        return {"toplam": 0, "note": "Henüz kayıtlı cevap yok; önce islem=soru ve islem=cevap ile çalışın."}
    idler = sorted({r[1] for r in satirlar})
    bilgi: dict[str, tuple] = {}
    for i in range(0, len(idler), 500):
        parca = idler[i:i + 500]
        for r in con.execute(f"SELECT id, ders, COALESCE(konu,'') FROM soru WHERE id IN ({','.join('?' * len(parca))})", parca):
            bilgi[r[0]] = (r[1], r[2])
    dogru = sum(1 for r in satirlar if r[2])
    ders_ozet: dict[str, dict] = {}
    yanlis_konu: Counter = Counter()
    son_yanlis: list[str] = []
    for _, kimlik, d in satirlar:  # yeniden eskiye
        ders, konu = bilgi.get(kimlik, ("(bilinmiyor)", ""))
        k = ders_ozet.setdefault(ders, {"dogru": 0, "yanlis": 0})
        k["dogru" if d else "yanlis"] += 1
        if not d:
            yanlis_konu[(ders, konu or "(konusuz)")] += 1
            if kimlik not in son_yanlis and len(son_yanlis) < 10:
                son_yanlis.append(kimlik)
    return {
        "toplam": len(satirlar), "dogru": dogru, "dogru_orani": round(dogru / len(satirlar), 3),
        "dersler": ders_ozet,
        "en_cok_yanlis_konular": [
            {"ders": d, "konu": _kisalt(k, 90), "yanlis": n} for (d, k), n in yanlis_konu.most_common(5)
        ],
        "son_yanlislar": son_yanlis,
    }


_ISLEMLER = {"konu": _konu, "soru": _soru, "cevap": _cevap, "zayif": _zayif}


def calis(islem="konu", ders="", konu="", arama="", soru_id="", secilen="", adet=5, yil=0, kaynak_sinav=""):
    """Tek giriş noktası (eşzamanlı); araç bunu bir iş parçacığında çağırır."""
    a = {
        "ders": (ders or "").strip(), "konu": (konu or "").strip(), "arama": (arama or "").strip(),
        "soru_id": soru_id or "", "secilen": secilen or "", "adet": max(1, min(int(adet or 5), 10)),
        "yil": int(yil or 0), "kaynak_sinav": (kaynak_sinav or "").strip(),
    }
    con = _bank_ac()
    if con is None:
        return dict(VERI_YOK)
    try:
        with closing(con):
            return _ISLEMLER.get(islem or "konu", _konu)(con, a)
    except sqlite3.Error as exc:
        metin = str(exc).lower()
        if "not a database" in metin or "unable to open" in metin:
            return dict(VERI_YOK)  # dosya SQLite değil/açılamıyor: yüklü değil gibi
        return dict(SORGU_HATASI)


def durum() -> dict | str:
    """kaynak_durumu satırı: yalnız meta tablosu (ağır sorgu yok)."""
    con = _bank_ac()
    if con is None:
        return "yuklu degil"
    try:
        with closing(con):
            meta = {r[0]: r[1] for r in con.execute("SELECT anahtar, deger FROM meta")}
    except sqlite3.Error:
        return "yuklu degil"
    try:
        kitaplar = json.loads(meta.get("kitaplar") or "{}").values()
        tam = sum(int(k.get("tam", 0)) for k in kitaplar)
        incele = sum(int(k.get("incele", 0)) for k in kitaplar)
    except (ValueError, AttributeError, TypeError):
        tam = incele = None
    try:
        toplam = int(meta.get("toplam_soru") or 0)
    except ValueError:
        toplam = 0
    return {"soru": toplam, "tam": tam, "incele": incele, "baski": meta.get("baski")}


# ------------------------------------------------------------------------------------ MCP aracı
_NULL_STR = BeforeValidator(lambda v: "" if v is None else v)
_NULL_YIL = BeforeValidator(lambda v: 0 if v is None else v)
_NULL_ADET = BeforeValidator(lambda v: 5 if v is None or v == 0 else v)
_NULL_ISLEM = BeforeValidator(lambda v: "konu" if v in (None, "") else v)
ARAC_ACIKLAMA = (
    "Hâkimlik/kamu sınavları (KPSS, Kaymakamlık, Sayıştay…) çıkmış soru bankası; ~%5'i HMGS "
    "(kaynak_sinav='HMGS'). islem: konu=harita+çözümler; soru=cevapsız; cevap=soru_id+secilen kontrol+çözüm "
    "(secilen boşsa puanlamadan); zayif=ilerleme. Yalnız dönen çözümlere dayan, kendi bilgini belirt; "
    "mevzuatı mevzuat_madde_getir ile doğrula. ders parçası yeter: borçlar, cmk, hmk, iyuk, iş…"
)


def register_hmgs(app) -> None:
    @app.tool(
        annotations={"readOnlyHint": True, "openWorldHint": False},
        description=ARAC_ACIKLAMA,
    )
    async def hmgs_calis(
        islem: Annotated[Literal["konu", "soru", "cevap", "zayif"], _NULL_ISLEM] = "konu",
        ders: Annotated[str, _NULL_STR] = "",
        konu: Annotated[str, _NULL_STR] = "",
        arama: Annotated[str, _NULL_STR] = "",
        soru_id: Annotated[str, _NULL_STR] = "",
        secilen: Annotated[str, _NULL_STR] = "",
        adet: Annotated[int, _NULL_ADET] = 5,
        yil: Annotated[int, _NULL_YIL] = 0,
        kaynak_sinav: Annotated[str, _NULL_STR] = "",
    ) -> dict:
        return await asyncio.to_thread(
            calis, islem, ders, konu, arama, soru_id, secilen, adet, yil, kaynak_sinav
        )
