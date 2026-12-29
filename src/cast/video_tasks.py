"""Convert uploaded videos outside the request. ``cast.video_conversion`` does the actual work."""

from __future__ import annotations

import logging
import shutil
import tempfile
from contextlib import suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

from django.conf import settings
from django.core.files import File
from django.db import DatabaseError, router, transaction
from django.db.models import F, QuerySet
from django.utils import timezone
from django.utils.module_loading import import_string
from django_tasks import task

from . import appsettings
from .file_replacement import claim_row_write
from .media_probe import without_media_probe_budget
from .models import Video, VideoRendition
from .models.video_rendition import STALE_AFTER
from .video_conversion import ConversionError, Converted, Job, Target

logger = logging.getLogger(__name__)

# Mails and images on the same worker go first.
PRIORITY = -20
MAX_ATTEMPTS = 2
Status = VideoRendition.Status


def current_target() -> dict[str, int]:
    return {"long_edge": appsettings.CAST_VIDEO_LONG_EDGE, "max_fps": appsettings.CAST_VIDEO_MAX_FPS}


def queue_conversion(video: Video, *, again: bool = False) -> bool:
    """Queue the conversion of a new or replaced original once the transaction is committed.

    ``again`` starts it anew in every case; a running attempt then loses its right to write.
    Return whether a conversion was queued.
    """
    if not appsettings.CAST_VIDEO_CONVERTER:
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
        rendition.attempts = 0
        rendition.error_code = ""
        rendition.started_at = rendition.heartbeat_at = rendition.completed_at = None
        rendition.save(using=using)
        _start_after_commit(rendition.pk, rendition.attempt_id, using)
    return True


def cancel_conversion(video: Video) -> bool:
    """Stop a waiting or running conversion. ffmpeg ends within seconds."""
    active = VideoRendition.objects.using(video._state.db).filter(
        video_id=video.pk, name=VideoRendition.WEB, status__in=VideoRendition.ACTIVE_STATUSES
    )
    return _end(active, status=Status.CANCELED, attempt_id=uuid4())


def needs_conversion(video: Video, *, retry_failed: bool = False) -> bool:
    """Whether ``convert_videos`` has to queue this video. A conversion that somebody canceled stays canceled."""
    if not video.original:
        return False
    rendition = video.web_rendition
    if rendition is None or rendition.source_name != video.original.name:
        return True
    if rendition.status == Status.SUCCEEDED:
        return rendition.target != current_target()
    if rendition.status == Status.FAILED:
        return retry_failed
    # The task of a waiting conversion may be lost.
    return rendition.status == Status.QUEUED or rendition.is_stale


@task()
def convert_video(rendition_id: int, attempt_id: str, using: str) -> None:
    """Convert one video, or look after an attempt that has begun. Queued tasks refer to this name.

    Before it begins, an attempt queues the same task again for later. If the worker
    dies, that one finds an attempt without a sign of life and starts the next.
    """
    if not appsettings.CAST_VIDEO_CONVERTER:
        _attempt(rendition_id, attempt_id, using).filter(status=Status.QUEUED).update(status=Status.CANCELED)
        return
    now = timezone.now()
    is_mine = (
        _attempt(rendition_id, attempt_id, using)
        .filter(status=Status.QUEUED)
        .update(status=Status.RUNNING, attempts=F("attempts") + 1, started_at=now, heartbeat_at=now)
    )
    rendition = _attempt(rendition_id, attempt_id, using).filter(status=Status.RUNNING).select_related("video").first()
    if rendition is None:
        return
    if not is_mine and rendition.is_stale:
        shutil.rmtree(_workdir(rendition), ignore_errors=True)
        _fail(rendition, "interrupted", retry=True)
        return
    assert rendition.heartbeat_at is not None
    try:
        _enqueue(rendition.pk, rendition.attempt_id, using, run_after=rendition.heartbeat_at + STALE_AFTER)
    except Exception:
        logger.exception("Nobody will look after the conversion of video %s.", rendition.video_id)
    if is_mine:
        _convert(rendition)


def _convert(rendition: VideoRendition) -> None:
    video, workdir = rendition.video, _workdir(rendition)
    using = _database_of(rendition)
    logger.info("video=%s conversion attempt=%s started", video.pk, rendition.attempts)
    try:
        if video.original.name != rendition.source_name or not video.original.storage.exists(rendition.source_name):
            raise ConversionError("source_missing")
        source = video.original.url
        if not source.startswith("http"):
            source = video.original.path
        workdir.mkdir(mode=0o700)
        job = Job(
            source=source,
            target=Target(**rendition.target),
            workdir=workdir,
            time_limit=appsettings.CAST_VIDEO_TIME_LIMIT,
            alive=partial(_is_wanted, rendition),
        )
        # On an immediate backend this runs within the upload.
        with without_media_probe_budget():
            result = import_string(appsettings.CAST_VIDEO_CONVERTER)().convert(job)
        published = _is_wanted(rendition) and _publish(rendition, result)
    except ConversionError as error:
        logger.warning("video=%s conversion failed: %s", video.pk, error.code)
        _fail(rendition, error.code, retry=error.retry)
    except BaseException as error:
        # The second signal to a worker raises SystemExit.
        is_crash = isinstance(error, Exception)
        if not _fail(rendition, "crashed" if is_crash else "interrupted", retry=True) or not is_crash:
            raise  # the last attempt: the task fails, so that monitoring sees it
        logger.exception("video=%s conversion crashed", video.pk)
    else:
        logger.info("video=%s conversion %s", video.pk, "succeeded" if published else "superseded")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    # Code that saves the model directly may have replaced the original meanwhile.
    if fresh := Video.objects.using(using).filter(pk=video.pk).first():
        queue_conversion(fresh)


def _publish(rendition: VideoRendition, result: Converted) -> bool:
    """Store the result and show it, unless the attempt was superseded meanwhile."""
    using = _database_of(rendition)
    stored = VideoRendition()
    with result.path.open("rb") as converted:
        stored.file.save(f"{uuid4().hex}.mp4", File(converted), save=False)
    name, published = stored.file.name, 0
    try:
        with transaction.atomic(using=using):
            # Page caches watch this table for changes.
            claim_row_write(Video, rendition.video_id, using=using)
            if Video.objects.using(using).filter(pk=rendition.video_id, original=rendition.source_name).exists():
                published = _running(rendition).update(
                    status=Status.SUCCEEDED,
                    file=name,
                    width=result.width,
                    height=result.height,
                    duration=result.duration,
                    error_code="",
                    completed_at=timezone.now(),
                )
            if published:
                _delete_after_commit(rendition.file.name, using)
    finally:
        # An error may also reach us after the commit.
        if not published or not VideoRendition.objects.using(using).filter(file=name).exists():
            stored.file.storage.delete(name)
    return bool(published)


def _fail(rendition: VideoRendition, code: str, *, retry: bool) -> bool:
    """Note the failure or queue the second attempt. Return whether there is one."""
    using = _database_of(rendition)
    if retry and rendition.attempts < MAX_ATTEMPTS:
        attempt_id = uuid4()
        with transaction.atomic(using=using):
            if _running(rendition).update(status=Status.QUEUED, attempt_id=attempt_id, error_code=code):
                _start_after_commit(rendition.pk, attempt_id, using)
        return True
    _end(_running(rendition), status=Status.FAILED, error_code=code)
    return False


def _end(attempt: QuerySet[VideoRendition], **changes: object) -> bool:
    """End an attempt without a result. Return whether it was still there."""
    using = attempt.db
    video_id = attempt.values_list("video_id", flat=True).first()
    with transaction.atomic(using=using):
        # The page may say now that the video cannot be played, and page caches watch this table.
        claim_row_write(Video, video_id, using=using)
        return bool(attempt.update(completed_at=timezone.now(), **changes))


def _database_of(rendition: VideoRendition) -> str:
    return rendition._state.db or router.db_for_write(VideoRendition, instance=rendition)


def _is_wanted(rendition: VideoRendition) -> bool:
    """Give a sign of life. False: canceled, superseded or deleted."""
    try:
        return bool(_running(rendition).update(heartbeat_at=timezone.now()))
    except DatabaseError:
        # A locked database is no reason to throw the work away. The result is checked again.
        logger.warning("video=%s conversion could not give a sign of life", rendition.video_id, exc_info=True)
        return True


def _attempt(rendition_id: int, attempt_id: str | UUID, using: str) -> QuerySet[VideoRendition]:
    return VideoRendition.objects.using(using).filter(pk=rendition_id, attempt_id=attempt_id)


def _running(rendition: VideoRendition) -> QuerySet[VideoRendition]:
    return _attempt(rendition.pk, rendition.attempt_id, _database_of(rendition)).filter(status=Status.RUNNING)


def _workdir(rendition: VideoRendition) -> Path:
    # /tmp may be in memory, so use the directory for large uploads if the site has one.
    return Path(settings.FILE_UPLOAD_TEMP_DIR or tempfile.gettempdir()) / f"cast-video-{rendition.attempt_id}"


def _start_after_commit(rendition_id: int, attempt_id: UUID, using: str) -> None:
    transaction.on_commit(partial(_start, rendition_id, attempt_id, using), using=using)


def _start(rendition_id: int, attempt_id: UUID, using: str) -> None:
    try:
        _enqueue(rendition_id, attempt_id, using)
    except Exception:
        # The video is stored already, so do not answer the editor with an error.
        logger.exception("Could not queue video rendition %s; run convert_videos --retry-failed.", rendition_id)
        with suppress(DatabaseError):
            _end(_attempt(rendition_id, attempt_id, using), status=Status.FAILED, error_code="not_queued")


def _enqueue(rendition_id: int, attempt_id: UUID, using: str, *, run_after: datetime | None = None) -> None:
    queued = convert_video.using(backend=appsettings.CAST_VIDEO_TASK_BACKEND)
    backend = queued.get_backend()
    # django-tasks 0.7, used by Wagtail 7.0, has no such flag: every backend takes a priority.
    if getattr(backend, "supports_priority", True):
        queued = queued.using(priority=PRIORITY)
    if run_after is not None:
        if not backend.supports_defer:
            return
        queued = queued.using(run_after=run_after)
    queued.enqueue(rendition_id, str(attempt_id), using)


def _delete_after_commit(name: str | None, using: str) -> None:
    if name:
        transaction.on_commit(partial(_delete, name), using=using)


def _delete(name: str) -> None:
    try:
        VideoRendition().file.storage.delete(name)
    except Exception:
        logger.warning("Could not delete the old video rendition %s; media_stale finds it.", name, exc_info=True)
