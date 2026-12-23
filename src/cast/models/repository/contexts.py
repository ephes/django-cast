from typing import TYPE_CHECKING, Any, Optional, cast

from django.contrib.auth import get_user_model
from django.db.models import QuerySet, prefetch_related_objects
from django.http import Http404, HttpRequest
from wagtail.images.models import Image
from wagtail.models import Site

from cast import appsettings
from cast.blog_index import (
    cover_image_context,
    create_blog_filterset,
    pagination_context,
    public_posts,
    published_posts_for_index,
    unfiltered_published_posts,
)

from .builders import _blog_url_from_referer, apply_cover_fallback, build_media_lookup
from .snapshot import (
    PostQuerySnapshot,
    _site_for_database,
    cache_page_url,
    cache_page_urls,
    clear_cached_page_urls,
    prime_page_links,
)
from .types import AudioById, ImageById, LinkTuples, RenditionsForPosts, VideoById

if TYPE_CHECKING:
    from cast.http_types import HtmxHttpRequest
    from cast.models import Audio, Blog, Episode, Post, Transcript


def root_navigation(site: Site | None, request: HttpRequest) -> LinkTuples:
    """Links to the public pages below the site root; only what the links need is loaded."""
    if site is None:
        return []
    pages = public_posts(site.root_page.get_children().using(site._state.db).live(), request)
    return [(page.get_url(), page.title) for page in pages.only("title", "url_path")]


def as_list_item(post: "Post", snapshot: PostQuerySnapshot) -> "Post":
    """Prepare a loaded post for the templates of lists and feeds.

    Its media come from the snapshot. Like on the detail page, ``owner`` carries nothing but the account name.
    """
    username = snapshot.owner_username_by_id[post.pk]
    post.owner = get_user_model()(username=username) if username else None
    post.page_url = snapshot.page_url_by_id[post.pk]
    post._media_lookup = build_media_lookup(
        post.pk,
        images_by_post_id=snapshot.images_by_post_id,
        videos_by_post_id=snapshot.videos_by_post_id,
        audios_by_post_id=snapshot.audios_by_post_id,
        images=snapshot.images,
        videos=snapshot.videos,
        audios=snapshot.audios,
    )
    return post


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
            # The lookups below read these relations several times and the renditions once per image.
            prefetch_related_objects([post], "audios", "videos", "images__renditions", "galleries__images__renditions")
            image_by_id = {image.pk: image for _, image in post.get_all_images()}
            audio_by_id = post.media_lookup.get("audio", {})
            video_by_id = post.media_lookup.get("video", {})
            if isinstance(post, Episode) and post.podcast_audio_id in audio_by_id:
                post.podcast_audio = audio_by_id[post.podcast_audio_id]
            prime_page_links([post])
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
        root_nav_links = root_navigation(site, request)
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


def feed_posts(blog: "Blog", *, is_podcast: bool, request: HttpRequest | None = None) -> QuerySet[Any]:
    """Return what the feeds of ``blog`` list, newest first: its posts, or its episodes with audio."""
    if not is_podcast:
        return limit_blog_feed_posts(unfiltered_published_posts(blog, request))
    from ..pages import Episode

    return (
        public_posts(Episode.objects.using(blog._state.db).live(), request)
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

    Constructed from Django models by ``create_from_django_models``.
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
        queryset_data.queryset = [
            as_list_item(queryset_data.post_by_id[post.pk], queryset_data) for post in queryset_data.queryset
        ]
        visible_dates = [post.visible_date for post in queryset_data.queryset]
        if visible_dates:
            # Avoid a lazy latest-post query when feed root metadata asks for lastBuildDate.
            blog._last_build_date = max(visible_dates)
        root_nav_links = root_navigation(site, request)
        prime_page_links(queryset_data.post_by_id.values())

        return cls(
            site=site,
            blog=blog,
            queryset_data=queryset_data,
            template_base_dir=template_base_dir,
            root_nav_links=root_nav_links,
            blog_url=blog.get_url(request=request, current_site=site),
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
    context, queryset data, and navigation links. Constructed from
    Django models by ``create_from_django_models``.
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

    @classmethod
    def create_from_django_models(cls, request: HttpRequest, blog: "Blog") -> "BlogIndexContext":
        """Build a ``BlogIndexContext`` from a blog and the current request."""
        # The page-link cache is request-scoped and repopulated by this repository.
        clear_cached_page_urls()
        get_params = request.GET.copy()
        site = _site_for_database(Site.find_for_request(request) or blog.get_site(), blog._state.db)
        root_nav_links = root_navigation(site, request)
        template_base_dir = blog.get_template_base_dir(cast("HtmxHttpRequest", request))
        filterset = create_blog_filterset(blog, get_params, request)
        pagination = pagination_context(published_posts_for_index(filterset.qs), get_params)
        # Rebuild the form on next use: the page shows a facet group even while it has no post.
        filterset.__dict__.pop("_form", None)
        blog_cover_context = cover_image_context(blog)
        queryset_data = PostQuerySnapshot.create_from_post_queryset(
            request=request, site=site, queryset=pagination["object_list"], for_feed=False
        )
        posts = [as_list_item(queryset_data.post_by_id[post.pk], queryset_data) for post in queryset_data.queryset]
        for post in posts:
            post.cover_image_url, post.cover_alt_text_display = apply_cover_fallback(
                queryset_data.cover_by_post_id[post.pk],
                queryset_data.cover_alt_by_post_id[post.pk],
                blog_cover_context["cover_image_url"],
                blog_cover_context["cover_alt_text"],
            )
        queryset_data.queryset = pagination["object_list"] = posts
        use_audio_player = any(queryset_data.has_audio_by_id.values())
        prime_page_links(posts)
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
