"""Podcast feeds follow Apple's requirements: JPEG artwork, item author, no empty duration."""

import importlib
import io
import logging
from datetime import timedelta
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from django.apps import apps as django_apps
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.urls import reverse
from PIL import Image as PILImage

from cast.management.commands.media_stale import Command as MediaStaleCommand
from cast.models import ItunesArtWork, itunes as itunes_module

ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"

pytestmark = pytest.mark.django_db


@pytest.fixture
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    return tmp_path


def _artwork(width, height, *, image_format="WEBP", mode="RGBA", name="artwork.webp"):
    buffer = io.BytesIO()
    PILImage.new(mode, (width, height), (255, 0, 0, 0) if mode == "RGBA" else "red").save(buffer, format=image_format)
    artwork = ItunesArtWork(original=SimpleUploadedFile(name=name, content=buffer.getvalue()))
    artwork.save()
    return artwork


def _rss_item(client, podcast):
    url = reverse("cast:podcast_feed_rss", kwargs={"slug": podcast.slug, "audio_format": "m4a"})
    response = client.get(url)
    assert response.status_code == 200
    return ElementTree.fromstring(response.content).find("./channel/item")


def _reloaded(artwork):
    return ItunesArtWork.objects.get(pk=artwork.pk)


def _blue_webp():
    buffer = io.BytesIO()
    PILImage.new("RGB", (4, 4), "blue").save(buffer, format="WEBP")
    return buffer.getvalue()


def test_upload_stores_a_square_jpeg_cropped_from_a_webp_original(media_root):
    artwork = _artwork(40, 20)

    stored = _reloaded(artwork).feed_image.name
    assert stored.startswith("cast_images/itunes_artwork/feed/artwork-")
    assert stored.endswith(".jpg")
    assert artwork.get_feed_image_url() == f"/media/{stored}"
    with PILImage.open(media_root / stored) as image:
        assert image.format == "JPEG"
        assert image.size == (20, 20)
        assert image.getpixel((10, 10)) == (255, 255, 255)  # transparent areas turn white, not black
    with PILImage.open(media_root / artwork.original.name) as original:
        assert original.format == "WEBP"  # the upload itself is stored unchanged


def test_feed_image_is_scaled_down_to_the_apple_maximum(media_root, monkeypatch):
    monkeypatch.setattr(itunes_module, "FEED_ARTWORK_MAX_SIZE", 8)
    artwork = _artwork(30, 30, image_format="PNG", mode="RGB", name="artwork.png")

    with PILImage.open(media_root / artwork.feed_image.name) as image:
        assert image.format == "JPEG"
        assert image.size == (8, 8)


def test_feed_render_reads_the_stored_jpeg_without_rendering(media_root, mocker):
    artwork = _artwork(4, 4)
    render = mocker.spy(itunes_module, "render_feed_image")

    url = _reloaded(artwork).get_feed_image_url()

    assert url == f"/media/{artwork.feed_image.name}"
    assert render.call_count == 0


def test_every_upload_gets_a_new_feed_image_even_under_the_same_name(media_root):
    artwork = _artwork(4, 4)
    first = artwork.feed_image.name
    artwork.original.storage.delete(artwork.original.name)  # an overwriting storage keeps the name
    artwork.original = SimpleUploadedFile(name="artwork.webp", content=_blue_webp())
    artwork.save()

    stored = _reloaded(artwork).feed_image.name
    assert stored != first
    with PILImage.open(media_root / stored) as image:
        red, green, blue = image.getpixel((2, 2))
        assert blue > 200 and red < 50


def test_replacing_a_deferred_instance_stores_the_new_jpeg(media_root):
    artwork = _artwork(4, 4)
    deferred = ItunesArtWork.objects.defer("feed_image", "modified").get(pk=artwork.pk)
    deferred.original = SimpleUploadedFile(name="replacement.webp", content=_blue_webp())
    deferred.save()

    stored = _reloaded(artwork).feed_image.name
    assert stored == deferred.feed_image.name != artwork.feed_image.name
    with PILImage.open(media_root / stored) as image:
        assert image.getpixel((2, 2))[2] > 200


@pytest.mark.parametrize(
    ("update_fields", "renders", "width"),
    [(["original"], 1, 99), (["modified"], 0, 4)],
)
def test_partial_saves_render_only_for_the_original(media_root, mocker, update_fields, renders, width):
    artwork = _artwork(4, 4)
    artwork.original_width = 99
    render = mocker.spy(itunes_module, "render_feed_image")

    artwork.save(update_fields=update_fields)

    assert render.call_count == renders
    reloaded = _reloaded(artwork)
    assert reloaded.feed_image.name == artwork.feed_image.name != ""
    assert reloaded.original_width == width  # the dimensions are saved with the original


def test_partial_save_accepts_a_one_shot_iterable():
    artwork = _artwork(4, 4)
    created = artwork.created = artwork.created - timedelta(days=1)

    artwork.save(update_fields=iter(["original", "created"]))

    assert _reloaded(artwork).created == created


def test_feed_image_name_fits_the_field_for_long_original_names(media_root):
    stem = "x" * (100 - len("cast_images/itunes_artwork/.webp"))
    artwork = _artwork(4, 4, name=f"{stem}.webp")
    assert len(artwork.original.name) == 100

    stored = _reloaded(artwork).feed_image.name
    assert stored.endswith(".jpg")
    assert len(stored) <= 100


def test_unreadable_original_keeps_its_own_url(media_root, caplog):
    artwork = ItunesArtWork(original=SimpleUploadedFile(name="broken.webp", content=b"not an image"))

    with caplog.at_level(logging.WARNING, logger="cast.models.itunes"):
        artwork.save()

    assert _reloaded(artwork).feed_image.name == ""
    assert artwork.get_feed_image_url() == artwork.original.url
    assert "Could not make the feed JPEG" in caplog.text


def test_failed_render_keeps_the_whole_upload(media_root, mocker):
    def read_then_fail(source):
        source.read()
        raise OSError("synthetic render failure")

    mocker.patch.object(itunes_module, "render_feed_image", side_effect=read_then_fail)
    offsets = []
    storage_save = FileSystemStorage.save

    def record_offset(storage, name, content, **kwargs):
        offsets.append(content.tell())
        return storage_save(storage, name, content, **kwargs)

    mocker.patch.object(FileSystemStorage, "save", autospec=True, side_effect=record_offset)
    content = _blue_webp()
    artwork = ItunesArtWork(original=SimpleUploadedFile(name="artwork.webp", content=content))

    artwork.save()

    assert artwork.feed_image.name == ""
    assert offsets == [0]  # the storage gets the upload rewound
    assert (media_root / artwork.original.name).read_bytes() == content


@pytest.mark.parametrize(
    ("args", "kwargs"), [((False, False, None, None, "extra"), {}), ((False, False, "default"), {"using": "default"})]
)
def test_save_rejects_too_many_or_repeated_arguments(media_root, args, kwargs):
    artwork = _artwork(4, 4)

    with pytest.raises(TypeError):
        artwork.save(*args, **kwargs)


def test_positional_update_fields_render_the_jpeg(media_root, mocker):
    artwork = _artwork(4, 4)
    render = mocker.spy(itunes_module, "render_feed_image")

    artwork.save(False, False, None, ["original"])

    assert render.call_count == 1
    assert _reloaded(artwork).feed_image.name == artwork.feed_image.name != ""


def test_store_feed_image_without_original_stores_nothing():
    artwork = ItunesArtWork()

    assert itunes_module.store_feed_image(artwork.original, artwork.feed_image.storage) == ""


def test_migration_makes_the_jpeg_of_existing_artwork(media_root):
    migration = importlib.import_module("cast.migrations.0097_itunesartwork_feed_image")
    artwork = _artwork(4, 4)
    broken = ItunesArtWork(original=SimpleUploadedFile(name="broken.webp", content=b"not an image"))
    broken.save()
    missing = _artwork(4, 4, name="missing.webp")
    (media_root / missing.original.name).unlink()
    ItunesArtWork.objects.filter(pk=missing.pk).update(original_width=None, original_height=None)
    ItunesArtWork.objects.update(feed_image="")

    migration.make_feed_images(django_apps, SimpleNamespace(connection=connection))

    assert _reloaded(artwork).feed_image.name.endswith(".jpg")
    assert _reloaded(broken).feed_image.name == ""
    assert ItunesArtWork.objects.filter(pk=missing.pk).values_list("feed_image", flat=True).get() == ""


def test_media_stale_counts_the_feed_image_as_referenced(media_root):
    artwork = _artwork(4, 4)

    assert artwork.feed_image.name in MediaStaleCommand.get_cast_file_field_paths()
    assert MediaStaleCommand.is_referenced(artwork.feed_image.name)


def test_podcast_feed_uses_jpeg_artwork(client, podcast, media_root, use_dummy_cache_backend):
    podcast.itunes_artwork = _artwork(20, 20)
    podcast.save()
    url = reverse("cast:podcast_feed_rss", kwargs={"slug": podcast.slug, "audio_format": "m4a"})

    response = client.get(url)

    channel = ElementTree.fromstring(response.content).find("./channel")
    expected = f"http://testserver/media/{podcast.itunes_artwork.feed_image.name}"
    assert channel.find(f"{ITUNES}image").get("href") == expected
    assert channel.findtext("image/url") == expected
    assert expected.endswith(".jpg")


def test_item_author_falls_back_to_the_podcast_author(client, episode, use_dummy_cache_backend):
    podcast = episode.podcast
    podcast.author = "Podcast Author"
    podcast.save()
    episode.owner.first_name = episode.owner.last_name = ""
    episode.owner.save()

    item = _rss_item(client, podcast)

    assert item.findtext(f"{ITUNES}author") == "Podcast Author"


def test_item_author_prefers_the_owner_name(client, episode, use_dummy_cache_backend, settings):
    # Only the Django repository loads the owner's name; the cached default repository keeps the username.
    settings.CAST_REPOSITORY = "django"
    podcast = episode.podcast
    podcast.author = "Podcast Author"
    podcast.save()
    episode.owner.first_name, episode.owner.last_name = "Jane", "Doe"
    episode.owner.save()

    item = _rss_item(client, podcast)

    assert item.findtext(f"{ITUNES}author") == "Jane Doe"


def test_item_author_is_left_out_when_no_name_is_known(client, episode, use_dummy_cache_backend):
    episode.owner.first_name = episode.owner.last_name = ""
    episode.owner.save()

    item = _rss_item(client, episode.podcast)

    assert item.find(f"{ITUNES}author") is None


def test_missing_duration_leaves_out_itunes_duration_and_warns(client, episode, use_dummy_cache_backend, caplog):
    episode.podcast_audio.duration = None
    episode.podcast_audio.save()

    with caplog.at_level(logging.WARNING, logger="cast.feeds"):
        item = _rss_item(client, episode.podcast)

    assert item.find(f"{ITUNES}duration") is None
    assert f"Episode {episode.pk} has no audio duration" in caplog.text


def test_known_duration_is_written(client, episode, use_dummy_cache_backend):
    episode.podcast_audio.duration = timedelta(minutes=61, seconds=5)
    episode.podcast_audio.save()

    item = _rss_item(client, episode.podcast)

    assert item.findtext(f"{ITUNES}duration") == "1:01:05"
