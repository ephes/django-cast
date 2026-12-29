from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import router

from cast.models import Transcript
from cast.transcripts.parsing import TranscriptArtifactError
from cast.transcripts.services import add_missing_feed_formats


class Command(BaseCommand):
    help = (
        "Make the missing WebVTT and DOTe files of stored transcripts from their Podlove file, so that feeds can "
        "offer the transcripts to podcast apps. Existing files are left alone."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="Report without writing.")

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run = options["dry_run"]
        transcripts = completed = failed = 0
        for transcript in Transcript.objects.using(router.db_for_write(Transcript)).order_by("pk"):
            transcripts += 1
            try:
                added = add_missing_feed_formats(transcript, dry_run=dry_run)
            except Exception as error:  # storage backends raise their own types
                failed += 1
                reason = error if isinstance(error, TranscriptArtifactError) else type(error).__name__
                self.stderr.write(f"transcript {transcript.pk}: failed ({reason})")
                continue
            if added:
                completed += 1
                self.stdout.write(f"transcript {transcript.pk}: {', '.join(added)}")
        self.stdout.write(f"transcripts={transcripts} completed={completed} failed={failed}")
        if dry_run:
            self.stdout.write("dry run, nothing written")
        if failed:
            raise CommandError(f"{failed} transcript(s) failed")
