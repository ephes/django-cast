import os
import shlex
import stat
from argparse import ArgumentParser
from collections.abc import Sequence
from typing import Any

from django.core.files.storage import FileSystemStorage, Storage, storages
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Model
from wagtail.images import get_image_model

from ...models import Audio, Video
from .storage_backend import check_selected_source, selected_media_keys

MEDIA_TYPES = ("audio", "video", "image")


def references(media_type: str | None) -> dict[str, list[str]]:
    sources: dict[str, tuple[type[Model], Sequence[str]]] = {
        "audio": (Audio, Audio.audio_formats),
        "video": (Video, ("original", "poster")),
        "image": (get_image_model(), ("file",)),
    }
    by_key: dict[str, list[str]] = {}
    for kind, (model, fields) in sources.items():
        if media_type and kind != media_type:
            continue
        rows = model._base_manager.order_by("pk").values_list("pk", *fields)
        for pk, *names in rows.iterator():
            for field, key in zip(fields, names, strict=True):
                if key:
                    by_key.setdefault(key, []).append(f"{model._meta.label} id={pk} field={field}")
    return by_key


def object_exists(storage: Storage, key: str) -> bool:
    if getattr(storage.exists, "__func__", None) is FileSystemStorage.exists and isinstance(
        storage, FileSystemStorage
    ):
        # FileSystemStorage.exists uses lexists, which also returns False on permission errors.
        try:
            info = os.lstat(storage.path(key))
        except FileNotFoundError:
            os.stat(storage.location)  # An absent root, such as an unmounted disk, proves nothing.
            return False
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        return True
    return storage.exists(key)


def restorable(backup: Storage, key: str) -> bool:
    if not object_exists(backup, key):
        return False
    if isinstance(backup, FileSystemStorage):
        # The lookup of media_restore --key, so its preview finds every reported hit.
        try:
            check_selected_source(backup, key)
        except FileNotFoundError:
            return False  # Only another spelling exists on a case-insensitive filesystem.
    return True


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
                selected_media_keys([key])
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
                found = restorable(backup, key)
            except Exception as exc:
                errors += 1
                self.stderr.write(f"backup unknown {key!r} ({type(exc).__name__})")
                continue
            if found:
                hits += 1
                self.stdout.write(f"  python manage.py media_restore --dry-run --key={shlex.quote(key)}")
            else:
                self.stdout.write(f"  backup missing {key!r}")

        self.stdout.write(f"keys={len(by_key)} missing={missing} backup_hits={hits} errors={errors}")
        if errors:
            raise CommandError("Media report incomplete; see the errors above.")
