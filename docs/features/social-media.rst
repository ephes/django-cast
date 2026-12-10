.. _social_media:

************
Social Media
************

Django Cast automatically generates Open Graph and Twitter Card meta tags
for posts and episodes, enabling rich social previews when links are shared.

.. _social_cover_images:

Social Cover Images
===================

Cover images are the primary visual element in social previews. Django Cast
uses a two-level fallback for the cover image:

1. The post's or episode's own ``cover_image`` field (set in the Wagtail
   editor).
2. The parent blog's ``cover_image`` field as a fallback.

If neither is set, no image meta tags are emitted.

The social preview image uses a **1200x630 JPEG** rendition through Wagtail's
focal-point-aware cropping (rendition spec:
``fill-1200x630|format-jpeg|jpegquality-75``). This matches the 1.91:1 aspect
ratio recommended by most social platforms. Wagtail does not upscale a smaller
source, so use an image at least 1200x630 when those exact output dimensions are
required. The URL and actual rendition dimensions are emitted so social
scrapers can fetch and describe the result correctly.

To customize the social preview image for a post, set the **Cover image**
field in the Wagtail editor. Choose an image with a
:doc:`focal point </media/images-and-galleries>` set for best results with
the fill-crop.

The ``cover_alt_text`` field provides alt text for the social image. Set this
in the Wagtail editor alongside the cover image.

.. _og_twitter_meta_tags:

Open Graph and Twitter Card Meta Tags
======================================

Post templates emit meta tags inside a ``{% block social_meta %}`` block,
which is nested inside ``{% block meta %}``. Theme authors can override this
block to customize social meta output. The default post metadata is rendered by
``cast/includes/post_social_meta.html`` so the built-in Bootstrap 4 and plain
themes share the same fallbacks and structured-data contract. External themes
must opt into that partial; cast-bootstrap5 0.0.77 does so, while other themes
retain their own metadata behavior until updated.

Blog Posts
----------

Posts use the ``summary_large_image`` Twitter card type when a social cover is
available and the image-optional ``summary`` type otherwise. The following
meta tags are generated:

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Meta Tag
     - Source
   * - ``twitter:card``
     - ``"summary_large_image"`` with a cover, otherwise ``"summary"``
   * - ``twitter:title``
     - ``page.seo_title``, falling back to ``page.title``
   * - ``twitter:description``
     - ``page.search_description``, falling back to the post's teaser, then ``page.title``
   * - ``twitter:image``
     - ``social_cover_image_url`` (1200x630 rendition)
   * - ``twitter:image:alt``
     - ``cover_alt_text``
   * - ``og:url``
     - ``absolute_page_url``
   * - ``og:title``
     - ``page.seo_title``, falling back to ``page.title``
   * - ``og:description``
     - ``page.search_description``, falling back to the post's teaser, then ``page.title``
   * - ``og:image``
     - ``social_cover_image_url``
   * - ``og:image:alt``
     - ``cover_alt_text``
   * - ``og:image:width``
     - ``social_cover_image_width`` (only if image exists)
   * - ``og:image:height``
     - ``social_cover_image_height`` (only if image exists)
   * - ``og:type``
     - ``"article"``
   * - ``og:site_name``
     - Parent blog title
   * - ``article:published_time``
     - First publication time, falling back to the post's visible date
   * - ``article:modified_time``
     - Last publication time, falling back to the post's visible date

Post pages also emit a canonical link and ``BlogPosting`` JSON-LD containing
the canonical URL, title, description, publication/modification dates, author,
and social image when available. Image tags are omitted entirely when neither
the post nor its parent blog has a cover; empty image URLs are not emitted.

The ``seo_title`` and ``search_description`` fields are standard Wagtail
page fields. Set them in the **Promote** tab of the Wagtail editor or through
the editor API. A blank or whitespace-only description falls back to the first
60 words from the overview’s rich-text paragraphs. Line breaks and block
boundaries (such as list items) separate words, while inline formatting can
span part of a word. Newsletter emails use the same teaser (``Post.teaser``, ``cast.teaser.post_teaser``). A post
without overview text falls back to ``page.title``, and an empty SEO title
falls back to ``page.title`` as well, so older content never emits blank Open
Graph or Twitter titles/descriptions. A concise explicit description remains
recommended.

Podcast Episodes
----------------

Episodes with an attached ``podcast_audio`` file reuse the shared title,
description, image, timestamp, and canonical metadata. When a social cover is
also available they select the `Twitter Player Card
<https://developer.x.com/en/docs/twitter-for-websites/cards/overview/player-card>`_
type, enabling inline audio playback directly in the Twitter/X timeline. A
coverless audio episode falls back to an image-optional ``summary`` card because
Player Cards require an image. Both paths emit ``PodcastEpisode`` rather than
``BlogPosting`` JSON-LD and use absolute player/audio URLs.

In addition to the shared tags above, episodes add:

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Meta Tag
     - Source
   * - ``twitter:card``
     - ``"player"`` (overrides ``summary_large_image``)
   * - ``twitter:player``
     - ``player_url`` (the Twitter Player view URL)
   * - ``twitter:player:stream``
     - ``podcast_audio_url``
   * - ``twitter:player:stream:content_type``
     - ``podcast_audio_mime_type``
   * - ``twitter:player:width``
     - ``480``
   * - ``twitter:player:height``
     - ``240``
   * - ``og:audio``
     - ``podcast_audio_url``

The stream URL and MIME type come from the first available M4A, MP3, OGA or
Opus source, in that order. Episode JSON-LD identifies the podcast with
``partOfSeries`` and the selected audio file with ``associatedMedia``.
Without a source, the template omits the audio tags and uses the cover-dependent ``summary_large_image``/``summary``
choice. If it has audio but no cover, Open Graph still receives ``og:audio``
while Twitter receives the valid non-player ``summary`` card.

The Twitter Player view (``cast/twitter/card_player.html``) passes the
Podlove player configuration (blog title and URL, duration and the selected audio URL) as a
``json_script`` data block. Page data never appears inside JavaScript string
literals, so titles with quotes, backslashes or ``</script>`` cannot break the
player script. Themes that override this template should keep that pattern and
load the static ``cast/js/web-player/twitter-player-bootstrap.js`` after the
Podlove embed script, the ``[data-twitter-player]`` container and the
``twitter-player-config`` element. The card page then needs no inline script.
The bundled Podlove embed still loads its player resources from
``cdn.podlove.org``, so a Content Security Policy for this page must also allow
that origin. The embed contains runtime template compilation
(``new Function``), so the policy may also need ``'unsafe-eval'``.

.. image:: ../images/twitter_card.png
  :width: 400
  :alt: Image of a Twitter Card

.. _twitter_player_view:

Twitter Player View
===================

The Twitter Player Card requires a URL pointing to an embeddable player
page. Django Cast provides this via the ``twitter_player`` view at:

.. code-block:: text

   /<blog_slug>/<episode_slug>/twitter-player/

URL name: ``cast:twitter-player``

This view renders a minimal HTML page
(``cast/twitter/card_player.html``) containing only a Podlove Web Player
play button. The page is designed to be embedded in a 480x240 iframe by
Twitter/X. If the episode or an ancestor has a Wagtail view restriction,
the embed checks the visitor's access and sends ``Cache-Control: private, no-store``
with ``Vary: Cookie, Authorization`` for permitted responses.

The player is initialized with:

- The selected audio file URL and MIME type
- The episode's duration
- The show title and URL from the parent blog

The ``player_url`` context variable is automatically set on episode detail
pages and passed to the ``episode.html`` template as an absolute URL.

Template Customization
======================

To customize the social meta tags in your theme, override the
``social_meta`` block in your ``post.html`` template:

.. code-block:: html+django

   {% block social_meta %}
     <!-- your custom meta tags -->
     <meta name="twitter:card" content="summary_large_image">
     <meta name="twitter:title" content="{{ page.seo_title|default:page.title }}">
     <!-- ... -->
   {% endblock social_meta %}

For episodes, override the same block in ``episode.html``. Use
``{{ block.super }}`` to fall back to the post-level tags when the episode
has no audio:

.. code-block:: html+django

   {% block social_meta %}
     {% if episode.podcast_audio %}
       <!-- player card tags -->
     {% else %}
       {{ block.super }}
     {% endif %}
   {% endblock social_meta %}
