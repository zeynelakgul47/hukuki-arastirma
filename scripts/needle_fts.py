"""İğne testi 3/3: aynı soruların anahtar sözcükleriyle kelime araması hedefi ilk 50'de buluyor mu?

Çalıştırma (.venv ile): python -I scripts/needle_fts.py
Gerçek `ArchiveIndex.search` (alaka sırası, karar_tarihi >= 2020-09-29, ilk 50); arşive yalnız okuma.
Çıktı: data/needle/sonuc-kelime.json ve sonuc.json'daki kayıtlara `rank_fts` (yoksa 0) eklenir.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hukuki_mcp.index import ArchiveIndex  # noqa: E402

OUT = ROOT / "data" / "needle"


def main() -> None:
    targets = {t["n"]: t for t in json.loads((OUT / "targets.json").read_text(encoding="utf-8"))}
    questions = [q for p in sorted(OUT.glob("questions-*.json"))
                 for q in json.loads(p.read_text(encoding="utf-8")) if q.get("uygun") and q.get("kelimeler")]
    index = ArchiveIndex(ROOT / "data" / "arsiv-index.sqlite")
    ranks = {}
    for j, q in enumerate(questions):
        started = time.time()
        try:
            hits = index.search(q["kelimeler"], start="2020-09-29", limit=50)
            ids = [h.get("id") for h in hits.get("results", [])]
            rank = ids.index(targets[q["n"]]["id"]) + 1 if targets[q["n"]]["id"] in ids else 0
            ranks[q["n"]] = {"rank_fts": rank, "fts_count": len(ids), "error": hits.get("error")}
        except Exception as exc:  # noqa: BLE001 - ölçüm sürsün, hata kaydedilsin
            ranks[q["n"]] = {"rank_fts": 0, "fts_count": 0, "error": type(exc).__name__}
        print(f"{j + 1}/{len(questions)} n={q['n']} rank={ranks[q['n']]['rank_fts']} "
              f"{time.time() - started:.1f} sn", flush=True)
    (OUT / "sonuc-kelime.json").write_text(json.dumps(ranks, ensure_ascii=False, indent=1), encoding="utf-8")
    found = [r["rank_fts"] for r in ranks.values()]
    print(f"kelime ilk-10: {sum(0 < r <= 10 for r in found)}/{len(found)}, ilk-50: {sum(r > 0 for r in found)}/{len(found)}")


if __name__ == "__main__":
    main()
