r"""Sigorta Tahkim Hakem Karar Dergisi yerel indeksini tamamlayana kadar doldurur (ön ısıtma).

Her tur en çok --budget saniye çalışır ve ilerlemeyi basar; indeks tamamlanınca durur. Kesilirse (Ctrl+C,
bağlantı kopması) tekrar çalıştırın: tamamlanmış sayılar atlanır, kaldığı yerden sürer. Siteye karşı nazik
davranır (tek istek, istekler arası >=1 sn, dürüst User-Agent) ve arşive yazmaz: yalnız
``canli-ek-index.sqlite`` (veri klasörü altında) güncellenir.

--data-dir ZORUNLUDUR: verilmezse betik hata verir ve hiçbir şey yazmaz (sessizce proje/data klasörüne yazmaz).
Yalnız bu betikte OCR sayfa sınırı 120'ye çıkarılır (taranmış 27. sayı 81 sayfadır); canlı servis yolu 50'de kalır.

Yerelde deneme (gerçek data/ klasörüne yazmadan, boş geçici klasörle):
    .\.venv\Scripts\python.exe scripts\warm_sigorta_tahkim.py --data-dir C:\gecici\mve-deneme

VPS'te (MUTLAKA mve kullanıcısıyla; root olursa root'a ait -wal/-shm dosyaları oluşur; mve.env okunmaz/basılmaz):
    sudo -u mve /opt/mve/current/.venv/bin/python /opt/mve/current/scripts/warm_sigorta_tahkim.py --data-dir /var/lib/mve
"""

import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WARM_OCR_MAX_PAGES = 120


def raise_ocr_limit() -> None:
    """Yalnız bu işlemde (ön ısıtma) vendor OCR sayfa sınırını yükseltir; vendor dosyası ve servis değişmez."""
    import bedesten_client  # sys.path: vendor/mevzuat-mcp

    bedesten_client.OCR_MAX_PAGES = WARM_OCR_MAX_PAGES


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", required=True, help="veri klasörü (HUKUKI_DATA_DIR olarak kullanılır; yoksa oluşturulur)")
    parser.add_argument("--budget", type=float, default=300.0, help="her turun saniye bütçesi (varsayılan 300)")
    parser.add_argument("--resplit", action="store_true", help="ağsız ve OCRsız: kayıtlı dergi metinlerini güncel künye mantığıyla yeniden böler")
    parser.add_argument("--max-rounds", type=int, default=30, help="en çok tur sayısı (varsayılan 30)")
    args = parser.parse_args()
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print("root ile çalıştırmayın (dosyalar root'a ait olur, servis yazamaz): sudo -u mve ... kullanın.", file=sys.stderr)
        return 2
    os.environ["HUKUKI_DATA_DIR"] = str(Path(args.data_dir).resolve())  # hukuki_mcp.config içe aktarılmadan önce
    sys.path[:0] = [str(ROOT), str(ROOT / "vendor" / "mevzuat-mcp"), str(ROOT / "vendor" / "yargi-mcp")]
    if args.resplit:
        return asyncio.run(run_resplit())
    return asyncio.run(run(args.budget, args.max_rounds))


async def run_resplit() -> int:
    """Ağ ve OCR kullanmaz: mevcut indeksteki dergi metinlerini PARSER_VERSION'a göre yeniden böler (atomik, idempotent)."""
    from hukuki_mcp.config import CACHE_PATH
    from hukuki_mcp.sigorta_tahkim_kurul import PARSER_VERSION, SigortaTahkimClient, SigortaTahkimError
    from hukuki_mcp.supplement import Supplement

    target = CACHE_PATH.with_name("canli-ek-index.sqlite")
    print(f"İndeks dosyası: {target} (parser sürümü {PARSER_VERSION}; ağ kullanılmaz)", flush=True)
    client = SigortaTahkimClient(supplement=Supplement(target))
    try:
        result = client.resplit()
    except SigortaTahkimError as exc:
        if exc.code != "sigorta_tahkim_index_busy":
            raise
        print(f"Durduruldu: {exc.message}", flush=True)
        return 2
    finally:
        await client.aclose()
    before, after = result["decisions_before"], result["decisions_after"]
    print(f"yeniden bölünen sayı: {len(result['resplit'])}; değişmeyen (güncel sürüm): {len(result['unchanged'])}; atlanan: {result['skipped']}")
    print(f"karar sayısı: önce {sum(v or 0 for v in before.values())} -> sonra {sum(after.values())}")
    for issue in result["resplit"]:
        if before.get(issue) != after.get(issue):
            print(f"  sayı {issue}: {before.get(issue)} -> {after.get(issue)} karar")
    status = client._status(client._records(), max([n for n in client._records() if n != "meta"] or [0]), [])
    report(client, status, 0.0)
    return 1 if result["skipped"] else 0


async def run(budget: float, max_rounds: int) -> int:
    raise_ocr_limit()
    from hukuki_mcp.config import CACHE_PATH
    from hukuki_mcp.sigorta_tahkim_kurul import SigortaTahkimClient
    from hukuki_mcp.supplement import Supplement

    target = CACHE_PATH.with_name("canli-ek-index.sqlite")
    print(f"İndeks dosyası: {target}", flush=True)
    client = SigortaTahkimClient(supplement=Supplement(target))
    started = time.monotonic()
    previous_missing = None
    status = {}
    try:
        for round_no in range(1, max_rounds + 1):
            status = await client.ensure_index(budget=budget)
            if status.get("index_busy"):
                print(f"Durduruldu: {status['index_busy']}", flush=True)
                return 2
            print(
                f"tur {round_no}: indekslenen {len(status['indexed_issues'])}/{status['latest_issue']} sayı, "
                f"eksik {status['missing_issues']}, erişilemeyen {status['unavailable_issues']}, "
                f"okunamayan {status['failed_issues']}, geçen süre {time.monotonic() - started:.0f} sn",
                flush=True,
            )
            for error in status["errors"]:
                print(f"  uyarı: {error['error']} - {error['error_message']}", flush=True)
            if status["complete"]:
                break
            if status["missing_issues"] == previous_missing:
                print("İlerleme yok (site erişilemiyor ya da engel var); durduruluyor. Sonra yeniden çalıştırın.", flush=True)
                break
            previous_missing = status["missing_issues"]
    finally:
        await client.aclose()
    report(client, status, time.monotonic() - started)
    return 0 if status.get("complete") else 1


def report(client, status: dict, seconds: float) -> None:
    records = client._records()
    issues = {n: r for n, r in records.items() if n != "meta"}
    decisions = sum(r.get("decisions", 0) for r in issues.values())
    chars = sum(r.get("text_characters", 0) for r in issues.values())
    unsplit = sorted(n for n, r in issues.items() if r.get("status") == "indexed" and r.get("split_status") == "unsplit")
    unreadable = sorted(n for n, r in issues.items() if r.get("partial_text"))
    duplicates = {n: r["duplicate_karar_no"] for n, r in issues.items() if r.get("duplicate_karar_no")}
    print("--- ÖZET ---")
    ek_parts = sum(r.get("dergi_ek_parts", 0) for r in issues.values())
    ocr_issues = sorted(n for n, r in issues.items() if r.get("ocr"))
    stale = sorted(n for n, r in issues.items() if r.get("status") == "indexed" and r.get("parser_version") != __import__("hukuki_mcp.sigorta_tahkim_kurul", fromlist=["x"]).PARSER_VERSION)
    print(f"içindekiler/dergi_ek parça sayısı: {ek_parts}; OCR'lı sayfa içeren sayılar: {len(ocr_issues)} {ocr_issues}; resplit gerekli: {stale}")
    print(f"süre: {seconds:.0f} sn; indekslenen sayı: {len(status.get('indexed_issues', []))}; karar: {decisions}; toplam metin: {chars / 1e6:.2f} MB")
    print(f"bölünemeyen (yalnız dergi_ek) sayı: {unsplit}")
    print(f"metni eksik (taranmış sayfalar) sayı: {unreadable}; PDF'i okunamayan: {status.get('failed_issues', [])}; erişilemeyen: {status.get('unavailable_issues', [])}")
    print(f"aynı karar numarası birden çok geçen sayılar: {duplicates}")
    suspicious(client)
    dropped = {n: r["suspicious_dropped"] for n, r in issues.items() if r.get("suspicious_dropped")}
    print(f"ŞÜPHELİ: atılan künye karşılığı yok (içindekiler sanılıp atıldı, gövdede aynı numaralı karar yok): {sum(len(v) for v in dropped.values())} numara, {len(dropped)} sayı")
    for n, numbers in sorted(dropped.items())[:30]:
        print(f"  sayı {n}: {numbers}")


def suspicious(client) -> None:
    """Elle bakılacak parçalar: (a) 1500 karakterden kısa kararlar, (b) karar numarasının yılı ile karar tarihi yılı tutmayanlar."""
    import re

    with client._supplement.connect() as con:
        rows = con.execute(
            "SELECT json_extract(payload,'$.dergi_sayisi'), json_extract(payload,'$.sira'), json_extract(payload,'$.karar_no'),"
            " json_extract(payload,'$.karar_tarihi'), length(text) FROM documents"
            " WHERE id>='sigorta_tahkim:' AND id<'sigorta_tahkim;' AND json_extract(payload,'$.kind')='karar'"
            " ORDER BY 1, 2"
        ).fetchall()
    short = [(i, s, no, d, n) for i, s, no, d, n in rows if n < 1500]
    mismatch = []
    for i, s, no, d, n in rows:
        match = re.search(r"(?:K[-.]?|^)(\d{4})/", no or "") or re.search(r"(\d{4})/", no or "")
        if match and d and match.group(1) != d[:4]:
            mismatch.append((i, s, no, d, n))
    print("--- ŞÜPHELİ PARÇALAR ---")
    print(f"1500 karakterden kısa karar parçası: {len(short)}")
    for row in short:
        print("  sayı {} sıra {} no {} tarih {} uzunluk {}".format(*row))
    print(f"karar numarası yılı ile karar tarihi yılı tutmayan: {len(mismatch)} / {len(rows)}")
    for row in mismatch[:60]:
        print("  sayı {} sıra {} no {} tarih {} uzunluk {}".format(*row))
    if len(mismatch) > 60:
        print(f"  ... ve {len(mismatch) - 60} kayıt daha")


if __name__ == "__main__":
    raise SystemExit(main())
