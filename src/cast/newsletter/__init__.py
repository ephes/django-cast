"""Email newsletter for blogs and podcasts.

Subscribers sign up per blog with double opt-in, every mail carries an
unsubscribe link (one-click in mail clients that support RFC 8058), and a post is mailed at most once. Sending only uses Django's
mail API, so the project's email backend (or ``CAST_NEWSLETTER_MAILER``) decides
how mail leaves the server.

Import the public functions from the submodules after Django's apps are loaded,
for example ``from cast.newsletter.subscriptions import block_address``.
"""
