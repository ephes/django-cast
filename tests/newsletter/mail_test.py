import json

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.mail.backends.dummy import EmailBackend as DummyBackend
from django.core.mail.backends.locmem import EmailBackend as LocMemBackend

from cast.models import NewsletterSubscriber
from cast.newsletter.mail import (
    MailNotDelivered,
    build_confirmation_message,
    build_issue_mailing,
    describe_send_error,
    enabled_newsletter_site_for,
    get_newsletter_connection,
    newsletter_site_for,
    newsletter_template_names,
    post_teaser,
    send_or_raise,
)
from tests.factories import PostFactory

PROVIDER_EXTRAS = ("tags", "metadata", "merge_data", "merge_metadata", "track_opens", "track_clicks", "esp_extra")


@pytest.fixture()
def newsletter_site(blog, newsletter_settings):
    return newsletter_site_for(blog)


@pytest.fixture()
def subscriber(blog):
    return NewsletterSubscriber(blog=blog, email="reader@example.org", token="secret-token")


def html_part(message):
    [(content, mimetype)] = message.alternatives
    assert mimetype == "text/html"
    return content


def test_template_candidates_end_with_english():
    assert newsletter_template_names("de", "form.html") == [
        "cast/newsletter/de/form.html",
        "cast/newsletter/en/form.html",
    ]
    assert newsletter_template_names("en", "form.html") == ["cast/newsletter/en/form.html"]


@pytest.mark.django_db
def test_connection_uses_the_project_backend_unless_overridden(settings):
    # A project that still configures mail with EMAIL_BACKEND names a backend path.
    if hasattr(settings, "MAILERS"):
        del settings.MAILERS
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    assert isinstance(get_newsletter_connection(), LocMemBackend)

    settings.CAST_NEWSLETTER_MAILER = "django.core.mail.backends.dummy.EmailBackend"

    assert isinstance(get_newsletter_connection(), DummyBackend)


class FakeMailers(dict):
    """What ``django.core.mail.mailers`` offers from Django 6.1 on."""

    default = "the default mailer"


@pytest.mark.parametrize(
    ("configured", "name", "expected"),
    [
        (True, None, "the default mailer"),
        (True, "newsletter", "the newsletter mailer"),
        (False, None, "the default mailer"),
    ],
)
def test_connection_comes_from_mailers_where_django_has_them(settings, mocker, configured, name, expected):
    mocker.patch.object(mail, "mailers", FakeMailers(newsletter="the newsletter mailer"), create=True)
    if configured:
        settings.MAILERS = {"default": {}, "newsletter": {}}
    elif hasattr(settings, "MAILERS"):
        del settings.MAILERS
    settings.CAST_NEWSLETTER_MAILER = name

    assert get_newsletter_connection() == expected


@pytest.mark.skipif(not hasattr(mail, "mailers"), reason="MAILERS needs Django 6.1")
@pytest.mark.django_db
def test_newsletter_mail_goes_through_a_configured_mailer(settings, newsletter_site, subscriber):
    settings.MAILERS = {
        "default": {"BACKEND": "django.core.mail.backends.dummy.EmailBackend"},
        "newsletter": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"},
    }
    settings.CAST_NEWSLETTER_MAILER = "newsletter"

    send_or_raise(build_confirmation_message(newsletter_site, subscriber), get_newsletter_connection())

    assert [message.to for message in mail.outbox] == [[subscriber.email]]


@pytest.mark.django_db
def test_blog_without_site_has_no_newsletter(blog, mocker):
    mocker.patch.object(type(blog), "get_site", return_value=None)

    assert newsletter_site_for(blog) is None
    assert enabled_newsletter_site_for(blog) is None


@pytest.mark.django_db
def test_newsletter_is_off_until_the_site_enables_it(blog, site):
    assert newsletter_site_for(blog) is not None
    assert enabled_newsletter_site_for(blog) is None


@pytest.mark.django_db
def test_confirmation_mail_has_link_sender_and_no_list_headers(newsletter_site, subscriber):
    newsletter_site.settings.reply_to = "replies@example.org"
    newsletter_site.settings.imprint_url = "https://example.org/imprint/"
    newsletter_site.settings.privacy_url = "https://example.org/privacy/"

    message = build_confirmation_message(newsletter_site, subscriber)

    confirm_url = "http://localhost/cast/newsletter/confirm/secret-token/"
    assert type(message) is EmailMultiAlternatives
    assert message.subject == "Please confirm your subscription to test blog"
    assert message.from_email == "Test Blog <newsletter@example.org>"
    assert message.to == ["reader@example.org"]
    assert message.reply_to == ["replies@example.org"]
    assert message.extra_headers == {}
    for content in (message.body, html_part(message)):
        assert confirm_url in content
        assert "https://example.org/imprint/" in content
        assert "https://example.org/privacy/" in content
        assert "7 days" in content
    assert "<img" not in html_part(message)


@pytest.fixture()
def https_site(site):
    site.port = 443
    site.save()
    return site


@pytest.mark.django_db
def test_issue_mail_carries_one_click_unsubscribe_and_nothing_provider_specific(
    https_site, newsletter_settings, post, subscriber
):
    message = build_issue_mailing(newsletter_site_for(post.blog), post).message_for(subscriber)

    unsubscribe_url = "https://localhost/cast/newsletter/unsubscribe/secret-token/"
    assert type(message) is EmailMultiAlternatives
    assert message.extra_headers == {
        "List-Unsubscribe": f"<{unsubscribe_url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        "Precedence": "bulk",
    }
    assert message.subject == "test entry – test blog"
    assert message.to == ["reader@example.org"]
    assert message.cc == message.bcc == message.reply_to == []
    assert message.attachments == []
    for extra in PROVIDER_EXTRAS:
        assert not hasattr(message, extra)
    for content in (message.body, html_part(message)):
        assert unsubscribe_url in content
        assert post.full_url in content
    assert "Read the post" in message.body


@pytest.mark.django_db
def test_one_click_header_is_only_advertised_for_https_links(newsletter_site, post, subscriber):
    message = build_issue_mailing(newsletter_site, post).message_for(subscriber)

    assert message.extra_headers == {
        "List-Unsubscribe": "<http://localhost/cast/newsletter/unsubscribe/secret-token/>",
        "Precedence": "bulk",
    }


class RecipientsRefused(Exception):
    """Shaped like smtplib.SMTPRecipientsRefused: the address is part of the text."""


class SenderRefused(Exception):
    smtp_code = 550


class ApiError(Exception):
    status_code = 401
    smtp_code = "not a number"


@pytest.mark.parametrize(
    ("error", "described"),
    [
        (RecipientsRefused({"reader@[192.0.2.1]": (550, b"No such user")}), "RecipientsRefused"),
        (ConnectionError('refused "odd reader"@xn--mller-kva.de'), "ConnectionError"),
        (SenderRefused("550 sender rejected for reader@example.org"), "SenderRefused (550)"),
        (ApiError("unauthorized"), "ApiError (401)"),
    ],
)
def test_send_errors_are_named_without_the_backends_text(error, described):
    assert describe_send_error(error) == described


def test_mail_not_delivered_keeps_its_own_wording():
    assert describe_send_error(MailNotDelivered("nothing sent")) == "nothing sent"


@pytest.mark.django_db
def test_backend_reporting_no_delivery_is_an_error(newsletter_site, subscriber, use_newsletter_backend):
    use_newsletter_backend("tests.newsletter.backends.SilentBackend")
    message = build_confirmation_message(newsletter_site, subscriber)

    with pytest.raises(MailNotDelivered):
        send_or_raise(message, get_newsletter_connection())


@pytest.mark.django_db
def test_issue_mail_has_no_tracking_pixel_or_remote_content(newsletter_site, post, subscriber):
    html = html_part(build_issue_mailing(newsletter_site, post).message_for(subscriber))

    for marker in ("<img", "<script", "<link", "<iframe", "background=", "url("):
        assert marker not in html
    # Links go straight to the site: no redirect or per-recipient click tracking.
    assert "?" not in post.full_url
    assert html.count(post.full_url) == 2


@pytest.mark.django_db
def test_issue_mail_escapes_html_but_not_plain_text(newsletter_site, blog, subscriber):
    post = PostFactory(owner=blog.owner, parent=blog, title="Fish & <Chips>", slug="fish", body="[]")

    message = build_issue_mailing(newsletter_site, post).message_for(subscriber, subject_prefix="[Test] ")

    assert message.subject == "[Test] Fish & <Chips> – test blog"
    assert "Fish & <Chips>" in message.body
    assert "Fish &amp; &lt;Chips&gt;" in html_part(message)


@pytest.mark.django_db
def test_episode_mail_and_german_wording(newsletter_settings, episode, subscriber, podcast):
    german_site = newsletter_site_for(podcast)
    german_site.settings.language = "de"

    message = build_issue_mailing(german_site, episode).message_for(subscriber)
    confirmation = build_confirmation_message(german_site, subscriber)

    assert "Zur Folge: " in message.body
    assert "Mit einem Klick abbestellen" in message.body
    assert confirmation.subject == "Bitte die Anmeldung zum Newsletter von test podcast bestätigen"
    assert "„Ja, anmelden“" in confirmation.body


@pytest.mark.django_db
def test_unknown_language_falls_back_to_english(newsletter_site, subscriber):
    newsletter_site.settings.language = "fr"

    assert build_confirmation_message(newsletter_site, subscriber).subject.startswith("Please confirm")


@pytest.mark.django_db
def test_teaser_prefers_the_search_description(post):
    post.search_description = "  A short summary. "

    assert post_teaser(post) == "A short summary."


@pytest.mark.django_db
def test_teaser_is_the_plain_overview_text(blog):
    body = [
        {
            "type": "overview",
            "value": [
                {"type": "paragraph", "value": "<p>Tom &amp; Jerry</p><p>second <b>paragraph</b></p>"},
                {"type": "code", "value": {"language": "python", "source": "print('no')"}},
            ],
        },
        {"type": "detail", "value": [{"type": "paragraph", "value": "<p>hidden detail</p>"}]},
    ]
    post = PostFactory(owner=blog.owner, parent=blog, title="teaser", slug="teaser", body=json.dumps(body))

    assert post_teaser(post) == "Tom & Jerry second paragraph"


@pytest.mark.django_db
def test_messages_are_sent_through_the_given_connection(newsletter_site, post, subscriber):
    connection = get_newsletter_connection()

    send_or_raise(build_issue_mailing(newsletter_site, post).message_for(subscriber), connection)
    send_or_raise(build_confirmation_message(newsletter_site, subscriber), connection)
    assert len(mail.outbox) == 2
