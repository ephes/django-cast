from argparse import ArgumentParser
from collections.abc import Iterator
from typing import Any, TextIO, cast

from django.core.management.base import BaseCommand, CommandError, OutputWrapper
from django.db import router
from django.db.models import Count, Max, QuerySet
from rich.console import Console
from rich.progress import track

from ...models import Video
from ._selectors import positive_id

VIDEO_BATCH_SIZE = 200


def _video_pages(videos: QuerySet[Video], last_at_start: int | None) -> Iterator[Video]:
    """Enumerate a bounded PK range with no query cursor open during publication."""
    if last_at_start is None:
        return
    admitted = videos.filter(pk__lte=last_at_start)
    remaining = admitted
    while page := list(remaining[:VIDEO_BATCH_SIZE]):
        yield from page
        remaining = admitted.filter(pk__gt=page[-1].pk)
        del page


def _selected_videos(videos: QuerySet[Video], ids: list[int]) -> Iterator[Video]:
    def batches() -> Iterator[list[int]]:
        for start in range(0, len(ids), VIDEO_BATCH_SIZE):
            yield ids[start : start + VIDEO_BATCH_SIZE]

    missing = set(ids)
    for batch in batches():
        missing.difference_update(videos.filter(pk__in=batch).values_list("pk", flat=True))
    if missing:
        raise CommandError(f"Unknown video IDs: {', '.join(map(str, sorted(missing)))}")

    def load_pages() -> Iterator[Video]:
        for batch in batches():
            rows = videos.in_bulk(batch)
            if gone := set(batch) - rows.keys():
                raise CommandError(f"Selected videos disappeared: {', '.join(map(str, sorted(gone)))}")
            for pk in batch:
                yield rows[pk]

    return load_pages()


class _ProgressConsole(Console):
    def on_broken_pipe(self) -> None:
        # Keep the progress failure in the command's error path instead of exiting Rich.
        self.quiet = True
        raise BrokenPipeError


class Command(BaseCommand):
    help = "recalc the poster images for videos from the videos"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--video", action="append", metavar="ID", help="Process only this video (repeatable).")

    def handle(self, *args: Any, **options: Any) -> None:
        processed = errors = 0

        def report(stream: OutputWrapper, message: str, receipt: str) -> None:
            try:
                stream.write(message)
                stream.flush()
            except Exception:
                raise CommandError(
                    f"Poster backfill {receipt} failed: processed={processed} errors={errors}"
                ) from None

        using = router.db_for_write(Video)
        videos = Video.objects.using(using).order_by("pk")
        if options["video"] is None:
            scope = videos.aggregate(last_pk=Max("pk"), total=Count("pk"))
            selected = _video_pages(videos, scope["last_pk"])
            total = scope["total"]
        else:
            ids = sorted({positive_id(value, Video, using=using) for value in options["video"]})
            selected = _selected_videos(videos, ids)
            total = len(ids)
        # Rich redraws in place; OutputWrapper.write() would append a newline to every refresh.
        console = _ProgressConsole(file=cast(TextIO, self.stdout._out))
        try:
            for video in track(
                selected,
                total=total,
                description="Recalculating video posters",
                console=console,
                disable=not self.stdout.isatty(),
                auto_refresh=False,
            ):
                processed += 1
                try:
                    video.publish_missing_poster()
                except Exception:
                    errors += 1
                    report(
                        self.stderr,
                        f"error recalculating poster for video {video.pk}: generation/publication failed",
                        "diagnostic",
                    )
        except OSError:
            raise CommandError(f"Poster backfill progress failed: processed={processed} errors={errors}") from None

        report(self.stdout, f"processed={processed} errors={errors}", "summary")
        if errors:
            raise CommandError(f"{errors} of {processed} video posters could not be recalculated")
