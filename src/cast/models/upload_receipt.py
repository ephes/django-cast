"""What the photo page has already stored, so that repeating a request creates nothing twice."""

from django.conf import settings
from django.db import models
from wagtail.images.models import Image


class UploadReceipt(models.Model):
    """The answer to one request of the photo page or of a gallery in the page editor.

    The browser chooses a key for every photo and every confirmed post and repeats it when an answer got
    lost. The receipt of a photo gets the post, too, once the photo is part of one. A receipt without an
    image and without a post belongs to something that was removed again.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    key = models.UUIDField()
    image = models.ForeignKey(Image, null=True, on_delete=models.SET_NULL, related_name="+")
    post = models.ForeignKey("cast.Post", null=True, on_delete=models.SET_NULL, related_name="+")
    # The version of the post that the person has seen and may still publish with this key. Empty after that.
    draft = models.ForeignKey("wagtailcore.Revision", null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    # Otherwise the CMS would count it as a use of the image.
    wagtail_reference_index_ignore = True

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="cast_upload_receipt_key")]

    def __str__(self) -> str:
        return str(self.key)
