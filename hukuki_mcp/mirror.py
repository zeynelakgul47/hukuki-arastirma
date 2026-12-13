"""Mirror the remote (VPS) incremental sync state into the local archive.

While the VPS is rented it is the only writer of new decisions. The local
archive must end up with exactly the same documents, because after the rental
period it is the only copy that remains. This module imports a foreign
``archive-sync.sqlite`` into the local state store and then reuses the tested
``ArchiveSync.apply`` insert path, so both archives get identical rows with the
same ``quality_note`` (``bedesten_sync:<run_id>``).

Nothing here contacts the network, and nothing is written to the local archive
when ``--dry-run`` is used.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from .archive_sync import STATE_SCHEMA, ArchiveSync
from .config import DATA, INDEX


def _open_readonly(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    return con


def import_state(
    source: Path,
    *,
    archive: Path = INDEX,
    state: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Mirror the remote *bookkeeping* into the local store.

    Only the remote database tells which documents the remote archive actually
    contains, so this function never inserts documents itself: it copies runs,
    candidates and the day cursor verbatim, and ``apply_export`` then adds
    exactly the documents the remote archive holds. Staged-but-unapplied
    candidates must stay unapplied locally too, otherwise the two archives
    would diverge.
    """
    source = Path(source)
    if not source.is_file():
        raise FileNotFoundError("Uzak senkron durumu bulunamadı: " + str(source))
    sync = ArchiveSync(archive, state)
    report: dict[str, Any] = {
        "source_state": str(source),
        "local_archive": str(sync.archive_path),
        "local_state": str(sync.state_path),
        "dry_run": dry_run,
        "runs": [],
        "applied_in_remote_archive": 0,
    }
    with closing(_open_readonly(source)) as remote, closing(sync._state()) as local:
        local.executescript(STATE_SCHEMA)
        runs = remote.execute(
            "SELECT run_id,started_at,status,note FROM runs ORDER BY started_at"
        ).fetchall()
        for run in runs:
            local.execute(
                """INSERT INTO runs(run_id,started_at,status,note) VALUES(?,?,?,?)
                   ON CONFLICT(run_id) DO UPDATE SET
                     started_at=excluded.started_at, status=excluded.status,
                     note=excluded.note""",
                (run["run_id"], run["started_at"], run["status"], run["note"]),
            )
            staged = 0
            applied = 0
            for row in remote.execute(
                "SELECT * FROM candidates WHERE run_id=?", (run["run_id"],)
            ):
                if row["status"] == "applied":
                    applied += 1
                local.execute(
                    """INSERT INTO candidates(
                        run_id,id,source,document_id,court,esas_no,karar_no,karar_tarihi,
                        text,mevzuat_atif,content_sha256,status,reason,existing_id,staged_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(run_id,id) DO UPDATE SET
                         source=excluded.source, document_id=excluded.document_id,
                         court=excluded.court, esas_no=excluded.esas_no,
                         karar_no=excluded.karar_no, karar_tarihi=excluded.karar_tarihi,
                         text=excluded.text, mevzuat_atif=excluded.mevzuat_atif,
                         content_sha256=excluded.content_sha256, status=excluded.status,
                         reason=excluded.reason, existing_id=excluded.existing_id,
                         staged_at=excluded.staged_at""",
                    (
                        row["run_id"],
                        row["id"],
                        row["source"],
                        row["document_id"],
                        row["court"],
                        row["esas_no"],
                        row["karar_no"],
                        row["karar_tarihi"],
                        row["text"],
                        row["mevzuat_atif"],
                        row["content_sha256"],
                        row["status"],
                        row["reason"],
                        row["existing_id"],
                        row["staged_at"],
                    ),
                )
                staged += 1
            report["runs"].append(
                {
                    "run_id": run["run_id"],
                    "status": run["status"],
                    "candidates": staged,
                    "applied_in_remote": applied,
                }
            )
            report["applied_in_remote_archive"] += applied
        if dry_run:
            # --dry-run must leave the local store exactly as it was.
            local.rollback()
        else:
            # The VPS is the writer while it is rented, so its gap queue (shown
            # by kaynak_durumu) and its cursor win.
            remote_tables = {
                r[0] for r in remote.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "gap_days" in remote_tables:
                local.execute("DELETE FROM gap_days")
                local.executemany(
                    "INSERT INTO gap_days VALUES(?,?,?,?,?,?,?)",
                    [tuple(r) for r in remote.execute(
                        "SELECT source,day,upstream_total,archive_count,run_id,status,updated_at FROM gap_days"
                    )],
                )
            for row in remote.execute(
                """SELECT source,completed_through,active_run_id,active_day,updated_at
                   FROM source_sync"""
            ):
                local.execute(
                    """INSERT OR REPLACE INTO source_sync(
                           source,completed_through,active_run_id,active_day,updated_at)
                       VALUES(?,?,?,?,?)""",
                    (
                        row["source"],
                        row["completed_through"],
                        row["active_run_id"],
                        row["active_day"],
                        row["updated_at"],
                    ),
                )
            local.commit()
    return report


EXPORT_COLUMNS = (
    "id",
    "source",
    "document_id",
    "court",
    "esas_no",
    "karar_no",
    "karar_tarihi",
    "text",
    "mevzuat_atif",
    "quality_note",
)


def archive_digest(path: Path = INDEX, *, progress=None, max_rowid: int | None = None) -> dict[str, Any]:
    """Index-only fingerprint: equal values mean the same document identities.

    Reading every row of ``docs`` would stream roughly 54 GB. The unique id
    index alone answers "do these archives hold the same documents" in seconds,
    and ``synced_digest`` then proves the mirrored texts byte for byte.
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError("Arşiv indeksi bulunamadı: " + str(path))
    digest = hashlib.sha256()
    count = 0
    with closing(_open_readonly(path)) as con:
        # max_rowid: compare only what an export up to that row carried, so a
        # writer that keeps appending on the VPS does not make the check fail.
        sql, params = ("SELECT id FROM docs ORDER BY id", ())
        if max_rowid is not None:
            sql, params = ("SELECT id FROM docs WHERE rowid<=? ORDER BY id", (max_rowid,))
        for row in con.execute(sql, params):
            digest.update(row[0].encode("utf-8"))
            digest.update(b"\n")
            count += 1
            if progress and count % 1_000_000 == 0:
                progress(f"{count:,} kimlik tarandı")
    return {
        "path": str(path),
        "documents": count,
        "bytes": path.stat().st_size,
        "digest": digest.hexdigest(),
    }


def synced_documents(
    path: Path = INDEX, *, after_rowid: int = 0, by_rowid: bool = False, max_rowid: int | None = None
):
    """Yield documents the incremental sync appended, streaming (no fetchall).

    ``after_rowid`` exports only documents appended after an earlier export;
    the remote archive is the single writer, so its rowids only grow.
    """
    order = "d.rowid" if by_rowid else "s.id"
    query = (
        "SELECT s.id, d.source, d.document_id, COALESCE(d.court,''),"
        " COALESCE(d.esas_no,''), COALESCE(d.karar_no,''), COALESCE(d.karar_tarihi,''),"
        " d.text, COALESCE(d.mevzuat_atif,'[]'), COALESCE(d.quality_note,''), s.run_id,"
        " d.rowid"
        " FROM sync_documents s JOIN docs d ON d.rowid = s.rowid"
        f" WHERE d.rowid > ? AND d.rowid <= ? ORDER BY {order}"
    )
    with closing(_open_readonly(path)) as con:
        try:
            cursor = con.execute(query, (after_rowid, max_rowid if max_rowid is not None else 2**62))
        except sqlite3.OperationalError:
            return
        for row in cursor:
            yield dict(zip((*EXPORT_COLUMNS, "run_id", "archive_rowid"), row))


def synced_digest(path: Path = INDEX, *, max_rowid: int | None = None) -> dict[str, Any]:
    """Fingerprint of the mirrored documents, including their full text."""
    digest = hashlib.sha256()
    count = 0
    for row in synced_documents(path, max_rowid=max_rowid):
        digest.update(
            "\x1f".join(str(row[column]) for column in EXPORT_COLUMNS).encode("utf-8")
        )
        digest.update(b"\n")
        count += 1
    return {"documents": count, "digest": digest.hexdigest()}


def export_synced(path: Path = INDEX, out=None, *, after_rowid: int = 0) -> int:
    """Write the mirrored documents as JSON Lines so another archive can take
    them without re-downloading the 54 GB index."""
    stream = out or sys.stdout
    count = 0
    for row in synced_documents(path, after_rowid=after_rowid, by_rowid=True):
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        count += 1
    return count


def apply_export(
    source: Path,
    *,
    archive: Path = INDEX,
    state: Path | None = None,
) -> dict[str, Any]:
    """Insert exported documents into a local archive, preserving provenance."""
    from filelock import FileLock, Timeout

    from .archive_sync import SYNC_SCHEMA, _court_key, utc_now
    from .query import tr_lower

    archive = Path(archive).resolve()
    ArchiveSync(archive, state)  # ensure the local state store exists
    report = {"scanned": 0, "inserted": 0, "skipped": 0, "max_remote_rowid": 0}

    def rows():
        with Path(source).open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    yield json.loads(line)

    lock = FileLock(str(archive) + ".writer.lock", timeout=0)
    try:
        lock.acquire()
    except Timeout:
        raise RuntimeError("Arşiv başka bir yazıcı tarafından kullanılıyor.") from None
    try:
        # Autocommit mode: transactions are opened explicitly, 500 rows each.
        # One transaction per row is very slow on a 54 GB database; a single
        # one for everything would hold the writer lock for too long.
        with closing(sqlite3.connect(archive, timeout=30, isolation_level=None)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.executescript(SYNC_SCHEMA)
            pending = 0
            con.execute("BEGIN")
            try:
                for row in rows():
                    report["scanned"] += 1
                    report["max_remote_rowid"] = max(
                        report["max_remote_rowid"], int(row.get("archive_rowid") or 0)
                    )
                    if con.execute("SELECT 1 FROM docs WHERE id=?", (row["id"],)).fetchone():
                        report["skipped"] += 1
                        continue
                    quality = str(row.get("quality_note") or "")
                    run_id = (
                        quality.split("bedesten_sync:", 1)[1]
                        if quality.startswith("bedesten_sync:")
                        else "mirror-import"
                    )
                    cursor = con.execute(
                        """INSERT INTO docs(
                            id,source,document_id,court,court_fold,esas_no,karar_no,
                            karar_tarihi,text,text_len,mevzuat_atif,quality_note)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            row["id"],
                            row["source"],
                            row["document_id"],
                            row.get("court") or "",
                            _court_key(row.get("court") or ""),
                            row.get("esas_no") or "",
                            row.get("karar_no") or "",
                            row.get("karar_tarihi") or "",
                            row["text"],
                            len(row["text"]),
                            row.get("mevzuat_atif") or "[]",
                            quality or ("bedesten_sync:" + run_id),
                        ),
                    )
                    rowid = cursor.lastrowid
                    con.execute(
                        "INSERT INTO body_fts(rowid,text) VALUES(?,?)",
                        (rowid, tr_lower(row["text"])),
                    )
                    con.execute(
                        "INSERT OR IGNORE INTO sync_runs(run_id,applied_at) VALUES(?,?)",
                        (run_id, utc_now()),
                    )
                    con.execute(
                        "INSERT OR REPLACE INTO sync_documents(run_id,id,rowid,applied_at)"
                        " VALUES(?,?,?,?)",
                        (run_id, row["id"], rowid, utc_now()),
                    )
                    report["inserted"] += 1
                    pending += 1
                    if pending >= 500:
                        con.execute("COMMIT")
                        con.execute("BEGIN")
                        pending = 0
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
    finally:
        lock.release()
    return report


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=INDEX)
    parser.add_argument("--state", type=Path, default=DATA / "archive-sync.sqlite")
    commands = parser.add_subparsers(dest="command", required=True)
    imp = commands.add_parser(
        "import", help="VPS senkron durumunu içeri al ve yerelde uygula"
    )
    imp.add_argument("state_db", type=Path)
    imp.add_argument("--dry-run", action="store_true")
    dig = commands.add_parser("digest", help="Arşivin içerik parmak izini üret")
    dig.add_argument("--archive", type=Path, dest="digest_archive")
    dig.add_argument("--max-rowid", type=int, default=None)
    exp = commands.add_parser(
        "export", help="Senkronla eklenen belgeleri JSON Lines olarak yaz"
    )
    exp.add_argument("--archive", type=Path, dest="export_archive")
    exp.add_argument("--after-rowid", type=int, default=0)
    app_exp = commands.add_parser(
        "apply-export", help="Dışa aktarılmış belgeleri yerel arşive ekle"
    )
    app_exp.add_argument("export_file", type=Path)
    args = parser.parse_args()
    if args.command == "import":
        result = import_state(
            args.state_db,
            archive=args.archive,
            state=args.state,
            dry_run=args.dry_run,
        )
    elif args.command == "digest":
        target = args.digest_archive or args.archive
        result = {
            "archive": archive_digest(
                target,
                progress=lambda line: print(line, file=sys.stderr, flush=True),
                max_rowid=args.max_rowid,
            ),
            "synced": synced_digest(target, max_rowid=args.max_rowid),
        }
    elif args.command == "export":
        count = export_synced(args.export_archive or args.archive, after_rowid=args.after_rowid)
        print(f"# {count} belge dışa aktarıldı", file=sys.stderr)
        return
    else:
        result = apply_export(args.export_file, archive=args.archive, state=args.state)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
