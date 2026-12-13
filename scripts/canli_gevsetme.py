"""Canlı doğrulama 0.4.33 (VPS'te mve kullanıcısıyla; `cd /tmp` ile çalıştır: /root mve'ye kapalı): sürüm, araç sayısı,
ictihat_ara sıfır sonuç gevşetmesi (yerel + canlı aşama) ve gevşetme gerektirmeyen normal sorgu.
  sudo -u mve --preserve-env bash -c 'cd /tmp; set -a; . /etc/mve/mve.env; set +a; MVE_USAGE_LOG=off /opt/mve/current/.venv/bin/python /tmp/canli_gevsetme.py'
"""

import asyncio
import json
import time

from fastmcp import Client

from hukuki_mcp import __version__
from hukuki_mcp.server import app

CASES = [
    '"muris muvazaası" "bedel ödenmemesi" "mal kaçırma amacı"',  # yerel aşama
    '"arsa payı düzeltme" "kat mülkiyeti kanunu" iyiniyet "korunmaya değer"',  # canlı aşama
    '"muris muvazaası" "tapu iptal" "mal kaçırma"',  # normal (gevşetme yok)
]


async def main() -> None:
    async with Client(app) as client:
        print("surum:", __version__, "| arac sayisi:", len(await client.list_tools()))
        for query in CASES:
            started = time.time()
            res = await client.call_tool("ictihat_ara", {"query": query, "limit": 10})
            out = res.data or res.structured_content or json.loads(res.content[0].text)
            rx = out.get("relaxation") or {}
            print(f"n={len(out.get('results', []))} relaxed={out.get('relaxed')} asama={rx.get('asama')} "
                  f"partial={out.get('partial')} {time.time() - started:.1f} sn | {query[:50]}")


asyncio.run(main())
