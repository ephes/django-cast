.. _comments:

********
Comments
********

Django Cast provides a full commenting system built on top of
`django-contrib-comments <https://django-contrib-comments.readthedocs.io/>`_.
Comments can be enabled or disabled at three levels:

App level
    The global :ref:`CAST_COMMENTS_ENABLED <cast_comments_enabled>` setting
    (defaults to ``False``).

Blog level
    Each ``Blog`` model has a ``comments_enabled`` field (defaults to ``True``).

Post level
    Each ``Post`` model also has a ``comments_enabled`` field (defaults to
    ``True``).

A comment form is only rendered when **all three levels** evaluate to enabled.

Both regular and AJAX comment submissions, including comment previews and
replies, check these flags again on the server. For Wagtail page targets, the
page must also be live and the current request must satisfy all direct and
inherited login, password, or group restrictions; otherwise submission returns
HTTP 403 before preview or creation. A previously issued signed
comment form does not preserve access after a page is unpublished or its view
restrictions change. Authorized visitors can still comment on restricted live
pages when comments are enabled. Non-page targets retain the generic
``django-contrib-comments`` behavior and their comment-enabled checks.

The comment permalink route (``comments-url-redirect``, ``cr/<content type>/<pk>/``,
used by ``Comment.get_absolute_url()``) only redirects to Wagtail pages that the
requester can view: live pages that pass their view restrictions, or pages the
logged-in user may edit. Every other target, including non-page objects such as
users, returns 404. Permalinks to comments on pages that were later unpublished
or restricted return 404 for visitors who can no longer view the page.

The comment flag route (``comments-flag``, ``flag/<comment id>/``) still requires
a login, but it only shows and flags comments that the requester can already
see: public, not removed, on a target the requester may view. Hidden, removed,
draft-page and view-restricted comments return 404 for both GET and POST.
The confirmation page uses the same comment that passed the visibility check.
On POST, databases with row-level locking serialize that check and flag creation
with changes to the comment. Users with the ``django_comments.can_moderate``
permission can flag any comment on the site.

.. _comments_configuration:

Configuration
=============

To enable the built-in comments integration, set:

.. code-block:: python

   COMMENTS_APP = "cast.comments"

.. _comments_settings:

Settings
--------

``CAST_COMMENTS_ENABLED``
    Master switch for the entire comment system. Set to ``True`` to enable
    comments. Defaults to ``False``.

``CAST_COMMENTS_POST_RATE_LIMIT`` / ``CAST_COMMENTS_POST_RATE_WINDOW``
    How many comments one client may post per window (defaults: ``20`` per
    ``600`` seconds, ``0`` disables the limit). Further posts get a ``429``
    response. Behind a reverse proxy this needs
    ``REST_FRAMEWORK["NUM_PROXIES"]``; see
    :ref:`CAST_COMMENTS_POST_RATE_LIMIT <cast_comments_post_rate_limit>`.

``CAST_COMMENTS_EXCLUDE_FIELDS``
    Tuple of form field names to hide from the comment form. Useful for
    removing fields like ``email``, ``url``, or ``title``. Defaults to ``()``.
    Also accepts the legacy name ``FLUENT_COMMENTS_EXCLUDE_FIELDS``.

``CAST_COMMENTS_DEFAULT_MODERATOR``
    Dotted Python path to a moderator class. The class must provide ``allow()``
    and ``moderate()`` methods (see :ref:`comments_moderation`). Set to
    ``"none"``, ``"null"``, ``"default"``, or ``""`` to use a built-in
    ``NullModerator`` that allows all comments and never moderates. Defaults to
    ``"cast.moderation.Moderator"`` (the built-in spam filter moderator).
    Also accepts the legacy name ``FLUENT_COMMENTS_DEFAULT_MODERATOR``.

``CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER``
    Opt-in switch for the built-in moderator: while no trained spam filter
    exists, new comments are saved as non-public and wait for staff approval
    instead of being published. Defaults to ``False`` (publish, as before).
    See :ref:`CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER
    <cast_comments_hold_without_spamfilter>`.

``CAST_COMMENTS_ALLOW_AUTHOR_EDITS``
    Opt-in switch that lets an anonymous author edit or delete their own
    comment from the same browser. Defaults to ``False``. See
    :ref:`comments_author_edits` for the behaviour, requirements, and privacy
    implications.

``CAST_COMMENTS_AUTHOR_EDIT_WINDOW``
    Optional hard time window, in seconds, for author edit/delete actions.
    Defaults to ``0`` (no additional hard time cap). Only applies when
    ``CAST_COMMENTS_ALLOW_AUTHOR_EDITS`` is enabled.

``CAST_COMMENTS_FORM_CSS_CLASS``
    CSS class applied to the comment form. Defaults to
    ``"comments-form form-horizontal"``.

``CAST_COMMENTS_LABEL_CSS_CLASS``
    CSS class for form labels (crispy-forms). Defaults to ``"col-sm-2"``.

``CAST_COMMENTS_FIELD_CSS_CLASS``
    CSS class for form field wrappers (crispy-forms). Defaults to
    ``"col-sm-10"``.

``CRISPY_TEMPLATE_PACK``
    The crispy-forms template pack used for rendering form fields and AJAX
    error messages. Not specific to django-cast but affects how comment form
    errors are rendered in AJAX responses. Defaults to ``"bootstrap4"``.

Example configuration:

.. code-block:: python

   COMMENTS_APP = "cast.comments"
   CAST_COMMENTS_ENABLED = True
   CAST_COMMENTS_EXCLUDE_FIELDS = ("email", "url", "title")
   CAST_COMMENTS_DEFAULT_MODERATOR = "cast.moderation.Moderator"

.. _comments_internals:

How ``COMMENTS_APP`` Integration Works
=======================================

Setting ``COMMENTS_APP = "cast.comments"`` tells ``django-contrib-comments``
to use the cast comments package. The package provides two hook functions
in its ``__init__.py``:

``get_model()``
    Returns ``CastComment``, a **proxy model** (``managed = False``) that
    adds a custom manager with ``select_related("user")`` for efficient
    queryset loading. When ``threadedcomments`` is installed, ``CastComment``
    inherits from ``ThreadedComment`` instead of the plain ``Comment`` model.

``get_form()``
    Returns ``CastCommentForm``, which extends the appropriate base form
    (``ThreadedCommentForm`` or ``CommentForm``). It removes fields listed in
    ``CAST_COMMENTS_EXCLUDE_FIELDS`` and reorders the remaining fields so
    security fields (``content_type``, ``object_pk``, ``timestamp``,
    ``security_hash``) appear first, the ``parent`` field follows in threaded
    mode, visible fields come next, and the ``honeypot`` field is placed last.
    It also turns off the stock same-day duplicate check, so a submission is
    never answered with a stored comment (see :ref:`comments_moderation_flow`).

.. _comments_threaded_replies:

Threaded Replies
================

If ``threadedcomments`` is in ``INSTALLED_APPS``, threaded replies are
enabled automatically. The comment system detects the package at startup and
switches the base model from ``django_comments.models.Comment`` to
``threadedcomments.models.ThreadedComment``, which adds a ``parent`` foreign
key for nesting.

When threaded mode is active:

- The comment form includes a hidden ``parent`` field.
- Each rendered comment shows a "reply" link that sets the ``parent`` value via
  the JavaScript layer (see :ref:`comments_ajax_posting`).
- The comment list template fills paginated ancestor paths only with visible
  comments from the same database, content object, and site, then uses
  ``annotate_tree`` from ``threadedcomments`` to produce nested ``<ul>`` markup.
  Reply submission checks the target, site, and visibility for both AJAX and
  regular posts.
  Existing custom templates that use the legacy ``fill_tree`` filter inherit
  this protection when the Cast comments app starts; new overrides can call
  ``safe_fill_tree`` explicitly before ``annotate_tree``.
- If moderation hides a comment in the middle of an ancestor path, descendants
  remain visible. A visible ancestor above the hidden comment is used as the
  rendered parent only when it is already present in the current comment-list
  slice; no ancestor is fetched across the hidden comment.
- The flat list template (``flat_list.html``) is used when threaded comments are
  disabled.

.. note::

   Install ``django-threadedcomments`` and add ``"threadedcomments"`` to
   ``INSTALLED_APPS`` to enable threaded replies. No additional configuration
   is required.

.. _comments_ajax_posting:

AJAX Comment Posting
====================

Comments are posted asynchronously via a dedicated AJAX endpoint. The
JavaScript client (``ajaxcomments.ts``, built as an IIFE by Vite) intercepts
the comment form submission and uses ``fetch`` to POST to
``/comments/post/ajax/``. The request includes an
``X-Requested-With: XMLHttpRequest`` header so the server-side view can
distinguish it from a regular form submission.

Django accepts the signature of a comment form for two hours. If it is older
than one hour when a comment is sent or previewed, the client first fetches the
page again and takes over only ``timestamp`` and ``security_hash`` of the form
for the same object. Without a new signature it sends the one at hand.

.. _comments_ajax_server_flow:

Server-Side Flow
----------------

The ``post_comment_ajax`` view handles the request:

0. **Rate limit** -- a post that is not a preview counts against the
   client's budget (:ref:`CAST_COMMENTS_POST_RATE_LIMIT
   <cast_comments_post_rate_limit>`). Over the limit the view answers ``429``
   with a ``Retry-After`` header and the JSON error shape described below
   (``success`` false, the message under ``errors.comment``). The non-AJAX
   post view shares the budget and answers ``429`` as plain text.
1. **Authentication check** -- if the user is logged in, ``name`` and
   ``email`` are auto-filled from the user profile when not provided.
2. **Target resolution** -- the ``content_type`` and ``object_pk`` fields
   identify the target object (typically a ``Post`` page). The server checks
   that comments are enabled and, for Wagtail pages, that the page is live and
   viewable by this request before validating or previewing the comment.
3. **Form validation** -- the standard ``django_comments`` form is
   instantiated. Security hash and honeypot checks run first.
4. **Preview mode** -- if the ``preview`` button was clicked and the form is
   valid, the view renders the comment HTML and returns it without saving. If
   the form has errors, no comment object is produced and the response
   contains only the error details. A custom form that answers with a stored
   comment gets an HTTP 400 (``CommentPostBadRequest``) here and on posting (see
   :ref:`comments_moderation_flow`).
5. **Signal dispatch** -- ``comment_will_be_posted`` fires, giving the
   moderator (see :ref:`comments_moderation`) a chance to mark the comment
   as spam. If any receiver returns ``False``, the comment is rejected.
6. **Save and respond** -- Ajax saves the comment and records required session
   ownership inside one transaction. An ownership failure propagates and rolls
   back the comment. ``comment_was_posted`` observers run through Django's
   ``send_robust`` after the outermost transaction commits; an optional observer
   failure does not change acceptance or prevent other observers from running.
   Cast logs one count-only warning for failed observers; Django's dispatcher
   also logs receiver exceptions using the application's logging configuration.
   Ownership is not repeated during observer delivery. Under ``ATOMIC_REQUESTS``
   or an explicit outer transaction, the JSON result is provisional until that
   transaction commits: rollback discards the comment and observer callbacks.
   Session persistence still follows Django's session middleware contract.
   Stock non-Ajax signal delivery retains its existing behavior.

.. _comments_ajax_response:

JSON Response Format
--------------------

On success or form-validation errors, the AJAX endpoint returns a JSON object
with the following fields. Early failures (missing fields, invalid content
type, security hash mismatch) return a plain-text HTTP 400 response instead.
An inaccessible Wagtail page target returns HTTP 403 instead of the JSON
response, including when requesting a comment preview. The bundled script then
says next to the form that the comment could not be sent (see
:doc:`/features/frontend`).

JSON fields:

``success``
    Boolean indicating whether the comment was accepted.

``action``
    Either ``"post"`` or ``"preview"``.

``errors``
    A dictionary of field-name to rendered error HTML (empty on success). A
    rate-limited post (HTTP 429) carries a plain-text message on ``comment``.

``html``
    The rendered comment HTML fragment, ready to insert into the page. Only
    present when a comment object was successfully created or previewed (absent
    on validation errors).

``comment_id``
    The database ID of the saved comment (absent on preview or error).

``parent_id``
    The parent comment ID when threaded replies are active (``null`` for
    top-level comments).

``awaiting_approval``
    Present for every poster whenever a comment was saved or previewed.
    ``true`` when the saved comment is held for approval: not public and not
    removed (for example with ``CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER``). Spam
    that the filter caught is removed, so it gets ``false`` like a published
    comment, and the field does not reveal the filter's verdict. Previews are
    always ``false``. Clients show an approval notice instead of the
    "posted" message and do not show a held comment as published.

``is_moderated``
    Present only for staff users. ``true`` when the comment was auto-moderated
    (marked not public), including spam.

``use_threadedcomments``
    Boolean indicating whether threaded comment mode is active.

``object_id``
    The primary key of the commented-on object.

.. _comments_ajax_assets:

Client-Side Assets
------------------

The AJAX comment posting uses bundled assets under:

- ``fluent_comments/js/ajaxcomments.js``
- ``fluent_comments/css/ajaxcomments.css``

If these are not included in your templates, the form falls back to the
default django-contrib-comments flow (redirecting to ``comments/posted/`` and
``comments/preview/``).

The form template at ``comments/form.html`` sets
``data-ajax-action="{% url 'comments-post-comment-ajax' %}"`` on the
``<form>`` element. The JavaScript reads this attribute to determine the
AJAX endpoint URL.

.. hint::

   The ``{% ajax_comment_tags for object %}`` template tag renders the
   cancel-reply link, a loading spinner, and success/moderation messages
   used by the JavaScript layer.

.. _comments_author_edits:

Author Self-Editing and Deletion
================================

By default, an anonymous comment is final once it is posted. Setting
:ref:`CAST_COMMENTS_ALLOW_AUTHOR_EDITS <cast_comments_allow_author_edits>` to
``True`` opts in to letting an author edit or delete **their own** comment from
the **same browser**. The setting is strict: only the literal ``True`` enables
the feature, so a stray string such as ``"False"`` (for example from an
environment variable) cannot switch it on by accident.

.. code-block:: python

   CAST_COMMENTS_ALLOW_AUTHOR_EDITS = True

.. _comments_author_edits_session:

Server-side session requirement
-------------------------------

Ownership is tracked entirely server-side: the ids of the comments created in
a browser are stored in that browser's Django session, and edit or delete
requests prove ownership only against that list — never against anything the
client supplies. Current target access and comment eligibility are checked
separately. This requires a **server-side session backend**. The
``signed_cookies`` ``SESSION_ENGINE`` stores the session in a client-held
cookie, which cannot be revoked, so it is rejected by the cast system checks
(``cast.E006``). Use the database, cache, or file session backend instead.

.. _comments_author_edits_behavior:

Behaviour
---------

Once enabled, an author who posted a comment from the current browser sees
edit and delete controls on that comment:

- The controls are available **until someone replies** to the comment or the
  **session expires**, whichever comes first. Sites can also configure an
  optional hard time window with
  :ref:`CAST_COMMENTS_AUTHOR_EDIT_WINDOW <cast_comments_author_edit_window>`;
  when set, edit and delete eligibility ends after that many seconds from the
  comment's submission time even if the session is still valid. After a reply
  lands the comment is frozen and the controls disappear, so editing history
  cannot diverge from a conversation that already built on it.
- For Wagtail pages, both actions also require the page to be **live and
  accessible to the current request**, including inherited login, group and
  password restrictions. Access is rechecked for each action; retained session
  ownership does not preserve access after unpublication or restriction changes.
  Authorized visitors to restricted live pages can still act on eligible comments
  they own. There is no author-action bypass for staff or superusers on unpublished
  pages. Missing targets are denied; existing non-page targets retain their policy.
- Unavailable page access returns the same generic HTTP 403 response as a missing,
  unowned or ineligible comment, without changing the comment or its author-action
  metadata or running edit moderation. The controls are hidden under the same
  access rule. An author who loses page access must contact a moderator to request
  removal; the existing staff moderation tools are unchanged.
- Edits are **re-moderated**. An edited comment goes back through the spam
  filter (see :ref:`comments_moderation`), so an edit can become hidden pending
  moderation just like a freshly posted comment. Edited comments are marked
  with an ``(edited)`` flag.
- Deletion is a **soft delete**, not erasure. The comment is hidden from
  readers but kept in the database, and staff can restore it from the Django
  admin (see :ref:`comments_manual_moderation`). Restoring clears the author
  deletion timestamp in a single conditional update. Partial saves that omit
  the removal flag and raw fixture loads leave the author deletion timestamp
  untouched.

Scope and limitations
~~~~~~~~~~~~~~~~~~~~~~~

- The edit/delete controls and the inline editor are **server-rendered into the
  comment templates and driven by the bundled comment JavaScript**. They apply to
  any server-rendered theme that uses the shared comment template and the bundled
  ``ajaxcomments.js`` (the built-in ``bootstrap4``, ``bootstrap5`` and ``plain``
  themes). A single-page or API-driven comment UI (for example a custom front end
  consuming the comment API) does not receive the controls automatically and would
  need its own integration.
- Threaded replies posted through either the AJAX endpoint or the regular
  non-JavaScript endpoint lock and revalidate the parent before saving. A reply
  is rejected if moderation has hidden or removed its parent in the meantime.
  Both endpoints leave their reply-save transaction before running post-save
  notification receivers. An outer transaction such as ``ATOMIC_REQUESTS`` can
  still extend the transaction and parent-row lock in the usual way.

Optional tunables limit abuse and bound eligibility/session size (all only
apply when the feature is enabled):

- :ref:`CAST_COMMENTS_AUTHOR_EDIT_WINDOW <cast_comments_author_edit_window>` can
  add a hard edit/delete time cap based on the comment submission time (default
  ``0``, no additional cap).
- :ref:`CAST_COMMENTS_OWNED_IDS_CAP <cast_comments_owned_ids_cap>` caps how many
  owned comment ids are kept per session (default ``200``). ``0`` means **no
  cap** (keep every id).
- :ref:`CAST_COMMENTS_EDIT_RATE_LIMIT <cast_comments_edit_rate_limit>` and
  :ref:`CAST_COMMENTS_EDIT_RATE_WINDOW <cast_comments_edit_rate_window>` cap how
  many edit/delete actions a session may perform within a fixed cache window
  (defaults ``30`` actions per ``60`` seconds). A rate limit of ``0``
  **disables** rate limiting; the window must be a positive number of seconds.

.. _comments_author_edits_privacy:

Privacy note
------------

Enabling this feature sets a **functional session cookie** for anonymous
commenters who were previously cookieless: a session is needed to remember
which comments the browser owns. Take this into account for your cookie and
privacy disclosures before turning the feature on.

.. _comments_template_tags:

Template Tags
=============

The ``fluent_comments_tags`` template tag library provides several tags and
filters for rendering comments in templates.

``{% ajax_comment_tags object %}``
    Renders the AJAX helper markup (cancel-reply link, loading spinner,
    success message, and the approval notice for held comments, rendered for
    every visitor and shown after a held post). Accepts both
    ``{% ajax_comment_tags object %}`` and ``{% ajax_comment_tags for object %}``
    syntax.

``{% render_comment comment %}``
    Renders a single comment using the appropriate template from the
    lookup chain: ``comments/<app>/<model>/comment.html``,
    ``comments/<app>/comment.html``, ``comments/comment.html``.

``{% fluent_comments_list %}``
    Renders the full comment list. Uses ``threaded_list.html`` when threaded
    comments are active, ``flat_list.html`` otherwise. Each list render batches
    its edit-marker lookup in its template context. A comment outside that
    batch, such as an ancestor filled into a paginated thread or a separate
    ``render_comment`` call outside the list, looks up its own marker.

``{{ object|comments_are_open }}``
    Filter that returns ``True`` if comments are enabled for the object.
    Checks the object's ``comments_are_enabled`` attribute.

``{{ object|comments_are_moderated }}``
    Filter that returns whether comments require pre-approval for the object.
    Currently always returns ``False`` (all moderation is handled
    post-submission by the spam filter).

``{{ object|comments_count }}``
    Filter that returns the public comment count for the object using the same
    policy as ``get_comment_list``: the configured Django ``SITE_ID``, public
    moderation state and ``COMMENTS_HIDE_REMOVED``. It does not expose hidden
    moderation totals.

.. _comments_moderation:

Comment Moderation
==================

Django Cast provides an automatic moderation workflow that integrates with
the ``comment_will_be_posted`` signal from ``django-contrib-comments``.

.. _comments_moderation_flow:

Moderation Flow
---------------

The moderator is declared as a module-level ``SimpleLazyObject``. It is not
resolved at import time -- the ``CAST_COMMENTS_DEFAULT_MODERATOR`` setting is
read and the moderator class instantiated on first attribute access (i.e.,
when the first comment is submitted). The resolved instance is then reused
for all subsequent comments.

When a comment is submitted:

1. The ``on_comment_will_be_posted`` signal receiver calls the moderator's
   ``allow()`` method. If it returns ``False``, the comment is rejected
   entirely (the signal receiver returns ``False``, causing the view to
   return an error).
2. The moderator's ``moderate()`` method can return ``True`` to save the
   comment as non-public pending approval. The receiver leaves ``is_removed``
   as set by the moderator. Existing flag mutations still apply, including
   marking spam with ``is_removed = True`` and ``is_public = False``. Returning
   ``False`` or ``None`` leaves both flags as the moderator set them.

Every submission is stored as a new comment. ``django-contrib-comments``
normally answers a same-day submission with the same author fields and text
with the stored comment; django-cast turns that off, because the match proves
no authorship (it compares the private email field) and re-moderating or
re-saving the stored comment could undo a staff decision. A re-sent comment is
moderated like any other, and staff can remove a double post. A custom comment
form (see :ref:`comments_internals`) that turns the stock check back on and
answers with a stored comment is refused with HTTP 400 (also for Ajax
previews) before anything is moderated or saved; such a form should not do
that, because the refusal itself shows that a matching comment exists.

The default ``cast.moderation.Moderator`` class:

- **Always allows** comments (``allow()`` returns ``True``) -- even spam
  comments are kept as training data for the classifier.
- **Auto-classifies** comments using the spam filter. If the filter predicts
  ``"spam"``, the comment is saved with ``is_removed = True`` and
  ``is_public = False``. Otherwise, the comment is published immediately.
- **Without a trained spam filter** the comment is published immediately, unless
  ``CAST_COMMENTS_HOLD_WITHOUT_SPAMFILTER = True``: then it is saved with
  ``is_public = False`` and ``is_removed = False`` and waits for approval in the
  admin (see :ref:`comments_manual_moderation`). Approve legitimate held
  comments before you train the first filter: training counts every
  non-public comment as spam.

Comments do not store the poster's IP address: the ``ip_address`` field of new
comments stays empty. Behind a reverse proxy ``REMOTE_ADDR`` is the proxy's
address, so the value was not useful, and not keeping it is the smaller privacy
footprint. Comments saved by earlier versions keep their stored value.

.. note::

   Every poster of a held comment is told that it awaits approval. The AJAX
   response carries ``awaiting_approval: true``; the bundled script then shows
   the "visible for other users after approval" notice from the
   ``ajax_comment_tags`` template and does not insert the comment into the
   page (it would be gone after a reload). Without JavaScript, the stock post
   view adds ``awaiting_approval=1`` to its redirect: the comment form on the
   ``next`` page shows the same notice, and the confirmation page
   (``comments-comment-done``, ``comments/posted.html``) gets
   ``awaiting_approval`` in its context. Spam is removed, not held, so it gets
   the usual answer.

   Staff users additionally get ``is_moderated: true``: the script inserts
   their own held comment with a "(moderated)" flag next to it.

.. _comments_manual_moderation:

Manual Moderation
-----------------

Comments that were auto-moderated (or manually flagged) can be managed through
the Django admin:

- In the **Comments** admin, toggle ``is_public`` and ``is_removed`` to
  approve or reject individual comments.
- Correcting mis-classified comments (marking spam as public, or ham as
  removed) improves future classifier accuracy after retraining.

.. _comments_spam_filter:

Comment Spam Filter
===================

Django Cast includes a
`Naive Bayes <https://en.wikipedia.org/wiki/Naive_Bayes_classifier>`_
spam classifier implemented in pure Python (``src/cast/models/moderation.py``).
It is fast, easy to train, and effective at filtering most spam.

.. _spam_filter_architecture:

Architecture
------------

The spam filter consists of three main components:

``NaiveBayes``
    The classifier itself. Stores prior probabilities per label and
    per-word label counts. Supports ``fit()``, ``predict()``, and
    ``predict_label()`` methods.

``SpamFilter`` (Django model)
    Persists a trained ``NaiveBayes`` instance in a ``JSONField`` along with
    performance metrics. The ``model`` field uses custom ``ModelEncoder`` /
    ``ModelDecoder`` classes for JSON serialization of the classifier.

``Evaluation``
    Cross-validation harness that measures precision, recall, and F1 score
    using stratified k-fold splits (default: 3 folds).

.. _spam_filter_training:

Training
--------

Training data is derived directly from existing comments:

- A comment is labeled **ham** if ``is_public = True`` and
  ``is_removed = False``.
- All other comments are labeled **spam**.

Author-deleted comments are excluded entirely. The corpus reads comment text,
moderation flags and the author-deletion exclusion in one database statement.
A concurrent author deletion is therefore seen coherently: training either
keeps the earlier public comment as ham or excludes the deleted comment.
Ordinary moderator-removed comments remain spam examples. This uses the supported
single-database setup for comments and author metadata; cross-database author
actions remain unsupported. Fitting runs after collection, without holding
comment write locks, and retains the latest-attempt publication fence.

The staff-only ``/api/comment_training_data/`` export contains moderation
training data, including comments' identifying fields. Success and handled
error responses use ``Cache-Control: private, no-store`` and vary on ``Cookie``
and ``Authorization``, so repeat requests recheck staff access. This policy does
not change public comment display.

Each comment is converted to a message string by concatenating its ``name``,
``email``, ``title``, and ``comment`` fields. The classifier tokenizes this
string into lowercase words (using the regex pattern ``\b\w\w+\b``) and
builds per-word label frequency counts. Each ``fit()`` replaces all previous
training state, including after JSON deserialization. Empty training produces
no prediction. Training with no two-character tokens uses the learned class
priors for every prediction; empty incoming text also uses those priors.
Equal probabilities use the descending label order as a deterministic tie-break.

.. code-block:: python

   # How a comment becomes a training message
   message = f"{comment.name} {comment.email} {comment.title} {comment.comment}"

.. _spam_filter_classification:

Classification
--------------

When a new comment arrives, the ``Moderator.moderate()`` method:

1. Converts the comment to a message string.
2. Looks up the first usable trained ``SpamFilter`` (lowest primary key)
   for each comment. Name-only rows and models without learned priors are
   skipped. Without a trained filter, the comment remains public. An explicitly
   injected untrained row uses the same fallback.
3. Calls ``predict_label(message)`` on the stored ``NaiveBayes`` model.
4. If the predicted label is ``"spam"``, the comment is marked as removed and
   not public.

The classifier computes posterior probabilities for each label by multiplying
the prior probability by each word's conditional probability, normalizing
after each word. The label with the highest final probability wins.

.. _spam_filter_retraining:

Retraining
----------

After moderating a batch of comments (approving legitimate ones, leaving spam
as removed), retrain the filter via the Django admin:

1. Navigate to the **Spam filters** admin page.
2. Select the spam filter instance.
3. Choose the **"Retrain model from scratch using marked comments"** action.

The retrain action:

- Reserves a persisted attempt identity before collecting the comment snapshot.
- Collects all comments and labels them as ham or spam based on their current
  ``is_public`` / ``is_removed`` status.
- Runs a 3-fold stratified cross-validation to compute precision, recall,
  and F1 for the classes present in the corpus.
- Fits a new ``NaiveBayes`` model on the full dataset after successful evaluation.
- Saves the updated model and performance metrics together with the modified
  timestamp, preserving concurrent name edits. Only the latest started attempt
  may publish. An older attempt finishing later is discarded. A failed attempt
  keeps the previous complete model and metrics, while superseding earlier
  attempts. Direct callers may pass a corpus; its attempt starts on method entry.

Retraining needs at least three comments for the default three-fold evaluation.
The admin reports unsupported corpora as an error message and keeps the existing
model and metrics.
Apply the ``SpamFilter.retrain_attempt`` migration before using this version.
Consumers need no settings changes; update their dependency and migrate.
All training publishers must use the updated package together.

.. image:: ../images/spam_filter_performance.png
   :width: 800
   :alt: Spam filter row in the Django admin showing performance metrics

.. _spam_filter_evaluation:

Evaluation Metrics
------------------

The ``Evaluation`` class performs stratified k-fold cross-validation:

1. Comments are split by label so each fold has a proportional mix of ham and
   spam. Every input row appears in exactly one held-out fold, including
   remainders. Splitting does not change the input list.
2. For each fold, a fresh ``NaiveBayes`` model is trained on the remaining
   folds and evaluated on the held-out fold.
3. A confusion matrix (true positives, false positives, false negatives) is
   built per label.
4. Confusion counts are summed over every fold; precision, recall, and F1
   are computed once from these pooled counts.

Fold counts must be positive integers (booleans are refused). Evaluation
raises ``ValueError`` before training when the corpus has fewer rows than
folds, including an empty corpus. The legacy one-fold mode remains supported:
it evaluates all rows against a model trained on an empty set. Rare actual
classes absent from training are counted; an unknown predicted label gets a
false positive, while ``None`` is an abstention and counts only as a false
negative for the actual class.

The resulting metrics are stored in the ``SpamFilter.performance`` JSON field
and displayed as read-only ``spam`` and ``ham`` fields in the admin list and
change views. Missing class metrics display "Not trained / no metrics"; existing
metric payloads remain visible for diagnosis, without fabricated scores.

.. hint::

   If classification quality degrades, check the balance of ham vs. spam in
   your comment dataset. The classifier works best when both classes have a
   reasonable number of examples.

.. _spam_filter_json_serialization:

JSON Serialization
------------------

The trained ``NaiveBayes`` model is stored in a ``JSONField`` using custom
encoder/decoder classes:

``ModelEncoder``
    Serializes a ``NaiveBayes`` instance to a JSON dictionary containing
    ``prior_probabilities`` and ``word_label_counts``.

``ModelDecoder``
    Deserializes the JSON dictionary back into a ``NaiveBayes`` instance,
    keyed by the ``"class": "NaiveBayes"`` marker.

This allows the trained model to survive database migrations and
backup/restore cycles without any external file dependencies.

Asynchronous draft and action recovery
--------------------------------------

A successful comment POST clears the form only if its text and reply target
still match the submitted draft. Text typed or a reply chosen while the request
is pending remains available. When only the reply target changes, acknowledged
text is cleared while the new target is retained. Reply and Cancel use the clicked object's form
and preview, so several comment objects can coexist on a page.

Inline editors own one save at a time. Newer text typed during a save remains
in the editor until acknowledged by its own save. If the accepted edit requires
moderation, newer text stays available to copy, with further saves disabled and
a moderation notice. Cancel closes the editor;
a late response cannot replace a newer editor. A request already accepted by
the server can still take effect after Cancel. Edit/Delete actions have a
15-second whole-request deadline, including response parsing. Transport, parse
and HTTP failures show an accessible retry message, retain the comment/draft,
and release pending controls. Theme integrations keep the existing object-ID
and comment control selectors; adopt the rebuilt shared comments bundle.

Author-action concurrency and session revocation
------------------------------------------------

The author edit/delete rate counter is initialized atomically. Concurrent first
attempts all count toward the same window; a losing initialization does not
renew its expiry. Denied attempts continue to count.
Cache failures refuse edit/delete attempts before moderation or mutation with
HTTP 429 and a fixed warning that omits backend exception details. Refusals
include ``Retry-After`` for the full configured edit rate window; clients keep
their draft and may retry after recovery. A rate limit of ``0`` still disables
cache admission entirely.

Comment ownership depends on the live server-side session. Revoking that
session or logging out invalidates its former cookie for edit/delete requests,
including after a new login. Database, cached-database, cache and file session
backends are covered by create/revoke/replay journeys. Signed-cookie sessions
remain unsupported for author actions.

PostgreSQL concurrency regressions cover stock and Ajax replies racing with
author edits/deletions on independent connections. They observe the competing
transaction's database lock wait and check committed comment/moderation state
after both orderings complete. Replies make subsequent author actions
ineligible; a reply waiting behind deletion must reject the removed parent.

Concurrent public post admission
================================

With Django's built-in Redis or Memcached backends, public comment POSTs reserve
expiring cache slots atomically, so independent requests cannot both consume the
last available slot. ``LocMemCache`` provides this guarantee within one process.
Both post views share the same budget, while previews and author edit/delete
actions remain separate. Other default cache backends, including file/database
caches and unverified custom backends, use best-effort history counters: a rare
concurrent request may exceed the budget. Each process logs a WARNING once when
using this fallback. ``DummyCache`` allows posting but cannot enforce a limit.
Redis/Memcached are optional; use a shared built-in backend for exact admission
across workers. Cache errors still fail closed with ``429`` and a warning,
including on fallback backends; a cache outage does not silently disable limits.
See :ref:`CAST_COMMENTS_POST_RATE_LIMIT <cast_comments_post_rate_limit>` for
backend support, deployment compatibility and conservative ``Retry-After``.


Comment edit content conflicts
------------------------------

Each inline editor sends the ``revision`` content token from the rendered
``textarea.comment-raw`` element's ``data-revision`` attribute. The edit endpoint
compares it with the current comment text under the comment row lock before
moderation or saving. Missing or stale tokens return HTTP 409 with
``success: false``, ``conflict: true``, ``current_comment`` and the current
``revision``. Ownership, page access and moderation eligibility are checked first.

The shared browser bundle keeps the unsent draft, displays the current text as
plain text, and requires another explicit Save after review. Cancel reveals the
current accepted text. A successful save returns the new ``revision`` so changes
typed during that save can be submitted against the acknowledged text. This is
a content token, not a monotonically increasing history version: edits that
return to exactly the same text have the same token. No schema change is needed.
Custom edit clients must send the token; theme overrides of the raw textarea
must retain ``data-revision="{{ comment_revision }}"`` and use the rebuilt shared
comments bundle. Legacy clients without a token fail with 409 until refreshed.

Target admission when posting
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Both posting routes accept Wagtail Page models and their subclasses. Before
looking up a selected row, other models must be explicitly listed in
``CAST_COMMENTS_ALLOWED_TARGET_MODELS`` using lowercase ``app_label.model``
labels, for example ``["catalog.publicentry"]``. Leave the list empty unless
those rows are deliberately public comment targets. Existing generic-comment
integrations must opt in before upgrading; a valid form signature alone does
not grant model access. Unsupported models receive the same refusal for missing,
existing and malformed primary keys, including with Django DEBUG enabled.

After moderation, posting reloads and locks the target in the comment save
transaction and checks current comment openness and Wagtail page access again.
Closure, unpublication or deletion during moderation prevents the comment,
ownership entry and observer notification. Reply-parent admission remains under
its own row lock. Successful stock and Ajax posts record ownership in the save
transaction and notify optional observers after commit.

Row locks serialize target-row edits on databases that support them. SQLite does
not provide row-level locks. Restrictions and inherited restrictions are checked
at this boundary too, but writes to separate restriction tables or ancestors do
not take the target row lock: this is not a serializable restriction-tree fence.
