from __future__ import annotations

from typing import Any

from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse

from cast import appsettings
from cast.models import Audio, Blog
from cast.models.repository.contexts import feed_posts
from cast.models.theme import get_template_base_dir, optional_theme_templates
from cast.robots import apply_blog_robots_header
from cast.site_lookup import get_site_specific_unrestricted_page_or_404


def get_podcast_feed_urls(blog: Blog, request: HttpRequest | None = None) -> list[dict[str, str]]:
    """Return a list of dicts with format, format_label, rss_url, atom_url for the feeds that list an episode.

    The feed with the most episodes comes first, else the order is that of ``Audio.audio_formats``. If every feed
    lists all episodes, the MP3 feed comes first even without an MP3 file: it is the one to submit to directories.
    """
    # Count leaves out NULL, the filter leaves out the empty name of a missing file.
    episodes = feed_posts(blog, is_podcast=True, request=request).aggregate(
        **{
            audio_format: Count(f"podcast_audio__{audio_format}", filter=~Q(**{f"podcast_audio__{audio_format}": ""}))
            for audio_format in Audio.audio_formats
        }
    )
    if appsettings.CAST_FEED_ALL_EPISODES and any(episodes.values()):
        episodes["mp3"] = sum(episodes.values())
    feeds = []
    for audio_format in sorted(filter(episodes.get, Audio.audio_formats), key=episodes.__getitem__, reverse=True):
        feeds.append(
            {
                "format": audio_format,
                "format_label": audio_format.upper(),
                "rss_url": reverse("cast:podcast_feed_rss", kwargs={"slug": blog.slug, "audio_format": audio_format}),
                "atom_url": reverse(
                    "cast:podcast_feed_atom", kwargs={"slug": blog.slug, "audio_format": audio_format}
                ),
            }
        )
    return feeds


def feed_detail(request: HttpRequest, slug: str) -> HttpResponse:
    """Render a feed detail page showing subscribe/feed options for a blog or podcast."""
    blog = get_site_specific_unrestricted_page_or_404(Blog, request, slug=slug).specific

    template_base_dir = get_template_base_dir(request, getattr(blog, "template_base_dir", None))

    context: dict[str, Any] = {
        "blog": blog,
        "is_podcast": getattr(blog, "is_podcast", False),
        "blog_feed_url": reverse("cast:latest_entries_feed", kwargs={"slug": slug}),
        "blog_atom_feed_url": reverse("cast:latest_entries_atom_feed", kwargs={"slug": slug}),
        "template_base_dir": template_base_dir,
    }

    if context["is_podcast"]:
        context["podcast_feeds"] = get_podcast_feed_urls(blog, request)
        follow_links: dict[str, str] = dict(appsettings.CAST_FOLLOW_LINKS)
        context["apple_podcasts_url"] = follow_links.get("apple_podcasts")
        context["spotify_url"] = follow_links.get("spotify")
        context["youtube_url"] = follow_links.get("youtube")

    templates = optional_theme_templates(template_base_dir, "feed_detail.html")
    return apply_blog_robots_header(render(request, templates, context), blog)
