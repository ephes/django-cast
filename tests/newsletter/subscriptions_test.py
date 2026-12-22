from datetime import timedelta

import pytest
from django.core import mail
from django.core.management import call_command
from django.utils import timezone

from cast.models import NewsletterSettings, NewsletterSubscriber
from cast.newsletter import subscriptions
from cast.newsletter.mail import MailNotDelivered, newsletter_site_for
from cast.newsletter.subscriptions import (
    CONFIRMATION_RESEND_INTERVAL,
    block_address,
    confirm,
    delete_expired_pending,
    find_confirmable,
    find_subscriber,
    send_confirmation,
    signup_allowed,
    unsubscribe,
)
from tests.newsletter.backends import FlakyBackend

Status = NewsletterSubscriber.Status
pytestmark = pytest.mark.django_db


@pytest.fixture()
def newsletter_site(blog, newsletter_settings):
    return newsletter_site_for(blog)


@pytest.fixture()
def subscribe(django_capture_on_commit_callbacks):
    """Sign up and run the queued confirmation task the way a committed request would."""

    def run(newsletter_site, email):
        with django_capture_on_commit_callbacks(execute=True):
            subscriptions.subscribe(newsletter_site, email)

    return run


def age(subscriber, **fields):
    NewsletterSubscriber.objects.filter(pk=subscriber.pk).update(**fields)
    subscriber.refresh_from_db()


def test_signup_creates_a_pending_subscriber_and_sends_one_confirmation(newsletter_site, blog, subscribe):
    subscribe(newsletter_site, " Reader@Example.org ")

    subscriber = NewsletterSubscriber.objects.get()
    assert (subscriber.blog_id, subscriber.email, subscriber.status) == (blog.pk, "reader@example.org", Status.PENDING)
    assert subscriber.confirmed_at is None
    assert subscriber.confirmation_sent_at is not None
    [message] = mail.outbox
    assert message.to == ["reader@example.org"]
    assert f"/cast/newsletter/confirm/{subscriber.token}/" in message.body


def test_repeated_signup_cannot_flood_an_address(newsletter_site, subscribe):
    subscribe(newsletter_site, "reader@example.org")
    subscribe(newsletter_site, "reader@example.org")
    subscribe(newsletter_site, "READER@example.org")

    assert NewsletterSubscriber.objects.count() == 1
    assert len(mail.outbox) == 1


def test_confirmation_is_sent_again_after_the_resend_interval(newsletter_site, subscribe):
    subscribe(newsletter_site, "reader@example.org")
    subscriber = NewsletterSubscriber.objects.get()
    age(subscriber, confirmation_sent_at=timezone.now() - CONFIRMATION_RESEND_INTERVAL - timedelta(seconds=1))

    subscribe(newsletter_site, "reader@example.org")

    assert len(mail.outbox) == 2
    assert all(subscriber.token in message.body for message in mail.outbox)


@pytest.mark.parametrize("status", [Status.CONFIRMED, Status.BLOCKED])
def test_signup_of_a_known_address_sends_nothing_and_changes_nothing(newsletter_site, subscribe_to, status, subscribe):
    subscriber = subscribe_to("reader@example.org", status=status)

    subscribe(newsletter_site, "reader@example.org")

    assert mail.outbox == []
    subscriber.refresh_from_db()
    assert subscriber.status == status


@pytest.mark.parametrize("backend", ["FlakyBackend", "SilentBackend"])
def test_failed_confirmation_mail_is_not_shown_and_counts_as_the_attempt(
    newsletter_site, settings, subscribe, backend, caplog, use_newsletter_backend
):
    use_newsletter_backend(f"tests.newsletter.backends.{backend}")
    FlakyBackend.fail_for = {"reader@example.org"}

    subscribe(newsletter_site, "reader@example.org")

    settings.CAST_NEWSLETTER_MAILER = None
    subscribe(newsletter_site, "reader@example.org")
    assert mail.outbox == []
    assert "reader@example.org" not in caplog.text
    subscriber = NewsletterSubscriber.objects.get()
    age(subscriber, confirmation_sent_at=timezone.now() - CONFIRMATION_RESEND_INTERVAL - timedelta(seconds=1))
    subscribe(newsletter_site, "reader@example.org")
    assert len(mail.outbox) == 1


def test_confirmation_that_cannot_be_queued_is_logged_and_can_be_retried(newsletter_site, settings, subscribe, caplog):
    settings.CAST_NEWSLETTER_TASK_BACKEND = "missing"

    subscribe(newsletter_site, "reader@example.org")

    assert mail.outbox == []
    subscriber = NewsletterSubscriber.objects.get()
    assert (subscriber.confirmation_sent_at, subscriber.confirmation_job) == (None, "")
    assert "could not be queued" in caplog.text


def reserve(subscriber, job="job-1"):
    """Reserve the confirmation slot the way a signup does and return the task's marker."""
    age(subscriber, confirmation_sent_at=timezone.now(), confirmation_job=job)
    return job


def test_confirmation_task_only_mails_pending_signups_of_an_enabled_newsletter(site, newsletter_site, subscribe_to):
    confirmed = subscribe_to("member@example.org")
    pending = subscribe_to("reader@example.org", status=Status.PENDING)
    expired = subscribe_to("late@example.org", status=Status.PENDING, created=timezone.now() - timedelta(days=8))
    unreserved = subscribe_to("idle@example.org", status=Status.PENDING)

    send_confirmation(confirmed.pk, reserve(confirmed))
    send_confirmation(expired.pk, reserve(expired))
    send_confirmation(unreserved.pk, "")
    send_confirmation(987654, "job-1")
    NewsletterSettings.objects.filter(site=site).update(enabled=False)
    send_confirmation(pending.pk, reserve(pending))

    assert mail.outbox == []
    NewsletterSettings.objects.filter(site=site).update(enabled=True)
    send_confirmation(pending.pk, "job-1")
    assert [message.to for message in mail.outbox] == [["reader@example.org"]]


def test_delayed_and_repeated_confirmation_tasks_send_one_mail(newsletter_site, subscribe_to, mocker):
    pending = subscribe_to("reader@example.org", status=Status.PENDING)
    reserve(pending, "old")
    reserve(pending, "new")  # a later signup after the resend interval
    # A clock that stands still must not make a repeated task send again.
    mocker.patch.object(timezone, "now", return_value=pending.confirmation_sent_at)

    send_confirmation(pending.pk, "old")
    send_confirmation(pending.pk, "new")
    send_confirmation(pending.pk, "new")

    assert len(mail.outbox) == 1
    pending.refresh_from_db()
    assert (pending.confirmation_job, pending.confirmation_sent_at is None) == ("", False)


def test_concurrent_confirmation_task_loses_the_claim(newsletter_site, subscribe_to, mocker):
    pending = subscribe_to("reader@example.org", status=Status.PENDING)
    reserve(pending)

    def other_task_claims_first(blog):
        NewsletterSubscriber.objects.filter(pk=pending.pk).update(confirmation_job="")
        return newsletter_site

    mocker.patch.object(subscriptions, "enabled_newsletter_site_for", side_effect=other_task_claims_first)

    send_confirmation(pending.pk, "job-1")

    assert mail.outbox == []


def test_failed_confirmation_task_reports_no_address(newsletter_site, subscribe_to, flaky_backend):
    pending = subscribe_to("reader@example.org", status=Status.PENDING)
    flaky_backend.fail_for = {"reader@example.org"}

    with pytest.raises(MailNotDelivered) as failure:
        send_confirmation(pending.pk, reserve(pending))

    assert str(failure.value) == "ConnectionError"
    assert failure.value.__cause__ is None and failure.value.__suppress_context__ is True


def test_delayed_confirmation_task_restarts_the_resend_interval(newsletter_site, subscribe_to, subscribe):
    pending = subscribe_to("reader@example.org", status=Status.PENDING)
    almost_due = timezone.now() - CONFIRMATION_RESEND_INTERVAL + timedelta(seconds=1)
    age(pending, confirmation_sent_at=almost_due, confirmation_job="late")

    send_confirmation(pending.pk, "late")
    pending.refresh_from_db()
    age(pending, confirmation_sent_at=pending.confirmation_sent_at - timedelta(seconds=2))
    subscribe(newsletter_site, "reader@example.org")

    assert len(mail.outbox) == 1


def test_expired_signup_is_replaced_by_a_fresh_one(newsletter_site, subscribe_to, subscribe):
    old = subscribe_to("reader@example.org", status=Status.PENDING, created=timezone.now() - timedelta(days=8))

    subscribe(newsletter_site, "reader@example.org")

    fresh = NewsletterSubscriber.objects.get()
    assert fresh.pk != old.pk
    assert fresh.token != old.token
    assert len(mail.outbox) == 1


def test_confirm_completes_the_double_opt_in_and_is_idempotent(subscribe_to):
    subscriber = subscribe_to("reader@example.org", status=Status.PENDING)

    assert find_confirmable(subscriber.token) == subscriber
    confirmed = confirm(subscriber.token)

    assert confirmed.status == Status.CONFIRMED
    first_confirmation = confirmed.confirmed_at
    assert first_confirmation is not None
    assert confirm(subscriber.token).confirmed_at == first_confirmation


def test_confirm_rejects_unknown_blocked_and_expired_links(subscribe_to, settings):
    blocked = subscribe_to("blocked@example.org", status=Status.BLOCKED)
    expired = subscribe_to("late@example.org", status=Status.PENDING, created=timezone.now() - timedelta(days=8))

    assert confirm("unknown") is None
    assert confirm(blocked.token) is None
    assert confirm(expired.token) is None
    expired.refresh_from_db()
    assert expired.status == Status.PENDING

    settings.CAST_NEWSLETTER_PENDING_DAYS = 30
    assert confirm(expired.token).status == Status.CONFIRMED


def test_unsubscribe_deletes_the_subscription(subscribe_to):
    subscriber = subscribe_to("reader@example.org")
    other = subscribe_to("other@example.org")

    assert find_subscriber(subscriber.token) == subscriber
    unsubscribe(subscriber.token)
    unsubscribe(subscriber.token)
    unsubscribe("unknown")

    assert list(NewsletterSubscriber.objects.all()) == [other]
    assert find_subscriber(subscriber.token) is None


def test_unsubscribe_keeps_a_blocked_address_blocked(subscribe_to):
    blocked = subscribe_to("bounce@example.org", status=Status.BLOCKED)

    unsubscribe(blocked.token)

    blocked.refresh_from_db()
    assert blocked.status == Status.BLOCKED


def test_block_address_blocks_existing_subscriptions_only(subscribe_to, blog, podcast):
    on_blog = subscribe_to("Bounce@example.org")
    on_podcast = subscribe_to("bounce@example.org", blog=podcast, status=Status.PENDING)
    bystander = subscribe_to("reader@example.org")

    assert block_address("BOUNCE@example.org", blog=blog, reason="hard bounce") == 1
    on_blog.refresh_from_db()
    on_podcast.refresh_from_db()
    assert (on_blog.status, on_blog.blocked_reason) == (Status.BLOCKED, "hard bounce")
    assert on_podcast.status == Status.PENDING

    assert block_address("bounce@example.org", reason="x" * 300) == 1
    on_podcast.refresh_from_db()
    assert on_podcast.status == Status.BLOCKED
    assert len(on_podcast.blocked_reason) == 255
    assert block_address("nobody@example.org") == 0
    bystander.refresh_from_db()
    assert bystander.status == Status.CONFIRMED
    assert NewsletterSubscriber.objects.count() == 3


def test_cleanup_deletes_only_expired_unconfirmed_signups(subscribe_to, blog, podcast, capsys):
    long_ago = timezone.now() - timedelta(days=30)
    subscribe_to("old-pending@example.org", status=Status.PENDING, created=long_ago)
    subscribe_to("old-podcast@example.org", status=Status.PENDING, created=long_ago, blog=podcast)
    subscribe_to("new-pending@example.org", status=Status.PENDING)
    subscribe_to("old-confirmed@example.org", created=long_ago)
    subscribe_to("old-blocked@example.org", status=Status.BLOCKED, created=long_ago)

    assert delete_expired_pending(blog=blog) == 1
    call_command("newsletter_cleanup")

    assert "Deleted 1 unconfirmed newsletter signup(s)." in capsys.readouterr().out
    assert set(NewsletterSubscriber.objects.values_list("email", flat=True)) == {
        "new-pending@example.org",
        "old-confirmed@example.org",
        "old-blocked@example.org",
    }


def test_signup_budget_is_per_client_address(rf, settings):
    settings.CAST_NEWSLETTER_SIGNUP_RATE_LIMIT = 2
    first = rf.post("/", REMOTE_ADDR="198.51.100.1")
    second = rf.post("/", REMOTE_ADDR="198.51.100.2")

    assert [signup_allowed(first) for _ in range(3)] == [True, True, False]
    assert signup_allowed(second) is True

    settings.CAST_NEWSLETTER_SIGNUP_RATE_LIMIT = 0
    assert signup_allowed(first) is True


def test_signup_is_refused_when_the_cache_fails(rf, mocker):
    mocker.patch.object(subscriptions, "caches", {"default": mocker.Mock(add=mocker.Mock(side_effect=OSError))})

    assert signup_allowed(rf.post("/")) is False


def test_signup_limit_warns_on_a_best_effort_cache(rf, mocker, settings):
    settings.CAST_NEWSLETTER_SIGNUP_RATE_LIMIT = 1
    warn = mocker.patch.object(subscriptions, "warn_best_effort")
    cache = mocker.Mock(add=mocker.Mock(side_effect=[True, False]))
    mocker.patch.object(subscriptions, "caches", {"default": cache})

    assert signup_allowed(rf.post("/")) is True
    assert signup_allowed(rf.post("/")) is False
    warn.assert_called_with(subscriptions.logger, "Newsletter signup")


def test_repeated_signup_and_confirmation_keep_the_first_wording(newsletter_site):
    subscriptions.subscribe(newsletter_site, "reader@example.org", signup_text="first form")
    subscriptions.subscribe(newsletter_site, "reader@example.org", signup_text="second form")
    subscriber = NewsletterSubscriber.objects.get()

    confirm(subscriber.token, confirmation_text="first question")
    confirm(subscriber.token, confirmation_text="second question")

    subscriber.refresh_from_db()
    assert (subscriber.signup_text, subscriber.confirmation_text) == ("first form", "first question")


@pytest.mark.parametrize("status", [Status.PENDING, Status.BLOCKED])
def test_reason_is_only_stored_for_confirmed_subscribers(subscribe_to, status):
    subscriber = subscribe_to("reader@example.org", status=status)

    subscriptions.store_signup_reason(subscriber.token, "curious")

    subscriber.refresh_from_db()
    assert subscriber.signup_reason == ""


def test_unsubscribing_a_blocked_address_keeps_only_the_block(subscribe_to):
    subscriber = subscribe_to(
        "reader@example.org",
        status=Status.BLOCKED,
        blocked_reason="hard bounce",
        signup_text="form",
        confirmation_text="question",
        signup_reason="curious",
    )

    unsubscribe(subscriber.token)

    subscriber.refresh_from_db()
    assert (subscriber.status, subscriber.blocked_reason) == (Status.BLOCKED, "hard bounce")
    assert (subscriber.signup_text, subscriber.confirmation_text, subscriber.signup_reason) == ("", "", "")
