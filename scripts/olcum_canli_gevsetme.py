"""Adım 0 (0.4.33 planı): canlı Bedesten'de sıfır sonuç veren sorgular için gevşetme stratejileri hangi sonucu veriyor?
Varyantlar: a = en yaygın öğeyi çıkar (yerel arşiv sayımıyla), b = öbekleri tırnaksız kelimelere aç, c = a+b,
d = her öğeyi tek tek çıkar (yalnız yerelde de boş olan sorgularda). Canlı yalnız (kaynak=canli), 1 Bedesten isteği/varyant.
Çıktı: data/olcum-ictihat/sonuc-canli-gevsetme.json. Salt okunur. Çalıştırma: python -I scripts/olcum_canli_gevsetme.py
"""

import asyncio
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))
os.environ.setdefault("MVE_SEMANTIC_DIR", str(ROOT / "data" / "semantic-serve"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from fastmcp import Client  # noqa: E402
from mcp_server_main import app  # noqa: E402

from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.index import ArchiveIndex  # noqa: E402
from hukuki_mcp.query import tr_lower  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402

DIR = ROOT / "data" / "olcum-ictihat"
ARA_SN = 20
LOCAL_EMPTY = {"istemci-4", "istemci-8", "istemci-14", "istemci-29"}
SUBJECTS = ["istemci-2", "istemci-4", "istemci-5", "istemci-7", "istemci-8", "istemci-13", "istemci-14", "istemci-16",
            "istemci-23", "istemci-29"]


def items_of(query: str) -> list[str]:
    return [t.strip('"').strip() for t in re.findall(r'"[^"]*"|\S+', query) if t.strip('"').strip()]


def to_query(items) -> str:
    return " ".join(f'"{i}"' if " " in i else i for i in items)


def variants(items, counts, local_empty):
    ordered = sorted(items, key=lambda i: -counts.get(i, 0))  # en yaygın önce; arşivde hiç geçmeyen (0) en sona
    absent = [i for i in items if counts.get(i, 0) == 0]
    drop = absent[0] if absent and len(absent) < len(items) else ordered[0]
    a = [i for i in items if i != drop]
    yield "a-yaygin-cikar", to_query(a), [drop]
    words = [w for i in items for w in i.split()]
    yield "b-tirnaksiz", " ".join(words), []
    yield "c-ikisi", " ".join(w for i in a for w in i.split()), [drop]
    if local_empty:
        for i in items:
            yield f"d-tek-cikar:{i}", to_query([x for x in items if x != i]), [i]


def is_target(row, did, hedef, kararlar):
    if row.get("id") == hedef[did]:
        return True
    k = kararlar.get(did, {})
    tail = lambda v: str(v or "").replace(" ", "").split("-")[-1]  # noqa: E731
    return bool(k and tail(row.get("esas_no")) == tail(k.get("esas")) and tail(row.get("karar_no")) == tail(k.get("karar"))
                and str(row.get("karar_tarihi") or "")[:10] == k.get("tarih"))


async def main() -> None:
    canli = {r["kaynak"]: r for r in json.loads((DIR / "sonuc-canli.json").read_text(encoding="utf-8"))["sonuclar"]}
    soru = json.loads((DIR / "sorular.json").read_text(encoding="utf-8"))
    hedef = {int(k): v["hedef"] for k, v in soru["kararlar"].items()}
    kararlar = {k["did"]: k for k in json.loads((DIR / "kararlar.json").read_text(encoding="utf-8"))}
    archive = ArchiveIndex()
    register(app, IctihatCache(Path(tempfile.mkdtemp()) / "c.sqlite"), archive)
    results, last = [], 0.0
    async with Client(app) as client:
        for kaynak in SUBJECTS:
            rec = canli[kaynak]
            items = items_of(rec["query"])
            counts = archive.term_counts(items, cap=50000) or {}
            for name, query, dropped in variants(items, counts, kaynak in LOCAL_EMPTY):
                wait = ARA_SN - (time.time() - last)
                if last and wait > 0:
                    await asyncio.sleep(wait)
                started = last = time.time()
                row = {"kaynak": kaynak, "did": rec["did"], "varyant": name, "query": query, "cikarilan": dropped,
                       "sayilar": counts, "sira": None, "sonuc_sayisi": None, "hata": None}
                try:
                    res = await client.call_tool("ictihat_ara", {"query": query, "kaynak": "canli", "limit": 10, "page": 1})
                    out = res.data or res.structured_content or json.loads(res.content[0].text)
                    rows = out.get("results", []) or []
                    row.update(sonuc_sayisi=len(rows), hata=out.get("error") or (out.get("errors") or None),
                               sira=next((i for i, r in enumerate(rows, 1) if is_target(r, rec["did"], hedef, kararlar)), None))
                except Exception as exc:  # noqa: BLE001
                    row["hata"] = f"{type(exc).__name__}: {str(exc)[:160]}"
                row["sure_sn"] = round(time.time() - started, 1)
                results.append(row)
                print(f"{kaynak:<11} {name[:28]:<28} n={row['sonuc_sayisi']} sira={row['sira']} hata={row['hata']} | {query[:70]}",
                      flush=True)
                (DIR / "sonuc-canli-gevsetme.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


asyncio.run(main())
