"""Queue and send the newsletter issue of a post.

Guarantees:

* A post has at most one issue (a database constraint), so it is mailed once.
* Each mail is claimed in the database before it is handed to the mail
  backend. A repeated, concurrent or crashed task therefore never mails an
  address twice by itself; only an editor's explicit retry sends again.
* One mail per subscriber, each with its own unsubscribe link.
"""

from __future__ import annotations

import logging
import traceback
from collections.abc import Iterator
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ObjectDoesNotExist
from django.db import router, transaction
from django.db.models import Count, QuerySet
from django.utils import timezone
from django.utils.translation import gettext as _
from wagtail.models import Page

from cast import appsettings
from cast.models.newsletter import NewsletterDelivery, NewsletterIssue, NewsletterSettings, NewsletterSubscriber

from .mail import (
    IssueMailing,
    NewsletterError,
    NewsletterSite,
    build_issue_mailing,
    describe_send_error,
    enabled_newsletter_site_for,
    get_newsletter_connection,
    send_or_raise,
)

if TYPE_CHECKING:
    from django.core.mail.backends.base import BaseEmailBackend

    from cast.models import Blog, Post

logger = logging.getLogger(__name__)

DELIVERY_BATCH_SIZE = 100
# Stop instead of working through the whole list when the mail backend keeps
# refusing, for example because the sender address is not allowed.
MAX_CONSECUTIVE_FAILURES = 5
LONGEST_WAIT_FOR_IMAGES = timedelta(hours=6)
# A claim this old belongs to a task that died; an editor's retry may send it again.
STALE_CLAIM_AGE = timedelta(minutes=15)
TEST_SUBJECT_PREFIX = "[Test] "
TEST_TOKEN = "test"


class SendingAborted(Exception):
    """Sending stopped early; the remaining mails stay pending for a retry. The message names no address."""


def blog_for_post(post: Post) -> Blog | None:
    """Return the blog or podcast a post belongs to, or ``None`` for a post elsewhere in the tree."""
    try:
        return post.blog
    except (AttributeError, ObjectDoesNotExist):
        return None


def newsletter_site_for_post(post: Post) -> NewsletterSite:
    """Return the enabled newsletter of a post that may be mailed, or raise ``NewsletterError``."""
    blog = blog_for_post(post)
    newsletter_site = enabled_newsletter_site_for(blog) if blog is not None else None
    if newsletter_site is None:
        raise NewsletterError(_("The newsletter is not enabled for this site."))
    # Wagtail can unpublish a blog and leave its posts marked as live.
    if not post.live or post.get_ancestors().filter(live=False).exists():
        raise NewsletterError(_("Only published posts can be sent as a newsletter."))
    if post.get_view_restrictions().exists():
        raise NewsletterError(_("Posts with view restrictions are not sent as a newsletter."))
    return newsletter_site


def confirmed_subscribers(blog: Blog) -> QuerySet[NewsletterSubscriber]:
    return NewsletterSubscriber.objects.filter(blog=blog, status=NewsletterSubscriber.Status.CONFIRMED)


def _mark_enqueue_failed(issue_id: int, error: Exception) -> None:
    NewsletterIssue.objects.filter(pk=issue_id).exclude(status=NewsletterIssue.Status.SENT).update(
        status=NewsletterIssue.Status.FAILED,
        error_message=_("The send task could not be queued: %(error)s") % {"error": error},
        completed_at=timezone.now(),
    )


def enqueue_issue(issue_id: int) -> None:
    """Hand the issue to the configured Django Tasks backend."""
    from .tasks import send_newsletter_issue

    try:
        send_newsletter_issue.using(backend=appsettings.CAST_NEWSLETTER_TASK_BACKEND).enqueue(issue_id)
    except Exception as error:
        logger.exception("Newsletter issue %s could not be queued", issue_id)
        _mark_enqueue_failed(issue_id, error)


def _enqueue_on_commit(issue: NewsletterIssue) -> None:
    transaction.on_commit(partial(enqueue_issue, issue.pk), using=issue._state.db)


def queue_issue(post: Post, *, trigger: str = NewsletterIssue.Trigger.MANUAL, requested_by: Any = None) -> bool:
    """Create the issue of a post and queue its send task once the transaction commits.

    Returns ``False`` when the post already has an issue: it is not sent again.
    """
    newsletter_site = newsletter_site_for_post(post)
    if not NewsletterIssue.objects.filter(post_id=post.pk).exists() and not (
        confirmed_subscribers(newsletter_site.blog).exists()
    ):
        # An issue without recipients would use up the post's one mailing.
        raise NewsletterError(_("There are no confirmed subscribers yet."))
    user = requested_by if getattr(requested_by, "pk", None) is not None else None
    issue, created = NewsletterIssue.objects.get_or_create(
        post_id=post.pk,
        defaults={"blog_id": newsletter_site.blog.pk, "trigger": trigger, "requested_by": user},
    )
    if created:
        _enqueue_on_commit(issue)
    return created


def _audience_site(issue: NewsletterIssue) -> NewsletterSite:
    """Return the newsletter of an issue whose post may still be mailed to the issue's subscribers.

    Reads the page tree afresh on every call. The send loop asks before each
    mail, with the same rules that decide whether a post can be queued.
    """
    post = Page.objects.filter(pk=issue.post_id).specific().first()
    if post is None or issue.blog_id is None:
        raise NewsletterError(_("The post or the blog of this newsletter no longer exists."))
    newsletter_site = newsletter_site_for_post(post)
    if newsletter_site.blog.pk != issue.blog_id:
        # The deliveries belong to the subscribers of the original blog.
        raise NewsletterError(_("This post was moved to another blog after its newsletter was queued."))
    return newsletter_site


def _lock_unsent(issue: NewsletterIssue) -> bool:
    """Lock the issue row inside the current transaction; ``False`` once it is completely sent."""
    status = NewsletterIssue.objects.select_for_update().filter(pk=issue.pk).values_list("status", flat=True).first()
    return status is not None and status != NewsletterIssue.Status.SENT


def retry_issue(issue: NewsletterIssue) -> None:
    """Send what an issue still owes: failed mails and mails of a task that died.

    Mails that were handed to the mail backend by a task that then died are
    sent again here, because nobody can tell whether they left. This is the
    only place where an address can receive an issue twice.
    """
    _audience_site(issue)
    with transaction.atomic():
        if not _lock_unsent(issue):
            raise NewsletterError(_("This newsletter was already sent completely."))
        deliveries = NewsletterDelivery.objects.filter(issue=issue)
        deliveries.filter(status=NewsletterDelivery.Status.FAILED).update(
            status=NewsletterDelivery.Status.PENDING, error_message=""
        )
        deliveries.filter(
            status=NewsletterDelivery.Status.SENDING, claimed_at__lte=timezone.now() - STALE_CLAIM_AGE
        ).update(status=NewsletterDelivery.Status.PENDING)
        NewsletterIssue.objects.filter(pk=issue.pk).update(
            status=NewsletterIssue.Status.QUEUED, error_message="", completed_at=None
        )
        _enqueue_on_commit(issue)


def queue_on_first_publication(post: Post, *, user: Any = None) -> None:
    """Queue the issue when the site sends automatically; never let it break publishing."""
    try:
        # The savepoint keeps a database error in here, including one raised by the
        # settings lookups, from poisoning the publish transaction around it.
        with transaction.atomic(using=router.db_for_write(NewsletterIssue)):
            blog = blog_for_post(post)
            newsletter_site = enabled_newsletter_site_for(blog) if blog is not None else None
            if (
                newsletter_site is not None
                and newsletter_site.settings.send_mode == NewsletterSettings.SendMode.FIRST_PUBLICATION
            ):
                queue_issue(post, trigger=NewsletterIssue.Trigger.AUTOMATIC, requested_by=user)
    except NewsletterError as error:
        logger.info("Newsletter not queued for post %s: %s", post.pk, error)
    except Exception:
        logger.exception("Newsletter could not be queued for post %s", post.pk)


def send_test_message(post: Post, to: str) -> None:
    """Send the issue mail of a post to one address, marked as a test."""
    newsletter_site = newsletter_site_for_post(post)
    recipient = NewsletterSubscriber(blog=newsletter_site.blog, email=to, token=TEST_TOKEN)
    mailing = build_issue_mailing(newsletter_site, post)
    send_or_raise(mailing.message_for(recipient, subject_prefix=TEST_SUBJECT_PREFIX), get_newsletter_connection())


def delivery_counts(issue: NewsletterIssue) -> dict[str, int]:
    """Number of deliveries per status, with every status present."""
    counts = {status: 0 for status in NewsletterDelivery.Status.values}
    rows = NewsletterDelivery.objects.filter(issue=issue).values("status").annotate(total=Count("pk"))
    counts.update({row["status"]: row["total"] for row in rows})
    return counts


def _start(issue: NewsletterIssue, blog: Blog) -> bool:
    """Mark the issue as running and, on its first run, fix the list of recipients.

    Returns ``False`` when another task completed the issue in the meantime.
    """
    with transaction.atomic():
        if not _lock_unsent(issue):
            return False
        NewsletterIssue.objects.filter(pk=issue.pk).update(status=NewsletterIssue.Status.SENDING, error_message="")
        if NewsletterIssue.objects.filter(pk=issue.pk, started_at__isnull=True).update(started_at=timezone.now()):
            subscriber_ids = confirmed_subscribers(blog).values_list("pk", flat=True)
            NewsletterDelivery.objects.bulk_create(
                (NewsletterDelivery(issue=issue, subscriber_id=subscriber_id) for subscriber_id in subscriber_ids),
                batch_size=500,
                ignore_conflicts=True,
            )
    return True


def _pending_deliveries(issue: NewsletterIssue) -> Iterator[NewsletterDelivery]:
    """Yield pending deliveries in primary-key batches, re-reading subscribers per batch."""
    last_pk = 0
    while True:
        batch = list(
            NewsletterDelivery.objects.filter(
                issue=issue,
                status=NewsletterDelivery.Status.PENDING,
                subscriber__status=NewsletterSubscriber.Status.CONFIRMED,
                pk__gt=last_pk,
            )
            .select_related("subscriber")
            .order_by("pk")[:DELIVERY_BATCH_SIZE]
        )
        if not batch:
            return
        yield from batch
        last_pk = batch[-1].pk


def _close_quietly(connection: BaseEmailBackend) -> None:
    try:
        connection.close()
    except Exception as error:
        # No traceback: after a failed send it would chain to the error that quotes the recipient.
        logger.debug("Closing the newsletter mail connection failed: %s", describe_send_error(error))


def _deliver(issue: NewsletterIssue, mailing: IssueMailing) -> None:
    connection = get_newsletter_connection()
    consecutive_failures = 0
    try:
        for delivery in _pending_deliveries(issue):
            # An editor may unpublish, restrict or move the post while the mailing runs.
            _audience_site(issue)
            # The claim is the at-most-once guard: only one task wins it, and only
            # while the subscriber is still confirmed.
            claimed = NewsletterDelivery.objects.filter(
                pk=delivery.pk,
                status=NewsletterDelivery.Status.PENDING,
                subscriber__status=NewsletterSubscriber.Status.CONFIRMED,
            ).update(status=NewsletterDelivery.Status.SENDING, claimed_at=timezone.now())
            if not claimed:
                continue
            assert delivery.subscriber is not None
            try:
                send_or_raise(mailing.message_for(delivery.subscriber), connection)
            except Exception as exc:
                error = describe_send_error(exc)
                # Drop a possibly broken connection so the next mail opens a fresh one.
                _close_quietly(connection)
                logger.warning("Newsletter issue %s: delivery %s failed: %s", issue.pk, delivery.pk, error)
                NewsletterDelivery.objects.filter(pk=delivery.pk).update(
                    status=NewsletterDelivery.Status.FAILED, error_message=error[:500]
                )
                consecutive_failures += 1
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    raise SendingAborted(
                        _("Stopped after %(count)d failed mails in a row. Last error: %(error)s")
                        % {"count": consecutive_failures, "error": error}
                    ) from None
                continue
            consecutive_failures = 0
            NewsletterDelivery.objects.filter(pk=delivery.pk).update(status=NewsletterDelivery.Status.SENT)
    finally:
        _close_quietly(connection)


def _finish(issue: NewsletterIssue, *, error: str = "") -> None:
    """Store the outcome; a completely sent issue drops its per-recipient rows."""
    with transaction.atomic():
        if not _lock_unsent(issue):
            # Another task completed the issue and already stored its totals.
            return
        deliveries = NewsletterDelivery.objects.filter(issue=issue)
        # Whoever unsubscribed or was blocked before their mail went out is no longer a recipient.
        deliveries.filter(status=NewsletterDelivery.Status.PENDING).exclude(
            subscriber__status=NewsletterSubscriber.Status.CONFIRMED
        ).delete()
        counts = delivery_counts(issue)
        recipients = sum(counts.values())
        if not error and not recipients:
            # Everybody left before a single mail went out. Keep the post's one mailing for later.
            logger.info("Newsletter issue %s had no recipients left and was dropped", issue.pk)
            NewsletterIssue.objects.filter(pk=issue.pk).delete()
            return
        unfinished = counts[NewsletterDelivery.Status.PENDING] + counts[NewsletterDelivery.Status.SENDING]
        failed = counts[NewsletterDelivery.Status.FAILED]
        update: dict[str, Any] = {
            "recipient_count": recipients,
            "sent_count": counts[NewsletterDelivery.Status.SENT],
            "failed_count": failed,
            "error_message": error,
        }
        if error or (failed and not unfinished):
            update.update(status=NewsletterIssue.Status.FAILED, completed_at=timezone.now())
        elif not unfinished:
            update.update(status=NewsletterIssue.Status.SENT, completed_at=timezone.now())
        # Otherwise another task still holds claims; it stores the final outcome.
        NewsletterIssue.objects.filter(pk=issue.pk).update(**update)
        if update.get("status") == NewsletterIssue.Status.SENT:
            deliveries.delete()


def waits_for_images(issue_id: int) -> bool:
    """Whether the conversion service still works on images of this issue. A mail keeps its image addresses.

    Without that, a mail would link to the originals of many megabytes, and to nothing instead of a HEIC.
    After a while it is sent nevertheless.
    """
    from cast.image_conversion import is_waiting
    from cast.mediahelm import is_configured
    from cast.rendition_tasks import create_post_renditions_now

    issue = NewsletterIssue.objects.select_related("post").filter(pk=issue_id).first()
    if not is_configured() or issue is None or issue.created < timezone.now() - LONGEST_WAIT_FOR_IMAGES:
        return False
    try:
        if _audience_site(issue).settings.content != NewsletterSettings.Content.FULL:
            return False
    except NewsletterError:
        return False  # Sending notes the reason.
    create_post_renditions_now(issue.post)
    return any(is_waiting(image) for _, image in issue.post.get_all_images())


def send_issue(issue_id: int) -> None:
    """Send one issue; safe to run repeatedly and concurrently."""
    from cast.rendition_tasks import create_post_renditions_now

    issue = NewsletterIssue.objects.select_related("post", "blog").filter(pk=issue_id).first()
    if issue is None or issue.status == NewsletterIssue.Status.SENT:
        return
    try:
        newsletter_site = _audience_site(issue)
        if newsletter_site.settings.content == NewsletterSettings.Content.FULL:
            # Do not wait for the queued tasks: a mail keeps its image addresses.
            create_post_renditions_now(issue.post)
        mailing = build_issue_mailing(newsletter_site, issue.post)
        if not _start(issue, newsletter_site.blog):
            return
        _deliver(issue, mailing)
    except (NewsletterError, SendingAborted) as error:
        # Nobody waits for the task, so the log has to tell. These texts name no address.
        logger.error("Newsletter issue %s was not sent: %s", issue_id, error)
        _finish(issue, error=str(error))
        return
    except Exception as error:
        # Exception texts can quote subscriber addresses. Keep the place of the
        # failure for the log and let the task fail with a text that names no one.
        description = describe_send_error(error)
        frames = "".join(traceback.format_tb(error.__traceback__))
        logger.error("Newsletter issue %s failed with %s\n%s", issue_id, description, frames)
        _finish(issue, error=description)
        raise SendingAborted(description) from None
    _finish(issue)
