"""VPS sorgu kodlayıcısı adayı (ONNX fp32 / q8) ile dizüstü bf16 sorgu vektörlerinin uyumu.

Ölçüler: 30 soruda kosinüs (min/ortalama), ilk-10 örtüşmesi (ham vektörlerle sample'da), tek sorgu süresi (CPU, 2 iş parçacığı).
"""

import sys
import time
from pathlib import Path

import numpy as np
import onnxruntime as ort
from huggingface_hub import hf_hub_download
from transformers import AutoTokenizer

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
import json

PILOT = Path(__file__).resolve().parents[1] / "data" / "semantic-pilot"
REPO = "onnx-community/embeddinggemma-300m-ONNX"
PREFIX = "task: search result | query: "
questions = json.loads((PILOT / "questions-fair.json").read_text(encoding="utf-8"))
ref_q = np.load(PILOT / "qvec-embeddinggemma-300m-ht.npy")
docs = np.load(PILOT / "vec-embeddinggemma-300m-ht.npy")
tok = AutoTokenizer.from_pretrained("google/embeddinggemma-300m")
top = lambda q: [set(np.argsort(-(docs @ v))[:10]) for v in q]
ref_top = top(ref_q)

for label, name in (("fp32", "model"), ("q8", "model_quantized")):
    hf_hub_download(REPO, f"onnx/{name}.onnx_data")
    path = hf_hub_download(REPO, f"onnx/{name}.onnx")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    sess = ort.InferenceSession(path, opts, providers=["CPUExecutionProvider"])
    out_names = [o.name for o in sess.get_outputs()]
    vecs, started = [], time.time()
    for q in questions:
        enc = tok(PREFIX + q, return_tensors="np", padding=True)
        feed = {i.name: enc[i.name] for i in sess.get_inputs() if i.name in enc}
        outs = dict(zip(out_names, sess.run(None, feed)))
        v = outs.get("sentence_embedding", list(outs.values())[-1])[0]
        vecs.append(v / np.linalg.norm(v))
    per = (time.time() - started) / len(questions)
    vecs = np.array(vecs, dtype=np.float32)
    cos = (vecs * ref_q).sum(axis=1)
    overlap = np.mean([len(a & b) / 10 for a, b in zip(top(vecs), ref_top)])
    print(f"{label}: kosinüs min {cos.min():.4f} ort {cos.mean():.4f} | ilk-10 örtüşme {overlap:.2f} | {per * 1000:.0f} ms/sorgu | çıktılar {out_names}")
