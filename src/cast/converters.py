"""URL path converters for routes that carry the slug of a Wagtail page."""

from django.urls import register_converter


class PageSlugConverter:
    """Match every slug Wagtail accepts and serves, including Unicode letters.

    Django's ``slug`` converter only knows ASCII, so ``reverse()`` failed for the others.
    """

    regex = r"[-\w]+"

    def to_python(self, value: str) -> str:
        return value

    def to_url(self, value: str) -> str:
        return value


register_converter(PageSlugConverter, "cast_page_slug")
