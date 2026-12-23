"""Blocks have to render on pages that put no repository into the template context."""

import json
import re
from io import BytesIO

import pytest
from django.contrib.staticfiles import finders
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image as PILImage
from wagtail.blocks import StreamBlock
from wagtail.images.blocks import ImageChooserBlock
from wagtail.images.models import Image

from cast.blocks import GalleryBlock
from cast.devdata import create_image
from cast.post_body_blocks import default_content_blocks
from tests.factories import HomePageFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def home_page(site):
    return HomePageFactory(parent=site.root_page, title="Start", slug="start")


@pytest.fixture
def big_image(db):
    content = BytesIO()
    PILImage.new("RGB", (400, 300), "red").save(content, format="JPEG")
    return Image.objects.create(title="big", file=SimpleUploadedFile("big.jpg", content.getvalue()))


def set_body(page, *blocks):
    page.body = json.dumps([{"type": kind, "value": value} for kind, value in blocks])
    page.save()


def test_home_page_renders_image_and_gallery(client, home_page, big_image):
    set_body(home_page, ("paragraph", "<p>Text</p>"), ("image", big_image.pk), ("gallery", [big_image.pk]))

    response = client.get(home_page.get_url())

    assert response.status_code == 200
    html = response.content.decode()
    assert "<p>Text</p>" in html
    assert 'class="cast-image"' in html
    assert 'class="cast-gallery-thumbnail"' in html
    # The first request creates the renditions, later ones reuse them.
    assert f'src="{big_image.get_rendition("width-107|srgb").url}"' in html
    renditions = {rendition.pk for rendition in big_image.renditions.all()}
    client.get(home_page.get_url())
    assert {rendition.pk for rendition in big_image.renditions.all()} == renditions


def test_home_page_links_only_existing_static_files(client, home_page):
    """With a manifest storage, as on most sites, one unknown static file answers the page with a 500."""
    html = client.get(home_page.get_url()).content.decode()
    paths = re.findall(r'(?:href|src)="/static/([^"]+)"', html)
    assert "cast/css/bootstrap4/cast.css" in paths
    assert [path for path in paths if finders.find(path) is None] == []


def test_home_page_renders_when_the_original_file_is_missing(client, home_page, big_image, caplog):
    cached = big_image.get_rendition("format-avif")
    big_image.file.storage.delete(big_image.file.name)
    set_body(home_page, ("image", big_image.pk), ("gallery", [big_image.pk]))

    response = client.get(home_page.get_url())

    assert response.status_code == 200
    assert cached.url in response.content.decode()
    assert f"Cannot open the original of image {big_image.pk};" in caplog.text


def test_gallery_without_repository_loads_known_renditions_at_once(home_page, django_assert_num_queries):
    images = [create_image() for _ in range(3)]
    block = GalleryBlock(ImageChooserBlock())
    block.render(images, context={"page": home_page})

    images = list(Image.objects.filter(pk__in=[image.pk for image in images]))
    with django_assert_num_queries(1):
        block.render(images, context={"page": home_page})


def form_data(page, *blocks):
    data = {
        "title": page.title,
        "slug": page.slug,
        "comments-TOTAL_FORMS": 0,
        "comments-INITIAL_FORMS": 0,
        "body-count": len(blocks),
    }
    for index, (kind, value) in enumerate(blocks):
        data |= {f"body-{index}-deleted": "", f"body-{index}-order": index, f"body-{index}-type": kind}
        if kind == "gallery":
            data |= {f"body-{index}-value-count": len(value)}
            for position, pk in enumerate(value):
                data |= {
                    f"body-{index}-value-{position}-deleted": "",
                    f"body-{index}-value-{position}-order": position,
                    f"body-{index}-value-{position}-value": pk,
                }
        else:
            data[f"body-{index}-value"] = value
    return data


def test_home_page_editor_and_preview_with_image_and_gallery(admin_client, home_page, big_image):
    set_body(home_page, ("image", big_image.pk), ("gallery", [big_image.pk]))
    assert admin_client.get(reverse("wagtailadmin_pages:edit", args=[home_page.pk])).status_code == 200

    preview_url = reverse("wagtailadmin_pages:preview_on_edit", args=[home_page.pk])
    data = form_data(home_page, ("image", big_image.pk), ("gallery", [big_image.pk, ""]))
    assert admin_client.post(preview_url, data).json() == {"is_valid": True, "is_available": True}
    response = admin_client.get(preview_url)

    assert response.status_code == 200
    html = response.content.decode()
    assert html.count('class="cast-image"') == 1
    assert html.count('class="cast-gallery-thumbnail"') == 1

    data["action-publish"] = "action-publish"
    data["body-1-value-count"] = 1
    edit_url = reverse("wagtailadmin_pages:edit", args=[home_page.pk])
    assert admin_client.post(edit_url, data).status_code == 302
    home_page.refresh_from_db()
    assert home_page.live
    assert [block.block_type for block in home_page.body] == ["image", "gallery"]
    assert admin_client.get(home_page.get_url()).status_code == 200


def test_home_page_gallery_keeps_item_ids_in_the_editor(home_page, big_image):
    set_body(home_page, ("gallery", [{"type": "item", "id": "first", "value": big_image.pk}]))
    home_page.refresh_from_db()
    gallery = home_page.body[0]
    [item] = gallery.block.get_form_state(gallery.value)
    assert (item["id"], item["value"]["id"]) == ("first", big_image.pk)


def test_home_page_api(client, home_page, big_image):
    set_body(home_page, ("image", big_image.pk), ("gallery", [big_image.pk]))
    response = client.get(reverse("cast:api:wagtail:pages:detail", args=[home_page.pk]))
    assert response.status_code == 200


@pytest.mark.parametrize("with_context", [False, True])
def test_every_media_block_renders_without_repository(with_context, home_page, image, audio, video):
    context = {"page": home_page} if with_context else None
    block = StreamBlock(default_content_blocks())
    value = block.to_python(
        [
            {"type": "image", "value": image.pk},
            {"type": "gallery", "value": {"layout": "default", "gallery": [image.pk]}},
            {"type": "gallery", "value": {"layout": "htmx", "gallery": [image.pk]}},
            {"type": "audio", "value": audio.pk},
            {"type": "video", "value": video.pk},
        ]
    )
    rendered = [child.render(context=context) for child in value]
    assert "cast-image" in rendered[0]
    assert "cast-gallery-thumbnail" in rendered[1]
    assert ("<podlove-player" in rendered[3]) is with_context
    assert "<video" in rendered[4]
