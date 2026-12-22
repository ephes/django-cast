"""Refresh the renditions of an image whose file was replaced in the Wagtail admin."""

import logging
from functools import partial

from django.db import transaction
from django_tasks import task
from wagtail.images.models import AbstractImage, Image

from . import appsettings
from .models.image_renditions import create_missing_renditions_for_images, get_missing_renditions_for_used_image

logger = logging.getLogger(__name__)


@task()
def create_replaced_image_renditions(image_id: int, using: str) -> None:
    """Create the renditions that posts need of one image."""
    image = Image.objects.using(using).filter(pk=image_id).first()
    if image is not None:
        missing = get_missing_renditions_for_used_image(image)
        create_missing_renditions_for_images(missing, using=using, inventoried=image)


def queue_replaced_image_renditions(image: AbstractImage) -> None:
    """Queue the renditions once the new file is committed, on ``CAST_RENDITION_TASK_BACKEND``.

    Posts refer to Wagtail's own image model, so images of a custom model are ignored.
    """
    if isinstance(image, Image):
        transaction.on_commit(partial(_enqueue, image), using=image._state.db)


def _enqueue(image: Image) -> None:
    try:
        if get_missing_renditions_for_used_image(image):
            create_replaced_image_renditions.using(backend=appsettings.CAST_RENDITION_TASK_BACKEND).enqueue(
                image.pk, image._state.db
            )
    except Exception:
        # The new file is stored already, so do not answer the editor with an error.
        logger.exception("Could not queue the renditions of replaced image %s; run sync_renditions.", image.pk)
