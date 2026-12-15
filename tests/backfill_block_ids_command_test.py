import json
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone
from wagtail import blocks
from wagtail.models import ReferenceIndex, Revision

from cast.management.commands.backfill_block_ids import Command, _editor_binds_new_ids, _PageBody, fill_block_ids
from cast.models import Post
from tests.api.editor_posts_helpers import grant_collection_permission
from tests.factories import PostFactory

pytestmark = pytest.mark.django_db

STREAM_BLOCK = Post._meta.get_field("body").stream_block


def run(*args):
    out = StringIO()
    call_command("backfill_block_ids", *args, stdout=out)
    return out.getvalue()


def legacy_body(image_pk):
    """A body as the editor API stored it before it gave nested blocks an id."""
    return [
        {
            "id": "overview-section",
            "type": "overview",
            "value": [
                {"type": "paragraph", "value": "<p>First</p>"},
                {"id": "kept-id", "type": "paragraph", "value": "<p>Second</p>"},
                {
                    "type": "gallery",
                    "value": {
                        "layout": "default",
                        "gallery": [
                            {"type": "item", "value": {"image": image_pk, "caption": "One"}},
                            {"id": "kept-item", "type": "item", "value": {"image": image_pk, "caption": ""}},
                        ],
                    },
                },
            ],
        },
        {"id": "detail-section", "type": "detail", "value": [{"type": "paragraph", "value": "<p>More</p>"}]},
    ]


def without_ids(value, keep=("overview-section", "detail-section", "kept-id", "kept-item")):
    if isinstance(value, list):
        return [without_ids(item, keep) for item in value]
    if isinstance(value, dict):
        return {key: without_ids(item, keep) for key, item in value.items() if key != "id" or item in keep}
    return value


def ids(value):
    if isinstance(value, list):
        return [found for item in value for found in ids(item)]
    if isinstance(value, dict):
        own = [value["id"]] if "id" in value else []
        return own + [found for key, item in value.items() if key != "id" for found in ids(item)]
    return []


def store(post, body, revision_body=None):
    """Write raw bodies past Wagtail, which would only give the top level an id."""
    Post.objects.filter(pk=post.pk).update(body=body)
    for revision in Revision.objects.filter(pk__in=[post.live_revision_id, post.latest_revision_id]):
        content = revision.content
        content["body"] = json.dumps(revision_body if revision_body is not None else body)
        Revision.objects.filter(pk=revision.pk).update(content=content)


def page_body(post):
    return list(Post.objects.get(pk=post.pk).body.raw_data)


def revision_body(revision_id):
    return json.loads(Revision.objects.get(pk=revision_id).content["body"])


@pytest.fixture
def live_post(blog, image, admin_user):
    post = PostFactory(owner=admin_user, parent=blog, title="Legacy", slug="legacy", body=json.dumps([]))
    post.save_revision(user=admin_user).publish(user=admin_user)
    post.refresh_from_db()
    store(post, legacy_body(image.pk))
    return post


def test_dry_run_reports_and_writes_nothing(live_post, image):
    output = run()

    assert f"post {live_post.pk}: page 4, revision {live_post.live_revision_id}: 4" in output
    assert "Would add 8 block ids in 1 posts." in output
    assert "Dry run" in output
    assert page_body(live_post) == legacy_body(image.pk)
    assert revision_body(live_post.live_revision_id) == legacy_body(image.pk)


def test_apply_fills_page_and_live_revision_alike_and_keeps_publication(live_post, image, api_client, admin_user):
    before = Post.objects.get(pk=live_post.pk)
    revision_count = Revision.objects.filter(object_id=str(live_post.pk)).count()

    output = run("--apply")

    assert "Added 8 block ids in 1 posts." in output
    body = page_body(live_post)
    # Content, order and existing ids stay; every stream child and list item has an id.
    assert without_ids(body) == legacy_body(image.pk)
    assert all(ids(body)) and len(ids(body)) == len(set(ids(body))) == 8
    assert body[0]["value"][1]["id"] == "kept-id"
    assert revision_body(live_post.live_revision_id) == body

    after = Post.objects.get(pk=live_post.pk)
    assert (after.live, after.has_unpublished_changes) == (before.live, before.has_unpublished_changes)
    assert (after.live_revision_id, after.latest_revision_id) == (before.live_revision_id, before.latest_revision_id)
    assert after.last_published_at == before.last_published_at
    assert Revision.objects.filter(object_id=str(live_post.pk)).count() == revision_count

    # The editor API reads the page and writes against the revision; both name the same blocks.
    grant_collection_permission(admin_user, image.collection, app_label="wagtailimages", codename="choose_image")
    api_client.force_authenticate(user=admin_user)
    url = reverse("cast:api:editor_post_detail", args=[live_post.pk])
    current = api_client.get(url).json()
    overview = current["overview"]
    assert [block.get("existing_block_id") for block in overview] == [block["id"] for block in body[0]["value"]]
    assert [ref["existing_item_id"] for ref in overview[2]["value"]] == [
        item["id"] for item in body[0]["value"][2]["value"]["gallery"]
    ]
    response = api_client.patch(
        url, {"base_revision_id": current["latest_revision_id"], "overview": overview[::-1]}, format="json"
    )
    assert response.status_code == 200, response.content

    assert run() == "Would add 0 block ids in 0 posts.\nDry run: nothing written. Run with --apply to write the ids.\n"


def test_apply_rotates_the_feed_cache(live_post, django_capture_on_commit_callbacks, mocker):
    rotate = mocker.patch("cast.management.commands.backfill_block_ids.rotate_feed_cache_generation")

    with django_capture_on_commit_callbacks(execute=True):
        run("--apply")
    rotate.assert_called_once_with()

    rotate.reset_mock()
    with django_capture_on_commit_callbacks(execute=True):
        run("--apply")
    rotate.assert_not_called()


def test_draft_keeps_its_unpublished_changes(live_post, image, admin_user):
    draft = live_post.get_latest_revision_as_object()
    draft.title = "Changed"
    latest = draft.save_revision(user=admin_user)
    changed = legacy_body(image.pk)
    changed[0]["value"].insert(0, {"type": "paragraph", "value": "<p>New</p>"})
    content = latest.content
    content["body"] = json.dumps(changed)
    Revision.objects.filter(pk=latest.pk).update(content=content)

    output = run("--apply")

    assert f"revision {live_post.live_revision_id}: 4, revision {latest.pk}: 5" in output
    after = Post.objects.get(pk=live_post.pk)
    assert after.has_unpublished_changes and after.latest_revision_id == latest.pk
    filled = revision_body(latest.pk)
    assert without_ids(filled) == changed
    assert len(ids(filled)) == len(set(ids(filled))) == 9
    # Blocks the draft shares with the page get the page's ids; only the new one gets its own.
    page = page_body(live_post)
    assert filled[0]["value"][1:] == page[0]["value"] and filled[1] == page[1]
    assert filled[0]["value"][0]["id"] not in ids(page)


def test_episode_and_selection(live_post, episode, image):
    store(episode, legacy_body(image.pk))

    output = run("--post", str(episode.pk))

    assert f"post {episode.pk}: page 4" in output
    assert f"post {live_post.pk}:" not in output
    with pytest.raises(CommandError, match="Unknown post IDs: 999999"):
        run("--post", "999999")


def test_revision_without_a_body_list_is_skipped(live_post, image):
    content = Revision.objects.get(pk=live_post.live_revision_id).content
    del content["body"]
    Revision.objects.filter(pk=live_post.live_revision_id).update(content=content)

    output = run("--apply")

    assert f"post {live_post.pk}: skipped" in output
    assert page_body(live_post) == legacy_body(image.pk)
    assert "body" not in Revision.objects.get(pk=live_post.live_revision_id).content


def test_revision_body_stored_as_a_list_stays_a_list(live_post, image):
    content = Revision.objects.get(pk=live_post.live_revision_id).content
    content["body"] = legacy_body(image.pk)
    Revision.objects.filter(pk=live_post.live_revision_id).update(content=content)

    run("--apply")

    stored = Revision.objects.get(pk=live_post.live_revision_id).content["body"]
    assert isinstance(stored, list) and stored == page_body(live_post)


def test_fill_leaves_unknown_and_legacy_values_alone():
    raw = [
        {
            "type": "overview",
            "value": [
                {"type": "gallery", "value": {"layout": "default", "gallery": [7, {"image": 7}]}},
                {"type": "retired_block", "value": [{"type": "x", "value": 1}]},
                "not a block",
                {"type": "gallery", "value": {"gallery": "broken"}},
                {"type": "gallery", "value": "broken"},
                {"type": "paragraph"},
            ],
        },
        {"type": "detail", "value": "broken"},
    ]

    filled, added = fill_block_ids(STREAM_BLOCK, raw)

    # Stream children of every kind get an id; nothing inside unknown or legacy values does.
    assert added == 7
    assert without_ids(filled, keep=()) == raw
    assert "id" not in filled[0]["value"][1]["value"][0]


def test_fill_takes_ids_from_the_reference_only_where_they_fit():
    reference = [
        {
            "id": "s",
            "type": "overview",
            "value": [
                "junk",
                {"id": "g", "type": "gallery", "value": {"layout": "default"}},
                {"id": "p", "type": "image"},
                {"id": "taken", "type": "paragraph", "value": "<p>z</p>"},
                {"id": "same", "type": "paragraph", "value": "<p>w</p>"},
            ],
        },
        {"id": "d", "type": "detail", "value": "broken"},
    ]
    item = {"type": "item", "value": {"image": 1, "caption": ""}}
    raw = [
        {
            "id": "s",
            "type": "overview",
            "value": [
                {"id": "g", "type": "gallery", "value": {"layout": "default", "gallery": [item]}},
                {"id": "p", "type": "paragraph", "value": "<p>x</p>"},
                {"type": "paragraph", "value": "<p>w</p>"},
                {"id": "taken", "type": "embed", "value": "https://example.com/"},
                {"type": "paragraph", "value": "<p>z</p>"},
            ],
        },
        {"id": "d", "type": "detail", "value": [{"type": "paragraph", "value": "<p>y</p>"}]},
    ]

    filled, added = fill_block_ids(STREAM_BLOCK, raw, [reference])

    assert added == 4
    assert without_ids(filled, keep=("s", "g", "p", "d", "taken")) == raw
    overview = filled[0]["value"]
    # Equal content takes the reference's id, unless the list already uses it.
    assert overview[2]["id"] == "same"
    assert overview[4]["id"] not in {"taken", "same"}


def test_page_takes_the_ids_the_latest_revision_already_has(live_post, image, api_client, admin_user):
    with_ids = legacy_body(image.pk)
    with_ids[0]["value"][0]["id"] = "revision-first"
    store(live_post, legacy_body(image.pk), revision_body=with_ids)

    output = run("--apply")

    assert f"post {live_post.pk}: page 4, revision {live_post.live_revision_id}: 3" in output
    body = page_body(live_post)
    assert body[0]["value"][0]["id"] == "revision-first"
    assert revision_body(live_post.live_revision_id) == body
    grant_collection_permission(admin_user, image.collection, app_label="wagtailimages", codename="choose_image")
    api_client.force_authenticate(user=admin_user)
    url = reverse("cast:api:editor_post_detail", args=[live_post.pk])
    current = api_client.get(url).json()
    response = api_client.patch(
        url, {"base_revision_id": current["latest_revision_id"], "overview": current["overview"]}, format="json"
    )
    assert response.status_code == 200, response.content


def test_unknown_stored_blocks_survive(live_post, image):
    retired = {"id": "old", "type": "retired_section", "value": [{"type": "x", "value": 1}]}
    store(live_post, [*legacy_body(image.pk), retired])

    run("--apply")

    stored = _PageBody("default").read(live_post.pk)
    assert stored[-1] == retired
    assert without_ids(stored[:-1]) == legacy_body(image.pk)


def test_feed_cache_rotates_after_a_later_post_failed(
    live_post, episode, image, django_capture_on_commit_callbacks, mocker
):
    store(episode, legacy_body(image.pk))
    rotate = mocker.patch("cast.management.commands.backfill_block_ids.rotate_feed_cache_generation")
    backfill = Command.backfill_post
    done = []

    def fail_after_first(pk, *args, **kwargs):
        if done:
            raise RuntimeError("database gone")
        done.append(pk)
        return backfill(pk, *args, **kwargs)

    mocker.patch.object(Command, "backfill_post", side_effect=fail_after_first)

    with django_capture_on_commit_callbacks(execute=True), pytest.raises(RuntimeError):
        run("--apply")
    rotate.assert_called_once_with()


def test_a_post_gone_before_its_turn_is_skipped():
    assert Command.backfill_post(999999, STREAM_BLOCK, using="default", apply=False) is None


def test_existing_ids_pair_before_equal_content():
    # A draft that swapped two identical galleries keeps each gallery's item ids with its gallery.
    def gallery(block_id, item_id=None):
        item = {"type": "item", "value": {"image": 1, "caption": ""}}
        if item_id:
            item["id"] = item_id
        return {"id": block_id, "type": "gallery", "value": {"layout": "default", "gallery": [item]}}

    reference = [{"id": "s", "type": "overview", "value": [gallery("A", "a1"), gallery("B", "b1")]}]
    raw = [{"id": "s", "type": "overview", "value": [gallery("B"), gallery("A")]}]

    filled, added = fill_block_ids(STREAM_BLOCK, raw, [reference])

    assert added == 2
    assert [entry["value"]["gallery"][0]["id"] for entry in filled[0]["value"]] == ["b1", "a1"]


def test_content_fields_named_id_tell_blocks_apart():
    stream = blocks.StreamBlock([("thing", blocks.StructBlock([("id", blocks.CharBlock())]))])
    reference = [
        {"id": "w1", "type": "thing", "value": {"id": "x"}},
        {"id": "w2", "type": "thing", "value": {"id": "y"}},
    ]
    raw = [{"type": "thing", "value": {"id": "y"}}, {"type": "thing", "value": {"id": "x"}}]

    filled, _ = fill_block_ids(stream, raw, [reference])

    assert [entry["id"] for entry in filled] == ["w2", "w1"]


def test_list_items_that_could_be_legacy_struct_values_keep_their_form():
    item_block = blocks.StructBlock([("type", blocks.CharBlock()), ("value", blocks.CharBlock())])
    stream = blocks.StreamBlock([("things", blocks.ListBlock(item_block))])
    legacy = {"type": "item", "value": "read as a struct value"}
    raw = [{"id": "t", "type": "things", "value": [legacy, {"id": None, "type": "item", "value": {"type": "a"}}]}]

    filled, added = fill_block_ids(stream, raw)

    assert added == 1
    assert filled[0]["value"][0] == legacy
    assert filled[0]["value"][1]["id"]


def test_a_live_page_that_differs_from_its_revision_is_skipped(live_post, image):
    page = legacy_body(image.pk)
    page[1]["value"].append({"type": "paragraph", "value": "<p>Only on the page</p>"})
    store(live_post, page, revision_body=legacy_body(image.pk))

    output = run("--apply")

    assert (
        f"post {live_post.pk}: skipped, its live page differs from revision {live_post.latest_revision_id}" in output
    )
    assert "Added 0 block ids in 0 posts. Skipped 1 posts." in output
    assert page_body(live_post) == page


def test_ids_of_the_live_revision_fill_the_page_and_the_draft(live_post, image, admin_user):
    with_ids = legacy_body(image.pk)
    with_ids[0]["value"][0]["id"] = "live-first"
    store(live_post, legacy_body(image.pk), revision_body=with_ids)
    draft = live_post.get_latest_revision_as_object()
    draft.title = "Changed"
    latest = draft.save_revision(user=admin_user)
    content = latest.content
    content["body"] = json.dumps(legacy_body(image.pk))
    Revision.objects.filter(pk=latest.pk).update(content=content)

    run("--apply")

    assert page_body(live_post)[0]["value"][0]["id"] == "live-first"
    assert revision_body(latest.pk) == page_body(live_post) == revision_body(live_post.live_revision_id)
    assert run().startswith("Would add 0 block ids in 0 posts.")


def test_junk_entries_neither_match_nor_count_as_ids():
    section = [
        "not a block",
        {"id": "p", "type": "paragraph", "value": "<p>x</p>"},
        {"type": "gallery", "value": {"layout": "default", "gallery": [7, {"id": "i", "type": "item", "value": {}}]}},
    ]
    raw = [{"type": "overview", "value": section}]
    reference = [{"id": "s", "type": "overview", "value": section}]

    filled, added = fill_block_ids(STREAM_BLOCK, raw, [reference])

    assert filled[0]["id"] == "s"
    assert added == 2
    assert set(ids(filled)) == {"s", "p", "i", filled[0]["value"][2]["id"]}


def test_existing_ids_on_different_equal_blocks_still_align(live_post, image):
    # Equal paragraphs whose one id sits on the first in the page and on the second in the revision.
    def detail(id_at):
        paragraphs = [{"type": "paragraph", "value": "<p>A</p>"}, {"type": "paragraph", "value": "<p>A</p>"}]
        paragraphs[id_at]["id"] = "x"
        return [{"id": "detail-section", "type": "detail", "value": paragraphs}]

    store(live_post, legacy_body(image.pk)[:1] + detail(0), revision_body=legacy_body(image.pk)[:1] + detail(1))

    output = run("--apply")

    assert "skipped" not in output
    assert set(ids(page_body(live_post))) == set(ids(revision_body(live_post.latest_revision_id)))


def test_scheduled_revisions_get_the_ids_too(live_post, image, admin_user):
    scheduled = live_post.get_latest_revision_as_object().save_revision(user=admin_user)
    content = scheduled.content
    content["body"] = json.dumps(legacy_body(image.pk))
    go_live = timezone.now() + timedelta(days=1)
    Revision.objects.filter(pk=scheduled.pk).update(content=content, approved_go_live_at=go_live)
    draft = live_post.get_latest_revision_as_object().save_revision(user=admin_user)
    content = draft.content
    content["body"] = json.dumps(legacy_body(image.pk))
    Revision.objects.filter(pk=draft.pk).update(content=content)

    run("--apply")

    assert revision_body(scheduled.pk) == page_body(live_post)
    assert Revision.objects.get(pk=scheduled.pk).approved_go_live_at == go_live


def test_reference_index_follows_the_new_block_paths(blog, image, admin_user):
    post = PostFactory(owner=admin_user, parent=blog, title="Image", slug="image", body=json.dumps([]))
    post.save_revision(user=admin_user).publish(user=admin_user)
    post.refresh_from_db()
    store(post, [{"id": "s", "type": "overview", "value": [{"type": "image", "value": image.pk}]}])

    run("--apply")

    block_id = page_body(post)[0]["value"][0]["id"]
    paths = set(ReferenceIndex.get_references_for_object(post).values_list("content_path", flat=True))
    assert f"body.s.{block_id}" in paths


def test_a_new_id_the_revision_uses_twice_is_not_taken(live_post, image):
    page = legacy_body(image.pk)
    page[1]["value"] = [{"type": "paragraph", "value": "<p>A</p>"}]
    revision = legacy_body(image.pk)
    revision[1]["value"] = [
        {"id": "twice", "type": "paragraph", "value": "<p>A</p>"},
        {"id": "twice", "type": "paragraph", "value": "<p>A</p>"},
    ]
    store(live_post, page, revision_body=revision)

    assert f"post {live_post.pk}: skipped" in run()


def test_apply_needs_the_reference_index_on_the_posts_database(live_post, mocker):
    mocker.patch("cast.management.commands.backfill_block_ids.router.db_for_read", return_value="replica")

    with pytest.raises(CommandError, match="reference index"):
        run("--apply")


def test_new_ids_must_bind_in_the_section_the_editor_reads(live_post, image):
    # Two overview sections in opposite order: the editor API reads the first one of each.
    first = {"id": "o1", "type": "overview", "value": [{"type": "paragraph", "value": "<p>A</p>"}]}
    second = {"id": "o2", "type": "overview", "value": [{"id": "x", "type": "paragraph", "value": "<p>B</p>"}]}
    page = [first, {"id": "o2", "type": "overview", "value": [{"type": "paragraph", "value": "<p>B</p>"}]}]
    revision = [
        second,
        {"id": "o1", "type": "overview", "value": [{"id": "y", "type": "paragraph", "value": "<p>A</p>"}]},
    ]
    store(live_post, page, revision_body=revision)

    assert f"post {live_post.pk}: skipped" in run()


def test_new_gallery_item_ids_must_bind_in_the_editors_gallery(live_post, image):
    item = {"type": "item", "value": {"image": image.pk, "caption": ""}}
    gallery = {"id": "g", "type": "gallery", "value": {"layout": "default", "gallery": [item, dict(item)]}}
    twice = {
        "id": "g",
        "type": "gallery",
        "value": {"layout": "default", "gallery": [dict(item, id="i"), dict(item, id="i")]},
    }
    store(
        live_post,
        [{"id": "o", "type": "overview", "value": [gallery]}],
        revision_body=[{"id": "o", "type": "overview", "value": [twice]}],
    )

    assert f"post {live_post.pk}: skipped" in run()


def test_ids_may_repeat_across_sections(live_post, image):
    paragraph = {"type": "paragraph", "value": "<p>A</p>"}
    page = [{"id": "o", "type": "overview", "value": [paragraph]}, {"id": "d", "type": "detail", "value": [paragraph]}]
    revision = [
        {"id": "o", "type": "overview", "value": [dict(paragraph, id="same")]},
        {"id": "d", "type": "detail", "value": [dict(paragraph, id="same")]},
    ]
    store(live_post, page, revision_body=revision)

    output = run("--apply")

    assert "skipped" not in output
    assert [section["value"][0]["id"] for section in page_body(live_post)] == ["same", "same"]


def test_an_empty_latest_revision_binds_no_new_ids(live_post, api_client, admin_user):
    page = [{"id": "o", "type": "overview", "value": [{"type": "paragraph", "value": "<p>A</p>"}]}]
    store(live_post, page, revision_body=[])
    content = Revision.objects.get(pk=live_post.live_revision_id).content
    content["body"] = ""
    Revision.objects.filter(pk=live_post.live_revision_id).update(content=content)

    output = run("--apply")

    # The editor API would read the page's new ids and reject them against the empty revision.
    assert f"post {live_post.pk}: skipped, its live page differs from revision" in output
    assert page_body(live_post) == page
    assert Revision.objects.get(pk=live_post.live_revision_id).content["body"] == ""
    api_client.force_authenticate(user=admin_user)
    url = reverse("cast:api:editor_post_detail", args=[live_post.pk])
    current = api_client.get(url).json()
    assert "existing_block_id" not in current["overview"][0]
    response = api_client.patch(
        url, {"base_revision_id": current["latest_revision_id"], "overview": current["overview"]}, format="json"
    )
    assert response.status_code == 200, response.content


def test_new_gallery_ids_stay_unique_across_sections(live_post, image):
    def gallery(caption):
        item = {"type": "item", "value": {"image": image.pk, "caption": caption}}
        return {"type": "gallery", "value": {"layout": "default", "gallery": [item]}}

    def body(first, second):
        return [{"id": "o", "type": "overview", "value": [first]}, {"id": "d", "type": "detail", "value": [second]}]

    first, second = gallery("first"), gallery("second")
    page = body(first, second)
    store(live_post, page, revision_body=body(dict(first, id="same"), dict(second, id="same")))

    output = run("--apply")

    # The detail page renders both galleries, and their modals are named after the gallery id.
    assert f"post {live_post.pk}: skipped, a new gallery id would repeat" in output
    assert page_body(live_post) == page


def test_galleries_of_retired_sections_are_left_alone(live_post, image):
    item = {"type": "item", "value": {"image": image.pk, "caption": ""}}
    retired = {"id": "r", "type": "retired", "value": [{"type": "gallery", "value": {"gallery": [item]}}]}
    page = [retired, {"id": "o", "type": "overview", "value": [{"type": "paragraph", "value": "<p>A</p>"}]}]
    store(live_post, page)

    output = run("--apply")

    assert f"post {live_post.pk}: page 1" in output
    assert _PageBody("default").read(live_post.pk)[0] == retired


def test_ids_the_editor_cannot_index_are_not_offered(live_post, image):
    too_long = "x" * 65
    item = {"type": "item", "value": {"image": image.pk, "caption": ""}}
    paragraph = {"type": "paragraph", "value": "<p>A</p>"}
    gallery = {"id": "g", "type": "gallery", "value": {"layout": "default", "gallery": [item]}}
    indexed_gallery = dict(gallery, value={"layout": "default", "gallery": [dict(item, id=too_long)]})
    for page, revision in (([paragraph], [dict(paragraph, id=too_long)]), ([gallery], [indexed_gallery])):
        store(
            live_post,
            [{"id": "o", "type": "overview", "value": page}],
            revision_body=[{"id": "o", "type": "overview", "value": revision}],
        )

        assert f"post {live_post.pk}: skipped, its live page differs" in run()


def test_items_of_a_gallery_the_editor_does_not_expose_are_not_checked(live_post, image):
    def gallery(gallery_id, caption, item_id=None):
        item = {"type": "item", "value": {"image": image.pk, "caption": caption}}
        if item_id:
            item["id"] = item_id
        return {"id": gallery_id, "type": "gallery", "value": {"layout": "default", "gallery": [item]}}

    # Both page galleries share an id, so the editor API exposes neither them nor their items.
    page = [{"id": "o", "type": "overview", "value": [gallery("g", "one"), gallery("g", "two")]}]
    revision = [{"id": "o", "type": "overview", "value": [gallery("g", "one", "a"), gallery("h", "two", "b")]}]
    store(live_post, page, revision_body=revision)

    output = run("--apply")

    assert "skipped" not in output
    stored = page_body(live_post)[0]["value"]
    assert [block["value"]["gallery"][0]["id"] for block in stored] == ["a", "b"]


def test_stray_top_level_values_are_ignored(live_post, image):
    paragraph = {"type": "paragraph", "value": "<p>A</p>"}
    store(
        live_post,
        [{"id": "o", "type": "overview", "value": [paragraph]}],
        revision_body=[
            "junk",
            {"id": "d", "type": "detail", "value": None},
            {"id": "o", "type": "overview", "value": [dict(paragraph, id="p")]},
        ],
    )

    output = run("--apply")

    assert f"post {live_post.pk}: page 1" in output
    assert page_body(live_post)[0]["value"][0]["id"] == "p"


def test_a_page_without_its_specific_model_is_indexed_as_a_post(live_post, mocker):
    mocker.patch.object(Post, "specific_class", new_callable=mocker.PropertyMock, return_value=None)

    output = run("--apply")

    assert "Added 8 block ids in 1 posts." in output


def test_stray_entries_in_a_section_are_not_checked():
    section = [{"id": "o", "type": "overview", "value": ["junk"]}]
    assert _editor_binds_new_ids(section, section, section)
