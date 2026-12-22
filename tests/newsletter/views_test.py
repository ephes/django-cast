import re

import pytest
from django.core import mail
from django.template import Context, Template
from django.test import Client, TestCase
from django.urls import reverse
from wagtail.models import PageViewRestriction, Site

from cast.models import NewsletterSettings, NewsletterSubscriber, TemplateBaseDirectory
from tests.factories import BlogFactory

Status = NewsletterSubscriber.Status
pytestmark = pytest.mark.django_db


@pytest.fixture()
def subscribe_url(blog):
    return reverse("cast:newsletter-subscribe", kwargs={"slug": blog.slug})


def confirm_url(subscriber):
    return reverse("cast:newsletter-confirm", kwargs={"token": subscriber.token})


def unsubscribe_url(subscriber):
    return reverse("cast:newsletter-unsubscribe", kwargs={"token": subscriber.token})


@pytest.fixture()
def signup(client, subscribe_url):
    """Post the signup form and run the queued confirmation task, as a committed request would."""

    def post(email, **extra):
        with TestCase.captureOnCommitCallbacks(execute=True):
            return client.post(subscribe_url, {"email": email, **extra})

    return post


def without_csrf_token(response):
    return re.sub(r"[A-Za-z0-9]{64}", "", response.content.decode())


def set_language(site, language):
    NewsletterSettings.objects.filter(site=site).update(language=language)


def test_signup_page_shows_the_form(client, newsletter_settings, subscribe_url):
    response = client.get(subscribe_url)

    content = response.content.decode()
    assert response.status_code == 200
    assert f'action="{subscribe_url}"' in content
    assert 'name="email"' in content
    assert "<div hidden>" in content and 'name="topic"' in content
    assert "we do not track opens or clicks" in content
    assert response["Referrer-Policy"] == "same-origin"
    assert response["X-Robots-Tag"] == "noindex"
    assert "no-store" in response["Cache-Control"]


def test_signup_page_is_missing_while_the_newsletter_is_off_or_the_blog_is_private(
    client, site, blog, subscribe_url, signup
):
    assert client.get(subscribe_url).status_code == 404
    assert signup("reader@example.org").status_code == 404

    NewsletterSettings.objects.filter(site=site).update(enabled=True)
    PageViewRestriction.objects.create(page=blog, restriction_type=PageViewRestriction.LOGIN)

    assert client.get(subscribe_url).status_code == 404
    assert not NewsletterSubscriber.objects.exists()


def test_signup_sends_the_confirmation_and_reveals_nothing(
    client, newsletter_settings, subscribe_url, subscribe_to, signup
):
    subscribe_to("member@example.org")

    new = signup("reader@example.org")
    known = signup("member@example.org")

    assert new.status_code == known.status_code == 200
    assert without_csrf_token(new) == without_csrf_token(known)
    assert "Please check your inbox" in new.content.decode()
    assert [message.to for message in mail.outbox] == [["reader@example.org"]]
    assert NewsletterSubscriber.objects.get(email="reader@example.org").status == Status.PENDING


def test_signup_rejects_an_invalid_address(client, newsletter_settings, subscribe_url, signup):
    response = signup("not-an-address")

    assert response.status_code == 400
    assert 'role="alert"' in response.content.decode()
    assert 'value="not-an-address"' in response.content.decode()
    assert not NewsletterSubscriber.objects.exists()


def test_filled_honeypot_looks_like_success_but_stores_and_sends_nothing(
    client, newsletter_settings, subscribe_url, signup
):
    response = signup("reader@example.org", topic="cheap pills")

    assert response.status_code == 200
    assert "Please check your inbox" in response.content.decode()
    assert mail.outbox == []
    assert not NewsletterSubscriber.objects.exists()


def test_signups_are_limited_per_client(client, newsletter_settings, subscribe_url, settings, signup):
    settings.CAST_NEWSLETTER_SIGNUP_RATE_LIMIT = 1
    assert signup("one@example.org").status_code == 200

    response = signup("two@example.org")

    assert response.status_code == 429
    assert "too many signups" in response.content.decode()
    assert NewsletterSubscriber.objects.count() == 1


def test_signup_answer_does_not_depend_on_the_mail_backend(signup, newsletter_settings, subscribe_to, flaky_backend):
    subscribe_to("member@example.org")
    flaky_backend.fail_for = {"reader@example.org"}

    failed = signup("reader@example.org")
    known = signup("member@example.org")

    assert failed.status_code == known.status_code == 200
    assert without_csrf_token(failed) == without_csrf_token(known)
    assert mail.outbox == []


def test_secret_link_pages_keep_same_origin_form_posts_working(client, newsletter_settings, subscribe_to):
    """``no-referrer`` would make browsers send ``Origin: null``, which Django's CSRF check rejects."""
    subscriber = subscribe_to("reader@example.org", status=Status.PENDING)
    browser = Client(enforce_csrf_checks=True)

    page = browser.get(confirm_url(subscriber))
    token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.content.decode()).group(1)
    response = browser.post(
        confirm_url(subscriber), {"csrfmiddlewaretoken": token}, headers={"Origin": "http://testserver"}
    )

    assert page["Referrer-Policy"] == "same-origin"
    assert response.status_code == 200
    subscriber.refresh_from_db()
    assert subscriber.status == Status.CONFIRMED


def test_blog_with_a_unicode_slug_has_a_signup_page(client, site, newsletter_settings, user):
    blog = BlogFactory(owner=user, title="Über", slug="über", parent=site.root_page)
    url = reverse("cast:newsletter-subscribe", kwargs={"slug": blog.slug})

    assert client.get(url).status_code == 200
    template = Template("{% load cast_newsletter %}{% newsletter_signup_form %}")
    assert "cast-newsletter-form" in template.render(Context({"blog": blog}))


def test_signup_requires_a_csrf_token(newsletter_settings, subscribe_url):
    response = Client(enforce_csrf_checks=True).post(subscribe_url, {"email": "reader@example.org"})

    assert response.status_code == 403
    assert not NewsletterSubscriber.objects.exists()


def test_opening_the_confirmation_link_does_not_confirm(client, newsletter_settings, subscribe_to):
    subscriber = subscribe_to("reader@example.org", status=Status.PENDING)

    response = client.get(confirm_url(subscriber))

    subscriber.refresh_from_db()
    assert response.status_code == 200
    assert subscriber.status == Status.PENDING
    assert "Yes, subscribe" in response.content.decode()
    assert "reader@example.org" in response.content.decode()


def test_confirmation_button_confirms(client, newsletter_settings, subscribe_to):
    subscriber = subscribe_to("reader@example.org", status=Status.PENDING)

    response = client.post(confirm_url(subscriber))

    subscriber.refresh_from_db()
    assert response.status_code == 200
    assert "Subscription confirmed" in response.content.decode()
    assert subscriber.status == Status.CONFIRMED
    assert subscriber.confirmed_at is not None
    assert "Subscription confirmed" in client.get(confirm_url(subscriber)).content.decode()


@pytest.mark.parametrize("theme", ["plain", "bootstrap4"])
def test_shown_wording_is_stored_as_proof_of_consent(client, site, newsletter_settings, signup, theme):
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": theme})
    NewsletterSettings.objects.filter(site=site).update(privacy_url="https://example.org/privacy/")

    signup("reader@example.org")
    subscriber = NewsletterSubscriber.objects.get()
    client.post(confirm_url(subscriber))

    subscriber.refresh_from_db()
    assert subscriber.signup_text.startswith("Email address\n\nSubscribe\n\nYou will get an email with a link")
    assert "we only write when a new post is out" in subscriber.signup_text
    assert subscriber.signup_text.endswith("Privacy policy (https://example.org/privacy/)")
    assert "leave this field empty" not in subscriber.signup_text
    assert subscriber.confirmation_text == (
        "Confirm your subscription\n\nDo you want to get the newsletter of test blog at reader@example.org?\n\n"
        "Yes, subscribe\n\nIf you did not sign up, just close this page. Nothing will be sent to you."
    )


def test_stored_form_is_the_shown_one_when_only_the_form_is_translated(
    client, site, newsletter_settings, subscribe_url, signup, settings, tmp_path
):
    form = tmp_path / "cast" / "newsletter" / "fr" / "form.html"
    form.parent.mkdir(parents=True)
    form.write_text("<p>Je veux la lettre</p>")
    settings.TEMPLATES = [{**settings.TEMPLATES[0], "DIRS": [tmp_path, *settings.TEMPLATES[0]["DIRS"]]}]
    set_language(site, "fr")

    page = client.get(subscribe_url).content.decode()
    signup("reader@example.org")

    assert "Je veux la lettre" in page and "Email address" not in page
    assert NewsletterSubscriber.objects.get().signup_text == "Je veux la lettre"


def test_voluntary_reason_is_stored_after_the_confirmation(client, newsletter_settings, subscribe_to):
    subscriber = subscribe_to("reader@example.org", status=Status.PENDING)
    url = confirm_url(subscriber)

    confirmed = client.post(url).content.decode()
    empty = client.post(url, {"reason": " "}).content.decode()
    too_long = client.post(url, {"reason": "x" * 1001})
    answered = client.post(url, {"reason": "I like <weeknotes>"}).content.decode()
    later = client.get(url).content.decode()

    for page in (confirmed, empty, too_long.content.decode()):
        assert "Why did you sign up?" in page and "Voluntary" in page
    assert too_long.status_code == 400
    assert "The answer is too long" in too_long.content.decode()
    assert "Thank you for your answer!" in answered
    for page in (answered, later):
        assert "Subscription confirmed" in page
        assert "Why did you sign up?" not in page
    subscriber.refresh_from_db()
    assert subscriber.signup_reason == "I like <weeknotes>"

    client.post(unsubscribe_url(subscriber))
    assert not NewsletterSubscriber.objects.exists()
    assert client.post(url, {"reason": "again"}).status_code == 404


def test_link_that_disappears_while_confirming_is_a_friendly_404(client, newsletter_settings, subscribe_to, mocker):
    subscriber = subscribe_to("reader@example.org", status=Status.PENDING)
    mocker.patch("cast.views.newsletter.confirm", return_value=None)

    assert client.post(confirm_url(subscriber)).status_code == 404


def test_unknown_confirmation_link_is_a_friendly_404(client, newsletter_settings):
    url = reverse("cast:newsletter-confirm", kwargs={"token": "unknown"})

    for response in (client.get(url), client.post(url)):
        assert response.status_code == 404
        assert "This link is no longer valid" in response.content.decode()


def test_opening_the_unsubscribe_link_does_not_unsubscribe(client, newsletter_settings, subscribe_to):
    subscriber = subscribe_to("reader@example.org")

    response = client.get(unsubscribe_url(subscriber))

    assert response.status_code == 200
    assert "csrfmiddlewaretoken" not in response.content.decode()
    assert '<button type="submit">Unsubscribe</button>' in response.content.decode()
    assert NewsletterSubscriber.objects.filter(pk=subscriber.pk).exists()


def test_pages_of_a_noindex_blog_also_say_nofollow(client, blog, newsletter_settings, subscribe_url, subscribe_to):
    blog.noindex = True
    blog.save()
    subscriber = subscribe_to("reader@example.org")

    for url in [subscribe_url, confirm_url(subscriber), unsubscribe_url(subscriber)]:
        assert client.get(url)["X-Robots-Tag"] == "noindex, nofollow", url


def test_links_of_a_noindex_blog_without_site_also_say_nofollow(
    client, blog, newsletter_settings, subscribe_to, mocker
):
    blog.noindex = True
    blog.save()
    pending = subscribe_to("pending@example.org", status=Status.PENDING)
    subscriber = subscribe_to("reader@example.org")
    mocker.patch("cast.views.newsletter.newsletter_site_for", return_value=None)

    responses = [
        client.get(confirm_url(pending)),
        client.get(confirm_url(subscriber)),
        client.get(unsubscribe_url(subscriber)),
        client.post(unsubscribe_url(subscriber)),
    ]

    for response in responses:
        assert response.status_code == 200
        assert response["X-Robots-Tag"] == "noindex, nofollow"


def test_one_click_unsubscribe_needs_no_cookie_or_csrf_token(newsletter_settings, subscribe_to):
    subscriber = subscribe_to("reader@example.org")
    mail_provider = Client(enforce_csrf_checks=True)

    response = mail_provider.post(unsubscribe_url(subscriber), {"List-Unsubscribe": "One-Click"})

    assert response.status_code == 200
    assert "You are unsubscribed" in response.content.decode()
    assert not NewsletterSubscriber.objects.exists()


def test_used_and_unknown_unsubscribe_links_answer_like_valid_ones(client, newsletter_settings, subscribe_to):
    subscriber = subscribe_to("reader@example.org")
    url = unsubscribe_url(subscriber)
    client.post(url)

    for response in (client.get(url), client.post(url)):
        assert response.status_code == 200
        assert "You are unsubscribed" in response.content.decode()


def test_other_http_methods_are_refused(client, newsletter_settings, subscribe_to, subscribe_url):
    subscriber = subscribe_to("reader@example.org")

    assert client.delete(unsubscribe_url(subscriber)).status_code == 405
    assert client.put(confirm_url(subscriber)).status_code == 405
    assert client.delete(subscribe_url).status_code == 405
    assert NewsletterSubscriber.objects.filter(pk=subscriber.pk).exists()


def test_pages_use_the_configured_language(client, site, newsletter_settings, subscribe_url, subscribe_to, signup):
    set_language(site, "de")
    subscriber = subscribe_to("reader@example.org", status=Status.PENDING)

    assert "Abonnieren" in client.get(subscribe_url).content.decode()
    invalid = signup("x").content.decode()
    # Django's own validation message follows the newsletter language as well.
    assert 'role="alert"' in invalid and "Enter a valid email address." not in invalid
    assert "Bitte ins Postfach schauen" in signup("new@example.org").content.decode()
    assert "Ja, anmelden" in client.get(confirm_url(subscriber)).content.decode()
    assert "Anmeldung bestätigt" in client.post(confirm_url(subscriber)).content.decode()
    assert "Newsletter abbestellen" in client.get(unsubscribe_url(subscriber)).content.decode()
    assert "Der Newsletter ist abbestellt" in client.post(unsubscribe_url(subscriber)).content.decode()
    assert "Dieser Link ist nicht mehr gültig" in client.get(confirm_url(subscriber)).content.decode()
    assert mail.outbox[0].subject.startswith("Bitte die Anmeldung")


@pytest.mark.parametrize(
    ("theme", "marker"),
    [("plain", "cast/css/plain/cast.css"), ("bootstrap4", "cast/css/bootstrap4/cast.css")],
)
def test_pages_are_rendered_inside_the_built_in_themes(
    client, site, newsletter_settings, subscribe_url, theme, marker
):
    TemplateBaseDirectory.objects.update_or_create(site=site, defaults={"name": theme})

    content = client.get(subscribe_url).content.decode()

    assert marker in content
    assert "<title>Newsletter – test blog</title>" in content.replace("\n", "").replace("  ", "")
    assert 'name="robots" content="noindex"' in content
    assert content.count("<title") == 1
    for placeholder in ("The header", "The footer", "Title of my Site!", "Description of my site", 'lang="en-US"'):
        assert placeholder not in content


def test_theme_without_newsletter_shell_gets_the_standalone_page(client, newsletter_settings, subscribe_url, mocker):
    mocker.patch("cast.views.newsletter.get_template_base_dir", return_value="some-other-theme")

    content = client.get(subscribe_url).content.decode()

    assert '<main class="cast-newsletter">' in content
    assert "cast/css/" not in content


def test_link_pages_work_without_a_matching_site(client, newsletter_settings, mocker):
    mocker.patch.object(Site, "find_for_request", return_value=None)

    response = client.get(reverse("cast:newsletter-unsubscribe", kwargs={"token": "unknown"}))

    assert response.status_code == 200
    assert "You are unsubscribed" in response.content.decode()
    assert '<main class="cast-newsletter">' in response.content.decode()


def test_subscriber_of_a_blog_without_site_can_still_unsubscribe(client, newsletter_settings, subscribe_to, mocker):
    subscriber = subscribe_to("reader@example.org")
    mocker.patch("cast.views.newsletter.newsletter_site_for", return_value=None)

    assert client.get(unsubscribe_url(subscriber)).status_code == 200
    assert client.post(unsubscribe_url(subscriber)).status_code == 200
    assert not NewsletterSubscriber.objects.exists()


class TestSignupFormTag:
    template = Template("{% load cast_newsletter %}{% newsletter_signup_form %}")

    def render(self, rf, **context):
        return self.template.render(Context({"request": rf.get("/"), **context}))

    def test_renders_the_form_for_the_blog_in_context(self, rf, blog, newsletter_settings, subscribe_url):
        html = self.render(rf, blog=blog)

        assert f'action="{subscribe_url}"' in html
        assert "csrfmiddlewaretoken" in html
        assert "Subscribe" in html

    def test_accepts_a_blog_argument_and_uses_the_site_language(self, rf, site, podcast, newsletter_settings):
        set_language(site, "de")
        template = Template("{% load cast_newsletter %}{% newsletter_signup_form show %}")

        html = template.render(Context({"request": rf.get("/"), "show": podcast}))

        assert 'action="/cast/newsletter/subscribe/test_podcast/"' in html
        assert "eine neue Folge" in html

    def test_renders_nothing_without_blog_or_while_disabled(self, rf, blog):
        assert self.render(rf) == ""
        assert self.render(rf, blog=blog) == ""
