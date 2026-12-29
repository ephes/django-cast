"""Editor API for the transcript of an episode: read it, request one from Voxhelm, or send a finished one."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist, ValidationError as DjangoValidationError
from django.db import router, transaction
from django.db.models import F
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from wagtail.models import Page, Site

from ... import appsettings
from ...file_replacement import claim_row_write
from ...media_permissions import audio_permission_policy
from ...media_validation import validate_transcript_upload
from ...models import Audio, Episode, Transcript, TranscriptGeneration
from ...transcripts import interchange
from ...transcripts.editing import episode_from_latest_revision
from ...transcripts.generation_status import get_transcript_generation, transcript_complete
from ...transcripts.parsing import TranscriptArtifactError
from ...transcripts.services import transcript_revision
from ...transcripts.versions import replace_artifacts
from ...transcripts.visibility import editor_speaker_preview_episode, speaker_preview_policy
from ...voxhelm import (
    VoxhelmError,
    build_known_speaker_references,
    configuration_error_for_editors,
    count_episode_diarization_speakers,
    enqueue_audio_transcript_generation,
    resolve_bool_setting,
    voxhelm_configured,
)
from .errors import EditorFlatError, EditorNotFound, EditorPermissionDenied, EditorValidationError
from .media import audio_files_revision, lock_audio, refuse_other_files, refuse_public_audio
from .views import EditorAPIView, EpisodeEditorMixin


def _bool_setting_payload(name: str, site: Site | None) -> dict[str, Any]:
    try:
        enabled, source = resolve_bool_setting(name, False, request_or_site=site)
    except ImproperlyConfigured as exc:
        return {"enabled": None, "source": "invalid", "error": configuration_error_for_editors(exc)}
    return {"enabled": enabled, "source": source}


def configuration_payload(*, draft: Episode, audio: Audio | None, site: Site | None) -> dict[str, Any]:
    """Describe what a generation requested now would send to Voxhelm.

    ``source`` names the level each boolean came from (``site``, ``django``,
    ``environment``, ``default``, or ``invalid``), so a client can tell when a
    Wagtail site setting overrides the deployment environment.
    """
    diarization = _bool_setting_payload("CAST_VOXHELM_DIARIZATION_ENABLED", site)
    known_speaker = _bool_setting_payload("CAST_VOXHELM_KNOWN_SPEAKER_ENABLED", site)
    mode = audio.transcript_diarization_mode if audio is not None else None
    if mode == Audio.TranscriptDiarizationMode.ENABLED:
        diarize = True
    elif mode == Audio.TranscriptDiarizationMode.DISABLED:
        diarize = False
    else:
        diarize = diarization["enabled"] is True
    # Voice samples can only be sent as URLs, not with an uploaded audio.
    uploads = _bool_setting_payload("CAST_VOXHELM_UPLOAD_AUDIO", None)["enabled"] is True
    request_known_speakers = diarize and known_speaker["enabled"] is True and not uploads
    return {
        "voxhelm_configured": voxhelm_configured(request_or_site=site),
        "diarization": diarization,
        "known_speaker": known_speaker,
        "transcript_diarization_mode": mode,
        "diarize": diarize,
        "expected_speaker_count": count_episode_diarization_speakers(draft) if diarize else None,
        "known_speaker_count": len(build_known_speaker_references(draft)) if request_known_speakers else 0,
    }


def generation_payload(generation: TranscriptGeneration | None) -> dict[str, Any] | None:
    if generation is None:
        return None
    is_stale = generation.is_stale
    return {
        "status": "interrupted" if is_stale else generation.status,
        "active": generation.status in generation.ACTIVE_STATUSES and not is_stale,
        "error": generation.error_message,
        "task_ref": generation.task_ref,
        "voxhelm_job_id": generation.voxhelm_job_id,
        "created_at": generation.created_at,
        "updated_at": generation.updated_at,
        "started_at": generation.started_at,
        "completed_at": generation.completed_at,
    }


def _speaker_context_episode(episode: Episode, user: Any) -> Episode | None:
    preview = editor_speaker_preview_episode(episode, user)
    if preview is not None:
        return preview
    return episode if episode.live else None


def transcript_payload(transcript: Transcript | None, *, episode: Episode, user: Any) -> dict[str, Any] | None:
    if transcript is None:
        return None
    speaker_labels = transcript.get_speaker_labels()
    context_episode = _speaker_context_episode(episode, user)
    mapping, allowed = speaker_preview_policy(transcript, episode=context_episode, speaker_labels=speaker_labels)
    preview_labels: list[str] = []
    for label in speaker_labels:
        shown = mapping.get(label, label)
        if shown in allowed and shown not in preview_labels:
            preview_labels.append(shown)
    suggestions = None
    if transcript.speakers:
        summary = transcript.known_speaker_review_summary()
        suggestions = {key: summary[key] for key in ("total", "confident", "uncertain", "by_speaker")}
    mappings = [
        {
            "speaker_label": mapping_row.speaker_label,
            "review_state": mapping_row.review_state,
            "contributor": (
                {"id": mapping_row.contributor_id, "slug": mapping_row.contributor.slug}
                if mapping_row.contributor is not None
                else None
            ),
            "display_name": mapping_row.target_display_name,
        }
        for mapping_row in transcript.speaker_mappings.select_related("contributor").filter(active=True)
    ]
    return {
        "id": transcript.pk,
        "revision": transcript_revision(transcript),
        "outdated_since": transcript.outdated_since,
        "complete": transcript_complete(transcript),
        "edit_url": reverse("cast-transcript:edit", args=(transcript.pk,)),
        "speaker_labels": speaker_labels,
        "preview_speaker_labels": preview_labels,
        "speaker_mappings": mappings,
        "known_speaker_suggestions": suggestions,
    }


def _transcript_or_none(audio: Audio | None) -> Transcript | None:
    if audio is None:
        return None
    try:
        return audio.transcript
    except ObjectDoesNotExist:
        return None


def submitted_artifacts(request: Request) -> dict[str, bytes]:
    """The three stored files made from the one submitted transcript, whatever its format."""
    uploads = [upload for _field, uploads in request.FILES.lists() for upload in uploads]
    if len(uploads) != 1 or "transcript" not in request.FILES:
        raise EditorValidationError(
            {"transcript": [{"code": "required", "message": "Submit exactly one transcript file."}]}
        )
    upload = uploads[0]
    try:
        validate_transcript_upload(upload, max_bytes=int(appsettings.CAST_TRANSCRIPT_UPLOAD_MAX_BYTES))
        return interchange.write_artifacts(interchange.read_transcript(upload.read()))
    except DjangoValidationError as exc:
        error = {"code": exc.code or "invalid", "message": exc.messages[0]}
    except TranscriptArtifactError as exc:
        error = {"code": "invalid", "message": str(exc)}
    raise EditorValidationError({"transcript": [error]})


def submitted_source(request: Request) -> tuple[str, str]:
    """The audio and its files that the submitted transcript was made from."""
    fields = ("audio", "base_files_revision")
    missing = [name for name in fields if not request.data.get(name)]
    if missing:
        message = "Name the audio that the transcript was made from."
        raise EditorValidationError({name: [{"code": "required", "message": message}] for name in missing})
    audio_id, files_revision = (str(request.data[name]) for name in fields)
    return audio_id, files_revision


def store_finished_transcript(
    audio: Audio, artifacts: dict[str, bytes], *, base_revision: Any, using: str
) -> tuple[bool, bool]:
    """Store the files unless the site has something the client does not know; return (created, changed).

    The caller holds the lock of the audio row. The generation and the transcript are locked in the
    same order as when Voxhelm's transcript is imported, and before anything is compared.
    """
    generations = TranscriptGeneration.objects.using(using).filter(audio_id=audio.pk)
    generations.update(updated_at=F("updated_at"))
    generation = generations.first()
    transcript, created = Transcript.objects.using(using).get_or_create(
        audio_id=audio.pk, defaults={"collection": audio.collection}
    )
    transcripts = Transcript.objects.using(using).filter(pk=transcript.pk)
    transcripts.update(source_fingerprint=F("source_fingerprint"))
    transcript = transcripts.get()
    transcript.speaker_mappings.update(active=F("active"))

    generation_active = generation is not None and generation.is_active
    if not generation_active:
        # An interrupted generation could still be taken up and would replace this transcript.
        now = timezone.now()
        generations.filter(status__in=TranscriptGeneration.ACTIVE_STATUSES).update(
            status=TranscriptGeneration.Status.FAILED,
            attempt_id=uuid4(),
            error_message=gettext("Somebody sent a finished transcript instead."),
            completed_at=now,
            updated_at=now,
        )
    if all(transcript._read_file_bytes(name) == content for name, content in artifacts.items()):
        # Whoever repeats a request whose answer got lost cannot know the revision.
        # The request names the current files of the audio, so the stored transcript fits them.
        transcripts.update(outdated_since=None)
        return False, False
    if generation_active:
        raise EditorFlatError(
            "generation_active",
            "A transcript is being generated for this audio; send yours again when that is over.",
            status_code=status.HTTP_409_CONFLICT,
        )
    if base_revision != ("" if created else transcript_revision(transcript)):
        raise EditorFlatError(
            "revision_conflict",
            "The transcript differs from the submitted base revision.",
            status_code=status.HTTP_409_CONFLICT,
        )
    transcript.collection = audio.collection
    replace_artifacts(transcript, artifacts)
    return created, True


class EpisodeTranscriptView(EpisodeEditorMixin, EditorAPIView):
    """Read the transcript of an episode's podcast audio, request one from Voxhelm, or send a finished one."""

    required_scopes = {"GET": None, "POST": "write", "PUT": "write"}

    def _target(
        self, request: Request, pk: int, *, denied_message: str, for_update: bool = False
    ) -> tuple[Episode, Episode, Any, Site | None]:
        episode = self._get_episode(pk, request.user, denied_message=denied_message, for_update=for_update)
        # The latest revision carries the draft's podcast audio and contributor assignments,
        # matching the Wagtail "Generate transcript" action.
        draft = episode_from_latest_revision(episode)
        site = episode.get_site() or Site.find_for_request(request._request)
        return episode, draft, draft.podcast_audio, site

    def _payload(
        self,
        request: Request,
        *,
        episode: Episode,
        draft: Episode,
        audio: Any,
        site: Any,
        generation: TranscriptGeneration | None,
    ) -> dict:
        return {
            "episode": {"id": episode.pk},
            "audio": {"id": audio.pk, "files_revision": audio_files_revision(audio)} if audio is not None else None,
            "configuration": configuration_payload(draft=draft, audio=audio, site=site),
            "generation": generation_payload(generation),
            "transcript": transcript_payload(_transcript_or_none(audio), episode=episode, user=request.user),
        }

    def get(self, request: Request, *args: Any, pk: int, **kwargs: Any) -> Response:
        episode, draft, audio, site = self._target(request, pk, denied_message="You cannot view this draft.")
        if audio is not None and not audio_permission_policy.user_has_permission_for_instance(
            request.user, "choose", audio
        ):
            raise EditorNotFound("Audio not found.")
        generation = get_transcript_generation(audio) if audio is not None else None
        return Response(
            self._payload(request, episode=episode, draft=draft, audio=audio, site=site, generation=generation)
        )

    def _put_target(
        self, request: Request, pk: int, *, for_update: bool = False
    ) -> tuple[Episode, Episode, Any, Site | None]:
        target = self._target(request, pk, denied_message="You cannot edit this draft.", for_update=for_update)
        if target[2] is None:
            raise EditorValidationError(
                {"podcast_audio": [{"code": "required", "message": "Set podcast_audio before sending a transcript."}]}
            )
        return target

    def put(self, request: Request, *args: Any, pk: int, **kwargs: Any) -> Response:
        episode, _draft, audio, _site = self._put_target(request, pk)
        audio_id, files_revision = submitted_source(request)
        artifacts = submitted_artifacts(request)
        using = router.db_for_write(Audio, instance=audio)
        with transaction.atomic(using=using):
            # Reading the file takes a while, and an editor may choose another audio meanwhile. First
            # the page and then the audio, as when a page is saved. SQLite needs a write for its lock.
            claim_row_write(Page, episode.pk, using=using)
            episode, draft, audio, site = self._put_target(request, pk, for_update=True)
            if audio_id != str(audio.pk):
                raise EditorFlatError(
                    "audio_changed",
                    "The episode has another audio than the one that the transcript was made from.",
                    status_code=status.HTTP_409_CONFLICT,
                )
            current_audio = lock_audio(request, audio.pk, using=using)
            refuse_other_files(current_audio, files_revision)
            created, changed = store_finished_transcript(
                current_audio, artifacts, base_revision=request.data.get("base_revision", ""), using=using
            )
            # Under the locks, or the answer could name the revision of somebody's later edit.
            data = self._payload(
                request,
                episode=episode,
                draft=draft,
                audio=current_audio,
                site=site,
                generation=get_transcript_generation(current_audio),
            )
        return Response(
            {"changed": changed, **data}, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )

    def post(self, request: Request, *args: Any, pk: int, **kwargs: Any) -> Response:
        user = request.user
        episode, draft, audio, site = self._target(request, pk, denied_message="You cannot edit this draft.")
        if audio is None:
            raise EditorValidationError(
                {
                    "podcast_audio": [
                        {"code": "required", "message": "Set podcast_audio before generating a transcript."}
                    ]
                }
            )
        if not audio_permission_policy.user_has_permission_for_instance(user, "change", audio):
            raise EditorPermissionDenied("You cannot generate a transcript for this episode's audio.")
        refuse_public_audio(request, audio)
        try:
            result = enqueue_audio_transcript_generation(
                audio=audio, request_or_site=site, requested_by=user, episode=draft
            )
        except ImproperlyConfigured as exc:
            raise EditorFlatError(
                "voxhelm_not_configured",
                f"Transcript generation is not configured: {configuration_error_for_editors(exc)}",
                status_code=status.HTTP_409_CONFLICT,
            ) from exc
        except VoxhelmError as exc:
            raise EditorFlatError(
                "voxhelm_error",
                f"Transcript generation failed: {exc}",
                status_code=status.HTTP_502_BAD_GATEWAY,
            ) from exc
        data = {
            "enqueued": result.enqueued,
            **self._payload(
                request, episode=episode, draft=draft, audio=audio, site=site, generation=result.generation
            ),
        }
        return Response(data, status=status.HTTP_202_ACCEPTED)
