"""İstemci benzeri kullanım: olay/mesele sorularında soru + istemcinin seçtiği kelimelerle karma ve yalnız kelime araması.
Salt okunur, ağ yok. Girdi: istemci-kelimeler.json (kör ajan çıktısı), istemci-eslesme.json, istemci-sorular.json.
  python -I scripts/ictihat_olcum_istemci.py   → data/olcum-ictihat/sonuc-istemci.json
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
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from fastmcp import Client, FastMCP  # noqa: E402

from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.index import ArchiveIndex  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402

DIR = ROOT / "data" / "olcum-ictihat"


def slim(r):
    return {k: r.get(k) for k in ("id", "court", "esas_no", "karar_no", "karar_tarihi", "eslesme")}


async def main() -> None:
    sorular = {str(x["no"]): x["soru"] for x in json.loads((DIR / "istemci-sorular.json").read_text(encoding="utf-8"))}
    words = json.loads((DIR / "istemci-kelimeler.json").read_text(encoding="utf-8"))
    eslesme = json.loads((DIR / "istemci-eslesme.json").read_text(encoding="utf-8"))
    targets = {int(k): v["hedef"] for k, v in json.loads((DIR / "sorular.json").read_text(encoding="utf-8"))["kararlar"].items()}
    app = FastMCP("istemci")
    register(app, IctihatCache(Path(tempfile.mkdtemp()) / "c.sqlite"), ArchiveIndex(), SimpleNamespace(states={}))
    results = []
    async with Client(app) as client:
        for no in sorted(sorular, key=int):
            did, tur = eslesme[no]["did"], eslesme[no]["tur"]
            target = targets[did]
            kw = [w.strip() for w in words[no] if w.strip()]
            item = {"no": no, "did": did, "tur": tur, "soru": sorular[no], "kelimeler": kw, "hedef": target,
                    "anlamsal_dizinde": None, "sonuclar": []}
            for arm, params in (("karma-istemci", {"soru": sorular[no], "kelimeler": kw, "yontem": "karma"}),
                                ("kelime-istemci", {"kelimeler": kw, "yontem": "kelime"})):
                started = time.time()
                try:
                    out = (await client.call_tool("arsiv_ara", {**params, "limit": 50, "page": 1})).data
                except Exception as exc:  # noqa: BLE001
                    item["sonuclar"].append({"yontem": arm, "hata": f"{type(exc).__name__}: {str(exc)[:200]}"})
                    continue
                rows = out.get("results", [])
                rank = next((i for i, r in enumerate(rows, 1) if r.get("id") == target), None)
                item["sonuclar"].append({"yontem": arm, "sira": rank, "sonuc_sayisi": len(rows), "hata": out.get("error"),
                                         "gevsetildi": out.get("relaxed"), "dusen": out.get("dropped_terms"),
                                         "sure_sn": round(time.time() - started, 1), "ilk20": [slim(r) for r in rows[:20]]})
                print(f"{no:>2} {did} {tur:<6} {arm:<15} sira={rank} n={len(rows)} relaxed={out.get('relaxed')} {kw}", flush=True)
            results.append(item)
            (DIR / "sonuc-istemci.json").write_text(json.dumps({"sonuclar": results}, ensure_ascii=False, indent=1), encoding="utf-8")


asyncio.run(main())
