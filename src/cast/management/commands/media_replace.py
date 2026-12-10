from argparse import ArgumentParser
from typing import Any

from django.core.files.storage import FileSystemStorage
from django.core.management.base import BaseCommand, CommandError

from .storage_backend import (
    content_digest,
    get_production_and_backup_storage,
    normalized_media_key,
    temporary_refresh_path,
    validate_media_stage_receipt,
)


class Command(BaseCommand):
    help = (
        "replace paths on production storage backend with local versions - useful for compressed videos for example "
        "(requires production and backup storage backends configured)"
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("paths", nargs="+", type=str)
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Preview replacements without writing to production storage.",
        )
        parser.add_argument(
            "--yes",
            action="store_true",
            default=False,
            help="Confirm destructive writes to production storage.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        production, _ = get_production_and_backup_storage()
        fs_storage = FileSystemStorage()
        dry_run = options["dry_run"]
        confirmed = options["yes"]
        planned = 0
        replaced = 0
        skipped = 0
        errors = 0

        if dry_run and confirmed:
            self.stderr.write("warning: --yes is ignored in dry-run mode")

        for path in options["paths"]:
            if fs_storage.exists(path):
                planned += 1
                if dry_run:
                    self.stdout.write(f"DRY RUN would replace: {path}")
                    continue
                if not confirmed:
                    self.stdout.write(f"planned replace: {path}")
                    continue
                cleanup_name = None
                recovery_name = None
                unconfirmed_stage = None
                try:
                    source_digest = content_digest(fs_storage, path)
                    with fs_storage.open(path, "rb") as in_f:
                        # Check and save the same spelling that storage will write.
                        requested_stage = normalized_media_key(temporary_refresh_path(path))
                        if production.exists(requested_stage):
                            raise RuntimeError(f"staging key already exists {requested_stage}")
                        # Until storage returns an owned name, the key may belong to a concurrent writer.
                        unconfirmed_stage = requested_stage
                        staged_name = production.save(requested_stage, in_f)
                        validate_media_stage_receipt(requested_stage, staged_name)
                        unconfirmed_stage = None
                        cleanup_name = staged_name
                        if normalized_media_key(staged_name) != normalized_media_key(requested_stage):
                            self.stderr.write(
                                f"warning: storage staged at {staged_name}; inspect {requested_stage} "
                                "for a possible conflicting object"
                            )
                    if not production.exists(staged_name):
                        raise RuntimeError(f"staged replacement {staged_name} was not saved")
                    staged_digest = content_digest(production, staged_name)
                    if staged_digest != source_digest:
                        raise RuntimeError(f"staged replacement {staged_name} failed content verification")
                    recovery_name = staged_name
                    with production.open(staged_name, "rb") as staged_f:
                        saved_name = production.save(path, staged_f)
                    if normalized_media_key(saved_name) != normalized_media_key(path):
                        raise RuntimeError(f"storage returned {saved_name} for requested target {path}")
                    if content_digest(production, path) != staged_digest:
                        raise RuntimeError(f"published replacement {path} failed content verification")
                    recovery_name = None
                    replaced += 1
                    self.stdout.write(f"replaced: {path}")
                except Exception as exc:
                    errors += 1
                    self.stderr.write(f"error replacing {path}: {exc}")
                finally:
                    if unconfirmed_stage is not None:
                        self.stderr.write(
                            f"warning: staging write to {unconfirmed_stage} was not confirmed; inspect it before deleting it "
                            "(it may hold a partial write or another writer's object)"
                        )
                    elif recovery_name is not None:
                        self.stderr.write(f"complete recovery copy retained at {recovery_name}; inspect before retry")
                    elif cleanup_name is not None:
                        try:
                            if production.exists(cleanup_name):
                                production.delete(cleanup_name)
                        except Exception as exc:
                            self.stderr.write(f"warning: could not remove staged replacement {cleanup_name}: {exc}")
            else:
                skipped += 1
                self.stdout.write(f"skipped (not found locally): {path}")

        if not dry_run and not confirmed and planned > 0:
            self.stdout.write("No files were changed. Re-run with --yes or use --dry-run to preview.")
            self.stdout.write(f"planned={planned} replaced={replaced} skipped={skipped} errors={errors}")
            raise CommandError("Use --yes to confirm destructive replacements.")

        self.stdout.write(f"planned={planned} replaced={replaced} skipped={skipped} errors={errors}")
        if errors:
            raise CommandError(f"{errors} of {planned} replacement(s) failed; see the errors above.")
