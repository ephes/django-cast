Architecture Overview
=====================

This document describes the high-level architecture of Django Cast.

Django Cast is a blogging and podcasting application built on Django and Wagtail CMS.

High-Level Design
-----------------

Django Cast follows a layered architecture:

.. code-block:: text

    ┌─────────────────────────────────────────────────────┐
    │                   Frontend Layer                    │
    │         (Templates, JavaScript, HTMX)               │
    └─────────────────────────────────────────────────────┘
                             │
    ┌─────────────────────────────────────────────────────┐
    │                     API Layer                       │
    │         (REST Framework + Wagtail API v2)           │
    └─────────────────────────────────────────────────────┘
                             │
    ┌─────────────────────────────────────────────────────┐
    │                   Models Layer                      │
    │      (Django ORM - Wagtail Pages + Models)          │
    └─────────────────────────────────────────────────────┘
                             │
    ┌─────────────────────────────────────────────────────┐
    │                  Repository Layer                   │
    │     (PostQuerySnapshot, PostDetailContext, etc.)      │
    └─────────────────────────────────────────────────────┘
                             │
    ┌─────────────────────────────────────────────────────┐
    │                  Database Layer                     │
    │              (PostgreSQL/SQLite)                    │
    └─────────────────────────────────────────────────────┘

Page Hierarchy
--------------

Cast uses Wagtail's page tree to organize content:

.. code-block:: text

    HomePage (cast.HomePage)
    ├── Blog (cast.Blog) - Index page for posts
    │   ├── Post (cast.Post) - Individual blog posts
    │   └── Post (cast.Post)
    └── Podcast (cast.Podcast) - Blog with podcast metadata (iTunes fields, etc.)
        ├── Episode (cast.Episode) - Post with audio enclosure
        └── Episode (cast.Episode)

- **Podcast**: A Blog subclass with extensive podcast metadata (iTunes categories, explicit content flags, etc.)
- **Episode**: A Post subclass that includes audio files which become enclosure elements in RSS feeds

Repository Pattern
------------------

The repositories sit between the Django models and the templates. A repository
loads everything a page or feed shows with a fixed number of queries: posts,
media, image renditions, internal links and navigation. The templates then
render without further queries.

Flow::

    Database → Django ORM → Repository → Template

Key Repository Classes
~~~~~~~~~~~~~~~~~~~~~~

**PostQuerySnapshot**
  Loads a queryset of posts with their media and renditions, keyed by primary key.
  The base queryset stays on the database alias selected at snapshot creation,
  including when a caller explicitly selects an alias with ``using()``.
  Posts whose Wagtail owner has been removed remain in listings and feeds
  with an empty owner username and no item author in the bundled renderers.

**PostDetailContext**
  Fetches single post data with all relations in minimal queries.

**FeedContext**
  Optimized for RSS/podcast feed generation.

**BlogIndexContext**
  Handles blog index pages with pagination.

Models Architecture
-------------------

Cast models are organized into:

1. **Page Models**:

   - ``HomePage`` (``models/pages.py``): Site root
   - ``Blog`` (``models/index_pages.py``): Container for posts
   - ``Post`` (``models/pages.py``): Blog entries with StreamField content
   - ``Podcast`` (``models/index_pages.py``): Blog subclass with iTunes
     metadata, categories, etc.
   - ``Episode`` (``models/pages.py``): Post subclass with audio fields for RSS
     enclosures

   ``models/index_pages.py`` also holds ``Season``, which groups a podcast's
   episodes.

2. **Media Models**:

   - Wagtail ``Image``: Images with collection/uploader ownership semantics
   - ``Audio`` (``models/audio.py``): Audio files with duration and metadata
   - ``Video`` (``models/video.py``): Video files with poster frames
   - ``Gallery`` (``models/gallery.py``): Collection of images
   - ``ChapterMark`` (``models/audio.py``): Timestamps for podcast chapters
   - ``Transcript`` (``models/transcript.py``): Text for audio/video

3. **Moderation** (``models/moderation.py``):

   - ``SpamFilter``: Naive Bayes spam detection

4. **Other Models**:

   - ``Contributor`` and its links (``models/contributors.py``)
   - ``PostCategory`` snippet (``models/snippets.py``)
   - ``ItunesArtWork`` (``models/itunes.py``)
   - ``TemplateBaseDirectory`` site setting and theme helpers
     (``models/theme.py``)
   - ``VoxhelmSettings`` site setting (``models/voxhelm_settings.py``)
   - ``TranscriptGeneration`` (``models/transcript_generation.py``)
   - ``NewsletterSettings`` site setting, ``NewsletterSubscriber``,
     ``NewsletterIssue`` and ``NewsletterDelivery`` (``models/newsletter.py``,
     see :doc:`features/newsletter`)
   - Repository read models (``models/repository/``, see
     `Repository Pattern`_)

Domain Packages and Import Boundaries
-------------------------------------

Two subsystems are factored into standalone packages with deliberate,
test-enforced import boundaries so the model layer stays free of upward and
cyclic dependencies.

**Transcripts** (``cast/transcripts/``)
  Format handling is split into layers by what each may import:

  - Pure, Django-free format modules (``parsing``, ``webvtt``, ``podlove``,
    ``dote``, ``interchange``, ``known_speakers``) import neither Django nor ``cast.models``.
  - ``services.py`` holds model-facing orchestration but performs **no runtime**
    ``cast.models`` import (type hints are ``TYPE_CHECKING``-only, and it works
    through related managers), so ``models/transcript.py`` → ``services`` stays
    acyclic.
  - ``visibility.py`` owns episode visibility, editor-preview anchors and approved
    speaker mappings. Its model imports remain local to policy calls; the pure
    format modules never import it. Copy-on-write mapping and sanitization live
    beside the corresponding format's ``rewrite_speakers`` functions.
    ``cast.transcript_sanitization`` re-exports the historical callables for
    compatibility; internal callers import their domain modules directly.
  - ``public.py`` is the one way from a stored artifact to public output, per
    format: read within the byte limit, apply approved speaker names, remove
    labels that are not public. The public endpoints
    (``cast.views.transcript_public``), the Podlove player API and the custom
    player use it. The HTML pages map and sanitize here too, but read through
    ``Transcript.podlove_data``, which treats a missing file as an empty
    transcript. ``cast.views.transcript`` holds only the transcript admin.
  - ``editing.py`` holds view-facing editor orchestration and is imported only
    by views, so it may import models freely.
  - ``corrections.py`` applies the transcript glossary (``glossary.py`` is the
    pure matching engine) and imports models freely; ``models/transcript.py``
    never imports it, the Voxhelm import and the management command do.

  ``Transcript`` keeps its full public API as thin delegates; the model class
  and its migrations stay in ``cast.models.transcript``.

**Voxhelm** (``cast/voxhelm/``)
  Transcription-backend integration lives in its own subpackage. A subprocess
  test pins the invariant that ``django.setup()`` (which imports ``cast.models``)
  must **not** import ``cast.voxhelm``.

  ``cast/voxhelm_tasks.py`` deliberately keeps its module path: django-tasks
  stores the task path in database rows (moving it would strand queued work
  across an upgrade), and ``@task(backend="cast_transcripts")`` resolves — and
  *fails* — its TASKS backend **at import time** when that backend is not
  configured. The function-body import of the completion task in
  ``service._resolve_completion_task``, called first thing by
  ``enqueue_audio_transcript_generation``, is therefore the load-bearing
  optionality seam: installs that never enqueue never need the ``cast_transcripts``
  backend. It runs before any remote submission or database write, so a missing
  backend raises ``ImproperlyConfigured`` instead of stranding a submitted job
  behind a queued generation row; the ``cast.E009`` system check reports the
  missing backend up front.

  There is intentionally **no** ``[voxhelm]`` packaging extra. ``django-tasks``
  stays a hard dependency (it is lightweight, and making it optional would trade
  clean ``ImproperlyConfigured``/no-op degradation for ``ImportError`` crashes in
  half-configured installs). The optionality that matters is behavioral: models
  and migrations are unconditional (Django model discovery cannot be optional),
  and the TASKS backend is only required at first enqueue. The worker itself
  ships behind the separate ``transcript-worker`` extra.

StreamField Structure
---------------------

Posts use a two-section StreamField:

.. code-block:: python

    body = StreamField([
        ("overview", blocks.StreamBlock([...])),
        ("detail", blocks.StreamBlock([...])),
    ])

This allows showing just the overview on index pages and full content on detail pages.

Available block types include:

- Text blocks (paragraph rich text, code)
- Media blocks (image, gallery, video, audio)
- Embed blocks (HTML, external embeds)

Performance Optimization
------------------------

Query Optimization
~~~~~~~~~~~~~~~~~~

The repository pattern minimizes database queries through:

1. **select_related**: For one-to-many foreign keys
2. **prefetch_related**: For many-to-many relations
3. **Bulk operations**: For rendition creation

Caching
~~~~~~~

- **Rendition cache**: Generated image sizes
- **Feed cache**: Feed endpoints are wrapped with
  ``cast.feeds.restriction_aware_cache_page`` (see ``src/cast/urls.py``), a
  ``cache_page`` for the cache ``CACHE_MIDDLEWARE_ALIAS`` whose key prefix carries a
  feed cache generation. The
  generation is captured when the request starts, before the restricted-root
  guard or the render queries the database, so a snapshot-isolated request never
  pairs pre-change rows with the post-change key. A committed ``PageViewRestriction`` save or delete rotates that
  generation (``src/cast/receivers.py``), so cached feeds and renders in flight
  during the change are never served afterwards. Cache misses create
  request-local feed instances so the renderer's request, page, repository, and
  audio-format state is never shared between concurrent requests.

Media Handling
--------------

Media Pipeline:

1. **Upload**: Via Wagtail admin or API
2. **Storage**: Django storage backend (local or S3)
3. **Processing**:

   - Images: Wagtail renditions
   - Audio: Duration extraction
   - Video: Poster generation

4. **Delivery**: Direct or via CDN

Upload and fetch safety
~~~~~~~~~~~~~~~~~~~~~~~

All audio, video, and transcript upload transports call
``cast.media_ingest.ingest_upload``. Audio and video transports acquire the
shared per-user ``upload_lock`` once, before form binding, and select either an
editor or admin probe budget. The service randomizes stored basenames, sends
audio and video files to the storage, and only then saves inside a transaction, so
that a slow transfer neither holds SQLite's write lock nor uses up the probe
budget. It removes newly written files after failure, and deletes
replaced files only after commit. Audio and video form saves continue into
``cast.media_derivation`` for duration, chapter, and poster processing inside
that ingest boundary. Future upload transports must use the same service
instead of saving media forms directly.

Remote byte fetches use ``cast.safe_fetch.fetch_bytes`` with an explicit
``FetchPolicy``. The policy controls allowed origins, redirects, response and
error-body byte caps, timeouts, and private-address blocking. When
``block_private_addresses`` is enabled, addresses that Python's ``ipaddress``
module classifies as non-global, plus multicast addresses, are rejected before
the request opens. Redirect following cannot be combined with this check.
Operator-configured Voxhelm origins deliberately disable it while retaining
same-origin and size controls. Styleguide acquisition uses configured source and
additional CDN origins, default private-address blocking, complete-response
admission and per-invocation attempt limits (see :doc:`reference/settings`).

With ``block_private_addresses`` enabled, ``fetch_bytes`` binds the connection
to the addresses approved by that check: the host is not resolved again, so a
second DNS answer (DNS rebinding) cannot send the request to a private address.
The request keeps its host name for the ``Host`` header and, over HTTPS, for SNI
and certificate verification, for IPv4 and IPv6 alike. Proxy environment
variables (``http_proxy``, ``https_proxy``) do not apply to these fetches,
because a proxy would resolve the host itself. Redirects stay refused; an
importer that adds redirect support must revalidate and pin every target.

API Architecture
----------------

Cast provides:

1. **Wagtail API v2**: Page content access
2. **Custom REST endpoints**: Media uploads, search
3. **Feed endpoints**: RSS/podcast XML

Note: The REST Framework serializers are not performance-optimized. Performance optimization happens at the repository and feed generation level.

.. _search_facet_architecture:

Search and Facet Flow
---------------------

Search/filter/facet behavior is implemented through two parallel paths:

1. Blog list and legacy facet counts
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- Source queryset: ``Blog.unfiltered_published_posts`` (live descendants, ordered by ``-visible_date``)
- Filter layer: ``Blog.get_filterset(...)`` creates ``PostFilterset``
- Legacy facet API: ``FacetCountSerializer.get_facet_counts`` reads facet counts from the filterset and returns
  ``facet_counts.date_facets/category_facets/tag_facets``

2. Modal facet counts API
~~~~~~~~~~~~~~~~~~~~~~~~~

- Endpoint: ``FacetCountsDetailView`` with ``?mode=modal``
- Source queryset: ``blog.unfiltered_published_posts``
- Calculator: ``cast.modal_facet_counts.get_modal_facet_counts``

Modal calculation steps:

- Normalize selection (``search``, ``date_facets``, ``tag_facets``, ``category_facets``)
- Build ``result_count`` from fully selected queryset
- For each configured group, recalculate ``all_count`` with that group excluded
- Return ``options`` from the full facet universe, including zero-count values

This split keeps legacy clients stable while enabling richer modal UIs that need
"what would happen if I click this facet next?" counts.

Frontend Components
-------------------

- **Templates**: Django/Wagtail templates
- **JavaScript**:

  - Build system: Vite
  - Podcast player: Podlove (Vue.js app wrapped in web component)
  - Web components: Gallery viewer (used by GalleryWithLayout blocks)
  - Interactivity: HTMX

- **Styling**: CSS (fully customizable via themes)

Code Organization
-----------------

.. code-block:: text

    src/cast/
    ├── __init__.py                 # Version, CAST_APPS, CAST_MIDDLEWARE
    ├── apps.py                     # AppConfig; ready() wires receivers and checks
    ├── appsettings.py              # CAST_* settings with defaults
    ├── checks.py                   # Django system checks
    ├── dev_tools.py                # CAST_ENABLE_DEV_TOOLS resolution
    ├── setting_resolution.py       # Layered site/deployment setting resolution
    │
    │   # Models and read models
    ├── models/
    │   ├── pages.py                # Post, Episode, HomePage
    │   ├── index_pages.py          # Blog, Podcast, Season
    │   ├── audio.py, video.py, gallery.py, transcript.py
    │   ├── contributors.py, snippets.py, itunes.py, moderation.py
    │   ├── theme.py, voxhelm_settings.py, transcript_generation.py
    │   ├── transcript_glossary.py   # Glossary entries and transcript corrections
    │   ├── newsletter.py           # Newsletter settings, subscribers, issues
    │   ├── image_renditions.py     # Missing/obsolete post renditions
    │   ├── file.py                 # Shim for migration 0089 (File model removed)
    │   └── repository/             # Read models: snapshot, contexts, builders
    ├── blog_index.py               # Blog index querysets and filtersets
    ├── filters.py                  # django-filter facets for the blog index
    ├── modal_facet_counts.py       # Facet counts for the filter modal
    ├── search_suggestions.py       # Search suggestion endpoint data
    ├── search_utils.py             # Safe full-text search helpers
    ├── presenters.py               # Post description rendering
    ├── teaser.py                   # Plain-text post teaser for social meta
    ├── robots.py                   # X-Robots-Tag for noindex blogs
    ├── site_lookup.py              # Site-specific page lookups, public feed links
    ├── converters.py               # URL path converter for page slugs
    ├── migrations/                 # Database migrations
    │
    │   # Content and publishing
    ├── blocks.py                   # StreamField blocks
    ├── post_body_blocks.py         # Configurable post body block sets
    ├── content/                    # Transport-neutral author/StreamField conversion
    ├── post_media.py               # Sync media referenced by a post body
    ├── publication.py              # Wagtail publication boundary
    ├── podcast_numbering.py        # Automatic episode numbers
    ├── podcast_form.py             # Guided podcast form that sites can turn on
    ├── itunes_categories.py        # Apple's podcast categories and their form field
    ├── preview.py, preview_media.py  # Previews: editor API, media, placeholders
    ├── receivers.py                # Signal receivers
    │
    │   # Media handling
    ├── cache_policy.py             # Atomic admission backends and fallback warnings
    ├── media_ingest.py, media_validation.py, media_probe.py
    ├── media_derivation.py         # Persisted derived media metadata
    ├── media_permissions.py        # Collection permissions for media
    ├── file_replacement.py         # Guarded file replacement
    ├── image_metadata.py           # Image form: GPS removal, refresh of replaced images
    ├── image_operations.py         # Custom Wagtail rendition operations
    ├── artwork_chooser.py          # Window to upload the podcast cover
    ├── renditions.py               # Responsive image slots and widths
    ├── rendition_tasks.py          # django-tasks task for renditions (path is stable)
    ├── gallery_tokens.py           # Signed gallery image lists
    ├── private_storage.py          # Private media storage
    ├── storage_errors.py           # Tells storage outages from missing files
    ├── audio_access.py             # Access control for audio/transcripts
    ├── safe_fetch.py               # Bounded HTTP fetches
    ├── utils.py                    # Storage helpers
    │
    │   # Transcripts and Voxhelm
    ├── transcripts/                # Transcript formats and services
    ├── transcript_sanitization.py  # Compatibility re-exports
    ├── voxhelm/                    # Voxhelm transcription integration
    ├── voxhelm_tasks.py            # django-tasks task (path is stable)
    │
    │   # Newsletter
    ├── newsletter/                 # Double opt-in signup, mail building, send task
    │
    │   # Feeds, players and HTTP
    ├── feeds.py                    # RSS/podcast feeds
    ├── follow_links.py             # Subscription link data
    ├── page_pictures.py           # First pictures of a post from the site itself
    ├── picture_urls.py            # Optional addresses for these pictures
    ├── player.py                   # Custom audio player payload
    ├── player_texts.py             # Translated texts of the audio players
    ├── podlove.py                  # Podlove Web Player config
    ├── api/                        # REST API (including editor/)
    ├── views/                      # Django views
    ├── urls.py, cast_and_wagtail_urls.py
    ├── http_types.py               # Typed HTMX request
    ├── context_processors.py       # Template base dir context
    ├── templates/, templatetags/   # Django templates and tags
    ├── static/                     # Built assets
    ├── locale/                     # Translations
    │
    │   # Admin and moderation
    ├── wagtail_hooks.py            # Admin customizations
    ├── wagtail_panels.py           # Custom edit panels
    ├── admin.py                    # Django admin registrations
    ├── admin_urls/                 # Wagtail admin URL configs
    ├── forms.py, form_widgets.py, widgets.py
    ├── comments/                   # Comment app integration
    ├── moderation.py               # Comment spam moderator
    │
    │   # Commands, quickstart and development
    ├── management/                 # Django commands
    ├── quickstart.py               # django-cast-quickstart command
    ├── quickstart_templates/       # Project templates for quickstart
    ├── devdata_fixtures/           # Bundled development media samples
    ├── styleguide/                 # Development styleguide: demo pages, remote media
    └── devdata.py                  # Test and styleguide data builders

``tests/docs_paths_test.py`` fails when this tree misses a top-level module or
a ``models/`` module, or when a module path mentioned in the docs does not exist.

The ``cast.content`` package owns conversion, rich-text normalization, media
reference resolution, validation, and body section selection and merging without
depending on REST Framework. Its ``sections`` module accepts raw StreamField
section data and merges converted replacements while preserving existing section
IDs, order, and omitted values. Missing overview/detail sections are inserted in
canonical order. The editor API and test-only Wagtail v3 adapter share these
functions. This package is an internal architectural boundary, not yet a supported
extension API.

Extension Points
----------------

1. **StreamField Blocks**: Add new content types in ``blocks.py``
2. **Themes**: Override templates or install theme packages (e.g., cast-vue, cast-bootstrap5)
3. **Management Commands**: Add CLI tools
4. **API Endpoints**: Extend REST API

Theme System
------------

Themes provide complete control over the frontend:

- **Template replacement**: Override any/all templates
- **Full customization**: Use any CSS framework or approach
- **SPA support**: Can function as headless CMS (e.g., cast-vue uses Vue.js SPA)
- **Package distribution**: Themes as PyPI packages

The theme system allows everything from minor template tweaks to complete frontend replacements.

Deployment
----------

Typical deployment:

- **Application**: Django app server
- **Static files**: Collected and served via your preferred static pipeline (e.g. nginx/CDN; whitenoise optional)
- **Media files**: object storage, CDN or web server, not Django
- **Database**: PostgreSQL or SQLite (:doc:`operations/deployment`)
- **Caching**: Django cache backend (for ``cache_page`` and Wagtail's renditions)

Security
--------

- **User isolation**: Users see only their own media
- **Spam filtering**: Naive Bayes for comments
- **CSRF protection**: Django middleware
- **XSS prevention**: Template auto-escaping

Contributor avatar reads
------------------------

Post snapshots batch visible contributor avatars and their existing
``fill-80x80|format-webp`` renditions using Wagtail's rendition prefetch API.
A shared contributor is primed once per snapshot. Missing derivatives are
still generated normally; avatarless contributors retain the empty URL.
