"""The page for posting many photos: who may do what, and that repeating a request stores nothing twice."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group, Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone, translation
from PIL import Image as PillowImage
from wagtail.images.models import Image, Rendition
from wagtail.models import Collection, GroupCollectionPermission, GroupPagePermission, Page, Site

from cast.image_metadata import has_location
from cast.models import Post, UploadReceipt
from cast.models.image_renditions import get_obsolete_and_missing_rendition_strings
from cast.views import photos
from tests.factories import BlogFactory, UserFactory
from tests.phone_photos import hdr_photo

UPLOAD, REMOVE, POST = (reverse(f"cast-photos:{name}") for name in ("upload", "remove", "post"))


def photo(color="teal", name="IMG_1.jpg"):
    output = BytesIO()
    PillowImage.new("RGB", (60, 40), color).save(output, "JPEG")
    return SimpleUploadedFile(name, output.getvalue(), "image/jpeg")


def writer(*page_permissions, images=("add_image", "choose_image"), page=None, collection=None):
    """A person with these permissions for pages and images. Without a place they hold everywhere."""
    user, group = UserFactory(), Group.objects.create(name=str(uuid4()))
    user.groups.add(group)
    group.permissions.add(Permission.objects.get(codename="access_admin"))
    page = page or Page.get_first_root_node()
    for codename in page_permissions:
        permission = Permission.objects.get(codename=codename, content_type__app_label="wagtailcore")
        GroupPagePermission.objects.create(group=group, page=page, permission=permission)
    for codename in images:
        permission = Permission.objects.get(codename=codename, content_type__app_label="wagtailimages")
        GroupCollectionPermission.objects.create(
            group=group, collection=collection or Collection.get_first_root_node(), permission=permission
        )
    return user


def logged_in(user):
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def author(blog):
    return writer("add_page", "publish_page")


@pytest.fixture
def cms(author):
    return logged_in(author)


def upload(client, key=None, file=None, **data):
    return client.post(UPLOAD, {"key": key or uuid4(), "title": "IMG_1", "file": file or photo(), **data})


def account(client):
    return client.session["_auth_user_id"]


def send_post(client, blog, ids, **data):
    payload = {"key": str(uuid4()), "parent": blog.pk, "title": "Today", "text": "", "photos": ids, "publish": False}
    payload["account"] = account(client)
    return client.post(POST, json.dumps({**payload, **data}), content_type="application/json")


def created(response):
    assert response.status_code == 201, response.content
    return Post.objects.get(pk=response.json()["url"].split("?")[0].rstrip("/").rsplit("/", 1)[1])


def errors(response):
    return response.status_code, response.json()


class TestPage:
    def test_one_blog_and_one_collection_need_no_choice(self, cms, blog):
        response = cms.get(reverse("cast-photos:index"))
        html = response.content.decode()
        assert f'data-photos-blog value="{blog.pk}" data-can-publish="true"' in html
        assert "<select" not in html
        assert response.context["options"]["max_size"] == 30 * 1024 * 1024
        assert "30" in response.context["options"]["too_big"]
        assert response.context["options"]["account"] == account(cms)

    def test_only_blogs_the_person_may_write_in(self, blog, podcast, site):
        other = BlogFactory(owner=blog.owner, title="Other", slug="other", parent=site.root_page)
        client = logged_in(writer("add_page", page=other))
        assert [entry["id"] for entry in client.get(reverse("cast-photos:index")).context["blogs"]] == [other.pk]

    def test_blog_and_collection_of_the_last_time_come_first(self, blog, site, author, cms):
        other = BlogFactory(owner=blog.owner, title="z", slug="other", parent=site.root_page)
        second = Collection.get_first_root_node().add_child(name="Second")
        context = cms.get(reverse("cast-photos:index")).context
        assert [entry["id"] for entry in context["blogs"]] == [blog.pk, other.pk]
        photo_id = upload(cms, collection=second.pk).json()["id"]
        created(send_post(cms, other, [photo_id]))

        response = cms.get(reverse("cast-photos:index"))

        assert [entry["id"] for entry in response.context["blogs"]] == [other.pk, blog.pk]
        assert response.context["collections"][0] == second
        assert response.content.count(b"<select") == 2
        assert Image.objects.get(pk=upload(cms).json()["id"]).collection == second

    @pytest.mark.parametrize(
        ("permissions", "images", "text"),
        [((), ("add_image", "choose_image"), "write in any blog"), (("add_page",), (), "upload images")],
    )
    def test_it_says_what_is_not_allowed(self, blog, permissions, images, text):
        response = logged_in(writer(*permissions, images=images)).get(reverse("cast-photos:index"))
        assert text in response.content.decode()
        assert b'id="cast-photos"' not in response.content
        # The gallery upload of the page editor takes a new token from this page after a new login.
        assert b'<div data-photos-token><input type="hidden" name="csrfmiddlewaretoken"' in response.content

    def test_menu(self, blog, author, mocker):
        def shown(user):
            html = logged_in(user).get(reverse("wagtailadmin_home")).content.decode()
            return reverse("cast-photos:index") in html

        assert shown(author)
        assert not shown(writer("add_page", images=()))
        assert not shown(writer())
        mocker.patch("cast.views.photos.get_image_model", return_value=object)
        assert not shown(author)

    def test_a_custom_image_model_is_not_supported(self, author, mocker):
        mocker.patch.object(photos, "get_image_model", return_value=object)
        assert photos.photo_collections(author) == []

    def test_visitors_have_to_log_in(self, client, blog):
        assert client.get(reverse("cast-photos:index")).status_code == 302
        assert client.post(UPLOAD, headers={"x-requested-with": "XMLHttpRequest"}).status_code == 403

    def test_the_uploads_are_protected_against_forged_requests(self, author):
        client = Client(enforce_csrf_checks=True)
        client.force_login(author)
        assert upload(client).status_code == 403
        assert Image.objects.count() == 0


class TestUpload:
    def test_the_same_checks_as_every_upload(self, cms, author):
        response = upload(cms, file=SimpleUploadedFile("IMG_1.jpg", hdr_photo(), "image/jpeg"))
        image = Image.objects.get(pk=response.json()["id"])
        assert (image.title, image.uploaded_by_user) == ("IMG_1", author)
        with image.file.open() as stored:
            assert not has_location(stored)

    def test_a_refusal_says_why_and_the_key_stays_free(self, cms):
        key = uuid4()
        status, answer = errors(upload(cms, key, SimpleUploadedFile("notes.txt", b"text", "text/plain")))
        assert (status, answer["errors"]["file"][0]["code"]) == (400, "invalid_image")
        assert UploadReceipt.objects.count() == Image.objects.count() == 0
        assert upload(cms, key).status_code == 201

    def test_repeating_stores_the_photo_once(self, cms):
        key = uuid4()
        first, second = upload(cms, key), upload(cms, key)
        assert first.json() == second.json()
        assert Image.objects.count() == 1

    def test_repeating_needs_the_permission_for_the_photo_as_it_is_now(self, blog):
        mine, other = (Collection.get_first_root_node().add_child(name=name) for name in ("mine", "other"))
        client, key = logged_in(writer("add_page", collection=mine)), uuid4()
        image = Image.objects.get(pk=upload(client, key).json()["id"])
        image.collection, image.title = other, "Private"
        image.save()
        for data in ({}, {"chooser": 1}):
            response = upload(client, key, **data)
            assert (response.status_code, response.json()["code"]) == (409, "removed")
            assert "Private" not in response.content.decode()
        assert Image.objects.count() == 1

    def test_an_upload_that_arrives_after_the_post_stores_nothing(self, cms, blog):
        key = uuid4()
        photo_id = upload(cms, key).json()["id"]
        created(send_post(cms, blog, [photo_id]))
        assert upload(cms, key).json() == {"id": photo_id}
        assert Image.objects.count() == 1

    def test_the_keys_of_two_people_are_independent(self, cms):
        key = uuid4()
        other = logged_in(writer("add_page"))
        assert upload(cms, key).json() != upload(other, key).json()

    def test_a_key_is_required(self, cms):
        assert errors(upload(cms, "x"))[1]["errors"]["key"]

    def test_no_permission(self, blog):
        client = logged_in(writer("add_page", images=("choose_image",)))
        status, answer = errors(upload(client))
        assert (status, answer["code"]) == (403, "no_upload_collection")

    def test_a_foreign_collection_is_refused(self, blog):
        mine, foreign = (Collection.get_first_root_node().add_child(name=name) for name in ("mine", "foreign"))
        client = logged_in(writer("add_page", collection=mine))
        assert upload(client, collection=foreign.pk).status_code == 400
        assert Image.objects.get(pk=upload(client).json()["id"]).collection == mine

    def test_the_renditions_are_made_with_every_photo(self, cms, blog, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            image = Image.objects.get(pk=upload(cms).json()["id"])
        _, missing = get_obsolete_and_missing_rendition_strings([("gallery", image)])
        assert missing == {}
        count = Rendition.objects.count()
        assert count
        with django_capture_on_commit_callbacks(execute=True):
            created(send_post(cms, blog, [image.pk, upload(cms).json()["id"]], publish=True))
        assert image.renditions.count() == count

    def test_other_formats_wait_for_the_publication(self, cms, django_capture_on_commit_callbacks):
        output = BytesIO()
        PillowImage.new("L", (60, 40)).save(output, "GIF")
        with django_capture_on_commit_callbacks(execute=True):
            response = upload(cms, file=SimpleUploadedFile("a.gif", output.getvalue(), "image/gif"))
        assert response.status_code == 201
        assert Rendition.objects.count() == 0

    def test_the_page_editor_gets_what_its_image_chooser_needs(self, cms):
        chooser = upload(cms, chooser=1).json()["chooser"]
        assert chooser["title"] == "IMG_1"
        # The page editor learns here who uploads. The address of its script cannot say it.
        assert upload(cms, chooser=1).json()["account"] == account(cms)
        assert chooser["preview"]["url"]

    def test_old_receipts_go_away(self, cms, author):
        image = Image.objects.get(pk=upload(cms).json()["id"])
        old = UploadReceipt.objects.get(image=image)
        UploadReceipt.objects.update(created_at=timezone.now() - timedelta(days=8))
        upload(cms)
        assert not UploadReceipt.objects.filter(pk=old.pk).exists()
        assert UploadReceipt.objects.count() == 1

    def test_a_post_is_not_created_again_after_that_time_either(self, cms, blog):
        photo_id, key = upload(cms).json()["id"], str(uuid4())
        post = created(send_post(cms, blog, [photo_id], key=key, publish=True))
        UploadReceipt.objects.update(created_at=timezone.now() - timedelta(days=30))
        upload(cms)
        assert UploadReceipt.objects.count() == 2, "the one of the post and the one of the new photo"
        assert created(send_post(cms, blog, [photo_id], key=key, publish=True)) == post
        post.delete()
        upload(cms)
        assert errors(send_post(cms, blog, [photo_id], key=key, publish=True))[0] == 409


@pytest.mark.django_db(transaction=True)
def test_two_requests_with_one_key_at_the_same_time_store_one_photo(pg_editor_actors, mocker):
    admin_user, _blog = pg_editor_actors
    admin_user.is_superuser = True
    admin_user.save()
    client, key = logged_in(admin_user), uuid4()
    # Both have looked for the receipt before one of them stores the photo.
    exists = mocker.patch(
        "django.db.models.query.QuerySet.exists",
        autospec=True,
        side_effect=lambda queryset: False if queryset.model is UploadReceipt else bool(queryset[:1]),
    )

    def send(number):
        try:
            return upload(client, key, photo()).json()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(send, range(2))

    assert exists.called
    assert first == second
    assert Image.objects.count() == 1
    assert len(list(Image._meta.get_field("file").storage.listdir("original_images")[1])) == 1


class TestAnotherAccount:
    """Somebody else logs in in another tab. The page in the first tab gets a valid token for that account."""

    @pytest.fixture
    def begun_by(self, author):
        return str(author.pk)

    @pytest.fixture
    def other(self, author, blog):
        return logged_in(writer("add_page", "publish_page"))

    def test_a_post_is_not_created_a_second_time(self, cms, other, blog, begun_by):
        data = {"key": str(uuid4()), "account": begun_by, "publish": True}
        ids = [upload(cms).json()["id"]]
        post = created(send_post(cms, blog, ids, **data))
        status, answer = errors(send_post(other, blog, ids, **data))
        assert (status, answer["code"]) == (409, "other_account")
        assert Post.objects.count() == 1
        assert created(send_post(cms, blog, ids, **data)) == post

    def test_a_post_says_who_began_it(self, cms, blog):
        assert "account" in errors(send_post(cms, blog, [1], account=""))[1]["errors"]

    def test_no_photo_is_stored_or_removed(self, cms, other, begun_by):
        key = uuid4()
        assert upload(cms, key, account=begun_by).status_code == 201
        for response in (
            upload(other, key, account=begun_by),
            other.post(REMOVE, json.dumps({"key": str(key), "account": begun_by}), content_type="application/json"),
        ):
            assert (response.status_code, response.json()["code"]) == (409, "other_account")
        assert Image.objects.count() == UploadReceipt.objects.count() == 1


class TestRemove:
    def remove(self, client, key):
        return client.post(REMOVE, json.dumps({"key": str(key)}), content_type="application/json")

    def test_the_photo_is_deleted_and_stays_so(self, cms):
        key = uuid4()
        upload(cms, key)
        assert self.remove(cms, key).status_code == self.remove(cms, key).status_code == 200
        assert Image.objects.count() == 0
        status, answer = errors(upload(cms, key))
        assert (status, answer["code"]) == (409, "removed")

    def test_an_upload_that_is_still_on_its_way_stores_nothing(self, cms):
        key = uuid4()
        self.remove(cms, key)
        assert upload(cms, key).status_code == 409
        assert Image.objects.count() == 0

    def test_a_photo_in_a_post_stays(self, cms, blog):
        key, other = uuid4(), uuid4()
        ids = [upload(cms, key).json()["id"], upload(cms, other).json()["id"]]
        post = created(send_post(cms, blog, ids[:1]))
        self.remove(cms, key)
        post.cover_image_id = ids[1]
        post.save()
        self.remove(cms, other)
        assert Image.objects.count() == 2
        # Not even if an editor has taken it out of the post again.
        Post.objects.get(pk=post.pk).images.clear()
        post.body = []
        post.save()
        self.remove(cms, key)
        assert Image.objects.count() == 2

    def test_only_my_own_photos(self, cms):
        key = uuid4()
        upload(cms, key)
        self.remove(logged_in(writer("add_page")), key)
        assert Image.objects.count() == 1


class TestPost:
    @pytest.fixture
    def ids(self, cms):
        return [upload(cms, file=photo(color)).json()["id"] for color in ("red", "green", "blue")]

    def test_draft_with_text_and_gallery(self, cms, blog, author, ids):
        post = created(send_post(cms, blog, ids[::-1], text="First <b>line</b>\nsecond\n\nNew paragraph"))
        assert (post.live, post.title, post.slug, post.owner) == (False, "Today", "today", author)
        assert post.visible_date_is_automatic
        [overview] = post.body.raw_data
        paragraph, gallery = overview["value"]
        assert paragraph["value"] == ("<p>First &lt;b&gt;line&lt;/b&gt;<br/>second</p><p>New paragraph</p>")
        assert [item["value"]["image"] for item in gallery["value"]["gallery"]] == ids[::-1]
        assert post.latest_revision.user == author
        receipt = UploadReceipt.objects.get(image=None)
        assert (receipt.post_id, receipt.draft_id) == (post.pk, post.latest_revision_id)

    def test_one_photo_is_no_gallery(self, cms, blog, ids):
        [overview] = created(send_post(cms, blog, ids[:1])).body.raw_data
        assert [(block["type"], block["value"]) for block in overview["value"]] == [("image", ids[0])]

    def test_publish(self, cms, blog, ids, client):
        response = send_post(cms, blog, ids, publish=True)
        post = created(response)
        assert post.live
        assert set(post.gallery_images.values_list("pk", flat=True)) == set(ids)
        done = cms.get(response.json()["url"]).content.decode()
        assert "Your post is published" in done
        assert f'href="{post.url}"' in done
        assert f'href="{reverse("wagtailadmin_pages:edit", args=[post.pk])}"' in done
        assert client.get(post.url).status_code == 200

    def test_every_evening_may_be_called_today(self, cms, blog, ids):
        slugs = [created(send_post(cms, blog, ids)).slug for _ in range(3)]
        assert slugs == ["today", "today-2", "today-3"]

    def test_a_slug_that_only_a_draft_has_is_taken(self, cms, blog, ids):
        post = created(send_post(cms, blog, ids, title="Something", publish=True))
        post.slug = "today"
        post.save_revision()
        assert created(send_post(cms, blog, ids)).slug == "today-2"

    @pytest.mark.parametrize(
        ("title", "slug"), [("🎈", "photos"), ("Müllers Garten", "müllers-garten"), ("x" * 255, "x" * 245)]
    )
    def test_slugs_of_unusual_titles(self, cms, blog, ids, title, slug):
        assert created(send_post(cms, blog, ids, title=title)).slug == slug

    def test_without_unicode_slugs(self, cms, blog, ids, settings):
        settings.WAGTAIL_ALLOW_UNICODE_SLUGS = False
        assert created(send_post(cms, blog, ids, title="Müllers Garten")).slug == "mullers-garten"

    def test_without_a_title_the_post_is_named_after_the_day(self, cms, blog, ids, mocker):
        mocker.patch.object(photos.timezone, "localdate", return_value=timezone.datetime(2026, 12, 29).date())
        assert created(send_post(cms, blog, ids, title=" ")).title == "Dec. 29, 2026"
        with translation.override("de"):
            assert photos.default_title() == "29. Dezember 2026"

    def test_repeating_creates_one_post(self, cms, blog, ids):
        key = str(uuid4())
        first = created(send_post(cms, blog, ids, key=key))
        assert created(send_post(cms, blog, ids, key=key)) == first
        assert not first.live
        # The answer to the draft got lost, and then the person chose to publish.
        published = created(send_post(cms, blog, ids, key=key, publish=True))
        assert published == first and published.live
        assert created(send_post(cms, blog, ids, key=key, publish=True)) == first
        assert Post.objects.count() == 1

    def not_published(self, client, response):
        """The person comes to a page that says so, and nothing has become public."""
        post = created(response)
        assert not post.live
        html = client.get(response.json()["url"]).content.decode()
        assert "Your post is not public" in html
        assert "Your draft is saved" not in html
        assert "in the meantime" in html
        assert reverse("wagtailadmin_pages:edit", args=[post.pk]) in html
        return True

    @pytest.mark.parametrize("change", [True, False], ids=["changed", "unchanged"])
    def test_a_publication_is_not_repeated_after_somebody_took_the_post_offline(self, cms, blog, ids, change):
        key = str(uuid4())
        post = created(send_post(cms, blog, ids, key=key, publish=True))
        post.unpublish()
        if change:
            post.title = "Not for everybody yet"
            post.save_revision()
        assert self.not_published(cms, send_post(cms, blog, ids, key=key, publish=True))
        assert Post.objects.count() == 1

    @pytest.mark.parametrize("publish_first", [True, False])
    def test_a_draft_that_somebody_else_has_changed_is_not_published(self, cms, blog, ids, publish_first):
        key = str(uuid4())
        post = created(send_post(cms, blog, ids, key=key))
        if publish_first:  # and take it offline again
            post.latest_revision.publish()
            post.refresh_from_db()
            post.unpublish()
        else:
            post.title = "Not for everybody yet"
            post.save_revision()
        assert self.not_published(cms, send_post(cms, blog, ids, key=key, publish=True))

    def test_a_draft_that_somebody_else_has_published_is_simply_there(self, cms, blog, ids):
        key = str(uuid4())
        post = created(send_post(cms, blog, ids, key=key))
        post.title = "Better"
        post.save_revision().publish()
        response = send_post(cms, blog, ids, key=key, publish=True)
        assert created(response).title == "Better"
        assert "Your post is published" in cms.get(response.json()["url"]).content.decode()

    def test_a_locked_draft_stays_one(self, blog, admin_user):
        writes = logged_in(writer("add_page", "publish_page"))
        ids, key = [upload(writes).json()["id"]], str(uuid4())
        post = created(send_post(writes, blog, ids, key=key))
        post.locked, post.locked_by, post.locked_at = True, admin_user, timezone.now()
        post.save()
        assert self.not_published(writes, send_post(writes, blog, ids, key=key, publish=True))

    def test_who_may_not_publish_any_more_reads_that(self, blog, author, cms, ids):
        key = str(uuid4())
        created(send_post(cms, blog, ids, key=key))
        GroupPagePermission.objects.filter(permission__codename="publish_page").delete()
        response = send_post(cms, blog, ids, key=key, publish=True)
        html = cms.get(response.json()["url"]).content.decode()
        assert "Your post is not public" in html and "Somebody else has to publish it" in html
        assert "in the meantime" not in html

    def test_a_deleted_post_does_not_come_back(self, cms, blog, ids):
        key = str(uuid4())
        created(send_post(cms, blog, ids, key=key, publish=True)).delete()
        status, answer = errors(send_post(cms, blog, ids, key=key, publish=True))
        assert (status, answer["code"]) == (409, "removed")
        assert Post.objects.count() == 0

    def test_the_key_of_a_photo_is_no_key_for_a_post(self, cms, blog):
        key = uuid4()
        photo_id = upload(cms, key).json()["id"]
        assert errors(send_post(cms, blog, [photo_id], key=str(key)))[0] == 409

    def test_who_may_not_publish_can_save_a_draft(self, blog):
        client = logged_in(writer("add_page"))
        photo_id = upload(client).json()["id"]
        assert client.get(reverse("cast-photos:index")).context["blogs"][0]["can_publish"] is False
        status, answer = errors(send_post(client, blog, [photo_id], publish=True))
        assert (status, answer["code"]) == (403, "permission_denied")
        assert Post.objects.count() == 0, "nothing is left of the attempt"
        response = send_post(client, blog, [photo_id])
        assert not created(response).live
        done = client.get(response.json()["url"]).content.decode()
        assert "Your draft is saved" in done and "Somebody else has to publish it" in done

    def test_a_foreign_blog_is_refused(self, blog, site):
        other = BlogFactory(owner=blog.owner, title="Other", slug="other", parent=site.root_page)
        client = logged_in(writer("add_page", page=other))
        photo_id = upload(client).json()["id"]
        assert errors(send_post(client, blog, [photo_id]))[0] == 403

    def test_a_photo_that_is_gone_is_named(self, cms, blog, ids):
        Image.objects.get(pk=ids[1]).delete()
        status, answer = errors(send_post(cms, blog, ids))
        assert (status, list(answer["errors"])) == (400, ["photos.1"])
        assert Post.objects.count() == 0

    def test_a_post_needs_a_photo(self, cms, blog):
        assert errors(send_post(cms, blog, []))[0] == 400

    def test_the_done_page_is_for_people_who_may_edit(self, cms, blog, ids, admin_user):
        post = created(send_post(cms, blog, ids))
        url = reverse("cast-photos:done", args=[post.pk])
        assert logged_in(writer("add_page")).get(url).status_code in (302, 403)
        Site.objects.all().delete()
        post.save_revision().publish()
        assert b"View post" not in logged_in(admin_user).get(url).content


def test_a_receipt_outlives_its_post(author, post):
    receipt = UploadReceipt.objects.create(user=author, key=uuid4(), post=post, draft=post.latest_revision)
    assert str(receipt) == str(receipt.key)
    post.delete()
    receipt.refresh_from_db()
    assert receipt.post is None


@pytest.mark.parametrize("supported", [True, False])
def test_the_page_editor_gets_the_button_for_several_photos(cms, post, admin_user, mocker, supported):
    if not supported:
        mocker.patch("cast.views.photos.get_image_model", return_value=object)
    html = logged_in(admin_user).get(reverse("wagtailadmin_pages:edit", args=[post.pk])).content.decode()
    assert ('id="cast-gallery-upload"' in html) is supported
    assert "cast.blocks.GalleryBlock" in html
    assert "cast/js/wagtail/gallery-upload.js" in html


def test_a_site_can_turn_the_page_and_the_button_off(cms, author, blog, post, settings):
    start, index = reverse("wagtailadmin_home"), reverse("cast-photos:index")
    assert f'"url": "{index}"' in cms.get(start).content.decode()

    settings.CAST_POST_PHOTOS = False

    assert index not in cms.get(start).content.decode()
    edit = logged_in(writer("add_page", "change_page")).get(reverse("wagtailadmin_pages:edit", args=[post.pk]))
    assert edit.status_code == 200
    assert 'id="cast-gallery-upload"' not in edit.content.decode()
    assert cms.get(index).status_code == 404
    assert cms.get(reverse("cast-photos:done", args=[post.pk])).status_code == 404
    assert upload(cms).status_code == 404
    assert cms.post(REMOVE).status_code == 404
    assert send_post(cms, blog, []).status_code == 404
    assert not Image.objects.exists()
