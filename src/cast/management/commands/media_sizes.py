import os
from argparse import ArgumentParser
from collections.abc import Iterator
from heapq import nsmallest
from pathlib import PurePosixPath
from typing import Any

from django.core.files.storage import FileSystemStorage, InvalidStorageError, Storage, storages
from django.core.management.base import BaseCommand, CommandError

from cast.models import Audio
from cast.utils import StorageInventoryError, storage_walk_paths, validate_storage_component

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


def inventory(storage: Storage, totals: dict[str, int], prefix: str = "") -> Iterator[tuple[str, int]]:
    local = storage if prefix and isinstance(storage, FileSystemStorage) else None
    if local:
        try:
            os.lstat(local.path(prefix))
        except FileNotFoundError:
            return  # An unknown directory is an empty selection, as on object stores.
    try:
        for path in storage_walk_paths(storage, prefix, unique_files=True, skip_directory_symlinks=bool(prefix)):
            if local and os.path.islink(local.path(path)):
                continue  # A linked file can point outside the selected directory.
            size = storage.size(path)
            totals[category_for(path)] += size
            yield path, size
    except StorageInventoryError as exc:
        raise CommandError(f"media inventory incomplete: {exc}") from exc


class Command(BaseCommand):
    help = "Show media sizes and usage by file type on production storage."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--prefix", metavar="DIR", help="Report only objects under this storage directory.")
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
        prefix = options["prefix"]
        if prefix is not None:
            try:
                for component in prefix.split("/"):
                    validate_storage_component(component)
            except StorageInventoryError as exc:
                raise CommandError(f"invalid --prefix: {exc}") from exc
        try:
            production = storages["production"]
        except InvalidStorageError as exc:
            raise CommandError(f"cannot resolve production storage: {exc}") from exc

        totals = dict.fromkeys(("video", "image", "audio", "misc"), 0)
        objects = inventory(production, totals, prefix or "")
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
        if prefix:
            self.stdout.write(f"Directory: {prefix}")
        totals["total"] = sum(totals.values())
        for category, size in totals.items():
            self.stdout.write(f"{category} usage: {size / MIB} MiB ({size} bytes)")
