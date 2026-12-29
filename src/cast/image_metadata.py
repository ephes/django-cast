"""GPS removal and rendition refresh for newly supplied Wagtail image files."""

import logging
import re
from io import BytesIO
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile, File
from django.utils.html import format_html
from django.utils.translation import gettext as _
from PIL import ExifTags, Image, ImageSequence, UnidentifiedImageError
from PIL.JpegImagePlugin import get_sampling
from wagtail.images.fields import WagtailImageField, get_allowed_image_extensions
from wagtail.images.forms import BaseImageForm, get_image_base_form
from wagtail.utils.file import hash_filelike
from willow.image import Image as WillowImage

from .image_conversion import get_state_text
from .rendition_tasks import queue_replaced_image_renditions

logger = logging.getLogger(__name__)

GPS_INFO = ExifTags.IFD.GPSInfo
XMP_IN_EXIF = 700
GPSImageForm: Any = None
MAX_INSPECTION_FRAMES = 100
# Phones take photos of 48 to 64 megapixels and panoramas of about 63. Every rendition decodes
# all of them: 75 megapixels take 0.3 GB as JPEG and 0.8 GB as HEIC.
MAX_INSPECTION_PIXELS = 75_000_000
# Pillow opens a JPEG with further pictures behind the first as MPO, except for Ultra HDR.
JPEG_FORMATS = {"JPEG", "MPO"}
# Coordinates and names of places in XMP, and the position in a video that some phones append to a photo.
# A program chooses the prefix of a namespace itself: photoshop:City may be called ps:City.
LOCATION = re.compile(
    rb"gps_?(?:dest_?)?l(?:at|on)|geo:l(?:at|on)|/wgs84_pos#"
    rb"|[<:](?:city|state|country(?:code|name)?|province(?:state|name)?|(?:sub)?location\w*)[\s=>/]"
    rb"|com\.apple\.quicktime\.location|\xa9xyz.{4}[+-]\d",
    re.IGNORECASE | re.DOTALL,
)
# The entry that leads to the coordinates in EXIF: tag, type (LONG or IFD) and one value, in both
# byte orders. Looking for its bytes also finds it in embedded pictures and in damaged EXIF, where
# Pillow gives up earlier than other programs.
GPS_ENTRY = re.compile(rb"\x88\x25\x00[\x04\x0d]\x00\x00\x00\x01|\x25\x88[\x04\x0d]\x00\x01\x00\x00\x00", re.DOTALL)
# Text in PNG that is compressed, or written in hexadecimal by ImageMagick, cannot be searched.
HIDDEN_PNG_TEXT = re.compile(rb"zTXt[^\0]{1,79}\0\0|iTXt[^\0]{1,79}\0\x01\0|tEXtRaw profile type ", re.DOTALL)


class UploadRefused(ValueError):
    """The image cannot be accepted. The message tells the editor what to do."""


class GPSInspectionBudgetExceeded(UploadRefused):
    """Raster metadata inspection exceeded its supported work budget."""


def max_megapixels(limit: int | None = None) -> int:
    return min(limit or MAX_INSPECTION_PIXELS, MAX_INSPECTION_PIXELS) // 1_000_000


def check_budget(frames: int, pixels: int, max_pixels: int | None = None) -> None:
    """Refuse images that need too much memory or time, before any pixel is decoded.

    A site can set a lower limit than ``MAX_INSPECTION_PIXELS`` for its uploads.
    """
    if frames <= MAX_INSPECTION_FRAMES and pixels <= min(max_pixels or MAX_INSPECTION_PIXELS, MAX_INSPECTION_PIXELS):
        return
    if frames == 1:
        raise GPSInspectionBudgetExceeded(
            _("This image is too large; please scale it down to at most %(max)s megapixels and upload it again.")
            % {"max": max_megapixels()}
        )
    raise GPSInspectionBudgetExceeded(
        _("This animation is too large; please shorten it or scale it down and upload it again.")
    )


def has_gps(image: Image.Image) -> bool:
    """Inspect frames within a cumulative work budget using Pillow's public EXIF API."""
    pixels = 0
    found = False
    for index, frame in enumerate(ImageSequence.Iterator(image), start=1):
        pixels += frame.width * frame.height
        check_budget(index, pixels)
        found = GPS_INFO in frame.getexif() or found
    return found


def has_location(upload: File) -> bool:
    """Tell whether an image names the place it was taken at, in EXIF or XMP and also in embedded pictures.

    The search goes through the bytes of the whole file: a phone stores a second picture for HDR
    behind the photo, and Pillow does not show the metadata of all of them. What cannot be
    searched counts as a place.
    """
    with Image.open(upload) as image:
        if image.format in JPEG_FORMATS:
            check_budget(1, image.width * image.height)
            found = GPS_INFO in image.getexif()
        else:
            found = has_gps(image)
        xmp = image.info.get("xmp") or b""
        is_png = image.format == "PNG"
    upload.seek(0)
    data = upload.read()
    return bool(
        found
        or GPS_ENTRY.search(data)
        or LOCATION.search(data)
        # Some programs write XMP in UTF-16.
        or LOCATION.search(data.replace(b"\0", b""))
        or LOCATION.search((xmp.encode() if isinstance(xmp, str) else xmp).replace(b"\0", b""))
        or (is_png and HIDDEN_PNG_TEXT.search(data))
    )


def sanitize_upload(upload: File) -> File:
    """Return a file without the place it was taken at, or the original if it names none.

    Only the pixels of the main picture, its color profile and its EXIF without GPS are written.
    XMP and a second picture, such as the gain map of an HDR photo, are gone then.
    """
    try:
        if WillowImage.open(upload).format_name == "svg":
            # Fail closed: SVG is active content (stored same-origin XSS) and is
            # not sanitized here, even if an operator adds it to the allowlist.
            raise UploadRefused(_("SVG images are not supported; please save the image as PNG and upload it again."))
        if not has_location(upload):
            return upload
        # Open it again: looking at a second picture leaves its color profile behind.
        with Image.open(upload) as image:
            output = BytesIO()
            _write_without_location(image, output)
        if has_location(File(output)):
            raise _location_stays(image)
        return ContentFile(output.getvalue(), name=upload.name)
    finally:
        upload.seek(0)


def _location_stays(image: Image.Image) -> UploadRefused:
    return UploadRefused(
        _(
            "This image names the place it was taken at, which cannot be removed from this %(format)s file; "
            "please save it as JPEG and upload it again."
        )
        % {"format": image.format}
    )


def _write_without_location(image: Image.Image, output: BytesIO) -> None:
    is_jpeg = image.format in JPEG_FORMATS
    if image.format not in {*JPEG_FORMATS, "PNG", "WEBP", "AVIF", "HEIF"} or (
        not is_jpeg and getattr(image, "n_frames", 1) > 1
    ):
        raise _location_stays(image)
    exif = image.getexif()
    for tag in (GPS_INFO, XMP_IN_EXIF):
        exif.pop(tag, None)
    options: dict[str, Any] = {key: image.info[key] for key in ("icc_profile", "dpi") if key in image.info}
    # Some formats write these along if nobody asks for it.
    for key in ("xmp", "metadata", "comment"):
        image.info.pop(key, None)
    if is_jpeg:
        # The quality of the original. Pillow's "keep" means the same, but refuses MPO.
        options.update(qtables=getattr(image, "quantization", None), subsampling=get_sampling(image))
    elif image.format == "HEIF":
        # The default quality of 50 is visible, and the default preset takes five times as long.
        options.update(quality=90, enc_params={"preset": "ultrafast"})
    image.save(output, format="JPEG" if is_jpeg else image.format, exif=exif.tobytes(), **options)


def explain_refusals(field: WagtailImageField) -> None:
    """Let Wagtail's own checks say what the editor can do."""
    limit = max_megapixels(field.max_image_pixels)
    field.error_messages.update(
        invalid_image=_("This file cannot be read as an image; please save it as JPEG and upload it again."),
        invalid_image_extension=_(
            "This format is not supported; please save the image in one of these and upload it again: %(formats)s."
        )
        % {"formats": field.supported_formats_text},
        invalid_image_known_format=_(
            "This is a %(image_format)s image, but the name of the file ends differently; "
            "please correct the ending and upload it again."
        ),
        file_too_large=_(
            "This file is too big (%(file_size)s); please scale the image down until the file has "
            "at most %(max_filesize)s and upload it again."
        ),
        file_too_large_unknown_size=_(
            "This file is too big; please scale the image down until the file has at most "
            "%(max_filesize)s and upload it again."
        )
        % {"max_filesize": field.max_upload_size_text},
        file_too_many_pixels=_(
            "This image is too large; please scale it down to at most %(max)s megapixels and upload it again."
        )
        % {"max": limit},
    )


def check_before_decoding(field: WagtailImageField) -> None:
    """Refuse images that are too large or damaged before Wagtail decodes them to learn their size."""
    to_python = field.to_python

    def checked(data: Any) -> Any:
        try:
            if data:
                # Wagtail checks both only after it has decoded the image.
                field.check_image_file_size(data)
                _check_size_in_header(data, field.max_image_pixels)
            return to_python(data)
        except GPSInspectionBudgetExceeded as exc:
            raise ValidationError(field.error_messages["file_too_many_pixels"], code="file_too_many_pixels") from exc
        except ValidationError:
            raise
        except Exception as exc:  # A damaged file raises many errors.
            logger.warning("Could not read an uploaded image", exc_info=True)
            raise ValidationError(field.error_messages["invalid_image"], code="invalid_image") from exc

    setattr(field, "to_python", checked)


def _check_size_in_header(upload: File, max_pixels: int | None) -> None:
    try:
        with Image.open(upload) as image:
            pixels = image.width * image.height
    except Image.DecompressionBombError:
        pixels = MAX_INSPECTION_PIXELS + 1
    except UnidentifiedImageError:
        return  # Not an image, or an SVG. Wagtail's checks and the form explain it.
    finally:
        upload.seek(0)
    check_budget(1, pixels, max_pixels)


class GPSImageFormMixin(BaseImageForm):
    """Validate and sanitize before either normal or deferred upload storage.

    Replacing the file of a stored image also queues the renditions that posts need.
    """

    def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        field = self.fields.get("file")
        if isinstance(field, WagtailImageField):
            explain_refusals(field)
            check_before_decoding(field)
            if text := get_state_text(self.instance):
                field.help_text = format_html("{}<br>{}", field.help_text, text) if field.help_text else text
        upload = self.files.get(self.add_prefix("file"))
        name = getattr(upload, "name", None) or ""
        if name.lower().endswith(".heif"):
            # Wagtail knows the format by its other extension only. It still checks the content.
            upload.name = f"{name[:-5]}.heic"

    def save(self: Any, commit: bool = True) -> Any:
        replaces_file = bool(self.instance.pk and "file" in self.changed_data)
        image = super().save(commit=commit)
        if commit and replaces_file:
            # Only now has Wagtail deleted the renditions of the old file.
            queue_replaced_image_renditions(image)
        return image

    def clean(self: Any) -> dict[str, Any]:
        cleaned = super().clean()
        upload = cleaned.get("file")
        if upload and "file" in self.changed_data:
            try:
                sanitized = sanitize_upload(upload)
                if sanitized is not upload:
                    # Wagtail's deferred uploader saves request.FILES, not cleaned_data.
                    # Keep the UploadedFile referenced by request.FILES and its
                    # real disk path intact for Django's storage move operation.
                    upload.seek(0)
                    upload.truncate()
                    upload.write(sanitized.read())
                    upload.flush()
                    upload.size = sanitized.size
                    upload.seek(0)
            except UploadRefused as exc:
                self.add_error("file", ValidationError(str(exc), code="gps_metadata"))
            except Exception:  # A damaged file raises many errors.
                logger.warning("Could not read an uploaded image", exc_info=True)
                message = _("This file cannot be read as an image; please save it as JPEG and upload it again.")
                self.add_error("file", ValidationError(message, code="gps_metadata"))
        return cleaned


def install_upload_gps_form() -> None:
    """Wrap the site's configured image form through Wagtail's public setting."""
    global GPSImageForm
    path = "cast.image_metadata.GPSImageForm"
    if getattr(settings, "WAGTAILIMAGES_IMAGE_FORM_BASE", "") == path:
        return
    GPSImageForm = type("GPSImageForm", (GPSImageFormMixin, get_image_base_form()), {})
    settings.WAGTAILIMAGES_IMAGE_FORM_BASE = path


def allow_heic_uploads() -> None:
    """Accept photos as iPhones store them, unless the site chooses its formats itself.

    Visitors get renditions in ``CAST_IMAGE_FORMATS``, never the HEIC.
    """
    if not hasattr(settings, "WAGTAILIMAGES_EXTENSIONS"):
        settings.WAGTAILIMAGES_EXTENSIONS = [*get_allowed_image_extensions(), "heic", "heif"]


def strip_upload_gps(sender: type, instance: Any, **kwargs: Any) -> None:
    """Sanitize direct model uploads before Django writes them to storage."""
    if kwargs.get("raw") or not instance.file or instance.file._committed:
        return
    upload = instance.file
    content = sanitize_upload(upload)
    if content is upload:
        return
    instance.file = content
    # Wagtail forms compute these before model signals run.
    instance.file_size = content.size
    instance.file_hash = hash_filelike(content)
