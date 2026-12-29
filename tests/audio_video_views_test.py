import re
from datetime import timedelta
from html import unescape

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from cast.models import Audio, Transcript, Video


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Audio, Video])
@pytest.mark.parametrize("view", ["index", "chooser", "chooser_upload"])
def test_default_media_pages_with_tied_timestamps(model, view, admin_client, user, monkeypatch):
    media_type = model._meta.model_name
    url = reverse(f"cast{media_type}:{view}")
    monkeypatch.setattr("cast.views.media.MENU_ITEM_PAGINATION", 2)
    monkeypatch.setattr("cast.views.media.CHOOSER_PAGINATION", 2)

    # The highest ID is older. The other three tie across the page boundary.
    first, second, third, older = [model.objects.create(user=user, title=f"File {i}") for i in range(4)]
    created = timezone.now()
    model.objects.filter(pk__in=[first.pk, second.pk, third.pk]).update(created=created)
    model.objects.filter(pk=older.pk).update(created=created - timedelta(days=1))

    for page_number, expected in [(1, [third, second]), (2, [first, older]), (1, [third, second])]:
        if view == "chooser_upload":
            field = "m4a" if model is Audio else "original"
            upload = SimpleUploadedFile("invalid.txt", b"invalid media")
            response = admin_client.post(f"{url}?p={page_number}", {f"media-chooser-upload-{field}": upload})
            assert response.context["uploadform"].errors
        else:
            response = admin_client.get(url, {"p": page_number})
        assert response.status_code == 200
        assert list(response.context[f"{media_type}s"]) == expected
        if view == "index":
            assert response.context["ordering"] == "-created"
        elif view == "chooser":
            assert f"cast/{media_type}/chooser_results.html" in [template.name for template in response.templates]


@pytest.mark.django_db
@pytest.mark.parametrize("media_type", ["audio", "video", "transcript"])
def test_chooser_window_separates_search_and_upload(media_type, admin_client, request):
    url = reverse(f"cast-{media_type}:chooser" if media_type == "transcript" else f"cast{media_type}:chooser")

    def first_tab():
        html = admin_client.get(url).json()["html"]
        assert html.count('role="tab"') == html.count('data-w-tabs-target="panel"') == 2
        (selected,) = re.findall(r'id="tab-label-(\w+)"[^>]*aria-selected="true"', html)
        return selected

    assert first_tab() == "upload"  # nothing to search yet
    request.getfixturevalue(media_type)
    assert first_tab() == "search"


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Audio, Video])
def test_chooser_window_names_the_page_in_the_address(model, admin_client, user, monkeypatch):
    # The scripts of the windows read "p" from these links of Wagtail's own template.
    monkeypatch.setattr("cast.views.media.CHOOSER_PAGINATION", 1)
    for i in range(2):
        model.objects.create(user=user, title=f"File {i}")
    url = reverse(f"cast{model._meta.model_name}:chooser")

    def links(html):
        assert 'class="pagination"' in html
        return {
            name: re.search(rf'<li class="{name}">\s*<a(?: href="([^"]*)")?', html).group(1)
            for name in ("prev", "next")
        }

    assert links(admin_client.get(url).json()["html"]) == {"prev": None, "next": "?p=2"}
    second = links(admin_client.get(url, {"p": 2, "q": ""}).content.decode())
    assert "p=1" in unescape(second["prev"]).lstrip("?").split("&")
    assert second["next"] is None


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Audio, Video])
def test_chooser_window_has_no_links_out_of_the_editor(model, admin_client, user):
    model.objects.create(user=user, title="File")
    media_type = model._meta.model_name
    index_url = reverse(f"cast{media_type}:index")
    url = reverse(f"cast{media_type}:chooser")
    assert f'href="{index_url}?ordering' not in admin_client.get(url).json()["html"]
    assert f'href="{index_url}?ordering' not in admin_client.get(url, {"p": 1}).content.decode()
    assert f'href="{index_url}?ordering=title"' in admin_client.get(index_url).content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Audio, Video])
@pytest.mark.parametrize(
    "ordering, titles", [("title", ["a", "b", "c"]), ("-created", ["c", "a", "b"]), ("user", ["c", "a", "b"])]
)
def test_media_list_sorts_by_its_column_heads(model, ordering, titles, admin_client, user):
    now = timezone.now()
    for age, title in enumerate(["c", "a", "b"]):
        media = model.objects.create(user=user, title=title)
        model.objects.filter(pk=media.pk).update(created=now - timedelta(days=age))
    media_type = model._meta.model_name
    response = admin_client.get(reverse(f"cast{media_type}:index"), {"ordering": ordering})
    assert [media.title for media in response.context[f"{media_type}s"]] == titles
    assert response.context["ordering"] == ("title" if ordering == "title" else "-created")


@pytest.mark.django_db
@pytest.mark.parametrize("media_type", ["audio", "video", "transcript"])
def test_media_list_counts_the_matches_of_all_pages(media_type, admin_client, user, monkeypatch):
    monkeypatch.setattr("cast.views.media.MENU_ITEM_PAGINATION", 2)
    for i in range(3):
        if media_type == "video":
            Video.objects.create(user=user, title=f"needle {i}")
            continue
        audio = Audio.objects.create(user=user, title=f"needle {i}")
        if media_type == "transcript":
            Transcript.objects.create(audio=audio)
    url = reverse(f"cast-{media_type}:index" if media_type == "transcript" else f"cast{media_type}:index")
    assert "There are 3 matches" in admin_client.get(url, {"q": "needle"}).content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("media_type, field", [("audio", "m4a"), ("video", "original"), ("transcript", "podlove")])
def test_refused_chooser_upload_leaves_no_message_for_the_next_page(media_type, field, admin_client):
    url_name = f"cast-{media_type}" if media_type == "transcript" else f"cast{media_type}"
    upload = SimpleUploadedFile("invalid.txt", b"invalid media")
    response = admin_client.post(reverse(f"{url_name}:chooser_upload"), {f"media-chooser-upload-{field}": upload})
    assert response.context["uploadform"].errors
    assert "due to errors" not in admin_client.get(reverse(f"{url_name}:index")).content.decode()
