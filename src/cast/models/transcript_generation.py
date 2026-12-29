from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _
from wagtail.models import Site

from .audio import Audio

DEFAULT_POLL_TIMEOUT_SECONDS = 900.0
STALE_MARGIN_SECONDS = 15 * 60.0


def _get_seconds_setting(name: str, default: float) -> float:
    """Resolve a numeric seconds setting from Django settings, then the environment.

    Used only for stale-row recovery, independently of the client duration
    validation. This avoids importing ``cast.voxhelm`` during model loading.
    """
    value = getattr(settings, name, None)
    if value in {None, ""}:
        value = os.getenv(name, default)
        if value == "":
            value = default
    try:
        return float(str(value))
    except (TypeError, ValueError) as exc:
        raise ImproperlyConfigured(
            f"{name} must be configured as a numeric value in seconds through a Django setting or environment variable."
        ) from exc


def get_transcript_generation_stale_after() -> timedelta:
    """Age after which a queued or running generation counts as interrupted.

    Defaults to ``CAST_VOXHELM_POLL_TIMEOUT`` plus 15 minutes, because a live
    completion task gives up after the poll timeout and only needs a short
    margin to download and save artifacts.
    """
    poll_timeout = _get_seconds_setting("CAST_VOXHELM_POLL_TIMEOUT", DEFAULT_POLL_TIMEOUT_SECONDS)
    stale_after = _get_seconds_setting("CAST_VOXHELM_STALE_AFTER", poll_timeout + STALE_MARGIN_SECONDS)
    return timedelta(seconds=stale_after)


class TranscriptGeneration(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        RUNNING = "running", _("Running")
        SUCCEEDED = "succeeded", _("Succeeded")
        FAILED = "failed", _("Failed")

    ACTIVE_STATUSES = {Status.QUEUED, Status.RUNNING}

    audio = models.OneToOneField(Audio, on_delete=models.CASCADE, related_name="transcript_generation")
    site = models.ForeignKey(Site, on_delete=models.SET_NULL, null=True, blank=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    attempt_id = models.UUIDField(default=uuid4, editable=False)
    task_ref = models.CharField(max_length=255)
    voxhelm_job_id = models.CharField(max_length=255, blank=True)
    task_result_id = models.CharField(max_length=255, blank=True)
    source_url = models.URLField(max_length=1000, blank=True)
    # The audio file last uploaded to Voxhelm: {"id": "...", "file": "cast_audio/a.mp3", "size": 123}.
    # A retry names the same upload again, or Voxhelm would not recognize its job.
    voxhelm_upload = models.JSONField(null=True, blank=True, editable=False)
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # Which transcript Voxhelm had doubts about, and its warning codes:
    # {"source_fingerprint": "...", "warnings": ["speaker_count_mismatch"]}
    diarization_quality = models.JSONField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ("-updated_at",)

    def queue_submission(
        self,
        *,
        task_ref: str,
        voxhelm_job_id: str,
        source_url: str,
        task_result_id: str,
        site: Site | None,
        requested_by: Any | None,
    ) -> None:
        self.attempt_id = uuid4()
        self.task_ref = task_ref
        self.voxhelm_job_id = voxhelm_job_id
        self.task_result_id = task_result_id
        self.source_url = source_url
        self.site = site
        self.requested_by = requested_by
        self.status = self.Status.QUEUED
        self.error_message = ""
        self.started_at = None
        self.completed_at = None
        self.save(
            update_fields=[
                "attempt_id",
                "task_ref",
                "voxhelm_job_id",
                "task_result_id",
                "source_url",
                "site",
                "requested_by",
                "status",
                "error_message",
                "started_at",
                "completed_at",
                "updated_at",
            ]
        )

    def mark_running(self) -> None:
        self.status = self.Status.RUNNING
        self.error_message = ""
        self.started_at = timezone.now()
        self.completed_at = None
        self.save(update_fields=["status", "error_message", "started_at", "completed_at", "updated_at"])

    def mark_succeeded(self) -> None:
        self.status = self.Status.SUCCEEDED
        self.error_message = ""
        self.completed_at = timezone.now()
        self.save(update_fields=["status", "error_message", "completed_at", "updated_at"])

    @property
    def activity_started_at(self) -> datetime:
        """Timestamp the staleness check measures from for an active row."""
        if self.status == self.Status.RUNNING and self.started_at is not None:
            return self.started_at
        return self.updated_at

    @property
    def is_stale(self) -> bool:
        """True for a queued or running row whose worker was interrupted.

        A worker restart (deploy, restore, SIGKILL) can stop the completion
        task before it records a terminal status. Such a row would otherwise
        block regeneration forever.
        """
        if self.status not in self.ACTIVE_STATUSES:
            return False
        return timezone.now() - self.activity_started_at > get_transcript_generation_stale_after()

    @property
    def is_active(self) -> bool:
        return self.status in self.ACTIVE_STATUSES and not self.is_stale


def end_generation_of_replaced_audio(audio: Audio, *, using: str) -> str:
    """End a running transcription whose audio file was replaced, and return the message for editors.

    Whoever works on it notices at the next step that the attempt is over, at the latest before the import. The
    attempt gets a new identity, so that a late answer about the old one cannot bring it back.
    """
    message = gettext("The audio file was replaced before its transcript was finished. Generate the transcript again.")
    now = timezone.now()
    unfinished = (
        TranscriptGeneration.objects.using(using)
        .filter(audio_id=audio.pk)
        .exclude(status=TranscriptGeneration.Status.SUCCEEDED)
    )
    # A storage may keep the URL, and Voxhelm answers the same name and URL with the job of the old file.
    unfinished.update(task_ref=f"cast-audio-{audio.pk}-{now:%Y%m%d%H%M%S%f}", attempt_id=uuid4())
    unfinished.filter(status__in=TranscriptGeneration.ACTIVE_STATUSES).update(
        status=TranscriptGeneration.Status.FAILED, error_message=message, completed_at=now, updated_at=now
    )
    return message
