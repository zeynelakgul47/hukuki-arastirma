import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp import Client

from hukuki_mcp.cache import IctihatCache


@pytest.fixture(autouse=True)
def full_tool_results(monkeypatch):
    """These tests check each tool's full result; test_compact covers the
    protocol-side compaction separately."""
    from hukuki_mcp import server
    from hukuki_mcp.compact import CompactResponses

    monkeypatch.setattr(
        server.app,
        "middleware",
        [m for m in server.app.middleware if not isinstance(m, CompactResponses)],
    )


_TBK_6098_NORMALIZED_TREE = (
    Path(__file__).parent / "fixtures" / "tbk-6098-normalized-tree.json"
)
_TBK_6098_FIXTURE_FILE_SHA256 = (
    "424b837790f5c891ea3003981bbeb84907f0e0923c033992d410fd025d2ad339"
)
_TBK_6098_FIXTURE_CANONICAL_SHA256 = (
    "a283dfe3162e39e04268251374efb05256e7923b9cbb4c620b03a765ed51fdd2"
)


@pytest.mark.asyncio
async def test_failed_legislation_does_not_change_hash(monkeypatch, tmp_path):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    cache.remember_mevzuat("1", None, None, "original")

    class Source:
        async def get_document_content(self, identity):
            return SimpleNamespace(
                content="", mime_type="text/html", error_message="upstream_failed"
            )

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        r = await client.call_tool("mevzuat_getir", {"mevzuat_id": "1"})
        assert r.data["live"] is False and r.data["error_message"] == "upstream_failed"
    assert cache.remember_mevzuat("1", None, None, "next") == "original"


@pytest.mark.asyncio
async def test_hash_migration_not_reported_as_law_change_and_passage_is_exact(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    cache.remember_mevzuat("1", None, None, "old-html-hash")

    class Source:
        content = "Başlangıç. " + ("uzun metin " * 100) + "TAHLİYE hükmü."

        async def get_document_content(self, identity):
            return SimpleNamespace(
                content=self.content, mime_type="text/plain", error_message=None
            )

    source = Source()
    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", source)
    async with Client(server.app) as client:
        r = await client.call_tool(
            "mevzuat_getir", {"mevzuat_id": "1", "page_size": 1000}
        )
        assert (
            not r.data["text_changed_since_last_fetch"]
            and r.data["hash_baseline_migrated"]
            and r.data["has_more"]
        )
        r = await client.call_tool(
            "mevzuat_icinde_ara", {"mevzuat_id": "1", "keyword": "tahliye"}
        )
        h = r.data["hits"][0]
        assert (
            "TAHLİYE" in h["text"]
            and source.content[h["start"] : h["end"]] == h["text"]
        )
        r = await client.call_tool("mevzuat_getir", {"mevzuat_id": "1"})
        assert not r.data["text_changed_since_last_fetch"]
        source.content += " Yeni hüküm."
        r = await client.call_tool("mevzuat_getir", {"mevzuat_id": "1"})
        assert r.data["text_changed_since_last_fetch"]


class _Node:
    def __init__(self, madde_id, madde_no, baslik, children=None):
        self._dump = {
            "madde_id": madde_id,
            "madde_no": madde_no,
            "title": None,
            "description": None,
            "madde_baslik": baslik,
            "gerekce_id": None,
            "children": children or [],
        }

    def model_dump(self, by_alias=False):
        return dict(self._dump, children=list(self._dump["children"]))


@pytest.mark.asyncio
async def test_mevzuat_outline_flattens_tree_and_madde_serves_text(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")

    class Source:
        async def get_article_tree(self, identity):
            assert identity == "mevzuatgov:kanun:5:6098"
            return (
                [
                    _Node("m350", 350, "Gereksinim nedeniyle fesih"),
                    _Node("gecici1", None, "Geçici madde", [_Node("m-g1", 1, "Alt bent")]),
                ],
                None,
            )

        async def get_article_content(self, identity):
            assert identity == "m350"
            return SimpleNamespace(
                content="<p>Gereksinim samimi olmalıdır.</p>",
                mime_type="text/html",
                error_message=None,
            )

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        outline = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "mevzuatgov:kanun:5:6098"}
        )
        assert outline.data["has_outline"] and outline.data["total"] == 3
        assert set(outline.data) == {
            "mevzuat_id",
            "outline",
            "total",
            "has_outline",
            "error_message",
            "live",
            "has_more",
            "resmi_gazete_kontrolu",  # 0.4.26: yerel RG fihristinden değişiklik uyarısı
        }
        assert outline.data["has_more"] is False and "sira" not in outline.data["outline"][0]
        first = outline.data["outline"][0]
        assert first["madde_id"] == "m350" and first["depth"] == 0
        assert outline.data["outline"][2]["depth"] == 1
        madde = await client.call_tool("mevzuat_madde_getir", {"madde_id": "m350"})
        assert madde.data["live"] and "samimi" in madde.data["text"]
        assert not madde.data["text_changed_since_last_fetch"]
        madde = await client.call_tool("mevzuat_madde_getir", {"madde_id": "m350"})
        assert not madde.data["text_changed_since_last_fetch"]


@pytest.mark.asyncio
async def test_outline_filter_matches_exact_number_and_keeps_article_fetch_unchanged(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    tree = [
        _Node(
            None,
            None,
            "BİRİNCİ BÖLÜM — başlıkta 420 geçiyor",
            [
                _Node("article-42", 42, "Kırk iki"),
                _Node("article-420", 420, "Dört yüz yirmi"),
                _Node("article-4200", 4200, "Dört bin iki yüz"),
            ],
        )
    ]
    body = "Madde metni. " * 190

    class Source:
        async def get_article_tree(self, identity):
            assert identity == "law-real-id"
            return tree, None

        async def get_article_content(self, identity):
            assert identity == "article-420"
            return SimpleNamespace(
                content=body, mime_type="text/plain", error_message=None
            )

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        full = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law-real-id"}
        )
        filtered = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law-real-id", "madde_no": "420"}
        )
        legacy_ids = [
            row["madde_id"]
            for row in full.data["outline"]
            if row["madde_no"] == 420
        ]
        assert legacy_ids == ["article-420"]
        assert filtered.data["match_status"] == "matched"
        assert filtered.data["scan_complete"] is True
        assert filtered.data["candidate_count"] == 1
        assert filtered.data["candidates"][0]["madde_id"] == legacy_ids[0]
        assert filtered.data["candidates"][0]["context"][0]["baslik"].startswith(
            "BİRİNCİ BÖLÜM"
        )

        async def get_all_pages(madde_id):
            pages = []
            page = 1
            first_hash = None
            total_pages = None
            while True:
                result = await client.call_tool(
                    "mevzuat_madde_getir",
                    {"madde_id": madde_id, "page": page, "page_size": 1000},
                )
                data = result.data
                assert data["page"] == page
                assert data["total_pages"] == 3
                assert data["total_characters"] == len(body)
                assert data["error_message"] is None
                first_hash = first_hash or data["sha256"]
                total_pages = total_pages or data["total_pages"]
                assert data["sha256"] == first_hash
                assert data["total_pages"] == total_pages
                pages.append(data["text"])
                if not data["has_more"]:
                    break
                page += 1
            assert page == total_pages
            return "".join(pages), first_hash, total_pages

        filtered_text, filtered_hash, filtered_total = await get_all_pages(
            filtered.data["candidates"][0]["madde_id"]
        )
        legacy_text, legacy_hash, legacy_total = await get_all_pages(legacy_ids[0])
        assert filtered_text == legacy_text == body
        assert filtered_hash == legacy_hash
        assert filtered_total == legacy_total == 3


@pytest.mark.asyncio
async def test_outline_filter_does_not_confuse_similar_or_typed_numbers(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    tree = [
        _Node("n42", 42, "başlıkta 4200 bulunuyor"),
        _Node("n420", 420, "normal"),
        _Node("n4200", 4200, "normal"),
        _Node("n420a", "420/a", "harf ekli"),
        _Node("ek420", "Ek Madde 420", "ek"),
        _Node("gecici420", "Geçici Madde 420", "geçici"),
        _Node("n421", 421, "420 ile ilgili başlık"),
    ]

    class Source:
        async def get_article_tree(self, identity):
            return tree, None

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        expected = {
            "42": "n42",
            "420": "n420",
            "4200": "n4200",
            "420/A": "n420a",
            "Ek Madde 420": "ek420",
            "Geçici Madde 420": "gecici420",
        }
        for requested, identity in expected.items():
            result = await client.call_tool(
                "mevzuat_outline",
                {"mevzuat_id": "law", "madde_no": requested},
            )
            assert result.data["match_status"] == "matched"
            assert [row["madde_id"] for row in result.data["candidates"]] == [identity]


@pytest.mark.asyncio
async def test_outline_filter_uses_source_type_context_for_nested_articles(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    tree = [
        {
            "madde_id": "ek-group",
            "madde_no": "Ek Madde",
            "madde_baslik": "Başlık metni filtre türünü belirlemez",
            "children": [{"madde_id": "ek-420", "madde_no": 420}],
        },
        {
            "madde_id": "gecici-group",
            "madde_no": "Geçici Madde",
            "children": [{"madde_id": "gecici-420", "madde_no": 420}],
        },
        {
            "madde_id": "mukerrer-group",
            "madde_no": "Mükerrer Madde",
            "children": [{"madde_id": "mukerrer-420", "madde_no": 420}],
        },
        {"madde_id": "normal-420", "madde_no": 420},
    ]

    class Source:
        async def get_article_tree(self, identity):
            return tree, None

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        expected = {
            "420": ("normal-420", "normal"),
            "Ek Madde 420": ("ek-420", "ek"),
            "Geçici Madde 420": ("gecici-420", "gecici"),
            "Mükerrer Madde 420": ("mukerrer-420", "mukerrer"),
        }
        for requested, (identity, kind) in expected.items():
            result = await client.call_tool(
                "mevzuat_outline", {"mevzuat_id": "law", "madde_no": requested}
            )
            assert result.data["match_status"] == "matched"
            candidate = result.data["candidates"][0]
            assert candidate["madde_id"] == identity
            assert candidate["madde_type"] == kind
            if kind == "normal":
                assert candidate["context"] == []
            else:
                assert candidate["context"][-1]["madde_type_context"] == kind
                assert candidate["context"][-1]["node_role"] == "unnumbered_type_group"


@pytest.mark.asyncio
async def test_outline_filter_distinguishes_numbered_articles_from_type_groups(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    tree = [
        {
            "madde_id": "gecici-group",
            "madde_no": "Geçici Madde",
            "children": [{"madde_id": "group-gecici-7", "madde_no": 7}],
        },
        {
            "madde_id": "gecici-1",
            "madde_no": "Geçici Madde 1",
            "children": [
                {
                    "madde_id": "nested-2",
                    "madde_no": 2,
                    "children": [{"madde_id": "nested-3", "madde_no": 3}],
                }
            ],
        },
        {"madde_id": "independent-2", "madde_no": 2},
        {
            "madde_id": "ek-group",
            "madde_no": "Ek Madde",
            "children": [{"madde_id": "group-ek-8", "madde_no": 8}],
        },
        {
            "madde_id": "ek-6",
            "madde_no": "Ek Madde 6",
            "children": [{"madde_id": "nested-ek-9", "madde_no": 9}],
        },
        {
            "madde_id": "mukerrer-group",
            "madde_no": "Mükerrer Madde",
            "children": [{"madde_id": "group-mukerrer-10", "madde_no": 10}],
        },
        {
            "madde_id": "mukerrer-8",
            "madde_no": "Mükerrer Madde 8",
            "children": [{"madde_id": "nested-mukerrer-11", "madde_no": 11}],
        },
    ]

    class Source:
        async def get_article_tree(self, identity):
            return tree, None

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        for requested, identity in {
            "Geçici Madde 7": "group-gecici-7",
            "Ek Madde 8": "group-ek-8",
            "Mükerrer Madde 10": "group-mukerrer-10",
            "Geçici Madde 1": "gecici-1",
        }.items():
            result = await client.call_tool(
                "mevzuat_outline", {"mevzuat_id": "law", "madde_no": requested}
            )
            assert result.data["match_status"] == "matched"
            assert [row["madde_id"] for row in result.data["candidates"]] == [identity]

        shallow = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "2"}
        )
        deep = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "3"}
        )
        nested_ek = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "9"}
        )
        nested_mukerrer = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "11"}
        )

    assert shallow.data["match_status"] == "incomplete_scan"
    assert shallow.data["scan_complete"] is False
    assert "numbered_article_descendant" in shallow.data["scan_reasons"]
    assert {row["madde_id"] for row in shallow.data["candidates"]} == {
        "nested-2",
        "independent-2",
    }
    nested = next(row for row in shallow.data["candidates"] if row["madde_id"] == "nested-2")
    assert nested["madde_type"] == "unknown"
    assert nested["match_confidence"] == "numbered_article_descendant"
    assert nested["context"][-1]["madde_id"] == "gecici-1"
    assert nested["context"][-1]["node_role"] == "numbered_article"
    assert nested["context"][-1]["madde_type_context"] == "gecici"

    for result, identity in (
        (deep, "nested-3"),
        (nested_ek, "nested-ek-9"),
        (nested_mukerrer, "nested-mukerrer-11"),
    ):
        assert result.data["match_status"] == "incomplete_scan"
        assert result.data["scan_complete"] is False
        assert "numbered_article_descendant" in result.data["scan_reasons"]
        candidate = result.data["candidates"][0]
        assert candidate["madde_id"] == identity
        assert candidate["madde_type"] == "unknown"
        assert candidate["match_confidence"] == "numbered_article_descendant"


@pytest.mark.asyncio
async def test_outline_filter_marks_missing_number_ids_and_invalid_branches_incomplete(
    monkeypatch, tmp_path
):
    import copy

    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    tree = [
        {
            "madde_id": None,
            "madde_no": None,
            "madde_baslik": "Meşru bölüm başlığı",
            "children": [{"madde_id": "target-420", "madde_no": 420}],
        },
        {"madde_id": "opaque-id", "madde_no": "", "children": []},
        {"madde_id": "bad-children", "madde_no": 421, "children": {}},
        99,
    ]
    before = copy.deepcopy(tree)

    class Source:
        async def get_article_tree(self, identity):
            return tree, None

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        matched = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
        missing = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "422"}
        )
    assert matched.data["match_status"] == "incomplete_scan"
    assert [row["madde_id"] for row in matched.data["candidates"]] == ["target-420"]
    assert matched.data["scan_complete"] is False
    assert set(matched.data["scan_reasons"]) >= {
        "node_id_without_madde_no",
        "invalid_children_type",
        "invalid_node",
    }
    assert missing.data["match_status"] == "incomplete_scan"
    assert missing.data["candidate_count"] == 0
    assert tree == before


@pytest.mark.asyncio
async def test_outline_filter_marks_identified_unnumbered_group_incomplete(
    monkeypatch, tmp_path
):
    import copy

    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    tree = [
        {
            "madde_id": "opaque-section",
            "madde_no": "",
            "children": [{"madde_id": "target-420", "madde_no": 420}],
        }
    ]
    before = copy.deepcopy(tree)

    class Source:
        async def get_article_tree(self, identity):
            return tree, None

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        result = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
    assert result.data["match_status"] == "incomplete_scan"
    assert result.data["scan_complete"] is False
    assert "node_id_without_madde_no" in result.data["scan_reasons"]
    assert [row["madde_id"] for row in result.data["candidates"]] == ["target-420"]
    assert tree == before


@pytest.mark.asyncio
async def test_outline_filter_accepts_documented_empty_terminal_branches(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    tree = [
        {"madde_id": "missing-children", "madde_no": 419},
        {"madde_id": "none-children", "madde_no": 420, "children": None},
        {"madde_id": "tuple-children", "madde_no": 421, "children": ()},
    ]

    class Source:
        async def get_article_tree(self, identity):
            return tree, None

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        result = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
    assert result.data["match_status"] == "matched"
    assert result.data["scan_complete"] is True
    assert result.data["candidates"][0]["madde_id"] == "none-children"


@pytest.mark.asyncio
async def test_outline_filter_keeps_unknown_typed_context_as_candidate_not_match(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    tree = [
        {
            "madde_id": "unknown-group",
            "madde_no": "Ek? Madde",
            "children": [{"madde_id": "maybe-420", "madde_no": 420}],
        }
    ]

    class Source:
        async def get_article_tree(self, identity):
            return tree, None

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        result = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
    assert result.data["match_status"] == "incomplete_scan"
    assert result.data["candidate_count"] == 1
    candidate = result.data["candidates"][0]
    assert candidate["madde_id"] == "maybe-420"
    assert candidate["madde_type"] == "unknown"
    assert candidate["match_confidence"] == "context_uncertain"
    assert candidate["context"][-1]["madde_type_context"] == "unknown"


@pytest.mark.asyncio
async def test_outline_filter_reports_ambiguity_and_source_tree_only_miss(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")

    class Source:
        async def get_article_tree(self, identity):
            return [
                _Node("duplicate-a", 420, "A"),
                _Node("duplicate-b", 420, "B"),
                _Node("near", 421, "Yakın numara"),
            ], None

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        ambiguous = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
        assert ambiguous.data["match_status"] == "ambiguous"
        assert ambiguous.data["candidate_count"] == 2
        assert {row["madde_id"] for row in ambiguous.data["candidates"]} == {
            "duplicate-a",
            "duplicate-b",
        }
        missing = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "422"}
        )
        assert missing.data["match_status"] == "not_found"
        assert missing.data["scan_complete"] is True
        assert "hukuken bulunmadığı" in missing.data["note"]


@pytest.mark.asyncio
async def test_outline_filter_rejects_unknown_formats_and_does_not_guess(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")

    class Source:
        calls = 0

        async def get_article_tree(self, identity):
            self.calls += 1
            return [
                _Node("normal", 420, "normal"),
                _Node("unknown-format", "420 (geçici)", "kaynak biçimi tanınmıyor"),
            ], None

    source = Source()
    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", source)
    async with Client(server.app) as client:
        invalid_filter = await client.call_tool(
            "mevzuat_outline",
            {"mevzuat_id": "law", "madde_no": "420 (geçici)"},
        )
        assert invalid_filter.data["match_status"] == "unrecognized_filter_format"
        assert invalid_filter.data["source_status"] == "not_queried"
        assert source.calls == 0

        incomplete = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
        assert incomplete.data["match_status"] == "incomplete_scan"
        assert incomplete.data["candidate_count"] == 1
        assert incomplete.data["scan_complete"] is False
        assert "unrecognized_source_number_format" in incomplete.data["scan_reasons"]


@pytest.mark.asyncio
async def test_outline_filter_distinguishes_empty_tree_error_and_timeout(
    monkeypatch, tmp_path
):
    import asyncio

    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")

    class Source:
        mode = "empty"

        async def get_article_tree(self, identity):
            if self.mode == "empty":
                return [], None
            if self.mode == "malformed":
                return {"children": []}, None
            if self.mode == "error":
                return [], "upstream_unavailable"
            raise asyncio.TimeoutError()

    source = Source()
    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", source)
    async with Client(server.app) as client:
        empty = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
        assert empty.data["match_status"] == "source_tree_missing"
        assert empty.data["source_status"] == "empty"
        assert empty.data["live"] is True

        source.mode = "malformed"
        malformed = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
        assert malformed.data["match_status"] == "source_tree_unusable"
        assert malformed.data["scan_complete"] is False

        source.mode = "error"
        error = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
        assert error.data["match_status"] == "source_error"
        assert error.data["error_message"] == "upstream_unavailable"

        source.mode = "timeout"
        timeout = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
        assert timeout.data["match_status"] == "source_timeout"
        assert timeout.data["error_message"] == "upstream_timeout"


@pytest.mark.asyncio
async def test_outline_filter_marks_depth_limit_and_preserves_source_tree(
    monkeypatch, tmp_path
):
    import copy

    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")
    deep = {"madde_id": "too-deep", "madde_no": 420, "madde_baslik": "420"}
    for index in reversed(range(13)):
        deep = {
            "madde_id": f"parent-{index}",
            "madde_no": None,
            "maddeBaslik": f"Bölüm {index}",
            "children": [deep],
        }
    tree = [
        {"madde_id": "regular", "madde_no": 420, "madde_baslik": "Normal"},
        deep,
    ]
    before = copy.deepcopy(tree)

    class Source:
        async def get_article_tree(self, identity):
            return tree, None

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        result = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "law", "madde_no": "420"}
        )
    assert result.data["match_status"] == "incomplete_scan"
    assert result.data["candidate_count"] == 1
    assert result.data["candidates"][0]["madde_id"] == "regular"
    assert result.data["scan_complete"] is False
    assert "depth_limit" in result.data["scan_reasons"]
    assert tree == before


@pytest.mark.asyncio
async def test_mevzuat_outline_reports_missing_tree_and_madde_errors(
    monkeypatch, tmp_path
):
    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")

    class Source:
        async def get_article_tree(self, identity):
            return ([], None)

        async def get_article_content(self, identity):
            return SimpleNamespace(
                content="", mime_type="text/html", error_message="not_found"
            )

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        outline = await client.call_tool("mevzuat_outline", {"mevzuat_id": "x"})
        assert outline.data["has_outline"] is False and outline.data["live"] is True
        madde = await client.call_tool("mevzuat_madde_getir", {"madde_id": "y"})
        assert madde.data["live"] is False


@pytest.mark.asyncio
async def test_mevzuat_timeouts_empty_ids_and_page_overflow_are_dicts(
    monkeypatch, tmp_path
):
    import asyncio

    from hukuki_mcp import server

    cache = IctihatCache(tmp_path / "cache.sqlite")

    class Source:
        async def get_document_content(self, identity):
            raise asyncio.TimeoutError()

        async def get_article_tree(self, identity):
            raise asyncio.TimeoutError()

        async def get_article_content(self, identity):
            return SimpleNamespace(
                content="kısa madde metni", mime_type="TEXT/HTML", error_message=None
            )

    monkeypatch.setattr(server, "CACHE", cache)
    monkeypatch.setattr(server, "_mevzuat_client", Source())
    async with Client(server.app) as client:
        r = await client.call_tool("mevzuat_getir", {"mevzuat_id": "1"})
        assert r.data["live"] is False and r.data["error_message"] == "upstream_timeout"
        r = await client.call_tool(
            "mevzuat_icinde_ara", {"mevzuat_id": "1", "keyword": "x"}
        )
        assert r.data["live"] is False and r.data["hits"] == []
        r = await client.call_tool("mevzuat_outline", {"mevzuat_id": "1"})
        assert r.data["live"] is False and r.data["has_outline"] is False
        # TEXT/HTML büyük harf de strip edilir
        r = await client.call_tool("mevzuat_madde_getir", {"madde_id": "m1"})
        assert r.data["live"] and "kısa madde" in r.data["text"]
        # Olmayan sayfa istisna değil dict döner
        r = await client.call_tool(
            "mevzuat_madde_getir", {"madde_id": "m1", "page": 99}
        )
        assert r.data["live"] and r.data["text"] is None
        for tool, args in (
            ("mevzuat_getir", {"mevzuat_id": "   "}),
            ("mevzuat_icinde_ara", {"mevzuat_id": "   ", "keyword": "x"}),
            ("mevzuat_outline", {"mevzuat_id": "  "}),
            ("mevzuat_madde_getir", {"madde_id": " "}),
        ):
            with pytest.raises(Exception, match="boş olamaz"):
                await client.call_tool(tool, args)


@pytest.mark.asyncio
async def test_real_tbk_tree_filter_is_offline_and_preserves_incomplete_context(
    monkeypatch, tmp_path
):
    """Exercise the public MCP tool path against the frozen real-source tree."""
    import httpx

    from hukuki_mcp import server
    from bedesten_models import BedMaddeNode

    fixture_bytes = _TBK_6098_NORMALIZED_TREE.read_bytes()
    assert hashlib.sha256(fixture_bytes).hexdigest() == _TBK_6098_FIXTURE_FILE_SHA256
    fixture_payload = json.loads(fixture_bytes)
    canonical = json.dumps(
        fixture_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    assert hashlib.sha256(canonical).hexdigest() == _TBK_6098_FIXTURE_CANONICAL_SHA256
    nodes = [BedMaddeNode.model_validate(node) for node in fixture_payload]
    source_payload_before = json.loads(json.dumps(fixture_payload))

    class OfflineSource:
        tree_calls = 0

        async def get_article_tree(self, identity):
            self.tree_calls += 1
            assert identity == "103273"
            return nodes, None

        def __getattr__(self, name):
            raise AssertionError(f"unexpected source operation: {name}")

    async def network_forbidden(*args, **kwargs):
        raise AssertionError("network access is forbidden in this fixture test")

    source = OfflineSource()
    monkeypatch.setattr(httpx.AsyncClient, "post", network_forbidden)
    monkeypatch.setattr(server, "CACHE", IctihatCache(tmp_path / "cache.sqlite"))
    monkeypatch.setattr(server, "_mevzuat_client", source)

    async with Client(server.app) as client:
        tool = next(item for item in await client.list_tools() if item.name == "mevzuat_outline")
        schema = tool.model_dump(by_alias=True)
        assert "madde_no" in schema["inputSchema"]["properties"]

        full = await client.call_tool("mevzuat_outline", {"mevzuat_id": "103273"})
        rows, page, pages = list(full.data["outline"]), full.data, 1
        while page["has_more"]:  # 677 satır 200'lük parçalarla gelir; imleçle eksiksiz toplanır
            assert page["partial"] is True and "baslangic=" in page["note"]
            page = (
                await client.call_tool(
                    "mevzuat_outline", {"mevzuat_id": "103273", "baslangic": page["next_baslangic"]}
                )
            ).data
            rows += page["outline"]
            pages += 1
        filtered = await client.call_tool(
            "mevzuat_outline", {"mevzuat_id": "103273", "madde_no": "420"}
        )

    assert source.tree_calls == 2 + pages - 1
    assert full.data["total"] == 677 and pages == 4 and len(full.data["outline"]) == 200
    assert len(rows) == 677 and all("sira" not in row for row in rows)
    assert [row["madde_id"] for row in rows if row["madde_no"] == 420] == ["1661525"]
    assert filtered.data["candidate_count"] == 1
    assert filtered.data["candidates"][0]["madde_id"] == "1661525"
    assert [entry["madde_id"] for entry in filtered.data["candidates"][0]["context"]] == [
        "1661443",
        "1661446",
    ]
    assert filtered.data["match_status"] == "incomplete_scan"
    assert filtered.data["scan_complete"] is False
    assert filtered.data["scan_reasons"] == ["node_id_without_madde_no"]
    assert fixture_payload == source_payload_before
