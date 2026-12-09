from typing import Any

from django import template
from django.template import Context
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import translation

from ..newsletter.mail import enabled_newsletter_site_for, newsletter_template_names
from ..views.newsletter import NewsletterSignupForm

register = template.Library()


@register.simple_tag(takes_context=True)
def newsletter_signup_form(context: Context, blog: Any = None) -> str:
    """Render the signup form of a blog or podcast; empty while its site has no newsletter.

    Without an argument the ``blog`` template variable is used. The form posts to
    the standalone signup page, which shows errors and the "check your inbox" text.
    """
    blog = blog or context.get("blog")
    newsletter_site = enabled_newsletter_site_for(blog) if blog is not None else None
    if newsletter_site is None:
        return ""
    language = newsletter_site.language
    form_context = {
        "blog": newsletter_site.blog,
        "form": NewsletterSignupForm(),
        "newsletter_settings": newsletter_site.settings,
        "privacy_url": newsletter_site.settings.privacy_url,
        "subscribe_url": reverse("cast:newsletter-subscribe", kwargs={"slug": newsletter_site.blog.slug}),
    }
    with translation.override(language):
        return render_to_string(
            newsletter_template_names(language, "form.html"), form_context, request=context.get("request")
        )
