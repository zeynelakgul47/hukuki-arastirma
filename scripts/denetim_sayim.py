"""Bedesten ↔ arşiv sayım karşılaştırması (salt okunur; senkron durumuna yazmaz).

/opt/mve/current içinden: .venv/bin/python -I /root/sayim.py > /root/sayim.json
Ay ay (son 36 ay) ve yıl yıl (2000-2023) her kaynak için Bedesten'in toplamı ile arşivdeki karar sayısı.
İstekler senkronla aynı hız/canlı öncelik kurallarıyla gider (BedestenCollector); 429'da 60 sn bekler.
Boş zarf (data=null) ayrıca işaretlenir: sayım 0 mı yoksa 'bilinmiyor' mu ayırt edilsin.
"""
import asyncio, json, sqlite3, sys
from datetime import date

sys.path.insert(0, "/opt/mve/current")
sys.path.insert(0, "/opt/mve/current/vendor/yargi-mcp")
from bedesten_mcp_module.client import BedestenApiClient  # noqa: E402
from bedesten_mcp_module.models import BedestenSearchData, BedestenSearchRequest  # noqa: E402
from hukuki_mcp.bedesten_sync import SOURCE_TYPES, BedestenCollector, RateLimitPause, _date_boundary  # noqa: E402
from hukuki_mcp.daily_sync import months_desc  # noqa: E402

ARCHIVE = "file:/var/lib/mve/arsiv-index.sqlite?mode=ro"


async def upstream(col, item_type, start, end):
    for attempt in range(6):
        try:
            r = await col._search(BedestenSearchRequest(data=BedestenSearchData(
                pageSize=1, pageNumber=1, itemTypeList=[item_type], phrase="", birimAdi="ALL",
                kararTarihiStart=_date_boundary(start, end=False), kararTarihiEnd=_date_boundary(end, end=True),
                sortFields=["KARAR_TARIHI"], sortDirection="desc")))
            return None if r.data is None else int(r.data.total)
        except RateLimitPause:
            await asyncio.sleep(60)
        except Exception as exc:  # noqa: BLE001
            print("hata", item_type, start, type(exc).__name__, file=sys.stderr, flush=True)
            await asyncio.sleep(30)
    return "hata"


async def main():
    con = sqlite3.connect(ARCHIVE, uri=True, timeout=60)
    client = BedestenApiClient(request_timeout=120)
    from pathlib import Path
    from hukuki_mcp.bedesten_quota import mark_live

    async def as_live(max_wait_s=0):  # kullanıcı isteğiyle yapılan denetim: canlı arama gibi önceliklidir
        mark_live(Path("/var/lib/mve"))
        return 0.0

    col = BedestenCollector(client, yield_to_live=as_live, day_spacing=lambda: 4.5)
    today = date.today()
    ranges = [(f.isoformat(), l.isoformat(), lab) for f, l, lab in months_desc(date(2023, 11, 1), today)]
    ranges += [(f"{y}-01-01", f"{y}-12-31", str(y)) for y in range(2023, 1999, -1)]
    done = {}
    try:
        for line in open('/root/sayim.log', encoding='utf-8'):
            if line.startswith('{'):
                r = json.loads(line); done[(r['donem'], r['kaynak'])] = r
    except OSError:
        pass
    out = []
    try:
        for start, end, label in ranges:
            for source, types in SOURCE_TYPES.items():
                if (label, source) in done and 'hata' not in json.dumps(done[(label, source)]):
                    out.append(done[(label, source)]); continue
                parts = {t: await upstream(col, t, start, end) for t in types}
                local = con.execute("SELECT count(*) FROM docs INDEXED BY docs_date WHERE source=? AND karar_tarihi BETWEEN ? AND ?",
                                    (source, start, end)).fetchone()[0]
                rec = {"donem": label, "kaynak": source, "bedesten": parts, "arsiv": local}
                out.append(rec)
                print(json.dumps(rec, ensure_ascii=False), file=sys.stderr, flush=True)
    finally:
        await client.http_client.aclose()
    print(json.dumps(out, ensure_ascii=False))


asyncio.run(main())
