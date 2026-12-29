"""The podcast editor for people who do not know feeds: cover window and list of categories."""

import io
import json
import re

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.forms.models import modelform_factory
from django.http import QueryDict
from django.urls import reverse
from django.utils import translation
from PIL import Image

from cast.artwork_chooser import ArtworkUploadForm
from cast.image_metadata import GPS_INFO, has_gps
from cast.itunes_categories import APPLE_CATEGORIES
from cast.models import ItunesArtWork, Podcast
from cast.podcast_form import GuidedPodcastForm


def upload(width=1400, height=1400, name="cover.png", kind="PNG"):
    content = io.BytesIO()
    Image.new("RGB", (width, height), "teal").save(content, kind)
    return SimpleUploadedFile(name, content.getvalue())


@pytest.fixture
def form_class(monkeypatch):
    monkeypatch.setattr(Podcast, "base_form_class", GuidedPodcastForm)
    Podcast.get_edit_handler.cache_clear()
    yield Podcast.get_edit_handler().get_form_class()
    monkeypatch.undo()
    Podcast.get_edit_handler.cache_clear()


def options(*paths):
    data = QueryDict(mutable=True)
    data.setlist("itunes_categories", [json.dumps(path) if path else "" for path in paths])
    return data


def categories_after(form_class, podcast, data):
    form = form_class(instance=podcast, data=data)
    form.is_valid()
    assert "itunes_categories" not in form.errors
    return form.cleaned_data["itunes_categories"]


@pytest.mark.django_db
class TestCategories:
    @pytest.mark.parametrize(
        ("chosen", "stored"),
        [
            ([["Technology"], None], '{"Technology": []}'),
            ([["Education", "How To"], ["Technology"]], '{"Education": ["How To"], "Technology": []}'),
            ([["Technology"], ["Arts"]], '{"Technology": [], "Arts": []}'),  # the main category comes first
            ([["Arts", "Books"], ["Arts", "Design"]], '{"Arts": ["Books", "Design"]}'),
            ([["Arts"], ["Arts", "Design"]], '{"Arts": ["Design"]}'),
            ([["Arts", "Design"], ["Arts", "Design"]], '{"Arts": ["Design"]}'),
            ([None, None], ""),
        ],
    )
    def test_choice_is_stored_as_the_feed_needs_it(self, form_class, podcast, chosen, stored):
        podcast.itunes_categories = '{"Comedy": []}'
        assert categories_after(form_class, podcast, options(*chosen)) == stored

    @pytest.mark.parametrize(
        "stored",
        [
            "",
            '{"Technology":["Gadgets"],"Arts":[]}',  # another notation, a category Apple has given up
            '{"Arts": ["Books", "Design"], "Music": [], "Bücher": ["Ü"]}',  # more than two
            "not JSON",
            '{"Technology": ["Gadgets", 1], "Arts": "Books"}',  # the feed leaves the invalid parts out
        ],
    )
    def test_saving_without_a_change_keeps_the_text(self, form_class, podcast, stored):
        podcast.itunes_categories = stored
        shown = form_class(instance=podcast)["itunes_categories"].value()
        data = QueryDict(mutable=True)
        data.setlist("itunes_categories", [*shown, ""])
        assert categories_after(form_class, podcast, data) == stored

    def test_every_stored_category_is_selected(self, form_class, podcast):
        podcast.itunes_categories = '{"Technology": ["Gadgets"], "Arts": ["Books"], "Music": []}'
        with translation.override("de"):
            html = str(form_class(instance=podcast)["itunes_categories"])
        assert html.count("<select") == 3
        assert "selected>Technology › Gadgets (nicht in Apples Liste)</option>" in html
        assert "selected>Kunst › Bücher</option>" in html
        assert "selected>Musik</option>" in html
        assert "Weitere Kategorie" in html

    def test_new_podcast_offers_two_categories(self, form_class, podcast):
        field = form_class(instance=podcast)["itunes_categories"]
        html = str(field)
        assert f'id="{field.id_for_label}"' in html
        assert html.count("<select") == 2
        count = len(APPLE_CATEGORIES) + sum(len(names) for _label, names in APPLE_CATEGORIES.values())
        assert html.count("<option") == 2 * (count + 1)
        assert "American Football" in html

    @pytest.mark.parametrize("option", ["Technology", "[]", '["a", "b", "c"]', "[1]"])
    def test_refuses_what_the_list_cannot_send(self, form_class, podcast, option):
        form = form_class(instance=podcast, data={"itunes_categories": [option]})
        assert form.errors["itunes_categories"] == ["Choose a category from the list."]
        assert "<select" in str(form["itunes_categories"])


@pytest.mark.django_db
class TestCover:
    url = "cast_artwork_chooser:{}".format

    def create(self, client, file):
        return client.post(reverse(self.url("create")), {"original": file}).json()

    def test_upload_is_chosen_with_its_preview(self, admin_client):
        answer = self.create(admin_client, upload())
        artwork = ItunesArtWork.objects.get()
        assert answer["step"] == "chosen"
        assert answer["result"]["id"] == str(artwork.pk)
        assert answer["result"]["title"].endswith(".png (1400 × 1400)")
        assert answer["result"]["preview"]["url"] == artwork.feed_image.url

    @pytest.mark.parametrize(
        ("file", "reasons"),
        [
            ({"width": 1600}, ["1600 pixels wide and 1400 pixels high"]),
            ({"width": 1399, "height": 1399}, ["too small: 1399 × 1399 pixels"]),
            ({"width": 800, "height": 600}, ["has to be square", "too small: 800 × 600"]),
            ({"name": "cover.webp", "kind": "WEBP"}, ["This is a WEBP file"]),
        ],
    )
    def test_explains_what_apple_would_reject(self, admin_client, file, reasons):
        answer = self.create(admin_client, upload(**file))
        assert answer["step"] == "reshow_creation_form"
        for reason in reasons:
            assert reason in answer["htmlFragment"]
        assert not ItunesArtWork.objects.exists()

    def test_same_file_name_does_not_replace_another_cover(self, admin_client):
        for size in (1400, 1500):
            answer = self.create(admin_client, upload(size, size))
            assert answer["result"]["title"] == f"cover.png ({size} × {size})"
        names = [artwork.original.name for artwork in ItunesArtWork.objects.all()]
        # different by themselves, not because the storage has renamed the second one
        assert len({re.search(r"cover-([0-9a-f]{12})", name)[1] for name in names}) == 2

    @pytest.mark.parametrize("mode", ["RGB", "RGBA"])
    def test_place_of_a_photo_is_not_published(self, admin_client, mode):
        content = io.BytesIO()
        exif = Image.Exif()
        exif[GPS_INFO] = {1: "N", 2: (51.0, 0.0, 0.0), 3: "E", 4: (7.0, 0.0, 0.0)}
        Image.new(mode, (1400, 1400)).save(content, "PNG", exif=exif.tobytes())
        self.create(admin_client, SimpleUploadedFile("cover.png", content.getvalue()))
        artwork = ItunesArtWork.objects.get()
        assert bool(artwork.feed_transparent_image) == (mode == "RGBA")
        for file in filter(None, (artwork.original, artwork.feed_transparent_image)):
            with file.open("rb") as stored, Image.open(stored) as image:
                assert not has_gps(image)

    def test_image_that_cannot_be_cleaned_is_refused(self, admin_client, mocker):
        mocker.patch("cast.artwork_chooser.sanitize_upload", side_effect=ValueError)
        assert "This image cannot be used." in self.create(admin_client, upload())["htmlFragment"]

    def test_who_may_not_upload_is_not_sent_there(self, client, django_user_model):
        user = django_user_model.objects.create_user("reader", password="x")
        user.user_permissions.add(Permission.objects.get(codename="access_admin"))
        client.force_login(user)
        window = client.get(reverse(self.url("choose"))).json()["html"]
        assert "No cover yet." in window and "New cover" not in window
        assert client.post(reverse(self.url("create")), {"original": upload()}).status_code in (302, 403)

    def test_no_image_at_all(self, admin_client):
        answer = self.create(admin_client, SimpleUploadedFile("cover.png", b"no image"))
        assert answer["step"] == "reshow_creation_form"

    def test_window_starts_with_the_upload_and_lists_the_others(self, admin_client):
        window = admin_client.get(reverse(self.url("choose"))).json()["html"]
        assert window.index('id="tab-label-upload"') < window.index('id="tab-label-search"')
        assert "No cover yet." in window
        self.create(admin_client, upload())
        artwork = ItunesArtWork.objects.get()
        window = admin_client.get(reverse(self.url("choose"))).json()["html"]
        assert artwork.feed_image.url in window
        results = admin_client.get(reverse(self.url("choose_results"))).content.decode()
        assert artwork.feed_image.url in results
        answer = admin_client.get(reverse(self.url("chosen"), args=[artwork.pk])).json()
        assert answer["result"]["preview"]["url"] == artwork.feed_image.url

    def test_help_without_a_limit_of_the_size(self, admin_client, monkeypatch):
        assert "The file may have up to" in admin_client.get(reverse(self.url("choose"))).json()["html"]
        monkeypatch.setattr(ArtworkUploadForm.base_fields["original"], "max_upload_size", None)
        assert "The file may have up to" not in admin_client.get(reverse(self.url("choose"))).json()["html"]

    def test_form_shows_the_cover(self, form_class, podcast, admin_client):
        self.create(admin_client, upload())
        podcast.itunes_artwork = ItunesArtWork.objects.get()
        form = form_class(instance=podcast)
        assert podcast.itunes_artwork.feed_image.url in str(form["itunes_artwork"])
        assert "image-chooser.js" in str(form.media)


@pytest.mark.django_db
def test_sites_that_do_not_ask_for_it_keep_their_form(podcast):
    form = Podcast.get_edit_handler().get_form_class()(instance=podcast)
    assert not isinstance(form, GuidedPodcastForm)
    assert form["itunes_artwork"].help_text == "The image that will be used in the podcast feed as the iTunes artwork."
    assert "<textarea" in str(form["itunes_categories"]) or 'type="text"' in str(form["itunes_categories"])
    assert "image-chooser" not in str(form["itunes_artwork"])


def test_form_without_the_two_fields(podcast):
    form = modelform_factory(Podcast, form=GuidedPodcastForm, fields=["title"])(instance=podcast)
    assert set(form.fields) & {"itunes_artwork", "itunes_categories"} == set()


@pytest.mark.django_db
def test_podcast_page_explains_what_the_apps_need(admin_client, podcast):
    with translation.override("de"):
        form = Podcast.get_edit_handler().get_form_class()(instance=podcast)
        assert "Apple Podcasts verlangt ihn" in str(form.fields["description"].help_text)
        assert "Alle können sie im Feed" in str(form.fields["email"].help_text)
        assert "Code" in str(form.fields["email"].help_text)
    content = admin_client.get(reverse("wagtailadmin_pages:edit", args=(podcast.pk,))).content.decode()
    assert "Apple Podcasts requires it." in content
    assert "Spotify sends the code to it" in content
