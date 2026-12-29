import pytest
from django.core.cache import cache

from cast.models import Episode, Post
from cast.models.image_renditions import (
    get_all_filterstrings,
    get_gallery_thumbnail_srgb_counterpart_filterstrings,
    get_obsolete_and_missing_rendition_strings,
)


@pytest.mark.django_db
def test_post_image_in_get_all_images_from_queryset(post_with_image):
    # Given a post with an image
    [post_image] = post_with_image.images.all()
    # When we get all images from the queryset including the post
    post_queryset = Post.objects.filter(pk=post_with_image.pk).prefetch_related("images")
    all_images = {image for image_type, image in Post.get_all_images_from_queryset(post_queryset)}
    # Then the image should be in the list
    assert post_image in all_images


@pytest.mark.django_db
def test_post_image_from_gallery_in_get_all_images_from_queryset(post_with_gallery):
    # Given a post with a gallery with an image
    [gallery_image] = post_with_gallery.gallery_images.all()
    # When we get all images from the queryset including the post
    post_queryset = Post.objects.filter(pk=post_with_gallery.pk).prefetch_related("gallery_images")
    all_images = {image for image_type, image in Post.get_all_images_from_queryset(post_queryset)}
    # Then the image should be in the list
    assert gallery_image in all_images


@pytest.mark.django_db
def test_post_get_all_renditions_from_queryset(post_with_image):
    image = post_with_image.images.first()
    post_queryset = Post.objects.filter(pk=post_with_image.pk).prefetch_related("gallery_images")
    all_renditions = list(Post.get_all_renditions_from_queryset(post_queryset))
    assert all_renditions == [image.pk]


class StubWagtailImage:
    class File:
        name = "test.jpg"

    pk = 1
    width = 6000
    height = 4000
    file = File()


class SecondStubWagtailImage(StubWagtailImage):
    pk = 2


def test_post_get_all_required_filter_strings():
    # Given an iterator ofr images with types
    images = [("regular", StubWagtailImage())]
    # When we get all required filter strings for the image
    required_filter_strings = {fs for ipk, fs in get_all_filterstrings(images)}  # type: ignore
    # Then the required filter strings should be in the list
    assert "width-1110" in required_filter_strings


class RenditionQuerysetStub:
    unrelated_width_pk = 3
    wagtail_admin_pk = 4
    unrelated_fill_pk = 5
    old_gallery_thumbnail_pk = 6
    old_gallery_jpeg_thumbnail_pk = 7
    unrelated_format_pk = 8
    unrelated_width_format_pk = 9
    modal_srgb_pk = 10
    same_filter_other_image_pk = 11
    srgb_gallery_thumbnail_pk = 12
    srgb_gallery_avif_thumbnail_pk = 13

    def __iter__(self):
        return iter(())

    def values_list(self, *_args):
        return [
            (self.unrelated_width_pk, 1, "width-400", "a.jpg"),
            (self.wagtail_admin_pk, 1, "max-165x165", "a.jpg"),
            (self.unrelated_fill_pk, 1, "fill-1x1", "a.jpg"),
            (self.old_gallery_thumbnail_pk, 1, "width-120|format-avif", "a.jpg"),  # old pre-srgb gallery thumbnail
            (self.old_gallery_jpeg_thumbnail_pk, 1, "width-120", "a.jpg"),  # old pre-srgb gallery thumbnail
            (self.unrelated_format_pk, 1, "format-webp", "a.jpg"),
            (self.unrelated_width_format_pk, 1, "width-800|format-webp", "a.jpg"),
            (self.modal_srgb_pk, 1, "width-1110|srgb", "a.jpg"),
            (self.same_filter_other_image_pk, 2, "width-120|format-avif", "a.jpg"),
            (self.srgb_gallery_thumbnail_pk, 1, "width-120|srgb", "a.jpg"),
            (self.srgb_gallery_avif_thumbnail_pk, 1, "width-120|srgb|format-avif", "a.jpg"),
        ]


@pytest.mark.django_db
def test_post_get_obsolete_and_missing_rendition_strings(mocker):
    # Given an iterator of images with types
    images = [("gallery", StubWagtailImage()), ("regular", SecondStubWagtailImage())]
    # And a stub for the Rendition queryset
    rendition_queryset = RenditionQuerysetStub()
    mocker.patch("cast.models.pages.Rendition.objects.filter", return_value=rendition_queryset)
    # When we get all obsolete and missing renditions for the images
    obsolete_renditions, missing_renditions = get_obsolete_and_missing_rendition_strings(images)
    # Then only old gallery thumbnail sRGB-policy counterparts should be considered obsolete
    assert obsolete_renditions == {
        rendition_queryset.old_gallery_thumbnail_pk,
        rendition_queryset.old_gallery_jpeg_thumbnail_pk,
    }
    # Then the missing renditions should be in the list
    assert "width-240|srgb" in missing_renditions[1]


def test_gallery_thumbnail_srgb_counterpart_filterstrings_handles_missing_thumbnail_slot(settings):
    settings.CAST_GALLERY_IMAGE_SLOT_DIMENSIONS = [(1110, 740)]

    counterparts = list(get_gallery_thumbnail_srgb_counterpart_filterstrings(StubWagtailImage()))  # type: ignore[arg-type]

    assert counterparts == []


def test_post_get_obsolete_and_missing_rendition_strings_for_disabled_srgb_policy(mocker, settings):
    settings.CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB = False
    images = [("gallery", StubWagtailImage())]
    rendition_queryset = RenditionQuerysetStub()
    mocker.patch("cast.models.pages.Rendition.objects.filter", return_value=rendition_queryset)

    obsolete_renditions, missing_renditions = get_obsolete_and_missing_rendition_strings(images)

    assert obsolete_renditions == {
        rendition_queryset.srgb_gallery_thumbnail_pk,
        rendition_queryset.srgb_gallery_avif_thumbnail_pk,
    }
    assert "width-240" in missing_renditions[1]


@pytest.mark.django_db
@pytest.mark.parametrize("linked", [True, False], ids=["linked", "not linked"])
def test_pages_with_an_image_in_the_text_work_while_the_storage_fails(
    client, blog, post_with_image, podcast, episode, monkeypatch, linked
):
    """Of an image that is not linked to its post, the page creates the renditions itself."""
    [image] = post_with_image.images.all()
    Episode.objects.filter(pk=episode.pk).update(body=post_with_image.body)
    for page in (post_with_image, episode):
        page.images.set([image] if linked else [])
    image.renditions.all().delete()
    cache.clear()
    asked = []

    def no_answer(name, mode="rb"):
        asked.append(name)
        raise RuntimeError("no answer")

    monkeypatch.setattr(image.file.storage, "_open", no_answer)
    pages = [post_with_image, episode, blog, podcast]
    for url in [page.get_url() for page in pages] + [f"{blog.get_url()}?search=entry"]:
        response = client.get(url)
        assert response.status_code == 200, url
        assert f'src="{image.file.url}"' in response.content.decode(), url
    assert bool(asked) is not linked
