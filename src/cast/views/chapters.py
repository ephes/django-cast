from __future__ import annotations

from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_http_methods

from cast.audio_access import authorize_audio_access, prevent_private_media_caching
from cast.models import Audio
from cast.player import iter_valid_chapters

validate_chapter_url = URLValidator(schemes=["http", "https"])


# Not require_safe: Django 6.2 adds the HTTP method QUERY to it.
@require_http_methods(["GET", "HEAD"])
def chapters_json(request: HttpRequest, pk: int) -> HttpResponse:
    """Return Podcasting 2.0 chapters JSON for an audio object."""
    audio = get_object_or_404(Audio, pk=pk)
    granting_page = authorize_audio_access(request, audio=audio, explicit_anchor_id=request.GET.get("episode_id"))
    chapter_data: list[dict[str, int | float | str]] = []
    for start, title, row in iter_valid_chapters(audio):
        chapter: dict[str, int | float | str] = {"startTime": start, "title": title}
        for source, field in (("href", "url"), ("image", "img")):
            value = row.get(source)
            if not isinstance(value, str) or not value:
                continue
            try:
                validate_chapter_url(value)
                # Accessing port also checks that its number is in range.
                _ = urlsplit(value).port
            except (ValidationError, ValueError):
                continue
            chapter[field] = value
        chapter_data.append(chapter)
    data: dict[str, str | list[dict[str, int | float | str]]] = {"version": "1.2.0", "chapters": chapter_data}
    return prevent_private_media_caching(
        JsonResponse(data, content_type="application/json+chapters"), granting_page=granting_page
    )
