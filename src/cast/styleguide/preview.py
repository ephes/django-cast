"""Collect the template context of the styleguide from the seeded pages."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import urlparse

from django.utils.safestring import mark_safe
from wagtail.images.models import Image, Rendition

from cast import appsettings
from cast.filters import get_active_facets, has_active_filters
from cast.http_types import HtmxHttpRequest
from cast.models import (
    Blog,
    Episode,
    Gallery,
    Podcast,
    Post,
    Video,
)
from cast.models.image_renditions import (
    create_missing_renditions_for_images,
    create_missing_renditions_for_posts,
    get_obsolete_and_missing_rendition_strings,
)
from cast.models.repository import BlogIndexContext

from . import seed, themes
from .seed import StyleguideAssets, StyleguideMedia
from .themes import StyleguideTheme


@dataclass(frozen=True)
class StyleguideRemoteFile:
    url: str


@dataclass(frozen=True)
class StyleguideRemoteVideo:
    original: StyleguideRemoteFile
    poster: StyleguideRemoteFile | None = None

    def get_mime_type(self) -> str:
        path = urlparse(self.original.url).path.lower()
        if "." in path:
            ext = path.rsplit(".", 1)[-1]
        else:
            ext = ""
        return {
            "mp4": "video/mp4",
            "mov": "video/quicktime",
            "avi": "video/x-msvideo",
        }.get(ext, "video/mp4")


class StyleguideData:
    def __init__(
        self,
        *,
        blog: Blog,
        blog_repository: BlogIndexContext,
        media: StyleguideMedia,
        galleries: list[Gallery],
        posts: list[Post],
        podcast: Podcast,
        episode: Episode,
        podcast_repository: BlogIndexContext,
        transcript: dict[str, Any],
        video_url: str | None = None,
        video_poster_url: str | None = None,
    ) -> None:
        self.blog = blog
        self.blog_repository = blog_repository
        self.media = media
        self.galleries = galleries
        self.posts = posts
        self.podcast = podcast
        self.episode = episode
        self.podcast_repository = podcast_repository
        self.transcript = transcript
        self.video_url = video_url
        self.video_poster_url = video_poster_url


def build_styleguide_data(request: HtmxHttpRequest, *, assets: StyleguideAssets | None = None) -> StyleguideData:
    seed_data = seed.ensure_styleguide_seed_data(assets=assets)
    return StyleguideData(
        blog=seed_data.blog,
        blog_repository=BlogIndexContext.create_from_django_models(request, seed_data.blog),
        media=seed_data.media,
        galleries=seed_data.galleries,
        posts=seed_data.posts,
        podcast=seed_data.podcast,
        episode=seed_data.episode,
        podcast_repository=BlogIndexContext.create_from_django_models(request, seed_data.podcast),
        transcript=seed_data.transcript,
        video_url=seed_data.video_url,
        video_poster_url=seed_data.video_poster_url,
    )


def _styleguide_transcript_excerpt(data: dict[str, Any]) -> dict[str, Any]:
    max_segments = int(appsettings.CAST_STYLEGUIDE_TRANSCRIPT_EXCERPT_SEGMENTS)
    transcripts = list(data.get("transcripts", []))
    return {**data, "transcripts": transcripts[:max_segments]}


def _render_gallery_block(
    *,
    images: list[Image],
    repository: BlogIndexContext,
    template_base_dir: str,
    ensure_renditions: bool | None = None,
) -> str:
    from cast.blocks import GalleryBlockWithLayout

    if ensure_renditions is None:
        ensure_renditions = _styleguide_generate_renditions()
    gallery_repository = _styleguide_gallery_repository(
        repository,
        images,
        ensure_renditions=ensure_renditions,
    )
    block = GalleryBlockWithLayout()
    value = {"layout": "default", "gallery": images}
    html = block.render(value, context={"repository": gallery_repository, "template_base_dir": template_base_dir})
    return mark_safe(html)


def _styleguide_gallery_repository(
    repository: BlogIndexContext, images: list[Image], *, ensure_renditions: bool
) -> SimpleNamespace:
    if ensure_renditions:
        images_with_type = cast(Any, iter([("gallery", image) for image in images]))
        _, missing_renditions = get_obsolete_and_missing_rendition_strings(images_with_type)
        if missing_renditions:
            create_missing_renditions_for_images(missing_renditions)

    renditions_for_posts = dict(repository.renditions_for_posts)
    for image in images:
        renditions_for_posts[image.pk] = list(Rendition.objects.filter(image=image))

    return SimpleNamespace(renditions_for_posts=renditions_for_posts)


def _ensure_styleguide_gallery_blocks(
    galleries: list[Gallery],
    repository: BlogIndexContext,
    template_base_dir: str,
    limit: int | None = None,
    *,
    ensure_renditions: bool | None = None,
) -> list[str]:
    # Always render gallery blocks locally using our own templates so that
    # links point to optimised renditions instead of original uploads.
    gallery_blocks: list[str] = []
    for gallery in galleries:
        gallery_blocks.append(
            _render_gallery_block(
                images=list(gallery.images.all()),
                repository=repository,
                template_base_dir=template_base_dir,
                ensure_renditions=ensure_renditions,
            )
        )
    if limit is not None:
        return gallery_blocks[:limit]
    return gallery_blocks


def _styleguide_generate_renditions() -> bool:
    return bool(appsettings.CAST_STYLEGUIDE_GENERATE_RENDITIONS)


def styleguide_context(
    styleguide_data: StyleguideData,
    request: HtmxHttpRequest,
    template_base_dir: str,
    *,
    ensure_renditions: bool | None = None,
) -> dict[str, Any]:
    blog_repository = styleguide_data.blog_repository
    podcast_repository = styleguide_data.podcast_repository

    blog_repository.template_base_dir = template_base_dir
    podcast_repository.template_base_dir = template_base_dir

    pagination_context = blog_repository.pagination_context
    posts = styleguide_data.posts
    object_list = pagination_context.get("object_list") or posts
    media_post = _styleguide_find_media_post(posts, fallback=object_list[0])
    create_missing_renditions_for_posts(iter([media_post]))
    refreshed_renditions = Post.get_all_renditions_from_queryset([media_post])
    if refreshed_renditions:
        blog_repository.renditions_for_posts.update(refreshed_renditions)
    episode = styleguide_data.episode

    for page in [media_post, episode]:
        page.page_url = page.get_url(request=request) or page.url or "#"

    gallery_blocks = _ensure_styleguide_gallery_blocks(
        styleguide_data.galleries,
        blog_repository,
        template_base_dir,
        limit=1,
        ensure_renditions=ensure_renditions,
    )
    if styleguide_data.video_url:
        styleguide_video: Video | StyleguideRemoteVideo = StyleguideRemoteVideo(
            original=StyleguideRemoteFile(styleguide_data.video_url),
            poster=StyleguideRemoteFile(styleguide_data.video_poster_url)
            if styleguide_data.video_poster_url
            else None,
        )
    else:
        styleguide_video = styleguide_data.media.video
    transcript_excerpt = _styleguide_transcript_excerpt(styleguide_data.transcript)
    gallery_gap_text = (
        "This paragraph exists to stress test spacing between media groups and long-form text in real posts. "
        "It should be long enough to wrap across multiple lines on both desktop and mobile layouts, revealing "
        "whether the vertical rhythm feels balanced, the line height is comfortable, and the margins above and "
        "below a gallery block are consistent. The wording is intentionally verbose, similar to what you might "
        "find in a reflective blog entry or a narrative weeknote, where several sentences flow without headings "
        "or visual breaks. As you read, pay attention to how the paragraph hugs the gallery above it, how the "
        "first line aligns with the content grid, and how the last line resolves before the next gallery begins. "
        "If the space feels cramped, the images will appear stuck to the text. If it feels too loose, the layout "
        "will seem disconnected and sluggish. This block should make those issues obvious. It also tests how "
        "paragraph spacing behaves after image-heavy sections, whether margin collapsing creates surprises, and "
        "whether typography choices hold up when the copy is not just a short caption but a full paragraph with "
        "multiple clauses, varied sentence lengths, and natural pauses. Keep an eye on the line wrapping and the "
        "overall pacing of the page as you scroll from this text down to the next gallery."
    )

    context = {
        "blog": styleguide_data.blog,
        "page": media_post,
        "podcast": styleguide_data.podcast,
        "posts": pagination_context.get("object_list", posts),
        "filterset": blog_repository.filterset,
        "parameters": styleguide_data.blog.get_other_get_params(request.GET),
        "repository": blog_repository,
        "root_nav_links": blog_repository.root_nav_links,
        "styleguide_media_post": media_post,
        "styleguide_media_repository": blog_repository,
        "styleguide_gallery_blocks": gallery_blocks,
        "styleguide_gallery_gap_text": gallery_gap_text,
        "styleguide_audio": styleguide_data.media.audio,
        "styleguide_video": styleguide_video,
        "styleguide_episode": episode,
        "styleguide_episode_repository": podcast_repository,
        "styleguide_transcript": styleguide_data.transcript,
        "styleguide_transcript_excerpt": transcript_excerpt,
        "styleguide_comments_enabled": media_post.get_comments_are_enabled(styleguide_data.blog),
        "styleguide_episode_transcript_url": episode.get_transcript_url(),
        "active_facets": get_active_facets(blog_repository.filterset, request),
        "has_active_filters": has_active_filters(blog_repository.filterset, request),
    }
    context.update(pagination_context)
    return context


def styleguide_vue_payload(
    request: HtmxHttpRequest, theme: StyleguideTheme, context: dict[str, Any]
) -> dict[str, Any]:
    media_post = context.get("styleguide_media_post")
    episode = context.get("styleguide_episode")
    return {
        "styleguide_url": request.path,
        "theme_choices": theme.choices,
        "active_theme": theme.active,
        "active_label": theme.active_label,
        "warning": theme.warning,
        "query_params": themes.query_params_without_theme(request),
        "media_post_slug": getattr(media_post, "slug", ""),
        "episode_slug": getattr(episode, "slug", ""),
    }


def _styleguide_find_media_post(posts: list[Post], fallback: Post) -> Post:
    for candidate in posts:
        if (
            candidate.audios.exists()
            or candidate.galleries.exists()
            or candidate.images.exists()
            or candidate.videos.exists()
        ):
            return candidate
    return fallback
