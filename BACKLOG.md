# Backlog

This is the canonical planning backlog for django-cast. Keep it small and actionable.

- Use this file as the index for planned and future work.
- Put larger feature notes in `backlog/*.md` and link them from here.
- Design documents that precede a larger change live in `docs/design/*.md` and are linked from here.
- Keep README and docs backlog references as links to this file instead of maintaining separate planned-work lists.
- When docs mention future behavior, add or update the matching entry here.
- Do not keep a separate done list. Completed user-facing work belongs in the current release notes under
  `docs/releases/`; implementation history belongs in git. Dated records of finished work
  remain in `backlog/` without entries here.
- Use `Depends on` for blocking relationships and `Related to` for non-blocking cross-links.
- GitHub issues are optional for public coordination, but local planning starts here.

## Later

- [ ] Newsletter follow-ups
  - The newsletter (signup with double opt-in, one-click unsubscribe, send task, Wagtail integration) is
    implemented; see `docs/features/newsletter.rst` and the 0.2.71 release notes.
  - Open: newsletter shells for the theme repos (`cast-bootstrap5`, `cast-vue`; they use the standalone page until
    then), an admin overview of all mailings, and optional bounce handling beyond the `block_address` hook.
  - Related to: integration in the consumer sites (homepage, python-podcast), which is tracked outside this repo.

- [ ] Keep the public Wagtail v2 read API through Wagtail 8.2 and 9
  - Production v2 surface: `wagtail.api.v2` in `CAST_APPS` (`src/cast/apps.py`) and, in `src/cast/api/views.py`,
    `FilteredPagesAPIViewSet` (on `PagesAPIViewSet`, with a replacement for v2's `SearchFilter` so Cast's post filter
    keeps the search for `WagtailPagination`), `CastImagesAPIViewSet` (on the images v2 viewset) and the
    `WagtailAPIRouter` mounted as `cast:api:wagtail` (`/api/wagtail/pages/`, `/api/wagtail/images/`).
  - Public contract: themes such as cast-vue request `type`, `child_of`, `fields`, `order`, `offset`/`limit` and
    `use_post_filter` with the `PostFilterset` facets, and page through `meta.total_count`. Facet counts come from
    Cast's own `cast:api:facet-counts-detail` endpoint with the same filter parameters; `api_root` advertises `pages`
    and `facet_counts`. Pinned by `tests/api/wagtail_v2_contract_test.py`.
  - Not a replacement: the v3 work in
    [backlog/2026-09-08-wagtail-v3-editor-api.md](backlog/2026-09-08-wagtail-v3-editor-api.md) is an isolated editor
    experiment mounted only in test settings. It serves no public reads; do not retire v2 because of it.
  - Wagtail 8.2: add a tox environment once it is released and run the contract test and the pages, facet and images
    API tests with `RemovedInWagtail90Warning` and `RemovedInWagtail100Warning` as errors. Wagtail 8.1 emits neither
    on these paths (checked 2026-12-09).
  - Wagtail 9: the dependency pin stays `<9` until this is settled. Widen it only when v2 still exists there or a
    Cast-owned read endpoint keeps the same response shape, pagination and filter parameters.
  - Done when: Wagtail 9 support is decided with the contract test green, or the public read API has moved to a
    Cast-owned endpoint with the same contract.

- [ ] Complete external browser/PostgreSQL acceptance from rounds 91 and 97
  - Integration is finished; the handoffs still record sandbox-blocked browser and PostgreSQL checks.
  - Run the two-editor comment journey and the publication/comment locking checks outside the sandbox.
  - Evidence: [round 91](backlog/2026-11-14-round91-recoverable-edits.md) and
    [round 97](backlog/2026-11-15-scout-round97.md).
  - Done when: both checks pass and their acceptance is recorded.

- [ ] Verify concurrent gallery membership/signature publication on PostgreSQL
  - Round 89's mutation-database isolation fix is implemented. The separate
    publication-race oracle remains pending because the local PostgreSQL bootstrap
    cannot allocate shared memory in the restricted worker environment.
  - Scope: pause one add/remove after its membership read, complete a competing
    mutation/signature refresh, then release it; the final digest must match the
    committed through-table set and canonical lookup must return the correct set.
  - Add a real two-connection barrier test first; introduce shared gallery row
    locking only if that oracle demonstrates stale publication.

- [ ] Transcript glossary, slice 2: LLM proposals via Voxhelm (on hold)
  - Spec: [backlog/2026-10-15-transcript-glossary.md](backlog/2026-10-15-transcript-glossary.md)
  - Slice 1 is implemented and verified on Django Chat staging (2026-10-16): contributor variants, show glossary
    snippet, show-note proposals (including struct-block link lists), corrections sidecar applied to
    Podlove/DOTe/WebVTT, review UI; 70 of 92 contributor and show-note occurrences, 0 wrong automatic replacements.
  - Slice 2 failed its offline gate (precision 58 to 63 % against >= 70 %, also after one prompt iteration on
    held-out episodes; see the spec's "Slice 2 offline gate"). Re-measure with the same setup when a new model or
    an audio-based re-check of candidate spans is available.

- [ ] Local authoring and sync workflow
  - Design record:
    [backlog/2026-07-09-cast-studio-product-boundary.md](backlog/2026-07-09-cast-studio-product-boundary.md)
  - Scope: research whether django-cast should support a local-first editing workflow where content can be pulled
    from a production site, edited locally, previewed, and synced back safely.
  - Notes: compare API-based sync, database snapshot/restore, Wagtail revisions, management commands, and a
    desktop/app wrapper. Avoid direct production database mutation as the default path. This is not a dependency for
    Cast Studio's local Electron playground: that product packages the complete Django/Wagtail site and edits its local
    database through Wagtail. A future **Put this site online** action still requires a separate portable import or
    hosted-trial design and must never overwrite a production database with local SQLite.
  - Status: deferred (2026-09-29). The maintainer has no current need for local editing with sync back to a
    production site. Revisit when a concrete local-edit/sync workflow is wanted for a real site.
  - Done when: tradeoffs are documented for data ownership, conflict resolution, media files, revision history,
    authentication, rollback, and production safety, with a recommended first slice.

- [ ] Example external desktop authoring client
  - Depends on: programmatic content editing API and local authoring/sync workflow shaping.
  - Related to:
    [backlog/2026-07-09-cast-studio-product-boundary.md](backlog/2026-07-09-cast-studio-product-boundary.md)
  - Scope: evaluate whether an example desktop client for a remote django-cast site would improve offline, multi-site,
    specialized media, or agent-assisted authoring workflows.
  - Notes: this is distinct from Cast Studio. Cast Studio is initially a distribution/lifecycle shell around a complete
    local Django/Wagtail site and uses Wagtail admin as its editor; it does not need the editor API or a second content
    editor for its first proof. Candidates for this separate external client include Electron, Tauri, or a PWA.
  - Status: deferred (2026-09-29) together with the local authoring and sync workflow it depends on.
  - Done when: concrete demand exists and there is a small prototype or design note showing how the client would
    authenticate, list content, edit drafts, preview posts, sync changes, and handle conflicts.

- [ ] Paged feeds (deferred)
  - Decision record: [backlog/2026-09-28-paged-feeds-deferred.md](backlog/2026-09-28-paged-feeds-deferred.md);
    implementation parked on the `archive/paged-feeds` branch.
  - Revisit only if a major podcast client documents RFC 5005 `next` support, or if a site's feed stays too
    large after conditional GET, compression and payload trimming.

- [ ] Historical editor API rich-text audit tooling — deferred
  - Design record:
    [backlog/2026-09-07-editor-richtext-sanitization.md](backlog/2026-09-07-editor-richtext-sanitization.md)
  - Decision (2026-09-19): the maintainer confirmed that the pre-fix editor API was used only in development,
    not on the production sites. No known production exposure through that path justifies building tooling now.
  - Revisit only when a deployment with content written through the pre-fix API is identified.
  - If resumed: inspect published content, drafts, and restorable revisions read-only; distinguish potentially
    unsafe markup from harmless normalization and document remediation without silently rewriting history.

- [ ] Close the `safe_fetch` DNS-rebinding gap before remote-import use
  - Related design:
    [backlog/2026-09-16-media-ingestion-service.md](backlog/2026-09-16-media-ingestion-service.md)
  - Status: defense-in-depth; `fetch_bytes()` serves trusted Voxhelm/styleguide origins. Complete this before accepting
    attacker-controlled remote URLs through an importer or other production feature.
  - Scope: remove the separate validation/connect DNS lookups by pinning the HTTP connection to an address that was
    resolved and approved, while preserving correct HTTP host handling and HTTPS SNI/certificate verification.
    Revalidate every redirect target if redirect support is added. If no caller needs the helper, removing the unused
    high-level API is an acceptable alternative.
  - Done when: tests demonstrate that a hostname cannot pass public-address validation and then connect to a private
    or otherwise non-global address after a DNS change, for both supported IP families and HTTPS.


- [ ] Reconcile shared proxy security headers for production consumers
  - Review record:
    [backlog/2026-10-17-production-deployment-review.md](backlog/2026-10-17-production-deployment-review.md)
  - Status: cross-repository operational hardening for `../ops-library`, `../homepage`, and `../python-podcast`; no
    critical or high-severity deployment issue was found.
  - Scope: make the shared Traefik and Django HSTS policies agree by either removing the ineffective `preload` token
    at the current 180-day lifetime or deliberately moving both layers to the one-year preload policy after checking
    every subdomain. Confirm and document whether Traefik's `SAMEORIGIN` frame policy is required for Wagtail preview
    before retaining its override of the applications' `DENY` setting.
  - Done when: the ops-library template, both consumer configurations and deployment docs, and the headers observed on
    both live sites express the same reviewed policy; their production `check --deploy` results contain no unintended
    warnings.

- [ ] Require publish revision binding in the next editor API version
  - Decision record: [backlog/2026-09-08-wagtail-v3-editor-api.md](backlog/2026-09-08-wagtail-v3-editor-api.md)
    (follow-up 5); deferral recorded in [backlog/2026-09-07-security-review.md](backlog/2026-09-07-security-review.md)
  - Resume notes: "Resuming the work" in the decision record (current state, run recipes, suggested order)
  - Depends on: an editor API versioning decision.

- [ ] Revisit Wagtail v3 adoption
  - Decision record: [backlog/2026-09-08-wagtail-v3-editor-api.md](backlog/2026-09-08-wagtail-v3-editor-api.md)
    ("Revisit triggers"; follow-ups 6 and 7)
  - Resume notes: "Resuming the work" in the decision record (current state, run recipes, suggested order)
  - Scope: re-run the test-only experiment when v3 is no longer a preview, the supported Wagtail floor includes
    it, and upstream offers request-context serialization and revision-bound writes. Optional preparatory work:
    let `HtmlField` tolerate missing serializer context, and add editor schedule input only if a client needs it.
    Upstream reports for the recorded v3 gaps need separate confirmation before filing.

- [ ] Editor API preservation of paragraphs containing inline media
  - Related design:
    [backlog/2026-09-07-editor-richtext-sanitization.md](backlog/2026-09-07-editor-richtext-sanitization.md)
  - Scope: consider exposing existing paragraphs with inline media as unsupported placeholders, so clients can
    preserve them while editing neighboring blocks. New inline embeds remain rejected by the write API.
  - Done when: the read/preservation contract is specified and tested without allowing clients to forge or change
    preserved content or bypass sanitization on new writes.

- [ ] Editor API remote media import safety design
  - PRD:
    [backlog/2026-06-19-programmatic-content-editing-api.md](backlog/2026-06-19-programmatic-content-editing-api.md)
    (see Open Questions)
  - Status: deferred for now.
  - Prerequisite implemented: the shared upload and bounded-fetch contracts are documented in
    [the media-ingestion service plan](backlog/2026-09-16-media-ingestion-service.md); remote imports must add
    connect-time address pinning and redirect revalidation before accepting attacker-controlled URLs.
  - Scope: design how editor clients could import images/media from remote URLs with explicit server-side validation
    (SSRF protection, allowed schemes/hosts, size/content-type limits, the existing editor probe budget) so it is useful
    for agents but safe for production sites.
  - Done when: the safety constraints, request/response contract, and reuse of existing media validation/probing are
    documented, with a recommended first implementation slice or an explicit deferral.

- [ ] Editor API media replacement workflows
  - PRD:
    [backlog/2026-06-19-programmatic-content-editing-api.md](backlog/2026-06-19-programmatic-content-editing-api.md)
    (see Open Questions)
  - Related to: the `media_replace` management command and media durability work.
  - Scope: decide whether editor media endpoints should support replacing an existing media object's file (versus only
    creating new objects), and how that interacts with references from published pages and stored renditions.
  - Done when: the decision and, if accepted, a safe replacement contract (permissions, reference safety, cleanup) are
    documented or the option is explicitly deferred.
  - Partially implemented (2026-10-17): `PATCH /api/editor/media/audios/{id}/` adds or replaces one audio format per
    request in place (change permission, upload validation, probe budget, upload lock, replacement rollback; chapter
    marks kept unless sent). Image and video file replacement remain undecided.

- [ ] Editor API embed body block support
  - PRD:
    [backlog/2026-06-19-programmatic-content-editing-api.md](backlog/2026-06-19-programmatic-content-editing-api.md)
    (see Body Serialization)
  - Status: deferred (reconfirmed 2026-07-07). The converter change is small, but the effort and risk are
    concentrated in the oEmbed provider fetch at author time (network egress / SSRF surface, mocked-provider
    tests) — a security decision about a block type the maintainer does not use. The one candidate consumer,
    daybook, posts overview author blocks through this API but renders archive items (incl. watched videos) as
    prose links by design, not embeds, so there is no consumer demand today. Revisit only if daybook (or another
    editor-API client) decides to render items as embedded players/cards; if so, lean toward store-the-URL /
    defer-resolution-to-render validation to avoid per-post provider fetches.
  - Scope: add `embed` as an author-facing body block in the editor converter, specifying URL validation and provider
    behavior. Stored `embed` blocks are currently preserved only as unsupported placeholders.
  - Done when: the `embed` value/validation contract is specified, the converter accepts and round-trips it, and tests
    cover valid/invalid embed URLs and provider behavior.

- [ ] Default theme design improvements
  - Scope: improve the built-in theme design while keeping theme contracts stable for existing sites.
  - Done when: the default theme feels more polished, remains accessible, and existing theme overrides keep working.

- [ ] Podcast feed import
  - Notes: [backlog/2026-05-18-podcast-feed-import.md](backlog/2026-05-18-podcast-feed-import.md)
  - Related design:
    [backlog/2026-07-09-cast-studio-product-boundary.md](backlog/2026-07-09-cast-studio-product-boundary.md)
  - Status: deferred for django-cast core and not part of Cast Studio's first blog proof. The `../django-chat`
    site-specific importer is now the concrete reference for provenance, idempotency, limited/dry-run operation,
    streaming media copy, sanitization, SSRF protection, and fixture-only tests. Cast Studio should prove a generic
    RSS-first contract in its own repo before shared services or models are promoted into django-cast.
  - Scope: design and implement a safe way to import an existing public podcast RSS feed into django-cast.
  - Done when: there is a documented import workflow, clear field-mapping rules, duplicate detection based on stable
    feed item identifiers, tests with representative podcast feeds, and guidance for unsupported metadata.

- [ ] Promote soft-required theme templates to strict requirements
  - Scope: make currently soft-required theme templates strictly required after the deprecation period.
  - Done when: theme discovery enforces the final required template set and the theme docs/release notes explain the
    migration path.

- [ ] Podcast contributor follow-up options
  - Notes: [backlog/2026-05-12-podcast-episode-contributors.md](backlog/2026-05-12-podcast-episode-contributors.md)
  - Scope: consider default contributors, public contributor detail pages, assignment notes, broader role taxonomy,
    and API fields for external themes.
  - Done when: follow-up options are either split into concrete ready items or explicitly deferred.
