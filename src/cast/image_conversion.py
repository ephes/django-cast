"""Order the renditions of images from the conversion service and store them like Wagtail does."""

from __future__ import annotations

from collections.abc import Iterable
from hashlib import sha256
from pathlib import Path
from typing import IO, Any

from django.conf import settings
from django.core.cache import cache
from django.core.files import File
from django.core.files.storage import Storage
from django.db import router, transaction
from django.db.models import QuerySet
from django.utils.translation import gettext
from wagtail.images.models import IMAGE_FORMAT_EXTENSIONS, AbstractImage, AbstractRendition, Filter, Image, Rendition

from .conversion import submit
from .mediahelm import is_configured
from .models.conversion_job import ConversionJob
from .models.image_renditions import create_missing_renditions_for_images, get_used_image_types
from .renditions import browsers_can_show, get_image_format_by_name

# By the extension of the original: what Wagtail creates if a filter names no format.
OUTPUT_FORMATS = {
    ".avif": "avif",
    ".heic": "jpeg",
    ".heif": "jpeg",
    ".jpeg": "jpeg",
    ".jpg": "jpeg",
    ".png": "png",
    ".webp": "webp",
}
# What the service can write, with the setting for the quality and Wagtail's default.
QUALITIES = {
    "avif": ("WAGTAILIMAGES_AVIF_QUALITY", 61),
    "jpeg": ("WAGTAILIMAGES_JPEG_QUALITY", 76),
    "webp": ("WAGTAILIMAGES_WEBP_QUALITY", 80),
}
RENDITIONS_PER_JOB = 50
# Wagtail shows it for every image of the page editor and creates it inside the request. Visitors see it while a
# HEIC has no other size.
ADMIN_THUMBNAIL = "max-165x165"
# How long a page does not ask again for a rendition that it has just ordered.
ORDERED_SECONDS = 60
State = ConversionJob.State


def get_request(filter_spec: str, file_name: str) -> dict[str, Any] | None:
    """Say in the words of the service what a filter of Wagtail does. ``None``: the site has to do it itself.

    That is so for crops, for PNG and GIF, and for everything that this function does not know.
    """
    extension = Path(file_name).suffix.lower()
    if extension not in OUTPUT_FORMATS:
        return None
    original_format = "heic" if extension == ".heif" else get_image_format_by_name(file_name) or extension[1:]
    conversions = getattr(settings, "WAGTAILIMAGES_FORMAT_CONVERSIONS", {})
    output_format = conversions.get(original_format, OUTPUT_FORMATS[extension])
    size: dict[str, Any] = {}
    use_srgb = False
    qualities: dict[str, Any] = {}
    for operation in filter_spec.split("|"):
        name, _, value = operation.partition("-")
        if name == "width" and value.isdecimal() and not size:
            size["width"] = int(value)
        elif name == "max" and not size and all(edge.isdecimal() for edge in value.split("x")) and "x" in value:
            size["max"] = [int(edge) for edge in value.split("x")]
        elif name == "format":
            output_format = value
        elif operation == "srgb":
            use_srgb = True
        elif name.endswith("quality") and value.isdecimal():
            qualities[name.removesuffix("quality")] = int(value)
        elif operation != "original":
            return None
    if output_format not in QUALITIES:
        return None
    quality = qualities.get(output_format, getattr(settings, *QUALITIES[output_format]))
    if quality not in range(1, 101):
        return None
    return {**size, "format": output_format, "quality": quality, **({"srgb": True} if use_srgb else {})}


def order_renditions(
    image: AbstractImage, filter_specs: Iterable[str], *, is_for_page: bool = False, again: bool = False
) -> set[str]:
    """Order missing renditions in one job, with the thumbnail of the CMS. Return the filters that the site has to
    apply itself.

    Without the service those are all. What was ordered already is not ordered twice, and what the service could
    not convert is only ordered ``again`` if somebody asks for it. This talks to the database only.
    """
    specs = set(filter_specs)
    if not is_configured() or not isinstance(image, Image) or image.pk is None:
        return specs
    requests = {spec: request for spec in sorted(specs) if (request := get_request(spec, image.file.name))}
    using = image._state.db or router.db_for_write(Image, instance=image)
    with transaction.atomic(using=using):
        # Two requests for the same image take turns. This does not write, so page caches do not notice.
        Image.objects.using(using).select_for_update().filter(pk=image.pk).first()
        jobs = _jobs_of(image, using)
        if again:
            failed = jobs.filter(state=State.FAILED)
            failed.filter(size=None).delete()
            # The service still has a copy of these. Nobody wants the job without its source, so the next look deletes it.
            failed.update(source_name="")
        known: set[str] = set()
        for job in jobs:
            known.update(job.filter_specs)
        if is_for_page and known & requests.keys():
            jobs.filter(is_for_page=False).update(is_for_page=True)
        missing = [spec for spec in requests if spec not in known]
        if missing and ADMIN_THUMBNAIL not in known | requests.keys():
            thumbnail = get_request(ADMIN_THUMBNAIL, image.file.name)
            if thumbnail and not image.renditions.using(using).filter(filter_spec=ADMIN_THUMBNAIL).exists():
                requests[ADMIN_THUMBNAIL] = thumbnail
                missing.append(ADMIN_THUMBNAIL)
        for start in range(0, len(missing), RENDITIONS_PER_JOB):
            ordered = missing[start : start + RENDITIONS_PER_JOB]
            job = ConversionJob(
                kind=ConversionJob.Kind.IMAGE,
                object_id=image.pk,
                source_name=image.file.name,
                source_hash=image.file_hash,
                request={"renditions": [requests[spec] for spec in ordered]},
                filter_specs=ordered,
                is_for_page=is_for_page,
            )
            submit(job, using=using)
    return specs - requests.keys()


def _jobs_of(image: Image, using: str) -> QuerySet[ConversionJob]:
    # Wagtail stores the hash of some images only when it looks for duplicates.
    return ConversionJob.objects.using(using).filter(
        kind=ConversionJob.Kind.IMAGE,
        object_id=image.pk,
        source_name=image.file.name,
        source_hash__in={image.file_hash, ""},
    )


def is_left_to_service(image: AbstractImage, filter_spec: str) -> bool:
    """Whether the site never creates this rendition itself."""
    return is_configured() and isinstance(image, Image) and get_request(filter_spec, image.file.name) is not None


def get_or_order_rendition(image: AbstractImage, filter_spec: str) -> AbstractRendition | None:
    """Return a stored rendition for a page, or order it."""
    try:
        rendition = image.find_existing_rendition(Filter(filter_spec))
    except Rendition.DoesNotExist:
        rendition = None
    if rendition is not None and rendition.file:
        return rendition
    digest = sha256(f"{image.file.name}:{filter_spec}".encode()).hexdigest()
    # Many visitors may come until it is there.
    if cache.add(f"cast:rendition-ordered:{image.pk}:{digest}", True, ORDERED_SECONDS):
        order_renditions(image, [filter_spec], is_for_page=True)
    return None


def get_job(image: AbstractImage) -> ConversionJob | None:
    """What tells editors the state of an image: a failure first, else the job that began first."""
    if not is_configured() or not isinstance(image, Image) or image.pk is None:
        return None
    jobs = _jobs_of(image, image._state.db).exclude(state=State.DONE).order_by("pk")
    return min(jobs, key=lambda job: job.state != State.FAILED, default=None)


def is_waiting(image: AbstractImage) -> bool:
    job = get_job(image)
    return job is not None and job.state in ConversionJob.PENDING


def has_failed(image: AbstractImage) -> bool:
    job = get_job(image)
    return job is not None and job.state == State.FAILED


def get_state_text(image: AbstractImage) -> str:
    """Tell editors on the page of an image what they have to know about its sizes."""
    job = get_job(image)
    if job is None:
        return ""
    if job.state == State.FAILED:
        return gettext("The sizes for visitors could not be created.") + f" {job.error_text}"
    if browsers_can_show(image.file.name):
        return gettext("The sizes for visitors are still being created. Until then they see the uploaded image.")
    return gettext("The sizes for visitors are still being created. Until then they see a preview or a gray area.")


# What cast.conversion calls for every job of an image.


def is_wanted(job: ConversionJob) -> bool:
    return _get_image(job) is not None


def _get_image(job: ConversionJob) -> Image | None:
    image = Image.objects.using(job.database).filter(pk=job.object_id, file=job.source_name).first()
    return image if image is not None and job.source_hash in {image.file_hash, ""} else None


def get_storage() -> Storage:
    return Image._meta.get_field("file").storage


def show_state(job: ConversionJob) -> None:
    """The job itself is what editors see."""


def store(job: ConversionJob, outputs: list[dict[str, Any]], files: list[IO[bytes]]) -> None:
    image = _get_image(job)
    if image is None:
        return
    stem = Path(image.file.name).stem
    results = {}
    for spec, request, file in zip(job.filter_specs, job.request["renditions"], files, strict=True):
        # The name that Wagtail would give it.
        results[spec] = File(file, name=f"{stem}.{spec.replace('|', '.')}{IMAGE_FORMAT_EXTENSIONS[request['format']]}")
    # Only pages of visitors are cached. What nothing but a draft needs must not empty the cache.
    is_public = ConversionJob.objects.using(job.database).filter(pk=job.pk, is_for_page=True).exists() or bool(
        get_used_image_types(image)
    )
    create_missing_renditions_for_images(
        {image.pk: set(results)}, using=job.database, inventoried=image, touch_image=is_public, results=results
    )


def clean_up(job: ConversionJob) -> None:
    """Notes about images that somebody has replaced or deleted since then are of no use."""
    images = Image.objects.using(job.database)
    failed = ConversionJob.objects.using(job.database).filter(
        kind=ConversionJob.Kind.IMAGE, state=State.FAILED, size=None
    )
    failed.exclude(object_id__in=images.values("pk")).delete()
    failed.filter(object_id=job.object_id).exclude(source_name__in=images.values("file")).delete()
