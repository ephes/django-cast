"""Create the renditions of posts and of replaced image files outside the request or transaction that needs them.

With the conversion service, ``cast.image_conversion`` orders them and these tasks only find out what is missing.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from contextlib import suppress
from functools import partial
from hashlib import md5
from typing import TYPE_CHECKING, Any

from django.core.cache import cache
from django.db import transaction
from django_tasks import task
from django_tasks.backends.immediate import ImmediateBackend
from wagtail.images.models import AbstractImage, Image

from . import appsettings
from .conversion import resume
from .file_replacement import claim_row_write
from .image_conversion import ADMIN_THUMBNAIL, has_failed, order_renditions
from .mediahelm import is_configured
from .models.image_renditions import (
    create_missing_renditions_for_images,
    get_missing_renditions_for_used_image,
    get_obsolete_and_missing_rendition_strings,
    get_used_image_types,
    group_images_by_database,
)
from .renditions import ImageType, is_left_to_worker

if TYPE_CHECKING:
    from .models import Post

logger = logging.getLogger(__name__)

# How long a page waits for a queued task before it queues another one.
QUEUED_SECONDS = 60 * 60
# How long a preview trusts the note about a draft task. It covers a task that got lost.
DRAFT_NOTE_SECONDS = 10 * 60
QUEUED, FAILED = "queued", "failed"
# Mails on the same worker go first.
PRIORITY = -10


@task()
def create_replaced_image_renditions(image_id: int, using: str) -> None:
    """Create the renditions that posts need of one image. Queued tasks refer to this name."""
    image = Image.objects.using(using).filter(pk=image_id).first()
    if image is not None:
        missing = get_missing_renditions_for_used_image(image)
        create_missing_renditions_for_images(missing, using=using, inventoried=image)
        if not missing and get_used_image_types(image):
            # The task of the draft was faster, but it leaves page caches alone. A public
            # page may be cached with the originals.
            claim_row_write(Image, image_id, using=using)


@task()
def create_draft_renditions(image_id: int, using: str, image_types: list[ImageType]) -> None:
    """Create the renditions that a draft needs of one image. Queued tasks refer to this name.

    No public page changes, so page caches are not told.
    """
    image = Image.objects.using(using).filter(pk=image_id).first()
    if image is None:
        return
    note = _draft_key(image, image_types, using)
    try:
        _, missing = get_obsolete_and_missing_rendition_strings(
            [(image_type, image) for image_type in image_types], using=using
        )
        for specs in missing.values():
            specs.add(ADMIN_THUMBNAIL)
        create_missing_renditions_for_images(missing, using=using, inventoried=image, touch_image=False)
    except Exception:
        with suppress(Exception):
            cache.set(note, FAILED, DRAFT_NOTE_SECONDS)
        raise
    with suppress(Exception):
        cache.delete(note)


def queue_replaced_image_renditions(image: AbstractImage) -> None:
    """Queue the renditions once the new file is committed, on ``CAST_RENDITION_TASK_BACKEND``.

    Posts refer to Wagtail's own image model, so images of a custom model are ignored.
    """
    if isinstance(image, Image):
        transaction.on_commit(partial(_enqueue_if_missing, image), using=image._state.db)


def queue_post_renditions(post: Post) -> None:
    """Queue the missing renditions of a published post, one task per image, once the publication is committed.

    Until then pages show the originals, or a small preview of a HEIC. Another format they cannot
    show, such as GIF, gets its renditions right here. One broken original affects no other image.
    """
    for using, images in group_images_by_database(post.get_all_images()).items():
        _, missing = get_obsolete_and_missing_rendition_strings(images, using=using)
        for image in {image.pk: image for _, image in images if image.pk in missing}.values():
            if not is_left_to_worker(image.file.name):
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


def draft_renditions_are_queued(image: AbstractImage) -> bool:
    """Return whether a worker creates the renditions of this image for drafts.

    Otherwise the preview creates them itself: on a backend that runs tasks right away,
    for a custom image model and for a format that pages cannot show, such as GIF.
    """
    if not isinstance(image, Image) or not is_left_to_worker(image.file.name):
        return False
    if is_configured() and not image.is_svg():
        return True
    try:
        return not isinstance(_on_backend(create_draft_renditions).get_backend(), ImmediateBackend)
    except Exception:
        logger.warning("Could not use the task backend for the renditions of drafts.", exc_info=True)
        return False


def queue_draft_renditions(image: Image, image_types: Collection[ImageType], using: str) -> bool:
    """Queue the missing renditions of an image in a draft unless they are queued already.

    Return ``False`` if creating them failed a short while ago, so that nobody waits for them.
    """
    if is_configured():
        _, missing = get_obsolete_and_missing_rendition_strings(
            [(image_type, image) for image_type in image_types], using=using
        )
        if not order_renditions(image, missing.get(image.pk, set())):
            return not has_failed(image)
    note = _draft_key(image, image_types, using)
    state = cache.get(note)
    if state is None:
        transaction.on_commit(partial(_enqueue_draft, note, image.pk, using, sorted(image_types)), using=using)
    return state != FAILED


def _enqueue_draft(note: str, image_id: int, using: str, image_types: list[ImageType]) -> None:
    if not cache.add(note, QUEUED, DRAFT_NOTE_SECONDS):
        return
    try:
        _on_backend(create_draft_renditions).enqueue(image_id, using, image_types)
    except Exception:
        # The draft is stored already, so do not answer the editor with an error.
        logger.exception("Could not queue the renditions of image %s for a draft.", image_id)
        cache.set(note, FAILED, DRAFT_NOTE_SECONDS)


def _draft_key(image: Image, image_types: Collection[ImageType], using: str) -> str:
    """Name what a task creates: a new file or another use of the image needs a new task."""
    source = md5(f"{image.file.name}:{image.file_hash}".encode(), usedforsecurity=False).hexdigest()
    return f"cast:draft-renditions:{using}:{image.pk}:{source}:{','.join(sorted(image_types))}"


def queue_lost_renditions(image: AbstractImage) -> None:
    """Queue the renditions of an image that a page shows without any.

    This makes up for a task that was lost or failed. A backend that would run
    the task right away must not slow down a visitor.
    """
    if not isinstance(image, Image) or image.pk is None:
        return
    try:
        if is_configured() and cache.add(f"cast:conversions-resumed:{image._state.db}", True, QUEUED_SECONDS):
            resume(image._state.db)
        backend = create_replaced_image_renditions.using(backend=appsettings.CAST_RENDITION_TASK_BACKEND).get_backend()
        using = image._state.db
        if not isinstance(backend, ImmediateBackend) and cache.add(_queued_key(image.pk, using), True, QUEUED_SECONDS):
            transaction.on_commit(partial(_enqueue, image.pk, using), using=using)
    except Exception:
        logger.warning("Could not look for lost renditions of image %s.", image.pk, exc_info=True)


def _queued_key(image_id: int, using: str) -> str:
    return f"cast:renditions-queued:{using}:{image_id}"


def _on_backend(queued: Any) -> Any:
    """Return the task for ``CAST_RENDITION_TASK_BACKEND``, behind the mails if the backend knows priorities."""
    queued = queued.using(backend=appsettings.CAST_RENDITION_TASK_BACKEND)
    # django-tasks 0.7, used by Wagtail 7.0, has no such flag: every backend takes a priority.
    if getattr(queued.get_backend(), "supports_priority", True):
        queued = queued.using(priority=PRIORITY)
    return queued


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
        _on_backend(create_replaced_image_renditions).enqueue(image_id, using)
    except Exception:
        # The post or image is stored already, so do not answer the editor with an error.
        logger.exception("Could not queue the renditions of image %s; run sync_renditions.", image_id)
        return
    with suppress(Exception):
        cache.set(_queued_key(image_id, using), True, QUEUED_SECONDS)
