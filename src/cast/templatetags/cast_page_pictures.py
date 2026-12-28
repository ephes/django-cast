"""Template access to :mod:`cast.page_pictures`."""

from typing import Any

from django import template
from django.utils.safestring import SafeString, mark_safe

from cast.page_pictures import phone_picture, picture_address, place_pictures, small_posters

register = template.Library()


@register.simple_tag
def cast_page_pictures(page: Any, first_is_visible: bool = False) -> dict[str, Any]:
    """The small pictures for the text of a post; the first one only if nothing larger stands above the text."""
    return {"phone_picture": phone_picture(page) if first_is_visible else "", "posters": small_posters(page)}


@register.filter
def cast_place_pictures(html: Any, pictures: dict[str, Any]) -> SafeString:
    """``{% filter cast_place_pictures:pictures %}…{% endfilter %}`` around the text of a post."""
    return mark_safe(place_pictures(str(html), **pictures))


@register.filter
def cast_picture_address(rendition: Any) -> str:
    """The address of a rendition on this site, for example of a cover."""
    return picture_address(rendition)
