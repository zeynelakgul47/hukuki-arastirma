import sqlite3
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from hukuki_mcp.archive_sync import ArchiveSync, DecisionCandidate
from hukuki_mcp.bedesten_sync import BedestenCollector, _date_boundary
from hukuki_mcp.index import ArchiveIndex


def make_archive(tmp_path):
    root = tmp_path / "corpus" / "yargitay"
    root.mkdir(parents=True)
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "id": "yargitay:100",
                    "source": "yargitay",
                    "document_id": "100",
                    "court": "9. Hukuk Dairesi",
                    "esas_no": "2024/1",
                    "karar_no": "2024/2",
                    "karar_tarihi": "2024-01-01",
                    "text": "Özgün ilk karar metni",
                    "mevzuat_atif": [],
                }
            ]
        ),
        root / "train.parquet",
    )
    archive = ArchiveIndex(tmp_path / "archive.sqlite")
    archive.build(root.parent, progress=lambda _: None)
    return archive


def test_stage_deduplicates_and_apply_is_reversible(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    run_id = sync.start_run("test")
    result = sync.stage(
        run_id,
        [
            DecisionCandidate("yargitay", "100", text="aynı belge"),
            DecisionCandidate(
                "yargitay", "101", "9. Hukuk Dairesi", "2024/1", "2024/2",
                "2024-01-01", "aynı künyeli ayrı belge",
            ),
            DecisionCandidate(
                "yargitay", "102", "9. Hukuk Dairesi", "2025/1", "2025/2",
                "2025-01-01", "Yeni tahliye taahhüdü kararı",
            ),
            DecisionCandidate("yargitay", "103"),
        ],
    )
    assert result == {"new": 1, "duplicate": 2, "review": 0, "needs_content": 1}
    assert sync.apply(run_id) == {"applied": 1, "skipped": 0}
    assert archive.search("tahliye")["results"][0]["id"] == "yargitay:102"
    assert sync.apply(run_id) == {"applied": 0, "skipped": 0}
    assert sync.rollback(run_id) == 1
    assert archive.search("tahliye")["results"] == []
    with sqlite3.connect(archive.path) as con:
        assert con.execute("SELECT count(*) FROM docs").fetchone()[0] == 1


def test_source_day_does_not_advance_until_completed(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    run_id, day, created = sync.open_source_day("yargitay")
    assert created is True
    assert day == "2024-01-02"
    assert sync.open_source_day("yargitay") == (run_id, day, False)
    sync.complete_source_day("yargitay", run_id, day)
    _, next_day, created = sync.open_source_day("yargitay")
    assert created is True
    assert next_day == "2024-01-03"


def test_date_window_uses_turkey_calendar_day():
    assert _date_boundary("2026-06-30", end=False) == "2026-06-29T21:00:00.000Z"
    assert _date_boundary("2026-06-30", end=True) == "2026-06-30T20:59:59.999Z"


@pytest.mark.asyncio
async def test_discovery_is_page_limited_and_keeps_metadata_only():
    def entry(number):
        return SimpleNamespace(
            documentId=str(number), birimAdi="9. Hukuk Dairesi", esasNo="2026/1",
            kararNo=f"2026/{number}", kararTarihi="2026-06-30T21:00:00.000+00:00",
        )

    class FakeClient:
        def __init__(self):
            self.pages = []

        async def search_documents(self, request):
            page = request.data.pageNumber
            self.pages.append(page)
            return SimpleNamespace(
                data=SimpleNamespace(total=21, emsalKararList=[entry(page)])
            )

    client = FakeClient()
    candidates, report = await BedestenCollector(client).discover(
        "yargitay", "2026-06-01", "2026-06-30", max_pages=2, page_size=10
    )
    assert client.pages == [1, 2]
    assert [candidate.id for candidate in candidates] == ["yargitay:1", "yargitay:2"]
    assert report.complete is False
    assert report.reported_total == 21


@pytest.mark.asyncio
async def test_discovery_default_page_size_is_100():
    """Liste sayfası 100: 21 kararlık gün tek istekte, 250 kararlık gün 3 istekte listelenir (07.12.2026)."""
    from hukuki_mcp.bedesten_sync import DISCOVER_PAGE_SIZE

    assert DISCOVER_PAGE_SIZE == 100

    def entry(n):
        return SimpleNamespace(
            documentId=str(n), birimAdi="9. Hukuk Dairesi", esasNo="2026/1",
            kararNo=f"2026/{n}", kararTarihi="2026-06-30T21:00:00.000+00:00",
        )

    class FakeClient:
        def __init__(self):
            self.sizes = []

        async def search_documents(self, request):
            self.sizes.append(request.data.pageSize)
            start = (request.data.pageNumber - 1) * request.data.pageSize
            rows = [entry(n) for n in range(start, min(start + request.data.pageSize, 250))]
            return SimpleNamespace(data=SimpleNamespace(total=250, emsalKararList=rows))

    client = FakeClient()
    candidates, report = await BedestenCollector(client).discover("yargitay", "2026-06-01", "2026-06-01", max_pages=1000)
    assert client.sizes == [100, 100, 100] and report.complete and report.discovered == 250
