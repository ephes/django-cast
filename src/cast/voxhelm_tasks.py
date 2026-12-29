from __future__ import annotations

from datetime import timedelta

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from django_tasks import task

from .models import Episode, TranscriptGeneration
from .transcripts.editing import episode_from_latest_revision
from .voxhelm import TERMINAL_JOB_STATES, VoxhelmError, VoxhelmTranscriptService, configuration_error_for_editors
from .voxhelm.service import StaleTranscriptAttempt

CHECK_AGAIN_AFTER = timedelta(seconds=30)


@task(backend="cast_transcripts")
def complete_transcript_generation(
    generation_id: int, episode_id: int | None = None, *, attempt_id: str | None = None, using: str = "default"
) -> None:
    """Complete only the immutable attempt handed off by the committed producer.

    A transcription takes minutes to hours. On a backend that can defer tasks,
    each run looks at the job once, so that the worker stays free for mails and
    images. It queues the next run before anything else: a worker that dies in
    between loses nothing, and the run after the last one finds nothing to do.

    With ``CAST_VOXHELM_UPLOAD_AUDIO`` the first run also uploads the audio and
    submits the job. Only then does it queue the next run, so that no second run
    uploads at the same time. If the worker dies during the upload, the generation
    becomes stale, and generating again takes it from there.
    """
    # Old queued tasks cannot prove ownership. A stale generation can be retried.
    if attempt_id is None:
        return
    current = TranscriptGeneration.objects.using(using).filter(pk=generation_id, attempt_id=attempt_id)
    checks_again = complete_transcript_generation.get_backend().supports_defer
    with transaction.atomic(using=using):
        if not current.filter(status=TranscriptGeneration.Status.QUEUED).update(
            status=TranscriptGeneration.Status.RUNNING,
            error_message="",
            started_at=timezone.now(),
            completed_at=None,
            updated_at=timezone.now(),
        ) and not (checks_again and current.filter(status=TranscriptGeneration.Status.RUNNING).exists()):
            return
        generation = current.select_related("audio", "site").get()
    try:
        episode = Episode.objects.using(using).filter(pk=episode_id).first()
        service = VoxhelmTranscriptService(request_or_site=generation.site)
        if not generation.voxhelm_job_id:
            running = current.filter(status=TranscriptGeneration.Status.RUNNING)
            submission = service.submit_for_audio(
                generation.audio,
                task_ref=generation.task_ref,
                # Like the request for the transcript, which works with the draft.
                episode=episode_from_latest_revision(episode) if episode is not None else None,
                attempt=running,
            )
            if not running.update(
                task_ref=submission.task_ref,
                voxhelm_job_id=submission.job_id,
                source_url=submission.source_url,
                # The time limit is for the job, not for the upload.
                started_at=timezone.now(),
                updated_at=timezone.now(),
            ):
                return
            generation.refresh_from_db()
        if checks_again:
            complete_transcript_generation.using(run_after=timezone.now() + CHECK_AGAIN_AFTER).enqueue(
                generation_id, episode_id, attempt_id=attempt_id, using=using
            )
        job = service.client.look_at_job(generation.voxhelm_job_id) if checks_again else None
        if job is not None and str(job.get("state", "")) not in TERMINAL_JOB_STATES:
            started_at = generation.started_at or timezone.now()
            if timezone.now() - started_at >= timedelta(seconds=service.client.job_timeout_seconds):
                raise VoxhelmError(f"Timed out waiting for Voxhelm job {generation.voxhelm_job_id}.")
            return
        service.complete_audio_job(
            generation.audio,
            job_id=generation.voxhelm_job_id,
            source_url=generation.source_url,
            initial_job_payload=job,
            episode=episode,
            generation_id=generation_id,
            attempt_id=attempt_id,
            using=using,
        )
    except StaleTranscriptAttempt:
        return
    except Exception as exc:
        error_message = configuration_error_for_editors(exc) if isinstance(exc, ImproperlyConfigured) else str(exc)
        changed = current.filter(status=TranscriptGeneration.Status.RUNNING).update(
            status=TranscriptGeneration.Status.FAILED,
            error_message=error_message,
            completed_at=timezone.now(),
            updated_at=timezone.now(),
        )
        if changed:
            raise
        return
    current.filter(status=TranscriptGeneration.Status.RUNNING).update(
        status=TranscriptGeneration.Status.SUCCEEDED,
        error_message="",
        completed_at=timezone.now(),
        updated_at=timezone.now(),
    )
