"""Offline capacity smoke test. Run on the actual VPS before accepting its plan."""

import asyncio
import json
import os
import platform
import time

from hukuki_mcp.index import ArchiveIndex


async def main():
    from hukuki_mcp.server import get_mcp_app

    tools = await get_mcp_app().get_tools()
    index = ArchiveIndex()
    results = []
    for query, filters in [
        ('"tahliye taahhüdü"', {}),
        ("ıslah hukuki yarar", {}),
        ("", {"esas_no": "2015/139", "karar_no": "2018/316"}),
        ("kira", {"start": "2025-01-01", "order": "tarih"}),
    ]:
        started = time.perf_counter()
        result = await asyncio.to_thread(index.search, query, limit=3, **filters)
        results.append(
            {
                "query": query,
                "filters": filters,
                "seconds": round(time.perf_counter() - started, 3),
                "hits": len(result.get("results", [])),
                "error": result.get("error"),
            }
        )
    peak = None
    if platform.system() == "Linux":
        import resource

        peak = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    report = {
        "os": platform.platform(),
        "cpu_count": os.cpu_count(),
        "pid": os.getpid(),
        "peak_rss_mib": peak,
        "archive": index.status()["indexed"],
        "tool_count": len(tools),
        "queries": results,
        "note": "This is local hardware, not a performance guarantee for a different VPS. No external queries.",
    }
    from hukuki_mcp.config import DATA

    (DATA / "capacity-check.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
