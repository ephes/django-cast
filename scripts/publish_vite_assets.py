"""Build and publish the flat django-cast Vite inventory."""

from __future__ import annotations

import fcntl
import filecmp
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.check_asset_freshness import validate_manifest


def publish(dist: Path, destination: Path) -> None:
    with TemporaryDirectory(prefix=".vite-stage-", dir=destination) as temp:
        stage = Path(temp)
        for asset in dist.iterdir():
            if not asset.name.startswith("."):
                shutil.copyfile(asset, stage / asset.name)
        manifest = stage / "manifest.json"
        source_manifest = (dist / ".vite" / "manifest.json").read_text(encoding="utf-8")
        manifest.write_text(source_manifest.rstrip("\n") + "\n", encoding="utf-8")
        validate_manifest(manifest)

        old_assets = {
            asset.name for asset in destination.iterdir() if not asset.name.startswith(".") and asset.is_file()
        }
        new_assets = {asset.name for asset in stage.iterdir()} - {manifest.name}
        for name in sorted(new_assets & old_assets):
            if not filecmp.cmp(stage / name, destination / name, shallow=False):
                raise ValueError(f"Vite asset {name} changed without a new filename; use a content-hashed filename")

        for name in sorted(new_assets - old_assets):
            (stage / name).replace(destination / name)
        manifest.replace(destination / manifest.name)
        for name in sorted(old_assets - new_assets - {manifest.name}):
            (destination / name).unlink()


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    javascript = root / "javascript"
    destination = root / "src/cast/static/cast/vite"
    destination.mkdir(parents=True, exist_ok=True)

    # Vite and the publisher both touch shared paths. Hold the lock through cleanup.
    lock_fd = os.open(destination, os.O_RDONLY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        subprocess.run(["npm", "run", "build"], cwd=javascript, check=True)
        publish(javascript / "dist", destination)
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    main()
