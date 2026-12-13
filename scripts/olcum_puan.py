"""Alaka puanlarından ölçüler (salt okunur): yöntem x tür için ilk-10 kalitesi.

  python -I scripts/olcum_puan.py
Girdi: sonuc-yerel.json, puanlama/havuz-eslesme.json, puanlama/puan-grup-{1,2,3}.json
Ölçüler (ilk 10): en az bir uygun (2 veya hedef) var mı; ilk uygun sonucun sırası; uygun(2) sayısı; uygun+kısmen(≥1) sayısı; nDCG@10.
Hedef karar kendisi 2 puanlı sayılır. Puanlanmamış sonuç (havuz dışı) olmamalı: ilk-10 havuza girdi.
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
TOP = 10


def load_grades() -> tuple[dict[tuple[int, str], int], set[tuple[int, str]]]:
    mapping = json.loads((DIR / "puanlama" / "havuz-eslesme.json").read_text(encoding="utf-8"))
    by_key = {}  # (konu, k) -> id
    for key, v in mapping.items():
        did, k = key.split(":")
        by_key[(int(did), k)] = v["id"]
    grades: dict[tuple[int, str], int] = {}
    border: set[tuple[int, str]] = set()
    for g in (1, 2, 3):
        path = DIR / "puanlama" / f"puan-grup-{g}.json"
        if not path.exists():
            continue
        for did, body in json.loads(path.read_text(encoding="utf-8")).items():
            for k, p in body["puan"].items():
                doc = by_key.get((int(did), k))
                if doc:
                    grades[(int(did), doc)] = int(p)
            for k in body.get("sinirda", []):
                doc = by_key.get((int(did), str(k)))
                if doc:
                    border.add((int(did), doc))
    return grades, border


def ndcg(gains: list[int], ideal_pool: list[int]) -> float:
    def dcg(xs):
        return sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(xs[:TOP]))
    ideal = dcg(sorted(ideal_pool, reverse=True))
    return dcg(gains) / ideal if ideal else 0.0


def main() -> None:
    grades, border = load_grades()
    rows = json.loads((DIR / "sonuc-yerel.json").read_text(encoding="utf-8"))["sonuclar"]
    missing = 0
    agg = defaultdict(lambda: defaultdict(list))
    per_doc = defaultdict(lambda: defaultdict(list))
    detail = []
    for r in rows:
        did, target = r["did"], r["hedef"]
        pool_ids = {d for (k, d) in grades if k == did}
        ideal = [grades[(did, d)] for d in pool_ids] + [2]  # hedef kendisi de uygun
        for s in r["sonuclar"]:
            gains = []
            for row in s.get("ilk20", [])[:TOP]:
                if row["id"] == target:
                    gains.append(2)
                elif (did, row["id"]) in grades:
                    gains.append(grades[(did, row["id"])])
                else:
                    gains.append(0)
                    missing += 1
            first = next((i for i, g in enumerate(gains, 1) if g == 2), None)
            key = (s["yontem"], r["tur"])
            a = agg[key]
            a["var"].append(1 if first else 0)
            a["ilk"].append(first or 0)
            a["iki"].append(sum(g == 2 for g in gains))
            a["bir"].append(sum(g >= 1 for g in gains))
            a["ndcg"].append(ndcg(gains, ideal))
            per_doc[r["did"]][key].append(sum(g == 2 for g in gains))
            detail.append({"did": did, "tur": r["tur"], "yontem": s["yontem"], "gains": gains, "ilk_uygun": first})
    print(f"havuz dışı (puansız) sonuç sayısı: {missing}  | sınırda işaretli aday: {len(border)}")
    print("\nyöntem / tür | n | ≥1 uygun(2) var | ilk uygun sırası(ort.) | uygun(2)/10 | ≥1 puanlı/10 | nDCG@10")
    for key in sorted(agg):
        a = agg[key]
        n = len(a["var"])
        firsts = [x for x in a["ilk"] if x]
        print(f"{key[0]:<9}{key[1]:<7} n={n:<3} var={sum(a['var'])}/{n} "
              f"ilk={sum(firsts)/len(firsts) if firsts else float('nan'):.1f} "
              f"iki={sum(a['iki'])/n:.1f} bir+={sum(a['bir'])/n:.1f} ndcg={sum(a['ndcg'])/n:.2f}")
    print("\nKonu bazında anlamsal-mesele uygun(2)/10:")
    for did in sorted(per_doc):
        cells = {f"{k[0]}-{k[1]}": v[0] for k, v in per_doc[did].items()}
        print(f"  {did}: {cells}")
    (DIR / "sonuc-puanli.json").write_text(json.dumps(detail, ensure_ascii=False, indent=1), encoding="utf-8")


main()
