from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_GET, require_http_methods
from wagtail.admin import messages
from wagtail.contrib.settings.views import EditView as SettingsEditView
from wagtail.models import Site

from .. import appsettings
from ..media_permissions import audio_permission_policy
from ..models import Audio, Episode, Transcript
from ..models.transcript_generation import TranscriptGeneration
from ..models.voxhelm_settings import VoxhelmSettingsConflict, VoxhelmSettingsForm
from ..transcripts.editing import episode_from_latest_revision
from ..transcripts.regeneration import StaleRegenerationConfirmation, sign_regeneration
from ..voxhelm import (
    VoxhelmError,
    build_known_speaker_references,
    configuration_error_for_editors,
    enqueue_audio_transcript_generation,
    get_transcript_generation_status_context,
    resolve_audio_diarization_enabled,
    resolve_audio_episode,
    resolve_bool_setting,
    voxhelm_configured,
)


class VoxhelmSettingsEditView(SettingsEditView):
    def form_valid(self, form: VoxhelmSettingsForm) -> HttpResponse:
        try:
            return super().form_valid(form)
        except VoxhelmSettingsConflict as conflict:
            form.add_error(None, conflict)
            # Wagtail 8 also uses this metadata for invalid-form responses.
            self.produced_error_code = "validation_error"
            self.produced_error_message = self.get_error_message()
            return self.form_invalid(form)


def generation_available(*, request: HttpRequest, audio: Audio) -> bool:
    return voxhelm_configured(request_or_site=request) and user_can_generate_transcript_for_audio(
        request=request, audio=audio
    )


def user_can_generate_transcript_for_audio(*, request: HttpRequest, audio: Audio) -> bool:
    return audio_permission_policy.user_has_permission_for_instance(request.user, "change", audio)


def user_can_generate_transcript_for_episode(*, request: HttpRequest, episode: Episode) -> bool:
    if episode.permissions_for_user(request.user).can_edit() is False:
        return False
    podcast_audio = episode.podcast_audio
    if not isinstance(podcast_audio, Audio):
        return False
    return user_can_generate_transcript_for_audio(request=request, audio=podcast_audio)


def resolve_site_for_audio(*, request: HttpRequest, audio: Audio) -> Site | None:
    site_ids = {site.pk for episode in audio.episodes.all() if (site := episode.get_site()) is not None}
    if len(site_ids) == 1:
        return Site.objects.filter(pk=site_ids.pop()).first()
    return Site.find_for_request(request)


def _get_redirect_url(request: HttpRequest, default_url: str) -> str:
    next_url = request.POST.get("next") or request.GET.get("next")
    if isinstance(next_url, str) and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return default_url


def _add_generation_queued_message(
    request: HttpRequest, *, title: str, generation: TranscriptGeneration, enqueued: bool
) -> None:
    if not enqueued:
        messages.info(request, _("Transcript generation is already in progress for '%(title)s'.") % {"title": title})
        return
    messages.success(
        request,
        _("Transcript generation queued for '%(title)s'.") % {"title": title},
        buttons=[messages.button(reverse("castaudio:edit", args=(generation.audio_id,)), _("View status"))],
    )


def _add_generation_configuration_error_message(request: HttpRequest, exc: ImproperlyConfigured) -> None:
    if not appsettings.CAST_VOXHELM_SITE_SETTINGS:
        messages.error(request, configuration_error_for_editors(exc))
        return
    messages.error(
        request,
        _(
            "Transcript generation failed: %(message)s Check Voxhelm configuration in Settings -> Voxhelm settings, "
            "Django settings, or deployment environment variables."
        )
        % {"message": exc},
    )


def _add_generation_error_message(request: HttpRequest, exc: VoxhelmError) -> None:
    messages.error(request, _("Transcript generation failed: %(message)s") % {"message": exc})


def _replaces_outdated(request: HttpRequest, transcript: Transcript) -> bool:
    """Whether the editor clicked "Generate again" in the notice that this transcript is outdated.

    The notice says what happens, so there is no second question. If the transcript or the
    audio has changed since, the usual confirmation shows what is there now.
    """
    since = transcript.outdated_since
    return since is not None and request.POST.get("replace_outdated") == since.isoformat()


def _regeneration_token(request: HttpRequest, audio: Audio) -> str:
    if hasattr(audio, "transcript") and _replaces_outdated(request, audio.transcript):
        return sign_regeneration(audio, audio.transcript)
    return request.POST.get("regeneration_token", "")


def _confirm_regeneration(request: HttpRequest, *, audio: Audio, redirect_url: str) -> HttpResponse | None:
    if not hasattr(audio, "transcript"):
        return redirect(redirect_url) if request.method == "GET" else None
    transcript = audio.transcript
    if request.method == "POST" and "replace_outdated" not in request.POST:
        if request.POST.get("confirm_regeneration") != "yes":
            return HttpResponse(_("Confirm replacement of the existing transcript first."), status=400)
        return None
    if _replaces_outdated(request, transcript):
        return None
    mappings = (
        transcript.speaker_mappings.filter(active=True).exclude(review_state="unmapped").select_related("contributor")
    )
    return render(
        request,
        "cast/wagtail/confirm_regenerate_transcript.html",
        {
            "audio": audio,
            "regeneration_token": sign_regeneration(audio, transcript),
            "named_voices": [mapping.target_display_name for mapping in mappings],
            "segment_decisions": sum(
                bool(segment.get("editor_decision")) for segment in transcript.get_speaker_suggestions()
            ),
            "glossary_decisions": sum(
                len(transcript.corrections_data.get(key, [])) for key in ("decisions", "occurrence_decisions")
            ),
            "episodes": audio.episodes.all(),
            "next": redirect_url,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def generate_episode_transcript(request: HttpRequest, episode_id: int) -> HttpResponse:
    episode = get_object_or_404(Episode.objects.specific(), pk=episode_id)
    redirect_url = _get_redirect_url(request, reverse("wagtailadmin_pages:edit", args=(episode.pk,)))
    if episode.permissions_for_user(request.user).can_edit() is False:
        raise PermissionDenied
    draft_episode = episode_from_latest_revision(episode)
    audio = draft_episode.podcast_audio
    if not isinstance(audio, Audio) or not user_can_generate_transcript_for_audio(request=request, audio=audio):
        raise PermissionDenied
    confirmation = _confirm_regeneration(request, audio=audio, redirect_url=redirect_url)
    if confirmation is not None:
        return confirmation
    site = episode.get_site() or Site.find_for_request(request)
    try:
        result = enqueue_audio_transcript_generation(
            audio=audio,
            request_or_site=site,
            requested_by=request.user,
            episode=draft_episode,
            regeneration_token=_regeneration_token(request, audio),
        )
    except StaleRegenerationConfirmation as exc:
        return HttpResponse(str(exc), status=409)
    except ImproperlyConfigured as exc:
        _add_generation_configuration_error_message(request, exc)
        return redirect(redirect_url)
    except VoxhelmError as exc:
        _add_generation_error_message(request, exc)
        return redirect(redirect_url)
    _add_generation_queued_message(
        request,
        title=draft_episode.title,
        generation=result.generation,
        enqueued=result.enqueued,
    )
    return redirect(redirect_url)


@login_required
@require_http_methods(["GET", "POST"])
def generate_audio_transcript(request: HttpRequest, audio_id: int) -> HttpResponse:
    audio = get_object_or_404(Audio, pk=audio_id)
    redirect_url = _get_redirect_url(request, reverse("castaudio:edit", args=(audio.pk,)))
    if not user_can_generate_transcript_for_audio(request=request, audio=audio):
        raise PermissionDenied
    confirmation = _confirm_regeneration(request, audio=audio, redirect_url=redirect_url)
    if confirmation is not None:
        return confirmation
    try:
        result = enqueue_audio_transcript_generation(
            audio=audio,
            request_or_site=resolve_site_for_audio(request=request, audio=audio),
            requested_by=request.user,
            regeneration_token=_regeneration_token(request, audio),
        )
    except StaleRegenerationConfirmation as exc:
        return HttpResponse(str(exc), status=409)
    except ImproperlyConfigured as exc:
        _add_generation_configuration_error_message(request, exc)
        return redirect(redirect_url)
    except VoxhelmError as exc:
        _add_generation_error_message(request, exc)
        return redirect(redirect_url)
    _add_generation_queued_message(
        request,
        title=audio.title or str(audio.pk),
        generation=result.generation,
        enqueued=result.enqueued,
    )
    return redirect(redirect_url)


def get_audio_transcript_status_context(*, audio: Audio) -> dict[str, str | bool]:
    return get_transcript_generation_status_context(audio=audio)


def get_generation_readiness(*, request: HttpRequest, audio: Audio, episode: Episode | None = None) -> dict[str, Any]:
    site = (episode.get_site() if episode is not None else None) or resolve_site_for_audio(
        request=request, audio=audio
    )
    try:
        diarization, _source = resolve_bool_setting("CAST_VOXHELM_DIARIZATION_ENABLED", request_or_site=site)
        known_speaker, _source = resolve_bool_setting("CAST_VOXHELM_KNOWN_SPEAKER_ENABLED", request_or_site=site)
        uploads, _source = resolve_bool_setting("CAST_VOXHELM_UPLOAD_AUDIO")
    except ImproperlyConfigured as exc:
        return {"readiness_error": configuration_error_for_editors(exc)}
    enabled = resolve_audio_diarization_enabled(audio, SimpleNamespace(diarization_enabled=diarization))
    reference_episode = resolve_audio_episode(audio, episode=episode)
    contributors = (
        {
            assignment.contributor_id: assignment.contributor
            for assignment in reference_episode.contributor_assignments.all()
        }
        if reference_episode is not None
        else {}
    )
    # Voice samples can only be sent as URLs, not with an uploaded audio.
    sends_samples = enabled and known_speaker and not uploads
    references = build_known_speaker_references(reference_episode) if sends_samples else []
    sent_ids = {reference["id"] for reference in references}
    return {
        "speaker_detection_enabled": enabled,
        "speaker_detection_inherited": audio.transcript_diarization_mode == "inherit",
        "known_speaker_enabled": known_speaker,
        "voice_sample_count": len(sent_ids),
        "voice_sample_total": len(contributors),
        "missing_voice_samples": [
            contributor.display_name for pk, contributor in contributors.items() if str(pk) not in sent_ids
        ],
        "audio_edit_url": reverse("castaudio:edit", args=(audio.pk,)),
    }


@login_required
@require_GET
def audio_transcript_status(request: HttpRequest, audio_id: int) -> HttpResponse:
    audio = get_object_or_404(Audio, pk=audio_id)
    if not user_can_generate_transcript_for_audio(request=request, audio=audio):
        raise PermissionDenied
    return JsonResponse(get_audio_transcript_status_context(audio=audio))
