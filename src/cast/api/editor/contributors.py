from __future__ import annotations

from typing import Any

from django.core.validators import URLValidator
from django.db import router, transaction
from django.db.models import Q
from rest_framework import serializers, status
from rest_framework.request import Request
from rest_framework.response import Response

from ...models import Contributor, ContributorLink
from ...models.contributors import CONTRIBUTOR_ROLE_CHOICES, CONTRIBUTOR_ROLE_GUEST
from ..pagination import StandardResultsSetPagination
from .errors import EditorPermissionDenied, EditorValidationError
from .media import _reject_unsupported_query_params
from .parsers import EditorJSONParser
from .views import EditorAPIView

MAX_CONTRIBUTOR_SLUG_FILTERS = 100
MAX_CONTRIBUTOR_SEARCH_LENGTH = 128


def serialize_contributor(contributor: Contributor) -> dict[str, Any]:
    return {
        "id": contributor.pk,
        "slug": contributor.slug,
        "display_name": contributor.display_name,
        "default_role": contributor.default_role,
        "visible": contributor.visible,
    }


class ContributorCreateSerializer(serializers.Serializer):
    display_name = serializers.CharField(max_length=128)
    slug = serializers.SlugField(max_length=50)
    default_role = serializers.ChoiceField(choices=CONTRIBUTOR_ROLE_CHOICES, default=CONTRIBUTOR_ROLE_GUEST)
    link = serializers.CharField(required=False, max_length=500, validators=[URLValidator(schemes=["http", "https"])])

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if isinstance(data, dict):
            errors = {}
            for key, value in data.items():
                if key not in self.fields:
                    errors[key] = ["Unsupported contributor field."]
                elif not isinstance(value, str):
                    errors[key] = ["Expected a string."]
            if errors:
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class ContributorListView(EditorAPIView):
    """List or create contributors that can be assigned to episodes.

    Mirrors the episode admin form, whose contributor select offers every
    contributor to anyone who may edit the episode. Private voice-reference data
    is never exposed.
    """

    required_scopes = {"GET": None, "POST": "write"}
    parser_classes = (EditorJSONParser,)
    pagination_class = StandardResultsSetPagination
    allowed_query_params = {"q", "slug", "page", "pageSize", "format"}

    def get(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        _reject_unsupported_query_params(request, self.allowed_query_params)
        slugs = list(dict.fromkeys(request.query_params.getlist("slug")))
        if len(slugs) > MAX_CONTRIBUTOR_SLUG_FILTERS:
            raise EditorValidationError(
                {
                    "slug": [
                        {"code": "too_many", "message": f"Use at most {MAX_CONTRIBUTOR_SLUG_FILTERS} distinct slugs."}
                    ]
                }
            )
        max_length = Contributor._meta.get_field("slug").max_length
        assert max_length is not None
        if any(len(slug) > max_length for slug in slugs):
            raise EditorValidationError(
                {"slug": [{"code": "max_length", "message": f"Each slug must be at most {max_length} characters."}]}
            )

        q = request.query_params.get("q", "").strip()
        if len(q) > MAX_CONTRIBUTOR_SEARCH_LENGTH:
            raise EditorValidationError(
                {"q": [{"code": "max_length", "message": f"Use at most {MAX_CONTRIBUTOR_SEARCH_LENGTH} characters."}]}
            )

        queryset = Contributor.objects.only("id", "slug", "display_name", "default_role", "visible")
        if q:
            queryset = queryset.filter(Q(display_name__icontains=q) | Q(slug__icontains=q))
        if slugs:
            queryset = queryset.filter(slug__in=slugs)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset.order_by("display_name", "id"), request, view=self)
        assert page is not None
        return paginator.get_paginated_response([serialize_contributor(contributor) for contributor in page])

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        if not request.user.has_perm("cast.add_contributor"):
            raise EditorPermissionDenied("You do not have permission to add contributors.")
        _reject_unsupported_query_params(request, {"format"})
        serializer = ContributorCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        defaults = dict(serializer.validated_data)
        slug = defaults.pop("slug")
        link = defaults.pop("link", None)
        alias = router.db_for_write(Contributor)
        with transaction.atomic(using=alias):
            contributor, created = Contributor.objects.using(alias).get_or_create(slug=slug, defaults=defaults)
            if created and link:
                ContributorLink.objects.using(alias).create(contributor=contributor, url=link, sort_order=0)
        return Response(
            serialize_contributor(contributor), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )
