"""Kalite nöbetçisi için sabit altın soruları üretir: hukuki_mcp/kalite_sorulari.json (Ek 6).

  python -I scripts/kalite_sorulari_uret.py 0.4.34      # data/olcum-ictihat/sonuc-oto-0.4.34.json tabanından

Seçim: 10 kelime + 10 anlamsal + 10 karma (tabanda hedef ilk-10'da olan; HGK/CGK ve yıllara yayılmış, sabit tohum) +
5 künye + 5 mevzuat. Anlamsal/karma yalnız hedefi anlamsal dizinde olan sorulardan. Kelime soruları için asıl güven
ölçütü atıflı alt kümedir; burada amaç gerileme yakalamaktır (tabanda iyi olan bir sorunun düşmesi).
"""

import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "hukuki_mcp" / "kalite_sorulari.json"
DIR = ROOT / "data" / "olcum-ictihat"
SEED = 20261116
# 16.11.2026: HMK (6100), CMK (5271), İİK (2004) başlık aramasında ilk sayfada çıkmıyor (tebliğ/tarifeler önde) → kalite
# nöbetçisine alınmadı (kalıcı alarm olurdu); eksik olarak raporlandı. Yalnız ilk sonuçta çıkanlar kaldı.
MEVZUAT = [("Türk Borçlar Kanunu", "6098"), ("Türk Ceza Kanunu", "5237")]


def pick(rows, n, rnd):
    """HGK/CGK dengeli, yıllara yayılmış n satır."""
    groups = {}
    for r in rows:
        groups.setdefault((r["kind"], r["tarih"][:4]), []).append(r)
    for g in groups.values():
        rnd.shuffle(g)
    keys = sorted(groups)
    rnd.shuffle(keys)
    chosen = []
    while len(chosen) < n and any(groups[k] for k in keys):
        for k in keys:
            if groups[k] and len(chosen) < n:
                chosen.append(groups[k].pop())
    return sorted(chosen, key=lambda r: r["n"])


def main(tag: str) -> None:
    sorular = {q["n"]: q for q in json.loads((DIR / "oto-sorular.json").read_text(encoding="utf-8"))}
    sonuc = json.loads((DIR / f"sonuc-oto-{tag}.json").read_text(encoding="utf-8"))["sonuclar"]
    rnd = random.Random(SEED)
    items, used = [], set()
    plan = (("kelime", False), ("anlamsal", True), ("karma", True))
    for tur, needs_sem in plan:
        pool = [r for r in sonuc if r["id"] not in used and (not needs_sem or r["anlamsal_dizinde"])
                and r["yontemler"][tur]["sira"] and r["yontemler"][tur]["sira"] <= 10 and not r["yontemler"][tur]["hata"]
                and (tur == "anlamsal" or len(r["kelimeler"]) >= 2)]
        for r in pick(pool, 10, rnd):
            q = sorular[r["n"]]
            used.add(r["id"])
            item = {"ad": f"{tur}-{len(items) + 1:02d}", "tur": tur, "hedef": r["id"], "taban": r["yontemler"][tur]["sira"]}
            if tur != "anlamsal":
                item["kelimeler"] = r["kelimeler"]
            if tur != "kelime":
                item["soru"] = q["soru"]
            items.append(item)
    kunye_pool = [r for r in sonuc if r["id"] not in used and sorular[r["n"]]["esas_no"] not in ("-", "")]
    for i, r in enumerate(pick(kunye_pool, 5, rnd), 1):
        q = sorular[r["n"]]
        used.add(r["id"])
        items.append({"ad": f"kunye-{i:02d}", "tur": "kunye", "hedef": r["id"], "esas_no": q["esas_no"],
                      "karar_no": q["karar_no"], "source": "yargitay"})
    for i, (phrase, no) in enumerate(MEVZUAT, 1):
        items.append({"ad": f"mevzuat-{i:02d}", "tur": "mevzuat", "phrase": phrase, "hedef": no})
    OUT.write_text(json.dumps({"surum_taban": tag, "not": "Hedefler mahkemenin kendi uyuşmazlık cümlesinden; model puanı yok.",
                               "sorular": items}, ensure_ascii=False, indent=1), encoding="utf-8")
    from collections import Counter
    print("yazıldı:", OUT, dict(Counter(x["tur"] for x in items)))


if __name__ == "__main__":
    main(sys.argv[1])
