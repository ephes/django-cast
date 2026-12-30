"""Synthetic storage writes follow the rendition transaction outcome."""

import logging
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings
from wagtail.images.models import Filter, Image, Rendition


@pytest.mark.django_db
@pytest.mark.parametrize("first", ["repair", "create"])
@pytest.mark.parametrize("failure", ["generation", "verification"])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_sync_compensates_completed_writes_after_rollback(
    post, disk_image, mocker, first, failure, cleanup_fails, caplog
):
    image = disk_image
    post.images.add(disk_image)
    old = image.get_rendition("width-1")
    old_bytes = Path(old.file.path).read_bytes()
    missing = image.get_rendition("width-1|srgb") if first == "repair" else None
    if missing:
        missing.file.storage.delete(missing.file.name)
    before_rows = list(image.renditions.order_by("pk").values_list("pk", "file"))
    before_files = {p for p in Path(image.file.storage.location).rglob("*") if p.is_file()}
    mocker.patch(
        "cast.management.commands.sync_renditions.get_obsolete_and_missing_rendition_strings",
        return_value=({old.pk}, {image.pk: ["width-1|srgb", "height-1"]}),
    )
    generate = Image.generate_rendition_file
    generated = []

    def generate_or_fail(self, filter, **kwargs):
        if failure == "generation" and generated:
            raise RuntimeError("synthetic later failure")
        result = generate(self, filter, **kwargs)
        generated.append(result)
        return result

    mocker.patch.object(Image, "generate_rendition_file", generate_or_fail)
    storage = Rendition._meta.get_field("file").storage
    exists = storage.exists

    def verify_or_fail(name):
        if (
            failure == "verification"
            and len(generated) == 2
            and image.renditions.filter(filter_spec__in=["width-1|srgb", "height-1"]).count() == 2
        ):
            raise RuntimeError("synthetic later failure")
        return exists(name)

    mocker.patch.object(storage, "exists", side_effect=verify_or_fail)
    if cleanup_fails:
        mocker.patch.object(storage, "delete", side_effect=OSError("synthetic cleanup refusal"))
    with pytest.raises(RuntimeError, match="synthetic later failure"):
        call_command("sync_renditions", post_slug=post.slug)
    assert list(image.renditions.order_by("pk").values_list("pk", "file")) == before_rows
    assert Path(old.file.path).read_bytes() == old_bytes
    after_files = {p for p in Path(storage.location).rglob("*") if p.is_file()}
    if cleanup_fails:
        assert after_files > before_files
        assert "Could not remove orphaned rendition file" in caplog.text
    else:
        assert after_files == before_files


@pytest.mark.django_db
def test_publication_rendition_rollback_survives_logging_failure(disk_image, mocker):
    from cast.models.image_renditions import create_missing_renditions_for_images, logger

    class BrokenHandler(logging.Handler):
        def emit(self, record):
            raise RuntimeError("synthetic logging failure")

    storage = Rendition._meta.get_field("file").storage
    store = storage.save
    written = []

    def record_write(*args, **kwargs):
        name = store(*args, **kwargs)
        written.append(name)
        return name

    publish_failure = OSError("synthetic rendition write failure")
    save_row = Rendition.save

    def save_or_fail(rendition, *args, **kwargs):
        if len(written) == 2:
            raise publish_failure
        return save_row(rendition, *args, **kwargs)

    delete = storage.delete

    def delete_or_fail(name):
        if name == written[0]:
            raise OSError("synthetic orphan delete failure")
        delete(name)

    mocker.patch.object(storage, "save", side_effect=record_write)
    mocker.patch.object(Rendition, "save", save_or_fail)
    delete_attempt = mocker.patch.object(storage, "delete", side_effect=delete_or_fail)
    handler = BrokenHandler()
    logger.addHandler(handler)
    try:
        with pytest.raises(OSError) as exc:
            create_missing_renditions_for_images({disk_image.pk: {"width-1", "height-1"}})
    finally:
        logger.removeHandler(handler)
        handler.close()

    assert exc.value is publish_failure
    assert not disk_image.renditions.exists()
    assert [call.args[0] for call in delete_attempt.call_args_list] == written
    assert storage.exists(written[0])
    assert not storage.exists(written[1])


@pytest.mark.django_db
@pytest.mark.parametrize("rename", [False, True])
def test_unproven_storage_names_are_retained(disk_image, mocker, rename, caplog):
    from cast.models.image_renditions import create_missing_renditions_for_images

    storage = Rendition._meta.get_field("file").storage
    save = storage.save
    written = []

    def save_elsewhere(name, content, **kwargs):
        result = save("unexpected.png" if rename else name, content, **kwargs)
        written.append(result)
        return result

    mocker.patch.object(storage, "save", side_effect=save_elsewhere)
    mocker.patch.object(Rendition, "save", side_effect=RuntimeError("synthetic row failure"))
    with pytest.raises(RuntimeError, match="synthetic row failure"):
        create_missing_renditions_for_images({disk_image.pk: {"width-1"}})
    assert storage.exists(written[0]) == rename
    assert ("ownership is uncertain" in caplog.text) == rename


@pytest.mark.django_db
def test_fresh_rendition_destination_collision_does_not_touch_existing_bytes(disk_image, mocker):
    from cast.models.image_renditions import create_missing_renditions_for_images

    storage = Rendition._meta.get_field("file").storage
    mocker.patch.object(storage, "exists", return_value=True)
    save = mocker.spy(storage, "save")
    with pytest.raises(FileExistsError, match="destination already exists"):
        create_missing_renditions_for_images({disk_image.pk: {"width-1"}})
    save.assert_not_called()


@pytest.mark.django_db(transaction=True, databases={"default", "migration_other"})
@pytest.mark.parametrize("alias", ["default", "migration_other"])
@pytest.mark.parametrize("rollback", [False, True])
def test_repair_invalidates_only_after_writer_commit(disk_image, alias, rollback, mocker):
    from django.db import transaction
    from wagtail.models import Collection

    from cast.models.image_renditions import repair_missing_rendition_files

    image = disk_image
    if alias != "default":
        collection = Collection.add_root(instance=Collection(name="Synthetic other"))
        Collection.objects.using(alias).create(
            pk=collection.pk, name="Synthetic other", path=collection.path, depth=1, numchild=0
        )
        image = Image(title="Synthetic other", collection_id=collection.pk, file=disk_image.file.name)
        image.save(using=alias)
    row = image.create_rendition(Filter("width-1"))
    old_name = row.file.name
    row.file.storage.delete(old_name)
    purge = mocker.spy(Rendition, "purge_from_cache")
    with transaction.atomic(using=alias):
        with transaction.atomic(using=alias):
            repair_missing_rendition_files(image, ["width-1"])
        purge.assert_not_called()
        assert image.renditions.get(pk=row.pk).file.name != old_name
        transaction.set_rollback(rollback, using=alias)
    assert purge.call_count == (0 if rollback else 1)
    assert (image.renditions.get(pk=row.pk).file.name == old_name) == rollback


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entry", ["command", "direct"])
def test_committed_cache_failure_keeps_repaired_bytes(post, disk_image, mocker, entry):
    from cast.models.image_renditions import RenditionCacheInvalidationError, create_missing_renditions_for_images

    post.images.add(disk_image)
    row = disk_image.get_rendition("width-1")
    old_name = row.file.name
    row.file.storage.delete(old_name)
    mocker.patch(
        "cast.management.commands.sync_renditions.get_obsolete_and_missing_rendition_strings",
        return_value=(set(), {disk_image.pk: ["width-1"]}),
    )
    mocker.patch.object(Rendition, "purge_from_cache", side_effect=OSError("synthetic cache outage"))
    expected_error = CommandError if entry == "command" else RenditionCacheInvalidationError
    with pytest.raises(expected_error, match="committed.*cache purge pending"):
        if entry == "command":
            call_command("sync_renditions", post_slug=post.slug)
        else:
            create_missing_renditions_for_images({disk_image.pk: {"width-1"}}, strict_cache_invalidation=True)
    row.refresh_from_db()
    assert row.file.name != old_name
    assert row.file.storage.exists(row.file.name)


@pytest.mark.django_db(transaction=True)
def test_embedded_cache_failure_is_logged_and_keeps_later_callbacks(disk_image, mocker, caplog):
    from django.db import transaction

    from cast.models.image_renditions import create_missing_renditions_for_images

    row = disk_image.get_rendition("width-1")
    old_name = row.file.name
    row.file.storage.delete(old_name)
    mocker.patch.object(Rendition, "purge_from_cache", side_effect=OSError("synthetic cache outage"))
    later = mocker.Mock()
    with caplog.at_level("ERROR", logger="cast.models.image_renditions"):
        with transaction.atomic():
            create_missing_renditions_for_images({disk_image.pk: {"width-1"}})
            transaction.on_commit(later)
    later.assert_called_once_with()
    assert f"cache purge pending for image {disk_image.pk} (rendition {row.pk}" in caplog.text
    row.refresh_from_db()
    assert row.file.name != old_name
    assert row.file.storage.exists(row.file.name)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entry", ["command", "direct"])
def test_unrelated_commit_callback_failure_keeps_committed_creation(post, disk_image, mocker, entry):
    from django.db import transaction

    from cast.models.image_renditions import create_missing_renditions_for_images

    mocker.patch(
        "cast.management.commands.sync_renditions.get_obsolete_and_missing_rendition_strings",
        return_value=(set(), {disk_image.pk: ["width-1"]}),
    )
    post.images.add(disk_image)
    save = Rendition.save

    def fail_callback():
        raise RuntimeError("synthetic unrelated commit callback")

    def save_and_register(self, *args, **kwargs):
        result = save(self, *args, **kwargs)
        transaction.on_commit(fail_callback, using=self._state.db)
        return result

    mocker.patch.object(Rendition, "save", save_and_register)
    with pytest.raises(RuntimeError, match="synthetic unrelated commit callback"):
        if entry == "command":
            call_command("sync_renditions", post_slug=post.slug)
        else:
            create_missing_renditions_for_images({disk_image.pk: {"width-1"}})
    row = disk_image.renditions.get(filter_spec="width-1")
    assert row.file.storage.exists(row.file.name)


@pytest.mark.django_db
def test_creation_reuses_a_row_present_after_inventory(disk_image, mocker):
    from cast.models.image_renditions import create_rendition_with_receipt

    row = disk_image.get_rendition("width-1")
    generate = mocker.spy(Image, "generate_rendition_file")
    receipt = []
    assert create_rendition_with_receipt(disk_image, Filter("width-1"), receipt).pk == row.pk
    assert receipt == []
    generate.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["row", "file", "source", "old", "shared-file"])
def test_sync_revalidates_first_replacement_after_another_image(disk_image, post, mocker, change):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connection

    first = disk_image
    second = Image.objects.create(title="Later", file=first.file.name, collection=first.collection)
    post.images.add(first, second)
    old = first.get_rendition("width-1")
    spec = "width-1|srgb"
    missing = {first.pk: {spec}, second.pk: {"width-1"}}
    if change == "shared-file":
        first.renditions.create(filter_spec=spec, file=old.file.name, width=1, height=1)
        missing.pop(first.pk)
    mocker.patch(
        "cast.management.commands.sync_renditions.get_obsolete_and_missing_rendition_strings",
        return_value=({old.pk}, missing),
    )

    def change_first():
        try:
            replacement = first.renditions.get(filter_spec=spec)
            if change == "row":
                replacement.delete()
            elif change == "file":
                replacement.file.delete(save=False)
            elif change == "source":
                Image.objects.filter(pk=first.pk).update(focal_point_x=1)
            elif change == "old":
                Rendition.objects.filter(pk=old.pk).update(focal_point_key="changed")
        finally:
            connection.close()

    def pause_after_first(items, **kwargs):
        images = {image.pk: image for image in items}
        yield images[first.pk]
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(change_first).result(timeout=10)
        yield images[second.pk]

    mocker.patch("cast.management.commands.sync_renditions.track", pause_after_first)
    stderr = StringIO()
    if change == "shared-file":
        purge = mocker.spy(Rendition, "purge_from_cache")
        call_command("sync_renditions", post_slug=post.slug, stderr=stderr)
        assert stderr.getvalue() == ""
        assert not Rendition.objects.filter(pk=old.pk).exists()
        assert first.renditions.get(filter_spec=spec).file.name == old.file.name
        assert old.file.storage.exists(old.file.name)
        assert [call.args[0].pk for call in purge.call_args_list] == [old.pk]
    else:
        with pytest.raises(CommandError, match="retirement conflict"):
            call_command("sync_renditions", post_slug=post.slug, stderr=stderr)
        assert f"Rendition retirement conflict for image {first.pk}, rendition {old.pk}." in stderr.getvalue()
        assert Rendition.objects.filter(pk=old.pk).exists()
    assert second.renditions.filter(filter_spec="width-1").exists()
    assert old.file.storage.exists(old.file.name)


@pytest.mark.django_db
@pytest.mark.parametrize("shared", [False, True], ids=["last-reference", "unselected-image"])
def test_sync_retirement_preserves_other_rendition_files(
    post, disk_image, mocker, django_capture_on_commit_callbacks, shared
):
    from cast.models import Blog, Gallery, Post

    class ReplicaRouter:
        def db_for_read(self, model, **hints):
            if model in (Blog, Post, Gallery, Image, Rendition):
                return "migration_other"

    post.images.add(disk_image)
    old = disk_image.get_rendition("width-1")
    replacement = disk_image.get_rendition("width-1|srgb")
    assert replacement.file.name != old.file.name
    replacement_bytes = Path(replacement.file.path).read_bytes()
    if shared:
        other = Image.objects.create(
            title="Outside selection", file=disk_image.file.name, collection=disk_image.collection
        )
        survivor = other.renditions.create(filter_spec="width-1", file=old.file.name, width=1, height=1)
        shared_bytes = Path(old.file.path).read_bytes()
    mocker.patch(
        "cast.management.commands.sync_renditions.get_obsolete_and_missing_rendition_strings",
        return_value=({old.pk}, {}),
    )
    purge = mocker.spy(Rendition, "purge_from_cache")
    blog_slug = post.get_parent().slug
    with override_settings(DATABASE_ROUTERS=[ReplicaRouter()]), django_capture_on_commit_callbacks(execute=True):
        call_command("sync_renditions", post_slug=post.slug, blog_slug=blog_slug)
    assert not Rendition.objects.filter(pk=old.pk).exists()
    replacement.refresh_from_db()
    assert Path(replacement.file.path).read_bytes() == replacement_bytes
    if shared:
        survivor.refresh_from_db()
        assert Path(survivor.file.path).read_bytes() == shared_bytes
        assert [call.args[0].pk for call in purge.call_args_list] == [old.pk]
    else:
        assert not old.file.storage.exists(old.file.name)


@pytest.mark.django_db(transaction=True)
def test_two_rendition_writers_share_the_insert_winner(disk_image, mocker):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections

    from cast.models.image_renditions import create_rendition_with_receipt

    alias = disk_image._state.db
    image_id = disk_image.pk
    spec = "width-1"
    before_insert = Barrier(2)
    save = Rendition.save

    def synchronize_insert(self, *args, **kwargs):
        if self.filter_spec == spec:
            before_insert.wait(timeout=10)
        return save(self, *args, **kwargs)

    mocker.patch.object(Rendition, "save", synchronize_insert)
    storage = Rendition._meta.get_field("file").storage
    write = mocker.spy(storage, "save")

    def generate(_):
        try:
            image = Image.objects.using(alias).get(pk=image_id)
            written = []
            row = create_rendition_with_receipt(image, Filter(spec), written)
            # A different pending spec still runs after resolving the conflict.
            if not written:
                create_rendition_with_receipt(image, Filter("height-1"), written)
            return row.pk, row.file.name, written
        finally:
            connections[alias].close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(generate, range(2)))
    assert first[:2] == second[:2]
    winning_pk, winning_name = first[:2]
    assert disk_image.renditions.get(filter_spec=spec).pk == winning_pk
    assert disk_image.renditions.filter(filter_spec="height-1").count() == 1
    assert len(write.spy_return_list) == 3
    remaining = {name for name in write.spy_return_list if storage.exists(name)}
    assert remaining == {winning_name, disk_image.renditions.get(filter_spec="height-1").file.name}
    assert {name for result in (first, second) for _, name in result[2]} == remaining


@pytest.mark.django_db
@pytest.mark.parametrize("winner_file", [None, "", "images/missing-rendition.png"])
def test_unusable_rendition_insert_winner_preserves_failure(disk_image, mocker, winner_file):
    from django.db import IntegrityError

    from cast.models import image_renditions

    winner = Rendition(image=disk_image, file=winner_file, width=1, height=1) if winner_file is not None else None
    mocker.patch.object(type(Rendition.objects.all()), "first", side_effect=[None, winner])
    mocker.patch.object(image_renditions, "_is_rendition_key_conflict", return_value=True)
    conflict = IntegrityError("synthetic duplicate")
    mocker.patch.object(Rendition, "save", side_effect=conflict)

    written = []
    with pytest.raises(IntegrityError) as error:
        image_renditions.create_rendition_with_receipt(disk_image, Filter("width-1"), written)
    assert error.value is conflict
    assert len(written) == 1
    image_renditions.discard_unreferenced_rendition_files(written, using=disk_image._state.db)


@pytest.mark.django_db
def test_other_rendition_integrity_errors_still_roll_back(disk_image, mocker):
    from django.db import IntegrityError

    from cast.models.image_renditions import create_missing_renditions_for_images

    save = Rendition.save

    def invalid_width(rendition, *args, **kwargs):
        rendition.width = None
        return save(rendition, *args, **kwargs)

    mocker.patch.object(Rendition, "save", invalid_width)
    storage = Rendition._meta.get_field("file").storage
    write = mocker.spy(storage, "save")
    with pytest.raises(IntegrityError):
        create_missing_renditions_for_images({disk_image.pk: {"width-1"}})
    assert not storage.exists(write.spy_return)


@pytest.mark.parametrize(
    "vendor,sqlstate,table_matches,constraint,expected",
    [
        ("other", "23505", True, "key", False),
        ("postgresql", None, True, "key", False),
        ("postgresql", "23503", True, "key", False),
        ("postgresql", "23505", False, "key", False),
        ("postgresql", "23505", True, "unknown", False),
        ("postgresql", "23505", True, "non_unique", False),
        ("postgresql", "23505", True, "other_unique", False),
        ("postgresql", "23505", True, "key", True),
        ("sqlite", "23505", True, "other_unique", False),
    ],
)
def test_rendition_conflict_checks_the_key_constraint(mocker, vendor, sqlstate, table_matches, constraint, expected):
    from sqlite3 import SQLITE_CONSTRAINT_UNIQUE
    from types import SimpleNamespace

    from django.db import IntegrityError

    from cast.models import image_renditions

    table = Rendition._meta.db_table
    cause = ValueError(f"UNIQUE constraint failed: {table}.id")
    cause.sqlite_errorcode = SQLITE_CONSTRAINT_UNIQUE
    if sqlstate is not None:
        cause.diag = SimpleNamespace(
            sqlstate=sqlstate, table_name=table if table_matches else "different_table", constraint_name=constraint
        )
    error = IntegrityError()
    error.__cause__ = cause
    columns = ["image_id", "filter_spec", "focal_point_key"]
    connection = mocker.MagicMock(vendor=vendor)
    connection.introspection.get_constraints.return_value = {
        "key": {"unique": True, "columns": columns},
        "non_unique": {"unique": False, "columns": columns},
        "other_unique": {"unique": True, "columns": ["id"]},
    }
    mocker.patch.object(image_renditions, "connections", {"test_writer": connection})
    assert image_renditions._is_rendition_key_conflict(error, Rendition(), "test_writer") is expected


@pytest.mark.django_db
def test_rendition_writer_loads_only_requested_specs(disk_image):
    from django.db import connections
    from django.test.utils import CaptureQueriesContext

    from cast.models.image_renditions import create_missing_renditions_for_images

    storage = Rendition._meta.get_field("file").storage
    broken = disk_image.create_rendition(Filter("width-1"))
    storage.delete(broken.file.name)
    Rendition.objects.bulk_create(
        Rendition(image=disk_image, filter_spec=f"width-{width}", file=disk_image.file.name, width=width, height=1)
        for width in range(10, 42)
    )
    with CaptureQueriesContext(connections[disk_image._state.db]) as queries:
        create_missing_renditions_for_images({disk_image.pk: {"width-1", "height-1"}})
    table = Rendition._meta.db_table
    rendition_reads = [
        query["sql"].partition(" WHERE ")[2]
        for query in queries
        if query["sql"].startswith("SELECT") and f'FROM "{table}"' in query["sql"]
    ]
    assert rendition_reads
    assert all(f'"{table}"."filter_spec"' in where for where in rendition_reads)
    broken.refresh_from_db()
    assert storage.exists(broken.file.name)
    assert storage.exists(disk_image.renditions.get(filter_spec="height-1").file.name)
    assert disk_image.renditions.count() == 34


@pytest.mark.django_db
def test_sync_retirement_rechecks_file_references_after_commit(
    post, disk_image, mocker, django_capture_on_commit_callbacks
):
    post.images.add(disk_image)
    old = disk_image.get_rendition("width-1")
    disk_image.get_rendition("width-1|srgb")
    old_bytes = Path(old.file.path).read_bytes()
    mocker.patch(
        "cast.management.commands.sync_renditions.get_obsolete_and_missing_rendition_strings",
        return_value=({old.pk}, {}),
    )
    with django_capture_on_commit_callbacks() as callbacks:
        call_command("sync_renditions", post_slug=post.slug)
    assert not Rendition.objects.filter(pk=old.pk).exists()
    # A rendition that starts using the file before the cleanup runs keeps it.
    other = Image.objects.create(title="Late reference", file=disk_image.file.name, collection=disk_image.collection)
    late = other.renditions.create(filter_spec="width-1", file=old.file.name, width=1, height=1)
    for callback in callbacks:
        callback()
    assert Path(late.file.path).read_bytes() == old_bytes
    late.delete()
    for callback in callbacks:
        callback()
    assert not old.file.storage.exists(old.file.name)


@pytest.mark.django_db
def test_only_one_image_at_a_time_is_scaled(disk_image, mocker):
    """Each needs some hundred megabytes, and without a worker the uploads scale them in the web process."""
    from cast.models import image_renditions

    generate = image_renditions._generate_rendition
    locked = []

    def look(*args, **kwargs):
        locked.append(image_renditions.one_image_at_a_time.locked())
        return generate(*args, **kwargs)

    mocker.patch.object(image_renditions, "_generate_rendition", look)
    image_renditions.create_missing_renditions_for_images({disk_image.pk: {"width-1", "height-1"}})

    assert locked == [True, True]
    assert not image_renditions.one_image_at_a_time.locked()
