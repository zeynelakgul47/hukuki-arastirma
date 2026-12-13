"""Protocol-side compaction: one copy, no duplicate tools, legal content intact."""

import json

import pytest
from fastmcp import Client, FastMCP

from hukuki_mcp.compact import HIDDEN_TOOLS, CompactResponses, compact


def test_compact_keeps_legal_fields_and_flags():
    result = {
        "results": [
            {
                "id": "yargitay:1", "document_id": "1", "court": "9. Hukuk Dairesi",
                "esas_no": "2020/1", "karar_no": "", "karar_tarihi": "2020-01-01",
                "score": -12.5, "fusion_score": 0.016, "quality_note": "", "source_url": None,
                "origin": "yerel", "origins": ["yerel"], "mevzuat_atif": [],
                "snippet": {"text": "Davada kira...", "start": 0, "end": 14, "matched_terms": ["kira"]},
            }
        ],
        "partial": False, "has_more": False, "errors": [], "page": 1,
        "freshness": {"status": "checked", "newer_live_ids": [], "note": "Uyarı metni."},
    }
    out = compact(result)
    hit = out["results"][0]
    assert hit == {
        "id": "yargitay:1", "court": "9. Hukuk Dairesi", "esas_no": "2020/1",
        "karar_tarihi": "2020-01-01", "origin": "yerel", "mevzuat_atif": [],
        "snippet": {"text": "Davada kira...", "start": 0, "end": 14, "matched_terms": ["kira"]},
    }
    assert out["partial"] is False and out["errors"] == [] and out["has_more"] is False
    assert out["freshness"] == result["freshness"]
    # Different origins are information and stay.
    assert compact({"origin": "yerel", "origins": ["yerel", "canli"]})["origins"] == ["yerel", "canli"]
    # A document_id that is not the id's suffix stays.
    assert compact({"id": "x:1", "document_id": "2"})["document_id"] == "2"


@pytest.mark.asyncio
async def test_protocol_sends_one_text_copy_and_hides_duplicates():
    app = FastMCP("t")

    @app.tool()
    def ictihat_ara() -> dict:
        return {"results": [{"id": "yargitay:1", "document_id": "1", "score": 1.0, "text": "metin"}],
                "partial": False, "error": None}

    @app.tool()
    def search_bedesten_unified() -> dict:
        return {"x": 1}

    app.add_middleware(CompactResponses())
    async with Client(app) as client:
        tools = await client.list_tools()
        assert [t.name for t in tools] == ["ictihat_ara"]
        assert tools[0].outputSchema is None
        result = await client.call_tool("ictihat_ara", {})
        assert result.structured_content is None and len(result.content) == 1
        assert json.loads(result.content[0].text) == {
            "results": [{"id": "yargitay:1", "text": "metin"}], "partial": False,
        }
        with pytest.raises(Exception):
            await client.call_tool("search_bedesten_unified", {})
    # Internal callers still reach hidden tools with full results.
    tool = (await app.get_tools())["search_bedesten_unified"]
    assert (await tool.run({})).structured_content == {"x": 1}


@pytest.mark.asyncio
async def test_real_server_lists_only_mve_tools():
    from hukuki_mcp.server import app

    async with Client(app) as client:
        names = {t.name for t in await client.list_tools()}
    assert not names & HIDDEN_TOOLS
    assert {"ictihat_ara", "ictihat_getir", "kurum_karari_ara", "kurum_karari_getir",
            "mevzuat_ara", "kaynak_durumu", "search_emsal_detailed_decisions"} <= names
    # Hidden institution tools keep their real schemas for kaynak_durumu(kurum=...).
    assert "search_rekabet_kurumu_decisions" in await app.get_tools()
