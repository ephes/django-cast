"""Request-local media for previews, without synchronizing persisted relationships."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from django.db import connections, router
from django.db.models import Model, Prefetch
from django.template.response import SimpleTemplateResponse
from django.utils.html import format_html
from django.utils.translation import gettext as _
from wagtail.admin.staticfiles import versioned_static
from wagtail.images import get_image_model
from wagtail.images.exceptions import InvalidFilterSpecError
from wagtail.images.models import Filter, SourceImageIOError

from .blocks import gallery_item_parts
from .models.image_renditions import get_all_filterstrings
from .models.repository.types import AudioById, ImageById, RenditionsForPosts, VideoById
from .rendition_tasks import draft_renditions_are_queued, queue_draft_renditions
from .renditions import ImageType, shared_original

if TYPE_CHECKING:
    from .models import Post

logger = logging.getLogger(__name__)

# End the address of every placeholder and of every original without renditions, so that
# the script finds them in any theme.
PENDING_MARKER = "#cast-pending"
FAILED_MARKER = "#cast-failed"
# As large as the image, so that nothing moves when the image takes its place.
EMPTY_PICTURE = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="{}" height="{}">'
    '<rect width="100%" height="100%" fill="#888" fill-opacity=".25"/></svg>'
)


def _media_id(value: Any, *, max_id: int = 2**63 - 1) -> int | None:
    if isinstance(value, dict):
        value = value.get("value")
    value = getattr(value, "pk", value)
    return value if type(value) is int and 0 < value <= max_id else None


def _max_media_id(using: str, model: type[Model]) -> int:
    """Return the largest admissible chooser ID, or 0 for non-integer primary keys."""
    try:
        return connections[using].ops.integer_field_range(model._meta.pk.get_internal_type())[1]
    except KeyError:
        # Backends without a range for this key type (e.g. UUID keys on PostgreSQL)
        # admit no integer chooser IDs, so previews skip such media instead of failing.
        return 0


@dataclass
class PreviewMedia:
    images: ImageById
    audios: AudioById
    videos: VideoById
    renditions: RenditionsForPosts

    @classmethod
    def from_post(cls, post: "Post") -> "PreviewMedia":
        from .models import Audio, Video

        using = _database_of(post)
        ids = _media_ids_by_kind(post, using, ("image", "gallery", "audio", "video"))
        draft_images = _DraftImages.load(ids, using)
        for image_id, missing in draft_images.missing.items():
            image = draft_images.images[image_id]
            if draft_renditions_are_queued(image):
                waiting = queue_draft_renditions(image, draft_images.types[image_id], using)
                image.cast_preview_url = _pending_url(image) if waiting else image.file.url + FAILED_MARKER
                continue
            # Keep obsolete cache rows. create_rendition uses get_or_create
            # without publishing to Wagtail's shared, alias-blind cache.
            pending = list(missing)
            with shared_original(image):
                for index, spec in enumerate(pending):
                    try:
                        rendition = image.create_rendition(missing[spec])
                    except SourceImageIOError:
                        # Keep cached variants and move on to the next image.
                        logger.warning(
                            "Preview cannot open the original of image %s; skipping missing renditions %s.",
                            image_id,
                            ", ".join(pending[index:]),
                        )
                        break
                    draft_images.renditions.setdefault(image_id, []).append(rendition)
        return cls(
            draft_images.images,
            Audio.objects.using(using).in_bulk(ids["audio"]),
            Video.objects.using(using).in_bulk(ids["video"]),
            draft_images.renditions,
        )


@dataclass
class _DraftImages:
    """The images in the body of a draft, with their current renditions and the filters that still lack one."""

    images: ImageById
    types: dict[int, set[ImageType]]
    renditions: RenditionsForPosts
    missing: dict[int, dict[str, Filter]]

    @classmethod
    def load(cls, ids: dict[str, set[int]], using: str) -> "_DraftImages":
        image_model = get_image_model()
        rendition_model = image_model.get_rendition_model()
        # Bind Wagtail's related rendition creation queryset to this database.
        # Preview reads and writes deliberately bypass its shared rendition cache.
        images = (
            image_model.objects.using(using)
            .prefetch_related(Prefetch("renditions", queryset=rendition_model.objects.using(using)))
            .in_bulk(ids["image"] | ids["gallery"])
        )
        kinds: tuple[tuple[str, ImageType], ...] = (("image", "regular"), ("gallery", "gallery"))
        images_with_type = [(image_type, images[pk]) for kind, image_type in kinds for pk in ids[kind] if pk in images]
        types: dict[int, set[ImageType]] = {}
        for image_type, image in images_with_type:
            types.setdefault(image.pk, set()).add(image_type)
        requested: dict[int, dict[str, Filter]] = {}
        for image_id, spec in get_all_filterstrings(images_with_type):
            image = images[image_id]
            # Wagtail 7.0 predates clean_filter_for_svg and uses the original filter.
            clean_filter = getattr(image, "clean_filter_for_svg", lambda value: value)
            image_filter = clean_filter(Filter(spec))
            requested.setdefault(image_id, {})[image_filter.spec] = image_filter

        renditions: RenditionsForPosts = {}
        for image_id, image in images.items():
            missing = requested.get(image_id, {})
            for rendition in image.renditions.all():
                spec = rendition.filter_spec
                image_filter = missing.get(spec) or Filter(spec)
                try:
                    focal_key = image_filter.get_cache_key(image)
                except InvalidFilterSpecError:
                    # A cached fallback may use an operation that is no longer registered.
                    continue
                if rendition.focal_point_key == focal_key:
                    renditions.setdefault(image_id, []).append(rendition)
                    missing.pop(spec, None)
        return cls(images, types, renditions, {pk: missing for pk, missing in requested.items() if missing})


def queue_draft_media(post: "Post") -> None:
    """Queue the renditions that a saved draft lacks, so that its preview finds them.

    Without a worker nothing happens here: the preview creates them. Saving never fails because of this.
    """
    try:
        using = _database_of(post)
        draft_images = _DraftImages.load(_media_ids_by_kind(post, using, ("image", "gallery")), using)
        for image_id in draft_images.missing:
            image = draft_images.images[image_id]
            if draft_renditions_are_queued(image):
                queue_draft_renditions(image, draft_images.types[image_id], using)
    except Exception:
        logger.exception("Could not queue the renditions of draft %s; its preview tries again.", post.pk)


def announce_pending_images(response: SimpleTemplateResponse) -> None:
    """Add the script that shows new renditions of a rendered preview and names images without any."""
    if not any(marker.encode() in response.content for marker in (PENDING_MARKER, FAILED_MARKER)):
        return
    script = format_html(
        '<script src="{}" data-cast-pending="{}" data-cast-failed="{}"'
        ' data-waiting="{}" data-gave-up="{}" data-broken="{}"></script>',
        versioned_static("cast/js/preview-pending-images.js"),
        PENDING_MARKER,
        FAILED_MARKER,
        _("Image sizes are still being created."),
        _("Some image sizes are still missing. Reload the preview later."),
        _("The marked images could not be scaled. Check whether their files can be opened."),
    ).encode()
    before, body_end, after = response.content.rpartition(b"</body>")
    response.content = before + script + body_end + after if body_end else after + script


def _pending_url(image: Any) -> str:
    """Return the largest preview Wagtail has made of the image, or a grey area, marked for the script."""
    stored = [rendition for rendition in image.renditions.all() if rendition.filter_spec.startswith("max-")]
    if stored:
        return max(stored, key=lambda rendition: rendition.width).url + PENDING_MARKER
    return "data:image/svg+xml," + quote(EMPTY_PICTURE.format(image.width, image.height)) + PENDING_MARKER


def _database_of(post: "Post") -> str:
    return post._state.db or router.db_for_read(type(post), instance=post)


def _media_ids_by_kind(post: "Post", using: str, kinds: Iterable[str]) -> dict[str, set[int]]:
    from .models import Audio, Video

    image_model = get_image_model()
    models_by_kind = {"image": image_model, "gallery": image_model, "audio": Audio, "video": Video}
    max_ids = {kind: _max_media_id(using, models_by_kind[kind]) for kind in kinds}
    ids: dict[str, set[int]] = {kind: set() for kind in max_ids}
    for section in post.body:
        for block in section.value:
            kind = block.block_type
            if kind not in ids:
                continue
            values = block.value.get("gallery", []) if kind == "gallery" else [block.value]
            for value in values:
                if kind == "gallery":
                    value, _caption = gallery_item_parts(value)
                if (pk := _media_id(value, max_id=max_ids[kind])) is not None:
                    ids[kind].add(pk)
    return ids
