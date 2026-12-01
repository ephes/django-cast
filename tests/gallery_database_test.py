"""Gallery mutations must stay on the relation's database, even with colliding PKs."""

from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test.utils import CaptureQueriesContext
from PIL import Image as PillowImage
from wagtail.images.models import Image
from wagtail.models import Collection

from cast.models import Gallery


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
