import logging
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal, NewType, cast, get_args
from urllib.parse import quote

from django.core.cache import cache
from django.utils.functional import SimpleLazyObject
from wagtail.images.models import AbstractImage, AbstractRendition

from . import appsettings

logger = logging.getLogger(__name__)

Width = NewType("Width", int)
Height = NewType("Height", int)

_RETRY_SECONDS = 10 * 60
# The cover in the players and in lists. Every current browser shows WebP.
PODLOVE_POSTER_RENDITION_SPEC = "max-512x512|format-webp"
# As large as the image, so that nothing moves when the image takes its place.
EMPTY_PICTURE = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="{}" height="{}">'
    '<rect width="100%" height="100%" fill="#888" fill-opacity=".25"/></svg>'
)


def get_rendition_or_none(image: AbstractImage, filter_spec: str) -> AbstractRendition | None:
    """Return the rendition for a page that works without it, ``None`` if it has no file or cannot be created.

    A failure is logged and remembered for a while, so that not every view tries it again. If the
    conversion service creates it, it is ordered and there is none until then.
    """
    from .image_conversion import get_or_order_rendition, is_left_to_service

    digest = sha256(f"{image.file.name}:{filter_spec}".encode()).hexdigest()
    failed = f"cast:rendition-failed:{image.pk}:{digest}"
    if cache.get(failed):
        return None
    try:
        if is_left_to_service(image, filter_spec):
            return get_or_order_rendition(image, filter_spec)
        rendition = image.get_rendition(filter_spec)
        if not rendition.file:
            raise FileNotFoundError("The stored rendition names no file.")
        return rendition
    except Exception:  # A broken original raises many errors, and every storage has errors of its own.
        logger.warning("Could not create the rendition %s of image %s", filter_spec, image.pk, exc_info=True)
        cache.set(failed, True, _RETRY_SECONDS)
        return None


def browsers_can_show(file_name: str) -> bool:
    """Tell by the name whether every current browser shows this original. HEIC and TIFF only work in Safari."""
    return get_image_format_by_name(file_name) is not None or file_name.lower().endswith(".gif")


def is_left_to_worker(file_name: str) -> bool:
    """Tell by the name whether a page can wait for the renditions of this original.

    Phones make HEIC photos, often many at once. Rarer formats, such as GIF, get their renditions at once.
    """
    return get_image_format_by_name(file_name) is not None or file_name.lower().endswith((".heic", ".heif"))


def _get_largest_preview(renditions: Iterable[AbstractRendition]) -> AbstractRendition | None:
    stored = [rendition for rendition in renditions if rendition.filter_spec.startswith("max-") and rendition.file]
    return max(stored, key=lambda rendition: rendition.width, default=None)


def get_address_while_waiting(image: AbstractImage) -> str:
    """Return what visitors get as long as the conversion service has not created what a page shows.

    That is the original if every browser shows it, else a preview, and "" if there is none or nothing is ordered.
    """
    from .image_conversion import is_waiting

    if not is_waiting(image):
        return ""
    if browsers_can_show(image.file.name):
        return image.file.url
    preview = _get_largest_preview(image.renditions.all())
    return preview.url if preview else ""


def get_stand_in(image: AbstractImage, renditions: Iterable[AbstractRendition]) -> tuple[str, int]:
    """Return address and width of what a page shows in place of an original it must not show.

    That is the largest preview Wagtail has made of the image for its admin, or a grey area.
    """
    largest = _get_largest_preview(renditions)
    if largest is not None:
        return largest.url, largest.width
    return "data:image/svg+xml," + quote(EMPTY_PICTURE.format(image.width, image.height)), image.width


def get_cover_image_url(image: AbstractImage | None, *, for_feed: bool = False) -> str:
    """Return the address of a cover in the size of lists and players, "" if there is none that can be read.

    Feeds list hundreds of posts, so they name the original as long as every browser shows it.
    """
    if image is None:
        return ""
    if image.file.name.lower().endswith(".svg") or (for_feed and browsers_can_show(image.file.name)):
        return image.file.url
    rendition = get_rendition_or_none(image, PODLOVE_POSTER_RENDITION_SPEC)
    return rendition.url if rendition else get_address_while_waiting(image)


@dataclass
class Rectangle:
    """
    Just a simple class to hold width and height. It is hashable to be used as a key
    when getting all renditions for a slot represented by a rectangle.
    """

    width: Width
    height: Height

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Rectangle):
            raise ValueError(f"Can't compare RectDimension with {type(other)}")
        return (self.width, self.height) == (other.width, other.height)

    def __hash__(self) -> int:
        return hash((self.width, self.height))


def calculate_fitting_width(image: Rectangle, slot: Rectangle) -> Width:
    """
    Calculate the width of an image that fits into a rectangular slot.

    Returns the width the image needs to be scaled to in order to fit into the rect.
    """

    # Calculate aspect ratios
    image_aspect_ratio = image.width / image.height
    rect_aspect_ratio = slot.width / slot.height

    # Determine if the image needs to be scaled based on width or height
    if image_aspect_ratio > rect_aspect_ratio:
        # Scale based on width
        fitting_width = slot.width
    else:
        # Scale based on height (maintain aspect ratio)
        fitting_width = Width(round(slot.height * image_aspect_ratio))

    return fitting_width


ImageType = Literal["regular", "gallery"]
ImageFormat = Literal["jpeg", "avif", "webp", "png", "svg"]
SUPPORTED_IMAGE_FORMATS = set(get_args(ImageFormat))
ImageFormats = Iterable[ImageFormat]


def _build_image_type_to_slots() -> dict[ImageType, list[Rectangle]]:
    return {
        "regular": [Rectangle(Width(w), Height(h)) for w, h in appsettings.CAST_REGULAR_IMAGE_SLOT_DIMENSIONS],
        "gallery": [Rectangle(Width(w), Height(h)) for w, h in appsettings.CAST_GALLERY_IMAGE_SLOT_DIMENSIONS],
    }


class _ImageTypeToSlots(Mapping[ImageType, list[Rectangle]]):
    def __getitem__(self, key: ImageType) -> list[Rectangle]:
        return _build_image_type_to_slots()[key]

    def __iter__(self) -> Iterator[ImageType]:
        return iter(_build_image_type_to_slots())

    def __len__(self) -> int:
        return len(_build_image_type_to_slots())


class _DefaultImageFormats:
    @staticmethod
    def _get() -> list[ImageFormat]:
        return cast(list[ImageFormat], appsettings.CAST_IMAGE_FORMATS)

    def __getitem__(self, index: int | slice) -> ImageFormat | list[ImageFormat]:
        return self._get()[index]

    def __len__(self) -> int:
        return len(self._get())

    def __iter__(self) -> Iterator[ImageFormat]:
        return iter(self._get())


IMAGE_TYPE_TO_SLOTS: Mapping[ImageType, list[Rectangle]] = _ImageTypeToSlots()
DEFAULT_IMAGE_FORMATS: ImageFormats = _DefaultImageFormats()


def get_srgb_counterpart_filter_spec(filter_spec: str) -> str | None:
    """Return the matching filter spec on the other side of the thumbnail sRGB policy."""
    filter_parts = filter_spec.split("|")
    if "srgb" in filter_parts:
        filter_parts.remove("srgb")
        return "|".join(filter_parts)
    if filter_parts[0].startswith("width-"):
        return "|".join([filter_parts[0], "srgb", *filter_parts[1:]])
    if filter_parts[0].startswith("format-"):
        return "|".join(["srgb", *filter_parts])
    return None


@dataclass
class RenditionFilter:
    """
    A rendition filter for an image that fits into a slot.
    """

    width: Width  # filter selection width
    slot: Rectangle  # slot the image needs to fit into
    format: ImageFormat  # desired image format
    normalize_to_srgb: bool = False  # whether to compact profiled raster renditions to sRGB

    def get_wagtail_filter_str(self, original_format: ImageFormat | None) -> str:
        """Return the filter string in wagtail format."""
        filter_parts = [f"width-{self.width}"]
        if self.normalize_to_srgb:
            filter_parts.append("srgb")
        if self.format != original_format:
            filter_parts.append(f"format-{self.format}")
        return "|".join(filter_parts)


@dataclass
class FormatRenditionFilter(RenditionFilter):
    """
    A rendition filter for format conversion only.
    """

    def get_wagtail_filter_str(self, _original_format: ImageFormat | None) -> str:
        filter_parts = []
        if self.normalize_to_srgb:
            filter_parts.append("srgb")
        filter_parts.append(f"format-{self.format}")
        return "|".join(filter_parts)


def get_rendition_filters_for_image_and_slot(
    image: Rectangle,  # dimensions of the original image
    slot: Rectangle,  # slot the image needs to fit into
    image_format: ImageFormat,  # desired image format
    max_scale_factor: int = 3,  # don't scale up renditions more than this
    normalize_to_srgb: bool = False,  # compact profiled raster renditions to sRGB
) -> list[RenditionFilter]:
    """
    Get a list of rendition filters for an image that has to fit into a slot.
    Don't scale up renditions more than max_scale_factor. If the rendition_width
    is nearly as big as the image_width, don't create an additional rendition filter.
    """
    filters = []
    fitting_width = calculate_fitting_width(image, slot)
    for pixel_density in range(1, max_scale_factor + 1):
        rendition_width = Width(fitting_width * pixel_density)
        if rendition_width > image.width * 0.8:
            # already big enough
            continue
        filters.append(
            RenditionFilter(width=rendition_width, slot=slot, format=image_format, normalize_to_srgb=normalize_to_srgb)
        )
    return filters


def get_image_format_by_name(file_name: str) -> ImageFormat | None:
    """Guess the image format from the file name, or return ``None`` for one we cannot serve (such as GIF)."""
    suffix_to_format: dict[str, ImageFormat] = {
        "jpg": "jpeg",
    }
    suffix = Path(file_name).suffix.lower().strip().lstrip(".")
    suffix = suffix_to_format.get(suffix, suffix)
    if suffix not in SUPPORTED_IMAGE_FORMATS:
        return None
    return cast(ImageFormat, suffix)


class ImageForSlot:
    """
    Image fitting into a slot. It has a src and a srcset for all image formats.
    Its purpose is to be used in a <picture> or <img> tag in a django template.
    It is potentially a lot smaller than the slot.

    For example if there's a slot of 120x80 and an image of 4000x6000, the image
    for the slot is 53x80. The srcset contains renditions of 53, 106 and 159 pixels.
    """

    def __init__(
        self,
        image: Rectangle,
        src: dict[ImageFormat, str],
        srcset: dict[ImageFormat, str],
    ) -> None:
        self.width = image.width
        self.height = image.height
        self.sizes = f"{self.width}px"
        self.src = src
        self.srcset = srcset


Filters = dict[Rectangle, dict[ImageFormat, list[RenditionFilter]]]


class RenditionFilters:
    def __init__(
        self,
        *,
        image: Rectangle,
        original_format: ImageFormat | None,
        slots: list[Rectangle],
        image_formats: ImageFormats,
        normalize_to_srgb_slots: Iterable[Rectangle] = (),
        srgb_counterpart_fallback_slots: Iterable[Rectangle] = (),
    ) -> None:
        super().__init__()
        self.image = image
        self.original_format = original_format
        self.image_formats = image_formats
        self.slots = slots
        self.normalize_to_srgb_slots = set(normalize_to_srgb_slots)
        self.srgb_counterpart_fallback_slots = set(srgb_counterpart_fallback_slots)
        self.slot_to_fitting_width: dict[Rectangle, Width] = {}
        for slot in slots:
            self.slot_to_fitting_width[slot] = Width(calculate_fitting_width(image, slot))
        self.filters = self.build_filters()
        self.filter_to_url: dict[str, str] = {}
        self._filter_to_width: dict[str, int] = {}
        self._filter_to_ratio: dict[str, float] = {}

    @classmethod
    def from_wagtail_image(
        cls,
        image: AbstractImage,
        slots: list[Rectangle],
        image_formats: ImageFormats,
        normalize_to_srgb_slots: Iterable[Rectangle] = (),
        srgb_counterpart_fallback_slots: Iterable[Rectangle] = (),
    ) -> "RenditionFilters":
        original_format = get_image_format_by_name(image.file.name)
        image = Rectangle(Width(image.width), Height(image.height))
        return cls(
            image=image,
            original_format=original_format,
            slots=slots,
            image_formats=image_formats,
            normalize_to_srgb_slots=normalize_to_srgb_slots,
            srgb_counterpart_fallback_slots=srgb_counterpart_fallback_slots,
        )

    @classmethod
    def from_wagtail_image_with_type(cls, image: AbstractImage, image_type: ImageType) -> "RenditionFilters":
        slots = IMAGE_TYPE_TO_SLOTS[image_type]
        srgb_counterpart_fallback_slots = slots[1:2] if image_type == "gallery" else []
        normalize_to_srgb_slots = []
        if image_type == "gallery" and appsettings.CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB:
            normalize_to_srgb_slots = srgb_counterpart_fallback_slots
        return cls.from_wagtail_image(
            image,
            slots=slots,
            image_formats=list(DEFAULT_IMAGE_FORMATS),
            normalize_to_srgb_slots=normalize_to_srgb_slots,
            srgb_counterpart_fallback_slots=srgb_counterpart_fallback_slots,
        )

    def set_filter_to_url_via_wagtail_renditions(self, renditions: dict[str, AbstractRendition]) -> None:
        self.filter_to_url = {spec: rendition.url for spec, rendition in renditions.items()}
        self._filter_to_width = {
            spec: width for spec, rendition in renditions.items() if (width := getattr(rendition, "width", None))
        }
        self._filter_to_ratio = {
            spec: rendition.height / width
            for spec, rendition in renditions.items()
            if (width := getattr(rendition, "width", None)) and getattr(rendition, "height", None)
        }

    def build_filters(self) -> Filters:
        """
        Build all filters for all slots and image formats.
        """
        slots, image = self.slots, self.image
        image_formats, original_format = self.image_formats, self.original_format
        filters: Filters = {slot: {} for slot in slots}
        for slot in slots:
            for image_format in image_formats:
                normalize_to_srgb = slot in self.normalize_to_srgb_slots
                filters[slot][image_format] = format_filters = get_rendition_filters_for_image_and_slot(
                    image, slot, image_format, normalize_to_srgb=normalize_to_srgb
                )
                if len(format_filters) == 0 and image_format != original_format:
                    # if no filters found for the image format and the image format is not the original format
                    # add a format filter to convert the image to the desired format. This happens if the image
                    # is too small to be scaled to the slot.
                    fitting_width = self.slot_to_fitting_width[slot]
                    format_filters.append(
                        FormatRenditionFilter(
                            slot=slot,
                            width=fitting_width,
                            format=image_format,
                            normalize_to_srgb=normalize_to_srgb,
                        )
                    )
        return filters

    def get_filter_by_slot_format_and_fitting_width(
        self, slot: Rectangle, image_format: ImageFormat, fitting_width: Width
    ) -> RenditionFilter:
        """
        Get a rendition filter by format and width. Raise ValueError if no filter found
        or more than one filter found.
        """
        filters = [f for f in self.filters[slot][image_format] if f.width == fitting_width]
        if len(filters) == 0:
            raise ValueError(f"No filter found for format {image_format} and width {fitting_width}")
        if len(filters) > 1:
            raise ValueError(f"More than one filter found for format {image_format} and width {fitting_width}")
        return filters[0]

    @staticmethod
    def get_all_filters(filters: dict[Rectangle, dict[ImageFormat, list[RenditionFilter]]]) -> list[RenditionFilter]:
        """
        Return a flat list of all filters.
        """
        all_filters = []
        for slot_filters in filters.values():
            for format_filters in slot_filters.values():
                all_filters.extend(format_filters)
        return all_filters

    @property
    def all_filters(self) -> list[RenditionFilter]:
        return self.get_all_filters(self.filters)

    def get_filter_strings(self, original_format: ImageFormat | None) -> list[str]:
        """
        Return a list of filter strings in wagtail format.
        """
        return [f.get_wagtail_filter_str(original_format) for f in self.all_filters]

    @property
    def filter_strings(self) -> list[str]:
        """
        Return a list of filter strings in wagtail format.
        """
        return self.get_filter_strings(self.original_format)

    @property
    def format_fallback_specs(self) -> dict[ImageFormat, str]:
        """Return the format-only specs eligible when a slot rendition is missing."""
        return {fmt: f"format-{fmt}" for fmt in self.image_formats if fmt != self.original_format}

    def get_src_for_slot(self, slot: Rectangle) -> dict[ImageFormat, str]:
        src = {}
        fitting_width = self.slot_to_fitting_width[slot]
        for image_format in self.image_formats:
            format_filter = self.get_filter_by_slot_format_and_fitting_width(slot, image_format, fitting_width)
            url = self.get_url_for_filter(
                format_filter, allow_srgb_counterpart=slot in self.srgb_counterpart_fallback_slots
            )
            if url is not None:
                src[image_format] = url
        return src

    def get_url_for_filter(self, rendition_filter: RenditionFilter, *, allow_srgb_counterpart: bool) -> str | None:
        """Return a rendition URL, optionally falling back across the thumbnail sRGB policy boundary."""
        spec = self._available_filter_spec(rendition_filter, allow_srgb_counterpart=allow_srgb_counterpart)
        return self.filter_to_url.get(spec)

    def _available_filter_spec(self, rendition_filter: RenditionFilter, *, allow_srgb_counterpart: bool) -> str:
        filter_spec = rendition_filter.get_wagtail_filter_str(self.original_format)
        if filter_spec in self.filter_to_url or not allow_srgb_counterpart:
            return filter_spec
        counterpart_filter_spec = get_srgb_counterpart_filter_spec(filter_spec)
        assert counterpart_filter_spec is not None
        return counterpart_filter_spec

    def get_srcset_for_slot(self, slot: Rectangle) -> dict[ImageFormat, str]:
        srcset = {}
        filters_for_slot = self.filters[slot]
        for image_format in self.image_formats:
            filters_for_format = filters_for_slot[image_format]
            srcset_parts = []
            for rendition_filter in filters_for_format:
                spec = self._available_filter_spec(
                    rendition_filter,
                    allow_srgb_counterpart=slot in self.srgb_counterpart_fallback_slots,
                )
                if (url := self.filter_to_url.get(spec)) is not None:
                    fallback_width = (
                        self.image.width
                        if isinstance(rendition_filter, FormatRenditionFilter)
                        else rendition_filter.width
                    )
                    width = self._filter_to_width.get(spec, fallback_width)
                    srcset_parts.append(f"{url} {width}w")
            srcset[image_format] = ", ".join(srcset_parts)
        return srcset

    def lacks_own_renditions(self, slot: Rectangle) -> bool:
        """Tell whether a slot needs renditions and has none of them; format fallbacks do not count."""
        slot_filters = [rendition_filter for filters in self.filters[slot].values() for rendition_filter in filters]
        allowed = slot in self.srgb_counterpart_fallback_slots
        return bool(slot_filters) and not any(
            self.get_url_for_filter(rendition_filter, allow_srgb_counterpart=allowed)
            for rendition_filter in slot_filters
        )

    def get_fitting_size(self, slot: Rectangle) -> Rectangle:
        """Return the size of the image in the slot, so that nothing moves when the image is loaded.

        A stored rendition knows the shape best: Wagtail turns photos by their EXIF orientation,
        but the size of the image itself is the one before turning.
        """
        width = self.slot_to_fitting_width[slot]
        specs = [
            self._available_filter_spec(
                rendition_filter, allow_srgb_counterpart=slot in self.srgb_counterpart_fallback_slots
            )
            for filters in self.filters[slot].values()
            for rendition_filter in filters
        ]
        specs.extend(self.format_fallback_specs.values())
        ratios = (self._filter_to_ratio[spec] for spec in specs if spec in self._filter_to_ratio)
        ratio = next(ratios, self.image.height / self.image.width)
        return Rectangle(width, Height(max(1, round(width * ratio))))

    def get_image_for_slot(self, slot: Rectangle) -> ImageForSlot:
        src = self.get_src_for_slot(slot)
        srcset = self.get_srcset_for_slot(slot)
        return ImageForSlot(image=self.get_fitting_size(slot), src=src, srcset=srcset)


@contextmanager
def shared_original(image: AbstractImage) -> Iterator[None]:
    """Open the original at most once for all renditions generated in this block.

    Wagtail opens a closed original again for every rendition, which downloads
    it again from remote storage, but reuses ``image.file`` while that is open.
    Nothing is opened before the first rendition needs it. The encoded original
    is held until the block ends, so use one block per image. Writers enter it
    inside their transaction, so an error on closing still rolls back.
    """
    field_file = image.file
    if not field_file.closed:
        yield
        return
    with ExitStack() as stack:
        field_file.file = SimpleLazyObject(lambda: stack.enter_context(field_file.storage.open(field_file.name, "rb")))
        try:
            yield
        finally:
            field_file.file = None
