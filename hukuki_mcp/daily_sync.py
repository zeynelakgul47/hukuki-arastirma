"""Nightly, gap-driven Bedesten synchronization.

Bedesten publishes many decisions weeks or months after their decision date
(Yargıtay typically 4–5 months later). A forward-only day cursor therefore
silently loses late publications. Each run instead:

1. compares Bedesten's monthly totals with the archive over a look-back
   window and, for months with missing decisions, the daily totals;
2. queues every day whose Bedesten total exceeds the archive;
3. works through the queue newest day first: lists the day's decisions,
   fetches only the missing full texts and appends them in small batches.

Everything is resumable. A timeout, a 429 storm or a reboot keeps all work
already applied, and the next run continues where this one stopped. The
worker never touches the MCP service; it is the archive's only writer.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .archive_sync import ArchiveSync
from .bedesten_sync import (
    SOURCE_TYPES,
    BedestenCollector,
    ConversionStalled,
    RateLimitPause,
    SourceUnavailable,
)
from .config import INDEX

ISTANBUL = ZoneInfo("Europe/Istanbul")
RATE_LIMIT_SLEEP_S = 60
MAX_RATE_LIMIT_PAUSES = 5
# Bir kaynaktan art arda bu kadar (429 dışı) hata gelirse o kaynağın kalan günleri bu tur atlanır.
MAX_SOURCE_ERRORS = 5
# Enough queued gap days (per source) for several runs; below this, or when the
# last scan is older than SCAN_MAX_AGE, the month/day scan runs again.
SCAN_SKIP_QUEUE_DAYS = 20
SCAN_MAX_AGE = timedelta(days=3)
# Derin tarama: bakış penceresinden (MVE_SYNC_MONTHS) eski yıllar. 29.10.2026 sayımı: pencere dışında ~77 bin
# karar Bedesten'de olup arşivde yoktu ve hiçbir tarama onlara bakmıyordu. 2000 öncesi arşivde eksiksiz.
DEEP_SCAN_FROM_YEAR = 2000
DEEP_SCAN_MAX_AGE = timedelta(days=7)


def months_desc(start: date, end: date):
    """(first_day, last_day, 'YYYY-MM') from end's month back to start's month."""
    year, month = end.year, end.month
    while (year, month) >= (start.year, start.month):
        first = date(year, month, 1)
        following = date(year + (month == 12), month % 12 + 1, 1)
        last = min(following - timedelta(days=1), end)
        yield first, last, f"{year}-{month:02d}"
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)


class Budget:
    def __init__(self, seconds: float, clock=time.monotonic):
        self.clock = clock
        self.deadline = clock() + seconds

    def left(self) -> float:
        return self.deadline - self.clock()

    def expired(self) -> bool:
        return self.left() <= 0


async def scan(
    sync: ArchiveSync,
    collector: BedestenCollector,
    source: str,
    *,
    start: date,
    end: date,
    budget: Budget,
) -> dict[str, Any]:
    """Queue days where Bedesten lists more decisions than the archive holds.

    Month totals are cheap (one request per Bedesten type), so all months are
    counted first; daily counting then starts with the month missing most.
    """
    stats = {"source": source, "complete": False, "queued": 0,
             "months_checked": 0, "days_checked": 0}
    months = []
    for first, last, label in months_desc(start, end):
        if budget.expired():
            return stats
        upstream = await collector.count(source, first.isoformat(), last.isoformat())
        local = sync.archive_range_count(source, first.isoformat(), last.isoformat())
        stats["months_checked"] += 1
        if upstream == 0 and local > 0:
            # Bedesten arızada da boş zarf (data=null) döner; arşivde kararı olan bir ay için "0" güvenilmez
            # (24.10.2026: 52 ay böyle 0 kaydedildi, o aylardaki eksikler 3 gün görünmedi). Kaydedilmez,
            # sonraki taramada yeniden sayılır.
            stats["suspect_zero_months"] = stats.get("suspect_zero_months", 0) + 1
            continue
        previous = sync.gap_month(source, label)
        # Drill into days only when something is missing and Bedesten's month
        # total changed since the last drill (otherwise the queue already
        # holds those days and recounting would only burn the rate limit).
        if upstream > local and not (previous and previous["upstream_total"] == upstream):
            months.append((upstream - local, first, last, label, upstream, local))
        else:
            sync.record_gap_month(source, label, upstream, local)
    for _missing, first, last, label, upstream, local in sorted(months, key=lambda m: -m[0]):
        day = last
        while day >= first:
            if budget.expired():
                return stats  # the month is not recorded, so it is drilled again next run
            iso = day.isoformat()
            day_upstream = await collector.count(source, iso, iso)
            stats["days_checked"] += 1
            if day_upstream:
                day_local = sync.archive_day_count(source, iso)
                if day_upstream > day_local and sync.queue_gap_day(
                    source, iso, day_upstream, day_local
                ):
                    stats["queued"] += 1
            day -= timedelta(days=1)
        sync.record_gap_month(source, label, upstream, local)
    stats["complete"] = True
    return stats


async def process_day(
    sync: ArchiveSync,
    collector: BedestenCollector,
    row: dict[str, Any],
    *,
    budget: Budget,
    max_pages: int,
    batch: int,
) -> dict[str, Any]:
    source, day = row["source"], row["day"]
    run_id, _ = sync.open_gap_run(source, day, row["upstream_total"], row["archive_count"])
    current = sync.gap_day(source, day)
    result: dict[str, Any] = {"source": source, "day": day, "run_id": run_id}
    if current["status"] == "discovering":
        plan = None
        if current["upstream_total"] > current["archive_count"]:
            plan = await collector.unit_plan(
                sync, source, day, current["upstream_total"], sync.archive_day_count(source, day)
            )
        if plan is not None:
            # Daire bazlı yol: yalnız eksik dairelerin kararları listelenir; beklenen toplam onların sayımıdır.
            candidates, report = await collector.discover_units(source, day, plan["units"], max_pages=max_pages)
            result["units"] = {"listed": len(plan["units"]), "count_requests": plan["requests"]}
            expected = plan["expected"]
        else:
            candidates, report = await collector.discover(source, day, day, max_pages=max_pages)
            expected = row["upstream_total"]
        if not report.complete:
            sync.set_gap_status(source, day, "incomplete")
            return {**result, "state": "incomplete", "report": report.__dict__}
        if plan is None and report.reported_total < row["upstream_total"]:
            # Kuyruktaki sayım eski olabilir (Bedesten günün toplamını düşürmüş olabilir):
            # taze sayım listeyle tutarlıysa liste eksiksizdir, gün normal işlenir.
            fresh = await collector.count(source, day, day)
            if fresh <= report.reported_total:
                sync.update_gap_upstream(source, day, fresh)
        if report.reported_total < (expected if plan is not None else sync.gap_day(source, day)["upstream_total"]):
            # Liste, sayımın gösterdiğinden az karar verdi (null/boş zarf; Emsal'de iki türden
            # biri): gün kapanırsa aynı toplamla bir daha kuyruğa girmez (23.10.2026: 769 gün,
            # ~41,6 bin karar). Gün 12 saat park edilir; art arda 3 kısa liste kaynağı durdurur.
            sync.set_gap_status(source, day, "listing_short")
            collector.note_short_listing(
                f"{source} {day} listesi {report.reported_total}/{expected}"
            )
            return {**result, "state": "listing_short", "report": report.__dict__}
        collector.short_listing_streak = 0
        result["staged"] = sync.stage(run_id, candidates, keep_existing=True)
        sync.set_gap_status(source, day, "fetching")
    sync.requeue_review(run_id)
    tried: set[str] = set()
    totals = {"fetched": 0, "review": 0, "failed": 0, "applied": 0}
    while not budget.expired():
        fetched = await collector.fetch_pending(sync, run_id, batch, tried)
        for key in ("fetched", "review", "failed"):
            totals[key] += fetched.get(key, 0)
        totals["applied"] += sync.apply(run_id)["applied"]
        if not any(fetched.values()):
            break
    totals["applied"] += sync.apply(run_id)["applied"]
    result.update(totals)
    if sync.unresolved(run_id) == 0:
        sync.set_gap_status(source, day, "complete")
        result["state"] = "complete"
    else:
        result["state"] = "in_progress"
    return result


def old_years(window_start: date, from_year: int):
    """(label, first_day, last_day) for the years before the look-back window, newest first."""
    for year in range(window_start.year, from_year - 1, -1):
        first = date(year, 1, 1)
        last = min(date(year, 12, 31), window_start - timedelta(days=1))
        if last >= first:
            yield str(year), first, last


async def deep_scan(
    sync: ArchiveSync,
    collector: BedestenCollector,
    source: str,
    *,
    window_start: date,
    from_year: int,
    budget: Budget,
) -> dict[str, Any]:
    """Queue missing days in the years before the look-back window.

    One count per year; a year whose Bedesten total exceeds the archive (and changed
    since it was last finished) is scanned month by month with :func:`scan`, which
    records each month, so an interrupted year resumes cheaply. A year is recorded
    only once fully scanned.
    """
    stats = {"source": source, "deep": True, "complete": False, "years_checked": 0,
             "years_scanned": 0, "queued": 0}
    fresh = sync.deep_scan_fresh_years(source, (datetime.now(UTC) - DEEP_SCAN_MAX_AGE).isoformat())
    pending = []
    for label, first, last in old_years(window_start, from_year):
        if fresh.get(label) == last.isoformat():
            stats["years_checked"] += 1  # bu hafta tamamlanmış: Bedesten'e yeniden sorulmaz
            continue
        if budget.expired():
            return stats
        upstream = await collector.count(source, first.isoformat(), last.isoformat())
        local = sync.archive_range_count(source, first.isoformat(), last.isoformat())
        stats["years_checked"] += 1
        if upstream == 0 and local > 0:
            # Arıza boş zarfı olabilir: "0 karar" diye kaydedilmez; -1 (bilinmiyor) ile bir hafta bekletilir,
            # yoksa derin tarama her turda yeniden çalışıp kotayı harcardı.
            stats["suspect_zero_years"] = stats.get("suspect_zero_years", 0) + 1
            sync.record_gap_year(source, label, last.isoformat(), -1, local)
            continue
        previous = sync.gap_year(source, label)
        unchanged = bool(previous and previous["upstream_total"] == upstream
                         and previous["range_end"] == last.isoformat())
        if upstream > local and not unchanged:
            pending.append((upstream - local, label, first, last, upstream, local))
        else:
            sync.record_gap_year(source, label, last.isoformat(), upstream, local)
    for _missing, label, first, last, upstream, local in sorted(pending, key=lambda p: -p[0]):
        sub = await scan(sync, collector, source, start=first, end=last, budget=budget)
        stats["queued"] += sub["queued"]
        if not sub["complete"]:
            return stats  # yıl kaydedilmez; işlenen aylar kayıtlı olduğundan sonraki tur ucuz sürer
        stats["years_scanned"] += 1
        sync.record_gap_year(source, label, last.isoformat(), upstream, local)
    stats["complete"] = stats["years_checked"] == len(list(old_years(window_start, from_year)))
    return stats


async def run(
    sync: ArchiveSync,
    collector: BedestenCollector,
    sources: list[str],
    *,
    today: date,
    months: int,
    budget: Budget,
    scan_share: float = 0.3,
    deep_from_year: int = 0,
    deep_share: float = 0.15,
    max_pages: int = 1000,
    batch: int = 25,
    sleep=asyncio.sleep,
) -> dict[str, Any]:
    report: dict[str, Any] = {"adopted": sync.adopt_legacy_cursor_runs(), "scans": [], "days": []}
    collector.budget = budget  # canlı öncelik beklemesi tur bütçesini aşmasın
    collector.outage_streak = 0
    collector.short_listing_streak = 0
    start = date(today.year, today.month, 1)
    for _ in range(months - 1):
        start = (start - timedelta(days=1)).replace(day=1)
    pauses = 0
    # Scanning is cheap per request but must not starve fetching.
    scan_budget = Budget(max(0.0, budget.left() * scan_share), budget.clock)
    report["requeued_incomplete"] = sync.requeue_incomplete(sources)
    report["requeued_short_listings"] = sync.requeue_short_listings(sources)
    report["requeued_transient"] = sync.requeue_transient_failures(sources)
    report["requeued_empty_days"] = sync.requeue_empty_complete_days(sources)
    sources_to_scan: list[str] = []
    for source in sources:
        queued_days = len(sync.gap_queue([source]))
        last_scan = sync.last_gap_scan(source, start.strftime("%Y-%m"))
        stale = last_scan is None or (
            datetime.now(UTC) - datetime.fromisoformat(last_scan) > SCAN_MAX_AGE
        )
        if queued_days >= SCAN_SKIP_QUEUE_DAYS and not stale:
            # Plenty of known work for this source: scanning would only spend
            # the rate limit on days that are not needed yet. It still runs
            # every few days so late publications are found.
            report["scans"].append(
                {"source": source, "skipped": "queue_full", "queued_days": queued_days}
            )
        else:
            sources_to_scan.append(source)
    for source in sources_to_scan:
        try:
            report["scans"].append(
                await scan(sync, collector, source, start=start, end=today, budget=scan_budget)
            )
        except RateLimitPause:
            report["scans"].append({"source": source, "complete": False, "rate_limited": True})
        except Exception as exc:  # noqa: BLE001 - one source must not stop the others
            report["scans"].append({"source": source, "complete": False,
                                    "error": f"{type(exc).__name__}: {exc}"[:300]})
    if deep_from_year:
        # Pencere dışı yıllar haftada bir sayılır; eksikli yıl bitene dek her tur kısa bir payla sürer.
        deep_budget = Budget(max(0.0, budget.left() * deep_share), budget.clock)
        fresh_after = (datetime.now(UTC) - DEEP_SCAN_MAX_AGE).isoformat()
        expected = {label: last.isoformat() for label, _first, last in old_years(start, deep_from_year)}
        for source in sources:
            fresh = sync.deep_scan_fresh_years(source, fresh_after)
            if all(fresh.get(label) == end for label, end in expected.items()):
                continue
            try:
                report["scans"].append(await deep_scan(
                    sync, collector, source, window_start=start, from_year=deep_from_year,
                    budget=deep_budget))
            except RateLimitPause:
                report["scans"].append({"source": source, "deep": True, "complete": False,
                                        "rate_limited": True})
            except Exception as exc:  # noqa: BLE001 - one source must not stop the others
                report["scans"].append({"source": source, "deep": True, "complete": False,
                                        "error": f"{type(exc).__name__}: {exc}"[:300]})
    queue = sync.gap_queue(sources, start.isoformat())
    position = 0
    consecutive_errors: dict[str, int] = {}
    source_errors: dict[str, dict[str, Any]] = {}
    while position < len(queue) and not budget.expired():
        row = queue[position]
        position += 1
        if row["source"] in source_errors:
            continue  # kaynak bu tur çöktü: kalan günleri kuyrukta kalır, Bedesten kotası boşa harcanmaz
        try:
            report["days"].append(
                await process_day(sync, collector, row, budget=budget, max_pages=max_pages, batch=batch)
            )
            pauses = 0
            consecutive_errors[row["source"]] = 0
        except ConversionStalled as exc:
            report["days"].append({"source": row["source"], "day": row["day"],
                                   "state": "stalled", "detail": str(exc)[:200]})
            report["stopped"] = "conversion_stalled"
            break
        except SourceUnavailable as exc:
            # Bedesten belge ucunda çöktü: her karar için zaman aşımı beklemek yerine kaynak bu tur
            # durur; denenen kararlar daha sonra requeue_transient_failures ile geri gelir.
            message = f"{type(exc).__name__}: {exc}"[:300]
            report["days"].append({"source": row["source"], "day": row["day"], "state": "error",
                                   "error": message})
            source_errors[row["source"]] = {"skipped_after": "belge_kesintisi", "last_error": message}
        except RateLimitPause as exc:
            pauses += 1
            report["days"].append({"source": row["source"], "day": row["day"],
                                   "state": "rate_limited", "detail": str(exc)[:200]})
            if pauses >= MAX_RATE_LIMIT_PAUSES or budget.left() < RATE_LIMIT_SLEEP_S:
                report["stopped"] = "rate_limited"
                break
            await sleep(RATE_LIMIT_SLEEP_S)
            position -= 1  # resume the same day after the pause
        except Exception as exc:  # noqa: BLE001 - the day stays queued and is retried next run
            message = f"{type(exc).__name__}: {exc}"[:300]
            report["days"].append({"source": row["source"], "day": row["day"], "state": "error",
                                   "error": message})
            # Yalnız kaynağın kendisinin çöktüğünü gösteren hatalar sayılır; güne özgü veri hatası
            # (bozuk kayıt vb.) kaynağı durdurmasın.
            if isinstance(exc, (httpx.TransportError, httpx.HTTPStatusError)):
                count = consecutive_errors.get(row["source"], 0) + 1
            else:
                count = 0
            consecutive_errors[row["source"]] = count
            if count >= MAX_SOURCE_ERRORS:
                source_errors[row["source"]] = {"skipped_after": count, "last_error": message}
    report["source_errors"] = source_errors
    report["live_priority"] = {
        "waits": getattr(collector, "live_priority_waits", 0),
        "wait_s": round(getattr(collector, "live_priority_wait_s", 0.0), 1),
        "day_pacing_s": round(getattr(collector, "day_pacing_s", 0.0), 1),
    }
    report["queue_left"] = len(sync.gap_queue(sources, start.isoformat()))
    report["applied"] = sum(d.get("applied", 0) for d in report["days"])
    report["summary"] = sync.gap_summary()
    return report


async def _main_async(args: argparse.Namespace) -> dict[str, Any]:
    from bedesten_mcp_module.client import BedestenApiClient

    client = BedestenApiClient(request_timeout=args.timeout)
    try:
        today = (
            date.fromisoformat(args.today) if args.today else datetime.now(ISTANBUL).date()
        )
        return await run(
            ArchiveSync(args.archive, args.state),
            BedestenCollector(client),
            args.source,
            today=today,
            months=args.months,
            budget=Budget(args.budget_minutes * 60),
            deep_from_year=args.deep_from_year,
            max_pages=args.max_pages,
            batch=args.batch,
        )
    finally:
        await client.http_client.aclose()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=INDEX)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--source", choices=sorted(SOURCE_TYPES), action="append", required=True)
    parser.add_argument("--months", type=int, default=24, help="Geriye dönük kontrol edilecek ay sayısı")
    parser.add_argument("--budget-minutes", type=float, default=330)
    parser.add_argument(
        "--deep-from-year", type=int,
        default=int(os.environ.get("MVE_SYNC_DEEP_FROM", DEEP_SCAN_FROM_YEAR)),
        help="Pencere dışı derin taramanın başlayacağı yıl (0 = kapalı)",
    )
    parser.add_argument("--max-pages", type=int, default=1000)
    parser.add_argument("--batch", type=int, default=25)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--today", default="", help="Test için bugünün tarihi (YYYY-MM-DD)")
    args = parser.parse_args()
    if not 1 <= args.months <= 120:
        parser.error("--months 1 ile 120 arasında olmalı.")
    report = asyncio.run(_main_async(args))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report.get("stopped") == "conversion_stalled":
        # A hung worker thread would block interpreter exit until systemd kills us.
        sys.stdout.flush()
        os._exit(0)


if __name__ == "__main__":
    main()
