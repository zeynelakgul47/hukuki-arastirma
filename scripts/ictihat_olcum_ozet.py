"""sonuc-yerel.json özeti: yöntem x tür bulma oranı, dizin kapsamı, ilk sonuçlar (salt okunur)."""

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
data = json.loads((ROOT / "data" / "olcum-ictihat" / "sonuc-yerel.json").read_text(encoding="utf-8"))
rows = data["sonuclar"]

print("Hedeflerin anlamsal dizinde olması:")
seen = {}
for r in rows:
    seen[(r["did"], r["hedef"])] = r["anlamsal_dizinde"]
for (did, hedef), v in seen.items():
    print(f"  {did} {hedef}: {v}")

tab = defaultdict(lambda: [0, 0, 0, 0, 0])  # n, ilk1, ilk10, ilk50, hata
for r in rows:
    for s in r["sonuclar"]:
        t = tab[(s["yontem"], r["tur"])]
        t[0] += 1
        k = s.get("sira")
        t[1] += k == 1
        t[2] += bool(k and k <= 10)
        t[3] += bool(k)
        t[4] += bool(s.get("hata"))
print("\nyöntem / tür: n, ilk1, ilk10, ilk50, hatalı")
for key, t in sorted(tab.items()):
    print(" ", key, t)

print("\nHer sorunun sonucu (sıra):")
for r in rows:
    cells = " ".join(f"{s['yontem']}={s.get('sira')}({s.get('sonuc_sayisi')})" for s in r["sonuclar"])
    print(f"  {r['did']} {r['tur']:<6} dizinde={r['anlamsal_dizinde']} {cells}")

print("\nÖrnek: 17577 mesele anlamsal ilk 5:")
for r in rows:
    if r["did"] == 17577 and r["tur"] == "mesele":
        for x in r["sonuclar"][0]["ilk20"][:5]:
            print("  ", x["id"], x["court"], x["esas_no"], x["karar_tarihi"])
