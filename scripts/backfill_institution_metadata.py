r"""Kurum belgesi yerel kayıtlarına eksik künye/uyarı alanlarını geriye dönük yazar (0.4.14).

0.4.13 ve öncesinde ``*:cache:*`` kayıtları (canli-ek-index.sqlite) yalnız source/get_parameters/fetched_at/
source_url/partial_document taşıyordu; OCR uyarısı, "özettir, kararın tamamı değildir" notu ve künye yerel yoldan
(ictihat_getir kimliğiyle, ictihat_icinde_ara, kurum_karari_ara kaynak=yerel) dönen belgede yoktu. Bu betik
``ictihat.sqlite`` içindeki ``source_documents`` önbelleğinden (anahtar "get_arac:params-json") aynı alanları
üretip mevcut kayıtlara ekler.

Ağ kullanmaz, belge METNİNİ değiştirmez, arşive (arsiv-index.sqlite) dokunmaz, idempotenttir (ikinci koşuda 0 güncelleme).
--data-dir ZORUNLUDUR (gerçek data/ klasörü varsayılan değildir). root olarak çalıştırmayın (root'a ait -wal/-shm
dosyaları oluşur): VPS'te
    sudo -u mve /opt/mve/current/.venv/bin/python /opt/mve/current/scripts/backfill_institution_metadata.py --data-dir /var/lib/mve
Önce --dry-run ile ne yapılacağını görebilirsiniz.
"""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# kurum_karari_getir'in kullandığı getirme araçları (tools_v2.INSTITUTIONS ile aynı)
GET_TOOLS = {
    "get_gib_ozelge_document_markdown": "gib",
    "get_rekabet_kurumu_document": "rekabet",
    "get_kvkk_kurul_document_markdown": "kvkk",
    "get_bddk_kurul_document_markdown": "bddk",
    "get_btk_document_markdown": "btk",
    "get_sayistay_document_unified": "sayistay",
    "get_uyusmazlik_document_markdown_from_url": "uyusmazlik",
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", required=True, help="veri klasörü (ictihat.sqlite ve canli-ek-index.sqlite burada)")
    parser.add_argument("--dry-run", action="store_true", help="yazmadan yalnız sayıları göster")
    args = parser.parse_args()
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print("HATA: root olarak çalıştırmayın; mve kullanıcısıyla çalıştırın (sudo -u mve ...).", file=sys.stderr)
        return 2
    data = Path(args.data_dir).resolve()
    cache_db, supplement_db = data / "ictihat.sqlite", data / "canli-ek-index.sqlite"
    for path in (cache_db, supplement_db):
        if not path.is_file():
            print(f"HATA: {path} yok; --data-dir doğru mu?", file=sys.stderr)
            return 2
    os.environ["HUKUKI_DATA_DIR"] = str(data)  # hukuki_mcp.config başka yere yönelmesin
    sys.path.insert(0, str(ROOT))
    from hukuki_mcp.institution_meta import INSTITUTION_NOTES, institution_metadata, is_partial
    from hukuki_mcp.supplement import Supplement

    supplement = Supplement(supplement_db)
    updated = unchanged = missing = skipped = 0

    def iter_rows():
        # Satır satır: tüm source_documents belleğe alınmaz (büyük önbellekte bellek şişmesin).
        with closing(sqlite3.connect(cache_db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            yield from con.execute("SELECT key, payload FROM source_documents")

    for key, payload in iter_rows():
        tool, _, raw = key.partition(":")
        kurum = GET_TOOLS.get(tool)
        if not kurum:
            skipped += 1  # mevzuat PDF metin önbelleği vb.
            continue
        try:
            parameters, value = json.loads(raw), json.loads(payload)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(parameters, dict) or not isinstance(value, dict):
            skipped += 1
            continue
        identity = kurum + ":cache:" + hashlib.sha256(json.dumps(parameters, sort_keys=True).encode()).hexdigest()[:24]
        current = supplement.get(identity, include_empty=True)
        if current is None:
            missing += 1  # yerel kayıt hiç oluşmamış; betik yeni belge yaratmaz
            continue
        wanted = institution_metadata(value)
        if kurum in INSTITUTION_NOTES:
            wanted.setdefault("source_note", INSTITUTION_NOTES[kurum])
        if is_partial(value, parameters) and not current.get("partial_document"):
            wanted["partial_document"] = True  # yalnız yükseltilir; tam sanılan yarım kayıt düzelir
        # Mevcut künye değerleri korunur; yalnız eksik/farklı olanlar yazılır (kimlik/origin/metin dokunulmaz).
        changes = {k: v for k, v in wanted.items() if current.get(k) != v}
        if not changes:
            unchanged += 1
            continue
        if not args.dry_run:
            supplement.put(identity, changes)  # metin=None: metin ve fetched_at değişmez
        updated += 1
    print(
        f"{'(kuru çalışma) ' if args.dry_run else ''}güncellenen={updated} değişmeyen={unchanged} "
        f"yerel kaydı olmayan={missing} atlanan={skipped}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
