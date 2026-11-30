"""Build and publish the flat django-cast Vite inventory."""

from __future__ import annotations

import fcntl
import filecmp
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory

from scripts.check_asset_freshness import validate_manifest


class CleanupPending(RuntimeError):
    """The inventory is live and obsolete files still need removal."""


def build_inputs(javascript: Path) -> dict[Path, tuple[int, int, int, int, int]]:
    paths = [
        javascript / name
        for name in ("package.json", "package-lock.json", "tsconfig.json", "vite.config.ts", "index.html")
    ]
    paths.extend(javascript.glob(".env*"))
    for directory in ("src", "public"):
        paths.extend((javascript / directory).rglob("*"))

    inputs = {}
    for path in paths:
        try:
            stat = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            # An editor can remove or replace a file during the scan.
            continue
        if S_ISREG(stat.st_mode):
            inputs[path] = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return inputs


def publish(dist: Path, destination: Path, *, verify_inputs: Callable[[], None] | None = None) -> None:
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

        if verify_inputs is not None:
            verify_inputs()
        for name in sorted(new_assets - old_assets):
            (stage / name).replace(destination / name)
        manifest.replace(destination / manifest.name)
        failures = []
        for name in sorted(old_assets - new_assets - {manifest.name}):
            try:
                (destination / name).unlink(missing_ok=True)
            except OSError as exc:
                failures.append(f"{name}: {exc}")
        if failures:
            raise CleanupPending(
                f"Vite inventory published; cleanup pending for {', '.join(failures)}. Fix the error and rerun the build."
            )


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    javascript = root / "javascript"
    destination = root / "src/cast/static/cast/vite"
    destination.mkdir(parents=True, exist_ok=True)

    # Vite and the publisher both touch shared paths. Hold the lock through cleanup.
    lock_fd = os.open(destination, os.O_RDONLY)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        inputs = build_inputs(javascript)

        def verify_inputs() -> None:
            if build_inputs(javascript) != inputs:
                raise SystemExit("Vite inputs changed during the build. Rerun the build.")

        subprocess.run(["npm", "run", "build"], cwd=javascript, check=True)
        try:
            publish(javascript / "dist", destination, verify_inputs=verify_inputs)
        except CleanupPending as exc:
            raise SystemExit(str(exc)) from exc
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    main()
