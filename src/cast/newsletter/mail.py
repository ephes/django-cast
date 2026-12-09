"""Build newsletter mails with nothing but Django's mail API.

Every mail is a plain ``EmailMultiAlternatives`` handed to a Django email
backend. No provider-specific extras (tags, metadata, merge data, tracking
flags) are set, so any backend works: SMTP, django-anymail, or a project's own.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import translation
from django.utils.html import strip_tags
from django.utils.text import Truncator
from wagtail.models import Site

from cast import appsettings
from cast.models.newsletter import NewsletterSettings, NewsletterSubscriber

if TYPE_CHECKING:
    from django.core.mail.backends.base import BaseEmailBackend

    from cast.models import Blog, Post

FALLBACK_LANGUAGE = "en"
TEASER_WORDS = 60
ONE_CLICK_UNSUBSCRIBE = "List-Unsubscribe=One-Click"


class NewsletterError(Exception):
    """A newsletter action cannot be carried out; the message is safe to show to editors."""


class MailNotDelivered(Exception):
    """A mail could not be sent; the message is one of this package's own texts, never the backend's."""


def send_or_raise(message: EmailMultiAlternatives, connection: BaseEmailBackend) -> None:
    """Send one message; a backend that reports zero sent messages counts as a failure."""
    if not connection.send_messages([message]):
        raise MailNotDelivered("The mail backend reported no delivery.")


def describe_send_error(error: Exception) -> str:
    """Name a failed send for editors, logs and task results: the error class and a status number.

    The error's own text is left out on purpose. Backends quote recipient
    addresses there, in more spellings than a filter can know, and what is
    stored here would outlive an unsubscribe.
    """
    if isinstance(error, MailNotDelivered):
        return str(error)
    name = type(error).__name__
    codes = (getattr(error, "smtp_code", None), getattr(error, "status_code", None))
    code = next((code for code in codes if type(code) is int), None)
    return name if code is None else f"{name} ({code})"


@dataclass(frozen=True)
class NewsletterSite:
    """Everything about a blog's newsletter that does not depend on the recipient."""

    blog: Blog
    site: Site
    settings: NewsletterSettings

    @property
    def language(self) -> str:
        return self.settings.template_language

    def absolute_url(self, path: str) -> str:
        return f"{self.site.root_url}{path}"

    def unsubscribe_url(self, token: str) -> str:
        return self.absolute_url(reverse("cast:newsletter-unsubscribe", kwargs={"token": token}))

    def confirm_url(self, token: str) -> str:
        return self.absolute_url(reverse("cast:newsletter-confirm", kwargs={"token": token}))

    def base_context(self) -> dict[str, Any]:
        return {
            "blog": self.blog,
            "site": self.site,
            "newsletter_settings": self.settings,
            "is_podcast": bool(getattr(self.blog, "is_podcast", False)),
            "blog_url": self.blog.full_url,
            "imprint_url": self.settings.imprint_url,
            "privacy_url": self.settings.privacy_url,
        }


def newsletter_site_for(blog: Blog) -> NewsletterSite | None:
    """Return the newsletter configuration of a blog, or ``None`` when it belongs to no site."""
    site = blog.get_site()
    if site is None:
        return None
    return NewsletterSite(blog=blog.specific, site=site, settings=NewsletterSettings.for_site(site))


def enabled_newsletter_site_for(blog: Blog) -> NewsletterSite | None:
    """Like :func:`newsletter_site_for`, but only when the site has the newsletter turned on."""
    newsletter_site = newsletter_site_for(blog)
    if newsletter_site is None or not newsletter_site.settings.enabled:
        return None
    return newsletter_site


def newsletter_template_names(language: str, name: str) -> list[str]:
    """Template candidates for a language, ending with the English default."""
    names = [f"cast/newsletter/{language}/{name}"]
    if language != FALLBACK_LANGUAGE:
        names.append(f"cast/newsletter/{FALLBACK_LANGUAGE}/{name}")
    return names


def get_newsletter_connection() -> BaseEmailBackend:
    """Return the email backend for newsletter mail: ``CAST_NEWSLETTER_MAILER`` or the project's default.

    Django 6.1 configures mail with ``MAILERS``; the setting then names one of
    them. In projects that still use ``EMAIL_BACKEND`` it is the dotted path
    of a backend, as ``get_connection()`` takes it.
    """
    name = appsettings.CAST_NEWSLETTER_MAILER
    mailers = getattr(mail, "mailers", None)
    if mailers is not None and (hasattr(settings, "MAILERS") or not name):
        return mailers[name] if name else mailers.default
    return mail.get_connection(backend=name or None)


def _render(newsletter_site: NewsletterSite, name: str, context: dict[str, Any]) -> str:
    with translation.override(newsletter_site.language):
        return render_to_string(newsletter_template_names(newsletter_site.language, name), context)


def _build_message(
    newsletter_site: NewsletterSite,
    *,
    kind: str,
    to: str,
    context: dict[str, Any],
    headers: dict[str, str] | None = None,
    subject_prefix: str = "",
) -> EmailMultiAlternatives:
    context = {**newsletter_site.base_context(), **context}
    # A subject is one header line; templates may wrap it for readability.
    subject = " ".join(_render(newsletter_site, f"{kind}_subject.txt", context).split())
    reply_to = newsletter_site.settings.reply_to
    message = EmailMultiAlternatives(
        subject=f"{subject_prefix}{subject}",
        body=_render(newsletter_site, f"{kind}_body.txt", context),
        from_email=newsletter_site.settings.sender,
        to=[to],
        reply_to=[reply_to] if reply_to else None,
        headers=headers,
    )
    message.attach_alternative(_render(newsletter_site, f"{kind}_body.html", context), "text/html")
    return message


def build_confirmation_message(
    newsletter_site: NewsletterSite, subscriber: NewsletterSubscriber
) -> EmailMultiAlternatives:
    """The double opt-in mail; it is transactional and carries no list headers."""
    return _build_message(
        newsletter_site,
        kind="confirm",
        to=subscriber.email,
        context={
            "confirm_url": newsletter_site.confirm_url(subscriber.token),
            "pending_days": appsettings.CAST_NEWSLETTER_PENDING_DAYS,
        },
    )


def post_teaser(post: Post) -> str:
    """Plain-text summary: the search description, else the start of the overview text."""
    if post.search_description:
        return post.search_description.strip()
    paragraphs = []
    for section in post.body:
        if section.block_type != "overview":
            continue
        for block in section.value:
            if block.block_type == "paragraph":
                text = html.unescape(strip_tags(str(block.value).replace("</p>", "</p> ")))
                paragraphs.append(" ".join(text.split()))
    return Truncator(" ".join(paragraph for paragraph in paragraphs if paragraph)).words(TEASER_WORDS)


@dataclass(frozen=True)
class IssueMailing:
    """A post prepared once for mailing to many subscribers."""

    newsletter_site: NewsletterSite
    post: Post
    context: dict[str, Any]

    def message_for(self, subscriber: NewsletterSubscriber, *, subject_prefix: str = "") -> EmailMultiAlternatives:
        unsubscribe_url = self.newsletter_site.unsubscribe_url(subscriber.token)
        headers = {"List-Unsubscribe": f"<{unsubscribe_url}>", "Precedence": "bulk"}
        if unsubscribe_url.startswith("https://"):
            # RFC 8058: mail clients unsubscribe with one POST, without opening a page.
            # The RFC only allows this for HTTPS links.
            headers["List-Unsubscribe-Post"] = ONE_CLICK_UNSUBSCRIBE
        return _build_message(
            self.newsletter_site,
            kind="issue",
            to=subscriber.email,
            context={**self.context, "unsubscribe_url": unsubscribe_url},
            headers=headers,
            subject_prefix=subject_prefix,
        )


def build_issue_mailing(newsletter_site: NewsletterSite, post: Post) -> IssueMailing:
    post = post.specific
    return IssueMailing(
        newsletter_site=newsletter_site,
        post=post,
        context={
            "post": post,
            "post_url": post.full_url,
            "teaser": post_teaser(post),
            "is_episode": hasattr(post, "podcast_audio"),
        },
    )
