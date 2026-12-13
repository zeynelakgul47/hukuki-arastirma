"""HTTP / Streamable MCP for Grok.com and ChatGPT custom connectors."""

from __future__ import annotations

import asyncio
import os

from starlette.responses import JSONResponse
from starlette.routing import Route

from hukuki_mcp.index import ArchiveIndex
from hukuki_mcp.server import get_mcp_app

from . import __version__

mcp = get_mcp_app()
app = mcp.http_app(path="/mcp")


async def health(request):
    status = await asyncio.to_thread(ArchiveIndex().status)
    return JSONResponse(
        {
            "service": "MVE",
            "version": __version__,
            "ok": True,
            "archive": {
                k: status.get(k) for k in ("ready", "complete", "indexed", "expected")
            },
        }
    )


app.routes.append(Route("/health", health))


def run_http() -> None:
    import uvicorn

    host = os.getenv("HOST", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError(
            "Yerel sürüm yalnız bu bilgisayarda dinler. Dış erişim için kimlik doğrulamalı dağıtım ayrıca kurulmalıdır."
        )
    port = int(os.getenv("HUKUKI_PORT", "8765"))
    uvicorn.run("hukuki_mcp.asgi:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    run_http()
