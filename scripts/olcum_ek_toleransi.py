"""Adım 0 (0.4.32 planı): FTS5 önek sorgularının (`"kök"*`) gerçek arşivde maliyetini ölç.

Salt-okunur (mode=ro). Ölçüm setindeki istemci kelimeleri için birebir ve kök-önek (4/5/6 harf) sorgularının
süresini ve (20 bin ile sınırlı) eşleşme sayısını yazar. Çalıştırma:
    .\\.venv\\Scripts\\python.exe -I scripts\\olcum_ek_toleransi.py [--tekrar]
"""

import json
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from hukuki_mcp.query import tr_lower  # noqa: E402

DB = ROOT / "data" / "arsiv-index.sqlite"
KELIMELER = ROOT / "data" / "olcum-ictihat" / "istemci-kelimeler.json"
CAP = 20000
TIMEOUT_S = 25.0
EK_ORNEKLER = ["icra mahkemesi", "yıkım", "yıkılması", "tahliye", "kira"]  # plandaki örnekler + referans


def connect():
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA query_only=ON")
    return con


def run(con, match: str):
    deadline = time.monotonic() + TIMEOUT_S
    con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 100000)
    started = time.monotonic()
    try:
        (count,) = con.execute(
            "SELECT count(*) FROM (SELECT rowid FROM body_fts WHERE body_fts MATCH ? LIMIT ?)",
            (match, CAP + 1),
        ).fetchone()
        error = None
    except sqlite3.OperationalError as exc:
        count, error = None, str(exc)
    finally:
        con.set_progress_handler(None, 0)
    return count, round(time.monotonic() - started, 2), error


def stem(word: str, length: int) -> str:
    return tr_lower(word)[:length]


def variants(phrase: str):
    words = tr_lower(phrase).split()
    yield "birebir", '"' + " ".join(words) + '"'
    for n in (4, 5, 6):
        if len(words[-1]) <= n:
            continue
        last = words[-1][:n]
        yield f"son-kök{n}", '"' + " ".join(words[:-1] + [last]) + '"*'
    if len(words) > 1:  # her sözcük kök + yakınlık
        parts = " ".join('"' + w[:5] + '"*' if len(w) > 5 else '"' + w + '"' for w in words)
        yield "NEAR-kök5", f"NEAR({parts}, 1)"


def main():
    phrases = list(EK_ORNEKLER)
    if KELIMELER.exists():
        data = json.loads(KELIMELER.read_text(encoding="utf-8"))
        for words in data.values():
            for w in words:
                if w not in phrases:
                    phrases.append(w)
    phrases = phrases[: int(sys.argv[1])] if len(sys.argv) > 1 and sys.argv[1].isdigit() else phrases
    con = connect()
    rows = []
    for phrase in phrases:
        for label, match in variants(phrase):
            count, secs, error = run(con, match)
            rows.append({"ifade": phrase, "tur": label, "sorgu": match, "sayi": count, "sn": secs, "hata": error})
            shown = f">{CAP}" if count and count > CAP else count
            print(f"{phrase!r:40} {label:10} sayi={shown!s:>7} {secs:6.2f} sn {error or ''}", flush=True)
    out = ROOT / "data" / "olcum-ictihat" / "ek-toleransi-olcum.json"
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    slow = [r for r in rows if (r["sn"] or 0) > 10 or r["hata"]]
    print(f"\n{len(rows)} sorgu; >10 sn veya hatalı: {len(slow)} -> {out}")


if __name__ == "__main__":
    main()
