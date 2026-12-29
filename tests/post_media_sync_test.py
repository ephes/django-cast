from datetime import timedelta

import pytest
from django.core.management import call_command
from django.utils import timezone

from cast.devdata import create_image
from cast.models import sync_media_ids
from cast.post_media import prepare_post_media, prepare_published_post_media


@pytest.mark.parametrize(
    "from_database, from_body, expected_to_add, expected_to_remove",
    [
        # from_database, from_body, expected_to_add, expected_to_remove
        ({}, {}, {}, {}),
        ({}, {"video": {1}}, {"video": {1}}, {}),  # add video
        ({"video": {1}}, {}, {}, {"video": {1}}),  # remove video
        ({"video": {1}}, {"video": {2}}, {"video": {2}}, {"video": {1}}),  # add video 2, remove video 1
        # add + remove different media types
        (
            {"audio": {0}, "video": {1}},
            {"video": {2}, "audio": {1}},
            {"audio": {1}, "video": {2}},
            {"video": {1}, "audio": {0}},
        ),
    ],
)
def test_sync_media_ids(from_database, from_body, expected_to_add, expected_to_remove):
    assert sync_media_ids(from_database, from_body) == (expected_to_add, expected_to_remove)


@pytest.mark.django_db()
def test_post_media_sync(post_with_gallery, python_body, body):
    post = post_with_gallery

    # make sure the gallery images from the body were added to the post
    [image] = post.gallery_images.all()
    assert post.media_ids_from_body["gallery"] == {image.pk}

    # make sure removing the gallery from the body removes them from the db
    post.body = body
    post.save()
    assert list(post.gallery_images.all()) == [image]

    prepare_post_media(post)
    assert not post.gallery_images.exists()


@pytest.mark.django_db()
def test_images_of_all_galleries_are_collected_once(post, image):
    other = create_image()
    galleries = [[image.pk, 999999], [other.pk, image.pk], [999999], []]  # 999999 does not exist
    post.body = [
        {
            "type": "overview",
            "value": [
                {"type": "gallery", "value": {"gallery": [{"type": "item", "value": pk} for pk in gallery]}}
                for gallery in galleries
            ],
        }
    ]
    post.save(sync_media=True)

    assert set(post.gallery_images.all()) == {image, other}
    assert not post.images.exists()
    assert {(kind, item.pk) for kind, item in post.get_all_images()} == {("gallery", image.pk), ("gallery", other.pk)}

    other.delete()
    assert list(post.gallery_images.all()) == [image]


@pytest.mark.django_db()
def test_publishing_prepares_post_media(post_with_image):
    image = post_with_image.images.first()
    post_with_image.images.remove(image)

    post_with_image.save_revision().publish()

    assert image in post_with_image.images.all()


@pytest.mark.django_db()
def test_scheduling_initial_publication_defers_media_preparation(monkeypatch, blog, body_with_image):
    from tests.factories import PostFactory

    calls = []
    monkeypatch.setattr("cast.post_media.prepare_post_media", calls.append)
    post = PostFactory(
        owner=blog.owner,
        parent=blog,
        title="future post",
        slug="future-post",
        live=False,
        first_published_at=None,
        go_live_at=timezone.now() + timedelta(days=1),
        body=body_with_image,
    )
    calls.clear()

    post.save_revision().publish()

    assert calls == []


@pytest.mark.django_db()
def test_scheduled_publication_prepares_media_when_post_goes_live(monkeypatch, blog, body_with_image):
    from tests.factories import PostFactory

    calls = []
    monkeypatch.setattr("cast.rendition_tasks.queue_post_renditions", calls.append)
    due = timezone.now() - timedelta(minutes=1)
    post = PostFactory(
        owner=blog.owner,
        parent=blog,
        title="due post",
        slug="due-post",
        live=False,
        first_published_at=None,
        go_live_at=due,
        body=body_with_image,
    )
    calls.clear()
    post.save_revision(approved_go_live_at=due)

    call_command("publish_scheduled", verbosity=0)

    assert [candidate.pk for candidate in calls] == [post.pk]


@pytest.mark.django_db()
def test_scheduling_live_post_update_does_not_prepare_media_early(monkeypatch, post_with_image):
    calls = []
    monkeypatch.setattr("cast.rendition_tasks.queue_post_renditions", calls.append)
    post_with_image.go_live_at = timezone.now() + timedelta(days=1)

    post_with_image.save_revision().publish()

    assert calls == []


def test_published_media_handler_ignores_non_posts():
    prepare_published_post_media(sender=object, instance=object())


@pytest.mark.django_db
def test_post_sync_media_ids_compatibility_adapter(mocker):
    from cast.models import Post

    synchronize = mocker.patch("cast.models.pages.synchronize_post_media")
    post = Post()

    post.sync_media_ids()

    synchronize.assert_called_once_with(post)


def test_prepare_post_media_can_disable_both_operations():
    prepare_post_media(object(), sync_media=False, create_renditions=False)


@pytest.mark.django_db()
def test_media_sync_accepts_image_instances(image):
    class GalleryBlock:
        block_type = "gallery"
        value = {"gallery": [image]}

    class ImageBlock:
        block_type = "image"
        value = image

    class ContentBlock:
        value = [GalleryBlock(), ImageBlock()]

    from cast.models.pages import Post

    assert Post()._media_ids_from_body([ContentBlock()]) == {"gallery": {image.pk}, "image": {image.pk}}


@pytest.mark.django_db
def test_serve_preview_keeps_media_relationships_unchanged(rf, post_with_image):
    image = post_with_image.images.first()
    post_with_image.images.remove(image)  # remove image link
    assert image not in post_with_image.images.all()

    request = rf.get("/post/1/")
    response = post_with_image.serve_preview(request, "draft")
    response.render()
    assert image not in post_with_image.images.all()
    assert image.pk in response.context_data["repository"].image_by_id
