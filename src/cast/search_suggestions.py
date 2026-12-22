from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TypedDict, cast

from cast.filters import SLUG_FACETS, posts_in_month, valid_date_facet, valid_slug_facet
from cast.search_utils import normalize_modelsearch_query

if TYPE_CHECKING:
    from typing import Protocol

    from wagtail.models import Site

    from cast.models import Blog

    class AutocompleteQuerySet(Protocol):
        def autocomplete(
            self,
            query: str,
            *,
            order_by_relevance: bool,
        ) -> Any: ...

else:
    AutocompleteQuerySet = object

TYPEAHEAD_MIN_QUERY_LENGTH = 2
TYPEAHEAD_RESULT_LIMIT = 8


class SearchSuggestion(TypedDict):
    id: int
    title: str
    url: str
    visible_date: str


class SearchSuggestionsResponse(TypedDict):
    query: str
    suggestions: list[SearchSuggestion]


def _apply_facets(queryset: Any, params: Mapping[str, str]) -> Any:
    if month := valid_date_facet(str(params.get("date_facets", ""))):
        queryset = posts_in_month(queryset, month)
    for name, facet in SLUG_FACETS.items():
        if slug := valid_slug_facet(str(params.get(name, ""))):
            queryset = facet.filter_posts(queryset, slug)
    return queryset


def get_search_suggestions(
    *,
    blog: Blog,
    params: Mapping[str, str],
    current_site: Site | None,
) -> SearchSuggestionsResponse:
    """Return recent title-prefix destinations within a public blog queryset."""
    query = normalize_modelsearch_query(str(params.get("search", "")))
    if len(query) < TYPEAHEAD_MIN_QUERY_LENGTH:
        return {"query": query, "suggestions": []}

    # the default -visible_date ordering is not indexed for search, so reorder by an
    # indexed field before searching - the autocomplete order_by keyword doing this
    # for us only exists on modelsearch based backends (wagtail >= 7.1)
    posts_by_recency = blog.unfiltered_published_posts.order_by("-last_published_at")
    autocomplete_queryset = cast(AutocompleteQuerySet, posts_by_recency)
    search_results = autocomplete_queryset.autocomplete(query, order_by_relevance=False)
    queryset = _apply_facets(search_results.get_queryset(), params).order_by("-last_published_at", "-pk")
    posts = list(queryset[:TYPEAHEAD_RESULT_LIMIT])
    return {
        "query": query,
        "suggestions": [
            {
                "id": post.pk,
                "title": post.title,
                "url": post.get_url(current_site=current_site) or "",
                "visible_date": post.visible_date.isoformat(),
            }
            for post in posts
        ],
    }
