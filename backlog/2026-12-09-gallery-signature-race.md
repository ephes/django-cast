# Concurrent gallery membership/signature publication (2026-12-09)

Closes the BACKLOG item "Verify concurrent gallery membership/signature publication on PostgreSQL".

## Oracle

`tests/gallery_database_test.py::test_concurrent_gallery_membership_changes_publish_committed_signature`
uses two committed connections. The first add/remove (forward through `Gallery.images`
or reverse through `Image.gallery_set`) pauses right after its membership read; a second
connection then adds or removes another image of the same gallery; the first is released.
After both commits the stored signature must equal `Gallery.build_signature()` of the
committed through-table rows, and `get_or_create_gallery()` must return the same gallery.
The test skips on SQLite, which serializes writers on its database lock.

## Evidence

Before the fix, on an isolated PostgreSQL 17 cluster, all six variants failed: the
paused change committed the signature of its stale membership read over the
competing change's signature.

```
CAST_TEST_DB_ENGINE=django.db.backends.postgresql uv run pytest -p tests.postgres_check \
    tests/gallery_database_test.py -k concurrent
6 failed  (signature != build_signature(committed))
```

## Fix

`Gallery.refresh_signature()` and the batched reverse/delete refresh lock the gallery
rows (`SELECT ... FOR NO KEY UPDATE` on PostgreSQL, ascending primary keys) before
reading memberships. The later reader waits for the earlier transaction and then reads
the committed set. `NO KEY UPDATE` does not conflict with the key-share locks that
through-table inserts take on the gallery row (at commit; the foreign keys are deferred).
The oracle waits until `pg_blocking_pids()` shows the competing change waiting for the
paused one before releasing it, so it cannot pass with the lock removed. After the fix it
passes. The gallery, media-relation and publication-lock suites also pass on
PostgreSQL. The test runs in the `postgres` tox environment.

## Open: reverse clear and image delete

Review found a second window: `image.gallery_set.clear()` and image deletion cache the
image's gallery IDs (`pre_clear`/`pre_delete`) before the DELETE of its memberships. An add
of that image to another gallery that commits in between is deleted by that DELETE (READ
COMMITTED takes a new snapshot), but that gallery is not refreshed, so its signature keeps
the removed image. A two-connection oracle reproduced this for clear and delete.

Locking the image row `FOR UPDATE` before the read closed it, but Django's PostgreSQL
foreign keys are `DEFERRABLE INITIALLY DEFERRED`: a concurrent `set(..., clear=True)` deletes
the old (gallery, image) row and waits for the image row only at commit, a deadlock cycle.
Locking the membership rows first removed that cycle but left others (an add committed
between the two lock statements; bulk image deletes, whose `pre_delete` handlers all run
before the through rows are deleted, against `gallery.images.clear()`). Both locks were
dropped to keep this change free of new deadlocks; the window is tracked in `BACKLOG.md`.
