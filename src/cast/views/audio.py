from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils.translation import gettext_lazy as _, ngettext
from modelsearch.backends.base import BaseSearchResults
from wagtail.admin import messages
from wagtail.models import ReferenceIndex, Revision

from ..forms import AudioForm, get_audio_upload_form
from ..media_ingest import AUDIO_FILE_FIELDS, admin_policy
from ..media_permissions import audio_permission_policy
from ..models import Audio, Post, Transcript
from ..search_utils import normalize_modelsearch_query, safe_modelsearch_results
from ..voxhelm import voxhelm_configured
from . import AuthenticatedHttpRequest
from .media import MediaAdminConfig, MediaAdminViews
from .outdated import outdated_transcript_context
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
        **outdated_transcript_context(request, audio),
    }


# How a page uses an audio: in which version, and as the podcast audio of an episode or in the text.
AUDIO_USES = {
    "published:podcast_audio": _("podcast audio of the published episode"),
    "published:body": _("in the published text"),
    "scheduled:podcast_audio": _("podcast audio of a scheduled version"),
    "scheduled:body": _("in the text of a scheduled version"),
    "draft:podcast_audio": _("podcast audio of a draft"),
    "draft:body": _("in the text of a draft"),
}


def _audio_uses_in_revisions(audio: Audio) -> dict[int, set[str]]:
    """Return how the unpublished changes and scheduled versions of posts use this audio, by the id of the post."""
    using = audio._state.db
    post_types = ContentType.objects.db_manager(using).get_for_models(
        *(model for model in apps.get_models() if issubclass(model, Post))
    )
    drafts = Post.objects.using(using).filter(has_unpublished_changes=True)
    # A scheduled version goes live even if somebody saved a newer draft.
    waiting = Q(approved_go_live_at__isnull=False) | Q(pk__in=drafts.values("latest_revision"))
    # The database narrows the revisions down to those with the number of this audio, so that only a few
    # are loaded; the references decide whether it is the audio.
    with_number = Q(content__podcast_audio=audio.pk)
    for end in (",", "}"):
        with_number |= Q(content__body__icontains=f": {audio.pk}{end}")
    revisions = Revision.objects.using(using).filter(waiting, with_number, content_type__in=post_types.values())
    body_block = Post._meta.get_field("body").stream_block
    uses: dict[int, set[str]] = defaultdict(set)
    for revision in revisions:
        post = revision.as_object()
        version = "draft" if revision.approved_go_live_at is None else "scheduled"
        if getattr(post, "podcast_audio_id", None) == audio.pk:
            uses[post.pk].add(f"{version}:podcast_audio")
        if any(
            model is Audio and object_id == str(audio.pk)
            for model, object_id, *_rest in body_block.extract_references(post.body)
        ):
            uses[post.pk].add(f"{version}:body")
    return uses


def pages_using_audio(audio: Audio) -> list[tuple[Post, list[str]]]:
    """The posts and episodes that lose this audio when it is deleted, and how they use it."""
    using = audio._state.db
    as_podcast_audio = set(audio.episodes.using(using).values_list("pk", flat=True))
    # ``Post.audios`` is only filled when a post is published; the reference index also knows the body of a post
    # that was never published, as it was first saved.
    in_body = set(Post.audios.through.objects.using(using).filter(audio=audio).values_list("post", flat=True))
    references = ReferenceIndex.get_references_to(audio).using(using).filter(base_content_type__model="page")
    for page_id, model_path in references.values_list("object_id", "model_path"):
        (as_podcast_audio if model_path == "podcast_audio" else in_body).add(int(page_id))
    in_revisions = _audio_uses_in_revisions(audio)
    posts = Post.objects.using(using).filter(pk__in=as_podcast_audio | in_body | in_revisions.keys())
    used_by = []
    for post in posts.order_by("title", "pk"):
        version = "published" if post.live else "draft"
        uses = set(in_revisions.get(post.pk, ()))
        if post.pk in as_podcast_audio:
            uses.add(f"{version}:podcast_audio")
        if post.pk in in_body:
            uses.add(f"{version}:body")
        used_by.append((post, [use for use in AUDIO_USES if use in uses]))
    return used_by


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


def _warn_about_other_recording(request: HttpRequest, audio: Audio) -> None:
    if not audio.recording_replaced:
        return
    warnings = []
    if Transcript.objects.filter(audio=audio, outdated_since__isnull=False).exists():
        warnings.append(_("The transcript was made from the audio file before and may not fit the new one."))
    if audio.chapters_outdated_since is not None:
        warnings.append(_("The chapter marks were made for the audio file before and may not fit the new one."))
    for warning in warnings:
        messages.warning(
            request,
            warning,
            buttons=[messages.button(reverse("castaudio:edit", args=(audio.pk,)), _("Check"))],
        )


def _after_update(request: HttpRequest, audio: Audio) -> None:
    _warn_about_withdrawn_voice_samples(request, audio)
    _warn_about_other_recording(request, audio)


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
    after_update=_after_update,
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
    get_used_by=pages_using_audio,
    use_labels=AUDIO_USES,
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
