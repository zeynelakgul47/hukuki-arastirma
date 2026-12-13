"""Adil test: her yöntemin ilk 10 sonucunu toplar (havuzlama); konu uygunluğu elle işaretlenir.

Çalıştırma (.venv-embed ile): python -I scripts/semantic_fair_eval.py embed <model> [<model> ...]   # vektörleri önbelleğe alır
                              python -I scripts/semantic_fair_eval.py pool                           # ilk-10 havuzunu yazar
Girdi: data/semantic-pilot/sample.jsonl + questions-fair.json (soru metni listesi).
Çıktı: vec-<ad>.npy (önbellek), fair-pool.json (soru başına benzersiz aday + hangi yöntem getirdi).
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "data" / "semantic-pilot"
TOP = 10

# ad -> (soru öneki, belge öneki, dtype)
SPECS = {
    "google/embeddinggemma-300m": ("task: search result | query: ", "title: none | text: ", "bf16"),
    "newmindai/Mursit-Base-TR-Retrieval": ("", "", "fp16"),
    "BAAI/bge-m3": ("", "", "fp16"),
}


def slug(name: str) -> str:
    return name.split("/")[-1]


def load_rows():
    return [json.loads(line) for line in (PILOT / "sample.jsonl").open(encoding="utf-8")]


def embed(names: list[str]) -> None:
    import torch
    from sentence_transformers import SentenceTransformer

    rows = load_rows()
    questions = json.loads((PILOT / "questions-fair.json").read_text(encoding="utf-8"))
    for spec in names:
        name, _, variant = spec.partition("@")  # "@ht": ilk 376 + son 128 jeton
        q_prefix, p_prefix, dtype = SPECS[name]
        model = SentenceTransformer(name, device="cuda")
        model.to(torch.bfloat16 if dtype == "bf16" else torch.float16)
        model.max_seq_length = 512
        texts = [f"{p_prefix}{r['court']}\n{r['text']}" for r in rows]
        if variant == "ht":
            tok = model.tokenizer
            all_ids = tok(texts, add_special_tokens=False)["input_ids"]
            texts = [tok.decode(ids[:376] + ids[-128:], skip_special_tokens=True) if len(ids) > 504 else t
                     for ids, t in zip(all_ids, texts)]
        started = time.time()
        docs = model.encode(texts, batch_size=64, normalize_embeddings=True, convert_to_numpy=True,
                            show_progress_bar=False).astype(np.float32)
        elapsed = time.time() - started
        qv = model.encode([q_prefix + q for q in questions], normalize_embeddings=True,
                          convert_to_numpy=True).astype(np.float32)
        assert np.isfinite(docs).all() and np.isfinite(qv).all(), "NaN/Inf"
        tag = slug(name) + (f"-{variant}" if variant else "")
        np.save(PILOT / f"vec-{tag}.npy", docs)
        np.save(PILOT / f"qvec-{tag}.npy", qv)
        print(name, docs.shape, f"{elapsed:.0f} sn, {len(rows) / elapsed:.1f} belge/sn", flush=True)
        del model
        torch.cuda.empty_cache()


def truncate(matrix: np.ndarray, dim: int) -> np.ndarray:
    cut = matrix[:, :dim]
    return cut / np.linalg.norm(cut, axis=1, keepdims=True)


def fts_hits(rows, questions):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE VIRTUAL TABLE t USING fts5(body, tokenize='unicode61 remove_diacritics 0')")
    con.executemany("INSERT INTO t(rowid, body) VALUES (?, ?)", [(i, r["text"]) for i, r in enumerate(rows)])
    out = []
    for q in questions:
        words = [w for w in re.findall(r"\w+", q.lower()) if len(w) >= 4]
        query = " OR ".join(f'"{w}"' for w in words)
        out.append([r[0] for r in con.execute("SELECT rowid FROM t WHERE t MATCH ? ORDER BY bm25(t) LIMIT 100", (query,))])
    return out


def rrf(fts_list, sem_list, k=60):
    fused: dict[int, float] = {}
    for lst in (fts_list, sem_list):
        for pos, doc in enumerate(lst):
            fused[doc] = fused.get(doc, 0) + 1 / (k + pos + 1)
    return sorted(fused, key=fused.get, reverse=True)


def pool() -> None:
    rows = load_rows()
    questions = json.loads((PILOT / "questions-fair.json").read_text(encoding="utf-8"))
    fts = fts_hits(rows, questions)
    methods: dict[str, list[list[int]]] = {"kelime(FTS)": [h[:TOP] for h in fts]}
    best = {}
    for name, suffix in [(n, s) for n in SPECS for s in ("", "-ht")]:
        tag = slug(name) + suffix
        dpath, qpath = PILOT / f"vec-{tag}.npy", PILOT / f"qvec-{tag}.npy"
        if not dpath.exists():
            continue
        docs, qv = np.load(dpath), np.load(qpath)
        variants = {tag: (docs, qv)}
        if "gemma" in name and not suffix:
            variants[tag + "-256"] = (truncate(docs, 256), truncate(qv, 256))
        for label, (d, q) in variants.items():
            full = [list(np.argsort(-(d @ v))[:100]) for v in q]
            methods[label] = [[int(x) for x in lst[:TOP]] for lst in full]
            best[label] = full
    if "embeddinggemma-300m" in best:
        methods["karma(FTS+gemma)"] = [rrf(f, s)[:TOP] for f, s in zip(fts, best["embeddinggemma-300m"])]
    result = []
    for qi, q in enumerate(questions):
        cands: dict[int, list[str]] = {}
        for label, lists in methods.items():
            for rank, doc in enumerate(lists[qi], 1):
                cands.setdefault(int(doc), []).append(f"{label}#{rank}")
        result.append({"soru": q, "adaylar": [
            {"i": d, "rowid": rows[d]["rowid"], "daire": rows[d]["court"], "yontemler": ms,
             "metin": re.sub(r"\s+", " ", rows[d]["text"])[:600]} for d, ms in cands.items()]})
    (PILOT / "fair-pool.json").write_text(json.dumps({"yontemler": list(methods), "sorular": result},
                                                      ensure_ascii=False, indent=1), encoding="utf-8")
    print("yöntemler:", list(methods), "| aday sayısı:", sum(len(r["adaylar"]) for r in result))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    cmd = sys.argv[1]
    embed(sys.argv[2:]) if cmd == "embed" else pool()
