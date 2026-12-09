"""Gallery mutations must stay on the relation's database, even with colliding PKs."""

import threading
import time
from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connections
from django.test.utils import CaptureQueriesContext
from PIL import Image as PillowImage
from wagtail.images.models import Image
from wagtail.models import Collection

from cast.models import Gallery
from cast.models.gallery import get_or_create_gallery


@pytest.mark.django_db(databases={"default", "migration_other"})
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("action", ["add", "remove", "clear", "delete"])
def test_gallery_mutation_uses_its_database(reverse, action):
    data = BytesIO()
    PillowImage.new("RGB", (2, 2), "red").save(data, format="PNG")
    for alias in ("default", "migration_other"):
        Collection.objects.using(alias).create(pk=90001, name="Synthetic", path="9999", depth=1, numchild=0)
        for pk in (90001, 90002):
            image = Image(
                pk=pk,
                title=alias,
                collection_id=90001,
                file=SimpleUploadedFile(f"synthetic-{alias}-{pk}.png", data.getvalue()),
            )
            image.save(using=alias)
        gallery = Gallery.objects.using(alias).create(pk=90001)
        gallery.images.add(90001)
        if action != "add":
            gallery.images.add(90002)
    original_default = Gallery.objects.get(pk=90001).signature
    alias = "migration_other"
    gallery = Gallery.objects.using(alias).get(pk=90001)
    image = Image.objects.using(alias).get(pk=90002)
    manager, target = (image.gallery_set, gallery) if reverse else (gallery.images, image)
    with CaptureQueriesContext(connections["default"]) as default_queries:
        if action == "delete":
            image.delete(using=alias)
        elif action == "clear":
            manager.clear()
        else:
            getattr(manager, action)(target)
    # Wagtail search signals have their own routing; only gallery queries are in scope.
    assert not any("cast_gallery" in query["sql"] for query in default_queries)
    gallery.refresh_from_db(using=alias)
    assert gallery.signature == Gallery.build_signature(gallery.images.using(alias).values_list("pk", flat=True))
    assert Gallery.objects.get(pk=90001).signature == original_default


@pytest.mark.django_db(databases={"default", "migration_other"})
@pytest.mark.parametrize("gallery_count, batches", [(2, 1), (20, 1), (251, 2)])
@pytest.mark.parametrize("action", ["clear", "delete"])
def test_gallery_image_mutations_batch_signatures_on_writer(disk_image, gallery_count, batches, action):
    alias = "migration_other"
    collection = Collection.objects.using(alias).create(pk=90001, name="Synthetic", path="9999", depth=1)
    edited, keeper = Image.objects.using(alias).bulk_create(
        Image(
            title=title,
            file=disk_image.file.name,
            width=disk_image.width,
            height=disk_image.height,
            collection=collection,
        )
        for title in ("Edited", "Keeper")
    )
    galleries = Gallery.objects.using(alias)
    gallery_ids = list(range(90001, 90001 + gallery_count))
    galleries.bulk_create(Gallery(pk=pk) for pk in gallery_ids)
    keeper.gallery_set.add(*gallery_ids[1:])
    Gallery.objects.create(pk=gallery_ids[0], signature="original")

    def assert_batch(queries):
        statements = [q["sql"] for q in queries]
        assert sum(sql.startswith('UPDATE "cast_gallery"') for sql in statements) == batches
        membership_reads = [sql for sql in statements if sql.startswith("SELECT") and '"cast_gallery_images"' in sql]
        assert len(membership_reads) <= batches + 1

    edited_pk = edited.pk
    with CaptureQueriesContext(connections["default"]) as default_queries:
        with CaptureQueriesContext(connections[alias]) as add_queries:
            edited.gallery_set.add(*gallery_ids)
        added_signatures = list(
            galleries.filter(pk__in=gallery_ids).order_by("pk").values_list("signature", flat=True)
        )
        with CaptureQueriesContext(connections[alias]) as removal_queries:
            if action == "delete":
                edited.delete(using=alias)
            else:
                edited.gallery_set.clear()
        remaining_signatures = list(
            galleries.filter(pk__in=gallery_ids).order_by("pk").values_list("signature", flat=True)
        )

    assert added_signatures == [Gallery.build_signature([edited_pk])] + [
        Gallery.build_signature([edited_pk, keeper.pk])
    ] * (gallery_count - 1)
    assert remaining_signatures == [""] + [Gallery.build_signature([keeper.pk])] * (gallery_count - 1)
    assert_batch(add_queries)
    assert_batch(removal_queries)
    assert not any('"cast_gallery' in q["sql"] for q in default_queries)
    assert Gallery.objects.get(pk=gallery_ids[0]).signature == "original"


@pytest.fixture
def race_images(transactional_db, disk_image):
    if connections["default"].vendor != "postgresql":
        pytest.skip("requires independent PostgreSQL connections")
    collection = Collection.get_first_root_node()
    return [
        Image.objects.create(
            title=f"Synthetic {index}",
            file=disk_image.file.name,
            width=disk_image.width,
            height=disk_image.height,
            collection=collection,
        )
        for index in range(3)
    ]


def _backend_pid() -> int:
    with connections["default"].cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return cursor.fetchone()[0]


def _wait_until_blocked(waiter: dict, blocker: dict) -> None:
    """Wait until PostgreSQL reports that ``waiter``'s backend waits for ``blocker``'s."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if "pid" in waiter:
            with connections["default"].cursor() as cursor:
                cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [blocker["pid"], waiter["pid"]])
                if cursor.fetchone()[0]:
                    return
        assert "error" not in waiter and not waiter.get("done"), "the competing change did not wait"
        time.sleep(0.02)
    raise AssertionError("the competing change never waited for the paused one")


def _race(monkeypatch, first_change, second_change):
    """Pause ``first_change`` after its membership read; run ``second_change`` meanwhile.

    Returns the second change's exception, if any. Each change runs on its own committed connection.
    """
    paused = threading.Event()
    release = threading.Event()
    original = Gallery.build_signature

    def pause_after_read(image_ids):
        signature = original(image_ids)  # consumes the membership query
        if threading.current_thread().name == "first":
            paused.set()
            assert release.wait(10)
        return signature

    monkeypatch.setattr(Gallery, "build_signature", staticmethod(pause_after_read))
    states: dict[str, dict] = {"first": {}, "second": {}}

    def run(change, name):
        state = states[name]
        close_old_connections()
        try:
            state["pid"] = _backend_pid()
            change()
        except Exception as exc:
            state["error"] = exc
        finally:
            state["done"] = True
            close_old_connections()

    threads = {
        name: threading.Thread(target=run, name=name, args=(change, name))
        for name, change in (("first", first_change), ("second", second_change))
    }
    threads["first"].start()
    try:
        assert paused.wait(10)
        threads["second"].start()
        _wait_until_blocked(states["second"], states["first"])
    finally:
        release.set()
        for thread in threads.values():
            if thread.ident is not None:
                thread.join(20)
    assert not any(thread.is_alive() for thread in threads.values())
    monkeypatch.setattr(Gallery, "build_signature", original)
    assert "error" not in states["first"], states["first"].get("error")
    return states["second"].get("error")


def _assert_published(gallery_pk: int) -> set[int]:
    committed = set(Gallery.images.through.objects.filter(gallery_id=gallery_pk).values_list("image_id", flat=True))
    assert Gallery.objects.get(pk=gallery_pk).signature == Gallery.build_signature(committed)
    if committed:
        resolved = get_or_create_gallery(committed)
        assert resolved is not None and resolved.pk == gallery_pk
    return committed


def _change_membership(gallery_pk: int, image_pk: int, action: str, side: str) -> None:
    gallery = Gallery.objects.get(pk=gallery_pk)
    image = Image.objects.get(pk=image_pk)
    if side == "gallery":
        getattr(gallery.images, action)(image)
    else:
        getattr(image.gallery_set, action)(gallery)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first_side", ["gallery", "image"])
@pytest.mark.parametrize("first_action, second_action", [("add", "add"), ("remove", "add"), ("add", "remove")])
def test_concurrent_gallery_membership_changes_publish_committed_signature(
    race_images, monkeypatch, first_side, first_action, second_action
):
    base, first_image, second_image = race_images
    gallery = get_or_create_gallery([base.pk] + [image.pk for image in (first_image,) if first_action == "remove"])
    if second_action == "remove":
        gallery.images.add(second_image)

    error = _race(
        monkeypatch,
        lambda: _change_membership(gallery.pk, first_image.pk, first_action, first_side),
        lambda: _change_membership(gallery.pk, second_image.pk, second_action, "gallery"),
    )

    assert error is None
    expected = {base.pk} | ({first_image.pk} if first_action == "add" else set())
    expected |= {second_image.pk} if second_action == "add" else set()
    assert _assert_published(gallery.pk) == expected
