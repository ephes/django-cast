import pytest
from django.core.exceptions import ValidationError

from cast.models import NewsletterDelivery, NewsletterIssue, NewsletterSettings, NewsletterSubscriber
from cast.models.newsletter import validate_sender_address


@pytest.mark.parametrize("value", ["newsletter@example.org", "My Blog <newsletter@example.org>"])
def test_sender_accepts_plain_and_named_addresses(value):
    validate_sender_address(value)


@pytest.mark.parametrize("value", ["not an address", "My Blog <nobody>", "a@example.org\nBcc: b@example.org"])
def test_sender_rejects_invalid_and_multiline_values(value):
    with pytest.raises(ValidationError):
        validate_sender_address(value)


def test_settings_validate_sender_and_language(site):
    newsletter_settings = NewsletterSettings(site=site, from_email="nope", language="../de")

    with pytest.raises(ValidationError) as error:
        newsletter_settings.full_clean()

    assert set(error.value.message_dict) == {"from_email", "language"}


def test_settings_default_to_manual_sending_and_disabled():
    newsletter_settings = NewsletterSettings()

    assert newsletter_settings.enabled is False
    assert newsletter_settings.send_mode == NewsletterSettings.SendMode.MANUAL


def test_sender_falls_back_to_default_from_email(settings):
    settings.DEFAULT_FROM_EMAIL = "site@example.org"

    assert NewsletterSettings().sender == "site@example.org"
    assert NewsletterSettings(from_email="news@example.org").sender == "news@example.org"


@pytest.mark.parametrize(
    ("language", "language_code", "expected"),
    [("", "de-DE", "de"), ("", "en-us", "en"), ("DE", "en", "de"), ("pt_BR", "en", "pt")],
)
def test_template_language_is_the_primary_subtag(settings, language, language_code, expected):
    settings.LANGUAGE_CODE = language_code

    assert NewsletterSettings(language=language).template_language == expected


@pytest.mark.django_db
def test_subscriber_address_is_normalized_and_unique_per_blog(blog, podcast):
    subscriber = NewsletterSubscriber.objects.create(blog=blog, email="  Reader@Example.ORG ")

    assert subscriber.email == "reader@example.org"
    assert str(subscriber) == "reader@example.org"
    assert subscriber.status == NewsletterSubscriber.Status.PENDING
    assert len(subscriber.token) >= 40
    assert NewsletterSubscriber.objects.create(blog=podcast, email="reader@example.org").token != subscriber.token
    duplicate = NewsletterSubscriber(blog=blog, email="READER@example.org")
    with pytest.raises(ValidationError):
        duplicate.full_clean()


@pytest.mark.django_db
def test_confirming_by_hand_records_the_time(blog):
    subscriber = NewsletterSubscriber.objects.create(blog=blog, email="reader@example.org")
    assert subscriber.confirmed_at is None

    subscriber.status = NewsletterSubscriber.Status.CONFIRMED
    subscriber.save(update_fields=["status"])

    subscriber.refresh_from_db()
    assert subscriber.confirmed_at is not None


@pytest.mark.django_db
def test_issue_and_delivery_describe_themselves(post, subscribe_to):
    issue = NewsletterIssue.objects.create(post=post, blog=post.blog)
    delivery = NewsletterDelivery.objects.create(issue=issue, subscriber=subscribe_to("reader@example.org"))

    assert str(issue) == "test entry (Queued)"
    assert str(delivery) == f"{issue.pk}/{delivery.subscriber_id}: pending"


@pytest.mark.django_db
def test_consent_cannot_be_moved_to_another_address_or_blog(blog, podcast):
    subscriber = NewsletterSubscriber.objects.create(
        blog=blog, email="reader@example.org", status=NewsletterSubscriber.Status.CONFIRMED
    )

    subscriber.email = "someone-else@example.org"
    with pytest.raises(ValidationError, match="cannot be changed"):
        subscriber.full_clean()

    subscriber.email = "Reader@example.org"
    subscriber.blog = podcast
    with pytest.raises(ValidationError, match="cannot be changed"):
        subscriber.full_clean()

    subscriber.blog = blog
    subscriber.status = NewsletterSubscriber.Status.BLOCKED
    subscriber.full_clean()
