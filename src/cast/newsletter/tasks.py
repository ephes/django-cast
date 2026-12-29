"""Django Tasks entry points of the newsletter.

Both tasks are queued on the backend named by ``CAST_NEWSLETTER_TASK_BACKEND``.
"""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone
from django_tasks import task

from .. import appsettings
from .sending import send_issue, waits_for_images
from .subscriptions import send_confirmation

CHECK_IMAGES_AGAIN_AFTER = timedelta(minutes=1)


@task()
def send_newsletter_issue(issue_id: int) -> None:
    """Mail one post to the subscribers of its blog, but not before the conversion service has made its images."""
    if waits_for_images(issue_id):
        queued = send_newsletter_issue.using(backend=appsettings.CAST_NEWSLETTER_TASK_BACKEND)
        if queued.get_backend().supports_defer:
            queued.using(run_after=timezone.now() + CHECK_IMAGES_AGAIN_AFTER).enqueue(issue_id)
            return
    send_issue(issue_id)


@task()
def send_newsletter_confirmation(subscriber_id: int, job: str) -> None:
    """Send the double opt-in mail of one signup, if its reservation is still current."""
    send_confirmation(subscriber_id, job)
