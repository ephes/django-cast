"""The version of a video that visitors get, and the state of its conversion."""

from uuid import uuid4

from django.db import models
from django.utils.translation import gettext_lazy as _

from .conversion_job import get_error_text
from .video import Video


class VideoRendition(models.Model):
    """A converted copy of ``Video.original``. ``cast.video_tasks`` is the only code that changes it.

    ``attempt_id`` is the permission to write and the key of the ``ConversionJob``: each attempt gets a new
    one, so that a late result of an earlier attempt finds no row to change.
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
    error_code = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)

    # Otherwise the CMS would count it as a use of the video.
    wagtail_reference_index_ignore = True

    class Meta:
        constraints = [models.UniqueConstraint(fields=["video", "name"], name="cast_video_rendition_name")]

    def __str__(self) -> str:
        return f"{self.video_id} {self.name}"

    @property
    def is_active(self) -> bool:
        return self.status in self.ACTIVE_STATUSES

    @property
    def state_text(self) -> str:
        return str(self.get_status_display())

    @property
    def error_text(self) -> str:
        """One sentence for editors."""
        return get_error_text(self.error_code) if self.status == self.Status.FAILED else ""
