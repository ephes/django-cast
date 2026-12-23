from urllib.parse import urlparse

from django.http import HttpRequest

from .types import (
    AudioById,
    AudiosByPostID,
    ImageById,
    ImagesByPostID,
    MediaLookup,
    VideoById,
    VideosByPostID,
)


def _blog_url_from_referer(request: HttpRequest, base_blog_url: str) -> str:
    """Return blog URL with pagination state preserved from the HTTP referer.

    If the referer points to the same blog on the same host and includes query
    parameters (e.g. ``?page=2``), the full path with query string is returned.
    Otherwise falls back to the plain blog URL.
    """
    referer = request.headers.get("referer", "")
    if not referer:
        return base_blog_url
    try:
        parsed = urlparse(referer)
    except ValueError:
        return base_blog_url
    # Only use referer from the same host (prevent open redirect)
    if parsed.netloc and parsed.netloc != request.get_host():
        return base_blog_url
    # Normalize trailing slashes for comparison (e.g. /blog vs /blog/)
    if parsed.path.rstrip("/") == base_blog_url.rstrip("/") and parsed.query:
        return f"{base_blog_url}?{parsed.query}"
    return base_blog_url


def build_media_lookup(
    post_pk: int,
    *,
    images_by_post_id: ImagesByPostID,
    videos_by_post_id: VideosByPostID,
    audios_by_post_id: AudiosByPostID,
    images: ImageById,
    videos: VideoById,
    audios: AudioById,
) -> MediaLookup:
    """Rebuild a post's ``media_lookup`` from the snapshot's per-post id sets.

    Shared by the feed and blog-index repositories. Returns a fresh
    mapping keyed by ``"image"`` / ``"video"`` / ``"audio"``; keys are present only
    when the post has media of that kind, preserving the previous behavior.
    """
    media_lookup: MediaLookup = {}
    for image_pk in images_by_post_id.get(post_pk, ()):
        media_lookup.setdefault("image", {})[image_pk] = images[image_pk]
    for video_pk in videos_by_post_id.get(post_pk, ()):
        media_lookup.setdefault("video", {})[video_pk] = videos[video_pk]
    for audio_pk in audios_by_post_id.get(post_pk, ()):
        media_lookup.setdefault("audio", {})[audio_pk] = audios[audio_pk]
    return media_lookup


def apply_cover_fallback(
    cover_image_url: str, cover_alt_text: str, blog_cover_image_url: str, blog_cover_alt_text: str
) -> tuple[str, str]:
    """Fall back to the blog's cover image when the post has none."""
    if cover_image_url == "" and blog_cover_image_url:
        return blog_cover_image_url, blog_cover_alt_text
    return cover_image_url, cover_alt_text
