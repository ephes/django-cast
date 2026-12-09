from dataclasses import dataclass
from typing import Any

from django import forms
from django.db.models import Prefetch, prefetch_related_objects
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_GET
from wagtail.images.models import Image, Rendition

from ..blocks import get_srcset_images_for_slots
from ..gallery_tokens import (
    GALLERY_LIMIT_MESSAGE,
    MAX_GALLERY_IDS_LENGTH,
    MAX_GALLERY_IMAGES,
    MAX_GALLERY_TOKEN_LENGTH,
    gallery_image_pks_match_token,
)
from ..models.theme import get_template_base_dir_choices
from ..renditions import RenditionFilters
from .htmx_helpers import HtmxHttpRequest

# Wagtail block ids are UUIDs; legacy blocks without an id render as "None".
MAX_BLOCK_ID_LENGTH = 64
BLOCK_ID_PATTERN = r"\A[A-Za-z0-9_-]+\Z"


class CommaSeparatedIntegerField(forms.Field):
    def to_python(self, value: Any | None) -> list[int]:  # Any | None from super -> do not override
        if value is not None and (len(value) > MAX_GALLERY_IDS_LENGTH or value.count(",") >= MAX_GALLERY_IMAGES):
            raise forms.ValidationError(GALLERY_LIMIT_MESSAGE)
        if value is None or not value.strip():
            return []
        items = value.split(",")
        if any(len(item.strip()) > 20 for item in items):
            raise forms.ValidationError(GALLERY_LIMIT_MESSAGE)
        try:
            return [int(item.strip()) for item in items]  # image_pks
        except ValueError:
            raise forms.ValidationError(_("Enter a list of image ids."))


class GalleryModalForm(forms.Form):
    image_pks = CommaSeparatedIntegerField()
    current_image_index = forms.IntegerField()
    # Reflected into htmx attributes (``hx-trigger`` filters are evaluated as
    # JavaScript) and into a query string, so only StreamField-style ids pass.
    block_id = forms.RegexField(regex=BLOCK_ID_PATTERN, max_length=MAX_BLOCK_ID_LENGTH, strip=False)
    gallery_token = forms.CharField(max_length=MAX_GALLERY_TOKEN_LENGTH, strip=False)

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        image_pks = cleaned_data.get("image_pks", [])
        current_image_index = cleaned_data.get("current_image_index")
        gallery_token = cleaned_data.get("gallery_token")
        if current_image_index is not None and (current_image_index < 0 or current_image_index >= len(image_pks)):
            raise forms.ValidationError(
                f"current_image_index {current_image_index} is out of range for image_pks with length {len(image_pks)}"
            )
        if image_pks and gallery_token and not gallery_image_pks_match_token(gallery_token, image_pks):
            raise forms.ValidationError("Gallery token does not match image ids.")
        return cleaned_data


@dataclass
class GalleryImageWithIndex:
    image: Image
    gallery_index: int

    def __getattr__(self, name: str) -> Any:
        return getattr(self.image, name)


def get_prev_next_indices(
    image_pks: list[int], current_index: int, *, live_pks: set[int] | None = None
) -> tuple[int | None, int | None]:
    """Return original indices of the nearest surviving gallery entries."""
    if live_pks is None:
        live_pks = set(image_pks)
    prev_index = next((i for i in range(current_index - 1, -1, -1) if image_pks[i] in live_pks), None)
    next_index = next((i for i in range(current_index + 1, len(image_pks)) if image_pks[i] in live_pks), None)
    return prev_index, next_index


GALLERY_MODAL_FALLBACK_THEME = "plain"


def _resolve_gallery_modal_template(template_base_dir: str) -> str:
    """Return the gallery modal template path, falling back to plain if needed."""
    candidate = f"cast/{template_base_dir}/gallery_modal.html"
    try:
        get_template(candidate)
        return candidate
    except TemplateDoesNotExist:
        return f"cast/{GALLERY_MODAL_FALLBACK_THEME}/gallery_modal.html"


@require_GET
def gallery_modal(request: HtmxHttpRequest, template_base_dir: str) -> HttpResponse:
    """
    This view is used to render the modal for a gallery of images. It is requested
    via htmx and opens the modal with the current image and buttons for the prev/next
    images.

    If the form is not valid, it returns a 400 -> htmx will not swap the content.
    """
    available = {slug for slug, _name in get_template_base_dir_choices()}
    if template_base_dir not in available:
        raise Http404("Unknown template base dir")

    form = GalleryModalForm(request.GET)
    if not form.is_valid():
        return HttpResponse(status=400)
    image_pks = form.cleaned_data["image_pks"]
    current_index = form.cleaned_data["current_image_index"]
    block_id = form.cleaned_data["block_id"]
    gallery_token = form.cleaned_data["gallery_token"]
    live_pks = set(Image.objects.filter(pk__in=image_pks).values_list("pk", flat=True))
    prev_index, next_index = get_prev_next_indices(image_pks, current_index, live_pks=live_pks)

    current_image_pk = image_pks[current_index]
    selected_pks = {image_pks[index] for index in (prev_index, current_index, next_index) if index is not None}
    pk_to_image = Image.objects.in_bulk(selected_pks)
    if pk_to_image.keys() != selected_pks and current_image_pk in pk_to_image:
        # A neighbor disappeared. Recompute from one read of the bounded signed list.
        pk_to_image = Image.objects.in_bulk(image_pks)
        prev_index, next_index = get_prev_next_indices(image_pks, current_index, live_pks=set(pk_to_image))

    current_image = pk_to_image.get(current_image_pk)
    if current_image is None:
        raise Http404("Current image not found")
    current_image.gallery_index = current_index

    prev_pk = image_pks[prev_index] if prev_index is not None else None
    next_pk = image_pks[next_index] if next_index is not None else None
    images = [pk_to_image[pk] for pk in {prev_pk, current_image_pk, next_pk} if pk is not None]

    # Filter specs depend on each selected image's size and format.
    rendition_filters_by_pk = {
        image.pk: RenditionFilters.from_wagtail_image_with_type(image, "regular") for image in images
    }
    filter_specs = {
        spec
        for filters in rendition_filters_by_pk.values()
        for spec in (*filters.filter_strings, *filters.format_fallback_specs.values())
    }
    prefetch_related_objects(
        images,
        Prefetch(
            "renditions",
            queryset=Rendition.objects.filter(filter_spec__in=filter_specs),
            to_attr="modal_renditions",
        ),
    )
    for image in images:
        fetched_renditions = {r.filter_spec: r for r in image.modal_renditions}
        images_for_slots = get_srcset_images_for_slots(
            image,
            "regular",
            renditions=fetched_renditions,
            rendition_filters=rendition_filters_by_pk[image.pk],
            fill_missing_formats=True,
        )
        [image.modal] = images_for_slots.values()

    prev_image = (
        GalleryImageWithIndex(image=pk_to_image[prev_pk], gallery_index=prev_index)
        if prev_pk is not None and prev_index is not None
        else None
    )
    next_image = (
        GalleryImageWithIndex(image=pk_to_image[next_pk], gallery_index=next_index)
        if next_pk is not None and next_index is not None
        else None
    )

    context = {
        "current_image": current_image,
        "prev_image": prev_image,
        "next_image": next_image,
        "image_pks": ",".join([str(pk) for pk in image_pks]),
        "gallery_token": gallery_token,
        "template_base_dir": template_base_dir,
        "block_id": block_id,
    }
    template_name = _resolve_gallery_modal_template(template_base_dir)
    return render(request, template_name, context=context)
