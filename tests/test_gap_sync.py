"""Gap-driven sync: late publications, UTC dates, retries, 429 pauses, resume."""

import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from test_archive_sync import make_archive

from hukuki_mcp.archive_sync import ArchiveSync, DecisionCandidate
from bedesten_mcp_module.enums import BIRIM_ADI_MAPPING
from hukuki_mcp import bedesten_sync
from hukuki_mcp.bedesten_sync import BedestenCollector, _turkey_day, court_code
from hukuki_mcp.daily_sync import Budget, months_desc, run


def entry(doc_id, day, court="9. Hukuk Dairesi", item_type="YARGITAYKARARI"):
    # Bedesten reports the decision instant in UTC: Turkish midnight is 21:00Z.
    instant = datetime.fromisoformat(day) - timedelta(hours=3)
    return SimpleNamespace(
        documentId=str(doc_id), birimAdi=court, esasNo=f"2024/{doc_id}",
        kararNo=f"2024/{doc_id}", kararTarihi=instant.isoformat() + ".000+00:00",
        kararTarihiStr="", itemType=item_type,
    )


class FakeBedesten:
    """Lists ``entries`` per Turkey day and serves their texts."""

    def __init__(self, entries, broken=(), rate_limited=0):
        self.entries = list(entries)
        self.broken = set(broken)
        self.rate_limited = rate_limited
        self.searches = 0
        self.requests = []
        self.documents = []

    @staticmethod
    def _day(boundary):
        instant = datetime.fromisoformat(boundary.replace("Z", "+00:00")) + timedelta(hours=3)
        return instant.date().isoformat()

    async def search_documents(self, request):
        self.searches += 1
        data = request.data
        self.requests.append((data.birimAdi, data.pageSize))
        first, last = self._day(data.kararTarihiStart), self._day(data.kararTarihiEnd)
        hits = [e for e in self.entries
                if e.itemType in data.itemTypeList and first <= _turkey_day(e) <= last]
        if data.birimAdi not in ("ALL", "", None):
            hits = [e for e in hits if e.birimAdi == BIRIM_ADI_MAPPING[data.birimAdi]]
        if not hits:
            return SimpleNamespace(data=None)
        start = (data.pageNumber - 1) * data.pageSize
        return SimpleNamespace(
            data=SimpleNamespace(total=len(hits), emsalKararList=hits[start : start + data.pageSize])
        )

    async def get_document_as_markdown(self, document_id):
        if self.rate_limited:
            self.rate_limited -= 1
            request = httpx.Request("POST", "https://bedesten.adalet.gov.tr/x")
            raise httpx.HTTPStatusError(
                "429", request=request, response=httpx.Response(429, request=request)
            )
        self.documents.append(document_id)
        if document_id in self.broken:
            raise httpx.ReadTimeout("timeout")
        return SimpleNamespace(markdown_content=f"Yeni karar metni {document_id}")


async def no_sleep(_):
    return None


def ids(archive_path):
    with sqlite3.connect(archive_path) as con:
        return {r[0] for r in con.execute("SELECT id FROM docs")}


def test_turkey_day_corrects_utc_instant():
    assert _turkey_day(entry(1, "2026-06-30")) == "2026-06-30"
    shown = SimpleNamespace(kararTarihi="2026-06-29T21:00:00.000+00:00", kararTarihiStr="30.06.2026")
    assert _turkey_day(shown) == "2026-06-30"


def test_months_desc_walks_back_and_caps_current_month():
    got = list(months_desc(date(2025, 11, 1), date(2026, 1, 15)))
    assert [m[2] for m in got] == ["2026-01", "2025-12", "2025-11"]
    assert got[0][1] == date(2026, 1, 15) and got[1][1] == date(2025, 12, 31)


def test_cross_court_same_docket_is_a_new_decision(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    run_id = sync.start_run()
    result = sync.stage(
        run_id,
        [DecisionCandidate("yargitay", "201", "Başka Hukuk Dairesi", "2024/1", "2024/2",
                           "2024-01-01", "başka karar")],
    )
    assert result["new"] == 1 and result["review"] == 0
    same = sync.stage(
        run_id,
        [DecisionCandidate("yargitay", "202", "Yargıtay 9. Hukuk Dairesi", "2024/1", "2024/2",
                           "2024-01-01", "aynı karar")],
    )
    assert same["duplicate"] == 1


def test_fetch_error_is_retried_then_becomes_terminal(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    run_id = sync.start_run()
    sync.stage(run_id, [DecisionCandidate("yargitay", "300", karar_tarihi="2024-01-01")])
    assert sync.mark_fetch_error(run_id, "yargitay:300", "ReadTimeout") == "needs_content"
    assert sync.mark_fetch_error(run_id, "yargitay:300", "ReadTimeout") == "needs_content"
    assert sync.mark_fetch_error(run_id, "yargitay:300", "ReadTimeout") == "failed"
    assert sync.unresolved(run_id) == 0


@pytest.mark.asyncio
async def test_gap_run_fills_missing_days_and_late_publications(tmp_path):
    archive = make_archive(tmp_path)  # holds yargitay:100 on 2024-01-01
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(100, "2024-01-01"), entry(101, "2024-01-01"),
                         entry(102, "2024-01-01"), entry(103, "2024-01-02")])
    collector = BedestenCollector(fake)
    report = await run(sync, collector, ["yargitay"], today=date(2024, 1, 3), months=1,
                       budget=Budget(600), sleep=no_sleep)
    assert {"yargitay:101", "yargitay:102", "yargitay:103"} <= ids(archive.path)
    assert "100" not in fake.documents  # existing decision is never refetched
    assert report["queue_left"] == 0
    with sqlite3.connect(archive.path) as con:
        days = dict(con.execute("SELECT id,karar_tarihi FROM docs"))
    assert days["yargitay:103"] == "2024-01-02"  # Turkey day, not the UTC instant

    # Nothing changed upstream: the month is not drilled again.
    before = fake.searches
    await run(sync, collector, ["yargitay"], today=date(2024, 1, 3), months=1,
              budget=Budget(600), sleep=no_sleep)
    assert fake.searches - before == 1

    # Bedesten later publishes another decision for an already finished day.
    fake.entries.append(entry(104, "2024-01-01"))
    await run(sync, collector, ["yargitay"], today=date(2024, 1, 3), months=1,
              budget=Budget(600), sleep=no_sleep)
    assert "yargitay:104" in ids(archive.path)
    assert fake.documents.count("101") == 1


@pytest.mark.asyncio
async def test_rate_limit_pauses_without_losing_work_or_attempts(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(101, "2024-01-01"), entry(102, "2024-01-01")], rate_limited=2)
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 2), months=1,
                       budget=Budget(600), sleep=sleep)
    assert {"yargitay:101", "yargitay:102"} <= ids(archive.path)
    assert len(slept) == 2
    assert report["source_errors"] == {}  # 429 devre kesiciyi tetiklemez


@pytest.mark.asyncio
async def test_permanently_broken_document_does_not_block_the_day(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(101, "2024-01-01"), entry(102, "2024-01-01")], broken={"102"})
    collector = BedestenCollector(fake)
    for _ in range(3):  # one attempt per run; terminal after MAX_FETCH_ATTEMPTS
        await run(sync, collector, ["yargitay"], today=date(2024, 1, 2), months=1,
                  budget=Budget(600), sleep=no_sleep)
    assert "yargitay:101" in ids(archive.path)
    assert fake.documents.count("102") == 3
    assert sync.gap_day("yargitay", "2024-01-01")["status"] == "complete"
    await run(sync, collector, ["yargitay"], today=date(2024, 1, 2), months=1,
              budget=Budget(600), sleep=no_sleep)
    assert fake.documents.count("102") == 3  # not retried until Bedesten changes


@pytest.mark.asyncio
async def test_hung_document_stops_run_without_losing_the_decision(tmp_path, monkeypatch):
    import asyncio

    import hukuki_mcp.bedesten_sync as bs

    monkeypatch.setattr(bs, "DOCUMENT_TIMEOUT_S", 0.05)
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(101, "2024-01-01"), entry(102, "2024-01-01")])
    original = fake.get_document_as_markdown
    hang = {"on": True}

    async def hang_on_101(document_id):
        if hang["on"] and document_id == "101":
            await asyncio.sleep(30)
        return await original(document_id)

    fake.get_document_as_markdown = hang_on_101
    collector = BedestenCollector(fake)
    for _ in range(5):  # far more than MAX_FETCH_ATTEMPTS: timeouts must never be terminal
        report = await run(sync, collector, ["yargitay"], today=date(2024, 1, 2), months=1,
                           budget=Budget(600), sleep=no_sleep)
        assert report["stopped"] == "conversion_stalled"
    assert "yargitay:101" not in ids(archive.path)
    assert sync.gap_day("yargitay", "2024-01-01")["status"] != "complete"
    hang["on"] = False  # the upstream recovers: nothing was lost
    await run(sync, collector, ["yargitay"], today=date(2024, 1, 2), months=1,
              budget=Budget(600), sleep=no_sleep)
    assert {"yargitay:101", "yargitay:102"} <= ids(archive.path)
    assert sync.gap_day("yargitay", "2024-01-01")["status"] == "complete"


@pytest.mark.asyncio
async def test_discovery_stops_when_the_run_budget_expires():
    fake = FakeBedesten([entry(300 + i, "2024-01-01") for i in range(25)])  # 3 sayfa
    collector = BedestenCollector(fake)
    budget = Budget(600)
    collector.budget = budget
    original = fake.search_documents

    async def expire_after_second(request):
        result = await original(request)
        if fake.searches == 2:
            budget.deadline = budget.clock() - 1  # tur bütçesi ilk sayfalardan sonra doldu
        return result

    fake.search_documents = expire_after_second
    _, report = await collector.discover("yargitay", "2024-01-01", "2024-01-01", max_pages=1000, page_size=10)
    assert not report.complete
    assert fake.searches == 2  # 3. sayfa istenmedi


@pytest.mark.asyncio
async def test_failing_source_is_skipped_after_repeated_errors_but_others_continue(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(880, "2024-01-01", court="1. Daire", item_type="DANISTAYKARAR")])
    request = httpx.Request("POST", "https://bedesten.adalet.gov.tr/yargitay-karar/searchDocuments")
    original = fake.search_documents
    attempts = []

    async def yargitay_404(req):
        if req.data.itemTypeList == ["YARGITAYKARARI"]:
            attempts.append(1)
            raise httpx.HTTPStatusError(
                "404", request=request, response=httpx.Response(404, request=request)
            )
        return await original(req)

    fake.search_documents = yargitay_404
    for i in range(8):
        sync.queue_gap_day("yargitay", (date(2024, 1, 10) - timedelta(days=i)).isoformat(), 1, 0)
    sync.queue_gap_day("danistay", "2024-01-01", 1, 0)
    sync.record_gap_month("yargitay", "2024-01", 8, 0)  # tarama devre dışı: yalnız gün işleme sınanır
    sync.record_gap_month("danistay", "2024-01", 1, 0)
    report = await run(sync, BedestenCollector(fake), ["yargitay", "danistay"],
                       today=date(2024, 1, 11), months=1, budget=Budget(600), sleep=no_sleep)
    assert report["source_errors"]["yargitay"]["skipped_after"] == 5
    assert "404" in report["source_errors"]["yargitay"]["last_error"]
    assert sum(1 for d in report["days"] if d.get("state") == "error") == 5
    assert len(sync.gap_queue(["yargitay"])) == 8  # günler kuyrukta, sonraki tur yeniden dener
    assert any(d["source"] == "danistay" and d["state"] == "complete" for d in report["days"])
    assert len(attempts) == 6  # 1 tarama + 5 gün; atlanan 3 güne hiç istek gitmedi


@pytest.mark.asyncio
async def test_day_specific_errors_do_not_trip_the_source_breaker(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(900, "2024-01-01")])
    original = fake.search_documents

    async def poisoned(req):
        day = FakeBedesten._day(req.data.kararTarihiStart)
        if day >= "2024-01-02":
            raise RuntimeError("bozuk kayıt")  # güne özgü, altyapı hatası değil
        return await original(req)

    fake.search_documents = poisoned
    for i in range(1, 7):  # 6 zehirli gün (01-02 .. 01-07), sonra sağlam 01-01
        sync.queue_gap_day("yargitay", f"2024-01-{i + 1:02d}", 1, 0)
    sync.queue_gap_day("yargitay", "2024-01-01", 1, 0)
    sync.record_gap_month("yargitay", "2024-01", 7, 0)
    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 8),
                       months=1, budget=Budget(600), sleep=no_sleep)
    assert report["source_errors"] == {}
    assert "yargitay:900" in ids(archive.path)  # sağlam gün zehirli günlerin ardından işlendi


def test_markitdown_is_built_once_per_process(monkeypatch):
    from hukuki_mcp import bedesten_sync  # noqa: F401 - puts vendor/yargi-mcp on sys.path
    import shared_markitdown
    from bedesten_mcp_module import client as bedesten_client

    built = []

    class FakeMarkItDown:
        def __init__(self):
            built.append(1)

        def convert(self, stream):
            return SimpleNamespace(text_content="metin")

    monkeypatch.setattr(shared_markitdown, "MarkItDown", FakeMarkItDown)
    monkeypatch.setattr(shared_markitdown, "_instance", None)
    api = bedesten_client.BedestenApiClient()
    other = bedesten_client.BedestenApiClient()
    for _ in range(5):
        assert api._convert_html_to_markdown("<p>x</p>") == "metin"
        assert other._convert_pdf_to_markdown(b"%PDF") == "metin"
    assert len(built) == 1


@pytest.mark.asyncio
async def test_scan_is_skipped_while_the_queue_is_full(tmp_path):
    from hukuki_mcp.daily_sync import SCAN_SKIP_QUEUE_DAYS

    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    days = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(SCAN_SKIP_QUEUE_DAYS)]
    fake = FakeBedesten([entry(200 + i, d) for i, d in enumerate(days)])
    collector = BedestenCollector(fake)

    async def no_count(*_a, **_k):
        raise AssertionError("scan must not run while the queue is full")

    collector.count = no_count
    for d in days:
        sync.queue_gap_day("yargitay", d, 1, 0)
    sync.record_gap_month("yargitay", "2024-01", 1, 0)  # scanned just now
    report = await run(sync, collector, ["yargitay"], today=date(2024, 2, 1), months=2,
                       budget=Budget(600), sleep=no_sleep)
    assert report["scans"] == [
        {"source": "yargitay", "skipped": "queue_full", "queued_days": SCAN_SKIP_QUEUE_DAYS}
    ]
    assert {f"yargitay:{200 + i}" for i in range(SCAN_SKIP_QUEUE_DAYS)} <= ids(archive.path)


@pytest.mark.asyncio
async def test_full_queue_only_skips_its_own_source_and_stale_scans_return(tmp_path):
    from contextlib import closing

    from hukuki_mcp.daily_sync import SCAN_SKIP_QUEUE_DAYS

    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    for i in range(SCAN_SKIP_QUEUE_DAYS - 1):  # one short of the threshold
        sync.queue_gap_day("yargitay", (date(2024, 1, 1) + timedelta(days=i)).isoformat(), 1, 0)
    for i in range(SCAN_SKIP_QUEUE_DAYS):
        sync.queue_gap_day("danistay", (date(2024, 1, 1) + timedelta(days=i)).isoformat(), 1, 0)
    for source in ("yargitay", "danistay"):
        sync.record_gap_month(source, "2024-01", 1, 0)
    scanned = []
    collector = BedestenCollector(FakeBedesten([]))

    async def fake_scan(sync_, collector_, source, **_k):
        scanned.append(source)
        return {"source": source}

    import hukuki_mcp.daily_sync as ds

    original = ds.scan
    ds.scan = fake_scan
    try:
        await run(sync, collector, ["yargitay", "danistay"], today=date(2024, 2, 1), months=2,
                  budget=Budget(0.0), sleep=no_sleep)
        assert scanned == ["yargitay"]  # danistay is full and freshly scanned
        scanned.clear()
        with closing(sync._state()) as state:  # danistay's last scan is now a week old
            state.execute("UPDATE gap_months SET scanned_at='2000-01-01T00:00:00+00:00' WHERE source='danistay'")
            state.commit()
        await run(sync, collector, ["yargitay", "danistay"], today=date(2024, 2, 1), months=2,
                  budget=Budget(0.0), sleep=no_sleep)
        assert scanned == ["yargitay", "danistay"]
    finally:
        ds.scan = original


def test_incomplete_days_are_requeued(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    sync.queue_gap_day("yargitay", "2024-01-05", 3, 0)
    sync.set_gap_status("yargitay", "2024-01-05", "incomplete")
    assert sync.gap_queue(["yargitay"]) == []
    assert sync.requeue_incomplete(["yargitay"]) == 1
    assert [r["day"] for r in sync.gap_queue(["yargitay"])] == ["2024-01-05"]


@pytest.mark.asyncio
async def test_interrupted_discovery_is_repeated_not_skipped(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(100, "2024-01-01"), entry(101, "2024-01-01")])
    collector = BedestenCollector(fake)
    sync.queue_gap_day("yargitay", "2024-01-01", 2, 1)
    sync.open_gap_run("yargitay", "2024-01-01", 2, 1)  # crash right after opening
    await run(sync, collector, ["yargitay"], today=date(2024, 1, 2), months=1,
              budget=Budget(600), sleep=no_sleep)
    assert "yargitay:101" in ids(archive.path)


def test_sync_status_reports_pending_gap_days(tmp_path):
    from hukuki_mcp.archive_sync import read_sync_status

    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    sync.queue_gap_day("yargitay", "2026-04-13", 1610, 2)
    sync.queue_gap_day("yargitay", "2026-04-14", 1500, 0)
    gap = read_sync_status(sync.state_path)["gap_sync"][0]
    assert gap["pending_days"] == 2 and gap["missing_estimate"] == 3108
    assert gap["newest_pending_day"] == "2026-04-14"


@pytest.mark.asyncio
async def test_legacy_cursor_run_is_adopted_and_finished(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    run_id, day, _ = sync.open_source_day("yargitay")
    sync.stage(run_id, [DecisionCandidate("yargitay", "105", karar_tarihi=day)])
    with sqlite3.connect(sync.state_path) as con:
        con.execute("UPDATE candidates SET status='review' WHERE run_id=?", (run_id,))
    fake = FakeBedesten([])
    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 3),
                       months=1, budget=Budget(600), sleep=no_sleep)
    assert report["adopted"][0]["run_id"] == run_id
    assert "yargitay:105" in ids(archive.path)


@pytest.mark.asyncio
async def test_decisions_lost_to_an_outage_are_retried_later(tmp_path):
    """22-23.10.2026: Bedesten kesintisinde 3 denemeyi tüketen kararlar kalıcı kayboluyordu."""
    from hukuki_mcp.archive_sync import MAX_TRANSIENT_ROUNDS

    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(101, "2024-01-01"), entry(102, "2024-01-01"),
                         entry(103, "2024-01-01")], broken={"102"})
    collector = BedestenCollector(fake)
    original = fake.get_document_as_markdown

    async def empty_103(document_id):
        if document_id == "103":
            return SimpleNamespace(markdown_content="")  # kararın kendisi bozuk: geçici değil
        return await original(document_id)

    fake.get_document_as_markdown = empty_103
    for _ in range(3):
        await run(sync, collector, ["yargitay"], today=date(2024, 1, 2), months=1,
                  budget=Budget(600), sleep=no_sleep)
    assert sync.gap_day("yargitay", "2024-01-01")["status"] == "complete"
    assert "yargitay:102" not in ids(archive.path)

    # Bekleme süresi dolmadan yeniden denenmez.
    assert sync.requeue_transient_failures(["yargitay"]) == 0
    later = datetime.now().astimezone() + timedelta(days=1)  # UTC dışı saat dilimi de doğru
    assert sync.requeue_transient_failures(["danistay"], now=later) == 0
    assert sync.requeue_transient_failures(["yargitay"], now=later) == 1  # 103 geri gelmez
    assert sync.gap_day("yargitay", "2024-01-01")["status"] == "fetching"
    with sqlite3.connect(tmp_path / "sync.sqlite") as con:
        assert con.execute("SELECT reason FROM candidates WHERE id='yargitay:102'").fetchone()[0]             == "transient_retry:ReadTimeout"

    fake.broken.clear()  # Bedesten düzeldi
    report = await run(sync, collector, ["yargitay"], today=date(2024, 1, 2), months=1,
                       budget=Budget(600), sleep=no_sleep)
    assert "yargitay:102" in ids(archive.path)
    assert "yargitay:103" not in ids(archive.path)
    assert sync.gap_day("yargitay", "2024-01-01")["status"] == "complete"
    assert report["requeued_transient"] == 0  # bu turdaki tazeleme sayılmadı: elle yapıldı

    # Kalıcı ağ hatası sonsuza dek denenmez.
    with sqlite3.connect(tmp_path / "sync.sqlite") as con:
        con.execute("UPDATE candidates SET status='failed',reason='fetch_error:3:ConnectTimeout',"
                    "retry_rounds=? WHERE id='yargitay:102'", (MAX_TRANSIENT_ROUNDS,))
    assert sync.requeue_transient_failures(["yargitay"], now=later + timedelta(days=1)) == 0


@pytest.mark.asyncio
async def test_document_outage_stops_the_source_quickly(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(500 + i, "2024-01-01") for i in range(10)]
                        + [entry(600, "2024-01-02")])
    original = fake.get_document_as_markdown

    async def down(document_id):
        fake.documents.append(document_id)
        raise httpx.ConnectTimeout("bağlantı zaman aşımı")

    fake.get_document_as_markdown = down
    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 3),
                       months=1, budget=Budget(600), sleep=no_sleep)
    assert len(fake.documents) == 3  # 11 kararın her biri için zaman aşımı beklenmedi (günler arası sayaç)
    assert report["source_errors"]["yargitay"]["skipped_after"] == "belge_kesintisi"
    assert sync.gap_queue(["yargitay"])  # günler kuyrukta kalır

    fake.get_document_as_markdown = original
    for _ in range(3):
        await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 3),
                  months=1, budget=Budget(600), sleep=no_sleep)
    assert {f"yargitay:{500 + i}" for i in range(10)} | {"yargitay:600"} <= ids(archive.path)


@pytest.mark.asyncio
async def test_not_found_documents_do_not_stop_the_source(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(700 + i, "2024-01-01") for i in range(5)])
    original = fake.get_document_as_markdown
    request = httpx.Request("GET", "https://bedesten.adalet.gov.tr/x")

    async def missing_three(document_id):
        if document_id in {"700", "701", "702"}:
            raise httpx.HTTPStatusError("404", request=request,
                                        response=httpx.Response(404, request=request))
        return await original(document_id)

    fake.get_document_as_markdown = missing_three
    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 2),
                       months=1, budget=Budget(600), sleep=no_sleep)
    assert report["source_errors"] == {}
    assert {"yargitay:703", "yargitay:704"} <= ids(archive.path)


@pytest.mark.asyncio
async def test_fetching_checks_the_run_budget_per_document(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    run_id = sync.start_run()
    sync.stage(run_id, [DecisionCandidate("yargitay", str(800 + i), karar_tarihi="2024-01-01")
                        for i in range(5)])
    fake = FakeBedesten([])
    collector = BedestenCollector(fake)
    collector.budget = budget = Budget(600)
    original = fake.get_document_as_markdown

    async def slow(document_id):
        budget.deadline = budget.clock() - 1  # tek belge bütçeyi bitirdi
        return await original(document_id)

    fake.get_document_as_markdown = slow
    result = await collector.fetch_pending(sync, run_id, 25)
    assert result["fetched"] == 1 and len(fake.documents) == 1


def test_old_state_store_gains_retry_column(tmp_path):
    state = tmp_path / "sync.sqlite"
    archive = make_archive(tmp_path)
    ArchiveSync(archive.path, state)
    with sqlite3.connect(state) as con:
        con.execute("ALTER TABLE candidates DROP COLUMN retry_rounds")
    ArchiveSync(archive.path, state)
    ArchiveSync(archive.path, state)  # tekrar açmak güvenli
    with sqlite3.connect(state) as con:
        assert "retry_rounds" in {r[1] for r in con.execute("PRAGMA table_info(candidates)")}


@pytest.mark.asyncio
async def test_server_errors_count_as_outage(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(950 + i, "2024-01-01") for i in range(6)])
    request = httpx.Request("GET", "https://bedesten.adalet.gov.tr/x")

    async def server_error(document_id):
        fake.documents.append(document_id)
        raise httpx.HTTPStatusError("503", request=request,
                                    response=httpx.Response(503, request=request))

    fake.get_document_as_markdown = server_error
    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 2),
                       months=1, budget=Budget(600), sleep=no_sleep)
    assert len(fake.documents) == 3
    assert report["source_errors"]["yargitay"]["skipped_after"] == "belge_kesintisi"


def test_rolled_back_runs_are_not_requeued(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    run_id, _ = sync.open_gap_run("yargitay", "2024-01-01", 2, 1)
    sync.stage(run_id, [DecisionCandidate("yargitay", "990", karar_tarihi="2024-01-01")])
    for _ in range(3):
        sync.mark_fetch_error(run_id, "yargitay:990", "ConnectTimeout")
    sync.set_gap_status("yargitay", "2024-01-01", "complete")
    later = datetime.now().astimezone() + timedelta(days=1)
    with sqlite3.connect(tmp_path / "sync.sqlite") as con:
        con.execute("UPDATE runs SET status='rolled_back' WHERE run_id=?", (run_id,))
    assert sync.requeue_transient_failures(["yargitay"], now=later) == 0
    with sqlite3.connect(tmp_path / "sync.sqlite") as con:
        con.execute("UPDATE runs SET status='complete' WHERE run_id=?", (run_id,))
    assert sync.requeue_transient_failures(["yargitay"], now=later) == 1


@pytest.mark.parametrize("error, requeued", [("ValidationError", 1), ("ValueError", 0)])
def test_null_envelope_is_retried_but_empty_body_is_not(tmp_path, error, requeued):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    run_id, _ = sync.open_gap_run("yargitay", "2024-01-01", 2, 1)
    sync.stage(run_id, [DecisionCandidate("yargitay", "991", karar_tarihi="2024-01-01")])
    for _ in range(3):
        sync.mark_fetch_error(run_id, "yargitay:991", error)
    sync.set_gap_status("yargitay", "2024-01-01", "complete")
    later = datetime.now().astimezone() + timedelta(days=1)
    assert sync.requeue_transient_failures(["yargitay"], now=later) == requeued


@pytest.mark.asyncio
async def test_empty_listing_for_a_counted_day_does_not_close_it(tmp_path):
    """23.10.2026: Bedesten listeyi null döndürdü, 769 gün 'complete' sayılıp ~41,6 bin karar kayboldu."""
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    days = (2, 3, 4, 5)
    fake = FakeBedesten([entry(400 + i, f"2024-01-{d:02d}")
                         for d in days for i in range(d * 10, d * 10 + 2)])
    original = fake.search_documents
    down = {"on": True}

    async def null_listing(req):
        if down["on"] and req.data.pageSize > 1:
            return SimpleNamespace(data=None)  # sayım çalışıyor, liste boş zarf
        return await original(req)

    fake.search_documents = null_listing
    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 6),
                       months=1, budget=Budget(600), sleep=no_sleep)
    assert report["source_errors"]["yargitay"]["skipped_after"] == "belge_kesintisi"
    assert "eksik liste" in report["source_errors"]["yargitay"]["last_error"]
    statuses = [sync.gap_day("yargitay", f"2024-01-{d:02d}")["status"] for d in days]
    assert "complete" not in statuses and statuses.count("listing_short") == 3
    down["on"] = False
    # Park edilen günler bekleme süresi dolmadan dönmez, dolunca döner.
    assert sync.requeue_short_listings(["yargitay"]) == 0
    later = datetime.now().astimezone() + timedelta(days=1)
    assert sync.requeue_short_listings(["yargitay"], now=later) == 3
    for _ in range(2):
        await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 6),
                  months=1, budget=Budget(600), sleep=no_sleep)
    assert {f"yargitay:{400 + i}" for d in days for i in range(d * 10, d * 10 + 2)} \
        <= ids(archive.path)


@pytest.mark.asyncio
async def test_one_type_missing_from_listing_keeps_the_day_open(tmp_path):
    """Emsal iki türden oluşur: biri null dönerse gün eksik adaylarla kapanmamalı."""
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(450, "2024-01-02"), entry(451, "2024-01-02")])
    original = fake.search_documents

    async def half(req):
        result = await original(req)
        if req.data.pageSize > 1 and result.data is not None:
            return SimpleNamespace(data=SimpleNamespace(
                total=1, emsalKararList=result.data.emsalKararList[:1]))
        return result

    fake.search_documents = half
    sync.queue_gap_day("yargitay", "2024-01-02", 2, 0)
    sync.record_gap_month("yargitay", "2024-01", 2, 0)
    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 3),
                       months=1, budget=Budget(600), sleep=no_sleep)
    assert sync.gap_day("yargitay", "2024-01-02")["status"] == "listing_short"
    assert report["source_errors"] == {}  # tek kısa liste kaynağı durdurmaz


@pytest.mark.asyncio
async def test_phantom_days_do_not_lock_the_source(tmp_path):
    """Sayımı olup listesi kalıcı boş günler park edilir; sağlam günler işlenmeye devam eder."""
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(100, "2024-01-01"), entry(460, "2024-01-01")])
    original = fake.search_documents

    async def phantom_count(req):
        day = FakeBedesten._day(req.data.kararTarihiStart)
        if day >= "2024-01-05" and req.data.pageSize == 1:
            return SimpleNamespace(data=SimpleNamespace(total=3, emsalKararList=[]))  # sayım var
        return await original(req)  # liste boş

    fake.search_documents = phantom_count
    for d in (5, 6, 7):  # hayalet günler: kuyrukta önde (eksik oranı 1.0)
        sync.queue_gap_day("yargitay", f"2024-01-{d:02d}", 3, 0)
    sync.queue_gap_day("yargitay", "2024-01-01", 2, 1)
    sync.record_gap_month("yargitay", "2024-01", 11, 1)
    first = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 8),
                      months=1, budget=Budget(600), sleep=no_sleep)
    assert first["source_errors"]  # üç hayalet art arda: kaynak bu tur durdu
    second = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 8),
                       months=1, budget=Budget(600), sleep=no_sleep)
    assert second["source_errors"] == {}  # hayaletler park edildi, kilit yok
    assert "yargitay:460" in ids(archive.path)


def test_days_closed_with_an_empty_listing_are_reopened(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    sync.open_gap_run("yargitay", "2024-01-05", 10, 2)  # aday yok: hatalı kapanmış gün
    sync.set_gap_status("yargitay", "2024-01-05", "complete")
    run_id, _ = sync.open_gap_run("yargitay", "2024-01-06", 10, 2)  # gerçekten işlenmiş gün
    sync.stage(run_id, [DecisionCandidate("yargitay", "993", karar_tarihi="2024-01-06", text="metin")])
    sync.set_gap_status("yargitay", "2024-01-06", "complete")
    sync.open_gap_run("yargitay", "2024-01-07", 3, 3)  # eksiği olmayan boş gün
    sync.set_gap_status("yargitay", "2024-01-07", "complete")
    assert sync.requeue_empty_complete_days(["danistay"]) == 0
    assert sync.requeue_empty_complete_days(["yargitay"]) == 1
    assert sync.gap_day("yargitay", "2024-01-05")["status"] == "queued"
    assert sync.gap_day("yargitay", "2024-01-06")["status"] == "complete"
    assert sync.requeue_empty_complete_days(["yargitay"]) == 0


@pytest.mark.asyncio
async def test_lowered_upstream_total_does_not_park_the_day_forever(tmp_path):
    """Kuyruğa 10 ile girmiş gün; Bedesten artık 3 gösteriyor (karar kaldırılmış/tarihi düzelmiş)."""
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(100, "2024-01-01"), entry(470, "2024-01-01"),
                         entry(471, "2024-01-01")])
    sync.queue_gap_day("yargitay", "2024-01-01", 10, 1)
    sync.record_gap_month("yargitay", "2024-01", 3, 1)
    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2024, 1, 2),
                       months=1, budget=Budget(600), sleep=no_sleep)
    assert {"yargitay:470", "yargitay:471"} <= ids(archive.path)
    day = sync.gap_day("yargitay", "2024-01-01")
    assert day["status"] == "complete" and day["upstream_total"] == 3
    assert report["source_errors"] == {}


@pytest.mark.asyncio
async def test_null_month_total_with_archived_decisions_is_not_recorded_as_zero(tmp_path):
    """Bedesten arızada boş zarf döner: arşivde kararı olan ay '0 karar' diye kaydedilmemeli."""
    from hukuki_mcp.daily_sync import scan

    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    month_start = date(2024, 1, 1)
    local = sync.archive_range_count("yargitay", "2024-01-01", "2024-01-31")
    assert local > 0  # fixture'da Ocak 2024 kararı var
    collector = BedestenCollector(FakeBedesten([]))  # her sayım boş zarf
    stats = await scan(sync, collector, "yargitay", start=month_start, end=date(2024, 1, 31),
                       budget=Budget(600))
    assert stats["suspect_zero_months"] == 1
    assert sync.gap_month("yargitay", "2024-01") is None


@pytest.mark.asyncio
async def test_deep_scan_finds_decisions_older_than_the_window(tmp_path):
    """29.10.2026: pencere (son N ay) dışında ~77 bin karar eksikti ve hiçbir tarama bakmıyordu."""
    archive = make_archive(tmp_path)  # yargitay:100, 2024-01-01
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(100, "2024-01-01"), entry(501, "2021-03-15"), entry(502, "2024-01-01"),
                         entry(503, "2026-05-02")])
    report = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2026, 5, 10),
                       months=2, budget=Budget(600), sleep=no_sleep, deep_from_year=2020)
    deep = [s for s in report["scans"] if s.get("deep")]
    assert deep and deep[0]["complete"] and deep[0]["queued"] == 2
    assert {"yargitay:501", "yargitay:502", "yargitay:503"} <= ids(archive.path)
    # Bulunan yıllar kaydedilir: bir hafta içinde ikinci tur derin taramayı tekrarlamaz.
    assert sync.gap_year("yargitay", "2021")["upstream_total"] == 1
    again = await run(sync, BedestenCollector(fake), ["yargitay"], today=date(2026, 5, 10),
                      months=2, budget=Budget(600), sleep=no_sleep, deep_from_year=2020)
    assert not [s for s in again["scans"] if s.get("deep")]


@pytest.mark.asyncio
async def test_interrupted_deep_scan_resumes_without_recounting_finished_months(tmp_path):
    from hukuki_mcp.daily_sync import deep_scan

    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(100, "2024-01-01"), entry(601, "2022-11-20")])
    collector = BedestenCollector(fake)
    clock = iter(range(0, 10_000, 1))
    tight = Budget(40, clock=lambda: next(clock))
    first = await deep_scan(sync, collector, "yargitay", window_start=date(2024, 1, 1),
                            from_year=2022, budget=tight)
    assert not first["complete"] and sync.gap_year("yargitay", "2022") is None
    before = fake.searches
    second = await deep_scan(sync, collector, "yargitay", window_start=date(2024, 1, 1),
                             from_year=2022, budget=Budget(600))
    assert second["complete"] and sync.gap_day("yargitay", "2022-11-20")["status"] == "queued"
    # Kesintiden önce kaydedilen aylar (Aralık 2022) yeniden günlere bölünmez.
    assert fake.searches - before < 31 + 12 + 2


def test_deep_scan_months_do_not_hide_a_stale_window_scan(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    sync.record_gap_month("yargitay", "2015-06", 5, 5)  # derin tarama kaydı, şimdi
    assert sync.last_gap_scan("yargitay", "2024-01") is None
    assert sync.last_gap_scan("yargitay") is not None


@pytest.mark.asyncio
async def test_suspect_zero_year_does_not_rerun_the_deep_scan_every_run(tmp_path):
    """Bedesten bir yıl için boş zarf veriyor ama arşivde o yılın kararı var: her tur kota harcanmasın."""
    from hukuki_mcp.daily_sync import deep_scan

    archive = make_archive(tmp_path)  # 2024-01-01 kararı
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([])  # her sayım boş zarf
    first = await deep_scan(sync, BedestenCollector(fake), "yargitay", window_start=date(2025, 1, 1),
                            from_year=2024, budget=Budget(600))
    assert first["complete"] and first["suspect_zero_years"] == 1
    assert sync.gap_year("yargitay", "2024")["upstream_total"] == -1
    before = fake.searches
    second = await deep_scan(sync, BedestenCollector(fake), "yargitay", window_start=date(2025, 1, 1),
                             from_year=2024, budget=Budget(600))
    assert second["complete"] and fake.searches == before


def test_window_days_are_fetched_before_deep_scan_days(tmp_path):
    archive = make_archive(tmp_path)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    sync.queue_gap_day("yargitay", "2012-03-14", 40, 0)  # eski gün, tamamen eksik
    sync.queue_gap_day("yargitay", "2026-04-02", 100, 90)  # pencere içi, kısmen eksik
    order = [r["day"] for r in sync.gap_queue(["yargitay"], "2023-11-01")]
    assert order == ["2026-04-02", "2012-03-14"]


def make_day_archive(tmp_path, rows):
    """Archive holding ``rows`` = [(document_id, court)] all decided on 2024-01-02."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    from hukuki_mcp.index import ArchiveIndex

    root = tmp_path / "corpus" / "yargitay"
    root.mkdir(parents=True)
    pq.write_table(
        pa.Table.from_pylist([
            {"id": f"yargitay:{doc}", "source": "yargitay", "document_id": str(doc), "court": court,
             "esas_no": f"2024/{doc}", "karar_no": f"2024/{doc}", "karar_tarihi": "2024-01-02",
             "text": f"karar {doc}", "mevzuat_atif": []}
            for doc, court in rows
        ]),
        root / "train.parquet",
    )
    archive = ArchiveIndex(tmp_path / "archive.sqlite")
    archive.build(root.parent, progress=lambda _: None)
    return archive


def test_court_code_maps_bedesten_names_and_leaves_unknown_alone():
    assert court_code("13. Hukuk Dairesi") == "H13" and court_code("3. Ceza Dairesi") == "C3"
    assert court_code("Hukuk Genel Kurulu") == "HGK" and court_code("  CEZA   genel kurulu ") == "CGK"
    assert court_code("Hukuk Daireleri Başkanlar Kurulu") == "HBK"
    assert court_code("Garip Birim") is None
    # eski arşiv yazımları
    assert court_code("Danıştay 5. Daire Başkanlığı") == "D5" and court_code("Yargıtay 3. Ceza Dairesi") == "C3"


@pytest.mark.asyncio
async def test_unit_plan_lists_only_the_missing_chambers(tmp_path, monkeypatch):
    monkeypatch.setattr(bedesten_sync, "DISCOVER_PAGE_SIZE", 10)  # test verisi 10'luk sayfa varsayımıyla kurulu
    monkeypatch.setattr(bedesten_sync, "UNIT_MIN_SAVING_PAGES", -10_000)
    held = [(i, "9. Hukuk Dairesi") for i in range(1000, 1030)] + [(i, "3. Ceza Dairesi") for i in range(2000, 2012)]
    archive = make_day_archive(tmp_path, held)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    day = [entry(d, "2024-01-02", court) for d, court in held]
    new = [entry(3000 + i, "2024-01-02", "3. Ceza Dairesi") for i in range(5)]
    fake = FakeBedesten(day + new)
    sync.queue_gap_day("yargitay", "2024-01-02", 47, 42)
    sync.record_gap_month("yargitay", "2024-01", 47, 42)
    collector = BedestenCollector(fake)
    report = await run(sync, collector, ["yargitay"], today=date(2024, 1, 3), months=1,
                       budget=Budget(600), sleep=no_sleep)
    assert {f"yargitay:{3000 + i}" for i in range(5)} <= ids(archive.path)
    assert sorted(fake.documents) == [str(3000 + i) for i in range(5)]
    assert sync.gap_day("yargitay", "2024-01-02")["status"] == "complete"
    assert report["queue_left"] == 0
    # Gün tamamı listelenmedi: sayfa boyutu 10 olan her liste isteği yalnız C3 içindi.
    assert {unit for unit, size in fake.requests if size == 10} == {"C3"}
    assert sum(1 for unit, size in fake.requests if size == 1 and unit != "ALL") == 49


@pytest.mark.asyncio
async def test_unit_plan_falls_back_to_full_listing_when_it_cannot_prove_completeness(tmp_path, monkeypatch):
    monkeypatch.setattr(bedesten_sync, "DISCOVER_PAGE_SIZE", 10)  # test verisi 10'luk sayfa varsayımıyla kurulu
    monkeypatch.setattr(bedesten_sync, "UNIT_MIN_SAVING_PAGES", -10_000)
    held = [(i, "9. Hukuk Dairesi") for i in range(1000, 1010)]
    archive = make_day_archive(tmp_path, held)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    collector = BedestenCollector(FakeBedesten([]))

    # Bedesten'de kodsuz birimde (artık) arşivdekinden fazla karar var: kodla listelenemez -> None.
    fake = FakeBedesten([entry(d, "2024-01-02", c) for d, c in held]
                        + [entry(5000 + i, "2024-01-02", "Garip Birim") for i in range(3)])
    collector = BedestenCollector(fake)
    assert await collector.unit_plan(sync, "yargitay", "2024-01-02", 13, 10) is None

    # Arşivde tanınmayan bir birim var ve toplamlar tutuyor: artık arşivde karşılanıyor -> plan çıkar.
    garip = [(7000 + i, "Garip Birim") for i in range(60)]
    archive2 = make_day_archive(tmp_path / "b", held + garip)
    sync2 = ArchiveSync(archive2.path, tmp_path / "b" / "sync.sqlite")
    fake2 = FakeBedesten([entry(d, "2024-01-02", c) for d, c in held + garip]
                         + [entry(8000, "2024-01-02", "9. Hukuk Dairesi")])
    plan = await BedestenCollector(fake2).unit_plan(sync2, "yargitay", "2024-01-02", 71, 70)
    assert plan["units"] == ["H9"] and plan["expected"] == 11

    # Emsal'de daire kodu yoktur: plan yok.
    assert await collector.unit_plan(sync, "emsal", "2024-01-02", 500, 10) is None


@pytest.mark.asyncio
async def test_unit_plan_refuses_when_a_chamber_count_reads_zero_or_archive_holds_extras(tmp_path, monkeypatch):
    monkeypatch.setattr(bedesten_sync, "DISCOVER_PAGE_SIZE", 10)  # test verisi 10'luk sayfa varsayımıyla kurulu
    monkeypatch.setattr(bedesten_sync, "UNIT_MIN_SAVING_PAGES", -10_000)
    held = [(i, "9. Hukuk Dairesi") for i in range(1000, 1010)] + [(i, "Garip Birim") for i in range(4000, 4060)]
    archive = make_day_archive(tmp_path, held)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    base = [entry(d, "2024-01-02", c) for d, c in held]

    # H9'da Bedesten 2 karar daha gösteriyor: yalnız H9 listelenir.
    fake = FakeBedesten(base + [entry(6000 + i, "2024-01-02", "9. Hukuk Dairesi") for i in range(2)])
    plan = await BedestenCollector(fake).unit_plan(sync, "yargitay", "2024-01-02", 72, 70)
    assert plan["units"] == ["H9"]

    # Boş zarf H9 sayısını 0 gösterirse artık şişer: plan yok, tam liste.
    zero = FakeBedesten(base + [entry(6000 + i, "2024-01-02", "9. Hukuk Dairesi") for i in range(2)])
    original = zero.search_documents

    async def blank_h9(req):
        if req.data.birimAdi == "H9":
            return SimpleNamespace(data=None)
        return await original(req)

    zero.search_documents = blank_h9
    assert await BedestenCollector(zero).unit_plan(sync, "yargitay", "2024-01-02", 72, 70) is None

    # Arşivde fazla kayıtlı daire (Bedesten 8, arşiv 10) de listelenir; "arşiv >= Bedesten" tamam sayılmaz.
    short = FakeBedesten([entry(d, "2024-01-02", c) for d, c in held[:8]] + base[10:])
    plan = await BedestenCollector(short).unit_plan(sync, "yargitay", "2024-01-02", 68, 70)
    assert plan is not None and plan["units"] == ["H9"]


@pytest.mark.asyncio
async def test_unit_plan_returns_none_when_every_chamber_matches_or_there_is_no_saving(tmp_path, monkeypatch):
    monkeypatch.setattr(bedesten_sync, "UNIT_MIN_SAVING_PAGES", -10_000)
    held = [(i, "9. Hukuk Dairesi") for i in range(1000, 1010)]
    archive = make_day_archive(tmp_path, held)
    sync = ArchiveSync(archive.path, tmp_path / "sync.sqlite")
    fake = FakeBedesten([entry(d, "2024-01-02", c) for d, c in held])
    # Daire sayıları arşivle aynı ama günün eski sayımı fazla: boş liste döngüsü yerine tam liste.
    assert await BedestenCollector(fake).unit_plan(sync, "yargitay", "2024-01-02", 12, 10) is None
    # Eksik tek daire tüm günü kapsıyorsa (listeleme tam günden ucuz değil) tam liste.
    fake2 = FakeBedesten([entry(d, "2024-01-02", c) for d, c in held] + [entry(7000, "2024-01-02", "9. Hukuk Dairesi")])
    assert await BedestenCollector(fake2).unit_plan(sync, "yargitay", "2024-01-02", 11, 10) is None
