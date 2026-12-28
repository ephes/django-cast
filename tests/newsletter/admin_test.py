import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from cast.checks import check_newsletter_task_backend
from cast.models import NewsletterDelivery, NewsletterIssue, NewsletterSettings, NewsletterSubscriber
from cast.wagtail_hooks import PostNewsletterMenuItem
from tests.factories import PostFactory

pytestmark = pytest.mark.django_db


@pytest.fixture()
def newsletter_url(post):
    return reverse("cast-newsletter:post", args=(post.pk,))


@pytest.fixture()
def act(admin_client, newsletter_url):
    def run(action, **data):
        with TestCase.captureOnCommitCallbacks(execute=True):
            response = admin_client.post(newsletter_url, {"action": action, **data}, follow=True)
        assert response.redirect_chain == [(newsletter_url, 302)]
        # Rendering the page consumes the messages, as it does for an editor.
        return [str(message).strip() for message in response.context["messages"]]

    return run


@pytest.fixture()
def editor_without_publish_permission(client):
    user = get_user_model().objects.create_user(username="limited", password="password", is_staff=True)
    group = Group.objects.create(name="Limited")
    group.permissions.add(Permission.objects.get(codename="access_admin", content_type__app_label="wagtailadmin"))
    group.user_set.add(user)
    assert client.login(username="limited", password="password")
    return client


def test_newsletter_page_shows_sender_subscribers_and_send_button(
    admin_client, newsletter_settings, newsletter_url, subscribe_to
):
    subscribe_to("alice@example.org")
    subscribe_to("bob@example.org")
    subscribe_to("pending@example.org", status=NewsletterSubscriber.Status.PENDING)

    content = admin_client.get(newsletter_url).content.decode()

    assert "Test Blog &lt;newsletter@example.org&gt;" in content
    assert "The post is sent to 2 confirmed subscribers." in content
    assert "Not sent yet" in content
    assert "Send newsletter" in content
    assert "Send test mail" in content


def test_newsletter_page_explains_missing_setup(admin_client, site, blog, newsletter_url):
    assert "The newsletter is not enabled for this site." in admin_client.get(newsletter_url).content.decode()

    NewsletterSettings.objects.update_or_create(site=site, defaults={"enabled": True})
    assert "There are no confirmed subscribers yet." in admin_client.get(newsletter_url).content.decode()

    draft = PostFactory(owner=blog.owner, parent=blog, title="draft", slug="draft", body="[]", live=False)
    content = admin_client.get(reverse("cast-newsletter:post", args=(draft.pk,))).content.decode()
    assert "This post is not published." in content
    assert "Send test mail" not in content


def test_newsletter_page_for_a_post_outside_a_blog(admin_client, site):
    orphan = PostFactory(parent=site.root_page, title="orphan", slug="orphan", body="[]")

    response = admin_client.get(reverse("cast-newsletter:post", args=(orphan.pk,)))

    assert "The newsletter is not enabled for this site." in response.content.decode()


def test_newsletter_page_requires_publish_permission(
    editor_without_publish_permission, newsletter_settings, post, subscribe_to
):
    subscribe_to("alice@example.org")
    url = reverse("cast-newsletter:post", args=(post.pk,))

    # Wagtail answers a denied admin view by redirecting to the dashboard.
    for response in (
        editor_without_publish_permission.get(url),
        editor_without_publish_permission.post(url, {"action": "send"}),
    ):
        assert (response.status_code, response.url) == (302, "/cms/")
    assert not NewsletterIssue.objects.exists()
    assert mail.outbox == []


def test_newsletter_page_requires_login(client, newsletter_settings, newsletter_url):
    response = client.get(newsletter_url)

    assert response.status_code == 302
    assert "/login/" in response.url


def test_send_button_mails_subscribers_once(admin_client, admin_user, newsletter_settings, post, subscribe_to, act):
    subscribe_to("alice@example.org")

    assert act("send") == ["The newsletter for “test entry” was queued."]
    assert act("send") == ["This post already has a newsletter. A post is sent only once."]

    assert [message.to for message in mail.outbox] == [["alice@example.org"]]
    issue = NewsletterIssue.objects.get(post=post)
    assert (issue.status, issue.requested_by) == (NewsletterIssue.Status.SENT, admin_user)
    content = admin_client.get(reverse("cast-newsletter:post", args=(post.pk,))).content.decode()
    assert "1 sent" in content
    assert "This post was sent. A post is sent only once." in content
    assert "Send newsletter</button>" not in content


def test_send_reports_why_a_post_cannot_be_sent(newsletter_settings, act):
    assert act("send") == ["There are no confirmed subscribers yet."]
    assert act("retry") == ["This post has not been sent yet."]
    assert act("unknown") == []
    assert not NewsletterIssue.objects.exists()


def test_failed_issue_shows_counts_and_can_be_retried(
    admin_client, newsletter_settings, newsletter_url, subscribe_to, act, flaky_backend
):
    subscribe_to("alice@example.org")
    subscribe_to("bob@example.org")
    flaky_backend.fail_for = {"bob@example.org"}
    act("send")

    content = admin_client.get(newsletter_url).content.decode()
    assert "Needs attention" in content
    assert "1 sent, 1 failed, 0 waiting, 0 handed to the mail backend without a result" in content
    assert "Send remaining mails" in content

    flaky_backend.fail_for = set()
    assert act("retry") == ["Sending of the remaining mails was queued."]

    assert sorted(message.to[0] for message in mail.outbox) == ["alice@example.org", "bob@example.org"]
    assert NewsletterIssue.objects.get().status == NewsletterIssue.Status.SENT
    assert not NewsletterDelivery.objects.exists()


def test_issue_error_is_shown(admin_client, newsletter_settings, newsletter_url, subscribe_to, post):
    subscribe_to("alice@example.org")
    NewsletterIssue.objects.create(
        post=post, blog=post.blog, status=NewsletterIssue.Status.FAILED, error_message="Sender refused"
    )

    assert "Sender refused" in admin_client.get(newsletter_url).content.decode()


def test_test_mail_is_sent_to_the_given_address(admin_client, admin_user, newsletter_settings, newsletter_url, act):
    admin_user.email = "editor@example.org"
    admin_user.save()
    assert 'value="editor@example.org"' in admin_client.get(newsletter_url).content.decode()

    assert act("test", email="someone@example.org") == ["A test mail was sent to someone@example.org."]

    [message] = mail.outbox
    assert message.to == ["someone@example.org"]
    assert message.subject.startswith("[Test] ")
    assert not NewsletterIssue.objects.exists()


def test_test_mail_reports_invalid_address_and_backend_errors(newsletter_settings, act, flaky_backend, site):
    assert act("test", email="nope") == ["Enter a valid address for the test mail."]

    flaky_backend.fail_for = {"editor@example.org"}
    assert act("test", email="editor@example.org") == ["The test mail could not be sent: ConnectionError"]

    NewsletterSettings.objects.filter(site=site).update(enabled=False)
    assert act("test", email="editor@example.org") == ["The newsletter is not enabled for this site."]


class TestPostActionMenuItem:
    def is_shown(self, rf, user, page, view="edit"):
        request = rf.get("/")
        request.user = user
        return PostNewsletterMenuItem().is_shown({"view": view, "page": page, "request": request})

    def test_shown_on_the_edit_view_of_a_post_with_newsletter(self, rf, admin_user, newsletter_settings, post):
        assert self.is_shown(rf, admin_user, post) is True
        assert self.is_shown(rf, admin_user, post, view="create") is False
        assert PostNewsletterMenuItem().get_url({"page": post}) == f"/cms/newsletter/post/{post.pk}/"

    def test_hidden_without_newsletter_permission_or_post(self, rf, admin_user, user, site, blog, post):
        assert self.is_shown(rf, admin_user, post) is False
        NewsletterSettings.objects.update_or_create(site=site, defaults={"enabled": True})
        assert self.is_shown(rf, user, post) is False
        assert self.is_shown(rf, admin_user, blog) is False
        orphan = PostFactory(parent=site.root_page, title="orphan", slug="orphan", body="[]")
        assert self.is_shown(rf, admin_user, orphan) is False

    def test_post_editor_links_to_the_newsletter_page(self, admin_client, newsletter_settings, post):
        response = admin_client.get(reverse("wagtailadmin_pages:edit", args=(post.pk,)))

        assert f'href="/cms/newsletter/post/{post.pk}/"' in response.content.decode()


def test_subscribers_are_listed_in_the_admin(admin_client, newsletter_settings, subscribe_to):
    subscribe_to("alice@example.org")
    superuser = get_user_model().objects.create_superuser(username="root", password="password")
    admin_client.force_login(superuser)

    response = admin_client.get(reverse("wagtailsnippets_cast_newslettersubscriber:list"))

    assert response.status_code == 200
    assert "alice@example.org" in response.content.decode()


@pytest.mark.parametrize("language", ["en", "de"])
def test_subscribers_have_a_menu_label_that_fits_into_the_sidebar(language):
    with translation.override(language):
        assert str(NewsletterSubscriber.snippet_viewset.menu_label) == "Newsletter"


def test_subscriber_details_show_the_proof_of_consent_but_not_the_secret_key(client, subscribe_to):
    client.force_login(get_user_model().objects.create_superuser(username="root", password="password"))
    subscriber = subscribe_to(
        "alice@example.org", signup_text="Shown form", confirmation_text="Shown question", signup_reason="I like it"
    )

    url = reverse("wagtailsnippets_cast_newslettersubscriber:inspect", args=(subscriber.pk,))
    content = client.get(url).content.decode()

    for shown in ("alice@example.org", "Shown form", "Shown question", "I like it"):
        assert shown in content
    assert subscriber.token not in content


def test_newsletter_settings_are_editable_and_validated(admin_client, site):
    superuser = get_user_model().objects.create_superuser(username="root", password="password")
    admin_client.force_login(superuser)
    url = reverse("wagtailsettings:edit", args=("cast", "newslettersettings", site.pk))
    data = {
        "enabled": "on",
        "from_email": "not an address",
        "send_mode": "first_publication",
        "content": "full",
        "language": "de",
    }

    assert admin_client.get(url).status_code == 200
    invalid = admin_client.post(url, data)
    assert invalid.status_code == 200
    assert "Enter a sender like" in invalid.content.decode()

    response = admin_client.post(url, {**data, "from_email": "Blog <news@example.org>"})

    assert response.status_code == 302
    newsletter_settings = NewsletterSettings.for_site(site)
    assert newsletter_settings.enabled is True
    assert newsletter_settings.sender == "Blog <news@example.org>"
    assert newsletter_settings.send_mode == NewsletterSettings.SendMode.FIRST_PUBLICATION
    assert newsletter_settings.content == NewsletterSettings.Content.FULL


class TestTaskBackendCheck:
    def test_default_backend_passes_with_and_without_tasks_setting(self, settings):
        assert check_newsletter_task_backend(None) == []
        del settings.TASKS
        assert check_newsletter_task_backend(None) == []

    def test_unknown_backend_is_an_error(self, settings):
        settings.CAST_NEWSLETTER_TASK_BACKEND = "newsletter"

        assert [error.id for error in check_newsletter_task_backend(None)] == ["cast.E014"]

        settings.TASKS = {**settings.TASKS, "newsletter": {"BACKEND": "django_tasks.backends.dummy.DummyBackend"}}
        assert check_newsletter_task_backend(None) == []
