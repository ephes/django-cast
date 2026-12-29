from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import router

from ... import appsettings
from ...models import Video
from ...video_tasks import needs_conversion, queue_conversion


class Command(BaseCommand):
    help = (
        "Queue the conversion of all videos that have no version for visitors in the current format. "
        "This also starts conversions again whose task was lost."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--retry-failed", action="store_true", help="Convert videos again whose conversion failed."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not appsettings.CAST_VIDEO_CONVERTER:
            raise CommandError("CAST_VIDEO_CONVERTER is empty, so this site does not convert videos.")
        videos = Video.objects.using(router.db_for_write(Video)).order_by("pk")
        queued = 0
        # Without an open cursor, because an immediate backend converts right here.
        for pk in list(videos.values_list("pk", flat=True)):
            video = videos.filter(pk=pk).first()
            if video is not None and needs_conversion(video, retry_failed=options["retry_failed"]):
                queued += queue_conversion(video, again=True)
        self.stdout.write(f"queued={queued}")
