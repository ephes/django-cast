import errno
import os
import stat
from argparse import ArgumentParser
from contextlib import ExitStack
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from django.apps import apps
from django.core.files.storage import FileSystemStorage, Storage
from django.core.management.base import BaseCommand, CommandError
from django.db import models, router
from django.db.models import Q
from django.utils import timezone
from wagtail.images import get_image_model
from wagtail.images.models import Image, Rendition

from ... import appsettings
from ...utils import StorageInventoryError, is_directory_link, storage_walk_paths
from .storage_backend import get_production_and_backup_storage, is_media_staging_key

MANAGED_MEDIA_PREFIXES = (
    "cast_audio/",
    "cast_images/",
    "cast_transcript/",
    "cast_transcript_corrections/",
    "cast_transcript_speakers/",
    "cast_videos/",
    "cast_voice_references/",
    "images/",
    "original_images/",
)
MANAGED_MEDIA_DIRECTORIES = tuple(prefix.removesuffix("/") for prefix in MANAGED_MEDIA_PREFIXES)


def local_file_id(storage: FileSystemStorage, path: str) -> tuple[int, int] | None:
    try:
        info = os.stat(storage.path(path))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        raise
    return info.st_dev, info.st_ino


class LocalEntry(NamedTuple):
    entry: tuple[int, int]
    target: tuple[int, int]

    @classmethod
    def read(cls, path: str, *, dir_fd: int | None = None) -> "LocalEntry | None":
        try:
            entry = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
            target = os.stat(path, dir_fd=dir_fd) if stat.S_ISLNK(entry.st_mode) else entry
        except OSError:
            # An unreadable candidate cannot be admitted or confirmed for deletion.
            return None
        return cls((entry.st_dev, entry.st_ino), (target.st_dev, target.st_ino))


def delete_candidate(storage: Storage, path: str, expected_id: LocalEntry | None) -> None:
    if isinstance(storage, FileSystemStorage):
        parts = path.split("/")
        if os.name == "posix" and type(storage) is FileSystemStorage:
            # Bind each lookup to its opened parent. A renamed directory cannot
            # redirect the final unlink through a new symlink at the old name.
            with ExitStack() as stack:
                flags = os.O_RDONLY | os.O_DIRECTORY
                parent = os.open(storage.path(""), flags)
                stack.callback(os.close, parent)
                for component in parts[:-1]:
                    parent = os.open(component, flags | os.O_NOFOLLOW, dir_fd=parent)
                    stack.callback(os.close, parent)
                if LocalEntry.read(parts[-1], dir_fd=parent) != expected_id:
                    raise CommandError(f"Media file changed before deletion: {path}")
                os.unlink(parts[-1], dir_fd=parent)
            return
        for depth in range(1, len(parts)):
            if is_directory_link(storage.path("/".join(parts[:depth]))):
                raise CommandError(f"Media directory changed before deletion: {path}")
        if LocalEntry.read(storage.path(path)) != expected_id:
            raise CommandError(f"Media file changed before deletion: {path}")
    storage.delete(path)


def reference_aliases(model: type[models.Model]) -> list[str]:
    """Read alias of ``model`` and, where it differs, its write alias."""
    return list(dict.fromkeys((router.db_for_read(model), router.db_for_write(model))))


def file_field_names(model: type[models.Model]) -> list[str]:
    return [field.name for field in model._meta.get_fields() if isinstance(field, models.FileField)]


def image_reference_models() -> tuple[type[models.Model], ...]:
    configured = get_image_model()
    return tuple(dict.fromkeys((Image, Rendition, configured, configured.get_rendition_model())))


class Command(BaseCommand):
    help = (
        "show media files which are in the production storage backend, but not in database and optionally delete them "
        "(requires production and backup storage backends configured)"
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--prefix",
            choices=MANAGED_MEDIA_DIRECTORIES,
            help="Limit the storage inventory and cleanup to one managed directory",
        )
        parser.add_argument(
            "--delete",
            action="store_true",
            dest="delete",
            default=False,
            help="Delete stale files instead of only showing them",
        )

    @staticmethod
    def is_managed_media_path(path: str) -> bool:
        normalized_path = path.lstrip("/")
        return normalized_path.startswith(MANAGED_MEDIA_PREFIXES)

    @staticmethod
    def get_paths(storage: Storage, prefix: str = "") -> dict[str, None]:
        if prefix and isinstance(storage, FileSystemStorage):
            # A case-insensitive lookup could otherwise invent a key spelling
            # that fails to match the database reference to the same file.
            try:
                with os.scandir(storage.path("")) as entries:
                    found = any(entry.name == prefix and entry.is_dir(follow_symlinks=False) for entry in entries)
            except FileNotFoundError:  # The storage root was never created.
                found = False
            except OSError as exc:
                raise CommandError(f"--prefix needs to list the media storage root: {exc}") from exc
            if not found:
                return {}
        elif prefix:
            # A selected directory that was never created is an empty selection;
            # errors deeper in the walk still abort the inventory.
            try:
                storage.listdir(prefix)
            except FileNotFoundError:
                return {}
        paths: dict[str, None] = {}
        try:
            for num, path in enumerate(storage_walk_paths(storage, prefix, skip_directory_symlinks=True)):
                paths[path] = None
                if num % 100 == 0:
                    print(".", end="", flush=True)
        except StorageInventoryError as exc:
            raise CommandError(f"media inventory incomplete: {exc}") from exc
        return paths

    @staticmethod
    def get_cast_file_field_paths() -> set[str]:
        paths: set[str] = set()
        for model in apps.get_app_config("cast").get_models():
            file_fields = file_field_names(model)
            if not file_fields:
                continue
            for names in model._default_manager.values_list(*file_fields).iterator():
                paths.update(name for name in names if name)
        return paths

    @staticmethod
    def get_image_paths() -> set[str]:
        paths: set[str] = set()
        for model in image_reference_models():
            file_fields = file_field_names(model)
            for alias in reference_aliases(model):
                for names in model._base_manager.using(alias).values_list(*file_fields).iterator():
                    paths.update(name for name in names if name)
        return paths

    def get_models_paths(self) -> set[str]:
        paths = self.get_image_paths()
        paths.update(self.get_cast_file_field_paths())
        return paths

    @staticmethod
    def is_referenced(path: str, local_storage: FileSystemStorage | None = None) -> bool:
        # The last check before a deletion: a read replica may lag behind a
        # reference saved meanwhile.
        file_id = local_file_id(local_storage, path) if local_storage is not None else None
        for model in dict.fromkeys((*apps.get_app_config("cast").get_models(), *image_reference_models())):
            file_fields = file_field_names(model)
            if not file_fields:
                continue
            for alias in reference_aliases(model):
                manager = model._base_manager.db_manager(alias)
                if local_storage is None:
                    query = Q()
                    for name in file_fields:
                        query |= Q(**{name: path})
                    if manager.filter(query).exists():
                        return True
                else:
                    # File identity also catches spelling variants and symlink aliases.
                    for row in manager.values_list(*file_fields).iterator():
                        if any(
                            ref
                            and (ref == path or (file_id is not None and local_file_id(local_storage, ref) == file_id))
                            for ref in row
                        ):
                            return True
        return False

    @staticmethod
    def is_old_enough(storage: Storage, path: str, cutoff: datetime) -> bool:
        # Naive times are in the Django default timezone, regardless of the active one.
        default_timezone = timezone.get_default_timezone()
        if timezone.is_naive(cutoff):
            cutoff = timezone.make_aware(cutoff, default_timezone)
        timestamps = []
        try:
            modified = storage.get_modified_time(path)
        except NotImplementedError:
            pass  # Explicitly unsupported: a creation timestamp may still establish age.
        except Exception:
            return False
        else:
            if not isinstance(modified, datetime):
                return False
            timestamps.append(modified)
        try:
            created = storage.get_created_time(path)
        except Exception:
            pass  # A valid modification timestamp is sufficient on its own.
        else:
            if isinstance(created, datetime):
                timestamps.append(created)
        timestamps = [
            timezone.make_aware(timestamp, default_timezone) if timezone.is_naive(timestamp) else timestamp
            for timestamp in timestamps
        ]
        return bool(timestamps) and max(timestamps) <= cutoff

    def handle(self, *args: Any, **options: Any) -> None:
        prefix = options["prefix"]
        # call_command() keyword arguments bypass argparse's choices.
        if prefix is not None and prefix not in MANAGED_MEDIA_DIRECTORIES:
            raise CommandError(f"Unknown managed media prefix: {prefix!r}")
        production_storage, _ = get_production_and_backup_storage()
        paths_from_models = self.get_models_paths()
        local_storage = production_storage if isinstance(production_storage, FileSystemStorage) else None
        local_references = (
            {local_file_id(local_storage, ref) for ref in paths_from_models if ref}
            if local_storage is not None
            else set()
        )
        local_references.discard(None)
        min_age_days = appsettings.CAST_MEDIA_STALE_MIN_AGE_DAYS
        if type(min_age_days) is not int or min_age_days < 0:
            raise CommandError("CAST_MEDIA_STALE_MIN_AGE_DAYS must be a non-negative integer")
        cutoff = timezone.now() - timedelta(days=min_age_days)
        skipped_reserved = 0
        skipped_too_young = 0
        skipped_newly_referenced = 0
        deleted = 0

        print("stale production")
        production_paths = self.get_paths(production_storage, prefix or "")
        stale_production: dict[str, LocalEntry | None] = {}
        total_size = 0
        for path in production_paths:
            if not self.is_managed_media_path(path):
                continue
            if is_media_staging_key(path):
                skipped_reserved += 1
                print(f"Kept reserved media staging key: {path}")
                continue
            if path in paths_from_models:
                continue
            entry = LocalEntry.read(local_storage.path(path)) if local_storage is not None else None
            if entry is not None and entry.target in local_references:
                continue
            if (local_storage is not None and entry is None) or not self.is_old_enough(
                production_storage, path, cutoff
            ):
                skipped_too_young += 1
                print(f"Skipped too young or unknown age: {path}")
                continue
            total_size += production_storage.size(path)
            stale_production[path] = entry
            print(path)
        print(f"stale production size: {total_size / 2**20} Mb")

        if options["delete"]:
            for path, file_id in stale_production.items():
                if not self.is_old_enough(production_storage, path, cutoff):
                    skipped_too_young += 1
                    print(f"Skipped too young or unknown age: {path}")
                    continue
                if self.is_referenced(path, local_storage):
                    skipped_newly_referenced += 1
                    print(f"Skipped newly referenced: {path}")
                    continue
                delete_candidate(production_storage, path, file_id)
                deleted += 1
        print(
            f"media_stale: candidates={len(stale_production)} deleted={deleted} "
            f"skipped-reserved={skipped_reserved} skipped-too-young={skipped_too_young} skipped-newly-referenced={skipped_newly_referenced}"
        )
