from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from django.db import router, transaction

if TYPE_CHECKING:
    from wagtail.fields import StreamField

    from cast.models.pages import Post

TypeToIdSet = dict[str, set[int]]


def sync_media_ids(from_database: TypeToIdSet, from_body: TypeToIdSet) -> tuple[TypeToIdSet, TypeToIdSet]:
    """Return media relationship ids to add and remove."""
    to_add: TypeToIdSet = {}
    to_remove: TypeToIdSet = {}
    all_media_types = set(from_database).union(from_body)
    for media_type in all_media_types:
        in_database_ids = from_database.get(media_type, set())
        in_body_ids = from_body.get(media_type, set())
        ids_to_add = in_body_ids - in_database_ids
        if ids_to_add:
            to_add[media_type] = ids_to_add
        ids_to_remove = in_database_ids - in_body_ids
        if ids_to_remove:
            to_remove[media_type] = ids_to_remove
    return to_add, to_remove


def media_ids_from_body(post: Post, body: StreamField, *, using: str | None = None) -> TypeToIdSet:
    """Extract built-in media ids from a Post StreamField value."""
    from wagtail.images.models import Image

    from cast.blocks import gallery_item_parts

    using = using or router.db_for_write(type(post), instance=post)
    # Serializing a lazy StreamValue keeps chooser IDs without resolving them
    # through Wagtail's default-database chooser managers.
    if hasattr(body, "get_prep_value"):
        blocks = [
            SimpleNamespace(block_type=block["type"], value=block["value"])
            for content in body.get_prep_value()
            for block in content["value"]
        ]
    else:
        blocks = [block for content_block in body for block in content_block.value]
    from_body: TypeToIdSet = {}
    gallery_image_ids: set[int] = set()
    for block in blocks:
        if block.block_type == "gallery":
            for item in block.value.get("gallery", []):
                image, _caption = gallery_item_parts(item)
                if isinstance(image, Image):
                    gallery_image_ids.add(image.pk)
                elif isinstance(image, int):
                    gallery_image_ids.add(image)
            continue
        if block.block_type not in post.media_model_lookup or block.value is None:
            continue
        if hasattr(block.value, "id"):
            from_body.setdefault(block.block_type, set()).add(block.value.id)
        elif isinstance(block.value, int):
            media_model_class = post.media_model_lookup[block.block_type]
            if media_model_class._default_manager.using(using).filter(pk=block.value).exists():
                from_body.setdefault(block.block_type, set()).add(block.value)
        else:
            raise ValueError(f"media model {block.value} is not an instance of int or a model")
    if existing_ids := set(Image.objects.using(using).filter(pk__in=gallery_image_ids).values_list("pk", flat=True)):
        from_body["gallery"] = existing_ids
    return from_body


def synchronize_post_media(post: Post) -> None:
    """Synchronize built-in StreamField media into the Post relationships."""
    from cast.models.pages import Post

    using = router.db_for_write(type(post), instance=post)
    with transaction.atomic(using=using):
        # Publication updates the Post row too. Read its body only after taking
        # the same row lock, so a delayed publication callback cannot restore an
        # older media generation. Do not overwrite request-local draft state.
        # Lookups stay on the caller's concrete class so subclass overrides apply.
        current = Post.objects.using(using).select_for_update().get(pk=post.pk)
        from_body = media_ids_from_body(post, current.body, using=using)
        media_attr_lookup = post.media_attr_lookup
        from_database = {
            kind: set(manager.using(using).values_list("pk", flat=True)) for kind, manager in media_attr_lookup.items()
        }
        to_add, to_remove = sync_media_ids(from_database, from_body)
        for media_type, ids in to_add.items():
            media_attr_lookup[media_type].add(*ids)
        for media_type, ids in to_remove.items():
            media_attr_lookup[media_type].remove(*ids)


def prepare_post_media(
    post: Post,
    *,
    sync_media: bool = True,
    create_renditions: bool = True,
) -> None:
    """Run the explicit synchronous media preparation required for a Post."""
    if sync_media:
        synchronize_post_media(post)
    if create_renditions:
        from cast.models.image_renditions import create_missing_renditions_for_posts

        create_missing_renditions_for_posts(iter([post]))


def prepare_published_post_media(sender: Any, instance: Any, **kwargs: Any) -> None:
    """Prepare Post media after any Wagtail publication path."""
    from cast.models.pages import Post

    if isinstance(instance, Post) and instance.live:
        from cast.rendition_tasks import queue_post_renditions

        prepare_post_media(instance, create_renditions=False)
        # Publishing holds a transaction, and scaling images takes seconds.
        queue_post_renditions(instance)
