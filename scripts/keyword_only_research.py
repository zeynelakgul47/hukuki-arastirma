"""Yalnız kelime aramasıyla (arsiv_ara yontem=kelime) birkaç sorgu dener; bilinen isabetli kararların kaçıncı sırada çıktığını raporlar.

  python scripts/keyword_only_research.py            (.venv ile; canlıya dokunmaz)
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))
os.environ.setdefault("MVE_SEMANTIC_DIR", str(ROOT / "data" / "no-semantic"))  # anlamsal kapalı

from fastmcp import Client, FastMCP  # noqa: E402

from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.index import ArchiveIndex  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402

KNOWN = {  # elle okunup isabetli bulunan kararlar
    "yargitay:1189275400": "9.HD 2025/8339 (imzasız bordro+tanık)",
    "yargitay:1190128500": "9.HD 2025/6739 (tanıkla fazla çalışma)",
    "yargitay:1179930600": "10.HD 2025/6565 (elden ücret+SGK+yazılı delil)",
}
QUERIES = [
    ["fazla çalışma", "imzasız", "bordro", "tanık"],
    ["haklı nedenle fesih", "fazla çalışma", "eksik bildirim"],
    ["prime esas kazanç", "tanık", "yazılı delil", "elden"],
    ["elden", "fazla mesai", "SGK", "haklı fesih"],
    ["sigorta primlerinin eksik yatırılması", "haklı neden", "fazla çalışma"],
    ["fazla mesai", "tanık", "bordro", "imza"],
]


async def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    app = FastMCP("kw")
    register(app, IctihatCache(Path(tempfile.mkdtemp()) / "c.sqlite"), ArchiveIndex(), SimpleNamespace(states={}))
    async with Client(app) as client:
        for words in QUERIES:
            out = (await client.call_tool("arsiv_ara", {"kelimeler": words, "yontem": "kelime", "start": "2025-01-01", "limit": 10})).data
            rows = out.get("results", [])
            print(f"\n## {words}  -> {len(rows)} sonuç {out.get('error') or ''}")
            for rank, row in enumerate(rows, 1):
                flag = f"  <<< İSABET: {KNOWN[row['id']]}" if row["id"] in KNOWN else ""
                snippet = " ".join(((row.get("snippet") or {}).get("text") or "").split())[:150]
                print(f"{rank:>2}. {row['id']} | {row.get('court')} | {row.get('karar_tarihi')} | {snippet}{flag}")


asyncio.run(main())
