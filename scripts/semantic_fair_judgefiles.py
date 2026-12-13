"""fair-pool.json -> yöntem adları çıkarılmış (kör) değerlendirme dosyası.

Daha önce puanlanmış adaylar (judged-*.json) atlanır; yalnız yeni adaylar judge-new.json'a yazılır.
Yeni puanlar judged-new.json olarak eklenir (semantic_fair_score.py hepsini birleştirir).
"""

import json
import re
from pathlib import Path

PILOT = Path(__file__).resolve().parents[1] / "data" / "semantic-pilot"
pool = json.loads((PILOT / "fair-pool.json").read_text(encoding="utf-8"))
done: dict[str, dict[str, int]] = {}
for path in sorted(PILOT.glob("judged-*.json")):
    for qi, grades in json.loads(path.read_text(encoding="utf-8")).items():
        done.setdefault(qi, {}).update(grades)

out = []
for qi, s in enumerate(pool["sorular"]):
    new = [a for a in s["adaylar"] if str(a["i"]) not in done.get(str(qi), {})]
    if new:
        out.append({"soru_no": qi, "soru": s["soru"], "adaylar": [
            {"i": a["i"], "daire": a["daire"], "metin": re.sub(r'^.*?İçtihat Metni."', "", a["metin"])[:450]}
            for a in new]})
(PILOT / "judge-new.json").write_text(json.dumps(out, ensure_ascii=False, indent=0), encoding="utf-8")
print("yeni aday:", sum(len(q["adaylar"]) for q in out), "| soru:", len(out))
