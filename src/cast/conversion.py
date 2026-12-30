"""Have images and videos converted by the service that ``CAST_MEDIAHELM_API_BASE`` names.

The way is the same for both: note the job, send the file, look after it, fetch the results, delete the job at the
service. ``cast.image_conversion`` and ``cast.video_tasks`` know what is special about their kind.

A single task looks after all jobs. It takes one step with each of them, queues itself again for later and ends, so
that the worker is free while the service computes or cannot be reached. Every step may happen twice, because the
service knows a job by its key and results are stored under a lock. So nobody has to find out whether another
worker is still alive: if it seems to be gone, the step is simply done again.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import timedelta
from functools import partial
from io import BytesIO
from tempfile import SpooledTemporaryFile
from time import monotonic
from typing import IO, Any, Protocol
from uuid import UUID, uuid4

from django.conf import settings
from django.core.files.storage import Storage
from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone
from django_tasks import task

from . import appsettings
from .mediahelm import MediahelmClient, MediahelmError, is_configured
from .models.conversion_job import ConversionJob
from .parallel import run_parallel

logger = logging.getLogger(__name__)

# Mails on the same worker go first.
PRIORITY = -10
# One run of the task ends after this time and goes on in the next one, so that mails can go in between.
RUN_SECONDS = 20.0
# Proxies often end a request after a minute, so large files are sent in pieces.
PIECE_BYTES = 64 * 1024 * 1024
# Seconds between two looks. They get longer as long as nothing happens.
FIRST_PAUSE = {ConversionJob.Kind.IMAGE: 1.0, ConversionJob.Kind.VIDEO: 10.0}
LONGEST_PAUSE = 120.0
LONGEST_PAUSE_WHILE_RUNNING = 30.0
# A worker that is silent for so long has died, or it does something large. Both are fine.
BUSY = timedelta(minutes=10)
# After an unexpected error: 1, 2, 4 … minutes, an hour in all.
FIRST_REST = timedelta(minutes=1)
MAX_TRIES = 6
MEMORY_BYTES = 5 * 1024 * 1024
State = ConversionJob.State


class Kind(Protocol):
    """What ``cast.image_conversion`` and ``cast.video_tasks`` offer."""

    def is_wanted(self, job: ConversionJob) -> bool:
        """Whether the original is still the same and somebody waits for the results."""

    def get_storage(self) -> Storage:
        """Where the originals are."""

    def show_state(self, job: ConversionJob) -> None:
        """The state has changed."""

    def store(self, job: ConversionJob, outputs: list[dict[str, Any]], files: list[IO[bytes]]) -> None:
        """Store the results, unless they are not wanted anymore. This may happen twice, even at the same time."""

    def clean_up(self, job: ConversionJob) -> None:
        """The job has ended in one way or another."""


def submit(job: ConversionJob, *, using: str) -> None:
    """Note a job. A worker begins with it once the transaction is committed."""
    job.save(using=using)
    transaction.on_commit(partial(_start, job.run, using), using=using)


def resume(using: str) -> None:
    """Look after all jobs now, in case their task was lost or something has changed."""
    run = uuid4()
    if _open_jobs(using).update(run=run):
        transaction.on_commit(partial(_start, run, using), using=using)


@task()
def look_after_jobs(run: str, using: str, pause: float = 0) -> None:
    """Take one step with every job. Queued tasks refer to this name.

    Every job names the run that looks after it, and each run takes over all jobs. So however many
    tasks are queued, only one of them finds something to do.
    """
    if not is_configured():
        return
    mine = _take_over(UUID(run), using)
    if mine is None:
        return
    # If this worker dies, the jobs still name this task.
    _enqueue(mine, using, pause, after=BUSY)
    next_pause = _work(mine, using, pause)
    with transaction.atomic(using=using):
        if following := _take_over(mine, using):
            _enqueue(following, using, next_pause, after=timedelta(seconds=next_pause))


def _open_jobs(using: str) -> QuerySet[ConversionJob]:
    """All but the notes about images that cannot be converted."""
    return ConversionJob.objects.using(using).exclude(kind=ConversionJob.Kind.IMAGE, state=State.FAILED, size=None)


def _take_over(run: UUID, using: str) -> UUID | None:
    jobs = _open_jobs(using)
    following = uuid4()
    return following if jobs.filter(run=run).exists() and jobs.update(run=following) else None


def _start(run: UUID, using: str) -> None:
    try:
        _enqueue(run, using)
    except Exception:
        # The image or video is stored already, so do not answer the editor with an error.
        logger.exception("Could not queue the conversions; the next one takes them along.")


def _enqueue(run: UUID, using: str, pause: float = 0, *, after: timedelta | None = None) -> None:
    queued = look_after_jobs.using(backend=appsettings.CAST_RENDITION_TASK_BACKEND)
    backend = queued.get_backend()
    if not backend.supports_defer:
        # It would run right here, within the request of an editor or a visitor.
        logger.error("Images and videos wait: CAST_RENDITION_TASK_BACKEND has to be a database backend.")
        return
    # django-tasks 0.7, used by Wagtail 7.0, has no such flag: every backend takes a priority.
    if getattr(backend, "supports_priority", True):
        queued = queued.using(priority=PRIORITY)
    if after:
        queued = queued.using(run_after=timezone.now() + after)
    queued.enqueue(str(run), using, pause)


def _work(run: UUID, using: str, pause: float) -> float:
    """Take a step with every job until the time is up. Return the seconds until the next look."""
    client, deadline = MediahelmClient(), monotonic() + RUN_SECONDS
    jobs = _open_jobs(using)
    moved = False
    # New jobs first, then those that nobody has looked at for the longest time, so that all of them get their turn.
    # Images come before videos: they are small, and one video can take the whole time.
    turns = jobs.order_by(F("looked_at").asc(nulls_first=True), "kind", "pk")
    for pk in list(turns.values_list("pk", flat=True)):
        if not jobs.filter(run=run).exists():
            break  # A newer task has taken over.
        if monotonic() >= deadline:
            break
        job = _claim(pk, using)
        if job is None:
            continue
        claimed_until, job.not_before = job.not_before, None
        try:
            moved |= _take_step(client, job, deadline)
        except MediahelmError as error:
            # The service is not there, or it does not know this site. The others would not get further either.
            level = logging.ERROR if error.code == "unauthorized" else logging.WARNING
            logger.log(level, "Images and videos wait for the service: %s", error)
            break
        finally:
            jobs.filter(pk=pk, not_before=claimed_until).update(not_before=job.not_before)
    if moved and monotonic() >= deadline:
        return 0
    kinds = set(jobs.values_list("kind", flat=True))
    first = min((FIRST_PAUSE[ConversionJob.Kind(kind)] for kind in kinds), default=0.0)
    if moved:
        return first
    is_running = jobs.filter(state=State.RUNNING).exists()
    return min(max(first, pause) * 1.5, LONGEST_PAUSE_WHILE_RUNNING if is_running else LONGEST_PAUSE)


def _claim(pk: int, using: str) -> ConversionJob | None:
    """Keep other workers from doing the same at the same time. ``None``: one of them is busy, or the job rests."""
    now = timezone.now()
    free = _open_jobs(using).filter(Q(not_before=None) | Q(not_before__lte=now), pk=pk)
    return (
        ConversionJob.objects.using(using).filter(pk=pk).first()
        if free.update(not_before=now + BUSY, looked_at=now)
        else None
    )


def _get_kind(job: ConversionJob) -> Kind:
    from . import image_conversion, video_tasks

    return image_conversion if job.kind == ConversionJob.Kind.IMAGE else video_tasks


def _take_step(client: MediahelmClient, job: ConversionJob, deadline: float) -> bool:
    """Do what can be done now. Return whether that changed something."""
    kind = _get_kind(job)
    try:
        if job.state not in ConversionJob.PENDING or not kind.is_wanted(job):
            _discard(client, job, kind)
            return True
        if job.size is None:
            storage = kind.get_storage()
            if not storage.exists(job.source_name):
                _fail(job, kind, "source_missing")
                return True
            job.size = storage.size(job.source_name)
            _save(job, "size")
        if job.remote_id:
            remote = client.look(job.remote_id)
        else:
            remote = _create(client, job)
        return _advance(client, job, kind, remote, deadline)
    except MediahelmError as error:
        return _handle_refusal(job, kind, error)
    except Exception:  # Every storage has errors of its own.
        logger.exception("%s=%s conversion could not go on", job.kind, job.object_id)
        _rest(job, kind, "crashed")
        return False


def _create(client: MediahelmClient, job: ConversionJob) -> dict[str, Any]:
    assert job.size is not None
    remote = client.create(job.key, job.kind, job.size, job.request)
    job.remote_id = remote["id"]
    _save(job, "remote_id")
    return remote


def _advance(client: MediahelmClient, job: ConversionJob, kind: Kind, remote: dict[str, Any], deadline: float) -> bool:
    state = remote["state"]
    if state == "waiting":
        _send(client, job, kind, remote["received"], deadline)
        return True
    if state == "succeeded":
        _fetch(client, job, kind, remote["outputs"])
        job.state = State.DONE
        _save(job, "state")
        logger.info("%s=%s conversion succeeded", job.kind, job.object_id)
        _discard(client, job, kind)
        return True
    if state == "failed":
        error = remote["error"]
        if error["retry"]:
            client.delete(job.remote_id)
            _forget(job)
            _rest(job, kind, error["code"])
        else:
            _fail(job, kind, error["code"])
            _discard(client, job, kind)
        return True
    shown = State.RUNNING if state == "running" else State.WAITING
    if job.state == shown:
        return False
    job.state = shown
    _save(job, "state")
    kind.show_state(job)
    return True


def _handle_refusal(job: ConversionJob, kind: Kind, error: MediahelmError) -> bool:
    if error.code in {MediahelmError.UNREACHABLE, "unauthorized"}:
        raise error
    logger.info("%s=%s conversion: %s", job.kind, job.object_id, error)
    if error.code == "not_found":
        # It has expired, for example because no machine was there for a day. Start again.
        _forget(job)
        job.not_before = timezone.now() + FIRST_REST
        return True
    if error.code == "bad_download":
        _rest(job, kind, error.code)
    elif not error.retry:
        _fail(job, kind, error.code)
        return True
    return False


def _send(client: MediahelmClient, job: ConversionJob, kind: Kind, offset: int, deadline: float) -> None:
    """Send the original, or go on where an earlier attempt ended. The next look finds out how far it got."""
    assert job.size is not None
    if offset >= job.size:
        client.send(job.remote_id, BytesIO(), offset=job.size, length=0)
        return
    with _open_at(kind.get_storage(), job.source_name, offset) as source:
        while offset < job.size and monotonic() < deadline:
            length = min(PIECE_BYTES, job.size - offset)
            remote = client.send(job.remote_id, source, offset=offset, length=length)
            offset += length
            if remote["received"] != offset:
                return


@contextmanager
def _open_at(storage: Storage, name: str, offset: int) -> Iterator[Any]:
    with storage.open(name, "rb") as stored:
        if (s3_object := getattr(stored, "obj", None)) is not None:
            # The file of django-storages would load all of the object first.
            with closing(s3_object.get(Range=f"bytes={offset}-")["Body"]) as body:
                yield body
        else:
            stored.seek(offset)
            yield stored


def _fetch(client: MediahelmClient, job: ConversionJob, kind: Kind, outputs: list[dict[str, Any]]) -> None:
    # Without a name in the file system, so that nothing is left if the worker dies.
    files: list[IO[bytes]] = [SpooledTemporaryFile(MEMORY_BYTES, dir=settings.FILE_UPLOAD_TEMP_DIR) for _ in outputs]
    try:
        run_parallel(
            lambda number: client.fetch(job.remote_id, number, outputs[number], files[number]), range(len(files))
        )
        kind.store(job, outputs, files)
    finally:
        for file in files:
            file.close()


def _discard(client: MediahelmClient, job: ConversionJob, kind: Kind) -> None:
    """Delete the job at the service, then the note about it."""
    try:
        if job.size is not None:
            # If the answer to the first request got lost, the same request tells the id.
            client.delete(job.remote_id or _create(client, job)["id"])
    except MediahelmError as error:
        if error.retry or error.code == "unauthorized":
            raise
        # The service has refused the job, so there is nothing to delete.
    kind.clean_up(job)
    if job.state == State.FAILED and job.kind == ConversionJob.Kind.IMAGE and kind.is_wanted(job):
        _forget(job)
    else:
        job.delete()


def _forget(job: ConversionJob) -> None:
    """The service has nothing of this job anymore."""
    job.remote_id, job.size = "", None
    _save(job, "remote_id", "size")


def _rest(job: ConversionJob, kind: Kind, code: str) -> None:
    """Try again later, but not forever: this was not only a service that is switched off."""
    job.tries += 1
    _save(job, "tries")
    if job.tries >= MAX_TRIES:
        _fail(job, kind, code)
    else:
        job.not_before = timezone.now() + FIRST_REST * 2 ** (job.tries - 1)


def _fail(job: ConversionJob, kind: Kind, code: str) -> None:
    logger.warning("%s=%s conversion failed: %s", job.kind, job.object_id, code)
    job.state, job.error_code = State.FAILED, code[:32]
    with transaction.atomic(using=job.database):
        _save(job, "state", "error_code")
        kind.show_state(job)


def _save(job: ConversionJob, *fields: str) -> None:
    # Another worker may have finished and deleted the job meanwhile.
    ConversionJob.objects.using(job.database).filter(pk=job.pk).update(
        **{field: getattr(job, field) for field in fields}
    )
