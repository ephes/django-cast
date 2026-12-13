import hashlib
import json
import re
from collections.abc import Mapping
from typing import cast

from django import template
from django.http import HttpRequest
from django.template import Context

from cast.site_lookup import public_feed_alternates
from cast.views.gallery import BLOCK_ID_PATTERN, MAX_BLOCK_ID_LENGTH

register = template.Library()


@register.simple_tag(takes_context=True)
def remove_filter_url(context: Context, param_name: str) -> str:
    """Build URL with the named filter param (and page) removed."""
    request = cast(HttpRequest, context["request"])
    params = request.GET.copy()
    params.pop(param_name, None)
    params.pop("page", None)  # always reset pagination when removing a filter
    query = params.urlencode()
    return f"?{query}" if query else request.path


@register.inclusion_tag("cast/includes/feed_alternates.html", takes_context=True)
def cast_feed_alternates(context: Context) -> dict:
    """Advertise feeds only when the public route resolves to this blog.

    Pages rendered from a repository use the links computed with it, so cached
    renders stay free of database queries.
    """
    request = context.get("request")
    if request is None:
        return {}
    repository = context.get("repository")
    if repository is not None and hasattr(repository, "feed_alternates"):
        alternates = repository.feed_alternates
    elif (blog := context.get("blog")) is not None:
        alternates = public_feed_alternates(request, blog)
    else:
        return {}
    if not alternates:
        return {}
    feeds = [(type_, label, request.build_absolute_uri(path)) for type_, label, path in alternates["feeds"]]
    return {"feeds": feeds, "title": alternates["title"]}


def loop_positions(context: Context) -> list[int]:
    """Return the counters of the enclosing ``{% for %}`` loops, innermost first."""
    positions = []
    loop = context.get("forloop")
    while isinstance(loop, Mapping) and "counter0" in loop:
        positions.append(loop["counter0"])
        loop = loop.get("parentloop")
    return positions


@register.simple_tag(takes_context=True)
def cast_gallery_id(context: Context, block: object) -> str:
    """Return the StreamField block id, or one derived from the gallery's place and content.

    Body blocks written without an id (for example by the editor API before it
    assigned them) render ``block.id`` as ``None``. Every such gallery on a page
    would then share ``galleryModal-None`` and open the first gallery's modal.
    Those galleries, and ids the gallery modal view would reject, get an id from
    their position in the body loops and their images and captions instead,
    which stays the same between renderings.
    """
    block_id = block.get("id") if isinstance(block, Mapping) else getattr(block, "id", None)
    if isinstance(block_id, str) and len(block_id) <= MAX_BLOCK_ID_LENGTH and re.match(BLOCK_ID_PATTERN, block_id):
        return block_id
    entries = context.get("gallery_entries") or []
    captions = [str(entry.get("caption") or "") for entry in entries if isinstance(entry, Mapping)]
    content = json.dumps([loop_positions(context), str(context.get("image_pks", "")), captions])
    return f"auto-{hashlib.sha256(content.encode()).hexdigest()[:16]}"
