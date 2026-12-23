"""Replacing the file of an image that posts use refreshes the renditions by itself."""

import json
import logging
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django_tasks.backends.immediate import ImmediateBackend
from PIL import Image as PillowImage
from wagtail.images.models import Image

from cast import rendition_tasks
from cast.blocks import get_srcset_images_for_slots
from cast.checks import check_rendition_task_backend
from cast.models import image_renditions
from cast.rendition_tasks import create_replaced_image_renditions
from cast.renditions import Height, Rectangle, RenditionFilters, Width
from tests.factories import PostFactory

pytestmark = pytest.mark.django_db


def picture(image_format, color="red", size=(1800, 1200)):
    out = BytesIO()
    PillowImage.new("RGB", size, color).save(out, image_format)
    return out.getvalue()


@pytest.fixture
def large_image(image):
    return Image.objects.create(
        title="large", file=ContentFile(picture("JPEG"), name="large.jpg"), collection=image.collection
    )


@pytest.fixture
def post_with_images(blog, large_image):
    body = [
        {
            "type": "overview",
            "value": [
                {"type": "image", "value": large_image.pk},
                {
                    "type": "gallery",
                    "value": {"layout": "default", "gallery": [{"type": "item", "value": large_image.pk}]},
                },
            ],
        }
    ]
    return PostFactory(owner=blog.owner, parent=blog, title="pictures", slug="pictures", body=json.dumps(body))


@pytest.fixture
def edit(admin_client, admin_user, django_capture_on_commit_callbacks):
    admin_user.is_superuser = True
    admin_user.save()

    def edit(image, *, execute=True, **files):
        data = {"title": "edited", "collection": image.collection_id, "tags": "", "description": "", **files}
        with django_capture_on_commit_callbacks(execute=execute):
            response = admin_client.post(reverse("wagtailimages:edit", args=(image.pk,)), data)
        assert response.status_code == 302
        image.refresh_from_db()

    return edit


@pytest.mark.parametrize("image_format, suffix", [("JPEG", "jpg"), ("PNG", "png")])
def test_replaced_image_appears_in_the_live_post(post_with_images, large_image, edit, client, image_format, suffix):
    old_urls = {rendition.url for rendition in large_image.renditions.all()}
    assert old_urls

    edit(large_image, file=SimpleUploadedFile(f"new.{suffix}", picture(image_format, "blue")))

    html = client.get(post_with_images.get_url()).content.decode()
    renditions = {rendition.filter_spec: rendition for rendition in large_image.renditions.all()}
    jpeg = "width-1110" if image_format == "JPEG" else "width-1110|format-jpeg"
    assert {jpeg, "width-1110|format-avif", "width-120|srgb|format-avif"} <= renditions.keys()
    assert all(renditions[spec].url in html for spec in (jpeg, "width-1110|format-avif", "width-120|srgb|format-avif"))
    assert not any(url in html for url in old_urls)
    with renditions[jpeg].file.open("rb") as stored, PillowImage.open(stored) as rendition:
        red, _, blue = rendition.convert("RGB").getpixel((5, 5))
        assert blue > red


@pytest.mark.parametrize(
    "image_format, size", [("JPEG", (1800, 1200)), ("PNG", (1800, 1200)), ("AVIF", (1800, 1200)), ("PNG", (60, 40))]
)
def test_post_shows_the_new_original_until_the_renditions_exist(
    post_with_images, large_image, edit, client, image_format, size
):
    new_file = SimpleUploadedFile(f"new.{image_format.lower()}", picture(image_format, "blue", size))
    edit(large_image, execute=False, file=new_file)

    assert not large_image.renditions.exists()
    html = client.get(post_with_images.get_url()).content.decode()
    # No format is left out: the gallery modal keeps its previous image for an empty source.
    assert 'srcset=""' not in html
    assert 'src=""' not in html
    # The image block and the gallery thumbnail.
    assert html.count(f' src="{large_image.file.url}"') == 2
    assert f'srcset="{large_image.file.url} {size[0]}w"' in html


@pytest.mark.parametrize("change", ["title", "unused"])
def test_nothing_is_queued_without_need(post_with_images, large_image, image, edit, mocker, change):
    enqueue = mocker.patch.object(ImmediateBackend, "enqueue")
    if change == "title":
        edit(large_image)
    else:
        edit(image, file=SimpleUploadedFile("new.jpg", picture("JPEG", "blue")))
    # Wagtail queues its own index updates.
    queued = {call.args[0].func for call in enqueue.call_args_list}
    assert create_replaced_image_renditions.func not in queued


def test_the_configured_backend_gets_the_task(post_with_images, large_image, edit, mocker, settings):
    settings.CAST_RENDITION_TASK_BACKEND = "cast_transcripts"
    using = mocker.spy(rendition_tasks.create_replaced_image_renditions.__class__, "using")
    edit(large_image, file=SimpleUploadedFile("new.jpg", picture("JPEG", "blue")))
    assert [call.kwargs for call in using.call_args_list] == [{"backend": "cast_transcripts"}, {"priority": -10}]
    assert large_image.renditions.exists()


def test_a_queue_failure_keeps_the_saved_image(post_with_images, large_image, edit, settings, caplog):
    settings.CAST_RENDITION_TASK_BACKEND = "missing"
    with caplog.at_level(logging.ERROR, logger="cast.rendition_tasks"):
        edit(large_image, file=SimpleUploadedFile("new.jpg", picture("JPEG", "blue")))
    assert large_image.title == "edited"
    assert f"image {large_image.pk}" in caplog.text


def test_a_failed_lookup_keeps_the_saved_image(post_with_images, large_image, edit, monkeypatch, caplog):
    monkeypatch.setattr(rendition_tasks, "get_missing_renditions_for_used_image", Mock(side_effect=OSError))
    edit(large_image, file=SimpleUploadedFile("new.jpg", picture("JPEG", "blue")))
    assert large_image.title == "edited"
    assert f"replaced image {large_image.pk}" in caplog.text


@pytest.mark.parametrize("moment", ["create_missing_renditions_for_images", "_generate_rendition"])
def test_task_drops_renditions_of_an_original_replaced_meanwhile(post_with_images, large_image, monkeypatch, moment):
    large_image.renditions.all().delete()
    newer = Image.objects.create(title="newer", file=ContentFile(picture("PNG"), name="newer.png"))
    created = []
    create = image_renditions._generate_rendition
    module = rendition_tasks if moment == "create_missing_renditions_for_images" else image_renditions
    replaced = getattr(module, moment)

    def record(*args):
        created.append(create(*args))
        return created[-1]

    def replace_first(*args, **kwargs):
        Image.objects.filter(pk=large_image.pk).update(file=newer.file.name, file_hash=newer.file_hash)
        return replaced(*args, **kwargs)

    monkeypatch.setattr(image_renditions, "_generate_rendition", record)
    if moment == "_generate_rendition":
        replaced = record
    monkeypatch.setattr(module, moment, replace_first)
    create_replaced_image_renditions.func(large_image.pk, "default")

    assert created
    assert not large_image.renditions.exists()
    assert not any(rendition.file.storage.exists(rendition.file.name) for rendition in created)


@pytest.mark.parametrize("fill_missing_formats", [False, True])
def test_a_slot_with_higher_density_renditions_keeps_and_links_them(fill_missing_formats):
    # The slot became smaller, so only the former 1x and 2x widths are stored.
    stored = {"width-1110|format-jpeg": SimpleNamespace(url="/stored.jpg", width=1110)}
    image = Image(title="png", file="original.png", width=3000, height=2000)
    slot = Rectangle(Width(555), Height(370))
    filters = RenditionFilters.from_wagtail_image(image, slots=[slot], image_formats=["jpeg", "avif"])

    images = get_srcset_images_for_slots(
        image, "regular", stored, rendition_filters=filters, fill_missing_formats=fill_missing_formats
    )

    assert images[slot].srcset == {"jpeg": "/stored.jpg 1110w", "avif": ""}
    assert images[slot].src == {"jpeg": "/stored.jpg"}


def test_task_ignores_a_deleted_image(db):
    create_replaced_image_renditions.func(0, "default")


def test_images_of_a_custom_model_are_ignored(django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks() as callbacks:
        rendition_tasks.queue_replaced_image_renditions(object())
    assert callbacks == []


def test_backend_check(settings):
    assert check_rendition_task_backend(None) == []
    for wrong in ("missing", None, ["default"]):
        settings.CAST_RENDITION_TASK_BACKEND = wrong
        assert [error.id for error in check_rendition_task_backend(None)] == ["cast.E015"]
