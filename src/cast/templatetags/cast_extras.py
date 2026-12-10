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
        public_blog = get_site_specific_unrestricted_page_or_404(Blog, request, slug=slug)
    except Http404:
        return {}
    if public_blog.pk != blog.pk:
        return {}

    rss_type = "application/rss+xml"
    candidates: list[tuple[str, str, str, list[str]]] = []
    if getattr(public_blog.specific_class, "is_podcast", False):
        for fmt in ("mp3", "m4a"):
            candidates.append((rss_type, f"Podcast, {fmt.upper()}", "cast:podcast_feed_rss", [slug, fmt]))
    candidates.append((rss_type, "Blog, RSS", "cast:latest_entries_feed", [slug]))
    candidates.append(("application/atom+xml", "Blog, Atom", "cast:latest_entries_atom_feed", [slug]))
    feeds = []
    for type_, label, url_name, args in candidates:
        try:
            path = reverse(url_name, args=args)
        except NoReverseMatch:
            continue  # A custom URLconf may expose only some feed routes.
        feeds.append((type_, label, request.build_absolute_uri(path)))
    return {"feeds": feeds, "title": public_blog.title}
