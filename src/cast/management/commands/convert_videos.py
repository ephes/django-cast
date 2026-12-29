from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import router

from ...conversion import resume
from ...mediahelm import is_configured
from ...models import Video
from ...video_tasks import needs_conversion, queue_conversion


class Command(BaseCommand):
    help = (
        "Queue the conversion of all videos that have no version for visitors in the current format. "
        "This also looks after all waiting images and videos at once, in case their task was lost."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--retry-failed", action="store_true", help="Convert videos again whose conversion failed."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not is_configured():
            raise CommandError("CAST_MEDIAHELM_API_BASE is empty, so this site does not convert videos.")
        videos = Video.objects.using(router.db_for_write(Video)).order_by("pk")
        resume(videos.db)
        queued = 0
        for pk in list(videos.values_list("pk", flat=True)):
            video = videos.filter(pk=pk).first()
            if video is not None and needs_conversion(video, retry_failed=options["retry_failed"]):
                queued += queue_conversion(video, again=True)
        self.stdout.write(f"queued={queued}")
