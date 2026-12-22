import json
from io import BytesIO

import pytest
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from PIL import Image as PillowImage
from wagtail.images.models import Image

from cast.models import Post
from tests.factories import PostFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def gif_bytes():
    """An animated GIF that is larger than the regular image slot."""
    frames = [PillowImage.new("RGB", (1800, 1200), color) for color in ("red", "blue")]
    out = BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=100)
    return out.getvalue()


@pytest.fixture
def gif_image(gif_bytes):
    return Image.objects.create(title="gif", file=ContentFile(gif_bytes, name="animated.gif"))


@pytest.fixture
def gif_post(blog, gif_image):
    body = [
        {
            "type": "overview",
            "value": [
                {"type": "image", "value": gif_image.pk},
                {
                    "type": "gallery",
                    "value": {"layout": "default", "gallery": [{"type": "item", "value": gif_image.pk}]},
                },
            ],
        }
    ]
    post = PostFactory(owner=blog.owner, parent=blog, title="GIF", slug="gif", live=False)
    # Set the body afterwards: creating the post with it would already create the renditions.
    post.body = json.dumps(body)
    return post


def test_gif_is_published_with_still_renditions(gif_post, gif_image, blog, client):
    gif_post.save_revision().publish()

    renditions = {rendition.filter_spec: rendition for rendition in gif_image.renditions.all()}
    assert {"width-1110|format-jpeg", "width-1110|format-avif"} <= renditions.keys()
    for spec, rendition in renditions.items():
        with rendition.file.open("rb") as rendition_file, PillowImage.open(rendition_file) as pillow_image:
            assert pillow_image.format == ("JPEG" if spec.endswith("jpeg") else "AVIF")
            assert getattr(pillow_image, "n_frames", 1) == 1

    jpeg_url = renditions["width-1110|format-jpeg"].url
    for url in (
        gif_post.get_url(),
        blog.get_url(),
        reverse("cast:latest_entries_feed", kwargs={"slug": blog.slug}),
    ):
        response = client.get(url)
        assert response.status_code == 200
        assert jpeg_url in response.content.decode()


def test_gif_draft_preview(gif_post, gif_image, admin_client):
    gif_post.save_revision()
    response = admin_client.get(reverse("wagtailadmin_pages:view_draft", args=(gif_post.pk,)))
    assert response.status_code == 200
    rendition = gif_image.renditions.get(filter_spec="width-1110|format-jpeg")
    assert rendition.url in response.content.decode()


def test_live_image_replaced_with_gif(blog, body_with_image, image, admin_client, admin_user, client, gif_bytes):
    post = PostFactory(owner=blog.owner, parent=blog, title="replaced", slug="replaced", body=body_with_image)
    admin_user.is_superuser = True
    admin_user.save()
    response = admin_client.post(
        reverse("wagtailimages:edit", args=(image.pk,)),
        {
            "title": "replaced",
            "collection": image.collection_id,
            "tags": "",
            "description": "",
            "file": SimpleUploadedFile("replaced.gif", gif_bytes, "image/gif"),
        },
    )
    assert response.status_code == 302
    image.refresh_from_db()
    assert image.file.name.endswith(".gif")
    assert client.get(post.get_url()).status_code == 200

    Post.objects.get(pk=post.pk).sync_media_ids()
    call_command("sync_renditions")

    rendition = image.renditions.get(filter_spec="width-1110|format-jpeg")
    assert rendition.url in client.get(post.get_url()).content.decode()
