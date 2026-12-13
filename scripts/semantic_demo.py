"""Karma aramayı gerçek arşivde yan yana göster: aynı soru için kelime / anlamsal / karma ilk 10 (canlıya dokunmaz, yalnız yerel okuma).

  python -I scripts/semantic_demo.py [--start 2026-01-01] [--limit 10] [--only N] > data/semantic/demo.md
(.venv ile; data/semantic-serve = `embed_archive.py compact` çıktısı, data/models/embeddinggemma = ONNX sorgu kodlayıcı.)
"""

import argparse
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))  # server.py ile aynı: vendor modülleri
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))
os.environ.setdefault("MVE_SEMANTIC_DIR", str(ROOT / "data" / "semantic-serve"))
os.environ.setdefault("MVE_SEMANTIC_THREADS", "2")

from fastmcp import Client, FastMCP  # noqa: E402

from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.index import ArchiveIndex  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402

CASES = [
    ("kiracı kirayı ödemediği için ev sahibinin evi boşaltması", ["kira", "tahliye"]),
    ("işveren maaşları geciktirdiği için işçinin iş sözleşmesini haklı nedenle feshetmesi", ["haklı", "fesih", "ücret"]),
    ("trafik kazasında aracın değer kaybının sigorta şirketinden talep edilmesi", ["değer kaybı"]),
    ("eşin sadakat yükümlülüğüne aykırı davranması nedeniyle boşanma ve manevi tazminat", ["sadakat", "manevi tazminat"]),
    ("mirasçılardan mal kaçırmak için yapılan satış nedeniyle tapu iptal ve tescil", ["muris", "muvazaa"]),
    ("borçlunun alacaklıdan mal kaçırmak için taşınmazını yakınına devretmesi", ["tasarrufun iptali"]),
    ("tutuklu sanığın tahliye talebinin reddedilmesi ve adil yargılanma hakkı", ["tutuklu", "tahliye"]),
    ("memura verilen disiplin cezasıyla kademe ilerlemesinin durdurulması işleminin iptali", ["kademe ilerlemesi", "disiplin"]),
]


def line(rank, row):
    snippet = " ".join(((row.get("snippet") or {}).get("text") or "").split())[:140]
    mark = "+".join(row.get("eslesme", []))
    return f"{rank:>2}. [{mark}] {row['id']} | {row.get('court')} | {row.get('karar_tarihi')} | {snippet}"


async def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--only", type=int)
    parser.add_argument("--soru", help="kendi sorun (hazır 8 soru yerine)")
    parser.add_argument("--kelime", action="append", default=[], help="karma için kelime (tekrarlanabilir)")
    parser.add_argument("--chars", type=int, default=1100)
    parser.add_argument("--show", type=int, default=0, help="karma ilk N kararın gerçek metninden başı+sonu göster")
    args = parser.parse_args()
    cases = [(args.soru, args.kelime)] if args.soru else CASES
    app = FastMCP("demo")
    cache = IctihatCache(Path(tempfile.mkdtemp()) / "c.sqlite")
    register(app, cache, ArchiveIndex(), SimpleNamespace(states={}))
    async with Client(app) as client:
        status = (await client.call_tool("kaynak_durumu", {})).data["semantic"]
        print(f"# Karma arama gösterimi\n\nAnlamsal dizin: {status.get('indexed')} karar, kapsam karar_tarihi ≥ {status.get('coverage_from')}, "
              f"anlık görüntü {status.get('snapshot_at')}. Tarih süzgeci: {args.start or 'yok'}\n")
        for number, (soru, words) in enumerate(cases, 1):
            if args.only and number != args.only:
                continue
            print(f"\n## {number}. {soru}\n(kelimeler: {words})\n")
            for title, params in (
                ("KELİME", {"kelimeler": words, "yontem": "kelime"}),
                ("ANLAMSAL", {"soru": soru, "yontem": "anlamsal"}),
                ("KARMA", {"kelimeler": words, "soru": soru, "yontem": "karma"}),
            ):
                started = time.time()
                try:
                    out = (await client.call_tool("arsiv_ara", {**params, "limit": args.limit, "start": args.start})).data
                except Exception as exc:  # noqa: BLE001
                    print(f"### {title}: HATA {type(exc).__name__}: {str(exc)[:200]}")
                    continue
                note = out.get("error") or ""
                print(f"### {title} ({time.time() - started:.1f} sn) {note}")
                for warning in out.get("warnings", []):
                    print(f"> {warning}")
                for rank, row in enumerate(out.get("results", []), 1):
                    print(line(rank, row))
                print()
                if title == "KARMA" and args.show:
                    for rank, row in enumerate(out.get("results", [])[: args.show], 1):
                        doc = (await client.call_tool("ictihat_getir", {"documentId": row["id"], "kaynak": "yerel",
                                                                          "page_size": 20000})).data
                        text = " ".join((doc.get("text") or doc.get("markdown_content") or "").split())
                        print(f"--- KARAR {rank}: {row['id']} | {row.get('court')} | {row.get('karar_tarihi')} | {len(text)} karakter")
                        print("BAŞ:", text[:args.chars])
                        print("SON:", text[-700:], "\n")


asyncio.run(main())
