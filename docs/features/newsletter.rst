.. _newsletter:

**********
Newsletter
**********

Django Cast can mail the subscribers of a blog or podcast when a new post or
episode is out. The feature is small on purpose:

* Subscribers sign up per blog with **double opt-in**: nobody gets a
  newsletter before confirming the address.
* Every mail has an **unsubscribe link** that needs neither a login nor the
  address, and the ``List-Unsubscribe`` and ``List-Unsubscribe-Post`` headers
  (RFC 8058) let mail clients show their own one-click unsubscribe button (see
  `Unsubscribing`_ for the two requirements).
* There is **no tracking**: no tracking pixel, no rewritten links, no open or
  click statistics.
* A post is mailed **at most once**. By default the mail contains the title, a
  short text and the link to the post. A site can send the
  `whole post <Whole posts_>`_ instead.
* Sending only uses Django's mail API. Your project's email backend decides
  how mail leaves the server; django-cast adds no dependency and knows no mail
  provider.

The newsletter is off until a site turns it on.

Setup
=====

1. Run ``python manage.py migrate`` to create the newsletter tables.
2. Configure sending mail in your Django settings as usual (``EMAIL_BACKEND``
   or, from Django 6.1 on, ``MAILERS``; see `Email backend`_).
3. In the Wagtail admin open **Settings → Newsletter settings**, tick
   **Newsletter enabled** and set the sender.
4. Link to the signup page or put the signup form into your templates (see
   `Signup form`_).
5. For more than a handful of subscribers, send in a background worker (see
   `Background sending`_).

Run ``python manage.py check`` afterwards; ``cast.E014`` reports a
``CAST_NEWSLETTER_TASK_BACKEND`` that does not exist in ``settings.TASKS``.

Site settings
=============

The settings are stored per Wagtail site (**Settings → Newsletter settings**):

Newsletter enabled
    Turns on the signup page, the signup form tag and sending for the site.
    Confirmation and unsubscribe links keep working when it is turned off.

Sender
    The ``From`` address of confirmation mails and newsletters, for example
    ``My Blog <newsletter@example.org>``. Blank uses ``DEFAULT_FROM_EMAIL``.
    Your mail provider or relay must allow this address, and its domain should
    have SPF and DKIM set up, otherwise mails end up in spam folders.

Reply-To
    Optional address for replies.

Sending
    *Only when an editor presses “Send newsletter”* (the default) or
    *Automatically when a post is published for the first time*. See
    `Sending a post`_.

Content of the mail
    *Title, a short text and the link to the post* (the default) or *The whole
    post*. See `Whole posts`_.

Language
    Language of the newsletter pages and mails, for example ``de`` or ``en``.
    Blank uses ``LANGUAGE_CODE``. German and English texts are included;
    other languages fall back to English until you add templates (see
    `Wording and templates`_).

Imprint URL, Privacy policy URL
    Optional links shown in every mail; the privacy link is also shown below
    the signup form.

Signup form
===========

Each blog and podcast has a signup page at
``/cast/newsletter/subscribe/<blog-slug>/`` (URL name
``cast:newsletter-subscribe``). It answers 404 while the newsletter is off,
and for blogs with view restrictions.

To show the form on your own pages, use the template tag. It renders nothing
while the newsletter is off, so it can stay in the template:

.. code-block:: html+django

    {% load cast_newsletter %}

    {% newsletter_signup_form %}       {# uses the "blog" template variable #}
    {% newsletter_signup_form blog %}  {# or pass a blog or podcast #}

The form posts to the signup page, which shows validation errors and the
"please check your inbox" text. It contains a CSRF token, so do not put it on
pages that a shared cache stores for all visitors; link to the signup page
there instead.

What happens on signup:

1. The address is stored as *waiting for confirmation* and gets one mail with
   a confirmation link. The link opens a page with a "Yes, subscribe" button.
   Only the button confirms: mail scanners that open every link in a mail
   cannot confirm a signup.
2. After the confirmation the address is *confirmed* and receives newsletters.
   The page then asks "Why did you sign up?". The answer is voluntary, and the
   page says so; it is shown in the subscriber's details in the admin.
3. Signups that are not confirmed within :ref:`CAST_NEWSLETTER_PENDING_DAYS
   <cast_newsletter_pending_days>` days expire. They are deleted the next time
   someone signs up for the same blog, or by the
   :ref:`newsletter_cleanup <newsletter_cleanup_command>` command.

Protection against abuse:

* The answer is the same for new, known and blocked addresses, and also when
  the confirmation mail cannot be sent (the task backend records the failed
  task instead), so the form does not reveal who subscribes. The confirmation mail is sent by the task
  backend (see `Background sending`_), so with a worker the answer does not
  wait for the mail server. The form is not hardened against precise timing
  measurements: a new address costs one more database write and one enqueued
  task than a known one, and with the immediate backend it takes as long as
  sending one mail.
* A waiting address gets at most one confirmation mail per 15 minutes,
  however often it is entered. A mail that could not be sent counts as that
  attempt and is not retried by itself: the visitor has to sign up again, and
  a new mail goes out if 15 minutes have passed.
* Signups are limited per client address
  (:ref:`CAST_NEWSLETTER_SIGNUP_RATE_LIMIT <cast_newsletter_signup_rate_limit>`).
* A hidden honeypot field catches scripts that fill in every field. They get
  the normal answer, but nothing is stored or sent.

Unsubscribing
=============

The link at the end of every mail opens a page with a single "Unsubscribe"
button; no login and no address entry. That makes two clicks on purpose: mail
scanners open every link of a mail, and a link that unsubscribed right away would
let them remove subscribers. Mail clients that support RFC 8058
unsubscribe with one click, through the ``List-Unsubscribe-Post`` request. In both cases
the subscriber row is **deleted**. Old and unknown links get the same friendly
answer as valid ones.

Mail providers only show their unsubscribe button under two conditions, which
come from RFC 8058:

* The site is served over **HTTPS**. django-cast builds the links from the
  Wagtail site record (**Settings → Sites**); with port 443 they start with
  ``https://``. For a plain HTTP site the mails still carry the
  ``List-Unsubscribe`` header and the link, but not ``List-Unsubscribe-Post``.
* Your mail server or provider signs the mails with **DKIM**, and the
  signature covers the ``List-Unsubscribe`` and ``List-Unsubscribe-Post``
  headers. Hosted providers do this by default; for your own relay, add both
  header names to the signed headers (for OpenDKIM: ``SignHeaders``).

Sending a post
==============

With the newsletter enabled, the editor of a post or episode has a
**Newsletter** entry in its action menu (next to *Save draft* and *Publish*).
It opens the post's newsletter page with:

* the sender and the number of confirmed subscribers,
* **Send test mail**: sends this post's mail to one address, marked with
  ``[Test]`` in the subject. Use it to check the wording and that your mail
  backend accepts the sender. A test mail does not count as sending the post;
* **Send newsletter**: queues the mail for all confirmed subscribers of the
  blog. This needs the *publish* permission for the page;
* the state of the mailing and, if some mails failed, **Send remaining mails**.

Rules:

* Only published posts without view restrictions can be sent, and only while
  their blog is published too. The mail uses the published version.
* A post can be sent once. The button disappears afterwards.
* The recipients are the subscribers that are confirmed when sending starts.
  Whoever unsubscribes while a mailing runs is skipped. If nobody is left
  before the first mail goes out, the mailing is dropped and the post can be
  sent later.
* The mailing belongs to the blog the post was in when it was queued. If the
  post is moved to another blog or unpublished before everything is sent,
  the rest is not sent and the newsletter page says so. This is checked
  before every single mail.

Whole posts
-----------

With **Content of the mail** set to *The whole post*, the mail contains the
overview and the detail part of the post, both as HTML and as plain text.
Above the post are a link to read it in the browser and a sentence that says why the
mail was sent. If the site has a **Reply-To** address, the end of the mail invites
readers to reply.

The post is rendered like a feed entry, always with the built-in ``plain``
theme, and then reduced to what mail clients can show. Custom blocks therefore
appear in the mail as they do in feeds. In detail:

* **Links** are absolute.
* **Images** are single JPEG files (no ``<picture>``), shown at most 600 pixels
  wide. The mail uses the largest rendition of up to 1200 pixels, or the one of the page
  if the image has no smaller one. If ``CAST_IMAGE_FORMATS`` has no JPEG,
  only the alt text appears; gallery thumbnails link to the large image. Many mail
  clients load images only on request. The mail stays readable without them,
  because the alt text takes their place, so give your images alt texts. The
  images are loaded from your media storage, so its URLs must not expire.
  With the conversion service (:ref:`conversion_service`) the mails wait up to six
  hours for images whose sizes are not there yet.
* **Audio, video and embedded content** become a link to the post.
* **Code** keeps its lines and loses the highlighting colors.
* Scripts, forms' input fields, styles and hidden elements are left out.

Gmail cuts off mails with more than about 102 KB of HTML and hides the end
with the unsubscribe link. django-cast therefore stops a post after 80 KB of
HTML and links to the rest. For comparison: a blog's weekly notes with long link
lists and a gallery of 25 images need about 8 to 12 KB, because the
simplified HTML is much smaller than the page. Send a test mail to see
whether a very long post was cut.

Automatic sending
-----------------

With **Sending** set to *Automatically when a post is published for the first
time*, publishing a post queues its newsletter. Later corrections and
re-publications, scheduled posts before their go-live time, copies of pages
and alias updates do not send. If there are no confirmed subscribers at that
moment, nothing is recorded and the post can still be sent by hand later.
A newsletter problem never blocks publishing; it is logged instead.

.. warning::

    In automatic mode every post that goes live for the first time is mailed,
    also posts created by an import or a script. Switch to manual sending
    before you import older content.

Failures and retries
--------------------

Each mail is marked in the database before it is handed to the mail backend.
A task that runs twice, or two workers picking up the same mailing, therefore
never mail an address twice. If the mail backend refuses a mail, that mail is
recorded as failed and the mailing continues; after five failures in a row it
stops, because the cause is then usually the configuration (for example a
sender address the provider does not accept). The newsletter page names the
last error by its kind and status number, for example
``SMTPSenderRefused (550)``; a failed test mail is reported the same way. The
mail server's own text is neither stored nor shown, because it usually quotes
the recipient's address. Your mail server or provider has the details.
**Send remaining mails** sends what failed or is
still waiting; subscribers who already got the post are not mailed again.

One case cannot be decided automatically: a worker that dies after handing a
mail to the backend but before recording the result. That mail stays "handed
to the mail backend without a result". **Send remaining mails** sends such
mails again once they are older than 15 minutes, so in this rare case one
subscriber per dead worker may get the post twice.

Email backend
=============

django-cast builds plain ``EmailMultiAlternatives`` messages (text and HTML)
and hands them to the project's email backend. Any Django email backend works:

.. code-block:: python

    # SMTP
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = "smtp.example.org"
    EMAIL_PORT = 587
    EMAIL_USE_TLS = True
    EMAIL_HOST_USER = "..."
    EMAIL_HOST_PASSWORD = "..."
    EMAIL_TIMEOUT = 30

.. code-block:: python

    # django-anymail (optional, not a dependency of django-cast)
    INSTALLED_APPS += ["anymail"]
    EMAIL_BACKEND = "anymail.backends.mailgun.EmailBackend"
    ANYMAIL = {
        "MAILGUN_API_KEY": "...",
        "MAILGUN_SENDER_DOMAIN": "mg.example.org",
        # Optional: a self-hosted or EU endpoint that speaks the same API.
        "MAILGUN_API_URL": "https://api.eu.mailgun.net/v3",
    }

.. code-block:: python

    # Django 6.1 and later: MAILERS replaces EMAIL_BACKEND and the other
    # EMAIL_* connection settings. Django refuses to start with both.
    MAILERS = {
        "default": {
            "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "OPTIONS": {"host": "smtp.example.org", "port": 587, "use_tls": True, "timeout": 30},
        },
    }

To send newsletters through a different backend than the rest of the project
(for example transactional mail over SMTP, newsletters over a provider), set
:ref:`CAST_NEWSLETTER_MAILER <cast_newsletter_mailer>`: to the alias of a
second entry in ``MAILERS``, or without ``MAILERS`` to the dotted path of the
backend.

The messages carry no provider-specific options such as tags, metadata, merge
data or tracking flags. One mail is sent per subscriber, because each mail has
its own unsubscribe link. Set a timeout for SMTP so that a hanging server
cannot block a mailing forever: ``"timeout"`` in the mailer's ``OPTIONS`` with
``MAILERS``, otherwise ``EMAIL_TIMEOUT``.

Background sending
==================

Mailings and confirmation mails run as
`Django Tasks <https://github.com/RealOrangeOne/django-tasks>`_ tasks. With
the default immediate backend they run inside the request that queued them,
which is fine for a few dozen subscribers. Beyond that, use a worker, for
example the database backend:

.. code-block:: python

    INSTALLED_APPS += ["django_tasks_db"]  # pip install "django-cast[transcript-worker]"
    TASKS = {
        "default": {"BACKEND": "django_tasks.backends.immediate.ImmediateBackend"},
        "newsletter": {"BACKEND": "django_tasks_db.DatabaseBackend"},
    }
    CAST_NEWSLETTER_TASK_BACKEND = "newsletter"

.. code-block:: bash

    python manage.py db_worker --backend newsletter

The ``transcript-worker`` extra installs ``django-tasks-db``; it has the
version limits described in the "Transcript Worker" section of
:doc:`/operations/deployment` (Wagtail 7.0 LTS cannot use it). Any other
Django Tasks backend works as well. A site that already runs the transcript
worker can reuse it with ``CAST_NEWSLETTER_TASK_BACKEND = "cast_transcripts"``
instead of starting a second worker.

Managing subscribers
====================

**Newsletter** in the Wagtail admin menu lists all subscribers with blog, status
and dates, with a filter and a search by address. There you can

* delete an address (the same as unsubscribing it),
* set an address to **Blocked**, for example after a bounce. A blocked address
  is never mailed and cannot sign up again; unsubscribe links do not remove
  the block,
* open the details of an address (*Inspect*) with the stored consent and the
  voluntary answer,
* add an address by hand. Setting it to *Confirmed* skips the double opt-in,
  so only do this for addresses whose consent you can prove, for example when
  moving an existing list.

The address and the blog of an existing subscriber cannot be edited: the
consent and the links belong to that address on that list. Delete the
subscriber and add a new one instead.

The list is governed by the model permissions of *Newsletter subscriber*.

Bounces and complaints
----------------------

Django does not learn about bounces. django-cast therefore offers one
function that your project can call from its own bounce handling:

.. code-block:: python

    from cast.newsletter.subscriptions import block_address

    block_address("reader@example.org", reason="hard bounce")  # all blogs
    block_address("reader@example.org", blog=blog)             # one blog

It blocks the existing subscriptions of the address and returns how many it
changed. With django-anymail, call it from a receiver of anymail's
``tracking`` signal:

.. code-block:: python

    from anymail.signals import tracking
    from django.dispatch import receiver

    from cast.newsletter.subscriptions import block_address


    @receiver(tracking)
    def block_bounced_newsletter_address(sender, event, esp_name, **kwargs):
        if event.event_type in {"bounced", "complained"}:
            block_address(event.recipient, reason=event.event_type)

Wording and templates
=====================

All texts live in templates below ``cast/newsletter/<language>/``, with German
(``de``) and English (``en``) versions included. To change a text, put a
template with the same name into your project's template directory; to add a
language, add a directory for its code. Missing templates fall back to English.

==========================  ====================================================
Template                    Purpose
==========================  ====================================================
``form.html``               The signup form (also used by the template tag)
``subscribe.html``          Signup page
``subscribe_done.html``     "Please check your inbox" page
``confirm.html``            Confirmation page with the button
``confirm_done.html``       "Subscription confirmed" page
``confirm_invalid.html``    Expired or unknown confirmation link
``unsubscribe.html``        Unsubscribe page with the button
``unsubscribe_done.html``   "You are unsubscribed" page
``confirm_subject.txt``     Subject of the confirmation mail
``confirm_body.txt``        Confirmation mail, text part
``confirm_body.html``       Confirmation mail, HTML part
``issue_subject.txt``       Subject of the newsletter
``issue_body.txt``          Newsletter, text part
``issue_body.html``         Newsletter, HTML part
==========================  ====================================================

Mail templates get ``blog``, ``blog_url``, ``site``, ``newsletter_settings``,
``is_podcast``, ``imprint_url`` and ``privacy_url``; the confirmation mail
adds ``confirm_url`` and ``pending_days``; the newsletter adds ``post``,
``post_url``, ``teaser``, ``is_episode``, ``content`` and ``unsubscribe_url``.
``teaser`` is the post's search description or, without one, the first 60 words of its
overview paragraphs. ``content`` is empty unless the site sends whole posts;
then ``content.html`` and ``content.text`` hold the post, ``content.truncated``
says whether it was cut, and ``has_audio`` whether it has audio. A project that
overrides ``issue_body.html`` or ``issue_body.txt`` has to add ``content`` there,
otherwise its mails stay as they are. ``content.html`` is finished HTML, so output
it with ``|safe``. Text templates are wrapped in ``{% autoescape off %}``.
Keep ``unsubscribe_url`` in both parts of the newsletter, and do not add
remote images with an address per recipient if you want to stay free of tracking.

A project that overrides ``confirm_done.html`` decides there whether to ask for
the reason: a form that posts ``reason`` to ``confirm_url``. Leave the form out if you
do not want to ask. The wording of ``form.html`` and ``confirm.html`` is stored
as proof of consent (see `Privacy`_), also for your own versions.

Page layout
-----------

The pages extend a shell template that provides the blocks
``newsletter_title`` and ``newsletter_content``. django-cast looks for
``cast/<theme>/newsletter/base.html`` first and falls back to the standalone
``cast/newsletter/base.html``. The built-in ``plain`` and ``bootstrap4``
themes and the external Bootstrap 5, Vue and React themes include a shell. For your own theme, add one that extends the theme's
base template:

.. code-block:: html+django

    {# templates/cast/mytheme/newsletter/base.html #}
    {% extends "cast/mytheme/base.html" %}

    {% block title %}{% block newsletter_title %}{% endblock %}{% endblock %}

    {% block content %}
      {% block newsletter_content %}{% endblock %}
    {% endblock %}

Privacy
========

What is stored per subscriber:

* the address, the blog, the status and a random key for the links,
* the **proof of consent**: the text of the signup form with the time of the
  signup, and the text of the confirmation page, including its button, with the
  time of the confirmation. Both are the texts of the templates at that
  moment, so a later change of the wording does not change the proof. Text
  that your own page shows around the form is not included,
* the time of the last confirmation mail,
* the voluntary answer to "Why did you sign up?".

No IP address is stored; the signup limit keeps only a hash of the client address in
the cache for the length of the limit window. Subscribers from before
version 0.2.71 and addresses added by hand have no stored texts.

What remains after unsubscribing
--------------------------------

Unsubscribing deletes the row immediately, with the address, the proof of consent and the
voluntary answer. Nothing that points to the person remains, not even
a hash of the address, which would still be personal data.

This is a decision between two duties. Whoever sends newsletters must be able to
prove consent (Article 7(1) GDPR), and some senders therefore keep the proof for
years after the end of a subscription. The proof is needed as long as mails are sent;
afterwards it would only serve to answer a late complaint about an old
mail. django-cast gives that up in favor of data minimization (Article 5(1)(c)
GDPR). The price is that you cannot prove the consent of someone who has
unsubscribed. If your legal advice requires that, keep the
record outside django-cast.

What does remain, and why:

* **Counts** of a mailing (recipients, sent, failed), without names. They tell
  the editor whether a mailing was complete.
* **Blocked addresses**: the address, the blog, the status, the times and the reason for the block,
  because that is what prevents mailing them again. If a blocked address uses its
  unsubscribe link, the stored texts and the voluntary answer are deleted and the block
  stays. Delete the row in the admin if you do not want that.
* **Wagtail's log**: deleting a subscriber *in the admin* leaves an entry with
  the address in Wagtail's site history, like every deleted snippet. The
  unsubscribe link leaves no such entry.
* **Backups** of your database keep deleted rows until they expire.

Other data:

* Unconfirmed signups are deleted after
  :ref:`CAST_NEWSLETTER_PENDING_DAYS <cast_newsletter_pending_days>` days.
* While a mailing runs, django-cast keeps one row per recipient with the
  sending state. The rows are deleted when the mailing is complete.
* Mails contain no tracking links. Teaser mails contain no images. Mails with the
  whole post contain the images of the post under their public addresses, the
  same for every recipient; when a mail client loads them, your media host sees the IP address
  of the reader, as on the website. Mention this in your privacy policy.

You remain responsible for the legal side: mention the newsletter in your
privacy policy, and set the imprint and privacy URLs if your jurisdiction
requires them in every mail.

Settings
========

See :ref:`the newsletter settings reference <newsletter_settings_reference>`.
