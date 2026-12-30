.. _conversion_service:

##############################
Converting on Another Machine
##############################

Scaling photos and converting videos takes seconds to minutes of computing. A small web server is
busy with nothing else meanwhile. django-cast can hand both to *Mediahelm*, a separate program with a
documented HTTP API: the site sends the file, looks after it, fetches the results and deletes them there. The
service never calls the site and needs no access to its database or storage.

Without the service, the site scales images itself and shows videos as they were uploaded. With it, the
site never does one of these jobs itself, not even if the service cannot be reached.

Turning it on
=============

.. code-block:: python

    CAST_MEDIAHELM_API_BASE = "https://convert.example.com"
    CAST_MEDIAHELM_API_KEY = env("CAST_MEDIAHELM_API_KEY")
    CAST_RENDITION_TASK_BACKEND = "database"

    TASKS = {
        "default": {"BACKEND": "django_tasks.backends.immediate.ImmediateBackend"},
        "database": {"BACKEND": "django_tasks_db.DatabaseBackend"},
    }

.. code-block:: bash

    python manage.py check               # names what is missing
    python manage.py db_worker --backend database
    python manage.py convert_videos      # once, for the videos that exist already

- **A database backend is necessary.** Only the worker talks to the service, never a web request. A site that
  already runs a ``db_worker`` can reuse its backend.
- **Use one key per site,** also for a copy of a site for tests. A copy with the same key and a copied
  database would look after the jobs of the original, too, and delete them.
- Existing renditions stay as they are. The service only makes what is missing.
- To turn it off, remove both settings and restart the workers and web processes. Jobs that are open stay in the table
  ``cast_conversionjob`` and go on once it is turned on again. The service deletes its copies by itself after a day.

What happens
============

One job has all sizes of one photo, or one video. A worker sends the file, asks from time to time whether the
results are there, stores them and deletes the job at the service. Between two looks the worker is free for mails and
other tasks. Images are looked after every second at first, videos every ten seconds, and less often the longer
nothing happens: every two minutes at the latest.

Up to four sizes of a photo are fetched and stored at the same time. With an object storage such as S3 this takes
about 60 MB more memory in the worker.

**Waiting is normal.** If the service or all its machines are switched off, the jobs stay, for days and across restarts.
They finish by themselves once a machine is there. Until then:

.. list-table::
   :header-rows: 1

   * - Upload
     - What visitors see
   * - JPEG, PNG, WebP or AVIF
     - The original, which only loads slower
   * - HEIC
     - A preview that Wagtail has made for its admin, else a gray area of the same shape. Never the HEIC,
       because only Safari shows it.
   * - Video
     - The original or the poster (:ref:`video_conversion`)

A newsletter with the whole post waits up to six hours for the images of the post if ``CAST_NEWSLETTER_TASK_BACKEND`` is a
database backend, because a mail cannot be changed
later.

Editors see the state on the page of the image or video, and for all photos of a post after *Post photos*: waiting, being
converted, ready, or failed with the reason.

**Errors.** A damaged file fails at once and is not sent again by itself; upload it again, choose **Convert again** for
a video, or run ``sync_renditions`` for images. An error of the site, such as a storage that does not
answer, is tried again for about half an hour. Nobody has to find out whether a worker has died: the next look
takes over ten minutes later, and a result that arrives twice is stored once.

**Cleaning up.** A job is also deleted at the service if it failed, if somebody cancels it, replaces the file, or deletes
the image or the video. The next look finds that out.

**Privacy.** The service gets the file, its size, a random number as its name and the sizes to make. It gets no file name,
no title and no address. Places are removed from photos before they are stored (:ref:`upload_gps_privacy`), but a video
arrives there as it was uploaded.

What the site still does itself
===============================

- the thumbnails that Wagtail shows in its own pages, if they are needed before the service has made them
- crops (``fill-…``), such as the picture for social networks
- images in GIF or SVG, and renditions in PNG or GIF
- images of a custom Wagtail image model
- posters of videos, which need ``ffmpeg`` in the web process
- renditions that a theme or template creates with ``{% image %}`` or ``get_rendition()``

.. _conversion_service_logs:

Looking after it
================

The worker logs to ``cast.conversion``: a warning while the service cannot be reached, an error if it does not
accept the key, and a warning for every file that could not be converted. ``ConversionJob`` lists what is open::

    python manage.py shell -c "from cast.models import ConversionJob as J; print(*J.objects.values_list('kind', 'state', 'created_at', 'error_code'), sep='\n')"

A failed image stays in this list so that it is not ordered again. If a task gets lost, ``convert_videos`` starts to
look after all open images and videos at once. A new upload does that as well, and so does a page that lacks sizes, once an hour.

While something waits, two small tasks are queued every two minutes. ``prune_db_task_results`` of the database backend
removes old ones.
