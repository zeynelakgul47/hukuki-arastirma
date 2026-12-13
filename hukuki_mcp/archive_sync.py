"""MCP'den bağımsız, kontrollü arşiv tekilleştirme ve ekleme işçisi.

Bu modül hiçbir ağ çağrısı yapmaz. Bedesten'den alınan adaylar önce ayrı bir
hazırlık veritabanına konur; ana arşive ekleme açıkça ``apply`` ile yapılır.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import uuid
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from filelock import FileLock, Timeout

from .config import DATA, INDEX
from .index import SOURCES
from .query import court_identity, tr_lower

SYNC_SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_runs(
 run_id TEXT PRIMARY KEY, applied_at TEXT NOT NULL, rolled_back_at TEXT);
CREATE TABLE IF NOT EXISTS sync_documents(
 run_id TEXT NOT NULL, id TEXT PRIMARY KEY, rowid INTEGER NOT NULL,
 applied_at TEXT NOT NULL,
 FOREIGN KEY(run_id) REFERENCES sync_runs(run_id));
CREATE INDEX IF NOT EXISTS sync_documents_run ON sync_documents(run_id);
"""

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
 run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, status TEXT NOT NULL,
 note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS candidates(
 run_id TEXT NOT NULL, id TEXT NOT NULL, source TEXT NOT NULL,
 document_id TEXT NOT NULL, court TEXT NOT NULL, esas_no TEXT NOT NULL,
 karar_no TEXT NOT NULL, karar_tarihi TEXT NOT NULL, text TEXT NOT NULL,
 mevzuat_atif TEXT NOT NULL, content_sha256 TEXT NOT NULL, status TEXT NOT NULL,
 reason TEXT NOT NULL, existing_id TEXT, staged_at TEXT NOT NULL,
 PRIMARY KEY(run_id,id), FOREIGN KEY(run_id) REFERENCES runs(run_id));
CREATE INDEX IF NOT EXISTS candidates_status ON candidates(run_id,status);
CREATE TABLE IF NOT EXISTS source_sync(
 source TEXT PRIMARY KEY, completed_through TEXT, active_run_id TEXT,
 active_day TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gap_days(
 source TEXT NOT NULL, day TEXT NOT NULL, upstream_total INTEGER NOT NULL,
 archive_count INTEGER NOT NULL, run_id TEXT, status TEXT NOT NULL,
 updated_at TEXT NOT NULL, PRIMARY KEY(source, day));
CREATE TABLE IF NOT EXISTS gap_months(
 source TEXT NOT NULL, month TEXT NOT NULL, upstream_total INTEGER NOT NULL,
 archive_count INTEGER NOT NULL, scanned_at TEXT NOT NULL, PRIMARY KEY(source, month));
CREATE TABLE IF NOT EXISTS gap_years(
 source TEXT NOT NULL, year TEXT NOT NULL, range_end TEXT NOT NULL, upstream_total INTEGER NOT NULL,
 archive_count INTEGER NOT NULL, scanned_at TEXT NOT NULL, PRIMARY KEY(source, year));
"""

MAX_FETCH_ATTEMPTS = 3
# Ağ/HTTP düzeyindeki hatalar (Bedesten kesintisi) kararın kendisinden kaynaklanmaz:
# terminal ``failed`` olsalar da bekleme süresinden sonra en çok bu kadar tur yeniden denenir.
# ValidationError: Bedesten'in ``data: null`` zarfı; kesintide görüldü, sonradan belge geliyor
# (25.10.2026 örneklemi). Geri gelen metin yine ``failed_document_body`` denetiminden geçer;
# boş/okunamayan gövde (ValueError) geri alınmaz.
TRANSIENT_FETCH_ERRORS = frozenset({
    "HTTPStatusError", "ValidationError", "TransportError", "NetworkError", "TimeoutException",
    "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
    "ConnectError", "ReadError", "WriteError", "CloseError",
    "RemoteProtocolError", "ProxyError",
})
MAX_TRANSIENT_ROUNDS = 5
TRANSIENT_RETRY_AFTER = timedelta(hours=12)
UNRESOLVED = ("needs_content", "new", "review")


def read_sync_status(state_path: Path) -> dict[str, Any]:
    """Read persistent sync progress without initializing or changing its store."""
    path = Path(state_path)
    empty = {
        "store_status": "missing",
        "sources": [],
        "note": "Kalıcı senkronizasyon durumu bulunamadı; tarama başlatılmadı.",
    }
    if not path.is_file():
        return empty
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as state:
            state.row_factory = sqlite3.Row
            state.execute("PRAGMA query_only=ON")
            tables = {
                row[0]
                for row in state.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            required = {"runs", "candidates", "source_sync"}
            if not required <= tables:
                return {
                    "store_status": "legacy_schema",
                    "missing_tables": sorted(required - tables),
                    "sources": [],
                    "note": "Kalıcı durum şeması bu sürümün senkronizasyon bilgilerini içermiyor.",
                }
            rows = {
                row["source"]: dict(row)
                for row in state.execute(
                    "SELECT source,completed_through,active_run_id,active_day,updated_at FROM source_sync"
                )
            }
            active_ids = [
                row["active_run_id"]
                for row in rows.values()
                if row["active_run_id"]
            ]
            runs = {}
            counts: dict[str, dict[str, int]] = {}
            if active_ids:
                placeholders = ",".join("?" for _ in active_ids)
                runs = {
                    row["run_id"]: dict(row)
                    for row in state.execute(
                        f"SELECT run_id,started_at,status,note FROM runs WHERE run_id IN ({placeholders})",
                        active_ids,
                    )
                }
                for row in state.execute(
                    f"""SELECT run_id,status,count(*) AS count FROM candidates
                        WHERE run_id IN ({placeholders}) GROUP BY run_id,status""",
                    active_ids,
                ):
                    counts.setdefault(row["run_id"], {})[row["status"]] = row["count"]
            gap = []
            if "gap_days" in tables:
                gap = [
                    dict(row)
                    for row in state.execute(
                        """SELECT source,
                             sum(status IN ('queued','discovering','fetching')) AS pending_days,
                             sum(CASE WHEN status IN ('queued','discovering','fetching')
                                 THEN max(upstream_total-archive_count,0) ELSE 0 END) AS missing_estimate,
                             max(CASE WHEN status IN ('queued','discovering','fetching') THEN day END) AS newest_pending_day,
                             min(CASE WHEN status IN ('queued','discovering','fetching') THEN day END) AS oldest_pending_day,
                             sum(status='complete') AS completed_days,
                             max(updated_at) AS last_activity
                           FROM gap_days GROUP BY source ORDER BY source"""
                    )
                ]
            failed_by_source = {
                row["source"]: row["n"]
                for row in state.execute(
                    """SELECT source,count(*) AS n FROM (
                         SELECT id,source FROM candidates
                         WHERE id IN (SELECT id FROM candidates WHERE status='failed')
                         GROUP BY id HAVING sum(status!='failed')=0
                       ) GROUP BY source"""
                )
            }
    except (OSError, sqlite3.Error):
        return {
            "store_status": "unavailable",
            "sources": [],
            "note": "Kalıcı senkronizasyon durumu şu an okunamadı; tarama başlatılmadı.",
        }

    sources = []
    for source in sorted(rows):
        row = rows[source]
        run_id = row["active_run_id"]
        candidate_counts = counts.get(run_id, {}) if run_id else {}
        sources.append(
            {
                "source": source,
                "last_completed_day": row["completed_through"],
                "active_day": row["active_day"],
                "active_run": runs.get(run_id) if run_id else None,
                "active_candidate_counts": candidate_counts,
                "unresolved_candidates": sum(
                    candidate_counts.get(status, 0)
                    for status in ("needs_content", "new", "review")
                ),
                "state_updated_at": row["updated_at"],
            }
        )
    return {
        "store_status": "available",
        "sources": sources,
        "gap_sync": gap,
        "metni_alinamayan_karar": {
            "toplam": sum(failed_by_source.values()),
            "kaynaga_gore": failed_by_source,
            "not": "Kaynakta listelenen ama metni alınamayan kararlar; aramada görünmezler. Künyeyle (esas+karar no) "
            "aranınca ictihat_ara bunları kunye_durumu=kaynakta_var_metin_yok olarak bildirir.",
        },
        "note": (
            "gap_sync: Bedesten'deki günlük karar sayısı arşivden fazla olan ve henüz "
            "tamamlanmamış günler (missing_estimate yaklaşık eksik karar sayısıdır). "
            "Bu günlerdeki kararlar için canlı arama (kaynak=otomatik/canli) kullanın."
        ),
    }


def failed_documents(state_path: Path, esas_no: str, karar_no: str) -> list[dict[str, str]]:
    """Künyesi eşleşen, kaynakta listelenen ama metni alınamayan (status=failed) kararlar; salt okunur, hata olursa boş."""
    def norm(value: Any) -> str:
        return "".join(str(value or "").split())

    path = Path(state_path)
    if not path.is_file() or not norm(esas_no) or not norm(karar_no):
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as state:
            state.execute("PRAGMA query_only=ON")
            # Yalnız hiç başarıyla işlenmemiş kimlikler: sonradan applied/duplicate olan eski failed kayıtları sayılmaz.
            rows = state.execute(
                """SELECT source,court,esas_no,karar_no,karar_tarihi FROM candidates
                   WHERE id IN (SELECT id FROM candidates WHERE status='failed')
                   GROUP BY id HAVING sum(status!='failed')=0"""
            ).fetchall()
    except (OSError, sqlite3.Error):
        return []
    seen, out = set(), []
    for source, court, esas, karar, day in rows:
        if norm(esas) == norm(esas_no) and norm(karar) == norm(karar_no) and (court, day) not in seen:
            seen.add((court, day))
            out.append({"source": source, "court": court, "esas_no": esas, "karar_no": karar, "karar_tarihi": day})
    return out


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _court_key(value: str) -> str:
    return " ".join(tr_lower(value).split())


@dataclass(frozen=True)
class DecisionCandidate:
    """A fully fetched decision which may be appended after deduplication."""

    source: str
    document_id: str
    court: str = ""
    esas_no: str = ""
    karar_no: str = ""
    karar_tarihi: str = ""
    text: str = ""
    mevzuat_atif: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"{self.source}:{self.document_id}"

    @property
    def content_sha256(self) -> str:
        compact = " ".join(self.text.split())
        return hashlib.sha256(compact.encode("utf-8")).hexdigest() if compact else ""

    def validate(self) -> None:
        if self.source not in SOURCES:
            raise ValueError("Desteklenmeyen arşiv kaynağı: " + self.source)
        if not self.document_id.isdigit():
            raise ValueError("Bedesten document_id sayısal olmalı.")
        if self.karar_tarihi:
            try:
                datetime.strptime(self.karar_tarihi, "%Y-%m-%d")
            except ValueError as exc:
                raise ValueError("karar_tarihi YYYY-MM-DD olmalı.") from exc

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> "DecisionCandidate":
        raw_law = value.get("mevzuat_atif") or []
        if not isinstance(raw_law, list) or not all(
            isinstance(item, str) for item in raw_law
        ):
            raise ValueError("mevzuat_atif bir metin listesi olmalı.")
        candidate = cls(
            source=_clean(value.get("source")),
            document_id=_clean(value.get("document_id")),
            court=_clean(value.get("court")),
            esas_no=_clean(value.get("esas_no")),
            karar_no=_clean(value.get("karar_no")),
            karar_tarihi=_clean(value.get("karar_tarihi")),
            text=_clean(value.get("text")),
            mevzuat_atif=tuple(raw_law),
        )
        candidate.validate()
        return candidate


class ArchiveDeduper:
    """Read-only comparison against the existing 11M-document archive."""

    def __init__(self, archive_path: Path):
        self.archive_path = Path(archive_path)

    def classify(self, candidate: DecisionCandidate) -> tuple[str, str, str | None]:
        """Return (status, reason, existing_id).

        Text similarity is deliberately not an automatic merge condition. Court
        templates can be identical while the decision itself differs.
        """
        candidate.validate()
        with closing(
            sqlite3.connect(self.archive_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as con:
            direct = con.execute(
                "SELECT id FROM docs WHERE id=?", (candidate.id,)
            ).fetchone()
            if direct:
                return "duplicate", "exact_document_id", direct[0]
            same_document = con.execute(
                "SELECT id FROM docs WHERE source=? AND document_id=? LIMIT 2",
                (candidate.source, candidate.document_id),
            ).fetchall()
            if len(same_document) == 1:
                return "duplicate", "source_document_id", same_document[0][0]
            if candidate.court and candidate.esas_no and candidate.karar_no:
                rows = con.execute(
                    """SELECT id,court FROM docs
                       WHERE source=? AND esas_no=? AND karar_no=? LIMIT 12""",
                    (candidate.source, candidate.esas_no, candidate.karar_no),
                ).fetchall()
                wanted = court_identity(candidate.court)
                exact = [row[0] for row in rows if court_identity(row[1]) == wanted]
                if len(exact) == 1:
                    return "duplicate", "same_court_and_docket", exact[0]
                # Every court numbers its own files, so the same esas/karar pair
                # in a different court is a different decision, not a conflict.
        if not candidate.text:
            return "needs_content", "full_text_not_fetched", None
        return "new", "not_found", None


class ArchiveSync:
    """Stages candidates outside the main archive and performs explicit writes."""

    def __init__(self, archive_path: Path = INDEX, state_path: Path | None = None):
        self.archive_path = Path(archive_path).resolve()
        self.state_path = Path(state_path or DATA / "archive-sync.sqlite").resolve()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_state()

    def _state(self):
        con = sqlite3.connect(self.state_path, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _init_state(self) -> None:
        with closing(self._state()) as con:
            con.executescript(STATE_SCHEMA)
            columns = {row[1] for row in con.execute("PRAGMA table_info(candidates)")}
            if "retry_rounds" not in columns:
                con.execute(
                    "ALTER TABLE candidates ADD COLUMN retry_rounds INTEGER NOT NULL DEFAULT 0"
                )
            con.commit()

    def start_run(self, note: str = "") -> str:
        run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        with closing(self._state()) as con:
            con.execute(
                "INSERT INTO runs(run_id,started_at,status,note) VALUES(?,?,?,?)",
                (run_id, utc_now(), "staging", note),
            )
            con.commit()
        return run_id

    def stage(
        self,
        run_id: str,
        candidates: Iterable[DecisionCandidate],
        *,
        keep_existing: bool = False,
    ) -> dict[str, int]:
        """Classify and store candidates.

        ``keep_existing`` is for repeated discovery: rows already in the run
        (possibly with fetched text) are left untouched instead of reset.
        """
        deduper = ArchiveDeduper(self.archive_path)
        counts: dict[str, int] = {"new": 0, "duplicate": 0, "review": 0, "needs_content": 0}
        with closing(self._state()) as con:
            if not con.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone():
                raise ValueError("Bilinmeyen çalışma kimliği.")
            known = (
                {r[0] for r in con.execute("SELECT id FROM candidates WHERE run_id=?", (run_id,))}
                if keep_existing
                else set()
            )
            for candidate in candidates:
                if candidate.id in known:
                    continue
                status, reason, existing_id = deduper.classify(candidate)
                counts[status] += 1
                con.execute(
                    """INSERT INTO candidates(
                        run_id,id,source,document_id,court,esas_no,karar_no,karar_tarihi,
                        text,mevzuat_atif,content_sha256,status,reason,existing_id,staged_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(run_id,id) DO UPDATE SET
                        text=excluded.text,mevzuat_atif=excluded.mevzuat_atif,
                        content_sha256=excluded.content_sha256,status=excluded.status,
                        reason=excluded.reason,existing_id=excluded.existing_id,
                        staged_at=excluded.staged_at""",
                    (
                        run_id,
                        candidate.id,
                        candidate.source,
                        candidate.document_id,
                        candidate.court,
                        candidate.esas_no,
                        candidate.karar_no,
                        candidate.karar_tarihi,
                        candidate.text,
                        json.dumps(candidate.mevzuat_atif, ensure_ascii=False),
                        candidate.content_sha256,
                        status,
                        reason,
                        existing_id,
                        utc_now(),
                    ),
                )
            con.commit()
        return counts

    def status(self, run_id: str) -> dict[str, Any]:
        with closing(self._state()) as con:
            run = con.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not run:
                raise ValueError("Bilinmeyen çalışma kimliği.")
            rows = con.execute(
                "SELECT status,count(*) AS count FROM candidates WHERE run_id=? GROUP BY status",
                (run_id,),
            ).fetchall()
        return {"run": dict(run), "candidates": {r["status"]: r["count"] for r in rows}}

    def pending_content(
        self, run_id: str, limit: int, exclude: Iterable[str] = ()
    ) -> list[sqlite3.Row]:
        if limit < 1:
            raise ValueError("limit pozitif olmalı.")
        skip = set(exclude)
        with closing(self._state()) as con:
            rows = con.execute(
                """SELECT * FROM candidates WHERE run_id=? AND status='needs_content'
                   ORDER BY karar_tarihi DESC,id LIMIT ?""",
                (run_id, limit + len(skip)),
            ).fetchall()
        return [r for r in rows if r["id"] not in skip][:limit]

    def adopt_legacy_cursor_runs(self) -> list[dict[str, Any]]:
        """Move day-cursor runs of older versions into the gap pipeline."""
        adopted = []
        with closing(self._state()) as state:
            rows = state.execute(
                "SELECT source,active_run_id,active_day FROM source_sync WHERE active_run_id IS NOT NULL"
            ).fetchall()
        for row in rows:
            source, run_id, day = row["source"], row["active_run_id"], row["active_day"]
            self.requeue_review(run_id)
            if not self.gap_day(source, day):
                self._set_gap_day(source, day, -1, -1, run_id, "fetching")
            with closing(self._state()) as state:
                state.execute(
                    "UPDATE source_sync SET active_run_id=NULL,active_day=NULL,updated_at=? WHERE source=?",
                    (utc_now(), source),
                )
                state.commit()
            adopted.append({"source": source, "day": day, "run_id": run_id})
        return adopted

    def mark_fetch_error(self, run_id: str, decision_id: str, reason: str) -> str:
        """Count a failed full-text fetch; give up only after repeated failures.

        A single timeout must not block the whole day, so the candidate stays
        retryable until MAX_FETCH_ATTEMPTS, then becomes terminal ``failed``.
        """
        with closing(self._state()) as state:
            row = state.execute(
                "SELECT reason FROM candidates WHERE run_id=? AND id=?",
                (run_id, decision_id),
            ).fetchone()
            previous = 0
            if row and row[0].startswith("fetch_error:"):
                try:
                    previous = int(row[0].split(":", 2)[1])
                except ValueError:
                    previous = 0
            attempts = previous + 1
            status = "failed" if attempts >= MAX_FETCH_ATTEMPTS else "needs_content"
            state.execute(
                "UPDATE candidates SET status=?,reason=? WHERE run_id=? AND id=?",
                (status, f"fetch_error:{attempts}:{reason}"[:300], run_id, decision_id),
            )
            state.commit()
        return status

    def requeue_review(self, run_id: str) -> int:
        """Return legacy ``review`` candidates to the normal pipeline.

        Older versions parked fetch errors and cross-court docket matches in
        ``review`` forever; both are now handled automatically.
        """
        with closing(self._state()) as state:
            rows = state.execute(
                "SELECT * FROM candidates WHERE run_id=? AND status='review'", (run_id,)
            ).fetchall()
            state.execute(
                """UPDATE candidates SET status='needs_content',reason='requeued_from_review'
                   WHERE run_id=? AND status='review' AND text=''""",
                (run_id,),
            )
            state.commit()
        with_text = [
            DecisionCandidate(
                r["source"], r["document_id"], r["court"], r["esas_no"], r["karar_no"],
                r["karar_tarihi"], r["text"], tuple(json.loads(r["mevzuat_atif"])),
            )
            for r in rows
            if r["text"]
        ]
        if with_text:
            self.stage(run_id, with_text)
        return len(rows)

    def unresolved(self, run_id: str) -> int:
        with closing(self._state()) as state:
            return state.execute(
                f"SELECT count(*) FROM candidates WHERE run_id=? AND status IN ({','.join('?' for _ in UNRESOLVED)})",
                (run_id, *UNRESOLVED),
            ).fetchone()[0]

    def archive_day_count(self, source: str, day: str) -> int:
        with closing(
            sqlite3.connect(self.archive_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as archive:
            return archive.execute(
                "SELECT count(*) FROM docs INDEXED BY docs_date WHERE source=? AND karar_tarihi=?",
                (source, day),
            ).fetchone()[0]

    def archive_day_courts(self, source: str, day: str) -> dict[str, int]:
        with closing(
            sqlite3.connect(self.archive_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as archive:
            rows = archive.execute(
                "SELECT court, count(*) FROM docs INDEXED BY docs_date WHERE source=? AND karar_tarihi=? GROUP BY court",
                (source, day),
            ).fetchall()
        return {str(court or ""): int(number) for court, number in rows}

    def archive_range_count(self, source: str, start: str, end: str) -> int:
        with closing(
            sqlite3.connect(self.archive_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as archive:
            return archive.execute(
                """SELECT count(*) FROM docs INDEXED BY docs_date
                   WHERE source=? AND karar_tarihi BETWEEN ? AND ?""",
                (source, start, end),
            ).fetchone()[0]

    def gap_day(self, source: str, day: str) -> dict[str, Any] | None:
        with closing(self._state()) as state:
            row = state.execute(
                "SELECT * FROM gap_days WHERE source=? AND day=?", (source, day)
            ).fetchone()
        return dict(row) if row else None

    def open_gap_run(self, source: str, day: str, upstream_total: int, archive_count: int) -> tuple[str, bool]:
        """Reuse the unfinished run for (source, day) or start a new one."""
        if source not in SOURCES:
            raise ValueError("Desteklenmeyen arşiv kaynağı: " + source)
        date.fromisoformat(day)
        previous = self.gap_day(source, day)
        if previous and previous["run_id"] and previous["status"] in ("discovering", "fetching"):
            run_id, created = previous["run_id"], False
        else:
            run_id, created = self.start_run(f"gap:{source}:{day}"), True
        self._set_gap_day(source, day, upstream_total, archive_count, run_id,
                          "discovering" if created else previous["status"])
        return run_id, created

    def _set_gap_day(self, source, day, upstream_total, archive_count, run_id, status) -> None:
        with closing(self._state()) as state:
            state.execute(
                """INSERT INTO gap_days(source,day,upstream_total,archive_count,run_id,status,updated_at)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(source,day) DO UPDATE SET upstream_total=excluded.upstream_total,
                    archive_count=excluded.archive_count,run_id=excluded.run_id,
                    status=excluded.status,updated_at=excluded.updated_at""",
                (source, day, upstream_total, archive_count, run_id, status, utc_now()),
            )
            state.commit()

    def update_gap_upstream(self, source: str, day: str, upstream_total: int) -> None:
        with closing(self._state()) as state:
            state.execute(
                "UPDATE gap_days SET upstream_total=?,updated_at=? WHERE source=? AND day=?",
                (upstream_total, utc_now(), source, day),
            )
            state.commit()

    def set_gap_status(self, source: str, day: str, status: str) -> None:
        with closing(self._state()) as state:
            state.execute(
                "UPDATE gap_days SET status=?,updated_at=? WHERE source=? AND day=?",
                (status, utc_now(), source, day),
            )
            if status == "complete":
                state.execute(
                    "UPDATE runs SET status='complete' WHERE run_id=(SELECT run_id FROM gap_days WHERE source=? AND day=?)",
                    (source, day),
                )
            state.commit()

    def queue_gap_day(self, source: str, day: str, upstream_total: int, archive_count: int) -> bool:
        """Queue a day whose Bedesten total exceeds the archive. False if nothing to do."""
        previous = self.gap_day(source, day)
        if previous and previous["status"] in ("discovering", "fetching", "queued"):
            return False
        if previous and previous["status"] == "complete" and previous["upstream_total"] == upstream_total:
            # Finished before with the same upstream total: only permanently
            # failing documents remain; wait until Bedesten publishes more.
            return False
        self._set_gap_day(source, day, upstream_total, archive_count, None, "queued")
        return True

    def gap_queue(self, sources: Iterable[str], window_start: str = "") -> list[dict[str, Any]]:
        """``window_start`` (ISO): days before it (deep scan of old years) come after the window's days."""
        wanted = list(sources)
        with closing(self._state()) as state:
            return [
                dict(r)
                for r in state.execute(
                    # Started days first (finish what was begun), then the days
                    # where one listing page yields the most missing decisions.
                    f"""SELECT * FROM gap_days
                        WHERE status IN ('queued','discovering','fetching')
                          AND source IN ({','.join('?' for _ in wanted)})
                        ORDER BY status='queued', day < ?,
                          CAST(max(upstream_total-archive_count,0) AS REAL)/max(upstream_total,1) DESC,
                          day DESC, source""",
                    [*wanted, window_start],
                )
            ]

    def last_gap_scan(self, source: str, since_month: str = "") -> str | None:
        """Newest month-scan time (ISO) for a source, or None if never scanned.

        ``since_month`` ('YYYY-MM') limits it to the look-back window: the deep scan of
        older years also records months, and must not make a stale window scan look fresh.
        """
        with closing(self._state()) as state:
            row = state.execute(
                "SELECT max(scanned_at) FROM gap_months WHERE source=? AND month>=?", (source, since_month)
            ).fetchone()
        return row[0] if row and row[0] else None

    def requeue_incomplete(self, sources: Iterable[str]) -> int:
        """Put days whose listing stopped early back in the queue.

        The month scan only revisits a month when Bedesten's month total
        changed, so an ``incomplete`` day in an older month would never return.
        """
        wanted = list(sources)
        with closing(self._state()) as state:
            cursor = state.execute(
                f"""UPDATE gap_days SET status='queued',updated_at=?
                    WHERE status='incomplete' AND source IN ({','.join('?' for _ in wanted)})""",
                [utc_now(), *wanted],
            )
            state.commit()
            return cursor.rowcount

    def requeue_transient_failures(
        self, sources: Iterable[str], *, now: datetime | None = None
    ) -> int:
        """Retry decisions that failed only because Bedesten was unreachable.

        Their day was closed as ``complete`` and, with an unchanged upstream
        total, would never be visited again: the decision would be lost for
        good. After a cool-down they return to their day's run, at most
        ``MAX_TRANSIENT_ROUNDS`` times.
        """
        wanted = list(sources)
        cutoff = ((now or datetime.now(UTC)).astimezone(UTC) - TRANSIENT_RETRY_AFTER).isoformat()
        with closing(self._state()) as state:
            rows = state.execute(
                f"""SELECT c.run_id,c.id,c.reason,g.source,g.day FROM candidates c
                    JOIN gap_days g ON g.run_id=c.run_id JOIN runs r ON r.run_id=c.run_id
                    WHERE c.status='failed' AND r.status!='rolled_back' AND c.retry_rounds<? AND g.status='complete'
                      AND g.updated_at<? AND g.source IN ({','.join('?' for _ in wanted)})""",
                [MAX_TRANSIENT_ROUNDS, cutoff, *wanted],
            ).fetchall()
            rows = [r for r in rows if r["reason"].rsplit(":", 1)[-1] in TRANSIENT_FETCH_ERRORS]
            for row in rows:
                state.execute(
                    """UPDATE candidates SET status='needs_content',reason=?,
                       retry_rounds=retry_rounds+1 WHERE run_id=? AND id=?""",
                    ("transient_retry:" + row["reason"].rsplit(":", 1)[-1], row["run_id"], row["id"]),
                )
            for source, day in {(r["source"], r["day"]) for r in rows}:
                state.execute(
                    "UPDATE gap_days SET status='fetching',updated_at=? WHERE source=? AND day=?",
                    (utc_now(), source, day),
                )
            state.commit()
        return len(rows)

    def requeue_short_listings(
        self, sources: Iterable[str], *, now: datetime | None = None
    ) -> int:
        """Return days parked after a short listing once the cool-down has passed."""
        wanted = list(sources)
        cutoff = ((now or datetime.now(UTC)).astimezone(UTC) - TRANSIENT_RETRY_AFTER).isoformat()
        with closing(self._state()) as state:
            cursor = state.execute(
                f"""UPDATE gap_days SET status='queued',updated_at=?
                    WHERE status='listing_short' AND updated_at<?
                      AND source IN ({','.join('?' for _ in wanted)})""",
                [utc_now(), cutoff, *wanted],
            )
            state.commit()
            return cursor.rowcount

    def requeue_empty_complete_days(self, sources: Iterable[str]) -> int:
        """Reopen days closed with an empty listing although Bedesten counted
        more decisions than the archive held.

        A finished day always has staged candidates (new or duplicate); none
        means the listing came back empty during an outage.
        """
        wanted = list(sources)
        with closing(self._state()) as state:
            cursor = state.execute(
                f"""UPDATE gap_days SET status='queued',updated_at=?
                    WHERE status='complete' AND upstream_total>max(archive_count,0)
                      AND source IN ({','.join('?' for _ in wanted)})
                      AND NOT EXISTS (SELECT 1 FROM candidates c WHERE c.run_id=gap_days.run_id)""",
                [utc_now(), *wanted],
            )
            state.commit()
            return cursor.rowcount

    def gap_month(self, source: str, month: str) -> dict[str, Any] | None:
        with closing(self._state()) as state:
            row = state.execute(
                "SELECT * FROM gap_months WHERE source=? AND month=?", (source, month)
            ).fetchone()
        return dict(row) if row else None

    def record_gap_month(self, source: str, month: str, upstream_total: int, archive_count: int) -> None:
        with closing(self._state()) as state:
            state.execute(
                """INSERT INTO gap_months(source,month,upstream_total,archive_count,scanned_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(source,month) DO UPDATE SET upstream_total=excluded.upstream_total,
                    archive_count=excluded.archive_count,scanned_at=excluded.scanned_at""",
                (source, month, upstream_total, archive_count, utc_now()),
            )
            state.commit()

    def gap_year(self, source: str, year: str) -> dict[str, Any] | None:
        with closing(self._state()) as state:
            row = state.execute(
                "SELECT * FROM gap_years WHERE source=? AND year=?", (source, year)
            ).fetchone()
        return dict(row) if row else None

    def record_gap_year(
        self, source: str, year: str, range_end: str, upstream_total: int, archive_count: int
    ) -> None:
        with closing(self._state()) as state:
            state.execute(
                """INSERT INTO gap_years(source,year,range_end,upstream_total,archive_count,scanned_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(source,year) DO UPDATE SET range_end=excluded.range_end,
                    upstream_total=excluded.upstream_total,archive_count=excluded.archive_count,
                    scanned_at=excluded.scanned_at""",
                (source, year, range_end, upstream_total, archive_count, utc_now()),
            )
            state.commit()

    def deep_scan_fresh_years(self, source: str, newer_than: str) -> dict[str, str]:
        """{year: range_end} of old years of a source fully checked after ``newer_than`` (ISO)."""
        with closing(self._state()) as state:
            return {
                r[0]: r[1]
                for r in state.execute(
                    "SELECT year, range_end FROM gap_years WHERE source=? AND scanned_at>?",
                    (source, newer_than),
                )
            }

    def gap_summary(self) -> list[dict[str, Any]]:
        with closing(self._state()) as state:
            rows = state.execute(
                """SELECT source,status,count(*) AS days,
                          sum(max(upstream_total-archive_count,0)) AS missing
                   FROM gap_days GROUP BY source,status ORDER BY source,status"""
            ).fetchall()
        return [dict(r) for r in rows]

    def open_source_day(self, source: str) -> tuple[str, str, bool]:
        """Return (run_id, calendar_day, created) for one source's next day."""
        if source not in SOURCES:
            raise ValueError("Desteklenmeyen arşiv kaynağı: " + source)
        with closing(self._state()) as state:
            row = state.execute(
                "SELECT active_run_id,active_day,completed_through FROM source_sync WHERE source=?",
                (source,),
            ).fetchone()
            if row and row["active_run_id"]:
                return row["active_run_id"], row["active_day"], False
            if row and row["completed_through"]:
                day = (date.fromisoformat(row["completed_through"]) + timedelta(days=1)).isoformat()
            else:
                with closing(
                    sqlite3.connect(self.archive_path.resolve().as_uri() + "?mode=ro", uri=True)
                ) as archive:
                    latest = archive.execute(
                        "SELECT max(karar_tarihi) FROM docs WHERE source=?", (source,)
                    ).fetchone()[0]
                if not latest:
                    raise RuntimeError("Kaynak için başlangıç tarihi bulunamadı.")
                day = (date.fromisoformat(latest) + timedelta(days=1)).isoformat()
        run_id = self.start_run(f"incremental:{source}:{day}")
        with closing(self._state()) as state:
            state.execute(
                """INSERT INTO source_sync(source,completed_through,active_run_id,active_day,updated_at)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(source) DO UPDATE SET active_run_id=excluded.active_run_id,
                    active_day=excluded.active_day,updated_at=excluded.updated_at""",
                (source, None, run_id, day, utc_now()),
            )
            state.commit()
        return run_id, day, True

    def complete_source_day(self, source: str, run_id: str, day: str) -> None:
        with closing(self._state()) as state:
            row = state.execute(
                "SELECT active_run_id,active_day FROM source_sync WHERE source=?", (source,)
            ).fetchone()
            if not row or row["active_run_id"] != run_id or row["active_day"] != day:
                raise RuntimeError("Kaynak çalışması artık etkin değil.")
            state.execute("UPDATE runs SET status='complete' WHERE run_id=?", (run_id,))
            state.execute(
                """UPDATE source_sync SET completed_through=?,active_run_id=NULL,
                   active_day=NULL,updated_at=? WHERE source=?""",
                (day, utc_now(), source),
            )
            state.commit()

    def mark_run_review(self, run_id: str, reason: str) -> None:
        with closing(self._state()) as state:
            state.execute("UPDATE runs SET status='review',note=? WHERE run_id=?", (reason[:300], run_id))
            state.commit()

    def apply(self, run_id: str, batch_size: int = 100) -> dict[str, int]:
        """Append only staged new full texts. Repeating this operation is safe."""
        if batch_size < 1 or batch_size > 1000:
            raise ValueError("batch_size 1 ile 1000 arasında olmalı.")
        with closing(self._state()) as state:
            pending = state.execute(
                "SELECT * FROM candidates WHERE run_id=? AND status='new' ORDER BY id",
                (run_id,),
            ).fetchall()
        if not pending:
            return {"applied": 0, "skipped": 0}
        lock = FileLock(str(self.archive_path) + ".writer.lock", timeout=0)
        try:
            lock.acquire()
        except Timeout:
            raise RuntimeError("Arşiv başka bir yazıcı tarafından kullanılıyor.") from None
        applied = 0
        skipped = 0
        try:
            with closing(sqlite3.connect(self.archive_path, timeout=30)) as archive:
                archive.execute("PRAGMA journal_mode=WAL")
                archive.execute("PRAGMA synchronous=NORMAL")
                archive.executescript(SYNC_SCHEMA)
                for offset in range(0, len(pending), batch_size):
                    group = pending[offset : offset + batch_size]
                    group_applied: list[str] = []
                    with archive:
                        archive.execute(
                            "INSERT OR IGNORE INTO sync_runs(run_id,applied_at) VALUES(?,?)",
                            (run_id, utc_now()),
                        )
                        for row in group:
                            existing = archive.execute(
                                "SELECT 1 FROM docs WHERE id=?", (row["id"],)
                            ).fetchone()
                            if existing:
                                skipped += 1
                                self._mark_duplicate(run_id, row["id"], "already_present_during_apply")
                                continue
                            cursor = archive.execute(
                                """INSERT INTO docs(
                                    id,source,document_id,court,court_fold,esas_no,karar_no,
                                    karar_tarihi,text,text_len,mevzuat_atif,quality_note)
                                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (
                                    row["id"], row["source"], row["document_id"], row["court"],
                                    _court_key(row["court"]), row["esas_no"], row["karar_no"],
                                    row["karar_tarihi"], row["text"], len(row["text"]),
                                    row["mevzuat_atif"], "bedesten_sync:" + run_id,
                                ),
                            )
                            rowid = cursor.lastrowid
                            archive.execute(
                                "INSERT INTO body_fts(rowid,text) VALUES(?,?)",
                                (rowid, tr_lower(row["text"])),
                            )
                            archive.execute(
                                "INSERT INTO sync_documents(run_id,id,rowid,applied_at) VALUES(?,?,?,?)",
                                (run_id, row["id"], rowid, utc_now()),
                            )
                            group_applied.append(row["id"])
                            applied += 1
                    if group_applied:
                        self._mark_applied(run_id, group_applied)
            with closing(self._state()) as state:
                state.execute("UPDATE runs SET status='applied' WHERE run_id=?", (run_id,))
                state.commit()
        finally:
            lock.release()
        return {"applied": applied, "skipped": skipped}

    def _mark_duplicate(self, run_id: str, decision_id: str, reason: str) -> None:
        with closing(self._state()) as state:
            state.execute(
                "UPDATE candidates SET status='duplicate',reason=? WHERE run_id=? AND id=?",
                (reason, run_id, decision_id),
            )
            state.commit()

    def _mark_applied(self, run_id: str, decision_ids: list[str]) -> None:
        with closing(self._state()) as state:
            # The text now lives in the archive; keep only its sha256 here so
            # the state store (copied by backups and mirroring) stays small.
            state.executemany(
                "UPDATE candidates SET status='applied',reason='appended',text='' WHERE run_id=? AND id=?",
                [(run_id, decision_id) for decision_id in decision_ids],
            )
            state.commit()

    def rollback(self, run_id: str) -> int:
        """Remove only records inserted by this run; original corpus is untouched."""
        lock = FileLock(str(self.archive_path) + ".writer.lock", timeout=0)
        try:
            lock.acquire()
        except Timeout:
            raise RuntimeError("Arşiv başka bir yazıcı tarafından kullanılıyor.") from None
        removed = 0
        try:
            with closing(sqlite3.connect(self.archive_path, timeout=30)) as archive:
                archive.execute("PRAGMA journal_mode=WAL")
                rows = archive.execute(
                    """SELECT s.id,s.rowid,d.text FROM sync_documents s
                       JOIN docs d ON d.rowid=s.rowid AND d.id=s.id
                       WHERE s.run_id=? ORDER BY s.rowid DESC""",
                    (run_id,),
                ).fetchall()
                with archive:
                    for decision_id, rowid, text in rows:
                        # body_fts is contentless FTS5. Its documented delete
                        # command must repeat the indexed text; ordinary DELETE
                        # is intentionally rejected by SQLite.
                        archive.execute(
                            "INSERT INTO body_fts(body_fts,rowid,text) VALUES('delete',?,?)",
                            (rowid, tr_lower(text)),
                        )
                        archive.execute("DELETE FROM docs WHERE rowid=? AND id=?", (rowid, decision_id))
                        archive.execute("DELETE FROM sync_documents WHERE id=?", (decision_id,))
                        removed += 1
                    archive.execute(
                        "UPDATE sync_runs SET rolled_back_at=? WHERE run_id=?",
                        (utc_now(), run_id),
                    )
            with closing(self._state()) as state:
                state.execute("UPDATE runs SET status='rolled_back' WHERE run_id=?", (run_id,))
                state.commit()
        finally:
            lock.release()
        return removed


def _read_jsonl(path: Path) -> Iterable[DecisionCandidate]:
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSONL satır {line_number} okunamadı.") from exc
        if not isinstance(value, dict):
            raise ValueError(f"JSONL satır {line_number} nesne olmalı.")
        yield DecisionCandidate.from_mapping(value)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=INDEX)
    parser.add_argument("--state", type=Path, default=DATA / "archive-sync.sqlite")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="Yeni, boş bir güncelleme çalışması başlat")
    start.add_argument("--note", default="")
    stage = commands.add_parser("stage-jsonl", help="Adayları yerel JSONL dosyasından hazırla")
    stage.add_argument("run_id")
    stage.add_argument("input", type=Path)
    view = commands.add_parser("status", help="Hazırlanan çalışmanın özetini göster")
    view.add_argument("run_id")
    apply = commands.add_parser("apply", help="Yalnız yeni tam metinleri ana arşive ekle")
    apply.add_argument("run_id")
    apply.add_argument("--batch-size", type=int, default=100)
    rollback = commands.add_parser("rollback", help="Bir çalışmanın yalnız eklediği kararları geri al")
    rollback.add_argument("run_id")
    args = parser.parse_args()
    sync = ArchiveSync(args.archive, args.state)
    if args.command == "start":
        result: Any = {"run_id": sync.start_run(args.note)}
    elif args.command == "stage-jsonl":
        result = sync.stage(args.run_id, _read_jsonl(args.input))
    elif args.command == "status":
        result = sync.status(args.run_id)
    elif args.command == "apply":
        result = sync.apply(args.run_id, args.batch_size)
    else:
        result = {"removed": sync.rollback(args.run_id)}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
