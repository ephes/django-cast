# Refactoring plan, December 2026

Date: 2026-12-22, written against `develop` at `5b609cfe`.

Status: done; every step below is implemented. "Why it stops here" names what is left.

This plan takes up the structural findings of
[backlog/2026-09-15-architecture-review.md](../../backlog/2026-09-15-architecture-review.md) that were still open
(finding ids such as V3 refer to that note). It changes structure only.

## Rules

- Behaviour stays the same: import paths used by sites and themes, settings, template names and contexts, URLs,
  signals, task paths, response bodies. No schema change and no migration.
- A name that moves stays importable from its old module when it is part of the documented surface or sibling
  repositories import it.
- Every step first pins today's behaviour with tests where they are missing, then moves code, and can be shipped on
  its own.
- A step is worth doing when afterwards one responsibility has one home, or a duplicate is gone. Shorter files alone
  are no reason.

## Current state

What makes changes expensive today, from reading the code and `git log` since September:

| Finding | Evidence |
|---|---|
| Posts and episodes have copied create and update endpoints in the editor API (V3) | `api/editor/views.py`; 20 commits since mid-September, most had to change both copies |
| Public transcript delivery, storage error handling and the transcript admin share one module (V10) | `views/transcript.py`, 1123 lines, 33 commits, the most changed Python file |
| Comments are posted through two copies of the same security-relevant sequence (V11) | `comments/views.py`: author defaults, moderation signal, row locks and parent checks exist twice |
| The styleguide view also seeds pages and downloads remote media (V8, X6) | `views/styleguide.py`, 1828 lines; two management commands import private view functions |
| The editor API and the legacy API import each other, permission policies are built in seven modules (V4, V5) | `api/views.py`, `api/editor/media.py`, `forms.py`, `wagtail_hooks.py`, `views/voxhelm.py`, `views/video.py` |
| Feed querysets exist twice (V6), next to feed code nothing calls (V7) | `feeds.py`, `models/repository/contexts.py` |
| The fallback to a `plain` template is written three times (X5) | `views/transcript.py`, `views/gallery.py`, `views/feed.py` |
| Facet filtering exists four times and counting three times (V9), and the copies had drifted on early years | `filters.py`, `modal_facet_counts.py`, `search_suggestions.py`, `api/serializers.py` |
| A form decides the review state of speaker mappings (V12) | `forms.py`, `SpeakerContributorMappingForm.save` |

## Steps

Most valuable first: code that changes often and where a missed copy is a defect comes before code that is only long.

| Step | Result | Status |
|---|---|---|
| 1 | One draft workflow for posts and episodes; permission policies and API pagination have one home each | done |
| 2 | Public transcript documents have their own module with one read, map and sanitize path per format; one template fallback | done |
| 3 | One way to admit and save a comment, used by the Ajax view and the stock view | done |
| 4 | One queryset per feed type, dead branches gone | done |
| 5 | The styleguide is a package: page scraping, remote media, theme choice, seeding, context; the view only admits and renders | done |
| 6 | Editor decisions on speaker names are stored next to the sync that makes them stale again, not in the form | done |
| 7 | A facet has one filter and one count, used by the filter form, the facet counts API, the modal and the search suggestions | done |

## Left alone

- **Scope errors of the legacy media endpoints** (rest of V4): the body would change for clients.
- **The serialize/deserialize round trip of the read models** (D5): keeping or dropping `CAST_REPOSITORY` is a product
  decision, not a refactoring.
- **A shared media base model** (D9) and moving `get_context` off the page models (D2, D3): themes and sites override
  or call these, and the current code causes few changes.
- **Open owner decisions** (what happens to media when a user is deleted, public speaker names after withdrawal or
  rename, voice samples after an audio swap): not anticipated here.

## Why it stops here

What remains is either cohesive already or would only move code:

- `management/commands/storage_backend.py` (614 lines, changed often) is one responsibility, publishing media files
  safely between two storages. It sits oddly among the commands, but moving it changes no reason to touch it.
- `models/pages.py`, `transcripts/glossary.py` and `transcripts/corrections.py` are long, not mixed. What could leave
  the page models (D2, D3) is API for themes and sites.
- `views/transcript.py` now holds only the transcript admin. Its edit view dispatches five form actions, one function
  each.

The next step with a clear gain is the decision on `CAST_REPOSITORY` (D5): without the second repository mode, the
`create_from_*` pairs and the serialize/deserialize round trip could go.
