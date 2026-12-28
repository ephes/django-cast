"""The pictures a phone shows first, small and from the site itself.

On the page of a post the cover, the picture its text begins with or the poster of a video is
often the largest thing on the screen of a phone. From another host, such as a CDN, it waits for a
connection of its own, and a poster can be a photo of several megabytes.

Themes call these functions, directly or through ``{% load cast_page_pictures %}``. The addresses
work as soon as the site includes ``cast.picture_urls``; without it they are those of the storage.
"""

import re
from collections.abc import Iterable, Mapping
from html import escape, unescape
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from django.core.signing import Signer
from django.urls import NoReverseMatch, reverse
from django.utils.crypto import constant_time_compare
from wagtail.images import get_image_model
from wagtail.images.models import SourceImageIOError

from .models import Video

if TYPE_CHECKING:
    from .models import Post

# As wide as most phones at two pixels per point.
PHONE_PICTURE_SPEC = "width-760|format-webp|webpquality-65"
# Blocks that put no picture before the first picture block.
_BLOCKS_WITHOUT_PICTURE = {"audio", "code", "heading", "paragraph"}
# Tags as a whole. Comments, scripts and styles are one piece each, so nothing inside them counts.
_PIECE = re.compile(
    r"""<!--.*?-->|<(?P<raw>script|style|textarea)\b.*?</(?P=raw)\s*>"""
    r"""|<(?P<name>[a-z][\w-]*)(?P<attributes>(?:[^>"']|"[^"]*"|'[^']*')*)>""",
    re.IGNORECASE | re.DOTALL,
)
_POSTER = re.compile(r"""(?<![\w-])poster="([^"]*)\"""", re.IGNORECASE)


def file_name(file: Any) -> str:
    return PurePosixPath(file.name).name


def signature(kind: str, pk: int, name: str) -> str:
    """Only addresses that a page of the site has named are served."""
    return Signer(salt="cast.page_pictures").signature(f"{kind}:{pk}:{name}")


def signature_is_valid(kind: str, pk: int, name: str, given: str) -> bool:
    return constant_time_compare(signature(kind, pk, name), given)


def _own_address(kind: str, pk: int, file: Any) -> str:
    name = file_name(file)
    try:
        return reverse(f"cast_pictures:{kind}", args=[pk, signature(kind, pk, name), name])
    except NoReverseMatch:
        return file.url


def picture_address(rendition: Any) -> str:
    """The address of a rendition on this site."""
    # Not the id of the rendition: Wagtail returns a fresh one without it.
    return _own_address("picture", rendition.image_id, rendition.file)


def poster_address(video: Video) -> str:
    """The address of a small copy of a video's poster on this site."""
    return _own_address("poster", video.pk, video.poster)


def _resolve(values: Iterable[Any], model: Any) -> list[Any]:
    """The objects of chooser blocks, which hold ids on a page and objects in a preview."""
    values = [value for value in values if value is not None]
    ids = [value for value in values if isinstance(value, int)]
    found = model.objects.in_bulk(ids) if ids else {}
    objects = (found.get(value) if isinstance(value, int) else value for value in values)
    return [item for item in objects if item is not None]


def phone_picture(page: "Post") -> str:
    """The address of a small copy of the picture the text of a post begins with, or ""."""
    for section in page.body:
        for block in section.value:
            if block.block_type in _BLOCKS_WITHOUT_PICTURE:
                continue
            image = _resolve([block.value], get_image_model()) if block.block_type == "image" else []
            # A GIF may move and an SVG scales, which the copy would not.
            if not image or image[0].file.name.lower().endswith((".gif", ".svg")):
                return ""
            try:
                return picture_address(image[0].get_rendition(PHONE_PICTURE_SPEC))
            except SourceImageIOError:
                return ""
    return ""


def small_posters(page: "Post") -> dict[str, str]:
    """The addresses of small posters by the address of the original, for the videos in the text of a post."""
    values = [block.value for section in page.body for block in section.value if block.block_type == "video"]
    return {video.poster.url: poster_address(video) for video in _resolve(values, Video) if video.poster}


def place_pictures(html: str, *, phone_picture: str = "", posters: Mapping[str, str] | None = None) -> str:
    """Put the small pictures into the finished HTML of a text.

    ``phone_picture`` becomes the first source of the first ``<picture>``, for narrow screens only.
    ``posters`` replaces the posters of videos.
    """

    def small_poster(match: re.Match[str]) -> str:
        address = (posters or {}).get(unescape(match[1]))
        return f'poster="{escape(address)}"' if address else match[0]

    def place(match: re.Match[str]) -> str:
        nonlocal phone_picture
        name = (match["name"] or "").lower()
        if name == "video":
            return f"<{match['name']}{_POSTER.sub(small_poster, match['attributes'])}>"
        if name in {"img", "source"} and phone_picture:
            address, phone_picture = phone_picture, ""
            if name == "source":  # An image without a <picture> around it has no place for a source.
                source = f'<source media="(max-width: 480px)" srcset="{escape(address)}" type="image/webp">'
                return f"{source}{match[0]}"
        return match[0]

    return _PIECE.sub(place, html)
