"""The version of a video that visitors get, and the state of its conversion."""

from datetime import timedelta
from uuid import uuid4

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .video import Video

# A conversion gives a sign of life every few seconds, but storing its result may take minutes.
STALE_AFTER = timedelta(minutes=10)

ERROR_TEXTS = {
    "not_a_video": _("The file contains no video that can be read. Upload it again or in another format."),
    "hdr_unsupported": _("The server cannot convert HDR videos. Its ffmpeg is too old or lacks zscale."),
    "bad_result": _("The converted video was incomplete. The uploaded file is probably damaged."),
    "source_missing": _("The uploaded file is missing."),
    "timeout": _("The conversion took too long."),
    "interrupted": _("The conversion was interrupted, for example by a restart of the server."),
    "not_queued": _("The conversion could not be started."),
}


class VideoRendition(models.Model):
    """A converted copy of ``Video.original``. ``cast.video_tasks`` is the only code that changes it.

    ``attempt_id`` is the permission to write: each attempt gets a new one, so that
    a late result of an earlier attempt finds no row to change.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", _("Waiting for conversion")
        RUNNING = "running", _("Is being converted")
        SUCCEEDED = "succeeded", _("Converted")
        FAILED = "failed", _("Conversion failed")
        CANCELED = "canceled", _("Conversion canceled")

    ACTIVE_STATUSES = {Status.QUEUED, Status.RUNNING}
    WEB = "web"

    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="renditions")
    name = models.CharField(max_length=32, default=WEB)
    # The name of the original that this version is made of. An editor may replace the original.
    source_name = models.CharField(max_length=255)
    # {"long_edge": 1920, "max_fps": 30}
    target = models.JSONField(default=dict)
    # Its name must not tell the name of the original.
    file = models.FileField(upload_to="cast_videos/web/", blank=True)
    width = models.PositiveIntegerField(null=True)
    height = models.PositiveIntegerField(null=True)
    duration = models.FloatField(null=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    attempt_id = models.UUIDField(default=uuid4)
    attempts = models.PositiveSmallIntegerField(default=0)
    error_code = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True)
    heartbeat_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)

    # Otherwise the CMS would count it as a use of the video.
    wagtail_reference_index_ignore = True

    class Meta:
        constraints = [models.UniqueConstraint(fields=["video", "name"], name="cast_video_rendition_name")]

    def __str__(self) -> str:
        return f"{self.video_id} {self.name}"

    @property
    def is_stale(self) -> bool:
        """The worker died: the row still says that it is running, but there is no sign of life."""
        return (
            self.status == self.Status.RUNNING
            and self.heartbeat_at is not None
            and timezone.now() - self.heartbeat_at >= STALE_AFTER
        )

    @property
    def is_active(self) -> bool:
        return self.status in self.ACTIVE_STATUSES and not self.is_stale

    @property
    def state_text(self) -> str:
        return str(ERROR_TEXTS["interrupted"] if self.is_stale else self.get_status_display())

    @property
    def error_text(self) -> str:
        """One sentence for editors. The output of ffmpeg is in the log only."""
        if self.status != self.Status.FAILED:
            return ""
        return str(ERROR_TEXTS.get(self.error_code, _("An error occurred. Your administrator finds it in the log.")))
