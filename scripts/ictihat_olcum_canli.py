"""Canlı `ictihat_ara` (Bedesten) ölçümü: hedef karar ilk 10'da mı? Dizüstünden (VPS'in Bedesten kotasını paylaşmaz).
Sorgular: istemcinin seçtiği kelimeler (30 olay/mesele sorusu, tek `query`, çok kelimeli öğeler tırnaklı) + 15 kelime-türü soru.
İstekler arası >= ARA_SN (Bedesten ~40 sn'de bir 429 verir); 429/hata sayılır, yeniden denenmez.
  python -I scripts/ictihat_olcum_canli.py [N] [kaynak1,kaynak2]   → N: yalnız ilk N sorgu; ikinci argümanla kısmi koşu → sonuc-canli-gevsetme-sonrasi.json
Salt okunur: arşive yazmaz.
"""

import asyncio
import json
import os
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
from mcp_server_main import app as vendor_app  # noqa: E402  (gerçek canlı kaynak araçları; server.py ile aynı kalıp)

from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.index import ArchiveIndex  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402

DIR = ROOT / "data" / "olcum-ictihat"
ARA_SN = 45
OUT = DIR / ("sonuc-canli.json" if len(sys.argv) <= 2 else "sonuc-canli-gevsetme-sonrasi.json")


def load():
    soru = json.loads((DIR / "sorular.json").read_text(encoding="utf-8"))
    hedef = {int(k): v["hedef"] for k, v in soru["kararlar"].items()}
    kararlar = {k["did"]: k for k in json.loads((DIR / "kararlar.json").read_text(encoding="utf-8"))}
    istemci = {str(x["no"]): x["soru"] for x in json.loads((DIR / "istemci-sorular.json").read_text(encoding="utf-8"))}
    words = json.loads((DIR / "istemci-kelimeler.json").read_text(encoding="utf-8"))
    eslesme = json.loads((DIR / "istemci-eslesme.json").read_text(encoding="utf-8"))
    items = []
    for no in sorted(istemci, key=int):
        kw = [w.strip() for w in words[no] if w.strip()]
        query = " ".join(f'"{w}"' if " " in w else w for w in kw)
        items.append({"kaynak": f"istemci-{no}", "did": eslesme[no]["did"], "tur": eslesme[no]["tur"], "query": query})
    for i, x in enumerate(s for s in soru["sorular"] if s["tur"] == "kelime"):
        items.append({"kaynak": f"kelime-{i + 1}", "did": x["did"], "tur": "kelime", "query": x["soru"]})
    return items, hedef, kararlar


def kunye(row):
    return f"{row.get('esas_no') or ''}|{row.get('karar_no') or ''}".replace(" ", "")


def is_target(row, did, hedef, kararlar):
    if row.get("id") == hedef[did]:
        return True
    k = kararlar.get(did, {})
    esas, karar = str(k.get("esas", "")).replace(" ", ""), str(k.get("karar", "")).replace(" ", "")
    got_e, got_k = str(row.get("esas_no") or "").replace(" ", ""), str(row.get("karar_no") or "").replace(" ", "")
    tail = lambda v: v.split("-")[-1]  # HGK: sitede 2023/5-648, kayıtta 2023/648  # noqa: E731
    return bool(esas and karar and got_e and got_k and tail(got_e) == tail(esas) and tail(got_k) == tail(karar)
                and str(row.get("karar_tarihi") or "")[:10] == k.get("tarih"))


async def main() -> None:
    limit = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else None
    only = set(sys.argv[2].split(",")) if len(sys.argv) > 2 and sys.argv[2] != "hepsi" else None  # örn. istemci-2,istemci-4
    items, hedef, kararlar = load()
    items = [i for i in items if not only or i["kaynak"] in only]
    items = items[:limit] if limit else items
    # Gerçek Upstream (Bedesten): server.py gibi vendor uygulamasına register edilir. Önbellek geçici dizinde (data/ictihat.sqlite'a dokunulmaz).
    app = vendor_app
    register(app, IctihatCache(Path(tempfile.mkdtemp()) / "c.sqlite"), ArchiveIndex())
    results, last = [], 0.0
    async with Client(app) as client:
        for n, item in enumerate(items, 1):
            wait = ARA_SN - (time.time() - last)
            if last and wait > 0:
                await asyncio.sleep(wait)
            started = time.time()
            last = started
            rec = {**item, "sira": None, "sonuc_sayisi": None, "hata": None, "uyari": None, "sure_sn": None}
            try:
                res = await client.call_tool("ictihat_ara", {"query": item["query"], "limit": 10, "page": 1})
                out = res.data or res.structured_content or json.loads(res.content[0].text)
                rows = out.get("results", []) or []
                rec.update(sonuc_sayisi=len(rows), hata=out.get("error"), uyari=out.get("warnings") or out.get("note"),
                           query_used=out.get("query_used"), partial=out.get("partial"),
                           relaxed=out.get("relaxed"), relaxation=out.get("relaxation"), original_query=out.get("original_query"),
                           query_attempts=out.get("query_attempts"),
                           ilk10=[{k: r.get(k) for k in ("id", "court", "esas_no", "karar_no", "karar_tarihi")} for r in rows[:10]])
                rec["sira"] = next((i for i, r in enumerate(rows, 1) if is_target(r, item["did"], hedef, kararlar)), None)
            except Exception as exc:  # noqa: BLE001
                rec["hata"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            rec["sure_sn"] = round(time.time() - started, 1)
            results.append(rec)
            print(f"{n:>2}/{len(items)} {item['kaynak']:<11} {item['tur']:<6} sira={rec['sira']} n={rec['sonuc_sayisi']} "
                  f"hata={rec['hata']} {rec['sure_sn']}s | {item['query'][:70]}", flush=True)
            OUT.write_text(json.dumps({"sonuclar": results}, ensure_ascii=False, indent=1), encoding="utf-8")


asyncio.run(main())
