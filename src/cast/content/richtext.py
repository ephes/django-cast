"""Sanitize rich text without depending on a transport framework."""

from __future__ import annotations

import json
import logging
import re
import traceback
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Literal, TypeAlias

from bs4 import BeautifulSoup, NavigableString, Tag  # a hard dependency of Wagtail
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from wagtail import blocks
from wagtail.admin.rich_text.converters.contentstate import ContentstateConverter
from wagtail.rich_text import RichText, features as feature_registry

from .errors import ErrorCollector

logger = logging.getLogger(__name__)
_RICH_TEXT_INPUT_ERRORS = (AssertionError, IndexError, KeyError, TypeError, ValueError, OverflowError)


def _log_conversion_failure(message: str, exc: Exception, *, path: str = "value") -> None:
    # No exception messages, chained exceptions, source lines or frame locals:
    # converters may include the entire unpublished source in any of these.
    frames = deque(
        (
            f"{frame.f_code.co_filename[-256:]}:{lineno} in {frame.f_code.co_name[:80]}"
            for frame, lineno in traceback.walk_tb(exc.__traceback__)
        ),
        maxlen=12,
    )
    logger.warning(
        "%s at %s (exception=%s; locations=%s)", message, path, type(exc).__name__[:80], " -> ".join(frames)
    )


class _InlineMediaError(Exception):
    """Inline media bypassed the structured media boundary."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


RichTextLeaf: TypeAlias = blocks.RichTextBlock | blocks.RawHTMLBlock
LeafFn = Callable[[RichTextLeaf, Any, str], Any]


@dataclass(frozen=True)
class NormalizedRichText:
    """Read-only normalization result for stored rich text."""

    source: str
    normalized: str | None
    classification: Literal["identical", "normalized", "rejected"]
    errors: dict[str, list[dict[str, str]]]


class _RichTextInput(HTMLParser):
    """Inspect input metadata; ContentState export remains the sanitizer."""

    def __init__(self) -> None:
        super().__init__()
        self.block_keys: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "embed":
            raise _InlineMediaError("inline_embed", "Use structured media blocks instead of inline embeds.")
        if tag == "img":
            # The converter would drop it without a trace.
            raise _InlineMediaError("inline_image", "Use structured image blocks instead of inline images.")
        key = dict(attrs).get("data-block-key")
        if key is not None:
            self.block_keys.add(key)


# Block boundaries; paragraphs, line breaks and wrappers may turn into each other.
_BOUNDARY_TAGS = frozenset(
    {"p", "div", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote"}
)
_TAG_ALIASES = {"strong": "b", "em": "i"}
_UNMARKED_TAGS = frozenset({"p", "div", "span", "br"})
# An adjacent ordered list restarts the numbering, so each one counts as an element.
_TEXT_TAGS = _BOUNDARY_TAGS - {"hr", "ol"} | {"span", "a", "b", "i", "code", "s", "sup", "sub"}
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_KEPT_ATTRIBUTES = ("id", "name", "start", "reversed", "value", "type")
_Mark: TypeAlias = tuple[str | None, ...]
_Marks: TypeAlias = frozenset[tuple[_Mark, int]]


class _RichTextContent(HTMLParser):
    """List what a reader would miss, as runs of text with the same formatting and links.

    Elements, anchors and list numbering are entries in the text, marked by a NUL.

    Whitespace, paragraph and line breaks, wrappers, other attributes and the
    nesting order of inline formatting are normalized away.
    """

    def __init__(self) -> None:
        super().__init__()
        self.runs: list[tuple[_Marks, list[str]]] = []
        self._open: list[tuple[str, _Mark]] = []
        self._marks: _Marks = frozenset()
        self._gap = ""

    def _add(self, item: str) -> None:
        text = self._gap + item if self.runs else item
        self._gap = ""
        if self.runs and self.runs[-1][0] == self._marks:
            self.runs[-1][1].append(text)
        else:
            self.runs.append((self._marks, [text]))

    def _update_marks(self) -> None:
        self._marks = frozenset(Counter(mark for _, mark in self._open if mark).items())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        name = _TAG_ALIASES.get(tag, tag)
        mark: _Mark = () if name in _UNMARKED_TAGS else (name,)
        if tag == "a":
            if "linktype" in attributes:
                mark = (name, attributes["linktype"], attributes.pop("id", None))
            else:
                mark = (name, attributes.get("href"))
        if tag in _BOUNDARY_TAGS:
            self._gap = "\n"
        for attribute in _KEPT_ATTRIBUTES:
            if attribute in attributes:
                self._add(f"\0{attribute}={attributes[attribute]}")
        if name not in _TEXT_TAGS:
            self._add(f"\0<{name}>")
        if tag == "hr":
            self._gap = "\n"
        if tag not in _VOID_TAGS:
            self._open.append((tag, mark))
            self._update_marks()

    def handle_endtag(self, tag: str) -> None:
        if tag in _BOUNDARY_TAGS:
            self._gap = "\n"
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                del self._open[index:]
                self._update_marks()
                break

    def handle_data(self, data: str) -> None:
        for part in re.findall(r"\s+|\S+", data):
            if part.isspace():
                self._gap = self._gap or " "
            else:
                self._add(part)


def _rich_text_content(source: str) -> list[tuple[_Marks, str]]:
    parser = _RichTextContent()
    parser.feed(source)
    parser.close()
    return [(marks, "".join(texts)) for marks, texts in parser.runs]


def write_preserves_rich_text(block: blocks.RichTextBlock, value: RichText) -> bool:
    """Return whether writing stored rich text back would keep its content.

    Reads must not offer other text as editable HTML: writes reject it or drop,
    for example, players, tables, anchors or the quote around a paragraph.
    """
    result = sanitize_rich_text(block, value, path="value", errors=ErrorCollector())
    if result is None:
        return False
    source = value.source or ""
    return result.source == source or _rich_text_content(result.source) == _rich_text_content(source)


# Wagtail's editor cannot hold these inside a quote, and ends the quote there.
_QUOTE_BREAKS = ("ul", "ol", "blockquote", "hr", "h1", "h2", "h3", "h4", "h5", "h6")


def fit_editor_structure(soup: BeautifulSoup) -> None:
    """Rewrite new HTML in place that Wagtail's editor cannot open or would tear apart.

    The editor holds a quote or list item as one line of text and moves its paragraphs
    behind it. Paragraphs in quotes and list items, as Markdown renderers write them, are
    therefore replaced by their text with an empty line between them. A quote is split
    around lists, headings, rules and other quotes in it, so that the text after them
    stays quoted and in its place. A list item outside a list is put into one.
    """
    for item in soup.find_all("li"):
        if item.parent is not None and item.parent.name not in ("ul", "ol"):
            item.wrap(soup.new_tag("ul"))

    for quote in reversed(soup.find_all("blockquote")):  # inner quotes first
        breaks = quote.find_all(_QUOTE_BREAKS, recursive=False)
        for child in breaks:
            before = soup.new_tag("blockquote")
            before.extend(list(child.previous_siblings)[::-1])
            if before.decode_contents().strip():
                quote.insert_before(before)
            quote.insert_before(child)
        if breaks and not quote.decode_contents().strip():
            quote.decompose()

    for paragraph in soup.select("blockquote p, li p"):
        for sibling in (paragraph.previous_sibling, paragraph.next_sibling):
            if isinstance(sibling, NavigableString) and not sibling.strip():
                sibling.extract()
        previous, following = paragraph.previous_sibling, paragraph.next_sibling
        # The editor joins the text of an item before and after a sublist.
        if previous is not None and not (isinstance(previous, Tag) and previous.name == "br"):
            paragraph.insert_before(soup.new_tag("br"), soup.new_tag("br"))
        if following is not None and not (
            isinstance(following, Tag) and following.name in ("ul", "ol", "blockquote", "pre", "br")
        ):
            paragraph.insert_after(soup.new_tag("br"), soup.new_tag("br"))
        paragraph.unwrap()

    # An editor without quotes ignores their tags in an item: keep the words apart.
    for quote in soup.select("li blockquote"):
        quote.insert_before("\n")


def _rich_text_features(block: blocks.RichTextBlock) -> list[str]:
    features = block.features
    if features is None:
        editor = getattr(settings, "WAGTAILADMIN_RICH_TEXT_EDITORS", {}).get(block.editor, {})
        features = (editor.get("OPTIONS") or {}).get("features")
    if features is None:
        features = feature_registry.get_default_features()
    # Rich-text embeds bypass the structured media blocks' permission/probe
    # checks; oEmbed conversion can also fetch remote providers at author time.
    return [feature for feature in features if feature not in {"image", "embed"}]


def sanitize_rich_text(
    block: blocks.RichTextBlock,
    value: RichText,
    *,
    path: str,
    errors: ErrorCollector,
) -> RichText | None:
    """Rebuild database HTML, returning ``None`` exactly when an error is added."""
    # Configuration failures are operator errors, not invalid author input.
    try:
        features = _rich_text_features(block)
        # The converter owns a mutable parser, so never cache/share it across requests.
        converter = ContentstateConverter(features)
    except Exception as exc:
        # Do not let custom blocks' conversion-error envelopes downgrade a
        # configuration TypeError/KeyError/etc. to a silent client error.
        raise ImproperlyConfigured("Unable to initialize editor API rich-text conversion.") from exc
    try:
        if not isinstance(value.source, str):
            raise TypeError("Expected a rich-text string.")
        if not (value.source or "").strip():
            return RichText("")
        incoming = _RichTextInput()
        incoming.feed(value.source)
        incoming.close()
        contentstate = json.loads(converter.from_database_format(value.source or ""))
        for item in contentstate["blocks"]:
            # Retain supplied keys (Wagtail comment anchors), but avoid adding
            # random keys to API-authored HTML. The exporter escapes retained keys.
            if item["key"] not in incoming.block_keys:
                item["key"] = None
        html = converter.to_database_format(json.dumps(contentstate))
    except _InlineMediaError as exc:
        errors.add(path, exc.code, exc.message)
        return None
    except _RICH_TEXT_INPUT_ERRORS as exc:
        # The parser assumes editor-generated HTML and can raise assertions,
        # indexing errors, or link-conversion errors for malformed API input.
        # Preserve an operator-visible trace, including failures in custom rules.
        _log_conversion_failure("Rejected editor API rich text", exc, path=path)
        errors.add(path, "invalid", "Invalid rich text.")
        return None
    return RichText(html)


def map_rich_text_leaves(block: blocks.Block, value: Any, *, path: str, fn: LeafFn) -> Any:
    """Map leaves in place, retaining IDs; callback failures leave prior mutations."""
    if isinstance(block, (blocks.RichTextBlock, blocks.RawHTMLBlock)):
        return fn(block, value, path)
    if isinstance(block, blocks.StructBlock):
        for name, child in block.child_blocks.items():
            value[name] = map_rich_text_leaves(child, value[name], path=f"{path}.{name}", fn=fn)
    elif isinstance(block, blocks.ListBlock):
        for index, child in enumerate(value.bound_blocks):
            child.value = map_rich_text_leaves(block.child_block, child.value, path=f"{path}.{index}", fn=fn)
    elif isinstance(block, blocks.StreamBlock):
        for index, child in enumerate(value):
            child.value = map_rich_text_leaves(child.block, child.value, path=f"{path}.{index}.value", fn=fn)
    return value


def sanitize_block_value(block: blocks.Block, value: Any, *, path: str, errors: ErrorCollector) -> Any:
    """Sanitize native values in place, retaining IDs and visiting every leaf.

    Rejected leaves become ``None`` in the returned, possibly partially
    mutated value. Callers must treat any new collector error as failure and
    must not validate or persist that returned container.
    """

    def sanitize_leaf(block: RichTextLeaf, value: Any, path: str) -> Any:
        if isinstance(block, blocks.RawHTMLBlock):
            errors.add(path, "invalid", "Raw HTML blocks are not accepted by the editor API.")
            return None
        before = len(errors)
        result = sanitize_rich_text(block, value, path=path, errors=errors)
        if result is None and len(errors) == before:
            raise RuntimeError("Rich-text sanitization returned no value without recording an error.")
        return result

    return map_rich_text_leaves(block, value, path=path, fn=sanitize_leaf)


def normalize_rich_text(block: blocks.RichTextBlock, source: str) -> NormalizedRichText:
    """Classify stored rich text without persisting changes or requiring a user."""
    errors = ErrorCollector()
    try:
        result = sanitize_rich_text(block, RichText(source), path="value", errors=errors)
    except Exception as exc:
        _log_conversion_failure("Unable to normalize stored rich text.", exc)
        errors.add("value", "normalization_failed", "Rich-text normalization failed.")
        result = None
    if result is None and not errors:
        logger.error("Rich-text normalization returned no value without recording an error.")
        errors.add("value", "normalization_failed", "Rich-text normalization failed.")
    if errors or result is None:
        return NormalizedRichText(source, None, "rejected", errors.error_map)
    classification: Literal["identical", "normalized"] = "identical" if result.source == source else "normalized"
    return NormalizedRichText(source, result.source, classification, errors.error_map)
