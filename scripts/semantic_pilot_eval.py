"""Pilot: aday gömme modellerini hız, GPU sıcaklığı ve isabet (ilk-1/ilk-10/MRR, FTS karşılaştırması) açısından ölçer.

Çalıştırma (.venv-embed ile): python scripts/semantic_pilot_eval.py <model> [<model> ...]
Girdi: data/semantic-pilot/sample.jsonl + questions.json. Çıktı: data/semantic-pilot/result-<model>.json
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "data" / "semantic-pilot"
TEMP_LIMIT = 83


def gpu_state() -> tuple[int, int]:
    out = subprocess.run(
        ["nvidia-smi", "--query-gpu=temperature.gpu,memory.used", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, check=True,
    ).stdout.split(",")
    return int(out[0]), int(out[1])


class GpuWatch(threading.Thread):
    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.peak_temp = 0
        self.peak_mem = 0
        self.stop = False

    def run(self) -> None:
        while not self.stop:
            try:
                temp, mem = gpu_state()
                self.peak_temp = max(self.peak_temp, temp)
                self.peak_mem = max(self.peak_mem, mem)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2)


def cool_down() -> None:
    while gpu_state()[0] >= TEMP_LIMIT:
        time.sleep(10)


def fts_ranks(rows, questions):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE VIRTUAL TABLE t USING fts5(body, tokenize='unicode61 remove_diacritics 0')")
    con.executemany("INSERT INTO t(rowid, body) VALUES (?, ?)", [(i, r["text"]) for i, r in enumerate(rows)])
    ranks, all_hits = [], []
    for q in questions:
        words = [w for w in re.findall(r"\w+", q["q"].lower()) if len(w) >= 4]
        query = " OR ".join(f'"{w}"' for w in words)
        hits = [r[0] for r in con.execute("SELECT rowid FROM t WHERE t MATCH ? ORDER BY bm25(t) LIMIT 100", (query,))]
        target = next(i for i, r in enumerate(rows) if r["rowid"] == q["rowid"])
        ranks.append(hits.index(target) + 1 if target in hits else 999)
        all_hits.append(hits)
    return ranks, all_hits


def rrf_rank(fts_hits, scores, target, k=60, depth=100):
    """FTS ve anlamsal ilk `depth` listesini RRF ile birleştirir; hedefin sırası."""
    fused: dict[int, float] = {}
    for position, doc in enumerate(fts_hits[:depth]):
        fused[doc] = fused.get(doc, 0) + 1 / (k + position + 1)
    for position, doc in enumerate(np.argsort(-scores)[:depth]):
        fused[int(doc)] = fused.get(int(doc), 0) + 1 / (k + position + 1)
    order = sorted(fused, key=fused.get, reverse=True)
    return order.index(target) + 1 if target in order else 999


def summarize(ranks):
    n = len(ranks)
    return {"ilk1": sum(r <= 1 for r in ranks) / n, "ilk10": sum(r <= 10 for r in ranks) / n,
            "mrr": sum(1 / r for r in ranks) / n, "ranks": ranks}


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    import torch
    from sentence_transformers import SentenceTransformer

    rows = [json.loads(line) for line in (PILOT / "sample.jsonl").open(encoding="utf-8")]
    questions = json.loads((PILOT / "questions.json").read_text(encoding="utf-8"))
    index_of = {r["rowid"]: i for i, r in enumerate(rows)}
    assert all(q["rowid"] in index_of for q in questions), "soru hedefi örnekte yok"
    fts_r, fts_hits = fts_ranks(rows, questions)
    fts = summarize(fts_r)
    print("FTS (kelime, bm25):", {k: v for k, v in fts.items() if k != "ranks"}, flush=True)

    for spec in sys.argv[1:]:
        # "model" ya da "model@skipN": N karakter üst bilgiyi atlayarak gövdeyi gömer
        name, _, skip = spec.partition("@skip")
        skip_chars = int(skip) if skip else 0
        e5 = "e5" in name.lower()
        q_prefix, p_prefix = ("query: ", "passage: ") if e5 else ("", "")
        cool_down()
        model = SentenceTransformer(name, device="cuda")
        model.half()
        model.max_seq_length = 512
        texts = [f"{p_prefix}{r['court']}\n{r['text'][skip_chars:]}" for r in rows]
        watch = GpuWatch()
        watch.start()
        torch.cuda.reset_peak_memory_stats()
        started = time.time()
        vectors = []
        batch = 256
        for start in range(0, len(texts), batch):
            cool_down()
            vectors.append(model.encode(texts[start:start + batch], batch_size=64, normalize_embeddings=True,
                                        convert_to_numpy=True, show_progress_bar=False))
        elapsed = time.time() - started
        watch.stop = True
        matrix = np.vstack(vectors).astype(np.float32)
        qv = model.encode([f"{q_prefix}{q['q']}" for q in questions], normalize_embeddings=True, convert_to_numpy=True)
        ranks, hybrid_ranks = [], []
        for vec, q, hits in zip(qv, questions, fts_hits):
            scores = matrix @ vec
            target = index_of[q["rowid"]]
            ranks.append(int((scores > scores[target]).sum()) + 1)
            hybrid_ranks.append(rrf_rank(hits, scores, target))
        # 1 bit nicemleme kaybı: ikili tarama + tam puanla yeniden sıralama (üst 2000 aday) ile aynı sıra korunuyor mu
        bits = matrix > 0
        bin_ranks = []
        for vec, q in zip(qv, questions):
            hamming = (bits != (vec > 0)).sum(axis=1)
            cand = np.argsort(hamming)[:200]  # örnek 10k: 11M için ~2000'in oransal karşılığı
            rescored = matrix[cand] @ vec
            target = index_of[q["rowid"]]
            bin_ranks.append(int((rescored > (matrix[target] @ vec)).sum()) + 1 if target in cand else 999)
        result = {
            "model": name, "dim": int(matrix.shape[1]), "docs": len(rows), "seconds": round(elapsed, 1),
            "docs_per_s": round(len(rows) / elapsed, 1),
            "tam_koşu_saat_11.1M": round(11_100_000 / (len(rows) / elapsed) / 3600, 1),
            "gpu_peak_temp_c": watch.peak_temp, "gpu_peak_mem_mib": watch.peak_mem,
            "vram_torch_peak_mib": int(torch.cuda.max_memory_allocated() / 2**20),
            "anlamsal": summarize(ranks), "karma_rrf": summarize(hybrid_ranks), "anlamsal_ikili_yeniden_sira": summarize(bin_ranks), "fts": fts,
            "vps_disk_gb_11.1M": round(11_100_000 * (matrix.shape[1] + matrix.shape[1] / 8) / 1e9, 1),
        }
        out = PILOT / f"result-{spec.split('/')[-1].replace('@', '-')}.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({k: v for k, v in result.items() if k not in ("fts",)}, ensure_ascii=False), flush=True)
        del model
        torch.cuda.empty_cache()


if __name__ == "__main__":
    main()
