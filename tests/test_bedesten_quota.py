import asyncio
import os
import time

import pytest

from hukuki_mcp import bedesten_quota as quota
from hukuki_mcp.bedesten_sync import BedestenCollector


@pytest.fixture
def priority(monkeypatch):
    monkeypatch.setenv("MVE_LIVE_PRIORITY_S", "90")


def test_mark_live_creates_and_refreshes_stamp(tmp_path, priority):
    quota.mark_live(tmp_path)
    stamp = tmp_path / quota.STAMP_NAME
    assert stamp.exists()
    os.utime(stamp, (1, 1))
    quota.mark_live(tmp_path)
    assert quota.seconds_since_live(tmp_path) < 5


def test_mark_live_is_silent_when_unwritable(tmp_path, priority):
    quota.mark_live(tmp_path / "yok" / "dizin")  # üst dizin yok: hata fırlatmamalı
    assert quota.seconds_since_live(tmp_path / "yok" / "dizin") is None


def test_priority_disabled_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("MVE_LIVE_PRIORITY_S", "0")
    quota.mark_live(tmp_path)
    assert not (tmp_path / quota.STAMP_NAME).exists()
    assert asyncio.run(quota.wait_live_quiet(tmp_path)) == 0.0


def test_wait_returns_immediately_without_or_with_stale_stamp(tmp_path, priority):
    assert asyncio.run(quota.wait_live_quiet(tmp_path)) == 0.0
    quota.mark_live(tmp_path)
    os.utime(tmp_path / quota.STAMP_NAME, (time.time() - 500,) * 2)
    assert asyncio.run(quota.wait_live_quiet(tmp_path)) == 0.0


def test_wait_sleeps_until_stamp_is_stale(tmp_path, priority):
    stamp = tmp_path / quota.STAMP_NAME
    stamp.touch()
    now = [time.time()]
    os.utime(stamp, (now[0] - 80,) * 2)  # 80 sn önce; 90 sn'lik sessizlik: ~10 sn bekler
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    waited = asyncio.run(
        quota.wait_live_quiet(tmp_path, sleep=fake_sleep, clock=lambda: now[0])
    )
    assert 9 <= waited <= 11
    assert slept and all(s <= quota.POLL_S for s in slept)


def test_wait_is_capped_so_sync_never_starves(tmp_path, priority):
    stamp = tmp_path / quota.STAMP_NAME
    stamp.touch()
    now = [time.time()]

    async def fake_sleep(seconds):
        now[0] += seconds
        os.utime(stamp, (now[0],) * 2)  # kullanıcı sürekli arıyor

    waited = asyncio.run(
        quota.wait_live_quiet(tmp_path, max_wait_s=20, sleep=fake_sleep, clock=lambda: now[0])
    )
    assert waited == 20


class _Client:
    def __init__(self):
        self.calls = 0

    async def search_documents(self, request):
        self.calls += 1
        return "ok"


def test_collector_yields_to_live_before_each_request_and_counts_it():
    async def scenario():
        order = []

        async def yield_to_live(**_):
            order.append("bekle")
            return 7.0

        client = _Client()
        collector = BedestenCollector(client, yield_to_live=yield_to_live)
        assert await collector._search(object()) == "ok"
        assert order == ["bekle"] and client.calls == 1
        assert collector.live_priority_waits == 1
        assert collector.live_priority_wait_s == 7.0

    asyncio.run(scenario())


def test_collector_without_wait_does_not_count():
    async def scenario():
        async def yield_to_live(**_):
            return 0.0

        collector = BedestenCollector(_Client(), yield_to_live=yield_to_live)
        await collector._search(object())
        assert collector.live_priority_waits == 0

    asyncio.run(scenario())


def test_upstream_marks_only_bedesten(tmp_path, monkeypatch):
    from hukuki_mcp import upstream

    marks = []
    monkeypatch.setattr(upstream, "mark_live", lambda: marks.append(1))

    class Tool:
        parameters = {"properties": {}}

        async def run(self, args):
            class R:
                structured_content = {"ok": True}
                content = []

            return R()

    class App:
        async def get_tools(self):
            return {"search_bedesten_unified": Tool(), "search_gib_ozelge": Tool()}

    up = upstream.Upstream(App(), cache=None)
    asyncio.run(up.call("search_gib_ozelge", {}))
    assert marks == []
    asyncio.run(up.call("search_bedesten_unified", {}))
    assert len(marks) == 2  # istekten önce ve sonra


def test_live_wait_is_capped_by_remaining_budget():
    async def scenario():
        caps = []

        async def yield_to_live(max_wait_s):
            caps.append(max_wait_s)
            return 0.0

        class Budget:
            def __init__(self, left):
                self._left = left

            def left(self):
                return self._left

        collector = BedestenCollector(_Client(), yield_to_live=yield_to_live)
        await collector._search(object())
        collector.budget = Budget(200)
        await collector._search(object())
        collector.budget = Budget(30)  # bütçe bitmek üzere: bekleme yok
        await collector._search(object())
        assert caps == [300.0, 140.0, 0.0]

    asyncio.run(scenario())


def test_fetch_pending_yields_before_each_document(tmp_path):
    from hukuki_mcp.archive_sync import ArchiveSync

    async def scenario():
        waits = []

        async def yield_to_live(**_):
            waits.append(1)
            return 0.0

        class Doc:
            markdown_content = "x" * 400

        class Client:
            async def get_document_as_markdown(self, document_id):
                return Doc()

        class Sync:
            def pending_content(self, run_id, limit, exclude):
                return [
                    {"id": f"i{n}", "source": "yargitay", "document_id": f"d{n}", "court": "",
                     "esas_no": "", "karar_no": "", "karar_tarihi": "2024-01-01",
                     "mevzuat_atif": "[]"}
                    for n in range(3)
                ]

            def stage(self, run_id, candidates):
                pass

            def mark_fetch_error(self, *a):
                return "failed"

        collector = BedestenCollector(Client(), yield_to_live=yield_to_live)
        await collector.fetch_pending(Sync(), "run", 3)
        assert len(waits) == 3

    asyncio.run(scenario())


def test_search_reports_bedesten_validation_rejection(monkeypatch):
    import mcp_server_main
    from bedesten_mcp_module.models import BedestenSearchResponse
    from hukuki_mcp import upstream

    seen = []

    class Client:
        async def search_documents(self, request):
            seen.append(request.data.phrase)
            return BedestenSearchResponse(
                data=None,
                metadata={"FMC": "ADALET_PARAMETER_VALIDATION_EXCEPTION", "FMTE": "Sadece harf ve rakam"},
            )

    monkeypatch.setattr(mcp_server_main, "bedesten_client_instance", Client())
    monkeypatch.setattr(upstream, "mark_live", lambda: None)
    args = dict(sources=["yargitay"], limit=3, esas_no="", karar_no="", page=1, start="", end="",
                court="", order="alaka")
    result = asyncio.run(upstream.Upstream(object(), None).search("İİK'nın 36. maddesi", **args))
    assert seen and not any(c in seen[0] for c in "'.")
    assert "bedesten_query_rejected" in str(result)


def _search_with(monkeypatch, response, query="İİK'nın 36. maddesi"):
    import mcp_server_main
    from hukuki_mcp import upstream

    class Client:
        async def search_documents(self, request):
            return response

    monkeypatch.setattr(mcp_server_main, "bedesten_client_instance", Client())
    monkeypatch.setattr(upstream, "mark_live", lambda: None)
    args = dict(sources=["yargitay"], limit=3, esas_no="", karar_no="", page=1, start="", end="",
                court="", order="alaka")
    return asyncio.run(upstream.Upstream(object(), None).search(query, **args))


def test_search_empty_response_code_and_normalized_note(monkeypatch):
    from bedesten_mcp_module.models import BedestenSearchResponse

    r = _search_with(monkeypatch, BedestenSearchResponse(data=None, metadata={"FMC": "ADALET_ERROR"}))
    assert "bedesten_empty_response" in str(r)
    ok = BedestenSearchResponse(data={"emsalKararList": [], "total": 0, "start": 0}, metadata={"FMC": "ADALET_SUCCESS"})
    r = _search_with(monkeypatch, ok)
    text = str(r)
    assert "query_normalized" in text and "phrase_sent" in text
    r = _search_with(monkeypatch, ok, query="kira tahliye")
    assert "query_normalized" not in str(r) and "phrase_sent" in str(r)


def test_day_spacing_only_in_istanbul_day_hours(monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from hukuki_mcp.bedesten_quota import day_spacing_s

    ist = ZoneInfo("Europe/Istanbul")
    monkeypatch.setenv("MVE_SYNC_DAY_SPACING_S", "6")
    monkeypatch.delenv("MVE_SYNC_DAY_HOURS", raising=False)
    assert day_spacing_s(datetime(2026, 10, 28, 8, 0, tzinfo=ist)) == 6.0
    assert day_spacing_s(datetime(2026, 10, 28, 19, 59, tzinfo=ist)) == 6.0
    assert day_spacing_s(datetime(2026, 10, 28, 20, 0, tzinfo=ist)) == 0.0
    assert day_spacing_s(datetime(2026, 10, 28, 3, 0, tzinfo=ist)) == 0.0
    monkeypatch.setenv("MVE_SYNC_DAY_SPACING_S", "0")
    assert day_spacing_s(datetime(2026, 10, 28, 12, 0, tzinfo=ist)) == 0.0


@pytest.mark.asyncio
async def test_collector_spaces_requests_by_day_but_not_beyond_spacing():
    from hukuki_mcp.bedesten_sync import BedestenCollector

    now = [100.0]
    slept = []

    async def sleep(seconds):
        slept.append(round(seconds, 2))
        now[0] += seconds

    async def no_live(**_):
        return 0.0

    collector = BedestenCollector(object(), yield_to_live=no_live, day_spacing=lambda: 6.0, sleep=sleep,
                                  clock=lambda: now[0])
    await collector._live_first()  # ilk istek beklemez
    now[0] += 3.5  # istemcinin kendi 3,5 sn aralığı
    await collector._live_first()
    now[0] += 10
    await collector._live_first()  # zaten 6 sn'den fazla geçti
    assert slept == [2.5] and collector.day_pacing_waits == 1
