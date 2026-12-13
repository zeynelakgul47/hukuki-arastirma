"""Resumable, single-writer SQLite FTS index. Source Parquet is never modified."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

from filelock import FileLock, Timeout

from .config import INDEX, archive_data
from .query import compile_query, court_matches, court_prefilter, excerpt, term_support, tr_lower

SOURCES = ("yargitay", "danistay", "emsal", "aym_bb", "aym_norm")
# FTS eşleşmesi bu sayıdan azsa terim 'nadir': FTS önde basit sorgu (süzgeç az satıra uygulanır) en hızlısıdır.
RARE_FTS_MATCHES = 20000
# Tarih aralığında (kaynaklarla) bu kadardan az belge varsa aralık 'dar': alaka sırasında üyelik testi kazandırır;
# geniş aralıkta rank sırasında yürümek zaten hızlıdır (üyelik tablosu milyonlarca satır olur).
NARROW_DATE_DOCS = 200000
SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
 rowid INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
 document_id TEXT NOT NULL, court TEXT, court_fold TEXT, esas_no TEXT,
 karar_no TEXT, karar_tarihi TEXT, text TEXT NOT NULL, text_len INTEGER,
 mevzuat_atif TEXT, quality_note TEXT);
CREATE INDEX IF NOT EXISTS docs_identity ON docs(document_id);
CREATE INDEX IF NOT EXISTS docs_docket ON docs(esas_no,karar_no,source);
CREATE INDEX IF NOT EXISTS docs_karar ON docs(karar_no,source);
CREATE INDEX IF NOT EXISTS docs_date ON docs(source,karar_tarihi DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS body_fts USING fts5(text, content='', tokenize='unicode61 remove_diacritics 0');
CREATE TABLE IF NOT EXISTS imports (
 file TEXT PRIMARY KEY, signature TEXT NOT NULL, expected INTEGER NOT NULL,
 next_group INTEGER NOT NULL DEFAULT 0, next_offset INTEGER NOT NULL DEFAULT 0,
 imported INTEGER NOT NULL DEFAULT 0, complete INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
"""


def now():
    return datetime.now(UTC).isoformat()


class ArchiveIndex:
    def __init__(self, path: Path = INDEX):
        # Resolve so the writer lock file is identical for every caller.
        self.path = Path(path).expanduser().resolve()

    @contextmanager
    def connect(self, write=False):
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(self.path, timeout=30)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.execute("PRAGMA cache_size=-262144")
        else:
            con = sqlite3.connect(
                self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10
            )
            con.execute("PRAGMA query_only=ON")
        con.row_factory = sqlite3.Row
        try:
            yield con
        finally:
            con.close()

    def _signature(self):
        """Changes whenever the archive or its WAL is written."""
        parts = []
        for path in (self.path, Path(str(self.path) + "-wal")):
            try:
                stat = path.stat()
                parts.append((stat.st_size, stat.st_mtime_ns))
            except OSError:
                parts.append(None)
        return tuple(parts)

    def status(self):
        if not self.path.exists():
            return {
                "ready": False,
                "complete": False,
                "indexed": 0,
                "message": "Önce arşiv indeksini oluşturun.",
            }
        # Every search reports coverage; recomputing it per call cost 0.2 s
        # warm and tens of seconds on a cold VPS page cache.
        signature = self._signature()
        cached = getattr(self, "_status_cache", None)
        if cached and cached[0] == signature:
            return dict(cached[1])
        value = self._compute_status()
        self._status_cache = (signature, value)
        return dict(value)

    def _compute_status(self):
        with self.connect() as con:
            rows = [dict(r) for r in con.execute("SELECT * FROM imports ORDER BY file")]
            indexed = sum(r["imported"] for r in rows)
            expected = sum(r["expected"] for r in rows)
            # The corpus import count above does not include decisions appended by
            # the incremental sync, so report those separately for parity checks.
            try:
                synced = con.execute("SELECT count(*) FROM sync_documents").fetchone()[0]
            except sqlite3.OperationalError:
                synced = 0
            # Every row of docs comes from a Parquet import or a sync/mirror
            # insert (which always records sync_documents; rollback removes
            # both), so this equals count(*) without scanning 11M rows.
            documents = indexed + synced
            return {
                "ready": indexed > 0,
                "complete": bool(rows) and all(r["complete"] for r in rows),
                "indexed": indexed,
                "expected": expected,
                "documents": documents,
                "synced_documents": synced,
                "files": rows,
                "path": str(self.path),
                "bytes": self.path.stat().st_size,
                "semantic": {"ready": False, "indexed": 0},
            }

    def build(
        self,
        root: Path | None = None,
        batch_size=2000,
        max_batches=None,
        progress=print,
    ):
        import pyarrow.parquet as pq

        root = Path(root) if root else archive_data()
        files = sorted(root.glob("*/*.parquet"))
        if not files:
            raise ValueError("Parquet dosyası bulunamadı.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = FileLock(str(self.path) + ".writer.lock", timeout=0)
        try:
            lock.acquire()
        except Timeout:
            raise RuntimeError(
                "İndeksleme zaten başka bir süreçte çalışıyor."
            ) from None
        batches = 0
        started = time.monotonic()
        try:
            with self.connect(write=True) as con:
                con.executescript(SCHEMA)
                version = con.execute(
                    "SELECT value FROM settings WHERE key='schema_version'"
                ).fetchone()
                if version and version[0] != "1":
                    raise RuntimeError(
                        "İndeks sürümü farklı; ayrı bir indeks yolu kullanın."
                    )
                con.execute(
                    "INSERT OR IGNORE INTO settings VALUES('schema_version','1')"
                )
                for p in files:
                    meta = pq.ParquetFile(p).metadata
                    signature = (
                        f"{p.stat().st_size}:{p.stat().st_mtime_ns}:{meta.num_rows}"
                    )
                    rel = p.relative_to(root).as_posix()
                    old = con.execute(
                        "SELECT signature FROM imports WHERE file=?", (rel,)
                    ).fetchone()
                    if old and old[0] != signature:
                        raise RuntimeError(
                            f"Kaynak değişmiş: {rel}. Mevcut indekse karıştırılmadı."
                        )
                    con.execute(
                        "INSERT OR IGNORE INTO imports(file,signature,expected) VALUES(?,?,?)",
                        (rel, signature, meta.num_rows),
                    )
                con.commit()
                rowid = con.execute(
                    "SELECT coalesce(max(rowid),0) FROM docs"
                ).fetchone()[0]
                for p in files:
                    rel = p.relative_to(root).as_posix()
                    state = con.execute(
                        "SELECT * FROM imports WHERE file=?", (rel,)
                    ).fetchone()
                    if state["complete"]:
                        continue
                    pf = pq.ParquetFile(p)
                    for group in range(state["next_group"], pf.num_row_groups):
                        skip = (
                            state["next_offset"] if group == state["next_group"] else 0
                        )
                        offset = 0
                        for batch in pf.iter_batches(
                            batch_size=batch_size, row_groups=[group]
                        ):
                            count = batch.num_rows
                            if offset + count <= skip:
                                offset += count
                                continue
                            if skip > offset:
                                batch = batch.slice(skip - offset)
                                offset = skip
                            records = batch.to_pylist()
                            docs = []
                            terms = []
                            for rec in records:
                                text = rec.get("text")
                                if (
                                    not rec.get("id")
                                    or not isinstance(text, str)
                                    or not text.strip()
                                ):
                                    raise ValueError(
                                        f"Boş kimlik/metin: {rel}, grup {group}, sıra {offset}. Kaynak değiştirilmedi."
                                    )
                                rowid += 1
                                court = rec.get("court") or (
                                    "Anayasa Mahkemesi"
                                    if rec["source"] == "aym_norm"
                                    else ""
                                )
                                notes = []
                                kd = rec.get("karar_tarihi") or ""
                                try:
                                    date.fromisoformat(kd)
                                except ValueError:
                                    notes.append("karar_tarihi_dogrulanmali")
                                kn = rec.get("karar_no") or ""
                                if (
                                    len(kn) >= 4
                                    and kn[:4].isdigit()
                                    and kd[:4].isdigit()
                                    and abs(int(kn[:4]) - int(kd[:4])) >= 2
                                ):
                                    notes.append("karar_yili_uyusmazligi")
                                docs.append(
                                    (
                                        rowid,
                                        rec["id"],
                                        rec["source"],
                                        rec["document_id"],
                                        court,
                                        tr_lower(court),
                                        rec.get("esas_no"),
                                        rec.get("karar_no"),
                                        kd,
                                        text,
                                        len(text),
                                        json.dumps(
                                            rec.get("mevzuat_atif") or [],
                                            ensure_ascii=False,
                                        ),
                                        ",".join(notes),
                                    )
                                )
                                terms.append((rowid, tr_lower(text)))
                            with con:
                                con.executemany(
                                    "INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    docs,
                                )
                                con.executemany(
                                    "INSERT INTO body_fts(rowid,text) VALUES(?,?)",
                                    terms,
                                )
                                offset += len(records)
                                con.execute(
                                    "UPDATE imports SET next_group=?,next_offset=?,imported=imported+?,updated_at=? WHERE file=?",
                                    (group, offset, len(records), now(), rel),
                                )
                            batches += 1
                            total = con.execute(
                                "SELECT sum(imported) FROM imports"
                            ).fetchone()[0]
                            progress(
                                f"{rel} | {total:,} kayıt | {time.monotonic() - started:.0f} sn"
                            )
                            if max_batches is not None and batches >= max_batches:
                                return self.status()
                        with con:
                            con.execute(
                                "UPDATE imports SET next_group=?,next_offset=0 WHERE file=?",
                                (group + 1, rel),
                            )
                    with con:
                        n = con.execute(
                            "SELECT imported,expected FROM imports WHERE file=?", (rel,)
                        ).fetchone()
                        if n[0] != n[1]:
                            raise RuntimeError(f"Satır sayısı uzlaşmadı: {rel}")
                        con.execute(
                            "UPDATE imports SET complete=1,updated_at=? WHERE file=?",
                            (now(), rel),
                        )
                    con.execute("PRAGMA wal_checkpoint(PASSIVE)")
                progress("TAMAMLANDI: bütün kaynak dosyaları indekslendi.")
                return self.status()
        finally:
            lock.release()

    @staticmethod
    def _search_sql(fts, sources, court, esas_no, karar_no, start, end, order, page, limit, rare=False, narrow=False):
        """SELECT ... ve parametreleri. Sonuç kümesi/sırası her stratejide aynıdır; fark yalnız
        SQLite'ın hangi tabloyu sürücü seçtiği (54 GB arşivde yanlış seçim 20-40 sn sürüyordu):
        tarih sırası -> tarih indeksi önde, FTS yalnız üyelik testi; alaka sırası + tarih aralığı ->
        FTS önde (rank sırası), tarih yalnız üyelik testi (`+` ön eki rowid'i sürücü yapmasın)."""
        offset = (page - 1) * limit

        def doc_filters(src_list, with_court, with_dates):
            where, args = [], []
            if src_list:
                where.append("d.source IN (" + ",".join("?" for _ in src_list) + ")")
                args.extend(src_list)
            if with_court and court:
                # instr() on a letter word is a cheap pre-check; court_match enforces
                # word boundaries so "1. Hukuk" does not also return 11./21. Daire.
                hint = court_prefilter(court)
                if hint:
                    where.append("instr(d.court_fold,?)>0")
                    args.append(hint)
                where.append("court_match(d.court,?)")
                args.append(court)
            for column, value in [("esas_no", esas_no), ("karar_no", karar_no)]:
                if value:
                    where.append("d." + column + "=?")
                    args.append(value)
            if with_dates and start:
                where.append("d.karar_tarihi>=?")
                args.append(start)
            if with_dates and end:
                where.append("d.karar_tarihi<=?")
                args.append(end)
            return where, args

        if fts and (esas_no or karar_no):
            # Künye çok seçicidir: künye indeksi önde, FTS yalnız o birkaç satıra uygulanır.
            where, args = doc_filters(sources, True, True)
            where.append("body_fts MATCH ?")
            args.append(fts)
            index = "docs_docket" if esas_no else "docs_karar"
            sort = "d.karar_tarihi DESC,d.id" if order == "tarih" else "body_fts.rank"
            # Tarih sırasında rank hesaplanmaz (yaygın terimde FTS5 puanı çok pahalı; skor zaten istemciye gitmez).
            score = "0" if order == "tarih" else "body_fts.rank"
            return (
                f"SELECT d.*, {score} AS score FROM docs d INDEXED BY {index} CROSS JOIN body_fts "
                "ON body_fts.rowid=d.rowid WHERE " + " AND ".join(where)
                + f" ORDER BY {sort} LIMIT ? OFFSET ?",
                [*args, limit + 1, offset],
            )
        if fts and order == "tarih" and not rare:
            # Kaynak başına en yeni (offset+limit+1) kayıt, sonra birleşik sıralama.
            parts, params = [], []
            for src in dict.fromkeys(sources or SOURCES):
                where, args = doc_filters([src], True, True)
                parts.append(
                    "SELECT * FROM (SELECT d.rowid AS rid, d.karar_tarihi AS kt, d.id AS did "
                    "FROM docs d INDEXED BY docs_date WHERE "
                    + " AND ".join(where)
                    + " AND d.rowid IN (SELECT rowid FROM body_fts WHERE body_fts MATCH ?)"
                    " ORDER BY d.karar_tarihi DESC,d.id LIMIT ?)"
                )
                params += [*args, fts, offset + limit + 1]
            sql = (
                "SELECT d.*, 0 AS score FROM (SELECT rid, kt, did FROM ("
                + " UNION ALL ".join(parts)
                + ") ORDER BY kt DESC,did LIMIT ? OFFSET ?) s JOIN docs d ON d.rowid=s.rid "
                "ORDER BY s.kt DESC,s.did"
            )
            return sql, [*params, limit + 1, offset]
        if fts and (start or end) and order != "tarih" and not rare and (narrow or court):
            where, args = ["body_fts MATCH ?"], [fts]
            member, margs = [], []
            member.append("x.source IN (" + ",".join("?" for _ in (sources or SOURCES)) + ")")
            margs.extend(sources or SOURCES)
            if start:
                member.append("x.karar_tarihi>=?")
                margs.append(start)
            if end:
                member.append("x.karar_tarihi<=?")
                margs.append(end)
            where.append(
                "+body_fts.rowid IN (SELECT x.rowid FROM docs x INDEXED BY docs_date WHERE "
                + " AND ".join(member)
                + ")"
            )
            args.extend(margs)
            dwhere, dargs = doc_filters(None, True, False)
            where += dwhere
            args += dargs
            return (
                "SELECT d.*, body_fts.rank AS score FROM body_fts CROSS JOIN docs d "
                "ON d.rowid=body_fts.rowid WHERE " + " AND ".join(where)
                + " ORDER BY body_fts.rank LIMIT ? OFFSET ?",
                [*args, limit + 1, offset],
            )
        # Değişmeyen yollar: yalnız FTS/kaynak/daire (rank sırası hızlı), FTS'siz tarih/künye yürüyüşü.
        if not fts and not sources and (start or end):
            # Naming every source lets SQLite walk docs_date(source, karar_tarihi)
            # instead of scanning all 11M rows (measured: >60 s down to ~20 s).
            sources = list(SOURCES)
        where, args = [], []
        if fts:
            where.append("body_fts MATCH ?")
            args.append(fts)
        dwhere, dargs = doc_filters(sources, True, True)
        where += dwhere
        args += dargs
        # CROSS JOIN: FTS önde kalsın (aksi hâlde SQLite tarih indeksini sürücü seçip milyonlarca satır gezebilir).
        join = "body_fts CROSS JOIN docs d ON d.rowid=body_fts.rowid" if fts else "docs d"
        # Without statistics, SQLite can prefer the date index just to satisfy
        # ORDER BY, scanning millions of rows for an exact docket number.
        if not fts and esas_no:
            join = "docs d INDEXED BY docs_docket"
        elif not fts and karar_no:
            join = "docs d INDEXED BY docs_karar"
        score = "body_fts.rank" if fts else "0"
        sort = "body_fts.rank" if fts and order != "tarih" else "d.karar_tarihi DESC,d.id"
        return (
            f"SELECT d.*, {score} AS score FROM {join} WHERE "
            + " AND ".join(where)
            + f" ORDER BY {sort} LIMIT ? OFFSET ?",
            [*args, limit + 1, offset],
        )

    def search(
        self,
        query="",
        *,
        sources=None,
        court="",
        esas_no="",
        karar_no="",
        start="",
        end="",
        order="alaka",
        page=1,
        limit=10,
        deadline=None,
        fts_override=None,
    ):
        """`fts_override`: yalnız iç kod (query.tolerant_fts) — kullanıcı sorgusu değil, hazır FTS5 ifadesi (önek `*` içerebilir);
        `query` bu durumda yalnız özet pasajı için kullanılır."""
        if (
            order not in ("alaka", "tarih")
            or not 1 <= limit <= 50
            or not 1 <= page <= 100
        ):
            raise ValueError(
                "Sıralama alaka/tarih; sayfa 1–100; sonuç sınırı 1–50 olmalı."
            )
        for value in (start, end):
            if value and date.fromisoformat(value).isoformat() != value:
                raise ValueError("Tarih YYYY-MM-DD biçiminde olmalı.")
        if start and end and start > end:
            raise ValueError("Başlangıç tarihi bitişten sonra olamaz.")
        if sources and not set(sources) <= set(SOURCES):
            raise ValueError("Bilinmeyen arşiv kaynağı.")
        fts = fts_override or compile_query(query)
        if not any((fts, court, esas_no, karar_no, start, end)):
            raise ValueError("En az bir arama ölçütü gerekli.")
        status = self.status()
        if not status["ready"]:
            return {
                "results": [],
                "error": "index_not_ready",
                "coverage": status,
                "searched": False,
            }
        with self.connect() as con:
            con.create_function(
                "court_match", 2, lambda c, w: court_matches(c, w), deterministic=True
            )
            # Sorgu başına 25 sn; çağıran daha erken bir sınır verdiyse (kelime gevşetme bütçesi) o geçerli.
            deadline = min(time.monotonic() + 25, deadline or float("inf"))
            con.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            try:
                rare = narrow = False
                if fts and not (esas_no or karar_no) and (order == "tarih" or start or end):
                    # Sınırlı sayım ucuzdur (200 bin eşleşmede ~0,01 sn); yalnız strateji seçer.
                    rare = (
                        con.execute(
                            "SELECT count(*) FROM (SELECT 1 FROM body_fts WHERE body_fts MATCH ? LIMIT ?)",
                            [fts, RARE_FTS_MATCHES],
                        ).fetchone()[0]
                        < RARE_FTS_MATCHES
                    )
                    if not rare and order != "tarih" and (start or end) and not court:
                        src = list(dict.fromkeys(sources or SOURCES))
                        narrow = (
                            con.execute(
                                "SELECT count(*) FROM (SELECT 1 FROM docs INDEXED BY docs_date WHERE source IN ("
                                + ",".join("?" for _ in src)
                                + ") AND karar_tarihi>=? AND karar_tarihi<=? LIMIT ?)",
                                [*src, start or "0000", end or "9999", NARROW_DATE_DOCS],
                            ).fetchone()[0]
                            < NARROW_DATE_DOCS
                        )
                sql, params = self._search_sql(
                    fts, sources, court, esas_no, karar_no, start, end, order, page, limit, rare, narrow
                )
                rows = con.execute(sql, params).fetchall()
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc):
                    return {
                        "results": [],
                        "error": "query_timeout",
                        "message": "Aramayı tarih, daire veya ek terimle daraltın.",
                        "searched": True,
                    }
                raise
        hits = [self._format_hit(row, query) for row in rows[:limit]]
        return {
            "results": hits,
            "has_more": len(rows) > limit,
            "page": page,
            "searched": True,
            "coverage": {
                "indexed": status["indexed"],
                "expected": status["expected"],
                "complete": status["complete"],
            },
            "query_used": fts,
            "sort": order,
        }

    def term_counts(self, words, cap=RARE_FTS_MATCHES, deadline=None) -> dict[str, int] | None:
        """Her kelimenin FTS eşleşme sayısı, `cap`'te kesilir (yalnız sıralama için). `deadline` (monotonic) aşılırsa None."""
        counts = {}
        with self.connect() as con:
            if deadline is not None:
                con.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            try:
                for word in words:
                    fts = compile_query('"' + word + '"')
                    counts[word] = con.execute(
                        "SELECT count(*) FROM (SELECT 1 FROM body_fts WHERE body_fts MATCH ? LIMIT ?)", [fts, cap]
                    ).fetchone()[0] if fts else 0
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc):
                    return None
                raise
        return counts

    @staticmethod
    def _format_hit(row, query: str) -> dict:
        r = dict(row)
        body = r.pop("text")
        r.pop("court_fold")
        r.pop("rowid")
        # İç senkron kimliği (bedesten_sync:<run>) listede gereksiz; veri-kalitesi uyarıları
        # (karar_tarihi_dogrulanmali, karar_yili_uyusmazligi) korunur. Boşsa alan gönderilmez.
        kept = [x for x in (r.get("quality_note") or "").split(",") if x and not x.startswith("bedesten_sync:")]
        if kept:
            r["quality_note"] = ",".join(kept)
        else:
            r.pop("quality_note", None)
        r["snippet"] = excerpt(body, query)
        r["origin"] = "yerel"
        r["source_url"] = None
        r["basvuru_no"] = r["esas_no"] if r["source"] == "aym_bb" else None
        r["mevzuat_atif"] = json.loads(r["mevzuat_atif"])
        return r

    def get_many(self, ids, query: str = "", terms=()) -> dict[str, dict]:
        """docs.id → `search` ile aynı biçimli sonuç satırı (anlamsal arama sonuçlarını satıra bağlar); bulunmayan id atlanır.
        `terms` verilirse her satıra metinde geçen terim sayısı `kelime_destegi` olarak eklenir (metin zaten okunmuş)."""
        found: dict[str, dict] = {}
        ids = list(dict.fromkeys(ids))
        if not ids or not self.path.exists():
            return found
        with self.connect() as con:
            for start in range(0, len(ids), 500):
                part = ids[start:start + 500]
                marks = ",".join("?" for _ in part)
                for row in con.execute(f"SELECT * FROM docs WHERE id IN ({marks})", part):
                    hit = self._format_hit(row, query)
                    if terms:
                        hit["kelime_destegi"] = term_support(row["text"], terms)
                    found[row["id"]] = hit
        return found

    def get(self, identity):
        if not self.path.exists():
            return None
        with self.connect() as con:
            rows = con.execute(
                "SELECT * FROM docs WHERE id=?"
                if ":" in identity
                else "SELECT * FROM docs WHERE document_id=? LIMIT 2",
                (identity,),
            ).fetchall()
        if len(rows) > 1:
            raise ValueError(
                "Belge kimliği birden çok kaynağa ait; kaynak:kimlik biçimini kullanın."
            )
        if not rows:
            return None
        r = dict(rows[0])
        r.pop("court_fold")
        r.pop("rowid")
        r["mevzuat_atif"] = json.loads(r["mevzuat_atif"])
        r["origin"] = "yerel"
        r["source_url"] = None
        return r
