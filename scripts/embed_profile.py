"""Bir parçanın süresini aşamalara böler: arşivden okuma / jetonlama+kesme / GPU / niceleme."""

import importlib.util
import sys
import time
from pathlib import Path

import numpy as np

spec = importlib.util.spec_from_file_location("ea", Path(__file__).with_name("embed_archive.py"))
ea = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ea)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

rowid, date, source, _ = ea.load_queue()
picks = rowid[4_000_000:4_002_000]  # eski dönem, tipik uzunluk
con = ea.connect()
t = time.time(); rows = ea.fetch_rows(con, picks); t_fetch = time.time() - t
model = ea.load_model()
courts = [rows[int(r)][1] for r in picks if int(r) in rows]
texts = [rows[int(r)][3] for r in picks if int(r) in rows]
t = time.time(); prepared = ea.prepare(model, courts, texts); t_prep = time.time() - t
tok = model.tokenizer
lens = [len(x) for x in tok(prepared, add_special_tokens=False)["input_ids"]]
t = time.time(); vec = ea.encode(model, prepared); t_gpu = time.time() - t
n = len(prepared)
print(f"{n} belge | okuma {t_fetch:.1f} sn | jeton+kesme {t_prep:.1f} sn | GPU {t_gpu:.1f} sn ({n / t_gpu:.0f} belge/sn)")
print("jeton medyan/ort:", int(np.median(lens)), int(np.mean(lens)), "| metin karakter ort:", int(np.mean([len(x) for x in texts])))
