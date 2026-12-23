import re
from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from cast.models import Audio, Video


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
