r"""Canlıdan getirilmiş Yargıtay/Danıştay/Emsal kararlarının önbellek kayıtlarına eksik künyeyi yazar (0.4.25.3).

0.4.25.2'ye kadar ``ictihat_getir kaynak=canli`` kararı canli-ek-index.sqlite'a daire/esas/karar/tarih OLMADAN yazıyordu;
böyle bir kayıt arşivde yoksa daire/esas/tarih filtreli yerel aramada görünmez. Bu betik künyeyi arşivdeki aynı
karardan (arsiv-index.sqlite, salt okunur), arşivde yoksa metnin başlığından (esas/karar no; daire yalnız Yargıtay)
tamamlar — ``supplement.fill_docket`` ile aynı kural, tarih tahmin edilmez.

Ağ kullanmaz, belge METNİNİ değiştirmez, arşive yazmaz, idempotenttir (ikinci koşuda 0 güncelleme).
--data-dir ZORUNLUDUR. root olarak çalıştırmayın: VPS'te
    sudo -u mve /opt/mve/current/.venv/bin/python /opt/mve/current/scripts/backfill_supplement_dockets.py --data-dir /var/lib/mve
Önce --dry-run ile ne yapılacağını görebilirsiniz.
"""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("yargitay", "danistay", "emsal")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", required=True, help="veri klasörü (canli-ek-index.sqlite ve arsiv-index.sqlite burada)")
    parser.add_argument("--dry-run", action="store_true", help="yazmadan yalnız sayıları göster")
    args = parser.parse_args()
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print("HATA: root olarak çalıştırmayın; mve kullanıcısıyla çalıştırın (sudo -u mve ...).", file=sys.stderr)
        return 2
    data = Path(args.data_dir).resolve()
    supplement_db, archive_db = data / "canli-ek-index.sqlite", data / "arsiv-index.sqlite"
    for path in (supplement_db, archive_db):
        if not path.is_file():
            print(f"HATA: {path} yok; --data-dir doğru mu?", file=sys.stderr)
            return 2
    os.environ["HUKUKI_DATA_DIR"] = str(data)
    sys.path.insert(0, str(ROOT))
    from hukuki_mcp.index import ArchiveIndex
    from hukuki_mcp.supplement import Supplement, fill_docket, missing_docket

    archive, supplement = ArchiveIndex(archive_db), Supplement(supplement_db)
    with closing(sqlite3.connect(supplement_db.as_uri() + "?mode=ro", uri=True)) as con:
        rows = con.execute(
            "SELECT id,payload,text FROM documents WHERE text<>'' AND ("
            + " OR ".join("id LIKE ?" for _ in SOURCES) + ")",
            [f"{s}:%" for s in SOURCES],
        ).fetchall()
    updated, still_missing, complete = [], [], 0
    for identity, raw, text in rows:
        payload = json.loads(raw)
        if not missing_docket(payload):
            complete += 1
            continue
        source = identity.split(":", 1)[0]
        filled = fill_docket(payload, archive.get(identity), text, source)
        changes = {k: v for k, v in filled.items() if v and payload.get(k) != v}
        if changes:
            updated.append((identity, changes))
            if not args.dry_run:
                supplement.put(identity, changes)  # text=None: metin ve fetched_at değişmez
        if missing_docket(filled):
            still_missing.append(identity)
    for identity, changes in updated:
        print("güncellendi" if not args.dry_run else "güncellenecek", identity, json.dumps(changes, ensure_ascii=False))
    print(json.dumps({"incelenen": len(rows), "zaten_tam": complete, "guncellenen": len(updated),
                      "hala_eksik_alanli": still_missing, "dry_run": args.dry_run}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
