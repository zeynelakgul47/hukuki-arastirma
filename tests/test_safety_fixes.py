"""Court filter word boundaries, Uyuşmazlık SSRF guard, failed-body caching."""

import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastmcp import Client, FastMCP
from test_tools import EmptyIndex, StructuredLive

from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.index import ArchiveIndex
from hukuki_mcp.query import court_matches, failed_document_body
from hukuki_mcp.supplement import Supplement
from hukuki_mcp.tools_v2 import register

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor" / "yargi-mcp"))


@pytest.mark.parametrize(
    "court, wanted, expected",
    [
        ("1. Hukuk Dairesi", "1. Hukuk Dairesi", True),
        ("11. Hukuk Dairesi", "1. Hukuk Dairesi", False),
        ("21. Hukuk Dairesi", "1. Hukuk Dairesi", False),
        ("19. Hukuk Dairesi", "9. Hukuk", False),
        ("9. Hukuk Dairesi", "9. hukuk", True),
        ("İstanbul Bölge Adliye Mahkemesi 12. Hukuk Dairesi", "İstanbul Bölge Adliye Mahkemesi 12. Hukuk Dairesi", True),
        ("İstanbul 2.Fikrî ve Sınaî Haklar Hukuk Mahkemesi", "İstanbul 2. Fikrî", True),
        ("İstanbul Anadolu 4. Asliye Ticaret Mahkemesi", "Asliye Ticaret", True),
        ("Danıştay 15. Daire Başkanlığı", "5. Daire", False),
        ("Danıştay 15. Daire Başkanlığı", "15. Daire", True),
        ("Yargıtay 3. Hukuk Dairesi", "3. Hukuk Dairesi", True),
        ("İstanbul Bölge Adliye Mahkemesi 3. Hukuk Dairesi", "3. Hukuk Dairesi", False),
        ("İstanbul Bölge Adliye Mahkemesi 3. Hukuk Dairesi", "Bölge Adliye Mahkemesi 3. Hukuk", True),
        ("15. Daire", "15. Daire", True),
        ("İdare Dava Daireleri Kurulu", "idare dava", True),
        ("Hukuk Genel Kurulu", "Ceza Genel Kurulu", False),
        (None, "1. Hukuk Dairesi", False),
        ("1. Hukuk Dairesi", "", True),
    ],
)
def test_court_matches_word_boundaries(court, wanted, expected):
    assert court_matches(court, wanted) is expected


def test_archive_court_filter_excludes_similar_numbers(tmp_path):
    root = tmp_path / "input" / "yargitay"
    root.mkdir(parents=True)
    courts = ["1. Hukuk Dairesi", "11. Hukuk Dairesi", "21. Hukuk Dairesi"]
    rows = [
        {
            "id": f"yargitay:{i}",
            "source": "yargitay",
            "document_id": str(i),
            "court": court,
            "esas_no": f"2020/{i}",
            "karar_no": f"2020/{i}",
            "karar_tarihi": "2020-01-01",
            "text": "kira tespiti",
            "mevzuat_atif": [],
        }
        for i, court in enumerate(courts)
    ]
    pq.write_table(pa.Table.from_pylist(rows), root / "train.parquet")
    idx = ArchiveIndex(tmp_path / "idx.sqlite")
    idx.build(root.parent, progress=lambda _: None)
    found = idx.search("kira", court="1. Hukuk Dairesi")["results"]
    assert [r["court"] for r in found] == ["1. Hukuk Dairesi"]
    only_court = idx.search("", court="11. Hukuk Dairesi")["results"]
    assert [r["court"] for r in only_court] == ["11. Hukuk Dairesi"]
    assert len(idx.search("kira", court="Hukuk Dairesi")["results"]) == 3


def test_supplement_court_filter_excludes_similar_numbers(tmp_path):
    store = Supplement(tmp_path / "extra.sqlite")
    store.put("yargitay:1", {"source": "yargitay", "court": "1. Hukuk Dairesi"}, "kira")
    store.put("yargitay:2", {"source": "yargitay", "court": "11. Hukuk Dairesi"}, "kira")
    found = store.search("kira", court="1. Hukuk Dairesi")["results"]
    assert [r["id"] for r in found] == ["yargitay:1"]


def test_archive_status_counts_without_scanning_and_refreshes_on_write(tmp_path):
    import sqlite3

    from hukuki_mcp.archive_sync import ArchiveSync, DecisionCandidate

    root = tmp_path / "input" / "yargitay"
    root.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist([{
        "id": "yargitay:1", "source": "yargitay", "document_id": "1", "court": "1. Hukuk Dairesi",
        "esas_no": "2020/1", "karar_no": "2020/1", "karar_tarihi": "2020-01-01",
        "text": "kira", "mevzuat_atif": [],
    }]), root / "train.parquet")
    idx = ArchiveIndex(tmp_path / "idx.sqlite")
    idx.build(root.parent, progress=lambda _: None)
    assert idx.status()["documents"] == 1
    assert idx.status() is not idx.status()  # callers get copies of the cached value
    sync = ArchiveSync(idx.path, tmp_path / "state.sqlite")
    run_id = sync.start_run()
    sync.stage(run_id, [DecisionCandidate("yargitay", "2", "1. Hukuk Dairesi", "2021/1",
                                          "2021/1", "2021-01-01", "yeni kira")])
    sync.apply(run_id)
    status = ArchiveIndex(idx.path).status()
    with sqlite3.connect(idx.path) as con:
        assert status["documents"] == con.execute("SELECT count(*) FROM docs").fetchone()[0] == 2
    assert idx.status()["documents"] == 2  # the cached instance notices the write


def test_upstream_locks_are_per_site():
    from hukuki_mcp.upstream import site_of

    assert site_of("get_bedesten_document_markdown") == site_of("search_bedesten_unified")
    assert site_of("search_rekabet_kurumu_decisions") != site_of("search_bedesten_unified")
    assert site_of("get_anayasa_document_unified") == "anayasa"


@pytest.mark.parametrize(
    "url",
    [
        "http://kararlar.uyusmazlik.gov.tr/Uploads/2020-1.pdf",
        "https://kararlar.uyusmazlik.gov.tr.evil.example/Uploads/a.pdf",
        "https://127.0.0.1:8766/mcp",
        "https://169.254.169.254/latest/meta-data/",
        "https://kararlar.uyusmazlik.gov.tr/Default.aspx",
        "https://user:pass@kararlar.uyusmazlik.gov.tr/Uploads/a.pdf",
        "https://kararlar.uyusmazlik.gov.tr:8443/Uploads/a.pdf",
        "file:///etc/passwd",
    ],
)
def test_uyusmazlik_rejects_foreign_urls(url):
    from uyusmazlik_mcp_module.client import UyusmazlikApiClient

    with pytest.raises(ValueError):
        UyusmazlikApiClient._checked_document_url(url)


def test_uyusmazlik_accepts_court_uploads():
    from uyusmazlik_mcp_module.client import UyusmazlikApiClient

    checked = UyusmazlikApiClient._checked_document_url("/Uploads/2020-123.pdf")
    assert checked == "https://kararlar.uyusmazlik.gov.tr/Uploads/2020-123.pdf"


@pytest.mark.parametrize(
    "body, failed",
    [
        ("", True),
        (None, True),
        ("   ", True),
        ("Unsupported content type: application/msword. Unable to convert to markdown.", True),
        ("Error converting PDF content: bad", True),
        ("HATA: belge alınamadı", True),
        ("T.C. YARGITAY 9. Hukuk Dairesi ... hata yapılmıştır", False),
    ],
)
def test_failed_document_body(body, failed):
    assert failed_document_body(body) is failed


@pytest.mark.asyncio
async def test_unsupported_body_is_not_cached(tmp_path):
    app = FastMCP("test")
    cache = IctihatCache(tmp_path / "cache.sqlite")
    live = StructuredLive(
        {
            "get_bedesten_document_markdown": {
                "markdown_content": "Unsupported content type: application/msword. Unable to convert to markdown."
            }
        }
    )
    register(app, cache, EmptyIndex(), live)
    async with Client(app) as client:
        result = (
            await client.call_tool("ictihat_getir", {"documentId": "yargitay:42"})
        ).data
    assert result["error"] == "empty_or_failed_document"
    assert not (cache.get_ictihat("42") or {}).get("markdown")


@pytest.mark.asyncio
async def test_previously_cached_failed_body_is_refetched(tmp_path):
    app = FastMCP("test")
    cache = IctihatCache(tmp_path / "cache.sqlite")
    cache.put_ictihat("42", "Unsupported content type: x", {})
    live = StructuredLive(
        {"get_bedesten_document_markdown": {"markdown_content": "Gerçek karar metni"}}
    )
    register(app, cache, EmptyIndex(), live)
    async with Client(app) as client:
        result = (
            await client.call_tool("ictihat_getir", {"documentId": "yargitay:42"})
        ).data
    assert result["text"] == "Gerçek karar metni" and len(live.calls) == 1
