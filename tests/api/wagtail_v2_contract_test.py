"""Contract of the public read API that themes and other v2 clients use.

django-cast serves its public page listing and the images endpoint through
Wagtail's v2 API; facet counts come from Cast's own endpoint next to it. The
Wagtail v3 work in ``tests/wagtail_v3_experiment_test.py`` is an isolated
editor experiment and no replacement for this read API. See "Keep the public
Wagtail v2 read API through Wagtail 8.2 and 9" in ``BACKLOG.md``.
"""

from datetime import timedelta

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from wagtail.api.v2.router import WagtailAPIRouter
from wagtail.api.v2.views import PagesAPIViewSet
from wagtail.images.api.v2.views import ImagesAPIViewSet

from cast.api import views
from tests.factories import PostFactory


def test_public_read_api_is_mounted_on_wagtail_v2():
    assert "wagtail.api.v2" in settings.INSTALLED_APPS
    assert isinstance(views.wagtail_api_router, WagtailAPIRouter)
    assert issubclass(views.FilteredPagesAPIViewSet, PagesAPIViewSet)
    assert issubclass(views.CastImagesAPIViewSet, ImagesAPIViewSet)
    assert reverse("cast:api:wagtail:pages:listing").endswith("/wagtail/pages/")
    assert reverse("cast:api:wagtail:images:listing").endswith("/wagtail/images/")


@pytest.mark.django_db
def test_v2_client_gets_pagination_and_facets_for_the_same_filter(api_client, blog, post):
    older = PostFactory(
        owner=blog.owner,
        parent=blog,
        title="older entry",
        slug="older-entry",
        visible_date=post.visible_date - timedelta(days=40),
    )
    root = api_client.get(reverse("cast:api:root"), format="json").json()
    assert root["pages"].endswith(blog.wagtail_api_pages_url)
    assert root["facet_counts"].endswith(reverse("cast:api:facet-counts-list"))
    # The query a theme sends: type, fields, ordering, offset/limit pagination and Cast's post filter.
    query = {
        "type": "cast.Post",
        "child_of": blog.pk,
        "fields": "html_overview,visible_date",
        "order": "-visible_date",
        "use_post_filter": "true",
        "limit": 1,
    }

    pages = [
        api_client.get(blog.wagtail_api_pages_url, {**query, "offset": offset}, format="json") for offset in (0, 1)
    ]

    assert [page.status_code for page in pages] == [200, 200]
    assert [page.json()["meta"]["total_count"] for page in pages] == [2, 2]
    assert [[item["id"] for item in page.json()["items"]] for page in pages] == [[post.pk], [older.pk]]
    item = pages[0].json()["items"][0]
    assert item["meta"]["type"] == "cast.Post"
    assert {"html_overview", "visible_date"} <= item.keys()

    older_month = timezone.localtime(older.visible_date).strftime("%Y-%m")
    filtered = api_client.get(
        blog.wagtail_api_pages_url, {**query, "offset": 0, "date_facets": older_month}, format="json"
    ).json()
    facets = api_client.get(blog.facet_counts_api_url, {"date_facets": older_month}, format="json").json()

    assert filtered["meta"]["total_count"] == 1
    assert [item["id"] for item in filtered["items"]] == [older.pk]
    assert {facet["slug"]: facet["count"] for facet in facets["facet_counts"]["date_facets"]} == {older_month: 1}
