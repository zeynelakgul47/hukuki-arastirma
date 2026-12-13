"""Teşhis: üç sıfır konuda hedef karar neden bulunmuyor? (salt okunur, ağ yok)

Her konu için:
 A) anlamsal derin sıra (ilk 500): üç soru + "kararın kendi dili" sorgusu (üst sınır) ; süzgeçsiz ve daire+tarih süzgeçli
 B) kelime araması: kararın kendi sözcükleriyle (AND) → sonuç sayısı ve hedefin sırası
  python -I scripts/olcum_teshis.py
"""

import asyncio
import json
import os
import sys
import tempfile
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
from hukuki_mcp.semantic import QueryEncoder, SemanticIndex  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402

DIR = ROOT / "data" / "olcum-ictihat"
TOPICS = {
    17569: {"hedef": "yargitay:1213574700", "tarih": "2026-04-01", "daire": "12. Hukuk Dairesi",
            "kendi_dili": "genel mahkemenin menfi tespit davasının kabulüne yönelik kesinleşmiş hükmünü icra mahkemesi göz ardı edemez",
            "kelimeler": [["menfi tespit", "kesinleşmiş", "göz ardı"], ["menfi tespit", "bekletici mesele", "icra mahkemesi"]]},
    17576: {"hedef": "yargitay:1208277400", "tarih": "2026-02-19", "daire": "12. Hukuk Dairesi",
            "kendi_dili": "menfi tespit davası borçlu lehine kesinleşmişse İİK 72/5 uyarınca takip durur, ihale tarihinden önce kesinleşen ilam nedeniyle ihalenin feshi gerekir",
            "kelimeler": [["72/5", "ihalenin feshi", "menfi tespit"], ["derhal takip durur", "ihale", "feshi"]]},
    17578: {"hedef": "yargitay:1178749300", "tarih": "2025-09-10", "daire": "Hukuk Genel Kurulu",
            "kendi_dili": "arsa payı düzeltme davası devam ederken bina riskli yapı olarak yıkılmışsa dava konusuz kalmaz, hukuki yarar devam eder",
            "kelimeler": [["arsa payı", "riskli yapı", "konusuz"], ["arsa payı", "6306", "yıkım"]]},
}


def rank_of(rows, target):
    return next((i for i, r in enumerate(rows, 1) if r["id"] == target), None)


async def main() -> None:
    sorular = json.loads((DIR / "sorular.json").read_text(encoding="utf-8"))["sorular"]
    index = SemanticIndex(Path(os.environ["MVE_SEMANTIC_DIR"]))
    encoder = QueryEncoder(ROOT / "data" / "models" / "embeddinggemma", "task: search result | query: ")
    app = FastMCP("teshis")
    register(app, IctihatCache(Path(tempfile.mkdtemp()) / "c.sqlite"), ArchiveIndex(), SimpleNamespace(states={}))
    async with Client(app) as client:
        for did, t in TOPICS.items():
            print(f"\n===== KONU {did} (hedef {t['hedef']}, {t['daire']}, {t['tarih']})")
            queries = [(f"soru-{q['tur']}", q["soru"].replace("?", "")) for q in sorular if q["did"] == did]
            queries.append(("KENDİ-DİLİ", t["kendi_dili"]))
            for name, text in queries:
                vec = encoder.encode(text)
                free = index.search(vec, top=500)
                narrow = index.search(vec, court=t["daire"], start=t["tarih"][:4] + "-01-01", end="2026-12-31", top=500)
                top_court = [h["id"] for h in free[:10]]
                print(f"  A {name:<15} süzgeçsiz sıra={rank_of(free, t['hedef'])}/{len(free)} | "
                      f"daire+yıl süzgeçli sıra={rank_of(narrow, t['hedef'])}/{len(narrow)} | ilk-10 aynı karar? {t['hedef'] in top_court}")
            for words in t["kelimeler"]:
                out = (await client.call_tool("arsiv_ara", {"kelimeler": words, "yontem": "kelime", "limit": 50})).data
                rows = out.get("results", [])
                out2 = (await client.call_tool("arsiv_ara", {"kelimeler": words, "yontem": "kelime", "limit": 50,
                                                             "daire": t["daire"], "start": t["tarih"][:4] + "-01-01"})).data
                rows2 = out2.get("results", [])
                print(f"  B kelime {words}: n={len(rows)}{'+' if out.get('has_more') else ''} hedef sırası={rank_of(rows, t['hedef'])}"
                      f" | daire+yıl süzgeçli n={len(rows2)}{'+' if out2.get('has_more') else ''} sırası={rank_of(rows2, t['hedef'])}")


asyncio.run(main())
