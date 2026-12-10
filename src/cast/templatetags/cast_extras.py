from typing import cast

from django import template
from django.http import HttpRequest
from django.template import Context

from cast.site_lookup import public_feed_alternates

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
