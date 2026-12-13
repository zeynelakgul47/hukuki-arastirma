"""Örneklem karşılaştırma: arşivden seçilen kararların künye+tam metin parmak izi.

  python orneklem.py sec  <arsiv> <n> <cikti.json>   # rastgele rowid'lerden kimlik seç + parmak izi
  python orneklem.py izle <arsiv> <girdi.json> <cikti.json>  # aynı kimliklerin parmak izi (diğer taraf)
Salt okunur (mode=ro); FTS denetimi: her kararın metninden nadir bir sözcük FTS'de o kararı buluyor mu.
"""
import hashlib, json, random, re, sqlite3, sys

COLS = "id,source,document_id,COALESCE(court,''),COALESCE(esas_no,''),COALESCE(karar_no,''),COALESCE(karar_tarihi,''),text"


def connect(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
    con.execute("PRAGMA query_only=ON")
    return con


def fp(row):
    return hashlib.sha256("\x1f".join(str(x) for x in row).encode("utf-8")).hexdigest()


def fts_ok(con, rowid, text):
    words = [w for w in re.findall(r"[a-zçğıöşü]{7,}", text.replace("I", "ı").replace("İ", "i").lower()) if w.isalpha()]
    if not words:
        return None
    word = sorted(set(words), key=lambda w: (-len(w), w))[0]
    try:
        hit = con.execute("SELECT 1 FROM body_fts WHERE body_fts MATCH ? AND rowid=?",
                          ('"' + word + '"', rowid)).fetchone()
    except sqlite3.OperationalError as exc:
        return "hata:" + str(exc)[:60]
    return bool(hit)


def main():
    cmd, path = sys.argv[1], sys.argv[2]
    con = connect(path)
    out = {}
    if cmd == "sec":
        n, dest = int(sys.argv[3]), sys.argv[4]
        top = con.execute("SELECT max(rowid) FROM docs").fetchone()[0]
        rng = random.Random(20261029)
        # yarısı tüm arşivden, yarısı senkronla eklenenlerden (son satırlar)
        synced = [r[0] for r in con.execute("SELECT rowid FROM sync_documents")]
        picks = set(rng.sample(range(1, top + 1), n // 2)) | set(rng.sample(synced, min(n // 2, len(synced))))
        ids = []
        for rid in sorted(picks):
            row = con.execute(f"SELECT rowid,{COLS} FROM docs WHERE rowid=?", (rid,)).fetchone()
            if row:
                ids.append(row[1])
                out[row[1]] = {"fp": fp(row[1:]), "fts": fts_ok(con, row[0], row[-1])}
        json.dump(out, open(dest, "w", encoding="utf-8"))
    else:
        src, dest = sys.argv[3], sys.argv[4]
        for did in json.load(open(src, encoding="utf-8")):
            row = con.execute(f"SELECT rowid,{COLS} FROM docs WHERE id=?", (did,)).fetchone()
            out[did] = {"fp": fp(row[1:]), "fts": fts_ok(con, row[0], row[-1])} if row else None
        json.dump(out, open(dest, "w", encoding="utf-8"))
    print(len(out), "karar")


if __name__ == "__main__":
    main()
