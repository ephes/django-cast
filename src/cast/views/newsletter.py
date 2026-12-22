"""Public newsletter pages: signup, double opt-in confirmation and unsubscribe.

Confirmation and unsubscribing happen on POST only. Mail scanners and link
previews fetch the links of a mail with GET; they must neither confirm a
signup nor remove a subscriber.
"""

from __future__ import annotations

from typing import Any

from django import forms
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.template.loader import select_template
from django.utils import translation
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from wagtail.models import Site

from .. import appsettings
from ..models import Blog, NewsletterSettings
from ..models.theme import get_template_base_dir
from ..newsletter.content import html_to_mail_content
from ..newsletter.mail import (
    NewsletterSite,
    enabled_newsletter_site_for,
    newsletter_site_for,
    newsletter_template_names,
)
from ..newsletter.subscriptions import (
    confirm,
    find_confirmable,
    find_subscriber,
    signup_allowed,
    store_signup_reason,
    subscribe,
    unsubscribe,
)
from ..robots import apply_blog_robots_header
from ..site_lookup import get_site_specific_unrestricted_page_or_404

HONEYPOT_FIELD = "topic"


class NewsletterSignupForm(forms.Form):
    email = forms.EmailField(max_length=254)
    # People never see this field; scripts that fill in every input give themselves away.
    topic = forms.CharField(required=False, max_length=200)


class NewsletterReasonForm(forms.Form):
    """The voluntary question after the confirmation."""

    reason = forms.CharField(required=False, max_length=1000)


def _render_page(
    request: HttpRequest,
    newsletter_site: NewsletterSite | None,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status: int = 200,
    robots_blog: Blog | None = None,
) -> HttpResponse:
    """Render a newsletter page in the site's theme and newsletter language.

    Without ``newsletter_site`` the page uses the request's site settings and has
    no blog in its context. ``robots_blog`` only decides the ``X-Robots-Tag``
    policy (its ``noindex``) when there is no ``newsletter_site`` to take it from.
    """
    blog = newsletter_site.blog if newsletter_site is not None else None
    site = newsletter_site.site if newsletter_site is not None else Site.find_for_request(request)
    if newsletter_site is not None:
        newsletter_settings = newsletter_site.settings
    else:
        newsletter_settings = NewsletterSettings.for_site(site) if site is not None else NewsletterSettings()
    language = newsletter_settings.template_language
    shells = ["cast/newsletter/base.html"]
    template_base_dir = None
    if site is not None:
        template_base_dir = get_template_base_dir(request, getattr(blog, "template_base_dir", None))
        # A theme integrates the pages by providing cast/<theme>/newsletter/base.html.
        shells.insert(0, f"cast/{template_base_dir}/newsletter/base.html")
    page_context = {
        "blog": blog,
        "blog_url": blog.get_url(request) if blog is not None else "",
        "pending_days": appsettings.CAST_NEWSLETTER_PENDING_DAYS,
        "newsletter_settings": newsletter_settings,
        "privacy_url": newsletter_settings.privacy_url,
        "imprint_url": newsletter_settings.imprint_url,
        "template_base_dir": template_base_dir,
        "newsletter_base_template": select_template(shells),
        # The form a visitor sees and the one stored as proof of consent are the same template.
        "newsletter_form_template": select_template(newsletter_template_names(language, "form.html")),
        **(context or {}),
    }
    with translation.override(language):
        response = render(request, newsletter_template_names(language, name), page_context, status=status)
    # Pages addressed by a secret link must not leak it to other hosts or to search engines.
    # "no-referrer" would also blank the Origin header of the forms on these pages,
    # and Django's CSRF check then rejects them.
    response["Referrer-Policy"] = "same-origin"
    response["X-Robots-Tag"] = "noindex"
    # The pages of a noindex blog also keep crawlers from following their links.
    return apply_blog_robots_header(response, blog if blog is not None else robots_blog)


def _shown_text(
    request: HttpRequest, newsletter_site: NewsletterSite | None, name: str, context: dict[str, Any]
) -> str:
    """Return the wording of a newsletter template as plain text, without the theme around it.

    It is stored as proof of what a subscriber agreed to, so it comes from the
    same template as the page, including a project's own version of it.
    """
    context = {**context, "newsletter_base_template": select_template(["cast/newsletter/content_only.html"])}
    page = _render_page(request, newsletter_site, name, context).content.decode()
    return html_to_mail_content(page, base_url=request.build_absolute_uri()).text


@never_cache
@require_http_methods(["GET", "POST"])
def newsletter_subscribe(request: HttpRequest, slug: str) -> HttpResponse:
    """Show the signup form of a blog or podcast and accept signups."""
    blog = get_site_specific_unrestricted_page_or_404(Blog, request, slug=slug)
    newsletter_site = enabled_newsletter_site_for(blog)
    if newsletter_site is None:
        raise Http404("The newsletter is not enabled for this site.")
    form = NewsletterSignupForm(request.POST or None)
    context: dict[str, Any] = {"form": form, "subscribe_url": request.path}
    if request.method != "POST":
        return _render_page(request, newsletter_site, "subscribe.html", context)
    if not form.is_valid():
        return _render_page(request, newsletter_site, "subscribe.html", context, status=400)
    if form.cleaned_data[HONEYPOT_FIELD]:
        # Answer like a successful signup so the script learns nothing.
        return _render_page(request, newsletter_site, "subscribe_done.html")
    if not signup_allowed(request):
        return _render_page(request, newsletter_site, "subscribe.html", {**context, "rate_limited": True}, status=429)
    signup_text = _shown_text(request, newsletter_site, "form.html", context)
    subscribe(newsletter_site, form.cleaned_data["email"], signup_text=signup_text)
    return _render_page(request, newsletter_site, "subscribe_done.html")


@never_cache
@require_http_methods(["GET", "POST"])
def newsletter_confirm(request: HttpRequest, token: str) -> HttpResponse:
    """Second step of the double opt-in: a button on GET, the confirmation on POST.

    The page after the confirmation asks why the visitor signed up. The answer
    is voluntary and posted to the same secret link.
    """
    subscriber = find_confirmable(token)
    if subscriber is None:
        return _render_page(request, None, "confirm_invalid.html", status=404)
    blog = subscriber.blog
    newsletter_site = newsletter_site_for(blog)
    context: dict[str, Any] = {"confirm_url": request.path, "subscriber": subscriber}
    if subscriber.status == subscriber.Status.PENDING:
        if request.method != "POST":
            return _render_page(request, newsletter_site, "confirm.html", context, robots_blog=blog)
        subscriber = confirm(token, confirmation_text=_shown_text(request, newsletter_site, "confirm.html", context))
        if subscriber is None:
            return _render_page(request, None, "confirm_invalid.html", status=404)
        context["subscriber"] = subscriber
    status = 200
    if request.method == "POST" and "reason" in request.POST:
        form = NewsletterReasonForm(request.POST)
        context["reason_form"] = form
        if not form.is_valid():
            status = 400
        elif reason := form.cleaned_data["reason"]:
            store_signup_reason(token, reason)
            context["reason_saved"] = True
    return _render_page(request, newsletter_site, "confirm_done.html", context, status=status, robots_blog=blog)


@csrf_exempt  # RFC 8058 one-click requests come from mail providers, without cookies or a CSRF token.
@never_cache
@require_http_methods(["GET", "POST"])
def newsletter_unsubscribe(request: HttpRequest, token: str) -> HttpResponse:
    """Unsubscribe with the secret link of a mail.

    POST removes the subscription, both for the button on this page and for
    the ``List-Unsubscribe-Post`` request of a mail client. Unknown and already
    used links get the same answer as valid ones.
    """
    subscriber = find_subscriber(token)
    newsletter_site = newsletter_site_for(subscriber.blog) if subscriber is not None else None
    robots_blog = subscriber.blog if subscriber is not None else None
    if request.method == "POST":
        unsubscribe(token)
        return _render_page(request, newsletter_site, "unsubscribe_done.html", robots_blog=robots_blog)
    if subscriber is None:
        return _render_page(request, None, "unsubscribe_done.html")
    return _render_page(
        request, newsletter_site, "unsubscribe.html", {"unsubscribe_url": request.path}, robots_blog=robots_blog
    )
