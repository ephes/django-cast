"""The pictures a phone shows first, small and from the site itself.

On the page of a post the cover, the picture its text begins with or the poster of a video is
often the largest thing on the screen of a phone. From another host, such as a CDN, it waits for a
connection of its own, and a poster can be a photo of several megabytes.

Themes call these functions, directly or through ``{% load cast_page_pictures %}``. The addresses
work as soon as the site includes ``cast.picture_urls``; without it they are those of the storage.
"""

import logging
import re
from collections.abc import Iterable, Mapping
from hashlib import sha256
from html import escape, unescape
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple

from django.core.cache import cache
from django.core.signing import Signer
from django.urls import NoReverseMatch, reverse
from django.utils.crypto import constant_time_compare
from PIL import Image
from wagtail.images import get_image_model

from .models import Video
from .renditions import get_rendition_or_none

if TYPE_CHECKING:
    from .models import Post

logger = logging.getLogger(__name__)

# What the site serves itself. No SVG: from the site's own address it could run scripts.
CONTENT_TYPES = {
    ".avif": "image/avif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
# As wide as most phones at two pixels per point.
PHONE_PICTURE_SPEC = "width-760|format-webp|webpquality-65"
# A small poster fits into this box. Upright ones get more height.
POSTER_BOX = (960, 1280)
# The name of a file changes with its picture, so what is known about it may live long.
CACHE_SECONDS = 30 * 24 * 60 * 60
_RETRY_SECONDS = 10 * 60
_EXIF_ORIENTATION = 0x0112
# Blocks that put no picture before the first picture block.
_BLOCKS_WITHOUT_PICTURE = {"audio", "code", "heading", "paragraph"}
# Tags as a whole. Comments, scripts and styles are one piece each, so nothing inside them counts.
_PIECE = re.compile(
    r"""<!--.*?-->|<(?P<raw>script|style|textarea)\b.*?</(?P=raw)\s*>"""
    r"""|<(?P<name>[a-z][\w-]*)(?P<attributes>(?:[^>"']|"[^"]*"|'[^']*')*)>""",
    re.IGNORECASE | re.DOTALL,
)
_POSTER = re.compile(r"""(?<![\w-])poster="([^"]*)\"""", re.IGNORECASE)
_SIZE = re.compile(r"(?<![\w-])(?:width|height)\s*=", re.IGNORECASE)


class Poster(NamedTuple):
    """The small poster of a video and the sides of the original, which are 0 if they are not known."""

    address: str
    width: int = 0
    height: int = 0


def file_name(file: Any) -> str:
    return PurePosixPath(file.name).name


def cache_key(kind: str, pk: int, name: str) -> str:
    # Not every cache takes every character of a file name in a key.
    return f"cast:page-pictures:{kind}:{pk}:{sha256(name.encode()).hexdigest()}"


def _signer() -> Signer:
    return Signer(salt="cast.page_pictures")


def signature(kind: str, pk: int, name: str) -> str:
    """Only addresses that a page of the site has named are served."""
    return _signer().signature(f"{kind}:{pk}:{name}")


def signature_is_valid(kind: str, pk: int, name: str, given: str) -> bool:
    signer = _signer()
    # Pages from a cache may be older than the current secret key.
    keys = [signer.key, *signer.fallback_keys]
    return any(constant_time_compare(signer.signature(f"{kind}:{pk}:{name}", key), given) for key in keys)


def _own_address(kind: str, pk: int, file: Any) -> str:
    name = file_name(file)
    try:
        return reverse(f"cast_pictures:{kind}", args=[pk, signature(kind, pk, name), name])
    except NoReverseMatch:
        return file.url


def picture_address(rendition: Any) -> str:
    """The address of a rendition on this site; other formats than those for photos keep theirs."""
    if PurePosixPath(rendition.file.name).suffix.lower() not in CONTENT_TYPES:
        return rendition.url
    # Not the id of the rendition: Wagtail returns a fresh one without it.
    return _own_address("picture", rendition.image_id, rendition.file)


def poster_address(video: Video) -> str:
    """The address of a small copy of a video's poster on this site."""
    return _own_address("poster", video.pk, video.poster)


def _poster_size(video: Video) -> tuple[int, ...]:
    """The sides of the poster, so that the text below does not move when it arrives.

    They are 0 if the poster cannot be read. Without an answer from the storage there are none.
    """
    key = cache_key("poster-size", video.pk, file_name(video.poster))
    size = cache.get(key)
    if size is None:
        failed: tuple[int, ...] = ()
        try:
            with video.poster.open("rb") as file:
                file.read(1)  # Some storages answer only now. What fails from here on is the picture.
                file.seek(0)
                failed = (0, 0)
                with Image.open(file) as source:
                    size = source.size
                    if source.getexif().get(_EXIF_ORIENTATION, 1) >= 5:  # a quarter turn
                        size = size[1], size[0]
        except Exception as error:  # Every storage has errors of its own. The page works without the size.
            logger.warning("Could not read the poster of video %s", video.pk, exc_info=True)
            if isinstance(error, FileNotFoundError):
                failed = (0, 0)
            cache.set(key, failed, _RETRY_SECONDS)
            return failed
        cache.set(key, size, CACHE_SECONDS)
    return size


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
            rendition = get_rendition_or_none(image[0], PHONE_PICTURE_SPEC)
            return picture_address(rendition) if rendition else ""
    return ""


def _without_query(address: str) -> str:
    # Storages may sign every address anew.
    return address.partition("?")[0]


def small_posters(page: "Post") -> dict[str, Poster]:
    """The small posters by the address of the original without its query, for the videos in the text of a post."""
    values = [block.value for section in page.body for block in section.value if block.block_type == "video"]
    posters = {}
    answers = True
    for video in _resolve(values, Video):
        if not video.poster:
            continue
        original, address = video.poster.url, poster_address(video)
        if address == original:
            continue  # The site does not include the addresses, so nothing changes.
        # A storage that did not answer once is not asked again for this page.
        size = _poster_size(video) if answers else ()
        answers = bool(size)
        posters[_without_query(original)] = Poster(address, *size)
    return posters


def place_pictures(html: str, *, phone_picture: str = "", posters: Mapping[str, Poster] | None = None) -> str:
    """Put the small pictures into the finished HTML of a text.

    ``phone_picture`` becomes the first source of the first ``<picture>``, for narrow screens only.
    ``posters`` replaces the posters of videos and gives the videos their size, if they have none.
    Without it a browser takes 300 x 150 pixels until the poster is there.
    """

    def with_small_poster(attributes: str) -> str:
        given = _POSTER.search(attributes)
        poster = (posters or {}).get(_without_query(unescape(given[1]))) if given else None
        if not given or not poster:
            return attributes
        size = f' width="{poster.width}" height="{poster.height}"'
        if not poster.width or _SIZE.search(attributes):
            size = ""
        return f'{attributes[: given.start()]}poster="{escape(poster.address)}"{size}{attributes[given.end() :]}'

    def place(match: re.Match[str]) -> str:
        nonlocal phone_picture
        name = (match["name"] or "").lower()
        if name == "video":
            return f"<{match['name']}{with_small_poster(match['attributes'])}>"
        if name in {"img", "picture"} and phone_picture:
            address, phone_picture = phone_picture, ""
            if name == "picture":  # An image without a <picture> around it has no place for a source.
                source = f'<source media="(max-width: 480px)" srcset="{escape(address)}" type="image/webp">'
                return f"{match[0]}{source}"
        return match[0]

    return _PIECE.sub(place, html)
