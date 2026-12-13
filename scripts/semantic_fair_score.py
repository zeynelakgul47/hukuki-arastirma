"""judged-0..2.json + fair-pool.json -> yöntem başına ilk-10 başarı tablosu.

Ölçüler (soru başına, sonra ortalama): P@10 = ilk 10'da 'uygun' (puan>=1) oranı, güçlü P@10 = puan 2 oranı,
ilk-1 uygun mu, ilk-3'te güçlü var mı, en az bir güçlü sonuç (ilk 10).
"""

import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

PILOT = Path(__file__).resolve().parents[1] / "data" / "semantic-pilot"
pool = json.loads((PILOT / "fair-pool.json").read_text(encoding="utf-8"))
grades: dict[str, dict[str, int]] = {}
for path in sorted(PILOT.glob("judged-*.json")):
    for qi, g in json.loads(path.read_text(encoding="utf-8")).items():
        grades.setdefault(qi, {}).update(g)

stats = {m: {"p10": [], "strong10": [], "top1": [], "strong3": [], "any_strong": []} for m in pool["yontemler"]}
for qi, q in enumerate(pool["sorular"]):
    g = grades[str(qi)]
    for m in stats:
        ranked = sorted((int(c["yontemler"][k].split("#")[1]), c["i"])
                        for c in q["adaylar"] for k in range(len(c["yontemler"]))
                        if c["yontemler"][k].rsplit("#", 1)[0] == m)
        scores = [g.get(str(i), 0) for _, i in ranked]
        s = stats[m]
        s["p10"].append(sum(x >= 1 for x in scores) / 10)
        s["strong10"].append(sum(x == 2 for x in scores) / 10)
        s["top1"].append(1 if scores and scores[0] >= 1 else 0)
        s["strong3"].append(1 if any(x == 2 for x in scores[:3]) else 0)
        s["any_strong"].append(1 if any(x == 2 for x in scores) else 0)

avg = lambda v: sum(v) / len(v)
print(f"{'yöntem':32} {'P@10':>6} {'güçlü@10':>9} {'ilk-1':>6} {'ilk3 güçlü':>11} {'≥1 güçlü':>9}")
for m, s in stats.items():
    print(f"{m:32} {avg(s['p10']):6.2f} {avg(s['strong10']):9.2f} {avg(s['top1']):6.2f} {avg(s['strong3']):11.2f} {avg(s['any_strong']):9.2f}")
