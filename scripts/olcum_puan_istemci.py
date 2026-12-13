"""İstemci benzeri kullanım karşılaştırması (olay+mesele = 30 soru): anlamsal(yalnız soru) / karma-istemci / kelime-istemci.
Eski ve yeni puanlar birleştirilir. Salt okunur.   python -I scripts/olcum_puan_istemci.py
"""

import json
import math
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
DIR = ROOT / "data" / "olcum-ictihat"
P = DIR / "puanlama"
TOP = 10


def load_grades():
    grades, border = {}, set()
    for mapfile, files in (("havuz-eslesme.json", ["puan-grup-1.json", "puan-grup-2.json", "puan-grup-3.json"]),
                           ("havuz-eslesme-yeni.json", ["puan-grup-yeni-1.json", "puan-grup-yeni-2.json"])):
        mp = json.loads((P / mapfile).read_text(encoding="utf-8"))
        ids = {tuple(k.split(":")): v["id"] for k, v in mp.items()}
        for f in files:
            path = P / f
            if not path.exists():
                print("EKSİK puan dosyası:", f)
                continue
            for did, body in json.loads(path.read_text(encoding="utf-8")).items():
                for k, g in body["puan"].items():
                    doc = ids.get((did, str(k)))
                    if doc:
                        grades[(int(did), doc)] = int(g)
                for k in body.get("sinirda", []):
                    doc = ids.get((did, str(k)))
                    if doc:
                        border.add((int(did), doc))
    return grades, border


def dcg(xs):
    return sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(xs[:TOP]))


def main() -> None:
    grades, border = load_grades()
    runs = []  # (did, tur, yontem, hedef, ilk20, sira)
    for r in json.loads((DIR / "sonuc-yerel.json").read_text(encoding="utf-8"))["sonuclar"]:
        if r["tur"] in ("olay", "mesele"):
            for s in r["sonuclar"]:
                runs.append((r["did"], r["tur"], "anlamsal(soru)", r["hedef"], s.get("ilk20", []), s.get("sira")))
    for r in json.loads((DIR / "sonuc-istemci.json").read_text(encoding="utf-8"))["sonuclar"]:
        for s in r["sonuclar"]:
            runs.append((r["did"], r["tur"], s["yontem"], r["hedef"], s.get("ilk20", []), s.get("sira")))
    agg = defaultdict(lambda: defaultdict(list))
    missing = 0
    for did, tur, yontem, target, rows, sira in runs:
        ideal = [g for (d, _), g in grades.items() if d == did] + [2]
        gains = []
        for row in rows[:TOP]:
            if row["id"] == target:
                gains.append(2)
            elif (did, row["id"]) in grades:
                gains.append(grades[(did, row["id"])])
            else:
                gains.append(0)
                missing += 1
        gains += [0] * (TOP - len(gains)) if False else []
        first = next((i for i, g in enumerate(gains, 1) if g == 2), None)
        for key in ((yontem, tur), (yontem, "olay+mesele")):
            a = agg[key]
            a["var"].append(1 if first else 0)
            a["ilk"].append(first or 0)
            a["iki"].append(sum(g == 2 for g in gains))
            a["bir"].append(sum(g >= 1 for g in gains))
            a["ndcg"].append(dcg(gains) / dcg(sorted(ideal, reverse=True)) if ideal else 0)
            a["hedef10"].append(1 if sira and sira <= 10 else 0)
            a["hedef50"].append(1 if sira else 0)
            a["bos"].append(1 if not rows else 0)
    print(f"puansız (havuz dışı) sonuç: {missing} | sınırda işaretli: {len(border)}\n")
    print("yöntem / tür | n | ilk-10'da uygun var | ilk uygun sırası | uygun(2)/10 | ≥1 puanlı/10 | nDCG@10 | hedef ilk-10 / ilk-50 | boş")
    for key in sorted(agg, key=lambda k: (k[1], k[0])):
        a = agg[key]
        n = len(a["var"])
        firsts = [x for x in a["ilk"] if x]
        print(f"{key[1]:<12}{key[0]:<17} n={n:<3} var={sum(a['var'])}/{n} ilk={sum(firsts)/len(firsts) if firsts else float('nan'):.1f} "
              f"iki={sum(a['iki'])/n:.1f} bir+={sum(a['bir'])/n:.1f} ndcg={sum(a['ndcg'])/n:.2f} "
              f"hedef={sum(a['hedef10'])}/{sum(a['hedef50'])} bos={sum(a['bos'])}")


main()
