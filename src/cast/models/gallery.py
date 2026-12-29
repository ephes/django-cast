from django.db import models
from model_utils.models import TimeStampedModel
from wagtail.images.models import Image


class Gallery(TimeStampedModel):
    """The former table of image sets. Nothing reads or writes it; the next release removes it.

    The images of the galleries of a post are in ``Post.gallery_images``. The rows stay for one
    release, so that a site can reverse the migration and go back. The model stays with them:
    without it, Django would not remove their references to a deleted image or post, and the
    database would refuse to delete it.
    """

    images: models.ManyToManyField = models.ManyToManyField(Image)  # FIXME mypy are you ok?
    signature = models.CharField(blank=True, db_index=True, default="", editable=False, max_length=64)
