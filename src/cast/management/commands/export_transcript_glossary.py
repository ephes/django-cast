import json
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser

from cast.models import TranscriptGlossaryTerm
from cast.models.transcript_glossary import GlossaryValidationContext

from . import import_transcript_glossary as importer


class Command(BaseCommand):
    help = "Export one podcast's transcript glossary to stdout as importable JSON."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("podcast", help="Podcast page id or unique slug.")
        parser.add_argument("--include-notes", action="store_true", help="Include internal editorial notes.")

    def handle(self, *args: Any, **options: Any) -> None:
        podcast = importer.Command.get_podcast(options["podcast"])
        terms = TranscriptGlossaryTerm.objects.using(podcast._state.db).filter(podcast=podcast)
        include_notes = options["include_notes"]
        if not include_notes:
            terms = terms.defer("notes")
        context = GlossaryValidationContext.for_podcast(podcast, ())
        entries: list[tuple[str, str]] = []
        size = len("[]\n")
        for term in terms[: importer.MAX_ENTRIES + 1].iterator():
            if len(entries) == importer.MAX_ENTRIES:
                raise CommandError(f"Glossary exceeds {importer.MAX_ENTRIES} entries.")
            variants = sorted(term.variant_list)
            entry: dict[str, Any] = {"term": term.term, "variants": variants}
            if include_notes:
                entry["notes"] = term.notes
            try:
                term._meta.get_field("term").clean(term.term, term)
                term.clean_with_context(context)
            except ValidationError as exc:
                reason = "; ".join(exc.messages)
                raise CommandError(f"Glossary term {term.pk} fails import validation: {reason}") from exc
            if term.term != " ".join(term.term.split()):
                raise CommandError(f"Glossary term {term.pk} has surrounding or repeated whitespace in its term.")
            for field, values in (("term", [term.term]), ("variants", variants), ("notes", [entry.get("notes", "")])):
                if any(importer._INVALID_DATABASE_TEXT.search(value) for value in values):
                    raise CommandError(f"Glossary term {term.pk} has a NUL or lone surrogate in its {field}.")
            context.accept(term)
            # ASCII JSON also makes the byte budget independent of multibyte spellings.
            encoded = json.dumps(entry, separators=(",", ":"))
            size += len(encoded) + bool(entries)
            if size > importer.MAX_INPUT_BYTES:
                raise CommandError(f"Glossary exceeds {importer.MAX_INPUT_BYTES} bytes.")
            entries.append((term.term, encoded))
        self.stdout.write("[" + ",".join(encoded for _, encoded in sorted(entries)) + "]")
