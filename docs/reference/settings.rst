########
Settings
########

Documentation of all the configuration variables you can add to your
``DJANGO_SETTINGS_MODULE`` file, plus system checks for the runtime seams that
apply those settings safely.

*************
System checks
*************

Run ``python manage.py check`` during deployment. The ``cast.E010`` error means
django-cast could not install its guarded Wagtail publication hook; publication
rules such as the episode audio requirement are not safely enforced until the
deployment uses a supported Wagtail version and the startup warning is resolved.
``cast.E012`` means ``CAST_VOXHELM_API_BASE`` is not an absolute ``http(s)`` URL
or contains user info, a query string or a fragment.
``cast.E013`` identifies an invalid nested Podlove theme mapping by setting path.
``cast.E014`` means ``CAST_NEWSLETTER_TASK_BACKEND`` names a backend that is
missing from ``settings.TASKS``, so queueing a newsletter would fail.
``cast.E015`` means the same for ``CAST_RENDITION_TASK_BACKEND`` and the new
renditions of a replaced image.
``cast.E016`` reports wrong settings of the video conversion (:ref:`cast_video_converter`).
``cast.W004`` warns that visitors cannot play any video, because ``CAST_VIDEO_ORIGINAL_ACCESS`` hides the
uploaded files and no converter is set. ``cast.W005`` means that ffmpeg or ffprobe is missing where the check runs.

********
Comments
********

.. _cast_comments_enabled:

CAST_COMMENTS_ENABLED
=====================

Whether or not to enable comments on the site. Defaults to ``False``.

CAST_COMMENTS_EXCLUDE_FIELDS
============================

Tuple of comment model field names to hide from the public comment form.
Defaults to an empty tuple ``()``. Existing deployments that still define
``FLUENT_COMMENTS_EXCLUDE_FIELDS`` are supported as a legacy fallback when the
``CAST_*`` setting is not present.

CAST_COMMENTS_DEFAULT_MODERATOR
===============================

Dotted path to the moderator class used by the comments app. Defaults to
``"cast.moderation.Moderator"``. Existing deployments that still define
``FLUENT_COMMENTS_DEFAULT_MODERATOR`` are supported as a legacy fallback when
the ``CAST_*`` setting is not present.

CAST_COMMENTS_FORM_CSS_CLASS
============================

CSS classes applied to the rendered comment form wrapper. Defaults to
``"comments-form form-horizontal"``.

CAST_COMMENTS_LABEL_CSS_CLASS
=============================

CSS classes applied to comment form labels. Defaults to ``"col-sm-2"``.

CAST_COMMENTS_FIELD_CSS_CLASS
=============================

CSS classes applied to comment form field containers. Defaults to
``"col-sm-10"``.

.. _cast_comments_hold_without_spamfilter:

CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER
=====================================

Whether the built-in moderator (``cast.moderation.Moderator``) holds new
comments for approval while no trained spam filter exists. Defaults to
``False``: without a trained filter, comments are published immediately. Set to
the literal ``True`` to save them as non-public (``is_public = False``,
``is_removed = False``) until staff approve them in the admin. Once a trained
filter exists, it decides as before. Custom moderators ignore the setting. See
:ref:`comments_moderation`.

.. _cast_comments_allow_author_edits:

CAST_COMMENTS_ALLOW_AUTHOR_EDITS
================================

Whether to let an anonymous author edit or delete their own comment from the
same browser. Defaults to ``False`` (opt-in). Set to the literal ``True`` to
enable it — a string such as ``"False"`` does not turn it on.

Requires a **server-side session backend**: the ``signed_cookies``
``SESSION_ENGINE`` is rejected by the cast system checks (``cast.E006``),
because comment ownership is tracked in the session and a client-carried list
cannot be revoked. See :ref:`comments_author_edits` for the full behaviour and
privacy notes.

.. _cast_comments_author_edit_window:

CAST_COMMENTS_AUTHOR_EDIT_WINDOW
================================

Optional hard time window, in integer seconds, for author edit/delete actions.
Defaults to ``0``, which means there is no additional hard time cap beyond the
same-browser session, reply, visibility, and rate-limit rules. A positive value
applies to both edit and delete, counted from the comment's submission time.
Only relevant when
:ref:`CAST_COMMENTS_ALLOW_AUTHOR_EDITS <cast_comments_allow_author_edits>` is
enabled. The value must be a non-negative integer; invalid values are reported
by the cast system checks as ``cast.E007``.

.. _cast_comments_owned_ids_cap:

CAST_COMMENTS_OWNED_IDS_CAP
===========================

The maximum number of owned comment ids tracked in a single session. Older
entries are dropped once the cap is reached. Defaults to ``200``; ``0`` means
**no cap** (every id is kept). Only relevant when
:ref:`CAST_COMMENTS_ALLOW_AUTHOR_EDITS <cast_comments_allow_author_edits>` is
enabled.

.. _cast_comments_edit_rate_limit:

CAST_COMMENTS_EDIT_RATE_LIMIT
=============================

The maximum number of author edit/delete actions allowed per session within
``CAST_COMMENTS_EDIT_RATE_WINDOW`` seconds. Defaults to ``30``; ``0``
**disables** rate limiting. Only relevant when
:ref:`CAST_COMMENTS_ALLOW_AUTHOR_EDITS <cast_comments_allow_author_edits>` is
enabled.

.. _cast_comments_edit_rate_window:

CAST_COMMENTS_EDIT_RATE_WINDOW
==============================

The length, in seconds, of the rate-limit window used by
``CAST_COMMENTS_EDIT_RATE_LIMIT``. Defaults to ``60`` and must be a positive
integer. Only relevant when
:ref:`CAST_COMMENTS_ALLOW_AUTHOR_EDITS <cast_comments_allow_author_edits>` is
enabled.

.. _cast_comments_allowed_target_models:

CAST_COMMENTS_ALLOWED_TARGET_MODELS
===================================

Default: ``[]``. Lowercase ``app_label.model`` labels for deliberately public
non-page comment targets. Wagtail Page models and subclasses are supported
without listing them. Unsupported models are refused before any row lookup.
Generic-comment integrations must explicitly opt in on upgrade. See
:doc:`/features/comments` for publication-time policy checks and race limits.

.. _cast_comments_post_rate_limit:

CAST_COMMENTS_POST_RATE_LIMIT
=============================

The maximum number of comments one client may post within
``CAST_COMMENTS_POST_RATE_WINDOW`` seconds, over both comment post views.
Defaults to ``20``; ``0`` **disables** the limit. Logged-in users are counted
per user, anonymous visitors per client address. Further posts are answered
with ``429 Too Many Requests`` and a ``Retry-After`` header until earlier posts
leave the window. Previews are not counted. On backends with verified atomic
``add``, each admitted post reserves one cache slot for the window; other backends
use best-effort history counters. Refused posts do not extend reservations.
``Retry-After`` conservatively reports a full window; a slot may become available
sooner.

The client address is determined by Django REST framework: behind a reverse
proxy set ``REST_FRAMEWORK["NUM_PROXIES"]`` to the number of trusted proxies,
otherwise all visitors may share one budget or a client can pick its own
address through ``X-Forwarded-For``. Counters live in the ``default`` cache,
which has to be shared by all worker processes for the limit to hold across
them. Atomic admission uses Django's built-in ``RedisCache``, ``PyMemcacheCache``
and ``PyLibMCCache``; ``LocMemCache`` provides atomic admission within one process
only. Custom subclasses, ``FileBasedCache``, ``DatabaseCache`` and other unverified
backends allow posting with best-effort rate limiting: concurrent requests may
occasionally exceed the budget. ``DummyCache`` stores no counters and cannot
enforce the limit. A WARNING is logged once per process on first fallback use,
explaining that shared Redis/Memcached make admission exact. Neither is a hard
dependency. Cache errors on either path still answer ``429`` with ``Retry-After``
and log a warning, without creating comments; outages never silently disable
throttling. Deploy workers together: atomic slots and fallback histories use
different formats and cannot share a budget. Author edit/delete budgets remain
independent.

.. _cast_comments_post_rate_window:

CAST_COMMENTS_POST_RATE_WINDOW
==============================

The length, in seconds, of the sliding window used by
``CAST_COMMENTS_POST_RATE_LIMIT``. Defaults to ``600`` and must be a positive
integer.

.. _newsletter_settings_reference:

**********
Newsletter
**********

These settings apply to all sites. The sender, the sending mode, the language
and the on/off switch are per-site settings in the Wagtail admin; see
:doc:`/features/newsletter`.

.. _cast_newsletter_mailer:

CAST_NEWSLETTER_MAILER
======================

The email backend used for confirmation mails and newsletters, if it should
differ from the one the rest of the project uses. Defaults to ``None``, the
project's default backend.

* In a project that configures mail with Django 6.1's ``MAILERS`` setting, this
  is the alias of one of the mailers, for example ``"newsletter"``.
* In a project that uses ``EMAIL_BACKEND``, this is the dotted path of an
  email backend, for example ``"anymail.backends.mailgun.EmailBackend"``.

.. _cast_newsletter_task_backend:

CAST_NEWSLETTER_TASK_BACKEND
============================

Name of the ``settings.TASKS`` backend that sends mailings and confirmation
mails. Defaults to ``"default"``. ``python manage.py check`` reports ``cast.E014`` when the name
is not configured.

.. _cast_newsletter_pending_days:

CAST_NEWSLETTER_PENDING_DAYS
============================

Number of days a signup can be confirmed. Defaults to ``7``. Older unconfirmed
signups are rejected and deleted.

.. _cast_newsletter_signup_rate_limit:

CAST_NEWSLETTER_SIGNUP_RATE_LIMIT
=================================

The maximum number of signups one client address may submit within
``CAST_NEWSLETTER_SIGNUP_RATE_WINDOW`` seconds. Defaults to ``5``; ``0``
disables the limit. Further signups are answered with ``429``. The client
address and the cache follow the same rules as
:ref:`CAST_COMMENTS_POST_RATE_LIMIT <cast_comments_post_rate_limit>`: set
``REST_FRAMEWORK["NUM_PROXIES"]`` behind a reverse proxy and use a cache that
all worker processes share. A cache error refuses the signup.

.. _cast_newsletter_signup_rate_window:

CAST_NEWSLETTER_SIGNUP_RATE_WINDOW
==================================

The length, in seconds, of the window used by
``CAST_NEWSLETTER_SIGNUP_RATE_LIMIT``. Defaults to ``3600``.

**********
Pagination
**********

POST_LIST_PAGINATION
====================

The number of posts to show per page on the user facing blog list page.
Defaults to ``5``.

CHOOSER_PAGINATION
==================

The number of items (audio, video or image) to show per page in the wagtail
admin chooser. Defaults to ``10``.

MENU_ITEM_PAGINATION
====================

The number of items (audio, video, or image) to show per page in the
wagtail admin menu. Defaults to ``20``.

******
Images
******

DELETE_WAGTAIL_IMAGES
=====================

Whether or not to delete the original image when a Wagtail image
model is removed. Defaults to ``True``. This is useful if you are
using an object store like S3 to store your images and want to avoid
having your production images deleted when you try out stuff in your
development environment.

.. _cast_image_formats:

CAST_IMAGE_FORMATS
==================
For which image formats to generate thumbnails / srcset / source renditions. Defaults to
``["jpeg", "avif"]``.

Originals in other formats that Wagtail accepts, such as GIF or HEIC, are only shown as
renditions in these formats. An animated GIF appears as a still image.

WAGTAILIMAGES_EXTENSIONS
========================

The extensions of images that editors may upload. If a site does not set this setting of
Wagtail, django-cast sets it to Wagtail's default with ``"heic"`` and ``"heif"`` added
(:ref:`heic_photos`).

.. _cast_rendition_task_backend:

CAST_RENDITION_TASK_BACKEND
===========================

Name of the ``settings.TASKS`` backend that creates the renditions of the images
of a published post (:ref:`published_images`), of a draft (:ref:`draft_images`) and of
an image whose file was replaced in the Wagtail admin (:ref:`replaced_images`). Defaults to
``"default"``. On an immediate backend, publishing the post, opening the preview of a
draft or saving the image waits for the renditions. A site that already runs a
``db_worker`` can reuse it, for example with
``CAST_RENDITION_TASK_BACKEND = "cast_transcripts"``. ``python manage.py check``
reports ``cast.E015`` when the name is not configured.

.. _image_slot_dimensions:

CAST_REGULAR_IMAGE_SLOT_DIMENSIONS
===================================

The dimensions of the image slots used for regular (non-gallery) images
in blog posts. Each entry is a ``(width, height)`` tuple. Defaults to
``[(1110, 740)]``.

.. code-block:: python

    CAST_REGULAR_IMAGE_SLOT_DIMENSIONS = [(1110, 740)]

CAST_GALLERY_IMAGE_SLOT_DIMENSIONS
====================================

The dimensions of image slots used for gallery images. The first entry
is the modal (full-size) slot, and the second is the thumbnail slot.
Defaults to ``[(1110, 740), (120, 80)]``.

.. code-block:: python

    CAST_GALLERY_IMAGE_SLOT_DIMENSIONS = [(1110, 740), (120, 80)]

CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB
=======================================

Whether gallery thumbnail renditions should normalize embedded ICC profiles to
compact sRGB profiles. Defaults to ``True``. Only the thumbnail slot (the
second entry in ``CAST_GALLERY_IMAGE_SLOT_DIMENSIONS``) is affected;
modal/full-size gallery renditions and regular image renditions preserve their
existing color handling.

.. code-block:: python

    CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB = True

Changing this setting changes the generated Wagtail rendition filter specs. Run
``sync_renditions`` once after deployment to create the new renditions and
remove the matching previous/next thumbnail color-profile rendition
records/files safely. Until that synchronization completes, gallery rendering
uses an existing counterpart rendition so thumbnails remain visible.

CAST_GALLERY_TOKEN_MAX_AGE
==========================

Lifetime, in seconds, of the signed gallery token that rendered galleries pass
to the gallery modal view. Defaults to ``86400`` (one day). Older tokens are
rejected (the modal request returns ``400``), so a page left open longer than
this must be reloaded before the modal opens again. Raise it if rendered pages
are cached for longer than a day.

SVG uploads
===========

Wagtail image uploads in SVG format are always rejected with a validation
error, even if ``WAGTAILIMAGES_EXTENSIONS`` includes ``svg``: SVG is active
content and would be stored unsanitized at a media URL.

****************
Post Body Blocks
****************

CAST_POST_BODY_BLOCKS
=====================

Custom Wagtail ``Post.body`` blocks to append to the built-in block list.
Defaults to unset/``None``, which means only the built-in blocks are available.
The setting must be a dict with optional ``"overview"`` and ``"detail"`` keys;
each value is a list or tuple of dotted no-argument factory paths. Each factory
must return ``(name, block)`` where ``name`` is a new, non-empty block name and
``block`` is a ``wagtail.blocks.Block`` instance; names must not duplicate each
other or the built-in block names.

.. code-block:: python

    CAST_POST_BODY_BLOCKS = {
        "overview": ["myapp.blocks.teaser_block"],
        "detail": ["myapp.blocks.callout_block"],
    }

CAST_CODE_BLOCK_MAX_SOURCE_LENGTH
=================================

Maximum number of characters in a ``code`` block's source. Defaults to
``32768``. Longer sources are rejected when saving in Wagtail or through the
editor API (``too_long``). Sources stored before the limit existed still
render, escaped as plain text without syntax highlighting.

CAST_CODE_BLOCK_LANGUAGES
=========================

Pygments lexer aliases that ``code`` blocks may highlight. Defaults to a
curated list of common languages (for example ``python``, ``javascript``,
``bash``, ``html``, ``css``, ``json``, ``yaml``, ``sql``, ``rust``, ``go``).
Any other language renders as plain text. Highlighted HTML is cached by content
hash in the default Django cache and pre-rendered when a block is saved in
Wagtail, so public page and feed renders rarely run Pygments.

.. code-block:: python

    CAST_CODE_BLOCK_LANGUAGES = ["python", "elixir", "text"]

Configured blocks are also available to the editor API for their configured
section. Editor API clients send custom block values in the block's
author-facing JSON shape; they do not send Wagtail's internal ``ListBlock``
item wrappers. Custom blocks that reference images, pages, snippets, or media
are responsible for their own validation and permission semantics.

**********
Images API
**********

.. _cast_public_images_api:

CAST_PUBLIC_IMAGES_API
======================

Defaults to ``False``. The Wagtail images API at ``<cast>/api/wagtail/images/``
then only answers active staff users, because it lists original uploads
(including images only used by drafts) with download URLs to the unprocessed
originals. Set it to ``True`` to let anonymous callers list and fetch images
again, as in releases before 0.2.67. Either way, images in view-restricted
collections are only listed for callers who pass the collection's restriction.

.. code-block:: python

    CAST_PUBLIC_IMAGES_API = True

*************
Transcription
*************

CAST_VOXHELM_API_BASE
=====================

Base URL for the Voxhelm service used by ``generate_transcripts`` and the
Wagtail admin transcript workflow. The value may point at either the service
root (for example ``https://voxhelm.example.com``) or the ``/v1`` API prefix.

This is **deployment configuration only**: set it as a Django setting or an
environment variable. It is not editable in Wagtail admin (a site-level base
URL let holders of the delegable settings permission aim server-side requests
at arbitrary internal hosts). The value must be an absolute ``http://`` or
``https://`` URL with a host and must not contain user info, a query string or
a fragment; ``python manage.py check`` reports ``cast.E012`` for an invalid
value and the Voxhelm client refuses to use it.

Between the Django-settings and environment levels the base URL and
``CAST_VOXHELM_API_KEY`` still resolve as a pair: a nonempty Django credential
selects the Django pair, otherwise the environment pair is used, and an
incomplete pair disables generation rather than inheriting a credential. A
token stored in ``Settings -> Voxhelm settings`` overrides only the key.

CAST_VOXHELM_API_KEY
====================

Bearer token used for Voxhelm job submission, polling, and artifact download.
This can be set as either a Django setting or an environment variable, or per
site through the Wagtail admin ``Settings -> Voxhelm settings`` screen. A site
token overrides the deployment key and is sent to the deployment
``CAST_VOXHELM_API_BASE``; tick "Remove stored API token" there to fall back
to the deployment key.

CAST_VOXHELM_MODEL
==================

Optional Voxhelm batch model value for transcript generation. Defaults to
``"auto"``. This can also be managed per site in Wagtail admin.

CAST_VOXHELM_LANGUAGE
=====================

Optional language hint passed through to Voxhelm batch jobs. By default no
language hint is sent. This can also be managed per site in Wagtail admin.

CAST_VOXHELM_DIARIZATION_ENABLED
================================

Whether to request generic speaker diarization for Voxhelm transcript jobs.
Defaults to ``False``. When enabled, django-cast sends
``{"diarization": {"enabled": True}}`` in the top-level Voxhelm job payload;
when disabled or unset, the field is omitted and existing transcription behavior
is unchanged.

This can be set as a Django setting or environment variable. Common boolean
strings such as ``1``, ``true``, ``yes``, and ``on`` enable diarization;
``0``, ``false``, ``no``, and ``off`` disable it. The Wagtail admin
``Settings -> Voxhelm settings`` screen also exposes a site-level value with
three states: "Not set here" (the stored value is empty and the
Django/environment configuration applies), "Enabled for this site", or
"Disabled for this site". Only the two explicit choices override the
Django/environment value; an explicit site-level disabled value overrides a
global enabled value. The field's help text shows the value it currently
resolves to and where it comes from (this site setting, the Django setting,
the environment variable, or the built-in default), and the editor API
transcript status (``GET /api/editor/episodes/{id}/transcript/``) reports the
same ``source``. If diarization is unexpectedly off while the environment says
``true``, check for an explicit "Disabled for this site" value there.

The Voxhelm deployment must have its diarization backend configured before this
setting is enabled. Diarization can make full-episode transcription slower, so
production sites should use the queued transcript worker flow rather than
expecting a web request to wait for completion.

Individual audio objects can override this generation default with their
``transcript_diarization_mode`` field. ``inherit`` uses the setting documented
here, ``enabled`` requests diarization even when this setting is false, and
``disabled`` omits both the diarization payload and speaker-count hint for that
audio. The audio-level disabled mode also hides stored speaker labels from
public transcript output without rewriting the stored transcript files.

CAST_VOXHELM_KNOWN_SPEAKER_ENABLED
==================================

Whether to send approved contributor voice references to Voxhelm as
known-speaker reference material for diarized transcript jobs. Defaults to
``False``. When enabled, a diarized job for an episode also sends the approved
voice references of that episode's expected contributors (source ranges into
existing audio, or uploaded clips only when protected storage provides an
absolute temporary URL), never public profile URLs. Hidden contributors are
excluded unless a reference explicitly opts in.

This can be set as a Django setting or environment variable, using the same
boolean strings as ``CAST_VOXHELM_DIARIZATION_ENABLED``. The Wagtail admin
``Settings -> Voxhelm settings`` screen also exposes the same three-state
site-level value as diarization, with the same effective-value help text.

Known-speaker recognition requires diarization for the job and applies to
episode-level generation. A job that sends voice references omits the
speaker-count hint: a fixed count made pyannote merge two similar voices, such
as a guest and a host, into one label. Diarized jobs without voice references
still send the episode's contributor count. Voxhelm-returned results are stored as private,
reviewable per-segment suggestions and are not shown publicly until an editor
reviews and approves them.

CAST_VOXHELM_SITE_SETTINGS
==========================

Whether the Wagtail admin has the ``Settings -> Voxhelm settings`` screen. Defaults to
``True``. Set this Django setting to ``False`` if editors must not see or change the
configuration, for example on sites that you host for customers. The screen and its
address are gone then, values that were stored there no longer count, and the
API key, model, language and speaker settings come only from Django settings or environment
variables. A missing configuration is described in the log instead of the admin.

.. _cast_voxhelm_upload_audio:

CAST_VOXHELM_UPLOAD_AUDIO
=========================

Whether Voxhelm gets the audio file itself instead of its URL. Defaults to
``False``. Turn it on if Voxhelm cannot fetch your audio: it downloads only from
the hosts on its list, and a site may protect the audio of drafts.

The transcript worker then uploads the file in small pieces from the media storage
(``POST /v1/uploads``) and submits the job for this upload. The whole file is never
in memory, also with django-storages' S3 storage. The request in the Wagtail admin
or the editor API only queues this work, so problems with the upload show up as a
failed generation. With an immediate ``cast_transcripts`` backend the request waits for
all of it. The worker does nothing else during the upload.

A retry after a failure or an interruption does not transcribe twice. django-cast
remembers the upload and asks for its job again. It uploads the file again only when
the file has changed or Voxhelm no longer has the upload.

Voxhelm accepts voice samples only as URLs. In this mode django-cast sends none, even if
``CAST_VOXHELM_KNOWN_SPEAKER_ENABLED`` is on. The voices are still told apart, with the
number of contributors as a hint, and editors name them by hand.

This and the next two settings are **deployment configuration only**: set them as Django
settings or environment variables, for the web process and the worker alike. They
cannot be changed in the Wagtail admin. Turn the setting on only when all processes run a release
that knows it: an earlier worker marks a transcript that waits for its upload as failed.

CAST_VOXHELM_UPLOAD_MAX_BYTES
=============================

Largest audio file in bytes that is uploaded with ``CAST_VOXHELM_UPLOAD_AUDIO``. A
larger one fails before the upload with a message that names both sizes. Defaults to
``17179869184`` (16 GiB), the default limit of Voxhelm. Set it to the value of
``VOXHELM_BATCH_MAX_STAGED_UPLOAD_BYTES`` if your Voxhelm has another one, or lower
to limit the site.

CAST_VOXHELM_PRIORITY
=====================

Priority of the transcription jobs in Voxhelm's queue: ``low``, ``normal`` or
``high``. Defaults to ``normal``. It applies with and without uploads.

CAST_VOXHELM_POLL_INTERVAL
==========================

Polling interval in seconds for ``generate_transcripts`` while waiting for a
Voxhelm batch job to finish. Defaults to ``2.0`` seconds.

Polling, job and request durations (including direct ``VoxhelmClient`` arguments)
must be finite numbers greater than zero and at most 86400 seconds. Fractional
seconds are supported; booleans and invalid durations raise a configuration error
before any network work. Existing consumers using zero to busy-poll must select
a positive interval.

CAST_VOXHELM_POLL_TIMEOUT
=========================

Maximum time in seconds to wait for a Voxhelm batch job before the command
fails. Defaults to ``900.0`` seconds.

One monotonic deadline covers each polling exchange, including DNS, headers and
response reads. Late terminal results are refused and sleeps use only the
remaining budget. At most four polling exchanges may remain in flight per
process; a stalled exchange retains its slot until it exits. Capacity exhaustion
is retried within the remaining job budget. Timed-out read-only exchanges may finish
in the background but cannot publish results.

A status poll that cannot reach Voxhelm or loses the connection before the
answer (refused, reset or timed-out connections, an empty, cut-off or
unreadable JSON response) is logged as a warning on ``cast.voxhelm.client`` and repeated
after ``CAST_VOXHELM_POLL_INTERVAL`` until this deadline, so a short outage
such as a proxy restart does not abort the wait. HTTP error statuses are not
repeated. Job submission is never repeated, because a lost answer to it can
still have created the job. If waiting fails after submission, the error names
the Voxhelm job so its result can be completed without submitting the audio
again.

CAST_VOXHELM_REQUEST_TIMEOUT
============================

Per-request HTTP timeout in seconds for Voxhelm API calls and artifact
downloads. Defaults to ``30.0`` seconds. Uploads of audio files wait at least 300
seconds for each step, because Voxhelm first stores the file. This is separate from
``CAST_VOXHELM_POLL_TIMEOUT``, which controls the overall job wait deadline.

CAST_VOXHELM_STALE_AFTER
========================

Age in seconds after which a queued or running Wagtail-admin transcript
generation counts as interrupted. Running generations are measured from when
the completion task started, queued ones from their last update. Defaults to
``CAST_VOXHELM_POLL_TIMEOUT`` plus 15 minutes.

A worker restart (deploy, backup, restore, or a ``SIGKILL`` after the stop
timeout) can end the completion task before it records a result. Once a
generation is older than this threshold, the admin shows "Transcript generation
was interrupted" and the Generate control is enabled again. Generating again
resumes completing the interrupted Voxhelm job instead of submitting a new one,
so a job Voxhelm already finished is picked up without transcribing the audio a
second time. If that job failed on the Voxhelm side, the generation is marked
failed and the next Generate submits a fresh job. Keep the value above the
poll timeout so a task that is still waiting on Voxhelm is not treated as
interrupted.

Wagtail Admin Configuration
===========================

django-cast also exposes a site-scoped ``Voxhelm settings`` model in Wagtail
admin for the API token, optional model/language preferences, and optional
diarization override (the API base URL is deployment-only, see
``CAST_VOXHELM_API_BASE``). These values take precedence over Django
settings and environment variables for Wagtail-admin-triggered transcript
generation on that site; the diarization and known-speaker fields can also be
left at "Not set here" to inherit the Django/environment value. If another
administrator changes the site's model, language, diarization, or known-speaker
preference while the form is open, reload the settings and reapply your edits.
This also applies when submitting a token replacement or removal.

Wagtail-admin-triggered transcript completion is queued through Django Tasks.
Production sites that need a database-backed transcript worker should install
the optional ``transcript-worker`` extra. That extra requires a
Wagtail/django-tasks combination compatible with ``django-tasks-db`` 0.12;
Wagtail 7.0 LTS uses ``django-tasks`` 0.7 and is not compatible with that
database backend. Keep the global ``default`` backend immediate, and route
``cast_transcripts`` to the database backend:

.. code-block:: bash

    uv pip install "django-cast[transcript-worker]"

.. code-block:: python

    INSTALLED_APPS += ["django_tasks_db"]

    TASKS = {
        "default": {
            "BACKEND": "django_tasks.backends.immediate.ImmediateBackend",
        },
        "cast_transcripts": {
            "BACKEND": "django_tasks_db.DatabaseBackend",
        },
    }

Run a database worker for that backend, using a stable worker id per deployed
site:

.. code-block:: bash

    python manage.py db_worker --backend cast_transcripts --worker-id homepage-transcripts

*********
Templates
*********

CAST_CUSTOM_THEMES
==================

To configure custom themes for the site, use the ``CAST_CUSTOM_THEMES`` setting.
By default, it is set to an empty list ``[]``. Each theme requires two elements:
a name and a display. For instance:

.. code-block:: python

    CAST_CUSTOM_THEMES = [
        # (name, display)
        ("my_theme", "My Theme"),
        ("my_other_theme", "My Other Theme"),
    ]

The display value is the title displayed in the theme selector within the Wagtail
admin panel. The name corresponds to the theme's base directory inside your templates
folder. To create a theme named my_theme, make a directory called ``cast/my_theme``
within your templates folder and place your templates inside.

CAST_FOLLOW_LINKS
=================

Optional mapping of follow links shown in the navbar. Defaults to an empty
mapping ``{}``. Supported keys are ``rss``, ``mastodon``, ``github``,
``bluesky``, ``linkedin``, ``email``, and ``apple_podcasts``.

When a blog context is available, the ``rss`` value is always set to the
blog-specific XML feed URL, overriding any value from settings. A
``feed_detail`` key is also auto-generated, pointing to the human-readable
feed detail page at ``<slug>/feed/``. The navbar RSS icon links to
``feed_detail`` when available, falling back to ``rss``. The settings
``rss`` value is only used as a fallback on pages without a blog context.

If ``email`` is not provided, it falls back to ``Blog.email`` when available.
Unlike ``rss``, a settings-level ``email`` value takes precedence over
``Blog.email``.

The ``apple_podcasts`` key is used on the feed detail page to show a
subscribe link to Apple Podcasts.

.. code-block:: python

    CAST_FOLLOW_LINKS = {
        # "rss" and "feed_detail" are auto-generated when a blog is present
        "apple_podcasts": "https://podcasts.apple.com/podcast/your-podcast/id123",
        "mastodon": "https://example.social/@account",
        "github": "https://github.com/example",
        "bluesky": "https://bsky.app/profile/example.com",
        "linkedin": "https://www.linkedin.com/in/example/",
        "email": "mailto:hello@example.com",
    }

CAST_AUDIO_PLAYER
=================

Audio player implementation used when rendering audio blocks. Defaults to
``"podlove"``. Valid values are ``"podlove"`` for the Podlove Web Player and
``"custom"`` for django-cast's dependency-free custom web-component player.
When ``"custom"`` is selected, themes should load the custom player asset and
use the ``use_custom_audio_player`` context flag; Podlove theme overrides are
only used by the Podlove player.

.. _cast_audio_player_compact_on_phones:

CAST_AUDIO_PLAYER_COMPACT_ON_PHONES
===================================

Whether the custom player uses a tighter bar on screens up to ``30em`` wide.
Defaults to ``False``. The bar then fits from 320 pixels on, also for episodes
longer than an hour, whose times need more room, and leaves out the button that
explains the keyboard shortcuts. It is off by default because it changes how
existing sites look. A theme with its own player, or a page that creates a
``<cast-audio-player>`` element itself, can set the attribute
``data-compact-on-phones`` on the element.

CAST_PODLOVE_PLAYER_THEMES
==========================

Optional overrides for the Podlove Web Player theme config returned by
``/api/audios/player_config/``. Defaults to an empty mapping ``{}``. The
setting is a mapping keyed by template base directory name (or ``default``).
Each entry can define a shared ``tokens``/``fonts`` override or per-scheme
overrides under ``light`` and ``dark``. The template-specific entry takes
precedence over ``default``. A missing or empty scheme override falls back
to the light override if one is available. Each generated player config owns
its nested font values, so callers can customize them independently.

Theme and scheme entries, as well as any ``tokens`` and ``fonts`` sections,
must be mappings. Run ``python manage.py check --tag cast`` to locate invalid
entries. The player treats a malformed scheme like a missing one, uses
built-in defaults for a malformed theme, and ignores an invalid section
while still applying any valid section in that override.

.. code-block:: python

    CAST_PODLOVE_PLAYER_THEMES = {
        "bootstrap5": {
            "light": {
                "tokens": {
                    "brand": "#d97706",
                },
            },
            "dark": {
                "tokens": {
                    "brand": "#fbbf24",
                },
            },
        },
        "default": {
            "tokens": {
                "brand": "#ff0000",
            },
        },
    }

CAST_ENABLE_DEV_TOOLS
=====================

Whether to enable dev-only cast views. Defaults to ``False``.

When enabled, these routes are accessible:

- ``/cast/styleguide/``
- ``/cast/components/``
- ``/cast/theme-compare/``
- ``/cast/dev-health/``

When disabled, these routes return ``404``. ``/cast/styleguide/`` creates seed
pages and media on every visit, so even when enabled it requires a logged-in,
active staff user (anonymous visitors are redirected to the Wagtail login,
other users get ``403``).

CAST_ENABLE_STYLEGUIDE
======================

Deprecated alias for ``CAST_ENABLE_DEV_TOOLS``.

Precedence:

- If only ``CAST_ENABLE_STYLEGUIDE`` is set: use its value and emit ``DeprecationWarning``.
- If only ``CAST_ENABLE_DEV_TOOLS`` is set: use its value.
- If both are set: ``CAST_ENABLE_DEV_TOOLS`` wins and a ``DeprecationWarning`` is emitted.
- If neither is set: default ``False``.

.. note::

   To fully silence the deprecation warning, remove
   ``CAST_ENABLE_STYLEGUIDE`` from settings instead of setting it to ``False``.

CAST_STYLEGUIDE_GENERATE_RENDITIONS
===================================

Whether the styleguide should generate missing image renditions while building
styleguide galleries. Defaults to ``False``.

CAST_STYLEGUIDE_BODY_GALLERY_LIMIT
==================================

Maximum number of generated gallery blocks inserted into styleguide body
content. Defaults to ``1``.

CAST_STYLEGUIDE_TRANSCRIPT_EXCERPT_SEGMENTS
===========================================

Maximum number of transcript segments shown in the styleguide audio preview.
Defaults to ``2``.


********
Storages
********

Configure Storages
==================

If you store your media files on S3, you can configure the storages like this:

.. code-block:: python

    STORAGES = {
      "default": {"BACKEND": "config.settings.local.CustomS3Boto3Storage"},
      "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
      "production": {"BACKEND": "config.settings.local.CustomS3Boto3Storage"},
      "cast_private_media": {
          "BACKEND": "django.core.files.storage.FileSystemStorage",
          "OPTIONS": {
              "location": ROOT_DIR.path("private").path("media"),
              "base_url": None,
          },
      },
      "cast_public_transcripts": {
          "BACKEND": "config.settings.local.CustomS3Boto3Storage",
      },
    }

``production`` is the storage that the media management commands such as
``media_stale``, ``media_sizes`` and ``media_replace`` work on. An optional
``backup`` alias pointing to a copy of the media files is only used by
``media_missing --check-backup``. See :doc:`/operations/backup` for backing up
media files.

``cast_public_transcripts`` stores public transcript artifacts
(``Transcript.podlove``, ``Transcript.vtt``, and ``Transcript.dote``). These
files are publishable output used by public transcript pages, feeds, podcast
clients, and the custom audio player. If the alias is omitted, django-cast uses
``cast_private_media`` when that alias is explicitly configured, preserving
sites that already adapted to the temporary private-storage behavior. If both
aliases are omitted, transcript artifacts use Django's default storage, matching
the original public-media behavior.

``cast_private_media`` stores private django-cast artifacts outside public
media. If omitted, django-cast falls back to ``CAST_PRIVATE_MEDIA_ROOT`` or a
local ``cast-private-media`` directory next to ``MEDIA_ROOT``.

These fallbacks apply only to omitted aliases. If ``cast_public_transcripts``,
``cast_private_media`` or ``cast_voice_references`` is configured but its
backend cannot be imported or initialized, the error propagates instead of
selecting another storage. Correct
the backend configuration before retrying; files must not silently move to a
different storage policy.

Uploaded contributor voice-reference clips, the private
``Transcript.speakers`` known-speaker sidecar and the private
``Transcript.corrections`` glossary sidecar use ``STORAGES["cast_voice_references"]``
when configured. If that dedicated alias is omitted, they fall back to
``cast_private_media`` or the same non-public local private-media fallback.

CAST_PRIVATE_MEDIA_ROOT
=======================

Filesystem root used by the fallback private media storage when the
``cast_private_media`` storage alias is not configured. Defaults to an empty
string ``""``; with that default, django-cast uses a local
``cast-private-media`` directory next to ``MEDIA_ROOT``.

.. _cast_audio_upload_single_file:

CAST_AUDIO_UPLOAD_SINGLE_FILE
=============================

Whether editors upload new audio with one file field that recognizes the format
from the file name extension (``mp3``, ``m4a``, ``oga``, ``ogg`` or ``opus``). Defaults to ``False``, which
shows one field per format. With ``True``, the window to choose audio and the page
**Add audio** ask for a title and a file; a file is required then. Subtitle,
transcript option, tags and chapter marks are folded away under **More details**.
The page of an existing audio keeps one field per format, to add further formats.

Set :ref:`CAST_FEED_ALL_EPISODES <cast_feed_all_episodes>` as well, so that episodes
in different formats share a feed.

.. code-block:: python

    CAST_AUDIO_UPLOAD_SINGLE_FILE = True

.. _cast_post_photos:

CAST_POST_PHOTOS
================

Whether the CMS has the page *Post photos* and the button *Add several photos* in galleries
(:ref:`post_photos`). Defaults to ``True``. With ``False`` neither is shown, and the addresses of the page answer 404.

.. code-block:: python

    CAST_POST_PHOTOS = False

CAST_AUDIO_UPLOAD_MAX_BYTES
===========================

Maximum accepted size, in bytes, for each uploaded audio file before
django-cast validates the file container or runs ffprobe. Defaults to
``536870912`` (512 MiB).


CAST_VIDEO_UPLOAD_MAX_BYTES
===========================

Maximum accepted size, in bytes, for each uploaded video file before
django-cast validates the file container or runs ffmpeg/ffprobe. Defaults to
``2147483648`` (2 GiB).


CAST_TRANSCRIPT_UPLOAD_MAX_BYTES
================================

Maximum accepted size, in bytes, for each uploaded Podlove JSON, DOTe JSON,
or WebVTT transcript before parsing. Defaults to ``10485760`` (10 MiB). The
limit is enforced from the uploaded content rather than a client-reported
size. Podlove and DOTe JSON uploads are also refused above the fixed 10 MiB
limit of the stored-artifact reader, even when this setting is higher.


.. _cast_media_upload_lock_dir:

CAST_MEDIA_UPLOAD_LOCK_DIR
==========================

A private directory path (string, default ``""``) for per-user audio/video
locks across the editor API, legacy video endpoint and Wagtail admin. On a
single host, give every worker the same path on a filesystem supporting
exclusive file locks. Django Cast creates the directory on first use. Keep
it outside served files and do not remove lock files while workers run.
An open file holds the lock only during processing. Closing it on success,
failure or worker exit allows immediate retries. An empty path selects
the default cache lease below.


.. _cast_editor_media_upload_lock_seconds:

CAST_EDITOR_MEDIA_UPLOAD_LOCK_SECONDS
=====================================

Time-to-live, in seconds, for the shared editor API, legacy
``/api/upload_video/``, and Wagtail admin per-user audio/video upload lock.
Ignored when ``CAST_MEDIA_UPLOAD_LOCK_DIR`` is set.
Defaults to ``7200`` (2 hours). The lock is stored in Django's default cache
and remains until expiry because Django has no portable atomic owner-checked release.
Django's built-in Redis/Memcached backends provide atomic admission across
workers; ``LocMemCache`` only coordinates within one process. Other backends use
best-effort ``get``/``set`` admission and log a WARNING once per process on first
upload. Concurrent uploads can overlap with these backends; ``DummyCache`` cannot
enforce the lease at all. Redis/Memcached are optional. Cache errors are logged
and propagated, refusing the upload rather than silently bypassing admission.

Upload leases intentionally remain after completion or failure. With the default
``CAST_EDITOR_MEDIA_UPLOAD_LOCK_SECONDS = 7200``, the same user must wait up to
two hours before another audio/video upload, including a retry. Choose a shorter
finite lease if that admission interval is unsuitable; an operation exceeding
the lease can overlap a later upload. Use a shared cache across workers.


CAST_EDITOR_MEDIA_PROBE_SECONDS
===============================

Cumulative synchronous ffprobe/ffmpeg budget, in seconds, for one editor API or
legacy ``/api/upload_video/`` audio/video upload after the file has been
received. Defaults to ``10``.
Required audio duration probing failures are returned as ``probe_timeout`` or
``probe_failed``; optional audio chapter extraction and video poster generation
degrade without failing the upload.


CAST_MEDIA_PROBE_SECONDS
========================

Cumulative synchronous ffprobe/ffmpeg budget, in seconds, for one Wagtail
admin audio or video upload. Defaults to ``30``. Integer and floating-point
values are accepted. Required audio duration probing fails the upload when the
budget is exhausted; optional derivation work degrades without failing it.


.. _cast_video_converter:

CAST_VIDEO_CONVERTER
====================

The dotted path of the class that converts uploaded videos in the background
(:ref:`video_conversion`). ``"cast.video_conversion.FFmpegConverter"`` does it with ffmpeg on the
machine of the task worker. Defaults to ``""``: videos stay as they are uploaded.

CAST_VIDEO_TASK_BACKEND
=======================

Name of the ``settings.TASKS`` backend that converts videos. Defaults to ``"default"``. Use a database
backend with a ``db_worker``, because on an immediate backend the upload waits for the conversion.

CAST_VIDEO_LONG_EDGE
====================

The longer edge of a converted video in pixels, from 320 to 8192. Defaults to ``1920``, which is Full HD in
both orientations. A smaller video keeps its size. After a change, ``convert_videos`` converts
the videos again.

CAST_VIDEO_MAX_FPS
==================

The frames per second that a converted video has at most, from 1 to 120. Defaults to ``30``.

CAST_VIDEO_TIME_LIMIT
=====================

The seconds that a conversion may take at most. Defaults to ``14400`` (4 hours). The ffmpeg converter also stops after 20
times the length of the video, but not before ten minutes.

CAST_VIDEO_ORIGINAL_ACCESS
==========================

What visitors get while there is no converted version: ``"public"`` (default) gives them the uploaded file, ``"editors"``
only the poster. With ``"editors"`` the file is not protected, only its address is not named
(:ref:`video_conversion`).

CAST_EDITOR_SCOPES
==================

Mapping from editor API permission buckets to OAuth/IndieAuth scope strings.
Defaults to one write bucket accepting ``"write"``, ``"create"``, or
``"update"``, one publish bucket accepting ``"publish"``, and one delete bucket
accepting ``"delete"``. django-cast does
not split create and update internally, so the standard IndieAuth ``create`` and
``update`` scopes both satisfy the write requirement; ``media`` and other
issuer-specific aliases are intentionally not bundled and can be mapped here by
the site.

.. code-block:: python

    CAST_EDITOR_SCOPES = {
        "write": {"write", "create", "update", "posts:write"},
        "publish": {"publish", "posts:publish"},
        "delete": {"delete", "media:delete"},
    }

A token can also be limited to drafts (:ref:`editor_api_drafts_only`).

Overrides replace the complete mapping. Sites that set ``CAST_EDITOR_SCOPES``
must add a ``delete`` bucket before using scoped tokens with legacy audio/video
deletion. A missing bucket fails closed with ``403 Forbidden``.

******************
Faceted Navigation
******************

CAST_FILTERSET_FACETS
=====================

Controls which ``PostFilterset`` fields are active for blog list filtering.
Default:

.. code-block:: python

    CAST_FILTERSET_FACETS = [
        "search", "date", "date_facets", "category_facets", "tag_facets", "o"
    ]

Supported values:

- ``search``: full-text search
- ``date``: date range filter (``date_after`` / ``date_before``)
- ``date_facets``: month facet (``YYYY-MM``)
- ``category_facets``: category slug facet
- ``tag_facets``: tag slug facet
- ``o``: ordering (``visible_date`` / ``-visible_date``)

Example removing tag facets:

.. code-block:: python

    CAST_FILTERSET_FACETS = [
        "search", "date", "date_facets", "category_facets", "o"
    ]

``/api/facet_counts/<blog_id>/`` returns an empty list for a facet that is left
out.

Modal workflow behavior
~~~~~~~~~~~~~~~~~~~~~~~

``/api/facet_counts/<blog_id>/?mode=modal`` only emits modal groups for
facet names that are both:

- configured in ``CAST_FILTERSET_FACETS``
- one of ``date_facets``, ``tag_facets``, ``category_facets``

Practical recommendations:

- Keep ``search`` enabled so modal counts can track the current query text.
- Keep ``o`` enabled if your UI exposes ordering controls.
- ``date`` (range filter) affects the blog list page, but the
  ``?mode=modal`` facet API does not currently apply date-range
  constraints when computing its counts.


*****
Feeds
*****

CAST_FEED_ITUNES_SUMMARY
========================

Whether podcast feeds emit ``<itunes:summary>`` for the podcast and each
episode. Defaults to ``True``. The element repeats the ``<description>``
content, so it can make up a large share of a feed with long show notes.
Apple Podcasts reads ``<description>``; set this to ``False`` to shrink the
feed when your clients do not need the duplicate.

.. code-block:: python

    CAST_FEED_ITUNES_SUMMARY = False

.. _cast_feed_all_episodes:

CAST_FEED_ALL_EPISODES
======================

Whether every podcast feed lists all episodes that have an audio file. Defaults
to ``False``: the feed of a format leaves out episodes without a file in that
format, so a podcast that starts with MP3 and goes on with M4A has no complete
feed.

With ``True``, an episode without a file in the format of the feed is listed with
the one it has, in the order MP3, M4A, OGA, Opus, with its real type and size.
Addresses and GUIDs stay the same, and so does every entry that a feed already
has; the feeds only gain the missing episodes. Apple Podcasts accepts MP3 and M4A
in one feed. The MP3 feed, ``<slug>/feed/podcast/mp3/rss.xml``, is the one to
submit to podcast directories.

Turning the setting off again removes those episodes from the feeds.

.. code-block:: python

    CAST_FEED_ALL_EPISODES = True

CAST_FEED_BODY_ONLY
===================

Whether the entries of all feeds contain only the text of the post. Defaults to
``False``: the theme's ``post_body.html`` renders them, and in most themes title, a
note about comments, date and author come before the text, although podcast apps
and feed readers show these themselves. With ``True``, ``cast/feed_body.html`` renders
the blocks of the post for every theme; a project can override that template.

.. code-block:: python

    CAST_FEED_BODY_ONLY = True

CAST_FEED_EXPLICIT_TRUE_FALSE
=============================

Whether podcast feeds write ``itunes:explicit`` as ``true`` or ``false``, the values
that Apple's documentation names. Defaults to ``False``, which writes the older
``yes``, ``no`` and ``clean``. With ``True``, "yes" becomes ``true``, "no" and "clean"
become ``false``.

.. code-block:: python

    CAST_FEED_EXPLICIT_TRUE_FALSE = True

CAST_BLOG_FEED_ITEM_LIMIT
=========================

Maximum number of entries in the blog RSS and Atom feeds. Defaults to ``None``,
which includes every live, public post. Set a positive integer to keep only the
newest posts; the ``cast.E011`` system check rejects other values. Podcast
feeds are not affected and always include every episode.

.. code-block:: python

    CAST_BLOG_FEED_ITEM_LIMIT = 50

*************
Media cleanup
*************

CAST_MEDIA_STALE_MIN_AGE_DAYS
=============================

Minimum storage-file age in days for ``media_stale`` candidates. Defaults to
``7``. Must be a non-negative integer (``0`` removes the age delay).
The newest available creation/modification timestamp must be at least
this old; files with unknown ages are skipped. See
:doc:`management-commands` for the dry run and deletion behavior.


.. _cdn_configuration:

*********************************
Using a CDN (AWS S3 + Cloudfront)
*********************************

When using a CDN, s3 with cloudfront for example, there are some settings
to put in your production config which are not really obvious:

.. code-block:: python

   AWS_AUTO_CREATE_BUCKET = True
   AWS_S3_REGION_NAME = 'eu-central-1'  # if your region differs from default
   AWS_S3_SIGNATURE_VERSION = 's3v4'
   AWS_S3_FILE_OVERWRITE = True
   AWS_S3_CUSTOM_DOMAIN = env('CLOUDFRONT_DOMAIN')

Took me some time to figure out these settings. Those are additional settings,
assumed you already used the django-cookiecutter template.

While a page waits for the storage, its worker process does nothing else. By default botocore
waits 60 seconds for a connection and 60 seconds for an answer, and tries again. Give up earlier:

.. code-block:: python

   from botocore.config import Config

   AWS_S3_CLIENT_CONFIG = Config(
       connect_timeout=2,
       read_timeout=10,
       retries={"total_max_attempts": 2, "mode": "standard"},
       signature_version=AWS_S3_SIGNATURE_VERSION,
   )

``AWS_S3_CLIENT_CONFIG`` takes the place of ``AWS_S3_SIGNATURE_VERSION``, ``AWS_S3_ADDRESSING_STYLE`` and
``AWS_S3_PROXIES``, so repeat in it what you had set there.

Transcript completion handoff
=============================

Completion tasks are queued only after the requesting database transaction
commits, using its database alias. A rolled-back request queues no completion.
A queue failure after commit leaves a failed, retryable attempt. Deferred
callback failures are logged without failing an already-committed request or
preventing later commit hooks; outside a transaction enqueue failures propagate
immediately. Each queue or
retry gets an immutable attempt ID, even when resuming the same remote job.
Workers condition state changes and artifact publication on that identity; old
workers cannot overwrite a replacement attempt after downloading artifacts.

Apply migration 0087 and update producers and completion workers together.
Queued tasks from older package versions without an attempt ID are ignored;
allow their generation to become stale and retry it through the normal UI.
Package adoption requires no new settings.
