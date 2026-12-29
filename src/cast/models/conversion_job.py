"""What the site has ordered from the service that converts images and videos."""

from uuid import uuid4

from django.db import models, router
from django.utils.translation import gettext_lazy as _

ERROR_TEXTS = {
    "bad_input": _("The file is damaged or of an unknown type. Upload it again or in another format."),
    "too_many_pixels": _("The image has too many pixels. Upload a smaller version."),
    "input_too_large": _("The file is too large to be converted. Upload a smaller version."),
    "conversion_failed": _("The file can be read, but not converted. Upload it in another format."),
    "source_missing": _("The uploaded file is missing."),
    "timeout": _("The conversion took too long."),
    "interrupted": _("The conversion was interrupted several times. The file is probably fine, so try again."),
}


def get_error_text(code: str) -> str:
    """One sentence for editors."""
    return str(ERROR_TEXTS.get(code, _("An error occurred. Your administrator finds it in the log.")))


class ConversionJob(models.Model):
    """One image or video at the service. ``cast.conversion`` is the only code that changes it.

    The row exists until its results are stored and the service has deleted its copy. Of an image that cannot
    be converted it stays, so that nobody orders the same again.
    """

    class Kind(models.TextChoices):
        IMAGE = "image"
        VIDEO = "video"

    class State(models.TextChoices):
        WAITING = "waiting", _("Waiting for conversion")
        RUNNING = "running", _("Is being converted")
        DONE = "done", _("Converted")
        FAILED = "failed", _("Conversion failed")

    PENDING = (State.WAITING, State.RUNNING)

    # The name of the job at the service. Of a video it is also the ``attempt_id`` of the rendition.
    key = models.UUIDField(unique=True, default=uuid4)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    # The image or the rendition of the video. Not a foreign key: the job at the service has to be
    # deleted after the image or the video is gone.
    object_id = models.PositiveBigIntegerField()
    # The original as it was when the job was ordered. An editor may replace it.
    source_name = models.CharField(max_length=255)
    source_hash = models.CharField(max_length=40, blank=True)
    # What the service should do, in its own words, and for images the filters of Wagtail in the same order.
    request = models.JSONField(default=dict)
    filter_specs = models.JSONField(default=list)
    # A page that visitors see shows something else until the results are there.
    is_for_page = models.BooleanField(default=False)
    # The bytes of the original. Known from just before the first request on: then the service may have the job.
    size = models.PositiveBigIntegerField(null=True)
    remote_id = models.CharField(max_length=64, blank=True)
    state = models.CharField(max_length=8, choices=State.choices, default=State.WAITING)
    error_code = models.CharField(max_length=32, blank=True)
    tries = models.PositiveSmallIntegerField(default=0)
    # A worker is busy with the job, or it rests after an error.
    not_before = models.DateTimeField(null=True)
    looked_at = models.DateTimeField(null=True)
    # The queued task that looks after the job.
    run = models.UUIDField(default=uuid4)
    # Files that a worker has begun to store. If it dies, they are deleted at the end.
    stored_names = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"{self.kind} {self.object_id}"

    @property
    def database(self) -> str:
        return self._state.db or router.db_for_write(type(self), instance=self)

    @property
    def error_text(self) -> str:
        return get_error_text(self.error_code)
