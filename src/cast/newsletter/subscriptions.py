"""Signup with double opt-in, unsubscribing and blocking of newsletter addresses."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING

from django.core.cache import caches
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest
from django.utils import timezone
from rest_framework.throttling import BaseThrottle

from cast import appsettings
from cast.cache_policy import ATOMIC_ADD_BACKENDS, warn_best_effort
from cast.models.newsletter import NewsletterSubscriber, generate_newsletter_token, normalize_newsletter_email

from .mail import (
    MailNotDelivered,
    NewsletterSite,
    build_confirmation_message,
    describe_send_error,
    enabled_newsletter_site_for,
    get_newsletter_connection,
    send_or_raise,
)

if TYPE_CHECKING:
    from cast.models import Blog

logger = logging.getLogger(__name__)

# A pending address gets at most one confirmation mail in this period, however
# often its signup is repeated. This bounds the mail a stranger can cause.
CONFIRMATION_RESEND_INTERVAL = timedelta(minutes=15)


def pending_cutoff(now: datetime | None = None) -> datetime:
    """Signups created before this moment can no longer be confirmed."""
    return (now or timezone.now()) - timedelta(days=appsettings.CAST_NEWSLETTER_PENDING_DAYS)


def delete_expired_pending(*, blog: Blog | None = None, now: datetime | None = None) -> int:
    """Delete signups that were never confirmed in time; returns how many."""
    expired = NewsletterSubscriber.objects.filter(
        status=NewsletterSubscriber.Status.PENDING, created__lt=pending_cutoff(now)
    )
    if blog is not None:
        expired = expired.filter(blog=blog)
    return expired.delete()[0]


def signup_allowed(request: HttpRequest) -> bool:
    """Count one signup against the client address; ``False`` once its budget is used up.

    Client identification follows Django REST framework's trusted proxy rules
    (``NUM_PROXIES``). Only a hash of the address is used as a cache key.
    """
    limit = appsettings.CAST_NEWSLETTER_SIGNUP_RATE_LIMIT
    if limit <= 0:
        return True
    ident = BaseThrottle().get_ident(request)
    key = f"cast_newsletter_signup:{hashlib.sha256(ident.encode()).hexdigest()}"
    try:
        cache = caches["default"]
        if type(cache) not in ATOMIC_ADD_BACKENDS:
            warn_best_effort(logger, "Newsletter signup")
        return any(
            cache.add(f"{key}:slot:{slot}", True, timeout=appsettings.CAST_NEWSLETTER_SIGNUP_RATE_WINDOW)
            for slot in range(limit)
        )
    except Exception:
        logger.warning("Newsletter signup cache reservation unavailable")
        return False


def send_confirmation(subscriber_id: int, job: str) -> None:
    """Send the double opt-in mail of a pending signup; runs as a Django Tasks task.

    ``job`` is the random marker the signup stored when it queued this task.
    The task empties the marker and restarts the resend interval before it
    sends, so a repeated, delayed or concurrent task for the same signup sends
    nothing. A mail that fails counts as the attempt of its interval.
    """
    if not job:
        return
    pending = NewsletterSubscriber.objects.filter(
        pk=subscriber_id,
        status=NewsletterSubscriber.Status.PENDING,
        created__gte=pending_cutoff(),
        confirmation_job=job,
    )
    subscriber = pending.select_related("blog").first()
    newsletter_site = enabled_newsletter_site_for(subscriber.blog) if subscriber is not None else None
    if subscriber is None or newsletter_site is None:
        return
    if not pending.update(confirmation_job="", confirmation_sent_at=timezone.now()):
        return
    try:
        send_or_raise(build_confirmation_message(newsletter_site, subscriber), get_newsletter_connection())
    except Exception as error:
        # The task backend logs what a task raises: hand it a text without the
        # address, and without the original exception that quotes it.
        raise MailNotDelivered(describe_send_error(error)) from None


def _enqueue_confirmation(subscriber_id: int, job: str) -> None:
    from .tasks import send_newsletter_confirmation

    try:
        send_newsletter_confirmation.using(backend=appsettings.CAST_NEWSLETTER_TASK_BACKEND).enqueue(
            subscriber_id, job
        )
    except Exception:
        logger.exception("Newsletter confirmation for subscriber %s could not be queued", subscriber_id)
        # No task holds this job, so the visitor may ask again right away.
        NewsletterSubscriber.objects.filter(pk=subscriber_id, confirmation_job=job).update(
            confirmation_sent_at=None, confirmation_job=""
        )


def subscribe(newsletter_site: NewsletterSite, email: str, *, signup_text: str = "") -> None:
    """Record a signup and queue the confirmation mail when one is due.

    ``signup_text`` is the wording of the signup form. It is stored with the time
    of the first signup; repeating a signup changes neither.

    The outcome is deliberately not reported: an already subscribed or blocked
    address behaves exactly like a new one, and a mail that cannot be sent is
    logged instead of shown, so the form cannot be used to find out who
    subscribes. The mail itself is sent by the task backend, which keeps the
    time a mail server takes out of the response when a worker runs the tasks.
    Nobody is mailed a newsletter before confirming.
    """
    blog = newsletter_site.blog
    email = normalize_newsletter_email(email)
    now = timezone.now()
    job = generate_newsletter_token()
    with transaction.atomic():
        delete_expired_pending(blog=blog, now=now)
        subscriber, _created = NewsletterSubscriber.objects.get_or_create(
            blog=blog, email=email, defaults={"signup_text": signup_text}
        )
        # One conditional update decides which of several concurrent signups sends the mail.
        claimed = (
            NewsletterSubscriber.objects.filter(pk=subscriber.pk, status=NewsletterSubscriber.Status.PENDING)
            .filter(
                Q(confirmation_sent_at__isnull=True) | Q(confirmation_sent_at__lte=now - CONFIRMATION_RESEND_INTERVAL)
            )
            .update(confirmation_sent_at=now, confirmation_job=job)
        )
        if claimed:
            transaction.on_commit(partial(_enqueue_confirmation, subscriber.pk, job))


def find_confirmable(token: str) -> NewsletterSubscriber | None:
    """Return the subscriber a confirmation link belongs to, unless it expired or is blocked."""
    subscriber = NewsletterSubscriber.objects.select_related("blog").filter(token=token).first()
    if subscriber is None or subscriber.status == NewsletterSubscriber.Status.BLOCKED:
        return None
    if subscriber.status == NewsletterSubscriber.Status.PENDING and subscriber.created < pending_cutoff():
        return None
    return subscriber


def confirm(token: str, *, confirmation_text: str = "") -> NewsletterSubscriber | None:
    """Complete the double opt-in; confirming twice is harmless.

    ``confirmation_text`` is the wording of the page with the confirmation button.
    """
    subscriber = find_confirmable(token)
    if subscriber is None:
        return None
    if subscriber.status == NewsletterSubscriber.Status.PENDING:
        now = timezone.now()
        NewsletterSubscriber.objects.filter(pk=subscriber.pk, status=NewsletterSubscriber.Status.PENDING).update(
            status=NewsletterSubscriber.Status.CONFIRMED, confirmed_at=now, confirmation_text=confirmation_text
        )
        subscriber.refresh_from_db()
    return subscriber


def store_signup_reason(token: str, reason: str) -> None:
    """Keep the voluntary answer to "Why did you sign up?"; it is deleted with the subscription."""
    NewsletterSubscriber.objects.filter(token=token, status=NewsletterSubscriber.Status.CONFIRMED).update(
        signup_reason=reason
    )


def find_subscriber(token: str) -> NewsletterSubscriber | None:
    return NewsletterSubscriber.objects.select_related("blog").filter(token=token).first()


def unsubscribe(token: str) -> None:
    """Delete the subscription behind an unsubscribe link.

    Unknown tokens are ignored so that old links keep working. Blocked rows
    stay, because they are what keeps a bounced address from being mailed, but
    lose everything that is not needed for that.
    """
    subscribers = NewsletterSubscriber.objects.filter(token=token)
    subscribers.exclude(status=NewsletterSubscriber.Status.BLOCKED).delete()
    subscribers.update(signup_text="", confirmation_text="", signup_reason="")


def block_address(email: str, *, blog: Blog | None = None, reason: str = "") -> int:
    """Stop mailing an address, for example after a hard bounce or a spam complaint.

    Call this from a project's own bounce handling, such as a django-anymail
    ``tracking`` signal receiver. Existing subscriptions of the address (on one
    blog, or on all of them) become ``blocked``; the number of changed rows is
    returned. Addresses that never signed up are not stored.
    """
    subscribers = NewsletterSubscriber.objects.filter(email=normalize_newsletter_email(email))
    if blog is not None:
        subscribers = subscribers.filter(blog=blog)
    return subscribers.exclude(status=NewsletterSubscriber.Status.BLOCKED).update(
        status=NewsletterSubscriber.Status.BLOCKED, blocked_reason=reason[:255]
    )
