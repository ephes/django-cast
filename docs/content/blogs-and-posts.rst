################
Blogs and Posts
################

Django Cast organizes content using Wagtail's page hierarchy. Blogs serve as containers for posts, providing a structured way to publish and organize your content.

.. _blog_overview:

*****
Blogs
*****

A Blog is an index page that contains and displays a collection of posts. It serves as both a container and a listing page for your content.

Blog Fields
===========

Title
-----

The `title` field serves multiple purposes:

- Displays as the blog name on the index page
- Populates the `title` attribute in RSS/Atom feeds
- Used in page titles and breadcrumbs

Subtitle
--------

The `subtitle` field is used for the `itunes:subtitle` element in podcast feeds and for the `subtitle` attribute on the podlove player when the blog contains podcast episodes.

Description
-----------

The `description` field:

- Populates the `description` attribute in feeds
- Displays on the blog index page in default templates
- Provides context for search engines

Email
-----

Contact address for the blog. This is used in feeds and can be displayed in templates.

Author
------

The `author` field identifies the blog owner and populates several feed attributes:

- `itunes:author`
- `itunes:name`
- `author_name` in Atom feeds
- `itunes:author` of a podcast episode whose owner has no full name

Template Base Dir
-----------------

The `template_base_dir` field acts as a theme switcher, allowing you to:

- Select different visual themes for your blog
- Override default templates
- Customize the look without code changes

For more information, see :doc:`/features/themes`.

Cover Image
-----------

The blog's cover image serves as:

- Default social media preview image for the blog
- Fallback for posts without their own cover image
- Visual identity for your blog

The `cover_alt_text` field provides accessibility text for screen readers.
Social previews use an automatically generated 1200x630 rendition with focal point
cropping.

SEO Settings
============

Promote > Title
---------------

The SEO title shown in search engine results linking to the blog. If not set, the main title is used.

Promote > Description
---------------------

The meta description shown in search engine results. This should be a compelling summary that encourages clicks.

Promote > NoIndex
-----------------

When the `noindex` field is checked:

- The blog and all its subpages are excluded from search engines
- Useful for private or staging blogs
- Inherits to all child posts
- Every HTML page of the blog (index, posts, episodes, transcripts, the feed
  page, the newsletter pages and the Twitter player card) is sent with the header
  ``X-Robots-Tag: noindex, nofollow``, whatever the theme. Themes may add a
  robots meta tag as well (see :doc:`/features/themes`). The RSS and Atom
  feeds stay unchanged, so podcast apps can still subscribe.

Sitemap
-------

With Wagtail's sitemap (``wagtail.contrib.sitemaps``), a blog or podcast
reports the newest ``last_published_at`` of its live, public posts as its
``lastmod``, or its own publication time when that is newer. The post list
changes with every published post even when the blog page itself is not
republished. Drafts and posts behind a view restriction do not count.

Comments
========

The `comments_enabled` field controls whether commenting is allowed on posts within this blog. Individual posts can override this setting. For more information about comments and spam filtering, see :doc:`/features/comments`.

.. _post_overview:

*****
Posts
*****

Posts are individual content pages that belong to a blog. They support rich content through Wagtail's StreamField system.

Post Fields
===========

Basic Information
-----------------

**Title**
  The post's headline, displayed prominently on both index and detail pages.

**Slug**
  URL-friendly version of the title. Auto-generated but can be customized.

**Visible Date**
  The date shown for the post. It also sorts the post on the blog index and in the feeds, which makes it useful for backdating content. It does not decide when the post appears: a published post with a future date is public right away. To publish later, see :ref:`scheduling_posts`.

Cover Image
-----------

Each post can have its own cover image used for:

- Social media previews (Open Graph and Twitter cards)
- Visual element on blog index pages
- Hero image on post detail pages

The `cover_alt_text` field ensures accessibility.

If no cover image is set, the parent blog's cover image is used as a fallback.
Social previews use an automatically generated 1200x630 rendition with focal point
cropping.

**Tip**: Generate cover images using `shot-scraper <https://github.com/simonw/shot-scraper>`_:

.. code-block:: shell

    uvx install shot-scraper
    shot-scraper install  # installs chromium headless
    shot-scraper shot https://example.com/blog/my-post/ -w 800 -h 400 --retina --quality 60

Organization
------------

**Categories**
  Major topic areas for organizing posts. Posts can belong to multiple categories.

**Tags**
  More specific topics for fine-grained organization and filtering.

SEO Settings
------------

**Promote > Title**
  Custom title for search results and social media. Used for `og:title` and `twitter:title` meta tags.

**Promote > Description**
  Meta description for search results. Used for `og:description` and `twitter:description` meta tags.
  When it is empty, those tags use the first 60 words of the overview section, then the title.

Content Structure
=================

Posts use a StreamField with two main sections. Episodes inherit the same body
field from posts.

Overview Section
----------------

The overview section contains content that appears:

- On the blog index page
- In RSS/Atom feeds (both overview and detail sections are included)
- As excerpts in search results

Use this for summaries, key points, or teasers that encourage readers to click through.

Detail Section
--------------

The detail section contains the full article content that appears only on the post's individual page. This is where your main content goes.

Available Content Blocks
------------------------

Both sections support these built-in block types:

- **Paragraph**: Rich text with formatting, links, lists, and ``h2``/``h3``/``h4`` headings
- **Image**: Single responsive images
- **Gallery**: Multiple images with lightbox functionality
- **Embed**: External content (YouTube, Twitter, etc.)
- **Video**: Self-hosted video files
- **Audio**: Audio files with the Podlove Web Player
- **Code**: Syntax-highlighted code blocks

django-cast no longer provides a standalone Heading block. Authors add
headings inside Paragraph blocks with Wagtail's rich-text heading controls so
the heading level is part of the content.

Projects can append site-specific blocks to either section with
``CAST_POST_BODY_BLOCKS``. Custom blocks render through the same post detail,
index/list preview, feed, API HTML, and Wagtail preview paths as the built-in
blocks. Media references inside custom blocks are not synced to the post media
relationships; automatic media sync is limited to the built-in image, gallery,
video, and audio blocks.

For detailed information about content blocks, see :doc:`/content/streamfield`.

Accessibility Baseline
======================

When adding optional UI blocks (author bios, related posts, share links, newsletter CTAs), follow these baseline requirements:

- Use semantic headings that preserve the page hierarchy.
- Provide meaningful link text or `aria-label` attributes (for example, "Share on LinkedIn").
- Ensure buttons and form controls have associated labels.
- Treat decorative images as empty `alt=""`; provide descriptive alt text for avatars and logos.
- Keep keyboard focus visible and consistent with theme tokens.
- Maintain WCAG 2.1 AA contrast ratios for text and UI controls.
- Use `aria-expanded` and `aria-controls` when content is collapsible.

Media in Posts
==============

Posts automatically track all media used within them:

- Images are extracted from image blocks and galleries
- Videos from video blocks
- Audio from audio blocks

This enables:

- Efficient media management
- Bulk operations on post media
- Performance optimization through prefetching

Comments
--------

Individual posts can override the blog's comment settings. Use this to:

- Disable comments on specific posts
- Enable comments only for certain content

Publishing Workflow
===================

Draft Management
----------------

1. Create posts as drafts to work on them over time
2. Use Wagtail's preview feature to see how they'll look
3. Publish when ready, or :ref:`schedule the publication <scheduling_posts>`

.. _scheduling_posts:

Scheduling Posts
----------------

Posts and episodes are scheduled with Wagtail's publishing schedule, not with
the visible date:

1. Leave the visible date alone if the post should show the scheduled date and
   time. Change it only if the post should show another date
2. In the page editor, open the **Status** side panel, choose **Set schedule**,
   enter the date and time under **Go live date/time** and save the schedule
3. Select **Schedule to publish**. The post stays a draft until its time comes.
   After later changes, select it again, otherwise the earlier version goes live

Wagtail publishes the post the next time its ``publish_scheduled`` management
command runs after that time. Nothing is published if the command never runs,
so the site has to run it regularly, for example every few minutes from cron or
a systemd timer (:ref:`scheduled_publishing`).

When a scheduled post goes live for the first time, its visible date becomes the
**Go live date/time**, so the feeds, the blog index and the post itself show the
same date. The time of the ``publish_scheduled`` run does not matter. This only
replaces the date that django-cast suggested for the new draft:

- A date that you changed stays, also if it is in the past.
- Posts that were published before keep their date, whatever you change or
  schedule later.
- django-cast does not know who set the date of drafts from releases before
  0.2.71 or of posts created by your own code, so it leaves those dates alone.
  Set the visible date yourself for them. Your code can store the date in
  ``automatic_visible_date``, too, to mark it as replaceable.
- Publishing without a schedule does not change the visible date.

A theme or site that replaces ``content_panels`` or ``base_form_class`` of posts
or episodes needs ``cast.wagtail_panels.VisibleDatePanel`` for the visible date and
``cast.models.pages.PostForm`` as the base of the form. Otherwise the date of a
draft created there counts as set by hand.

A published post with a visible date in the future is public right away, at the
top of the blog index and the feeds.

URL Structure
=============

Posts follow this URL pattern:

.. code-block:: text

    /blog-slug/post-slug/

For example:

- Blog: "Tech Blog" (slug: `tech-blog`)
- Post: "Django Best Practices" (slug: `django-best-practices`)
- URL: `/tech-blog/django-best-practices/`
