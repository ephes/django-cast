from __future__ import annotations

import re
from typing import TYPE_CHECKING, cast

from django.http import HttpRequest
from django.utils.html import escape

from cast.http_types import HtmxHttpRequest

if TYPE_CHECKING:
    from cast.models.pages import Post
    from cast.models.repository import PostDetailContext


_PRE_ELEMENT = re.compile(r"(<pre\b.*?</pre\s*>)", re.IGNORECASE | re.DOTALL)
_LINE_BREAKS = re.compile(r"[\r\n]+")


def join_html_lines(html: str) -> str:
    """Put HTML on one line without changing its text: ``<pre>`` keeps its line breaks."""
    parts = _PRE_ELEMENT.split(html)
    # The captured <pre> elements are the odd parts.
    parts[::2] = [_LINE_BREAKS.sub(" ", part) for part in parts[::2]]
    return "".join(parts)


def render_post_description(
    post: Post,
    *,
    request: HttpRequest,
    render_detail: bool = False,
    render_for_feed: bool = True,
    escape_html: bool = True,
    remove_newlines: bool = True,
    repository: PostDetailContext | None = None,
    body_only: bool = False,
) -> str:
    """Render a post body for feeds, API fields, and compatibility callers.

    ``body_only`` leaves out what a theme puts around the content, such as title, date and author.
    """
    htmx_request = cast(HtmxHttpRequest, request)
    if repository is None:
        repository = post.get_repository(htmx_request, {})
    from cast.wagtail_hooks import PageLinkHandlerWithCache

    response = post.serve(
        htmx_request,
        render_detail=render_detail,
        repository=repository,
        render_for_feed=render_for_feed,
        local_template_name="post_body.html",
    )
    if body_only:
        response.template_name = "cast/feed_body.html"
    if render_for_feed:
        # Feed readers cannot resolve root-relative internal page links.
        with PageLinkHandlerWithCache.absolute_urls():
            description = response.rendered_content
    else:
        description = response.rendered_content
    if remove_newlines:
        description = join_html_lines(description).strip()
    if escape_html:
        description = escape(description)
    return description
