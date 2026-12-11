from argparse import ArgumentParser
from collections.abc import Callable, Sequence
from typing import Any

from django.core.files.storage import Storage
from django.core.management.base import BaseCommand, CommandError

from .storage_backend import SyncResult, get_production_and_backup_storage, selected_media_keys, sync_media_files


class Command(BaseCommand):
    help = (
        "restore media files from backup storage backend to production storage backend "
        "(requires production and backup storage backends configured)"
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--dry-run", action="store_true", help="Count readable files missing in production without copying them."
        )

        parser.add_argument(
            "--key", action="append", help="Restore only this exact backup key. Repeat for more files."
        )

    @staticmethod
    def restore_media_files(
        production_storage: Storage,
        backup_storage: Storage,
        *,
        keys: Sequence[str] | None = None,
        dry_run: bool = False,
        report_error: Callable[[str], None] | None = None,
    ) -> SyncResult:
        return sync_media_files(
            backup_storage, production_storage, keys=keys, dry_run=dry_run, report_error=report_error
        )

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run = options["dry_run"]
        # Reject an invalid selection before any storage backend is initialized.
        keys = None if options["key"] is None else selected_media_keys(options["key"])
        result = self.restore_media_files(
            *get_production_and_backup_storage(), keys=keys, dry_run=dry_run, report_error=self.stderr.write
        )
        self.stdout.write("")
        if dry_run:
            self.stdout.write(
                f"planned={result.planned} unchanged={result.unchanged} errors={result.errors} skipped_links={result.skipped_links}"
            )
        else:
            self.stdout.write(result.summary())
        if result.errors:
            if dry_run:
                raise CommandError("Restore preview incomplete; see the errors above.")
            raise CommandError(f"{result.errors} path(s) could not be restored; see the errors above.")
