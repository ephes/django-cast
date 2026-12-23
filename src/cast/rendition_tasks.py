"""Create the renditions of published posts and of replaced image files outside the transaction that needs them."""

from __future__ import annotations

import logging
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING

from django.core.cache import cache
from django.db import transaction
from django_tasks import task
from django_tasks.backends.immediate import ImmediateBackend
from wagtail.images.models import AbstractImage, Image

from . import appsettings
from .models.image_renditions import (
    create_missing_renditions_for_images,
    get_missing_renditions_for_used_image,
    get_obsolete_and_missing_rendition_strings,
    group_images_by_database,
)
from .renditions import get_image_format_by_name

if TYPE_CHECKING:
    from .models import Post

logger = logging.getLogger(__name__)

# How long a page waits for a queued task before it queues another one.
QUEUED_SECONDS = 60 * 60
# Mails on the same worker go first.
PRIORITY = -10


@task()
def create_replaced_image_renditions(image_id: int, using: str) -> None:
    """Create the renditions that posts need of one image. Queued tasks refer to this name."""
    image = Image.objects.using(using).filter(pk=image_id).first()
    if image is not None:
        missing = get_missing_renditions_for_used_image(image)
        create_missing_renditions_for_images(missing, using=using, inventoried=image)


def queue_replaced_image_renditions(image: AbstractImage) -> None:
    """Queue the renditions once the new file is committed, on ``CAST_RENDITION_TASK_BACKEND``.

    Posts refer to Wagtail's own image model, so images of a custom model are ignored.
    """
    if isinstance(image, Image):
        transaction.on_commit(partial(_enqueue_if_missing, image), using=image._state.db)


def queue_post_renditions(post: Post) -> None:
    """Queue the missing renditions of a published post, one task per image, once the publication is committed.

    Until then pages show the originals. A format they cannot show, such as GIF,
    gets its renditions right here. One broken original affects no other image.
    """
    for using, images in group_images_by_database(post.get_all_images()).items():
        _, missing = get_obsolete_and_missing_rendition_strings(images, using=using)
        for image in {image.pk: image for _, image in images if image.pk in missing}.values():
            if get_image_format_by_name(image.file.name) is None:
                try:
                    create_missing_renditions_for_images({image.pk: missing[image.pk]}, using=using)
                except Exception:
                    logger.exception("Could not create the renditions of image %s.", image.pk)
            else:
                transaction.on_commit(partial(_enqueue, image.pk, using), using=using)


def create_post_renditions_now(post: Post) -> None:
    """Create the missing renditions of a published post like its tasks do, for output that keeps its addresses."""
    for using, images in group_images_by_database(post.get_all_images()).items():
        _, missing = get_obsolete_and_missing_rendition_strings(images, using=using)
        for image_id in missing:
            try:
                create_replaced_image_renditions.func(image_id, using)
            except Exception:
                logger.exception("Could not create the renditions of image %s.", image_id)


def queue_lost_renditions(image: AbstractImage) -> None:
    """Queue the renditions of an image that a page shows without any.

    This makes up for a task that was lost or failed. A backend that would run
    the task right away must not slow down a visitor.
    """
    if not isinstance(image, Image) or image.pk is None:
        return
    try:
        backend = create_replaced_image_renditions.using(backend=appsettings.CAST_RENDITION_TASK_BACKEND).get_backend()
        using = image._state.db
        if not isinstance(backend, ImmediateBackend) and cache.add(_queued_key(image.pk, using), True, QUEUED_SECONDS):
            transaction.on_commit(partial(_enqueue, image.pk, using), using=using)
    except Exception:
        logger.warning("Could not look for lost renditions of image %s.", image.pk, exc_info=True)


def _queued_key(image_id: int, using: str) -> str:
    return f"cast:renditions-queued:{using}:{image_id}"


def _enqueue_if_missing(image: Image) -> None:
    try:
        missing = get_missing_renditions_for_used_image(image)
    except Exception:
        # The new file is stored already, so do not answer the editor with an error.
        logger.exception("Could not look up the renditions of replaced image %s; run sync_renditions.", image.pk)
        return
    if missing:
        _enqueue(image.pk, image._state.db)


def _enqueue(image_id: int, using: str) -> None:
    try:
        queued = create_replaced_image_renditions.using(backend=appsettings.CAST_RENDITION_TASK_BACKEND)
        # django-tasks 0.7, used by Wagtail 7.0, has no such flag: every backend takes a priority.
        if getattr(queued.get_backend(), "supports_priority", True):
            queued = queued.using(priority=PRIORITY)
        queued.enqueue(image_id, using)
    except Exception:
        # The post or image is stored already, so do not answer the editor with an error.
        logger.exception("Could not queue the renditions of image %s; run sync_renditions.", image_id)
        return
    with suppress(Exception):
        cache.set(_queued_key(image_id, using), True, QUEUED_SECONDS)
