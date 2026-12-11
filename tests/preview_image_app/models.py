from django.db import models
from wagtail.images.models import AbstractImage, AbstractRendition


class PreviewImage(AbstractImage):
    admin_form_fields = ()
    # A second file column: media_stale must protect every file field of the configured image model.
    poster = models.FileField(blank=True, default="")


class PreviewRendition(AbstractRendition):
    image = models.ForeignKey(PreviewImage, on_delete=models.CASCADE, related_name="renditions")

    class Meta:
        unique_together = (("image", "filter_spec", "focal_point_key"),)
