"""Pilot: arşivden rowid dilimleriyle dengeli örnek çıkarır (salt okunur, tarama yok).

Çıktı: data/semantic-pilot/sample.jsonl (rowid, id, source, court, text[:MAX_CHARS]).
"""

from __future__ import annotations

import json
import random
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "data" / "arsiv-index.sqlite"
OUT = ROOT / "data" / "semantic-pilot"
MAX_CHARS = 2000  # ~512 token Türkçe
SLICES = 100
PER_SLICE = 100  # 100 x 100 = 10k


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    OUT.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(f"file:{ARCHIVE.as_posix()}?mode=ro", uri=True)
    top = con.execute("SELECT max(rowid) FROM docs").fetchone()[0]
    rng = random.Random(20261020)
    starts = sorted(rng.randrange(1, top - PER_SLICE) for _ in range(SLICES))
    rows = 0
    by_source: dict[str, int] = {}
    with (OUT / "sample.jsonl").open("w", encoding="utf-8") as fh:
        for start in starts:
            cur = con.execute(
                "SELECT rowid, id, source, court, substr(text, 1, ?), text_len "
                "FROM docs WHERE rowid BETWEEN ? AND ? AND text_len >= 400",
                (MAX_CHARS, start, start + PER_SLICE - 1),
            )
            for rowid, doc_id, source, court, text, text_len in cur:
                fh.write(json.dumps({"rowid": rowid, "id": doc_id, "source": source,
                                     "court": court, "text": text, "text_len": text_len},
                                    ensure_ascii=False) + "\n")
                rows += 1
                by_source[source] = by_source.get(source, 0) + 1
    print(f"max rowid {top}; örnek {rows} karar; kaynak dağılımı {by_source}")


if __name__ == "__main__":
    main()
