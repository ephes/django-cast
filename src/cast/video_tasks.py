"""Convert uploaded videos with the conversion service.

This module knows what a video needs. The way to the service and back is in ``cast.conversion``.
"""

from __future__ import annotations

import logging
from functools import partial
from typing import IO, Any
from uuid import uuid4

from django.core.files import File
from django.core.files.storage import Storage
from django.db import router, transaction
from django.db.models import QuerySet
from django.utils import timezone

from . import appsettings
from .conversion import resume, submit
from .file_replacement import claim_row_write
from .mediahelm import is_configured
from .models import Video, VideoRendition
from .models.conversion_job import ConversionJob

logger = logging.getLogger(__name__)

Status = VideoRendition.Status


def current_target() -> dict[str, int]:
    return {"long_edge": appsettings.CAST_VIDEO_LONG_EDGE, "max_fps": appsettings.CAST_VIDEO_MAX_FPS}


def queue_conversion(video: Video, *, again: bool = False) -> bool:
    """Order the conversion of a new or replaced original once the transaction is committed.

    ``again`` starts it anew in every case; the result of an earlier order is then not wanted anymore.
    Return whether a conversion was ordered.
    """
    if not is_configured():
        return False
    using = video._state.db or router.db_for_write(Video, instance=video)
    with transaction.atomic(using=using):
        # Two requests for the same video take turns.
        claim_row_write(Video, video.pk, using=using)
        source_name = Video.objects.using(using).filter(pk=video.pk).values_list("original", flat=True).first()
        if not source_name:
            return False
        rendition = VideoRendition.objects.using(using).filter(video_id=video.pk, name=VideoRendition.WEB).first()
        if rendition is None:
            rendition = VideoRendition(video_id=video.pk)
        elif rendition.source_name != source_name:
            _delete_after_commit(rendition.file.name, using)
            rendition.file = ""
        elif not again:
            return False
        rendition.source_name = source_name
        rendition.target = current_target()
        rendition.status = Status.QUEUED
        rendition.attempt_id = uuid4()
        rendition.error_code = ""
        rendition.started_at = rendition.completed_at = None
        rendition.save(using=using)
        job = ConversionJob(
            key=rendition.attempt_id,
            kind=ConversionJob.Kind.VIDEO,
            object_id=rendition.pk,
            source_name=source_name,
            request=rendition.target,
        )
        submit(job, using=using)
    return True


def cancel_conversion(video: Video) -> bool:
    """Stop a waiting or running conversion. A worker then deletes it at the service, too."""
    using = video._state.db or router.db_for_write(Video, instance=video)
    active = VideoRendition.objects.using(using).filter(
        video_id=video.pk, name=VideoRendition.WEB, status__in=VideoRendition.ACTIVE_STATUSES
    )
    was_active = _end(active, video.pk, status=Status.CANCELED, attempt_id=uuid4())
    if was_active:
        resume(using)
    return was_active


def needs_conversion(video: Video, *, retry_failed: bool = False) -> bool:
    """Whether ``convert_videos`` has to order this video. A conversion that somebody canceled stays canceled."""
    if not video.original:
        return False
    rendition = video.web_rendition
    if rendition is None or rendition.source_name != video.original.name:
        return True
    if rendition.status == Status.SUCCEEDED:
        return rendition.target != current_target()
    if rendition.status == Status.FAILED:
        return retry_failed
    # Its job can be missing, for example after a restore of only some tables.
    return rendition.is_active and not (
        ConversionJob.objects.using(video._state.db).filter(key=rendition.attempt_id).exists()
    )


# What cast.conversion calls for every job of a video. The key of the job is the permission to change the rendition.


def is_wanted(job: ConversionJob) -> bool:
    return _attempt(job).filter(video__original=job.source_name).exists()


def _attempt(job: ConversionJob) -> QuerySet[VideoRendition]:
    return VideoRendition.objects.using(job.database).filter(
        pk=job.object_id, attempt_id=job.key, status__in=VideoRendition.ACTIVE_STATUSES
    )


def get_storage() -> Storage:
    return Video._meta.get_field("original").storage


def show_state(job: ConversionJob) -> None:
    if job.state == ConversionJob.State.FAILED:
        if rendition := _attempt(job).first():
            _end(_attempt(job), rendition.video_id, status=Status.FAILED, error_code=job.error_code)
    elif job.state == ConversionJob.State.RUNNING:
        _attempt(job).update(status=Status.RUNNING, started_at=timezone.now())
    else:
        _attempt(job).update(status=Status.QUEUED, started_at=None)


def store(job: ConversionJob, outputs: list[dict[str, Any]], files: list[IO[bytes]]) -> None:
    """Store the converted video and show it, unless it was superseded or stored meanwhile."""
    using = job.database
    [output], [file] = outputs, files
    stored = VideoRendition()
    # Its name must not tell the name of the original. Noted first, so that nothing is left if this worker dies.
    filename = f"{uuid4().hex}.mp4"
    with transaction.atomic(using=using):
        row = ConversionJob.objects.using(using).select_for_update().filter(pk=job.pk).first()
        if row is None:
            return
        row.stored_names.append(stored.file.field.generate_filename(stored, filename))
        row.save(using=using, update_fields=["stored_names"])
    stored.file.save(filename, File(file), save=False)
    name, published = stored.file.name, 0
    try:
        with transaction.atomic(using=using):
            rendition = _attempt(job).filter(video__original=job.source_name).first()
            if rendition is not None:
                # Page caches watch this table for changes.
                claim_row_write(Video, rendition.video_id, using=using)
                published = (
                    _attempt(job)
                    .filter(video__original=job.source_name)
                    .update(
                        status=Status.SUCCEEDED,
                        file=name,
                        width=output["width"],
                        height=output["height"],
                        duration=output["duration"],
                        error_code="",
                        completed_at=timezone.now(),
                    )
                )
            if published:
                assert rendition is not None
                _delete_after_commit(rendition.file.name, using)
    finally:
        # An error may also reach us after the commit.
        if not published or not _is_used(name, using):
            _delete(name)


def clean_up(job: ConversionJob) -> None:
    """Delete what a worker has left that died while it stored the result."""
    using = job.database
    stored_names = ConversionJob.objects.using(using).filter(pk=job.pk).values_list("stored_names", flat=True).first()
    for name in stored_names or []:
        if not _is_used(name, using):
            _delete(name)
    # Code that saves the model directly may have replaced the original meanwhile.
    if rendition := _attempt(job).select_related("video").first():
        queue_conversion(rendition.video)


def _is_used(name: str, using: str) -> bool:
    return VideoRendition.objects.using(using).filter(file=name).exists()


def _end(attempt: QuerySet[VideoRendition], video_id: int, **changes: object) -> bool:
    """End an attempt without a result. Return whether it was still there."""
    using = attempt.db
    with transaction.atomic(using=using):
        # The page may say now that the video cannot be played, and page caches watch this table.
        claim_row_write(Video, video_id, using=using)
        return bool(attempt.update(completed_at=timezone.now(), **changes))


def _delete_after_commit(name: str | None, using: str) -> None:
    if name:
        transaction.on_commit(partial(_delete, name), using=using)


def _delete(name: str) -> None:
    try:
        VideoRendition().file.storage.delete(name)
    except Exception:
        logger.warning("Could not delete the old video rendition %s; media_stale finds it.", name, exc_info=True)
