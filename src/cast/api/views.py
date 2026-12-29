"""Legacy django-cast API surface with frozen response contracts.

This module intentionally preserves its existing response shapes for current
clients, including ``cast.api.editor.media.LegacyVideoCreateView`` returning a bare-text ``"<pk>"`` body with
``201 Created``. New clients should use ``cast.api.editor.*`` endpoints, which
provide structured errors, scoped authorization, and ``If-Match`` revision
conflict handling. This freeze follows the 2026-06-25 media-detail plan.
"""

import hashlib
import json
import logging
from collections import OrderedDict
from functools import cached_property
from typing import Any, cast

from django.db import transaction
from django.db.models import QuerySet
from django.http import Http404, HttpRequest, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.decorators import method_decorator
from django.utils.http import parse_etags
from django.views.decorators.csrf import csrf_protect
from modelsearch.backends.base import BaseSearchResults
from rest_framework import generics, status
from rest_framework.decorators import api_view
from rest_framework.exceptions import PermissionDenied
from rest_framework.fields import Field
from rest_framework.permissions import AllowAny, BasePermission, IsAdminUser, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from wagtail.api.v2.filters import SearchFilter
from wagtail.api.v2.router import WagtailAPIRouter
from wagtail.api.v2.views import PagesAPIViewSet
from wagtail.images.api.v2.serializers import ImageSerializer
from wagtail.images.api.v2.views import ImagesAPIViewSet
from wagtail.images.models import AbstractImage
from wagtail.models import Site

from .. import appsettings
from ..audio_access import authorize_audio_access, page_grants_audio_access, page_is_unrestricted_public
from ..filters import PostFilterset
from ..forms import SelectThemeForm
from ..http_types import HtmxHttpRequest
from ..media_permissions import audio_permission_policy, video_permission_policy
from ..modal_facet_counts import get_modal_facet_counts
from ..models import (
    Audio,
    Blog,
    Post,
    SpamFilter,
    Video,
    get_template_base_dir,
    get_template_base_dir_choices,
)
from ..player import build_player_payload
from ..podlove import build_podlove_player_config
from ..renditions import browsers_can_show, get_rendition_or_none
from ..search_suggestions import get_search_suggestions
from ..storage_errors import is_transient_storage_error
from ..transcripts.visibility import (
    editor_speaker_preview_episode,
)
from ..views.theme import set_template_base_dir
from ..views.transcript_public import STORAGE_UNAVAILABLE_RETRY_AFTER
from .editor.scopes import HasEditorScope
from .pagination import StandardResultsSetPagination
from .private import PrivateAPIView
from .serializers import (
    AudioPodloveSerializer,
    AudioSerializer,
    FacetCountSerializer,
    SimpleBlogSerializer,
    VideoSerializer,
)

logger = logging.getLogger(__name__)


@api_view(["GET"])
def api_root(request: Request) -> Response:
    """
    Show API contents.
    If you add any object types, add them here!
    """
    root_api_urls = (
        # ("images", request.build_absolute_uri(reverse("cast:api:image_list"))),
        # ("galleries", request.build_absolute_uri(reverse("cast:api:gallery_list"))),
        ("videos", request.build_absolute_uri(reverse("cast:api:video_list"))),
        ("audios", request.build_absolute_uri(reverse("cast:api:audio_list"))),
        ("comment_training_data", request.build_absolute_uri(reverse("cast:api:comment-training-data"))),
        ("themes", request.build_absolute_uri(reverse("cast:api:theme-list"))),
        ("pages", request.build_absolute_uri(reverse("cast:api:wagtail:pages:listing"))),
        ("images", request.build_absolute_uri(reverse("cast:api:wagtail:images:listing"))),
        ("facet_counts", request.build_absolute_uri(reverse("cast:api:facet-counts-list"))),
    )
    return Response(OrderedDict(root_api_urls))


class VideoListView(PrivateAPIView, generics.ListAPIView):
    serializer_class = VideoSerializer
    pagination_class = StandardResultsSetPagination
    permission_classes = (IsAuthenticated,)

    def get_queryset(self) -> QuerySet[Video]:
        user = self.request.user
        qs = Video.objects.all().filter(user=user)
        return qs.order_by("-created", "-pk")


class VideoDetailView(PrivateAPIView, generics.RetrieveDestroyAPIView):
    serializer_class = VideoSerializer
    permission_classes = (IsAuthenticated, HasEditorScope)
    required_scopes = {"GET": None, "DELETE": "delete"}

    def get_queryset(self) -> QuerySet[Video]:
        user = self.request.user
        return Video.objects.filter(user=user)

    def perform_destroy(self, instance: Video) -> None:
        if not self.request.user.has_perm(
            "wagtailadmin.access_admin"
        ) or not video_permission_policy.user_has_permission_for_instance(self.request.user, "delete", instance):
            raise PermissionDenied("You do not have permission to delete this video.")
        instance.delete()


class AudioListView(PrivateAPIView, generics.ListAPIView):
    serializer_class = AudioSerializer
    pagination_class = StandardResultsSetPagination
    permission_classes = (IsAuthenticated,)

    def get_queryset(self) -> QuerySet[Audio]:
        user = self.request.user
        qs = Audio.objects.all().filter(user=user)
        return qs.order_by("-created", "-pk")


class AudioDetailView(PrivateAPIView, generics.RetrieveDestroyAPIView):
    serializer_class = AudioSerializer
    permission_classes = (IsAuthenticated, HasEditorScope)
    required_scopes = {"GET": None, "DELETE": "delete"}

    def get_queryset(self) -> QuerySet[Audio]:
        user = self.request.user
        return Audio.objects.filter(user=user)

    def perform_destroy(self, instance: Audio) -> None:
        if not self.request.user.has_perm(
            "wagtailadmin.access_admin"
        ) or not audio_permission_policy.user_has_permission_for_instance(self.request.user, "delete", instance):
            raise PermissionDenied("You do not have permission to delete this audio.")
        instance.delete()


class AudioPodloveDetailView(generics.RetrieveAPIView):
    queryset = Audio.objects.all()
    serializer_class = AudioPodloveSerializer
    permission_classes = (AllowAny,)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        post_id = kwargs.get("post_id")
        episode_id = request.query_params.get("episode_id")
        # Every supplied anchor must authorize for this audio. ``episode_id`` is not
        # only an access check: it also drives the serialized episode link, so an
        # unvalidated value could surface a draft/restricted episode of the same
        # audio. Authorizing each anchor keeps the access gate and the rendered
        # context consistent; a mismatched or non-public anchor is a 404.
        anchors = [anchor for anchor in (post_id, episode_id) if anchor is not None]
        if anchors:
            granting_pages = [
                authorize_audio_access(request, audio=instance, explicit_anchor_id=anchor) for anchor in anchors
            ]
        else:
            granting_pages = [authorize_audio_access(request, audio=instance)]
        if episode_id is not None:
            instance.set_episode_id(int(episode_id))
        # An editor previewing an unpublished episode sees its approved speaker names;
        # such a granting page is never unrestricted public, so the response below is
        # always marked private/no-store.
        speaker_episode = None
        if anchors:
            speaker_episode = editor_speaker_preview_episode(granting_pages[0], request.user)

        # Retrieve post_id from kwargs and add it to context
        if not hasattr(self, "request"):
            # those attributes need to be set before calling get_serializer_context
            self.request = request
            self.format_kwarg = None
        context = self.get_serializer_context()
        if post_id is not None:
            # Serialize the page that passed authorization: a second lookup could see a
            # different (e.g. unpublished) snapshot than the one the access check approved.
            context["post"] = granting_pages[0]
        if speaker_episode is not None:
            context["speaker_episode"] = speaker_episode

        serializer = self.get_serializer(instance, context=context)
        response = Response(serializer.data)
        if any(not page_is_unrestricted_public(page) for page in granting_pages):
            # Preview/restricted authorization must be rechecked on every request,
            # including after credentials or page permissions are revoked.
            response["Cache-Control"] = "private, no-store"
            patch_vary_headers(response, ("Cookie", "Authorization"))
        return response


class AudioPlayerTranscriptView(generics.RetrieveAPIView):
    """Public, sanitized transcript-cue source for the custom audio player.

    The custom player loads the transcript lazily, fetching this endpoint once the
    first time the reader opens the Transcript panel. Returns the normalized,
    sanitized ``{"cues": [...]}`` shape — never the raw Podlove file.
    """

    queryset = Audio.objects.all()
    permission_classes = (AllowAny,)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        audio = self.get_object()
        post_id = kwargs.get("post_id") or request.query_params.get("post_id")
        post = self._get_authorized_post(post_id, audio, request)
        if post is None:
            # Do not leak unsanitized data for a missing/mismatched context.
            raise Http404("No transcript available for this audio in the given context.")
        speaker_post = editor_speaker_preview_episode(post, request.user) or post
        try:
            payload = build_player_payload(audio, post=speaker_post, request=request, inline_transcript=False)
        except Exception as exc:
            if not is_transient_storage_error(exc):
                raise
            # The player keeps the cues of a successful answer, but asks again after an error.
            logger.warning("Transcript storage unavailable for %s: %r", request.path, exc)
            return Response(
                {"detail": "Transcript storage temporarily unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={"Cache-Control": "no-store", "Retry-After": str(STORAGE_UNAVAILABLE_RETRY_AFTER)},
            )
        cues = payload["transcript"]["cues"]

        # A strong ETag over the *sanitized* cues stays correct across transcript
        # edits and contributor/speaker-mapping changes. Public responses get a
        # short freshness window: transcript labels are editorial content, so
        # serving an hour-old attribution is not acceptable, while immediate
        # repeat opens should not rebuild the full sanitized payload. Revalidation
        # returns a small 304 response when the cues are unchanged.
        serialized = json.dumps(cues, ensure_ascii=False, sort_keys=True)
        etag = f'"{hashlib.sha256(serialized.encode("utf-8")).hexdigest()}"'
        if_none_match = request.headers.get("If-None-Match", "")
        validators = parse_etags(if_none_match)
        if validators == ["*"] or etag in {tag.removeprefix("W/") for tag in validators}:
            response: Response = Response(status=status.HTTP_304_NOT_MODIFIED)
        else:
            response = Response({"cues": cues})
        response["ETag"] = etag
        self._set_cache_headers(response, post)
        return response

    @staticmethod
    def _set_cache_headers(response: Response, post: Post) -> None:
        specific = getattr(post, "specific", post)
        if page_is_unrestricted_public(specific):
            response["Cache-Control"] = "public, max-age=30, must-revalidate"
            return
        response["Cache-Control"] = "private, no-store"
        patch_vary_headers(response, ("Cookie", "Authorization"))

    @staticmethod
    def _get_authorized_post(post_id: Any, audio: Audio, request: Request) -> Post | None:
        """Resolve the owning post when the request may read its transcript.

        Grants access when the post references the audio and is either publicly
        viewable (live + view restrictions satisfied) or editable by the
        requester (Wagtail preview / unpublished drafts).
        """
        if post_id is None:
            return None
        try:
            post = Post.objects.get(pk=int(post_id))
        except (Post.DoesNotExist, ValueError, TypeError):
            return None
        if page_grants_audio_access(post.specific, audio, request):
            return post
        return None


class PlayerConfig(generics.RetrieveAPIView):
    permission_classes = (AllowAny,)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        template_base_dir = get_template_base_dir(request, None)
        color_scheme = request.query_params.get("color_scheme")
        config = build_podlove_player_config(template_base_dir=template_base_dir, color_scheme=color_scheme)
        return Response(config)


class FacetCountListView(generics.ListAPIView):
    serializer_class = SimpleBlogSerializer
    pagination_class = StandardResultsSetPagination
    permission_classes = (AllowAny,)

    def get_queryset(self) -> QuerySet[Blog]:
        return Blog.objects.all().live().public().order_by("-first_published_at")


# Read-only: the modal calculator owns a short repeatable-read snapshot, which
# PostgreSQL only allows outside an ``ATOMIC_REQUESTS`` transaction.
@method_decorator(transaction.non_atomic_requests, name="dispatch")
class FacetCountsDetailView(generics.RetrieveAPIView):
    serializer_class = FacetCountSerializer
    permission_classes = (AllowAny,)

    def get_queryset(self) -> QuerySet[Blog]:
        return Blog.objects.all().live().public()

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        if request.query_params.get("mode") == "modal":
            blog = self.get_object()
            payload = get_modal_facet_counts(blog, request.query_params)
            return Response(payload)
        return super().retrieve(request, *args, **kwargs)


class SearchSuggestionsView(APIView):
    """Return bounded title-prefix destinations for a public Blog or Podcast."""

    permission_classes = (AllowAny,)

    def get(self, request: Request, pk: int) -> Response:
        blog = get_object_or_404(Blog.objects.live().public(), pk=pk)
        current_site = Site.find_for_request(request._request)
        payload = get_search_suggestions(blog=blog, params=request.query_params, current_site=current_site)
        response = Response(payload)
        patch_cache_control(response, private=True, no_store=True)
        return response


class CommentTrainingDataView(PrivateAPIView):
    permission_classes = (IsAdminUser,)

    @staticmethod
    def get(request: Request, _format: Any = None) -> JsonResponse:
        """
        Return training data for comment classification.
        """
        train = SpamFilter.get_training_data_comments()
        return JsonResponse(train, safe=False)


class ThemeListView(generics.ListAPIView):
    """
    Return a list of available themes. Mark the currently selected theme.
    This is used by the theme switcher for the vue frontend for example.
    """

    permission_classes = (AllowAny,)

    def get_queryset(self) -> None:
        return None

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        choices = get_template_base_dir_choices()
        request = cast(HtmxHttpRequest, request)
        template_base_dir = get_template_base_dir(request, None)
        themes = []
        for slug, name in choices:
            selected = slug == template_base_dir
            themes.append({"slug": slug, "name": name, "selected": selected})
        result = {"items": themes}
        return Response(result)


@method_decorator(csrf_protect, name="dispatch")
class UpdateThemeView(APIView):
    """
    Update the selected theme.

    DRF exempts API views from CSRF unless a session user authenticates, so
    anonymous posts would let any other site switch a visitor's theme. The SPA
    clients send ``X-CSRFToken``.
    """

    permission_classes = (AllowAny,)

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        if not isinstance(request.data, dict):
            return Response({"error": "Invalid request"}, status=status.HTTP_400_BAD_REQUEST)

        new_theme_slug = request.data.get("theme_slug", None)
        form = SelectThemeForm({"template_base_dir": new_theme_slug})
        if not form.is_valid():
            return Response({"error": "Theme slug is invalid"}, status=status.HTTP_400_BAD_REQUEST)

        request = cast(HtmxHttpRequest, request)
        set_template_base_dir(request, form.cleaned_data["template_base_dir"])

        return Response({"message": "Theme updated successfully"}, status=status.HTTP_200_OK)


class RemoveNullBytesMixin:
    """
    Workaround for query parameters containing null bytes. There
    should be proper input validation in Wagtail APIViewSets, but
    this is a quick fix for now.
    """

    request: HttpRequest

    def cleanup_null_bytes(self) -> None:
        params = self.request.GET
        cleaned = None
        for key, values in params.lists():
            if any("\x00" in value for value in values):
                if cleaned is None:
                    cleaned = params.copy()
                cleaned.setlist(key, [value.replace("\x00", "") for value in values])
        if cleaned is not None:
            cast(Any, self.request).GET = cleaned

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        self.cleanup_null_bytes()
        # pycharm gets it, mypy doesn't
        return super().filter_queryset(queryset)  # type: ignore


class _FilteredPagesSearchFilter(SearchFilter):
    def filter_queryset(self, request: Request, queryset: QuerySet, view: APIView) -> QuerySet | BaseSearchResults:
        if request.GET.get("use_post_filter") == "true":
            # PostFilterset already handled search. Keep the query available to pagination.
            return queryset
        return super().filter_queryset(request, queryset, view)


class FilteredPagesAPIViewSet(RemoveNullBytesMixin, PagesAPIViewSet):
    filter_backends = [
        _FilteredPagesSearchFilter if backend is SearchFilter else backend
        for backend in PagesAPIViewSet.filter_backends
    ]

    def _extend_known_query_parameters(self) -> None:
        additional_query_params = PostFilterset.Meta.fields + [
            "use_post_filter",
            "date_before",
            "date_after",
            "template_base_dir",
            "render_for_feed",
            "theme",
        ]
        known_query_parameters = cast(set[str], getattr(self, "known_query_parameters", set()))
        setattr(self, "known_query_parameters", known_query_parameters.union(additional_query_params))

    def _apply_template_base_dir_override(self) -> None:
        template_base_dir = self.request.GET.get("template_base_dir") or self.request.GET.get("theme")
        if not template_base_dir:
            return
        choices = {slug for slug, _name in get_template_base_dir_choices()}
        if template_base_dir not in choices:
            return
        setattr(self.request, "cast_template_base_dir", template_base_dir)
        if hasattr(self.request, "_request"):
            setattr(self.request._request, "cast_template_base_dir", template_base_dir)

    def get_filtered_queryset(self) -> QuerySet[Any]:
        self._extend_known_query_parameters()
        self._apply_template_base_dir_override()
        return PostFilterset(data=self.request.GET, queryset=super().get_queryset()).qs

    @cached_property
    def _filtered_queryset(self) -> QuerySet[Any]:
        # Wagtail calls get_queryset again to resolve the serializer model.
        return self.get_filtered_queryset()

    def get_queryset(self) -> QuerySet[Any]:
        self.cleanup_null_bytes()
        if self.request.GET.get("use_post_filter") == "true":
            return self._filtered_queryset
        self._extend_known_query_parameters()
        self._apply_template_base_dir_override()
        return super().get_queryset()


DOWNLOAD_RENDITION_SPEC = "max-2560x2560|format-jpeg"


def public_images_api_enabled() -> bool:
    # Fail closed: only a real ``True`` opens the endpoint (``cast.E001`` reports non-bool values).
    return appsettings.CAST_PUBLIC_IMAGES_API is True


class CastImagesAPIPermission(BasePermission):
    """Restrict the Wagtail images API to active staff unless ``CAST_PUBLIC_IMAGES_API`` is enabled.

    The stock Wagtail images endpoint lists every original upload in unrestricted
    collections, including images only used by drafts or private pages, together
    with a ``download_url`` pointing at the unprocessed original file.
    """

    def has_permission(self, request: Request, view: APIView) -> bool:
        if public_images_api_enabled():
            return True
        user = request.user
        return bool(user and user.is_active and user.is_staff)


class ImageDownloadUrlField(Field):
    """The original, or a JPEG of an original that not every browser shows, such as HEIC."""

    def get_attribute(self, instance: AbstractImage) -> AbstractImage:
        return instance

    def to_representation(self, image: AbstractImage) -> str:
        if browsers_can_show(image.file.name):
            return image.file.url
        rendition = get_rendition_or_none(image, DOWNLOAD_RENDITION_SPEC)
        return rendition.url if rendition else ""


class CastImageSerializer(ImageSerializer):
    download_url = ImageDownloadUrlField(read_only=True)


class CastImagesAPIViewSet(RemoveNullBytesMixin, ImagesAPIViewSet):
    # Public pages describe their cover image with this serializer, too.
    base_serializer_class = CastImageSerializer
    permission_classes = (CastImagesAPIPermission,)

    def finalize_response(self, request: Request, response: Response, *args: Any, **kwargs: Any) -> Response:
        response = super().finalize_response(request, response, *args, **kwargs)
        if not public_images_api_enabled():
            # Staff-only responses must not be stored by shared or full-site caches.
            patch_cache_control(response, private=True, no_store=True)
            patch_vary_headers(response, ("Cookie", "Authorization"))
        return response


# Wagtail API
wagtail_api_router = WagtailAPIRouter("cast:api:wagtail")
wagtail_api_router.register_endpoint("pages", FilteredPagesAPIViewSet)
wagtail_api_router.register_endpoint("images", CastImagesAPIViewSet)
