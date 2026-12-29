************
Django-Admin
************

Django Cast registers several models in the Django admin with custom actions
and configuration.

Admin Actions
=============

Cache file sizes (Audio)
-------------------------

The file sizes of audio objects are cached in metadata for display purposes.
New uploads are cached automatically, but for older audio objects you can
update the cache in bulk:

1. Go to Django Admin > Audio
2. Select the audio objects to update
3. Choose "Cache file sizes" from the action dropdown

The action probes storage first and then writes only the ``size`` and
``size_file_names`` entries of formats whose stored file name is unchanged.
Titles, replaced files and other metadata saved by an editor while the action
runs are kept.

Running the action is optional for sizes cached before they were bound to a
file name: the first feed render or player request that reads such a size from
storage caches it. The action fills all sizes at once, and it is the way to
fill them when audios are read from a database the router does not write to
(see :doc:`/media/audio-and-transcripts`).

.. image:: ../images/cache_file_sizes_admin_action.png
   :width: 800
   :alt: Show the admin action to update the file size cache

Retrain spam filter (SpamFilter)
---------------------------------

The Naive Bayes spam filter can be retrained from scratch using comments
that have been manually classified as spam or ham:

1. Go to Django Admin > Spam Filters
2. Select the spam filter to retrain
3. Choose "Retrain model from scratch using marked comments" from the action dropdown

The admin list view shows precision and recall metrics for each filter,
helping you assess filter quality.

The default ``cast.moderation.Moderator`` looks up the spam filter (the first
``SpamFilter`` row) for every posted comment, so a retrained, newly installed,
replaced or deleted filter applies to the next comment without restarting the
web workers. While no ``SpamFilter`` row exists, comments are published
unmoderated.

Wagtail Admin Customizations
=============================

Django Cast extends the Wagtail admin with custom menu items and editor
integrations.

Media Menu Items
-----------------

Four menu items are added to the Wagtail admin sidebar for managing media and podcast credits:

- **Audio** - List, add, edit, and delete audio files with chapter marks
- **Video** - List, add, edit, and delete video files with poster images
- **Transcript** - List, add, edit, and delete transcripts
- **Contributors** - List, add, edit, and delete reusable podcast contributors

Each menu item is permission-aware and only appears for users with the
appropriate permissions on the respective model.

Post photos
-----------

**Post photos** makes a post of many photos at once and is meant for phones (:ref:`post_photos`). It appears for
users who may write in a blog and upload images.

Contributors Management
------------------------

Contributors are registered as Wagtail snippets and are also linked directly
from the Wagtail admin sidebar. This gives editors a top-level **Contributors**
entry instead of requiring them to navigate through **Snippets** first.
Contributor snippets include a default episode role and ordered profile links.
When an editor adds a contributor to an episode, the episode assignment starts
with that role and the first ordered profile link.

Tags Management
----------------

Tags (from ``django-taggit``) are registered as a Wagtail snippet, providing
a CRUD interface for managing tags directly in the Wagtail admin under
the Snippets menu.

Season Management
-----------------

Podcast seasons are regular Django models scoped to a single podcast. They are
available in the Django admin for basic CRUD and can be selected from episode
editing when assigning podcast publishing metadata.

Podcast Numbering Controls
--------------------------

Podcast pages expose automatic episode numbering controls in Wagtail's podcast
settings panel and in the Django admin. The behavior is disabled by default.
When enabled, django-cast assigns ``next_episode_number`` to blank full episodes
on first real publish, skips manually used numbers under the same podcast, and
then advances the counter. Draft saves and future scheduling approvals do not
consume numbers. The numbering helper requires supplied publish and previous
revisions to belong to the episode on the same database. If the numbering
helper's own writes fail, callers can retry with the same episode and revision
objects.

Podcast pages also expose an optional ``itunes_type`` setting for Apple Podcasts
channel ordering. Leave it blank to omit ``itunes:type`` from feeds, or set it
to ``episodic`` or ``serial`` when the show should declare an explicit ordering
policy.

.. _guided_podcast_form:

Guided Podcast Form
-------------------

For editors who do not know podcast feeds, a site can replace two fields of the
podcast page. Turn it on in the ``ready()`` method of one of your apps::

    from cast.models import Podcast
    from cast.podcast_form import GuidedPodcastForm

    Podcast.base_form_class = GuidedPodcastForm

- **Podcast cover**: a window to upload the iTunes artwork, or to take one that is
  already there. It explains why Apple Podcasts would reject an image: covers have to be
  square, JPEG or PNG, and at least 1400 × 1400 pixels. Feeds scale larger ones down to
  3000 × 3000. The place a photo was taken at is removed from new uploads (:ref:`upload_gps_privacy`). Uploading
  needs the permission ``cast.add_itunesartwork``, which Wagtail's group form lists among the
  object permissions.
- **Categories**: a main and a second category with their subcategories from
  `Apple's list <https://podcasters.apple.com/support/1691-apple-podcasts-categories>`_,
  in the language of the editor. The field stores the same JSON text as before, so feeds
  do not change. Categories that Apple does not know, and more than two, stay selected
  until somebody changes them, and saving without a change keeps the stored text.

Without this line the podcast page stays as it is.

Editor Integration
-------------------

Audio and video chooser URLs are injected into the Wagtail page editor,
enabling the audio and video chooser modals when editing StreamField
content blocks. The windows have one tab to search and one to upload, and open
with the upload while there is nothing to choose. Editors need the permission to choose
audio or video (:ref:`media_permissions`); without it the window says so.

Galleries have a button that uploads several photos at once (:ref:`post_photos`).

Page Link Caching
------------------

Django Cast registers a custom rich text link handler that caches page
URLs. This improves performance when rendering pages with many internal
links by avoiding repeated database lookups.
