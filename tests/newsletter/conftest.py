import pytest
from django.core.cache import cache

from cast.models import NewsletterSettings, NewsletterSubscriber
from tests.newsletter.backends import FlakyBackend


@pytest.fixture(autouse=True)
def clean_newsletter_state():
    cache.clear()
    FlakyBackend.fail_for = set()
    FlakyBackend.closed = 0
    yield
    cache.clear()


@pytest.fixture()
def newsletter_settings(site):
    newsletter_settings = NewsletterSettings.for_site(site)
    newsletter_settings.enabled = True
    newsletter_settings.from_email = "Test Blog <newsletter@example.org>"
    newsletter_settings.language = "en"
    newsletter_settings.save()
    return newsletter_settings


@pytest.fixture()
def subscribe_to(blog):
    def create(email, status=NewsletterSubscriber.Status.CONFIRMED, **kwargs):
        return NewsletterSubscriber.objects.create(blog=kwargs.pop("blog", blog), email=email, status=status, **kwargs)

    return create


@pytest.fixture()
def flaky_backend(settings):
    settings.CAST_NEWSLETTER_MAILER = "tests.newsletter.backends.FlakyBackend"
    return FlakyBackend
