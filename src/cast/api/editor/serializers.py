from __future__ import annotations

from typing import Any

from django.conf import settings
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail

from ...models.contributors import CONTRIBUTOR_ROLE_CHOICES

BODY_SECTIONS = ("overview", "detail")

# Column lengths of the page and tag models. PostgreSQL rejects longer values with a
# database error before the model validation of the revision runs.
PAGE_TEXT_MAX_LENGTH = 255
TAG_MAX_LENGTH = 100


def markdown_input_field() -> serializers.CharField:
    """Optional Markdown alternative to a body-section block list."""
    return serializers.CharField(required=False, allow_blank=True, trim_whitespace=False)


def validate_body_inputs(attrs: dict[str, Any], *, require_overview: bool) -> dict[str, Any]:
    """Allow either the block list or the Markdown input per body section, never both."""
    errors: dict[str, list[ErrorDetail]] = {}
    for section in BODY_SECTIONS:
        if section in attrs and f"{section}_markdown" in attrs:
            errors[f"{section}_markdown"] = [
                ErrorDetail(f"Send either '{section}' or '{section}_markdown', not both.", code="conflict")
            ]
    if require_overview and "overview" not in attrs and "overview_markdown" not in attrs:
        errors["overview"] = [ErrorDetail("This field is required.", code="required")]
    if errors:
        raise serializers.ValidationError(errors)
    return attrs


class PageSlugField(serializers.SlugField):
    """The slugs Wagtail's page form accepts: Unicode unless ``WAGTAIL_ALLOW_UNICODE_SLUGS`` is off."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(allow_unicode=getattr(settings, "WAGTAIL_ALLOW_UNICODE_SLUGS", True), **kwargs)


class ParentSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    title = serializers.CharField(read_only=True)
    type = serializers.CharField(read_only=True)
    api_url = serializers.CharField(read_only=True)


class ParentRefSerializer(serializers.Serializer):
    id = serializers.IntegerField()


class CoverImageSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    alt_text = serializers.CharField(required=False, allow_blank=True, default="", max_length=PAGE_TEXT_MAX_LENGTH)


class PostLookupSerializer(serializers.Serializer):
    parent = serializers.IntegerField(min_value=1)
    # Pages can keep a Unicode slug from before the setting was turned off.
    slug = serializers.SlugField(allow_unicode=True)


class PostCreateSerializer(serializers.Serializer):
    parent = ParentRefSerializer()
    title = serializers.CharField(max_length=PAGE_TEXT_MAX_LENGTH)
    slug = PageSlugField(required=False, max_length=PAGE_TEXT_MAX_LENGTH)
    seo_title = serializers.CharField(required=False, allow_blank=True, default="", max_length=PAGE_TEXT_MAX_LENGTH)
    search_description = serializers.CharField(required=False, allow_blank=True, default="")
    visible_date = serializers.DateTimeField(required=False)
    cover_image = CoverImageSerializer(required=False)
    tags = serializers.ListField(child=serializers.CharField(max_length=TAG_MAX_LENGTH), required=False, default=list)
    categories = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    # ``overview`` or ``overview_markdown`` is required; the block list is canonical.
    overview = serializers.ListField(required=False)
    overview_markdown = markdown_input_field()
    detail = serializers.ListField(required=False)
    detail_markdown = markdown_input_field()
    publish = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        return validate_body_inputs(attrs, require_overview=True)


class PostUpdateSerializer(serializers.Serializer):
    base_revision_id = serializers.IntegerField(required=False)
    require_unpublished = serializers.BooleanField(required=False, default=False)
    title = serializers.CharField(required=False, max_length=PAGE_TEXT_MAX_LENGTH)
    slug = PageSlugField(required=False, max_length=PAGE_TEXT_MAX_LENGTH)
    seo_title = serializers.CharField(required=False, allow_blank=True, max_length=PAGE_TEXT_MAX_LENGTH)
    search_description = serializers.CharField(required=False, allow_blank=True)
    visible_date = serializers.DateTimeField(required=False)
    cover_image = CoverImageSerializer(required=False, allow_null=True)
    tags = serializers.ListField(child=serializers.CharField(max_length=TAG_MAX_LENGTH), required=False)
    categories = serializers.ListField(child=serializers.IntegerField(), required=False)
    overview = serializers.ListField(required=False)
    overview_markdown = markdown_input_field()
    detail = serializers.ListField(required=False)
    detail_markdown = markdown_input_field()
    publish = serializers.BooleanField(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        return validate_body_inputs(attrs, require_overview=False)


class MediaRefSerializer(serializers.Serializer):
    """An ``{"id": <object id>}`` reference to a single media object."""

    id = serializers.IntegerField()


class EpisodeContributorRefSerializer(serializers.Serializer):
    """One ordered episode contributor assignment, referencing a ``Contributor`` by ``id`` or ``slug``."""

    id = serializers.IntegerField(required=False, min_value=1)
    slug = serializers.SlugField(required=False)
    role = serializers.ChoiceField(choices=CONTRIBUTOR_ROLE_CHOICES, required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if ("id" in attrs) == ("slug" in attrs):
            raise serializers.ValidationError(
                ErrorDetail("Reference a contributor by exactly one of 'id' or 'slug'.", code="required")
            )
        return attrs


def episode_metadata_fields() -> dict:
    """The episode-specific serializer fields, sourced from the model to avoid choice drift."""
    from ...models import Episode

    return {
        "podcast_audio": MediaRefSerializer(required=False, allow_null=True),
        "episode_number": serializers.IntegerField(required=False, allow_null=True, min_value=1),
        "episode_type": serializers.ChoiceField(choices=Episode.EpisodeType.choices, required=False, allow_blank=True),
        "season": MediaRefSerializer(required=False, allow_null=True),
        "keywords": serializers.CharField(required=False, allow_blank=True, max_length=PAGE_TEXT_MAX_LENGTH),
        "explicit": serializers.ChoiceField(choices=Episode.EXPLICIT_CHOICES, required=False),
        "block": serializers.BooleanField(required=False),
        "contributors": serializers.ListField(child=EpisodeContributorRefSerializer(), required=False),
    }


class EpisodeCreateSerializer(PostCreateSerializer):
    """Create payload for a draft ``Episode``: the post fields plus episode-specific metadata."""

    def get_fields(self) -> dict:
        return {**super().get_fields(), **episode_metadata_fields()}


class EpisodeUpdateSerializer(PostUpdateSerializer):
    """Update payload for a draft ``Episode``: the post fields plus episode-specific metadata."""

    def get_fields(self) -> dict:
        return {**super().get_fields(), **episode_metadata_fields()}
