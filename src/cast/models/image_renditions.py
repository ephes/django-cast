import logging
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import nullcontext, suppress
from functools import partial
from pathlib import Path
from sqlite3 import SQLITE_CONSTRAINT_UNIQUE
from threading import Lock
from typing import TYPE_CHECKING, TypeAlias, cast
from uuid import uuid4

from django.core.files import File
from django.core.files.storage import Storage
from django.db import IntegrityError, connections, router, transaction
from django.db.models import FileField, Q
from wagtail.images.models import AbstractRendition, Filter, Image, Rendition

from ..file_replacement import claim_row_write
from ..parallel import run_parallel
from ..renditions import ImageType, RenditionFilters, get_srgb_counterpart_filter_spec, shared_original

logger = logging.getLogger(__name__)

# Scaling a photo of a phone takes some hundred megabytes. Without a worker it happens in the web process, where
# several uploads at the same time would add up until the server kills it.
one_image_at_a_time = Lock()

ImageIdSet = set[int]
RenditionStringsByImageId = dict[int, set[str]]
ObsoleteAndMissing = tuple[ImageIdSet, RenditionStringsByImageId]
ImagesWithType: TypeAlias = Iterable[tuple[ImageType, Image]]

if TYPE_CHECKING:
    from cast.models import Post


class ImageReplacedError(RuntimeError):
    """The file of an image was replaced while its renditions were generated."""


class RenditionCacheInvalidationError(RuntimeError):
    """The writer committed, but this image still needs cache invalidation."""


def _purge_committed_rendition(rendition: AbstractRendition, *, strict: bool) -> None:
    try:
        rendition.purge_from_cache()
    except Exception as error:
        message = (
            f"Rendition repair committed on {rendition._state.db}; cache purge pending for image "
            f"{rendition.image_id} (rendition {rendition.pk}, file {rendition.file.name}). "
            "Retry purge_from_cache() for all renditions of this image on that database."
        )
        if strict:
            raise RenditionCacheInvalidationError(message) from error
        # Embedded callers (publication, galleries) already committed their own
        # work; do not fail them or stop later commit callbacks on this connection.
        logger.error(message, exc_info=True)


def get_gallery_thumbnail_srgb_counterpart_filterstrings(image: Image) -> Iterator[tuple[int, str]]:
    """Return sRGB-policy counterpart filter strings for a gallery image's thumbnail slot."""
    rendition_filters = RenditionFilters.from_wagtail_image_with_type(image, "gallery")
    if len(rendition_filters.slots) < 2:
        return
    thumbnail_slot = rendition_filters.slots[1]
    for filters_for_format in rendition_filters.filters[thumbnail_slot].values():
        for rendition_filter in filters_for_format:
            filter_spec = rendition_filter.get_wagtail_filter_str(rendition_filters.original_format)
            counterpart = get_srgb_counterpart_filter_spec(filter_spec)
            assert counterpart is not None
            yield image.pk, counterpart


def get_all_filterstrings(images_with_type: ImagesWithType) -> Iterator[tuple[int, str]]:
    """
    For an iterator of images with types, return an iterator of all image ids and filter strings that
    are required for the images.
    """
    for image_type, image in images_with_type:
        rendition_filters = RenditionFilters.from_wagtail_image_with_type(image, image_type)
        filter_strings_to_fetch = rendition_filters.filter_strings
        for filter_string in filter_strings_to_fetch:
            yield image.pk, filter_string


def get_obsolete_and_missing_rendition_strings(
    images_with_type: ImagesWithType,
    *,
    using: str | None = None,
    check_files: bool = False,
    rendition_model: type[AbstractRendition] = Rendition,
) -> ObsoleteAndMissing:
    """
    Get all obsolete and missing rendition strings from a queryset of posts.

    By default only database rows are compared, which keeps publication and
    gallery paths free of per-rendition storage requests. A row that names no
    file counts as missing, because pages cannot show it. With
    ``check_files=True`` (``sync_renditions``) a required row whose stored file
    is absent also counts as missing. Keys and file names come from the same
    row read. If ``using`` is explicit, all database-bound images must come
    from that alias.
    """
    images_with_type = list(images_with_type)
    aliases = {image._state.db for _, image in images_with_type if hasattr(image, "_state")}
    if using is None:
        if len(aliases) > 1:
            raise ValueError("Rendition inventory requires images from one database.")
        using = next(iter(aliases), None)
    elif aliases - {None, using}:
        raise ValueError(f"Rendition inventory requires images from database {using!r}.")
    required_renditions: set[tuple[int, str]] = set()
    srgb_counterpart_renditions: set[tuple[int, str]] = set()
    for image_type, image in images_with_type:
        required_renditions.update(get_all_filterstrings([(image_type, image)]))
        if image_type == "gallery":
            srgb_counterpart_renditions.update(get_gallery_thumbnail_srgb_counterpart_filterstrings(image))
    all_image_ids = {image_id for image_id, filter_string in required_renditions}
    renditions = rendition_model.objects if using is None else rendition_model.objects.using(using)
    renditions_queryset = renditions.filter(image__in=all_image_ids)
    # Only retire known gallery thumbnail counterparts whose specs are no
    # longer required. Other Wagtail specs do not encode cast ownership.
    obsolete_specs = srgb_counterpart_renditions - required_renditions
    columns = ["pk", "image_id", "filter_spec", "file"]
    storage = None
    if check_files:
        specs_by_image: dict[int, set[str]] = defaultdict(set)
        for image_id, spec in required_renditions | obsolete_specs:
            specs_by_image[image_id].add(spec)
        # Images with the same policy can share a clause without admitting
        # a spec that only belongs to another image.
        images_by_specs: dict[frozenset[str], list[int]] = defaultdict(list)
        for image_id, specs in specs_by_image.items():
            images_by_specs[frozenset(specs)].append(image_id)
        scope = Q(pk__in=[])
        for shared_specs, image_ids in images_by_specs.items():
            scope |= Q(image_id__in=image_ids, filter_spec__in=shared_specs)
        renditions_queryset = renditions_queryset.filter(scope)
        storage = cast(FileField, rendition_model._meta.get_field("file")).storage

    existing_renditions: set[tuple[int, str]] = set()
    obsolete_rendition_pks: set[int] = set()
    missing_files: set[tuple[int, str]] = set()
    file_exists: dict[str, bool] = {}
    for pk, image_id, filter_spec, name in renditions_queryset.values_list(*columns):
        key = (image_id, filter_spec)
        if key in required_renditions:
            existing_renditions.add(key)
            if name and storage is not None and name not in file_exists:
                file_exists[name] = storage.exists(name)
            # A missing file on any focal-point row triggers repair of the spec.
            if not name or not file_exists.get(name, True):
                missing_files.add(key)
        elif key in obsolete_specs:
            obsolete_rendition_pks.add(pk)
    # build missing renditions aggregated by image id
    missing_renditions = (required_renditions - existing_renditions) | missing_files
    missing_renditions_by_image_id: dict[int, set[str]] = {}  # why mypy?
    for image_id, filter_spec in missing_renditions:
        missing_renditions_by_image_id.setdefault(image_id, set()).add(filter_spec)
    return obsolete_rendition_pks, missing_renditions_by_image_id


def get_all_images_from_posts(posts: Iterator["Post"]) -> ImagesWithType:
    """
    Get all images from a queryset of posts.
    """
    for post in posts:
        yield from post.get_all_images()


def repair_missing_rendition_files(
    image: Image,
    filter_specs: Iterable[str],
    *,
    written: list[tuple[Storage, str]] | None = None,
    strict_cache_invalidation: bool = False,
    results: Mapping[str, File] | None = None,
) -> set[str]:
    """Repair broken files without scheduling deletion of a reused storage key.

    The caller owns the transaction. Preserve existing rows and usable policy
    counterparts; Wagtail's public generation and cache APIs handle the file.
    Return the filter specs that already have a row, so callers do not generate
    them again, and append each proven owned file to ``written``. Cache purges
    run only after commit on the writer alias; rollback discards them. A purge
    failure is logged with committed recovery IDs; with
    ``strict_cache_invalidation`` it raises RenditionCacheInvalidationError
    instead, which also stops later commit callbacks on that connection.
    """
    present: set[str] = set()
    using = image._state.db or router.db_for_write(Image, instance=image)
    for rendition in image.renditions.using(using).select_for_update().filter(filter_spec__in=filter_specs):
        present.add(rendition.filter_spec)
        if not rendition.file.name or not rendition.file.storage.exists(rendition.file.name):
            attempt: list[tuple[Storage, str]] = []
            try:
                with transaction.atomic(using=using):
                    _save_rendition_file(image, rendition, Filter(rendition.filter_spec), attempt, results)
                    rendition.save(using=using, update_fields=["file"])
            except BaseException:
                if written is None:
                    discard_unreferenced_rendition_files(attempt, using=using)
                raise
            finally:
                if written is not None:
                    written.extend(attempt)
            transaction.on_commit(
                partial(_purge_committed_rendition, rendition, strict=strict_cache_invalidation),
                using=rendition._state.db,
            )
    return present


def _save_rendition_file(
    image: Image,
    rendition: AbstractRendition,
    filter: Filter,
    written: list[tuple[Storage, str]],
    results: Mapping[str, File] | None = None,
) -> None:
    """Save under a fresh key; only an exact acknowledged name proves ownership.

    ``results`` has the finished files by filter if the conversion service has made them.
    """
    with nullcontext(results[filter.spec]) if results else image.generate_rendition_file(filter) as generated:
        generated_name = Path(generated.name or "")
        filename = f"{generated_name.stem[:30]}-{uuid4().hex}{generated_name.suffix}"
        expected = rendition.file.field.generate_filename(rendition, filename)
        if rendition.file.storage.exists(expected):
            raise FileExistsError(f"Rendition destination already exists: {expected}")
        rendition.file.save(filename, generated, save=False)
        name = rendition.file.name
        if name == expected:
            written.append((rendition.file.storage, name))
        else:
            logger.warning("Retained rendition file %s: storage changed the name; ownership is uncertain", name)
    if not rendition.file.storage.exists(name):
        raise OSError("Required rendition file was not saved.")


RENDITION_KEY_FIELDS = ("image", "filter_spec", "focal_point_key")


def _is_rendition_key_conflict(error: IntegrityError, rendition: AbstractRendition, using: str) -> bool:
    connection = connections[using]
    table = rendition._meta.db_table
    columns = [rendition._meta.get_field(field).column for field in RENDITION_KEY_FIELDS]
    cause = error.__cause__
    if connection.vendor == "sqlite":
        key = ", ".join(f"{table}.{column}" for column in columns)
        return (
            getattr(cause, "sqlite_errorcode", None) == SQLITE_CONSTRAINT_UNIQUE
            and str(cause) == f"UNIQUE constraint failed: {key}"
        )
    if connection.vendor == "postgresql":
        diagnostic = getattr(cause, "diag", None)
        if diagnostic is None or diagnostic.sqlstate != "23505" or diagnostic.table_name != table:
            return False
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, table)
        constraint = constraints.get(diagnostic.constraint_name)
        return bool(constraint and constraint["unique"] and set(constraint["columns"]) == set(columns))
    return False


def _generate_rendition(
    image: Image, filter: Filter, written: list[tuple[Storage, str]], results: Mapping[str, File] | None = None
) -> AbstractRendition:
    """Scale and store one rendition. Its row is not saved yet, so this needs no transaction."""
    rendition = image.get_rendition_model()(
        image=image, filter_spec=filter.spec, focal_point_key=filter.get_cache_key(image)
    )
    _save_rendition_file(image, rendition, filter, written, results)
    return rendition


def _insert_rendition(
    image: Image, rendition: AbstractRendition, written: list[tuple[Storage, str]]
) -> AbstractRendition:
    """Save the row of a generated rendition, or reuse the usable one a concurrent writer inserted first."""
    using = image._state.db or router.db_for_write(Image, instance=image)
    try:
        with transaction.atomic(using=using):
            rendition.save(using=using, force_insert=True)
    except IntegrityError as error:
        if not _is_rendition_key_conflict(error, rendition, using):
            raise
        winner = (
            image.renditions.using(using)
            .filter(filter_spec=rendition.filter_spec, focal_point_key=rendition.focal_point_key)
            .first()
        )
        if winner is None or not winner.file.name or not winner.file.storage.exists(winner.file.name):
            raise
        own = [receipt for receipt in written if receipt[1] == rendition.file.name]
        discard_unreferenced_rendition_files(own, using=using)
        for receipt in own:
            written.remove(receipt)
        return winner
    return rendition


def create_rendition_with_receipt(
    image: Image, filter: Filter, written: list[tuple[Storage, str]]
) -> AbstractRendition:
    """Use Wagtail's generator and reuse a usable concurrent insert winner."""
    using = image._state.db or router.db_for_write(Image, instance=image)
    existing = (
        image.renditions.using(using)
        .filter(filter_spec=filter.spec, focal_point_key=filter.get_cache_key(image))
        .first()
    )
    if existing is not None:
        return existing
    return _insert_rendition(image, _generate_rendition(image, filter, written), written)


def _generate_absent_renditions(
    image: Image,
    filter_specs: Iterable[str],
    written: list[tuple[Storage, str]],
    *,
    using: str,
    results: Mapping[str, File] | None = None,
) -> list[AbstractRendition]:
    """Generate the renditions that have no row yet, without a transaction of its own."""
    clean_filter = getattr(image, "clean_filter_for_svg", lambda value: value)
    # Several specs of an SVG share one cleaned filter.
    filters = {cleaned.spec: cleaned for cleaned in (clean_filter(Filter(spec)) for spec in filter_specs)}
    stored = set(image.renditions.using(using).filter(filter_spec__in=filters).values_list("filter_spec", flat=True))
    absent = [filters[spec] for spec in filters.keys() - stored]
    if results is not None:
        # Finished files of the conversion service are only stored.
        return run_parallel(lambda filter: _generate_rendition(image, filter, written, results), absent)
    with one_image_at_a_time, shared_original(image):
        return [_generate_rendition(image, filter, written) for filter in absent]


def create_missing_renditions_for_images(
    missing_renditions: RenditionStringsByImageId,
    *,
    using: str | None = None,
    strict_cache_invalidation: bool = False,
    inventoried: Image | None = None,
    touch_image: bool = True,
    results: Mapping[str, File] | None = None,
) -> None:
    """Create required renditions on the source database without shared cache collisions.

    If the site uses the conversion service, this only orders them there, except for what the service
    cannot do. It calls this function again with the ``results``, the finished files by filter.

    Scaling and uploading take seconds per image, so they happen before the
    transaction: SQLite lets nobody else write while one is open.

    ``inventoried`` is the image instance the missing renditions were computed from.
    If its file was replaced since then, the new renditions are discarded, because
    the replacement queues its own. That check locks the image row until the
    transaction ends. ``touch_image`` then writes the image row, so that page caches
    notice; renditions that only a draft needs leave them alone.
    """
    from ..image_conversion import order_renditions

    using = using or router.db_for_write(Image)
    images = Image.objects.using(using)
    for image_id, filter_specs in missing_renditions.items():
        image = images.get(id=image_id)
        if results is None:
            filter_specs = order_renditions(image, filter_specs)
            if not filter_specs:
                continue
        written: list[tuple[Storage, str]] = []
        try:
            generated = _generate_absent_renditions(image, filter_specs, written, using=using, results=results)
            with transaction.atomic(using=using), shared_original(image):
                repair_missing_rendition_files(
                    image,
                    filter_specs,
                    written=written,
                    strict_cache_invalidation=strict_cache_invalidation,
                    results=results,
                )
                # Save explicitly on the source alias; bulk creation and the
                # shared cache can lose the source database identity.
                for rendition in generated:
                    _insert_rendition(image, rendition, written)
                if inventoried is not None:
                    _require_current_file(inventoried, using=using)
                    # Pages that show the image change now. Page caches that watch the
                    # database ignore new renditions, because pages create some themselves.
                    if touch_image:
                        claim_row_write(Image, image_id, using=using)
        except RenditionCacheInvalidationError:
            raise
        except ImageReplacedError:
            discard_unreferenced_rendition_files(written, using=using)
            logger.info("Dropped the renditions of image %s because its file was replaced meanwhile.", image_id)
        except BaseException:
            discard_unreferenced_rendition_files(written, using=using)
            raise


def _require_current_file(image: Image, *, using: str) -> None:
    """Lock the image row and check that it still has the file of the given instance."""
    no_key = connections[using].features.has_select_for_no_key_update
    current = Image.objects.using(using).select_for_update(no_key=no_key).filter(pk=image.pk)
    if current.values_list("file", "file_hash").first() != (image.file.name, image.file_hash):
        raise ImageReplacedError


def discard_unreferenced_rendition_files(written: Iterable[tuple[Storage, str]], *, using: str) -> None:
    """Remove files written by a rolled-back attempt that no committed row references."""
    # Best effort: never replace the caller's original failure.
    for storage, name in written:
        try:
            if Rendition.objects.using(using).filter(file=name).exists():
                continue
            storage.delete(name)
        except Exception:
            with suppress(Exception):
                logger.warning("Could not remove orphaned rendition file %s", name, exc_info=True)


def group_images_by_database(images_with_type: ImagesWithType) -> dict[str, list[tuple[ImageType, Image]]]:
    grouped: dict[str, list[tuple[ImageType, Image]]] = defaultdict(list)
    for image_type, image in images_with_type:
        using = image._state.db or router.db_for_write(Image, instance=image)
        grouped[using].append((image_type, image))
    return grouped


def create_missing_renditions_for_posts(posts: Iterable["Post"]) -> None:
    """Create required renditions, grouping source instances by database."""
    for using, images in group_images_by_database(get_all_images_from_posts(iter(posts))).items():
        _, missing = get_obsolete_and_missing_rendition_strings(images, using=using)
        create_missing_renditions_for_images(missing, using=using)


def get_used_image_types(image: Image) -> list[ImageType]:
    """Return how published posts use this image. An image that only a draft shows has no use."""
    from cast.models import Post

    using = image._state.db
    posts = Post.objects.using(using)
    usages: dict[ImageType, bool] = {
        "regular": posts.filter(images=image.pk).exists(),
        "gallery": posts.filter(gallery_images=image.pk).exists(),
    }
    return [image_type for image_type, used in usages.items() if used]


def get_missing_renditions_for_used_image(image: Image) -> RenditionStringsByImageId:
    """Return the renditions that posts need of this image but that do not exist yet."""
    _, missing = get_obsolete_and_missing_rendition_strings(
        [(image_type, image) for image_type in get_used_image_types(image)], using=image._state.db
    )
    return missing
