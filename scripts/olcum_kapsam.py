"""Ölçüm seti kapsam kontrolü: kararlar.json'daki künyeler yerel arşivde var mı? (salt okunur, mode=ro)

  python -I scripts/olcum_kapsam.py
"""

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
DB = ROOT / "data" / "arsiv-index.sqlite"
KARARLAR = ROOT / "data" / "olcum-ictihat" / "kararlar.json"


def main() -> None:
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    for k in json.loads(KARARLAR.read_text(encoding="utf-8")):
        esas, karar = k["esas"], k["karar"]
        rows = con.execute(
            "SELECT id, source, court, esas_no, karar_no, karar_tarihi, text_len FROM docs "
            "WHERE esas_no IN (?,?,?) AND karar_no IN (?,?,?)",
            (esas, esas + " E.", esas + " E", karar, karar + " K.", karar + " K")).fetchall()
        durum = "VAR" if rows else "YOK"
        print(f"{k['did']} {k['esas']} / {k['karar']} {k['tarih']}: {durum}")
        for r in rows:
            print("   ", dict(r))
    mx = con.execute("SELECT max(karar_tarihi) FROM docs WHERE source='yargitay'").fetchone()[0]
    print("arşivde en yeni Yargıtay karar tarihi:", mx)


if __name__ == "__main__":
    main()
