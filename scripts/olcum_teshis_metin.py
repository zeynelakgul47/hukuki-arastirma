"""Teşhis 1: üç sıfır konunun hedef karar metni (salt okunur)."""

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
con = sqlite3.connect(f"file:{(ROOT / 'data' / 'arsiv-index.sqlite').as_posix()}?mode=ro", uri=True, timeout=60)
for did, doc in ((17569, "yargitay:1213574700"), (17576, "yargitay:1208277400"), (17578, "yargitay:1178749300")):
    court, esas, text = con.execute("SELECT court, esas_no, text FROM docs WHERE id=?", (doc,)).fetchone()
    text = " ".join(text.split())
    print(f"\n===== {did} {court} {esas} ({len(text)} karakter)")
    print(text[:1500] if len(text) <= 3000 else text[:1200] + "\n[...]\n" + text[-1200:])
