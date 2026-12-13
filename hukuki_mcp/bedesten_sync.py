"""Rate-limited Bedesten discovery and full-text retrieval for archive sync.

This module is a separate worker. Importing or running it does not start the
MCP server and does not modify the archive unless ``hukuki-archive-sync apply``
is explicitly invoked afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from .archive_sync import ArchiveSync, DecisionCandidate
from .bedesten_quota import day_spacing_s, wait_live_quiet
from .config import ROOT
from .query import failed_document_body, tr_lower, turkey_day

sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
from bedesten_mcp_module.client import BedestenApiClient
from bedesten_mcp_module.enums import BIRIM_ADI_MAPPING
from bedesten_mcp_module.models import BedestenSearchData, BedestenSearchRequest

SOURCE_TYPES = {
    "yargitay": ("YARGITAYKARARI",),
    "danistay": ("DANISTAYKARAR",),
    "emsal": ("YERELHUKUK", "ISTINAFHUKUK"),
}


# Daire bazlı sayım (30.10.2026): Bedesten `birimAdi` kodları. Koda sahip olmayan birimler
# (ör. Başkanlar Kurulu, Askerî Yüksek İdare) "artık" grubunda izlenir, kodla listelenmez.
UNIT_CODES = {
    "yargitay": tuple(f"H{n}" for n in range(1, 24)) + tuple(f"C{n}" for n in range(1, 24)) + ("HGK", "CGK", "BGK"),
    "danistay": tuple(f"D{n}" for n in range(1, 18)) + ("DBGK", "IDDK", "VDDK", "IBK", "IIK"),
}
# Gün listesi bu kadar sayfa kazandırmıyorsa daire sayımı (kod başına bir istek) yapılmaz.
UNIT_MIN_SAVING_PAGES = 20


def _fold_name(value: str) -> str:
    return " ".join(tr_lower(value or "").split())


_NAME_TO_CODE = {_fold_name(name): code for code, name in BIRIM_ADI_MAPPING.items() if name}
# Eski kayıtlarda ad "Danıştay 5. Daire Başkanlığı" / "Yargıtay 3. Ceza Dairesi" biçiminde de geçer.
_NAME_PREFIXES = ("danıştay ", "yargıtay ")
_NAME_SUFFIXES = (" başkanlığı",)


def court_code(name: str) -> str | None:
    """Bedesten birim kodu (ör. '13. Hukuk Dairesi' -> 'H13'); tanınmayan ad None."""
    folded = _fold_name(name)
    if folded in _NAME_TO_CODE:
        return _NAME_TO_CODE[folded]
    for prefix in _NAME_PREFIXES:
        if folded.startswith(prefix):
            folded = folded[len(prefix):]
    for suffix in _NAME_SUFFIXES:
        if folded.endswith(suffix):
            folded = folded[: -len(suffix)]
    return _NAME_TO_CODE.get(folded)


# Safety net around one whole document fetch (bucket wait + retries + conversion).
# The conversion step has its own, shorter limit in the Bedesten client.
DOCUMENT_TIMEOUT_S = 900.0


def _date_boundary(day: str, *, end: bool) -> str:
    # Date parsing is intentionally strict: a malformed cursor must never lead
    # to an unbounded upstream request.
    local = datetime.combine(
        date.fromisoformat(day), time.max if end else time.min, tzinfo=ZoneInfo("Europe/Istanbul")
    )
    return local.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


ISTANBUL = ZoneInfo("Europe/Istanbul")


class RateLimitPause(Exception):
    """Bedesten keeps refusing requests; stop this run and resume later."""


class ConversionStalled(Exception):
    """A document fetch/conversion hung. The worker thread cannot be cancelled,
    so the run stops and a fresh process retries; the document is not charged
    a failed attempt (that would eventually drop a real decision)."""


class SourceUnavailable(Exception):
    """Bedesten fails at the network level for document after document; stop
    this source for the run instead of waiting out a timeout per decision."""


# Art arda bu kadar belge ağ hatası/5xx verirse kaynak bu tur durdurulur.
MAX_CONSECUTIVE_OUTAGE_ERRORS = 3
# Bedesten liste sayfası 100'e kadar kabul eder (07.12.2026 denemesi: 1406 kararlık gün 15 istekte eksiksiz geldi;
# istek sınırı ~10/dk olduğundan liste maliyeti 10 kat düşer).
DISCOVER_PAGE_SIZE = 100


def _is_outage(exc: BaseException) -> bool:
    """Network failure or server error: the upstream is down, not the decision."""
    import httpx

    return isinstance(exc, httpx.TransportError) or (
        isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
    )


def _turkey_day(entry: Any) -> str:
    """Calendar day in Turkey. ``kararTarihi`` is a UTC instant (21:00Z = next day)."""
    return turkey_day(
        str(entry.kararTarihi or ""),
        str(getattr(entry, "kararTarihiStr", "") or ""),
        naive_as_is=True,  # zaman dilimsiz damga: kendi günü
        unparsable="strict",  # bozuk gün sessizce kuyruğa girmesin
    )


def _is_rate_limited(exc: BaseException) -> bool:
    import httpx
    from bedesten_mcp_module.client import BedestenRateLimited

    return isinstance(exc, BedestenRateLimited) or (
        isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
    )


def _candidate(source: str, entry: Any) -> DecisionCandidate:
    raw_day = _turkey_day(entry)
    return DecisionCandidate(
        source=source,
        document_id=str(entry.documentId),
        court=str(entry.birimAdi or ""),
        esas_no=str(entry.esasNo or ""),
        karar_no=str(entry.kararNo or ""),
        karar_tarihi=raw_day,
    )


@dataclass(frozen=True)
class DiscoveryReport:
    source: str
    start: str
    end: str
    scanned_pages: int
    reported_total: int
    discovered: int
    complete: bool


class BedestenCollector:
    """One-at-a-time upstream client. The vendor client enforces rate waits."""

    def __init__(self, client: BedestenApiClient, *, yield_to_live=wait_live_quiet, day_spacing=day_spacing_s,
                 sleep=asyncio.sleep, clock=None):
        self.client = client
        # Gündüz canlı aramaya kota payı bırakmak için istekler arası en az süre (bedesten_quota.day_spacing_s).
        self._day_spacing, self._sleep = day_spacing, sleep
        self._clock = clock or monotonic
        self._last_request = None
        self.day_pacing_waits = 0
        self.day_pacing_s = 0.0
        # Canlı MCP araması Bedesten kotasını kullanırken senkron istek atmaz (bedesten_quota).
        self._yield_to_live = yield_to_live
        self.live_priority_waits = 0
        self.live_priority_wait_s = 0.0
        # run() verir: bekleme tur bütçesini (systemd TimeoutStartSec) aşmasın.
        self.budget = None
        # Art arda kesinti hatası sayacı günler arasında sürer (günde 1-2 eksik karar olabilir).
        self.outage_streak = 0
        # Kısa/boş liste sayacı ayrı: kalıcı tutarsız (hayalet) birkaç gün belge sayacını
        # doldurmasın; sağlam bir liste onu sıfırlar.
        self.short_listing_streak = 0

    def note_outage(self, detail: str) -> None:
        """Count one upstream failure; several in a row mean Bedesten is down."""
        self.outage_streak += 1
        if self.outage_streak >= MAX_CONSECUTIVE_OUTAGE_ERRORS:
            streak, self.outage_streak = self.outage_streak, 0
            raise SourceUnavailable(f"art arda {streak} kesinti belirtisi ({detail})")

    def note_short_listing(self, detail: str) -> None:
        """Count one listing shorter than the day's count; several in a row mean an outage."""
        self.short_listing_streak += 1
        if self.short_listing_streak >= MAX_CONSECUTIVE_OUTAGE_ERRORS:
            streak, self.short_listing_streak = self.short_listing_streak, 0
            raise SourceUnavailable(f"art arda {streak} eksik liste ({detail})")

    async def _live_first(self) -> None:
        cap = 300.0
        if self.budget is not None:
            cap = min(cap, max(0.0, self.budget.left() - 60.0))
        waited = await self._yield_to_live(max_wait_s=cap)
        if waited > 0:
            self.live_priority_waits += 1
            self.live_priority_wait_s += waited
        spacing = self._day_spacing()
        if spacing and self._last_request is not None:
            gap = min(spacing, spacing - (self._clock() - self._last_request))
            if gap > 0:
                await self._sleep(gap)
                self.day_pacing_waits += 1
                self.day_pacing_s += gap
        self._last_request = self._clock()

    async def _search(self, request: BedestenSearchRequest):
        await self._live_first()
        try:
            return await self.client.search_documents(request)
        except Exception as exc:
            if _is_rate_limited(exc):
                raise RateLimitPause(str(exc)) from exc
            raise

    async def count(self, source: str, start: str, end: str, birim: str = "ALL") -> int:
        """Total decisions Bedesten lists for a Turkey calendar range (one request per type)."""
        if source not in SOURCE_TYPES:
            raise ValueError("Bilinmeyen Bedesten kaynağı: " + source)
        total = 0
        for item_type in SOURCE_TYPES[source]:
            response = await self._search(
                BedestenSearchRequest(
                    data=BedestenSearchData(
                        pageSize=1,
                        pageNumber=1,
                        itemTypeList=[item_type],
                        phrase="",
                        birimAdi=birim,
                        kararTarihiStart=_date_boundary(start, end=False),
                        kararTarihiEnd=_date_boundary(end, end=True),
                        sortFields=["KARAR_TARIHI"],
                        sortDirection="desc",
                    )
                )
            )
            # Null data is Bedesten's "no decisions in this window" envelope.
            total += int(response.data.total) if response.data is not None else 0
        return total

    async def discover(
        self,
        source: str,
        start: str,
        end: str,
        *,
        max_pages: int,
        page_size: int | None = None,
        birim: str = "ALL",
    ) -> tuple[list[DecisionCandidate], DiscoveryReport]:
        if page_size is None:
            page_size = DISCOVER_PAGE_SIZE
        if source not in SOURCE_TYPES:
            raise ValueError("Bilinmeyen Bedesten kaynağı: " + source)
        if max_pages < 1:
            raise ValueError("max_pages en az 1 olmalı.")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size 1 ile 100 arasında olmalı.")
        if start > end:
            raise ValueError("Başlangıç tarihi bitişten sonra olamaz.")
        start_boundary = _date_boundary(start, end=False)
        end_boundary = _date_boundary(end, end=True)
        candidates: dict[str, DecisionCandidate] = {}
        scanned = 0
        reported_total = 0
        complete = True
        for item_type in SOURCE_TYPES[source]:
            if self.budget is not None and self.budget.expired():
                complete = False
                break
            first = await self._search(
                BedestenSearchRequest(
                    data=BedestenSearchData(
                        pageSize=page_size,
                        pageNumber=1,
                        itemTypeList=[item_type],
                        phrase="",
                        birimAdi=birim,
                        kararTarihiStart=start_boundary,
                        kararTarihiEnd=end_boundary,
                        sortFields=["KARAR_TARIHI"],
                        sortDirection="desc",
                    )
                )
            )
            data = first.data
            if data is None:
                # Bedesten returns a successful envelope with null data when a
                # valid calendar window has no decisions. This is a completed
                # empty page, not an upstream failure.
                continue
            total = int(data.total)
            reported_total += total
            needed_pages = math.ceil(total / page_size)
            pages = min(max_pages, needed_pages)
            if pages < needed_pages:
                complete = False
            responses = [data]
            for page in range(2, pages + 1):
                if self.budget is not None and self.budget.expired():
                    # Tur bütçesi doldu: yarım listeyi uygulama, gün sonraki turda baştan listelenir.
                    complete = False
                    break
                response = await self._search(
                    BedestenSearchRequest(
                        data=BedestenSearchData(
                            pageSize=page_size,
                            pageNumber=page,
                            itemTypeList=[item_type],
                            phrase="",
                            birimAdi=birim,
                            kararTarihiStart=start_boundary,
                            kararTarihiEnd=end_boundary,
                            sortFields=["KARAR_TARIHI"],
                            sortDirection="desc",
                        )
                    )
                )
                if response.data is None:
                    raise RuntimeError("Bedesten sayfalı yanıtta boş veri verdi.")
                responses.append(response.data)
            scanned += len(responses)
            for response in responses:
                for entry in response.emsalKararList:
                    candidate = _candidate(source, entry)
                    candidates[candidate.id] = candidate
        report = DiscoveryReport(
            source=source,
            start=start,
            end=end,
            scanned_pages=scanned,
            reported_total=reported_total,
            discovered=len(candidates),
            complete=complete,
        )
        return list(candidates.values()), report

    async def unit_plan(
        self, sync: ArchiveSync, source: str, day: str, upstream_total: int, archive_total: int
    ) -> dict[str, Any] | None:
        """Bir günün yalnız farklı dairelerini bulur (kod başına 1 sayım isteği).

        None = daire bazlı yol güvenli/kazançlı değil; gün tamamı listelenir. Güvenlik koşulları:
        - Bedesten'in kod sayımları + "artık" (kodsuz/tanınmayan birimler) gün toplamını tutar ve artık,
          arşivdeki artıkla BİREBİR eşittir (Bedesten boş zarfı bir dairenin sayısını 0 gösterirse artık
          şişer ve eşitlik bozulur: tam listeye düşülür);
        - bir dairenin Bedesten ve arşiv sayısı eşit değilse (eksik YA DA fazla/kopya) o daire listelenir;
        - listelenecek dairelerin sayfa toplamı tam günden küçüktür (yoksa kazanç yok).
        """
        codes = UNIT_CODES.get(source)
        if not codes:
            return None
        deficit_estimate = max(upstream_total - archive_total, 0)
        full_pages = math.ceil(upstream_total / DISCOVER_PAGE_SIZE)
        if full_pages - (len(codes) + math.ceil(deficit_estimate / 5)) < UNIT_MIN_SAVING_PAGES:
            return None
        local: dict[str, int] = {}
        local_residual = 0
        for name, number in sync.archive_day_courts(source, day).items():
            code = court_code(name)
            if code in codes:
                local[code] = local.get(code, 0) + number
            else:
                local_residual += number
        remote: dict[str, int] = {}
        for code in codes:
            if self.budget is not None and self.budget.expired():
                return None
            remote[code] = await self.count(source, day, day, birim=code)
        residual = upstream_total - sum(remote.values())
        if residual != local_residual:
            return None
        wanted = [code for code in codes if remote[code] != local.get(code, 0)]
        if not wanted:
            return None  # daire sayıları tutuyor ama gün eksik görünüyor: tam liste bakar
        unit_pages = sum(math.ceil(remote[code] / DISCOVER_PAGE_SIZE) for code in wanted if remote[code])
        if unit_pages >= full_pages:
            return None
        expected = sum(remote[code] for code in wanted)
        return {"units": wanted, "expected": expected, "requests": len(codes), "full_pages": full_pages,
                "unit_pages": unit_pages}

    async def discover_units(
        self, source: str, day: str, units: list[str], *, max_pages: int
    ) -> tuple[list[DecisionCandidate], DiscoveryReport]:
        found: dict[str, DecisionCandidate] = {}
        scanned = reported = 0
        complete = True
        for code in units:
            candidates, report = await self.discover(source, day, day, max_pages=max_pages, birim=code)
            scanned += report.scanned_pages
            reported += report.reported_total
            complete = complete and report.complete
            for candidate in candidates:
                found[candidate.id] = candidate
            if not complete:
                break
        report = DiscoveryReport(
            source=source, start=day, end=day, scanned_pages=scanned,
            reported_total=reported, discovered=len(found), complete=complete,
        )
        return list(found.values()), report

    async def fetch_pending(
        self,
        sync: ArchiveSync,
        run_id: str,
        limit: int,
        tried: set[str] | None = None,
    ) -> dict[str, int]:
        """Fetch up to ``limit`` full texts.

        ``tried`` collects ids attempted in this invocation so a failing
        document is not retried in a tight loop; it is retried on a later run.
        Repeated rate-limit refusals raise :class:`RateLimitPause` without
        counting against the document.
        """
        fetched = 0
        review = 0
        failed = 0
        tried = tried if tried is not None else set()
        for row in sync.pending_content(run_id, limit, exclude=tried):
            if self.budget is not None and self.budget.expired():
                break  # tur bütçesi belge başına denetlenir (systemd 3 sa sınırı aşılmasın)
            tried.add(row["id"])
            await self._live_first()
            try:
                timeout = DOCUMENT_TIMEOUT_S
                if self.budget is not None:
                    # Takılan tek belge de tur bütçesini (systemd 3 sa sınırı) aşmasın.
                    timeout = min(timeout, max(60.0, self.budget.left()))
                document = await asyncio.wait_for(
                    self.client.get_document_as_markdown(row["document_id"]), timeout
                )
                text = (document.markdown_content or "").strip()
                if failed_document_body(text):
                    raise ValueError("usable_full_text_missing")
                candidate = DecisionCandidate(
                    source=row["source"],
                    document_id=row["document_id"],
                    court=row["court"],
                    esas_no=row["esas_no"],
                    karar_no=row["karar_no"],
                    karar_tarihi=row["karar_tarihi"],
                    text=text,
                    mevzuat_atif=tuple(json.loads(row["mevzuat_atif"])),
                )
                sync.stage(run_id, [candidate])
                fetched += 1
                self.outage_streak = 0
            except TimeoutError as exc:
                tried.discard(row["id"])
                raise ConversionStalled(f"belge {row['document_id']} zaman aşımı") from exc
            except Exception as exc:  # noqa: BLE001 - every failure is recorded per document
                if _is_rate_limited(exc):
                    tried.discard(row["id"])
                    raise RateLimitPause(str(exc)) from exc
                if sync.mark_fetch_error(run_id, row["id"], type(exc).__name__) == "failed":
                    failed += 1
                else:
                    review += 1
                if _is_outage(exc):
                    try:
                        self.note_outage(f"belge alınamadı: {type(exc).__name__}")
                    except SourceUnavailable as stop:
                        raise stop from exc
                else:
                    self.outage_streak = 0
        return {"fetched": fetched, "review": review, "failed": failed}


async def _main_async(args: argparse.Namespace) -> dict[str, Any]:
    client = BedestenApiClient(request_timeout=args.timeout)
    try:
        collector = BedestenCollector(client)
        sync = ArchiveSync(args.archive, args.state)
        if args.command == "discover":
            candidates, report = await collector.discover(
                args.source,
                args.start,
                args.end,
                max_pages=args.max_pages,
                page_size=args.page_size,
            )
            staged = sync.stage(args.run_id, candidates)
            return {"report": report.__dict__, "staged": staged}
        return await collector.fetch_pending(sync, args.run_id, args.max_documents)
    finally:
        await client.http_client.aclose()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=90)
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser("discover", help="Sadece Bedesten karar künyelerini hazırla")
    discover.add_argument("run_id")
    discover.add_argument("--source", choices=sorted(SOURCE_TYPES), required=True)
    discover.add_argument("--start", required=True)
    discover.add_argument("--end", required=True)
    discover.add_argument("--max-pages", type=int, default=1)
    discover.add_argument("--page-size", type=int, default=DISCOVER_PAGE_SIZE)
    fetch = commands.add_parser("fetch", help="Hazırlıktaki sınırlı sayıda tam metni getir")
    fetch.add_argument("run_id")
    fetch.add_argument("--max-documents", type=int, default=1)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(_main_async(args)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
