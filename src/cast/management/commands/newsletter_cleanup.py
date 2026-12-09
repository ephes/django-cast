from typing import Any

from django.core.management.base import BaseCommand

from ...newsletter.subscriptions import delete_expired_pending


class Command(BaseCommand):
    help = (
        "Delete newsletter signups that were not confirmed within CAST_NEWSLETTER_PENDING_DAYS. "
        "Signups also clean up their own blog, so this is only needed for blogs without new signups."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        deleted = delete_expired_pending()
        self.stdout.write(f"Deleted {deleted} unconfirmed newsletter signup(s).")
