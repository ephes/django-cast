from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any, TypeVar, cast

from django.db import router
from django.db.models import Model, QuerySet
from django.http import Http404, HttpRequest
from django.shortcuts import get_object_or_404
from django.urls import NoReverseMatch, reverse
from wagtail.models import Site

from .models import Blog, Episode

ModelT = TypeVar("ModelT", bound=Model)


def site_specific_queryset(model: type[ModelT], request: HttpRequest, *, live: bool = True) -> QuerySet[ModelT]:
    """Return a site-scoped queryset for Wagtail page models.

    Page querysets are empty without a resolved Wagtail site root.
    Non-page querysets are tolerated and simply skip the Wagtail-specific
    `live()` / `descendant_of()` narrowing when those methods are absent.
    """
    queryset = cast(QuerySet[ModelT], cast(Any, model).objects.all())
    if live and hasattr(queryset, "live"):
        queryset = cast(QuerySet[ModelT], queryset.live())
    if not hasattr(queryset, "descendant_of"):
        return queryset
    site = Site.find_for_request(request)
    if site is None or site.root_page_id is None:
        return queryset.none()
    return cast(QuerySet[ModelT], queryset.descendant_of(site.root_page, inclusive=True))


def get_site_specific_page_or_404(
    model: type[ModelT], request: HttpRequest, *, slug: str, live: bool = True
) -> ModelT:
    return _get_unique_slug_or_404(site_specific_queryset(model, request, live=live), slug=slug)


def get_site_specific_episode_or_404(request: HttpRequest, *, blog_slug: str, episode_slug: str) -> Episode:
    """Resolve a unique live episode below the requested site's live blog."""
    blog = get_site_specific_page_or_404(Blog, request, slug=blog_slug)
    return _get_unique_slug_or_404(Episode.objects.live().descendant_of(blog), slug=episode_slug)


def _get_unique_slug_or_404(queryset: QuerySet[ModelT], *, slug: str) -> ModelT:
    model = queryset.model
    multiple_objects_returned = cast(Any, model).MultipleObjectsReturned
    try:
        return cast(ModelT, get_object_or_404(queryset, slug=slug))
    except multiple_objects_returned as exc:
        raise Http404(f"Multiple {model.__name__} pages found for slug {slug!r}.") from exc


def require_unrestricted_public_page(page: ModelT) -> ModelT:
    """Return a page without direct or inherited view restrictions, or raise 404."""
    if cast(Any, page).get_view_restrictions().exists():
        raise Http404("Page is not available as unrestricted public content.")
    return page


def get_site_specific_unrestricted_page_or_404(model: type[ModelT], request: HttpRequest, *, slug: str) -> ModelT:
    """Return a live, site-scoped page only when its public output may be shared and cached."""
    return require_unrestricted_public_page(get_site_specific_page_or_404(model, request, slug=slug))


def unrestricted_page_required(model: type[ModelT]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Check a slug-addressed page before entering a shared response cache."""

    def decorator(view: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(view)
        def guarded(request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
            get_site_specific_unrestricted_page_or_404(model, request, slug=kwargs["slug"])
            return view(request, *args, **kwargs)

        return guarded

    return decorator


def public_feed_alternates(request: HttpRequest, blog: Any) -> dict[str, Any] | None:
    """Feed discovery data for ``blog``: its title and ``[type, label, path]`` per feed.

    ``None`` unless the public feed routes would serve this blog: the unique live
    blog with its slug on the request's site, without view restrictions. Podcasts
    list the MP3 and M4A feeds first; feed routes missing from the URLconf are skipped.
    """
    slug = getattr(blog, "slug", None)
    # The feed routes read through the router; a blog from another database is not theirs.
    if not slug or getattr(getattr(blog, "_state", None), "db", None) != router.db_for_read(Blog):
        return None
    try:
        public_blog = get_site_specific_unrestricted_page_or_404(Blog, request, slug=slug)
    except Http404:
        return None
    if public_blog.pk != blog.pk:
        return None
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
            feeds.append([type_, label, reverse(url_name, args=args)])
        except NoReverseMatch:
            continue
    return {"title": public_blog.title, "feeds": feeds}
