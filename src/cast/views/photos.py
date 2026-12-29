"""Many photos from a phone: a page of the CMS that makes a post of them, and the uploads of galleries.

The browser sends one request per photo and one for the post, each with a key of its own. If an answer
gets lost it repeats the request, and ``UploadReceipt`` keeps that from storing or publishing anything twice.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from datetime import timedelta
from functools import wraps
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import escape, linebreaks
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET
from rest_framework import serializers, status
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import APIException
from rest_framework.request import Request
from rest_framework.response import Response
from wagtail.images import get_image_model
from wagtail.images.forms import get_image_form
from wagtail.images.models import Image
from wagtail.images.widgets import AdminImageChooser
from wagtail.models import Collection, Page, ReferenceIndex

from .. import appsettings
from ..api.editor.errors import EditorFlatError, EditorValidationError
from ..api.editor.media import EditorImageListCreateView, usable_image_collections
from ..api.editor.parsers import EditorJSONParser
from ..api.editor.serializers import PAGE_TEXT_MAX_LENGTH, PostCreateSerializer
from ..api.editor.views import EditorAPIView, PostEditorMixin, page_write_database
from ..gallery_tokens import MAX_GALLERY_IMAGES
from ..image_conversion import get_job
from ..media_permissions import get_image_permission_policy
from ..models import Blog, ConversionJob, Post, UploadReceipt
from ..models.image_renditions import get_used_image_types
from ..post_media import media_ids_from_body
from ..rendition_tasks import queue_draft_renditions
from ..renditions import is_left_to_worker

# Nobody repeats the upload of a photo after this time.
RECEIPT_AGE = timedelta(days=7)


class AlreadyStored(Exception):
    """A request with this key was answered before, or is being answered right now."""


def claim(user: Any, key: UUID) -> UploadReceipt:
    """Take a key until the end of the transaction. A second request with this key waits for the first."""
    try:
        with transaction.atomic():
            receipt = UploadReceipt.objects.create(user=user, key=key)
    except IntegrityError:
        raise AlreadyStored from None
    # The key of a post stays, even after the post was deleted: a tab that is still open must not bring it back.
    old = UploadReceipt.objects.filter(user=user, created_at__lt=timezone.now() - RECEIPT_AGE)
    old.filter(image__isnull=False).delete()
    return receipt


def check_account(data: dict[str, Any], user: Any) -> None:
    """Refuse to go on with what another account began.

    After a new login in another tab the page gets a valid token for whoever is logged in now.
    """
    if data.get("account", str(user.pk)) != str(user.pk):
        raise EditorFlatError(
            "other_account",
            _("You are logged in with another account than the one that began this."),
            status_code=status.HTTP_409_CONFLICT,
        )


def may_choose(user: Any, image: Image) -> bool:
    choosable = get_image_permission_policy().instances_user_has_permission_for(user, "choose")
    return choosable.filter(pk=image.pk).exists()


def photos_are_offered() -> bool:
    """Tell whether this site has the page and the uploads of galleries. Posts refer to Wagtail's own image model."""
    return appsettings.CAST_POST_PHOTOS and get_image_model() is Image


def if_photos_are_turned_on(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """Answer 404 on a site that sets ``CAST_POST_PHOTOS`` to ``False``."""

    @wraps(view)
    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not appsettings.CAST_POST_PHOTOS:
            raise Http404
        return view(request, *args, **kwargs)

    return wrapped


def photo_collections(user: Any) -> list[Collection]:
    """The collections for new photos, the one of the user's last upload first."""
    if get_image_model() is not Image:
        return []  # Posts refer to Wagtail's own image model.
    collections = list(usable_image_collections(user))
    if len(collections) > 1:
        last = Image.objects.filter(uploaded_by_user=user).order_by("-pk").values_list("collection", flat=True).first()
        collections.sort(key=lambda collection: collection.pk != last)
    return collections


def photo_blogs(user: Any) -> list[dict[str, Any]]:
    """The blogs and podcasts in which this user may write posts, the one of the user's last post first."""
    blogs = [
        blog
        for blog in Blog.objects.order_by("title").specific()
        if Post in blog.creatable_subpage_models() and blog.permissions_for_user(user).can_add_subpage()
    ]
    if len(blogs) > 1 and (last := Post.objects.filter(owner=user).order_by("-pk").first()):
        blogs.sort(key=lambda blog: not last.is_child_of(blog))
    return [
        {
            "id": blog.pk,
            "title": blog.get_admin_display_title(),
            "can_publish": blog.permissions_for_user(user).can_publish_subpage(),
        }
        for blog in blogs
    ]


def photo_texts() -> dict[str, str]:
    """What the scripts say. ``%s`` is a number, the text of a single photo ends with ``_one``."""
    return {
        "chosen": _("%s photos chosen"),
        "chosen_one": _("1 photo chosen"),
        "uploading": _("%s photos still uploading"),
        "uploading_one": _("1 photo still uploading"),
        "uploaded": _("%s photos uploaded"),
        "uploaded_one": _("1 photo uploaded"),
        "known": _("%s photos had already been chosen"),
        "known_one": _("1 photo had already been chosen"),
        "missing": _("%s photos are missing"),
        "missing_one": _("1 photo is missing"),
        "add": _("Add more photos"),
        "remove": _("Remove %s"),
        "removed": _("%s was removed"),
        "is_waiting": _("waiting"),
        "is_uploading": _("uploading"),
        "is_done": _("uploaded"),
        "is_failed": _("not uploaded"),
        "network": _("The connection was interrupted."),
        "server": _("The server could not store the photo."),
        "forbidden": _("You are not allowed to upload images. An administrator can change this."),
        "forbidden_post": _("You are not allowed to do this in this blog. An administrator can change this."),
        "logged_out": _("You have been logged out. Log in again in another tab, then try again here."),
        "other_account": _(
            "Another account is logged in now. Log out in another tab, log in there with the account "
            "you began with, then try again here. Your photos and your text are still here."
        ),
        "log_in": _("Log in in a new tab"),
        "retry": _("Try again"),
        "publish": _("Publish"),
        "publish_without": _("Publish without %s photos"),
        "publish_without_one": _("Publish without 1 photo"),
        "draft": _("Save as draft"),
        "draft_without": _("Save without %s photos"),
        "draft_without_one": _("Save without 1 photo"),
        "publish_later": _("The post will be published as soon as all photos are uploaded."),
        "draft_later": _("The draft will be saved as soon as all photos are uploaded."),
        "interrupted": _("Some photos are missing, so nothing has been saved yet."),
        "sending": _("One moment, the post is being saved …"),
        "choose_first": _("Choose at least one photo first."),
        "unclear": _(
            "There was no answer from the server. Your photos and your text are still here. "
            "Try again; the post will not be created twice."
        ),
        "lost": _("This photo had not been uploaded when the page was loaded again. Choose it again."),
        "discard": _("Do you want to discard the text and the choice of photos?"),
        "discard_unclear": _(
            "The post may have been saved or published already. Look at the list of pages first. "
            "Do you want to start over here?"
        ),
        "gallery_add": _("Add several photos"),
        "gallery_done": _("%s photos added to the gallery"),
        "gallery_done_one": _("1 photo added to the gallery"),
        "gallery_held": _("The photos will be added to the gallery together, in the right order."),
        "gallery_without": _("Add without %s photos"),
        "gallery_without_one": _("Add without 1 photo"),
        "gallery_unsaved": _("%s photos are not in the gallery yet. Do you want to save without them?"),
        "gallery_unsaved_one": _("1 photo is not in the gallery yet. Do you want to save without it?"),
    }


def photo_script_options() -> dict[str, Any]:
    """What the scripts need to know for uploads, on the page and in the page editor."""
    return {
        "page_url": reverse("cast-photos:index"),
        "upload_url": reverse("cast-photos:upload"),
        "login_url": reverse("wagtailadmin_login"),
        # Wagtail 7.0 has no function for it.
        "accept": "image/*,.heic,.heif,.avif",
        "texts": photo_texts(),
    }


@require_GET
def post_photos(request: HttpRequest) -> HttpResponse:
    """The page: choose photos, write a few words, publish."""
    file_field = get_image_form(get_image_model())().fields["file"]
    context = {
        "blogs": photo_blogs(request.user),
        "collections": photo_collections(request.user),
        "default_title": default_title(),
        "title_max_length": PAGE_TEXT_MAX_LENGTH,
        "options": {
            **photo_script_options(),
            "account": str(request.user.pk),
            "remove_url": reverse("cast-photos:remove"),
            "post_url": reverse("cast-photos:post"),
            "max_size": file_field.max_upload_size,
            "too_big": file_field.error_messages["file_too_large_unknown_size"],
        },
    }
    return render(request, "cast/photos/post.html", context)


@require_GET
def photos_posted(request: HttpRequest, post_id: int) -> HttpResponse:
    """The way on after a post was made of the photos."""
    post = get_object_or_404(Post, pk=post_id).specific
    permissions = post.permissions_for_user(request.user)
    if not permissions.can_edit():
        raise PermissionDenied
    context = {
        "post": post,
        "url": post.get_url(request),
        "can_publish": permissions.can_publish(),
        "not_published": "publish" in request.GET and not post.live,
        "conversion": photo_conversion(post),
    }
    return render(request, "cast/photos/done.html", context)


def photo_conversion(post: Post) -> dict[str, Any] | None:
    """How far the conversion service is with the photos of a post. ``None``: there is nothing to tell."""
    using = post._state.db
    ids = media_ids_from_body(post, post.body, using=using).get("gallery", set())
    images = Image.objects.using(using).filter(pk__in=ids)
    jobs = [job for image in images if (job := get_job(image)) is not None]
    if not jobs:
        return None
    states = [job.state for job in jobs]
    return {
        "waiting": states.count(ConversionJob.State.WAITING),
        "running": states.count(ConversionJob.State.RUNNING),
        "failed": states.count(ConversionJob.State.FAILED),
        "ready": len(ids) - len(jobs),
        "errors": sorted({job.error_text for job in jobs if job.state == ConversionJob.State.FAILED}),
    }


def default_title() -> str:
    return date_format(timezone.localdate(), "DATE_FORMAT")


class KeySerializer(serializers.Serializer):
    key = serializers.UUIDField()
    # Who began this. The page editor knows it only after the first photo.
    account = serializers.CharField(required=False)


class PhotoUploadView(EditorImageListCreateView):
    """Store one photo like the editor API, with the same form, permissions and checks."""

    authentication_classes = (SessionAuthentication,)
    http_method_names = ["post"]

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = KeySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        check_account(serializer.validated_data, request.user)
        self.key = serializer.validated_data["key"]
        receipts = UploadReceipt.objects.filter(user=request.user, key=self.key)
        if not receipts.exists():
            try:
                return super().post(request, *args, **kwargs)
            except AlreadyStored:
                pass
        image = receipts.get().image
        # Since then somebody may have moved it to a collection that this person cannot see.
        if image is None or not may_choose(request.user, image):
            message = _("This photo is no longer in the library.")
            raise EditorFlatError("removed", message, status_code=status.HTTP_409_CONFLICT)
        return self._created(image, request.user)

    def _get_collection(self, request: Request) -> Collection:
        collections = photo_collections(request.user)
        if collections and "collection" not in request.data:
            return collections[0]
        return super()._get_collection(request)

    def _ingest(self, form: Any) -> Any:
        return super()._ingest(_FormWithReceipt(form, self.request.user, self.key))

    def _created(self, image: Any, user: Any) -> Response:
        if is_left_to_worker(image.file.name):
            # Publishing 30 photos at once would take minutes without a worker. Here each photo takes its
            # share while the person is still writing.
            queue_draft_renditions(image, {"gallery"}, image._state.db)
        data: dict[str, Any] = {"id": image.pk}
        if self.request.data.get("chooser"):
            data["chooser"] = AdminImageChooser().get_value_data(image)
            data["account"] = str(user.pk)
        return Response(data, status=status.HTTP_201_CREATED)


class _FormWithReceipt:
    """Store the image and its receipt in one transaction."""

    def __init__(self, form: Any, user: Any, key: UUID) -> None:
        self.form, self.instance, self.user, self.key = form, form.instance, user, key

    def save(self) -> Any:
        receipt = claim(self.user, self.key)
        receipt.image = self.form.save()
        receipt.save(update_fields=["image"])
        return receipt.image


class PhotoRemoveView(EditorAPIView):
    """Delete a photo that was taken out again before it became part of a post."""

    authentication_classes = (SessionAuthentication,)
    parser_classes = (EditorJSONParser,)
    required_scopes = {"POST": "write"}

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = KeySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        check_account(serializer.validated_data, request.user)
        key = serializer.validated_data["key"]
        image = None
        try:
            # The upload may still be on its way. With this receipt it stores nothing.
            claim(request.user, key)
        except AlreadyStored:
            receipt = UploadReceipt.objects.get(user=request.user, key=key)
            if receipt.post_id is None:
                image = receipt.image
        if (
            image is not None
            and get_image_permission_policy().user_has_permission_for_instance(request.user, "delete", image)
            and not ReferenceIndex.get_references_to(image).exists()
            and not get_used_image_types(image)
        ):
            image.delete()
        return Response({})


class PhotoPostSerializer(KeySerializer):
    account = serializers.CharField()
    parent = serializers.IntegerField()
    title = serializers.CharField(max_length=PAGE_TEXT_MAX_LENGTH, allow_blank=True)
    text = serializers.CharField(allow_blank=True)
    photos = serializers.ListField(child=serializers.IntegerField(), allow_empty=False, max_length=MAX_GALLERY_IMAGES)
    publish = serializers.BooleanField()


class PhotoPostView(PostEditorMixin, EditorAPIView):
    """Make a post of uploaded photos like the editor API, and publish it if asked to.

    A key stands for the version that the person has confirmed. It creates one post and publishes it at most
    once. The person may still publish what was saved as a draft first, as long as nobody has changed it.
    """

    authentication_classes = (SessionAuthentication,)
    parser_classes = (EditorJSONParser,)
    required_scopes = {"POST": "write"}

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = PhotoPostSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        check_account(data, request.user)
        with transaction.atomic(using=page_write_database()):
            try:
                receipt = claim(request.user, data["key"])
            except AlreadyStored:
                receipt = UploadReceipt.objects.select_for_update().get(user=request.user, key=data["key"])
                if receipt.post_id is None or receipt.image_id is not None:
                    message = _("This post was deleted in the meantime.")
                    raise EditorFlatError("removed", message, status_code=status.HTTP_409_CONFLICT) from None
                if data["publish"]:
                    # The post exists, whatever keeps it from being published now. The next page tells.
                    with suppress(APIException):
                        self._publish_draft(receipt, request)
            else:
                receipt.post = self._create_post(data, request.user)
                receipt.draft = receipt.post.latest_revision
                receipt.save(update_fields=["post", "draft"])
                # From now on the photos belong to the post, and nobody may remove them with their keys.
                UploadReceipt.objects.filter(user=request.user, image__in=data["photos"]).update(post=receipt.post)
                if data["publish"]:
                    self._publish_draft(receipt, request)
        url = reverse("cast-photos:done", args=(receipt.post_id,))
        return Response({"url": f"{url}?publish" if data["publish"] else url}, status=status.HTTP_201_CREATED)

    def _publish_draft(self, receipt: UploadReceipt, request: Request) -> None:
        """Publish the version of the receipt, unless that has happened or the post is another one by now."""
        # The lock stays until the end of the transaction, so nobody changes the post in between.
        post = Post.objects.select_for_update().get(pk=receipt.post_id)
        if receipt.draft_id is None or receipt.draft_id != post.latest_revision_id or post.first_published_at:
            return
        self._publish(post.pk, request)
        receipt.draft = None
        receipt.save(update_fields=["draft"])

    def _create_post(self, data: dict[str, Any], user: Any) -> Post:
        choosable = get_image_permission_policy().instances_user_has_permission_for(user, "choose")
        found = set(choosable.filter(pk__in=data["photos"]).values_list("pk", flat=True))
        if len(found) < len(data["photos"]):
            message = _("This photo is no longer in the library.")
            raise EditorValidationError(
                {
                    f"photos.{index}": [{"code": "not_found", "message": message}]
                    for index, photo in enumerate(data["photos"])
                    if photo not in found
                }
            )
        overview: list[dict[str, Any]] = []
        if text := data["text"].strip():
            # Wagtail's rich text knows only the closed form.
            html = linebreaks(escape(text)).replace("<br>", "<br/>")
            overview.append({"type": "paragraph", "value": html})
        photos = [{"id": photo} for photo in data["photos"]]
        if len(photos) == 1:
            overview.append({"type": "image", "value": photos[0]})
        else:
            overview.append({"type": "gallery", "value": photos})
        serializer = PostCreateSerializer(
            data={
                "parent": {"id": data["parent"]},
                "title": data["title"].strip() or default_title(),
                "overview": overview,
            }
        )
        serializer.is_valid(raise_exception=True)
        return self._create_page(serializer.validated_data, user, finish=lambda page, revision, user: page)

    def _new_slug(self, parent: Any, data: dict[str, Any]) -> str:
        """The first free slug: every second evening is called “Today”."""
        allow_unicode = getattr(settings, "WAGTAIL_ALLOW_UNICODE_SLUGS", True)
        # Leave room for a number. Nothing remains of a title that is a smiley.
        base = slugify(data["title"], allow_unicode=allow_unicode)[: PAGE_TEXT_MAX_LENGTH - 10] or "photos"
        siblings = Page.objects.using(page_write_database(parent)).child_of(parent)
        taken = {
            slug
            for slugs in siblings.filter(
                Q(slug__startswith=base) | Q(latest_revision__content__slug__startswith=base)
            ).values_list("slug", "latest_revision__content__slug")
            for slug in slugs
        }
        slug, number = base, 1
        while slug in taken:
            number += 1
            slug = f"{base}-{number}"
        return slug
