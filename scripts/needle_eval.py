"""İğne testi 2/3: baş+son vektör (canlıdaki) ile tam metin parçalı vektörü karşılaştırır.

Çalıştırma (.venv-embed ile):
    python -I scripts/needle_eval.py embed   # havuz kararlarını 480 jetonluk parçalar halinde vektörler (GPU)
    python -I scripts/needle_eval.py eval    # soruları kodlar, sıraları ölçer -> data/needle/sonuc.json
Girdi: data/needle/pool_ids.npy, targets.json, questions-*.json (needle_sample.py + soru üretimi).
Ölçü: hedef kararın sırası (1 = en üstte). Havuz içinde: baş+son | parçalı (en iyi parça) | ikisinin en iyisi;
ayrıca baş+son'un tüm 3M dizindeki sırası (canlıdaki gerçek durum). "Eş" isabet: hedefin pasajındaki
8 sözcüklük bir diziyi aynen içeren başka karar (kalıp/tekrar kararlar) da isabet sayılır.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from embed_archive import D_PREFIX, Q_PREFIX, encode, load_model  # noqa: E402

ARCHIVE = ROOT / "data" / "arsiv-index.sqlite"
SERVE = ROOT / "data" / "semantic-serve"
OUT = ROOT / "data" / "needle"
CHUNK, STRIDE = 480, 416  # 64 jeton örtüşme: pasaj iki parçanın sınırında bölünmesin
KS = (1, 10, 50)


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{ARCHIVE.as_posix()}?mode=ro", uri=True, timeout=60)
    con.execute("PRAGMA query_only=ON")
    return con


def fetch(con, ids: list[str]) -> dict[str, tuple[str, str]]:
    rows = {}
    for start in range(0, len(ids), 500):
        part = ids[start:start + 500]
        marks = ",".join("?" * len(part))
        for did, court, text in con.execute(f"SELECT id, court, text FROM docs WHERE id IN ({marks})", part):
            rows[did] = (court or "", text or "")
    return rows


def cmd_embed() -> None:
    pool = [str(x) for x in np.load(OUT / "pool_ids.npy")]
    rows = fetch(connect(), pool)
    model = load_model()
    tok = model.tokenizer
    owner, texts = [], []
    for k, did in enumerate(pool):
        court, text = rows[did]
        ids = tok(text, add_special_tokens=False)["input_ids"]
        for start in range(0, max(1, len(ids) - (CHUNK - STRIDE)), STRIDE):
            texts.append(f"{D_PREFIX}{court}\n{tok.decode(ids[start:start + CHUNK], skip_special_tokens=True)}")
            owner.append(k)
    print(f"{len(pool)} karar -> {len(texts)} parça", flush=True)
    started, vecs = time.time(), []
    order = np.argsort([len(t) for t in texts])  # benzer uzunlukları birlikte kodla (hız)
    for s in range(0, len(order), 4096):
        part = order[s:s + 4096]
        vecs.append((part, encode(model, [texts[i] for i in part])))
        done = s + len(part)
        print(f"  {done}/{len(texts)} parça, {done / (time.time() - started):.0f}/sn", flush=True)
    out = np.zeros((len(texts), 768), np.float16)
    for part, v in vecs:
        out[part] = v
    np.savez(OUT / "chunks.npz", vec=out, owner=np.array(owner, np.int32))
    print(f"bitti: {time.time() - started:.0f} sn", flush=True)


def load_headtail() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Canlı dizin: (id, head+tail int8 (N,768), ölçek)."""
    segs = sorted((SERVE / "segments").iterdir())
    ids = np.concatenate([np.load(p / "id.npy") for p in segs])
    vec = np.concatenate([np.concatenate([np.load(p / "head.npy"), np.load(p / "tail.npy")], axis=1) for p in segs])
    return ids, vec, np.load(SERVE / "scale.npy").astype(np.float32).reshape(-1)


def rank_of(scores: np.ndarray, target: int) -> int:
    return int((scores > scores[target]).sum()) + 1


def shingles(text: str, n: int = 8) -> set[str]:
    w = text.lower().split()
    return {" ".join(w[i:i + n]) for i in range(1, max(1, len(w) - n))}


def cmd_eval() -> None:
    targets = {t["n"]: t for t in json.loads((OUT / "targets.json").read_text(encoding="utf-8"))}
    questions = [q for p in sorted(OUT.glob("questions-*.json"))
                 for q in json.loads(p.read_text(encoding="utf-8")) if q.get("uygun") and q.get("soru")]
    pool = [str(x) for x in np.load(OUT / "pool_ids.npy")]
    where = {d: k for k, d in enumerate(pool)}
    z = np.load(OUT / "chunks.npz")
    cvec, owner = z["vec"].astype(np.float32), z["owner"]
    all_ids, hvec, scale = load_headtail()
    id_pos = {d: k for k, d in enumerate(all_ids.tolist())}
    pool_rows = np.array([id_pos[d] for d in pool])
    model = load_model()
    qv = encode(model, [Q_PREFIX + q["soru"] for q in questions])
    qs = qv * scale  # q·(v*scale) = (q*scale)·v
    # tüm 3M'de baş+son puanı (parçalar halinde)
    full = np.empty((len(questions), len(all_ids)), np.float32)
    for s in range(0, len(all_ids), 250_000):
        full[:, s:s + 250_000] = qs @ hvec[s:s + 250_000].astype(np.float32).T
    pool_ht = full[:, pool_rows]
    chunk_scores = qv @ cvec.T
    pool_ch = np.full((len(questions), len(pool)), -9.0, np.float32)
    for j in range(len(questions)):
        np.maximum.at(pool_ch[j], owner, chunk_scores[j])
    pool_best = np.maximum(pool_ht, pool_ch)
    con = connect()
    records = []
    for j, q in enumerate(questions):
        t = targets[q["n"]]
        k = where[t["id"]]
        rec = {"n": q["n"], "group": t["group"], "source": t["source"], "tokens": t["tokens"],
               "rank_ht_pool": rank_of(pool_ht[j], k), "rank_chunk_pool": rank_of(pool_ch[j], k),
               "rank_best_pool": rank_of(pool_best[j], k), "rank_ht_3m": rank_of(full[j], id_pos[t["id"]])}
        # eş isabet: ilk 10'da pasajdan 8 sözcüklük bir diziyi içeren başka karar
        sh = shingles(t["passage"])
        for name, sc in (("ht", pool_ht[j]), ("chunk", pool_ch[j]), ("best", pool_best[j])):
            top = np.argsort(-sc)[:10]
            others = [pool[i] for i in top if i != k]
            texts = fetch(con, others)
            rec[f"twin10_{name}"] = any(any(s in texts[d][1].lower() for s in sh) for d in others if d in texts)
        records.append(rec)
    (OUT / "sonuc.json").write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
    summarize(records)


def summarize(records: list[dict]) -> None:
    def line(label, recs):
        if not recs:
            return
        cells = [f"{label:22} n={len(recs):3}"]
        for name in ("ht_3m", "ht_pool", "chunk_pool", "best_pool"):
            vals = np.array([r[f"rank_{name}"] for r in recs])
            cells.append(f"{name}: " + " ".join(f"@{k}={np.mean(vals <= k):.2f}" for k in KS)
                         + f" mrr={np.mean(1 / vals):.2f}")
        print(" | ".join(cells))
    for group in ("orta", "bas"):
        recs = [r for r in records if r["group"] == group]
        line(group, recs)
        for src in sorted({r["source"] for r in recs}):
            line(f"  {group}/{src}", [r for r in recs if r["source"] == src])
    for name in ("ht", "chunk", "best"):
        print(f"eş isabet ilk-10 ({name}):", sum(r[f"twin10_{name}"] for r in records))


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "embed":
        cmd_embed()
    elif cmd == "eval":
        cmd_eval()
    elif cmd == "summary":
        summarize(json.loads((OUT / "sonuc.json").read_text(encoding="utf-8")))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
