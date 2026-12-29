import hashlib
import logging
from abc import abstractmethod
from collections.abc import Iterable, Iterator
from copy import copy
from functools import cached_property
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, Union

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db.models import Model, QuerySet, prefetch_related_objects
from django.template.loader import TemplateDoesNotExist, get_template
from django.utils.html import escape
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from pygments import __version__ as pygments_version, highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import ClassNotFound, get_lexer_by_name
from wagtail.blocks import CharBlock, ChoiceBlock, ListBlock, StructBlock, StructBlockValidationError, TextBlock
from wagtail.blocks.list_block import ListValue
from wagtail.images.blocks import ChooserBlock, ImageChooserBlock
from wagtail.images.models import AbstractImage, AbstractRendition, Filter, Image

from . import appsettings as settings
from .gallery_tokens import MAX_GALLERY_IMAGES, sign_gallery_image_pks
from .models.repository import AudioById, ImageById, RenditionsForPosts, VideoById
from .renditions import (
    Height,
    ImageForSlot,
    ImageType,
    Rectangle,
    RenditionFilters,
    Width,
    get_rendition_or_none,
    get_stand_in,
    shared_original,
)

if TYPE_CHECKING:
    from .models import Audio, Video
    from .widgets import AdminAudioChooser, AdminVideoChooser


logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def _with_stored_src(slot_image: ImageForSlot) -> ImageForSlot:
    """Link a stored candidate if only some widths are stored, such as those another slot shares."""
    for image_format, srcset in slot_image.srcset.items():
        if srcset:
            slot_image.src.setdefault(image_format, srcset.split(" ", 1)[0])
    return slot_image


def get_srcset_images_for_slots(
    image: AbstractImage,
    image_type: ImageType,
    renditions: dict[str, AbstractRendition],
    *,
    rendition_filters: RenditionFilters | None = None,
    fill_missing_formats: bool = False,
) -> dict[Rectangle, ImageForSlot]:
    """Render the image slots, optionally reusing the policy used to select renditions.

    Format-only renditions and the original image always stand in when a slot has no
    fitting filter or no stored rendition. With ``fill_missing_formats`` they also fill
    single formats a fitting slot has no stored rendition for (used by the gallery modal).

    When nothing is stored at all, such as right after a publication or after the image file
    was replaced, the original stands in for every format, also for one that is not its own:
    browsers go by the content of an image, not by the ``type`` of its ``<source>``. For an
    original that pages must not show, such as HEIC, ``get_stand_in`` has a small one. If a
    slot has none of its own renditions, they are queued again in case their task was lost.
    In a preview, whose renditions a worker still creates, a light placeholder
    (``cast_preview_url``) stands in instead of the original.
    """
    from .rendition_tasks import queue_lost_renditions

    images_for_slots = {}
    if rendition_filters is None:
        rendition_filters = RenditionFilters.from_wagtail_image_with_type(image=image, image_type=image_type)
    # A rendition without a file has no address. It counts as not stored.
    renditions = {spec: rendition for spec, rendition in renditions.items() if getattr(rendition, "file", True)}
    rendition_filters.set_filter_to_url_via_wagtail_renditions(renditions)
    fallback_specs = rendition_filters.format_fallback_specs
    original_url: str | None = getattr(image, "cast_preview_url", None)
    original_width = image.width
    is_marked = original_url is not None
    renditions_lost = False
    for slot in rendition_filters.slots:
        try:
            slot_image = rendition_filters.get_image_for_slot(slot)
        except ValueError:
            slot_image = ImageForSlot(rendition_filters.get_fitting_size(slot), {}, {})
        else:
            if any(slot_image.srcset.values()) and not fill_missing_formats:
                images_for_slots[slot] = _with_stored_src(slot_image)
                continue

        nothing_stored = not any(slot_image.srcset.values()) and not any(
            spec in renditions for spec in fallback_specs.values()
        )
        renditions_lost = renditions_lost or rendition_filters.lacks_own_renditions(slot)
        for image_format in dict.fromkeys(rendition_filters.image_formats):
            if image_format in slot_image.src:
                continue
            if image_format == rendition_filters.original_format or nothing_stored:
                if original_url is None:
                    if rendition_filters.original_format is not None:
                        original_url = image.file.url
                    else:
                        original_url, original_width = get_stand_in(image, renditions.values())
                url, width = original_url, original_width
            elif (rendition := renditions.get(fallback_specs[image_format])) is not None:
                url = rendition_filters.filter_to_url[fallback_specs[image_format]]
                width = rendition.width or image.width
            else:
                continue
            slot_image.src[image_format] = url
            if not slot_image.srcset.get(image_format):
                slot_image.srcset[image_format] = f"{url} {width}w"
        images_for_slots[slot] = _with_stored_src(slot_image)
    if renditions_lost and not is_marked:
        queue_lost_renditions(image)
    return images_for_slots


def _resolve_image_for_search(value: AbstractImage | int | dict | None) -> AbstractImage | None:
    if isinstance(value, AbstractImage):
        return value
    if isinstance(value, dict):
        value = value.get("value")
        if isinstance(value, AbstractImage):
            return value
    if isinstance(value, int):
        return Image.objects.filter(pk=value).first()
    return None


class HasImagesAndRenditions(Protocol):
    image_by_id: ImageById
    renditions_for_posts: RenditionsForPosts


class EmptyImageRepository:
    """
    A repository that can be used if no repository was set.
    """

    def __init__(self) -> None:
        self.image_by_id: ImageById = {}
        self.audio_by_id: AudioById = {}
        self.video_by_id: VideoById = {}
        self.renditions_for_posts: RenditionsForPosts = {}


def get_repository(context: dict | None) -> Any:
    """
    Return the repository of the page being rendered, or an empty one.

    Only blogs and posts put a repository into their context. On every other page,
    such as ``HomePage`` or a page type of the site, the blocks find nothing in the
    empty repository and load their media from the database.
    """
    repository = context.get("repository") if context is not None else None
    return EmptyImageRepository() if repository is None else repository


def get_or_create_renditions(image: AbstractImage, image_type: ImageType) -> dict[str, AbstractRendition]:
    """Return the renditions of an image that no repository prepared, creating or ordering missing ones.

    After the first one that cannot be created, the page shows what is stored or the original:
    asking a silent storage for each of them would keep the visitor waiting.
    """
    from .image_conversion import order_renditions

    rendition_filters = RenditionFilters.from_wagtail_image_with_type(image=image, image_type=image_type)
    specs = rendition_filters.filter_strings
    stored = image.find_existing_renditions(*(Filter(spec) for spec in specs))
    renditions = {rendition_filter.spec: rendition for rendition_filter, rendition in stored.items()}
    if missing := [spec for spec in specs if spec not in renditions]:
        try:
            left_to_site = order_renditions(image, missing, is_for_page=True)
        except Exception:
            logger.exception("Could not order the renditions of image %s.", image.pk)
            left_to_site = set()
        missing = [spec for spec in missing if spec in left_to_site]
    with shared_original(image):
        for spec in missing:
            rendition = get_rendition_or_none(image, spec)
            if rendition is None:
                break
            renditions[spec] = rendition
    return renditions


class ChooserGetPrepValueMixin:
    """
    A mixin for the ChooserBlock that allows to set the value to an integer.
    Without this, the page detail api endpoint throws an error because it
    expects an instance or None, but already gets an integer.
    See: https://github.com/ephes/django-cast/issues/157
    """

    def get_prep_value(self, value: Model | int | None) -> int | None:
        if isinstance(value, int):
            return value
        return super().get_prep_value(value)  # type: ignore


class GalleryImageChooserBlock(ImageChooserBlock):
    """
    Fix for https://github.com/ephes/django-cast/issues/157
    """

    def get_prep_value(self, value: Model | dict | None) -> int | None:
        if isinstance(value, dict):
            return value["value"]
        return super().get_prep_value(value)

    def get_searchable_content(self, value: AbstractImage | int | dict | None) -> list[str]:
        image = _resolve_image_for_search(value)
        if not image:
            return []
        alt_text = image.default_alt_text
        if alt_text:
            return [alt_text]
        return []


class CastImageChooserBlock(ChooserGetPrepValueMixin, ImageChooserBlock):
    """
    Just add a thumbnail to the image because we then can use the thumbnail
    to get the srcset and sizes attributes in the template.
    """

    @staticmethod
    def get_image_and_renditions(
        image_id: int, context: dict | None
    ) -> tuple[AbstractImage, dict[str, AbstractRendition]]:
        repository: HasImagesAndRenditions = get_repository(context)
        try:
            image = repository.image_by_id[image_id]
            image_renditions = repository.renditions_for_posts.get(image.pk, [])
            fetched_renditions = {r.filter_spec: r for r in image_renditions}
        except KeyError:
            image = Image.objects.get(pk=image_id)
            prefetch_related_objects([image], "renditions")
            fetched_renditions = get_or_create_renditions(image, "regular")
        return image, fetched_renditions

    def render(self, value: AbstractImage | int | None, context: dict | None = None) -> str:
        # An empty image chooser slot arrives here as None - Wagtail's preview
        # calls defer_required_fields() on the form, which makes an unfilled
        # required chooser clean to None instead of raising. A stale pk from a
        # since-deleted image raises Image.DoesNotExist. Render nothing in both
        # cases: one broken slot must not take down the whole page.
        if value is None:
            return ""
        try:
            return super().render(value, context=context)
        except Image.DoesNotExist:
            logger.warning("Image block references missing image %r; rendering it as empty.", value)
            return ""

    def get_context(self, image_or_pk: int | Image, parent_context: dict | None = None) -> dict:
        if isinstance(image_or_pk, int):
            image_pk = image_or_pk
        else:
            # In the preview mode, the image is already an Image object.
            # Do not try to remove this, it's really needed.
            image_pk = image_or_pk.pk
        image, fetched_renditions = self.get_image_and_renditions(image_pk, parent_context)
        images_for_slots = get_srcset_images_for_slots(image, "regular", renditions=fetched_renditions)
        [image.regular] = images_for_slots.values()
        return super().get_context(image, parent_context=parent_context)

    def get_searchable_content(self, value: AbstractImage | int | dict | None) -> list[str]:
        image = _resolve_image_for_search(value)
        if not image:
            return []
        alt_text = image.default_alt_text
        if alt_text:
            return [alt_text]
        return []

    def bulk_to_python(self, items: _T) -> _T:
        """Overwrite this method to avoid database queries."""
        return items

    def extract_references(self, value: Any) -> Iterator[tuple[type[Model], str, str, str]]:
        yield self.model_class, str(value), "", ""


def add_image_thumbnails(images: list[AbstractImage], context: dict) -> None:
    """
    For each image in the queryset, add the thumbnail and modal image data to the image.
    """
    modal_slot, thumbnail_slot = (
        Rectangle(Width(w), Height(h)) for w, h in settings.CAST_GALLERY_IMAGE_SLOT_DIMENSIONS
    )
    repository: HasRenditionsForPosts | None = context.get("repository")
    if repository is None:
        prefetch_related_objects(images, "renditions")
    for image in images:
        if repository is None:
            fetched_renditions = get_or_create_renditions(image, "gallery")
        else:
            fetched_renditions = {r.filter_spec: r for r in repository.renditions_for_posts.get(image.pk, [])}
        images_for_slots = get_srcset_images_for_slots(image, "gallery", renditions=fetched_renditions)
        image.modal = images_for_slots[modal_slot]
        image.thumbnail = images_for_slots[thumbnail_slot]


def prepare_context_for_gallery(images: Iterable[AbstractImage], context: dict) -> dict:
    """
    Add the thumbnail and modal image data to each image of the gallery and then
    the images to the context.
    """
    # Drop empty slots - Wagtail may hand us None entries for unfilled or deleted image choosers
    images_list = [image for image in images if image is not None]
    gallery_token = sign_gallery_image_pks(image.pk for image in images_list)
    add_image_thumbnails(images_list, context=context)
    for index, image in enumerate(images_list):
        image.prev = f"gallery-{images_list[index - 1].pk}" if index > 0 else ""
        image.next = f"gallery-{images_list[index + 1].pk}" if index < len(images_list) - 1 else ""
    image_pks = [image.pk for image in images_list]
    context["image_pks"] = ",".join([str(pk) for pk in image_pks])
    context["gallery_token"] = gallery_token
    context["images"] = images_list
    context["gallery_entries"] = [{"image": image, "caption": ""} for image in images_list]
    return context


def get_block_template(default_template_name: str, context: dict | None, *, file_name: str) -> str:
    """
    Get the template name for the block from the default template name, the context and the
    local file name. This is needed to be able to overwrite the default template with a
    theme specific template controlled by "template_base_dir" in the context.
    """
    if context is None:
        return default_template_name

    template_base_dir = context.get("template_base_dir")
    if template_base_dir is None:
        return default_template_name

    template_from_theme = f"cast/{template_base_dir}/{file_name}"
    try:
        get_template(template_from_theme)
        return template_from_theme
    except TemplateDoesNotExist:
        return default_template_name


class HasRenditionsForPosts(Protocol):
    renditions_for_posts: RenditionsForPosts


class GalleryBlock(ListBlock):
    class Meta:
        max_num = MAX_GALLERY_IMAGES
        icon = "image"
        label = _("Gallery")
        template = "cast/gallery.html"

    def get_form_state(self, value: Any) -> Any:
        """
        Hide empty slots and unwrap raw list items. A ``HomePage`` body holds the
        images themselves; their items keep the ids, which editor comments refer to.
        """
        if isinstance(value, list):
            value = ListValue(self, values=value)
        if isinstance(value, ListValue):
            value = ListValue(
                self,
                bound_blocks=[
                    ListValue.ListChild(
                        self.child_block, item["value"] if isinstance(item, dict) else item, id=child.id
                    )
                    for child in value.bound_blocks
                    if (item := child.value)
                ],
            )
        return super().get_form_state(value)

    def get_prep_value(self, value: Any) -> Any:
        """
        Drop empty image chooser slots on save. Wagtail's preview defers required
        validation, so an unfilled chooser serializes as a null item; once stored,
        get_form_state() hides it from the editor and it can never be removed by
        hand while it keeps breaking every render of the page.
        """
        prepped = super().get_prep_value(value)
        return [
            item for item in prepped if item is not None and not (isinstance(item, dict) and item.get("value") is None)
        ]

    def get_template(self, images: QuerySet[AbstractImage] | None = None, context: dict | None = None) -> str:
        default_template_name = super().get_template(images, context)
        return get_block_template(default_template_name, context, file_name="gallery.html")

    def get_context(self, images: QuerySet[AbstractImage], parent_context: dict | None = None) -> dict:
        context = super().get_context(images, parent_context=parent_context)
        return prepare_context_for_gallery(images, context)


def gallery_item_parts(item: Any) -> tuple[Any, str]:
    """Return image and per-occurrence text from current or legacy gallery values."""
    if isinstance(item, dict) and "value" in item:
        item = item["value"]
    if isinstance(item, dict):
        return item.get("image"), item.get("caption", "")
    return item, ""


class GalleryItemBlock(StructBlock):
    def deconstruct(self) -> tuple[str, list[Any], dict[str, Any]]:
        _path, args, kwargs = super().deconstruct()
        return "cast.blocks.GalleryItemBlock", args, kwargs

    def deconstruct_with_lookup(self, lookup: Any) -> tuple[str, list[Any], dict[str, Any]]:
        _path, args, kwargs = super().deconstruct_with_lookup(lookup)
        return "cast.blocks.GalleryItemBlock", args, kwargs

    image = CastImageChooserBlock(label=_("Image"))
    caption = CharBlock(
        required=False,
        max_length=250,
        label=_("Caption"),
        help_text=_("Optional plain text, up to 250 characters. No formatting or links."),
    )

    @staticmethod
    def _normalized_data(value: Any) -> dict[str, Any]:
        image, caption = gallery_item_parts(value)
        return {"image": image, "caption": caption}

    def normalize(self, value: Any) -> Any:
        return super().normalize(self._normalized_data(value))

    def to_python(self, value: Any) -> Any:
        return super().to_python(self._normalized_data(value))

    def bulk_to_python(self, values: Any) -> Any:
        return super().bulk_to_python([self._normalized_data(value) for value in values])

    def get_prep_value(self, value: Any) -> Any:
        return super().get_prep_value(self._normalized_data(value))

    def get_form_state(self, value: Any) -> Any:
        return super().get_form_state(self._normalized_data(value))

    def get_api_representation(self, value: Any, context: Any = None) -> Any:
        return super().get_api_representation(self._normalized_data(value), context=context)

    def get_searchable_content(self, value: Any) -> list[str]:
        return super().get_searchable_content(self._normalized_data(value))


class CaptionedGalleryBlock(GalleryBlock):
    def _list_value(self, value: Any) -> ListValue:
        if isinstance(value, ListValue):
            return value
        return ListValue(
            self,
            bound_blocks=[
                ListValue.ListChild(self.child_block, item["value"], id=item.get("id"))
                if isinstance(item, dict) and "value" in item
                else ListValue.ListChild(self.child_block, item)
                for item in value
            ],
        )

    def normalize(self, value: Any) -> ListValue:
        value = self._list_value(value)
        for child in value.bound_blocks:
            child.value = self.child_block.normalize(child.value)
        return value

    def get_form_state(self, value: Any) -> Any:
        # The parent implements the legacy image-only workaround; struct entries
        # use ListBlock directly so both image and caption reach the editor.
        return ListBlock.get_form_state(self, self._list_value(value))

    def get_prep_value(self, value: Any) -> Any:
        return [item for item in super().get_prep_value(self._list_value(value)) if item["value"]["image"] is not None]


class GalleryBlockWithLayout(StructBlock):
    """
    A gallery block with a layout. The layout parameter controls
    which template is used to render the gallery.
    """

    gallery = CaptionedGalleryBlock(GalleryItemBlock(), label=_("Gallery"))
    layout = ChoiceBlock(
        label=_("Layout"),
        choices=[
            ("default", _("Web Component with Modal")),
            ("htmx", _("HTMX based layout")),
        ],
        default="default",
    )

    class Meta:
        icon = "image"
        label = _("Gallery with Layout")
        template = "cast/gallery.html"

    def extract_references(self, value: Any) -> list[tuple[type[Model], str, str, str]]:
        # We don't have the gallery id at this point and not overwriting
        # this method will return a concatenated string of all image items
        # which will lead to postgres complaining about the length of the
        # `wagtailcore_referenceindex.to_object_id` field.
        return []

    def get_template(self, value: dict[str, Any] | None = None, context: dict[str, Any] | None = None) -> str:
        default_template_name = super().get_template(value, context)
        layout = "default"
        if value is not None:
            if (layout_from_value := value.get("layout")) is not None:
                layout = layout_from_value
        if layout == "htmx":
            template_file_name = "gallery_htmx.html"
        else:
            template_file_name = "gallery.html"
        return get_block_template(default_template_name, context, file_name=template_file_name)

    @staticmethod
    def _resolve_gallery_images(values: dict[str, Any], cached_images: ImageById) -> dict[str, Any]:
        values = copy(values)
        parts = [gallery_item_parts(item) for item in values["gallery"]]
        image_ids = {image for image, _caption in parts if isinstance(image, int)}
        images_by_id = {pk: cached_images[pk] for pk in image_ids if pk in cached_images}
        if missing_ids := image_ids - images_by_id.keys():
            images_by_id.update(Image.objects.in_bulk(missing_ids))

        images = []
        for image, caption in parts:
            image = images_by_id.get(image) if isinstance(image, int) else image
            if image is not None:
                images.append({"image": image, "caption": caption} if caption else image)
        values["gallery"] = images
        return values

    def bulk_to_python(self, values: _T) -> _T:
        """Postpone the fetching of the database objects to the get_context method."""
        return values

    @staticmethod
    def bulk_to_python_from_database(values: dict[str, Any]) -> dict[str, Any]:
        return GalleryBlockWithLayout._resolve_gallery_images(values, {})

    def from_repository_to_python(
        self,
        repository: HasRenditionsForPosts,
        values: dict[str, Any],
    ) -> dict[str, Any]:
        # Standalone and styleguide galleries can supply only renditions.
        cached_images: ImageById = getattr(repository, "image_by_id", {})
        return self._resolve_gallery_images(values, cached_images)

    def get_context(self, value: dict[str, Any], parent_context: dict[str, Any] | None = None) -> dict[str, Any]:
        value = self.from_repository_to_python(get_repository(parent_context), value)
        context = super().get_context(value, parent_context=parent_context)
        entries = [gallery_item_parts(item) for item in value["gallery"]]
        context = prepare_context_for_gallery([image for image, _caption in entries], context)
        context["gallery_entries"] = [{"image": image, "caption": caption} for image, caption in entries]
        return context


class RepositoryChooserBlock(ChooserGetPrepValueMixin, ChooserBlock):
    def bulk_to_python(self, values: _T) -> _T:
        """
        Postpone the fetching of the database objects to the get_context method
        because the repository is not available in the bulk_to_python method.
        """
        return values

    def extract_references(self, value: Any) -> Iterator[tuple[type[Model], str, str, str]]:
        yield self.model_class, str(value), "", ""

    @abstractmethod
    def from_repository_to_python(self, repository: Any, value: int) -> Model:
        raise NotImplementedError

    def render(self, value: Any, context: Any = None) -> str:
        """Leave out an audio or a video that was deleted after the post was written."""
        media = self.from_repository_to_python(get_repository(context), value)
        return "" if media is None else super().render(media, context=context)

    def get_context(self, value: int, parent_context: Any = None) -> dict[str, Any]:
        resolved_value = self.from_repository_to_python(get_repository(parent_context), value)
        return super().get_context(resolved_value, parent_context=parent_context)


class HasVideos(Protocol):
    video_by_id: VideoById


class VideoChooserBlock(RepositoryChooserBlock):
    @cached_property
    def target_model(self) -> type["Video"]:
        from .models import Video

        return Video

    @cached_property
    def widget(self) -> "AdminVideoChooser":
        from .widgets import AdminVideoChooser

        return AdminVideoChooser()

    def get_form_state(self, value: Union["Video", int] | None) -> dict | None:
        return self.widget.get_value_data(value)

    def from_repository_to_python(self, repository: HasVideos, value: int) -> Model:
        if isinstance(value, self.target_model):
            # this happens in the edit / preview mode
            return value
        try:
            return repository.video_by_id[value]
        except KeyError:
            return super().to_python(value)


class HasAudios(Protocol):
    audio_by_id: AudioById


class AudioChooserBlock(RepositoryChooserBlock):
    def get_template(self, value: Any = None, context: dict[str, Any] | None = None) -> str:
        default_template_name = super().get_template(value, context)
        return get_block_template(default_template_name, context, file_name="audio.html")

    @cached_property
    def target_model(self) -> type["Audio"]:
        from .models import Audio

        return Audio

    @cached_property
    def widget(self) -> "AdminAudioChooser":
        from .widgets import AdminAudioChooser

        return AdminAudioChooser()

    def get_form_state(self, value: Union["Audio", int] | None) -> dict | None:
        return self.widget.get_value_data(value)

    def from_repository_to_python(self, repository: HasAudios, value: int) -> Model:
        if isinstance(value, self.target_model):
            # this happens in the edit / preview mode
            return value
        try:
            return repository.audio_by_id[value]
        except KeyError:
            return super().to_python(value)

    def get_prep_value(self, value: Model | int | None) -> int | None:
        """
        This is called with an int value when a page with audio is retrieved
        via the API like this: /api/wagtail/pages/67/
        """
        if isinstance(value, int):
            return value
        return super().get_prep_value(value)


CODE_BLOCK_CACHE_SECONDS = 7 * 24 * 60 * 60


def code_block_language_allowed(language: object) -> bool:
    """Return whether ``language`` is a configured, highlightable code-block alias."""
    if not isinstance(language, str):
        return False
    allowed = {alias.strip().lower() for alias in settings.CAST_CODE_BLOCK_LANGUAGES if isinstance(alias, str)}
    return language.strip().lower() in allowed


def code_block_source_too_long(source: object) -> bool:
    return isinstance(source, str) and len(source) > settings.CAST_CODE_BLOCK_MAX_SOURCE_LENGTH


def code_block_source_too_long_message() -> str:
    return str(
        _("Code blocks are limited to %(limit)s characters.") % {"limit": settings.CAST_CODE_BLOCK_MAX_SOURCE_LENGTH}
    )


def _plain_code_html(source: str) -> str:
    return f'<div class="highlight"><pre><span></span>{escape(source)}\n</pre></div>\n'


def render_code_block_html(language: object, source: object) -> str:
    """Return highlighted HTML for a code block without unbounded lexing work.

    Only allowlisted lexer aliases reach Pygments; other languages use the
    plain ``text`` lexer. Sources over ``CAST_CODE_BLOCK_MAX_SOURCE_LENGTH``
    (stored before the cap existed) are escaped without lexing. Highlighted
    output is cached by content hash so public renders and feeds do not lex
    the same source again.
    """
    source = source if isinstance(source, str) else ""
    if code_block_source_too_long(source):
        return _plain_code_html(source)
    alias = language.strip().lower() if isinstance(language, str) and code_block_language_allowed(language) else "text"
    digest = hashlib.sha256(f"{alias}\0{source}".encode()).hexdigest()
    cache_key = f"cast:code-block:{pygments_version}:{digest}"
    cache_available = True
    try:
        cached_html = cache.get(cache_key)
    except Exception:
        logger.warning("Could not read code highlighting cache", exc_info=True)
        cache_available = False
    else:
        if isinstance(cached_html, str):
            return cached_html

    try:
        lexer = get_lexer_by_name(alias, stripall=True)
    except ClassNotFound:
        lexer = get_lexer_by_name("text", stripall=True)
    highlighted = highlight(source, lexer, HtmlFormatter())
    if cache_available:
        try:
            cache.set(cache_key, highlighted, CODE_BLOCK_CACHE_SECONDS)
        except Exception:
            logger.warning("Could not write code highlighting cache", exc_info=True)
    return highlighted


class CodeBlock(StructBlock):
    language = CharBlock(label=_("Language"), help_text=_("The language of the code block"))
    source = TextBlock(label=_("Source"), rows=8, help_text=_("The source code of the block"))

    def clean(self, value: Any) -> Any:
        cleaned = super().clean(value)
        if code_block_source_too_long(cleaned.get("source")):
            raise StructBlockValidationError(
                block_errors={"source": ValidationError(code_block_source_too_long_message())}
            )
        # Pre-render on save so the first public render is a cache hit.
        render_code_block_html(cleaned.get("language"), cleaned.get("source"))
        return cleaned

    def render_basic(self, value: dict[str, str] | None, context: dict[str, Any] | None = None) -> str:
        if value is not None:
            return mark_safe(render_code_block_html(value.get("language"), value.get("source")))
        else:
            return ""
