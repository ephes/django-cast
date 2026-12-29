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

django-cast has no backup command for media files. Use the tools of your storage
provider or a sync tool such as `rclone <https://rclone.org/>`_, and run it on a
schedule. With an rclone remote ``media`` for the bucket of your media files and a
remote ``backup`` for the copy:

.. code-block:: bash

    # Back up new and changed files, and keep files deleted from the media storage
    rclone copy media:my-bucket backup:my-media

    # Restore a single file
    rclone copyto backup:my-media/cast_audio/episode-42.mp3 media:my-bucket/cast_audio/episode-42.mp3

Files on the local filesystem work the same way, with a path in place of the remote.
Check that the backup job succeeds and try a restore from time to time.

Back up private media as well (see ``cast_private_media`` and
``cast_voice_references`` in :doc:`/reference/settings`) and keep that copy private.

If media files are missing, this read-only command lists their storage keys and
the database records that use them:

.. code-block:: bash

    python manage.py media_missing --type audio

If the copy can be reached through a ``backup`` alias in ``STORAGES``, add
``--check-backup`` to see which of the missing files it holds. See the
:ref:`media management commands <cast_management_commands>`.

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
