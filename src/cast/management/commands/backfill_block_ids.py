"""Give nested ``Post.body`` blocks that were stored without an id a UUID."""

import json
from argparse import ArgumentParser
from collections import Counter, defaultdict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from django.core.management.base import BaseCommand, CommandError
from django.db import connections, router, transaction
from wagtail.blocks import Block, ChooserBlock, ListBlock, StreamBlock, StructBlock
from wagtail.models import ReferenceIndex, Revision

from ...blocks import GalleryItemBlock
from ...content.identities import unique_identities
from ...content.sections import section_value
from ...feeds import rotate_feed_cache_generation
from ...models import Post
from ...post_body_blocks import POST_BODY_SECTIONS
from ._selectors import positive_id


def _known_item_wrappers(block: ListBlock) -> bool:
    # Item wrappers without an id are recognized only below the galleries, which the
    # editor API wrote that way. Elsewhere such a dict may be a legacy plain value, for
    # example of a struct with fields named "type" and "value", which an id would turn
    # into a wrapper and so change how Wagtail reads it.
    return isinstance(block.child_block, (GalleryItemBlock, ChooserBlock))


def _is_entry(entry: Any, *, stream: bool, known_wrappers: bool = False) -> bool:
    """Whether ``entry`` is a stream child, or a list item in Wagtail's block format."""
    if not isinstance(entry, dict):
        return False
    if stream:
        return "type" in entry
    # Wagtail reads a list item as a wrapper when it has an "id" key, whatever its value.
    return entry.get("type") == "item" and "value" in entry and ("id" in entry or known_wrappers)


def _strip_entry(entry: dict[str, Any], child: Block | None) -> dict[str, Any]:
    stripped = {key: item for key, item in entry.items() if key != "id"}
    if child is not None and "value" in entry:
        stripped["value"] = _strip(child, entry["value"])
    return stripped


def _strip(block: Block, value: Any) -> Any:
    """Return ``value`` without the ids of its stream children and list items; content ids stay."""
    if isinstance(block, StreamBlock) and isinstance(value, list):
        return [
            _strip_entry(entry, block.child_blocks.get(entry["type"])) if _is_entry(entry, stream=True) else entry
            for entry in value
        ]
    if isinstance(block, ListBlock) and isinstance(value, list):
        known = _known_item_wrappers(block)
        return [
            _strip_entry(item, block.child_block) if _is_entry(item, stream=False, known_wrappers=known) else item
            for item in value
        ]
    if isinstance(block, StructBlock) and isinstance(value, dict):
        return {
            name: _strip(block.child_blocks[name], item) if name in block.child_blocks else item
            for name, item in value.items()
        }
    return value


def _gallery_items(block: dict[str, Any]) -> list[Any]:
    value = block.get("value")
    items = value.get("gallery") if isinstance(value, dict) else None
    return items if isinstance(items, list) else []


def _sections(body: list[Any]) -> list[dict[str, Any]]:
    # Wagtail skips stray top-level values; section lookup expects dicts.
    return [entry for entry in body if isinstance(entry, dict)]


def _editor_binds_new_ids(page_raw: list[Any], page_filled: list[Any], latest: list[Any]) -> bool:
    """Whether the editor API can bind every id the page gains back to the latest revision.

    It reads the first section of each type and exposes a block id only when it is
    unique in that section, and a gallery item id only when the gallery id is exposed
    and the item id is unique in its gallery. PATCH resolves both against the same
    section and gallery of the latest revision.
    """
    page_raw, page_filled, latest = _sections(page_raw), _sections(page_filled), _sections(latest)
    for section_type in POST_BODY_SECTIONS:
        raw_section = section_value(page_raw, section_type)
        page_section = section_value(page_filled, section_type)
        latest_section = section_value(latest, section_type)
        page_ids, latest_ids = unique_identities(page_section), unique_identities(latest_section)
        for raw_block, block in zip(raw_section, page_section, strict=True):
            if not (isinstance(block, dict) and block.get("id")):
                continue
            # An id the editor cannot index (invalid or repeated) is not exposed, so it is never sent back.
            exposed = page_ids.get(block["id"]) is not None
            match = latest_ids.get(block["id"])
            if not raw_block.get("id") and (
                not exposed or match is None or latest_section[match].get("type") != block["type"]
            ):
                return False
            if block["type"] != "gallery" or not exposed or match is None:
                continue
            page_items, latest_items = _gallery_items(block), _gallery_items(latest_section[match])
            page_item_ids, latest_item_ids = unique_identities(page_items), unique_identities(latest_items)
            for raw_item, item in zip(_gallery_items(raw_block), page_items, strict=True):
                if (
                    isinstance(item, dict)
                    and item.get("id")
                    and not raw_item.get("id")
                    and (page_item_ids.get(item["id"]) is None or latest_item_ids.get(item["id"]) is None)
                ):
                    return False
    return True


def _new_gallery_ids_unique(raw: list[Any], filled: list[Any]) -> bool:
    """Whether every gallery id the body gains is the only gallery with that id across all sections.

    The themes render the galleries of all sections on one page and name each modal
    after its gallery id, so a repeated id lets a thumbnail open another gallery.
    """

    def galleries(body: list[Any]) -> list[dict[str, Any]]:
        # Only sections the body still defines are rendered, and filled.
        return [
            block
            for section in _sections(body)
            if section.get("type") in POST_BODY_SECTIONS and isinstance(section.get("value"), list)
            for block in section["value"]
            if isinstance(block, dict) and block.get("type") == "gallery"
        ]

    filled_galleries = galleries(filled)
    # Every stored id counts: some themes use block.id as the modal id without checking it.
    counts = Counter(block["id"] for block in filled_galleries)
    return all(
        counts[block["id"]] == 1
        for raw_block, block in zip(galleries(raw), filled_galleries, strict=True)
        if not raw_block.get("id")
    )


class _Filler:
    """Fill missing ids in raw StreamField data in place, counting the ids it adds.

    References are other stored versions of the same body, in order of preference.
    Each pairs an entry with its entry of the same id and type, or else of equal
    content. A missing id is taken from the first partner that has one, so the page
    and its revisions name the same blocks alike; otherwise it is a new UUID.
    """

    def __init__(self) -> None:
        self.added = 0

    def value(self, block: Block, value: Any, references: list[Any]) -> None:
        if isinstance(block, StreamBlock):
            self.entries(value, references, lambda entry: block.child_blocks.get(entry["type"]), stream=True)
        elif isinstance(block, ListBlock):
            known = _known_item_wrappers(block)
            self.entries(value, references, lambda entry: block.child_block, stream=False, known_wrappers=known)
        elif isinstance(block, StructBlock) and isinstance(value, dict):
            for name, child in block.child_blocks.items():
                if name in value:
                    self.value(child, value[name], [ref.get(name) for ref in references if isinstance(ref, dict)])

    def entries(
        self,
        entries: Any,
        references: list[Any],
        child_of: Callable[[dict[str, Any]], Block | None],
        *,
        stream: bool,
        known_wrappers: bool = False,
    ) -> None:
        if not isinstance(entries, list):
            return

        def is_entry(entry: Any) -> bool:
            return _is_entry(entry, stream=stream, known_wrappers=known_wrappers)

        targets = [entry for entry in entries if is_entry(entry)]
        pairings = [
            self._pair(targets, [ref for ref in reference if is_entry(ref)], child_of)
            for reference in references
            if isinstance(reference, list)
        ]
        used = {target["id"] for target in targets if target.get("id")}
        for index, target in enumerate(targets):
            partners = [pairing[index] for pairing in pairings if index in pairing]
            if not target.get("id"):
                partner_ids = [partner["id"] for partner in partners if partner.get("id")]
                target["id"] = next((pid for pid in partner_ids if pid not in used), None) or str(uuid4())
                used.add(target["id"])
                self.added += 1
            child = child_of(target)
            if child is not None and "value" in target:
                self.value(child, target["value"], [partner.get("value") for partner in partners])

    @staticmethod
    def _pair(
        targets: list[dict[str, Any]], refs: list[dict[str, Any]], child_of: Callable[[dict[str, Any]], Block | None]
    ) -> dict[int, dict[str, Any]]:
        partners: dict[int, dict[str, Any]] = {}
        taken: set[int] = set()
        # Same id and type first, so matching by content cannot move an id to another block.
        by_id: dict[str, int] = {}
        for ref_index, ref in enumerate(refs):
            if ref.get("id"):
                by_id.setdefault(ref["id"], ref_index)
        for index, target in enumerate(targets):
            match = by_id.get(target.get("id") or "")
            if match is not None and match not in taken and refs[match]["type"] == target["type"]:
                partners[index] = refs[match]
                taken.add(match)

        def signature(entry: dict[str, Any]) -> str:
            return json.dumps(_strip_entry(entry, child_of(entry)), sort_keys=True)

        by_signature: dict[str, list[int]] = defaultdict(list)
        for ref_index, ref in enumerate(refs):
            if ref_index not in taken:
                by_signature[signature(ref)].append(ref_index)
        for index, target in enumerate(targets):
            if index not in partners and (same := by_signature.get(signature(target))):
                partners[index] = refs[same.pop(0)]
        return partners


def fill_block_ids(
    stream_block: StreamBlock, raw: list[Any], references: list[Any] | None = None
) -> tuple[list[Any], int]:
    """Return a copy of ``raw`` with an id on every stream child and list item, and how many were added.

    Existing ids, values and order stay as they are. A missing id is taken from
    the matching block of the first body in ``references`` that has one.
    """
    filled = deepcopy(raw)
    filler = _Filler()
    filler.value(stream_block, filled, references or [])
    return filled, filler.added


def _load_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        # Wagtail reads an empty or legacy non-JSON body as an empty stream; leave it as stored.
        return None


class _PageBody:
    """Read and write the stored body JSON as is.

    ``Post.body`` drops blocks of types the StreamField no longer defines; writing
    that back would lose them.
    """

    def __init__(self, using: str) -> None:
        self.connection = connections[using]
        body = Post._meta.get_field("body")
        quote = self.connection.ops.quote_name
        self.table, self.column = quote(Post._meta.db_table), quote(body.column)
        self.pk = quote(Post._meta.pk.column)
        self.encoder = getattr(body, "encoder", None)

    def read(self, pk: int) -> Any:
        with self.connection.cursor() as cursor:
            cursor.execute(f"SELECT {self.column} FROM {self.table} WHERE {self.pk} = %s", [pk])
            return _load_json(cursor.fetchone()[0])

    def write(self, pk: int, body: list[Any]) -> None:
        value = self.connection.ops.adapt_json_value(body, self.encoder)
        with self.connection.cursor() as cursor:
            cursor.execute(f"UPDATE {self.table} SET {self.column} = %s WHERE {self.pk} = %s", [value, pk])


@dataclass
class _PostResult:
    page: int = 0
    revisions: dict[int, int] = field(default_factory=dict)
    # Why the post was skipped, when it was.
    skipped: str | None = None

    @property
    def total(self) -> int:
        return self.page + sum(self.revisions.values())


class Command(BaseCommand):
    help = (
        "Give nested Post.body blocks stored without an id a UUID, on the page and its live and latest revision. "
        "Dry run unless --apply is given."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--apply", action="store_true", help="Write the ids. Without it, only report.")
        parser.add_argument(
            "--post",
            dest="post_ids",
            action="append",
            default=[],
            metavar="ID",
            help="Limit to this post or episode (page) ID. Repeat for several.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        apply: bool = options["apply"]
        using = router.db_for_write(Post)
        if apply and {router.db_for_read(ReferenceIndex), router.db_for_write(ReferenceIndex)} != {using}:
            # The reference index is rebuilt with Wagtail's own queries, which follow the router.
            raise CommandError(f"The reference index must read and write the database of the posts, {using!r}.")
        post_ids = sorted({positive_id(value, Post, using=using) for value in options["post_ids"]})
        posts = Post.objects.using(using).order_by("pk")
        if post_ids:
            found = set(posts.filter(pk__in=post_ids).values_list("pk", flat=True))
            if missing := sorted(set(post_ids) - found):
                raise CommandError(f"Unknown post IDs: {', '.join(map(str, missing))}")
            posts = posts.filter(pk__in=post_ids)

        stream_block = Post._meta.get_field("body").stream_block
        changed_posts = changed_blocks = skipped_posts = 0
        try:
            for pk in list(posts.values_list("pk", flat=True)):
                with transaction.atomic(using=using):
                    result = self.backfill_post(pk, stream_block, using=using, apply=apply)
                if result is not None and result.skipped is not None:
                    skipped_posts += 1
                    self.stdout.write(f"post {pk}: skipped, {result.skipped}")
                    continue
                if result is None or not result.total:
                    continue
                changed_posts += 1
                changed_blocks += result.total
                revisions = "".join(
                    f", revision {rev_id}: {count}" for rev_id, count in sorted(result.revisions.items())
                )
                self.stdout.write(f"post {pk}: page {result.page}{revisions}")
        finally:
            if apply and changed_posts:
                # Feeds embed rendered post bodies; let them pick up the ids, also after a later post failed.
                transaction.on_commit(rotate_feed_cache_generation, using=using)

        verb = "Added" if apply else "Would add"
        skipped = f" Skipped {skipped_posts} posts." if skipped_posts else ""
        self.stdout.write(f"{verb} {changed_blocks} block ids in {changed_posts} posts.{skipped}")
        if not apply:
            self.stdout.write("Dry run: nothing written. Run with --apply to write the ids.")

    @staticmethod
    def backfill_post(pk: int, stream_block: StreamBlock, *, using: str, apply: bool) -> _PostResult | None:
        posts = Post.objects.using(using)
        revisions = Revision.objects.using(using)
        if apply:
            # The editor API locks the page row before it saves a revision; do the same.
            posts, revisions = posts.select_for_update(), revisions.select_for_update()
        post = posts.filter(pk=pk).first()
        if post is None:
            return None
        # Latest first: the editor API writes against the latest revision. Revisions still
        # approved for scheduled publishing would otherwise publish a body without the ids.
        scheduled = revisions.filter(
            base_content_type=post.get_base_content_type(),
            object_id=str(pk),
            approved_go_live_at__isnull=False,
        ).values_list("pk", flat=True)
        revision_ids = list(
            dict.fromkeys(rev_id for rev_id in (post.latest_revision_id, post.live_revision_id, *scheduled) if rev_id)
        )
        contents = {revision.pk: revision.content for revision in revisions.filter(pk__in=revision_ids)}
        bodies = {rev_id: _load_json(contents[rev_id].get("body")) for rev_id in revision_ids}

        result = _PostResult()
        page_body = _PageBody(using)
        page_raw = page_body.read(pk)
        # Blocks a revision already names keep that id on the page, the latest revision's first.
        page_filled, result.page = fill_block_ids(stream_block, page_raw, list(bodies.values()))
        filled_bodies = {
            rev_id: fill_block_ids(stream_block, raw, [page_filled])
            for rev_id, raw in bodies.items()
            if isinstance(raw, list)
        }

        latest_id = post.latest_revision_id
        if result.page and post.live and not post.has_unpublished_changes and latest_id:
            # The editor API reads such a page but binds block ids against the latest revision;
            # a latest revision without a stored stream binds none.
            latest = filled_bodies[latest_id][0] if latest_id in filled_bodies else []
            if not _editor_binds_new_ids(page_raw, page_filled, latest):
                return _PostResult(
                    skipped=f"its live page differs from revision {latest_id}; the editor API would offer ids "
                    "it then rejects. Publish the page again first."
                )
        checked = [(page_raw, page_filled)] if result.page else []
        checked += [(bodies[rev_id], filled) for rev_id, (filled, _added) in filled_bodies.items()]
        if not all(_new_gallery_ids_unique(raw, filled) for raw, filled in checked):
            return _PostResult(
                skipped="a new gallery id would repeat another gallery's id on the page. "
                "Give the galleries distinct ids first."
            )

        if apply and result.page:
            page_body.write(pk, page_filled)
            # The raw write skips Wagtail's save hooks; index references under the new block paths.
            # Without its specific model installed, the page is indexed as a Post.
            model = post.specific_class or Post
            ReferenceIndex.create_or_update_for_object(model.objects.using(using).get(pk=pk))
        for rev_id, (filled, added) in filled_bodies.items():
            if not added:
                continue
            result.revisions[rev_id] = added
            if apply:
                content = contents[rev_id]
                # Keep the stored form: Wagtail stores StreamField content in revisions as a JSON string.
                content["body"] = json.dumps(filled) if isinstance(content["body"], str) else filled
                Revision.objects.using(using).filter(pk=rev_id).update(content=content)
        return result
