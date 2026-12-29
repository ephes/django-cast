"""Public transcript documents: Podlove and Podcast Index JSON, WebVTT and the HTML pages.

The transcript admin lives in ``cast.views.transcript``.
"""

from __future__ import annotations

import functools
import json
import logging
from collections.abc import Callable
from typing import Any

from django.db.models.fields.files import FieldFile
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy as _

from ..audio_access import authorize_transcript_access, prevent_private_media_caching, request_may_view_page
from ..models import Episode, Post, Transcript, get_template_base_dir
from ..models.theme import optional_theme_templates
from ..robots import apply_blog_robots_header
from ..site_lookup import get_site_specific_episode_or_404
from ..storage_errors import is_storage_failure, is_transient_storage_error
from ..transcripts import parsing, public
from ..transcripts.dote import convert_dote_to_podcastindex_transcript
from ..transcripts.visibility import editor_speaker_preview_episode, public_episode_from_request
from .htmx_helpers import HtmxHttpRequest

logger = logging.getLogger(__name__)

# Seconds a client should wait before retrying after a transient storage outage.
STORAGE_UNAVAILABLE_RETRY_AFTER = 30


def _storage_outage_as_503(
    view: Callable[..., HttpResponse], message: str | Promise = "Transcript storage temporarily unavailable"
) -> Callable[..., HttpResponse]:
    """Answer 503 with ``Retry-After`` when any storage read in ``view`` hits a transient outage."""

    @functools.wraps(view)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        try:
            return view(request, *args, **kwargs)
        except Exception as exc:
            if not is_transient_storage_error(exc):
                raise
            logger.warning("Transcript storage unavailable for %s: %r", request.path, exc)
            response = HttpResponse(message, status=503)
            response["Retry-After"] = str(STORAGE_UNAVAILABLE_RETRY_AFTER)
            return response

    return wrapper


_page_storage_outage_as_503 = functools.partial(
    _storage_outage_as_503,
    message=_("The transcript is not available right now. Please try again in a few minutes."),
)


def _authorized_transcript(request: HttpRequest, pk: int) -> tuple[Transcript, Any]:
    """Return the transcript and the page that lets this request read it."""
    transcript = get_object_or_404(Transcript, pk=pk)
    granting_page = authorize_transcript_access(
        request, transcript=transcript, explicit_anchor_id=request.GET.get("episode_id")
    )
    return transcript, granting_page


def _read_artifact(
    field: FieldFile, read: Callable[[FieldFile], Any], *, label: str, invalid_message: str
) -> tuple[Any, HttpResponse | None]:
    """Return the content of a stored artifact, or the response that explains why there is none."""
    if not field:
        return None, HttpResponse(f"{label} not available", status=404)
    try:
        return read(field), None
    except OSError as exc:
        if is_storage_failure(exc):
            raise
        return None, HttpResponse(f"{label} missing", status=404)
    except (json.JSONDecodeError, parsing.TranscriptArtifactError):
        return None, HttpResponse(invalid_message, status=400)


def _speaker_episode_for_request(request: HttpRequest, *, transcript: Transcript, granting_page: Any) -> Any | None:
    """Return the live ``episode_id`` anchor, or an editor's unpublished preview anchor."""
    return public_episode_from_request(request, transcript=transcript) or editor_speaker_preview_episode(
        granting_page, getattr(request, "user", None)
    )


@_storage_outage_as_503
def podlove_transcript_json(request: HttpRequest, pk: int) -> HttpResponse:
    """Return the podlove transcript content as JSON because of CORS restrictions."""
    transcript, granting_page = _authorized_transcript(request, pk)
    data, error = _read_artifact(
        transcript.podlove,
        public.read_json_object,
        label="Podlove file",
        invalid_message="Invalid JSON format in podlove file",
    )
    if error is not None:
        return error
    episode = _speaker_episode_for_request(request, transcript=transcript, granting_page=granting_page)
    data = public.public_podlove_data(data, transcript, episode=episode)
    return prevent_private_media_caching(JsonResponse(data), granting_page=granting_page)


@_storage_outage_as_503
def podcastindex_transcript_json(request: HttpRequest, pk: int) -> HttpResponse:
    """Return the podcastindex transcript content as JSON because of CORS restrictions."""
    transcript, granting_page = _authorized_transcript(request, pk)
    data, error = _read_artifact(
        transcript.dote,
        public.read_json_object,
        label="podcastindex JSON file",
        invalid_message="Invalid JSON format in dote file",
    )
    if error is not None:
        return error
    episode = _speaker_episode_for_request(request, transcript=transcript, granting_page=granting_page)
    if data:
        data = public.public_dote_data(data, transcript, episode=episode)
        try:
            data = convert_dote_to_podcastindex_transcript(data)
        except (ValueError, KeyError, TypeError):
            return HttpResponse("Invalid timestamp format in dote file", status=400)
    return prevent_private_media_caching(JsonResponse(data), granting_page=granting_page)


@_storage_outage_as_503
def webvtt_transcript(request: HttpRequest, pk: int) -> HttpResponse:
    """Return the transcript content as WebVTT because of CORS restrictions."""
    transcript, granting_page = _authorized_transcript(request, pk)
    content, error = _read_artifact(
        transcript.vtt, public.read_webvtt, label="WebVTT file", invalid_message="Invalid WebVTT file"
    )
    if error is not None:
        return error
    episode = _speaker_episode_for_request(request, transcript=transcript, granting_page=granting_page)
    content = public.public_webvtt_content(content, transcript, episode=episode)
    return prevent_private_media_caching(HttpResponse(content, content_type="text/vtt"), granting_page=granting_page)


def _render_transcript_html(
    request: HtmxHttpRequest,
    transcript: Transcript,
    base_template_dir: str,
    *,
    episode: Episode | None = None,
    granting_page: Any = None,
) -> HttpResponse:
    if not transcript.podlove:
        return HttpResponse("Transcript JSON not available", status=404)
    try:
        data = public.read_json_object(transcript.podlove)
    except json.JSONDecodeError:
        return HttpResponse("Invalid JSON format in podlove file", status=400)
    except (OSError, parsing.TranscriptArtifactError) as exc:
        if is_storage_failure(exc):
            raise  # An empty page would look like the transcript, also to a page cache.
        data = {}
    data = public.public_podlove_data(data, transcript, episode=episode)
    if episode is not None:
        context = episode.get_context(request)
        context["episode"] = episode
        context["episode_url"] = context.get("page_url") or episode.get_url(request=request)
        context["transcript"] = data
        blog: Any = episode.blog
    else:
        # The blog of the page that grants access, so themes apply its robots policy (noindex) here too.
        blog = getattr(granting_page, "blog", None)
        context = {"transcript": data, "episode": None, "blog": blog}
    templates = optional_theme_templates(base_template_dir, "transcript.html")
    return apply_blog_robots_header(render(request, templates, context), blog)


@_page_storage_outage_as_503
def episode_transcript(request: HtmxHttpRequest, blog_slug: str, episode_slug: str) -> HttpResponse:
    episode = get_site_specific_episode_or_404(request, blog_slug=blog_slug, episode_slug=episode_slug)
    if not request_may_view_page(episode, request):
        raise Http404("Transcript not found")
    transcript = episode.get_transcript_or_none()
    if transcript is None:
        raise Http404("Transcript not found")
    base_template_dir = episode.get_template_base_dir(request)
    return _render_transcript_html(request, transcript, base_template_dir, episode=episode)


@_page_storage_outage_as_503
def html_transcript(request: HtmxHttpRequest, transcript_pk: int, post_pk: int | None = None) -> HttpResponse:
    """Return the transcript content as HTML."""
    transcript = get_object_or_404(Transcript, pk=transcript_pk)
    granting_page = authorize_transcript_access(request, transcript=transcript, explicit_anchor_id=post_pk)
    post: Post | None = None
    if post_pk is not None:
        post = get_object_or_404(Post, pk=post_pk)
        post = post.specific
        if isinstance(post, Episode) and post.transcript and post.transcript.pk == transcript.pk:
            return redirect(post.get_transcript_url())
        base_template_dir = post.get_template_base_dir(request)
    else:
        base_template_dir = get_template_base_dir(request, pre_selected=None)
    episode = post if isinstance(post, Episode) else None
    return _render_transcript_html(
        request, transcript, base_template_dir, episode=episode, granting_page=granting_page
    )
