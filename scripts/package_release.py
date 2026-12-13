"""Build a small reproducible application artifact; never include local data or secrets."""

import hashlib
import io
import json
import re
import tarfile
from datetime import UTC, datetime
from pathlib import Path

from hukuki_mcp.build_info import build_hash_from_file_hashes

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = {
    ".git",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    "data",
    "node_modules",
    ".codex",
    "baglantilar",
}


# Yalnız yerelde (Windows OCR) çalışan HMGS veri hattı: sunucuya gitmez.
LOCAL_ONLY = {
    ("scripts", "build_hmgs_bank.py"),
    ("scripts", "hmgs_ocr.py"),
    ("scripts", "hmgs_ocr.ps1"),
    ("tests", "test_hmgs_parser.py"),
}


def release_files(root=ROOT):
    files = []
    for directory in ("hukuki_mcp", "vendor", "deploy", "scripts", "tests"):
        for path in (root / directory).rglob("*"):
            relative = path.relative_to(root)
            if relative.parts[:2] in LOCAL_ONLY or relative.parts[:3] == ("tests", "fixtures", "hmgs"):
                continue
            if (
                not path.is_file()
                or path.is_symlink()
                or FORBIDDEN.intersection(relative.parts)
            ):
                continue
            if path.name.startswith(".env") or path.suffix in (
                ".pyc",
                ".sqlite",
                ".db",
                ".log",
                ".enc",
            ):
                continue
            if path.suffix.lower() == ".pem":
                # Yalnız herkese açık CA sertifikaları (BDDK ara sertifikası); özel anahtar asla.
                if relative.parts[:2] == ("hukuki_mcp", "certs") and b"PRIVATE KEY" not in path.read_bytes():
                    files.append(path)
                continue
            if path.suffix.lower() in (
                ".py",
                ".md",
                ".txt",
                ".toml",
                ".json",
                ".sh",
                ".service",
                ".timer",
                ".template",
            ) or path.name in ("LICENSE", "NOTICE"):
                files.append(path)
    for name in (
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        ".env.example",
        "LICENSE",
        "NOTICE",
        "README.md",
        "YEREL-KULLANIM.md",
        "YEREL-ESITLE.cmd",
        "REMOTE-KULLANIM.md",
        "TEST-VE-KAYNAK-RAPORU.md",
        "GELISTIRME-03.md",
        "VPS-KURULUM.md",
        "VPS-DEGERLENDIRMESI.md",
        "GELISTIRME-NOTLARI.md",
        "VPS-HAZIRLIK-KAPSAMI.md",
        "GUNCELLEME-PLANI.md",
    ):
        if (root / name).is_file():
            files.append(root / name)
    return sorted(files)


def build(root=ROOT, output=None):
    version = re.search(
        r'^version = "([^"]+)"', (root / "pyproject.toml").read_text(), re.MULTILINE
    )[1]
    identifier = version + "-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    output = output or root / "dist"
    output.mkdir(parents=True, exist_ok=True)
    archive = output / ("mve-" + identifier + ".tar.gz")
    payloads = {
        p.relative_to(root).as_posix(): p.read_bytes() for p in release_files(root)
    }
    for name, value in payloads.items():
        if re.search(rb"(?:tvly-|sk-(?:proj-)?|BSA)[A-Za-z0-9_-]{20,}", value):
            raise ValueError(
                "Possible embedded API credential; package blocked: " + name
            )
    # Bootstrap scripts must be LF even when packaged on Windows.
    payloads = {
        name: value.replace(b"\r\n", b"\n") if name.startswith("deploy/") else value
        for name, value in payloads.items()
    }
    file_hashes = {
        name: hashlib.sha256(value).hexdigest() for name, value in payloads.items()
    }
    manifest = {
        "release": identifier,
        "version": version,
        "archive_schema": 1,
        "build_hash": build_hash_from_file_hashes(file_hashes),
        "build_hash_scope": "SHA-256 of canonical sorted path-to-SHA-256 map for every packaged file, excluding this manifest and the compressed archive.",
        "files": file_hashes,
    }
    payloads["release-manifest.json"] = json.dumps(manifest, indent=2).encode()
    with tarfile.open(archive, "w:gz") as bundle:
        for name, value in payloads.items():
            info = tarfile.TarInfo(name)
            info.size = len(value)
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            bundle.addfile(info, io.BytesIO(value))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(
        digest + "  " + archive.name + "\n"
    )
    print(
        json.dumps(
            {
                "archive": str(archive),
                "bytes": archive.stat().st_size,
                "sha256": digest,
                "files": len(payloads),
            },
            indent=2,
        )
    )
    return archive


if __name__ == "__main__":
    build()
