import hashlib
import importlib.util
import json
import tarfile
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP

from hukuki_mcp.build_info import build_hash_from_file_hashes, load_release_build_info
from hukuki_mcp.cache import IctihatCache
from hukuki_mcp.tools_v2 import register
from hukuki_mcp import __version__


ROOT = Path(__file__).resolve().parents[1]


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def manifest(file_hashes, *, release="0.4.0-test", version="0.4.0", build_hash=None):
    return {
        "release": release,
        "version": version,
        "files": file_hashes,
        "build_hash": build_hash or build_hash_from_file_hashes(file_hashes),
    }


def write_manifest(tmp_path, value):
    path = tmp_path / "release-manifest.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_build_hash_is_deterministic_and_excludes_release_timestamp():
    files = {"hukuki_mcp/a.py": digest(b"a"), "deploy/a.sh": digest(b"b")}
    same_content_different_order = dict(reversed(list(files.items())))
    assert build_hash_from_file_hashes(files) == build_hash_from_file_hashes(
        same_content_different_order
    )
    assert manifest(files, release="0.4.0-20260906T000000Z")["build_hash"] == manifest(
        files, release="0.4.0-20260907T000000Z"
    )["build_hash"]
    changed = {**files, "hukuki_mcp/a.py": digest(b"changed")}
    assert build_hash_from_file_hashes(files) != build_hash_from_file_hashes(changed)


def test_build_info_reads_valid_manifest_without_claiming_runtime_integrity(tmp_path):
    files = {"hukuki_mcp/a.py": digest(b"a")}
    info = load_release_build_info(write_manifest(tmp_path, manifest(files)))
    assert info == {
        "application_version": "0.4.0",
        "release_id": "0.4.0-test",
        "build_hash": build_hash_from_file_hashes(files),
        "deployed_at": None,
        "metadata_status": "valid",
        "metadata_error": None,
        "integrity_verified_at": None,
        "integrity_note": "Manifest yalnız paketleme sırasında hesaplanan içerik özetidir; çalışan dosyalar yeniden hash'lenmedi.",
    }


@pytest.mark.parametrize(
    "value,status",
    [
        (None, "missing"),
        ({"release": "0.4.0-test", "version": "0.4.0", "files": {}, "build_hash": "0" * 64}, "invalid"),
    ],
)
def test_missing_or_invalid_metadata_never_invents_identity(tmp_path, value, status):
    path = tmp_path / "release-manifest.json"
    if value is not None:
        path.write_text(json.dumps(value), encoding="utf-8")
    info = load_release_build_info(path)
    assert info["metadata_status"] == status
    assert info["application_version"] is None
    assert info["release_id"] is None
    assert info["build_hash"] is None
    assert info["deployed_at"] is None


class EmptyIndex:
    def status(self):
        return {"ready": False, "complete": False}

    def get(self, identity):
        return None

    def search(self, *args, **kwargs):
        return {"results": [], "coverage": {"complete": False}}


class Live:
    states = {}


@pytest.mark.asyncio
async def test_kaynak_durumu_preserves_existing_fields_when_metadata_is_missing(tmp_path):
    app = FastMCP("test")
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), Live())
    async with Client(app) as client:
        status = (await client.call_tool("kaynak_durumu", {})).data
    assert {
        "archive",
        "guide",
        "institutions",
        "disabled_institutions",
        "tool_count",
        "live_checks_this_process",
        "last_installation_probe",
        "configuration",
        "semantic",
        "note",
        "build",
    } <= set(status)
    assert status["guide"]["version"] == __version__
    assert status["build"]["metadata_status"] == "missing"


@pytest.mark.asyncio
async def test_kaynak_durumu_exposes_valid_build_metadata(tmp_path, monkeypatch):
    files = {"hukuki_mcp/a.py": digest(b"a")}
    write_manifest(tmp_path, manifest(files))
    monkeypatch.setattr("hukuki_mcp.tools_v2.ROOT", tmp_path)
    app = FastMCP("test")
    register(app, IctihatCache(tmp_path / "cache.sqlite"), EmptyIndex(), Live())
    async with Client(app) as client:
        status = (await client.call_tool("kaynak_durumu", {})).data
    assert status["build"]["application_version"] == "0.4.0"
    assert status["build"]["release_id"] == "0.4.0-test"
    assert status["build"]["build_hash"] == build_hash_from_file_hashes(files)
    assert status["build"]["deployed_at"] is None
    assert status["build"]["metadata_status"] == "valid"


def test_package_manifest_contains_valid_build_identity(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "package_release_test", ROOT / "scripts" / "package_release.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    archive = module.build(root=ROOT, output=tmp_path)
    with tarfile.open(archive, "r:gz") as bundle:
        value = json.load(bundle.extractfile("release-manifest.json"))
    assert value["version"] == __version__
    assert value["build_hash"] == build_hash_from_file_hashes(value["files"])
    assert "release-manifest.json" not in value["files"]
