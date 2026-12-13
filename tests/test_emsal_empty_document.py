import asyncio

import httpx
import hukuki_mcp.server  # noqa: F401  (vendor yolunu ekler)


def _client(handler):
    from emsal_mcp_module.client import EmsalApiClient

    client = EmsalApiClient()
    client.http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url=client.BASE_URL
    )
    return client


def test_empty_data_returns_empty_model_instead_of_validation_error():
    client = _client(lambda request: httpx.Response(200, json={"data": None}))
    result = asyncio.run(client.get_decision_document_as_markdown("emsal:1"))
    assert result.markdown_content == ""
    assert result.id == "emsal:1"


def test_tool_reports_empty_document_clearly(monkeypatch):
    import mcp_server_main
    from fastmcp import Client

    from hukuki_mcp.server import app

    monkeypatch.setattr(
        mcp_server_main, "emsal_client_instance",
        _client(lambda request: httpx.Response(200, json={"data": ""})),
    )

    async def scenario():
        async with Client(app) as c:
            r = await c.call_tool("get_emsal_document_markdown", {"id": "emsal:1"}, raise_on_error=False)
            return r

    result = asyncio.run(scenario())
    assert not result.is_error
    text = str(result.structured_content or result.content)
    assert "document_empty" in text
    assert "kanıtlamaz" in text
