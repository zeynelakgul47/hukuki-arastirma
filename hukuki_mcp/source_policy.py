"""Explicit source switches; unavailable integrations remain in vendor for later work."""

import os

DISABLED_DEFAULTS: dict[str, str] = {}  # varsayılan: hiçbir kurum kapalı değil (MVE_DISABLED_SOURCES boş = hepsi açık)
INSTITUTION_NAMES = {
    "gib",
    "rekabet",
    "kvkk",
    "bddk",
    "kdk",
    "btk",
    "sigorta_tahkim",
    "sayistay",
    "uyusmazlik",
}


RETIRED_NAMES = frozenset({"kik"})  # kaldırılmış kurumlar: eski ayar satırı servisi açılmaz kılmasın


def disabled_sources():
    configured = os.getenv("MVE_DISABLED_SOURCES", ",".join(DISABLED_DEFAULTS))
    names = {name.strip() for name in configured.split(",") if name.strip()} - RETIRED_NAMES
    unknown = names - INSTITUTION_NAMES
    if unknown:
        raise ValueError(
            "Bilinmeyen MVE_DISABLED_SOURCES: " + ",".join(sorted(unknown))
        )
    return {
        name: DISABLED_DEFAULTS.get(name, "Yönetici tarafından kapatıldı.")
        for name in sorted(names)
    }


def disabled_result(name):
    return {
        "kurum": name,
        "error": "source_disabled",
        "checked_live": False,
        "reason": disabled_sources()[name],
        "results": [],
        "note": "Bu kaynak bu sürümde kapalıdır; canlı istek gönderilmedi.",
    }
