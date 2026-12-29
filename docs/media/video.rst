.. _video_overview:

*****
Video
*****

Django Cast provides video file management with poster frame extraction,
dimension detection, and integration with Wagtail's StreamField editor. The
built-in upload workflows generate posters automatically.

.. _video_model:

Video Model
===========

Videos are represented by the ``Video`` model. Each video has the following
fields:

* ``user`` -- The user who uploaded the video (foreign key), ``None`` once the account is deleted.
* ``title`` -- A short title for the video (up to 255 characters).
* ``original`` -- The uploaded video file (stored under ``cast_videos/``).
* ``poster`` -- An auto-generated or manually uploaded poster image
  (stored under ``cast_videos/poster/``). May be blank.
* ``poster_seconds`` -- The timestamp (in seconds) from which the poster
  frame is extracted. Defaults to ``1``.
* ``tags`` -- Tags for organising and searching videos.

The model also inherits Wagtail ``CollectionMember`` (so videos belong to
collections) and ``TimeStampedModel`` (providing ``created`` and ``modified``
timestamps).

Admin deletion confirms the reviewed video, and a failing search index does not
turn a committed upload into an error; see :ref:`media_admin_management`.

A theme can show a small copy of a large poster, see :ref:`page_pictures`.

.. _video_poster_generation:

Poster Generation
=================

The built-in admin and API upload workflows check whether a poster image
already exists and, when needed, extract a single frame to use as the poster.
Programmatic callers opt into the same workflow with
``save_video_with_derivations()``.

Requirements
------------

Both **FFmpeg** and **FFprobe** must be installed and available on the
system ``PATH``:

.. code-block:: bash

    # Ubuntu / Debian
    sudo apt-get install ffmpeg

    # macOS
    brew install ffmpeg

How It Works
------------

1. ``cast.media_derivation.save_video_with_derivations(video)`` persists the
   video and calls ``create_poster()``. A plain ``Video.save()`` only persists
   fields.
2. If a poster already exists or the class attribute ``calc_poster`` is
   ``False``, the step is skipped.
   When an editor replaces the video file, the generated poster of the old
   video is replaced too. A poster that an editor uploaded stays.
3. ``FFprobe`` is used to detect the original video dimensions (width and
   height), including portrait orientation handling.
4. ``FFmpeg`` extracts a single frame at the timestamp given by
   ``poster_seconds`` (default 1 second) and writes it to a temporary JPEG
   file.
5. The temporary file is saved to the ``poster`` field and then cleaned up.

If FFmpeg or FFprobe is not installed (or the command fails for any other
reason), the error is logged and the video is saved without a poster.
Poster generation never raises an exception to the caller.

You can durably regenerate the poster for a video by clearing the existing
poster and saving through ``save_video_with_derivations()``:

.. code-block:: python

    from cast.media_derivation import save_video_with_derivations

    video.poster = None
    video.poster_seconds = 5.0   # extract at 5 seconds instead
    save_video_with_derivations(video)

To create posters for all videos that are currently missing one, use the
management command::

    python manage.py recalc_video_posters

.. note::

    This command only fills in **missing** posters. If a poster already
    exists it is kept. To force regeneration for a specific video, clear
    its poster first, persist that change, and then re-run the command or call
    ``save_video_with_derivations(video)``.

.. _video_conversion:

Converting uploaded videos
==========================

Phones record videos that not every browser plays, that are larger than a page needs, and that
name the place where they were recorded. django-cast can convert them in the background: visitors
get an MP4 with H.264 and AAC in at most Full HD with at most 30 frames per second and without a
place, and editors upload the video as it is. This is off by default.

Turning it on
-------------

.. code-block:: python

    CAST_VIDEO_CONVERTER = "cast.video_conversion.FFmpegConverter"
    CAST_VIDEO_TASK_BACKEND = "videos"  # a database backend in TASKS

    TASKS = {
        "default": {"BACKEND": "django_tasks.backends.immediate.ImmediateBackend"},
        "videos": {"BACKEND": "django_tasks_db.DatabaseBackend"},
    }

.. code-block:: bash

    python manage.py db_worker --backend videos
    python manage.py convert_videos  # once, for the videos that exist already

The machine of the worker needs ``ffmpeg`` and ``ffprobe``. HDR videos, the default of many
iPhones, need an ffmpeg with ``zscale``, as in Debian and Ubuntu, or ffmpeg 8 or later. All settings:
:ref:`cast_video_converter`.

- **Use a worker.** On an immediate backend, the upload waits until the video is converted, which can
  take many minutes.
- **One worker does one thing at a time.** A site that already runs a ``db_worker`` can reuse its backend.
  Waiting mails and images go before a waiting video, but a conversion that runs is not interrupted for
  them. A backend and a worker of its own for videos avoids that. Monitoring that limits how long a task may
  run or wait has to allow for conversions.
- **Memory and disk.** ffmpeg runs with low priority. It took about 1 GB of memory for a 4K HDR video; on Linux
  it may use at most 3 GiB. The result is stored in ``FILE_UPLOAD_TEMP_DIR`` or else the temporary directory
  until it is complete.
- **Signed addresses.** ffmpeg reads the uploaded file from the address of the storage. If that address expires, as
  signed addresses of S3 do after an hour by default, it has to be valid for as long as a conversion takes.

What visitors get
-----------------

The uploaded file is never changed and never deleted. The converted version is stored next to it, below
``cast_videos/web/``. A video that fits already is only repacked, without a loss of quality. Videos are never
enlarged.

.. list-table::
   :header-rows: 1

   * - State
     - ``CAST_VIDEO_ORIGINAL_ACCESS = "public"``
     - ``"editors"``
   * - No converter set
     - The uploaded file
     - No video
   * - Converted
     - The converted version
     - The converted version
   * - Waiting or running
     - The uploaded file
     - The poster with "The video will be here soon."
   * - Failed, canceled or never queued
     - The uploaded file
     - The poster with "This video cannot be played."

While a video is converted again, visitors keep the version there is. A newsletter links to the page as long as there is
nothing to play.

.. warning::

    ``"editors"`` only stops pages, feeds and newsletters from naming the address of the uploaded file. The file itself stays
    where it is, and with a public storage everybody who knows the address can load it, with the place in it. A site
    that decides itself who may load a media file has to add ``VideoRendition.file`` to that decision, and
    refuse ``Video.original`` to visitors if it should be private.

For editors
-----------

The page of a video in the Wagtail admin shows the state and the reason of a failure, with buttons to convert, cancel and convert again.
Canceling stops ffmpeg within seconds. If a new file is uploaded, the conversion starts anew, and a late result of the
old file is thrown away. If somebody replaces the bytes in the storage under the same name, such as with
``media_replace``, django-cast does not notice; use **Convert again**.

If the worker dies, a second task finds the attempt after ten minutes and starts it once more. After two attempts
the video counts as failed. This needs a backend that can defer tasks, like the database backend. ``convert_videos``
starts lost conversions as well, and ``convert_videos --retry-failed`` also those that failed.

A converter of your own
-----------------------

``CAST_VIDEO_CONVERTER`` names a class with one method, ``convert(job)``, which knows no Django models:
``cast.video_conversion`` describes ``Job``, ``Converted`` and ``ConversionError``. To convert on another machine, write such a class that
hands ``job.source`` to the service, waits for it, calls ``job.alive()`` at least once a minute and downloads the result into ``job.workdir``;
the worker is busy during that time. Not included are the service itself with its access protection, signed addresses for a
storage that is not public, and falling back to this machine if the service cannot be reached.

.. _video_dimensions:

Dimension Detection
===================

Video dimensions are detected via ``FFprobe``. The parser understands
H.264, HEVC, and SAR-based dimension lines and automatically swaps width
and height for portrait videos (detected by rotation metadata or a 9:16
display aspect ratio).

.. _video_mime_type:

MIME Types
==========

The ``get_mime_type()`` method returns a MIME type based on the file
extension:

* ``.mp4`` -- ``video/mp4``
* ``.mov`` -- ``video/quicktime``
* ``.avi`` -- ``video/x-msvideo``

All other extensions default to ``video/mp4``.

Pages leave out the type of ``.mov`` files: Chrome refuses ``video/quicktime``
without a look at the file, although it plays H.264 in it. Whether a browser plays
HEVC, which iPhones record by default, depends on the device.

.. _video_streamfield:

Using Videos in StreamField
===========================

Videos are added to posts via the ``VideoChooserBlock`` in Wagtail's
StreamField editor. The block uses a modal chooser that lets editors search
and select existing videos or upload new ones.

In the post model the block is declared as part of the body StreamField:

.. code-block:: python

    from cast.blocks import VideoChooserBlock

    body = StreamField([
        # ...
        ("video", VideoChooserBlock()),
        # ...
    ])

The ``VideoChooserBlock`` integrates with the repository pattern so that
video data is prefetched efficiently when rendering pages.

Structured stream dimensions and rotation
------------------------------------------

Poster probing requests ffprobe JSON for the first video stream excluding attached cover art (``V:0``),
using its structured positive integer width and height. Detection is independent
of codec names and human-readable diagnostic columns. Missing/malformed
dimensions leave the poster unavailable under the existing failure policy.
FFmpeg must produce a decodable JPEG before storage. An empty or malformed
frame leaves an upload without a poster and eligible for a later retry.

Only the selected stream's numeric rotation affects orientation: quarter turns
(including negative angles and 270 degrees) swap the axes; zero and half turns
preserve them. Sample aspect ratio scales encoded width to square-pixel display
width before rotation, so anamorphic portraits keep their shape; fractional
display widths round to the nearest positive pixel. Display aspect does not
itself trigger a rotation. Probe stderr remains separate from JSON stdout. The existing 30-second probe budget and temporary
poster cleanup remain in force. Existing posters are not regenerated; any
historical regeneration is a separate operator action after package adoption.

Poster publication and work limits
----------------------------------

``recalc_video_posters`` publishes only the poster and modification timestamp,
using a conditional update against the original storage name, prior poster and
``poster_seconds``. Concurrent title edits survive. A changed source, poster or
extraction timestamp rejects the attempt; its newly stored file is removed if
unreferenced, while editor-owned files remain intact. The same cleanup runs
when publication is interrupted. The interruption propagates with a note if
cleanup fails. Generation and publication failures are counted, processing
continues, and the command exits nonzero.
Source generations are identified by storage names: replace originals using
storage's unique-name policy, rather than overwrite existing bytes in place.

After sample-aspect correction, output must fit **8192 pixels per side** and
**16,777,216 pixels total**. Oversized metadata leaves the poster unavailable
before ffmpeg extraction. Sample-aspect metadata is limited to 64 characters;
exponential notation is refused before rational arithmetic (ffprobe emits
rational pairs). Normal rotated and anamorphic output retains its
orientation. This deliberately refuses excessive previews instead of silently
changing their dimensions.

Diagnostics record stable video IDs, phases and fixed failure categories, never
media URLs, argv or raw probe exception text. ffmpeg stdout/stderr are captured
instead of inherited by the command's stderr; signed URL credentials therefore
remain inside the probe invocation. The existing 30-second timeouts still apply.
