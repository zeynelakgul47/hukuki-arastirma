"""Sunucu sorgu kodlayıcısı (hukuki_mcp.semantic.QueryEncoder: tokenizers + ONNX fp32) ile dizüstü bf16 sorgu vektörlerinin uyumu.

Model dizinini (data/models/embeddinggemma: model.onnx, model.onnx_data, tokenizer.json) HF önbelleğinden kurar.
Çalıştırma (.venv-embed): python -I scripts/semantic_encoder_check.py
"""

import json
import shutil
import sys
import time
from pathlib import Path

import numpy as np
from huggingface_hub import hf_hub_download

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hukuki_mcp.semantic import QueryEncoder  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
REPO = "onnx-community/embeddinggemma-300m-ONNX"
target = ROOT / "data" / "models" / "embeddinggemma"
target.mkdir(parents=True, exist_ok=True)
for remote, name in (("onnx/model.onnx", "model.onnx"), ("onnx/model.onnx_data", "model.onnx_data"),
                     ("tokenizer.json", "tokenizer.json")):
    if not (target / name).exists():
        shutil.copyfile(hf_hub_download(REPO, remote), target / name)

PILOT = ROOT / "data" / "semantic-pilot"
questions = json.loads((PILOT / "questions-fair.json").read_text(encoding="utf-8"))
reference = np.load(PILOT / "qvec-embeddinggemma-300m-ht.npy")  # bf16, ön ekli, normalize
encoder = QueryEncoder(target, "task: search result | query: ", threads=2)
encoder.encode("ısınma")
started = time.time()
vectors = np.array([encoder.encode(q) for q in questions])
per = (time.time() - started) / len(questions)
cos = (vectors * reference).sum(axis=1) / np.linalg.norm(reference, axis=1)
print(f"kosinüs min {cos.min():.4f} ort {cos.mean():.4f} | {per * 1000:.0f} ms/sorgu | boyut {vectors.shape[1]}")
