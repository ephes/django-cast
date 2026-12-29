import hashlib
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime, time
from functools import update_wrapper, wraps
from html import unescape
from typing import Any, Protocol, cast
from uuid import uuid4

from django.conf import settings
from django.contrib.sites.shortcuts import get_current_site
from django.contrib.syndication.views import Feed
from django.core.cache import BaseCache, caches
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist
from django.db.models import Model
from django.http import Http404, HttpRequest, HttpResponse
from django.http.response import HttpResponseBase
from django.utils.cache import get_conditional_response
from django.utils.feedgenerator import (
    Atom1Feed,
    Rss201rev2Feed,
    Stylesheet,
    SyndicationFeed,
    rfc2822_date,
)
from django.utils.html import escape
from django.utils.safestring import SafeText
from django.utils.xmlutils import SimplerXMLGenerator
from django.views.decorators.cache import cache_page
from wagtail.models import PageLogEntry
from wagtail.rich_text import expand_db_html

from cast import appsettings
from cast.http_types import HtmxHttpRequest
from cast.presenters import render_post_description
from cast.site_lookup import get_site_specific_unrestricted_page_or_404

from .models import Audio, Blog, Episode, EpisodeContributor, ItunesArtWork, Podcast, Post
from .models.audio import format_chapter_start
from .models.index_pages import INVALID_XML_TEXT
from .models.repository import FeedContext, feed_posts, reload_feed_page
from .models.theme import get_default_template_base_dir

_feed_stylesheets: list | None = [Stylesheet("/static/cast/feed-style.xsl", "text/xsl")]

# The feed values of the ``explicit`` choices; the choice labels are translated.
ITUNES_EXPLICIT_VALUES = {1: "yes", 2: "no", 3: "clean"}


def itunes_explicit(value: int) -> str:
    """Return the ``itunes:explicit`` text for a stored choice, independent of the active language."""
    if appsettings.CAST_FEED_EXPLICIT_TRUE_FALSE:
        return "true" if value == 1 else "false"
    return ITUNES_EXPLICIT_VALUES.get(value, str(value))


logger = logging.getLogger(__name__)

PSC_NAMESPACE = "http://podlove.org/simple-chapters"
_PODCAST_PERSON_ROLES = frozenset(role for role, _label in EpisodeContributor.ROLE_CHOICES)


class _RepositoryAwareFeed(Protocol):
    repository: FeedContext


class _RequestAwareFeed(Protocol):
    request: HttpRequest


def _is_positive_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _episode_season_data(post: Post) -> tuple[int | None, str]:
    season = getattr(post, "season", None)
    if season is None:
        return None, ""
    season_number = getattr(season, "number", None)
    if not _is_positive_integer(season_number):
        return None, ""
    return season_number, getattr(season, "name", "")


def _is_episode_type(value: object) -> bool:
    return value in {"full", "trailer", "bonus"}


def _is_itunes_type(value: object) -> bool:
    return value in {"episodic", "serial"}


_ROOT_RELATIVE_ADDRESS = re.compile(r'(<[^<>]*\s(?:href|src)=")(/[^"]*)')


def _complete_addresses(html: str, absolute_url: Callable[[str], str]) -> str:
    """Return the HTML with links and media that work in feed readers, which do not know the site."""

    def complete(match: re.Match[str]) -> str:
        return match[1] + escape(absolute_url(unescape(match[2])))

    return _ROOT_RELATIVE_ADDRESS.sub(complete, html)


def _feed_description(blog: Blog, absolute_url: Callable[[str], str]) -> str:
    """Return the description of a blog with links that work in feed readers.

    Wagtail stores a link to a page or document without its address.
    """
    from cast.wagtail_hooks import PageLinkHandlerWithCache

    with PageLinkHandlerWithCache.absolute_urls():
        html = expand_db_html(blog.description)
    return _complete_addresses(html, absolute_url)


def _without_repeated_guids(posts: list[Post]) -> list[Post]:
    """Leave out an alias whose GUID the feed already has; apps know an episode only by its GUID.

    An editor can convert the alias into an ordinary page, which keeps the GUID. It is still
    the same episode, unless it has another audio by now. Other pages with the same GUID are
    copies from a time when a copy kept it. They are episodes of their own and stay.
    """
    guids = Counter(post.feed_guid for post in posts)
    repeated = [post for post in posts if guids[post.feed_guid] > 1]
    if not repeated:
        return posts
    converted = set(
        PageLogEntry.objects.filter(
            action="wagtail.convert_alias", page__in=[post.pk for post in repeated if post.alias_of_id is None]
        ).values_list("page_id", flat=True)
    )
    # The feed of a blog has plain posts, which do not know their audio.
    audio_ids = dict(
        Episode.objects.filter(pk__in=[post.pk for post in repeated]).values_list("pk", "podcast_audio_id")
        if converted
        else ()
    )
    post_by_guid: dict[str, Post] = {}
    for post in sorted(repeated, key=lambda post: (post.alias_of_id is not None, post.pk in converted, post.pk)):
        post_by_guid.setdefault(post.feed_guid, post)

    def is_repeated(post: Post) -> bool:
        first = post_by_guid.get(post.feed_guid, post)
        if first is post:
            return False
        if post.alias_of_id is not None:
            return True
        return post.pk in converted and audio_ids.get(post.pk) == audio_ids.get(first.pk)

    return [post for post in posts if not is_repeated(post)]


def _psc_start(iso: str) -> str:
    return format_chapter_start(time.fromisoformat(iso).replace(tzinfo=None))


class RepositoryMixin(Feed):
    is_podcast: bool = False
    request: HtmxHttpRequest

    def __init__(self, repository: FeedContext | None = None) -> None:
        super().__init__()
        self.repository = repository

    def get_repository(self, request: HtmxHttpRequest, blog: Blog) -> FeedContext:
        if self.repository is not None:
            if not self.repository.used:
                # don't use the same repository twice
                return self.repository  # use predefined repository
        # create new repository
        reload_feed_page(blog, using=blog._state.db)
        return FeedContext.create_from_django_models(
            request=request,
            blog=blog,
            post_queryset=feed_posts(blog, is_podcast=self.is_podcast, request=request),
            template_base_dir=get_default_template_base_dir(request, blog.template_base_dir),
        )

    def items(self) -> Iterable[Post]:
        assert self.repository is not None
        queryset = self.repository.post_queryset
        # mark repository as used - the post_queryset might be empty if used twice
        self.repository.used = True
        return queryset

    def get_feed(self, obj: Blog, request: HttpRequest) -> SyndicationFeed:
        # Fail with an actionable error before Django resolves feed URLs.
        try:
            get_current_site(request)
        except ObjectDoesNotExist as exc:
            raise ImproperlyConfigured(
                "Feed generation requires a django.contrib.sites Site matching SITE_ID or the request host."
            ) from exc

        blog = obj
        self.repository = repository = self.get_repository(self.request, blog)
        # now that we have the repository, we can set the template base dir
        # to avoid db queries in context_processors
        self.request.cast_site_template_base_dir = repository.template_base_dir
        from cast.wagtail_hooks import DocumentLinkHandlerWithCache

        with DocumentLinkHandlerWithCache.looked_up_once():
            feed = super().get_feed(obj, request)
        # Pass repository to feed to be able to access it in PodcastIndexElements.
        cast(_RepositoryAwareFeed, feed).repository = repository
        return feed

    def feed_url(self, _obj: Blog) -> str:
        """Return the request-host URL without changing Django's configured Site."""
        return self.request.build_absolute_uri(self.request.path)

    def _absolute_for_request(self, url: str) -> str:
        if hasattr(self, "request"):
            return self.request.build_absolute_uri(url)
        return url

    def item_description(self, item: Post) -> SafeText:
        repository = None
        if self.repository is not None:
            repository = self.repository.get_post_detail_repository(item)
        description = render_post_description(
            item,
            request=self.request,
            render_detail=True,
            escape_html=False,
            repository=repository,
            body_only=appsettings.CAST_FEED_BODY_ONLY,
        )
        item.description = _complete_addresses(description, self._absolute_for_request)
        return item.description

    def item_link(self, item: Post) -> str:
        if self.repository is not None:
            repository = self.repository.get_post_detail_repository(item)
            return repository.absolute_page_url
        return cast(str, item.get_full_url())

    def item_pubdate(self, item: Post) -> datetime:
        return item.visible_date

    def item_updateddate(self, item: Post) -> datetime:
        return item.last_published_at


def request_local_feed(feed_class: type[RepositoryMixin]) -> Callable[..., HttpResponse]:
    """Return a view that creates one mutable feed instance for each cache miss."""

    def view(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        response = feed_class()(request, *args, **kwargs)
        # The XML writer leaves one chunk per tag, thousands for a long feed. The cache would keep them that way, and
        # the application server would send each one by itself, on every cache hit.
        response.content = response.content
        return response

    return update_wrapper(view, feed_class, updated=())


FEED_CACHE_GENERATION_KEY = "cast:feed-cache-generation"


def _feed_response_cache() -> BaseCache:
    # restriction_aware_cache_page stores the responses in this cache, too, so
    # that both are dropped and rotated together.
    return caches[settings.CACHE_MIDDLEWARE_ALIAS]


def feed_cache_generation() -> str:
    """Return the current feed cache generation, creating one if it is missing."""
    response_cache = _feed_response_cache()
    generation = response_cache.get(FEED_CACHE_GENERATION_KEY)
    if generation is None:
        candidate = uuid4().hex
        if response_cache.add(FEED_CACHE_GENERATION_KEY, candidate, timeout=None):
            return candidate
        generation = response_cache.get(FEED_CACHE_GENERATION_KEY) or candidate
    return str(generation)


def rotate_feed_cache_generation() -> None:
    """Make every cached feed response unreachable with one atomic key write."""
    _feed_response_cache().set(FEED_CACHE_GENERATION_KEY, uuid4().hex, timeout=None)


_CAPTURED_GENERATION_ATTR = "_cast_feed_cache_generation"


def capture_feed_cache_generation(view: Callable[..., Any]) -> Callable[..., Any]:
    """Read the feed cache generation before the wrapped view touches the database.

    Wrap this around everything that queries, including the restricted-root
    guard. Under ``ATOMIC_REQUESTS`` with snapshot isolation the first query
    fixes the request's view of the data; a generation read after it could
    already be the rotated one while the render still sees the pre-restriction
    rows, and the stale feed would be cached under the current key.
    """

    @wraps(view)
    def captured(request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
        setattr(request, _CAPTURED_GENERATION_ATTR, feed_cache_generation())
        return view(request, *args, **kwargs)

    return captured


def restriction_aware_cache_page(
    timeout: int,
) -> Callable[[Callable[..., HttpResponseBase]], Callable[..., HttpResponseBase]]:
    """``cache_page`` for the cache ``CACHE_MIDDLEWARE_ALIAS`` whose key prefix carries the feed cache generation.

    The generation comes from ``capture_feed_cache_generation`` (read when the
    request starts) or, without it, is read here, before the feed renders. A
    render that was already running when a view restriction change committed
    finishes under the old generation, so its stale response is stored where no
    later request looks for it. See ``cast.receivers``.
    """

    def decorator(view: Callable[..., HttpResponseBase]) -> Callable[..., HttpResponseBase]:
        @wraps(view)
        def cached_view(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
            generation = getattr(request, _CAPTURED_GENERATION_ATTR, None)
            if generation is None:
                generation = feed_cache_generation()
            key_prefix = f"{settings.CACHE_MIDDLEWARE_KEY_PREFIX}:cast-feed:{generation}"
            # Without ``cache``, cache_page ignores CACHE_MIDDLEWARE_ALIAS and takes "default".
            cached = cache_page(timeout, cache=settings.CACHE_MIDDLEWARE_ALIAS, key_prefix=key_prefix)
            return cached(view)(request, *args, **kwargs)

        return cached_view

    return decorator


def etag_conditional_feed(view: Callable[..., HttpResponseBase]) -> Callable[..., HttpResponseBase]:
    """Add a weak content ETag to successful feed responses and answer matching If-None-Match with 304.

    Wrap the response cache so cache hits are revalidated too. Only the ETag is
    evaluated: a feed's Last-Modified is the newest entry's date and does not
    change when older entries are edited or removed, so If-Modified-Since alone
    never produces a 304. The ETag is weak because proxies may compress the body.
    """

    @wraps(view)
    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        response = view(request, *args, **kwargs)
        if request.method not in ("GET", "HEAD") or response.status_code != 200 or response.streaming:
            return response
        full_response = cast(HttpResponse, response)
        if not full_response.has_header("ETag"):
            digest = hashlib.md5(full_response.content, usedforsecurity=False).hexdigest()
            full_response["ETag"] = f'W/"{digest}"'
        conditional = get_conditional_response(request, etag=full_response["ETag"], response=full_response)
        return cast(HttpResponseBase, conditional)

    return wrapped


def _xml_text(value: object) -> str:
    """Drop the characters XML 1.0 forbids; ones that separate words, such as a vertical tab, become a space."""
    return INVALID_XML_TEXT.sub(lambda match: " " if match[0].isspace() else "", str(value))


class FeedXMLGenerator(SimplerXMLGenerator):
    """XML writer that keeps one stored control character from breaking the whole feed."""

    def characters(self, content: str) -> None:
        super().characters(_xml_text(content))

    def startElement(self, name: str, attrs: Any) -> None:
        super().startElement(name, cast(Any, {key: _xml_text(value) for key, value in attrs.items()}))


class RssFeed(Rss201rev2Feed):
    """RSS feed generator that writes through ``FeedXMLGenerator``."""

    def write(self, outfile: Any, encoding: str) -> None:
        # Same as RssFeed.write() in Django, which does not let us choose the handler.
        handler = FeedXMLGenerator(outfile, encoding, short_empty_elements=True)
        handler.startDocument()
        self.add_stylesheets(handler)
        handler.startElement("rss", self.rss_attributes())
        handler.startElement("channel", self.root_attributes())
        self.add_root_elements(handler)
        self.write_items(handler)
        self.endChannelElement(handler)
        handler.endElement("rss")


class AtomStylesheetsMixin:
    """Atom feed generator mixin that supports XSL stylesheets."""

    feed: dict[str, Any]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

    def add_stylesheets(self, handler: SimplerXMLGenerator) -> None:
        for stylesheet in self.feed.get("stylesheets") or []:
            handler.processingInstruction("xml-stylesheet", str(stylesheet))

    def write(self, outfile: Any, encoding: str) -> None:
        # Atom1Feed.write() does not call add_stylesheets() like Rss201rev2Feed does,
        # so we override write() below to inject stylesheet processing instructions.
        atom_feed = cast(Atom1Feed, self)
        handler = FeedXMLGenerator(outfile, encoding, short_empty_elements=True)
        handler.startDocument()
        self.add_stylesheets(handler)
        handler.startElement("feed", cast(Any, atom_feed.root_attributes()))
        atom_feed.add_root_elements(handler)
        atom_feed.write_items(handler)
        handler.endElement("feed")


class AtomFeedWithStylesheets(AtomStylesheetsMixin, Atom1Feed):
    """Atom feed generator that supports XSL stylesheets."""


class LatestEntriesFeed(RepositoryMixin):
    stylesheets = _feed_stylesheets
    feed_type: type[SyndicationFeed] = RssFeed
    item_guid_is_permalink = False
    object: Blog
    request: HtmxHttpRequest

    def get_object(self, request: HttpRequest, *args: Any, **kwargs: Any) -> Blog:
        self.request = cast(HtmxHttpRequest, request)  # need request for item.serve(request) later on
        slug = kwargs["slug"]
        blog = None
        if self.repository is not None:
            # use predefined repository which is kind of dangerous but makes testing easier.
            # Forgetting to check whether the repository is used led to a bug which resulted in
            # using the wrong blog for the feed :(.
            if not self.repository.used:
                blog = self.repository.blog
        if blog is None:
            blog = get_site_specific_unrestricted_page_or_404(Blog, request, slug=slug)
        self.object = blog
        return self.object

    def items(self) -> list[Post]:
        return _without_repeated_guids(list(super().items()))

    def title(self) -> str:
        return self.object.title

    def description(self) -> str:
        return _feed_description(self.object, self._absolute_for_request)

    def link(self) -> str:
        if self.repository is not None:
            url = self.repository.blog_url
        else:
            url = self.object.get_full_url()
        return self._absolute_for_request(url)

    def item_title(self, post: Model) -> str:
        assert isinstance(post, Post)
        return post.title

    def item_guid(self, post: Post) -> str:
        assert self.repository is not None
        # The queryset may hold plain posts; only the episode knows its external GUID.
        return self.repository.post_by_id.get(post.pk, post).feed_guid


class LatestEntriesAtomFeed(LatestEntriesFeed):
    stylesheets = _feed_stylesheets
    feed_type = AtomFeedWithStylesheets

    def subtitle(self) -> str:
        return _feed_description(self.object, self._absolute_for_request)


class ITunesElements(SyndicationFeed):
    feed: dict[str, Any]
    request: HttpRequest

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if args or kwargs:
            super().__init__(*args, **kwargs)

    def _absolute_url(self, url: str) -> str:
        return self.request.build_absolute_uri(url) if hasattr(self, "request") else url

    def add_artwork(self, podcast: Podcast, handler: SimplerXMLGenerator) -> None:
        if podcast.itunes_artwork is None:
            return

        haqe = handler.addQuickElement
        itunes_artwork_url = self._absolute_url(cast(ItunesArtWork, podcast.itunes_artwork).get_feed_image_url())
        handler.addQuickElement("itunes:image", attrs={"href": itunes_artwork_url})
        handler.startElement("image", cast(Any, {}))
        haqe("url", itunes_artwork_url)
        haqe("title", self.feed["title"])
        handler.endElement("image")

    @staticmethod
    def add_itunes_categories(podcast: Podcast, handler: SimplerXMLGenerator) -> None:
        itunes_categories = podcast.itunes_categories_parsed
        if len(itunes_categories) == 0:
            return
        for category, subcategories in itunes_categories.items():
            handler.startElement("itunes:category", cast(Any, {"text": category}))
            for subcategory in subcategories:
                handler.addQuickElement("itunes:category", attrs={"text": subcategory})
            handler.endElement("itunes:category")

    def add_root_elements(self, handler: SimplerXMLGenerator) -> None:
        """Add additional elements to the blog object"""
        super().add_root_elements(handler)
        self._add_itunes_root_elements(handler, include_legacy_build_date=True)

    def _add_itunes_root_elements(self, handler: SimplerXMLGenerator, *, include_legacy_build_date: bool) -> None:
        haqe = handler.addQuickElement
        blog = self.feed["blog"]

        self.add_artwork(blog, handler)

        haqe("itunes:subtitle", self.feed["subtitle"])
        haqe("itunes:author", blog.author_name)
        handler.startElement("itunes:owner", cast(Any, {}))
        haqe("itunes:name", blog.author_name)
        haqe("itunes:email", blog.email)
        handler.endElement("itunes:owner")

        self.add_itunes_categories(blog, handler)

        if appsettings.CAST_FEED_ITUNES_SUMMARY:
            haqe("itunes:summary", _feed_description(blog, self._absolute_url))
        haqe("itunes:explicit", itunes_explicit(blog.explicit))
        if _is_itunes_type(itunes_type := getattr(blog, "itunes_type", "")):
            haqe("itunes:type", itunes_type)
        if include_legacy_build_date:
            haqe("lastBuildDate", rfc2822_date(blog.last_build_date))
        generator = "Django Web Framework / django-cast"
        haqe("generator", generator)
        haqe("docs", "https://blogs.law.harvard.edu/tech/rss")

    def add_item_elements(self, handler: SimplerXMLGenerator, item: dict[str, Any]) -> None:
        """Add additional elements to the post object"""
        super().add_item_elements(handler, item)
        haqe = handler.addQuickElement

        post = item["post"]
        # An external GUID stays "false" even if it is a URL: that URL belongs to the
        # previous host, and the episode's address is its <link>.
        haqe("guid", post.feed_guid, attrs={"isPermaLink": "false"})
        if _is_positive_integer(episode_number := getattr(post, "episode_number", None)):
            haqe("itunes:episode", str(episode_number))
        if (season_number := _episode_season_data(post)[0]) is not None:
            haqe("itunes:season", str(season_number))
        episode_type = getattr(post, "episode_type", "")
        if _is_episode_type(episode_type):
            haqe("itunes:episodeType", episode_type)
        # Maybe add license later
        # year = timezone.now().year
        # haqe("copyright", "{0} {1}".format("insert license", year))
        # The podcast speaks for its episodes: the account that wrote the page stays out of the feed.
        if author := self.feed["blog"].author_name:
            haqe("itunes:author", author)
        haqe("itunes:subtitle", post.title)
        if appsettings.CAST_FEED_ITUNES_SUMMARY:
            haqe("itunes:summary", post.description)
        if duration := post.podcast_audio.duration_str:
            haqe("itunes:duration", duration)
        else:
            logger.warning("Episode %s has no audio duration; its feed item has no itunes:duration", post.pk)
        haqe("itunes:keywords", post.keywords)
        haqe("itunes:explicit", itunes_explicit(post.explicit))
        if post.block:
            haqe("itunes:block", "yes")

    def namespace_attributes(self) -> dict[str, str]:
        namespace_attributes = {}
        namespace_attributes.update({"xmlns:itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"})
        return namespace_attributes


class PodcastIndexElements(ITunesElements):
    feed: dict[str, Any]
    repository: FeedContext

    @staticmethod
    def get_person_attributes(assignment: EpisodeContributor, request: HttpRequest) -> dict[str, str]:
        attrs = {}
        if assignment.role in _PODCAST_PERSON_ROLES:
            attrs["role"] = assignment.role
        if avatar_url := assignment.get_avatar_rendition_url(request):
            attrs["img"] = avatar_url
        if href := assignment.href:
            attrs["href"] = href
        return attrs

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if args or kwargs:
            super().__init__(*args, **kwargs)

    def add_artwork(self, podcast: Podcast, handler: SimplerXMLGenerator) -> None:
        """Offer transparent artwork to apps that support it, after the opaque standard artwork."""
        super().add_artwork(podcast, handler)
        artwork = cast(ItunesArtWork | None, podcast.itunes_artwork)
        if artwork is None or not artwork.feed_transparent_image:
            return
        attrs = {
            "href": self._absolute_url(artwork.feed_transparent_image.url),
            "purpose": "artwork",
            "type": artwork.feed_transparent_image_mime_type,
            "aspect-ratio": "1/1",
            "width": str(artwork.original_width),  # Django reads a missing width from the file
            "alt": self.feed["title"],
        }
        handler.addQuickElement("podcast:image", attrs=attrs)

    def add_item_elements(self, handler: SimplerXMLGenerator, item: dict[str, Any]) -> None:
        """Add additional elements to the post object"""
        super().add_item_elements(handler, item)

        haqe = handler.addQuickElement
        episode = item["post"]
        repository = None
        if hasattr(self, "repository"):
            repository = self.repository.get_episode_feed_detail_repository(episode)

        if (vtt_transcript_url := episode.get_vtt_transcript_url(self.request, repository)) is not None:
            haqe("podcast:transcript", attrs={"type": "text/vtt", "url": vtt_transcript_url})
        if (
            podcastindex_transcript_url := episode.get_podcastindex_transcript_url(self.request, repository)
        ) is not None:
            haqe("podcast:transcript", attrs={"type": "application/json", "url": podcastindex_transcript_url})
        chapters = repository.chapters if repository else []
        if chapters:
            handler.startElement(
                "psc:chapters",
                cast(Any, {"xmlns:psc": PSC_NAMESPACE, "version": "1.2"}),
            )
            for chapter in chapters:
                haqe("psc:chapter", attrs={"start": _psc_start(chapter["start"]), "title": chapter["title"]})
            handler.endElement("psc:chapters")
        if (chapters_url := episode.get_chapters_url(self.request, repository)) is not None:
            haqe("podcast:chapters", attrs={"url": chapters_url, "type": "application/json+chapters"})
        if _is_positive_integer(episode_number := getattr(episode, "episode_number", None)):
            haqe("podcast:episode", str(episode_number))
        season_number, season_name = _episode_season_data(episode)
        if season_number is not None:
            attrs = {"name": season_name} if season_name else None
            haqe("podcast:season", str(season_number), attrs=attrs)
        for assignment in episode.visible_contributor_assignments:
            haqe(
                "podcast:person",
                assignment.display_name,
                attrs=self.get_person_attributes(assignment, self.request),
            )

    def namespace_attributes(self) -> dict[str, str]:
        namespace_attributes = super().namespace_attributes()
        namespace_attributes.update({"xmlns:podcast": "https://podcastindex.org/namespace/1.0/"})
        return namespace_attributes


class AtomITunesFeedGenerator(PodcastIndexElements, AtomStylesheetsMixin, Atom1Feed):
    def root_attributes(self) -> dict[str, str]:
        atom_attrs = super().root_attributes()
        atom_attrs.update(self.namespace_attributes())
        return atom_attrs

    def add_item_elements(self, handler: SimplerXMLGenerator, item: dict[str, Any]) -> None:
        # Without an external GUID the entry ID remains the episode URL.
        if external_guid := getattr(item["post"], "external_guid", ""):
            item = {**item, "unique_id": external_guid}
        super().add_item_elements(handler, item)


class RssITunesFeedGenerator(PodcastIndexElements, RssFeed):
    def add_root_elements(self, handler: SimplerXMLGenerator) -> None:
        # Django's RSS generator always emits lastBuildDate, using the wall clock
        # for an empty feed. RSS allows the date to be omitted.
        add = handler.addQuickElement
        add("title", self.feed["title"])
        add("link", self.feed["link"])
        add("description", self.feed["description"])
        if (url := self.feed["feed_url"]) is not None:
            add("atom:link", attrs={"rel": "self", "href": url})
        if (language := self.feed["language"]) is not None:
            add("language", language)
        for category in self.feed["categories"]:
            add("category", category)
        if (copyright := self.feed["feed_copyright"]) is not None:
            add("copyright", copyright)

        blog = self.feed["blog"]
        date = self.latest_post_date() if self.items else blog.last_published_at or blog.first_published_at
        if date is not None:
            add("lastBuildDate", rfc2822_date(date))
        if (ttl := self.feed["ttl"]) is not None:
            add("ttl", ttl)
        self._add_itunes_root_elements(handler, include_legacy_build_date=False)

    def rss_attributes(self) -> dict[str, str]:
        rss_attrs = super().rss_attributes()
        rss_attrs.update(self.namespace_attributes())
        return rss_attrs


class PodcastFeed(RepositoryMixin):
    """
    A feed of podcasts for iTunes and other compatible podcatchers.
    """

    audio_format: str
    object: Podcast
    request: HtmxHttpRequest
    is_podcast: bool = True

    def items(self) -> list[Post]:
        # Both repository modes (and injected contexts) share this admission step.
        return _without_repeated_guids([post for post in super().items() if self.enclosure_format(post)])

    def set_audio_format(self, audio_format: str) -> None:
        if audio_format not in Audio.mime_lookup:
            raise Http404("unknown audio format")
        self.audio_format = audio_format

    def enclosure_format(self, item: Post) -> str:
        """Return the format of the file this feed offers for an episode, or an empty string to leave it out."""
        audio = cast(Episode, item).podcast_audio
        if audio is None:
            return ""
        if getattr(audio, self.audio_format):
            return self.audio_format
        if appsettings.CAST_FEED_ALL_EPISODES:
            return next((name for name, _file in audio.uploaded_audio_files), "")
        return ""

    def get_object(self, request: HttpRequest, *args: Any, **kwargs: Any) -> Podcast:
        self.set_audio_format(kwargs["audio_format"])

        slug = kwargs["slug"]
        blog = None
        if self.repository is not None:
            if not self.repository.used and isinstance(self.repository.blog, Podcast):
                blog = self.repository.blog
        if blog is None:
            blog = get_site_specific_unrestricted_page_or_404(Podcast, request, slug=slug)
        self.object = blog
        self.request = cast(HtmxHttpRequest, request)  # need request for item.serve(request) later on
        return self.object

    def link(self) -> str:
        if self.repository is not None:
            url = self.repository.blog_url
        else:
            url = self.object.get_full_url()
        return self._absolute_for_request(url)

    def title(self, _blog: Blog) -> str:
        return self.object.title

    def subtitle(self, blog: Blog) -> str:
        return blog.subtitle

    def categories(self, blog: Blog) -> tuple[str, ...]:
        if blog.keywords:
            return (blog.keywords.split(",")[0].strip(),)
        else:
            return ()

    def itunes_categories(self, blog: Blog) -> list[str]:
        return blog.itunes_categories.split(",")

    def item_title(self, item: Post) -> str:
        return item.title

    def item_enclosure_url(self, item: Post) -> str:
        # RSS needs a complete address; a local media storage only has the path.
        return self._absolute_for_request(item.get_enclosure_url(self.enclosure_format(item)))

    def item_enclosure_length(self, item: Post) -> int:
        return item.get_enclosure_size(self.enclosure_format(item))

    def item_enclosure_mime_type(self, item: Post) -> str:
        return Audio.mime_lookup[self.enclosure_format(item)]

    def item_keywords(self, item: Post) -> str:
        return item.keywords

    def feed_extra_kwargs(self, obj: Podcast) -> dict[str, Blog]:
        return {"blog": self.object}

    def item_extra_kwargs(self, item: Post) -> dict[str, Blog | Post]:
        return {"blog": self.object, "post": item}

    def get_feed(self, obj: Blog, request: HttpRequest) -> SyndicationFeed:
        feed = super().get_feed(obj, request)
        cast(_RequestAwareFeed, feed).request = request
        return feed


class AtomPodcastFeed(PodcastFeed):
    stylesheets = _feed_stylesheets
    feed_type = AtomITunesFeedGenerator

    def author_name(self, blog: Blog) -> str:
        return blog.author_name

    def author_email(self, blog: Blog) -> str | None:
        return blog.email

    def feed_guid(self, _blog: Blog) -> str:
        """Keep the Atom feed identity stable across allowed host aliases."""
        return cast(str, self.object.get_full_url())


class RssPodcastFeed(PodcastFeed):
    stylesheets = _feed_stylesheets
    feed_type = RssITunesFeedGenerator

    def item_guid(self, _post: Post) -> None:
        """ITunesElements can't add isPermaLink attr unless None is returned here."""
        return None

    def description(self, blog: Blog) -> str:
        return _feed_description(blog, self._absolute_for_request)
