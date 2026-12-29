.. _feeds_overview:

*****
Feeds
*****

Django Cast provides comprehensive feed support for both blogs and podcasts, with RSS and Atom formats, iTunes metadata, and performance optimizations.

Feed Detail Page
================

Each blog and podcast has a dedicated feed detail page at ``<slug>/feed/``
(URL name ``cast:feed_detail``) that lists all available feeds in one place:

- **Blog RSS and Atom feed** links (for all blogs)
- **Platform links** — Apple Podcasts, Spotify, YouTube (for podcasts, when the
  corresponding key is set in ``CAST_FOLLOW_LINKS``)
- **Podcast feeds** table with the audio formats (MP3, M4A, OGA, OPUS) that have
  an episode, in both RSS and Atom, the feed with the most episodes first (for
  podcasts only). With :ref:`CAST_FEED_ALL_EPISODES <cast_feed_all_episodes>` the
  MP3 feed always comes first, because it is the one to submit to directories

The navbar RSS icon links to this page instead of the raw XML feed. Custom
themes without a ``feed_detail.html`` template automatically fall back to the
plain theme.

Feed XML endpoints use shared response caches, and the feed detail page is also
public. These endpoints are available only for live blogs and podcasts without
Wagtail login, password, or group restrictions on the page or any ancestor.
Restricted pages return 404; django-cast does not expose authenticated private
feeds.

A feed request returns 404 if its selected blog or podcast is deleted before the
repository reloads it from the database.

The template receives the following context variables:

- ``blog`` — the Blog or Podcast instance
- ``is_podcast`` — boolean, ``True`` for podcasts
- ``blog_feed_url`` — URL to the blog RSS XML feed
- ``blog_atom_feed_url`` — URL to the blog Atom XML feed
- ``template_base_dir`` — the active theme name
- ``podcast_feeds`` — list of dicts with ``format``, ``format_label``,
  ``rss_url``, ``atom_url`` (podcasts only)
- ``apple_podcasts_url`` — Apple Podcasts URL from settings, or ``None``
  (podcasts only)
- ``spotify_url`` — Spotify URL from settings, or ``None`` (podcasts only)
- ``youtube_url`` — YouTube URL from settings, or ``None`` (podcasts only)

RSS and Atom entries use descending ``visible_date``, then descending primary
key for equal dates. Blog feed limits select entries
in this same order; podcast feeds retain the complete archive for the requested
audio format.

Feed Types
==========

Blog Feeds
----------

Blog feeds are available in RSS and Atom formats, automatically generated from your blog content:

- RSS 2.0 feed at ``<slug>/feed/rss.xml``
- Atom 1.0 feed at ``<slug>/feed/atom.xml``
- Feed fields populated from Blog model: title, description, author
- Automatic inclusion of post content (overview and detail sections). Set
  ``CAST_FEED_BODY_ONLY`` to leave out title, note about comments, date and author,
  which most themes put before the text (:doc:`/reference/settings`)

Blog RSS item GUIDs are based on the post UUID with ``isPermaLink="false"``, so
they are stable across slug and URL changes. Feed readers that subscribed before
UUID-based GUIDs were introduced see each existing post once as new; from then on
the GUIDs remain constant.

Podcast Feeds
-------------

Podcast feeds extend blog feeds with additional podcast-specific features:

- iTunes podcast metadata (artwork, categories, explicit content marking)
- Podcast RSS reports a single ``lastBuildDate`` based on the latest date among
  the included episodes. If no episode is included, it uses the podcast's
  publication timestamp when available and otherwise omits the element.
- Optional episode publishing metadata for iTunes and Podcasting 2.0:
  episode number, episode type, and season
- Audio file enclosures for episode distribution
- Multiple audio format support with separate feeds per format
- RSS at ``<slug>/feed/podcast/<audio_format>/rss.xml``
- Atom at ``<slug>/feed/podcast/<audio_format>/atom.xml``
- Chapter marks support for enhanced navigation
- Transcript URLs included in feeds (WebVTT and DOTE formats)

A site whose episodes come in different formats can set
:ref:`CAST_FEED_ALL_EPISODES <cast_feed_all_episodes>`: every feed then lists all
episodes, each with the file it has. Submit the MP3 feed to podcast directories.

Without that setting, each RSS/Atom format feed omits episodes whose audio has no file name in that
format. For example, an MP3-only episode remains in the MP3 subscription and is absent
from the M4A subscription. A missing format does not break the entire feed;
Wagtail view restrictions continue to exclude private episodes. Selection uses
the stored file field without a storage existence request per entry. Size
metadata is refreshed by normal audio derivation. A size not yet bound to the
current file name is read from storage and, when that read succeeds, cached, so
later feed renders do not issue a storage request per enclosure. A lookup that
fails because the file is missing or unreadable (``OSError``/``ValueError``)
reports zero bytes and is retried on the next render; other storage errors
propagate. A cached size stays in use until derivation refreshes it (see
:doc:`/media/audio-and-transcripts`).

Feed Fields
===========

Standard Fields
---------------

These fields are populated from the Blog/Podcast model:

- **Title**: From the blog's title field
- **Description**: From the blog's description field
- **Author**: Populates both iTunes and Atom feed author tags
- **Link**: Canonical URL to the blog/podcast homepage
- **Language**: Configurable per blog instance

Podcast-Specific Fields
-----------------------

Additional metadata for podcast feeds:

- **iTunes Artwork**: High-resolution podcast cover image. Apple Podcasts only
  accepts square JPEG or PNG artwork of 1400 to 3000 pixels, so the feeds do
  not publish the uploaded original: ``itunes:image`` and the RSS/Atom
  ``<image><url>`` point to a square JPEG made from it, center-cropped and
  scaled down to at most 3000 pixels per side (a smaller original keeps its
  size; transparent areas become white). The JPEG is made whenever the artwork
  is saved with a new original, also when the storage keeps the file name, and
  is written together with the original. It is stored under
  ``cast_images/itunes_artwork/feed/`` and recorded in the artwork's
  ``feed_image`` field, so ``media_stale`` keeps it; the JPEG of a replaced
  original is no longer referenced and ``media_stale --delete`` removes it once
  it is old enough. Migration ``cast.0097`` makes the JPEG for existing
  artwork. If the original cannot be read, the save logs a warning and the
  feeds use the original's URL. Feed renders only read the stored name. Known
  limit: two uploads saved at the same moment to the same artwork, under the
  same file name on a storage that overwrites files, can pair one upload's
  original with the other's JPEG; saving the artwork again repairs it. RSS
  and Atom resolve relative storage URLs against the feed request and retain
  absolute artwork URLs from external storage.
- **Transparent Artwork**: An app with a dark mode shows the white areas of the
  JPEG as a white tile. When the uploaded original has transparent areas, RSS
  and Atom podcast feeds therefore offer it as well, for apps that support the
  Podcasting 2.0 tag `podcast:image
  <https://github.com/Podcastindex-org/podcast-namespace/blob/main/docs/tags/image.md>`_::

      <podcast:image href="https://…/logo-0997c5579be4.webp" purpose="artwork"
                     type="image/webp" aspect-ratio="1/1" width="3000" alt="My Podcast"/>

  ``itunes:image`` and ``<image><url>`` stay the JPEG, so Apple Podcasts and
  apps without support for the tag see no difference. The original has to be a
  square WebP, PNG or AVIF of at most 3000 pixels per side and 5 MiB with at
  least one transparent pixel; ``type`` follows from the file's content, not
  its name. Other originals add no tag. The feeds link an unchanged copy
  that is made when the artwork is saved, is named after its content and is
  recorded in the ``feed_transparent_image`` field. A replaced original thus
  gets a new URL even on a storage that keeps the file name, and apps and CDNs
  do not go on showing the old cover. Migration ``cast.0102`` makes the copy for
  existing artwork; ``media_stale`` treats it like the JPEG.
- **iTunes Subtitle**: From the blog's subtitle field
- **iTunes Categories**: Leave blank or enter a JSON object such as
  ``{"Technology": ["Gadgets"], "Arts": []}``. Category and subcategory names
  must be nonblank text suitable for XML attributes. The Wagtail page editor and
  the Django admin reject other values on every save, so an editor must correct
  a stored legacy value before saving the podcast again. Saves outside these
  forms, for example during automatic episode numbering, still accept legacy
  values. Feeds omit invalid legacy categories or subcategories and keep the
  valid entries.
  With the guided podcast form (:ref:`guided_podcast_form`) editors choose them
  from Apple's list instead, and saving without a change keeps a stored legacy value.
- **Explicit Content**: Content rating flag, as ``yes``, ``no`` or ``clean``, or as
  ``true`` or ``false`` with ``CAST_FEED_EXPLICIT_TRUE_FALSE`` (:doc:`/reference/settings`)
- **Podcast Type**: Optional ``episodic`` or ``serial`` channel ordering value
  emitted as ``itunes:type`` only when explicitly configured.
- **Episode Enclosures**: Audio files with proper MIME types and complete addresses,
  also when ``MEDIA_URL`` is only a path such as ``/media/``
- **Episode Author**: ``itunes:author`` of an episode is the podcast's author,
  whichever account owns the page. Without an author, the element is left out
  instead of being empty.
- **Episode Duration**: Calculated from audio files and emitted as
  ``itunes:duration`` in ``H:MM:SS``. An episode whose audio has no duration
  yet gets no ``itunes:duration`` element (never an empty one), and the feed
  render logs a warning naming the episode.
- **Episode Number**: Optional positive integer emitted as ``itunes:episode``
  and ``podcast:episode``
- **Episode Type**: Optional ``full``, ``trailer``, or ``bonus`` value emitted
  as ``itunes:episodeType`` only when explicitly set; a blank value omits the
  tag and is equivalent to ``full``
- **Season**: Optional reusable season object scoped to the podcast. Positive
  season numbers are emitted as ``itunes:season`` and ``podcast:season``; a
  season name is emitted as the Podcasting 2.0 ``name`` attribute.
- **Chapter Marks**: Time-indexed navigation points
- **Transcripts**: Links to the VTT and DOTE transcript files that exist

- **Contributors**: Visible episode contributors appear as ``podcast:person``
  elements in RSS and Atom. Both formats use the episode contributor field's
  role choices and omit the role attribute for unrecognized legacy values.

Podlove Simple Chapters
~~~~~~~~~~~~~~~~~~~~~~~

Podcast RSS and Atom feeds include inline Podlove Simple Chapters for episodes
that have chapter marks. The ``psc`` namespace is declared on each emitted
``psc:chapters`` element, not on the feed root, so feeds and episodes without
chapter marks remain unchanged.

The emitted shape is::

    <psc:chapters version="1.2" xmlns:psc="http://podlove.org/simple-chapters">
      <psc:chapter start="00:01:23" title="Intro"/>
      <psc:chapter start="00:04:56.789" title="Topic"/>
    </psc:chapters>

(The feed serializer emits self-closing empty elements and sorts element
attributes alphabetically.)

Chapter ``start`` values use ``HH:MM:SS`` for whole seconds, ``HH:MM:SS.mmm``
for exact milliseconds, and ``HH:MM:SS.ffffff`` when microseconds are needed.
The `Podlove Simple Chapters 1.2 specification
<https://podlove.org/blog/podlove-simple-chapters-1.2/>`_ uses Normal Play Time,
whose fractional part supports that precision. Existing starts within one
millisecond remain distinct and ordered. The output includes the ``start``
and ``title`` attributes.

Chaptered episodes also include a Podcasting 2.0 external chapters reference::

    <podcast:chapters type="application/json+chapters" url="https://example.com/chapters/<audio pk>/?episode_id=<episode pk>"/>

The stable endpoint path is ``chapters/<audio pk>/?episode_id=<episode pk>``.
It accepts ``GET`` and ``HEAD``. Other methods return ``405 Method Not Allowed``
before audio lookup. Authorized responses for restricted pages use
``Cache-Control: private, no-store``.
``application/json+chapters`` is the Podcasting 2.0 specification's literal media-type
string, not ``application/chapters+json``.
It returns ``application/json+chapters`` with this body shape::

    {
      "version": "1.2.0",
      "chapters": [
        {"startTime": 83, "title": "Intro"},
        {"startTime": 83.125, "title": "Next",
         "url": "https://example.com/notes", "img": "https://example.com/next.jpg"}
      ]
    }

``startTime`` values are seconds: integers for whole seconds, with up to six
fractional digits otherwise. A chapter can also include its link (``url``)
and image (``img``). Each field appears only when the stored value is a valid
absolute HTTP or HTTPS URL. The chapter remains navigable if either is missing
or invalid.

Access to the endpoint uses the same
audio-access checks as public audio and transcript endpoints: the supplied
``episode_id`` must reference the audio and be viewable by the requester.
Denied requests raise ``Http404`` so object existence is not leaked. Authorized
requests for audio without chapter marks return a valid empty chapters document.

RSS item GUIDs remain based on the episode UUID with
``isPermaLink="false"``. Episode numbers, episode types, and seasons are
publishing metadata only; changing them does not change feed identity.

.. _external_episode_guids:

Keeping the GUIDs of a Moved Podcast
------------------------------------

Podcast apps recognize episodes by their GUID and download an episode again when
it changes. When a podcast moves to django-cast from another host, store the text
of each old ``<guid>`` in ``Episode.external_guid`` (**External GUID** under
**Podcast publishing metadata** in the episode editor). All podcast feeds of the
episode then use that value unchanged: as ``<guid>`` in RSS and Atom, and also as
the entry's ``<id>`` in Atom. Episodes without a value keep the UUID-based GUID,
and their Atom ``<id>`` remains the episode URL.

The feeds always write ``isPermaLink="false"``, also when the GUID is a URL and
the old feed said ``true``. That URL belongs to the previous host; the address of
the moved episode is its ``<link>``. Apps compare the GUID text, not this
attribute.

Two episodes of one podcast cannot have the same GUID. Validation also refuses an
external GUID that equals the UUID of another episode. A scheduled publication
with a GUID that was taken in the meantime is rejected and logged. Different
podcasts may use the same value. Copying an episode in Wagtail clears the field
and gives the copy a new UUID; an alias keeps the GUID of its source. If a feed
contains both, it lists only the source, because apps know an episode by its GUID.
This also holds after **Convert alias into an ordinary page**, which keeps the GUID,
as long as the page has the same audio.
To offer the episode a second time in the same podcast, copy it instead.
An alias in another podcast stays in the feeds of that podcast.

An import can use the field to find episodes from an earlier run:

.. code-block:: python

    from cast.models import Episode

    # The text of <guid> in the old feed, without surrounding whitespace.
    guid = "https://old-host.example/?p=123"

    episode = Episode.objects.child_of(podcast).filter(external_guid=guid).first()
    if episode is None:
        episode = Episode(
            title="Moved episode",
            slug="moved-episode",
            visible_date=published_at,
            podcast_audio=audio,
            external_guid=guid,
        )
        podcast.add_child(instance=episode)  # ValidationError for a duplicate GUID

Wagtail validates only title and slug when code saves a page with ``live=False``.
Call ``episode.full_clean()`` after adding such a draft to check its GUID early;
otherwise a duplicate is refused on publication. Moving an existing episode page
to another podcast and saving with ``clean=False`` skip the check as well. Leave
the field blank if the old feed has no ``<guid>``.

Checking an Episode Before Publication
--------------------------------------

In the Wagtail episode editor, **Feed check** lists the audio formats that
can include the episode after publication and the formats that are missing.
Save a draft to refresh the check after changing the audio or cover. The page
shown after a failed submission leaves the check out; it returns when the
editor is opened again.
A missing duration omits the ``itunes:duration`` tag. The panel also flags
episode covers without alt text. Feed artwork is configured on the podcast.
When the episode or one of its parent pages has a view restriction, the check
says so instead: public feeds leave restricted episodes out.

Backfilling Podcast Metadata
----------------------------

Existing podcasts do not need a data migration. The new episode number,
episode type, and season fields are optional and feeds omit the corresponding
tags until values are set.

When backfilling from imported source metadata, copy only values that are valid
for the django-cast fields: positive integer episode numbers, positive integer
season numbers, and one of ``full``, ``trailer``, or ``bonus`` for episode
type. Leave legacy values such as ``0``, blank numbers, decimal episode numbers,
or host-specific display labels unset until a project-specific mapping is
chosen. Keep imported GUIDs (:ref:`external_episode_guids`) or django-cast UUIDs
as feed identity; do not derive
identity from episode or season numbers.

Feed Generation
===============

Repository Pattern
------------------

Feeds use the FeedContext pattern for optimized generation:

.. code-block:: python

    from cast.models.repository import FeedContext, feed_posts

    repository = FeedContext.create_from_django_models(
        request=request, blog=podcast, post_queryset=feed_posts(podcast, is_podcast=True)
    )

Performance
-----------

Building a feed takes far longer than rendering a page, because it holds every episode, or every post
up to ``CAST_BLOG_FEED_ITEM_LIMIT``. Once audio sizes and image renditions are stored, the number of
database queries stays the same however many entries there are; only embedded content, such as a
video from another site, adds one query each. A finished feed is
cached for five minutes (`Cache Duration`_), and clients that send its ``ETag`` get a short
answer without the content (`Conditional Requests`_). :ref:`performance_overview` has
measurements.

Host and Site Configuration
---------------------------

Feed slug lookup requires a Wagtail site. Wagtail selects the site for the
request or falls back to its configured default site. If neither resolves, the
feed detail and XML endpoints return 404. Lookup includes the site's root
page and its descendants, so a blog or podcast can serve as the site root.

Feed self URLs and relative channel links use the request host validated by
Django's ``ALLOWED_HOSTS``, which supports sites served from more than one
configured hostname. Cached feed responses are scoped to that host. Item URLs
continue to follow Wagtail site routing. Internal page links in rich text
inside item descriptions are written as absolute URLs (the page's full Wagtail
URL), so they resolve in feed readers; HTML pages keep relative links. Links to documents and all
other addresses that start with a slash in ``href`` and ``src`` get the request host.
Feed rendering does not replace
Django's process-wide current ``Site`` with request data. When
``django.contrib.sites`` is installed, ``SITE_ID`` must identify an existing
``django_site`` row (or, without ``SITE_ID``, the request host must match one);
otherwise feed generation raises an explicit configuration error. Without the
Sites app, Django's request-local ``RequestSite`` fallback is preserved.

Rich-text batches resolve only page targets missing from the context-local URL
cache. A lookup primes both localized relative and absolute forms, including
missing targets (which still render as ``<a>``). Repeated mixed batches reuse
those results. Cache state resets when the active language changes, and remains
isolated between contexts. Django's request-started and request-finished signals
clear entries on HTTP request boundaries, including reused WSGI threads.
Outside HTTP requests, call ``PageLinkHandlerWithCache.clear_cache()`` between
independent renders. Repository builders also clear the cache before priming it.

API Access
==========

Feeds are also available via the REST API:

- ``/api/posts/`` - JSON feed of blog posts
- ``/api/episodes/`` - JSON feed of podcast episodes
- Supports filtering, pagination, and field selection
- Machine-readable alternative to XML feeds

Configuration
=============

Post date index
---------------

Migration ``0083_post_feed_boundary_index`` adds a composite post date/ID index.
Run the normal ``migrate`` command after upgrading. Creating the index can lock
the post table; schedule the migration appropriately for large installations.

Feed Limits
-----------

Feeds include all eligible live, publicly accessible entries by default.
Podcast feeds additionally require podcast audio. ``CAST_FEED_ITEM_LIMIT`` is
not implemented and setting it has no effect.

Set ``CAST_BLOG_FEED_ITEM_LIMIT`` to keep only the newest entries in the blog
feeds (``latest_entries_feed`` and ``latest_entries_atom_feed``):

.. code-block:: python

    CAST_BLOG_FEED_ITEM_LIMIT = 50

Feed readers keep entries they have already fetched, so a limited blog feed
does not remove older posts for existing subscribers. Podcast feeds always
include every episode: most podcast apps show only the episodes that are
currently in the feed, so a limit would hide the back catalog.

Follow Links
------------

Configure platform links shown on the feed detail page for podcasts:

.. code-block:: python

    CAST_FOLLOW_LINKS = {
        "apple_podcasts": "https://podcasts.apple.com/...",
        "spotify": "https://open.spotify.com/show/...",
        "youtube": "https://www.youtube.com/@...",
    }

Cache Duration
--------------

The built-in XML feed routes cache responses for five minutes, in the cache
named by ``CACHE_MIDDLEWARE_ALIAS`` (``default`` unless you change it).
``CAST_FEED_CACHE_TIMEOUT`` is not implemented and setting it has no effect.
The feed root's public accessibility is rechecked before serving cached output.
When a Wagtail view restriction (login, password, or group) is added to or
removed from any page and the change commits, every cached feed response is
retired: the feed cache key carries a generation that the change rotates. A
feed render already in flight during the change stores its response under the
old generation, so no later request is served the stale entry. The generation
lives in the same cache as the feeds; with a per-process
cache such as ``LocMemCache`` only the process that committed the change sees
the rotation, so use a shared cache backend in multi-process deployments.
When the generation is missing, the request uses the token it successfully adds
to the cache. If another request adds a token first, it reads the winning token.

Other entry changes (edits, unpublishing, deletion) can remain in a warm
response until it expires. Downstream HTTP caches and proxies are not purged;
a cached feed is not an immediate-revocation mechanism outside this
application.

Conditional Requests
--------------------

Feed responses carry a weak ``ETag`` computed from the XML body. A client that
sends a matching ``If-None-Match`` header gets ``304 Not Modified`` without a
body, including when the response comes from the five-minute cache. This saves
most of the bandwidth for podcast clients that poll often, such as Apple
Podcasts and Spotify.

``If-Modified-Since`` alone never produces a ``304``. The ``Last-Modified``
header reflects only the newest entry's date, so it does not change when an
older entry is edited or removed.

Best Practices
==============

1. **Use Descriptive Titles**: Feed titles should clearly identify your content
2. **Set Appropriate Descriptions**: Descriptions appear in feed readers
3. **Configure Author Information**: Improves attribution and discoverability
4. **Optimize Images**: Use appropriate resolutions for podcast artwork
5. **Share the Cache**: Finished feeds are cached for five minutes; use a backend that all processes share
6. **Monitor Feed Validation**: Ensure feeds validate against standards

Feed Validation
===============

Validate your feeds with these tools:

- `W3C Feed Validator <https://validator.w3.org/feed/>`_ for RSS/Atom
- `Cast Feed Validator <https://castfeedvalidator.com/>`_ for podcasts
- `Apple Podcasts Feed Validator <https://podcastsconnect.apple.com/>`_

Troubleshooting
===============

Common Issues
-------------

1. **Missing Enclosures**: Ensure episodes have ``podcast_audio`` set
2. **Invalid Characters**: Control characters that XML does not allow are removed
   from all feed texts and attributes; one that separates words, such as a
   vertical tab, becomes a space. The stored content does not change
3. **Large Feed Size**: Feeds include the complete eligible archive unless
   ``CAST_BLOG_FEED_ITEM_LIMIT`` limits the blog feeds; podcast feeds have no item
   limit. Serve feeds compressed (for example gzip or brotli at the reverse
   proxy), rely on the ``ETag``/``304`` support, and consider
   ``CAST_FEED_ITUNES_SUMMARY = False`` to drop the duplicated episode
   descriptions. Measure response size and generation cost before choosing
   deployment-specific caching or customization.
4. **Cache Issues**: Clear cache after major content updates

Feed autodiscovery
==================

Pages with a public blog in their template context advertise its RSS and Atom
feeds in the HTML head. Podcasts list the MP3 and M4A enclosure feeds first,
in that order. The built-in themes omit links for restricted blogs and slugs
that cannot resolve uniquely on the current site. With a custom URLconf, only
the feed routes it exposes are advertised. Blog index and post detail pages
compute the links together with the rest of their render data, once per request.
