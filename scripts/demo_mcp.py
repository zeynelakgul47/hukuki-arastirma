"""Run an MCP search against one synthetic record in a temporary local index."""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.parquet as pq
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from hukuki_mcp.index import ArchiveIndex


async def demo(root: Path) -> None:
    corpus = root / "corpus"
    source = corpus / "yargitay"
    source.mkdir(parents=True)
    data = root / "data"
    document = {
        "id": "yargitay:1",
        "source": "yargitay",
        "document_id": "1",
        "court": "Demo Dairesi",
        "esas_no": "2000/1",
        "karar_no": "2000/2",
        "karar_tarihi": "2000-01-01",
        "text": "Kurgusal demo belgesi. Kira uyuşmazlığında tahliye taahhüdü örneği.",
    }
    pq.write_table(pa.Table.from_pylist([document]), source / "demo.parquet")
    ArchiveIndex(data / "arsiv-index.sqlite").build(corpus, progress=lambda _: None)

    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "hukuki_mcp"],
        env={
            "HUKUKI_DATA_DIR": str(data),
            "HUKUKI_ARSIV_DIR": str(corpus),
            "MVE_USAGE_LOG": "off",
        },
    )
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            result = await session.call_tool(
                "arsiv_ara", {"kelimeler": ["tahliye"], "yontem": "kelime", "limit": 1}
            )
            if result.isError:
                raise RuntimeError(f"MCP arama hatasi: {result.content}")
            payload = result.structuredContent or json.loads(result.content[0].text)
            ids = [row["id"] for row in payload["results"]]
            if ids != [document["id"]]:
                raise RuntimeError(f"Beklenmeyen arama sonucu: {ids}")
            print(f"MCP STDIO: {len(tools.tools)} arac, {len(ids)} kurgusal belge.")
            print(json.dumps(payload["results"][0], ensure_ascii=True, indent=2))


if __name__ == "__main__":
    with TemporaryDirectory(prefix="mve-demo-") as directory:
        asyncio.run(demo(Path(directory)))
