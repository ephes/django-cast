from collections.abc import Callable
from typing import Any

from django.urls import include, path

from . import feeds
from .models import Blog
from .site_lookup import unrestricted_page_required
from .views import meta
from .views.chapters import chapters_json
from .views.dev import components_view, dev_health_view, theme_compare_view
from .views.feed import feed_detail
from .views.gallery import gallery_modal
from .views.newsletter import newsletter_confirm, newsletter_subscribe, newsletter_unsubscribe
from .views.styleguide import styleguide
from .views.theme import select_theme
from .views.transcript_public import (
    episode_transcript,
    html_transcript,
    podcastindex_transcript_json,
    podlove_transcript_json,
    webvtt_transcript,
)

app_name = "cast"
public_feed = unrestricted_page_required(Blog)


def cached_public_feed(feed_class: type[feeds.RepositoryMixin]) -> Callable[..., Any]:
    """Compose a built-in feed route; the cache generation is read before the guard queries."""
    return feeds.capture_feed_cache_generation(
        public_feed(
            feeds.etag_conditional_feed(
                feeds.restriction_aware_cache_page(5 * 60)(feeds.request_local_feed(feed_class))
            )
        )
    )


urlpatterns: list[Any] = [
    # API
    path("api/", include("cast.api.urls", namespace="api")),
    # Podlove Web Player JSON transcripts
    path("transcripts/podlove/<int:pk>/", view=podlove_transcript_json, name="podlove-transcript-json"),
    path("transcripts/podcastindex/<int:pk>/", view=podcastindex_transcript_json, name="podcastindex-transcript-json"),
    # WebVTT transcripts
    path("transcripts/vtt/<int:pk>/", view=webvtt_transcript, name="webvtt-transcript"),
    # Podcasting 2.0 chapters
    path("chapters/<int:pk>/", view=chapters_json, name="chapters-json"),
    # HTML transcripts
    path("transcripts/html/<int:transcript_pk>/", html_transcript, name="html-transcript-no-post"),
    path("transcripts/html/<int:transcript_pk>/<int:post_pk>/", view=html_transcript, name="html-transcript"),
    path("<slug:blog_slug>/<slug:episode_slug>/transcript/", view=episode_transcript, name="episode-transcript"),
    # Newsletter signup, double opt-in confirmation and one-click unsubscribe
    # Wagtail allows Unicode slugs, which Django's slug converter does not match.
    path("newsletter/subscribe/<str:slug>/", view=newsletter_subscribe, name="newsletter-subscribe"),
    path("newsletter/confirm/<str:token>/", view=newsletter_confirm, name="newsletter-confirm"),
    path("newsletter/unsubscribe/<str:token>/", view=newsletter_unsubscribe, name="newsletter-unsubscribe"),
    # Feed detail page
    path("<slug:slug>/feed/", view=feed_detail, name="feed_detail"),
    # Feeds
    path(
        "<slug:slug>/feed/rss.xml",
        view=cached_public_feed(feeds.LatestEntriesFeed),
        name="latest_entries_feed",
    ),
    path(
        "<slug:slug>/feed/atom.xml",
        view=cached_public_feed(feeds.LatestEntriesAtomFeed),
        name="latest_entries_atom_feed",
    ),
    path(
        "<slug:slug>/feed/podcast/<audio_format>/rss.xml",
        view=cached_public_feed(feeds.RssPodcastFeed),
        name="podcast_feed_rss",
    ),
    path(
        "<slug:slug>/feed/podcast/<audio_format>/atom.xml",
        view=cached_public_feed(feeds.AtomPodcastFeed),
        name="podcast_feed_atom",
    ),
    # Meta views like twitter player cards etc
    path("<slug:blog_slug>/<slug:episode_slug>/twitter-player/", view=meta.twitter_player, name="twitter-player"),
    # Store selected theme in session
    path("select-theme/", view=select_theme, name="select-theme"),
    # Styleguide preview (guarded by CAST_ENABLE_DEV_TOOLS / CAST_ENABLE_STYLEGUIDE)
    path("styleguide/", view=styleguide, name="styleguide"),
    # Dev-only views (guarded by CAST_ENABLE_DEV_TOOLS)
    path("components/", view=components_view, name="components"),
    path("theme-compare/", view=theme_compare_view, name="theme-compare"),
    path("dev-health/", view=dev_health_view, name="dev-health"),
    # Gallery modal via htmx
    path("gallery_modal/<str:template_base_dir>/", view=gallery_modal, name="gallery-modal"),
]
