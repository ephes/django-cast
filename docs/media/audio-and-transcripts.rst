.. _audio_and_transcripts:

*********************
Audio and Transcripts
*********************

Django Cast provides comprehensive audio support for podcasting, including multiple format handling, chapter marks, and transcript integration with the Podlove Web Player.

.. _audio_overview:

Audio
=====

You can upload audio files to the server and play them back in the browser.

Audio Models
------------

Audio files are represented by the `Audio` model. Audio files have a `title`, a
`subtitle`, `tags` and four file fields pointing to the file in different audio formats:

* `m4a` - AAC, works best on Apple/iOS devices
* `mp3` - MP3, works everywhere, but has no time index so the whole file has to be downloaded before playback can start
* `oga` - OGG Vorbis, maybe remove this one because apple is now adding support for opus, too
* `opus` - Opus, better quality per bitrate than all other formats, but not as well known as the others

Since podcast feeds only support one audio file per episode, there is one feed
per audio format. The feeds are generated automatically and can be found at
`feed/podcast/<audio_format>/rss.xml`. With
:ref:`CAST_FEED_ALL_EPISODES <cast_feed_all_episodes>` each of them lists all
episodes, so one file per episode is enough, whatever its format. With
:ref:`CAST_AUDIO_UPLOAD_SINGLE_FILE <cast_audio_upload_single_file>` the upload form
has one file field for all formats.

.. _media_admin_management:

Admin deletion and search indexing
----------------------------------

These rules apply to the Wagtail admin views for audio, video and transcripts.

The audio editor shows the size of the first stored file whose size it can
read, checking MP3, M4A, OGA and Opus in that order. The video editor checks
the original. If storage cannot return a size, the editor shows “Size
unavailable”. The missing-file message appears only when there are no files
attached or every attached file is reported missing. After a rejected save the
editor reads no size and shows “Size unavailable”, because the form still holds
the unsaved upload; open the editor again from the media list to see the size.

**Deletion confirms the reviewed item.** The delete confirmation page carries a
signed fingerprint of the item exactly as it was shown: every stored column,
including title and file names. Submitting the confirmation claims the row for
writing (PostgreSQL row lock; on SQLite the database write lock) and then
compares the current item, and the current user's delete permission, with that
fingerprint. For an audio the fingerprint also covers the posts and episodes
that the page lists because they use it, and how: published, scheduled or only in
their unpublished changes, in the text or as the podcast audio. If another editor
replaced the media, changed the title or its files, used the audio in another post
or published a draft that uses it, or if the confirmation is missing
or older than 24 hours, nothing is deleted: the page shows the current item
again with a fresh confirmation (HTTP 409). A user who lost delete permission gets a 404. A concurrent edit
either commits before the check, and is then compared, or waits until the
deletion has finished.

**A committed upload stays a success.** Adding, editing or uploading media
through the chooser first commits the row and its files, then updates the
search index. If a search backend fails at that point, the save is still
reported as successful and is not repeated. The other configured backends are
still updated, the failure is logged with the backend name, and the editor sees
a warning not to save or upload the item again. The same applies to restoring a
previous transcript version. The inline transcript text correction shows the
warning in its save status instead (its JSON response carries
``"search_index_updated": false``). Repair the index with:

.. code-block:: console

    python manage.py update_index

Failures before the commit, such as probe errors or a failed save, still roll
back the row and remove the newly written files.

Playback
--------

For playback of audio content `Podlove Web Player <https://podlove.org/podlove-web-player/>`_
version 5 is used.

.. Hint::

    Currently supported features:

    * Chapter marks
    * Download button

.. note::

    The Bootstrap templates defer Podlove player initialization on list pages by
    setting ``data-load-mode="click"`` on the player element. Remove the
    attribute in your templates to keep automatic initialization behavior.

.. note::

    The Podlove Web Player theme is configured via
    ``/api/audios/player_config/``. You can override the default tokens and
    fonts per theme using the ``CAST_PODLOVE_PLAYER_THEMES`` setting.

.. _custom_audio_player:

Custom Audio Player
===================

As an alternative to the Podlove Web Player, django-cast ships an optional
**custom audio player**: a dependency-free vanilla-TypeScript web component that
couples three concerns — playback transport, an interactive transcript, and
chapter navigation. It renders immediately from a sanitized JSON payload inlined
into the page, adapts to the host site's colors via CSS custom properties (light,
dark, and forced-colors), and adds no runtime dependencies and no
hover/click-to-load facade.

Enabling
--------

Set ``CAST_AUDIO_PLAYER`` to choose the player:

* ``"podlove"`` (default) — the Podlove Web Player, unchanged.
* ``"custom"`` — the custom web-component player.

.. code-block:: python

    CAST_AUDIO_PLAYER = "custom"

Set :ref:`CAST_AUDIO_PLAYER_COMPACT_ON_PHONES <cast_audio_player_compact_on_phones>`
for a bar that fits on narrow phones also with episodes longer than an hour.

The custom player renders **only on the episode detail path**, at the
StreamField ``audio`` block render location (where Podlove renders on
server-rendered themes). List/overview cards render no audio player in custom
mode (the deliberate "fewer players on overview" outcome), feeds are unchanged,
and the cast-vue SPA ``podlove_players`` API path is untouched.

The detail and list contexts expose two derived booleans —
``use_podlove_player`` and ``use_custom_audio_player`` — that themes use to gate
their asset/preconnect includes. The component is built and shipped by
django-cast and included with the ``cast`` app:

.. code-block:: django

    {% vite_asset 'src/audio/custom-player.ts' app="cast" %}

Inline metadata and the lazy transcript
---------------------------------------

The detail page inlines only the small player payload — audio metadata, sources,
and chapters — as JSON (via ``json_script``). The transcript is **never inlined**.
Instead the payload carries a transcript endpoint URL (or ``null`` when the audio
has no transcript), and the player fetches the cues **lazily**: once, the first
time the reader opens the Transcript panel. A collapsed transcript triggers no
fetch, and the detail-page render never builds or sanitizes the transcript at
all — keeping the page small and the render cheap.

A missing, zero, or negative stored duration is reported as unknown (``null``).
Transcript cues keep their own timing and use the normal cue-end fallback when
there is no known playback duration.

Chapter starts and transcript cue times accept numeric seconds and clock
strings of the form ``MM:SS`` or ``HH:MM:SS``. Clock seconds must be in
the range [0, 60) and may include a fractional part. Hours and minutes must be
nonnegative integers. In the three-part form, minutes must be below 60. The
two-part form also accepts total minutes, such as ``125:02.25``. Invalid
chapter or cue starts are omitted. Invalid cue ends use the cue-end fallback.

The transcript endpoint is ``cast:api:audio_player_transcript`` at
``/api/audios/<pk>/player-transcript/``. It takes a ``post_id`` query parameter
(to establish the episode/contributor context for sanitization), is public-read,
validates that the post is live and owns the audio, and returns the normalized,
sanitized ``{"cues": [...]}`` shape — **never** the raw Podlove file. The cue
normalization and the public speaker-label sanitization (the same applied to the
Podlove API output) run only in this endpoint, so non-public speaker labels and
raw ``podlove_data`` never leak. Cues sharing a start keep their original order
and borrow the next strictly later start when their end is missing or invalid.
After sorting, a single pass fills these ends. When there is no later start,
the player uses the audio duration if it exceeds the cue start, or adds five
seconds to the start.

Public transcript responses include a strong ``ETag`` and a short shared-cache
freshness window (``Cache-Control: public, max-age=30, must-revalidate``).
Browsers, reverse proxies, and CDNs may reuse the response for 30 seconds, then
must revalidate it. After checking access and generating the sanitized cues,
``GET`` and ``HEAD`` return ``304 Not Modified`` for a matching strong or weak
``If-None-Match`` validator or the wildcard ``*``. Speaker corrections replace
the cached response after at most that short window. Restricted or preview
responses remain private and uncacheable.

Audio files that do not load
----------------------------

The player offers the uploaded formats in the order M4A, MP3, OGA, Opus and starts with the
first one. If that file is missing, damaged or not supported by the browser, the player goes
on with the next one at the same position. When none is left, it says "Playback failed. Try
again." and the button starts over with the first file. The current file is in the ``src``
attribute of the ``<audio>`` element; there are no ``<source>`` elements. Scripts of a site
that listen for ``error`` on the ``<audio>`` element get the event only when no file is left.

If the connection breaks during playback, the player shows the same message, and the button
goes on from that position. Safari reports a broken connection as ``ended`` on the ``<audio>``
element. The player takes an end more than 15 seconds before the end of the recording for one.

.. _audio_player_language:

Language
--------

The buttons, panels, messages and screen reader texts of the player follow the active
language of the page. English is built into the script. In any other language,
``{% cast_custom_player %}`` hands the translations from django-cast's catalog over in the
``data-texts`` attribute of ``<cast-audio-player>``; the transcript and chapter panels take
them from their player. German is included. For a language without translations, Django
falls back to those of ``LANGUAGE_CODE``, as in the templates, and then to English.

A theme that creates the ``<cast-audio-player>`` element itself passes the attribute on:

.. code-block:: django

    {% load cast_audio_player %}
    {% cast_player_texts as player_texts %}
    <cast-audio-player ...{% if player_texts %} data-texts="{{ player_texts }}"{% endif %}>

The messages have the context ``audio player``, so a catalog of your site (``LOCALE_PATHS``)
replaces one with ``msgctxt "audio player"``.

The Podlove Web Player brings its own translations, German included, and always uses the
language of the browser; version 5.13 ignores ``runtime.language`` in its configuration. The
load button and the error messages of django-cast's ``<podlove-player>`` element follow the
page; their tag is ``{% cast_podlove_loader_texts %}``.

Theming tokens
--------------

The player's structural CSS uses these CSS custom properties (with fallbacks);
host sites theme the player by mapping them, without changing the component. In
practice the only token most sites need to set is ``--cast-player-accent`` — the
surface, line, highlight, and focus colours are derived from it (as translucent
accent overlays) so highlights stay visible on both light and dark backgrounds:

* ``--cast-player-accent`` (fallback ``#2d8260``) — the brand accent; drives the
  play button, progress fill, timecodes, current-cue/chapter highlight, and
  search marks.
* ``--cast-player-fg`` (``CanvasText``) and ``--cast-player-bg`` (``Canvas``) —
  text and the share-dialog background.
* ``--cast-player-muted`` (``#6b7280``) — secondary text.
* ``--cast-player-on-accent`` (``#fff``) — text/icon colour on accent fills.
* ``--cast-player-progress-track`` (translucent ``currentColor``) — the unfilled
  seek track.
* ``--cast-player-surface`` / ``--cast-player-line`` (derived from accent) —
  panel background and borders.
* ``--cast-player-focus`` (``var(--cast-player-accent)``) — the focus ring.
* ``--cast-player-mono`` — the monospace stack for timecodes.

A ``@media (forced-colors: active)`` block keeps borders, the focus ring, and the
current-cue marker legible in high-contrast mode, and a
``@media (prefers-reduced-motion: reduce)`` block disables transitions. The
transcript and chapter elements read their data from the controller, so a theme
can relocate them anywhere on the detail page by moving the
``<cast-transcript for="...">`` / ``<cast-chapters for="...">`` elements while
keeping the same ``for=`` id. Connected companions also follow a replacement
player registered under that id, including during partial page swaps.
When a player is removed or replaced, its controller cancels any queued
playback update. A companion watcher whose initial attachment throws is
detached immediately. Successfully attached companions still follow replacements.
A reconnected chapter element rebuilds its display from the bound player and
removes the previous display if the new player has no chapters. The player
uses the stored duration until the browser reports a usable media duration,
then updates the seek limits and active cue and chapter.

The transcript is a collapsible panel with search, a follow-along auto-scroll
toggle, and a current-cue highlight. Search reuses the folded cue text and
updates highlights only in rows with current or previous matches. Previous and
Next wrap through matching cues, moving focus without seeking the audio. They
are disabled as long as there are no matches. The player transport includes a
share-with-time control.

Follow waits while the reader looks around: scrolling the panel with the wheel,
a finger, the keyboard or the scrollbar, or moving the focus to a line, pauses
it without changing the stored preference, and the button looks faded. A click
on the button then returns to the current line. Follow also goes on after a
click on a line, after closing and opening the panel, and as soon as the current
line is in view again and the panel has not moved for a moment. The slider and
the seek keys (arrows, Home, End) move the transcript to the new position too.

Screen readers hear the speaker of each line from the ``aria-label`` of its
button. Do not add a positioned element per line for this: with a long
transcript, WebKit then needs about ten times as long for every scroll step.

The panel starts collapsed. It builds rows for inline cues on first open and
keeps those rows when closed and reopened. For a URL-backed transcript, opening
the panel starts the load or shows the loading status for a request already in
progress on the same controller. Reconnecting the transcript element clears
its search and rebuilds the collapsed panel. Follow and keyboard navigation
preferences are restored from local storage.

.. _transcript_overview:

Transcripts
===========

You can upload transcript files to the server and display them
alongside the audio player. They will be also included in the feed
and can be used by podcast clients to display the transcript while
listening to the episode.

Transcript Models
-----------------

Transcript files are represented by the `Transcript` model. Transcripts have an
audio file they belong to, a `podlove` field that contains the transcript in
the form that the `Podlove Web Player <https://podlove.org/podlove-web-player/>`_
can use. And two other file formats that are used for to be referenced in the
feed:

* `vtt` - WebVTT, a subtitle format in plain text
* `dote` - DOTE, a json transcript format. Each line's ``startTime`` and
  ``endTime`` must be ``HH:MM:SS,mmm`` (``.`` also works before the fraction,
  which has one to three digits); uploads with other timestamps are rejected.

Feeds and pages link only the files that exist. For transcripts with a `podlove` file
only, ``manage.py add_missing_transcript_formats`` makes the other two
(:ref:`add_missing_transcript_formats_command`).

New uploads must keep a data extension: ``.json`` for the Podlove and DOTe
fields and ``.vtt`` for WebVTT (case-insensitive). Other names, such as
``.html`` or ``.svg``, are rejected even when the content is valid, because the
upload name is kept in storage and a page-like name could be rendered as a
document where media is served from the site's own origin. Files that are
already stored, and files written by Voxhelm, are unaffected.

Podlove and DOTe uploads must be UTF-8 JSON without a byte order mark and
without repeated object members, and at most 10 MiB even when
``CAST_TRANSCRIPT_UPLOAD_MAX_BYTES`` is higher, because the stored-artifact
reader refuses all of these. Such uploads get a field error instead of being
saved.

.. _foreign_transcripts:

Transcripts From Other Hosts
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Feeds link to transcripts as WebVTT, SubRip (SRT) or PodcastIndex JSON. For an
import, ``cast.transcripts.interchange`` reads any of them, and Podlove JSON, and
writes all three files with the same passages::

    from uuid import uuid4

    from cast.transcripts.interchange import read_transcript, write_artifacts
    from django.core.files.base import ContentFile

    passages = read_transcript(content)  # bytes; the content decides on the format
    for name, data in write_artifacts(passages).items():  # podlove, vtt and dote
        suffix = "vtt" if name == "vtt" else "json"
        file_name = f"{uuid4()}.{suffix}"  # some storages overwrite a file with the same name
        getattr(transcript, name).save(file_name, ContentFile(data), save=False)
    transcript.save(sync_speaker_mappings=True)

Only times, speaker names and text are kept, not the markup of WebVTT and SubRip
cues; the text of PodcastIndex JSON is plain text already. A name that is repeated in
the text (``<v Anna>Anna: Hello``) and ``Speaker 1:`` become the speaker only.
PodcastIndex JSON with a segment for every word becomes sentences, and a segment that
starts with another ``Speaker 2:`` begins a new passage. Passages that
start at the same time get starts one millisecond apart, because editors find a
passage by its start. A
file without times, such as HTML or plain text, raises ``TranscriptArtifactError``,
as does one of more than 10 MiB. Prefer WebVTT if a feed offers several formats:
it usually has whole sentences and the speakers.

Speaker names are public only if they belong to a contributor of the episode or an
editor approved them, as described below.

.. _transcript_admin_permissions:

Transcript admin permissions
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Wagtail transcript administration requires the relevant Transcript collection
permissions and permission to **choose** the linked Audio. Add and upload forms
only offer audio the current user may choose, and reject forbidden audio IDs
submitted directly. Editing a transcript cannot retain or replace its audio
with an object the user is not allowed to choose.

Existing transcripts linked to inaccessible audio are also excluded from the
user's transcript admin lists and choosers; direct admin access is denied.
Grant delegated transcript editors Audio choose permission on the required
collections as well as their Transcript permissions (:ref:`media_permissions`). A user with access to
both collections can manage a transcript whose collection differs from its
audio's collection. This change does not move existing objects or rewrite
their relationships.

Transcript output and storage
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Podlove, WebVTT, and DOTe transcript artifacts are public transcript output.
They are used by transcript pages, podcast feeds, podcast clients, and the
custom audio player. Public JSON, WebVTT, PodcastIndex, and HTML transcript
responses are still served through django-cast views that authorize the related
episode/audio and sanitize public speaker labels, but the stored artifact
content itself is publishable for public episodes.

The Podlove JSON and PodcastIndex endpoints require a JSON object at the top
level of the stored Podlove or DOTe artifact. Arrays, null, and scalar values
return HTTP 400. An empty object is served as an empty JSON object.
The WebVTT endpoint accepts UTF-8 files up to and including 10 MiB. Larger files
and invalid UTF-8 return HTTP 400 before speaker labels are processed. A missing
WebVTT file returns HTTP 404.

Authorization serves an object only when it is anchored to a live episode/post
whose Wagtail view restrictions the request satisfies (the *public path*), or
when the requesting user has ``can_edit`` on a referencing page (the *editor
path*, which covers Wagtail preview and never-published drafts). A supplied
``episode_id``/``post_id`` anchor must actually reference the requested object
and satisfy one of those paths; a missing, mismatched, or non-public anchor is
rejected rather than silently ignored. Every denial returns ``Http404`` (never
``403``) so object existence is not leaked.

The Podlove audio detail API marks responses authorized through a draft or
restricted page as ``Cache-Control: private, no-store`` and varies on ``Cookie``
and ``Authorization``. This keeps Django's full-site cache from replaying a
previously authorized response after credentials or group membership are revoked.
When multiple anchors are supplied, any draft or restricted granting anchor
makes the response private. Unrestricted public responses retain their existing
cache behavior. The same private-response policy applies to the raw Podlove JSON, PodcastIndex
JSON, WebVTT, and chapters views, using the page that grants object access.
The HTML transcript views retain their existing response behavior.
On deployment, purge existing responses for these media endpoints from
application and downstream caches: the new headers prevent future private
response storage but cannot evict responses stored before the upgrade.
Previously unrestricted public responses keep their existing cache lifetime;
adding a restriction or unpublishing a page does not invalidate those stored
responses. Purge the affected media URLs when immediate removal is needed.

Configure ``STORAGES["cast_public_transcripts"]`` for production when transcript
artifacts should use a dedicated public storage backend or prefix. If that alias
is omitted, django-cast uses an explicitly configured ``cast_private_media``
alias for compatibility with deployments that already adopted the temporary
private-storage behavior; if neither alias is configured, transcript artifacts
use Django's default storage. Private editorial sidecars, such as known-speaker
suggestions, use the private voice-reference storage described below instead.

Voxhelm Integration
-------------------

If your audio files are available through absolute HTTP(S) URLs, you can use
the Wagtail admin or the built-in ``generate_transcripts`` management command
to request a transcription from Voxhelm and populate all three transcript
artifacts on the existing ``Transcript`` model. If Voxhelm cannot fetch these
URLs, let django-cast upload the files with
:ref:`CAST_VOXHELM_UPLOAD_AUDIO <cast_voxhelm_upload_audio>`.

In Wagtail admin, editors with the required page/media permissions can trigger
transcript generation directly from:

* an episode edit view
* an audio edit view

Audio-only Voxhelm requests infer contributor context only when exactly one
episode uses the audio. The uniqueness probe reads at most two episode rows and
reuses an already prefetched collection without additional queries. Zero or
multiple episodes supply no inferred context; an explicit episode always wins.


The "Generate transcript" action only appears when Voxhelm is configured for
the request's site — the API base URL must resolve from Django settings or
environment variables, and the API key from site settings, Django settings, or
environment variables. Transcript generation
status stays visible on both edit surfaces even when the configuration is
later removed.

"Generate again" transcribes the audio again under a new Voxhelm ``task_ref``;
the old one would return the finished job with the text it already has. A retry
after a failed attempt keeps the ``task_ref``: if the request to Voxhelm is the
same as before, a job that is still running or has finished in the meantime is
used instead of transcribing twice.

The admin request now returns after the Voxhelm batch job has been submitted
and a local completion task has been queued. Editors see local
queued/running/succeeded/failed status on the same Episode and Audio edit
surfaces while the background worker polls Voxhelm, downloads the artifacts,
and updates the ``Transcript`` model. With ``CAST_VOXHELM_UPLOAD_AUDIO`` the request only
queues the task, and the worker uploads the audio and submits the job.
The worker retries unreadable JSON replies, including replies that exceed the
decoder's nesting limit, until the polling deadline. HTTP errors report the
status with a bounded detail, or the HTTP reason if the detail cannot be read.
The client closes the error response stream after reading the detail.

Site admins can manage the Voxhelm API token and optional model/language
defaults in ``Settings -> Voxhelm settings``. The API base URL is not a site
setting: it comes only from ``CAST_VOXHELM_API_BASE`` in deployment
configuration.

When an existing API token is stored in Wagtail, the token field is intentionally
blank when you reopen the settings form. Submit the form with the token field
blank to keep the stored token, enter a new token to replace it, or tick
"Remove stored API token" to delete it and use the deployment key. A blank
submission preserves the token stored when the save runs, including a rotation
or removal by another administrator. The form carries an opaque fingerprint of
the token stored when the page was rendered (never the token itself). Replacing
or removing a token on an existing settings row requires that submitted
fingerprint. A missing or stale fingerprint produces a form error. If the
settings row is removed before the save, Wagtail reports an edit conflict and
discards the stale write. Reload settings and retry.

Production sites can also keep the Voxhelm token in deployment-managed Django
settings or environment variables instead of the Wagtail database. django-cast
looks up a site-level token first, then Django settings, then environment
variables; the base URL is looked up in Django settings, then environment
variables. Use ``CAST_VOXHELM_API_BASE`` and ``CAST_VOXHELM_API_KEY`` for the
required service URL and bearer token; optional defaults use
``CAST_VOXHELM_MODEL``, ``CAST_VOXHELM_LANGUAGE``, and
``CAST_VOXHELM_DIARIZATION_ENABLED``. If the token should be managed as a
deployment secret, leave the Wagtail token blank and provide both
``CAST_VOXHELM_API_BASE`` and ``CAST_VOXHELM_API_KEY`` to the web process and
transcript worker at the same level (Django settings or environment).

Between Django settings and environment variables the API base and token resolve
as a pair: any nonempty credential at a level selects that level, and an
incomplete pair is not configured and never inherits the missing credential. A
stored site token replaces only the key of that pair. Installations that kept
the base URL in Wagtail must set ``CAST_VOXHELM_API_BASE`` in deploy config
before upgrading; the removal migration warns about every stored site base that
differs from the deployment value.

The site-level diarization and known-speaker choices have three states. "Not
set here" leaves the stored value empty so ``CAST_VOXHELM_DIARIZATION_ENABLED``
and ``CAST_VOXHELM_KNOWN_SPEAKER_ENABLED`` from Django settings or the
environment apply; "Enabled for this site" and "Disabled for this site"
override them. Each field's help text shows its current effective value and
where it comes from.

Each audio object also has a transcript diarization mode. The default
``inherit`` mode keeps using the site/global Voxhelm diarization setting for
future transcript generation. Editors can set an individual audio to
``enabled`` to request diarization even when the site/global default is off, or
to ``disabled`` to submit future Voxhelm jobs without the diarization payload or
speaker-count hint. The setting belongs to the shared audio transcript, so
changing it can affect every episode that uses the same audio.

Disabling diarization is non-destructive. It keeps transcript text, timestamps,
and stored Podlove, DOTe, and WebVTT files in place, but public transcript
surfaces hide stored speaker labels for that audio. Re-enable the mode later to
allow existing labels to appear again when they pass the live-contributor
sanitizer.

To make the non-blocking Wagtail flow work, install the optional
``transcript-worker`` extra, configure Django Tasks with the database backend,
and run a worker alongside Django. The extra requires a Wagtail/django-tasks
combination compatible with ``django-tasks-db`` 0.12; Wagtail 7.0 LTS uses
``django-tasks`` 0.7 and is not compatible with that database backend. Keep the
global ``default`` backend immediate so third-party apps that decorate tasks at
import time do not pull in the database backend before app loading has finished:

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

.. code-block:: bash

    python manage.py db_worker --backend cast_transcripts --worker-id cast-transcripts

Use a stable, distinct ``--worker-id`` for each deployed site. See
:doc:`../operations/deployment` for deployment examples.

A transcription takes minutes to hours, but does not occupy the worker. The task
looks at the Voxhelm job once, queues itself again 30 seconds later while the job
runs, and gives up after ``CAST_VOXHELM_POLL_TIMEOUT``. If the worker is
restarted meanwhile, the next queued look goes on. Only an upload
(``CAST_VOXHELM_UPLOAD_AUDIO``) occupies the worker until it is done; if the worker is killed
during it, the generation counts as interrupted after ``CAST_VOXHELM_STALE_AFTER`` and can be
started again. If somebody replaces the audio file in the meantime, the generation fails with
a message and imports nothing, because the text belongs to the old recording. Adding another
format changes nothing. For a transcript that is finished already, see :ref:`replaced_recording`. A backend that cannot defer
tasks, such as the immediate one, waits for the job in a single task.

.. code-block:: bash

    # Preview the selection, then submit
    python manage.py generate_transcripts --episode-id 42 --dry-run
    python manage.py generate_transcripts --episode-id 42

The preview prints one line per audio without creating a generation or contacting
Voxhelm. Add ``--force`` to preview regeneration of complete transcripts.
Active work still blocks regeneration. Each real run checks the status again.

The synchronous command owns a generation attempt just like queued work. It does
not take over an admin-queued or running generation: such audio is reported as
``skipped`` with a message, so retry after that work finishes (a generation older
than ``CAST_VOXHELM_STALE_AFTER`` counts as interrupted and is taken over). A newer
attempt or an artifact edit while it waits makes completion obsolete: it raises
an error without publishing files or replacing speaker mappings. Retrying starts
a new attempt. Interrupting the command (for example with Ctrl-C) marks its
attempt failed, so admin regeneration is not blocked. Failed jobs retain their Voxhelm job ID in the generation status;
manual artifact recovery must be reviewed against the current transcript.

django-cast now consumes Voxhelm-owned Podlove, DOTe, and WebVTT transcript
artifacts directly from the batch job result and persists them onto the
existing ``Transcript`` model without local format conversion.

Speaker labels are assigned per transcript segment at the transcription
backend's own segmentation granularity. Voxhelm groups speech into multi-second
ASR segments and labels each segment with a single (dominant) speaker, so during
rapid exchanges a segment can span more than one turn -- for example a brief
"Welcome, <name>" from a host at the start of a guest's first segment. The whole
segment then carries one speaker label, so the displayed speaker can be
approximate for a second or two until the next segment boundary, where it
"catches up". django-cast stores and renders the backend's segments as-is and
does not re-split them by turn; finer turn alignment (or word-level speaker
timing) is a transcription-backend concern. Re-mapping labels or applying
known-speaker review changes *which* name a segment shows, not where segment
boundaries fall.

When generated transcripts include diarization speaker labels, the Wagtail
transcript edit form lets editors map those raw labels to episode contributors
or one-off display names. The mapping form shows short transcript samples for
each speaker and, when the audio file is playable from the admin, timestamp
controls that seek the audio preview to the sample position. Saving a mapping
stores reviewable mapping rows on the transcript; the stored Podlove, DOTe, and
WebVTT artifacts remain unchanged. Mappings are reviewed against the transcript
artifacts as received: ``Transcript.source_fingerprint`` holds the hash of the
Podlove, DOTe, and WebVTT files stored by a Voxhelm import or an admin upload
(any save that stores new artifact files). Applying known-speaker suggestions
and ``Transcript.rewrite_speaker_labels`` change the files but not this
fingerprint, so approved mappings stay current. If a transcript is regenerated
or manually re-uploaded, old approvals are kept for review but are marked as
needing review, labels that disappeared become inactive history, and new labels
start unmapped. Code that rewrites the public files from the received ones
saves with ``save_transcript_with_derivations(transcript,
preserve_source_fingerprint=True)`` to keep approvals; code that replaces file
bytes in place under the same file name calls
``Transcript.mark_artifacts_received()`` before saving.

Voxhelm can report doubts about the voices it told apart. The *Speakers* section
of the transcript page then shows a warning: the number of voices does not match the
number of contributors of the episode, or one voice has hardly any speech. It is a
hint to listen to the samples and blocks nothing. The warning belongs to the files of
that run, so uploading other files or restoring the previous version removes it.
Warnings that django-cast does not know, and jobs without this report, show nothing.

Speaker synchronization expects valid JSON objects, with an array under
Podlove ``transcripts`` or DOTe ``lines`` when that member is present. A
storage read error, invalid JSON (syntax, encoding, repeated members, nesting
or size) or an invalid shape raises ``TranscriptArtifactError`` before any
mapping rows are updated. A missing stored file still counts as an absent
artifact.
An artifact replacement saved with synchronization also rolls back its
database changes. Replace the malformed artifact before reviewing speakers.

Applied speakers are stored in the files by name. When such a name belongs to
exactly one contributor of the audio's episodes, and that contributor is visible,
synchronization approves the mapping from the name to the contributor. After the
contributor is renamed, old episodes and their transcripts therefore show the
new name. A name that several contributors share stays unassigned, and a mapping
to somebody else is kept. Assigning does not publish anything by itself: a name
that was taken back is gone from the files, and a hidden contributor or one the
episode no longer credits stays hidden, also after a rename. The assignment is
kept while no passage has the name, until new files arrive. Transcripts from
earlier releases need ``manage.py assign_transcript_speakers`` once
(:ref:`assign_transcript_speakers_command`), before the contributor is renamed.

Generated transcript text is stored with the shared audio file and can appear
on already published episodes as soon as generation completes. Public speaker
metadata is stricter: player JSON, public transcript JSON, PodcastIndex JSON,
HTML transcript pages, and supported WebVTT speaker labels apply approved
speaker mappings at read time and then sanitize the result. Contributor
mappings are public only when the contributor is visible on the live episode;
approved one-off display names can be public without creating reusable
contributor snippets. Draft-only contributor mappings, hidden or deleted
contributors, stale approvals, disabled diarization mode, and unmapped labels
such as ``Speaker 1`` are hidden from public output. If a transcript is not
connected to any live episode yet, public transcript endpoints expose no
speaker labels. The stored transcript files are not rewritten by this mapping
or sanitization step. One-off display names cannot duplicate a raw transcript
speaker label; this keeps an approved one-off name from accidentally allowing an
unmapped anonymous label with the same text. The comparison reads all stored
Podlove, DOTe and WebVTT files, so it runs only for transcripts that have an
approved one-off name; other public transcript output opens just the file it shows.
A transcript stored without a ``source_fingerprint`` is the exception: its files
are hashed for every output until its artifacts are saved again.
When no episode is specified, the allowed contributor names and one-off names
are collected using the same set of live, unrestricted episodes for the audio.

Voxhelm writes no speakers into the WebVTT file. The import takes them from the
Podlove file: a cue gets the speaker of the segment that starts at the same time.

WebVTT speaker labels come from cue voice spans (``<v Speaker 1>``) and from
generic ``Speaker N:`` cue prefixes. Read-time mapping, sanitization, and the
destructive ``Transcript.rewrite_speaker_labels()`` treat both forms the same
way. Renaming a label rewrites a stored ``Speaker 1: text`` prefix to a voice
span that repeats the name (``<v Alice>Alice: text</v>``) along with the
Podlove and DOTe labels. The repeated name keeps the speaker visible in players
that do not show voice names; the voice span keeps it renamable and
sanitizable. Renaming ``Alice`` again replaces both, and sanitizing a hidden
label removes the repeated ``Alice:`` with the voice tags. Sanitization pairs
each ``</v>`` with its opening across the lines of a cue, so a hidden voice
span that contains another speaker's voice span is removed cleanly. Applying or clearing
known-speaker suggestions on such a cue replaces or drops the repeated name in
the same way. A cue that still carries a generic ``Speaker 1: text`` prefix is
treated like a rename when a suggestion is applied (``<v Bob>Bob: text</v>``),
so the old prefix does not stay visible, and clearing a suggestion removes the
prefix like a voice label. Public WebVTT output
shows mapped prefixes the same way.

Speaker application, renaming and passage speaker edits require any referenced
WebVTT file to be readable UTF-8 within 10 MiB. If the file is missing,
unreadable or too large, the edit stops before writing any artifacts. Replace
the WebVTT file and retry. An unset WebVTT field is allowed.

Editors previewing an unpublished episode are the exception: when a transcript
request for that episode is authorized by the editor's edit permission (the
Wagtail preview's player, or the transcript endpoints with ``episode_id`` /
``post_id`` pointing at the draft), the episode's latest draft — its draft
contributor assignments and approved mappings — anchors the speaker labels, so
the preview shows the approved names before publication. These responses are
private and uncacheable; anonymous visitors still get no draft transcript, and
live episodes keep their public labels for everyone. For an unpublished
episode, editors can also reach audio that only its latest draft references
(for example a podcast audio changed after the episode was created).

Private contributor voice references
------------------------------------

Anonymous diarization clusters voices but cannot reliably identify a known
recurring speaker, and the speaker-mapping form can only rename clusters that
diarization actually produced. To support known-speaker recognition, a
contributor can carry private *voice references*: reviewed clean-solo speech
that a known-speaker backend can use to recognise that contributor's voice.

Voice references are sensitive, admin-only editorial data. They are **never**
exposed through public contributor APIs, podcast feeds, theme context,
repository serialization, static exports, or public transcript output. Manage
them from the Wagtail contributor snippet under *Voice references (private)*.

Each reference is either an uploaded clean-solo clip **or** a source range into
existing audio, never both:

- A *source range* points at an existing ``Audio`` object with
  ``start_seconds`` and ``end_seconds``. Bounds must be finite and nonnegative,
  start must be before end, and end may equal but must not exceed the known audio
  duration. Unknown duration permits otherwise valid bounds. Payload construction
  skips invalid legacy ranges before contacting Voxhelm. Bounds also respect the
  field's maximum of 9,999,999.999 seconds.
- An *uploaded clip* is stored through a protected storage backend. Configure a
  non-public backend under the ``"cast_voice_references"`` alias in
  ``STORAGES`` for dedicated voice-reference storage. When the alias is absent,
  django-cast falls back to the private media backend instead of default public
  media storage.

References start as ``pending`` and must be explicitly ``approved`` before they
can be sent to a known-speaker backend. Approval requires confirming contributor
consent (``consent_confirmed``). The remaining statuses are ``disabled`` and
``rejected``, both retained for audit but never used. Hiding or disabling a
public contributor never deletes reference material; a hidden contributor is
also excluded from known-speaker use for public transcripts unless an editor
explicitly opts a reference in with ``allow_for_hidden_contributor``.

A source range only stores times, so it can point at another voice once the
audio file has a different cut. When a file of the source audio is replaced,
its ``approved`` source ranges go back to ``pending`` and are not sent to the
known-speaker backend until an editor approves them again in the Contributor
snippet. The same happens when the audio file that Voxhelm would get changes
because a format was added or removed; Voxhelm gets the first available of MP3,
M4A, OGA and Opus. This applies to every ``Audio.save()``, including the Wagtail
admin and the editor API; the Wagtail audio form reports how many samples are
affected. References are never deleted, the consent confirmation stays, and
uploaded clips are not affected. A Contributor page that was opened before the
change cannot approve such a sample; it asks to check the range again.
``QuerySet.update()`` and files overwritten under their old storage name outside
an upload form or the editor API bypass this check.

For diarized Podlove transcripts, editors normally create source-range
references from the Wagtail transcript edit view instead of typing raw seconds
in the Contributor snippet. After mapping speaker labels to episode
contributors, the transcript view shows *Voice-reference candidates*: contiguous
solo-looking speaker runs with start, end, duration, and transcript text. The
candidate picker splits same-speaker runs across large untranscribed gaps, so a
proposed range does not silently span unrelated audio. The candidate buttons use
the transcript audio player and stop playback at the candidate end time so the
range can be auditioned before saving. Saving without confirmed consent creates
a ``pending`` reference; creating an ``approved`` reference requires the editor
to explicitly tick the consent confirmation in that row. Existing matching
source-range references are shown as already present and are not duplicated.

Voice references store only reviewed reference material and editorial state.
They deliberately do **not** store model-specific voice embeddings, because
embeddings are owned by the transcription backend and would become stale when
that backend changes its embedding model.

Known-speaker recognition
~~~~~~~~~~~~~~~~~~~~~~~~~

Enable known-speaker recognition with ``CAST_VOXHELM_KNOWN_SPEAKER_ENABLED`` or
the site-level Voxhelm setting. When enabled, a diarized transcript-generation
request for an episode also sends the approved voice references of that
episode's expected contributors to Voxhelm as known-speaker reference material.
Only approved references are sent, and hidden contributors are excluded unless a
reference explicitly opted in. References are delivered as source ranges into
existing audio or, when the protected storage backend can provide an absolute
temporary URL, as uploaded clips. Uploaded clips on no-URL private storage are
kept private and skipped for automatic handoff; use source ranges for those
references. References are never public profile URLs.

The references come from the episode the audio belongs to. A request that names
only the audio, such as ``generate_transcripts --audio-id``, resolves that
episode itself when the audio belongs to exactly one episode. If no references
can be sent, because the audio is shared by several episodes or has none, or
because no assigned contributor has an approved usable reference, the request
still runs but returns anonymous diarization labels only. django-cast then logs
a warning on ``cast.voxhelm.service``, and ``generate_transcripts`` prints it.
The same applies to every request with ``CAST_VOXHELM_UPLOAD_AUDIO``, because Voxhelm accepts
voice references only as URLs.

Voxhelm classifies the transcript segments against those references and returns
per-segment *suggestions*: the most likely contributor, a candidate list,
confidence, a margin, an uncertainty flag, and the raw anonymous diarization
label. django-cast stores these as a private ``Transcript.speakers`` sidecar in
protected storage. The sidecar uses the same private storage selection as voice
references, falling back to the private media backend when no dedicated
``"cast_voice_references"`` alias is configured. They are reviewable editorial
state and never appear in public transcript output, feeds, theme context, or
APIs.

Known-speaker results are suggestions, not final identity. Voxhelm leaves the
public Podlove, DOTe, and WebVTT artifacts unlabeled for known-speaker jobs, so
no speaker identity is shown publicly until an editor reviews and approves the
suggestions. Uncertain or low-margin segments are flagged for review rather than
applied automatically; the one exception is an unambiguous guest without a
voice reference, described below.

The Wagtail transcript edit view shows a known-speaker review panel with the
confident and uncertain suggestion counts and the confident speaker
distribution. The bulk *Approve and apply confident suggestions* action writes
resolved speaker names into the public Podlove ``speaker``/``voice``, DOTe
``speakerDesignation``, and matching WebVTT cue voice labels, matched to
transcript segments or cues by start time. Suggestions with missing, invalid,
negative, or unrepresentable starts are ignored before resolving or smoothing
speaker names. Duplicate rounded millisecond starts refuse the edit before
any artifact is written. Confident suggestions are used
directly; the Wagtail action explicitly leaves uncertain segments unchanged for
review, apart from the guest naming described below. Programmatic callers retain the existing smoothing default and should
pass ``smooth=False`` to
``Transcript.apply_known_speaker_suggestions(...)`` when they need the same
confident-only behavior. Smoothing fills uncertain gaps from the surrounding
confident speaker so the public transcript has continuous labels, but it can
misattribute a rapid hand-off between confident segments from the same person.

A guest without a voice reference gets no suggestions, but diarization still
separates their speech under its own raw label. Applying suggestions names that
label after the guest automatically when the assignment is unambiguous:

- the audio belongs to exactly one episode, and exactly one of its assigned
  contributors is missing from the sidecar's ``known_speakers`` list (the
  contributors references were sent for, compared by display name, or by the
  name assigned to them before a rename), and that contributor is visible. A name
  in the list that belongs to none or to several of the contributors rules this
  out, because it can be a former name;
- every speaker references were sent for is tied to a label of their own, and
  either exactly one raw diarization label is tied to no known speaker, or one
  such label holds at least 80 % of the speech on all of them.

Diarization often splits a guest over several labels: episode 211 of Django
Chat had one label of 1,644 seconds and three of 12 to 70 seconds. The large
label is named after the guest. The small labels stay blank, because they also
catch host interjections and turn changes; an editor resolves them with the
``Without a speaker`` filter described below. The seconds come from the
``seconds`` of ``raw_diarization_labels``. Sidecars without that summary, or
with a label whose seconds are not a finite, non-negative number, keep the
rule of exactly one unmatched label.

The label-to-speaker map comes from the sidecar summary's
``raw_diarization_labels`` (written by Voxhelm 0.1.7 and later). For older
sidecars django-cast rebuilds it with the same vote Voxhelm uses: confident
segments accepted on their own voiceprint vote for their speaker, and a label
belongs to a speaker when at least five segments vote and 90 % agree. Then the
uncertain segments on the leftover label get the guest's name, with or without
smoothing. Segments flagged as mixed speakers are not named by this rule (with
smoothing they are still filled like any other gap), confident suggestions are
unchanged, and explicit editor decisions still take precedence. In every other case, for example two
contributors without references or two leftover labels of similar size, the
guest's segments stay blank rather than risk a wrong name.

Editors can also review individual segments in the same panel. For each
segment they can keep the bulk result, choose a speaker from the returned
known-speaker candidates or episode contributor names, or leave the segment
blank. These per-segment decisions are stored additively as private
``editor_decision`` metadata inside the ``Transcript.speakers`` sidecar, so the
raw Voxhelm suggestion fields remain available for audit and re-application.
Explicit segment decisions take precedence over the confident/smoothed bulk
result, and blank decisions clear matching Podlove, DOTe, and WebVTT speaker
labels for that start time. Taking a decision back (``As suggested``) clears
the name it published from the same three files, and so from every output made
from them, unless the bulk result has a name for the segment. The sidecar marks
such a segment with ``editor_decision_withdrawn`` until it gets a new decision.
Public transcript sanitization is unchanged:
corrected names are still exposed only when they match live public contributor
assignments.

.. _transcript_glossary:

Transcript glossary
-------------------

Speech recognition cannot spell names and technical terms it has never seen
("John" for Jon, "Gunacorn" for Gunicorn). The transcript glossary holds the
correct spellings and the misspellings to replace. It has three sources:
contributor variants, show terms per podcast, and terms derived from each
episode's show notes. Listed misspellings are replaced automatically after
each Voxhelm import (see :ref:`transcript_glossary_corrections`); everything
else becomes a proposal for an editor. The review of proposals in the
transcript admin follows in a later release.

Contributor variants
~~~~~~~~~~~~~~~~~~~~

The contributor snippet has a private *Transcript glossary* field,
``transcript_variants``, with one ``variant => replacement`` pair per line:

.. code-block:: text

   John Gould => Jon Gould
   John => Jon
   Jon Goold

A line without ``=>`` is replaced by the contributor's display name. Give an
explicit replacement for a first name, so that "John's" becomes "Jon's" rather
than "Jon Gould's". Variants of a contributor apply only to transcripts of
episodes that credit that contributor, so they may be common words such as
"John". Saving refuses lines with more than one ``=>``, an empty side, a
variant that equals its replacement (ignoring case and spacing), or a variant
listed twice with different replacements. The field is internal: public
APIs, feeds and the cached contributor data leave it out. Theme templates
receive the contributor objects themselves, so a template could still read
it; themes should not render it.

Show terms
~~~~~~~~~~

*Snippets → Transcript glossary terms* holds the terms of each podcast,
filterable by podcast and searchable by term and variant. A term is the
correct spelling (``term``), optionally with misspellings (``variants``, one
per line) and internal ``notes``. A term without variants is a known correct
spelling; each variant is meant to be replaced by the term in every transcript
of that podcast, so list only phrases that are always wrong. Saving refuses:

- a second term of the same podcast that differs only in case or spacing;
- a variant equal to its own term or to another term of the podcast;
- a variant that already belongs to another term of the podcast, and a term
  that is another term's variant;
- a single-word variant that is a common word in the podcast's transcript
  language ("rough" for Ruff, "kind", "copier"). Such errors need a decision
  in context, not a show-wide replacement.

The transcript language is the Voxhelm language hint
(``CAST_VOXHELM_LANGUAGE`` or the site's Voxhelm settings, resolved as for
Voxhelm jobs). Without a hint, or with ``auto``, the language of the podcast
page's locale is used, which Wagtail derives from ``LANGUAGE_CODE``. Built-in
common-word lists exist for English and German (``en``, ``de``, also with
region suffixes such as ``de-DE``). For any other language, variants are saved
without the common-word check, the admin shows a warning after saving, and
variants of that podcast will not be replaced automatically; the term is still
used as a correct spelling.

Importing a glossary
~~~~~~~~~~~~~~~~~~~~

A site that already keeps a list can load it for one podcast:

.. code-block:: bash

   python manage.py import_transcript_glossary <podcast-id-or-slug> glossary.json --dry-run
   python manage.py import_transcript_glossary <podcast-id-or-slug> glossary.json

The importer selects the podcast's write database and uses it for namespace
locking, validation, reads, inserts, conditional updates and rollback. Routers
must keep these operations on the same alias; incompatible routing is refused.
``--dry-run`` and unexpected failures roll back the complete import on that alias.
No cross-database atomicity is claimed and no new command option is required.
The locked import builds normalized term/variant indexes and resolves the transcript
language once. Validation reuses that context and replaces an index entry only
after a successful insert or conditional update. Rejected entries leave the old
spellings reserved; dry runs use the same evolving context, then roll back. Namespace
normalization work is linear in existing and imported spellings, including invalid
entries; per-row field and database constraint checks still run. Standalone snippet
validation retains the same rules and parent-lock protocol.

The UTF-8 JSON file is limited to 8 MiB and 10,000 entries. Reads stop at
the byte ceiling plus one; oversized, unreadable or malformed inputs are
rejected before the mutation transaction, leaving the glossary unchanged.
Only regular files are accepted: the command opens nonblocking, checks the
opened descriptor, and closes it on refusal (including FIFOs, directories and
devices). Symlinks to regular files are intentionally supported. Descriptor
identity, size and nanosecond modification/change metadata are checked around
the read, and the consumed byte count must match. An in-place rewrite or
truncation that changes this metadata is refused before writes, including in dry
runs. Detection is best effort: a same-size rewrite within one tick of a coarse
filesystem clock leaves the metadata unchanged. Atomic pathname
replacement may retain the complete opened old generation; an unlink-only
change to its link count/change time does not invalidate that generation. Duplicate JSON
object members, including escaped spellings and nested objects, reject the whole
document before writes; this differs from duplicate glossary terms in separate
entries, which are skipped individually. Lone Unicode surrogates and NUL
characters in a term, variant or note skip that entry before persistence. The
diagnostic identifies the entry number and field without echoing its contents.

Podcast IDs and explicit transcript IDs must use canonical positive ASCII decimal
notation within the selected backend's primary-key field range. Zero, signs,
leading zeros, Unicode numeric spellings and oversized IDs fail with a concise
command error before querying. Nonnumeric podcast slugs remain supported. An
explicit transcript selection containing any unknown ID fails before processing
any transcript.

Split larger glossaries into smaller imports. The file is a list of entries:

.. code-block:: json

   [
     {"term": "Gunicorn", "variants": ["Gunacorn", "Gunna Corn"], "notes": "WSGI server"},
     {"term": "Heroku"}
   ]

``variants`` may also be a newline-separated string; ``variants`` and
``notes`` are optional. Entries are matched to existing terms of the podcast
ignoring case and spacing: a match is updated (its spelling, and its variants
and notes where the entry has them), otherwise a term is created. Every entry
is validated like the admin form, including against the entries before it;
invalid or duplicate entries are skipped and reported on stderr with the
reason, and the valid ones are saved in one transaction. The summary line
counts ``created``, ``updated``, ``unchanged`` and ``skipped`` entries, and
the command exits successfully even when entries were skipped. ``--dry-run``
validates and reports without saving. A slug used by several podcasts is
refused; pass the page id instead.

The command builds its normalized term identity index once per import and
updates it after successful saves. Model validation still checks the other terms
for each entry. Updates publish only the spelling and explicitly supplied fields.
If one of those fields or the term's podcast changed since the import's lookup,
the entry is skipped
as a concurrent-edit conflict; reload and retry it. Concurrent edits to omitted
notes or variants survive. Imports lock the podcast's parent page row before
reading the glossary and hold that lock through validation and publication.
Admin saves revalidate under the same lock, also shared by transcript review
additions. Two terms cannot concurrently claim the same normalized variant
through these paths: the later writer receives a validation diagnostic. Different
podcasts remain independent. Direct ORM writes must take the same lock and
validate before publication; bulk updates bypass this application invariant.
The lock does not prevent an editor overwriting an older value of the same term
with a stale full form.

.. _transcript_glossary_corrections:

Applying corrections
~~~~~~~~~~~~~~~~~~~~

Corrections use the glossary of one episode: the variants of the contributors
assigned to it (hidden contributors included, since variants are never
published), the show terms of its podcast, and correct spellings derived from
its title and show notes (link texts and "by <Author>" phrases in the rich
text of ``body``, latest revision, so draft notes count). Links kept as plain
fields of a site's own struct blocks count too: a URL field whose preceding
field is a text field, such as ``title`` and ``url`` of a link-list item,
is read as a link with that text. The podcast's transcript language picks the
common-word list.

- **Automatic replacements**: a contributor variant, or a show-term variant
  that is not a single common word, is replaced wherever it occurs as a whole
  phrase (case-insensitive, possessives kept: "John's" becomes "Jon's").
- **Proposals**: fuzzy matches of contributor names, show terms and
  show-note spellings change nothing until an editor approves them. An
  approved original applies to every occurrence in that transcript, also to
  occurrences found later; a rejected one is no longer proposed. Occurrences
  decided one by one keep their decision: approving a group leaves occurrences
  rejected individually as they are, and rejecting it keeps those approved
  individually. A group action records each normalized original once per
  replacement target, using the first spelling in the group. Updated decisions
  follow the existing entries in group order.

Fuzzy matching scores only phrases within the term's eligible word counts.
A phrase that already spells the term still protects overlapping text, even
when the spelling itself falls outside those counts.
Candidate windows reuse the original token lengths within each cue. A trailing
possessive suffix is left outside the proposed edit. Matching pairs are
filtered using precomputed digit sequences and domain classifications. Numbers
must match when both phrases contain digits, and domains only match domains.

Editor decisions are stored as such and do not depend on what the current
glossary still finds. A decision on one occurrence (position, original and
replacement) wins over a decision for the original in the whole transcript,
which wins over the glossary; the latest action on an occurrence or original
counts. So an approved occurrence or original stays replaced when its glossary
entry is removed, and a rejected one stays unchanged also when the glossary
later lists it as a variant. Rejected replacements are listed but never
applied. Approved replacements are applied before automatic ones; an automatic
replacement that overlaps an approved one is dropped. For each segment, the
review checks spans in text order within each priority group. Replacements
can touch at their endpoints. Transcript-wide approvals reuse the same
whole-phrase matcher across segments, with offsets in the original text.

After every Voxhelm import (admin request, queued completion or
``generate_transcripts``), the glossary runs automatically. A failure in this
step is logged on ``cast.voxhelm.service`` and keeps the imported transcript.

The episode is the one the import was requested for (the episode page's
*Generate transcript* action, also when the completion runs in the task
queue, or ``generate_transcripts`` for an episode), or else the only episode
using the audio. When the audio is used by several episodes, nothing is
replaced until an editor picks one of them; the choice is stored. If the
stored episode no longer uses the audio, re-applying changes nothing and the
editor is asked again.

The state lives in a private sidecar, ``Transcript.corrections``
(``cast_transcript_corrections/``, the same protected storage as the
known-speaker sidecar). It holds each Podlove segment's raw text as received,
the replacements with their state (``auto``, ``approved``, ``rejected``), the
proposals and the editor's decisions. It is never served: APIs, feeds, the
player and theme templates read only the Podlove, DOTe and WebVTT files. For a
transcript that has no sidecar yet, the first run takes the current Podlove
text as raw text from the same read used to validate segment timing.

Applying is a function of the raw text and the replacements that are not
rejected: it rewrites the text of the corrected segments in Podlove, DOTe
(``text``) and WebVTT (the cue text; voice tags and ``Speaker N:`` prefixes
are kept), matched by start time, and running it again changes nothing. Only
segment text is changed, so known-speaker application can run before or after
it, and approved speaker mappings stay current (the files' source fingerprint
is kept). A new Voxhelm import or upload starts a fresh sidecar from the new
text; earlier approvals and decisions are not carried over, so add misspellings
that should always be fixed to the glossary.

Every corrected start time must occur exactly once in each attached format.
If a timestamp is missing or ambiguous, or a matching WebVTT cue that needs new
text has unsupported formatting, the refresh stops before writing any artifacts or
correction decisions. Preview and apply also reject duplicate Podlove starts
anywhere in the file, including passages outside the requested corrections.

The Python helper ``apply_transcript_corrections(transcript)`` restores stored
replacements and manual passage edits to the attached public formats when the
sidecar matches the current source fingerprint. It returns the number of changed
Podlove segments.

After editing the glossary, re-apply it:

.. code-block:: bash

   python manage.py apply_transcript_glossary --podcast <podcast-id-or-slug> --dry-run
   python manage.py apply_transcript_glossary --transcript 12 --transcript 13
   python manage.py apply_transcript_glossary --all

With ``--podcast``, episode and transcript selection uses the resolved podcast's
write database, including when other databases contain identical IDs and tree
paths. Read/write routing for selection, glossary validation and corrections must
agree on that alias. Split routing is refused before opening transcript artifacts;
``--dry-run`` performs the same preflight and writes no artifacts.
Each summary reports ``changed`` for Podlove segments, ``dote_changed`` for
DOTe lines and ``vtt_changed`` for WebVTT cues. A dry run includes repairs to
DOTe or WebVTT even if the Podlove text is already correct.
The ``--all`` run reads batches of up to 100 transcripts in primary-key order.
It captures the highest primary key at startup and leaves later higher IDs for
the next run.

.. _transcript_glossary_review:

Reviewing corrections
~~~~~~~~~~~~~~~~~~~~~

The transcript edit view (*Media → Transcripts → Edit*) has a *Glossary
corrections* section next to the known-speaker review. Anyone who may edit the
transcript can use it:

- A summary counts the automatic and approved replacements, the open proposal
  groups and the occurrences left to decide, and names the episode that
  supplies the glossary. *Re-apply glossary* recomputes the corrections with
  the current glossary (as ``apply_transcript_glossary`` does).
- When the audio is used by several episodes, or the stored episode no longer
  uses it, the section asks for the episode instead and applies the glossary
  once one is chosen. A saved correction file with a missing or invalid episode
  reference also needs its context repaired. Re-apply the glossary if only one
  episode uses the audio, or choose an episode if the audio is shared. The repair
  keeps the raw text and decisions.
- A manual passage override takes precedence over automatic spelling changes
  when the corrected text is rendered, including an empty override already
  stored in the correction file.
- Re-applying the glossary removes occurrence decisions whose raw segment is
  missing and keeps decisions for segments that are still present. Each saved
  segment must have a unique nonnegative integer start in milliseconds.
  Invalid or duplicate starts need repair in the saved correction file before
  glossary refresh or manual edits can write again.
- Proposals are grouped by correct spelling. Each group lists its originals
  with their counts and the first occurrences in context, with the matched
  phrase highlighted. *Approve all* and *Reject all* decide every original of
  the group for the whole transcript; occurrences already decided one by one
  keep their decision. *Approve and add to glossary* approves
  one original and adds it as a variant of the podcast's show term with that
  spelling, else of the credited contributor whose name it is, else of a new
  show term; it is refused with the validation message when the variant is not
  allowed (for example a common word as show-term variant), and it needs the
  permissions to add and change transcript glossary terms and to change
  contributors. *Decide one by one* opens every occurrence with its own
  *Approve* and *Reject*.
- The replacements in effect (automatic and approved) are listed with their
  context and can be rejected one by one; rejected ones stay rejected when the
  glossary is re-applied.
- Rejected occurrences (rejected replacements and rejected proposals) are
  counted in the summary and listed apart, each with *Approve* to undo the
  rejection.

Each occurrence's context shows its segment as published, with the segment's
other replacements applied; the highlighted phrase is the original. Its time
stamp plays the audio from the start of its segment to the start of the next
one, when the audio has a playable file.

Common-word lists
~~~~~~~~~~~~~~~~~

The common-word lists in ``cast/transcripts/common_words/`` hold the 10,000
most frequent word forms of the English and German sentence collections of
`Tatoeba <https://tatoeba.org>`_, licensed `CC BY 2.0 FR
<https://tatoeba.org/en/terms_of_use>`_; attribution: Tatoeba and its
contributors. The files contain word forms only, no sentences.

Concurrent transcript editing
-----------------------------

Known-speaker segment and glossary review forms carry an artifact revision. If a sidecar or
source transcript changes after the form was loaded, the submission returns
HTTP 409 with a reload message. Reload and review the current segments before
submitting again. Missing revisions are rejected for these review actions too.
Saving speaker decisions and applying their public labels are separate steps.
If artifacts change between them, HTTP 409 explicitly reports that the decisions
were saved and asks you to reload before applying them.
Artifact file references and the source fingerprint are compared again under
the database write lock before replacing files, including for direct service
calls. A conflict removes the edit's staged files and preserves the winning
edit and unrelated artifact fields. Artifact replacements use new storage
names; overwriting existing storage objects in place bypasses this contract.

Speaker discovery is serialized per transcript, reads current artifacts and
mapping rows, and uses the unique transcript/label identity for idempotent
creation. Repeating discovery from an older model instance does not invalidate
an approval for the current source.

Shared glossary additions and corrupt JSON
------------------------------------------

Adding an original spelling to the glossary appends to current database state
inside a transaction. Show-term discovery/creation is serialized per podcast;
contributor variants also lock and reload the shared contributor across shows.
Concurrent additions from different transcripts preserve both variants. Normal
model validation still applies, and a failed correction commit rolls back the
glossary addition.

Stored JSON sources and sidecars have a fixed 10 MiB byte ceiling on reads,
including generated, imported and historical artifacts. Binary reads stop after
at most the limit plus one byte, without trusting storage size metadata.
Oversized model/player/API reads use the existing empty-data fallback; raw
JSON endpoints return HTTP 400; editorial preflight
refuses mutations and offers replacement while retaining the original bytes.
Uploads keep their separately configured upload limit; a higher upload limit
does not raise the stored-read ceiling. Split or reduce unusually large legacy
JSON before replacing it.

In editorial preflight, invalid UTF-8, a decoder recursion failure, or JSON deeper
than 64 levels raises ``cast.transcripts.parsing.TranscriptArtifactError``.
The depth check uses space proportional to nesting even for wide arrays or
objects.
Transcript editor reads and review actions return HTTP 400 with replacement
guidance and an upload form. All JSON sources and sidecars are decoded before
editorial file writes, so corruption in another format cannot allow a partial
rewrite. The original bytes and public artifact references remain intact when
an edit is rejected.

The recovery page accepts a replacement public file through the normal upload
form. For an invalid private speaker/corrections sidecar it offers an explicit
detach action: only the invalid reference is cleared, its stored file is kept,
and a stale or concurrently replaced sidecar is protected. Existing non-editor
readers retain their permissive fallbacks; empty, missing, malformed-syntax and
non-object handling is unchanged. Decoder encoding/recursion failures use empty
fallbacks outside strict editorial preflight.

Historical private-storage migration recovery
---------------------------------------------

For fresh installations running migration 0078, each public voice-reference clip
and speaker sidecar is copied to a unique private key within the file field
length limit and its bytes are verified
before the selected database reference changes. Originals are released only
after commit, when no file field in that database references the old key and
both copies still match. Cleanup failures are logged and retain sources without
stopping later commit hooks. A failed later row rolls back database names while
leaving every original readable. Existing destination objects are never reused
or overwritten, including a public/private backend sharing one namespace.

When multiple database aliases are configured, originals are retained because
they may be shared by another database. Failed migrations can leave unreferenced
private copies under ``cast_private_migration/``; after retrying, audit references
across all databases before removing such orphans or retained public sources.
Keep a storage backup. These changes affect future runs only: do not rerun 0078
automatically against an already-migrated deployment. Reversing it remains a
no-op for storage and does not restore public copies; any deployed-data repair
requires a separate, verified storage/reference inventory.

Transcript artifact fingerprints use fixed 64 KiB reads, both at runtime and
in migration 0084. Hash delimiters, empty-file identity and missing-file behavior
are unchanged, with constant hashing memory regardless of artifact size. This
does not change the separate memory requirements of parsing transcript content.

Lazy transcript request lifetime
--------------------------------

The shared player owns each lazy transcript request for its current controller
and connection generation. Disconnect aborts and invalidates that request; late
responses or failures cannot hydrate a reconnected player or clear its loading
state. Fetch headers and JSON body share a 15-second deadline. A current-request
failure releases loading so closing and reopening the transcript can retry.

Fetched cue arrays are installed only after every entry validates: text and
speaker are strings, start/end are finite seconds, start is nonnegative, and
end is greater than start. Malformed payloads are recoverable transcript errors
and never install a partial array. Fractional seconds remain supported.

Playback rejection or a media error announces a generic retry message in the
transport's accessible status region and leaves Play usable. An intentional
AbortError remains silent; successful playback clears the failure status.
Consumers adopt these changes through the package and rebuilt player assets.

Keyboard ownership and Unicode search
-------------------------------------

Page-wide player shortcuts leave native controls (including disclosure summaries
and media controls), already-prevented events and composition to their owners.
Bare transport shortcuts on ordinary page content continue to route to the
engaged player or the sole player.

Transcript search maps lowercase match positions back to original code-point
boundaries. Highlighting dotted capital I, combining text or emoji preserves the
exact cue text and uses only text nodes and mark elements. Contextual lowercase
matching, such as Greek final sigma, remains supported.

Public timing precision
-----------------------

Chapter starts preserve microseconds from stored marks through ``Audio.chapters``,
the shared player payload and Podcasting 2.0 chapters JSON. Distinct marks within
one millisecond remain distinct and ordered. Whole-second JSON values remain integers;
the TypeScript chapter ``number`` accepts both, and seeking keeps the fraction.
The player and the chapters endpoint skip non-object entries and chapters with
invalid starts or blank titles. Both return an empty chapter list if the
chapter container is invalid.

The lazy public transcript endpoint treats numeric-conversion or clock-arithmetic
overflow as an unusable timing value. Invalid starts are skipped; invalid ends
use the existing finite boundary inference. A legal but oversized JSON integer
therefore cannot fail the whole endpoint or prevent valid cues from rendering.

Editorial timestamp and speaker-field validation
------------------------------------------------

Speaker samples and voice-reference candidates reject nonfinite or
unrepresentable numeric/clock times before conversion, decimal quantization or
formatting. Seconds and millisecond fields follow the same validity policy for
their numeric representation: finite and nonnegative, with decimal candidate
times representable at millisecond precision. Invalid starts use the existing
unknown-time sample behavior and are unavailable as voice-reference ranges;
source artifacts remain untouched. Valid fractional clocks continue to work.

When public speaker filtering is active, Podlove speaker/voice fields must be
strings with permitted nonblank labels. Unsupported object/list/number/null
values and disallowed labels are removed from the public copy, preserving
transcript text, approved labels and existing blank anonymous placeholders.
The explicit unfiltered mode remains unchanged.

Playing-post URL identity
-------------------------

The shared player payload includes optional ``permalink`` for a playing post,
resolved against the rendering request, with only HTTP(S) URLs accepted. The
payload builder never issues new Site or page queries for it. An explicit
``permalink`` argument to ``cast.player.build_player_payload`` takes precedence.
Without an explicit argument, it uses the first valid URL from the post's
``page_url``, the specific episode's ``page_url``, cast's request-local
page-link URL cache, or Wagtail's request-scoped site-root cache. If every
candidate is missing or invalid, the payload omits the permalink.
This preserves relative detail-page context URLs and
the actual request scheme/host when the configured Site uses an alias. Share builds its URL from
that source identity, including optional playback time, even after browser
history or a persistent dock moves to another page. Integrations without post
context retain a connection-time document URL for sharing. Unsupported permalink
schemes or malformed URLs fall back to that captured document URL. The Share
dialog accepts minutes and seconds, including minute values above 999, and
adds the offset in whole seconds. If the browser cannot write to the clipboard,
Copy focuses and selects the URL for manual copying.

Automatic ``?t=`` seeks require a valid permalink matching the document origin
and path; any identifying query parameters in the permalink must also match.
A matching detail deep link seeks once when duration is available. Overview
cards and an unrelated selected episode do not inherit the document timestamp.
Payloads without a permalink do not apply implicit URL seeks; explicit chapter
and controller seeks keep working. A new connection re-evaluates its source
identity against its document URL.

The Python Podcast dock copies the raw payload, preserving this optional field.
Adopt the package and rebuilt assets together; consumers that construct custom
payloads can supply ``permalink`` to enable source-specific deep links. No new
settings or theme selectors are required.

Public media query boundaries
-----------------------------

Unanchored speaker-label and mapping aggregates filter live episodes through
Wagtail's public-page queryset, then enforce alias-source restrictions using
batched ancestor and restriction reads. Explicit,
authorized editor previews still use their own episode context.

Unanchored audio access deduplicates ancestor paths and loads ancestors, alias
sources and view restrictions in batches of at most 500 paths/IDs. This avoids
backend expression-depth and parameter limits for audio shared by thousands of
episodes without truncating the candidate set. It retains candidate order and checks each restriction
with Wagtail's request policy. Group memberships and active workflow states are
prefetched for authenticated requests. Only this authorization call's loaded
page objects reuse restriction data, including when setting private response
headers; a later request performs a fresh read. Live restricted pages remain
request-specific, and draft access still requires edit permission. Explicit
anchors continue to fail with 404 when absent, mismatched or unauthorized.

Voice-reference overlap and sample grouping
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Candidate extraction subtracts speech by other or unidentified speakers
across the complete source timeline, including unsorted, nested, textless
and conflicting-label segments. Touching endpoints do not overlap. A timed
segment without a speaker label can block a range. Candidates require a
speaker label and enough solo speech to meet the minimum duration.
A candidate's text is the full text of its source segments, so a range clipped
around another speaker can show words spoken outside that range; judge the
audio, not the text.
Candidates still require editorial listening and consent approval.
Speaker samples group each source's candidates once before per-speaker
selection, retaining Podlove preference, low-signal fallback and spreading.

Contributor link ownership
--------------------------

Saving an episode contributor rechecks the selected link's current owner under
the same database row lock used for link reassignment. Concurrent incompatible
assignment and owner changes cannot both commit. This also applies to Wagtail
modelcluster saves; stale cached link objects do not authorize an assignment.
Direct bulk SQL updates bypass model validation and must preserve this invariant.

Correction context and process interruption
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Correction refresh bulk-loads credited contributors from the transcript's
database, retaining assignment order, hidden contributors and missing-record
handling. Its fingerprint includes the episode revision, contributor variants,
show terms, show-note terms and language. Immediately before saving staged
artifact references, the service reads this context again on the owning database.
A changed context raises ``TranscriptEditConflict`` (HTTP 409 in the review):
reload and retry. Staged files are discarded and the committed generation stays
intact. The final check adds no glossary locks across storage/network work.

The real-storage subprocess regression kills correction refresh after all four
artifact references are saved inside the uncommitted transaction, and after the
database commit but before
retiring old files. After restart, the database and public API reference one
complete old or new generation of Podlove, DOTe, WebVTT and private corrections.
Retry computes the current glossary and remains idempotent. Process death can
leave unreferenced staged files or obsolete committed files in storage; this is
not a garbage-collection guarantee. Check references across all databases before
removing those blobs. The test establishes process-crash behavior on temporary
filesystem storage, not power-loss durability or remote object-store behavior.

Transcript artifact admission
-----------------------------

Stored transcript JSON and private sidecars reject repeated object members,
including identical repeats and nested fields. Reusing a field name in separate
objects is supported. Editorial review and apply refuse these artifacts before
writing files; replace the corrupt source or detach the invalid private sidecar.
Known-speaker segments require text (or null) for speaker names, raw diarization
labels and reason fields, boolean uncertainty, and scalar text action/speaker
fields in editor decisions. Malformed values return the same artifact error in
the editor instead of entering speaker counting or publication. Unknown textual
decision actions retain their legacy ignored behavior; smoothing is unchanged.
Read-only API summaries omit malformed private suggestions, keeping the rest of
the transcript available.

WebVTT cue boundaries
---------------------

Speaker discovery, renaming, sanitizing, suggestions and text corrections only
operate on actual cue payloads. Only LF, CRLF, and CR end physical lines.
Unicode separators inside cue text do not split records. Rewrites preserve the
original line endings. When removing hidden voice labels, sanitizing drops
payload lines that become empty so later dialogue stays in the cue. A
line with ``-->`` starts a cue when it is the first line of a block, or the
second line after a first line without ``-->``. So ``NOTE``, ``STYLE``,
``REGION`` or an identifier followed by a valid timing line is a cue that
players render, and it is renamed and sanitized like any other cue. Any other
``-->`` line, including one inside the file header or a cue payload, ends that
block and starts a new one. NOTE, STYLE, REGION, header and failed-timing
blocks without such a cue line remain byte-for-byte unchanged, including their
line endings, even when they contain voice tags or generic speaker prefixes. Cue
identifiers and cue settings are preserved. Timing lines must contain both valid
start and end timestamps around ``-->``; as in WebVTT players, whitespace around
the arrow is optional. For sanitizing and speaker listing a cue is recognised as
permissively as a player would (settings may follow the end timestamp directly);
correction destinations additionally require whitespace or the line end after the
end timestamp, so a malformed end such as ``00:02.0000`` never selects a cue.
Minutes and seconds are limited to 00–59, digits are ASCII, and hours
accept at most 18 digits before conversion. One to three fractional digits remain
supported; invalid timestamps return no match and cannot select a correction
destination. A cue whose timing a player accepts but whose hour field exceeds that
range is still sanitized and has its speaker labels listed.

Audio duration in Django admin
------------------------------

Replacing or clearing an audio file in Django admin refreshes duration from
the available formats using the same derivation as the Wagtail audio editor.
Clearing the last format clears the stored duration. A metadata-only edit
preserves an existing duration. If the duration probe fails, the database
changes to the audio are rolled back.

Audio size metadata
-------------------

Size derivation (``audio.save(duration=False, cache_file_sizes=True)``) reconciles
every format with its current file and stores the file name alongside its size.
Cleared, missing and unreadable formats lose their previous cached size; other
metadata is preserved. A cached size is used without a storage request only when
its file name matches the current field and the size is a nonnegative integer.
Malformed size or file-name metadata and legacy sizes without a file identity
trigger a storage lookup. A valid size read from a stored file is cached with
the file name it was read from. A
pending upload always reports its own byte count and is never cached. The cache
write runs after the surrounding transaction commits, in its own short
transaction on the database the audio was loaded from; an audio read from a
database the router does not send writes to (a read replica) is not healed, so
such setups should run size derivation once instead. It only writes while the
row is unchanged since the audio was loaded (same ``modified`` timestamp, so no
size derivation ran in between), still holds that file name and has no size
bound to it yet; a row locked by another transaction is skipped rather than
waited for. It keeps the other metadata and sends no save signals. Under manual
transaction management (autocommit off, outside ``atomic()``) nothing is
written. A skipped or failed write only means the size is read again next time.
So after upgrading, each legacy format costs one storage size request (one HEAD
on remote storage) on its first successful feed render or player request, not on
every one. A lookup that raises ``OSError`` or ``ValueError`` (for example a
missing file; django-storages reports an S3 404 as ``FileNotFoundError``)
reports zero bytes and is not cached. Other storage errors, such as an S3 403
``ClientError``, propagate to the caller. Replacing bytes under an unchanged
storage name requires running size derivation (``audio.save(duration=False,
cache_file_sizes=True)``) to refresh the cached length, as does removing a file
outside Django.


Voice-reference selection freshness
-----------------------------------

Each candidate create form carries a signed choice bound to the transcript's
artifact revision and content fingerprint, exact label/rank/range/text,
resolved contributor, and the source audio ID, immutable storage names for all
formats and duration. Both pending and approved submissions require that choice.
Changed artifacts, source audio replacements or duration changes, reordered
candidates, changed contributor assignments,
missing tokens and tampered choices cannot create a replacement reference:
reload the transcript, audition the current range and confirm consent again.
The helper rechecks source evidence inside its creation transaction after locking
and reloading the audio and transcript rows. Audio replacements must use new
storage names; overwriting bytes under an unchanged name bypasses this generation
contract. Existing choices from before this upgrade require a fresh preview.

Fingerprint reads use at most 64 KiB per request, with a 10 MiB ceiling per
public artifact (including WebVTT) and 30 MiB across Podlove, DOTe and WebVTT.
At most one excess byte is read to detect an exhausted budget, including short
or continuously growing streams. Exceeding either ceiling raises
``TranscriptArtifactError``: the editor returns HTTP 400 with replacement
guidance and signs no partial evidence. Accepted artifacts retain the same hash.
All candidate rows on the review page share the transcript's mapping fingerprint.
For older transcripts without a stored source fingerprint, candidate mapping
checks reuse the artifact hash computed for the signed choices. Reference
creation verifies freshness again under the write lock.

Candidate creation takes a write lock on the shared audio before looking for
an existing contributor/source/range reference. Concurrent identical submissions
reuse one row. Different ranges or
contributors remain separate. Manual reference editing and existing duplicate
rows are unchanged; no uniqueness migration or data cleanup is introduced.

The editor contributor list selects only its response fields (ID, slug, display
name, default role and visibility). Biography and private transcript variants
are neither hydrated nor returned by this endpoint; ordering and pagination stay
the same. Public avatar rendition batching is unchanged.


Editorial millisecond correspondence
------------------------------------

Podlove text and speaker edits match only nonnegative integer ``start_ms``
values; JSON booleans, fractions, strings and negative values never become edit
keys. Boolean identities can alias valid 0/1 ms records, so correction and
speaker application refuse such artifacts with ``TranscriptArtifactError``
before staging files. Replace the malformed source and retry. Other unusable
identities retain their ignored-record behavior.

Speaker application requires unique rounded millisecond keys across all
suggestions, even when the names agree or one decision rejects a name. Each
selected start may match at most one destination in each stored format
(Podlove, DOTe and WebVTT); absent matches remain allowed. Ambiguous input raises
``TranscriptArtifactError`` through the editor's HTTP 400 replacement boundary.
Segment review preflights its prospective decisions before saving the sidecar.
No public file or private sidecar is replaced on refusal. Unambiguous application
continues to update the stored formats together. The result counts every
matched entry, including existing labels that already agree. Podlove and DOTe
files are replaced only when a speaker field actually changes.

Admin transcript replacement
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Generating again from an episode or audio with an existing transcript opens a
confirmation showing named voices, passage decisions, spelling corrections and
live episodes. It warns that manual text corrections are replaced too. Only an
explicit confirmation POST queues replacement. The signed confirmation binds the
reviewed transcript files, speaker mappings, correction sidecar, audio upload names
and duration, and generation attempt. These are rechecked under the audio and
transcript write locks before submission. The Voxhelm request itself runs after
the locks are released: right before it, the reviewed generation attempt is claimed
once, so a replayed confirmation (for example a double-click) cannot submit a
second job. A configuration error before that point leaves the confirmation
usable, and a failed submission is still recorded as a failed generation. The
confirmation hashes the complete transcript files without the editorial byte
budget, so an oversized transcript can still be replaced. Changes or reuse after an attempt return
HTTP 409; reopen the confirmation and review the current state. Existing files remain until import
completes; the import then keeps them as the private previous version, which the
transcript page can restore (see "Previous transcript version"). After regeneration,
old mappings that need review start empty and show the former name as a hint.
Saving them unchanged preserves the review state and publishes no stale name.
The editor API retains its explicit generation POST replacement contract; this admin
confirmation does not change management commands or API clients. The notice about a
:ref:`replaced recording <replaced_recording>` already says what happens, so its button does not lead to the
confirmation, unless the transcript or the audio has changed since the notice was shown.

Episode transcript panel
~~~~~~~~~~~~~~~~~~~~~~~~

Saved episodes always show a Transcript panel below the open Contributors panel
and Podcast audio. Without a transcript it shows the generation readiness facts,
"Generate transcript" (when Voxhelm is configured) and "Upload transcript files"
with the saved audio preselected. With a transcript it shows "N of M voices
named" and two buttons: "Name the voices" while voices are unnamed (otherwise
"Edit transcript and speakers") and "Preview". "Generate again…" and "Upload
replacement files" sit in a collapsed "Generate again or replace files" section
together with the readiness facts. Queued/running and failed runs remain
visible. The panel reads saved revision state. Counts use the mapping rows
materialized on file save/import, so opening the episode never reads transcript
artifacts. The panel links to the transcript Preview, which shows the count of
passages without a name.

Transcript navigation
~~~~~~~~~~~~~~~~~~~~~

The transcript editor is titled ``Transcript: <episode title>`` (or the audio
title when unused) and links back to every episode using that audio. File-form
saves and new uploads return to the transcript editor. File save messages name
the episode. The list shows Episode, Audio, Files and Voices named, and searches
both episode and audio titles. Related audio/episodes and mapping counts are
loaded in a constant number of queries for each list page. These admin template
changes do not affect public theme templates; no existing template blocks were
renamed.

Reviewing long transcripts
~~~~~~~~~~~~~~~~~~~~~~~~~~

Passages to check shows at most 50 segment decisions per page. The default
``Needs a decision`` filter includes uncertain suggestions, low-margin/no-name
suggestions and existing editor decisions. ``Without a speaker`` lists the
passages that applying leaves without a name, after confident suggestions, the
guest rule and editor decisions. Resolve them before publishing: a theme that
groups consecutive passages under one speaker heading, such as Django Chat's,
shows an unnamed passage under the previous speaker's name. ``All passages`` includes confident suggestions too. Choices are ``As suggested``, ``No name`` and speaker names.
Every form on the transcript page saves only itself. The browser asks before
paging, filtering, or saving another form drops choices that are not saved yet.
Saving preserves the current filter/page and changes only submitted decisions
on that page. Other pages and omitted fields retain their decisions. The
artifact revision check still refuses concurrent replacement. This avoids
Django's default 1,000-field request limit without raising the site setting.

Generation feedback
~~~~~~~~~~~~~~~~~~~

The episode and audio editors show the effective speaker detection setting,
whether it is inherited, and how many contributors will supply usable approved
voice samples. Missing contributors are named before generation. Only samples
that the existing Voxhelm submission service would send count as available.
Queued/running status refreshes every five seconds and ends with ``Name the
voices`` on success. Failure messages remain visible, including a failed retry
of an earlier successful generation. Polling stops on completion, request error,
a hidden tab, or after 30 minutes; reload to resume. The status JSON endpoint
requires audio change permission and returns no private sidecar contents.

Transcript editing: speakers and voice samples
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The editor starts with Speakers and Passages to check, followed by collapsed
Voice samples for next time, Spelling corrections and collapsed Files. An
approved speaker-to-contributor mapping can supply voice samples immediately;
names already matching assigned contributors need no second selection. Uploading
replacement files discards suggestions from the earlier generation.

Terminology for the django-chat runbook: “Known-speaker suggestions” is now
“Suggested names” under “Speakers”; “Voice reference” becomes “Voice sample”;
“Glossary corrections” becomes “Spelling corrections”; the empty speaker choice
“Unmapped” becomes “No name yet”. API/model names stay stable.

Preview, passage corrections and upload
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Preview is available from the transcript editor and episode panel, including
unpublished revisions. It shows 200 passages per page, marks unnamed passages,
and plays audio from each timestamp. Change speaker affects the same timestamp
in every stored format and retains a decision for matching generated
suggestions. Manual edits use the same sidecar start times as bulk speaker
application, skipping starts that cannot be converted to finite milliseconds.

Preview tells the editor how to edit: click a passage's text to correct it
inline; Enter or Cmd+Enter saves, Escape cancels. A passage is one paragraph:
line breaks and repeated spaces are folded into single spaces, so every format
stores the same text. WebVTT escapes literal arrows such as ``-->`` so they
display exactly as entered. Saved and error states appear beside the passage
without reloading; errors are shown as plain sentences and keep the typed text. The
audio player stays at the top while scrolling. Manual corrections update the stored Podlove,
DOTe and WebVTT files together, their plain text and search entry. They take
precedence over subsequent spelling-correction review. Mismatched timestamps or
styled WebVTT cues are refused without a partial update. Regeneration replaces
manual corrections; restore the previous version to recover them.

Uploads require at least one file. Podlove JSON is used by the web player;
WebVTT or DOTe provides transcripts for podcast apps. Missing formats are named
after saving. The audio chooser offers audios without a transcript and includes
the episode title; duplicate submissions link to the existing transcript. To
replace the files of an existing transcript, use "Upload replacement files" in
the episode panel, which opens the editor's Files section (it also opens by
itself when an upload has errors).

New episode contributors
~~~~~~~~~~~~~~~~~~~~~~~~

The contributor name uses Wagtail's built-in slug synchronization. A new episode
starts with the visible hosts of the most recent episode of the same podcast
that has any (sorted by visible date, then ID, looking at most 20 episodes back),
using its latest saved revision, so a special or an empty draft in between does
not leave the new episode without hosts. Guests are
not copied, and existing or submitted contributor rows are kept. The podcast's
Contributor order setting chooses Guests, then hosts (default) or Hosts, then
guests for new episode saves. Order within each group is preserved; existing
episodes retain their custom order. No theme or consumer-site change is needed;
the added setting has a migration with a default.

Previous transcript version
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Generation and replacement uploads save one private previous version containing
all public files, both editorial sidecars and speaker mappings. Restore the
version from the displayed date to bring them back together. The current state
then becomes the previous version, so restoring can be undone. This is one
previous version, not a full history. It is deleted with its transcript and has
no public download URL. The regeneration confirmation names the loss of manual
text corrections explicitly. Restore checks the saved contributor IDs together
on the transcript's database. A mapping whose contributor no longer exists there
loses the contributor link and is marked stale for review.
A version that was made from an earlier recording says so again after it was restored (see below).

.. _replaced_recording:

When the recording is replaced
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A transcript and chapter marks belong to one recording. If somebody replaces the file of an
audio that has them, django-cast changes and hides nothing, because the new cut is often nearly
the same and the words may have been corrected by hand. It asks the editors instead: with a
message after saving the file and with a notice on the pages of the audio, the transcript and
the episode, until somebody has decided. There an editor can

- generate a new transcript with one click. There is no second question, because the current one is
  kept as the previous version;
- upload other files (see "Previous transcript version", too). The notice stays while one of the old files is
  left, because the player and podcast apps use different ones: replace or remove all of them in one go, or
  click *Keep this transcript* after the last one;
- keep the transcript, for example because only the volume has changed.

For chapter marks the page of the audio asks. They count as checked when somebody changes a time,
adds or removes a mark, or clicks *Keep the chapter marks*. Another title alone is not enough.

**The old transcript stays public until then**, on the page, in the player and in the feeds, as do the chapter
marks. A transcript that is mostly right helps listeners more than none, and podcast apps that have
seen it disappear may not ask again soon. But if you replaced the file to cut something out,
its words are still public: generate or upload the transcript right away, or delete it.

These changes raise no question:

- another format next to the existing files, which counts as the same recording, and removing one of several files;
- the same file again, byte for byte;
- everything that was replaced before the upgrade to 0.2.71: django-cast did not record it.

Another file in place of a stored one always raises it, also if it is only a new encoding of the same recording:
nobody but the editor can tell. The dates are in ``Transcript.outdated_since`` and ``Audio.chapters_outdated_since``,
empty while everything fits, and in the answers of the :doc:`editor API </reference/api>`.
``Audio.save()`` sets them, so this also applies to the Django admin and to code of a site, but not to
``QuerySet.update()``. A ``Transcript.save()`` that leaves none of the old files clears the date. Code that
stores chapter marks for the current recording passes ``fit_recording=True`` to ``ChapterMark.objects.sync_chaptermarks``.
``generate_transcripts`` still skips complete transcripts, also outdated ones, unless it gets ``--force``.

Chapter import limits
~~~~~~~~~~~~~~~~~~~~~

FFprobe chapter starts are elapsed seconds, not calendar timestamps. Imports
accept finite nonnegative offsets representable from ``00:00:00`` through
``23:59:59.999999`` and preserve microseconds. Negative, day-sized, overflowing
or nonfinite offsets are validation errors. Embedded chapter titles are trimmed
and whitespace-only titles are skipped before validating the extracted chapters.
Spaces within a title are preserved. Audio uploads log and skip invalid extracted
chapter sets without replacing existing marks. If several embedded chapters share
a start, only the last one is imported and the log notes the others. Text chapter input accepts at most 1000 nonempty lines
and 262144 characters, checked before constructing chapter forms. Duplicate
starts in text input are rejected in input order with linear membership work.
