"""What visitors get as the cover of a post: a small picture that every browser shows, not the original."""

import json
from io import BytesIO

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import connection
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from PIL import Image as PILImage
from wagtail.images.models import Image

from cast.models import Contributor, Post
from cast.models.image_renditions import get_all_filterstrings, get_obsolete_and_missing_rendition_strings
from cast.models.pages import SOCIAL_COVER_RENDITION_SPEC
from cast.models.repository import BlogIndexContext, FeedContext, PostDetailContext
from cast.rendition_tasks import create_draft_renditions
from cast.renditions import PODLOVE_POSTER_RENDITION_SPEC, get_cover_image_url, get_stand_in

from .factories import PostFactory

pytestmark = pytest.mark.django_db


def create_image(name="cover.jpg", fmt="JPEG", size=(1200, 800)):
    output = BytesIO()
    PILImage.new("RGB", size, "teal").save(output, format=fmt)
    return Image.objects.create(title="Cover", file=ContentFile(output.getvalue(), name=name))


def poster_url(image):
    return image.renditions.get(filter_spec=PODLOVE_POSTER_RENDITION_SPEC).url


def add_posts(blog, covers, start=0):
    for index, cover in enumerate(covers, start):
        blog.add_child(instance=Post(title=f"Post {index}", slug=f"post-{index}", cover_image=cover))


def listed_covers(rf, blog):
    # A request reads the blog from the database, too.
    context = BlogIndexContext.create_from_django_models(rf.get("/"), type(blog).objects.get(pk=blog.pk))
    return {post.title: post.cover_image_url for post in context.pagination_context["object_list"]}


@pytest.mark.parametrize("name, fmt", [("cover.jpg", "JPEG"), ("cover.heic", "HEIF"), ("cover.tif", "TIFF")])
def test_cover_is_a_small_webp(rf, blog, name, fmt):
    image = create_image(name, fmt)
    add_posts(blog, [image])
    post = blog.get_children().get().specific

    urls = {
        "list": listed_covers(rf, blog)["Post 0"],
        "detail": PostDetailContext.create_from_django_models(rf.get("/"), post).cover_image_url,
    }

    assert urls == {"list": poster_url(image), "detail": poster_url(image)}
    with image.renditions.get(filter_spec=PODLOVE_POSTER_RENDITION_SPEC).file.open() as stored:
        with PILImage.open(stored) as picture:
            assert (picture.format, picture.size) == ("WEBP", (512, 341))


@pytest.mark.parametrize("name, fmt", [("cover.jpg", "JPEG"), ("cover.heic", "HEIF")])
def test_cover_of_the_blog_stands_in_with_the_same_size(rf, blog, name, fmt):
    blog.cover_image = create_image(name, fmt)
    blog.save()
    add_posts(blog, [None])

    assert listed_covers(rf, blog) == {"Post 0": poster_url(blog.cover_image)}
    assert blog.get_cover_image_context()["cover_image_url"] == poster_url(blog.cover_image)


def test_lists_need_no_query_per_cover(rf, blog, django_assert_num_queries):
    add_posts(blog, [create_image()])
    listed_covers(rf, blog)  # creates the rendition
    with CaptureQueriesContext(connection) as one:
        listed_covers(rf, blog)
    add_posts(blog, [create_image() for _ in range(3)], start=1)
    listed_covers(rf, blog)

    with django_assert_num_queries(len(one)):
        assert len(set(listed_covers(rf, blog).values())) == 4


def test_one_new_cover_of_many_posts_is_scaled_once(rf, blog, mocker):
    image = create_image()
    add_posts(blog, [image] * 3)
    scale = mocker.spy(Image, "generate_rendition_file")

    assert set(listed_covers(rf, blog).values()) == {poster_url(image)}
    assert scale.call_count == 1


def feed_context(rf, blog):
    return FeedContext.create_from_django_models(
        request=rf.get("/"), blog=blog, post_queryset=blog.unfiltered_published_posts
    )


def test_feeds_name_originals_that_every_browser_shows(rf, blog):
    covers = [create_image(), create_image("moving.gif", "GIF")]
    add_posts(blog, covers)
    blog.cover_image = create_image()

    context = feed_context(rf, blog)

    urls = set(context.queryset_data.cover_by_post_id.values())
    assert urls == {image.file.url for image in covers}
    assert Post.get_cover_image_context({"render_for_feed": True}, blog)["cover_image_url"] == (
        blog.cover_image.file.url
    )
    assert not any(image.renditions.exists() for image in [*covers, blog.cover_image])


def test_feeds_do_not_name_heic(rf, blog):
    covers = [create_image("a.heic", "HEIF"), create_image("b.heic", "HEIF")]
    add_posts(blog, covers)

    context = feed_context(rf, blog)

    assert set(context.queryset_data.cover_by_post_id.values()) == {poster_url(image) for image in covers}


def test_svg_stays_and_a_broken_cover_counts_as_none(mocker):
    svg = Image(title="Old", file="original_images/old.svg", width=1, height=1)
    assert get_cover_image_url(svg) == svg.file.url
    broken = create_image()
    broken.file.storage.delete(broken.file.name)
    assert get_cover_image_url(broken) == ""
    assert get_cover_image_url(None) == ""


def lose_file_names(image, *filter_specs):
    """The rows of the renditions are there, but name no file."""
    for filter_spec in filter_specs:
        image.get_rendition(filter_spec)
    image.renditions.update(file="")
    image.refresh_from_db()  # forgets the renditions
    cache.clear()


def test_small_cover_without_a_file_counts_as_none(client, rf, blog, caplog):
    image = create_image()
    blog.add_child(instance=Post(title="Post", slug="post", cover_image=image))
    post = Post.objects.get()
    lose_file_names(image, PODLOVE_POSTER_RENDITION_SPEC, SOCIAL_COVER_RENDITION_SPEC)

    for address in (blog.get_url(), post.get_url()):
        assert client.get(address).status_code == 200
    assert listed_covers(rf, blog) == {"Post": ""}
    assert post.get_cover_image_poster_url(request=None, blog=blog) == ""
    assert "Could not create the rendition" in caplog.text


@pytest.mark.parametrize("kind", ["image", "gallery"])
def test_the_original_stands_in_for_pictures_without_a_file(client, blog, kind):
    image = create_image("photo.jpg", size=(3000, 2000))
    value = image.pk if kind == "image" else {"gallery": [{"type": "item", "value": image.pk}], "layout": "default"}
    body = json.dumps([{"type": "overview", "value": [{"type": kind, "value": value}]}])
    post = PostFactory(owner=blog.owner, parent=blog, title="Post", slug="post", body=body)
    lose_file_names(image, *(spec for _, spec in get_all_filterstrings(post.get_all_images())))

    for address in (blog.get_url(), post.get_url()):
        response = client.get(address)
        assert response.status_code == 200
        assert image.file.url in response.content.decode()


def test_no_stand_in_without_a_file():
    image = create_image("photo.heic", "HEIF")
    lose_file_names(image, "max-165x165")

    address, _ = get_stand_in(image, image.renditions.all())

    assert address.startswith("data:image/svg+xml,")


def test_avatar_without_a_file_counts_as_none():
    image = create_image("avatar.jpg")
    lose_file_names(image, Contributor.AVATAR_RENDITION_FILTER)

    assert Contributor(display_name="Ada", slug="ada", avatar=image).get_avatar_rendition_url() == ""


def test_player_in_the_list_gets_no_heic(rf, episode):
    episode.cover_image = image = create_image("cover.heic", "HEIF")
    episode.save()
    context = BlogIndexContext.create_from_django_models(rf.get("/"), episode.podcast)
    [listed] = context.pagination_context["object_list"]

    html = render_to_string(
        "cast/audio/audio.html", {"value": episode.podcast_audio, "page": listed, "podlove_load_mode": "facade"}
    )

    assert f'<img src="{poster_url(image)}"' in html
    assert ".heic" not in html


def test_page_and_social_networks_get_no_heic(client, post):
    post.cover_image = create_image("cover.heic", "HEIF")
    post.save()

    html = client.get(post.get_url()).content.decode()

    assert 'property="og:image" content="http' in html
    assert ".heic" not in html


@pytest.mark.parametrize("name, fmt", [("cover.jpg", "JPEG"), ("cover.heic", "HEIF")])
def test_public_api_names_no_heic(client, post, name, fmt):
    post.cover_image = image = create_image(name, fmt)
    post.save()

    page = client.get(reverse("cast:api:wagtail:pages:detail", args=[post.pk])).json()

    download_url = page["cover_image"]["meta"]["download_url"]
    if fmt == "JPEG":
        assert download_url == image.file.url
    else:
        assert download_url == image.renditions.get(filter_spec="max-2560x2560|format-jpeg").url
    assert page["cover_image_poster_url"].endswith(poster_url(image))


def test_public_api_has_no_address_of_a_broken_heic(client, post):
    post.cover_image = image = create_image("cover.heic", "HEIF")
    post.save()
    image.file.storage.delete(image.file.name)

    page = client.get(reverse("cast:api:wagtail:pages:detail", args=[post.pk])).json()

    assert page["cover_image"]["meta"]["download_url"] == ""


def test_avatar_is_no_heic(rf):
    image = create_image("avatar.heic", "HEIF")
    contributor = Contributor(display_name="Ada", slug="ada", avatar=image)

    url = contributor.get_avatar_url(rf.get("/"))

    assert url == f"http://testserver{image.renditions.get(filter_spec=Contributor.AVATAR_RENDITION_FILTER).url}"
    assert not url.endswith(".heic")


def test_the_task_creates_the_renditions_whose_rows_name_no_file(settings):
    settings.CAST_IMAGE_FORMATS = ["jpeg"]
    image = create_image()
    images = [("gallery", image)]
    lose_file_names(image, *(spec for _, spec in get_all_filterstrings(images)))
    rows = set(image.renditions.values_list("pk", flat=True))
    assert rows

    create_draft_renditions.func(image.pk, "default", ["gallery"])

    stored = image.renditions.filter(pk__in=rows)
    assert stored.count() == len(rows)
    assert all(rendition.file and rendition.file.storage.exists(rendition.file.name) for rendition in stored)
    assert get_obsolete_and_missing_rendition_strings(images) == (set(), {})
