from __future__ import annotations

import io
import json
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, transaction
from django.http import HttpRequest
from django.utils import timezone
from wagtail.models import Site

from cast.models.contributors import ContributorVoiceReference, validate_voice_reference_range
from cast.models.transcript import Transcript
from cast.models.transcript_generation import TranscriptGeneration, end_generation_of_replaced_audio
from cast.transcripts import parsing, webvtt
from cast.transcripts.corrections import refresh_transcript_corrections
from cast.transcripts.generation_status import DIARIZATION_WARNINGS, get_transcript_generation, transcript_complete
from cast.transcripts.services import artifact_revision

from ..file_replacement import StagedFileReplacementGroup, stage_file_replacement
from ..media_derivation import save_transcript_with_derivations
from .client import TERMINAL_JOB_STATES, VoxhelmClient
from .exceptions import VoxhelmError
from .task_refs import build_audio_task_ref, resolve_audio_task_ref, strip_diarized_task_ref
from .uploads import AudioUpload, client_uploads_audio, upload_is_gone

if TYPE_CHECKING:
    from cast.models.audio import Audio

logger = logging.getLogger(__name__)

DOTE_REQUIRED_KEYS = {"startTime", "endTime", "speakerDesignation", "text"}


@dataclass(frozen=True)
class TranscriptGenerationResult:
    transcript: Transcript
    created: bool
    job_id: str
    source_url: str
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class TranscriptSubmission:
    job_id: str
    source_url: str
    task_ref: str
    job_payload: dict[str, Any]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class TranscriptEnqueueResult:
    generation: TranscriptGeneration
    enqueued: bool


def resolve_audio_source_url(audio: Audio) -> str:
    for _audio_format, field in audio.uploaded_audio_files:
        url = getattr(field, "url", "")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return url
    audio_id = audio.pk if audio.pk is not None else "unsaved"
    raise VoxhelmError(f"Audio {audio_id} does not expose an absolute HTTP(S) source URL.")


def require_artifact_path(job_payload: dict[str, Any], format_name: str) -> str:
    result = job_payload.get("result")
    if not isinstance(result, dict):
        raise VoxhelmError("Voxhelm job did not include a result payload.")
    artifacts = result.get("artifacts")
    if not isinstance(artifacts, dict):
        raise VoxhelmError("Voxhelm job did not include artifact references.")
    artifact_path = artifacts.get(format_name)
    if not isinstance(artifact_path, str) or not artifact_path:
        raise VoxhelmError(f"Voxhelm job did not expose a '{format_name}' artifact.")
    return artifact_path


def optional_artifact_path(job_payload: dict[str, Any], format_name: str) -> str | None:
    result = job_payload.get("result")
    if not isinstance(result, dict):
        return None
    artifacts = result.get("artifacts")
    if not isinstance(artifacts, dict):
        return None
    artifact_path = artifacts.get(format_name)
    if isinstance(artifact_path, str) and artifact_path:
        return artifact_path
    return None


def parse_json_artifact(content: bytes, *, format_name: str) -> dict[str, Any]:
    # Parse like the stored-artifact reader, so an accepted import stays readable after saving.
    try:
        data = parsing.read_json_artifact(io.BytesIO(content))
    except (json.JSONDecodeError, parsing.TranscriptArtifactError) as exc:
        raise VoxhelmError(f"Voxhelm {format_name} artifact was not valid UTF-8 JSON.") from exc
    if not isinstance(data, dict):
        raise VoxhelmError(f"Voxhelm {format_name} artifact must be a JSON object.")
    return data


def validate_json_list_artifact(content: bytes, *, format_name: str, list_key: str) -> list[Any]:
    data = parse_json_artifact(content, format_name=format_name)
    items = data.get(list_key)
    if not isinstance(items, list):
        raise VoxhelmError(f"Voxhelm {format_name} artifact must include a '{list_key}' list.")
    return items


def diarization_warnings(job_payload: dict[str, Any]) -> list[str]:
    """Return the codes of Voxhelm's doubts about the voices it told apart.

    Older workers do not report any, and a diagnosis must never cost a finished
    transcript, so everything unexpected counts as no warning.
    """
    value: Any = job_payload
    for key in ("result", "metadata", "diarization", "quality", "warnings"):
        value = value.get(key) if isinstance(value, dict) else None
    if not isinstance(value, list):
        return []
    return [code for code in DIARIZATION_WARNINGS if code in value]


def validate_podlove_artifact(content: bytes) -> None:
    validate_json_list_artifact(content, format_name="podlove", list_key="transcripts")


def validate_dote_artifact(content: bytes) -> None:
    lines = validate_json_list_artifact(content, format_name="dote", list_key="lines")
    for line in lines:
        if not isinstance(line, dict):
            raise VoxhelmError("Voxhelm dote artifact lines must be JSON objects.")
        missing_keys = DOTE_REQUIRED_KEYS.difference(line.keys())
        if missing_keys:
            missing_display = ", ".join(sorted(missing_keys))
            raise VoxhelmError(f"Voxhelm dote artifact lines must include keys: {missing_display}.")


def validate_vtt_artifact(content: bytes) -> None:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise VoxhelmError("Voxhelm vtt artifact was not valid UTF-8 text.") from exc
    if not text.startswith("WEBVTT"):
        raise VoxhelmError("Voxhelm vtt artifact must start with the WEBVTT header.")


def validate_transcript_artifacts(*, podlove: bytes, dote: bytes, vtt: bytes, speakers: bytes | None = None) -> None:
    validate_podlove_artifact(podlove)
    validate_dote_artifact(dote)
    validate_vtt_artifact(vtt)
    if speakers is not None:
        parse_json_artifact(speakers, format_name="speakers")


def build_failure_message(job_payload: dict[str, Any]) -> str:
    error = job_payload.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
    job_id = job_payload.get("id", "<unknown>")
    state = job_payload.get("state", "<unknown>")
    return f"Voxhelm job {job_id} ended in state '{state}'."


def replace_file(field: Any, filename: str, content: bytes) -> None:
    stage_file_replacement(field, filename, content)


def count_episode_diarization_speakers(episode: Any) -> int | None:
    assignments = getattr(episode, "contributor_assignments", None)
    if assignments is None:
        return None
    if hasattr(assignments, "all"):
        assignments = assignments.all()

    contributor_ids = set()
    for assignment in assignments:
        contributor_id = getattr(assignment, "contributor_id", None)
        if contributor_id is not None:
            contributor_ids.add(contributor_id)
    if len(contributor_ids) < 2:
        return None
    return len(contributor_ids)


def resolve_audio_episode(audio: Audio, *, episode: Any | None = None) -> Any | None:
    """Return the episode that supplies contributor context for an audio.

    An explicitly passed episode wins. Otherwise the audio's own episode is
    used when it belongs to exactly one, so a request that only names the audio
    still gets the speaker-count hint and the known-speaker voice references.
    """
    if episode is not None:
        return episode
    episode_manager = getattr(audio, "episodes", None)
    if episode_manager is None:
        return None

    episodes = list(episode_manager.all()[:2])
    if len(episodes) != 1:
        return None
    return episodes[0]


def resolve_diarization_speaker_count(audio: Audio, *, episode: Any | None = None) -> int | None:
    resolved_episode = resolve_audio_episode(audio, episode=episode)
    if resolved_episode is None:
        return None
    return count_episode_diarization_speakers(resolved_episode)


def build_missing_known_speakers_warning(audio: Audio, *, episode: Any | None, uploads: bool = False) -> str:
    if uploads:
        reason = "Voxhelm accepts them only as URLs, and the audio is uploaded (CAST_VOXHELM_UPLOAD_AUDIO)"
    elif episode is None:
        reason = "the audio does not belong to exactly one episode; pass the episode explicitly"
    else:
        reason = "the episode has no assigned contributor with an approved, usable voice reference"
    return (
        f"Known-speaker recognition is enabled, but no voice references were sent for audio {audio.pk}: {reason}. "
        "The transcript will only carry anonymous diarization labels."
    )


def build_known_speaker_references(episode: Any) -> list[dict[str, Any]]:
    """Build the Voxhelm known-speaker reference payload for an episode.

    Only approved, usable references for the episode's expected contributors are
    included. Hidden contributors are excluded unless a reference explicitly
    opted into hidden-contributor use. Source ranges resolve to absolute audio
    URLs. Uploaded clips are included only when their protected storage backend
    provides an absolute URL, for example a short-lived signed URL; no-URL
    private clips are skipped.
    """
    if episode is None:
        return []
    assignments = getattr(episode, "contributor_assignments", None)
    if assignments is None:
        return []
    if hasattr(assignments, "all"):
        assignments = assignments.all()

    ordered_contributors: dict[Any, Any] = {}
    for assignment in assignments:
        contributor_id = getattr(assignment, "contributor_id", None)
        contributor = getattr(assignment, "contributor", None)
        if contributor_id is not None and contributor is not None and contributor_id not in ordered_contributors:
            ordered_contributors[contributor_id] = contributor
    if not ordered_contributors:
        return []

    references = (
        ContributorVoiceReference.objects.usable_known_speaker()
        .filter(contributor_id__in=list(ordered_contributors))
        .select_related("source_audio")
        .order_by("contributor_id", "sort_order", "id")
    )
    grouped: dict[Any, list[dict[str, Any]]] = {}
    for reference in references:
        entry = build_known_speaker_reference_entry(reference)
        if entry is not None:
            grouped.setdefault(reference.contributor_id, []).append(entry)

    known_speakers: list[dict[str, Any]] = []
    for contributor_id, contributor in ordered_contributors.items():
        entries = grouped.get(contributor_id)
        if entries:
            known_speakers.append({"id": str(contributor_id), "name": contributor.display_name, "references": entries})
    return known_speakers


def build_known_speaker_reference_entry(reference: Any) -> dict[str, Any] | None:
    if reference.is_source_range and reference.source_audio_id is not None:
        try:
            validate_voice_reference_range(
                reference.start_seconds, reference.end_seconds, getattr(reference.source_audio, "duration", None)
            )
            url = resolve_audio_source_url(reference.source_audio)
        except (VoxhelmError, ValidationError):
            return None
        return {
            "kind": "source_range",
            "audio": {"kind": "url", "url": url},
            "start": float(reference.start_seconds),
            "end": float(reference.end_seconds),
        }
    if reference.clip:
        try:
            url = reference.clip.url
        except ValueError:
            return None
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return {"kind": "clip_artifact", "audio": {"kind": "url", "url": url}}
    return None


def client_known_speaker_enabled(client: object) -> bool:
    return getattr(client, "known_speaker_enabled", False) is True


def client_diarization_enabled(client: object) -> bool:
    # Strict ``is True`` keeps duck-typed test clients and mocks without a real bool on the non-diarized path.
    return getattr(client, "diarization_enabled", False) is True


def resolve_audio_diarization_enabled(audio: Audio, client: object) -> bool:
    mode = getattr(audio, "transcript_diarization_mode", "inherit")
    if mode == "enabled":
        return True
    if mode == "disabled":
        return False
    return client_diarization_enabled(client)


class StaleTranscriptAttempt(VoxhelmError):
    """Completion no longer owns the generation it was queued for."""


class TranscriptGenerationActive(VoxhelmError):
    """Another (admin-queued) attempt currently owns this audio's transcript generation."""


class TranscriptAlreadyComplete(VoxhelmError):
    """The writer already has a complete transcript for this target."""

    def __init__(self, transcript_id: int) -> None:
        self.transcript_id = transcript_id
        super().__init__(f"Transcript {transcript_id} is already complete.")


class TranscriptTargetDisappeared(VoxhelmError):
    """The selected audio no longer exists on the generation writer."""


def generation_failure_diagnostic(error: BaseException) -> tuple[str, bool]:
    """Return a bounded diagnostic and whether the exception supplied its message."""
    try:
        return str(error)[:2048], True
    except BaseException:
        return type.__getattribute__(type(error), "__name__")[:80], False


class VoxhelmTranscriptService:
    def __init__(
        self,
        *,
        client: VoxhelmClient | None = None,
        request_or_site: HttpRequest | Site | None = None,
    ) -> None:
        self.client = client or VoxhelmClient.from_settings(request_or_site=request_or_site)

    def submit_for_audio(
        self,
        audio: Audio,
        *,
        task_ref: str | None = None,
        episode: Any | None = None,
        attempt: models.QuerySet[TranscriptGeneration] | None = None,
    ) -> TranscriptSubmission:
        """Submit the audio to Voxhelm.

        ``attempt`` selects the generation row as long as the caller owns it. An
        upload is recorded there, so that a retry finds the job of this submission.
        """
        if audio.pk is None:
            raise VoxhelmError("Audio must be saved before requesting a transcript.")

        uploads = client_uploads_audio(self.client)
        source_url = "" if uploads else resolve_audio_source_url(audio)
        diarization_enabled = resolve_audio_diarization_enabled(audio, self.client)
        speaker_count = resolve_diarization_speaker_count(audio, episode=episode) if diarization_enabled else None
        resolved_task_ref = resolve_audio_task_ref(
            audio.pk,
            task_ref=task_ref,
            diarization_enabled=diarization_enabled,
            diarization_speaker_count=speaker_count,
        )
        known_speakers: list[dict[str, Any]] = []
        warnings: list[str] = []
        if diarization_enabled and client_known_speaker_enabled(self.client):
            reference_episode = resolve_audio_episode(audio, episode=episode)
            if reference_episode is not None and not uploads:
                known_speakers = build_known_speaker_references(reference_episode)
            if not known_speakers:
                warning = build_missing_known_speakers_warning(audio, episode=reference_episode, uploads=uploads)
                logger.warning(warning)
                warnings.append(warning)
        job_kwargs: dict[str, Any] = {
            "task_ref": resolved_task_ref,
            "context": {"consumer": "django-cast", "audio_id": audio.pk},
            "speaker_count": speaker_count,
            "diarization_enabled": diarization_enabled,
        }
        if known_speakers:
            job_kwargs["known_speakers"] = known_speakers
        if uploads:
            job_payload = self._submit_upload(audio, job_kwargs, attempt=attempt)
        else:
            job_payload = self.client.submit_transcription_job(source_url=source_url, **job_kwargs)
        state = str(job_payload.get("state", ""))
        if state in TERMINAL_JOB_STATES and state != "succeeded":
            raise VoxhelmError(build_failure_message(job_payload))
        job_id = str(job_payload.get("id", "")).strip()
        if not job_id:
            raise VoxhelmError("Voxhelm job response did not include a job id.")
        return TranscriptSubmission(
            job_id=job_id,
            source_url=source_url,
            task_ref=resolved_task_ref,
            job_payload=job_payload,
            warnings=tuple(warnings),
        )

    def _submit_upload(
        self, audio: Audio, job_kwargs: dict[str, Any], *, attempt: models.QuerySet[TranscriptGeneration] | None
    ) -> dict[str, Any]:
        """Upload the audio and submit its job, or ask again for the job of an earlier upload.

        Voxhelm answers a repeated request with the job it already has only if the
        request names the same upload. So the upload is recorded before the job is
        submitted, and used again until Voxhelm says that it is gone.
        """
        upload = AudioUpload.for_audio(audio, max_bytes=self.client.upload_max_bytes)
        recorded = attempt.values_list("voxhelm_upload", flat=True).first() if attempt is not None else None
        if recorded and recorded == {**upload.identity, "id": recorded["id"]}:
            try:
                return self.client.submit_transcription_job(upload_id=recorded["id"], **job_kwargs)
            except VoxhelmError as exc:
                if not upload_is_gone(exc):
                    raise
        upload_id = upload.stage(self.client)
        if attempt is not None and not attempt.update(voxhelm_upload={**upload.identity, "id": upload_id}):
            raise StaleTranscriptAttempt("Transcript generation attempt was replaced during the upload.")
        return self.client.submit_transcription_job(upload_id=upload_id, **job_kwargs)

    def complete_audio_job(
        self,
        audio: Audio,
        *,
        job_id: str,
        source_url: str,
        initial_job_payload: dict[str, Any] | None = None,
        episode: Any | None = None,
        generation_id: int | None = None,
        attempt_id: str | None = None,
        using: str = "default",
        expected_revision: str | None = None,
    ) -> TranscriptGenerationResult:
        job_payload = initial_job_payload or {}
        if str(job_payload.get("id", "")) != job_id:
            job_payload = {}
        if str(job_payload.get("state", "")) not in TERMINAL_JOB_STATES:
            job_payload = self.client.wait_for_job(job_id)
        if job_payload.get("state") != "succeeded":
            raise VoxhelmError(build_failure_message(job_payload))

        podlove = self.client.download_artifact(require_artifact_path(job_payload, "podlove"))
        dote = self.client.download_artifact(require_artifact_path(job_payload, "dote"))
        vtt = self.client.download_artifact(require_artifact_path(job_payload, "vtt"))
        speakers_path = optional_artifact_path(job_payload, "speakers")
        speakers = self.client.download_artifact(speakers_path) if speakers_path else None
        with transaction.atomic(using=using):
            if generation_id is not None:
                if attempt_id is None:
                    raise StaleTranscriptAttempt("Transcript completion requires an attempt identity.")
                # A conditional write acquires the publication lock on SQLite too.
                matched = (
                    TranscriptGeneration.objects.using(using)
                    .filter(pk=generation_id, attempt_id=attempt_id, status=TranscriptGeneration.Status.RUNNING)
                    .update(updated_at=models.F("updated_at"))
                )
                if not matched:
                    raise StaleTranscriptAttempt("Transcript completion attempt was replaced.")
            transcript, created = self._get_or_create_transcript(audio=audio)
            if expected_revision is not None:
                Transcript.objects.using(using).filter(pk=transcript.pk).update(
                    source_fingerprint=models.F("source_fingerprint")
                )
                transcript.refresh_from_db(using=using)
                revision = "" if created else artifact_revision(transcript)
                if revision != expected_revision:
                    raise StaleTranscriptAttempt("Transcript artifacts changed during synchronous generation.")
            self._update_collection(transcript=transcript, audio=audio)
            self._save_artifacts(
                transcript=transcript, audio=audio, podlove=podlove, dote=dote, vtt=vtt, speakers=speakers
            )
            self._apply_glossary(transcript=transcript, episode=episode)
            if generation_id is not None:
                # The attempt ends together with the import: a second run would import the same job
                # again and replace the previous version, which may hold corrections by hand.
                TranscriptGeneration.objects.using(using).filter(pk=generation_id).update(
                    diarization_quality={
                        "source_fingerprint": transcript.source_fingerprint,
                        "warnings": diarization_warnings(job_payload),
                    },
                    status=TranscriptGeneration.Status.SUCCEEDED,
                    error_message="",
                    completed_at=timezone.now(),
                    updated_at=timezone.now(),
                )
            return TranscriptGenerationResult(
                transcript=transcript,
                created=created,
                job_id=job_id,
                source_url=source_url,
            )

    def generate_for_audio(
        self,
        audio: Audio,
        *,
        task_ref: str | None = None,
        episode: Any | None = None,
        skip_complete: bool = False,
    ) -> TranscriptGenerationResult:
        from cast.models import Audio as AudioModel

        if audio.pk is None:
            raise VoxhelmError("Audio must be saved before requesting a transcript.")
        using = audio._state.db or "default"
        with transaction.atomic(using=using):
            target = AudioModel.objects.using(using).filter(pk=audio.pk)
            # A conditional write prevents deletion between admission and claim,
            # including on SQLite, where select_for_update() does not lock rows.
            if not target.update(title=models.F("title")):
                raise TranscriptTargetDisappeared(f"Audio {audio.pk} disappeared before transcript generation.")
            audio = target.get()
            generation, created = TranscriptGeneration.objects.using(using).get_or_create(
                audio=audio, defaults={"task_ref": ""}
            )
            TranscriptGeneration.objects.using(using).filter(pk=generation.pk).update(
                updated_at=models.F("updated_at")
            )
            generation.refresh_from_db(using=using)
            transcript = Transcript.objects.using(using).select_for_update().filter(audio=audio).first()
            if skip_complete and transcript is not None and transcript_complete(transcript):
                raise TranscriptAlreadyComplete(transcript.pk)
            if not created and generation.is_active:
                raise TranscriptGenerationActive(
                    "Transcript generation is already queued or running for this audio; retry after it finishes."
                )
            if not task_ref and generation.status != TranscriptGeneration.Status.SUCCEEDED:
                # The row of an unfinished attempt knows if its job still fits, or if the file was replaced.
                task_ref = strip_diarized_task_ref(generation.task_ref) or None
            generation.queue_submission(
                task_ref=task_ref or "",
                voxhelm_job_id="",
                source_url="",
                task_result_id="",
                site=None,
                requested_by=None,
            )
            generation.mark_running()
            expected_revision = artifact_revision(transcript) if transcript is not None else ""
        current = TranscriptGeneration.objects.using(using).filter(
            pk=generation.pk, attempt_id=generation.attempt_id, status=TranscriptGeneration.Status.RUNNING
        )
        submission = None
        try:
            submission = self.submit_for_audio(audio, task_ref=task_ref, episode=episode, attempt=current)
            if not current.update(
                task_ref=submission.task_ref,
                voxhelm_job_id=submission.job_id,
                source_url=submission.source_url,
                # The time limit is for the job, not for an upload.
                started_at=timezone.now(),
            ):
                raise StaleTranscriptAttempt("Transcript completion attempt was replaced.")
            result = self.complete_audio_job(
                audio,
                job_id=submission.job_id,
                source_url=submission.source_url,
                initial_job_payload=submission.job_payload,
                episode=episode,
                generation_id=generation.pk,
                attempt_id=str(generation.attempt_id),
                using=using,
                expected_revision=expected_revision,
            )
        except BaseException as exc:
            # BaseException: an interrupted or cancelled CLI wait must not leave the row RUNNING.
            message, formatted = generation_failure_diagnostic(exc)
            try:
                current.update(
                    status=TranscriptGeneration.Status.FAILED,
                    error_message=message,
                    completed_at=timezone.now(),
                    updated_at=timezone.now(),
                )
            except Exception as settlement_error:
                category = type.__getattribute__(type(settlement_error), "__name__")[:80]
                job = f" for Voxhelm job {submission.job_id}" if submission is not None else ""
                BaseException.add_note(exc, f"Transcript generation status{job} could not be confirmed ({category}).")
            else:
                if (
                    formatted
                    and isinstance(exc, VoxhelmError)
                    and submission is not None
                    and submission.job_id not in message
                ):
                    raise type(exc)(f"{message} (Voxhelm job {submission.job_id})") from exc
            raise
        return replace(result, warnings=submission.warnings)

    @staticmethod
    def _get_or_create_transcript(*, audio: Audio) -> tuple[Transcript, bool]:
        defaults: dict[str, Any] = {}
        if audio.collection_id is not None:
            defaults["collection"] = audio.collection
        manager = Transcript.objects.db_manager(getattr(getattr(audio, "_state", None), "db", None))
        return manager.get_or_create(audio=audio, defaults=defaults)

    @staticmethod
    def _update_collection(*, transcript: Transcript, audio: Audio) -> None:
        if audio.collection_id is not None and transcript.collection_id != audio.collection_id:
            transcript.collection = audio.collection

    @staticmethod
    def _apply_glossary(*, transcript: Transcript, episode: Any | None) -> None:
        """Correct the imported transcript with the episode's glossary.

        Runs after every import, so the corrections sidecar records the text as
        received before anything is replaced. A failure is logged and leaves the
        imported transcript in place.
        """
        try:
            refresh_transcript_corrections(transcript, episode=episode)
        except Exception:
            logger.exception("Transcript glossary corrections failed for transcript %s; import kept.", transcript.pk)

    @staticmethod
    def _save_artifacts(
        *,
        transcript: Transcript,
        audio: Audio,
        podlove: bytes,
        dote: bytes,
        vtt: bytes,
        speakers: bytes | None = None,
    ) -> None:
        validate_transcript_artifacts(podlove=podlove, dote=dote, vtt=vtt, speakers=speakers)
        # Voxhelm names the speakers only in the other two files.
        cues = vtt.decode("utf-8-sig")
        named_cues = webvtt.add_missing_voices(cues, parse_json_artifact(podlove, format_name="podlove"))
        if named_cues != cues:
            vtt = named_cues.encode()
        file_stem = f"audio-{audio.pk}"
        replacements = StagedFileReplacementGroup()
        from ..transcripts.versions import replacing

        try:
            with replacing(transcript):
                replacements.stage(transcript.podlove, f"{file_stem}.podlove.json", podlove)
                replacements.stage(transcript.dote, f"{file_stem}.dote.json", dote)
                replacements.stage(transcript.vtt, f"{file_stem}.vtt", vtt)
                transcript.corrections = ""
                if speakers is None:
                    transcript.speakers = ""
                if speakers is not None:
                    replacements.stage(transcript.speakers, f"{file_stem}.speakers.json", speakers)
                replacements.save_model(transcript, save=save_transcript_with_derivations)
        except Exception:
            replacements.rollback()
            raise


def _resolve_completion_task() -> Any:
    """Import the transcript completion task, reporting a missing TASKS backend as configuration.

    The import stays inside a function on purpose: it is the optionality seam
    described in ``docs/architecture.rst``, because ``@task(backend="cast_transcripts")``
    resolves — and fails — its TASKS backend at import time. It is resolved before
    any remote submission or database write so a missing backend cannot strand a
    submitted Voxhelm job behind a ``QUEUED`` generation row. ``django_tasks``
    raises ``InvalidTaskBackendError``, a subclass of ``ImproperlyConfigured``,
    which the Wagtail admin views already report as a configuration problem.
    """
    try:
        from ..voxhelm_tasks import complete_transcript_generation
    except ImproperlyConfigured as exc:
        raise ImproperlyConfigured(
            f'The "cast_transcripts" TASKS backend is required to queue transcript completion: {exc}'
        ) from exc
    return complete_transcript_generation


def enqueue_audio_transcript_generation(
    *,
    audio: Audio,
    request_or_site: HttpRequest | Site | None = None,
    requested_by: Any | None = None,
    episode: Any | None = None,
    regeneration_token: str | None = None,
) -> TranscriptEnqueueResult:
    # Internal/API callers retain their explicit replacement contract. Admin
    # callers supply a token (or an empty string for first-time generation).
    if regeneration_token is None:
        return _enqueue_audio_transcript_generation(
            audio=audio, request_or_site=request_or_site, requested_by=requested_by, episode=episode
        )
    from cast.models import Audio as AudioModel
    from cast.transcripts.regeneration import check_regeneration

    using = audio._state.db or "default"
    # Only the consent check runs under the write locks. Submission keeps the
    # caller's transaction semantics: a failed submission still records its
    # FAILED generation, an enqueue failure in autocommit still reaches the
    # caller, and no row locks are held while Voxhelm answers. Edits after this
    # check are no different from edits made while the job runs.
    with transaction.atomic(using=using):
        AudioModel.objects.using(using).filter(pk=audio.pk).update(title=models.F("title"))
        TranscriptGeneration.objects.using(using).filter(audio_id=audio.pk).update(updated_at=models.F("updated_at"))
        Transcript.objects.using(using).filter(audio_id=audio.pk).update(
            source_fingerprint=models.F("source_fingerprint")
        )
        current = AudioModel.objects.using(using).get(pk=audio.pk)
        transcript = Transcript.objects.using(using).select_related("audio").filter(audio_id=audio.pk).first()
        if transcript is not None:
            transcript.speaker_mappings.update(active=models.F("active"))
        check_regeneration(current, transcript, regeneration_token)
        reviewed = TranscriptGeneration.objects.using(using).filter(audio_id=audio.pk).first()
    consent = None
    if transcript is not None:
        consent = _ReviewedAttempt(str(reviewed.attempt_id) if reviewed is not None else None)
    return _enqueue_audio_transcript_generation(
        audio=current, request_or_site=request_or_site, requested_by=requested_by, episode=episode, consent=consent
    )


@dataclass(frozen=True)
class _ReviewedAttempt:
    """The generation attempt a checked replacement confirmation was reviewed against."""

    attempt_id: str | None


def _consume_consent(generation: TranscriptGeneration, *, created: bool, consent: _ReviewedAttempt | None) -> None:
    """Claim the reviewed attempt once, right before a submission or resumption goes ahead.

    The compare-and-swap lets exactly one request with the same confirmation
    (for example a double-click) proceed; the replay sees another attempt and
    must review again. Configuration errors raised earlier leave the consent
    unused, and an active row returns as already queued without consuming it.
    """
    from cast.transcripts.regeneration import StaleRegenerationConfirmation

    if consent is None or created:
        return
    claimed = consent.attempt_id is not None and TranscriptGeneration.objects.using(generation._state.db).filter(
        pk=generation.pk, attempt_id=consent.attempt_id
    ).update(attempt_id=uuid4())
    if not claimed:
        raise StaleRegenerationConfirmation
    generation.refresh_from_db(using=generation._state.db, fields=["attempt_id"])


def _job_identity(generation: TranscriptGeneration) -> str:
    """Return the ``task_ref``, without diarization suffix, to submit the next job under.

    Voxhelm answers a repeated ``task_ref`` with the job it already has. That is
    wanted after a failed or interrupted attempt, whose job may still finish.
    Replacing a transcript needs a new identity, or the old text comes back. It is
    derived from what gets replaced, so overlapping requests, and a retry after a
    rolled back request, ask for the same job.
    """
    first_identity = build_audio_task_ref(generation.audio_id)
    identity = strip_diarized_task_ref(generation.task_ref) or first_identity
    if generation.status == TranscriptGeneration.Status.SUCCEEDED:
        # Not the attempt_id: a checked confirmation changes it before the submission.
        replaced_at = generation.completed_at or generation.updated_at
        return f"{first_identity}-{replaced_at:%Y%m%d%H%M%S%f}"
    if identity == first_identity:
        # A new or failed row does not record that an earlier run, for example of
        # ``generate_transcripts``, already used the first identity for this transcript.
        transcript = Transcript.objects.using(generation._state.db).filter(audio_id=generation.audio_id).first()
        if transcript is not None and transcript_complete(transcript):
            return f"{first_identity}-{artifact_revision(transcript)[:8]}"
    return identity


def _enqueue_audio_transcript_generation(
    *,
    audio: Audio,
    request_or_site: HttpRequest | Site | None = None,
    requested_by: Any | None = None,
    episode: Any | None = None,
    consent: _ReviewedAttempt | None = None,
) -> TranscriptEnqueueResult:
    if audio.pk is None:
        raise VoxhelmError("Audio must be saved before requesting a transcript.")

    complete_transcript_generation = _resolve_completion_task()
    generation = get_transcript_generation(audio)
    if generation is not None and generation.is_active:
        return TranscriptEnqueueResult(generation=generation, enqueued=False)

    service = VoxhelmTranscriptService(request_or_site=request_or_site)
    diarization_enabled = resolve_audio_diarization_enabled(audio, service.client)
    speaker_count = resolve_diarization_speaker_count(audio, episode=episode) if diarization_enabled else None
    generation, created = TranscriptGeneration.objects.db_manager(audio._state.db).get_or_create(
        audio=audio,
        defaults={"task_ref": build_audio_task_ref(audio.pk)},
    )
    if not created and generation.is_active:
        return TranscriptEnqueueResult(generation=generation, enqueued=False)
    task_ref = resolve_audio_task_ref(
        audio.pk,
        task_ref=_job_identity(generation),
        diarization_enabled=diarization_enabled,
        diarization_speaker_count=speaker_count,
    )
    _consume_consent(generation, created=created, consent=consent)
    # A stale QUEUED/RUNNING row was interrupted (for example by a worker
    # restart killed the completion task). When its Voxhelm job is known, resume
    # completing that exact job instead of submitting again: the job may already
    # be finished, and a changed diarization configuration would otherwise
    # derive a different task_ref and transcribe the audio a second time.
    interrupted = not created and generation.is_stale
    site = request_or_site if isinstance(request_or_site, Site) else None
    if interrupted and generation.voxhelm_job_id:
        generation.queue_submission(
            task_ref=generation.task_ref,
            voxhelm_job_id=generation.voxhelm_job_id,
            source_url=generation.source_url,
            task_result_id="",
            # The job lives on the Voxhelm endpoint of the original site.
            site=generation.site,
            requested_by=requested_by,
        )
    elif client_uploads_audio(service.client):
        # The completion task uploads the audio and submits the job: that can take minutes.
        generation.queue_submission(
            task_ref=task_ref,
            voxhelm_job_id="",
            source_url="",
            task_result_id="",
            site=site,
            requested_by=requested_by,
        )
    else:
        try:
            submission = service.submit_for_audio(
                audio,
                task_ref=task_ref,
                episode=episode,
            )
        except Exception as exc:
            now = timezone.now()
            failure: dict[str, Any] = {
                "status": TranscriptGeneration.Status.FAILED,
                "error_message": str(exc),
                "completed_at": now,
                "updated_at": now,
            }
            if generation.task_ref != task_ref:
                # Voxhelm may have accepted the job, so a retry has to ask for the same
                # one. The other fields describe the job of the previous task_ref.
                failure |= {
                    "task_ref": task_ref,
                    "voxhelm_job_id": "",
                    "task_result_id": "",
                    "source_url": "",
                    "started_at": None,
                }
            # An overlapping request may have queued its submission in the meantime.
            TranscriptGeneration.objects.using(generation._state.db).filter(
                pk=generation.pk, attempt_id=generation.attempt_id
            ).update(**failure)
            generation.refresh_from_db(using=generation._state.db)
            raise
        generation.queue_submission(
            task_ref=submission.task_ref,
            voxhelm_job_id=submission.job_id,
            source_url=submission.source_url,
            task_result_id="",
            site=site,
            requested_by=requested_by,
        )
        # From now on a replacement of the file ends this attempt; one during the submission could not.
        audio_format, file = next(iter(audio.uploaded_audio_files))
        same_file = (
            type(audio)._base_manager.using(generation._state.db).filter(pk=audio.pk, **{audio_format: file.name})
        )
        if not same_file.exists():
            raise VoxhelmError(end_generation_of_replaced_audio(audio, using=generation._state.db or "default"))
    using = generation._state.db or "default"
    attempt_id = str(generation.attempt_id)
    generation_id = generation.pk
    episode_id = getattr(episode, "pk", None)

    def enqueue_committed() -> None:
        current = TranscriptGeneration.objects.using(using).filter(pk=generation_id, attempt_id=attempt_id)
        if not current.exists():
            return
        try:
            task_result = complete_transcript_generation.enqueue(
                generation_id, episode_id=episode_id, attempt_id=attempt_id, using=using
            )
        except Exception as exc:
            current.filter(status__in=TranscriptGeneration.ACTIVE_STATUSES).update(
                status=TranscriptGeneration.Status.FAILED,
                error_message=str(exc),
                completed_at=timezone.now(),
                updated_at=timezone.now(),
            )
            generation.refresh_from_db(using=using)
            raise
        current.update(task_result_id=str(task_result.id))
        generation.task_result_id = str(task_result.id)

    transaction.on_commit(enqueue_committed, using=using, robust=transaction.get_connection(using).in_atomic_block)
    return TranscriptEnqueueResult(generation=generation, enqueued=True)
