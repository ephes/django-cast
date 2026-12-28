"""Publishing queues the renditions of a post instead of creating them inside its transaction."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from wagtail.images.models import Image

from cast.blocks import get_srcset_images_for_slots
from cast.rendition_tasks import create_replaced_image_renditions, queue_lost_renditions
from tests.factories import PostFactory
from tests.replaced_image_test import picture

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def empty_cache():
    cache.clear()
    yield
    cache.clear()


def get_worker_backend():
    return create_replaced_image_renditions.using(backend="worker").get_backend()


@pytest.fixture
def worker(settings):
    """A backend that keeps the tasks until the test runs them, like a database worker does."""
    settings.TASKS = {**settings.TASKS, "worker": {"BACKEND": "django_tasks.backends.dummy.DummyBackend"}}
    settings.CAST_RENDITION_TASK_BACKEND = "worker"
    backend = get_worker_backend()

    def queued(task=create_replaced_image_renditions):
        # Saving the draft queued tasks of its own (tests/draft_renditions_test.py).
        return [(*r.args, r.task.priority) for r in backend.results if r.task.func is task.func]

    def run():
        results, backend.results = backend.results, []
        for result in results:
            result.task.func(*result.args, **result.kwargs)

    return SimpleNamespace(queued=queued, run=run)


def make_image(name, image_format="JPEG"):
    return Image.objects.create(title=name, file=ContentFile(picture(image_format), name=name))


@pytest.fixture
def images(db):
    return [make_image("first.jpg"), make_image("second.png", "PNG")]


@pytest.fixture
def draft(blog):
    def create(images):
        body = [
            {
                "type": "overview",
                "value": [
                    {"type": "image", "value": images[0].pk},
                    {
                        "type": "gallery",
                        "value": {
                            "layout": "default",
                            "gallery": [{"type": "item", "value": image.pk} for image in images],
                        },
                    },
                ],
            }
        ]
        post = PostFactory(owner=blog.owner, parent=blog, title="pictures", slug="pictures", live=False)
        post.body = json.dumps(body)
        return post

    return create


@pytest.fixture
def publish(django_capture_on_commit_callbacks):
    def run(post):
        with django_capture_on_commit_callbacks(execute=True):
            post.save_revision().publish()

    return run


def test_a_worker_creates_the_renditions_of_a_published_post(worker, images, draft, publish, client):
    post = draft(images)
    publish(post)

    assert sorted(worker.queued()) == [(image.pk, "default", -10) for image in images]
    assert not any(image.renditions.exists() for image in images)
    html = client.get(post.get_url()).content.decode()
    assert 'src=""' not in html and 'srcset=""' not in html
    assert all(image.file.url in html for image in images)

    with CaptureQueriesContext(connection) as queries:
        worker.run()

    touched = [query["sql"] for query in queries if query["sql"].startswith('UPDATE "wagtailimages_image"')]
    assert len(touched) == len(images), "page caches notice the new renditions"
    html = client.get(post.get_url()).content.decode()
    # The gallery modal links nothing but renditions, too.
    assert not any(f'src="{image.file.url}"' in html for image in images)
    assert all(image.renditions.filter(filter_spec__startswith="width-1110").exists() for image in images)

    publish(post)
    assert worker.queued() == []


def test_a_format_that_pages_cannot_show_is_not_left_to_the_worker(worker, draft, publish, client):
    images = [make_image("moving.gif", "GIF"), make_image("photo.jpg")]
    post = draft(images)
    publish(post)

    assert images[0].renditions.exists()
    assert [task[0] for task in worker.queued()] == [images[1].pk]
    assert 'src=""' not in client.get(post.get_url()).content.decode()


@pytest.mark.django_db(transaction=True)
def test_no_transaction_is_open_while_images_are_scaled(site, blog, images, draft, monkeypatch):
    # On SQLite nobody could write a comment meanwhile.
    generate = Image.generate_rendition_file
    in_transaction = []

    def record(self, *args, **kwargs):
        in_transaction.append(connection.in_atomic_block)
        return generate(self, *args, **kwargs)

    monkeypatch.setattr(Image, "generate_rendition_file", record)
    draft(images).save_revision().publish()

    assert len(in_transaction) == sum(image.renditions.count() for image in images) > 0
    assert not any(in_transaction)


def test_a_broken_original_neither_stops_the_publication_nor_the_other_images(images, draft, publish, client):
    images[0].file.storage.delete(images[0].file.name)
    post = draft(images)
    publish(post)

    post.refresh_from_db()
    assert post.live
    assert [image.renditions.exists() for image in images] == [False, True]
    assert client.get(post.get_url()).status_code == 200


def test_an_unreadable_original_without_a_stand_in_does_not_stop_the_publication(worker, draft, publish, caplog):
    images = [make_image("moving.gif", "GIF"), make_image("photo.jpg")]
    images[0].file.storage.delete(images[0].file.name)
    post = draft(images)
    publish(post)

    post.refresh_from_db()
    assert post.live
    assert f"renditions of image {images[0].pk}" in caplog.text
    assert [task[0] for task in worker.queued()] == [images[1].pk]


def test_a_slot_that_only_has_a_fallback_queues_its_own_renditions(worker, django_capture_on_commit_callbacks):
    # As a single image, a picture of this size only gets another format, no smaller widths.
    image = Image.objects.create(title="medium", file=ContentFile(picture("JPEG", size=(1000, 600)), name="m.jpg"))
    stored = {"format-avif": SimpleNamespace(url="/m.avif", width=1000)}
    with django_capture_on_commit_callbacks(execute=True):
        get_srcset_images_for_slots(image, "regular", stored)
    assert worker.queued() == []
    with django_capture_on_commit_callbacks(execute=True):
        get_srcset_images_for_slots(image, "gallery", stored)
    assert worker.queued() == [(image.pk, "default", -10)]


def test_a_page_queues_lost_renditions_again(
    worker, images, draft, publish, client, django_capture_on_commit_callbacks
):
    def visit():
        with django_capture_on_commit_callbacks(execute=True):
            client.get(post.get_url())
        return sorted(task[0] for task in worker.queued())

    post = draft(images)
    publish(post)
    both = [image.pk for image in images]
    assert visit() == both, "the tasks are queued already"

    get_worker_backend().results.clear()
    assert visit() == [], "the worker gets an hour"
    cache.clear()
    assert visit() == both
    assert visit() == both, "one more hour"

    worker.run()
    cache.clear()
    assert visit() == []


def test_a_page_makes_up_for_a_failed_enqueue(
    worker, images, draft, publish, client, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    post = draft(images)
    with monkeypatch.context() as patch:
        patch.setattr(type(get_worker_backend()), "enqueue", Mock(side_effect=OSError))
        publish(post)
    assert "Could not queue the renditions" in caplog.text
    with django_capture_on_commit_callbacks(execute=True):
        client.get(post.get_url())
    assert sorted(task[0] for task in worker.queued()) == [image.pk for image in images]


def test_a_visitor_never_waits_for_lost_renditions(images, draft, publish, client, django_capture_on_commit_callbacks):
    post = draft(images)
    publish(post)
    images[0].renditions.all().delete()
    cache.clear()
    with django_capture_on_commit_callbacks() as callbacks:
        assert client.get(post.get_url()).status_code == 200
    assert callbacks == []


def test_looking_for_lost_renditions_never_breaks_a_page(images, settings, caplog):
    settings.CAST_RENDITION_TASK_BACKEND = "missing"
    with caplog.at_level(logging.WARNING, logger="cast.rendition_tasks"):
        queue_lost_renditions(images[0])
        queue_lost_renditions(Image(title="unsaved"))
        queue_lost_renditions(object())
    assert [record.args for record in caplog.records] == [(images[0].pk,)]


def test_a_backend_without_priorities_gets_the_task(worker, images, draft, publish, monkeypatch):
    monkeypatch.setattr(type(get_worker_backend()), "supports_priority", False, raising=False)
    publish(draft(images))
    assert sorted(worker.queued()) == [(image.pk, "default", 0) for image in images]
