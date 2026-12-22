"""Newsletter models: per-site settings, subscribers and the one issue per post.

The feature only uses Django's mail API. Nothing here knows about a mail
provider, and no open or click tracking is stored.
"""

from __future__ import annotations

import secrets
from email.utils import parseaddr
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator, validate_email
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from wagtail.admin.panels import FieldPanel
from wagtail.contrib.settings.models import BaseSiteSetting, register_setting


def generate_newsletter_token() -> str:
    """Return the unguessable key used in confirmation and unsubscribe links."""
    return secrets.token_urlsafe(32)


def normalize_newsletter_email(email: str) -> str:
    """Return the form in which subscriber addresses are stored and compared."""
    return email.strip().lower()


def validate_sender_address(value: str) -> None:
    """Accept ``address@example.org`` or ``Name <address@example.org>`` on one line."""
    if "\n" in value or "\r" in value:
        raise ValidationError(_("The sender must be a single line."))
    address = parseaddr(value)[1]
    try:
        validate_email(address)
    except ValidationError:
        raise ValidationError(
            _("Enter a sender like “newsletter@example.org” or “Example <newsletter@example.org>”.")
        ) from None


@register_setting(icon="mail")
class NewsletterSettings(BaseSiteSetting):
    """Per-site newsletter configuration, edited under Settings in the Wagtail admin."""

    class SendMode(models.TextChoices):
        MANUAL = "manual", _("Only when an editor presses “Send newsletter”")
        FIRST_PUBLICATION = "first_publication", _("Automatically when a post is published for the first time")

    class Content(models.TextChoices):
        TEASER = "teaser", _("Title, a short text and the link to the post")
        FULL = "full", _("The whole post")

    enabled = models.BooleanField(
        default=False,
        verbose_name=_("Newsletter enabled"),
        help_text=_("Turns on the signup form, the confirmation and unsubscribe pages and sending for this site."),
    )
    from_email = models.CharField(
        blank=True,
        max_length=320,
        validators=[validate_sender_address],
        verbose_name=_("Sender"),
        help_text=_(
            "Sender of confirmation mails and newsletters, for example “My Blog <newsletter@example.org>”. "
            "Leave blank to use DEFAULT_FROM_EMAIL. The mail backend or provider must be allowed to send from "
            "this address."
        ),
    )
    reply_to = models.EmailField(
        blank=True,
        verbose_name=_("Reply-To"),
        help_text=_("Optional address that receives replies. Leave blank to send without a Reply-To header."),
    )
    send_mode = models.CharField(
        choices=SendMode.choices,
        default=SendMode.MANUAL,
        max_length=32,
        verbose_name=_("Sending"),
        help_text=_("A post is sent to subscribers at most once, whichever mode is selected."),
    )
    content = models.CharField(
        choices=Content.choices,
        # The database default keeps earlier releases working with the migrated table.
        db_default=Content.TEASER.value,
        default=Content.TEASER,
        max_length=16,
        verbose_name=_("Content of the mail"),
        help_text=_(
            "The whole post is sent as text and as simple HTML with its images. Audio, video and embedded content "
            "become links to the post, and a very long post is cut off with a link to the rest."
        ),
    )
    language = models.CharField(
        blank=True,
        max_length=16,
        validators=[
            RegexValidator(r"^[A-Za-z]{2,8}([-_][A-Za-z0-9]{1,8})*$", _("Enter a language code like “de” or “en”."))
        ],
        verbose_name=_("Language"),
        help_text=_(
            "Language of the newsletter pages and mails, for example “de” or “en”. Leave blank to use "
            "LANGUAGE_CODE. German and English texts are included; other languages fall back to English "
            "unless the project provides its own templates."
        ),
    )
    imprint_url = models.URLField(
        blank=True,
        verbose_name=_("Imprint URL"),
        help_text=_("Optional link to the legal notice, shown at the end of every mail."),
    )
    privacy_url = models.URLField(
        blank=True,
        verbose_name=_("Privacy policy URL"),
        help_text=_("Optional link to the privacy policy, shown below the signup form and in every mail."),
    )

    panels = [
        FieldPanel("enabled"),
        FieldPanel("from_email"),
        FieldPanel("reply_to"),
        FieldPanel("send_mode"),
        FieldPanel("content"),
        FieldPanel("language"),
        FieldPanel("imprint_url"),
        FieldPanel("privacy_url"),
    ]

    class Meta:
        verbose_name = _("Newsletter settings")

    @property
    def sender(self) -> str:
        return self.from_email or settings.DEFAULT_FROM_EMAIL

    @property
    def template_language(self) -> str:
        """Lower-case primary language subtag that selects the template directory."""
        language = self.language or settings.LANGUAGE_CODE
        return language.replace("_", "-").split("-")[0].strip().lower() or "en"


class NewsletterSubscriber(models.Model):
    """One address subscribed to one blog or podcast.

    Unsubscribing deletes the row. ``blocked`` rows are kept so that a bounced
    or complaining address is neither mailed nor able to sign up again.

    The proof of consent is the wording the subscriber saw and when they agreed
    to it: ``signup_text`` at ``created`` and ``confirmation_text`` at ``confirmed_at``.
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("Waiting for confirmation")
        CONFIRMED = "confirmed", _("Confirmed")
        BLOCKED = "blocked", _("Blocked")

    blog = models.ForeignKey(
        "cast.Blog",
        on_delete=models.CASCADE,
        related_name="newsletter_subscribers",
        verbose_name=_("Blog or podcast"),
    )
    email = models.EmailField(max_length=254, verbose_name=_("Email address"))
    status = models.CharField(
        choices=Status.choices,
        default=Status.PENDING,
        max_length=16,
        verbose_name=_("Status"),
        help_text=_(
            "Only confirmed subscribers receive newsletters. Setting “Confirmed” by hand skips the double "
            "opt-in, so only do it for addresses whose consent you can prove."
        ),
    )
    token = models.CharField(default=generate_newsletter_token, editable=False, max_length=64, unique=True)
    created = models.DateTimeField(default=timezone.now, editable=False, verbose_name=_("Signed up"))
    confirmation_sent_at = models.DateTimeField(blank=True, editable=False, null=True)
    # Names the queued confirmation task; the task empties it when it takes the mail.
    confirmation_job = models.CharField(blank=True, default="", editable=False, max_length=64)
    confirmed_at = models.DateTimeField(blank=True, editable=False, null=True, verbose_name=_("Confirmed at"))
    # Earlier releases do not know the next three columns and insert rows without them.
    signup_text = models.TextField(
        blank=True, db_default="", default="", editable=False, verbose_name=_("Text of the signup form")
    )
    confirmation_text = models.TextField(
        blank=True, db_default="", default="", editable=False, verbose_name=_("Text of the confirmation page")
    )
    signup_reason = models.TextField(
        blank=True, db_default="", default="", editable=False, verbose_name=_("Reason for signing up (voluntary)")
    )
    blocked_reason = models.CharField(
        blank=True,
        max_length=255,
        verbose_name=_("Reason for blocking"),
        help_text=_("Optional note, for example “hard bounce”."),
    )

    panels = [
        FieldPanel("blog"),
        FieldPanel("email"),
        FieldPanel("status"),
        FieldPanel("blocked_reason"),
    ]

    class Meta:
        verbose_name = _("Newsletter subscriber")
        verbose_name_plural = _("Newsletter subscribers")
        ordering = ["-created", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["blog", "email"], name="cast_newsletter_subscriber_unique"),
        ]
        indexes = [models.Index(fields=["blog", "status"], name="cast_newsletter_sub_status_idx")]

    def __str__(self) -> str:
        return self.email

    def clean(self) -> None:
        super().clean()
        self.email = normalize_newsletter_email(self.email)
        if self.pk is None:
            return
        # Consent, its timestamps and the link token belong to one address on one
        # list. Editing either would hand them to an address that never agreed.
        stored = type(self).objects.filter(pk=self.pk).values("email", "blog_id").first()
        if stored is not None and (stored["email"], stored["blog_id"]) != (self.email, self.blog_id):
            raise ValidationError(
                _(
                    "The address and the blog of an existing subscriber cannot be changed. "
                    "Delete this subscriber and add a new one instead."
                )
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.email = normalize_newsletter_email(self.email)
        if self.status == self.Status.CONFIRMED and self.confirmed_at is None:
            # Also covers subscribers an administrator confirms by hand.
            self.confirmed_at = timezone.now()
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "confirmed_at"}
        super().save(*args, **kwargs)


class NewsletterIssue(models.Model):
    """The single newsletter mailing of a post; the one-to-one link enforces "at most once"."""

    class Status(models.TextChoices):
        QUEUED = "queued", _("Queued")
        SENDING = "sending", _("Sending")
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Needs attention")

    class Trigger(models.TextChoices):
        MANUAL = "manual", _("Sent by an editor")
        AUTOMATIC = "automatic", _("Sent automatically on first publication")

    post = models.OneToOneField("cast.Post", on_delete=models.CASCADE, related_name="newsletter_issue")
    # The audience is fixed when the issue is created; a post that moves to
    # another blog afterwards must not reach that blog's subscribers. Deleting
    # the blog keeps the issue, so the post still counts as sent.
    blog = models.ForeignKey(
        "cast.Blog", blank=True, null=True, on_delete=models.SET_NULL, related_name="newsletter_issues"
    )
    status = models.CharField(choices=Status.choices, default=Status.QUEUED, max_length=16)
    trigger = models.CharField(choices=Trigger.choices, default=Trigger.MANUAL, max_length=16)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)
    recipient_count = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True)

    class Meta:
        verbose_name = _("Newsletter issue")
        verbose_name_plural = _("Newsletter issues")
        ordering = ["-created", "-pk"]

    def __str__(self) -> str:
        return f"{self.post} ({self.get_status_display()})"


class NewsletterDelivery(models.Model):
    """Working state of one mail of an issue.

    A row is claimed (``sending``) before its mail is handed to the mail
    backend, so a crashed or repeated task never mails an address twice on its
    own. Rows are deleted once their issue is completely sent. The subscriber
    link is cleared when someone unsubscribes, which keeps the counters intact
    without keeping the address.
    """

    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        SENDING = "sending", _("Handed to the mail backend")
        SENT = "sent", _("Sent")
        FAILED = "failed", _("Failed")

    issue = models.ForeignKey(NewsletterIssue, on_delete=models.CASCADE, related_name="deliveries")
    subscriber = models.ForeignKey(
        NewsletterSubscriber,
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="deliveries",
    )
    status = models.CharField(choices=Status.choices, default=Status.PENDING, max_length=16)
    claimed_at = models.DateTimeField(blank=True, null=True)
    error_message = models.CharField(blank=True, max_length=500)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["issue", "subscriber"], name="cast_newsletter_delivery_unique"),
        ]
        indexes = [models.Index(fields=["issue", "status"], name="cast_newsletter_del_status_idx")]

    def __str__(self) -> str:
        return f"{self.issue_id}/{self.subscriber_id}: {self.status}"
