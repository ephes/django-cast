######
Models
######

Django Cast provides a comprehensive set of models for blogging, podcasting, and media management. The models are organized into several categories: page models, media models, content enhancement, and supporting infrastructure.

Some reference documentation about how the models work.

************
Page Models
************

Page models define the content structure and hierarchy using Wagtail's page tree system.

HomePage
========

The site's root page that can optionally redirect to another page.

.. code-block:: python

    class HomePage(Page):
        body = StreamField(...)  # Content blocks
        alias_for_page = ForeignKey(Page)  # Optional redirect

**Key Features:**

- Can redirect to any other page via ``alias_for_page``
- Supports basic content blocks (paragraph, image, gallery); see
  :ref:`blocks_without_repository` for how their images are prepared
- Serves as the site root in Wagtail's page tree

Blog
====

Container page for blog posts with author information and configuration.

.. code-block:: python

    class Blog(Page):
        author = CharField(max_length=255)
        email = EmailField()
        uuid = UUIDField()
        comments_enabled = BooleanField(default=True)
        cover_image = ForeignKey('wagtailimages.Image')
        cover_alt_text = CharField(max_length=255)
        noindex = BooleanField(default=False)
        template_base_dir = CharField(max_length=128)
        subtitle = CharField(max_length=255)
        description = RichTextField()

**Key Methods:**

- ``get_template_base_dir()``: Returns the theme directory for templates
- ``get_published_posts()``: Returns queryset of live child posts
- ``get_filterset()``: Returns filterset for faceted search
- ``get_pagination_context()``: Handles pagination of posts

**Properties:**

- ``last_build_date``: DateTime of most recent post
- ``unfiltered_published_posts``: All published posts without filtering

Podcast
=======

Specialized blog for podcasting with iTunes-specific metadata.

.. code-block:: python

    class Podcast(Blog):
        itunes_artwork = ForeignKey(ItunesArtWork)
        itunes_categories = CharField()  # JSON field
        keywords = CharField(max_length=255)
        explicit = PositiveSmallIntegerField(choices=EXPLICIT_CHOICES)
        itunes_type = CharField(choices=["episodic", "serial"], blank=True, default="")
        automatic_episode_numbering_enabled = BooleanField(default=False)
        next_episode_number = PositiveIntegerField(default=1)

**Additional Features:**

- Inherits all Blog functionality
- Adds podcast-specific fields for feed generation
- ``itunes_categories_parsed`` property returns parsed categories
- ``itunes_type`` is optional; blank preserves existing feeds, while
  ``episodic`` or ``serial`` emits the channel-level ``itunes:type`` tag.
- Automatic episode numbering is opt-in per podcast. When enabled,
  ``next_episode_number`` is locked and advanced during first publish of blank
  full episodes, while manual episode numbers remain authoritative.

Season
======

Reusable podcast season metadata scoped to a single ``Podcast``.

.. code-block:: python

    class Season(models.Model):
        podcast = ForeignKey(Podcast, related_name="seasons")
        number = PositiveIntegerField()
        name = CharField(max_length=128, blank=True)

**Key Features:**

- Normal model scoped to one podcast and selectable from episode editing
- ``number`` must be a positive non-zero integer
- ``name`` is optional and capped at 128 characters for Podcasting 2.0 output
- ``(podcast, number)`` is unique, so one podcast cannot define the same season
  number twice
- Ordered by podcast and season number

Post
====

A post is a single blog post. It's the parent of episodes, too.

Main content model for blog posts with rich media support.

.. code-block:: python

    class Post(Page):
        uuid = UUIDField()
        visible_date = DateTimeField()
        automatic_visible_date = DateTimeField(null=True)
        comments_enabled = BooleanField()
        cover_image = ForeignKey('wagtailimages.Image')
        cover_alt_text = CharField(max_length=255)
        body = StreamField([
            ("overview", ContentBlock(section="overview")),
            ("detail", ContentBlock(section="detail")),
        ])

        # Media relationships
        images = ManyToManyField(Image)
        videos = ManyToManyField(Video)
        gallery_images = ManyToManyField(Image)
        audios = ManyToManyField(Audio)

        # Categorization
        categories = ParentalManyToManyField(PostCategory)
        tags = ClusterTaggableManager()

**StreamField Structure:**

The ``body`` field contains two sections:

- ``overview``: Summary content shown on index pages
- ``detail``: Full content shown on detail pages

Both sections support django-cast's built-in blocks for text, images,
galleries, video, audio, code, and embeds. Projects can append custom blocks per
section with ``CAST_POST_BODY_BLOCKS``; those custom blocks are inherited by
episodes because episodes use ``Post.body``.

**Key Methods:**

- ``sync_media_ids()``: Compatibility adapter that explicitly syncs built-in
  StreamField media to relationships
- ``get_all_images()``: Returns all images including from galleries
- ``get_description()``: Compatibility wrapper for the post-description presenter
- ``get_repository()``: Returns optimized data repository

**Properties:**

- ``blog``: Parent Blog instance
- ``visible_date_is_automatic``: Whether ``visible_date`` still equals
  ``automatic_visible_date``, the date django-cast set itself. Only such a date is
  replaced by the go-live time of a scheduled first publication (:ref:`scheduling_posts`)
- ``has_audio``: Boolean indicating audio presence
- ``comments_are_enabled``: Checks if comments allowed
- ``media_lookup``: Dict mapping media types to objects. On a detail page,
  ``media_lookup["gallery"]`` has the images of all galleries by ID and
  ``media_lookup["image"]`` the other images. In blog lists and feeds,
  ``media_lookup["image"]`` has both, there is no ``"gallery"``, and the key of a kind
  without media is missing. This works everywhere:

  .. code-block:: python

      images = {**post.media_lookup.get("image", {}), **post.media_lookup.get("gallery", {})}
- ``podlove_players``: Configuration for audio players

Template Logic
--------------

Since you can set a base directory for templates, the `get_template`
method is overridden to get the base directory from the request and
return the correct template.

Post descriptions for feeds, cards, and rendered API fields are produced by
``cast.presenters.render_post_description``. The presenter renders the post
with the ``post_body.html`` template and accepts options for detail content,
feed rendering, HTML escaping, and newline removal. ``Post.get_description``
remains available as a compatibility wrapper, while django-cast's feed and
Wagtail API callers use the presenter directly.

API-Fields
----------

There are some additional fields that can be fetched from the wagtail pages API:
* uuid - a unique identifier for the post
* visible_date - the date shown for the post, also used for sorting; it does not delay publication (:ref:`scheduling_posts`)
* comments_enabled - whether comments are enabled for this post
* cover_image_poster_url - a resized poster image URL for the Podlove Web Player
* body - the body stream field of the post
* html_overview - the rendered html of the overview section of the body (used in SPA themes)
* html_detail - the rendered html of the overview and detail section of the body (used in SPA themes)

Episode
=======

A special kind of post that has some additional fields and logic.

Specialized Post for podcast episodes with audio requirements.

.. code-block:: python

    class Episode(Post):
        podcast_audio = ForeignKey(Audio, on_delete=PROTECT)
        keywords = CharField(max_length=255)
        explicit = PositiveSmallIntegerField(choices=EXPLICIT_CHOICES)
        block = BooleanField(default=False)
        episode_number = PositiveIntegerField(null=True, blank=True)
        episode_type = CharField(choices=["full", "trailer", "bonus"], blank=True)
        season = ForeignKey(Season, null=True, blank=True)
        external_guid = CharField(max_length=2048, blank=True)

**Key Features:**

- Requires ``podcast_audio`` to be published
- Inherits all Post functionality
- Additional iTunes metadata fields
- Optional publishing metadata for feeds: positive episode number, explicit
  episode type, and season assignment
- Blank ``episode_type`` is equivalent to ``full``. Automatic numbering consumes
  numbers for blank/full episodes only; trailer and bonus episodes do not consume
  the podcast sequence in the first implementation.
- The selected season must belong to the parent podcast. Draft or parentless
  episodes defer this cross-object check until the parent exists.
- RSS GUIDs use the episode UUID, or ``external_guid`` for episodes moved from
  another podcast host (:ref:`external_episode_guids`); episode numbers and seasons
  do not identify feed items

**Methods:**

- ``get_enclosure_url()``: Returns audio URL for RSS feed
- ``get_enclosure_size()``: Returns audio file size
- ``get_transcript_or_none()``: Returns associated transcript

**Properties:**

- ``podcast``: Parent Podcast instance
- ``feed_guid``: The GUID used in the feeds (``external_guid`` or the UUID)

***********
Publication
***********

``cast.publication`` owns django-cast's shared Wagtail publication boundary.
Before a revision goes live, it applies publication rules to the exact revision
content and performs publish-time episode numbering. Rules are enforced for
admin, API, workflow, scheduled, bulk, and direct-code publication paths.

Post-publication media synchronization and rendition preparation remain on
Wagtail's ``page_published`` signal. This supported after-publish seam also
covers live copies and alias updates that do not pass through Wagtail's revision
publish action.

*************
Media Models
*************

Models for managing various media types with user ownership.

Audio
=====

Comprehensive audio file management with multiple format support.

.. code-block:: python

    class Audio(models.Model):
        user = ForeignKey(User, null=True, on_delete=SET_NULL)  # None once the account is deleted
        duration = DurationField()
        title = CharField(max_length=255)
        subtitle = CharField(max_length=255)

        # Format fields
        m4a = FileField(upload_to='cast_audio/m4a')
        mp3 = FileField(upload_to='cast_audio/mp3')
        oga = FileField(upload_to='cast_audio/oga')
        opus = FileField(upload_to='cast_audio/opus')

        data = JSONField()  # Metadata storage

**Key Methods:**

- ``create_duration()``: Calculates duration using ffprobe
- ``refresh_file_size_cache()``: Probes file sizes and merges only those size
  entries into the stored row (used by the "Cache file sizes" admin action)
- ``size_to_metadata()``: In-memory size helper used by
  ``save_audio_with_derivations()``; do not save a stale instance after it
- ``get_file_size(format)``: Returns size for specific format
- ``get_chaptermark_data_from_file()``: Extracts embedded chapters

Use ``cast.media_derivation.save_audio_with_derivations()`` when a programmatic
write must validate an upload and derive duration and file-size metadata.
``Audio.save()`` itself only persists fields.

**Properties:**

- ``audio``: List of available formats for player
- ``chapters``: Chapter marks formatted for player
- ``uploaded_audio_files``: Iterator of available formats

ChapterMark
===========

Time-based chapters for audio navigation.

.. code-block:: python

    class ChapterMark(models.Model):
        audio = ForeignKey(Audio)
        start = TimeField()
        title = CharField(max_length=512)
        link = URLField(blank=True)
        image = URLField(blank=True)

**Features:**

- Defines navigable sections within audio
- Optional links and images per chapter
- Custom manager for bulk synchronization

Video
=====

Video file management with explicit poster generation that built-in upload workflows invoke automatically.

.. code-block:: python

    class Video(models.Model):
        user = ForeignKey(User, null=True, on_delete=SET_NULL)  # None once the account is deleted
        title = CharField(max_length=255)
        original = FileField(upload_to='cast_video')
        poster = ImageField(upload_to='cast_video_poster')
        poster_seconds = FloatField(default=0)

**Key Methods:**

- ``create_poster()``: Generates thumbnail using ffmpeg
- ``get_mime_type()``: Returns MIME type from extension
- ``_get_video_dimensions()``: Extracts video dimensions

Use ``cast.media_derivation.save_video_with_derivations()`` when a programmatic
write must validate the upload and generate a poster. ``Video.save()`` itself
only persists fields.

**Properties:**

- ``filename``: Original filename
- ``type``: Returns "video"

Image
=====

Extended Wagtail image model with user ownership.

.. code-block:: python

    class Image(AbstractImage):
        user = ForeignKey(User)

**Features:**

- Inherits Wagtail's image functionality
- Adds user ownership for filtering
- Automatic rendition generation

ItunesArtWork
=============

Podcast artwork storage for iTunes requirements.

.. code-block:: python

    class ItunesArtWork(models.Model):
        original = ImageField(upload_to='cast_images/itunes_artwork')
        original_height = PositiveIntegerField()
        original_width = PositiveIntegerField()
        feed_image = FileField(upload_to='cast_images/itunes_artwork/feed', blank=True)
        feed_transparent_image = FileField(upload_to='cast_images/itunes_artwork/feed', blank=True)

``feed_image`` is the square JPEG that podcast feeds publish. It is not
editable: every save that may change ``original`` (a plain ``save()`` or
``update_fields`` naming ``original``) renders it before the row is written.
``get_feed_image_url()`` returns its URL, or the original's when no JPEG could
be made. As a file field it counts as referenced for ``media_stale``.

``feed_transparent_image`` is an unchanged copy of a transparent original that
the feeds offer as ``podcast:image`` in addition to the JPEG, or empty when the
original does not qualify (see :doc:`/features/feeds`). It is written together
with ``feed_image``; ``feed_transparent_image_mime_type`` is its MIME type.

**************************
Content Enhancement Models
**************************

Models that add functionality to core content.

Transcript
==========

Multi-format transcripts for audio accessibility.

.. code-block:: python

    class Transcript(models.Model):
        audio = OneToOneField(Audio)
        podlove = FileField(upload_to='cast_transcript/podlove.json')
        vtt = FileField(upload_to='cast_transcript/vtt')
        dote = FileField(upload_to='cast_transcript/dote.json')

**Properties:**

- ``podlove_data``: Parsed Podlove format data
- ``dote_data``: Parsed DOTe format data
- ``podcastindex_data``: Converted to podcast index format

Use ``cast.media_derivation.save_transcript_with_derivations()`` after changing
transcript artifacts when durable speaker mappings must be synchronized.
The helper reads and writes mappings on the same database alias as the
transcript save, including when the caller supplies ``using`` explicitly.
Standalone ``transcript.sync_speaker_mappings()`` calls use the write router
unless given an alias.
``Transcript.save()`` itself only persists fields.

PostCategory
============

Category taxonomy for organizing posts.

.. code-block:: python

    class PostCategory(models.Model):
        name = CharField(max_length=255, unique=True)
        slug = SlugField(unique=True)

**Features:**

- Registered as Wagtail snippet
- Used for faceted search and filtering

*****************
Moderation Models
*****************

SpamFilter
==========

Machine learning spam detection for comments.

.. code-block:: python

    class SpamFilter(models.Model):
        name = CharField(max_length=128, unique=True)
        model = JSONField()  # Serialized NaiveBayes
        performance = JSONField()  # Metrics

**Class Methods:**

- ``comment_to_message(comment)``: Converts comment to trainable text
- ``get_training_data_comments()``: Gets comments for training
- ``get_default()``: Returns default filter instance

**Methods:**

- ``retrain_from_scratch()``: Rebuilds model from all comments

*****************
Newsletter Models
*****************

See :doc:`/features/newsletter` for the feature.

NewsletterSettings
==================

Per-site setting (``BaseSiteSetting``): ``enabled``, ``from_email``,
``reply_to``, ``send_mode`` (``manual`` or ``first_publication``),
``content`` (``teaser`` or ``full``), ``language``, ``imprint_url`` and ``privacy_url``.

NewsletterSubscriber
====================

One address subscribed to one blog or podcast: ``blog``, ``email`` (stored
lower-case, unique per blog), ``status`` (``pending``, ``confirmed`` or
``blocked``), the secret ``token`` of its links, and the times ``created``,
``confirmation_sent_at`` and ``confirmed_at``. ``confirmation_job`` names the
queued task that sends the confirmation mail. ``signup_text`` and
``confirmation_text`` hold the wording shown at the signup and at the
confirmation, ``signup_reason`` the voluntary answer to why someone signed up.
Unsubscribing deletes the row.

NewsletterIssue
===============

The one mailing of a post (``post`` is a one-to-one link) to the subscribers
of ``blog``, the blog the post was in when the mailing was queued: ``status``
(``queued``, ``sending``, ``sent`` or ``failed``), ``trigger``, ``requested_by``,
timestamps, the counters ``recipient_count``, ``sent_count`` and
``failed_count``, and the last ``error_message``. Deleting that blog later
empties ``blog`` and keeps the record, so a post that was moved elsewhere
before stays marked as sent.

NewsletterDelivery
==================

Working state of one mail of an issue while it is being sent. Rows are deleted
when the issue is completely sent.

***************
Theme Models
***************

TemplateBaseDirectory
=====================

Site-wide theme configuration setting.

.. code-block:: python

    @register_setting
    class TemplateBaseDirectory(BaseSiteSetting):
        name = CharField(max_length=128, choices=get_choices())

**Utility Functions:**

- ``get_template_base_dir_choices()``: Available themes
- ``get_template_base_dir(request)``: Current theme

*******************
Repository Models
*******************

The repository pattern provides optimized data access with minimal queries.

Database identity
=================

``PostQuerySnapshot`` binds subtype hydration, visible contributor assignments,
avatars and media prefetches to the source queryset's database. Feed and index
selection (including the ``Blog.last_build_date`` fallback), visibility restrictions and navigation use the
blog/site database. A site resolved on another alias, for example by a
read-replica router, is re-resolved by hostname and port on the source database;
it is refused only when that database has no matching site. Wagtail's global site
discovery and URL registry still require the site's normal routing configuration.

Public import surface
=====================

Import repository classes from ``cast.models.repository``. The package also
exports helpers such as ``feed_posts`` and ``cache_page_url`` and type aliases
such as ``PostByID``, ``AudioById``, and ``RenditionsForPosts``.

.. code-block:: python

    from cast.models.repository import (
        BlogIndexContext,
        EpisodeFeedContext,
        FeedContext,
        PostDetailContext,
        PostQuerySnapshot,
    )

The 0.2.54 cleanup removed older alias names:

=========================  ==========================
Removed                    Replacement
=========================  ==========================
``QuerysetData``           ``PostQuerySnapshot``
``PostDetailRepository``   ``PostDetailContext``
``BlogIndexRepository``    ``BlogIndexContext``
``FeedRepository``         ``FeedContext``
``EpisodeFeedRepository``  ``EpisodeFeedContext``
=========================  ==========================

0.2.71 removed the JSON-serializable projection of these classes without a
replacement: the ``serialize_*`` and ``deserialize_*`` functions, the
``*_cachable`` and ``create_from_cachable_data`` methods and the builder helpers
behind them. Use the ``create_from_django_models`` class methods.

PostQuerySnapshot
=================

Base repository for post querysets with prefetched relations.

**Contains:**

- Posts with all media relationships
- Image renditions
- User data
- URL information

PostDetailContext
====================

Optimized repository for single post pages.

**Features:**

- All data for rendering without additional queries
- Includes parent blog data
- Media with renditions

BlogIndexContext
===================

Repository for blog index pages with filtering.

Listed posts carry the account name of their owner, but no other account data.
``cover_image_url`` is the address of their cover, including the fallback to the
blog's cover: a WebP of at most 512 × 512 pixels, as in the players. The page of a post
has the same value in its context. Use Wagtail's ``{% image %}`` with ``page.cover_image``
where a theme shows the cover larger. In feeds the value stays the original, unless it is
in a format that not every browser shows, such as HEIC.

The return-to-blog link preserves a same-blog Referer query. Missing, malformed
or foreign-host Referer values fall back to the base blog URL.

**Features:**

- Filtered and paginated posts
- Facet counts for categories, tags, dates
- Optimized for list views

FeedContext
==============

Specialized repository for RSS/podcast feed generation.

**Optimizations:**

- Minimal data for feed rendering
- Efficient query patterns
- Supports both blog and podcast feeds

EpisodeFeedContext
==================

Per-episode context used while rendering podcast feed items.

**Contains:**

- Episode podcast audio object
- Optional transcript object for ``podcast:transcript`` output

*******************
Model Relationships
*******************

Page Hierarchy
==============

.. code-block:: text

    HomePage
    ├── Blog
    │   ├── Post
    │   └── Post
    └── Podcast
        ├── Episode
        └── Episode

Media Associations
==================

- **Post** ↔ **Audio/Video/Image** (ManyToMany)
- **Episode** → **Audio** (ForeignKey, required)
- **Podcast** → **Season** (ForeignKey from Season, reusable per podcast)
- **Episode** → **Season** (ForeignKey, optional)
- **Audio** → **Transcript** (OneToOne)
- **Audio** → **ChapterMark** (OneToMany)

User Relationships
==================

- **Audio/Video/Image** → **User** (ForeignKey)
- **Post** → **User** (via Wagtail's owner)

Categorization
==============

- **Post** ↔ **PostCategory** (ManyToMany)
- **Post/Audio/Video** → **Tags** (TaggableManager)

******************
Special Behaviors
******************

Media Synchronization
=====================

Post publication and Wagtail preview prepare media references from built-in
StreamField blocks through ``cast.post_media.prepare_post_media()``. This keeps
the image, gallery, video, and audio ManyToMany relationships ready for
repository queries and creates required image renditions synchronously.

A plain programmatic ``Post.save()`` only persists the model. Code that changes
``Post.body`` outside Wagtail's preview/publication workflow must call
``prepare_post_media(post)`` explicitly after saving. The legacy
``sync_media`` and ``create_renditions`` save keyword arguments remain as
explicit opt-ins, but now default to ``False``. Media references inside custom
``CAST_POST_BODY_BLOCKS`` blocks are not synchronized automatically.

Derived Media Metadata
======================

Audio duration and file-size metadata, video posters, and transcript speaker
mappings are also explicit synchronous operations. The built-in admin forms and
API upload endpoints invoke the appropriate service automatically. Programmatic
callers should use:

.. code-block:: python

    from cast.media_derivation import (
        save_audio_with_derivations,
        save_transcript_with_derivations,
        save_video_with_derivations,
    )

    save_audio_with_derivations(audio)
    save_video_with_derivations(video)
    save_transcript_with_derivations(transcript)

Plain ``Audio.save()``, ``Video.save()``, and ``Transcript.save()`` calls do no
probing, poster generation, or speaker-mapping synchronization. The legacy
audio ``duration``/``cache_file_sizes`` and video ``poster`` save keywords
remain explicit opt-ins. ``Transcript.save(sync_speaker_mappings=True)`` is the
equivalent compatibility form for transcript writes.

Rendition Management
====================

Image renditions are automatically created based on usage context. The system supports:

- Regular image slots with configurable dimensions
- Gallery-specific renditions
- Bulk pre-generation for performance

Performance Optimization
========================

A repository loads everything that a page or feed shows. Once renditions and audio sizes are stored, the
number of queries does not depend on the number of posts or images; only embedded content adds one query
each. :ref:`performance_overview` lists it.

Theme System
============

Templates are resolved through a flexible hierarchy:

1. Session-based theme selection
2. Blog-level configuration
3. Site-wide default
4. Built-in templates

Feed Support
============

Specialized repositories and methods optimize feed generation:

- Minimal queries for large feeds
- Proper caching headers
- Support for both RSS and podcast feeds
- Podcast feed caches include episode number, episode type, and season
  number/name so cached feed rendering remains query-free
