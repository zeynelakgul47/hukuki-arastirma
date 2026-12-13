"""Ek 3: hüküm kurallarının kapsam ve 300 kararlık elle doğrulama tablosu (yalnız mode=ro; GPU yok).

  python -I scripts/olcum_hukum.py ornek    # kademe kuyruğundan 6000 rastgele karar + AYM norm → data/olcum-hukum/ornek.json (son 2500 karakter)
  python -I scripts/olcum_hukum.py kapsam   # tür başına kural kapsamı ve sınıf dağılımı
  python -I scripts/olcum_hukum.py tablo    # tabakalı 300 karar → data/olcum-hukum/tablo-kontrol.csv ve .md (avukat gözden geçirir)
"""
import csv
import json
import random
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hukuki_mcp.hukum import TAIL, hukum  # noqa: E402

OUT = ROOT / "data" / "olcum-hukum"
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def con():
    c = sqlite3.connect(f"file:{(ROOT / 'data' / 'arsiv-index.sqlite').as_posix()}?mode=ro", uri=True, timeout=60)
    c.execute("PRAGMA query_only=ON")
    return c


def tur_of(source: str, court: str) -> str:
    c = (court or "").lower().replace("i̇", "i")
    if source == "yargitay":
        return "yargitay_kurul" if "kurul" in c else "yargitay_daire"
    if source == "danistay":
        return "danistay_kurul" if "kurul" in c else "danistay_daire"
    if source == "emsal":
        return "bam_daire" if "bölge adliye" in c or "bolge adliye" in c else "ilk_derece"
    return source


def ornek() -> None:
    rows = np.load(ROOT / "data" / "semantic" / "chunk-queue.npz")["rowid"]
    rnd = random.Random(20261116)
    samp = [int(x) for x in rnd.sample(list(rows), 9000)]
    c = con()
    out = []
    for s in range(0, len(samp), 500):
        part = samp[s:s + 500]
        for r in c.execute(f"SELECT rowid,id,source,court,karar_tarihi,length(text),substr(text,-{TAIL}) FROM docs WHERE rowid IN ({','.join('?' * len(part))})", part):
            out.append(r)
    # AYM norm: tarih aralığıyla rastgele (docs_date indeksi)
    for _ in range(200):
        y = rnd.randint(2000, 2025)
        for r in c.execute(f"SELECT rowid,id,source,court,karar_tarihi,length(text),substr(text,-{TAIL}) FROM docs WHERE source='aym_norm' AND karar_tarihi BETWEEN ? AND ? LIMIT 2", (f"{y}-01-01", f"{y}-12-31")):
            out.append(r)
    seen, uniq = set(), []
    for r in out:
        if r[0] not in seen:
            seen.add(r[0])
            uniq.append(r)
    json.dump(uniq, open(OUT / "ornek.json", "w", encoding="utf-8"), ensure_ascii=False)
    print(len(uniq), Counter(r[2] for r in uniq))


def load():
    return json.load(open(OUT / "ornek.json", encoding="utf-8"))


def run(r):
    rowid, did, source, court, tarih, n, tail = r
    return hukum(tail if n <= len(tail) else ("x" * (n - len(tail)) + tail), court=court, source=r[2])


def kapsam() -> None:
    by = defaultdict(lambda: [0, 0, Counter()])
    for r in load():
        t = tur_of(r[2], r[3])
        h = run(r)
        by[t][0] += 1
        if h:
            by[t][1] += 1
            by[t][2][h["sinif"]] += 1
    for t, (n, k, cnt) in sorted(by.items()):
        print(f"{t:16} n={n:5} sinifli={k:5} ({100 * k / n:.0f}%)  {dict(cnt.most_common())}")


def tablo() -> None:
    rnd = random.Random(20261117)
    groups = defaultdict(list)
    for r in load():
        h = run(r)
        if h:
            groups[tur_of(r[2], r[3])].append((r, h))
    kota = {"yargitay_daire": 80, "yargitay_kurul": 25, "danistay_daire": 45, "danistay_kurul": 20, "bam_daire": 40,
            "ilk_derece": 40, "aym_bb": 25, "aym_norm": 25}
    chosen = []
    for t, n in kota.items():
        g = groups.get(t, [])
        # sınıf çeşitliliği: sınıflara dönüşümlü dağıt
        bycls = defaultdict(list)
        for x in g:
            bycls[x[1]["sinif"]].append(x)
        for v in bycls.values():
            rnd.shuffle(v)
        picked = []
        while len(picked) < min(n, len(g)):
            for k in sorted(bycls):
                if bycls[k] and len(picked) < min(n, len(g)):
                    picked.append(bycls[k].pop())
        chosen += [(t, *p) for p in picked]
    with open(OUT / "tablo-kontrol.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["no", "tür", "karar", "daire", "tarih", "sınıf", "oy", "pasaj", "AVUKAT: doğru mu? (E/H)", "not"])
        for i, (t, r, h) in enumerate(chosen, 1):
            w.writerow([i, t, r[1], r[3], r[4], h["sinif"], h.get("oy", ""), h["pasaj"].replace("\n", " ")[-1400:], "", ""])
    with open(OUT / "tablo-kontrol.md", "w", encoding="utf-8") as f:
        f.write("# Hüküm sınıfı kontrol tablosu (300 karar)\n\nHer satırda: sistemin çıkardığı hüküm pasajı ve verdiği sınıf. "
                "Sınıf pasajdaki açık fiile uyuyor mu? (E/H)\n\n")
        for i, (t, r, h) in enumerate(chosen, 1):
            f.write(f"### {i}. {r[3]} — {r[4]} — `{r[1]}`\n**Sınıf: `{h['sinif']}`** {('· ' + h['oy']) if h.get('oy') else ''}\n\n> {h["pasaj"].replace(chr(10), " ")[-1400:]}\n\nDoğru mu: ☐ E ☐ H\n\n")
    print(len(chosen), Counter(c[0] for c in chosen))


if __name__ == "__main__":
    {"ornek": ornek, "kapsam": kapsam, "tablo": tablo}[sys.argv[1]]()
