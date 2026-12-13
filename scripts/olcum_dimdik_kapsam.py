"""Dimdik derlemesi künyelerini yerel arşivle eşleştirir (salt okunur, mode=ro).

Yalnız ÖLÇÜM içindir; derleme içeriği ürüne/araç çıktısına girmez (lisans: haklar derleyende).
Eşleşme: karar no + mahkeme/daire (esas no çoğu künyede yok). Çıktı: data/derleme-dimdik/eslesme-<kod>.json

  python -I scripts/olcum_dimdik_kapsam.py kira itiraz
"""

import gzip
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
DB = ROOT / "data" / "arsiv-index.sqlite"
DIR = ROOT / "data" / "derleme-dimdik"

_TR = str.maketrans({"İ": "i", "I": "ı", "Ş": "ş", "Ğ": "ğ", "Ü": "ü", "Ö": "ö", "Ç": "ç"})


def fold(s: str) -> str:
    s = (s or "").translate(_TR).lower()
    for a, b in (("ı", "i"), ("ş", "s"), ("ğ", "g"), ("ü", "u"), ("ö", "o"), ("ç", "c"), ("â", "a"), ("î", "i"), ("û", "u")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


def daire_ad(daire: str) -> str | None:
    d = fold(daire or "")
    m = re.fullmatch(r"(\d+)\. (hd|cd)", d)
    if m:
        return f"{m.group(1)}. {'hukuk' if m.group(2) == 'hd' else 'ceza'} dairesi"
    return {"hgk": "hukuk genel kurulu", "cgk": "ceza genel kurulu", "ibk": "ictihadi birlestirme kurulu"}.get(d)


def hedef(r: dict) -> tuple[str, str] | None:
    """(kaynak, beklenen mahkeme eki) — BAM için şehir + daire anahtarı."""
    if not r.get("karar"):
        return None
    if r["tur"] == "yargitay":
        ad = daire_ad(r.get("daire"))
        return ("yargitay", ad) if ad else None
    if r["tur"] == "bam":
        m = re.match(r"(.+?) BAM (\d+)\. HD", r["kunye"])
        if m:
            return ("emsal", f"{fold(m.group(1))}|{m.group(2)}")
    return None


def bam_anahtar(court: str) -> str | None:
    m = re.match(r"(.+?) bolge adliye mahkemesi (\d+)\. hukuk dairesi", fold(court))
    return f"{m.group(1)}|{m.group(2)}" if m else None


def main(kodlar: list[str]) -> None:
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=60)
    for kod in kodlar:
        rows = [json.loads(l) for l in gzip.open(DIR / f"{kod}.jsonl.gz", "rt", encoding="utf-8")]
        sonuc, say = [], Counter()
        onbellek: dict[str, list] = {}
        for r in rows:
            h = hedef(r)
            if not h:
                say["eslesmez_tur_veya_daire"] += 1
                continue
            kn = r["karar"]
            if kn not in onbellek:
                onbellek[kn] = con.execute(
                    "SELECT id, source, court, esas_no, karar_tarihi, text_len FROM docs INDEXED BY docs_karar "
                    "WHERE karar_no=? AND source IN ('yargitay','emsal')", (kn,)).fetchall()
            adaylar = []
            for did, src, court, esas, tarih, tl in onbellek[kn]:
                if src != h[0]:
                    continue
                ok = (fold(court) == h[1]) if src == "yargitay" else (bam_anahtar(court) == h[1])
                if ok:
                    adaylar.append((did, esas, tarih, tl))
            if r.get("esas") and len(adaylar) > 1:
                adaylar = [a for a in adaylar if a[1] and fold(a[1]).startswith(fold(r["esas"])[:9])] or adaylar
            durum = "yok" if not adaylar else ("tek" if len(adaylar) == 1 else "birden_cok")
            say[f"{r['tur']}:{durum}"] += 1
            sonuc.append({"id": r["id"], "kunye": r["kunye"], "tur": r["tur"], "konu_yolu": r["konu_yolu"],
                          "durum": durum, "arsiv": [a[0] for a in adaylar][:3]})
        (DIR / f"eslesme-{kod}.json").write_text(json.dumps(sonuc, ensure_ascii=False), encoding="utf-8")
        print(kod, len(rows), dict(say))


if __name__ == "__main__":
    main(sys.argv[1:] or ["kira", "itiraz"])
