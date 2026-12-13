"""17578 (HGK 2023/5-648 E., 2025/512 K.) arşivde başka yazımla var mı? Salt okunur."""

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
con = sqlite3.connect(f"file:{(ROOT / 'data' / 'arsiv-index.sqlite').as_posix()}?mode=ro", uri=True, timeout=30)
print("karar_no 2025/512:")
for r in con.execute(
        "SELECT id,court,esas_no,karar_no,karar_tarihi,text_len FROM docs INDEXED BY docs_karar "
        "WHERE karar_no IN ('2025/512','2025/512 K.') AND source='yargitay'"):
    print("  ", r)
print("esas_no 2023/5-648*:")
for r in con.execute(
        "SELECT id,court,esas_no,karar_no,karar_tarihi FROM docs INDEXED BY docs_docket "
        "WHERE esas_no >= '2023/5-648' AND esas_no < '2023/5-649' AND source='yargitay'"):
    print("  ", r)
print("HGK 2025-09-10 (docs_date):")
for r in con.execute(
        "SELECT id,court,esas_no,karar_no,karar_tarihi FROM docs INDEXED BY docs_date "
        "WHERE source='yargitay' AND karar_tarihi='2025-09-10' AND court LIKE '%Genel Kurul%'"):
    print("  ", r)
