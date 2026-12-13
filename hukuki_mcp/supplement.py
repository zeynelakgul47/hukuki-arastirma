"""Small searchable live-document store, separate from the immutable large archive."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from .index import now
from .query import compile_query, court_matches, excerpt, tr_lower


# Kurum belge önbellekleri (kvkk:cache:… vb.) da dahil: "yalnız yerel arşiv" aramasına (arsiv_ara all) karışmaz.
# Kimlikle okuma (ictihat_getir/ictihat_icinde_ara) ve kurum_karari_ara(kaynak=yerel) kaynağı açıkça verdiği için etkilenmez.
ISOLATED_SOURCES = (
    "sigorta_tahkim", "sigorta_tahkim_issue",
    "gib", "kik", "rekabet", "kvkk", "bddk", "btk", "kdk", "sayistay", "uyusmazlik",
)


_DOCKET_FIELDS = ("court", "esas_no", "karar_no", "karar_tarihi")
# Bedesten başlığı: "3. Hukuk Dairesi  2023/715 E. , 2023/2249 K." / "Danıştay 6. Daire Başkanlığı  2024/3149 E. , ..."
# Yalnız metnin İLK dolu satırının tamamı bu biçimdeyse (metin içi alıntı künyeler eşleşmesin).
_HEADER_RE = re.compile(
    r"^(?P<court>[^\W\d][\w .]{0,60}?|\d{1,2}\. [\w .]{1,60}?)\s+(?P<esas>\d{4}/\d{1,7})\s*E\.\s*,\s*"
    r"(?P<karar>\d{4}/\d{1,7})\s*K\.$"
)
_YARGITAY_COURT_RE = re.compile(r"^(?:\d+\. (?:Hukuk|Ceza) Dairesi|Hukuk Genel Kurulu|Ceza Genel Kurulu)$")
_HEADER_SOURCES = ("yargitay", "danistay")  # emsal (BAM/yerel) metinlerinde bu başlık yok


def _first_line(body):
    for line in (body or "")[:400].splitlines():
        line = " ".join(line.replace(" ", " ").replace("*", " ").split())
        if line:
            return line
    return ""


def fill_docket(meta, archive_row, body, source):
    """Önbelleğe yazılacak künyenin boş alanlarını tamamlar (canlı belge yanıtı künye taşımaz).

    Arşivde aynı karar varsa YALNIZ onun künyesi kullanılır (başlıkla karıştırılmaz). Arşivde yoksa (Yargıtay/Danıştay)
    metnin ilk dolu satırı tam olarak "X. Hukuk Dairesi 2023/715 E., 2023/2249 K." biçimindeyse esas/karar no alınır;
    daire adı yalnız Yargıtay başlığında arşivle aynı biçimdedir. Tarih başlıktan tahmin edilmez. Dolu alanlara dokunulmaz."""
    out = dict(meta)
    if archive_row:
        for key in _DOCKET_FIELDS:
            if not out.get(key) and archive_row.get(key):
                out[key] = archive_row[key]
        return out
    if source not in _HEADER_SOURCES or (out.get("esas_no") and out.get("karar_no") and out.get("court")):
        return out
    match = _HEADER_RE.match(_first_line(body))
    if match:
        out["esas_no"] = out.get("esas_no") or match["esas"]
        out["karar_no"] = out.get("karar_no") or match["karar"]
        court = match["court"].strip()
        if not out.get("court") and source == "yargitay" and _YARGITAY_COURT_RE.match(court):
            out["court"] = court
    return out


def missing_docket(payload):
    return any(not payload.get(key) for key in _DOCKET_FIELDS)


class Supplement:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as con:
            con.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS documents(
                  id TEXT PRIMARY KEY, payload TEXT NOT NULL, text TEXT NOT NULL DEFAULT '');
                CREATE VIRTUAL TABLE IF NOT EXISTS live_fts USING fts5(
                  id UNINDEXED, text, tokenize='unicode61 remove_diacritics 0');
            """)

    def connect(self):
        # SQLite context managers commit but do not close; callers use closing below.
        from contextlib import contextmanager

        @contextmanager
        def connection():
            con = sqlite3.connect(self.path, timeout=15)
            con.row_factory = sqlite3.Row
            try:
                with con:
                    yield con
            finally:
                con.close()

        return connection()

    def put(self, identity, metadata=None, text=None, *, replace_warnings=False):
        """``replace_warnings=True`` ve yeni metin verilirse eski uyarı alanları (OCR/eksik/not) önce temizlenir:
        yenilenen belge artık OCR/eksiklik taşımıyorsa eski uyarılar kalmaz. Künye alanlarına dokunulmaz."""
        with self.connect() as con:
            old = con.execute(
                "SELECT payload,text FROM documents WHERE id=?", (identity,)
            ).fetchone()
            payload = json.loads(old[0]) if old else {}
            if replace_warnings and text is not None:
                from .institution_meta import WARNING_KEYS

                for key in WARNING_KEYS:
                    payload.pop(key, None)
            payload.update({k: v for k, v in (metadata or {}).items() if v is not None})
            payload.update(id=identity, origin="onbellek")
            body = text if text is not None else (old[1] if old else "")
            if text is not None:
                payload["fetched_at"] = (metadata or {}).get("fetched_at") or now()
            con.execute(
                "INSERT OR REPLACE INTO documents VALUES(?,?,?)",
                (identity, json.dumps(payload, ensure_ascii=False), body),
            )
            if text is not None:
                con.execute("DELETE FROM live_fts WHERE id=?", (identity,))
                if body:
                    con.execute(
                        "INSERT INTO live_fts VALUES(?,?)", (identity, tr_lower(body))
                    )

    def replace_group(self, prefix, rows):
        """Tek işlemde: kimliği ``prefix`` ile başlayan tüm belgeleri sil, ``rows`` = [(kimlik, künye, metin)] yaz.

        Dergi gibi bir kaynağın parçaları yarım kalmış bir yazımla görünmez; prefix dışındaki satırlar (örn. sayı
        kaydı) ``rows`` içinde verilirse yalnız değiştirilir.
        """
        with self.connect() as con:
            # Önek = id aralığı [önek, önek+1 karakter): birincil anahtar dizinini kullanır.
            args = (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1))
            con.execute(
                "DELETE FROM live_fts WHERE id IN (SELECT id FROM documents WHERE id>=? AND id<?)", args
            )
            con.execute("DELETE FROM documents WHERE id>=? AND id<?", args)
            for identity, metadata, text in rows:
                payload = {k: v for k, v in (metadata or {}).items() if v is not None}
                payload.update(id=identity, origin="onbellek")
                payload.setdefault("fetched_at", now())
                con.execute("DELETE FROM live_fts WHERE id=?", (identity,))
                con.execute(
                    "INSERT OR REPLACE INTO documents VALUES(?,?,?)",
                    (identity, json.dumps(payload, ensure_ascii=False), text),
                )
                if text:
                    con.execute("INSERT INTO live_fts VALUES(?,?)", (identity, tr_lower(text)))

    def get(self, identity, include_empty=False):
        with self.connect() as con:
            row = con.execute(
                "SELECT payload,text FROM documents WHERE id=?", (identity,)
            ).fetchone()
        return (
            {**json.loads(row[0]), "text": row[1]}
            if row and (row[1] or include_empty)
            else None
        )

    def status(self):
        """Summarize cached metadata/text without opening the database for writing."""
        if not self.path.is_file():
            return {"store_status": "missing", "sources": []}
        try:
            with closing(
                sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
            ) as con:
                con.execute("PRAGMA query_only=ON")
                row = con.execute(
                    """SELECT count(*) AS total,
                       sum(CASE WHEN text<>'' THEN 1 ELSE 0 END) AS with_text,
                       sum(CASE WHEN text='' THEN 1 ELSE 0 END) AS metadata_only,
                       sum(CASE WHEN text<>'' AND COALESCE(json_extract(payload,'$.partial_document'),0)=0 THEN 1 ELSE 0 END) AS full_text,
                       sum(CASE WHEN text<>'' AND COALESCE(json_extract(payload,'$.partial_document'),0)<>0 THEN 1 ELSE 0 END) AS partial_text
                       FROM documents"""
                ).fetchone()
                sources = con.execute(
                    """SELECT COALESCE(json_extract(payload,'$.source'),'unknown') AS source,
                       count(*) AS total,
                       sum(CASE WHEN text<>'' THEN 1 ELSE 0 END) AS with_text,
                       sum(CASE WHEN text<>'' AND COALESCE(json_extract(payload,'$.partial_document'),0)=0 THEN 1 ELSE 0 END) AS full_text,
                       sum(CASE WHEN text<>'' AND COALESCE(json_extract(payload,'$.partial_document'),0)<>0 THEN 1 ELSE 0 END) AS partial_text
                       FROM documents GROUP BY source ORDER BY source"""
                ).fetchall()
        except (OSError, sqlite3.Error):
            return {"store_status": "unavailable", "sources": []}
        return {
            "store_status": "available",
            "documents": {key: int(row[index] or 0) for index, key in enumerate(("total", "with_text", "metadata_only", "full_text", "partial_text"))},
            "sources": [
                {
                    "source": item[0],
                    "total": int(item[1] or 0),
                    "with_text": int(item[2] or 0),
                    "full_text": int(item[3] or 0),
                    "partial_text": int(item[4] or 0),
                }
                for item in sources
            ],
            "note": "Yalnız daha önce alınmış künye/metinlerdir; canlı kaynağın tam kapsamı değildir.",
        }

    @staticmethod
    def _filters(fts, sources, court, esas_no, karar_no, start, end):
        """search() ile classify() aynı WHERE koşulunu kullanır."""
        where, params = ["d.text<>''"], []
        if fts:
            where.append("live_fts MATCH ?")
            params.append(fts)
        if sources:
            where.append(
                "json_extract(d.payload,'$.source') IN ("
                + ",".join("?" for _ in sources)
                + ")"
            )
            params.extend(sources)
        else:
            # Kendi aracıyla aranan büyük derlemler (Sigorta Tahkim dergisi) kaynak belirtilmeden yapılan genel
            # aramalara (arsiv_ara "all") karışmaz; yalnız kaynağı açıkça verilince aranır.
            where.append(
                "COALESCE(json_extract(d.payload,'$.source'),'') NOT IN ("
                + ",".join("?" for _ in ISOLATED_SOURCES)
                + ")"
            )
            params.extend(ISOLATED_SOURCES)
        if court:
            where.append("court_match(json_extract(d.payload,'$.court'),?)")
            params.append(court)
        for key, value, op in [
            ("esas_no", esas_no, "="),
            ("karar_no", karar_no, "="),
            ("karar_tarihi", start, ">="),
            ("karar_tarihi", end, "<="),
        ]:
            if value:
                where.append(f"json_extract(d.payload,'$.{key}'){op}?")
                params.append(value)
        return where, params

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
        fts_override=None,
    ):
        fts = fts_override or compile_query(query)  # fts_override: yalnız iç kod (query.tolerant_fts)
        for day in (start, end):
            if day and date.fromisoformat(day).isoformat() != day:
                raise ValueError("Tarih YYYY-MM-DD olmalı.")
        if start and end and start > end:
            raise ValueError("Başlangıç tarihi bitişten sonra olamaz.")
        if (
            order not in ("alaka", "tarih")
            or not 1 <= page <= 100
            or not 1 <= limit <= 50
        ):
            raise ValueError("Geçersiz sayfa/sıralama/sınır.")
        if not any((fts, court, esas_no, karar_no, start, end)):
            raise ValueError("En az bir arama ölçütü gerekli.")
        where, params = self._filters(fts, sources, court, esas_no, karar_no, start, end)
        join = "live_fts JOIN documents d ON d.id=live_fts.id" if fts else "documents d"
        sort = (
            "json_extract(d.payload,'$.karar_tarihi') DESC,d.id"
            if order == "tarih" or not fts
            else "live_fts.rank"
        )
        with self.connect() as con:
            con.create_function("court_match", 2, court_matches, deterministic=True)
            rows = con.execute(
                f"SELECT d.* FROM {join} WHERE {' AND '.join(where)} ORDER BY {sort} LIMIT ? OFFSET ?",
                [*params, limit + 1, (page - 1) * limit],
            ).fetchall()
        hits = [
            {
                **json.loads(r["payload"]),
                "snippet": excerpt(r["text"], query),
            }
            for r in rows[:limit]
        ]
        return {
            "results": hits,
            "has_more": len(rows) > limit,
            "note": "Yalnız daha önce alınmış metinler/sayfalar; bütün canlı kaynak kapsamı değildir.",
        }

    def classify(self, ids, query="", *, sources=None, court="", esas_no="", karar_no="", start="", end="",
                 fts_override=None, **_):
        """Önbellekte metni olan kimlikler için {id: (kayıt, aramaya_uyuyor, metin_uyuyor)} (tek bağlantı, toplu sorgu).

        aramaya_uyuyor: kayıt search() koşullarının tamamını karşılıyor (önbellek tarafı onu bir sayfada gösterir).
        metin_uyuyor: güncel metin sorgunun kelime kısmını karşılıyor (boş sorguda True)."""
        ids = list(dict.fromkeys(ids))
        if not ids:
            return {}
        fts = fts_override or compile_query(query)
        marks = ",".join("?" for _ in ids)
        with self.connect() as con:
            con.create_function("court_match", 2, court_matches, deterministic=True)
            docs = {
                r["id"]: {**json.loads(r["payload"]), "text": r["text"]}
                for r in con.execute(f"SELECT id,payload,text FROM documents WHERE text<>'' AND id IN ({marks})", ids)
            }
            if not docs:
                return {}
            found = list(docs)
            marks = ",".join("?" for _ in found)
            text_ok = set(found) if not fts else {
                r[0] for r in con.execute(f"SELECT id FROM live_fts WHERE live_fts MATCH ? AND id IN ({marks})", [fts, *found])
            }
            where, params = self._filters(fts, sources, court, esas_no, karar_no, start, end)
            join = "live_fts JOIN documents d ON d.id=live_fts.id" if fts else "documents d"
            in_search = {
                r[0] for r in con.execute(
                    f"SELECT d.id FROM {join} WHERE {' AND '.join(where)} AND d.id IN ({marks})", [*params, *found]
                )
            }
        return {i: (doc, i in in_search, i in text_ok) for i, doc in docs.items()}


class LocalLibrary:
    def __init__(self, archive, supplement):
        self.archive, self.supplement = archive, supplement

    def status(self):
        return self.archive.status()

    def get(self, identity):
        return self.supplement.get(identity) or self.archive.get(identity)

    def search(self, query, **args):
        from .institution_meta import WARNING_KEYS
        from .research import merge

        deadline = args.pop("deadline", None)  # yalnız arşiv sorgusu için (önbellek küçük)
        base = self.archive.search(query, **args, **({"deadline": deadline} if deadline is not None else {}))
        extra = self.supplement.search(query, **args)
        # A fetched revision supplies both the snippet and the subsequent text.
        fresh_ids = {r["id"] for r in extra["results"]}
        cached = self.supplement.classify([r["id"] for r in base["results"] if r["id"] not in fresh_ids], query, **args)
        base_hits = []
        for r in base["results"]:
            if r["id"] in fresh_ids:
                continue
            if r["id"] in cached:
                fresh, in_search, text_ok = cached[r["id"]]
                # Önbellek araması bu kaydı (başka bir sayfada) zaten gösterir: arşiv satırı atılır, sayfalar arası çift olmaz.
                # Önbellek kaydında künye alanları eksik olabilir (canlı getirme yalnız metni yazar): o zaman önbellek
                # araması daire/esas/tarih filtresine uymaz. Arşiv künyesi filtreyi zaten sağladı; güncel metin sorguyu
                # hâlâ karşılıyorsa sonuç korunur (alıntı güncel metinden), karşılamıyorsa eski alıntı gösterilmez.
                if in_search or not text_ok:
                    continue
                r = {**r, "snippet": excerpt(fresh["text"], query), "snippet_origin": "onbellek",
                     **({"fetched_at": fresh["fetched_at"]} if fresh.get("fetched_at") else {}),
                     **{k: fresh[k] for k in WARNING_KEYS if fresh.get(k) and k not in r}}
            base_hits.append(r)
        return {
            **base,
            "results": merge(
                base_hits,
                extra["results"],
                args.get("order", "alaka"),
                second_origin="onbellek",
            ),
            "has_more": bool(base.get("has_more") or extra.get("has_more")),
            "supplement_matches": len(extra["results"]),
        }
