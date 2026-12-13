import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "yargi-mcp"))
from bedesten_mcp_module.client import BedestenApiClient


@pytest.mark.asyncio
async def test_bedesten_retries_rate_limit_before_returning_result():
    calls = 0

    async def acquire(max_wait=None):
        assert max_wait == 90.0

    class Bucket:
        def penalize_until(self, deadline):
            del deadline

    Bucket.acquire = staticmethod(acquire)

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    client = BedestenApiClient()
    client._bucket = Bucket()
    client.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        response = await client._post_with_quota_wait("https://test", {"q": "x"}, "test")
        assert response.status_code == 200 and calls == 2
    finally:
        await client.http_client.aclose()
