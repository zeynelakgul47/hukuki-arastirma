"""Canlı doğrulama 0.4.32 (VPS'te mve kullanıcısıyla): sürüm, araç sayısı, ek toleranslı kelime araması + süre.
Kullanım: sudo -u mve --preserve-env bash -c 'set -a; . /etc/mve/mve.env; set +a; MVE_USAGE_LOG=off /opt/mve/current/.venv/bin/python /tmp/canli_ek_toleransi.py'
"""

import asyncio
import json
import time

from fastmcp import Client

from hukuki_mcp import __version__
from hukuki_mcp.server import app

CASES = [["icra mahkemesi", "yıkım"], ["muris muvazaası", "tapu iptal", "mal kaçırma"], ["arsa payı", "düzeltilmesi", "kat irtifakı", "imza"],
         ["bedel ödenmemesi", "kiracının tahliyesi"]]


async def main() -> None:
    async with Client(app) as client:
        print("surum:", __version__, "| arac sayisi:", len(await client.list_tools()))
        for words in CASES:
            started = time.time()
            res = await client.call_tool("arsiv_ara", {"kelimeler": words, "yontem": "kelime", "limit": 10})
            out = res.data or res.structured_content or json.loads(res.content[0].text)
            rows = out.get("results", [])
            print(f"{words} | n={len(rows)} ek={sum(1 for r in rows if r.get('ek_toleransi'))} partial={out.get('partial')} "
                  f"hata={out.get('error')} {time.time() - started:.1f} sn")


asyncio.run(main())
