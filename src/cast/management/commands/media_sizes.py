from argparse import ArgumentParser
from pathlib import PurePosixPath
from typing import Any

from django.core.files.storage import InvalidStorageError, Storage, storages
from django.core.management.base import BaseCommand, CommandError

from cast.models import Audio
from cast.utils import StorageInventoryError, storage_walk_paths

MIB = 2**20


class Command(BaseCommand):
    help = "Show media sizes and usage by file type on production storage."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--summary-only", action="store_true", help="Only show category totals and the grand total."
        )

    def show_usage(self, paths: dict[str, int]) -> None:
        totals = dict.fromkeys(("video", "image", "audio", "misc"), 0)
        for path, size in paths.items():
            ending = PurePosixPath(path).suffix.lower().removeprefix(".")
            if ending in Audio.audio_formats:
                category = "audio"
            elif ending in {"mov", "mp4"}:
                category = "video"
            elif ending in {"jpg", "jpeg", "png"}:
                category = "image"
            else:
                category = "misc"
            totals[category] += size
        totals["total"] = sum(totals.values())
        for category, size in totals.items():
            self.stdout.write(f"{category} usage: {size / MIB} MiB ({size} bytes)")

    @staticmethod
    def get_paths_with_sizes_for(storage_backend: Storage) -> dict[str, int]:
        try:
            return {path: storage_backend.size(path) for path in storage_walk_paths(storage_backend)}
        except StorageInventoryError as exc:
            raise CommandError(f"media inventory incomplete: {exc}") from exc

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            production = storages["production"]
        except InvalidStorageError as exc:
            raise CommandError(f"cannot resolve production storage: {exc}") from exc
        paths = self.get_paths_with_sizes_for(production)
        if not options["summary_only"]:
            for path, size in paths.items():
                self.stdout.write(f"{path} {size / MIB} MiB")
        self.show_usage(paths)
