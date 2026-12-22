"""Podcast feeds offer transparent artwork as podcast:image next to the opaque standard artwork."""

import importlib
import io
import logging
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from django.apps import apps as django_apps
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.urls import reverse
from django.utils import timezone
from PIL import Image as PILImage

from cast.management.commands.media_stale import Command as MediaStaleCommand
from cast.models import ItunesArtWork, itunes as itunes_module

ATOM = "{http://www.w3.org/2005/Atom}"
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
PODCAST = "{https://podcastindex.org/namespace/1.0/}"

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    return tmp_path


def _logo(image_format="WEBP", *, size=(20, 20), alpha=0):
    """A red square whose upper left pixel has the given alpha."""
    image = PILImage.new("RGBA", size, (255, 0, 0, 255))
    image.putpixel((0, 0), (255, 0, 0, alpha))
    buffer = io.BytesIO()
    image.save(buffer, format=image_format, lossless=True)
    return buffer.getvalue()


def _artwork(content, name="logo.webp"):
    artwork = ItunesArtWork(original=SimpleUploadedFile(name=name, content=content))
    artwork.save()
    return ItunesArtWork.objects.get(pk=artwork.pk)


def _channel(client, podcast, route="podcast_feed_rss"):
    response = client.get(reverse(f"cast:{route}", kwargs={"slug": podcast.slug, "audio_format": "m4a"}))
    assert response.status_code == 200
    root = ElementTree.fromstring(response.content)
    return root if route.endswith("atom") else root.find("./channel")


@pytest.mark.parametrize(
    ("image_format", "suffix", "mime_type"),
    [("WEBP", ".webp", "image/webp"), ("PNG", ".png", "image/png"), ("AVIF", ".avif", "image/avif")],
)
def test_transparent_original_is_copied_unchanged_with_its_real_type(media_root, image_format, suffix, mime_type):
    content = _logo(image_format)

    artwork = _artwork(content, name="misnamed.png")

    stored = artwork.feed_transparent_image.name
    assert stored.startswith("cast_images/itunes_artwork/feed/misnamed-")
    assert stored.endswith(suffix)
    assert artwork.feed_transparent_image_mime_type == mime_type
    assert (media_root / stored).read_bytes() == content
    assert (media_root / artwork.original.name).read_bytes() == content
    assert artwork.feed_image.name.endswith(".jpg")


def test_unsuitable_originals_are_not_offered(monkeypatch):
    opaque = io.BytesIO()
    PILImage.new("RGB", (20, 20), "red").save(opaque, format="PNG")
    unsuitable = {
        "without alpha channel": opaque.getvalue(),
        "with an opaque alpha channel": _logo(alpha=255),
        "not square": _logo(size=(20, 10)),
        "too many pixels": _logo(size=(21, 21)),
        "no format for podcast apps": _logo("TIFF"),
    }
    monkeypatch.setattr(itunes_module, "FEED_ARTWORK_MAX_SIZE", 20)

    for reason, content in unsuitable.items():
        artwork = _artwork(content)
        assert artwork.feed_transparent_image.name == "", reason
        assert artwork.feed_image.name.endswith(".jpg"), reason


def test_original_with_too_many_bytes_is_not_offered(monkeypatch):
    content = _logo()
    monkeypatch.setattr(itunes_module, "TRANSPARENT_ARTWORK_MAX_BYTES", len(content))
    assert _artwork(content).feed_transparent_image.name != ""

    monkeypatch.setattr(itunes_module, "TRANSPARENT_ARTWORK_MAX_BYTES", len(content) - 1)
    assert _artwork(content).feed_transparent_image.name == ""


def test_unreadable_original_is_only_reported_once(caplog):
    with caplog.at_level(logging.WARNING, logger="cast.models.itunes"):
        artwork = _artwork(b"not an image")

    assert artwork.feed_image.name == artwork.feed_transparent_image.name == ""
    assert len(caplog.records) == 1


def test_failed_copy_keeps_the_upload_and_the_jpeg(media_root, mocker, caplog):
    def read_then_fail(source):
        source.read()
        raise OSError("synthetic failure")

    mocker.patch.object(itunes_module, "transparent_artwork_suffix", side_effect=read_then_fail)

    with caplog.at_level(logging.WARNING, logger="cast.models.itunes"):
        artwork = _artwork(_logo())

    assert artwork.feed_transparent_image.name == ""
    assert artwork.feed_image.name.endswith(".jpg")
    assert (media_root / artwork.original.name).read_bytes() == _logo()
    assert "Could not store the transparent feed image" in caplog.text


def test_replaced_original_gets_a_new_url_or_none():
    artwork = _artwork(_logo())
    first = artwork.feed_transparent_image.name

    artwork.original.storage.delete(artwork.original.name)  # an overwriting storage keeps the name
    artwork.original = SimpleUploadedFile(name="logo.webp", content=_logo(alpha=100))
    artwork.save(update_fields=["original"])
    second = ItunesArtWork.objects.get(pk=artwork.pk).feed_transparent_image.name
    assert second not in {"", first}

    artwork.original = SimpleUploadedFile(name="logo.webp", content=_logo(alpha=255))
    artwork.save(update_fields=["original"])
    assert ItunesArtWork.objects.get(pk=artwork.pk).feed_transparent_image.name == ""


def test_partial_save_of_a_replaced_original_updates_the_published_width(client, podcast, use_dummy_cache_backend):
    podcast.itunes_artwork = artwork = _artwork(_logo())
    podcast.save()

    artwork.original = SimpleUploadedFile(name="large.webp", content=_logo(size=(30, 30)))
    artwork.save(update_fields=["original"])

    reloaded = ItunesArtWork.objects.get(pk=artwork.pk)
    assert (reloaded.original_width, reloaded.original_height) == (30, 30)
    assert _channel(client, podcast).find(f"{PODCAST}image").get("width") == "30"


def test_media_stale_counts_the_transparent_image_as_referenced():
    artwork = _artwork(_logo())

    assert artwork.feed_transparent_image.name in MediaStaleCommand.get_cast_file_field_paths()
    assert MediaStaleCommand.is_referenced(artwork.feed_transparent_image.name)


def test_migration_stores_the_copy_of_existing_artwork(media_root):
    migration = importlib.import_module("cast.migrations.0102_store_transparent_feed_images")
    transparent, opaque = _artwork(_logo()), _artwork(_logo(alpha=255))
    missing, without_jpeg = _artwork(_logo(), name="missing.webp"), _artwork(_logo(), name="no-jpeg.webp")
    (media_root / missing.original.name).unlink()
    ItunesArtWork.objects.update(feed_transparent_image="")
    ItunesArtWork.objects.filter(pk=without_jpeg.pk).update(feed_image="")

    migration.store_transparent_images(django_apps, SimpleNamespace(connection=connection))

    names = dict(ItunesArtWork.objects.values_list("pk", "feed_transparent_image"))
    assert (media_root / names.pop(transparent.pk)).read_bytes() == _logo()
    assert names == {opaque.pk: "", missing.pk: "", without_jpeg.pk: ""}


def test_migration_keeps_artwork_that_is_saved_during_the_copy(monkeypatch):
    migration = importlib.import_module("cast.migrations.0102_store_transparent_feed_images")
    replaced, saved_by_old_code, copied_before = (_artwork(_logo(), name=f"{name}.webp") for name in "abc")
    ItunesArtWork.objects.exclude(pk=copied_before.pk).update(feed_transparent_image="")
    store = itunes_module.store_transparent_feed_image

    def replace():
        artwork = ItunesArtWork.objects.get(pk=replaced.pk)
        artwork.original = SimpleUploadedFile(name="new.webp", content=_logo(alpha=100))
        artwork.save()

    def save_without_the_new_column():
        ItunesArtWork.objects.filter(pk=saved_by_old_code.pk).update(modified=timezone.now())

    meanwhile = {replaced.original.name: replace, saved_by_old_code.original.name: save_without_the_new_column}

    def slow_store(original, storage):
        if save := meanwhile.pop(original.name, None):
            save()
        return store(original, storage)

    monkeypatch.setattr(itunes_module, "store_transparent_feed_image", slow_store)

    migration.store_transparent_images(django_apps, SimpleNamespace(connection=connection))

    assert not meanwhile
    names = dict(ItunesArtWork.objects.values_list("pk", "feed_transparent_image"))
    assert names[replaced.pk].startswith("cast_images/itunes_artwork/feed/new-")
    assert names[saved_by_old_code.pk] == ""
    assert names[copied_before.pk] == copied_before.feed_transparent_image.name
    assert not migration.Migration.atomic  # or a slow storage would hold row locks and a snapshot


@pytest.mark.parametrize("repository", ["default", "django"])
@pytest.mark.parametrize("route", ["podcast_feed_rss", "podcast_feed_atom"])
def test_podcast_feeds_offer_the_transparent_image(
    client, podcast, settings, use_dummy_cache_backend, route, repository
):
    settings.CAST_REPOSITORY = repository
    podcast.itunes_artwork = _artwork(_logo())
    podcast.save()

    channel = _channel(client, podcast, route)

    images = channel.findall(f"{PODCAST}image")
    assert [image.attrib for image in images] == [
        {
            "href": f"http://testserver/media/{podcast.itunes_artwork.feed_transparent_image.name}",
            "purpose": "artwork",
            "type": "image/webp",
            "aspect-ratio": "1/1",
            "alt": podcast.title,
            "width": "20",
        }
    ]
    # The standard artwork stays the JPEG.
    jpeg = f"http://testserver/media/{podcast.itunes_artwork.feed_image.name}"
    assert channel.find(f"{ITUNES}image").get("href") == jpeg
    ns = ATOM if route.endswith("atom") else ""
    assert channel.findtext(f"{ns}image/{ns}url") == jpeg


def test_feed_without_transparent_artwork_has_no_podcast_image(client, podcast, use_dummy_cache_backend):
    assert _channel(client, podcast).find(f"{PODCAST}image") is None

    podcast.itunes_artwork = _artwork(_logo(alpha=255))
    podcast.save()
    channel = _channel(client, podcast)

    assert channel.find(f"{PODCAST}image") is None
    assert channel.find(f"{ITUNES}image") is not None
