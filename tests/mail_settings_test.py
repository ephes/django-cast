"""The test settings provide an in-memory mailer that fits each supported Django line."""

import warnings

import django
import pytest
from django.conf import settings
from django.core import mail
from wagtail.admin.mail import send_mail

LOCMEM = "django.core.mail.backends.locmem.EmailBackend"
DJANGO_HAS_MAILERS = django.VERSION >= (6, 1)


def test_test_settings_configure_mail_the_way_the_django_line_expects():
    if DJANGO_HAS_MAILERS:
        assert set(settings.MAILERS) == {"default"}
        assert settings.MAILERS["default"]["BACKEND"] == LOCMEM
    else:
        assert not hasattr(settings, "MAILERS")
        assert settings.EMAIL_BACKEND == LOCMEM


def default_mailer_warnings(caught):
    return [warning for warning in caught if "default mailer" in str(warning.message)]


def test_wagtail_admin_mail_raises_no_default_mailer_warning():
    # Wagtail 8.0 still calls the deprecated get_connection(); only the warning
    # the test settings can prevent is checked here.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sent = send_mail("Moderation", "A page awaits review.", ["editor@example.org"])

    assert default_mailer_warnings(caught) == []
    assert sent == 1
    [message] = mail.outbox
    assert message.to == ["editor@example.org"]
    assert message.extra_headers["Auto-Submitted"] == "auto-generated"


@pytest.mark.skipif(not DJANGO_HAS_MAILERS, reason="MAILERS and its deprecations arrive with Django 6.1")
def test_wagtail_admin_mail_without_mailers_would_warn(settings):
    """Control for the test above: the warning it guards against is real on this Django line."""
    del settings.MAILERS

    with warnings.catch_warnings():
        # Raise at the warning, before Django falls back to its SMTP default.
        warnings.filterwarnings("error", message=".*default mailer")
        # Django 6.1 calls it a pending deprecation, Django 6.2 a deprecation.
        with pytest.raises((PendingDeprecationWarning, DeprecationWarning), match="default mailer"):
            send_mail("Moderation", "A page awaits review.", ["editor@example.org"])

    assert mail.outbox == []
