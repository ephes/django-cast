from typing import cast

from django import template
from django.http import Http404, HttpRequest
from django.template import Context
from django.urls import NoReverseMatch, reverse

from cast.models import Blog
from cast.site_lookup import get_site_specific_unrestricted_page_or_404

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
    """Advertise feeds only when the public route resolves to this blog."""
    blog = context.get("blog")
    request = context.get("request")
    if blog is None or request is None or not (slug := getattr(blog, "slug", None)):
        return {}
    try:
        rss = reverse("cast:latest_entries_feed", args=[slug])
        public_blog = get_site_specific_unrestricted_page_or_404(Blog, request, slug=slug)
    except (NoReverseMatch, Http404):
        return {}
    if public_blog.pk != blog.pk:
        return {}

    rss_type = "application/rss+xml"
    feeds = []
    if getattr(public_blog.specific_class, "is_podcast", False):
        for fmt in ("mp3", "m4a"):
            path = reverse("cast:podcast_feed_rss", args=[slug, fmt])
            feeds.append((rss_type, f"Podcast, {fmt.upper()}", request.build_absolute_uri(path)))
    feeds.append((rss_type, "Blog, RSS", request.build_absolute_uri(rss)))
    atom = reverse("cast:latest_entries_atom_feed", args=[slug])
    feeds.append(("application/atom+xml", "Blog, Atom", request.build_absolute_uri(atom)))
    return {"feeds": feeds, "title": public_blog.title}
