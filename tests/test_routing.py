import pytest

from hukuki_mcp.research import Research
from hukuki_mcp.upstream import date_boundary


def test_turkish_date_boundary_includes_local_midnight_and_historical_offset():
    assert date_boundary("2026-07-02") == "2026-07-01T21:00:00.000Z"
    assert date_boundary("2026-07-02", end=True) == "2026-07-02T20:59:59.999Z"
    assert date_boundary("2010-01-01") == "2009-12-31T22:00:00.000Z"


class Index:
    def __init__(self, complete=True, hits=None):
        self.complete = complete
        self.hits = hits or []
        self.calls = []

    def search(self, query, **args):
        self.calls.append((query, args))
        return {
            "results": self.hits,
            "coverage": {"complete": self.complete},
            "has_more": False,
        }


@pytest.mark.asyncio
async def test_only_local_never_calls_network_even_incomplete():
    async def forbidden(*a, **kw):
        raise AssertionError("network")

    idx = Index(False, [{"id": "yargitay:1", "karar_tarihi": "2010-01-01"}])
    value = await Research(idx, forbidden).search("ıslah", kaynak="yerel")
    assert value["searched"] == ["yerel"] and value["partial"]
    assert value["results"][0]["karar_tarihi"] == "2010-01-01"
    assert idx.calls[0][1]["start"] == ""


@pytest.mark.asyncio
async def test_newest_forces_live_without_arbitrary_cutoff():
    calls = []

    async def live(q, **kw):
        calls.append(kw)
        return {"results": []}

    idx = Index()
    result = await Research(idx, live).search("ıslah", guncellik="en_yeni")
    assert not idx.calls and result["searched"] == ["canli"]
    assert calls[0]["order"] == "tarih" and calls[0]["start"] == ""
    with pytest.raises(ValueError):
        await Research(idx, live).search("ıslah", kaynak="yerel", guncellik="en_yeni")


@pytest.mark.asyncio
async def test_combined_deduplicates_and_preserves_local_on_live_failure():
    idx = Index(
        True,
        [
            {
                "id": "yargitay:1",
                "karar_tarihi": "2010-01-01",
                "snippet": {"text": "pasaj"},
            }
        ],
    )

    async def live(q, **kw):
        return {
            "results": [
                {"id": "yargitay:1", "source_url": "https://example.org/decision/1"}
            ]
        }

    r = await Research(idx, live).search("ıslah", kaynak="birlesik")
    assert len(r["results"]) == 1 and r["results"][0]["origins"] == ["yerel", "canli"]
    assert r["results"][0]["snippet"]["text"] == "pasaj"

    async def fail(q, **kw):
        raise TimeoutError()

    r = await Research(idx, fail).search("ıslah", kaynak="birlesik")
    assert (
        len(r["results"]) == 1
        and r["partial"]
        and r["errors"]["canli"] == "TimeoutError"
    )


@pytest.mark.asyncio
async def test_complete_local_still_checks_live_dates_and_preserves_filters():
    calls = []

    async def live(q, **kw):
        calls.append((q, kw))
        return {"results": [{"id": "yargitay:2", "karar_tarihi": "2026-06-01"}]}

    r = await Research(
        Index(True, [{"id": "yargitay:1", "karar_tarihi": "2010-01-01"}]), live
    ).search("ıslah", limit=1, start="2010-01-01", end="2026-07-01", court="H9")
    assert r["searched"] == ["yerel", "canli"] and not r["partial"]
    assert calls[0][1]["order"] == "tarih" and calls[0][1]["court"] == "H9"
    assert calls[0][1]["start"] == "2010-01-01" and calls[0][1]["end"] == "2026-07-01"
    assert r["freshness"]["newer_live_ids"] == ["yargitay:2"]
    assert r["freshness"]["status"] == "checked"
    assert {h["id"] for h in r["results"]} == {"yargitay:1", "yargitay:2"}


@pytest.mark.asyncio
async def test_alternative_queries_are_bounded_and_keep_constraints():
    calls = []

    async def live(q, **kw):
        calls.append((q, kw))
        return {"results": [{"id": "yargitay:2"}] if q == "gereksinim" else []}

    r = await Research(Index(), live).search(
        "ihtiyaç",
        alternatif_sorgular=["gereksinim", "tahliye"],
        start="2025-01-01",
        sources=["yargitay"],
    )
    assert [c[0] for c in calls] == ["ihtiyaç", "gereksinim"]
    assert all(
        c[1]["start"] == "2025-01-01" and c[1]["sources"] == ["yargitay"] for c in calls
    )
    assert r["query_used"] == "gereksinim" and r["original_query"] == "ihtiyaç"
    with pytest.raises(ValueError):
        await Research(Index(), live).search(
            "kira", alternatif_sorgular=["a", "b", "c"]
        )


@pytest.mark.asyncio
async def test_live_failure_does_not_claim_freshness_or_retry():
    calls = []

    async def fail(q, **kw):
        calls.append(q)
        raise TimeoutError()

    r = await Research(Index(), fail).search("kira", alternatif_sorgular=["tahliye"])
    assert r["freshness"]["status"] == "incomplete" and r["partial"]
    assert calls == ["kira"]


@pytest.mark.asyncio
async def test_invalid_filters_rejected_before_sources_called():
    async def forbidden(*a, **kw):
        raise AssertionError("network")

    engine = Research(Index(), forbidden)
    for args in (
        {"start": "2026-02-30"},
        {"start": "2026-01-01", "end": "2025-01-01"},
        {"sources": []},
    ):
        with pytest.raises(ValueError):
            await engine.search("kira", **args)


@pytest.mark.asyncio
async def test_newer_live_ids_without_local_results_and_idless_hits():
    from hukuki_mcp.research import merge

    async def live(q, **kw):
        return {
            "results": [
                {"id": "yargitay:9", "karar_tarihi": "2026-05-01"},
                {"karar_tarihi": "2026-05-02"},
            ]
        }

    r = await Research(Index(), live).search("kira", kaynak="birlesik")
    assert r["freshness"]["newer_live_ids"] == ["yargitay:9"]
    assert [h["id"] for h in r["results"]] == ["yargitay:9"]
    assert merge([{"no_id": True}], [], "alaka") == []
