"""Create a consistent SQLite snapshot for the initial VPS transfer, without credentials."""

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.manage import digest, index_info, sqlite_snapshot
from hukuki_mcp.config import DATA


def export(destination):
    destination = Path(destination).resolve()
    if destination.exists():
        raise ValueError(
            "Use a new, empty snapshot directory; existing files will not be overwritten."
        )
    files = [
        DATA / name
        for name in ("arsiv-index.sqlite", "ictihat.sqlite", "canli-ek-index.sqlite")
        if (DATA / name).exists()
    ]
    info = index_info(DATA / "arsiv-index.sqlite")
    needed = sum(p.stat().st_size for p in files) + 2 * 1024**3
    ancestor = destination.parent
    while not ancestor.exists():
        ancestor = ancestor.parent
    if shutil.disk_usage(ancestor).free < needed:
        raise RuntimeError(
            f"Need at least {needed / 1024**3:.1f} GiB free for snapshot."
        )
    destination.mkdir(parents=True)
    manifest = {"archive": info, "files": {}}
    for source in files:
        print("Snapshot:", source.name, flush=True)
        target = destination / source.name
        sqlite_snapshot(source, target)
        manifest["files"][source.name] = {
            "bytes": target.stat().st_size,
            "sha256": digest(target),
        }
    (destination / "data-manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    print("Ready:", destination, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    export(parser.parse_args().destination)
