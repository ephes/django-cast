"""Robots policy of a blog, sent as an HTTP header so it applies in every theme."""

from typing import Any, TypeVar

from django.http import HttpResponseBase

BLOG_NOINDEX_ROBOTS = "noindex, nofollow"

ResponseT = TypeVar("ResponseT", bound=HttpResponseBase)


def apply_blog_robots_header(response: ResponseT, blog: Any) -> ResponseT:
    """Mark the response of a page under a ``noindex`` blog with ``X-Robots-Tag``.

    Templates may also emit a robots meta tag, but a theme or a site template that
    overrides a page can drop it. The header is set by the view, so it holds for
    any template, and caches that store the response keep it.
    """
    if blog is not None and getattr(blog, "noindex", False):
        response["X-Robots-Tag"] = BLOG_NOINDEX_ROBOTS
    return response
