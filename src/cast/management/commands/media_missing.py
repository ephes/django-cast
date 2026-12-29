import os
import stat
from argparse import ArgumentParser
from collections.abc import Sequence
from typing import Any

from django.core.files.storage import FileSystemStorage, Storage, storages
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Model
from wagtail.images import get_image_model

from ...models import Audio, Video, VideoRendition
from ...utils import validate_storage_component
from ._media_storage import is_media_staging_key

MEDIA_TYPES = ("audio", "video", "image")


def references(media_type: str | None) -> dict[str, list[str]]:
    sources: tuple[tuple[str, type[Model], Sequence[str]], ...] = (
        ("audio", Audio, Audio.audio_formats),
        ("video", Video, ("original", "poster")),
        ("video", VideoRendition, ("file",)),
        ("image", get_image_model(), ("file",)),
    )
    by_key: dict[str, list[str]] = {}
    for kind, model, fields in sources:
        if media_type and kind != media_type:
            continue
        rows = model._base_manager.order_by("pk").values_list("pk", *fields)
        for pk, *names in rows.iterator():
            for field, key in zip(fields, names, strict=True):
                if key:
                    by_key.setdefault(key, []).append(f"{model._meta.label} id={pk} field={field}")
    return by_key


def validate_media_key(key: str) -> None:
    for component in key.split("/"):
        validate_storage_component(component)
    # Case-insensitive, because a local storage may resolve a case alias to a staging file.
    if is_media_staging_key(key.lower()):
        raise ValueError(f"reserved media staging key: {key!r}")


def object_exists(storage: Storage, key: str) -> bool:
    if getattr(storage.exists, "__func__", None) is FileSystemStorage.exists and isinstance(
        storage, FileSystemStorage
    ):
        # FileSystemStorage.exists uses lexists, which also returns False on permission errors.
        path = storage.path(key)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            os.stat(storage.path(""))  # An absent root, such as an unmounted disk, proves nothing.
            return False
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        return True
    return storage.exists(key)


class Command(BaseCommand):
    help = "Find missing production media by database reference, without changing files or records."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--type", choices=MEDIA_TYPES, help="Limit checks to one media type.")
        parser.add_argument("--check-backup", action="store_true", help="Look up missing keys in backup storage.")

    def handle(self, *args: Any, **options: Any) -> None:
        media_type = options["type"]
        if media_type is not None and media_type not in MEDIA_TYPES:
            raise CommandError("Expected --type audio, video or image")
        try:
            production = storages["production"]
            backup = storages["backup"] if options["check_backup"] else None
        except Exception as exc:
            raise CommandError(f"Cannot resolve media storage ({type(exc).__name__})") from exc

        by_key = references(media_type)
        missing = hits = errors = 0
        for key, locations in by_key.items():
            detail = "\n  ".join([repr(key), *locations])
            try:
                validate_media_key(key)
                if object_exists(production, key):
                    continue
            except Exception as exc:
                errors += 1
                self.stderr.write(f"production unknown ({type(exc).__name__}) {detail}")
                continue
            missing += 1
            self.stdout.write(f"production missing {detail}")
            if backup is None:
                continue
            try:
                found = object_exists(backup, key)
            except Exception as exc:
                errors += 1
                self.stderr.write(f"backup unknown {key!r} ({type(exc).__name__})")
                continue
            hits += found
            self.stdout.write(f"  backup {'has' if found else 'missing'} {key!r}")

        self.stdout.write(f"keys={len(by_key)} missing={missing} backup_hits={hits} errors={errors}")
        if errors:
            raise CommandError("Media report incomplete; see the errors above.")
