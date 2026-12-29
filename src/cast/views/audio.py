from collections.abc import Iterable
from typing import Any

from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils.translation import gettext_lazy as _, ngettext
from modelsearch.backends.base import BaseSearchResults
from wagtail.admin import messages
from wagtail.models import ReferenceIndex

from ..forms import AudioForm, get_audio_upload_form
from ..media_ingest import AUDIO_FILE_FIELDS, admin_policy
from ..media_permissions import audio_permission_policy
from ..models import Audio, Post
from ..search_utils import normalize_modelsearch_query, safe_modelsearch_results
from ..voxhelm import voxhelm_configured
from . import AuthenticatedHttpRequest
from .media import MediaAdminConfig, MediaAdminViews
from .voxhelm import (
    get_audio_transcript_status_context,
    get_generation_readiness,
    user_can_generate_transcript_for_audio,
)


def get_audio_data(audio: Audio) -> dict[str, Any]:
    """
    helper function: given a audio, return the json to pass back to the
    chooser panel - move to model FIXME
    """
    return {
        "id": audio.id,
        "title": audio.title,
        "edit_url": reverse("castaudio:edit", args=(audio.id,)),
    }


def _search_audio(base_audios: Any, raw_query_string: str) -> tuple[Any | BaseSearchResults, str | None]:
    return safe_modelsearch_results(base_audios, raw_query_string), normalize_modelsearch_query(
        raw_query_string
    ) or None


def _extra_audio_edit_context(request: HttpRequest, audio: Audio) -> dict[str, Any]:
    return {
        "transcript_status_url": reverse("cast-voxhelm:status_audio", args=(audio.pk,)),
        **get_generation_readiness(request=request, audio=audio),
        "generate_transcript_url": reverse("cast-voxhelm:generate_audio", args=(audio.pk,)),
        "user_can_generate_transcript": voxhelm_configured(request_or_site=request)
        and user_can_generate_transcript_for_audio(request=request, audio=audio),
        **get_audio_transcript_status_context(audio=audio),
    }


def _posts_with_audio_in_draft(audio: Audio) -> list[int]:
    """Return the ids of the posts whose unpublished changes use this audio."""
    # Only the latest revision knows the changes. The database narrows the revisions down to those with the
    # number of this audio, so that only a few are loaded; the references decide whether it is the audio.
    in_body = Q()
    for end in (",", "}"):
        in_body |= Q(latest_revision__content__body__icontains=f": {audio.pk}{end}")
    candidates = Post.objects.filter(has_unpublished_changes=True).filter(
        Q(latest_revision__content__podcast_audio=audio.pk) | in_body
    )
    body_block = Post._meta.get_field("body").stream_block
    post_ids = []
    for post in candidates.specific():
        draft = post.get_latest_revision_as_object()
        if getattr(draft, "podcast_audio_id", None) == audio.pk or any(
            model is Audio and object_id == str(audio.pk)
            for model, object_id, *_ in body_block.extract_references(draft.body)
        ):
            post_ids.append(post.pk)
    return post_ids


def _audio_usage_context(request: HttpRequest, audio: Audio) -> dict[str, Any]:
    """The posts and episodes that lose this audio when it is deleted."""
    # ``Post.audios`` is only filled when a post is published; the reference index also knows the body of a post
    # that was never published, as it was first saved.
    references = ReferenceIndex.get_references_to(audio).filter(base_content_type__model="page")
    posts = Post.objects.filter(
        Q(pk__in=audio.episodes.values("pk"))
        | Q(pk__in=Post.audios.through.objects.filter(audio=audio).values("post"))
        | Q(pk__in=[int(pk) for pk in references.values_list("object_id", flat=True)])
        | Q(pk__in=_posts_with_audio_in_draft(audio))
    ).order_by("title", "pk")
    return {"used_by": [(post, post.permissions_for_user(request.user).can_edit()) for post in posts]}


def _warn_about_withdrawn_voice_samples(request: HttpRequest, audio: Audio) -> None:
    count = audio.voice_samples_to_review
    if not count:
        return
    messages.warning(
        request,
        ngettext(
            "The audio file changed, so %(count)d approved voice sample cut from it is pending again. "
            "Check its time range and approve it in the contributor's voice samples.",
            "The audio file changed, so %(count)d approved voice samples cut from it are pending again. "
            "Check their time ranges and approve them in the contributors' voice samples.",
            count,
        )
        % {"count": count},
    )


def _create_audio(user: Any) -> Audio:
    return Audio(user=user)


def _audio_message_arg(audio: Audio) -> Any:
    return audio.title


def _audio_edit_form_initial(audio: Audio) -> dict[str, Any]:
    return {"chaptermarks": audio.chapters_as_text}


def _audio_files_for_size(audio: Audio) -> Iterable[Any]:
    return (media_file for _, media_file in audio.uploaded_audio_files)


audio_admin_config = MediaAdminConfig(
    model=Audio,
    permission_policy=audio_permission_policy,
    get_form=lambda: AudioForm,
    get_upload_form=get_audio_upload_form,
    url_namespace="castaudio",
    template_dir="cast/audio",
    plural_context_name="audios",
    singular_context_name="audio",
    chosen_step="audio_chosen",
    get_chosen_data=get_audio_data,
    create_instance=_create_audio,
    search=_search_audio,
    ordering="-created",
    show_popular_tags=True,
    index_search_placeholder=_("Search audio files"),
    index_fallback_placeholder=_("Search media"),
    added_message=_("Audio file '{0}' added."),
    add_error_message=_("The audio file could not be saved due to errors."),
    updated_message=_("Audio file '{0}' updated"),
    update_error_message=_("The media could not be saved due to errors."),
    after_update=_warn_about_withdrawn_voice_samples,
    deleted_message=_("Audio '{0}' deleted."),
    file_missing_message=_("The file could not be found. Please change the source or delete the audio file"),
    message_arg=_audio_message_arg,
    ingest_policy=lambda: admin_policy(AUDIO_FILE_FIELDS),
    upload_in_progress_message=_("Another audio or video upload is already in progress."),
    probe_timeout_message=_("Audio probing exceeded the upload budget."),
    probe_failed_message=_("Audio probing failed."),
    lock_uploads=True,
    edit_form_initial=_audio_edit_form_initial,
    get_files_for_size=_audio_files_for_size,
    extra_edit_context=_extra_audio_edit_context,
    extra_delete_context=_audio_usage_context,
)

_views = MediaAdminViews(audio_admin_config)

index = _views.index
chooser = _views.chooser


def add(request: AuthenticatedHttpRequest) -> HttpResponse:
    return _views.add(request)


def edit(request: AuthenticatedHttpRequest, audio_id: int) -> HttpResponse:
    return _views.edit(request, audio_id)


def delete(request: HttpRequest, audio_id: int) -> HttpResponse:
    return _views.delete(request, audio_id)


def chosen(request: HttpRequest, audio_id: int) -> HttpResponse:
    return _views.chosen(request, audio_id)


def chooser_upload(request: AuthenticatedHttpRequest) -> HttpResponse:
    return _views.chooser_upload(request)
