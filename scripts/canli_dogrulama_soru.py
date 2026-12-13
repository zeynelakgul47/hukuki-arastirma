"""Canlı sürüm doğrulaması (VPS'te mve kullanıcısıyla): sürüm, araç sayısı, arsiv_ara açıklaması, '?' içeren soruyla karma arama.
Gizli değer yazdırmaz. Kullanım: /opt/mve/current/.venv/bin/python canli_dogrulama_soru.py
"""

import asyncio
import json
import sys

from fastmcp import Client

from hukuki_mcp import __version__
from hukuki_mcp.server import app


async def main() -> None:
    async with Client(app) as client:
        tools = await client.list_tools()
        desc = next((t.description for t in tools if t.name == "arsiv_ara"), "")
        print("surum:", __version__, "| arac sayisi:", len(tools), "| aciklamada oneri:", "2-4 kelimeler" in desc)
        soru = "Çek bedelini aldığım için kendi cirosumu çizdim, sonra çeki başka biri bankaya sunup takip başlattı. Bu kişi hamil sayılır mı?"
        res = await client.call_tool("arsiv_ara", {"soru": soru, "kelimeler": ["çizilmiş ciro", "yetkili hamil", "çek"],
                                                    "yontem": "karma", "limit": 3})
        out = res.data or res.structured_content or json.loads(res.content[0].text)
        print("karma | hata:", out.get("error"), "| sonuc:", len(out.get("results", [])))


asyncio.run(main())
sys.exit(0)
