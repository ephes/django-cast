from collections.abc import Mapping
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Optional, TypeVar, cast

from django.contrib.auth import get_user_model
from django.db.models import QuerySet
from django.http import Http404, HttpRequest
from wagtail.images.models import Image
from wagtail.models import Site

from cast import appsettings
from cast.blog_index import (
    cover_image_context,
    create_blog_filterset,
    create_cached_blog_filterset,
    pagination_context,
    public_posts,
    published_posts_for_index,
    unfiltered_published_posts,
)

from .builders import _blog_url_from_referer, apply_cover_fallback, build_media_lookup, data_for_blog_cachable
from .serialization import (
    _model_from_data,
    deserialize_audio,
    deserialize_blog,
    deserialize_episode,
    deserialize_image,
    deserialize_post,
    deserialize_renditions,
    deserialize_transcript,
    deserialize_video,
)
from .snapshot import (
    PostQuerySnapshot,
    _site_for_database,
    cache_page_url,
    cache_page_urls,
    clear_cached_page_urls,
)
from .types import AudioById, CachableBlogData, ChaptersByAudioId, ImageById, LinkTuples, RenditionsForPosts, VideoById

if TYPE_CHECKING:
    from cast.http_types import HtmxHttpRequest
    from cast.models import Audio, Blog, Episode, Post, Transcript


_Value = TypeVar("_Value")


def _int_keyed(mapping: Mapping[Any, _Value]) -> dict[int, _Value]:
    """Return a copy of a serialized map with integer primary-key keys."""
    result = {}
    for key, value in mapping.items():
        if type(key) is not int and not (isinstance(key, str) and key.isascii() and key.isdecimal()):
            raise ValueError("Invalid cached primary key.")
        identity = int(key)
        if not 0 < identity <= 2**63 - 1 or str(identity) != str(key) or identity in result:
            raise ValueError("Invalid or duplicate cached primary key.")
        result[identity] = value
    return result


def _feed_alternates(request: HttpRequest, blog: "Blog") -> dict[str, Any] | None:
    """Compute feed discovery links with the repository, so rendering needs no query."""
    from cast.site_lookup import public_feed_alternates  # site_lookup imports the models package

    return public_feed_alternates(request, blog)


class PostDetailContext:
    """Container for data needed to render a single post detail page.

    Holds template directory, navigation links, comment settings, media
    lookups, renditions, and cover image data. Created either from live
    Django models (``create_from_django_models``) or derived from a
    ``FeedContext`` via ``get_post_detail_repository``.
    """

    def __init__(
        self,
        *,
        post_id: int,
        template_base_dir: str,
        blog: "Blog",
        root_nav_links: LinkTuples,
        comments_are_enabled: bool,
        has_audio: bool,
        page_url: str,
        absolute_page_url: str,
        owner_username: str,
        blog_url: str,
        cover_image_url: str,
        cover_alt_text: str,
        audio_by_id: AudioById,
        video_by_id: VideoById,
        image_by_id: ImageById,
        renditions_for_posts: RenditionsForPosts,
        episode_contributors: list[Any] | None = None,
        feed_alternates: dict[str, Any] | None = None,
    ):
        self.post_id = post_id
        self.template_base_dir = template_base_dir
        self.blog = blog
        self.root_nav_links = root_nav_links
        self.comments_are_enabled = comments_are_enabled
        self.has_audio = has_audio
        self.page_url = page_url
        self.absolute_page_url = absolute_page_url
        self.owner_username = owner_username
        self.blog_url = blog_url
        self.cover_image_url = cover_image_url
        self.cover_alt_text = cover_alt_text
        self.audio_by_id = audio_by_id
        self.video_by_id = video_by_id
        self.image_by_id = image_by_id
        self.renditions_for_posts = renditions_for_posts
        self.episode_contributors = episode_contributors
        self.feed_alternates = feed_alternates

        cache_page_url(post_id, page_url, absolute_page_url)

    @classmethod
    def create_from_django_models(
        cls, request: HttpRequest, post: "Post", *, preview: bool = False
    ) -> "PostDetailContext":
        """Build a ``PostDetailContext`` from a live post and the current request."""
        # The page-link cache is request-scoped and repopulated by repository construction.
        clear_cached_page_urls()
        blog = post.blog
        owner_username = ""
        if post.owner is not None:
            owner_username = post.owner.username
        from ..pages import Episode

        if preview:
            from cast.preview_media import PreviewMedia

            media = PreviewMedia.from_post(post)
            image_by_id, audio_by_id, video_by_id = media.images, media.audios, media.videos
            renditions = media.renditions
            has_audio = bool(audio_by_id) or (isinstance(post, Episode) and post.podcast_audio is not None)
        else:
            image_by_id = {image.pk: image for _, image in post.get_all_images()}
            audio_by_id = post.media_lookup.get("audio", {})
            video_by_id = post.media_lookup.get("video", {})
            renditions = post.get_all_renditions_from_queryset([post])
            has_audio = post.has_audio
        cover_image_url = ""
        if post.cover_image is not None:
            cover_image_url = cast(Image, post.cover_image).file.url

        episode_contributors = None
        if isinstance(post, Episode):
            episode_contributors = post.visible_contributor_assignments
            for assignment in episode_contributors:
                assignment.get_avatar_rendition_url()
        if hasattr(post, "get_transcript_or_none"):
            # Prime the podcast audio/transcript cache for no-query repository rendering.
            post.get_transcript_or_none()
        # Like the other builders, navigate from the root page of the request's site.
        site = _site_for_database(Site.find_for_request(request) or blog.get_site(), post._state.db)
        root_nav_links: LinkTuples = []
        if site is not None:
            root_nav_links = [
                (p.get_url(), p.title)
                for p in public_posts(site.root_page.get_children().using(site._state.db).live())
            ]
        return cls(
            post_id=post.pk,
            template_base_dir=post.get_template_base_dir(request),
            blog=blog,
            comments_are_enabled=post.get_comments_are_enabled(blog),
            root_nav_links=root_nav_links,
            has_audio=has_audio,
            page_url=post.get_url(request=request),
            absolute_page_url=cast(str, post.get_full_url(request=request)),
            owner_username=owner_username,
            blog_url=_blog_url_from_referer(request, blog.get_url(request=request)),
            cover_image_url=cover_image_url,
            cover_alt_text=post.cover_alt_text,
            audio_by_id=audio_by_id,
            video_by_id=video_by_id,
            image_by_id=image_by_id,
            renditions_for_posts=renditions,
            episode_contributors=episode_contributors,
            feed_alternates=_feed_alternates(request, blog),
        )


class EpisodeFeedContext:
    """Container for per-episode data in a podcast RSS feed.

    Holds the podcast audio file and its optional transcript, used when
    rendering ``<enclosure>`` and ``<podcast:transcript>`` elements.
    """

    def __init__(
        self,
        *,
        podcast_audio: "Audio",
        transcript: Optional["Transcript"],
        chapters: list[dict[str, str]],
    ) -> None:
        self.podcast_audio = podcast_audio
        self.transcript = transcript
        self.chapters = chapters


def limit_blog_feed_posts(post_queryset: QuerySet["Post"]) -> QuerySet["Post"]:
    """Keep only the newest ``CAST_BLOG_FEED_ITEM_LIMIT`` posts of a blog feed queryset.

    The newest IDs are selected first, so the limited queryset can still be
    filtered and prefetched. ``None`` keeps the complete archive.
    """
    limit = appsettings.CAST_BLOG_FEED_ITEM_LIMIT
    if limit is None:
        return post_queryset
    newest_ids = list(post_queryset.order_by("-visible_date", "-pk").values_list("pk", flat=True)[:limit])
    return post_queryset.filter(pk__in=newest_ids)


def reload_feed_page(blog: "Blog", *, using: str | None = None) -> None:
    """Reload a possibly outdated feed page, which may have been deleted since the request looked it up."""
    try:
        blog.refresh_from_db(using=using)
    except blog.DoesNotExist as exc:
        raise Http404("The selected feed page no longer exists.") from exc


def feed_posts(blog: "Blog", *, is_podcast: bool) -> QuerySet[Any]:
    """Return what the feeds of ``blog`` list, newest first: its posts, or its episodes with audio."""
    if not is_podcast:
        return limit_blog_feed_posts(unfiltered_published_posts(blog))
    from ..pages import Episode

    return (
        public_posts(Episode.objects.using(blog._state.db).live())
        .descendant_of(blog)
        .select_related("podcast_audio__transcript", "season")
        .filter(podcast_audio__isnull=False)
        .order_by("-visible_date", "-pk")
    )


class FeedContext:
    """Container for data needed to render an RSS or Atom feed.

    Holds the blog, site, queryset data, and navigation links. Provides
    helpers to derive a ``PostDetailContext`` or
    ``EpisodeFeedContext`` for individual items in the feed.

    Can be constructed from live Django models
    (``create_from_django_models``) or from a previously serialized
    cachable dict (``create_from_cachable_data``).
    """

    def __init__(
        self,
        *,  # no positional arguments
        template_base_dir: str = "bootstrap4",
        site: Site | None,
        blog: "Blog",
        blog_url: str,
        queryset_data: PostQuerySnapshot,
        root_nav_links: LinkTuples,
        used: bool = False,
    ):
        self.site = site
        self.blog = blog
        self.blog_url = blog_url
        self.template_base_dir = template_base_dir
        self.root_nav_links = root_nav_links
        self.queryset_data = queryset_data
        self.page_url_by_id = queryset_data.page_url_by_id
        self.absolute_page_url_by_id = queryset_data.absolute_page_url_by_id
        self.renditions_for_posts = queryset_data.renditions_for_posts
        self.image_by_id = queryset_data.images
        self.post_by_id = queryset_data.post_by_id
        self.owner_username_by_id = queryset_data.owner_username_by_id
        self.has_audio_by_id = queryset_data.has_audio_by_id
        self.videos = queryset_data.videos
        self.audios = queryset_data.audios
        self.audios_by_post_id = queryset_data.audios_by_post_id
        self.used = used
        self.post_queryset = queryset_data.queryset

        cache_page_urls(self.page_url_by_id, self.absolute_page_url_by_id)

    @classmethod
    def create_from_django_models(
        cls,
        *,
        request: HttpRequest,
        blog: "Blog",
        template_base_dir: str = "bootstrap4",
        post_queryset: QuerySet["Post"],
    ) -> "FeedContext":
        """Build a ``FeedContext`` from live Django models and a post queryset."""
        # The page-link cache is request-scoped and repopulated by this repository.
        clear_cached_page_urls()
        site = _site_for_database(Site.find_for_request(request), post_queryset.db)
        queryset_data = PostQuerySnapshot.create_from_post_queryset(request=request, site=site, queryset=post_queryset)
        visible_dates = [post.visible_date for post in queryset_data.queryset]
        if visible_dates:
            # Avoid a lazy latest-post query when feed root metadata asks for lastBuildDate.
            blog._last_build_date = max(visible_dates)
        root_nav_links: LinkTuples = []
        if site is not None:
            root_nav_links = [
                (p.get_url(), p.title)
                for p in public_posts(site.root_page.get_children().using(site._state.db).live())
            ]
        for post in queryset_data.queryset:
            post._media_lookup = build_media_lookup(
                post.pk,
                images_by_post_id=queryset_data.images_by_post_id,
                videos_by_post_id=queryset_data.videos_by_post_id,
                audios_by_post_id=queryset_data.audios_by_post_id,
                images=queryset_data.images,
                videos=queryset_data.videos,
                audios=queryset_data.audios,
            )

        return cls(
            site=site,
            blog=blog,
            queryset_data=queryset_data,
            template_base_dir=template_base_dir,
            root_nav_links=root_nav_links,
            blog_url=blog.get_url(request=request, current_site=site),
        )

    @staticmethod
    def data_for_feed_cachable(
        *,
        request: HttpRequest,
        blog: "Blog",
        is_podcast: bool = False,
    ) -> "CachableBlogData":
        reload_feed_page(blog)
        post_queryset = feed_posts(blog, is_podcast=is_podcast)
        data = data_for_blog_cachable(request=request, blog=blog, post_queryset=post_queryset, is_paginated=False)
        data["blog_url"] = blog.get_url(request=request)
        return data

    @classmethod
    def create_from_cachable_data(
        cls,
        *,
        data: CachableBlogData,
    ) -> "FeedContext":
        """
        This method recreates usable models from the cachable data.
        """
        # The page-link cache is request-scoped and repopulated by this repository.
        clear_cached_page_urls()
        site = _model_from_data(Site, data["site"])
        blog = deserialize_blog(data["blog"])
        if (last_build_date := data.get("last_build_date")) is not None:
            blog._last_build_date = last_build_date
        template_base_dir = data["template_base_dir"]
        post_by_id = {}
        for raw_post_pk, post_data in data["post_by_id"].items():
            post_pk = int(raw_post_pk)
            if post_data["type"] == "episode":
                post_by_id[post_pk] = deserialize_episode(post_data)
            else:
                post_by_id[post_pk] = deserialize_post(post_data)
        post_queryset = [post_by_id[int(post_pk)] for post_pk in data["posts"]]
        audios = {
            audio_pk: deserialize_audio(audio_data) for audio_pk, audio_data in _int_keyed(data["audios"]).items()
        }
        images = {
            image_pk: deserialize_image(image_data) for image_pk, image_data in _int_keyed(data["images"]).items()
        }
        videos = {
            video_pk: deserialize_video(video_data) for video_pk, video_data in _int_keyed(data["videos"]).items()
        }
        podcast_audios = {
            episode_pk: deserialize_audio(audio_data)
            for episode_pk, audio_data in _int_keyed(data.get("podcast_audio_by_episode_id", {})).items()
        }
        transcripts = {
            audio_pk: deserialize_transcript(transcript_data)
            for audio_pk, transcript_data in _int_keyed(data.get("transcripts", {})).items()
        }
        chapters: ChaptersByAudioId = {int(audio_pk): marks for audio_pk, marks in data.get("chapters", {}).items()}

        renditions_for_posts = deserialize_renditions(_int_keyed(data["renditions_for_posts"]))
        audios_by_post_id = _int_keyed(data["audios_by_post_id"])
        videos_by_post_id = _int_keyed(data["videos_by_post_id"])
        images_by_post_id = _int_keyed(data["images_by_post_id"])
        owner_username_by_id = _int_keyed(data["owner_username_by_id"])
        has_audio_by_id = _int_keyed(data["has_audio_by_id"])
        page_url_by_id = _int_keyed(data["page_url_by_id"])
        absolute_page_url_by_id = _int_keyed(data["absolute_page_url_by_id"])
        cover_by_post_id = _int_keyed(data["cover_by_post_id"])
        cover_alt_by_post_id = _int_keyed(data["cover_alt_by_post_id"])

        user_model = get_user_model()
        for post in post_queryset:
            post._media_lookup = build_media_lookup(
                post.pk,
                images_by_post_id=images_by_post_id,
                videos_by_post_id=videos_by_post_id,
                audios_by_post_id=audios_by_post_id,
                images=images,
                videos=videos,
                audios=audios,
            )
            username = owner_username_by_id[post.pk]
            post.owner = user_model(username=username) if username else None
            post.page_url = page_url_by_id[post.pk]

        queryset_data = PostQuerySnapshot(
            post_queryset=post_queryset,
            post_by_id=post_by_id,
            audios=audios,
            images=images,
            videos=videos,
            audios_by_post_id=audios_by_post_id,
            podcast_audio_by_episode_id=podcast_audios,
            transcript_by_audio_id=transcripts,
            chapters_by_audio_id=chapters,
            videos_by_post_id=videos_by_post_id,
            images_by_post_id=images_by_post_id,
            owner_username_by_id=owner_username_by_id,
            has_audio_by_id=has_audio_by_id,
            renditions_for_posts=renditions_for_posts,
            page_url_by_id=page_url_by_id,
            absolute_page_url_by_id=absolute_page_url_by_id,
            cover_by_post_id=cover_by_post_id,
            cover_alt_by_post_id=cover_alt_by_post_id,
        )
        root_nav_links = data["root_nav_links"]
        return cls(
            site=site,
            blog=blog,
            blog_url=data["blog_url"],
            template_base_dir=template_base_dir,
            queryset_data=queryset_data,
            root_nav_links=root_nav_links,
        )

    def get_post_detail_repository(self, post: "Post") -> PostDetailContext:
        """Derive a ``PostDetailContext`` for a single post from this feed's data."""
        from ..pages import Episode

        post_id = post.pk if post.pk is not None else post.id
        blog = self.blog
        episode_contributors = post.visible_contributor_assignments if isinstance(post, Episode) else None
        return PostDetailContext(
            post_id=post_id,
            template_base_dir=self.template_base_dir,
            blog=blog,
            root_nav_links=self.root_nav_links,
            comments_are_enabled=post.get_comments_are_enabled(blog),
            has_audio=self.has_audio_by_id[post_id],
            page_url=self.page_url_by_id[post_id],
            absolute_page_url=self.absolute_page_url_by_id[post_id],
            owner_username=self.owner_username_by_id[post_id],
            blog_url=self.blog_url,
            audio_by_id=self.audios,
            video_by_id=self.videos,
            image_by_id=self.image_by_id,
            renditions_for_posts=self.renditions_for_posts,
            cover_image_url=self.queryset_data.cover_by_post_id.get(post_id, ""),
            cover_alt_text=self.queryset_data.cover_alt_by_post_id.get(post_id, ""),
            episode_contributors=episode_contributors,
        )

    def get_episode_feed_detail_repository(self, episode: "Episode") -> EpisodeFeedContext:
        """Derive an ``EpisodeFeedContext`` for a single episode from this feed's data."""
        episode_id = episode.pk if episode.pk is not None else episode.id
        podcast_audio = self.queryset_data.podcast_audio_by_episode_id[episode_id]
        transcript = self.queryset_data.transcript_by_audio_id.get(podcast_audio.id, None)
        chapters = self.queryset_data.chapters_by_audio_id.get(podcast_audio.id, [])
        return EpisodeFeedContext(
            podcast_audio=podcast_audio,
            transcript=transcript,
            chapters=chapters,
        )


class BlogIndexContext:
    """Container for data needed to render a paginated blog index page.

    Holds the blog, filterset (date/category/tag facets), pagination
    context, queryset data, and navigation links. Constructed either
    from live Django models (``create_from_django_models``) or from
    a cachable dict (``create_from_cachable_data``).
    """

    def __init__(
        self,
        *,
        template_base_dir: str,
        blog: "Blog",
        filterset: Any,
        queryset_data: PostQuerySnapshot,
        pagination_context: dict[str, Any],
        root_nav_links: LinkTuples,
        use_audio_player: bool = False,
        feed_alternates: dict[str, Any] | None = None,
    ):
        self.template_base_dir = template_base_dir
        self.blog = blog
        self.filterset = filterset
        self.pagination_context = pagination_context
        self.root_nav_links = root_nav_links
        self.use_audio_player = use_audio_player
        self.feed_alternates = feed_alternates
        # queryset data
        self.queryset_data = queryset_data
        self.renditions_for_posts = queryset_data.renditions_for_posts
        self.image_by_id = queryset_data.images
        self.post_by_id = queryset_data.post_by_id
        self.owner_username_by_id = queryset_data.owner_username_by_id
        self.has_audio_by_id = queryset_data.has_audio_by_id
        self.video_by_id = queryset_data.videos
        self.audio_by_id = queryset_data.audios
        self.audios_by_post_id = queryset_data.audios_by_post_id
        self.post_queryset = queryset_data.queryset
        self.page_url_by_id = queryset_data.page_url_by_id
        self.absolute_page_url_by_id = queryset_data.absolute_page_url_by_id

        cache_page_urls(self.page_url_by_id, self.absolute_page_url_by_id)

    @staticmethod
    def data_for_blog_index_cachable(
        *,
        request: HttpRequest,
        blog: "Blog",
    ) -> "CachableBlogData":
        return data_for_blog_cachable(request=request, blog=blog, is_paginated=True, post_queryset=None)

    @classmethod
    def create_from_cachable_data(
        cls,
        *,
        data: CachableBlogData,
    ) -> "BlogIndexContext":
        """
        This method recreates usable models from the cachable data.
        """
        data = deepcopy(data)
        data["post_by_id"] = _int_keyed(data["post_by_id"])
        data["audios"] = _int_keyed(data["audios"])
        data["images"] = _int_keyed(data["images"])
        data["videos"] = _int_keyed(data["videos"])
        data["renditions_for_posts"] = _int_keyed(data["renditions_for_posts"])
        data["images_by_post_id"] = _int_keyed(data["images_by_post_id"])
        data["videos_by_post_id"] = _int_keyed(data["videos_by_post_id"])
        data["audios_by_post_id"] = _int_keyed(data["audios_by_post_id"])
        data["owner_username_by_id"] = _int_keyed(data["owner_username_by_id"])
        data["page_url_by_id"] = _int_keyed(data["page_url_by_id"])
        data["absolute_page_url_by_id"] = _int_keyed(data["absolute_page_url_by_id"])
        data["cover_by_post_id"] = _int_keyed(data["cover_by_post_id"])
        data["cover_alt_by_post_id"] = _int_keyed(data["cover_alt_by_post_id"])
        data["has_audio_by_id"] = _int_keyed(data["has_audio_by_id"])
        # The page-link cache is request-scoped and repopulated by this repository.
        clear_cached_page_urls()
        template_base_dir = data["template_base_dir"]

        post_by_id = {}
        blog_cover_image_url = data.get("blog_cover_image_url", "")
        blog_cover_alt_text = data.get("blog_cover_alt_text", "")
        for post_pk, post_data in data["post_by_id"].items():
            if post_data["type"] == "episode":
                post_by_id[post_pk] = deserialize_episode(post_data)
            else:
                post_by_id[post_pk] = deserialize_post(post_data)
        post_queryset = [post_by_id[post_pk] for post_pk in data["posts"]]
        pagination_context = data["pagination_context"]
        pagination_context["object_list"] = post_queryset
        audios = {audio_pk: deserialize_audio(audio_data) for audio_pk, audio_data in data["audios"].items()}
        images = {image_pk: deserialize_image(image_data) for image_pk, image_data in data["images"].items()}
        videos = {video_pk: deserialize_video(video_data) for video_pk, video_data in data["videos"].items()}

        renditions_for_posts = deserialize_renditions(data["renditions_for_posts"])

        user_model = get_user_model()
        use_audio_player = False
        for post in post_queryset:
            post._media_lookup = build_media_lookup(
                post.pk,
                images_by_post_id=data["images_by_post_id"],
                videos_by_post_id=data["videos_by_post_id"],
                audios_by_post_id=data["audios_by_post_id"],
                images=images,
                videos=videos,
                audios=audios,
            )
            username = data["owner_username_by_id"][post.pk]
            post.owner = user_model(username=username) if username else None
            post.page_url = data["page_url_by_id"][post.pk]
            cover_image_url = data["cover_by_post_id"].get(post.pk, "")
            cover_alt_text = data["cover_alt_by_post_id"].get(post.pk, "")
            cover_image_url, cover_alt_text = apply_cover_fallback(
                cover_image_url, cover_alt_text, blog_cover_image_url, blog_cover_alt_text
            )
            post.cover_image_url = cover_image_url
            post.cover_alt_text_display = cover_alt_text

            if data["has_audio_by_id"][post.pk]:
                use_audio_player = True

        queryset_data = PostQuerySnapshot(
            post_queryset=post_queryset,
            post_by_id=post_by_id,
            audios=audios,
            images=images,
            videos=videos,
            audios_by_post_id=data["audios_by_post_id"],
            podcast_audio_by_episode_id={},  # not needed for blog
            transcript_by_audio_id={},  # not needed for blog
            chapters_by_audio_id={},  # not needed for blog
            videos_by_post_id=data["videos_by_post_id"],
            images_by_post_id=data["images_by_post_id"],
            owner_username_by_id=data["owner_username_by_id"],
            has_audio_by_id=data["has_audio_by_id"],
            renditions_for_posts=renditions_for_posts,
            page_url_by_id=data["page_url_by_id"],
            absolute_page_url_by_id=data["absolute_page_url_by_id"],
            cover_by_post_id=data["cover_by_post_id"],
            cover_alt_by_post_id=data["cover_alt_by_post_id"],
        )
        root_nav_links = data["root_nav_links"]

        filterset = create_cached_blog_filterset(data["filterset"])

        blog = deserialize_blog(data["blog"])
        if (last_build_date := data.get("last_build_date")) is not None:
            blog._last_build_date = last_build_date

        return cls(
            blog=blog,
            template_base_dir=template_base_dir,
            filterset=filterset,
            pagination_context=pagination_context,
            queryset_data=queryset_data,
            root_nav_links=root_nav_links,
            use_audio_player=use_audio_player,
            feed_alternates=data.get("feed_alternates"),
        )

    @classmethod
    def create_from_django_models(cls, request: HttpRequest, blog: "Blog") -> "BlogIndexContext":
        """Build a ``BlogIndexContext`` from a blog and the current request."""
        # The page-link cache is request-scoped and repopulated by this repository.
        clear_cached_page_urls()
        get_params = request.GET.copy()
        filterset = create_blog_filterset(blog, get_params)
        pagination = pagination_context(published_posts_for_index(filterset.qs), get_params)
        use_audio_player = False
        blog_cover_context = cover_image_context(blog)
        for post in pagination["object_list"]:
            post.page_url = post.get_url(request)
            cover_image_url = ""
            if post.cover_image is not None:
                cover_image_url = cast(Image, post.cover_image).file.url
            cover_alt_text = post.cover_alt_text
            cover_image_url, cover_alt_text = apply_cover_fallback(
                cover_image_url,
                cover_alt_text,
                blog_cover_context["cover_image_url"],
                blog_cover_context["cover_alt_text"],
            )
            post.cover_image_url = cover_image_url
            post.cover_alt_text_display = cover_alt_text
            if post.has_audio:
                use_audio_player = True
        template_base_dir = blog.get_template_base_dir(cast("HtmxHttpRequest", request))
        root_nav_links = []
        site = _site_for_database(blog.get_site(), blog._state.db)
        if site is not None:
            for page in public_posts(site.root_page.get_children().using(site._state.db).live()):
                root_nav_links.append((page.get_url(request), page.title))
        queryset_data = PostQuerySnapshot.create_from_post_queryset(
            request=request, site=site, queryset=pagination["object_list"]
        )
        return cls(
            blog=blog,
            filterset=filterset,
            pagination_context=pagination,
            template_base_dir=template_base_dir,
            use_audio_player=use_audio_player,
            root_nav_links=root_nav_links,
            queryset_data=queryset_data,
            feed_alternates=_feed_alternates(request, blog),
        )
