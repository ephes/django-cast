.. _images_and_galleries:

********************
Images and Galleries
********************

Django Cast provides comprehensive image handling with automatic responsive image generation, gallery support, and optimized delivery across all devices.

.. _image_overview:

Images
======

Images are mostly just the normal Wagtail Images. But they are
rendered using a ``picture`` tag supporting ``srcset`` and ``sizes`` attributes
for :ref:`responsive images <response_images_overview>`.

.. _heic_photos:

Photos in HEIC
--------------

iPhones and some Android phones store photos as HEIC. Editors can upload them as they are, with
the extension ``.heic`` or ``.heif``; a ``.heif`` file is stored as ``.heic``. Only Safari shows this
format, so visitors never get it: posts, lists and feeds show renditions in
:ref:`CAST_IMAGE_FORMATS <cast_image_formats>`, and covers and pictures for social networks
are WebP and JPEG.

django-cast adds both extensions to Wagtail's default list. A site that sets
``WAGTAILIMAGES_EXTENSIONS`` itself keeps its own list. Add ``"heic"`` and ``"heif"`` there
to accept these photos, or leave them out to refuse them.

Templates of your own must not link ``image.file.url``, because that is the HEIC.
``{% image %}`` creates a JPEG by itself.

.. _post_photos:

Many photos from a phone
------------------------

*Post photos* in the menu of the CMS turns the photos of a day into a post: choose them all at once,
write a title and a few words, and publish. The page is made for the phone. Whoever uses it often
adds it to the home screen, with *Share > Add to Home Screen* on an iPhone.

- The photos start to upload as soon as they are chosen, while the person is still writing. Publishing
  does not have to wait: the post appears once the last photo has arrived. The browser has to stay open
  until then.
- What appears is what the page showed when the person tapped *Publish*. Until the post is there, text, blog and
  photos cannot be changed. *Change something* takes the order back, and the photos go on uploading.
- They are sorted by the time they were taken. Photos from different time zones are in the right order if the
  camera has stored the offset from UTC, as phones do. A single photo becomes an image, several become a gallery.
- After an interruption only the photos that are missing are sent again. Nothing is stored twice, not
  even if the answer of the server got lost: every photo and every order has a key. ``UploadReceipt``
  remembers the one of a photo for a week, and the one of an order for good.
- An order is carried out once at most. If the answer got lost and somebody has changed, locked, unpublished or deleted
  the post since, trying again does not publish it. The page then leads to the current version.
- After a minute without an answer the page offers to try again. If the phone loads the page again, text, order and
  uploaded photos are still there, as long as the tab is open, and photos that had not arrived are named. The
  browser keeps this for the account that began, in ``sessionStorage``, until the post is saved or the person
  starts over.
- What one account began, another one cannot continue. If somebody else has logged in in another tab, the page
  keeps text and photos and says what to do.
- A post without a title is called after the day. The title may be the same every time, because the page
  finds an address that is free.
- A photo that is taken out again is deleted from the library if the person may delete it. The photos of
  a page that was closed before the post was saved stay in the library.
- Chrome and Firefox cannot show HEIC. Such a photo has only its name there until the post is saved.

The same permissions apply as everywhere in Wagtail. The page offers the blogs and podcasts in which the
person may add pages, and a draft where they may not publish. For the photos their group needs the permissions to
add and to choose images in a collection, under *Settings > Groups*. The menu item is there for everybody
who may do both. The photos go through the checks of all uploads, and lose the place they were taken at.

In the page editor every gallery has the button *Add several photos*. It adds the photos below the ones
that are there, all together once the last one has arrived, so that they are in the right order. If one fails, the others
wait until it has been tried again or the person goes on without it. Whoever saves the page before that is asked first.

If :ref:`CAST_RENDITION_TASK_BACKEND <cast_rendition_task_backend>` names a worker, it makes the smaller
versions of each photo while the others are still uploading. Without a worker the upload of each photo
takes longer instead, so that the post itself is published quickly. A process scales one photo at a time, because
each needs some hundred megabytes. Linux gives them back after each photo if the process runs with
``MALLOC_MMAP_THRESHOLD_=131072`` in its environment; otherwise it may keep them. With the conversion service
(:ref:`conversion_service`) the page tells after publishing how many photos wait, are ready or have failed. Both need Wagtail's own image model.
With an image model of its own a site does not get the menu item.
:ref:`CAST_POST_PHOTOS <cast_post_photos>` turns the page and the button in galleries off.

.. _upload_gps_privacy:

Upload GPS privacy
------------------

A photo that names the place it was taken at loses it before django-cast stores the file. This
applies to every new Wagtail image: uploads and replacements in the admin, the editor API and
images that code saves through the model.

django-cast looks for coordinates in EXIF and XMP, for names of places in XMP
(city, state, country, location), and for the position in a video that some phones append to a
photo. It searches the whole file, because phones store a second picture behind the photo: the
gain map for HDR, with metadata of its own.

An image without a place stays as it is, byte for byte. Otherwise django-cast writes a new file
with the pixels of the photo, its color profile and its other EXIF data, such as the date and the
orientation. XMP and the second picture are gone then, so the photo is shown without HDR. JPEGs
keep their quantization, HEIC is saved with quality 90; neither is lossless. A PNG with 16 bits per
color gets 8.

This works for JPEG (including HDR photos of iPhones and Ultra HDR of Android), PNG, WebP, AVIF
and HEIC. django-cast refuses an image that names a place if it is an animation or in another
format, such as TIFF, and if the new file still names a place. Compressed text in a PNG counts
as a place, because the search cannot look into it. SVG images are always refused.

The search does not find a place in the notes of the camera's manufacturer, in IPTC data without
any of the entries above, or in what the photo shows. If XMP or EXIF names a place, those notes
stay in the file with the rest of the EXIF data, but IPTC goes. Names of places are found under any
XMP prefix, and in UTF-8 as well as in UTF-16.

Cast wraps the configured ``WAGTAILIMAGES_IMAGE_FORM_BASE`` during app startup,
retaining custom form behavior. Validation sanitizes files before Wagtail stores
either a normal image or a deferred multi-upload. Both in-memory and disk-backed
uploads are supported; stripped bytes are written back to the upload before
storage. Custom upload code that writes
files directly through storage or ``FieldFile.save()`` must call
``cast.image_metadata.sanitize_upload()`` before writing; model signals cannot
intercept an earlier direct storage write.
Unreadable raster uploads fail before storage.

Existing originals and renditions are not rewritten. To inventory existing
Wagtail originals, run::

    python manage.py report_image_gps

This read-only command lists each matching image ID and storage name, followed
by counts. It opens files through their configured storage backend and never
saves images, creates renditions, or changes files or database rows. SVG files
are skipped. Missing or unreadable raster files are reported on stderr; the
command continues scanning and exits with an error if the report is incomplete.
No GPS coordinates are printed. The command only looks for coordinates in the EXIF data that
Pillow shows, not for all the places that uploads are searched for. Review and remediate
existing files separately.

.. _response_images_overview:

Responsive Images
=================

Responsive images adapt to different screen sizes, ensuring optimal
display across devices. This project uses two types of responsive images:

- **Normal Images:** Displayed within page content.
- **Thumbnail Images:** Shown as thumbnails in content and enlarged in a modal upon clicking.

**Image Renditions:**
For each image, up to three renditions are created in each configured format
(AVIF and JPEG by default):

- **1x Width:** Standard size, used in the ``src`` attribute of the ``img`` tag.
- **2x Width:** Double size, included only when the original is large enough.
- **3x Width:** Triple size, included only when necessary.

These renditions are specified in the ``srcset`` attribute of the related ``source`` or ``img``
elements.

Normal Images
-------------

Normal images fill a slot with a width of 1110px and a maximum height of 740px.
But you can configure those values in the :ref:`settings <image_slot_dimensions>`.

Therefore, if you have an image which is quadratic and has a width of 3000px it
will rendered with a maximum width of 740px, but delivered with a width of 2220px
to high pixel density devices.

Both AVIF and JPEG formats are supported.

Thumbnail Images
----------------

Thumbnail images have a width of 120px and a maximum height of 80px. But you can
also set those values in the :ref:`settings <image_slot_dimensions>`.

They also support AVIF and JPEG formats.

.. _gallery_overview:

Galleries
=========

Galleries are a collection of images. They are used to display a
list of thumbnails and a larger view of the selected image. See
:ref:`responsive images <response_images_overview>` for more
information about thumbnails.

.. _gallery_model:

Images of a Post's Galleries
----------------------------

A gallery is part of the body of a post. When the post is published, django-cast
collects the images of all its galleries in ``Post.gallery_images``, a
many-to-many relationship like ``Post.images`` for single images. The relationship
only says which images a post needs, for example to create their renditions. The order
of the images, their captions and which gallery they belong to are in the body.

.. _gallery_streamfield:

Galleries in StreamField
------------------------

Galleries are added to posts via the ``GalleryBlockWithLayout`` block,
which wraps a list of image-and-caption entries with an optional layout selector:

* **Web Component with Modal** (default) -- Renders thumbnails using the
  ``<image-gallery-bs4>`` web component with a modal for the full-size
  view.
* **HTMX based layout** -- Uses HTMX-powered server-side rendering for
  the gallery modal navigation.

.. code-block:: python

    from cast.blocks import GalleryBlockWithLayout

    body = StreamField([
        # ...
        ("gallery", GalleryBlockWithLayout()),
        # ...
    ])

Each entry has a required ``image`` chooser and an optional plain-text
``caption`` (up to 250 characters). Captions belong to the entry: the same
image may occur multiple times with different captions. They do not change
the image title or alternative text. Rich text and caption links are not
supported by this field.

Newly saved list items use the following JSON value::

    {"type": "item", "id": "entry-uuid", "value": {"image": 123, "caption": "An example"}}

Custom StreamFields serialize the ``GalleryItemBlock`` class into their schema
migrations so historical models retain the legacy decoder. Keep this import
available while those migrations exist.

Legacy integer-valued items remain readable, including old revisions. Saving
can rewrite them into structured values, including programmatic and editor-API
saves. No bulk content migration is required.
Older django-cast versions cannot read newly saved structured items; before
allowing edits or imports, retain a content backup for code-and-content rollback.
Entry order, repeated images, and list-item IDs are retained.

Templates receive ``gallery_entries`` containing ``image`` and ``caption``
for each occurrence. The existing ``images`` context is retained for themes
that have not adopted captions. Built-in templates render escaped text in
``figcaption`` next to the thumbnail; modal captions are not transported.
Custom themes must render ``gallery_entries`` to display captions. The
standalone HomePage gallery retains its image-only editing schema.

During rendering, ``value.gallery`` retains image objects for uncaptioned
entries; captioned entries contain ``image`` and ``caption`` mappings. Custom
themes should use ``images`` for image-only rendering or ``gallery_entries``
for a uniform caption-aware representation.

Programmatic Post Updates
-------------------------

Publication updates the built-in media relationships and queues the image
renditions (:ref:`published_images`). Wagtail previews instead resolve media from the preview body
into a request-local lookup, including unsaved admin changes. They may queue or create
missing image renditions (:ref:`draft_images`) but do not synchronize stored media links. Preview chooser identities must be positive integers within the
selected database's primary-key field range (at most signed 64-bit); booleans,
strings, nonpositive and oversized values are ignored, as are missing media.
Media whose model has a non-integer primary key is not hydrated in previews.
Preview hydration uses Wagtail's configured image model
(``WAGTAILIMAGES_IMAGE_MODEL``) and its own rendition model for inventory,
prefetching and creation. Reads and new renditions stay on the preview post's
database and bypass Wagtail's shared rendition cache. When Wagtail provides
SVG filter cleaning, previews use the cleaned specifications to identify missing
renditions. Preview images and galleries use only cache rows that match the
current Wagtail focal key for the row's filter, including fallback renditions.
Older crops remain in storage. If Wagtail cannot open an original, the
preview logs a warning on the ``cast.preview_media`` logger, retains that
image's cached current variants and continues preparing other images.
A direct model save deliberately has no media I/O.
When code changes a post body outside those Wagtail boundaries, prepare its
media explicitly after persistence:

.. code-block:: python

    from cast.post_media import prepare_post_media

    post.body = updated_body
    post.save()
    prepare_post_media(post)

``prepare_post_media`` creates the renditions before it returns.

In a preview, a worker or an explicit call, an image's original is opened in storage at most once per run, however
many renditions are missing, and closed before moving on to the next image. With
backends that buffer an opened file, such as the S3 backend of django-storages,
that is a single download. Custom code that creates several renditions of one
image can do the same with ``cast.renditions.shared_original``:

.. code-block:: python

    from cast.renditions import shared_original

    with shared_original(image):
        for spec in ("width-400", "width-800"):
            image.get_rendition(spec)

.. _draft_images:

Renditions of a Draft
---------------------

With a database worker on the backend named by :ref:`cast_rendition_task_backend`,
neither the editor nor a preview waits for renditions:

- Saving a draft, also by Wagtail's autosave or through the editor API, queues one
  task per image that lacks renditions. A preview does the same for an image that is
  not saved yet. The task also creates the thumbnail that Wagtail shows in the page
  editor.
- Until the renditions of an image exist, the preview shows the largest small picture
  Wagtail already has of it, or a grey area of the same shape, instead of loading the original.
  A notice says that image sizes are still being created. A script fetches the preview
  again and replaces the pictures that are ready, without moving the page. It works
  with every theme: the addresses of placeholders end in ``#cast-pending``. A theme that
  does not use ``<picture>`` gets one reload at the end.
- The renditions of drafts do not touch the image row, so the pages of visitors stay
  in a page cache with database triggers.
- If an original cannot be read, the task is logged as failed. The preview then links the
  original, like a published page, marks the image and asks to check its file. Saving the draft or opening the preview more than ten
  minutes later tries again. A lost task is queued again after the same time. The worker
  and the web processes need a shared default cache to know that. Without one the
  preview stops asking after ten minutes.

The preview of the editor API works the same way, but its pictures are not replaced,
because the script has no API token. Fetch it again instead.

The preview creates missing renditions itself, inside the request, on an immediate backend
(the default), for a custom image model, and for a GIF or another format that browsers
cannot show or django-cast has no renditions for. HEIC is left to the worker, like JPEG.

.. _published_images:

Renditions of a Published Post
------------------------------

Creating the renditions of a photo takes seconds, so publishing a post does not
do it inside its database transaction. Once the publication is committed,
django-cast queues one task per image with missing renditions on the backend named
by :ref:`cast_rendition_task_backend`:

- With the default, an immediate backend, publishing still waits until all
  renditions exist, but readers and commenters no longer wait for the
  transaction.
- With a database worker, publishing answers at once and the worker creates the
  renditions. Mails queued on the same worker go first.

Until the renditions of an image exist, pages and feeds show its original. That
is only slower to load. The task writes the image row together with the renditions, so
that a page cache with database triggers notices them. For a HEIC, a small preview stands in
that Wagtail made for its admin, or else a grey area. A GIF or another format django-cast has no renditions
for gets its renditions during the publication.

If an original cannot be read, the post is published anyway, the failed task is
logged and the other images are not affected. A task can also get lost, for
example when the worker is killed. When a page finds an image without any
renditions for its place, it therefore queues them again, at most once an hour per image and
only on a backend that does not run tasks inside the request. ``sync_renditions``
creates everything that is missing at once.

If the site uses the conversion service (:ref:`conversion_service`), nothing of this is computed here: publishing,
saving a draft or replacing a file orders the missing sizes there, in one job per image, and pages behave
the same way until they arrive.

A page that shows images without the data of a blog, such as a ``HomePage``, creates missing
renditions itself while it is rendered. If that fails, because the storage does not answer
or the file is damaged, it shows the original, logs a warning and tries again after ten minutes.
For a GIF or a HEIC, the preview of the admin or a grey area stands in until then.

A newsletter with whole posts creates the missing renditions of its post before the
first mail, because a mail keeps its image addresses.

.. _replaced_images:

Replacing an Image File
-----------------------

When an editor replaces the file of an image in the Wagtail admin, Wagtail
deletes the image's renditions. If a post uses the image, by itself or in a
gallery, saving then queues the same task for the new file. The post needs no new
publication. Until the renditions exist, it shows the new original; a HEIC, a GIF or
another format django-cast has no renditions for appears once the task has run.
If the file is replaced again while the task runs, the task discards its
renditions and the later replacement creates the current ones. A failed task is logged; ``sync_renditions`` creates
what is missing.

Code that assigns a new file to an image outside the Wagtail form has to delete
the old renditions itself and run ``sync_renditions`` afterwards.

.. _page_pictures:

First Pictures from the Site Itself
===================================

The cover of a post, the picture its text begins with or the poster of a video is often the
largest thing on the screen of a phone. If the media files are on another host, such as a CDN,
that picture waits for a connection of its own, and a poster can be a photo of several megabytes.
A theme can take these pictures from the site itself, in a size made for phones.

The site includes the addresses, under a path of its choice:

.. code-block:: python

    path("page-pictures/", include("cast.picture_urls")),

Without this line the same template code writes the addresses of the storage, and nothing changes.
The themes of django-cast itself do not use these pictures.

A theme puts the tags around the text of a post. ``cast_page_pictures`` takes the post and whether
the first picture of the text is visible at once, because no player or cover stands above it:

.. code-block:: html+django

    {% load cast_page_pictures %}
    {% cast_page_pictures page True as pictures %}
    {% filter cast_place_pictures:pictures %}{% include "./post_body.html" %}{% endfilter %}

    <img src="{{ cover|cast_picture_address }}" alt="">  {# cover is a Wagtail rendition #}

- On screens up to 480 pixels, the first ``<picture>`` gets a WebP copy that is 760 pixels wide.
  It is created like any other rendition when the page is first shown. GIF and SVG files stay.
- Posters become WebP files of at most 960 x 1280 pixels. They are made when they are first
  requested; the stored poster does not change. The ``<video>`` gets the width and height of the
  stored poster, so that the text below does not move when the poster arrives. The theme needs the usual
  ``video { max-width: 100%; height: auto; }``. The first view of a page reads the size from the
  storage; it then stays in the default cache for 30 days.
- The files stay in the default cache for 30 days and in browsers for a week. An original with a
  new name gets a new address. A storage that overwrites files of the same name
  (``AWS_S3_FILE_OVERWRITE``) shows the old picture until then, and a deleted picture stays
  reachable at its address for as long. Clear the default cache if it has to go at once.
- Every address carries a signature, so that only pictures named on a page are served. As with
  the files in the storage, whoever knows the address of a picture on a restricted page can load it.
- If the storage does not answer, the browser is sent to the address of the storage. A broken
  original leaves the page as it would be without these pictures; the other posters of the page
  keep their size. Both are logged and tried again after ten minutes.

Python code finds the same in ``cast.page_pictures``: ``picture_address()``, ``poster_address()``,
``phone_picture()``, ``small_posters()`` and ``place_pictures()``.

.. _rendition_system:

Rendition System Internals
==========================

This section describes the rendition pipeline in ``cast/renditions.py``.
It is primarily useful for **theme developers** who need to understand how
images are sized and delivered in templates.

.. _rendition_core_types:

Core Types
----------

``Rectangle``
    A dataclass holding ``width`` (``Width``) and ``height`` (``Height``).
    Represents both image dimensions and slot dimensions. It is hashable
    so it can be used as a dictionary key.

``ImageType``
    A literal type with two values: ``"regular"`` and ``"gallery"``.
    Determines which set of slot dimensions is used (configured via
    ``CAST_REGULAR_IMAGE_SLOT_DIMENSIONS`` and
    ``CAST_GALLERY_IMAGE_SLOT_DIMENSIONS``).

``ImageFormat``
    A literal type for supported output formats: ``"jpeg"``, ``"avif"``,
    ``"webp"``, ``"png"``, ``"svg"``.

.. _rendition_filters_class:

RenditionFilters
----------------

``RenditionFilters`` is the central class that computes which Wagtail
renditions are needed for a given image. It is initialised with:

* ``image`` -- A ``Rectangle`` representing the original image dimensions.
* ``original_format`` -- The format of the original image file.
* ``slots`` -- A list of ``Rectangle`` objects representing the display
  slots the image must fit into.
* ``image_formats`` -- The output formats to generate (e.g.
  ``["jpeg", "avif"]``).

The class computes a *fitting width* for each slot by comparing the
image's aspect ratio with the slot's aspect ratio, then generates
``RenditionFilter`` objects for each slot/format/pixel-density combination
(1x, 2x, 3x). Renditions that would be nearly as large as the original
are skipped. Gallery thumbnail slots can also include django-cast's custom
``srgb`` Wagtail operation before any ``format-*`` conversion, so profiled
thumbnail renditions use compact sRGB ICC profiles while modal/full-size
renditions preserve their existing color handling.

Convenience constructors:

* ``RenditionFilters.from_wagtail_image(image, slots, image_formats)`` --
  Creates filters from a Wagtail ``Image`` instance.
* ``RenditionFilters.from_wagtail_image_with_type(image, image_type)`` --
  Creates filters using the configured slot dimensions for the given
  ``ImageType``.

Key properties:

* ``filter_strings`` -- Returns a list of Wagtail filter spec strings
  (e.g. ``"width-300"``, ``"width-600|format-avif"``).
* ``all_filters`` -- Returns a flat list of all ``RenditionFilter`` objects.

.. _image_for_slot:

ImageForSlot
------------

``ImageForSlot`` represents a single image sized to fit a particular slot.
It carries the data needed to render a ``<picture>`` or ``<img>`` tag in a
template:

* ``width`` / ``height`` -- The display dimensions.
* ``sizes`` -- A CSS sizes string (e.g. ``"740px"``).
* ``src`` -- A dict mapping each ``ImageFormat`` to its URL (used for the
  ``src`` attribute).
* ``srcset`` -- A dict mapping each ``ImageFormat`` to a srcset string
  (e.g. ``"image.avif 300w, image.avif 600w"``).

In templates, each image gets ``regular``, ``thumbnail``, or ``modal``
attributes (depending on context) that are ``ImageForSlot`` instances.
Theme templates can access ``image.regular.srcset``,
``image.regular.src``, etc. to build responsive ``<picture>`` elements.

.. _rendition_workflow:

Rendition Workflow
------------------

The full rendering pipeline works as follows:

1. When a post is requested, the repository pattern prefetches all images
   and their existing renditions in bulk. If a gallery references image IDs
   absent from the prefetched data, rendering fetches only those IDs in bulk.
   It omits deleted images and preserves the order and captions of surviving
   entries, including repeated images.
2. Each image block (``CastImageChooserBlock`` or ``GalleryBlockWithLayout``)
   creates a ``RenditionFilters`` instance for the image.
3. The filter strings are matched against prefetched renditions. In the
   normal path all required renditions are already present. While the gallery
   thumbnail sRGB policy is being enabled or disabled, a missing requested
   thumbnail rendition temporarily uses its existing sRGB/non-sRGB counterpart
   instead of emitting an empty image URL. A slot without any stored
   rendition uses the original. If no format-only rendition exists either, the
   original stands in for every configured format, whatever its own format is.
4. The ``get_image_for_slot()`` method produces an ``ImageForSlot`` object
   that is attached to the image and passed to the template context. If several
   slots fall back to the original, they reuse the same storage URL in their
   ``src`` and ``srcset`` values and keep the display dimensions calculated for
   each slot. The ``srcset`` width descriptors use the dimensions of the stored
   rendition, including full-size format conversions. If older cached data
   lacks a width for a format-only rendition, the original width is used.
5. Theme templates use the ``ImageForSlot`` attributes to render
   ``<picture>`` elements with appropriate ``<source>`` and ``<img>`` tags.

Rendition inventory uses a single database. Callers passing an explicit
``using`` alias to ``get_obsolete_and_missing_rendition_strings()`` must supply
images bound to that alias. The planner rejects an alias mismatch before
querying rendition rows.

To create missing renditions in bulk (e.g. after changing slot dimensions,
image formats, or gallery thumbnail color-profile policy), run this one-off
management command after deploying the specification change::

    python manage.py sync_renditions

The counterpart fallback keeps existing thumbnails visible until this command
finishes; synchronization is still required to serve the newly configured
renditions and clean up superseded thumbnail policy keys.

Rendition inventory also checks required physical files, deduplicating checks by
storage object and key within the inventory. A stored row with a lost file is
planned for repair. Synchronization repairs files in existing rows through public
Wagtail generation APIs inside a transaction and verifies every replacement before retiring
usable thumbnail counterparts. A failure keeps those counterparts and the broken
row available for a retry, and the command exits nonzero.

``create_missing_renditions_for_posts(posts)`` retains each source database.
Posts with images from several databases are grouped by alias. The low-level
inventory accepts one database at a time (or an explicit ``using`` alias), because
numeric image IDs alone cannot represent identities across databases. Direct
generation bypasses Wagtail's shared rendition cache, whose keys lack an alias.
If another writer inserts the same image, filter and focal-point key first,
generation reuses that row when its stored file exists. It removes its own
unused file when storage confirms the generated name, then continues the job.
The direct writer locks and loads only the requested rendition specs for repair,
so unrelated rendition history stays out of the repair queries.

.. _blocks_without_repository:

Blocks outside of posts
~~~~~~~~~~~~~~~~~~~~~~~

Only blogs and posts put a ``repository`` with prepared media into the template
context. On a ``HomePage``, or on a page type of your own site that uses the blocks
of ``cast.blocks``, the image, gallery, audio and video blocks load their media from
the database. Images get the same renditions as in posts. Missing ones are created
while the page renders, usually in the editor's preview, otherwise on the first
request. ``sync_renditions`` covers posts only and is not needed here. If the
original of an image cannot be opened, the page uses the renditions that exist and
logs a warning on the ``cast.blocks`` logger.

Two things still depend on the page around the block. The scripts of a theme, which
enlarge a gallery image on click, are loaded by the templates of blogs and posts;
``cast/home_page.html`` is a plain starting point, so override it to use your theme.
And the Podlove player gets its data only for an audio file that a post publishes.

Publication consistency
~~~~~~~~~~~~~~~~~~~~~~~

Direct ``synchronize_post_media(post)`` calls update all built-in relationship
sets in one transaction on the post's write database. A failure leaves the
previous media index intact. Body inspection and rendition preparation remain
outside that relationship write boundary.

Body inspection collects the images of all galleries as one set. IDs without
an image are ignored.

An uploaded image has at most 75 megapixels, all frames of an animation together, and at most
100 frames. That is enough for photos of 48 and 50 megapixels and for panoramas of phones. Larger
ones, such as photos of 108 or 200 megapixels, have to be scaled down first. The limit protects the
server: whoever creates a rendition has to decode the whole photo, which takes about 0.3 GB for a
JPEG of 75 megapixels and 0.8 GB for a HEIC. Of a JPEG only the main picture counts, not the gain
map behind it. django-cast reads the size from the header and refuses the file before it decodes
it. The limits also apply to images without a place. A lower ``WAGTAILIMAGES_MAX_IMAGE_PIXELS`` of
your site stays in force, and so does ``WAGTAILIMAGES_MAX_UPLOAD_SIZE``: Wagtail's default of
10 MB is too small for many photos with 48 megapixels. Both settings are checked before the image is
decoded, and they apply to the uploaded file: a photo that is written again without its place can
become larger than the upload.

The read-only ``report_image_gps`` command uses the same bounded inspection.
Before identifying the format or reading raster metadata, it copies each original
into a seekable temporary snapshot with a read budget of 64 MiB and 300 seconds
per original.
The snapshot spills to temporary disk above 1 MiB. The byte limit is enforced
on the stream even if the reported size is inaccurate. The deadline is checked
around reads, so configure storage backend timeouts for stalled calls.
Existing originals over the budget are reported separately as
``budget-exceeded images``, with their IDs and storage names, rather than as
unreadable. It leaves every original untouched and exits nonzero because GPS
status for those originals is unknown; it does not scan them without a bound.

Gallery request limits
~~~~~~~~~~~~~~~~~~~~~~

A rendered gallery supports at most 500 images and image IDs of at most 20
characters. Split larger galleries into separate blocks; the editor reports the
500-image limit, and rendering/signing oversized imported galleries raises a
validation error before rendition work. The modal accepts at most 10,500
characters of comma-separated IDs and 16,000 characters of signed token.
Oversized requests return HTTP 400 before integer conversion (ID limits) or
signature decoding (token limit). Existing theme context keys, signed tokens and
navigation retain the original signed image positions. Previous and next skip
images deleted after the gallery was rendered. If a neighbour disappears while
the modal is loading its images, it chooses the nearest surviving entry from a
fresh read of the signed list. An explicitly requested deleted image returns
HTTP 404.

For the current image and its surviving neighbours, the modal prefetches only
stored renditions for the regular image slot and eligible format-only
fallbacks. Each image uses the same slot policy for prefetch and rendering.
Slot renditions take priority. When a format is missing, the modal can use a
stored format-only rendition or the original image in its own format.

Post media source authority
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Explicit media synchronization resolves the post's owning write database and
uses it for numeric media lookups and relationships. Synchronization
locks and rereads the persisted Post body before deriving any
relationships, so delayed publication work uses the latest stored generation.
Unsaved changes on the supplied instance remain request-local; save them before
calling synchronization. Draft preview rendering retains its existing behavior.

Editor upload authority
-----------------------

The editor image-create endpoint checks collection add/choose authority again
after ingest and before publishing a successful response, using a fresh user
and current collection grants. A revoked grant or deactivated user returns
HTTP 403 with ``post_save_permission_denied`` and removes the newly owned upload
and row through ingest cleanup. Unrelated stored images are preserved. If
cleanup fails, HTTP 500 ``cleanup_failed`` keeps the existing recovery contract.
