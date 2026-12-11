"""Plain-text teaser of a post, shared by newsletter mails and social meta tags."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING

from django.utils.text import Truncator

if TYPE_CHECKING:
    from cast.models import Post

TEASER_WORDS = 60
_BLOCK_TAGS = frozenset(
    "address article aside blockquote br caption dd details div dl dt fieldset figcaption figure footer form "
    "h1 h2 h3 h4 h5 h6 header hgroup hr li main menu nav ol p pre search section summary table td th tr ul".split()
)
# The guard Django's strip_tags applies against CVE-2025-32873: long runs of unclosed tags make
# HTMLParser quadratic, so such markup is not parsed at all.
_LONG_OPEN_TAG = re.compile(r"<[a-zA-Z][^>]{1000,}")
_MAX_OPEN_TAGS = 50


def _suspicious(markup: str) -> bool:
    return any(match.group().count("<") >= _MAX_OPEN_TAGS for match in _LONG_OPEN_TAG.finditer(markup))


class _TeaserText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.hidden = True
        elif tag in _BLOCK_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.hidden = False
        elif tag in _BLOCK_TAGS:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def post_teaser(post: Post) -> str:
    """Plain-text summary: the search description, else the start of the overview text."""
    if description := (post.search_description or "").strip():
        return description
    paragraphs = []
    for section in post.body:
        if section.block_type != "overview":
            continue
        for block in section.value:
            if block.block_type == "paragraph":
                markup = str(block.value)
                if _suspicious(markup):
                    continue
                parser = _TeaserText()
                parser.feed(markup)
                parser.close()
                paragraphs.append("".join(parser.parts))
    return Truncator(" ".join(" ".join(paragraphs).split())).words(TEASER_WORDS)
