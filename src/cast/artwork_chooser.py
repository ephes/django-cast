"""A window to upload the cover of a podcast, or to take one that is already there."""

import hashlib
import re
from pathlib import PurePosixPath
from typing import Any, cast

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile, File
from django.forms import Media
from django.template.defaultfilters import filesizeformat
from django.utils.translation import gettext_lazy as _
from wagtail.admin.staticfiles import versioned_static
from wagtail.admin.ui.tables import Column
from wagtail.admin.views.generic.chooser import ChooseResultsView, ChooseView, ChosenView, CreateView
from wagtail.admin.viewsets.chooser import ChooserViewSet
from wagtail.admin.widgets import BaseChooser
from wagtail.images.fields import WagtailImageField

from .image_metadata import sanitize_upload
from .models import ItunesArtWork
from .models.itunes import FEED_ARTWORK_MAX_SIZE, FEED_ARTWORK_STEM_LENGTH

FEED_ARTWORK_MIN_SIZE = 1400
APPLE_FORMATS = ("jpeg", "png")
PREVIEW_SIZE = 165


class ArtworkUploadForm(forms.ModelForm):
    """Explains what Apple Podcasts would reject, before the podcast is published with it."""

    original = WagtailImageField(
        label=_("Image file"), widget=forms.FileInput(attrs={"accept": "image/jpeg,image/png"})
    )

    class Meta:
        model = ItunesArtWork
        fields = ["original"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        field = cast(WagtailImageField, self.fields["original"])
        rules = _(
            "Square, JPEG or PNG, at least %(min)s × %(min)s pixels, ideally %(max)s × %(max)s. "
            "Apple Podcasts rejects other covers."
        ) % {"min": FEED_ARTWORK_MIN_SIZE, "max": FEED_ARTWORK_MAX_SIZE}
        if field.max_upload_size is not None:
            limit = _("The file may have up to %(size)s.") % {"size": filesizeformat(field.max_upload_size)}
            rules = f"{rules} {limit}"
        field.help_text = rules

    def clean_original(self) -> Any:
        upload = self.cleaned_data["original"]
        width, height = upload.image.get_size()
        errors = []
        if upload.image.format_name not in APPLE_FORMATS:
            errors.append(
                ValidationError(
                    _("This is a %(format)s file. Please save the cover as JPEG or PNG."),
                    code="artwork_format",
                    params={"format": upload.image.format_name.upper()},
                )
            )
        if width != height:
            errors.append(
                ValidationError(
                    _(
                        "The cover has to be square. This image is %(width)s pixels wide and %(height)s pixels high; "
                        "please crop it so that both are the same."
                    ),
                    code="artwork_not_square",
                    params={"width": width, "height": height},
                )
            )
        if min(width, height) < FEED_ARTWORK_MIN_SIZE:
            errors.append(
                ValidationError(
                    _(
                        "The cover is too small: %(width)s × %(height)s pixels, and at least %(min)s × %(min)s are "
                        "needed. Please use the original file; enlarging a small image makes it blurry."
                    ),
                    code="artwork_too_small",
                    params={"width": width, "height": height, "min": FEED_ARTWORK_MIN_SIZE},
                )
            )
        if errors:
            raise ValidationError(errors)
        return prepared_original(upload)


def prepared_original(upload: File) -> File:
    """Without the place where a photo was taken, as everybody can load the original, and under its own name.

    Some storages overwrite a file with the same name, and many covers are called "cover.jpg".
    """
    try:
        content = sanitize_upload(upload).read()
    except (OSError, ValueError, SyntaxError) as error:
        raise ValidationError(
            _("This image cannot be used. Please save it again as JPEG or PNG with %(max)s × %(max)s pixels."),
            code="artwork_unusable",
            params={"max": FEED_ARTWORK_MAX_SIZE},
        ) from error
    name = PurePosixPath(upload.name or "")
    digest = hashlib.sha256(content).hexdigest()[:12]
    return ContentFile(content, name=f"{name.stem[:FEED_ARTWORK_STEM_LENGTH]}-{digest}{name.suffix}")


def artwork_title(artwork: ItunesArtWork) -> str:
    name = re.sub(r"-[0-9a-f]{12}(_\w{7})?(?=\.\w+$)", "", PurePosixPath(artwork.original.name or "").name)
    return f"{name} ({artwork.original_width} × {artwork.original_height})"


def artwork_preview(artwork: ItunesArtWork) -> dict[str, Any]:
    """What the script and the template of Wagtail's image chooser expect."""
    return {"url": artwork.get_feed_image_url(), "width": PREVIEW_SIZE, "height": PREVIEW_SIZE}


class ArtworkChooserWidget(BaseChooser):
    """Looks and works like Wagtail's image chooser."""

    template_name = "wagtailimages/widgets/image_chooser.html"
    classname = "image-chooser"
    js_constructor = "ImageChooser"
    show_edit_link = False

    def get_display_title(self, instance: ItunesArtWork) -> str:
        return artwork_title(instance)

    def get_value_data_from_instance(self, instance: ItunesArtWork) -> dict[str, Any]:
        return {
            **super().get_value_data_from_instance(instance),
            "preview": artwork_preview(instance),
            "default_alt_text": "",
        }

    def get_context(self, name: str, value_data: dict[str, Any], attrs: dict[str, Any]) -> dict[str, Any]:
        return {**super().get_context(name, value_data, attrs), "preview": value_data.get("preview", {})}

    @property
    def media(self) -> Media:
        return Media(
            js=[
                versioned_static("wagtailimages/js/image-chooser-modal.js"),
                versioned_static("wagtailimages/js/image-chooser.js"),
            ]
        )


class ArtworkListMixin:
    ordering = "-created"
    results_template_name = "cast/artwork/chooser_results.html"
    creation_tab_id = "upload"  # the script of the image chooser looks for it

    @property
    def columns(self) -> list[Column]:
        title = self.title_column  # type: ignore[attr-defined]
        title.accessor = artwork_title
        return [ArtworkPreviewColumn("preview", label=_("Preview"), accessor=artwork_preview), title]


class ArtworkPreviewColumn(Column):
    cell_template_name = "cast/artwork/preview_cell.html"


class ArtworkChosenMixin:
    creation_tab_id = "upload"

    def get_display_title(self, instance: ItunesArtWork) -> str:
        return artwork_title(instance)

    def get_chosen_response_data(self, item: ItunesArtWork) -> dict[str, Any]:
        data = super().get_chosen_response_data(item)  # type: ignore[misc]
        return {**data, "preview": artwork_preview(item), "default_alt_text": ""}


class ArtworkChooseView(ArtworkListMixin, ChooseView):
    template_name = "cast/artwork/chooser.html"


class ArtworkChooseResultsView(ArtworkListMixin, ChooseResultsView):
    pass


class ArtworkChosenView(ArtworkChosenMixin, ChosenView):
    pass


class ArtworkCreateView(ArtworkChosenMixin, CreateView):
    pass


class ArtworkChooserViewSet(ChooserViewSet):
    model = ItunesArtWork
    icon = "image"
    choose_one_text = _("Upload a cover")
    choose_another_text = _("Change the cover")
    page_title = _("Podcast cover")
    search_tab_label = _("Covers already there")
    creation_tab_label = _("New cover")
    create_action_label = _("Upload")
    create_action_clicked_label = _("Uploading…")
    creation_form_class = ArtworkUploadForm
    base_widget_class = ArtworkChooserWidget
    choose_view_class = ArtworkChooseView
    choose_results_view_class = ArtworkChooseResultsView
    chosen_view_class = ArtworkChosenView
    create_view_class = ArtworkCreateView
    register_widget = False  # a site chooses it with GuidedPodcastForm


artwork_chooser_viewset = ArtworkChooserViewSet("cast_artwork_chooser", url_prefix="cast/artwork-chooser")
