"""Repository pattern for efficient data fetching and rendering."""

from .builders import apply_cover_fallback
from .contexts import (
    BlogIndexContext,
    EpisodeFeedContext,
    FeedContext,
    PostDetailContext,
    feed_posts,
    limit_blog_feed_posts,
    reload_feed_page,
)
from .snapshot import PostQuerySnapshot, cache_page_url
from .types import (
    AudioById,
    AudiosByPostID,
    ChaptersByAudioId,
    CoverAltByPostID,
    CoverURLByPostID,
    HasAudioByID,
    ImageById,
    ImagesByPostID,
    LinkTuples,
    PageUrlByID,
    PostByID,
    RenditionsForPosts,
    TranscriptByAudioId,
    VideoById,
    VideosByPostID,
)

__all__ = [
    "AudioById",
    "AudiosByPostID",
    "BlogIndexContext",
    "ChaptersByAudioId",
    "CoverAltByPostID",
    "CoverURLByPostID",
    "EpisodeFeedContext",
    "FeedContext",
    "HasAudioByID",
    "ImageById",
    "ImagesByPostID",
    "LinkTuples",
    "PageUrlByID",
    "PostByID",
    "PostDetailContext",
    "PostQuerySnapshot",
    "RenditionsForPosts",
    "TranscriptByAudioId",
    "VideoById",
    "VideosByPostID",
    "apply_cover_fallback",
    "cache_page_url",
    "feed_posts",
    "limit_blog_feed_posts",
    "reload_feed_page",
]
