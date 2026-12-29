import logging
import re
from html import unescape
from typing import Any, Literal, Union

from django.utils.html import strip_tags
from rest_framework import serializers

from cast.blog_index import create_blog_filterset
from cast.filters import date_facet_slug
from cast.media_derivation import save_audio_with_derivations, save_video_with_derivations

from ..models import Audio, Blog, Video
from ..storage_errors import is_transient_storage_error
from ..transcripts.podlove import podlove_contributors_from_data
from ..transcripts.public import public_podlove_data_for_audio

logger = logging.getLogger(__name__)


class VideoSerializer(serializers.HyperlinkedModelSerializer):
    url = serializers.HyperlinkedIdentityField(view_name="cast:api:video_detail")
    poster = serializers.ImageField(read_only=True, allow_empty_file=True)
    poster_thumbnail = serializers.ImageField(read_only=True, allow_empty_file=True)

    class Meta:
        model = Video
        fields = ("id", "url", "original", "poster", "poster_thumbnail")

    def create(self, validated_data: dict[str, Any]) -> Video:
        video = Video(**validated_data)
        save_video_with_derivations(video)
        return video


class AudioSerializer(serializers.HyperlinkedModelSerializer):
    url = serializers.HyperlinkedIdentityField(view_name="cast:api:audio_detail")
    podlove = serializers.HyperlinkedIdentityField(view_name="cast:api:audio_podlove_detail")

    class Meta:
        model = Audio
        fields = ("id", "name", "file_formats", "url", "podlove", "mp3")

    def create(self, validated_data: dict[str, Any]) -> Audio:
        audio = Audio(**validated_data)
        save_audio_with_derivations(audio)
        return audio


class AudioPodloveSerializer(serializers.HyperlinkedModelSerializer):
    version = serializers.SerializerMethodField()
    show = serializers.SerializerMethodField()
    audio = serializers.ListField()
    chapters = serializers.ListField()
    duration = serializers.CharField(source="duration_str")
    link = serializers.URLField(source="episode_url")
    transcripts = serializers.SerializerMethodField()
    contributors = serializers.SerializerMethodField()

    class Meta:
        model = Audio
        fields = (
            "version",
            "show",
            "title",
            "subtitle",
            "audio",
            "duration",
            "chapters",
            "link",
            "transcripts",
            "contributors",
        )

    def to_representation(self, instance: Audio) -> dict:
        # Load the Podlove transcript JSON once so the transcripts and
        # contributors fields share a single file read per response.
        episode = self._speaker_episode()
        self._podlove_data = self._load_podlove_data(instance, episode=episode)
        try:
            data = super().to_representation(instance)
            if (post := self.context.get("post")) is not None:
                # An editor's preview of an unpublished episode shows its latest authorized draft.
                post = self.context.get("speaker_episode") or post
                data["summary"] = post.teaser
                data["publicationDate"] = post.visible_date.isoformat()
                data["title"] = data["title"] or post.title
            return data
        finally:
            del self._podlove_data

    def get_show(self, _instance: Audio) -> dict:
        post = self.context.get("post")  # Get the Post object from the context
        if post is None:
            return {}
        episode = post.specific
        podcast = post.blog.specific
        # Keep word boundaries between rich-text blocks without splitting inline emphasis.
        description = re.sub(r"(</(?:p|div|h[1-6]|li|blockquote)>|<br\s*/?>)", r"\1 ", podcast.description, flags=re.I)
        summary = " ".join(unescape(strip_tags(description)).split())
        metadata = {
            "title": podcast.title,
            "subtitle": podcast.subtitle,
            "summary": summary or podcast.search_description,
            "link": podcast.full_url,
        }
        request = self.context.get("request")
        metadata["poster"] = episode.get_cover_image_poster_url(request=request, blog=podcast)
        return metadata

    @staticmethod
    def get_version(_instance: Audio) -> int:
        return 5

    def _load_podlove_data(self, instance: Audio, *, episode: Any | None = None) -> dict[str, Any]:
        """Return the public Podlove transcript JSON for ``instance``.

        Returns an empty dict when there is no transcript, no Podlove file, the
        file cannot be read from storage, or its content is not a JSON object.
        """
        try:
            return public_podlove_data_for_audio(instance, episode=episode)
        except Exception as exc:
            # The errors of S3 are no OSError.
            if not isinstance(exc, OSError) and not is_transient_storage_error(exc):
                raise
            # Without the rest of this response the player could not even play the audio.
            return {}

    def _podlove_data_for(self, instance: Audio) -> dict[str, Any]:
        """Return the Podlove JSON, reusing the per-response load when available."""
        cached = getattr(self, "_podlove_data", None)
        if cached is not None:
            return cached
        return self._load_podlove_data(instance, episode=self._speaker_episode())

    def _speaker_episode(self) -> Any | None:
        """Return the speaker-label context: an editor's draft preview episode, else the post."""
        speaker_episode = self.context.get("speaker_episode")
        if speaker_episode is not None:
            return speaker_episode
        post = self.context.get("post")
        return getattr(post, "specific", post)

    def get_transcripts(self, instance: Audio) -> list[dict]:
        """Return the Podlove transcript segments for the Podlove Web Player."""
        # maybe DOTe instead of Podlove or no transcript at all -> empty list
        return self._podlove_data_for(instance).get("transcripts", [])

    def get_contributors(self, instance: Audio) -> list[dict[str, str]]:
        """Return Podlove player contributors derived from transcript speaker labels.

        Podlove Web Player resolves a transcript segment's ``speaker`` id against
        the top-level ``contributors`` list and renders ``contributor.name``.
        Contributors are collected in first-appearance order from non-blank
        ``speaker`` and ``voice`` values; the raw label is used as both ``id``
        and ``name`` so it keeps matching the segment ``speaker`` id.
        """
        return podlove_contributors_from_data(self._podlove_data_for(instance))


class SimpleBlogSerializer(serializers.HyperlinkedModelSerializer):
    url = serializers.HyperlinkedIdentityField(view_name="cast:api:facet-counts-detail")

    class Meta:
        model = Blog
        fields = ("id", "url")


FacetName = Literal["date_facets", "category_facets", "tag_facets"]
FacetValueName = Literal["slug", "name", "count"]
FacetList = list[dict[FacetValueName, Union[str, int]]]
FacetCounts = dict[FacetName, FacetList]


class FacetCountSerializer(SimpleBlogSerializer):
    facet_counts = serializers.SerializerMethodField()

    class Meta:
        model = Blog
        fields = ("id", "url", "facet_counts")

    def get_facet_counts(self, instance: Blog) -> FacetCounts:
        """
        Facet counts have the following format:
        {
            "facet_name": [
                {
                    "slug": slug,
                    "name": name,
                    "count": count,
                },
            ],
        }
        """
        get_params = self.context["request"].GET.copy()
        filterset = create_blog_filterset(instance, get_params)

        def counts(name: FacetName) -> dict:
            # CAST_FILTERSET_FACETS may leave a facet out; its list stays empty then.
            return filterset.filters[name].facet_counts if name in filterset.filters else {}

        def options(name: Literal["category_facets", "tag_facets"]) -> FacetList:
            return [{"slug": slug, "name": label, "count": count} for slug, (label, count) in counts(name).items()]

        months = ((date_facet_slug(month), count) for month, count in counts("date_facets").items())
        return {
            "date_facets": [{"slug": slug, "name": slug, "count": count} for slug, count in months],
            "category_facets": options("category_facets"),
            "tag_facets": options("tag_facets"),
        }
