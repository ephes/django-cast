#!/usr/bin/env python3
"""Show shipped django-cast frontend bundle sizes."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import stat
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from rich import box
    from rich.console import Console
    from rich.table import Table
except ImportError:  # pragma: no cover - rich is provided by the just recipe
    Console = None  # type: ignore[assignment, misc]

FRIENDLY_NAMES = {
    "src/audio/custom-player.ts": "Custom player",
    "src/audio/podlove-player.ts": "Podlove player",
    "src/gallery/image-gallery-bs4.ts": "Image gallery",
    "src/comments/ajaxcomments.ts": "Ajax comments",
}

KIND_STYLES = {"js": "yellow", "css": "magenta"}
FileGeneration = tuple[int, int, int, int, int]


@dataclass(frozen=True)
class Bundle:
    """A shipped static asset to include in the size report."""

    label: str
    kind: str
    path: Path


@dataclass(frozen=True)
class FileMeasurement:
    raw_bytes: int
    gzip_bytes: int
    generation: FileGeneration


@dataclass(frozen=True)
class MeasuredBundle:
    """A bundle plus its measured raw and compressed sizes."""

    label: str
    kind: str
    path: Path
    raw_bytes: int | None
    gzip_bytes: int | None
    generation: FileGeneration | None


def format_kib(size: int | None) -> str:
    """Format a byte count as KiB for the report table."""
    if size is None:
        return "missing"
    return f"{size / 1024:,.1f}"


class ByteCounter:
    """Count gzip output without retaining it."""

    def __init__(self) -> None:
        self.size = 0

    def write(self, data: bytes) -> int:
        self.size += len(data)
        return len(data)


def measure_file(path: Path) -> FileMeasurement | None:
    """Stream the raw and gzip counts from one open file."""
    if not path.is_file():
        return None
    try:
        source = path.open("rb", buffering=0)
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None

    with source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            return None
        raw_size = 0
        sink = ByteCounter()
        with gzip.GzipFile(filename="", fileobj=sink, mode="wb", compresslevel=9, mtime=0) as compressed:
            while raw_size < before.st_size:
                chunk = source.read(min(1024 * 1024, before.st_size - raw_size))
                if not chunk:
                    break
                raw_size += len(chunk)
                compressed.write(chunk)
        extra = source.read(1) if raw_size == before.st_size else b""
        after = os.fstat(source.fileno())
        generation = file_generation(before)
        if extra or raw_size != before.st_size or generation != file_generation(after):
            raise ValueError(f"Asset changed while measuring: {path}")
    return FileMeasurement(raw_size, sink.size, generation)


def measure(bundle: Bundle, *, measurements: dict[Path, FileMeasurement | None] | None = None) -> MeasuredBundle:
    """Measure a bundle, preserving missing files as reportable rows."""
    if measurements is None:
        measurements = {}
    key = bundle.path.resolve()
    if key not in measurements:
        measurements[key] = measure_file(key)
    measurement = measurements[key]
    if measurement is None:
        return MeasuredBundle(bundle.label, bundle.kind, bundle.path, None, None, None)
    return MeasuredBundle(
        bundle.label, bundle.kind, bundle.path, measurement.raw_bytes, measurement.gzip_bytes, measurement.generation
    )


def file_generation(metadata: os.stat_result) -> FileGeneration:
    """Identify a file version without including its access time."""
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns


def path_generation(path: Path) -> FileGeneration | None:
    try:
        return file_generation(path.stat())
    except (FileNotFoundError, NotADirectoryError):
        return None


def load_manifest(manifest_path: Path) -> tuple[dict[str, Any], FileGeneration]:
    """Load the Vite manifest and identify the opened version."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Vite manifest not found: {manifest_path}")
    with manifest_path.open() as manifest_file:
        generation = file_generation(os.fstat(manifest_file.fileno()))
        data = json.load(manifest_file)
    if not isinstance(data, dict):
        raise ValueError(f"Vite manifest must be a JSON object: {manifest_path}")
    return data, generation


def vite_bundles(vite_dir: Path, manifest: dict[str, Any]) -> tuple[list[Bundle], list[Bundle], set[str]]:
    """Return initial and deferred inventories and their unresolved references."""
    initial_keys = deque(
        key for key, entry in sorted(manifest.items()) if isinstance(entry, dict) and entry.get("isEntry")
    )
    deferred_keys: deque[str] = deque()
    initial_discovered = set(initial_keys)
    deferred_discovered: set[str] = set()
    initial: list[Bundle] = []
    deferred: list[Bundle] = []
    unresolved: set[str] = set()

    # Exhaust static imports first so any shared dependency is initial.
    while initial_keys or deferred_keys:
        pending = initial_keys if initial_keys else deferred_keys
        bundles = initial if pending is initial_keys else deferred
        source = pending.popleft()
        if pending is deferred_keys and source in initial_discovered:
            continue
        entry = manifest[source]

        file_name = entry.get("file")
        if isinstance(file_name, str):
            path = vite_dir / file_name
            bundles.append(Bundle(source, "css" if path.suffix == ".css" else "js", path))

        css_files = entry.get("css", [])
        if isinstance(css_files, list):
            for css_file in css_files:
                if isinstance(css_file, str):
                    bundles.append(Bundle(source, "css", vite_dir / css_file))

        for field, queue in (("imports", pending), ("dynamicImports", deferred_keys)):
            references = entry.get(field, [])
            if not isinstance(references, list):
                continue
            for reference in references:
                if not isinstance(reference, str):
                    continue
                if isinstance(manifest.get(reference), dict):
                    if reference in initial_discovered:
                        continue
                    discovered = initial_discovered if queue is initial_keys else deferred_discovered
                    if reference not in discovered:
                        discovered.add(reference)
                        queue.append(reference)
                else:
                    context = "initial" if queue is initial_keys else "deferred"
                    unresolved.add(f"{context} import {reference!r} referenced by {source!r}")

    initial_paths = {bundle.path.resolve() for bundle in initial}
    return initial, [bundle for bundle in deferred if bundle.path.resolve() not in initial_paths], unresolved


def comments_bundles(repo_root: Path) -> list[Bundle]:
    """Return non-Vite JS that is built by the comments Vite config."""
    return [
        Bundle(
            "src/comments/ajaxcomments.ts",
            "js",
            repo_root / "src" / "cast" / "static" / "fluent_comments" / "js" / "ajaxcomments.js",
        )
    ]


def static_js_bundles(repo_root: Path, known_paths: set[Path]) -> list[Bundle]:
    """Return additional shipped static JS files that are not built by the main recipes."""
    static_root = repo_root / "src" / "cast" / "static"
    bundles: list[Bundle] = []
    known_paths = {path.resolve() for path in known_paths}
    for path in sorted(static_root.rglob("*.js")):
        if path.resolve() in known_paths:
            continue
        if "/vite/" in path.as_posix():
            continue
        label = path.relative_to(static_root).as_posix()
        bundles.append(Bundle(label, "js", path))
    return bundles


def friendly_name(label: str) -> str:
    """Derive a short human-friendly entry name from a source label."""
    if label in FRIENDLY_NAMES:
        return FRIENDLY_NAMES[label]
    stem = Path(label).stem
    return stem.replace("-", " ").replace("_", " ").capitalize()


def gzip_bar(gzip_bytes: int | None, max_gzip_bytes: int, width: int = 12) -> str:
    """Render a proportional bar comparing gzip sizes within one table."""
    if gzip_bytes is None or max_gzip_bytes <= 0:
        return ""
    return "█" * max(1, round(width * gzip_bytes / max_gzip_bytes))


def totals(bundles: list[MeasuredBundle], *, kind: str | None = None) -> tuple[int, int]:
    """Sum each normalized output path once, omitting missing measurements."""
    measured = {
        bundle.path.resolve(): bundle
        for bundle in bundles
        if (kind is None or bundle.kind == kind) and bundle.raw_bytes is not None and bundle.gzip_bytes is not None
    }.values()
    raw_total = sum(bundle.raw_bytes or 0 for bundle in measured)
    gzip_total = sum(bundle.gzip_bytes or 0 for bundle in measured)
    return raw_total, gzip_total


class PlainRenderer:
    """Render the report as plain aligned text (no color, no dependencies)."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root

    def table(self, title: str, bundles: list[MeasuredBundle]) -> None:
        print(title)
        if not bundles:
            print("  none")
            print()
            return

        rows = [
            (
                bundle.label,
                bundle.kind,
                bundle.path.relative_to(self.repo_root).as_posix(),
                format_kib(bundle.raw_bytes),
                format_kib(bundle.gzip_bytes),
            )
            for bundle in bundles
        ]
        headers = ("source", "kind", "file", "raw KiB", "gzip KiB")
        widths = [max(len(row[index]) for row in (*rows, headers)) for index in range(len(headers))]
        header = "  " + "  ".join(value.ljust(widths[index]) for index, value in enumerate(headers))
        print(header)
        print("  " + "  ".join("-" * width for width in widths))
        for row in rows:
            print("  " + "  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))
        print()

    def summary(self, title: str, bundles: list[MeasuredBundle], *, kind: str | None = None) -> None:
        raw_total, gzip_total = totals(bundles, kind=kind)
        print(f"{title}: {format_kib(raw_total)} KiB raw / {format_kib(gzip_total)} KiB gzip")

    def blank(self) -> None:
        print()

    def note(self, text: str) -> None:
        print(text)


class RichRenderer:
    """Render the report as colored rich tables (matches the `just loc` style)."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root
        self.console = Console()

    def display_path(self, path: Path) -> str:
        static_root = self.repo_root / "src" / "cast" / "static"
        try:
            return path.relative_to(static_root).as_posix()
        except ValueError:
            return path.relative_to(self.repo_root).as_posix()

    def table(self, title: str, bundles: list[MeasuredBundle]) -> None:
        if not bundles:
            self.console.print(f"[bold]{title}[/]")
            self.console.print("  none")
            self.console.print()
            return

        table = Table(title=title, title_justify="left", title_style="bold", box=box.SIMPLE_HEAD)
        table.add_column("entry", style="bold cyan", no_wrap=True)
        table.add_column("kind", no_wrap=True)
        table.add_column("raw KiB", justify="right")
        table.add_column("gzip KiB", justify="right", style="bold")
        table.add_column("", style="cyan", no_wrap=True)
        table.add_column("file", style="dim", overflow="fold")

        max_gzip = max((bundle.gzip_bytes or 0) for bundle in bundles)
        for bundle in bundles:
            missing = bundle.raw_bytes is None
            table.add_row(
                friendly_name(bundle.label),
                f"[{KIND_STYLES.get(bundle.kind, 'white')}]{bundle.kind}[/]",
                "[red]missing[/]" if missing else format_kib(bundle.raw_bytes),
                "[red]missing[/]" if missing else format_kib(bundle.gzip_bytes),
                gzip_bar(bundle.gzip_bytes, max_gzip),
                self.display_path(bundle.path),
            )
        self.console.print(table)
        self.console.print()

    def summary(self, title: str, bundles: list[MeasuredBundle], *, kind: str | None = None) -> None:
        raw_total, gzip_total = totals(bundles, kind=kind)
        self.console.print(
            f"[bold]{title}:[/] {format_kib(raw_total)} KiB raw / [bold cyan]{format_kib(gzip_total)}[/] KiB gzip"
        )

    def blank(self) -> None:
        self.console.print()

    def note(self, text: str) -> None:
        self.console.print(f"[dim]{text}[/]")


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(description="Show shipped django-cast frontend bundle sizes")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="Repository root (default: current working directory)",
    )
    parser.add_argument(
        "--include-static-js",
        action="store_true",
        help="Also list additional static JS files that are shipped but not built by js-build-all",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="Force plain text output (no rich tables/colors)",
    )
    return parser.parse_args()


def main() -> None:
    """Print the bundle-size report."""
    args = parse_args()
    repo_root = args.repo_root.resolve()

    measurements: dict[Path, FileMeasurement | None] = {}
    try:
        vite_dir = repo_root / "src" / "cast" / "static" / "cast" / "vite"
        manifest_path = vite_dir / "manifest.json"
        manifest, generation = load_manifest(manifest_path)
        initial_bundles, deferred_bundles, unresolved = vite_bundles(vite_dir, manifest)
        initial = [measure(bundle, measurements=measurements) for bundle in initial_bundles]
        deferred = [measure(bundle, measurements=measurements) for bundle in deferred_bundles]
        comments = [measure(bundle, measurements=measurements) for bundle in comments_bundles(repo_root)]
        built = [*initial, *deferred, *comments]
        static_js: list[MeasuredBundle] = []
        if args.include_static_js:
            known_paths = {bundle.path for bundle in built}
            static_js = [
                measure(bundle, measurements=measurements) for bundle in static_js_bundles(repo_root, known_paths)
            ]

        if path_generation(manifest_path) != generation:
            raise ValueError(
                f"Vite manifest changed during measurement: {manifest_path}. Rerun after the build finishes."
            )
        # Recheck the reported paths, including aliases that might now point elsewhere.
        for path, measured_generation in dict.fromkeys(
            (bundle.path, bundle.generation) for bundle in (*built, *static_js) if bundle.generation is not None
        ):
            if path_generation(path) != measured_generation:
                raise ValueError(f"Asset changed during measurement: {path}. Rerun after the build finishes.")
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)

    renderer: PlainRenderer | RichRenderer
    if args.plain or Console is None:
        renderer = PlainRenderer(repo_root)
    else:
        renderer = RichRenderer(repo_root)

    renderer.table("Vite initial bundles (entries and static imports)", initial)
    renderer.table("Vite deferred bundles (dynamic imports)", deferred)
    renderer.table("Other built JS shipped by django-cast", comments)
    renderer.summary("Unique Vite initial JS total", initial, kind="js")
    renderer.summary("Unique Vite initial CSS total", initial, kind="css")
    renderer.summary("Unique Vite deferred JS total", deferred, kind="js")
    renderer.summary("Unique Vite deferred CSS total", deferred, kind="css")
    renderer.summary("Unique built JS total", built, kind="js")

    if args.include_static_js:
        renderer.blank()
        renderer.table("Additional shipped static JS (not built by js-build-all)", static_js)
        renderer.summary("Unique additional static JS total", static_js, kind="js")

    renderer.blank()
    renderer.note(
        "Note: gzip KiB is a local compression estimate; actual transfer depends on server/CDN settings and cache."
    )
    renderer.note("Rows attribute files to manifest records. Totals count each measured path once.")
    if unresolved:
        renderer.note("Vite totals are incomplete because the manifest has unresolved imports.")
        print("Incomplete Vite measurement (unresolved manifest imports):", file=sys.stderr)
        for reference in sorted(unresolved):
            print(f"  {reference}", file=sys.stderr)
        sys.exit(2)
    renderer.note("Initial and deferred totals cover all entries. A specific page may load a subset.")


if __name__ == "__main__":
    main()
