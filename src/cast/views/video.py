from collections.abc import Iterable
from typing import Any

from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from modelsearch.backends.base import BaseSearchResults
from wagtail.admin import messages

from .. import appsettings
from ..forms import get_video_form
from ..media_ingest import admin_policy
from ..media_permissions import video_permission_policy
from ..models import Video
from ..search_utils import normalize_modelsearch_query, safe_modelsearch_results
from ..video_tasks import cancel_conversion, queue_conversion
from . import AuthenticatedHttpRequest
from .media import MediaAdminConfig, MediaAdminViews


def get_video_data(video: Video) -> dict[str, Any]:
    """
    helper function: given a video, return the json to pass back to the
    chooser panel - move to model FIXME
    """
    return {
        "id": video.id,
        "title": video.title,
        "edit_url": reverse("castvideo:edit", args=(video.id,)),
    }


def _search_video(base_videos: Any, raw_query_string: str) -> tuple[Any | BaseSearchResults, str | None]:
    return safe_modelsearch_results(base_videos, raw_query_string), normalize_modelsearch_query(
        raw_query_string
    ) or None


def _create_video(user: Any) -> Video:
    return Video(user=user)


def _video_message_arg(video: Video) -> Any:
    return video.title


def _video_files_for_size(video: Video) -> Iterable[Any]:
    return (video.original,)


def _extra_video_edit_context(request: HttpRequest, video: Video) -> dict[str, Any]:
    return {
        "converts_videos": bool(appsettings.CAST_VIDEO_CONVERTER),
        "conversion_hides_original": appsettings.CAST_VIDEO_ORIGINAL_ACCESS != "public",
    }


def _with_renditions(videos: QuerySet[Video]) -> QuerySet[Video]:
    return videos.prefetch_related("renditions") if appsettings.CAST_VIDEO_CONVERTER else videos


video_admin_config = MediaAdminConfig(
    model=Video,
    permission_policy=video_permission_policy,
    get_form=get_video_form,
    url_namespace="castvideo",
    template_dir="cast/video",
    plural_context_name="videos",
    singular_context_name="video",
    chosen_step="video_chosen",
    get_chosen_data=get_video_data,
    create_instance=_create_video,
    search=_search_video,
    ordering="-created",
    prepare_queryset=_with_renditions,
    show_popular_tags=True,
    index_search_placeholder=_("Search video files"),
    index_fallback_placeholder=_("Search media"),
    added_message=_("Video file '{0}' added."),
    add_error_message=_("The video file could not be saved due to errors."),
    updated_message=_("Video file '{0}' updated"),
    update_error_message=_("The media could not be saved due to errors."),
    deleted_message=_("Video '{0}' deleted."),
    file_missing_message=_("The file could not be found. Please change the source or delete the video file"),
    message_arg=_video_message_arg,
    ingest_policy=lambda: admin_policy(("original", "poster")),
    upload_in_progress_message=_("Another audio or video upload is already in progress."),
    probe_timeout_message=_("Video probing exceeded the upload budget."),
    probe_failed_message=_("Video probing failed."),
    lock_uploads=True,
    edit_form_initial=None,
    get_files_for_size=_video_files_for_size,
    extra_edit_context=_extra_video_edit_context,
)

_views = MediaAdminViews(video_admin_config)

index = _views.index
chooser = _views.chooser


def add(request: AuthenticatedHttpRequest) -> HttpResponse:
    return _views.add(request)


def edit(request: AuthenticatedHttpRequest, video_id: int) -> HttpResponse:
    return _views.edit(request, video_id)


def delete(request: HttpRequest, video_id: int) -> HttpResponse:
    return _views.delete(request, video_id)


@require_POST
def convert(request: HttpRequest, video_id: int) -> HttpResponse:
    """Start the conversion of a video again or cancel it."""
    video = get_object_or_404(
        video_permission_policy.instances_user_has_permission_for(request.user, "change"), id=video_id
    )
    rendition = video.web_rendition
    if request.POST.get("action") == "cancel":
        if cancel_conversion(video):
            messages.success(request, _("The conversion was canceled."))
        else:
            messages.warning(request, _("The conversion has already ended."))
    elif rendition is not None and rendition.is_active:
        messages.warning(request, _("The video is already being converted."))
    elif queue_conversion(video, again=True):
        messages.success(request, _("The video will be converted."))
    return redirect("castvideo:edit", video.pk)


def chosen(request: HttpRequest, video_id: int) -> HttpResponse:
    return _views.chosen(request, video_id)


def chooser_upload(request: AuthenticatedHttpRequest) -> HttpResponse:
    return _views.chooser_upload(request)
