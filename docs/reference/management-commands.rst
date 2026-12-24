.. _cast_management_commands:

*******************
Management Commands
*******************

Django Cast provides several management commands, primarily for managing
media files, image renditions, and reference content.

Newsletter
==========

.. _newsletter_cleanup_command:

newsletter_cleanup
------------------

Delete newsletter signups that were not confirmed within
``CAST_NEWSLETTER_PENDING_DAYS`` days. Every signup already removes the expired
signups of its own blog, so this command is only needed for blogs that get no
new signups; run it from cron if you want a hard deadline.

.. code-block:: bash

    python manage.py newsletter_cleanup

See :doc:`/features/newsletter`.

Post Content
============

.. _backfill_block_ids_command:

backfill_block_ids
------------------

Give every block of ``Post.body`` (posts and episodes) that was stored without
an ID a UUID: the section blocks, the blocks inside them and gallery items in
Wagtail's list format. Bodies written outside Wagtail's forms, such as by the
editor API before it assigned IDs, keep their nested blocks without one. Such
blocks are not exposed with ``existing_block_id`` in the editor API, and their
templates render ``None`` where they use ``block.id``.

The command changes the page row, its live and latest revision and revisions
still approved for scheduled publishing in place, and updates the page's
reference index entries to the new block paths.
It creates no revision and does not publish: ``live``, the draft state and the
revision history stay as they were. Existing IDs, block values and their order
are kept. List items get an ID only where Wagtail reads them as item wrappers:
those that already have an ``id`` key, and ``{"type": "item", "value": …}``
entries of galleries, which the editor API wrote without one. Other legacy list
values stay as they are, and so does the value of a block whose type the body
no longer defines; that block itself gets an ID.

A block keeps the ID of its counterpart between the page and its revisions,
matched first by an existing ID and type, else by equal content: the page takes
an ID the latest or else the live revision already has, and a revision takes
the page's. So the rendered page and the editor API, which reads the page but
writes against the latest revision, name every block alike. Blocks only in a
draft get IDs of their own. For a live post without unpublished changes, the
editor API must be able to bind every ID the page gains: unique in the first
section of its type on the page and naming a block of the same type in that
section of the latest revision, and for the items of a gallery whose ID the
editor API exposes, unique in their gallery on both sides. A latest revision
without a stored stream binds no ID. Otherwise, for example when the page was
changed outside Wagtail's revisions, the post is skipped and reported, because
the editor API would offer IDs it then rejects. Publish such a post again
before the backfill. A post is also skipped when a gallery would take an ID
that another gallery of the page or revision already has: the themes render
the galleries of all sections on one page and name each gallery modal after
its ID. A skipped post, its page and its revisions stay unchanged.

Each post is written in its own transaction; after a run that wrote IDs, also
one that stopped at a later post, the feed cache is rotated. Wagtail's
``publish_scheduled`` command can publish a revision it read before the
backfill changed it, which restores the page without the new IDs: pause
scheduled publishing while ``--apply`` runs, or check afterwards with a dry
run.

Without ``--apply`` the command only reports. It prints one line per post with
the number of IDs it adds to the page and each revision, a line per skipped
post, then a total. A second run after ``--apply`` reports ``0``.

.. code-block:: bash

    python manage.py backfill_block_ids
    python manage.py backfill_block_ids --apply
    python manage.py backfill_block_ids --post 802 --apply

Options:

- ``--apply``: write the IDs. Back up the database first. Requires the
  database router to send reference index reads and writes to the database of
  the posts.
- ``--post ID``: limit the run to this post or episode; repeat for several.

Transcripts
===========

generate_transcripts
--------------------

Generate or refresh transcript artifacts for specific podcast episodes or
audio objects through a Voxhelm batch transcription job. The command keeps the
existing ``Transcript`` model contract unchanged by storing Podlove JSON,
WebVTT, and DOTe files back onto the model.

For editors, the primary workflow is now in Wagtail admin: episode edit views
and audio edit views expose a ``Generate transcript`` action, and Voxhelm
connection details can be managed in ``Settings -> Voxhelm settings``. The
admin workflow queues completion on the ``cast_transcripts`` Django Tasks
database backend when the optional ``transcript-worker`` extra is installed;
run ``python manage.py db_worker --backend cast_transcripts --worker-id
<site>-transcripts`` alongside the web process. The management command remains
available as operator tooling and fallback automation.

Configuration:

- ``CAST_VOXHELM_API_BASE``: Voxhelm service root or ``/v1`` API base
- ``CAST_VOXHELM_API_KEY``: bearer token for the producer
- optional: ``CAST_VOXHELM_MODEL``, ``CAST_VOXHELM_LANGUAGE``,
  ``CAST_VOXHELM_DIARIZATION_ENABLED``, ``CAST_VOXHELM_POLL_INTERVAL``,
  ``CAST_VOXHELM_POLL_TIMEOUT``, ``CAST_VOXHELM_REQUEST_TIMEOUT``

For the management command, configure the API base and key together at one
level: Django settings or environment variables. The API base URL is always
deployment configuration; the Wagtail admin transcript workflow can
additionally use a site-scoped API token for editor-triggered jobs.
``CAST_VOXHELM_DIARIZATION_ENABLED`` defaults to ``False``; enable it only when
the Voxhelm backend has diarization configured.
Full-episode diarization can be slow, so prefer the queued Wagtail transcript
worker flow for editor-triggered jobs.

The command honors each selected audio object's
``transcript_diarization_mode``. ``inherit`` uses the global Django or
environment setting above, ``enabled`` requests diarization for that audio, and
``disabled`` omits the diarization payload, speaker-count hint, and diarized
task-reference variant. When targeting an episode, the command keeps the
episode context so enabled diarization can use that episode's contributor count
as the speaker-count hint. Jobs that send known-speaker voice references omit
the hint.

If two selected episodes share one audio object, the command stops before
submitting any jobs. Select a single episode for that audio to use its context,
or select the audio directly with ``--audio-id`` without those episode IDs.
Repeating the same ``--episode-id`` generates at most one transcript.
The command checks for a complete transcript on the writer database when each
audio target reaches its turn. Use ``--force`` to bypass that check.
If selected audio disappears before its turn, the command reports that audio
ID as a failed target, processes the remaining targets, and exits with an error.
Generation failures record a bounded diagnostic or, if the diagnostic cannot
be formatted, the exception type. If the writer cannot record the failure,
the command reports that durable status is unconfirmed alongside the original
failure. Check the generation's recorded status before retrying.

.. code-block:: bash

    # Generate a transcript for one episode
    python manage.py generate_transcripts --episode-id 42

    # Target audio objects directly
    python manage.py generate_transcripts --audio-id 10 --audio-id 11

    # Regenerate even when transcript files already exist
    python manage.py generate_transcripts --episode-id 42 --force

Options:

``--episode-id ID``
    Episode id to transcribe. Can be passed more than once.

``--audio-id ID``
    Audio id to transcribe directly. Can be passed more than once.

``--dry-run``
    Preview each distinct audio as ``would start``, ``complete``, or ``active``.
    The preview uses the same selection and honors ``--force``. It needs no
    Voxhelm credentials and creates no generation records. A later submission
    checks the current state again.

``--force``
    Regenerate transcripts even when Podlove, WebVTT, and DOTe files already
    exist for the selected audio object. This bypasses the old artifacts'
    completeness read, so it can recover malformed stored JSON.

Without ``--force``, malformed JSON or non-object Podlove/DOTe data counts as
incomplete and is regenerated. A Voxhelm failure is reported for that audio;
other targets continue, and the command exits with an error after the summary.

When generating transcripts, the command prints per-audio status lines and a final summary in the form
``processed=<n> created=<n> updated=<n> skipped=<n> errors=<n>``.

export_transcript_glossary
--------------------------

Write one podcast's glossary to standard output as UTF-8-compatible JSON.
Select the podcast by page ID or unique slug. A numeric argument is always
read as a page ID, so select a podcast with a numeric slug by its ID. Terms and their variants are
sorted by spelling. Internal notes are omitted unless you pass
``--include-notes``. The export checks the importer's entry and byte limits
before writing. An invalid source entry aborts the export and reports its row ID
and the reason. On the destination, preview the import to check its existing
terms and transcript language for conflicts.

.. code-block:: bash

    python manage.py export_transcript_glossary my-podcast > glossary.json
    python manage.py import_transcript_glossary 42 glossary.json --dry-run

import_transcript_glossary
--------------------------

Load transcript glossary terms for one podcast from a JSON file, a list of
``{"term", "variants", "notes"}`` objects (``variants`` as a list or a
newline-separated string). Existing terms are matched ignoring case and
updated; entries that fail validation are skipped and reported on stderr. See
:ref:`transcript_glossary` for the format and the validation rules.

Numeric podcast IDs are checked against the field range of the write database
used to look up the podcast.

.. code-block:: bash

    python manage.py import_transcript_glossary my-podcast glossary.json --dry-run

Options:

``--dry-run``
    Validate and report without saving.

In-place input changes visible in the file's size or modification/change time are
refused before writes, including in dry runs (best effort on coarse filesystem clocks).
Symlinks and atomic pathname replacements retain the coherent opened generation.
Entries containing lone Unicode surrogates or NUL in a term, variant or note
are skipped before row validation and reported by entry number and field.

The command prints a summary in the form
``<podcast>: created=<n> updated=<n> unchanged=<n> skipped=<n>``.

.. _assign_transcript_speakers_command:

assign_transcript_speakers
--------------------------

Assign the speaker names in stored transcripts to the episode contributors they
belong to. Transcripts show the new name after a contributor is renamed only when
the name is assigned. Applying speakers does that since 0.2.71, so run this
command once for older transcripts, and before renaming anyone. Running it again
is safe.

.. code-block:: bash

    python manage.py assign_transcript_speakers --dry-run
    python manage.py assign_transcript_speakers

The command changes mapping rows in the database, never the transcript files, and
the public output stays the same until a contributor is renamed. Its output has
counts of speaker labels and transcript ids, but no names:

- ``assigned``: belongs to exactly one visible contributor of the audio's episodes;
- ``current``: already approved;
- ``ambiguous``: several contributors have the name, nothing is assigned;
- ``kept``: an older decision for somebody else needs a review;
- ``unmatched``: no visible contributor has the name, for example ``Speaker 1`` or
  the former name of someone who was already renamed. Name these voices on the
  transcript page.

A transcript with a missing or unreadable file is left alone and reported as
failed, and the command exits with an error after the others are done.

apply_transcript_glossary
-------------------------

Re-apply the transcript glossary to stored transcripts: recompute automatic
replacements and proposals from the raw text in each transcript's private
corrections sidecar with the current glossary, keep editor decisions, and
rewrite the Podlove, DOTe and WebVTT text. Run it after editing glossary terms
or contributor variants. See :ref:`transcript_glossary_corrections`.

.. code-block:: bash

    python manage.py apply_transcript_glossary --podcast my-podcast --dry-run

Options (one of the first three is required):

``--transcript ID``
    A transcript id; repeat for several. Before accessing artifacts, the command
    checks that each selected transcript's read and write routes match the
    database it was loaded from. This also applies in dry runs.

``--podcast ID_OR_SLUG``
    The transcripts of the podcast's episodes, selected on the podcast's database.
    Incompatible read/write routing is refused before artifact access.

``--all``
    Read transcripts in batches of up to 100, through the highest ID visible
    when the command starts. Higher IDs are picked up on a later run.
    Before opening a transcript's artifacts, check that its read and write
    routes match the database it was loaded from. A mismatch fails that row
    and the command continues with the remaining rows.

``--dry-run``
    Validate the editor artifacts, Podlove start times and correction destinations
    as for an apply run. Report the change count without staging or writing files.

Each successful refresh prints a line
``transcript <id>: <status> automatic=<n> approved=<n> proposals=<n> changed=<n>``,
where ``status`` is ``applied``, ``needs_episode`` (the audio is used by several
episodes, or the stored episode no longer uses it; an editor must choose) or
``no_segments``, and ``changed`` counts Podlove segments whose text changed.
For each failed refresh, the command reports the transcript ID and, when safe,
the exception type on stderr. It processes the remaining transcripts, then
exits with an error that includes the failure count. If a receipt or diagnostic
cannot be written or flushed, the command stops before refreshing another row.
The command error includes the number of completed attempts, the number of
transcripts with text changes in any public format, the number of failed
attempts and the dry-run flag. Completed writes are retained. In dry runs
the change count is a preview.

Image Renditions
================

sync_renditions
---------------

Create missing image renditions. This is useful after changing image slot
dimension settings, adding new image formats, or changing rendition policy such
as ``CAST_GALLERY_THUMBNAIL_RENDITIONS_SRGB``. Because rendition filter specs
are part of Wagtail's rendition keys, enabling or disabling gallery thumbnail
sRGB normalization creates new thumbnail rendition keys; this command creates
the new files and removes the previous/next sRGB-policy counterpart keys for the
same thumbnail specs, including all focal-point variants of each obsolete key.
Uploaded originals, Wagtail admin renditions, and custom site renditions with
unrelated filter specs are preserved.

The command also checks that each required rendition's stored file still
exists, and regenerates the file for rows whose file was lost. Only this
command checks stored files. Publication and gallery rendition creation
compare database rows. The command reads the selected posts, galleries and
images from the rendition writer database. On sites with read replicas,
the primary therefore serves the discovery scan as well as the repairs.
It loads images in batches, preserving every role of a shared image. Before it deletes an obsolete rendition, it rechecks
the source and the exact verified replacement on the writer database.
A changed pair is reported as a conflict and its old rendition is retained.
Rerun the command to reconcile the current files. Retiring a rendition
removes its database row and cache entry. After the writer database commits,
the command deletes the stored file only if no rendition on that database uses
the filename then. This preserves files used outside the selected post or blog.

Run this as a one-off migration step after a deployment that changes rendition
specifications or policy; it is not required for every normal application
deployment. During an sRGB policy transition, rendering falls back to an
existing predecessor/successor thumbnail rendition until synchronization has
created the requested key.

.. code-block:: bash

    # Sync renditions for all posts
    python manage.py sync_renditions

    # Sync renditions for a specific post
    python manage.py sync_renditions --post-slug my-post-slug

    # Sync renditions for all posts in a blog
    python manage.py sync_renditions --blog-slug my-blog-slug

The command resolves ``--blog-slug`` once and uses that blog throughout the run,
even if its slug is renamed after selection.

Options:

``--post-slug SLUG``
    Only sync renditions for posts with this slug. When combined with
    ``--blog-slug``, only matches in that blog's subtree are selected.

``--blog-slug SLUG``
    Only sync renditions for posts belonging to this blog. The slug must
    resolve to exactly one blog; missing or ambiguous slugs raise
    ``CommandError`` instead of selecting an arbitrary match. The blog is
    validated first, including when ``--post-slug`` is also supplied. Any
    explicitly empty selection raises ``CommandError`` before media changes.

For each image batch, the command reads required and obsolete counterpart
rows and their stored names in one database query. It checks storage only
for required rows and checks shared file names once per batch.

All planned missing replacements are generated and their saved rows/files
verified before any obsolete counterpart is retired. A generation or storage
failure rolls back that image's rows and keeps old counterparts for a safe retry.
Each repair and new rendition uses a fresh storage key. After rollback, only
acknowledged operation-owned files without a surviving row are removed. Cleanup
diagnostics are best effort. The cleanup continues checking remaining files
even if a logging handler fails, and the original failure is raised. If storage
changes a requested name, ownership is uncertain: the returned key is logged and retained
for inspection. An uncertain failed save that returns no name cannot be cleaned
automatically. Successfully committed earlier images remain and are reused on
retry. Unrelated rendition specifications are preserved.

Repair cache invalidation runs after the outermost transaction commits on the
writer database, so a reader refilling the old row before commit cannot leave
that entry cached afterward. A rollback queues no purge. Verification inside
the command reads writer rows directly rather than shared cache entries.

A cache callback failure reports ``committed ... cache purge pending`` with the
database alias, image ID, rendition ID and stored name. These replacement rows
and bytes are already committed; do not delete them or regenerate the image.
Django stops later commit callbacks after a failure, so retry invalidation for
**all** renditions of the reported image on that alias, for example in
``manage.py shell`` (substitute the reported alias and synthetic example ID):

.. code-block:: python

    from wagtail.images.models import Rendition

    for rendition in Rendition.objects.using("default").filter(image_id=123):
        rendition.purge_from_cache()

Retry after restoring cache connectivity, then rerun ``sync_renditions`` to
finish any remaining images and obsolete-counterpart retirement. Inventory
alone cannot identify a pending cache purge. Library callers of
``repair_missing_rendition_files`` own the transaction and rollback receipt.
By default (publication, gallery and style-guide rendition preparation) a
purge failure is logged at ERROR with the same recovery identifiers and does
not fail the already committed caller or stop its later commit callbacks.
Passing ``strict_cache_invalidation=True`` (as ``sync_renditions`` does) raises
``RenditionCacheInvalidationError`` instead, which distinguishes
committed/cache-pending repair from a failed writer transaction. For nested transactions the outer owner must
retain the receipt until commit or rollback, since Django has no rollback hook.

Video Management
================

recalc_video_posters
--------------------

Regenerate poster images for all videos from the video files. Requires
``ffmpeg`` to be installed. The command keeps going if one video fails and
prints a final ``processed=<n> errors=<n>`` summary. It counts and scans videos
on the write database selected by Django's router for ``Video`` and publishes
posters on that same database. For a full scan, a single startup query sets the progress total
and highest primary key. The scan reads pages of up to 200 rows in primary-key
order and closes each page's cursor before generating posters. Higher IDs are
picked up on a later run.

A video counts as failed when creating its poster raises an error (for
example ``ffmpeg`` fails or is missing), when no poster results although one
is wanted (for example the video dimensions cannot be read), or when the video
cannot be saved. Videos that already have a poster, or have poster calculation
switched off, are left as they are and do not count as errors.

If at least one poster could not be recalculated, the command then exits with
``CommandError`` (non-zero status). The other videos have still been
processed and saved, so a failed run is a partial success: fix the reported
videos and run the command again. With no errors, or no videos at all, it
exits successfully. If progress, a diagnostic or the summary cannot be written
or flushed, it exits with a command error identifying the failed output and the
number of attempted and failed videos. It stops before processing another video
and keeps posters already published. The progress bar is shown on a terminal.

.. code-block:: bash

    python manage.py recalc_video_posters
    python manage.py recalc_video_posters --video 17 --video 42

Repeat ``--video ID`` to retry the IDs from a failed run. The command checks
that every selected ID exists on the write database before generating any
posters. Duplicate IDs count once. If a selected video disappears before its
page is loaded, the command reports its ID and stops. Omit the option to scan
all videos.

Media Backup and Restore
========================

These commands require both ``production`` and ``backup`` storage backends to be
configured in your ``STORAGES`` setting. ``media_missing`` needs ``backup`` only
with ``--check-backup``. See
:doc:`../reference/settings` for storage configuration details.

media_backup
------------

Copy all media files from production storage to backup storage. By default
only files not already present in the backup are copied; a file that exists
under the same path in both storages is never read or compared.

Backup skips symlinks below a local production storage root and reports
their paths and the ``skipped_links`` count, including with ``--dry-run``
and ``--refresh-changed``. See :doc:`/operations/backup`.

Every missing-object copy must be saved under exactly the requested key.
If storage returns a different key, backup and restore report both keys and
count a path error. Either key may already contain data. Inspect both before
removing a leftover or retrying the copy. Inventory paths use forward-slash separators on every platform, preserving
literal characters within storage keys.
Use storage backends that preserve requested names for backup and restore.

.. code-block:: bash

    # Copy files that are missing in the backup
    python manage.py media_backup

    # Also refresh backup copies whose content differs from production
    python manage.py media_backup --refresh-changed

Options:

``--dry-run``
    Preview missing copies. Combine with ``--refresh-changed`` to preview
    replacements too. The summary reports ``planned_copy``, ``planned_refresh``,
    ``unchanged``, ``errors`` and ``skipped_links``. See :doc:`../operations/backup` for counts and exit status.

``--refresh-changed``
    Also compare every file that exists in both storages. Outside a dry run,
    overwrite the backup copy when it differs from production. Use this after changing a
    file in place, for example with ``media_replace``: without it the backup
    keeps the bytes it copied first, and a later ``media_restore`` would bring
    back the old file.

    Files are compared by content. Different sizes mark a file as changed
    without reading it; equal sizes prove nothing, so both copies are then read
    completely and their SHA-256 digests compared. Every existing file
    with equal sizes is downloaded from both storages on each run, which
    costs time and transfer on remote storage. Unchanged files are not
    rewritten. When applying changes, staging verification reads the source again
    and reads the staged target bytes. A digest mismatch refuses publication.
    Each verification and save stream has its own 16 GiB byte ceiling
    and a 300 second deadline that grows with the object size (at most
    about 68 minutes); for save streams only the time spent opening,
    reading and positioning the stream counts, not the backend's upload work
    between reads.
    Exceeding it reports a path error. Digests also require agreement with
    the reported object size when available, except for gzip-decoded S3 or
    Google Cloud streams. A failed size lookup reports a path error.
    See :doc:`../operations/backup` for inventory limits, synchronous I/O
    limitations and the same-host publication concurrency contract.

    In write mode a changed file is first copied to a temporary key next to the target
    (``<path>.django-cast-refresh-<random>.tmp``) in the backup storage, and
    the existing backup copy is only overwritten from that complete staged
    copy. The existing copy is never deleted first. The command verifies the stage
    against the source SHA-256 digest before the final write. It attempts to remove
    failed or incomplete staging. If the final overwrite raises, returns a different
    key, or fails SHA-256 verification at the requested key, the command reports a
    path error and retains the verified stage for recovery. A backend configured to
    generate a new name on collision can leave an additional object at the reported key.
    Verified publication attempts to remove its stage. A deletion failure
    reports the leftover key as a warning while the copy still counts as
    copied or refreshed. On publication failure, cleanup attempts every
    owned staging name except the verified recovery key. Recovery and cleanup
    details are attached to the original exception before diagnostics are
    emitted. Inspect reported leftovers before removing them manually.

    The final overwrite itself is only as safe as the backup storage backend
    makes it. Object storage replaces an object atomically, so a failed
    overwrite keeps the previous object. A backend that writes in place
    (``FileSystemStorage`` with ``allow_overwrite``) can leave a partial file
    under the path if that last write fails. If the source remains available,
    rerun ``media_backup --refresh-changed`` to repair it. If the source is gone,
    open/download the reported complete recovery key through the configured
    target Storage, inspect it, and explicitly save its bytes to the intended
    destination with an overwrite-capable backend. Verify the destination
    digest before deleting the recovery key with ``Storage.delete(key)``.
    Retried commands do not automatically consume or delete older recovery keys.
    Missing-copy writes are also staged. When a write raises or final
    verification fails, their final keys and stages are cleaned under the
    same-host publisher lock; no recovery stage is kept because an ordinary
    retry copies the file again. A run that is
    killed can leave a staged ``.tmp`` key on storage. Backup and restore skip and
    report reserved media staging keys. Inspect and remove abandoned objects
    manually.

    In write mode the command prints
    ``copied=<n> refreshed=<n> unchanged=<n> errors=<n> skipped_links=<n>``. A path that cannot be
    checked, copied, compared or refreshed does not stop the run, but the
    command then exits with ``CommandError`` (a non-zero exit status). Without
    the option failed paths are also reported and processing continues.

Backup and restore reserve keys ending in
``.django-cast-refresh-<32 lowercase hexadecimal characters>.tmp`` for temporary
sync and replacement data. Backup and restore also recognize legacy
``.django-cast-replace-<32 lowercase hexadecimal characters>.tmp`` keys. Both
patterns allow Django-generated ``_<alphanumeric>`` suffixes before ``.tmp``.
For backup, restore, and replacement, a backend must return the requested staging
key, allowing Django's relative-path normalization and an alphanumeric rename
before ``.tmp`` or before the full compound extension. Publication reports any
other receipt as an error, leaves that key untouched, and attempts to clean up
the requested stage. Reserved source keys are skipped and reported by name whenever a command walks
the whole storage; ``media_restore --key`` rejects a reserved key in any letter
case before it initializes the storages. They remain on the source storage. Similar names outside this
precise pattern remain ordinary media. Inspect reported leftovers before
removing them manually.

media_missing
-------------

Find database references to missing files without changing media or records.

.. code-block:: bash

    python manage.py media_missing
    python manage.py media_missing --type audio --check-backup

By default the command checks every populated audio format, video original
and poster, and the original ``file`` of the configured Wagtail image model.
It skips empty fields and image renditions. Use ``--type audio``, ``--type video``
or ``--type image`` to reduce storage requests. The command groups references
in memory and checks each distinct key once on ``production``. For each missing
key it lists every matching model, record ID and field.

Only ``--check-backup`` requires the ``backup`` storage alias. It checks each
missing key once there and prints a POSIX shell preview command for each
hit. A local backup must hold a regular file with exactly that name and no
link below the backup root, as ``media_restore`` requires. Run the preview to verify
readability.

The summary counts distinct ``keys``, confirmed production misses (``missing``),
``backup_hits`` and ``errors``. Missing objects alone leave the exit status
zero. Invalid or reserved keys, local non-regular files, an absent local
storage directory (for example an unmounted disk) and storage exceptions
are reported as unknown on stderr. The command continues with other keys
and exits nonzero for an incomplete report. Remote backends must raise
lookup errors and return false only for absent objects.

media_restore
-------------

Restore media files from backup storage to production storage. Only files
not already present in production are copied. ``media_restore`` never
overwrites an existing production file, so it has no ``--refresh-changed``
option. When it walks the whole backup, a local backup source skips and reports
links below its configured root in both preview and restore, and the summary
includes ``skipped_links``. With ``--key``, a selected path that is a link, has
a linked parent, is not a regular file or is missing (exact spelling) counts as
an error and makes the command exit nonzero.

.. code-block:: bash

    python manage.py media_restore --dry-run
    python manage.py media_restore

Use ``--key PATH`` to select a single backup file by its exact storage-relative
name. Repeat the option for multiple files. Duplicate keys count once.
The command checks every key's syntax and rejects reserved staging names before
processing the selection. It accesses selected keys directly instead of walking
the whole backup. On a filesystem backup it reads the parent directories along
each selected path to match the exact entry names (the command needs read
permission on them), and each selected key must name a regular file.
A link at the file or in a parent directory below the backup root is an error.
A missing backup key counts as an error even if production has
the file. Other valid keys are still processed.

Without a selection, the dry run lists the backup and checks which files exist in production. It
reads each missing file from backup to verify readability and counts it as
``planned``. Existing files count as ``unchanged``. Reserved staging keys are
skipped. Neither storage is modified. An incomplete listing or a failed check
returns a nonzero exit status with partial counts. A subsequent restore checks
the current inventory again. A concurrent media publisher holding the local
publication lock causes a check to fail. Retry after the publisher finishes.

media_replace
-------------

Replace specific files on production storage with versions from the local
filesystem. Useful when you have a better-compressed version of a video
but want to keep the same filename. Requires configured ``production`` and
``backup`` storage backends.

.. code-block:: bash

    # Preview without writing anything
    python manage.py media_replace path/to/video1.mp4 --dry-run

    # Replace after explicit confirmation
    python manage.py media_replace path/to/video1.mp4 path/to/video2.mp4 --yes

Arguments:

``paths``
    One or more file paths to replace on production storage.

Options:

``--dry-run``
    Preview replacements without writing to production storage.

``--yes``
    Confirm destructive writes. Without this flag, the command prints the
    planned replacements and exits with ``CommandError`` if any real changes
    would have been made.

The command prints summary counters in the form
``planned=<n> replaced=<n> skipped=<n> errors=<n>``. Missing local files are
reported as skipped. Replacement files are staged to a temporary production
key before the target path is written. Replacement and sync share the reserved
``.django-cast-refresh-<32 lowercase hexadecimal characters>.tmp`` suffix
described above. Backup and restore inventory also skips legacy
``.django-cast-replace-<32 lowercase hexadecimal characters>.tmp`` keys and
reports the excluded keys on stderr. The command verifies the staged bytes against the local file
and reopens the requested target to verify its bytes before counting a replacement.
Each SHA-256 read uses the same 16 GiB ceiling and size-scaled deadline as
media backup. The returned name must match the requested path after normalizing
separators and redundant dot components. If storage returns another key, the
command reports both names and leaves the returned key in place for inspection.
This applies to both new and existing targets.

A replacement error leaves the remaining paths eligible for processing. If
publication fails after staging, including on cancellation, a different returned
key, or a failed content check, the command reports the verified staging key.
Inspect that key before retrying or deleting it manually. If storage renames a
staging write after a collision, the warning identifies the originally requested
staging key for inspection. Another writer may own that key. The command checks
and writes the staging key with normalized separators. It cleans up a staging
file only after storage returned a name it owns. If the staging save fails or
returns an unowned name, the requested staging key is left in place and reported
because it may hold a partial write or another writer's object. Inspect it before
deleting it. Cleanup failures are reported separately. After printing the summary, the
command exits with ``CommandError`` (a non-zero exit status) when at least one
replacement failed, even if others succeeded, so automation can detect a
partial run. Skipped paths and ``--dry-run`` do not affect the exit status.

media_sizes
-----------

Report usage on the configured ``production`` storage backend, including nested
directories. By default the command lists each path and its size in MiB.
Use ``--summary-only`` to print just the four category totals and the grand
total. Each total includes its size in MiB (1 MiB = 1,048,576 bytes) and its
exact byte count.

Use ``--top N`` with a positive integer to list up to N objects by descending
byte size, with equal sizes ordered by ascending storage path. The totals cover
all objects. Both the ranking and the totals appear after the scan completes.
``--top`` and ``--summary-only`` cannot be combined; the command fails with an
error before reading storage.

.. code-block:: bash

    python manage.py media_sizes --summary-only
    python manage.py media_sizes --top 10 --prefix audio/2026

Use ``--prefix DIR`` in any mode to start the scan at a storage-relative
directory. For example, ``audio/2026`` includes its descendants and excludes
its sibling ``audio/20260``. The output names the selected directory before
the totals. Separate components with a single forward slash and omit leading
and trailing slashes. Scoped filesystem scans skip symlinked files, directory
symlinks and junctions, so linked objects outside the directory are not
counted.

Zero totals mean that no bytes were counted under the selected directory. A
directory that does not exist also reports zero totals: on Django's
``FileSystemStorage`` ``media_sizes`` treats a missing directory as an empty
selection, and object stores such as django-storages S3 return an empty
listing for an unknown prefix. Check the spelling of the directory before
reading zero totals as "no media". Any other lookup error, such as a denied
permission or a file in place of a parent directory, ends the report without
totals.

The categories use case-insensitive file extensions:

- audio: Cast podcast formats (``.mp3``, ``.m4a``, ``.oga``, ``.opus``)
- video: ``.mov``, ``.mp4``
- image: ``.jpg``, ``.jpeg``, ``.png``
- misc: everything else

The command reads only directory listings and byte sizes. An incomplete
inventory fails the command before it prints totals. An empty store reports
zero for every total.

media_stale
-----------

Find media files in production storage that are not referenced by any
database record. The command checks paths referenced by image, video,
audio, transcript and contributor voice-reference records before classifying
anything as stale. For django-cast models, this scan reads only the stored
file-name columns. For Wagtail images, it scans every file column of both the
configured and standard original and rendition models. Each distinct model is queried once
per distinct read or write database, regardless of the number of images.
Immediately before deletion, the command rechecks references on each model's
read and write databases so a lagging replica cannot hide a new reference. Only known
django-cast/Wagtail-managed media prefixes are eligible for stale reporting
or deletion, so unrelated objects in the same
storage backend are ignored by default. Leftover uploads of the removed
``File`` model under ``cast_files/`` are no longer reported.
Requires configured ``production`` and ``backup`` storage backends.

.. warning::

    The command knows only the database of its own site. If several sites keep their
    media in the same place, ``--delete`` removes the files of all the others. Give each
    site a directory of its own: ``location`` of the storage backend, ``AWS_LOCATION``
    for S3. Do it before the first upload: later it means moving the files, and their addresses
    change, also those that podcast apps have stored.

.. code-block:: bash

    # Show stale files
    python manage.py media_stale

    # Preview stale video files
    python manage.py media_stale --prefix cast_videos

    # Show and delete stale files
    python manage.py media_stale --delete

Options:

``--prefix DIRECTORY``
    List only this managed storage directory and its descendants. Both the
    reported size and ``--delete`` apply to that selection. See ``--help`` for
    the available directory names. Omit the option for a full inventory.
    On filesystem storage the directory must exist on disk with exactly this
    name, so a storage subclass must not rename directories, and the command
    needs read access to the storage root. A directory that does not exist yet
    selects nothing.

``--delete``
    Delete the stale files under managed media prefixes instead of only listing
    them.

Only files at least ``CAST_MEDIA_STALE_MIN_AGE_DAYS`` old (default: 7 days)
are candidates. The command uses the newest available storage modification or
creation timestamp. If modification timestamps are explicitly unsupported
(``NotImplementedError``), a creation timestamp alone can establish age. A failed
modification lookup or missing modification value leaves the file untouched
and reports its age as unknown, even if the creation timestamp is old.
Naive timestamps use the Django default timezone.
The setting must be a non-negative integer; ``0`` removes the age delay.
The age boundary is inclusive. The command completes the storage listing
before requesting sizes and only requests sizes for stale candidates.
An incomplete listing aborts the command before any deletion.
Configure the age setting in your project settings::

    CAST_MEDIA_STALE_MIN_AGE_DAYS = 7

Listing remains the default dry run. Before each deletion, the command checks
age again and queries the database for current references. On filesystem
storage this recheck streams file-name columns for each candidate, so large
deletions can take longer. It compares filesystem device and inode numbers
to preserve files referenced through another name inside the production
storage. Files of separate storages, such as private transcript storage, are
not inventoried; do not link them into the managed media directories. The inventory skips
directory symlinks and Windows junctions. Keep the directory layout stable during inventory and deletion,
including on Windows and when using a filesystem storage subclass. On
POSIX, the standard filesystem backend also verifies the candidate's identity
through its open parent directory immediately before unlinking it. Other storage backends
use exact file names. Files that
became referenced are skipped. No database rows are deleted. This reduces the
race window but cannot make a storage deletion atomic with a concurrent upload
or database write; schedule cleanup when uploads are quiet and retain backups.

Reserved refresh and legacy replacement staging keys are kept and reported
by name. Inspect these keys before removing them manually.

The command prints candidate paths, their total size in MB, and counts for
``candidates``, ``deleted``, ``skipped-reserved``, ``skipped-too-young`` (including
unknown ages), and ``skipped-newly-referenced``. The last count applies when using
``--delete``.

Reference Site
==============

These commands operate on whatever Django project settings module is active.
The examples below use a generic project ``manage.py``. When working in the
django-cast repository itself, use ``uv run python example/manage.py ...`` or
the ``just ensure-reference-site`` / ``just styleguide-prefetch`` wrappers,
because the repository root ``manage.py`` defaults to ``tests.settings``.

ensure_reference_site
---------------------

Create or update a reference site with demo blog and podcast content.
Useful for testing themes and development.

.. code-block:: bash

    # Create with default theme
    python manage.py ensure_reference_site

    # Create with a specific theme
    python manage.py ensure_reference_site --theme bootstrap5

    # Pull real media from production for realistic demos
    python manage.py ensure_reference_site --remote-media

    # Delete and recreate from scratch
    python manage.py ensure_reference_site --reset

    # Also generate image renditions
    python manage.py ensure_reference_site --with-renditions

Options:

``--theme SLUG``
    Theme slug to use. Defaults to the first available styleguide theme
    (preferring bootstrap5, bootstrap4, plain in that order).

``--remote-media``
    Pull real images and audio from production URLs configured via
    ``CAST_STYLEGUIDE_*`` settings for better-looking demos.

``--reset``
    Replace only the designated ``styleguide-blog`` and ``styleguide-podcast``
    roots directly below the selected Site's root page, including their descendants.
    The selected Site is the first Site, as in the styleguide builder. Each existing
    root must have the expected page type and belong to the ``styleguide`` seed user;
    duplicate roots, another owner or a different page type cause refusal before
    any media is prepared or any page is deleted. Matching slugs elsewhere in the
    page tree are preserved and are not reused by the builder.

    Media (including any remote fetch) is prepared and committed before the page
    transaction starts, so no page locks are held during remote downloads. Root
    checks, deletion, content creation and context preparation share one database
    transaction: a failed rebuild restores the old reference pages and their
    identities. Content creation and context preparation still write to storage
    inside that transaction (the Podlove transcript file and, with
    ``--with-renditions``, image renditions).
    Prepared media rows and files stay in place after a failed rebuild; storage
    side effects are not undone.

``--with-renditions``
    Generate missing preview gallery renditions for this invocation.

Without these flags, the command uses the configured remote-media and rendition
settings.

On success, the command prints the resolved blog and podcast URLs plus a post
count summary scoped to the created reference blog.

Reference seed concurrency
~~~~~~~~~~~~~~~~~~~~~~~~~~

The styleguide view and ``ensure_reference_site`` reserve the stable Wagtail
root row before looking up or creating reference pages. This also obtains the
SQLite writer reservation before any seed read snapshot; PostgreSQL writers
serialize on the same root. Reset rechecks ownership after admission. User
setup uses a separate short reservation; remote downloads and media preparation
run before the page transaction and hold no seed writer lock.


styleguide_prefetch
-------------------

Prefetch styleguide demo data and optionally build gallery renditions.

.. code-block:: bash

    python manage.py styleguide_prefetch
    python manage.py styleguide_prefetch --theme bootstrap5 --with-renditions

Options:

``--theme SLUG``
    Theme slug to render for. Defaults to the first available styleguide
    theme (preferring bootstrap5, bootstrap4, plain in that order).

``--with-renditions``
    Generate missing preview gallery renditions for this invocation. An
    invocation without the flag and ordinary styleguide requests use their
    configured ``CAST_STYLEGUIDE_GENERATE_RENDITIONS`` value, including while
    the command is running.

On success, the command prints ``Styleguide prefetch complete for theme
'<theme>'``.
