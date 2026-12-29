"""Photos in the format of the iPhone: accepted as they are, shown to visitors as JPEG and AVIF."""

import re

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image as PILImage
from wagtail.images.models import Image

from cast import image_metadata
from cast.preview_media import FAILED_MARKER, PENDING_MARKER
from cast.rendition_tasks import create_draft_renditions
from tests.draft_renditions_test import body, commit, post, preview, save  # noqa: F401 (fixtures)
from tests.image_metadata_test import image_bytes
from tests.post_renditions_test import draft, empty_cache, make_image, publish, worker  # noqa: F401 (fixtures)
from tests.replaced_image_test import picture

pytestmark = pytest.mark.django_db


def upload(name, content=None):
    return SimpleUploadedFile(name, content or picture("HEIF"), content_type="image/heic")


@pytest.mark.parametrize("name", ["IMG_1.heic", "IMG_1.HEIC", "IMG_1.heif", "IMG_1.HEIF"])
def test_every_way_to_upload_takes_heic(admin_client, api_client, admin_user, name):
    admin_user.is_superuser = True
    admin_user.save()
    api_client.force_authenticate(user=admin_user)

    admin_client.post(reverse("wagtailimages:add"), {"title": "one", "file": upload(name)})
    many = admin_client.post(reverse("wagtailimages:add_multiple"), {"title": "many", "files[]": upload(name)})
    api = api_client.post(
        reverse("cast:api:editor_media_images"), {"title": "api", "file": upload(name)}, format="multipart"
    )

    assert many.json()["success"], many.json()
    assert api.status_code == 201, api.json()
    assert Image.objects.count() == 3
    assert all(image.file.name.lower().endswith(".heic") for image in Image.objects.all())


def test_a_heif_file_of_another_format_is_refused(admin_client, admin_user):
    admin_user.is_superuser = True
    admin_user.save()

    admin_client.post(reverse("wagtailimages:add"), {"title": "x", "file": upload("x.heif", picture("PNG"))})

    assert not Image.objects.exists()


def test_the_upload_page_offers_the_format(admin_client, admin_user):
    admin_user.is_superuser = True
    admin_user.save()

    html = admin_client.get(reverse("wagtailimages:add_multiple")).content.decode()

    assert re.search(r"accept-file-types=\S*heic\|heif", html)


def test_a_site_keeps_its_own_choice_of_formats(settings):
    settings.WAGTAILIMAGES_EXTENSIONS = ["png"]
    image_metadata.allow_heic_uploads()
    assert settings.WAGTAILIMAGES_EXTENSIONS == ["png"]
    del settings.WAGTAILIMAGES_EXTENSIONS
    image_metadata.allow_heic_uploads()
    assert settings.WAGTAILIMAGES_EXTENSIONS == ["avif", "gif", "jpg", "jpeg", "png", "webp", "heic", "heif"]


def addresses(html):
    """The addresses of all pictures of a page, whatever the attribute."""
    found = re.findall(r'(?:src|srcset|data-[\w-]*src(?:set)?|href|content)="([^"]*)"', html)
    return [part.split()[0] for value in found for part in value.split(", ") if part.strip()]


@pytest.mark.parametrize("theme", ["plain", "bootstrap4"])
def test_visitors_never_get_heic(worker, draft, publish, client, blog, theme):  # noqa: F811
    blog.template_base_dir = theme
    blog.save()
    post = draft([make_image("a.heic", "HEIF"), make_image("b.heic", "HEIF")])  # noqa: F811
    urls = [post.get_url(), blog.get_url(), blog.get_url() + "feed/rss.xml"]

    publish(post)
    assert len(worker.queued()) == 2, "the worker scales them, like other photos"
    for url in urls:
        html = client.get(url).content.decode()
        assert "original_images" not in html
        assert 'src=""' not in html and 'srcset=""' not in html

    worker.run()
    for url in urls:
        html = client.get(url).content.decode()
        assert "original_images" not in html
        assert "data:image/svg+xml" not in html
    pictures = [url for url in addresses(client.get(post.get_url()).content.decode()) if "/images/" in url]
    assert {url.rpartition(".")[2] for url in pictures} == {"jpg", "avif"}


def test_the_preview_of_wagtail_stands_in_until_the_worker_is_done(worker, draft, publish, client):  # noqa: F811
    image = make_image("a.heic", "HEIF")
    thumbnail = image.get_rendition("max-165x165")
    post = draft([image])  # noqa: F811
    publish(post)

    html = client.get(post.get_url()).content.decode()

    assert f'src="{thumbnail.url}"' in html
    with thumbnail.file.open() as stored, PILImage.open(stored) as raster:
        assert raster.format == "JPEG"


def test_a_draft_waits_for_the_worker(worker, post, save, preview):  # noqa: F811
    image = make_image("a.heic", "HEIF")
    save(post, gallery=[image])
    assert [task[0] for task in worker.queued(create_draft_renditions)] == [image.pk]
    assert PENDING_MARKER in preview(post)
    worker.run()
    assert PENDING_MARKER not in preview(post)


def test_the_preview_marks_a_broken_heic_without_showing_it(worker, post, save, preview):  # noqa: F811
    image = make_image("a.heic", "HEIF")
    image.file.storage.delete(image.file.name)
    save(post, gallery=[image])
    with pytest.raises(Exception, match="No such file"):
        create_draft_renditions.func(image.pk, "default", ["gallery"])

    html = preview(post)

    assert FAILED_MARKER in html and "original_images" not in html


def test_a_heic_with_a_position_loses_it(admin_client, admin_user):
    admin_user.is_superuser = True
    admin_user.save()
    admin_client.post(reverse("wagtailimages:add"), {"title": "x", "file": upload("x.heic", image_bytes("HEIF"))})
    [image] = Image.objects.all()
    with image.file.open() as stored, PILImage.open(stored) as raster:
        assert not image_metadata.has_gps(raster)
