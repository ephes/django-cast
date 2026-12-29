"""The step from the former gallery table to the images of a post."""

import importlib
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection

from cast.devdata import create_image
from cast.models import Gallery, Post

migration = importlib.import_module("cast.migrations.0106_post_gallery_images")


@pytest.mark.django_db
def test_posts_keep_the_images_of_their_galleries(post):
    images = [create_image() for _ in range(3)]
    first, second, unused = (Gallery.objects.create() for _ in range(3))
    first.images.add(*images[:2])
    second.images.add(*images[1:])  # shares an image with the first gallery
    unused.images.add(create_image())
    post.galleries.add(first, second)

    for _ in range(2):  # a second run changes nothing
        migration.copy_gallery_images(apps, SimpleNamespace(connection=connection))
        assert sorted(post.gallery_images.values_list("pk", flat=True)) == [image.pk for image in images]
        assert Post.gallery_images.through.objects.count() == 3
    # The former rows stay, so going back finds them.
    assert set(post.galleries.all()) == {first, second}

    # They do not keep an image or a post from being deleted.
    images[1].delete()
    assert set(post.gallery_images.all()) == {images[0], images[2]}
    post.delete()
    connection.check_constraints()
