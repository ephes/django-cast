"""Generating renditions downloads each original at most once per operation."""

from io import BytesIO
from types import SimpleNamespace

import pytest
from django.core.files.base import ContentFile, File
from django.core.files.storage import FileSystemStorage, Storage
from django.core.management import call_command
from PIL import Image as PillowImage
from wagtail.images.models import Filter, Image, Rendition
from wagtail.models import Collection

from cast.blocks import CastImageChooserBlock
from cast.models import Gallery
from cast.models.image_renditions import create_missing_renditions_for_posts, get_all_filterstrings
from cast.preview_media import PreviewMedia
from cast.renditions import shared_original


class RemoteStorage(Storage):
    """Has no local paths and hands out a new download for every open, like S3."""

    file_class = File

    def __init__(self):
        self.contents = {}
        self.downloads = []
        self.max_open = 0

    def _save(self, name, content):
        content.seek(0)
        self.contents[name] = content.read()
        return name

    def exists(self, name):
        return name in self.contents

    def size(self, name):
        return len(self.contents[name])

    def _open(self, name, mode="rb"):
        download = self.file_class(BytesIO(self.contents[name]), name=name)
        self.downloads.append(download)
        self.max_open = max(self.max_open, sum(not item.closed for item in self.downloads))
        return download

    @property
    def names(self):
        return sorted(item.name for item in self.downloads)


@pytest.fixture
def originals(db, tmp_path, monkeypatch):
    storage = RemoteStorage()
    monkeypatch.setattr(Image._meta.get_field("file"), "storage", storage)
    monkeypatch.setattr(Rendition._meta.get_field("file"), "storage", FileSystemStorage(location=str(tmp_path)))
    return storage


@pytest.fixture
def images(originals):
    collection = Collection.get_first_root_node() or Collection.add_root(instance=Collection(name="Root"))
    created = []
    for index, image_format in enumerate(("JPEG", "PNG")):
        data = BytesIO()
        PillowImage.linear_gradient("L").resize((2400, 1600)).convert("RGB").save(data, format=image_format)
        name = f"original-{index}.{image_format.lower()}"
        image = Image(title=name, file=ContentFile(data.getvalue(), name=name), collection=collection)
        image.save()
        created.append(image)
    originals.downloads.clear()
    originals.max_open = 0
    return created


def preview(post, images):
    post.body = [
        {
            "type": "overview",
            "value": [
                {"type": "image", "value": images[0].pk},
                {"type": "gallery", "value": {"gallery": [{"type": "item", "value": image.pk} for image in images]}},
            ],
        }
    ]
    PreviewMedia.from_post(post)


def publish(post, images):
    post.images.add(images[0])
    gallery = Gallery.objects.create()
    gallery.images.add(*images)
    post.galleries.add(gallery)
    create_missing_renditions_for_posts([post])


def sync(post, images):
    post.images.add(images[0])
    gallery = Gallery.objects.create()
    gallery.images.add(*images)
    post.galleries.add(gallery)
    call_command("sync_renditions", post_slug=post.slug)


@pytest.mark.parametrize("operation", [preview, publish, sync])
def test_each_original_is_downloaded_once(post, images, originals, operation):
    required = set(get_all_filterstrings([("regular", images[0]), *(("gallery", image) for image in images)]))
    assert len(required) > 2 * len(images)

    operation(post, images)

    assert set(Rendition.objects.values_list("image_id", "filter_spec")) == required
    assert originals.names == sorted(image.file.name for image in images)
    # Memory: one original at a time, and none is kept afterwards.
    assert originals.max_open == 1
    assert all(download.closed for download in originals.downloads)

    # The renditions are the ones Wagtail generates from a fresh download.
    for rendition in Rendition.objects.select_related("image"):
        fresh = rendition.image.generate_rendition_file(Filter(rendition.filter_spec))
        with rendition.file.open("rb") as shared:
            fresh.seek(0)
            assert shared.read() == fresh.read()

    originals.downloads.clear()
    operation(post, images)
    assert originals.names == []


def test_sync_repairs_missing_files_and_rows_with_one_download(post, images, originals):
    image = images[0]
    post.images.add(image)
    call_command("sync_renditions", post_slug=post.slug)
    broken, deleted, *_ = Rendition.objects.order_by("pk")
    broken.file.storage.delete(broken.file.name)
    deleted.delete()
    originals.downloads.clear()

    call_command("sync_renditions", post_slug=post.slug)

    assert originals.names == [image.file.name]
    broken.refresh_from_db()
    assert broken.file.storage.exists(broken.file.name)


@pytest.mark.parametrize("operation", [publish, sync])
def test_failure_to_close_the_original_rolls_back(post, images, monkeypatch, tmp_path, operation):
    def refuse(self):
        raise OSError("synthetic close failure")

    monkeypatch.setattr(RemoteStorage, "file_class", type("Unclosable", (File,), {"close": refuse}))
    with pytest.raises(OSError, match="synthetic close failure"):
        operation(post, images)
    assert not Rendition.objects.exists()
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


def test_image_block_outside_the_repository_downloads_the_original_once(images, originals):
    image = images[0]
    repository = SimpleNamespace(image_by_id={}, renditions_for_posts={})
    _, renditions = CastImageChooserBlock.get_image_and_renditions(image.pk, {"repository": repository})
    assert len(renditions) > 1
    assert originals.names == [image.file.name]
    assert originals.downloads[0].closed


def test_shared_original_leaves_an_open_file_to_its_owner(images, originals):
    image = images[0]
    with image.file.open("rb"):
        with shared_original(image):
            for width in (10, 20):
                image.create_rendition(Filter(f"width-{width}"))
        assert not image.file.closed
    assert originals.names == [image.file.name]
