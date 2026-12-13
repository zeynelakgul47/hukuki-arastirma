"""İstemci ölçümü için puanlanmamış yeni adaylar (kör havuz). Salt okunur.
Çıktı: puanlama/grup-yeni-{1,2}.json, puanlama/havuz-eslesme-yeni.json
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
P = DIR / "puanlama"
TOP, HEAD, TAIL = 10, 1100, 800


def clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= HEAD + TAIL + 20 else text[:HEAD] + " [...] " + text[-TAIL:]


def main() -> None:
    kararlar = {k["did"]: k for k in json.loads((DIR / "kararlar.json").read_text(encoding="utf-8"))}
    old = json.loads((P / "havuz-eslesme.json").read_text(encoding="utf-8"))
    known: dict[int, set[str]] = {}
    for key, v in old.items():
        known.setdefault(int(key.split(":")[0]), set()).add(v["id"])
    pool: dict[int, dict[str, list]] = {}
    for r in json.loads((DIR / "sonuc-istemci.json").read_text(encoding="utf-8"))["sonuclar"]:
        for s in r["sonuclar"]:
            for rank, row in enumerate(s.get("ilk20", [])[:TOP], 1):
                if row["id"] != r["hedef"] and row["id"] not in known.get(r["did"], set()):
                    pool.setdefault(r["did"], {}).setdefault(row["id"], []).append([r["tur"], s["yontem"], rank])
    con = sqlite3.connect(f"file:{(ROOT / 'data' / 'arsiv-index.sqlite').as_posix()}?mode=ro", uri=True, timeout=60)
    rng = random.Random(8112027)
    groups: dict[int, list] = {1: [], 2: []}
    mapping, total = {}, 0
    for n, did in enumerate(sorted(pool)):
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
        kk = kararlar[did]
        groups[n % 2 + 1].append({"konu_no": did, "hedef_mesele": kk["konu"], "hedef_sonuc": kk["sonuc"],
                                  "hedef_kunye": f"{kk['daire']} {kk['esas']} E., {kk['karar']} K., {kk['tarih']}", "adaylar": cands})
        print(did, len(cands))
    for g, items in groups.items():
        (P / f"grup-yeni-{g}.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    (P / "havuz-eslesme-yeni.json").write_text(json.dumps(mapping, ensure_ascii=False, indent=1), encoding="utf-8")
    print("toplam yeni aday:", total)


main()
