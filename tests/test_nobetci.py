"""Günlük nöbetçi (bilinen doğru cevaplı kontroller) ve 25.10'da onun bulduğu iki kaynak sorunu."""

import asyncio
import json
import sqlite3
import ssl
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpcore
import httpx
import pytest

from hukuki_mcp import nobetci
from hukuki_mcp.bddk_kurul import bddk_transport


class FakeClient:
    def __init__(self, answers):
        self.answers = answers

    async def call_tool(self, name, args):
        value = self.answers[name]
        value = value(args) if callable(value) else value
        return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(value, ensure_ascii=False))])

    async def list_tools(self):
        return [object()] * nobetci.EXPECTED_TOOL_COUNT


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(nobetci, "RETRY_WAIT_S", 0)


def test_failed_check_is_retried_once_and_budget_stops_remaining_checks(tmp_path):
    n = nobetci.Nobetci(FakeClient({}), tmp_path)
    calls = {"flaky": 0, "down": 0}

    async def flaky():  # ör. Bedesten 429: ikinci denemede düzelir, alarm yok
        calls["flaky"] += 1
        if calls["flaky"] == 1:
            raise nobetci.Problem("429")
        return "ikinci denemede"

    async def down():
        calls["down"] += 1
        raise nobetci.Problem("kapalı")

    async def main():
        await n.run("flaky", flaky)
        await n.run("down", down)
        n.budget = -1
        await n.run("late", flaky)

    run(main())
    assert [c["durum"] for c in n.checks] == ["ok", "hata", "hata"]
    assert calls == {"flaky": 2, "down": 2}  # süre dolunca kontrol hiç çağrılmaz
    assert n.checks[1]["ayrinti"] == "iki denemede de: kapalı" and "süre doldu" in n.checks[2]["ayrinti"]


def test_run_records_ok_problem_warning_and_crash_without_stopping(tmp_path):
    n = nobetci.Nobetci(FakeClient({}), tmp_path)

    async def ok():
        return "iyi"

    async def bad():
        raise nobetci.Problem("bozuk")

    async def warn():
        raise nobetci.Problem("dikkat", "uyari")

    async def crash():
        raise RuntimeError("beklenmedik")

    async def main():
        for name, check in (("a", ok), ("b", bad), ("c", warn), ("d", crash)):
            await n.run(name, check)

    run(main())
    assert [(c["ad"], c["durum"]) for c in n.checks] == [("a", "ok"), ("b", "hata"), ("c", "uyari"), ("d", "hata")]
    report = nobetci.report(n.checks)
    assert report["ok"] is False and report["hatalar"] == ["b", "d"] and report["uyarilar"] == ["c"]
    assert "RuntimeError" in n.checks[3]["ayrinti"]


def test_known_answers_detect_wrong_results(tmp_path):
    good_hit = {k: nobetci.KUNYE[k] for k in ("id", "esas_no", "karar_no", "karar_tarihi")}
    client = FakeClient({
        "mevzuat_ara": {"documents": [{"mevzuat_id": "9", "mevzuat_no": "1234", "mevzuat_adi": "GÖZLÜKÇÜLÜK YÖNETMELİĞİ"}]},
        "arsiv_ara": {"results": [{**good_hit, "karar_tarihi": "2023-09-19"}], "coverage": {"complete": True}},
    })
    n = nobetci.Nobetci(client, tmp_path)

    async def main():
        await n.run("mevzuat", n.mevzuat)
        await n.run("arsiv", n.arsiv)

    run(main())
    assert n.checks[0]["durum"] == "hata" and "GÖZLÜKÇÜLÜK" in n.checks[0]["ayrinti"]
    assert n.checks[1]["durum"] == "hata" and "karar_tarihi=2023-09-19" in n.checks[1]["ayrinti"]


def test_institution_check_fetches_first_hit_and_known_outage_is_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(nobetci, "KNOWN_OUTAGES", frozenset({"eski_kaynak_kapandi"}))
    monkeypatch.setitem(nobetci.KURUM_SORGU, "kapali", ("", {}))
    monkeypatch.setitem(nobetci.KURUM_GETIR, "kapali", ("id", "id"))
    client = FakeClient({
        "kurum_karari_ara": lambda a: (
            {"error": "eski_kaynak_kapandi", "error_message": "kapandı"}
            if a["kurum"] == "kapali"
            else {"data": {"decisions": [{"id": "1349"}]}, "error": None}
        ),
        "kurum_karari_getir": lambda a: {"data": {"markdown_content": "x" * 500}, "error": None, "_a": a},
    })
    n = nobetci.Nobetci(client, tmp_path)

    async def main():
        await n.run("bddk", n.kurum("bddk"))
        await n.run("kapali", n.kurum("kapali"))

    run(main())
    assert n.checks[0]["durum"] == "ok" and "500 karakter" in n.checks[0]["ayrinti"]
    assert n.checks[1]["durum"] == "uyari" and "eski_kaynak_kapandi" in n.checks[1]["ayrinti"]


def test_sync_stale_queue_is_warning_and_incomplete_archive_is_error(tmp_path):
    old = (datetime.now(UTC) - timedelta(hours=20)).isoformat()
    fresh = datetime.now(UTC).isoformat()
    status = {
        "archive": {"ready": True, "complete": True},
        "sync": {"archive_sync": {"gap_sync": [
            {"source": "yargitay", "pending_days": 5, "missing_estimate": 100, "last_activity": old},
            {"source": "emsal", "pending_days": 0, "missing_estimate": 0, "last_activity": old},
            {"source": "danistay", "pending_days": 3, "missing_estimate": 50, "last_activity": fresh},
        ]}},
    }
    n = nobetci.Nobetci(FakeClient({"kaynak_durumu": status}), tmp_path)
    run(n.run("senkron", n.senkron))
    assert n.checks[0]["durum"] == "uyari" and "yargitay 20 saattir" in n.checks[0]["ayrinti"]
    assert "emsal" not in n.checks[0]["ayrinti"]  # kuyruğu boş kaynak beklemede sayılmaz

    status["archive"]["complete"] = False
    n = nobetci.Nobetci(FakeClient({"kaynak_durumu": status}), tmp_path)
    run(n.run("senkron", n.senkron))
    assert n.checks[0]["durum"] == "hata"


def test_usage_error_rate_per_client_ignores_small_samples_and_sentinel(tmp_path):
    con = sqlite3.connect(tmp_path / "tool-usage.sqlite")
    con.execute("CREATE TABLE calls(ts TEXT, client TEXT, outcome TEXT)")
    now = datetime.now(UTC).isoformat()
    rows = [(now, "diger", "error:ValidationError")] * 5 + [(now, "diger", "ok")] * 20
    rows += [(now, "claude", "error:X")] * 3  # 3 çağrı: örnek küçük, sayılmaz
    rows += [(now, "mve-nobetci", "error:X")] * 30
    con.executemany("INSERT INTO calls VALUES (?,?,?)", rows)
    con.commit()
    con.close()
    n = nobetci.Nobetci(FakeClient({}), tmp_path)
    run(n.run("kullanim", n.kullanim))
    assert n.checks[0]["durum"] == "uyari"
    assert "diger 5/25" in n.checks[0]["ayrinti"] and "claude" not in n.checks[0]["ayrinti"]
    assert "mve-nobetci" not in n.checks[0]["ayrinti"]


def test_report_file_and_status_summary(tmp_path):
    assert nobetci.summary_for_status(tmp_path) is None
    value = nobetci.report([
        {"ad": "a", "durum": "ok", "ayrinti": "", "ms": 1},
        {"ad": "kurum_kik", "durum": "uyari", "ayrinti": "kapandı", "ms": 1},
    ])
    nobetci.write_report(tmp_path, value)
    summary = nobetci.summary_for_status(tmp_path)
    assert summary["ok"] is True and summary["sorunlar"] == {"kurum_kik": "kapandı"}


def test_bddk_transport_tolerates_space_before_colon_in_csp_header():
    """BDDK 25.10.2026: 'Content-Security-Policy : ...' satırı h11'de RemoteProtocolError veriyordu."""
    raw = [
        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n",
        b"Content-Security-Policy : default-src 'self';\r\nContent-Length: 2\r\n\r\nok",
    ]

    async def main(chunks):
        backend = httpcore.AsyncMockBackend(chunks)
        async with httpx.AsyncClient(transport=bddk_transport(ssl.create_default_context(), backend)) as client:
            return await client.get("http://www.bddk.org.tr/Mevzuat/Liste/55")

    whole = b"".join(raw)
    split_name = [whole[: whole.index(b"Security")], whole[whole.index(b"Security") :]]
    for chunks in (raw, [whole], split_name):  # satır başı/başlık adı okuma sınırına düşebilir
        response = run(main(chunks))
        assert response.status_code == 200 and response.text == "ok"
        assert response.headers["content-security-policy"] == "default-src 'self';"

    body = b"x\r\nContent-Security-Policy : y"  # gövdede aynı dizi geçse de değişmez
    head = b"HTTP/1.1 200 OK\r\nContent-Security-Policy : z\r\nContent-Length: %d\r\n\r\n" % len(body)
    for chunks in ([head + body], [head, body]):
        response = run(main(chunks))
        assert response.content == body and response.headers["content-security-policy"] == "z"

    async def plain():  # düzeltmesiz taşıyıcı aynı yanıtı reddeder (testin gerçekten sorunu yakaladığı)
        pool = httpcore.AsyncConnectionPool(network_backend=httpcore.AsyncMockBackend(raw))
        transport = httpx.AsyncHTTPTransport()
        transport._pool = pool
        async with httpx.AsyncClient(transport=transport) as client:
            await client.get("http://www.bddk.org.tr/")

    with pytest.raises(httpx.RemoteProtocolError):
        run(plain())
