"""Saving a draft queues the renditions of its images, and its preview shows placeholders until they exist."""

import json
import re
from io import BytesIO
from urllib.parse import unquote

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.urls import reverse
from PIL import Image as PillowImage
from wagtail.images.models import Image, Rendition

from cast.models import Post, image_renditions
from cast.preview_media import FAILED_MARKER, PENDING_MARKER, PreviewMedia
from cast.rendition_tasks import create_draft_renditions, create_replaced_image_renditions, queue_draft_renditions
from tests.factories import PostFactory
from tests.post_renditions_test import empty_cache, make_image, worker  # noqa: F401 (fixtures)
from tests.replaced_image_test import edit, picture  # noqa: F401 (fixture)

pytestmark = pytest.mark.django_db

SCRIPT = "cast/js/preview-pending-images.js"
EMPTY_PICTURE = "data:image/svg+xml,"


def body(gallery=(), regular=()):
    blocks = [{"type": "image", "value": image.pk} for image in regular]
    if gallery:
        items = [{"type": "item", "value": image.pk} for image in gallery]
        blocks.append({"type": "gallery", "value": {"layout": "default", "gallery": items}})
    return json.dumps([{"type": "overview", "value": blocks}])


@pytest.fixture
def images(db):
    return [make_image("first.jpg"), make_image("second.png", "PNG")]


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


@pytest.fixture
def save(commit):
    def run(post, **content):
        post.body = body(**content)
        with commit():
            return post.save_revision()

    return run


@pytest.fixture
def post(blog):
    return PostFactory(owner=blog.owner, parent=blog, title="pictures", slug="pictures", live=False)


@pytest.fixture
def preview(admin_client, commit):
    """Open the saved draft like *View draft* does and return its HTML."""

    def run(post):
        with commit():
            response = admin_client.get(reverse("wagtailadmin_pages:view_draft", args=[post.pk]))
        assert response.status_code == 200
        return response.content.decode()

    return run


def drafts(worker):  # noqa: F811
    return worker.queued(create_draft_renditions)


def cast_renditions():
    return Rendition.objects.exclude(filter_spec__startswith="max-")


def test_a_worker_creates_the_renditions_of_a_draft(worker, images, post, save, preview):  # noqa: F811
    save(post, gallery=images)
    assert sorted(drafts(worker)) == [(image.pk, "default", ["gallery"], -10) for image in images]

    html = preview(post)
    assert SCRIPT in html
    [address] = set(re.findall(rf'src="({re.escape(EMPTY_PICTURE)}[^"]*){PENDING_MARKER}"', html))
    assert ' width="1800" height="1200"' in unquote(address), "nothing moves when the image takes its place"
    assert not any(image.file.url in html for image in images), "nobody loads originals of many megabytes"
    assert not Rendition.objects.exists()

    save(post, gallery=images)
    preview(post)
    assert len(drafts(worker)) == len(images), "saving and looking again queues nothing twice"

    worker.run()
    html = preview(post)
    assert PENDING_MARKER not in html and SCRIPT not in html
    assert not any(image.file.url in html for image in images)
    assert drafts(worker) == []


def test_the_task_also_creates_the_thumbnail_of_the_page_editor(worker, images, post, save):  # noqa: F811
    save(post, regular=images)
    worker.run()
    assert Rendition.objects.filter(filter_spec="max-165x165").count() == len(images)


def test_the_placeholder_is_the_largest_picture_wagtail_has(worker, images, post, save, preview):  # noqa: F811
    small, large = (images[0].get_rendition(spec) for spec in ("max-165x165", "max-800x600"))
    save(post, regular=images[:1])
    html = preview(post)
    assert f'src="{large.url}{PENDING_MARKER}"' in html
    assert small.url not in html


def test_the_pages_of_visitors_stay_cached_while_a_draft_gets_its_images(
    worker,  # noqa: F811
    images,
    post,
    save,
    mocker,
):
    touch = mocker.patch.object(image_renditions, "claim_row_write")
    save(post, gallery=images)
    worker.run()
    assert cast_renditions().exists()
    touch.assert_not_called()


def test_a_lost_rendition_of_a_draft_leaves_cached_pages_alone(worker, images, mocker):  # noqa: F811
    # The gallery modal of a waiting preview queues this task for an image no public page shows.
    touch = mocker.patch("cast.rendition_tasks.claim_row_write")
    create_replaced_image_renditions.func(images[0].pk, "default")
    touch.assert_not_called()


def test_publishing_after_the_draft_task_still_refreshes_cached_pages(
    worker,  # noqa: F811
    images,
    post,
    save,
    commit,
    mocker,
):
    revision = save(post, gallery=images)
    with commit():
        revision.publish()
    # Both kinds of tasks are waiting now; the draft tasks run first and leave nothing to do.
    touch = mocker.patch("cast.rendition_tasks.claim_row_write")
    worker.run()
    assert sorted(call.args[1] for call in touch.call_args_list) == [image.pk for image in images]
    specs = list(Rendition.objects.values_list("image_id", "filter_spec"))
    assert len(specs) == len(set(specs))


def test_another_use_of_an_image_is_queued_although_the_first_still_waits(
    worker,  # noqa: F811
    images,
    post,
    save,
    preview,
):
    save(post, regular=images[:1])
    save(post, regular=images[:1], gallery=images[:1])
    assert [task[2] for task in drafts(worker)] == [["regular"], ["gallery", "regular"]]
    worker.run()
    assert PENDING_MARKER not in preview(post)


def test_deleted_images_and_outdated_tasks_do_no_harm(worker, images, post, save, preview):  # noqa: F811
    save(post, gallery=images)
    first = images[0].pk
    images[0].delete()
    worker.run()
    assert not Rendition.objects.filter(image_id=first).exists()
    assert PENDING_MARKER not in preview(post)


def test_a_replaced_file_gets_a_new_task(worker, images, post, save, preview, edit):  # noqa: F811
    save(post, gallery=images[:1])
    edit(images[0], file=SimpleUploadedFile("new.jpg", picture("JPEG", "blue"), "image/jpeg"))
    assert PENDING_MARKER in preview(post)
    assert len(drafts(worker)) == 2
    worker.run()
    assert PENDING_MARKER not in preview(post)


def test_the_task_drops_renditions_of_a_file_replaced_meanwhile(worker, images, post, save, monkeypatch):  # noqa: F811
    save(post, gallery=images[:1])
    generate = Image.generate_rendition_file

    def replace_first(self, *args, **kwargs):
        generated = generate(self, *args, **kwargs)
        Image.objects.filter(pk=self.pk).update(file="original_images/other.jpg")
        return generated

    monkeypatch.setattr(Image, "generate_rendition_file", replace_first)
    worker.run()
    assert not Rendition.objects.exists()


def test_a_preview_does_not_wait_for_an_unreadable_original(worker, images, post, save, preview):  # noqa: F811
    images[0].file.storage.delete(images[0].file.name)
    save(post, gallery=images)
    with pytest.raises(Exception, match="No such file"):
        create_draft_renditions.func(images[0].pk, "default", ["gallery"])
    html = preview(post)
    assert html.count(EMPTY_PICTURE) == preview_marks_of_one_image(html, images[1])
    assert f'src="{images[0].file.url}{FAILED_MARKER}"' in html
    assert SCRIPT in html, "it tells the editor which image is broken"
    save(post, gallery=images)
    assert len(drafts(worker)) == len(images), "it is not tried again at once"

    cache.clear()  # ten minutes later
    save(post, gallery=images)
    assert len(drafts(worker)) == 2 * len(images)


def preview_marks_of_one_image(html, image):
    [anchor] = [part for part in html.split("<a") if f'alt="{image.default_alt_text}"' in part]
    return anchor.count(PENDING_MARKER)


def test_a_preview_does_not_wait_when_the_task_cannot_be_queued(
    worker,  # noqa: F811
    images,
    post,
    save,
    preview,
    monkeypatch,
    caplog,
):
    def refuse(*args, **kwargs):
        raise RuntimeError("no queue")

    monkeypatch.setattr(type(create_draft_renditions.using(backend="worker").get_backend()), "enqueue", refuse)
    save(post, gallery=images)
    assert "for a draft" in caplog.text
    html = preview(post)
    assert images[0].file.url + FAILED_MARKER in html
    assert EMPTY_PICTURE not in html


def test_without_a_worker_the_preview_creates_the_renditions(images, post, save, preview):
    save(post, gallery=images)
    assert not Rendition.objects.exists(), "saving does not wait for them"
    assert PENDING_MARKER not in preview(post)
    assert cast_renditions().exists()


def test_an_unknown_backend_does_not_break_the_editor(images, post, save, preview, settings, caplog):
    settings.CAST_RENDITION_TASK_BACKEND = "missing"
    save(post, gallery=images)
    assert "Could not use the task backend" in caplog.text
    assert PENDING_MARKER not in preview(post)


def test_a_format_that_pages_cannot_show_is_created_by_the_preview(worker, post, save, preview):  # noqa: F811
    save(post, gallery=[make_image("moving.gif", "GIF")])
    assert drafts(worker) == []
    assert PENDING_MARKER not in preview(post)
    assert cast_renditions().exists()


def test_a_failing_lookup_does_not_prevent_saving(worker, images, post, save, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr("cast.preview_media.get_all_filterstrings", lambda images: 1 / 0)
    assert save(post, gallery=images).pk
    assert "its preview tries again" in caplog.text


def test_the_preview_of_an_unsaved_page_queues_the_renditions(worker, images, commit):  # noqa: F811
    with commit():
        media = PreviewMedia.from_post(Post(title="new", body=body(gallery=images[:1])))
    assert media.images[images[0].pk].cast_preview_url.endswith(PENDING_MARKER)
    assert [task[0] for task in drafts(worker)] == [images[0].pk]


def test_portrait_and_tiny_images_do_not_keep_a_preview_waiting(worker, post, save, preview):  # noqa: F811
    images = []
    for name, size in (("portrait.jpg", (1200, 1800)), ("tiny.jpg", (100, 80))):
        data = BytesIO()
        PillowImage.new("RGB", size, "red").save(data, "JPEG")
        images.append(Image.objects.create(title=name, file=ContentFile(data.getvalue(), name=name)))
    save(post, regular=images, gallery=images)
    worker.run()
    assert PENDING_MARKER not in preview(post)


def test_a_task_without_its_image_ends_quietly(db):
    create_draft_renditions.func(4711, "default", ["regular"])
    create_replaced_image_renditions.func(4711, "default")


def test_a_rolled_back_draft_leaves_no_note(worker, images, django_capture_on_commit_callbacks):  # noqa: F811
    images[0].refresh_from_db()
    with django_capture_on_commit_callbacks(execute=False):
        assert queue_draft_renditions(images[0], {"regular"}, "default")
    assert drafts(worker) == []
    with django_capture_on_commit_callbacks(execute=True):
        for _ in range(2):  # such as a revision and its publication in one transaction
            assert queue_draft_renditions(images[0], {"regular"}, "default")
    assert len(drafts(worker)) == 1


def test_a_preview_without_a_body_end_gets_the_script_too():
    from cast.preview_media import announce_pending_images

    response = HttpResponse(f'<img src="/x.jpg{PENDING_MARKER}">')
    announce_pending_images(response)
    assert response.content.decode().endswith("</script>")


def test_a_preview_that_is_no_template_response_is_left_alone(post, rf, mocker):
    mocker.patch("wagtail.models.PreviewableMixin.serve_preview", return_value=HttpResponse("plain"))
    request = rf.get("/")
    assert post.serve_preview(request, "").content == b"plain"
