"""Haftalık kalite nöbetçisi: sabit "altın sorularla" arama kalitesinin gerilemesini yakalar (Ek 6, 16.11.2026).

Günlük nöbetçi (`nobetci.py`) araçların ÇALIŞTIĞINI yoklar; bu modül SIRALAMA KALİTESİNİ yoklar: her soru için
hedef kararın sırası `kalite-gecmisi.jsonl`a yazılır. Hedef, tabanda ilk-10'daysa ve şimdi ilk-10'dan düşmüşse ya da
kaybolmuşsa uyarı verilir. Sorular `kalite_sorulari.json` içindedir (`scripts/kalite_sorulari_uret.py` ölçüm setinden
üretir; hedefler mahkemenin kendi uyuşmazlık cümlesinden gelir, model puanı yoktur). Sorgu metinleri dosyada sabittir,
kullanım günlüğüne yazılmaz (`MVE_USAGE_LOG=off`). Yalnız yerel arşiv araçları + 5 mevzuat isteği çalışır; Bedesten'e
başka istek gitmez.

Çalıştırma (VPS, mve kullanıcısı): `python -m hukuki_mcp.kalite` (mve-kalite.timer haftada bir; her sürüm aktarımından
sonra bir kez elle). Çıktı: `/var/lib/mve/kalite.json` (son durum) ve `kalite-gecmisi.jsonl` (her koşu bir satır).
Çıkış kodu: gerileme varsa 1.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPORT_NAME = "kalite.json"
HISTORY_NAME = "kalite-gecmisi.jsonl"
QUESTIONS = Path(__file__).with_name("kalite_sorulari.json")
TOP = 10  # "ilk-10'da" eşiği
HATA_ESIGI = 5  # bu kadar soru birden düşerse (ya da künye/mevzuat sorusu bozulursa) hata; daha azı uyarı
STALE_DAYS = 10  # nöbetçi: rapor bundan eskiyse uyarı (haftalık zamanlayıcı çalışmıyor demektir)
QUESTION_TIMEOUT_S = 90


def load_questions(path: Path = QUESTIONS) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _rank(rows: list[dict], target: str) -> int | None:
    for i, row in enumerate(rows, 1):
        if row.get("id") == target or target in (row.get("ayni_kunye_ids") or []):
            return i
    return None


class Kalite:
    def __init__(self, client, data_dir: Path, questions: dict[str, Any] | None = None):
        self.client = client
        self.data_dir = Path(data_dir)
        self.questions = questions if questions is not None else load_questions()
        self.rows: list[dict[str, Any]] = []

    async def call(self, tool: str, args: dict) -> Any:
        result = await asyncio.wait_for(self.client.call_tool(tool, args), QUESTION_TIMEOUT_S)
        return json.loads(result.content[0].text)

    async def _soru(self, item: dict[str, Any]) -> dict[str, Any]:
        tur = item["tur"]
        started = time.monotonic()
        row: dict[str, Any] = {"ad": item["ad"], "tur": tur, "hedef": item["hedef"], "taban": item.get("taban")}
        try:
            if tur in ("kelime", "anlamsal", "karma"):
                args: dict[str, Any] = {"yontem": tur, "limit": 50, "page": 1}
                if tur != "anlamsal":
                    args["kelimeler"] = item["kelimeler"]
                if tur != "kelime":
                    args["soru"] = item["soru"]
                out = await self.call("arsiv_ara", args)
                row["sira"] = _rank(out.get("results", []), item["hedef"])
                if out.get("error"):
                    row["hata"] = str(out["error"])[:120]
            elif tur == "kunye":
                out = await self.call("ictihat_ara", {"kaynak": "yerel", "esas_no": item["esas_no"], "karar_no": item["karar_no"],
                                                      "sources": [item.get("source", "yargitay")], "limit": 10})
                durum = (out.get("kunye_durumu") or {}).get("durum")
                ids = (out.get("kunye_durumu") or {}).get("ids") or []
                row["durum"] = durum
                row["sira"] = _rank(out.get("results", []), item["hedef"])
                row["tamam"] = durum in ("eslesti", "eslesti_liste_eksik") and (item["hedef"] in ids or row["sira"] is not None)
            elif tur == "mevzuat":
                out = await self.call("mevzuat_ara", {"phrase": item["phrase"]})
                docs = out.get("documents") or []
                row["ilk"] = str(docs[0].get("mevzuat_no")) if docs else None
                row["tamam"] = row["ilk"] == str(item["hedef"])
            else:
                row["hata"] = f"bilinmeyen tür {tur}"
        except Exception as exc:  # noqa: BLE001 - tek sorunun çökmesi diğerlerini durdurmaz
            row["hata"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        row["ms"] = int((time.monotonic() - started) * 1000)
        return row

    @staticmethod
    def _durum(row: dict[str, Any]) -> str:
        """ok | dustu (tabanda ilk-10'daydı, şimdi değil) | bozuk (künye/mevzuat tutmadı) | hata (araç çağrısı)."""
        if row.get("hata"):
            return "hata"
        if row["tur"] in ("kunye", "mevzuat"):
            return "ok" if row.get("tamam") else "bozuk"
        taban = row.get("taban")
        if taban is not None and taban <= TOP and (row.get("sira") is None or row["sira"] > TOP):
            return "dustu"
        return "ok"

    async def run(self) -> dict[str, Any]:
        for item in self.questions["sorular"]:
            self.rows.append(await self._soru(item))
        for row in self.rows:
            row["durum"] = self._durum(row)
        return report(self.rows, self.questions.get("surum_taban"))


def report(rows: list[dict[str, Any]], taban_surum: str | None = None) -> dict[str, Any]:
    from . import __version__

    dustu = [r["ad"] for r in rows if r["durum"] == "dustu"]
    bozuk = [r["ad"] for r in rows if r["durum"] == "bozuk"]
    hata = [r["ad"] for r in rows if r["durum"] == "hata"]
    severe = len(dustu) >= HATA_ESIGI or bool(bozuk)  # künye/mevzuat sorusu bozulduysa tek başına hata
    ranked = [r for r in rows if r["tur"] in ("kelime", "anlamsal", "karma")]
    by_tur = {}
    for tur in ("kelime", "anlamsal", "karma"):
        part = [r for r in ranked if r["tur"] == tur]
        by_tur[tur] = {"soru": len(part), "ilk10": sum(1 for r in part if (r.get("sira") or 999) <= TOP)}
    seviye = "hata" if severe else ("uyari" if dustu else "ok")
    return {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "version": __version__,
        "taban_surum": taban_surum,
        "seviye": seviye,
        "ok": seviye == "ok",
        "ozet": f"{len(rows)} soru: {len(dustu)} düştü, {len(bozuk)} bozuk (künye/mevzuat), {len(hata)} çağrı hatası",
        "dusenler": dustu,
        "bozuklar": bozuk,
        "hatalar": hata,
        "ilk10": by_tur,
        "sorular": rows,
    }


def write_report(data_dir: Path, value: dict[str, Any]) -> Path:
    data_dir = Path(data_dir)
    path = data_dir / REPORT_NAME
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    line = {"ts": value["ts"], "version": value["version"], "seviye": value["seviye"], "ilk10": value["ilk10"],
            "sira": {r["ad"]: r.get("sira") for r in value["sorular"] if "sira" in r}}
    with (data_dir / HISTORY_NAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, ensure_ascii=False) + "\n")
    return path


def summary_for_nobetci(data_dir: Path, now: datetime | None = None) -> tuple[str, str]:
    """Günlük nöbetçi için son kalite raporunun durumu: (seviye ok|uyari|hata, ayrıntı)."""
    path = Path(data_dir) / REPORT_NAME
    if not path.exists():
        return "ok", "kalite koşusu henüz yapılmadı"
    value = json.loads(path.read_text(encoding="utf-8"))
    age = ((now or datetime.now(UTC)) - datetime.fromisoformat(value["ts"])).days
    if value.get("seviye") == "hata":
        return "hata", f"kalite gerilemesi ({value['ozet']}): " + ", ".join(value.get("dusenler", []) + value.get("bozuklar", []))[:300]
    if value.get("seviye") == "uyari":
        return "uyari", f"kalite uyarısı ({value['ozet']}): " + ", ".join(value.get("dusenler", []) + value.get("bozuklar", []))[:300]
    if age > STALE_DAYS:
        return "uyari", f"kalite raporu {age} günlük (haftalık zamanlayıcı çalışmıyor olabilir)"
    return "ok", f"{value['ozet']} (sürüm {value.get('version')})"


async def main() -> int:
    os.environ["MVE_USAGE_LOG"] = "off"  # sabit sorular kullanım istatistiğine karışmasın
    from fastmcp import Client
    from mcp.types import Implementation

    from .config import DATA
    from .server import app

    async with Client(app, client_info=Implementation(name="mve-kalite", version="1")) as client:
        value = await Kalite(client, DATA).run()
    path = write_report(DATA, value)
    print(value["ozet"], "->", path)
    for r in value["sorular"]:
        if r["durum"] != "ok":
            print(f"  [{r['durum']}] {r['ad']}: sıra {r.get('sira')} (taban {r.get('taban')}) {r.get('hata') or r.get('durum') or ''}")
    return 0 if value["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
