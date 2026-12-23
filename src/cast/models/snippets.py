from django.db import models
from django.utils.translation import gettext_lazy as _
from wagtail.snippets.models import register_snippet


@register_snippet
class PostCategory(models.Model):
    """Post category snippet for grouping posts."""

    name = models.CharField(_("name"), max_length=255, unique=True, help_text=_("The name for this category"))
    slug = models.SlugField(_("slug"), unique=True, help_text=_("A slug to identify posts by this category"))

    class Meta:
        verbose_name = _("Post Category")
        verbose_name_plural = _("Post Categories")
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name
