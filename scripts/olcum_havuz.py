"""Alaka puanlaması için kör aday havuzu (salt okunur).

Karar (konu) başına: üç sorunun tüm yöntemlerinin ilk-10 sonuçları birleştirilir (hedefin kendisi hariç), karıştırılır,
metinden baş+son parçalar çıkarılır. Puanlayıcıya yalnız numara + künye + parça + hedefin meselesi gider; hangi yöntemin
getirdiği `havuz-eslesme.json`'da kalır (puanlayıcıya verilmez).

  python -I scripts/olcum_havuz.py
Çıktı: data/olcum-ictihat/puanlama/grup-{1,2,3}.json (puanlayıcı girdisi), havuz-eslesme.json
"""

import json
import random
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
DIR = ROOT / "data" / "olcum-ictihat"
OUT = DIR / "puanlama"
TOP = 10
HEAD, TAIL = 1100, 800


def clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= HEAD + TAIL + 20 else text[:HEAD] + " [...] " + text[-TAIL:]


def main() -> None:
    OUT.mkdir(exist_ok=True)
    kararlar = {k["did"]: k for k in json.loads((DIR / "kararlar.json").read_text(encoding="utf-8"))}
    meta = json.loads((DIR / "sorular.json").read_text(encoding="utf-8"))
    results = json.loads((DIR / "sonuc-yerel.json").read_text(encoding="utf-8"))["sonuclar"]
    pool: dict[int, dict[str, list]] = {}
    for r in results:
        target = r["hedef"]
        for s in r["sonuclar"]:
            for rank, row in enumerate(s.get("ilk20", [])[:TOP], 1):
                if row["id"] != target:
                    pool.setdefault(r["did"], {}).setdefault(row["id"], []).append([r["tur"], s["yontem"], rank])
    con = sqlite3.connect(f"file:{(ROOT / 'data' / 'arsiv-index.sqlite').as_posix()}?mode=ro", uri=True, timeout=60)
    rng = random.Random(8112026)
    groups: dict[int, list] = {1: [], 2: [], 3: []}
    mapping: dict[str, dict] = {}
    dids = sorted(pool)
    total = 0
    for n, did in enumerate(dids):
        ids = sorted(pool[did])
        rng.shuffle(ids)
        cands = []
        for k, doc_id in enumerate(ids, 1):
            row = con.execute("SELECT court, esas_no, karar_no, karar_tarihi, text FROM docs WHERE id=?", (doc_id,)).fetchone()
            if row is None:
                continue
            cands.append({"k": k, "kunye": f"{row[0]} {row[1]} E., {row[2]} K., {row[3]}", "parca": clip(row[4])})
            mapping[f"{did}:{k}"] = {"id": doc_id, "bulan": pool[did][doc_id]}
        total += len(cands)
        k = kararlar[did]
        groups[n % 3 + 1].append({
            "konu_no": did,
            "hedef_mesele": k["konu"],
            "hedef_sonuc": k["sonuc"],
            "hedef_kunye": f"{k['daire']} {k['esas']} E., {k['karar']} K., {k['tarih']}",
            "adaylar": cands,
        })
        print(f"{did}: {len(cands)} aday")
    for g, items in groups.items():
        (OUT / f"grup-{g}.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT / "havuz-eslesme.json").write_text(json.dumps(mapping, ensure_ascii=False, indent=1), encoding="utf-8")
    print("toplam aday:", total)


main()
