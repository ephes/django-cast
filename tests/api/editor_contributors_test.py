from types import SimpleNamespace

import pytest
from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from cast.models import Contributor, ContributorLink, Episode, EpisodeContributor
from cast.transcripts.editing import episode_from_latest_revision
from cast.voxhelm import count_episode_diarization_speakers
from tests.factories import UserFactory


@pytest.fixture
def hosts(db):
    return [
        Contributor.objects.create(display_name="Jochen", slug="jochen", default_role="host"),
        Contributor.objects.create(display_name="Dominik", slug="dominik", default_role="host"),
        Contributor.objects.create(display_name="Hidden Guest", slug="hidden-guest", visible=False),
    ]


def create_payload(podcast, **overrides):
    payload = {
        "parent": {"id": podcast.id},
        "title": "Episode with hosts",
        "slug": "episode-with-hosts",
        "overview": [{"type": "paragraph", "value": "<p>Notes</p>"}],
    }
    payload.update(overrides)
    return payload


class TestContributorList:
    pytestmark = pytest.mark.django_db

    def test_lists_and_filters_contributors(self, api_client, admin_user, hosts):
        api_client.force_authenticate(user=admin_user)
        url = reverse("cast:api:editor_contributors")

        response = api_client.get(url)
        assert response.status_code == 200
        results = response.json()["results"]
        assert [item["slug"] for item in results] == ["dominik", "hidden-guest", "jochen"]
        assert results[2] == {
            "id": hosts[0].pk,
            "slug": "jochen",
            "display_name": "Jochen",
            "default_role": "host",
            "visible": True,
        }

        by_query = api_client.get(f"{url}?q=dom")
        assert [item["slug"] for item in by_query.json()["results"]] == ["dominik"]

        by_slug = api_client.get(f"{url}?slug=jochen&slug=hidden-guest")
        assert [item["slug"] for item in by_slug.json()["results"]] == ["hidden-guest", "jochen"]

        unsupported = api_client.get(f"{url}?role=host")
        assert unsupported.status_code == 400
        assert unsupported.json()["errors"]["role"][0]["code"] == "unsupported_parameter"

    def test_slug_filter_counts_only_distinct_values_and_keeps_display_order(self, api_client, admin_user):
        api_client.force_authenticate(user=admin_user)
        Contributor.objects.create(display_name="Fixture B", slug="fixture-b")
        Contributor.objects.create(display_name="Fixture A", slug="fixture-a")
        Contributor.objects.create(display_name="Fixture C", slug="fixture-c")
        slugs = ["fixture-b"] * 101 + ["fixture-a"] + [f"missing-{index}" for index in range(98)]

        response = api_client.get(reverse("cast:api:editor_contributors"), {"q": "fixture", "slug": slugs})

        assert response.status_code == 200
        assert [item["slug"] for item in response.json()["results"]] == ["fixture-a", "fixture-b"]

    @pytest.mark.parametrize(
        ("slugs", "code"),
        [([f"fixture-{index}" for index in range(101)], "too_many"), (["a" * 51], "max_length")],
    )
    def test_invalid_slug_filters_are_rejected_before_sql(self, api_client, admin_user, slugs, code):
        api_client.force_authenticate(user=admin_user)

        with CaptureQueriesContext(connection) as queries:
            response = api_client.get(reverse("cast:api:editor_contributors"), {"slug": slugs})

        assert response.status_code == 400, response.content
        assert response.json()["errors"]["slug"][0]["code"] == code
        assert not any('FROM "cast_contributor"' in query["sql"] for query in queries)

    def test_overlong_search_is_rejected_before_sql(self, api_client, admin_user):
        api_client.force_authenticate(user=admin_user)

        with CaptureQueriesContext(connection) as queries:
            response = api_client.get(reverse("cast:api:editor_contributors"), {"q": "é" * 129})

        assert response.status_code == 400, response.content
        assert response.json()["errors"]["q"][0]["code"] == "max_length"
        assert not any('FROM "cast_contributor"' in query["sql"] for query in queries)

    @pytest.mark.parametrize("term", ["écho", "é" * 128, ""])
    def test_normalized_search_with_slug_filter(self, api_client, admin_user, term):
        api_client.force_authenticate(user=admin_user)
        name = term or "Synthetic"
        Contributor.objects.create(display_name=name, slug="fixture-match")
        Contributor.objects.create(display_name=name, slug="fixture-other")

        response = api_client.get(
            reverse("cast:api:editor_contributors"), {"q": f"  {term}  ", "slug": "fixture-match"}
        )

        assert response.status_code == 200
        assert [item["slug"] for item in response.json()["results"]] == ["fixture-match"]

    def test_requires_wagtail_admin_access(self, api_client):
        user = UserFactory(is_staff=True)
        api_client.force_authenticate(user=user)
        response = api_client.get(reverse("cast:api:editor_contributors"))
        assert response.status_code == 403
        assert response.json()["code"] == "permission_denied"

        user.user_permissions.add(
            Permission.objects.get(codename="access_admin", content_type__app_label="wagtailadmin")
        )
        api_client.force_authenticate(user=type(user).objects.get(pk=user.pk))
        assert api_client.get(reverse("cast:api:editor_contributors")).status_code == 200


class TestContributorCreate:
    pytestmark = pytest.mark.django_db

    def test_non_object_is_rejected(self, api_client, admin_user):
        api_client.force_authenticate(user=admin_user)
        response = api_client.post(reverse("cast:api:editor_contributors"), ["guest"], format="json")
        assert response.status_code == 400
        assert "non_field_errors" in response.json()["errors"]

    def test_create_with_link_and_retry_leaves_existing_profile_untouched(self, api_client, admin_user):
        api_client.force_authenticate(user=admin_user, token=SimpleNamespace(scope="write"))
        url = reverse("cast:api:editor_contributors")
        payload = {"display_name": "Guest Example", "slug": "example", "link": "https://example.org/"}
        response = api_client.post(url, payload, format="json")
        assert response.status_code == 201, response.content
        contributor = Contributor.objects.get(slug="example")
        assert response.json() == {
            "id": contributor.pk,
            "display_name": "Guest Example",
            "slug": "example",
            "default_role": "guest",
            "visible": True,
        }
        assert api_client.get(url, {"slug": "example"}).json()["results"] == [response.json()]
        contributor.visible = False
        contributor.save()
        retry = api_client.post(
            url,
            {**payload, "display_name": "Other", "default_role": "host", "link": "https://other.example.org/"},
            format="json",
        )
        assert retry.status_code == 200
        assert retry.json() == {**response.json(), "visible": False}
        contributor.refresh_from_db()
        assert (contributor.display_name, contributor.default_role, contributor.visible) == (
            "Guest Example",
            "guest",
            False,
        )
        link = contributor.links.get()
        assert (link.service, link.url) == ("website", payload["link"])

    def test_creation_requires_admin_access_add_permission_and_write_scope(self, api_client):
        url = reverse("cast:api:editor_contributors")
        payload = {"display_name": "Host", "slug": "host", "default_role": "host"}
        user = UserFactory(is_staff=True)
        for app, permission in [("wagtailadmin", "access_admin"), ("cast", "add_contributor")]:
            api_client.force_authenticate(user=type(user).objects.get(pk=user.pk))
            denied = api_client.post(url, payload, format="json")
            assert denied.status_code == 403
            assert denied.json()["code"] == "permission_denied"
            user.user_permissions.add(Permission.objects.get(codename=permission, content_type__app_label=app))
        user.refresh_from_db()
        api_client.force_authenticate(user=user, token=SimpleNamespace(scope="read"))
        denied = api_client.post(url, payload, format="json")
        assert denied.status_code == 403
        assert denied.json()["code"] == "insufficient_scope"
        assert not Contributor.objects.exists()
        api_client.force_authenticate(user=user)
        response = api_client.post(url, payload, format="json")
        assert response.status_code == 201
        assert response.json()["default_role"] == "host"
        assert not ContributorLink.objects.exists()

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("display_name", " "),
            ("display_name", "a" * 129),
            ("slug", "a" * 51),
            ("slug", "bad slug"),
            ("default_role", "speaker"),
            ("link", "javascript:alert(1)"),
            ("link", "ftp://example.org/"),
            ("visible", False),
            ("transcript_variants", "private"),
            ("slug", 123),
        ],
    )
    def test_invalid_input_creates_nothing(self, api_client, admin_user, key, value):
        api_client.force_authenticate(user=admin_user)
        response = api_client.post(
            reverse("cast:api:editor_contributors"),
            {"display_name": "Guest", "slug": "guest", key: value},
            format="json",
        )
        assert response.status_code == 400
        assert key in response.json()["errors"]
        assert not Contributor.objects.exists()


class TestEpisodeContributors:
    pytestmark = pytest.mark.django_db

    def test_create_assigns_ordered_contributors_by_slug_and_id(self, api_client, admin_user, podcast, hosts):
        api_client.force_authenticate(user=admin_user)
        response = api_client.post(
            reverse("cast:api:editor_episode_create"),
            create_payload(
                podcast,
                contributors=[{"slug": "dominik"}, {"id": hosts[0].pk, "role": "host"}, {"slug": "hidden-guest"}],
            ),
            format="json",
        )

        assert response.status_code == 201, response.content
        assert response.json()["contributors"] == [
            {"id": hosts[1].pk, "slug": "dominik", "display_name": "Dominik", "role": "host", "visible": True},
            {"id": hosts[0].pk, "slug": "jochen", "display_name": "Jochen", "role": "host", "visible": True},
            {
                "id": hosts[2].pk,
                "slug": "hidden-guest",
                "display_name": "Hidden Guest",
                "role": "guest",
                "visible": False,
            },
        ]
        episode = Episode.objects.get(pk=response.json()["id"])
        assert list(episode.contributor_assignments.values_list("contributor__slug", flat=True)) == [
            "dominik",
            "jochen",
            "hidden-guest",
        ]
        draft = episode_from_latest_revision(episode)
        assert count_episode_diarization_speakers(draft) == 3

        detail = api_client.get(reverse("cast:api:editor_episode_detail", kwargs={"pk": episode.pk}))
        assert [item["slug"] for item in detail.json()["contributors"]] == ["dominik", "jochen", "hidden-guest"]

    def test_episode_without_contributors_returns_empty_list(self, api_client, admin_user, podcast):
        api_client.force_authenticate(user=admin_user)
        response = api_client.post(reverse("cast:api:editor_episode_create"), create_payload(podcast), format="json")
        assert response.status_code == 201
        assert response.json()["contributors"] == []

    def test_patch_replaces_contributors_on_the_draft_revision_and_keeps_links(
        self, api_client, admin_user, podcast, hosts
    ):
        api_client.force_authenticate(user=admin_user)
        created = api_client.post(
            reverse("cast:api:editor_episode_create"),
            create_payload(podcast, contributors=[{"slug": "jochen"}, {"slug": "dominik"}]),
            format="json",
        ).json()
        link = ContributorLink.objects.create(contributor=hosts[0], url="https://example.com/jochen")
        episode = Episode.objects.get(pk=created["id"])
        draft = episode_from_latest_revision(episode)
        for assignment in draft.contributor_assignments.all():
            if assignment.contributor_id == hosts[0].pk:
                assignment.link = link
        revision = draft.save_revision(user=admin_user)

        response = api_client.patch(
            reverse("cast:api:editor_episode_detail", kwargs={"pk": episode.pk}),
            {
                "base_revision_id": revision.pk,
                "contributors": [{"slug": "hidden-guest", "role": "guest"}, {"slug": "jochen"}],
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        assert [(item["slug"], item["role"]) for item in response.json()["contributors"]] == [
            ("hidden-guest", "guest"),
            ("jochen", "host"),
        ]
        latest = episode_from_latest_revision(Episode.objects.get(pk=episode.pk))
        assignments = sorted(latest.contributor_assignments.all(), key=lambda assignment: assignment.sort_order)
        assert [assignment.contributor_id for assignment in assignments] == [hosts[2].pk, hosts[0].pk]
        assert assignments[1].link_id == link.pk

        cleared = api_client.patch(
            reverse("cast:api:editor_episode_detail", kwargs={"pk": episode.pk}),
            {"base_revision_id": response.json()["latest_revision_id"], "contributors": []},
            format="json",
        )
        assert cleared.status_code == 200
        assert cleared.json()["contributors"] == []

    def test_contributor_validation_errors(self, api_client, admin_user, podcast, hosts):
        api_client.force_authenticate(user=admin_user)
        url = reverse("cast:api:editor_episode_create")

        unknown = api_client.post(
            url,
            create_payload(podcast, contributors=[{"slug": "jochen"}, {"slug": "nobody"}, {"id": 999999}]),
            format="json",
        )
        assert unknown.status_code == 400
        errors = unknown.json()["errors"]
        assert errors["contributors.1.slug"][0]["code"] == "not_found"
        assert errors["contributors.2.id"][0]["code"] == "not_found"

        duplicate = api_client.post(
            url,
            create_payload(podcast, contributors=[{"slug": "jochen"}, {"id": hosts[0].pk, "role": "host"}]),
            format="json",
        )
        assert duplicate.status_code == 400
        assert duplicate.json()["errors"]["contributors.1"][0]["code"] == "duplicate"

        both = api_client.post(
            url, create_payload(podcast, contributors=[{"slug": "jochen", "id": hosts[0].pk}]), format="json"
        )
        assert both.status_code == 400
        assert "contributors.0.non_field_errors" in both.json()["errors"]

        bad_role = api_client.post(
            url, create_payload(podcast, contributors=[{"slug": "jochen", "role": "editor"}]), format="json"
        )
        assert bad_role.status_code == 400
        assert bad_role.json()["errors"]["contributors.0.role"][0]["code"] == "invalid_choice"
        assert not Episode.objects.filter(slug="episode-with-hosts").exists()
        assert not EpisodeContributor.objects.exists()


@pytest.mark.django_db
def test_contributor_list_selects_only_payload_fields(api_client, admin_user):
    contributor = Contributor.objects.create(
        display_name="Synthetic projection",
        slug="projection",
        short_bio="bio" * 10000,
        transcript_variants="private" * 10000,
    )
    api_client.force_authenticate(user=admin_user)
    with CaptureQueriesContext(connection) as queries:
        response = api_client.get(reverse("cast:api:editor_contributors"))
    assert response.json()["results"] == [
        {
            "id": contributor.pk,
            "slug": "projection",
            "display_name": "Synthetic projection",
            "default_role": "guest",
            "visible": True,
        }
    ]
    selects = [q["sql"] for q in queries if 'FROM "cast_contributor"' in q["sql"]]
    assert len(selects) == 2  # Count and the one bounded page; no deferred-field loads.
    assert all('"short_bio"' not in sql and '"transcript_variants"' not in sql for sql in selects)
