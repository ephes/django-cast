######
Backup
######

***********************
Database Backup/Restore
***********************

There's no unified way to backup and restore a database. For my personal projects
I use ansible playbooks like this:

* `backup <https://github.com/ephes/homepage/blob/main/deploy/backup_database.yml>`_
* `restore <https://github.com/ephes/homepage/blob/main/deploy/restore_database.yml>`_

It would be nice to be able to fetch all the relevant database contents by just
reading from the cast REST-api and recreate the contents by just writing to
another cast REST-api. This would make it possible to backup and restore really
easy. But for now you have to do something database specific.

Howto Restore a Database
========================

Use the database-native restore tooling or the backup/restore playbooks maintained
by your deployment project. Fetch the backup with that project's documented
procedure, verify it against a disposable local database, and select the intended
target explicitly before restoring. The old repository-specific
``production-db-to-local`` helper is no longer provided.

********************
Media Backup/Restore
********************

Backup and restore are supported by the `media_backup` and `media_restore`
:ref:`management commands <cast_management_commands>`.

When both storage aliases use local filesystems, configure ``production`` and
``backup`` with separate directories. Neither directory may contain the other,
including through a symlink. Both commands check this before listing or
reading any files, including previews and restores with ``--key``.

``media_backup`` only copies files that are missing in the backup. After
replacing a file in place (``media_replace``), run
``media_backup --refresh-changed`` so the backup does not keep the old bytes
under the same path.

Run ``media_backup --dry-run`` to count readable production files missing in the
backup (``planned_copy``). Existing backup paths count as ``unchanged``.
Add ``--refresh-changed`` to count differing copies as ``planned_refresh``.
Different sizes prove a change immediately. Otherwise the comparison reads
both objects, which can incur transfer costs. The preview writes no media
and describes the files at the time of inspection. If a check fails, the
command reports the error, prints partial counts including ``errors``, and
exits with a nonzero status.

Schedule refresh previews outside active backup and restore runs on the same
host. The preview holds the shared publication lock while comparing each
existing pair, including while reading both files. A concurrent command that
needs the lock during that comparison can report a conflict on an unrelated
path.

When copying, both commands report ``copied``, ``refreshed``, ``unchanged``, ``errors`` and ``skipped_links``
counts and continue processing independent paths after a file error.
``media_restore --dry-run`` copies nothing and reports ``planned``,
``unchanged``, ``errors`` and ``skipped_links`` instead: ``planned`` counts readable backup files
missing in production, each path once. Any failed
path causes a nonzero command exit, including default backup and restore.
Successful sibling copies remain available. Restore still copies missing paths
only and never overwrites existing production files.

For a local filesystem source, both commands start at the configured storage
root, which may itself be a symbolic link. When they walk the whole storage, they skip linked files and
entire linked directories, including links pointing back into the media tree.
Each skipped entry appears on stderr and increments ``skipped_links`` once in
the summary, including during preview and refresh. To include media kept in a
linked directory, back up its real location separately. Keep the directory
layout stable during sync, especially on Windows and with custom filesystem
storage methods, which check path components before calling the backend.
On Windows all reparse points are skipped, including cloud placeholders.

If you do not know the key, start with the episode's audio record ID and
look for it in the report from this read-only check.

.. code-block:: bash

    python manage.py media_missing --type audio --check-backup

Check the model, ID and format listed under the missing key. If several
records share it, one restore covers them all. A backup hit prints a
``media_restore --dry-run`` command. If the backup also lacks the key,
locate another copy. Resolve any unknown results and repeat the check
before relying on the report.

To recover one missing episode, use its exact storage key for both commands:

.. code-block:: bash

    python manage.py media_restore --dry-run --key 'cast_audio/episode-42.mp3'
    python manage.py media_restore --key 'cast_audio/episode-42.mp3'

The preview reports ``planned=1`` when the backup is readable and the production
file is missing. Repeat ``--key`` to select more files in the same run. A
selected key must name a regular backup file: a link in the key's path, a
missing key or a reserved staging key (in any letter case) counts as an error
and makes the command exit nonzero instead of increasing ``skipped_links``.

Storage inventories must list direct child names, never absolute paths, parent
components, embedded separators, drive syntax or NULs. Unicode child names are
supported. Backup/restore refuse an unsafe listing before copying its files.
Traversal is iterative and limited to 64 levels below the starting prefix,
10,000 directories (including that prefix), and 1,000,000 file entries. Duplicate
directory prefixes are refused. Exceeding a limit reports an incomplete inventory
and a nonzero exit; files already copied remain intact. These are finite safety
ceilings, not an assurance that a backend's individual ``listdir`` call cannot
block or allocate a large response. Colons are accepted in names (they are
ordinary in POSIX file names and S3 keys) except on Windows. ``media_stale`` uses the same bounded walker
and refuses an unsafe inventory before deleting files.

Missing copies now use the same owned temporary staging as refreshes. A failed
staging save removes both the requested and any returned temporary key; a failed
final save for a previously absent target also removes that invocation's partial
final key, allowing an ordinary retry. A final save that returns a different key
is not cleaned up: verify or repair the object at the requested key before
retrying, because an ordinary run counts an existing key as unchanged
(``media_backup --refresh-changed`` compares it). Cleanup errors remain visible alongside
the original failure. An existing staging name is a conflict and is never
removed. A killed process can still leave scratch/partial keys: inspect these
before retrying; this is exception recovery, not a crash transaction.

Publication uses a nonblocking OS file lock shared by cooperating backup/restore
invocations on the same host, OS user and temporary directory (``TMPDIR``). The
lock file lives in an owner-only directory ``django-cast-media-sync-uid-<uid>``
inside the temporary directory and is opened without following symlinks; a
directory that is not private to the current user is refused rather than used.
A competing invocation reports a publication conflict; rerun it after the active
writer finishes. The lock is released on process exit; its file is retained to
keep the lock identity stable. All media publications share this lock, including
different keys. Existence checks and unchanged decisions also hold the lock,
so they cannot count another sync's in-flight partial key as complete.
Source, staged bytes and target content are checked again before
publication; a changed source or target is refused, retaining the newer target.
Concurrent source writers must use atomic replacement and leave the source
stable through publication. These checks cannot provide backend compare-and-swap.

Do not run publishers from other hosts, users or isolated temporary directories,
or write directly to the target, during sync. Django's generic storage API has
no conditional final save; such writers are outside the lock's guarantee,
including recovery of a failed missing-copy save. Cross-host publication needs
backend-specific conditional writes and is unsupported. Existing-file final
write failures remain backend-dependent as described in the command reference.

Each read for comparison, verification and transfer to ``Storage.save()`` has
its own byte ceiling of 16 GiB and a deadline of 300 seconds, extended for large
objects to their reported size at 4 MiB/s (at most the time 16 GiB takes at that
rate, about 68 minutes). Missing copies are subject to the same
per-read ceilings, since they are staged and verified like refreshes. Reads
request at most 1 MiB (or the remaining budget plus one overflow byte).
Oversized, growing or delayed streams can exhaust the budget during
comparison, verification or transfer and cause an explicit path error. A
digest is only accepted if the complete stream's byte count matches the
size reported by storage when available. Backends without size metadata
(``size()`` raises ``NotImplementedError``) still use bounded reads; any
other size lookup failure refuses the path. Streams that decode a
gzip-encoded object also skip the extent check, since their reported size is
the encoded length: django-storages S3 files (``obj``) on a storage with
``gzip`` enabled, and Google Cloud files (``blob``), which are always decoded
on download. Other backends must report the size of the bytes they return. A refused comparison never counts as unchanged.
The deadline is checked around synchronous reads; configure backend I/O timeouts
as well, since Python cannot interrupt an individual blocked storage call.
Save reads use the same byte ceiling and size-scaled time allowance for both
source-to-stage and stage-to-final transfers, but only the time spent opening
the stream and inside its reads, seeks and position queries is charged. Upload work a backend does between
reads (for example multipart parts or a spooled upload) is not limited, so a
slow uplink does not fail a large transfer; configure backend upload timeouts
for that.

Before dropping the stage, backup and restore hash the final key after a
same-name save. A failed final refresh can leave partial destination bytes.
If a refresh's final overwrite raises, returns a different key, or its saved object is unreadable
or differs from its stage, the command reports an error and retains a
SHA-256-verified complete recovery copy at its exact reserved
``.django-cast-refresh-<random>.tmp`` key. Backup and restore skip
these keys. Retry with the original source when available; otherwise inspect
and explicitly recover from the reported key, verify the destination, and
delete the key manually. See :doc:`/reference/management-commands` for details.
If a final save returns a different key, inspect both the requested and returned
keys before retrying backup or restore. The returned key may belong to another
object or contain a newly generated copy. The command leaves both keys in place.
For a missing copy it cleans up its own staging files unless named by the receipt.
If a missing copy's final save raises or its same-name verification fails,
the command also cleans up the unverified final key.

Once we have a unified way to backup and restore the database, we can also
integrate the media backup and restore into a single command.

****************************
Transcript previous versions
****************************

``Transcript.previous_version`` is a single private JSON bundle with embedded
file bytes and editorial speaker mappings. Include ``CAST_PRIVATE_MEDIA_ROOT``
or the configured private storage in backups. The admin swaps this bundle with
the current version on restore; it is not an archive of every revision and does
not replace normal database/media backups. Delete the transcript to remove its
previous-version bundle. Never expose private storage through the media server.

Previous-version capture admits at most 10 MiB per artifact and 30 MiB of raw
file bytes in total across public artifacts and private sidecars. Reads remain
bounded if a stored file grows. The complete JSON bundle, including base64 and
mapping metadata, must fit within 42 MiB. Replacement refuses before changing
current files if these limits are exceeded or storage is unavailable; the
transcript edit view shows the refusal as a form error. Only
``FileNotFoundError`` permits omitting a missing artifact from the backup; a
restored version clears fields for those omitted files.

Restore reserves the transcript row before selecting and reading its backup.
A stale editor cannot restore an obsolete backup generation. JSON admission
rejects repeated members, excessive nesting, unsupported schema versions,
invalid file bytes and invalid or duplicate speaker mappings before staging
files or deleting mappings. Version-1 bundles remain supported; deleted
contributors are restored as mappings needing review. Interrupted capture or
restore removes owned staged files while preserving the original failure.

Backup deletion runs after the database commit. If storage deletion fails, the
transcript remains deleted and the request succeeds; the ``cast.receivers``
logger records the exact ``recovery storage key``. Retain that log and retry
removing only that key from the configured private storage after recovery.
