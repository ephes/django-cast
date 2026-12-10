"""Plain-text teaser of a post, shared by newsletter mails and social meta tags."""

from __future__ import annotations

import html
from typing import TYPE_CHECKING

from django.utils.html import strip_tags
from django.utils.text import Truncator

if TYPE_CHECKING:
    from cast.models import Post

TEASER_WORDS = 60


def post_teaser(post: Post) -> str:
    """Plain-text summary: the search description, else the start of the overview text."""
    if post.search_description:
        return post.search_description.strip()
    paragraphs = []
    for section in post.body:
        if section.block_type != "overview":
            continue
        for block in section.value:
            if block.block_type == "paragraph":
                text = html.unescape(strip_tags(str(block.value).replace("</p>", "</p> ")))
                paragraphs.append(" ".join(text.split()))
    return Truncator(" ".join(paragraph for paragraph in paragraphs if paragraph)).words(TEASER_WORDS)
