"""Django Tasks entry points of the newsletter.

Both tasks are queued on the backend named by ``CAST_NEWSLETTER_TASK_BACKEND``.
"""

from __future__ import annotations

from django_tasks import task

from .sending import send_issue
from .subscriptions import send_confirmation


@task()
def send_newsletter_issue(issue_id: int) -> None:
    """Mail one post to the subscribers of its blog."""
    send_issue(issue_id)


@task()
def send_newsletter_confirmation(subscriber_id: int, job: str) -> None:
    """Send the double opt-in mail of one signup, if its reservation is still current."""
    send_confirmation(subscriber_id, job)
