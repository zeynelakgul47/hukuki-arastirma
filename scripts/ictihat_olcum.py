"""İçtihat ölçümü, 1. aşama: yerel arşiv araması (arsiv_ara) hedef kararı kaçıncı sırada buluyor? Canlıya/ağa dokunmaz.

  python -I scripts/ictihat_olcum.py            # .venv ile; data/olcum-ictihat/sonuc-yerel.json yazar

Yöntemler: anlamsal (45 sorunun hepsi, soru metniyle); kelime ve karma yalnız tur=kelime sorularında
(kelimeler = soru metninin sözcükleri; olay/mesele cümlelerinden elle anahtar kelime seçilmez: ölçüme müdahale olur).
Sıra: hedef id'nin sonuç listesindeki yeri (1 tabanlı, ilk 50); yoksa null.
"""

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))
os.environ.setdefault("MVE_SEMANTIC_DIR", str(ROOT / "data" / "semantic-serve"))
os.environ.setdefault("MVE_SEMANTIC_THREADS", "2")

import numpy as np  # noqa: E402
from fastmcp import Client, FastMCP  # noqa: E402

from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.index import ArchiveIndex  # noqa: E402
from hukuki_mcp.semantic import SemanticIndex  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402

DIR = ROOT / "data" / "olcum-ictihat"
# --isaretsiz: soru metnindeki "?" silinir, yalnız anlamsal yöntem koşar (sonuc-yerel-isaretsiz.json)
NO_QMARK = "--isaretsiz" in sys.argv
OUT = DIR / ("sonuc-yerel-isaretsiz.json" if NO_QMARK else "sonuc-yerel.json")


def indexed_ids() -> set[str] | None:
    state = SemanticIndex(Path(os.environ["MVE_SEMANTIC_DIR"])).state()
    if state is None:
        return None
    present: set[str] = set()
    for seg in state.segments:
        present.update(str(x) for x in np.asarray(seg.ids))
    return present


def slim(row: dict) -> dict:
    return {k: row.get(k) for k in ("id", "court", "esas_no", "karar_no", "karar_tarihi", "eslesme")}


async def run_one(client, arm: str, params: dict, target: str) -> dict:
    started = time.time()
    try:
        out = (await client.call_tool("arsiv_ara", {**params, "limit": 50, "page": 1})).data
    except Exception as exc:  # noqa: BLE001
        return {"yontem": arm, "hata": f"{type(exc).__name__}: {str(exc)[:200]}", "sure_sn": round(time.time() - started, 1)}
    rows = out.get("results", [])
    rank = next((i for i, r in enumerate(rows, 1) if r.get("id") == target), None)
    return {"yontem": arm, "sira": rank, "sonuc_sayisi": len(rows), "hata": out.get("error"),
            "uyari": out.get("warnings", []), "sure_sn": round(time.time() - started, 1),
            "ilk20": [slim(r) for r in rows[:20]]}


async def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    data = json.loads((DIR / "sorular.json").read_text(encoding="utf-8"))
    targets = {int(k): v["hedef"] for k, v in data["kararlar"].items()}
    present = indexed_ids()
    app = FastMCP("olcum")
    register(app, IctihatCache(Path(tempfile.mkdtemp()) / "c.sqlite"), ArchiveIndex(), SimpleNamespace(states={}))
    results = []
    async with Client(app) as client:
        status = (await client.call_tool("kaynak_durumu", {})).data.get("semantic", {})
        print("anlamsal:", {k: status.get(k) for k in ("ready", "indexed", "coverage_from", "snapshot_at")}, flush=True)
        for n, q in enumerate(data["sorular"], 1):
            target = targets[q["did"]]
            if NO_QMARK:
                q = {**q, "soru": q["soru"].replace("?", "").strip()}
            arms = {"anlamsal": {"soru": q["soru"], "yontem": "anlamsal"}}
            if q["tur"] == "kelime" and not NO_QMARK:
                words = q["soru"].split()
                arms["kelime"] = {"kelimeler": words, "yontem": "kelime"}
                arms["karma"] = {"kelimeler": words, "soru": q["soru"], "yontem": "karma"}
            item = {**q, "hedef": target, "anlamsal_dizinde": None if present is None else target in present, "sonuclar": []}
            for arm, params in arms.items():
                res = await run_one(client, arm, params, target)
                item["sonuclar"].append(res)
                print(f"{n:>2} {q['did']} {q['tur']:<6} {arm:<8} sira={res.get('sira')} "
                      f"n={res.get('sonuc_sayisi')} {res.get('sure_sn')}sn {res.get('hata') or ''}", flush=True)
            results.append(item)
            OUT.write_text(json.dumps({"anlamsal_durum": status, "sonuclar": results}, ensure_ascii=False, indent=1), encoding="utf-8")


asyncio.run(main())
