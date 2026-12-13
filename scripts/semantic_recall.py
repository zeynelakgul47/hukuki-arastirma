"""Gerçek `SemanticIndex.search` iki aşamalı yolu (ilk-256 kaba tarama + tam puan) kesin sıralamayı ne oranda yakalıyor + süre.

data/semantic-serve üzerinde, 30 gerçek soru vektörüyle (bf16). N büyüdükçe yeniden ölç.
(.venv-embed ile) python -I scripts/semantic_recall.py
"""

import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import hukuki_mcp.semantic as sem  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
index = sem.SemanticIndex(ROOT / "data" / "semantic-serve")
state = index.state()
n = sum(s.rows for s in state.segments)
questions = np.load(ROOT / "data" / "semantic-pilot" / "qvec-embeddinggemma-300m-ht.npy")
sem.DIRECT_LIMIT = 10**12
t0 = time.time()
exact = [[h["id"] for h in index.search(q, top=50)] for q in questions]
t_exact = (time.time() - t0) / len(questions)
print(f"N={n} | kesin (tüm satırlar 768-d): {t_exact:.2f} sn/sorgu")
sem.DIRECT_LIMIT = 0
for fraction in (0.05,):
    sem.CAND_FRACTION = fraction
    t0 = time.time()
    approx = [[h["id"] for h in index.search(q, top=50)] for q in questions]
    t_two = (time.time() - t0) / len(questions)
    r10 = np.mean([len(set(a[:10]) & set(e[:10])) / 10 for a, e in zip(approx, exact)])
    r50 = np.mean([len(set(a) & set(e)) / 50 for a, e in zip(approx, exact)])
    k = min(max(int(n * fraction), sem.CAND_MIN), sem.CAND_MAX)
    print(f"kaba %{fraction * 100:.1f} (aday {k}): ilk-10 {r10:.3f} ilk-50 {r50:.3f} | {t_two:.2f} sn/sorgu")
