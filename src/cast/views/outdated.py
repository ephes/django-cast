"""What an editor decides when the audio got another recording than its transcript or its chapter marks.

Neither is hidden or changed until then: see ``Audio.save`` for when they count as outdated.
"""

from __future__ import annotations

from typing import Any

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from wagtail.admin import messages

from ..media_permissions import audio_permission_policy, transcript_permission_policy
from ..models import Audio, Transcript
from ..transcripts.generation_status import get_transcript_generation
from .voxhelm import _get_redirect_url, generation_available


def outdated_transcript_context(request: HttpRequest, audio: Audio, *, generate_url: str = "") -> dict[str, Any]:
    """Context of ``cast/wagtail/_outdated_transcript.html``, empty if there is nothing to decide."""
    transcript = getattr(audio, "transcript", None)
    if transcript is None or transcript.outdated_since is None:
        return {}
    generation = get_transcript_generation(audio)
    if generation is not None and generation.is_active:
        return {}  # Somebody has decided already. If it fails, the question comes back.
    if not generation_available(request=request, audio=audio):
        generate_url = ""
    elif not generate_url:
        generate_url = reverse("cast-voxhelm:generate_audio", args=(audio.pk,))
    return {
        "outdated_transcript": transcript,
        "can_change_outdated_transcript": transcript_permission_policy.user_has_permission_for_instance(
            request.user, "change", transcript
        ),
        "generate_outdated_url": generate_url,
        "outdated_next": request.get_full_path(),
    }


def _keep(request: HttpRequest, obj: Audio | Transcript, field: str, kept_message: Any) -> None:
    """Clear the mark, but only the one that the editor saw."""
    since = getattr(obj, field)
    if since is not None:
        kept = since.isoformat() == request.POST.get("outdated_since") and (
            type(obj).objects.filter(pk=obj.pk, **{field: since}).update(**{field: None})
        )
        if not kept:
            messages.error(request, _("The audio file was replaced again in the meantime. Please check once more."))
            return
    messages.success(request, kept_message)


@login_required
@require_POST
def keep_transcript(request: HttpRequest, transcript_id: int) -> HttpResponse:
    transcript = get_object_or_404(
        transcript_permission_policy.instances_user_has_permission_for(request.user, "change"), pk=transcript_id
    )
    _keep(request, transcript, "outdated_since", _("The transcript stays as it is."))
    return redirect(_get_redirect_url(request, reverse("cast-transcript:edit", args=(transcript.pk,))))


@login_required
@require_POST
def keep_chapters(request: HttpRequest, audio_id: int) -> HttpResponse:
    audio = get_object_or_404(
        audio_permission_policy.instances_user_has_permission_for(request.user, "change"), pk=audio_id
    )
    _keep(request, audio, "chapters_outdated_since", _("The chapter marks stay as they are."))
    return redirect(_get_redirect_url(request, reverse("castaudio:edit", args=(audio.pk,))))
