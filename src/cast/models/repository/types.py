from typing import TYPE_CHECKING, TypeAlias, Union

from wagtail.images.models import Image, Rendition

if TYPE_CHECKING:
    from cast.models import Audio, Post, Transcript, Video

PostByID: TypeAlias = dict[int, "Post"]
PageUrlByID: TypeAlias = dict[int, str]
HasAudioByID: TypeAlias = dict[int, bool]
AudiosByPostID: TypeAlias = dict[int, set[int]]
AudioById: TypeAlias = dict[int, "Audio"]
TranscriptByAudioId: TypeAlias = dict[int, "Transcript"]
ChaptersByAudioId: TypeAlias = dict[int, list[dict[str, str]]]
VideosByPostID: TypeAlias = dict[int, set[int]]
VideoById: TypeAlias = dict[int, "Video"]
ImagesByPostID: TypeAlias = dict[int, set[int]]
CoverURLByPostID: TypeAlias = dict[int, str]
CoverAltByPostID: TypeAlias = dict[int, str]
ImageById: TypeAlias = dict[int, Image]
RenditionsForPosts: TypeAlias = dict[int, list[Rendition]]
LinkTuples: TypeAlias = list[tuple[str, str]]

# Per-post media lookup attached to ``Post._media_lookup`` so that template-facing
# blocks can resolve audio/video/image objects without extra queries. The string
# keys are exactly ``"audio"``, ``"video"`` and ``"image"``.
MediaLookup: TypeAlias = dict[str, dict[int, Union["Audio", "Video", Image]]]
