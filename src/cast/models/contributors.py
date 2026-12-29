import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.storage import Storage
from django.db import models, router, transaction
from django.http import HttpRequest
from django.urls import reverse_lazy
from django.utils.translation import gettext, gettext_lazy as _
from modelcluster.fields import ParentalKey
from modelcluster.models import ClusterableModel, model_from_serializable_data
from wagtail.admin.forms import WagtailAdminModelForm
from wagtail.admin.panels import FieldPanel, InlinePanel, MultiFieldPanel, TitleFieldPanel
from wagtail.admin.widgets import SlugInput
from wagtail.models import Orderable
from wagtail.snippets.models import register_snippet

from ..form_widgets import PrivateClearableFileInput
from ..media_derivation import normalize_model_save_arguments
from ..renditions import browsers_can_show, get_rendition_or_none
from ..transcripts.glossary import letters_key, normalize_phrase

CONTRIBUTOR_ROLE_HOST = "host"
CONTRIBUTOR_ROLE_GUEST = "guest"
CONTRIBUTOR_ROLE_CHOICES = (
    (CONTRIBUTOR_ROLE_HOST, _("Host")),
    (CONTRIBUTOR_ROLE_GUEST, _("Guest")),
)


def validate_voice_reference_range(start: Any, end: Any, duration: timedelta | None) -> None:
    """Admit finite source bounds, including legacy rows at payload construction."""
    try:
        start, end = Decimal(str(start)), Decimal(str(end))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(_("Source range bounds must be finite numbers.")) from exc
    if not start.is_finite() or not end.is_finite() or start < 0:
        raise ValidationError(_("Source range bounds must be finite and nonnegative."))
    if end > Decimal("9999999.999"):
        raise ValidationError(_("Source range bounds exceed the supported precision."))
    if start >= end:
        raise ValidationError(_("The source range start time must be before its end time."))
    if duration is not None:
        seconds = Decimal(duration.days * 86400 + duration.seconds) + Decimal(duration.microseconds) / 1000000
        if end > seconds:
            raise ValidationError(_("The source range must not exceed the source audio duration."))


@register_snippet
class Contributor(ClusterableModel):
    """Public person snippet used for podcast episode credits."""

    AVATAR_RENDITION_FILTER = "fill-80x80|format-webp"

    display_name = models.CharField(_("display name"), max_length=128, help_text=_("The public contributor name."))
    slug = models.SlugField(_("slug"), unique=True, help_text=_("Stable identifier for this contributor."))
    visible = models.BooleanField(
        _("visible"),
        default=True,
        help_text=_("Globally hide this contributor from public episode pages and podcast feeds."),
    )
    default_role = models.CharField(
        _("default role"),
        max_length=32,
        choices=CONTRIBUTOR_ROLE_CHOICES,
        default=CONTRIBUTOR_ROLE_GUEST,
        help_text=_("Default role to use when this contributor is added to an episode."),
    )
    avatar = models.ForeignKey(
        "wagtailimages.Image",
        verbose_name=_("avatar"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=_("Optional public contributor avatar."),
    )
    short_bio = models.TextField(_("short bio"), blank=True, help_text=_("Optional short public biography."))
    transcript_variants = models.TextField(
        _("transcript variants"),
        blank=True,
        help_text=_(
            "Private. Misspellings speech recognition produces for this name, one per line as "
            '"variant => replacement", for example "John Gould => Jon Gould" or "John => Jon". '
            'A line without "=>" is replaced by the display name. Variants apply only to transcripts of '
            "episodes that credit this contributor."
        ),
    )

    panels = [
        TitleFieldPanel("display_name", targets=["slug"], placeholder=False),
        FieldPanel("slug", widget=SlugInput),
        FieldPanel("visible"),
        FieldPanel("default_role"),
        FieldPanel("avatar"),
        FieldPanel("short_bio"),
        MultiFieldPanel(
            [InlinePanel("links", label=_("Link"))],
            heading=_("Links"),
        ),
        MultiFieldPanel(
            [InlinePanel("voice_references", label=_("Voice sample"))],
            heading=_("Voice samples (private)"),
        ),
        MultiFieldPanel(
            [FieldPanel("transcript_variants")],
            heading=_("Transcript glossary (private)"),
        ),
    ]

    class Meta:
        verbose_name = _("Contributor")
        verbose_name_plural = _("Contributors")
        ordering = ["display_name"]

    def __str__(self) -> str:
        return self.display_name

    def clean(self) -> None:
        super().clean()
        errors = validate_contributor_variants(self.display_name, self.transcript_variants)
        if errors:
            raise ValidationError({"transcript_variants": errors})

    def get_avatar_url(self, request: HttpRequest | None = None) -> str:
        if self.avatar is None:
            return ""
        if not browsers_can_show(self.avatar.file.name):
            return self.get_avatar_rendition_url(request)
        avatar_url = self.avatar.file.url
        if request is not None and hasattr(request, "build_absolute_uri"):
            return request.build_absolute_uri(avatar_url)
        return avatar_url

    def get_avatar_rendition_url(self, request: HttpRequest | None = None) -> str:
        cached = getattr(self, "_avatar_rendition_url", None)
        if cached is None:
            cached = self._compute_avatar_rendition_url()
            self._avatar_rendition_url = cached
        if cached and request is not None and hasattr(request, "build_absolute_uri"):
            return request.build_absolute_uri(cached)
        return cached

    def _compute_avatar_rendition_url(self) -> str:
        if self.avatar is None:
            return ""
        rendition = get_rendition_or_none(self.avatar, self.AVATAR_RENDITION_FILTER)
        return rendition.url if rendition else ""


def validate_contributor_variants(display_name: str, text: str) -> list[str]:
    """Return one error message per invalid ``variant => replacement`` line.

    The parser (``parse_contributor_variants``) skips lines it cannot use; this
    reports them instead, so an editor's typo does not silently disable a variant.
    Contributor variants may be common words: they apply only in episodes that
    credit the contributor.
    """
    errors: list[str] = []
    seen: dict[str, str] = {}
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = " ".join(raw_line.split())
        if not line:
            continue
        if "=>" in line:
            variant, replacement = (" ".join(part.split()) for part in line.split("=>", 1))
        else:
            variant, replacement = line, " ".join(display_name.split())
        if "=>" in replacement:
            errors.append(_('Line %(number)s: use "=>" only once.') % {"number": number})
        elif not letters_key(variant):
            errors.append(_("Line %(number)s: the variant needs letters or digits.") % {"number": number})
        elif not letters_key(replacement):
            errors.append(_("Line %(number)s: the replacement needs letters or digits.") % {"number": number})
        elif normalize_phrase(variant) == normalize_phrase(replacement):
            errors.append(
                _('Line %(number)s: "%(variant)s" is the same as its replacement.')
                % {"number": number, "variant": variant}
            )
        elif seen.get(normalize_phrase(variant), replacement) != replacement:
            errors.append(
                _('Line %(number)s: "%(variant)s" is already listed with another replacement.')
                % {"number": number, "variant": variant}
            )
        else:
            seen[normalize_phrase(variant)] = replacement
    return errors


def get_voice_reference_storage() -> Storage:
    """Return the storage backend for private contributor voice-reference clips.

    Production deployments should configure a protected (non-public) storage
    backend under the ``"cast_voice_references"`` alias in ``STORAGES`` so that
    reference clips are not served from public media. When the alias is absent,
    django-cast falls back to the private media storage backend instead of
    default public media storage. A configured alias whose backend cannot be
    imported or initialized raises instead of falling back.
    """
    from django.core.files.storage import storages

    from ..private_storage import get_private_media_storage

    if "cast_voice_references" in storages.backends:
        return storages["cast_voice_references"]
    return get_private_media_storage()


class ContributorVoiceReferenceQuerySet(models.QuerySet):
    def approved(self) -> "ContributorVoiceReferenceQuerySet":
        return self.filter(status=ContributorVoiceReference.Status.APPROVED)

    def usable_known_speaker(self) -> "ContributorVoiceReferenceQuerySet":
        """Approved references whose contributor may drive public transcript names.

        Hidden contributors are excluded unless an editor explicitly opted the
        reference into known-speaker use through ``allow_for_hidden_contributor``.
        """
        return self.approved().filter(
            models.Q(contributor__visible=True) | models.Q(allow_for_hidden_contributor=True)
        )


class ContributorVoiceReference(Orderable):
    """Private, admin-only voice-reference material for a contributor.

    A reference is either an uploaded/managed clip or a source range into
    existing audio, never both. References are sensitive editorial data and must
    not be exposed through public contributor APIs, feeds, theme context,
    repository serialization, static exports, or public transcript output.
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        APPROVED = "approved", _("Approved")
        DISABLED = "disabled", _("Disabled")
        REJECTED = "rejected", _("Rejected")

    contributor = ParentalKey(Contributor, related_name="voice_references", on_delete=models.CASCADE)
    title = models.CharField(
        _("title"), max_length=128, blank=True, help_text=_("Optional internal label for this reference.")
    )
    source_audio = models.ForeignKey(
        "cast.Audio",
        verbose_name=_("source audio"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=_("Audio the source range points into. Required for source-range references."),
    )
    source_episode = models.ForeignKey(
        "cast.Episode",
        verbose_name=_("source episode"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text=_("Optional episode this reference was captured from, for editorial context."),
    )
    clip = models.FileField(
        _("clip"),
        upload_to="cast_voice_references/",
        storage=get_voice_reference_storage,
        null=True,
        blank=True,
        help_text=_("Uploaded clean solo clip. Use protected storage; do not expose publicly."),
    )
    start_seconds = models.DecimalField(_("start seconds"), max_digits=10, decimal_places=3, null=True, blank=True)
    end_seconds = models.DecimalField(_("end seconds"), max_digits=10, decimal_places=3, null=True, blank=True)
    status = models.CharField(
        _("status"),
        max_length=32,
        choices=Status.choices,
        default=Status.PENDING,
        help_text=_("References start as pending and must be approved before Voxhelm use."),
    )
    consent_confirmed = models.BooleanField(
        _("consent confirmed"),
        default=False,
        help_text=_("Confirms the contributor consented to voice-reference use. Required to approve."),
    )
    allow_for_hidden_contributor = models.BooleanField(
        _("allow for hidden contributor"),
        default=False,
        help_text=_("Allow known-speaker use for public transcripts even if the contributor is hidden."),
    )
    notes = models.TextField(_("notes"), blank=True, help_text=_("Optional reviewer notes."))

    objects = ContributorVoiceReferenceQuerySet.as_manager()

    panels = [
        FieldPanel("title"),
        FieldPanel("clip", widget=PrivateClearableFileInput),
        FieldPanel("source_audio"),
        FieldPanel("source_episode"),
        FieldPanel("start_seconds"),
        FieldPanel("end_seconds"),
        FieldPanel("status"),
        FieldPanel("consent_confirmed"),
        FieldPanel("allow_for_hidden_contributor"),
        FieldPanel("notes"),
    ]

    class Meta(Orderable.Meta):
        verbose_name = _("Contributor voice reference")
        verbose_name_plural = _("Contributor voice references")
        ordering = ["sort_order"]

    def __str__(self) -> str:
        label = self.title or (_("source range") if self.is_source_range else _("clip"))
        return f"{self.contributor.display_name}: {label} ({self.get_status_display()})"

    @property
    def is_source_range(self) -> bool:
        return self.start_seconds is not None and self.end_seconds is not None

    @property
    def is_usable_for_voxhelm(self) -> bool:
        return self.status == self.Status.APPROVED

    def clean(self) -> None:
        super().clean()
        has_clip = bool(self.clip)
        has_range_bounds = self.start_seconds is not None or self.end_seconds is not None
        if has_clip and has_range_bounds:
            raise ValidationError(_("Provide either an uploaded clip or a source range, not both."))
        if not has_clip and not has_range_bounds:
            raise ValidationError(_("Provide either an uploaded clip or a source range."))
        if has_range_bounds:
            if self.start_seconds is None or self.end_seconds is None:
                raise ValidationError(_("A source range needs both a start and an end time."))
            if self.source_audio_id is None:
                raise ValidationError(_("A source range needs source audio."))
            validate_voice_reference_range(
                self.start_seconds, self.end_seconds, getattr(self.source_audio, "duration", None)
            )
        if self.status == self.Status.APPROVED and not self.consent_confirmed:
            raise ValidationError(_("Approving a voice reference requires confirmed consent."))

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.clean()
        super().save(*args, **kwargs)


class ContributorLink(Orderable):
    """Ordered public link/profile for a contributor."""

    SERVICE_WEBSITE = "website"
    SERVICE_GITHUB = "github"
    SERVICE_MASTODON = "mastodon"
    SERVICE_TWITTER = "twitter"
    SERVICE_LINKEDIN = "linkedin"
    SERVICE_YOUTUBE = "youtube"
    SERVICE_CHOICES = (
        (SERVICE_WEBSITE, _("Website")),
        (SERVICE_GITHUB, _("GitHub")),
        (SERVICE_MASTODON, _("Mastodon")),
        (SERVICE_TWITTER, _("Twitter/X")),
        (SERVICE_LINKEDIN, _("LinkedIn")),
        (SERVICE_YOUTUBE, _("YouTube")),
    )

    contributor = ParentalKey(Contributor, related_name="links", on_delete=models.CASCADE)
    service = models.CharField(_("service"), max_length=32, choices=SERVICE_CHOICES, default=SERVICE_WEBSITE)
    url = models.URLField(_("url"), max_length=500)

    panels = [
        FieldPanel("service"),
        FieldPanel("url"),
    ]

    class Meta(Orderable.Meta):
        verbose_name = _("Contributor link")
        verbose_name_plural = _("Contributor links")
        ordering = ["sort_order"]

    def __str__(self) -> str:
        return f"{self.contributor.display_name}: {self.get_service_display()}"

    def clean(self) -> None:
        super().clean()
        self._validate_episode_assignments_match_contributor()

    def save(self, *args: Any, **kwargs: Any) -> None:
        kwargs, using = normalize_model_save_arguments(self, args, kwargs)
        with transaction.atomic(using=using):
            # Both link-owner writes and assignment admission take this same lock.
            type(self).objects.using(using).filter(pk=self.pk).update(contributor_id=models.F("contributor_id"))
            self._validate_episode_assignments_match_contributor(using=using)
            super().save(**kwargs)

    def _validate_episode_assignments_match_contributor(self, *, using: str | None = None) -> None:
        if self.pk is None or self.contributor_id is None:
            return
        using = using or router.db_for_write(type(self), instance=self)
        mismatching_assignments = (
            EpisodeContributor.objects.using(using).filter(link_id=self.pk).exclude(contributor_id=self.contributor_id)
        )
        if mismatching_assignments.exists():
            raise ValidationError(
                {
                    "contributor": _(
                        "This link is used by episode assignments for another contributor. "
                        "Remove those assignments before reassigning it."
                    )
                }
            )


class ContributorLinkSelect(forms.Select):
    """Select widget that exposes contributor ownership to the episode admin JS."""

    def __init__(self, attrs: dict[str, Any] | None = None) -> None:
        default_attrs: dict[str, Any] = {
            "data-cast-contributor-link-select": "true",
            "data-cast-contributor-link-options-url": reverse_lazy("cast-contributors:links"),
        }
        default_attrs.update(attrs or {})
        super().__init__(attrs=default_attrs)

    def create_option(
        self,
        name: str,
        value: Any,
        label: int | str,
        selected: bool,
        index: int,
        subindex: int | None = None,
        attrs: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        link = getattr(value, "instance", None)
        if link is not None:
            option["attrs"]["data-cast-contributor-id"] = str(link.contributor_id)
        return option

    class Media:
        js = ["cast/js/wagtail/contributor-link-select.js"]


class EpisodeContributor(Orderable):
    """Ordered contributor assignment for a podcast episode."""

    ROLE_HOST = CONTRIBUTOR_ROLE_HOST
    ROLE_GUEST = CONTRIBUTOR_ROLE_GUEST
    ROLE_CHOICES = CONTRIBUTOR_ROLE_CHOICES

    episode = ParentalKey("cast.Episode", related_name="contributor_assignments", on_delete=models.CASCADE)
    contributor = models.ForeignKey(
        Contributor, verbose_name=_("Contributor"), on_delete=models.PROTECT, related_name="episode_assignments"
    )
    role = models.CharField(_("role"), max_length=32, choices=ROLE_CHOICES, default=ROLE_GUEST)
    link = models.ForeignKey(
        ContributorLink,
        verbose_name=_("Link"),
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        help_text=_("Optional contributor link to use for this episode and feed item."),
    )

    panels = [
        FieldPanel("contributor"),
        FieldPanel("role"),
        FieldPanel("link", widget=ContributorLinkSelect),
    ]

    class Meta(Orderable.Meta):
        verbose_name = _("Episode contributor")
        verbose_name_plural = _("Episode contributors")
        ordering = ["sort_order"]
        constraints = [
            models.UniqueConstraint(fields=["episode", "contributor", "role"], name="unique_episode_contributor_role"),
        ]

    def __str__(self) -> str:
        return f"{self.contributor.display_name} ({self.get_role_display()})"

    @classmethod
    def from_serializable_data(
        cls, data: dict[str, Any], check_fks: bool = True, strict_fks: bool = False
    ) -> "EpisodeContributor | None":
        """Load an assignment from a page revision.

        PROTECT only covers database rows, so a contributor or link that only
        revisions mention can be deleted. modelcluster refuses to load a dangling
        PROTECT reference; drop the assignment or clear its link instead.
        """
        if check_fks:
            if not Contributor.objects.filter(pk=data["contributor"]).exists():
                return None
            link_id = data.get("link")
            if link_id is not None and not ContributorLink.objects.filter(pk=link_id).exists():
                data = {**data, "link": None}
        return model_from_serializable_data(cls, data, check_fks=check_fks, strict_fks=strict_fks)

    def clean(self) -> None:
        super().clean()
        link = self.link
        if link is not None and self.contributor_id is not None and link.contributor_id != self.contributor_id:
            raise ValidationError({"link": _("The selected link must belong to the selected contributor.")})

    def save(self, *args: Any, **kwargs: Any) -> None:
        kwargs, using = normalize_model_save_arguments(self, args, kwargs)
        with transaction.atomic(using=using):
            if self.link_id is not None:
                links = ContributorLink.objects.using(using).filter(pk=self.link_id)
                links.update(contributor_id=models.F("contributor_id"))
                # Ignore a form/modelcluster relation cached before an owner change.
                self.link = links.get()
            self.clean()
            super().save(**kwargs)

    @property
    def display_name(self) -> str:
        return self.contributor.display_name

    @property
    def href(self) -> str:
        if self.link is None:
            return ""
        return self.link.url

    def get_avatar_url(self, request: HttpRequest | None = None) -> str:
        return self.contributor.get_avatar_url(request)

    def get_avatar_rendition_url(self, request: HttpRequest | None = None) -> str:
        return self.contributor.get_avatar_rendition_url(request)


class ContributorForm(WagtailAdminModelForm):
    """Refuse to remove a link that saved episodes still use, and to approve a changed voice sample."""

    data: Any
    # What the page showed of each source-range sample: its status and audio files.
    voice_sample_evidence = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.initial["voice_sample_evidence"] = json.dumps(self._current_voice_sample_evidence())

    def _current_voice_sample_evidence(self) -> dict[str, list[str]]:
        if self.instance.pk is None:
            return {}
        references = ContributorVoiceReference.objects.filter(
            contributor_id=self.instance.pk, start_seconds__isnull=False
        ).select_related("source_audio")
        return {
            str(reference.pk): [
                reference.status,
                *(sorted(reference.source_audio.get_all_paths()) if reference.source_audio else ()),
            ]
            for reference in references
        }

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean()
        self._keep_used_links()
        self._refuse_outdated_voice_sample_approvals()
        return cleaned_data

    def _refuse_outdated_voice_sample_approvals(self) -> None:
        """A page opened before an audio file was replaced still submits the old approval."""
        references = self.formsets.get("voice_references")
        try:
            shown = json.loads(self.cleaned_data.get("voice_sample_evidence") or "null")
        except ValueError:
            shown = None
        if references is None or not references.is_valid() or not isinstance(shown, dict):
            return
        current = self._current_voice_sample_evidence()
        outdated = False
        for form in references.initial_forms:
            key = str(form.instance.pk)
            if (
                form in references.deleted_forms
                or form.cleaned_data.get("status") != ContributorVoiceReference.Status.APPROVED
                or key not in current
                or shown.get(key) == current[key]
            ):
                continue
            outdated = True
            form.data = form.data.copy()
            # Never "approved": the page may also show an outdated range.
            form.data[form.add_prefix("status")] = ContributorVoiceReference.Status.PENDING.value
        if outdated:
            self.add_error(
                None,
                _(
                    "A voice sample or its audio file changed since you opened this page. "
                    "Check its time range, then approve it again."
                ),
            )
            # The next submission answers to what this page shows now.
            self.data = self.data.copy()
            self.data[self.add_prefix("voice_sample_evidence")] = json.dumps(current)

    def _keep_used_links(self) -> None:
        links = self.formsets.get("links")
        if links is None or not links.is_valid():
            return
        for link_form in links.deleted_forms:
            if link_form.instance.pk is None:
                continue
            assignments = EpisodeContributor.objects.filter(link_id=link_form.instance.pk).select_related("episode")
            titles = {
                assignment.episode_id: (
                    assignment.episode.title
                    if assignment.episode.permissions_for_user(self.for_user).can_edit()
                    else gettext("an episode you cannot edit")
                )
                for assignment in assignments
            }
            if not titles:
                continue
            self.add_error(
                None,
                _("The link %(url)s was kept because these episodes use it: %(episodes)s. Remove it there first.")
                % {"url": link_form.instance.url, "episodes": ", ".join(titles.values())},
            )
            # Show the link again, so that the other changes can be saved without removing it.
            link_form.data = link_form.data.copy()
            link_form.data[link_form.add_prefix("DELETE")] = ""


Contributor.base_form_class = ContributorForm
