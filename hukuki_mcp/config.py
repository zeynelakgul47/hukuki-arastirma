"""Portable paths; importing configuration never contacts an external service."""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env", override=False)
DATA = Path(os.getenv("HUKUKI_DATA_DIR", str(ROOT / "data"))).expanduser().resolve()
ARCHIVE = (
    Path(os.getenv("HUKUKI_ARSIV_DIR", str(ROOT.parent / "turk-ictihat-korpusu")))
    .expanduser()
    .resolve()
)
INDEX = DATA / "arsiv-index.sqlite"
CACHE_PATH = DATA / "ictihat.sqlite"


def archive_data() -> Path:
    root = ARCHIVE / "data" if (ARCHIVE / "data").is_dir() else ARCHIVE
    if not any(root.glob("*/*.parquet")):
        raise FileNotFoundError(
            f"Arşiv bulunamadı: {root}. HUKUKI_ARSIV_DIR ayarını kontrol edin."
        )
    return root
