import functools
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict, cast
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.core.paginator import Page as PaginatorPage, Paginator
from django.db.models import Count, F, Q
from django.db.models.fields.files import FieldFile
from django.forms.boundfield import BoundField
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from wagtail.admin import messages

from ..audio_access import authorize_transcript_access, prevent_private_media_caching, request_may_view_page
from ..forms import (
    GLOSSARY_ADD_ACTION,
    GLOSSARY_EPISODE_ACTION,
    GLOSSARY_GROUP_ACTION,
    GLOSSARY_OCCURRENCE_ACTION,
    GLOSSARY_REFRESH_ACTION,
    GLOSSARY_REJECT_REPLACEMENT_ACTION,
    KNOWN_SPEAKER_APPLY_ACTION,
    KNOWN_SPEAKER_REVIEW_ACTION,
    SPEAKER_MAPPING_ACTION,
    VOICE_REFERENCE_CREATE_ACTION,
    KnownSpeakerSegmentReviewForm,
    SpeakerContributorMappingForm,
    TranscriptForm,
    VoiceReferenceCandidateCreateForm,
)
from ..media_ingest import TRANSCRIPT_POLICY, ingest_upload
from ..media_permissions import transcript_permission_policy
from ..models import (
    Contributor,
    Episode,
    Post,
    Transcript,
    TranscriptSpeakerMapping,
    TranscriptSpeakerSample,
    TranscriptVoiceReferenceCandidate,
    get_template_base_dir,
)
from ..models.contributors import ContributorVoiceReference
from ..robots import apply_blog_robots_header
from ..site_lookup import get_site_specific_episode_or_404
from ..transcripts import editing, known_speakers, parsing, podlove, services
from ..transcripts.dote import (
    convert_dote_to_podcastindex_transcript,
    dote_timestamp_to_ms,
    sanitize_dote_data,
)
from ..transcripts.podlove import (
    sanitize_podlove_data,
)
from ..transcripts.visibility import (
    apply_public_speaker_mapping_to_dote_data,
    apply_public_speaker_mapping_to_podlove_data,
    apply_public_speaker_mapping_to_webvtt_content,
    editor_speaker_preview_episode,
    public_episode_from_request,
    strict_public_speaker_labels_for_transcript,
)
from ..transcripts.webvtt import (
    sanitize_webvtt_content,
)
from . import AuthenticatedHttpRequest, HtmxHttpRequest, transcript_glossary
from .media import MediaAdminConfig, MediaAdminViews, reindex, reindex_saved

TRANSCRIPT_FALLBACK_THEME = "plain"


logger = logging.getLogger(__name__)

# Seconds a client should wait before retrying after a transient storage outage.
STORAGE_UNAVAILABLE_RETRY_AFTER = 30

# S3 answers with these when the service itself is briefly unavailable.
RETRYABLE_STORAGE_STATUS_CODES = frozenset({500, 502, 503, 504})
RETRYABLE_STORAGE_ERROR_CODES = frozenset({"InternalError", "RequestTimeout", "ServiceUnavailable", "SlowDown"})


def _storage_error_types() -> tuple[tuple[type[BaseException], ...], tuple[type[BaseException], ...]]:
    """Return ``(transient, permanent)`` exception types of the media storage.

    ``ConnectionError`` and ``TimeoutError`` are ``OSError`` subclasses, so they
    must be told apart from the ``OSError`` "file missing" case. botocore (S3
    via django-storages) raises its own transport errors, such as
    ``EndpointConnectionError`` for a failed DNS lookup, which are not
    ``OSError`` at all. Configuration errors such as ``NoCredentialsError`` and
    TLS failures (botocore's ``SSLError`` is a ``ConnectionError``) stay server
    errors: retrying cannot fix them.
    """
    transient: tuple[type[BaseException], ...] = (ConnectionError, TimeoutError)
    try:
        from botocore.exceptions import (
            ConnectionError as BotoConnectionError,
            HTTPClientError,
            IncompleteReadError,
            SSLError,
        )
    except ImportError:
        return transient, ()
    return (*transient, BotoConnectionError, HTTPClientError, IncompleteReadError), (SSLError,)


TRANSIENT_STORAGE_ERRORS, PERMANENT_STORAGE_ERRORS = _storage_error_types()


def _is_retryable_client_error(exc: BaseException) -> bool:
    # botocore's ClientError carries the S3 response; duck-typed so botocore stays optional.
    response = getattr(exc, "response", None)
    if not isinstance(response, dict) or type(exc).__name__ != "ClientError":
        return False
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = response.get("Error", {}).get("Code")
    return status in RETRYABLE_STORAGE_STATUS_CODES or code in RETRYABLE_STORAGE_ERROR_CODES


def _storage_failure_kind(exc: BaseException | None) -> str | None:
    """Classify ``exc`` or the error it wraps as a ``"transient"`` or ``"permanent"`` storage failure.

    Wrappers such as s3transfer's ``RetriesExceededError`` keep the last
    transport error in ``last_exception``; chained errors in ``__cause__``.
    """
    for _depth in range(5):
        if exc is None:
            return None
        if isinstance(exc, PERMANENT_STORAGE_ERRORS):
            return "permanent"
        if isinstance(exc, TRANSIENT_STORAGE_ERRORS) or _is_retryable_client_error(exc):
            return "transient"
        exc = getattr(exc, "last_exception", None) or exc.__cause__
    return None


def _is_transient_storage_error(exc: BaseException) -> bool:
    return _storage_failure_kind(exc) == "transient"


def _is_storage_failure(exc: BaseException) -> bool:
    """Whether an ``OSError`` from a read is a storage failure rather than a missing file."""
    return _storage_failure_kind(exc) is not None


def _storage_outage_as_503(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """Answer 503 with ``Retry-After`` when any storage read in ``view`` hits a transient outage."""

    @functools.wraps(view)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        try:
            return view(request, *args, **kwargs)
        except Exception as exc:
            if not _is_transient_storage_error(exc):
                raise
            logger.warning("Transcript storage unavailable for %s: %r", request.path, exc)
            response = HttpResponse("Transcript storage temporarily unavailable", status=503)
            response["Retry-After"] = str(STORAGE_UNAVAILABLE_RETRY_AFTER)
            return response

    return wrapper


create_voice_reference_from_candidate = editing.create_voice_reference_from_candidate
get_speaker_mapping_context = editing.get_speaker_mapping_context
get_voice_reference_candidate = editing.get_voice_reference_candidate
resolve_voice_reference_contributor = editing.resolve_voice_reference_contributor
validation_error_message = editing.validation_error_message


class SpeakerMappingRow(TypedDict):
    display_name_field: BoundField
    mapping: TranscriptSpeakerMapping
    samples: list[TranscriptSpeakerSample]
    target_field: BoundField
    named: bool


class VoiceReferenceCandidateRow(TypedDict):
    candidate_token: str
    candidate: TranscriptVoiceReferenceCandidate
    contributor: Contributor | None
    duplicate_reference: ContributorVoiceReference | None
    form_id: str


class VoiceReferenceCandidateGroup(TypedDict):
    contributor: Contributor | None
    speaker_label: str
    rows: list[VoiceReferenceCandidateRow]


class KnownSpeakerReviewRow(TypedDict):
    confidence: Any
    field: BoundField
    margin: Any
    speaker: str
    text: str
    timestamp_label: str
    uncertain: bool


class AudioSource(TypedDict):
    mimeType: str
    size: str
    title: str
    url: str


def _resolve_transcript_template(base_template_dir: str) -> str:
    """Return the transcript template path, falling back to plain if needed."""
    candidate = f"cast/{base_template_dir}/transcript.html"
    try:
        get_template(candidate)
        return candidate
    except TemplateDoesNotExist:
        return f"cast/{TRANSCRIPT_FALLBACK_THEME}/transcript.html"


def _render_transcript_html(
    request: HtmxHttpRequest,
    transcript: Transcript,
    base_template_dir: str,
    *,
    episode: Episode | None = None,
    granting_page: Any = None,
) -> HttpResponse:
    if not transcript.podlove:
        return HttpResponse("Transcript JSON not available", status=404)
    try:
        data = transcript.podlove_data
    except json.JSONDecodeError:
        return HttpResponse("Invalid JSON format in podlove file", status=400)
    data = apply_public_speaker_mapping_to_podlove_data(data, transcript, episode=episode)
    data = sanitize_podlove_data(data, strict_public_speaker_labels_for_transcript(transcript, episode=episode))
    if episode is not None:
        context = episode.get_context(request)
        context["episode"] = episode
        context["episode_url"] = context.get("page_url") or episode.get_url(request=request)
        context["transcript"] = data
        blog: Any = episode.blog
    else:
        # The blog of the page that grants access, so themes apply its robots policy (noindex) here too.
        blog = getattr(granting_page, "blog", None)
        context = {"transcript": data, "episode": None, "blog": blog}
    template_name = _resolve_transcript_template(base_template_dir)
    return apply_blog_robots_header(render(request, template_name, context), blog)


def _search_transcripts(base_transcripts: Any, raw_query_string: str) -> tuple[Any, str]:
    return base_transcripts.filter(
        Q(audio__title__icontains=raw_query_string) | Q(audio__episodes__title__icontains=raw_query_string)
    ).distinct(), raw_query_string


def _create_transcript(user: Any) -> Transcript:
    return Transcript()


def _transcript_message_arg(transcript: Transcript) -> Any:
    if transcript.audio_id is None:
        return _("New transcript")
    episodes = list(transcript.audio.episodes.all())
    return episodes[0].title if episodes else transcript.audio.title


def _transcript_list_queryset(queryset: Any) -> Any:
    return (
        queryset.select_related("audio")
        .prefetch_related("audio__episodes")
        .order_by("pk")
        .annotate(
            voices_total=Count("speaker_mappings", filter=Q(speaker_mappings__active=True), distinct=True),
            voices_named=Count(
                "speaker_mappings",
                filter=Q(
                    speaker_mappings__active=True,
                    speaker_mappings__review_state="approved",
                    speaker_mappings__source_artifact_fingerprint=F("source_fingerprint"),
                ),
                distinct=True,
            ),
        )
    )


def get_speaker_mapping_rows(
    speaker_mapping_form: SpeakerContributorMappingForm,
    speaker_samples: dict[str, list[TranscriptSpeakerSample]],
) -> list[SpeakerMappingRow]:
    return [
        {
            "display_name_field": speaker_mapping_form[f"speaker_display_name_{index}"],
            "mapping": speaker_mapping_form.mapping_by_label[speaker_label],
            "named": any(a.display_name == speaker_label for a in speaker_mapping_form.contributor_assignments),
            "samples": speaker_samples.get(speaker_label, []),
            "target_field": speaker_mapping_form[field_name],
        }
        for index, (field_name, speaker_label) in enumerate(speaker_mapping_form.speaker_field_names.items())
        if speaker_label in speaker_mapping_form.mapping_by_label
    ]


def get_known_speaker_text_by_start_ms(transcript: Transcript) -> dict[int, str]:
    texts: dict[int, str] = {}
    podlove_segments = transcript.podlove_data.get("transcripts", [])
    if isinstance(podlove_segments, list):
        for segment in podlove_segments:
            if not isinstance(segment, dict):
                continue
            start_ms = podlove.segment_start_ms(segment)
            text = parsing.clean_sample_text(segment.get("text"))
            if start_ms is not None and text:
                texts.setdefault(start_ms, text)
    dote_lines = transcript.dote_data.get("lines", [])
    if isinstance(dote_lines, list):
        for line in dote_lines:
            if not isinstance(line, dict):
                continue
            start_ms = dote_timestamp_to_ms(line.get("startTime"))
            text = parsing.clean_sample_text(line.get("text"))
            if start_ms is not None and text:
                texts.setdefault(start_ms, text)
    return texts


def get_known_speaker_review_rows(
    transcript: Transcript,
    known_speaker_review_form: KnownSpeakerSegmentReviewForm,
) -> list[KnownSpeakerReviewRow]:
    text_by_start_ms = get_known_speaker_text_by_start_ms(transcript)
    rows: list[KnownSpeakerReviewRow] = []
    for field_name, position in known_speaker_review_form.segment_field_names.items():
        segment = known_speaker_review_form.segments[position]
        start_seconds = parsing.parse_timestamp_seconds(segment.get("start"))
        start_ms = int(round(start_seconds * 1000)) if start_seconds is not None else None
        text = parsing.clean_sample_text(segment.get("text"))
        if not text and start_ms is not None:
            text = text_by_start_ms.get(start_ms, "")
        rows.append(
            {
                "confidence": segment.get("confidence"),
                "field": known_speaker_review_form[field_name],
                "margin": segment.get("margin"),
                "speaker": parsing.clean_speaker_label(segment.get("speaker")),
                "text": parsing.truncate_sample_text(text, max_chars=140) if text else "",
                "timestamp_label": parsing.format_sample_timestamp(start_seconds),
                "uncertain": bool(segment.get("speaker_uncertain") or segment.get("low_margin")),
            }
        )
    return rows


def get_voice_reference_candidate_groups(
    transcript: Transcript,
    speaker_mapping_context: editing.SpeakerMappingContext,
) -> list[VoiceReferenceCandidateGroup]:
    groups: dict[str, VoiceReferenceCandidateGroup] = {}
    candidates = transcript.get_voice_reference_candidates()
    if not candidates:
        return []
    # Hash the transcript artifacts once per render, not once per candidate row.
    transcript_part = editing.transcript_evidence(transcript)
    mapping_fingerprint = transcript.source_fingerprint or transcript_part["fingerprint"]
    for index, candidate in enumerate(candidates):
        contributor = resolve_voice_reference_contributor(
            candidate.speaker_label,
            speaker_mapping_context["contributor_assignments"],
            speaker_mapping_context["speaker_mappings"],
            mapping_fingerprint=mapping_fingerprint,
        )
        group_key = (
            f"contributor:{contributor.pk}" if contributor is not None else f"speaker:{candidate.speaker_label}"
        )
        group = groups.setdefault(
            group_key,
            {
                "contributor": contributor,
                "speaker_label": candidate.speaker_label,
                "rows": [],
            },
        )
        duplicate_reference = (
            editing.get_duplicate_voice_reference(transcript=transcript, contributor=contributor, candidate=candidate)
            if contributor is not None
            else None
        )
        group["rows"].append(
            {
                "candidate": candidate,
                "candidate_token": editing.sign_voice_reference_candidate(transcript_part, candidate, contributor),
                "contributor": contributor,
                "duplicate_reference": duplicate_reference,
                "form_id": f"cast-voice-reference-{transcript.pk}-{index}",
            }
        )
    return list(groups.values())


def get_transcript_audio_sources(transcript: Transcript) -> list[AudioSource]:
    sources: list[AudioSource] = []
    audio = transcript.audio
    for audio_format, field in audio.uploaded_audio_files:
        try:
            if not hasattr(field, "url"):
                continue
            if not field.storage.exists(field.name):
                continue
            file_size = audio.get_file_size(audio_format)
            url = field.url
        except (FileNotFoundError, OSError, ValueError):
            continue
        sources.append(
            {
                "mimeType": audio.mime_lookup[audio_format],
                "size": str(file_size),
                "title": str(audio.title_lookup[audio_format]),
                "url": url,
            }
        )
    return sources


@dataclass
class EditFormState:
    form: TranscriptForm
    speaker_mapping_form: SpeakerContributorMappingForm
    known_speaker_review_form: KnownSpeakerSegmentReviewForm | None = None


EditActionHandler = Callable[[HttpRequest, Transcript, editing.SpeakerMappingContext], HttpResponse | EditFormState]


def _applied_passage_count(transcript: Transcript) -> int:
    names, rejected = services.resolve_speaker_application(
        transcript, transcript.get_speaker_suggestions(), smooth=False
    )
    return len((set(names) | rejected) & set(get_known_speaker_text_by_start_ms(transcript)))


def _handle_known_speaker_apply(
    request: HttpRequest,
    transcript: Transcript,
    speaker_mapping_context: editing.SpeakerMappingContext,
) -> HttpResponse | EditFormState:
    # The quick action promises to apply confident suggestions only. Do not
    # smooth uncertain gaps here: a rapid speaker hand-off can sit between two
    # confident segments from the same person, and carrying that name across
    # would silently publish a wrong attribution. Editors can resolve uncertain
    # rows explicitly in the segment review form.
    applied = transcript.apply_known_speaker_suggestions(smooth=False)
    if applied:
        messages.success(
            request,
            _(
                "Applied known-speaker names to {0} passages. "
                "Uncertain segments were left unchanged for review, except for an unambiguous guest without a voice sample."
            ).format(_applied_passage_count(transcript) if applied else 0),
        )
    else:
        messages.warning(request, _("No confident known-speaker suggestions were available to apply."))
    return redirect("cast-transcript:edit", transcript_id=transcript.id)


def get_known_speaker_review_page(
    request: HttpRequest, transcript: Transcript
) -> tuple[list[dict[str, Any]], PaginatorPage, str]:
    segments = transcript.get_speaker_suggestions()
    requested_filter = request.GET.get("review_filter")
    review_filter = requested_filter if requested_filter in ("all", "unnamed") else "needs_decision"
    if review_filter == "unnamed":
        # Passages that applying publishes without a speaker. Like Apply, admit
        # only rows with a usable start and resolve names from those rows.
        admitted = [
            (position, segment)
            for position, segment in enumerate(segments)
            if parsing.speaker_suggestion_start_ms(segment.get("start")) is not None
        ]
        admitted_segments = [segment for _, segment in admitted]
        names = known_speakers.resolve_display_names(
            admitted_segments,
            smooth=False,
            label_names=services.resolve_unreferenced_label_names(transcript, admitted_segments),
        )
        positions = [position for (position, _), name in zip(admitted, names) if not name]
    else:
        positions = [
            position
            for position, segment in enumerate(segments)
            if review_filter == "all"
            or (
                segment.get("speaker_uncertain")
                or segment.get("low_margin")
                or not segment.get("speaker")
                or segment.get("editor_decision")
            )
        ]
    return segments, Paginator(positions, 50).get_page(request.GET.get("review_page")), review_filter


def _handle_known_speaker_review(
    request: HttpRequest,
    transcript: Transcript,
    speaker_mapping_context: editing.SpeakerMappingContext,
) -> HttpResponse | EditFormState:
    form = TranscriptForm(instance=transcript, user=request.user)
    speaker_mapping_form = SpeakerContributorMappingForm(**speaker_mapping_context)
    segments, review_page, review_filter = get_known_speaker_review_page(request, transcript)
    known_speaker_review_form = KnownSpeakerSegmentReviewForm(
        request.POST,
        segments=segments,
        segment_positions=list(review_page),
        contributor_assignments=speaker_mapping_context["contributor_assignments"],
        multiple_episodes=speaker_mapping_context["multiple_episodes"],
    )
    if known_speaker_review_form.is_valid():
        changed = transcript.save_known_speaker_editor_decisions(known_speaker_review_form.segment_decisions)
        try:
            applied = transcript.apply_known_speaker_suggestions(smooth=False)
        except services.TranscriptEditConflict:
            if not changed:
                raise
            return HttpResponse(
                _("Speaker decisions were saved, but artifacts changed before applying them. Reload the transcript."),
                status=409,
            )
        if changed or applied:
            messages.success(
                request,
                _("Saved passage decisions and applied {0} passages.").format(
                    _applied_passage_count(transcript) if applied else 0
                ),
            )
        else:
            messages.warning(request, _("No passage decisions were changed."))
        return redirect(
            reverse("cast-transcript:edit", args=(transcript.pk,))
            + "?"
            + urlencode({"review_page": review_page.number, "review_filter": review_filter})
            + "#segment-review"
        )
    messages.error(request, _("The passage decisions could not be saved due to errors."))
    return EditFormState(
        form=form,
        speaker_mapping_form=speaker_mapping_form,
        known_speaker_review_form=known_speaker_review_form,
    )


def _handle_voice_reference_create(
    request: HttpRequest,
    transcript: Transcript,
    speaker_mapping_context: editing.SpeakerMappingContext,
) -> HttpResponse | EditFormState:
    form = TranscriptForm(instance=transcript, user=request.user)
    speaker_mapping_form = SpeakerContributorMappingForm(**speaker_mapping_context)
    voice_reference_form = VoiceReferenceCandidateCreateForm(request.POST)
    if voice_reference_form.is_valid():
        candidate = get_voice_reference_candidate(
            transcript,
            speaker_label=voice_reference_form.cleaned_data["speaker_label"],
            candidate_rank=voice_reference_form.cleaned_data["candidate_rank"],
        )
        if candidate is None:
            messages.error(request, _("The selected voice sample is no longer available. Reload the transcript."))
        else:
            try:
                reference, created = create_voice_reference_from_candidate(
                    transcript,
                    speaker_mapping_context,
                    candidate,
                    status=voice_reference_form.cleaned_data["voice_reference_status"],
                    consent_confirmed=voice_reference_form.cleaned_data["consent_confirmed"],
                    candidate_token=voice_reference_form.cleaned_data["candidate_token"],
                )
            except ValidationError as error:
                messages.error(request, validation_error_message(error))
            else:
                if created:
                    if reference.status == ContributorVoiceReference.Status.APPROVED:
                        messages.success(
                            request,
                            _("Created approved voice sample for {0}.").format(reference.contributor),
                        )
                    else:
                        messages.success(
                            request,
                            _("Saved pending voice sample for {0}.").format(reference.contributor),
                        )
                else:
                    messages.warning(
                        request,
                        _("A voice sample for {0} already exists for this source range.").format(
                            reference.contributor
                        ),
                    )
                return redirect("cast-transcript:edit", transcript_id=transcript.id)
    else:
        messages.error(
            request,
            _(
                "The voice sample could not be created due to errors. Reload the transcript and review the candidate again."
            ),
        )
    return EditFormState(form=form, speaker_mapping_form=speaker_mapping_form)


def _handle_speaker_mapping_save(
    request: HttpRequest,
    transcript: Transcript,
    speaker_mapping_context: editing.SpeakerMappingContext,
) -> HttpResponse | EditFormState:
    form = TranscriptForm(instance=transcript, user=request.user)
    speaker_mapping_form = SpeakerContributorMappingForm(request.POST, **speaker_mapping_context)
    if speaker_mapping_form.is_valid():
        if speaker_mapping_form.save():
            messages.success(request, _("Speaker mappings saved."))
        else:
            messages.warning(request, _("No speaker mappings were changed."))
        return redirect("cast-transcript:edit", transcript_id=transcript.id)
    messages.error(request, _("The speaker labels could not be updated due to errors."))
    return EditFormState(form=form, speaker_mapping_form=speaker_mapping_form)


def _handle_transcript_form_save(
    request: HttpRequest,
    transcript: Transcript,
    speaker_mapping_context: editing.SpeakerMappingContext,
) -> HttpResponse | EditFormState:
    speaker_mapping_form = SpeakerContributorMappingForm(**speaker_mapping_context)
    form = TranscriptForm(request.POST, request.FILES, instance=transcript, user=request.user)
    saved: Transcript | None = None
    if form.is_valid():
        try:
            saved = ingest_upload(form, policy=TRANSCRIPT_POLICY)
        except ValidationError as error:
            # Previous-version capture refuses oversized or unreadable current files
            # before anything changes; report it on the form instead of a server error.
            form.add_error(None, error)
    if saved is not None:
        transcript = saved

        # Reindex the media entry to make sure all tags are indexed; the save already committed.
        reindex_saved(request, transcript, _transcript_message_arg)

        _missing_format_notice(request, transcript)
        messages.success(
            request,
            _("Transcript: {0} updated.").format(_transcript_message_arg(transcript)),
            buttons=[messages.button(reverse("cast-transcript:edit", args=(transcript.id,)), _("Edit"))],
        )
        return redirect("cast-transcript:edit", transcript_id=transcript.id)
    else:
        messages.error(
            request, _("Transcript: {0} could not be saved due to errors.").format(_transcript_message_arg(transcript))
        )
    return EditFormState(form=form, speaker_mapping_form=speaker_mapping_form)


EDIT_ACTION_HANDLERS: dict[str, EditActionHandler] = {
    KNOWN_SPEAKER_APPLY_ACTION: _handle_known_speaker_apply,
    KNOWN_SPEAKER_REVIEW_ACTION: _handle_known_speaker_review,
    VOICE_REFERENCE_CREATE_ACTION: _handle_voice_reference_create,
    SPEAKER_MAPPING_ACTION: _handle_speaker_mapping_save,
    GLOSSARY_REFRESH_ACTION: transcript_glossary.handle_refresh,
    GLOSSARY_EPISODE_ACTION: transcript_glossary.handle_episode,
    GLOSSARY_GROUP_ACTION: transcript_glossary.handle_group,
    GLOSSARY_OCCURRENCE_ACTION: transcript_glossary.handle_occurrence,
    GLOSSARY_ADD_ACTION: transcript_glossary.handle_add,
    GLOSSARY_REJECT_REPLACEMENT_ACTION: transcript_glossary.handle_reject_replacement,
}


def edit(request: HttpRequest, transcript_id: int) -> HttpResponse:
    transcript = get_object_or_404(
        transcript_permission_policy.instances_user_has_permission_for(request.user, "change"),
        id=transcript_id,
    )
    try:
        return _edit(request, transcript)
    except parsing.TranscriptArtifactError:
        invalid_sidecars = []
        for field in ("speakers", "corrections"):
            try:
                services.validate_json_artifact(transcript, field)
            except parsing.TranscriptArtifactError:
                invalid_sidecars.append(field)
        return render(
            request,
            "cast/transcript/invalid_artifact.html",
            {
                "transcript": transcript,
                "form": TranscriptForm(instance=transcript, user=request.user),
                "artifact_revision": services.artifact_revision(transcript),
                "invalid_sidecars": invalid_sidecars,
                "artifact_error": _(
                    "Invalid transcript JSON, WebVTT or editorial evidence (timestamps or size; 10 MiB per artifact, 30 MiB total). Replace the artifact and reload."
                ),
            },
            status=400,
        )


def _detach_invalid_sidecar(request: HttpRequest, transcript: Transcript) -> HttpResponse:
    field = request.POST.get("field")
    if field not in {"speakers", "corrections"}:
        return HttpResponse(_("Invalid sidecar field."), status=400)
    if request.POST.get("artifact_revision") != services.artifact_revision(transcript):
        return HttpResponse(_("Reload the transcript; its artifacts changed while you were editing."), status=409)
    try:
        services.validate_json_artifact(transcript, field)
    except parsing.TranscriptArtifactError:
        old_name = getattr(transcript, field).name
        updated = Transcript.objects.filter(pk=transcript.pk, **{field: old_name}).update(**{field: ""})
        if not updated:
            return HttpResponse(_("Reload the transcript; its artifacts changed while you were editing."), status=409)
        # Retain the corrupt storage object for diagnosis or later replacement.
        return redirect("cast-transcript:edit", transcript_id=transcript.pk)
    return HttpResponse(_("This sidecar is no longer invalid. Reload the transcript."), status=400)


def _edit(request: HttpRequest, transcript: Transcript) -> HttpResponse:
    action = request.POST.get("action")
    if request.method == "POST" and action == "restore-version":
        from ..transcripts.versions import restore

        if request.POST.get("artifact_revision") != services.artifact_revision(transcript):
            return HttpResponse("Reload the transcript; it changed while you were editing.", status=409)
        try:
            restore(transcript)
        except ValidationError as error:
            return HttpResponse(_error_text(error), status=400, content_type="text/plain; charset=utf-8")
        except services.TranscriptEditConflict:
            return HttpResponse("Reload the transcript; it changed while you were editing.", status=409)
        reindex_saved(request, transcript, _transcript_message_arg)
        messages.success(request, _("Previous transcript version restored."))
        return redirect("cast-transcript:edit", transcript_id=transcript.pk)
    if request.method == "POST" and action == "detach-invalid-sidecar":
        return _detach_invalid_sidecar(request, transcript)
    if request.method == "POST" and action not in EDIT_ACTION_HANDLERS:
        # Replacement uploads must remain usable when the stored artifact is corrupt.
        speaker_mapping_context: editing.SpeakerMappingContext
        try:
            services.validate_editor_artifacts(transcript)
            speaker_mapping_context = editing.get_speaker_mapping_context(transcript)
        except parsing.TranscriptArtifactError:
            speaker_mapping_context = {
                "speaker_labels": [],
                "speaker_mappings": [],
                "contributor_assignments": [],
                "multiple_episodes": False,
                "source_episode": None,
            }
        result = _handle_transcript_form_save(request, transcript, speaker_mapping_context)
        if isinstance(result, HttpResponse):
            return result
        form_state = result
    else:
        services.validate_editor_artifacts(transcript)
        if request.method == "POST" and action not in {SPEAKER_MAPPING_ACTION, VOICE_REFERENCE_CREATE_ACTION}:
            if request.POST.get("artifact_revision") != services.artifact_revision(transcript):
                return HttpResponse(
                    _("Reload the transcript; its artifacts changed while you were editing."), status=409
                )
        speaker_mapping_context = editing.get_speaker_mapping_context(transcript)
        if request.method == "POST":
            handler = EDIT_ACTION_HANDLERS[cast(str, action)]
            try:
                result = handler(request, transcript, speaker_mapping_context)
            except services.TranscriptEditConflict:
                return HttpResponse(
                    _("Reload the transcript; its artifacts changed while you were editing."), status=409
                )
            if isinstance(result, HttpResponse):
                return result
            form_state = result
        else:
            form_state = EditFormState(
                form=TranscriptForm(instance=transcript, user=request.user),
                speaker_mapping_form=SpeakerContributorMappingForm(**speaker_mapping_context),
            )
    form = form_state.form
    speaker_mapping_form = form_state.speaker_mapping_form
    known_speaker_review_form = form_state.known_speaker_review_form
    segments, review_page, review_filter = get_known_speaker_review_page(request, transcript)
    if known_speaker_review_form is None:
        known_speaker_review_form = KnownSpeakerSegmentReviewForm(
            segments=segments,
            segment_positions=list(review_page),
            contributor_assignments=speaker_mapping_context["contributor_assignments"],
            multiple_episodes=speaker_mapping_context["multiple_episodes"],
        )
    speaker_mapping_rows = get_speaker_mapping_rows(
        speaker_mapping_form,
        transcript.get_speaker_samples(),
    )
    known_speaker_review_rows = get_known_speaker_review_rows(transcript, known_speaker_review_form)
    voice_reference_candidate_groups = get_voice_reference_candidate_groups(transcript, speaker_mapping_context)

    return render(
        request,
        "cast/transcript/edit.html",
        {
            "transcript": transcript,
            "transcript_title": _transcript_message_arg(transcript),
            "transcript_episodes": transcript.audio.episodes.all(),
            "artifact_revision": services.artifact_revision(transcript),
            "form": form,
            "speaker_mapping_rows": speaker_mapping_rows,
            "speaker_mapping_form": speaker_mapping_form,
            "speaker_labels": speaker_mapping_context["speaker_labels"],
            "transcript_audio_sources": get_transcript_audio_sources(transcript),
            "contributor_assignments": speaker_mapping_context["contributor_assignments"],
            "voice_reference_candidate_groups": voice_reference_candidate_groups,
            "known_speaker_review": transcript.known_speaker_review_summary(),
            "known_speaker_review_form": known_speaker_review_form,
            "known_speaker_review_rows": known_speaker_review_rows,
            "review_page": review_page,
            "review_filter": review_filter,
            "glossary_review": transcript_glossary.get_glossary_review(transcript, request.user),
            "user_can_delete": transcript_permission_policy.user_has_permission_for_instance(
                request.user, "delete", transcript
            ),
        },
    )


def _error_text(error: Exception) -> str:
    """Plain message for the editor, without the list syntax of ``str(ValidationError)``."""
    if isinstance(error, ValidationError):
        return " ".join(error.messages)
    if isinstance(error, ValueError):
        return str(_("Reload the transcript and try again."))
    return str(error)


@never_cache
def preview(request: HttpRequest, transcript_id: int) -> HttpResponse:
    from ..transcripts.passages import get_passages

    transcript = get_object_or_404(
        transcript_permission_policy.instances_user_has_permission_for(request.user, "change"), pk=transcript_id
    )
    episodes = list(transcript.audio.episodes.all())
    episode = next(
        (e for e in episodes if str(e.pk) == request.GET.get("episode_id")), episodes[0] if episodes else None
    )
    episode = editing.episode_from_latest_revision(episode) if episode else None
    if episode is not None:
        setattr(episode, "_cast_editor_speaker_preview", True)
    assignments = list(episode.visible_contributor_assignments) if episode else []
    names = sorted({assignment.display_name for assignment in assignments})
    revision = services.artifact_revision(transcript)
    if request.method == "POST":
        if request.POST.get("artifact_revision") != revision:
            return HttpResponse("Reload the transcript; its artifacts changed while you were editing.", status=409)
        try:
            start_ms = int(request.POST.get("start_ms", ""))
            if request.POST.get("action") == "correct-text":
                text = transcript.correct_passage_text(start_ms, request.POST.get("text", ""))
                # The correction committed; report a stale search index in the response itself.
                indexed = reindex(transcript)
                return JsonResponse(
                    {
                        "text": text,
                        "artifact_revision": services.artifact_revision(transcript),
                        "search_index_updated": indexed,
                    }
                )
            speaker = request.POST.get("speaker", "")
            if speaker and speaker not in names:
                raise ValidationError("Choose an episode contributor.")
            transcript.change_passage_speaker(start_ms, speaker)
        except services.TranscriptEditConflict:
            return HttpResponse("Reload the transcript; its artifacts changed while you were editing.", status=409)
        except (ValueError, ValidationError, parsing.TranscriptArtifactError) as error:
            return HttpResponse(_error_text(error), status=400, content_type="text/plain; charset=utf-8")
        return redirect(request.get_full_path())
    try:
        rows = get_passages(transcript)
    except (ValidationError, parsing.TranscriptArtifactError) as error:
        return HttpResponse(_error_text(error), status=400, content_type="text/plain; charset=utf-8")
    data = {"transcripts": rows}
    data = apply_public_speaker_mapping_to_podlove_data(data, transcript, episode=episode)
    rows = sanitize_podlove_data(data, strict_public_speaker_labels_for_transcript(transcript, episode=episode))[
        "transcripts"
    ]
    for row in rows:
        row["seconds"] = row["start_ms"] / 1000
        row["timestamp"] = parsing.format_sample_timestamp(row["seconds"])
    return render(
        request,
        "cast/transcript/preview.html",
        {
            "transcript": transcript,
            "transcript_title": _transcript_message_arg(transcript),
            "passage_page": Paginator(rows, 200).get_page(request.GET.get("page")),
            "unnamed": sum(not row.get("speaker") for row in rows),
            "speaker_names": names,
            "artifact_revision": revision,
            "transcript_audio_sources": get_transcript_audio_sources(transcript),
            "episode_id": episode.pk if episode else "",
        },
    )


def get_transcript_data(transcript: Transcript) -> dict[str, Any]:
    """
    helper function: given a transcript, return the json to pass back to the
    chooser panel - move to model FIXME
    """
    return {
        "id": transcript.id,
        "edit_link": reverse("cast-transcript:edit", args=(transcript.id,)),
    }


transcript_admin_config = MediaAdminConfig(
    model=Transcript,
    permission_policy=transcript_permission_policy,
    get_form=lambda: TranscriptForm,
    url_namespace="cast-transcript",
    template_dir="cast/transcript",
    plural_context_name="transcripts",
    singular_context_name="transcript",
    chosen_step="transcript_chosen",
    get_chosen_data=get_transcript_data,
    create_instance=_create_transcript,
    search=_search_transcripts,
    ordering=None,
    prepare_queryset=_transcript_list_queryset,
    add_redirect_to_edit=True,
    show_popular_tags=False,
    index_search_placeholder=_("Search transcript files"),
    index_fallback_placeholder=_("Search transcripts"),
    added_message=_("Transcript: {0} added."),
    add_error_message=_("Transcript: {0} could not be saved due to errors."),
    deleted_message=_("Transcript '{0}' deleted."),
    chooser_upload_error_message=_("The transcript could not be saved due to errors."),
    message_arg=_transcript_message_arg,
    ingest_policy=lambda: TRANSCRIPT_POLICY,
    upload_in_progress_message=_("Another upload is already in progress."),
    probe_timeout_message=_("Media probing exceeded the upload budget."),
    probe_failed_message=_("Media probing failed."),
)

_views = MediaAdminViews(transcript_admin_config)

index = _views.index
chooser = _views.chooser


def _missing_format_notice(request: HttpRequest, transcript: Transcript) -> None:
    missing = []
    if not transcript.podlove:
        missing.append(str(_("web player")))
    if not transcript.vtt and not transcript.dote:
        missing.append(str(_("podcast apps")))
    if missing:
        messages.warning(request, _("No transcript yet for: {0}.").format(", ".join(missing)))


def add(request: AuthenticatedHttpRequest) -> HttpResponse:
    response = _views.add(request, initial={"audio": request.GET.get("audio")})
    if request.method == "POST" and response.status_code == 302:
        transcript = Transcript.objects.get(audio_id=request.POST["audio"])
        _missing_format_notice(request, transcript)
    return response


def delete(request: HttpRequest, transcript_id: int) -> HttpResponse:
    return _views.delete(request, transcript_id)


def chosen(request: HttpRequest, transcript_id: int) -> HttpResponse:
    return _views.chosen(request, transcript_id)


def chooser_upload(request: AuthenticatedHttpRequest) -> HttpResponse:
    return _views.chooser_upload(request)


def _read_transcript_json_object(field: FieldFile) -> dict[str, Any]:
    with field.storage.open(field.name or "", "rb") as file:
        data = parsing.read_json_artifact(file)
    if not isinstance(data, dict):
        raise parsing.TranscriptArtifactError("Expected a transcript JSON object.")
    return data


def _speaker_episode_for_request(request: HttpRequest, *, transcript: Transcript, granting_page: Any) -> Any | None:
    """Return the live ``episode_id`` anchor, or an editor's unpublished preview anchor."""
    return public_episode_from_request(request, transcript=transcript) or editor_speaker_preview_episode(
        granting_page, getattr(request, "user", None)
    )


@_storage_outage_as_503
def podlove_transcript_json(request: HttpRequest, pk: int) -> HttpResponse:
    """Return the podlove transcript content as JSON because of CORS restrictions."""
    transcript = get_object_or_404(Transcript, pk=pk)
    granting_page = authorize_transcript_access(
        request, transcript=transcript, explicit_anchor_id=request.GET.get("episode_id")
    )
    if transcript.podlove:
        try:
            data = _read_transcript_json_object(transcript.podlove)
        except OSError as exc:
            if _is_storage_failure(exc):
                raise
            return HttpResponse("Podlove file missing", status=404)
        except (json.JSONDecodeError, parsing.TranscriptArtifactError):
            return HttpResponse("Invalid JSON format in podlove file", status=400)
        episode = _speaker_episode_for_request(request, transcript=transcript, granting_page=granting_page)
        data = apply_public_speaker_mapping_to_podlove_data(data, transcript, episode=episode)
        data = sanitize_podlove_data(data, strict_public_speaker_labels_for_transcript(transcript, episode=episode))
        return prevent_private_media_caching(JsonResponse(data), granting_page=granting_page)
    return HttpResponse("Podlove file not available", status=404)


@_storage_outage_as_503
def podcastindex_transcript_json(request: HttpRequest, pk: int) -> HttpResponse:
    """Return the podcastindex transcript content as JSON because of CORS restrictions."""
    transcript = get_object_or_404(Transcript, pk=pk)
    granting_page = authorize_transcript_access(
        request, transcript=transcript, explicit_anchor_id=request.GET.get("episode_id")
    )
    if not transcript.dote:
        return HttpResponse("podcastindex JSON file not available", status=404)
    try:
        dote_data = _read_transcript_json_object(transcript.dote)
    except OSError as exc:
        if _is_storage_failure(exc):
            raise
        return HttpResponse("podcastindex JSON file missing", status=404)
    except (json.JSONDecodeError, parsing.TranscriptArtifactError):
        return HttpResponse("Invalid JSON format in dote file", status=400)
    episode = _speaker_episode_for_request(request, transcript=transcript, granting_page=granting_page)
    if not dote_data:
        return prevent_private_media_caching(JsonResponse(dote_data), granting_page=granting_page)
    dote_data = apply_public_speaker_mapping_to_dote_data(dote_data, transcript, episode=episode)
    dote_data = sanitize_dote_data(
        dote_data,
        strict_public_speaker_labels_for_transcript(transcript, episode=episode),
    )
    try:
        podcastindex_data = convert_dote_to_podcastindex_transcript(dote_data)
    except (ValueError, KeyError, TypeError):
        return HttpResponse("Invalid timestamp format in dote file", status=400)
    return prevent_private_media_caching(JsonResponse(podcastindex_data), granting_page=granting_page)


@_storage_outage_as_503
def webvtt_transcript(request: HttpRequest, pk: int) -> HttpResponse:
    """Return the transcript content as WebVTT because of CORS restrictions."""
    transcript = get_object_or_404(Transcript, pk=pk)
    granting_page = authorize_transcript_access(
        request, transcript=transcript, explicit_anchor_id=request.GET.get("episode_id")
    )
    if transcript.vtt:
        try:
            with transcript.vtt.storage.open(transcript.vtt.name or "", "rb") as file:
                content = parsing.read_bounded_artifact(
                    file,
                    max_bytes=parsing.MAX_EDITOR_WEBVTT_BYTES,
                    limit_message="Stored WebVTT exceeds 10 MiB.",
                ).decode("utf-8")
        except OSError as exc:
            if _is_storage_failure(exc):
                raise
            return HttpResponse("WebVTT file missing", status=404)
        except (UnicodeDecodeError, parsing.TranscriptArtifactError):
            return HttpResponse("Invalid WebVTT file", status=400)
        # Keep the universal newlines of the former text-mode read.
        content = content.replace("\r\n", "\n").replace("\r", "\n")
        episode = _speaker_episode_for_request(request, transcript=transcript, granting_page=granting_page)
        content = apply_public_speaker_mapping_to_webvtt_content(content, transcript, episode=episode)
        content = sanitize_webvtt_content(
            content,
            strict_public_speaker_labels_for_transcript(transcript, episode=episode),
        )
        return prevent_private_media_caching(
            HttpResponse(content, content_type="text/vtt"), granting_page=granting_page
        )
    return HttpResponse("WebVTT file not available", status=404)


def episode_transcript(request: HtmxHttpRequest, blog_slug: str, episode_slug: str) -> HttpResponse:
    episode = get_site_specific_episode_or_404(request, blog_slug=blog_slug, episode_slug=episode_slug)
    if not request_may_view_page(episode, request):
        raise Http404("Transcript not found")
    transcript = episode.get_transcript_or_none()
    if transcript is None:
        raise Http404("Transcript not found")
    base_template_dir = episode.get_template_base_dir(request)
    return _render_transcript_html(request, transcript, base_template_dir, episode=episode)


def html_transcript(request: HtmxHttpRequest, transcript_pk: int, post_pk: int | None = None) -> HttpResponse:
    """Return the transcript content as HTML."""
    transcript = get_object_or_404(Transcript, pk=transcript_pk)
    granting_page = authorize_transcript_access(request, transcript=transcript, explicit_anchor_id=post_pk)
    post: Post | None = None
    if post_pk is not None:
        post = get_object_or_404(Post, pk=post_pk)
        post = post.specific
        if isinstance(post, Episode) and post.transcript and post.transcript.pk == transcript.pk:
            return redirect(post.get_transcript_url())
        base_template_dir = post.get_template_base_dir(request)
    else:
        base_template_dir = get_template_base_dir(request, pre_selected=None)
    episode = post if isinstance(post, Episode) else None
    return _render_transcript_html(
        request, transcript, base_template_dir, episode=episode, granting_page=granting_page
    )
