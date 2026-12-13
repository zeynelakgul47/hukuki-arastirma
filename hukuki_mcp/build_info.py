"""Deterministic release metadata for the running MVE package."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Mapping


_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_RELEASE = re.compile(r"[A-Za-z0-9._-]+\Z")


def build_hash_from_file_hashes(file_hashes: Mapping[str, str]) -> str:
    """Hash a canonical, timestamp-free map of packaged file digests."""
    normalized = {}
    for name, digest in file_hashes.items():
        if not isinstance(name, str) or not name or "\\" in name or name.startswith("/"):
            raise ValueError("Invalid package file name.")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ValueError("Invalid package file digest.")
        normalized[name] = digest
    canonical = json.dumps(
        normalized, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("ascii")
    return hashlib.sha256(canonical).hexdigest()


def _empty(status: str, error: str | None = None) -> dict:
    return {
        "application_version": None,
        "release_id": None,
        "build_hash": None,
        "deployed_at": None,
        "metadata_status": status,
        "metadata_error": error,
        "integrity_verified_at": None,
        "integrity_note": "Çalışan dosyalar bu durum sorgusunda yeniden hash'lenmez.",
    }


def load_release_build_info(manifest_path: Path) -> dict:
    """Read one packaged manifest once; never treat it as a file-integrity check."""
    path = Path(manifest_path)
    if not path.is_file():
        return _empty("missing")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        version = manifest["version"]
        release = manifest["release"]
        files = manifest["files"]
        build_hash = manifest["build_hash"]
        if (
            not isinstance(version, str)
            or not version
            or not isinstance(release, str)
            or not _RELEASE.fullmatch(release)
            or not isinstance(files, dict)
            or not isinstance(build_hash, str)
            or not _SHA256.fullmatch(build_hash)
            or build_hash != build_hash_from_file_hashes(files)
        ):
            return _empty("invalid", "release_manifest_invalid")
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return _empty("invalid", "release_manifest_invalid")
    return {
        "application_version": version,
        "release_id": release,
        "build_hash": build_hash,
        "deployed_at": None,
        "metadata_status": "valid",
        "metadata_error": None,
        "integrity_verified_at": None,
        "integrity_note": "Manifest yalnız paketleme sırasında hesaplanan içerik özetidir; çalışan dosyalar yeniden hash'lenmedi.",
    }
