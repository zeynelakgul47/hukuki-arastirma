"""Canlı arama, arka plan senkronundan önce gelsin.

Bedesten kotası IP başınadır (~10 istek/30 sn) ve sunucu ile senkron ayrı süreçlerdir:
her birinin kovası kendi belleğindedir, biri 429 alınca diğeri bilmez. Sunucu her Bedesten
isteğinde ortak bir işaret dosyasının mtime'ını yeniler; senkron, işaret tazeyken istek atmaz.
İşaret yalnız bir öncelik ipucudur: yazılamaz/okunamazsa sessiz geçilir, arama asla bozulmaz.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

from .config import DATA

STAMP_NAME = "bedesten-live.stamp"
POLL_S = 5.0


def quiet_seconds() -> float:
    """Canlı işaretten sonra senkronun bekleyeceği süre (MVE_LIVE_PRIORITY_S; 0 = kapalı)."""
    try:
        return max(0.0, float(os.getenv("MVE_LIVE_PRIORITY_S", "90")))
    except ValueError:
        return 90.0


def stamp_path(data_dir: Path | None = None) -> Path:
    return (data_dir or DATA) / STAMP_NAME


def mark_live(data_dir: Path | None = None) -> None:
    """Sunucu: "şu an canlı Bedesten isteği var" işaretini yenile."""
    path = stamp_path(data_dir)
    try:
        if quiet_seconds() <= 0:
            return
        try:
            os.utime(path, None)
        except FileNotFoundError:
            path.touch()
    except OSError:
        pass


def seconds_since_live(data_dir: Path | None = None, *, now: float | None = None) -> float | None:
    """Son canlı işaretten bu yana geçen saniye; işaret yoksa/okunamazsa None."""
    try:
        mtime = stamp_path(data_dir).stat().st_mtime
    except OSError:
        return None
    return max(0.0, (time.time() if now is None else now) - mtime)


async def wait_live_quiet(
    data_dir: Path | None = None,
    *,
    max_wait_s: float = 300.0,
    sleep=asyncio.sleep,
    clock=time.time,
) -> float:
    """Senkron: canlı işaret bayatlayana kadar bekle. Beklenen toplam saniyeyi döndürür.

    `max_wait_s` sınırı, sürekli kullanılan bir sunucuda senkronun sonsuza dek aç kalmamasını
    sağlar: sınırda bekleme biter ve istek atılır (kullanıcı yoğunken bile ilerleme sürer).
    """
    quiet = quiet_seconds()
    if quiet <= 0:
        return 0.0
    waited = 0.0
    while waited < max_wait_s:
        age = seconds_since_live(data_dir, now=clock())
        if age is None or age >= quiet:
            break
        step = min(POLL_S, quiet - age, max_wait_s - waited)
        await sleep(step)
        waited += step
    return waited


def day_spacing_s(now=None) -> float:
    """Gündüz (İstanbul saati, MVE_SYNC_DAY_HOURS vars. "8-20") senkronun iki Bedesten isteği arasındaki en az süre.

    Kota ~10 istek/30 sn; senkron gece 3,5 sn aralıkla (~8,6/30 sn) neredeyse tamamını kullanır, gündüz canlı arama
    işaret tazelenmeden önceki kota boşluğunda 429 alıp 10-15 sn bekliyordu (26.10.2026: haftada 22 canlı 429).
    Gündüz MVE_SYNC_DAY_SPACING_S (vars. 6 sn ≈ 5/30 sn) canlıya ~5 istek payı bırakır; 0 = kapalı.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        spacing = max(0.0, float(os.getenv("MVE_SYNC_DAY_SPACING_S", "6")))
    except ValueError:
        spacing = 6.0
    try:
        first, last = (int(part) for part in os.getenv("MVE_SYNC_DAY_HOURS", "8-20").split("-", 1))
    except ValueError:
        first, last = 8, 20
    local = now or datetime.now(ZoneInfo("Europe/Istanbul"))
    return spacing if spacing and first <= local.hour < last else 0.0
