from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from copy import copy
from pathlib import PurePosixPath
from typing import Any, Protocol, cast
from urllib.parse import urlsplit, urlunsplit

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connections, router, transaction
from django.db.models import BigIntegerField, Count, Exists, F, OuterRef, Q, QuerySet, Subquery, Value, Window
from django.db.models.functions import Coalesce, Mod, RowNumber
from django.http import HttpResponse, HttpResponseBase
from django.urls import NoReverseMatch, reverse
from rest_framework import status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response
from taggit.models import Tag
from taggit.utils import edit_string_for_tags
from wagtail.images import get_image_model
from wagtail.images.forms import get_image_form
from wagtail.models import Collection

from ... import appsettings
from ...file_replacement import FileReplacementConflict
from ...forms import AudioForm, get_video_form
from ...media_ingest import (
    AUDIO_FILE_FIELDS,
    IngestPolicy,
    MediaIngestCleanupFailed,
    MediaIngestError,
    MediaProbeFailed,
    MediaProbeTimeout,
    MediaUploadInProgress,
    cleanup_new_media_object,
    editor_policy,
    ingest_upload,
    upload_lock,
)
from ...media_permissions import audio_permission_policy, get_image_permission_policy, video_permission_policy
from ...models import Audio, Video
from ...views.audio import pages_using_audio
from ..pagination import StandardResultsSetPagination
from .errors import EditorFlatError, EditorNotFound, EditorPermissionDenied, EditorValidationError
from .parsers import EditorJSONParser
from .scopes import is_drafts_only
from .views import EditorAPIView

logger = logging.getLogger(__name__)


EDITOR_MEDIA_PROBE_SECONDS = appsettings.CAST_SETTING_REGISTRY["CAST_EDITOR_MEDIA_PROBE_SECONDS"].default
EDITOR_MEDIA_UPLOAD_LOCK_SECONDS = appsettings.CAST_SETTING_REGISTRY["CAST_EDITOR_MEDIA_UPLOAD_LOCK_SECONDS"].default


class CollectionMemberForm(Protocol):
    fields: dict[str, Any]

    def is_valid(self) -> bool: ...  # pragma: no cover

    def save(self, commit: bool = ...) -> Any: ...  # pragma: no cover

    def save_m2m(self) -> None: ...  # pragma: no cover


class CollectionMemberFormClass(Protocol):
    def __call__(
        self, *args: Any, instance: Any, user: Any, **kwargs: Any
    ) -> CollectionMemberForm: ...  # pragma: no cover


class CollectionMediaPermissionPolicy(Protocol):
    def collections_user_has_permission_for(
        self, user: Any, action: str
    ) -> QuerySet[Collection]: ...  # pragma: no cover

    def user_has_permission_for_instance(self, user: Any, action: str, instance: Any) -> bool: ...  # pragma: no cover


def _relative_field_url(field: Any) -> str | None:
    if not field:
        return None
    try:
        url = field.url
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc:
        return urlunsplit(("", "", parsed.path, parsed.query, parsed.fragment))
    return url


def _collection_ref(obj: Any) -> dict[str, Any] | None:
    collection = getattr(obj, "collection", None)
    if collection is None:
        return None
    return {"id": collection.id, "name": collection.name}


def _tag_names(obj: Any) -> list[str]:
    return [tag.name for tag in obj.tags.all()]


def _can_edit(user: Any, obj: Any, *, policy: CollectionMediaPermissionPolicy) -> bool:
    return bool(policy.user_has_permission_for_instance(user, "change", obj))


def _edit_url(user: Any, obj: Any, *, policy: CollectionMediaPermissionPolicy, route_name: str) -> str | None:
    if not _can_edit(user, obj, policy=policy):
        return None
    try:
        return reverse(route_name, args=[obj.pk])
    except NoReverseMatch:
        return None


def serialize_image(image: Any, *, user: Any) -> dict[str, Any]:
    return {
        "id": image.id,
        "type": image._meta.label,
        "title": image.title,
        "file": _relative_field_url(image.file),
        "width": image.width,
        "height": image.height,
        "collection": _collection_ref(image),
        "tags": _tag_names(image),
        "edit_url": _edit_url(user, image, policy=get_image_permission_policy(), route_name="wagtailimages:edit"),
    }


def audio_metadata_revision(audio: Audio) -> str:
    """Hash of what editors enter for an audio. Adding a file format does not change it."""
    chapters = [
        [str(mark.start), mark.title, mark.link or "", mark.image or ""]
        for mark in sorted(audio.chaptermarks.all(), key=lambda mark: mark.start)
    ]
    state = [audio.title or "", audio.subtitle or "", audio.transcript_diarization_mode, chapters]
    return hashlib.sha256(json.dumps(state).encode()).hexdigest()


def audio_files_revision(audio: Audio) -> str:
    """Hash of which files an audio has. Any file that is added, replaced or removed changes it.

    Every upload gets a name that no file had before, so the names are enough and the storage is not asked.
    """
    files = [[name, field.name] for name, field in audio.uploaded_audio_files]
    return hashlib.sha256(json.dumps(files).encode()).hexdigest()


def refuse_other_files(audio: Audio, base_files_revision: Any) -> None:
    """Keep what belongs to one recording from another one. The caller holds the lock of the audio row."""
    if base_files_revision != audio_files_revision(audio):
        raise EditorFlatError(
            "audio_changed",
            "The files of the audio changed since the submitted revision.",
            status_code=status.HTTP_409_CONFLICT,
        )


def serialize_audio(audio: Audio, *, user: Any) -> dict[str, Any]:
    return {
        "id": audio.id,
        "type": audio._meta.label,
        "title": audio.title,
        "subtitle": audio.subtitle,
        "transcript_diarization_mode": audio.transcript_diarization_mode,
        "chaptermarks": audio.chapters_as_text,
        "metadata_revision": audio_metadata_revision(audio),
        "files_revision": audio_files_revision(audio),
        "chaptermarks_outdated_since": audio.chapters_outdated_since,
        "transcript_outdated_since": audio.transcript.outdated_since if hasattr(audio, "transcript") else None,
        "file_formats": audio.file_formats,
        "mp3": _relative_field_url(audio.mp3),
        "m4a": _relative_field_url(audio.m4a),
        "oga": _relative_field_url(audio.oga),
        "opus": _relative_field_url(audio.opus),
        "collection": _collection_ref(audio),
        "tags": _tag_names(audio),
        "edit_url": _edit_url(user, audio, policy=audio_permission_policy, route_name="castaudio:edit"),
    }


def serialize_video(video: Video, *, user: Any) -> dict[str, Any]:
    return {
        "id": video.id,
        "type": video._meta.label,
        "title": video.title,
        "original": _relative_field_url(video.original),
        "poster": _relative_field_url(video.poster),
        "collection": _collection_ref(video),
        "tags": _tag_names(video),
        "edit_url": _edit_url(user, video, policy=video_permission_policy, route_name="castvideo:edit"),
    }


def _ancestor_paths(collection: Collection) -> list[str]:
    return [collection.path[:depth] for depth in range(collection.steplen, len(collection.path), collection.steplen)]


def _collection_item(collection: Collection, ancestors_by_path: dict[str, Collection]) -> dict[str, Any]:
    ancestor_objects = [ancestors_by_path[path] for path in _ancestor_paths(collection) if path in ancestors_by_path]
    ancestors = [{"id": ancestor.id, "name": ancestor.name} for ancestor in ancestor_objects]
    names = [ancestor["name"] for ancestor in ancestors] + [collection.name]
    return {
        "id": collection.id,
        "name": collection.name,
        "breadcrumb": " / ".join(names),
        "ancestors": ancestors,
    }


def _reject_unsupported_query_params(request: Request, allowed: set[str]) -> None:
    unsupported = sorted(set(request.query_params) - allowed)
    if unsupported:
        raise EditorValidationError(
            {
                name: [
                    {
                        "code": "unsupported_parameter",
                        "message": f"Query parameter {name!r} is not supported.",
                    }
                ]
                for name in unsupported
            }
        )


def _parse_collection_id(value: Any) -> int:
    try:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise TypeError
        collection_id = int(value)
    except (TypeError, ValueError):
        raise EditorValidationError(
            {"collection": [{"code": "invalid", "message": "Collection must be an integer ID."}]}
        )
    if collection_id < 1 or str(value) != str(collection_id):
        raise EditorValidationError(
            {"collection": [{"code": "invalid", "message": "Collection must be an integer ID."}]}
        )
    return collection_id


def usable_image_collections(user: Any) -> QuerySet[Collection]:
    image_permission_policy = get_image_permission_policy()
    addable = image_permission_policy.collections_user_has_permission_for(user, "add")
    choosable = image_permission_policy.collections_user_has_permission_for(user, "choose")
    return addable.filter(pk__in=choosable.values("pk")).order_by("path", "id")


def _usable_owned_media_collections(user: Any, *, policy: CollectionMediaPermissionPolicy) -> QuerySet[Collection]:
    return policy.collections_user_has_permission_for(user, "add").order_by("path", "id")


def _resolve_collection(request: Request, usable: QuerySet[Collection]) -> Collection:
    supplied = request.data.get("collection")
    if "collection" in request.data:
        collection_id = _parse_collection_id(supplied)
        collection = usable.filter(pk=collection_id).first()
        if collection is None:
            raise EditorValidationError(
                {
                    "collection": [
                        {
                            "code": "collection_permission_denied",
                            "message": "Collection is not available for this upload.",
                        }
                    ]
                }
            )
        return collection

    collections = list(usable[:2])
    if not collections:
        raise EditorFlatError(
            "no_upload_collection", "No upload collection is available.", status_code=status.HTTP_403_FORBIDDEN
        )
    if len(collections) > 1:
        raise EditorValidationError(
            {"collection": [{"code": "ambiguous", "message": "Select a collection for this upload."}]}
        )
    return collections[0]


def _form_errors(form: Any) -> dict[str, list[dict[str, str]]]:
    errors: dict[str, list[dict[str, str]]] = {}
    error_data = form.errors.as_data()
    for field, field_errors in error_data.items():
        key = "non_field_errors" if field == "__all__" else field
        errors[key] = []
        for error in field_errors:
            code = error.code or "invalid"
            message = "; ".join(error.messages)
            errors[key].append({"code": code, "message": message})
    return errors


_cleanup_media_object = cleanup_new_media_object


def _flat_error(code: str, detail: str, *, http_status: int) -> Response:
    return Response({"code": code, "detail": detail}, status=http_status)


MAX_EDITOR_MEDIA_TAG_FILTERS = 20


class EditorMediaListMixin:
    pagination_class = StandardResultsSetPagination
    allowed_query_params = {"q", "tag", "page", "pageSize", "format"}
    serializer_func: Callable[..., dict[str, Any]]

    def _paginate(self, queryset: QuerySet, request: Request) -> Response:
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, request, view=self)
        assert page is not None
        data = [self.serializer_func(obj, user=request.user) for obj in page]
        return paginator.get_paginated_response(data)

    def _apply_tags(self, queryset: QuerySet, request: Request) -> QuerySet:
        tags = dict.fromkeys(request.query_params.getlist("tag"))
        if len(tags) > MAX_EDITOR_MEDIA_TAG_FILTERS:
            raise EditorValidationError(
                {
                    "tag": [
                        {"code": "too_many", "message": f"Use at most {MAX_EDITOR_MEDIA_TAG_FILTERS} distinct tags."}
                    ]
                }
            )
        for tag in tags:
            queryset = queryset.filter(tags__name=tag)
        return queryset


def _uploaded_files(request: Request) -> list[Any]:
    """Every file of the request, whatever its field is called."""
    return [upload for _field, uploads in request.FILES.lists() for upload in uploads]


def _refuse_several_files(uploads: Sequence[Any], message: str) -> None:
    """Refuse a request with more files than one object can take, instead of storing only one of them."""
    if len(uploads) > 1:
        raise EditorValidationError({"non_field_errors": [{"code": "too_many_files", "message": message}]})


class EditorImageListCreateView(EditorMediaListMixin, EditorAPIView):
    required_scopes = {"GET": None, "POST": "write"}
    parser_classes = (MultiPartParser, FormParser)
    serializer_func = staticmethod(serialize_image)

    def _get_collection(self, request: Request) -> Collection:
        """Hook: the collection of the new image."""
        return _resolve_collection(request, usable_image_collections(request.user))

    def _ingest(self, form: Any) -> Any:
        """Hook: store the image of a valid form."""
        return ingest_upload(form, policy=IngestPolicy(probe_seconds=None, file_fields=("file",)))

    def _created(self, image: Any, user: Any) -> Response:
        """Hook: answer that the image is stored."""
        return Response(serialize_image(image, user=user), status=status.HTTP_201_CREATED)

    def get(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        _reject_unsupported_query_params(request, self.allowed_query_params)
        queryset = (
            get_image_permission_policy()
            .instances_user_has_permission_for(request.user, "choose")
            .select_related("collection", "uploaded_by_user")
        )
        q = request.query_params.get("q")
        if q:
            queryset = queryset.filter(title__icontains=q)
        queryset = self._apply_tags(queryset, request).prefetch_related("tags")
        return self._paginate(queryset.order_by("-created_at", "-id"), request)

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        _refuse_several_files(
            _uploaded_files(request),
            "Submit only one image per request; nothing was saved.",
        )
        collection = self._get_collection(request)
        image_model = get_image_model()
        image = image_model(uploaded_by_user=request.user, collection=collection)
        # QueryDict.copy() deep-copies uploads, which fails for disk-backed files.
        form_data = copy(request.data)
        form_data["collection"] = str(collection.pk)
        form_class = get_image_form(image_model)
        form = form_class(form_data, request.FILES, instance=image, user=request.user)
        if not form.is_valid():
            raise EditorValidationError(_form_errors(form))
        image = form.save(commit=False)
        image.uploaded_by_user = request.user
        image.collection = collection
        # Wagtail truncates long stems in upload_to; keep the ingest UUID intact.
        image.file.name = f"image{PurePosixPath(image.file.name).suffix}"
        try:
            image = self._ingest(form)
        except MediaIngestCleanupFailed:
            return _flat_error("cleanup_failed", "Upload cleanup failed.", http_status=500)
        # Permission policies cache grants on the user; reload at publication.
        current_user = get_user_model().objects.using(image._state.db).filter(pk=request.user.pk).first()
        if current_user is None or not usable_image_collections(current_user).filter(pk=image.collection_id).exists():
            if not _cleanup_media_object(image, ("file",)):
                return _flat_error("cleanup_failed", "Upload cleanup failed.", http_status=500)
            return _flat_error("post_save_permission_denied", "Uploaded image is not selectable.", http_status=403)
        return self._created(image, current_user)


AUDIO_UPDATE_FIELDS = ("title", "subtitle", "transcript_diarization_mode", "tags", "chaptermarks")


def _validate_diarization_mode(request: Request) -> None:
    """Validate ``transcript_diarization_mode`` before any file requirement is checked.

    Clients feature-detect diarization support with a file-less request, so a valid
    mode must never be reported at this field path.
    """
    mode = request.data.get("transcript_diarization_mode")
    if mode in (None, "") or mode in Audio.TranscriptDiarizationMode.values:
        return
    choices = ", ".join(Audio.TranscriptDiarizationMode.values)
    raise EditorValidationError(
        {"transcript_diarization_mode": [{"code": "invalid_choice", "message": f"Choose one of: {choices}."}]}
    )


def _submitted_audio_files(request: Request) -> list[str]:
    _refuse_several_files(_uploaded_files(request), "Submit only one audio file.")
    return [field for field in AUDIO_FILE_FIELDS if field in request.FILES]


def _audio_ingest_error_response(exc: MediaIngestError | FileReplacementConflict, audio: Audio) -> Response:
    if isinstance(exc, FileReplacementConflict):
        return _flat_error("media_changed", str(exc), http_status=409)
    if isinstance(exc, MediaIngestCleanupFailed):
        return _flat_error("cleanup_failed", "Upload cleanup failed.", http_status=500)
    if isinstance(exc, MediaProbeTimeout):
        return _flat_error("probe_timeout", "Audio probing exceeded the editor upload budget.", http_status=422)
    if isinstance(exc, MediaProbeFailed):
        logger.exception("Editor audio probing failed for upload title=%r", audio.title)
        return _flat_error("probe_failed", "Audio probing failed.", http_status=422)
    raise exc


class EditorAudioUpdateForm(AudioForm):
    """``AudioForm`` for API PATCH requests that leaves chapter marks alone unless they were sent.

    The admin edit form always submits the current chapter marks, so its "empty field
    means extract from the changed file" rule is safe there. An API client adding a
    format without sending ``chaptermarks`` must not replace or wipe existing marks.
    """

    def __init__(self, *args: Any, sync_chaptermarks: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.sync_chaptermarks = sync_chaptermarks

    def save_chaptermarks(self, audio: Audio) -> None:
        if self.sync_chaptermarks:
            super().save_chaptermarks(audio)

    def chaptermarks_fit_recording(self) -> bool:
        """A client sends marks on purpose, so also the same ones again are meant for the current files."""
        return True


class EditorAudioListCreateView(EditorMediaListMixin, EditorAPIView):
    required_scopes = {"GET": None, "POST": "write"}
    parser_classes = (MultiPartParser, FormParser)
    serializer_func = staticmethod(serialize_audio)

    def get(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        _reject_unsupported_query_params(request, self.allowed_query_params)
        queryset = audio_permission_policy.instances_user_has_permission_for(request.user, "choose").select_related(
            "collection", "user", "transcript"
        )
        q = request.query_params.get("q")
        if q:
            queryset = queryset.filter(Q(title__icontains=q) | Q(subtitle__icontains=q))
        queryset = self._apply_tags(queryset, request).prefetch_related("tags", "chaptermarks")
        return self._paginate(queryset.order_by("-created", "-id"), request)

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # A file-less diarization probe must not reserve the user's next upload.
        collection = _resolve_collection(
            request, _usable_owned_media_collections(request.user, policy=audio_permission_policy)
        )
        _validate_diarization_mode(request)
        if not _submitted_audio_files(request):
            raise EditorValidationError(
                {"non_field_errors": [{"code": "required", "message": "Submit one audio file."}]}
            )
        return _with_upload_lock(request.user, lambda: self._post_locked(request, collection))

    def _post_locked(self, request: Request, collection: Collection) -> Response:
        audio = Audio(user=request.user, collection=collection)
        form = AudioForm(request.data, request.FILES, instance=audio, user=request.user)
        if not form.is_valid():
            raise EditorValidationError(_form_errors(form))
        try:
            audio = ingest_upload(form, policy=editor_policy(AUDIO_FILE_FIELDS))
        except (MediaIngestError, FileReplacementConflict) as exc:
            return _audio_ingest_error_response(exc, audio)
        if not audio_permission_policy.user_has_permission_for_instance(request.user, "choose", audio):
            if not _cleanup_media_object(audio, AUDIO_FILE_FIELDS):
                return _flat_error("cleanup_failed", "Upload cleanup failed.", http_status=500)
            return _flat_error("post_save_permission_denied", "Uploaded audio is not selectable.", http_status=403)
        return Response(serialize_audio(audio, user=request.user), status=status.HTTP_201_CREATED)


def _require_audio_write_database(audio: Audio, using: str) -> None:
    # Wagtail's collection field and taggit resolve their own database routes.
    # Reject split routing before relying on their queries inside the write transaction.
    if (
        audio._state.db != using
        or router.db_for_write(Audio, instance=audio) != using
        or router.db_for_read(Collection) != using
        or router.db_for_read(Tag) != using
        or router.db_for_read(ContentType) != using
        or router.db_for_write(ContentType) != using
        or router.db_for_write(Audio.tags.through, instance=audio) != using
    ):
        raise EditorValidationError(
            {"database": [{"code": "unsupported", "message": "Audio updates require one writable database."}]}
        )


def refuse_public_audio(request: Request, audio: Audio) -> None:
    """Keep a drafts-only token from changing an audio that visitors hear, or will hear on schedule.

    Its chapters and its transcript are public together with it.
    """
    if not is_drafts_only(request.auth):
        return
    versions = {use.partition(":")[0] for _post, uses in pages_using_audio(audio) for use in uses}
    for version, code in (("published", "published_post"), ("scheduled", "scheduled_post")):
        if version in versions:
            raise EditorFlatError(
                code,
                f"A {version} post uses this audio; this token may only change drafts.",
                status_code=status.HTTP_409_CONFLICT,
            )


def lock_audio(request: Request, pk: int, *, using: str) -> Audio:
    """Serialize the writers of this audio and return its current state, if the user may change it.

    Call this first in a transaction: a no-op update takes the PostgreSQL row lock or the SQLite
    write lock before anything is read. Permissions, collection and ownership may have changed
    since the unlocked lookup.
    """
    queryset = Audio.objects.using(using).filter(pk=pk)
    if not queryset.update(transcript_diarization_mode=F("transcript_diarization_mode")):
        raise EditorNotFound("Audio not found.")
    audio = queryset.select_related("collection", "user").get()
    if not audio_permission_policy.user_has_permission_for_instance(request.user, "choose", audio):
        raise EditorNotFound("Audio not found.")
    if not audio_permission_policy.user_has_permission_for_instance(request.user, "change", audio):
        raise EditorPermissionDenied("You cannot change this audio.")
    refuse_public_audio(request, audio)
    return audio


class EditorAudioDetailView(EditorAPIView):
    """Read one selectable audio, or update its metadata and add/replace one audio file."""

    required_scopes = {"GET": None, "PATCH": "write"}
    parser_classes = (MultiPartParser, FormParser, EditorJSONParser)

    def _get_audio(self, request: Request, pk: int) -> Audio:
        audio = (
            audio_permission_policy.instances_user_has_permission_for(request.user, "choose")
            .select_related("collection", "user", "transcript")
            .filter(pk=pk)
            .first()
        )
        if audio is None:
            # Missing and not-selectable audio share one response so ids do not leak.
            raise EditorNotFound("Audio not found.")
        return audio

    def get(self, request: Request, *args: Any, pk: int, **kwargs: Any) -> Response:
        return Response(serialize_audio(self._get_audio(request, pk), user=request.user))

    def patch(self, request: Request, *args: Any, pk: int, **kwargs: Any) -> Response:
        audio = self._get_audio(request, pk)
        if not audio_permission_policy.user_has_permission_for_instance(request.user, "change", audio):
            raise EditorPermissionDenied("You cannot change this audio.")
        unsupported = sorted(
            set(request.data)
            - set(AUDIO_UPDATE_FIELDS)
            - set(AUDIO_FILE_FIELDS)
            - {"base_metadata_revision", "base_files_revision"}
        )
        if unsupported:
            raise EditorValidationError(
                {
                    name: [{"code": "unsupported_field", "message": f"Field {name!r} cannot be updated here."}]
                    for name in unsupported
                }
            )
        _validate_diarization_mode(request)
        submitted_files = _submitted_audio_files(request)
        if not submitted_files and not any(field in request.data for field in AUDIO_UPDATE_FIELDS):
            raise EditorValidationError(
                {"non_field_errors": [{"code": "required", "message": "Provide at least one field to update."}]}
            )
        if submitted_files:
            return _with_upload_lock(request.user, lambda: self._patch(request, audio))
        return self._patch(request, audio)

    def _patch(self, request: Request, audio: Audio) -> Response:
        using = router.db_for_write(Audio, instance=audio)
        _require_audio_write_database(audio, using)
        with transaction.atomic(using=using):
            return self._patch_locked(request, audio.pk, using=using)

    def _patch_locked(self, request: Request, pk: int, *, using: str) -> Response:
        # Saving an instance read before the lock could restore a file name another request
        # just replaced, and the replacement guard would then delete that newer file.
        audio = lock_audio(request, pk, using=using)
        _require_audio_write_database(audio, using)
        if "base_metadata_revision" in request.data and (
            request.data["base_metadata_revision"] != audio_metadata_revision(audio)
        ):
            raise EditorFlatError(
                "revision_conflict",
                "The title, subtitle, chapter marks or diarization mode changed since the submitted revision.",
                status_code=status.HTTP_409_CONFLICT,
            )
        if "base_files_revision" in request.data:
            refuse_other_files(audio, request.data["base_files_revision"])
        # A bound ModelForm treats absent fields as cleared, so start from the stored
        # values and overlay only what the request sent.
        form_data: dict[str, Any] = {
            "title": audio.title or "",
            "subtitle": audio.subtitle or "",
            "transcript_diarization_mode": audio.transcript_diarization_mode,
            "tags": edit_string_for_tags(list(audio.tags.all())),
            "collection": str(audio.collection_id),
        }
        for field in AUDIO_UPDATE_FIELDS:
            if field in request.data:
                form_data[field] = request.data.get(field)
        non_strings = sorted(field for field in AUDIO_UPDATE_FIELDS if not isinstance(form_data.get(field, ""), str))
        if non_strings:
            raise EditorValidationError(
                {field: [{"code": "invalid", "message": "Send this field as a string."}] for field in non_strings}
            )
        form = EditorAudioUpdateForm(
            form_data,
            request.FILES,
            instance=audio,
            user=request.user,
            using=using,
            sync_chaptermarks="chaptermarks" in request.data,
        )
        if not form.is_valid():
            raise EditorValidationError(_form_errors(form))
        # Form cleaning can change the instance used as a hint by database routers.
        _require_audio_write_database(form.instance, using)
        try:
            audio = ingest_upload(form, policy=editor_policy(AUDIO_FILE_FIELDS), using=using)
        except (MediaIngestError, FileReplacementConflict) as exc:
            return _audio_ingest_error_response(exc, audio)
        return Response(serialize_audio(audio, user=request.user))


class EditorVideoListCreateView(EditorMediaListMixin, EditorAPIView):
    required_scopes = {"GET": None, "POST": "write"}
    parser_classes = (MultiPartParser, FormParser)
    serializer_func = staticmethod(serialize_video)

    def get(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        _reject_unsupported_query_params(request, self.allowed_query_params)
        queryset = video_permission_policy.instances_user_has_permission_for(request.user, "choose").select_related(
            "collection", "user"
        )
        q = request.query_params.get("q")
        if q:
            queryset = queryset.filter(title__icontains=q)
        queryset = self._apply_tags(queryset, request).prefetch_related("tags")
        return self._paginate(queryset.order_by("-created", "-id"), request)

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        posters = request.FILES.getlist("poster")
        _refuse_several_files(posters, "Submit only one poster per request; nothing was saved.")
        # Whatever is no poster counts as a video, also under an unknown name.
        videos = [upload for upload in _uploaded_files(request) if upload not in posters]
        _refuse_several_files(videos, "Submit only one video per request; nothing was saved.")
        return _with_upload_lock(request.user, lambda: self._post_locked(request))

    def _post_locked(self, request: Request) -> Response:
        collection = _resolve_collection(
            request, _usable_owned_media_collections(request.user, policy=video_permission_policy)
        )
        video = Video(user=request.user, collection=collection)
        # QueryDict.copy() deep-copies uploads, which fails for disk-backed files.
        form_data = copy(request.data)
        form_data["collection"] = str(collection.pk)
        form_class = cast(CollectionMemberFormClass, get_video_form())
        form = self._video_form(form_class, form_data, request, video)
        if not form.is_valid():
            raise EditorValidationError(_form_errors(form))
        try:
            video = ingest_upload(form, policy=editor_policy(("original", "poster")))
        except MediaIngestCleanupFailed:
            return _flat_error("cleanup_failed", "Upload cleanup failed.", http_status=500)
        if not video_permission_policy.user_has_permission_for_instance(request.user, "choose", video):
            if not _cleanup_media_object(video, ("original", "poster")):
                return _flat_error("cleanup_failed", "Upload cleanup failed.", http_status=500)
            return _flat_error("post_save_permission_denied", "Uploaded video is not selectable.", http_status=403)
        return Response(serialize_video(video, user=request.user), status=status.HTTP_201_CREATED)

    def _video_form(
        self, form_class: CollectionMemberFormClass, form_data: Any, request: Request, video: Video
    ) -> CollectionMemberForm:
        return form_class(form_data, request.FILES, instance=video, user=request.user)


class LegacyVideoCreateView(EditorVideoListCreateView):
    """Permission-aware compatibility upload returning the historical bare primary key."""

    http_method_names = ["post", "options"]
    required_scopes = {"POST": "write"}

    def _video_form(
        self, form_class: CollectionMemberFormClass, form_data: Any, request: Request, video: Video
    ) -> CollectionMemberForm:
        form = form_class(form_data, request.FILES, instance=video, user=request.user)
        if "title" in form.fields:
            form.fields["title"].required = False
        return form

    def post(self, request: Request, *args: Any, **kwargs: Any) -> HttpResponseBase:  # type: ignore[override]
        response = super().post(request, *args, **kwargs)
        if response.status_code != status.HTTP_201_CREATED:
            return response
        return HttpResponse(str(response.data["id"]), status=status.HTTP_201_CREATED, content_type="text/plain")


def _with_upload_lock(user: Any, callback: Callable[[], Response]) -> Response:
    acquired = False
    try:
        with upload_lock(user):
            acquired = True
            return callback()
    except MediaUploadInProgress:
        if acquired:
            raise
        return _flat_error("rate_limited", "Another audio or video upload is already in progress.", http_status=429)


@contextmanager
def _collection_read_snapshot(using: str) -> Iterator[bool]:
    # Other backends, and PostgreSQL inside a caller's transaction, read the
    # count, page rows and ancestry in one statement. A SQLite transaction with
    # ``transaction_mode="IMMEDIATE"`` would take the write lock for this GET.
    connection = connections[using]
    if connection.vendor == "postgresql" and connection.get_autocommit():
        with transaction.atomic(using=using):
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            yield True
    else:
        yield False


class _CollectionPageQuery:
    """Provide the paginator with a count and one preloaded page from the same statement."""

    ordered = True

    def __init__(
        self, permitted: QuerySet[Collection], request: Request, paginator: StandardResultsSetPagination
    ) -> None:
        page_size = paginator.get_page_size(request)
        assert page_size is not None
        requested_page = request.query_params.get(paginator.page_query_param) or "1"

        collections = Collection.objects.using(permitted.db)
        eligible = collections.filter(pk__in=Subquery(permitted.order_by().values("pk"))).order_by()
        total_query = eligible.values(group_key=Value(1)).annotate(total=Count("pk")).values("total")
        total = Coalesce(Subquery(total_query), Value(0))
        # Window bounds also work on databases that reject LIMIT in an IN subquery.
        page_ids = eligible.alias(
            page_row=Window(RowNumber(output_field=BigIntegerField()), order_by=[F("path").asc(), F("id").asc()])
        )
        if requested_page in paginator.last_page_strings:
            # Round the final zero-based index down to a page boundary.
            last_index = total - 1
            page_ids = page_ids.filter(page_row__gt=last_index - Mod(last_index, Value(page_size)))
        else:
            # Django's paginator still validates the page and produces its usual errors.
            try:
                start = (int(requested_page) - 1) * page_size
            except ValueError:
                start = -1
            max_row = 2**63 - 1
            if 0 <= start < max_row:
                page_ids = page_ids.filter(page_row__gt=start, page_row__lte=min(start + page_size, max_row))
            else:
                page_ids = page_ids.none()

        on_page = Q(pk__in=Subquery(page_ids.values("pk")))
        descendants = collections.filter(on_page, path__startswith=OuterRef("path"))
        # Roots carry the count even when the requested page yields no rows.
        rows = list(
            collections.filter(Q(depth=1) | Exists(descendants))
            .annotate(on_page=on_page, page_total=total)
            .order_by("path", "id")
        )
        self.total = rows[0].page_total if rows else 0
        by_path = {row.path: row for row in rows}
        self.items = [_collection_item(row, by_path) for row in rows if row.on_page]

    def count(self) -> int:
        return self.total

    def __getitem__(self, _bounds: slice) -> list[dict[str, Any]]:
        return self.items


class EditorMediaCollectionsView(EditorAPIView):
    required_scopes = {"GET": None}
    pagination_class = StandardResultsSetPagination
    allowed_query_params = {"type", "page", "pageSize", "format"}

    def get(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        _reject_unsupported_query_params(request, self.allowed_query_params)
        media_type = request.query_params.get("type")
        if media_type is None:
            raise EditorValidationError(
                {"type": [{"code": "required", "message": "This query parameter is required."}]}
            )
        if media_type == "image":
            queryset = usable_image_collections(request.user)
        elif media_type == "audio":
            queryset = _usable_owned_media_collections(request.user, policy=audio_permission_policy)
        elif media_type == "video":
            queryset = _usable_owned_media_collections(request.user, policy=video_permission_policy)
        else:
            raise EditorValidationError({"type": [{"code": "invalid_choice", "message": "Unsupported media type."}]})

        paginator = self.pagination_class()
        using = queryset.db
        queryset = queryset.using(using).order_by("path", "id")
        with _collection_read_snapshot(using) as has_snapshot:
            if has_snapshot:
                page = paginator.paginate_queryset(queryset, request, view=self)
                assert page is not None
                ancestor_paths = {path for collection in page for path in _ancestor_paths(collection)}
                ancestors_by_path = {
                    collection.path: collection
                    for collection in Collection.objects.using(using).filter(path__in=ancestor_paths)
                }
                data = [_collection_item(collection, ancestors_by_path) for collection in page]
            else:
                page_query = _CollectionPageQuery(queryset, request, paginator)
                data = paginator.paginate_queryset(page_query, request, view=self)
        return paginator.get_paginated_response(data)
