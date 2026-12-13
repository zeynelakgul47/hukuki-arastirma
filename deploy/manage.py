#!/usr/bin/env python3
"""Small, dependency-free VPS operations. Run privileged actions with sudo."""

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path("/opt/mve")
BACKUPS = Path("/var/backups/mve")
DATABASES = ("ictihat.sqlite", "canli-ek-index.sqlite", "tool-usage.sqlite")
# Bu yedekten önceki yedeklerde olmayabilir: geri yüklemede yoksa canlıdaki dosya korunur (silinmez).
OPTIONAL_STATE = ("tool-usage.sqlite", "mve-api-token.txt")
STATE_SECRETS = ("mve-owner-key.txt", "oauth-clients.enc", "mve-api-token.txt")
DEFAULT_RELEASE_KEEP = 4


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def load_environment():
    config = Path("/etc/mve/mve.env")
    if config.exists():
        for line in config.read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def data_dir():
    return Path(os.environ.get("HUKUKI_DATA_DIR", "/var/lib/mve")).resolve()


def positive_setting(name, default, *, minimum=1, maximum=100):
    """Read a bounded positive integer from the service environment."""
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as error:
        raise RuntimeError(f"{name} must be an integer.") from error
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}.")
    return value


def index_info(path):
    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    ) as con:
        version = con.execute(
            "SELECT value FROM settings WHERE key='schema_version'"
        ).fetchone()
        imported, expected, unfinished = con.execute(
            "SELECT sum(imported),sum(expected),sum(1-complete) FROM imports"
        ).fetchone()
        if version != ("1",) or not imported or imported != expected or unfinished:
            raise RuntimeError(
                "Archive index incomplete or schema incompatible; deployment stopped."
            )
        return {
            "indexed": imported,
            "schema": version[0],
            "bytes": Path(path).stat().st_size,
        }


def preflight():
    data = data_dir()
    info = index_info(data / "arsiv-index.sqlite")
    key = Path(os.environ.get("MVE_OWNER_KEY_FILE", str(data / "mve-owner-key.txt")))
    if len(key.read_text().strip()) < 24:
        raise RuntimeError("Owner key missing or too short.")
    if not os.environ.get("MVE_PUBLIC_URL", "").startswith("https://"):
        raise RuntimeError("MVE_PUBLIC_URL must be the public HTTPS origin.")
    if shutil.disk_usage(data).free < 2 * 1024**3:
        raise RuntimeError("Less than 2 GiB free; reclaim/expand disk before starting.")
    print(json.dumps({"preflight": "ok", **info}))


def require_root():
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise RuntimeError("Run this VPS command with sudo on Ubuntu.")


def command(*args):
    subprocess.run(list(args), check=True)


def health():
    for _ in range(60):
        try:
            with urllib.request.urlopen(
                "http://127.0.0.1:8766/health", timeout=2
            ) as response:
                if json.load(response).get("service") == "MVE":
                    return
        except (OSError, ValueError):
            pass
        time.sleep(1)
    raise RuntimeError("MVE startup health check failed.")


def sqlite_snapshot(source, target):
    with (
        closing(
            sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True)
        ) as src,
        closing(sqlite3.connect(target)) as dst,
    ):
        src.backup(dst, pages=4096, sleep=0.05)
        dst.execute("PRAGMA journal_mode=DELETE")


def backup():
    require_root()
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = BACKUPS / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    folder.mkdir(mode=0o700)
    source = data_dir()
    size = sum((source / n).stat().st_size for n in DATABASES if (source / n).exists())
    if shutil.disk_usage(BACKUPS).free < 2 * size + 1024**3:
        raise RuntimeError("Insufficient space for small-state backup.")
    for name in DATABASES:
        if (source / name).exists():
            sqlite_snapshot(source / name, folder / name)
    # Copy the key with the encrypted state so disaster recovery remains possible.
    for name in STATE_SECRETS:
        if (source / name).exists():
            shutil.copy2(source / name, folder / name)
            (folder / name).chmod(0o600)
    shutil.copy2("/etc/mve/mve.env", folder / "mve.env")
    (folder / "mve.env").chmod(0o600)
    (folder / "release.txt").write_text(str((ROOT / "current").resolve()))
    (folder / "manifest.json").write_text(
        json.dumps(
            {p.name: digest(p) for p in folder.iterdir() if p.is_file()}, indent=2
        )
    )
    print("Backup:", folder)
    # Bound local retention; these are only our timestamped backup directories.
    complete = sorted(
        p
        for p in BACKUPS.iterdir()
        if p.is_dir()
        and re.fullmatch(r"\d{8}T\d{12}Z", p.name)
        and (p / "manifest.json").exists()
    )
    for old in complete[:-7]:
        shutil.rmtree(old)
    return folder


def release_targets():
    releases = ROOT / "releases"
    if not releases.is_dir():
        return []
    return sorted(
        (
            path
            for path in releases.iterdir()
            if path.is_dir()
            and not path.is_symlink()
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", path.name)
        ),
        key=lambda path: path.name,
        reverse=True,
    )


def release_link_target(name):
    link = ROOT / name
    if not link.is_symlink():
        return None
    try:
        target = link.resolve(strict=True)
    except FileNotFoundError:
        return None
    return target if target.parent == ROOT / "releases" else None


def prune_releases(keep=None):
    """Keep current/previous plus the newest complete releases; never follow links."""
    keep = positive_setting("MVE_RELEASE_KEEP", DEFAULT_RELEASE_KEEP) if keep is None else keep
    if keep < 2:
        raise RuntimeError("At least two releases must be retained for rollback.")
    targets = release_targets()
    protected = {
        target
        for target in (release_link_target("current"), release_link_target("previous"))
        if target
    }
    retained = set(protected)
    for target in targets:
        if len(retained) >= keep:
            break
        retained.add(target)
    removed = []
    for target in targets:
        if target not in retained:
            shutil.rmtree(target)
            removed.append(target.name)
    return {
        "keep": keep,
        "retained": sorted(item.name for item in retained),
        "removed": removed,
    }


def write_private_token(path, token):
    """Atomically write a service-owned token without exposing it in logs."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + "." + secrets.token_hex(8))
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(token + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        shutil.chown(temporary, user="mve", group="mve")
        temporary.chmod(0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def rotate_static_token():
    """Replace the optional non-OAuth bearer token after preserving small state."""
    require_root()
    token_path = Path(
        os.environ.get("MVE_STATIC_TOKEN_FILE", str(data_dir() / "mve-api-token.txt"))
    ).resolve()
    if token_path.parent != data_dir():
        raise RuntimeError("MVE_STATIC_TOKEN_FILE must be directly inside the data directory.")
    previous = token_path.read_text(encoding="utf-8") if token_path.exists() else None
    backup()
    write_private_token(token_path, secrets.token_urlsafe(32))
    try:
        command("systemctl", "restart", "mve.service")
        health()
    except Exception:
        if previous is None:
            token_path.unlink(missing_ok=True)
        else:
            write_private_token(token_path, previous.strip())
        command("systemctl", "restart", "mve.service")
        raise
    print("Static token rotated. Read it only in a private SSH terminal:")
    print("sudo cat " + str(token_path))


def unpack_release(archive, target):
    """Reject links, traversal, duplicates and unexpected files before activation."""
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        names = [m.name for m in members]
        if len(names) != len(set(names)) or "release-manifest.json" not in names:
            raise RuntimeError("Invalid release manifest or duplicate paths.")
        for member in members:
            path = Path(member.name)
            if (
                not member.isfile()
                or path.is_absolute()
                or ".." in path.parts
                or "\\" in member.name
            ):
                raise RuntimeError("Unsafe release member: " + member.name)
        manifest_file = bundle.extractfile("release-manifest.json")
        manifest = json.load(manifest_file)
        if set(manifest["files"]) != set(names) - {"release-manifest.json"}:
            raise RuntimeError("Manifest does not match archive.")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", manifest["release"]):
            raise RuntimeError("Invalid release id.")
        target.mkdir(parents=True, exist_ok=False)
        for member in members:
            destination = target / member.name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as source, destination.open("wb") as output:
                shutil.copyfileobj(source, output)
            # Do not trust arbitrary archive modes. The only executable files
            # in a release are the reviewed deployment shell scripts.
            destination.chmod(0o755 if member.name.endswith(".sh") else 0o644)
            if (
                member.name != "release-manifest.json"
                and digest(destination) != manifest["files"][member.name]
            ):
                raise RuntimeError("Checksum mismatch: " + member.name)
        return manifest


def switch(target):
    pending = ROOT / "current.next"
    pending.unlink(missing_ok=True)
    pending.symlink_to(target, target_is_directory=True)
    pending.replace(ROOT / "current")


def release(archive, expected_hash):
    require_root()
    if digest(archive) != expected_hash.lower():
        raise RuntimeError("Release SHA256 mismatch.")
    preflight()
    if shutil.disk_usage(ROOT).free < 5 * 1024**3:
        raise RuntimeError("At least 5 GiB free required to stage a new release.")
    with tarfile.open(archive, "r:gz") as bundle:
        identifier = json.load(bundle.extractfile("release-manifest.json"))["release"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", identifier):
        raise RuntimeError("Invalid release id.")
    target = ROOT / "releases" / identifier
    unpack_release(archive, target)
    env = {
        **os.environ,
        "UV_PROJECT_ENVIRONMENT": str(target / ".venv"),
        "UV_NO_CACHE": "1",
    }
    subprocess.run(
        [
            "/opt/mve/uv/bin/uv",
            "sync",
            "--frozen",
            "--no-dev",
            "--python",
            "/usr/bin/python3.12",
            "--no-managed-python",
        ],
        cwd=target,
        env=env,
        check=True,
    )
    command(
        "runuser",
        "-u",
        "mve",
        "--",
        str(target / ".venv/bin/python"),
        str(target / "deploy/manage.py"),
        "preflight",
    )
    previous = (ROOT / "current").resolve() if (ROOT / "current").exists() else None
    command("systemctl", "stop", "mve.service")
    try:
        backup()
        switch(target)
        command("systemctl", "start", "mve.service")
        health()
    except Exception:
        command("systemctl", "stop", "mve.service")
        if previous:
            switch(previous)
            command("systemctl", "start", "mve.service")
        raise
    if previous:
        (ROOT / "previous").unlink(missing_ok=True)
        (ROOT / "previous").symlink_to(previous, target_is_directory=True)
    command("systemctl", "enable", "mve.service", "mve-backup.timer")
    command("systemctl", "start", "mve-backup.timer")
    retention = prune_releases()
    if retention["removed"]:
        print("Pruned releases:", ", ".join(retention["removed"]))
    print("Active:", target)


def rollback():
    require_root()
    previous = (ROOT / "previous").resolve(strict=True)
    if (
        previous.parent != ROOT / "releases"
        or not (previous / ".venv/bin/python").is_file()
    ):
        raise RuntimeError("No valid previous release.")
    current = (ROOT / "current").resolve(strict=True)
    command("systemctl", "stop", "mve.service")
    try:
        backup()
        switch(previous)
        command("systemctl", "start", "mve.service")
        health()
    except Exception:
        command("systemctl", "stop", "mve.service")
        switch(current)
        command("systemctl", "start", "mve.service")
        raise
    (ROOT / "previous").unlink()
    (ROOT / "previous").symlink_to(current, target_is_directory=True)
    print("Rolled back to:", previous)


def verify_backup(folder):
    folder = Path(folder).resolve(strict=True)
    manifest = json.loads((folder / "manifest.json").read_text())
    allowed = {
        *DATABASES,
        *STATE_SECRETS,
        "mve.env",
        "release.txt",
    }
    if (
        not {"mve-owner-key.txt", "mve.env", "release.txt"} <= set(manifest)
        or set(manifest) - allowed
    ):
        raise RuntimeError("Unexpected or incomplete backup manifest.")
    for name, expected in manifest.items():
        if (folder / name).is_symlink() or digest(folder / name) != expected:
            raise RuntimeError("Backup checksum mismatch: " + name)
    return manifest


def restore(folder):
    """Restore small state on the same installation; the large index is unchanged."""
    require_root()
    folder = Path(folder).resolve(strict=True)
    manifest = verify_backup(folder)
    # Keep selected files outside retention before taking the recovery backup.
    with tempfile.TemporaryDirectory(prefix="mve-restore-") as temporary:
        staged = Path(temporary)
        for name in manifest:
            shutil.copy2(folder / name, staged / name)
        config = dict(
            line.split("=", 1)
            for line in (staged / "mve.env").read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
        if Path(config.get("HUKUKI_DATA_DIR", "")).resolve() != data_dir():
            raise RuntimeError("Restore must target the same data directory.")

        def apply_state(source):
            for name in (*DATABASES, *STATE_SECRETS):
                # Backups from before static-token support did not contain this
                # optional client credential. Preserve the live one on restore.
                if name in OPTIONAL_STATE and not (source / name).exists():
                    continue
                destination = data_dir() / name
                # Service is stopped; discard sidecars from the state being replaced.
                if name in DATABASES:
                    for suffix in ("-wal", "-shm", "-journal"):
                        Path(str(destination) + suffix).unlink(missing_ok=True)
                destination.unlink(missing_ok=True)
                if (source / name).exists():
                    shutil.copy2(source / name, destination)
                    shutil.chown(destination, user="mve", group="mve")
                    destination.chmod(0o600)
            shutil.copy2(source / "mve.env", "/etc/mve/mve.env")
            shutil.chown("/etc/mve/mve.env", user="root", group="mve")
            Path("/etc/mve/mve.env").chmod(0o640)

        command("systemctl", "stop", "mve.service")
        recovery = None
        try:
            recovery = backup()
            apply_state(staged)
            command("systemctl", "start", "mve.service")
            health()
        except Exception:
            command("systemctl", "stop", "mve.service")
            if recovery:
                apply_state(recovery)
            command("systemctl", "start", "mve.service")
            raise
    print(
        "Small state restored. Expired OAuth tokens remain expired; reconnect if needed."
    )


def import_data(folder):
    require_root()
    folder = Path(folder).resolve()
    target = data_dir()
    if (target / "arsiv-index.sqlite").exists():
        raise RuntimeError(
            "Initial import only; archive already exists. Nothing overwritten."
        )
    manifest = json.loads((folder / "data-manifest.json").read_text())
    allowed = {"arsiv-index.sqlite", *DATABASES}
    if (
        set(manifest["files"]) - allowed
        or "arsiv-index.sqlite" not in manifest["files"]
    ):
        raise RuntimeError("Unexpected data files.")
    for name, expected in manifest["files"].items():
        if (folder / name).is_symlink() or digest(folder / name) != expected["sha256"]:
            raise RuntimeError("Data checksum mismatch: " + name)
        if (target / name).exists():
            raise RuntimeError("Refusing to overwrite existing data: " + name)
    index_info(folder / "arsiv-index.sqlite")
    for name in manifest["files"]:
        # Put incoming data on the same filesystem to avoid an extra 54 GB copy.
        if (folder / name).stat().st_dev != target.stat().st_dev:
            raise RuntimeError(
                "Upload snapshot to /var/lib/mve/incoming on the same filesystem."
            )
    for name in manifest["files"]:
        (folder / name).replace(target / name)
        shutil.chown(target / name, user="mve", group="mve")
        (target / name).chmod(0o600)
    shutil.copy2(folder / "data-manifest.json", target / "data-manifest.json")
    print("Data import complete.")


def usage_report(days):
    """Print the tool-usage roll-up from the live release (read-only)."""
    sys.path.insert(0, str(ROOT / "current"))
    from hukuki_mcp.usage import format_summary, summary

    path = data_dir() / "tool-usage.sqlite"
    if not path.exists():
        print("Henüz kullanım kaydı yok (dosya oluşmadı).")
        return
    print(format_summary(summary(path, days)))


SEMANTIC_MIN_FREE = 6 * 1024**3  # kurulumdan sonra en az bu kadar boş alan kalmalı


def _chown_tree(path, user="mve", group="mve"):
    for item in [path, *path.rglob("*")]:
        if item.is_symlink():
            continue
        shutil.chown(item, user, group)
        item.chmod(0o750 if item.is_dir() else 0o640)


def semantic_install():
    """Yüklenen anlamsal dizini (semantic-incoming/) doğrular ve canlıya alır; manifest EN SON yazılır.

    incoming/ düzeni hedefle aynıdır (manifest.json, scale.npy, courts.json, sources.json, segments/<ad>/,
    isteğe bağlı models/embeddinggemma/ + sha256sums.txt). Yarım/bozuk yükleme canlı dizini değiştirmez.
    """
    data = data_dir()
    incoming, target = data / "semantic-incoming", data / "semantic"
    manifest = json.loads((incoming / "manifest.json").read_text(encoding="utf-8"))
    (target / "segments").mkdir(parents=True, exist_ok=True)
    names = [item["name"] for item in manifest["segments"]]
    if not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) for name in names):
        raise RuntimeError("Invalid segment name.")
    created = []  # incoming'e geçici bağlanan, zaten kurulu segmentler
    try:
        for name in names:
            if not (incoming / "segments" / name).exists() and (target / "segments" / name).exists():
                (incoming / "segments").mkdir(exist_ok=True)
                (incoming / "segments" / name).symlink_to(target / "segments" / name)
                created.append(incoming / "segments" / name)
        needed = sum(
            sum(f.stat().st_size for f in (incoming / "segments" / name).iterdir()) * 1.1
            for name in names
            if not (incoming / "segments" / name).is_symlink()
        )
        if shutil.disk_usage(data).free - needed < SEMANTIC_MIN_FREE:
            raise RuntimeError("Not enough free disk for the semantic index (need 6 GiB headroom).")
        for item in manifest["segments"]:
            for part in ("head", "tail", "date", "source", "court", "text_len", "id"):
                if digest(incoming / "segments" / item["name"] / f"{part}.npy") != item["sha256"][part]:
                    raise RuntimeError(f"Checksum mismatch: {item['name']}/{part}")
        for name, expected in manifest.get("aux_sha256", {}).items():
            if digest(incoming / name) != expected:
                raise RuntimeError(f"Checksum mismatch: {name}")
        sys.path.insert(0, str(ROOT / "current"))
        from hukuki_mcp.semantic import SemanticIndex  # aynı yükleyici: şekil/boyut/manifest uyumu

        probe = SemanticIndex(incoming)
        if probe.state() is None:
            raise RuntimeError(f"Semantic index rejected: {probe.error}")
        del probe  # mmap tutamaklarını bırak (taşıma/silme öncesi)
        import gc

        gc.collect()
    finally:
        for link in created:
            link.unlink()
    model_in = incoming / "models" / "embeddinggemma"
    if (model_in / "sha256sums.txt").exists():
        for line in (model_in / "sha256sums.txt").read_text().splitlines():
            expected, name = line.split()[0], line.split()[-1].lstrip("*")
            if digest(model_in / name) != expected:
                raise RuntimeError(f"Model checksum mismatch: {name}")
        model_target = data / "models" / "embeddinggemma"
        model_target.parent.mkdir(parents=True, exist_ok=True)
        if model_target.exists():
            shutil.rmtree(model_target)
        os.replace(model_in, model_target)
        _chown_tree(model_target.parent)
    for name in names:
        source, destination = incoming / "segments" / name, target / "segments" / name
        if source.exists() and not destination.exists():
            os.replace(source, destination)
    for fixed in ("scale.npy", "courts.json", "sources.json"):
        shutil.copyfile(incoming / fixed, target / (fixed + ".tmp"))
        os.replace(target / (fixed + ".tmp"), target / fixed)
    shutil.copyfile(incoming / "manifest.json", target / "manifest.json.tmp")
    _chown_tree(target)
    os.replace(target / "manifest.json.tmp", target / "manifest.json")  # canlı sunucu yeni nesli bu anda görür
    for stale in (target / "segments").iterdir():
        if stale.name not in names:
            shutil.rmtree(stale)
    for leftover in ("scale.npy", "courts.json", "sources.json", "manifest.json"):
        (incoming / leftover).unlink(missing_ok=True)
    print(json.dumps({"semantic": "installed", "generation": manifest.get("generation"),
                      "segments": len(names), "free_gib": round(shutil.disk_usage(data).free / 1024**3, 1)}))


def main():
    load_environment()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("preflight")
    sub.add_parser("backup")
    sub.add_parser("rollback")
    sub.add_parser("rotate-static-token")
    cleanup = sub.add_parser("prune-releases")
    cleanup.add_argument("--keep", type=int)
    sub.add_parser("status")
    sub.add_parser("semantic-install")
    use = sub.add_parser("usage")
    use.add_argument("--days", type=int, default=30)
    r = sub.add_parser("release")
    r.add_argument("archive", type=Path)
    r.add_argument("--sha256", required=True)
    imp = sub.add_parser("import-data")
    imp.add_argument("folder", type=Path)
    rest = sub.add_parser("restore")
    rest.add_argument("folder", type=Path)
    args = parser.parse_args()
    with ExitStack() as stack:
        if args.action in ("release", "rollback", "backup", "restore", "import-data", "rotate-static-token", "prune-releases",
                           "semantic-install"):
            require_root()
            import fcntl

            operation_lock = stack.enter_context(open("/run/lock/mve-ops.lock", "a"))
            fcntl.flock(operation_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "release":
            release(args.archive, args.sha256)
        elif args.action == "semantic-install":
            semantic_install()
        elif args.action == "import-data":
            import_data(args.folder)
        elif args.action == "restore":
            restore(args.folder)
        elif args.action == "rotate-static-token":
            rotate_static_token()
        elif args.action == "prune-releases":
            print(json.dumps(prune_releases(args.keep), indent=2))
        elif args.action == "usage":
            usage_report(args.days)
        elif args.action == "status":
            preflight()
            command(
                "systemctl",
                "--no-pager",
                "status",
                "mve.service",
                "caddy.service",
                "mve-backup.timer",
            )
        else:
            globals()[args.action]()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # noqa: BLE001 - CLI boundary reports failure without leaking traceback state
        print(type(error).__name__ + ": " + str(error), file=sys.stderr)
        raise SystemExit(1) from None
