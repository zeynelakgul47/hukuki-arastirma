"""Resmî Gazete fihristi: mevzuatı değiştiren yeni düzenlemeleri işlenmiş metinden önce görmek.

Mevzuat araçları işlenmiş (konsolide) metni canlı çeker; bu metin Resmî Gazete'deki değişiklikten
günler/haftalar sonra güncellenir ve API "son güncelleme" bilgisi vermez. Bu modül RG'nin herkese açık
günlük içindekiler sayfalarını (resmigazete.gov.tr/eskiler/YYYY/MM/YYYYMMDD.htm ve mükerrerleri) yerel
bir SQLite'a yazar; mevzuat araçları getirilen mevzuatın adını son günlerin başlıklarında arar ve
değiştiren düzenleme varsa uyarır. Canlı metin değişmez, yalnız uyarı eklenir.

Kurallar (diğer kurum modülleriyle aynı): dürüst User-Agent, tek eşzamanlı istek, istekler arası en az
1 sn, TLS doğrulaması açık. Bedesten'e istek atılmaz. Güncelleme zamanlayıcıyla (mve-resmigazete.timer)
yapılır; araçlar yalnız yerel dosyayı okur (fihrist yoksa/eskiyse bunu açıkça söyler).

    python -m hukuki_mcp.resmi_gazete update [--days 180]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

from .config import DATA
from .query import tr_lower

BASE = "https://www.resmigazete.gov.tr"
USER_AGENT = "MVE-hukuki-arastirma/0.4 (kisisel hukuk arastirmasi; Resmi Gazete fihristi)"
STORE_PATH = DATA / "resmi-gazete.sqlite"
ISTANBUL = ZoneInfo("Europe/Istanbul")
MIN_INTERVAL_S = 1.0
TIMEOUT_S = 60.0
KEEP_DAYS = 180  # uyarı penceresi
TORBA_DAYS = 90
STALE_AFTER_DAYS = 2  # fihristin en yeni günü bundan eskiyse uyarı "kapsam eski" der
NOT_FOUND_NOTE = (
    "Yalnız Resmî Gazete fihristinde başlığı bu mevzuatın adıyla başlayan (ya da onu 'ile/ve' ile sayan) "
    "değişiklikler aranır. Anayasa Mahkemesi iptal kararları, adı başlıkta geçmeyen torba/farklı adlı "
    "düzenlemeler bu kontrolle bulunamaz; sonuç, değişiklik olmadığını kanıtlamaz."
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS rg_pages(
 day TEXT NOT NULL, part TEXT NOT NULL, sayi TEXT, status TEXT NOT NULL, fetched_at TEXT NOT NULL,
 PRIMARY KEY(day, part));
CREATE TABLE IF NOT EXISTS rg_items(
 day TEXT NOT NULL, part TEXT NOT NULL, seq INTEGER NOT NULL, section TEXT NOT NULL, title TEXT NOT NULL,
 title_fold TEXT NOT NULL, url TEXT NOT NULL, kanun_no TEXT, PRIMARY KEY(day, part, seq));
"""

_ITEM = re.compile(r"/eskiler/\d{4}/\d{2}/(\d{8})(M\d+)?-\d+\.(?:htm|pdf)$", re.IGNORECASE)
_MUKERRER = re.compile(r"/eskiler/\d{4}/\d{2}/(\d{8})(M\d+)\.htm$", re.IGNORECASE)
_SAYI = re.compile(r"(\d{4,6})\s*(?:\(\s*\d*\.?\s*M[üu]kerrer\s*\)\s*)?Say[ıi]l[ıi]", re.IGNORECASE)
_KANUN_NO = re.compile(r"(?:Kanun\s*No\.?\s*:?\s*|^)(\d{4})\b", re.IGNORECASE)
_AMEND = ("değişiklik", "yürürlükten kaldır", "ek madde", "eklenmesine", "ilave")
_TORBA = ("bazı kanunlarda", "bazı kanun ve kanun hükmünde", "bazı kanunlar ile")


def _decode(response) -> str:
    """Site windows-1254 yayımlar; yanıt başlığı ya da meta etiketi başka kodlama söylerse ona uyulur."""
    raw = response.content
    declared = response.headers.get("content-type", "")
    meta = re.search(rb"charset=[\"']?([A-Za-z0-9_-]+)", raw[:3000])
    for name in (declared.split("charset=")[-1].strip() if "charset=" in declared else "",
                 meta.group(1).decode("ascii") if meta else "", "cp1254"):
        if not name:
            continue
        try:
            return raw.decode(name)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("cp1254", errors="replace")


def page_url(day: date, part: str = "") -> str:
    return f"{BASE}/eskiler/{day:%Y}/{day:%m}/{day:%Y%m%d}{part}.htm"


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip(" –-–—")


def parse_index(html: str, url: str) -> dict[str, Any]:
    """Items (section, title, url), the issue number and links to mükerrer issues of one page."""
    from bs4 import BeautifulSoup, NavigableString

    soup = BeautifulSoup(html, "html.parser")
    text = _clean(soup.get_text(" "))
    sayi = _SAYI.search(text)
    items, mukerrer, section = [], [], ""
    for node in soup.descendants:
        if isinstance(node, NavigableString):
            if node.find_parent("a") is not None:
                continue
            raw = _clean(str(node))
            letters = re.sub(r"[^A-Za-zÇĞİÖŞÜÂÎÛçğıöşüâîû]", "", raw)
            if len(letters) >= 4 and raw == raw.upper():
                section = raw
            continue
        if getattr(node, "name", None) != "a" or not node.get("href"):
            continue
        target = urljoin(url, node["href"].strip())
        path = urlparse(target).path
        if _MUKERRER.search(path):
            if target not in mukerrer:
                mukerrer.append(target)
            continue
        if not _ITEM.search(path):
            continue
        title = _clean(node.get_text(" "))
        if len(title) < 5:
            continue
        number = _KANUN_NO.search(title)
        items.append({"section": section, "title": title, "url": target,
                      "kanun_no": number.group(1) if number and "KANUN" in section.upper() else None})
    return {"sayi": sayi.group(1) if sayi else None, "items": items, "mukerrer": mukerrer}


class RgStore:
    def __init__(self, path: Path = STORE_PATH):
        self.path = Path(path)

    def _connect(self, *, write: bool = False) -> sqlite3.Connection:
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(self.path, timeout=30)
            con.executescript(SCHEMA)
        else:
            con = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    def exists(self) -> bool:
        return self.path.is_file()

    def page(self, day: str, part: str = "") -> dict[str, Any] | None:
        if not self.exists():
            return None
        with closing(self._connect()) as con:
            row = con.execute("SELECT * FROM rg_pages WHERE day=? AND part=?", (day, part)).fetchone()
        return dict(row) if row else None

    def save(self, day: str, part: str, status: str, parsed: dict[str, Any] | None) -> None:
        with closing(self._connect(write=True)) as con:
            with con:
                con.execute(
                    "INSERT OR REPLACE INTO rg_pages(day,part,sayi,status,fetched_at) VALUES(?,?,?,?,?)",
                    (day, part, (parsed or {}).get("sayi"), status, datetime.now(UTC).isoformat()),
                )
                if parsed is not None:
                    con.execute("DELETE FROM rg_items WHERE day=? AND part=?", (day, part))
                    con.executemany(
                        "INSERT INTO rg_items(day,part,seq,section,title,title_fold,url,kanun_no)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        [(day, part, i, it["section"], it["title"], fold(it["title"]), it["url"], it["kanun_no"])
                         for i, it in enumerate(parsed["items"])],
                    )

    def coverage(self) -> dict[str, Any]:
        if not self.exists():
            return {"ilk": None, "son": None, "gun": 0, "eksik_gun": 0}
        with closing(self._connect()) as con:
            row = con.execute(
                "SELECT min(day), max(day), count(*) FROM rg_pages WHERE part='' AND status='ok'"
            ).fetchone()
            gaps = con.execute(
                "SELECT count(*) FROM rg_pages WHERE part='' AND status NOT IN ('ok','missing')"
                " AND day>=date('now', ?)",
                (f"-{KEEP_DAYS} days",),
            ).fetchone()[0]
        # eksik_gun: indirilemeyen/boş gelen ya da mükerrer sayısı alınamayan günler (yeniden denenir)
        return {"ilk": row[0], "son": row[1], "gun": row[2], "eksik_gun": gaps}

    def items_since(self, since: str) -> list[dict[str, Any]]:
        if not self.exists():
            return []
        with closing(self._connect()) as con:
            rows = con.execute(
                "SELECT i.*, p.sayi FROM rg_items i JOIN rg_pages p ON p.day=i.day AND p.part=i.part"
                " WHERE i.day>=? ORDER BY i.day DESC, i.part, i.seq",
                (since,),
            ).fetchall()
        return [dict(r) for r in rows]


_HAT = str.maketrans("âîû", "aiu")  # mevzuat.gov.tr ile RG şapkayı tutarsız yazar: Hâkimler/Hakimler, Millî/Milli


def fold(text: str) -> str:
    return " ".join(re.sub(r"[^0-9a-zçğıöşü]+", " ", tr_lower(text or "").translate(_HAT)).split())


def _stem(title: str) -> str:
    """'türk borçlar kanunu' -> 'türk borçlar kanun' (ek almış biçimlerle de eşleşsin: kanununda, tebliğde)."""
    words = fold(title).split()
    if words and len(words[-1]) > 4 and words[-1][-1] in "ıiuü":
        words[-1] = words[-1][:-1]
    return " ".join(words)


def _is_kanun(title: str) -> bool:
    words = fold(title).split()
    return bool(words) and words[-1] in ("kanun", "kanunu")


def _reflected(item: dict[str, Any], body: str | None) -> bool | None:
    """İşlenmiş metnin dipnotlarında bu düzenlemenin izi var mı? (RG sayısı ya da değiştiren kanun no.)"""
    if not body:
        return None
    marks = []
    if item.get("sayi"):
        # Yönetmelik/tebliğ dipnotu: "(Değişik:RG-20/10/2026-33406)"
        marks.append(re.compile(rf"RG\s*-\s*\d{{1,2}}/\d{{1,2}}/\d{{4}}\s*-\s*{re.escape(item['sayi'])}(?!\d)"))
    if item.get("kanun_no"):
        marks.append(re.compile(rf"(?<!\d){re.escape(item['kanun_no'])}\s*/\s*\d+"))
    if not marks:
        return None
    return any(m.search(body) for m in marks)


def check(
    title: str | None,
    *,
    body: str | None = None,
    store: RgStore | None = None,
    today: date | None = None,
    days: int = KEEP_DAYS,
    items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """RG'de son ``days`` günde bu mevzuatın adını taşıyan değişiklik düzenlemeleri (yerel fihristten)."""
    store = store or RgStore()
    today = today or datetime.now(ISTANBUL).date()
    cov = store.coverage()
    result: dict[str, Any] = {"kaynak": "Resmî Gazete günlük fihristi (resmigazete.gov.tr)", "kapsam": cov}
    if not cov["son"]:
        result["durum"] = "fihrist_yok"
        result["not"] = "Resmî Gazete fihristi henüz indirilmedi; değişiklik kontrolü yapılamadı."
        return result
    if date.fromisoformat(cov["son"]) < today - timedelta(days=STALE_AFTER_DAYS):
        result["kapsam_uyari"] = f"Fihristin en yeni günü {cov['son']}; sonraki günlerin Resmî Gazete'si kontrol edilmedi."
    if cov.get("eksik_gun"):
        result["kapsam_uyari"] = (result.get("kapsam_uyari", "") + f" {cov['eksik_gun']} günün fihristi "
                                  "(ya da mükerrer sayısı) henüz alınamadı; o günler kontrol edilmedi.").strip()
    if not title or not fold(title):
        result["durum"] = "baslik_bilinmiyor"
        result["not"] = "Mevzuatın adı bilinmediği için RG kontrolü yapılamadı (önce mevzuat_ara ile bulun)."
        return result
    stem = _stem(title)
    since = (today - timedelta(days=days)).isoformat()
    torba_since = (today - timedelta(days=TORBA_DAYS)).isoformat()
    found, torba = [], []
    # Değişiklik başlıkları değiştirilen mevzuatın adıyla başlar ("X Kanununda Değişiklik…") ya da onu "ile/ve"
    # sonrasında sayar; başka bir adın içinde geçmesi ("Serbest Bölgeler Gümrük Yönetmeliği") eşleşme sayılmaz.
    pattern = re.compile(rf"(?:^|\b(?:ile|ve) ){re.escape(stem)}")
    for item in (store.items_since(since) if items is None else [i for i in items if i["day"] >= since]):
        folded = re.sub(r"^\d+ ", "", item["title_fold"])  # kanun başlıkları numarayla başlar: "7593 Çocuk Koruma…"
        if not any(k in folded for k in _AMEND):
            continue
        entry = {"tarih": item["day"], "rg_sayi": item["sayi"], "mukerrer": item["part"] or None,
                 "bolum": item["section"], "baslik": item["title"], "url": item["url"]}
        if pattern.search(folded):
            reflected = _reflected(item, body)
            if reflected is not None:
                entry["metinde_izi_var"] = reflected
            found.append(entry)
        elif _is_kanun(title) and item["day"] >= torba_since and any(k in folded for k in _TORBA):
            reflected = _reflected({**item, "sayi": None}, body)  # torba: yalnız kanun no (RG sayısı her yerde geçebilir)
            if reflected is not None:
                entry["metinde_izi_var"] = reflected
            torba.append(entry)
    result["durum"] = "degisiklik_var" if found else "degisiklik_bulunmadi"
    if not found:
        result["not"] = NOT_FOUND_NOTE
    result["degistiren_duzenlemeler"] = found[:10]
    if torba:
        result["olasi_torba_kanunlar"] = torba[:5]
    if found:
        missing = [f for f in found if f.get("metinde_izi_var") is False]
        result["uyari"] = (
            f"Son {days} günde Resmî Gazete'de bu mevzuatı değiştiren {len(found)} düzenleme yayımlandı. "
            "İşlenmiş (konsolide) metin bunları henüz içermeyebilir; ilgili maddeyi ve yürürlük tarihini "
            "Resmî Gazete metninden doğrulayın."
            + (f" {len(missing)} düzenlemenin RG sayısı/kanun numarası metnin dipnotlarında görünmüyor."
               if missing else "")
        )
    elif torba:
        result["not"] += (
            " Başlığında 'Bazı Kanunlarda Değişiklik' geçen torba kanun(lar) var; hangi kanunları değiştirdiği "
            "başlıktan anlaşılamaz, gerekiyorsa RG metnine bakın."
        )
    return result


async def update(store: RgStore, *, days: int = KEEP_DAYS, today: date | None = None, client=None) -> dict[str, Any]:
    """Eksik günleri indir; bugün ve dün her seferinde yeniden okunur (mükerrer sonradan eklenebilir)."""
    import httpx

    today = today or datetime.now(ISTANBUL).date()
    own = client is None
    client = client or httpx.AsyncClient(timeout=TIMEOUT_S, headers={"User-Agent": USER_AGENT},
                                         follow_redirects=True)
    report = {"fetched": 0, "missing": 0, "errors": 0, "items": 0}
    last = 0.0
    loop = asyncio.get_running_loop()

    async def get(url: str):
        nonlocal last
        wait = MIN_INTERVAL_S - (loop.time() - last)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            for attempt in range(2):
                try:
                    return await client.get(url)
                except httpx.TransportError:
                    if attempt:
                        raise
                    await asyncio.sleep(5)
        finally:
            last = loop.time()

    async def fetch(url: str) -> tuple[str, dict[str, Any] | None]:
        """('ok'|'bos_sayfa'|'missing'|'error', ayrıştırılmış sayfa)."""
        try:
            response = await get(url)
        except Exception:  # noqa: BLE001 - ağ hatası: gün sonraki koşuda yeniden denenir
            return "error", None
        if response.status_code == 404:
            return "missing", None
        if response.status_code != 200:
            return "error", None
        parsed = parse_index(_decode(response), url)
        if not parsed["sayi"] or not parsed["items"]:
            # 200 ama fihrist değil (bakım/yönlendirme/yapı değişikliği): "ok" sayılmaz, kapsamı
            # ilerletmez, sonraki koşuda yeniden denenir.
            return "bos_sayfa", parsed
        return "ok", parsed

    try:
        for back in range(days + 1):
            day = today - timedelta(days=back)
            iso = day.isoformat()
            known = store.page(iso)
            if known and known["status"] == "ok" and back > 1:
                continue
            status, parsed = await fetch(page_url(day))
            if status == "error":
                report["errors"] += 1
                continue
            if status != "ok":
                store.save(iso, "", status, None)
                report["missing" if status == "missing" else "errors"] += 1
                continue
            complete = True
            for link in parsed["mukerrer"]:
                match = _MUKERRER.search(urlparse(link).path)
                part = match.group(2).upper() if match else ""
                if not part:
                    continue
                sub_status, sub = await fetch(link)
                if sub_status == "ok":
                    store.save(iso, part, "ok", sub)
                    report["fetched"] += 1
                    report["items"] += len(sub["items"])
                else:
                    complete = False  # mükerrer alınamadı: ana sayfa "ok" sayılmaz, gün yeniden denenir
            store.save(iso, "", "ok" if complete else "mukerrer_eksik", parsed)
            report["fetched"] += 1
            report["items"] += len(parsed["items"])
            if not complete:
                report["errors"] += 1
    finally:
        if own:
            await client.aclose()
    report["kapsam"] = store.coverage()
    return report


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("update", help="Son günlerin RG fihristini indir")
    up.add_argument("--days", type=int, default=KEEP_DAYS)
    up.add_argument("--store", type=Path, default=STORE_PATH)
    ck = sub.add_parser("check", help="Bir mevzuat adı için değişiklik kontrolü")
    ck.add_argument("title")
    ck.add_argument("--store", type=Path, default=STORE_PATH)
    args = parser.parse_args()
    if args.command == "update":
        print(json.dumps(asyncio.run(update(RgStore(args.store), days=args.days)), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(check(args.title, store=RgStore(args.store)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
