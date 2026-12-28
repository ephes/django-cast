"""Serves the first pictures of a post from the site itself, see :mod:`cast.page_pictures`."""

from collections.abc import Callable
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from typing import Any

from django.core.cache import cache
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_http_methods
from PIL import Image, ImageOps
from wagtail.images import get_image_model

from ..models import Video
from ..page_pictures import file_name, signature_is_valid

# The name of a file changes with its picture, so both copies may live long.
CACHE_SECONDS = 30 * 24 * 60 * 60
BROWSER_SECONDS = 7 * 24 * 60 * 60
# Upright posters get more height.
POSTER_BOX = (960, 1280)
# No SVG: from the site's own address it could run scripts.
CONTENT_TYPES = {
    ".avif": "image/avif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def _serve(
    kind: str, pk: int, name: str, content_type: str, find: Callable[[], Any], read: Callable[[Any], bytes]
) -> HttpResponse:
    # The name comes from the address, and not every cache takes every character in a key.
    key = f"cast:page-pictures:{kind}:{pk}:{sha256(name.encode()).hexdigest()}"
    content = cache.get(key)
    if content is None:
        file = find()
        if not file or file_name(file) != name:
            raise Http404
        try:
            with file.open("rb") as opened:
                content = read(opened)
        except Exception:  # Every storage has errors of its own; the browser may still reach the file.
            return redirect(file.url)
        cache.set(key, content, CACHE_SECONDS)
    response = HttpResponse(content, content_type=content_type)
    response["Cache-Control"] = f"public, max-age={BROWSER_SECONDS}"
    return response


# Not require_safe: Django 6.2 adds the HTTP method QUERY to it.
@require_http_methods(["GET", "HEAD"])
def picture(request: HttpRequest, image_id: int, signature: str, name: str) -> HttpResponse:
    """A rendition of an image."""
    content_type = CONTENT_TYPES.get(PurePosixPath(name).suffix.lower())
    if content_type is None or not signature_is_valid("picture", image_id, name, signature):
        raise Http404

    def find() -> Any:
        files = (item.file for item in get_image_model().get_rendition_model().objects.filter(image_id=image_id))
        return next((file for file in files if file_name(file) == name), None)

    return _serve("picture", image_id, name, content_type, find, lambda file: file.read())


def _small_poster(file: Any) -> bytes:
    with Image.open(file) as source:
        source.draft("RGB", POSTER_BOX)  # A large JPEG opens in a smaller size, which saves time and memory.
        small = ImageOps.exif_transpose(source).convert("RGB")
    small.thumbnail(POSTER_BOX)
    result = BytesIO()
    small.save(result, "WEBP", quality=65)
    return result.getvalue()


@require_http_methods(["GET", "HEAD"])
def poster(request: HttpRequest, video_id: int, signature: str, name: str) -> HttpResponse:
    """A small copy of the poster of a video."""
    if not signature_is_valid("poster", video_id, name, signature):
        raise Http404

    def find() -> Any:
        video = Video.objects.filter(pk=video_id).first()
        return video and video.poster

    return _serve("poster", video_id, name, "image/webp", find, _small_poster)
