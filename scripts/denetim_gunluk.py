"""Bedesten ↔ arşiv kimlik ve metin örneklemi (salt okunur).

1) Seçilen günlerde Bedesten'in listelediği karar kimlikleri ile arşivdekiler birebir aynı mı?
2) Rastgele kararların tam metni Bedesten'den yeniden çekilince arşivdekiyle aynı mı?
"""
import asyncio, difflib, json, random, re, sqlite3, sys

sys.path.insert(0, "/opt/mve/current")
sys.path.insert(0, "/opt/mve/current/vendor/yargi-mcp")
from bedesten_mcp_module.client import BedestenApiClient  # noqa: E402
from hukuki_mcp.bedesten_sync import BedestenCollector, RateLimitPause  # noqa: E402

con = sqlite3.connect("file:/var/lib/mve/arsiv-index.sqlite?mode=ro", uri=True, timeout=60)
rng = random.Random(29102026)
YEARS = {"yargitay": [2016, 2021, 2024, 2025], "danistay": [2016, 2021, 2024, 2025], "emsal": [2021, 2024, 2025]}


def pick_day(source, year):
    rows = con.execute("SELECT karar_tarihi, count(*) FROM docs INDEXED BY docs_date WHERE source=? AND karar_tarihi BETWEEN ? AND ? "
                       "GROUP BY karar_tarihi HAVING count(*) BETWEEN 5 AND 60", (source, f"{year}-01-01", f"{year}-12-31")).fetchall()
    return rng.choice(rows)[0] if rows else None


def norm(t):
    return re.sub(r"[^0-9a-zçğıöşü]+", " ", t.replace("I", "ı").replace("İ", "i").lower()).strip()


async def retry(fn):
    for _ in range(8):
        try:
            return await fn()
        except RateLimitPause:
            await asyncio.sleep(60)
    raise RuntimeError("429 sürdü")


async def main():
    client = BedestenApiClient(request_timeout=120)
    from pathlib import Path
    from hukuki_mcp.bedesten_quota import mark_live

    async def as_live(max_wait_s=0):  # kullanıcı isteğiyle yapılan denetim: canlı arama gibi önceliklidir
        mark_live(Path("/var/lib/mve"))
        return 0.0

    col = BedestenCollector(client, yield_to_live=as_live, day_spacing=lambda: 4.5)
    out = {"gunler": [], "metinler": []}
    try:
        for source, years in YEARS.items():
            for year in years:
                day = pick_day(source, year)
                if not day:
                    continue
                cands, rep = await retry(lambda: col.discover(source, day, day, max_pages=20))
                up = {c.id for c in cands}
                local = {r[0] for r in con.execute("SELECT id FROM docs INDEXED BY docs_date WHERE source=? AND karar_tarihi=?", (source, day))}
                rec = {"kaynak": source, "gun": day, "bedesten": len(up), "bedesten_toplam": rep.reported_total, "arsiv": len(local),
                       "eksik": sorted(up - local)[:20], "eksik_n": len(up - local), "fazla": sorted(local - up)[:20], "fazla_n": len(local - up)}
                out["gunler"].append(rec)
                print(json.dumps(rec, ensure_ascii=False), file=sys.stderr, flush=True)
        top = con.execute("SELECT max(rowid) FROM docs").fetchone()[0]
        tried = 0
        while len(out["metinler"]) < 15 and tried < 60:
            tried += 1
            row = con.execute("SELECT id, document_id, karar_tarihi, text FROM docs WHERE rowid=? AND source IN ('yargitay','danistay','emsal')",
                              (rng.randint(1, top),)).fetchone()
            if not row:
                continue
            await col._live_first()
            try:
                doc = await asyncio.wait_for(client.get_document_as_markdown(row[1]), 120)
                live = (doc.markdown_content or "").strip()
            except Exception as exc:  # noqa: BLE001
                live, err = "", type(exc).__name__
            else:
                err = None
            a, b = norm(row[3]), norm(live)
            ratio = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b and len(a) < 60000 else None
            rec = {"id": row[0], "tarih": row[2], "ayni_harfi_harfine": row[3].strip() == live, "ayni_normal": a == b,
                   "benzerlik": ratio, "arsiv_uzunluk": len(row[3]), "canli_uzunluk": len(live), "hata": err}
            out["metinler"].append(rec)
            print(json.dumps(rec, ensure_ascii=False), file=sys.stderr, flush=True)
    finally:
        await client.http_client.aclose()
    print(json.dumps(out, ensure_ascii=False))


asyncio.run(main())
