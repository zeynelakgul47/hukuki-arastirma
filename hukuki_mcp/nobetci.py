"""Günlük nöbetçi: doğru cevabı bilinen sorularla sistemi yoklar, sonucu `nobetci.json`'a yazar.

Neden: dış kaynaklar habersiz değişiyor (BTK'da yanlış girilmiş tarih, Bedesten'in boş liste
döndürmesi, BDDK ara sertifikası) ve şimdiye kadar sorunlar ancak biri bakınca bulundu. Her
kontrol bağımsızdır; biri çökerse diğerleri sürer. Araçlar istemcinin gördüğü yoldan (ara
katmanlar dahil) çağrılır. Kaynaklara günde ~30 istek gider; kurum istemcilerinin kendi hız
sınırı geçerlidir. Yeni bulunan her hata buraya bir altın soru olarak eklenir.

Çalıştırma (VPS, mve kullanıcısı): `python -m hukuki_mcp.nobetci` (mve-nobetci.timer).
Çıkış kodu: hata varsa 1, yalnız uyarı varsa 0.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sqlite3
import ssl
import time
import urllib.request
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

REPORT_NAME = "nobetci.json"
EXPECTED_TOOL_COUNT = 19
CHECK_TIMEOUT_S = 120
# Bedesten ~40 sn'de bir 429 verir, kurum siteleri ara sıra takılır: hata veren kontrol bir kez yeniden denenir.
RETRY_WAIT_S = 60
# Tüm koşunun üst sınırı (systemd TimeoutStartSec=40min'den kısa): aşılırsa kalan kontroller yapılmadan rapor yazılır.
TOTAL_BUDGET_S = 25 * 60

# Doğru cevabı elle doğrulanmış sabit örnekler (25.10.2026).
TBK_NO = "6098"
KUNYE = {  # Yargıtay 3. HD 2023/715 E., 2023/2249 K., 18.09.2023 (VPS ve yerel arşivde var)
    "id": "yargitay:963699800",
    "court": "3. Hukuk Dairesi",
    "esas_no": "2023/715",
    "karar_no": "2023/2249",
    "karar_tarihi": "2023-09-18",
}
BTK_KARAR = ("2012/DK-08/621", "2012-12-14")  # BTK listesinde 2013-12-14 yazılı; PDF'teki tarih esas

# Kurum başına bir arama ve ilk sonucun getirilmesi (scripts/check_sources.py ile aynı örnekler).
KURUM_SORGU = {
    "gib": ("katma değer", {}),
    "rekabet": ("birleşme", {}),
    "kvkk": ("kamera", {}),
    "bddk": ("kredi", {}),
    "btk": ("numara", {}),
    "kdk": ("belediye", {}),
    "sigorta_tahkim": ("kasko", {}),
    "sayistay": ("", {"decision_type": "genel_kurul"}),
    "uyusmazlik": ("görev", {}),
}
# Arama satırındaki alan → getirme parametresi.
KURUM_GETIR = {
    "gib": ("ozelge_id", "id"),
    "rekabet": ("karar_id", "karar_id"),
    "kvkk": ("url", "url"),
    "bddk": ("id", "id"),
    "btk": ("pdf_url", "pdf_url"),
    "kdk": ("basvuru_no", "basvuru_no"),
    "sigorta_tahkim": ("karar_no", "karar_no"),
    "uyusmazlik": ("document_url", "document_url"),
    "sayistay": ("decision_id", "id"),
}
# Kaynağın kendisi kalıcı kapandığında dönen kodlar: hata değil uyarı sayılır (bildirim her gün tekrarlanmasın).
KNOWN_OUTAGES: frozenset[str] = frozenset()


class Problem(Exception):
    """Kontrolün beklenen cevabı vermediği durum; `seviye` hata veya uyari."""

    def __init__(self, detail: str, seviye: str = "hata"):
        super().__init__(detail)
        self.seviye = seviye


def _payload(result) -> Any:
    return json.loads(result.content[0].text)


def _rows(data: Any) -> list:
    if not isinstance(data, dict):
        return []
    for key in ("decisions", "results", "ozelgeler", "documents"):
        if isinstance(data.get(key), list):
            return data[key]
    return []


def _text(value: Any) -> str:
    """Yanıttaki en uzun metin alanı (karar/madde metni)."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return max((_text(v) for v in value.values()), key=len, default="")
    if isinstance(value, list):
        return max((_text(v) for v in value), key=len, default="")
    return ""


class Nobetci:
    def __init__(self, client, data_dir: Path, *, health_url: str = "", public_host: str = ""):
        self.client = client
        self.data_dir = Path(data_dir)
        self.health_url = health_url
        self.public_host = public_host
        self.checks: list[dict[str, Any]] = []
        self.started = time.monotonic()
        self.retry_wait = RETRY_WAIT_S
        self.budget = TOTAL_BUDGET_S

    async def call(self, tool: str, args: dict) -> Any:
        return _payload(await self.client.call_tool(tool, args))

    @staticmethod
    async def _once(check) -> dict[str, str]:
        try:
            detail = await asyncio.wait_for(check(), CHECK_TIMEOUT_S)
            return {"durum": "ok", "ayrinti": detail or ""}
        except Problem as exc:
            return {"durum": exc.seviye, "ayrinti": str(exc)}
        except TimeoutError:
            return {"durum": "hata", "ayrinti": f"{CHECK_TIMEOUT_S} sn içinde cevap gelmedi"}
        except Exception as exc:  # noqa: BLE001 - bir kontrolün çökmesi diğerlerini durdurmaz
            return {"durum": "hata", "ayrinti": f"{type(exc).__name__}: {str(exc)[:300]}"}

    async def run(self, name: str, check) -> None:
        started = time.monotonic()
        if started - self.started > self.budget:
            entry = {"durum": "hata", "ayrinti": f"kontrol yapılmadı: toplam {self.budget // 60} dk süre doldu"}
        else:
            entry = await self._once(check)
            if entry["durum"] == "hata":  # geçici takılma (429, zaman aşımı) tek başına alarm olmasın
                await asyncio.sleep(self.retry_wait)
                second = await self._once(check)
                entry = second if second["durum"] != "hata" else {**second, "ayrinti": "iki denemede de: " + second["ayrinti"]}
        self.checks.append({"ad": name, **entry, "ms": int((time.monotonic() - started) * 1000)})

    # --- araç ve kaynak kontrolleri ---

    async def arac_sayisi(self):
        count = len(await self.client.list_tools())
        if count != EXPECTED_TOOL_COUNT:
            raise Problem(f"istemciye görünen araç sayısı {count}, beklenen {EXPECTED_TOOL_COUNT}")
        return f"{count} araç"

    async def mevzuat(self):
        out = await self.call("mevzuat_ara", {"phrase": "Türk Borçlar Kanunu"})
        docs = out.get("documents") or []
        if not docs or str(docs[0].get("mevzuat_no")) != TBK_NO:
            first = docs[0].get("mevzuat_adi") if docs else out.get("error_message", "sonuç yok")
            raise Problem(f"'Türk Borçlar Kanunu' aramasında ilk sonuç TBK değil: {first}")
        outline = await self.call("mevzuat_outline", {"mevzuat_id": str(docs[0]["mevzuat_id"]), "madde_no": "344"})
        ids = [m.get("madde_id") for m in _rows_madde(outline) if m.get("madde_id")]
        if not ids:
            raise Problem("TBK madde 344 içindekilerde bulunamadı")
        text = _text(await self.call("mevzuat_madde_getir", {"madde_id": str(ids[0]), "page_size": 2000}))
        if "kira" not in text.lower():
            raise Problem("TBK m.344 metni gelmedi ya da 'kira' geçmiyor")
        return "TBK ilk sırada, m.344 metni geldi"

    async def arsiv(self):
        out = await self.call(
            "arsiv_ara",
            {"kelimeler": [KUNYE["esas_no"]], "source": "yargitay", "daire": KUNYE["court"], "limit": 5},
        )
        hit = next((r for r in out.get("results", []) if r.get("id") == KUNYE["id"]), None)
        if hit is None:
            raise Problem(f"yerel arşivde {KUNYE['esas_no']} E. bulunamadı")
        wrong = [k for k in ("esas_no", "karar_no", "karar_tarihi") if hit.get(k) != KUNYE[k]]
        if wrong:
            raise Problem("künye değişmiş: " + ", ".join(f"{k}={hit.get(k)}" for k in wrong))
        if not (out.get("coverage") or {}).get("complete"):
            raise Problem("arşiv indeksi eksik görünüyor (coverage.complete=false)", "uyari")
        return "künye ve tarih doğru"

    async def bedesten_getir(self):
        out = await self.call("ictihat_getir", {"documentId": KUNYE["id"], "kaynak": "canli", "page_size": 1000})
        if out.get("origin") != "canli" or KUNYE["esas_no"] not in (out.get("text") or ""):
            raise Problem(f"Bedesten'den karar metni alınamadı: {out.get('error') or out.get('origin')}")
        return "Bedesten karar metni geldi"

    async def bedesten_ara(self):
        out = await self.call(
            "ictihat_ara", {"query": "kira tespit", "kaynak": "canli", "sources": ["yargitay"], "limit": 3}
        )
        results = out.get("results") or []
        if not results:
            raise Problem(f"Bedesten canlı araması sonuç vermedi: {out.get('errors') or out.get('live_details')}")
        if out.get("errors"):
            raise Problem(f"sonuç var ama hata da döndü: {str(out['errors'])[:200]}", "uyari")
        return f"{len(results)} sonuç"

    async def aym(self):
        out = await self.call(
            "aym_ictihat_ara",
            {"decision_type": "bireysel_basvuru", "keywords": ["mülkiyet"], "kaynak": "canli", "results_per_page": 2},
        )
        if not _rows(out) and not _rows(out.get("data")):
            raise Problem(f"AYM araması sonuç vermedi: {out.get('error') or out.get('errors')}")
        return "sonuç var"

    def kurum(self, kurum: str):
        async def check():
            query, filters = KURUM_SORGU[kurum]
            out = await self.call("kurum_karari_ara", {"kurum": kurum, "query": query, "filtreler": filters, "kaynak": "canli"})
            if out.get("error") == "source_disabled" or (out.get("data") or {}).get("error") == "source_disabled":
                raise Problem("kaynak kapalı (MVE_DISABLED_SOURCES)", "uyari")
            if out.get("error") in KNOWN_OUTAGES:  # kaynak kalıcı kapandı; her gün alarm vermesin, raporda kalsın
                raise Problem(f"{out['error']}: {out.get('error_message', '')}", "uyari")
            if out.get("error"):
                raise Problem(f"arama hatası: {out.get('error')} {out.get('error_message', '')}".strip())
            rows = _rows(out.get("data"))
            if not rows:
                raise Problem("arama sonuç vermedi (kaynak değişmiş olabilir)")
            param, field = KURUM_GETIR[kurum]
            first = rows[0]
            if not first.get(field):
                raise Problem(f"ilk sonuçta '{field}' alanı yok; getirme denenemedi")
            params = {param: first[field] if kurum == "gib" else str(first[field])}
            if kurum == "sayistay":
                params["decision_type"] = "genel_kurul"
            if kurum == "kdk" and first.get("karar_no"):  # bir başvurunun birden çok kararı olabilir
                params["karar_no"] = str(first["karar_no"])
            doc = await self.call("kurum_karari_getir", {"kurum": kurum, "parametreler": params, "yenile": True})
            if doc.get("error"):
                raise Problem(f"arama çalışıyor, belge getirilemedi: {doc['error']}")
            length = len(_text(doc.get("data")))
            if length < 200:
                raise Problem(f"belge metni çok kısa ({length} karakter)", "uyari")
            return f"{len(rows)} sonuç, belge {length} karakter"

        return check

    async def btk_tarih(self):
        number, date = BTK_KARAR
        out = await self.call("kurum_karari_ara", {"kurum": "btk", "query": number, "kaynak": "canli"})
        row = next((r for r in _rows(out.get("data")) if number in str(r.get("decision_no", ""))), None)
        if row is None or not row.get("pdf_url"):
            raise Problem(f"BTK {number} aramada bulunamadı")
        doc = await self.call(
            "kurum_karari_getir", {"kurum": "btk", "parametreler": {"pdf_url": row["pdf_url"]}, "kaynak": "canli"}
        )
        got = (doc.get("data") or {}).get("pdf_karar_tarihi")
        if got != date:
            raise Problem(f"BTK {number} PDF karar tarihi {got}, beklenen {date}")
        return f"PDF tarihi {date}"

    # --- işletme kontrolleri ---

    async def senkron(self):
        out = await self.call("kaynak_durumu", {})
        archive = out.get("archive") or {}
        problems = []
        if not archive.get("ready") or not archive.get("complete"):
            problems.append("arşiv hazır/tam değil")
        notes = []
        if out.get("disabled_institutions"):  # bilerek kapatılmış olabilir: uyarı (kurum kontrolüyle aynı seviye)
            notes.append("kapalı kurum: " + ", ".join(out["disabled_institutions"]))
        gap = ((out.get("sync") or {}).get("archive_sync") or {}).get("gap_sync") or []
        now = datetime.now(UTC)
        stale = []
        for row in gap:
            last = row.get("last_activity")
            if row.get("pending_days") and last:
                age = now - datetime.fromisoformat(last)
                if age > timedelta(hours=12):
                    stale.append(f"{row['source']} {int(age.total_seconds() // 3600)} saattir ilerlemiyor")
        if problems:
            raise Problem("; ".join(problems + notes + stale))
        if stale or notes:
            raise Problem("; ".join(notes + (["senkron kuyruğu: " + "; ".join(stale)] if stale else [])), "uyari")
        waiting = sum(int(r.get("missing_estimate") or 0) for r in gap)
        return f"senkron ilerliyor, kuyrukta ~{waiting} karar"

    async def kullanim(self):
        path = self.data_dir / "tool-usage.sqlite"
        if not path.exists():
            return "kullanım kaydı yok"
        cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as con:
            rows = con.execute(
                "SELECT client, count(*), sum(outcome LIKE 'error%') FROM calls"
                " WHERE ts >= ? AND client != 'mve-nobetci' GROUP BY client",
                (cutoff,),
            ).fetchall()
        high = [f"{c or 'bilinmiyor'} {e}/{n}" for c, n, e in rows if n >= 20 and e / n > 0.10]
        total = sum(n for _, n, _ in rows)
        if high:
            raise Problem("son 24 saatte hata oranı %10'u geçen bağlayıcı: " + ", ".join(high), "uyari")
        return f"son 24 saatte {total} çağrı"

    async def resmi_gazete(self):
        from .resmi_gazete import ISTANBUL, STALE_AFTER_DAYS, RgStore

        cov = await asyncio.to_thread(RgStore(self.data_dir / "resmi-gazete.sqlite").coverage)
        if not cov["son"]:
            raise Problem("Resmî Gazete fihristi yok (mve-resmigazete.timer çalışıyor mu?)", "uyari")
        late = (datetime.now(ISTANBUL).date() - date.fromisoformat(cov["son"])).days
        if late > STALE_AFTER_DAYS:
            raise Problem(f"Resmî Gazete fihristi {late} gündür güncellenmedi (son {cov['son']})", "uyari")
        if cov.get("eksik_gun"):
            raise Problem(f"Resmî Gazete fihristinde {cov['eksik_gun']} gün alınamadı (yeniden deneniyor)", "uyari")
        return f"fihrist {cov['ilk']}..{cov['son']} ({cov['gun']} gün)"

    async def kalite(self):
        """Haftalık kalite nöbetçisinin (`kalite.py`) son raporu: sıralama gerilemesi var mı."""
        from .kalite import summary_for_nobetci

        seviye, ayrinti = await asyncio.to_thread(summary_for_nobetci, self.data_dir)
        if seviye != "ok":
            raise Problem(ayrinti, seviye)
        return ayrinti

    async def disk(self):
        free = shutil.disk_usage(self.data_dir).free / 1024**3
        if free < 5:
            raise Problem(f"diskte {free:.1f} GB boş kaldı")
        if free < 10:
            raise Problem(f"diskte {free:.1f} GB boş", "uyari")
        return f"{free:.0f} GB boş"

    async def servis(self):
        def get():
            with urllib.request.urlopen(self.health_url, timeout=15) as response:  # noqa: S310 - sabit yerel adres
                return response.status, response.read(2000).decode("utf-8", "replace")

        status, body = await asyncio.to_thread(get)
        if status != 200:
            raise Problem(f"/health {status}")
        return "çalışıyor"

    async def sertifika(self):
        def days_left(host: str, verify: bool) -> int:
            context = ssl.create_default_context()
            if not verify:  # yalnız bitiş tarihi okunur; BDDK zinciri ayrıca kurum kontrolünde doğrulanır
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            with socket.create_connection((host, 443), timeout=15) as sock:
                with context.wrap_socket(sock, server_hostname=host) as tls:
                    der = tls.getpeercert(binary_form=True)
            from cryptography import x509

            end = x509.load_der_x509_certificate(der).not_valid_after_utc
            return (end - datetime.now(UTC)).days

        notes, worst = [], "ok"
        hosts = [(self.public_host, True, 14)] if self.public_host else []
        hosts.append(("www.bddk.org.tr", False, 7))
        for host, verify, warn_days in hosts:
            try:
                left = await asyncio.to_thread(days_left, host, verify)
            except Exception as exc:  # noqa: BLE001
                notes.append(f"{host}: okunamadı ({type(exc).__name__})")
                worst = "uyari" if worst == "ok" else worst
                continue
            notes.append(f"{host}: {left} gün")
            if left < 3 and verify:
                worst = "hata"
            elif left < warn_days and worst == "ok":
                worst = "uyari"
        if worst != "ok":
            raise Problem("sertifika: " + "; ".join(notes), worst)
        return "; ".join(notes)

    async def all(self) -> dict[str, Any]:
        await self.run("arac_sayisi", self.arac_sayisi)
        await self.run("mevzuat_tbk", self.mevzuat)
        await self.run("arsiv_kunye", self.arsiv)
        await self.run("bedesten_getir", self.bedesten_getir)
        await self.run("bedesten_ara", self.bedesten_ara)
        await self.run("aym", self.aym)
        for kurum in KURUM_SORGU:
            await self.run(f"kurum_{kurum}", self.kurum(kurum))
        await self.run("btk_pdf_tarihi", self.btk_tarih)
        await self.run("senkron", self.senkron)
        await self.run("kullanim_hatalari", self.kullanim)
        await self.run("resmi_gazete", self.resmi_gazete)
        await self.run("kalite", self.kalite)
        await self.run("disk", self.disk)
        if self.health_url:
            await self.run("servis", self.servis)
        await self.run("sertifika", self.sertifika)
        return report(self.checks)


def _rows_madde(outline: Any) -> list:
    """mevzuat_outline yanıtındaki madde satırları (alan adı sürüme göre değişebilir)."""
    if isinstance(outline, dict):
        for key in ("candidates", "maddeler", "items"):
            if isinstance(outline.get(key), list):
                return outline[key]
    return []


def report(checks: list[dict[str, Any]]) -> dict[str, Any]:
    from . import __version__

    errors = [c["ad"] for c in checks if c["durum"] == "hata"]
    warnings = [c["ad"] for c in checks if c["durum"] == "uyari"]
    return {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "version": __version__,
        "ok": not errors,
        "ozet": f"{len(checks)} kontrol: {len(errors)} hata, {len(warnings)} uyarı",
        "hatalar": errors,
        "uyarilar": warnings,
        "checks": checks,
    }


def write_report(data_dir: Path, value: dict[str, Any]) -> Path:
    path = Path(data_dir) / REPORT_NAME
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return path


def summary_for_status(data_dir: Path) -> dict[str, Any] | None:
    """kaynak_durumu için kısa özet: son nöbetçi raporu (yoksa None)."""
    try:
        value = json.loads((Path(data_dir) / REPORT_NAME).read_text(encoding="utf-8"))
        problems = {c["ad"]: c["ayrinti"] for c in value.get("checks", []) if c.get("durum") != "ok"}
        return {"ts": value.get("ts"), "ok": value.get("ok"), "ozet": value.get("ozet"), **({"sorunlar": problems} if problems else {})}
    except Exception:  # noqa: BLE001 - bozuk/eksik rapor kaynak_durumu'nu düşürmesin
        return None


async def main() -> int:
    os.environ["MVE_USAGE_LOG"] = "off"  # nöbetçinin çağrıları kullanım istatistiğine karışmasın (mve.env ezemez)
    from urllib.parse import urlsplit

    from fastmcp import Client
    from mcp.types import Implementation

    from .config import DATA
    from .server import app

    async with Client(app, client_info=Implementation(name="mve-nobetci", version="1")) as client:
        value = await Nobetci(
            client,
            DATA,
            health_url=os.getenv("MVE_HEALTH_URL", "http://127.0.0.1:8766/health"),
            public_host=urlsplit(os.getenv("MVE_PUBLIC_URL", "")).hostname or "",
        ).all()
    path = write_report(DATA, value)
    print(value["ozet"], "→", path)
    for check in value["checks"]:
        if check["durum"] != "ok":
            print(f"  [{check['durum']}] {check['ad']}: {check['ayrinti']}")
    return 0 if value["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
