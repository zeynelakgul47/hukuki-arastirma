"""Compatibility entrypoint backed by the persistent archive index."""

from .config import archive_data
from .index import SOURCES, ArchiveIndex


def arsiv_kok():
    return archive_data()


def ara(kelimeler, *, daire="", source="yargitay", limit=15):
    if source not in (*SOURCES, "all", "*"):
        raise ValueError("Bilinmeyen kaynak.")
    if not kelimeler or any(not k.strip() or '"' in k for k in kelimeler):
        raise ValueError("Geçersiz kelime listesi.")
    return ArchiveIndex().search(
        " AND ".join('"' + k + '"' for k in kelimeler),
        sources=None if source in ("all", "*") else [source],
        court=daire,
        limit=limit,
    )
