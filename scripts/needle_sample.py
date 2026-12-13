"""İğne testi 1/3: havuz ve hedef pasajlar (yalnız okuma; arşive `mode=ro`).

Çalıştırma (.venv-embed ile): python -I scripts/needle_sample.py [--pool 20000] [--mid 300] [--head 100]
Havuz: canlı anlamsal dizindeki 3M karardan rastgele N karar (seed sabit).
Hedef: havuzdan uzun kararlar (gövde > HEAD+TAIL+600 jeton). "orta" grubunda pasaj, dizinin hiç görmediği
bölgeden (ilk 376 / son 128 jeton dışı) alınır; "bas" (kontrol) grubunda dizinin gördüğü baş bölgeden.
Çıktı: data/needle/pool_ids.npy, targets.json, batch-*.json (soru üretimi için).
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "data" / "arsiv-index.sqlite"
SEGMENTS = ROOT / "data" / "semantic-serve" / "segments"
OUT = ROOT / "data" / "needle"
HEAD, TAIL, WINDOW, MARGIN = 376, 128, 140, 40
SEED = 20261029


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{ARCHIVE.as_posix()}?mode=ro", uri=True, timeout=60)
    con.execute("PRAGMA query_only=ON")
    return con


def fetch(con, ids: list[str]) -> dict[str, tuple]:
    rows = {}
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        marks = ",".join("?" * len(part))
        for did, court, text, src, day in con.execute(
                f"SELECT id, court, text, source, karar_tarihi FROM docs WHERE id IN ({marks})", part):
            rows[did] = (court or "", text or "", src, day or "")
    return rows


def window(tok, ids: list[int], lo: int, hi: int, rng: random.Random) -> str:
    start = rng.randint(lo, max(lo, hi - WINDOW))
    text = tok.decode(ids[start:start + WINDOW], skip_special_tokens=True)
    words = text.split()
    return " ".join(words[1:-1])  # yarım kalmış ilk/son sözcüğü at


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", type=int, default=20_000)
    ap.add_argument("--mid", type=int, default=300)
    ap.add_argument("--head", type=int, default=100)
    ap.add_argument("--batch", type=int, default=100)
    args = ap.parse_args()
    from transformers import AutoTokenizer
    tok = AutoTokenizer.from_pretrained("google/embeddinggemma-300m")
    rng = random.Random(SEED)
    all_ids = np.concatenate([np.load(p / "id.npy") for p in sorted(SEGMENTS.iterdir())])
    pick = np.random.default_rng(SEED).choice(len(all_ids), args.pool, replace=False)
    pool = [str(x) for x in all_ids[np.sort(pick)]]
    con = connect()
    rows = fetch(con, pool)
    pool = [i for i in pool if i in rows]
    OUT.mkdir(parents=True, exist_ok=True)
    np.save(OUT / "pool_ids.npy", np.array(pool))
    order = pool[:]
    rng.shuffle(order)
    targets, need = [], {"orta": args.mid, "bas": args.head}
    long_docs = 0
    for did in order:
        court, text, src, day = rows[did]
        ids = tok(f"{court}\n{text}", add_special_tokens=False)["input_ids"]
        if len(ids) <= HEAD + TAIL + 600:
            continue
        long_docs += 1
        group = "orta" if need["orta"] else "bas" if need["bas"] else None
        if group is None:
            continue
        if group == "orta":
            passage = window(tok, ids, HEAD + MARGIN, len(ids) - TAIL - MARGIN, rng)
        else:
            passage = window(tok, ids, 40, HEAD - 10, rng)
        need[group] -= 1
        targets.append({"n": len(targets), "id": did, "group": group, "source": src, "court": court,
                        "karar_tarihi": day, "tokens": len(ids), "passage": passage})
    (OUT / "targets.json").write_text(json.dumps(targets, ensure_ascii=False, indent=1), encoding="utf-8")
    for k in range(0, len(targets), args.batch):
        part = [{"n": t["n"], "court": t["court"], "passage": t["passage"]} for t in targets[k:k + args.batch]]
        (OUT / f"batch-{k // args.batch}.json").write_text(json.dumps(part, ensure_ascii=False, indent=1),
                                                          encoding="utf-8")
    print(json.dumps({"pool": len(pool), "targets": len(targets), "long_seen": long_docs,
                      "sources": {s: sum(t["source"] == s for t in targets) for s in {t["source"] for t in targets}}},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
