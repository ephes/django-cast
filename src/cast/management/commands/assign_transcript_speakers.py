from collections import Counter
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import router, transaction

from cast.models import Transcript
from cast.transcripts.parsing import TranscriptArtifactError
from cast.transcripts.services import read_editor_webvtt, sync_speaker_mappings


class Command(BaseCommand):
    help = (
        "Assign the speaker names in stored transcripts to the episode contributors they belong to, so that the "
        "names follow when a contributor is renamed. Names of several contributors and existing decisions are left "
        "alone. The output has counts and transcript ids, but no names."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="Report without writing.")

    @staticmethod
    def assign(transcript: Transcript, *, dry_run: bool) -> Counter[str]:
        # Synchronizing treats a missing file or unreadable WebVTT as removed and would retire its names.
        read_editor_webvtt(transcript)
        for field in (transcript.podlove, transcript.dote):
            if field.name and not field.storage.exists(field.name):
                raise TranscriptArtifactError("A stored transcript file is missing.")
        using = transcript._state.db
        with transaction.atomic(using=using):
            counts = sync_speaker_mappings(transcript, using=using)
            if dry_run:
                transaction.set_rollback(True, using=using)
        return counts

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run = options["dry_run"]
        totals: Counter[str] = Counter()
        transcripts = failed = 0
        for transcript in Transcript.objects.using(router.db_for_write(Transcript)).order_by("pk"):
            transcripts += 1
            try:
                counts = self.assign(transcript, dry_run=dry_run)
            except Exception as error:  # storage backends raise their own types
                failed += 1
                self.stderr.write(f"transcript {transcript.pk}: failed ({type(error).__name__})")
                continue
            totals += counts
            if counts["ambiguous"] or counts["kept"]:
                self.stdout.write(f"transcript {transcript.pk}: ambiguous={counts['ambiguous']} kept={counts['kept']}")
        self.stdout.write(
            f"transcripts={transcripts} assigned={totals['assigned']} current={totals['current']} "
            f"ambiguous={totals['ambiguous']} kept={totals['kept']} unmatched={totals['unmatched']} failed={failed}"
        )
        if dry_run:
            self.stdout.write("dry run, nothing written")
        if failed:
            raise CommandError(f"{failed} transcript(s) failed")
