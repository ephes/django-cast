from datetime import timedelta

import pytest
from django.core import mail
from django.db import connection
from django.utils import timezone
from wagtail.images.models import Image
from wagtail.models import Page, PageViewRestriction

from cast import rendition_tasks
from cast.models import NewsletterDelivery, NewsletterIssue, NewsletterSettings, NewsletterSubscriber
from cast.newsletter import sending
from cast.newsletter.mail import MailNotDelivered, NewsletterError
from cast.newsletter.sending import (
    MAX_CONSECUTIVE_FAILURES,
    STALE_CLAIM_AGE,
    blog_for_post,
    delivery_counts,
    queue_issue,
    retry_issue,
    send_issue,
    send_test_message,
)
from cast.newsletter.tasks import send_newsletter_issue
from tests.factories import PostFactory

Status = NewsletterIssue.Status
DeliveryStatus = NewsletterDelivery.Status
pytestmark = pytest.mark.django_db


@pytest.fixture()
def queue(django_capture_on_commit_callbacks):
    """Queue an issue and run the task the way a committed request would."""

    def run(post, **kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            return queue_issue(post, **kwargs)

    return run


@pytest.fixture()
def retry(django_capture_on_commit_callbacks):
    def run(issue):
        with django_capture_on_commit_callbacks(execute=True):
            retry_issue(issue)
        issue.refresh_from_db()

    return run


def recipients():
    return sorted(message.to[0] for message in mail.outbox)


def test_post_is_mailed_once_to_each_confirmed_subscriber(newsletter_settings, post, subscribe_to, queue, user):
    alice = subscribe_to("alice@example.org")
    bob = subscribe_to("bob@example.org")
    subscribe_to("pending@example.org", status=NewsletterSubscriber.Status.PENDING)
    subscribe_to("blocked@example.org", status=NewsletterSubscriber.Status.BLOCKED)

    assert queue(post, requested_by=user) is True

    assert recipients() == ["alice@example.org", "bob@example.org"]
    for message, subscriber in zip(sorted(mail.outbox, key=lambda m: m.to[0]), (alice, bob), strict=True):
        assert message.to == [subscriber.email]
        assert message.extra_headers["List-Unsubscribe"].endswith(f"/unsubscribe/{subscriber.token}/>")
        assert message.from_email == "Test Blog <newsletter@example.org>"
    issue = NewsletterIssue.objects.get(post=post)
    assert (issue.status, issue.trigger, issue.requested_by) == (Status.SENT, "manual", user)
    assert (issue.recipient_count, issue.sent_count, issue.failed_count) == (2, 2, 0)
    assert issue.started_at is not None and issue.completed_at is not None
    assert not NewsletterDelivery.objects.exists()


def test_post_is_never_sent_twice(newsletter_settings, post, subscribe_to, queue):
    subscribe_to("alice@example.org")
    assert queue(post) is True

    subscribe_to("late@example.org")
    assert queue(post) is False
    send_issue(NewsletterIssue.objects.get().pk)
    send_newsletter_issue.func(NewsletterIssue.objects.get().pk)

    assert recipients() == ["alice@example.org"]
    with pytest.raises(NewsletterError, match="already sent"):
        retry_issue(NewsletterIssue.objects.get())


def test_subscribers_of_another_blog_are_not_mailed(newsletter_settings, post, podcast, subscribe_to, queue):
    subscribe_to("blog@example.org")
    subscribe_to("podcast@example.org", blog=podcast)

    queue(post)

    assert recipients() == ["blog@example.org"]


def test_queueing_is_refused_without_subscribers_so_the_post_keeps_its_mailing(newsletter_settings, post, queue):
    with pytest.raises(NewsletterError, match="no confirmed subscribers"):
        queue(post)

    assert not NewsletterIssue.objects.exists()


def test_queueing_is_refused_for_disabled_unpublished_and_restricted_posts(site, blog, post, subscribe_to, queue):
    subscribe_to("alice@example.org")
    with pytest.raises(NewsletterError, match="not enabled"):
        queue(post)

    NewsletterSettings.objects.filter(site=site).update(enabled=True)
    draft = PostFactory(owner=blog.owner, parent=blog, title="draft", slug="draft", body="[]", live=False)
    with pytest.raises(NewsletterError, match="Only published posts"):
        queue(draft)

    PageViewRestriction.objects.create(page=blog, restriction_type=PageViewRestriction.LOGIN)
    with pytest.raises(NewsletterError, match="view restrictions"):
        queue(post)

    assert mail.outbox == []
    assert not NewsletterIssue.objects.exists()


def test_post_outside_a_blog_has_no_newsletter(site, newsletter_settings):
    orphan = PostFactory(parent=site.root_page, title="orphan", slug="orphan", body="[]")

    assert blog_for_post(orphan) is None
    with pytest.raises(NewsletterError, match="not enabled"):
        queue_issue(orphan)


def test_failed_mail_is_recorded_and_only_it_is_retried(
    newsletter_settings, post, subscribe_to, queue, retry, flaky_backend, caplog
):
    subscribe_to("alice@example.org")
    subscribe_to("bob@example.org")
    flaky_backend.fail_for = {"bob@example.org"}

    queue(post)

    issue = NewsletterIssue.objects.get()
    assert (issue.status, issue.recipient_count, issue.sent_count, issue.failed_count) == (Status.FAILED, 2, 1, 1)
    failed = NewsletterDelivery.objects.get(status=DeliveryStatus.FAILED)
    # Backends quote the address in their errors; neither the row nor the log keeps it.
    assert failed.error_message == "ConnectionError"
    assert "bob@example.org" not in caplog.text
    assert recipients() == ["alice@example.org"]

    flaky_backend.fail_for = set()
    retry(issue)

    assert recipients() == ["alice@example.org", "bob@example.org"]
    assert (issue.status, issue.sent_count, issue.failed_count, issue.error_message) == (Status.SENT, 2, 0, "")
    assert not NewsletterDelivery.objects.exists()


def test_sending_stops_after_repeated_failures_and_resumes(
    newsletter_settings, post, subscribe_to, queue, retry, flaky_backend, caplog
):
    addresses = [f"reader{number}@example.org" for number in range(MAX_CONSECUTIVE_FAILURES + 3)]
    for address in addresses:
        subscribe_to(address)
    flaky_backend.fail_for = set(addresses)

    queue(post)

    issue = NewsletterIssue.objects.get()
    counts = delivery_counts(issue)
    assert issue.status == Status.FAILED
    assert issue.error_message == (
        f"Stopped after {MAX_CONSECUTIVE_FAILURES} failed mails in a row. Last error: ConnectionError"
    )
    [logged] = [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]
    assert logged == f"Newsletter issue {issue.pk} was not sent: {issue.error_message}"
    assert (counts["failed"], counts["pending"], counts["sent"]) == (MAX_CONSECUTIVE_FAILURES, 3, 0)
    # A broken connection is dropped after every failure, and once more at the end.
    assert flaky_backend.closed == MAX_CONSECUTIVE_FAILURES + 1

    flaky_backend.fail_for = set()
    retry(issue)

    assert recipients() == sorted(addresses)
    assert (issue.status, issue.sent_count) == (Status.SENT, len(addresses))


def test_backend_that_reports_no_delivery_counts_as_failure(
    newsletter_settings, post, subscribe_to, queue, use_newsletter_backend
):
    subscribe_to("alice@example.org")
    use_newsletter_backend("tests.newsletter.backends.SilentBackend")

    queue(post)

    assert NewsletterIssue.objects.get().status == Status.FAILED
    assert NewsletterDelivery.objects.get().error_message == "The mail backend reported no delivery."


def test_failed_close_after_a_failed_mail_logs_no_address(
    newsletter_settings, post, subscribe_to, queue, flaky_backend, mocker, caplog
):
    subscribe_to("alice@example.org")
    flaky_backend.fail_for = {"alice@example.org"}
    mocker.patch.object(flaky_backend, "close", side_effect=OSError("close failed"))
    caplog.set_level("DEBUG", logger="cast.newsletter.sending")

    queue(post)

    assert "Closing the newsletter mail connection failed: OSError" in caplog.text
    assert "alice@example.org" not in caplog.text


def test_connection_that_fails_to_close_does_not_fail_the_issue(
    newsletter_settings, post, subscribe_to, queue, use_newsletter_backend
):
    subscribe_to("alice@example.org")
    use_newsletter_backend("tests.newsletter.backends.BrokenCloseBackend")

    queue(post)

    assert NewsletterIssue.objects.get().status == Status.SENT


def test_claimed_mail_is_not_sent_by_a_second_task_until_an_editor_retries(
    newsletter_settings, post, subscribe_to, retry
):
    alice = subscribe_to("alice@example.org")
    bob = subscribe_to("bob@example.org")
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog, status=Status.SENDING, started_at=timezone.now())
    in_flight = NewsletterDelivery.objects.create(
        issue=issue, subscriber=alice, status=DeliveryStatus.SENDING, claimed_at=timezone.now()
    )
    NewsletterDelivery.objects.create(issue=issue, subscriber=bob)

    send_issue(issue.pk)

    issue.refresh_from_db()
    assert recipients() == ["bob@example.org"]
    assert (issue.status, issue.sent_count, issue.completed_at) == (Status.SENDING, 1, None)

    # A fresh claim may belong to a running task: a retry leaves it alone.
    retry(issue)
    assert recipients() == ["bob@example.org"]
    assert issue.status == Status.SENDING

    NewsletterDelivery.objects.filter(pk=in_flight.pk).update(claimed_at=timezone.now() - STALE_CLAIM_AGE)
    retry(issue)
    assert recipients() == ["alice@example.org", "bob@example.org"]
    assert issue.status == Status.SENT


def test_recipients_are_fixed_when_sending_starts_and_leavers_are_skipped(newsletter_settings, post, subscribe_to):
    alice = subscribe_to("alice@example.org")
    bob = subscribe_to("bob@example.org")
    carol = subscribe_to("carol@example.org")
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog)
    assert sending._start(issue, post.blog) is True
    assert sending._start(issue, post.blog) is True
    assert NewsletterDelivery.objects.filter(issue=issue).count() == 3

    subscribe_to("late@example.org")
    alice.delete()
    NewsletterSubscriber.objects.filter(pk=bob.pk).update(status=NewsletterSubscriber.Status.BLOCKED)
    send_issue(issue.pk)

    issue.refresh_from_db()
    assert recipients() == [carol.email]
    assert (issue.status, issue.recipient_count, issue.sent_count) == (Status.SENT, 1, 1)


def test_subscriber_leaving_between_selection_and_claim_gets_no_mail(newsletter_settings, post, subscribe_to, mocker):
    alice = subscribe_to("alice@example.org")
    subscribe_to("bob@example.org")
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog)
    original = sending._pending_deliveries

    def unsubscribe_while_iterating(issue):
        for delivery in original(issue):
            NewsletterSubscriber.objects.filter(pk=alice.pk).delete()
            yield delivery

    mocker.patch.object(sending, "_pending_deliveries", unsubscribe_while_iterating)

    send_issue(issue.pk)

    issue.refresh_from_db()
    assert recipients() == ["bob@example.org"]
    assert (issue.status, issue.recipient_count, issue.sent_count) == (Status.SENT, 1, 1)


def test_issue_whose_audience_left_before_sending_keeps_the_post_sendable(
    newsletter_settings, post, subscribe_to, queue
):
    alice = subscribe_to("alice@example.org")
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog)
    alice.delete()

    send_issue(issue.pk)

    assert mail.outbox == []
    assert not NewsletterIssue.objects.exists()
    subscribe_to("bob@example.org")
    assert queue(post) is True
    assert recipients() == ["bob@example.org"]


def test_late_task_cannot_reopen_or_zero_a_completed_issue(newsletter_settings, post, subscribe_to, queue, mocker):
    subscribe_to("alice@example.org")
    queue(post)
    issue = NewsletterIssue.objects.get()
    stale = NewsletterIssue.objects.get()
    stale.status = Status.SENDING  # what a task saw before the other one finished
    mocker.patch.object(
        NewsletterIssue.objects,
        "select_related",
        return_value=mocker.Mock(filter=mocker.Mock(return_value=mocker.Mock(first=mocker.Mock(return_value=stale)))),
    )

    send_issue(issue.pk)
    sending._finish(stale)
    sending._finish(stale, error="late failure")

    issue.refresh_from_db()
    assert recipients() == ["alice@example.org"]
    assert (issue.status, issue.recipient_count, issue.sent_count, issue.error_message) == (Status.SENT, 1, 1, "")


def test_post_moved_to_another_blog_is_not_sent_to_either_audience(
    newsletter_settings, post, podcast, subscribe_to, queue, retry, flaky_backend
):
    subscribe_to("blog@example.org")
    subscribe_to("podcast@example.org", blog=podcast)
    flaky_backend.fail_for = {"blog@example.org"}
    queue(post)
    flaky_backend.fail_for = set()
    issue = NewsletterIssue.objects.get()
    post.move(podcast, pos="last-child")

    with pytest.raises(NewsletterError, match="moved to another blog"):
        retry_issue(issue)
    NewsletterIssue.objects.filter(pk=issue.pk).update(status=Status.QUEUED)
    send_issue(issue.pk)

    issue.refresh_from_db()
    assert mail.outbox == []
    assert issue.status == Status.FAILED
    assert issue.error_message == "This post was moved to another blog after its newsletter was queued."


def test_live_post_below_an_unpublished_blog_is_not_sent(newsletter_settings, blog, post, subscribe_to, queue):
    subscribe_to("alice@example.org")
    type(blog).objects.filter(pk=blog.pk).update(live=False)

    with pytest.raises(NewsletterError, match="Only published posts"):
        queue(post)

    assert mail.outbox == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("move", "This post was moved to another blog after its newsletter was queued."),
        ("unpublish", "Only published posts can be sent as a newsletter."),
        ("unpublish_blog", "Only published posts can be sent as a newsletter."),
        ("restrict", "Posts with view restrictions are not sent as a newsletter."),
        ("disable", "The newsletter is not enabled for this site."),
    ],
)
def test_sending_stops_when_the_post_may_no_longer_be_mailed(
    newsletter_settings, site, blog, post, podcast, subscribe_to, mocker, change, error
):
    subscribe_to("alice@example.org")
    subscribe_to("bob@example.org")
    subscribe_to("podcast@example.org", blog=podcast)
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog)
    original = sending._pending_deliveries

    def editor_acts():
        if change == "move":
            type(post).objects.get(pk=post.pk).move(podcast, pos="last-child")
        elif change == "unpublish":
            type(post).objects.filter(pk=post.pk).update(live=False)
        elif change == "unpublish_blog":
            type(blog).objects.filter(pk=blog.pk).update(live=False)
        elif change == "restrict":
            # On the blog, so the post inherits it.
            PageViewRestriction.objects.create(page=blog, restriction_type=PageViewRestriction.LOGIN)
        else:
            NewsletterSettings.objects.filter(site=site).update(enabled=False)

    def change_after_first_mail(issue):
        for number, delivery in enumerate(original(issue)):
            if number == 1:
                editor_acts()
            yield delivery

    mocker.patch.object(sending, "_pending_deliveries", change_after_first_mail)

    send_issue(issue.pk)

    issue.refresh_from_db()
    assert len(mail.outbox) == 1
    assert (issue.status, issue.error_message) == (Status.FAILED, error)
    assert delivery_counts(issue)["pending"] == 1


def test_task_of_a_deleted_post_does_nothing(newsletter_settings, post, subscribe_to, mocker):
    subscribe_to("alice@example.org")
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog)
    mocker.patch.object(sending.Page.objects, "filter", return_value=Page.objects.none())

    send_issue(issue.pk)

    assert mail.outbox == []
    issue.refresh_from_db()
    assert issue.error_message == "The post or the blog of this newsletter no longer exists."


def test_deleting_the_original_blog_keeps_the_post_marked_as_sent(
    newsletter_settings, post, podcast, subscribe_to, queue
):
    subscribe_to("alice@example.org")
    queue(post)
    old_blog = post.blog
    type(post).objects.get(pk=post.pk).move(podcast, pos="last-child")
    type(old_blog).objects.get(pk=old_blog.pk).delete()
    subscribe_to("alice@example.org", blog=podcast)
    moved = type(post).objects.get(pk=post.pk)

    issue = NewsletterIssue.objects.get(post=moved)
    assert (issue.blog, issue.status, issue.sent_count) == (None, Status.SENT, 1)
    assert queue(moved) is False
    assert recipients() == ["alice@example.org"]


def test_unfinished_issue_of_a_deleted_blog_is_not_sent(newsletter_settings, post, podcast, subscribe_to):
    subscribe_to("alice@example.org", blog=podcast)
    issue = NewsletterIssue.objects.create(post=post, blog=None, status=Status.FAILED)

    with pytest.raises(NewsletterError, match="no longer exists"):
        retry_issue(issue)
    send_issue(issue.pk)

    issue.refresh_from_db()
    assert mail.outbox == []
    assert issue.error_message == "The post or the blog of this newsletter no longer exists."


def test_unexpected_error_fails_the_task_without_quoting_addresses(
    newsletter_settings, post, subscribe_to, mocker, caplog
):
    subscribe_to("alice@example.org")
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog)
    mocker.patch.object(sending, "_deliver", side_effect=RuntimeError("lost alice@example.org"))

    with pytest.raises(sending.SendingAborted) as failure:
        send_issue(issue.pk)

    issue.refresh_from_db()
    assert (issue.status, issue.error_message, str(failure.value)) == (Status.FAILED, "RuntimeError", "RuntimeError")
    assert failure.value.__suppress_context__ is True
    # The log names the place of the failure, not the exception text.
    assert "in send_issue" in caplog.text
    assert "alice@example.org" not in caplog.text


def test_counts_survive_a_subscriber_who_unsubscribes_after_their_mail(
    newsletter_settings, post, subscribe_to, queue, retry, flaky_backend
):
    alice = subscribe_to("alice@example.org")
    subscribe_to("bob@example.org")
    flaky_backend.fail_for = {"bob@example.org"}
    queue(post)

    alice.delete()
    flaky_backend.fail_for = set()
    issue = NewsletterIssue.objects.get()
    retry(issue)

    assert (issue.status, issue.recipient_count, issue.sent_count) == (Status.SENT, 2, 2)


def test_deliveries_are_read_in_batches(newsletter_settings, post, subscribe_to, queue, mocker):
    mocker.patch.object(sending, "DELIVERY_BATCH_SIZE", 2)
    for number in range(5):
        subscribe_to(f"reader{number}@example.org")

    queue(post)

    assert len(mail.outbox) == 5
    assert NewsletterIssue.objects.get().sent_count == 5


def test_issue_of_a_post_that_went_offline_is_not_sent(newsletter_settings, post, subscribe_to):
    subscribe_to("alice@example.org")
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog)
    type(post).objects.filter(pk=post.pk).update(live=False)

    send_issue(issue.pk)

    issue.refresh_from_db()
    assert mail.outbox == []
    assert (issue.status, issue.error_message) == (Status.FAILED, "Only published posts can be sent as a newsletter.")
    with pytest.raises(NewsletterError, match="Only published posts"):
        retry_issue(issue)


@pytest.mark.parametrize("content, fails", [("full", False), ("full", True), ("teaser", False)])
def test_images_get_their_renditions_before_the_mail_is_written(
    newsletter_settings, post_with_image, image, subscribe_to, queue, monkeypatch, content, fails
):
    subscribe_to("alice@example.org")
    newsletter_settings.content = content
    newsletter_settings.save()
    image.renditions.all().delete()
    if fails:
        # One unreadable original affects neither the other images nor the mail.
        broken = Image.objects.create(title="broken", file=image.file.name)
        generate = Image.generate_rendition_file

        def generate_rendition_file(self, *args, **kwargs):
            if self.pk == broken.pk:
                raise OSError
            return generate(self, *args, **kwargs)

        monkeypatch.setattr(Image, "generate_rendition_file", generate_rendition_file)
        post_with_image.images.add(broken)
        find_missing = rendition_tasks.get_obsolete_and_missing_rendition_strings

        def find_broken_first(*args, **kwargs):
            obsolete, missing = find_missing(*args, **kwargs)
            return obsolete, {pk: missing[pk] for pk in (broken.pk, image.pk)}

        monkeypatch.setattr(rendition_tasks, "get_obsolete_and_missing_rendition_strings", find_broken_first)
    had_renditions = []
    build = sending.build_issue_mailing

    def build_mailing(*args):
        had_renditions.append(image.renditions.exists())
        return build(*args)

    monkeypatch.setattr(sending, "build_issue_mailing", build_mailing)
    queue(post_with_image)

    assert had_renditions == [content == "full"]
    assert recipients() == ["alice@example.org"]


def test_missing_issue_is_ignored():
    send_issue(987654)


def test_task_backend_is_configurable_and_a_missing_one_is_reported(
    newsletter_settings, post, subscribe_to, queue, settings
):
    subscribe_to("alice@example.org")
    settings.CAST_NEWSLETTER_TASK_BACKEND = "missing"

    queue(post)

    issue = NewsletterIssue.objects.get()
    assert mail.outbox == []
    assert issue.status == Status.FAILED
    assert issue.error_message.startswith("The send task could not be queued:")

    settings.CAST_NEWSLETTER_TASK_BACKEND = "cast_transcripts"
    with pytest.MonkeyPatch.context() as patch:
        used = []
        original = send_newsletter_issue.using
        patch.setattr(
            type(send_newsletter_issue), "using", lambda self, **kwargs: used.append(kwargs) or original(**kwargs)
        )
        sending.enqueue_issue(issue.pk)

    assert used == [{"backend": "cast_transcripts"}]
    assert recipients() == ["alice@example.org"]
    issue.refresh_from_db()
    assert issue.status == Status.SENT


def test_test_mail_goes_to_one_address_and_creates_no_issue(newsletter_settings, post, use_newsletter_backend):
    send_test_message(post, "editor@example.org")

    [message] = mail.outbox
    assert message.to == ["editor@example.org"]
    assert message.subject == "[Test] test entry – test blog"
    assert message.extra_headers["List-Unsubscribe"] == "<http://localhost/cast/newsletter/unsubscribe/test/>"

    use_newsletter_backend("tests.newsletter.backends.SilentBackend")
    with pytest.raises(MailNotDelivered):
        send_test_message(post, "editor@example.org")
    assert not NewsletterIssue.objects.exists()
    assert not NewsletterSubscriber.objects.exists()


class TestFirstPublication:
    @pytest.fixture()
    def automatic(self, site, newsletter_settings):
        NewsletterSettings.objects.filter(site=site).update(send_mode=NewsletterSettings.SendMode.FIRST_PUBLICATION)

    @pytest.fixture()
    def draft(self, blog):
        return PostFactory(owner=blog.owner, parent=blog, title="fresh post", slug="fresh", body="[]", live=False)

    @pytest.fixture()
    def publish(self, django_capture_on_commit_callbacks):
        def run(page, **kwargs):
            with django_capture_on_commit_callbacks(execute=True):
                page.save_revision().publish(**kwargs)
            page.refresh_from_db()

        return run

    def test_first_publication_sends_once(self, automatic, draft, subscribe_to, publish, admin_user):
        subscribe_to("alice@example.org")

        publish(draft, user=admin_user)
        publish(draft)

        assert recipients() == ["alice@example.org"]
        issue = NewsletterIssue.objects.get(post=draft)
        assert (issue.status, issue.trigger, issue.requested_by) == (Status.SENT, "automatic", admin_user)

    def test_manual_mode_does_not_send_on_publication(self, newsletter_settings, draft, subscribe_to, publish):
        subscribe_to("alice@example.org")

        publish(draft)

        assert mail.outbox == []
        assert not NewsletterIssue.objects.exists()

    def test_republishing_an_older_post_does_not_send(self, automatic, post, subscribe_to, publish):
        subscribe_to("alice@example.org")
        type(post).objects.filter(pk=post.pk).update(first_published_at=timezone.now() - timedelta(days=400))
        post.refresh_from_db()

        publish(post)

        assert mail.outbox == []

    def test_scheduled_post_is_sent_when_it_goes_live(self, automatic, draft, subscribe_to, publish):
        subscribe_to("alice@example.org")
        draft.go_live_at = timezone.now() + timedelta(days=1)

        publish(draft)

        assert draft.live is False
        assert mail.outbox == []
        assert not NewsletterIssue.objects.exists()

        draft.go_live_at = timezone.now() - timedelta(minutes=1)
        publish(draft)

        assert draft.live is True
        assert recipients() == ["alice@example.org"]

    def test_copy_of_a_live_post_is_not_sent(self, automatic, post, subscribe_to, django_capture_on_commit_callbacks):
        subscribe_to("alice@example.org")

        with django_capture_on_commit_callbacks(execute=True):
            post.copy(update_attrs={"slug": "copy", "title": "copy"})

        assert mail.outbox == []

    def test_publication_without_subscribers_keeps_the_mailing_for_later(self, automatic, draft, publish, caplog):
        with caplog.at_level("INFO", logger="cast.newsletter.sending"):
            publish(draft)

        assert draft.live is True
        assert not NewsletterIssue.objects.exists()
        assert "There are no confirmed subscribers yet." in caplog.text

    @pytest.mark.parametrize("broken", ["queue_issue", "enabled_newsletter_site_for", "blog_for_post"])
    def test_newsletter_failure_never_blocks_publication(
        self, automatic, draft, subscribe_to, publish, mocker, broken
    ):
        subscribe_to("alice@example.org")
        mocker.patch.object(sending, broken, side_effect=RuntimeError("database is down"))

        publish(draft)

        assert draft.live is True
        assert mail.outbox == []

    def test_database_error_in_the_newsletter_does_not_poison_the_publish_transaction(
        self, automatic, draft, subscribe_to, publish, mocker
    ):
        subscribe_to("alice@example.org")

        def broken_lookup(blog):
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM cast_newsletter_table_that_does_not_exist")

        mocker.patch.object(sending, "enabled_newsletter_site_for", side_effect=broken_lookup)

        publish(draft)

        assert draft.live is True
        assert type(draft).objects.filter(pk=draft.pk, live=True).exists()
