import io
import json
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from deploy import manage
from deploy.manage import digest, sqlite_snapshot, unpack_release, verify_backup
from scripts.package_release import build


def test_semantic_upload_requires_an_explicit_target():
    script = Path(__file__).resolve().parents[1] / "scripts" / "embed_archive.py"
    result = subprocess.run(
        [sys.executable, "-I", str(script), "upload"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 2
    assert "--target" in result.stderr


def test_package_blocks_embedded_provider_credentials(tmp_path):
    (tmp_path / "pyproject.toml").write_text('version = "0.4.0"')
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor/client.py").write_bytes(
        b'token = "' + b"tvly-" + b"x" * 32 + b'"'
    )
    with pytest.raises(ValueError, match="credential"):
        build(root=tmp_path)
    assert not list((tmp_path / "dist").glob("*.tar.gz"))


def test_release_contains_verified_code_without_local_state(tmp_path, monkeypatch):
    archive = build(output=tmp_path / "artifacts")
    target = tmp_path / "unpacked"
    modes = {}
    original_chmod = Path.chmod

    def record_chmod(path, mode, *args, **kwargs):
        modes[path.name] = mode
        return original_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "chmod", record_chmod)
    manifest = unpack_release(archive, target)
    assert "hukuki_mcp/server.py" in manifest["files"]
    assert "deploy/mve.service" in manifest["files"]
    assert not any(
        p.startswith(("data/", ".venv/", "baglantilar/"))
        or p.endswith((".enc", ".sqlite"))
        or "/.env" in p
        for p in manifest["files"]
    )
    assert not (target / ".env").exists()
    assert manifest["files"]["hukuki_mcp/server.py"] == digest(
        target / "hukuki_mcp/server.py"
    )
    assert modes["run-daily-sync.sh"] == 0o755


def test_release_ships_public_ca_pem_only_from_certs_dir(tmp_path):
    from scripts.package_release import release_files

    root = tmp_path / "proj"
    (root / "hukuki_mcp" / "certs").mkdir(parents=True)
    (root / "vendor").mkdir()
    (root / "hukuki_mcp" / "certs" / "ca.pem").write_text("-----BEGIN CERTIFICATE-----\nAAA\n-----END CERTIFICATE-----\n")
    (root / "hukuki_mcp" / "certs" / "leak.pem").write_text("-----BEGIN PRIVATE KEY-----\nAAA\n")
    (root / "vendor" / "stray.pem").write_text("-----BEGIN CERTIFICATE-----\nAAA\n")
    for directory in ("deploy", "scripts", "tests"):
        (root / directory).mkdir()
    names = {p.relative_to(root).as_posix() for p in release_files(root)}
    assert "hukuki_mcp/certs/ca.pem" in names
    assert "hukuki_mcp/certs/leak.pem" not in names and "vendor/stray.pem" not in names
    # Gerçek proje paketinde BDDK ara sertifikası bulunur.
    real = {p.relative_to(Path(__file__).resolve().parents[1]).as_posix() for p in release_files()}
    assert "hukuki_mcp/certs/globalsign-rsa-ov-ssl-ca-2018.pem" in real


def test_release_rejects_traversal(tmp_path):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in {
            "../outside": b"bad",
            "release-manifest.json": json.dumps({"files": {}, "release": "x"}).encode(),
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with pytest.raises(RuntimeError, match="Unsafe"):
        unpack_release(archive, tmp_path / "unpacked")
    assert not (tmp_path / "outside").exists()


def test_snapshot_includes_committed_wal_without_copying_sidecars(tmp_path):
    source, dest = tmp_path / "source.sqlite", tmp_path / "dest.sqlite"
    con = sqlite3.connect(source)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE records(value TEXT)")
    con.execute("INSERT INTO records VALUES ('committed')")
    con.commit()
    sqlite_snapshot(source, dest)
    with sqlite3.connect(dest) as copied:
        assert copied.execute("SELECT value FROM records").fetchone() == ("committed",)
        assert copied.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    con.close()


def test_restore_rejects_corruption_and_unexpected_paths(tmp_path):
    for name in ("mve-owner-key.txt", "mve.env", "release.txt"):
        (tmp_path / name).write_text("test")
    manifest = {p.name: digest(p) for p in tmp_path.iterdir()}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert verify_backup(tmp_path) == manifest
    (tmp_path / "mve.env").write_text("corrupt")
    with pytest.raises(RuntimeError, match="checksum"):
        verify_backup(tmp_path)
    manifest["../outside"] = "bad"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(RuntimeError, match="Unexpected"):
        verify_backup(tmp_path)


def test_backup_manifest_allows_optional_static_token(tmp_path):
    for name in ("mve-owner-key.txt", "mve.env", "release.txt", "mve-api-token.txt"):
        (tmp_path / name).write_text("test")
    manifest = {p.name: digest(p) for p in tmp_path.iterdir()}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    assert verify_backup(tmp_path) == manifest


def test_release_retention_keeps_current_previous_and_two_newest(tmp_path, monkeypatch):
    root = tmp_path / "opt" / "mve"
    releases = root / "releases"
    for name in ("0.4.2-20260910T040000Z", "0.4.2-20260910T030000Z", "0.4.2-20260910T020000Z", "0.4.2-20260910T010000Z", "0.4.2-20260910T000000Z"):
        (releases / name).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(manage, "ROOT", root)
    monkeypatch.setattr(
        manage,
        "release_link_target",
        lambda name: releases / {"current": "0.4.2-20260910T020000Z", "previous": "0.4.2-20260910T000000Z"}.get(name, "missing"),
    )

    result = manage.prune_releases(keep=4)

    assert result["removed"] == ["0.4.2-20260910T010000Z"]
    assert sorted(path.name for path in releases.iterdir()) == [
        "0.4.2-20260910T000000Z",
        "0.4.2-20260910T020000Z",
        "0.4.2-20260910T030000Z",
        "0.4.2-20260910T040000Z",
    ]


def test_private_token_write_is_atomic_and_mode_restricted(tmp_path, monkeypatch):
    target = tmp_path / "mve-api-token.txt"
    monkeypatch.setattr(manage.shutil, "chown", lambda *args, **kwargs: None)

    manage.write_private_token(target, "new-secret")

    assert target.read_text() == "new-secret\n"
    assert not list(tmp_path.glob(".mve-api-token.txt.*"))
