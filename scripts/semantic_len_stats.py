"""Örneklemde gemma jetonu uzunluk dağılımı: kesme (512) kaç kararı etkiler?"""

import json
import sys
from pathlib import Path

import numpy as np
from transformers import AutoTokenizer

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
PILOT = Path(__file__).resolve().parents[1] / "data" / "semantic-pilot"
rows = [json.loads(line) for line in (PILOT / "sample.jsonl").open(encoding="utf-8")]
tok = AutoTokenizer.from_pretrained("google/embeddinggemma-300m")
lens = np.array([len(x) for x in tok([r["text"] for r in rows], add_special_tokens=False)["input_ids"]])
print("belge:", len(rows), "| text_len medyan:", int(np.median([r["text_len"] for r in rows])),
      "| text uzunluğu medyan:", int(np.median([len(r["text"]) for r in rows])))
print("jeton yüzdelikleri 50/75/90/99:", [int(np.percentile(lens, p)) for p in (50, 75, 90, 99)])
print("512 jetondan uzun oran:", round(float((lens > 512).mean()), 3), "| 1024'ten uzun:", round(float((lens > 1024).mean()), 3))
