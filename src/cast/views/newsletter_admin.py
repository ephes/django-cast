"""Wagtail admin page for sending one post to the newsletter subscribers."""

from __future__ import annotations

from typing import Any

from django import forms
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods
from wagtail.admin import messages

from ..models import NewsletterIssue, Post
from ..newsletter.mail import NewsletterError, describe_send_error, newsletter_site_for
from ..newsletter.sending import (
    blog_for_post,
    confirmed_subscribers,
    delivery_counts,
    queue_issue,
    retry_issue,
    send_test_message,
)


class NewsletterTestMailForm(forms.Form):
    email = forms.EmailField(max_length=254)


def user_can_send_newsletter(request: HttpRequest, post: Post) -> bool:
    """Sending is a form of publishing, so it needs the page's publish permission."""
    return bool(post.permissions_for_user(request.user).can_publish())


def _send(request: HttpRequest, post: Post) -> None:
    if queue_issue(post, requested_by=request.user):
        messages.success(request, _("The newsletter for “%(title)s” was queued.") % {"title": post.title})
    else:
        messages.warning(request, _("This post already has a newsletter. A post is sent only once."))


def _retry(request: HttpRequest, post: Post) -> None:
    issue = NewsletterIssue.objects.filter(post_id=post.pk).first()
    if issue is None:
        raise NewsletterError(_("This post has not been sent yet."))
    retry_issue(issue)
    messages.success(request, _("Sending of the remaining mails was queued."))


def _test(request: HttpRequest, post: Post) -> None:
    form = NewsletterTestMailForm(request.POST)
    if not form.is_valid():
        raise NewsletterError(_("Enter a valid address for the test mail."))
    try:
        send_test_message(post, form.cleaned_data["email"])
    except NewsletterError:
        raise
    except Exception as error:
        raise NewsletterError(
            _("The test mail could not be sent: %(error)s") % {"error": describe_send_error(error)}
        ) from None
    messages.success(request, _("A test mail was sent to %(email)s.") % {"email": form.cleaned_data["email"]})


ACTIONS = {"send": _send, "retry": _retry, "test": _test}


@require_http_methods(["GET", "POST"])
def post_newsletter(request: HttpRequest, post_id: int) -> HttpResponse:
    """Show the newsletter state of a post; send it, retry it or send a test mail."""
    post = get_object_or_404(Post, pk=post_id)
    if not user_can_send_newsletter(request, post):
        raise PermissionDenied
    if request.method == "POST":
        action = ACTIONS.get(request.POST.get("action", ""))
        if action is not None:
            try:
                action(request, post)
            except NewsletterError as error:
                messages.error(request, str(error))
        return redirect(reverse("cast-newsletter:post", args=(post.pk,)))

    blog = blog_for_post(post)
    newsletter_site = newsletter_site_for(blog) if blog is not None else None
    issue = NewsletterIssue.objects.filter(post_id=post.pk).first()
    context: dict[str, Any] = {
        "post": post,
        "blog": blog,
        "newsletter_settings": newsletter_site.settings if newsletter_site is not None else None,
        "enabled": newsletter_site is not None and newsletter_site.settings.enabled,
        "subscriber_count": confirmed_subscribers(blog).count() if blog is not None else 0,
        "issue": issue,
        "counts": delivery_counts(issue) if issue is not None else None,
        "can_retry": issue is not None and issue.status != NewsletterIssue.Status.SENT,
        "test_form": NewsletterTestMailForm(initial={"email": getattr(request.user, "email", "")}),
        "edit_url": reverse("wagtailadmin_pages:edit", args=(post.pk,)),
    }
    return render(request, "cast/wagtail/newsletter_post.html", context)
