import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, TypedDict, cast

from django.core import validators
from django.core.exceptions import ValidationError
from django.db import connections, models, transaction
from rest_framework.exceptions import APIException

from cast import appsettings
from cast.blog_index import live_posts_below_blog, public_posts
from cast.filters import (
    CategoryFacetFilter,
    FacetCounts,
    SlugFacetFilter,
    TagFacetFilter,
    count_posts_by_month,
    date_facet_slug,
    parse_date_facets,
    posts_in_month,
)
from cast.models import Blog
from cast.search_utils import ModelSearchQuerySet, safe_modelsearch_results

logger = logging.getLogger(__name__)

ModalFacetName = Literal["date_facets", "tag_facets", "category_facets"]
MODAL_FACET_NAMES: tuple[ModalFacetName, ...] = ("date_facets", "tag_facets", "category_facets")
SLUG_FACETS: dict[ModalFacetName, type[SlugFacetFilter]] = {
    "tag_facets": TagFacetFilter,
    "category_facets": CategoryFacetFilter,
}


class ModalFacetOption(TypedDict):
    slug: str
    name: str
    count: int


class ModalFacetGroup(TypedDict):
    selected: str
    all_count: int
    options: list[ModalFacetOption]


class ModalFacetResponse(TypedDict):
    mode: Literal["modal"]
    result_count: int
    groups: dict[ModalFacetName, ModalFacetGroup]


@dataclass(frozen=True)
class ModalFacetSelection:
    search: str
    date_facets: str
    tag_facets: str
    category_facets: str
    o: str

    def get(self, name: ModalFacetName) -> str:
        return getattr(self, name)


@dataclass
class AggregationQueryResolver:
    supports_aggregation: bool | None = None

    def get_queryset_for_aggregation(self, queryset: models.QuerySet) -> models.QuerySet:
        if self.supports_aggregation is None:
            self.supports_aggregation = _supports_aggregation_on_queryset(queryset)
        if self.supports_aggregation:
            return queryset
        return _queryset_from_pk_fallback(queryset)


class FacetSnapshotUnavailable(APIException):
    status_code = 503
    default_detail = "Exact modal facet snapshots are unavailable on this database or search backend."
    default_code = "facet_snapshot_unavailable"

    def __init__(self) -> None:
        super().__init__({"code": self.default_code, "detail": self.default_detail})


@contextmanager
def _facet_snapshot(using: str) -> Iterator[None]:
    """Own a short repeatable-read transaction when the caller has none.

    Inside a caller's PostgreSQL transaction the isolation level can no longer
    change. Repeatable read or serializable already give one snapshot; under a
    weaker level each read sees its own committed state, as before exact
    snapshots existed, instead of failing a public endpoint. The public view
    opts out of ``ATOMIC_REQUESTS`` on the default database.
    """
    connection = connections[using]
    if connection.vendor not in {"sqlite", "postgresql"}:
        raise FacetSnapshotUnavailable()
    nested = connection.in_atomic_block
    with transaction.atomic(using=using):
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                if nested:
                    cursor.execute("SHOW transaction_isolation")
                    if cursor.fetchone()[0] not in {"repeatable read", "serializable"}:
                        logger.debug("Modal facets share the caller's weaker transaction; reads are per statement.")
                else:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield


def get_modal_facet_counts(blog: Blog, params: Mapping[str, str]) -> ModalFacetResponse:
    posts = live_posts_below_blog(blog)
    using = posts.db
    with _facet_snapshot(using):
        posts = posts.using(using)
        base_queryset = posts if blog.pk is None else public_posts(posts)
        return _get_modal_facet_counts(base_queryset, params)


def _get_modal_facet_counts(base_queryset: models.QuerySet, params: Mapping[str, str]) -> ModalFacetResponse:
    selection = _normalize_selection(params)
    configured_groups = _get_configured_modal_groups()
    search_queryset = _resolve_search_queryset(base_queryset, selection.search)
    aggregation_resolver = AggregationQueryResolver()

    result_queryset = _apply_selection(search_queryset, selection)
    result_count = _count_posts(result_queryset, aggregation_resolver)

    groups: dict[ModalFacetName, ModalFacetGroup] = {}
    for group_name in configured_groups:
        selected = selection.get(group_name)
        if selected:
            selection_without_group = _apply_selection(search_queryset, selection, excluded_group=group_name)
            all_count = _count_posts(selection_without_group, aggregation_resolver)
        else:
            selection_without_group = result_queryset
            all_count = result_count
        filtered_counts = _fetch_facet_counts(group_name, selection_without_group, aggregation_resolver)
        # Every option of the unfiltered list stays visible, the newest month first.
        universe = _fetch_facet_counts(group_name, base_queryset, aggregation_resolver)
        options: list[ModalFacetOption] = [
            {"slug": slug, "name": name, "count": filtered_counts.get(slug, (name, 0))[1]}
            for slug, (name, _count) in sorted(universe.items(), reverse=group_name == "date_facets")
        ]
        groups[group_name] = {
            "selected": selected,
            "all_count": all_count,
            "options": options,
        }

    return {"mode": "modal", "result_count": result_count, "groups": groups}


def _get_configured_modal_groups() -> list[ModalFacetName]:
    configured = set(appsettings.CAST_FILTERSET_FACETS)
    return [group_name for group_name in MODAL_FACET_NAMES if group_name in configured]


def _normalize_selection(params: Mapping[str, str]) -> ModalFacetSelection:
    search = _get_param(params, "search")
    date_facets = _normalize_date_facet(_get_param(params, "date_facets"))
    tag_facets = _normalize_slug_facet(_get_param(params, "tag_facets"))
    category_facets = _normalize_slug_facet(_get_param(params, "category_facets"))
    ordering = _get_param(params, "o")
    return ModalFacetSelection(
        search=search,
        date_facets=date_facets,
        tag_facets=tag_facets,
        category_facets=category_facets,
        o=ordering,
    )


def _get_param(params: Mapping[str, str], name: str) -> str:
    value = params.get(name)
    if value is None:
        return ""
    return str(value)


def _normalize_date_facet(value: str) -> str:
    if not value:
        return ""
    try:
        year_month = parse_date_facets(value)
    except ValueError:
        return ""
    return date_facet_slug(year_month)


def _normalize_slug_facet(value: str) -> str:
    if not value:
        return ""
    try:
        validators.validate_slug(value)
    except ValidationError:
        return ""
    return value


def _resolve_search_queryset(queryset: models.QuerySet, search: str) -> models.QuerySet:
    if not search:
        return queryset
    results = safe_modelsearch_results(cast(ModelSearchQuerySet, queryset), search)
    if isinstance(results, models.QuerySet):
        # The results helper returns the input queryset for normalized-empty
        # searches. Facet filtering historically treats those as no matches.
        return results.none()
    get_queryset = getattr(results, "get_queryset", None)
    if get_queryset is None:
        raise FacetSnapshotUnavailable()
    search_queryset = get_queryset()
    if not isinstance(search_queryset, models.QuerySet):
        raise FacetSnapshotUnavailable()
    return search_queryset.using(queryset.db)


def _apply_selection(
    queryset: models.QuerySet,
    selection: ModalFacetSelection,
    excluded_group: ModalFacetName | None = None,
) -> models.QuerySet:
    selected_queryset = queryset

    if excluded_group != "date_facets" and selection.date_facets:
        selected_queryset = posts_in_month(selected_queryset, selection.date_facets)

    for group_name, facet in SLUG_FACETS.items():
        if excluded_group != group_name and (slug := selection.get(group_name)):
            selected_queryset = facet.filter_posts(selected_queryset, slug)

    return selected_queryset


def _count_posts(queryset: models.QuerySet, resolver: AggregationQueryResolver) -> int:
    aggregation_queryset = _queryset_for_aggregation(queryset, resolver)
    return aggregation_queryset.order_by().values("pk").distinct().count()


def _fetch_facet_counts(
    group_name: ModalFacetName, queryset: models.QuerySet, resolver: AggregationQueryResolver
) -> FacetCounts:
    """Return name and number of posts by slug for every option that ``queryset`` uses."""
    aggregation_queryset = _queryset_for_aggregation(queryset, resolver)
    if group_name == "date_facets":
        by_month = count_posts_by_month(aggregation_queryset)
        return {date_facet_slug(month): (date_facet_slug(month), count) for month, count in by_month.items()}
    return SLUG_FACETS[group_name].count_posts(aggregation_queryset)


def _queryset_for_aggregation(queryset: models.QuerySet, resolver: AggregationQueryResolver) -> models.QuerySet:
    return resolver.get_queryset_for_aggregation(queryset)


def _supports_aggregation_on_queryset(queryset: models.QuerySet) -> bool:
    try:
        with transaction.atomic(using=queryset.db):
            list(queryset.order_by().values("pk").annotate(num_posts=models.Count("pk"))[:1])
    except Exception:
        logger.debug("Modal facet aggregation probe failed; using PK fallback.", exc_info=True)
        return False
    return True


def _queryset_from_pk_fallback(queryset: models.QuerySet) -> models.QuerySet:
    # Database search adapters expose a public QuerySet; never materialize IDs.
    # External adapters without this contract cannot promise exact DB snapshots.
    if not isinstance(queryset, models.QuerySet):
        raise FacetSnapshotUnavailable()
    return queryset.model.objects.using(queryset.db).filter(pk__in=queryset.order_by().values("pk"))
