from argparse import ArgumentParser
from collections.abc import Iterator
from heapq import nsmallest
from pathlib import PurePosixPath
from typing import Any

from django.core.files.storage import InvalidStorageError, Storage, storages
from django.core.management.base import BaseCommand, CommandError

from cast.models import Audio
from cast.utils import StorageInventoryError, storage_walk_paths

MIB = 2**20


def category_for(path: str) -> str:
    ending = PurePosixPath(path).suffix.lower().removeprefix(".")
    if ending in Audio.audio_formats:
        return "audio"
    if ending in {"mov", "mp4"}:
        return "video"
    if ending in {"jpg", "jpeg", "png"}:
        return "image"
    return "misc"


def inventory(storage: Storage, totals: dict[str, int]) -> Iterator[tuple[str, int]]:
    try:
        for path in storage_walk_paths(storage, unique_files=True):
            size = storage.size(path)
            totals[category_for(path)] += size
            yield path, size
    except StorageInventoryError as exc:
        raise CommandError(f"media inventory incomplete: {exc}") from exc


class Command(BaseCommand):
    help = "Show media sizes and usage by file type on production storage."

    def add_arguments(self, parser: ArgumentParser) -> None:
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument(
            "--summary-only", action="store_true", help="Only show category totals and the grand total."
        )
        modes.add_argument(
            "--top", type=int, metavar="N", help="List the N largest objects in bytes before the totals."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        top = options["top"]
        if top is not None and (type(top) is not int or top < 1):
            raise CommandError("--top requires a positive integer")
        if top is not None and options["summary_only"]:
            raise CommandError("--top and --summary-only cannot be combined")
        try:
            production = storages["production"]
        except InvalidStorageError as exc:
            raise CommandError(f"cannot resolve production storage: {exc}") from exc

        totals = dict.fromkeys(("video", "image", "audio", "misc"), 0)
        objects = inventory(production, totals)
        if top is not None:
            largest = nsmallest(top, objects, key=lambda item: (-item[1], item[0]))
            for path, size in largest:
                self.stdout.write(f"{path} {size} bytes")
        elif options["summary_only"]:
            for _ in objects:
                pass
        else:
            for path, size in list(objects):
                self.stdout.write(f"{path} {size / MIB} MiB")
        totals["total"] = sum(totals.values())
        for category, size in totals.items():
            self.stdout.write(f"{category} usage: {size / MIB} MiB ({size} bytes)")
