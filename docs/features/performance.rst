.. _performance_overview:

***********
Performance
***********

What pages cost, what makes a site faster or smaller, and what does not. The numbers come from our
own measurements in December 2026, most of them on one fast machine, a few from real sites.
Take the ratios to your server, not the milliseconds. :ref:`performance_method` has the details.

In Short
========

In this order:

1. **Set up the database.** With Django's defaults for SQLite, saving a comment can fail with an
   error when somebody else writes at the same time. The right settings prevent that and make pages
   about 10 % cheaper, also with PostgreSQL (:ref:`performance_database`).
2. **Update django-cast.** Version 0.2.71 needs fewer queries for a page and answered 18 to 20 %
   more requests than an earlier development version.
3. **Let a worker create image sizes.** That takes seconds for every photo, and otherwise an editor
   waits for it (:ref:`cast_rendition_task_backend`).
4. **Save memory if it is tight.** Load the site once and fork the processes from it: four of them
   need 484 instead of 650 MB (:ref:`deployment_processes`).
5. **Look at your own templates and context processors.** About half of the time of a page goes into
   Django's database layer, which builds SQL and model instances in Python. Every query saved made a
   post about 0.2 to 0.3 ms faster. Menus are typical offenders, because they are on every page.
6. **Keep finished pages in memory only if you need more.** It has by far the largest effect, but
   django-cast has no page cache, and a careless one shows people the wrong page
   (:ref:`performance_page_cache`). Without one, 2 cores of the test machine already answered 135
   requests per second.

What a Page Costs
=================

CPU time per request in milliseconds, on 2 cores, with the recommended database settings:

.. list-table::
   :header-rows: 1

   * - Page
     - Queries
     - SQLite
     - PostgreSQL
     - From memory
   * - List of posts, five per page
     - 25
     - 15
     - 18
     - 0.3
   * - Filtered list
     - 24
     - 13
     - 17
     - 0.3
   * - Search
     - 26
     - 21
     - 26
     - –
   * - Post
     - 21
     - 10
     - 12
     - 0.2
   * - Episode
     - 24
     - 11
     - 13
     - 0.2
   * - Transcript, 660 KB
     - 27
     - 26
     - 29
     - 0.2
   * - Podcast feed, 100 episodes, built
     - 21
     - 151
     - 162
     - –
   * - The same feed again
     - 4
     - 19
     - 21
     - 0.3
   * - Unchanged feed (``304``)
     - 4
     - 5.0
     - 5.7
     - 0.2
   * - Page not found, redirect
     - 2
     - 1.7
     - 2.2
     - –
   * - Save a comment
     - –
     - 5.8
     - 7.4
     - –

The last column is the time for a page that a page cache already has in memory; searches, comments
and a feed that has to be built never come from there.

Lists cost more than single posts, partly because of the filters: every date, category and tag is
counted for the current selection. Without them a list took 16 to 20 % less time;
``CAST_FILTERSET_FACETS`` sets which ones you show (:ref:`search_overview`). Searches and long
transcripts are the most expensive pages.

A feed holds every episode. django-cast keeps a finished one for five minutes, and clients that send
its ``ETag`` get a short ``304`` (:doc:`feeds`).

The table and the requests per second below do not contain one later improvement of 0.2.71: a feed
from the cache now leaves Django in one piece, no longer in about 13,000, one per tag. In a
comparison of its own, such a feed cost 4 instead of 21 ms, and the site without a page cache
answered 22 % more requests per second with SQLite and 20 % more with PostgreSQL (23 December 2026).

.. _performance_steps:

What Helps
==========

One change after the other, each on top of the ones before it: the most requests per second that the
test server answered, with the mix of requests of a real podcast site.

.. list-table::
   :header-rows: 1

   * - Requests per second
     - 2 cores, SQLite
     - 2 cores, PostgreSQL
     - 8 cores, SQLite
     - 8 cores, PostgreSQL
   * - Before
     - 104
     - 95
     - 378
     - 346
   * - django-cast 0.2.71
     - 124
     - 114
     - 450
     - 411
   * - \+ database settings
     - 135
     - 126
     - 485
     - 455
   * - \+ processes forked from a loaded parent
     - 137
     - 129
     - 502
     - 472
   * - \+ page cache, two of three from memory
     - 233
     - 219
     - 884
     - 817
   * - \+ page cache, nine of ten from memory
     - 357
     - 345
     - 1,364
     - 1,295

"Before" is an older development version (``0f93fcb2``) with Django's default settings for SQLite
and, for PostgreSQL, a connection that stays open and ``ATOMIC_REQUESTS``. The new django-cast is
the development version ``5dbc6100``, which becomes 0.2.71.

- **django-cast 0.2.71 and the database settings** made every kind of page cheaper, also building a
  feed and saving a comment. Together they gave 29 to 32 % more requests.
- **Forking the processes from a loaded parent** saves memory. It hardly changes the speed.
- **The page cache** counts most, and its hit rate decides. The two rows show what happens if two of
  three pages and feeds come from memory, or nine of ten. In both, every eleventh feed request still
  built the feed; with nine of ten from memory, that was most of the remaining work.

Visitors notice it under load: at 75 requests per second on 2 cores with SQLite, 95 % of the answers
took at most 196 ms before, 97 ms with the new django-cast and the database settings, and 37 ms with
the page cache.

.. _performance_database:

Database
========

**SQLite or PostgreSQL?** Speed is no reason to switch: with the recommended settings the test site
answered 485 requests per second with SQLite and 455 with PostgreSQL on 8 cores. Decide by how you
want to run the site (:doc:`/operations/deployment`).

**SQLite:** with Django's defaults, eight visitors who commented without a pause got an error for
more than a third of their comments, and even at 20 comments per second 28 of 1,000 failed. With the
:ref:`recommended settings <deployment_sqlite>` none did, and the server saved 280 instead of 139
comments per second. Pages cost 6 to 12 % less, mostly because the connection stays open.

**PostgreSQL:** with ``server_side_binding`` and ``prepare_threshold``
(:ref:`recommended settings <deployment_postgresql>`) it can reuse its query plans, and without
``ATOMIC_REQUESTS`` there are two round trips less per request. Together that gave 11 % more
requests.

Processes and Memory
====================

.. list-table::
   :header-rows: 1

   * - Processes
     - Each loads the site
     - Forked from a warmed-up parent
     - Requests per second
   * - 1
     - 194 MB
     - 237 MB
     - 77
   * - 2
     - 356 MB
     - 330 MB
     - 142
   * - 4
     - 650 MB
     - 484 MB
     - 137
   * - 8
     - 1,234 MB
     - 781 MB
     - 133

This is the memory of all processes together on 2 cores, after 25 seconds under full load, with
SQLite and without a page cache. One or two processes per core are enough: more of them take memory
and answer no more requests.

Every installed app adds to it. Two real sites with many more apps needed 659 and 697 MB after 128
requests to four processes that each loaded the site, and about 430 and 500 MB with a warmed-up
parent (23 December 2026).

What django-cast Keeps Itself
=============================

Finished feeds for five minutes, in the cache that ``CACHE_MIDDLEWARE_ALIAS`` names (``default``
unless you change it), and highlighted code blocks for a week, in the ``default`` cache. Wagtail
looks up image renditions in the cache ``renditions`` if there is one, else in ``default``. All
processes should share these caches:

.. code-block:: python

    CACHES = {
        name: {
            "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
            "LOCATION": f"/var/cache/mysite/{name}",
            "OPTIONS": {"MAX_ENTRIES": 10_000},  # the default of 300 throws away entries that are in use
        }
        for name in ("default", "renditions")
    }

Files are enough on one server. Upload locks and comment limits that must be exact need Redis or
Memcached (:doc:`/operations/deployment`).

What Hardly Helps
=================

- **Another application server.** Django renders the page, the server only passes it on. For plain
  Wagtail pages on 2 cores, Granian 2.8.10 answered 13 % fewer and uWSGI 2.0.31 answered 11 % more
  requests than Gunicorn, each with two processes of four threads against four processes (23
  December 2026).
- **Tuning PostgreSQL.** ``work_mem``, ``random_page_cost`` and the like changed page times by 7 %
  at most, hardly more than the noise (PostgreSQL 19, 23 December 2026). The database of a blog fits
  into memory.
- **Async views.** Rendering a page is computing, not waiting.

Measuring Your Own Site
=======================

- **Count the queries of a page.** The number does not depend on the machine, and it must not grow
  with the number of posts. Django Debug Toolbar shows it, or a test:

  .. code-block:: python

      from django.db import connection
      from django.test.utils import CaptureQueriesContext

      def test_post_queries(client, post):
          client.get(post.url)  # fills the caches
          with CaptureQueriesContext(connection) as queries:
              client.get(post.url)
          assert len(queries) <= 25

- **Compare the CPU time per request.** It hardly changes with the load, response times do. With
  systemd, read ``systemctl show -p CPUUsageNSec mysite`` before and after, and divide by the number
  of requests.
- **Send requests at a fixed rate**, for example with ``constant-arrival-rate`` in ``k6``. A tool
  that waits for an answer before it sends the next request sends less while the site stalls, and
  hides the slowest answers.
- **Alternate between the variants** and repeat at least five times. Two identical variants differed
  by up to 13 % in CPU time and 44 % in the slowest answers in a single round, and by up to 3 % and
  10 % on average over eight rounds.
- **Check the status and the content of the answers.** Error pages are fast, too.

.. _performance_page_cache:

A Page Cache for Visitors
=========================

Django's cache middleware finds almost nothing to reuse: the Bootstrap themes give every visitor a
CSRF cookie, and with it pages of their own. A cache that ignores cookies, in Django or in the
reverse proxy, shows people the wrong page.

We measured with a small middleware of our own, which is not part of django-cast. It keeps finished
pages in the memory of every process. A post from memory costs 0.2 instead of 10 ms, a feed 0.3 ms
instead of 19 ms from the feed cache of django-cast (measured before a feed left it in one piece).
Pages from memory leave Django compressed, which the reverse proxy has to do otherwise. A page that
is not in memory yet costs hardly more than without a page cache. Only very long ones do, because
they are compressed at that moment: about 5 ms more for the 660 KB transcript. Every process renders
each page once, so with little traffic there are few hits: 15 to 30 minutes after a restart, two
real sites with four processes answered 64 % and 39 % of the requests for such pages from memory (23
December 2026).

Check a cache that you choose or build against the following points.

These parts of a public page depend on who asks:

- CSRF tokens in the comment form and in other forms of a theme; they also set a cookie,
- the theme a visitor has chosen, which is kept in the session,
- the language, if the site uses Django's ``LocaleMiddleware``,
- the link from a post back to the list: it repeats the filters from the ``Referer`` header,
- the links of a list and the hidden ``next`` field of forms: they repeat all query parameters, also
  ``utm_source`` and the like.

So take everything personal out of the request first, and render the page from what is left:

- Only ``GET`` requests without a session cookie are candidates.
- Remove what does not change the page: browser, address, advertising parameters. Remove the
  ``Referer``, too; the link from a post back to the list then leads to its first page, without the
  filters. Let a request pass by the cache if it has a cookie, header or parameter that you do not
  know, and also the preview of a draft.
- What is left belongs into the key: host, scheme, path, the query parameters the page knows, the
  language, and the headers that change it. Lists answer ``htmx`` with a part of the page, depending
  on ``HX-Request`` and ``HX-Target``.
- Do not keep an answer that sets a cookie or says ``private`` or ``no-store``. django-cast and
  Wagtail mark previews and restricted pages that way.
- Leave CSRF tokens out of shared pages. Accept a form without a token only from visitors who are
  not logged in, and only if ``Sec-Fetch-Site`` is ``same-origin`` or, in older browsers, ``Origin``
  matches the site. Check ``request.user.is_authenticated``, not the session: commenting or choosing
  a theme creates one, too. We use a subclass of Django's CSRF middleware for that.
- The comment form contains a time stamp. ``COMMENTS_TIMEOUT`` (two hours by default) has to cover
  the time a page is kept plus the time somebody needs to write.
- Drop the pages when the content changes: after publishing, after a change in the Django admin or
  of a privacy setting, by a management command or a background worker. Every process has to notice
  it, for example by reading a version number from the database on each request.
- Limit how long a page is kept, for example to a few hours, even if nothing changes. A page rendered
  while the storage did not answer shows originals instead of small images, or lacks a cover.
- Limit the size, and do not keep search results.
- django-cast hands out a finished feed for five minutes, so the page cache can get an outdated one.
  Keep feeds only for some minutes, or switch the feed cache of django-cast off if yours drops them
  when the content changes:

  .. code-block:: python

      CACHES["feeds"] = {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}
      CACHE_MIDDLEWARE_ALIAS = "feeds"  # Django's cache middleware uses this cache, too

.. _performance_method:

How We Measured
===============

- **Machine:** a Linux virtual machine (Debian 13, ARM) on a Mac Studio with an Apple M4 Max. The
  small server had 2 cores and 4 GB, the larger one 8 cores and 20 GB. The load generator had a core
  of its own.
- **Software:** Python 3.15.3, Django 6.1.4, Wagtail 8.1.1, Gunicorn 27.0.1 with two ``sync``
  processes per core, psycopg 3.3.10, SQLite 3.55.0, PostgreSQL 19.0 on the same machine, the
  Bootstrap 5 theme.
- **Content:** invented; a podcast with 100 episodes and a 1 MB feed, a blog with 200 posts, about
  900 comments, 40 images and 20 transcripts.
- **Requests:** single kinds of pages at a low rate for the costs. For the mix, the proportions of a
  real podcast site over a week: 30 % feeds, 27 % unknown addresses and redirects, 26 % filtered
  lists, 12 % lists, 4 % episodes, 1 % transcripts. All comments came from one address, so
  ``CAST_COMMENTS_POST_RATE_LIMIT`` was raised for the test; the failed ones were answered with
  status 500.
- **Runs:** on 24 December 2026, five rounds (three for memory and for comments without a pause),
  each with a fresh copy of the database and restarted processes, the variants in random order. The
  numbers are medians, comparisons are made within a round.
- **Left out:** the reverse proxy, TLS, object storage and slow clients.

**What carries over to your server?** The ratios between the variants, and the number of queries.
Not the milliseconds: for the same Python calculation, three small rented virtual servers needed
1.4, 2.0 and 3.3 times as long as the test machine. Requests per second grow almost with the number
of cores: 8 answered 3.6 to 3.8 times as many as 2. And your content counts: with the older
django-cast and PostgreSQL, an episode of a real podcast site with more apps took 52 ms on an older
server processor, about three times as long as the test page (23 December 2026).

Numbers with the date 23 December 2026 are from earlier runs, on the same machine or on real sites.
