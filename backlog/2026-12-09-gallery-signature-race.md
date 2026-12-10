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

## Design sketch: image rows first (2026-12-10, not implemented)

Goal: the gallery IDs that `pre_clear`/`pre_delete` read must be the galleries whose memberships
the following DELETE removes. Idea: on PostgreSQL every membership change first locks all image rows
it will touch, in one statement in ascending primary-key order, then touches through rows, then locks
the affected galleries once, in ascending order, for the whole operation.
`get_or_create_galleries()` already starts this way (`FOR NO KEY UPDATE` on its images).

- Reverse clear and image delete take `FOR UPDATE` on the image rows before reading their galleries.
  That mode conflicts with `FOR KEY SHARE`, so an add of such an image that has not committed yet
  finishes first and is then part of the read; a later add waits until the clear or delete commits.
- Adds, removes and forward clears take `FOR KEY SHARE` on their image rows before touching the
  through table. The deferred foreign-key check at commit needs the same lock, so it no longer
  waits there for the first time; that removes the cycle with `set(..., clear=True)` that sank the
  earlier attempt (it deleted the old row first and waited for the image only at commit).
- A clear takes no second lock statement on the through rows, so the "add committed between the
  two lock statements" window does not arise.
- A forward clear (and the clear inside `set(..., clear=True)`) deletes only the images it locked
  (`remove(*locked_ids)` instead of `clear()`), so its DELETE cannot remove a membership whose image
  it never locked. That makes the clear a snapshot ("remove what was there when I read"), not a
  serializable clear: if the gallery holds A and `add(A, B)` commits in between, the result is B
  alone, which matches neither serial order. The guarantee is only that the signature matches the
  committed rows, because the refresh reads them under the gallery lock.
- Multi-step changes need the whole image set up front. `set()` runs a clear or remove and then an
  add; m2m signals do not see the new IDs before the first step. If the old images are locked in
  `pre_clear` and the new ones only in `pre_add`, a bulk delete that locks a new image with a lower
  key and then waits for an old one forms a cycle. So `set()` (and any other multi-step change) has
  to go through a Cast helper that locks old and new images together first; signal handlers alone
  are not enough, and writes that bypass the helper or the m2m signals (raw `bulk_create` on the
  through model) are outside the guarantee.
- Deletes: Django's `Collector.delete()` sends `pre_delete` in ascending primary-key order per model,
  so the image locks of one deletion are already ordered. The gallery refresh is not: today each
  `post_delete` sorts only its own image's galleries, so two bulk deletes with shared galleries can
  lock them in opposite orders (this also applies to the current code). Collect the affected
  galleries of the whole deletion and refresh them once, ascending, after the last membership delete.

To check before implementing: the two-connection oracle for clear and delete (open window), deadlock
oracles for `set()` with and without `clear=True` against a reverse clear and against a bulk image
delete (new image with a lower key than the old one), a bulk image delete against
`gallery.images.clear()` while `add(A, B)` to that gallery (holding A) commits between the clear's read and its DELETE,
and two bulk deletes with shared galleries. SQLite needs nothing new: its
database write lock already serializes writers.
