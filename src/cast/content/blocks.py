"""Block converters shared by content transports."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import uuid4

from django.core.exceptions import ValidationError as DjangoValidationError
from wagtail.blocks import Block, RichTextBlock
from wagtail.rich_text import RichText

from cast.blocks import gallery_item_parts
from cast.post_body_blocks import configured_content_blocks, default_content_blocks

from .errors import ErrorCollector, flatten_django_validation_error
from .identities import unique_identities, valid_identity
from .media_refs import MediaResolution, get_choosable_audio, get_choosable_image, get_choosable_video
from .richtext import RichTextLeaf, map_rich_text_leaves, sanitize_block_value, write_preserves_rich_text

CUSTOM_AUTHOR_MAX_DEPTH = 32
CUSTOM_AUTHOR_MAX_NODES = 10000

_CUSTOM_BLOCK_CONVERSION_ERRORS = (TypeError, ValueError, KeyError, AttributeError, RecursionError)
_CUSTOM_BLOCK_READ_ERRORS = (DjangoValidationError, *_CUSTOM_BLOCK_CONVERSION_ERRORS)


@dataclass(frozen=True)
class ConversionContext:
    """State shared by one conversion.

    Writes require ``user`` only when resolving media references. On reads,
    ``user=None`` deliberately skips media visibility filtering.
    """

    section: str | None
    user: Any | None
    existing_section: list[dict] | None = None
    path_prefix: str | None = None
    media_resolution: MediaResolution | None = None
    existing_block: dict | None = None  # the uniquely identified block in this revision

    def __post_init__(self) -> None:
        if self.path_prefix is None:
            object.__setattr__(self, "path_prefix", self.section)


class Unsupported:
    """Sentinel type for stored values that cannot be represented to authors."""


UNSUPPORTED = Unsupported()


class BlockConverter(Protocol):
    """Convert one named block between author and StreamField representations.

    ``to_stream`` records only fatal errors. A conversion succeeds exactly
    when it adds no errors, so a successful prepared value may be ``None``.
    """

    @property
    def name(self) -> str: ...  # pragma: no cover

    @property
    def editable(self) -> bool: ...  # pragma: no cover

    def to_stream(
        self, value: Any, *, ctx: ConversionContext, path: str, errors: ErrorCollector
    ) -> Any | None: ...  # pragma: no cover

    def to_author(self, value: Any, *, ctx: ConversionContext) -> Any | Unsupported: ...  # pragma: no cover


def _unwrap_list_item_values(value: Any, *, unwrap: bool = True) -> Any:
    """Copy admitted JSON containers; refuse cycles and excessive nested work."""
    active: set[int] = set()
    remaining = CUSTOM_AUTHOR_MAX_NODES

    def visit(item: Any, depth: int) -> Any:
        nonlocal remaining
        remaining -= 1
        if depth > CUSTOM_AUTHOR_MAX_DEPTH or remaining < 0:
            raise ValueError("Custom block nesting/work limit exceeded.")
        if not isinstance(item, (list, tuple, dict)):
            return item
        if id(item) in active:
            raise ValueError("Cyclic custom block value.")
        if len(item) > remaining:
            raise ValueError("Custom block work limit exceeded.")
        active.add(id(item))
        try:
            if isinstance(item, (list, tuple)):
                wrapped = unwrap and all(
                    isinstance(child, dict) and child.get("type") == "item" and "value" in child for child in item
                )
                return [visit(child["value"] if wrapped else child, depth + 1) for child in item]
            return {key: visit(child, depth + 1) for key, child in item.items()}
        finally:
            active.remove(id(item))

    return visit(value, 0)


def _require_preserved_rich_text(block: RichTextLeaf, value: Any, path: str) -> Any:
    if isinstance(block, RichTextBlock) and not write_preserves_rich_text(block, value):
        raise ValueError(f"Rich text at {path} would lose content on write.")
    return value


def _custom_author_value(block: Block, value: Any) -> Any:
    python_value = map_rich_text_leaves(block, block.to_python(value), path="value", fn=_require_preserved_rich_text)
    cleaned = block.clean(python_value)
    if type(block).get_api_representation is not Block.get_api_representation:
        return _unwrap_list_item_values(block.get_api_representation(cleaned), unwrap=False)
    return _unwrap_list_item_values(block.get_prep_value(cleaned))


@dataclass(frozen=True)
class GenericBlockConverter:
    """Adapt a configured Wagtail block to the content conversion contract."""

    name: str
    block: Block
    editable: bool = True

    def to_stream(self, value: Any, *, ctx: ConversionContext, path: str, errors: ErrorCollector) -> Any | None:
        try:
            python_value = self.block.to_python(value)
            before = len(errors)
            python_value = sanitize_block_value(self.block, python_value, path=path, errors=errors)
            if len(errors) > before:
                return None
            cleaned = self.block.clean(python_value)
            return self.block.get_prep_value(cleaned)
        except DjangoValidationError as exc:
            errors.extend(flatten_django_validation_error(exc, path))
        except _CUSTOM_BLOCK_CONVERSION_ERRORS as exc:
            errors.add(path, "invalid", str(exc) or "Invalid custom block value.")
        return None

    def to_author(self, value: Any, *, ctx: ConversionContext) -> Any | Unsupported:
        try:
            return _custom_author_value(self.block, value)
        except _CUSTOM_BLOCK_READ_ERRORS:
            return UNSUPPORTED


def _paragraph_block() -> RichTextBlock:
    return dict(default_content_blocks())["paragraph"]


@dataclass(frozen=True)
class ParagraphConverter:
    name: str = "paragraph"
    editable: bool = True
    block: Block = field(default_factory=_paragraph_block)

    def to_stream(self, value: Any, *, ctx: ConversionContext, path: str, errors: ErrorCollector) -> Any | None:
        if not isinstance(value, str):
            errors.add(path, "invalid", "Expected a string value.")
            return None
        try:
            python_value = sanitize_block_value(self.block, self.block.to_python(value), path=path, errors=errors)
            if python_value is None:
                return None
            cleaned = self.block.clean(python_value)
        except DjangoValidationError as exc:
            message = "; ".join(exc.messages) or "Invalid rich text."
            errors.add(path, "invalid", message)
            return None
        return self.block.get_prep_value(cleaned)

    def to_author(self, value: Any, *, ctx: ConversionContext) -> Any | Unsupported:
        # Expose paragraphs that a write would reject or cut down as placeholders
        # that clients can send back to keep them unchanged.
        if is_placeholder_paragraph(value):
            return UNSUPPORTED
        return value


def is_placeholder_paragraph(value: Any) -> bool:
    """Return whether a stored paragraph is read as an ``unsupported`` placeholder."""
    # A write also rejects an empty paragraph as missing.
    return isinstance(value, str) and (
        not value.strip() or not write_preserves_rich_text(_paragraph_block(), RichText(value))
    )


@dataclass(frozen=True)
class EmbedConverter:
    name: str = "embed"
    editable: bool = False

    def to_stream(self, value: Any, *, ctx: ConversionContext, path: str, errors: ErrorCollector) -> None:
        errors.add(
            f"{path.rsplit('.', 1)[0]}.type",
            "unsupported_block_type",
            f"Block type {self.name!r} is not supported.",
        )

    def to_author(self, value: Any, *, ctx: ConversionContext) -> Unsupported:
        return UNSUPPORTED


@dataclass(frozen=True)
class CodeConverter:
    name: str = "code"
    editable: bool = True

    def to_stream(self, value: Any, *, ctx: ConversionContext, path: str, errors: ErrorCollector) -> Any | None:
        if not isinstance(value, dict):
            errors.add(path, "invalid", "Expected an object value.")
            return None
        invalid = False
        for key in ("language", "source"):
            if not isinstance(value.get(key), str) or not value.get(key):
                errors.add(f"{path}.{key}", "required", f"Code block '{key}' is required.")
                invalid = True
        if invalid:
            return None
        from ..blocks import code_block_source_too_long, code_block_source_too_long_message

        if code_block_source_too_long(value["source"]):
            errors.add(f"{path}.source", "too_long", code_block_source_too_long_message())
            return None
        return {"language": value["language"], "source": value["source"]}

    def to_author(self, value: Any, *, ctx: ConversionContext) -> Any | Unsupported:
        if isinstance(value, dict) and isinstance(value.get("language"), str) and isinstance(value.get("source"), str):
            return {"language": value["language"], "source": value["source"]}
        return UNSUPPORTED


@dataclass(frozen=True)
class MediaRefConverter:
    """Convert one permission-filtered media chooser reference."""

    name: str
    resolver: Callable[[Any, Any], Any | None]
    not_found_message: Callable[[Any], str]
    editable: bool = True

    def to_stream(self, value: Any, *, ctx: ConversionContext, path: str, errors: ErrorCollector) -> Any | None:
        object_id = value.get("id") if isinstance(value, dict) else None
        resolved = (
            ctx.media_resolution.resolve(self.name, object_id)
            if ctx.media_resolution is not None
            else self.resolver(object_id, ctx.user)
        )
        if resolved is None:
            errors.add(f"{path}.id", "not_found", self.not_found_message(object_id))
            return None
        return object_id

    def to_author(self, value: Any, *, ctx: ConversionContext) -> Any | Unsupported:
        if (
            ctx.user is not None
            and (
                ctx.media_resolution.resolve(self.name, value)
                if ctx.media_resolution is not None
                else self.resolver(value, ctx.user)
            )
            is None
        ):
            return UNSUPPORTED
        return {"id": value}


class ImageConverter(MediaRefConverter):
    def __init__(self) -> None:
        super().__init__(
            name="image",
            resolver=get_choosable_image,
            not_found_message=lambda object_id: f"Image {object_id} does not exist or is not accessible.",
        )


class AudioConverter(MediaRefConverter):
    def __init__(self) -> None:
        super().__init__(
            name="audio",
            resolver=get_choosable_audio,
            not_found_message=lambda object_id: "Referenced media is not available.",
        )


class VideoConverter(MediaRefConverter):
    def __init__(self) -> None:
        super().__init__(
            name="video",
            resolver=get_choosable_video,
            not_found_message=lambda object_id: "Referenced media is not available.",
        )


def _gallery_items(value: Any) -> list[Any]:
    items = value.get("gallery") if isinstance(value, dict) else None
    return items if isinstance(items, list) else []


@dataclass(frozen=True)
class GalleryConverter:
    name: str = "gallery"
    editable: bool = True

    def to_stream(self, value: Any, *, ctx: ConversionContext, path: str, errors: ErrorCollector) -> Any | None:
        if not isinstance(value, list) or not value:
            errors.add(path, "invalid", "Gallery value must be a non-empty list of image refs.")
            return None
        existing_value = (ctx.existing_block or {}).get("value")
        existing_ids = unique_identities(_gallery_items(existing_value))
        # The API does not expose the layout, so a stored one must survive the write.
        layout = existing_value.get("layout") if isinstance(existing_value, dict) else None
        used_ids: set[str] = set()
        items = []
        valid = True
        for index, ref in enumerate(value):
            image_id = ref.get("id") if isinstance(ref, dict) else None
            if (
                ctx.media_resolution.resolve("image", image_id)
                if ctx.media_resolution is not None
                else get_choosable_image(image_id, ctx.user)
            ) is None:
                errors.add(
                    f"{path}.{index}.id",
                    "not_found",
                    f"Image {image_id} does not exist or is not accessible.",
                )
                valid = False
                continue
            caption = ref.get("caption", "")
            if not isinstance(caption, str) or len(caption) > 250:
                errors.add(f"{path}.{index}.caption", "invalid", "Caption must be a string of at most 250 characters.")
                valid = False
                continue
            if "existing_item_id" in ref:
                identity = ref["existing_item_id"]
                if not valid_identity(identity) or existing_ids.get(identity) is None or identity in used_ids:
                    errors.add(
                        f"{path}.{index}.existing_item_id",
                        "invalid",
                        "Item identity must name one existing item in this gallery and revision, used only once.",
                    )
                    valid = False
                    continue
                used_ids.add(identity)
            else:
                identity = str(uuid4())
            items.append({"id": identity, "type": "item", "value": {"image": image_id, "caption": caption}})
        if not valid:
            return None
        return {"layout": layout or "default", "gallery": items}

    def to_author(self, value: Any, *, ctx: ConversionContext) -> Any | Unsupported:
        items = _gallery_items(value)
        if not items or not all(isinstance(item, dict) and "value" in item for item in items):
            return UNSUPPORTED
        unique_ids = unique_identities(items) if ctx.existing_block is not None else {}
        result = []
        for item in items:
            image_id, caption = gallery_item_parts(item)
            if not isinstance(caption, str) or len(caption) > 250:
                return UNSUPPORTED
            if (
                ctx.user is not None
                and (
                    ctx.media_resolution.resolve("image", image_id)
                    if ctx.media_resolution is not None
                    else get_choosable_image(image_id, ctx.user)
                )
                is None
            ):
                return UNSUPPORTED
            ref = {"id": image_id}
            if caption:
                ref["caption"] = caption
            identity = item.get("id")
            if valid_identity(identity) and unique_ids.get(identity) is not None:
                ref["existing_item_id"] = identity
            result.append(ref)
        return result


def content_converters(section: str | None) -> dict[str, BlockConverter]:
    """Return built-in and configured converters for ``section``."""
    converters: dict[str, BlockConverter] = {
        converter.name: converter
        for converter in (
            ParagraphConverter(),
            EmbedConverter(),
            CodeConverter(),
            ImageConverter(),
            AudioConverter(),
            VideoConverter(),
            GalleryConverter(),
        )
    }
    if section is not None:
        for name, block in configured_content_blocks(section):
            if name not in converters:
                converters[name] = GenericBlockConverter(name=name, block=block)
    return converters


SUPPORTED_BODY_BLOCKS = frozenset(name for name, converter in content_converters(None).items() if converter.editable)


def _custom_block_map(section: str | None) -> dict[str, Block]:
    return {
        name: converter.block
        for name, converter in content_converters(section).items()
        if isinstance(converter, GenericBlockConverter)
    }
